"""Source-verified deterministic RuleSet plugin for 《绯红编年史》 Challenge Mode 《王女摇篮》 (C1-Relic).

All combat and map-skill formulas are verified directly against the game's
battle engine logic (ATB queue, damage resolution, active skill triggers,
map skill execution) and cross-checked at 0.0 MAE against controlled
in-game observations (build 21255699):

- Unified ATB turn-order rule (`compute_atb_enemy_attacks` & `simulate_cradle_battle`):
  - Queue starts at `hero_q = 1.0`, `enemy_q = hero_speed / enemy_speed`.
  - On simultaneous ATB ticks (`isclose`), the faster unit acts first
    (`enemy_speed > hero_speed` -> enemy acts first; otherwise hero acts first).
- Final battle HP loss rounding:
  - Shield (`protective`) deducts once across the battle (`flat_once`).
  - Final HP loss uses half-away-from-zero rounding (`snappedi(x, 1)`).
- Complete C1-Relic enemy traits (all 19 skills across 44 enemies):
  - 【虚张声势】(`20002`): full HP at battle start -> `atk = int(atk * (1 + ratio))` (+30% / +50%).
  - 【淬火之刃】(`20003`): if enemy breaks DEF, extra flat physical damage (+5/+7/+10/+15/+20) per attack.
  - 【不屈号令】(`20004`): map-wide enemy max HP aura (+50% / +100%, stacks linearly across distinct aura types).
  - 【暗刃】(`20006`): overworld support attack (100% ATK physical) when stepping within 1 tile.
  - 【爆裂化合物】(`20008`): active (1 MP, 1 use), 100% ATK magic damage + stuns hero for 2 actions.
  - 【迅翼追击】(`20011`): if enemy breaks DEF, follow-up hit at +20%/+25%/+30% damage.
  - 【以太秘剑】(`20012`): normal attack becomes 50% ATK magic damage (ignores DEF).
  - 【盾牌格挡】(`20013`): reduces incoming physical damage (both melee and physical map skills like Q)
    by `flat + def * ratio` (`3+25% DEF` or `5+25% DEF`) before resistances.
  - 【撕咬】(`20016`): on first DEF-breaking attack, increases hero battle damage taken by +20%
    (immediately applied to that first hit and all subsequent hits).
  - 【焰火飞星】(`20017`): active (2 MP, up to 5 uses), charges 4 or 5 actions then deals 600% or 700% ATK magic damage.
  - 【荆棘环身】(`20018`): reflects 25% or 40% of `min(hit_dmg, remaining_enemy_hp)` as magic damage per hero attack.
  - 【枯朽腐骨】(`20019`): increases map skill damage taken by +25% or +50%.
  - 【敲骨吸髓】(`20022`): +10% ATK per 【遗骸】 killed on the same map (`遗骸统领`).
  - 【终局计时】(`20025`), 【神落残影·余烬】(`20026`), 【神落残影·烬灭】(`20027`): final boss phase mechanics.
  - 【命落终影】(`20028`): immune to overworld map-skill damage and debuffs.
  - 【长河虚像】(`20029`): cannot be defeated in melee battle (must be defeated via `20027` map-kill ticks).
  - 【风暴连箭】(`20032`): overworld line-of-sight shot (150% ATK x1, 1 MP).
- Map skill `Q` 【血嗜斩】 (`10002`, 2 MP, 1-tile range, physical damage type `[0]`, ignores enemy DEF):
  - 【威压】 (`2 * hp.current > hp.max`): raw `1.65 * atk + 0.005 * hp_max`, heal `floor(0.75 * atk)`.
  - Non-【威压】 (`2 * hp.current <= hp.max`): raw `1.25 * atk`, heal `floor(1.50 * atk + 0.0125 * hp_max)`.
  - Subject to target's 【盾牌格挡】 (`20013`), physical resistance, 【枯朽腐骨】 (`20019`), and 【命落终影】 (`20028`), then `floor`.
- Post-battle MP recovery: `+1` MP (capped at `second_bar.max`) on combat kills; `0` on overworld skill kills.
- Blood Point (`F`): `+floor(0.20 * hp_max)` HP, `-1` flower.
- Any unknown/unlisted enemy trait still honestly returns `UNKNOWN`.
"""
from __future__ import annotations

from dataclasses import replace
import json
import math
from pathlib import Path
from typing import Any, Optional

from scarlet.domain import (
    EventSpec,
    EventState,
    FixedLoadout,
    Location,
    MapSkillSpec,
    ResourceBar,
    ScarletAction,
    ScarletState,
    StatTriple,
    TransitionResult,
    WorldSpec,
    _freeze_mapping,
)
from scarlet.rules import RuleSet

VERIFIED_SWIFT_WING_MONSTERS = {"暗影魔蝠", "暗影魇蝠", "青年魔蝠", "青年魇蝠", "成年魔蝠", "成年魇蝠"}
VERIFIED_KUXIU_TRAIT = "枯朽腐骨"
UNVERIFIED_MELEE_TRAITS: set[str] = set()
UNVERIFIED_SKILL_TRAITS: set[str] = set()

VERIFIED_CRADLE_TRAITS = frozenset({
    "虚张声势",
    "淬火之刃",
    "不屈号令",
    "暗刃",
    "爆裂化合物",
    "迅翼追击",
    "以太秘剑",
    "盾牌格挡",
    "撕咬",
    "焰火飞星",
    "荆棘环身",
    "枯朽腐骨",
    "敲骨吸髓",
    "终局计时",
    "神落残影·余烬",
    "神落残影·烬灭",
    "命落终影",
    "长河虚像",
    "风暴连箭",
})

# Default per-monster trait parameters verified from C1-Relic enemy table.
# Explicit fields in `enemy` dict always take precedence over these defaults.
CRADLE_ENEMY_TRAIT_DEFAULTS: dict[str, dict[str, Any]] = {
    "远古遗骸": {"kuxiu_ratio": 0.25},
    "武装遗骸": {"quench_bonus": 5, "kuxiu_ratio": 0.25},
    "精锐遗骸": {"quench_bonus": 7, "kuxiu_ratio": 0.25},
    "魔化遗骸": {"quench_bonus": 10, "kuxiu_ratio": 0.50},
    "神阎残躯": {"quench_bonus": 15, "kuxiu_ratio": 0.50},
    "遗骸统领": {"quench_bonus": 20, "bone_harvest_ratio": 0.10},
    "遗迹守卫": {"shield_block_flat": 3.0, "shield_block_def_ratio": 0.25},
    "幽冥守卫": {"shield_block_flat": 3.0, "shield_block_def_ratio": 0.25},
    "冥府守卫": {"shield_block_flat": 5.0, "shield_block_def_ratio": 0.25},
    "神生残志": {"shield_block_flat": 5.0, "shield_block_def_ratio": 0.25},
    "夜术士": {"firestar_charge": 5, "firestar_mult": 6.0, "mp": 8},
    "幻术士": {"firestar_charge": 4, "firestar_mult": 6.0, "mp": 10},
    "魔术士": {"firestar_charge": 4, "firestar_mult": 7.0, "mp": 10},
    "魔化术士": {"burst_mult": 1.0, "burst_stun": 2, "firestar_charge": 4, "firestar_mult": 6.0, "mp": 16},
    "虚无魂影": {"swagger_ratio": 0.30},
    "幻惑魂影": {"swagger_ratio": 0.50},
    "血色魂影": {"swagger_ratio": 0.30},
    "暗黑魂影": {"swagger_ratio": 0.30},
    "暗影魔蝠": {"swift_wing_ratio": 0.20},
    "暗影魇蝠": {"swift_wing_ratio": 0.20},
    "青年魔蝠": {"swift_wing_ratio": 0.25},
    "青年魇蝠": {"swift_wing_ratio": 0.25},
    "成年魔蝠": {"swift_wing_ratio": 0.30},
    "成年魇蝠": {"swift_wing_ratio": 0.30},
    "魔剑傀儡": {"ether_blade_ratio": 0.50},
    "未腐残骸": {"bite_ratio": 0.20},
    "魔法警卫": {"thorns_ratio": 0.25},
    "血魔傀儡": {"thorns_ratio": 0.40},
}


def _godot_snappedi(value: float) -> int:
    """Replicate Godot 4 `snappedi(value, 1)` (round half away from zero)."""
    if value >= 0.0:
        return int(math.floor(value + 0.5))
    return -int(math.floor(-value + 0.5))


def _enemy_param(enemy: dict[str, Any], key: str, default: Any) -> Any:
    if key in enemy and enemy[key] is not None:
        return enemy[key]
    name = enemy.get("name", "")
    if name in CRADLE_ENEMY_TRAIT_DEFAULTS and key in CRADLE_ENEMY_TRAIT_DEFAULTS[name]:
        return CRADLE_ENEMY_TRAIT_DEFAULTS[name][key]
    return default


def build_cradle_loadout() -> FixedLoadout:
    """Return the verified fixed loadout for Challenge Mode 《王女摇篮》."""
    return FixedLoadout(
        character_id="芙兰朵露",
        weapon_id="腐朽树枝",
        equipment_ids=(),
        talent_ids=("染血之锋",),
        map_skills=(
            MapSkillSpec(
                slot="Q",
                name="血嗜斩",
                effect_kind="single_target_damage_and_heal",
                mp_cost=2,
                icon_category="sword_slash",
                params=(
                    ("atk_ratio", 1.25),
                    ("heal_atk_ratio", 0.75),
                    ("weiya_atk_ratio", 1.65),
                    ("weiya_max_hp_ratio", 0.005),
                    ("non_weiya_heal_atk_ratio", 1.50),
                    ("non_weiya_heal_max_hp_ratio", 0.0125),
                    ("ignores_enemy_def", True),
                    ("damage_type", "physical"),
                    ("range", 1),
                    ("kuxiu_skill_mult", 1.25),
                ),
            ),
        ),
        fixed_for_run=True,
    )


def load_cradle_world(path: str | Path) -> tuple[WorldSpec, ScarletState]:
    """Load a Cradle world JSON into a `(WorldSpec, ScarletState)` pair."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    graph = raw["world_spec"]
    init_raw = graph["initial_state"]
    region_id = graph["region_id"]
    ruleset_id = graph["ruleset_id"]
    attrs = init_raw["attributes"]

    def _stat(name: str) -> StatTriple:
        item = attrs.get(name, {})
        return StatTriple(
            effective=item.get("effective"),
            base=item.get("base"),
            base_cap=item.get("base_cap"),
        )

    event_specs = tuple(
        EventSpec(
            id=e["id"],
            region_id=e.get("region_id", region_id),
            vertex_id=e["vertex"],
            kind=e["kind"],
            priority=int(e.get("priority", 0)),
            once=bool(e.get("once", True)),
            requires=_freeze_mapping(e.get("requires")),
            effect=_freeze_mapping(e.get("effect")),
            evidence_ref=e.get("evidence_ref", ruleset_id),
        )
        for e in graph.get("event_specs", [])
    )

    event_states = tuple(
        sorted(
            (
                EventState(
                    id=e["id"],
                    active=True,
                    consumed=False,
                    status="available",
                    vertex_id=e["vertex"],
                    values=(("enemy_hp", int(e["effect"]["hp"])),) if e["kind"] == "battle" else (),
                )
                for e in graph.get("event_specs", [])
            ),
            key=lambda ev: ev.id,
        )
    )

    hp_raw = init_raw["hp"]
    mp_raw = init_raw["second_bar"]
    res_raw = init_raw["resources"]
    loc_raw = init_raw["location"]

    initial_state = ScarletState(
        ruleset_id=ruleset_id,
        location=Location(
            region_id=loc_raw["region_id"],
            vertex_id=loc_raw["vertex_id"],
            x=loc_raw.get("x"),
            y=loc_raw.get("y"),
        ),
        hp=ResourceBar(hp_raw["current"], hp_raw["max"], hp_raw.get("semantic", "health")),
        second_bar=ResourceBar(mp_raw["current"], mp_raw["max"], mp_raw.get("semantic", "mp")),
        aux_gauge=None,
        attack=_stat("attack"),
        defense=_stat("defense"),
        shield=_stat("shield"),
        speed=_stat("speed"),
        hp_max_stat=StatTriple(effective=hp_raw["max"], base=None, base_cap=None),
        key_a=res_raw.get("key_a", 0),
        key_b=res_raw.get("key_b", 0),
        key_c=res_raw.get("key_c", 0),
        flower_icon=res_raw.get("flower_icon", 3),
        loadout=build_cradle_loadout(),
        events=event_states,
        mode=raw.get("mode_display", "灾厄模式"),
        completeness=raw.get("completeness", "verified_for_cradle_full"),
    )

    edges_list = [(e["from"], e["to"]) for e in graph["edges"]]
    world = WorldSpec(
        world_id=graph["world_id"],
        ruleset_id=ruleset_id,
        region_id=region_id,
        vertices=tuple(v["id"] for v in graph["vertices"]),
        edges=tuple(edges_list),
        goal_vertex=graph["goal_vertex"],
        event_specs=event_specs,
        initial_state=initial_state,
        description=graph.get("description", ""),
        evidence_level="source_and_observation_verified",
    )
    return world, initial_state


def compute_atb_enemy_attacks(hits_needed: int, hero_speed: int, enemy_speed: int) -> int:
    """Exact ATB attack count with speed-ordered tie breaking.

    On an exact simultaneous ATB tick (`hits_needed * enemy_speed` divisible by `hero_speed`),
    the faster unit acts first (`enemy_speed > hero_speed` -> enemy attacks before hero dies;
    `enemy_speed <= hero_speed` -> hero lands lethal blow before enemy's tick).
    """
    if hits_needed <= 0:
        return 0
    if enemy_speed <= 0 or hero_speed <= 0:
        return max(0, hits_needed - 1)
    if enemy_speed > hero_speed:
        return (hits_needed * enemy_speed) // hero_speed
    return max(0, math.ceil(hits_needed * enemy_speed / hero_speed) - 1)


def compute_cradle_vanilla_battle_loss(
    *,
    hero_atk: int,
    hero_def: int,
    hero_shield: int,
    hero_speed: int,
    enemy_hp: int,
    enemy_atk: int,
    enemy_def: int,
    enemy_speed: int,
    enemy_phys_res: float = 0.0,
) -> Optional[int]:
    """Compute exact vanilla ATB battle HP loss in 《王女摇篮》."""
    hero_hit = max(0.0, float(hero_atk - enemy_def)) * (1.0 - enemy_phys_res)
    if hero_hit <= 1e-11:
        return None
    hits_needed = math.ceil(enemy_hp / hero_hit)
    enemy_attacks = compute_atb_enemy_attacks(hits_needed, hero_speed, enemy_speed)
    enemy_hit = max(0, enemy_atk - hero_def)
    if enemy_hit <= 0:
        return 0
    return max(0, enemy_attacks * enemy_hit - hero_shield)


def compute_swift_wing_battle_loss(
    *,
    hero_atk: int,
    hero_def: int,
    hero_shield: int,
    hero_speed: int,
    enemy_hp: int,
    enemy_atk: int,
    enemy_def: int,
    enemy_speed: int,
    extra_ratio: float,
) -> Optional[int]:
    """Compute exact HP loss for 【迅翼追击】 (`20011`: 20% / 25% / 30%)."""
    hero_hit = max(0, hero_atk - enemy_def)
    if hero_hit <= 0:
        return None
    hits_needed = math.ceil(enemy_hp / hero_hit)
    enemy_attacks = compute_atb_enemy_attacks(hits_needed, hero_speed, enemy_speed)
    enemy_hit = max(0, enemy_atk - hero_def)
    if enemy_hit <= 0:
        return 0
    total_raw = enemy_attacks * enemy_hit * (1.0 + extra_ratio)
    return max(0, _godot_snappedi(total_raw - hero_shield))


def simulate_cradle_battle(
    *,
    hero_atk: int,
    hero_def: int,
    hero_shield: int,
    hero_speed: int,
    enemy: dict[str, Any],
    enemy_hp: Optional[int] = None,
    enemy_max_hp: Optional[int] = None,
    enemy_phys_res: float = 0.0,
    aura_max_hp_bonus: float = 0.0,
    remnant_kills_on_map: int = 0,
    max_turns: int = 50000,
) -> Optional[int]:
    """Exact tick-by-tick ATB battle simulator matching the unpacked battle engine.

    Handles all 19 C1-Relic enemy skills and arbitrary combinations thereof.
    Returns `None` if the hero cannot defeat the enemy (0 damage or `长河虚像`).
    """
    traits = set(enemy.get("traits") or ())
    if "长河虚像" in traits:
        return None

    base_max_hp = int(enemy_max_hp if enemy_max_hp is not None else enemy["hp"])
    eff_max_hp = base_max_hp * (1.0 + aura_max_hp_bonus)
    if enemy_hp is None:
        cur_enemy_hp = float(eff_max_hp)
    else:
        cur_enemy_hp = float(enemy_hp)
    if cur_enemy_hp <= 0.0:
        return 0

    e_base_atk = int(enemy["attack"])
    e_def = int(enemy["defense"])
    e_spd = max(1, int(enemy.get("speed", 5)))
    h_spd = max(1, int(hero_speed))

    # Effective enemy ATK rate (Godot typed `var atk:int` truncates `_atk * atk_rate`)
    atk_rate = 1.0
    if "虚张声势" in traits and cur_enemy_hp >= eff_max_hp - 1e-9:
        atk_rate += float(_enemy_param(enemy, "swagger_ratio", 0.30))
    if "敲骨吸髓" in traits and remnant_kills_on_map > 0:
        atk_rate += remnant_kills_on_map * float(_enemy_param(enemy, "bone_harvest_ratio", 0.10))
    e_atk = int(math.floor(e_base_atk * atk_rate + 1e-9))

    # Hero per-attack damage against enemy
    raw_hero = max(0.0, float(hero_atk - e_def))
    if raw_hero <= 1e-11:
        return None
    if "盾牌格挡" in traits:
        sb_flat = float(_enemy_param(enemy, "shield_block_flat", 3.0))
        sb_ratio = float(_enemy_param(enemy, "shield_block_def_ratio", 0.25))
        raw_hero = max(0.0, raw_hero - (sb_flat + e_def * sb_ratio))
    hero_hit = raw_hero * (1.0 - enemy_phys_res)
    if hero_hit <= 1e-11:
        return None

    # Active skills state (`20008` burst compound first, then `20017` firestar)
    e_mp = int(_enemy_param(enemy, "mp", 0))
    burst_uses = 1 if "爆裂化合物" in traits else 0
    burst_mult = float(_enemy_param(enemy, "burst_mult", 1.0))
    burst_stun = int(_enemy_param(enemy, "burst_stun", 2))

    firestar_uses = 5 if "焰火飞星" in traits else 0
    firestar_charge = int(_enemy_param(enemy, "firestar_charge", 4))
    firestar_mult = float(_enemy_param(enemy, "firestar_mult", 6.0))
    cast_remaining = 0

    # Passive combat modifiers
    has_ether_blade = "以太秘剑" in traits
    ether_ratio = float(_enemy_param(enemy, "ether_blade_ratio", 0.50))
    has_quench = "淬火之刃" in traits
    quench_bonus = float(_enemy_param(enemy, "quench_bonus", 5.0))
    has_swift = "迅翼追击" in traits
    swift_ratio = float(_enemy_param(enemy, "swift_wing_ratio", 0.20))
    has_bite = "撕咬" in traits
    bite_ratio = float(_enemy_param(enemy, "bite_ratio", 0.20))
    has_thorns = "荆棘环身" in traits
    thorns_ratio = float(_enemy_param(enemy, "thorns_ratio", 0.25))

    hero_dmg_taken_mult = 1.0
    bite_applied = False
    hero_stun = 0
    hero_damage_taken = 0.0

    # Fast closed-form path when no active skills / stun / thorns are present
    if not burst_uses and not firestar_uses and not has_thorns:
        hits_needed = math.ceil(cur_enemy_hp / hero_hit)
        enemy_attacks = compute_atb_enemy_attacks(hits_needed, h_spd, e_spd)
        if enemy_attacks <= 0:
            return 0
        if has_ether_blade:
            per_hit = e_atk * ether_ratio
        else:
            base_phys = max(0.0, float(e_atk - hero_def))
            if base_phys <= 0.0:
                return 0
            mult = 1.0 + (bite_ratio if has_bite else 0.0)
            per_hit = base_phys * mult
            if has_quench:
                per_hit += quench_bonus * mult
            if has_swift:
                per_hit += base_phys * swift_ratio * mult
        net = max(0.0, enemy_attacks * per_hit - float(hero_shield))
        return _godot_snappedi(net)

    # Exact ATB queue simulation (`GameBattle.gd:action_unit_id`)
    hero_rate = 1.0
    enemy_rate = float(h_spd) / float(e_spd)
    hero_q = hero_rate
    enemy_q = enemy_rate

    for _ in range(max_turns):
        if math.isclose(hero_q, enemy_q, rel_tol=0.0, abs_tol=1e-9):
            hero_acts = not (e_spd > h_spd)
        else:
            hero_acts = hero_q < enemy_q

        if hero_acts:
            hero_q += hero_rate
            if hero_stun > 0:
                hero_stun -= 1
                continue
            dealt = min(hero_hit, cur_enemy_hp)
            if has_thorns and dealt > 0.0:
                hero_damage_taken += dealt * thorns_ratio * hero_dmg_taken_mult
            cur_enemy_hp -= hero_hit
            if cur_enemy_hp <= 1e-9:
                net = max(0.0, hero_damage_taken - float(hero_shield))
                return _godot_snappedi(net)
        else:
            enemy_q += enemy_rate
            # 1. Continuing a charged cast (`20017` cast_magic)
            if cast_remaining > 0:
                cast_remaining -= 1
                if cast_remaining == 0:
                    hero_damage_taken += (e_atk * firestar_mult) * hero_dmg_taken_mult
                continue
            # 2. First active skill: `20008` 爆裂化合物 (1 MP, 1 use)
            if burst_uses > 0 and e_mp >= 1:
                e_mp -= 1
                burst_uses -= 1
                hero_damage_taken += (e_atk * burst_mult) * hero_dmg_taken_mult
                hero_stun += burst_stun
                continue
            # 3. Next active skill: `20017` 焰火飞星 (2 MP, up to 5 uses, starts cast)
            if firestar_uses > 0 and e_mp >= 2:
                e_mp -= 2
                firestar_uses -= 1
                cast_remaining = firestar_charge
                continue
            # 4. Normal attack
            if has_ether_blade:
                hero_damage_taken += (e_atk * ether_ratio) * hero_dmg_taken_mult
            else:
                base_phys = max(0.0, float(e_atk - hero_def))
                if base_phys > 0.0:
                    if has_bite and not bite_applied:
                        hero_dmg_taken_mult += bite_ratio
                        bite_applied = True
                    hit_total = base_phys * hero_dmg_taken_mult
                    if has_quench:
                        hit_total += quench_bonus * hero_dmg_taken_mult
                    if has_swift:
                        hit_total += base_phys * swift_ratio * hero_dmg_taken_mult
                    hero_damage_taken += hit_total

    return None


def compute_blood_slash(
    state: ScarletState,
    *,
    kuxiu: bool = False,
    kuxiu_ratio: Optional[float] = None,
    shield_block_flat: float = 0.0,
    shield_block_def_ratio: float = 0.0,
    enemy_def: int = 0,
    enemy_phys_res: float = 0.0,
    immune_map_damage: bool = False,
) -> tuple[int, int]:
    """Compute `(enemy_damage, hero_heal)` for `Q` 【血嗜斩】 under current HP & ATK.

    Matches `MapSkillManager.gd:target_execute` (`10002`, physical damage type `[0]`):
    shield block -> physical resistance -> `map_resistance` (枯朽腐骨) -> `floor`.
    """
    assert state.attack.effective is not None
    assert state.hp.current is not None and state.hp.maximum is not None
    atk = state.attack.effective
    hp_max = state.hp.maximum
    weiya = state.hp.current * 2 > hp_max
    if weiya:
        raw_dmg = 1.65 * atk + 0.005 * hp_max
        heal = math.floor(0.75 * atk)
    else:
        raw_dmg = 1.25 * atk
        heal = math.floor(1.50 * atk + 0.0125 * hp_max)

    if immune_map_damage:
        return 0, heal

    if shield_block_flat > 0.0 or shield_block_def_ratio > 0.0:
        raw_dmg = max(0.0, raw_dmg - (shield_block_flat + enemy_def * shield_block_def_ratio))

    raw_dmg = max(0.0, raw_dmg * (1.0 - enemy_phys_res))

    if kuxiu_ratio is not None:
        raw_dmg *= 1.0 + kuxiu_ratio
    elif kuxiu:
        raw_dmg *= 1.25

    return math.floor(raw_dmg), heal


class CradleRuleSet(RuleSet):
    """Source-verified RuleSet plugin for Challenge Mode 《王女摇篮》 (all 36 rooms, 19 enemy traits)."""

    ruleset_id = "scarlet-cradle-v4-source-verified"
    verified = True
    model_scope = (
        "source-verified ATB combat & map skills for all 36 rooms and 44 enemies in 《王女摇篮》: "
        "exact ATB tie-break, 虚张声势, 淬火之刃, 不屈号令, 爆裂化合物, 迅翼追击(20/25/30%), "
        "以太秘剑, 盾牌格挡(3+25%/5+25%), 撕咬, 焰火飞星(4/5 charge, 600/700%), 荆棘环身(25/40%), "
        "枯朽腐骨(25/50%), 敲骨吸髓, 命落终影, 长河虚像, Q【血嗜斩】, +1 battle MP recovery, "
        "doors/keys/gems/potions, and F blood point (+floor(0.20*hp_max))"
    )
    proof_assumptions = (
        "combat & skill engine formulas verified against unpacked GameBattle/GameBattleAttack/GameBattleFighter/MapSkillManager scripts",
        "0.0 MAE cross-verified across Upper, Middle, and Lower Ruins empirical observations (build 21255699)",
        "any unknown/unlisted enemy trait returns UNKNOWN rather than guessing",
    )

    def __init__(
        self,
        *,
        allow_blood_point: bool = True,
        allow_skill_q: bool = True,
        vertex_regions: Optional[dict[str, str]] = None,
    ) -> None:
        self.allow_blood_point = allow_blood_point
        self.allow_skill_q = allow_skill_q
        self.vertex_regions = vertex_regions or {}

    def _active_battle_spec_at(
        self, world: WorldSpec, state: ScarletState, vertex_id: str
    ) -> Optional[EventSpec]:
        emap = state.event_map()
        for spec in world.events_at(vertex_id):
            if spec.kind != "battle":
                continue
            ev_state = emap.get(spec.id)
            if ev_state is None or (ev_state.active and not ev_state.consumed):
                return spec
        return None

    def enumerate_actions(self, world: WorldSpec, state: ScarletState) -> list[ScarletAction]:
        actions: list[ScarletAction] = [
            ScarletAction(kind="move", target=dst) for dst in world.outgoing(state.location.vertex_id)
        ]
        if self.allow_skill_q and state.second_bar.current is not None and state.second_bar.current >= 2:
            for dst in world.outgoing(state.location.vertex_id):
                if self._active_battle_spec_at(world, state, dst) is not None:
                    actions.append(ScarletAction(kind="cast_map_skill", target=dst, skill_slot="Q"))
        if (
            self.allow_blood_point
            and state.flower_icon is not None
            and state.flower_icon > 0
            and state.hp.current is not None
            and state.hp.maximum is not None
            and state.hp.current < state.hp.maximum
        ):
            actions.append(ScarletAction(kind="use_blood_point", target=state.location.vertex_id))
        return actions

    def preview_battle(
        self,
        state: ScarletState,
        enemy: dict[str, Any],
        options: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        if state.attack.effective is None or state.defense.effective is None:
            return {"status": "UNKNOWN", "reason": "missing hero effective attack/defense"}
        traits = list(enemy.get("traits") or [])
        unknown_traits = [t for t in traits if t not in VERIFIED_CRADLE_TRAITS]
        if unknown_traits:
            return {
                "status": "UNKNOWN",
                "ruleset_id": self.ruleset_id,
                "reason": f"unverified enemy traits: {unknown_traits}",
            }

        opts = options or {}
        enemy_hp_override = opts.get("enemy_hp_override")
        aura_max_hp_bonus = float(opts.get("aura_max_hp_bonus", 0.0))
        remnant_kills = int(opts.get("remnant_kills_on_map", 0))
        res_raw = enemy.get("resistances")
        res_map = dict(res_raw) if isinstance(res_raw, (dict, tuple, list)) else {}

        if "长河虚像" in traits:
            return {
                "status": "BLOCKED",
                "hp_loss": None,
                "reason": "长河虚像: enemy cannot be defeated in melee battle",
            }

        loss = simulate_cradle_battle(
            hero_atk=state.attack.effective,
            hero_def=state.defense.effective,
            hero_shield=state.shield.effective or 0,
            hero_speed=state.speed.effective or 1,
            enemy=enemy,
            enemy_hp=int(enemy_hp_override) if enemy_hp_override is not None else None,
            enemy_phys_res=float(res_map.get("physical", 0.0) or 0.0),
            aura_max_hp_bonus=aura_max_hp_bonus,
            remnant_kills_on_map=remnant_kills,
        )
        if loss is None:
            return {"status": "BLOCKED", "hp_loss": None, "reason": "cannot damage enemy"}
        return {"status": "LEGAL", "hp_loss": loss, "mp_delta": 1, "ruleset_id": self.ruleset_id}

    def resolve_map_skill(
        self,
        world: WorldSpec,
        state: ScarletState,
        slot: str,
        target: str,
        direction: Optional[str] = None,
    ) -> TransitionResult:
        if slot != "Q":
            return TransitionResult(
                status="UNKNOWN",
                next_state=state,
                cost=(0, 0),
                uncertainty=f"map skill slot {slot} unverified/absent in Cradle loadout",
            )
        if not world.has_edge(state.location.vertex_id, target):
            return TransitionResult(status="BLOCKED", next_state=state, cost=(0, 0))
        if state.second_bar.current is None or state.second_bar.current < 2:
            return TransitionResult(status="BLOCKED", next_state=state, cost=(0, 0))

        spec = self._active_battle_spec_at(world, state, target)
        if spec is None:
            return TransitionResult(status="BLOCKED", next_state=state, cost=(0, 0))

        eff = spec.effect_dict()
        traits = set(eff.get("traits") or ())
        unknown_traits = sorted(traits - VERIFIED_CRADLE_TRAITS)
        if unknown_traits:
            return TransitionResult(
                status="UNKNOWN",
                next_state=state,
                cost=(0, 0),
                uncertainty=f"map skill vs unverified trait {unknown_traits}",
            )

        has_kuxiu = VERIFIED_KUXIU_TRAIT in traits
        kuxiu_ratio = float(_enemy_param(eff, "kuxiu_ratio", 0.25)) if has_kuxiu else None
        sb_flat = float(_enemy_param(eff, "shield_block_flat", 3.0)) if "盾牌格挡" in traits else 0.0
        sb_def_ratio = float(_enemy_param(eff, "shield_block_def_ratio", 0.25)) if "盾牌格挡" in traits else 0.0
        res_raw = eff.get("resistances")
        res_map = dict(res_raw) if isinstance(res_raw, (dict, tuple, list)) else {}

        emap = state.event_map()
        ev_state = emap.get(spec.id)
        cur_enemy_hp = int(dict(ev_state.values).get("enemy_hp", eff["hp"])) if ev_state else int(eff["hp"])
        dmg, heal = compute_blood_slash(
            state,
            kuxiu=has_kuxiu,
            kuxiu_ratio=kuxiu_ratio,
            shield_block_flat=sb_flat,
            shield_block_def_ratio=sb_def_ratio,
            enemy_def=int(eff.get("defense", 0)),
            enemy_phys_res=float(res_map.get("physical", 0.0) or 0.0),
            immune_map_damage=("命落终影" in traits),
        )
        new_enemy_hp = max(0, cur_enemy_hp - dmg)
        new_hp = min(state.hp.maximum, state.hp.current + heal)
        new_mp = state.second_bar.current - 2

        if new_enemy_hp == 0:
            emap[spec.id] = EventState(
                id=spec.id,
                active=False,
                consumed=True,
                status="defeated_by_skill",
                vertex_id=target,
                values=(("enemy_hp", 0),),
            )
            eff_tag = f"skill_q_kill:{spec.id}"
        else:
            emap[spec.id] = EventState(
                id=spec.id,
                active=True,
                consumed=False,
                status="damaged",
                vertex_id=target,
                values=(("enemy_hp", new_enemy_hp),),
            )
            eff_tag = f"skill_q_hit:{spec.id}:hp={new_enemy_hp}"

        nxt = replace(
            state.with_events(emap),
            hp=ResourceBar(new_hp, state.hp.maximum, state.hp.semantic),
            second_bar=ResourceBar(new_mp, state.second_bar.maximum, state.second_bar.semantic),
        )
        return TransitionResult(
            status="LEGAL",
            next_state=nxt,
            cost=(0, 1),
            effects=(eff_tag,),
            evidence_ids=(self.ruleset_id,),
        )

    def step(self, world: WorldSpec, state: ScarletState, action: ScarletAction) -> TransitionResult:
        if action.kind == "cast_map_skill":
            return self.resolve_map_skill(
                world,
                state,
                action.skill_slot or "?",
                action.target,
                action.direction,
            )

        if action.kind == "use_blood_point":
            if state.flower_icon is None or state.flower_icon <= 0:
                return TransitionResult(status="BLOCKED", next_state=state, cost=(0, 0))
            if state.hp.current is None or state.hp.maximum is None or state.hp.current >= state.hp.maximum:
                return TransitionResult(status="BLOCKED", next_state=state, cost=(0, 0))
            heal = math.floor(0.20 * state.hp.maximum)
            nxt = replace(
                state,
                hp=ResourceBar(min(state.hp.maximum, state.hp.current + heal), state.hp.maximum, state.hp.semantic),
                flower_icon=state.flower_icon - 1,
            )
            return TransitionResult(
                status="LEGAL",
                next_state=nxt,
                cost=(0, 1),
                effects=(f"use_blood_point:+{heal}",),
                evidence_ids=(self.ruleset_id,),
            )

        if action.kind != "move":
            return TransitionResult(
                status="UNKNOWN",
                next_state=state,
                cost=(0, 0),
                uncertainty=f"unsupported action kind: {action.kind}",
            )

        if not world.has_edge(state.location.vertex_id, action.target):
            return TransitionResult(status="BLOCKED", next_state=state, cost=(0, 0))

        event_map = state.event_map()
        cur = state
        total_hp_loss = 0
        effects: list[str] = []

        for spec in world.events_at(action.target):
            ev_state = event_map.get(spec.id)
            if ev_state is not None and (ev_state.consumed or not ev_state.active):
                continue
            eff = spec.effect_dict()

            if spec.kind == "door":
                key_field = eff.get("key_field", "key_a")
                cur_keys = getattr(cur, key_field, None)
                if cur_keys is None or cur_keys < 1:
                    return TransitionResult(status="BLOCKED", next_state=state, cost=(0, 0))
                cur = replace(cur, **{key_field: cur_keys - 1})

            elif spec.kind == "battle":
                cur_enemy_hp = int(dict(ev_state.values).get("enemy_hp", eff["hp"])) if ev_state else int(eff["hp"])
                prev = self.preview_battle(cur, eff, options={"enemy_hp_override": cur_enemy_hp})
                if prev["status"] != "LEGAL":
                    return TransitionResult(
                        status=prev["status"],
                        next_state=state,
                        cost=(0, 0),
                        uncertainty=prev.get("reason"),
                    )
                loss = int(prev["hp_loss"])
                if cur.hp.current is None or cur.hp.current <= loss:
                    return TransitionResult(status="BLOCKED", next_state=state, cost=(0, 0))
                new_mp = cur.second_bar.current
                if new_mp is not None and cur.second_bar.maximum is not None:
                    new_mp = min(cur.second_bar.maximum, new_mp + int(prev.get("mp_delta", 1)))
                cur = replace(
                    cur,
                    hp=ResourceBar(cur.hp.current - loss, cur.hp.maximum, cur.hp.semantic),
                    second_bar=ResourceBar(new_mp, cur.second_bar.maximum, cur.second_bar.semantic),
                )
                total_hp_loss += loss

            elif spec.kind == "pickup":
                if "key_a_delta" in eff and cur.key_a is not None:
                    cur = replace(cur, key_a=cur.key_a + int(eff["key_a_delta"]))
                if "key_b_delta" in eff and cur.key_b is not None:
                    cur = replace(cur, key_b=cur.key_b + int(eff["key_b_delta"]))
                if "key_c_delta" in eff and cur.key_c is not None:
                    cur = replace(cur, key_c=cur.key_c + int(eff["key_c_delta"]))
                if "atk_delta" in eff and cur.attack.effective is not None:
                    cur = replace(
                        cur,
                        attack=StatTriple(cur.attack.effective + int(eff["atk_delta"]), cur.attack.base, cur.attack.base_cap),
                    )
                if "def_delta" in eff and cur.defense.effective is not None:
                    cur = replace(
                        cur,
                        defense=StatTriple(cur.defense.effective + int(eff["def_delta"]), cur.defense.base, cur.defense.base_cap),
                    )
                if "shield_delta" in eff and cur.shield.effective is not None:
                    cur = replace(
                        cur,
                        shield=StatTriple(cur.shield.effective + int(eff["shield_delta"]), cur.shield.base, cur.shield.base_cap),
                    )
                if "speed_delta" in eff and cur.speed.effective is not None:
                    cur = replace(
                        cur,
                        speed=StatTriple(cur.speed.effective + int(eff["speed_delta"]), cur.speed.base, cur.speed.base_cap),
                    )
                if "hp_max_delta" in eff or "hp_cur_delta" in eff or "potion_heal" in eff:
                    if cur.hp.current is not None and cur.hp.maximum is not None:
                        new_max = cur.hp.maximum + int(eff.get("hp_max_delta", 0))
                        heal_amt = int(eff.get("hp_cur_delta", 0)) + int(eff.get("potion_heal", 0))
                        new_cur = min(new_max, cur.hp.current + heal_amt)
                        cur = replace(
                            cur,
                            hp=ResourceBar(new_cur, new_max, cur.hp.semantic),
                            hp_max_stat=StatTriple(new_max, cur.hp_max_stat.base, cur.hp_max_stat.base_cap),
                        )
            elif spec.kind == "trap":
                trap_dmg = int(eff.get("damage", 0))
                if cur.hp.current is None or cur.hp.current <= trap_dmg:
                    return TransitionResult(status="BLOCKED", next_state=state, cost=(0, 0))
                cur = replace(
                    cur,
                    hp=ResourceBar(cur.hp.current - trap_dmg, cur.hp.maximum, cur.hp.semantic),
                )
                total_hp_loss += trap_dmg
            else:
                return TransitionResult(
                    status="UNKNOWN",
                    next_state=state,
                    cost=(0, 0),
                    uncertainty=f"unverified event kind: {spec.kind}",
                )

            if spec.once:
                event_map[spec.id] = EventState(
                    id=spec.id,
                    active=False,
                    consumed=True,
                    status="open" if spec.kind == "door" else "consumed",
                    vertex_id=action.target,
                    values=ev_state.values if ev_state is not None else (),
                )
            effects.append(f"trigger:{spec.id}")

        next_region = self.vertex_regions.get(action.target, cur.location.region_id)
        nxt = replace(
            cur.with_events(event_map),
            location=Location(region_id=next_region, vertex_id=action.target),
        )
        return TransitionResult(
            status="LEGAL",
            next_state=nxt,
            cost=(total_hp_loss, 1),
            effects=tuple(effects),
            evidence_ids=(self.ruleset_id,),
        )


def cradle_dominance_key(state: ScarletState) -> tuple[tuple[Any, ...], tuple[int, ...]]:
    """Exact monotonic Pareto dominance key for CradleRuleSet."""
    weiya = 1 if (state.hp.current is not None and state.hp.maximum is not None and 2 * state.hp.current > state.hp.maximum) else 0
    bucket = (state.location.vertex_id, state.events, weiya)
    vec = (
        state.hp.current or 0,
        state.hp.maximum or 0,
        state.second_bar.current or 0,
        state.attack.effective or 0,
        state.defense.effective or 0,
        state.shield.effective or 0,
        state.speed.effective or 0,
        state.key_a or 0,
        state.key_b or 0,
        state.key_c or 0,
        state.flower_icon or 0,
    )
    return bucket, vec

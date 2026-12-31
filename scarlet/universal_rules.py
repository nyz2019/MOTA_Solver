"""Universal codex-driven ruleset for Chronicle of Scarlet (Challenge C1–C6 + Main/Side).

Builds directly on `datasets/scarlet/codex/` and the source-verified combat kernel
in `scarlet/cradle_rules.py`, while remaining strictly honest about unverified
enemy traits (`exact=False`, listing `unverified_skills`).
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import math
from typing import Any, Optional

from scarlet.cradle_rules import (
    VERIFIED_CRADLE_TRAITS,
    _enemy_param,
    simulate_cradle_battle,
)
from scarlet.live_save import LiveSaveSnapshot, ResidualRoomState, ScarletDatabase

# Skill names handled by `simulate_cradle_battle` or purely non-melee overworld tags
_VERIFIED_COMBAT_SKILLS = VERIFIED_CRADLE_TRAITS

# Map `equipArr` keys from codex/equips.json to hero stat keys
_EQUIP_STAT_MAP = {
    "ATK": "atk",
    "DEF": "def",
    "MDEF": "mdef",
    "SPD": "spd",
    "MAXHP": "max_hp",
    "MAXMP": "max_mp",
}


@dataclass(frozen=True)
class HeroEffectiveStats:
    """Effective combat/progression stats derived from live save + equipped codex bonuses."""

    level: int
    hp: int
    max_hp: int
    mp: int
    max_mp: int
    atk: int
    defense: int
    mdef: int
    spd: int
    exp: int
    gold: int
    blood_point: int
    hp_pool: int
    base_atk: int
    base_def: int
    base_mdef: int
    base_spd: int
    equip_bonus: dict[str, int]
    has_blood_slash: bool


@dataclass(frozen=True)
class BattleAssessment:
    """Detailed combat evaluation for one monster under current hero stats."""

    event_name: str
    enemy_id: int
    name: str
    room_id: str
    pos: tuple[int, int]
    enemy_hp: int
    enemy_max_hp: int
    exp: int
    gold: int
    loss: Optional[int]
    can_survive: bool
    exact: bool
    unverified_skills: tuple[str, ...]
    q_casts: int = 0
    q_mp_cost: int = 0
    q_net_hp_loss: Optional[int] = None
    q_hp_saved: int = 0
    q_kills_without_melee: bool = False


def compute_equip_bonuses(
    equip_slots: dict[str, Optional[str]],
    equips_codex: dict[str, Any],
) -> dict[str, int]:
    """Sum flat stat bonuses from equipped weapon and accessories."""
    totals = {"atk": 0, "def": 0, "mdef": 0, "spd": 0, "max_hp": 0, "max_mp": 0}
    for eid in equip_slots.values():
        if not eid:
            continue
        entry = equips_codex.get(str(eid))
        if not isinstance(entry, dict):
            continue
        arr = entry.get("equipArr") or {}
        if not isinstance(arr, dict):
            continue
        for k, val in arr.items():
            mapped = _EQUIP_STAT_MAP.get(str(k).upper())
            if mapped and isinstance(val, (int, float)):
                totals[mapped] += int(val)
    return totals


def compute_hero_effective_stats(
    snapshot: LiveSaveSnapshot,
    db: ScarletDatabase,
    *,
    override_equip: Optional[dict[str, Optional[str]]] = None,
) -> HeroEffectiveStats:
    """Compute effective hero stats by combining live save base stats with equipped codex bonuses."""
    equips_codex = db.get_codex("equips").get("entries", {})
    active_equip = override_equip if override_equip is not None else snapshot.equip
    bonus = compute_equip_bonuses(active_equip, equips_codex)
    st = snapshot.stats

    base_atk = int(st.get("atk", 0))
    base_def = int(st.get("def", 0))
    base_mdef = int(st.get("mdef", 0))
    base_spd = int(st.get("spd", 0))
    max_hp = int(st.get("max_hp", 0)) + bonus["max_hp"]
    max_mp = int(st.get("max_mp", 0)) + bonus["max_mp"]
    hp = min(int(st.get("hp", 0)), max_hp) if max_hp > 0 else int(st.get("hp", 0))
    mp = min(int(st.get("mp", 0)), max_mp) if max_mp > 0 else int(st.get("mp", 0))

    has_q = ("10002" in snapshot.skills) or ("10002" in snapshot.skills_ready)
    return HeroEffectiveStats(
        level=int(st.get("level", 1)),
        hp=hp,
        max_hp=max_hp,
        mp=mp,
        max_mp=max_mp,
        atk=base_atk + bonus["atk"],
        defense=base_def + bonus["def"],
        mdef=base_mdef + bonus["mdef"],
        spd=base_spd + bonus["spd"],
        exp=int(st.get("exp", 0)),
        gold=int(st.get("gold", 0)),
        blood_point=int(st.get("blood_point", 0)),
        hp_pool=int(st.get("hp_pool", 0)),
        base_atk=base_atk,
        base_def=base_def,
        base_mdef=base_mdef,
        base_spd=base_spd,
        equip_bonus=bonus,
        has_blood_slash=has_q,
    )


def get_level_entry(level: int, db: ScarletDatabase) -> Optional[dict[str, Any]]:
    levels = db.get_codex("levels").get("entries", {})
    entry = levels.get(str(level))
    return entry if isinstance(entry, dict) else None


def forecast_next_level(hero: HeroEffectiveStats, db: ScarletDatabase) -> dict[str, Any]:
    """Return EXP needed for next level and the exact stat gains upon leveling up."""
    entry = get_level_entry(hero.level, db)
    if entry is None:
        return {"at_max_level": True, "exp_to_next": 0, "gains": {}}
    exp_max = int(entry.get("expmax", 0) or 0)
    if exp_max <= 0:
        return {"at_max_level": True, "exp_to_next": 0, "gains": {}}
    needed = max(0, exp_max - hero.exp)
    gains = {
        "atk": int(entry.get("atkup", 0) or 0),
        "def": int(entry.get("defup", 0) or 0),
        "mdef": int(entry.get("mdefup", 0) or 0),
        "spd": int(entry.get("spdup", 0) or 0),
        "max_hp": int(entry.get("maxhpup", 0) or 0),
        "talent_point": int(entry.get("talentpointup", 0) or 0),
    }
    return {
        "at_max_level": False,
        "current_level": hero.level,
        "next_level": hero.level + 1,
        "exp_current": hero.exp,
        "exp_max": exp_max,
        "exp_to_next": needed,
        "gains": gains,
    }


def apply_exp_gain(hero: HeroEffectiveStats, exp_gain: int, db: ScarletDatabase) -> tuple[HeroEffectiveStats, int]:
    """Simulate EXP gain and any resulting immediate level-ups."""
    if exp_gain <= 0:
        return hero, 0
    cur = hero
    new_exp = cur.exp + exp_gain
    levels_gained = 0
    while True:
        entry = get_level_entry(cur.level, db)
        if entry is None:
            break
        exp_max = int(entry.get("expmax", 0) or 0)
        if exp_max <= 0 or new_exp < exp_max:
            break
        new_exp -= exp_max
        atk_up = int(entry.get("atkup", 0) or 0)
        def_up = int(entry.get("defup", 0) or 0)
        mdef_up = int(entry.get("mdefup", 0) or 0)
        spd_up = int(entry.get("spdup", 0) or 0)
        hp_up = int(entry.get("maxhpup", 0) or 0)
        cur = replace(
            cur,
            level=cur.level + 1,
            atk=cur.atk + atk_up,
            defense=cur.defense + def_up,
            mdef=cur.mdef + mdef_up,
            spd=cur.spd + spd_up,
            max_hp=cur.max_hp + hp_up,
            hp=cur.hp + hp_up,
            base_atk=cur.base_atk + atk_up,
            base_def=cur.base_def + def_up,
            base_mdef=cur.base_mdef + mdef_up,
            base_spd=cur.base_spd + spd_up,
        )
        levels_gained += 1
    return replace(cur, exp=new_exp), levels_gained


def _parse_skill_float(param: Any, default: float = 0.0) -> float:
    if isinstance(param, (int, float)):
        return float(param)
    if isinstance(param, str):
        s = param.strip().rstrip("%")
        try:
            v = float(s)
            return v / 100.0 if "%" in param else v
        except ValueError:
            return default
    return default


def compute_room_aura_context(room: ResidualRoomState, static_room: Optional[dict[str, Any]] = None) -> tuple[float, int]:
    """Compute `(aura_max_hp_bonus, remnant_kills_on_map)` for a room's current live state."""
    aura_by_name: dict[str, float] = {}
    for m in room.monsters:
        skills = m.get("skills") or {}
        if "不屈号令" in skills:
            raw = skills["不屈号令"]
            val = _parse_skill_float(raw, 0.50)
            if val > 2.0:
                val /= 100.0
            key = str(m.get("name") or m.get("enemy_id") or "")
            aura_by_name[key] = max(aura_by_name.get(key, 0.0), val)
    aura_bonus = sum(aura_by_name.values())

    remnant_kills = 0
    if static_room is not None:
        alive_events = {str(m.get("event") or "") for m in room.monsters}
        for m in static_room.get("monsters", ()):
            if m.get("easy_only"):
                continue
            name = str(m.get("name") or "")
            ev_name = str(m.get("event") or "")
            if "遗骸" in name and ev_name and ev_name not in alive_events:
                remnant_kills += 1
    return aura_bonus, remnant_kills


def _monster_to_cradle_enemy(monster: dict[str, Any]) -> tuple[dict[str, Any], tuple[str, ...]]:
    skills = monster.get("skills") or {}
    traits = list(skills.keys()) if isinstance(skills, dict) else []
    unverified = tuple(sorted(t for t in traits if t not in _VERIFIED_COMBAT_SKILLS))

    enemy: dict[str, Any] = {
        "name": str(monster.get("name") or ""),
        "hp": int(monster.get("hp", 1) or 1),
        "attack": int(monster.get("atk", 0) or 0),
        "defense": int(monster.get("def", 0) or 0),
        "def": int(monster.get("def", 0) or 0),
        "speed": int(monster.get("spd", 1) or 1),
        "mp": int(monster.get("mp", 0) or 0),
        "traits": traits,
    }
    # Extract explicit numeric parameters from `skills` when available
    if isinstance(skills, dict):
        if "虚张声势" in skills:
            v = _parse_skill_float(skills["虚张声势"], 0.30)
            enemy["swagger_ratio"] = v / 100.0 if v > 2.0 else v
        if "淬火之刃" in skills:
            enemy["quench_bonus"] = int(_parse_skill_float(skills["淬火之刃"], 5.0))
        if "迅翼追击" in skills:
            v = _parse_skill_float(skills["迅翼追击"], 0.20)
            enemy["swift_wing_ratio"] = v / 100.0 if v > 2.0 else v
        if "枯朽腐骨" in skills:
            v = _parse_skill_float(skills["枯朽腐骨"], 0.25)
            enemy["kuxiu_ratio"] = v / 100.0 if v > 2.0 else v
        if "荆棘环身" in skills:
            v = _parse_skill_float(skills["荆棘环身"], 0.25)
            enemy["thorns_ratio"] = v / 100.0 if v > 2.0 else v
        if "撕咬" in skills:
            v = _parse_skill_float(skills["撕咬"], 0.20)
            enemy["bite_ratio"] = v / 100.0 if v > 2.0 else v
        if "以太秘剑" in skills:
            v = _parse_skill_float(skills["以太秘剑"], 0.50)
            enemy["ether_blade_ratio"] = v / 100.0 if v > 2.0 else v
    return enemy, unverified


def compute_q_blood_slash_values(
    hero: HeroEffectiveStats,
    enemy: dict[str, Any],
    *,
    enemy_phys_res: float = 0.0,
) -> tuple[int, int]:
    """Compute `(enemy_damage, hero_heal)` for 1 cast of `Q` 【血嗜斩】 (`10002`)."""
    traits = set(enemy.get("traits") or ())
    weiya = hero.hp * 2 > hero.max_hp
    if weiya:
        raw_dmg = 1.65 * hero.atk + 0.005 * hero.max_hp
        heal = math.floor(0.75 * hero.atk)
    else:
        raw_dmg = 1.25 * hero.atk
        heal = math.floor(1.50 * hero.atk + 0.0125 * hero.max_hp)

    if "命落终影" in traits:
        return 0, heal

    if "盾牌格挡" in traits:
        sb_flat = float(_enemy_param(enemy, "shield_block_flat", 3.0))
        sb_def_ratio = float(_enemy_param(enemy, "shield_block_def_ratio", 0.25))
        raw_dmg = max(0.0, raw_dmg - (sb_flat + int(enemy.get("def", 0)) * sb_def_ratio))

    raw_dmg = max(0.0, raw_dmg * (1.0 - enemy_phys_res))

    if "枯朽腐骨" in traits:
        kuxiu_ratio = float(_enemy_param(enemy, "kuxiu_ratio", 0.25))
        raw_dmg *= 1.0 + kuxiu_ratio

    return max(0, math.floor(raw_dmg)), heal


def assess_monster_combat(
    hero: HeroEffectiveStats,
    monster: dict[str, Any],
    *,
    room_id: str,
    aura_max_hp_bonus: float = 0.0,
    remnant_kills_on_map: int = 0,
    evaluate_q_chip: bool = True,
) -> BattleAssessment:
    """Evaluate melee battle loss and optional Q-skill chip savings for a monster."""
    enemy, unverified = _monster_to_cradle_enemy(monster)
    base_max_hp = int(enemy["hp"])
    scaled_max_hp = int(math.floor(base_max_hp * (1.0 + aura_max_hp_bonus)))
    runtime = monster.get("runtime") or {}
    cur_hp = int(runtime["hp"]) if isinstance(runtime.get("hp"), (int, float)) else scaled_max_hp
    phys_res = float(monster.get("phys_res", 0.0) or 0.0)

    loss = simulate_cradle_battle(
        hero_atk=hero.atk,
        hero_def=hero.defense,
        hero_shield=hero.mdef,
        hero_speed=hero.spd,
        enemy=enemy,
        enemy_hp=cur_hp,
        enemy_max_hp=base_max_hp,
        enemy_phys_res=phys_res,
        aura_max_hp_bonus=aura_max_hp_bonus,
        remnant_kills_on_map=remnant_kills_on_map,
    )

    q_casts = 0
    q_mp_cost = 0
    q_net_hp_loss: Optional[int] = loss
    q_hp_saved = 0
    q_kills_only = False

    if evaluate_q_chip and hero.has_blood_slash and hero.mp >= 2 and "命落终影" not in set(enemy["traits"]):
        max_casts = min(hero.mp // 2, 3)
        sim_hp = hero.hp
        sim_enemy_hp = cur_hp
        total_healed = 0
        best_net = loss if loss is not None else 10**12
        for casts in range(1, max_casts + 1):
            tmp_hero = replace(hero, hp=sim_hp)
            q_dmg, q_heal = compute_q_blood_slash_values(tmp_hero, enemy, enemy_phys_res=phys_res)
            if q_dmg <= 0:
                break
            sim_enemy_hp = max(0, sim_enemy_hp - q_dmg)
            healed_actual = min(hero.max_hp - sim_hp, q_heal)
            sim_hp += healed_actual
            total_healed += healed_actual
            if sim_enemy_hp == 0:
                net_loss = -total_healed
                if net_loss < best_net:
                    best_net = net_loss
                    q_casts = casts
                    q_mp_cost = casts * 2
                    q_net_hp_loss = net_loss
                    q_hp_saved = (loss - net_loss) if loss is not None else max(0, total_healed)
                    q_kills_only = True
                break
            rem_loss = simulate_cradle_battle(
                hero_atk=hero.atk,
                hero_def=hero.defense,
                hero_shield=hero.mdef,
                hero_speed=hero.spd,
                enemy=enemy,
                enemy_hp=sim_enemy_hp,
                enemy_max_hp=base_max_hp,
                enemy_phys_res=phys_res,
                aura_max_hp_bonus=aura_max_hp_bonus,
                remnant_kills_on_map=remnant_kills_on_map,
            )
            if rem_loss is not None and rem_loss < sim_hp:
                net_loss = rem_loss - total_healed
                if net_loss < best_net:
                    best_net = net_loss
                    q_casts = casts
                    q_mp_cost = casts * 2
                    q_net_hp_loss = net_loss
                    q_hp_saved = (loss - net_loss) if loss is not None else 0
                    q_kills_only = False

    pos_raw = monster.get("live_pos") or monster.get("pos") or (0, 0)
    pos = (int(pos_raw[0]), int(pos_raw[1]))
    can_survive = (loss is not None and loss < hero.hp) or (
        q_casts > 0 and q_net_hp_loss is not None and q_net_hp_loss < hero.hp
    )

    return BattleAssessment(
        event_name=str(monster.get("event") or ""),
        enemy_id=int(monster.get("enemy_id", 0) or 0),
        name=str(monster.get("name") or ""),
        room_id=room_id,
        pos=pos,
        enemy_hp=cur_hp,
        enemy_max_hp=scaled_max_hp,
        exp=int(monster.get("exp", 0) or 0),
        gold=int(monster.get("gold", 0) or 0),
        loss=loss,
        can_survive=can_survive,
        exact=len(unverified) == 0,
        unverified_skills=unverified,
        q_casts=q_casts,
        q_mp_cost=q_mp_cost,
        q_net_hp_loss=q_net_hp_loss,
        q_hp_saved=q_hp_saved,
        q_kills_without_melee=q_kills_only,
    )

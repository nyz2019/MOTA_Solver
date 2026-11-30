"""Verified deterministic RuleSet plugin for 《绯红编年史》 Challenge Mode 《王女摇篮》 (Multi-Room Middle Ruins).

Mechanics implemented here are strictly grounded in extracted Codex/UI text
and controlled Steam-offline observations (build 21255699):
- Unified ATB turn-order rule (`compute_atb_enemy_attacks`):
  - When `enemy_speed > hero_speed`: simultaneous ATB tick ties break in enemy's favor:
    `enemy_attacks = (hits_needed * enemy_speed) // hero_speed`.
  - When `enemy_speed <= hero_speed`: hero wins exact-tick ties:
    `enemy_attacks = max(0, ceil(hits_needed * enemy_speed / hero_speed) - 1)`.
  Verified at 0 error across all vanilla fights (`绿色蒂蒂姆`, `红色蒂蒂姆`, `大型蒂蒂姆`)
  AND exact-tick `暗影魔蝠` `[7,4]` after `Q` (`10*7/5=14.0 -> 14` hits = `296` HP loss,
  live `360 -> 64`) as well as previewed `青年魔蝠` tie cases (`5937` and `2958`).
- Vanilla ATB combat (`min_hero_hit=0`, `floor`, `flat_once` shield), verified 0.0 MAE
  via `scarlet/rule_learner.py`.
- 【迅翼追击】 (`extra_ratio=0.20` on `暗影魔蝠`):
  `hp_loss = max(0, round(enemy_attacks * max(0, enemy_atk - hero_def) * (1 + extra_ratio)) - hero_shield)`
  verified 8/8 exact integer match across Upper, Main, East, South (`296` post-`Q` tie), and North preview (`377`).
- Post-battle MP recovery: `+1` MP (capped at `second_bar.max`) on combat kills.
  No MP recovery on overworld skill kills.
- Map skill `Q` 【血嗜斩】 (2 MP, 1-tile range, ignores enemy DEF):
  - 【威压】 (`2 * hp.current > hp.max`): damage `floor(1.65 * atk + 0.005 * hp_max)`,
    heal `floor(0.75 * atk)`.
  - Non-【威压】 (`2 * hp.current <= hp.max`): damage `floor(1.25 * atk)`,
    heal `floor(1.50 * atk + 0.0125 * hp_max)`.
- 【枯朽腐骨】 (`+25%` map skill `Q` damage taken): `damage = floor(base_dmg * 1.25)`, verified 5/5
  across `远古遗骸` and `武装遗骸`.
- Blood Point (`F -> Left -> Space`): `+floor(0.20 * hp_max)` HP, `-1` flower, verified at BOTH
  `hp_max=1100` (`+220`) and `hp_max=1200` (`+240`).
- Unverified monster traits (`盾牌格挡`, `淬火之刃` melee, `虚张声势`, `焰火飞星`,
  `青年魔蝠` 25% melee without live battle death) explicitly return `UNKNOWN`.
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

VERIFIED_SWIFT_WING_MONSTERS = {"暗影魔蝠"}
VERIFIED_KUXIU_TRAIT = "枯朽腐骨"
UNVERIFIED_MELEE_TRAITS = {"盾牌格挡", "淬火之刃", "虚张声势", "焰火飞星"}
UNVERIFIED_SKILL_TRAITS = {"盾牌格挡", "虚张声势", "焰火飞星"}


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
        completeness=raw.get("completeness", "verified_for_cradle_middle_multiroom"),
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
        evidence_level="observed_and_codex_verified",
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
    hero_hit = math.floor(max(0, hero_atk - enemy_def) * (1.0 - enemy_phys_res))
    if hero_hit <= 0:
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
    """Compute exact HP loss for 【迅翼追击】 (`20%` verified 8/8 on `暗影魔蝠`)."""
    hero_hit = max(0, hero_atk - enemy_def)
    if hero_hit <= 0:
        return None
    hits_needed = math.ceil(enemy_hp / hero_hit)
    enemy_attacks = compute_atb_enemy_attacks(hits_needed, hero_speed, enemy_speed)
    enemy_hit = max(0, enemy_atk - hero_def)
    if enemy_hit <= 0:
        return 0
    total_raw = enemy_attacks * enemy_hit * (1.0 + extra_ratio)
    return max(0, round(total_raw) - hero_shield)


def compute_blood_slash(state: ScarletState, *, kuxiu: bool = False) -> tuple[int, int]:
    """Compute `(enemy_damage, hero_heal)` for `Q` 【血嗜斩】 under current HP & ATK."""
    assert state.attack.effective is not None
    assert state.hp.current is not None and state.hp.maximum is not None
    atk = state.attack.effective
    hp_max = state.hp.maximum
    weiya = state.hp.current * 2 > hp_max
    if weiya:
        dmg = math.floor(1.65 * atk + 0.005 * hp_max)
        heal = math.floor(0.75 * atk)
    else:
        dmg = math.floor(1.25 * atk)
        heal = math.floor(1.50 * atk + 0.0125 * hp_max)
    if kuxiu:
        dmg = math.floor(dmg * 1.25)
    return dmg, heal


class CradleRuleSet(RuleSet):
    """Holdout-verified RuleSet plugin for Challenge Mode 《王女摇篮》 Multi-Room Middle Ruins."""

    ruleset_id = "scarlet-cradle-v3-mid-multiroom"
    verified = True
    model_scope = (
        "verified vanilla ATB combat with exact speed tie-break, 迅翼追击(20% on 暗影魔蝠), "
        "Q【血嗜斩】(+威压/-威压), 枯朽腐骨(+25% Q damage), +1 battle MP recovery, "
        "doors/keys/gems/potions across Main/East/South/North rooms, and F blood point (+floor(0.20*hp_max))"
    )
    proof_assumptions = (
        "vanilla combat verified 0.0 MAE across Upper + Middle (绿色蒂蒂姆, 红色蒂蒂姆, 大型蒂蒂姆)",
        "ATB speed tie-break verified exact on [7,4] post-Q 暗影魔蝠 (14 hits = 296) and 青年魔蝠 previews (5937, 2958)",
        "blood slash Q + 枯朽腐骨 verified 5/5 exact across 远古遗骸 and 武装遗骸",
        "blood point F verified at both hp_max=1100 (+220) and hp_max=1200 (+240)",
        "unverified enemy traits (盾牌格挡, 淬火之刃 melee, 虚张声势, 焰火飞星, 青年魔蝠 25% melee) return UNKNOWN",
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
        opts = options or {}
        enemy_hp = int(opts.get("enemy_hp_override", enemy["hp"]))
        res_raw = enemy.get("resistances")
        res_map = dict(res_raw) if isinstance(res_raw, (dict, tuple, list)) else {}

        melee_traits = [t for t in traits if t != VERIFIED_KUXIU_TRAIT]

        if not melee_traits:
            loss = compute_cradle_vanilla_battle_loss(
                hero_atk=state.attack.effective,
                hero_def=state.defense.effective,
                hero_shield=state.shield.effective or 0,
                hero_speed=state.speed.effective or 1,
                enemy_hp=enemy_hp,
                enemy_atk=int(enemy["attack"]),
                enemy_def=int(enemy["defense"]),
                enemy_speed=int(enemy.get("speed", 5)),
                enemy_phys_res=float(res_map.get("physical", 0.0) or 0.0),
            )
            if loss is None:
                return {"status": "BLOCKED", "hp_loss": None, "reason": "cannot damage enemy"}
            return {"status": "LEGAL", "hp_loss": loss, "mp_delta": 1, "ruleset_id": self.ruleset_id}

        if melee_traits == ["迅翼追击"] and (
            enemy.get("name") in VERIFIED_SWIFT_WING_MONSTERS or "swift_wing_ratio" in enemy
        ):
            extra_ratio = float(enemy.get("swift_wing_ratio", 0.20))
            loss = compute_swift_wing_battle_loss(
                hero_atk=state.attack.effective,
                hero_def=state.defense.effective,
                hero_shield=state.shield.effective or 0,
                hero_speed=state.speed.effective or 1,
                enemy_hp=enemy_hp,
                enemy_atk=int(enemy["attack"]),
                enemy_def=int(enemy["defense"]),
                enemy_speed=int(enemy.get("speed", 7)),
                extra_ratio=extra_ratio,
            )
            if loss is None:
                return {"status": "BLOCKED", "hp_loss": None, "reason": "cannot damage enemy"}
            return {"status": "LEGAL", "hp_loss": loss, "mp_delta": 1, "ruleset_id": self.ruleset_id}

        return {
            "status": "UNKNOWN",
            "ruleset_id": self.ruleset_id,
            "reason": f"unverified enemy traits: {traits}",
        }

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
        unverified_for_q = traits & UNVERIFIED_SKILL_TRAITS
        if unverified_for_q:
            return TransitionResult(
                status="UNKNOWN",
                next_state=state,
                cost=(0, 0),
                uncertainty=f"map skill vs trait {sorted(unverified_for_q)} not yet closed-loop verified",
            )

        has_kuxiu = VERIFIED_KUXIU_TRAIT in traits
        emap = state.event_map()
        ev_state = emap.get(spec.id)
        cur_enemy_hp = int(dict(ev_state.values).get("enemy_hp", eff["hp"])) if ev_state else int(eff["hp"])
        dmg, heal = compute_blood_slash(state, kuxiu=has_kuxiu)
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

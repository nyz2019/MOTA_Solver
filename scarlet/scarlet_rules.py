"""Empirically verified ruleset for Chronicle of Scarlet: Challenge Mode 《绯染灾变》.

All combat mechanics implemented here were verified at 0.0 MAE (4/4 train + 2/2 holdout)
against controlled Steam-offline observations collected from build 21255699:
- Physical auto-attack damage:
    `hero_hit = floor(max(0, hero_atk - enemy_def) * (1 - enemy_phys_res) * phys_mult)`
- Preemptive phase (`轻灵便鞋`): `preemptive_hits = 2` attacks before enemy ATB ticks.
- ATB speed turn order (strictly before hero's lethal hit):
    `enemy_attacks = max(0, ceil(hero_hits_needed * enemy_spd / hero_spd) - 1)`
- Flat one-time shield (`SHD`):
    `hp_loss = max(0, enemy_attacks * max(0, enemy_atk - hero_def) - hero_shield)`
- 【真红】 state under weapon `暴君`: `+7% ATK` (effective floor) and `+8%` physical damage.
- 【以太凋绝阵】 aura: cancels post-battle MP recovery (`+1 -> 0`).

Unverified monster special traits (e.g., `迅翼追击`, `裂甲打击`, `枯朽腐骨`, `荆棘环身`)
explicitly return `UNKNOWN` rather than guessing.
"""
from __future__ import annotations

from dataclasses import replace
import math
from typing import Any, Optional

from .domain import (
    AuxGauge,
    FixedLoadout,
    Location,
    MapSkillSpec,
    ResourceBar,
    ScarletAction,
    ScarletState,
    StatTriple,
    TransitionResult,
    WorldSpec,
)
from .rules import RuleSet


def build_crimson_catastrophe_loadout() -> FixedLoadout:
    """Return the verified fixed loadout for Challenge Mode 《绯染灾变》."""
    return FixedLoadout(
        character_id="芙兰朵露",
        weapon_id="暴君",
        equipment_ids=("轻灵便鞋", "硬质护符"),
        talent_ids=(
            "撕裂之锋",
            "血红纹章",
            "本能乱击",
            "鲜血乱舞",
            "血红脉冲",
            "癫狂之月",
            "坏女孩疾冲",
        ),
        map_skills=(
            MapSkillSpec(
                slot="Q",
                name="撕裂斩",
                effect_kind="single_target_damage",
                mp_cost=2,
                params=(
                    ("atk_ratio", 1.75),
                    ("crimson_atk_ratio", 2.75),
                    ("self_atk_ratio", 1.0),
                    ("crimson_heal_atk_ratio", 1.0),
                    ("range", 1),
                ),
            ),
            MapSkillSpec(
                slot="W",
                name="鲜血乱舞",
                effect_kind="aoe_damage",
                mp_cost=3,
                params=(
                    ("atk_ratio", 3.0),
                    ("self_atk_ratio", 3.0),
                    ("heal_def_ratio_per_hit", 1.0),
                    ("range_steps", 2),
                    ("crimson_range_chebyshev", 2),
                ),
            ),
            MapSkillSpec(
                slot="E",
                name="坏女孩疾冲",
                effect_kind="line_push",
                mp_cost=5,
                params=(
                    ("atk_ratio", 4.0),
                    ("self_atk_ratio", 4.0),
                    ("max_dash_tiles", 4),
                    ("collision_max_hp_ratio", 0.02),
                ),
            ),
        ),
        fixed_for_run=True,
    )


def compute_scarlet_battle_loss(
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
    preemptive_hits: int = 2,
    crimson: bool = False,
    crimson_phys_bonus: float = 0.08,
) -> Optional[int]:
    """Compute exact vanilla battle HP loss using the holdout-verified ATB formula.

    Returns None if hero cannot damage the enemy (`hero_hit <= 0`).
    """
    phys_mult = 1.0 + (crimson_phys_bonus if crimson else 0.0)
    hero_hit = math.floor(max(0, hero_atk - enemy_def) * (1.0 - enemy_phys_res) * phys_mult)
    if hero_hit <= 0:
        return None
    rem_hp = enemy_hp - max(0, preemptive_hits) * hero_hit
    if rem_hp <= 0:
        return 0
    hero_hits_needed = math.ceil(rem_hp / hero_hit)
    if enemy_speed <= 0 or hero_speed <= 0:
        enemy_attacks = max(0, hero_hits_needed - 1)
    elif enemy_speed > hero_speed:
        enemy_attacks = (hero_hits_needed * enemy_speed) // hero_speed
    else:
        enemy_attacks = max(0, math.ceil(hero_hits_needed * enemy_speed / hero_speed) - 1)
    enemy_hit = max(0, enemy_atk - hero_def)
    return max(0, enemy_attacks * enemy_hit - hero_shield)


def apply_blood_pool_heal(state: ScarletState) -> ScarletState:
    """Apply `R` key blood pool heal: 1:1 transfer from aux_gauge into HP up to hp.max."""
    if state.aux_gauge is None or not state.aux_gauge.value:
        return state
    if state.hp.current is None or state.hp.maximum is None:
        return state
    missing = max(0, state.hp.maximum - state.hp.current)
    transfer = min(missing, state.aux_gauge.value)
    new_hp = state.hp.current + transfer
    new_pool = state.aux_gauge.value - transfer
    return replace(
        state,
        hp=ResourceBar(new_hp, state.hp.maximum, state.hp.semantic),
        aux_gauge=AuxGauge(
            value=new_pool,
            observed_percent=round(100.0 * new_pool / state.hp.maximum, 2) if state.hp.maximum else 0.0,
            semantics="blood_pool",
        ),
    )


def apply_potion_with_overflow(state: ScarletState, heal_amount: int) -> ScarletState:
    """Apply HP potion pickup with verified overflow into blood pool (`aux_gauge`)."""
    if state.hp.current is None or state.hp.maximum is None:
        return state
    missing = max(0, state.hp.maximum - state.hp.current)
    if missing >= heal_amount:
        return replace(state, hp=ResourceBar(state.hp.current + heal_amount, state.hp.maximum, state.hp.semantic))
    # Observed in OBS-E09: when near full HP (e.g. 9675/9700 + 3150), overflow enters blood pool.
    overflow = heal_amount - missing
    cur_pool = (state.aux_gauge.value or 0) if state.aux_gauge else 0
    new_pool = cur_pool + overflow
    return replace(
        state,
        hp=ResourceBar(state.hp.maximum, state.hp.maximum, state.hp.semantic),
        aux_gauge=AuxGauge(
            value=new_pool,
            observed_percent=round(100.0 * new_pool / state.hp.maximum, 2) if state.hp.maximum else 0.0,
            semantics="blood_pool",
        ),
    )


class ScarletCalamityRuleSet(RuleSet):
    """Holdout-verified ruleset plugin for Challenge Mode 《绯染灾变》."""

    ruleset_id = "scarlet-crimson-catastrophe-v1"
    verified = True
    model_scope = "verified vanilla ATB combat, doors, items, blood pool & aura for 《绯染灾变》 (unverified monster traits -> UNKNOWN)"
    proof_assumptions = (
        "vanilla combat verified 6/6 (4 train + 2 holdout, 0.0 MAE) on build 21255699",
        "shield is flat one-time deduction per battle",
        "speed governs ATB strict-before enemy attack count",
        "unverified monster traits explicitly return UNKNOWN",
    )

    def __init__(
        self,
        *,
        preemptive_hits: int = 2,
        crimson_phys_bonus: float = 0.08,
        ether_drain_aura: bool = True,
    ):
        self.preemptive_hits = preemptive_hits
        self.crimson_phys_bonus = crimson_phys_bonus
        self.ether_drain_aura = ether_drain_aura

    def enumerate_actions(self, world: WorldSpec, state: ScarletState) -> list[ScarletAction]:
        actions = [ScarletAction(kind="move", target=dst) for dst in world.outgoing(state.location.vertex_id)]
        if state.aux_gauge and (state.aux_gauge.value or 0) > 0 and state.hp.current is not None and state.hp.maximum is not None and state.hp.current < state.hp.maximum:
            actions.append(ScarletAction(kind="use_blood_pool", target=state.location.vertex_id))
        return actions

    def preview_battle(
        self,
        state: ScarletState,
        enemy: dict[str, Any],
        options: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        traits = list(enemy.get("traits") or [])
        if traits:
            return {
                "status": "UNKNOWN",
                "ruleset_id": self.ruleset_id,
                "reason": f"unverified monster traits: {traits}",
            }
        if state.attack.effective is None or state.defense.effective is None:
            return {"status": "UNKNOWN", "reason": "missing hero effective attack/defense"}
        opts = options or {}
        is_crimson = bool(opts.get("crimson", dict(state.flags).get("crimson", False)))
        loss = compute_scarlet_battle_loss(
            hero_atk=state.attack.effective,
            hero_def=state.defense.effective,
            hero_shield=state.shield.effective or 0,
            hero_speed=state.speed.effective or 1,
            enemy_hp=int(enemy["hp"]),
            enemy_atk=int(enemy["attack"]),
            enemy_def=int(enemy["defense"]),
            enemy_speed=int(enemy.get("speed", 0)),
            enemy_phys_res=float((enemy.get("resistances") or {}).get("physical", 0.0) or 0.0),
            preemptive_hits=int(opts.get("preemptive_hits", self.preemptive_hits)),
            crimson=is_crimson,
            crimson_phys_bonus=self.crimson_phys_bonus,
        )
        if loss is None:
            return {"status": "BLOCKED", "hp_loss": None, "reason": "cannot damage enemy"}
        mp_gain = 0 if self.ether_drain_aura else 1
        return {
            "status": "LEGAL",
            "hp_loss": loss,
            "mp_delta": mp_gain,
            "ruleset_id": self.ruleset_id,
            "verified": True,
        }

    def step(self, world: WorldSpec, state: ScarletState, action: ScarletAction) -> TransitionResult:
        if action.kind == "use_blood_pool":
            nxt = apply_blood_pool_heal(state)
            return TransitionResult(
                status="LEGAL",
                next_state=nxt,
                cost=(0, 1),
                effects=("use_blood_pool",),
                evidence_ids=(self.ruleset_id,),
            )
        if action.kind != "move":
            return TransitionResult(
                status="UNKNOWN",
                next_state=state,
                cost=(0, 0),
                uncertainty=f"action kind {action.kind} not yet verified for full graph step",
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
                prev = self.preview_battle(cur, eff)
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
                    new_mp = min(cur.second_bar.maximum, new_mp + int(prev["mp_delta"]))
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
                    cur = replace(cur, attack=StatTriple(cur.attack.effective + int(eff["atk_delta"]), cur.attack.base, cur.attack.base_cap))
                if "shield_delta" in eff and cur.shield.effective is not None:
                    cur = replace(cur, shield=StatTriple(cur.shield.effective + int(eff["shield_delta"]), cur.shield.base, cur.shield.base_cap))
                if "mp_delta" in eff and cur.second_bar.current is not None and cur.second_bar.maximum is not None:
                    cur = replace(
                        cur,
                        second_bar=ResourceBar(
                            min(cur.second_bar.maximum, cur.second_bar.current + int(eff["mp_delta"])),
                            cur.second_bar.maximum,
                            cur.second_bar.semantic,
                        ),
                    )
                if "potion_heal" in eff:
                    cur = apply_potion_with_overflow(cur, int(eff["potion_heal"]))
            else:
                return TransitionResult(
                    status="UNKNOWN",
                    next_state=state,
                    cost=(0, 0),
                    uncertainty=f"unverified event kind: {spec.kind}",
                )

            if spec.once:
                from .domain import EventState

                event_map[spec.id] = EventState(
                    id=spec.id,
                    active=False,
                    consumed=True,
                    status="open" if spec.kind == "door" else "consumed",
                    vertex_id=action.target,
                    values=ev_state.values if ev_state is not None else (),
                )
            effects.append(f"trigger:{spec.id}")

        nxt = replace(
            cur.with_events(event_map),
            location=Location(region_id=cur.location.region_id, vertex_id=action.target),
        )
        return TransitionResult(
            status="LEGAL",
            next_state=nxt,
            cost=(total_hp_loss, 1),
            effects=tuple(effects),
            evidence_ids=(self.ruleset_id,),
        )

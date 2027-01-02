"""Optional PyO3/Rust acceleration bridge for Chronicle of Scarlet (`scarlet/`).

Provides:
- Automatic graceful fallback to pure Python when `_rust_core` is not compiled
  (e.g., on Windows machines without a local Rust toolchain) or when
  `SCARLET_DISABLE_RUST=1` is set.
- Bit-for-bit encoding of `WorldSpec` + `CradleRuleSet` into `ScarletRustWorld`.
- Independent Python `replay_actions` cross-verification of every returned Rust plan.
"""
from __future__ import annotations

from dataclasses import replace
import json
import os
from typing import Any, Optional

from .cradle_rules import (
    UNVERIFIED_SKILL_TRAITS,
    VERIFIED_CRADLE_TRAITS,
    VERIFIED_KUXIU_TRAIT,
    VERIFIED_SWIFT_WING_MONSTERS,
    CradleRuleSet,
    _enemy_param,
)
from .domain import (
    EventState,
    Location,
    PlanResult,
    ResourceBar,
    ScarletAction,
    ScarletState,
    StatTriple,
    WorldSpec,
)
from .solver import replay_actions


def _try_import_scarlet_rust():
    if os.environ.get("SCARLET_DISABLE_RUST") in ("1", "true", "TRUE"):
        return None
    try:
        from . import _rust_core  # type: ignore[attr-defined]
        return _rust_core
    except ImportError:
        return None


_EXT = _try_import_scarlet_rust()
HAS_SCARLET_RUST: bool = _EXT is not None

_KEY_SLOT_MAP = {"key_a": 0, "key_b": 1, "key_c": 2}
# Full C1-Relic v4 trait set implemented natively in rust/scarlet_rs.
_RUST_SUPPORTED_TRAITS = VERIFIED_CRADLE_TRAITS


def is_rust_supported_for_cradle(world: WorldSpec) -> bool:
    """Return True if every battle event in `world` uses only traits implemented in `scarlet_rs`."""
    if not HAS_SCARLET_RUST or len(world.event_specs) > 128:
        return False
    for spec in world.event_specs:
        if spec.kind != "battle":
            continue
        eff = spec.effect_dict()
        traits = set(eff.get("traits") or ())
        if not traits.issubset(_RUST_SUPPORTED_TRAITS):
            return False
    return True


def encode_cradle_v4_trait_ints(
    eff: dict[str, Any],
    *,
    aura_max_hp_bonus: float = 0.0,
    remnant_kills: int = 0,
) -> list[int]:
    """Encode a battle event dict into the 21-int `CradleV4Traits` vector for `scarlet._rust_core`."""
    traits = set(eff.get("traits") or ())
    return [
        int(_enemy_param(eff, "mp", 0)),
        int(round(float(_enemy_param(eff, "swagger_ratio", 0.30)) * 10_000)) if "虚张声势" in traits else 0,
        int(_enemy_param(eff, "quench_bonus", 5)) if "淬火之刃" in traits else 0,
        int(round(float(_enemy_param(eff, "swift_wing_ratio", 0.20)) * 10_000)) if "迅翼追击" in traits else 0,
        int(round(float(_enemy_param(eff, "ether_blade_ratio", 0.50)) * 10_000)) if "以太秘剑" in traits else 0,
        int(round(float(_enemy_param(eff, "shield_block_flat", 3.0)))) if "盾牌格挡" in traits else 0,
        int(round(float(_enemy_param(eff, "shield_block_def_ratio", 0.25)) * 10_000)) if "盾牌格挡" in traits else 0,
        int(round(float(_enemy_param(eff, "bite_ratio", 0.20)) * 10_000)) if "撕咬" in traits else 0,
        1 if "爆裂化合物" in traits else 0,
        int(round(float(_enemy_param(eff, "burst_mult", 1.0)) * 10_000)) if "爆裂化合物" in traits else 0,
        int(_enemy_param(eff, "burst_stun", 2)) if "爆裂化合物" in traits else 0,
        5 if "焰火飞星" in traits else 0,
        int(_enemy_param(eff, "firestar_charge", 4)) if "焰火飞星" in traits else 0,
        int(round(float(_enemy_param(eff, "firestar_mult", 6.0)) * 10_000)) if "焰火飞星" in traits else 0,
        int(round(float(_enemy_param(eff, "thorns_ratio", 0.25)) * 10_000)) if "荆棘环身" in traits else 0,
        int(round(float(_enemy_param(eff, "kuxiu_ratio", 0.25)) * 10_000)) if "枯朽腐骨" in traits else 0,
        1 if "命落终影" in traits else 0,
        1 if "长河虚像" in traits else 0,
        int(round(float(_enemy_param(eff, "bone_harvest_ratio", 0.10)) * 10_000)) if "敲骨吸髓" in traits else 0,
        int(round(aura_max_hp_bonus * 10_000)),
        int(remnant_kills),
    ]


def _encode_cradle_problem(
    world: WorldSpec,
    ruleset: CradleRuleSet,
    initial_state: ScarletState,
) -> tuple[Any, list[str], dict[int, str], tuple[Any, ...]]:
    """Encode `(world, ruleset, initial_state)` into `(ScarletRustWorld, vertex_names, ev_id_map, py_state_tuple)`."""
    if _EXT is None:
        raise RuntimeError("scarlet._rust_core native extension is not available")

    v_names = list(world.vertices)
    v_to_idx = {name: idx for idx, name in enumerate(v_names)}
    edges = [(v_to_idx[src], v_to_idx[dst]) for src, dst in world.edges if src in v_to_idx and dst in v_to_idx]

    # Stable event ordering by event_id
    sorted_specs = sorted(world.event_specs, key=lambda e: e.id)
    ev_name_to_id = {e.id: idx for idx, e in enumerate(sorted_specs)}
    ev_id_to_name = {idx: e.id for idx, e in enumerate(sorted_specs)}

    py_events = []
    for idx, spec in enumerate(sorted_specs):
        v_idx = v_to_idx[spec.vertex_id]
        eff = spec.effect_dict()
        if spec.kind == "door":
            key_slot = _KEY_SLOT_MAP.get(str(eff.get("key_field", "key_a")), 99)
            py_events.append((idx, v_idx, int(spec.priority), bool(spec.once), 0, [key_slot], 0.0))
        elif spec.kind == "battle":
            traits = list(eff.get("traits") or ())
            trait_set = set(traits)
            melee_traits = [t for t in traits if t != VERIFIED_KUXIU_TRAIT]
            extra_v4: list[int] = []
            if not melee_traits:
                profile_code = 0
                extra_bps = 0
            elif melee_traits == ["迅翼追击"] and (
                eff.get("name") in VERIFIED_SWIFT_WING_MONSTERS or "swift_wing_ratio" in eff
            ):
                profile_code = 1
                extra_bps = int(round(float(eff.get("swift_wing_ratio", 0.20)) * 10_000))
            elif trait_set.issubset(VERIFIED_CRADLE_TRAITS):
                profile_code = 3
                extra_bps = 0
                extra_v4 = encode_cradle_v4_trait_ints(eff)
            else:
                profile_code = 2  # Unverified -> UNKNOWN
                extra_bps = 0

            has_kuxiu = 1 if VERIFIED_KUXIU_TRAIT in traits else 0
            skill_q_unverified = 1 if (trait_set & UNVERIFIED_SKILL_TRAITS) else 0
            res_raw = eff.get("resistances")
            res_map = dict(res_raw) if isinstance(res_raw, (dict, tuple, list)) else {}
            phys_res = float(res_map.get("physical", 0.0) or 0.0)
            payload = [
                int(eff["hp"]),
                int(eff["attack"]),
                int(eff["defense"]),
                int(eff.get("speed", 5)),
                profile_code,
                extra_bps,
                has_kuxiu,
                skill_q_unverified,
                1,  # mp_delta on combat kill
            ] + extra_v4
            py_events.append((idx, v_idx, int(spec.priority), bool(spec.once), 1, payload, phys_res))
        elif spec.kind == "pickup":
            hp_cur_delta = int(eff.get("hp_cur_delta", 0)) + int(eff.get("potion_heal", 0))
            payload = [
                int(eff.get("key_a_delta", 0)),
                int(eff.get("key_b_delta", 0)),
                int(eff.get("key_c_delta", 0)),
                int(eff.get("atk_delta", 0)),
                int(eff.get("def_delta", 0)),
                int(eff.get("shield_delta", 0)),
                int(eff.get("speed_delta", 0)),
                int(eff.get("hp_max_delta", 0)),
                hp_cur_delta,
                int(eff.get("mp_delta", 0)),
            ]
            py_events.append((idx, v_idx, int(spec.priority), bool(spec.once), 2, payload, 0.0))
        else:
            py_events.append((idx, v_idx, int(spec.priority), bool(spec.once), 3, [], 0.0))

    # Encode initial state
    consumed_mask = 0
    damaged_enemies: list[tuple[int, int]] = []
    emap = initial_state.event_map()
    for spec in sorted_specs:
        eid = ev_name_to_id[spec.id]
        ev_st = emap.get(spec.id)
        if ev_st is not None and (ev_st.consumed or not ev_st.active):
            consumed_mask |= 1 << eid
        elif spec.kind == "battle" and ev_st is not None:
            cur_hp = int(dict(ev_st.values).get("enemy_hp", spec.effect_dict()["hp"]))
            base_hp = int(spec.effect_dict()["hp"])
            if cur_hp != base_hp:
                damaged_enemies.append((eid, cur_hp))

    mask_lo = consumed_mask & ((1 << 64) - 1)
    mask_hi = (consumed_mask >> 64) & ((1 << 64) - 1)

    py_state = (
        [
            v_to_idx[initial_state.location.vertex_id],
            int(initial_state.hp.current or 0),
            int(initial_state.hp.maximum or 0),
            int(initial_state.second_bar.current or 0),
            int(initial_state.second_bar.maximum or 0),
            int(initial_state.attack.effective or 0),
            int(initial_state.defense.effective or 0),
            int(initial_state.shield.effective or 0),
            int(initial_state.speed.effective or 0),
            int(initial_state.key_a or 0),
            int(initial_state.key_b or 0),
            int(initial_state.key_c or 0),
            int(initial_state.flower_icon or 0),
        ],
        (mask_lo, mask_hi),
        damaged_enemies,
    )

    rust_world = _EXT.ScarletRustWorld(
        len(v_names),
        v_to_idx[world.goal_vertex],
        edges,
        py_events,
        allow_blood_point=ruleset.allow_blood_point,
        allow_skill_q=ruleset.allow_skill_q,
        preemptive_hits=0,
    )
    return rust_world, v_names, ev_id_to_name, py_state


def _decode_rust_result(
    raw: dict[str, Any],
    world: WorldSpec,
    ruleset: CradleRuleSet,
    initial_state: ScarletState,
    v_names: list[str],
    objective: str,
) -> PlanResult:
    actions: list[ScarletAction] = []
    cur_v = initial_state.location.vertex_id
    for kind_tag, dst_idx in raw["actions"]:
        if kind_tag == "move":
            dst_name = v_names[dst_idx]
            actions.append(ScarletAction(kind="move", target=dst_name))
            cur_v = dst_name
        elif kind_tag == "cast_q":
            actions.append(ScarletAction(kind="cast_map_skill", target=v_names[dst_idx], skill_slot="Q"))
        elif kind_tag == "use_blood_point":
            actions.append(ScarletAction(kind="use_blood_point", target=cur_v))

    path = tuple(v_names[i] for i in raw["path"])
    cost = (int(raw["hp_loss"]), int(raw["steps"]))

    final_state: Optional[ScarletState] = None
    replay_valid = False
    if raw["final_state"] is not None:
        ok, replayed_state, replayed_cost, _ = replay_actions(world, initial_state, actions, ruleset)
        if ok and replayed_cost == cost:
            final_state = replayed_state
            replay_valid = bool(raw["replay_valid"])

    optimal_proven = bool(raw["optimal_proven"] and ruleset.verified and replay_valid)
    status = raw["status"]
    if status == "OPTIMAL" and not optimal_proven:
        status = "INCOMPLETE"

    return PlanResult(
        status=status,
        optimal_proven=optimal_proven,
        model_scope=f"{ruleset.model_scope} [rust_core]",
        ruleset_id=ruleset.ruleset_id,
        initial_state_fingerprint=initial_state.fingerprint(),
        objective=objective,
        path=path,
        actions=tuple(actions),
        cumulative_cost=cost,
        final_state=final_state,
        expanded_count=int(raw["expanded_count"]),
        unknown_branch_count=int(raw["unknown_branch_count"]),
        cutoff_reason=raw["cutoff_reason"],
        proof_assumptions=ruleset.proof_assumptions,
        replay_valid=replay_valid,
    )


def solve_cradle_with_rust(
    world: WorldSpec,
    ruleset: CradleRuleSet,
    *,
    initial_state: Optional[ScarletState] = None,
    objective: str = "min_hp_then_steps",
    max_expansions: int = 200_000,
    use_pareto: bool = True,
) -> PlanResult:
    """Solve a `CradleRuleSet` world using the native Rust/PyO3 Pareto Dijkstra engine."""
    s0 = initial_state or world.initial_state
    rust_world, v_names, _, py_state = _encode_cradle_problem(world, ruleset, s0)
    raw = rust_world.solve_exact(
        py_state,
        objective=objective,
        max_expansions=max_expansions,
        use_pareto=use_pareto,
    )
    return _decode_rust_result(raw, world, ruleset, s0, v_names, objective)


def solve_cradle_beam_with_rust(
    world: WorldSpec,
    ruleset: CradleRuleSet,
    *,
    initial_state: Optional[ScarletState] = None,
    beam_width: int = 256,
    max_depth: int = 64,
) -> PlanResult:
    """Run deterministic Rayon-parallel beam search in Rust for large multi-floor Scarlet maps."""
    s0 = initial_state or world.initial_state
    rust_world, v_names, _, py_state = _encode_cradle_problem(world, ruleset, s0)
    raw = rust_world.solve_beam(py_state, beam_width=beam_width, max_depth=max_depth)
    return _decode_rust_result(raw, world, ruleset, s0, v_names, "beam_heuristic")


def simulate_cradle_battle_with_rust(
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
) -> Optional[int]:
    """Evaluate a C1-Relic v4 battle via native Rust when available, else Python fallback."""
    if _EXT is not None and hasattr(_EXT, "py_simulate_cradle_battle"):
        base_max = int(enemy_max_hp if enemy_max_hp is not None else enemy["hp"])
        cur_hp: Optional[int] = None if enemy_hp is None else int(enemy_hp)
        t_ints = encode_cradle_v4_trait_ints(
            enemy,
            aura_max_hp_bonus=aura_max_hp_bonus,
            remnant_kills=remnant_kills_on_map,
        )
        return _EXT.py_simulate_cradle_battle(
            int(hero_atk),
            int(hero_def),
            int(hero_shield),
            int(hero_speed),
            cur_hp,
            base_max,
            int(enemy["attack"]),
            int(enemy["defense"]),
            int(enemy.get("speed", 5)),
            float(enemy_phys_res),
            t_ints,
        )
    from .cradle_rules import simulate_cradle_battle

    return simulate_cradle_battle(
        hero_atk=hero_atk,
        hero_def=hero_def,
        hero_shield=hero_shield,
        hero_speed=hero_speed,
        enemy=enemy,
        enemy_hp=enemy_hp,
        enemy_max_hp=enemy_max_hp,
        enemy_phys_res=enemy_phys_res,
        aura_max_hp_bonus=aura_max_hp_bonus,
        remnant_kills_on_map=remnant_kills_on_map,
    )


# ---------------------------------------------------------------------------
# Additive Universal Combat & Challenge Macro Solver Bridge (M4)
# ---------------------------------------------------------------------------


def _is_rust_disabled() -> bool:
    """Return True if `SCARLET_DISABLE_RUST` is currently set to a truthy value."""
    return os.environ.get("SCARLET_DISABLE_RUST", "").strip().lower() in ("1", "true", "yes")


def is_universal_rust_available() -> bool:
    """Return True iff `_rust_core` is loaded with universal macro exports and not disabled."""
    if _is_rust_disabled() or _EXT is None:
        return False
    return (
        hasattr(_EXT, "rust_universal_simulate_combat")
        and hasattr(_EXT, "rust_solve_challenge_macro")
    )


def simulate_universal_combat_with_rust(payload: dict[str, Any]) -> dict[str, Any]:
    """Run single or batch universal combat simulation in Rust via PyO3 JSON ABI.

    Raises `RuntimeError` if Rust is disabled (`SCARLET_DISABLE_RUST=1`) or unavailable.
    """
    if not is_universal_rust_available():
        raise RuntimeError(
            "Universal Rust combat engine unavailable (SCARLET_DISABLE_RUST set or _rust_core not built)"
        )
    raw = _EXT.rust_universal_simulate_combat(json.dumps(payload, ensure_ascii=False))
    return json.loads(raw)


def solve_challenge_macro_with_rust(problem: dict[str, Any]) -> dict[str, Any]:
    """Run the Rust multi-word BitSet + Rayon parallel beam macro solver via PyO3 JSON ABI.

    Raises `RuntimeError` if Rust is disabled (`SCARLET_DISABLE_RUST=1`) or unavailable.
    """
    if not is_universal_rust_available():
        raise RuntimeError(
            "Universal Rust macro solver unavailable (SCARLET_DISABLE_RUST set or _rust_core not built)"
        )
    raw = _EXT.rust_solve_challenge_macro(json.dumps(problem, ensure_ascii=False))
    return json.loads(raw)



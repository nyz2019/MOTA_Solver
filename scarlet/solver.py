"""Exact state-space planner, exhaustive oracle, replay verifier, and observation validator.

Follows strict epistemic & soundness contracts:
- Exact Dijkstra search over canonical full states for nonnegative additive costs.
- Any `UNKNOWN` transition is recorded in `unknown_branch_count` and prevents
  claiming `OPTIMAL` (`optimal_proven` is False; status becomes `INCOMPLETE` if
  no guaranteed-optimal complete exploration finished).
- Every returned solution is verified by independent deterministic replay.
- Includes HUD observation validator compatible with `hud_observations.json`.
"""
from __future__ import annotations

from dataclasses import replace
import heapq
import itertools
import json
from pathlib import Path
from typing import Any, Optional

from .domain import (
    Location,
    PlanResult,
    ResourceBar,
    ScarletAction,
    ScarletState,
    WorldSpec,
)
from .rules import RuleSet


def apply_state_overrides(state: ScarletState, overrides: Optional[dict[str, Any]]) -> ScarletState:
    """Apply explicit field overrides to a ScarletState (used by test fixtures)."""
    if not overrides:
        return state
    updated = state
    if "location" in overrides:
        loc = overrides["location"]
        updated = replace(
            updated,
            location=Location(
                region_id=loc.get("region_id", updated.location.region_id),
                vertex_id=loc.get("vertex_id", updated.location.vertex_id),
            ),
        )
    if "hp" in overrides:
        hp_o = overrides["hp"]
        updated = replace(
            updated,
            hp=ResourceBar(
                current=hp_o.get("current", updated.hp.current),
                maximum=hp_o.get("max", updated.hp.maximum),
                semantic=hp_o.get("semantic", updated.hp.semantic),
            ),
        )
    if "resources" in overrides:
        res_o = overrides["resources"]
        updated = replace(
            updated,
            key_a=res_o.get("key_a", updated.key_a),
            key_b=res_o.get("key_b", updated.key_b),
            key_c=res_o.get("key_c", updated.key_c),
        )
    return updated


def replay_actions(
    world: WorldSpec,
    initial_state: ScarletState,
    actions: list[ScarletAction] | tuple[ScarletAction, ...],
    ruleset: RuleSet,
) -> tuple[bool, ScarletState, tuple[int, int], Optional[str]]:
    """Independently replay an action sequence from `initial_state`."""
    state = initial_state
    total_hp_loss = 0
    total_steps = 0
    for idx, action in enumerate(actions):
        res = ruleset.step(world, state, action)
        if res.status != "LEGAL":
            return False, state, (total_hp_loss, total_steps), f"step {idx} {res.status}: {res.uncertainty}"
        state = res.next_state
        total_hp_loss += res.cost[0]
        total_steps += res.cost[1]
    return True, state, (total_hp_loss, total_steps), None


def _objective_rank(cost: tuple[int, int], objective: str) -> tuple[int, int]:
    if objective == "min_hp_then_steps":
        return (cost[0], cost[1])
    if objective == "min_steps_then_hp":
        return (cost[1], cost[0])
    raise ValueError(f"Unsupported objective: {objective}")


def _is_dominated(vec: tuple[int, ...], existing: list[tuple[int, ...]]) -> bool:
    """Return True if any already-settled vector weakly dominates `vec` on all monotonic resources."""
    for prev in existing:
        if all(p >= v for p, v in zip(prev, vec)):
            return True
    return False


def solve_exact(
    world: WorldSpec,
    ruleset: RuleSet,
    *,
    initial_state: Optional[ScarletState] = None,
    objective: str = "min_hp_then_steps",
    max_expansions: int = 100_000,
    dominance_fn: Optional[Any] = None,
    use_rust: bool = True,
) -> PlanResult:
    """Exact Dijkstra search over full canonical states with UNKNOWN-branch accounting.

    Optional `dominance_fn(state) -> (bucket_key, monotonic_resource_vec)`:
    When supplied by a verified monotonic ruleset, prunes any popped state whose
    `monotonic_resource_vec` is weakly dominated by an earlier settled state in the
    same `bucket_key` (which already had <= objective rank). Disabled (`None`) by
    default so non-monotonic rules are never pruned without proof.

    When `use_rust=True` and the optional `scarlet._rust_core` PyO3 extension is
    built, supported `CradleRuleSet` worlds automatically run on the native Rust
    kernel and are independently replay-verified in Python before returning.
    """
    s0 = initial_state or world.initial_state
    if use_rust and len(world.event_specs) <= 128:
        from .cradle_rules import CradleRuleSet, cradle_dominance_key
        from .rust_bridge import is_rust_supported_for_cradle, solve_cradle_with_rust

        if (
            isinstance(ruleset, CradleRuleSet)
            and is_rust_supported_for_cradle(world)
            and (dominance_fn is None or dominance_fn is cradle_dominance_key)
        ):
            return solve_cradle_with_rust(
                world,
                ruleset,
                initial_state=s0,
                objective=objective,
                max_expansions=max_expansions,
                use_pareto=(dominance_fn is not None),
            )

    fp0 = s0.fingerprint()
    tie = itertools.count()

    start_key = s0.canonical_key()
    best_cost: dict[tuple[Any, ...], tuple[int, int]] = {start_key: (0, 0)}
    settled_pareto: dict[Any, list[tuple[int, ...]]] = {}
    frontier: list[tuple[tuple[int, int], int, ScarletState, tuple[str, ...], tuple[ScarletAction, ...]]] = [
        (_objective_rank((0, 0), objective), next(tie), s0, (s0.location.vertex_id,), ())
    ]

    expanded = 0
    unknown_branches = 0

    while frontier:
        if expanded >= max_expansions:
            return PlanResult(
                status="INCOMPLETE",
                optimal_proven=False,
                model_scope=ruleset.model_scope,
                ruleset_id=ruleset.ruleset_id,
                initial_state_fingerprint=fp0,
                objective=objective,
                path=(),
                actions=(),
                cumulative_cost=(0, 0),
                final_state=None,
                expanded_count=expanded,
                unknown_branch_count=unknown_branches,
                cutoff_reason=f"max_expansions_reached:{max_expansions}",
                proof_assumptions=ruleset.proof_assumptions,
                replay_valid=False,
            )

        priority, _, state, path, actions = heapq.heappop(frontier)
        key = state.canonical_key()
        if _objective_rank(best_cost[key], objective) != priority:
            continue

        if dominance_fn is not None:
            bucket, vec = dominance_fn(state)
            prev_vecs = settled_pareto.setdefault(bucket, [])
            if _is_dominated(vec, prev_vecs):
                continue
            prev_vecs.append(vec)

        if state.location.vertex_id == world.goal_vertex:
            ok, replayed_state, replayed_cost, _ = replay_actions(world, s0, actions, ruleset)
            cost = best_cost[key]
            replay_valid = bool(
                ok
                and replayed_cost == cost
                and replayed_state.canonical_key() == state.canonical_key()
            )
            optimal_proven = bool(ruleset.verified and unknown_branches == 0 and replay_valid)
            return PlanResult(
                status="OPTIMAL" if optimal_proven else "INCOMPLETE",
                optimal_proven=optimal_proven,
                model_scope=ruleset.model_scope,
                ruleset_id=ruleset.ruleset_id,
                initial_state_fingerprint=fp0,
                objective=objective,
                path=path,
                actions=actions,
                cumulative_cost=cost,
                final_state=state,
                expanded_count=expanded,
                unknown_branch_count=unknown_branches,
                cutoff_reason=None if optimal_proven else "unknown_branches_or_unverified_ruleset",
                proof_assumptions=ruleset.proof_assumptions,
                replay_valid=replay_valid,
            )

        expanded += 1
        cur_cost = best_cost[key]
        for action in ruleset.enumerate_actions(world, state):
            res = ruleset.step(world, state, action)
            if res.status == "UNKNOWN":
                unknown_branches += 1
                continue
            if res.status != "LEGAL":
                continue
            nxt = res.next_state
            nxt_cost = (cur_cost[0] + res.cost[0], cur_cost[1] + res.cost[1])
            nxt_key = nxt.canonical_key()
            if nxt_key not in best_cost or _objective_rank(nxt_cost, objective) < _objective_rank(
                best_cost[nxt_key], objective
            ):
                best_cost[nxt_key] = nxt_cost
                heapq.heappush(
                    frontier,
                    (
                        _objective_rank(nxt_cost, objective),
                        next(tie),
                        nxt,
                        path + (nxt.location.vertex_id,),
                        actions + (action,),
                    ),
                )

    if unknown_branches > 0 or not ruleset.verified:
        return PlanResult(
            status="INCOMPLETE",
            optimal_proven=False,
            model_scope=ruleset.model_scope,
            ruleset_id=ruleset.ruleset_id,
            initial_state_fingerprint=fp0,
            objective=objective,
            path=(),
            actions=(),
            cumulative_cost=(0, 0),
            final_state=None,
            expanded_count=expanded,
            unknown_branch_count=unknown_branches,
            cutoff_reason="unexplored_unknown_branches",
            proof_assumptions=ruleset.proof_assumptions,
            replay_valid=False,
        )

    return PlanResult(
        status="NO_PATH",
        optimal_proven=True,
        model_scope=ruleset.model_scope,
        ruleset_id=ruleset.ruleset_id,
        initial_state_fingerprint=fp0,
        objective=objective,
        path=(),
        actions=(),
        cumulative_cost=(0, 0),
        final_state=None,
        expanded_count=expanded,
        unknown_branch_count=0,
        cutoff_reason=None,
        proof_assumptions=ruleset.proof_assumptions,
        replay_valid=False,
    )


def oracle_enumerate(
    world: WorldSpec,
    ruleset: RuleSet,
    *,
    initial_state: Optional[ScarletState] = None,
) -> list[tuple[int, int, tuple[str, ...], ScarletState]]:
    """Exhaustive simple-path enumeration in full state space for small-world oracle checks."""
    s0 = initial_state or world.initial_state
    solutions: list[tuple[int, int, tuple[str, ...], ScarletState]] = []

    def dfs(
        state: ScarletState,
        path: tuple[str, ...],
        visited: set[tuple[Any, ...]],
        hp_loss: int,
        steps: int,
    ) -> None:
        if state.location.vertex_id == world.goal_vertex:
            solutions.append((hp_loss, steps, path, state))
            return
        for action in ruleset.enumerate_actions(world, state):
            res = ruleset.step(world, state, action)
            if res.status != "LEGAL":
                continue
            nxt = res.next_state
            key = nxt.canonical_key()
            if key in visited:
                continue
            visited.add(key)
            dfs(
                nxt,
                path + (nxt.location.vertex_id,),
                visited,
                hp_loss + res.cost[0],
                steps + res.cost[1],
            )
            visited.remove(key)

    dfs(s0, (s0.location.vertex_id,), {s0.canonical_key()}, 0, 0)
    return solutions


def validate_hud_observation(obs: dict[str, Any]) -> tuple[bool, list[str]]:
    """Validate a single HUD observation record (never treats it as a full world state)."""
    errors: list[str] = []
    if not isinstance(obs, dict):
        return False, ["observation must be a dict"]
    for req in ("observation_id", "hud_mode"):
        if not obs.get(req):
            errors.append(f"missing required field: {req}")
    hp = obs.get("hp")
    if isinstance(hp, dict):
        cur, mx = hp.get("current"), hp.get("max")
        if cur is not None and mx is not None and cur > mx:
            errors.append(f"hp.current ({cur}) > hp.max ({mx})")
    aux = obs.get("aux_gauge")
    if isinstance(aux, dict) and aux.get("value") is not None and isinstance(hp, dict) and hp.get("max"):
        expected_pct = 100.0 * aux["value"] / hp["max"]
        disp = aux.get("percent_display")
        if disp is not None and abs(expected_pct - disp) > 0.05:
            errors.append(f"aux_gauge percent mismatch: display={disp}, derived={expected_pct:.4f}")
    return len(errors) == 0, errors


def load_hud_observations(path: str | Path) -> dict[str, Any]:
    """Load and validate an authorized HUD observations JSON file."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    records = raw.get("observations", raw) if isinstance(raw, dict) else raw
    valid = 0
    invalid_details: list[dict[str, Any]] = []
    for rec in records:
        ok, errs = validate_hud_observation(rec)
        if ok:
            valid += 1
        else:
            invalid_details.append({"id": rec.get("observation_id"), "errors": errs})
    return {
        "total": len(records),
        "valid": valid,
        "invalid": len(invalid_details),
        "errors": invalid_details,
        "note": "HUD snapshots are partial observations only; never used as full search states or sequential transitions.",
    }

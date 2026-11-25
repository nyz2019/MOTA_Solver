"""Run a suite of pinned player cases through the solver and Replay Oracle."""

from time import perf_counter

from ..static_solver import solve_tower


def _evaluate_case(work, tower, *, seconds, width):
    result = {
        "work_id": work["id"],
        "revision": work["revision"],
        "split": work["split"],
        "tower_id": tower.name,
        "scope": tower.metadata.get("scope", "full_tower"),
        "objective": tower.objective,
        "status": "unsolved",
        "final_hp": None,
        "minimum_hp": None,
    }
    start = perf_counter()
    solution, meta = solve_tower(tower, seconds=seconds, width=width)
    if solution is None:
        result.update(best_near_req=meta["best_near_req"], best_near_hp=meta["best_near_hp"])
    else:
        try:
            final, _, minimum = tower.verify_records(tower.unpack_route(solution))
        except (ValueError, KeyError, IndexError, RuntimeError) as error:
            result.update(status="replay_error", error=str(error))
        else:
            result.update(status="verified", final_hp=final.hp, minimum_hp=minimum)
    result["elapsed_seconds"] = perf_counter() - start
    return result


def run_benchmark(suite, towers, *, seconds, width):
    cases = [_evaluate_case(work, tower, seconds=seconds, width=width) for work, tower in towers]
    if not cases:
        raise ValueError(f"No cases in benchmark suite {suite!r}")
    return {
        "schema_version": 1,
        "suite": suite,
        "budget": {"seconds": seconds, "width": width},
        "summary": {"cases": len(cases), "verified": sum(case["status"] == "verified" for case in cases)},
        "cases": cases,
    }

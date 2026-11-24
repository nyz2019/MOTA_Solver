"""Budgeted first-solution and improvement experiments for 尖角塔."""
import argparse
from dataclasses import dataclass
import json
from pathlib import Path
from time import perf_counter

from .lightq_hard import ExitHPBound, PackedTower, fixed_plan_priority, hard_priority, unpack_route
from .lightq_sample import GROWTH, SearchExpired, solve


@dataclass
class Budget:
    tower: PackedTower
    deadline: float
    calls: int = 0

    def resolve(self, state, index, origin):
        if perf_counter() >= self.deadline:
            raise SearchExpired
        self.calls += 1
        return self.tower.resolve(state, index, origin)


def all_doors(tower):
    return {i for i, event in enumerate(tower.events) if event.kind == "door"}


def opened_doors(tower, result):
    return {i for i in all_doors(tower) if result.state.done & (1 << i)}


def describe_doors(tower, doors):
    return [(tower.events[i].at[0], tower.events[i].id) for i in sorted(doors)]


def alternative_priority(node):
    state = node.state
    earned = state.xp + sum(row[0] for row in GROWTH[:state.rank])
    stock = sum(w*min(count, 3) for w, count in zip((45, 90, 35), state.keys))
    return state.hp + 110*state.attack + 55*state.defense + 4*state.ward + 9*earned + stock


def find_first(tower, deadline, width, priority, exclude_plan=None):
    budget = Budget(tower, deadline)
    start = perf_counter()
    chosen = None

    def eligible(node):
        nonlocal chosen
        if opened_doors(tower, node) == exclude_plan:
            return False
        chosen = node
        return True

    _, candidates = solve(tower, width, all_doors(tower), priority=priority,
                          budget=budget, on_solution=eligible)
    metrics = {"seconds": perf_counter()-start, "calls": budget.calls,
               "candidates": candidates, "hp": chosen.state.hp if chosen else None}
    return chosen, metrics


def improve(tower, deadline, width, incumbent, doors, use_bound, extra_door=False):
    budget = Budget(tower, deadline)
    start = perf_counter()
    best = incumbent
    bound = ExitHPBound(tower) if use_bound else None
    first_solution = None
    improvements = []

    def record(node):
        nonlocal best, first_solution
        elapsed = perf_counter()-start
        if first_solution is None:
            first_solution = {"seconds": elapsed, "hp": node.state.hp}
        if node.state.hp > best.state.hp:
            best = node
            improvements.append({"seconds": elapsed, "hp": node.state.hp})
        return False

    accept = None if bound is None else lambda state: bound(state) > best.state.hp
    _, candidates = solve(tower, width, doors, priority=fixed_plan_priority,
                          accept=accept, budget=budget, on_solution=record, extra_door=extra_door)
    metrics = {"seconds": perf_counter()-start, "calls": budget.calls,
               "candidates": candidates, "first_solution": first_solution,
               "improvements": improvements, "hp": best.state.hp}
    return best, metrics


def route_summary(tower, node, records):
    return {"hp": node.state.hp, "minimum_hp": min(tower.initial.hp, *(r["HP"] for r in records)),
            "monsters": sum(r["类别"] == "monster" for r in records),
            "gems": sum(r["类别"] == "stat" for r in records),
            "opened_doors": describe_doors(tower, opened_doors(tower, node)),
            "event_order": [(r["事件位置"][0], r["事件ID"]) for r in records]}


def run_pipeline(tower, seconds, first_width, improve_width):
    start = perf_counter()
    deadline = start + seconds
    first, first_metrics = find_first(tower, deadline, first_width, hard_priority)
    result = {"budget_seconds": seconds, "first_search": first_metrics}
    if first is None:
        result["best"] = None
        return result

    doors = opened_doors(tower, first)
    # Reserve a quarter of the remaining search time to try a second door plan.
    fixed_deadline = deadline - (deadline-perf_counter())/4
    best, fixed_metrics = improve(tower, fixed_deadline, improve_width, first, doors, True)
    result["fixed_improvement"] = fixed_metrics
    if perf_counter() < deadline:
        alternative, metrics = find_first(tower, deadline, 1000, alternative_priority, doors)
        result["alternative_search"] = metrics
        if alternative is not None:
            best = max((best, alternative), key=lambda node: node.state.hp)
            plan = opened_doors(tower, alternative)
            result["alternative_doors"] = describe_doors(tower, plan)
            best, metrics = improve(tower, deadline, improve_width, best, plan, True)
            result["alternative_improvement"] = metrics
    result["search_seconds"] = perf_counter()-start
    records = unpack_route(tower, best)
    result["first"] = route_summary(tower, first, records if first is best else unpack_route(tower, first))
    result["best"] = route_summary(tower, best, records)
    result["回放"] = records
    return result


def compare(tower, seconds, width):
    # Discover seeds independently, without using a stored solution or HP target.
    seeds = []
    for first_width, priority in ((800, hard_priority), (1000, alternative_priority)):
        tower.neighborhood.cache_clear()
        excluded = opened_doors(tower, seeds[0][0]) if seeds else None
        first, info = find_first(tower, perf_counter()+max(seconds, 45), first_width,
                                 priority, excluded)
        if first is None:
            raise RuntimeError(f"No distinct feasible seed at width {first_width}: {info}")
        seeds.append((first, {"width": first_width, **info,
                              "route": route_summary(tower, first, unpack_route(tower, first))}))

    experiments = []
    for seed, seed_info in seeds:
        arms = {}
        for mode in ("free_doors", "fixed_doors", "fixed_with_bound"):
            tower.neighborhood.cache_clear()
            doors = all_doors(tower) if mode == "free_doors" else opened_doors(tower, seed)
            best, metrics = improve(tower, perf_counter()+seconds, width, seed, doors,
                                    mode == "fixed_with_bound")
            arms[mode] = {**metrics, "route": route_summary(tower, best, unpack_route(tower, best))}
            print(f"seed={seed.state.hp} {mode}: exit={best.state.hp} "
                  f"calls={metrics['calls']} seconds={metrics['seconds']:.2f}", flush=True)
        experiments.append({"seed": seed_info, "arms": arms})
    return {"budget_seconds_per_arm": seconds, "width": width,
            "shared_priority": "fixed_plan_priority", "experiments": experiments}


def compare_extra_door(tower, seconds, width):
    seed, search = find_first(tower, perf_counter()+max(seconds, 45), 1000,
                              alternative_priority)
    if seed is None:
        raise RuntimeError(f"No feasible seed: {search}")
    doors = opened_doors(tower, seed)
    result = {"budget_seconds_per_arm": seconds, "width": width,
              "seed_search": search, "seed": route_summary(tower, seed, unpack_route(tower, seed)),
              "arms": {}}
    for mode, extra in (("fixed", False), ("one_extra", True)):
        tower.neighborhood.cache_clear()
        best, metrics = improve(tower, perf_counter()+seconds, width, seed, doors, False, extra)
        replay = unpack_route(tower, best)
        result["arms"][mode] = {**metrics, "route": route_summary(tower, best, replay),
                                "extra_doors": describe_doors(tower, opened_doors(tower, best)-doors),
                                "回放": replay}
        print(f"{mode}: exit={best.state.hp} calls={metrics['calls']} "
              f"seconds={metrics['seconds']:.2f}", flush=True)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("solve", "compare", "compare-extra"))
    parser.add_argument("--seconds", type=float, default=60)
    parser.add_argument("--width", type=int, default=2500)
    parser.add_argument("--first-width", type=int, default=800)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.seconds <= 0 or args.width <= 0 or args.first_width <= 0:
        parser.error("seconds and widths must be positive")
    tower = PackedTower()
    if args.mode == "solve":
        result = run_pipeline(tower, args.seconds, args.first_width, args.width)
        print(f"first={result['first_search']['hp']} "
              f"best={result['best']['hp'] if result['best'] else None}")
        result["难度"] = "困难"
    elif args.mode == "compare":
        result = compare(tower, args.seconds, args.width)
    else:
        result = compare_extra_door(tower, args.seconds, args.width)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2)+"\n",
                           encoding="utf-8")


if __name__ == "__main__":
    main()

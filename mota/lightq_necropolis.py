"""Search LightQ's Necropolis from a verified hard-mode Tip Tower route."""
import argparse
from dataclasses import asdict, replace
import json
from pathlib import Path
from time import perf_counter

from .lightq_experiment import (
    describe_doors, find_first, improve, opened_doors, route_summary,
)
from .lightq_hard import PackedTower, hard_priority, unpack_route
from .lightq_sample import KEYS, verify_records
from .paths import OUTPUT_DIR, REPLAY_DIR


class Necropolis(PackedTower):
    maps = (13, 14, 15)
    boss_at = (15, 12, 3)
    exit_at = (16, 12, 13)
    gate_at = None
    sentry_events = frozenset()
    key_names = {**KEYS, "绿": 3}

    def __init__(self, entry):
        if entry.at != (13, 12, 13):
            raise ValueError("Incorrect Necropolis entry")
        # The previous local event bitmask belongs to a different set of maps.
        self.initial = replace(entry, keys=entry.keys + (0,), done=0)
        super().__init__()

    def _read_event(self, mid, eid, event, enemies):
        # These two NPCs use enemy graphics only during the exit cutscene.
        if mid == 15 and eid in (20, 21):
            return
        super()._read_event(mid, eid, event, enemies)


def load_entry(path):
    route = json.loads(path.read_text(encoding="utf-8-sig"))
    if route.get("难度") != "困难":
        raise ValueError("The entry route must be on hard mode")
    entry, _, _ = verify_records(PackedTower(), route["回放"])
    return entry


def run(tower, first_seconds, first_width, improve_seconds, width):
    first, first_metrics = find_first(tower, perf_counter()+first_seconds,
                                     first_width, hard_priority)
    print(f"first: {first_metrics}", flush=True)
    result = {"entry": asdict(tower.initial), "first_search": first_metrics,
              "first_width": first_width, "width": width,
              "budget_seconds_per_arm": improve_seconds, "best": None}
    if first is None:
        return result

    doors = opened_doors(tower, first)
    result["first"] = route_summary(tower, first, unpack_route(tower, first))
    best = first
    result["arms"] = {}
    for mode, extra in (("fixed", False), ("one_extra", True)):
        tower.neighborhood.cache_clear()
        candidate, metrics = improve(tower, perf_counter()+improve_seconds, width,
                                     first, doors, False, extra)
        records = unpack_route(tower, candidate)
        result["arms"][mode] = {**metrics, "route": route_summary(tower, candidate, records),
                                "extra_doors": describe_doors(tower,
                                                             opened_doors(tower, candidate)-doors)}
        print(f"{mode}: {metrics}", flush=True)
        if candidate.state.hp > best.state.hp:
            best = candidate
    records = unpack_route(tower, best)
    result["best"] = route_summary(tower, best, records)
    result["exit"] = asdict(best.state)
    result["exit_story_item"] = 48
    result["难度"] = "困难"
    result["回放"] = records
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--entry", type=Path, default=REPLAY_DIR / "LIGHTQ_HARD_ROUTE.json")
    parser.add_argument("--replay", type=Path)
    parser.add_argument("--first-seconds", type=float, default=90)
    parser.add_argument("--first-width", type=int, default=1500)
    parser.add_argument("--improve-seconds", type=float, default=60)
    parser.add_argument("--width", type=int, default=2500)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    tower = Necropolis(load_entry(args.entry))
    if args.replay:
        document = json.loads(args.replay.read_text(encoding="utf-8"))
        print(verify_records(tower, document["回放"]))
    else:
        result = run(tower, args.first_seconds, args.first_width, args.improve_seconds, args.width)
        output = args.output
        if output is None:
            OUTPUT_DIR.mkdir(exist_ok=True)
            output = OUTPUT_DIR / "LIGHTQ_NECROPOLIS_RESULT.json"
        output.write_text(json.dumps(result, ensure_ascii=False, indent=2)+"\n",
                          encoding="utf-8")


if __name__ == "__main__":
    main()

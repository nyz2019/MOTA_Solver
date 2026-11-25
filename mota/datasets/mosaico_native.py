"""Compare exported Mosaico checkpoints against the pinned upstream C engine."""

import argparse
from itertools import zip_longest
import json
import math
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from ..lightq_sample import DIRECTIONS
from ..paths import PROJECT_ROOT
from .build import MANIFEST, OUTPUT_DIR, build_record, cached_file
from .mosaico import ADVANCED_TARGET_FLOOR, OPENING_TARGET_FLOOR, load_towers


_DELTAS = {label: (dx, dy) for dx, dy, label in DIRECTIONS}
_STATE_FIELDS = ("position floor", "position x", "position y", "HP", "attack", "defense",
                 "gold", "yellow keys", "blue keys", "red keys")
_DRIVER = PROJECT_ROOT / "benchmarks" / "native" / "mosaico_replay.c"


def route_trace(initial, route, *, final_gold):
    """Pair each native command with the position and state expected after it."""
    commands = []
    resources = (initial.hp, initial.attack, initial.defense, initial.gold, *initial.keys)
    snapshots = [(*initial.at, *resources)]
    for event in route:
        for move in event["步行"]:
            commands.append(_DELTAS[move["方向"]])
            snapshots.append((*move["抵达"], *resources))
        commands.append(_DELTAS[event["接触方向"]])
        resources = (event["HP"], event["攻"], event["防"], event.get("金币"), *event["钥匙"])
        snapshots.append((*event["结算落点"], *resources))
    if snapshots[-1][6] is None:
        snapshots[-1] = (*snapshots[-1][:6], final_gold, *snapshots[-1][7:])
    return "".join(f"{dx} {dy}\n" for dx, dy in commands), snapshots


def verify_trace(case, expected, actual):
    for step, (snapshot, line) in enumerate(zip_longest(expected, actual)):
        if line is None:
            raise ValueError(f"{case} step {step}: missing native state")
        if snapshot is None:
            raise ValueError(f"{case} step {step}: unexpected native state")
        values = tuple(map(int, line.split()))
        if len(values) != len(snapshot):
            raise ValueError(f"{case} step {step}: invalid native state length")
        for field, want, got in zip(_STATE_FIELDS, snapshot, values):
            if want is not None and want != got:
                raise ValueError(f"{case} step {step}: {field} expected {want}, got {got}")


def _run(command, *, timeout, stdin=None):
    result = subprocess.run(command, input=stdin, capture_output=True, text=True, timeout=timeout)
    if result.returncode != 0:
        raise ValueError(f"{Path(command[0]).name} exited with {result.returncode}: {result.stderr.strip()}")
    return result.stdout


def _read_records(path, work_id):
    with path.open(encoding="utf-8") as lines:
        for line in lines:
            record = json.loads(line)
            if record["work"]["id"] == work_id:
                yield record


def verify_checkpoints(trajectories, cache, *, cc, offline, advanced, seconds, width):
    works = json.loads(MANIFEST.read_text(encoding="utf-8"))["works"]
    work = next(work for work in works if work["id"] == "mosaico")
    root = cache / work["id"] / work["revision"]
    for entry in (*work["files"], *work["native_files"]):
        cached_file(work, entry, root, offline=offline)

    if advanced:
        towers = {
            tower.name: tower for tower in load_towers(root, max_target_floor=ADVANCED_TARGET_FLOOR)
            if tower.metadata["target_floor"] > OPENING_TARGET_FLOOR
        }
        records = [build_record(work, tower, seconds=seconds, width=width) for tower in towers.values()]
    else:
        towers = {tower.name: tower for tower in load_towers(root)}
        records = _read_records(trajectories, work["id"])
    cases = []
    for record in records:
        name = record["tower"]["id"]
        if record["work"]["revision"] != work["revision"] or name not in towers:
            raise ValueError(f"Unexpected Mosaico case or revision: {name}")
        tower = towers.pop(name)
        label = record["label"]
        final, _, lowest = tower.verify_records(label["route"])
        if (final.hp, final.gold, lowest) != (label["final_hp"], label["final_gold"], label["minimum_hp"]):
            raise ValueError(f"{name}: recorded summary differs from Replay Oracle")
        commands, expected = route_trace(tower.initial, label["route"], final_gold=final.gold)
        cases.append((name, commands, expected, final, lowest))
    if towers:
        raise ValueError("Missing Mosaico cases: " + ", ".join(towers))

    source = root / "main"
    with TemporaryDirectory(prefix="mota-mosaico-") as tmp:
        executable = Path(tmp) / "mosaico-replay"
        _run([cc, "-std=c99", "-I", str(source), str(_DRIVER), str(source / "tower.c"),
              str(source / "tower_floors.c"), "-o", str(executable)], timeout=30)
        for name, commands, expected, final, lowest in cases:
            output = _run([str(executable)], stdin=commands, timeout=10)
            verify_trace(name, expected, output.splitlines())
            print(f"{name}: {len(expected) - 1} moves verified by the native C engine, "
                  f"final HP {final.hp}, minimum HP {lowest}, gold {final.gold}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trajectories", type=Path, default=OUTPUT_DIR / "trajectories.jsonl")
    parser.add_argument("--cache", type=Path, default=OUTPUT_DIR / "cache")
    parser.add_argument("--cc", default="cc", help="Executable for a C99 compiler with GCC-style flags")
    parser.add_argument("--offline", action="store_true", help="Use only SHA-256 verified cached source files")
    parser.add_argument("--advanced", action="store_true", help="Solve and verify two extra shop-free checkpoints")
    parser.add_argument("--seconds", type=float, default=15, help="Per-case solver time for --advanced")
    parser.add_argument("--width", type=int, default=400, help="Solver beam width for --advanced")
    args = parser.parse_args(argv)
    if not math.isfinite(args.seconds) or args.seconds <= 0 or args.width < 1:
        parser.error("--seconds and --width must be positive")
    try:
        verify_checkpoints(args.trajectories, args.cache, cc=args.cc, offline=args.offline,
                           advanced=args.advanced, seconds=args.seconds, width=args.width)
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()

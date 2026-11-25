"""Cross-replay solver-exported StarTower opening routes in the pinned native engine."""
import argparse
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

from ..paths import PROJECT_ROOT
from .build import CANDIDATE_MANIFEST, OUTPUT_DIR
from .startower_native import stage_sources


REVISION = "18f81cb67a33767f64254dde1eebfbdf3e5f7a15"
GOALS = {"startower-1f-to-3f": [3, 10, 1], "startower-1f-to-5f": [5, 1, 0]}
DIRECTIONS = {"上": "up", "下": "down", "左": "left", "右": "right"}
CHOICES = ("hp", "atk", "def")
DRIVER = PROJECT_ROOT / "benchmarks/native/startower_opening.mjs"
ROUTES = OUTPUT_DIR / "research-trajectories.jsonl"
CACHE = OUTPUT_DIR / "candidates/startower"


def actions(record):
    """Pass controls alone to Node so native observations are independent of labels."""
    inputs = []
    for step in record["label"]["route"]:
        action = {"walk": [DIRECTIONS[m["方向"]] for m in step["步行"]],
                  "contact": DIRECTIONS[step["接触方向"]]}
        if step["类别"] == "shop":
            index = step["选项索引"]
            if type(index) is not int or not 0 <= index < len(CHOICES) or step["选项"] != CHOICES[index]:
                raise ValueError("Invalid 4F altar option")
            action["choice"] = CHOICES[index]
        inputs.append(action)
    return inputs


def select_records(path):
    records = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        if row["work"]["id"] != "startower":
            continue
        case = row["tower"]["id"]
        if case not in GOALS or case in records or row["work"]["revision"] != REVISION:
            raise ValueError(f"Unexpected, duplicate, or unpinned StarTower route {case}")
        records[case] = row
    if records.keys() != GOALS.keys():
        raise ValueError("Expected both the 3F and 5F opening routes")
    return [records[case] for case in GOALS]


def verify_case(record, observations):
    tower = record["tower"]
    case = tower["id"]
    goal = GOALS[case]
    label = record["label"]
    steps = label["route"]

    def check(actual, expected, field):
        if actual != expected:
            raise ValueError(f"{case} step {index} {field}: native {actual!r}, expected {expected!r}")

    index = 0
    check(len(observations), len(steps), "event count")
    if not steps:
        raise ValueError(f"{case}: empty opening route")
    walks = buys = 0
    hp = minimum = 1000
    previous = {"hp": hp, "atk": 10, "def": 10, "gold": 0, "keys": [0, 0, 0], "purchases": 0}
    initial = tower["initial"]
    check([1, 5, 10], initial["at"], "initial position")
    check([0] if goal[0] == 5 else [], initial["shop_counts"], "initial altar count")
    for resource, field in (("hp", "hp"), ("atk", "attack"), ("def", "defense"), ("gold", "gold"), ("keys", "keys")):
        check(previous[resource], initial[field], f"initial {field}")
    counts = {"monster": 0, "stat": 0}
    if goal[0] == 5:
        counts["shop"] = 0
    for index, (step, seen) in enumerate(zip(steps, observations), 1):
        check(len(seen["walks"]), len(step["步行"]), "walk count")
        for move, observed in zip(step["步行"], seen["walks"]):
            check(observed["target"], move["踏入"], "walk target")
            check(observed["landing"], move["抵达"], "walk landing")
            if observed["type"] not in ("moved", "stairs") or observed["pickup"] is not None:
                raise ValueError(f"{case} step {index}: unexpected native walk interaction")
            if not 1 <= observed["landing"][0] < goal[0]:
                raise ValueError(f"{case} step {index}: walk outside opening prefix")
            for resource, value in previous.items():
                check(observed[resource], value, f"walk {resource}")
            walks += 1
        check(seen["origin"], step["起格"], "contact origin")
        interaction = seen["interaction"]
        check(interaction["target"], step["事件位置"], "contact target")
        check(interaction["landing"], step["结算落点"], "contact landing")
        kind = step["类别"]
        native_type = {"monster": "fight", "door": "door", "goal": "stairs", "shop": "shop",
                       "hp": "moved", "stat": "moved", "key": "moved"}[kind]
        check(interaction["type"], native_type, "interaction type")
        if kind in ("hp", "stat", "key"):
            check(interaction["pickup"], step["事件"], "pickup ID")
            check(interaction["pickupKind"], kind, "pickup category")
        elif kind == "monster":
            check(interaction["enemy"], step["事件"], "monster ID")
        elif kind == "door":
            check(interaction["key"], {"y": "yellowKey", "b": "blueKey", "r": "redKey"}[step["事件"]], "door key")
        check(kind == "goal", index == len(steps), "terminal stair")
        if kind == "shop":
            buys += 1
            check(seen["cost"], step["花费"], "altar price")
            check(step["货币"], "gold", "altar currency")
        if kind in counts:
            counts[kind] += 1
        check(seen["purchases"], buys, "native altar count")
        if goal[0] == 5:
            check([buys], step["商店计数"], "recorded altar count")
        for native, exported in (("hp", "HP"), ("atk", "攻"), ("def", "防"), ("keys", "钥匙"), ("gold", "金币")):
            check(seen[native], step[exported], exported)
        check(seen["hp"] - hp, step["HP变化"], "HP delta")
        hp = seen["hp"]
        minimum = min(minimum, hp)
        previous = {resource: seen[resource] for resource in previous}

    check(interaction["landing"], goal, "prefix goal")
    check(interaction["target"], tower["goal_event"], "exported goal event")
    check(goal, tower["terminal_position"], "exported goal")
    check(counts, label["counts"], "category counts")
    check(hp, label["final_hp"], "final HP")
    check(minimum, label["minimum_hp"], "minimum HP")
    check(seen["gold"], label["final_gold"], "final gold")
    return {"id": case, "terminal_floor": goal[0], "events": len(steps), "walks": walks,
            "altar_buys": buys, "final_hp": hp, "final_gold": seen["gold"]}


def run(cache=CACHE, routes=ROUTES):
    records = select_records(routes)
    inputs = [actions(record) for record in records]
    works = json.loads(CANDIDATE_MANIFEST.read_text(encoding="utf-8"))["works"]
    work = next(w for w in works if w["id"] == "startower")
    if work["revision"] != REVISION:
        raise ValueError("StarTower runtime revision differs from the opening route pin")
    node = shutil.which("node")
    if not node:
        raise ValueError("Native cross-replay requires Node.js with --permission support")
    with TemporaryDirectory(prefix="mota-startower-opening-") as tmp:
        stage = Path(tmp)
        stage_sources(work, cache, stage)
        driver = stage / "project/tests" / DRIVER.name
        shutil.copyfile(DRIVER, driver)
        controls = stage / "controls.json"
        controls.write_text(json.dumps(inputs), encoding="utf-8")
        result = subprocess.run([node, "--permission", f"--allow-fs-read={stage}", str(driver), str(controls)],
                                cwd=stage, env={}, capture_output=True, encoding="utf-8", timeout=60)
        if result.returncode:
            raise ValueError(f"Node opening replay failed: {result.stderr.strip()}")
        observed = json.loads(result.stdout)
    if len(observed) != len(records):
        raise ValueError("Native opening case count mismatch")
    return {"source": "startower", "revision": REVISION,
            "cases": [verify_case(row, seen) for row, seen in zip(records, observed)]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, default=CACHE)
    parser.add_argument("--routes", type=Path, default=ROUTES)
    args = parser.parse_args()
    try:
        report = run(args.cache, args.routes)
    except (OSError, KeyError, ValueError, subprocess.TimeoutExpired) as exc:
        parser.exit(1, f"{exc}\n")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

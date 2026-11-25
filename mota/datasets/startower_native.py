"""Check the shipped StarTower route against native action-level observations."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

from ..paths import PROJECT_ROOT, REPLAY_DIR
from .build import CANDIDATE_MANIFEST, OUTPUT_DIR


REFERENCE = REPLAY_DIR / "startower-native-checkpoints.json"
REPLAY = Path("project/tests/star-replay.mjs")
ROUTE = "project/tests/fixtures/star-route.json"
PROBE = PROJECT_ROOT / "benchmarks" / "native" / "startower_probe.mjs"


def stage_sources(work, cache, stage):
    """Copy the hash-checked runtime bytes into a fresh, private staging tree."""
    runtime_files = (REPLAY.as_posix(), ROUTE, "project/package.json")
    for entry in work["files"]:
        name = entry["path"]
        if Path(name).is_absolute() or ".." in Path(name).parts:
            raise ValueError(f"Invalid source path {name!r}")
        if not name.startswith("project/src/") and name not in runtime_files:
            continue
        data = (cache / name).read_bytes()
        if hashlib.sha256(data).hexdigest() != entry["sha256"]:
            raise ValueError(f"SHA-256 mismatch for {name}")
        destination = stage / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)


def aura_loss(hp, contributions, *, shield):
    """Adjacent aura traits stack, with a floor of one remaining HP."""
    return 0 if shield else min(hp - 1, sum(contributions))


def use_flask(hp, stock):
    if stock < 1:
        raise ValueError("No flask available")
    return hp * 2, stock - 1


def verify_hp_rules(checkpoints):
    """Predict HP from pre-action map/inventory inputs at supported checkpoints."""
    verified = []
    for check in checkpoints:
        before, after = check["before"], check["after"]
        if "move_target" in before:
            target = before["move_target"]
            hp = before["hero.hp"]
            if target["pickup"] == "redPotion":
                zone = (before["position"][0] + 9) // 10
                hp += 50 * zone
            elif target["pickup"] is not None:
                raise ValueError(f"Unsupported health checkpoint pickup: {target['pickup']}")
            auras = target["auras"]
            shield = before["hero.flags.starShield"]
            damage = aura_loss(hp, auras, shield=shield)
            raw = 0 if shield else sum(auras)
            expected_events = [{"type": "aura", "raw": raw, "damage": damage}] if raw else []
            expected = (hp - damage, expected_events)
            observed = (after["hero.hp"], [e for e in check["events"] if e["type"] == "aura"])
        elif check["action"].get("item") == "flask":
            expected = use_flask(before["hero.hp"], before["items.flask"])
            observed = (after["hero.hp"], after["items.flask"])
        else:
            continue
        if observed != expected:
            raise ValueError(f"StarTower HP rule step {check['step']}: native {observed}, Python {expected}")
        verified.append(check["step"])
    return verified


def travel_state(action, before):
    """Predict the landing position and remaining item stock for an active warp."""
    floor, x, y = before["position"]
    if action["step"] == "compass":
        target = action["to"]
        if before["hiddenMode"]:
            raise ValueError("Only normal-mode compass rules are modeled")
        if type(target) is not int or not 1 <= target <= 50 or not before["target_entry"]:
            raise ValueError("Invalid compass destination")
        if floor == 50 or target in (44, 50) or target not in before["visited"]:
            raise ValueError("Compass travel unavailable between these floors")
        landing = [target, *before["target_entry"]]
        item = "items.compass"
    elif action["step"] == "mirror":
        tile = before["mirror_target"]
        if tile["terrain"] != "." or tile["occupied"]:
            raise ValueError("Mirror destination blocked")
        last = tile["size"] - 1
        landing = [floor, last - x, last - y]
        item = "items.mirrorJump"
    else:
        raise ValueError(f"Unsupported travel action: {action}")
    if before[item] < 1:
        raise ValueError(f"No active item available: {item}")
    return {"position": landing, item: before[item]}


def verify_travel_rules(checkpoints):
    verified = []
    for check in checkpoints:
        if check["action"].get("step") not in ("compass", "mirror"):
            continue
        expected = travel_state(check["action"], check["before"])
        if check["after"] != expected:
            raise ValueError(f"StarTower travel rule step {check['step']}: native {check['after']}, Python {expected}")
        verified.append(check["step"])
    return verified


def verify_report(actual, expected):
    if actual["summary"] != expected["summary"]:
        raise ValueError(f"StarTower summary mismatch: {actual['summary']}, expected {expected['summary']}")
    if len(actual["checkpoints"]) != len(expected["checkpoints"]):
        raise ValueError("StarTower checkpoint count mismatch")
    for observed, reference in zip(actual["checkpoints"], expected["checkpoints"]):
        if observed != reference:
            raise ValueError(f"StarTower checkpoint {reference['step']}: {observed}, expected {reference}")


def run(cache):
    works = json.loads(CANDIDATE_MANIFEST.read_text(encoding="utf-8"))["works"]
    work = next(work for work in works if work["id"] == "startower")
    expected = json.loads(REFERENCE.read_text(encoding="utf-8"))
    fields = {c["step"]: {side: list(c[side]) for side in ("before", "after")}
              for c in expected["checkpoints"]}
    with TemporaryDirectory(prefix="mota-startower-") as tmp:
        stage = Path(tmp)
        stage_sources(work, cache, stage)
        driver = stage / REPLAY
        source = driver.read_text(encoding="utf-8")
        loop = "for (const [i, a] of route.entries()) {"
        after = "  assert.ok(s.hero.hp > 0)"
        if source.count(loop) != 1 or source.count(after) != 1:
            raise ValueError("Native replay loop changed. Review the observation hooks.")
        # Preserve the upstream dispatch and every assertion in the staged test.
        # Node receives the field selectors only, never the expected values.
        shutil.copyfile(PROBE, driver.with_name(PROBE.name))
        setup = (f'import {{ createProbe }} from "./{PROBE.name}"\n'
                 f"const probe = createProbe({json.dumps(fields)}, s, defs)\n")
        source = source.replace(loop, setup + loop + "\n  const before = probe.before(i + 1, a, s)")
        source = source.replace(after, after + "\n  probe.after(i + 1, a, s, before, r)")
        source += "\nconsole.log(JSON.stringify(probe.report(route.length, s)))\n"
        driver.write_text(source, encoding="utf-8")
        node = shutil.which("node")
        if node is None:
            raise ValueError("StarTower native replay requires Node.js with --permission support")
        completed = subprocess.run(
            [node, "--permission", f"--allow-fs-read={stage}", str(driver)],
            cwd=stage, env={}, capture_output=True, encoding="utf-8", timeout=60,
        )
        if completed.returncode:
            raise ValueError(f"Node native replay failed: {completed.stderr.strip()}")
        actual = json.loads(completed.stdout.splitlines()[-1])
    verify_report(actual, expected)
    hp_steps = verify_hp_rules(actual["checkpoints"])
    travel_steps = verify_travel_rules(actual["checkpoints"])
    return {"source": work["id"], "revision": work["revision"], "python_hp_steps": hp_steps,
            "python_travel_steps": travel_steps, **actual}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, default=OUTPUT_DIR / "candidates" / "startower",
                        help="StarTower cache directory containing project/ (offline only)")
    args = parser.parse_args()
    try:
        report = run(args.cache)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        parser.exit(1, f"{exc}\n")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

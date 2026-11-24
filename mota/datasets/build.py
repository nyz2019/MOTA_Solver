"""Fetch pinned source data and export verified solver trajectories."""
import argparse
import hashlib
from dataclasses import asdict
from importlib import import_module
import json
import math
from pathlib import Path, PurePosixPath
from tempfile import NamedTemporaryFile
from urllib.parse import quote
from urllib.request import urlopen

from ..paths import PROJECT_ROOT
from ..static_solver import solve_tower


MANIFEST = PROJECT_ROOT / "datasets" / "sources.json"
CANDIDATE_MANIFEST = PROJECT_ROOT / "datasets" / "candidates.json"
OUTPUT_DIR = PROJECT_ROOT / "datasets" / "local"
MAX_SOURCE_BYTES = 8 * 1024 * 1024
REPLAY_FIELDS = (
    "类别", "事件位置", "事件ID", "接触方向", "起格", "结算落点", "HP", "HP变化",
    "攻", "防", "魔防", "EXP", "境界", "钥匙", "选项索引", "金币", "商店计数",
)


def _write_atomic(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        pending = Path(handle.name)
        try:
            handle.write(content)
            handle.close()
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)


def cached_file(work, entry, root, *, offline=False):
    """Return an upstream file only after checking its pinned SHA-256."""
    relative = PurePosixPath(entry["path"])
    if relative.is_absolute() or ".." in relative.parts or not relative.parts:
        raise ValueError(f"Invalid source path {entry['path']!r}")
    path = root.joinpath(*relative.parts)
    expected = entry["sha256"]

    if path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == expected:
        return path
    if offline:
        if path.is_file():
            raise ValueError(f"SHA-256 mismatch for {path}")
        raise FileNotFoundError(f"Missing cached source {path}")

    url = (
        f"https://raw.githubusercontent.com/{work['repository']}/"
        f"{work['revision']}/{quote(relative.as_posix())}"
    )
    with urlopen(url, timeout=30) as response:
        content = response.read(MAX_SOURCE_BYTES + 1)
    if len(content) > MAX_SOURCE_BYTES:
        raise ValueError(f"Pinned data file exceeds {MAX_SOURCE_BYTES} bytes: {url}")
    if hashlib.sha256(content).hexdigest() != expected:
        raise ValueError(f"SHA-256 mismatch for {url}")
    _write_atomic(path, content)
    return path


def build_record(work, tower, *, seconds, width):
    solution, _ = solve_tower(tower, seconds=seconds, width=width)
    if solution is None:
        raise ValueError(f"No completed route for {work['id']}/{tower.name} in {seconds:g}s")
    route = []
    for step in tower.unpack_route(solution):
        fields = {name: step[name] for name in REPLAY_FIELDS if name in step}
        fields["步行"] = [
            {name: move[name] for name in ("方向", "踏入", "抵达")}
            for move in step["步行"]
        ]
        route.append(fields)
    final, counts, lowest = tower.verify_records(route)
    return {
        "schema_version": 1,
        "work": {name: work[name] for name in ("id", "title", "repository", "revision", "license", "split")},
        "tower": {
            "id": tower.name,
            "scope": tower.metadata.get("scope", "full_tower"),
            "objective": tower.objective,
            "initial": asdict(tower.initial),
            "goal_event": tower.boss_at,
            "terminal_position": tower.exit_at,
            "key_names": tower.key_names,
        },
        "search": {"seconds": seconds, "width": width},
        "label": {
            "final_hp": final.hp,
            "minimum_hp": lowest,
            "final_gold": getattr(final, "gold", None),
            "counts": counts,
            "route": route,
        },
    }


def build_dataset(works, output, cache, *, seconds, width, offline=False):
    records = []
    for work in works:
        root = cache / work["id"] / work["revision"]
        for entry in work["files"]:
            cached_file(work, entry, root, offline=offline)
        adapter = import_module(f".{work['adapter']}", __package__)
        if "entry" in work:
            towers = (adapter.load_tower(root / work["entry"]),)
        else:
            towers = tuple(adapter.load_towers(root))
        if not towers:
            raise ValueError(f"No supported cases for {work['id']}")
        records.extend(build_record(work, tower, seconds=seconds, width=width) for tower in towers)
    if not records:
        raise ValueError("No dataset records selected")
    encoded = "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records)
    _write_atomic(output, encoded.encode("utf-8"))
    return records


def _add_fetch_arguments(parser, cache):
    parser.add_argument("--source", action="append", metavar="ID", help="Select a work (repeatable)")
    parser.add_argument("--cache", type=Path, default=cache)
    parser.add_argument("--offline", action="store_true", help="Verify locally cached files")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)
    subcommands.add_parser("list", help="List curated player-authored works")
    build = subcommands.add_parser("build", help="Export verified routes as UTF-8 JSON Lines")
    _add_fetch_arguments(build, OUTPUT_DIR / "cache")
    build.add_argument("--output", type=Path, default=OUTPUT_DIR / "trajectories.jsonl")
    build.add_argument("--seconds", type=float, default=15)
    build.add_argument("--width", type=int, default=400)
    fetch = subcommands.add_parser("fetch-candidates", help="Download pinned candidate files for research")
    _add_fetch_arguments(fetch, OUTPUT_DIR / "candidates")
    args = parser.parse_args(argv)

    fetching = args.command == "fetch-candidates"
    manifest = CANDIDATE_MANIFEST if fetching else MANIFEST
    works = json.loads(manifest.read_text(encoding="utf-8"))["works"]
    if args.command == "list":
        for work in works:
            print(f"{work['id']}\t{work['split']}\t{work['license']}\t{work['title']}")
        return
    command = fetch if fetching else build
    by_id = {work["id"]: work for work in works}
    if args.source:
        unknown = sorted(set(args.source) - by_id.keys())
        if unknown:
            command.error(f"unknown source: {', '.join(unknown)}")
        works = [by_id[source] for source in dict.fromkeys(args.source)]

    try:
        if fetching:
            for work in works:
                for entry in work["files"]:
                    cached_file(work, entry, args.cache / work["id"], offline=args.offline)
            print(f"Verified candidate files for {len(works)} works under {args.cache}")
            return
        if not math.isfinite(args.seconds) or args.seconds <= 0 or args.width < 1:
            build.error("--seconds and --width must be positive")
        records = build_dataset(
            works, args.output, args.cache, seconds=args.seconds, width=args.width, offline=args.offline,
        )
    except (OSError, ValueError) as error:
        command.exit(1, f"{error}\n")
    print(f"Wrote {len(records)} verified trajectories from {len(works)} works to {args.output}")

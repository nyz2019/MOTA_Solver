"""Fetch pinned source data, export trajectories, and benchmark the solver."""
import argparse
import hashlib
from dataclasses import asdict
from importlib import import_module
import json
import math
from pathlib import Path, PurePosixPath
from tempfile import NamedTemporaryFile
from urllib.parse import quote, urlsplit
from urllib.request import urlopen

from ..paths import PROJECT_ROOT
from ..static_solver import solve_tower
from .benchmark import run_benchmark
from .ingest import ingest_local_work
from .pcg import THEMES as PCG_THEMES, generate_synthetic_dataset


MANIFEST = PROJECT_ROOT / "datasets" / "sources.json"
CANDIDATE_MANIFEST = PROJECT_ROOT / "datasets" / "candidates.json"
OUTPUT_DIR = PROJECT_ROOT / "datasets" / "local"
MAX_SOURCE_BYTES = 8 * 1024 * 1024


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

    if "url" in entry:
        url = entry["url"]
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError(f"Expected an HTTPS source URL for {relative}")
    else:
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
    route = tower.unpack_route(solution)
    final, counts, lowest = tower.verify_records(route)
    source_fields = tuple(name for name in ("repository", "source_url") if name in work)
    if not source_fields:
        raise ValueError(f"Missing source for {work['id']}")
    return {
        "schema_version": 1,
        "work": {name: work[name] for name in ("id", "title", *source_fields, "revision", "license", "split")},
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


def _iter_towers(works, cache, *, offline):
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
        for tower in towers:
            yield work, tower


def build_dataset(works, output, cache, *, seconds, width, offline=False):
    records = [
        build_record(work, tower, seconds=seconds, width=width)
        for work, tower in _iter_towers(works, cache, offline=offline)
    ]
    if not records:
        raise ValueError("No dataset records selected")
    encoded = "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records)
    _write_atomic(output, encoded.encode("utf-8"))
    return records


def _add_cache_arguments(parser, cache):
    parser.add_argument("--cache", type=Path, default=cache)
    parser.add_argument("--offline", action="store_true", help="Verify locally cached files")


def _add_fetch_arguments(parser, cache):
    parser.add_argument("--source", action="append", metavar="ID", help="Select a work (repeatable)")
    _add_cache_arguments(parser, cache)


def _add_search_arguments(parser):
    parser.add_argument("--seconds", type=float, default=15)
    parser.add_argument("--width", type=int, default=400)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)
    subcommands.add_parser("list", help="List curated works and research benchmarks")
    build = subcommands.add_parser("build", help="Export verified routes as UTF-8 JSON Lines")
    _add_fetch_arguments(build, OUTPUT_DIR / "cache")
    build.add_argument("--output", type=Path, help="JSONL output path (research exports use a separate default)")
    _add_search_arguments(build)
    benchmark = subcommands.add_parser("benchmark", help="Run a player-work suite and print a JSON report")
    _add_cache_arguments(benchmark, OUTPUT_DIR / "cache")
    _add_search_arguments(benchmark)
    benchmark.add_argument("--suite", default="basic", help="Suite from sources.json (default: basic)")
    fetch = subcommands.add_parser("fetch-candidates", help="Download pinned candidate files for research")
    _add_fetch_arguments(fetch, OUTPUT_DIR / "candidates")
    ingest = subcommands.add_parser("ingest-local", help="Pin a local H5mota/Tieba/RMXP tower with SHA-256 into candidates cache")
    ingest.add_argument("source_path", type=Path, help="Local tower file or directory")
    ingest.add_argument("--id", required=True, dest="work_id", help="Unique work identifier")
    ingest.add_argument("--title", help="Human-readable tower title")
    ingest.add_argument("--source-url", help="Origin URL (e.g. H5mota or Tieba post URL)")
    ingest.add_argument("--license", default="unknown", dest="license_name", help="License label")
    ingest.add_argument("--revision", help="Optional revision tag (defaults to local content hash)")
    ingest.add_argument("--ext", action="append", default=[], dest="include_exts", help="Include only files with extension (repeatable)")
    ingest.add_argument("--exclude-dir", action="append", default=[], dest="exclude_dirs", help="Relative dir to skip (repeatable)")
    ingest.add_argument("--cache", type=Path, default=OUTPUT_DIR / "candidates")
    ingest.add_argument("--manifest", type=Path, default=CANDIDATE_MANIFEST)
    ingest.add_argument("--write-manifest", action="store_true", help="Write/update the entry in candidates.json")
    synth = subcommands.add_parser("generate-synthetic", help="Generate aesthetically filtered synthetic towers (split='synthetic')")
    synth.add_argument("--count", type=int, default=6, help="Number of verified synthetic towers to generate")
    synth.add_argument("--seed", type=int, default=100, help="Starting RNG seed")
    synth.add_argument("--floors", type=int, default=2, help="Number of floors per generated tower (1-5)")
    synth.add_argument("--theme", action="append", choices=PCG_THEMES, help="Filter PCG themes (repeatable)")
    synth.add_argument("--min-gap", type=float, default=0.05, help="Minimum anti-greedy HP gap")
    synth.add_argument("--output", type=Path, default=OUTPUT_DIR / "synthetic-trajectories.jsonl")
    _add_search_arguments(synth)
    args = parser.parse_args(argv)

    if args.command == "ingest-local":
        try:
            work = ingest_local_work(
                args.source_path,
                args.work_id,
                cache_root=args.cache,
                title=args.title,
                source_url=args.source_url,
                license_name=args.license_name,
                revision=args.revision,
                include_exts=args.include_exts or None,
                exclude_dirs=args.exclude_dirs,
                manifest_path=args.manifest,
                write_manifest=args.write_manifest,
            )
        except (OSError, ValueError) as error:
            ingest.exit(1, f"{error}\n")
        print(json.dumps(work, ensure_ascii=False, indent=2))
        return

    if args.command == "generate-synthetic":
        if not math.isfinite(args.seconds) or args.seconds <= 0 or args.width < 1 or args.count < 1:
            synth.error("--count, --seconds and --width must be positive")
        try:
            records = generate_synthetic_dataset(
                args.output,
                count=args.count,
                seed_start=args.seed,
                floors=args.floors,
                themes=tuple(args.theme) if args.theme else PCG_THEMES,
                seconds=args.seconds,
                width=args.width,
                min_anti_greedy_gap=args.min_gap,
            )
        except (OSError, ValueError) as error:
            synth.exit(1, f"{error}\n")
        print(f"Wrote {len(records)} verified synthetic trajectories to {args.output}")
        return

    fetching = args.command == "fetch-candidates"
    manifest_path = CANDIDATE_MANIFEST if fetching else MANIFEST
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    works = manifest["works"]
    if args.command == "list":
        for work in works:
            print(f"{work['id']}\t{work['split']}\t{work['license']}\t{work['title']}")
        return
    command = {"fetch-candidates": fetch, "build": build, "benchmark": benchmark}[args.command]
    if args.command == "benchmark":
        suites = manifest["benchmark_suites"]
        if args.suite not in suites:
            benchmark.error(f"unknown suite {args.suite!r}; choose from {', '.join(suites)}")
        sources = suites[args.suite]
    else:
        sources = args.source
    by_id = {work["id"]: work for work in works}
    if sources is not None:
        unknown = sorted(set(sources) - by_id.keys())
        if unknown:
            command.error(f"unknown source: {', '.join(unknown)}")
        works = [by_id[source] for source in dict.fromkeys(sources)]
    elif args.command == "build":
        works = [work for work in works if work["split"] != "research"]

    try:
        if fetching:
            for work in works:
                for entry in work["files"]:
                    cached_file(work, entry, args.cache / work["id"], offline=args.offline)
            print(f"Verified candidate files for {len(works)} works under {args.cache}")
            return
        if not math.isfinite(args.seconds) or args.seconds <= 0 or args.width < 1:
            command.error("--seconds and --width must be positive")
        if args.command == "benchmark":
            towers = _iter_towers(works, args.cache, offline=args.offline)
            report = run_benchmark(args.suite, towers, seconds=args.seconds, width=args.width)
            print(json.dumps(report, ensure_ascii=False, indent=2))
            if report["summary"]["verified"] < report["summary"]["cases"]:
                benchmark.exit(1)
            return
        research = any(work["split"] == "research" for work in works)
        filename = "research-trajectories.jsonl" if research else "trajectories.jsonl"
        output = args.output or OUTPUT_DIR / filename
        records = build_dataset(works, output, args.cache, seconds=args.seconds, width=args.width, offline=args.offline)
    except (OSError, ValueError) as error:
        command.exit(1, f"{error}\n")
    print(f"Wrote {len(records)} verified trajectories from {len(works)} works to {output}")

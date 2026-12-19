"""Lightweight H5mota (mota-js) pre-screening, polite text-only fetching, and corpus reporting."""
import argparse
from collections import Counter
import json
import os
from pathlib import Path, PurePosixPath
import re
from tempfile import NamedTemporaryFile
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

from .adapters.h5mota import (
    _STANDARD_FUNCTIONS_SHA256,
    _actions,
    _array,
    _executables,
    _hero_inventory,
    _object,
    _parse_source,
    functions_digest,
    load_h5mota,
    screen_h5mota_project,
)
from .ir import UnsupportedTowerError
from .paths import PROJECT_ROOT, REPORTS_DIR
from .static_solver import solve_tower


DEFAULT_H5_CORPUS = PROJECT_ROOT / "datasets" / "local" / "h5_corpus"
DEFAULT_LOCAL_H5_ROOT = PROJECT_ROOT / "魔塔大集合" / "h5mota"
DEFAULT_H5_CATALOG = PROJECT_ROOT / "outputs" / "H5_SCREEN_CATALOG.json"
DEFAULT_H5_REPORT = REPORTS_DIR / "H5_SCREEN_REPORT.md"
_SKIP_DIRS = frozenset({
    ".git", "__pycache__", "node_modules",
    "images", "bgms", "sounds", "fonts", "tilesets", "libs", "floors", "animates", "materials",
})
_FORBIDDEN_FLAGS = ("enableNegativeDamage", "enableHPMax")
_FORBIDDEN_HERO_FLAGS = ("poison", "weak", "curse", "skill", "enemyOnPoint", "__extraTurn__")


def _write_atomic_bytes(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        pending = Path(handle.name)
        try:
            handle.write(content)
            handle.close()
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)


def _is_h5_project_dir(path):
    return (path / "data.js").is_file() and (path / "enemys.js").is_file() and (path / "floors").is_dir()


def _resolve_direct_project_dir(root_path):
    if _is_h5_project_dir(root_path):
        return root_path
    for sub in (root_path / "project", root_path / "dist" / "project"):
        if _is_h5_project_dir(sub):
            return sub
    return None


def _resolve_project_dir(root):
    root_path = Path(root)
    direct = _resolve_direct_project_dir(root_path)
    if direct is not None:
        return direct
    if root_path.is_dir():
        try:
            children = [
                c for c in root_path.iterdir()
                if c.is_dir() and c.name.lower() not in _SKIP_DIRS
            ]
        except OSError:
            children = []
        if len(children) == 1:
            return _resolve_direct_project_dir(children[0])
    return None


def _resolve_local_h5_fallback(spec, local_roots=(DEFAULT_LOCAL_H5_ROOT,)):
    """Return a complete local mota-js project dir matching an `h5mota:<id>` or `github:` spec, if any."""
    if not isinstance(spec, str):
        return None
    candidates = []
    if spec.startswith("h5mota:"):
        game_id = spec.split(":", 1)[1].strip()
        if not game_id or "/" in game_id or "\\" in game_id or game_id in (".", ".."):
            return None
        candidates.extend((game_id, f"h5mota_{game_id}"))
    elif spec.startswith("github:"):
        body = spec.removeprefix("github:").partition(":")[0].partition("@")[0].strip()
        if body.count("/") != 1 or "\\" in body:
            return None
        owner, repo = body.split("/")
        if not owner or not repo or owner in (".", "..") or repo in (".", ".."):
            return None
        candidates.extend((f"{owner}__{repo}", repo))
    else:
        return None
    for base in local_roots or ():
        if base is None:
            continue
        base_path = Path(base)
        for cand in candidates:
            pdir = _resolve_project_dir(base_path / cand)
            if pdir is not None:
                return pdir
    return None


def discover_h5_projects(root):
    """Discover mota-js game roots under root without descending into asset/floor directories."""
    root_path = Path(root)
    if not root_path.exists():
        raise FileNotFoundError(f"H5 corpus root does not exist: {root}")
    if _resolve_project_dir(root_path) is not None:
        return [(root_path.name, root_path)]

    found = []
    for dirpath, dirnames, _ in os.walk(root_path):
        current = Path(dirpath)
        project_dir = _resolve_project_dir(current)
        if project_dir is not None and current != root_path:
            rel = str(current.relative_to(root_path))
            found.append((rel, current))
            dirnames[:] = []
            continue
        dirnames[:] = sorted(
            name for name in dirnames
            if name.lower() not in _SKIP_DIRS
        )
    found.sort(key=lambda item: item[0])
    return found


def resolve_target_url(spec):
    """Resolve github:, h5mota:, or https:// project URL specs to a project/ base URL."""
    spec = spec.strip()
    if spec.startswith("github:"):
        body = spec.removeprefix("github:")
        repo_rev, _, subdir = body.partition(":")
        repo, sep, rev = repo_rev.partition("@")
        if not sep or repo.count("/") != 1 or not rev:
            raise ValueError(f"Invalid GitHub target spec {spec!r}; expected github:owner/repo@rev[:subdir]")
        owner, name = repo.split("/")
        subdir_parts = PurePosixPath(subdir or "project")
        if subdir_parts.is_absolute() or ".." in subdir_parts.parts:
            raise ValueError(f"Invalid GitHub subdir in {spec!r}")
        return f"https://raw.githubusercontent.com/{owner}/{name}/{quote(rev)}/{subdir_parts.as_posix().strip('/')}"
    if spec.startswith("h5mota:"):
        tower_id = spec.removeprefix("h5mota:").strip("/")
        if not tower_id or "/" in tower_id or ".." in tower_id:
            raise ValueError(f"Invalid H5mota target ID {spec!r}")
        return f"https://h5mota.com/games/{quote(tower_id)}/project"
    parsed = urlsplit(spec)
    if parsed.scheme in ("http", "https") and parsed.netloc:
        return spec.rstrip("/")
    raise ValueError(f"Unsupported H5mota target spec {spec!r}")


def _target_name(spec, base_url):
    spec = spec.strip()
    if spec.startswith("github:"):
        return spec.removeprefix("github:").partition("@")[0].replace("/", "__")
    if spec.startswith("h5mota:"):
        return "h5mota_" + spec.removeprefix("h5mota:").strip("/")
    parts = [p for p in PurePosixPath(urlsplit(base_url).path).parts if p not in ("/", "project")]
    return parts[-1] if parts else urlsplit(base_url).netloc


def _prescreen_flags(main, first, flags, hero):
    if main.get("floorPartitions") or flags.get("startUsingCanvas"):
        return "dynamic_event:data.js: floor partitions or executable start canvas"
    raw_sb = flags.get("statusBarItems")
    status_bar = [] if raw_sb is None else _array(raw_sb, "data.js flags.statusBarItems")
    for flag in _FORBIDDEN_FLAGS:
        if flags.get(flag) or flag in status_bar:
            return f"nonstandard_gimmick:data.js flags: {flag}"
    if first.get("levelUp") and ("enableLevelUp" in status_bar or flags.get("enableLevelUp")):
        return "dynamic_event:data.js firstData.levelUp: automatic level-up"
    hero_flags = _object(hero.get("flags", {}), "data.js hero.flags")
    for flag in _FORBIDDEN_HERO_FLAGS:
        if hero_flags.get(flag):
            return f"nonstandard_gimmick:data.js hero.flags: {flag}"
    if hero.get("equipment"):
        return "unsupported_item:data.js hero.equipment: equipped items"
    _hero_inventory(hero, allow_unknown=True)
    return None


def prescreen_h5_texts(texts, name="h5_project", *, max_floors=None, _partial=False):
    """Pre-screen a mota-js project from just plugins.js, functions.js, data.js, and enemys.js."""
    func_src = texts.get("functions.js")
    func_sha = functions_digest(func_src) if func_src is not None else None
    result = {
        "name": name,
        "passed_prescreen": False,
        "blocker": None,
        "functions_sha256": func_sha,
        "title": None,
        "floor_count": 0,
        "floor_ids": [],
        "shops_declared": 0,
        "enemy_types": 0,
        "unsupported_specials": [],
        "enemy_table_warnings": {},
    }
    try:
        plugins_src = texts.get("plugins.js")
        if plugins_src is None:
            result["blocker"] = "missing_file:plugins.js"
            return result
        _parse_source(plugins_src, "plugins.js", "plugins")

        if func_src is not None:
            _parse_source(func_src, "functions.js", "functions")

        data_src = texts.get("data.js")
        if data_src is None:
            if _partial:
                return result
            result["blocker"] = "missing_file:data.js"
            return result
        data = _parse_source(data_src, "data.js", "data")
        _executables(data, "data.js")

        main = _object(data.get("main", {}), "data.js main")
        first = _object(data.get("firstData"), "data.js firstData")
        flags = _object(data.get("flags", {}), "data.js flags")
        hero = _object(first.get("hero"), "data.js hero")
        floor_ids = _array(main.get("floorIds"), "data.js main.floorIds")
        seen_floors = set()
        for fid in floor_ids:
            if not isinstance(fid, str) or not re.fullmatch(r"[\w-]+", fid) or fid in seen_floors:
                result["blocker"] = f"parse_error:data.js main.floorIds: invalid or repeated floor ID {fid!r}"
                return result
            seen_floors.add(fid)

        result["title"] = str(first.get("title") or name)
        result["floor_ids"] = list(floor_ids)
        result["floor_count"] = len(floor_ids)
        raw_shops = first.get("shops")
        result["shops_declared"] = len([] if raw_shops is None else _array(raw_shops, "data.js firstData.shops"))

        if max_floors is not None and len(floor_ids) > max_floors:
            result["blocker"] = f"too_many_floors:{len(floor_ids)}>{max_floors}"
            return result
        if not floor_ids:
            result["blocker"] = "parse_error:data.js main.floorIds: no floors"
            return result
        if flag_blocker := _prescreen_flags(main, first, flags, hero):
            result["blocker"] = flag_blocker
            return result

        enemys_src = texts.get("enemys.js")
        if enemys_src is None:
            if _partial:
                return result
            result["blocker"] = "missing_file:enemys.js"
            return result
        enemies = _parse_source(enemys_src, "enemys.js", "enemys")
        result["enemy_types"] = len(enemies)

        # Placement and common-event definitions are only available in phase B.
        warnings = result["enemy_table_warnings"]
        bad_specials = result["unsupported_specials"]
        for eid, raw_enemy in enemies.items():
            if not isinstance(raw_enemy, dict):
                warnings[eid] = ["enemy entry is not an object"]
                continue
            notes = []
            where = f"enemys.js enemy {eid}"
            if flags.get("enableAddPoint") and raw_enemy.get("point", 0):
                notes.append("attribute point event")
            try:
                _executables(raw_enemy, where)
                if _actions(raw_enemy.get("beforeBattle"), f"{where} beforeBattle", {}):
                    notes.append("beforeBattle")
            except UnsupportedTowerError as exc:
                notes.append(str(exc))
            special = raw_enemy.get("special", 0)
            specials = special if isinstance(special, list) else [special]
            codes = [
                code for code in specials
                if type(code) is not int or (code not in range(10) and code not in (11, 15, 20, 22))
            ]
            if codes:
                notes.append(f"unsupported special {codes!r}")
                for code in codes:
                    if code not in bad_specials:
                        bad_specials.append(code)
            if notes:
                warnings[eid] = notes
    except UnsupportedTowerError as exc:
        result["blocker"] = str(exc)
        return result

    result["passed_prescreen"] = True
    return result


def _default_opener(url, timeout):
    req = Request(url, headers={"User-Agent": "mota-solver-h5screen/1.0"})
    try:
        with urlopen(req, timeout=timeout) as resp:
            return getattr(resp, "status", 200), resp.read()
    except HTTPError as exc:
        return exc.code, b""
    except URLError as exc:
        raise OSError(str(exc.reason)) from exc


def fetch_h5_text_project(
    base_url,
    dest_dir,
    *,
    name=None,
    delay=0.8,
    max_floors=40,
    max_bytes=2 * 1024 * 1024,
    timeout=15,
    offline=False,
    refresh=False,
    opener=None,
    local_fallback_dir=None,
):
    """Fetch only mota-js text files in two phases: 4-file pre-screen before any floors/*.js."""
    base = base_url.rstrip("/")
    dest_root = Path(dest_dir)
    proj_dir = dest_root / "project"
    screen_root = dest_root
    if not refresh and _resolve_project_dir(dest_root) is None and local_fallback_dir is not None:
        resolved_fallback = _resolve_project_dir(local_fallback_dir)
        if resolved_fallback is not None:
            proj_dir = resolved_fallback
            screen_root = resolved_fallback
    tower_name = name or dest_root.name
    fetch_fn = opener or _default_opener
    fetched_files = []
    last_remote_at = None

    def get_text(rel_path, *, optional=False):
        nonlocal last_remote_at
        local_path = proj_dir / rel_path
        if not refresh and local_path.is_file():
            raw = local_path.read_bytes()
            if len(raw) > max_bytes:
                raise ValueError(f"{rel_path}: cached file exceeds {max_bytes} bytes")
            return raw.decode("utf-8-sig")
        if offline:
            if optional:
                return None
            raise FileNotFoundError(f"Missing cached file {local_path}")
        if delay and last_remote_at is not None:
            wait = delay - (monotonic() - last_remote_at)
            if wait > 0:
                sleep(wait)
        url = f"{base}/{rel_path}"
        status, raw = fetch_fn(url, timeout)
        last_remote_at = monotonic()
        if status == 404 and optional:
            if local_path.is_file():
                raise OSError(f"HTTP 404 for {url}; a stale cached copy exists")
            return None
        if status != 200:
            raise OSError(f"HTTP {status} for {url}")
        if len(raw) > max_bytes:
            raise ValueError(f"{rel_path}: response exceeds {max_bytes} bytes")
        text = raw.decode("utf-8-sig")
        _write_atomic_bytes(local_path, raw)
        fetched_files.append(rel_path)
        return text

    phase_a = {}
    prescreen = {
        "name": tower_name,
        "passed_prescreen": False,
        "blocker": None,
        "functions_sha256": None,
        "floor_count": 0,
    }
    for rel_path, optional in (
        ("plugins.js", False),
        ("functions.js", True),
        ("data.js", False),
        ("enemys.js", False),
    ):
        try:
            text = get_text(rel_path, optional=optional)
        except (OSError, UnicodeError, ValueError) as exc:
            prescreen["blocker"] = f"fetch_error:{rel_path}: {exc}"
            return {
                "name": tower_name,
                "base_url": base,
                "stage": "phase_a_error",
                "prescreen": prescreen,
                "screen": None,
                "fetched_files": fetched_files,
            }
        if text is not None:
            phase_a[rel_path] = text
        prescreen = prescreen_h5_texts(
            phase_a,
            name=tower_name,
            max_floors=max_floors,
            _partial=(rel_path != "enemys.js"),
        )
        if prescreen["blocker"] is not None:
            return {
                "name": tower_name,
                "base_url": base,
                "stage": "prescreen",
                "prescreen": prescreen,
                "screen": None,
                "fetched_files": fetched_files,
            }

    phase_b_paths = ["items.js", "maps.js", "events.js"] + [
        f"floors/{fid}.js" for fid in prescreen["floor_ids"]
    ]
    for rel_path in phase_b_paths:
        try:
            get_text(rel_path, optional=False)
        except (OSError, UnicodeError, ValueError) as exc:
            return {
                "name": tower_name,
                "base_url": base,
                "stage": "phase_b_error",
                "prescreen": prescreen,
                "screen": None,
                "blocker": f"fetch_error:{rel_path}: {exc}",
                "fetched_files": fetched_files,
            }

    screen = screen_h5mota_project(screen_root)
    return {
        "name": tower_name,
        "base_url": base,
        "stage": "full",
        "prescreen": prescreen,
        "screen": screen,
        "fetched_files": fetched_files,
        "project_root": str(screen_root),
    }


def _primary_blocker(record):
    reasons = record.get("gimmick_reasons") or ()
    if reasons:
        return reasons[0]
    if record.get("parse_error"):
        return f"parse_error:{record['parse_error']}"
    if record.get("custom_combat_formula"):
        return f"custom_combat_formula:{record['custom_combat_formula']}"
    if record.get("has_combat_rng"):
        return "rng"
    return None


def _blocker_source(blocker):
    match = re.match(r"[^:]+:((?:floors/)?[\w-]+\.js)(?=[: ]|$)", blocker or "")
    return match[1] if match else None


def _probe_record(result):
    prescreen = result["prescreen"]
    record = dict(result["screen"] or {})
    blocker = result.get("blocker") or prescreen.get("blocker") or _primary_blocker(record)
    tier = record.get("tier")
    if result["stage"] == "prescreen" and not blocker.startswith("too_many_floors:"):
        tier = "S2_gimmick_or_unsupported"
    record.update(
        name=result["name"], rel_path=result["name"], target=result["target"],
        base_url=result["base_url"], stage=result["stage"], tier=tier,
        blocker=blocker, blocker_source=_blocker_source(blocker),
        functions_sha256=prescreen.get("functions_sha256"),
        prescreen=prescreen, fetched_files=result["fetched_files"],
    )
    return record


def _trial(project_root, seconds):
    result = {"seconds_budget": seconds}
    try:
        tower = load_h5mota(project_root)
    except UnsupportedTowerError as exc:
        return dict(result, status="load_rejected", detail=str(exc))
    solution, _ = solve_tower(tower, seconds=seconds)
    chosen_difficulty = None
    if solution is None:
        audit = screen_h5mota_project(project_root)
        for diff in audit.get("difficulties", ()):
            try:
                alt = load_h5mota(project_root, difficulty=diff)
            except UnsupportedTowerError:
                continue
            if (
                alt.initial == tower.initial
                and alt.cell_hazards == tower.cell_hazards
                and alt.events == tower.events
            ):
                continue
            alt_sol, _ = solve_tower(alt, seconds=seconds)
            if alt_sol is not None:
                tower, solution, chosen_difficulty = alt, alt_sol, diff
                break
    if solution is None:
        return dict(result, status="no_solution_within_budget")
    try:
        steps = tower.unpack_route(solution)
        final, counts, lowest = tower.verify_records(steps, require_economy=True)
        if final != solution.state:
            raise ValueError("verified state differs from solver state")
    except (RuntimeError, ValueError) as exc:
        return dict(result, status="verify_error", detail=str(exc))
    out = dict(result, status="verified", exit_hp=final.hp, lowest_hp=lowest,
               steps=len(steps), actions=counts)
    if chosen_difficulty is not None:
        out["difficulty"] = chosen_difficulty
    return out


def _md_cell(value):
    return str(value).replace("|", r"\|").replace("\r", "").replace("\n", "<br>")


def render_h5_report(summary, records):
    cn_nums = ("一", "二", "三", "四")
    section = 0

    def heading(title):
        nonlocal section
        section += 1
        return f"## {cn_nums[section - 1]}、{title}"

    lines = [
        "# H5mota (mota-js) 静态筛选与阻塞归因报告",
        "",
        heading("筛选汇总"),
        "",
        f"- 扫描项目总数：**{summary['total_projects']}**",
        f"- `S0_pure_static`：**{summary['tier_counts'].get('S0_pure_static', 0)}**",
        f"- `S1_classic_static`：**{summary['tier_counts'].get('S1_classic_static', 0)}**",
        *(
            [f"- `S2_spatial_or_tool_static`：**{summary['tier_counts']['S2_spatial_or_tool_static']}**"]
            if summary["tier_counts"].get("S2_spatial_or_tool_static")
            else []
        ),
        f"- `S2_gimmick_or_unsupported`：**{summary['tier_counts'].get('S2_gimmick_or_unsupported', 0)}**",
        "- 阶段：" + "，".join(f"`{stage}` {count}" for stage, count in summary["stage_counts"].items()),
        "- `prescreen` 为阶段 A 拒绝，`phase_a_error` / `phase_b_error` 为抓取失败，`full` 已运行完整静态筛查。",
        "- 阶段 A 的怪物表预警保存在 JSON 的 `enemy_table_warnings`。阶段 B 按楼层实际放置判定阻塞。",
        "",
    ]
    if summary.get("top_blockers"):
        lines.extend([
            heading("主要阻塞原因分布"),
            "",
            "| 阻塞类别 / 脚本 | 数量 |",
            "| :--- | ---: |",
        ])
        for prefix, cnt in summary["top_blockers"]:
            lines.append(f"| `{prefix}` | {cnt} |")
        lines.append("")

    if summary.get("unrecognized_functions_sha256"):
        lines.extend([
            heading("拒绝的 `functions.js` 哈希"),
            "",
            "| SHA-256 | 项目数 | 示例项目 |",
            "| :--- | ---: | :--- |",
        ])
        for item in summary["unrecognized_functions_sha256"]:
            lines.append(f"| `{item['sha256']}` | {item['count']} | `{item['sample']}` |")
        lines.append("")

    has_oracle = bool(summary.get("oracle_counts")) or any("oracle" in rec for rec in records)
    if has_oracle:
        from .h5_oracle import format_oracle_cell
        header_row = "| 目标 | 阶段 | 分级 | 层数 | 怪物总数 | 商店 | 阻塞 / 说明 | 试解 | 榜首对标 |"
        align_row = "| :--- | :--- | :--- | ---: | ---: | ---: | :--- | :--- | :--- |"
    else:
        format_oracle_cell = None
        header_row = "| 目标 | 阶段 | 分级 | 层数 | 怪物总数 | 商店 | 阻塞 / 说明 | 试解 |"
        align_row = "| :--- | :--- | :--- | ---: | ---: | ---: | :--- | :--- |"

    lines.extend([
        heading("逐塔筛选明细"),
        "",
        header_row,
        align_row,
    ])
    for rec in records:
        detail = rec["blocker"] or "，".join(rec.get("reasons", ())) or "—"
        trial = rec.get("trial")
        trial_text = "—"
        if trial:
            trial_text = f"`{trial['status']}`（预算 {trial['seconds_budget']:g}s）"
            if trial["status"] == "verified":
                if trial.get("difficulty"):
                    trial_text += f"，难度 {trial['difficulty']}"
                trial_text += f"，出塔 HP {trial['exit_hp']}，最低 HP {trial['lowest_hp']}，{trial['steps']} 条回放记录"
            if trial.get("detail"):
                trial_text += f"，{trial['detail']}"
        tier = f"`{rec['tier']}`" if rec["tier"] else "—"
        floor_count = rec.get("total_maps", rec.get("prescreen", {}).get("floor_count", 0)) or "—"
        cells = [f"`{rec['rel_path']}`", f"`{rec['stage']}`", tier, floor_count,
                 rec.get("monsters_total", "—"), rec.get("shops_count", "—"), detail, trial_text]
        if has_oracle:
            cells.append(format_oracle_cell(rec.get("oracle")))
        lines.append("| " + " | ".join(map(_md_cell, cells)) + " |")
    lines.append("")
    return "\n".join(lines)


def screen_h5_corpus(
    root,
    json_out=None,
    report_out=None,
    *,
    probes=(),
    solve_seconds=None,
    oracle_path=None,
    oracle_data=None,
):
    """Merge probe outcomes and discovered local projects into one catalog and report."""
    entries = [(project_root, _probe_record(result)) for project_root, result in probes]
    probed_projects = {(project_root / "project").resolve() for project_root, _ in entries}
    tier_counts = Counter()
    stage_counts = Counter()
    blocker_prefixes = Counter()
    unknown_funcs = {}

    for rel_path, project_root in (discover_h5_projects(root) if root is not None else []):
        pdir = _resolve_project_dir(project_root)
        if pdir.resolve() in probed_projects:
            continue
        rec = screen_h5mota_project(project_root)
        blocker = _primary_blocker(rec)
        func_path = pdir / "functions.js"
        try:
            func_sha = functions_digest(func_path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError):
            func_sha = None
        rec.update(rel_path=rel_path, stage="full", blocker=blocker,
                   blocker_source=_blocker_source(blocker), functions_sha256=func_sha)
        entries.append((project_root, rec))

    records = []
    for project_root, rec in entries:
        if solve_seconds is not None and rec["tier"] in (
            "S0_pure_static", "S1_classic_static", "S2_spatial_or_tool_static"
        ):
            rec["trial"] = _trial(project_root, solve_seconds)
        records.append(rec)
        stage_counts[rec["stage"]] += 1
        if rec["tier"]:
            tier_counts[rec["tier"]] += 1
        blocker, source = rec["blocker"], rec["blocker_source"]
        if blocker:
            prefix = blocker.split(":", 1)[0]
            if source in ("plugins.js", "functions.js"):
                prefix += f":{source}"
            blocker_prefixes[prefix] += 1
        func_sha = rec["functions_sha256"]
        if (source == "functions.js" and rec["tier"] == "S2_gimmick_or_unsupported"
                and func_sha and func_sha not in _STANDARD_FUNCTIONS_SHA256):
            entry = unknown_funcs.setdefault(func_sha, {"sha256": func_sha, "count": 0, "sample": rec["rel_path"]})
            entry["count"] += 1

    summary = {
        "total_projects": len(records),
        "tier_counts": dict(tier_counts),
        "stage_counts": dict(stage_counts),
        "top_blockers": blocker_prefixes.most_common(),
        "unrecognized_functions_sha256": sorted(
            unknown_funcs.values(), key=lambda x: (-x["count"], x["sha256"])
        ),
    }

    # Post-hoc leaderboard oracle evaluation runs strictly AFTER all solving & verify_records complete.
    active_oracle = oracle_data
    if active_oracle is None and oracle_path is not False:
        from .h5_oracle import DEFAULT_H5_ORACLE, load_oracle_file
        cand_oracle = Path(oracle_path) if oracle_path is not None else DEFAULT_H5_ORACLE
        if cand_oracle.is_file():
            active_oracle = load_oracle_file(cand_oracle)
    if active_oracle is not None:
        from .h5_oracle import evaluate_against_oracle
        corpus_base = Path(root) if root is not None else DEFAULT_H5_CORPUS
        evals = evaluate_against_oracle(records, active_oracle, corpus_root=corpus_base)
        oracle_counts = Counter()
        for rec, ev in zip(records, evals):
            rec["oracle"] = ev
            oracle_counts[ev["oracle_status"]] += 1
        summary["oracle_counts"] = dict(oracle_counts)

    if json_out is not None:
        json_path = Path(json_out)
        json_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(
            json.dumps({"summary": summary, "towers": records}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    if report_out is not None:
        report_path = Path(report_out)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(render_h5_report(summary, records), encoding="utf-8")
    return summary, records


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, help="Local H5mota project or corpus root")
    parser.add_argument("--probe", action="append", default=[],
                        help="Target spec to pre-screen and fetch text-only (github:owner/repo@rev[:dir], h5mota:<id>, or https://...)")
    parser.add_argument("--targets-file", type=Path, help="Text file of target specs (one per line, # comments allowed)")
    parser.add_argument("--dest", type=Path, default=DEFAULT_H5_CORPUS, help="Destination root for --probe downloads")
    parser.add_argument("--max-floors", type=int, default=40, help="Skip towers exceeding this floor count during pre-screen")
    parser.add_argument("--delay", type=float, default=0.8, help="Seconds to wait between remote requests")
    parser.add_argument("--offline", action="store_true", help="Only inspect already-cached local text files")
    parser.add_argument("--refresh", action="store_true", help="Re-download files even if cached locally")
    parser.add_argument("--solve-seconds", type=float, help="Search budget per S0/S1 result, followed by IR replay verification")
    parser.add_argument("--oracle", type=Path, help="Leaderboard oracle JSON for post-solve comparison")
    parser.add_argument("--no-oracle", action="store_true", help="Disable post-solve oracle comparison")
    parser.add_argument("--json", type=Path, help="Write JSON catalog output")
    parser.add_argument("--report", type=Path, help="Write Markdown screening report")
    args = parser.parse_args()
    if args.solve_seconds is not None and not 0 < args.solve_seconds < float("inf"):
        parser.error("--solve-seconds must be positive and finite")

    specs = list(args.probe)
    if args.targets_file is not None:
        for line in args.targets_file.read_text(encoding="utf-8").splitlines():
            line = line.split("#", 1)[0].strip()
            if line:
                specs.append(line)

    probe_results = []
    for spec in specs:
        base_url = resolve_target_url(spec)
        name = _target_name(spec, base_url)
        dest = args.dest / name
        fallback_dir = _resolve_local_h5_fallback(spec)
        res = fetch_h5_text_project(
            base_url, dest, name=name, delay=args.delay, max_floors=args.max_floors,
            offline=args.offline, refresh=args.refresh, local_fallback_dir=fallback_dir,
        )
        res["target"] = spec
        probe_root = Path(res.get("project_root") or dest)
        probe_results.append((probe_root, res))
        detail = res.get("blocker") or res["prescreen"].get("blocker") or _primary_blocker(res["screen"] or {})
        print(f"{name}: stage={res['stage']} fetched={len(res['fetched_files'])} detail={detail or '-'}")

    root = args.root if specs or args.root is not None else args.dest
    summary, _ = screen_h5_corpus(
        root,
        json_out=args.json or DEFAULT_H5_CATALOG,
        report_out=args.report or DEFAULT_H5_REPORT,
        probes=probe_results,
        solve_seconds=args.solve_seconds,
        oracle_path=False if args.no_oracle else args.oracle,
    )
    print(f"Screened {summary['total_projects']} H5 projects: {summary['tier_counts']}")


if __name__ == "__main__":
    main()

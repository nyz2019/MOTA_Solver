"""Offline H5mota local ingestion, leaderboard oracle management, and zero-leakage gap reporting.

Strict physical isolation contract:
- Solver modules (`static_solver.py`, `s2_accel.py`, `ir.py`, `rust_core.py`, and `rust/mota_rs/`)
  MUST NEVER import or read from this module or `datasets/h5_leaderboard_oracle.json`.
- Leaderboard oracle scores are consulted strictly post-hoc, after solving and `verify_records`
  have completely finished.
"""
import argparse
from collections import Counter
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import statistics
from time import monotonic, sleep
from urllib.parse import urlencode, urlsplit, urlunsplit
import zipfile

from .adapters.h5mota import _actions, _array, _object, _parse_source, load_h5mota, screen_h5mota_project
from .h5_screen import (
    DEFAULT_H5_CATALOG,
    DEFAULT_H5_CORPUS,
    DEFAULT_LOCAL_H5_ROOT,
    _SKIP_DIRS,
    _default_opener,
    _md_cell,
    _primary_blocker,
    _resolve_direct_project_dir,
    _resolve_local_h5_fallback,
    _resolve_project_dir,
    _write_atomic_bytes,
    fetch_h5_text_project,
    resolve_target_url,
)
from .ir import UnsupportedTowerError
from .paths import PROJECT_ROOT, REPORTS_DIR
from .static_solver import solve_tower


ORACLE_SCHEMA_VERSION = 1
DEFAULT_H5_ORACLE = PROJECT_ROOT / "datasets" / "h5_leaderboard_oracle.json"
DEFAULT_H5_ORACLE_REPORT = REPORTS_DIR / "H5_ORACLE_GAP_REPORT.md"

CORE_PROJECT_JS = (
    "data.js",
    "enemys.js",
    "items.js",
    "maps.js",
    "events.js",
    "plugins.js",
    "functions.js",
)
VALID_SPLITS = ("calibration", "holdout")
VALID_METRICS = ("exit_hp", "non_hp")
STATIC_MODELABLE_TIERS = (
    "S0_pure_static",
    "S1_classic_static",
    "S2_spatial_or_tool_static",
)
HISTORICAL_CALIBRATION_KEYS = frozenset({
    "FishieJ__OneStepToHell",
    "ckcz123__mota-js",
    "h5mota_24",
    "h5mota_51",
    "h5mota_5cengxiaota9",
    "h5mota_Hedgehogqinmin1",
    "h5mota_jdst",
    "h5mota_point_practice",
    "h5mota_wucengxiaota",
    "h5mota_zhlx10",
    "h5mota_zhlxxttwo",
})
DEFAULT_H5_STAGING = PROJECT_ROOT / "outputs" / "_h5_probe_staging"
DEFAULT_H5_DISCOVERY_LOG = PROJECT_ROOT / "outputs" / "H5_DISCOVERY_LOG_20261218.json"
DEFAULT_HALL_OF_FAME_DIR = PROJECT_ROOT / "outputs" / "hall_of_fame_routes"
DEFAULT_MILESTONE_DIR = PROJECT_ROOT / "outputs" / "milestone_routes"
_DISCOVERY_SKIP_TAGS = frozenset({"技能塔", "随机塔", "多角色", "境界塔"})
DEFAULT_DISCOVERY_QUERIES = (
    {"label": "title_rescue_new", "sections": (0, 1), "sortmode": "new", "tags": (), "title": "拯救", "pages": (1, 2, 3)},
    {"label": "small_debut_new", "sections": (1,), "sortmode": "new", "tags": ("处女作",), "title": "", "pages": (1, 2, 3)},
    {"label": "medium_debut_new", "sections": (0,), "sortmode": "new", "tags": ("处女作",), "title": "", "pages": (1, 2)},
    {"label": "small_general_new", "sections": (1,), "sortmode": "new", "tags": (), "title": "", "pages": (1, 2, 3, 4)},
    {"label": "small_spatial_tool_new", "sections": (1,), "sortmode": "new", "tags": ("道具塔",), "title": "", "pages": (1, 2, 3)},
    {"label": "title_practice_new", "sections": (0, 1), "sortmode": "new", "tags": (), "title": "练习", "pages": (1,)},
    {"label": "title_conversion_new", "sections": (0, 1), "sortmode": "new", "tags": (), "title": "转换", "pages": (1, 2)},
    {"label": "title_water_new", "sections": (0, 1), "sortmode": "new", "tags": (), "title": "水塔", "pages": (1, 2)},
    {"label": "small_conversion_new", "sections": (1,), "sortmode": "new", "tags": ("转换塔",), "title": "", "pages": (1, 2, 5, 6)},
)

_BUILTIN_DIFF_ALIASES = {
    "default": "default",
    "默认": "default",
    "默认难度": "default",
    "无": "default",
    "easy": "Easy",
    "简单": "Easy",
    "normal": "Normal",
    "普通": "Normal",
    "一般": "Normal",
    "hard": "Hard",
    "困难": "Hard",
    "hell": "Hell",
    "噩梦": "Hell",
    "地狱": "Hell",
    "blind": "Blind",
    "乱撞": "Blind",
}

_DATE_RE = re.compile(
    r"\b20\d{2}[-/.]\d{1,2}[-/.]\d{1,2}(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?\b"
)
_UNIT_TOKEN_RE = re.compile(
    r"\b\d+(?:\.\d+)?\s*(?:步|层|秒|分|小时|天|steps?|floors?|sec|ms|s)\b",
    re.IGNORECASE,
)
_LEADING_RANK_RE = re.compile(r"^\s*(?:No\.?\s*|#|第)?\s*\d+\s*(?:名|[.)、\t|]|\s{2,})\s*", re.IGNORECASE)
_SCORE_INT_RE = re.compile(r"(?<![A-Za-z0-9_.-])(?:\d{1,3}(?:,\d{3})+|\d+)(?![A-Za-z0-9_.-])")
_ENDING_PATTERNS = (
    re.compile(
        r"((?:完美|真|普通|正常|好|坏|隐藏|特殊|分支|通关)结局"
        r"|(?:True|Good|Normal|Bad|Secret|Perfect)\s+Ending)",
        re.IGNORECASE,
    ),
    re.compile(r"(?:结局|ending)\s*[:：=]\s*([^\s|,，;；\])\t]+)", re.IGNORECASE),
)
_HEADER_KEYWORDS = frozenset({"排名", "昵称", "玩家", "分数", "得分", "提交时间", "难度", "结局", "rank", "player", "score"})
_SSR_TOWER_JSON_RE = re.compile(
    r'<script\s+data-ssr=["\']tower["\']\s+type=["\']application/json["\']>([\s\S]*?)</script>',
    re.IGNORECASE,
)
_FROZEN_SCORE_SENTINEL = 1 << 62
_NON_HP_BOARD_RE = re.compile(
    r"(?:攻防和|最高攻击|最高防御|最低攻击|最低防御|最低攻防|HighAD|LowAD"
    r"|[（(](?:等级|金币|经验|黄钥匙|蓝钥匙|红钥匙)[）)]"
    r"|最高等级|最多金币|最多经验|购买次数|加点次数|存活怪物|持有道具"
    r"|不穿墙通关|通关疯狂加血版)",
    re.IGNORECASE,
)


def _validate_safe_token(value, label="identifier"):
    text = str(value or "").strip()
    if not text or "/" in text or "\\" in text or text in (".", "..") or ".." in text:
        raise ValueError(f"Invalid {label}: {value!r}")
    return text


def _normalize_corpus_and_tower_id(*, tower_id=None, corpus_key=None, source_path=None):
    if corpus_key:
        ckey = _validate_safe_token(corpus_key, "corpus_key")
        tid = ckey.removeprefix("h5mota_") if ckey.startswith("h5mota_") else ckey
        return ckey, tid
    if tower_id:
        raw = _validate_safe_token(tower_id, "tower_id")
        if raw.startswith("h5mota_"):
            tid = _validate_safe_token(raw.removeprefix("h5mota_"), "tower_id")
            return raw, tid
        return f"h5mota_{raw}", raw
    if source_path is not None:
        stem = Path(source_path).stem.strip()
        stem = _validate_safe_token(stem, "source stem")
        if stem.startswith("h5mota_"):
            return stem, stem.removeprefix("h5mota_")
        return f"h5mota_{stem}", stem
    raise ValueError("Specify tower_id or corpus_key")


def _normalize_js_bytes(raw_bytes, where="script.js"):
    text = raw_bytes.decode("utf-8-sig")
    if "\x00" in text:
        raise ValueError(f"Binary NUL byte rejected in {where}")
    return text.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")


def resolve_h5_project_dir(
    target,
    *,
    corpus_root=DEFAULT_H5_CORPUS,
    fallback_roots=(DEFAULT_LOCAL_H5_ROOT,),
):
    """Locate a complete `project/` directory for a path or `corpus_key`."""
    cand = Path(target)
    if cand.exists():
        direct = _resolve_project_dir(cand)
        if direct is not None:
            return direct
        if all((cand / name).is_file() for name in ("data.js", "enemys.js")) and (cand / "floors").is_dir():
            return cand

    key = cand.name if cand.exists() else str(target).strip()
    if not key or "/" in key or "\\" in key:
        return None

    if corpus_root is not None:
        cdir = Path(corpus_root) / key
        if cdir.is_dir():
            direct = _resolve_project_dir(cdir)
            if direct is not None:
                return direct

    names = [key]
    if key.startswith("h5mota_"):
        names.append(key.removeprefix("h5mota_"))
    if "__" in key:
        names.append(key.split("__", 1)[1])

    for fb_root in fallback_roots or ():
        if fb_root is None or not Path(fb_root).is_dir():
            continue
        base = Path(fb_root)
        for name in names:
            sub = base / name
            if not sub.is_dir():
                continue
            resolved = _resolve_project_dir(sub)
            if resolved is not None:
                return resolved
            found = _find_nested_project_dir(sub)
            if found is not None:
                return found
    return None


def _find_nested_project_dir(root_dir):
    """Find a unique mota-js `project/` directory inside an extracted local folder."""
    root_path = Path(root_dir)
    direct = _resolve_direct_project_dir(root_path)
    if direct is not None:
        return direct
    matches = []
    for dirpath, dirnames, _ in _walk_filtered_dirs(root_path):
        cur = Path(dirpath)
        if (cur / "data.js").is_file() and (cur / "enemys.js").is_file() and (cur / "floors").is_dir():
            matches.append(cur)
            dirnames[:] = []
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        matches.sort(key=lambda p: (len(p.parts), str(p)))
        return matches[0]
    return None


def _walk_filtered_dirs(root_path):
    import os

    skip = (_SKIP_DIRS - {"floors"}) | {"libs"}
    for dirpath, dirnames, filenames in os.walk(root_path):
        dirnames[:] = sorted(d for d in dirnames if d.lower() not in skip)
        yield dirpath, dirnames, filenames


def _locate_project_dir_for_digest(project_dir):
    path = Path(project_dir)
    if not path.exists():
        raise FileNotFoundError(f"H5 project path does not exist: {project_dir}")
    resolved = _resolve_project_dir(path)
    if resolved is not None:
        return resolved
    if (path / "data.js").is_file() or any((path / name).is_file() for name in CORE_PROJECT_JS):
        return path
    sub = path / "project"
    if sub.is_dir() and any((sub / name).is_file() for name in CORE_PROJECT_JS):
        return sub
    nested = _find_nested_project_dir(path)
    if nested is not None:
        return nested
    raise FileNotFoundError(f"No mota-js core .js scripts found under {project_dir}")


def list_core_project_js_files(project_dir):
    """Return canonical relative POSIX paths of core `project/*.js` and `floors/*.js`."""
    pdir = _locate_project_dir_for_digest(project_dir)
    rel_files = [name for name in CORE_PROJECT_JS if (pdir / name).is_file()]
    floors_dir = pdir / "floors"
    if floors_dir.is_dir():
        floor_names = sorted(
            f.name
            for f in floors_dir.iterdir()
            if f.is_file() and f.suffix.lower() == ".js"
        )
        rel_files.extend(f"floors/{fname}" for fname in floor_names)
    if not rel_files:
        raise FileNotFoundError(f"No core .js files found in {pdir}")
    return pdir, rel_files


def compute_h5_project_digest(project_dir):
    """Compute a deterministic combined SHA-256 over core mota-js `.js` scripts and `floors/*.js`."""
    pdir, rel_files = list_core_project_js_files(project_dir)
    hasher = sha256()
    for rel_posix in rel_files:
        raw = (pdir / rel_posix).read_bytes()
        norm = _normalize_js_bytes(raw, where=rel_posix)
        header = f"{rel_posix}\0{len(norm)}\0".encode("utf-8")
        hasher.update(header)
        hasher.update(norm)
        hasher.update(b"\0")
    return hasher.hexdigest()


def _is_allowed_project_js_rel(rel_posix):
    parts = PurePosixPath(rel_posix).parts
    if not parts or any(p in ("", ".", "..") for p in parts):
        return False
    if len(parts) == 1:
        return parts[0].lower().endswith(".js")
    if len(parts) == 2 and parts[0] == "floors":
        return parts[1].lower().endswith(".js")
    return False


def _decode_zip_filename(info):
    if info.flag_bits & 0x800:
        return info.filename
    try:
        raw = info.filename.encode("cp437")
    except UnicodeEncodeError:
        return info.filename
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return info.filename


def _collect_js_from_zip(zip_path, *, max_bytes=4 * 1024 * 1024):
    entries = {}
    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = []
        for info in zf.infolist():
            if info.is_dir():
                continue
            decoded_name = _decode_zip_filename(info).replace("\\", "/")
            posix = PurePosixPath(decoded_name)
            if posix.is_absolute() or ".." in posix.parts:
                raise ValueError(f"Unsafe path in zip archive: {decoded_name!r}")
            infos.append((posix, info))

        data_prefixes = []
        all_posix = {p.as_posix(): info for p, info in infos}
        for posix, _ in infos:
            if posix.name == "data.js":
                prefix = posix.parent
                enemys_key = (prefix / "enemys.js").as_posix() if str(prefix) != "." else "enemys.js"
                if enemys_key in all_posix:
                    data_prefixes.append(prefix)
        if not data_prefixes:
            raise FileNotFoundError(f"Could not locate project/data.js + enemys.js inside {zip_path}")
        data_prefixes.sort(key=lambda p: (0 if p.name == "project" else 1, len(p.parts), p.as_posix()))
        chosen_prefix = data_prefixes[0]
        prefix_parts = () if str(chosen_prefix) == "." else chosen_prefix.parts

        for posix, info in infos:
            parts = posix.parts
            if len(parts) <= len(prefix_parts) or parts[: len(prefix_parts)] != prefix_parts:
                continue
            rel_posix = PurePosixPath(*parts[len(prefix_parts) :]).as_posix()
            if not _is_allowed_project_js_rel(rel_posix):
                continue
            if info.file_size > max_bytes:
                raise ValueError(f"{rel_posix} exceeds {max_bytes} bytes")
            raw = zf.read(info)
            if len(raw) > max_bytes:
                raise ValueError(f"{rel_posix} exceeds {max_bytes} bytes")
            _normalize_js_bytes(raw, where=rel_posix)
            entries[rel_posix] = raw
    if "data.js" not in entries or "enemys.js" not in entries:
        raise FileNotFoundError(f"Incomplete mota-js scripts in {zip_path}")
    if not any(k.startswith("floors/") for k in entries):
        raise FileNotFoundError(f"No floors/*.js scripts found in {zip_path}")
    return entries


def _collect_js_from_dir(source_dir, *, max_bytes=4 * 1024 * 1024):
    pdir = _find_nested_project_dir(source_dir)
    if pdir is None:
        raise FileNotFoundError(f"Could not locate mota-js project/ directory under {source_dir}")
    entries = {}
    for item in sorted(pdir.iterdir(), key=lambda p: p.name):
        if item.is_file() and item.suffix.lower() == ".js":
            raw = item.read_bytes()
            if len(raw) > max_bytes:
                raise ValueError(f"{item.name} exceeds {max_bytes} bytes")
            _normalize_js_bytes(raw, where=item.name)
            entries[item.name] = raw
    floors_dir = pdir / "floors"
    if floors_dir.is_dir():
        for fitem in sorted(floors_dir.iterdir(), key=lambda p: p.name):
            if fitem.is_file() and fitem.suffix.lower() == ".js":
                rel = f"floors/{fitem.name}"
                raw = fitem.read_bytes()
                if len(raw) > max_bytes:
                    raise ValueError(f"{rel} exceeds {max_bytes} bytes")
                _normalize_js_bytes(raw, where=rel)
                entries[rel] = raw
    if "data.js" not in entries or "enemys.js" not in entries or not any(k.startswith("floors/") for k in entries):
        raise FileNotFoundError(f"Incomplete mota-js scripts under {pdir}")
    return entries


def write_local_manifest(dest_dir, *, corpus_key, tower_id, source_name=None, project_dir=None):
    """Compute `project_sha256` and write an untracked `manifest.json` inside `dest_dir`."""
    dest_path = Path(dest_dir)
    target_pdir = Path(project_dir) if project_dir is not None else dest_path
    pdir, core_files = list_core_project_js_files(target_pdir)
    all_js = sorted(
        [f.name for f in pdir.iterdir() if f.is_file() and f.suffix.lower() == ".js"]
        + (
            [f"floors/{f.name}" for f in (pdir / "floors").iterdir() if f.is_file() and f.suffix.lower() == ".js"]
            if (pdir / "floors").is_dir()
            else []
        )
    )
    digest = compute_h5_project_digest(pdir)
    manifest = {
        "schema_version": 1,
        "corpus_key": corpus_key,
        "tower_id": tower_id,
        "project_sha256": digest,
        "core_files": core_files,
        "all_js_files": all_js,
        "source_name": source_name,
    }
    manifest_path = dest_path / "manifest.json"
    _write_atomic_bytes(
        manifest_path,
        (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
    )
    return manifest, manifest_path


def ingest_local_h5(source, *, tower_id=None, corpus_key=None, dest_root=DEFAULT_H5_CORPUS):
    """Extract pure-text `.js` scripts from a local `.zip` or directory into `datasets/local/h5_corpus/`."""
    src_path = Path(source)
    if not src_path.exists():
        raise FileNotFoundError(f"Ingest source does not exist: {source}")
    ckey, tid = _normalize_corpus_and_tower_id(
        tower_id=tower_id, corpus_key=corpus_key, source_path=src_path
    )
    if src_path.is_dir():
        js_entries = _collect_js_from_dir(src_path)
    elif zipfile.is_zipfile(src_path):
        js_entries = _collect_js_from_zip(src_path)
    else:
        raise ValueError(f"Unsupported ingest source (expected directory or .zip): {source}")

    dest_dir = Path(dest_root) / ckey
    out_proj = dest_dir / "project"
    if out_proj.is_dir():
        for old_js in list(out_proj.glob("*.js")) + list((out_proj / "floors").glob("*.js")):
            if old_js.is_file():
                old_js.unlink()

    for rel_posix in sorted(js_entries):
        _write_atomic_bytes(out_proj / rel_posix, js_entries[rel_posix])

    manifest, manifest_path = write_local_manifest(
        dest_dir, corpus_key=ckey, tower_id=tid, source_name=src_path.name
    )
    screen = screen_h5mota_project(dest_dir)
    return {
        "corpus_key": ckey,
        "tower_id": tid,
        "dest_dir": str(dest_dir),
        "project_sha256": manifest["project_sha256"],
        "files": manifest["all_js_files"],
        "manifest_path": str(manifest_path),
        "screen": screen,
        "tier": screen.get("tier"),
        "blocker": _primary_blocker(screen),
    }


def fetch_h5_for_oracle(
    tower_id,
    *,
    dest_root=DEFAULT_H5_CORPUS,
    delay=0.8,
    max_floors=40,
    offline=False,
    refresh=False,
    opener=None,
    with_scores=False,
    oracle_path=DEFAULT_H5_ORACLE,
):
    """Fetch text-only H5 scripts via `h5_screen` helpers and stamp local `manifest.json`."""
    ckey, tid = _normalize_corpus_and_tower_id(tower_id=tower_id)
    spec = ":".join(("h5mota", tid))
    base_url = resolve_target_url(spec)
    dest_dir = Path(dest_root) / ckey
    fallback_dir = _resolve_local_h5_fallback(spec)
    res = fetch_h5_text_project(
        base_url,
        dest_dir,
        name=ckey,
        delay=delay,
        max_floors=max_floors,
        offline=offline,
        refresh=refresh,
        opener=opener,
        local_fallback_dir=fallback_dir,
    )
    target_pdir = Path(res["project_root"]) if res.get("project_root") else dest_dir
    try:
        manifest, manifest_path = write_local_manifest(
            dest_dir,
            corpus_key=ckey,
            tower_id=tid,
            source_name=ckey,
            project_dir=target_pdir,
        )
        res["project_sha256"] = manifest["project_sha256"]
        res["manifest_path"] = str(manifest_path)
    except FileNotFoundError:
        res["project_sha256"] = None
        res["manifest_path"] = None

    if with_scores and not offline:
        sync_res = sync_oracle_scores(
            oracle_path,
            corpus_key=ckey,
            delay=0.0,
            corpus_root=dest_root,
            opener=opener,
        )
        res["score_sync"] = sync_res
    return res


def extract_h5_project_meta(project_dir, fallback_name="h5_project"):
    """Extract Chinese `title`, `h5_name`, `available_difficulties`, `default_difficulty`, and aliases."""
    pdir = _locate_project_dir_for_digest(project_dir)
    data_path = pdir / "data.js"
    meta = {
        "title": fallback_name,
        "h5_name": None,
        "available_difficulties": [],
        "default_difficulty": "default",
        "difficulty_aliases": {},
    }
    if not data_path.is_file():
        return meta

    data = _parse_source(data_path.read_text(encoding="utf-8-sig"), "data.js", "data")
    first = _object(data.get("firstData", {}), "data.js firstData")
    main = _object(data.get("main", {}), "data.js main")
    if first.get("title"):
        meta["title"] = str(first["title"]).strip()
    if first.get("name"):
        raw_h5_name = str(first["name"]).strip()
        if raw_h5_name and "/" not in raw_h5_name and "\\" not in raw_h5_name and ".." not in raw_h5_name:
            meta["h5_name"] = raw_h5_name

    common = {}
    events_path = pdir / "events.js"
    if events_path.is_file():
        try:
            ev_obj = _parse_source(events_path.read_text(encoding="utf-8-sig"), "events.js", "events")
            if isinstance(ev_obj, dict) and isinstance(ev_obj.get("commonEvent"), dict):
                common = ev_obj["commonEvent"]
        except UnsupportedTowerError:
            common = {}

    raw_levels = main.get("levelChoose")
    if not isinstance(raw_levels, list) or not raw_levels:
        return meta

    avail = []
    aliases = {}
    default_candidates = []
    for idx, choice in enumerate(raw_levels, 1):
        if isinstance(choice, list) and len(choice) >= 2 and all(isinstance(x, str) for x in choice[:2]):
            cn_title, en_name, raw_act = choice[0].strip(), choice[1].strip(), []
        elif isinstance(choice, dict):
            cn_title = str(choice.get("title") or "").strip()
            en_name = str(choice.get("name") or "").strip()
            raw_act = choice.get("action") or []
        else:
            continue
        label = en_name or cn_title or f"choice_{idx}"
        avail.append(label)
        if cn_title:
            aliases[cn_title] = label
            aliases[cn_title.lower()] = label
        if en_name:
            aliases[en_name] = label
            aliases[en_name.lower()] = label

        try:
            parsed_acts = _actions(raw_act, "data.js main.levelChoose", common)
            non_ui = [a for a in parsed_acts if a.get("type") not in ("comment", "text", "autoText", "tip", "playSound")]
        except UnsupportedTowerError:
            non_ui = [{"type": "unknown"}]
        if not non_ui:
            default_candidates.append(label)

    meta["available_difficulties"] = avail
    meta["difficulty_aliases"] = aliases
    if len(default_candidates) == 1:
        meta["default_difficulty"] = default_candidates[0]
    elif len(default_candidates) > 1:
        meta["default_difficulty"] = "Normal" if "Normal" in default_candidates else "default"
    elif avail:
        meta["default_difficulty"] = avail[0]
    return meta


def _canonical_difficulty(raw_diff, entry=None):
    if raw_diff is None:
        return "default"
    text = str(raw_diff).strip()
    if not text:
        return "default"
    aliases = {}
    if entry and isinstance(entry.get("difficulty_aliases"), dict):
        for k, v in entry["difficulty_aliases"].items():
            aliases[str(k).strip().lower()] = v
    low = text.lower()
    if low in aliases:
        return aliases[low]
    if entry:
        for avail in entry.get("available_difficulties") or ():
            if avail.lower() == low:
                return avail
    if low in _BUILTIN_DIFF_ALIASES:
        mapped = _BUILTIN_DIFF_ALIASES[low]
        if entry and entry.get("available_difficulties"):
            for avail in entry["available_difficulties"]:
                if avail.lower() == mapped.lower():
                    return avail
        return mapped
    return text


def build_oracle_skeleton(
    corpus_root=DEFAULT_H5_CORPUS,
    *,
    fallback_roots=(DEFAULT_LOCAL_H5_ROOT,),
    existing_oracle=None,
    default_split="calibration",
):
    """Scan local H5 corpus directories and construct/merge `h5_leaderboard_oracle.json` skeleton."""
    if default_split not in VALID_SPLITS:
        raise ValueError(f"Invalid split {default_split!r}; expected one of {VALID_SPLITS}")
    root_path = Path(corpus_root)
    if not root_path.is_dir():
        raise FileNotFoundError(f"H5 corpus root does not exist: {corpus_root}")

    prev_map = _oracle_entry_map(existing_oracle) if existing_oracle else {}
    corpus_keys = sorted(d.name for d in root_path.iterdir() if d.is_dir() and not d.name.startswith("."))

    towers = []
    for ckey in corpus_keys:
        _, tid = _normalize_corpus_and_tower_id(corpus_key=ckey)
        pdir = resolve_h5_project_dir(ckey, corpus_root=root_path, fallback_roots=fallback_roots)
        if pdir is None:
            pdir = _locate_project_dir_for_digest(root_path / ckey)
        digest = compute_h5_project_digest(pdir)
        meta = extract_h5_project_meta(pdir, fallback_name=ckey)

        prev = prev_map.get(ckey, {})
        split = prev.get("split") if prev.get("split") in VALID_SPLITS else default_split
        diffs = meta["available_difficulties"]
        target_diffs = list(diffs) if diffs else ["default"]

        prev_records = list(prev.get("records") or [])
        by_key = {
            (_canonical_difficulty(r.get("difficulty"), meta), str(r.get("ending") or "default")): dict(r)
            for r in prev_records
            if isinstance(r, dict)
        }
        records = []
        seen_keys = set()
        for diff in target_diffs:
            rk = (diff, "default")
            if rk in by_key:
                rec = by_key[rk]
                rec["difficulty"] = diff
                records.append(rec)
                seen_keys.add(rk)
            else:
                records.append({
                    "difficulty": diff,
                    "ending": "default",
                    "metric": "exit_hp",
                    "top1_score": None,
                    "captured_at": None,
                    "note": "",
                })
                seen_keys.add(rk)
        for rk, rec in by_key.items():
            if rk not in seen_keys:
                records.append(rec)

        towers.append({
            "corpus_key": ckey,
            "tower_id": tid,
            "title": meta["title"],
            "split": split,
            "project_sha256": digest,
            "available_difficulties": diffs,
            "default_difficulty": meta["default_difficulty"],
            "difficulty_aliases": meta["difficulty_aliases"],
            "records": records,
        })

    return {
        "schema_version": ORACLE_SCHEMA_VERSION,
        "towers": towers,
    }


def load_oracle_file(oracle_path=DEFAULT_H5_ORACLE):
    path = Path(oracle_path)
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema_version") != ORACLE_SCHEMA_VERSION:
        raise ValueError(f"Unsupported oracle schema in {path}")
    return data


def save_oracle_file(oracle_data, oracle_path=DEFAULT_H5_ORACLE):
    if not isinstance(oracle_data, dict):
        raise ValueError("oracle_data must be a dict")
    oracle_data.setdefault("schema_version", ORACLE_SCHEMA_VERSION)
    path = Path(oracle_path)
    _write_atomic_bytes(
        path,
        (json.dumps(oracle_data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
    )
    return path


def _oracle_entry_map(oracle_data):
    if not oracle_data:
        return {}
    raw = oracle_data.get("towers") or ()
    if isinstance(raw, dict):
        return {k: dict(v, corpus_key=v.get("corpus_key", k)) for k, v in raw.items()}
    return {item["corpus_key"]: item for item in raw if isinstance(item, dict) and item.get("corpus_key")}


def _upsert_oracle_tower_list(oracle_data, entry):
    towers = oracle_data.setdefault("towers", [])
    ckey = entry["corpus_key"]
    if isinstance(towers, dict):
        towers[ckey] = entry
        return entry
    for idx, existing in enumerate(towers):
        if existing.get("corpus_key") == ckey:
            towers[idx] = entry
            return entry
    towers.append(entry)
    towers.sort(key=lambda item: item.get("corpus_key", ""))
    return entry


def record_oracle_score(
    oracle_path,
    *,
    tower_id=None,
    corpus_key=None,
    top1_score,
    difficulty="default",
    ending="default",
    metric="exit_hp",
    split=None,
    title=None,
    captured_at=None,
    note="",
    corpus_root=DEFAULT_H5_CORPUS,
    fallback_roots=(DEFAULT_LOCAL_H5_ROOT,),
):
    """Insert or update `top1_score` for a tower difficulty/ending and backfill `project_sha256`."""
    if metric not in VALID_METRICS:
        raise ValueError(f"Invalid metric {metric!r}; expected one of {VALID_METRICS}")
    if split is not None and split not in VALID_SPLITS:
        raise ValueError(f"Invalid split {split!r}; expected one of {VALID_SPLITS}")
    if top1_score is not None and (isinstance(top1_score, bool) or not isinstance(top1_score, int)):
        raise ValueError(f"top1_score must be an int or None, got {top1_score!r}")

    ckey, tid = _normalize_corpus_and_tower_id(tower_id=tower_id, corpus_key=corpus_key)
    path = Path(oracle_path)
    oracle_data = (
        load_oracle_file(path)
        if path.is_file()
        else {"schema_version": ORACLE_SCHEMA_VERSION, "towers": []}
    )
    entry_map = _oracle_entry_map(oracle_data)
    entry = dict(entry_map.get(ckey) or {
        "corpus_key": ckey,
        "tower_id": tid,
        "title": title or ckey,
        "split": split or "calibration",
        "project_sha256": None,
        "available_difficulties": [],
        "default_difficulty": "default",
        "difficulty_aliases": {},
        "records": [],
    })
    if split is not None:
        entry["split"] = split
    if title:
        entry["title"] = title

    pdir = resolve_h5_project_dir(ckey, corpus_root=corpus_root, fallback_roots=fallback_roots)
    if pdir is not None:
        entry["project_sha256"] = compute_h5_project_digest(pdir)
        meta = extract_h5_project_meta(pdir, fallback_name=entry.get("title") or ckey)
        if not title and (not entry.get("title") or entry["title"] == ckey):
            entry["title"] = meta["title"]
        if not entry.get("available_difficulties"):
            entry["available_difficulties"] = meta["available_difficulties"]
        entry["default_difficulty"] = meta["default_difficulty"]
        entry["difficulty_aliases"] = {**meta["difficulty_aliases"], **(entry.get("difficulty_aliases") or {})}

    norm_diff = _canonical_difficulty(difficulty, entry)
    norm_ending = str(ending or "default").strip() or "default"
    stamp = captured_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    records = [dict(r) for r in (entry.get("records") or ())]
    updated = False
    for rec in records:
        if (
            _canonical_difficulty(rec.get("difficulty"), entry) == norm_diff
            and (str(rec.get("ending") or "default").strip() or "default") == norm_ending
        ):
            rec.update(
                difficulty=norm_diff,
                ending=norm_ending,
                metric=metric,
                top1_score=top1_score,
                captured_at=stamp if top1_score is not None else rec.get("captured_at"),
                note=note if note != "" else rec.get("note", ""),
            )
            updated = True
            break
    if not updated:
        records.append({
            "difficulty": norm_diff,
            "ending": norm_ending,
            "metric": metric,
            "top1_score": top1_score,
            "captured_at": stamp if top1_score is not None else None,
            "note": note,
        })
    entry["records"] = records
    _upsert_oracle_tower_list(oracle_data, entry)
    save_oracle_file(oracle_data, path)
    return entry


def parse_leaderboard_text(text, *, entry=None, default_difficulty=None):
    """Parse copied H5 leaderboard lines into `{(difficulty, ending): top1_score}`."""
    known_diffs = list((entry or {}).get("available_difficulties") or ())
    alias_map = {}
    for k, v in _BUILTIN_DIFF_ALIASES.items():
        if k != "default":
            alias_map[k.lower()] = v
    if entry and isinstance(entry.get("difficulty_aliases"), dict):
        for k, v in entry["difficulty_aliases"].items():
            alias_map[str(k).strip().lower()] = v
    for d in known_diffs:
        alias_map[d.lower()] = d

    # Sort tokens longest-first so longer labels win over substrings.
    diff_tokens = sorted(
        ((tok, canon) for tok, canon in alias_map.items() if tok and tok not in ("default", "默认", "无")),
        key=lambda item: -len(item[0]),
    )
    fallback_diff = (
        default_difficulty
        or (entry or {}).get("default_difficulty")
        or ("default" if not known_diffs else known_diffs[0])
    )
    active_section_diff = None
    best_scores = {}

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("//"):
            continue

        # Section heading such as `# 简单` or `[Hard]` with no score integers.
        cleaned_dates = _DATE_RE.sub(" ", line)
        cleaned_units = _UNIT_TOKEN_RE.sub(" ", cleaned_dates)
        nums_raw = [int(m.group(0).replace(",", "")) for m in _SCORE_INT_RE.finditer(cleaned_units)]
        low_line = line.lower()
        if not nums_raw:
            for tok, canon in diff_tokens:
                if tok in low_line:
                    active_section_diff = _canonical_difficulty(canon, entry)
                    break
            continue

        # Skip pure header lines even if they contain digits like `Top 10`.
        header_hits = sum(1 for kw in _HEADER_KEYWORDS if kw in low_line)
        if header_hits >= 3 and len(nums_raw) <= 1 and ("top" in low_line or "前" in low_line):
            continue

        # Strip leading rank number only if another integer score remains on the line.
        rank_stripped = _LEADING_RANK_RE.sub("", cleaned_units, count=1)
        nums_after_rank = [int(m.group(0).replace(",", "")) for m in _SCORE_INT_RE.finditer(rank_stripped)]
        working = rank_stripped if nums_after_rank else cleaned_units

        # Extract ending tag before scanning numbers inside ending names (e.g. `结局1`).
        matched_ending = "default"
        working_no_ending = working
        for pat in _ENDING_PATTERNS:
            m_end = pat.search(working)
            if m_end:
                matched_ending = m_end.group(1).strip("[]()【】（）:：-—") or "default"
                working_no_ending = working[: m_end.start()] + " " + working[m_end.end() :]
                break

        matched_diff = None
        low_work = working.lower()
        for tok, canon in diff_tokens:
            if re.fullmatch(r"[a-z]+", tok):
                if re.search(rf"\b{re.escape(tok)}\b", low_work):
                    matched_diff = _canonical_difficulty(canon, entry)
                    break
            elif tok in low_work:
                matched_diff = _canonical_difficulty(canon, entry)
                break
        if matched_diff is None:
            matched_diff = _canonical_difficulty(active_section_diff or fallback_diff, entry)

        score_nums = [int(m.group(0).replace(",", "")) for m in _SCORE_INT_RE.finditer(working_no_ending)]
        if not score_nums:
            continue
        line_score = max(score_nums)
        key = (matched_diff, matched_ending)
        if key not in best_scores or line_score > best_scores[key]:
            best_scores[key] = line_score

    return [
        {"difficulty": diff, "ending": ending, "top1_score": score}
        for (diff, ending), score in best_scores.items()
    ]


def parse_board_file_into_oracle(
    oracle_path,
    board_file,
    *,
    tower_id=None,
    corpus_key=None,
    metric="exit_hp",
    note="",
    captured_at=None,
    corpus_root=DEFAULT_H5_CORPUS,
    fallback_roots=(DEFAULT_LOCAL_H5_ROOT,),
):
    """Parse a copied leaderboard text file and batch-upsert `top1_score` entries into oracle JSON."""
    ckey, _ = _normalize_corpus_and_tower_id(tower_id=tower_id, corpus_key=corpus_key)
    path = Path(oracle_path)
    oracle_data = load_oracle_file(path) if path.is_file() else {"schema_version": ORACLE_SCHEMA_VERSION, "towers": []}
    entry = _oracle_entry_map(oracle_data).get(ckey)
    if entry is None:
        pdir = resolve_h5_project_dir(ckey, corpus_root=corpus_root, fallback_roots=fallback_roots)
        if pdir is not None:
            entry = extract_h5_project_meta(pdir, fallback_name=ckey)

    text = Path(board_file).read_text(encoding="utf-8-sig")
    parsed_rows = parse_leaderboard_text(text, entry=entry)
    if not parsed_rows:
        raise ValueError(f"No leaderboard score rows parsed from {board_file}")

    updated_entry = None
    for row in parsed_rows:
        updated_entry = record_oracle_score(
            path,
            corpus_key=ckey,
            top1_score=row["top1_score"],
            difficulty=row["difficulty"],
            ending=row["ending"],
            metric=metric,
            note=note,
            captured_at=captured_at,
            corpus_root=corpus_root,
            fallback_roots=fallback_roots,
        )
    return parsed_rows, updated_entry


def _classify_board_metric_and_note(ending_name, top1_score):
    if ending_name and _NON_HP_BOARD_RE.search(ending_name):
        return "non_hp", "auto-sync (non-HP leaderboard category)"
    if top1_score is not None and int(top1_score) >= 10**14:
        return "non_hp", "auto-sync (composite constraint-encoded score)"
    return "exit_hp", "auto-sync (official H5 leaderboard)"


def _split_group_and_ending(grp_label, raw_ending_name, entry=None):
    ending_clean = str(raw_ending_name or "").strip()
    label_clean = str(grp_label or "").strip()
    if label_clean:
        return _canonical_difficulty(label_clean, entry), (ending_clean or "default")

    avail = list((entry or {}).get("available_difficulties") or ())
    alias_map = {}
    if entry and isinstance(entry.get("difficulty_aliases"), dict):
        for k, v in entry["difficulty_aliases"].items():
            alias_map[str(k).strip().lower()] = v
    for d in avail:
        alias_map[d.lower()] = d
    if not alias_map:
        for k, v in _BUILTIN_DIFF_ALIASES.items():
            if k not in ("default", "默认", "默认难度", "无"):
                alias_map[k.lower()] = v

    if ending_clean and alias_map:
        tokens = sorted(alias_map.items(), key=lambda kv: -len(kv[0]))
        for tok, canon in tokens:
            pat = re.compile(
                rf"^\s*(?:[\[\(【（]\s*{re.escape(tok)}\s*[\]\)】）]\s*[-—:：/]*\s*"
                rf"|{re.escape(tok)}\s*[-—:：/]+\s*)(.+)$",
                re.IGNORECASE,
            )
            m = pat.match(ending_clean)
            if m:
                if not avail or canon in avail:
                    rem = m.group(1).strip() or "default"
                    return _canonical_difficulty(canon, entry), rem

    fallback = _canonical_difficulty((entry or {}).get("default_difficulty") or "default", entry)
    return fallback, (ending_clean or "default")


def parse_h5_ssr_tower_payload(payload, *, entry=None):
    """Extract ranked `(difficulty, ending, metric, top1_score)` records from H5 SSR tower JSON."""
    if not isinstance(payload, dict) or not isinstance(payload.get("tower"), dict) or not payload["tower"]:
        return None
    tower_info = payload["tower"]
    raw_groups = payload.get("record")
    if not isinstance(raw_groups, list):
        raw_groups = []

    best_by_key = {}
    for grp in raw_groups:
        if not isinstance(grp, dict):
            continue
        grp_label = grp.get("label") or ""
        endings = grp.get("endings")
        if not isinstance(endings, list):
            continue
        for end_obj in endings:
            if not isinstance(end_obj, dict):
                continue
            raw_end_name = str(end_obj.get("name") or "").strip()
            norank = str(end_obj.get("norank") or "0").strip().lower()
            if norank not in ("0", "", "false") or "不计榜" in raw_end_name or "娱乐模式" in raw_end_name:
                continue
            subs = end_obj.get("submissions")
            if not isinstance(subs, list) or not subs:
                continue
            valid_scores = []
            frozen_board = False
            for sub in subs:
                if not isinstance(sub, dict):
                    continue
                sc = sub.get("score")
                if isinstance(sc, bool) or not isinstance(sc, (int, float)):
                    continue
                sc_int = int(sc)
                if sc_int >= _FROZEN_SCORE_SENTINEL:
                    frozen_board = True
                    break
                valid_scores.append(sc_int)
            if frozen_board or not valid_scores:
                continue
            top1 = max(valid_scores)
            diff, ending_label = _split_group_and_ending(grp_label, raw_end_name, entry=entry)
            metric, note = _classify_board_metric_and_note(raw_end_name, top1)
            rk = (diff, ending_label)
            prev = best_by_key.get(rk)
            if prev is None or top1 > prev["top1_score"]:
                best_by_key[rk] = {
                    "difficulty": diff,
                    "ending": ending_label,
                    "metric": metric,
                    "top1_score": top1,
                    "note": note,
                }

    return {
        "online_name": tower_info.get("name"),
        "online_title": tower_info.get("title"),
        "records": list(best_by_key.values()),
    }


def _build_h5_tower_page_url(slug):
    clean_slug = _validate_safe_token(slug, "online tower slug")
    parts = urlsplit(resolve_target_url(":".join(("h5mota", clean_slug))))
    return urlunsplit((parts.scheme, parts.netloc, "/tower/", urlencode({"name": clean_slug}), ""))


def _build_h5_tower_list_url(*, sections=(1,), sortmode="pass", page=1, tags=(), title=""):
    parts = urlsplit(resolve_target_url(":".join(("h5mota", "24"))))
    params = {
        "sections": json.dumps([int(s) for s in sections], separators=(",", ":")),
        "colors": "[]",
        "scope": "section",
        "sortmode": str(sortmode),
        "page": str(int(page)),
        "tags": json.dumps([str(t) for t in tags], ensure_ascii=False, separators=(",", ":")),
        "mod_of_str": "",
    }
    if title:
        params["title"] = str(title)
    return urlunsplit((parts.scheme, parts.netloc, "/backend/towers/list.php", urlencode(params), ""))


def _existing_h5_keys(oracle_data=None, corpus_root=DEFAULT_H5_CORPUS, fallback_roots=(DEFAULT_LOCAL_H5_ROOT,)):
    known = set(HISTORICAL_CALIBRATION_KEYS)
    for k in list(known):
        if k.startswith("h5mota_"):
            known.add(k.removeprefix("h5mota_"))
    if oracle_data:
        for t in oracle_data.get("towers") or ():
            ckey = t.get("corpus_key")
            tid = t.get("tower_id")
            if ckey:
                known.add(ckey)
                if ckey.startswith("h5mota_"):
                    known.add(ckey.removeprefix("h5mota_"))
            if tid:
                known.add(tid)
                known.add(f"h5mota_{tid}")
    if corpus_root is not None and Path(corpus_root).is_dir():
        for d in Path(corpus_root).iterdir():
            if d.is_dir() and not d.name.startswith("."):
                known.add(d.name)
                if d.name.startswith("h5mota_"):
                    known.add(d.name.removeprefix("h5mota_"))
    for fb in fallback_roots or ():
        if fb is not None and Path(fb).is_dir():
            for d in Path(fb).iterdir():
                if d.is_dir() and not d.name.startswith("."):
                    known.add(d.name)
                    known.add(f"h5mota_{d.name}")
    return known


def discover_online_h5_candidates(
    *,
    max_candidates=150,
    min_floors=1,
    max_list_floors=45,
    delay=0.65,
    timeout=15,
    queries=DEFAULT_DISCOVERY_QUERIES,
    skip_keys=(),
    skip_tags=_DISCOVERY_SKIP_TAGS,
    opener=None,
):
    """Politely enumerate candidate `tower_id` entries from H5mota list endpoint."""
    if max_candidates <= 0:
        return []
    cap = min(int(max_candidates), 150)
    eff_delay = max(0.6, float(delay)) if opener is None else max(0.0, float(delay))
    fetch_fn = opener or _default_opener
    seen = set(skip_keys or ())
    candidates = []
    last_req_at = None

    exhausted = set()
    max_page_rounds = max((len(q.get("pages", (1,))) for q in queries), default=0)
    for round_idx in range(max_page_rounds):
        if len(candidates) >= cap:
            break
        for q_idx, qspec in enumerate(queries):
            if len(candidates) >= cap or q_idx in exhausted:
                continue
            pages = qspec.get("pages", (1,))
            if round_idx >= len(pages):
                continue
            page = pages[round_idx]
            label = qspec.get("label") or "list"
            sections = qspec.get("sections", (1,))
            sortmode = qspec.get("sortmode", "pass")
            tags = qspec.get("tags", ())
            title = qspec.get("title", "")
            if eff_delay > 0 and last_req_at is not None:
                wait = eff_delay - (monotonic() - last_req_at)
                if wait > 0:
                    sleep(wait)
            list_url = _build_h5_tower_list_url(
                sections=sections,
                sortmode=sortmode,
                page=page,
                tags=tags,
                title=title,
            )
            status, raw = fetch_fn(list_url, timeout)
            last_req_at = monotonic()
            if status != 200:
                exhausted.add(q_idx)
                continue
            try:
                payload = json.loads(raw.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                exhausted.add(q_idx)
                continue
            if not isinstance(payload, dict) or payload.get("code") != 0:
                exhausted.add(q_idx)
                continue
            towers = payload.get("towers")
            if not isinstance(towers, list) or not towers:
                exhausted.add(q_idx)
                continue

            for item in towers:
                if len(candidates) >= cap:
                    break
                if not isinstance(item, dict):
                    continue
                tid = str(item.get("name") or "").strip()
                if not tid or not re.fullmatch(r"[A-Za-z0-9_-]+", tid):
                    continue
                ckey = f"h5mota_{tid}"
                if tid in seen or ckey in seen:
                    continue
                try:
                    floors = int(item.get("floors") or 0)
                    wins = int(item.get("win") or 0)
                except (TypeError, ValueError):
                    continue
                if floors < min_floors or floors > max_list_floors or wins <= 0:
                    continue
                raw_ctime = item.get("createtime")
                if raw_ctime is not None:
                    try:
                        if int(raw_ctime) > 0 and int(raw_ctime) < 1609459200:
                            continue
                    except (TypeError, ValueError):
                        pass
                item_tags = [str(t).strip() for t in (item.get("tags") or ()) if str(t).strip()]
                if skip_tags and any(t in skip_tags for t in item_tags):
                    continue
                seen.add(tid)
                seen.add(ckey)
                candidates.append({
                    "tower_id": tid,
                    "corpus_key": ckey,
                    "title": str(item.get("title") or tid).strip(),
                    "floors": floors,
                    "wins": wins,
                    "tags": item_tags,
                    "section": item.get("section"),
                    "source_query": f"{label}:p{page}",
                })
            if len(towers) < 20:
                exhausted.add(q_idx)

    return candidates


def _blocker_prefix_from_probe(stage, blocker):
    if not blocker:
        return stage or "unknown"
    prefix = str(blocker).split(":", 1)[0]
    rest = str(blocker).split(":", 1)[1] if ":" in str(blocker) else ""
    src = rest.split(":", 1)[0].strip().split()[0] if rest else ""
    if src in ("plugins.js", "functions.js"):
        return f"{prefix}:{src}"
    return prefix


def discover_and_ingest_h5_corpus(
    *,
    target_new=24,
    max_candidates=150,
    min_floors=1,
    max_list_floors=45,
    max_floors=55,
    delay=0.65,
    timeout=15,
    staging_root=DEFAULT_H5_STAGING,
    corpus_root=DEFAULT_H5_CORPUS,
    oracle_path=DEFAULT_H5_ORACLE,
    fallback_roots=(DEFAULT_LOCAL_H5_ROOT,),
    log_out=DEFAULT_H5_DISCOVERY_LOG,
    append_log=True,
    cleanup_staging=True,
    queries=DEFAULT_DISCOVERY_QUERIES,
    candidates=None,
    opener=None,
    captured_at=None,
    progress_cb=None,
):
    """Two-stage temporary-sandbox H5 discovery, clean `.js` ingestion, and SSR Top-1 sync."""
    eff_delay = max(0.6, float(delay)) if opener is None else max(0.0, float(delay))
    cap = min(int(max_candidates), 150)
    oracle_file = Path(oracle_path)
    if oracle_file.is_file():
        oracle_data = load_oracle_file(oracle_file)
    else:
        oracle_data = {"schema_version": ORACLE_SCHEMA_VERSION, "towers": []}

    prior_probed = []
    if append_log and log_out is not None and Path(log_out).is_file():
        try:
            prev_log = json.loads(Path(log_out).read_text(encoding="utf-8"))
            for p in prev_log.get("probed") or ():
                if isinstance(p, dict) and p.get("corpus_key"):
                    prior_probed.append(dict(p))
        except (OSError, json.JSONDecodeError):
            prior_probed = []

    skip_keys = _existing_h5_keys(oracle_data, corpus_root=corpus_root, fallback_roots=fallback_roots)
    for p in prior_probed:
        skip_keys.add(p["corpus_key"])
        if p.get("tower_id"):
            skip_keys.add(p["tower_id"])
    if candidates is None:
        cand_list = discover_online_h5_candidates(
            max_candidates=cap,
            min_floors=min_floors,
            max_list_floors=max_list_floors,
            delay=eff_delay,
            timeout=timeout,
            queries=queries,
            skip_keys=skip_keys,
            opener=opener,
        )
    else:
        cand_list = []
        for item in candidates:
            if len(cand_list) >= cap:
                break
            if isinstance(item, str):
                ckey, tid = _normalize_corpus_and_tower_id(tower_id=item)
                if tid in skip_keys or ckey in skip_keys:
                    continue
                skip_keys.update((tid, ckey))
                cand_list.append({"tower_id": tid, "corpus_key": ckey, "title": tid, "floors": None, "wins": None, "tags": [], "source_query": "explicit"})
            elif isinstance(item, dict):
                ckey, tid = _normalize_corpus_and_tower_id(
                    tower_id=item.get("tower_id"), corpus_key=item.get("corpus_key")
                )
                if tid in skip_keys or ckey in skip_keys:
                    continue
                skip_keys.update((tid, ckey))
                cand_list.append({**item, "tower_id": tid, "corpus_key": ckey})

    staging_base = Path(staging_root)
    staging_base.mkdir(parents=True, exist_ok=True)
    stamp = captured_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    accepted = []
    rejected = []
    probed_logs = []
    blocker_counts = Counter()
    tier_counts = Counter()
    decision_counts = Counter()
    last_net_at = None

    def _polite_wait():
        nonlocal last_net_at
        if eff_delay > 0 and last_net_at is not None:
            wait = eff_delay - (monotonic() - last_net_at)
            if wait > 0:
                sleep(wait)

    try:
        for idx, cand in enumerate(cand_list, 1):
            if len(accepted) >= int(target_new):
                break
            tid = cand["tower_id"]
            ckey = cand["corpus_key"]
            spec = ":".join(("h5mota", tid))
            base_url = resolve_target_url(spec)
            stage_dir = staging_base / ckey
            if stage_dir.exists():
                shutil.rmtree(stage_dir, ignore_errors=True)

            _polite_wait()
            fetch_res = fetch_h5_text_project(
                base_url,
                stage_dir,
                name=ckey,
                delay=eff_delay,
                max_floors=max_floors,
                timeout=timeout,
                offline=False,
                refresh=True,
                opener=opener,
                local_fallback_dir=None,
            )
            last_net_at = monotonic()

            stage = fetch_res.get("stage")
            prescreen = fetch_res.get("prescreen") or {}
            screen = fetch_res.get("screen") or {}
            log_item = {
                "index": idx,
                "tower_id": tid,
                "corpus_key": ckey,
                "list_title": cand.get("title"),
                "list_floors": cand.get("floors"),
                "list_wins": cand.get("wins"),
                "tags": cand.get("tags") or [],
                "source_query": cand.get("source_query"),
                "stage": stage,
                "fetched_files_count": len(fetch_res.get("fetched_files") or ()),
                "functions_sha256": prescreen.get("functions_sha256"),
            }

            if stage != "full":
                blocker = fetch_res.get("blocker") or prescreen.get("blocker") or stage
                tier = "S2_gimmick_or_unsupported" if stage == "prescreen" else None
                decision = "rejected_phase_a" if stage == "prescreen" else f"rejected_{stage}"
                b_prefix = _blocker_prefix_from_probe(stage, blocker)
                blocker_counts[b_prefix] += 1
                if tier:
                    tier_counts[tier] += 1
                decision_counts[decision] += 1
                log_item.update(decision=decision, tier=tier, blocker=blocker, blocker_prefix=b_prefix)
                probed_logs.append(log_item)
                rejected.append(log_item)
                shutil.rmtree(stage_dir, ignore_errors=True)
                if progress_cb:
                    progress_cb(log_item, len(accepted), int(target_new))
                continue

            tier = screen.get("tier")
            blocker = _primary_blocker(screen)
            if tier not in STATIC_MODELABLE_TIERS:
                decision = "rejected_phase_b"
                b_prefix = _blocker_prefix_from_probe(stage, blocker or "unsupported")
                blocker_counts[b_prefix] += 1
                if tier:
                    tier_counts[tier] += 1
                decision_counts[decision] += 1
                log_item.update(
                    decision=decision,
                    tier=tier,
                    total_maps=screen.get("total_maps"),
                    blocker=blocker,
                    blocker_prefix=b_prefix,
                )
                probed_logs.append(log_item)
                rejected.append(log_item)
                shutil.rmtree(stage_dir, ignore_errors=True)
                if progress_cb:
                    progress_cb(log_item, len(accepted), int(target_new))
                continue

            # Ensure load_h5mota agrees with screen_h5mota_project before touching corpus.
            try:
                load_h5mota(stage_dir)
            except UnsupportedTowerError as exc:
                blocker = str(exc)
                decision = "rejected_load_guard"
                b_prefix = _blocker_prefix_from_probe(stage, blocker)
                blocker_counts[b_prefix] += 1
                tier_counts["S2_gimmick_or_unsupported"] += 1
                decision_counts[decision] += 1
                log_item.update(
                    decision=decision,
                    tier="S2_gimmick_or_unsupported",
                    total_maps=screen.get("total_maps"),
                    blocker=blocker,
                    blocker_prefix=b_prefix,
                )
                probed_logs.append(log_item)
                rejected.append(log_item)
                shutil.rmtree(stage_dir, ignore_errors=True)
                if progress_cb:
                    progress_cb(log_item, len(accepted), int(target_new))
                continue

            meta = extract_h5_project_meta(stage_dir, fallback_name=cand.get("title") or ckey)
            temp_entry = {
                "corpus_key": ckey,
                "tower_id": tid,
                "title": meta["title"],
                "split": "calibration",
                "available_difficulties": meta["available_difficulties"],
                "default_difficulty": meta["default_difficulty"],
                "difficulty_aliases": meta["difficulty_aliases"],
            }
            slugs = _resolve_online_slug_candidates(ckey, tid, meta) or (tid,)
            ssr_res = None
            for slug in slugs:
                _polite_wait()
                ssr_res = fetch_h5_leaderboard_scores(slug, entry=temp_entry, timeout=timeout, opener=opener)
                last_net_at = monotonic()
                if ssr_res["status"] == "ok" and ssr_res.get("records"):
                    break

            online_recs = list((ssr_res or {}).get("records") or ())
            exit_hp_recs = [
                r for r in online_recs
                if r.get("metric") == "exit_hp"
                and isinstance(r.get("top1_score"), int)
                and not isinstance(r.get("top1_score"), bool)
                and r["top1_score"] > 0
            ]
            if not exit_hp_recs:
                decision = "rejected_no_exit_hp_oracle"
                b_prefix = "no_exit_hp_leaderboard"
                blocker_counts[b_prefix] += 1
                tier_counts[tier] += 1
                decision_counts[decision] += 1
                log_item.update(
                    decision=decision,
                    tier=tier,
                    total_maps=screen.get("total_maps"),
                    blocker=f"no_exit_hp_leaderboard:status={(ssr_res or {}).get('status')},records={len(online_recs)}",
                    blocker_prefix=b_prefix,
                )
                probed_logs.append(log_item)
                rejected.append(log_item)
                shutil.rmtree(stage_dir, ignore_errors=True)
                if progress_cb:
                    progress_cb(log_item, len(accepted), int(target_new))
                continue

            # Candidate passed Phase A, Phase B, load_h5mota, AND has >=1 valid exit_hp Top-1 record!
            ing = ingest_local_h5(stage_dir, tower_id=tid, corpus_key=ckey, dest_root=corpus_root)
            new_entry = {
                "corpus_key": ckey,
                "tower_id": tid,
                "title": meta["title"] or (ssr_res or {}).get("online_title") or cand.get("title") or ckey,
                "split": "calibration",
                "project_sha256": ing["project_sha256"],
                "available_difficulties": meta["available_difficulties"],
                "default_difficulty": meta["default_difficulty"],
                "difficulty_aliases": meta["difficulty_aliases"],
                "records": [
                    {
                        "difficulty": orec["difficulty"],
                        "ending": orec["ending"],
                        "metric": orec["metric"],
                        "top1_score": orec["top1_score"],
                        "captured_at": stamp,
                        "note": orec["note"],
                    }
                    for orec in online_recs
                ],
            }
            _upsert_oracle_tower_list(oracle_data, new_entry)
            save_oracle_file(oracle_data, oracle_file)

            tier_counts[ing["tier"]] += 1
            decision_counts["accepted"] += 1
            log_item.update(
                decision="accepted",
                tier=ing["tier"],
                total_maps=screen.get("total_maps"),
                monsters_total=screen.get("monsters_total"),
                shops_count=screen.get("shops_count"),
                project_sha256=ing["project_sha256"],
                oracle_records_total=len(online_recs),
                oracle_exit_hp_records=len(exit_hp_recs),
                max_exit_hp_top1=max(r["top1_score"] for r in exit_hp_recs),
                reasons=screen.get("reasons") or [],
            )
            probed_logs.append(log_item)
            accepted.append(log_item)
            shutil.rmtree(stage_dir, ignore_errors=True)
            if progress_cb:
                progress_cb(log_item, len(accepted), int(target_new))
    finally:
        if cleanup_staging and staging_base.exists():
            shutil.rmtree(staging_base, ignore_errors=True)

    merged_by_key = {}
    for p in prior_probed:
        merged_by_key[p["corpus_key"]] = p
    for p in probed_logs:
        merged_by_key[p["corpus_key"]] = p
    all_probed = []
    for idx_all, item in enumerate(merged_by_key.values(), 1):
        row = dict(item)
        row["index"] = idx_all
        all_probed.append(row)
    all_accepted = [x for x in all_probed if x.get("decision") == "accepted"]
    all_rejected = [x for x in all_probed if x.get("decision") != "accepted"]
    all_blockers = Counter(x["blocker_prefix"] for x in all_rejected if x.get("blocker_prefix"))

    summary = {
        "captured_at": stamp,
        "target_new": int(target_new),
        "round_candidates_enumerated": len(cand_list),
        "round_candidates_probed": len(probed_logs),
        "round_accepted_count": len(accepted),
        "candidates_enumerated": len(all_probed),
        "candidates_probed": len(all_probed),
        "accepted_count": len(all_accepted),
        "rejected_count": len(all_rejected),
        "decision_counts": dict(Counter(x.get("decision") for x in all_probed)),
        "probed_tier_counts": dict(Counter(x["tier"] for x in all_probed if x.get("tier"))),
        "accepted_tier_counts": dict(Counter(x["tier"] for x in all_accepted if x.get("tier"))),
        "top_blockers": all_blockers.most_common(),
        "accepted_corpus_keys": [x["corpus_key"] for x in all_accepted],
    }
    report_payload = {
        "summary": summary,
        "accepted": all_accepted,
        "probed": all_probed,
    }
    if log_out is not None:
        _write_atomic_bytes(
            Path(log_out),
            (json.dumps(report_payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        )
    return report_payload


def fetch_h5_leaderboard_scores(tower_id, *, entry=None, timeout=15, opener=None):
    """Fetch and parse official H5mota leaderboard Top-1 scores for `tower_id`."""
    raw_id = _validate_safe_token(tower_id, "tower_id")
    slug = raw_id.removeprefix("h5mota_") if raw_id.startswith("h5mota_") else raw_id
    page_url = _build_h5_tower_page_url(slug)
    fetch_fn = opener or _default_opener
    status, raw = fetch_fn(page_url, timeout)
    if status == 404:
        return {"tower_id": slug, "status": "unlisted", "online_title": None, "records": []}
    if status != 200:
        raise OSError(f"HTTP {status} while querying leaderboard for {slug!r}")

    html = raw.decode("utf-8", errors="replace")
    m_ssr = _SSR_TOWER_JSON_RE.search(html)
    if not m_ssr:
        return {"tower_id": slug, "status": "unlisted", "online_title": None, "records": []}
    try:
        payload = json.loads(m_ssr.group(1))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Malformed SSR leaderboard JSON for {slug!r}: {exc}") from exc

    parsed = parse_h5_ssr_tower_payload(payload, entry=entry)
    if parsed is None:
        return {"tower_id": slug, "status": "unlisted", "online_title": None, "records": []}
    return {
        "tower_id": slug,
        "status": "ok",
        "online_title": parsed["online_title"],
        "records": parsed["records"],
    }


def _resolve_online_slug_candidates(ckey, tid, meta):
    h5_name = (meta or {}).get("h5_name")
    if h5_name == "template" and ckey == "ckcz123__mota-js":
        return ("template",)
    out = []
    if h5_name:
        out.append(h5_name)
    if tid and tid not in out and "__" not in tid:
        out.append(tid)
    return tuple(out)


def sync_oracle_scores(
    oracle_path=DEFAULT_H5_ORACLE,
    *,
    tower_id=None,
    corpus_key=None,
    sync_all=False,
    delay=0.6,
    timeout=15,
    corpus_root=DEFAULT_H5_CORPUS,
    fallback_roots=(DEFAULT_LOCAL_H5_ROOT,),
    opener=None,
    captured_at=None,
):
    """Automatically sync online H5mota Top-1 scores into `datasets/h5_leaderboard_oracle.json`."""
    path = Path(oracle_path)
    if path.is_file():
        oracle_data = load_oracle_file(path)
    elif sync_all and Path(corpus_root).is_dir():
        oracle_data = build_oracle_skeleton(corpus_root, fallback_roots=fallback_roots)
    else:
        oracle_data = {"schema_version": ORACLE_SCHEMA_VERSION, "towers": []}

    entry_map = _oracle_entry_map(oracle_data)
    if sync_all:
        if Path(corpus_root).is_dir():
            for d in sorted(Path(corpus_root).iterdir()):
                if d.is_dir() and not d.name.startswith(".") and d.name not in entry_map:
                    _, dtid = _normalize_corpus_and_tower_id(corpus_key=d.name)
                    entry_map[d.name] = {
                        "corpus_key": d.name,
                        "tower_id": dtid,
                        "title": d.name,
                        "split": "calibration",
                        "project_sha256": None,
                        "available_difficulties": [],
                        "default_difficulty": "default",
                        "difficulty_aliases": {},
                        "records": [],
                    }
        target_keys = sorted(entry_map)
    else:
        ckey, tid = _normalize_corpus_and_tower_id(tower_id=tower_id, corpus_key=corpus_key)
        if ckey not in entry_map:
            entry_map[ckey] = {
                "corpus_key": ckey,
                "tower_id": tid,
                "title": ckey,
                "split": "calibration",
                "project_sha256": None,
                "available_difficulties": [],
                "default_difficulty": "default",
                "difficulty_aliases": {},
                "records": [],
            }
        target_keys = [ckey]

    stamp = captured_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    synced = []
    unlisted = []
    empty = []
    total_records_updated = 0
    did_request = False

    for ckey in target_keys:
        entry = dict(entry_map[ckey])
        _, tid = _normalize_corpus_and_tower_id(corpus_key=ckey)
        pdir = resolve_h5_project_dir(ckey, corpus_root=corpus_root, fallback_roots=fallback_roots)
        meta = None
        if pdir is not None:
            entry["project_sha256"] = compute_h5_project_digest(pdir)
            meta = extract_h5_project_meta(pdir, fallback_name=entry.get("title") or ckey)
            if not entry.get("title") or entry["title"] == ckey:
                entry["title"] = meta["title"]
            if not entry.get("available_difficulties"):
                entry["available_difficulties"] = meta["available_difficulties"]
            entry["default_difficulty"] = meta["default_difficulty"]
            entry["difficulty_aliases"] = {**meta["difficulty_aliases"], **(entry.get("difficulty_aliases") or {})}

        slugs = _resolve_online_slug_candidates(ckey, entry.get("tower_id") or tid, meta)
        if not slugs:
            unlisted.append(ckey)
            _upsert_oracle_tower_list(oracle_data, entry)
            continue

        fetch_res = None
        for slug in slugs:
            if did_request and delay and delay > 0:
                sleep(delay)
            fetch_res = fetch_h5_leaderboard_scores(slug, entry=entry, timeout=timeout, opener=opener)
            did_request = True
            if fetch_res["status"] == "ok":
                break

        if fetch_res is None or fetch_res["status"] == "unlisted":
            unlisted.append(ckey)
            _upsert_oracle_tower_list(oracle_data, entry)
            continue

        online_recs = fetch_res["records"]
        if not online_recs:
            empty.append(ckey)
            _upsert_oracle_tower_list(oracle_data, entry)
            continue

        diffs_with_online = {r["difficulty"] for r in online_recs}
        kept_records = [
            dict(r)
            for r in (entry.get("records") or ())
            if not str(r.get("note") or "").startswith("auto-sync")
            and not (
                r.get("top1_score") is None
                and (str(r.get("ending") or "default").strip() or "default") == "default"
                and _canonical_difficulty(r.get("difficulty"), entry) in diffs_with_online
            )
        ]
        by_rk = {
            (
                _canonical_difficulty(r.get("difficulty"), entry),
                str(r.get("ending") or "default").strip() or "default",
            ): r
            for r in kept_records
        }
        for orec in online_recs:
            rk = (orec["difficulty"], orec["ending"])
            if rk in by_rk:
                by_rk[rk].update(
                    difficulty=orec["difficulty"],
                    ending=orec["ending"],
                    metric=orec["metric"],
                    top1_score=orec["top1_score"],
                    captured_at=stamp,
                    note=orec["note"],
                )
            else:
                new_r = {
                    "difficulty": orec["difficulty"],
                    "ending": orec["ending"],
                    "metric": orec["metric"],
                    "top1_score": orec["top1_score"],
                    "captured_at": stamp,
                    "note": orec["note"],
                }
                kept_records.append(new_r)
                by_rk[rk] = new_r
            total_records_updated += 1

        entry["records"] = kept_records
        _upsert_oracle_tower_list(oracle_data, entry)
        synced.append(ckey)

    save_oracle_file(oracle_data, path)
    return {
        "synced": synced,
        "unlisted": unlisted,
        "empty": empty,
        "total_records_updated": total_records_updated,
        "oracle_path": str(path),
    }


_ENDING_FLOOR_RE = re.compile(r"(?:^|[^\d])(\d+)\s*(?:层|F\b|楼)", re.IGNORECASE)
_FLOOR_ID_NUM_RE = re.compile(r"(?:MT|F|FLOOR)[_-]?(\d+)$", re.IGNORECASE)


def _extract_ending_floor_num(text):
    if not text:
        return None
    m = _ENDING_FLOOR_RE.search(str(text))
    return int(m.group(1)) if m else None


def _extract_floor_id_num(value):
    if value is None:
        return None
    if isinstance(value, int) and not isinstance(value, bool):
        return int(value)
    s = str(value).strip()
    if not s:
        return None
    m = _FLOOR_ID_NUM_RE.search(s)
    if m:
        return int(m.group(1))
    m2 = _ENDING_FLOOR_RE.search(s)
    if m2:
        return int(m2.group(1))
    if s.isdigit():
        return int(s)
    return None


def _infer_project_exit_floor_num(project_dir):
    if project_dir is None:
        return None
    try:
        tower = load_h5mota(project_dir)
    except Exception:
        return None
    exit_at = getattr(tower, "exit_at", None)
    if not exit_at or not isinstance(exit_at, (tuple, list)):
        return None
    fnum = exit_at[0]
    try:
        data = _parse_source((Path(project_dir) / "data.js").read_text(encoding="utf-8-sig"), "data.js", "data")
        floor_ids = _array(_object(data.get("main", {}), "main").get("floorIds"), "floorIds")
        if 1 <= fnum <= len(floor_ids):
            fid_num = _extract_floor_id_num(floor_ids[fnum - 1])
            if fid_num is not None:
                return fid_num
    except Exception:
        pass
    return int(fnum)


def _filter_by_ending_hint(scored, trial, *, project_dir=None):
    if len(scored) <= 1:
        return scored
    hp_scored = [r for r in scored if r.get("metric", "exit_hp") == "exit_hp"]
    pool = hp_scored if len(hp_scored) > 1 else scored
    if len(pool) <= 1:
        return scored

    raw_ending = str((trial or {}).get("ending") or "").strip()
    if raw_ending:
        exact = [r for r in pool if str(r.get("ending") or "").strip() == raw_ending]
        if exact:
            return exact
        sub = [r for r in pool if raw_ending in str(r.get("ending") or "")]
        if sub:
            return sub

    floor_tagged = [(r, _extract_ending_floor_num(r.get("ending"))) for r in pool]
    distinct_floors = {fn for _, fn in floor_tagged if fn is not None}
    if len(distinct_floors) > 1:
        target_floor = None
        if trial:
            for key in ("exit_floor_id", "exit_floor_num", "exit_floor"):
                if trial.get(key) is not None:
                    target_floor = _extract_floor_id_num(trial.get(key))
                    if target_floor is not None:
                        break
        if target_floor is None and project_dir is not None:
            target_floor = _infer_project_exit_floor_num(project_dir)
        if target_floor is not None:
            matched = [r for r, fn in floor_tagged if fn == target_floor]
            if matched:
                return matched
    return scored


def _select_aligned_record(entry, trial, *, project_dir=None):
    records = list(entry.get("records") or ())
    if not records:
        return None, "default"

    def _pick_best(cands):
        scored = [r for r in cands if r.get("top1_score") is not None]
        if scored:
            filtered = _filter_by_ending_hint(scored, trial, project_dir=project_dir)
            filtered.sort(key=lambda r: (0 if r.get("metric", "exit_hp") == "exit_hp" else 1, -int(r["top1_score"])))
            return filtered[0]
        return None

    raw_diff = (trial or {}).get("difficulty")
    if raw_diff:
        target_diff = _canonical_difficulty(raw_diff, entry)
        cands = [
            r for r in records
            if _canonical_difficulty(r.get("difficulty"), entry) == target_diff
        ]
        if not cands:
            return None, target_diff
        best = _pick_best(cands)
        return (best if best is not None else cands[0]), target_diff

    def_diff = _canonical_difficulty(entry.get("default_difficulty") or "default", entry)
    pref_diffs = [def_diff]
    if "default" not in pref_diffs:
        pref_diffs.append("default")
    if "Normal" not in pref_diffs and "Normal" in (entry.get("available_difficulties") or ()):
        pref_diffs.append("Normal")

    for dname in pref_diffs:
        cands = [r for r in records if _canonical_difficulty(r.get("difficulty"), entry) == dname]
        best = _pick_best(cands)
        if best is not None:
            return best, dname
    for dname in pref_diffs:
        cands = [r for r in records if _canonical_difficulty(r.get("difficulty"), entry) == dname]
        if cands:
            return cands[0], dname

    if len(records) == 1:
        only = records[0]
        return only, _canonical_difficulty(only.get("difficulty"), entry)
    scored_any = [r for r in records if r.get("top1_score") is not None]
    if scored_any and def_diff == "default":
        filtered_any = _filter_by_ending_hint(scored_any, trial, project_dir=project_dir)
        filtered_any.sort(key=lambda r: (0 if r.get("metric", "exit_hp") == "exit_hp" else 1, -int(r["top1_score"])))
        chosen = filtered_any[0]
        return chosen, _canonical_difficulty(chosen.get("difficulty"), entry)
    return records[0], _canonical_difficulty(records[0].get("difficulty"), entry)


def evaluate_against_oracle(
    screen_records,
    oracle_data,
    *,
    corpus_root=DEFAULT_H5_CORPUS,
    fallback_roots=(DEFAULT_LOCAL_H5_ROOT,),
):
    """Post-hoc compare completed H5 screening/trial records against leaderboard oracle records."""
    entry_map = _oracle_entry_map(oracle_data)
    evaluations = []

    for rec in screen_records:
        ckey = rec.get("rel_path") or rec.get("name") or ""
        entry = entry_map.get(ckey)
        trial = rec.get("trial") or {}
        trial_status = trial.get("status")

        local_sha = rec.get("project_sha256")
        pdir = None
        if local_sha is None or entry is None:
            proj_hint = rec.get("project_root")
            pdir = (
                resolve_h5_project_dir(proj_hint, corpus_root=corpus_root, fallback_roots=fallback_roots)
                if proj_hint
                else None
            )
            if pdir is None and ckey:
                pdir = resolve_h5_project_dir(ckey, corpus_root=corpus_root, fallback_roots=fallback_roots)
            if pdir is None and corpus_root is not None:
                pdir = resolve_h5_project_dir(corpus_root, corpus_root=corpus_root, fallback_roots=fallback_roots)
            if local_sha is None and pdir is not None:
                try:
                    local_sha = compute_h5_project_digest(pdir)
                except FileNotFoundError:
                    local_sha = None
            if entry is None and pdir is not None and pdir.parent.name in entry_map:
                ckey = pdir.parent.name
                entry = entry_map[ckey]

        if entry is None:
            eval_item = {
                "corpus_key": ckey,
                "oracle_status": "pending_score",
                "registered": False,
                "aligned_difficulty": trial.get("difficulty") or "default",
                "metric": None,
                "top1_score": None,
                "exit_hp": trial.get("exit_hp"),
                "optimality_ratio": None,
                "hp_gap": None,
                "oracle_sha256": None,
                "local_sha256": local_sha,
            }
            evaluations.append(eval_item)
            continue

        oracle_sha = entry.get("project_sha256")
        if pdir is None:
            proj_hint = rec.get("project_root")
            pdir = (
                resolve_h5_project_dir(proj_hint, corpus_root=corpus_root, fallback_roots=fallback_roots)
                if proj_hint
                else None
            )
            if pdir is None and ckey:
                pdir = resolve_h5_project_dir(ckey, corpus_root=corpus_root, fallback_roots=fallback_roots)
        matched_rec, aligned_diff = _select_aligned_record(entry, trial, project_dir=pdir)
        metric = (matched_rec or {}).get("metric", "exit_hp")
        top1 = (matched_rec or {}).get("top1_score")

        base = {
            "corpus_key": ckey,
            "title": entry.get("title") or ckey,
            "split": entry.get("split", "calibration"),
            "registered": True,
            "aligned_difficulty": aligned_diff,
            "ending": (matched_rec or {}).get("ending", "default"),
            "metric": metric,
            "top1_score": top1,
            "exit_hp": trial.get("exit_hp"),
            "optimality_ratio": None,
            "hp_gap": None,
            "oracle_sha256": oracle_sha,
            "local_sha256": local_sha,
        }

        if oracle_sha and local_sha and oracle_sha != local_sha:
            base["oracle_status"] = "version_mismatch"
        elif top1 is None:
            base["oracle_status"] = "pending_score"
        elif metric != "exit_hp":
            base["oracle_status"] = "non_hp_metric"
        elif trial_status == "verified":
            exit_hp = int(trial["exit_hp"])
            top1_int = int(top1)
            if exit_hp > top1_int:
                base["oracle_status"] = "OVER_ORACLE_ALERT"
                base["optimality_ratio"] = (exit_hp / top1_int) if top1_int > 0 else None
                base["hp_gap"] = top1_int - exit_hp
            elif exit_hp == top1_int:
                base["oracle_status"] = "OPTIMAL_MATCH"
                base["optimality_ratio"] = 1.0
                base["hp_gap"] = 0
            else:
                base["oracle_status"] = "SUBOPTIMAL_GAP"
                base["optimality_ratio"] = (exit_hp / top1_int) if top1_int > 0 else 0.0
                base["hp_gap"] = top1_int - exit_hp
        elif trial_status == "no_solution_within_budget":
            base["oracle_status"] = "UNSOLVED_TARGET"
            for fkey in ("best_near_req", "best_near_hp", "total_events", "expanded", "near_summary"):
                if fkey in trial:
                    base[fkey] = trial[fkey]
        else:
            base["oracle_status"] = "blocked_with_oracle"

        evaluations.append(base)

    return evaluations


def format_oracle_cell(oracle_info):
    """Render a compact Markdown cell for `H5_SCREEN_REPORT.md`."""
    if not oracle_info:
        return "待录入"
    status = oracle_info.get("oracle_status")
    top1 = oracle_info.get("top1_score")
    if status in (None, "pending_score"):
        return "待录入"
    if status == "version_mismatch":
        return "版本漂移 (`version_mismatch`)"
    if status == "non_hp_metric":
        return f"榜首 {top1}（非HP口径 `non_hp`）"
    if status == "OVER_ORACLE_ALERT":
        diff = int(oracle_info["exit_hp"]) - int(top1)
        return f"`OVER_ORACLE_ALERT`（榜首 {top1}，超出 +{diff}）"
    if status == "OPTIMAL_MATCH":
        return f"榜首 {top1} / 达成率 100.0%"
    if status == "SUBOPTIMAL_GAP":
        ratio = oracle_info.get("optimality_ratio")
        pct = f"{ratio * 100.0:.1f}%" if ratio is not None else "—"
        gap = oracle_info.get("hp_gap")
        return f"榜首 {top1} / 达成率 {pct}（差 {gap}）"
    if status == "UNSOLVED_TARGET":
        return f"榜首 {top1} / 未通关 (`UNSOLVED_TARGET`)"
    if status == "blocked_with_oracle":
        return f"榜首 {top1}（机制未支持）"
    return "待录入"


def probe_unsolved_frontier(project_dir, *, seconds=15.0, difficulty=None):
    """Run solver strictly without oracle data to collect frontier `best_near_req` / `near_hp`."""
    tower = load_h5mota(project_dir, difficulty=difficulty)
    sol, stats = solve_tower(tower, seconds=seconds)
    near_state = stats.get("best_near_state") or {}
    near_parts = []
    if near_state:
        near_parts.append(
            f"ATK={near_state.get('attack')}/DEF={near_state.get('defense')}/MDEF={near_state.get('ward')}"
        )
        if near_state.get("hatred"):
            near_parts.append(f"hatred={near_state['hatred']}")
    out = {
        "solved": sol is not None,
        "exit_hp": sol.state.hp if sol is not None else None,
        "best_near_req": stats.get("best_near_req"),
        "best_near_hp": stats.get("best_near_hp"),
        "total_events": len(tower.events),
        "expanded": stats.get("expanded"),
        "elapsed_seconds": stats.get("elapsed_seconds"),
        "near_summary": ", ".join(near_parts) if near_parts else "",
    }
    return out


def assign_stratified_splits(
    oracle_data,
    screen_records,
    *,
    frozen_calibration_keys=HISTORICAL_CALIBRATION_KEYS,
):
    """Keep frozen historical towers in `calibration` and stratify new static towers 1:1 into calibration/holdout."""
    frozen = set(frozen_calibration_keys or ())
    rec_by_key = {(r.get("rel_path") or r.get("name")): r for r in screen_records}
    entry_map = _oracle_entry_map(oracle_data)

    for ckey in frozen:
        if ckey in entry_map:
            entry_map[ckey]["split"] = "calibration"

    strata = {}
    for ckey, entry in sorted(entry_map.items()):
        if ckey in frozen:
            continue
        rec = rec_by_key.get(ckey) or {}
        tier = rec.get("tier")
        if tier not in STATIC_MODELABLE_TIERS:
            entry["split"] = "calibration"
            continue
        trial_status = (rec.get("trial") or {}).get("status")
        solved_flag = "solved" if trial_status == "verified" else "unsolved"
        strata.setdefault((tier, solved_flag), []).append(ckey)

    ordered_new_keys = []
    for solved_flag in ("solved", "unsolved"):
        for tier in STATIC_MODELABLE_TIERS:
            ordered_new_keys.extend(sorted(strata.get((tier, solved_flag), ())))

    assignments = {}
    for idx, ckey in enumerate(ordered_new_keys):
        split_val = "calibration" if idx % 2 == 0 else "holdout"
        entry_map[ckey]["split"] = split_val
        assignments[ckey] = split_val

    oracle_data["towers"] = [entry_map[k] for k in sorted(entry_map)]
    return assignments


def summarize_oracle_splits(static_evals):
    """Compute pass rate, median/mean optimality ratio, and OVER_ORACLE_ALERT counts by split."""
    buckets = {"calibration": [], "holdout": [], "all": []}
    for rec, ev in static_evals:
        sp = ev.get("split") if ev.get("split") in VALID_SPLITS else "calibration"
        buckets[sp].append((rec, ev))
        buckets["all"].append((rec, ev))

    out = {}
    for sp in ("calibration", "holdout", "all"):
        rows = buckets[sp]
        total = len(rows)
        solved = sum(1 for rec, _ in rows if (rec.get("trial") or {}).get("status") == "verified")
        over_alerts = sum(1 for _, ev in rows if ev.get("oracle_status") == "OVER_ORACLE_ALERT")
        ratios = [
            float(ev["optimality_ratio"])
            for _, ev in rows
            if ev.get("oracle_status") in ("OPTIMAL_MATCH", "SUBOPTIMAL_GAP", "OVER_ORACLE_ALERT")
            and ev.get("optimality_ratio") is not None
        ]
        out[sp] = {
            "static_count": total,
            "solved_count": solved,
            "pass_rate": (solved / total) if total > 0 else None,
            "ratio_count": len(ratios),
            "median_ratio": statistics.median(ratios) if ratios else None,
            "mean_ratio": (sum(ratios) / len(ratios)) if ratios else None,
            "over_oracle_alerts": over_alerts,
        }
    return out


def render_oracle_gap_report(screen_records, evaluations, oracle_data):
    """Render `docs/reports/H5_ORACLE_GAP_REPORT.md`."""
    status_counts = Counter(ev["oracle_status"] for ev in evaluations)
    rec_by_key = {(r.get("rel_path") or r.get("name")): r for r in screen_records}
    entry_map = _oracle_entry_map(oracle_data)

    static_evals = []
    for ev in evaluations:
        rec = rec_by_key.get(ev["corpus_key"], {})
        if rec.get("tier") in STATIC_MODELABLE_TIERS:
            static_evals.append((rec, ev))

    split_summary = summarize_oracle_splits(static_evals)

    def _fmt_split_row(label, stats):
        tot = stats["static_count"]
        sol = stats["solved_count"]
        pass_col = f"{sol}/{tot} ({stats['pass_rate'] * 100.0:.1f}%)" if tot > 0 else "0/0 (—)"
        med_col = f"{stats['median_ratio'] * 100.0:.1f}%" if stats["median_ratio"] is not None else "—"
        mean_col = f"{stats['mean_ratio'] * 100.0:.1f}%" if stats["mean_ratio"] is not None else "—"
        return (
            label,
            str(tot),
            pass_col,
            str(stats["ratio_count"]),
            med_col,
            mean_col,
            str(stats["over_oracle_alerts"]),
        )

    lines = [
        "# H5mota 离线榜首标尺与零泄露差距对标报告",
        "",
        "## 一、对标总览与防作弊隔离声明",
        "",
        "- **物理隔离契约**：求解内核（`static_solver` / `s2_accel` / `lns_polish` / `h5_spatial_tools` / `ir` / `rust_core` / `mota_rs`）零读取榜首标尺；本报告全部对标指标均在求解与 `verify_records(require_economy=True)` 彻底完成后离线计算。",
        f"- 标尺库收录塔数：**{len(entry_map)}**（当前筛查对齐条目：**{len(evaluations)}**，静态可建模塔：**{len(static_evals)}**）",
        "- 对标状态统计：" + "，".join(f"`{k}` **{v}**" for k, v in sorted(status_counts.items())),
        "",
        "| 数据集划分 (`split`) | 静态塔数 | 通关数 / 通关率 | 有效达成率样本 | 中位榜首达成率 | 平均榜首达成率 | `OVER_ORACLE_ALERT` |",
        "| :--- | ---: | :--- | ---: | ---: | ---: | ---: |",
    ]
    for label, key in (
        ("`calibration`（校准集）", "calibration"),
        ("`holdout`（留出盲测集）", "holdout"),
        ("**全部静态集（合计）**", "all"),
    ):
        lines.append("| " + " | ".join(map(_md_cell, _fmt_split_row(label, split_summary[key]))) + " |")

    lines.extend([
        "",
        "## 二、静态塔求解与榜首差距明细",
        "",
        "| 标识 | 标题 | 划分 | 分级 | 对齐难度 | 求解状态 / 出塔 HP | 榜首标尺分 | 达成率 / 差距 | 对标判定 | 未通塔前沿诊断 |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | ---: | :--- | :--- | :--- |",
    ])

    for rec, ev in static_evals:
        ckey = ev["corpus_key"]
        title = ev.get("title") or ckey
        split_tag = f"`{ev.get('split', 'calibration')}`"
        tier = f"`{rec.get('tier')}`"
        diff = f"`{ev.get('aligned_difficulty', 'default')}`"
        trial = rec.get("trial") or {}
        t_status = trial.get("status") or "—"
        if t_status == "verified":
            sol_col = f"`verified` / **{trial['exit_hp']}**（最低 {trial.get('lowest_hp')}，{trial.get('steps')} 步）"
        elif t_status == "no_solution_within_budget":
            sol_col = f"`no_solution_within_budget`（{trial.get('seconds_budget', 15):g}s）"
        else:
            sol_col = f"`{t_status}`"

        top1 = ev.get("top1_score")
        ending_tag = ev.get("ending")
        if top1 is None:
            top1_col = "待录入"
        elif ending_tag and ending_tag != "default":
            top1_col = f"{top1}（{ending_tag}）"
        else:
            top1_col = str(top1)
        ostatus = ev["oracle_status"]
        if ostatus == "OPTIMAL_MATCH":
            gap_col = "100.0%（差 0）"
        elif ostatus == "SUBOPTIMAL_GAP":
            ratio = ev.get("optimality_ratio")
            pct = f"{ratio * 100.0:.1f}%" if ratio is not None else "—"
            gap_col = f"{pct}（差 {ev.get('hp_gap')}）"
        elif ostatus == "OVER_ORACLE_ALERT":
            gap_col = f"**超出 +{int(ev['exit_hp']) - int(top1)}**"
        elif ostatus == "non_hp_metric":
            gap_col = "非 HP 口径豁免"
        else:
            gap_col = "—"

        near_req = ev.get("best_near_req", trial.get("best_near_req"))
        near_hp = ev.get("best_near_hp", trial.get("best_near_hp"))
        tot_ev = ev.get("total_events", trial.get("total_events"))
        near_sum = ev.get("near_summary", trial.get("near_summary", ""))
        if t_status == "no_solution_within_budget" and near_req is not None:
            denom = f"/{tot_ev}" if tot_ev else ""
            frontier_col = f"near_req={near_req}{denom}, near_hp={near_hp}"
            if near_sum:
                frontier_col += f" ({near_sum})"
        else:
            frontier_col = "—"

        cells = (
            f"`{ckey}`",
            title,
            split_tag,
            tier,
            diff,
            sol_col,
            top1_col,
            gap_col,
            f"`{ostatus}`",
            frontier_col,
        )
        lines.append("| " + " | ".join(map(_md_cell, cells)) + " |")

    lines.extend([
        "",
        "## 三、标尺库指纹与录入台账（全量）",
        "",
        "| 标识 | 标题 | 划分 (`split`) | 脚本指纹 (`project_sha256` 前12位) | 可用难度 | 已录入标尺条数 |",
        "| :--- | :--- | :--- | :--- | :--- | ---: |",
    ])
    for ckey, entry in sorted(entry_map.items()):
        sha_short = (entry.get("project_sha256") or "—")[:12]
        diffs = ", ".join(entry.get("available_difficulties") or ()) or "default"
        recs = entry.get("records") or ()
        scored_cnt = sum(1 for r in recs if r.get("top1_score") is not None)
        cells = (
            f"`{ckey}`",
            entry.get("title") or ckey,
            f"`{entry.get('split', 'calibration')}`",
            f"`{sha_short}`",
            diffs,
            f"{scored_cnt}/{len(recs)}",
        )
        lines.append("| " + " | ".join(map(_md_cell, cells)) + " |")
    lines.append("")
    return "\n".join(lines)


def _sanitize_hof_token(text, default="default"):
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(text or "").strip()).strip("_")
    return cleaned or default


def _milestone_stage_rank(milestone):
    if not milestone:
        return 1_000_000  # Full-tower completion outranks partial floor slices
    s = str(milestone).strip().upper()
    if s in ("FULL", "FULL_51F", "WIN", "COMPLETE"):
        return 1_000_000
    m = re.search(r"(\d+)", s)
    return int(m.group(1)) if m else 0


def _refresh_hof_index(out_dir):
    out_path = Path(out_dir)
    if not out_path.is_dir():
        return []
    entries = []
    for jp in sorted(out_path.glob("*.json")):
        if jp.name == "INDEX.json":
            continue
        try:
            meta = json.loads(jp.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(meta, dict) or not meta.get("html_file"):
            continue
        entries.append(
            {
                "corpus_key": meta.get("corpus_key"),
                "title": meta.get("title"),
                "difficulty": meta.get("difficulty"),
                "ending": meta.get("ending"),
                "milestone": meta.get("milestone"),
                "exit_hp": meta.get("exit_hp"),
                "lowest_hp": meta.get("lowest_hp"),
                "steps": meta.get("steps"),
                "oracle_status": meta.get("oracle_status"),
                "top1_score": meta.get("top1_score"),
                "optimality_ratio": meta.get("optimality_ratio"),
                "native_js_verified": meta.get("native_js_verified"),
                "has_native_sprites": meta.get("has_native_sprites"),
                "archive_bucket": meta.get("archive_bucket", "hall_of_fame"),
                "html_file": meta.get("html_file"),
                "archived_at": meta.get("archived_at"),
            }
        )
    idx_payload = {
        "schema_version": 1,
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "count": len(entries),
        "entries": entries,
    }
    _write_atomic_bytes(
        out_path / "INDEX.json",
        (json.dumps(idx_payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
    )
    return entries


def archive_hall_of_fame_html(
    tower,
    records,
    *,
    corpus_key,
    project_dir=None,
    difficulty="default",
    ending="default",
    milestone=None,
    oracle_info=None,
    oracle_data=None,
    native_js_result=None,
    verify_native_js=True,
    out_dir=DEFAULT_HALL_OF_FAME_DIR,
    milestone_out_dir=None,
    allow_milestone=False,
    asset_dir="auto",
    min_ratio=1.0,
    force=False,
):
    """Archive a strict 100% MAX Hall-of-Fame route (or divert explicit milestones).

    ``hall_of_fame_routes/`` strictly admits ONLY non-sliced full-tower completions with
    ``oracle_status == "OPTIMAL_MATCH"`` (100% human Top-1 MAX) dual-verified by
    ``verify_records(require_economy=True)`` and ``verify_route_with_native_js``
    (``ok=True`` and ``winTriggered=True``).

    When ``milestone`` (or ``tower.metadata["max_floor_id"]``) or ``allow_milestone=True``
    is explicitly passed for a partial slice or non-MAX first-clear route, the archive is
    diverted to ``milestone_routes/`` so ``hall_of_fame_routes/`` stays 100% pure MAX.
    """
    from .staged_relay import _verify_records_with_deferred_spawns
    from .visualizer import build_route_payload, render_route_html

    rec_list = list(records or ())
    if not rec_list:
        return {"archived": False, "status": "empty_records", "corpus_key": corpus_key}

    diff_norm = str(difficulty or "default")
    end_norm = str(ending or "default")
    meta_slice = (
        tower.metadata.get("max_floor_id")
        if isinstance(getattr(tower, "metadata", None), dict)
        else None
    )
    mile_norm = str(milestone or meta_slice).strip() if (milestone or meta_slice) else None

    # 1. Strict IR economy verification (full-tower strict for HOF; partial exit only on explicit milestone)
    if not mile_norm:
        final_state, _, lowest_hp = _verify_records_with_deferred_spawns(tower, rec_list)
        if tuple(final_state.at) != tuple(tower.exit_at):
            return {
                "archived": False,
                "status": "not_full_tower_completion",
                "corpus_key": corpus_key,
            }
    else:
        try:
            final_state, _, lowest_hp = _verify_records_with_deferred_spawns(tower, rec_list)
        except ValueError:
            last_rec = rec_list[-1]
            last_pos = (
                last_rec.get("结算落点")
                or last_rec.get("终点")
                or last_rec.get("事件格")
                or last_rec.get("位置")
            )
            if last_pos is None and last_rec.get("步行"):
                last_pos = last_rec["步行"][-1].get("踏入")
            verify_view = tower
            if last_pos is not None and tuple(last_pos) != tuple(tower.exit_at):
                import copy as _copy

                verify_view = _copy.copy(tower)
                verify_view.exit_at = tuple(last_pos)
                verify_view.required = 0
            final_state, _, lowest_hp = _verify_records_with_deferred_spawns(verify_view, rec_list)
    exit_hp = int(final_state.hp)
    steps_count = len(rec_list)

    # 2. Evaluate against leaderboard oracle if not supplied
    if oracle_info is None and oracle_data is not None and not mile_norm:
        trial_stub = {
            "status": "verified",
            "exit_hp": exit_hp,
            "lowest_hp": int(lowest_hp),
            "steps": steps_count,
            "difficulty": diff_norm,
            "ending": end_norm,
        }
        ev_rows = evaluate_against_oracle(
            [{"rel_path": corpus_key, "name": corpus_key, "tier": "S2_spatial_or_tool_static", "trial": trial_stub}],
            oracle_data,
            corpus_root=None,
            fallback_roots=(),
        )
        oracle_info = ev_rows[0] if ev_rows else {}
    oracle_info = dict(oracle_info or {})
    if mile_norm:
        oracle_status = "MILESTONE"
    else:
        oracle_status = oracle_info.get("oracle_status") or "NO_ORACLE_SCORE"
    top1_score = oracle_info.get("top1_score")
    opt_ratio = oracle_info.get("optimality_ratio")

    # 3. Native Node.js mota-js verification gate
    js_res = dict(native_js_result) if isinstance(native_js_result, dict) else None
    if js_res is None and verify_native_js:
        if project_dir is None:
            src_meta = tower.metadata.get("source") if isinstance(getattr(tower, "metadata", None), dict) else None
            project_dir = Path(src_meta) if src_meta else None
        if project_dir is None or not Path(project_dir).exists():
            return {
                "archived": False,
                "status": "missing_project_dir_for_native_js",
                "corpus_key": corpus_key,
            }
        from .h5_native_oracle import verify_route_with_native_js

        js_diff = None if diff_norm.lower() == "default" else diff_norm
        js_pdir = Path(project_dir)
        if (js_pdir / "project" / "data.js").exists():
            js_pdir = js_pdir / "project"
        js_res = verify_route_with_native_js(
            tower,
            rec_list,
            js_pdir,
            difficulty=js_diff,
        )

    js_ok = bool(js_res and js_res.get("ok"))
    js_win = bool(js_res and js_res.get("winTriggered"))
    if verify_native_js:
        if not js_ok:
            return {
                "archived": False,
                "status": "native_js_failed",
                "corpus_key": corpus_key,
                "native_js": js_res,
            }
        if not mile_norm and not js_win:
            return {
                "archived": False,
                "status": "native_js_no_win_trigger",
                "corpus_key": corpus_key,
                "native_js": js_res,
            }

    # 4. Strict 100% MAX Hall-of-Fame admission vs. explicit milestone diversion
    out_path_raw = Path(out_dir)
    direct_milestone_target = out_path_raw.name == "milestone_routes"
    eff_min_ratio = max(1.0, float(min_ratio))
    is_strict_max_hof = (
        mile_norm is None
        and oracle_status == "OPTIMAL_MATCH"
        and (top1_score is None or int(exit_hp) == int(top1_score))
        and (opt_ratio is None or float(opt_ratio) >= eff_min_ratio)
        and js_ok
        and js_win
    )
    explicit_milestone_archive = bool(
        mile_norm is not None
        or allow_milestone
        or milestone_out_dir is not None
        or direct_milestone_target
    )
    if is_strict_max_hof and not direct_milestone_target:
        archive_bucket = "hall_of_fame"
        out_path = out_path_raw
    elif explicit_milestone_archive:
        archive_bucket = "milestone"
        if milestone_out_dir is not None:
            out_path = Path(milestone_out_dir)
        elif direct_milestone_target:
            out_path = out_path_raw
        elif out_path_raw == DEFAULT_HALL_OF_FAME_DIR:
            out_path = DEFAULT_MILESTONE_DIR
        else:
            out_path = out_path_raw.parent / "milestone_routes"
    else:
        return {
            "archived": False,
            "status": "below_hof_threshold",
            "corpus_key": corpus_key,
            "oracle_status": oracle_status,
            "optimality_ratio": opt_ratio,
            "exit_hp": exit_hp,
        }

    # 5. Monotonic record-improvement gate
    out_path.mkdir(parents=True, exist_ok=True)
    stem_parts = [_sanitize_hof_token(corpus_key, "tower"), _sanitize_hof_token(diff_norm, "default")]
    if mile_norm:
        stem_parts.append(_sanitize_hof_token(mile_norm, "stage"))
    stem = "__".join(stem_parts)
    html_path = out_path / f"{stem}.html"
    meta_path = out_path / f"{stem}.json"

    new_key = (_milestone_stage_rank(mile_norm), exit_hp, -steps_count)
    if meta_path.is_file() and html_path.is_file() and not force:
        try:
            old_meta = json.loads(meta_path.read_text(encoding="utf-8"))
            old_key = (
                _milestone_stage_rank(old_meta.get("milestone")),
                int(old_meta.get("exit_hp", -1)),
                -int(old_meta.get("steps", 10**9)),
            )
            if new_key <= old_key:
                return {
                    "archived": False,
                    "status": "kept_existing",
                    "corpus_key": corpus_key,
                    "difficulty": diff_norm,
                    "milestone": mile_norm,
                    "exit_hp": exit_hp,
                    "existing_hp": int(old_meta.get("exit_hp", -1)),
                    "html_path": str(html_path),
                    "meta_path": str(meta_path),
                }
        except Exception:
            pass

    # 6. Render offline interactive HTML & write metadata JSON atomically
    ratio_tag = f" · {opt_ratio * 100:.1f}% 榜首" if opt_ratio is not None else ""
    mile_tag = f" [{mile_norm}]" if mile_norm else ""
    diff_tag = f" ({diff_norm})" if diff_norm.lower() != "default" else ""
    display_title = f"{tower.name}{diff_tag}{mile_tag} · HP {exit_hp}{ratio_tag}"

    eff_asset_dir = asset_dir
    if str(eff_asset_dir).lower() == "auto" and project_dir is not None:
        eff_asset_dir = Path(project_dir)
    payload = build_route_payload(tower, rec_list, title=display_title, asset_dir=eff_asset_dir)
    html_text = render_route_html(tower, rec_list, title=display_title, asset_dir=eff_asset_dir)
    _write_atomic_bytes(html_path, html_text.encode("utf-8"))

    meta_obj = {
        "schema_version": 1,
        "corpus_key": corpus_key,
        "title": tower.name,
        "display_title": display_title,
        "difficulty": diff_norm,
        "ending": end_norm,
        "milestone": mile_norm,
        "exit_hp": exit_hp,
        "lowest_hp": int(lowest_hp),
        "steps": steps_count,
        "oracle_status": oracle_status,
        "top1_score": top1_score,
        "optimality_ratio": round(float(opt_ratio), 6) if opt_ratio is not None else None,
        "native_js_verified": js_ok,
        "native_js_win_triggered": js_win,
        "native_js_steps": int(js_res.get("stepsExecuted", steps_count)) if js_res else None,
        "has_native_sprites": bool(payload["summary"].get("has_native_sprites")),
        "archive_bucket": archive_bucket,
        "html_file": html_path.name,
        "html_bytes": len(html_text.encode("utf-8")),
        "archived_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    _write_atomic_bytes(
        meta_path,
        (json.dumps(meta_obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
    )
    _refresh_hof_index(out_path)
    return {
        "archived": True,
        "status": "archived",
        "corpus_key": corpus_key,
        "difficulty": diff_norm,
        "milestone": mile_norm,
        "exit_hp": exit_hp,
        "lowest_hp": int(lowest_hp),
        "steps": steps_count,
        "oracle_status": oracle_status,
        "optimality_ratio": meta_obj["optimality_ratio"],
        "has_native_sprites": meta_obj["has_native_sprites"],
        "archive_bucket": archive_bucket,
        "html_path": str(html_path),
        "meta_path": str(meta_path),
    }


def archive_hall_of_fame_from_project(
    corpus_key,
    *,
    project_dir=None,
    difficulty="default",
    max_floor_id=None,
    seconds=15.0,
    width=None,
    oracle_path=DEFAULT_H5_ORACLE,
    corpus_root=DEFAULT_H5_CORPUS,
    fallback_roots=(DEFAULT_LOCAL_H5_ROOT,),
    out_dir=DEFAULT_HALL_OF_FAME_DIR,
    milestone_out_dir=None,
    allow_milestone=False,
    asset_dir="auto",
    min_ratio=1.0,
    force=False,
):
    """Solve a single H5 project, verify with native Node.js, and archive to Hall of Fame HTML."""
    pdir = (
        Path(project_dir)
        if project_dir is not None
        else resolve_h5_project_dir(corpus_key, corpus_root=corpus_root, fallback_roots=fallback_roots)
    )
    if pdir is None or not pdir.exists():
        return {"archived": False, "status": "project_not_found", "corpus_key": corpus_key}

    load_diff = None if str(difficulty or "default").lower() == "default" else str(difficulty)
    tower = load_h5mota(pdir, difficulty=load_diff, max_floor_id=max_floor_id)
    solve_kwargs = {"seconds": float(seconds)}
    if width is not None:
        solve_kwargs["width"] = int(width)
    sol, _ = solve_tower(tower, **solve_kwargs)
    if sol is None:
        return {
            "archived": False,
            "status": "unsolved",
            "corpus_key": corpus_key,
            "difficulty": difficulty,
            "milestone": max_floor_id,
        }
    records = tower.unpack_route(sol)
    oracle_data = load_oracle_file(oracle_path) if oracle_path and Path(oracle_path).is_file() else None
    return archive_hall_of_fame_html(
        tower,
        records,
        corpus_key=corpus_key,
        project_dir=pdir,
        difficulty=difficulty or "default",
        milestone=max_floor_id,
        oracle_data=oracle_data,
        verify_native_js=True,
        out_dir=out_dir,
        milestone_out_dir=milestone_out_dir,
        allow_milestone=allow_milestone,
        asset_dir=asset_dir,
        min_ratio=min_ratio,
        force=force,
    )


def generate_oracle_gap_report(
    *,
    catalog_path=DEFAULT_H5_CATALOG,
    oracle_path=DEFAULT_H5_ORACLE,
    report_path=DEFAULT_H5_ORACLE_REPORT,
    corpus_root=DEFAULT_H5_CORPUS,
    fallback_roots=(DEFAULT_LOCAL_H5_ROOT,),
    probe_seconds=15.0,
    archive_html=False,
    hof_dir=DEFAULT_HALL_OF_FAME_DIR,
    archive_seconds=15.0,
):
    """Load screening catalog + oracle JSON, probe unsolved frontiers if needed, and write gap report."""
    oracle_data = load_oracle_file(oracle_path)
    cat_file = Path(catalog_path)
    if not cat_file.is_file():
        from .h5_screen import screen_h5_corpus
        _, screen_records = screen_h5_corpus(
            corpus_root,
            json_out=cat_file,
            solve_seconds=probe_seconds if probe_seconds and probe_seconds > 0 else None,
        )
    else:
        raw_cat = json.loads(cat_file.read_text(encoding="utf-8"))
        screen_records = [dict(r) for r in raw_cat.get("towers", ())]

    if probe_seconds is not None and probe_seconds > 0:
        for rec in screen_records:
            trial = dict(rec.get("trial") or {})
            if (
                rec.get("tier") in ("S0_pure_static", "S1_classic_static", "S2_spatial_or_tool_static")
                and trial.get("status") == "no_solution_within_budget"
                and "best_near_req" not in trial
            ):
                ckey = rec.get("rel_path") or rec.get("name")
                pdir = resolve_h5_project_dir(ckey, corpus_root=corpus_root, fallback_roots=fallback_roots)
                if pdir is not None:
                    frontier = probe_unsolved_frontier(pdir, seconds=probe_seconds)
                    trial.update(
                        best_near_req=frontier["best_near_req"],
                        best_near_hp=frontier["best_near_hp"],
                        total_events=frontier["total_events"],
                        expanded=frontier["expanded"],
                        near_summary=frontier["near_summary"],
                    )
                    rec["trial"] = trial

    evaluations = evaluate_against_oracle(
        screen_records,
        oracle_data,
        corpus_root=corpus_root,
        fallback_roots=fallback_roots,
    )
    md = render_oracle_gap_report(screen_records, evaluations, oracle_data)
    if report_path is not None:
        out_path = Path(report_path)
        _write_atomic_bytes(out_path, md.encode("utf-8"))
    if archive_html:
        for rec, ev in zip(screen_records, evaluations):
            trial = rec.get("trial") or {}
            if trial.get("status") != "verified":
                continue
            ckey = rec.get("rel_path") or rec.get("name")
            if not ckey:
                continue
            status_e = ev.get("oracle_status")
            if status_e == "OPTIMAL_MATCH":
                archive_hall_of_fame_from_project(
                    ckey,
                    difficulty=str(trial.get("difficulty") or ev.get("aligned_difficulty") or "default"),
                    seconds=archive_seconds,
                    oracle_path=oracle_path,
                    corpus_root=corpus_root,
                    fallback_roots=fallback_roots,
                    out_dir=hof_dir,
                )
    return evaluations, md


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_ing = sub.add_parser("ingest-local", help="Extract pure-text .js scripts from a local .zip or folder")
    p_ing.add_argument("source", type=Path, help="Local .zip archive or game folder")
    p_ing.add_argument("--id", dest="tower_id", help="Tower ID (writes to h5mota_<id>)")
    p_ing.add_argument("--corpus-key", help="Explicit corpus directory key")
    p_ing.add_argument("--dest", type=Path, default=DEFAULT_H5_CORPUS, help="Destination H5 corpus root")

    p_fet = sub.add_parser("fetch", help="Fetch text-only H5 project scripts and write local manifest.json")
    p_fet.add_argument("--id", dest="tower_id", required=True, help="H5mota tower identifier")
    p_fet.add_argument("--dest", type=Path, default=DEFAULT_H5_CORPUS, help="Destination H5 corpus root")
    p_fet.add_argument("--delay", type=float, default=0.8, help="Polite delay between requests in seconds")
    p_fet.add_argument("--max-floors", type=int, default=40, help="Pre-screen floor count cap")
    p_fet.add_argument("--offline", action="store_true", help="Inspect cached local files only")
    p_fet.add_argument("--refresh", action="store_true", help="Re-fetch files even when cached")
    p_fet.add_argument("--with-scores", action="store_true", help="Also sync online H5 leaderboard top-1 scores")
    p_fet.add_argument("--oracle", type=Path, default=DEFAULT_H5_ORACLE, help="Oracle JSON path when --with-scores is used")

    p_syn = sub.add_parser("sync-scores", help="Automatically sync official H5mota leaderboard Top-1 scores")
    p_syn_grp = p_syn.add_mutually_exclusive_group(required=True)
    p_syn_grp.add_argument("--id", dest="tower_id", help="Single H5mota tower ID to sync")
    p_syn_grp.add_argument("--corpus-key", help="Single corpus key to sync")
    p_syn_grp.add_argument("--all", dest="sync_all", action="store_true", help="Sync all cataloged local H5 towers")
    p_syn.add_argument("--delay", type=float, default=0.6, help="Polite delay in seconds between tower requests")
    p_syn.add_argument("--timeout", type=float, default=15.0, help="HTTP timeout per request in seconds")
    p_syn.add_argument("--oracle", type=Path, default=DEFAULT_H5_ORACLE, help="Target oracle JSON path")
    p_syn.add_argument("--corpus", type=Path, default=DEFAULT_H5_CORPUS, help="Local H5 corpus root")

    p_init = sub.add_parser("init-skeleton", help="Initialize or refresh datasets/h5_leaderboard_oracle.json")
    p_init.add_argument("--corpus", type=Path, default=DEFAULT_H5_CORPUS, help="Local H5 corpus root")
    p_init.add_argument("--oracle", type=Path, default=DEFAULT_H5_ORACLE, help="Target oracle JSON path")
    p_init.add_argument("--split", choices=VALID_SPLITS, default="calibration")

    p_rec = sub.add_parser("record-score", help="Record or update a verified leaderboard top1_score")
    p_rec.add_argument("--id", dest="tower_id", help="Tower ID (e.g. 24)")
    p_rec.add_argument("--corpus-key", help="Explicit corpus key (e.g. h5mota_24)")
    p_rec.add_argument("--score", type=int, required=True, help="Top-1 integer score on official leaderboard")
    p_rec.add_argument("--difficulty", default="default", help="Difficulty name or Chinese label")
    p_rec.add_argument("--ending", default="default", help="Ending label (default: default)")
    p_rec.add_argument("--metric", choices=VALID_METRICS, default="exit_hp")
    p_rec.add_argument("--split", choices=VALID_SPLITS, help="Optional calibration/holdout split override")
    p_rec.add_argument("--note", default="", help="Optional provenance note")
    p_rec.add_argument("--oracle", type=Path, default=DEFAULT_H5_ORACLE)
    p_rec.add_argument("--corpus", type=Path, default=DEFAULT_H5_CORPUS)

    p_brd = sub.add_parser("parse-board", help="Batch-parse copied leaderboard text rows for a tower")
    p_brd.add_argument("board_file", type=Path, help="Local text file containing copied leaderboard rows")
    p_brd.add_argument("--id", dest="tower_id", help="Tower ID")
    p_brd.add_argument("--corpus-key", help="Explicit corpus key")
    p_brd.add_argument("--metric", choices=VALID_METRICS, default="exit_hp")
    p_brd.add_argument("--note", default="", help="Optional provenance note")
    p_brd.add_argument("--oracle", type=Path, default=DEFAULT_H5_ORACLE)
    p_brd.add_argument("--corpus", type=Path, default=DEFAULT_H5_CORPUS)

    p_dis = sub.add_parser("discover", help="Politely discover, sandbox-screen, ingest static H5 towers, and sync SSR scores")
    p_dis.add_argument("--target-new", type=int, default=24, help="Target count of newly ingested static towers with exit_hp scores")
    p_dis.add_argument("--max-candidates", type=int, default=150, help="Upper bound on candidate IDs probed (<=150)")
    p_dis.add_argument("--max-list-floors", type=int, default=45, help="Max floors in list enumeration filter")
    p_dis.add_argument("--max-floors", type=int, default=55, help="Phase A floor cap during sandbox prescreen")
    p_dis.add_argument("--delay", type=float, default=0.65, help="Polite delay between requests in seconds (>=0.6)")
    p_dis.add_argument("--staging", type=Path, default=DEFAULT_H5_STAGING, help="Temporary sandbox directory")
    p_dis.add_argument("--corpus", type=Path, default=DEFAULT_H5_CORPUS, help="Destination clean H5 corpus directory")
    p_dis.add_argument("--oracle", type=Path, default=DEFAULT_H5_ORACLE, help="Target oracle JSON path")
    p_dis.add_argument("--log-out", type=Path, default=DEFAULT_H5_DISCOVERY_LOG, help="Discovery audit JSON output path")
    p_dis.add_argument("--keep-staging", action="store_true", help="Do not delete temporary staging directory at exit")

    p_spl = sub.add_parser("assign-splits", help="Stratify newly added static towers 1:1 into calibration and holdout")
    p_spl.add_argument("--catalog", type=Path, default=DEFAULT_H5_CATALOG, help="H5 screening catalog JSON")
    p_spl.add_argument("--oracle", type=Path, default=DEFAULT_H5_ORACLE, help="Leaderboard oracle JSON")

    p_rep = sub.add_parser("report", help="Generate offline zero-leakage H5 oracle gap report")
    p_rep.add_argument("--catalog", type=Path, default=DEFAULT_H5_CATALOG, help="H5 screening catalog JSON")
    p_rep.add_argument("--oracle", type=Path, default=DEFAULT_H5_ORACLE, help="Leaderboard oracle JSON")
    p_rep.add_argument("--report", type=Path, default=DEFAULT_H5_ORACLE_REPORT, help="Output Markdown path")
    p_rep.add_argument("--corpus", type=Path, default=DEFAULT_H5_CORPUS, help="Local H5 corpus root")
    p_rep.add_argument("--probe-seconds", type=float, default=15.0, help="Frontier probe budget for unsolved towers")
    p_rep.add_argument("--archive-html", action="store_true", help="Also archive qualifying routes as offline HTML")
    p_rep.add_argument("--hof-dir", type=Path, default=DEFAULT_HALL_OF_FAME_DIR, help="Hall of Fame HTML output directory")

    p_arc = sub.add_parser("archive-html", help="Solve, native-JS verify, and archive Hall-of-Fame route HTML")
    p_arc.add_argument("--corpus-key", help="Explicit corpus key (e.g. h5mota_24, h5mota_51)")
    p_arc.add_argument("--id", dest="tower_id", help="Tower ID shorthand (maps to h5mota_<id>)")
    p_arc.add_argument("--project-dir", type=Path, help="Optional direct path to H5 project directory")
    p_arc.add_argument("--difficulty", default="default", help="Difficulty name (default: default)")
    p_arc.add_argument("--max-floor-id", default=None, help="Optional milestone floor slice (e.g. MT10)")
    p_arc.add_argument("--seconds", type=float, default=15.0, help="Solver time budget in seconds")
    p_arc.add_argument("--width", type=int, default=None, help="Optional solver beam width override")
    p_arc.add_argument("--out-dir", type=Path, default=DEFAULT_HALL_OF_FAME_DIR, help="Output directory for 100%% MAX Hall-of-Fame HTML + JSON")
    p_arc.add_argument("--milestone-out-dir", type=Path, default=None, help="Output directory for milestone or first-clear non-MAX routes (default: outputs/milestone_routes)")
    p_arc.add_argument("--allow-milestone", action="store_true", help="Divert verified non-MAX first-clear routes to milestone_routes instead of rejecting")
    p_arc.add_argument("--oracle", type=Path, default=DEFAULT_H5_ORACLE, help="Leaderboard oracle JSON")
    p_arc.add_argument("--corpus", type=Path, default=DEFAULT_H5_CORPUS, help="Local H5 corpus root")
    p_arc.add_argument("--min-ratio", type=float, default=1.0, help="Minimum optimality ratio (strict 1.0 OPTIMAL_MATCH enforced for Hall of Fame)")
    p_arc.add_argument("--force", action="store_true", help="Force overwrite existing archive even when score/steps did not improve")

    args = parser.parse_args(argv)

    if args.cmd == "ingest-local":
        res = ingest_local_h5(
            args.source,
            tower_id=args.tower_id,
            corpus_key=args.corpus_key,
            dest_root=args.dest,
        )
        print(
            f"{res['corpus_key']}: tier={res['tier']} files={len(res['files'])} "
            f"sha256={res['project_sha256'][:12]} blocker={res['blocker'] or '-'}"
        )
    elif args.cmd == "fetch":
        res = fetch_h5_for_oracle(
            args.tower_id,
            dest_root=args.dest,
            delay=args.delay,
            max_floors=args.max_floors,
            offline=args.offline,
            refresh=args.refresh,
            with_scores=args.with_scores,
            oracle_path=args.oracle,
        )
        sha_short = (res.get("project_sha256") or "-")[:12]
        sync_info = res.get("score_sync")
        extra = f" scores_updated={sync_info['total_records_updated']}" if sync_info else ""
        print(f"{res['name']}: stage={res['stage']} fetched={len(res['fetched_files'])} sha256={sha_short}{extra}")
    elif args.cmd == "sync-scores":
        res = sync_oracle_scores(
            args.oracle,
            tower_id=args.tower_id,
            corpus_key=args.corpus_key,
            sync_all=args.sync_all,
            delay=args.delay,
            timeout=args.timeout,
            corpus_root=args.corpus,
        )
        print(
            f"Synced {len(res['synced'])} tower(s) ({res['total_records_updated']} records), "
            f"unlisted={res['unlisted']}, empty={res['empty']} -> {res['oracle_path']}"
        )
    elif args.cmd == "init-skeleton":
        existing = load_oracle_file(args.oracle) if args.oracle.is_file() else None
        data = build_oracle_skeleton(args.corpus, existing_oracle=existing, default_split=args.split)
        save_oracle_file(data, args.oracle)
        print(f"Initialized {len(data['towers'])} H5 oracle entries in {args.oracle}")
    elif args.cmd == "record-score":
        entry = record_oracle_score(
            args.oracle,
            tower_id=args.tower_id,
            corpus_key=args.corpus_key,
            top1_score=args.score,
            difficulty=args.difficulty,
            ending=args.ending,
            metric=args.metric,
            split=args.split,
            note=args.note,
            corpus_root=args.corpus,
        )
        print(f"Updated {entry['corpus_key']} ({entry['title']}) in {args.oracle}")
    elif args.cmd == "parse-board":
        parsed, entry = parse_board_file_into_oracle(
            args.oracle,
            args.board_file,
            tower_id=args.tower_id,
            corpus_key=args.corpus_key,
            metric=args.metric,
            note=args.note,
            corpus_root=args.corpus,
        )
        print(f"Parsed {len(parsed)} leaderboard record(s) for {entry['corpus_key']} -> {args.oracle}")
    elif args.cmd == "discover":
        def _print_prog(item, acc_cnt, tgt_cnt):
            print(
                f"[{item['index']:03d}] {item['corpus_key']} ({item.get('list_floors')}F): "
                f"decision={item['decision']} tier={item.get('tier')} "
                f"accepted={acc_cnt}/{tgt_cnt} blocker={item.get('blocker') or '-'}",
                flush=True,
            )

        res = discover_and_ingest_h5_corpus(
            target_new=args.target_new,
            max_candidates=args.max_candidates,
            max_list_floors=args.max_list_floors,
            max_floors=args.max_floors,
            delay=args.delay,
            staging_root=args.staging,
            corpus_root=args.corpus,
            oracle_path=args.oracle,
            log_out=args.log_out,
            cleanup_staging=not args.keep_staging,
            progress_cb=_print_prog,
        )
        s = res["summary"]
        print(
            f"Discovery done: accepted={s['accepted_count']} ({s['accepted_tier_counts']}), "
            f"probed={s['candidates_probed']}/{s['candidates_enumerated']} -> {args.log_out}"
        )
    elif args.cmd == "assign-splits":
        oracle_data = load_oracle_file(args.oracle)
        raw_cat = json.loads(Path(args.catalog).read_text(encoding="utf-8"))
        assigns = assign_stratified_splits(oracle_data, raw_cat.get("towers") or ())
        save_oracle_file(oracle_data, args.oracle)
        counts = Counter(assigns.values())
        print(f"Assigned stratified splits for {len(assigns)} new static tower(s): {dict(counts)} -> {args.oracle}")
    elif args.cmd == "report":
        evals, _ = generate_oracle_gap_report(
            catalog_path=args.catalog,
            oracle_path=args.oracle,
            report_path=args.report,
            corpus_root=args.corpus,
            probe_seconds=args.probe_seconds,
            archive_html=args.archive_html,
            hof_dir=args.hof_dir,
        )
        counts = Counter(e["oracle_status"] for e in evals)
        print(f"Wrote H5 oracle gap report ({len(evals)} towers): {dict(counts)} -> {args.report}")
    elif args.cmd == "archive-html":
        ckey, _ = _normalize_corpus_and_tower_id(
            tower_id=args.tower_id,
            corpus_key=args.corpus_key,
            source_path=args.project_dir,
        )
        res = archive_hall_of_fame_from_project(
            ckey,
            project_dir=args.project_dir,
            difficulty=args.difficulty,
            max_floor_id=args.max_floor_id,
            seconds=args.seconds,
            width=args.width,
            oracle_path=args.oracle,
            corpus_root=args.corpus,
            out_dir=args.out_dir,
            milestone_out_dir=args.milestone_out_dir,
            allow_milestone=args.allow_milestone,
            min_ratio=args.min_ratio,
            force=args.force,
        )
        print(
            f"{ckey} ({args.difficulty}{f'/{args.max_floor_id}' if args.max_floor_id else ''}): "
            f"status={res.get('status')} hp={res.get('exit_hp')} steps={res.get('steps')} "
            f"out={res.get('html_path') or '-'}"
        )


if __name__ == "__main__":
    main()

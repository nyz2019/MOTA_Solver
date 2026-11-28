"""Local-first ingestion and SHA-256 pinning for H5mota, Tieba, and custom towers."""
import hashlib
import json
from pathlib import Path, PurePosixPath
from tempfile import NamedTemporaryFile


MAX_INGEST_BYTES = 8 * 1024 * 1024
DEFAULT_SKIP_DIRS = frozenset({".git", "__pycache__", "node_modules", ".venv", "venv"})


def _write_atomic(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        pending = Path(handle.name)
        try:
            handle.write(content)
            handle.close()
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)


def _normalize_exts(include_exts):
    if not include_exts:
        return None
    normalized = set()
    for ext in include_exts:
        item = ext.strip().lower()
        if not item:
            continue
        if not item.startswith("."):
            item = "." + item
        normalized.add(item)
    return normalized or None


def collect_local_files(source_path, *, include_exts=None, exclude_dirs=(), max_bytes=MAX_INGEST_BYTES):
    """Collect (posix_rel_path, raw_bytes) pairs from a local file or directory."""
    src = Path(source_path).resolve()
    if not src.exists():
        raise FileNotFoundError(f"Source path does not exist: {source_path}")

    exts = _normalize_exts(include_exts)
    skip_dirs = DEFAULT_SKIP_DIRS | {Path(d).as_posix().strip("/") for d in exclude_dirs if d}
    collected = []

    if src.is_file():
        data = src.read_bytes()
        if len(data) > max_bytes:
            raise ValueError(f"File exceeds {max_bytes} bytes: {src}")
        collected.append((src.name, data))
        return collected

    for file_path in sorted(src.rglob("*")):
        if not file_path.is_file():
            continue
        rel = file_path.relative_to(src)
        rel_parts = rel.parts
        if any(part in DEFAULT_SKIP_DIRS for part in rel_parts[:-1]):
            continue
        rel_posix = PurePosixPath(*rel_parts).as_posix()
        if any(rel_posix == skipped or rel_posix.startswith(skipped + "/") for skipped in skip_dirs):
            continue
        if exts is not None and file_path.suffix.lower() not in exts:
            continue
        size = file_path.stat().st_size
        if size > max_bytes:
            continue
        collected.append((rel_posix, file_path.read_bytes()))

    if not collected:
        raise ValueError(f"No eligible files found under {source_path}")
    return collected


def ingest_local_work(
    source_path,
    work_id,
    *,
    cache_root,
    title=None,
    source_url=None,
    license_name="unknown",
    revision=None,
    include_exts=None,
    exclude_dirs=(),
    manifest_path=None,
    write_manifest=False,
):
    """Copy local files into cache_root/<work_id>, pin SHA-256, and optionally update manifest."""
    if not work_id or "/" in work_id or "\\" in work_id or ".." in work_id:
        raise ValueError(f"Invalid work_id {work_id!r}")

    files = collect_local_files(
        source_path,
        include_exts=include_exts,
        exclude_dirs=exclude_dirs,
    )
    dest_root = Path(cache_root) / work_id
    entries = []
    tree_hasher = hashlib.sha256()

    for rel_posix, data in files:
        digest = hashlib.sha256(data).hexdigest()
        dest_file = dest_root.joinpath(*PurePosixPath(rel_posix).parts)
        _write_atomic(dest_file, data)
        entries.append({"path": rel_posix, "sha256": digest})
        tree_hasher.update(f"{rel_posix}:{digest}\n".encode("utf-8"))

    resolved_revision = revision or f"local-{tree_hasher.hexdigest()[:12]}"
    work = {
        "id": work_id,
        "title": title or work_id,
        "revision": resolved_revision,
        "license": license_name,
        "files": entries,
    }
    if source_url:
        work["source_url"] = source_url

    if write_manifest and manifest_path is not None:
        mpath = Path(manifest_path)
        if mpath.is_file():
            manifest = json.loads(mpath.read_text(encoding="utf-8"))
        else:
            manifest = {"schema_version": 1, "works": []}
        existing = [w for w in manifest.get("works", []) if w.get("id") != work_id]
        existing.append(work)
        manifest["works"] = existing
        _write_atomic(
            mpath,
            (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        )

    return work

"""Paths shared by the source checkout's tools and regression tests."""
import os
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
REPORTS_DIR = PROJECT_ROOT / "docs" / "reports"
REPLAY_DIR = PROJECT_ROOT / "benchmarks" / "replays"
OUTPUT_DIR = PROJECT_ROOT / "outputs"
DEFAULT_LOCAL_CORPUS = PROJECT_ROOT / "魔塔大集合" / "魔塔大集合2019"


def resolve_corpus_root(root=None):
    """Choose a supplied corpus path, MOTA_LEGACY_CORPUS, or local checkout fallback."""
    if root is not None:
        return Path(root)
    configured = os.environ.get("MOTA_LEGACY_CORPUS")
    if configured is not None:
        return Path(configured) if configured else None
    return DEFAULT_LOCAL_CORPUS if DEFAULT_LOCAL_CORPUS.is_dir() else None


def legacy_corpus_root():
    """Return the configured directory for optional RMXP tests."""
    return resolve_corpus_root()

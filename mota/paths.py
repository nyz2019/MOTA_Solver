"""Paths shared by the source checkout's tools and regression tests."""
import os
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
REPORTS_DIR = PROJECT_ROOT / "docs" / "reports"
REPLAY_DIR = PROJECT_ROOT / "benchmarks" / "replays"
OUTPUT_DIR = PROJECT_ROOT / "outputs"


def resolve_corpus_root(root=None):
    """Choose a supplied corpus path or the explicitly configured legacy corpus."""
    if root is not None:
        return Path(root)
    configured = os.environ.get("MOTA_LEGACY_CORPUS")
    return Path(configured) if configured else None


def legacy_corpus_root():
    """Return the explicitly configured directory for optional RMXP tests."""
    return resolve_corpus_root()

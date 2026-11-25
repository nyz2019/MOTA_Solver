"""Paths shared by the source checkout's tools and regression tests."""
import os
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
REPLAY_DIR = PROJECT_ROOT / "benchmarks" / "replays"
OUTPUT_DIR = PROJECT_ROOT / "outputs"


def legacy_corpus_root():
    """Return the explicitly configured directory for optional RMXP tests."""
    value = os.environ.get("MOTA_LEGACY_CORPUS")
    return Path(value) if value else None

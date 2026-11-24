"""Paths shared by the source checkout's tools and regression tests."""
import os
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
REPLAY_DIR = PROJECT_ROOT / "benchmarks" / "replays"
REPORTS_DIR = PROJECT_ROOT / "docs" / "reports"
OUTPUT_DIR = PROJECT_ROOT / "outputs"
DEFAULT_LOCAL_CORPUS = PROJECT_ROOT / "魔塔大集合" / "魔塔大集合2019"


def resolve_corpus_root():
    """Resolve RMXP corpus root from MOTA_LEGACY_CORPUS or local checkout fallback."""
    env_path = os.environ.get("MOTA_LEGACY_CORPUS")
    if env_path:
        return Path(env_path)
    return DEFAULT_LOCAL_CORPUS if DEFAULT_LOCAL_CORPUS.is_dir() else None

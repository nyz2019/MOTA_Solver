"""Paths shared by the source checkout's tools and regression tests."""
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
REPLAY_DIR = PROJECT_ROOT / "benchmarks" / "replays"
OUTPUT_DIR = PROJECT_ROOT / "outputs"

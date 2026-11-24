import hashlib
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from mota.datasets.build import build_record, cached_file
from mota.ir import EventIR, IRState, StaticTowerIR


WORK = {
    "id": "fixture",
    "title": "Fixture",
    "repository": "fixture/fixture",
    "revision": "0" * 40,
    "license": "MIT",
    "split": "train",
}


class DatasetBuildTests(unittest.TestCase):
    def test_offline_mode_rejects_mismatched_cached_source(self):
        original = b"pinned"
        entry = {"path": "level.dat", "sha256": hashlib.sha256(original).hexdigest()}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cached = root / "level.dat"
            cached.write_bytes(original)
            self.assertEqual(cached_file(WORK, entry, root, offline=True), cached)
            cached.write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                cached_file(WORK, entry, root, offline=True)

    def test_fetch_candidate_offline_reports_missing_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run(
                [sys.executable, "-B", "-m", "mota.datasets", "fetch-candidates",
                 "--source", "classic-24", "--cache", directory, "--offline"],
                capture_output=True, text=True, check=False,
            )
        self.assertEqual(result.returncode, 1)
        self.assertIn("Missing cached source", result.stderr)
        self.assertIn("data.js", result.stderr)

    def test_record_contains_replay_verified_route_and_input(self):
        start = (1, 0, 0)
        goal = (1, 1, 0)
        tower = StaticTowerIR(
            "one-doorway", {start, goal}, {},
            [EventIR(1, goal, "goal", None, "Exit")],
            IRState(start, 20, 5, 2, 0, 0, 0, (0, 0, 0, 0)),
            goal, goal,
        )
        record = build_record(WORK, tower, seconds=1, width=10)
        self.assertEqual(record["work"]["id"], "fixture")
        self.assertEqual(record["work"]["split"], "train")
        self.assertEqual(record["tower"]["initial"]["hp"], 20)
        self.assertEqual(record["label"]["final_hp"], 20)
        self.assertEqual(record["label"]["route"][0]["事件ID"], 1)
        tower.verify_records(record["label"]["route"])


if __name__ == "__main__":
    unittest.main()

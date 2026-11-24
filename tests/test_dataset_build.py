import hashlib
from io import BytesIO
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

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
    def test_direct_url_is_used_and_download_is_reusable_offline(self):
        url = "https://h5mota.example/games/tower/project/data.js"
        data = b"pinned H5 data"
        entry = {"path": "project/data.js", "url": url, "sha256": hashlib.sha256(data).hexdigest()}

        def download(requested_url, *, timeout):
            if requested_url != url:
                return BytesIO(b"different contents")
            return BytesIO(data)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch("mota.datasets.build.urlopen", side_effect=download):
                cached = cached_file(WORK, entry, root)
            self.assertEqual(cached.read_bytes(), data)
            self.assertEqual(cached_file(WORK, entry, root, offline=True), root / entry["path"])

    def test_direct_url_does_not_cache_mismatched_bytes(self):
        entry = {
            "path": "data.js",
            "url": "https://h5mota.example/data.js",
            "sha256": hashlib.sha256(b"pinned bytes").hexdigest(),
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch("mota.datasets.build.urlopen", return_value=BytesIO(b"changed bytes")):
                with self.assertRaisesRegex(ValueError, "SHA-256 mismatch for https://h5mota.example/data.js"):
                    cached_file(WORK, entry, root)
            self.assertFalse((root / entry["path"]).exists())

    def test_direct_url_must_name_an_https_source(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.js"
            source.write_bytes(b"pinned bytes")
            entry = {
                "path": "data.js",
                "url": source.as_uri(),
                "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            }
            with self.assertRaisesRegex(ValueError, "HTTPS"):
                cached_file(WORK, entry, root)
            self.assertFalse((root / entry["path"]).exists())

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
        self.assertEqual(record["work"]["repository"], "fixture/fixture")
        self.assertEqual(record["tower"]["initial"]["hp"], 20)
        self.assertEqual(record["label"]["final_hp"], 20)
        self.assertEqual(record["label"]["route"][0]["事件ID"], 1)
        tower.verify_records(record["label"]["route"])

        published_work = dict(WORK, source_url="https://h5mota.example/tower/?name=fixture")
        published_work.pop("repository")
        published_record = build_record(published_work, tower, seconds=1, width=10)
        self.assertEqual(published_record["work"]["source_url"], published_work["source_url"])


if __name__ == "__main__":
    unittest.main()

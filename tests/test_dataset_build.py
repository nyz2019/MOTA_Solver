import hashlib
from contextlib import redirect_stdout
from io import BytesIO, StringIO
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from mota.datasets import build
from mota.datasets.build import build_record, cached_file
from mota.ir import EventIR, IRState, ShopIR, ShopOption, StaticTowerIR


WORK = {
    "id": "fixture",
    "title": "Fixture",
    "repository": "fixture/fixture",
    "revision": "0" * 40,
    "license": "MIT",
    "split": "train",
}


class DatasetBuildTests(unittest.TestCase):
    def test_research_routes_use_an_explicit_source_and_separate_default_output(self):
        start, goal = (1, 0, 0), (1, 1, 0)
        tower = StaticTowerIR(
            "one-doorway", {start, goal}, {}, [EventIR(1, goal, "goal", None, "Exit")],
            IRState(at=start, hp=20, attack=5, defense=2, keys=(0,)), goal, goal,
        )
        research = dict(WORK, id="research-fixture", split="research")

        def load_towers(works, cache, *, offline):
            for work in works:
                yield work, tower

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            manifest = output / "sources.json"
            manifest.write_text(json.dumps({"works": [WORK, research]}), encoding="utf-8")
            with (patch.object(build, "MANIFEST", manifest), patch.object(build, "OUTPUT_DIR", output),
                  patch.object(build, "_iter_towers", load_towers), redirect_stdout(StringIO())):
                build.main(["build", "--offline"])
                build.main(["build", "--offline", "--source", "research-fixture"])
            ordinary = output / "trajectories.jsonl"
            research_output = output / "research-trajectories.jsonl"
            self.assertEqual(json.loads(ordinary.read_text(encoding="utf-8"))["work"]["id"], "fixture")
            self.assertEqual(json.loads(research_output.read_text(encoding="utf-8"))["work"]["split"], "research")

    def economy_tower(self, *, with_shop):
        start, monster, goal = ((1, x, 0) for x in range(3))
        shop = (1, 0, 1)
        return StaticTowerIR(
            "economy", {start, monster, goal}, {},
            [EventIR(1, monster, "monster", (6, 3, 2, 0, 0, False, 1, 0, 7), "guard", "守卫"),
             EventIR(2, goal, "goal", None, "exit")],
            IRState(at=start, hp=20, attack=2 if with_shop else 4, defense=0, keys=(0,), gold=5),
            goal, goal,
            shops=(ShopIR(1, shop, "shop", "gold", ("fixed",), -1,
                          (ShopOption("+2 attack", 5, attack=2),)),) if with_shop else (),
        )

    def test_purchase_fields_are_exported_verified_and_optional_in_older_routes(self):
        tower = self.economy_tower(with_shop=True)
        route = build_record(WORK, tower, seconds=1, width=30)["label"]["route"]
        purchase = route[0]
        self.assertEqual(purchase["类别"], "shop")
        self.assertEqual((purchase.get("花费"), purchase.get("货币"), purchase["金币"]), (5, "gold", 0))
        self.assertEqual(route[1]["怪物名"], "守卫")
        for key, wrong in (("花费", 4), ("货币", "exp")):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, key):
                tower.verify_records([dict(purchase, **{key: wrong}), *route[1:]])

        legacy_purchase = {key: value for key, value in purchase.items() if key not in {"花费", "货币"}}
        legacy_route = [legacy_purchase, *route[1:]]
        self.assertEqual(tower.verify_records(legacy_route)[0].gold, 7)
        with self.assertRaisesRegex(ValueError, "花费"):
            tower.verify_records(legacy_route, require_economy=True)

    def test_shopless_gold_is_exported_and_verified_per_step(self):
        tower = self.economy_tower(with_shop=False)
        route = build_record(WORK, tower, seconds=1, width=30)["label"]["route"]
        self.assertEqual([step.get("金币") for step in route], [12, 12])
        with self.assertRaisesRegex(ValueError, "金币"):
            tower.verify_records([dict(route[0], 金币=11), *route[1:]])

        legacy_route = [{key: value for key, value in step.items() if key != "金币"} for step in route]
        self.assertEqual(tower.verify_records(legacy_route)[0].gold, 12)
        with self.assertRaisesRegex(ValueError, "金币"):
            tower.verify_records(legacy_route, require_economy=True)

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

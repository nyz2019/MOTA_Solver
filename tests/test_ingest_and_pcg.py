import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from mota.datasets.build import cached_file, main as datasets_main
from mota.datasets.ingest import ingest_local_work
from mota.datasets.pcg import (
    THEMES,
    evaluate_tower_aesthetics,
    generate_synthetic_dataset,
    generate_tower,
)


class LocalIngestTests(unittest.TestCase):
    def test_ingest_local_directory_pins_sha256_and_verifies_offline(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "sample_h5"
            (src / "project" / "floors").mkdir(parents=True)
            (src / ".git").mkdir(parents=True)
            (src / ".git" / "config").write_text("ignored", encoding="utf-8")
            (src / "project" / "data.js").write_text("var data = {};\n", encoding="utf-8")
            (src / "project" / "floors" / "MT1.js").write_text("var floor = 1;\n", encoding="utf-8")

            cache = root / "cache"
            manifest = root / "candidates.json"
            work = ingest_local_work(
                src,
                "local-sample-h5",
                cache_root=cache,
                title="Sample H5 Tower",
                source_url="https://h5mota.com/games/sample/",
                license_name="MIT",
                include_exts=(".js",),
                manifest_path=manifest,
                write_manifest=True,
            )

            self.assertEqual(work["id"], "local-sample-h5")
            self.assertEqual(work["source_url"], "https://h5mota.com/games/sample/")
            paths = [entry["path"] for entry in work["files"]]
            self.assertEqual(paths, ["project/data.js", "project/floors/MT1.js"])
            self.assertTrue(manifest.is_file())

            # Offline SHA-256 verification via cached_file must succeed
            for entry in work["files"]:
                verified = cached_file(work, entry, cache / work["id"], offline=True)
                self.assertTrue(verified.is_file())

    def test_ingest_local_rejects_invalid_work_id(self):
        with TemporaryDirectory() as tmp:
            src = Path(tmp) / "a.js"
            src.write_text("x", encoding="utf-8")
            with self.assertRaises(ValueError):
                ingest_local_work(src, "../escape", cache_root=Path(tmp) / "cache")


class ProceduralTowerGeneratorTests(unittest.TestCase):
    def test_all_themes_pass_aesthetic_and_replay_verification(self):
        for offset, theme in enumerate(THEMES):
            with self.subTest(theme=theme):
                tower = generate_tower(100 + offset, floors=2, theme=theme)
                qa = evaluate_tower_aesthetics(tower, seconds=5.0, width=200)
                self.assertTrue(qa["passed"], msg=f"{theme} failed: {qa}")
                self.assertGreaterEqual(qa["symmetry_score"], 0.95)
                self.assertGreaterEqual(qa["breakpoint_monsters"], 1)
                self.assertGreaterEqual(qa["anti_greedy_gap"], 0.05)
                self.assertGreater(qa["minimum_hp"], 0)
                self.assertGreater(len(qa["route"]), 0)

    def test_generate_synthetic_dataset_cli_exports_isolated_synthetic_split(self):
        with TemporaryDirectory() as tmp:
            out = Path(tmp) / "synthetic.jsonl"
            datasets_main([
                "generate-synthetic",
                "--count", "2",
                "--seed", "100",
                "--floors", "2",
                "--seconds", "5",
                "--width", "200",
                "--output", str(out),
            ])
            lines = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(len(lines), 2)
            for rec in lines:
                self.assertEqual(rec["work"]["split"], "synthetic")
                self.assertIn("pcg", rec)
                self.assertGreaterEqual(rec["pcg"]["aesthetic_score"], 60.0)
                self.assertGreater(rec["label"]["final_hp"], 0)


if __name__ == "__main__":
    unittest.main()

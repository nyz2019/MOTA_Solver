import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mota import paths
from mota.batch_bench import run_benchmark, run_shop_benchmark
from mota.corpus_screen import classify_tower, discover_corpus, screen_rmxp_tower


CORPUS_ROOT = paths.legacy_corpus_root()
require_legacy_corpus = unittest.skipUnless(
    CORPUS_ROOT is not None and CORPUS_ROOT.exists(), "Set MOTA_LEGACY_CORPUS to run historical RMXP fixtures"
)


def _base_rec(**overrides):
    rec = {
        "parse_error": None,
        "playable_maps": 5,
        "monsters_total": 50,
        "template_family": "7630_v2",
        "has_combat_rng": False,
        "monster_choice_count": 0,
        "monster_ruby_count": 0,
        "nonstandard_ce_calls": 0,
        "custom_ruby_events": 0,
        "shops_count": 0,
        "dark_wall_count": 0,
        "switch_gate_count": 0,
        "core_static_traits": [],
        "extended_static_traits": [],
        "dynamic_spatial_traits": [],
        "special_tools": [],
    }
    rec.update(overrides)
    return rec


class CorpusScreenTests(unittest.TestCase):
    def test_legacy_corpus_path_requires_explicit_configuration(self):
        with patch.dict(os.environ, {"MOTA_LEGACY_CORPUS": ""}):
            self.assertIsNone(paths.legacy_corpus_root())
            self.assertIsNone(paths.resolve_corpus_root())
        with patch.dict(os.environ, {"MOTA_LEGACY_CORPUS": "configured-corpus"}):
            self.assertEqual(paths.legacy_corpus_root(), Path("configured-corpus"))
            self.assertEqual(paths.resolve_corpus_root(), Path("configured-corpus"))
            self.assertEqual(paths.resolve_corpus_root("cli-root"), Path("cli-root"))

    def test_corpus_commands_accept_only_explicit_roots(self):
        with TemporaryDirectory() as temp:
            workdir = Path(temp)
            corpus = workdir / "corpus"
            corpus.mkdir()
            missing = workdir / "missing"
            for module in ("mota.corpus_screen", "mota.batch_bench"):
                for configured, args, status in (
                    (str(corpus), [], 0),
                    (str(missing), ["--root", str(corpus)], 0),
                    (str(corpus), ["--root", str(missing)], 2),
                    ("", [], 2),
                ):
                    with self.subTest(module=module, configured=configured, args=args):
                        result = subprocess.run(
                            [sys.executable, "-B", "-m", module, *args], cwd=workdir,
                            env={**os.environ, "PYTHONPATH": str(paths.PROJECT_ROOT),
                                 "MOTA_LEGACY_CORPUS": configured},
                            capture_output=True, text=True,
                        )
                        self.assertEqual(result.returncode, status, result.stderr)
                        if not configured:
                            self.assertIn("--root", result.stderr)
                            self.assertIn("MOTA_LEGACY_CORPUS", result.stderr)
            self.assertEqual(list(workdir.iterdir()), [corpus])
            self.assertEqual(list(corpus.iterdir()), [])

    def test_discovery_prunes_explicit_subdirectories(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            for rel in ("games/first", "games/first-copy", "games/backup/second"):
                data = root / rel / "Data"
                data.mkdir(parents=True)
                (data / "Map001.rxdata").touch()

            games, inventory = discover_corpus(root, exclude_dirs=("games/backup", "games/first"))
            self.assertEqual([rel for _, rel, _ in games], ["games/first-copy"])
            self.assertEqual(inventory["total_detected"], 1)
            games, _ = discover_corpus(root, exclude_dirs=("games/first-copy/Data",))
            self.assertNotIn("games/first-copy", [rel for _, rel, _ in games])
            with self.assertRaisesRegex(ValueError, "relative"):
                discover_corpus(root, exclude_dirs=("../games",))

    def test_shop_benchmark_defaults_to_historical_cases_and_can_select_all_s1(self):
        first = "未知作者的魔塔/魔界迷踪1.1"
        second = "已知作者的魔塔/地獄魔魂 - 诡计魔塔（陷阱魔塔）"
        missing = "已知作者的魔塔/挖出兔宝宝 - 拯救小明"
        other = "another-shop-tower"
        with TemporaryDirectory() as temp:
            root = Path(temp)
            for rel in (first, second, other):
                (root / rel).mkdir(parents=True)
            catalog = root / "catalog.json"
            catalog.write_text(json.dumps({"towers": [
                _base_rec(rel_path=rel, tier="S1_classic_static", scale="small", shops_count=1)
                for rel in (other, second, first.replace("/", "\\"), missing)
            ]}), encoding="utf-8")

            report = root / "shop.md"
            _, _, results = run_shop_benchmark(root, catalog_path=catalog, report_path=report)
            self.assertEqual([row["rel_path"] for row in results], [first, second])
            report_text = report.read_text(encoding="utf-8")
            self.assertIn(f"`{missing}`", report_text)
            self.assertIn("2 / 11", report_text)
            self.assertIn("`seconds=15`、`width=300`", report_text)

            _, _, results = run_shop_benchmark(root, catalog_path=catalog, all_s1=True)
            self.assertEqual({row["rel_path"] for row in results}, {first, second, other, missing})

    def test_discovery_accepts_arbitrary_collections_and_single_game_roots(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            game = root / "data" / "first-game"
            (game / "Data").mkdir(parents=True)
            (game / "Data" / "Map001.rxdata").touch()
            for ignored in (root / ".git", game / "Graphics" / "nested"):
                (ignored / "Data").mkdir(parents=True)
                (ignored / "Data" / "Map001.rxdata").touch()

            games, inventory = discover_corpus(root)
            self.assertEqual([(Path(path), Path(rel)) for path, rel, _ in games], [
                (game, Path("data/first-game")),
            ])
            self.assertEqual(inventory["rmxp_candidates"], 1)

            games, inventory = discover_corpus(game)
            self.assertEqual([(Path(path), Path(rel)) for path, rel, _ in games], [
                (game, Path(".")),
            ])
            self.assertEqual(inventory["rmxp_candidates"], 1)

    def test_discovery_rejects_missing_or_non_directory_root(self):
        with TemporaryDirectory() as temp:
            with self.assertRaises(FileNotFoundError):
                discover_corpus(Path(temp) / "missing")
            file_path = Path(temp) / "catalog.json"
            file_path.touch()
            with self.assertRaises(NotADirectoryError):
                discover_corpus(file_path)

    def test_corpus_benchmark_runs_without_lightq_data(self):
        with TemporaryDirectory() as temp:
            self.assertEqual(run_benchmark(temp), ([], []))

    @unittest.skipIf(os.name == "nt", "Windows forbids literal backslashes in names")
    def test_catalog_prefers_literal_path_then_supports_legacy_windows_separator(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            (root / r"literal\game").mkdir()
            (root / "historical" / "game").mkdir(parents=True)
            catalog = root / "catalog.json"
            catalog.write_text(json.dumps({"towers": [
                _base_rec(rel_path=path, tier="S0_pure_static", scale="small")
                for path in (r"literal\game", r"historical\game")
            ]}), encoding="utf-8")

            _, results = run_benchmark(root, catalog_path=catalog)
            self.assertEqual(
                {row["rel_path"] for row in results},
                {r"literal\game", "historical/game"},
            )

    def test_classify_tower_boundaries(self):
        # X_invalid_or_empty & scale boundaries
        self.assertEqual(
            classify_tower(_base_rec(parse_error="ValueError"))[:2],
            ("X_invalid_or_empty", "small"),
        )
        self.assertEqual(
            classify_tower(_base_rec(playable_maps=0))[:2],
            ("X_invalid_or_empty", "small"),
        )
        self.assertEqual(
            classify_tower(_base_rec(monsters_total=4))[:2],
            ("X_invalid_or_empty", "empty"),
        )

        # S0_pure_static & all scale buckets (micro / small / medium / large)
        self.assertEqual(classify_tower(_base_rec(monsters_total=5))[:2], ("S0_pure_static", "micro"))
        self.assertEqual(classify_tower(_base_rec(monsters_total=40))[:2], ("S0_pure_static", "micro"))
        self.assertEqual(classify_tower(_base_rec(monsters_total=41))[:2], ("S0_pure_static", "small"))
        self.assertEqual(classify_tower(_base_rec(monsters_total=120))[:2], ("S0_pure_static", "small"))
        self.assertEqual(classify_tower(_base_rec(monsters_total=121))[:2], ("S0_pure_static", "medium"))
        self.assertEqual(classify_tower(_base_rec(monsters_total=300))[:2], ("S0_pure_static", "medium"))
        self.assertEqual(
            classify_tower(_base_rec(monsters_total=301, core_static_traits=["先攻", "魔攻"], switch_gate_count=2))[:2],
            ("S0_pure_static", "large"),
        )

        # S1_classic_static (shops, dark walls, extended static traits, benign tools, minor custom/switches)
        self.assertEqual(classify_tower(_base_rec(shops_count=1))[0], "S1_classic_static")
        self.assertEqual(classify_tower(_base_rec(dark_wall_count=2))[0], "S1_classic_static")
        self.assertEqual(classify_tower(_base_rec(extended_static_traits=["破甲"]))[0], "S1_classic_static")
        self.assertEqual(classify_tower(_base_rec(special_tools=["铁门钥匙"]))[0], "S1_classic_static")
        self.assertEqual(
            classify_tower(_base_rec(custom_ruby_events=3, nonstandard_ce_calls=1, switch_gate_count=5))[0],
            "S1_classic_static",
        )

        # S2_spatial_or_tool_static
        self.assertEqual(classify_tower(_base_rec(dynamic_spatial_traits=["夹击"]))[0], "S2_spatial_or_tool_static")
        self.assertEqual(classify_tower(_base_rec(special_tools=["破墙镐"]))[0], "S2_spatial_or_tool_static")
        self.assertEqual(classify_tower(_base_rec(custom_ruby_events=4))[0], "S2_spatial_or_tool_static")
        self.assertEqual(classify_tower(_base_rec(nonstandard_ce_calls=2))[0], "S2_spatial_or_tool_static")

        # D_dynamic_or_custom
        for bad in (
            {"template_family": "other_rmxp"},
            {"template_family": "7630_dual"},
            {"has_combat_rng": True},
            {"monster_choice_count": 1},
            {"monster_ruby_count": 1},
            {"nonstandard_ce_calls": 4},
            {"custom_ruby_events": 9},
        ):
            self.assertEqual(classify_tower(_base_rec(**bad))[0], "D_dynamic_or_custom")

    @require_legacy_corpus
    def test_known_sample_towers_classification(self):
        rel_forest = "已知作者的魔塔/641_6700417 - 生命之林"
        rec_forest = screen_rmxp_tower(str(CORPUS_ROOT / rel_forest), rel_forest, "known_author")
        self.assertIsNone(rec_forest["parse_error"])
        self.assertFalse(rec_forest["has_combat_rng"])
        self.assertEqual(rec_forest["playable_maps"], 8)
        self.assertEqual(rec_forest["enemy_traits_used"], ["魔攻"])
        self.assertEqual(rec_forest["tier"], "S1_classic_static")

        rel_sun = "已知作者的魔塔/123456756q - 太阳魔塔改"
        rec_sun = screen_rmxp_tower(str(CORPUS_ROOT / rel_sun), rel_sun, "known_author")
        self.assertEqual(rec_sun["template_family"], "7630_v1")
        self.assertFalse(rec_sun["has_combat_rng"])
        self.assertGreaterEqual(rec_sun["playable_maps"], 10)
        self.assertGreaterEqual(rec_sun["monsters_total"], 50)

        rel_mort = "已知作者的魔塔/魔公主X10486 - 莫蒂默与魔法城堡"
        rec_mort = screen_rmxp_tower(str(CORPUS_ROOT / rel_mort), rel_mort, "known_author")
        self.assertGreater(rec_mort["monster_choice_count"], 100)
        self.assertEqual(rec_mort["tier"], "D_dynamic_or_custom")

        rel_min = "已知作者的魔塔/0819XBW - 极简塔v1.1"
        rec_min = screen_rmxp_tower(str(CORPUS_ROOT / rel_min), rel_min, "known_author")
        self.assertGreater(rec_min["monster_ruby_count"], 0)
        self.assertGreater(rec_min["dark_wall_count"], 0)
        self.assertEqual(rec_min["tier"], "D_dynamic_or_custom")
        self.assertTrue(
            all("成就" not in t and "未达成" not in t for t in rec_min["special_tools"])
        )

        # Verify a concrete S0_pure_static candidate directly
        s0_rel = "已知作者的魔塔/笑傲魔塔 - 狩猎：百怪之塔"
        rec_s0 = screen_rmxp_tower(str(CORPUS_ROOT / s0_rel), s0_rel, "known_author")
        self.assertEqual(rec_s0["tier"], "S0_pure_static")
        self.assertEqual(rec_s0["shops_count"], 0)
        self.assertEqual(rec_s0["special_tools"], [])
        self.assertEqual(rec_s0["dynamic_spatial_traits"], [])
        self.assertGreaterEqual(rec_s0["monsters_total"], 5)

    def test_screen_named_enemy_property_traits(self):
        from contextlib import ExitStack
        from types import SimpleNamespace
        import zlib
        from mota.rgss import Table

        source = """class Enemy_property
  def cal_enemy
    @p1=$data_enemies[@enemyid].name.split(':')[1].to_i
    @p2=$data_enemies[@enemyid].name.split(':')[2].to_i
  end
end
"""
        script_row = [1, "■enemy property".encode(), zlib.compress(source.encode())]
        for ename, expected_tier, expected_field in (
            ("怪:8:64", "S0_pure_static", "core_static_traits"),
            ("怪:512:9900", "S1_classic_static", "extended_static_traits"),
            ("怪:4:9960", "S2_spatial_or_tool_static", "dynamic_spatial_traits"),
        ):
            ce = [None] * 18
            ce[1] = SimpleNamespace(name="战斗", list=[])
            ce[2] = SimpleNamespace(name="血瓶", list=[])
            ce[3] = SimpleNamespace(name="攻防宝石", list=[])
            ce[4] = SimpleNamespace(name="开门", list=[])
            page = SimpleNamespace(
                list=[SimpleNamespace(code=117, parameters=[1], indent=0)],
                move_type=0, trigger=0,
            )
            m4 = SimpleNamespace(
                width=12, height=1, tileset_id=0,
                data=Table((12, 1, 3), (384,) * 12 + (0,) * 24),
                events={i: SimpleNamespace(x=i, y=0, name="怪物001", pages=[page]) for i in range(1, 7)},
            )
            db = {
                "system.rxdata": SimpleNamespace(start_map_id=4, elements=["", "夹击", "先攻"]),
                "mapinfos.rxdata": {4: SimpleNamespace(name="1:1")},
                "commonevents.rxdata": ce,
                "enemies.rxdata": [None, SimpleNamespace(
                    name=ename, element_ranks=Table((3, 1, 1), (0, 1, 1)),
                )],
                "items.rxdata": [None],
                "scripts.rxdata": [script_row],
                "map004.rxdata": m4,
            }
            with self.subTest(ename=ename):
                stack = ExitStack()
                stack.enter_context(patch("mota.corpus_screen._resolve_case_map",
                                          lambda d: {n: n for n in db} if Path(d).name == "Data" else {"data": Path("Data")}))
                stack.enter_context(patch("mota.corpus_screen.load", db.__getitem__))
                with stack:
                    rec = screen_rmxp_tower("synthetic", "synthetic", "triage")
                self.assertEqual(rec["tier"], expected_tier)
                self.assertTrue(rec[expected_field])


if __name__ == "__main__":
    unittest.main()

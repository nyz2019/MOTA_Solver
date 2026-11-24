import json
import unittest

from mota.corpus_screen import classify_tower, screen_rmxp_tower
from mota.paths import OUTPUT_DIR, resolve_corpus_root


CORPUS_ROOT = resolve_corpus_root()
require_legacy_corpus = unittest.skipUnless(
    CORPUS_ROOT is not None and CORPUS_ROOT.exists(), "Corpus directory not present"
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
        rel_forest = r"已知作者的魔塔\641_6700417 - 生命之林"
        rec_forest = screen_rmxp_tower(str(CORPUS_ROOT / rel_forest), rel_forest, "known_author")
        self.assertIsNone(rec_forest["parse_error"])
        self.assertFalse(rec_forest["has_combat_rng"])
        self.assertEqual(rec_forest["playable_maps"], 8)
        self.assertEqual(rec_forest["enemy_traits_used"], ["魔攻"])
        self.assertEqual(rec_forest["tier"], "S1_classic_static")

        rel_sun = r"已知作者的魔塔\123456756q - 太阳魔塔改"
        rec_sun = screen_rmxp_tower(str(CORPUS_ROOT / rel_sun), rel_sun, "known_author")
        self.assertEqual(rec_sun["template_family"], "7630_v1")
        self.assertFalse(rec_sun["has_combat_rng"])
        self.assertGreaterEqual(rec_sun["playable_maps"], 10)
        self.assertGreaterEqual(rec_sun["monsters_total"], 50)

        rel_mort = r"已知作者的魔塔\魔公主X10486 - 莫蒂默与魔法城堡"
        rec_mort = screen_rmxp_tower(str(CORPUS_ROOT / rel_mort), rel_mort, "known_author")
        self.assertGreater(rec_mort["monster_choice_count"], 100)
        self.assertEqual(rec_mort["tier"], "D_dynamic_or_custom")

        rel_min = r"已知作者的魔塔\0819XBW - 极简塔v1.1"
        rec_min = screen_rmxp_tower(str(CORPUS_ROOT / rel_min), rel_min, "known_author")
        self.assertGreater(rec_min["monster_ruby_count"], 0)
        self.assertGreater(rec_min["dark_wall_count"], 0)
        self.assertEqual(rec_min["tier"], "D_dynamic_or_custom")
        self.assertTrue(
            all("成就" not in t and "未达成" not in t for t in rec_min["special_tools"])
        )

        # Verify a concrete S0_pure_static candidate directly
        s0_rel = r"已知作者的魔塔\笑傲魔塔 - 狩猎：百怪之塔"
        catalog_path = OUTPUT_DIR / "CORPUS_SCREEN_CATALOG.json"
        if catalog_path.exists():
            cat = json.loads(catalog_path.read_text(encoding="utf-8"))
            s0_items = [r for r in cat["towers"] if r["tier"] == "S0_pure_static" and r["has_ending"]]
            self.assertGreaterEqual(len(s0_items), 1)
            s0_rel = s0_items[0]["rel_path"]
        rec_s0 = screen_rmxp_tower(str(CORPUS_ROOT / s0_rel), s0_rel, "known_author")
        self.assertEqual(rec_s0["tier"], "S0_pure_static")
        self.assertEqual(rec_s0["shops_count"], 0)
        self.assertEqual(rec_s0["special_tools"], [])
        self.assertEqual(rec_s0["dynamic_spatial_traits"], [])
        self.assertGreaterEqual(rec_s0["monsters_total"], 5)


if __name__ == "__main__":
    unittest.main()

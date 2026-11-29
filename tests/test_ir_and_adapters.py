from collections import Counter
import json
import unittest

from mota.adapters import load_lightq_necropolis, load_lightq_tip, load_rmxp_7630
from mota.ir import EventIR, StaticTowerIR, UnsupportedTowerError
from mota.lightq_sample import DATA, State
from mota.paths import REPLAY_DIR, legacy_corpus_root
from mota.static_solver import solve_tower


CORPUS_ROOT = legacy_corpus_root()
require_legacy_corpus = unittest.skipUnless(
    CORPUS_ROOT is not None and CORPUS_ROOT.exists(), "Set MOTA_LEGACY_CORPUS to run historical RMXP fixtures"
)
require_lightq = unittest.skipUnless(
    (DATA / "Tileset.rxdata").is_file(), "optional LightQ data unavailable"
)


class UnifiedIRAndAdaptersTests(unittest.TestCase):
    @require_lightq
    def test_lightq_tip_ir_replay_and_solve(self):
        tip_ir = load_lightq_tip(difficulty="hard", objective="full_clear")
        ref_records = json.loads(
            (REPLAY_DIR / "LIGHTQ_HARD_ROUTE.json").read_text(encoding="utf-8-sig")
        )["回放"]
        ref_final, ref_counts, ref_min = tip_ir.verify_records(ref_records)
        self.assertEqual(ref_final.hp, 88)
        self.assertGreater(ref_min, 0)
        self.assertEqual(ref_counts, {"monster": 59, "stat": 24})

        sol, _ = solve_tower(tip_ir, seconds=60.0, width=600)
        self.assertIsNotNone(sol)
        records = tip_ir.unpack_route(sol)
        final, counts, minimum = tip_ir.verify_records(records)
        self.assertEqual(final.hp, 88)
        self.assertGreater(minimum, 0)
        self.assertEqual(counts, {"monster": 59, "stat": 24})

    @require_lightq
    def test_lightq_necropolis_ir_replay(self):
        necro_ir = load_lightq_necropolis(
            entry_path=REPLAY_DIR / "LIGHTQ_HARD_ROUTE.json",
            objective="full_clear",
        )
        solved_records = json.loads(
            (REPLAY_DIR / "LIGHTQ_NECROPOLIS_SOLVED.json").read_text(encoding="utf-8-sig")
        )["回放"]
        final, counts, minimum = necro_ir.verify_records(solved_records)
        self.assertEqual(final.hp, 26)
        self.assertGreater(minimum, 0)
        self.assertEqual(counts, {"monster": 49, "stat": 24})
        monster_names = {
            row.get("怪物名") for row in solved_records if row["类别"] == "monster"
        }
        self.assertTrue({"见习法师", "骷髅队长", "青色牙蝠", "雷电法师"}.issubset(monster_names))

    def test_ir_combat_solid_ward_and_traits(self):
        cells = {(1, 0, 0), (1, 1, 0)}
        events = [EventIR(1, (1, 1, 0), "goal", False, "通关口")]
        s0 = State((1, 0, 0), 1000, 10, 5, 10, 0, 0, (0, 0, 0, 0), 0)
        ir_ward = StaticTowerIR(
            name="combat_ward_on",
            cells=cells,
            portals={},
            events=events,
            initial=s0,
            boss_at=(1, 1, 0),
            exit_at=(-1, -1, -1),
            objective="reach_goal",
            difficulty="hard",
            use_ward=True,
        )
        ir_no_ward = StaticTowerIR(
            name="combat_ward_off",
            cells=cells,
            portals={},
            events=events,
            initial=s0,
            boss_at=(1, 1, 0),
            exit_at=(-1, -1, -1),
            objective="reach_goal",
            difficulty="hard",
            use_ward=False,
        )

        # 坚固 (solid_gap=1): caps hero strike to 1 even at massive ATK
        solid_enemy = (20, 15, 5, 0, 0, 0, 1, 1)
        self.assertIsNone(ir_ward.battle_loss(solid_enemy, attack=5, defense=0, ward=10))
        # strike capped 15->1 => hits_taken=(20-1)//1=19; retal=15-5=10; loss=190-10=180
        self.assertEqual(ir_ward.battle_loss(solid_enemy, attack=20, defense=5, ward=10), 180)
        self.assertEqual(ir_ward.battle_loss(solid_enemy, attack=20, defense=15, ward=0), 0)
        # use_ward=False ignores hero ward completely
        self.assertEqual(ir_no_ward.battle_loss(solid_enemy, attack=20, defense=5, ward=10), 190)

        # 先攻: +1 extra enemy hit
        first_enemy = (20, 15, 5, 0, 1, 0, 1, 0)
        # attack=15 -> strike=10 -> hits_taken=(20-1)//10 + 1 = 2; loss=2*(15-5)-10=10
        self.assertEqual(ir_ward.battle_loss(first_enemy, attack=15, defense=5, ward=10), 10)

        # 魔攻: magic=1 ignores defense; magic=0.5 halves defense
        magic_full = (20, 15, 5, 0, 0, 1, 1, 0)
        # hits_taken=1, retal=15-0=15, loss=15-10=5
        self.assertEqual(ir_ward.battle_loss(magic_full, attack=15, defense=10, ward=10), 5)
        magic_half = (20, 15, 5, 0, 0, 0.5, 1, 0)
        # def_eff = 10 - int(10 * 0.5) = 5; retal=15-5=10; loss=10-10=0
        self.assertEqual(ir_ward.battle_loss(magic_half, attack=15, defense=10, ward=10), 0)

        # 连击: hits=3 multiplies enemy hits by 3
        multi_hit = (20, 15, 5, 0, 0, 0, 3, 0)
        # hits_taken=1 * 3 hits * (15-5) = 30; minus ward 10 = 20
        self.assertEqual(ir_ward.battle_loss(multi_hit, attack=15, defense=5, ward=10), 20)

    def test_reach_goal_non_combat_goal_and_optional_monster(self):
        cells = {(1, 0, 0), (1, 0, 1), (1, 1, 0), (1, 2, 0)}
        events = [
            EventIR(1, (1, 0, 1), "monster", (50, 12, 0, 0, 0, 0, 1, 0), "怪物001", "可选强怪"),
            EventIR(2, (1, 1, 0), "monster", (20, 10, 0, 0, 0, 0, 1, 0), "怪物002", "挡路小怪"),
            EventIR(3, (1, 2, 0), "goal", False, "通关口", "通关口"),
        ]
        s0 = State((1, 0, 0), 100, 10, 2, 0, 0, 0, (0, 0, 0, 0), 0)
        ir = StaticTowerIR(
            name="synthetic_reach_goal",
            cells=cells,
            portals={},
            events=events,
            initial=s0,
            boss_at=(1, 2, 0),
            exit_at=(-1, -1, -1),
            objective="reach_goal",
            difficulty="hard",
            use_ward=False,
        )
        sol, _ = solve_tower(ir, seconds=5.0, width=100)
        self.assertIsNotNone(sol)
        records = ir.unpack_route(sol)
        final, counts, minimum = ir.verify_records(records)
        self.assertEqual(final.at, ir.exit_at)
        self.assertEqual(final.hp, 92)
        self.assertEqual(minimum, 92)
        self.assertEqual(counts["monster"], 1)

    @require_legacy_corpus
    def test_rmxp_7630_rejects_moving_minigame(self):
        for rel in ("未知作者的魔塔/动作类魔塔", "未知作者的魔塔/魔塔躲避战"):
            with self.assertRaises(UnsupportedTowerError):
                load_rmxp_7630(CORPUS_ROOT / rel)

    @require_legacy_corpus
    def test_rmxp_7630_real_named_magic_traits(self):
        cases = (
            ("未知作者的魔塔/逃出魔塔", {
                ("蓝法师:64", (0, 1, 1, 0)): 6,
                ("红法师:64", (0, 1, 1, 0)): 4,
                ("魔王", (0, 0, 1, 0)): 1,
            }),
            ("已知作者的魔塔/结界卫兵 - 雪山魔塔", {
                ("初级法师:64", (0, 1, 1, 0)): 6,
                ("高级法师:64", (0, 1, 1, 0)): 4,
                ("高级骑士", (0, 0, 1, 0)): 2,
                ("魔王", (0, 0, 1, 0)): 1,
            }),
            ("已知作者的魔塔/潜海的喀秋莎 - 单层魔塔四合一/这也是魔塔", {
                ("十字:8", (0, 0, 1, 1)): 3,
                ("死人:16", (1, 0, 1, 0)): 3,
                ("魔人:64", (0, 1, 1, 0)): 3,
                ("剑逼:128", (0, 0, 2, 0)): 3,
            }),
        )
        for rel, expected in cases:
            with self.subTest(tower=rel):
                ir, _ = load_rmxp_7630(CORPUS_ROOT / rel)
                names = {name for name, _ in expected}
                actual = Counter((e.display_name, e.value[4:8]) for e in ir.events
                                 if e.kind == "monster" and e.display_name in names)
                self.assertEqual(actual, expected)

    @require_legacy_corpus
    def test_rmxp_7630_real_stats_and_verified_solves(self):
        standard_search = {"seconds": 8.0, "width": 300}
        cases = (
            ("已知作者的魔塔/641_6700417 - 雨", 16, standard_search),
            # True :9920 purge trait adds deterministic mdef damage.
            ("已知作者的魔塔/魔唤天空kmt - 天空魔塔1", 433, {"seconds": 12.0, "width": 300}),
            # True :512 break-armor and :9920 purge traits lower the achievable clear HP.
            ("已知作者的魔塔/魔唤天空kmt - 天空魔塔2", 300,
             {"seconds": 60.0, "width": 600, "enable_macros": True}),
        )
        for rel, expected_min_hp, search in cases:
            with self.subTest(tower=rel):
                ir, audit = load_rmxp_7630(CORPUS_ROOT / rel, objective="auto")
                self.assertNotEqual(
                    (ir.initial.hp, ir.initial.attack, ir.initial.defense),
                    (9999, 999, 999),
                )
                self.assertLess(ir.initial.attack, 999)
                self.assertEqual(audit["ignored_shops"], 0)

                sol, _ = solve_tower(ir, **search)
                self.assertIsNotNone(sol)
                records = ir.unpack_route(sol)
                final, counts, minimum = ir.verify_records(records)
                self.assertGreaterEqual(final.hp, expected_min_hp)
                self.assertGreater(minimum, 0)
                self.assertGreaterEqual(counts["monster"], 1)

    def test_replay_uses_preferred_alternate_contact_origin(self):
        from mota.ir import EventIR, IRState, StaticTowerIR
        from mota.static_solver import Node

        cells = {(1, 0, 0), (1, 1, 0), (1, 0, 1), (1, 1, 1), (1, 0, 2), (1, 1, 2)}
        events = [
            EventIR(1, (1, 1, 1), "stat", (2, 1), "红宝石"),
            EventIR(2, (1, 1, 2), "goal", False, "通关"),
        ]
        tower = StaticTowerIR(
            name="alt_contact",
            cells=cells,
            portals={},
            events=events,
            initial=IRState((1, 0, 0), 10, 1, 1, 0, 0, 0, (0, 0, 0), 0),
            boss_at=(1, 1, 2),
            exit_at=(1, 1, 2),
            objective="reach_goal",
            use_ward=False,
        )
        root = Node(tower.initial)
        alt_state = tower.resolve(tower.initial, 0, (1, 0, 1))
        step1 = Node(alt_state, parent=root, event=0)
        end_state = tower.resolve(alt_state, 1, (1, 0, 2))
        end = Node(end_state, parent=step1, event=1)
        records = list(tower.replay(end))
        final, counts, _ = tower.verify_records(records)
        self.assertEqual(final, end_state)
        self.assertEqual(records[0]["起格"], (1, 0, 1))
        self.assertEqual(counts["stat"], 1)

    def test_counter_mode_3_counts_hero_turns_independent_of_first_strike(self):
        from mota.ir import EventIR, IRState, StaticTowerIR

        cells = {(1, 0, 0), (1, 1, 0)}
        e_m1 = EventIR(1, (1, 1, 0), "monster", (10, 0, 0, 0, 1, False, 1, 0, 0, (0.0, 0.5, 1, 0.0)), "RMXP反先")
        e_m3 = EventIR(1, (1, 1, 0), "monster", (10, 0, 0, 0, 1, False, 1, 0, 0, (0.0, 0.5, 3, 0.0)), "H5反先")
        t1 = StaticTowerIR(
            "m1", cells, {}, [e_m1], IRState((1, 0, 0), 50, 4, 0, 0, 0, 0, (0, 0, 0), 0),
            (1, 1, 0), (1, 1, 0), objective="reach_goal", use_ward=False,
        )
        t3 = StaticTowerIR(
            "m3", cells, {}, [e_m3], IRState((1, 0, 0), 50, 4, 0, 0, 0, 0, (0, 0, 0), 0),
            (1, 1, 0), (1, 1, 0), objective="reach_goal", use_ward=False,
        )
        # hp=10, atk=4 -> hero_turns = 3; first=1 -> hits_taken = 3.
        # counter_mode=1 uses hits_taken+1 = 4 -> int(4*0.5)*4 = 8;
        # counter_mode=3 uses hero_turns = 3 -> int(4*0.5)*3 = 6.
        self.assertEqual(t1.battle_loss(e_m1.value, 4, 0, 0), 8)
        self.assertEqual(t3.battle_loss(e_m3.value, 4, 0, 0), 6)


if __name__ == "__main__":
    unittest.main()

import unittest

from mota.adapters import load_rmxp_7630
from mota.ir import EventIR, IRState, ShopIR, ShopOption, StaticTowerIR
from mota.lightq_sample import Node
from mota.paths import legacy_corpus_root
from mota.static_solver import TowerAnalysis, solve_tower


CORPUS_ROOT = legacy_corpus_root()
require_legacy_corpus = unittest.skipUnless(
    CORPUS_ROOT is not None and CORPUS_ROOT.exists(), "Set MOTA_LEGACY_CORPUS to run historical RMXP fixtures"
)


class GoldShopTests(unittest.TestCase):
    def test_experience_receipt_verifies_currency_without_spending_gold(self):
        start, goal = (1, 0, 0), (1, 1, 0)
        shop = ShopIR(1, (1, 0, 1), "experience shop", "xp", ("fixed",), -1,
                      (ShopOption("atk", 5, attack=2),))
        tower = StaticTowerIR(
            "xp-receipt", {start, goal}, {}, [EventIR(1, goal, "goal", None, "exit")],
            IRState(at=start, hp=20, attack=5, defense=2, keys=(0,), xp=7, gold=13),
            goal, goal, shops=(shop,),
        )
        root = Node(tower.initial)
        bought = Node(tower.resolve_shop(root.state, 0, 0, start), root, ("shop", 0, 0))
        route = tower.unpack_route(Node(tower.resolve(bought.state, 0, start), bought, 0))
        receipt = route[0]
        self.assertEqual((receipt["花费"], receipt["货币"], receipt["EXP"], receipt["金币"]), (5, "xp", 2, 13))
        for field, incorrect in (("花费", 4), ("货币", "gold")):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, field):
                tower.verify_records([dict(receipt, **{field: incorrect}), *route[1:]])

    def test_square_pricing_charges_the_one_based_purchase_number(self):
        start = (1, 0, 0)
        goal = (1, 1, 0)
        shop = ShopIR(1, (1, 0, 1), "altar", "gold", ("square", 20), 0,
                      (ShopOption("hp", None, hp=150), ShopOption("atk", None, attack=2)))
        tower = StaticTowerIR(
            "square-prices", {start, goal}, {}, [EventIR(1, goal, "goal", None, "exit")],
            IRState(at=start, hp=20, attack=5, defense=2, keys=(0,), gold=279),
            goal, goal, shops=(shop,),
        )

        self.assertEqual([shop.price(0, (count,)) for count in range(4)], [20, 80, 180, 320])
        first = tower.resolve_shop(tower.initial, 0, 0, start)
        second = tower.resolve_shop(first, 0, 1, start)
        self.assertEqual((second.gold, second.hp, second.attack, second.shop_counts), (179, 170, 7, (2,)))
        self.assertIsNone(tower.resolve_shop(second, 0, 0, start))

    def test_fixed_shop_burst_atk_and_preboss_hp_cashout(self):
        cells = {(1, 0, 0), (1, 0, 1), (1, 1, 0), (1, 2, 0)}
        events = [
            EventIR(1, (1, 1, 0), "monster", (40, 20, 11, 0, 0, 0, 1, 0, 100), "怪物001", "铁皮守卫"),
            EventIR(2, (1, 2, 0), "monster", (30, 45, 19, 0, 0, 0, 1, 0, 0), "怪物002", "黑铁魔王"),
        ]
        shop = ShopIR(
            id=1,
            at=(1, 0, 1),
            name="力量祭坛",
            currency="gold",
            pricing=("fixed",),
            counter_id=-1,
            options=(
                ShopOption("加5攻", 50, attack=5),
                ShopOption("加5防", 50, defense=5),
                ShopOption("加200血", 50, hp=200),
            ),
        )
        s0 = IRState((1, 0, 0), 100, 10, 0, 0, 0, 0, (0, 0, 0, 0), 0, gold=100)
        ir = StaticTowerIR(
            name="synthetic_burst_atk_cashout",
            cells=cells,
            portals={},
            events=events,
            initial=s0,
            boss_at=(1, 2, 0),
            exit_at=(-1, -1, -1),
            objective="reach_goal",
            use_ward=False,
            shops=(shop,),
        )

        sol, _ = solve_tower(ir, seconds=5.0, width=100)
        self.assertIsNotNone(sol)
        records = ir.unpack_route(sol)
        final, counts, minimum = ir.verify_records(records)
        self.assertEqual(final.at, ir.exit_at)
        self.assertEqual(final.hp, 40)
        self.assertGreater(minimum, 0)
        self.assertEqual(counts["shop"], 4)

        hp_indices = [i for i, r in enumerate(records) if r["类别"] == "shop" and r.get("HP变化", 0) > 0]
        boss_idx = next(i for i, r in enumerate(records) if r["事件"] == "怪物002")
        self.assertEqual(len(hp_indices), 1)
        self.assertLess(hp_indices[0], boss_idx)
        # No speculative HP buy before clearing the first guard
        guard_idx = next(i for i, r in enumerate(records) if r["事件"] == "怪物001")
        self.assertGreater(hp_indices[0], guard_idx)

    def test_fixed_shop_burst_def_beats_atk_on_high_hp_enemy(self):
        cells = {(1, 0, 0), (1, 0, 1), (1, 1, 0)}
        events = [
            EventIR(1, (1, 1, 0), "monster", (400, 18, 5, 0, 0, 0, 1, 0, 0), "怪物010", "厚甲巨龟"),
        ]
        shop = ShopIR(
            id=1,
            at=(1, 0, 1),
            name="防具商人",
            currency="gold",
            pricing=("fixed",),
            counter_id=-1,
            options=(
                ShopOption("加5攻", 50, attack=5),
                ShopOption("加5防", 50, defense=5),
                ShopOption("加40血", 50, hp=40),
            ),
        )
        s0 = IRState((1, 0, 0), 200, 25, 0, 0, 0, 0, (0, 0, 0, 0), 0, gold=100)
        ir = StaticTowerIR(
            name="synthetic_burst_def",
            cells=cells,
            portals={},
            events=events,
            initial=s0,
            boss_at=(1, 1, 0),
            exit_at=(-1, -1, -1),
            objective="reach_goal",
            use_ward=False,
            shops=(shop,),
        )

        sol, _ = solve_tower(ir, seconds=5.0, width=100)
        self.assertIsNotNone(sol)
        records = ir.unpack_route(sol)
        final, counts, minimum = ir.verify_records(records)
        self.assertEqual(final.hp, 48)
        self.assertGreater(minimum, 0)
        self.assertEqual(counts["shop"], 2)
        self.assertEqual(final.defense, 10)
        self.assertEqual(final.attack, 25)

    def test_quadratic_ce14_pricing_and_higher_shop_dominance(self):
        sh_low = ShopIR(
            id=1,
            at=(1, 0, 1),
            name="1层祭坛",
            currency="gold",
            pricing=("quadratic", 20, 20),
            counter_id=0,
            options=(
                ShopOption("加2攻", None, attack=2),
                ShopOption("加2防", None, defense=2),
                ShopOption("加400血", None, hp=400),
            ),
        )
        sh_high = ShopIR(
            id=2,
            at=(1, 2, 1),
            name="高阶祭坛",
            currency="gold",
            pricing=("quadratic", 20, 20),
            counter_id=0,
            options=(
                ShopOption("加6攻", None, attack=6),
                ShopOption("加6防", None, defense=6),
                ShopOption("加800血", None, hp=800),
            ),
        )
        self.assertEqual([sh_low.price(0, (k,)) for k in range(5)], [20, 40, 80, 140, 220])

        cells = {(1, 1, 1), (1, 0, 1), (1, 2, 1), (1, 1, 2)}
        events = [
            EventIR(1, (1, 1, 2), "monster", (120, 30, 15, 0, 0, 0, 1, 0, 0), "怪物020", "深渊骑士"),
        ]
        # Gold=60 allows 2 shared quadratic purchases: 20 + 40 = 60.
        # Buying 2x +6 ATK at sh_high yields atk=22, strike=7 -> 17*30 = 510 dmg < 550 HP.
        # Buying at sh_low would only reach atk=14 <= 15 (unbreakable).
        s0 = IRState((1, 1, 1), 550, 10, 0, 0, 0, 0, (0, 0, 0, 0), 0, gold=60, shop_counts=(0,))
        ir = StaticTowerIR(
            name="synthetic_ce14_dominance",
            cells=cells,
            portals={},
            events=events,
            initial=s0,
            boss_at=(1, 1, 2),
            exit_at=(-1, -1, -1),
            objective="reach_goal",
            use_ward=False,
            shops=(sh_low, sh_high),
        )

        sol, _ = solve_tower(ir, seconds=5.0, width=100)
        self.assertIsNotNone(sol)
        records = ir.unpack_route(sol)
        final, counts, minimum = ir.verify_records(records)
        self.assertEqual(final.hp, 40)
        self.assertGreater(minimum, 0)
        self.assertEqual(final.shop_counts, (2,))
        self.assertEqual(counts["shop"], 2)
        shop_events = [r["事件"] for r in records if r["类别"] == "shop"]
        self.assertTrue(all(ev == "高阶祭坛" for ev in shop_events))

    def test_linear_shop_and_rmxp_302_key_shop_unlocks_door(self):
        cells = {(1, 1, 1), (1, 0, 1), (1, 2, 1), (1, 1, 2), (1, 1, 3)}
        events = [
            EventIR(1, (1, 1, 2), "door", 0, "黄门", "黄门"),
            EventIR(2, (1, 1, 3), "monster", (80, 25, 20, 0, 0, 0, 1, 0, 0), "怪物030", "守门将"),
        ]
        linear_shop = ShopIR(
            id=1,
            at=(1, 0, 1),
            name="递增商店",
            currency="gold",
            pricing=("linear", 10, 10),
            counter_id=0,
            options=(ShopOption("加4攻", None, attack=4),),
        )
        key_shop = ShopIR(
            id=2,
            at=(1, 2, 1),
            name="钥匙商",
            currency="gold",
            pricing=("fixed",),
            counter_id=-1,
            options=(ShopOption("买黄钥匙", 20, keys=((0, 1),)),),
        )
        # 50G = 20G key + 10G (+4 ATK) + 20G (+4 ATK) -> atk=28, strike=8, (80-1)//8=9 -> 9*20=180 dmg < 200 HP
        s0 = IRState((1, 1, 1), 200, 20, 5, 0, 0, 0, (0, 0, 0, 0), 0, gold=50, shop_counts=(0,))
        ir = StaticTowerIR(
            name="synthetic_linear_plus_key_shop",
            cells=cells,
            portals={},
            events=events,
            initial=s0,
            boss_at=(1, 1, 3),
            exit_at=(-1, -1, -1),
            objective="reach_goal",
            use_ward=False,
            shops=(linear_shop, key_shop),
        )

        ta = TowerAnalysis(ir)
        self.assertIn(0, ta.buyable_key_colors)
        self.assertIsNotNone(ta.keys_spare(ir.initial))

        sol, _ = solve_tower(ir, seconds=5.0, width=100)
        self.assertIsNotNone(sol)
        records = ir.unpack_route(sol)
        final, counts, minimum = ir.verify_records(records)
        self.assertEqual(final.hp, 20)
        self.assertGreater(minimum, 0)
        self.assertEqual(final.shop_counts, (2,))
        self.assertEqual(sum(1 for r in records if r["类别"] == "door"), 1)
        self.assertEqual(counts["shop"], 3)

    def test_survival_hp_rescue_before_lethal_magic_guard(self):
        cells = {(1, 0, 0), (1, 0, 1), (1, 1, 0), (1, 2, 0)}
        events = [
            EventIR(1, (1, 1, 0), "monster", (100, 60, 0, 0, 0, True, 1, 0, 0), "怪物040", "魔攻卫士"),
            EventIR(2, (1, 2, 0), "goal", False, "通关门", "通关门"),
        ]
        shop = ShopIR(
            id=1,
            at=(1, 0, 1),
            name="救急商店",
            currency="gold",
            pricing=("fixed",),
            counter_id=-1,
            options=(
                ShopOption("加1攻", 50, attack=1),
                ShopOption("加1防", 50, defense=1),
                ShopOption("加80血", 50, hp=80),
            ),
        )
        # 50 HP cannot survive 60 magic dmg even after +1 ATK or +1 DEF; only buying +80 HP rescues.
        s0 = IRState((1, 0, 0), 50, 50, 0, 0, 0, 0, (0, 0, 0, 0), 0, gold=50)
        ir = StaticTowerIR(
            name="synthetic_survival_rescue",
            cells=cells,
            portals={},
            events=events,
            initial=s0,
            boss_at=(1, 2, 0),
            exit_at=(-1, -1, -1),
            objective="reach_goal",
            use_ward=False,
            shops=(shop,),
        )

        sol, _ = solve_tower(ir, seconds=5.0, width=100)
        self.assertIsNotNone(sol)
        records = ir.unpack_route(sol)
        final, counts, minimum = ir.verify_records(records)
        self.assertEqual(final.hp, 70)
        self.assertGreater(minimum, 0)
        self.assertEqual(counts["shop"], 1)

    @require_legacy_corpus
    def test_real_corpus_gold_shop_towers_verified(self):
        # 1) 雪莲魔塔 quit prompt M11 E10 (353 inside choice 102) must NOT become a blocking goal
        xl_ir, xl_audit = load_rmxp_7630(CORPUS_ROOT / "未知作者的魔塔/雪莲魔塔", objective="auto")
        self.assertEqual(xl_audit["shops_parsed"], 2)
        self.assertEqual(xl_audit["ignored_shops"], 0)
        self.assertEqual(xl_ir.boss_at, (18, 12, 2))
        self.assertIn((11, 7, 10), xl_ir.cells)

        # 2) S0 fixed gold shop: 加文斯利 - 杂鱼魔塔
        zy_ir, zy_audit = load_rmxp_7630(CORPUS_ROOT / "已知作者的魔塔/加文斯利 - 杂鱼魔塔", objective="auto")
        self.assertEqual(zy_audit["shops_parsed"], 1)
        self.assertEqual(zy_audit["ignored_shops"], 0)
        zy_sol, _ = solve_tower(zy_ir, seconds=10.0, width=250)
        self.assertIsNotNone(zy_sol)
        zy_rec = zy_ir.unpack_route(zy_sol)
        zy_fin, zy_cnt, zy_min = zy_ir.verify_records(zy_rec)
        # True :8 solid, :128 multi-hit, and :512 break-armor traits set optimal clear HP at ~694.
        self.assertGreaterEqual(zy_fin.hp, 690)
        self.assertGreater(zy_min, 0)
        self.assertGreater(zy_cnt["shop"], 10)
        self.assertTrue(all(r.get("HP变化", 0) == 0 for r in zy_rec if r["类别"] == "shop"))

        # 3) S1 CE 14 quadratic gold shop: 魔界迷踪1.1
        mj_ir, mj_audit = load_rmxp_7630(CORPUS_ROOT / "未知作者的魔塔/魔界迷踪1.1", objective="auto")
        self.assertEqual(mj_audit["shops_parsed"], 1)
        self.assertEqual(mj_audit["ignored_shops"], 0)
        self.assertEqual(mj_ir.shops[0].pricing[0], "quadratic")
        mj_sol, _ = solve_tower(mj_ir, seconds=8.0, width=200)
        self.assertIsNotNone(mj_sol)
        mj_rec = mj_ir.unpack_route(mj_sol)
        mj_fin, mj_cnt, mj_min = mj_ir.verify_records(mj_rec)
        self.assertEqual(mj_fin.hp, 13400)
        self.assertGreater(mj_min, 0)
        self.assertEqual(mj_cnt["shop"], 2)

        # 4) S1 fixed shop: 地獄魔魂 - 诡计魔塔（陷阱魔塔）
        gj_ir, gj_audit = load_rmxp_7630(CORPUS_ROOT / "已知作者的魔塔/地獄魔魂 - 诡计魔塔（陷阱魔塔）", objective="auto")
        self.assertEqual(gj_audit["shops_parsed"], 1)
        self.assertEqual(gj_audit["ignored_shops"], 0)
        gj_sol, _ = solve_tower(gj_ir, seconds=5.0, width=150)
        self.assertIsNotNone(gj_sol)
        gj_rec = gj_ir.unpack_route(gj_sol)
        gj_fin, _, gj_min = gj_ir.verify_records(gj_rec)
        self.assertGreaterEqual(gj_fin.hp, 2000)
        self.assertGreater(gj_min, 0)

    def test_shop_lns_polish_improves_suboptimal_shop_route(self):
        from time import perf_counter
        from mota.lightq_sample import Node
        from mota.static_solver import (
            TowerAnalysis, _shop_exchange_priority, _shop_lns_polish,
        )

        # Linear corridor: start (0,0) -> shop at (1,1) (adjacent to (1,0)) -> 5 monsters + atk gem -> goal
        cells = {(1, x, 0) for x in range(8)}
        shop_pos = (1, 1, 1)
        shop = ShopIR(
            id=1, at=shop_pos, name="测试金币商店", currency="gold",
            pricing=("fixed",), counter_id=-1,
            options=(ShopOption("+4攻", 20, attack=4), ShopOption("+4防", 20, defense=4)),
        )
        # Monsters give gold; fighting before buying +4 ATK bleeds far more than buying early
        events = [
            EventIR(1, (1, 1, 0), "monster", (30, 12, 4, 0, 0, False, 1, 0, 20), "怪物001", "卫兵A"),
            EventIR(2, (1, 2, 0), "monster", (30, 12, 4, 0, 0, False, 1, 0, 20), "怪物002", "卫兵B"),
            EventIR(3, (1, 3, 0), "monster", (30, 12, 4, 0, 0, False, 1, 0, 20), "怪物003", "卫兵C"),
            EventIR(4, (1, 4, 0), "monster", (30, 12, 4, 0, 0, False, 1, 0, 20), "怪物004", "卫兵D"),
            EventIR(5, (1, 5, 0), "monster", (30, 12, 4, 0, 0, False, 1, 0, 20), "怪物005", "卫兵E"),
            EventIR(6, (1, 6, 0), "stat", (2, 2), "红宝石", "红宝石"),
            EventIR(7, (1, 7, 0), "goal", False, "出口", "出口"),
        ]
        ir = StaticTowerIR(
            "synthetic_shop_lns", cells, {}, events,
            IRState((1, 0, 0), 500, 10, 4, 0, 0, 0, (0, 0, 0, 0), 0, gold=20),
            (1, 7, 0), (1, 99, 0), shops=(shop,),
        )
        analysis = TowerAnalysis(ir)
        # Build a deliberately suboptimal route: fight all 5 monsters first, THEN buy +4 ATK twice, then gem & goal
        cur = Node(ir.initial)
        for idx in (0, 1, 2, 3, 4):
            contacts, _ = ir.reach(cur.state.done, cur.state.at)
            origin, _ = contacts[idx]
            cur = Node(ir.resolve(cur.state, idx, origin), cur, idx)
        # Buy +4 ATK once at the very end (wasted too late)
        cur = Node(ir.resolve_shop(cur.state, 0, 0, (1, 1, 0)), cur, ("shop", 0, 0))
        for idx in (5, 6):
            contacts, _ = ir.reach(cur.state.done, cur.state.at)
            origin, _ = contacts[idx]
            cur = Node(ir.resolve(cur.state, idx, origin), cur, idx)
        sub_hp = cur.state.hp
        heur = _shop_exchange_priority(analysis, 1.5, 1.4, 0.5)
        polished = _shop_lns_polish(
            ir, analysis, cur, heur, perf_counter() + 2.0, width=48, preserve_terminal_resources=False
        )
        self.assertGreater(polished.state.hp, sub_hp)
        rec = ir.unpack_route(polished)
        fin, _, min_hp = ir.verify_records(rec, require_economy=True)
        self.assertEqual(fin.hp, polished.state.hp)
        self.assertGreater(min_hp, 0)

    def test_shop_tail_window_rescue_recovers_near_route(self):
        from time import perf_counter
        from mota.lightq_sample import Node
        from mota.static_solver import TowerAnalysis, _shop_tail_window_rescue

        # Corridor with a shop where buying DEF (instead of ATK) lets hero survive the final multi-hit boss
        cells = {(1, x, 0) for x in range(8)}
        shop = ShopIR(
            id=1, at=(1, 1, 1), name="防御救命商店", currency="gold",
            pricing=("fixed",), counter_id=-1,
            options=(ShopOption("+2攻", 20, attack=2), ShopOption("+10防", 20, defense=10)),
        )
        events = [
            EventIR(1, (1, 1, 0), "monster", (10, 10, 0, 0, 0, False, 1, 0, 20), "怪物001", "小怪1"),
            EventIR(2, (1, 2, 0), "monster", (10, 10, 0, 0, 0, False, 1, 0, 20), "怪物002", "小怪2"),
            EventIR(3, (1, 3, 0), "monster", (10, 10, 0, 0, 0, False, 1, 0, 20), "怪物003", "小怪3"),
            EventIR(4, (1, 4, 0), "monster", (10, 10, 0, 0, 0, False, 1, 0, 20), "怪物004", "小怪4"),
            EventIR(5, (1, 5, 0), "monster", (10, 10, 0, 0, 0, False, 1, 0, 20), "怪物005", "小怪5"),
            EventIR(6, (1, 6, 0), "monster", (100, 30, 0, 0, 0, False, 1, 0, 0), "怪物006", "高攻守门怪"),
            EventIR(7, (1, 7, 0), "goal", False, "出口", "出口"),
        ]
        # Start HP=80, ATK=10, DEF=0. Boss hits 9 times * (30 - DEF):
        # If hero buys +2 ATK 4 times -> DEF=0 -> boss takes 9*30=270 dmg -> dies!
        # If tail rescue rolls back before those buys and buys +10 DEF x3 -> DEF=30 -> 0 dmg -> clears!
        ir = StaticTowerIR(
            "synthetic_shop_tail_rescue", cells, {}, events,
            IRState((1, 0, 0), 80, 10, 0, 0, 0, 0, (0, 0, 0, 0), 0, gold=0),
            (1, 7, 0), (1, 99, 0), shops=(shop,),
        )
        analysis = TowerAnalysis(ir)
        cur = Node(ir.initial)
        for idx in (0, 1, 2, 3, 4):
            contacts, _ = ir.reach(cur.state.done, cur.state.at)
            origin, _ = contacts[idx]
            cur = Node(ir.resolve(cur.state, idx, origin), cur, idx)
        # Waste all 100G on wrong ATK buys so the anchor is stuck before the boss
        for _ in range(5):
            cur = Node(ir.resolve_shop(cur.state, 0, 0, (1, 1, 0)), cur, ("shop", 0, 0))
        sol, _, _ = _shop_tail_window_rescue(
            ir, analysis, cur, analysis.door_indices, perf_counter() + 2.0, width=64
        )
        self.assertIsNotNone(sol)
        rec = ir.unpack_route(sol)
        fin, _, min_hp = ir.verify_records(rec, require_economy=True)
        self.assertGreater(fin.hp, 0)
        self.assertGreater(min_hp, 0)


if __name__ == "__main__":
    unittest.main()

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
import unittest
import zlib

from mota import static_solver
from mota.adapters import load_rmxp_7630
from mota.batch_bench import _evaluate_rmxp_tower, _render_report, _render_shop_report, _tower_fingerprint
from mota.corpus_screen import (
    _detect_custom_combat_formula,
    _detect_nonstandard_gimmick,
    screen_rmxp_tower,
)
from mota.ir import EventIR, IRState, ShopIR, ShopOption, StaticTowerIR, UnsupportedTowerError
from mota.lightq_sample import Node
from mota.paths import resolve_corpus_root
from mota.rgss import load


CORPUS_ROOT = resolve_corpus_root()
KNOWN = Path("已知作者的魔塔")
UNKNOWN = Path("未知作者的魔塔")
XIAOMING = KNOWN / "挖出兔宝宝 - 拯救小明"
SHENYIN = KNOWN / "结界卫兵 - 结界卫兵拯救神隐之风"
POND = KNOWN / "数码宝贝51 - 魔塔水潭"
DEMON = KNOWN / "herbsmog - 魔塔——恶魔刀锋10层测试版"
LIMIT = KNOWN / "凌波·骑士 - 魔塔——极限10层版"
MAZE = UNKNOWN / "魔界迷踪1.1"
DISCONNECTED = UNKNOWN / "超简单魔塔6"
HUNT = KNOWN / "笑傲魔塔 - 狩猎：百怪之塔"
SMALL = UNKNOWN / "小塔"


def _at(x, y=0):
    return 1, x, y


def _tower(events, cells, *, gold=0, xp=0, shops=()):
    return StaticTowerIR(
        "synthetic", cells, {}, events,
        IRState(_at(0), 100, 5, 0, 0, xp, 0, (0, 0, 0, 0), 0, gold=gold),
        events[-1].at, _at(99), shops=shops,
    )


def _monster(eid, at, *, attack=1, defense=0, xp=0, gold=0):
    return EventIR(eid, at, "monster", (10, attack, defense, xp, 0, False, 1, 0, gold),
                   "怪物001", "绿头怪")


def _toll_tower(gold=0, farming=False):
    toll = EventIR(1, _at(1), "toll", 10, "付费门")
    goal = EventIR(3, _at(3), "goal", False, "终点")
    events = [_monster(2, _at(0, 1), gold=10)] if farming else []
    return _tower([toll, *events, goal], {_at(0), _at(1), _at(2)}, gold=gold)


def _script(title, source):
    return [1, title.encode(), zlib.compress(source.encode())]


class StaticTriageTests(unittest.TestCase):
    def test_synthetic_gimmicks_and_combat_formula(self):
        for lines, reason in (
            (("双方", "轮流选怪"), "two_player_alternating_turns"),
            (("本游戏要求勇士", "必须死"), "forced_death_objective"),
        ):
            with self.subTest(reason=reason):
                commands = [SimpleNamespace(code=code, parameters=[line.encode()])
                            for code, line in zip((101, 401), lines)]
                maps = {1: SimpleNamespace(events={1: SimpleNamespace(
                    pages=[SimpleNamespace(list=commands)]
                )})}
                self.assertEqual(_detect_nonstandard_gimmick(maps, [], []), reason)
        self.assertIn("V[128]", _detect_custom_combat_formula([
            _script("Enemy Property", "@eatk = enemy.atk + $game_variables[128]")
        ]))
        self.assertIsNone(_detect_custom_combat_formula([
            _script("Enemy Property", "@eatk = enemy.atk + $game_variables[116]\n"
                    "$game_variables[128] = @eatk\n$game_variables[128] += @eatk\n"
                    "# @eatk += $game_variables[128]"),
            _script("Status Window", "damage = atk + $game_variables[128]"),
        ]))

    def test_zero_gold_xp_farming_and_shop_purchase(self):
        shop = ShopIR(3, _at(0, -1), "经验商店", "xp", ("fixed",), -1,
                      (ShopOption("加攻", 5, attack=5),))
        ir = _tower([_monster(1, _at(0, 1), xp=5), _monster(2, _at(1), defense=9)],
                    {_at(0)}, shops=(shop,))
        analysis = static_solver.TowerAnalysis(ir)
        self.assertTrue(analysis.has_xp_shops)
        self.assertFalse(analysis.has_gold_shops)
        sol, meta = static_solver.solve_tower(ir, seconds=1, width=30)
        self.assertIsNotNone(sol, meta)
        records = ir.unpack_route(sol)
        self.assertEqual([r["类别"] for r in records], ["monster", "shop", "monster"])
        self.assertEqual((records[1]["货币"], records[1]["花费"]), ("xp", 5))
        final, _, _ = ir.verify_records(records)
        self.assertEqual((final.attack, final.gold, final.xp), (10, 0, 0))

    def test_pareto_retains_xp_tradeoff_and_rejects_dominated_state(self):
        def entry(hp, gold, xp):
            state = IRState(_at(0), hp, 5, 0, 0, xp, 0, (), 0, gold=gold)
            return (Node(state), 1, 0, 0, ())

        high_hp = entry(100, 4, 0)
        high_xp = entry(90, 4, 10)
        dominated = entry(80, 3, 9)
        retain = static_solver._retain_currency_pareto
        kept = retain(retain([high_hp], high_xp, True), dominated, True)
        self.assertEqual(kept, [high_hp, high_xp])
        self.assertEqual(retain([high_hp], high_xp, False), [high_hp])

    def test_toll_requires_exact_payment_and_replay_verifies_it(self):
        poor = _toll_tower(gold=9)
        funded = _toll_tower(gold=10)
        self.assertIsNone(poor.resolve(poor.initial, 0, _at(0)))
        paid = funded.resolve(funded.initial, 0, _at(0))
        self.assertEqual(paid.gold, 0)
        self.assertIsNone(funded.resolve(replace(paid, gold=10), 0, _at(0)))
        analysis = static_solver.TowerAnalysis(funded)
        root = Node(funded.initial)
        reach = analysis.init_reach(0, root.state.at)
        self.assertIs(static_solver.collect_free(funded, analysis, root, *reach)[0], root)
        final = funded.resolve(paid, 1, _at(2))
        paid_node = Node(paid, root, 0)
        records = list(funded.replay(Node(final, paid_node, 1)))
        self.assertEqual((records[0]["花费"], records[0]["货币"]), (10, "gold"))
        self.assertEqual(funded.verify_records(records)[0], final)
        with self.assertRaisesRegex(RuntimeError, "replayed state differs"):
            list(poor.replay(Node(paid, Node(poor.initial), 0)))
        with self.assertRaisesRegex(ValueError, "event result differs"):
            poor.verify_records(records)
        with self.assertRaisesRegex(ValueError, "toll payment differs"):
            funded.verify_records([dict(records[0], 花费=9), records[1]])

    def test_toll_only_tower_farms_dead_end_monster(self):
        ir = _toll_tower(farming=True)
        self.assertFalse(ir.shops)
        sol, meta = static_solver.solve_tower(ir, seconds=1, width=30)
        self.assertIsNotNone(sol, meta)
        records = ir.unpack_route(sol)
        self.assertEqual([r["类别"] for r in records], ["monster", "toll", "goal"])
        self.assertEqual(ir.verify_records(records)[0].gold, 0)

    def test_health_uses_full_budgets_and_escalating_prices(self):
        shops = (
            ShopIR(2, _at(0, 1), "金币商店", "gold", ("linear", 2, 2), 0,
                   (ShopOption("加攻", None, attack=3),)),
            ShopIR(3, _at(0, -1), "经验商店", "xp", ("quadratic", 2, 2), 1,
                   (ShopOption("加攻", None, attack=4),)),
        )
        # Each 6-unit budget buys twice at 2 + 4. Maximum ATK is 5 + 6 + 8.
        for defense, want in ((18, (True, None)), (19, (False, "boss_unbreakable"))):
            with self.subTest(defense=defense):
                ir = _tower([_monster(1, _at(1), defense=defense)], {_at(0)},
                            gold=6, xp=6, shops=shops)
                self.assertEqual(static_solver.validate_tower_health(ir), want)

    def test_fingerprint_distinguishes_currency_price_and_toll(self):
        toll = EventIR(99, _at(1), "toll", 10, "付费门")
        goal = EventIR(100, _at(3), "goal", False, "终点")
        # Place the toll past the sampled event prefix.
        prefix = [_monster(i, _at(i + 9)) for i in range(1, 16)]
        shop = ShopIR(101, _at(0, 1), "商店", "gold", ("linear", 2, 2), 0,
                      (ShopOption("加攻", None, attack=3),))

        def fingerprint(gate, store):
            return _tower_fingerprint(_tower([*prefix, gate, goal], {_at(0)}, shops=(store,)))

        original = fingerprint(toll, shop)
        self.assertNotEqual(original, fingerprint(replace(toll, value=11), shop))
        for changed in (
            replace(shop, currency="xp"),
            replace(shop, pricing=("linear", 2, 3)),
            replace(shop, options=(replace(shop.options[0], attack=4),)),
        ):
            self.assertNotEqual(original, fingerprint(toll, changed))


@unittest.skipUnless(CORPUS_ROOT is not None and CORPUS_ROOT.exists(), "Corpus directory not present")
class CorpusTriageTests(unittest.TestCase):
    def test_gimmick_and_custom_combat_triage(self):
        for rel, flag in (
            (KNOWN / "641_6700417 - 画屏", "nonstandard_gimmick"),
            (UNKNOWN / "寻死之路", "nonstandard_gimmick"),
            (KNOWN / "641_6700417 - 假·小法师之塔", "custom_combat_formula"),
        ):
            with self.subTest(tower=rel):
                rec = screen_rmxp_tower(CORPUS_ROOT / rel, str(rel), "triage")
                self.assertEqual(rec["tier"], "S2_gimmick_or_unsupported")
                self.assertTrue(rec[flag])
                with self.assertRaises(UnsupportedTowerError):
                    load_rmxp_7630(CORPUS_ROOT / rel)

        for rel in (
            KNOWN / "641_6700417 - 勇士中毒死了",
            KNOWN / "地獄魔魂 - 诡计魔塔（陷阱魔塔）",
            KNOWN / "xxxxxxxxxxxl7 - 24层改版",
        ):
            with self.subTest(tower=rel):
                ir, _ = load_rmxp_7630(CORPUS_ROOT / rel)
                self.assertTrue(ir.events)

    def test_cosmetic_dark_walls_open_and_gated_events_stay_blocked(self):
        for rel, opened, points, walkable in (
            (POND, 7, {10: range(24, 30), 12: (8,)}, True),
            (DEMON, 0, {4: (27,), 5: range(17, 21)}, False),
            (LIMIT, None, {10: range(5, 10)}, False),
            (MAZE, None, {1: (7,), 9: (12,)}, True),
        ):
            with self.subTest(tower=rel):
                ir, audit = load_rmxp_7630(CORPUS_ROOT / rel)
                if opened is not None:
                    screen = screen_rmxp_tower(CORPUS_ROOT / rel, str(rel), "triage")
                    self.assertEqual(screen["dark_wall_count"], 7 if walkable else 11)
                    self.assertEqual(audit["pure_dark_walls_opened"], opened)
                for mid, eids in points.items():
                    raw = load(CORPUS_ROOT / rel / "Data" / f"Map{mid:03d}.rxdata")
                    for eid in eids:
                        event = raw.events[eid]
                        with self.subTest(map=mid, event=eid):
                            self.assertEqual((mid, event.x, event.y) in ir.cells, walkable)
        rel = KNOWN / "0819XBW - 极简塔v1.1"
        self.assertGreater(screen_rmxp_tower(CORPUS_ROOT / rel, str(rel), "triage")["dark_wall_count"], 0)

    def test_real_xp_shops_and_paid_toll(self):
        for rel, expected in ((XIAOMING, {(9, 26)}), (SHENYIN, {(13, 12), (21, 10)})):
            with self.subTest(tower=rel):
                ir, audit = load_rmxp_7630(CORPUS_ROOT / rel)
                xp_shops = {(shop.at[0], shop.id) for shop in ir.shops if shop.currency == "xp"}
                self.assertTrue(expected <= xp_shops)
                self.assertEqual(audit["exp_shops_parsed"], len(xp_shops))
                if rel == SHENYIN:
                    self.assertIn((23, 39, 500), {(e.at[0], e.id, e.value)
                                                 for e in ir.events if e.kind == "toll"})
                    self.assertGreater(audit["tolls_parsed"], 0)

    def test_real_health_checks_and_batch_status(self):
        rejected = {DISCONNECTED: "goal_unreachable", HUNT: "opening_deadlock", SMALL: "boss_unbreakable"}
        rows = []
        for rel, reason in rejected.items():
            with self.subTest(tower=rel):
                entry, ir = _evaluate_rmxp_tower(CORPUS_ROOT, str(rel), "7630", "small", 0, 1)
                self.assertEqual(static_solver.validate_tower_health(ir), (False, reason))
                self.assertEqual((entry["status"], entry["note"]), ("invalid_static", f"health_check:{reason}"))
                rows.append(entry)
        for rel in (
            KNOWN / "魔唤天空kmt - 天空魔塔1", KNOWN / "魔唤天空kmt - 天空魔塔2",
            UNKNOWN / "RGB!", KNOWN / "加文斯利 - 杂鱼魔塔", MAZE,
            UNKNOWN / "雪莲魔塔", KNOWN / "结界卫兵 - 雪山魔塔",
        ):
            with self.subTest(tower=rel):
                ir, _ = load_rmxp_7630(CORPUS_ROOT / rel)
                self.assertEqual(static_solver.validate_tower_health(ir), (True, None))
        s0_report = _render_report([], rows)
        self.assertIn("8/23", s0_report)
        self.assertIn("0 / 0", s0_report)
        shop_report = _render_shop_report([], rows, rows)
        self.assertIn("1/7", shop_report)
        self.assertIn("2/11", shop_report)
        self.assertIn("0 / 0", shop_report)


if __name__ == "__main__":
    unittest.main()

import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

from mota.ir import EventIR, IRState, ShopIR, ShopOption, StaticTowerIR
from mota.lightq_sample import Node
from mota.static_solver import TowerAnalysis, _expand_shop_beam, _retain_currency_pareto, solve_tower


class SearchDiagnosticsTests(unittest.TestCase):
    def make_tower(self, shops=(), door=False):
        start, guard, boss = (1, 0, 0), (1, 1, 0), (1, 2, 0)
        cells = {start, guard, boss} | {shop.at for shop in shops}
        guard_event = (
            EventIR(1, guard, "door", 0, "黄门") if door
            else EventIR(1, guard, "monster", (20, 10, 10, 0, 0, 0, 1, 0, 0), "守卫")
        )
        return StaticTowerIR(
            name="diagnostics",
            cells=cells,
            portals={},
            events=[
                guard_event,
                EventIR(2, boss, "monster", (1, 1, 0, 0, 0, 0, 1, 0, 0), "首领"),
            ],
            initial=IRState(start, 100, 10, 0, 0, 1, 0, (0, 0, 0, 0), 0, gold=1, lp=1),
            boss_at=boss,
            exit_at=(-1, -1, -1),
            objective="reach_goal",
            shops=shops,
        )

    def test_exhausted_frontier_counts_blocked_nodes(self):
        solution, meta = solve_tower(self.make_tower(), seconds=2, width=1, collect_diagnostics=True)
        self.assertIn("diagnostics", meta)
        d = meta["diagnostics"]
        self.assertIsNone(solution)
        self.assertEqual(d["stop_reason"], "frontier_exhausted")
        self.assertEqual(d["max_bucket_progress"], 0)
        self.assertEqual(d["total_progress"], 1)
        self.assertEqual(d["buckets_visited"], 4)
        self.assertEqual(d["nodes_expanded"], 4)
        self.assertEqual(d["dead_end_pruned"], 4)
        self.assertEqual(d["unbreakable"], 4)
        self.assertEqual(meta["expanded"], 0)
        for field in (
            "beam_truncated_count", "shop_expansions", "shop_candidates_generated",
            "shop_candidates_pruned", "currency_pareto_dropped", "key_feasibility_pruned",
        ):
            self.assertEqual(d[field], 0, field)

    def test_shop_candidates_and_beam_drops_are_counted(self):
        shops = tuple(
            ShopIR(
                id=i, at=(1, 0, i), name=currency, currency=currency,
                pricing=("fixed",), counter_id=-1, options=options, remote=True,
            )
            for i, (currency, options) in enumerate((
                ("gold", (ShopOption("加攻", 1, attack=5), ShopOption("加防", 1, defense=5))),
                ("xp", (ShopOption("加攻", 1, attack=6),)),
                ("lp", (ShopOption("加攻", 1, attack=7),)),
            ), 1)
        )
        solution, meta = solve_tower(self.make_tower(shops), seconds=2, width=1, collect_diagnostics=True)
        self.assertIn("diagnostics", meta)
        d = meta["diagnostics"]
        self.assertIsNotNone(solution)
        self.assertEqual(d["stop_reason"], "solved")
        self.assertEqual(d["max_bucket_progress"], d["total_progress"])
        self.assertGreater(d["beam_truncated_count"], 0)
        self.assertGreater(d["shop_candidates_generated"], 0)
        self.assertGreater(d["shop_candidates_pruned"], 0)
        for currency in ("gold", "xp", "lp"):
            self.assertGreater(d["shop_expansions_by_currency"][currency], 0)
        self.assertEqual(d["shop_expansions"], sum(d["shop_expansions_by_currency"].values()))
        self.assertEqual(d["nodes_expanded"], sum(d["bucket_nodes_expanded"]))
        self.assertEqual(d["beam_dropped"], sum(d["bucket_beam_dropped"]))

    def test_mandatory_unfunded_door_prunes_each_root(self):
        solution, meta = solve_tower(self.make_tower(door=True), seconds=2, width=1, collect_diagnostics=True)
        d = meta["diagnostics"]
        self.assertIsNone(solution)
        self.assertEqual(d["key_feasibility_pruned"], 4)
        self.assertEqual(d["nodes_expanded"], 0)

    def test_zero_budget_reports_timeout_without_expansion(self):
        solution, meta = solve_tower(self.make_tower(), seconds=0, collect_diagnostics=True)
        self.assertIn("diagnostics", meta)
        d = meta["diagnostics"]
        self.assertIsNone(solution)
        self.assertEqual(d["stop_reason"], "timeout")
        self.assertEqual(d["total_progress"], 1)
        self.assertEqual(d["buckets_visited"], 0)
        self.assertEqual(d["nodes_expanded"], 0)

    def test_diagnostics_opt_in_keeps_search_results(self):
        shop = ShopIR(3, (1, 0, 1), "远程加点", "lp", ("fixed",), -1,
                      (ShopOption("加攻", 1, attack=5),), remote=True)
        tower = self.make_tower(shops=(shop,))
        with (
            patch("mota.static_solver._SearchDiagnostics") as diagnostics_type,
            patch("mota.static_solver.perf_counter_ns") as shop_timer,
        ):
            default_sol, default_meta = solve_tower(tower, seconds=2, width=3)
            off_sol, off_meta = solve_tower(tower, seconds=2, width=3, collect_diagnostics=False)
        diagnostics_type.assert_not_called()
        shop_timer.assert_not_called()

        on_sol, on_meta = solve_tower(tower, seconds=2, width=3, collect_diagnostics=True)
        self.assertIsNotNone(on_sol)
        self.assertEqual(tower.unpack_route(default_sol), tower.unpack_route(on_sol))
        self.assertEqual(tower.unpack_route(off_sol), tower.unpack_route(on_sol))
        self.assertGreater(on_meta["diagnostics"]["shop_beam_ns"], 0)
        for meta in (default_meta, off_meta):
            self.assertNotIn("diagnostics", meta)
            self.assertTrue(all("diagnostics" not in run for run in meta["runs"]))
            for field in ("expanded", "best_hp", "best_near_req", "best_near_state"):
                self.assertEqual(meta[field], on_meta[field])

    def test_directed_reach_falls_back_on_simple_namespace(self):
        result = (0b101, 0b110, 0b010)
        start = (1, 0, 0)
        analysis = SimpleNamespace(is_symmetric=False, init_reach=lambda done, at: result)
        with patch.object(analysis, "init_reach", wraps=analysis.init_reach) as init_reach:
            self.assertEqual(TowerAnalysis.step_reach(analysis, 3, start, 0, 0, 0, 1), result)
        init_reach.assert_called_once_with(3, start)

    def test_directed_reach_cache_matches_full_fill_for_every_done_mask_and_start(self):
        start, entrance = (1, 0, 0), (1, 1, 0)
        landing, hall, gate, boss = ((2, x, 0) for x in range(4))
        sentry_a, sentry_b = (2, 0, 1), (2, 1, 1)
        outside_cell = (2, 1, -1)
        enemy = (1, 0, 0, 0, 0, False, 1)
        tower = StaticTowerIR(
            name="directed reach cache",
            cells={start, entrance, landing, hall, gate, boss, sentry_a, sentry_b},
            portals={entrance: landing},
            events=[
                EventIR(1, entrance, "hp", 1, "传送点上的血瓶"),
                EventIR(2, sentry_a, "monster", enemy, "哨兵 A"),
                EventIR(3, sentry_b, "monster", enemy, "哨兵 B"),
                EventIR(4, gate, "door", 0, "哨兵门上的黄门"),
                EventIR(5, boss, "goal", None, "终点"),
                EventIR(6, outside_cell, "hp", 1, "地块外的事件"),
            ],
            initial=IRState(start, 100, 10, 0, 0, 0, 0, (1, 0, 0, 0), 0),
            boss_at=boss,
            exit_at=(-1, -1, -1),
            gate_at=gate,
            sentry_events={(2, 2), (2, 3)},
        )
        analysis = TowerAnalysis(tower)
        self.assertFalse(analysis.is_symmetric)
        self.assertEqual(analysis.event_group[tower.event_at[outside_cell]], -1)
        self.assertNotEqual(analysis.init_reach(0, start)[0], analysis.init_reach(0, landing)[0])
        door_bit = 1 << tower.event_at[gate]
        self.assertTrue(analysis.init_reach(tower.sentries, landing)[2] & analysis.gate_group_bit)
        self.assertTrue(analysis.init_reach(door_bit, landing)[2] & analysis.gate_group_bit)
        self.assertFalse(analysis.init_reach(door_bit | tower.sentries, landing)[2] & analysis.gate_group_bit)

        cache = analysis._cached_directed_reach
        for done in range(1 << len(tower.events)):
            for at in tower.parts:
                expected = analysis.init_reach(done, at)
                self.assertEqual(analysis.step_reach(done, at, 0, 0, 0, 0), expected, (done, at))
                # Cached results depend only on the new state, even from another predecessor.
                self.assertEqual(analysis.step_reach(done, at, 1, 2, 4, 5), expected, (done, at))
        self.assertEqual(cache.cache_info().hits, (1 << len(tower.events)) * len(tower.parts))
        self.assertGreater(cache.cache_info().maxsize, 0)
        self.assertEqual(TowerAnalysis(tower)._cached_directed_reach.cache_info().currsize, 0)

    def test_packed_cut_analysis_finds_mandatory_door_and_its_required_key(self):
        start, key, door, boss = [(1, x, 0) for x in range(4)]
        tower = StaticTowerIR(
            name="cut analysis",
            cells={start, key, door, boss},
            portals={},
            events=[
                EventIR(1, key, "key", 0, "黄钥匙"),
                EventIR(2, door, "door", 0, "黄门"),
                EventIR(3, boss, "goal", None, "终点"),
            ],
            initial=IRState(start, 100, 10, 0, 0, 0, 0, (0, 0, 0, 0), 0),
            boss_at=boss,
            exit_at=(-1, -1, -1),
        )
        with patch.object(tower, "reach", wraps=tower.reach) as cell_reach:
            analysis = TowerAnalysis(tower)
        self.assertEqual(analysis.mandatory_doors, 1 << tower.event_at[door])
        self.assertEqual(analysis.initial_spare[0], 0)
        cell_reach.assert_not_called()

    def test_cut_analysis_respects_sentry_gate_dependency(self):
        start, gate, boss = [(1, x, 0) for x in range(3)]
        door, hall, sentry = [(1, x, 1) for x in range(3)]
        tower = StaticTowerIR(
            name="sentry gate",
            cells={start, gate, boss, door, hall, sentry},
            portals={},
            events=[
                EventIR(1, door, "door", 0, "黄门"),
                EventIR(2, sentry, "monster", (1, 0, 0, 0, 0, False, 1), "卫兵"),
                EventIR(3, boss, "goal", None, "终点"),
            ],
            initial=IRState(start, 100, 10, 0, 0, 0, 0, (1, 0, 0, 0), 0),
            boss_at=boss,
            exit_at=(-1, -1, -1),
            gate_at=gate,
            sentry_events={(1, 2)},
        )
        self.assertEqual(TowerAnalysis(tower).mandatory_doors, 1 << tower.event_at[door])

    def test_cut_analysis_respects_door_on_directed_portal(self):
        start, door, landing, boss = (1, 0, 0), (1, 1, 0), (2, 0, 0), (2, 1, 0)
        tower = StaticTowerIR(
            name="door portal",
            cells={start, door, landing, boss},
            portals={door: landing},
            events=[
                EventIR(1, door, "door", 0, "黄门"),
                EventIR(2, boss, "goal", None, "终点"),
            ],
            initial=IRState(start, 100, 10, 0, 0, 0, 0, (1, 0, 0, 0), 0),
            boss_at=boss,
            exit_at=(-1, -1, -1),
        )
        self.assertEqual(TowerAnalysis(tower).mandatory_doors, 1 << tower.event_at[door])

    def test_shop_stat_bursts_reuse_key_feasibility_and_keep_thresholds(self):
        shop = ShopIR(3, (1, 0, 1), "远程加点", "lp", ("fixed",), -1,
                      (ShopOption("加攻", 1, attack=2),), remote=True)
        tower = self.make_tower(shops=(shop,))
        state = replace(tower.initial, lp=10)
        analysis = TowerAnalysis(tower)
        spares = analysis.keys_spare(state)
        vis, contacts, blocked = analysis.init_reach(state.done, state.at)
        with patch.object(analysis, "keys_spare", wraps=analysis.keys_spare) as key_check:
            entries = _expand_shop_beam(
                tower, analysis, [(Node(state), vis, contacts, blocked, spares)],
                20, lambda node, keys: node.state.attack, 0, None,
            )
        self.assertEqual([(e[0].state.attack, e[0].state.lp) for e in entries],
                         [(10, 10), (12, 9), (14, 8), (16, 7), (18, 6), (20, 5), (30, 0)])
        self.assertTrue(all(e[4] == spares for e in entries))
        key_check.assert_not_called()

    def test_pareto_cap_keeps_four_currency_extrema_and_best_combined_balance(self):
        initial = self.make_tower().initial
        entries = [
            (Node(replace(initial, hp=hp, gold=gold, xp=xp, lp=lp)), 1, 0, 0, ())
            for hp, gold, xp, lp in (
                (100, 0, 0, 0), (1, 100, 0, 0), (1, 0, 100, 0),
                (1, 0, 0, 100), (40, 40, 40, 40), (60, 20, 20, 20),
            )
        ]
        kept = []
        for entry in entries:
            kept = _retain_currency_pareto(kept, entry, True, True)
        self.assertEqual(kept, entries[:5])
        self.assertIs(_retain_currency_pareto(kept, entries[0], True, True), kept)

from dataclasses import replace
import random
from types import SimpleNamespace
import unittest

from mota.ir import EventIR, IRState, ShopIR, ShopOption, StaticTowerIR
from mota import static_solver
from mota.static_solver import DynamicHeuristic, TowerAnalysis, _chunk_tables, _remaining_sum


def goal_tower():
    events = [
        EventIR(1, (1, 1, 0), "monster", (1000, 300, 100, 0, 0, 0, 1, 0), "guard"),
        EventIR(2, (1, 2, 0), "goal", False, "exit"),
        EventIR(3, (1, 0, 1), "monster", (1000, 300, 100, 0, 0, 0, 1, 0), "optional"),
    ]
    shop = ShopIR(
        1, (0, 0, 0), "remote", "gold", ("fixed",), -1,
        (ShopOption("attack", 50, attack=3), ShopOption("hp", 50, hp=500)),
        remote=True,
    )
    return StaticTowerIR(
        name="shop_goal", cells={(1, 0, 0), *(e.at for e in events)}, portals={},
        events=events, initial=IRState((1, 0, 0), 2500, 100, 118, 35, 0, 0, (0, 0, 0, 0), 0),
        boss_at=events[1].at, exit_at=(-1, -1, -1), objective="reach_goal",
        shops=(shop,),
    )


class ShopGoalScoringTests(unittest.TestCase):
    def test_shop_loss_at_breakpoint(self):
        analysis = TowerAnalysis(goal_tower())
        enemy = analysis.tower.events[0].value
        heuristic = DynamicHeuristic(analysis)
        losses = [heuristic._shop_blend_loss(enemy, attack, 118, 35)
                  for attack in (99, 100, 100.5, 101, 102)]
        self.assertEqual(losses[3], analysis.tower.battle_loss(enemy, 101, 118, 35))
        self.assertEqual(losses, sorted(losses, reverse=True))
        self.assertGreater(losses[1], losses[3])

    def test_explicit_goal_scores_mandatory_guard_over_optional_monster(self):
        analysis = TowerAnalysis(goal_tower())
        self.assertEqual(analysis.mandatory_monsters.bit_count(), 1)
        guard = 1 << analysis.tower.event_at[(1, 1, 0)]
        optional = 1 << analysis.tower.event_at[(1, 0, 1)]
        self.assertEqual(analysis.mandatory_monsters, guard)
        heuristic = DynamicHeuristic(analysis)
        state = replace(analysis.tower.initial, attack=101)
        guard_cleared = heuristic._score_reach_goal(replace(state, done=guard), ())
        optional_cleared = heuristic._score_reach_goal(replace(state, done=optional), ())
        self.assertGreater(guard_cleared, optional_cleared)
        unbreakable = heuristic._score_reach_goal(replace(state, attack=100, done=optional), ())
        self.assertGreater(optional_cleared, unbreakable)

    def test_reach_goal_score_accepts_namespace_analysis_and_state(self):
        analysis = TowerAnalysis(goal_tower())
        legacy = SimpleNamespace(**vars(analysis))
        state = replace(analysis.tower.initial, gold=50)
        legacy_state = SimpleNamespace(**vars(state))
        del legacy_state.shop_counts
        score = DynamicHeuristic(legacy, key_scale=0)._score_reach_goal(legacy_state, ())
        self.assertEqual(score, DynamicHeuristic(analysis, key_scale=0)._score_reach_goal(state, ()))

    def test_shop_exchange_priority_favors_attack_and_replays_the_clear(self):
        tower = goal_tower()
        guard = tower.events[0]
        tower = StaticTowerIR(
            name=tower.name, cells=tower.cells, portals=tower.portals,
            events=[replace(guard, value=(12, 300, 100, 0, 0, 1, 1, 0)), tower.events[1]],
            initial=replace(tower.initial, hp=1000, gold=50),
            boss_at=tower.boss_at, exit_at=tower.exit_at, objective=tower.objective,
            shops=tower.shops,
        )
        analysis = TowerAnalysis(tower)
        priority = static_solver._shop_exchange_priority(analysis)
        attack = tower.resolve_shop(tower.initial, 0, 0, tower.initial.at)
        health = tower.resolve_shop(tower.initial, 0, 1, tower.initial.at)
        self.assertLess(attack.hp, health.hp)
        self.assertEqual(priority(SimpleNamespace(state=attack), ())
                         - priority(SimpleNamespace(state=health), ()), 400)

        legacy = SimpleNamespace(
            tower=SimpleNamespace(initial=SimpleNamespace()),
            shops=analysis.shops, best_hp_per_gold=analysis.best_hp_per_gold,
        )
        legacy_attack = SimpleNamespace(hp=attack.hp, attack=attack.attack, defense=attack.defense,
                                        ward=attack.ward, keys=attack.keys)
        self.assertEqual(static_solver._shop_exchange_priority(legacy)(SimpleNamespace(state=legacy_attack), ()),
                         priority(SimpleNamespace(state=attack), ()))

        best, _, _ = static_solver.bucketed_beam_search(tower, analysis, 1, frozenset(), priority)
        self.assertIsNotNone(best)
        final, _, minimum = tower.verify_records(tower.unpack_route(best))
        self.assertEqual((final.hp, minimum), (135, 135))

        sol, _ = static_solver.solve_tower(tower, seconds=2, width=80)
        self.assertIsNotNone(sol)
        solved_final, _, solved_min = tower.verify_records(tower.unpack_route(sol))
        self.assertEqual((solved_final.hp, solved_min), (135, 135))

    def test_shop_exchange_priority_handles_no_hp_shop_and_unknown_currency(self):
        shop = ShopIR(
            1, (0, 0, 0), "remote", "tokens", ("fixed",), -1,
            (ShopOption("attack", 10, attack=5),), remote=True,
        )
        analysis = SimpleNamespace(
            tower=SimpleNamespace(initial=SimpleNamespace()),
            shops=(shop,),
            best_hp_per_gold=0.0,
            best_hp_per_xp=0.0,
            best_hp_per_lp=0.0,
        )
        priority = static_solver._shop_exchange_priority(analysis)
        state = SimpleNamespace(hp=100, attack=10, defense=5, ward=0, keys=(0, 0, 0, 0))
        self.assertEqual(priority(SimpleNamespace(state=state), ()), 100 + 10 * 18.0 + 5 * 7.5)

    def test_goal_guard_cashout_and_key_cost_pricing(self):
        events = [
            EventIR(1, (1, 1, 0), "monster", (1000, 300, 100, 0, 0, 0, 1, 0), "guard"),
            EventIR(2, (1, 2, 0), "goal", False, "exit"),
            EventIR(3, (1, 0, 1), "monster", (1000, 300, 100, 0, 0, 0, 1, 0), "optional"),
        ]
        shop = ShopIR(
            1, (0, 0, 0), "remote", "gold", ("fixed",), -1,
            (
                ShopOption("hp", 50, hp=1000),
                ShopOption("ykey", 20, keys=((0, 1),)),
            ),
            remote=True,
        )
        tower = StaticTowerIR(
            name="guard_cashout", cells={(1, 0, 0), *(e.at for e in events)}, portals={},
            events=events, initial=IRState((1, 0, 0), 1000, 200, 100, 0, 0, 0, (0, 0, 0, 0), 0, gold=50),
            boss_at=events[1].at, exit_at=(-1, -1, -1), objective="reach_goal",
            shops=(shop,),
        )
        analysis = TowerAnalysis(tower)
        self.assertEqual(analysis.goal_guard_mask, 1 << 0)

        key_prio = static_solver._shop_exchange_priority(analysis, 1.6, 1.4, key_cost_scale=1.0)
        y_state = SimpleNamespace(hp=100, attack=0, defense=0, ward=0, keys=(1, 0, 0, 0))
        b_state = SimpleNamespace(hp=100, attack=0, defense=0, ward=0, keys=(0, 1, 0, 0))
        # hp_rate = 1000/50 = 20 HP/G, yellow key price 20 => 400 HP; blue stays 50.
        self.assertGreater(key_prio(SimpleNamespace(state=y_state), ()),
                           key_prio(SimpleNamespace(state=b_state), ()))

        sol, _ = static_solver.solve_tower(tower, seconds=2, width=40)
        self.assertIsNotNone(sol)
        final, counts, minimum = tower.verify_records(tower.unpack_route(sol))
        self.assertGreater(minimum, 0)
        self.assertEqual(final.at, tower.exit_at)
        self.assertEqual(counts["shop"], 1)

    def test_sparse_tables_match_dense_subtraction(self):
        values = [0] * 81
        values[1], values[32], values[33], values[80] = 0.1, 1e16, -1e16, 0.3
        total, tables = _chunk_tables(values)
        self.assertEqual([shift for shift, _ in tables], [0, 32, 80])
        rng = random.Random(42)
        masks = [0, (1 << 81) - 1, *(1 << i for i in range(81))]
        masks.extend(rng.getrandbits(87) for _ in range(200))
        for done in masks:
            expected = sum(values)
            for shift in range(0, len(values), 8):
                if not done >> shift:
                    break
                expected -= sum(v for i, v in enumerate(values[shift:shift + 8])
                                if done & (1 << (shift + i)))
            self.assertEqual(_remaining_sum(total, tables, done).hex(), expected.hex())

    def test_expand_shop_beam_emits_def_and_atk_breakpoint_macro_buys(self):
        # 1) DEF zero-damage breakpoint at k=6 (32 + 6*3 = 50), missing from {1,2,3,4,5,10}.
        m_solid = EventIR(1, (1, 1, 0), "monster", (100, 50, 10, 0, 0, False, 1, 1, 0), "solid_guard")
        shop_def = ShopIR(1, (0, 0, 0), "remote", "gold", ("fixed",), -1,
                          (ShopOption("def", 10, defense=3),), remote=True)
        tower_def = StaticTowerIR(
            "def_bp", {(1, 0, 0), (1, 1, 0)}, {}, [m_solid],
            IRState((1, 0, 0), 1000, 12, 32, 0, 0, 0, (0, 0, 0, 0), 0, gold=100),
            (1, 1, 0), (-1, -1, -1), use_ward=False, shops=(shop_def,),
        )
        a_def = TowerAnalysis(tower_def)
        vis0, rc0, blk0 = a_def.init_reach(0, tower_def.initial.at)
        out_def = static_solver._expand_shop_beam(
            tower_def, a_def, [(static_solver.Node(tower_def.initial), vis0, rc0, blk0, (0, 0, 0, 0))],
            20, static_solver._shop_exchange_priority(a_def), 0, None,
        )
        self.assertIn(50, {entry[0].state.defense for entry in out_def})

        # 2) ATK break-defense (e_def=22, hero=11 -> k=6 => 23) and half-turn (e_hp=150, e_def=10, hero=24 -> k=6 => 36).
        for e_val, init_atk, want_atk in (
            ((100, 10, 22, 0, 0, False, 1, 0, 0), 11, 23),
            ((150, 10, 10, 0, 0, False, 1, 0, 0), 24, 36),
        ):
            m_atk = EventIR(1, (1, 1, 0), "monster", e_val, "atk_guard")
            shop_atk = ShopIR(1, (0, 0, 0), "remote", "gold", ("fixed",), -1,
                              (ShopOption("atk", 10, attack=2),), remote=True)
            tower_atk = StaticTowerIR(
                "atk_bp", {(1, 0, 0), (1, 1, 0)}, {}, [m_atk],
                IRState((1, 0, 0), 1000, init_atk, 0, 0, 0, 0, (0, 0, 0, 0), 0, gold=100),
                (1, 1, 0), (-1, -1, -1), use_ward=False, shops=(shop_atk,),
            )
            a_atk = TowerAnalysis(tower_atk)
            vis, rc, blk = a_atk.init_reach(0, tower_atk.initial.at)
            out_atk = static_solver._expand_shop_beam(
                tower_atk, a_atk, [(static_solver.Node(tower_atk.initial), vis, rc, blk, (0, 0, 0, 0))],
                20, static_solver._shop_exchange_priority(a_atk), 0, None,
            )
            self.assertIn(want_atk, {entry[0].state.attack for entry in out_atk})

    def test_expand_node_stat_aware_shop_rescue_unbreakable_and_solid(self):
        # 1) Unbreakable unlocking monster rescued by ATK shop buys (with zero HP offers).
        shop_atk = ShopIR(1, (1, 0, 1), "atk_shop", "gold", ("fixed",), -1,
                          (ShopOption("atk", 10, attack=5), ShopOption("def", 10, defense=5)))
        ev_atk = [
            EventIR(1, (1, 1, 0), "monster", (20, 5, 19, 0, 0, False, 1, 0, 0), "wall_guard"),
            EventIR(2, (1, 2, 0), "goal", False, "exit"),
        ]
        ir_atk = StaticTowerIR(
            "rescue_unbrk", {(1, 0, 0), (1, 0, 1), (1, 1, 0), (1, 2, 0)}, {}, ev_atk,
            IRState((1, 0, 0), 100, 10, 5, 0, 0, 0, (0, 0, 0, 0), 0, gold=30),
            (1, 2, 0), (-1, -1, -1), use_ward=False, shops=(shop_atk,),
        )
        # 2) Lethal :8 solid unlocking monster rescued by DEF shop buys (+5 HP offer cannot save hero).
        shop_def = ShopIR(1, (1, 0, 1), "def_shop", "gold", ("fixed",), -1,
                          (ShopOption("hp", 10, hp=5), ShopOption("def", 10, defense=5)))
        ev_def = [
            EventIR(1, (1, 1, 0), "monster", (100, 40, 10, 0, 0, False, 1, 1, 0), "solid_boss"),
            EventIR(2, (1, 2, 0), "goal", False, "exit"),
        ]
        ir_def = StaticTowerIR(
            "rescue_solid", {(1, 0, 0), (1, 0, 1), (1, 1, 0), (1, 2, 0)}, {}, ev_def,
            IRState((1, 0, 0), 100, 20, 10, 0, 0, 0, (0, 0, 0, 0), 0, gold=60),
            (1, 2, 0), (-1, -1, -1), use_ward=False, shops=(shop_def,),
        )
        for tower, min_buys in ((ir_atk, 2), (ir_def, 6)):
            with self.subTest(tower=tower.name):
                sol, _ = static_solver.solve_tower(tower, seconds=2.0, width=40)
                self.assertIsNotNone(sol)
                fin, cnt, minimum = tower.verify_records(tower.unpack_route(sol))
                self.assertEqual(fin.at, tower.exit_at)
                self.assertGreater(minimum, 0)
                self.assertGreaterEqual(cnt["shop"], min_buys)

    def test_reversible_component_step_reach_matches_init_reach(self):
        # 1) Adjacent-landing bidirectional RMXP stairs (portals[dst] != src) still detect is_symmetric=True.
        cells_stairs = {(1, 0, 0), (1, 1, 0), (1, 2, 0), (2, 0, 0), (2, 1, 0), (2, 2, 0)}
        portals_stairs = {(1, 2, 0): (2, 1, 0), (2, 0, 0): (1, 1, 0)}
        ev_stairs = [
            EventIR(1, (1, 1, 0), "monster", (10, 1, 0, 0, 0, False, 1, 0, 0), "m1"),
            EventIR(2, (2, 2, 0), "goal", False, "exit"),
        ]
        ir_stairs = StaticTowerIR(
            "stairs_sym", cells_stairs, portals_stairs, ev_stairs,
            IRState((1, 0, 0), 100, 10, 5, 0, 0, 0, (0, 0, 0, 0), 0),
            (2, 2, 0), (-1, -1, -1), use_ward=False,
        )
        a_stairs = TowerAnalysis(ir_stairs)
        self.assertTrue(a_stairs.is_symmetric)
        self.assertEqual(a_stairs._asym_src_mask, 0)
        vis, rc, blk = a_stairs.init_reach(0, ir_stairs.initial.at)
        nxt = ir_stairs.resolve(ir_stairs.initial, 0, a_stairs.pick_origin(vis, 0))
        self.assertEqual(
            a_stairs.step_reach(nxt.done, nxt.at, vis, rc, blk, 0),
            a_stairs.init_reach(nxt.done, nxt.at),
        )

        # 2) One late one-way portal keeps _step_reach_inc incremental beforehand, then falls back cleanly.
        cells_ow = {(1, 0, 0), (1, 1, 0), (1, 2, 0), (1, 3, 0), (2, 0, 0), (2, 1, 0)}
        ev_ow = [
            EventIR(1, (1, 1, 0), "monster", (10, 1, 0, 0, 0, False, 1, 0, 0), "m1"),
            EventIR(2, (1, 2, 0), "monster", (10, 1, 0, 0, 0, False, 1, 0, 0), "m2"),
            EventIR(3, (2, 1, 0), "goal", False, "exit"),
        ]
        ir_ow = StaticTowerIR(
            "late_oneway", cells_ow, {(1, 3, 0): (2, 0, 0)}, ev_ow,
            IRState((1, 0, 0), 100, 10, 5, 0, 0, 0, (0, 0, 0, 0), 0),
            (2, 1, 0), (-1, -1, -1), use_ward=False,
        )
        a_ow = TowerAnalysis(ir_ow)
        self.assertFalse(a_ow.is_symmetric)
        self.assertNotEqual(a_ow._asym_src_mask, 0)
        v, r, b = a_ow.init_reach(0, ir_ow.initial.at)
        self.assertEqual(v & a_ow._asym_src_mask, 0)
        s1 = ir_ow.resolve(ir_ow.initial, 0, a_ow.pick_origin(v, 0))
        step1 = a_ow._step_reach_inc(s1.done, s1.at, v, r, b, 0)
        self.assertEqual(step1, a_ow.init_reach(s1.done, s1.at))
        v, r, b = step1
        s2 = ir_ow.resolve(s1, 1, a_ow.pick_origin(v, 1))
        step2 = a_ow._step_reach_inc(s2.done, s2.at, v, r, b, 1)
        self.assertEqual(step2, a_ow.init_reach(s2.done, s2.at))
        self.assertTrue(step2[0] & a_ow._asym_src_mask)
        # Subsequent jump to floor 2 shrinks visited region via init_reach fallback.
        step3 = a_ow._step_reach_inc(s2.done, (2, 0, 0), *step2, 1)
        self.assertEqual(step3, a_ow.init_reach(s2.done, (2, 0, 0)))

    def test_return_to_start_oneway_portal_stays_symmetric(self):
        cells = {
            (1, 0, 0), (1, 1, 0), (1, 2, 0),
            (2, 0, 0), (2, 1, 0), (2, 2, 0), (2, 3, 0), (2, 2, 1),
        }
        portals = {
            (1, 2, 0): (2, 1, 0),
            (2, 0, 0): (1, 1, 0),
            (2, 3, 0): (1, 0, 0),
        }
        events = [
            EventIR(1, (2, 2, 0), "monster", (10, 1, 0, 0, 0, False, 1, 0, 0), "m1"),
            EventIR(2, (2, 2, 1), "goal", False, "exit"),
        ]
        ir = StaticTowerIR(
            "ret_start_sym", cells, portals, events,
            IRState((1, 0, 0), 100, 10, 5, 0, 0, 0, (0, 0, 0, 0), 0),
            (2, 2, 1), (-1, -1, -1), use_ward=False,
        )
        analysis = TowerAnalysis(ir)
        self.assertTrue(analysis.is_symmetric)
        self.assertEqual(analysis._asym_src_mask, 0)
        vis, rc, blk = analysis.init_reach(0, ir.initial.at)
        s1 = ir.resolve(ir.initial, 0, analysis.pick_origin(vis, 0))
        self.assertEqual(
            analysis.step_reach(s1.done, s1.at, vis, rc, blk, 0),
            analysis.init_reach(s1.done, s1.at),
        )

    def test_shop_exchange_priority_values_xp_bundle_when_gold_hp_exists(self):
        gold_shop = ShopIR(
            1, (1, 0, 1), "gold_shop", "gold", ("fixed",), -1,
            (
                ShopOption("hp", 30, hp=600),
                ShopOption("atk", 30, attack=4),
                ShopOption("def", 30, defense=4),
            ),
        )
        xp_shop = ShopIR(
            2, (1, 0, 2), "xp_shop", "xp", ("fixed",), -1,
            (ShopOption("bundle", 120, hp=600, attack=6, defense=6),),
        )
        events = [EventIR(1, (1, 1, 0), "goal", False, "exit")]
        ir = StaticTowerIR(
            "xp_bundle", {(1, 0, 0), (1, 0, 1), (1, 0, 2), (1, 1, 0)}, {}, events,
            IRState((1, 0, 0), 1000, 10, 10, 0, 0, 0, (0, 0, 0, 0), 0),
            (1, 1, 0), (-1, -1, -1), use_ward=False, shops=(gold_shop, xp_shop),
        )
        analysis = TowerAnalysis(ir)
        prio = static_solver._shop_exchange_priority(analysis)
        s_low = SimpleNamespace(hp=1000, attack=10, defense=10, ward=0, keys=(0, 0, 0, 0), gold=0, xp=0, lp=0)
        s_xp = SimpleNamespace(hp=1000, attack=10, defense=10, ward=0, keys=(0, 0, 0, 0), gold=0, xp=120, lp=0)
        self.assertGreater(prio(SimpleNamespace(state=s_xp), ()), prio(SimpleNamespace(state=s_low), ()))

    def test_collect_free_collects_items_before_evaluating_monsters(self):
        events = [
            EventIR(1, (1, 0, 1), "monster", (30, 15, 10, 0, 0, False, 1, 0, 0), "m_guard"),
            EventIR(2, (1, 1, 0), "stat", (2, 1), "atk1"),
            EventIR(3, (1, 2, 0), "stat", (2, 1), "atk2"),
            EventIR(4, (1, 0, 2), "goal", False, "exit"),
        ]
        ir = StaticTowerIR(
            "item_first_collect",
            {(1, 0, 0), (1, 0, 1), (1, 0, 2), (1, 1, 0), (1, 2, 0)},
            {}, events,
            IRState((1, 0, 0), 100, 10, 10, 0, 0, 0, (0, 0, 0, 0), 0),
            (1, 0, 2), (-1, -1, -1), use_ward=False,
        )
        analysis = TowerAnalysis(ir)
        orig_battle_loss = ir.battle_loss
        calls = 0

        def counting_battle_loss(*args, **kwargs):
            nonlocal calls
            calls += 1
            return orig_battle_loss(*args, **kwargs)

        ir.battle_loss = counting_battle_loss
        vis, rc, blk = analysis.init_reach(0, ir.initial.at)
        res, _, _, _ = static_solver.collect_free(ir, analysis, static_solver.Node(ir.initial), vis, rc, blk)
        self.assertEqual(res.state.attack, 12)
        self.assertEqual(calls, 1)

    def test_toll_aware_shop_sig_preserves_toll_saving_branch(self):
        shop = ShopIR(
            1, (1, 0, 1), "gold_shop", "gold", ("fixed",), -1,
            (
                ShopOption("atk", 10, attack=1),
                ShopOption("hp", 50, hp=50),
            ),
        )
        events = [
            EventIR(1, (1, 1, 0), "toll", 100, "toll_100"),
            EventIR(2, (1, 2, 0), "goal", False, "exit"),
        ]
        ir = StaticTowerIR(
            "toll_sig",
            {(1, 0, 0), (1, 0, 1), (1, 1, 0), (1, 2, 0)},
            {}, events,
            IRState((1, 0, 0), 100, 10, 5, 0, 0, 0, (0, 0, 0, 0), 0, gold=100),
            (1, 2, 0), (-1, -1, -1), use_ward=False, shops=(shop,),
        )
        analysis = TowerAnalysis(ir)
        prio = static_solver._shop_exchange_priority(analysis, atk_mult=2.0, def_mult=1.0, key_cost_scale=0.0)
        sol, _, _ = static_solver.bucketed_beam_search(
            ir, analysis, 3, frozenset(), prio,
        )
        self.assertIsNotNone(sol)
        records = ir.unpack_route(sol)
        fin, _, minimum = ir.verify_records(records)
        self.assertEqual(fin.at, ir.exit_at)
        self.assertGreater(minimum, 0)
        self.assertEqual(fin.gold, 0)
        self.assertTrue(any(r["类别"] == "toll" for r in records))

    def test_dynamic_cycle_closure_skips_init_reach_once_return_path_unblocked(self):
        cells = {
            (1, 0, 0), (1, 1, 0), (1, 2, 0), (1, 3, 0),
            (2, 0, 0), (2, 1, 0), (2, 2, 0), (2, 3, 0), (2, 4, 0),
            (2, 3, 1), (2, 3, 2),
        }
        portals = {
            (1, 3, 0): (2, 1, 0),
            (2, 0, 0): (1, 2, 0),
            (2, 4, 0): (1, 2, 0),
        }
        events = [
            EventIR(1, (1, 1, 0), "stat", (2, 1), "gem0"),
            EventIR(2, (2, 2, 0), "monster", (10, 1, 0, 0, 0, False, 1, 0, 0), "m1"),
            EventIR(3, (2, 3, 1), "monster", (10, 1, 0, 0, 0, False, 1, 0, 0), "m2"),
            EventIR(4, (2, 3, 2), "goal", False, "exit"),
        ]
        ir = StaticTowerIR(
            "dyn_cycle_closure", cells, portals, events,
            IRState((1, 0, 0), 100, 10, 5, 0, 0, 0, (0, 0, 0, 0), 0),
            (2, 3, 2), (-1, -1, -1), use_ward=False,
        )
        analysis = TowerAnalysis(ir)
        self.assertFalse(analysis.is_symmetric)
        self.assertNotEqual(analysis._asym_src_mask, 0)
        self.assertTrue(any(req > 0 for _, req in analysis._asym_reqs))

        fallbacks = 0
        orig_cached = analysis._cached_directed_reach

        def counting_fallback(*args):
            nonlocal fallbacks
            fallbacks += 1
            return orig_cached(*args)

        analysis._cached_directed_reach = counting_fallback

        v, r, b = analysis.init_reach(0, ir.initial.at)
        s1 = ir.resolve(ir.initial, 0, analysis.pick_origin(v, 0))
        v, r, b = analysis._step_reach_inc(s1.done, s1.at, v, r, b, 0)
        s2 = ir.resolve(s1, 1, analysis.pick_origin(v, 1))
        v, r, b = analysis._step_reach_inc(s2.done, s2.at, v, r, b, 1)
        self.assertTrue(v & analysis._asym_src_mask)
        self.assertEqual((v, r, b), analysis.init_reach(s2.done, s2.at))

        fallbacks = 0
        s3 = ir.resolve(s2, 2, analysis.pick_origin(v, 2))
        step3 = analysis._step_reach_inc(s3.done, s3.at, v, r, b, 2)
        self.assertEqual(fallbacks, 0)
        self.assertEqual(step3, analysis.init_reach(s3.done, s3.at))

    def test_key_shop_only_priority_scales_keys_and_gold_from_prices(self):
        y_shop = ShopIR(
            1, (1, 0, 1), "y_shop", "gold", ("fixed",), -1,
            (ShopOption("ykey", 10, keys=((0, 1),)),),
        )
        r_shop = ShopIR(
            2, (1, 0, 2), "r_shop", "gold", ("fixed",), -1,
            (ShopOption("rkey", 100, keys=((2, 1),)),),
        )
        events = [EventIR(1, (1, 1, 0), "goal", False, "exit")]
        ir = StaticTowerIR(
            "key_only_shop", {(1, 0, 0), (1, 0, 1), (1, 0, 2), (1, 1, 0)}, {}, events,
            IRState((1, 0, 0), 1000, 10, 10, 0, 0, 0, (0, 0, 0, 0), 0),
            (1, 1, 0), (-1, -1, -1), use_ward=False, shops=(y_shop, r_shop),
        )
        analysis = TowerAnalysis(ir)
        prio = static_solver._shop_exchange_priority(analysis, 1.6, 1.4, key_cost_scale=1.0)
        base = SimpleNamespace(hp=1000, attack=10, defense=10, ward=0, keys=(0, 0, 0, 0), gold=0, xp=0, lp=0)
        gold_10 = SimpleNamespace(hp=1000, attack=10, defense=10, ward=0, keys=(0, 0, 0, 0), gold=10, xp=0, lp=0)
        y_key = SimpleNamespace(hp=1000, attack=10, defense=10, ward=0, keys=(1, 0, 0, 0), gold=0, xp=0, lp=0)
        r_key = SimpleNamespace(hp=1000, attack=10, defense=10, ward=0, keys=(0, 0, 1, 0), gold=0, xp=0, lp=0)
        s_base = prio(SimpleNamespace(state=base), ())
        s_gold = prio(SimpleNamespace(state=gold_10), ())
        s_y = prio(SimpleNamespace(state=y_key), ())
        s_r = prio(SimpleNamespace(state=r_key), ())
        self.assertGreater(s_gold, s_base)
        self.assertAlmostEqual(s_r - s_base, 10.0 * (s_y - s_base))

    def test_keys_feasible_matches_keys_spare(self):
        shop = ShopIR(1, (1, 0, 1), "kshop", "gold", ("fixed",), -1, (ShopOption("bkey", 50, keys=((1, 1),)),))
        events = [
            EventIR(1, (1, 1, 0), "door", 0, "ydoor"),
            EventIR(2, (1, 2, 0), "door", 1, "bdoor"),
            EventIR(3, (1, 3, 0), "goal", False, "exit"),
        ]
        ir = StaticTowerIR(
            "keys_feasible_eq",
            {(1, 0, 0), (1, 0, 1), (1, 1, 0), (1, 2, 0), (1, 3, 0)},
            {}, events,
            IRState((1, 0, 0), 100, 10, 10, 0, 0, 0, (1, 0, 0, 0), 0),
            (1, 3, 0), (-1, -1, -1), use_ward=False, shops=(shop,),
        )
        analysis = TowerAnalysis(ir)
        for yk, bk in ((1, 0), (0, 0), (0, 1), (1, 1)):
            st = replace(ir.initial, keys=(yk, bk, 0, 0))
            self.assertEqual(analysis.keys_feasible(st), analysis.keys_spare(st) is not None)

    def test_unbuyable_scarce_key_valuation_conserves_keys_and_solves(self):
        shop = ShopIR(
            1, (1, -1, 0), "gold_shop", "gold", ("fixed",), -1,
            (
                ShopOption("hp", 30, hp=600),
                ShopOption("atk", 30, attack=4),
            ),
        )
        events = [
            EventIR(1, (1, 0, 1), "door", 0, "opt_ydoor"),
            EventIR(2, (1, 0, 2), "stat", (2, 1), "small_gem"),
            EventIR(3, (1, 1, 0), "door", 0, "mand_ydoor"),
            EventIR(4, (1, 2, 0), "goal", False, "exit"),
        ]
        ir = StaticTowerIR(
            "scarce_unbuyable_key",
            {(1, -1, 0), (1, 0, 0), (1, 0, 1), (1, 0, 2), (1, 1, 0), (1, 2, 0)},
            {}, events,
            IRState((1, 0, 0), 100, 10, 10, 0, 0, 0, (1, 0, 0, 0), 0),
            (1, 2, 0), (-1, -1, -1), use_ward=False, shops=(shop,),
        )
        analysis = TowerAnalysis(ir)
        self.assertEqual(analysis.unbuyable_scarce_keys, (0,))
        prio = static_solver._shop_exchange_priority(analysis, 1.6, 1.4, key_cost_scale=15.0)
        keep = replace(ir.initial, keys=(1, 0, 0, 0), attack=10)
        wasted = replace(ir.initial, keys=(0, 0, 0, 0), attack=11)
        self.assertGreater(prio(static_solver.Node(keep), ()), prio(static_solver.Node(wasted), ()))
        sol, _, _ = static_solver.bucketed_beam_search(
            ir, analysis, 1, frozenset(analysis.door_indices), prio,
        )
        self.assertIsNotNone(sol)
        fin, _, minimum = ir.verify_records(ir.unpack_route(sol))
        self.assertEqual(fin.at, ir.exit_at)
        self.assertGreater(minimum, 0)

    def test_escalating_shop_live_gold_rate_prevents_hoarding(self):
        shop = ShopIR(
            1, (0, 0, 0), "esc_shop", "gold", ("linear", 20, 1), 0,
            (ShopOption("atk", None, attack=1), ShopOption("hp", None, hp=200)),
            remote=True,
        )
        events = [
            EventIR(1, (1, 1, 0), "monster", (200, 10, 5, 0, 0, 0, 1, 0), "guard"),
            EventIR(2, (1, 2, 0), "goal", False, "exit"),
        ]
        ir = StaticTowerIR(
            "esc_live_rate",
            {(1, 0, 0), (1, 1, 0), (1, 2, 0)},
            {}, events,
            IRState((1, 0, 0), 500, 5, 10, 0, 0, 0, (0, 0, 0, 0), 0, gold=35, shop_counts=(0,)),
            (1, 2, 0), (-1, -1, -1), use_ward=False, shops=(shop,),
        )
        analysis = TowerAnalysis(ir)
        prio = static_solver._shop_exchange_priority(analysis, 1.6, 1.4, key_cost_scale=0.0)
        hoard = replace(ir.initial, gold=35, attack=5, shop_counts=(15,))
        bought = replace(ir.initial, gold=0, attack=6, shop_counts=(16,))
        self.assertGreater(prio(static_solver.Node(bought), ()), prio(static_solver.Node(hoard), ()))

    def test_allow_hp_buys_crosses_lethal_gatekeeper_with_side_doors(self):
        shop = ShopIR(
            1, (0, 0, 0), "hp_shop", "gold", ("fixed",), -1,
            (ShopOption("atk", 25, attack=1), ShopOption("hp", 25, hp=200)),
            remote=True,
        )
        events = [
            EventIR(1, (1, 0, 1), "door", 0, "opt_door"),
            EventIR(2, (1, 0, 2), "monster", (100, 10, 0, 0, 0, 0, 1, 0), "opt_drain"),
            EventIR(3, (1, 0, 3), "stat", (2, 1), "opt_reward"),
            EventIR(4, (1, 1, 0), "monster", (150, 20, 0, 0, 0, 0, 1, 0), "lethal_guard"),
            EventIR(5, (1, 3, 0), "monster", (10, 10, 0, 0, 0, 0, 1, 0), "weak_guard"),
            EventIR(6, (1, 4, 0), "goal", False, "exit"),
        ]
        ir = StaticTowerIR(
            "hp_buy_side_door",
            {(1, 0, 0), (1, 0, 1), (1, 0, 2), (1, 0, 3), (1, 1, 0), (1, 2, 0), (1, 3, 0), (1, 4, 0)},
            {}, events,
            IRState((1, 0, 0), 100, 10, 0, 0, 0, 0, (1, 0, 0, 0), 0, gold=25),
            (1, 4, 0), (-1, -1, -1), use_ward=False, shops=(shop,),
        )
        analysis = TowerAnalysis(ir)
        prio = static_solver._shop_exchange_priority(analysis, 2.0, 0.5, key_cost_scale=0.0)
        sol_no, _, _ = static_solver.bucketed_beam_search(
            ir, analysis, 4, frozenset(analysis.door_indices), prio, allow_hp_buys=False,
        )
        self.assertIsNone(sol_no)
        sol_yes, _, _ = static_solver.bucketed_beam_search(
            ir, analysis, 4, frozenset(analysis.door_indices), prio, allow_hp_buys=True,
        )
        self.assertIsNotNone(sol_yes)
        fin, _, minimum = ir.verify_records(ir.unpack_route(sol_yes), require_economy=True)
        self.assertEqual(fin.at, ir.exit_at)
        self.assertGreater(minimum, 0)

    def test_choke_point_deferral_and_goal_distance_table(self):
        shop = ShopIR(
            1, (0, 0, 0), "shop", "gold", ("fixed",), -1,
            (ShopOption("atk", 20, attack=5), ShopOption("hp", 20, hp=200)),
            remote=True,
        )
        events = [
            EventIR(1, (1, 0, 1), "hp", 250, "side_potion"),
            EventIR(2, (1, 0, 2), "stat", (2, 10), "side_sword"),
            EventIR(3, (1, 1, 0), "monster", (200, 30, 0, 0, 0, 0, 1, 0), "choke_guard"),
            EventIR(4, (1, 2, 0), "monster", (120, 20, 0, 0, 0, 0, 1, 0), "boss"),
        ]
        ir = StaticTowerIR(
            "choke_deferral_test",
            {(1, 0, 0), (1, 0, 1), (1, 0, 2), (1, 1, 0), (1, 2, 0)},
            {}, events,
            IRState((1, 0, 0), 120, 10, 0, 0, 0, 0, (0, 0, 0, 0), 0, gold=20),
            (1, 2, 0), (-1, -1, -1), use_ward=False, shops=(shop,),
        )
        analysis = TowerAnalysis(ir)
        dist_tiers, d0, max_d = analysis.goal_distance_table()
        self.assertTrue(dist_tiers)
        self.assertGreaterEqual(d0, 1)
        self.assertLessEqual(d0, max_d)
        # Simulated near-route that hits the choke guard with >= 150 HP bleed:
        near = static_solver.Node(
            replace(ir.initial, at=(1, 1, 0), hp=10, done=1 << 2),
            static_solver.Node(replace(ir.initial, hp=210)),
            2,
        )
        m_spike, max_loss, _ = static_solver._find_bleed_spike(ir, near)
        self.assertEqual(m_spike, 2)
        self.assertGreaterEqual(max_loss, 150)
        sol, _, _ = static_solver._choke_point_deferral_search(
            ir, analysis, near, frozenset(analysis.door_indices),
            static_solver.perf_counter() + 5.0, width=10,
        )
        self.assertIsNotNone(sol)
        fin, _, minimum = ir.verify_records(ir.unpack_route(sol), require_economy=True)
        self.assertEqual(fin.at, ir.exit_at)
        self.assertGreater(minimum, 0)

    def test_smooth_stat_priority_solves_unbreakable_boss_reach_goal(self):
        # Boss has defense 14 > hero initial attack 10; requires picking balanced ATK+DEF gems.
        events = [
            EventIR(1, (1, 1, 0), "stat", (2, 10), "atk_gem_1"),
            EventIR(2, (1, 2, 0), "stat", (3, 6), "def_gem_1"),
            EventIR(3, (1, 0, 1), "monster", (120, 24, 4, 0, 0, 0, 1, 0), "opt_guard"),
            EventIR(4, (1, 0, 2), "hp", 20, "opt_potion"),
            EventIR(5, (1, 3, 0), "monster", (220, 18, 14, 0, 0, 0, 1, 0), "boss_gate"),
            EventIR(6, (1, 4, 0), "goal", False, "exit"),
        ]
        ir = StaticTowerIR(
            "unbreakable_boss_reach",
            {(1, 0, 0), *(e.at for e in events)},
            {}, events,
            IRState((1, 0, 0), 300, 10, 6, 0, 0, 0, (0, 0, 0, 0), 0),
            events[5].at, (-1, -1, -1), objective="reach_goal", use_ward=False,
        )
        analysis = TowerAnalysis(ir)
        prio = static_solver._smooth_stat_priority(analysis, atk_mult=0.9, def_mult=1.1)
        sol, _, _ = static_solver.bucketed_beam_search(
            ir, analysis, 16, frozenset(), prio,
        )
        self.assertIsNotNone(sol)
        fin, _, minimum = ir.verify_records(ir.unpack_route(sol))
        self.assertEqual(fin.at, ir.exit_at)
        self.assertGreater(minimum, 0)

    def test_shop_exchange_priority_gold_mult_conserves_keys(self):
        shop = ShopIR(
            1, (0, 0, 0), "shop", "gold", ("fixed",), -1,
            (
                ShopOption("atk+2", 30, attack=2),
                ShopOption("hp+200", 30, hp=200),
                ShopOption("yk", 30, keys=((0, 1),)),
            ),
            remote=True,
        )
        events = [
            EventIR(1, (1, 1, 0), "door", 0, "yellow_door_1"),
            EventIR(2, (1, 2, 0), "door", 0, "yellow_door_2"),
            EventIR(3, (1, 3, 0), "monster", (60, 20, 8, 0, 0, 0, 1, 0), "boss"),
            EventIR(4, (1, 4, 0), "goal", False, "exit"),
        ]
        ir = StaticTowerIR(
            "buyable_key_gold_mult",
            {(1, 0, 0), *(e.at for e in events)},
            {}, events,
            IRState((1, 0, 0), 100, 10, 10, 0, 0, 0, (1, 0, 0, 0), 0, gold=60),
            events[3].at, (-1, -1, -1), objective="reach_goal", use_ward=False, shops=(shop,),
        )
        analysis = TowerAnalysis(ir)
        prio = static_solver._shop_exchange_priority(
            analysis, atk_mult=1.2, def_mult=1.3, key_cost_scale=5.0, gold_mult=2.0,
        )
        sol, _, _ = static_solver.bucketed_beam_search(
            ir, analysis, 12, frozenset(analysis.door_indices), prio,
        )
        self.assertIsNotNone(sol)
        fin, counts, minimum = ir.verify_records(ir.unpack_route(sol), require_economy=True)
        self.assertEqual(fin.at, ir.exit_at)
        self.assertGreaterEqual(counts["shop"], 1)
        self.assertGreater(minimum, 0)

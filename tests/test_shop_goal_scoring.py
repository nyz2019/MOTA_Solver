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

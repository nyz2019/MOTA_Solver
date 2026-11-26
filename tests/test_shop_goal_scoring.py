from dataclasses import replace
import random
from types import SimpleNamespace
import unittest

from mota.ir import EventIR, IRState, ShopIR, ShopOption, StaticTowerIR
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

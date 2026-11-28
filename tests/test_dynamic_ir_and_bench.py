import unittest

from mota.bench import build_dynamic_benchmark_cases, render_markdown, run_mota_bench
from mota.dynamic_ir import (
    ActiveItemSpec,
    DynamicEvent,
    DynamicState,
    DynamicTower,
    solve_dynamic_tower,
)


class DynamicIRTests(unittest.TestCase):
    def test_switch_aura_doublehp_and_bloodpool_skills_solve_and_verify(self):
        for tower in build_dynamic_benchmark_cases():
            with self.subTest(tower=tower.name):
                sol, actions = solve_dynamic_tower(tower, seconds=3.0, width=200)
                self.assertIsNotNone(sol)
                final, lowest = tower.verify_actions(actions)
                self.assertEqual(final.hp, sol.state.hp)
                self.assertGreater(lowest, 0)

    def test_mirror_jump_active_item_reaches_isolated_goal_room(self):
        # Two disconnected rooms on a 5x5 floor: (0,0) and its mirror (4,4)
        cells = {(1, 0, 0), (1, 1, 0), (1, 4, 4), (1, 3, 4)}
        events = [
            DynamicEvent(1, (1, 1, 0), "item", (0, 1), "镜面跃迁仪"),
            DynamicEvent(2, (1, 3, 4), "goal", None, "镜面彼岸"),
        ]
        tower = DynamicTower(
            name="mirror_jump_case",
            cells=cells,
            events=events,
            initial=DynamicState(at=(1, 0, 0), hp=100, attack=10, defense=5, items=(0,)),
            goal_at=(1, 3, 4),
            item_specs=(ActiveItemSpec("镜面跃迁仪", "mirror_jump"),),
            floor_bounds={1: (4, 4)},
        )
        # Note: picking item moves hero to (1,1,0); mirror of (1,1,0) is (1,3,4) which is blocked by goal,
        # so hero must mirror-jump from (1,0,0) -> (1,4,4) or we test mirror from (1,1,0) -> (1,3,4) walkable!
        # Let's place item at (1,0,0)'s neighbor (1,1,0) and add (1,3,4) as walkable with goal at (1,4,4):
        events2 = [
            DynamicEvent(1, (1, 1, 0), "item", (0, 1), "镜面跃迁仪"),
            DynamicEvent(2, (1, 4, 4), "goal", None, "镜面彼岸"),
        ]
        tower2 = DynamicTower(
            name="mirror_jump_case",
            cells=cells,
            events=events2,
            initial=DynamicState(at=(1, 0, 0), hp=100, attack=10, defense=5, items=(0,)),
            goal_at=(1, 4, 4),
            item_specs=(ActiveItemSpec("镜面跃迁仪", "mirror_jump"),),
            floor_bounds={1: (4, 4)},
        )
        sol, actions = solve_dynamic_tower(tower2, seconds=2.0, width=100)
        self.assertIsNotNone(sol)
        self.assertIn(("item", 0), actions)
        final, lowest = tower2.verify_actions(actions)
        self.assertEqual(final.hp, 100)
        self.assertEqual(lowest, 100)


class MotaBenchTests(unittest.TestCase):
    def test_mota_bench_runs_dynamic_and_pcg_suites_and_renders_markdown(self):
        report = run_mota_bench(suites=("dynamic", "pcg"), seconds=3.0, width=200)
        self.assertEqual(report["summary"]["cases"], 5)
        self.assertEqual(report["summary"]["verified"], 5)
        md = render_markdown(report)
        self.assertIn("MOTA-Bench 标准化评测报告", md)
        self.assertIn("5 / 5", md)


if __name__ == "__main__":
    unittest.main()

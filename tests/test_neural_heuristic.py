from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from mota.datasets.pcg import generate_synthetic_dataset, generate_tower
from mota.dynamic_ir import (
    ActiveItemSpec,
    DynamicEvent,
    DynamicState,
    DynamicTower,
    solve_dynamic_tower,
)
from mota.neural_heuristic import LearnedValueHeuristic
from mota.static_solver import TowerAnalysis, bucketed_beam_search


class LearnedHeuristicTests(unittest.TestCase):
    def test_train_save_load_and_guide_beam_search(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_path = root / "synthetic.jsonl"
            model_path = root / "value_model.json"

            records = generate_synthetic_dataset(
                data_path, count=3, seed_start=100, floors=2, seconds=4.0, width=200,
            )
            self.assertEqual(len(records), 3)

            model = LearnedValueHeuristic()
            stats = model.fit_from_jsonl([data_path], ridge=1.0)
            self.assertGreater(stats["samples"], 10)
            model.save(model_path)

            loaded = LearnedValueHeuristic.load(model_path)
            tower = generate_tower(110, floors=2, theme="breakpoint")
            analysis = TowerAnalysis(tower)
            sol, _, _ = bucketed_beam_search(
                tower,
                analysis,
                width=200,
                allowed_doors=frozenset(analysis.door_indices),
                priority_fn=loaded,
            )
            self.assertIsNotNone(sol)
            route = tower.unpack_route(sol)
            final, _, lowest = tower.verify_records(route, require_economy=True)
            self.assertGreater(final.hp, 0)
            self.assertGreater(lowest, 0)


class StarTowerDynamicParityTests(unittest.TestCase):
    def test_reusable_compass_and_nonlethal_aura_clamping(self):
        # Floor 1: start (1,0,0) -> stair (1,2,0) -> Floor 2 (2,0,0) -> pick compass (2,1,0)
        # Floor 2 has NO return stair; hero must use reusable compass to warp back to Floor 1 (1,0,0),
        # cross non-lethal scorching aura (damage 500 clamped to 1 HP!) and open switch/goal!
        cells = {
            (1, 0, 0), (1, 1, 0), (1, 2, 0), (1, 0, 1), (1, 0, 2),
            (2, 0, 0), (2, 1, 0),
        }
        events = [
            DynamicEvent(1, (2, 1, 0), "item", (0, 1), "星界罗盘"),
            DynamicEvent(2, (1, 0, 2), "goal", None, "灼域终点"),
        ]
        tower = DynamicTower(
            name="compass_nonlethal_aura",
            cells=cells,
            events=events,
            initial=DynamicState(at=(1, 0, 0), hp=50, attack=10, defense=5, items=(0,)),
            goal_at=(1, 0, 2),
            portals={(1, 2, 0): (2, 0, 0)},  # one-way up-stair
            aura_zones={(1, 0, 1): 500},  # exceeds 50 HP, clamps to 1 HP when aura_nonlethal=True
            aura_nonlethal=True,
            item_specs=(ActiveItemSpec("星界罗盘", "compass", consumable=False),),
            floor_entries={1: (1, 0, 0), 2: (2, 0, 0)},
        )
        # Direct path to goal through aura works with 1 HP remaining
        sol, actions = solve_dynamic_tower(tower, seconds=2.0, width=100)
        self.assertIsNotNone(sol)
        final, lowest = tower.verify_actions(actions)
        self.assertEqual(final.hp, 1)
        self.assertEqual(lowest, 1)

        # Also test explicit compass warp from Floor 2 back to Floor 1 (reusable item stock stays 1)
        s_f2 = DynamicState(at=(2, 1, 0), hp=50, attack=10, defense=5, items=(1,), visited_floors=(1 << 1) | (1 << 2))
        warped = tower.resolve_active_item(s_f2, 0, target_floor=1)
        self.assertIsNotNone(warped)
        self.assertEqual(warped.at, (1, 0, 0))
        self.assertEqual(warped.items, (1,))  # non-consumable!


if __name__ == "__main__":
    unittest.main()

from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from mota.datasets.gaodebuchou import load_tower
from mota.ir import UnsupportedTowerError
from mota.static_solver import solve_tower


class GaoDeBuChouAdapterTests(unittest.TestCase):
    def fixture(self, unknown_tile=None):
        floors = [[[1] * 15 for _ in range(15)] for _ in range(3)]
        floors[0][14][7:10] = [0, 5, 2]
        floors[0][13][7] = 10
        floors[1][14][9:12] = [3, 6, 2]
        floors[2][14][11:14] = [3, 15, 9]
        if unknown_tile is not None:
            floors[0][0][0] = unknown_tile
        monsters = ", ".join(
            f'{{"img": image{index}, "hp": 3, "atk": 7, "def": 0, "money": 1}}'
            for index in range(6)
        )
        return (
            'raise RuntimeError("source must never run")\n'
            + "".join(f"STOREY{i} = {rows!r}\n" for i, rows in enumerate(floors, 1))
            + f"MONSTERS = [{monsters}]\n"
        )

    def load(self, unknown_tile=None):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "MagicTower.py"
            path.write_text(self.fixture(unknown_tile), encoding="utf-8")
            return load_tower(path)

    def test_source_reads_without_execution_and_moves_on_pickup(self):
        tower = self.load()
        first_key = tower.event_at[(1, 8, 14)]
        state = tower.resolve(tower.initial, first_key, (1, 7, 14))
        self.assertEqual(state.at, (1, 8, 14))
        self.assertEqual(state.keys, (1,))
        self.assertEqual(tower.portals[(1, 9, 14)], (2, 9, 14))
        self.assertEqual(tower.portals[(2, 9, 14)], (1, 9, 14))

    def test_mage_damage_ignores_defense_and_shop_spends_gold(self):
        tower = self.load()
        mage = tower.events[tower.event_at[(3, 12, 14)]]
        self.assertEqual(tower.battle_loss(mage.value, 2, 100, 0), 10)
        state = replace(tower.initial, gold=10)
        state = tower.resolve_shop(state, 0, 2, state.at)
        self.assertEqual((state.hp, state.defense, state.gold), (50, 1, 0))
        self.assertIsNone(tower.resolve_shop(state, 0, 2, state.at))

    def test_solver_can_replay_key_door_stairs_and_goal(self):
        tower = self.load()
        solution, _ = solve_tower(tower, seconds=2, width=30)
        self.assertIsNotNone(solution)
        records = tower.unpack_route(solution)
        final, counts, minimum = tower.verify_records(records)
        self.assertEqual([record["类别"] for record in records], ["key", "door", "monster", "goal"])
        self.assertEqual((final.hp, final.keys, final.gold, minimum), (40, (0,), 1, 40))
        self.assertEqual(counts["monster"], 1)

    def test_unknown_source_tile_is_rejected(self):
        with self.assertRaisesRegex(UnsupportedTowerError, "17"):
            self.load(17)

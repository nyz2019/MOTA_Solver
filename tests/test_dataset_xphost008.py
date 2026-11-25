from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from mota.datasets.xphost008 import load_tower
from mota.ir import UnsupportedTowerError
from mota.static_solver import solve_tower


class PlayerCheckpointTests(unittest.TestCase):
    def load(self, extra_tile='wall', guard_defense=450):
        floors = [[['wall'] * 11 for _ in range(11)] for _ in range(3)]
        floors[0][1][1:5] = ['player', 'messenger-f1', 'upstairs', 'wall']
        floors[1][0][0:6] = ['downstairs', 'player', 'beast', 'emerald', 'ruby', 'upstairs']
        floors[1][1][3] = floors[1][1][5] = 'high-guard'
        floors[1][2][4] = 'magic-door'
        floors[1][3][2] = extra_tile
        floors[2][4][5] = 'player'
        guard = dict(health=800, attack=400, defence=guard_defense, money=900)
        beast = dict(health=25, attack=20, defence=20, money=7)
        config = {
            'floor': floors, 'difficulty': {'normal': dict(health=100, attack=30, defence=10, money=2)},
            'monster': {'beast': beast, 'high-guard': guard}, 'messenger': {'messenger-f1': {'say': ['Hi']}},
            'emerald': 4, 'ruby': 5, 'sapphire': 5,
        }
        with TemporaryDirectory() as directory:
            source = Path(directory) / 'level.py'
            source.write_text('raise RuntimeError("do not execute the game")\nconfig = ' + repr(config))
            return load_tower(source)

    def test_route_preserves_native_contacts_stairs_and_bankers_rounding(self):
        tower = self.load()
        solution, _ = solve_tower(tower, seconds=1, width=20)
        self.assertIsNotNone(solution)
        route = tower.unpack_route(solution)
        self.assertEqual([record['类别'] for record in route], ['talk', 'monster', 'hp', 'stat', 'goal'])
        self.assertEqual(route[0]['结算落点'], (1, 1, 1))  # Messenger steps back.
        self.assertEqual(route[1]['结算落点'], (2, 2, 0))  # Battle steps onto consumed tile.
        self.assertEqual(tower.portals[(2, 0, 0)], (1, 2, 1))
        self.assertEqual(route[1]['HP变化'], -20)  # round(25/10) == 2, then 10 per hit.
        final, _, lowest = tower.verify_records(route, require_economy=True)
        self.assertEqual((final.hp, lowest, final.gold, final.attack, final.at), (84, 80, 9, 35, (3, 5, 4)))
        enemy = tower.events[tower.event_at[(2, 2, 0)]].value
        self.assertIsNone(tower.battle_loss(enemy, 20, 100, 0))
        self.assertEqual(tower.battle_loss(enemy, 30, 20, 0), 0)
        self.assertEqual(tower.battle_loss((35, *enemy[1:]), 30, 10, 0), 40)

    def test_unknown_tile_is_rejected_even_in_a_sealed_room(self):
        with self.assertRaisesRegex(UnsupportedTowerError, 'ice-magic'):
            self.load('ice-magic')

    def test_rejects_an_openable_guarded_room(self):
        with self.assertRaisesRegex(UnsupportedTowerError, 'provably sealed'):
            self.load(guard_defense=34)  # Nearby ruby increases attack to 35.

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from mota.datasets.startower import load_towers
from mota.ir import UnsupportedTowerError


class StarTowerOpeningTests(unittest.TestCase):
    def loads(self, *, blocked_landing=False, trait="magic"):
        floors = []
        for level in range(1, 6):
            grid = ["###########"] * 11
            if level < 5:
                grid[level + 1] = "^.........."
            if level > 1:
                grid[level] = "v.........."
            legend = {}
            if level == 1:
                grid[0] = ".YRyM......"
                legend = {"Y": "yellowKey", "R": "redCrystal", "M": "sporeMage"}
            if level == 3 and blocked_landing:
                grid[3] = "vY........."
                legend = {"Y": "yellowKey"}
            if level == 4:
                grid[0] = ".A#########"
                legend = {"A": "altar"}
            floors.append({"index": level, "entry": {"x": 1 if level > 1 else 0, "y": level if level > 1 else 0},
                           "grid": grid, "legend": legend, "events": [], "altar": level == 4})
        with TemporaryDirectory() as directory:
            root = Path(directory)
            star = root / "project/src/game/star"
            maps = star / "maps"
            maps.mkdir(parents=True)
            for name, maps_data in (("floors-01-04.js", floors[:4]), ("floors-05-15.js", floors[4:])):
                (maps / name).write_text("export default " + json.dumps(maps_data), encoding="utf-8")
            (star / "data.js").write_text(
                "export const MONSTERS = {\n"
                f"  sporeMage: {{ name: 'mage', hp: 20, atk: 3, def: 1, gold: 2, traits: [{{ type: '{trait}' }}] }},\n"
                "}\n",
                encoding="utf-8",
            )
            return list(load_towers(root))

    def test_resolves_native_pickups_doors_battles_and_altar(self):
        opening, advanced = self.loads()
        self.assertEqual((opening.exit_at[0], advanced.exit_at[0]), (3, 5))
        state = opening.initial
        for x in (1, 2, 3):
            state = opening.resolve(state, opening.event_at[(1, x, 0)], state.at)
        self.assertEqual(state.at, (1, 2, 0))
        state = opening.resolve(state, opening.event_at[(1, 4, 0)], (1, 3, 0))
        self.assertEqual((state.at, state.hp, state.attack, state.keys, state.gold),
                         ((1, 3, 0), 997, 12, (0, 0, 0), 2))
        shop, = advanced.shops
        self.assertEqual([shop.price(2, (count,)) for count in range(3)], [20, 80, 180])
        self.assertEqual([opt.label for opt in shop.options], ["hp", "atk", "def"])

    def test_rejects_a_state_dependent_stair_landing(self):
        with self.assertRaisesRegex(UnsupportedTowerError, "landing"):
            self.loads(blocked_landing=True)

    def test_rejects_unmodeled_monster_mechanics(self):
        with self.assertRaisesRegex(UnsupportedTowerError, "sporeMage"):
            self.loads(trait="aura")

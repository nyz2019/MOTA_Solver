from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from mota.datasets.mosaico import load_towers
from mota.ir import UnsupportedTowerError
from mota.static_solver import solve_tower


class MosaicoCheckpointTests(unittest.TestCase):
    def write_source(self, root, first_floor, later_floors=()):
        floors = [first_floor] + [("#DU####", "#.....#", "#######")] * 5
        if later_floors:
            floors = floors[:5] + list(later_floors)
        source = "\n".join(
            f"static const char *const tower_floor_{number:02}_rows[] = {{"
            + "".join(f'"{row}",' for row in rows)
            + "};"
            for number, rows in enumerate(floors, 1)
        )
        (root / "main").mkdir()
        (root / "main" / "tower_floors.c").write_text(source, encoding="utf-8")

    def test_consumables_land_on_the_tile_and_stairs_land_on_next_floor(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            self.write_source(root, ("#######", "#DyYsU#", "#######"))
            tower = next(load_towers(root))

        result, _ = solve_tower(tower, seconds=3, width=40)
        self.assertIsNotNone(result)
        records = tower.unpack_route(result)
        self.assertEqual([row["类别"] for row in records], ["key", "door", "monster", "goal"])
        self.assertEqual([row["结算落点"] for row in records], [
            (1, 2, 1), (1, 3, 1), (1, 4, 1), (2, 1, 0),
        ])
        final, counts, minimum = tower.verify_records(records)
        self.assertEqual((final.hp, final.gold, final.keys, minimum), (96, 3, (0, 0, 0), 96))
        self.assertEqual(counts["monster"], 1)

    def test_does_not_treat_unsupported_dynamic_tiles_as_floor(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            self.write_source(root, ("#######", "#D.%U.#", "#######"))
            with self.assertRaises(UnsupportedTowerError):
                next(load_towers(root))

    def test_advanced_checkpoint_avoids_the_floor_six_shop(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            plain = ("#######", "#D...U#", "#######")
            shop_floor = ("#######", "#D...U#", "###S###")
            self.write_source(root, plain, (shop_floor, plain, plain))
            self.assertEqual(len(list(load_towers(root))), 5)
            advanced = list(load_towers(root, max_target_floor=8))[-2:]

        self.assertEqual([tower.exit_at[0] for tower in advanced], [7, 8])
        self.assertTrue(all((6, 3, 2) not in tower.cells for tower in advanced))
        self.assertTrue(all(tower.metadata["scope"] == "stair_checkpoint_without_shops" for tower in advanced))

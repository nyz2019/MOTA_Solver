from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from mota.datasets.mosaico import load_towers
from mota.ir import UnsupportedTowerError
from mota.static_solver import solve_tower


def engine_fixture():
    enemies = "SLIME BAT KNIGHT SENTINEL MAGE GOLEM WRAITH DEMON".split()
    stats, gold = [], []
    for enemy in enemies:
        hp, attack, defense, reward = (36, 6, 3, 11) if enemy == "BAT" else (28, 9, 2, 8)
        stats.append(f"case TOWER_TILE_{enemy}: *hp = {hp}; *attack = {attack}; "
                     f"*defence = {defense}; return true;")
        gold.append(f"case TOWER_TILE_{enemy}: return {reward};")
    return f"""
static uint32_t enemy_gold(tower_tile_t t)
{{
    switch (t) {{ {' '.join(gold)} default: return 0; }}
}}
static bool enemy_base(tower_tile_t t, uint32_t *hp, uint32_t *attack, uint32_t *defence)
{{
    switch (t) {{ {' '.join(stats)} default: return false; }}
}}
void tower_new(tower_handle_t h)
{{
    if (!h) return;
    memset(&h->state, 0, sizeof h->state);
    memset(h->flags, 0, sizeof h->flags);
    h->state.phase = TOWER_PHASE_PLAY;
    h->state.status = TOWER_STATUS_READY;
    h->state.hp = 103;
    h->state.attack = 14;
    h->state.defence = 5;
    mark_explored(h, 0);
    place_at_stairs(h, 0, TOWER_TILE_DOWN);
}}
static bool preview_for(uint32_t floor, const tower_snapshot_t *s, tower_tile_t tile, tower_enemy_preview_t *p)
{{
    scale = 100u + 20u * floor;
    p->tile = tile;
    p->hp = hp * scale / 100u;
    p->attack = attack * scale / 100u;
    p->defence = defence * scale / 100u;
}}
tower_status_t tower_move(tower_handle_t h, int dx, int dy)
{{
    if (tile == TOWER_TILE_POTION || tile == TOWER_TILE_BIG_POTION) {{
        h->state.hp += tile == TOWER_TILE_POTION ? 20u : 90u;
        status = TOWER_STATUS_ITEM;
    }} else if (tile == TOWER_TILE_ATTACK) {{
        h->state.attack += 7;
        status = TOWER_STATUS_ITEM;
    }} else if (tile == TOWER_TILE_DEFENCE) {{
        h->state.defence += 6;
        status = TOWER_STATUS_ITEM;
    }}
}}
"""


class MosaicoCheckpointTests(unittest.TestCase):
    def write_source(self, root, first_floor, later_floors=(), rules=None):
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
        (root / "main" / "tower.c").write_text(engine_fixture() if rules is None else rules, encoding="utf-8")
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
        self.assertEqual((final.hp, final.gold, final.keys, minimum), (95, 8, (0, 0, 0), 95))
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

    def test_source_values_drive_items_and_floor_scaled_enemies(self):
        plain = ("#DsvU#",)
        with TemporaryDirectory() as folder:
            root = Path(folder)
            self.write_source(root, ("#DpPadU#",), (plain, plain, plain))
            tower = list(load_towers(root, max_target_floor=7))[-1]
        self.assertEqual((tower.initial.hp, tower.initial.attack, tower.initial.defense), (103, 14, 5))
        self.assertEqual([event.value for event in tower.events if event.at[0] == 1],
                         [20, 90, (2, 7), (3, 6)])
        # 6F doubles this fixture's base stats and awards the unscaled gold.
        monsters = [(e.name, e.value[:3], e.value[8]) for e in tower.events if e.kind == "monster"]
        self.assertEqual(monsters, [("Slime", (56, 18, 4), 8), ("Bat", (72, 12, 6), 11)])

    def test_rejects_unreadable_or_ambiguous_native_rules(self):
        rules = engine_fixture()
        for old, new in [
            ("case TOWER_TILE_SLIME: return 8;", "/* case TOWER_TILE_SLIME: return 8; */"),
            ("case TOWER_TILE_SLIME: return 8;", "TOWER_TILE_SLIME: return 8;"),
            ("*hp = 28;", "*hp = calc_hp();"),
            ("case TOWER_TILE_SLIME: return 8;", "case TOWER_TILE_SLIME: return 8; case TOWER_TILE_SLIME: return 9;"),
            ("? 20u : 90u;", "? get_hp() : 90u;"),
            ("h->state.hp = 103;", "h->state.hp = 103; h->state.gold = 17;"),
            ("p->defence = defence * scale / 100u;", "p->defence = defence;"),
        ]:
            with self.subTest(old=old, new=new), TemporaryDirectory() as folder:
                root = Path(folder)
                self.write_source(root, ("#DsU#",), rules=rules.replace(old, new))
                with self.assertRaises(UnsupportedTowerError):
                    next(load_towers(root))

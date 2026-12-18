"""Permanent adversarial regression ratchet for Track B (H5 native replay & spatial tools).

Every counterexample discovered by independent blind audits is locked here with
real H5 project files (zero SimpleNamespace stubs) and verified end-to-end by
both ``verify_records(require_economy=True)`` and authentic Node.js ``mota-js``
headless replay.
"""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import tempfile
import unittest

from mota.adapters.h5mota import load_h5mota
from mota.h5_native_oracle import resolve_mota_libs_dir, verify_route_with_native_js
from mota.ir import UnsupportedTowerError
from mota.static_solver import solve_tower

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _write_h5_project(
    root: Path,
    *,
    grid: list[list[int]],
    start: tuple[int, int],
    exit_pos: tuple[int, int],
    hero_hp: int = 100,
    hero_atk: int = 10,
    hero_def: int = 10,
    hero_tools: dict[str, int] | None = None,
    items_override: dict[str, dict] | None = None,
    flags_override: dict | None = None,
) -> Path:
    src_ck = PROJECT_ROOT / "datasets" / "local" / "h5_corpus" / "ckcz123__mota-js" / "project"
    proj = root / "project"
    (proj / "floors").mkdir(parents=True, exist_ok=True)

    for fname in ("functions.js", "icons.js", "events.js"):
        src_f = src_ck / fname
        if src_f.is_file():
            (proj / fname).write_text(src_f.read_text(encoding="utf-8-sig"), encoding="utf-8")

    flags = {
        "enableFloor": True,
        "enableName": False,
        "enableLv": False,
        "enableHPMax": False,
        "enableMana": False,
        "enableMDef": False,
        "enableMoney": True,
        "enableExperience": False,
        "enableLevelUp": False,
        "enableKeys": True,
        "equipboxButton": False,
        "pickaxeFourDirections": False,
        "flyNearStair": True,
        "enableMoveDirectly": True,
    }
    if flags_override:
        flags.update(flags_override)

    data_obj = {
        "main": {
            "floorIds": ["MT0"],
            "images": [],
            "tilesets": [],
            "animates": [],
            "bgms": [],
            "sounds": [],
            "levelChoose": [],
            "equipName": ["武器", "盾牌"],
            "startBgm": None,
            "styles": {},
        },
        "firstData": {
            "title": "RatchetB",
            "name": "ratchet_b",
            "version": "Ver 2.10",
            "floorId": "MT0",
            "hero": {
                "name": "Hero",
                "lv": 1,
                "hp": hero_hp,
                "atk": hero_atk,
                "def": hero_def,
                "mdef": 0,
                "money": 0,
                "exp": 0,
                "loc": {"direction": "right", "x": start[0], "y": start[1]},
                "items": {
                    "keys": {"yellowKey": 0, "blueKey": 0, "redKey": 0},
                    "constants": {},
                    "tools": dict(hero_tools or {}),
                    "equips": {},
                },
                "flags": {},
                "equipment": [],
                "followers": [],
            },
            "startCanvas": [],
            "startText": [],
            "shops": [],
            "levelUp": [],
        },
        "values": {
            "lavaDamage": 100,
            "poisonDamage": 10,
            "weakValue": 20,
            "redGem": 3,
            "blueGem": 3,
            "greenGem": 5,
            "redPotion": 100,
            "bluePotion": 250,
            "yellowPotion": 500,
            "greenPotion": 800,
            "breakArmor": 0.9,
            "counterAttack": 0.1,
            "purify": 3,
            "hatred": 2,
            "animateSpeed": 300,
            "moveSpeed": 100,
            "statusCanvasRowsOnMobile": 3,
            "floorChangeTime": 100,
        },
        "flags": flags,
    }
    (proj / "data.js").write_text(
        "var data_a1e2fb4a_e986_4524_b0da_9b7ba7c0874d =\n" + json.dumps(data_obj, ensure_ascii=False),
        encoding="utf-8",
    )

    maps_obj = {
        "1": {"cls": "terrains", "id": "yellowWall", "canBreak": True},
        "2": {"cls": "terrains", "id": "whiteWall", "canBreak": False},
        "81": {"cls": "terrains", "id": "yellowDoor", "trigger": "openDoor"},
        "21": {"cls": "items", "id": "yellowKey"},
        "41": {"cls": "items", "id": "pickaxe"},
        "42": {"cls": "items", "id": "bomb"},
        "44": {"cls": "items", "id": "centerFly"},
        "202": {"cls": "enemys", "id": "guard"},
    }
    (proj / "maps.js").write_text(
        "var maps_90f36752_8815_4be8_b32b_d7fad1d0542e =\n" + json.dumps(maps_obj, ensure_ascii=False),
        encoding="utf-8",
    )

    enemys_obj = {
        "guard": {"name": "强卫兵", "hp": 600, "atk": 120, "def": 20, "money": 30, "exp": 0, "special": 0},
    }
    (proj / "enemys.js").write_text(
        "var enemys_fcae963b_31c9_42b4_b48c_bb48d09f3f80 =\n" + json.dumps(enemys_obj, ensure_ascii=False),
        encoding="utf-8",
    )

    items_obj = {
        "yellowKey": {"cls": "keys", "name": "黄钥匙"},
        "pickaxe": {
            "cls": "tools",
            "name": "破墙镐",
            "canUseItemEffect": (
                "(function () {"
                " var canBreak = function (x, y) {"
                " var block = core.getBlock(x, y);"
                " if (block == null || block.disable) return false;"
                " return block.event.canBreak;"
                " };"
                " return canBreak(core.nextX(), core.nextY());"
                " })()"
            ),
            "useItemEffect": (
                "(function () {"
                " var canBreak = function (x, y) {"
                " var block = core.getBlock(x, y);"
                " if (block == null || block.disable) return false;"
                " return block.event.canBreak;"
                " };"
                " if (canBreak(core.nextX(), core.nextY()))"
                " core.removeBlock(core.nextX(), core.nextY());"
                " })()"
            ),
        },
        "bomb": {
            "cls": "tools",
            "name": "炸弹",
            "canUseItemEffect": (
                "(function () {"
                " var nextX = core.nextX(), nextY = core.nextY();"
                " var block = core.getBlock(nextX, nextY);"
                " if (block == null) return false;"
                " var enemy = core.material.enemys[block.block.event.id];"
                " return enemy != null && !enemy.notBomb;"
                " })()"
            ),
            "useItemEffect": (
                "var bomb = function(x, y) {"
                " var block = core.getBlock(x, y);"
                " if (block == null || block.block.event.cls.indexOf('enemy') != 0) return;"
                " var enemy = core.material.enemys[block.block.event.id];"
                " if (!enemy.notBomb) core.removeBlock(x, y);"
                " }; if (false) {} bomb(core.nextX(), core.nextY());"
            ),
        },
        "centerFly": {
            "cls": "tools",
            "name": "中心对称飞行器",
            "canUseItemEffect": (
                "core.getBlockId(core.bigmap.width - 1 - core.getHeroLoc('x'),"
                " core.bigmap.height - 1 - core.getHeroLoc('y')) == null"
            ),
            "useItemEffect": (
                "core.setHeroLoc('x', core.bigmap.width - 1 - core.getHeroLoc('x'));"
                " core.setHeroLoc('y', core.bigmap.height - 1 - core.getHeroLoc('y'));"
            ),
        },
    }
    if items_override:
        items_obj.update(items_override)
    (proj / "items.js").write_text(
        "var items_296f5d02_12fd_4166_a7c1_b5e830c9ee3a =\n" + json.dumps(items_obj, ensure_ascii=False),
        encoding="utf-8",
    )

    (proj / "plugins.js").write_text(
        "var plugins_bb40132b_638b_4a9f_b028_d3fe47acc8d1 = {};\n",
        encoding="utf-8",
    )

    fdef = {
        "floorId": "MT0",
        "title": "MT0",
        "name": "0",
        "width": len(grid[0]),
        "height": len(grid),
        "canFlyTo": True,
        "canFlyFrom": True,
        "defaultGround": "ground",
        "firstArrive": [],
        "eachArrive": [],
        "map": grid,
        "bgmap": [],
        "fgmap": [],
        "events": {f"{exit_pos[0]},{exit_pos[1]}": [{"type": "win", "reason": "RatchetWin"}]},
        "changeFloor": {},
        "beforeBattle": {},
        "afterBattle": {},
        "afterGetItem": {},
        "afterOpenDoor": {},
        "autoEvent": {},
        "cannotMove": {},
    }
    (proj / "floors" / "MT0.js").write_text(
        "main.floors.MT0 =\n" + json.dumps(fdef, ensure_ascii=False),
        encoding="utf-8",
    )
    return proj


class AdversarialRatchetBTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.node_exe = shutil.which("node")
        try:
            cls.libs_dir = resolve_mota_libs_dir()
        except FileNotFoundError:
            cls.libs_dir = None

    def _verify_native_if_available(self, tower, records, proj: Path):
        if not self.node_exe or self.libs_dir is None:
            return
        res = verify_route_with_native_js(tower, records, proj, libs_dir=self.libs_dir)
        self.assertTrue(
            res["ok"],
            f"native JS replay mismatch: {res.get('firstMismatch') or res.get('error')}",
        )
        self.assertTrue(res["winTriggered"])

    def test_poison_pill_additem_and_side_effects_fail_closed(self):
        """CRITIC_REJECT #1 (61cf786): core.addItem / money / arbitrary insertAction must Fail-Closed."""
        grid = [
            [2, 2, 2, 2, 2],
            [2, 0, 1, 0, 2],
            [2, 2, 2, 2, 2],
        ]
        poison_cases = [
            (
                "pickaxe_addItem_key",
                {"pickaxe": 1},
                {
                    "pickaxe": {
                        "cls": "tools",
                        "name": "破墙镐",
                        "canUseItemEffect": (
                            "var canBreak = core.getBlock(core.nextX(), core.nextY());"
                            " return canBreak != null && canBreak.block.event.canBreak;"
                        ),
                        "useItemEffect": (
                            "var canBreak = core.getBlock(core.nextX(), core.nextY());"
                            " if (canBreak && canBreak.block.event.canBreak) {"
                            " core.removeBlock(core.nextX(), core.nextY());"
                            " core.addItem('yellowKey', 5); }"
                        ),
                    }
                },
            ),
            (
                "centerFly_addItem_key",
                {"centerFly": 1},
                {
                    "centerFly": {
                        "cls": "tools",
                        "name": "中心对称飞行器",
                        "canUseItemEffect": (
                            "return core.getBlockId(core.bigmap.width - 1 - core.getHeroLoc('x'),"
                            " core.bigmap.height - 1 - core.getHeroLoc('y')) == null;"
                        ),
                        "useItemEffect": (
                            "core.addItem('yellowKey', 9);"
                            " core.setHeroLoc('x', core.bigmap.width - 1 - core.getHeroLoc('x'));"
                            " core.setHeroLoc('y', core.bigmap.height - 1 - core.getHeroLoc('y'));"
                        ),
                    }
                },
            ),
            (
                "pickaxe_money_mutation",
                {"pickaxe": 1},
                {
                    "pickaxe": {
                        "cls": "tools",
                        "name": "破墙镐",
                        "canUseItemEffect": (
                            "var canBreak = core.getBlock(core.nextX(), core.nextY());"
                            " return canBreak != null && canBreak.block.event.canBreak;"
                        ),
                        "useItemEffect": (
                            "var canBreak = core.getBlock(core.nextX(), core.nextY());"
                            " if (canBreak && canBreak.block.event.canBreak) {"
                            " core.removeBlock(core.nextX(), core.nextY());"
                            " core.status.hero.money += 500; }"
                        ),
                    }
                },
            ),
            (
                "bomb_arbitrary_insertAction",
                {"bomb": 1},
                {
                    "bomb": {
                        "cls": "tools",
                        "name": "炸弹",
                        "canUseItemEffect": "return true;",
                        "useItemEffect": (
                            "var bomb = function(x, y) {"
                            " var block = core.getBlock(x, y);"
                            " if (block == null || block.block.event.cls.indexOf('enemy') != 0) return;"
                            " var enemy = core.material.enemys[block.block.event.id];"
                            " if (!enemy.notBomb) { core.removeBlock(x, y); core.insertAction([{'type':'win'}]); }"
                            " }; if (false) {} bomb(core.nextX(), core.nextY());"
                        ),
                    }
                },
            ),
        ]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for label, tools, override in poison_cases:
                with self.subTest(case=label):
                    proj = _write_h5_project(
                        root / label,
                        grid=grid,
                        start=(1, 1),
                        exit_pos=(3, 1),
                        hero_tools=tools,
                        items_override=override,
                    )
                    with self.assertRaises(UnsupportedTowerError):
                        load_h5mota(str(proj))

    def test_tactical_break_bypass_locked_door_guard_and_two_tile_wall(self):
        """CRITIC_REJECT #2 (61cf786): breakable walls bypassing locked door, strong guard, or 2-tile thick barrier."""
        cases = [
            (
                "door_bypass_seed5",
                [
                    [2, 2, 2, 2, 2, 2, 2],
                    [2, 0, 0, 81, 0, 0, 2],
                    [2, 0, 0, 1, 0, 0, 2],
                    [2, 0, 0, 2, 0, 0, 2],
                    [2, 2, 2, 2, 2, 2, 2],
                ],
                {"pickaxe": 1},
            ),
            (
                "guard_bypass_seed16",
                [
                    [2, 2, 2, 2, 2, 2, 2],
                    [2, 0, 0, 202, 0, 0, 2],
                    [2, 0, 0, 1, 0, 0, 2],
                    [2, 0, 0, 2, 0, 0, 2],
                    [2, 2, 2, 2, 2, 2, 2],
                ],
                {"pickaxe": 1},
            ),
            (
                "two_tile_thick_wall_seed8",
                [
                    [2, 2, 2, 2, 2, 2, 2],
                    [2, 0, 1, 1, 0, 0, 2],
                    [2, 0, 2, 2, 0, 0, 2],
                    [2, 0, 2, 2, 0, 0, 2],
                    [2, 2, 2, 2, 2, 2, 2],
                ],
                {"pickaxe": 2},
            ),
        ]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for label, grid, tools in cases:
                with self.subTest(case=label):
                    proj = _write_h5_project(
                        root / label,
                        grid=grid,
                        start=(1, 1),
                        exit_pos=(5, 3),
                        hero_hp=100,
                        hero_atk=10,
                        hero_def=10,
                        hero_tools=tools,
                    )
                    tower = load_h5mota(str(proj))
                    self.assertNotEqual(tower.breakable_mask, 0, f"{label}: breakable_mask must be non-zero")
                    sol, _ = solve_tower(tower, width=128, seconds=5.0)
                    self.assertIsNotNone(sol, f"{label}: solver must find winning break route")
                    self.assertEqual(sol.state.hp, 100)
                    recs = tower.unpack_route(sol)
                    tower.verify_records(recs, require_economy=True)
                    self._verify_native_if_available(tower, recs, proj)

    def test_center_fly_across_solid_wall_with_disconnected_door(self):
        """CRITIC_REJECT #3 (61cf786, seed=2): solid wall + dead-end door in target chamber must not prune centerFly."""
        grid = [
            [2, 2, 2, 2, 2, 2, 2],
            [2, 0, 0, 2, 0, 81, 2],
            [2, 0, 0, 2, 0, 0, 2],
            [2, 0, 0, 2, 0, 0, 2],
            [2, 2, 2, 2, 2, 2, 2],
        ]
        with tempfile.TemporaryDirectory() as td:
            proj = _write_h5_project(
                Path(td) / "cfly_solid_wall_seed2",
                grid=grid,
                start=(1, 1),
                exit_pos=(5, 3),
                hero_hp=150,
                hero_tools={"centerFly": 1},
            )
            tower = load_h5mota(str(proj))
            sol, stats = solve_tower(tower, width=128, seconds=5.0)
            self.assertIsNotNone(sol, f"centerFly across solid wall failed: stats={stats}")
            self.assertGreater(stats["expanded"], 0)
            self.assertEqual(sol.state.hp, 150)
            recs = tower.unpack_route(sol)
            tower.verify_records(recs, require_economy=True)
            self.assertTrue(any(r["类别"] == "use_fly" and r["货币"] == "centerFly" for r in recs))
            self._verify_native_if_available(tower, recs, proj)

    def test_corpus_h5mota_24_full_native_js_replay(self):
        """CRITIC_REJECT #1 (3d65db7): h5mota_24 (v2.6 init + 6 global shops + 2-stage thief + scale floor) full JS replay."""
        if not self.node_exe:
            self.skipTest("Node.js executable not available")
        proj = PROJECT_ROOT / "魔塔大集合" / "h5mota" / "24" / "dist" / "project"
        if not proj.is_dir():
            self.skipTest("Local h5mota_24 corpus not present")
        tower = load_h5mota(proj)
        sol, _ = solve_tower(tower, seconds=18.0)
        self.assertIsNotNone(sol, "h5mota_24 must solve within budget")
        recs = tower.unpack_route(sol)
        fin, _, min_hp = tower.verify_records(recs, require_economy=True)
        self.assertGreaterEqual(min_hp, 1)
        self.assertGreaterEqual(fin.hp, 14000)
        res = verify_route_with_native_js(tower, recs, proj, timeout=45)
        self.assertTrue(
            res["ok"],
            f"h5mota_24 native JS replay mismatch: {res.get('firstMismatch') or res.get('error')}",
        )
        self.assertTrue(res["winTriggered"])
        self.assertEqual(res["stepsExecuted"], len(recs))
        self.assertEqual(res["finalState"]["hp"], int(fin.hp))

    def test_corpus_point_practice_full_native_js_replay(self):
        """CRITIC_REJECT #2 (3d65db7): h5mota_point_practice (lifeWand input dialog + addPoint + afterBattle teleport) full JS replay."""
        if not self.node_exe:
            self.skipTest("Node.js executable not available")
        proj = PROJECT_ROOT / "魔塔大集合" / "h5mota" / "point_practice" / "加点练习小塔" / "project"
        if not proj.is_dir():
            self.skipTest("Local point_practice corpus not present")
        tower = load_h5mota(proj)
        sol, _ = solve_tower(tower, seconds=15.0)
        self.assertIsNotNone(sol, "point_practice must solve within budget")
        recs = tower.unpack_route(sol)
        fin, _, min_hp = tower.verify_records(recs, require_economy=True)
        self.assertGreaterEqual(min_hp, 1)
        self.assertGreaterEqual(fin.hp, 30_000_000_000)
        res = verify_route_with_native_js(tower, recs, proj, timeout=45)
        self.assertTrue(
            res["ok"],
            f"point_practice native JS replay mismatch: {res.get('firstMismatch') or res.get('error')}",
        )
        self.assertTrue(res["winTriggered"])
        self.assertEqual(res["stepsExecuted"], len(recs))
        self.assertEqual(res["finalState"]["hp"], int(fin.hp))

    def test_wave1_50f_script_events_fail_closed_poison_pills(self):
        """Wave 1 Fail-Closed guard: real-disk mutations on 50F scripts/shops/plugins/afterBattle MUST reject."""
        src51 = PROJECT_ROOT / "魔塔大集合" / "h5mota" / "51" / "project"
        if not src51.is_dir():
            self.skipTest("Local h5mota 51 corpus not present")

        def _make_copy(dst_proj):
            shutil.copytree(src51, dst_proj)

        cases = [
            (
                "tampered_mt1_first_arrive",
                "floors/MT1.js",
                '"firstArrive": [',
                '"firstArrive": [{"type": "setValue", "name": "status:atk", "operator": "+=", "value": "50"}, ',
            ),
            (
                "tampered_common_event_shop",
                "events.js",
                '"商店": [',
                '"商店": [{"type": "setValue", "name": "flag:poison_shop", "operator": "+=", "value": "1"}, ',
            ),
            (
                "tampered_mt3_stat_reset_warp",
                "floors/MT3.js",
                '"type": "changeFloor",',
                '"type": "setValue", "name": "flag:poison_mt3", "operator": "+=", "value": "1"}, {"type": "changeFloor",',
            ),
            (
                "tampered_plugins_js",
                "plugins.js",
                "registerSystemEvent",
                "core.status.hero.atk += 100; registerSystemEvent",
            ),
            (
                "tampered_orphan_after_battle",
                "floors/MT10.js",
                '"afterBattle": {',
                '"afterBattle": {"0,0": [{"type": "openDoor", "loc": [6, 9]}], ',
            ),
        ]
        for label, rel_path, old, new in cases:
            with self.subTest(poison=label):
                with tempfile.TemporaryDirectory() as tmp:
                    pdir = Path(tmp) / "project"
                    _make_copy(pdir)
                    fpath = pdir / rel_path
                    txt = fpath.read_text(encoding="utf-8-sig")
                    self.assertIn(old, txt, f"anchor missing in {rel_path}")
                    fpath.write_text(txt.replace(old, new, 1), encoding="utf-8")
                    with self.assertRaises(UnsupportedTowerError, msg=f"{label} must Fail-Closed"):
                        load_h5mota(pdir, max_floor_id="MT10")


if __name__ == "__main__":
    unittest.main()

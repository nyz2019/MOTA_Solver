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

    def test_wave1_critic_reject_f6d1e5b_six_fail_closed_poisons(self):
        """CRITIC_REJECT @ f6d1e5b (Blockers 3.1-3.6): all 6 AST/script bypasses MUST Fail-Closed."""
        src51 = PROJECT_ROOT / "魔塔大集合" / "h5mota" / "51" / "project"
        if not src51.is_dir():
            self.skipTest("Local h5mota 51 corpus not present")

        def _load_js_obj(path: Path):
            raw = path.read_text(encoding="utf-8-sig")
            eq = raw.index("=")
            prefix = raw[: eq + 1]
            body = raw[eq + 1 :].strip()
            semi = ";" if body.endswith(";") else ""
            if semi:
                body = body[:-1].strip()
            return prefix, json.loads(body), semi

        def _save_js_obj(path: Path, prefix: str, obj, semi: str):
            path.write_text(
                f"{prefix}\n{json.dumps(obj, ensure_ascii=False, indent=2)}{semi}\n",
                encoding="utf-8",
            )

        def _walk_mutate(obj, pred, mutator) -> bool:
            if isinstance(obj, dict):
                if pred(obj):
                    mutator(obj)
                    return True
                return any(_walk_mutate(v, pred, mutator) for v in obj.values())
            if isinstance(obj, list):
                return any(_walk_mutate(item, pred, mutator) for item in obj)
            return False

        def _mut_p1_oldman_additem(pdir: Path):
            p = pdir / "events.js"
            pre, obj, semi = _load_js_obj(p)
            obj["commonEvent"]["对话"].insert(
                0,
                {"type": "function", "function": "function(){ core.addItem('yellowKey', 99); }"},
            )
            _save_js_obj(p, pre, obj, semi)

        def _mut_p2_trader_additem(pdir: Path):
            p = pdir / "events.js"
            pre, obj, semi = _load_js_obj(p)
            hit = _walk_mutate(
                obj["commonEvent"],
                lambda d: d.get("type") == "function" and "core.setFlag(name, 1)" in str(d.get("function", "")),
                lambda d: d.__setitem__(
                    "function",
                    str(d["function"]).replace(
                        "core.setFlag(name, 1)",
                        "core.addItem('redKey', 5); core.setFlag(name, 1)",
                        1,
                    ),
                ),
            )
            self.assertTrue(hit)
            _save_js_obj(p, pre, obj, semi)

        def _mut_p3_pct_stat_second_choice(pdir: Path):
            p = pdir / "floors" / "MT2.js"
            pre, obj, semi = _load_js_obj(p)
            hit = _walk_mutate(
                obj.get("events", {}),
                lambda d: d.get("type") == "choices" and "Math.round" in json.dumps(d, ensure_ascii=False),
                lambda d: d["choices"].append(
                    {
                        "text": "暗箱加攻",
                        "action": [
                            {"type": "setValue", "name": "status:atk", "operator": "+=", "value": "999"},
                            {"type": "hide"},
                        ],
                    }
                ),
            )
            self.assertTrue(hit)
            _save_js_obj(p, pre, obj, semi)

        def _mut_p4_afterbattle_setblock_zero(pdir: Path):
            p = pdir / "floors" / "MT10.js"
            pre, obj, semi = _load_js_obj(p)
            coord = next(iter(obj["afterBattle"].keys()))
            obj["afterBattle"][coord].append({"type": "setBlock", "number": 0, "loc": [[1, 1]]})
            _save_js_obj(p, pre, obj, semi)

        def _mut_p5_firstarrive_alias_mutation(pdir: Path):
            p = pdir / "floors" / "MT1.js"
            pre, obj, semi = _load_js_obj(p)
            obj["firstArrive"].insert(
                0,
                {
                    "type": "function",
                    "function": "function(){ var h = core.status.hero; h.atk += 999; }",
                },
            )
            _save_js_obj(p, pre, obj, semi)

        def _mut_p6_arena_if_false_poison(pdir: Path):
            p = pdir / "floors" / "MT10.js"
            pre, obj, semi = _load_js_obj(p)
            hit = _walk_mutate(
                obj.get("events", {}),
                lambda d: d.get("type") == "if" and "blockId:" in str(d.get("condition", "")),
                lambda d: d.__setitem__(
                    "false",
                    [{"type": "setValue", "name": "status:atk", "operator": "+=", "value": "500"}],
                ),
            )
            self.assertTrue(hit)
            _save_js_obj(p, pre, obj, semi)

        poisons = [
            ("P1_oldman_direct_common_addItem", _mut_p1_oldman_additem),
            ("P2_trader_switch_common_addItem", _mut_p2_trader_additem),
            ("P3_pct_stat_second_choice_poison", _mut_p3_pct_stat_second_choice),
            ("P4_afterBattle_setBlock_zero_drop", _mut_p4_afterbattle_setblock_zero),
            ("P5_firstArrive_pure_ui_alias_mutation", _mut_p5_firstarrive_alias_mutation),
            ("P6_arena_trigger_if_false_poison", _mut_p6_arena_if_false_poison),
        ]
        for label, mut_fn in poisons:
            with self.subTest(poison=label):
                with tempfile.TemporaryDirectory() as tmp:
                    pdir = Path(tmp) / "project"
                    shutil.copytree(src51, pdir)
                    mut_fn(pdir)
                    with self.assertRaises(UnsupportedTowerError, msg=f"{label} must Fail-Closed"):
                        load_h5mota(pdir, max_floor_id="MT10")

    def test_wave1_critic_reject_f6d1e5b_single_sentry_gate_solves_and_replays_native_js(self):
        """CRITIC_REJECT @ f6d1e5b (Blocker 4.1): single sentry_gate must add gate_pos to cells and pass JS replay."""
        grid = [
            [2, 2, 2, 2, 2, 2, 2],
            [2, 0, 201, 2, 0, 0, 2],
            [2, 0, 0, 85, 0, 0, 2],
            [2, 0, 201, 2, 0, 0, 2],
            [2, 2, 2, 2, 2, 2, 2],
        ]
        ab_script = [
            {
                "type": "if",
                "condition": "flag:gdoor",
                "true": [{"type": "openDoor", "loc": [3, 2]}],
                "false": [{"type": "setValue", "name": "flag:gdoor", "operator": "+=", "value": "1"}],
            }
        ]
        with tempfile.TemporaryDirectory() as tmp:
            proj = _write_h5_project(
                Path(tmp),
                grid=grid,
                start=(1, 1),
                exit_pos=(5, 3),
                hero_hp=100,
                hero_atk=15,
                hero_def=5,
            )
            # Add specialDoor (85, trigger=openDoor) and greenSlime (201) to maps.js / enemys.js / MT0.js
            maps_p = proj / "maps.js"
            maps_raw = maps_p.read_text(encoding="utf-8-sig")
            maps_eq = maps_raw.index("=")
            maps_obj = json.loads(maps_raw[maps_eq + 1 :].strip().rstrip(";"))
            maps_obj["85"] = {
                "cls": "animates",
                "id": "specialDoor",
                "trigger": "openDoor",
                "doorInfo": {"time": 160, "openSound": "door.mp3", "keys": {}},
            }
            maps_obj["201"] = {"cls": "enemys", "id": "greenSlime"}
            maps_p.write_text(
                maps_raw[: maps_eq + 1] + "\n" + json.dumps(maps_obj, ensure_ascii=False),
                encoding="utf-8",
            )
            en_p = proj / "enemys.js"
            en_raw = en_p.read_text(encoding="utf-8-sig")
            en_eq = en_raw.index("=")
            en_obj = json.loads(en_raw[en_eq + 1 :].strip().rstrip(";"))
            en_obj["greenSlime"] = {
                "name": "绿史莱姆",
                "hp": 30,
                "atk": 15,
                "def": 5,
                "money": 1,
                "exp": 0,
                "special": 0,
            }
            en_p.write_text(
                en_raw[: en_eq + 1] + "\n" + json.dumps(en_obj, ensure_ascii=False),
                encoding="utf-8",
            )
            mt0_p = proj / "floors" / "MT0.js"
            mt0_raw = mt0_p.read_text(encoding="utf-8-sig")
            mt0_eq = mt0_raw.index("=")
            mt0_obj = json.loads(mt0_raw[mt0_eq + 1 :].strip().rstrip(";"))
            mt0_obj["afterBattle"] = {"2,1": ab_script, "2,3": ab_script}
            mt0_p.write_text(
                mt0_raw[: mt0_eq + 1] + "\n" + json.dumps(mt0_obj, ensure_ascii=False),
                encoding="utf-8",
            )

            tower = load_h5mota(proj)
            sol, _ = solve_tower(tower, width=128, seconds=5.0)
            self.assertIsNotNone(sol, "Single sentry_gate tower must be solvable")
            recs = tower.unpack_route(sol)
            fin, _, min_hp = tower.verify_records(recs, require_economy=True)
            self.assertGreaterEqual(min_hp, 1)
            self.assertEqual(int(fin.hp), 60)
            self._verify_native_if_available(tower, recs, proj)

    def test_wave2_jump_and_open_floor_doors_fail_closed_poisons(self):
        """Wave 2 Fail-Closed: poisoned JumpSpec (jumpShoes) & OpenFloorDoorsSpec (bigKey) MUST reject."""
        from mota.adapters.h5mota import _parse_source
        from mota.h5_spatial_tools import extract_spatial_tool_spec

        src_5c = PROJECT_ROOT / "魔塔大集合" / "h5mota" / "5cengxiaota9" / "5层小塔9" / "project"
        src_51 = PROJECT_ROOT / "魔塔大集合" / "h5mota" / "51" / "project"
        if not (src_5c / "items.js").is_file() or not (src_51 / "items.js").is_file():
            self.skipTest("Local 5cengxiaota9 or h5mota 51 corpus not present")

        it_5c = _parse_source((src_5c / "items.js").read_text(encoding="utf-8-sig"), "items.js", "items")
        it_51 = _parse_source((src_51 / "items.js").read_text(encoding="utf-8-sig"), "items.js", "items")

        for label, item_id, base_item, poison_js in [
            ("jumpShoes_addItem", "jumpShoes", it_5c["jumpShoes"], "core.addItem('yellowKey', 5); "),
            ("jumpShoes_atk", "jumpShoes", it_5c["jumpShoes"], "core.status.hero.atk += 99; "),
            ("bigKey_addItem", "bigKey", it_51["bigKey"], "core.addItem('redKey', 3); "),
            ("bigKey_hp", "bigKey", it_51["bigKey"], "core.status.hero.hp += 500; "),
        ]:
            with self.subTest(poison=label):
                tampered = dict(base_item)
                tampered["useItemEffect"] = poison_js + str(tampered["useItemEffect"])
                self.assertIsNone(
                    extract_spatial_tool_spec(item_id, tampered),
                    f"{label} must Fail-Closed in extract_spatial_tool_spec",
                )

    def test_wave2_50f_21f_to_50f_fail_closed_poisons(self):
        """Wave 2 Fail-Closed: real-disk mutations in h5mota_51 21F-50F (MT26/MT40/MT49/MT50) MUST reject."""
        src51 = PROJECT_ROOT / "魔塔大集合" / "h5mota" / "51" / "project"
        if not src51.is_dir():
            self.skipTest("Local h5mota 51 corpus not present")

        def _load_js_obj(path: Path):
            raw = path.read_text(encoding="utf-8-sig")
            eq = raw.index("=")
            prefix = raw[: eq + 1]
            body = raw[eq + 1 :].strip()
            semi = ";" if body.endswith(";") else ""
            if semi:
                body = body[:-1].strip()
            return prefix, json.loads(body), semi

        def _save_js_obj(path: Path, prefix: str, obj, semi: str):
            path.write_text(
                f"{prefix}\n{json.dumps(obj, ensure_ascii=False, indent=2)}{semi}\n",
                encoding="utf-8",
            )

        def _mutate_mt26(pdir: Path):
            p = pdir / "floors" / "MT26.js"
            pre, obj, semi = _load_js_obj(p)
            ev = obj["events"]["6,6"]
            ev.insert(0, {"type": "setValue", "name": "status:def", "operator": "+=", "value": "100"})
            _save_js_obj(p, pre, obj, semi)

        def _mutate_mt40(pdir: Path):
            p = pdir / "floors" / "MT40.js"
            pre, obj, semi = _load_js_obj(p)
            ev = obj["events"]["6,7"]
            ev.insert(0, {"type": "setValue", "name": "status:atk", "operator": "+=", "value": "500"})
            _save_js_obj(p, pre, obj, semi)

        def _mutate_mt49(pdir: Path):
            p = pdir / "floors" / "MT49.js"
            pre, obj, semi = _load_js_obj(p)
            first_ae = next(iter(obj["autoEvent"].values()))
            first_page = next(iter(first_ae.values()))
            first_page["data"].insert(0, {"type": "setValue", "name": "status:hp", "operator": "+=", "value": "999"})
            _save_js_obj(p, pre, obj, semi)

        def _mutate_mt50(pdir: Path):
            p = pdir / "floors" / "MT50.js"
            pre, obj, semi = _load_js_obj(p)
            ab = obj["afterBattle"]["6,5"]
            ab.insert(0, {"type": "function", "function": "function(){ core.status.hero.atk += 10; }"})
            _save_js_obj(p, pre, obj, semi)

        for label, mut_fn in [
            ("mt26_flag_unlock_poison", _mutate_mt26),
            ("mt40_gauntlet_poison", _mutate_mt40),
            ("mt49_enemy_stat_scale_poison", _mutate_mt49),
            ("mt50_ranking_win_poison", _mutate_mt50),
        ]:
            with self.subTest(poison=label):
                with tempfile.TemporaryDirectory() as tmp:
                    pdir = Path(tmp) / "project"
                    shutil.copytree(src51, pdir)
                    mut_fn(pdir)
                    with self.assertRaises(UnsupportedTowerError, msg=f"{label} must Fail-Closed"):
                        load_h5mota(pdir)

    def test_wave2_critic_reject_dc67f78_ten_fail_closed_poisons(self):
        """CRITIC_REJECT @ dc67f78 (Axis 3): all 10 Wave 2 real-disk poisons MUST Fail-Closed."""
        src51 = PROJECT_ROOT / "魔塔大集合" / "h5mota" / "51" / "project"
        if not src51.is_dir():
            self.skipTest("Local h5mota 51 corpus not present")

        def _load_js_obj(path: Path):
            raw = path.read_text(encoding="utf-8-sig")
            eq = raw.index("=")
            prefix = raw[: eq + 1]
            body = raw[eq + 1 :].strip()
            semi = ";" if body.endswith(";") else ""
            if semi:
                body = body[:-1].strip()
            return prefix, json.loads(body), semi

        def _save_js_obj(path: Path, prefix: str, obj, semi: str):
            path.write_text(
                f"{prefix}\n{json.dumps(obj, ensure_ascii=False, indent=2)}{semi}\n",
                encoding="utf-8",
            )

        # W2_P1..W2_P4: real-disk jumpShoes & fly canUseItemEffect poisons
        grid_jump = [
            [2, 2, 2, 2, 2, 2, 2],
            [2, 0, 2, 0, 0, 0, 2],
            [2, 2, 2, 2, 2, 2, 2],
        ]
        valid_jump_can = (
            "(function () { var nx = core.nextX(2), ny = core.nextY(2); "
            "return nx >= 0 && nx < core.bigmap.width && ny >= 0 && ny < core.bigmap.height "
            "&& core.getBlockId(nx, ny) == null; })();"
        )
        valid_jump_use = 'core.playSound("跳跃"); core.insertAction({"type":"jumpHero","loc":[core.nextX(2),core.nextY(2)]});'

        def _build_jump_proj(dst: Path, jump_can: str, fly_can: str | None = None) -> Path:
            proj = _write_h5_project(
                dst,
                grid=grid_jump,
                start=(1, 1),
                exit_pos=(5, 1),
                hero_hp=100,
                hero_tools={"jumpShoes": 1} if fly_can is None else {"fly": 1},
            )
            ip = proj / "items.js"
            pre, obj, semi = _load_js_obj(ip)
            obj["jumpShoes"] = {
                "cls": "tools",
                "name": "跳跃靴",
                "useItemEffect": valid_jump_use,
                "canUseItemEffect": jump_can,
            }
            if fly_can is not None:
                obj["fly"] = {
                    "cls": "constants",
                    "name": "楼层传送器",
                    "useItemEffect": "core.ui.drawFly(core.floorIds.indexOf(core.status.floorId));",
                    "canUseItemEffect": fly_can,
                }
            _save_js_obj(ip, pre, obj, semi)
            return proj

        with tempfile.TemporaryDirectory() as tmp:
            ctrl_proj = _build_jump_proj(Path(tmp) / "ctrl", valid_jump_can)
            ctrl_t = load_h5mota(ctrl_proj)
            self.assertGreaterEqual(len(ctrl_t.events), 1)

        item_poisons = [
            (
                "W2_P1_jump_canUse_true_or_oob",
                valid_jump_can.replace(");", " || true);"),
                None,
            ),
            (
                "W2_P2_jump_canUse_math_random",
                valid_jump_can.replace("== null;", "== null && Math.random() < 0.5;"),
                None,
            ),
            (
                "W2_P3_jump_canUse_dynamic_flag",
                valid_jump_can.replace("== null;", "== null && core.getFlag('allow_jump');"),
                None,
            ),
            (
                "W2_P4_fly_canUse_hero_alias",
                valid_jump_can,
                "(function(){ var s = core.status; s.hero.atk += 999; return core.nearStair(); })();",
            ),
        ]
        for label, jcan, fcan in item_poisons:
            with self.subTest(poison=label):
                with tempfile.TemporaryDirectory() as tmp:
                    pdir = _build_jump_proj(Path(tmp) / label, jcan, fcan)
                    with self.assertRaises(UnsupportedTowerError, msg=f"{label} must Fail-Closed"):
                        load_h5mota(pdir)

        # W2_P5..W2_P10 (+ non-random || variant for W2_P8): real-disk h5mota_51 poisons
        def _mut_w2_p5(pdir: Path):
            p = pdir / "floors" / "MT40.js"
            pre, obj, semi = _load_js_obj(p)
            for a in obj["events"]["6,7"]:
                if isinstance(a, dict) and a.get("type") == "function":
                    a["function"] = a["function"].replace(
                        "core.insertAction(todo);",
                        'core.push(todo, {"type":"setValue","name":"status:atk","operator":"+=","value":"999"}); core.insertAction(todo);',
                        1,
                    )
                    break
            _save_js_obj(p, pre, obj, semi)

        def _mut_w2_p6(pdir: Path):
            p = pdir / "floors" / "MT43.js"
            pre, obj, semi = _load_js_obj(p)
            raw_ev = obj["events"]["8,1"]
            ev_list = raw_ev["data"] if isinstance(raw_ev, dict) else raw_ev
            outer_if = next(a for a in ev_list if isinstance(a, dict) and a.get("type") == "if")
            inner_if = next(a for a in outer_if["true"] if isinstance(a, dict) and a.get("type") == "if")
            inner_if["true"].append({"type": "setValue", "name": "status:atk", "operator": "+=", "value": "500"})
            _save_js_obj(p, pre, obj, semi)

        def _mut_w2_p7(pdir: Path):
            p = pdir / "floors" / "MT50.js"
            pre, obj, semi = _load_js_obj(p)
            w_act = next(a for a in obj["afterBattle"]["6,5"] if isinstance(a, dict) and a.get("type") == "while")
            ch_act = next(a for a in w_act["data"] if isinstance(a, dict) and a.get("type") == "choices")
            ch_act["choices"][1]["action"].insert(
                0, {"type": "setValue", "name": "status:hp", "operator": "+=", "value": "99999"}
            )
            _save_js_obj(p, pre, obj, semi)

        def _mut_w2_p8_rand(pdir: Path):
            p = pdir / "floors" / "MT41.js"
            pre, obj, semi = _load_js_obj(p)
            ev = obj["events"]["10,2"]
            ev[0]["condition"] = f"({ev[0]['condition']}) || Math.random() < 0.5"
            _save_js_obj(p, pre, obj, semi)

        def _mut_w2_p8_or_flag(pdir: Path):
            p = pdir / "floors" / "MT41.js"
            pre, obj, semi = _load_js_obj(p)
            ev = obj["events"]["10,2"]
            ev[0]["condition"] = f"({ev[0]['condition']}) || flag:extra==1"
            _save_js_obj(p, pre, obj, semi)

        def _mut_w2_p9(pdir: Path):
            p = pdir / "floors" / "MT32.js"
            pre, obj, semi = _load_js_obj(p)
            obj["events"]["6,10"].insert(0, {"type": "setBlock", "number": "redKey", "loc": [[5, 10]]})
            _save_js_obj(p, pre, obj, semi)

        def _mut_w2_p10(pdir: Path):
            p = pdir / "floors" / "MT33.js"
            pre, obj, semi = _load_js_obj(p)
            obj["events"]["10,5"].insert(0, {"type": "setBlock", "number": "redGem", "loc": [[9, 5]]})
            _save_js_obj(p, pre, obj, semi)

        for label, mut_fn in [
            ("W2_P5_mt40_gauntlet_todo_setValue", _mut_w2_p5),
            ("W2_P6_mt43_door_trap_inner_setValue", _mut_w2_p6),
            ("W2_P7_mt50_ranking_choices1_hp_poison", _mut_w2_p7),
            ("W2_P8_mt41_cond_spawn_random_or", _mut_w2_p8_rand),
            ("W2_P8b_mt41_cond_spawn_flag_or", _mut_w2_p8_or_flag),
            ("W2_P9_mt32_scripted_battle_setBlock_key", _mut_w2_p9),
            ("W2_P10_mt33_cond_arena_leading_setBlock", _mut_w2_p10),
        ]:
            with self.subTest(poison=label):
                with tempfile.TemporaryDirectory() as tmp:
                    pdir = Path(tmp) / "project"
                    shutil.copytree(src51, pdir)
                    mut_fn(pdir)
                    with self.assertRaises(UnsupportedTowerError, msg=f"{label} must Fail-Closed"):
                        load_h5mota(pdir)

    def test_wave3_h5mota_51_full_51f_trade_tool_deltas_and_tower_analysis(self):
        """Wave 3 ratchet: full 51F h5mota_51 (MT47 earthquake trade_tool_deltas) must pass TowerAnalysis cleanly."""
        from mota.static_solver import TowerAnalysis

        src51 = PROJECT_ROOT / "魔塔大集合" / "h5mota" / "51" / "project"
        if not src51.is_dir():
            self.skipTest("Local h5mota 51 corpus not present")
        tower = load_h5mota(src51)
        self.assertEqual(len(tower.floor_dims), 51)
        self.assertTrue(tower.trade_tool_deltas, "MT47 earthquake merchant must populate trade_tool_deltas")
        for ev in tower.events:
            if ev.kind == "trade":
                self.assertEqual(len(ev.value), 7, "trade event.value must stay a 7-tuple for solver compatibility")
        analysis = TowerAnalysis(tower)
        self.assertIsNotNone(analysis.final_stats)

    def test_wave2_staged_relay_discover_and_pareto_seeds(self):
        """Wave 2: discover_stage_milestones & extract_pareto_seeds on real 51F h5mota_51 (zero stubs)."""
        from dataclasses import replace as dc_replace
        from mota.ir import Node
        from mota.staged_relay import discover_stage_milestones, extract_pareto_seeds

        src51 = PROJECT_ROOT / "魔塔大集合" / "h5mota" / "51" / "project"
        if not src51.is_dir():
            self.skipTest("Local h5mota 51 corpus not present")
        tower = load_h5mota(src51)
        milestones = discover_stage_milestones(tower)
        self.assertGreaterEqual(len(milestones), 4, "51F tower must auto-discover >=4 topological stages")
        self.assertTrue(milestones[-1].is_final)
        self.assertIsNone(milestones[-1].target_comp)
        for st in milestones[:-1]:
            self.assertFalse(st.is_final)
            self.assertIsNotNone(st.target_comp)
            self.assertIsNotNone(st.allowed_event_mask)
            self.assertGreater(st.allowed_event_mask.bit_count(), 0)

        # Build real Node instances from tower.initial to test multi-axis Pareto retention.
        base = tower.initial
        n_hp = Node(dc_replace(base, hp=5000, attack=20, defense=20, gold=10))
        n_atk = Node(dc_replace(base, hp=500, attack=120, defense=15, gold=10))
        n_def = Node(dc_replace(base, hp=500, attack=15, defense=120, gold=10))
        n_tools = Node(dc_replace(base, hp=400, attack=15, defense=15, tools=(1, 1, 0, 0, 0, 0, 0, 0)))
        n_dom = Node(dc_replace(base, hp=300, attack=10, defense=10, gold=0))
        seeds = extract_pareto_seeds([n_hp, n_atk, n_def, n_tools, n_dom], max_seeds=4)
        self.assertEqual(len(seeds), 4)
        self.assertIn(n_hp, seeds)
        self.assertIn(n_atk, seeds)
        self.assertIn(n_def, seeds)
        self.assertIn(n_tools, seeds)
        self.assertNotIn(n_dom, seeds)

    def test_wave2_staged_relay_h5mota_51_mt10_and_native_js(self):
        """Wave 2: solve_staged_relay on real h5mota_51 MT10 passes verify_records + authentic Node.js mota-js."""
        from mota.h5_native_oracle import verify_route_with_native_js
        from mota.staged_relay import relay_node_to_records, solve_staged_relay

        root51 = PROJECT_ROOT / "魔塔大集合" / "h5mota" / "51"
        proj51 = root51 / "project"
        if not proj51.is_dir():
            self.skipTest("Local h5mota 51 corpus not present")
        tower = load_h5mota(root51, max_floor_id="MT10")
        res = solve_staged_relay(tower, total_seconds=60.0, width=60, min_floor_span=4, max_stages=3)
        self.assertTrue(res.full_solved, f"h5mota_51 MT10 staged relay must solve (deepest_floor={res.deepest_floor})")
        self.assertIsNotNone(res.best_node)
        # Verify unbroken parent chain back to tower.initial.
        cur = res.best_node
        while cur.parent is not None:
            cur = cur.parent
        self.assertEqual(cur.state, tower.initial)
        recs = relay_node_to_records(tower, res.best_node, require_complete=True)
        self.assertGreater(len(recs), 50)
        js = verify_route_with_native_js(tower, recs, proj51, timeout=45)
        self.assertTrue(
            js.get("ok"),
            f"h5mota_51 MT10 staged relay native JS mismatch: {js.get('firstMismatch') or js.get('error')}",
        )

    def test_wave2_critic_reject_32873b3_breakable_sword_completeness(self):
        """CRITIC_REJECT @ 32873b3 (Blocker 4.1): staged_relay must never permanently strip brk_mask."""
        from mota.h5_spatial_tools import BreakSpec
        from mota.ir import EventIR, IRState, StaticTowerIR
        from mota.staged_relay import (
            discover_stage_milestones,
            relay_node_to_records,
            solve_staged_relay,
        )
        from mota.static_solver import TowerAnalysis

        for label, one_way_drop in (("two_way_stairs", False), ("one_way_3f_to_4f_drop", True)):
            with self.subTest(case=label):
                cells = {(f, x, 1) for f in range(1, 7) for x in range(1, 4)}
                cells.add((1, 2, 2))
                cells.add((1, 2, 3))
                portals = {}
                for f in range(1, 6):
                    portals[(f, 3, 1)] = (f + 1, 1, 1)
                    if not (one_way_drop and f == 3):
                        portals[(f + 1, 1, 1)] = (f, 3, 1)

                brk = BreakSpec(
                    item_id="pickaxe",
                    name="破墙镐",
                    scope="FACING_1",
                    target_filter="canBreak",
                    reusable=False,
                )
                events = [
                    EventIR(id=0, at=(1, 2, 1), kind="tool", value=(0, 1), name="破墙镐"),
                    EventIR(id=1, at=(1, 2, 2), kind="breakable", value="canBreak", name="藏剑暗墙"),
                    EventIR(id=2, at=(1, 2, 3), kind="stat", value=((2, 550),), name="神剑"),
                    EventIR(id=3, at=(3, 2, 1), kind="monster", value=(10, 10, 0, 0, False, False, 0), name="3F小怪"),
                    EventIR(id=4, at=(4, 2, 1), kind="monster", value=(10, 10, 0, 0, False, False, 0), name="4F小怪"),
                    EventIR(id=5, at=(6, 2, 1), kind="monster", value=(500, 100, 50, 0, False, False, 1), name="致命守门Boss"),
                    EventIR(id=6, at=(6, 3, 1), kind="goal", value=None, name="终点"),
                ]
                init = IRState(
                    at=(1, 1, 1),
                    hp=100,
                    attack=10,
                    defense=10,
                    ward=0,
                    xp=0,
                    rank=0,
                    keys=(0, 0, 0, 0),
                    done=0,
                    tools=(0,),
                )
                tower = StaticTowerIR(
                    name=f"ratchet_32873b3_brk_{label}",
                    cells=cells,
                    portals=portals,
                    events=events,
                    initial=init,
                    boss_at=(6, 3, 1),
                    exit_at=(6, 3, 1),
                    objective="reach_goal",
                    spatial_tool_defs=(brk,),
                )
                analysis = TowerAnalysis(tower)
                milestones = discover_stage_milestones(tower, analysis, min_floor_span=2, max_stages=3)
                self.assertGreaterEqual(len(milestones), 2)
                res = solve_staged_relay(
                    tower,
                    total_seconds=10.0,
                    width=40,
                    milestones=milestones,
                )
                self.assertTrue(
                    res.full_solved,
                    f"{label}: staged_relay must solve via breakable-wall fallback (deepest={res.deepest_floor})",
                )
                self.assertIsNotNone(res.best_node)
                self.assertEqual(res.best_node.state.hp, 100)
                self.assertEqual(res.best_node.state.attack, 560)
                # Verify unbroken parent chain back to tower.initial.
                cur = res.best_node
                while cur.parent is not None:
                    cur = cur.parent
                self.assertEqual(cur.state, tower.initial)
                recs = relay_node_to_records(tower, res.best_node, require_complete=True)
                self.assertGreaterEqual(len(recs), 5)

    def test_wave3_polish_relay_boundaries_real_ir(self):
        """Wave 3: polish_relay_boundaries strictly improves cross-stage ordering on real StaticTowerIR."""
        from mota.ir import EventIR, IRState, Node, StaticTowerIR
        from mota.staged_relay import polish_relay_boundaries, relay_node_to_records
        from mota.static_solver import TowerAnalysis

        # 2-floor tower where Floor 2 has a free +20 ATK gem right by the stairs,
        # while Floor 1 has an optional monster guarding a +150 HP potion.
        # Naive stage-1-first ordering fights the Floor 1 monster with ATK=10 (takes heavy damage),
        # whereas cross-stage boundary polish climbs to Floor 2 for +20 ATK first, then returns!
        cells = {
            (1, 1, 1), (1, 2, 1), (1, 3, 1), (1, 2, 2), (1, 2, 3),
            (2, 1, 1), (2, 2, 1), (2, 3, 1),
        }
        portals = {
            (1, 3, 1): (2, 1, 1),
            (2, 1, 1): (1, 3, 1),
        }
        events = [
            EventIR(id=0, at=(1, 2, 2), kind="monster", value=(60, 20, 5, 0, 0, False, 1, 0, 0), name="1F守卫"),
            EventIR(id=1, at=(1, 2, 3), kind="hp", value=120, name="1F血瓶"),
            EventIR(id=2, at=(2, 2, 1), kind="stat", value=((2, 20),), name="2F红宝石"),
            EventIR(id=3, at=(2, 3, 1), kind="goal", value=None, name="终点"),
        ]
        init = IRState(
            at=(1, 1, 1),
            hp=300,
            attack=10,
            defense=10,
            ward=0,
            xp=0,
            rank=0,
            keys=(0, 0, 0, 0),
            done=0,
        )
        tower = StaticTowerIR(
            name="wave3_boundary_polish_real_ir",
            cells=cells,
            portals=portals,
            events=events,
            initial=init,
            boss_at=(2, 3, 1),
            exit_at=(2, 3, 1),
            objective="reach_goal",
        )
        # Build a valid but suboptimal route: fight 1F guard (id=0) with ATK=10,
        # grab 1F potion (id=1), climb to 2F gem (id=2), finish at goal (id=3).
        cur = Node(init)
        for ev_idx in (0, 1, 2, 3):
            avail = {idx: orig for idx, orig in tower.available(cur.state.done, cur.state.at)}
            self.assertIn(ev_idx, avail)
            nxt = tower.resolve(cur.state, ev_idx, avail[ev_idx])
            self.assertIsNotNone(nxt)
            cur = Node(nxt, parent=cur, event=ev_idx)
        suboptimal_recs = relay_node_to_records(tower, cur, require_complete=True)
        self.assertGreaterEqual(len(suboptimal_recs), 4)
        suboptimal_hp = int(cur.state.hp)

        polished = polish_relay_boundaries(
            tower,
            cur,
            analysis=TowerAnalysis(tower),
            seconds=4.0,
            width=64,
            require_complete=True,
        )
        self.assertGreater(
            int(polished.state.hp),
            suboptimal_hp,
            f"polish_relay_boundaries must improve cross-stage HP ({polished.state.hp} <= {suboptimal_hp})",
        )
        # Verify unbroken parent chain and full economy verification.
        walk = polished
        while walk.parent is not None:
            walk = walk.parent
        self.assertEqual(walk.state, tower.initial)
        polished_recs = relay_node_to_records(tower, polished, require_complete=True)
        self.assertGreaterEqual(len(polished_recs), 3)

    def test_50f_wave1_shared_counter_inflation_brake_and_dominated_shop_mask_real_ir(self):
        """50F Wave 1: shared-counter inflation analysis, dominated shop masking, and frugal brake on real StaticTowerIR."""
        from mota.ir import EventIR, IRState, ShopIR, ShopOption, StaticTowerIR
        from mota.staged_relay import (
            StageMilestone,
            _analyze_shared_counter_inflation,
            _make_stage_profiles,
            _scope_stage_view,
        )
        from mota.static_solver import TowerAnalysis

        cells = {(f, x, 1) for f in (1, 2, 3) for x in (1, 2, 3)}
        portals = {
            (1, 3, 1): (2, 1, 1),
            (2, 1, 1): (1, 3, 1),
            (2, 3, 1): (3, 1, 1),
            (3, 1, 1): (2, 3, 1),
        }
        events = [
            EventIR(id=0, at=(1, 2, 1), kind="hp", value=200, name="1F血瓶"),
            EventIR(id=1, at=(2, 2, 1), kind="hp", value=400, name="2F血瓶"),
            EventIR(id=2, at=(3, 2, 1), kind="monster", value=(100, 30, 10, 0, 0, False, 1, 0, 0), name="3F守卫"),
            EventIR(id=3, at=(3, 3, 1), kind="goal", value=None, name="终点"),
        ]
        # Escalating counter_id=0 shops: 1F (1x), 2F (2x), 3F (4x)
        shop_1f = ShopIR(
            id=0,
            at=(1, 1, 1),
            name="1F商店",
            currency="gold",
            pricing=("quadratic", 20, 20),
            counter_id=0,
            options=(
                ShopOption(label="hp", cost=None, hp=100),
                ShopOption(label="atk", cost=None, attack=2),
                ShopOption(label="def", cost=None, defense=4),
            ),
        )
        shop_2f = ShopIR(
            id=1,
            at=(2, 1, 1),
            name="2F商店",
            currency="gold",
            pricing=("quadratic", 20, 20),
            counter_id=0,
            options=(
                ShopOption(label="hp", cost=None, hp=100),
                ShopOption(label="atk", cost=None, attack=4),
                ShopOption(label="def", cost=None, defense=8),
            ),
        )
        shop_3f = ShopIR(
            id=2,
            at=(3, 1, 1),
            name="3F商店",
            currency="gold",
            pricing=("quadratic", 20, 20),
            counter_id=0,
            options=(
                ShopOption(label="hp", cost=None, hp=100),
                ShopOption(label="atk", cost=None, attack=8),
                ShopOption(label="def", cost=None, defense=16),
            ),
        )
        init = IRState(
            at=(1, 1, 1),
            hp=500,
            attack=10,
            defense=10,
            ward=0,
            xp=0,
            rank=0,
            keys=(0, 0, 0, 0),
            done=0,
            gold=500,
            shop_counts=(0,),
        )
        tower = StaticTowerIR(
            name="wave1_shared_counter_inflation_real_ir",
            cells=cells,
            portals=portals,
            events=events,
            initial=init,
            boss_at=(3, 3, 1),
            exit_at=(3, 3, 1),
            objective="reach_goal",
            shops=(shop_1f, shop_2f, shop_3f),
        )
        analysis = TowerAnalysis(tower)

        # 1) Inflation pre-scan detects 4.0x future ratio at max_floor=1 and 2.0x at max_floor=2.
        infl_1 = _analyze_shared_counter_inflation(tower, max_floor=1)
        self.assertIn(0, infl_1)
        self.assertAlmostEqual(infl_1[0][0], 4.0, places=3)
        infl_2 = _analyze_shared_counter_inflation(tower, max_floor=2)
        self.assertIn(0, infl_2)
        self.assertAlmostEqual(infl_2[0][0], 2.0, places=3)
        self.assertEqual(_analyze_shared_counter_inflation(tower, max_floor=3), {})

        # 2) Stage-scoped view at max_floor=2 masks strictly dominated 1F shop while keeping 2F shop visible.
        stage_2 = StageMilestone(
            index=0,
            max_floor=2,
            next_floor=3,
            target_comp=None,
            allowed_event_mask=(1 << 0) | (1 << 1),
            reasons=("shop_unlock",),
            is_final=False,
        )
        _, a_st = _scope_stage_view(tower, analysis, stage_2)
        self.assertEqual(len(a_st.shops), 2)
        self.assertEqual(a_st.shop_vis_mask[0], 0, "Dominated 1F 1x shop must be masked once 2F 2x shop is active")
        self.assertNotEqual(a_st.shop_vis_mask[1], 0, "Higher-yield 2F 2x shop must remain visible")

        # 3) Non-final inflation-aware profiles disable HP buys by default on frugal profiles.
        profiles = _make_stage_profiles(tower, analysis, stage_2, base_shop_counts=(0,))
        self.assertGreaterEqual(len(profiles), 4)
        self.assertEqual(profiles[0][0], "local_frugal_strict")
        self.assertFalse(profiles[0][2], "Primary non-final frugal profile must disable HP shop buys")

    def test_50f_wave1_pareto_seeds_preserve_low_shop_count_and_crucial_items_real_ir(self):
        """50F Wave 1: extract_pareto_seeds preserves low-buy & crucial-item seeds over high-buy local-HP nodes."""
        from dataclasses import replace as dc_replace
        from mota.ir import EventIR, IRState, ShopIR, ShopOption, StaticTowerIR
        from mota.staged_relay import extract_pareto_seeds
        from mota.static_solver import Node

        cells = {(1, 1, 1), (1, 2, 1), (1, 3, 1)}
        events = [
            EventIR(id=0, at=(1, 2, 1), kind="item", value="cross", name="十字架"),
            EventIR(id=1, at=(1, 3, 1), kind="goal", value=None, name="终点"),
        ]
        shop = ShopIR(
            id=0,
            at=(1, 1, 1),
            name="1F商店",
            currency="gold",
            pricing=("quadratic", 20, 20),
            counter_id=0,
            options=(ShopOption(label="atk", cost=None, attack=2),),
        )
        init = IRState(
            at=(1, 1, 1),
            hp=1000,
            attack=20,
            defense=20,
            ward=0,
            xp=0,
            rank=0,
            keys=(1, 0, 0, 0),
            done=0,
            gold=200,
            shop_counts=(0,),
        )
        tower = StaticTowerIR(
            name="wave1_pareto_frugal_crucial_real_ir",
            cells=cells,
            portals={},
            events=events,
            initial=init,
            boss_at=(1, 3, 1),
            exit_at=(1, 3, 1),
            objective="reach_goal",
            shops=(shop,),
            cross_events=frozenset({0}),
        )
        # High-HP overspender (shop_counts=(8,), no cross) vs frugal low-buy seed & crucial cross seed.
        n_overspend = Node(dc_replace(init, hp=2500, attack=36, defense=20, shop_counts=(8,), keys=(0, 0, 0, 0)))
        n_frugal = Node(dc_replace(init, hp=800, attack=24, defense=20, shop_counts=(1,), keys=(1, 0, 0, 0)))
        n_cross = Node(dc_replace(init, hp=700, attack=22, defense=20, shop_counts=(2,), done=(1 << 0), keys=(0, 0, 0, 0)))
        n_rare_key = Node(dc_replace(init, hp=650, attack=22, defense=20, shop_counts=(2,), keys=(0, 1, 1, 0)))

        seeds = extract_pareto_seeds(
            [n_overspend, n_frugal, n_cross, n_rare_key],
            max_seeds=3,
            tower=tower,
        )
        self.assertEqual(len(seeds), 3)
        self.assertIn(n_cross, seeds, "Crucial-item (cross) seed must be preserved in Pareto frontier")
        self.assertIn(n_frugal, seeds, "Low-escalating-shop-count frugal seed must be preserved")
        self.assertIs(seeds[0], n_cross, "Crucial-item anchor should lead Pareto seed ordering")

    def test_50f_wave1_temp_cell_locks_init_reach_and_seed_cluster_real_ir(self):
        """50F Wave 1: TowerAnalysis.init_reach must respect temp_cell_locks and _select_profile_seed_cluster must prefer key-positive anchors."""
        from dataclasses import replace as dc_replace
        from mota.ir import EventIR, IRState, StaticTowerIR
        from mota.staged_relay import _select_profile_seed_cluster
        from mota.static_solver import Node, TowerAnalysis

        # Corridor: (1,1,1) start -> (1,2,1) boss -> (1,3,1) deferred spawn + temp lock -> (1,4,1) goal
        cells = {(1, 1, 1), (1, 2, 1), (1, 3, 1), (1, 4, 1)}
        events = [
            EventIR(id=0, at=(1, 2, 1), kind="monster", value=(20, 10, 0, 0, 0, False, 1, 0, 0), name="守门Boss"),
            EventIR(id=1, at=(1, 3, 1), kind="key", value=(0, 1), name="掉落黄钥匙"),
            EventIR(id=2, at=(1, 4, 1), kind="goal", value=None, name="终点"),
        ]
        init = IRState(
            at=(1, 1, 1),
            hp=100,
            attack=20,
            defense=10,
            ward=0,
            xp=0,
            rank=0,
            keys=(0, 0, 0, 0),
            done=0,
        )
        tower = StaticTowerIR(
            name="wave1_temp_cell_locks_real_ir",
            cells=cells,
            portals={},
            events=events,
            initial=init,
            boss_at=(1, 4, 1),
            exit_at=(1, 4, 1),
            objective="reach_goal",
            temp_cell_locks={(1, 3, 1): ((1, 2, 1), (1, 3, 1))},
        )
        analysis = TowerAnalysis(tower)
        g_lock = 1 << analysis._parts[(1, 3, 1)]
        g_goal = 1 << analysis._parts[(1, 4, 1)]

        # After defeating boss (id=0), cell (1,3,1) is temp-locked until key (id=1) is collected:
        # init_reach MUST block traversal through (1,3,1) into (1,4,1), yet keep ev=1 in raw_contacts.
        done_boss = 1 << 0
        vis1, rc1, blk1 = analysis.init_reach(done_boss, (1, 2, 1))
        self.assertTrue(bool(blk1 & g_lock), "Temp-locked cell must be set in blocked mask")
        self.assertFalse(bool(vis1 & g_lock), "init_reach must not traverse through temp-locked cell")
        self.assertFalse(bool(vis1 & g_goal), "Goal behind temp-locked cell must not be reachable yet")
        self.assertTrue(bool(rc1 & (1 << 1)), "Spawned item on adjacent temp-locked cell must remain contactable")

        # Once key (id=1) is collected, temp lock releases and (1,3,1) becomes visited while goal (id=2) becomes contactable.
        done_both = done_boss | (1 << 1)
        vis2, rc2, blk2 = analysis.step_reach(done_both, (1, 3, 1), vis1, rc1, blk1, 1)
        self.assertFalse(bool(blk2 & g_lock), "Temp lock must release once release event is done")
        self.assertTrue(bool(vis2 & g_lock), "Previously temp-locked cell must be traversable after release")
        self.assertFalse(bool(rc1 & (1 << 2)), "Goal behind temp-locked cell must not be contactable before release")
        self.assertTrue(bool(rc2 & (1 << 2)), "Goal event must be contactable after temp lock releases")

        # _select_profile_seed_cluster prefers key-positive anchor over 0-key dead-end seed across wide done gap.
        n_dead_0key = Node(dc_replace(init, hp=2000, keys=(0, 0, 0, 0), done=0))
        n_key_pos = Node(dc_replace(init, hp=800, keys=(1, 0, 0, 0), done=0b11111))
        chosen = _select_profile_seed_cluster(
            [n_dead_0key, n_key_pos],
            prio_fn=lambda nd, _a: nd.state.hp,
            max_done_gap=2,
        )
        self.assertEqual(len(chosen), 1)
        self.assertIs(chosen[0], n_key_pos, "Key-positive seed must anchor cluster ahead of 0-key dead-end")

    def test_50f_wave2_afterbattle_phased_spawn_on_consumed_or_hidden_monster_tile_real_ir(self):
        """50F Finale: afterBattle spawning items on consumed trigger or hidden residual monster cells must not seal corridor."""
        # Grid (9x3):
        # (1,1) start -> (2,1) talk trigger -> (3,1) boss guard -> (4,1) residual guard (hidden by boss afterBattle)
        # -> (5,1) yellowDoor -> (6,1) exit win
        # Boss afterBattle hides (4,1) residual guard and spawns yellowKey (21) on BOTH (2,1) and (4,1).
        grid = [
            [2, 2, 2, 2, 2, 2, 2, 2],
            [2, 0, 0, 202, 203, 81, 81, 0],
            [2, 2, 2, 2, 2, 2, 2, 2],
        ]
        with tempfile.TemporaryDirectory() as td:
            proj = _write_h5_project(
                Path(td) / "phased_spawn_corridor",
                grid=grid,
                start=(1, 1),
                exit_pos=(7, 1),
                hero_hp=500,
                hero_atk=60,
                hero_def=30,
            )
            maps_obj = {
                "2": {"cls": "terrains", "id": "whiteWall", "canBreak": False},
                "21": {"cls": "items", "id": "yellowKey"},
                "81": {
                    "cls": "animates",
                    "id": "yellowDoor",
                    "trigger": "openDoor",
                    "animate": 1,
                    "doorInfo": {"time": 160, "openSound": "door.mp3", "closeSound": "door.mp3", "keys": {"yellowKey": 1}},
                    "name": "黄门",
                },
                "202": {"cls": "enemys", "id": "bossGuard"},
                "203": {"cls": "enemys", "id": "sideSentry"},
            }
            (proj / "maps.js").write_text(
                "var maps_90f36752_8815_4be8_b32b_d7fad1d0542e =\n" + json.dumps(maps_obj, ensure_ascii=False),
                encoding="utf-8",
            )
            enemys_obj = {
                "bossGuard": {"name": "头目", "hp": 100, "atk": 40, "def": 10, "money": 10, "exp": 0, "special": 0},
                "sideSentry": {"name": "残余守卫", "hp": 9000, "atk": 900, "def": 500, "money": 0, "exp": 0, "special": 0},
            }
            (proj / "enemys.js").write_text(
                "var enemys_fcae963b_31c9_42b4_b48c_bb48d09f3f80 =\n" + json.dumps(enemys_obj, ensure_ascii=False),
                encoding="utf-8",
            )
            f_path = proj / "floors" / "MT0.js"
            raw_f = f_path.read_text(encoding="utf-8")
            fdef = json.loads(raw_f.split("=", 1)[1].strip())
            fdef["events"]["2,1"] = [
                "\t[剧情]必经走廊触发点",
                {"type": "show", "loc": [[3, 1]], "time": 0},
                {"type": "hide", "time": 0},
            ]
            fdef["events"]["3,1"] = {"enable": False}
            fdef["afterBattle"]["3,1"] = [
                {"type": "hide", "loc": [[4, 1]], "time": 0},
                {"type": "setBlock", "number": "21", "loc": [[2, 1]]},
                {"type": "setBlock", "number": "21", "loc": [[4, 1]]},
                {"type": "show", "loc": [[2, 1], [4, 1]], "time": 0},
            ]
            f_path.write_text("main.floors.MT0 =\n" + json.dumps(fdef, ensure_ascii=False), encoding="utf-8")

            tower = load_h5mota(str(proj))
            phased_keys = [e for e in tower.events if e.kind == "key" and e.at in ((1, 2, 1), (1, 4, 1))]
            self.assertEqual(len(phased_keys), 2, "Both consumed-trigger and hidden-monster spawns must compile as key events")
            sol, _ = solve_tower(tower, width=64, seconds=5.0)
            self.assertIsNotNone(sol, "Corridor must remain traversable after collecting phased spawns")
            recs = tower.unpack_route(sol)
            fin, _, min_hp = tower.verify_records(recs, require_economy=True)
            self.assertGreaterEqual(min_hp, 1)
            self.assertEqual(fin.at, (1, 7, 1))
            self._verify_native_if_available(tower, recs, proj)

    def test_50f_wave2_closedoor_seals_wall_strictly_real_ir(self):
        """50F Finale: closeDoor / arena seal must strictly lock cell (r_bit == 0) and block back-traversal."""
        from mota.static_solver import TowerAnalysis

        # Top row: (1,1) start -> (2,1) sealable doorway -> (3,1) trigger -> (4,1) yellowKey -> trapped unless detour via bottom!
        # Middle wall row isolates top from bottom except at (4,2); bottom row: (1,3) exit <- (2,3) yellowDoor <- (3,3) <- (4,3).
        grid = [
            [2, 2, 2, 2, 2, 2],
            [2, 0, 0, 0, 21, 2],
            [2, 2, 2, 2, 0, 2],
            [2, 0, 81, 0, 0, 2],
            [2, 2, 2, 2, 2, 2],
        ]
        with tempfile.TemporaryDirectory() as td:
            proj = _write_h5_project(
                Path(td) / "closedoor_strict_seal",
                grid=grid,
                start=(1, 1),
                exit_pos=(1, 3),
                hero_hp=200,
                hero_atk=20,
                hero_def=10,
            )
            f_path = proj / "floors" / "MT0.js"
            raw_f = f_path.read_text(encoding="utf-8")
            fdef = json.loads(raw_f.split("=", 1)[1].strip())
            fdef["events"]["3,1"] = [
                {"type": "closeDoor", "id": "yellowDoor", "loc": [2, 1]},
                {"type": "hide", "time": 0},
            ]
            f_path.write_text("main.floors.MT0 =\n" + json.dumps(fdef, ensure_ascii=False), encoding="utf-8")
            maps_path = proj / "maps.js"
            raw_m = maps_path.read_text(encoding="utf-8")
            mdef = json.loads(raw_m.split("=", 1)[1].strip())
            mdef["81"] = {
                "cls": "animates",
                "id": "yellowDoor",
                "trigger": "openDoor",
                "animate": 1,
                "doorInfo": {"time": 160, "openSound": "door.mp3", "closeSound": "door.mp3", "keys": {"yellowKey": 1}},
                "name": "黄门",
            }
            maps_path.write_text("var maps_90f36752_8815_4be8_b32b_d7fad1d0542e =\n" + json.dumps(mdef, ensure_ascii=False), encoding="utf-8")

            tower = load_h5mota(str(proj))
            trig_idx = next(i for i, e in enumerate(tower.events) if e.at == (1, 3, 1))
            # Before trigger fires, (1, 2, 1) is open; once trigger fires, (1, 2, 1) is permanently locked (r_bit == 0).
            self.assertFalse(tower._is_temp_locked((1, 2, 1), 0))
            self.assertTrue(tower._is_temp_locked((1, 2, 1), 1 << trig_idx))
            analysis = TowerAnalysis(tower)
            g_seal = 1 << analysis._parts[(1, 2, 1)]
            vis_after, _, blk_after = analysis.init_reach(1 << trig_idx, (1, 3, 1))
            self.assertTrue(bool(blk_after & g_seal), "closeDoor cell must be marked blocked in init_reach")
            self.assertFalse(bool(vis_after & g_seal), "closeDoor cell must not be reachable after trigger")

            # Without the yellowKey at (4,1), bottom yellowDoor (2,2) cannot open; solver must use key detour, never back through (2,1).
            sol, _ = solve_tower(tower, width=64, seconds=5.0)
            self.assertIsNotNone(sol)
            recs = tower.unpack_route(sol)
            fin, _, _ = tower.verify_records(recs, require_economy=True)
            self.assertEqual(fin.at, (1, 1, 3))
            self.assertTrue(any(r["类别"] == "door" and r["事件位置"] == (1, 2, 3) for r in recs))
            self._verify_native_if_available(tower, recs, proj)

    def test_50f_wave2_topological_escape_checker_rejects_oneway_deadend_chamber_real_ir(self):
        """50F Finale: _make_topological_escape_checker deducts single-use break tools and rejects disconnected one-way pockets."""
        from dataclasses import replace as dc_replace
        from mota.h5_spatial_tools import BreakSpec
        from mota.ir import EventIR, IRState, StaticTowerIR
        from mota.staged_relay import _make_topological_escape_checker
        from mota.static_solver import Node, TowerAnalysis

        # Main trunk (y=1): (1,1,1) start -> (1,5,1) staircase target.
        # One-way drop (y=2): (1,1,1) -> (1,1,2) (return move ((1,1,2), (1,1,1)) blocked!),
        # down to pocket (y=3): (1,1,3) -> TWO consecutive canBreak walls at (1,2,3) and (1,3,3)
        # -> (1,4,3) -> (1,4,2) -> (1,4,1) main trunk.
        cells = {
            (1, 1, 1), (1, 2, 1), (1, 3, 1), (1, 4, 1), (1, 5, 1),
            (1, 1, 2), (1, 4, 2),
            (1, 1, 3), (1, 2, 3), (1, 3, 3), (1, 4, 3),
        }
        events = [
            EventIR(id=0, at=(1, 2, 3), kind="breakable", value="canBreak", name="暗墙1"),
            EventIR(id=1, at=(1, 3, 3), kind="breakable", value="canBreak", name="暗墙2"),
            EventIR(id=2, at=(1, 5, 1), kind="goal", value=None, name="楼梯口"),
        ]
        init = IRState(
            at=(1, 1, 1),
            hp=200,
            attack=20,
            defense=10,
            ward=0,
            xp=0,
            rank=0,
            keys=(0, 0, 0, 0),
            done=0,
            tools=(1,),
        )
        pickaxe_spec = BreakSpec(
            item_id="pickaxe",
            name="破墙镐",
            scope="ADJ_4",
            target_filter="canBreak",
            reusable=False,
        )
        tower = StaticTowerIR(
            name="wave2_oneway_escape_real_ir",
            cells=cells,
            portals={},
            events=events,
            initial=init,
            boss_at=(1, 5, 1),
            exit_at=(1, 5, 1),
            objective="reach_goal",
            blocked_moves=frozenset({((1, 1, 2), (1, 1, 1))}),
            spatial_tool_defs=(pickaxe_spec,),
        )
        analysis = TowerAnalysis(tower)
        target_comp = 1 << tower.parts[(1, 4, 1)]
        checker = _make_topological_escape_checker(
            tower,
            analysis,
            target_comp,
            safe_seeds=(Node(init),),
        )
        self.assertIsNotNone(checker)
        # Main trunk state can reach target_comp directly.
        self.assertTrue(checker(init))
        # Stepping into one-way pocket (1,1,2) with only 1 single-use pickaxe cannot breach 2 walls -> REJECTED!
        trapped_1_pick = dc_replace(init, at=(1, 1, 2), tools=(1,))
        self.assertFalse(checker(trapped_1_pick), "1 single-use pickaxe must not breach 2 walls out of one-way pocket")
        # With 2 single-use pickaxes, both walls can be breached across 2 waves to reconnect to (1,4,1) -> ACCEPTED!
        escape_2_picks = dc_replace(init, at=(1, 1, 2), tools=(2,))
        self.assertTrue(checker(escape_2_picks), "2 single-use pickaxes must allow escaping 2-wall one-way pocket")

    def test_50f_waveA_fgmap_repulse_alignment_and_fail_closed_poisons_real_ir(self):
        """Wave A: fgmap repulse script promotes adjacent zone enemy to snipe_enemies and Fails-Closed on poisons."""
        repulse_script = (
            "function isValidPosition(x, y) { return x >= 0 && x <= 6 && y >= 0 && y <= 2; } "
            "for (var direction in core.utils.scan) { "
            "var delta = core.utils.scan[direction]; "
            "var nx = x + delta.x, ny = y + delta.y; "
            "if (!isValidPosition(nx, ny)) continue; "
            "var nnx = x + 2 * delta.x, nny = y + 2 * delta.y; "
            "if (core.getBlockId(nx, ny) === 'redWizard') { "
            "core.removeBlock(x, y); "
            "let id = core.getBlockId(nnx, nny, null, true); "
            "if (!isValidPosition(nnx, nny)) continue; "
            "if (id === 'fire' || id === null) { "
            "core.removeBlock(nx, ny); "
            "core.setBlock('redWizard', nnx, nny); "
            "if (id === 'fire') { "
            "if (isValidPosition(nnx + delta.x, nny + delta.y) && "
            "core.getBlock(nnx + delta.x, nny + delta.y, null, true) === null) "
            "core.setBlock('fire', nnx + delta.x, nny + delta.y); "
            "core.setBlock('fire', nx, ny); "
            "} } } }"
        )
        # Positive synthetic H5 project: (1,1) start -> (2,1) fg=103 -> (3,1) redWizard (zone=50) -> (4,1) empty -> (5,1) exit
        grid = [
            [2, 2, 2, 2, 2, 2, 2],
            [2, 0, 0, 202, 0, 0, 2],
            [2, 2, 2, 2, 2, 2, 2],
        ]
        fgmap = [
            [0, 0, 0, 0, 0, 0, 0],
            [0, 0, 103, 0, 103, 0, 0],
            [0, 0, 0, 0, 0, 0, 0],
        ]
        with tempfile.TemporaryDirectory() as td:
            proj = _write_h5_project(
                Path(td) / "fgmap_repulse_pos",
                grid=grid,
                start=(1, 1),
                exit_pos=(5, 1),
                hero_hp=500,
                hero_atk=60,
                hero_def=30,
            )
            maps_obj = {
                "2": {"cls": "terrains", "id": "whiteWall", "canBreak": False},
                "103": {"cls": "terrains", "id": "fire", "noPass": False, "script": repulse_script},
                "202": {"cls": "enemys", "id": "redWizard"},
            }
            (proj / "maps.js").write_text(
                "var maps_90f36752_8815_4be8_b32b_d7fad1d0542e =\n" + json.dumps(maps_obj, ensure_ascii=False),
                encoding="utf-8",
            )
            enemys_obj = {
                "redWizard": {
                    "name": "高级巫师",
                    "hp": 100,
                    "atk": 40,
                    "def": 10,
                    "money": 20,
                    "exp": 0,
                    "special": 15,
                    "zone": 50,
                    "range": 1,
                },
            }
            (proj / "enemys.js").write_text(
                "var enemys_fcae963b_31c9_42b4_b48c_bb48d09f3f80 =\n" + json.dumps(enemys_obj, ensure_ascii=False),
                encoding="utf-8",
            )
            f_path = proj / "floors" / "MT0.js"
            fdef = json.loads(f_path.read_text(encoding="utf-8").split("=", 1)[1].strip())
            fdef["fgmap"] = fgmap
            f_path.write_text("main.floors.MT0 =\n" + json.dumps(fdef, ensure_ascii=False), encoding="utf-8")

            tower = load_h5mota(str(proj))
            self.assertTrue(tower.uses_snipe_state, "fgmap repulse must activate snipe_state")
            self.assertEqual(len(tower.snipe_indices), 1)
            self.assertEqual(tower.init_snipe_pos, ((1, 3, 1),))
            self.assertEqual(
                tower.zone_source_mask & tower.snipe_mask,
                0,
                "Promoted fgmap repulse enemy must be stripped from zone_enemies to avoid double damage",
            )
            sol, _ = solve_tower(tower, width=64, seconds=5.0)
            self.assertIsNotNone(sol, "Synthetic fgmap repulse corridor must solve cleanly")
            recs = tower.unpack_route(sol)
            fin, _, min_hp = tower.verify_records(recs, require_economy=True)
            self.assertGreaterEqual(min_hp, 1)
            self.assertEqual(fin.at, (1, 5, 1))

            # Poison 1 & 2: injected side-effect in fgmap repulse script MUST Fail-Closed
            for label, poison_js in (
                ("fgmap_repulse_hp_poison", "core.status.hero.hp += 999; " + repulse_script),
                ("fgmap_repulse_additem_poison", repulse_script + " core.addItem('yellowKey', 1);"),
            ):
                with self.subTest(poison=label):
                    pdir = Path(td) / label
                    shutil.copytree(proj, pdir)
                    bad_maps = dict(maps_obj)
                    bad_maps["103"] = dict(maps_obj["103"], script=poison_js)
                    (pdir / "maps.js").write_text(
                        "var maps_90f36752_8815_4be8_b32b_d7fad1d0542e =\n" + json.dumps(bad_maps, ensure_ascii=False),
                        encoding="utf-8",
                    )
                    with self.assertRaises(UnsupportedTowerError, msg=f"{label} must Fail-Closed"):
                        load_h5mota(str(pdir))

            # Poison 3: orphan walkable fgmap repulse cell without adjacent matching enemy MUST Fail-Closed
            with self.subTest(poison="fgmap_repulse_orphan_cell"):
                pdir = Path(td) / "orphan_fg"
                shutil.copytree(proj, pdir)
                fp = pdir / "floors" / "MT0.js"
                fd = json.loads(fp.read_text(encoding="utf-8").split("=", 1)[1].strip())
                fd["fgmap"][1][1] = 103  # (1,1) is not adjacent to redWizard at (3,1)
                fp.write_text("main.floors.MT0 =\n" + json.dumps(fd, ensure_ascii=False), encoding="utf-8")
                with self.assertRaises(UnsupportedTowerError, msg="Orphan walkable fgmap repulse cell must Fail-Closed"):
                    load_h5mota(str(pdir))

        # Verify real h5mota_51 MT47 repulse wizards are promoted cleanly with zero zone overlap
        src51 = PROJECT_ROOT / "魔塔大集合" / "h5mota" / "51" / "project"
        if src51.is_dir():
            t51 = load_h5mota(src51)
            self.assertTrue(t51.uses_snipe_state)
            self.assertEqual(set(t51.init_snipe_pos), {(48, 8, 2), (48, 1, 9)})
            self.assertEqual(t51.zone_source_mask & t51.snipe_mask, 0)

    def test_50f_waveB_magic_immune_flag_and_fail_closed_poisons_real_ir(self):
        """Wave B ratchet: updateCheckBlock !core.hasFlag(F) magic immunity preserves lavaNet & fails closed on poison."""
        src51 = PROJECT_ROOT / "魔塔大集合" / "h5mota" / "51" / "project"
        if not src51.is_dir():
            self.skipTest("h5mota_51 functions.js not present")
        grid = [
            [2, 2, 2, 2, 2, 2, 2],
            [2, 0, 31, 0, 0, 0, 2],
            [2, 2, 2, 202, 2, 2, 2],
            [2, 2, 2, 2, 2, 2, 2],
        ]
        with tempfile.TemporaryDirectory() as td:
            proj = _write_h5_project(
                Path(td) / "magic_immune_pos",
                grid=grid,
                start=(1, 1),
                exit_pos=(5, 1),
                hero_hp=120,
                hero_atk=10,
                hero_def=10,
                items_override={
                    "holyShield": {
                        "cls": "items",
                        "name": "神圣盾",
                        "itemEffect": "core.status.hero.def += 5; core.setFlag('魔法免疫', true);",
                    }
                },
            )
            shutil.copyfile(src51 / "functions.js", proj / "functions.js")
            maps_obj = {
                "2": {"cls": "terrains", "id": "whiteWall", "canBreak": False},
                "31": {"cls": "items", "id": "holyShield"},
                "202": {"cls": "enemys", "id": "redWizard"},
            }
            (proj / "maps.js").write_text(
                "var maps_90f36752_8815_4be8_b32b_d7fad1d0542e =\n" + json.dumps(maps_obj, ensure_ascii=False),
                encoding="utf-8",
            )
            enemys_obj = {
                "redWizard": {
                    "name": "高级巫师",
                    "hp": 9999,
                    "atk": 9999,
                    "def": 9999,
                    "money": 0,
                    "exp": 0,
                    "special": 15,
                    "zone": 200,
                    "value": 200,
                    "range": 1,
                }
            }
            (proj / "enemys.js").write_text(
                "var enemys_fcae963b_31c9_42b4_b48c_bb48d09f3f80 =\n" + json.dumps(enemys_obj, ensure_ascii=False),
                encoding="utf-8",
            )

            tower = load_h5mota(str(proj))
            self.assertNotEqual(tower.magic_immune_mask, 0, "magic_immune_mask must capture holyShield")
            self.assertFalse(tower.magic_immune_init)
            # Without shield, stepping at (3,1) takes 200 zone damage; with shield, takes 0
            self.assertEqual(tower.cell_damage((1, 3, 1), 0), 200)
            self.assertEqual(tower.cell_damage((1, 3, 1), tower.magic_immune_mask), 0)
            sol, _ = solve_tower(tower, width=64, seconds=5.0)
            self.assertIsNotNone(sol, "Hero with magic_immune shield must pass lethal 200-zone cell")
            self.assertEqual(sol.state.hp, 120)
            recs = tower.unpack_route(sol)
            fin, _, min_hp = tower.verify_records(recs, require_economy=True)
            self.assertEqual(fin.hp, 120)
            self.assertGreaterEqual(min_hp, 1)

            # Poison: non-boolean value assigned to magic_immune flag MUST Fail-Closed
            pdir = Path(td) / "magic_immune_poison"
            shutil.copytree(proj, pdir)
            items_p = pdir / "items.js"
            items_src = items_p.read_text(encoding="utf-8").replace(
                "core.setFlag('魔法免疫', true);",
                "core.setFlag('魔法免疫', 'bad');",
            )
            items_p.write_text(items_src, encoding="utf-8")
            with self.assertRaises(UnsupportedTowerError):
                load_h5mota(str(pdir))

        # Verify real h5mota_51 magic immunity lifecycle (init=True, clear at MT3, set at MT44)
        t51 = load_h5mota(src51)
        self.assertTrue(t51.magic_immune_init)
        self.assertEqual(bin(t51.magic_immune_clear_mask).count("1"), 1)
        self.assertEqual(bin(t51.magic_immune_mask).count("1"), 1)

    def test_50f_waveB_one_way_fly_return_edges_and_fail_closed_real_ir(self):
        """Wave B ratchet: one-way stair floor synthesizes fly_edges gated by fly item and rejects missing-fly tamper."""
        grid0 = [
            [2, 2, 2, 2, 2, 2, 2],
            [2, 0, 41, 0, 202, 0, 2],
            [2, 0, 0, 0, 2, 0, 2],
            [2, 87, 0, 0, 2, 0, 2],
            [2, 2, 2, 2, 2, 2, 2],
        ]
        grid1 = [
            [2, 2, 2, 2, 2, 2, 2],
            [2, 0, 0, 27, 0, 0, 2],
            [2, 87, 0, 0, 0, 0, 2],
            [2, 2, 2, 2, 2, 2, 2],
            [2, 2, 2, 2, 2, 2, 2],
        ]
        with tempfile.TemporaryDirectory() as td:
            proj = _write_h5_project(
                Path(td) / "one_way_fly_pos",
                grid=grid0,
                start=(1, 1),
                exit_pos=(5, 3),
                hero_hp=100,
                hero_atk=10,
                hero_def=10,
                items_override={
                    "fly": {
                        "cls": "constants",
                        "name": "楼层传送器",
                        "canUseItemEffect": "true",
                    },
                    "redGem": {
                        "cls": "items",
                        "name": "红宝石",
                        "itemEffect": "core.status.hero.atk += 10;",
                    },
                },
                flags_override={"flyNearStair": True, "flyRecordPosition": False},
            )
            # Extend default maps.js with fly item (41), redGem (27), upFloor (87), downFloor (88)
            maps_p = proj / "maps.js"
            maps_obj = json.loads(maps_p.read_text(encoding="utf-8").split("=", 1)[1].strip())
            maps_obj.update({
                "27": {"cls": "items", "id": "redGem"},
                "41": {"cls": "items", "id": "fly"},
                "87": {"cls": "terrains", "id": "upFloor"},
                "88": {"cls": "terrains", "id": "downFloor"},
            })
            maps_p.write_text(
                "var maps_90f36752_8815_4be8_b32b_d7fad1d0542e =\n" + json.dumps(maps_obj, ensure_ascii=False),
                encoding="utf-8",
            )
            (proj / "enemys.js").write_text(
                "var enemys_fcae963b_31c9_42b4_b48c_bb48d09f3f80 =\n"
                + json.dumps(
                    {"guard": {"name": "卫兵", "hp": 20, "atk": 10, "def": 12, "money": 0, "exp": 0, "special": 0}},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            data_p = proj / "data.js"
            data_obj = json.loads(data_p.read_text(encoding="utf-8").split("=", 1)[1].strip())
            data_obj["main"]["floorIds"] = ["MT0", "MT1", "MT2"]
            data_p.write_text(
                "var data_a1e2fb4a_e986_4524_b0da_9b7ba7c0874d =\n" + json.dumps(data_obj, ensure_ascii=False),
                encoding="utf-8",
            )
            # MT0 has upFloor at (1,3) -> MT1(2,2) and upFloor landing [2,3]
            f0_p = proj / "floors" / "MT0.js"
            f0 = json.loads(f0_p.read_text(encoding="utf-8").split("=", 1)[1].strip())
            f0["upFloor"] = [2, 3]
            f0["downFloor"] = [1, 1]
            f0["canFlyTo"] = True
            f0["canFlyFrom"] = True
            f0["changeFloor"] = {"1,3": {"floorId": "MT1", "loc": [2, 2]}}
            f0_p.write_text("main.floors.MT0 =\n" + json.dumps(f0, ensure_ascii=False), encoding="utf-8")
            # MT1 is a pass-through one-way floor (canFlyTo=False, canFlyFrom=True, upFloor -> MT2, no downFloor -> MT0)
            f1 = dict(f0)
            f1.update({
                "floorId": "MT1",
                "title": "MT1",
                "name": "MT1",
                "width": len(grid1[0]),
                "height": len(grid1),
                "canFlyTo": False,
                "canFlyFrom": True,
                "upFloor": [2, 2],
                "downFloor": [2, 2],
                "map": grid1,
                "events": {},
                "changeFloor": {"1,2": {"floorId": "MT2", "loc": [2, 2]}},
            })
            (proj / "floors" / "MT1.js").write_text(
                "main.floors.MT1 =\n" + json.dumps(f1, ensure_ascii=False),
                encoding="utf-8",
            )
            grid2 = [
                [2, 2, 2, 2, 2, 2, 2],
                [2, 0, 0, 0, 0, 0, 2],
                [2, 88, 0, 0, 0, 0, 2],
                [2, 2, 2, 2, 2, 2, 2],
                [2, 2, 2, 2, 2, 2, 2],
            ]
            f2 = dict(f0)
            f2.update({
                "floorId": "MT2",
                "title": "MT2",
                "name": "MT2",
                "width": len(grid2[0]),
                "height": len(grid2),
                "canFlyTo": True,
                "canFlyFrom": True,
                "upFloor": [2, 2],
                "downFloor": [2, 2],
                "map": grid2,
                "events": {},
                "changeFloor": {"1,2": {"floorId": "MT1", "loc": [2, 2]}},
            })
            (proj / "floors" / "MT2.js").write_text(
                "main.floors.MT2 =\n" + json.dumps(f2, ensure_ascii=False),
                encoding="utf-8",
            )
            maps_obj["88"] = {"cls": "terrains", "id": "downFloor"}
            (proj / "maps.js").write_text(
                "var maps_90f36752_8815_4be8_b32b_d7fad1d0542e =\n" + json.dumps(maps_obj, ensure_ascii=False),
                encoding="utf-8",
            )

            tower = load_h5mota(str(proj))
            self.assertTrue(tower.fly_edges, "One-way floor with fly item must synthesize fly_edges")
            self.assertNotEqual(tower.fly_prereq_mask, 0)
            # Without fly, MT1 cannot reach MT0 landing; with fly, it can
            _, p_no = tower._reach_bfs(0, (2, 2, 2))
            _, p_yes = tower._reach_bfs(tower.fly_prereq_mask, (2, 2, 2))
            self.assertNotIn((1, 2, 3), p_no)
            self.assertIn((1, 2, 3), p_yes)

            sol, _ = solve_tower(tower, width=64, seconds=5.0)
            self.assertIsNotNone(sol, "Solver must pick up fly, ascend one-way stair, grab key, and fly back")
            recs = tower.unpack_route(sol)
            self.assertTrue(
                any(mv.get("方向") == "fly" for r in recs for mv in r.get("步行", ())),
                "Route must include an explicit fly move",
            )
            fin, _, min_hp = tower.verify_records(recs, require_economy=True)
            self.assertEqual(fin.at, (1, 5, 3))
            self.assertGreaterEqual(min_hp, 1)
            self._verify_native_if_available(tower, recs, proj)

            # Fail-closed tamper: removing the fly pickup step before a fly move must fail verify_records
            bad_recs = [r for r in recs if r.get("类别") != "item"]
            self.assertEqual(len(bad_recs), len(recs) - 1)
            with self.assertRaises(ValueError):
                tower.verify_records(bad_recs, require_economy=True)

        # Verify real h5mota_51 MT44 -> MT43 one-way fly_edges
        src51 = PROJECT_ROOT / "魔塔大集合" / "h5mota" / "51" / "project"
        if src51.is_dir():
            t51 = load_h5mota(src51)
            self.assertTrue(t51.fly_edges)
            self.assertIn((45, 1, 2), t51.fly_edges)
            self.assertEqual(t51.fly_edges[(45, 1, 2)][0][0], (44, 1, 10))
            self.assertNotEqual(t51.fly_prereq_mask, 0)

    def test_50f_waveB_split_floor_centerfly_and_fly_edges_return_real_ir(self):
        """Wave B: floor with downFloor separated from upFloor by a solid wall still synthesizes fly_edges after centerFly."""
        from mota.static_solver import TowerAnalysis

        # 7x5 grid (center=(3,2)).
        # MT0: start (1,1), fly (2,1), centerFly (3,1), guard (4,1) -> exit (5,1) (symmetric twin of (5,1) is (1,3)=upFloor!),
        # wall at (5,2) ensures guard (4,1) cannot be bypassed.
        grid0 = [
            [2, 2, 2, 2, 2, 2, 2],
            [2, 0, 41, 56, 201, 0, 2],
            [2, 0, 0, 0, 2, 2, 2],
            [2, 87, 0, 0, 0, 0, 2],
            [2, 2, 2, 2, 2, 2, 2],
        ]
        # MT1: solid wall column x=3 splits downFloor (1,1)->MT0(2,3) from upFloor (5,3)->MT2(2,2)!
        # Landing at (1,2), centerFly jumps to symmetric (5,2) on the right side of the wall.
        grid1 = [
            [2, 2, 2, 2, 2, 2, 2],
            [2, 88, 0, 2, 0, 0, 2],
            [2, 0, 0, 2, 0, 0, 2],
            [2, 0, 0, 2, 0, 87, 2],
            [2, 2, 2, 2, 2, 2, 2],
        ]
        # MT2: redGem (+10 ATK) at (4,2), downFloor (1,2)->MT1(5,2) (lands back on walled-off right half!)
        grid2 = [
            [2, 2, 2, 2, 2, 2, 2],
            [2, 0, 0, 0, 0, 0, 2],
            [2, 88, 0, 0, 27, 0, 2],
            [2, 0, 0, 0, 0, 0, 2],
            [2, 2, 2, 2, 2, 2, 2],
        ]
        with tempfile.TemporaryDirectory() as td:
            proj = _write_h5_project(
                Path(td) / "waveB_split_floor_centerfly_return",
                grid=grid0,
                start=(1, 1),
                exit_pos=(5, 1),
                hero_hp=200,
                hero_atk=10,
                hero_def=10,
                items_override={
                    "fly": {"cls": "constants", "name": "楼层传送器", "canUseItemEffect": "true"},
                    "centerFly": {
                        "cls": "tools",
                        "name": "瞬移",
                        "canUseItemEffect": "(function () {\n\tvar toX = core.bigmap.width - 1 - core.getHeroLoc('x'),\n\t\ttoY = core.bigmap.height - 1 - core.getHeroLoc('y');\n\tvar id = core.getBlockId(toX, toY);\n\treturn id === null || id === 'none' || id === 'airwall';\n})();",
                        "useItemEffect": "core.clearMap('hero');\ncore.setHeroLoc('x', core.bigmap.width - 1 - core.getHeroLoc('x'));\ncore.setHeroLoc('y', core.bigmap.height - 1 - core.getHeroLoc('y'));\ncore.drawHero();",
                    },
                    "redGem": {
                        "cls": "items",
                        "name": "红宝石",
                        "itemEffect": "core.status.hero.atk += 10;",
                    },
                },
                flags_override={"flyNearStair": True, "flyRecordPosition": False},
            )
            maps_p = proj / "maps.js"
            maps_obj = json.loads(maps_p.read_text(encoding="utf-8").split("=", 1)[1].strip())
            maps_obj.update({
                "27": {"cls": "items", "id": "redGem"},
                "41": {"cls": "items", "id": "fly"},
                "56": {"cls": "items", "id": "centerFly"},
                "87": {"cls": "terrains", "id": "upFloor"},
                "88": {"cls": "terrains", "id": "downFloor"},
                "201": {"cls": "enemys", "id": "guard"},
            })
            maps_p.write_text(
                "var maps_90f36752_8815_4be8_b32b_d7fad1d0542e =\n" + json.dumps(maps_obj, ensure_ascii=False),
                encoding="utf-8",
            )
            (proj / "enemys.js").write_text(
                "var enemys_fcae963b_31c9_42b4_b48c_bb48d09f3f80 =\n"
                + json.dumps(
                    {"guard": {"name": "卫兵", "hp": 20, "atk": 10, "def": 12, "money": 0, "exp": 0, "special": 0}},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            data_p = proj / "data.js"
            data_obj = json.loads(data_p.read_text(encoding="utf-8").split("=", 1)[1].strip())
            data_obj["main"]["floorIds"] = ["MT0", "MT1", "MT2"]
            data_p.write_text(
                "var data_a1e2fb4a_e986_4524_b0da_9b7ba7c0874d =\n" + json.dumps(data_obj, ensure_ascii=False),
                encoding="utf-8",
            )
            f0_p = proj / "floors" / "MT0.js"
            f0 = json.loads(f0_p.read_text(encoding="utf-8").split("=", 1)[1].strip())
            f0.update({
                "upFloor": [2, 3],
                "downFloor": [1, 1],
                "canFlyTo": True,
                "canFlyFrom": True,
                "changeFloor": {"1,3": {"floorId": "MT1", "loc": [1, 2]}},
            })
            f0_p.write_text("main.floors.MT0 =\n" + json.dumps(f0, ensure_ascii=False), encoding="utf-8")

            f1 = dict(f0)
            f1.update({
                "floorId": "MT1",
                "title": "MT1",
                "name": "MT1",
                "width": len(grid1[0]),
                "height": len(grid1),
                "canFlyTo": True,
                "canFlyFrom": True,
                "upFloor": [5, 2],
                "downFloor": [1, 2],
                "map": grid1,
                "events": {},
                "changeFloor": {
                    "1,1": {"floorId": "MT0", "loc": [2, 3]},
                    "5,3": {"floorId": "MT2", "loc": [2, 2]},
                },
            })
            (proj / "floors" / "MT1.js").write_text(
                "main.floors.MT1 =\n" + json.dumps(f1, ensure_ascii=False), encoding="utf-8"
            )

            f2 = dict(f0)
            f2.update({
                "floorId": "MT2",
                "title": "MT2",
                "name": "MT2",
                "width": len(grid2[0]),
                "height": len(grid2),
                "canFlyTo": True,
                "canFlyFrom": True,
                "upFloor": [2, 2],
                "downFloor": [2, 2],
                "map": grid2,
                "events": {},
                "changeFloor": {"1,2": {"floorId": "MT1", "loc": [5, 2]}},
            })
            (proj / "floors" / "MT2.js").write_text(
                "main.floors.MT2 =\n" + json.dumps(f2, ensure_ascii=False), encoding="utf-8"
            )

            tower = load_h5mota(str(proj))
            self.assertTrue(tower.fly_edges, "Split floor with walled-off downFloor must synthesize fly_edges")
            self.assertIn((2, 5, 2), tower.fly_edges, "Right-half stair-adjacent cell must have a return fly edge")
            self.assertEqual(tower.fly_edges[(2, 5, 2)][0][0], (1, 2, 3))
            ta = TowerAnalysis(tower)
            g_mt0 = 1 << tower.parts[(1, 2, 3)]
            vis_no, _, _ = ta.init_reach(0, (2, 5, 2))
            vis_yes, _, _ = ta.init_reach(tower.fly_prereq_mask, (2, 5, 2))
            self.assertFalse(bool(vis_no & g_mt0), "Without fly, walled-off right half must not reach MT0")
            self.assertTrue(bool(vis_yes & g_mt0), "With fly, walled-off right half must reach MT0 via fly_edges")

            sol, _ = solve_tower(tower, width=64, seconds=8.0)
            self.assertIsNotNone(sol, "Solver must centerFly across split MT1, grab MT2 redGem, and fly back to MT0")
            recs = tower.unpack_route(sol)
            self.assertTrue(any(mv.get("方向") == "fly" for r in recs for mv in r.get("步行", ())))
            fin, _, min_hp = tower.verify_records(recs, require_economy=True)
            self.assertEqual(fin.at, (1, 5, 1))
            self.assertGreaterEqual(min_hp, 1)
            self._verify_native_if_available(tower, recs, proj)

            bad_recs = [r for r in recs if r.get("类别") != "item"]
            with self.assertRaises(ValueError):
                tower.verify_records(bad_recs, require_economy=True)

    def test_50f_waveB_bidirectional_upward_visited_fly_edges_and_fail_closed_real_ir(self):
        """Wave B: upward visited-gated fly_edges allow returning to visited high floors after flying down,
        and fail closed when no event on the target high floor (or its dominated floors) is done."""
        from mota.static_solver import TowerAnalysis

        # 7x5 grid (center=(3,2)).
        # MT0: start (1,1), fly (2,1), centerFly (3,1), blueGem (+10 ATK, behind guard1 at (4,1)) at (5,1),
        #      upFloor (1,3) -> MT1 (1,2).
        grid0 = [
            [2, 2, 2, 2, 2, 2, 2],
            [2, 0, 41, 56, 201, 28, 2],
            [2, 0, 0, 0, 2, 2, 2],
            [2, 87, 0, 0, 0, 0, 2],
            [2, 2, 2, 2, 2, 2, 2],
        ]
        # MT1: solid wall x=3 splits downFloor (1,1)->MT0(2,3) from upFloor (5,3)->MT2(2,2).
        # Must use the single centerFly to cross x=3 once; afterwards cannot walk back up across x=3!
        grid1 = [
            [2, 2, 2, 2, 2, 2, 2],
            [2, 88, 0, 2, 0, 0, 2],
            [2, 0, 0, 2, 0, 0, 2],
            [2, 0, 0, 2, 0, 87, 2],
            [2, 2, 2, 2, 2, 2, 2],
        ]
        # MT2: redGem (+10 ATK) at (3,2) lets hero beat MT0 guard1 (def=12) to get MT0 blueGem (+10 ATK),
        #      then hero MUST fly back UP to visited MT2 to defeat boss (def=22) at (4,2) -> exit (5,2)!
        grid2 = [
            [2, 2, 2, 2, 2, 2, 2],
            [2, 0, 0, 0, 2, 2, 2],
            [2, 88, 0, 27, 202, 0, 2],
            [2, 0, 0, 0, 2, 2, 2],
            [2, 2, 2, 2, 2, 2, 2],
        ]
        with tempfile.TemporaryDirectory() as td:
            proj = _write_h5_project(
                Path(td) / "waveB_bidir_upward_fly_edges",
                grid=grid0,
                start=(1, 1),
                exit_pos=(5, 2),
                hero_hp=200,
                hero_atk=10,
                hero_def=10,
                items_override={
                    "fly": {"cls": "constants", "name": "楼层传送器", "canUseItemEffect": "true"},
                    "centerFly": {
                        "cls": "tools",
                        "name": "瞬移",
                        "canUseItemEffect": "(function () {\n\tvar toX = core.bigmap.width - 1 - core.getHeroLoc('x'),\n\t\ttoY = core.bigmap.height - 1 - core.getHeroLoc('y');\n\tvar id = core.getBlockId(toX, toY);\n\treturn id === null || id === 'none' || id === 'airwall';\n})();",
                        "useItemEffect": "core.clearMap('hero');\ncore.setHeroLoc('x', core.bigmap.width - 1 - core.getHeroLoc('x'));\ncore.setHeroLoc('y', core.bigmap.height - 1 - core.getHeroLoc('y'));\ncore.drawHero();",
                    },
                    "redGem": {
                        "cls": "items",
                        "name": "红宝石",
                        "itemEffect": "core.status.hero.atk += 10;",
                    },
                    "blueGem": {
                        "cls": "items",
                        "name": "蓝宝石",
                        "itemEffect": "core.status.hero.atk += 10;",
                    },
                },
                flags_override={"flyNearStair": True, "flyRecordPosition": False},
            )
            maps_p = proj / "maps.js"
            maps_obj = json.loads(maps_p.read_text(encoding="utf-8").split("=", 1)[1].strip())
            maps_obj.update({
                "27": {"cls": "items", "id": "redGem"},
                "28": {"cls": "items", "id": "blueGem"},
                "41": {"cls": "items", "id": "fly"},
                "56": {"cls": "items", "id": "centerFly"},
                "87": {"cls": "terrains", "id": "upFloor"},
                "88": {"cls": "terrains", "id": "downFloor"},
                "201": {"cls": "enemys", "id": "guard1"},
                "202": {"cls": "enemys", "id": "boss"},
            })
            maps_p.write_text(
                "var maps_90f36752_8815_4be8_b32b_d7fad1d0542e =\n" + json.dumps(maps_obj, ensure_ascii=False),
                encoding="utf-8",
            )
            (proj / "enemys.js").write_text(
                "var enemys_fcae963b_31c9_42b4_b48c_bb48d09f3f80 =\n"
                + json.dumps(
                    {
                        "guard1": {"name": "卫兵", "hp": 20, "atk": 10, "def": 12, "money": 0, "exp": 0, "special": 0},
                        "boss": {"name": "魔王", "hp": 20, "atk": 10, "def": 22, "money": 0, "exp": 0, "special": 0},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            data_p = proj / "data.js"
            data_obj = json.loads(data_p.read_text(encoding="utf-8").split("=", 1)[1].strip())
            data_obj["main"]["floorIds"] = ["MT0", "MT1", "MT2"]
            data_p.write_text(
                "var data_a1e2fb4a_e986_4524_b0da_9b7ba7c0874d =\n" + json.dumps(data_obj, ensure_ascii=False),
                encoding="utf-8",
            )
            f0_p = proj / "floors" / "MT0.js"
            f0 = json.loads(f0_p.read_text(encoding="utf-8").split("=", 1)[1].strip())
            f0.update({
                "upFloor": [2, 3],
                "downFloor": [1, 1],
                "canFlyTo": True,
                "canFlyFrom": True,
                "events": {},
                "changeFloor": {"1,3": {"floorId": "MT1", "loc": [1, 2]}},
            })
            f0_p.write_text("main.floors.MT0 =\n" + json.dumps(f0, ensure_ascii=False), encoding="utf-8")

            f1 = dict(f0)
            f1.update({
                "floorId": "MT1",
                "title": "MT1",
                "name": "MT1",
                "width": len(grid1[0]),
                "height": len(grid1),
                "canFlyTo": True,
                "canFlyFrom": True,
                "upFloor": [5, 2],
                "downFloor": [1, 2],
                "map": grid1,
                "events": {},
                "changeFloor": {
                    "1,1": {"floorId": "MT0", "loc": [2, 3]},
                    "5,3": {"floorId": "MT2", "loc": [2, 2]},
                },
            })
            (proj / "floors" / "MT1.js").write_text(
                "main.floors.MT1 =\n" + json.dumps(f1, ensure_ascii=False), encoding="utf-8"
            )

            f2 = dict(f0)
            f2.update({
                "floorId": "MT2",
                "title": "MT2",
                "name": "MT2",
                "width": len(grid2[0]),
                "height": len(grid2),
                "canFlyTo": True,
                "canFlyFrom": True,
                "upFloor": [2, 2],
                "downFloor": [2, 2],
                "map": grid2,
                "events": {"5,2": [{"type": "win", "reason": "bidir_fly_clear"}]},
                "changeFloor": {"1,2": {"floorId": "MT1", "loc": [5, 2]}},
            })
            (proj / "floors" / "MT2.js").write_text(
                "main.floors.MT2 =\n" + json.dumps(f2, ensure_ascii=False), encoding="utf-8"
            )

            tower = load_h5mota(str(proj))
            self.assertTrue(tower.uses_any_blocked, "Upward visited-gated fly_edges must populate blocked_any")
            ta = TowerAnalysis(tower)
            g_mt2 = 1 << tower.parts[(3, 2, 2)]
            # Fail-Closed: with fly held, but ZERO events completed on MT2, cannot fly UP to MT2 from MT1 left half!
            vis_unvisited, _, _ = ta.init_reach(tower.fly_prereq_mask, (2, 1, 2))
            self.assertFalse(
                bool(vis_unvisited & g_mt2),
                "Fail-closed: must NOT fly upward to unvisited high floor MT2 before any MT2 event is done",
            )
            # Once an MT2 event (redGem at (3,3,2)) is done, upward fly from MT1 left half to MT2 is unlocked!
            mt2_gem_bit = 1 << tower.event_at[(3, 3, 2)]
            vis_visited, _, _ = ta.init_reach(tower.fly_prereq_mask | mt2_gem_bit, (2, 1, 2))
            self.assertTrue(
                bool(vis_visited & g_mt2),
                "After visiting MT2 (witness event done), upward fly_edges must reach MT2 from MT1",
            )

            sol, _ = solve_tower(tower, width=64, seconds=8.0)
            self.assertIsNotNone(sol, "Solver must cross MT1, take MT2 redGem, fly down for MT0 blueGem, and fly back UP to MT2 boss")
            recs = tower.unpack_route(sol)
            fly_moves = [
                (mv.get("抵达"))
                for r in recs
                for mv in r.get("步行", ())
                if mv.get("方向") == "fly"
            ]
            self.assertTrue(any(d[0] == 1 for d in fly_moves), f"Expected downward fly to MT0, got {fly_moves}")
            self.assertTrue(any(d[0] == 3 for d in fly_moves), f"Expected upward fly back to MT2, got {fly_moves}")
            fin, _, min_hp = tower.verify_records(recs, require_economy=True)
            self.assertEqual(fin.at, (3, 5, 2))
            self.assertGreaterEqual(min_hp, 1)
            self._verify_native_if_available(tower, recs, proj)

            # Fail-closed tamper: crafting a fake upward fly to MT2 before visiting MT2 must raise ValueError
            bad_up_rec = [
                r for r in recs if r.get("类别") == "item"
            ][:1] + [
                {
                    "类别": "stat",
                    "坐标": [3, 3, 2],
                    "步行": [
                        {"方向": "down", "踏入": [1, 2, 2], "抵达": [1, 2, 2]},
                        {"方向": "down", "踏入": [1, 2, 3], "抵达": [1, 2, 3]},
                        {"方向": "left", "踏入": [1, 1, 3], "抵达": [2, 1, 2]},
                        {"方向": "fly", "踏入": [3, 2, 2], "抵达": [3, 2, 2]},
                    ],
                }
            ]
            with self.assertRaises(ValueError):
                tower.verify_records(bad_up_rec, require_economy=True)


if __name__ == "__main__":
    unittest.main()

"""Tests for offline headless Node.js authentic mota-js replay oracle."""
from __future__ import annotations

import copy
import shutil
import tempfile
import unittest
from pathlib import Path

from mota.adapters.h5mota import load_h5mota
from mota.h5_native_oracle import resolve_mota_libs_dir, verify_route_with_native_js
from mota.paths import PROJECT_ROOT
from mota.static_solver import solve_tower


def _write_project_files(project_dir: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        out = project_dir / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")


def _build_cls_equip_vs_item_tower_files() -> dict[str, str]:
    """Minimal authentic mota-js tower testing cls='equips' vs cls='items' with traps.

    - `equipboxButton: false` (classic UI without equip box button, like h5mota_zhlx10)
    - `sword1` (cls='equips', slot 0, atk=10) has a trap `itemEffect` (+999 atk) that
      authentic mota-js MUST ignore.
    - `sword2` (cls='equips', slot 0, atk=25) replaces `sword1` (net +15 atk, not +25).
    - `bonusSword` (cls='items', itemEffect atk+=5) has a trap `equip` (atk=500) that
      authentic mota-js MUST ignore.
    - Hero starts at (1, 1) with hp=100, atk=10, def=10; final boss at (5, 1) has
      hp=60, atk=20, def=10 -> requires exact atk = 10 + 25 + 5 = 40 (2 hits, 10 dmg -> exit_hp=90).
    """
    return {
        "data.js": (
            "var data_a1e2fb4a_e986_4524_b0da_9b7ba7c0874d = {\n"
            "  main: {\n"
            "    floorIds: ['MT0'],\n"
            "    levelChoose: [],\n"
            "    equipName: ['武器', '盾牌'],\n"
            "    styles: {}\n"
            "  },\n"
            "  firstData: {\n"
            "    title: 'EquipTrapTest',\n"
            "    name: 'equip_trap_test',\n"
            "    version: 'Ver 2.8.2',\n"
            "    floorId: 'MT0',\n"
            "    hero: {\n"
            "      name: '勇士',\n"
            "      lv: 1,\n"
            "      hpmax: 9999,\n"
            "      hp: 100,\n"
            "      manamax: -1,\n"
            "      mana: 0,\n"
            "      atk: 10,\n"
            "      def: 10,\n"
            "      mdef: 0,\n"
            "      money: 0,\n"
            "      exp: 0,\n"
            "      equipment: [],\n"
            "      items: { keys: { yellowKey: 0, blueKey: 0, redKey: 0 }, constants: {}, tools: {}, equips: {} },\n"
            "      loc: { direction: 'right', x: 1, y: 1 },\n"
            "      flags: {},\n"
            "      followers: [],\n"
            "      steps: 0\n"
            "    },\n"
            "    startCanvas: [],\n"
            "    startText: [],\n"
            "    shops: [],\n"
            "    levelUp: []\n"
            "  },\n"
            "  values: {\n"
            "    lavaDamage: 100,\n"
            "    poisonDamage: 10,\n"
            "    weakValue: 20,\n"
            "    redGem: 3,\n"
            "    blueGem: 3,\n"
            "    greenGem: 5,\n"
            "    redPotion: 100,\n"
            "    bluePotion: 250,\n"
            "    yellowPotion: 500,\n"
            "    greenPotion: 800,\n"
            "    breakArmor: 0.9,\n"
            "    counterAttack: 0.1,\n"
            "    purify: 3,\n"
            "    hatred: 2,\n"
            "    animateSpeed: 300,\n"
            "    moveSpeed: 100,\n"
            "    statusCanvasRowsOnMobile: 3,\n"
            "    floorChangeTime: 0\n"
            "  },\n"
            "  flags: {\n"
            "    statusBarItems: ['enableFloor', 'enableHP', 'enableAtk', 'enableDef', 'enableMDef', 'enableMoney', 'enableKeys'],\n"
            "    equipboxButton: false,\n"
            "    enableMDef: true,\n"
            "    enableMoney: true,\n"
            "    enableExp: false\n"
            "  }\n"
            "};\n"
        ),
        "enemys.js": (
            "var enemys_fcae963b_31c9_42b4_b48c_bb48d09f3f80 = {\n"
            "  boss1: { name: '测试魔王', hp: 60, atk: 20, def: 10, money: 0, exp: 0, point: 0, special: [] }\n"
            "};\n"
        ),
        "items.js": (
            "var items_296f5d02_12fd_4166_a7c1_b5e830c9ee3a = {\n"
            "  yellowKey: { cls: 'keys', name: '黄钥匙' },\n"
            "  blueKey: { cls: 'keys', name: '蓝钥匙' },\n"
            "  redKey: { cls: 'keys', name: '红钥匙' },\n"
            "  sword1: {\n"
            "    cls: 'equips',\n"
            "    name: '铁剑',\n"
            "    itemEffect: 'core.status.hero.atk += 999',\n"
            "    equip: { type: 0, value: { atk: 10 } }\n"
            "  },\n"
            "  sword2: {\n"
            "    cls: 'equips',\n"
            "    name: '钢剑',\n"
            "    itemEffect: 'core.status.hero.atk += 999',\n"
            "    equip: { type: 0, value: { atk: 25 } }\n"
            "  },\n"
            "  bonusSword: {\n"
            "    cls: 'items',\n"
            "    name: '叠加短刃',\n"
            "    itemEffect: 'core.status.hero.atk += 5',\n"
            "    equip: { type: 0, value: { atk: 500 } }\n"
            "  }\n"
            "};\n"
        ),
        "maps.js": (
            "var maps_90f36752_8815_4be8_b32b_d7fad1d0542e = {\n"
            "  '1': { cls: 'terrains', id: 'yellowWall', canBreak: true },\n"
            "  '35': { cls: 'items', id: 'sword1' },\n"
            "  '36': { cls: 'items', id: 'sword2' },\n"
            "  '37': { cls: 'items', id: 'bonusSword' },\n"
            "  '201': { cls: 'enemys', id: 'boss1' }\n"
            "};\n"
        ),
        "events.js": (
            "var events_c12a15a8_c380_4b28_8144_256cba95f760 = { commonEvent: {} };\n"
        ),
        "plugins.js": (
            "var plugins_bb40132b_638b_4a9f_b028_d3fe47acc8d1 = {};\n"
        ),
        "floors/MT0.js": (
            "main.floors.MT0 = {\n"
            "  floorId: 'MT0',\n"
            "  title: 'Test 0F',\n"
            "  name: '0',\n"
            "  width: 7,\n"
            "  height: 3,\n"
            "  canFlyTo: true,\n"
            "  canFlyFrom: true,\n"
            "  defaultGround: 'ground',\n"
            "  firstArrive: [],\n"
            "  eachArrive: [],\n"
            "  events: {},\n"
            "  changeFloor: {},\n"
            "  afterBattle: { '5,1': [{ type: 'win', reason: 'Cleared' }] },\n"
            "  afterGetItem: {},\n"
            "  afterOpenDoor: {},\n"
            "  autoEvent: {},\n"
            "  cannotMove: {},\n"
            "  map: [\n"
            "    [1, 1, 1, 1, 1, 1, 1],\n"
            "    [1, 0, 35, 36, 37, 201, 1],\n"
            "    [1, 1, 1, 1, 1, 1, 1]\n"
            "  ],\n"
            "  bgmap: [],\n"
            "  fgmap: []\n"
            "};\n"
        ),
    }


class H5NativeOracleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.node_exe = shutil.which("node")
        try:
            cls.libs_dir = resolve_mota_libs_dir()
        except FileNotFoundError:
            cls.libs_dir = None

    def _require_runtime(self):
        if not self.node_exe:
            self.skipTest("node executable not available on PATH")
        if self.libs_dir is None:
            self.skipTest("local mota-js libs/ directory not available")

    def test_real_solved_h5_towers_pass_native_js_replay_and_detect_tamper(self):
        self._require_runtime()
        corpus_root = PROJECT_ROOT / "datasets" / "local" / "h5_corpus"
        cases = [
            ("h5mota_zhlxxttwo", None),
            ("h5mota_Hedgehogqinmin1", "Blind"),
            ("h5mota_jdst", "Easy"),
        ]
        verified_any = False
        for name, diff in cases:
            pdir = corpus_root / name / "project"
            if not (pdir / "data.js").is_file():
                continue
            verified_any = True
            tower = load_h5mota(str(pdir), difficulty=diff) if diff else load_h5mota(str(pdir))
            best, _ = solve_tower(tower, seconds=20.0)
            self.assertIsNotNone(best, f"{name} ({diff}) should solve")
            records = tower.unpack_route(best)
            tower.verify_records(records)

            res = verify_route_with_native_js(
                tower, records, pdir, difficulty=diff, libs_dir=self.libs_dir
            )
            self.assertTrue(
                res["ok"],
                f"{name} ({diff}) native JS replay failed: {res.get('firstMismatch') or res.get('error')}",
            )
            self.assertEqual(res["stepsExecuted"], len(records))
            self.assertTrue(res["winTriggered"], f"{name} ({diff}) did not trigger win()")
            self.assertEqual(res["finalState"]["hp"], best.state.hp)

            # Negative tamper check on the first tower: altering HP must be caught.
            if name == "h5mota_zhlxxttwo":
                tampered = copy.deepcopy(records)
                tampered[-1]["HP"] = int(tampered[-1]["HP"]) + 1
                bad_res = verify_route_with_native_js(
                    tower, tampered, pdir, difficulty=diff, libs_dir=self.libs_dir
                )
                self.assertFalse(bad_res["ok"])
                self.assertIsNotNone(bad_res["firstMismatch"])
                self.assertEqual(bad_res["firstMismatch"]["step"], len(records))
                self.assertTrue(
                    any("hp:" in d for d in bad_res["firstMismatch"]["diffs"]),
                    f"Expected hp diff, got {bad_res['firstMismatch']['diffs']}",
                )
        if not verified_any:
            self.skipTest("local h5_corpus towers not present")

    def test_cls_equips_vs_items_trap_verified_by_authentic_mota_js(self):
        self._require_runtime()
        ref_functions = (
            PROJECT_ROOT / "datasets" / "local" / "h5_corpus" / "h5mota_zhlxxttwo" / "project" / "functions.js"
        )
        if not ref_functions.is_file():
            self.skipTest("reference functions.js not present")

        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp) / "project"
            files = _build_cls_equip_vs_item_tower_files()
            files["functions.js"] = ref_functions.read_text(encoding="utf-8")
            _write_project_files(pdir, files)

            tower = load_h5mota(str(pdir))
            self.assertTrue(tower.uses_equip_state)
            best, _ = solve_tower(tower, seconds=10.0)
            self.assertIsNotNone(best)
            # Hero base atk=10 + sword2(25, replacing sword1) + bonusSword(5) = 40
            # Boss hp=60, atk=20, def=10 -> hero deals 30/hit -> 2 hits -> boss attacks once for 10 -> hp=90
            self.assertEqual(best.state.attack, 40)
            self.assertEqual(best.state.hp, 90)

            records = tower.unpack_route(best)
            tower.verify_records(records)
            res = verify_route_with_native_js(
                tower, records, pdir, libs_dir=self.libs_dir
            )
            self.assertTrue(
                res["ok"],
                f"cls='equips' vs cls='items' native JS replay failed: {res.get('firstMismatch') or res.get('error')}",
            )
            self.assertTrue(res["winTriggered"])
            self.assertEqual(res["finalState"]["atk"], 40)
            self.assertEqual(res["finalState"]["hp"], 90)
            self.assertEqual(res["finalState"]["equipmentIds"][0], "sword2")

    def _copy_base_project_for_stage(self, src_project: Path, dst_project: Path, *, data_js: str, floors: dict):
        dst_project.mkdir(parents=True, exist_ok=True)
        for fname in ("items.js", "maps.js", "enemys.js", "functions.js", "icons.js", "events.js"):
            src_f = src_project / fname
            if src_f.is_file():
                (dst_project / fname).write_text(src_f.read_text(encoding="utf-8-sig"), encoding="utf-8")
        (dst_project / "plugins.js").write_text("var plugins_bb40132b_638b_4a9f_b028_d3fe47acc8d1 = {};\n", encoding="utf-8")
        (dst_project / "data.js").write_text(data_js, encoding="utf-8")
        fdir = dst_project / "floors"
        fdir.mkdir(parents=True, exist_ok=True)
        for fid, content in floors.items():
            (fdir / f"{fid}.js").write_text(content, encoding="utf-8")

    def test_ckcz123_earthquake_stage_solves_and_passes_native_js_replay(self):
        self._require_runtime()
        src_proj = PROJECT_ROOT / "datasets" / "local" / "h5_corpus" / "ckcz123__mota-js" / "project"
        if not (src_proj / "items.js").is_file():
            self.skipTest("ckcz123__mota-js corpus project not present")

        # Tile IDs in ckcz123 maps.js: 1=yellowWall(canBreak:true), 4=star(unbreakable), 57=earthquake
        data_js = (
            "var data_a1e2fb4a_e986_4524_b0da_9b7ba7c0874d = {\n"
            "  main: { floorIds: ['MT0'], images: [], tilesets: [], animates: [], bgms: [], sounds: [], levelChoose: [], equipName: ['武器', '盾牌'], startBgm: null, styles: {} },\n"
            "  firstData: {\n"
            "    title: 'Earthquake Stage',\n"
            "    name: 'eq_stage',\n"
            "    version: 'Ver 2.10',\n"
            "    floorId: 'MT0',\n"
            "    hero: { name: 'Hero', lv: 1, hp: 1000, atk: 100, def: 100, mdef: 0, money: 0, exp: 0, loc: { direction: 'right', x: 1, y: 1 }, items: { keys: { yellowKey: 0, blueKey: 0, redKey: 0 }, constants: {}, tools: {}, equips: {} }, flags: {}, equipment: [], followers: [] },\n"
            "    startCanvas: [], startText: [], shops: [], levelUp: []\n"
            "  },\n"
            "  values: { lavaDamage: 100, poisonDamage: 10, weakValue: 20, redGem: 3, blueGem: 3, greenGem: 5, redPotion: 100, bluePotion: 250, yellowPotion: 500, greenPotion: 800, breakArmor: 0.9, counterAttack: 0.1, purify: 3, hatred: 2, animateSpeed: 300, moveSpeed: 100, statusCanvasRowsOnMobile: 3, floorChangeTime: 100 },\n"
            "  flags: { enableFloor: true, enableName: false, enableLv: false, enableHPMax: false, enableMana: false, enableMDef: true, enableMoney: true, enableExperience: false, enableLevelUp: false, levelUpLeftMode: false, enableKeys: true, enablePZF: false, enableDebuff: false, enableSkill: false, flyNearStair: true, flyRecordPosition: false, pickaxeFourDirections: false, bigKeyIsBox: false, steelDoorWithoutKey: false, itemFirstText: false, equipboxButton: false, iconInEquipbox: false, enableAddPoint: false, enableNegativeDamage: false, betweenAttackMax: false, useLoop: false, startUsingCanvas: false, statusCanvas: false, displayEnemyDamage: true, displayCritical: true, displayExtraDamage: true, enableGentleClick: true, ignoreChangeFloor: true, canGoDeadZone: false, enableMoveDirectly: true, enableRouteFolding: true, disableShopOnDamage: false, blurFg: false, hideLeftStatusBar: false }\n"
            "};\n"
        )
        floor_js = (
            "main.floors.MT0 = {\n"
            "  floorId: 'MT0', title: 'MT0', name: '0', width: 7, height: 3,\n"
            "  canFlyTo: true, canFlyFrom: true, defaultGround: 'ground',\n"
            "  firstArrive: [], eachArrive: [],\n"
            "  events: { '5,1': [{ type: 'win', reason: 'EQWin' }] },\n"
            "  changeFloor: {}, afterBattle: {}, afterGetItem: {}, afterOpenDoor: {}, autoEvent: {}, cannotMove: {},\n"
            "  map: [\n"
            "    [4, 4, 4, 4, 4, 4, 4],\n"
            "    [4, 0, 57, 1, 1, 0, 4],\n"
            "    [4, 4, 4, 4, 4, 4, 4]\n"
            "  ],\n"
            "  bgmap: [], fgmap: []\n"
            "};\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp) / "project"
            self._copy_base_project_for_stage(src_proj, pdir, data_js=data_js, floors={"MT0": floor_js})
            tower = load_h5mota(str(pdir))
            self.assertTrue(tower.uses_spatial_tools)
            best, _ = solve_tower(tower, seconds=10.0)
            self.assertIsNotNone(best, "ckcz123 earthquake stage should solve")
            records = tower.unpack_route(best)
            tower.verify_records(records, require_economy=True)
            self.assertTrue(any(r["类别"] == "use_break" and r["货币"] == "earthquake" for r in records))

            res = verify_route_with_native_js(tower, records, pdir, libs_dir=self.libs_dir)
            self.assertTrue(
                res["ok"],
                f"ckcz123 earthquake native JS replay failed: {res.get('firstMismatch') or res.get('error')}",
            )
            self.assertTrue(res["winTriggered"])

    def test_facing1_pickaxe_ice_pickaxe_and_freeze_badge_native_js_replay(self):
        self._require_runtime()
        src_proj = PROJECT_ROOT / "datasets" / "local" / "h5_corpus" / "ckcz123__mota-js" / "project"
        if not (src_proj / "items.js").is_file():
            self.skipTest("ckcz123__mota-js corpus project not present")

        # ckcz123 maps.js IDs: 1=yellowWall(canBreak), 4=lava, 6=ice, 35=pickaxe, 37=icePickaxe, 40=freezeBadge
        data_js = (
            "var data_a1e2fb4a_e986_4524_b0da_9b7ba7c0874d = {\n"
            "  main: { floorIds: ['MT0'], images: [], tilesets: [], animates: [], bgms: [], sounds: [], levelChoose: [], equipName: ['武器', '盾牌'], startBgm: null, styles: {} },\n"
            "  firstData: {\n"
            "    title: 'Facing1 Break Stage', name: 'f1_break', version: 'Ver 2.10', floorId: 'MT0',\n"
            "    hero: { name: 'Hero', lv: 1, hp: 1000, atk: 100, def: 100, mdef: 0, money: 0, exp: 0, loc: { direction: 'right', x: 1, y: 1 }, items: { keys: { yellowKey: 0, blueKey: 0, redKey: 0 }, constants: {}, tools: {}, equips: {} }, flags: {}, equipment: [], followers: [] },\n"
            "    startCanvas: [], startText: [], shops: [], levelUp: []\n"
            "  },\n"
            "  values: { lavaDamage: 100, poisonDamage: 10, weakValue: 20, redGem: 3, blueGem: 3, greenGem: 5, redPotion: 100, bluePotion: 250, yellowPotion: 500, greenPotion: 800, breakArmor: 0.9, counterAttack: 0.1, purify: 3, hatred: 2, animateSpeed: 300, moveSpeed: 100, statusCanvasRowsOnMobile: 3, floorChangeTime: 100 },\n"
            "  flags: { enableFloor: true, enableName: false, enableLv: false, enableHPMax: false, enableMana: false, enableMDef: true, enableMoney: true, enableExperience: false, enableLevelUp: false, levelUpLeftMode: false, enableKeys: true, enablePZF: false, enableDebuff: false, enableSkill: false, flyNearStair: true, flyRecordPosition: false, pickaxeFourDirections: false, bigKeyIsBox: false, steelDoorWithoutKey: false, itemFirstText: false, equipboxButton: false, iconInEquipbox: false, enableAddPoint: false, enableNegativeDamage: false, betweenAttackMax: false, useLoop: false, startUsingCanvas: false, statusCanvas: false, displayEnemyDamage: true, displayCritical: true, displayExtraDamage: true, enableGentleClick: true, ignoreChangeFloor: true, canGoDeadZone: false, enableMoveDirectly: true, enableRouteFolding: true, disableShopOnDamage: false, blurFg: false, hideLeftStatusBar: false }\n"
            "};\n"
        )
        # ckcz123 maps.js IDs: 1=yellowWall(canBreak), 4=star(unbreakable), 5=lava, 6=ice, 47=pickaxe, 48=icePickaxe, 54=freezeBadge
        floor_js = (
            "main.floors.MT0 = {\n"
            "  floorId: 'MT0', title: 'MT0', name: '0', width: 11, height: 3,\n"
            "  canFlyTo: true, canFlyFrom: true, defaultGround: 'ground',\n"
            "  firstArrive: [], eachArrive: [],\n"
            "  events: { '9,1': [{ type: 'win', reason: 'F1Win' }] },\n"
            "  changeFloor: {}, afterBattle: {}, afterGetItem: {}, afterOpenDoor: {}, autoEvent: {}, cannotMove: {},\n"
            "  map: [\n"
            "    [4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 4],\n"
            "    [4, 0, 47, 1, 48, 6, 54, 5, 5, 0, 4],\n"
            "    [4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 4]\n"
            "  ],\n"
            "  bgmap: [], fgmap: []\n"
            "};\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp) / "project"
            self._copy_base_project_for_stage(src_proj, pdir, data_js=data_js, floors={"MT0": floor_js})
            tower = load_h5mota(str(pdir))
            best, _ = solve_tower(tower, seconds=10.0)
            self.assertIsNotNone(best, "FACING_1 pickaxe+icePickaxe+freezeBadge stage should solve")
            records = tower.unpack_route(best)
            tower.verify_records(records, require_economy=True)
            used_items = [r["货币"] for r in records if r["类别"] == "use_break"]
            self.assertIn("pickaxe", used_items)
            self.assertIn("icePickaxe", used_items)
            # freezeBadge is cls='constants' (reusable) and clears TWO lava tiles!
            self.assertEqual(used_items.count("freezeBadge"), 2)

            res = verify_route_with_native_js(tower, records, pdir, libs_dir=self.libs_dir)
            self.assertTrue(
                res["ok"],
                f"FACING_1 break native JS replay failed: {res.get('firstMismatch') or res.get('error')}",
            )
            self.assertTrue(res["winTriggered"])

    def test_50f_adj4_pickaxe_snow_and_hp_lt_500_bomb_native_js_replay(self):
        self._require_runtime()
        src_51 = PROJECT_ROOT / "魔塔大集合" / "h5mota" / "51" / "project"
        src_ck = PROJECT_ROOT / "datasets" / "local" / "h5_corpus" / "ckcz123__mota-js" / "project"
        if not (src_51 / "items.js").is_file() or not (src_ck / "functions.js").is_file():
            self.skipTest("51 or ckcz123 reference project not present")

        # Use authentic 51/project/items.js (ADJ_4 pickaxe, ADJ_4 snow reusable, ADJ_4 hp<500 bomb w/ gold+afterBattle)
        data_js = (
            "var data_a1e2fb4a_e986_4524_b0da_9b7ba7c0874d = {\n"
            "  main: { floorIds: ['MT0'], images: [], tilesets: [], animates: [], bgms: [], sounds: [], levelChoose: [], equipName: ['武器', '盾牌'], startBgm: null, styles: {} },\n"
            "  firstData: {\n"
            "    title: '50F ADJ4 Stage', name: 'adj4_50f', version: 'Ver 2.10', floorId: 'MT0',\n"
            "    hero: { name: 'Hero', lv: 1, hp: 1000, atk: 15, def: 10, mdef: 0, money: 0, exp: 0, loc: { direction: 'right', x: 1, y: 2 }, items: { keys: { yellowKey: 0, blueKey: 0, redKey: 0 }, constants: {}, tools: {}, equips: {} }, flags: {}, equipment: [], followers: [] },\n"
            "    startCanvas: [], startText: [], shops: [], levelUp: []\n"
            "  },\n"
            "  values: { lavaDamage: 100, poisonDamage: 10, weakValue: 20, redGem: 3, blueGem: 3, greenGem: 5, redPotion: 100, bluePotion: 250, yellowPotion: 500, greenPotion: 800, breakArmor: 0.9, counterAttack: 0.1, purify: 3, hatred: 2, animateSpeed: 300, moveSpeed: 100, statusCanvasRowsOnMobile: 3, floorChangeTime: 100 },\n"
            "  flags: { enableFloor: true, enableName: false, enableLv: false, enableHPMax: false, enableMana: false, enableMDef: true, enableMoney: true, enableExperience: false, enableLevelUp: false, levelUpLeftMode: false, enableKeys: true, enablePZF: false, enableDebuff: false, enableSkill: false, flyNearStair: true, flyRecordPosition: false, pickaxeFourDirections: false, bigKeyIsBox: false, steelDoorWithoutKey: false, itemFirstText: false, equipboxButton: false, iconInEquipbox: false, enableAddPoint: false, enableNegativeDamage: false, betweenAttackMax: false, useLoop: false, startUsingCanvas: false, statusCanvas: false, displayEnemyDamage: true, displayCritical: true, displayExtraDamage: true, enableGentleClick: true, ignoreChangeFloor: true, canGoDeadZone: false, enableMoveDirectly: true, enableRouteFolding: true, disableShopOnDamage: false, blurFg: false, hideLeftStatusBar: false }\n"
            "};\n"
        )
        # ckcz123 maps.js: 4=star(unbreakable), 1=yellowWall(canBreak), 47=pickaxe, 49=bomb, 201=greenSlime, 202=redSlime
        # Use 51/project/items.js + 51/project/enemys.js (greenSlime hp=35 money=1, redSlime hp=45 money=2)
        floor_js = (
            "main.floors.MT0 = {\n"
            "  floorId: 'MT0', title: 'MT0', name: '0', width: 9, height: 5,\n"
            "  canFlyTo: true, canFlyFrom: true, defaultGround: 'ground',\n"
            "  firstArrive: [], eachArrive: [],\n"
            "  events: { '7,2': [{ type: 'win', reason: '50FWin' }] },\n"
            "  changeFloor: {}, afterBattle: {}, afterGetItem: {}, afterOpenDoor: {}, autoEvent: {}, cannotMove: {},\n"
            "  map: [\n"
            "    [4, 4, 4, 4, 4, 4, 4, 4, 4],\n"
            "    [4, 4, 4, 4, 201, 4, 4, 4, 4],\n"
            "    [4, 0, 47, 1, 0, 202, 0, 0, 4],\n"
            "    [4, 0, 49, 4, 4, 4, 4, 4, 4],\n"
            "    [4, 4, 4, 4, 4, 4, 4, 4, 4]\n"
            "  ],\n"
            "  bgmap: [], fgmap: []\n"
            "};\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp) / "project"
            self._copy_base_project_for_stage(src_ck, pdir, data_js=data_js, floors={"MT0": floor_js})
            # Replace items.js and enemys.js with authentic 50F (51) files!
            (pdir / "items.js").write_text((src_51 / "items.js").read_text(encoding="utf-8-sig"), encoding="utf-8")
            (pdir / "enemys.js").write_text((src_51 / "enemys.js").read_text(encoding="utf-8-sig"), encoding="utf-8")
            tower = load_h5mota(str(pdir))
            self.assertIsNotNone(tower.bomb_spec)
            self.assertEqual(tower.bomb_spec.scope, "ADJ_4")
            self.assertEqual(tower.bomb_spec.pred, "hp_lt")
            self.assertEqual(tower.bomb_spec.hp_lt, 500)
            self.assertTrue(tower.bomb_spec.grant_gold)
            self.assertFalse(tower.bomb_spec.grant_xp)
            self.assertTrue(tower.bomb_spec.run_after_battle)

            best, _ = solve_tower(tower, seconds=10.0)
            self.assertIsNotNone(best, "50F ADJ_4 pickaxe+bomb stage should solve")
            records = tower.unpack_route(best)
            tower.verify_records(records, require_economy=True)
            self.assertTrue(any(r["类别"] == "use_break" and r["货币"] == "pickaxe" for r in records))
            self.assertTrue(any(r["类别"] == "use_bomb" and r["接触方向"] == "self" for r in records))
            # Bombing at (4,2) clears BOTH greenSlime(money=1) and redSlime(money=2) -> gold=3, zero damage!
            self.assertEqual(best.state.hp, 1000)
            self.assertEqual(best.state.gold, 3)

            res = verify_route_with_native_js(tower, records, pdir, libs_dir=self.libs_dir)
            self.assertTrue(
                res["ok"],
                f"50F ADJ_4 bomb+pickaxe native JS replay failed: {res.get('firstMismatch') or res.get('error')}",
            )
            self.assertTrue(res["winTriggered"])
            self.assertEqual(res["finalState"]["money"], 3)

    def test_50f_center_fly3_up_fly_and_down_fly_native_js_replay(self):
        self._require_runtime()
        src_51 = PROJECT_ROOT / "魔塔大集合" / "h5mota" / "51" / "project"
        src_ck = PROJECT_ROOT / "datasets" / "local" / "h5_corpus" / "ckcz123__mota-js" / "project"
        if not (src_51 / "items.js").is_file() or not (src_ck / "functions.js").is_file():
            self.skipTest("51 or ckcz123 reference project not present")

        # Two 5x5 floors: F1 (MT0) and F2 (MT1).
        # Hero starts on MT0 (1,1), picks up centerFly3 (mapped to tile 99 -> grants +3 centerFly) at (2,1).
        # Wall seals off bottom-right of MT0. From (1,1), centerFly teleports to (5-1-1, 5-1-1) = (3,3) on MT0!
        # At MT0 (3,3), hero picks up upFly (tile 42) at (3,2) -> wait: put upFly at (2,3) and downFly (tile 43) on MT1 (3,3)?
        # Better:
        # MT0:
        #   [5, 5, 5, 5, 5]
        #   [5, 0, 99, 5, 5]   <- hero starts (1,1), centerFly3 at (2,1)
        #   [5, 5, 5, 5, 5]    <- impenetrable barrier across row 2
        #   [5, 42, 0, 0, 5]   <- centerFly from (1,1) lands on (3,3); hero walks to (1,3) to pick up upFly(42),
        #   [5, 5, 5, 5, 5]       then uses upFly at (1,3) -> lands on MT1 (1,3)!
        # MT1:
        #   [5, 5, 5, 5, 5]
        #   [5, 5, 5, 0, 5]    <- win at MT1 (3,1) -> wait: from MT1 (1,3), pick up downFly(43) at (2,3) ->
        #   [5, 5, 5, 5, 5]       actually test BOTH upFly AND downFly:
        #   MT1 (1,3) open, (2,3)=downFly(43), (3,3)=0 -> downFly from MT1 (3,1)?
        #   Even cleaner: MT1 has (1,3)=0, (2,3)=43(downFly), (3,3)=5 -> from MT1 (2,3) centerFly to MT1 (2,1)?
        #   Then downFly from MT1 (3,1) to MT0 (3,1) where win is! Let's check MT0 (3,1): sealed cell with win at (3,1)?
        #   Wait: win at MT0 (3,1) is an event so downFly can't land ON (3,1); put empty (3,1) and win at MT0 (3,1)'s neighbor!
        #   Use 7x5 grid:
        #   MT0 (7x5):
        #     row 0: [5,5,5,5,5,5,5]
        #     row 1: [5,0,99,5,0,0,5]   <- hero(1,1), centerFly3(2,1); sealed win room: (4,1)=0, (5,1)=win
        #     row 2: [5,5,5,5,5,5,5]
        #     row 3: [5,42,0,0,0,0,5]   <- centerFly from (1,1) -> (5,3) empty! Walks to (1,3) gets upFly(42), uses upFly at (1,3) -> MT1 (1,3)!
        #     row 4: [5,5,5,5,5,5,5]
        #   MT1 (7x5):
        #     row 0: [5,5,5,5,5,5,5]
        #     row 1: [5,0,0,0,0,0,5]    <- centerFly from MT1 (2,3) -> MT1 (4,1)! From MT1 (4,1) uses downFly -> MT0 (4,1) -> steps right to (5,1) WIN!
        #     row 2: [5,5,5,5,5,5,5]
        #     row 3: [5,0,43,5,5,5,5]   <- lands on MT1 (1,3), gets downFly(43) at (2,3), uses centerFly at (2,3) -> MT1 (4,1)!
        #     row 4: [5,5,5,5,5,5,5]
        #   Check: hero uses centerFly TWICE (from centerFly3's +3 charges), upFly ONCE, downFly ONCE!
        data_js = (
            "var data_a1e2fb4a_e986_4524_b0da_9b7ba7c0874d = {\n"
            "  main: { floorIds: ['MT0', 'MT1'], images: [], tilesets: [], animates: [], bgms: [], sounds: [], levelChoose: [], equipName: ['武器', '盾牌'], startBgm: null, styles: {} },\n"
            "  firstData: {\n"
            "    title: '50F Fly Stage', name: 'fly_50f', version: 'Ver 2.10', floorId: 'MT0',\n"
            "    hero: { name: 'Hero', lv: 1, hp: 1000, atk: 15, def: 10, mdef: 0, money: 0, exp: 0, loc: { direction: 'right', x: 1, y: 1 }, items: { keys: { yellowKey: 0, blueKey: 0, redKey: 0 }, constants: {}, tools: {}, equips: {} }, flags: {}, equipment: [], followers: [] },\n"
            "    startCanvas: [], startText: [], shops: [], levelUp: []\n"
            "  },\n"
            "  values: { lavaDamage: 100, poisonDamage: 10, weakValue: 20, redGem: 3, blueGem: 3, greenGem: 5, redPotion: 100, bluePotion: 250, yellowPotion: 500, greenPotion: 800, breakArmor: 0.9, counterAttack: 0.1, purify: 3, hatred: 2, animateSpeed: 300, moveSpeed: 100, statusCanvasRowsOnMobile: 3, floorChangeTime: 100 },\n"
            "  flags: { enableFloor: true, enableName: false, enableLv: false, enableHPMax: false, enableMana: false, enableMDef: true, enableMoney: true, enableExperience: false, enableLevelUp: false, levelUpLeftMode: false, enableKeys: true, enablePZF: false, enableDebuff: false, enableSkill: false, flyNearStair: true, flyRecordPosition: false, pickaxeFourDirections: false, bigKeyIsBox: false, steelDoorWithoutKey: false, itemFirstText: false, equipboxButton: false, iconInEquipbox: false, enableAddPoint: false, enableNegativeDamage: false, betweenAttackMax: false, useLoop: false, startUsingCanvas: false, statusCanvas: false, displayEnemyDamage: true, displayCritical: true, displayExtraDamage: true, enableGentleClick: true, ignoreChangeFloor: true, canGoDeadZone: false, enableMoveDirectly: true, enableRouteFolding: true, disableShopOnDamage: false, blurFg: false, hideLeftStatusBar: false }\n"
            "};\n"
        )
        mt0_js = (
            "main.floors.MT0 = {\n"
            "  floorId: 'MT0', title: 'MT0', name: '0', width: 7, height: 5,\n"
            "  canFlyTo: true, canFlyFrom: true, defaultGround: 'ground',\n"
            "  firstArrive: [], eachArrive: [],\n"
            "  events: { '5,1': [{ type: 'win', reason: 'FlyWin' }] },\n"
            "  changeFloor: {}, afterBattle: {}, afterGetItem: {}, afterOpenDoor: {}, autoEvent: {}, cannotMove: {},\n"
            "  map: [\n"
            "    [4, 4, 4, 4, 4, 4, 4],\n"
            "    [4, 0, 99, 4, 0, 0, 4],\n"
            "    [4, 4, 4, 4, 4, 4, 4],\n"
            "    [4, 4, 4, 4, 51, 0, 4],\n"
            "    [4, 4, 4, 4, 4, 4, 4]\n"
            "  ],\n"
            "  bgmap: [], fgmap: []\n"
            "};\n"
        )
        mt1_js = (
            "main.floors.MT1 = {\n"
            "  floorId: 'MT1', title: 'MT1', name: '1', width: 7, height: 5,\n"
            "  canFlyTo: true, canFlyFrom: true, defaultGround: 'ground',\n"
            "  firstArrive: [], eachArrive: [],\n"
            "  events: {}, changeFloor: {}, afterBattle: {}, afterGetItem: {}, afterOpenDoor: {}, autoEvent: {}, cannotMove: {},\n"
            "  map: [\n"
            "    [4, 4, 4, 4, 4, 4, 4],\n"
            "    [4, 4, 4, 4, 0, 4, 4],\n"
            "    [4, 4, 4, 4, 4, 4, 4],\n"
            "    [4, 4, 0, 52, 0, 4, 4],\n"
            "    [4, 4, 4, 4, 4, 4, 4]\n"
            "  ],\n"
            "  bgmap: [], fgmap: []\n"
            "};\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp) / "project"
            self._copy_base_project_for_stage(src_ck, pdir, data_js=data_js, floors={"MT0": mt0_js, "MT1": mt1_js})
            (pdir / "items.js").write_text((src_51 / "items.js").read_text(encoding="utf-8-sig"), encoding="utf-8")
            # Register tile 99 -> centerFly3 in maps.js
            maps_txt = (pdir / "maps.js").read_text(encoding="utf-8")
            maps_txt = maps_txt.replace('"47": {', '"99": {"cls": "items", "id": "centerFly3"},\n    "47": {', 1)
            (pdir / "maps.js").write_text(maps_txt, encoding="utf-8")

            tower = load_h5mota(str(pdir))
            best, _ = solve_tower(tower, seconds=10.0)
            self.assertIsNotNone(best, "50F centerFly3+upFly+downFly stage should solve")
            records = tower.unpack_route(best)
            tower.verify_records(records, require_economy=True)
            used_flies = [r["货币"] for r in records if r["类别"] == "use_fly"]
            self.assertEqual(used_flies.count("centerFly"), 2)
            self.assertIn("upFly", used_flies)
            self.assertIn("downFly", used_flies)

            res = verify_route_with_native_js(tower, records, pdir, libs_dir=self.libs_dir)
            self.assertTrue(
                res["ok"],
                f"50F centerFly3+upFly+downFly native JS replay failed: {res.get('firstMismatch') or res.get('error')}",
            )
            self.assertTrue(res["winTriggered"])

    def test_spatial_tool_script_structure_not_hardcoded_and_fail_closed(self):
        from mota.h5_spatial_tools import BreakSpec, extract_spatial_tool_spec
        from mota.ir import UnsupportedTowerError

        src_ck = PROJECT_ROOT / "datasets" / "local" / "h5_corpus" / "ckcz123__mota-js" / "project"
        if not (src_ck / "items.js").is_file():
            self.skipTest("ckcz123__mota-js corpus project not present")

        from mota.adapters.h5mota import _parse_source
        items = _parse_source((src_ck / "items.js").read_text(encoding="utf-8-sig"), "items.js", "items")

        # 1. Renaming pickaxe -> customWallCrusher with identical script MUST still extract BreakSpec
        renamed = extract_spatial_tool_spec("customWallCrusher", dict(items["pickaxe"]))
        self.assertIsInstance(renamed, BreakSpec)
        self.assertEqual(renamed.item_id, "customWallCrusher")
        self.assertEqual(renamed.scope, "FACING_1")
        self.assertEqual(renamed.target_filter, "canBreak")

        # 2. Tampering script of pickaxe/bomb/centerFly/earthquake with stat side-effect MUST Fail-Closed
        for tid in ("pickaxe", "bomb", "centerFly", "earthquake"):
            tampered = dict(items[tid])
            tampered["useItemEffect"] = "core.status.hero.atk += 5;\n" + str(tampered["useItemEffect"])
            self.assertIsNone(
                extract_spatial_tool_spec(tid, tampered),
                f"Tampered {tid} script must fail closed",
            )

        # 3. Full adapter load on a tampered earthquake tower MUST raise UnsupportedTowerError
        data_js = (
            "var data_a1e2fb4a_e986_4524_b0da_9b7ba7c0874d = {\n"
            "  main: { floorIds: ['MT0'], images: [], tilesets: [], animates: [], bgms: [], sounds: [], levelChoose: [], equipName: ['武器', '盾牌'], startBgm: null, styles: {} },\n"
            "  firstData: { title: 'Tampered EQ', name: 'bad_eq', version: 'Ver 2.10', floorId: 'MT0', hero: { name: 'Hero', lv: 1, hp: 1000, atk: 10, def: 10, mdef: 0, money: 0, exp: 0, loc: { direction: 'right', x: 1, y: 1 }, items: { keys: { yellowKey: 0, blueKey: 0, redKey: 0 }, constants: {}, tools: {}, equips: {} }, flags: {}, equipment: [], followers: [] }, startCanvas: [], startText: [], shops: [], levelUp: [] },\n"
            "  values: { lavaDamage: 100, poisonDamage: 10, weakValue: 20, redGem: 3, blueGem: 3, greenGem: 5, redPotion: 100, bluePotion: 250, yellowPotion: 500, greenPotion: 800, breakArmor: 0.9, counterAttack: 0.1, purify: 3, hatred: 2, animateSpeed: 300, moveSpeed: 100, statusCanvasRowsOnMobile: 3, floorChangeTime: 100 },\n"
            "  flags: { enableFloor: true, enableName: false, enableLv: false, enableHPMax: false, enableMana: false, enableMDef: true, enableMoney: true, enableExperience: false, enableLevelUp: false, levelUpLeftMode: false, enableKeys: true, enablePZF: false, enableDebuff: false, enableSkill: false, flyNearStair: true, flyRecordPosition: false, pickaxeFourDirections: false, bigKeyIsBox: false, steelDoorWithoutKey: false, itemFirstText: false, equipboxButton: false, iconInEquipbox: false, enableAddPoint: false, enableNegativeDamage: false, betweenAttackMax: false, useLoop: false, startUsingCanvas: false, statusCanvas: false, displayEnemyDamage: true, displayCritical: true, displayExtraDamage: true, enableGentleClick: true, ignoreChangeFloor: true, canGoDeadZone: false, enableMoveDirectly: true, enableRouteFolding: true, disableShopOnDamage: false, blurFg: false, hideLeftStatusBar: false }\n"
            "};\n"
        )
        floor_js = (
            "main.floors.MT0 = { floorId: 'MT0', title: 'MT0', name: '0', width: 5, height: 3, canFlyTo: true, canFlyFrom: true, defaultGround: 'ground', firstArrive: [], eachArrive: [], events: { '3,1': [{ type: 'win', reason: 'W' }] }, changeFloor: {}, afterBattle: {}, afterGetItem: {}, afterOpenDoor: {}, autoEvent: {}, cannotMove: {}, map: [[4,4,4,4,4],[4,0,57,0,4],[4,4,4,4,4]], bgmap: [], fgmap: [] };\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp) / "project"
            self._copy_base_project_for_stage(src_ck, pdir, data_js=data_js, floors={"MT0": floor_js})
            itxt = (pdir / "items.js").read_text(encoding="utf-8")
            itxt = itxt.replace(
                "var indexes = [];",
                "core.status.hero.atk += 5; var indexes = [];",
                1,
            )
            (pdir / "items.js").write_text(itxt, encoding="utf-8")
            with self.assertRaises(UnsupportedTowerError):
                load_h5mota(str(pdir))

    def test_h5mota_51_wave1_1f_to_10f_solve_and_native_js_replay(self):
        """Wave 1 milestone: classic 50F (h5mota_51) 1F->10F slice solves and passes 100% native Node.js mota-js replay."""
        root51 = PROJECT_ROOT / "魔塔大集合" / "h5mota" / "51"
        proj51 = root51 / "project"
        if not proj51.is_dir():
            self.skipTest("Local h5mota 51 corpus not present")
        if not self.node_exe:
            self.skipTest("Node.js executable not available")
        tower = load_h5mota(root51, max_floor_id="MT10")
        self.assertEqual(tower.metadata.get("max_floor_id"), "MT10")
        self.assertTrue(tower.metadata.get("start_choices"))
        self.assertTrue(tower.uses_temp_cell_locks)
        self.assertTrue(any(e.kind == "stat_reset" for e in tower.events))
        self.assertTrue(any(e.kind == "pct_stat" for e in tower.events))
        sol, _ = solve_tower(tower, width=60, seconds=40.0)
        self.assertIsNotNone(sol, "h5mota_51 MT10 slice must solve within budget")
        recs = tower.unpack_route(sol)
        fin, counts, min_hp = tower.verify_records(recs, require_economy=True)
        self.assertGreaterEqual(min_hp, 1)
        self.assertGreaterEqual(counts.get("monster", 0), 50)
        self.assertGreaterEqual(counts.get("shop", 0), 1)
        res = verify_route_with_native_js(tower, recs, proj51, timeout=45)
        self.assertTrue(
            res["ok"],
            f"h5mota_51 MT10 native JS replay mismatch: {res.get('firstMismatch') or res.get('error')}",
        )
        self.assertEqual(res["stepsExecuted"], len(recs))
        self.assertIsNone(res.get("firstMismatch"))
        self.assertEqual(res["finalState"]["hp"], int(fin.hp))
        self.assertEqual(res["finalState"]["atk"], int(fin.attack))
        self.assertEqual(res["finalState"]["def"], int(fin.defense))
        self.assertEqual(res["finalState"]["money"], int(fin.gold))

    def test_h5mota_51_wave1_1f_to_20f_load_mechanics_and_reachability(self):
        """Wave 1 milestone: classic 50F (h5mota_51) 1F->20F slice compiles all deterministic mechanics cleanly."""
        root51 = PROJECT_ROOT / "魔塔大集合" / "h5mota" / "51"
        if not (root51 / "project").is_dir():
            self.skipTest("Local h5mota 51 corpus not present")
        tower = load_h5mota(root51, max_floor_id="MT20")
        self.assertEqual(tower.metadata.get("max_floor_id"), "MT20")
        self.assertEqual(len(tower.shops), 3)
        self.assertTrue(tower.metadata.get("fake_wall_shop_cells"))
        self.assertTrue(tower.metadata.get("fake_wall_item_cells"))
        self.assertTrue(tower.metadata.get("pct_stat_choices"))
        self.assertTrue(tower.uses_temp_cell_locks)
        self.assertTrue(tower.uses_cross_state)
        self.assertIn(tower.exit_at, tower.cells)
        self.assertEqual(tower.exit_at[0], tower.metadata["floor_ids"]["MT20"])

    def test_wave2_jump_shoes_solve_and_native_js_replay(self):
        """Wave 2: JumpSpec (5cengxiaota9 jumpShoes script) solves, verifies economy, and passes native Node.js mota-js replay."""
        import json
        from mota.h5_spatial_tools import JumpSpec, extract_spatial_tool_spec
        from mota.adapters.h5mota import _parse_source

        src_ck = PROJECT_ROOT / "datasets" / "local" / "h5_corpus" / "ckcz123__mota-js" / "project"
        src_5c = PROJECT_ROOT / "魔塔大集合" / "h5mota" / "5cengxiaota9" / "5层小塔9" / "project"
        if not (src_ck / "items.js").is_file() or not (src_5c / "items.js").is_file():
            self.skipTest("Local ckcz123__mota-js or 5cengxiaota9 corpus not present")
        if not self.node_exe:
            self.skipTest("Node.js executable not available")

        items_5c = _parse_source((src_5c / "items.js").read_text(encoding="utf-8-sig"), "items.js", "items")
        renamed_spec = extract_spatial_tool_spec("customLeapBoots", dict(items_5c["jumpShoes"]))
        self.assertIsInstance(renamed_spec, JumpSpec)
        self.assertEqual(renamed_spec.item_id, "customLeapBoots")
        self.assertEqual(renamed_spec.distance, 2)
        self.assertFalse(renamed_spec.reusable)

        data_js = (
            "var data_a1e2fb4a_e986_4524_b0da_9b7ba7c0874d = {\n"
            "  main: { floorIds: ['MT0'], images: [], tilesets: [], animates: [], bgms: [], sounds: [], levelChoose: [], equipName: ['武器', '盾牌'], startBgm: null, styles: {} },\n"
            "  firstData: { title: 'JumpShoes Stage', name: 'jump_stage', version: 'Ver 2.10', floorId: 'MT0', hero: { name: 'Hero', lv: 1, hp: 1000, atk: 10, def: 10, mdef: 0, money: 0, exp: 0, loc: { direction: 'right', x: 1, y: 1 }, items: { keys: { yellowKey: 0, blueKey: 0, redKey: 0 }, constants: {}, tools: { jumpShoes: 1 }, equips: {} }, flags: {}, equipment: [], followers: [] }, startCanvas: [], startText: [], shops: [], levelUp: [] },\n"
            "  values: { lavaDamage: 100, poisonDamage: 10, weakValue: 20, redGem: 3, blueGem: 3, greenGem: 5, redPotion: 100, bluePotion: 250, yellowPotion: 500, greenPotion: 800, breakArmor: 0.9, counterAttack: 0.1, purify: 3, hatred: 2, animateSpeed: 300, moveSpeed: 100, statusCanvasRowsOnMobile: 3, floorChangeTime: 100 },\n"
            "  flags: { enableFloor: true, enableName: false, enableLv: false, enableHPMax: false, enableMana: false, enableMDef: true, enableMoney: true, enableExperience: false, enableLevelUp: false, levelUpLeftMode: false, enableKeys: true, enablePZF: false, enableDebuff: false, enableSkill: false, flyNearStair: true, flyRecordPosition: false, pickaxeFourDirections: false, bigKeyIsBox: false, steelDoorWithoutKey: false, itemFirstText: false, equipboxButton: false, iconInEquipbox: false, enableAddPoint: false, enableNegativeDamage: false, betweenAttackMax: false, useLoop: false, startUsingCanvas: false, statusCanvas: false, displayEnemyDamage: true, displayCritical: true, displayExtraDamage: true, enableGentleClick: true, ignoreChangeFloor: true, canGoDeadZone: false, enableMoveDirectly: true, enableRouteFolding: true, disableShopOnDamage: false, blurFg: false, hideLeftStatusBar: false }\n"
            "};\n"
        )
        # Solid wall at x=2 (tile 4=wall); hero at (1,1) jumps right by 2 to (3,1), then steps to win at (4,1)
        mt0_js = (
            "main.floors.MT0 = { floorId: 'MT0', title: 'MT0', name: '0', width: 6, height: 3, canFlyTo: true, canFlyFrom: true, defaultGround: 'ground', firstArrive: [], eachArrive: [], events: { '4,1': [{ type: 'win', reason: 'W' }] }, changeFloor: {}, afterBattle: {}, afterGetItem: {}, afterOpenDoor: {}, autoEvent: {}, cannotMove: {}, map: [[4,4,4,4,4,4],[4,0,4,0,0,4],[4,4,4,4,4,4]], bgmap: [], fgmap: [] };\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp) / "project"
            self._copy_base_project_for_stage(src_ck, pdir, data_js=data_js, floors={"MT0": mt0_js})
            ck_items_txt = (pdir / "items.js").read_text(encoding="utf-8-sig")
            ck_items_obj = _parse_source(ck_items_txt, "items.js", "items")
            ck_items_obj["jumpShoes"] = dict(items_5c["jumpShoes"])
            eq_idx = ck_items_txt.index("=")
            (pdir / "items.js").write_text(
                ck_items_txt[: eq_idx + 1] + "\n" + json.dumps(ck_items_obj, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )

            tower = load_h5mota(str(pdir))
            sol, _ = solve_tower(tower, seconds=10.0)
            self.assertIsNotNone(sol, "JumpShoes stage must solve")
            recs = tower.unpack_route(sol)
            fin, _, min_hp = tower.verify_records(recs, require_economy=True)
            self.assertEqual(int(fin.hp), 1000)
            self.assertGreaterEqual(min_hp, 1)
            self.assertTrue(any(r["类别"] == "use_jump" and r["货币"] == "jumpShoes" for r in recs))

            res = verify_route_with_native_js(tower, recs, pdir, libs_dir=self.libs_dir)
            self.assertTrue(
                res["ok"],
                f"JumpShoes native JS replay failed: {res.get('firstMismatch') or res.get('error')}",
            )
            self.assertTrue(res["winTriggered"])
            self.assertEqual(res["stepsExecuted"], len(recs))

    def test_wave2_open_floor_doors_bigkey_solve_and_native_js_replay(self):
        """Wave 2: OpenFloorDoorsSpec (h5mota_51 bigKey script) solves, verifies economy, and passes native Node.js mota-js replay."""
        from mota.h5_spatial_tools import OpenFloorDoorsSpec, extract_spatial_tool_spec
        from mota.adapters.h5mota import _parse_source

        src_ck = PROJECT_ROOT / "datasets" / "local" / "h5_corpus" / "ckcz123__mota-js" / "project"
        src_51 = PROJECT_ROOT / "魔塔大集合" / "h5mota" / "51" / "project"
        if not (src_ck / "items.js").is_file() or not (src_51 / "items.js").is_file():
            self.skipTest("Local ckcz123__mota-js or h5mota 51 corpus not present")
        if not self.node_exe:
            self.skipTest("Node.js executable not available")

        items_51 = _parse_source((src_51 / "items.js").read_text(encoding="utf-8-sig"), "items.js", "items")
        renamed_spec = extract_spatial_tool_spec("customMasterKey", dict(items_51["bigKey"]))
        self.assertIsInstance(renamed_spec, OpenFloorDoorsSpec)
        self.assertEqual(renamed_spec.item_id, "customMasterKey")
        self.assertEqual(renamed_spec.door_color, 0)
        self.assertFalse(renamed_spec.reusable)

        data_js = (
            "var data_a1e2fb4a_e986_4524_b0da_9b7ba7c0874d = {\n"
            "  main: { floorIds: ['MT0'], images: [], tilesets: [], animates: [], bgms: [], sounds: [], levelChoose: [], equipName: ['武器', '盾牌'], startBgm: null, styles: {} },\n"
            "  firstData: { title: 'BigKey Stage', name: 'bigkey_stage', version: 'Ver 2.10', floorId: 'MT0', hero: { name: 'Hero', lv: 1, hp: 1000, atk: 10, def: 10, mdef: 0, money: 0, exp: 0, loc: { direction: 'right', x: 1, y: 1 }, items: { keys: { yellowKey: 0, blueKey: 0, redKey: 0 }, constants: {}, tools: { bigKey: 1 }, equips: {} }, flags: {}, equipment: [], followers: [] }, startCanvas: [], startText: [], shops: [], levelUp: [] },\n"
            "  values: { lavaDamage: 100, poisonDamage: 10, weakValue: 20, redGem: 3, blueGem: 3, greenGem: 5, redPotion: 100, bluePotion: 250, yellowPotion: 500, greenPotion: 800, breakArmor: 0.9, counterAttack: 0.1, purify: 3, hatred: 2, animateSpeed: 300, moveSpeed: 100, statusCanvasRowsOnMobile: 3, floorChangeTime: 100 },\n"
            "  flags: { enableFloor: true, enableName: false, enableLv: false, enableHPMax: false, enableMana: false, enableMDef: true, enableMoney: true, enableExperience: false, enableLevelUp: false, levelUpLeftMode: false, enableKeys: true, enablePZF: false, enableDebuff: false, enableSkill: false, flyNearStair: true, flyRecordPosition: false, pickaxeFourDirections: false, bigKeyIsBox: false, steelDoorWithoutKey: false, itemFirstText: false, equipboxButton: false, iconInEquipbox: false, enableAddPoint: false, enableNegativeDamage: false, betweenAttackMax: false, useLoop: false, startUsingCanvas: false, statusCanvas: false, displayEnemyDamage: true, displayCritical: true, displayExtraDamage: true, enableGentleClick: true, ignoreChangeFloor: true, canGoDeadZone: false, enableMoveDirectly: true, enableRouteFolding: true, disableShopOnDamage: false, blurFg: false, hideLeftStatusBar: false }\n"
            "};\n"
        )
        # Two yellowDoors (tile 81) at x=2 and x=3; hero has 0 yellowKey and 1 bigKey -> opens both doors at once
        mt0_js = (
            "main.floors.MT0 = { floorId: 'MT0', title: 'MT0', name: '0', width: 6, height: 3, canFlyTo: true, canFlyFrom: true, defaultGround: 'ground', firstArrive: [], eachArrive: [], events: { '4,1': [{ type: 'win', reason: 'W' }] }, changeFloor: {}, afterBattle: {}, afterGetItem: {}, afterOpenDoor: {}, autoEvent: {}, cannotMove: {}, map: [[4,4,4,4,4,4],[4,0,81,81,0,4],[4,4,4,4,4,4]], bgmap: [], fgmap: [] };\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp) / "project"
            self._copy_base_project_for_stage(src_ck, pdir, data_js=data_js, floors={"MT0": mt0_js})
            (pdir / "items.js").write_text((src_51 / "items.js").read_text(encoding="utf-8-sig"), encoding="utf-8")

            tower = load_h5mota(str(pdir))
            sol, _ = solve_tower(tower, seconds=10.0)
            self.assertIsNotNone(sol, "BigKey stage must solve")
            recs = tower.unpack_route(sol)
            fin, _, min_hp = tower.verify_records(recs, require_economy=True)
            self.assertEqual(int(fin.hp), 1000)
            self.assertGreaterEqual(min_hp, 1)
            self.assertTrue(any(r["类别"] == "use_open_floor_doors" and r["货币"] == "bigKey" for r in recs))

            res = verify_route_with_native_js(tower, recs, pdir, libs_dir=self.libs_dir)
            self.assertTrue(
                res["ok"],
                f"BigKey native JS replay failed: {res.get('firstMismatch') or res.get('error')}",
            )
            self.assertTrue(res["winTriggered"])
            self.assertEqual(res["stepsExecuted"], len(recs))

    def test_h5mota_51_wave2_full_51_floors_load_and_5cengxiaota9_boundary(self):
        """Wave 2 milestone: full 51-floor h5mota_51 loads cleanly and 5cengxiaota9 advances past jumpShoes/fly to light."""
        from mota.h5_spatial_tools import OpenFloorDoorsSpec
        from mota.ir import UnsupportedTowerError

        root51 = PROJECT_ROOT / "魔塔大集合" / "h5mota" / "51"
        if not (root51 / "project").is_dir():
            self.skipTest("Local h5mota 51 corpus not present")

        tower = load_h5mota(root51)
        self.assertEqual(len(tower.metadata["floor_ids"]), 51)
        self.assertEqual(len(tower.shops), 6)
        self.assertEqual(tower.exit_at, (51, 6, 5))
        self.assertTrue(any(isinstance(sp, OpenFloorDoorsSpec) for sp in tower.spatial_tool_defs))
        self.assertTrue(any(e.kind == "gauntlet" for e in tower.events))
        self.assertTrue(bool(tower.conditional_enemy_mutations))
        self.assertTrue(bool(tower.event_forbid_prereqs))

        proj_5c = PROJECT_ROOT / "魔塔大集合" / "h5mota" / "5cengxiaota9" / "5层小塔9" / "project"
        if proj_5c.is_dir():
            with self.assertRaises(UnsupportedTowerError) as ctx:
                load_h5mota(proj_5c)
            self.assertIn("light", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()

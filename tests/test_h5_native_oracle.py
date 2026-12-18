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


if __name__ == "__main__":
    unittest.main()

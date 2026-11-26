import tempfile
import unittest
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from mota.adapters import load_h5mota, screen_h5mota_project
from mota.adapters.h5mota import _STANDARD_FUNCTIONS_SHA256, _STANDARD_PLUGIN_BODIES
from mota.ir import UnsupportedTowerError
from mota.static_solver import solve_tower


OFFICIAL_INIT = (
    "function () {\n\t\tthis._afterLoadResources = function () {\n"
    "\t\t\t// 本函数将在所有资源加载完毕后，游戏开启前被执行\n\t\t}\n\t}"
)


class H5motaAdapterTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.project = self.root / "project"
        (self.project / "floors").mkdir(parents=True)
        self.write("data.js", """
            /* Template data */ var data_fixture = {
              main: {floorIds: ['F1', 'F2']},
              firstData: {
                title: '合成塔 // URL https://example.test /* text */',
                floorId: 'F1', // initial floor
                hero: {loc: {x: 0, y: 0}, hp: 20, atk: 3, def: 2, mdef: 1,
                       money: 1, exp: 2, items: {tools: {blueKey: 1}}},
                startText: ['Math.random() appears in dialogue only'],
              },
              values: {redGem: 1, redPotion: 4,},
            }; // trailing comment
        """)
        self.write("enemys.js", """var enemys_fixture = {
            slime: {name: '守卫', hp: 4, atk: 3, def: 0, money: 9, exp: 4,
                    special: [1, 2, 4,]},
            boss: {name: '魔王', hp: 6, atk: 9, def: 7, special: 0},
        };""")
        self.write("items.js", """var items_fixture = {
            yellowKey: {cls: 'tools', name: '黄钥匙'},
            blueKey: {cls: 'tools', name: '蓝钥匙'},
            redGem: {cls: 'items', name: '红宝石',
                     itemEffect: 'core.status.hero.atk += core.values.redGem * core.status.thisMap.ratio'},
            redPotion: {cls: 'items', name: '红血瓶'},
        };""")
        self.write("maps.js", """var maps_fixture = {
            1: {cls: 'terrains', id: 'yellowWall'},
            21: {cls: 'items', id: 'yellowKey'},
            27: {cls: 'items', id: 'redPotion'},
            31: {cls: 'items', id: 'redGem'},
            81: {cls: 'animates', id: 'yellowDoor', trigger: 'openDoor',
                 doorInfo: {keys: {yellowKey: 1}}},
            87: {cls: 'terrains', id: 'upFloor', canPass: true},
            88: {cls: 'terrains', id: 'downFloor', canPass: true},
            101: {cls: 'npcs', id: 'moneyShop'},
            201: {cls: 'enemys', id: 'slime'},
            202: {cls: 'enemys', id: 'boss'},
        };""")
        self.write("floors/F1.js", """main.floors.F1 = {
            floorId: 'F1', width: 7, height: 2, ratio: 2,
            map: [[0,21,81,31,27,201,87], [1,1,1,1,1,101,1]],
            events: {'5,1': [{type: 'choices', choices: [{
                text: '攻击+4', need: 'status:money >= 10', action: [
                    {type: 'setValue', name: 'status:money', operator: '-=', value: '10'},
                    {type: 'setValue', name: 'status:atk', operator: '+=', value: '4'},
                ],
            }]}]},
            changeFloor: {'6,0': {floorId: ':next', stair: 'downFloor'}},
        };""")
        self.write("floors/F2.js", """main.floors['F2'] = {
            floorId: 'F2', width: 2, height: 1, map: [[88, 202]],
            changeFloor: {'0,0': {floorId: 'F1', loc: [6,0]}},
            afterBattle: {'1,0': ['胜利！', {type: 'win'}]},
        };""")
        self.write("events.js", "var events_fixture = {commonEvent: {}};")
        self.write("plugins.js", "var plugins_fixture = {init: function () { /* no-op */ },};")

    def write(self, name, source):
        (self.project / name).write_text(source, encoding="utf-8")

    def edit(self, name, old, new):
        source = (self.project / name).read_text(encoding="utf-8")
        self.assertIn(old, source)
        self.write(name, source.replace(old, new, 1))

    def assert_unsupported(self, reason):
        audit = screen_h5mota_project(self.root)
        self.assertEqual(audit["tier"], "S2_gimmick_or_unsupported", audit)
        self.assertRegex(" ".join(audit["gimmick_reasons"]), reason)
        with self.assertRaisesRegex(UnsupportedTowerError, reason):
            load_h5mota(self.root)

    def test_screens_loads_solves_and_verifies(self):
        audit = screen_h5mota_project(self.root)
        self.assertEqual(audit["tier"], "S1_classic_static", audit)
        self.assertEqual((audit["playable_maps"], audit["monsters_total"], audit["shops_count"]), (2, 2, 1))
        self.assertEqual((audit["keys_total"], audit["doors_total"], audit["gems_count"], audit["potions_count"]), (1, 1, 1, 1))
        self.assertTrue(audit["has_ending"])
        tower = load_h5mota(self.project)
        self.assertEqual(tower.initial.keys, (0, 1, 0, 0))
        self.assertEqual((tower.initial.gold, tower.initial.xp, tower.initial.ward), (1, 2, 1))
        solution, _ = solve_tower(tower, seconds=1, width=80)
        self.assertIsNotNone(solution)
        records = list(tower.replay(solution))
        final, counts, lowest = tower.verify_records(records)
        self.assertEqual(final, solution.state)
        self.assertEqual(counts, {"monster": 2, "stat": 1, "shop": 1})
        self.assertEqual((final.hp, final.attack, final.gold, final.xp, lowest), (10, 9, 0, 6, 10))
        self.assertIn("魔王", [event.name for event in tower.events])

    def test_linear_experience_shop_counter_uses_initial_flag(self):
        self.edit("data.js", "money: 1, exp: 2,", "money: 1, exp: 15, flags: {buys: 1},")
        self.edit("floors/F1.js", "status:money >= 10", "status:exp >= 3 + 2 * flag:buys")
        self.edit("floors/F1.js", "name: 'status:money', operator: '-=', value: '10'",
                  "name: 'status:exp', operator: '-=', value: '3+flag:buys*2'")
        self.edit("floors/F1.js", "{type: 'setValue', name: 'status:atk'",
                  "{type: 'setValue', name: 'flag:buys', operator: '+=', value: '1'},\n"
                  "{type: 'setValue', name: 'status:atk'")
        audit = screen_h5mota_project(self.root)
        self.assertEqual(audit["tier"], "S1_classic_static", audit)
        tower = load_h5mota(self.root)
        shop, = tower.shops
        self.assertEqual((shop.currency, shop.pricing), ("xp", ("linear", 3, 2)))
        self.assertEqual(shop.price(0, tower.initial.shop_counts), 5)
        next_state = tower.resolve_shop(tower.initial, 0, 0, tower.initial.at)
        self.assertEqual((next_state.xp, shop.price(0, next_state.shop_counts)), (10, 7))

    def test_explicit_objective_and_s0_without_a_shop(self):
        self.edit("floors/F1.js", "type: 'choices'", "type: 'comment'")
        self.edit("floors/F2.js", "{type: 'win'}", "{type: 'comment'}")
        audit = screen_h5mota_project(self.root)
        self.assertEqual(audit["tier"], "S0_pure_static", audit)
        self.assertFalse(audit["has_ending"])
        with self.assertRaisesRegex(UnsupportedTowerError, "objective"):
            load_h5mota(self.root)
        tower = load_h5mota(self.root, objective=("F1", 5, 0))
        solution, _ = solve_tower(tower, seconds=1, width=80)
        self.assertIsNotNone(solution)
        self.assertEqual(tower.verify_records(list(tower.replay(solution)))[0].at, tower.exit_at)

    def test_rejects_nonempty_plugin(self):
        self.write("plugins.js", "var plugins_fixture = {init: function () { core.setFlag('mode', 1); }};")
        self.assert_unsupported(r"plugins\.js")

    def test_accepts_official_plugin_body_across_outer_format_and_crlf(self):
        script = f'/* prefix */ var plugins_fixture = {{ "init": {OFFICIAL_INIT}, spare: null }};'
        (self.project / "plugins.js").write_bytes(script.replace("\n", "\r\n").encode("utf-8-sig"))
        self.assertEqual(screen_h5mota_project(self.root)["tier"], "S1_classic_static")

    def test_rejects_unrecognized_plugin_keys_and_modified_approved_body(self):
        for body in (
            f"drawLight: {OFFICIAL_INIT}",
            f"init: {OFFICIAL_INIT.replace('this._afterLoadResources', 'core.getDamageInfo')}",
            "unknown: function () {}",
            "statusBar: function () { core.ui.updateStatusBar = function () {}; }",
            "override: function () { core.enemys.getDamageInfo = function () {}; }",
            "checkBlock: function () { return Math.random(); }",
        ):
            with self.subTest(body=body):
                self.write("plugins.js", f"var plugins_fixture = {{{body}}};")
                self.assert_unsupported(r"plugins\.js")

    def test_rejects_plugins_outside_single_object_grammar(self):
        for script in (
            "",
            "var plugins_fixture = {init: null, 'init': null};",
            r"var plugins_fixture = {init: null, '\u0069nit': null};",
            "var plugins_fixture = {['init']: null};",
            "var plugins_fixture = {...source};",
            "var plugins_fixture = {__proto__: null};",
            "var plugins_fixture = {}; core.setFlag('x', 1);",
            "var plugins_fixture = {}; // comment\u2028core.setFlag('x', 1);",
        ):
            with self.subTest(script=script):
                self.write("plugins.js", script)
                self.assert_unsupported(r"parse_error:plugins\.js")

    def test_accepts_v28_default_functions_fingerprint(self):
        digest = "39db1e691274723cfbb76cb5af313451b5a93ca613be96395e57fa8ffdde3c75"
        self.assertIn(digest, _STANDARD_FUNCTIONS_SHA256)
        self.write("functions.js", "var functions_fixture = {enemys: {getDamageInfo: function () {}}};")
        with patch("mota.adapters.h5mota.functions_digest", return_value=digest):
            self.assertEqual(screen_h5mota_project(self.root)["tier"], "S1_classic_static")
            self.assertEqual(load_h5mota(self.root).metadata["engine"], "h5mota")

    def setup_open_shop(self, *, visited=False, quick=False, currency="money"):
        # The project has a shop entry. Stub its exact approved fingerprint offline.
        body = "function () { this.openShop = function () {}; }"
        plugin = len(body), sha256(body.encode()).hexdigest()
        patcher = patch.dict(_STANDARD_PLUGIN_BODIES, {"shop": plugin})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.write("plugins.js", f"var plugins_fixture = {{shop: {body}}};")
        self.edit("data.js", "floorId: 'F1', // initial floor", """floorId: 'F1',
          shops: [{id: 'statShop', mustEnable: true, choices: [{
            text: '攻击+4', need: 'status:CURRENCY >= PRICE', action: [
              {type: 'setValue', name: 'status:CURRENCY', operator: '-=', value: 'PRICE'},
              {type: 'setValue', name: 'status:atk', operator: '+=', value: '4'},
            ],
          }]}],""".replace("CURRENCY", currency).replace("PRICE", "6" if currency == "exp" else "10"))
        if visited:
            self.edit("data.js", "money: 1, exp: 2,", "money: 1, exp: 2, flags: {__shops__: {statShop: {visited: true}}},")
        for floor in ("F1", "F2"):
            self.edit(f"floors/{floor}.js", "height:", f"canUseQuickShop: {str(quick).lower()}, height:")
        source = (self.project / "floors/F1.js").read_text(encoding="utf-8")
        start, end = source.index("events:"), source.index("changeFloor:")
        self.write("floors/F1.js", source[:start] + "events: {'5,1': [{type: 'openShop', id: 'statShop', open: true}]},\n" + source[end:])

    def test_open_shop_with_quick_shopping_disabled_solves_and_replays(self):
        self.setup_open_shop()
        tower = load_h5mota(self.root)
        shop, = tower.shops
        self.assertEqual((shop.remote, shop.at), (False, (1, 5, 1)))
        solution, _ = solve_tower(tower, seconds=1, width=80)
        self.assertIsNotNone(solution)
        final, counts, lowest = tower.verify_records(list(tower.replay(solution)))
        self.assertEqual((final.hp, counts["shop"], lowest), (10, 1, 10))

    def test_open_shop_already_enabled_is_one_remote_experience_shop(self):
        self.setup_open_shop(visited=True, quick=True, currency="exp")
        tower = load_h5mota(self.root)
        shop, = tower.shops
        self.assertEqual((shop.remote, shop.currency), (True, "xp"))
        solution, _ = solve_tower(tower, seconds=1, width=80)
        self.assertIsNotNone(solution)
        final, counts, _ = tower.verify_records(list(tower.replay(solution)))
        self.assertEqual((final.xp, counts["shop"]), (0, 1))

    def test_rejects_open_shop_that_adds_remote_permission_or_has_mixed_floor_permissions(self):
        self.setup_open_shop(quick=True)
        self.assert_unsupported("dynamically unlocks quick shopping")
        self.edit("data.js", "money: 1, exp: 2,", "money: 1, exp: 2, flags: {__shops__: {statShop: {visited: true}}},")
        self.edit("floors/F2.js", "canUseQuickShop: true", "canUseQuickShop: false")
        self.assert_unsupported("availability varies by floor")

    def test_open_shop_rejects_key_trading_level_up_and_multiple_counters(self):
        self.setup_open_shop()
        data = (self.project / "data.js").read_text(encoding="utf-8")
        effect = "name: 'status:atk', operator: '+=', value: '4'"
        for name, new, reason in (
            ("keys", "name: 'item:yellowKey', operator: '+=', value: '1'", "key trading"),
            ("level", "name: 'status:lv', operator: '+=', value: '1'", "status:lv"),
            ("counters", "name: 'flag:one', operator: '+=', value: '1'}, "
             "{type: 'setValue', name: 'flag:two', operator: '+=', value: '1'", "flag:two"),
        ):
            with self.subTest(mode=name):
                self.write("data.js", data.replace(effect, new, 1))
                self.assert_unsupported(reason)

    def test_rejects_custom_combat_hook(self):
        self.write("functions.js", "var functions_fixture = {enemys: {getDamageInfo: function () { return 0; }}};")
        self.assert_unsupported("getDamageInfo")

    def test_accepts_standard_functions_but_rejects_a_changed_combat_formula(self):
        source = (
            "var functions_fixture = {\n"
            "  enemys: {getDamageInfo: function () { return {damage: 7}; }},\n"
            "  events: {changingFloor: function () { playMusic(Math.random()); }},\n"
            "};"
        )
        digest = sha256(source.encode("utf-8")).hexdigest()
        path = self.project / "functions.js"
        path.write_bytes((source.replace("\n", "\r\n") + "\r\n").encode("utf-8-sig"))
        with patch("mota.adapters.h5mota._STANDARD_FUNCTIONS_SHA256", {digest}):
            audit = screen_h5mota_project(self.root)
            self.assertEqual(audit["tier"], "S1_classic_static", audit)
            self.assertFalse(audit["has_combat_rng"])
            self.assertEqual(load_h5mota(self.root).metadata["engine"], "h5mota")
            self.edit("functions.js", "damage: 7", "damage: 0")
            self.assert_unsupported("getDamageInfo")

    def test_rejects_rng_in_event(self):
        self.edit("floors/F2.js", "{type: 'win'}", "{type: 'function', function: 'function(){ Math /* RNG */ . random(); }'}")
        self.assert_unsupported("rng")

    def test_rejects_dynamic_event_and_unsupported_monster_special(self):
        self.edit("floors/F2.js", "{type: 'win'}", "{type: 'hide'}")
        self.assert_unsupported("hide")
        self.edit("floors/F2.js", "{type: 'hide'}", "{type: 'win'}")
        self.edit("enemys.js", "[1, 2, 4,]", "[12]")
        self.assert_unsupported("special.*12")

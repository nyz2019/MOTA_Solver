from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zlib

from mota import static_solver
from mota.adapters import load_rmxp_7630
from mota.batch_bench import (
    _evaluate_rmxp_tower, _format_shop_buys, _render_report, _render_shop_report, _tower_fingerprint,
)
from mota.corpus_screen import (
    _detect_custom_combat_formula,
    _detect_nonstandard_gimmick,
    screen_rmxp_tower,
)
from mota.ir import EventIR, IRState, ShopIR, ShopOption, StaticTowerIR, UnsupportedTowerError
from mota.lightq_sample import Node
from mota.paths import resolve_corpus_root
from mota.rgss import Table, load


CORPUS_ROOT = resolve_corpus_root()
KNOWN = Path("已知作者的魔塔")
UNKNOWN = Path("未知作者的魔塔")
XIAOMING = KNOWN / "挖出兔宝宝 - 拯救小明"
SHENYIN = KNOWN / "结界卫兵 - 结界卫兵拯救神隐之风"
POND = KNOWN / "数码宝贝51 - 魔塔水潭"
DEMON = KNOWN / "herbsmog - 魔塔——恶魔刀锋10层测试版"
LIMIT = KNOWN / "凌波·骑士 - 魔塔——极限10层版"
MAZE = UNKNOWN / "魔界迷踪1.1"
DISCONNECTED = UNKNOWN / "超简单魔塔6"
HUNT = KNOWN / "笑傲魔塔 - 狩猎：百怪之塔"
SMALL = UNKNOWN / "小塔"
LEVEL_POINT_TOWERS = (
    (UNKNOWN / "小亮闯魔塔", 4),
    (UNKNOWN / "逃出魔塔", 9),
    (UNKNOWN / "AA魔塔10层正式版", 8),
)
P1_TOWERS = (
    (KNOWN / "641_6700417 - 勇士中毒死了", "death_disabled_on_combat"),
    (UNKNOWN / "死塔", "forced_death_objective"),
    (UNKNOWN / "魔塔——DJ", "unfinished_top_floor"),
)


def _at(x, y=0):
    return 1, x, y


def _tower(events, cells, *, gold=0, xp=0, shops=()):
    return StaticTowerIR(
        "synthetic", cells, {}, events,
        IRState(_at(0), 100, 5, 0, 0, xp, 0, (0, 0, 0, 0), 0, gold=gold),
        events[-1].at, _at(99), shops=shops,
    )


def _monster(eid, at, *, attack=1, defense=0, xp=0, gold=0):
    return EventIR(eid, at, "monster", (10, attack, defense, xp, 0, False, 1, 0, gold),
                   "怪物001", "绿头怪")


def _toll_tower(gold=0, farming=False):
    toll = EventIR(1, _at(1), "toll", 10, "付费门")
    goal = EventIR(3, _at(3), "goal", False, "终点")
    events = [_monster(2, _at(0, 1), gold=10)] if farming else []
    return _tower([toll, *events, goal], {_at(0), _at(1), _at(2)}, gold=gold)


def _script(title, source):
    return [1, title.encode(), zlib.compress(source.encode())]


def _cmd(code, *params, indent=0):
    return SimpleNamespace(code=code, parameters=list(params), indent=indent)


def _event(x, *cmds, name="", trigger=0):
    page = SimpleNamespace(
        list=cmds, move_type=0, trigger=trigger, through=False,
        graphic=SimpleNamespace(tile_id=0, character_name=b"item"),
        condition=SimpleNamespace(switch1_valid=False, switch2_valid=False,
                                  variable_valid=False, self_switch_valid=False),
    )
    return SimpleNamespace(x=x, y=0, name=name, pages=[page])


def _rmxp_fixture(*, start=(), floor=(), top=None, extra=None, common=None, overlay=0):
    def map_data(events, upper_tile=0):
        tiles = Table((12, 1, 3), (384,) * 12 + (upper_tile,) + (0,) * 23)
        return SimpleNamespace(width=12, height=1, tileset_id=0, data=tiles,
                               events=dict(enumerate(events, 1)))

    ce = [None] * 18
    for cid, commands in (common or {}).items():
        ce[cid] = SimpleNamespace(name="", list=commands)
    names = {2: "开始地图", 4: "1:1"}
    db = {
        "system.rxdata": SimpleNamespace(start_map_id=2, elements=[]),
        "commonevents.rxdata": ce,
        "enemies.rxdata": [None, SimpleNamespace(name="守卫", maxhp=5, atk=1)],
        "items.rxdata": [None, SimpleNamespace(name="黄钥匙"), None, None,
                         SimpleNamespace(name="手册")],
        "tilesets.rxdata": [None],
        "map002.rxdata": map_data([_event(0, *start, _cmd(201, 0, 4, 0, 0))]),
        "map004.rxdata": map_data([_event(11, _cmd(117, 1), name="怪物001"), *floor]),
    }
    if top is not None:
        names[5] = "1:2"
        db["map005.rxdata"] = map_data(top, overlay)
    if extra is not None:
        names[8] = "备用"
        db["map008.rxdata"] = map_data(extra)
    db["mapinfos.rxdata"] = {mid: SimpleNamespace(name=name) for mid, name in names.items()}
    return db


def _fixture_loader(db):
    def files(directory):
        return {name: name for name in db} if Path(directory).name == "Data" else {"data": Path("Data")}

    stack = ExitStack()
    for module in ("mota.corpus_screen", "mota.adapters.rmxp_7630"):
        stack.enter_context(patch(f"{module}._resolve_case_map", files))
        stack.enter_context(patch(f"{module}.load", db.__getitem__))
    return stack


class RmxpCommandTriageTests(unittest.TestCase):
    def test_named_magic_uses_enemy_property_script_and_first_two_fields(self):
        source = """class Enemy_property
  def cal_enemy
    @p1=$data_enemies[@enemyid].name.split(':')[1].to_i
    @p2=$data_enemies[@enemyid].name.split(':')[2].to_i
    if @p1==64 or @p2==64 # magic attack
      @magicatk=@md*$game_variables[57]
    end
  end
end
"""
        cases = (
            ("法师:64", 3, 0.5),
            ("水银法师:64:512", 3, 0.5),
            ("组合:512:64", 3, 0.5),
            ("编号:640", 3, 0),
            ("杂项:16:512:64", 3, 0),
            ("守卫", 1, 0),
        )
        floor = [_event(i, _cmd(117, 1), name=f"怪物{i:03d}") for i in range(1, len(cases) + 1)]
        db = _rmxp_fixture(start=[_cmd(355, "$game_variables[57] = 0.5")], floor=floor)
        db["system.rxdata"].elements = ["", "魔攻", "先攻", "连击", "坚固"]
        db["enemies.rxdata"] = [None, *(
            SimpleNamespace(name=name, maxhp=5, atk=1, eva=3,
                            element_ranks=Table((5, 1, 1), (0, rank, 1, 1, 1)))
            for name, rank, _ in cases
        )]

        for uses_name, script in ((True, source), (False, "# different combat script")):
            with self.subTest(uses_name=uses_name):
                db["scripts.rxdata"] = [_script("■enemy property", script)]
                with _fixture_loader(db):
                    ir, _ = load_rmxp_7630("synthetic")
                actual = {e.display_name: e.value[4:8] for e in ir.events if e.kind == "monster"}
                expected = {name: (1, magic if uses_name else (0.5 if rank == 1 else 0), 3, 1)
                            for name, rank, magic in cases}
                self.assertEqual(actual, expected)

    def test_named_core_traits_and_unmodeled_audit(self):
        source = """class Enemy_property
  def cal_enemy
    @p1=$data_enemies[@enemyid].name.split(':')[1].to_i
    @p2=$data_enemies[@enemyid].name.split(':')[2].to_i
    if @p1==8 or @p2==8
      @epdef=(@ma-$game_variables[54]).to_i
    end
    if @p1==16 or @p2==16
      @first=$game_variables[55]
    end
    if @p1==64 or @p2==64
      @magicatk=@md*$game_variables[57]
    end
    if @p1==128 or @p2==128
      @turnatk=$data_enemies[@enemyid].eva
    end
  end
end
"""
        cases = (
            ("坚固怪:8", 0, 0, 1, 1),
            ("先攻怪:16", 1, 0, 1, 0),
            ("魔攻怪:64", 0, 0.5, 1, 0),
            ("连击怪:128", 0, 0, 3, 0),
            ("双特怪:16:128", 1, 0, 3, 0),
            ("爆击法:64:512", 0, 0.5, 1, 0),
        )
        floor = [_event(i, _cmd(117, 1), name=f"怪物{i:03d}") for i in range(1, len(cases) + 1)]
        db = _rmxp_fixture(start=[_cmd(355, "$game_variables[57] = 0.5")], floor=floor)
        db["system.rxdata"].elements = ["", "魔攻", "先攻", "连击", "坚固"]
        db["scripts.rxdata"] = [_script("■enemy property", source)]
        db["enemies.rxdata"] = [None, *(
            SimpleNamespace(name=name, maxhp=5, atk=1, eva=3,
                            element_ranks=Table((5, 1, 1), (0, 3, 3, 3, 3)))
            for name, *_ in cases
        )]
        with _fixture_loader(db):
            ir, audit = load_rmxp_7630("synthetic")
        actual = {e.display_name: e.value[4:8] for e in ir.events if e.kind == "monster"}
        expected = {name: tuple(tup) for name, *tup in cases}
        self.assertEqual(actual, expected)
        self.assertEqual(audit["unmodeled_named_traits"], {512: 1})

    def test_named_extended_static_traits_and_custom_variables(self):
        cases = (
            ("破甲怪:512", (0.8, 0, 0, 0)),
            ("反击怪:9900", (0, 0.2, 1, 0)),
            ("净化怪:9920", (0, 0, 0, 2.0)),
            ("双反击:512:9900", (0.8, 0.2, 1, 0)),
            ("吸血怪:4", ()),
        )
        for variant, mode_line, expected_mode in (
            ("per_turn", "      @reatk*=(@eatimes+1)", 1),
            ("add_atk", "    if @md-@magicatk>=@ea+@reatk", 2),
        ):
            source = "\n".join([
                "class Enemy_property",
                "  def cal_enemy",
                "    @p1=$data_enemies[@enemyid].name.split(':')[1].to_i",
                "    @p2=$data_enemies[@enemyid].name.split(':')[2].to_i",
                "    if @p1==512 or @p2==512",
                "      @edam=(@md*$game_variables[58]).to_i",
                "    end",
                "    if @p1==9900 or @p2==9900",
                "      @reatk=(@ma*$game_variables[70]).to_i",
                "    end",
                "    if @p1==9920 or @p2==9920",
                "      @purge=(@mmd*$game_variables[104]).to_i",
                "    end",
                mode_line,
                "  end",
                "end",
            ])
            floor = [_event(i, _cmd(117, 1), name=f"怪物{i:03d}") for i in range(1, len(cases) + 1)]
            start = [
                _cmd(355, "$game_variables[58] = 0.8"),
                _cmd(355, "$game_variables[70] = 0.2"),
                _cmd(355, "$game_variables[104] = 2"),
                _cmd(355, "$game_switches[19] = true"),
            ]
            db = _rmxp_fixture(start=start, floor=floor)
            db["scripts.rxdata"] = [_script("■enemy property", source)]
            db["enemies.rxdata"] = [None, *(
                SimpleNamespace(name=name, maxhp=10, atk=10, pdef=0, eva=1)
                for name, _ in cases
            )]
            with self.subTest(variant=variant):
                with _fixture_loader(db):
                    ir, audit = load_rmxp_7630("synthetic")
                by_name = {e.display_name: e.value for e in ir.events if e.kind == "monster"}
                self.assertEqual(by_name["破甲怪:512"][9], (0.8, 0, 0, 0))
                self.assertEqual(by_name["反击怪:9900"][9], (0, 0.2, expected_mode, 0))
                self.assertEqual(by_name["净化怪:9920"][9], (0, 0, 0, 2.0))
                self.assertEqual(by_name["双反击:512:9900"][9], (0.8, 0.2, expected_mode, 0))
                self.assertEqual(len(by_name["吸血怪:4"]), 9)
                self.assertEqual(audit["unmodeled_named_traits"], {4: 1})

    def _assert_p1(self, db, reason):
        with _fixture_loader(db):
            rec = screen_rmxp_tower("synthetic", "synthetic", "triage")
            self.assertIsNone(rec["parse_error"])
            self.assertEqual(rec["nonstandard_gimmick"], reason)
            if reason:
                self.assertEqual(rec["tier"], "S2_gimmick_or_unsupported")
                self.assertIn(f"nonstandard_gimmick:{reason}", rec["tier_reasons"])
                with self.assertRaisesRegex(UnsupportedTowerError, reason):
                    load_rmxp_7630("synthetic")
            else:
                self.assertTrue(load_rmxp_7630("synthetic")[0].events)

    def test_battle_loss_call_and_ce12_true_branch(self):
        guard = _cmd(111, 1, 19, 0, 2, 0)
        end = _cmd(354, indent=1)
        close = _cmd(412)
        loss = (_cmd(122, 19, 19, 0, 0, 1), _cmd(117, 12))
        for ce12, combat, reason in (
            ((guard, end, close), loss, "death_disabled_on_combat"),
            ((guard, end, close, _cmd(353)), loss, None),
            ((guard, end, _cmd(411), end, close), loss, None),
            ((guard, end, close, _cmd(111, 1, 19, 0, 1, 0), close), loss, None),
            ((guard, end, close), (_cmd(117, 12), loss[0]), None),
            ((guard, end, close), (loss[0], _cmd(122, 19, 19, 0, 0, 2), loss[1]), None),
        ):
            with self.subTest(ce12=ce12, combat=combat):
                self._assert_p1(_rmxp_fixture(common={1: [_cmd(117, 2)], 2: combat, 12: ce12}), reason)

    def test_forced_death_requires_battle_then_ending_on_same_page(self):
        battle = _cmd(117, 1)
        choice = _cmd(101, "赢或输都是死！")
        ending = (_cmd(101, "结局MAX："), _cmd(401, "勇士死喽。"), _cmd(354))
        split = _event(3, battle, choice, name="怪物001")
        split.pages.extend(_event(3, *ending).pages)
        for event, reason in (
            (_event(3, battle, choice, *ending, name="怪物001"), "forced_death_objective"),
            (_event(3, battle, *ending, name="怪物001"), None),
            (_event(3, battle, choice, ending[-1], name="怪物001"), None),
            (_event(3, choice, *ending, battle, name="怪物001"), None),
            (split, None),
        ):
            with self.subTest(event=event):
                self._assert_p1(_rmxp_fixture(floor=[event]), reason)

    def test_unfinished_floor_requires_blank_template_and_missing_ending(self):
        up = _event(1, _cmd(121, 2, 2, 1), _cmd(117, 7), name="上楼")
        down = _event(2, _cmd(121, 2, 2, 0), _cmd(117, 7), name="下楼")
        top = [up, down, _event(3, _cmd(117, 17), trigger=4),
               _event(4, _cmd(241), _cmd(116), trigger=3)]
        self._assert_p1(_rmxp_fixture(floor=[up], top=top), "unfinished_top_floor")
        for kwargs in (
            {"top": [*top, _event(5, _cmd(126, 1, 0, 0, 1))]},
            {"top": top[1:]},
            {"overlay": 385},
            {"extra": [_event(5, _cmd(353))]},
            {"start": [_cmd(117, 12)]},
            {"floor": [up, _event(5, _cmd(101, "恭喜通关！"))]},
        ):
            with self.subTest(kwargs=kwargs):
                self._assert_p1(_rmxp_fixture(**({"floor": [up], "top": top} | kwargs)), None)

    def test_ce11_modes_in_start_shop_map_and_screen(self):
        def call(iid, category):
            return (_cmd(122, 20, 20, 0, 0, iid), _cmd(122, 78, 78, 0, 0, category),
                    _cmd(117, 11))

        category = [
            cmd for index, kind in enumerate(("item", "weapon", "armor"), 1)
            for cmd in (_cmd(111, 1, 78, 0, index, 0),
                        _cmd(355, f"$game_party.gain_{kind}($game_variables[20],", indent=1),
                        _cmd(655, " +1)", indent=1), _cmd(412))
        ]
        explicit = _cmd(126, 1, 0, 0, 5)
        rewards = (*call(1, 1), *call(1, 2), *call(1, 3), explicit)
        for ce11, yellow, ignored in (
            (category, (1, 0, 0, 5), 7),
            ([_cmd(355, "$game_party.gain_item($game_variables[20], 1)")], (1, 1, 1, 5), 0),
            ([_cmd(108, "$game_party.gain_item($game_variables[20], +1)")], (0, 0, 0, 5), 0),
        ):
            with self.subTest(ce11=ce11):
                shop = _event(6, _cmd(102, ["购买"], 0), _cmd(402, 0),
                              _cmd(125, 1, 0, 1, indent=1),
                              *(_cmd(c.code, *c.parameters, indent=1) for c in rewards), _cmd(404),
                              name="商店")
                floor = [
                    _event(1, *call(1, 1)), _event(2, *call(1, 2), name="黄钥匙"),
                    _event(3, *call(1, 3)), _event(4, explicit),
                    _event(5, *call(4, 2)), shop,
                ]
                db = _rmxp_fixture(start=rewards, floor=floor, common={11: ce11})
                with _fixture_loader(db):
                    ir, audit = load_rmxp_7630("synthetic")
                    rec = screen_rmxp_tower("synthetic", "synthetic", "triage")
                self.assertEqual(ir.initial.keys, (sum(yellow), 0, 0, 0))
                self.assertEqual({e.at[1]: e.value for e in ir.events if e.kind == "key"},
                                 {x: (0, q) for x, q in enumerate(yellow, 1) if q})
                self.assertEqual(ir.shops[0].options[0].keys, ((0, sum(yellow)),))
                self.assertEqual(audit["ignored_equip_items"], ignored)
                self.assertEqual(audit["ignored_passive_items"], int(yellow[1] != 0))
                if ignored:
                    self.assertEqual(audit["ignored_equip_reason"], "manual_equip_slot")
                    self.assertTrue({(4, x, 0) for x in (2, 3, 5)} <= ir.cells)
                self.assertIsNone(rec["parse_error"])
                self.assertEqual(rec["keys_by_name"], {"黄钥匙": 2 * sum(yellow)})


class StaticTriageTests(unittest.TestCase):
    def test_level_points_unlock_boss_via_remote_shop_and_replay(self):
        # Remote shop shares a coordinate with a necessary corridor tile.
        shop = ShopIR(0, _at(1), "加点", "lp", ("fixed",), -1,
                      (ShopOption("加攻", 1, attack=1),))
        ir = _tower([EventIR(1, _at(1), "lp", 2, "黄宝石"),
                     _monster(2, _at(2), defense=6, xp=3),
                     EventIR(3, _at(3), "goal", False, "终点")],
                    {_at(0), _at(1), _at(2)}, xp=7,
                    shops=(replace(shop, remote=True),))
        self.assertIn(_at(1), ir.cells)
        self.assertEqual(static_solver.validate_tower_health(ir), (True, None))
        self.assertIsNone(ir.resolve_shop(ir.initial, 0, 0, ir.initial.at))
        sol, meta = static_solver.solve_tower(ir, seconds=1, width=30)
        self.assertIsNotNone(sol, meta)
        records = ir.unpack_route(sol)
        self.assertEqual([r["类别"] for r in records], ["lp", "shop", "shop", "monster", "goal"])
        self.assertEqual([r["属性点"] for r in records], [2, 1, 0, 0, 0])
        self.assertEqual(_format_shop_buys(ir, records), "+1攻x2")
        for record in records[1:3]:
            self.assertEqual((record["起格"], record["接触方向"], record["步行"]),
                             (_at(0), "remote", []))
        final, _, _ = ir.verify_records(records)
        self.assertEqual((final.attack, final.xp, final.lp), (7, 10, 0))
        with self.assertRaisesRegex(ValueError, "level point state differs"):
            ir.verify_records([dict(records[0], 属性点=3), *records[1:]])
        with self.assertRaisesRegex(ValueError, "invalid shop input"):
            ir.verify_records([records[0], dict(records[1], 接触方向="右"), *records[2:]])

    def test_unverified_level_items_remain_ignored(self):
        from mota.adapters.rmxp_7630 import _level_point_gain, _level_pickup

        def command(code, *parameters, indent=0):
            return SimpleNamespace(code=code, parameters=list(parameters), indent=indent)

        condition = SimpleNamespace(switch1_valid=False, switch2_valid=False,
                                    variable_valid=False, self_switch_valid=False)
        page = SimpleNamespace(trigger=1, condition=condition, list=[
            command(122, 11, 11, 0, 0, 201), command(117, 3),
        ])
        blank = SimpleNamespace(condition=SimpleNamespace(
            **dict(vars(condition), self_switch_valid=True, self_switch_ch=b"A")
        ), list=[])
        pages = (page, blank)
        variables = {68: 2, 80: 4}
        switches = {42: True, 29: False}
        for values, flags, flat, options in (
            (variables, {42: False}, True, True),
            (variables, {42: True, 29: True}, True, True),
            (variables, switches, False, True),
            ({68: 0, 80: 4}, switches, True, True),
            (variables, switches, True, False),
        ):
            with self.subTest(values=values, flags=flags, flat=flat, options=options):
                audit = {"ignored_level_items": 0}
                gain = _level_point_gain(values, flags, flat, options)
                self.assertEqual(_level_pickup(pages, [201], gain, audit), 0)
                self.assertEqual(audit["ignored_level_items"], 1)
        gain = _level_point_gain(variables, switches, True, True)
        audit = {"ignored_level_items": 0}
        self.assertEqual(_level_pickup(pages, [201], gain, audit), 8)
        self.assertEqual(audit["ignored_level_items"], 0)
        self.assertEqual(_level_pickup(pages, [202], gain, audit), 0)
        self.assertEqual(_level_pickup(pages[:1], [201], gain, audit), 0)
        self.assertEqual(audit["ignored_level_items"], 2)

    def test_initial_level_points_independent_of_pickup_gain(self):
        from mota.adapters.rmxp_7630 import _initial_level_points, _level_point_gain

        values = {68: 0, 80: 4, 81: 5}
        switches = {42: True, 29: False}
        self.assertEqual(_level_point_gain(values, switches, True, True), 0)
        self.assertEqual(_initial_level_points(values, switches, True, True), 5)
        for vals, flags, flat, opts in (
            (values, {42: False, 29: False}, True, True),
            (values, {42: True, 29: True}, True, True),
            (values, switches, False, True),
            (values, switches, True, ()),
            ({68: 2, 80: 4, 81: -3}, switches, True, True),
        ):
            with self.subTest(vals=vals, flags=flags, flat=flat, opts=opts):
                self.assertEqual(_initial_level_points(vals, flags, flat, opts), 0)

    def test_synthetic_gimmicks_and_combat_formula(self):
        for lines, reason in (
            (("双方", "轮流选怪"), "two_player_alternating_turns"),
            (("本游戏要求勇士", "必须死"), "forced_death_objective"),
        ):
            with self.subTest(reason=reason):
                commands = [SimpleNamespace(code=code, parameters=[line.encode()])
                            for code, line in zip((101, 401), lines)]
                maps = {1: SimpleNamespace(events={1: SimpleNamespace(
                    pages=[SimpleNamespace(list=commands)]
                )})}
                self.assertEqual(_detect_nonstandard_gimmick(maps, [], []), reason)
        self.assertIn("V[128]", _detect_custom_combat_formula([
            _script("Enemy Property", "@eatk = enemy.atk + $game_variables[128]")
        ]))
        self.assertIsNone(_detect_custom_combat_formula([
            _script("Enemy Property", "@eatk = enemy.atk + $game_variables[116]\n"
                    "$game_variables[128] = @eatk\n$game_variables[128] += @eatk\n"
                    "# @eatk += $game_variables[128]"),
            _script("Status Window", "damage = atk + $game_variables[128]"),
        ]))

    def test_zero_gold_xp_farming_and_shop_purchase(self):
        shop = ShopIR(3, _at(0, -1), "经验商店", "xp", ("fixed",), -1,
                      (ShopOption("加攻", 5, attack=5),))
        ir = _tower([_monster(1, _at(0, 1), xp=5), _monster(2, _at(1), defense=9)],
                    {_at(0)}, shops=(shop,))
        analysis = static_solver.TowerAnalysis(ir)
        self.assertTrue(analysis.has_xp_shops)
        self.assertFalse(analysis.has_gold_shops)
        sol, meta = static_solver.solve_tower(ir, seconds=1, width=30)
        self.assertIsNotNone(sol, meta)
        records = ir.unpack_route(sol)
        self.assertEqual([r["类别"] for r in records], ["monster", "shop", "monster"])
        self.assertEqual((records[1]["货币"], records[1]["花费"]), ("xp", 5))
        final, _, _ = ir.verify_records(records)
        self.assertEqual((final.attack, final.gold, final.xp), (10, 0, 0))

    def test_shop_payment_verification_all_currencies_and_legacy_compat(self):
        cases = (
            ("gold", 5, IRState(_at(0), 100, 5, 0, 0, 0, 0, (0, 0, 0, 0), 0, gold=5), False),
            ("xp", 5, IRState(_at(0), 100, 5, 0, 0, 5, 0, (0, 0, 0, 0), 0), False),
            ("lp", 1, IRState(_at(0), 100, 5, 0, 0, 0, 0, (0, 0, 0, 0), 0, lp=1), True),
        )
        for currency, cost, init_state, remote in cases:
            with self.subTest(currency=currency):
                shop = ShopIR(
                    1, _at(0, -1), f"{currency}店", currency, ("fixed",), -1,
                    (ShopOption("加攻", cost, attack=5),), remote=remote,
                )
                ir = StaticTowerIR(
                    f"pay_{currency}", {_at(0)}, {}, [_monster(1, _at(1), defense=9)],
                    init_state, _at(1), _at(99), shops=(shop,),
                )
                sol, meta = static_solver.solve_tower(ir, seconds=1, width=30)
                self.assertIsNotNone(sol, meta)
                records = ir.unpack_route(sol)
                self.assertEqual([r["类别"] for r in records], ["shop", "monster"])
                for bad in (
                    dict(records[0], 花费=cost + 1),
                    dict(records[0], 货币="other"),
                ):
                    with self.assertRaisesRegex(ValueError, "shop payment differs"):
                        ir.verify_records([bad, records[1]])
                for drop_key in ("花费", "货币"):
                    partial = {k: v for k, v in records[0].items() if k != drop_key}
                    with self.assertRaisesRegex(ValueError, "shop payment differs"):
                        ir.verify_records([partial, records[1]])
                trimmed = {k: v for k, v in records[0].items() if k not in ("花费", "货币")}
                if currency == "lp":
                    with self.assertRaisesRegex(ValueError, "shop payment differs"):
                        ir.verify_records([trimmed, records[1]])
                else:
                    final, _, _ = ir.verify_records([trimmed, records[1]])
                    self.assertEqual(final.attack, 10)

    def test_pareto_retains_xp_tradeoff_and_rejects_dominated_state(self):
        def entry(hp, gold, xp):
            state = IRState(_at(0), hp, 5, 0, 0, xp, 0, (), 0, gold=gold)
            return (Node(state), 1, 0, 0, ())

        high_hp = entry(100, 4, 0)
        high_xp = entry(90, 4, 10)
        dominated = entry(80, 3, 9)
        retain = static_solver._retain_currency_pareto
        kept = retain(retain([high_hp], high_xp, True), dominated, True)
        self.assertEqual(kept, [high_hp, high_xp])
        self.assertEqual(retain([high_hp], high_xp, False), [high_hp])

    def test_pareto_retains_level_point_tradeoff(self):
        def entry(hp, lp):
            state = replace(_toll_tower().initial, hp=hp, lp=lp)
            return (Node(state), 1, 0, 0, ())

        high_hp = entry(100, 0)
        high_lp = entry(90, 2)
        dominated = entry(80, 1)
        retain = static_solver._retain_currency_pareto
        kept = retain(retain([high_hp], high_lp, False, True), dominated, False, True)
        self.assertEqual(kept, [high_hp, high_lp])

    def test_toll_requires_exact_payment_and_replay_verifies_it(self):
        poor = _toll_tower(gold=9)
        funded = _toll_tower(gold=10)
        self.assertIsNone(poor.resolve(poor.initial, 0, _at(0)))
        paid = funded.resolve(funded.initial, 0, _at(0))
        self.assertEqual(paid.gold, 0)
        self.assertIsNone(funded.resolve(replace(paid, gold=10), 0, _at(0)))
        analysis = static_solver.TowerAnalysis(funded)
        root = Node(funded.initial)
        reach = analysis.init_reach(0, root.state.at)
        self.assertIs(static_solver.collect_free(funded, analysis, root, *reach)[0], root)
        final = funded.resolve(paid, 1, _at(2))
        paid_node = Node(paid, root, 0)
        records = list(funded.replay(Node(final, paid_node, 1)))
        self.assertEqual((records[0]["花费"], records[0]["货币"]), (10, "gold"))
        self.assertEqual(funded.verify_records(records)[0], final)
        with self.assertRaisesRegex(RuntimeError, "replayed state differs"):
            list(poor.replay(Node(paid, Node(poor.initial), 0)))
        with self.assertRaisesRegex(ValueError, "event result differs"):
            poor.verify_records(records)
        with self.assertRaisesRegex(ValueError, "toll payment differs"):
            funded.verify_records([dict(records[0], 花费=9), records[1]])

    def test_toll_only_tower_farms_dead_end_monster(self):
        ir = _toll_tower(farming=True)
        self.assertFalse(ir.shops)
        sol, meta = static_solver.solve_tower(ir, seconds=1, width=30)
        self.assertIsNotNone(sol, meta)
        records = ir.unpack_route(sol)
        self.assertEqual([r["类别"] for r in records], ["monster", "toll", "goal"])
        self.assertEqual(ir.verify_records(records)[0].gold, 0)

    def test_health_uses_full_budgets_and_escalating_prices(self):
        shops = (
            ShopIR(2, _at(0, 1), "金币商店", "gold", ("linear", 2, 2), 0,
                   (ShopOption("加攻", None, attack=3),)),
            ShopIR(3, _at(0, -1), "经验商店", "xp", ("quadratic", 2, 2), 1,
                   (ShopOption("加攻", None, attack=4),)),
        )
        # Each 6-unit budget buys twice at 2 + 4. Maximum ATK is 5 + 6 + 8.
        for defense, want in ((18, (True, None)), (19, (False, "boss_unbreakable"))):
            with self.subTest(defense=defense):
                ir = _tower([_monster(1, _at(1), defense=defense)], {_at(0)},
                            gold=6, xp=6, shops=shops)
                self.assertEqual(static_solver.validate_tower_health(ir), want)

    def test_fingerprint_distinguishes_currency_price_and_toll(self):
        toll = EventIR(99, _at(1), "toll", 10, "付费门")
        goal = EventIR(100, _at(3), "goal", False, "终点")
        # Place the toll past the sampled event prefix.
        prefix = [_monster(i, _at(i + 9)) for i in range(1, 16)]
        shop = ShopIR(101, _at(0, 1), "商店", "gold", ("linear", 2, 2), 0,
                      (ShopOption("加攻", None, attack=3),))

        def fingerprint(gate, store):
            return _tower_fingerprint(_tower([*prefix, gate, goal], {_at(0)}, shops=(store,)))

        original = fingerprint(toll, shop)
        self.assertNotEqual(original, fingerprint(replace(toll, value=11), shop))
        for changed in (
            replace(shop, currency="xp"),
            replace(shop, pricing=("linear", 2, 3)),
            replace(shop, options=(replace(shop.options[0], attack=4),)),
        ):
            self.assertNotEqual(original, fingerprint(toll, changed))

    def test_extended_static_traits_battle_loss_blend_and_nonmonotone_solve(self):
        # Verify :512 break-armor, :9900 variants (1=per_turn, 2=add_atk), and :9920 purge.
        e_break = (30, 5, 0, 0, 0, False, 1, 0, 0, (0.9, 0, 0, 0))
        e_cpt = (30, 10, 0, 0, 0, False, 1, 0, 0, (0, 0.1, 1, 0))
        e_catk = (30, 10, 0, 0, 0, False, 1, 0, 0, (0, 0.2, 2, 0))
        e_purge = (30, 5, 0, 0, 0, False, 1, 0, 0, (0, 0, 0, 3.0))
        events = [
            EventIR(1, _at(1), "monster", e_break, "M1"),
            EventIR(2, _at(2), "monster", e_cpt, "M2"),
            EventIR(3, _at(3), "monster", e_catk, "M3"),
            EventIR(4, _at(4), "monster", e_purge, "M4"),
            EventIR(5, _at(5), "goal", False, "exit"),
        ]
        ir_ward = StaticTowerIR(
            "traits_w", {_at(x) for x in range(6)}, {}, events,
            IRState(_at(0), 200, 10, 20, 10, 0, 0, (0, 0, 0, 0), 0),
            _at(5), _at(99), objective="reach_goal", use_ward=True,
        )
        ir_no_ward = StaticTowerIR(
            "traits_nw", ir_ward.cells, {}, events, ir_ward.initial,
            _at(5), _at(99), objective="reach_goal", use_ward=False,
        )
        # strike=10 -> hits_taken=(30-1)//10=2:
        # e_break: 0 + int(20*0.9)=18 - 10 = 8
        # e_cpt: 2*(10-20->0) + int(10*0.1)*(2+1)=3 -> max(0, 3-10)=0; with atk=20,def=0: hits=1, 1*10 + 2*2=14, -10=4
        # e_catk: def=5, atk=10 -> counter_atk=2, ret=12-5=7, 2*7=14 -> 14-10=4
        # e_purge: ward=10 -> 0 + int(10*3)=30 - 10 = 20 (use_ward=False -> 0)
        self.assertEqual(ir_ward.battle_loss(e_break, 10, 20, 10), 8)
        self.assertEqual(ir_ward.battle_loss(e_cpt, 20, 0, 10), 4)
        self.assertEqual(ir_ward.battle_loss(e_catk, 10, 5, 10), 4)
        self.assertEqual(ir_ward.battle_loss(e_purge, 10, 20, 10), 20)
        self.assertEqual(ir_no_ward.battle_loss(e_purge, 10, 20, 10), 0)

        heur = static_solver.DynamicHeuristic(static_solver.TowerAnalysis(ir_ward))
        for ev, (a, d, w) in (
            (e_break, (10, 20, 10)),
            (e_cpt, (20, 0, 10)),
            (e_catk, (10, 5, 10)),
            (e_purge, (10, 20, 10)),
        ):
            exact = ir_ward.battle_loss(ev, a, d, w)
            self.assertEqual(heur._fast_blend_loss(ev, a, d, w), float(exact))
            self.assertEqual(heur._shop_blend_loss(ev, a, d, w), float(exact))

        # Non-monotone full_clear tower: optional order between +20 DEF gem and :512 monster.
        # At root (HP=20, DEF=0): final_loss(:512) with DEF=20 is 18, while 3-dmg guard gives root bound 20-21=-1;
        # Wait: give root a 0-dmg gem/door or start HP=22 with guard loss=3 + :512 final_loss=18 => root bound = 1 >= 1
        # enabling exit_hp_bound accept_fn, which would falsely prune after taking guard (19 - 18 - 1 = 0 < 1)
        # even though killing :512 before picking +20 DEF wins at HP=18!
        nm_events = [
            EventIR(1, _at(1), "monster", (20, 3, 0, 0, 0, False, 1, 0, 0), "前哨"),
            EventIR(2, _at(2), "monster", (20, 0, 0, 0, 0, False, 1, 0, 0, (0.9, 0, 0, 0)), "破甲守卫"),
            EventIR(3, _at(0, 1), "monster", (20, 1, 0, 0, 0, False, 1, 0, 0), "小史莱姆"),
            EventIR(4, _at(0, 2), "stat", (3, 20), "毒防御宝石"),
            EventIR(5, _at(3), "goal", True, "终点"),
        ]
        nm_ir = StaticTowerIR(
            "nonmonotone", {_at(0), _at(1), _at(2), _at(3), _at(0, 1), _at(0, 2)}, {}, nm_events,
            IRState(_at(0), 20, 10, 0, 0, 0, 0, (0, 0, 0, 0), 0),
            _at(3), _at(99), objective="full_clear", use_ward=False,
        )
        nm_analysis = static_solver.TowerAnalysis(nm_ir)
        self.assertTrue(nm_analysis.has_nonmonotone_traits)
        self.assertGreaterEqual(nm_analysis.exit_hp_bound(nm_ir.initial), 1)
        sol, _ = static_solver.solve_tower(nm_ir, seconds=2.0, width=50)
        self.assertIsNotNone(sol)
        fin, _, minimum = nm_ir.verify_records(nm_ir.unpack_route(sol))
        self.assertEqual((fin.hp, fin.defense, minimum), (16, 20, 16))

    def test_open_room_prereq_monster_not_pruned_by_is_unlocking(self):
        # Prereq monster in a dead-end alcove has no unvisited cells or hidden contacts behind it,
        # yet must remain unlocking so beam search does not prune it before opening the prereq gate.
        m1 = _monster(1, _at(1, 1), attack=1, defense=0)
        gate = EventIR(2, _at(2), "talk", None, "机关墙")
        goal = EventIR(3, _at(3), "goal", False, "终点")
        cells = {_at(0), _at(1), _at(2), _at(3), _at(1, 1)}
        ir = StaticTowerIR(
            "prereq_alcove", cells, {}, [m1, gate, goal],
            IRState(_at(0), 100, 5, 0, 0, 0, 0, (0, 0, 0, 0), 0),
            _at(3), _at(99), event_prereqs={_at(2): (_at(1, 1),)},
        )
        analysis = static_solver.TowerAnalysis(ir)
        vis, raw_contacts, _ = analysis.init_reach(0, _at(0))
        self.assertTrue(analysis.is_unlocking(0, vis, raw_contacts, 0))
        sol, meta = static_solver.solve_tower(ir, seconds=2.0, width=50)
        self.assertIsNotNone(sol, meta)
        final, _, min_hp = ir.verify_records(ir.unpack_route(sol), require_economy=True)
        self.assertEqual((final.hp, min_hp), (99, 99))

    def test_3digit_floor_names_and_00_hub(self):
        st_up = lambda x=10: _event(x, _cmd(121, 2, 2, 1), _cmd(117, 7), name="上楼")
        st_dn = lambda x=1: _event(x, _cmd(121, 2, 2, 0), _cmd(117, 7), name="下楼")
        hub = [_event(0, _cmd(201, 0, 7, 1, 0)), st_up(5)]
        f101 = [st_dn(1), st_up(10)]
        f102 = [st_dn(1), _event(5, _cmd(117, 1), _cmd(101, "你赢了！"), _cmd(354), name="怪物001")]

        db = _rmxp_fixture(start=(), floor=[], common={1: [_cmd(0)], 7: [_cmd(0)]})
        db["system.rxdata"] = SimpleNamespace(start_map_id=2, elements=[])
        tiles = db["map004.rxdata"].data
        mk = lambda evs: SimpleNamespace(width=12, height=1, tileset_id=0, data=tiles,
                                         events=dict(enumerate(evs, 1)))
        db["map002.rxdata"] = mk([_event(0, _cmd(201, 0, 7, 1, 0))])
        db["map007.rxdata"] = mk(hub)
        db["map004.rxdata"] = mk(f101)
        db["map005.rxdata"] = mk(f102)
        db["mapinfos.rxdata"] = {
            2: SimpleNamespace(name="开始地图"),
            7: SimpleNamespace(name="00"),
            4: SimpleNamespace(name="101"),
            5: SimpleNamespace(name="102"),
        }
        with _fixture_loader(db):
            ir, _ = load_rmxp_7630("synthetic")
        self.assertIn((7, 5, 0), ir.portals)
        self.assertEqual(ir.portals[(7, 5, 0)][0], 4)
        self.assertEqual(ir.portals[(4, 10, 0)][0], 5)
        self.assertEqual(ir.portals[(5, 1, 0)][0], 4)
        sol, meta = static_solver.solve_tower(ir, seconds=2, width=30)
        self.assertIsNotNone(sol, meta)

        # Negative check: a single 3-digit map name alone must not trigger 3-digit floor mode.
        db_single = _rmxp_fixture(
            floor=[_event(5, _cmd(117, 1), name="怪物001")],
            common={1: [_cmd(0)], 7: [_cmd(0)]},
        )
        db_single["mapinfos.rxdata"] = {2: SimpleNamespace(name="开始地图"), 4: SimpleNamespace(name="001")}
        db_single["map004.rxdata"] = mk([st_dn(1), st_up(10), _event(5, _cmd(117, 1), name="怪物001")])
        db_single["map005.rxdata"] = mk([st_dn(1)])
        db_single["mapinfos.rxdata"][5] = SimpleNamespace(name="002")
        from mota.adapters.rmxp_7630 import _resolve_ce7_target
        self.assertIsNone(_resolve_ce7_target(4, "001", 1, set(), {"002": [5]}, {4, 5}, use_3d_floors=False))

    def test_ce4_key_item_map_renamed_and_iron_key(self):
        ce4 = [
            _cmd(111, 1, 5, 0, 1, 0),
            _cmd(111, 8, 1, indent=1),
            _cmd(126, 1, 1, 0, 1, indent=2),
            _cmd(412, indent=1),
            _cmd(412),
            _cmd(111, 1, 5, 0, 4, 0),
            _cmd(111, 8, 14, indent=1),
            _cmd(126, 14, 1, 0, 1, indent=2),
            _cmd(412, indent=1),
            _cmd(412),
        ]
        ce11 = [_cmd(355, "$game_party.gain_item($game_variables[20], 1)")]
        mk_key = lambda x, iid, nm: _event(x, _cmd(122, 20, 20, 0, 0, iid), _cmd(117, 11), name=nm)
        k1 = mk_key(1, 1, "木钥匙")
        k4 = mk_key(2, 14, "物品")
        d1 = _event(3, _cmd(122, 5, 5, 0, 0, 1), _cmd(117, 4), name="木门")
        d4 = _event(4, _cmd(122, 5, 5, 0, 0, 4), _cmd(117, 4), name="铁门")
        goal = _event(5, _cmd(117, 1), _cmd(101, "你赢了！"), _cmd(354), name="怪物001")
        db = _rmxp_fixture(floor=[k1, k4, d1, d4, goal], common={1: [_cmd(0)], 4: ce4, 11: ce11})
        items = [None] * 15
        items[1] = SimpleNamespace(name="木钥匙", price=0)
        items[14] = SimpleNamespace(name="铁门钥匙", price=0)
        db["items.rxdata"] = items
        with _fixture_loader(db):
            ir, _ = load_rmxp_7630("synthetic")
        self.assertEqual(ir.events[ir.event_at[(4, 1, 0)]].value, (0, 1))
        self.assertEqual(ir.events[ir.event_at[(4, 2, 0)]].value, (3, 1))
        self.assertEqual(ir.events[ir.event_at[(4, 4, 0)]].value, 3)

        # Negative 1: if a green door coexists, item 14 must NOT map to key color 3.
        green = _event(6, _cmd(122, 5, 5, 0, 0, 5), _cmd(117, 4), name="绿门")
        db2 = _rmxp_fixture(floor=[k1, k4, d4, green, goal], common={1: [_cmd(0)], 4: ce4, 11: ce11})
        db2["items.rxdata"] = items
        with _fixture_loader(db2):
            ir2, _ = load_rmxp_7630("synthetic")
        self.assertNotIn((4, 2, 0), ir2.event_at)

        # Negative 2: without any V[5]==4 door on playable maps, item 14 must NOT map to key color 3.
        db3 = _rmxp_fixture(floor=[k1, k4, d1, goal], common={1: [_cmd(0)], 4: ce4, 11: ce11})
        db3["items.rxdata"] = items
        with _fixture_loader(db3):
            ir3, _ = load_rmxp_7630("synthetic")
        self.assertNotIn((4, 2, 0), ir3.event_at)

    def test_loop_var_copy_exp_shop(self):
        shop = _event(
            1,
            _cmd(101, "5经验换1攻"),
            _cmd(112),
            _cmd(122, 120, 120, 0, 4, 1, 1, indent=1),
            _cmd(111, 1, 120, 0, 5, 1, indent=1),
            _cmd(102, ["1攻击", "100生命", "取消"], 3, indent=2),
            _cmd(402, 0, "1攻击", indent=2),
            _cmd(315, 1, 1, 0, 5, indent=3),
            _cmd(317, 1, 2, 0, 0, 1, indent=3),
            _cmd(402, 1, "100生命", indent=2),
            _cmd(315, 1, 1, 0, 5, indent=3),
            _cmd(311, 1, 0, 0, 100, False, indent=3),
            _cmd(402, 2, "取消", indent=2),
            _cmd(113, indent=3),
            _cmd(404, indent=2),
            _cmd(411, indent=1),
            _cmd(113, indent=2),
            _cmd(412, indent=1),
            _cmd(413),
            name="经验老人",
        )
        goal = _event(2, _cmd(117, 1), _cmd(101, "你赢了！"), _cmd(354), name="怪物001")
        db = _rmxp_fixture(floor=[shop, goal], common={1: [_cmd(0)]})
        with _fixture_loader(db):
            ir, audit = load_rmxp_7630("synthetic")
        self.assertEqual(audit["exp_shops_parsed"], 1)
        self.assertEqual(len(ir.shops), 1)
        sh = ir.shops[0]
        self.assertEqual((sh.currency, sh.pricing), ("xp", ("fixed",)))
        self.assertEqual([(o.cost, o.attack, o.hp) for o in sh.options], [(5, 1, 0), (5, 0, 100)])

    def test_rmxp_302_shop_with_ce4_keys_and_ce9_consumables(self):
        ce4 = [
            _cmd(111, 1, 5, 0, 1, 0),
            _cmd(126, 1, 1, 0, 1, indent=1),
            _cmd(412),
        ]
        ce9 = [
            _cmd(111, 1, 20, 0, 32, 0),
            _cmd(355, "addhp=$game_variables[61]*$game_variables[13]", indent=1),
            _cmd(655, "$game_actors[$game_variables[1]+1].hp+=addhp", indent=1),
            _cmd(412),
            _cmd(111, 1, 20, 0, 36, 0),
            _cmd(355, "$game_actors[$game_variables[1]+1].str+=$game_variables[65]*$game_variables[13]", indent=1),
            _cmd(412),
        ]
        shop = _event(
            1,
            _cmd(302, 0, 1),
            _cmd(605, 0, 32),
            _cmd(605, 0, 36),
            name="物品商店",
        )
        goal = _event(2, _cmd(117, 1), _cmd(101, "你赢了！"), _cmd(354), name="怪物001")
        db = _rmxp_fixture(
            start=(_cmd(122, 61, 61, 0, 0, 200), _cmd(122, 65, 65, 0, 0, 3)),
            floor=[shop, goal],
            common={1: [_cmd(0)], 4: ce4, 9: ce9},
        )
        items = [None] * 37
        items[1] = SimpleNamespace(name="木钥匙", price=25, common_event_id=0)
        items[32] = SimpleNamespace(name="灵草", price=15, common_event_id=9)
        items[36] = SimpleNamespace(name="红宝石", price=30, common_event_id=9)
        db["items.rxdata"] = items
        with _fixture_loader(db):
            ir, audit = load_rmxp_7630("synthetic")
        self.assertEqual(audit["shops_parsed"], 1)
        sh = ir.shops[0]
        self.assertEqual(
            [(o.cost, o.keys, o.hp, o.attack) for o in sh.options],
            [(25, ((0, 1),), 0, 0), (15, (), 200, 0), (30, (), 0, 3)],
        )

    def test_oneway_collect_free_guard_and_shop_cashout(self):
        shop = ShopIR(1, (1, 0, 1), "金币商店", "gold", ("fixed",), -1,
                      (ShopOption("加攻", 10, attack=5),))
        hp_item = EventIR(2, (2, 0, 1), "hp", 100, "黄血瓶")
        boss = EventIR(3, (2, 0, 2), "monster", (200, 25, 5, 0, 0, False, 1, 0, 0), "怪物001", "魔王")
        cells = {_at(0, 0), _at(1, 0), _at(2, 0), (1, 0, 1), (2, 0, 0), (2, 0, 1), (2, 0, 2)}
        portals = {_at(2, 0): (2, 0, 0)}
        init = IRState(_at(0, 0), 1200, 5, 0, 0, 0, 0, (0, 0, 0, 0), 0, gold=10, shop_counts=())
        ir = StaticTowerIR(
            "oneway_shop_cashout", cells, portals, [hp_item, boss],
            init, (2, 0, 2), _at(99), objective="reach_goal", shops=(shop,),
        )
        analysis = static_solver.TowerAnalysis(ir)
        self.assertFalse(analysis.is_symmetric)
        self.assertEqual(static_solver.validate_tower_health(ir, analysis), (True, None))
        root = Node(init)
        vis, rc, blk = analysis.init_reach(0, init.at)
        cf_node, cf_vis, _, _ = static_solver.collect_free(ir, analysis, root, vis, rc, blk)
        self.assertEqual(cf_node.state.done, 0)
        self.assertEqual(cf_vis, vis)
        sol, meta = static_solver.solve_tower(ir, seconds=2.0, width=30)
        self.assertIsNotNone(sol, meta)
        recs = ir.unpack_route(sol)
        final, _, min_hp = ir.verify_records(recs, require_economy=True)
        self.assertGreaterEqual(min_hp, 1)
        self.assertEqual(final.attack, 10)
        self.assertEqual(recs[0]["类别"], "shop")

    def test_two_page_111_var_gate(self):
        mon = _event(1, _cmd(117, 1), _cmd(122, 130, 130, 1, 0, 1), _cmd(117, 13), name="怪物001")
        cond_ss = SimpleNamespace(switch1_valid=False, switch2_valid=False, variable_valid=False,
                                  self_switch_valid=True, switch1_id=1, switch2_id=1, variable_id=1,
                                  variable_value=0, self_switch_ch="A")
        gate_cmds = [
            _cmd(111, 1, 130, 0, 1, 0),
            _cmd(123, "A", 0, indent=1),
            _cmd(411),
            _cmd(412),
        ]
        gate = SimpleNamespace(
            id=2, name="机关", x=2, y=0,
            pages=[
                SimpleNamespace(list=gate_cmds, move_type=0, trigger=0, through=False,
                                graphic=SimpleNamespace(tile_id=0, character_name="wall"),
                                condition=SimpleNamespace(switch1_valid=False, switch2_valid=False,
                                                          variable_valid=False, self_switch_valid=False)),
                SimpleNamespace(list=[_cmd(0)], move_type=0, trigger=0, through=False,
                                graphic=SimpleNamespace(tile_id=0, character_name=""), condition=cond_ss),
            ],
        )
        goal = _event(3, _cmd(101, "你赢了！"), _cmd(354), _cmd(117, 13), name="终点")
        db = _rmxp_fixture(floor=[mon, gate, goal], common={1: [_cmd(0)]})
        with _fixture_loader(db):
            ir, audit = load_rmxp_7630("synthetic")
        self.assertEqual(audit["var_gates_parsed"], 1)
        self.assertEqual(ir.event_prereqs[ir.event_at[(4, 2, 0)]], 1 << ir.event_at[(4, 1, 0)])
        sol, meta = static_solver.solve_tower(ir, seconds=2, width=30)
        self.assertIsNotNone(sol, meta)

    def test_multi_key_bundle_and_const_var_potion(self):
        key_bundle = _event(
            2,
            _cmd(126, 1, 0, 0, 1),
            _cmd(126, 2, 0, 0, 1),
            _cmd(117, 13),
        )
        const_potion = _event(
            3,
            _cmd(122, 10, 10, 0, 0, 500),
            _cmd(311, 0, 0, 1, 10),
            _cmd(117, 13),
        )
        y_door = _event(5, _cmd(126, 1, 1, 0, 1), _cmd(117, 13), name="黄门")
        b_door = _event(6, _cmd(126, 2, 1, 0, 1), _cmd(117, 13), name="蓝门")
        goal = _event(7, _cmd(101, "你赢了！"), _cmd(354), _cmd(117, 13), name="终点")
        db = _rmxp_fixture(floor=[key_bundle, const_potion, y_door, b_door, goal], common={1: [_cmd(0)]})
        db["items.rxdata"] = [
            None,
            SimpleNamespace(name="黄钥匙"),
            SimpleNamespace(name="蓝钥匙"),
            None,
            SimpleNamespace(name="手册"),
        ]
        with _fixture_loader(db):
            ir, audit = load_rmxp_7630("synthetic")
        key_ev = ir.events[ir.event_at[(4, 2, 0)]]
        self.assertEqual(key_ev.kind, "key")
        self.assertEqual(tuple(sorted(key_ev.value)), ((0, 1), (1, 1)))
        pot_ev = ir.events[ir.event_at[(4, 3, 0)]]
        self.assertEqual(pot_ev.kind, "hp")
        self.assertEqual(pot_ev.value, 500)
        self.assertEqual(audit.get("unhandled_events", 0), 0)

    def test_uncond_vanishing_npc_and_switch_npc_prereq(self):
        def _vanish_page_2():
            return SimpleNamespace(
                list=[_cmd(0)], move_type=0, trigger=0, through=False,
                graphic=SimpleNamespace(tile_id=0, character_name=""),
                condition=SimpleNamespace(
                    switch1_valid=False, switch2_valid=False, variable_valid=False,
                    self_switch_valid=True, self_switch_ch="A",
                ),
            )

        vanish_npc = _event(2, _cmd(101, "Hello"), _cmd(123, "A", 0), name="老人")
        vanish_npc.pages.append(_vanish_page_2())
        sw_npc = _event(3, _cmd(101, "Open"), _cmd(121, 20, 20, 0), _cmd(123, "A", 0), name="贤者")
        sw_npc.pages.append(_vanish_page_2())
        sw_gate = SimpleNamespace(
            id=50,
            name="机关",
            x=5,
            y=0,
            pages=[
                SimpleNamespace(
                    condition=SimpleNamespace(
                        switch1_valid=False, switch1_id=1,
                        switch2_valid=False, switch2_id=1,
                        variable_valid=False, variable_id=1, variable_value=0,
                        self_switch_valid=False, self_switch_ch="A",
                    ),
                    graphic=SimpleNamespace(character_name="wall", tile_id=0, direction=2, pattern=0),
                    list=[_cmd(0)],
                    trigger=0,
                    through=False,
                ),
                SimpleNamespace(
                    condition=SimpleNamespace(
                        switch1_valid=True, switch1_id=20,
                        switch2_valid=False, switch2_id=1,
                        variable_valid=False, variable_id=1, variable_value=0,
                        self_switch_valid=False, self_switch_ch="A",
                    ),
                    graphic=SimpleNamespace(character_name="wall", tile_id=0, direction=2, pattern=0),
                    list=[_cmd(123, "A", 0), _cmd(0)],
                    trigger=0,
                    through=False,
                ),
                SimpleNamespace(
                    condition=SimpleNamespace(
                        switch1_valid=False, switch1_id=1,
                        switch2_valid=False, switch2_id=1,
                        variable_valid=False, variable_id=1, variable_value=0,
                        self_switch_valid=True, self_switch_ch="A",
                    ),
                    graphic=SimpleNamespace(character_name="", tile_id=0, direction=2, pattern=0),
                    list=[_cmd(0)],
                    trigger=0,
                    through=False,
                ),
            ],
        )
        goal = _event(6, _cmd(101, "你赢了！"), _cmd(354), _cmd(117, 13), name="终点")
        db = _rmxp_fixture(floor=[vanish_npc, sw_npc, sw_gate, goal], common={1: [_cmd(0)]})
        with _fixture_loader(db):
            ir, audit = load_rmxp_7630("synthetic")
        self.assertEqual(audit.get("switch_gates_parsed"), 1)
        self.assertIn((4, 2, 0), ir.cells)
        self.assertNotIn((4, 2, 0), ir.event_prereqs)
        self.assertIn((4, 5, 0), ir.event_at)
        self.assertIn((4, 3, 0), ir.event_at)
        self.assertEqual(ir.event_prereqs[ir.event_at[(4, 5, 0)]], 1 << ir.event_at[(4, 3, 0)])
        sol, meta = static_solver.solve_tower(ir, seconds=2, width=30)
        self.assertIsNotNone(sol, meta)

    def test_ce14_linear_v28_custom_ce_shop_and_remote_hotkey_dedup(self):
        ce14_cmds = [
            _cmd(122, 13, 13, 0, 0, 0),
            _cmd(122, 13, 13, 1, 1, 28),
            _cmd(102, ["ATK+2", "DEF+4", "HP+250", "Leave"], 3),
            _cmd(402, 0, "ATK+2"),
            _cmd(125, 1, 1, 13, indent=1),
            _cmd(122, 28, 28, 1, 0, 10, indent=1),
            _cmd(0, indent=1),
            _cmd(402, 1, "DEF+4"),
            _cmd(0, indent=1),
            _cmd(402, 2, "HP+250"),
            _cmd(0, indent=1),
            _cmd(402, 3, "Leave"),
            _cmd(0, indent=1),
            _cmd(404),
            _cmd(0),
        ]
        ce20_cmds = [
            _cmd(102, ["ATK+3(20G)", "Leave"], 1),
            _cmd(402, 0, "ATK+3(20G)", indent=0),
            _cmd(111, 7, 20, 0, indent=1),
            _cmd(125, 1, 0, 20, indent=2),
            _cmd(317, 0, 2, 0, 0, 3, indent=2),
            _cmd(0, indent=2),
            _cmd(412, indent=1),
            _cmd(0, indent=1),
            _cmd(402, 1, "Leave", indent=0),
            _cmd(0, indent=1),
            _cmd(404, indent=0),
            _cmd(0),
        ]
        shop_ce14 = _event(2, _cmd(117, 14), name="GoldShop")
        shop_ce20 = _event(3, _cmd(117, 20), name="HandShop")
        hotkey_a = _event(4, _cmd(111, 11, 14, 0), _cmd(117, 14), _cmd(412), trigger=4, name="Hotkey1")
        hotkey_b = _event(5, _cmd(111, 11, 14, 0), _cmd(117, 14), _cmd(412), trigger=4, name="Hotkey2")
        goal = _event(6, _cmd(101, "你赢了！"), _cmd(354), _cmd(117, 13), name="终点")
        db = _rmxp_fixture(
            start=[_cmd(122, 28, 28, 0, 0, 20)],
            floor=[shop_ce14, shop_ce20, hotkey_a, hotkey_b, goal],
            common={1: [_cmd(0)], 14: ce14_cmds},
        )
        db["commonevents.rxdata"].extend([None] * 3)
        db["commonevents.rxdata"][20] = SimpleNamespace(name="", list=ce20_cmds)
        with _fixture_loader(db):
            ir, _ = load_rmxp_7630("synthetic")
        remote_shops = [s for s in ir.shops if s.remote and s.at != (0, 0, 0)]
        self.assertEqual(len(remote_shops), 1)
        self.assertEqual(remote_shops[0].at, (4, 4, 0))
        local_shops = [s for s in ir.shops if not s.remote]
        self.assertEqual(len(local_shops), 2)
        costs = sorted(s.pricing for s in local_shops)
        self.assertEqual(costs[0], ("fixed",))
        self.assertEqual(costs[1], ("linear", 20, 10))
        fixed_shop = next(s for s in local_shops if s.pricing == ("fixed",))
        self.assertEqual(fixed_shop.options[0].cost, 20)


@unittest.skipUnless(CORPUS_ROOT is not None and CORPUS_ROOT.exists(), "Corpus directory not present")
class CorpusTriageTests(unittest.TestCase):
    def test_level_point_pickups_and_remote_shop(self):
        for rel, count in LEVEL_POINT_TOWERS:
            with self.subTest(tower=rel):
                ir, audit = load_rmxp_7630(CORPUS_ROOT / rel)
                self.assertEqual(audit["ignored_level_items"], 0)
                self.assertEqual([ev.value for ev in ir.events if ev.kind == "lp"], [4] * count)
                shop, = (shop for shop in ir.shops if shop.remote)
                self.assertEqual((shop.currency, shop.pricing, ir.initial.lp), ("lp", ("fixed",), 0))
                self.assertEqual(
                    [(opt.cost, opt.hp, opt.attack, opt.defense, opt.ward) for opt in shop.options],
                    [(1, 125, 0, 0, 0), (1, 0, 1, 0, 0), (1, 0, 0, 2, 0), (1, 0, 0, 0, 5)],
                )

    def test_gimmick_and_custom_combat_triage(self):
        for rel, flag in (
            (KNOWN / "641_6700417 - 画屏", "nonstandard_gimmick"),
            (UNKNOWN / "寻死之路", "nonstandard_gimmick"),
            (KNOWN / "641_6700417 - 假·小法师之塔", "custom_combat_formula"),
        ):
            with self.subTest(tower=rel):
                rec = screen_rmxp_tower(CORPUS_ROOT / rel, str(rel), "triage")
                self.assertEqual(rec["tier"], "S2_gimmick_or_unsupported")
                self.assertTrue(rec[flag])
                with self.assertRaises(UnsupportedTowerError):
                    load_rmxp_7630(CORPUS_ROOT / rel)

        for rel in (
            KNOWN / "地獄魔魂 - 诡计魔塔（陷阱魔塔）",
            KNOWN / "xxxxxxxxxxxl7 - 24层改版",
        ):
            with self.subTest(tower=rel):
                ir, _ = load_rmxp_7630(CORPUS_ROOT / rel)
                self.assertTrue(ir.events)

    def test_p1_triage_and_playable_controls(self):
        for rel, reason in P1_TOWERS:
            with self.subTest(tower=rel):
                rec = screen_rmxp_tower(CORPUS_ROOT / rel, str(rel), "triage")
                self.assertEqual(rec["tier"], "S2_gimmick_or_unsupported")
                self.assertIn(f"nonstandard_gimmick:{reason}", rec["tier_reasons"])
                with self.assertRaisesRegex(UnsupportedTowerError, reason):
                    load_rmxp_7630(CORPUS_ROOT / rel)
        for rel in (
            KNOWN / "641_6700417 - 雨", KNOWN / "阻激夹域 - RGB魔塔",
            KNOWN / "鑿嘂鵽 - 魔魔塔塔我的家", KNOWN / "时光无限停止 - 剑域",
            KNOWN / "暗de回廊 - 某塔", UNKNOWN / "夺回我的塔",
        ):
            with self.subTest(tower=rel):
                rec = screen_rmxp_tower(CORPUS_ROOT / rel, str(rel), "triage")
                self.assertIsNone(rec["parse_error"])
                self.assertNotIn(rec["nonstandard_gimmick"], {reason for _, reason in P1_TOWERS})
                self.assertTrue(load_rmxp_7630(CORPUS_ROOT / rel)[0].events)

        rel = UNKNOWN / "拯救死刑者测试版"
        rec = screen_rmxp_tower(CORPUS_ROOT / rel, str(rel), "triage")
        self.assertEqual(rec["tier"], "S1_classic_static")
        self.assertIsNone(rec["nonstandard_gimmick"])
        with self.assertRaisesRegex(UnsupportedTowerError, "autonomous moving events"):
            load_rmxp_7630(CORPUS_ROOT / rel)

    def test_ce11_equipment_collision_in_corpus(self):
        for rel, positions, keys in (
            (KNOWN / "130_709 - 刘氏十层塔", {(15, 12, 11), (15, 14, 11)},
             {"黄钥匙": 27, "蓝钥匙": 8, "红钥匙": 1}),
            (UNKNOWN / "雪莲魔塔", {(9, 7, 2), (10, 17, 7), (14, 11, 12), (15, 7, 2)},
             {"黄钥匙": 30, "蓝钥匙": 4}),
        ):
            with self.subTest(tower=rel):
                ir, audit = load_rmxp_7630(CORPUS_ROOT / rel)
                self.assertFalse(positions & {event.at for event in ir.events if event.kind == "key"})
                self.assertTrue(positions <= ir.cells)
                self.assertEqual({e.at for e in ir.events if e.kind == "equip"}, positions)
                self.assertEqual(audit["equip_items_parsed"], len(positions))
                self.assertEqual(audit["ignored_equip_items"], 0)
                rec = screen_rmxp_tower(CORPUS_ROOT / rel, str(rel), "triage")
                self.assertEqual(rec["keys_by_name"], keys)

    def test_cosmetic_dark_walls_open_and_gated_events_stay_blocked(self):
        for rel, opened, points, walkable in (
            (POND, 7, {10: range(24, 30), 12: (8,)}, True),
            (DEMON, 0, {4: (27,), 5: range(17, 21)}, False),
            (LIMIT, None, {10: range(5, 10)}, False),
            (MAZE, None, {1: (7,), 9: (12,)}, True),
        ):
            with self.subTest(tower=rel):
                ir, audit = load_rmxp_7630(CORPUS_ROOT / rel)
                if opened is not None:
                    screen = screen_rmxp_tower(CORPUS_ROOT / rel, str(rel), "triage")
                    self.assertEqual(screen["dark_wall_count"], 7 if walkable else 11)
                    self.assertEqual(audit["pure_dark_walls_opened"], opened)
                for mid, eids in points.items():
                    raw = load(CORPUS_ROOT / rel / "Data" / f"Map{mid:03d}.rxdata")
                    for eid in eids:
                        event = raw.events[eid]
                        pos = (mid, event.x, event.y)
                        with self.subTest(map=mid, event=eid):
                            if walkable:
                                self.assertIn(pos, ir.cells)
                                self.assertNotIn(pos, ir.event_at)
                            elif rel == DEMON and mid == 4:
                                self.assertIn(pos, ir.event_at)
                                self.assertIn(ir.event_at[pos], ir.event_prereqs)
                            else:
                                self.assertNotIn(pos, ir.cells)
        rel = KNOWN / "0819XBW - 极简塔v1.1"
        self.assertGreater(screen_rmxp_tower(CORPUS_ROOT / rel, str(rel), "triage")["dark_wall_count"], 0)

    def test_real_xp_shops_and_paid_toll(self):
        for rel, expected in ((XIAOMING, {(9, 26)}), (SHENYIN, {(13, 12), (21, 10)})):
            with self.subTest(tower=rel):
                ir, audit = load_rmxp_7630(CORPUS_ROOT / rel)
                xp_shops = {(shop.at[0], shop.id) for shop in ir.shops if shop.currency == "xp"}
                self.assertTrue(expected <= xp_shops)
                self.assertEqual(audit["exp_shops_parsed"], len(xp_shops))
                if rel == SHENYIN:
                    self.assertIn((23, 39, 500), {(e.at[0], e.id, e.value)
                                                 for e in ir.events if e.kind == "toll"})
                    self.assertGreater(audit["tolls_parsed"], 0)

    def test_real_health_checks_and_batch_status(self):
        rejected = {DISCONNECTED: "goal_unreachable", HUNT: "opening_deadlock", SMALL: "boss_unbreakable"}
        rows = []
        for rel, reason in rejected.items():
            with self.subTest(tower=rel):
                entry, ir = _evaluate_rmxp_tower(CORPUS_ROOT, str(rel), "7630", "small", 0, 1)
                self.assertEqual(static_solver.validate_tower_health(ir), (False, reason))
                self.assertEqual((entry["status"], entry["note"]), ("invalid_static", f"health_check:{reason}"))
                rows.append(entry)
        for rel in (
            KNOWN / "魔唤天空kmt - 天空魔塔1", KNOWN / "魔唤天空kmt - 天空魔塔2",
            UNKNOWN / "RGB!", KNOWN / "加文斯利 - 杂鱼魔塔", MAZE,
            UNKNOWN / "雪莲魔塔", KNOWN / "结界卫兵 - 雪山魔塔",
        ):
            with self.subTest(tower=rel):
                ir, _ = load_rmxp_7630(CORPUS_ROOT / rel)
                self.assertEqual(static_solver.validate_tower_health(ir), (True, None))
        s0_report = _render_report([], rows, seconds=15, width=400)
        self.assertIn("8/23", s0_report)
        self.assertIn("0 / 0", s0_report)
        shop_report = _render_shop_report([], rows, rows, all_s1=False, missing_s1=(), seconds=15, width=300)
        self.assertIn("1/7", shop_report)
        self.assertIn("2/11", shop_report)
        self.assertIn("0 / 0", shop_report)

    def test_evaluate_marks_stateful_dynamic_named_traits_unsupported(self):
        fake_ir = _tower([EventIR(1, _at(1), "goal", False, "终点")], {_at(0), _at(1)})
        fake_audit = {"unmodeled_named_traits": {9960: 2}}
        with patch("mota.batch_bench.load_rmxp_7630", return_value=(fake_ir, fake_audit)):
            entry, ir = _evaluate_rmxp_tower(CORPUS_ROOT, "fake_tower", "7630", "small", 1, 10)
        self.assertIs(ir, fake_ir)
        self.assertEqual(entry["status"], "unsupported")
        self.assertIn("9960", entry["note"])

    def test_ce4_zero_key_dark_wall_opens_only_when_unguarded(self):
        def _p2_event(x, *cmds, name="", ss="A"):
            ev = _event(x, *cmds, name=name)
            ev.pages.append(SimpleNamespace(
                list=[_cmd(0)], move_type=0, trigger=0, through=False,
                graphic=SimpleNamespace(tile_id=0, character_name=""),
                condition=SimpleNamespace(switch1_valid=False, switch2_valid=False,
                                          variable_valid=False, self_switch_valid=True,
                                          self_switch_ch=ss),
            ))
            return ev

        ce4 = [
            _cmd(355, "$game_variables[5]=0"),
            _cmd(655, '$game_variables[5]=1 if @a=="黄门"'),
            _cmd(111, 12, '@a=="网"'),
            _cmd(117, 15, indent=1),
            _cmd(412),
            _cmd(111, 1, 5, 0, 0, 0),
            _cmd(117, 13, indent=1),
            _cmd(412),
        ]
        free_wall = _p2_event(1, _cmd(117, 4), name="暗墙")
        guarded_wall = _p2_event(2, _cmd(117, 4), _cmd(102, ["打开", "放弃"], 0), name="暗墙")
        door_wall = _p2_event(3, _cmd(122, 5, 5, 0, 0, 1), _cmd(117, 4), name="机构门")
        named_door = _p2_event(4, _cmd(117, 4), name="网")
        boss = _event(5, _cmd(117, 1), _cmd(354), name="怪物001")
        db = _rmxp_fixture(floor=[free_wall, guarded_wall, door_wall, named_door, boss], common={4: ce4})
        with _fixture_loader(db):
            ir, audit = load_rmxp_7630("synthetic")
        self.assertEqual(audit["pure_dark_walls_opened"], 1)
        self.assertIn((4, 1, 0), ir.cells)
        self.assertNotIn((4, 2, 0), ir.cells)
        self.assertEqual([e.kind for e in ir.events if e.at == (4, 3, 0)], ["door"])
        self.assertNotIn((4, 4, 0), ir.cells)

    def test_monster_kill_counter_gate_uses_event_prereqs_and_verifies(self):
        def _var_gate(eid, vid, kval, name="暗墙?"):
            p0 = SimpleNamespace(
                condition=SimpleNamespace(switch1_valid=False, switch2_valid=False, variable_valid=False,
                                          self_switch_valid=False, variable_id=0, variable_value=0, self_switch_ch="A"),
                graphic=SimpleNamespace(tile_id=0, character_name="wall"),
                trigger=0, through=False, list=[_cmd(0)],
            )
            p1 = SimpleNamespace(
                condition=SimpleNamespace(switch1_valid=False, switch2_valid=False, variable_valid=True,
                                          self_switch_valid=False, variable_id=vid, variable_value=kval, self_switch_ch="A"),
                graphic=SimpleNamespace(tile_id=0, character_name="wall"),
                trigger=4, through=False, list=[_cmd(117, 13), _cmd(122, vid, vid, 0, 0, 0), _cmd(0)],
            )
            p2 = SimpleNamespace(
                condition=SimpleNamespace(switch1_valid=False, switch2_valid=False, variable_valid=False,
                                          self_switch_valid=True, variable_id=0, variable_value=0, self_switch_ch="A"),
                graphic=SimpleNamespace(tile_id=0, character_name=""),
                trigger=0, through=False, list=[_cmd(0)],
            )
            return SimpleNamespace(id=eid, name=name, x=eid, y=0, pages=[p0, p1, p2])

        g1 = _event(1, _cmd(117, 1), _cmd(122, 115, 115, 1, 0, 1), _cmd(117, 13), name="怪物001")
        g2 = _event(2, _cmd(117, 1), _cmd(122, 115, 115, 1, 0, 1), _cmd(117, 13), name="怪物001")
        gate = _var_gate(3, 115, 2)
        goal = _event(4, _cmd(101, "你赢了！"), _cmd(354), _cmd(117, 13), name="终点")
        # Separate impure counter touched by an NPC should stay blocked.
        g3 = _event(5, _cmd(117, 1), _cmd(122, 116, 116, 1, 0, 1), _cmd(117, 13), name="怪物001")
        npc = _event(6, _cmd(122, 116, 116, 0, 0, 1), name="npc")
        bad_gate = _var_gate(7, 116, 1, name="假暗墙")
        db = _rmxp_fixture(floor=[g1, g2, gate, goal, g3, npc, bad_gate], common={1: [_cmd(0)]})
        with _fixture_loader(db):
            ir, audit = load_rmxp_7630("synthetic")
        self.assertEqual(audit["var_gates_parsed"], 1)
        gate_idx = ir.event_at[(4, 3, 0)]
        self.assertEqual(ir.events[gate_idx].kind, "talk")
        self.assertEqual(ir.event_prereqs[gate_idx], (1 << ir.event_at[(4, 1, 0)]) | (1 << ir.event_at[(4, 2, 0)]))
        self.assertNotIn((4, 7, 0), ir.cells)
        sol, meta = static_solver.solve_tower(ir, seconds=2, width=50)
        self.assertIsNotNone(sol, meta)
        records = ir.unpack_route(sol)
        final, _, _ = ir.verify_records(records, require_economy=True)
        self.assertGreaterEqual(final.hp, 1)

    def test_monotone_equip_slot_replacement_order_independent_and_shop_safe(self):
        def _wpn(name, atk_p, def_p=0, ward_p=0):
            return SimpleNamespace(
                name=name, atk=0, pdef=0, mdef=0,
                str_plus=atk_p, dex_plus=def_p, agi_plus=0, int_plus=ward_p,
                plus_state_set=[],
            )

        ce11 = [
            cmd for index, kind in enumerate(("item", "weapon", "armor"), 1)
            for cmd in (_cmd(111, 1, 78, 0, index, 0),
                        _cmd(355, f"$game_party.gain_{kind}($game_variables[20],", indent=1),
                        _cmd(655, " +1)", indent=1), _cmd(412))
        ]
        call = lambda cat, iid: (_cmd(122, 78, 78, 0, 0, cat), _cmd(122, 20, 20, 0, 0, iid), _cmd(117, 11))
        iron = _event(3, *call(2, 1), name="铁剑")
        silver = _event(4, *call(2, 2), name="银剑")
        shop = _event(
            1,
            _cmd(102, ["买+5攻"], 0), _cmd(402, 0),
            _cmd(125, 1, 0, 10, indent=1), _cmd(317, 1, 2, 0, 0, 5, indent=1), _cmd(404),
            name="商店",
        )
        goal = _event(5, _cmd(117, 1), _cmd(101, "你赢了！"), _cmd(354), name="怪物002")
        db = _rmxp_fixture(
            start=(_cmd(125, 0, 0, 10),),
            floor=[shop, iron, silver, goal],
            common={1: [_cmd(0)], 11: ce11},
        )
        db["map002.rxdata"].events[1].pages[0].list[-1].parameters[2] = 2
        db["weapons.rxdata"] = [None, _wpn("铁剑", 10), _wpn("银剑", 30)]
        db["enemies.rxdata"].append(SimpleNamespace(name="Boss", maxhp=45, atk=1, pdef=44))
        with _fixture_loader(db):
            ir, audit = load_rmxp_7630("synthetic")
        self.assertEqual(audit["equip_items_parsed"], 2)
        self.assertEqual(audit["ignored_equip_items"], 0)
        self.assertTrue(ir.uses_equip_state)
        self.assertEqual(ir.initial.equips, ((0, 0, 0),))

        # Verify order-independence: Iron -> Silver AND Silver -> Iron both yield +30 (not +40).
        s0 = ir.initial
        i_idx = ir.event_at[(4, 3, 0)]
        s_idx = ir.event_at[(4, 4, 0)]
        s_is = ir.resolve(ir.resolve(s0, i_idx, (4, 2, 0)), s_idx, (4, 3, 0))
        s_si = ir.resolve(ir.resolve(s0, s_idx, (4, 3, 0)), i_idx, (4, 4, 0))
        self.assertEqual((s_is.attack, s_is.equips), (s0.attack + 30, ((30, 0, 0),)))
        self.assertEqual((s_si.attack, s_si.equips), (s0.attack + 30, ((30, 0, 0),)))

        # Boss pdef=44 requires base atk(10?) + silver(+30) + shop(+5) => base atk=10 + 30 + 5 = 45 > 44.
        sol, meta = static_solver.solve_tower(ir, seconds=2, width=50)
        self.assertIsNotNone(sol, meta)
        records = ir.unpack_route(sol)
        final, _, _ = ir.verify_records(records, require_economy=True)
        self.assertEqual(final.equips, ((30, 0, 0),))

    def test_non_monotone_equip_slot_falls_back_to_ignored(self):
        def _wpn(name, atk_p, def_p):
            return SimpleNamespace(
                name=name, atk=0, pdef=0, mdef=0,
                str_plus=atk_p, dex_plus=def_p, agi_plus=0, int_plus=0,
                plus_state_set=[],
            )

        ce11 = [
            cmd for index, kind in enumerate(("item", "weapon", "armor"), 1)
            for cmd in (_cmd(111, 1, 78, 0, index, 0),
                        _cmd(355, f"$game_party.gain_{kind}($game_variables[20],", indent=1),
                        _cmd(655, " +1)", indent=1), _cmd(412))
        ]
        call = lambda cat, iid: (_cmd(122, 78, 78, 0, 0, cat), _cmd(122, 20, 20, 0, 0, iid), _cmd(117, 11))
        w1 = _event(1, *call(2, 1), name="攻剑")
        w2 = _event(2, *call(2, 2), name="防剑")
        boss = _event(3, _cmd(117, 1), _cmd(101, "你赢了！"), _cmd(354), name="怪物001")
        db = _rmxp_fixture(floor=[w1, w2, boss], common={1: [_cmd(0)], 11: ce11})
        db["weapons.rxdata"] = [None, _wpn("攻剑", 10, 0), _wpn("防剑", 0, 10)]
        with _fixture_loader(db):
            ir, audit = load_rmxp_7630("synthetic")
            rec = screen_rmxp_tower("synthetic", "synthetic", "triage")
        self.assertEqual(audit["equip_items_parsed"], 0)
        self.assertEqual(audit["ignored_equip_items"], 2)
        self.assertEqual(audit["ignored_equip_reason"], "manual_equip_slot")
        self.assertFalse(any(e.kind == "equip" for e in ir.events))
        from mota.corpus_screen import classify_tower

        self.assertEqual(rec["static_gimmick"], "manual_equip_slot")
        self.assertEqual(
            classify_tower({**rec, "template_family": "7630_v1", "monsters_total": 5})[0],
            "S2_gimmick_or_unsupported",
        )

    def test_ce7_landing_skips_opposite_alt_marker_and_ignores_self_transfer(self):
        from mota.adapters.rmxp_7630 import _pick_ce7_landing

        dst_map = SimpleNamespace(
            width=20,
            height=15,
            events={
                1: SimpleNamespace(id=1, name="下楼", x=1, y=13),
                2: SimpleNamespace(id=2, name="上楼", x=18, y=1),
                4: SimpleNamespace(id=4, name="下楼", x=1, y=11),
                5: SimpleNamespace(id=5, name="下楼", x=17, y=1),
            },
        )
        cells = {(4, 1, 12), (4, 2, 13), (4, 17, 2), (4, 18, 2)}
        self.assertEqual(_pick_ce7_landing(4, dst_map, 1, False, cells), (1, 13))
        self.assertEqual(_pick_ce7_landing(4, dst_map, -1, False, cells), (18, 1))

        # An event on tile (4, 2, 0) starting with an in-place 201 alignment to (4, 2, 0)
        # must not become a self-loop portal that swallows its item grant.
        inplace_grant = _event(
            2,
            _cmd(201, 0, 4, 2, 0, 0, 0),
            _cmd(126, 1, 0, 0, 2),
            name="剧情给钥匙",
        )
        boss = _event(3, _cmd(117, 1), _cmd(101, "你赢了！"), _cmd(354), name="怪物001")
        db = _rmxp_fixture(floor=[inplace_grant, boss], common={1: [_cmd(0)]})
        with _fixture_loader(db):
            ir, _ = load_rmxp_7630("synthetic")
        self.assertNotIn((4, 2, 0), ir.portals)
        self.assertTrue(any(e.at == (4, 2, 0) and e.kind == "key" and e.value == (0, 2) for e in ir.events))

    def _p3_gate(self, x, *, vid=0, kval=0, sw1=0, sw2=0, cmds1=None, name="暗墙?"):
        def _cond(*, v=0, kv=0, s1=0, s2=0, ss=None):
            return SimpleNamespace(
                switch1_valid=bool(s1), switch2_valid=bool(s2), variable_valid=bool(v),
                self_switch_valid=bool(ss), switch1_id=s1 or 1, switch2_id=s2 or 1,
                variable_id=v, variable_value=kv, self_switch_ch=ss or "A",
            )

        p0 = SimpleNamespace(
            condition=_cond(), graphic=SimpleNamespace(tile_id=0, character_name="wall"),
            trigger=0, through=False, list=[_cmd(0)],
        )
        p1 = SimpleNamespace(
            condition=_cond(v=vid, kv=kval, s1=sw1, s2=sw2),
            graphic=SimpleNamespace(tile_id=0, character_name="wall"),
            trigger=4, through=False, list=list(cmds1 or [_cmd(117, 13), _cmd(0)]),
        )
        p2 = SimpleNamespace(
            condition=_cond(ss="A"), graphic=SimpleNamespace(tile_id=0, character_name=""),
            trigger=0, through=False, list=[_cmd(0)],
        )
        return SimpleNamespace(id=x, name=name, x=x, y=0, pages=[p0, p1, p2])

    def test_boss_suffix_monster_names_parsed_and_feed_var_gates(self):
        boss_mon = _event(1, _cmd(117, 1), _cmd(122, 140, 140, 1, 0, 1), _cmd(117, 13), name="怪物001B")
        gate = self._p3_gate(2, vid=140, kval=1)
        goal = _event(3, _cmd(101, "你赢了！"), _cmd(354), _cmd(117, 13), name="终点")
        db = _rmxp_fixture(floor=[boss_mon, gate, goal], common={1: [_cmd(0)]})
        with _fixture_loader(db):
            ir, audit = load_rmxp_7630("synthetic")
        mon_idx = ir.event_at[(4, 1, 0)]
        gate_idx = ir.event_at[(4, 2, 0)]
        self.assertEqual(ir.events[mon_idx].kind, "monster")
        self.assertEqual(audit["var_gates_parsed"], 1)
        self.assertEqual(ir.event_prereqs[gate_idx], 1 << mon_idx)
        sol, meta = static_solver.solve_tower(ir, seconds=2, width=50)
        self.assertIsNotNone(sol, meta)
        final, _, _ = ir.verify_records(ir.unpack_route(sol), require_economy=True)
        self.assertGreaterEqual(final.hp, 1)

    def test_multipage_ungated_dark_wall_opens_while_gated_stays_blocked(self):
        ce4 = [
            _cmd(355, "$game_variables[5]=0"),
            _cmd(111, 1, 5, 0, 0, 0),
            _cmd(117, 13, indent=1),
            _cmd(412),
        ]
        free_3p = self._p3_gate(1, cmds1=[_cmd(117, 4), _cmd(0)], name="暗墙?")
        gated_3p = self._p3_gate(2, sw2=77, cmds1=[_cmd(117, 4), _cmd(0)], name="暗墙?")
        goal = _event(3, _cmd(117, 1), _cmd(354), name="怪物001")
        db = _rmxp_fixture(floor=[free_3p, gated_3p, goal], common={1: [_cmd(0)], 4: ce4})
        with _fixture_loader(db):
            ir, audit = load_rmxp_7630("synthetic")
        self.assertEqual(audit["pure_dark_walls_opened"], 1)
        self.assertIn((4, 1, 0), ir.cells)
        self.assertNotIn((4, 2, 0), ir.cells)

    def test_per_map_reused_var_gate_and_template_v115_reset(self):
        m4_a = _event(1, _cmd(117, 1), _cmd(122, 115, 115, 1, 0, 1), _cmd(117, 13), name="怪物001")
        m4_b = _event(2, _cmd(117, 1), _cmd(122, 115, 115, 1, 0, 1), _cmd(117, 13), name="怪物001")
        gate4 = self._p3_gate(3, vid=115, kval=2, cmds1=[_cmd(117, 13), _cmd(122, 115, 115, 0, 0, 0), _cmd(0)])
        mon_p1_var = _event(4, _cmd(117, 1), _cmd(117, 13), name="怪物001")
        mon_p1_var.pages.append(SimpleNamespace(
            list=[_cmd(122, 151, 151, 1, 0, 1), _cmd(0)], move_type=0, trigger=0, through=False,
            graphic=SimpleNamespace(tile_id=0, character_name=b""),
            condition=SimpleNamespace(switch1_valid=False, switch2_valid=False,
                                      variable_valid=False, self_switch_valid=True, self_switch_ch="A"),
        ))
        gate_tpl = self._p3_gate(5, vid=151, kval=1, cmds1=[_cmd(117, 13), _cmd(122, 115, 115, 0, 0, 0), _cmd(0)])
        portal = _event(6, _cmd(201, 0, 5, 0, 0), name="上楼")

        m5_a = _event(1, _cmd(117, 1), _cmd(122, 115, 115, 1, 0, 1), _cmd(117, 13), name="怪物001")
        gate5 = self._p3_gate(2, vid=115, kval=1, cmds1=[_cmd(117, 13), _cmd(122, 115, 115, 0, 0, 0), _cmd(0)])
        goal5 = _event(3, _cmd(101, "你赢了！"), _cmd(354), _cmd(117, 13), name="终点")

        db = _rmxp_fixture(
            floor=[m4_a, m4_b, gate4, mon_p1_var, gate_tpl, portal],
            top=[m5_a, gate5, goal5],
            common={1: [_cmd(0)]},
        )
        with _fixture_loader(db):
            ir, audit = load_rmxp_7630("synthetic")
        self.assertEqual(audit["var_gates_parsed"], 3)
        self.assertEqual(
            ir.event_prereqs[ir.event_at[(4, 3, 0)]],
            (1 << ir.event_at[(4, 1, 0)]) | (1 << ir.event_at[(4, 2, 0)]),
        )
        self.assertEqual(ir.event_prereqs[ir.event_at[(4, 5, 0)]], 1 << ir.event_at[(4, 4, 0)])
        self.assertEqual(ir.event_prereqs[ir.event_at[(5, 2, 0)]], 1 << ir.event_at[(5, 1, 0)])

    def test_switch_gated_barrier_from_monster_or_door_prereq(self):
        mon = _event(1, _cmd(117, 1), _cmd(121, 60, 60, 0), _cmd(117, 13), name="怪物001")
        door = _event(2, _cmd(121, 61, 61, 0), _cmd(117, 13), name="红门")
        dw_setter = _event(3, _cmd(121, 62, 62, 0), _cmd(117, 13), name="暗墙")
        gate_mon = self._p3_gate(4, sw1=60)
        gate_door = self._p3_gate(5, sw1=61)
        gate_dw = self._p3_gate(6, sw1=62, name="被墙锁住的门")
        goal = _event(7, _cmd(101, "你赢了！"), _cmd(354), _cmd(117, 13), name="终点")
        db = _rmxp_fixture(
            floor=[mon, door, dw_setter, gate_mon, gate_door, gate_dw, goal],
            common={1: [_cmd(0)]},
        )
        with _fixture_loader(db):
            ir, audit = load_rmxp_7630("synthetic")
        self.assertEqual(audit["switch_gates_parsed"], 2)
        self.assertEqual(ir.event_prereqs[ir.event_at[(4, 4, 0)]], 1 << ir.event_at[(4, 1, 0)])
        self.assertEqual(ir.event_prereqs[ir.event_at[(4, 5, 0)]], 1 << ir.event_at[(4, 2, 0)])
        self.assertNotIn((4, 6, 0), ir.cells)

    def test_ce4_free_dark_wall_with_unconditional_switch_opens_without_unblocking_switch_gate(self):
        def _p2_wall(x, *cmds, name="暗墙"):
            ev = _event(x, *cmds, name=name)
            ev.pages.append(SimpleNamespace(
                list=[_cmd(0)], move_type=0, trigger=0, through=False,
                graphic=SimpleNamespace(tile_id=0, character_name=""),
                condition=SimpleNamespace(switch1_valid=False, switch2_valid=False,
                                          variable_valid=False, self_switch_valid=True,
                                          self_switch_ch="A"),
            ))
            return ev

        ce4 = [
            _cmd(355, "$game_variables[5]=0"),
            _cmd(111, 1, 5, 0, 0, 0),
            _cmd(117, 13, indent=1),
            _cmd(412),
        ]
        open_sw = _p2_wall(1, _cmd(117, 4), _cmd(121, 57, 57, 0))
        gated_sw = self._p3_gate(2, sw1=57, cmds1=[_cmd(117, 4), _cmd(0)], name="暗墙?")
        off_sw = _p2_wall(3, _cmd(117, 4), _cmd(121, 58, 58, 1))
        cond_sw = _p2_wall(4, _cmd(117, 4), _cmd(121, 59, 59, 0, indent=1))
        goal = _event(5, _cmd(117, 1), _cmd(354), name="怪物001")
        db = _rmxp_fixture(floor=[open_sw, gated_sw, off_sw, cond_sw, goal], common={1: [_cmd(0)], 4: ce4})
        with _fixture_loader(db):
            ir, audit = load_rmxp_7630("synthetic")
        self.assertEqual(audit["pure_dark_walls_opened"], 1)
        self.assertEqual(audit["switch_gates_parsed"], 0)
        self.assertIn((4, 1, 0), ir.cells)
        self.assertNotIn((4, 2, 0), ir.cells)
        self.assertNotIn((4, 3, 0), ir.cells)
        self.assertNotIn((4, 4, 0), ir.cells)

    def test_ce17_top_level_unconditional_enemy_overrides_only(self):
        ce17 = [
            _cmd(355, "$data_enemies[1].atk = 1200"),
            _cmd(655, "$data_enemies[1].pdef = 30"),
            _cmd(655, "$data_enemies[1].eva = 3"),
            _cmd(655, "if $game_switches[1]"),
            _cmd(655, "$data_enemies[1].atk = 9999"),
            _cmd(655, "end"),
            _cmd(655, "$data_enemies[1].maxhp = 8888 if $game_switches[2]"),
            _cmd(111, 0, 1, 0),
            _cmd(355, "$data_enemies[1].pdef = 7777", indent=1),
            _cmd(412),
            _cmd(0),
        ]
        # StartMap explicit override for maxhp must win over CE#17 / Enemies.rxdata
        start_cmds = [
            _cmd(355, "$game_actors[1].hp=5000"),
            _cmd(655, "$game_actors[1].str=100"),
            _cmd(655, "$game_actors[1].dex=50"),
            _cmd(655, "$data_enemies[1].maxhp = 250"),
            _cmd(201, 0, 4, 0, 0),
        ]
        boss = _event(2, _cmd(117, 1), _cmd(354), name="怪物001")
        db = _rmxp_fixture(
            start=start_cmds,
            floor=[boss],
            common={1: [_cmd(0)], 17: ce17},
        )
        with _fixture_loader(db):
            ir, _ = load_rmxp_7630("synthetic")
        monsters = [e for e in ir.events if e.kind == "monster"]
        boss_ev = next(e for e in monsters if e.at == (4, 2, 0))
        # value = (hp, atk, pdef, xp, first, magic, hits, solid, gold, ...)
        val = boss_ev.value
        self.assertEqual(val[0], 250)   # StartMap override won
        self.assertEqual(val[1], 1200)  # CE#17 unconditional top-level override applied
        self.assertEqual(val[2], 30)    # CE#17 unconditional override applied, indent=1 ignored

    def test_hand_gold_shop_shared_post_choice_cost_and_lazy_init(self):
        shop = _event(
            2,
            _cmd(111, 1, 154, 0, 0, 0),
            _cmd(122, 154, 154, 0, 0, 15, indent=1),
            _cmd(412),
            _cmd(111, 12, b"$game_party.gold>=$game_variables[154]"),
            _cmd(102, [b"+2 ATK", b"+350 HP", b"Leave"], 4, indent=1),
            _cmd(402, 0, b"+2 ATK", indent=1),
            _cmd(355, b"$game_actors[$game_variables[1]+1].str+=2", indent=2),
            _cmd(402, 1, b"+350 HP", indent=1),
            _cmd(355, b"$game_actors[$game_variables[1]+1].hp+=350", indent=2),
            _cmd(402, 2, b"Leave", indent=1),
            _cmd(115, indent=2),
            _cmd(403, indent=1),
            _cmd(115, indent=2),
            _cmd(404, indent=1),
            _cmd(125, 1, 1, 154, indent=1),
            _cmd(122, 154, 154, 1, 0, 1, indent=1),
            _cmd(412),
            name="商店",
        )
        goal = _event(1, _cmd(117, 1), _cmd(354), name="怪物001")
        db = _rmxp_fixture(
            start=[_cmd(125, 0, 0, 40)],
            floor=[shop, goal],
            common={1: [_cmd(0)]},
        )
        with _fixture_loader(db):
            ir, audit = load_rmxp_7630("synthetic")
        self.assertEqual(audit["shops_parsed"], 1)
        self.assertEqual(audit["ignored_shops"], 0)
        self.assertEqual(len(ir.shops), 1)
        s = ir.shops[0]
        self.assertEqual(s.currency, "gold")
        self.assertEqual(s.pricing, ("linear", 15, 1))
        self.assertEqual([(o.label, o.attack, o.hp) for o in s.options], [("+2 ATK", 2, 0), ("+350 HP", 0, 350)])
        best, _ = static_solver.solve_tower(ir, width=32, seconds=2.0)
        self.assertIsNotNone(best)
        records = ir.unpack_route(best)
        final, _, _ = ir.verify_records(records, require_economy=True)
        self.assertGreater(final.hp, 0)

    def test_script_exp_shop_dynamic_actor_index(self):
        exp_shop = _event(
            2,
            _cmd(102, [b"80EXP LV+1", b"30EXP ATK+2", b"Esc"], 3),
            _cmd(402, 0, b"80EXP LV+1"),
            _cmd(111, 12, b"$game_actors[$game_variables[1]+1].exp>=80", indent=1),
            _cmd(355, b"$game_actors[$game_variables[1]+1].level+=1", indent=2),
            _cmd(655, b"$game_actors[$game_variables[1]+1].hp+=400", indent=2),
            _cmd(655, b"$game_actors[$game_variables[1]+1].str+=2", indent=2),
            _cmd(655, b"$game_actors[$game_variables[1]+1].dex+=2", indent=2),
            _cmd(655, b"$game_actors[$game_variables[1]+1].exp-=80", indent=2),
            _cmd(412, indent=1),
            _cmd(402, 1, b"30EXP ATK+2"),
            _cmd(111, 12, b"$game_actors[$game_variables[1]+1].exp>=30", indent=1),
            _cmd(355, b"$game_actors[$game_variables[1]+1].str+=2", indent=2),
            _cmd(655, b"$game_actors[$game_variables[1]+1].exp-=30", indent=2),
            _cmd(412, indent=1),
            _cmd(402, 2, b"Esc"),
            _cmd(404),
            name="商店",
        )
        goal = _event(1, _cmd(117, 1), _cmd(354), name="怪物001")
        db = _rmxp_fixture(floor=[exp_shop, goal], common={1: [_cmd(0)]})
        # Flat actor levels => parsed cleanly as a static EXP shop
        with _fixture_loader(db), patch("mota.adapters.rmxp_7630._flat_actor_levels", return_value=True):
            ir, audit = load_rmxp_7630("synthetic")
        self.assertEqual(audit["exp_shops_parsed"], 1)
        self.assertEqual(audit["ignored_shops"], 0)
        self.assertEqual(
            [(o.cost, o.hp, o.attack, o.defense) for o in ir.shops[0].options],
            [(80, 400, 2, 2), (30, 0, 2, 0)],
        )
        best, _ = static_solver.solve_tower(ir, width=32, seconds=2.0)
        self.assertIsNotNone(best)
        records = ir.unpack_route(best)
        final, _, _ = ir.verify_records(records, require_economy=True)
        self.assertGreater(final.hp, 0)
        # Non-flat actor levels => level+=1 branch must remain strictly rejected
        with _fixture_loader(db), patch("mota.adapters.rmxp_7630._flat_actor_levels", return_value=False):
            ir_nf, audit_nf = load_rmxp_7630("synthetic")
        self.assertEqual(audit_nf["exp_shops_parsed"], 0)
        self.assertEqual(audit_nf["ignored_shops"], 1)


class AuditH4Rmxp7630Tests(unittest.TestCase):
    """Formal regression tests converted from H4 audit findings on mota.adapters.rmxp_7630."""

    @staticmethod
    def _cond(**overrides):
        base = dict(
            switch1_valid=False,
            switch1_id=1,
            switch2_valid=False,
            switch2_id=1,
            variable_valid=False,
            variable_id=1,
            variable_value=0,
            self_switch_valid=False,
            self_switch_ch="A",
        )
        base.update(overrides)
        return SimpleNamespace(**base)

    @classmethod
    def _page(cls, cmds, cond=None, graphic_name="npc", tile_id=0, through=False, trigger=0):
        return SimpleNamespace(
            list=list(cmds),
            condition=cond or cls._cond(),
            graphic=SimpleNamespace(character_name=graphic_name, tile_id=tile_id),
            through=through,
            trigger=trigger,
        )

    @staticmethod
    def _counter():
        seen = {}

        def _get(key, init_val=0):
            if key not in seen:
                seen[key] = len(seen)
            return seen[key]

        return _get

    def test_h4_1_hand_gold_shop_rejects_trap_side_effects(self):
        from mota.adapters import rmxp_7630 as rx

        init_info = {"item_names": {}, "ce11_mode": None}
        for trap_cmd in (
            _cmd(311, 0, 1, 0, 99999, indent=1),               # HP decrease
            _cmd(317, 1, 2, 1, 0, 5, indent=1),                # ATK decrease
            _cmd(353, indent=1),                               # Game Over
            _cmd(354, indent=1),                               # Return to Title
            _cmd(123, "A", 0, indent=1),                       # Self-switch erase
            _cmd(355, "$game_actors[1].hp = 1", indent=1),     # Dangerous script
        ):
            cmds = [
                _cmd(102, ["Trap"], 2),
                _cmd(402, 0, "Trap"),
                _cmd(125, 1, 0, 10, indent=1),
                _cmd(317, 1, 2, 0, 0, 1, indent=1),
                trap_cmd,
                _cmd(404),
            ]
            res = rx._parse_hand_gold_shop(
                [self._page(cmds)], {}, init_info, self._counter(), 1, (1, 1, 1), "TrapShop"
            )
            self.assertIsNone(res, f"Trap command {trap_cmd} must be rejected")

    def test_h4_2_hand_gold_shop_rejects_gated_page_and_non_gold_guard(self):
        from mota.adapters import rmxp_7630 as rx

        init_info = {"item_names": {}, "ce11_mode": None}
        shop_cmds = [
            _cmd(102, ["Buy ATK"], 2),
            _cmd(402, 0, "Buy ATK"),
            _cmd(111, 7, 20, 0, indent=1),
            _cmd(125, 1, 0, 20, indent=2),
            _cmd(317, 1, 2, 0, 0, 5, indent=2),
            _cmd(412, indent=1),
            _cmd(404),
        ]
        pg1 = self._page([_cmd(101, "Locked!")])
        pg2 = self._page(shop_cmds, cond=self._cond(switch1_valid=True, switch1_id=99, self_switch_valid=True, self_switch_ch="B"))
        self.assertIsNone(
            rx._parse_hand_gold_shop([pg1, pg2], {}, init_info, self._counter(), 2, (1, 2, 1), "LockedShop")
        )

        sw_guarded = [
            _cmd(102, ["Secret Deal"], 2),
            _cmd(402, 0, "Secret Deal"),
            _cmd(111, 0, 88, 0, indent=1),
            _cmd(125, 1, 0, 10, indent=2),
            _cmd(317, 1, 2, 0, 0, 50, indent=2),
            _cmd(411, indent=1),
            _cmd(101, "Locked!", indent=2),
            _cmd(412, indent=1),
            _cmd(404),
        ]
        self.assertIsNone(
            rx._parse_hand_gold_shop([self._page(sw_guarded)], {}, init_info, self._counter(), 3, (1, 3, 1), "SecretDeal")
        )

    def test_h4_3_hand_gold_shop_rejects_uninitialized_escalating_var(self):
        from mota.adapters import rmxp_7630 as rx

        init_info = {"item_names": {}, "ce11_mode": None}
        cmds = [
            _cmd(102, ["Escalating"], 2),
            _cmd(402, 0, "Escalating"),
            _cmd(125, 1, 1, 50, indent=1),
            _cmd(122, 50, 50, 1, 0, 10, indent=1),
            _cmd(317, 1, 2, 0, 0, 5, indent=1),
            _cmd(404),
        ]
        self.assertIsNone(
            rx._parse_hand_gold_shop([self._page(cmds)], {}, init_info, self._counter(), 4, (1, 4, 1), "UninitVarShop")
        )
        # Positive control: explicit vars_init[50] = 25 parses cleanly as linear(25, 10)
        res_ok = rx._parse_hand_gold_shop([self._page(cmds)], {50: 25}, init_info, self._counter(), 4, (1, 4, 1), "InitVarShop")
        self.assertIsNotNone(res_ok)
        self.assertEqual(res_ok[0].pricing, ("linear", 25, 10))

    def test_h4_4_exp_shop_rejects_wrong_actor_and_post_guard_exp_copy(self):
        from mota.adapters import rmxp_7630 as rx

        cmds_wrong_actor = [
            _cmd(102, ["Boost Ally 2"], 2),
            _cmd(402, 0, "Boost Ally 2"),
            _cmd(111, 12, "$game_actors[1].exp >= 10", indent=1),
            _cmd(355, "$game_actors[1].exp -= 10", indent=2),
            _cmd(355, "$game_actors[2].str += 999", indent=2),
            _cmd(412, indent=1),
            _cmd(404),
        ]
        self.assertIsNone(rx._parse_exp_shop([self._page(cmds_wrong_actor)], True, {0, 1}, 5, (1, 5, 1), "WrongActor"))

        cmds_post_copy = [
            _cmd(102, ["Gate Var Trap"], 2),
            _cmd(402, 0, "Gate Var Trap"),
            _cmd(111, 1, 7, 0, 10, 1, indent=1),
            _cmd(122, 7, 7, 0, 4, 1, 1, indent=2),
            _cmd(315, 1, 1, 0, 10, indent=2),
            _cmd(317, 1, 2, 0, 0, 5, indent=2),
            _cmd(412, indent=1),
            _cmd(404),
        ]
        self.assertIsNone(rx._parse_exp_shop([self._page(cmds_post_copy)], True, {0, 1}, 6, (1, 6, 1), "PostCopy"))

        # Positive control: copy before guard parses cleanly
        cmds_pre_copy = [
            _cmd(102, ["Valid Exp"], 2),
            _cmd(402, 0, "Valid Exp"),
            _cmd(122, 7, 7, 0, 4, 1, 1, indent=1),
            _cmd(111, 1, 7, 0, 10, 1, indent=1),
            _cmd(315, 1, 1, 0, 10, indent=2),
            _cmd(317, 1, 2, 0, 0, 5, indent=2),
            _cmd(412, indent=1),
            _cmd(404),
        ]
        self.assertIsNotNone(rx._parse_exp_shop([self._page(cmds_pre_copy)], True, {0, 1}, 6, (1, 6, 1), "PreCopy"))

    def test_h4_5_ce4_free_dark_wall_rejects_dead_branch_ce4(self):
        from mota.adapters import rmxp_7630 as rx

        pg1 = self._page([
            _cmd(111, 0, 9, 0, indent=0),
            _cmd(117, 4, indent=1),
            _cmd(412, indent=0),
        ])
        pg2 = self._page([], cond=self._cond(self_switch_valid=True, self_switch_ch="A"), graphic_name="", tile_id=0)
        self.assertFalse(rx._is_ce4_free_dark_wall([pg1, pg2], "DarkWall", [], True, True, frozenset(), {5: 0}))

    def test_h4_6_active_initial_page_rejects_unconditional_blank_shadow(self):
        from mota.adapters import rmxp_7630 as rx

        pg1 = self._page([_cmd(123, "A", 0)])
        pg2 = self._page([], cond=self._cond(self_switch_valid=False), graphic_name="", tile_id=0)
        self.assertIsNone(rx._active_initial_page([pg1, pg2]))

    def test_h4_variants_compound_script_post404_traps_and_gated_lazy_init(self):
        from mota.adapters import rmxp_7630 as rx

        init_info = {"item_names": {}, "ce11_mode": None}
        # V1: compound script 111 gate must be rejected
        cmds_v1 = [
            _cmd(102, ["Secret VIP ATK"], 2),
            _cmd(402, 0, "Secret VIP ATK"),
            _cmd(111, 12, "$game_switches[88] && $game_party.gold >= 20", indent=1),
            _cmd(125, 1, 0, 20, indent=2),
            _cmd(317, 1, 2, 0, 0, 50, indent=2),
            _cmd(412, indent=1),
            _cmd(404),
        ]
        self.assertIsNone(
            rx._parse_hand_gold_shop([self._page(cmds_v1)], {}, init_info, self._counter(), 101, (1, 1, 1), "CompoundGate")
        )

        # V2a & V2b: post-404 shared dangerous script and lose-item traps must be rejected
        for post_trap in (
            _cmd(355, "$game_actors[1].hp = 1"),
            _cmd(126, 1, 1, 0, 1),
            _cmd(315, 1, 1, 0, 50),
            _cmd(121, 88, 88, 0),
        ):
            cmds_v2 = [
                _cmd(102, ["Buy ATK (10G)"], 2),
                _cmd(402, 0, "Buy ATK (10G)"),
                _cmd(317, 1, 2, 0, 0, 5, indent=1),
                _cmd(404),
                _cmd(125, 1, 0, 10),
                post_trap,
            ]
            self.assertIsNone(
                rx._parse_hand_gold_shop([self._page(cmds_v2)], {}, init_info, self._counter(), 102, (1, 2, 1), "Post404Trap"),
                f"Post-404 trap {post_trap} must be rejected",
            )

        # V3: lazy init nested inside unrelated Switch[77]==ON dead branch must be rejected
        cmds_v3 = [
            _cmd(111, 0, 77, 0, indent=0),
            _cmd(111, 1, 50, 0, 0, 0, indent=1),
            _cmd(122, 50, 50, 0, 0, 20, indent=2),
            _cmd(412, indent=1),
            _cmd(412, indent=0),
            _cmd(102, ["Buy ATK"], 2),
            _cmd(402, 0, "Buy ATK"),
            _cmd(125, 1, 1, 50, indent=1),
            _cmd(122, 50, 50, 1, 0, 10, indent=1),
            _cmd(317, 1, 2, 0, 0, 5, indent=1),
            _cmd(404),
        ]
        self.assertIsNone(
            rx._parse_hand_gold_shop([self._page(cmds_v3)], {}, init_info, self._counter(), 104, (1, 4, 1), "GatedLazyInit")
        )

        # Positive control: top-level unconditional lazy init still works
        cmds_v3_ok = [
            _cmd(111, 1, 50, 0, 0, 0, indent=0),
            _cmd(122, 50, 50, 0, 0, 20, indent=1),
            _cmd(412, indent=0),
            _cmd(102, ["Buy ATK"], 2),
            _cmd(402, 0, "Buy ATK"),
            _cmd(125, 1, 1, 50, indent=1),
            _cmd(122, 50, 50, 1, 0, 10, indent=1),
            _cmd(317, 1, 2, 0, 0, 5, indent=1),
            _cmd(404),
        ]
        res_ok = rx._parse_hand_gold_shop([self._page(cmds_v3_ok)], {}, init_info, self._counter(), 105, (1, 5, 1), "TopLazyInit")
        self.assertIsNotNone(res_ok)
        self.assertEqual(res_ok[0].pricing, ("linear", 20, 10))

    def test_h4_outer_switch_shop_allowed_only_when_activatable_and_benign_else(self):
        from mota.adapters import rmxp_7630 as rx
        init_info = {"item_names": {}, "gold_var": 0, "ce11_mode": "v1"}
        cmds_sw_ok = [
            _cmd(111, 0, 56, 0, indent=0),
            _cmd(102, ["3攻/30金", "取消"], 2, indent=1),
            _cmd(402, 0, "3攻/30金", indent=1),
            _cmd(111, 7, 30, 0, indent=2),
            _cmd(317, 1, 2, 0, 0, 3, indent=3),
            _cmd(125, 1, 0, 30, indent=3),
            _cmd(412, indent=2),
            _cmd(404, indent=1),
            _cmd(411, indent=0),
            _cmd(101, "本商店已打烊", indent=1),
            _cmd(412, indent=0),
        ]
        # Without allowed_on_switches (unset/dead switch), must still be rejected
        self.assertIsNone(
            rx._parse_hand_gold_shop([self._page(cmds_sw_ok)], {}, init_info, self._counter(), 201, (1, 1, 1), "SwShop")
        )
        # With Switch 56 provably activatable and presentation-only else branch, must be accepted
        res = rx._parse_hand_gold_shop(
            [self._page(cmds_sw_ok)], {}, init_info, self._counter(), 201, (1, 1, 1), "SwShop",
            allowed_on_switches={56},
        )
        self.assertIsNotNone(res)
        self.assertEqual(len(res[0].options), 1)
        self.assertEqual(res[0].options[0].attack, 3)

        # If the 411 else branch contains a trap (e.g. Game Over 353), must still be rejected
        cmds_sw_trap = list(cmds_sw_ok)
        cmds_sw_trap[9] = _cmd(353, indent=1)
        self.assertIsNone(
            rx._parse_hand_gold_shop(
                [self._page(cmds_sw_trap)], {}, init_info, self._counter(), 202, (1, 2, 1), "SwTrap",
                allowed_on_switches={56},
            )
        )

    def test_h4_rejects_stat_drain_troll_shop_and_autorun_levelup_events(self):
        from mota.adapters import rmxp_7630 as rx
        init_info = {"item_names": {}, "gold_var": 0, "ce11_mode": "v1"}
        # Troll shop that deducts gold and subtracts ATK/DEF (op=1 on 317) or pure gold drain
        troll_cmds = [
            _cmd(102, ["-10的攻", "-10的防", "-100000的钱"], 3),
            _cmd(402, 0, "-10的攻"),
            _cmd(125, 1, 0, 1000, indent=1),
            _cmd(317, 1, 2, 1, 0, 10, indent=1),
            _cmd(402, 1, "-10的防"),
            _cmd(125, 1, 0, 1000, indent=1),
            _cmd(317, 1, 3, 1, 0, 10, indent=1),
            _cmd(402, 2, "-100000的钱"),
            _cmd(125, 1, 0, 1000000, indent=1),
            _cmd(404),
        ]
        self.assertIsNone(
            rx._parse_hand_gold_shop([self._page(troll_cmds)], {}, init_info, self._counter(), 301, (1, 8, 12), "商店")
        )
        # One-shot autorun level-up gated by variable + gold bonus + self-switch A must not become repeatable exp shop
        cond_var = SimpleNamespace(
            switch1_valid=False, switch2_valid=False, variable_valid=True,
            self_switch_valid=False, switch1_id=1, switch2_id=1,
            variable_id=27, variable_value=30, self_switch_ch="A",
        )
        cond_ssw = SimpleNamespace(
            switch1_valid=False, switch2_valid=False, variable_valid=False,
            self_switch_valid=True, switch1_id=1, switch2_id=1,
            variable_id=1, variable_value=0, self_switch_ch="A",
        )
        pg_auto = SimpleNamespace(
            condition=cond_var, graphic=SimpleNamespace(character_name="", tile_id=0),
            trigger=3, through=False,
            list=[
                _cmd(316, 0, 0, 0, 1),
                _cmd(311, 0, 0, 0, 320, False),
                _cmd(317, 1, 2, 0, 0, 2),
                _cmd(315, 0, 1, 0, 30),
                _cmd(125, 0, 0, 30),
                _cmd(123, "A", 0),
                _cmd(0),
            ],
        )
        pg_blank = SimpleNamespace(
            condition=cond_ssw, graphic=SimpleNamespace(character_name="", tile_id=0),
            trigger=0, through=False, list=[_cmd(0)],
        )
        self.assertIsNone(
            rx._parse_exp_shop([pg_auto, pg_blank], True, {0, 1}, 302, (1, 3, 1), "EV079")
        )


if __name__ == "__main__":
    unittest.main()

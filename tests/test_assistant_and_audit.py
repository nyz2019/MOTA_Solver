from dataclasses import replace
import json
from pathlib import Path
import tempfile
from threading import Thread
from types import SimpleNamespace
import unittest
from urllib.request import Request, urlopen

from mota.assistant import (
    _load_tower_from_args,
    advise_live_state,
    compute_breakpoint_radar,
    compute_shop_what_if,
    make_companion_server,
    with_live_state,
)
from mota.audit import audit_tower
from mota.datasets.pcg import generate_tower
from mota.ir import EventIR, IRState, ShopIR, ShopOption, StaticTowerIR


class CompanionAssistantTests(unittest.TestCase):
    def test_advise_live_state_returns_steps_radar_and_shop_advice(self):
        tower = generate_tower(102, floors=2, theme="shop_tactical")
        advice = advise_live_state(tower, seconds=3.0, width=200, lookahead=4)

        self.assertEqual(advice["status"], "solved")
        self.assertGreater(advice["projected_final_hp"], 0)
        self.assertEqual(len(advice["recommended_steps"]), 4)
        self.assertGreater(len(advice["breakpoint_radar"]), 0)
        self.assertGreater(len(advice["shop_advice"]), 0)
        # Floor 1 gatekeeper is initially unbreakable -> should appear in warnings
        codes = {w["code"] for w in advice["warnings"]}
        self.assertIn("unbreakable_blocker", codes)

    def test_advise_live_state_warns_on_deadlocked_midgame_state(self):
        tower = generate_tower(100, floors=2, theme="breakpoint")
        dead_state = replace(tower.initial, hp=1, attack=1, keys=(0, 0, 0))
        advice = advise_live_state(tower, dead_state, seconds=1.0, width=80)

        self.assertEqual(advice["status"], "partial")
        codes = {w["code"] for w in advice["warnings"]}
        self.assertIn("no_safe_action", codes)

    def test_companion_http_server_health_and_advise(self):
        tower = generate_tower(100, floors=2, theme="breakpoint")
        server = make_companion_server(tower, host="127.0.0.1", port=0, seconds=2.0, width=150)
        port = server.server_address[1]
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as resp:
                health = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(health["ok"])

            req = Request(
                f"http://127.0.0.1:{port}/api/advise",
                data=json.dumps({"seconds": 2.0}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(req, timeout=10) as resp:
                advice = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(advice["status"], "solved")
            self.assertGreater(len(advice["recommended_steps"]), 0)
        finally:
            server.shutdown()
            server.server_close()

    def test_load_tower_from_args_h5_returns_ir(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "project"
            (proj / "floors").mkdir(parents=True)
            (proj / "plugins.js").write_text("var plugins_t = {init: null};", encoding="utf-8")
            (proj / "data.js").write_text(
                "var data_t = {main: {floorIds: ['F1']}, firstData: {title: 'T', floorId: 'F1', "
                "hero: {loc: {x: 0, y: 0}, hp: 20, atk: 5, def: 2, money: 0}}, values: {}};",
                encoding="utf-8",
            )
            (proj / "enemys.js").write_text("var enemys_t = {slime: {name: '史莱姆', hp: 5, atk: 3, def: 1}};", encoding="utf-8")
            (proj / "items.js").write_text("var items_t = {};", encoding="utf-8")
            (proj / "maps.js").write_text("var maps_t = {201: {cls: 'enemys', id: 'slime'}};", encoding="utf-8")
            (proj / "events.js").write_text("var events_t = {commonEvent: {}};", encoding="utf-8")
            (proj / "floors" / "F1.js").write_text(
                "main.floors.F1 = {floorId: 'F1', width: 2, height: 1, map: [[0, 201]], "
                "afterBattle: {'1,0': [{type: 'win'}]}}; ",
                encoding="utf-8",
            )
            args = SimpleNamespace(h5=str(tmp), rmxp=None, objective="auto", seed=1, floors=2, theme="shop_tactical")
            tower = _load_tower_from_args(args)
            self.assertEqual(tower.metadata["engine"], "h5mota")
            advice = advise_live_state(tower, seconds=1.0, width=80)
            self.assertEqual(advice["status"], "solved")

    def test_with_live_state_preserves_prereqs_mutations_vampire_and_shop_unlock(self):
        cells = {(1, 0, 0), (1, 1, 0), (1, 2, 0), (1, 0, 1), (1, 1, 1)}
        # Vampire monster: extra tuple index 5 = vampire percent (20% of hero_hp)
        vamp_base = (30, 8, 2, 0, False, False, 1, 0, 5, (0, 0, 0, 0, 0, 20, False, 0))
        vamp_mutated = (60, 12, 6, 0, False, False, 1, 0, 10, (0, 0, 0, 0, 0, 20, False, 0))
        events = [
            EventIR(1, (1, 1, 0), "gold", 20, "解锁石碑"),
            EventIR(2, (1, 0, 1), "monster", vamp_base, "吸血蝠"),
            EventIR(3, (1, 2, 0), "goal", None, "终点"),
        ]
        remote_shop = ShopIR(
            id=77,
            at=(1, 1, 1),
            name="快捷商店",
            currency="gold",
            pricing=("linear", 10, 0),
            counter_id=0,
            options=(ShopOption(label="攻+4", cost=10, attack=4),),
            remote=True,
            remote_floors=frozenset({1}),
            unlock_at=(1, 1, 0),
        )
        initial = IRState((1, 0, 0), 200, 10, 4, 0, 0, 0, (0, 0, 0, 0), 0, gold=20, shop_counts=(0,))
        tower = StaticTowerIR(
            name="live_sync_case",
            cells=cells,
            portals={},
            events=events,
            initial=initial,
            boss_at=(1, 0, 1),
            exit_at=(1, 2, 0),
            objective="reach_goal",
            use_ward=False,
            shops=(remote_shop,),
            event_prereqs={(1, 2, 0): [(1, 1, 0)]},
            cell_prereqs={(1, 2, 0): [(1, 1, 0)]},
            enemy_mutations={(1, 0, 1): [((1, 1, 0), vamp_mutated)]},
        )
        live = with_live_state(tower, initial)
        self.assertEqual(live.event_prereqs, tower.event_prereqs)
        self.assertEqual(live.cell_prereqs, tower.cell_prereqs)
        self.assertEqual(live.enemy_mutations, tower.enemy_mutations)
        self.assertEqual(live.shop_unlock_mask, tower.shop_unlock_mask)

        # Before unlock_at (1, 1, 0) is cleared, remote shop must NOT be recommended
        self.assertEqual(compute_shop_what_if(live, initial), [])

        # Vampire base loss must reflect hero_hp=200 (20% = 40 extra vampire damage)
        radar_before = compute_breakpoint_radar(live, initial)
        self.assertEqual(len(radar_before), 1)
        expected_vamp_loss = live.battle_loss(vamp_base, initial.attack, initial.defense, 0, hero_hp=200)
        no_hp_loss = live.battle_loss(vamp_base, initial.attack, initial.defense, 0, hero_hp=0)
        self.assertGreater(expected_vamp_loss, no_hp_loss)
        self.assertEqual(radar_before[0]["current_loss"], expected_vamp_loss)

        # After clearing (1, 1, 0), remote shop unlocks and monster mutates to vamp_mutated
        unlocked_state = replace(initial, done=1 << 0)
        shop_adv = compute_shop_what_if(live, unlocked_state)
        self.assertEqual(len(shop_adv), 1)
        self.assertTrue(shop_adv[0]["affordable"])

        radar_after = compute_breakpoint_radar(live, unlocked_state)
        expected_mut_loss = live.battle_loss(vamp_mutated, unlocked_state.attack, unlocked_state.defense, 0, hero_hp=200)
        self.assertEqual(radar_after[0]["current_loss"], expected_mut_loss)
        self.assertNotEqual(expected_mut_loss, expected_vamp_loss)


class DesignerAuditTests(unittest.TestCase):
    def test_audit_healthy_pcg_tower_passes_without_errors(self):
        tower = generate_tower(100, floors=2, theme="breakpoint")
        report = audit_tower(tower, seconds=4.0, width=200)
        self.assertTrue(report["summary"]["healthy"])
        self.assertTrue(report["summary"]["solved"])
        self.assertGreater(report["summary"]["optimal_hp"], 0)
        errors = [f for f in report["findings"] if f["severity"] == "error"]
        self.assertEqual(errors, [])

    def test_audit_detects_skip_route_and_zero_key_supply(self):
        # 5 optional monsters on side corridor, goal directly reachable next to start
        cells = {(1, 0, 0), (1, 1, 0), (1, 0, 1), (1, 0, 2), (1, 0, 3), (1, 0, 4), (1, 0, 5)}
        events = [
            EventIR(1, (1, 1, 0), "goal", False, "通关口"),
            EventIR(2, (1, 0, 1), "monster", (20, 9, 0, 0, 0, 0, 1, 0), "怪1"),
            EventIR(3, (1, 0, 2), "monster", (20, 9, 0, 0, 0, 0, 1, 0), "怪2"),
            EventIR(4, (1, 0, 3), "monster", (20, 9, 0, 0, 0, 0, 1, 0), "怪3"),
            EventIR(5, (1, 0, 4), "monster", (20, 9, 0, 0, 0, 0, 1, 0), "怪4"),
            EventIR(6, (1, 0, 5), "door", 2, "红门"),
        ]
        tower = StaticTowerIR(
            name="skip_audit_case",
            cells=cells,
            portals={},
            events=events,
            initial=IRState((1, 0, 0), 100, 10, 5, 0, 0, 0, (0, 0, 0), 0),
            boss_at=(1, 1, 0),
            exit_at=(-1, -1, -1),
            objective="reach_goal",
            use_ward=False,
        )
        report = audit_tower(tower, seconds=2.0, width=100)
        codes = {f["code"] for f in report["findings"]}
        self.assertIn("possible_skip_route", codes)
        self.assertIn("zero_key_supply", codes)

    def test_audit_load_tower_from_args_h5_returns_ir(self):
        from mota.audit import _load_tower_from_args as audit_load_tower
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "project"
            (proj / "floors").mkdir(parents=True)
            (proj / "plugins.js").write_text("var plugins_t = {init: null};", encoding="utf-8")
            (proj / "data.js").write_text(
                "var data_t = {main: {floorIds: ['F1']}, firstData: {title: 'T', floorId: 'F1', "
                "hero: {loc: {x: 0, y: 0}, hp: 20, atk: 5, def: 2, money: 0}}, values: {}};",
                encoding="utf-8",
            )
            (proj / "enemys.js").write_text("var enemys_t = {slime: {name: '史莱姆', hp: 5, atk: 3, def: 1}};", encoding="utf-8")
            (proj / "items.js").write_text("var items_t = {};", encoding="utf-8")
            (proj / "maps.js").write_text("var maps_t = {201: {cls: 'enemys', id: 'slime'}};", encoding="utf-8")
            (proj / "events.js").write_text("var events_t = {commonEvent: {}};", encoding="utf-8")
            (proj / "floors" / "F1.js").write_text(
                "main.floors.F1 = {floorId: 'F1', width: 2, height: 1, map: [[0, 201]], "
                "afterBattle: {'1,0': [{type: 'win'}]}}; ",
                encoding="utf-8",
            )
            args = SimpleNamespace(h5=str(tmp), rmxp=None, objective="auto", difficulty=None, seed=1, floors=2, theme="breakpoint")
            tower = audit_load_tower(args)
            self.assertEqual(tower.metadata["engine"], "h5mota")
            report = audit_tower(tower, seconds=1.0, width=80)
            self.assertTrue(report["summary"]["solved"])

    def test_audit_multi_key_tuple_shop_key_supply_unused_shop_and_bottleneck(self):
        cells = {(1, x, 0) for x in range(7)} | {(1, 0, 1), (1, 1, 1)}
        key_shop = ShopIR(
            id=80,
            at=(1, 0, 1),
            name="钥匙商店",
            currency="gold",
            pricing=("linear", 5, 0),
            counter_id=0,
            options=(ShopOption(label="买红钥匙", cost=5, keys=((2, 1),)),),
        )
        unused_shop = ShopIR(
            id=81,
            at=(1, 1, 1),
            name="冗余商店",
            currency="gold",
            pricing=("linear", 999, 0),
            counter_id=1,
            options=(ShopOption(label="极贵加攻", cost=999, attack=1),),
        )
        events = [
            EventIR(1, (1, 1, 0), "key", ((0, 1), (1, 1)), "黄蓝钥匙串"),
            EventIR(2, (1, 2, 0), "door", 0, "黄门"),
            EventIR(3, (1, 3, 0), "door", 1, "蓝门"),
            EventIR(4, (1, 4, 0), "door", 2, "红门"),
            # Tight battle: hero hp=20, atk=10, def=2 vs monster hp=30, atk=11, def=0 -> 3 hits, 2 counterattacks -> 18 dmg -> hp=2
            EventIR(5, (1, 5, 0), "monster", (30, 11, 0, 0, False, False, 1, 0, 0), "高压守卫"),
            EventIR(6, (1, 6, 0), "goal", None, "通关口"),
        ]
        initial = IRState((1, 0, 0), 20, 10, 2, 0, 0, 0, (0, 0, 0, 0), 0, gold=5, shop_counts=(0, 0))
        tower = StaticTowerIR(
            name="audit_key_shop_case",
            cells=cells,
            portals={},
            events=events,
            initial=initial,
            boss_at=(1, 5, 0),
            exit_at=(1, 6, 0),
            objective="reach_goal",
            use_ward=False,
            shops=(key_shop, unused_shop),
        )
        report = audit_tower(tower, seconds=3.0, width=120)
        self.assertTrue(report["summary"]["solved"])
        codes = {f["code"] for f in report["findings"]}
        # Multi-key tuple + shop red key supply must NOT trigger false zero_key_supply
        self.assertNotIn("zero_key_supply", codes)
        # Unused shop + tight HP bottleneck must be reported
        self.assertIn("unused_shop", codes)
        self.assertIn("tight_hp_bottleneck", codes)
        self.assertEqual(len(report["summary"]["unused_shops"]), 1)
        self.assertEqual(report["summary"]["unused_shops"][0]["shop_name"], "冗余商店")
        self.assertIsNotNone(report["summary"]["bottleneck_step"])
        self.assertEqual(report["summary"]["bottleneck_step"]["hp_after"], 2)

    def test_h1_replay_oracle_security_and_with_live_state_s2(self):
        from dataclasses import replace

        # 1) use_bomb must respect event_prereqs in both resolve_bomb and verify_records
        cells1 = {(0, 0, 0), (0, 1, 0), (0, 2, 0), (0, 0, 1)}
        events1 = [
            EventIR(1, (0, 0, 1), "item", 0, "prereq_switch"),
            EventIR(2, (0, 1, 0), "monster", (1000, 100, 100, 0, 0, 0, 0, 0, 0), "locked_guard"),
            EventIR(3, (0, 2, 0), "goal", 0, "exit"),
        ]
        t1 = StaticTowerIR(
            name="h1_bomb_prereq",
            cells=cells1,
            portals={},
            events=events1,
            initial=IRState((0, 0, 0), 100, 10, 10, 0, 0, 0, (0, 0, 0), 0, bombs=1),
            boss_at=(0, 2, 0),
            exit_at=(0, 2, 0),
            event_prereqs={(0, 1, 0): [(0, 0, 1)]},
            bombable_events=[(0, 1, 0)],
        )
        self.assertIsNone(t1.resolve_bomb(t1.initial, 1, (0, 0, 0)))
        forged_bomb = [
            {
                "步行": [], "起格": (0, 0, 0), "接触方向": "右", "事件位置": (0, 1, 0),
                "事件ID": 2, "事件": "炸弹:locked_guard", "类别": "use_bomb",
                "花费": 1, "货币": "bomb", "HP变化": 0, "HP": 100, "攻": 10, "防": 10,
                "魔防": 0, "EXP": 0, "境界": 0, "钥匙": (0, 0, 0), "金币": 0, "炸弹": 0,
                "结算落点": (0, 0, 0),
            },
        ]
        with self.assertRaises(ValueError):
            t1.verify_records(forged_bomb, require_economy=True)

        # 2) use_wand must keep walked position and updated snipe_pos (no teleport back across one-way)
        cells2 = {(0, 0, 0), (0, 1, 0), (0, 2, 0), (0, 3, 0), (0, 0, 1)}
        events2 = [
            EventIR(1, (0, 2, 0), "monster", (10, 10, 0, 0, 0, 0, 0, 0, 0), "sniper"),
            EventIR(2, (0, 0, 1), "goal", 0, "exit"),
        ]
        t2 = StaticTowerIR(
            name="h1_wand_teleport",
            cells=cells2,
            portals={},
            events=events2,
            initial=IRState((0, 0, 0), 100, 10, 10, 0, 0, 0, (0, 0, 0), 0, wands=1),
            boss_at=(0, 0, 1),
            exit_at=(0, 0, 1),
            blocked_moves=[((0, 1, 0), (0, 0, 0))],
            wand_heal=50,
            snipe_enemies=[((0, 2, 0), 10, False)],
        )
        forged_wand = [
            {
                "步行": [{"方向": "右", "踏入": (0, 1, 0), "抵达": (0, 1, 0)}],
                "步行伤害": 10, "起格": (0, 1, 0), "接触方向": "self", "事件位置": (0, 1, 0),
                "事件ID": -1, "事件": "生命魔杖x1", "类别": "use_wand", "花费": 1, "货币": "lifeWand",
                "HP变化": 40, "HP": 140, "攻": 10, "防": 10, "魔防": 0, "EXP": 0, "境界": 0,
                "钥匙": (0, 0, 0), "金币": 0, "生命魔杖": 0, "结算落点": (0, 0, 0),
            },
        ]
        with self.assertRaises(ValueError):
            t2.verify_records(forged_wand, require_economy=True)

        # 3) resolve_shop must preserve cur_snipe after walking past a snipe enemy
        cells3 = {(0, 0, 0), (0, 1, 0), (0, 2, 0), (0, 3, 0), (0, 1, 1), (0, 0, 1)}
        events3 = [
            EventIR(1, (0, 2, 0), "monster", (10, 10, 0, 0, 0, 0, 0, 0, 0), "sniper"),
            EventIR(2, (0, 0, 1), "goal", 0, "exit"),
        ]
        shop3 = ShopIR(
            id=99, at=(0, 1, 1), name="shop", currency="gold", pricing=("fixed",),
            counter_id=-1, options=(ShopOption(label="+1atk", cost=10, attack=1),),
        )
        t3 = StaticTowerIR(
            name="h1_shop_snipe",
            cells=cells3,
            portals={},
            events=events3,
            initial=IRState((0, 0, 0), 100, 10, 10, 0, 0, 0, (0, 0, 0), 0, gold=10, shop_counts=()),
            boss_at=(0, 0, 1),
            exit_at=(0, 0, 1),
            shops=[shop3],
            snipe_enemies=[((0, 2, 0), 10, False)],
        )
        forged_shop_snipe = [
            {
                "步行": [{"方向": "右", "踏入": (0, 1, 0), "抵达": (0, 1, 0)}],
                "步行伤害": 10, "起格": (0, 1, 0), "接触方向": "下", "事件位置": (0, 1, 1),
                "事件ID": 99, "事件": "shop", "类别": "shop", "选项": "+1atk", "选项索引": 0,
                "花费": 10, "货币": "gold", "HP变化": -10, "HP": 90, "攻": 11, "防": 10,
                "魔防": 0, "EXP": 0, "境界": 0, "钥匙": (0, 0, 0), "金币": 0, "商店计数": (),
                "结算落点": (0, 1, 0),
            },
            {
                "步行": [], "步行伤害": 0, "起格": (0, 1, 0), "接触方向": "右",
                "事件位置": (0, 2, 0), "事件ID": 1, "事件": "sniper", "类别": "monster",
                "HP变化": 0, "HP": 90, "攻": 11, "防": 10, "魔防": 0, "EXP": 0, "境界": 0,
                "钥匙": (0, 0, 0), "金币": 0, "商店计数": (), "结算落点": (0, 1, 0),
            },
        ]
        with self.assertRaises(ValueError):
            t3.verify_records(forged_shop_snipe, require_economy=True)

        # 4) with_live_state must NOT overwrite live_state wands/bombs/hatred from metadata & must preserve S2 Phase 3 fields
        cells4 = {(0, 0, 0), (0, 1, 0), (0, 2, 0), (0, 1, 1), (0, 1, -1)}
        events4 = [
            EventIR(1, (0, 1, 1), "monster", (50, 10, 0, 0, 0, 0, 0, 0, 0), "pincer_a"),
            EventIR(2, (0, 1, -1), "monster", (50, 10, 0, 0, 0, 0, 0, 0, 0), "pincer_b"),
            EventIR(3, (0, 2, 0), "goal", 0, "exit"),
        ]
        t4 = StaticTowerIR(
            name="h1_live_state",
            cells=cells4,
            portals={},
            events=events4,
            initial=IRState((0, 0, 0), 100, 10, 10, 0, 0, 0, (0, 0, 0), 0, wands=5, bombs=2, hatred=0),
            boss_at=(0, 2, 0),
            exit_at=(0, 2, 0),
            wand_heal=100,
            metadata={"init_wands": 5, "init_bombs": 2, "init_hatred": 0},
            pincer_cells={(0, 1, 0): [((0, 1, 1), (0, 1, -1))]},
            hatred_step=5,
        )
        live_state = replace(t4.initial, wands=0, bombs=0, hatred=15)
        live_tower = with_live_state(t4, live_state)
        self.assertEqual(live_tower.initial.wands, 0)
        self.assertEqual(live_tower.initial.bombs, 0)
        self.assertEqual(live_tower.initial.hatred, 15)
        self.assertTrue(live_tower.uses_pincer_state)
        self.assertEqual(live_tower.hatred_step, 5)
        forged_live = [
            {
                "步行": [{"方向": "右", "踏入": (0, 1, 0), "抵达": (0, 1, 0)}],
                "起格": (0, 1, 0), "接触方向": "右", "事件位置": (0, 2, 0), "事件ID": 3,
                "事件": "exit", "类别": "goal", "HP变化": 0, "HP": 100, "攻": 10, "防": 10,
                "魔防": 0, "EXP": 0, "境界": 0, "钥匙": (0, 0, 0), "金币": 0, "炸弹": 0,
                "生命魔杖": 0, "结算落点": (0, 2, 0),
            },
        ]
        with self.assertRaises(ValueError):
            live_tower.verify_records(forged_live, require_economy=True)


class AuditH7ToolchainSyncTests(unittest.TestCase):
    """Formal regression tests for H7 toolchain sync bugs (audit / assistant / visualizer)."""

    def test_h7_1_audit_trade_key_supply(self):
        cells = {(1, 0, 0), (1, 1, 0), (1, 2, 0), (1, 3, 0)}
        events = [
            EventIR(1, (1, 1, 0), "trade", ("gold", 10, 0, 0, 0, 0, ((0, 1),)), "KeyMerchant", "KeyMerchant"),
            EventIR(2, (1, 2, 0), "door", 0, "黄门", "黄门"),
            EventIR(3, (1, 3, 0), "goal", None, "Exit", "Exit"),
        ]
        init = IRState((1, 0, 0), 100, 10, 10, 0, 0, 0, (0, 0, 0, 0), 0, gold=20)
        tower = StaticTowerIR("H7_TradeKey", cells, {}, events, init, (1, 3, 0), (1, 3, 0), metadata={"init_gold": 20})
        rep = audit_tower(tower, seconds=2.0, width=64)
        codes = [f["code"] for f in rep["findings"]]
        self.assertNotIn("zero_key_supply", codes)

    def test_h7_2_assistant_hatred_propagated(self):
        cells = {(1, 0, 0), (1, 1, 0)}
        hat_enemy = (100, 20, 0, 0, 0, False, 1, 0, 0, (0.0, 0.0, 0, 0.0, 0, 0.0, 0, 1))
        events = [EventIR(1, (1, 1, 0), "monster", hat_enemy, "HatredMob", "HatredMob")]
        init = IRState((1, 0, 0), 1000, 50, 10, 0, 0, 0, (0, 0, 0, 0), 0, hatred=500)
        tower = StaticTowerIR(
            "H7_Hatred", cells, {}, events, init, (1, 1, 0), (1, 1, 0),
            hatred_step=10, hatred_halve=True, init_hatred=500,
        )
        expected = tower.battle_loss(hat_enemy, init.attack, init.defense, init.ward, hero_hp=init.hp, hatred=init.hatred)
        radar = compute_breakpoint_radar(tower, init)
        self.assertEqual(len(radar), 1)
        self.assertEqual(radar[0]["current_loss"], expected)

    def test_h7_3_assistant_warnings_count_bomb_and_wand(self):
        cells = {(1, 0, 0), (1, 1, 0), (1, 2, 0)}
        unbreakable = (500, 500, 999, 0, 0, False, 1, 0, 0)
        events = [
            EventIR(1, (1, 1, 0), "monster", unbreakable, "IronBoss", "IronBoss"),
            EventIR(2, (1, 2, 0), "goal", None, "Exit", "Exit"),
        ]
        init = IRState((1, 0, 0), 100, 10, 10, 0, 0, 0, (0, 0, 0, 0), 0, bombs=1)
        tower = StaticTowerIR("H7_BombLive", cells, {}, events, init, (1, 2, 0), (1, 2, 0), bombable_events=[0])
        adv = advise_live_state(tower, init, seconds=2.0, width=64)
        self.assertEqual(adv["status"], "solved")
        self.assertNotIn("no_safe_action", [w["code"] for w in adv["warnings"]])

    def test_h7_4_assistant_respects_moved_snipe_pos(self):
        cells = {(1, 0, 0), (1, 1, 0), (1, 2, 0), (1, 1, 1)}
        snipe_mob = (100, 20, 0, 0, 0, False, 1, 0, 0)
        side_mob = (100, 20, 0, 0, 0, False, 1, 0, 0)
        events = [
            EventIR(1, (1, 1, 0), "monster", snipe_mob, "SnipeMob", "SnipeMob"),
            EventIR(2, (1, 1, 1), "monster", side_mob, "SideMob", "SideMob"),
        ]
        init = IRState((1, 0, 0), 500, 50, 10, 0, 0, 0, (0, 0, 0, 0), 0)
        tower = StaticTowerIR("H7_SnipeRadar", cells, {}, events, init, (1, 1, 1), (1, 1, 1), snipe_enemies=[(0, 10, False)])
        pushed_state = IRState((1, 0, 0), 500, 50, 10, 0, 0, 0, (0, 0, 0, 0), 0, snipe_pos=((1, 2, 0),))
        radar_ids = {r["event_index"] for r in compute_breakpoint_radar(tower, pushed_state)}
        self.assertIn(1, radar_ids)

    def test_h7_5_companion_http_preserves_s2_fields(self):
        cells = {(1, 0, 0), (1, 1, 0), (1, 2, 0)}
        unbreakable = (500, 500, 999, 0, 0, False, 1, 0, 0)
        events = [
            EventIR(1, (1, 1, 0), "monster", unbreakable, "IronBoss", "IronBoss"),
            EventIR(2, (1, 2, 0), "goal", None, "Exit", "Exit"),
        ]
        init = IRState((1, 0, 0), 100, 10, 10, 0, 0, 0, (0, 0, 0, 0), 0, bombs=0)
        tower = StaticTowerIR("H7_HttpBombs", cells, {}, events, init, (1, 2, 0), (1, 2, 0), bombable_events=[0])
        server = make_companion_server(tower, host="127.0.0.1", port=0, seconds=1.5, width=64)
        port = server.server_address[1]
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            req = Request(
                f"http://127.0.0.1:{port}/api/advise",
                data=json.dumps({"bombs": 1}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(data.get("status"), "solved")
        finally:
            server.shutdown()
            server.server_close()

    def test_h7_6_visualizer_stat_and_js_combat_formula(self):
        from mota.visualizer import _describe_event_value, _infer_icon_hint, render_route_html

        blue_gem = EventIR(1, (1, 1, 0), "stat", (3, 5), "BlueOrb", "BlueOrb")
        multi_stat = EventIR(2, (1, 2, 0), "stat", ((2, 3), (3, 4), (5, 5)), "TriOrb", "TriOrb")
        self.assertEqual(_describe_event_value(blue_gem, ("黄", "蓝", "红", "绿")), "防+5")
        self.assertEqual(_infer_icon_hint("stat", "BlueOrb", (3, 5)), "gem-blue")
        self.assertEqual(_describe_event_value(multi_stat, ("黄", "蓝", "红", "绿")), "攻+3 / 防+4 / 魔防+5")
        self.assertEqual(_infer_icon_hint("stat", "TriOrb", ((2, 3), (3, 4), (5, 5))), "gem-all")

        cells = {(1, 0, 0), (1, 1, 0)}
        mob = (100, 10, 0, 0, 0, False, 1, 0, 0, (0.0, 0.0, 0, 0.0, 100, 0.2, 0))
        events = [EventIR(1, (1, 1, 0), "monster", mob, "VampFixed", "VampFixed")]
        init = IRState((1, 0, 0), 500, 100, 10, 100, 0, 0, (0, 0, 0, 0), 0)
        tower = StaticTowerIR("H7_Vis", cells, {}, events, init, (1, 1, 0), (1, 1, 0))
        html_out = render_route_html(tower, [])
        self.assertIn("const counterTurns = (counterMode === 3) ? heroTurns : (enemyTurns + 1);", html_out)
        self.assertIn("const extraDmg = breakDmg + purgeDmg + vampDmg + (counterFlat ? counterTurns * counterFlat : 0);", html_out)
        self.assertIn("let loss = Math.max(0, enemyTurns * perHit * hits + extraDmg - effWard) + fixedDmg + (hasHatred ? (hatred || 0) : 0);", html_out)
        self.assertIn('if (difficulty === "normal")', html_out)
        self.assertIn("if (selfDestruct && heroHp > 0 && loss < heroHp)", html_out)


if __name__ == "__main__":
    unittest.main()

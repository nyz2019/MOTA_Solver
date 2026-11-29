from dataclasses import replace
import json
from pathlib import Path
import tempfile
from threading import Thread
from types import SimpleNamespace
import unittest
from urllib.request import Request, urlopen

from mota.assistant import _load_tower_from_args, advise_live_state, make_companion_server
from mota.audit import audit_tower
from mota.datasets.pcg import generate_tower
from mota.ir import EventIR, IRState, StaticTowerIR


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


if __name__ == "__main__":
    unittest.main()

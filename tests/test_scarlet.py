import json
from threading import Thread
import unittest
from urllib.request import Request, urlopen

from scarlet.companion import build_demo_scarlet_region, make_scarlet_server
from scarlet.mechanics import UndoStack
from scarlet.planner import advise_scarlet_live, best_skill_plan_for_enemy, solve_scarlet_region


class ScarletMechanicsAndPlannerTests(unittest.TestCase):
    def test_demo_campaign_solves_using_skills_and_blood_pool(self):
        region = build_demo_scarlet_region()
        sol, trace = solve_scarlet_region(region, seconds=3.0, width=160)
        self.assertIsNotNone(sol)
        self.assertGreater(sol.state.hp, 0)
        self.assertTrue(region.is_goal(sol.state))
        self.assertGreater(len(trace), 0)

    def test_best_skill_plan_for_boss_beats_no_skill(self):
        region = build_demo_scarlet_region()
        boss = region.events[4].value
        plans = best_skill_plan_for_enemy(region, region.initial, boss)
        no_skill = next(p for p in plans if p["combo"] == "无技能")
        best = plans[0]
        self.assertIsNotNone(best["loss"])
        if no_skill["loss"] is not None:
            self.assertLess(best["loss"], no_skill["loss"])

    def test_undo_stack_caps_at_50_steps_and_restores_state(self):
        region = build_demo_scarlet_region()
        stack = UndoStack(region.initial, max_depth=50)
        for i in range(60):
            s = region.resolve_blood_point_boost(stack.current) or stack.current
            stack.push(s, f"step_{i}")
        self.assertEqual(stack.depth, 50)
        prev = stack.undo()
        self.assertIsNotNone(prev)
        self.assertEqual(stack.depth, 49)

    def test_scarlet_companion_http_server_advise_and_undo(self):
        region = build_demo_scarlet_region()
        server = make_scarlet_server(region, host="127.0.0.1", port=0, seconds=2.0, width=120)
        port = server.server_address[1]
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as resp:
                health = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(health["ok"])

            req = Request(
                f"http://127.0.0.1:{port}/api/scarlet/advise",
                data=json.dumps({"hp": 120, "blood_pool": 200, "seconds": 1.5}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(req, timeout=10) as resp:
                advice = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(advice["hero"]["hp"], 120)
            self.assertEqual(advice["undo_depth"], 1)
            self.assertGreater(len(advice["radar"]), 0)

            undo_req = Request(
                f"http://127.0.0.1:{port}/api/scarlet/undo",
                data=b"{}",
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(undo_req, timeout=10) as resp:
                undone = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(undone["undone"])
            self.assertEqual(undone["undo_depth"], 0)
            self.assertEqual(undone["hero"]["hp"], region.initial.hp)
        finally:
            server.shutdown()
            server.server_close()

    def test_parse_godot_cfg_and_userdata_summary(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from scarlet.userdata import load_scarlet_userdata_summary

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Config.cfg").write_text(
                '[MapValueDisplay]\nmapvaluedisplay=true\n[Chapter]\nC1=true\nC2=false\n',
                encoding="utf-8",
            )
            (root / "PlayerHandBook.cfg").write_text(
                '[Equip]\nEquipHandBook={\n"10": true,\n"11": false\n}\n',
                encoding="utf-8",
            )
            (root / "PlayerMerit.cfg").write_text(
                '[Merit]\nMerits={\n"1": true,\n"2": false\n}\n',
                encoding="utf-8",
            )
            (root / "motaSave1.save").write_bytes(b"GDEC\x00\x00")
            (root / "motaSave1.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            summary = load_scarlet_userdata_summary(root)
            self.assertEqual(summary["chapters_unlocked"], ["C1"])
            self.assertEqual(summary["handbook_counts"]["Equip.EquipHandBook"], {"unlocked": 1, "total": 2})
            self.assertEqual(summary["merits_unlocked"], 1)
            self.assertEqual(summary["encrypted_saves"], 1)
            self.assertEqual(summary["save_pngs"], ["motaSave1.png"])


if __name__ == "__main__":
    unittest.main()

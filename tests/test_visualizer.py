import json
import re
import tempfile
import unittest
from pathlib import Path

from mota.ir import EventIR, IRState, ShopIR, ShopOption, StaticTowerIR
from mota.static_solver import solve_tower
from mota.visualizer import build_route_payload, main, render_route_html


def _build_synthetic_tower(name="合成测试塔"):
    cells = {(1, x, 0) for x in range(6)}
    shop = ShopIR(
        id=90,
        at=(1, 1, 1),
        name="金币商店",
        currency="gold",
        pricing=("linear", 10, 0),
        counter_id=0,
        options=(ShopOption(label="攻击+5", cost=10, attack=5),),
    )
    events = [
        EventIR(id=1, at=(1, 1, 0), kind="gold", value=10, name="金币袋"),
        EventIR(id=2, at=(1, 2, 0), kind="key", value=0, name="黄钥匙"),
        EventIR(id=3, at=(1, 3, 0), kind="door", value=0, name="黄门"),
        EventIR(
            id=4,
            at=(1, 4, 0),
            kind="monster",
            value=(30, 8, 2, 0, False, False, 1, 0, 5),
            name="M1",
            display_name="史莱姆<script>alert(1)</script>",
        ),
        EventIR(id=5, at=(1, 5, 0), kind="goal", value=None, name="通关点"),
    ]
    initial = IRState(
        at=(1, 0, 0),
        hp=100,
        attack=10,
        defense=3,
        ward=0,
        xp=0,
        rank=0,
        keys=(0, 0, 0, 0),
        done=0,
        gold=0,
        shop_counts=(0,),
    )
    return StaticTowerIR(
        name=name,
        cells=cells,
        portals={},
        events=events,
        initial=initial,
        boss_at=(1, 4, 0),
        exit_at=(1, 5, 0),
        objective="reach_goal",
        shops=(shop,),
    )


class VisualizerTests(unittest.TestCase):
    def test_render_route_html_synthetic_tower_lossless_xss_safe_and_offline(self):
        tower = _build_synthetic_tower(name="合成塔<b>&测试</b>")
        sol, _ = solve_tower(tower, seconds=5)
        self.assertIsNotNone(sol)
        records = list(tower.replay(sol))
        final_state, _, lowest_hp = tower.verify_records(records, require_economy=True)

        payload = build_route_payload(tower, records)
        self.assertEqual(payload["summary"]["total_steps"], len(records))
        self.assertEqual(payload["summary"]["final_hp"], final_state.hp)
        self.assertEqual(payload["summary"]["lowest_hp"], lowest_hp)
        self.assertEqual(payload["summary"]["monster_kills"], 1)
        self.assertEqual(payload["summary"]["door_opens"], 1)
        self.assertIn("1", payload["floors"])
        self.assertEqual(len(payload["steps"]), len(records) + 1)

        html_out = render_route_html(tower, records)
        # Structure checks
        self.assertIn("<!DOCTYPE html>", html_out)
        self.assertIn('<svg viewBox="0 0 640 210"', html_out)
        self.assertIn('id="step-slider"', html_out)
        self.assertIn('id="floor-grid"', html_out)
        self.assertIn('id="route-data"', html_out)

        # XSS escaping checks: raw <script> or <b> must never appear unescaped in HTML or JSON block
        self.assertNotIn("<script>alert(1)</script>", html_out)
        self.assertNotIn("合成塔<b>&测试</b>", html_out)
        self.assertIn("合成塔&lt;b&gt;&amp;测试&lt;/b&gt;", html_out)

        # Embedded JSON payload roundtrips cleanly and preserves all steps
        match = re.search(
            r'<script id="route-data" type="application/json">(.*?)</script>',
            html_out,
            re.DOTALL,
        )
        self.assertIsNotNone(match)
        parsed = json.loads(match.group(1))
        self.assertEqual(len(parsed["steps"]), len(records) + 1)
        self.assertEqual(parsed["summary"]["final_hp"], final_state.hp)

        # Zero external links (offline single-file guarantee)
        for forbidden in ("http" + "://", "https" + "://", "src=", "href="):
            self.assertNotIn(forbidden, html_out)

    def test_cli_generates_html_from_standalone_replay_json(self):
        tower = _build_synthetic_tower()
        sol, _ = solve_tower(tower, seconds=5)
        self.assertIsNotNone(sol)
        records = list(tower.replay(sol))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            replay_path = root / "route.json"
            out_path = root / "route.html"
            replay_path.write_text(
                json.dumps({"title": "CLI复盘样例", "records": records}, ensure_ascii=False),
                encoding="utf-8",
            )
            main(["--replay", str(replay_path), "--out", str(out_path)])
            self.assertTrue(out_path.is_file())
            text = out_path.read_text(encoding="utf-8")
            self.assertIn("CLI复盘样例", text)
            self.assertIn('id="floor-grid"', text)
            for forbidden in ("http" + "://", "https" + "://"):
                self.assertNotIn(forbidden, text)


if __name__ == "__main__":
    unittest.main()

import json
import re
import tempfile
import unittest
from pathlib import Path

from mota.ir import EventIR, IRState, ShopIR, ShopOption, StaticTowerIR
from mota.static_solver import solve_tower
from mota.visualizer import Image, _apply_rmxp_hue, build_route_payload, main, render_route_html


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
        self.assertFalse(payload["summary"]["has_native_sprites"])
        self.assertEqual(payload["summary"]["total_steps"], len(records))
        self.assertEqual(payload["summary"]["final_hp"], final_state.hp)
        self.assertEqual(payload["summary"]["lowest_hp"], lowest_hp)
        self.assertEqual(payload["summary"]["monster_kills"], 1)
        self.assertEqual(payload["summary"]["door_opens"], 1)
        self.assertIn("1", payload["floors"])
        self.assertEqual(len(payload["steps"]), len(records) + 1)

        # Semantic Tier-1 icons and live combat tuple are attached without external files
        f_events = {e["x"]: e for e in payload["floors"]["1"]["events"]}
        self.assertEqual(f_events[2]["icon"], "key-yellow")
        self.assertEqual(f_events[3]["icon"], "door-yellow")
        self.assertEqual(f_events[4]["icon"], "mon-slime")
        self.assertEqual(f_events[4]["enemy"][:3], [30, 8, 2])
        self.assertTrue(any("击败" in s["narration"] for s in payload["steps"]))

        html_out = render_route_html(tower, records)
        self.assertIn("<!DOCTYPE html>", html_out)
        self.assertIn('<svg viewBox="0 0 640 210"', html_out)
        self.assertIn('id="step-slider"', html_out)
        self.assertIn('id="floor-grid"', html_out)
        self.assertIn('id="cell-inspector"', html_out)
        self.assertIn('id="radar-tbody"', html_out)
        self.assertIn("function renderRadar(", html_out)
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

    @unittest.skipIf(Image is None, "Pillow not installed")
    def test_optional_h5_sprite_extraction_embeds_deduplicated_base64_and_graceful_fallback(self):
        tower = StaticTowerIR(
            name="合成贴图塔",
            cells={(1, 0, 0), (1, 1, 0), (1, 2, 0)},
            portals={},
            events=[
                EventIR(id=1, at=(1, 1, 0), kind="monster", value=(10, 4, 1, 1, False, False, 1, 0, 2),
                        name="greenSlime", display_name="绿头怪"),
                EventIR(id=2, at=(1, 2, 0), kind="goal", value=None, name="终点"),
            ],
            initial=IRState(at=(1, 0, 0), hp=50, attack=10, defense=2, ward=0, xp=0, rank=0,
                            keys=(0, 0, 0, 0), done=0, gold=0, shop_counts=()),
            boss_at=(1, 1, 0),
            exit_at=(1, 2, 0),
            objective="reach_goal",
            metadata={"floor_ids": {"MT1": 1}, "engine": "h5mota"},
        )
        sol, _ = solve_tower(tower, seconds=3)
        records = list(tower.replay(sol))

        # Missing asset_dir gracefully falls back to Tier-1 built-in sprites
        fallback = build_route_payload(tower, records, asset_dir="/nonexistent_asset_dir_12345")
        self.assertFalse(fallback["summary"]["has_native_sprites"])
        self.assertEqual(fallback["sprites"], {})

        # Synthetic local H5 asset dir (created entirely in temp dir, zero repo binary assets)
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "project"
            (proj / "materials").mkdir(parents=True)
            (proj / "images").mkdir(parents=True)
            (proj / "floors").mkdir(parents=True)

            Image.new("RGBA", (32, 32), (40, 48, 64, 255)).save(proj / "materials" / "ground.png")
            Image.new("RGBA", (128, 32), (90, 100, 120, 255)).save(proj / "materials" / "animates.png")
            Image.new("RGBA", (64, 32), (40, 200, 90, 255)).save(proj / "materials" / "enemys.png")
            Image.new("RGBA", (32, 32), (240, 200, 40, 255)).save(proj / "materials" / "items.png")
            Image.new("RGBA", (128, 128), (50, 150, 250, 255)).save(proj / "images" / "hero.png")

            (proj / "icons.js").write_text(
                "var icons_t = {hero: {down:{loc:0,stop:0},left:{loc:1,stop:0},right:{loc:2,stop:0},up:{loc:3,stop:0},width:32,height:32},"
                " terrains: {ground: 0}, animates: {yellowWall: 0}, enemys: {greenSlime: 0}, items: {yellowKey: 0}};",
                encoding="utf-8",
            )
            (proj / "maps.js").write_text(
                "var maps_t = {'1': {cls: 'animates', id: 'yellowWall'}, '21': {cls: 'items', id: 'yellowKey'},"
                " '201': {cls: 'enemys', id: 'greenSlime'}};",
                encoding="utf-8",
            )
            (proj / "data.js").write_text(
                "var data_t = {main: {floorIds: ['MT1'], images: ['hero.png']}, firstData: {title: '合成贴图塔'}};",
                encoding="utf-8",
            )
            (proj / "enemys.js").write_text(
                "var enemys_t = {greenSlime: {name: '绿头怪', hp: 10, atk: 4, def: 1}};",
                encoding="utf-8",
            )
            (proj / "floors" / "MT1.js").write_text(
                "main.floors.MT1 = {floorId: 'MT1', title: '第 1 层', width: 3, height: 2,"
                " map: [[0, 201, 21], [1, 1, 1]]};",
                encoding="utf-8",
            )

            payload = build_route_payload(tower, records, asset_dir=tmp)
            self.assertTrue(payload["summary"]["has_native_sprites"])
            self.assertTrue(all(v.startswith("data:image/png;base64,") for v in payload["sprites"].values()))
            self.assertEqual(set(payload["hero_sprites"].keys()), {"down", "left", "right", "up"})
            f1 = payload["floors"]["1"]
            self.assertEqual(f1["title"], "第 1 层 (MT1)")
            self.assertTrue(f1.get("bg_grid"))
            mon_ev = next(e for e in f1["events"] if e["kind"] == "monster")
            self.assertIn(mon_ev["sprite"], payload["sprites"])

            html_out = render_route_html(tower, records, asset_dir=tmp)
            for forbidden in ("http" + "://", "https" + "://", "src=", "href="):
                self.assertNotIn(forbidden, html_out)

    def test_cli_generates_html_from_standalone_replay_json_including_cn_key(self):
        tower = _build_synthetic_tower()
        sol, _ = solve_tower(tower, seconds=5)
        self.assertIsNotNone(sol)
        records = list(tower.replay(sol))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            replay_path = root / "route.json"
            out_path = root / "route.html"
            replay_path.write_text(
                json.dumps({"塔": "CLI中文键名复盘", "回放": records}, ensure_ascii=False),
                encoding="utf-8",
            )
            main(["--replay", str(replay_path), "--out", str(out_path)])
            self.assertTrue(out_path.is_file())
            text = out_path.read_text(encoding="utf-8")
            self.assertIn("CLI中文键名复盘", text)
            self.assertIn('id="floor-grid"', text)
            for forbidden in ("http" + "://", "https" + "://"):
                self.assertNotIn(forbidden, text)

    @unittest.skipIf(Image is None, "Pillow not installed")
    def test_rmxp_character_hue_rotates_rgb_and_preserves_alpha(self):
        base = Image.new("RGBA", (4, 4), (220, 40, 40, 200))
        base.putpixel((0, 0), (0, 0, 0, 0))
        same = _apply_rmxp_hue(base, 0)
        shifted_120 = _apply_rmxp_hue(base, 120)
        shifted_240 = _apply_rmxp_hue(base, 240)

        self.assertEqual(same.getpixel((1, 1)), (220, 40, 40, 200))
        self.assertEqual(shifted_120.getpixel((0, 0))[3], 0)
        self.assertEqual(shifted_120.getpixel((1, 1))[3], 200)
        self.assertEqual(shifted_240.getpixel((1, 1))[3], 200)
        # 120 deg shifts red-dominant into green-dominant; 240 deg into blue-dominant
        r1, g1, b1, _ = shifted_120.getpixel((1, 1))
        r2, g2, b2, _ = shifted_240.getpixel((1, 1))
        self.assertGreater(g1, r1)
        self.assertGreater(g1, b1)
        self.assertGreater(b2, r2)
        self.assertGreater(b2, g2)


if __name__ == "__main__":
    unittest.main()

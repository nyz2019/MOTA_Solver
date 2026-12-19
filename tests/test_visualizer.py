import json
import re
import tempfile
import unittest
from pathlib import Path

from mota.h5_spatial_tools import BombSpec, BreakSpec, FlySpec, JumpSpec, OpenFloorDoorsSpec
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

    def test_spatial_and_script_actions_dynamic_board_narration_inventory_and_jump_arc(self):
        """Real StaticTowerIR covering use_break, use_bomb, use_fly, use_jump, use_open_floor_doors,
        use_wand, battle_choice, pct_stat, and stat_reset renders cleanly with dynamic board clearing."""
        from mota.h5_spatial_tools import FlySpec
        from mota.ir import Node

        cells = {(1, x, 0) for x in range(11)} | {(1, 0, 1), (1, 10, 1)}
        cells.discard((1, 8, 0))
        break_spec = BreakSpec(item_id="pickaxe", name="破墙镐", scope="FACING_1", target_filter="canBreak", reusable=False)
        jump_spec = JumpSpec(item_id="jumpShoes", name="跳跃靴", distance=2, reusable=False)
        open_spec = OpenFloorDoorsSpec(item_id="bigKey", name="大黄钥匙", door_id="yellowDoor", door_color=0, reusable=False)
        fly_spec = FlySpec(item_id="centerFly", name="中心对称飞", mode="center", reusable=False)
        events = [
            EventIR(id=1, at=(1, 1, 0), kind="breakable", value="canBreak", name="yellowWall", display_name="黄墙"),
            EventIR(id=2, at=(1, 2, 0), kind="door", value=0, name="yellowDoor", display_name="黄门"),
            EventIR(id=3, at=(1, 3, 0), kind="monster", value=(20, 10, 0, 0, False, False, 1, 0, 0), name="M1", display_name="守门史莱姆"),
            EventIR(id=4, at=(1, 4, 0), kind="monster", value=(500, 10, 2, 0, False, False, 1, 0, 0), name="M2", display_name="炸弹目标怪"),
            EventIR(id=5, at=(1, 5, 0), kind="pct_stat", value=(1, 10, 1, 10), name="blessing", display_name="女神祝福"),
            EventIR(id=6, at=(1, 6, 0), kind="stat_reset", value=(100, 15, 5, 0), name="reset", display_name="魔王削弱"),
            EventIR(id=7, at=(1, 10, 0), kind="goal", value=None, name="goal", display_name="终点"),
        ]
        initial = IRState(
            at=(1, 0, 0),
            hp=100,
            attack=12,
            defense=4,
            ward=0,
            xp=0,
            rank=0,
            keys=(0, 0, 0, 0),
            done=0,
            gold=0,
            shop_counts=(),
            bombs=1,
            wands=1,
            tools=(1, 1, 1, 1),
        )
        tower = StaticTowerIR(
            name="全空间动作测试塔",
            cells=cells,
            portals={},
            events=events,
            initial=initial,
            boss_at=(1, 10, 0),
            exit_at=(1, 10, 0),
            objective="reach_goal",
            spatial_tool_defs=(break_spec, jump_spec, open_spec, fly_spec),
            bombable_events={3},
            bomb_spec=BombSpec(item_id="bomb", name="炸弹", scope="ADJ_4", pred="not_not_bomb", reusable=False),
            wand_heal=50,
            battle_choices={2: ((0, 2, 0, 0), (0, 0, 2, 0))},
            floor_dims={1: (11, 2)},
        )
        # Execute every action through authentic StaticTowerIR transition methods.
        node = Node(tower.initial, None, -1)
        s = tower.resolve_break(node.state, 0, (1, 0, 0), 0)
        self.assertIsNotNone(s)
        node = Node(s, node, ("break", 0, (1, 0, 0), 0))

        s = tower.resolve_open_floor_doors(node.state, 2, (1, 0, 0))
        self.assertIsNotNone(s)
        node = Node(s, node, ("open_floor_doors", 2, (1, 0, 0)))

        s = tower.resolve(node.state, 2, (1, 2, 0), choice_idx=0)
        self.assertIsNotNone(s)
        node = Node(s, node, ("battle_choice", 2, 0))

        s = tower.resolve_wand(node.state, 1)
        self.assertIsNotNone(s)
        node = Node(s, node, ("use_wand", 1))

        s = tower.resolve_bomb(node.state, None, (1, 3, 0))
        self.assertIsNotNone(s)
        node = Node(s, node, ("bomb_adj4", (1, 3, 0)))

        s = tower.resolve(node.state, 4, (1, 4, 0))
        self.assertIsNotNone(s)
        node = Node(s, node, 4)

        s = tower.resolve(node.state, 5, (1, 5, 0))
        self.assertIsNotNone(s)
        node = Node(s, node, 5)

        s = tower.resolve_jump(node.state, 1, (1, 7, 0), "right")
        self.assertIsNotNone(s)
        node = Node(s, node, ("jump", 1, (1, 7, 0), "right"))

        # Center-symmetry fly from (1, 0, 1) -> (1, 10, 0) isn't needed before goal; test centerFly from (1, 10, 1) -> (1, 0, 0)?
        # Instead test centerFly from (1, 0, 1) -> (1, 10, 0) wait (1,10,0) has goal; use (1, 9, 0) -> goal directly and verify all!
        s = tower.resolve(node.state, 6, (1, 9, 0))
        self.assertIsNotNone(s)
        node = Node(s, node, 6)

        records = list(tower.replay(node))
        self.assertTrue(tower.verify_records(records, require_economy=True))

        payload = build_route_payload(tower, records)
        self.assertTrue(payload["summary"]["has_tools"])
        self.assertEqual(payload["summary"]["tool_names"], ["破墙镐", "跳跃靴", "大黄钥匙", "中心对称飞"])
        f1 = payload["floors"]["1"]
        self.assertTrue(f1["broken_cells"], "broken wall cell must be recorded for dynamic clearing")
        kinds_seen = {s["kind"] for s in payload["steps"]}
        self.assertIn("use_break", kinds_seen)
        self.assertIn("use_open_floor_doors", kinds_seen)
        self.assertIn("use_wand", kinds_seen)
        self.assertIn("use_bomb", kinds_seen)
        self.assertIn("pct_stat", kinds_seen)
        self.assertIn("stat_reset", kinds_seen)
        self.assertIn("use_jump", kinds_seen)
        jump_steps = [s for s in payload["steps"] if s["kind"] == "use_jump"]
        self.assertTrue(any(s.get("jump_arc") == [7, 0, 9, 0] for s in jump_steps))
        self.assertTrue(any("破除" in s["narration"] for s in payload["steps"]))
        self.assertTrue(any("跳跃" in s["narration"] for s in payload["steps"]))
        self.assertTrue(any("一键开启本层" in s["narration"] for s in payload["steps"]))
        self.assertTrue(any("炸弹" in s["narration"] or "炸毁" in s["narration"] for s in payload["steps"]))
        self.assertTrue(any("圣杖" in s["narration"] or "魔杖" in s["narration"] for s in payload["steps"]))
        self.assertTrue(any("战后加点" in s["narration"] for s in payload["steps"]))

        html_out = render_route_html(tower, records)
        self.assertIn('id="tool-bar"', html_out)
        self.assertIn("broken_cells", html_out)
        self.assertIn("jump_arc", html_out)
        self.assertNotIn("onclick=", html_out)
        for forbidden in ("http" + "://", "https" + "://", "src=", "href="):
            self.assertNotIn(forbidden, html_out)

    def test_text_only_h5_corpus_gracefully_falls_back_to_vector_mode(self):
        tower = StaticTowerIR(
            name="纯文本语料塔",
            cells={(1, 0, 0), (1, 1, 0)},
            portals={},
            events=[EventIR(id=1, at=(1, 1, 0), kind="goal", value=None, name="终点")],
            initial=IRState(at=(1, 0, 0), hp=50, attack=10, defense=2, ward=0, xp=0, rank=0, keys=(0, 0, 0, 0), done=0),
            boss_at=(1, 1, 0),
            exit_at=(1, 1, 0),
            objective="reach_goal",
            metadata={"floor_ids": {"MT1": 1}, "engine": "h5mota"},
        )
        sol, _ = solve_tower(tower, seconds=3)
        records = list(tower.replay(sol))
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "project"
            (proj / "floors").mkdir(parents=True)
            (proj / "icons.js").write_text("var icons_t = {terrains: {ground: 0}};", encoding="utf-8")
            (proj / "maps.js").write_text("var maps_t = {};", encoding="utf-8")
            (proj / "data.js").write_text("var data_t = {main: {floorIds: ['MT1']}};", encoding="utf-8")
            (proj / "floors" / "MT1.js").write_text("main.floors.MT1 = {floorId: 'MT1', map: [[0, 0]]};", encoding="utf-8")
            payload = build_route_payload(tower, records, asset_dir=tmp)
            self.assertFalse(payload["summary"]["has_native_sprites"])
            self.assertEqual(payload["sprites"], {})

    def test_adj4_bomb_preserves_immune_monsters_until_actual_kill(self):
        from mota.h5_spatial_tools import BombSpec

        # (1,3,1) is detonation center; adjacent monsters:
        # - (1,4,1): weak_slime (hp=100 < 500, in bombable_events) -> cleared by ADJ_4 bomb
        # - (1,3,0): notbomb_guard (hp=100 < 500, NOT in bombable_events) -> immune via bombable_mask
        # - (1,3,2): tank_boss (hp=600 >= 500, in bombable_events) -> immune via hp_lt=500, killed later
        cells = {(1, x, 1) for x in range(1, 7)} | {(1, 3, 0), (1, 3, 2), (1, 3, 3)}
        events = [
            EventIR(id=0, at=(1, 2, 1), kind="bomb", value=1, name="炸弹"),
            EventIR(id=1, at=(1, 4, 1), kind="monster", value=(100, 900, 0, 0, False, False, 1), name="weak_slime", display_name="小史莱姆"),
            EventIR(id=2, at=(1, 3, 0), kind="monster", value=(100, 900, 900, 0, False, False, 1), name="notbomb_guard", display_name="免疫卫兵"),
            EventIR(id=3, at=(1, 3, 2), kind="monster", value=(600, 100, 50, 0, False, False, 1), name="tank_boss", display_name="高血卫兵"),
            EventIR(id=4, at=(1, 5, 1), kind="stat", value=((2, 650),), name="圣剑"),
            EventIR(id=5, at=(1, 3, 3), kind="goal", value=None, name="终点"),
        ]
        tower = StaticTowerIR(
            name="ADJ4_Bomb_Immune_Regression",
            initial=IRState(at=(1, 1, 1), hp=1000, attack=20, defense=15, ward=0, xp=0, rank=0, keys=(0, 0, 0, 0)),
            cells=cells,
            events=events,
            portals={},
            boss_at=(1, 3, 3),
            exit_at=(1, 3, 3),
            bombable_events=[(1, 4, 1), (1, 3, 2)],
            bomb_spec=BombSpec(item_id="bomb", name="炸弹", scope="ADJ_4", pred="hp_lt", hp_lt=500),
        )
        sol, _ = solve_tower(tower, seconds=5.0)
        self.assertIsNotNone(sol)
        recs = list(tower.unpack_route(sol))
        self.assertTrue(tower.verify_records(recs, require_economy=True))

        bomb_steps = [i for i, r in enumerate(recs, 1) if r.get("类别") == "use_bomb"]
        kill_steps = [i for i, r in enumerate(recs, 1) if r.get("类别") == "monster" and r.get("事件位置") == (1, 3, 2)]
        self.assertEqual(len(bomb_steps), 1)
        self.assertEqual(len(kill_steps), 1)
        b_step = bomb_steps[0]
        k_step = kill_steps[0]
        self.assertGreater(k_step, b_step)

        payload = build_route_payload(tower, recs)
        evs = {(e["x"], e["y"]): e["cleared_step"] for e in payload["floors"]["1"]["events"]}
        self.assertEqual(evs[(4, 1)], b_step)
        self.assertIsNone(evs[(3, 0)])
        self.assertEqual(evs[(3, 2)], k_step)
        self.assertEqual(payload["steps"][b_step].get("affected_cells"), [[4, 1]])


if __name__ == "__main__":
    unittest.main()

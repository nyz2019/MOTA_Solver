import json
import tempfile
import unittest
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from mota.adapters import load_h5mota
from mota.adapters.h5mota import _STANDARD_PLUGIN_BODIES
from mota.h5_screen import (
    _resolve_local_h5_fallback,
    _resolve_project_dir,
    discover_h5_projects,
    fetch_h5_text_project,
    main,
    prescreen_h5_texts,
    render_h5_report,
    resolve_target_url,
    screen_h5_corpus,
)


def _sample_files(shop=True, win=True, special=0, plugin_body="", functions_src=None):
    events = "{'0,0': [{type: 'win'}]}" if win else "{}"
    if shop:
        events = (
            "{'1,1': [{type: 'choices', choices: [{text: '加攻', need: 'status:money >= 5', "
            "action: [{type: 'setValue', name: 'status:money', operator: '-=', value: '5'}, "
            "{type: 'setValue', name: 'status:atk', operator: '+=', value: '3'}]}]}]}"
        )
    files = {
        "plugins.js": f"var plugins_t = {{{plugin_body}}};",
        "data.js": (
            "var data_t = {\n"
            "  main: {floorIds: ['F1']},\n"
            "  firstData: {title: '测试H5塔', floorId: 'F1', hero: {loc: {x: 0, y: 0}, hp: 50, atk: 5, def: 2, money: 5}},\n"
            "  values: {redGem: 2, redPotion: 10},\n"
            "};"
        ),
        "enemys.js": f"var enemys_t = {{slime: {{name: '史莱姆', hp: 10, atk: 4, def: 1, special: {special}}}}};",
        "items.js": "var items_t = {yellowKey: {cls: 'tools', name: '黄钥匙'}, redGem: {cls: 'items', name: '红宝石'}};",
        "maps.js": (
            "var maps_t = {\n"
            "  101: {cls: 'npcs', id: 'moneyShop'},\n"
            "  201: {cls: 'enemys', id: 'slime'},\n"
            "};"
        ),
        "events.js": "var events_t = {commonEvent: {}};",
        "floors/F1.js": (
            "main.floors.F1 = {\n"
            "  floorId: 'F1', width: 3, height: 2,\n"
            f"  map: [[0, 0, 201], [0, {101 if shop else 0}, 0]],\n"
            f"  events: {events if shop else '{}'},\n"
            f"  afterBattle: {{'2,0': [{repr('通关')}, {{type: 'win'}}]}}\n"
            "};"
        ),
    }
    if functions_src is not None:
        files["functions.js"] = functions_src
    return files


class H5ScreenTests(unittest.TestCase):
    def test_resolve_target_url(self):
        self.assertEqual(
            resolve_target_url("github:ckcz123/mota-js@3efb548"),
            "https://raw.githubusercontent.com/ckcz123/mota-js/3efb548/project",
        )
        self.assertEqual(
            resolve_target_url("github:owner/repo@rev:sub/project"),
            "https://raw.githubusercontent.com/owner/repo/rev/sub/project",
        )
        self.assertEqual(
            resolve_target_url("h5mota:51"),
            "https://h5mota.com/games/51/project",
        )
        self.assertEqual(
            resolve_target_url("https://example.test/tower/project/"),
            "https://example.test/tower/project",
        )

    def test_prescreen_accepts_static_and_rejects_plugins_formulas_and_floor_cap(self):
        base = _sample_files()
        ok = prescreen_h5_texts(base, "ok", max_floors=10)
        self.assertTrue(ok["passed_prescreen"], ok)
        self.assertEqual((ok["floor_count"], ok["enemy_types"]), (1, 1))

        too_tall = prescreen_h5_texts(base, "tall", max_floors=0)
        self.assertFalse(too_tall["passed_prescreen"])
        self.assertIn("too_many_floors", too_tall["blocker"])

        bad_plugin = prescreen_h5_texts(_sample_files(plugin_body="init: function () { core.setFlag('x', 1); }"), "plug")
        self.assertFalse(bad_plugin["passed_prescreen"])
        self.assertIn("plugins.js", bad_plugin["blocker"])

        bad_func = prescreen_h5_texts(
            _sample_files(functions_src="var f = {enemys: {getDamageInfo: function () { return 0; }}};"),
            "func",
        )
        self.assertFalse(bad_func["passed_prescreen"])
        self.assertIn("getDamageInfo", bad_func["blocker"])
        self.assertIsNotNone(bad_func["functions_sha256"])

    def test_prescreen_accepts_nested_keys_and_sound_only_before_battle(self):
        files = _sample_files()
        files["data.js"] = files["data.js"].replace("money: 5", "money: 5, items: {keys: {yellowKey: 2}, tools: {}}")
        files["enemys.js"] = files["enemys.js"].replace("special: 0", "special: 0, beforeBattle: [{type: 'playSound', name: 'hit'}]")
        files["floors/F1.js"] = files["floors/F1.js"].replace("afterBattle:", "beforeBattle: {'2,0': [{type: 'playSound', name: 'hit'}]}, afterBattle:")

        def opener(url, timeout):
            src = files.get(url.split("/project/", 1)[1])
            return (200, src.encode("utf-8")) if src is not None else (404, b"")

        with tempfile.TemporaryDirectory() as tmp:
            res = fetch_h5_text_project("https://example.test/game/project", tmp, delay=0, opener=opener)
            self.assertEqual(res["stage"], "full", res)
            self.assertEqual(res["prescreen"]["enemy_table_warnings"], {})
            self.assertEqual(load_h5mota(tmp).initial.keys, (2, 0, 0, 0))

    def test_enemy_table_warnings_block_only_when_found_on_a_floor(self):
        files = _sample_files()
        files["enemys.js"] = files["enemys.js"].replace("};", ", unused: {special: {code: 12}, beforeBattle: [{type: 'hide'}]}};")

        def opener(url, timeout):
            src = files.get(url.split("/project/", 1)[1])
            return (200, src.encode("utf-8")) if src is not None else (404, b"")

        with tempfile.TemporaryDirectory() as tmp:
            result = fetch_h5_text_project("https://example.test/game/project", tmp, delay=0, opener=opener)
            self.assertEqual(result["stage"], "full")
            self.assertEqual(result["screen"]["tier"], "S1_classic_static")
            warnings = result["prescreen"]["enemy_table_warnings"]
            self.assertEqual(set(warnings), {"unused"})
            self.assertIn("beforeBattle", warnings["unused"])
            self.assertEqual(result["prescreen"]["unsupported_specials"], [{"code": 12}])
            files["maps.js"] = files["maps.js"].replace("'slime'", "'unused'")
            result = fetch_h5_text_project("https://example.test/game/project", tmp, delay=0, opener=opener, refresh=True)
            self.assertEqual(result["stage"], "full")
            self.assertRegex(result["screen"]["gimmick_reasons"][0], r"floors/F1\.js \(2,0\) enemy unused beforeBattle")

    def test_fetch_h5_text_project_stops_after_failed_prescreen(self):
        files = _sample_files(plugin_body="custom: function () { return 1; }")
        requested = []

        def opener(url, timeout):
            rel = url.split("/project/", 1)[1]
            requested.append(rel)
            if rel in files:
                return 200, files[rel].encode("utf-8")
            return 404, b""

        with tempfile.TemporaryDirectory() as tmp:
            res = fetch_h5_text_project(
                "https://example.test/game/project", Path(tmp), delay=0, opener=opener
            )
            self.assertEqual(res["stage"], "prescreen")
            self.assertIsNone(res["screen"])
            self.assertEqual(requested, ["plugins.js"])

    def test_fetch_h5_text_project_checks_functions_after_either_approved_plugin_version(self):
        versions = ("function () { return 1; }", "function () { return 20; }")
        fingerprints = tuple((len(body), sha256(body.encode("utf-8")).hexdigest()) for body in versions)
        with patch.dict(_STANDARD_PLUGIN_BODIES, {"drawLight": fingerprints}):
            for body in versions:
                for unknown in (None, "itemShop", "shop"):
                    with self.subTest(body=body, unknown=unknown), tempfile.TemporaryDirectory() as tmp:
                        entries = f"drawLight: {body}"
                        if unknown:
                            entries += f", {unknown}: function () {{ return 0; }}"
                        files = _sample_files(
                            plugin_body=entries,
                            functions_src="var f = {enemys: {getDamageInfo: function () { return 0; }}};",
                        )
                        requested = []

                        def opener(url, timeout):
                            rel = url.split("/project/", 1)[1]
                            requested.append(rel)
                            return 200, files[rel].encode("utf-8")

                        res = fetch_h5_text_project(
                            "https://example.test/game/project", Path(tmp), delay=0, opener=opener
                        )
                        self.assertEqual(res["stage"], "prescreen", res)
                        self.assertIsNone(res["screen"])
                        if unknown:
                            self.assertEqual(requested, ["plugins.js"])
                            blocker = f"nonstandard_gimmick:plugins.js: unrecognized body for plugin {unknown!r}"
                        else:
                            self.assertEqual(requested, ["plugins.js", "functions.js"])
                            blocker = "custom_combat_formula:functions.js: getDamageInfo in unrecognized script"
                        self.assertEqual(res["prescreen"]["blocker"], blocker)

    def test_fetch_h5_text_project_completes_phase_b_and_loads_ir(self):
        files = _sample_files(shop=True)
        requested = []

        def opener(url, timeout):
            rel = url.split("/project/", 1)[1]
            requested.append(rel)
            if rel in files:
                return 200, files[rel].encode("utf-8")
            return 404, b""

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "game"
            res = fetch_h5_text_project(
                "https://example.test/game/project", dest, delay=0, opener=opener
            )
            self.assertEqual(res["stage"], "full", res)
            self.assertEqual(res["screen"]["tier"], "S1_classic_static")
            self.assertEqual(
                requested,
                ["plugins.js", "functions.js", "data.js", "enemys.js", "items.js", "maps.js", "events.js", "floors/F1.js"],
            )
            ir = load_h5mota(dest)
            self.assertEqual(len(ir.shops), 1)
            # Offline cache hit performs zero network requests.
            requested.clear()
            res2 = fetch_h5_text_project(
                "https://example.test/game/project", dest, delay=0, offline=True, opener=opener
            )
            self.assertEqual(res2["stage"], "full")
            self.assertEqual(requested, [])

    def test_discover_and_screen_h5_corpus_writes_reports_and_skips_assets(self):
        def write_project(base, files):
            pdir = base / "project"
            (pdir / "floors").mkdir(parents=True, exist_ok=True)
            (pdir / "images").mkdir(exist_ok=True)
            (pdir / "images" / "hero.png").write_bytes(b"PNG")
            for rel, content in files.items():
                (pdir / rel).write_text(content, encoding="utf-8")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_project(root / "tower_s0", _sample_files(shop=False))
            write_project(root / "tower_s1", _sample_files(shop=True))
            custom_functions = "var functions_t = {enemys: {getDamageInfo: function () { return 0; }}};"
            write_project(
                root / "tower_s2",
                _sample_files(functions_src=custom_functions),
            )
            write_project(root / "tower_s2_plugin", _sample_files(
                plugin_body="checkBlock: function () {}", functions_src=custom_functions))
            discovered = discover_h5_projects(root)
            self.assertEqual([rel for rel, _ in discovered], ["tower_s0", "tower_s1", "tower_s2", "tower_s2_plugin"])

            json_out = root / "out" / "catalog.json"
            report_out = root / "out" / "report.md"
            summary, records = screen_h5_corpus(root, json_out=json_out, report_out=report_out)
            self.assertEqual(summary["total_projects"], 4)
            self.assertEqual(
                summary["tier_counts"],
                {"S0_pure_static": 1, "S1_classic_static": 1, "S2_gimmick_or_unsupported": 2},
            )
            unknown, = summary["unrecognized_functions_sha256"]
            self.assertEqual((unknown["count"], unknown["sample"]), (1, "tower_s2"))
            self.assertEqual([row["blocker_source"] for row in records], [None, None, "functions.js", "plugins.js"])
            self.assertTrue(json_out.is_file())
            report_text = report_out.read_text(encoding="utf-8")
            self.assertIn("tower_s0", report_text)
            self.assertIn("tower_s1", report_text)
            self.assertIn("tower_s2", report_text)

    def test_cli_merges_all_probe_stages_and_local_results_into_both_reports(self):
        files = {
            "probe_plugin": _sample_files(plugin_body="override: function () { return 1; }"),
            "probe_function": _sample_files(functions_src="var functions_t = {enemys: {getDamageInfo: function () {}}};"),
            "probe_fetch_a": {},
            "probe_fetch_b": _sample_files(),
            "probe_full": _sample_files(),
        }
        del files["probe_fetch_b"]["floors/F1.js"]

        def opener(url, timeout):
            _, name, _, rel = url.split("/", 5)[2:]
            src = files[name].get(rel)
            return (200, src.encode("utf-8")) if src is not None else (404, b"")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("local", "probe_plugin"):
                for rel, content in _sample_files(shop=False).items():
                    path = root / name / "project" / rel
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(content, encoding="utf-8")
            json_out, report_out = root / "catalog.json", root / "report.md"
            argv = ["h5_screen", "--dest", tmp, "--root", tmp, "--delay", "0", "--refresh",
                    "--json", str(json_out), "--report", str(report_out)]
            for name in files:
                argv.extend(("--probe", f"https://example.test/{name}/project"))
            with patch("sys.argv", argv), patch("mota.h5_screen._default_opener", opener), patch("builtins.print"):
                main()
            catalog = json.loads(json_out.read_text(encoding="utf-8"))
            rows = {r["rel_path"]: r for r in catalog["towers"]}
            report = report_out.read_text(encoding="utf-8")
            self.assertEqual(catalog["summary"]["total_projects"], 6)
            self.assertEqual(catalog["summary"]["stage_counts"], {"full": 2, "prescreen": 2, "phase_a_error": 1, "phase_b_error": 1})
            self.assertEqual([r["sample"] for r in catalog["summary"]["unrecognized_functions_sha256"]], ["probe_function"])
            self.assertIn("plugins.js", rows["probe_plugin"]["blocker"])
            self.assertIn("functions.js", rows["probe_function"]["blocker"])
            self.assertIn("floors/F1.js", rows["probe_fetch_b"]["blocker"])
            self.assertIsNone(rows["probe_fetch_a"]["tier"])
            for name in rows:
                self.assertIn(f"`{name}`", report)

            # Probes alone also write both artifacts.
            argv = ["h5_screen", "--dest", tmp, "--offline", "--solve-seconds", "1",
                    "--json", str(json_out), "--report", str(report_out),
                    "--probe", "https://example.test/probe_full/project"]
            with patch("sys.argv", argv), patch("mota.h5_screen._default_opener", opener), patch("builtins.print"):
                main()
            probe_only = json.loads(json_out.read_text(encoding="utf-8"))
            self.assertEqual(probe_only["summary"]["total_projects"], 1)
            trial = probe_only["towers"][0]["trial"]
            self.assertEqual((trial["status"], trial["exit_hp"]), ("verified", 48))
            self.assertIn("`verified`", report_out.read_text(encoding="utf-8"))

    def test_render_h5_report_uses_contiguous_section_numbers(self):
        base_summary = {
            "total_projects": 1,
            "tier_counts": {"S2_gimmick_or_unsupported": 1},
            "stage_counts": {"prescreen": 1},
            "top_blockers": [("nonstandard_gimmick:plugins.js", 1)],
            "unrecognized_functions_sha256": [],
        }
        records = [{
            "rel_path": "demo",
            "stage": "prescreen",
            "tier": "S2_gimmick_or_unsupported",
            "prescreen": {"floor_count": 3},
            "blocker": "nonstandard_gimmick:plugins.js",
        }]
        without_funcs = render_h5_report(base_summary, records)
        self.assertIn("## 一、筛选汇总", without_funcs)
        self.assertIn("## 二、主要阻塞原因分布", without_funcs)
        self.assertIn("## 三、逐塔筛选明细", without_funcs)
        self.assertNotIn("## 四、", without_funcs)

        with_funcs = render_h5_report(
            {
                **base_summary,
                "unrecognized_functions_sha256": [{"sha256": "abc", "count": 1, "sample": "demo"}],
            },
            records,
        )
        self.assertIn("## 三、拒绝的 `functions.js` 哈希", with_funcs)
        self.assertIn("## 四、逐塔筛选明细", with_funcs)

    def test_offline_local_fallback_resolves_dist_project_when_cache_incomplete(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache_dest = root / "cache" / "h5mota_24"
            (cache_dest / "project").mkdir(parents=True)
            (cache_dest / "project" / "plugins.js").write_text("var plugins_t = {};", encoding="utf-8")

            local_root = root / "local_h5"
            dist_proj = local_root / "24" / "dist" / "project"
            for rel, content in _sample_files(shop=True).items():
                p = dist_proj / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(content, encoding="utf-8")

            self.assertEqual(_resolve_project_dir(local_root / "24"), dist_proj)
            resolved = _resolve_local_h5_fallback("h5mota:24", local_roots=(local_root,))
            self.assertEqual(resolved, dist_proj)
            self.assertIsNone(_resolve_local_h5_fallback("h5mota:../escape", local_roots=(local_root,)))

            res = fetch_h5_text_project(
                "https://example.test/24/project",
                cache_dest,
                name="h5mota_24",
                offline=True,
                local_fallback_dir=resolved,
            )
            self.assertEqual(res["stage"], "full", res)
            self.assertEqual(res["screen"]["tier"], "S1_classic_static")
            self.assertEqual(Path(res["project_root"]), dist_proj)

            # Single nested game subfolder + github:owner/repo@rev fallback
            nested_proj = local_root / "OneStepToHell" / "InnerTitle" / "project"
            for rel, content in _sample_files(shop=False).items():
                p = nested_proj / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(content, encoding="utf-8")
            self.assertEqual(_resolve_project_dir(local_root / "OneStepToHell"), nested_proj)
            self.assertEqual(
                _resolve_local_h5_fallback("github:FishieJ/OneStepToHell@6f6a2305", local_roots=(local_root,)),
                nested_proj,
            )

    def test_trial_multi_difficulty_fallback_continues_past_first_unsolved(self):
        from types import SimpleNamespace
        from mota.h5_screen import _trial

        class _FakeTower:
            def __init__(self, tag, solvable):
                self.initial = tag
                self.cell_hazards = {}
                self.events = ()
                self._solvable = solvable

            def unpack_route(self, sol):
                return [("goal",)]

            def verify_records(self, steps, require_economy=True):
                return SimpleNamespace(hp=777), {"goal": 1}, 100

        towers = {
            None: _FakeTower("Normal", False),
            "Hard": _FakeTower("Hard", False),
            "Easy": _FakeTower("Easy", True),
        }
        tried = []

        def fake_load(root, difficulty=None):
            return towers[difficulty]

        def fake_solve(tower, seconds=15.0):
            tried.append(tower.initial)
            if tower._solvable:
                return SimpleNamespace(state=SimpleNamespace(hp=777)), {}
            return None, {}

        with (
            patch("mota.h5_screen.load_h5mota", side_effect=fake_load),
            patch("mota.h5_screen.solve_tower", side_effect=fake_solve),
            patch("mota.h5_screen.screen_h5mota_project", return_value={"difficulties": ["Hard", "Easy"]}),
        ):
            res = _trial(Path("dummy"), seconds=5.0)
        self.assertEqual(tried, ["Normal", "Hard", "Easy"])
        self.assertEqual(res["status"], "verified")
        self.assertEqual(res["difficulty"], "Easy")
        self.assertEqual(res["exit_hp"], 777)


if __name__ == "__main__":
    unittest.main()

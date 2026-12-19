import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from mota.h5_oracle import (
    DEFAULT_H5_ORACLE,
    ORACLE_SCHEMA_VERSION,
    build_oracle_skeleton,
    compute_h5_project_digest,
    evaluate_against_oracle,
    fetch_h5_for_oracle,
    fetch_h5_leaderboard_scores,
    format_oracle_cell,
    generate_oracle_gap_report,
    ingest_local_h5,
    load_oracle_file,
    main as oracle_main,
    parse_board_file_into_oracle,
    parse_leaderboard_text,
    record_oracle_score,
    save_oracle_file,
    sync_oracle_scores,
)
from mota.h5_screen import render_h5_report, screen_h5_corpus
from mota.paths import PROJECT_ROOT
from tests.test_h5_screen import _sample_files


def _write_sample_tree(project_dir, files, *, crlf=False, with_bom=False):
    pdir = Path(project_dir)
    for rel, text in files.items():
        body = text.replace("\n", "\r\n") if crlf else text
        raw = ("\ufeff" + body).encode("utf-8") if with_bom else body.encode("utf-8")
        out = pdir / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(raw)


class H5OracleTests(unittest.TestCase):
    def test_project_digest_is_deterministic_across_eol_bom_and_sensitive_to_js_edits(self):
        files = _sample_files(shop=True, functions_src="var functions_t = {};")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lf_dir = root / "lf_tower" / "project"
            crlf_dir = root / "crlf_tower" / "dist" / "project"
            _write_sample_tree(lf_dir, files, crlf=False, with_bom=False)
            _write_sample_tree(crlf_dir, files, crlf=True, with_bom=True)
            # Extra binary clutter must not alter core project digest.
            (crlf_dir / "images").mkdir(parents=True, exist_ok=True)
            (crlf_dir / "images" / "hero.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x01")
            (crlf_dir.parent / "libs").mkdir(parents=True, exist_ok=True)
            (crlf_dir.parent / "libs" / "core.js").write_text("var core = {};", encoding="utf-8")

            sha_lf = compute_h5_project_digest(root / "lf_tower")
            sha_crlf = compute_h5_project_digest(root / "crlf_tower")
            self.assertEqual(len(sha_lf), 64)
            self.assertEqual(sha_lf, sha_crlf)

            # Mutating floor script changes digest immediately.
            (crlf_dir / "floors" / "F1.js").write_text(
                files["floors/F1.js"] + "\n// version 2\n", encoding="utf-8"
            )
            self.assertNotEqual(sha_lf, compute_h5_project_digest(root / "crlf_tower"))

    def test_ingest_local_filters_binaries_from_zip_and_nested_dir_with_matching_sha(self):
        files = _sample_files(shop=True, functions_src="var functions_t = {};")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. Nested local directory with binary/junk clutter.
            nested_src = root / "raw_dir" / "OuterFolder" / "dist" / "project"
            _write_sample_tree(nested_src, files)
            (nested_src / "images").mkdir(parents=True, exist_ok=True)
            (nested_src / "images" / "bg.png").write_bytes(b"\x89PNG\x00binary")
            (nested_src / "sounds").mkdir(parents=True, exist_ok=True)
            (nested_src / "sounds" / "bgm.mp3").write_bytes(b"ID3\x00\xff\xfb")
            (nested_src / "libs").mkdir(parents=True, exist_ok=True)
            (nested_src / "libs" / "engine.js").write_text("var eng = 1;", encoding="utf-8")
            (nested_src / "floors" / "preview.png").write_bytes(b"\x89PNG\x00floor")
            (nested_src.parent / "launcher.exe").write_bytes(b"MZ\x90\x00\x03\x00")

            # 2. Local .zip archive with wrapper directories and binary clutter.
            zip_path = root / "bundle.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                for rel, text in files.items():
                    zf.writestr(f"ZipWrapper/GameV1/project/{rel}", text)
                zf.writestr("ZipWrapper/GameV1/Game.exe", b"MZ\x00\x00")
                zf.writestr("ZipWrapper/GameV1/libs/maps.js", "var libs_maps = {};")
                zf.writestr("ZipWrapper/GameV1/project/images/title.png", b"\x89PNG\x00")
                zf.writestr("ZipWrapper/GameV1/project/bgms/ost.mp3", b"ID3\x00")
                zf.writestr("ZipWrapper/GameV1/project/libs/sub.js", "var sub = {};")

            corpus_dest = root / "h5_corpus"
            res_dir = ingest_local_h5(root / "raw_dir", tower_id="demo_dir", dest_root=corpus_dest)
            res_zip = ingest_local_h5(zip_path, tower_id="demo_zip", dest_root=corpus_dest)

            self.assertEqual(res_dir["corpus_key"], "h5mota_demo_dir")
            self.assertEqual(res_zip["corpus_key"], "h5mota_demo_zip")
            self.assertEqual(res_dir["tier"], "S1_classic_static")
            self.assertEqual(res_zip["tier"], "S1_classic_static")
            self.assertEqual(res_dir["project_sha256"], res_zip["project_sha256"])

            expected_files = sorted(files.keys())
            for ckey in ("h5mota_demo_dir", "h5mota_demo_zip"):
                dest_tower = corpus_dest / ckey
                self.assertTrue((dest_tower / "manifest.json").is_file())
                manifest = json.loads((dest_tower / "manifest.json").read_text(encoding="utf-8"))
                self.assertEqual(manifest["all_js_files"], expected_files)
                # Ensure zero .png, .mp3, .exe, or libs/ exist anywhere in ingested directory.
                all_ingested = sorted(
                    p.relative_to(dest_tower / "project").as_posix()
                    for p in (dest_tower / "project").rglob("*")
                    if p.is_file()
                )
                self.assertEqual(all_ingested, expected_files)

            # Zip-slip path traversal must be rejected.
            bad_zip = root / "bad.zip"
            with zipfile.ZipFile(bad_zip, "w") as zf:
                zf.writestr("../escape.js", "var bad = 1;")
            with self.assertRaises(ValueError):
                ingest_local_h5(bad_zip, tower_id="bad", dest_root=corpus_dest)

    def test_fetch_subcommand_uses_mock_opener_offline_and_writes_manifest(self):
        files = _sample_files(shop=False)
        requested = []

        def mock_opener(url, timeout):
            rel = url.split("/project/", 1)[1]
            requested.append(rel)
            if rel in files:
                return 200, files[rel].encode("utf-8")
            return 404, b""

        with tempfile.TemporaryDirectory() as tmp:
            corpus_dest = Path(tmp) / "corpus"
            res = fetch_h5_for_oracle(
                "mock99",
                dest_root=corpus_dest,
                delay=0,
                opener=mock_opener,
            )
            self.assertEqual(res["stage"], "full")
            self.assertIsNotNone(res["project_sha256"])
            self.assertTrue(Path(res["manifest_path"]).is_file())
            self.assertIn("floors/F1.js", requested)

            requested.clear()
            res_offline = fetch_h5_for_oracle(
                "mock99",
                dest_root=corpus_dest,
                delay=0,
                offline=True,
                opener=mock_opener,
            )
            self.assertEqual(res_offline["stage"], "full")
            self.assertEqual(requested, [])
            self.assertEqual(res_offline["project_sha256"], res["project_sha256"])

    def test_record_score_parse_board_and_all_evaluate_branches(self):
        files_multi = _sample_files(shop=False)
        files_multi["data.js"] = (
            "var data_t = {\n"
            "  main: {\n"
            "    floorIds: ['F1'],\n"
            "    levelChoose: [\n"
            "      {title: '乱撞', name: 'Blind', action: [{type: 'comment', text: 'c'}]},\n"
            "      {title: '简单', name: 'Easy', action: []},\n"
            "      {title: '普通', name: 'Normal', action: []}\n"
            "    ]\n"
            "  },\n"
            "  firstData: {title: '多难度测试塔', floorId: 'F1', hero: {loc: {x: 0, y: 0}, hp: 50, atk: 5, def: 2, money: 0}},\n"
            "  values: {redGem: 2, redPotion: 10}\n"
            "};"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            corpus = root / "corpus"
            for key, title in (
                ("h5mota_opt", "满分塔"),
                ("h5mota_gap", "差距塔"),
                ("h5mota_over", "超分告警塔"),
                ("h5mota_drift", "漂移塔"),
                ("h5mota_unsolved", "未通目标塔"),
                ("h5mota_nonhp", "非血量口径塔"),
                ("h5mota_pending", "待录入塔"),
            ):
                custom = dict(_sample_files(shop=False))
                custom["data.js"] = custom["data.js"].replace("测试H5塔", title)
                _write_sample_tree(corpus / key / "project", custom)
            _write_sample_tree(corpus / "h5mota_multi" / "project", files_multi)

            oracle_path = root / "oracle.json"
            skeleton = build_oracle_skeleton(corpus, fallback_roots=())
            save_oracle_file(skeleton, oracle_path)

            # Verify skeleton defaults all scores to None (zero fabricated scores).
            loaded = load_oracle_file(oracle_path)
            self.assertEqual(loaded["schema_version"], ORACLE_SCHEMA_VERSION)
            self.assertEqual(len(loaded["towers"]), 8)
            for t in loaded["towers"]:
                self.assertTrue(all(r["top1_score"] is None for r in t["records"]))

            # Record scores via record_oracle_score.
            record_oracle_score(oracle_path, corpus_key="h5mota_opt", top1_score=1000, corpus_root=corpus, fallback_roots=())
            record_oracle_score(oracle_path, corpus_key="h5mota_gap", top1_score=2000, corpus_root=corpus, fallback_roots=())
            record_oracle_score(oracle_path, corpus_key="h5mota_over", top1_score=500, corpus_root=corpus, fallback_roots=())
            record_oracle_score(oracle_path, corpus_key="h5mota_drift", top1_score=800, corpus_root=corpus, fallback_roots=())
            record_oracle_score(oracle_path, corpus_key="h5mota_unsolved", top1_score=9999, corpus_root=corpus, fallback_roots=())
            record_oracle_score(
                oracle_path,
                corpus_key="h5mota_nonhp",
                top1_score=42,
                metric="non_hp",
                note="按攻击力计分",
                corpus_root=corpus,
                fallback_roots=(),
            )

            # Batch-parse copied leaderboard text for h5mota_multi (Easy & Normal scored, Blind left pending).
            board_txt = root / "board.txt"
            board_txt.write_text(
                "排名\t昵称\t难度\t结局\t分数\t提交时间\n"
                "1\tPlayerA\t简单\t完美结局\t1,500\t120步\t2026-12-10 18:30\n"
                "2\tPlayerB\t简单\t完美结局\t1,420\t125步\t2026-12-09\n"
                "# 普通\n"
                "1. PlayerC  980  140步  2026-12-11\n",
                encoding="utf-8",
            )
            parsed_rows, _ = parse_board_file_into_oracle(
                oracle_path,
                board_txt,
                corpus_key="h5mota_multi",
                corpus_root=corpus,
                fallback_roots=(),
            )
            parsed_by_diff = {(r["difficulty"], r["ending"]): r["top1_score"] for r in parsed_rows}
            self.assertEqual(parsed_by_diff[("Easy", "完美结局")], 1500)
            self.assertEqual(parsed_by_diff[("Normal", "default")], 980)

            # Introduce version drift on h5mota_drift AFTER recording oracle sha256.
            drift_floor = corpus / "h5mota_drift" / "project" / "floors" / "F1.js"
            drift_floor.write_text(drift_floor.read_text(encoding="utf-8") + "\n// hotfix\n", encoding="utf-8")

            oracle_data = load_oracle_file(oracle_path)
            screen_records = [
                {"rel_path": "h5mota_opt", "tier": "S0_pure_static", "trial": {"status": "verified", "exit_hp": 1000}},
                {"rel_path": "h5mota_gap", "tier": "S0_pure_static", "trial": {"status": "verified", "exit_hp": 1500}},
                {"rel_path": "h5mota_over", "tier": "S0_pure_static", "trial": {"status": "verified", "exit_hp": 620}},
                {"rel_path": "h5mota_drift", "tier": "S0_pure_static", "trial": {"status": "verified", "exit_hp": 800}},
                {
                    "rel_path": "h5mota_unsolved",
                    "tier": "S2_spatial_or_tool_static",
                    "trial": {"status": "no_solution_within_budget", "best_near_req": 180, "best_near_hp": 3200},
                },
                {"rel_path": "h5mota_nonhp", "tier": "S1_classic_static", "trial": {"status": "verified", "exit_hp": 9999}},
                {"rel_path": "h5mota_pending", "tier": "S0_pure_static", "trial": {"status": "verified", "exit_hp": 300}},
                # Multi-difficulty alignment: Easy solved -> matches Easy (1500)
                {
                    "rel_path": "h5mota_multi",
                    "tier": "S0_pure_static",
                    "trial": {"status": "verified", "difficulty": "Easy", "exit_hp": 1200},
                },
                # Multi-difficulty alignment: Blind solved -> Blind has no score -> must stay pending_score!
                {
                    "rel_path": "h5mota_multi",
                    "tier": "S0_pure_static",
                    "trial": {"status": "verified", "difficulty": "Blind", "exit_hp": 1200},
                },
            ]
            evals = evaluate_against_oracle(
                screen_records, oracle_data, corpus_root=corpus, fallback_roots=()
            )

            self.assertEqual(evals[0]["oracle_status"], "OPTIMAL_MATCH")
            self.assertEqual((evals[0]["optimality_ratio"], evals[0]["hp_gap"]), (1.0, 0))

            self.assertEqual(evals[1]["oracle_status"], "SUBOPTIMAL_GAP")
            self.assertAlmostEqual(evals[1]["optimality_ratio"], 0.75)
            self.assertEqual(evals[1]["hp_gap"], 500)

            self.assertEqual(evals[2]["oracle_status"], "OVER_ORACLE_ALERT")
            self.assertEqual(evals[2]["hp_gap"], -120)
            self.assertIn("OVER_ORACLE_ALERT", format_oracle_cell(evals[2]))

            self.assertEqual(evals[3]["oracle_status"], "version_mismatch")

            self.assertEqual(evals[4]["oracle_status"], "UNSOLVED_TARGET")
            self.assertEqual((evals[4]["top1_score"], evals[4]["best_near_req"]), (9999, 180))

            self.assertEqual(evals[5]["oracle_status"], "non_hp_metric")
            self.assertIsNone(evals[5]["optimality_ratio"])

            self.assertEqual(evals[6]["oracle_status"], "pending_score")
            self.assertEqual(format_oracle_cell(evals[6]), "待录入")

            # Multi-difficulty Easy vs Blind
            self.assertEqual(evals[7]["aligned_difficulty"], "Easy")
            self.assertEqual(evals[7]["oracle_status"], "SUBOPTIMAL_GAP")
            self.assertAlmostEqual(evals[7]["optimality_ratio"], 0.8)
            self.assertEqual(evals[7]["hp_gap"], 300)

            self.assertEqual(evals[8]["aligned_difficulty"], "Blind")
            self.assertEqual(evals[8]["oracle_status"], "pending_score")

    def test_h5_screen_oracle_integration_and_cli_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            corpus = root / "corpus"
            _write_sample_tree(corpus / "h5mota_t1" / "project", _sample_files(shop=False))
            _write_sample_tree(corpus / "h5mota_t2" / "project", _sample_files(shop=True))
            oracle_path = root / "oracle.json"
            cat_path = root / "cat.json"
            rep_path = root / "screen.md"
            gap_path = root / "gap.md"

            with patch("builtins.print"):
                oracle_main(["init-skeleton", "--corpus", str(corpus), "--oracle", str(oracle_path)])
                oracle_main([
                    "record-score", "--corpus-key", "h5mota_t1", "--score", "92",
                    "--corpus", str(corpus), "--oracle", str(oracle_path),
                ])

            summary, records = screen_h5_corpus(
                corpus,
                json_out=cat_path,
                report_out=rep_path,
                solve_seconds=1.0,
                oracle_path=oracle_path,
            )
            self.assertEqual(summary["oracle_counts"], {"SUBOPTIMAL_GAP": 1, "pending_score": 1})
            self.assertEqual(records[0]["trial"]["exit_hp"], 46)
            self.assertEqual(records[0]["oracle"]["oracle_status"], "SUBOPTIMAL_GAP")
            self.assertEqual(records[1]["oracle"]["oracle_status"], "pending_score")
            screen_md = rep_path.read_text(encoding="utf-8")
            self.assertIn("榜首 92 / 达成率 50.0%", screen_md)
            self.assertIn("待录入", screen_md)

            evals, gap_md = generate_oracle_gap_report(
                catalog_path=cat_path,
                oracle_path=oracle_path,
                report_path=gap_path,
                corpus_root=corpus,
                fallback_roots=(),
                probe_seconds=0.0,
            )
            self.assertEqual(len(evals), 2)
            self.assertIn("50.0%（差 46）", gap_md)

    def test_sync_scores_ssr_parsing_multi_ending_unlisted_and_fetch_with_scores(self):
        def make_ssr_html(payload):
            body = json.dumps(payload, ensure_ascii=False)
            return (
                '<!DOCTYPE html><html><body>'
                '<script data-ssr="base" type="application/json">{"code":-1}</script>'
                f'<script data-ssr="tower" type="application/json">{body}</script>'
                '</body></html>'
            ).encode("utf-8")

        ssr_pages = {
            "24": make_ssr_html({
                "tower": {"name": "24", "title": "24层魔塔"},
                "record": [{
                    "label": "",
                    "name": "24",
                    "endings": [
                        {"name": "24层结局（最高攻防和）", "norank": "0", "submissions": [{"score": 10088}]},
                        {"name": "24层结局（生命）", "norank": "0", "submissions": [{"score": 251957}, {"score": 240000}]},
                        {"name": "21层结局（生命）", "norank": "0", "submissions": [{"score": 361827}]},
                        {"name": "Normal End(HighHP)", "norank": "0", "submissions": [{"score": 9223372036854775807}, {"score": 8720960}]},
                        {"name": "回味经典（不计榜）", "norank": "1", "submissions": [{"score": 485862}]},
                    ],
                }],
            }),
            "CustomSlug": make_ssr_html({
                "tower": {"name": "CustomSlug", "title": "跨源上架塔"},
                "record": [
                    {"label": "Easy", "endings": [{"name": "击败boss", "norank": "0", "submissions": [{"score": 3719}]}]},
                    {"label": "", "endings": [{"name": "[困难] 真结局", "norank": "0", "submissions": [{"score": 1888}]}]},
                ],
            }),
            "newfetch": make_ssr_html({
                "tower": {"name": "newfetch", "title": "一键拉取塔"},
                "record": [{"label": "", "endings": [{"name": "完成", "norank": "0", "submissions": [{"score": 46}]}]}],
            }),
        }
        project_files = _sample_files(shop=False)

        def mock_opener(url, timeout):
            if "/project/" in url:
                rel = url.split("/project/", 1)[1]
                src = project_files.get(rel)
                return (200, src.encode("utf-8")) if src is not None else (404, b"")
            if "name=" in url:
                slug = url.split("name=", 1)[1].split("&", 1)[0]
                if slug in ssr_pages:
                    return 200, ssr_pages[slug]
                return 404, b""
            return 404, b""

        # 1. Direct SSR parsing check (filters norank=1 & BIGINT_MAX sentinel, classifies non_hp vs exit_hp).
        direct = fetch_h5_leaderboard_scores("24", opener=mock_opener)
        self.assertEqual(direct["status"], "ok")
        by_end = {r["ending"]: r for r in direct["records"]}
        self.assertNotIn("回味经典（不计榜）", by_end)
        self.assertNotIn("Normal End(HighHP)", by_end)
        self.assertEqual((by_end["24层结局（最高攻防和）"]["metric"], by_end["24层结局（最高攻防和）"]["top1_score"]), ("non_hp", 10088))
        self.assertEqual((by_end["21层结局（生命）"]["metric"], by_end["21层结局（生命）"]["top1_score"]), ("exit_hp", 361827))

        # 2. Batch sync-scores --all across listed, GitHub-slug-mapped, and unlisted template towers.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            corpus = root / "corpus"
            _write_sample_tree(corpus / "h5mota_24" / "project", _sample_files(shop=False))

            tpl_files = dict(_sample_files(shop=False))
            tpl_files["data.js"] = tpl_files["data.js"].replace(
                "firstData: {title: '测试H5塔'", "firstData: {name: 'template', title: '魔塔样板'"
            )
            _write_sample_tree(corpus / "ckcz123__mota-js" / "project", tpl_files)

            gh_files = dict(_sample_files(shop=False))
            gh_files["data.js"] = (
                "var data_t = {\n"
                "  main: {floorIds: ['F1'], levelChoose: [{title: '简单', name: 'Easy', action: []}, {title: '困难', name: 'Hard', action: []}]},\n"
                "  firstData: {name: 'CustomSlug', title: '跨源上架塔', floorId: 'F1', hero: {loc: {x: 0, y: 0}, hp: 50, atk: 5, def: 2, money: 0}},\n"
                "  values: {redGem: 2, redPotion: 10}\n"
                "};"
            )
            _write_sample_tree(corpus / "Owner__RepoTower" / "project", gh_files)

            oracle_path = root / "oracle.json"
            save_oracle_file(build_oracle_skeleton(corpus, fallback_roots=()), oracle_path)

            sync_res = sync_oracle_scores(
                oracle_path,
                sync_all=True,
                delay=0.0,
                corpus_root=corpus,
                fallback_roots=(),
                opener=mock_opener,
            )
            self.assertEqual(sorted(sync_res["synced"]), ["Owner__RepoTower", "h5mota_24"])
            self.assertEqual(sync_res["unlisted"], ["ckcz123__mota-js"])

            oracle_data = load_oracle_file(oracle_path)
            evals = evaluate_against_oracle(
                [
                    {"rel_path": "h5mota_24", "tier": "S1_classic_static", "trial": {"status": "verified", "exit_hp": 14180}},
                    {"rel_path": "Owner__RepoTower", "tier": "S0_pure_static", "trial": {"status": "verified", "difficulty": "Hard", "exit_hp": 1888}},
                    {"rel_path": "ckcz123__mota-js", "tier": "S2_gimmick_or_unsupported"},
                ],
                oracle_data,
                corpus_root=corpus,
                fallback_roots=(),
            )
            self.assertEqual(evals[0]["oracle_status"], "SUBOPTIMAL_GAP")
            self.assertEqual((evals[0]["top1_score"], evals[0]["ending"]), (361827, "21层结局（生命）"))
            self.assertEqual(evals[1]["oracle_status"], "OPTIMAL_MATCH")
            self.assertEqual((evals[1]["top1_score"], evals[1]["ending"]), (1888, "真结局"))
            self.assertEqual(evals[2]["oracle_status"], "pending_score")

            # 3. One-command fetch --with-scores ingests both text scripts and leaderboard top1_score.
            fetch_res = fetch_h5_for_oracle(
                "newfetch",
                dest_root=corpus,
                delay=0.0,
                opener=mock_opener,
                with_scores=True,
                oracle_path=oracle_path,
            )
            self.assertEqual(fetch_res["stage"], "full")
            self.assertEqual(fetch_res["score_sync"]["synced"], ["h5mota_newfetch"])
            updated_oracle = load_oracle_file(oracle_path)
            nf_eval = evaluate_against_oracle(
                [{"rel_path": "h5mota_newfetch", "tier": "S0_pure_static", "trial": {"status": "verified", "exit_hp": 46}}],
                updated_oracle,
                corpus_root=corpus,
                fallback_roots=(),
            )[0]
            self.assertEqual(nf_eval["oracle_status"], "OPTIMAL_MATCH")

    def test_checked_in_oracle_skeleton_schema_and_hashes(self):
        self.assertTrue(DEFAULT_H5_ORACLE.is_file(), "datasets/h5_leaderboard_oracle.json missing")
        data = load_oracle_file(DEFAULT_H5_ORACLE)
        self.assertEqual(data["schema_version"], 1)
        self.assertGreaterEqual(len(data["towers"]), 11)
        for entry in data["towers"]:
            self.assertIn(entry["split"], ("calibration", "holdout"))
            self.assertTrue(entry["title"])
            self.assertRegex(entry["project_sha256"], r"^[0-9a-f]{64}$")
            self.assertTrue(entry["records"])
            for rec in entry["records"]:
                self.assertIn(rec["metric"], ("exit_hp", "non_hp"))

    def test_solver_kernels_have_zero_oracle_references(self):
        """Anti-cheating guard: solver and IR kernels must NEVER reference leaderboard oracle files."""
        protected_files = [
            PROJECT_ROOT / "mota" / "static_solver.py",
            PROJECT_ROOT / "mota" / "macro_skeleton.py",
            PROJECT_ROOT / "mota" / "staged_relay.py",
            PROJECT_ROOT / "mota" / "lns_polish.py",
            PROJECT_ROOT / "mota" / "s2_accel.py",
            PROJECT_ROOT / "mota" / "h5_spatial_tools.py",
            PROJECT_ROOT / "mota" / "h5_script_events.py",
            PROJECT_ROOT / "mota" / "ir.py",
            PROJECT_ROOT / "mota" / "rust_core.py",
            PROJECT_ROOT / "mota" / "fast_kernel.py",
        ]
        rust_src_dir = PROJECT_ROOT / "rust" / "mota_rs" / "src"
        self.assertTrue(rust_src_dir.is_dir())
        rs_files = sorted(rust_src_dir.glob("*.rs"))
        self.assertTrue(rs_files)
        protected_files.extend(rs_files)

        forbidden_tokens = ("h5_oracle", "h5_leaderboard_oracle")
        for fpath in protected_files:
            self.assertTrue(fpath.is_file(), f"Missing protected solver file: {fpath}")
            content = fpath.read_text(encoding="utf-8")
            for tok in forbidden_tokens:
                self.assertNotIn(
                    tok,
                    content,
                    f"Physical isolation violation: {fpath.relative_to(PROJECT_ROOT)} references {tok!r}",
                )

    def test_multi_ending_alignment_by_exit_floor_and_explicit_ending(self):
        """Multi-ending towers (e.g. h5mota_24 21F vs 24F) align to the matching ending record."""
        oracle = load_oracle_file(DEFAULT_H5_ORACLE)
        rows = evaluate_against_oracle(
            [
                {
                    "name": "h5mota_24",
                    "tier": "S2_mechanics",
                    "trial": {"status": "verified", "exit_hp": 361827, "exit_floor_id": "MT21"},
                },
                {
                    "name": "h5mota_24",
                    "tier": "S2_mechanics",
                    "trial": {"status": "verified", "exit_hp": 251957, "exit_floor_id": "MT24"},
                },
                {
                    "name": "h5mota_24",
                    "tier": "S2_mechanics",
                    "trial": {"status": "verified", "exit_hp": 251957, "ending": "24层结局（生命）"},
                },
            ],
            oracle,
        )
        self.assertEqual(rows[0]["oracle_status"], "OPTIMAL_MATCH")
        self.assertEqual(rows[0]["top1_score"], 361827)
        self.assertEqual(rows[0]["optimality_ratio"], 1.0)

        self.assertEqual(rows[1]["oracle_status"], "OPTIMAL_MATCH")
        self.assertEqual(rows[1]["top1_score"], 251957)
        self.assertEqual(rows[1]["optimality_ratio"], 1.0)

        self.assertEqual(rows[2]["oracle_status"], "OPTIMAL_MATCH")
        self.assertEqual(rows[2]["top1_score"], 251957)

    def test_stratified_splits_and_gap_report_split_summary(self):
        from mota.h5_oracle import assign_stratified_splits, render_oracle_gap_report, summarize_oracle_splits

        oracle_data = {
            "schema_version": 1,
            "towers": [
                {"corpus_key": "h5mota_24", "tower_id": "24", "title": "24层魔塔", "split": "calibration", "project_sha256": "a" * 64, "available_difficulties": [], "default_difficulty": "default", "difficulty_aliases": {}, "records": [{"difficulty": "default", "ending": "default", "metric": "exit_hp", "top1_score": 1000}]},
                {"corpus_key": "h5mota_new_s0_a", "tower_id": "new_s0_a", "title": "新S0甲", "split": "calibration", "project_sha256": "b" * 64, "available_difficulties": [], "default_difficulty": "default", "difficulty_aliases": {}, "records": [{"difficulty": "default", "ending": "default", "metric": "exit_hp", "top1_score": 100}]},
                {"corpus_key": "h5mota_new_s0_b", "tower_id": "new_s0_b", "title": "新S0乙", "split": "calibration", "project_sha256": "c" * 64, "available_difficulties": [], "default_difficulty": "default", "difficulty_aliases": {}, "records": [{"difficulty": "default", "ending": "default", "metric": "exit_hp", "top1_score": 200}]},
                {"corpus_key": "h5mota_new_s2_u1", "tower_id": "new_s2_u1", "title": "新S2未通1", "split": "calibration", "project_sha256": "d" * 64, "available_difficulties": [], "default_difficulty": "default", "difficulty_aliases": {}, "records": [{"difficulty": "default", "ending": "default", "metric": "exit_hp", "top1_score": 500}]},
                {"corpus_key": "h5mota_new_s2_u2", "tower_id": "new_s2_u2", "title": "新S2未通2", "split": "calibration", "project_sha256": "e" * 64, "available_difficulties": [], "default_difficulty": "default", "difficulty_aliases": {}, "records": [{"difficulty": "default", "ending": "default", "metric": "exit_hp", "top1_score": 600}]},
            ],
        }
        screen_records = [
            {"rel_path": "h5mota_24", "tier": "S1_classic_static", "project_sha256": "a" * 64, "trial": {"status": "verified", "exit_hp": 500, "lowest_hp": 10, "steps": 20}},
            {"rel_path": "h5mota_new_s0_a", "tier": "S0_pure_static", "project_sha256": "b" * 64, "trial": {"status": "verified", "exit_hp": 100, "lowest_hp": 10, "steps": 5}},
            {"rel_path": "h5mota_new_s0_b", "tier": "S0_pure_static", "project_sha256": "c" * 64, "trial": {"status": "verified", "exit_hp": 160, "lowest_hp": 20, "steps": 8}},
            {"rel_path": "h5mota_new_s2_u1", "tier": "S2_spatial_or_tool_static", "project_sha256": "d" * 64, "trial": {"status": "no_solution_within_budget", "seconds_budget": 15}},
            {"rel_path": "h5mota_new_s2_u2", "tier": "S2_spatial_or_tool_static", "project_sha256": "e" * 64, "trial": {"status": "no_solution_within_budget", "seconds_budget": 15}},
        ]
        assigns = assign_stratified_splits(oracle_data, screen_records)
        self.assertEqual(sorted(assigns.values()), ["calibration", "calibration", "holdout", "holdout"])
        by_key = {t["corpus_key"]: t["split"] for t in oracle_data["towers"]}
        self.assertEqual(by_key["h5mota_24"], "calibration")
        evals = evaluate_against_oracle(screen_records, oracle_data, corpus_root=None, fallback_roots=())
        md = render_oracle_gap_report(screen_records, evals, oracle_data)
        self.assertIn("`calibration`（校准集）", md)
        self.assertIn("`holdout`（留出盲测集）", md)
        self.assertIn("中位榜首达成率", md)
        self.assertIn("平均榜首达成率", md)
        stats = summarize_oracle_splits(list(zip(screen_records, evals)))
        self.assertEqual(stats["calibration"]["static_count"], 3)
        self.assertEqual(stats["holdout"]["static_count"], 2)
        self.assertEqual(stats["all"]["over_oracle_alerts"], 0)

    def test_discover_and_ingest_sandbox_isolation_offline(self):
        from mota.h5_oracle import discover_and_ingest_h5_corpus

        good_files = _sample_files(shop=False)
        bad_files = dict(_sample_files(shop=False))
        bad_files["data.js"] = bad_files["data.js"].replace("values: {", "flags: {enableHPMax: true}, values: {")

        def make_ssr(slug, title, metric_end, score):
            payload = {
                "tower": {"name": slug, "title": title},
                "record": [{"label": "", "endings": [{"name": metric_end, "norank": "0", "submissions": [{"score": score}]}]}],
            }
            return f'<script data-ssr="tower" type="application/json">{json.dumps(payload, ensure_ascii=False)}</script>'.encode("utf-8")

        def mock_opener(url, timeout):
            if "/backend/towers/list.php" in url:
                rows = [
                    {"name": "good1", "title": "静态好塔", "floors": 3, "win": 10, "createtime": 1700000000, "tags": ["转换塔"]},
                    {"name": "badflag", "title": "非标拒绝塔", "floors": 3, "win": 10, "createtime": 1700000000, "tags": ["转换塔"]},
                    {"name": "nonhponly", "title": "仅攻防榜塔", "floors": 3, "win": 10, "createtime": 1700000000, "tags": ["转换塔"]},
                ]
                return 200, json.dumps({"code": 0, "total": 3, "towers": rows}, ensure_ascii=False).encode("utf-8")
            if "/games/good1/project/" in url:
                rel = url.split("/project/", 1)[1]
                return (200, good_files[rel].encode("utf-8")) if rel in good_files else (404, b"")
            if "/games/badflag/project/" in url:
                rel = url.split("/project/", 1)[1]
                return (200, bad_files[rel].encode("utf-8")) if rel in bad_files else (404, b"")
            if "/games/nonhponly/project/" in url:
                rel = url.split("/project/", 1)[1]
                return (200, good_files[rel].encode("utf-8")) if rel in good_files else (404, b"")
            if "name=good1" in url:
                return 200, make_ssr("good1", "静态好塔", "通关", 46)
            if "name=nonhponly" in url:
                return 200, make_ssr("nonhponly", "仅攻防榜塔", "最高攻防和", 999)
            return 404, b""

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            staging = root / "_staging"
            corpus = root / "corpus"
            corpus.mkdir()
            oracle_p = root / "oracle.json"
            log_p = root / "discovery_log.json"
            res = discover_and_ingest_h5_corpus(
                target_new=2,
                max_candidates=10,
                delay=0.0,
                staging_root=staging,
                corpus_root=corpus,
                oracle_path=oracle_p,
                fallback_roots=(),
                log_out=log_p,
                append_log=False,
                cleanup_staging=True,
                queries=({"label": "q", "sections": (1,), "sortmode": "new", "tags": (), "title": "", "pages": (1,)},),
                opener=mock_opener,
            )
            self.assertFalse(staging.exists())
            self.assertEqual(res["summary"]["accepted_count"], 1)
            self.assertEqual([d.name for d in corpus.iterdir()], ["h5mota_good1"])
            self.assertTrue(log_p.is_file())

    def test_archive_hall_of_fame_html_gating_and_monotonic_overwrite(self):
        from mota.h5_oracle import archive_hall_of_fame_html
        from mota.ir import EventIR, IRState, StaticTowerIR
        from mota.static_solver import solve_tower

        tower = StaticTowerIR(
            name="荣誉室测试塔",
            cells={(1, 0, 0), (1, 1, 0), (1, 2, 0)},
            portals={},
            events=[
                EventIR(id=1, at=(1, 1, 0), kind="hp", value=20, name="红血瓶"),
                EventIR(id=2, at=(1, 2, 0), kind="goal", value=None, name="终点"),
            ],
            initial=IRState(at=(1, 0, 0), hp=100, attack=10, defense=5, ward=0, xp=0, rank=0, keys=(0, 0, 0, 0), done=0),
            boss_at=(1, 2, 0),
            exit_at=(1, 2, 0),
            objective="reach_goal",
        )
        sol, _ = solve_tower(tower, seconds=3)
        self.assertIsNotNone(sol)
        records = tower.unpack_route(sol)

        with tempfile.TemporaryDirectory() as tmp:
            hof_dir = Path(tmp) / "hall_of_fame_routes"
            mile_dir = Path(tmp) / "milestone_routes"
            # 1. Rejected when native JS fails or lacks winTriggered
            r_fail = archive_hall_of_fame_html(
                tower,
                records,
                corpus_key="h5mota_test_hof",
                oracle_info={"oracle_status": "OPTIMAL_MATCH", "top1_score": 120, "optimality_ratio": 1.0},
                native_js_result={"ok": False, "winTriggered": False},
                out_dir=hof_dir,
            )
            self.assertFalse(r_fail["archived"])
            self.assertEqual(r_fail["status"], "native_js_failed")

            r_nowin = archive_hall_of_fame_html(
                tower,
                records,
                corpus_key="h5mota_test_hof",
                oracle_info={"oracle_status": "OPTIMAL_MATCH", "top1_score": 120, "optimality_ratio": 1.0},
                native_js_result={"ok": True, "winTriggered": False, "stepsExecuted": len(records)},
                out_dir=hof_dir,
            )
            self.assertFalse(r_nowin["archived"])
            self.assertEqual(r_nowin["status"], "native_js_no_win_trigger")

            # 2. Rejected when SUBOPTIMAL_GAP (even 98.0% near-MAX or former milestone tower keys, even with force=True)
            for ckey, ratio, force_flag in (
                ("h5mota_point_practice", 0.98, False),
                ("h5mota_24", 0.076, False),
                ("h5mota_test_hof", 0.99, True),
            ):
                r_low = archive_hall_of_fame_html(
                    tower,
                    records,
                    corpus_key=ckey,
                    oracle_info={"oracle_status": "SUBOPTIMAL_GAP", "top1_score": 122, "optimality_ratio": ratio},
                    native_js_result={"ok": True, "winTriggered": True, "stepsExecuted": len(records)},
                    out_dir=hof_dir,
                    min_ratio=0.95,
                    force=force_flag,
                )
                self.assertFalse(r_low["archived"])
                self.assertEqual(r_low["status"], "below_hof_threshold")
            self.assertFalse(hof_dir.exists())

            # 3. Explicit milestone slice (partial prefix) or first-clear non-MAX route is diverted to milestone_routes/
            r_slice = archive_hall_of_fame_html(
                tower,
                records[:1],
                corpus_key="h5mota_51",
                milestone="MT10",
                oracle_info={"oracle_status": "OPTIMAL_MATCH", "top1_score": 120, "optimality_ratio": 1.0},
                native_js_result={"ok": True, "winTriggered": False, "stepsExecuted": 1},
                out_dir=hof_dir,
            )
            self.assertTrue(r_slice["archived"])
            self.assertEqual(r_slice["archive_bucket"], "milestone")
            self.assertEqual(r_slice["oracle_status"], "MILESTONE")
            self.assertEqual(Path(r_slice["html_path"]).parent, mile_dir)
            self.assertFalse(hof_dir.exists())

            r_first_clear = archive_hall_of_fame_html(
                tower,
                records,
                corpus_key="h5mota_point_practice",
                oracle_info={"oracle_status": "SUBOPTIMAL_GAP", "top1_score": 125, "optimality_ratio": 0.96},
                native_js_result={"ok": True, "winTriggered": True, "stepsExecuted": len(records)},
                out_dir=hof_dir,
                allow_milestone=True,
            )
            self.assertTrue(r_first_clear["archived"])
            self.assertEqual(r_first_clear["archive_bucket"], "milestone")
            self.assertEqual(Path(r_first_clear["html_path"]).parent, mile_dir)
            self.assertFalse(hof_dir.exists())
            mile_idx = json.loads((mile_dir / "INDEX.json").read_text(encoding="utf-8"))
            self.assertEqual(mile_idx["count"], 2)

            # 4. Strict 100% MAX OPTIMAL_MATCH full-tower dual-verified route enters hall_of_fame_routes/
            r_ok = archive_hall_of_fame_html(
                tower,
                records,
                corpus_key="h5mota_test_hof",
                oracle_info={"oracle_status": "OPTIMAL_MATCH", "top1_score": 120, "optimality_ratio": 1.0},
                native_js_result={"ok": True, "winTriggered": True, "stepsExecuted": len(records)},
                out_dir=hof_dir,
            )
            self.assertTrue(r_ok["archived"])
            self.assertEqual(r_ok["status"], "archived")
            self.assertEqual(r_ok["archive_bucket"], "hall_of_fame")
            self.assertEqual(Path(r_ok["html_path"]).parent, hof_dir)
            self.assertTrue(Path(r_ok["html_path"]).is_file())
            self.assertTrue(Path(r_ok["meta_path"]).is_file())
            self.assertTrue((hof_dir / "INDEX.json").is_file())
            hof_idx = json.loads((hof_dir / "INDEX.json").read_text(encoding="utf-8"))
            self.assertEqual(hof_idx["count"], 1)
            html_txt = Path(r_ok["html_path"]).read_text(encoding="utf-8")
            self.assertIn("荣誉室测试塔", html_txt)
            self.assertIn('id="route-data"', html_txt)

            # 5. Monotonic gate: identical or worse score does not overwrite
            r_keep = archive_hall_of_fame_html(
                tower,
                records,
                corpus_key="h5mota_test_hof",
                oracle_info={"oracle_status": "OPTIMAL_MATCH", "top1_score": 120, "optimality_ratio": 1.0},
                native_js_result={"ok": True, "winTriggered": True, "stepsExecuted": len(records)},
                out_dir=hof_dir,
            )
            self.assertFalse(r_keep["archived"])
            self.assertEqual(r_keep["status"], "kept_existing")

    def test_h5mota_scan_reports_shops_count_and_spatial_tool_tags(self):
        from mota.adapters.h5mota import screen_h5mota_project

        files = dict(_sample_files(shop=True))
        # Add a pickaxe spatial tool to items.js and MT1.js
        files["items.js"] = (
            "var items_t = {\n"
            "  yellowKey: {cls: 'tools', name: '黄钥匙'},\n"
            "  pickaxe: {\n"
            "    cls: 'tools', name: '破墙镐',\n"
            "    canUseItemEffect: 'var block = core.getBlock(core.nextX(), core.nextY()); return block && block.event.canBreak;',\n"
            "    useItemEffect: 'var block = core.getBlock(core.nextX(), core.nextY()); if (block && block.event.canBreak) core.removeBlock(core.nextX(), core.nextY());'\n"
            "  }\n"
            "};\n"
        )
        files["maps.js"] = files["maps.js"].replace(
            "201: {cls: 'enemys', id: 'slime'},",
            "1: {cls: 'terrains', id: 'yellowWall', canPass: false, canBreak: true}, 35: {cls: 'items', id: 'pickaxe'}, 201: {cls: 'enemys', id: 'slime'},",
        )
        files["floors/F1.js"] = (
            "main.floors.F1 = {\n"
            "  floorId: 'F1', width: 4, height: 2,\n"
            "  map: [[0, 35, 1, 201], [0, 101, 1, 0]],\n"
            "  events: {'1,1': [{type: 'choices', choices: [{text: '加攻', need: 'status:money >= 5', "
            "action: [{type: 'setValue', name: 'status:money', operator: '-=', value: '5'}, "
            "{type: 'setValue', name: 'status:atk', operator: '+=', value: '3'}]}]}]},\n"
            "  afterBattle: {'3,0': ['通关', {type: 'win'}]}\n"
            "};"
        )
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp) / "project"
            _write_sample_tree(pdir, files)
            rep = screen_h5mota_project(tmp)
            self.assertEqual(rep["shops_count"], 1)
            self.assertEqual(rep["tier"], "S2_spatial_or_tool_static")
            self.assertTrue(any(r.startswith("spatialTools=") for r in rep["reasons"]))


if __name__ == "__main__":
    unittest.main()

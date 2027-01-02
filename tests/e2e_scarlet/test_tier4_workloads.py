"""Tier 4: Real-World End-to-End Application Workloads & Compliance (10 workloads).

Exercises full Challenge Mode (C1..C6), Story Mode progression (M08/M21/M34/M43),
Python-vs-Rust comparative benchmarking, live Companion HTTP workflows, strict
repository isolation/hygiene compliance, and README Milestone completeness.
"""
from __future__ import annotations

import ast
import json
import re

from tests.e2e_scarlet.conftest import (
    REPO_ROOT,
    STORY_PLAN_REQUIRED_KEYS,
    assert_awakening_mastered,
    assert_no_illegal_bp_action,
    extract_budget_total_spent,
    extract_equip_id,
    extract_item_id,
    extract_step_kind,
    extract_story_plan_dict,
    http_json_request,
    is_combat_action_type,
    load_level_by_id,
    make_challenge_snapshot,
    make_save_dict,
    make_story_snapshot,
    validate_compare_python_vs_rust_rows,
    write_encrypted_save,
)


class TestTier4RealWorldWorkloads:
    def test_01_full_c1_relic_challenge_python_workload(self):
        from scarlet.challenge_solver import solve_challenge_python

        res = solve_challenge_python(
            "C1_Relic", beam_width=48, max_steps=1200, time_budget_s=10.0
        )
        assert res.map_id == "C1_Relic"
        assert res.backend == "python"
        assert res.replay_valid is True
        assert res.remaining_hp > 0
        assert all(int(v) >= 0 for v in res.remaining_keys.values())
        assert res.total_remaining_keys == sum(int(v) for v in res.remaining_keys.values())
        assert res.victory is True or res.exp_monsters_killed > 57
        assert res.pruned_late_ability_doors >= 0
        for act in res.actions:
            assert_no_illegal_bp_action(act)
            assert "level_up" not in extract_step_kind(act)

    def test_02_full_c1_relic_challenge_rust_workload(self):
        from scarlet.challenge_solver import solve_challenge_rust

        res = solve_challenge_rust(
            "C1_Relic", beam_width=256, max_steps=1200, time_budget_s=10.0
        )
        assert res.map_id == "C1_Relic"
        assert res.backend == "rust"
        assert res.replay_valid is True
        assert res.states_expanded > 0
        assert res.max_depth > 0
        assert res.remaining_hp > 0
        assert all(int(v) >= 0 for v in res.remaining_keys.values())
        assert res.victory is True or res.exp_monsters_killed > 57
        for act in res.actions:
            assert_no_illegal_bp_action(act)
            assert "level_up" not in extract_step_kind(act)

    def test_03_c2_temple_and_c3_alchemist_tower_challenge_workloads(self, scarlet_db):
        from scarlet.challenge_solver import solve_challenge
        from scarlet.key_planner import get_map_key_exchange_policy
        from scarlet.live_save import align_snapshot_to_database
        from scarlet.route_advisor import plan_live_routes

        # C3_AlchemistTower default start (AlchemistTower-00 (15, 19)) is sealed behind
        # 3Y foyer doors and script-controlled undeplete_roadblocks (check_item_id=0);
        # use the first playable tower floor (AlchemistTower-00/move2 landing) for live routes.
        for map_id, live_overrides in (
            ("C2_Temple", {}),
            (
                "C3_AlchemistTower",
                {"override_room": "AlchemistTower-01", "override_pos": (12, 1)},
            ),
        ):
            policy = get_map_key_exchange_policy(map_id, scarlet_db)
            assert policy.allows_arbitrary_exchange is False
            assert policy.rules == []

            snap = make_challenge_snapshot(scarlet_db, map_id, **live_overrides)
            residual = align_snapshot_to_database(snap, scarlet_db)
            bundle = plan_live_routes(
                residual, scarlet_db, top_routes=3, horizon_steps=4, time_budget_ms=400.0
            )
            assert len(bundle.routes) >= 1
            for r in bundle.routes:
                assert r.replay_valid is True

            res = solve_challenge(
                map_id, backend="auto", beam_width=32, max_steps=150, time_budget_s=3.0
            )
            assert res.map_id == map_id
            assert res.replay_valid is True
            assert res.remaining_hp > 0
            assert all(int(v) >= 0 for v in res.remaining_keys.values())

    def test_04_c4_clocktower_and_c5_trials5_challenge_workloads(self, scarlet_db):
        from scarlet.challenge_solver import solve_challenge
        from scarlet.key_planner import get_map_key_exchange_policy

        pol_c4 = get_map_key_exchange_policy("C4_Clocktower", scarlet_db)
        assert pol_c4.allows_arbitrary_exchange is True
        assert pol_c4.npc_room == "Clocktower-08"

        pol_c5 = get_map_key_exchange_policy("C5_Trials5", scarlet_db)
        assert pol_c5.allows_arbitrary_exchange is False
        assert pol_c5.rules == []

        for map_id, expected_start_hp in (("C4_Clocktower", 11742), ("C5_Trials5", 26730)):
            snap = make_challenge_snapshot(scarlet_db, map_id)
            assert snap.stats["hp"] == expected_start_hp
            assert snap.stats["hp"] > snap.stats["max_hp"]

            res = solve_challenge(
                map_id, backend="auto", beam_width=32, max_steps=150, time_budget_s=3.0
            )
            assert res.map_id == map_id
            assert res.replay_valid is True
            assert res.remaining_hp > 0

    def test_05_c6_juggernaut_challenge_workload(self, scarlet_db):
        from scarlet.challenge_solver import solve_challenge
        from scarlet.key_planner import get_map_key_exchange_policy
        from scarlet.live_save import align_snapshot_to_database
        from scarlet.route_advisor import plan_live_routes
        from scarlet.universal_rules import is_allied_unit

        pol = get_map_key_exchange_policy("C6_Juggernaut", scarlet_db)
        assert pol.allows_arbitrary_exchange is True
        assert pol.npc_room == "Juggernaut-03"

        snap = make_challenge_snapshot(scarlet_db, "C6_Juggernaut")
        assert snap.stats["hp"] == 37141 and snap.stats["max_hp"] == 27900
        assert snap.keys["yellow"] == 3 and snap.keys["blue"] == 1

        c6 = load_level_by_id(scarlet_db, "C6_Juggernaut")
        allies = [
            m
            for r in c6["rooms"].values()
            for m in r.get("monsters", [])
            if is_allied_unit(list((m.get("skills") or {}).keys()))
        ]
        assert len(allies) == 83
        ally_names = {m["name"] for m in allies}

        # Run live route planner in Juggernaut-03 (16, 1) (7 allies incl. adjacent friend13 + 5 enemies)
        snap_j03 = make_challenge_snapshot(
            scarlet_db,
            "C6_Juggernaut",
            override_room="Juggernaut-03",
            override_pos=(16, 1),
        )
        bundle = plan_live_routes(
            align_snapshot_to_database(snap_j03, scarlet_db),
            scarlet_db,
            top_routes=4,
            horizon_steps=6,
            time_budget_ms=400.0,
        )
        assert len(bundle.routes) >= 1
        for route in bundle.routes:
            assert route.replay_valid is True
            for step in route.steps:
                if is_combat_action_type(step.action_type):
                    for nm in ally_names:
                        assert nm not in step.title

        res = solve_challenge(
            "C6_Juggernaut", backend="auto", beam_width=32, max_steps=150, time_budget_s=3.0
        )
        assert res.replay_valid is True
        assert res.remaining_hp > 0

    def test_06_story_mode_full_progression_m08_m21_m34_m43_workload(self, scarlet_db):
        from scarlet.story_planner import plan_story_loadout_and_points

        equips = scarlet_db.get_codex("equips")["entries"]
        items_codex = scarlet_db.get_codex("items")["entries"]
        chapters = [
            ("M08_Trials1", 3, 2500, 6, "5", ["59"], [5, 59, 63]),
            ("M21_Clocktower", 13, 18000, 26, "8", ["59", "66"], [8, 9, 59, 69, 66, 85, 89, 96]),
            ("M34_Juggernaut", 18, 45000, 48, "10", ["69", "89"], [10, 11, 69, 83, 89, 94, 96, 127]),
            ("M43_Bloodtower", 22, 80000, 65, "15", ["89", "106"], [12, 15, 23, 69, 89, 106, 121, 137]),
        ]

        for map_id, lv, gold, tpts, weapon, accs, pool in chapters:
            snap = make_story_snapshot(
                scarlet_db,
                map_id,
                level=lv,
                gold=gold,
                talent_point=tpts,
                max_talent_point=tpts,
                weapon=weapon,
                accessories=accs,
                equip_pool=pool,
            )
            plan = plan_story_loadout_and_points(
                snap, map_id, scarlet_db, sell_refund_ratio=0.50, budget_gold=gold
            )
            as_dict = plan.to_dict()
            json.dumps(as_dict, ensure_ascii=False)
            for key in STORY_PLAN_REQUIRED_KEYS:
                assert key in as_dict

            # Unique-category & accessory-slot constraints
            assert len(plan.recommended_accessories) <= 4
            seen_unique: set[int] = set()
            legendaries = 0
            w_id = extract_equip_id(plan.recommended_weapon, default=-1)
            if w_id > 0:
                if equips[str(w_id)]["equipLevel"] == 5:
                    legendaries += 1
            for acc in plan.recommended_accessories:
                entry = equips[str(extract_equip_id(acc))]
                for lbl in entry.get("equipLabel", []):
                    if lbl in {7, 11, 12, 13, 14}:
                        assert lbl not in seen_unique
                        seen_unique.add(lbl)
                if entry["equipLevel"] == 5:
                    legendaries += 1
            assert legendaries <= 1

            # Food buffs exclude item 62
            for fb in plan.food_buffs:
                assert extract_item_id(fb) != 62

            # Zero gold overspend (cross-checked against actual craft/seed/food sums)
            effective_spent, sell_refund, _ = extract_budget_total_spent(plan, items_codex)
            assert effective_spent <= gold + sell_refund

            # M43_Bloodtower (凡庸之恶) must master an Awakening talent (精通, Lv2 / >=10 pts)
            if map_id == "M43_Bloodtower":
                assert_awakening_mastered(plan.talent_allocations)

    def test_07_python_vs_rust_comparative_benchmark_and_report_workload(self):
        from scarlet.challenge_solver import compare_python_vs_rust

        rows = compare_python_vs_rust(
            ["C1_Relic", "C2_Temple"], beam_width=32, max_steps=200, time_budget_s=4.0
        )
        validate_compare_python_vs_rust_rows(rows, ["C1_Relic", "C2_Temple"])

        report_path = REPO_ROOT / "docs" / "scarlet" / "PYTHON_VS_RUST_BENCHMARK.md"
        assert report_path.is_file(), f"Missing benchmark report at {report_path}"
        content = report_path.read_text(encoding="utf-8")
        assert len(content) >= 200
        assert "C1_Relic" in content
        assert "Rust" in content and "Python" in content
        assert re.search(r"\d+", content) is not None

    def test_08_full_companion_http_e2e_workflow(self, companion_server):
        save_dict = make_save_dict(
            room_id="Juggernaut-00",
            pos=(20, 13),
            challenge_mode=False,
            mission_id=34,
            level=18,
            hp=30000,
            max_hp=30000,
            atk=280,
            defense=280,
            mdef=820,
            spd=105,
            gold=35000,
            hp_pool=1000,
            talent_point=45,
            max_talent_point=55,
            equip={"weapon": "10", "jewery_1": "69", "jewery_2": "89"},
            equip_pool={"10": 1, "11": 1, "69": 1, "83": 1, "89": 1, "96": 1, "127": 1},
            formulas=[38, 45, 70, 71],
            items={"1": 3, "2": 1, "10": 1, "89": 1, "96": 1},
        )
        write_encrypted_save(
            companion_server["userdata_dir"] / "autoSave1.save",
            save_dict,
            passphrase=companion_server["passphrase"],
        )

        base = companion_server["base_url"]
        st_h, health = http_json_request(f"{base}/health")
        assert st_h == 200 and health.get("ok") is True and health.get("live_save_enabled") is True

        st_a, advice_resp = http_json_request(f"{base}/api/scarlet/live_advice")
        assert st_a == 200 and advice_resp.get("status") == "OK"
        assert advice_resp["advice"]["next_level"].get("settled_after_campaign") is True

        st_r, routes_resp = http_json_request(f"{base}/api/scarlet/routes")
        assert st_r == 200 and routes_resp.get("status") == "OK"
        assert isinstance(routes_resp.get("route_plans"), dict)

        st_g, get_plan = http_json_request(f"{base}/api/scarlet/story_plan")
        assert st_g == 200
        g_plan = extract_story_plan_dict(get_plan)
        for key in STORY_PLAN_REQUIRED_KEYS:
            assert key in g_plan

        st_p, post_plan = http_json_request(
            f"{base}/api/scarlet/story_plan",
            method="POST",
            payload={"target_map_id": "M34_Juggernaut", "sell_refund_ratio": 0.50},
        )
        assert st_p == 200
        p_plan = extract_story_plan_dict(post_plan)
        for key in STORY_PLAN_REQUIRED_KEYS:
            assert key in p_plan
        assert len(p_plan["recommended_accessories"]) <= 4

    def test_09_repository_isolation_hygiene_and_non_overwriting_compliance_workload(
        self,
    ):
        forbidden_pkg = "mota"

        # 1. Zero mota imports in scarlet/ and tests/e2e_scarlet/
        for root in (REPO_ROOT / "scarlet", REPO_ROOT / "tests" / "e2e_scarlet"):
            for py_file in sorted(root.rglob("*.py")):
                tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            assert not (
                                alias.name == forbidden_pkg
                                or alias.name.startswith(f"{forbidden_pkg}.")
                            ), f"Forbidden import {alias.name} in {py_file}"
                    elif isinstance(node, ast.ImportFrom):
                        mod = node.module or ""
                        assert not (
                            mod == forbidden_pkg or mod.startswith(f"{forbidden_pkg}.")
                        ), f"Forbidden from-import {mod} in {py_file}"

        # 2. Zero mota_rs / mota dependencies in rust/scarlet_rs/src/ and Cargo.toml
        rust_dir = REPO_ROOT / "rust" / "scarlet_rs"
        if rust_dir.is_dir():
            for rs_file in list(rust_dir.rglob("*.rs")) + [rust_dir / "Cargo.toml"]:
                if rs_file.is_file():
                    text = rs_file.read_text(encoding="utf-8")
                    assert "mota_rs" not in text, f"Forbidden mota_rs reference in {rs_file}"

        # 3. Zero forbidden commercial binaries or .save files in Scarlet directories
        forbidden_exts = {".exe", ".pck", ".save"}
        for d in (
            REPO_ROOT / "scarlet",
            REPO_ROOT / "datasets" / "scarlet",
            REPO_ROOT / "tests" / "e2e_scarlet",
            REPO_ROOT / "docs" / "scarlet",
        ):
            if d.is_dir():
                for path in d.rglob("*"):
                    if path.is_file():
                        assert path.suffix.lower() not in forbidden_exts, (
                            f"Forbidden artifact {path} found in repository"
                        )

        # 4. Legacy Python solvers preserved intact
        for legacy in (
            REPO_ROOT / "scarlet" / "cradle_full_solver.py",
            REPO_ROOT / "scarlet" / "route_advisor.py",
            REPO_ROOT / "scarlet" / "solver.py",
        ):
            assert legacy.is_file(), f"Legacy Python solver missing: {legacy}"

    def test_10_readme_milestones_and_documentation_completeness_workload(self):
        readme = REPO_ROOT / "README.md"
        assert readme.is_file()
        text = readme.read_text(encoding="utf-8")

        # Must document completed Scarlet milestones & core mechanics
        assert "Scarlet" in text or "绯红" in text
        assert ("战役结束" in text) or ("post-campaign" in text.lower()) or ("不实时升级" in text) or ("零局内升级" in text)
        assert ("能力门" in text) or ("咸门" in text) or ("key_planner" in text)
        assert ("剧情模式" in text) or ("story_planner" in text) or ("出装" in text)
        assert ("Rust" in text) and ("Python" in text)
        # Must document clear next-stage Milestones
        assert ("Milestone" in text) or ("MILESTONE" in text) or ("里程碑" in text)
        assert ("下一阶段" in text) or ("Next" in text) or ("Roadmap" in text) or ("待完成" in text)

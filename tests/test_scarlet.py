"""Tests for the isolated Chronicle of Scarlet context-gated companion & exact solver package."""
import json
from pathlib import Path
import threading
import time
from urllib.request import Request, urlopen

import pytest

from scarlet.companion import build_toy_reference_world, make_scarlet_server, plan_with_context_gate
from scarlet.context import (
    TARGET_EXECUTABLE,
    ContextTracker,
    FrameCues,
    ProcessObservation,
    parse_log_line,
    parse_tasklist,
)
from scarlet.domain import (
    AuxGauge,
    FixedLoadout,
    MapSkillSpec,
    ScarletAction,
    StatTriple,
    WorldSpec,
)
from scarlet.rules import ToyReferenceRuleSet, UnverifiedScarletRuleSet
from scarlet.solver import (
    apply_state_overrides,
    load_hud_observations,
    oracle_enumerate,
    replay_actions,
    solve_exact,
    validate_hud_observation,
)
from scarlet.userdata import load_scarlet_userdata_summary, parse_godot_cfg


# ---------------------------------------------------------------------------
# 1. Four-axis ContextTracker & solver gating tests (C01-C14)
# ---------------------------------------------------------------------------

def test_context_tracker_full_gate_suite():
    t = ContextTracker()
    # C01 offline
    assert t.snapshot(0)["process_status"] == "NOT_RUNNING"

    # C02 wrong executable
    t.observe_process(ProcessObservation(True, "unrelated.exe", 77, "a", True, True))
    assert t.snapshot(0)["process_status"] == "NOT_MATCHED"

    # C03 tower-looking frame is only a candidate, never proves activity
    proc = ProcessObservation(True, TARGET_EXECUTABLE, 100, "session-1", True, True)
    t.observe_process(proc)
    assert t.observe_frame(FrameCues(100, exploration_hud=True, puzzle_map_cues=True))
    s = t.snapshot(100)
    assert s["activity"] == "UNKNOWN"
    assert "TOWER_SOLVING" in s["activity_candidates"]
    assert not s["solver_allowed"]

    # C04 base-cap panel does not prove inter-battle exploration
    t.observe_frame(FrameCues(200, base_cap_panel=True))
    s = t.snapshot(200)
    assert s["activity"] == "UNKNOWN"
    assert "INTER_BATTLE_EXPLORATION" in s["activity_candidates"]

    # C05 story gate blocks solver
    t.observe_frame(FrameCues(300, base_cap_panel=True, story_gate=True))
    s = t.snapshot(300)
    assert s["presentation"] == "STORY_GATE"
    assert s["activity"] == "STORY"
    assert not s["solver_allowed"]

    # C06 mission_id and region reload log hints do not become current ground truth
    t.ingest_log('参数对象:{ "mission_id": 34, "firstmission": true }', 350)
    s = t.snapshot(350)
    assert s["mission_id"] is None
    assert s["last_mission_parameter_hint"]["mission_id"] == 34
    t.ingest_log("Example-1已被卸载，正在重新加载Example-1false", 355)
    s = t.snapshot(355)
    assert s["current_region_id"] is None

    # C07 verified context + complete state + verified rules unlocks solver
    t.observe_frame(
        FrameCues(
            400,
            exploration_hud=True,
            verification_source="user_verified",
            verified_activity="TOWER_SOLVING",
            verified_chapter="user_verified_chapter",
            verified_story_checkpoint="user_verified_checkpoint",
            verified_region_id="user_verified_region",
        )
    )
    s = t.snapshot(400, world_state_complete=True, rule_model_verified=True)
    assert s["solver_allowed"]
    assert s["chapter_id"] == "user_verified_chapter"
    assert s["current_region_id"] == "user_verified_region"
    assert not t.snapshot(400, world_state_complete=False, rule_model_verified=True)["solver_allowed"]
    assert not t.snapshot(400, world_state_complete=True, rule_model_verified=False)["solver_allowed"]

    # C08 save load resets epoch and invalidates prior frames/anchors/mission hints
    prev_epoch = t.epoch
    t.ingest_log("Load at 181", 450)
    assert t.epoch == prev_epoch + 1
    s = t.snapshot(450, world_state_complete=True, rule_model_verified=True)
    assert s["chapter_id"] is None
    assert s["last_verified_anchor"] is None
    assert s["last_mission_parameter_hint"] is None
    assert not s["solver_allowed"]

    # C09 combat surface blocks solver
    t.observe_frame(FrameCues(500, exploration_hud=True, combat_ui=True))
    s = t.snapshot(500)
    assert s["activity"] == "COMBAT"
    assert not s["solver_allowed"]

    # C10 conflicting modal cues abstain
    t.observe_frame(FrameCues(510, dialogue_ui=True, combat_ui=True))
    assert t.snapshot(510)["presentation"] == "CONFLICT_UNKNOWN"

    # C11 explicit inter-battle state + stale TTL expiration
    t.observe_frame(
        FrameCues(
            520,
            exploration_hud=True,
            verification_source="user_verified",
            verified_activity="INTER_BATTLE_EXPLORATION",
        )
    )
    s = t.snapshot(520)
    assert s["activity"] == "INTER_BATTLE_EXPLORATION"
    assert not s["solver_allowed"]
    stale = t.snapshot(3000)
    assert stale["activity"] == "UNKNOWN"
    assert not stale["fresh_frame"]

    # C12 same PID with new session token resets epoch
    t.observe_process(ProcessObservation(True, TARGET_EXECUTABLE, 100, "session-2", True, True))
    s = t.snapshot(520)
    assert s["last_verified_anchor"] is None
    assert s["activity"] == "UNKNOWN"

    # C13 unverified window clears frame
    t.observe_frame(FrameCues(530, exploration_hud=True))
    t.observe_process(ProcessObservation(True, TARGET_EXECUTABLE, 100, "session-2", False, False))
    s = t.snapshot(530)
    assert s["process_status"] == "RUNNING_WINDOW_UNMATCHED"
    assert not s["fresh_frame"]

    # C14 log whitelist & Windows tasklist parser
    assert parse_log_line("private unrelated user information") is None
    parsed = parse_tasklist(
        '"ChronicleOfScarlet.exe","123","Console","1","123 K"\n"other.exe","2","Console","1","1 K"'
    )
    assert parsed == [{"image_name": TARGET_EXECUTABLE, "pid": 123, "window_verified": False}]


# ---------------------------------------------------------------------------
# 2. Exact solver, oracle differential check, replay & atomic overlap (T01-T07)
# ---------------------------------------------------------------------------

def test_toy_v1_exact_planner_and_oracle_parity():
    world = build_toy_reference_world()
    rules = ToyReferenceRuleSet()

    # T01 min_hp_then_steps
    res_hp = solve_exact(world, rules, objective="min_hp_then_steps")
    assert res_hp.status == "OPTIMAL"
    assert res_hp.optimal_proven is True
    assert res_hp.replay_valid is True
    assert res_hp.path == ("S", "J", "K", "J", "G", "X")
    assert res_hp.cumulative_cost == (2, 5)
    assert res_hp.final_state.hp.current == 8
    assert res_hp.final_state.key_a == 0
    assert set(res_hp.final_state.consumed_event_ids()) == {"key_cache", "door_a", "guard_small"}

    all_sols = oracle_enumerate(world, rules)
    opt_hp = min(all_sols, key=lambda r: (r[0], r[1]))
    assert res_hp.cumulative_cost == opt_hp[:2]

    # T02 min_steps_then_hp
    res_steps = solve_exact(world, rules, objective="min_steps_then_hp")
    assert res_steps.status == "OPTIMAL"
    assert res_steps.path == ("S", "J", "H", "X")
    assert res_steps.cumulative_cost == (7, 3)
    assert res_steps.final_state.hp.current == 3
    assert res_steps.final_state.consumed_event_ids() == ["guard_large"]
    opt_steps = min(all_sols, key=lambda r: (r[1], r[0]))
    assert res_steps.cumulative_cost == opt_steps[:2]

    # T03 no key -> BLOCKED with zero side effects
    ok, state_j, _, _ = replay_actions(world, world.initial_state, [ScarletAction("move", "J")], rules)
    assert ok
    blocked = rules.step(world, state_j, ScarletAction("move", "G"))
    assert blocked.status == "BLOCKED"
    assert blocked.next_state == state_j
    assert blocked.cost == (0, 0)

    # T04 pickup once
    ok, state_k2, cost_k2, _ = replay_actions(
        world,
        world.initial_state,
        [ScarletAction("move", v) for v in ("J", "K", "J", "K")],
        rules,
    )
    assert ok
    assert state_k2.hp.current == 10
    assert state_k2.key_a == 1
    assert cost_k2 == (0, 4)
    assert state_k2.consumed_event_ids() == ["key_cache"]

    # T05 atomic overlap rollback: door_a succeeds but guard_small kills -> whole move rolls back
    s_atomic = apply_state_overrides(
        world.initial_state,
        {"location": {"region_id": "original_labyrinth", "vertex_id": "J"}, "hp": {"current": 2}, "resources": {"key_a": 1}},
    )
    res_atomic = rules.step(world, s_atomic, ScarletAction("move", "G"))
    assert res_atomic.status == "BLOCKED"
    assert res_atomic.next_state == s_atomic
    assert res_atomic.next_state.key_a == 1
    assert "door_a" not in res_atomic.next_state.consumed_event_ids()
    assert "guard_small" not in res_atomic.next_state.consumed_event_ids()

    # T06 unlisted edge
    res_edge = rules.step(world, world.initial_state, ScarletAction("move", "X"))
    assert res_edge.status == "BLOCKED"
    assert res_edge.next_state == world.initial_state

    # T07 unreachable -> NO_PATH
    s_low = apply_state_overrides(world.initial_state, {"hp": {"current": 2}})
    res_no = solve_exact(world, rules, initial_state=s_low, objective="min_hp_then_steps")
    assert res_no.status == "NO_PATH"
    assert oracle_enumerate(world, rules, initial_state=s_low) == []


# ---------------------------------------------------------------------------
# 3. Unverified ruleset honesty, 3-tier stats & fixed loadout
# ---------------------------------------------------------------------------

def test_unverified_ruleset_never_fabricates_optimal_solution():
    world = build_toy_reference_world()
    rules = UnverifiedScarletRuleSet()
    assert rules.verified is False
    assert rules.preview_battle(world.initial_state, {"name": "slime"})["status"] == "UNKNOWN"

    res = solve_exact(world, rules, objective="min_hp_then_steps")
    assert res.status == "INCOMPLETE"
    assert res.optimal_proven is False
    assert res.unknown_branch_count > 0


def test_three_tier_stats_and_fixed_loadout_constraints():
    # Effective can exceed base_cap (slot 170: ATK 640 > 450) or fall below base (slot 130: DEF 147 < 173)
    atk = StatTriple(effective=640, base=287, base_cap=450)
    dfn = StatTriple(effective=147, base=173, base_cap=270)
    assert atk.effective > atk.base_cap
    assert dfn.effective < dfn.base

    aux = AuxGauge(value=75906, observed_percent=121.06, semantics="unknown")
    assert abs(aux.derived_percent(62701) - 121.0603) < 1e-3

    loadout = FixedLoadout(
        character_id="flandre",
        weapon_id="fixed_campaign_weapon",
        equipment_ids=("eq_1", "eq_2"),
        talent_ids=("talent_crimson",),
        map_skills=(
            MapSkillSpec("Q", "Single Target", "single_target_damage", mp_cost=2),
            MapSkillSpec("W", "AOE Through Doors", "aoe_damage", mp_cost=1, icon_category="shield"),
            MapSkillSpec("E", "Line Push", "line_push", mp_cost=2),
        ),
        fixed_for_run=True,
    )
    assert loadout.fixed_for_run is True
    assert loadout.skill_for_slot("W").effect_kind == "aoe_damage"


# ---------------------------------------------------------------------------
# 4. Context-gated HTTP companion server & userdata parser
# ---------------------------------------------------------------------------

def test_context_gated_http_companion_server():
    world = build_toy_reference_world()
    rules = ToyReferenceRuleSet()
    server = make_scarlet_server(world, rules, host="127.0.0.1", port=0, frame_ttl_ms=5000)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        # Before matching process & frame, /api/scarlet/plan must be BLOCKED_BY_CONTEXT
        with urlopen(f"{base}/api/scarlet/plan", timeout=3) as resp:
            blocked = json.loads(resp.read().decode("utf-8"))
        assert blocked["status"] == "BLOCKED_BY_CONTEXT"
        assert blocked["plan"] is None

        # Register matched process & verified TOWER_SOLVING frame
        now_ms = int(time.monotonic() * 1000)
        for endpoint, payload in (
            (
                "/api/scarlet/context/process",
                {
                    "running": True,
                    "image_name": TARGET_EXECUTABLE,
                    "pid": 4242,
                    "session_token": "sess-test",
                    "window_matched": True,
                    "foreground": True,
                    "observed_at_ms": now_ms,
                },
            ),
            (
                "/api/scarlet/context/frame",
                {
                    "observed_at_ms": now_ms,
                    "exploration_hud": True,
                    "verification_source": "user_verified",
                    "verified_activity": "TOWER_SOLVING",
                    "verified_region_id": "original_labyrinth",
                },
            ),
        ):
            req = Request(
                f"{base}{endpoint}",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(req, timeout=3) as resp:
                assert resp.status == 200

        # Now /api/scarlet/plan succeeds with OPTIMAL toy-v1 route
        with urlopen(f"{base}/api/scarlet/plan", timeout=3) as resp:
            solved = json.loads(resp.read().decode("utf-8"))
        assert solved["status"] == "OPTIMAL"
        assert solved["optimal_proven"] is True
        assert solved["plan"]["path"] == ["S", "J", "K", "J", "G", "X"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_godot_cfg_parser_and_hud_validator(tmp_path):
    sample_cfg = """
[MapValueDisplay]
mapvaluedisplay=true
[Chapter]
C1=true
C2=false
"""
    parsed = parse_godot_cfg(sample_cfg)
    assert parsed["MapValueDisplay"]["mapvaluedisplay"] is True
    assert parsed["Chapter"]["C1"] is True

    (tmp_path / "Config.cfg").write_text(sample_cfg, encoding="utf-8")
    summary = load_scarlet_userdata_summary(tmp_path)
    assert summary["chapters_unlocked"] == ["C1"]

    ok, errs = validate_hud_observation(
        {
            "observation_id": "OBS-1",
            "hud_mode": "exploration",
            "hp": {"current": 40253, "max": 62701},
            "aux_gauge": {"value": 75906, "percent_display": 121.06},
        }
    )
    assert ok and not errs


def test_optional_external_codex_fixtures():
    """If the external codex_research bundle is present outside the repo, validate against it."""
    codex_dir = Path("/home/antigravity/scarlet_game/codex_research")
    if not codex_dir.is_dir():
        pytest.skip("External codex_research bundle not mounted")
    toy_world = WorldSpec.from_toy_json(json.loads((codex_dir / "examples/toy_world.json").read_text(encoding="utf-8")))
    toy_tests = json.loads((codex_dir / "examples/toy_tests.json").read_text(encoding="utf-8"))
    rules = ToyReferenceRuleSet()
    for case in toy_tests["cases"]:
        s0 = apply_state_overrides(toy_world.initial_state, case.get("state_overrides"))
        exp = case["expected"]
        if case["kind"] == "planner":
            res = solve_exact(toy_world, rules, initial_state=s0, objective=case["objective"])
            assert res.status == exp["status"], case["case_id"]
            if exp["status"] == "OPTIMAL":
                assert list(res.path) == exp["path"]
                assert res.cumulative_cost == (exp["hp_loss"], exp["steps"])
    hud_report = load_hud_observations(codex_dir / "data/hud_observations.json")
    assert hud_report["total"] >= 29
    assert hud_report["invalid"] == 0

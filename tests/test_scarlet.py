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


def test_rule_learner_holdout_verification_and_rejection(tmp_path):
    from scarlet.domain import Location, ResourceBar, ScarletState
    from scarlet.rule_learner import (
        CombatCandidate,
        FittedCombatRuleSet,
        analyze_observation_file,
        fit_combat_rules,
    )

    # Synthetic ground-truth battle observations generated by per-enemy-hit shield + speed initiative
    truth = CombatCandidate("truth", "truth", shield_mode="per_enemy_hit", speed_mode="speed_initiative", min_damage=0)
    scenarios = [
        ({"attack": 30, "defense": 10, "shield": 5, "speed": 15}, {"hp": 100, "attack": 25, "defense": 10, "speed": 10}),
        ({"attack": 30, "defense": 10, "shield": 5, "speed": 8}, {"hp": 100, "attack": 25, "defense": 10, "speed": 12}),
        ({"attack": 40, "defense": 12, "shield": 8, "speed": 20}, {"hp": 150, "attack": 35, "defense": 15, "speed": 18}),
        ({"attack": 25, "defense": 10, "shield": 4, "speed": 10}, {"hp": 90, "attack": 30, "defense": 5, "speed": 14}),
        ({"attack": 50, "defense": 15, "shield": 10, "speed": 25}, {"hp": 210, "attack": 45, "defense": 20, "speed": 10}),
        ({"attack": 35, "defense": 8, "shield": 6, "speed": 9}, {"hp": 120, "attack": 28, "defense": 11, "speed": 15}),
    ]
    observations = []
    for idx, (hero, enemy) in enumerate(scenarios, start=1):
        loss = truth.predict_hp_loss(hero, enemy)
        observations.append({
            "observation_id": f"OBS-B{idx:03d}",
            "action": {"kind": "battle", "target_ref": f"enemy_{idx}"},
            "enemy": enemy,
            "before": {
                "hp": {"current": 1000, "max": 1000},
                "second_bar": {"current": 5, "max": 12},
                "attributes": {k: {"effective": v} for k, v in hero.items()},
            },
            "after": {
                "hp": {"current": 1000 - loss, "max": 1000},
                "second_bar": {"current": 6, "max": 12},
                "attributes": {k: {"effective": v} for k, v in hero.items()},
            },
        })
    observations.append({
        "observation_id": "OBS-S001",
        "action": {"kind": "cast_map_skill", "skill_slot": "W", "target_ref": "door_enemy"},
        "before": {"hp": {"current": 1000, "max": 1000}, "second_bar": {"current": 6, "max": 12}},
        "after": {"hp": {"current": 1000, "max": 1000}, "second_bar": {"current": 5, "max": 12}},
        "target_hp_delta": -150,
    })

    obs_file = tmp_path / "transition_observations.json"
    obs_file.write_text(json.dumps({"observations": observations}), encoding="utf-8")

    report = analyze_observation_file(obs_file)
    assert report["combat_fit"]["status"] == "VERIFIED"
    assert report["combat_fit"]["verified"] is True
    assert "combat_shd-per_enemy_hit_spd-speed_initiative_min-0_floor" in report["combat_fit"]["verified_model_ids"]
    assert report["mp_and_skills"]["post_battle_mp_recovery"]["constant_verified"] is True
    assert report["mp_and_skills"]["post_battle_mp_recovery"]["value"] == 1
    assert report["mp_and_skills"]["map_skills"]["W"]["observed_mp_costs"] == [1]

    fit = fit_combat_rules(observations)
    fitted_rules = FittedCombatRuleSet(fit["best_candidate_obj"])
    hero_state = ScarletState(
        ruleset_id=fitted_rules.ruleset_id,
        location=Location("r", "v"),
        hp=ResourceBar(1000, 1000, "health"),
        attack=StatTriple(30),
        defense=StatTriple(10),
        shield=StatTriple(5),
        speed=StatTriple(8),
    )
    prev = fitted_rules.preview_battle(hero_state, {"hp": 100, "attack": 25, "defense": 10, "speed": 12})
    assert prev["status"] == "LEGAL"
    assert prev["hp_loss"] == truth.predict_hp_loss({"attack": 30, "defense": 10, "shield": 5, "speed": 8}, {"hp": 100, "attack": 25, "defense": 10, "speed": 12})

    # Corrupt one holdout sample -> learner must refuse to mark VERIFIED
    observations[-2]["after"]["hp"]["current"] -= 7
    rejected = fit_combat_rules(observations)
    assert rejected["verified"] is False
    assert rejected["status"] == "UNVERIFIED_RESIDUALS"


def test_vision_hud_surface_classifier_and_crops():
    pil_image = pytest.importorskip("PIL.Image")
    from scarlet.vision import HUD_ROIS, classify_hud_surface, extract_hud_crops, frame_cues_from_image

    # Synthetic 4:3 image smoke test (works in CI even without external save files)
    img = pil_image.new("RGB", (996, 747), (45, 45, 45))
    res = classify_hud_surface(img)
    assert res["hud_visual_variant"] == "exploration_hud"
    cues = frame_cues_from_image(img, observed_at_ms=100, source_ref="synthetic")
    assert cues.exploration_hud is True
    assert cues.verified_activity is None  # never fabricates activity truth
    crops = extract_hud_crops(img, ["hp_bar", "skills_qwe"])
    assert set(crops.keys()) == {"hp_bar", "skills_qwe"}
    assert len(HUD_ROIS) >= 7

    # Optional external validation on real save inventory (184 PNGs)
    saves_root = Path("/home/antigravity/scarlet_game/saves/extracted")
    inv_csv = Path("/home/antigravity/scarlet_game/codex_research/data/context_frame_inventory.csv")
    if saves_root.is_dir() and inv_csv.is_file():
        import csv

        with inv_csv.open(encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
        # Spot-check 20 evenly spaced frames across all 184 saves for fast CI
        for row in rows[::9]:
            pred = classify_hud_surface(saves_root / row["source_ref"])
            assert pred["hud_visual_variant"] == row["hud_visual_variant"], row["source_ref"]


def test_verified_crimson_catastrophe_combat_and_blood_pool():
    from scarlet.domain import AuxGauge, EventSpec, EventState, Location, ResourceBar, ScarletState, WorldSpec
    from scarlet.scarlet_rules import (
        ScarletCalamityRuleSet,
        apply_blood_pool_heal,
        apply_potion_with_overflow,
        build_crimson_catastrophe_loadout,
        compute_scarlet_battle_loss,
    )

    # Exact 0-error parity against all 5 empirical vanilla Stone Slime observations (build 21255699)
    assert compute_scarlet_battle_loss(hero_atk=113, hero_def=72, hero_shield=192, hero_speed=33, enemy_hp=1150, enemy_atk=148, enemy_def=79, enemy_speed=25, enemy_phys_res=0.01) == 1632
    assert compute_scarlet_battle_loss(hero_atk=115, hero_def=72, hero_shield=204, hero_speed=33, enemy_hp=1150, enemy_atk=148, enemy_def=79, enemy_speed=25, enemy_phys_res=0.01) == 1544
    assert compute_scarlet_battle_loss(hero_atk=120, hero_def=72, hero_shield=192, hero_speed=33, enemy_hp=round(1150 * 0.54), enemy_atk=148, enemy_def=79, enemy_speed=25, enemy_phys_res=0.01, crimson=True) == 492
    assert compute_scarlet_battle_loss(hero_atk=123, hero_def=72, hero_shield=204, hero_speed=33, enemy_hp=round(1150 * 0.73), enemy_atk=148, enemy_def=79, enemy_speed=25, enemy_phys_res=0.01, crimson=True) == 708
    assert compute_scarlet_battle_loss(hero_atk=120, hero_def=72, hero_shield=192, hero_speed=33, enemy_hp=round(1150 * 0.13), enemy_atk=148, enemy_def=79, enemy_speed=25, enemy_phys_res=0.01, crimson=True) == 0

    # End-to-end exact solver test with ScarletCalamityRuleSet: pick up +2 ATK/+12 SHD gems before Stone Slime saves 88 HP
    loadout = build_crimson_catastrophe_loadout()
    assert loadout.fixed_for_run is True
    assert loadout.weapon_id == "暴君"

    rules = ScarletCalamityRuleSet(ether_drain_aura=True)
    slime = {"name": "石蕊蒂姆", "hp": 1150, "attack": 148, "defense": 79, "speed": 25, "resistances": {"physical": 0.01}, "traits": []}
    s0 = ScarletState(
        ruleset_id=rules.ruleset_id,
        location=Location("tower_2f", "S"),
        hp=ResourceBar(9700, 9700, "health"),
        second_bar=ResourceBar(9, 13, "mp"),
        aux_gauge=AuxGauge(0, 0.0, "blood_pool"),
        attack=StatTriple(113),
        defense=StatTriple(72),
        shield=StatTriple(192),
        speed=StatTriple(33),
        key_a=1,
        key_b=0,
        key_c=0,
        loadout=loadout,
        events=(
            EventState("gem_cache", True, False, "available", "G"),
            EventState("slime_1", True, False, "available", "M"),
        ),
        completeness="fully_known_for_ruleset",
    )
    world = WorldSpec(
        world_id="calamity_2f_micro",
        ruleset_id=rules.ruleset_id,
        region_id="tower_2f",
        vertices=("S", "G", "M", "X"),
        edges=(("S", "G"), ("G", "S"), ("S", "M"), ("M", "X")),
        goal_vertex="X",
        event_specs=(
            EventSpec("gem_cache", "tower_2f", "G", "pickup", priority=10, once=True, effect=(("atk_delta", 2), ("shield_delta", 12))),
            EventSpec("slime_1", "tower_2f", "M", "battle", priority=10, once=True, effect=tuple(sorted(slime.items()))),
        ),
        initial_state=s0,
    )
    plan = solve_exact(world, rules, objective="min_hp_then_steps")
    assert plan.status == "OPTIMAL"
    assert plan.path == ("S", "G", "S", "M", "X")
    assert plan.cumulative_cost == (1544, 4)
    assert plan.final_state.second_bar.current == 9  # ether_drain_aura cancels MP recovery

    # Trait enemy must return UNKNOWN, never guessed
    unk = rules.preview_battle(s0, {"name": "高塔魔蝠", "hp": 990, "attack": 185, "defense": 91, "speed": 41, "traits": ["迅翼追击"]})
    assert unk["status"] == "UNKNOWN"

    # Blood pool overflow & 1:1 R-key heal
    s_near = apply_potion_with_overflow(
        ScarletState(ruleset_id=rules.ruleset_id, location=Location("r", "S"), hp=ResourceBar(9675, 9700, "health")),
        3150,
    )
    assert s_near.hp.current == 9700
    assert s_near.aux_gauge.value == 3125
    s_hurt = ScarletState(
        ruleset_id=rules.ruleset_id,
        location=Location("r", "S"),
        hp=ResourceBar(9426, 9700, "health"),
        aux_gauge=AuxGauge(3125, 32.22, "blood_pool"),
    )
    s_healed = apply_blood_pool_heal(s_hurt)
    assert s_healed.hp.current == 9700
    assert s_healed.aux_gauge.value == 3125 - 274


def test_optional_external_local_handoff_verification():
    """If local_handoff observations exist outside the repo, verify automated rule_learner achieves 100% holdout accuracy."""
    from scarlet.rule_learner import analyze_observation_file

    obs_path = Path("/home/antigravity/scarlet_game/local_handoff/handoff_out/transition_observations.json")
    if not obs_path.is_file():
        pytest.skip("External local_handoff bundle not mounted")
    report = analyze_observation_file(obs_path)
    assert report["stage_name"] == "绯染灾变"
    assert report["combat_fit"]["status"] == "VERIFIED"
    assert report["combat_fit"]["verified"] is True
    assert report["combat_fit"]["best_candidate"]["train"]["max_abs_error"] == 0
    assert report["combat_fit"]["best_candidate"]["holdout"]["max_abs_error"] == 0
    assert report["mp_and_skills"]["post_battle_mp_recovery"]["value"] == 0


def test_cradle_ruleset_verified_formulas():
    from scarlet.cradle_rules import (
        CradleRuleSet,
        build_cradle_loadout,
        compute_blood_slash,
        compute_swift_wing_battle_loss,
    )
    from scarlet.domain import Location, ResourceBar, ScarletState

    loadout = build_cradle_loadout()
    assert loadout.weapon_id == "腐朽树枝"
    assert loadout.skill_for_slot("Q").name == "血嗜斩"

    # Verified 【迅翼追击】 20% formula across 3 distinct DEF/SHD configs (build 21255699)
    assert compute_swift_wing_battle_loss(hero_atk=7, hero_def=6, hero_shield=3, hero_speed=5, enemy_hp=50, enemy_atk=25, enemy_def=4, enemy_speed=7, extra_ratio=0.20) == 521
    assert compute_swift_wing_battle_loss(hero_atk=7, hero_def=6, hero_shield=6, hero_speed=5, enemy_hp=50, enemy_atk=25, enemy_def=4, enemy_speed=7, extra_ratio=0.20) == 518
    assert compute_swift_wing_battle_loss(hero_atk=7, hero_def=7, hero_shield=9, hero_speed=5, enemy_hp=50, enemy_atk=25, enemy_def=4, enemy_speed=7, extra_ratio=0.20) == 488

    # Verified Q 【血嗜斩】 dual-state (【威压】 > 50% HP vs <= 50% HP)
    rules = CradleRuleSet()
    s0 = ScarletState(
        ruleset_id=rules.ruleset_id,
        location=Location("ruin_upper", "S"),
        hp=ResourceBar(1100, 1100, "health"),
        second_bar=ResourceBar(10, 10, "mp"),
        attack=StatTriple(7),
        defense=StatTriple(6),
        shield=StatTriple(3),
        speed=StatTriple(5),
    )
    s_low = ScarletState(
        ruleset_id=rules.ruleset_id,
        location=Location("ruin_upper", "S"),
        hp=ResourceBar(550, 1100, "health"),
        second_bar=ResourceBar(10, 10, "mp"),
        attack=StatTriple(7),
        defense=StatTriple(6),
        shield=StatTriple(3),
        speed=StatTriple(5),
    )
    assert compute_blood_slash(s0) == (17, 5)
    assert compute_blood_slash(s_low) == (8, 24)
    assert compute_blood_slash(s0, kuxiu=True) == (21, 5)
    assert compute_blood_slash(s_low, kuxiu=True) == (10, 24)
    # 盾牌格挡 is now source-verified: ATK=7 vs DEF=20 cannot break defense -> BLOCKED
    assert rules.preview_battle(s0, {"name": "遗迹守卫", "hp": 300, "attack": 60, "defense": 20, "speed": 2, "traits": ["盾牌格挡"]})["status"] == "BLOCKED"
    # Unknown traits still honestly return UNKNOWN
    assert rules.preview_battle(s0, {"name": "未知怪物", "hp": 100, "attack": 20, "defense": 5, "speed": 5, "traits": ["未验证特性"]})["status"] == "UNKNOWN"


def test_cradle_ruleset_v4_source_verified_traits():
    from scarlet.cradle_rules import CradleRuleSet, compute_blood_slash, simulate_cradle_battle
    from scarlet.domain import Location, ResourceBar, ScarletState

    rules = CradleRuleSet()
    hero = ScarletState(
        ruleset_id=rules.ruleset_id,
        location=Location("ruin_lower", "S"),
        hp=ResourceBar(5000, 5000, "health"),
        second_bar=ResourceBar(10, 10, "mp"),
        attack=StatTriple(90),
        defense=StatTriple(70),
        shield=StatTriple(50),
        speed=StatTriple(5),
    )

    # 1. 盾牌格挡 (3+25% DEF on 遗迹守卫, 5+25% DEF on 冥府守卫) + Q physical block
    # 遗迹守卫 DEF=20 -> block=8; hero ATK=90 -> raw=70 -> hit=62 -> 5 hits -> ea=1 -> enemy_hit=0 -> loss=0
    assert rules.preview_battle(hero, {"name": "遗迹守卫", "hp": 300, "attack": 60, "defense": 20, "speed": 2, "traits": ["盾牌格挡"]})["hp_loss"] == 0
    # 冥府守卫 DEF=50 -> block=17.5; hero ATK=90 -> raw=40 -> hit=22.5 -> 25 hits -> spd 5 vs 3 -> ea=ceil(25*3/5)-1=14 -> 14*(105-70)-50 = 440
    assert rules.preview_battle(hero, {"name": "冥府守卫", "hp": 550, "attack": 105, "defense": 50, "speed": 3, "traits": ["盾牌格挡"]})["hp_loss"] == 440
    # Q vs 盾牌格挡 (DEF=20 -> block 8): raw = 1.65*90 + 0.005*5000 = 173.5 -> 165.5 -> floor=165
    assert compute_blood_slash(hero, shield_block_flat=3.0, shield_block_def_ratio=0.25, enemy_def=20) == (165, 67)

    # 2. 虚张声势 (full HP +30% vs damaged no boost)
    e_ghost = {"name": "血色魂影", "hp": 300, "attack": 48, "defense": 22, "speed": 15, "traits": ["虚张声势"]}
    # Hero ATK=90, DEF=50, SHD=0, SPD=5 -> hit=68 -> 5 hits -> ea=5*15//5=15; full HP atk=int(48*1.3)=62 -> 15*(62-50)=180
    assert simulate_cradle_battle(hero_atk=90, hero_def=50, hero_shield=0, hero_speed=5, enemy=e_ghost) == 180
    # Damaged (299 HP): atk=48 <= 50 -> 0 loss
    assert simulate_cradle_battle(hero_atk=90, hero_def=50, hero_shield=0, hero_speed=5, enemy=e_ghost, enemy_hp=299) == 0

    # 3. 淬火之刃 (+10 flat phys on DEF break) + 枯朽腐骨 (+50% Q dmg)
    # 魔化遗骸 HP=500 ATK=100 DEF=48 SPD=6 -> hero_hit=42 -> 12 hits -> ea=12*6//5=14 -> 14*(30+10)-50 = 510
    assert rules.preview_battle(hero, {"name": "魔化遗骸", "hp": 500, "attack": 100, "defense": 48, "speed": 6, "traits": ["淬火之刃", "枯朽腐骨"]})["hp_loss"] == 510
    assert compute_blood_slash(hero, kuxiu=True, kuxiu_ratio=0.50) == (260, 67)

    # 4. 撕咬 (+20% damage taken on first DEF-breaking hit, including first hit)
    # 未腐残骸 HP=280 ATK=70 DEF=22 SPD=4; hero ATK=50 DEF=50 SHD=0 SPD=5 -> hit=28 -> 10 hits -> ea=ceil(40/5)-1=7 -> 7*20*1.2 = 168
    assert simulate_cradle_battle(hero_atk=50, hero_def=50, hero_shield=0, hero_speed=5, enemy={"name": "未腐残骸", "hp": 280, "attack": 70, "defense": 22, "speed": 4, "traits": ["撕咬"]}) == 168

    # 5. 爆裂化合物 (100% mag + 2-action stun) + 焰火飞星 (4-action charge, 600% mag) on 魔化术士
    assert rules.preview_battle(hero, {"name": "魔化术士", "hp": 400, "mp": 16, "attack": 85, "defense": 50, "speed": 5, "traits": ["爆裂化合物", "焰火飞星"]})["hp_loss"] == 1055

    # 6. 以太秘剑 (50% ATK magic normal attack, ignores DEF) on 魔剑傀儡
    assert simulate_cradle_battle(hero_atk=57, hero_def=100, hero_shield=0, hero_speed=5, enemy={"name": "魔剑傀儡", "hp": 250, "attack": 45, "defense": 32, "speed": 5, "traits": ["以太秘剑"]}) == 203

    # 7. 荆棘环身 (40% reflect capped at remaining enemy HP) on 血魔傀儡
    assert simulate_cradle_battle(hero_atk=170, hero_def=110, hero_shield=0, hero_speed=5, enemy={"name": "血魔傀儡", "hp": 850, "attack": 110, "defense": 70, "speed": 5, "traits": ["荆棘环身"]}) == 340

    # 8. 不屈号令 (map maxhp aura) & 敲骨吸髓 (remnant kills ATK boost)
    e_boss = {"name": "遗骸统领", "hp": 800, "attack": 45, "defense": 18, "speed": 5, "traits": ["淬火之刃", "敲骨吸髓"]}
    loss_0 = simulate_cradle_battle(hero_atk=58, hero_def=40, hero_shield=0, hero_speed=5, enemy=e_boss, remnant_kills_on_map=0)
    loss_4 = simulate_cradle_battle(hero_atk=58, hero_def=40, hero_shield=0, hero_speed=5, enemy=e_boss, remnant_kills_on_map=4)
    # 20 hits -> 19 enemy attacks; 0 kills: atk=45 -> (5+20)*19=475; 4 kills: atk=int(45*1.4)=63 -> (23+20)*19=817
    assert loss_0 == 475
    assert loss_4 == 817

    # 9. 命落终影 (immune to Q) & 长河虚像 (cannot be defeated in melee battle)
    assert compute_blood_slash(hero, immune_map_damage=True) == (0, 67)
    surtur_p3 = {"name": "苏尔特之影", "hp": 1000, "attack": 300, "defense": 100, "speed": 10, "traits": ["终局计时", "神落残影·烬灭", "命落终影", "长河虚像"]}
    assert rules.preview_battle(hero, surtur_p3)["status"] == "BLOCKED"


def test_optional_external_cradle_handoff_end_to_end():
    """If cradle_handoff bundle is present outside the repo, re-verify rule_learner and solve_exact end-to-end."""
    from scarlet.cradle_rules import CradleRuleSet, load_cradle_world
    from scarlet.rule_learner import analyze_observation_file

    cradle_dir = Path("/home/antigravity/scarlet_game/cradle_handoff/cradle_out")
    if not cradle_dir.is_dir():
        pytest.skip("External cradle_handoff bundle not mounted")

    obs_report = analyze_observation_file(cradle_dir / "cradle_observations.json")
    assert obs_report["combat_fit"]["status"] == "VERIFIED"
    assert obs_report["combat_fit"]["best_candidate"]["train"]["max_abs_error"] == 0
    assert obs_report["combat_fit"]["best_candidate"]["holdout"]["max_abs_error"] == 0

    world, s0 = load_cradle_world(cradle_dir / "cradle_world.json")
    rules = CradleRuleSet()
    from scarlet.cradle_rules import cradle_dominance_key

    plan = solve_exact(
        world,
        rules,
        initial_state=s0,
        objective="min_hp_then_steps",
        dominance_fn=cradle_dominance_key,
    )
    assert plan.status == "OPTIMAL"
    assert plan.optimal_proven is True
    assert plan.replay_valid is True
    assert plan.cumulative_cost == (243, 19)
    assert plan.final_state.hp.current == 982
    assert plan.final_state.second_bar.current == 0
    assert plan.final_state.key_a == 1
    assert plan.expanded_count < 25_000  # >2x reduction vs unpruned 44,864


def test_fast_hud_decoder_and_grid_scanner(tmp_path):
    pil_image = pytest.importorskip("PIL.Image")
    from scarlet.fast_hud import FastHudDecoder, GridTileScanner

    # Synthetic template save/load + GridTileScanner clustering smoke test
    dec = FastHudDecoder(templates={"0": (0.0,) * 192, "1": (1.0,) * 192})
    tmpl_file = tmp_path / "font_templates.json"
    dec.save_templates(tmpl_file)
    dec2 = FastHudDecoder.load_templates(tmpl_file)
    assert set(dec2.templates.keys()) == {"0", "1"}

    img = pil_image.new("RGB", (1004, 753), (20, 20, 20))
    scanner = GridTileScanner()
    res = scanner.scan_room(img, cols=5, rows=5)
    assert res["cols"] == 5 and res["rows"] == 5
    assert res["unique_tile_clusters"] == 1
    tile_h = res["unknown_tile_hashes"][0]
    scanner.register_tile(tile_h, "floor", kind="walkable")
    res2 = scanner.scan_room(img, cols=5, rows=5)
    assert len(res2["known_entities"]) == 25
    assert res2["unknown_tile_hashes"] == []


def test_optional_external_fast_cradle_mid_end_to_end():
    """If fast_cradle_handoff bundle is present outside the repo, verify Middle Ruins Pareto optimal plan."""
    from scarlet.cradle_rules import CradleRuleSet, cradle_dominance_key, load_cradle_world
    from scarlet.rule_learner import analyze_observation_file

    fast_dir = Path("/home/antigravity/scarlet_game/fast_cradle_handoff/fast_out")
    if not fast_dir.is_dir():
        pytest.skip("External fast_cradle_handoff bundle not mounted")

    obs_report = analyze_observation_file(fast_dir / "cradle_mid_observations.json")
    assert obs_report["combat_fit"]["status"] == "VERIFIED"
    assert obs_report["combat_fit"]["best_candidate"]["train"]["max_abs_error"] == 0
    assert obs_report["combat_fit"]["best_candidate"]["holdout"]["max_abs_error"] == 0

    world, s0 = load_cradle_world(fast_dir / "cradle_mid_world.json")
    plan = solve_exact(
        world,
        CradleRuleSet(),
        initial_state=s0,
        objective="min_hp_then_steps",
        dominance_fn=cradle_dominance_key,
    )
    assert plan.status == "OPTIMAL"
    assert plan.optimal_proven is True
    assert plan.replay_valid is True
    assert plan.cumulative_cost == (938, 13)
    assert plan.final_state.hp.current == 249
    assert plan.final_state.second_bar.current == 1
    assert plan.final_state.key_a == 0
    assert plan.expanded_count < 20_000  # 2.53x speedup vs unpruned 47,988


def test_atb_speed_tie_break_verified_cases():
    from scarlet.cradle_rules import compute_atb_enemy_attacks, compute_swift_wing_battle_loss

    # Simultaneous tick (10 * 7 / 5 = 14.0): enemy_speed > hero_speed -> enemy acts 14 times
    assert compute_atb_enemy_attacks(hits_needed=10, hero_speed=5, enemy_speed=7) == 14
    # Simultaneous tick with equal speed -> hero lands lethal hit first
    assert compute_atb_enemy_attacks(hits_needed=10, hero_speed=5, enemy_speed=5) == 9

    # Empirical 0-error tie-break cases (South room [7,4] Shadow Bat & Young Bat previews)
    assert compute_swift_wing_battle_loss(hero_atk=8, hero_def=7, hero_shield=6, hero_speed=5, enemy_hp=40, enemy_atk=25, enemy_def=4, enemy_speed=7, extra_ratio=0.20) == 296
    assert compute_swift_wing_battle_loss(hero_atk=8, hero_def=7, hero_shield=9, hero_speed=5, enemy_hp=40, enemy_atk=25, enemy_def=4, enemy_speed=7, extra_ratio=0.20) == 293
    assert compute_swift_wing_battle_loss(hero_atk=7, hero_def=7, hero_shield=3, hero_speed=5, enemy_hp=80, enemy_atk=40, enemy_def=6, enemy_speed=9, extra_ratio=0.25) == 5937
    assert compute_swift_wing_battle_loss(hero_atk=8, hero_def=7, hero_shield=12, hero_speed=5, enemy_hp=80, enemy_atk=40, enemy_def=6, enemy_speed=9, extra_ratio=0.25) == 2958


def test_optional_external_multiroom_cradle_end_to_end():
    """If v2 multi-room fast_cradle_handoff bundle is present outside the repo, verify Pareto optimal plan."""
    from scarlet.cradle_rules import CradleRuleSet, cradle_dominance_key, load_cradle_world

    v2_dir = Path("/home/antigravity/scarlet_game/fast_cradle_handoff_v2/fast_out")
    if not v2_dir.is_dir():
        pytest.skip("External v2 multi-room bundle not mounted")

    world, s0 = load_cradle_world(v2_dir / "cradle_mid_world.json")
    plan = solve_exact(
        world,
        CradleRuleSet(),
        initial_state=s0,
        objective="min_hp_then_steps",
        max_expansions=200_000,
        dominance_fn=cradle_dominance_key,
    )
    assert plan.status == "OPTIMAL"
    assert plan.optimal_proven is True
    assert plan.replay_valid is True
    assert plan.cumulative_cost == (1848, 29)
    assert plan.final_state.hp.current == 66
    assert plan.final_state.second_bar.current == 1
    assert plan.final_state.key_a == 0







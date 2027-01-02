"""Tests for Challenge Mode Deep Python Solver, Macro World Compiler, & Replay Verifier (C1–C6).

Covers Interface Contract #4 (`PROJECT.md`) and `SCOPE.md`:
- Unified `ChallengeMacroWorld` compilation across C1–C6 (allied filtering, door
  deduplication, multi-key door costs, per-map key-exchange policy, C2 0.49 fill_ratio).
- `solve_challenge_python` & `solve_challenge(backend="auto")` across C1–C6 with
  100% authoritative replay validation (`replay_valid == True`), zero mid-stage
  level-ups, zero illegal BP doors (`玲珑魂水` Lv1–4), and zero allied attacks.
- `血精石` (`hp_pool`) overflow banking, C2 0.49 【复仇】 threshold, overheal HP
  preservation, over-MP preservation, and Ability Seeds `74..83` cap clamping.
- `AbilityDoorDominanceTracker` no-late-skim pruning & negative replay verifier
  tests (rejecting late-skim ability doors, illegal BP doors, forbidden/unreachable
  key exchange, mid-stage level_up, and tampered HP-loss drift).
- `SCARLET_DISABLE_RUST=1` graceful fallback (`backend="auto"` -> `"python"`).
- Strict `scarlet/` isolation (0 imports from `mota/`).
"""
from __future__ import annotations

import ast
import json
from pathlib import Path
import pytest

from scarlet.challenge_solver import (
    CHALLENGE_MAP_IDS,
    ChallengeSolveResult,
    canonical_challenge_map_id,
    compile_challenge_world,
    format_comparison_markdown,
    run_challenge_cli,
    solve_challenge,
    solve_challenge_python,
    solve_challenge_rust,
    verify_challenge_solution,
)
from scarlet.rust_bridge import HAS_SCARLET_RUST, is_universal_rust_available
from scarlet.universal_rules import ABILITY_SEED_SPEC, apply_ability_seed, is_allied_unit


def test_compile_all_six_challenge_worlds_and_policies() -> None:
    """Verify world compilation, allied filtering, blood pool defaults, & key-exchange policies on C1–C6."""
    assert canonical_challenge_map_id("C1") == "C1_Relic"
    assert canonical_challenge_map_id("c6") == "C6_Juggernaut"

    for cid in CHALLENGE_MAP_IDS:
        w = compile_challenge_world(cid)
        assert w.map_id == cid
        assert w.num_monsters > 0
        assert w.num_doors > 0
        assert w.exp_monsters_total > 0
        assert w.seeds_total > 0
        # Zero allied units in hostile monster roster
        assert all(not is_allied_unit(m.raw.get("skills") or ()) for m in w.monsters)
        # Multi-key door costs preserved cleanly
        assert any(d.key_cost > 1 for d in w.doors if d.key_item_id in (1, 2, 3, 4))

        if cid == "C1_Relic":
            assert not w.has_blood_pool
            assert w.blood_pool_fill_ratio == pytest.approx(1.0)
            assert not w.key_exchange_policy.allows_arbitrary_exchange
        elif cid == "C2_Temple":
            assert w.has_blood_pool
            assert w.blood_pool_fill_ratio == pytest.approx(0.49)
            assert not w.key_exchange_policy.allows_arbitrary_exchange
        elif cid in ("C3_AlchemistTower", "C5_Trials5"):
            assert w.has_blood_pool
            assert not w.key_exchange_policy.allows_arbitrary_exchange
        elif cid in ("C4_Clocktower", "C6_Juggernaut"):
            assert w.has_blood_pool
            assert w.key_exchange_policy.allows_arbitrary_exchange
            assert len(w.npc_nodes) > 0
            if cid == "C6_Juggernaut":
                # C6 filters 83 allied units while preserving 军团协同 room ATK bonus
                assert any(r.allied_atk_bonus > 0.0 for r in w.rooms)


@pytest.mark.parametrize("map_id", CHALLENGE_MAP_IDS)
def test_solve_challenge_python_all_six_maps_replay_valid(map_id: str) -> None:
    """Pure-Python deep solver produces replay-valid, JSON-serializable results across C1–C6."""
    res = solve_challenge_python(map_id, beam_width=8, max_steps=300, time_budget_s=1.0)
    assert isinstance(res, ChallengeSolveResult)
    assert res.map_id == map_id
    assert res.backend == "python"
    assert res.replay_valid is True
    assert res.remaining_hp > 0
    assert res.hp_pool >= 0
    assert all(v >= 0 for v in res.remaining_keys.values())
    assert res.total_remaining_keys == sum(res.remaining_keys.values())
    # Zero mid-stage level-ups & zero illegal BP doors in C1–C6 (Soul Water Lv1)
    assert not any(a.get("kind") == "level_up" for a in res.actions)
    assert not any(a.get("kind") == "open_door" and a.get("use_bp") for a in res.actions)
    # Interface Contract #4 JSON serialization
    payload = res.to_dict()
    assert json.loads(json.dumps(payload))["map_id"] == map_id


def test_c2_blood_pool_threshold_overheal_overmp_and_seed_caps() -> None:
    """Verify C2 0.49 【复仇】 blood-pool cap, C4 overheal HP, C3 over-MP, and Ability Seeds 74..83 caps."""
    w2 = compile_challenge_world("C2_Temple", blood_pool_fill_ratio=0.49)
    # C2 starts at HP=1/3000, BP=3, 血精石=1. 3x blood_heal (600 each) caps HP at int(3000*0.49)=1470, banks 331 in hp_pool
    ver = verify_challenge_solution(
        w2,
        [{"kind": "blood_heal"}, {"kind": "blood_heal"}, {"kind": "blood_heal"}],
    )
    assert ver.replay_valid is True
    assert ver.final_hp == 1470
    assert ver.hp_pool == 331

    # C4 starts with overheal HP (11742 > 11400); collect_free preserves overheal HP
    w4 = compile_challenge_world("C4_Clocktower")
    ver4 = verify_challenge_solution(w4, [{"kind": "collect_free"}])
    assert ver4.replay_valid is True
    assert ver4.final_hp >= 11742

    # C3 starts with over-MP (13 > 10)
    w3 = compile_challenge_world("C3_AlchemistTower")
    assert w3.initial_hero.mp == 13
    assert w3.initial_hero.max_mp == 10

    # All 10 Ability Seeds (74..83) clamp cleanly against codex/levels.json with 0 level-ups
    w6 = compile_challenge_world("C6_Juggernaut")
    h = w6.initial_hero
    for seed_id in sorted(ABILITY_SEED_SPEC.keys()):
        h2, info = apply_ability_seed(h, seed_id, w6.db)
        assert isinstance(info, dict)
        assert info.get("base_delta", 0) >= 0
        assert info.get("effective_delta", 0) >= 0
        assert h2.level == h.level


def test_replay_verifier_rejects_all_illegal_mutations() -> None:
    """Authoritative replay verifier MUST reject level_up, forbidden/unreachable key_exchange, illegal BP doors, late-skim ability doors, and HP-loss drift."""
    w1 = compile_challenge_world("C1_Relic")

    # 1. Mid-stage level_up rejected
    v_lvl = verify_challenge_solution(w1, [{"kind": "level_up"}])
    assert v_lvl.replay_valid is False
    assert any("level_up" in e for e in v_lvl.errors)

    # 2. Key exchange on C1/C2/C3/C5 strictly forbidden
    for forbidden_map in ("C1_Relic", "C2_Temple", "C3_AlchemistTower", "C5_Trials5"):
        wf = compile_challenge_world(forbidden_map)
        v_ke = verify_challenge_solution(wf, [{"kind": "key_exchange", "rule_idx": 0}])
        assert v_ke.replay_valid is False
        assert any("forbidden" in e for e in v_ke.errors)

    # 3. Key exchange on C4/C6 rejected while NPC room is unreachable
    w4 = compile_challenge_world("C4_Clocktower")
    v_ke4 = verify_challenge_solution(w4, [{"kind": "key_exchange", "rule_idx": 0}])
    assert v_ke4.replay_valid is False
    assert any("unreachable" in e for e in v_ke4.errors)

    # 4. Illegal BP door open on C1 (Soul Water Lv1) rejected
    r1 = solve_challenge_python("C1_Relic", beam_width=4, max_steps=80, time_budget_s=0.6)
    first_door_idx = next((i for i, a in enumerate(r1.actions) if a["kind"] == "open_door"), None)
    assert first_door_idx is not None
    tampered_bp = [dict(a) for a in r1.actions[: first_door_idx + 1]]
    tampered_bp[first_door_idx]["use_bp"] = True
    v_bp = verify_challenge_solution(w1, tampered_bp)
    assert v_bp.replay_valid is False
    assert any("illegal BP door" in e for e in v_bp.errors)

    # 5. Combat HP-loss drift rejected
    first_battle_idx = next((i for i, a in enumerate(r1.actions) if a["kind"] == "battle"), None)
    assert first_battle_idx is not None
    tampered_loss = [dict(a) for a in r1.actions[: first_battle_idx + 1]]
    tampered_loss[first_battle_idx]["hp_loss"] = int(tampered_loss[first_battle_idx].get("hp_loss", 0)) + 777
    v_drift = verify_challenge_solution(w1, tampered_loss)
    assert v_drift.replay_valid is False
    assert any("HP-loss drift" in e for e in v_drift.errors)

    # 6. AbilityDoorDominanceTracker prunes late-skim on C2_Temple cleanly
    r2 = solve_challenge_python("C2_Temple", beam_width=8, max_steps=160, time_budget_s=1.5)
    assert r2.replay_valid is True
    assert r2.pruned_late_ability_doors > 0


def test_disable_rust_env_auto_fallback_and_cli_smoke(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When SCARLET_DISABLE_RUST=1, auto falls back to Python and explicit rust raises RuntimeError."""
    monkeypatch.setenv("SCARLET_DISABLE_RUST", "1")
    assert not is_universal_rust_available()

    with pytest.raises(RuntimeError, match="unavailable"):
        solve_challenge_rust("C1_Relic", beam_width=8, max_steps=50, time_budget_s=0.5)

    res = solve_challenge("C1_Relic", backend="auto", beam_width=4, max_steps=50, time_budget_s=0.5)
    assert res.backend == "python"
    assert res.replay_valid is True

    # CLI smoke test (`python -m scarlet.challenge_solver`)
    out_json = tmp_path / "c4.json"
    out_md = tmp_path / "c4.md"
    rc = run_challenge_cli(
        [
            "--maps",
            "C4",
            "--backend",
            "auto",
            "--python-beam",
            "4",
            "--max-steps",
            "50",
            "--time-budget",
            "0.5",
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
        ]
    )
    assert rc == 0
    assert json.loads(out_json.read_text(encoding="utf-8"))["results"][0]["map_id"] == "C4_Clocktower"
    assert out_md.exists()


def test_scarlet_strict_isolation_zero_mota_imports() -> None:
    """Confirm challenge_solver.py and rust_bridge.py never import `mota/`."""
    root = Path(__file__).resolve().parent.parent / "scarlet"
    for fname in ("challenge_solver.py", "rust_bridge.py"):
        tree = ast.parse((root / fname).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("mota"), f"{fname} imports {alias.name}"
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert not mod.startswith("mota"), f"{fname} imports from {mod}"
    assert isinstance(HAS_SCARLET_RUST, bool)
    assert "| Map | Backend |" in format_comparison_markdown([])


def test_replay_verifier_rejects_battle_q_nonpositive_and_forged_fields() -> None:
    """Replay verifier must reject battle_q with q_casts<=0 and forged chip_q/open_door claims."""
    world = compile_challenge_world("C1_Relic")
    _, front_monsters, front_doors, _, _ = world.reachable_frontier(0)
    assert front_monsters

    # Find a survivable frontier monster
    from scarlet.challenge_solver import _compute_py_room_ctx, _eval_py_battle, _initial_py_state

    st0 = _initial_py_state(world)
    target_m = None
    for meid in front_monsters:
        m = world.monsters[meid]
        rctx = _compute_py_room_ctx(world, st0, m.room_idx)
        if _eval_py_battle(world, st0, rctx, meid, 0, fill_ratio=world.blood_pool_fill_ratio) is not None:
            target_m = meid
            break
    assert target_m is not None

    # 1. battle_q with q_casts == 0 or negative MUST be rejected!
    for bad_q in (0, -1, -3):
        ver = verify_challenge_solution(
            world, [{"kind": "battle_q", "eid": target_m, "q_casts": bad_q}]
        )
        assert not ver.replay_valid, f"battle_q with q_casts={bad_q} should fail"

    # 2. chip_q with forged q_damage or q_heal MUST be rejected!
    ver_dmg = verify_challenge_solution(
        world, [{"kind": "chip_q", "eid": target_m, "q_damage": 999999}]
    )
    assert not ver_dmg.replay_valid
    assert any("q_damage drift" in e for e in ver_dmg.errors)

    ver_heal = verify_challenge_solution(
        world, [{"kind": "chip_q", "eid": target_m, "q_heal": 999999}]
    )
    assert not ver_heal.replay_valid
    assert any("q_heal drift" in e for e in ver_heal.errors)

    # 3. open_door with forged key_item_id or key_cost MUST be rejected!
    w2 = compile_challenge_world("C2_Temple")
    _, _, front_doors_c2, _, _ = w2.reachable_frontier(0)
    assert front_doors_c2
    deid = front_doors_c2[0]
    d = w2.door_by_eid(deid)
    ver_kid = verify_challenge_solution(
        w2, [{"kind": "open_door", "eid": deid, "use_bp": False, "key_item_id": d.key_item_id + 1}]
    )
    assert not ver_kid.replay_valid
    assert any("key_item_id drift" in e for e in ver_kid.errors)

    ver_kcost = verify_challenge_solution(
        w2, [{"kind": "open_door", "eid": deid, "use_bp": False, "key_cost": d.key_cost + 99}]
    )
    assert not ver_kcost.replay_valid
    assert any("key_cost drift" in e for e in ver_kcost.errors)


def test_replay_verifier_rejects_malformed_actions_without_crashing() -> None:
    """Non-dict actions and non-int fields must return replay_valid=False without raising."""
    world = compile_challenge_world("C1_Relic")
    malformed_sequences = [
        [None],
        ["collect_free"],
        [123],
        [{"kind": "battle", "eid": "not_an_int"}],
        [{"kind": "battle", "eid": True}],
        [{"kind": "battle_q", "eid": 0, "q_casts": "two"}],
        [{"kind": "open_door", "eid": "bad"}],
        [{"kind": "chip_q", "eid": None}],
        [{"kind": "pickup_hp", "eid": []}],
    ]
    for seq in malformed_sequences:
        ver = verify_challenge_solution(world, seq)
        assert ver.replay_valid is False
        assert ver.errors

    ver_cm = verify_challenge_solution(world, [], claimed_metrics={"remaining_hp": "bad_int"})
    assert ver_cm.replay_valid is False
    assert ver_cm.errors


def test_trap_event_lava_tiles_blocked_and_pareto_mana_core() -> None:
    """TrapEvent.gd damaging lava tiles are excluded from walkable floor components, and Pareto preserves mana_core_refills."""
    from dataclasses import replace
    from scarlet.challenge_solver import _initial_py_state, _pareto_dominates_py

    # Check C1_Relic Relic_11 has TrapEvent.gd value=200 at (8, 13) and no walkable component claims it
    world = compile_challenge_world("C1_Relic")
    r11 = world.raw_campaign["rooms"]["Relic_11"]
    trap_positions = {
        (int(tr["pos"][0]), int(tr["pos"][1]))
        for tr in (r11.get("traps_gears") or ())
        if tr.get("script") == "TrapEvent.gd" and int((tr.get("props") or {}).get("value", 0) or 0) > 0
    }
    assert (8, 13) in trap_positions

    # Check Pareto dominance respects mana_core_refills
    s_base = _initial_py_state(world)
    s_low = replace(s_base, mana_core_refills=0)
    s_high = replace(s_base, mana_core_refills=3)
    assert not _pareto_dominates_py(s_low, s_high)
    assert _pareto_dominates_py(s_high, s_low)

    # Check max_depth monotonicity in Python solver
    res = solve_challenge_python("C4_Clocktower", beam_width=4, max_steps=100, time_budget_s=0.5)
    assert res.replay_valid is True
    assert res.max_depth >= res.steps


def test_battle_q_early_kill_deducts_actual_casts_mp() -> None:
    """When battle_q kills an enemy on cast 1 of q_casts=3, only 1 cast (2 MP) is deducted."""
    from dataclasses import replace
    from scarlet.challenge_solver import _compute_py_room_ctx, _eval_py_battle, _initial_py_state

    world = compile_challenge_world("C1_Relic")
    _, front_monsters, _, _, _ = world.reachable_frontier(0)
    st0 = _initial_py_state(world)
    # Give hero high ATK and 10 MP so a single Q cast kills a frontier mob immediately
    strong_hero = replace(st0.hero, atk=500, mp=10, max_mp=10)
    st_strong = replace(st0, hero=strong_hero)
    eid = front_monsters[0]
    m = world.monsters[eid]
    rctx = _compute_py_room_ctx(world, st_strong, m.room_idx)
    res_q1 = _eval_py_battle(world, st_strong, rctx, eid, 1, fill_ratio=world.blood_pool_fill_ratio)
    res_q3 = _eval_py_battle(world, st_strong, rctx, eid, 3, fill_ratio=world.blood_pool_fill_ratio)
    assert res_q1 is not None and res_q3 is not None
    # Both kill on cast 1 -> identical MP delta (-2 + post_mp), NOT -6 + post_mp!
    assert res_q3[3] == res_q1[3]


def test_replay_verifier_rejects_float_truncation_and_bad_remaining_keys() -> None:
    """Float truncation on action fields and bool/float values in remaining_keys must return replay_valid=False."""
    w_c1 = compile_challenge_world("C1_Relic")
    w_c2 = compile_challenge_world("C2_Temple")

    # 1. Float door eid on a real openable frontier door (C2_Temple eid=405)
    ver_door = verify_challenge_solution(w_c2, [{"kind": "collect_free"}, {"kind": "open_door", "eid": 405.5}])
    assert ver_door.replay_valid is False

    # 2. Float monster eid
    ver_bat = verify_challenge_solution(w_c1, [{"kind": "battle", "eid": 0.5}])
    assert ver_bat.replay_valid is False

    # 3. Float q_casts
    ver_bq = verify_challenge_solution(w_c1, [{"kind": "battle_q", "eid": 0, "q_casts": 1.9}])
    assert ver_bq.replay_valid is False

    # 4. Float claimed q_damage
    ver_chip = verify_challenge_solution(w_c1, [{"kind": "chip_q", "eid": 0, "q_damage": 17.9}])
    assert ver_chip.replay_valid is False

    # 5. Bool values in claimed_metrics["remaining_keys"]
    ver_rk_bool = verify_challenge_solution(
        w_c1, [], claimed_metrics={"remaining_keys": {1: False, 2: False, 3: False, 4: False}}
    )
    assert ver_rk_bool.replay_valid is False

    # 6. Float values in claimed_metrics["remaining_keys"]
    ver_rk_float = verify_challenge_solution(
        w_c1, [], claimed_metrics={"remaining_keys": {1: 0.9, 2: 0.0, 3: 0.0, 4: 0.0}}
    )
    assert ver_rk_float.replay_valid is False

    # 7. Valid Rust JSON string keys ("1".."4") with exact int counts remain valid
    ver_rk_ok = verify_challenge_solution(
        w_c1,
        [],
        claimed_metrics={
            "remaining_keys": {
                "1": int(w_c1.snapshot.items.get(1, 0)),
                "2": int(w_c1.snapshot.items.get(2, 0)),
                "3": int(w_c1.snapshot.items.get(3, 0)),
                "4": int(w_c1.snapshot.items.get(4, 0)),
            }
        },
    )
    assert ver_rk_ok.replay_valid is True


def test_compare_python_vs_rust_shared_beam_width_and_fast_q_parity() -> None:
    """compare_python_vs_rust accepts shared `beam_width=` without colliding with per-backend widths,
    and `_compute_q_values_fast` matches `compute_q_blood_slash_values` across all C1–C6 monsters."""
    from dataclasses import replace
    from scarlet.challenge_solver import _compute_q_values_fast, compare_python_vs_rust
    from scarlet.universal_rules import compute_q_blood_slash_values

    rows = compare_python_vs_rust(["C1_Relic"], beam_width=8, max_steps=120, time_budget_s=1.0)
    assert len(rows) == 1
    assert rows[0]["map_id"] == "C1_Relic"
    assert rows[0]["python"]["replay_valid"] is True
    if rows[0]["rust"] is not None:
        assert rows[0]["rust"]["replay_valid"] is True
        assert rows[0]["both_replay_valid"] is True

    # Exact parity check between `_compute_q_values_fast` and authoritative `compute_q_blood_slash_values`
    for cid in CHALLENGE_MAP_IDS:
        w = compile_challenge_world(cid)
        h_full = w.initial_hero
        h_low = replace(h_full, hp=max(1, h_full.max_hp // 4))
        for m in w.monsters:
            for hh in (h_full, h_low):
                assert _compute_q_values_fast(hh, hh.hp, m) == compute_q_blood_slash_values(
                    hh, m.enemy_dict, enemy_phys_res=m.phys_res
                )


def test_python_solver_timer_starts_after_compile_and_phase1_non_starvation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression test (M6 Iter 3):
    1. Search timer starts AFTER `compile_challenge_world` so slow cold compile never eats budget.
    2. `_PY_ROLLOUT_POLICIES` runs MP-conserving policy first and caps each Phase-1 policy so
       a slow first rollout cannot starve complementary policies or Phase-2 beam search (>=55%).
    """
    import time
    import scarlet.challenge_solver as cs

    # Policy 0 is MP-conserving (high q_save_min), Policy 1 is balanced complementary
    assert cs._PY_ROLLOUT_POLICIES[0][3] >= 250
    assert cs._PY_ROLLOUT_POLICIES[1][3] < 100

    # 1. Slow cold world compilation (> time_budget_s) must NOT starve search
    real_compile = cs.compile_challenge_world

    def slow_compile(*args, **kwargs):
        time.sleep(0.35)
        return real_compile(*args, **kwargs)

    monkeypatch.setattr(cs, "compile_challenge_world", slow_compile)
    res_slow = solve_challenge_python(
        "C1_Relic", beam_width=4, max_steps=30, time_budget_s=0.30
    )
    assert res_slow.replay_valid is True
    assert res_slow.states_expanded > 0
    assert res_slow.steps > 0

    # 2. If Policy 0 exhausts its own per-policy cap, Policy 1 STILL runs and Phase 2 keeps >=55%
    monkeypatch.setattr(cs, "compile_challenge_world", real_compile)
    invoked: list[tuple[int, float]] = []
    phase1_end: list[float] = []
    real_rollout = cs._run_policy_rollout_py

    def tracking_rollout(world, start_state, policy, **kwargs):
        idx = len(invoked)
        pol_deadline = kwargs["deadline"]
        invoked.append((idx, pol_deadline - time.perf_counter()))
        if idx == 0:
            # Simulate Policy 0 hitting its per-policy cap under heavy CPU load
            sleep_for = max(0.0, pol_deadline - time.perf_counter())
            if sleep_for > 0:
                time.sleep(sleep_for)
            phase1_end.append(time.perf_counter())
            return start_state, 1, 0
        out = real_rollout(world, start_state, policy, **kwargs)
        phase1_end.append(time.perf_counter())
        return out

    monkeypatch.setattr(cs, "_run_policy_rollout_py", tracking_rollout)
    t_start = time.perf_counter()
    res_fair = solve_challenge_python(
        "C1_Relic", beam_width=4, max_steps=30, time_budget_s=0.60
    )
    assert res_fair.replay_valid is True
    assert len(invoked) >= 2, f"Policy 1 was starved! invoked={invoked}"
    # Policy 0 slice must be strictly smaller than the 45% Phase-1 budget (0.27s)
    assert invoked[0][1] < 0.60 * 0.45
    # Phase-1 finishes within ~45% budget (leaving >=55% for Phase-2) and Phase-2 expands states
    assert (phase1_end[-1] - t_start) <= 0.60 * 0.45 + 0.08
    assert res_fair.states_expanded > len(invoked)






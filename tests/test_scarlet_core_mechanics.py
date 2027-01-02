"""Comprehensive unit & integration tests for Scarlet Milestone M1 core mechanics (F1–F6)."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import time

import pytest

import scarlet.universal_rules as universal_rules_mod
from scarlet.advisor import generate_tactical_advice
from scarlet.cradle_full_solver import (
    CradleFullAction,
    CradleFullSimulator,
    load_c1_relic_map,
)
from scarlet.cradle_rules import simulate_cradle_battle
from scarlet.live_save import (
    DEFAULT_SCARLET_DB_DIR,
    LiveSaveSnapshot,
    ScarletDatabase,
    _parse_int_id_list,
    align_snapshot_to_database,
    build_challenge_initial_snapshot,
)
from scarlet.route_advisor import (
    ResidualRouteEnv,
    SimAction,
    _has_revenge_branch,
    _parse_aura_value,
    _score_state,
    plan_live_routes,
    verify_route_replay,
)
from scarlet.universal_rules import (
    ALLIED_UNIT_SKILLS,
    BRANCH_STATES,
    UNIQUE_EQUIP_CATEGORIES,
    HeroEffectiveStats,
    HeroStats,
    RoomCombatContext,
    SoulWaterSpec,
    _monster_to_enemy_dict,
    apply_ability_seed,
    apply_exp_gain,
    apply_heal_with_blood_pool,
    assess_monster_combat,
    can_open_door_with_bp,
    compute_equip_modifiers,
    compute_hero_effective_stats,
    compute_q_blood_slash_values,
    compute_room_combat_context,
    find_unique_equip_conflicts,
    forecast_next_level,
    get_equip_unique_categories,
    get_equip_unique_category,
    is_allied_unit,
    simulate_universal_battle,
    soul_water_capabilities,
    withdraw_blood_pool,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _db() -> ScarletDatabase:
    if not (DEFAULT_SCARLET_DB_DIR / "index.json").is_file():
        pytest.skip("datasets/scarlet not present")
    return ScarletDatabase(DEFAULT_SCARLET_DB_DIR)


def _make_snapshot(
    *,
    level: int = 10,
    hp: int = 5000,
    max_hp: int = 5000,
    mp: int = 10,
    max_mp: int = 10,
    atk: int = 50,
    defense: int = 50,
    mdef: int = 100,
    spd: int = 20,
    exp: int = 0,
    gold: int = 500,
    blood_point: int = 3,
    hp_pool: int = 0,
    talent_point: int = 0,
    max_talent_point: int = 0,
    items: dict | None = None,
    equip: dict | None = None,
    equip_pool: object = None,
    talents: dict | None = None,
    skills: list | None = None,
    formula: object = None,
    mode: str = "challenge",
    mission_id: int = 1,
    room_id: str = "Relic_00",
    pos: tuple[int, int] = (2, 2),
) -> LiveSaveSnapshot:
    gd: dict = {
        "level": level,
        "hp": hp,
        "maxHp": max_hp,
        "mp": mp,
        "maxMp": max_mp,
        "atk": atk,
        "def": defense,
        "mdef": mdef,
        "spd": spd,
        "exp": exp,
        "gold": gold,
        "bloodPoint": blood_point,
        "hp_pool": hp_pool,
        "talent_point": talent_point,
        "max_talent_point": max_talent_point,
        "gameDifficulty": 1,
        "item": items if items is not None else {"89": 1, "90": 1},
        "equip": equip if equip is not None else {"weapon": None},
        "talent": talents if talents is not None else {},
        "skill": skills if skills is not None else ["10002"],
        "formula": formula if formula is not None else [],
        "gameVariables": {
            "challengeMode": mode == "challenge",
            "SelectMissionId": mission_id,
            "mapName": room_id,
            "EnteredMaps": [room_id],
            "skills_battleReady": skills if skills is not None else ["10002"],
        },
    }
    if equip_pool is not None:
        gd["equip_pool"] = equip_pool
    return LiveSaveSnapshot.from_save_dict(
        {
            "time": 1750226200.0,
            "gameData": gd,
            "playerData": {"Player": {"mapKey": room_id, "position": f"({pos[0]}, {pos[1]})", "direction": 3}},
            "mapData": {},
        }
    )


# ---------------------------------------------------------------------------
# F1: e66a071 sync integrity & contract alias
# ---------------------------------------------------------------------------


def test_f1_e66a071_files_and_contracts_intact():
    assert (REPO_ROOT / "ScarletAdvisor.pyw").is_file()
    assert (REPO_ROOT / "scarlet" / "qt_app.py").is_file()
    assert (REPO_ROOT / "scripts" / "build_scarlet_exe.py").is_file()
    assert HeroStats is HeroEffectiveStats
    db = _db()
    snap = build_challenge_initial_snapshot(db, "C1")
    assert snap is not None
    assert snap.room_id == "Relic_00"


# ---------------------------------------------------------------------------
# F2 & D12: Post-campaign level settlement only + zero mid-stage EXP bias
# ---------------------------------------------------------------------------


def test_f2_d12_levels_json_alignment_and_lv25_cap():
    db = _db()
    # Lv1 -> Lv2 matches levels["1"]: expmax=250, atkup=1, defup=1, mdefup=3, spdup=0, maxhpup=100
    s1 = _make_snapshot(level=1, hp=1000, max_hp=1000, atk=5, defense=5, mdef=0, spd=5, exp=0)
    h1 = compute_hero_effective_stats(s1, db)
    fc1 = forecast_next_level(h1, db)
    assert fc1["settled_after_campaign"] is True
    assert fc1["at_max_level"] is False
    assert fc1["exp_to_next"] == 250
    assert fc1["gains"]["max_hp"] == 100

    # Post-campaign settlement (default settled_after_campaign=True)
    h2, lvls = apply_exp_gain(h1, 250, db)
    assert lvls == 1
    assert h2.level == 2
    assert (h2.atk, h2.defense, h2.mdef, h2.spd, h2.max_hp) == (6, 6, 3, 5, 1100)

    # Mid-stage guard: settled_after_campaign=False never levels up
    h_mid, lvls_mid = apply_exp_gain(h1, 99999, db, settled_after_campaign=False)
    assert lvls_mid == 0
    assert h_mid.level == 1
    assert h_mid.exp == 99999

    # Tier-break spike verification: Lv9 -> Lv10 uses levels["9"] (atkup=10, maxhpup=500), NOT levels["10"] (6, 300)
    s9 = _make_snapshot(level=9, hp=7500, max_hp=7500, atk=48, defense=48, mdef=144, spd=26, exp=0)
    h9 = compute_hero_effective_stats(s9, db)
    h10, lvls9 = apply_exp_gain(h9, 2500, db)
    assert lvls9 == 1 and h10.level == 10
    assert h10.atk == 58 and h10.max_hp == 8000

    # Lv25 max-level sentinel guard: never advances to Lv26 even with huge EXP
    s25 = _make_snapshot(level=25, hp=240000, max_hp=240000, atk=2400, defense=2400, mdef=7200, spd=1200)
    h25 = compute_hero_effective_stats(s25, db)
    fc25 = forecast_next_level(h25, db)
    assert fc25["at_max_level"] is True
    assert fc25["settled_after_campaign"] is True
    h25_after, lvls25 = apply_exp_gain(h25, 10**9, db)
    assert lvls25 == 0
    assert h25_after.level == 25


def test_f2_d12_cradle_full_solver_levels_lookup_alignment():
    cmap = load_c1_relic_map()
    sim = CradleFullSimulator(cmap, immediate_level_up=True)
    st = sim.make_initial_state()
    assert st.level == 2 and st.max_hp == 1100 and st.atk == 7 and st.base_atk == 6
    # Grant exact Lv2 expmax (350): must apply levels[2] (+1 atk, +1 def, +3 shield, +200 max_hp), NOT levels[3] (+300 max_hp)
    sim._grant_exp(st, 350)
    assert st.level == 3
    assert st.atk == 8 and st.base_atk == 7
    assert st.defense == 7 and st.shield == 6
    assert st.max_hp == 1300 and st.base_max_hp == 1300


def test_f2_zero_exp_scoring_bias_in_advisor_and_route_advisor():
    db = _db()
    snap = build_challenge_initial_snapshot(db, "C1")
    assert snap is not None
    res = align_snapshot_to_database(snap, db)
    level_data = db.load_level(res.level_file)

    # 1. Verify route_advisor _score_state has 0 sensitivity to EXP across all 4 strategies
    env = ResidualRouteEnv(res, db, level_data)
    s0 = env.initial_state
    st_low_exp = replace(s0, hero=replace(s0.hero, exp=0), monsters_killed=1)
    st_high_exp = replace(s0, hero=replace(s0.hero, exp=999999), monsters_killed=1)
    for strat in ("balanced_optimal", "hp_optimal", "growth_optimal", "key_conserving"):
        assert _score_state(env, s0, st_low_exp, strat) == pytest.approx(
            _score_state(env, s0, st_high_exp, strat)
        )

    # 2. Verify advisor.py gives identical battle score regardless of monster EXP
    res_a = align_snapshot_to_database(snap, db)
    rep_a = generate_tactical_advice(res_a, db, include_routes=False, top_k=20)
    battle_recs_a = {
        (r.room_id, r.metrics["enemy_name"], tuple(r.pos)): r.score
        for r in rep_a.recommendations
        if r.action_type in ("battle", "battle_q")
    }
    assert battle_recs_a

    # Mutate all monsters' EXP across every room to 999999 and verify battle scores are identical
    for rm in res_a.rooms.values():
        for m in rm.monsters:
            m["exp"] = 999999
    rep_b = generate_tactical_advice(res_a, db, include_routes=False, top_k=20)
    battle_recs_b = {
        (r.room_id, r.metrics["enemy_name"], tuple(r.pos)): r.score
        for r in rep_b.recommendations
        if r.action_type in ("battle", "battle_q")
    }
    assert battle_recs_a == battle_recs_b

    # 3. Verify growth_optimal strategy label is no longer "冲级"
    bundle = plan_live_routes(res, db, top_routes=4, horizon_steps=5)
    for rt in bundle.routes:
        assert "冲级" not in rt.strategy_label
        assert rt.final_state["levels_gained"] == 0


# ---------------------------------------------------------------------------
# F3: Complete Ability Seeds (74..83) & levels.json base stat caps
# ---------------------------------------------------------------------------


def test_f3_all_ten_ability_seeds_and_level_caps():
    db = _db()
    # Lv10 caps: atkmax=78, defmax=78, mdefmax=234, spdmax=35, maxhpmax=9000
    snap = _make_snapshot(level=10, hp=6000, max_hp=6000, atk=50, defense=50, mdef=100, spd=20)
    hero = compute_hero_effective_stats(snap, db)

    expected = [
        (74, "atk", "atk", "base_atk", 2),
        (75, "def", "defense", "base_def", 2),
        (76, "spd", "spd", "base_spd", 1),
        (77, "mdef", "mdef", "base_mdef", 6),
        (78, "max_hp", "max_hp", "base_max_hp", 200),
        (79, "atk", "atk", "base_atk", 10),
        (80, "def", "defense", "base_def", 10),
        (81, "spd", "spd", "base_spd", 5),
        (82, "mdef", "mdef", "base_mdef", 30),
        (83, "max_hp", "max_hp", "base_max_hp", 1000),
    ]
    for sid, key, eff_attr, base_attr, gain in expected:
        h_new, delta = apply_ability_seed(hero, sid, db)
        assert delta == {key: gain}, f"seed {sid} failed: {delta}"
        assert getattr(h_new, eff_attr) == getattr(hero, eff_attr) + gain
        assert getattr(h_new, base_attr) == getattr(hero, base_attr) + gain

    # Partial clamp near cap (Lv10 atkmax=78, cur base_atk=75, seed 79 (+10) -> +3 only)
    snap_near = _make_snapshot(level=10, atk=75, defense=78, mdef=250, spd=35, max_hp=9000, hp=12000)
    h_near = compute_hero_effective_stats(snap_near, db)
    h_clamped, d_atk = apply_ability_seed(h_near, 79, db)
    assert d_atk == {"atk": 3}
    assert h_clamped.base_atk == 78 and h_clamped.atk == 78

    # At cap -> 0 gain
    h_at_cap, d_def = apply_ability_seed(h_near, 75, db)
    assert d_def == {"def": 0}
    assert h_at_cap.base_def == 78 and h_at_cap.defense == 78

    # Already over cap (base_mdef=250 > mdefmax=234) -> NEVER reduced!
    h_over, d_mdef = apply_ability_seed(h_near, 82, db)
    assert d_mdef == {"mdef": 0}
    assert h_over.base_mdef == 250 and h_over.mdef == 250

    # Overheal HP preserved on MaxHP seed (hp=12000 > max_hp=8500 -> max_hp=9000, hp stays 12000)
    snap_oh = _make_snapshot(level=10, hp=12000, max_hp=8500)
    h_oh = compute_hero_effective_stats(snap_oh, db)
    h_oh2, d_hp = apply_ability_seed(h_oh, 83, db)
    assert d_hp == {"max_hp": 500}
    assert h_oh2.max_hp == 9000 and h_oh2.hp == 12000

    # With equip_pct (+20% ATK from 127 暗影魔珠 in stealth): effective ATK updates consistently
    snap_pct = _make_snapshot(level=10, atk=50, equip={"weapon": None, "jewery_1": "127"})
    h_pct = compute_hero_effective_stats(snap_pct, db, stealth_stacks=1)  # atk_pct = 0.2 + 0.3 = 0.5 -> floor(50*1.5)=75
    assert h_pct.atk == 75
    h_pct2, d_pct = apply_ability_seed(h_pct, 79, db)  # base_atk 50 -> 60, eff = floor(60 * 1.5) = 90 (+15)
    assert h_pct2.base_atk == 60
    assert h_pct2.atk == 90
    assert d_pct == {"atk": 15}

    # Unknown seed ID never raises
    h_unk, d_unk = apply_ability_seed(hero, 9999, db)
    assert h_unk == hero and d_unk == {}


def test_f3_cradle_full_solver_ability_seed_clamping():
    cmap = load_c1_relic_map()
    sim = CradleFullSimulator(cmap, apply_seed_stats=True)
    st = sim.make_initial_state()
    # At Lv2: atkmax=6, defmax=6, mdefmax=18. C1 starts with base_atk=6, base_def=6, base_mdef=3.
    seed_74 = next(it.idx for it in cmap.items if it.item_id == 74)
    seed_77 = next(it.idx for it in cmap.items if it.item_id == 77)
    st1 = sim.apply_action(st, CradleFullAction("collect_item", seed_74))
    assert st1 is not None
    assert st1.base_atk == 6 and st1.atk == 7  # clamped at Lv2 atkmax=6!
    st2 = sim.apply_action(st1, CradleFullAction("collect_item", seed_77))
    assert st2 is not None
    assert st2.base_mdef == 9 and st2.shield == 9  # headroom 15 -> +6 applied!


# ---------------------------------------------------------------------------
# F4: 玲珑魂水 Lv0–8 BP door legality & heal/MP scaling
# ---------------------------------------------------------------------------


def test_f4_soul_water_all_nine_tiers_and_bp_door_matrix():
    expected_tiers = [
        (0, {}, 0, 0.0, 0, None, None),
        (1, {90: 1}, 3, 0.20, 0, None, None),
        (2, {"91": 1}, 5, 0.20, 0, None, None),
        (3, {92: 1}, 6, 0.20, 2, None, None),
        (4, {"93": 1}, 8, 0.20, 2, None, None),
        (5, {94: 1}, 9, 0.25, 2, 1, None),
        (6, {"95": 1}, 11, 0.25, 2, 1, None),
        (7, {96: 1}, 13, 0.25, 2, 1, 3),
        (8, {"90": 1, "97": 1}, 15, 0.30, 3, 1, 3),  # highest owned tier wins
    ]
    for lvl, items, max_bp, heal_pct, heal_mp, y_cost, b_cost in expected_tiers:
        spec = soul_water_capabilities(items)
        assert isinstance(spec, SoulWaterSpec)
        assert spec == SoulWaterSpec(
            level=lvl,
            max_bp=max_bp,
            heal_pct=heal_pct,
            heal_mp=heal_mp,
            yellow_door_bp_cost=y_cost,
            blue_door_bp_cost=b_cost,
            red_door_bp_cost=None,
            green_door_bp_cost=None,
        )
        # Yellow door (key_item_id=1)
        assert can_open_door_with_bp(items, 1, 1, 15) == ((True, 1) if lvl >= 5 else (False, 0))
        assert can_open_door_with_bp(items, 1, 3, 15) == ((True, 3) if lvl >= 5 else (False, 0))
        # Blue door (key_item_id=2)
        assert can_open_door_with_bp(items, 2, 1, 15) == ((True, 3) if lvl >= 7 else (False, 0))
        assert can_open_door_with_bp(items, 2, 2, 15) == ((True, 6) if lvl >= 7 else (False, 0))
        assert can_open_door_with_bp(items, 2, 2, 5) == (False, 0)  # insufficient BP for 2 blue doors (needs 6)
        # Red (3) & Green (4) doors NEVER allowed with BP even at Lv8 with 15 BP
        assert can_open_door_with_bp(items, 3, 1, 15) == (False, 0)
        assert can_open_door_with_bp(items, 4, 1, 15) == (False, 0)
        # Zero / negative door_count always rejected
        assert can_open_door_with_bp(items, 1, 0, 15) == (False, 0)
        assert can_open_door_with_bp(items, 1, -1, 15) == (False, 0)


def test_f4_c3_alchemist_tower_00_forbids_illegal_lv1_bp_doors():
    db = _db()
    snap = build_challenge_initial_snapshot(db, "C3")
    assert snap is not None
    assert snap.room_id == "AlchemistTower-00"
    assert snap.items.get("90") == 1  # 玲珑魂水·1级
    res = align_snapshot_to_database(snap, db)

    # Route planner MUST produce 0 illegal BP door openings at AlchemistTower-00 [15, 19]
    bundle = plan_live_routes(res, db, top_routes=4, horizon_steps=7)
    for rt in bundle.routes:
        for st in rt.steps:
            assert "血点强开" not in st.cost_summary

    # Tactical advisor MUST NOT recommend BP door opening at Lv1
    report = generate_tactical_advice(res, db, include_routes=False)
    for r in report.recommendations:
        assert not r.metrics.get("uses_blood_point", False)
    for dw in report.what_if["doors"]:
        assert "血点强开" not in dw["cost_desc"]


def test_f4_cradle_full_solver_bp_door_and_heal_edge_cases():
    cmap = load_c1_relic_map()
    sim_lv7 = CradleFullSimulator(cmap, blood_point_level_override=7)
    st7 = sim_lv7.make_initial_state()
    blue_door = next(d.idx for d in cmap.doors if d.check_item_id == 2 and d.cost_item)
    # Insufficient BP (2 < 3) must return (False, 0, 0), NOT (False, 0, 3)
    st7.blood_points = 2
    assert sim_lv7.can_open_door(st7, blue_door, use_blood_point=True) == (False, 0, 0)
    # Sufficient BP (3 >= 3) returns (True, 0, 3)
    st7.blood_points = 3
    assert sim_lv7.can_open_door(st7, blue_door, use_blood_point=True) == (True, 0, 3)

    # Lv8 blood-point heal: 30% max_hp + 3 MP
    sim_lv8 = CradleFullSimulator(cmap, blood_point_level_override=8)
    st8 = sim_lv8.make_initial_state()
    st8.hp = 500
    st8.mp = 2
    st8.max_mp = 10
    st8_after = sim_lv8.apply_action(st8, CradleFullAction("use_blood_point"))
    assert st8_after is not None
    assert st8_after.hp == 500 + int(0.30 * st8.max_hp)
    assert st8_after.mp == 5  # +3 MP


# ---------------------------------------------------------------------------
# F5: 血精石 (hp_pool) overflow, R-key withdrawal, 【复仇】 threshold & overheal
# ---------------------------------------------------------------------------


def test_f5_blood_pool_overflow_withdraw_revenge_and_overheal():
    # Without blood pool: excess discarded
    assert apply_heal_with_blood_pool(900, 1000, 0, 500, has_blood_pool=False) == (1000, 0)
    # With blood pool: 1:1 overflow banking
    assert apply_heal_with_blood_pool(900, 1000, 100, 500, has_blood_pool=True) == (1000, 500)
    # Non-positive heal is a no-op
    assert apply_heal_with_blood_pool(900, 1000, 100, 0, has_blood_pool=True) == (900, 100)
    assert apply_heal_with_blood_pool(900, 1000, 100, -50, has_blood_pool=True) == (900, 100)

    # C2 【复仇】 fill_ratio=0.49 (< 50% of 3000 = 1470): keeps HP < 1500, banks excess!
    hp, pool = apply_heal_with_blood_pool(1, 3000, 3000, 2000, has_blood_pool=True, fill_ratio=0.49)
    assert hp == 1470 and hp * 2 < 3000
    assert pool == 3000 + (2000 - 1469)

    # Withdrawal honors fill_ratio=0.49
    hp2, pool2, withdrawn = withdraw_blood_pool(500, 3000, 2000, fill_ratio=0.49)
    assert (hp2, pool2, withdrawn) == (1470, 1030, 970)
    # Already at/above fill_ratio -> withdraws 0, never reduces HP
    assert withdraw_blood_pool(1500, 3000, 2000, fill_ratio=0.49) == (1500, 2000, 0)

    # Overheal preservation (C4 11742/11400, C5 26730/24300, C6 37141/27900)
    hp_oh, pool_oh = apply_heal_with_blood_pool(37141, 27900, 0, 5000, has_blood_pool=True)
    assert hp_oh == 37141 and pool_oh == 5000
    assert withdraw_blood_pool(37141, 27900, 5000) == (37141, 5000, 0)


def test_f5_route_advisor_c5_overheal_preserved_and_blood_pool_heal_replay():
    db = _db()
    # C5 starts overhealed (26730/24300) with item 10 (血精石)
    snap_c5 = build_challenge_initial_snapshot(db, "C5")
    assert snap_c5 is not None
    assert snap_c5.stats["hp"] > snap_c5.stats["max_hp"]
    res_c5 = align_snapshot_to_database(snap_c5, db)
    lvl_c5 = db.load_level(res_c5.level_file)
    env_c5 = ResidualRouteEnv(res_c5, db, lvl_c5)
    assert env_c5.has_blood_pool is True

    # Executing collect_free (which includes HPMAX & HP pickups in C5 start room) must NEVER clamp overheal down!
    step_res = env_c5.apply_action(env_c5.initial_state, SimAction(kind="collect_free"))
    assert step_res is not None
    nxt_c5, _ = step_res
    assert nxt_c5.hero.hp >= env_c5.initial_state.hero.hp

    # Test blood_pool_heal (R key) replay on C2 (【复仇】 branch auto-detects fill_ratio=0.49)
    snap_c2 = build_challenge_initial_snapshot(db, "C2")
    assert snap_c2 is not None
    # Simulate player entering Temple_00 with 1 HP and 3000 hp_pool (死亡律动 start)
    c2_mod = replace(
        snap_c2,
        room_id="Temple_00",
        pos=(12, 14),
        stats={**snap_c2.stats, "hp": 1, "hp_pool": 3000},
        hp_pool=3000,
    )
    res_c2 = align_snapshot_to_database(c2_mod, db)
    env_c2 = ResidualRouteEnv(res_c2, db, db.load_level(res_c2.level_file))
    assert env_c2.blood_pool_fill_ratio == pytest.approx(0.49)
    ok, end_st, steps = verify_route_replay(env_c2, env_c2.initial_state, [SimAction(kind="blood_pool_heal")])
    assert ok is True
    assert len(steps) == 1 and steps[0].action_type == "blood_pool_heal"
    assert end_st.hero.hp == int(end_st.hero.max_hp * 0.49)
    assert end_st.hero.hp * 2 < end_st.hero.max_hp  # 【复仇】 preserved!


def test_f5_cradle_full_solver_blood_pool_and_overheal_replay():
    cmap = load_c1_relic_map()
    sim = CradleFullSimulator(cmap)
    st = sim.make_initial_state()
    st.has_blood_pool = True
    st.hp = 1500  # overhealed above max_hp=1100
    hpmax_idx = next(c.idx for c in cmap.consumables if c.ctype == "HPMAX")
    c_val = cmap.consumables[hpmax_idx].value
    st1 = sim.apply_action(st, CradleFullAction("collect_consumable", hpmax_idx))
    assert st1 is not None
    assert st1.hp == 1500  # overheal preserved!
    assert st1.hp_pool == c_val // 2  # excess banked 1:1 into hp_pool!

    # Now injure hero and replay use_blood_pool withdrawal
    st1.hp = 500
    rep = sim.replay([CradleFullAction("use_blood_pool")], initial_state=st1)
    assert rep["valid"] is True
    assert rep["final_state"].hp == 500 + c_val // 2
    assert rep["final_state"].hp_pool == 0


# ---------------------------------------------------------------------------
# F6: Expanded equipArr, 6 unique categories, passives, C6 allies, C2-C6 skills, Save schema
# ---------------------------------------------------------------------------


def test_f6_all_nine_new_equip_arr_keys_and_exact_scales():
    db = _db()
    codex = db.get_codex("equips").get("entries", {})

    # 86 晨曦魔咒 (EXTATKRAT: 25), 43 银河天光 (MAGRESBRK: 0.07), 110 祭献之颅 (MAPDAMRAT: -33, SKHEAL: 1.75),
    # 130 踏暗者 (MAPDAMRES: 50), 27 血腥创痕 (SKDAMRAT: 15), 82 使魔·伊壁鸠鲁 (SKHEAL: 1.5)
    _, m_ext = compute_equip_modifiers({"j1": "86"}, codex)
    assert m_ext["extra_attack_dmg_pct"] == pytest.approx(0.25)

    _, m_pen = compute_equip_modifiers({"w": "43"}, codex)
    assert m_pen["mag_pen"] == pytest.approx(0.07)

    _, m_skull = compute_equip_modifiers({"j1": "110"}, codex)
    assert m_skull["map_dmg_pct"] == pytest.approx(-0.33)
    assert m_skull["skill_heal_pct"] == pytest.approx(1.75)  # decimal float, NOT 0.0175!

    _, m_epi = compute_equip_modifiers({"j1": "82"}, codex)
    assert m_epi["skill_heal_pct"] == pytest.approx(1.50)

    _, m_boot = compute_equip_modifiers({"j1": "130"}, codex)
    assert m_boot["map_dmg_res"] == pytest.approx(0.50)

    _, m_sk = compute_equip_modifiers({"w": "27"}, codex)
    assert m_sk["skill_dmg_pct"] == pytest.approx(0.15)

    _, m_legacy = compute_equip_modifiers({"j1": "37", "j2": "124", "j3": "126"}, codex)
    assert m_legacy["atk_mag_bonus_ratio"] == pytest.approx(0.08)
    assert m_legacy["enmity_bonus"] == pytest.approx(0.20)
    assert m_legacy["stamina_bonus"] == pytest.approx(0.15)


def test_f6_all_six_unique_equip_categories_across_all_185_equips():
    db = _db()
    codex = db.get_codex("equips").get("entries", {})
    assert len(codex) == 185
    assert UNIQUE_EQUIP_CATEGORIES == ("鞋类", "魔盾类", "挂坠类", "魔药类", "钥匙盒类", "传奇级别")

    counts = {cat: 0 for cat in UNIQUE_EQUIP_CATEGORIES}
    for eid, entry in codex.items():
        cats = get_equip_unique_categories(entry)
        assert len(cats) <= 1, f"equip {eid} matched multiple categories: {cats}"
        for c in cats:
            counts[c] += 1

    assert counts == {
        "鞋类": 7,
        "魔盾类": 4,
        "挂坠类": 3,
        "魔药类": 12,
        "钥匙盒类": 3,
        "传奇级别": 7,
    }
    assert get_equip_unique_category(69, db) == "鞋类"
    assert get_equip_unique_category(89, db) == "魔盾类"
    assert get_equip_unique_category(85, db) == "挂坠类"
    assert get_equip_unique_category(104, db) == "魔药类"
    assert get_equip_unique_category(94, db) == "钥匙盒类"
    assert get_equip_unique_category(137, db) == "传奇级别"

    # Conflict detection: weapon 15 (黄昏, 传奇级别) + accessory 137 (镜之恩宠, 传奇级别) + two shoes (69, 168)
    conflicts = find_unique_equip_conflicts([15, 137, 69, 168, 96], db)
    assert conflicts == {"传奇级别": [15, 137], "鞋类": [69, 168]}


def test_f6_unique_equip_passives_and_branch_hooks_in_combat():
    db = _db()
    enemy = {"name": "测试靶怪", "hp": 200, "attack": 80, "defense": 20, "speed": 10, "mp": 0, "traits": [], "skills": {}}

    # 1. 轻灵便鞋 (69): 2 preemptive hits before enemy acts -> kills 200 HP enemy with 0 loss!
    s_base = _make_snapshot(atk=120, defense=40, mdef=0, spd=10, equip={"weapon": None})
    s_shoes = _make_snapshot(atk=120, defense=40, mdef=0, spd=10, equip={"weapon": None, "jewery_1": "69"})
    h_base = compute_hero_effective_stats(s_base, db)
    h_shoes = compute_hero_effective_stats(s_shoes, db)
    assert h_shoes.preemptive_hits == 2
    loss_base = simulate_universal_battle(
        hero_atk=h_base.atk, hero_def=h_base.defense, hero_shield=h_base.mdef, hero_speed=h_base.spd, enemy=enemy
    )
    loss_shoes = simulate_universal_battle(
        hero_atk=h_shoes.atk, hero_def=h_shoes.defense, hero_shield=h_shoes.mdef, hero_speed=h_shoes.spd,
        enemy=enemy, hero_preemptive_hits=h_shoes.preemptive_hits,
    )
    assert loss_base is not None and loss_base > 0
    assert loss_shoes == 0

    # 2. 月之坠饰 (85) + 杖 (41 未终之愿) in 【协奏】: 2 normal-hit immunities + 15% dmg + -10% enemy ATK
    s_moon = _make_snapshot(atk=100, defense=50, mdef=0, spd=10, equip={"weapon": "41", "jewery_1": "85"})
    h_moon = compute_hero_effective_stats(s_moon, db, active_branches={"协奏"})
    assert h_moon.immune_normal_hits == 2
    assert h_moon.phys_dmg_mult == pytest.approx(1.15)
    assert h_moon.enemy_atk_debuff_ratio == pytest.approx(0.10)
    assert "协奏" in h_moon.active_branches

    # 3. 神月镜盾 (89): 6% DEF true reflect per enemy attack
    s_mirror = _make_snapshot(atk=30, defense=100, mdef=0, spd=10, equip={"weapon": None, "jewery_1": "89"})
    h_mirror = compute_hero_effective_stats(s_mirror, db)
    assert h_mirror.reflect_def_true_ratio == pytest.approx(0.06)
    tank = {"name": "铁盾靶", "hp": 30, "attack": 120, "defense": 30, "speed": 10, "mp": 0, "traits": [], "skills": {}}
    # Hero cannot pierce def=30 with atk=30 normally, but 神月镜盾 reflects 6 true dmg/hit and kills in 5 enemy attacks
    assert simulate_universal_battle(hero_atk=30, hero_def=100, hero_shield=0, hero_speed=10, enemy=tank) is None
    ref_loss = simulate_universal_battle(
        hero_atk=30, hero_def=100, hero_shield=0, hero_speed=10, enemy=tank, hero_reflect_def_true_ratio=0.06
    )
    assert ref_loss is not None and ref_loss == 5 * 20

    # 4. 暗影魔珠 (127): +20% MDEF out of stealth vs +20%+10%*stacks ATK in 【匿影】
    s_orb = _make_snapshot(atk=100, defense=100, mdef=100, spd=10, equip={"weapon": None, "jewery_1": "127"})
    h_orb_no = compute_hero_effective_stats(s_orb, db, stealth_stacks=0)
    h_orb_st = compute_hero_effective_stats(s_orb, db, stealth_stacks=3)
    assert h_orb_no.mdef == 120  # +20% MDEF
    assert h_orb_no.atk == 120   # base 100 * (1 + 0.20 equipArr)
    assert h_orb_st.atk == 170   # base 100 * (1 + 0.20 + 0.20 + 0.30)
    assert h_orb_st.preemptive_hits == 2

    # 5. 影袭 (168), 魔核之心 (96), 钥匙盒 (94)
    s_misc = _make_snapshot(equip={"weapon": None, "jewery_1": "168", "jewery_2": "96", "jewery_3": "94"})
    h_misc = compute_hero_effective_stats(s_misc, db)
    assert h_misc.post_battle_aoe_true_ratio == pytest.approx(0.50)
    assert h_misc.mana_core_refills == 3 and h_misc.mana_core_refill_amount == 8
    assert h_misc.key_box_bonus == (3, 1)
    assert len(BRANCH_STATES) == 6


def test_f6_allied_units_filtered_on_c6_juggernaut():
    assert ALLIED_UNIT_SKILLS == frozenset({"自卫反击", "无畏冲锋", "军团协同", "火之祝福"})
    assert is_allied_unit(["自卫反击"]) is True
    assert is_allied_unit({"无畏冲锋": "50"}) is True
    assert is_allied_unit(("军团协同",)) is True
    assert is_allied_unit([{"name": "军团协同"}]) is True
    assert is_allied_unit(["荆棘环身", "先攻"]) is False
    assert is_allied_unit({}) is False

    db = _db()
    snap_c6 = build_challenge_initial_snapshot(db, "C6")
    assert snap_c6 is not None
    assert snap_c6.room_id == "Juggernaut-00"
    res_c6 = align_snapshot_to_database(snap_c6, db)

    # Juggernaut-00 has 28 allied units and 0 hostile monsters
    assert len(res_c6.rooms["Juggernaut-00"].monsters) == 28
    assert res_c6.frontier_events_in_room["monsters"] == []

    # Advisor & Route Advisor MUST NOT treat any allied unit as a battle target
    report_c6 = generate_tactical_advice(res_c6, db, include_routes=False)
    for r in report_c6.recommendations:
        assert r.action_type not in ("battle", "battle_q") or not is_allied_unit(
            next(
                (m.get("skills") for m in res_c6.rooms[r.room_id].monsters if m.get("name") == r.metrics.get("enemy_name")),
                (),
            )
        )

    env_c6 = ResidualRouteEnv(res_c6, db, db.load_level(res_c6.level_file))
    for ev in env_c6.events:
        if ev.kind == "monster":
            assert not is_allied_unit(ev.raw.get("skills") or ())


def test_f6_c2_c6_enemy_skills_and_c1_zero_drift_parity():
    db = _db()
    snap = _make_snapshot(level=10, hp=5000, max_hp=5000, mp=10, max_mp=10, atk=100, defense=50, mdef=0, spd=20)
    hero_no_awake = compute_hero_effective_stats(snap, db)
    snap_awake = _make_snapshot(
        level=10, hp=5000, max_hp=5000, mp=10, max_mp=10, atk=100, defense=50, mdef=0, spd=20, talents={"11": 2}
    )
    hero_awake = compute_hero_effective_stats(snap_awake, db)
    assert hero_no_awake.has_mastered_awakening is False
    assert hero_awake.has_mastered_awakening is True

    # 1. 以太涸绝阵: -1 post-battle MP recovery
    mob_ether = {"event": "e1", "enemy_id": 1, "name": "涸绝构体", "hp": 100, "atk": 60, "def": 10, "spd": 10, "mp": 0, "skills": {"以太涸绝阵": "0"}}
    a_ether = assess_monster_combat(hero_no_awake, mob_ether, room_id="R0", evaluate_q_chip=False)
    assert a_ether.exact is True
    assert a_ether.post_battle_mp_gain == 0
    # Combined with 残躯腐心 + room ether_drain -> -1 MP
    mob_both = {**mob_ether, "skills": {"残躯腐心": "0"}}
    a_both = assess_monster_combat(hero_no_awake, mob_both, room_id="R0", room_ctx=RoomCombatContext(ether_drain_active=True), evaluate_q_chip=False)
    assert a_both.post_battle_mp_gain == -1

    # 2. 不灭之躯: normal attack clamped to 1, Q skill deals 0 damage
    mob_undying = {"event": "e2", "enemy_id": 2, "name": "不灭偶", "hp": 5, "atk": 70, "def": 10, "spd": 20, "mp": 0, "skills": {"不灭之躯": "0"}}
    a_und = assess_monster_combat(hero_no_awake, mob_undying, room_id="R0", evaluate_q_chip=True)
    assert a_und.exact is True
    assert a_und.loss == 4 * 20  # 5 hits needed at 1 dmg/hit -> enemy hits 4 times for (70-50)=20 each
    assert a_und.q_casts == 0
    q_dmg, _ = compute_q_blood_slash_values(hero_no_awake, {"traits": ["不灭之躯"], "def": 10})
    assert q_dmg == 0

    # 3. 凡庸之恶: unkillable without mastered Awakening, killable with mastered Awakening
    mob_med = {"event": "e3", "enemy_id": 3, "name": "凡庸使徒", "hp": 100, "atk": 60, "def": 10, "spd": 20, "mp": 0, "skills": {"凡庸之恶": "0"}}
    assert assess_monster_combat(hero_no_awake, mob_med, room_id="R0").loss is None
    assert assess_monster_combat(hero_awake, mob_med, room_id="R0").loss is not None

    # 4. 陷阵之志 (near commander within 3 tiles reduces damage by 25%)
    mob_van = {"event": "e4", "enemy_id": 4, "name": "前锋", "pos": [5, 5], "hp": 180, "atk": 80, "def": 10, "spd": 20, "mp": 0, "skills": {"陷阵之志": "25"}}
    a_far = assess_monster_combat(hero_no_awake, mob_van, room_id="R0", room_ctx=RoomCombatContext(commander_positions=((20, 20),)), evaluate_q_chip=False)
    a_near = assess_monster_combat(hero_no_awake, mob_van, room_id="R0", room_ctx=RoomCombatContext(commander_positions=((7, 7),)), evaluate_q_chip=False)
    assert a_far.loss is not None and a_near.loss is not None and a_near.loss > a_far.loss

    # 5. 魔能迸射 (1 MP magic burst boosted by ether_core_stacks)
    mob_mb = {"event": "e5", "enemy_id": 5, "name": "魔能核心", "hp": 250, "atk": 100, "def": 10, "spd": 20, "mp": 1, "skills": {"魔能迸射": "150/2/300"}}
    a_mb0 = assess_monster_combat(hero_no_awake, mob_mb, room_id="R0", ether_core_stacks=0, evaluate_q_chip=False)
    a_mb2 = assess_monster_combat(hero_no_awake, mob_mb, room_id="R0", ether_core_stacks=2, evaluate_q_chip=False)
    assert a_mb0.loss is not None and a_mb2.loss is not None and a_mb2.loss - a_mb0.loss == 300

    # 6. 炼金矩阵 / 水天一色 / 晶体共鸣 / 溯洄 / 溯游 / 侵体毒素
    mob_alch = {"event": "e6", "enemy_id": 6, "name": "构体", "hp": 100, "atk": 60, "def": 10, "spd": 20, "mp": 0, "skills": {"炼金矩阵": "10/20"}}
    assert assess_monster_combat(hero_no_awake, mob_alch, room_id="R0", alive_constructs_on_map=3, evaluate_q_chip=False).loss > assess_monster_combat(hero_no_awake, mob_alch, room_id="R0", alive_constructs_on_map=0, evaluate_q_chip=False).loss

    mob_sy = {"event": "e7", "enemy_id": 7, "name": "溯游影", "hp": 90, "atk": 60, "def": 10, "spd": 20, "mp": 0, "skills": {"溯游": "50"}}
    assert assess_monster_combat(hero_no_awake, mob_sy, room_id="R0", suiyou_bank=400.0, evaluate_q_chip=False).loss == 200

    # 7. Honest exact=False for genuinely unverified skill
    mob_unk = {"event": "e8", "enemy_id": 8, "name": "未知怪", "hp": 100, "atk": 60, "def": 10, "spd": 20, "mp": 0, "skills": {"神秘未知特技": "10"}}
    a_unk = assess_monster_combat(hero_no_awake, mob_unk, room_id="R0", evaluate_q_chip=False)
    assert a_unk.exact is False and a_unk.unverified_skills == ("神秘未知特技",)

    # 8. C1 zero-drift parity: simulate_universal_battle == simulate_cradle_battle
    c1_mob = {"name": "幽魂", "hp": 45, "attack": 11, "defense": 3, "speed": 5, "mp": 0, "traits": ["荆棘环身"], "thorns_ratio": 0.25}
    assert simulate_universal_battle(
        hero_atk=7, hero_def=6, hero_shield=3, hero_speed=5, enemy=c1_mob
    ) == simulate_cradle_battle(
        hero_atk=7, hero_def=6, hero_shield=3, hero_speed=5, enemy=c1_mob
    )


def test_f6_live_save_snapshot_new_fields_and_advisor_equip_pool():
    # List-format equip_pool & formula
    snap_list = _make_snapshot(
        mode="campaign",
        equip_pool=["2", 25, {"id": 41}],
        formula=["10", 22],
        talent_point=7,
        max_talent_point=12,
        hp_pool=1850,
    )
    assert snap_list.equip_pool == [2, 25, 41]
    assert snap_list.formulas == [10, 22]
    assert snap_list.talent_point == 7
    assert snap_list.max_talent_point == 12
    assert snap_list.hp_pool == 1850
    summary = snap_list.to_summary_dict()
    assert summary["equip_pool"] == [2, 25, 41]
    assert summary["formulas"] == [10, 22]
    assert summary["hp_pool"] == 1850

    # Dict-format equip_pool & formula + missing fields backward compatibility
    snap_dict = _make_snapshot(
        mode="campaign",
        equip_pool={"2": 1, "25": {"count": 1}, "41": 0},
        formula={"5": True, "6": False},
    )
    assert snap_dict.equip_pool == [2, 25]
    assert snap_dict.formulas == [5]

    snap_default = _make_snapshot(mode="campaign", equip_pool=None, formula=None)
    assert snap_default.equip_pool == []
    assert snap_default.formulas == []
    assert snap_default.talent_point == 0
    assert snap_default.hp_pool == 0

    # Verify advisor.py reads snap.equip_pool for weapon swap What-If in Story Mode
    db = _db()
    c1_snap = build_challenge_initial_snapshot(db, "C1")
    assert c1_snap is not None
    story_snap = replace(c1_snap, mode="campaign", equip_pool=[2, 15])  # 15 = 黄昏 (strong sword)
    res_story = align_snapshot_to_database(story_snap, db)
    rep = generate_tactical_advice(res_story, db, include_routes=False)
    assert any(sw["equip_id"] == "15" for sw in rep.what_if["equip_swaps"])


# ---------------------------------------------------------------------------
# Iteration 2 Regression Tests (All 10 Verifier Findings + Bonus Polish)
# ---------------------------------------------------------------------------


def test_reg1_revenge_talent_ids_exclude_14_and_include_15_to_27():
    db = _db()
    # Talent 14 (罪孽天平) is Tier-7 【威压】, NOT 【复仇】
    assert _has_revenge_branch({"14": 2}) is False
    # Talents 15 (雪仇之锋) through 27 (超生血魂) are 【复仇】
    assert _has_revenge_branch({"15": 1}) is True
    assert _has_revenge_branch({"27": 1}) is True
    assert _has_revenge_branch({"28": 1}) is False

    base_snap = build_challenge_initial_snapshot(db, "C1")
    assert base_snap is not None
    for tid, expected_ratio in (("14", 1.0), ("15", 0.49), ("27", 0.49)):
        s = replace(base_snap, talents={tid: 1}, items={**base_snap.items, "10": 1})
        res = align_snapshot_to_database(s, db)
        env = ResidualRouteEnv(res, db, db.load_level(res.level_file))
        assert env.blood_pool_fill_ratio == pytest.approx(expected_ratio), f"talent {tid}"


def test_reg2_c5_branch_talent_ids_exclude_60_62_and_include_63_75():
    db = _db()
    # Talents 60..62 belong to 【协奏】, NOT 【充盈】
    for tid in ("60", "61", "62"):
        s = _make_snapshot(mp=10, max_mp=10, talents={tid: 1})
        h = compute_hero_effective_stats(s, db)
        assert "充盈" not in h.active_branches, f"talent {tid} must not activate 充盈"

    # Talents 63..75 belong to 【充盈】 and activate at full MP
    for tid in ("63", "72", "75"):
        s = _make_snapshot(mp=10, max_mp=10, talents={tid: 1})
        h = compute_hero_effective_stats(s, db)
        assert "充盈" in h.active_branches, f"talent {tid} must activate 充盈 at full MP"


def test_reg3_c1_rooms_with_constructs_delegate_to_simulate_cradle_battle(monkeypatch):
    db = _db()
    c1_snap = build_challenge_initial_snapshot(db, "C1")
    assert c1_snap is not None
    res = align_snapshot_to_database(c1_snap, db)
    hero = compute_hero_effective_stats(c1_snap, db)
    enemies_codex = db.get_codex("enemies").get("entries", {})

    # Relic_02 is a real C1 room containing enemyType == 0 constructs
    r02 = res.rooms["Relic_02"]
    room_ctx = compute_room_combat_context(r02, enemies_codex=enemies_codex)
    assert room_ctx.alive_constructs > 0

    calls = 0
    orig_sim = universal_rules_mod.simulate_cradle_battle

    def _spy_sim(*args, **kwargs):
        nonlocal calls
        calls += 1
        return orig_sim(*args, **kwargs)

    monkeypatch.setattr(universal_rules_mod, "simulate_cradle_battle", _spy_sim)
    target_mob = r02.monsters[0]
    assess = assess_monster_combat(
        hero,
        target_mob,
        room_id="Relic_02",
        room_ctx=room_ctx,
        evaluate_q_chip=False,
    )
    assert calls >= 1, "C1 room with constructs must still delegate to simulate_cradle_battle"
    direct = orig_sim(
        hero_atk=hero.atk,
        hero_def=hero.defense,
        hero_shield=hero.mdef,
        hero_speed=hero.spd,
        enemy={
            "name": target_mob["name"],
            "hp": int(target_mob["hp"]),
            "attack": int(target_mob["atk"]),
            "defense": int(target_mob["def"]),
            "speed": int(target_mob["spd"]),
            "mp": int(target_mob.get("mp", 0)),
            "traits": list((target_mob.get("skills") or {}).keys()),
        },
        aura_max_hp_bonus=room_ctx.aura_max_hp_bonus,
    )
    assert assess.loss == direct


def test_reg4_talent_82_lv1_unconditional_def_ignore_and_lv2_nightshadow_pen():
    db = _db()
    # Lv1 (掌握): +12% DEF ignore unconditionally, 0 pen
    s_lv1 = _make_snapshot(talents={"82": 1})
    h_lv1 = compute_hero_effective_stats(s_lv1, db, active_branches=frozenset())
    assert h_lv1.def_ignore_ratio == pytest.approx(0.12)
    assert h_lv1.phys_pen == pytest.approx(0.0)
    assert h_lv1.mag_pen == pytest.approx(0.0)

    # Lv2 without 夜影: still +12% DEF ignore, 0 pen
    s_lv2 = _make_snapshot(talents={"82": 2})
    h_lv2_no = compute_hero_effective_stats(s_lv2, db, active_branches=frozenset())
    assert h_lv2_no.def_ignore_ratio == pytest.approx(0.12)
    assert h_lv2_no.phys_pen == pytest.approx(0.0)
    assert h_lv2_no.mag_pen == pytest.approx(0.0)

    # Lv2 with 夜影: +12% DEF ignore AND +12.5% phys/mag pen
    h_lv2_yes = compute_hero_effective_stats(s_lv2, db, active_branches={"夜影"})
    assert h_lv2_yes.def_ignore_ratio == pytest.approx(0.12)
    assert h_lv2_yes.phys_pen == pytest.approx(0.125)
    assert h_lv2_yes.mag_pen == pytest.approx(0.125)


def test_reg5_ability_seed_incremental_delta_and_map_gems_do_not_clamp_seeds():
    db = _db()
    # 1. Real C6_Juggernaut has max_hp_pct > 0 (0.065) and overhealed HP (37141 / 29713)
    snap_c6 = build_challenge_initial_snapshot(db, "C6")
    assert snap_c6 is not None
    h_c6 = compute_hero_effective_stats(snap_c6, db)
    assert h_c6.equip_pct["max_hp_pct"] > 0.0
    assert h_c6.hp > h_c6.max_hp

    # Simulate picking up HPMAX +2000 consumable, then 生命之种 (78, +200 base)
    h_after_hpmax = replace(h_c6, max_hp=h_c6.max_hp + 2000)
    h_after_seed, delta = apply_ability_seed(h_after_hpmax, 78, db)
    assert delta["max_hp"] >= 200
    assert h_after_seed.max_hp == h_after_hpmax.max_hp + delta["max_hp"]
    assert h_after_seed.max_hp > h_after_hpmax.max_hp
    assert h_after_seed.hp == h_c6.hp  # overheal preserved

    # 2. End-to-end ResidualRouteEnv collect_free: map stat gems must NOT pollute base_* or clamp seeds
    snap_c1 = build_challenge_initial_snapshot(db, "C1")
    assert snap_c1 is not None
    # Level 10 caps: atkmax=78, maxhpmax=9000. Hero starts at base_atk=70, base_max_hp=8000 with +20% equip_pct.
    s_test = replace(
        snap_c1,
        stats={
            **snap_c1.stats,
            "level": 10,
            "atk": 70,
            "def": 50,
            "mdef": 100,
            "spd": 20,
            "hp": 12000,
            "max_hp": 8000,
        },
        equip={"weapon": None, "jewery_1": "127"},  # +20% ATK
    )
    res = align_snapshot_to_database(s_test, db)
    # Add free ATK+10 gem, HPMAX+2000 consumable, and 力量之种(74) + 生命之种(78) at player's start tile
    cur_room = res.rooms[s_test.room_id]
    p_list = [s_test.pos[0], s_test.pos[1]]
    cur_room.consumables.extend(
        [
            {"event": "syn_atk", "pos": p_list, "type": "ATK", "value": 10},
            {"event": "syn_hpmax", "pos": p_list, "type": "HPMAX", "value": 2000},
        ]
    )
    cur_room.items.extend(
        [
            {"event": "syn_seed_atk", "pos": p_list, "item_id": 74, "value": 1, "is_ability_seed": True, "name": "力量之种"},
            {"event": "syn_seed_hp", "pos": p_list, "item_id": 78, "value": 1, "is_ability_seed": True, "name": "生命之种"},
        ]
    )
    env = ResidualRouteEnv(res, db, db.load_level(res.level_file))

    step = env.apply_action(env.initial_state, SimAction(kind="collect_free"))
    assert step is not None
    nxt, _ = step
    # ATK+10 map gem did NOT raise base_atk to 80 (> cap 78), so seed 74 (+2 base) still applies!
    assert nxt.hero.base_atk == 72
    assert nxt.hero.atk >= env.initial_state.hero.atk + 12
    assert nxt.hero.max_hp >= env.initial_state.hero.max_hp + 2200
    assert nxt.hero.hp >= 12000


def test_reg6_apply_exp_gain_matches_cradle_grant_exp_on_overhealed_hero():
    db = _db()
    cmap = load_c1_relic_map()
    sim = CradleFullSimulator(cmap, immediate_level_up=True)

    # Overhealed hero at Lv1: hp=1500, max_hp=1000, grant 250 EXP -> Lv2 (maxhpup=100 -> max_hp=1100, hp stays 1500)
    s_oh = _make_snapshot(level=1, hp=1500, max_hp=1000, atk=5, defense=5, mdef=0, spd=5, exp=0)
    h_oh = compute_hero_effective_stats(s_oh, db)
    h_after, lvls = apply_exp_gain(h_oh, 250, db, settled_after_campaign=True)
    assert lvls == 1 and h_after.level == 2

    cs = sim.make_initial_state()
    cs.level = 1
    cs.exp = 0
    cs.hp = 1500
    cs.max_hp = 1000
    cs.base_max_hp = 1000
    sim._grant_exp(cs, 250)
    assert cs.level == 2
    assert h_after.max_hp == cs.max_hp == 1100
    assert h_after.hp == cs.hp == 1500

    # Normal (non-overhealed) hero at Lv1: hp=800, max_hp=1000 -> hp=900, max_hp=1100
    s_norm = _make_snapshot(level=1, hp=800, max_hp=1000, atk=5, defense=5, mdef=0, spd=5, exp=0)
    h_norm = compute_hero_effective_stats(s_norm, db)
    h_norm_after, _ = apply_exp_gain(h_norm, 250, db, settled_after_campaign=True)
    assert h_norm_after.hp == 900 and h_norm_after.max_hp == 1100


def test_reg7_advisor_has_blood_pool_accepts_str_and_int_key_10():
    db = _db()
    c1_snap = build_challenge_initial_snapshot(db, "C1")
    assert c1_snap is not None
    for items_dict in ({"10": 1, "90": 1}, {10: 1, "90": 1}):
        s = replace(c1_snap, items=items_dict)  # type: ignore[arg-type]
        res = align_snapshot_to_database(s, db)
        rep = generate_tactical_advice(res, db, include_routes=False)
        assert rep.hero["has_blood_pool"] is True


def test_reg8_undying_fractional_damage_and_mirror_shield_fast_exit():
    # (a) 0 < phys_dmg < 1 must NOT be clamped UP to 1.0:
    # hero_atk=11, enemy_def=10, enemy_phys_res=0.5 -> phys_dmg=0.5 -> needs 4 hits for hp=2 -> enemy hits 3 times * (100-50)=150
    e_frac = {
        "name": "UndyingFrac",
        "hp": 2,
        "attack": 100,
        "defense": 10,
        "def": 10,
        "speed": 10,
        "mp": 0,
        "traits": ["不灭之躯"],
        "skills": {"不灭之躯": ""},
    }
    loss_frac = simulate_universal_battle(
        hero_atk=11, hero_def=50, hero_shield=0, hero_speed=10, enemy=e_frac, enemy_phys_res=0.5
    )
    assert loss_frac == 150

    # (b) 神月镜盾 vs unpierceable 不灭之躯 must return None immediately (< 10ms), not spin 50,000 turns
    e_tough = {
        "name": "ToughUndying",
        "hp": 100,
        "attack": 60,
        "defense": 500,
        "def": 500,
        "speed": 10,
        "mp": 0,
        "traits": ["不灭之躯"],
        "skills": {"不灭之躯": ""},
    }
    t0 = time.perf_counter()
    loss_tough = simulate_universal_battle(
        hero_atk=10,
        hero_def=100,
        hero_shield=0,
        hero_speed=10,
        enemy=e_tough,
        hero_reflect_def_true_ratio=0.06,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert loss_tough is None
    assert elapsed_ms < 10.0, f"Expected immediate early exit (<10ms), took {elapsed_ms:.2f}ms"


def test_reg9_suihui_and_suiyou_percentage_parsing_no_double_divide():
    # 溯游: "25%" and "25" and 0.25 must all give 0.25 ratio (bank=400 -> +100 true dmg)
    losses_sy = []
    for raw_val in ("25", "25%", 0.25):
        e_sy = {
            "name": "SY",
            "hp": 200,
            "attack": 100,
            "defense": 20,
            "def": 20,
            "speed": 10,
            "mp": 0,
            "traits": ["溯游"],
            "skills": {"溯游": raw_val},
        }
        base_l = simulate_universal_battle(hero_atk=100, hero_def=50, hero_shield=0, hero_speed=10, enemy=e_sy, suiyou_bank=0.0)
        bank_l = simulate_universal_battle(hero_atk=100, hero_def=50, hero_shield=0, hero_speed=10, enemy=e_sy, suiyou_bank=400.0)
        assert base_l == 100
        assert bank_l == 200, f"溯游 raw_val={raw_val!r} got {bank_l}"
        losses_sy.append(bank_l)
    assert len(set(losses_sy)) == 1

    # 溯游 >100%: "250" and "250%" both yield 2.50 ratio (bank=100 -> +250 true dmg)
    for raw_big in ("250", "250%"):
        e_big = {
            "name": "SYBig",
            "hp": 80,
            "attack": 50,
            "defense": 0,
            "def": 0,
            "speed": 10,
            "mp": 0,
            "traits": ["溯游"],
            "skills": {"溯游": raw_big},
        }
        assert simulate_universal_battle(hero_atk=100, hero_def=50, hero_shield=0, hero_speed=10, enemy=e_big, suiyou_bank=100.0) == 250

    # 溯洄: "25%" and "25" both heal enemy by 25% of bank (bank=400 -> +100 HP -> 1 extra enemy hit)
    for raw_sh in ("25", "25%", 0.25):
        e_sh = {
            "name": "SH",
            "hp": 200,
            "attack": 100,
            "defense": 0,
            "def": 0,
            "speed": 10,
            "mp": 0,
            "traits": ["溯洄"],
            "skills": {"溯洄": raw_sh},
        }
        # Start enemy damaged at 100/200; bank=400 heals +100 back to 200 -> 2 hero hits instead of 1 -> 50 loss vs 0
        l_no_bank = simulate_universal_battle(hero_atk=100, hero_def=50, hero_shield=0, hero_speed=10, enemy=e_sh, enemy_hp=100, enemy_max_hp=200, suihui_bank=0.0)
        l_bank = simulate_universal_battle(hero_atk=100, hero_def=50, hero_shield=0, hero_speed=10, enemy=e_sh, enemy_hp=100, enemy_max_hp=200, suihui_bank=400.0)
        assert l_no_bank == 0 and l_bank == 50, f"溯洄 raw_sh={raw_sh!r} got {l_bank}"


def test_reg10_live_save_parse_int_id_list_and_zero_equip_normalization():
    assert _parse_int_id_list({"41": "1", "42": "0"}) == [41]
    assert _parse_int_id_list({"41": "2", "42": "0.0", "43": "false", "44": "", True: 1}) == [41]
    assert _parse_int_id_list([True, False, 5]) == [5]
    assert _parse_int_id_list([{"id": True}, {"id": 7}]) == [7]

    snap = LiveSaveSnapshot.from_save_dict(
        {
            "gameData": {
                "level": 1,
                "hp": 100,
                "maxHp": 100,
                "equip": {"weapon": "2", "acc1": 0, "acc2": False, "acc3": "0", "acc4": ""},
            },
            "playerData": {"Player": {"mapKey": "Relic_00", "position": "(0, 0)"}},
            "mapData": {},
        }
    )
    assert snap.equip["weapon"] == "2"
    assert snap.equip["acc1"] is None
    assert snap.equip["acc2"] is None
    assert snap.equip["acc3"] is None
    assert snap.equip["acc4"] is None


def test_reg11_q_blood_slash_respects_dusk_talent_16_lv2_threshold():
    db = _db()
    enemy = {"traits": [], "def": 0}
    # Without 薄暝 (16) Lv2: 599/1000 is > 50% -> 威压 Q scaling (1.65*atk + 0.005*max_hp)
    s_std = _make_snapshot(hp=599, max_hp=1000, atk=100, talents={})
    h_std = compute_hero_effective_stats(s_std, db)
    dmg_std, heal_std = compute_q_blood_slash_values(h_std, enemy)
    assert dmg_std == 170 and heal_std == 75

    # With 薄暝 (16) Lv2: threshold shifts to 60%, so 599/1000 is non-威压 (1.25*atk, higher heal)
    s_dusk_low = _make_snapshot(hp=599, max_hp=1000, atk=100, talents={"16": 2})
    h_dusk_low = compute_hero_effective_stats(s_dusk_low, db)
    dmg_low, heal_low = compute_q_blood_slash_values(h_dusk_low, enemy)
    assert dmg_low == 125 and heal_low == 162

    # With 薄暝 (16) Lv2 at 601/1000 (> 60%): uses 威压 scaling
    s_dusk_high = _make_snapshot(hp=601, max_hp=1000, atk=100, talents={"16": 2})
    h_dusk_high = compute_hero_effective_stats(s_dusk_high, db)
    dmg_high, heal_high = compute_q_blood_slash_values(h_dusk_high, enemy)
    assert dmg_high == 170 and heal_high == 75


# ---------------------------------------------------------------------------
# Iteration 3 Regression Tests (All 5 Full-Corpus Verifier Findings)
# ---------------------------------------------------------------------------


def test_reg12_assess_monster_combat_phys_mag_res_normalization_and_negative_vulnerability():
    db = _db()

    # 1. Real C2_Temple 哨卫 (phys_res=5 -> 5%, NOT 500%!) must have exact loss=425
    c2_snap = build_challenge_initial_snapshot(db, "C2")
    assert c2_snap is not None
    c2_hero = compute_hero_effective_stats(c2_snap, db)
    c2_lvl = db.load_level(align_snapshot_to_database(c2_snap, db).level_file)
    m_guard = next(x for x in c2_lvl["rooms"]["Temple_00"]["monsters"] if x["name"] == "哨卫")
    a_guard = assess_monster_combat(c2_hero, m_guard, room_id="Temple_00", evaluate_q_chip=False)
    assert a_guard.loss == 425

    # 2. Real C3_AlchemistTower 石蕊蒂姆 (phys_res=1, mag_res=3 -> 1%/3%) must have exact loss=1790
    c3_snap = build_challenge_initial_snapshot(db, "C3")
    assert c3_snap is not None
    c3_hero = compute_hero_effective_stats(c3_snap, db)
    c3_lvl = db.load_level(align_snapshot_to_database(c3_snap, db).level_file)
    m_litmus = next(x for x in c3_lvl["rooms"]["AlchemistTower-02"]["monsters"] if x["name"] == "石蕊蒂姆")
    a_litmus = assess_monster_combat(c3_hero, m_litmus, room_id="AlchemistTower-02", evaluate_q_chip=False)
    assert a_litmus.loss == 1790

    # 3. Negative base resistance (-20% phys_res, -25% mag_res) vulnerability preserved even with pen > 0
    s_pen = _make_snapshot(hp=1000, max_hp=1000, atk=100, defense=50, mdef=0, spd=10)
    h_pen = replace(
        compute_hero_effective_stats(s_pen, db),
        phys_pen=0.125,
        mag_pen=0.125,
        phys_dmg_mult=1.0,
        mag_dmg_mult=1.0,
        skill_dmg_mult=1.0,
    )
    # 100 ATK vs 0 DEF with phys_res=-20 -> 120 dmg -> 1-shots 120 HP monster (0 loss); clamping to 0.0 would take 2 hits (50 loss)
    mob_vuln = {
        "event": "v_phys", "enemy_id": 1, "name": "FragilePhys",
        "hp": 120, "atk": 100, "def": 0, "spd": 10, "phys_res": -20, "mag_res": -25, "skills": {},
    }
    assert assess_monster_combat(h_pen, mob_vuln, room_id="R0", evaluate_q_chip=False).loss == 0

    # Also verify decimal float (-0.20) & magic vulnerability (-0.25) with atk_mag_bonus_ratio
    h_mag = replace(h_pen, atk=100, atk_mag_bonus_ratio=0.20)
    mob_mag_vuln = {
        "event": "v_mag", "enemy_id": 2, "name": "FragileMag",
        "hp": 25, "atk": 100, "def": 200, "spd": 10, "phys_res": 0, "mag_res": -25, "skills": {},
    }
    # bonus_mag = 100 * 0.20 * (1 - (-0.25)) = 25 -> 1-shot -> 0 loss!
    assert assess_monster_combat(h_mag, mob_mag_vuln, room_id="R0", evaluate_q_chip=False).loss == 0

    # Q-skill preserves negative phys_res vulnerability even with phys_pen > 0
    q_vuln, _ = compute_q_blood_slash_values(h_pen, {"traits": [], "def": 0}, enemy_phys_res=-0.20)
    q_zero, _ = compute_q_blood_slash_values(h_pen, {"traits": [], "def": 0}, enemy_phys_res=0.0)
    assert q_vuln == 204 and q_zero == 170


def test_reg13_percentage_skill_parsing_no_100x_error_on_1_and_2():
    db = _db()

    # 1. C6_Juggernaut 原型战术傀儡 (护身鳞甲="40/2"): 2% DEF (NOT 200% DEF!)
    # Mitigation = 40 + 0.02 * 870 = 57.4 -> 930 - 870 - 57.4 = 2.6 dmg/hit -> 5500 hits -> 1099 enemy hits * 100 = 109900
    e_proto = {
        "name": "原型战术傀儡", "hp": 14300, "attack": 1200, "defense": 870, "def": 870, "speed": 10,
        "traits": ["护身鳞甲"], "skills": {"护身鳞甲": "40/2"},
    }
    loss_proto = simulate_universal_battle(hero_atk=930, hero_def=1100, hero_shield=0, hero_speed=50, enemy=e_proto)
    assert loss_proto == 109900

    # Also verify real C6_Juggernaut 原型战术傀儡 monster dict with C6 hero boosted to atk=930 is killable (NOT None)
    c6_snap = build_challenge_initial_snapshot(db, "C6")
    assert c6_snap is not None
    c6_hero = replace(compute_hero_effective_stats(c6_snap, db), atk=930)
    c6_lvl = db.load_level(align_snapshot_to_database(c6_snap, db).level_file)
    m_proto = next(x for r in c6_lvl["rooms"].values() for x in r["monsters"] if x["name"] == "原型战术傀儡")
    a_proto = assess_monster_combat(c6_hero, m_proto, room_id="Juggernaut-01", evaluate_q_chip=False)
    assert a_proto.loss is not None and a_proto.loss > 0

    # 2. C6_Juggernaut 轻锋战骑 (护身鳞甲="15/1"): 1% DEF (NOT 100% DEF!)
    e_cav = {
        "name": "轻锋战骑", "hp": 100, "attack": 100, "defense": 500, "def": 500, "speed": 10,
        "traits": ["护身鳞甲"], "skills": {"护身鳞甲": "15/1"},
    }
    # Mitigation = 15 + 0.01 * 500 = 20 -> hero_atk=540 deals 40 - 20 = 20/hit -> 5 hits -> 4 enemy hits * 50 = 200
    assert simulate_universal_battle(hero_atk=540, hero_def=50, hero_shield=0, hero_speed=10, enemy=e_cav) == 200

    # 3. M43_Bloodtower 蔷薇夜王 (反击风暴="1"): 1% ATK (loss=905, NOT 100x=90500!)
    e_bt = {
        "name": "蔷薇夜王", "hp": 228000, "attack": 18100, "defense": 9025, "def": 9025, "speed": 10,
        "traits": ["反击风暴"], "skills": {"反击风暴": "1"},
    }
    assert simulate_universal_battle(hero_atk=54625, hero_def=18200, hero_shield=0, hero_speed=50, enemy=e_bt) == 905

    # 4. 烈火强袭="1.6/200": first part is 1.6x multiplier (NOT 0.016!), second part is 200% -> 2.0 phys_res drop
    e_fs = {
        "name": "FireStrikeTest", "hp": 200, "attack": 100, "defense": 0, "def": 0, "speed": 10,
        "traits": ["烈火强袭"], "skills": {"烈火强袭": "1.6/200"},
    }
    # 2 hero hits -> 1 enemy hit: eff_atk = 160, base_phys = 160 - 50 = 110, phys_res drops 0 -> -2.0 -> phys_scale = 3.0 -> 330 dmg
    assert simulate_universal_battle(hero_atk=100, hero_def=50, hero_shield=0, hero_speed=10, enemy=e_fs) == 330


def test_reg14_mirror_shield_zero_def_shred_and_lifesteal_stalemate_fast_exit():
    # (a) 神月镜盾 with hero_def == 0 -> immediate None (< 10 ms)
    e_tank = {"name": "Tank", "hp": 1000, "attack": 50, "defense": 100, "def": 100, "speed": 10, "traits": [], "skills": {}}
    t0 = time.perf_counter()
    res_zero = simulate_universal_battle(
        hero_atk=10, hero_def=0, hero_shield=0, hero_speed=10, enemy=e_tank, hero_reflect_def_true_ratio=0.06
    )
    assert res_zero is None
    assert (time.perf_counter() - t0) * 1000.0 < 10.0

    # (b) 神月镜盾 with hero_def == 10 shredded to 0 mid-battle by 裂甲打击 -> fast None (< 10 ms)
    e_shred = {
        "name": "ShredTank", "hp": 1000, "attack": 100, "defense": 100, "def": 100, "speed": 10,
        "traits": ["裂甲打击"], "skills": {"裂甲打击": "10/50"},
    }
    t0 = time.perf_counter()
    res_shred = simulate_universal_battle(
        hero_atk=5, hero_def=10, hero_shield=0, hero_speed=10, enemy=e_shred, hero_reflect_def_true_ratio=0.06
    )
    assert res_shred is None
    assert (time.perf_counter() - t0) * 1000.0 < 10.0

    # (c) 嗜血 lifesteal stalemate (melee & reflect-only) -> fast None (< 10 ms)
    e_vamp = {
        "name": "Vampire", "hp": 1000, "attack": 100, "defense": 100, "def": 100, "speed": 10,
        "traits": ["嗜血"], "skills": {"嗜血": "20"},
    }
    t0 = time.perf_counter()
    res_vamp = simulate_universal_battle(hero_atk=101, hero_def=0, hero_shield=0, hero_speed=10, enemy=e_vamp)
    assert res_vamp is None
    assert (time.perf_counter() - t0) * 1000.0 < 10.0

    t0 = time.perf_counter()
    res_vamp_ref = simulate_universal_battle(
        hero_atk=10, hero_def=100, hero_shield=0, hero_speed=10,
        enemy={**e_vamp, "attack": 200},
        hero_reflect_def_true_ratio=0.06,  # reflects 6/hit, enemy heals 20/hit -> stalemate
    )
    assert res_vamp_ref is None
    assert (time.perf_counter() - t0) * 1000.0 < 10.0

    # (d) Soundness: killable 嗜血, high speed-ratio killable (1:100), and transient 不洁狂热 MUST NOT false-stalemate
    # Hero deals 25/hit, enemy heals 20/hit -> net -5/hit -> killable!
    assert simulate_universal_battle(hero_atk=125, hero_def=0, hero_shield=0, hero_speed=10, enemy=e_vamp) is not None
    # High speed ratio 1:100 killable (enemy heals 0.1/hit * 100 = 10 < hero hit 15)
    e_fast = {
        "name": "FastVamp", "hp": 100, "attack": 10, "defense": 0, "def": 0, "speed": 100,
        "traits": ["嗜血"], "skills": {"嗜血": "1"},
    }
    assert simulate_universal_battle(hero_atk=15, hero_def=0, hero_shield=0, hero_speed=1, enemy=e_fast) is not None
    # Transient 不洁狂热 (10 turns of 100% lifesteal, then 0% lifesteal -> killable!)
    e_frenzy = {
        "name": "FrenzyMob", "hp": 100, "attack": 100, "defense": 0, "def": 0, "speed": 10, "mp": 1,
        "traits": ["不洁狂热"], "skills": {"不洁狂热": "10/100"},
    }
    assert simulate_universal_battle(hero_atk=20, hero_def=0, hero_shield=0, hero_speed=10, enemy=e_frenzy) is not None


def test_reg15_fire_blessing_allied_unit_filtered_on_m37_trials6():
    assert "火之祝福" in ALLIED_UNIT_SKILLS
    assert is_allied_unit({"火之祝福": "50"}) is True
    assert is_allied_unit(["火之祝福"]) is True

    db = _db()
    m37_lvl = db.load_level("levels/main/M37_Trials6.json")
    fire_titans = [
        (rid, m)
        for rid, rdata in m37_lvl["rooms"].items()
        for m in rdata.get("monsters", [])
        if "火之祝福" in (m.get("skills") or {})
    ]
    assert len(fire_titans) == 23

    # Verify live_save alignment & ResidualRouteEnv exclude 火之泰坦 from hostile frontier
    first_room, first_titan = fire_titans[0]
    hero_pos = (0, 0)
    # Find a walkable tile adjacent to or inside first_room
    m37_snap = _make_snapshot(mode="campaign", mission_id=37, room_id=first_room, pos=hero_pos)
    res_m37 = align_snapshot_to_database(m37_snap, db)
    assert res_m37.level_file.endswith("M37_Trials6.json")
    for m in res_m37.frontier_events_in_room["monsters"]:
        assert not is_allied_unit(m.get("skills") or ())

    env_m37 = ResidualRouteEnv(res_m37, db, m37_lvl)
    for ev in env_m37.events:
        if ev.kind == "monster":
            assert not is_allied_unit(ev.raw.get("skills") or ())

    h = compute_hero_effective_stats(m37_snap, db)
    assess_ally = assess_monster_combat(h, first_titan, room_id=first_room, evaluate_q_chip=False)
    assert assess_ally.loss is None and assess_ally.exact is True


def test_reg16_revenge_branch_int_keys_and_live_save_bool_whitespace_hardening():
    # _has_revenge_branch supports both str and int keys and rejects bool
    assert _has_revenge_branch({15: 1}) is True
    assert _has_revenge_branch({27: 2}) is True
    assert _has_revenge_branch({14: 1}) is False
    assert _has_revenge_branch({15: True}) is False
    assert _has_revenge_branch({"15": 1}) is True

    # live_save.py rejects bool in items/talents and strips whitespace in equip
    snap = LiveSaveSnapshot.from_save_dict(
        {
            "gameData": {
                "level": 1,
                "hp": 100,
                "maxHp": 100,
                "item": {"1": True, "10": True, "90": 1},
                "talent": {"15": True, "16": 2},
                "equip": {"weapon": " 2 ", "acc1": " 0 ", "acc2": "   ", "acc3": True, "acc4": False},
            },
            "playerData": {"Player": {"mapKey": "Relic_00", "position": "(0, 0)"}},
            "mapData": {},
        }
    )
    assert snap.items == {"90": 1}
    assert snap.keys["yellow"] == 0
    assert snap.talents == {"16": 2}
    assert snap.equip == {"weapon": "2", "acc1": None, "acc2": None, "acc3": None, "acc4": None}


# ---------------------------------------------------------------------------
# Iteration 4 Regression Tests (Closed-Form Stalemate, Bone Harvest, O(1) Exit)
# ---------------------------------------------------------------------------


def test_reg17_bloodsuck_coprime_speeds_and_c4_ancient_crawler_soundness():
    # 1. Exact Chal1 minimal repro: 50:49 coprime speeds, hp=95 -> exact loss 9504 (dies on double hero turn)
    e50 = {
        "name": "Coprime50_49", "hp": 95, "attack": 298, "defense": 51, "def": 51,
        "speed": 49, "traits": ["嗜血"], "skills": {"嗜血": "25"},
    }
    assert simulate_universal_battle(hero_atk=100, hero_def=100, hero_shield=0, hero_speed=50, enemy=e50) == 9504

    # 2. Coprime sweep N:(N-1) across 49:48, 50:49, 60:59, 80:79, 100:99 -> zero false None
    for n in (49, 50, 60, 80, 100):
        e_cop = {
            "name": f"Coprime{n}_{n - 1}",
            "hp": 2 * (n - 1) - 3,
            "attack": 100 + 4 * (n - 1) + 2,
            "defense": 100 - (n - 1),
            "def": 100 - (n - 1),
            "speed": n - 1,
            "traits": ["嗜血"],
            "skills": {"嗜血": "25"},
        }
        expected_loss = (n - 2) * (4 * (n - 1) + 2)
        got = simulate_universal_battle(hero_atk=100, hero_def=100, hero_shield=0, hero_speed=n, enemy=e_cop)
        assert got == expected_loss, f"Coprime {n}:{n - 1} expected {expected_loss}, got {got}"

    # 3. Unclamped 60:59 coprime speed (enemy_hp=1500/2000) must also converge to finite exact win
    e60 = {
        "name": "Coprime60_59_Unclamped", "hp": 2000, "attack": 100 + 4 * 59 + 2,
        "defense": 41, "def": 41, "speed": 59, "traits": ["嗜血"], "skills": {"嗜血": "25"},
    }
    got_unclamped = simulate_universal_battle(
        hero_atk=100, hero_def=100, hero_shield=0, hero_speed=60,
        enemy=e60, enemy_hp=1500, enemy_max_hp=2000,
    )
    assert got_unclamped is not None and got_unclamped > 0

    # 4. Real C4_Clocktower/Clocktower-01/远古爬虫 (spd=52 vs hero_spd=53):
    # Full HP=1750 -> loss=786000; chipped HP=90 -> loss=12240 (51*240 via exact ATB tie-break 53>52 at t=53.0), can_survive=True
    db = _db()
    snap4 = build_challenge_initial_snapshot(db, "C4_Clocktower")
    assert snap4 is not None
    h4 = compute_hero_effective_stats(snap4, db)
    lvl4 = db.load_level(align_snapshot_to_database(snap4, db).level_file)
    crawler = dict(next(x for x in lvl4["rooms"]["Clocktower-01"]["monsters"] if x.get("name") == "远古爬虫"))
    h_test = replace(
        h4, hp=15000, max_hp=15000, atk=178, defense=180, mdef=0, spd=53,
        phys_res=0.0, mag_res=0.0, phys_dmg_mult=1.0, mag_dmg_mult=1.0,
        atk_mag_bonus_ratio=0.0, reflect_def_true_ratio=0.0, lifesteal=0.0,
        preemptive_hits=0, immune_normal_hits=0, phys_pen=0.0, mag_pen=0.0,
        def_ignore_ratio=0.0, enemy_atk_debuff_ratio=0.0,
    )
    a_full = assess_monster_combat(h_test, crawler, room_id="Clocktower-01", evaluate_q_chip=False)
    assert a_full.loss == 786000

    crawler_chipped = dict(crawler, runtime={"hp": 90}, hp=90)
    a_chipped = assess_monster_combat(h_test, crawler_chipped, room_id="Clocktower-01", evaluate_q_chip=False)
    assert a_chipped.loss == 12240 and a_chipped.can_survive is True

    # 5. True 嗜血 stalemate still exits in < 5 ms (including small-HP exact-period & standard)
    e_stale = {
        "name": "TrueStalemate", "hp": 1000, "attack": 200, "defense": 50, "def": 50,
        "speed": 49, "traits": ["嗜血"], "skills": {"嗜血": "50"},
    }
    t0 = time.perf_counter()
    assert simulate_universal_battle(hero_atk=60, hero_def=100, hero_shield=0, hero_speed=50, enemy=e_stale) is None
    assert (time.perf_counter() - t0) * 1000.0 < 5.0

    # 6. 钢刃流火 + hero_shield + 嗜血 edge cases (both barely-winnable and true stalemate)
    # sc_every=3, sc_mult=3.0 -> avg mult = (3*1 + 3)/4 = 1.5; base_phys=100, avg_hit=150, ls=20% -> avg_heal=30/turn
    e_sc = {
        "name": "SteelCritVamp", "hp": 300, "attack": 150, "defense": 50, "def": 50,
        "speed": 10, "traits": ["嗜血", "钢刃流火"], "skills": {"嗜血": "20", "钢刃流火": "3/300"},
    }
    # hero_hit=32 > avg_heal=30 -> winnable! hero_shield=500 reduces final net loss by 500
    loss_sc_no_sh = simulate_universal_battle(hero_atk=82, hero_def=50, hero_shield=0, hero_speed=10, enemy=e_sc)
    loss_sc_sh = simulate_universal_battle(hero_atk=82, hero_def=50, hero_shield=500, hero_speed=10, enemy=e_sc)
    assert loss_sc_no_sh is not None and loss_sc_sh == max(0, loss_sc_no_sh - 500)

    # hero_hit=28 < avg_heal=30 with hero_shield=500 -> true stalemate in < 5 ms (eff_hero_shield does not block lifesteal)
    t0 = time.perf_counter()
    assert simulate_universal_battle(hero_atk=78, hero_def=50, hero_shield=500, hero_speed=10, enemy=e_sc) is None
    assert (time.perf_counter() - t0) * 1000.0 < 5.0

    # 7. 撕咬 + 嗜血: bite increases hero_dmg_taken_mult after first hit -> turns borderline fight into stalemate
    e_bite = {
        "name": "BiteVamp", "hp": 1000, "attack": 200, "defense": 50, "def": 50,
        "speed": 10, "traits": ["嗜血", "撕咬"], "skills": {"嗜血": "20", "撕咬": "50"}, "bite_ratio": 0.50,
    }
    # Pre-bite heal = 100*0.20 = 20 (< hero_hit=25); post-bite heal = 150*0.20 = 30 (> hero_hit=25) -> fast stalemate
    t0 = time.perf_counter()
    assert simulate_universal_battle(hero_atk=75, hero_def=100, hero_shield=0, hero_speed=10, enemy=e_bite) is None
    assert (time.perf_counter() - t0) * 1000.0 < 5.0


def test_reg18_bone_harvest_ratio_extracted_for_m35_and_m38():
    db = _db()
    snap = build_challenge_initial_snapshot(db, "C4_Clocktower")
    assert snap is not None
    base_hero = replace(
        compute_hero_effective_stats(snap, db),
        defense=0, mdef=0, spd=1,
        phys_res=0.0, mag_res=0.0, phys_dmg_mult=1.0, mag_dmg_mult=1.0,
        atk_mag_bonus_ratio=0.0, reflect_def_true_ratio=0.0, lifesteal=0.0,
        preemptive_hits=0, immune_normal_hits=0, phys_pen=0.0, mag_pen=0.0,
        def_ignore_ratio=0.0, enemy_atk_debuff_ratio=0.0,
    )

    # 1. Real M35_RoyalCloister:Royal-B03 血朵 (敲骨吸髓="50" -> +50% ATK/kill -> 3.00x at 4 kills)
    m35 = db.load_level("levels/side/M35_RoyalCloister.json")
    mob_flower = next(x for x in m35["rooms"]["Royal-B03"]["monsters"] if x["name"] == "血朵")
    ed_flower, _, _ = _monster_to_enemy_dict(mob_flower)
    assert ed_flower["bone_harvest_ratio"] == pytest.approx(0.50)
    h_flower = replace(base_hero, atk=mob_flower["def"] + mob_flower["hp"])
    loss_fl_0 = assess_monster_combat(h_flower, mob_flower, room_id="Royal-B03", remnant_kills_on_map=0, evaluate_q_chip=False).loss
    loss_fl_4 = assess_monster_combat(h_flower, mob_flower, room_id="Royal-B03", remnant_kills_on_map=4, evaluate_q_chip=False).loss
    assert loss_fl_0 == 550000
    assert loss_fl_4 == 1650000

    # 2. Real M38_Titanvalley:Titanvalley-1 擎天巨岩 (敲骨吸髓="5" -> +5% ATK/kill -> 1.20x at 4 kills)
    m38 = db.load_level("levels/main/M38_Titanvalley.json")
    mob_rock = next(x for x in m38["rooms"]["Titanvalley-1"]["monsters"] if x["name"] == "擎天巨岩")
    ed_rock, _, _ = _monster_to_enemy_dict(mob_rock)
    assert ed_rock["bone_harvest_ratio"] == pytest.approx(0.05)
    h_rock = replace(base_hero, atk=mob_rock["def"] + mob_rock["hp"])
    loss_rk_0 = assess_monster_combat(h_rock, mob_rock, room_id="Titanvalley-1", remnant_kills_on_map=0, evaluate_q_chip=False).loss
    loss_rk_4 = assess_monster_combat(h_rock, mob_rock, room_id="Titanvalley-1", remnant_kills_on_map=4, evaluate_q_chip=False).loss
    assert loss_rk_0 == 840000
    assert loss_rk_4 == 1008000

    # 3. C1_Relic 遗骸统领 (敲骨吸髓="10") -> 0.10 ratio and 0.0 drift vs simulate_cradle_battle across all 343 monsters
    c1 = db.load_level("levels/challenge/C1_Relic.json")
    h_c1 = replace(base_hero, atk=150, defense=80, mdef=100, spd=25)
    checked = 0
    for rid, rdata in c1["rooms"].items():
        for mo in rdata.get("monsters", []):
            if mo.get("easy_only"):
                continue
            checked += 1
            ed, _, _ = _monster_to_enemy_dict(mo)
            if "敲骨吸髓" in (mo.get("skills") or {}):
                assert ed["bone_harvest_ratio"] == pytest.approx(0.10)
            a_u = assess_monster_combat(h_c1, mo, room_id=rid, remnant_kills_on_map=4, evaluate_q_chip=False)
            c_loss = simulate_cradle_battle(hero_atk=150, hero_def=80, hero_shield=100, hero_speed=25, enemy=ed, remnant_kills_on_map=4)
            assert a_u.loss == c_loss
    assert checked == 343


def test_reg19_aura_percent_ratio_bool_soul_water_and_o1_max_turns_exit():
    # 1. _parse_aura_value delegates to _parse_percent_ratio ("1" -> 0.01, "2" -> 0.02)
    assert _parse_aura_value("1") == pytest.approx(0.01)
    assert _parse_aura_value("2") == pytest.approx(0.02)
    assert _parse_aura_value("15%") == pytest.approx(0.15)
    assert _parse_aura_value(0.25) == pytest.approx(0.25)

    # 2. soul_water_capabilities rejects bool values & bool keys
    assert soul_water_capabilities({"95": True, "90": 1}).level == 1
    assert soul_water_capabilities({"97": True, "96": False}).level == 0
    assert soul_water_capabilities({True: 1, "92": 1}).level == 3

    # 3. O(1) max_turns infeasibility guard: huge-HP bosses unkillable within max_turns exit in < 5 ms
    db = _db()
    snap5 = build_challenge_initial_snapshot(db, "C5_Trials5")
    assert snap5 is not None
    h5 = compute_hero_effective_stats(snap5, db)
    m42 = db.load_level("levels/main/M42_Hereyes.json")
    m43 = db.load_level("levels/main/M43_Bloodtower.json")
    mob_fate = next(x for x in m42["rooms"]["Hereyes-boss0"]["monsters"] if x["name"] == "“命运塑形”")
    mob_rem = next(x for x in m43["rooms"]["Bloodtower-Boss01"]["monsters"] if "蕾米莉亚" in x["name"])
    mob_bat = next(x for x in m43["rooms"]["Bloodtower-Boss00"]["monsters"] if x["name"] == "噬暗巨蝠")

    for mob, hero_use in (
        (mob_fate, h5),
        (mob_rem, h5),
        (mob_bat, replace(h5, atk=mob_bat["def"] + 5, defense=10)),
    ):
        t0 = time.perf_counter()
        res = assess_monster_combat(hero_use, mob, room_id="R0", evaluate_q_chip=False)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert res.loss is None
        assert elapsed_ms < 5.0, f"Expected O(1) exit <5ms for {mob['name']}, got {elapsed_ms:.2f}ms"

    # 4. Soundness: barely-within-max_turns fight MUST NOT be rejected by O(1) guard
    # Use `威吓="0"` so it executes simulate_universal_battle's tick loop (not cradle's O(1) delegation)
    e_barely = {
        "name": "BarelyWithinMaxTurns", "hp": 499, "attack": 110, "defense": 99, "def": 99,
        "speed": 10, "traits": ["威吓"], "skills": {"威吓": "0"},
    }
    # 1 dmg/hit -> 499 hero hits + 498 enemy hits = 997 turns <= max_turns=1000 -> exact loss = 498 * 10 = 4980
    assert simulate_universal_battle(
        hero_atk=100, hero_def=100, hero_shield=0, hero_speed=10, enemy=e_barely, max_turns=1000
    ) == 4980
    # 501 hero hits + 500 enemy hits = 1001 turns > max_turns=1000 -> None
    e_just_over = {**e_barely, "hp": 501}
    assert simulate_universal_battle(
        hero_atk=100, hero_def=100, hero_shield=0, hero_speed=10, enemy=e_just_over, max_turns=1000
    ) is None
    # Far over max_turns=50000 -> O(1) immediate exit (< 5 ms)
    t0 = time.perf_counter()
    assert simulate_universal_battle(
        hero_atk=100, hero_def=100, hero_shield=0, hero_speed=10, enemy={**e_barely, "hp": 1_000_000}, max_turns=50000
    ) is None
    assert (time.perf_counter() - t0) * 1000.0 < 5.0


# ---------------------------------------------------------------------------
# Iteration 5 Regression Tests (ATB Queue-Aware O(1) max_turns Bound + 钢刃流火)
# ---------------------------------------------------------------------------


def test_reg20_avalanche_queue_gap_o1_max_turns_soundness():
    # 1. Default max_turns=50000: 雪崩 lowers cur_hero_spd 500->10 leaving large enemy_q - hero_q gap
    e_ava_50k = {
        "name": "Avalanche50k", "hp": 250650, "attack": 10, "defense": 0, "def": 0,
        "speed": 10, "mp": 5, "traits": ["雪崩"], "skills": {"雪崩": "1/100/490"},
    }
    assert simulate_universal_battle(
        hero_atk=10, hero_def=100, hero_shield=0, hero_speed=500, enemy=e_ava_50k, max_turns=50000
    ) == 10

    # 2. Real C5_Trials5 霜冷术师 skill "6/666/66": must win with exact loss 67 for max_turns=71..74
    e_frost = {
        "name": "霜冷术师", "hp": 580, "attack": 10, "defense": 0, "def": 0,
        "speed": 10, "mp": 8, "traits": ["雪崩"], "skills": {"雪崩": "6/666/66"},
    }
    for mt in (71, 72, 73, 74):
        assert simulate_universal_battle(
            hero_atk=10, hero_def=100, hero_shield=0, hero_speed=70, enemy=e_frost, max_turns=mt
        ) == 67, f"Expected exact loss 67 for 霜冷术师 at max_turns={mt}"
    # Exact boundary below win turn returns None
    assert simulate_universal_battle(
        hero_atk=10, hero_def=100, hero_shield=0, hero_speed=70, enemy=e_frost, max_turns=70
    ) is None

    # 3. AvalancheEdge: wins on turn 132 <= 135 with exact loss 10
    e_ava_edge = {
        "name": "AvalancheEdge", "hp": 1300, "attack": 10, "defense": 0, "def": 0,
        "speed": 10, "mp": 5, "traits": ["雪崩"], "skills": {"雪崩": "1/100/490"},
    }
    assert simulate_universal_battle(
        hero_atk=10, hero_def=100, hero_shield=0, hero_speed=500, enemy=e_ava_edge, max_turns=135
    ) == 10
    assert simulate_universal_battle(
        hero_atk=10, hero_def=100, hero_shield=0, hero_speed=500, enemy=e_ava_edge, max_turns=132
    ) == 10
    assert simulate_universal_battle(
        hero_atk=10, hero_def=100, hero_shield=0, hero_speed=500, enemy=e_ava_edge, max_turns=131
    ) is None

    # 4. Huge-HP 雪崩 + 钢刃流火 (no lifesteal) far beyond max_turns -> O(1) fast exit in < 5 ms
    e_ava_steel = {
        "name": "AvalancheSteelCritHuge", "hp": 10_000_000, "attack": 200, "defense": 0, "def": 0,
        "speed": 10, "mp": 5,
        "traits": ["雪崩", "钢刃流火"],
        "skills": {"雪崩": "1/100/490", "钢刃流火": "3/300"},
    }
    t0 = time.perf_counter()
    res_huge = simulate_universal_battle(
        hero_atk=10, hero_def=100, hero_shield=0, hero_speed=500, enemy=e_ava_steel, max_turns=50000
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert res_huge is None
    assert elapsed_ms < 5.0, f"Expected O(1) fast exit <5ms for 雪崩+钢刃流火, got {elapsed_ms:.2f}ms"

    # Also verify pure 钢刃流火 (no 雪崩, no 嗜血) huge HP exits in < 5 ms
    e_steel_huge = {
        "name": "SteelCritHuge", "hp": 10_000_000, "attack": 200, "defense": 0, "def": 0,
        "speed": 10, "traits": ["钢刃流火"], "skills": {"钢刃流火": "3/300"},
    }
    t0 = time.perf_counter()
    assert simulate_universal_battle(
        hero_atk=10, hero_def=100, hero_shield=0, hero_speed=10, enemy=e_steel_huge, max_turns=50000
    ) is None
    assert (time.perf_counter() - t0) * 1000.0 < 5.0

    # 5. Reflect-only (神月镜盾) tight max_turns boundary soundness (exercises max_e_turns & q_neg)
    e_ref = {
        "name": "ReflectTight", "hp": 60, "attack": 50, "defense": 100, "def": 100,
        "speed": 50, "traits": [], "skills": {},
    }
    # hero_atk=10 < def=100 -> 0 melee dmg; hero_def=100 * 0.06 = 6 reflect/enemy-turn -> needs 10 enemy hits
    # With hero_spd=10, e_spd=50: hero_q=1.0, enemy_q=0.2 -> enemy acts 5 times before hero's 1st turn -> 10 enemy + 1 hero = 11 turns
    assert simulate_universal_battle(
        hero_atk=10, hero_def=100, hero_shield=0, hero_speed=10, enemy=e_ref,
        hero_reflect_def_true_ratio=0.06, max_turns=11,
    ) == 0
    assert simulate_universal_battle(
        hero_atk=10, hero_def=100, hero_shield=0, hero_speed=10, enemy=e_ref,
        hero_reflect_def_true_ratio=0.06, max_turns=10,
    ) is None

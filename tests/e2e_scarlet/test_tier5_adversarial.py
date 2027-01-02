"""Tier 5: White-Box Adversarial Hardening Regression Tests for Chronicle of Scarlet.

Covers all 12 white-box adversarial findings across:
- Surface 1: universal_rules.py, challenge_solver.py, universal_combat.rs, macro_search.rs, lib.rs
- Surface 2: story_planner.py, route_advisor.py, advisor.py, companion.py
"""
from __future__ import annotations

import copy
import json
import math
import threading
import time
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from tests.e2e_scarlet.conftest import (
    SYNTHETIC_SAVE_PASSPHRASE,
    http_json_request,
    make_challenge_snapshot,
    make_save_dict,
    make_story_snapshot,
    write_encrypted_save,
)


# ---------------------------------------------------------------------------
# 1. Tribe-scaling & 晶体共鸣 enemy HP parity across Python & Rust
# ---------------------------------------------------------------------------


def _make_hero_for_combat(**overrides: Any):
    from scarlet.universal_rules import HeroEffectiveStats

    defaults = dict(
        level=10,
        hp=100_000,
        max_hp=100_000,
        mp=10,
        max_mp=10,
        atk=120,
        defense=20,
        mdef=0,
        spd=10,
        exp=0,
        gold=0,
        blood_point=3,
        hp_pool=0,
        base_atk=120,
        base_def=20,
        base_mdef=0,
        base_spd=10,
        base_max_hp=100_000,
        equip_bonus={},
        has_blood_slash=True,
        has_mastered_awakening=True,
    )
    defaults.update(overrides)
    return HeroEffectiveStats(**defaults)


def _sim_rust_single(hero, enemy_dict: dict[str, Any], ctx_overrides: dict[str, Any]) -> int | None:
    from scarlet.rust_bridge import simulate_universal_combat_with_rust

    payload = {
        "battles": [
            {
                "hero": {
                    "hp": hero.hp,
                    "max_hp": hero.max_hp,
                    "atk": hero.atk,
                    "def": hero.defense,
                    "mdef": hero.mdef,
                    "spd": hero.spd,
                    "phys_res": hero.phys_res,
                    "mag_res": hero.mag_res,
                    "phys_dmg_mult": hero.phys_dmg_mult,
                    "mag_dmg_mult": hero.mag_dmg_mult,
                    "shield_effect_mult": hero.shield_effect_mult,
                    "lifesteal": hero.lifesteal,
                    "preemptive_hits": hero.preemptive_hits,
                    "immune_normal_hits": hero.immune_normal_hits,
                    "reflect_def_true_ratio": hero.reflect_def_true_ratio,
                    "atk_mag_bonus_ratio": hero.atk_mag_bonus_ratio,
                    "extra_attack_dmg_mult": hero.extra_attack_dmg_mult,
                    "phys_pen": hero.phys_pen,
                    "mag_pen": hero.mag_pen,
                    "def_ignore_ratio": hero.def_ignore_ratio,
                    "poison_stacks": hero.poison_stacks,
                    "has_mastered_awakening": hero.has_mastered_awakening,
                    "skill_dmg_mult": hero.skill_dmg_mult,
                    "skill_heal_mult": hero.skill_heal_mult,
                    "weiya_hp_threshold": hero.weiya_hp_threshold,
                },
                "enemy": {
                    "hp": enemy_dict["hp"],
                    "max_hp": enemy_dict["hp"],
                    "atk": enemy_dict["attack"],
                    "def": enemy_dict["defense"],
                    "spd": enemy_dict["speed"],
                    "mp": enemy_dict.get("mp", 0),
                    "phys_res": 0.0,
                    "mag_res": 0.0,
                    "traits": list(enemy_dict.get("traits", ())),
                    "skills": dict(enemy_dict.get("skills", {})),
                },
                "context": ctx_overrides,
                "compute_q_blood_slash": False,
            }
        ]
    }
    resp = simulate_universal_combat_with_rust(payload)
    return resp["results"][0]["loss"]


@pytest.mark.parametrize(
    "case_name,skills,ctx_kwargs,expected_eff_hp",
    [
        (
            "co_death",
            {"共亡协志": "2/20"},
            {"alive_remnants_on_map": 3},
            1600,
        ),
        (
            "alchemy_matrix",
            {"炼金矩阵": "10/25"},
            {"alive_constructs_on_map": 4},
            2000,
        ),
        (
            "water_unity",
            {"水天一色": "10/5"},
            {"alive_water_on_map": 4},
            1200,
        ),
        (
            "crystal_plus_aura",
            {"晶体共鸣": "25/25/25/25/50"},
            {"aura_max_hp_bonus": 0.5, "uncollected_gem_totals": (0, 0, 0, 0, 400)},
            1800,
        ),
        (
            "alchemy_plus_swagger",
            {"炼金矩阵": "10/25", "虚张声势": "30"},
            {"alive_constructs_on_map": 5},
            2250,
        ),
        (
            "alchemy_plus_rage",
            {"炼金矩阵": "10/25", "暴怒": "20/25/10"},
            {"alive_constructs_on_map": 5},
            2250,
        ),
    ],
)
def test_t5_tribe_scaling_and_crystal_resonance_enemy_hp_parity(
    case_name: str,
    skills: dict[str, str],
    ctx_kwargs: dict[str, Any],
    expected_eff_hp: int,
):
    from scarlet.universal_rules import (
        _monster_to_enemy_dict,
        assess_monster_combat,
        compute_effective_enemy_max_hp,
        simulate_universal_battle,
    )

    hero = _make_hero_for_combat(atk=120, defense=20, mdef=0, spd=10)
    monster = {
        "event": f"test_{case_name}",
        "enemy_id": 9999,
        "name": f"Test-{case_name}",
        "pos": [1, 1],
        "hp": 1000,
        "atk": 100,
        "def": 20,
        "spd": 10,
        "mp": 0,
        "phys_res": 0.0,
        "mag_res": 0.0,
        "exp": 10,
        "gold": 10,
        "skills": dict(skills),
    }
    enemy_dict, _, _ = _monster_to_enemy_dict(monster)

    eff_hp = compute_effective_enemy_max_hp(enemy_dict, **ctx_kwargs)
    assert eff_hp == expected_eff_hp, f"{case_name}: eff_hp={eff_hp} != {expected_eff_hp}"

    sim_ref = simulate_universal_battle(
        hero_atk=hero.atk,
        hero_def=hero.defense,
        hero_shield=hero.mdef,
        hero_speed=hero.spd,
        enemy=enemy_dict,
        enemy_hp=None,
        enemy_max_hp=1000,
        **ctx_kwargs,
    )
    assert sim_ref is not None and sim_ref > 0

    assessed = assess_monster_combat(
        hero,
        monster,
        room_id="TestRoom",
        evaluate_q_chip=False,
        **ctx_kwargs,
    )
    assert assessed.enemy_max_hp == expected_eff_hp
    assert assessed.enemy_hp == expected_eff_hp
    assert assessed.loss == sim_ref, (
        f"{case_name}: assess_monster_combat={assessed.loss} != simulate(enemy_hp=None)={sim_ref}"
    )

    rust_ctx = dict(ctx_kwargs)
    rust_ctx["enemy_hp"] = None
    rust_ctx["enemy_max_hp"] = 1000
    if "uncollected_gem_totals" in rust_ctx:
        rust_ctx["uncollected_gem_totals"] = list(rust_ctx["uncollected_gem_totals"])
    rust_loss = _sim_rust_single(hero, enemy_dict, rust_ctx)
    assert rust_loss == sim_ref, f"{case_name}: Rust={rust_loss} != Python={sim_ref}"


def test_t5_real_c3_c4_tribe_scaling_parity(scarlet_db):
    from scarlet.challenge_solver import (
        _compute_py_room_ctx,
        _eval_py_battle,
        _initial_py_state,
        compile_challenge_world,
    )
    from scarlet.universal_rules import (
        assess_monster_combat,
        compute_effective_enemy_max_hp,
        simulate_universal_battle,
    )

    # Real C3_AlchemistTower monsters: 涸绝造物 (炼金矩阵, DEF 750) & 强能武装遗骸 (共亡协志)
    w3 = compile_challenge_world("C3_AlchemistTower", db=scarlet_db, use_cache=False)
    st3 = _initial_py_state(w3)
    st3 = replace(st3, hero=replace(st3.hero, hp=500_000, max_hp=500_000, atk=1000))

    checked = 0
    for target_name, skill_tag in (("涸绝造物", "炼金矩阵"), ("强能武装遗骸", "共亡协志")):
        m = next(
            (
                x
                for x in w3.monsters
                if x.name == target_name and skill_tag in (x.enemy_dict.get("traits") or ())
            ),
            None,
        )
        assert m is not None, f"Missing {target_name} with {skill_tag} in C3_AlchemistTower"
        rctx = _compute_py_room_ctx(w3, st3, m.room_idx, use_cache=False)
        eff_hp = compute_effective_enemy_max_hp(
            m.enemy_dict,
            enemy_max_hp=m.base_max_hp,
            aura_max_hp_bonus=rctx.aura_max_hp_bonus,
            alive_remnants_on_map=rctx.alive_remnants,
            alive_constructs_on_map=rctx.alive_constructs,
            alive_water_on_map=rctx.alive_water,
            uncollected_gem_totals=rctx.uncollected_gem_totals,
        )
        assert eff_hp > m.base_max_hp, f"Expected tribe HP bonus on {target_name}"

        eval_res = _eval_py_battle(w3, st3, rctx, m.eid, 0, fill_ratio=1.0, use_cache=False)
        assert eval_res is not None
        ref_loss = simulate_universal_battle(
            hero_atk=st3.hero.atk,
            hero_def=st3.hero.defense,
            hero_shield=st3.hero.mdef,
            hero_speed=st3.hero.spd,
            enemy=m.enemy_dict,
            enemy_hp=None,
            enemy_max_hp=m.base_max_hp,
            enemy_phys_res=m.phys_res,
            enemy_mag_res=m.mag_res,
            aura_max_hp_bonus=rctx.aura_max_hp_bonus,
            aura_atk_bonus=rctx.aura_atk_bonus,
            remnant_kills_on_map=rctx.remnant_kills_on_map,
            alive_remnants_on_map=rctx.alive_remnants,
            alive_ice_on_map=rctx.alive_ice,
            alive_constructs_on_map=rctx.alive_constructs,
            alive_water_on_map=rctx.alive_water,
            uncollected_gem_totals=rctx.uncollected_gem_totals,
            hero_phys_res=st3.hero.phys_res,
            hero_mag_res=st3.hero.mag_res,
            hero_phys_dmg_mult=st3.hero.phys_dmg_mult,
            hero_mag_dmg_mult=st3.hero.mag_dmg_mult,
            hero_shield_effect_mult=st3.hero.shield_effect_mult,
            hero_lifesteal=st3.hero.lifesteal,
            hero_preemptive_hits=st3.hero.preemptive_hits,
            hero_immune_normal_hits=st3.hero.immune_normal_hits,
            hero_reflect_def_true_ratio=st3.hero.reflect_def_true_ratio,
            hero_atk_mag_bonus_ratio=st3.hero.atk_mag_bonus_ratio,
            hero_extra_attack_dmg_mult=st3.hero.extra_attack_dmg_mult,
            hero_phys_pen=st3.hero.phys_pen,
            hero_mag_pen=st3.hero.mag_pen,
            hero_def_ignore_ratio=st3.hero.def_ignore_ratio,
            hero_poison_stacks=st3.hero.poison_stacks,
            hero_allied_atk_bonus=rctx.allied_atk_bonus,
            hero_has_mastered_awakening=st3.hero.has_mastered_awakening,
            enemy_atk_mult=max(0.1, 1.0 - st3.hero.enemy_atk_debuff_ratio),
            map_has_mediocrity_evil=rctx.map_has_mediocrity_evil,
        )
        assert eval_res[0] == ref_loss

        assessed = assess_monster_combat(
            st3.hero,
            m.raw,
            room_id=m.room_id,
            aura_max_hp_bonus=rctx.aura_max_hp_bonus,
            aura_atk_bonus=rctx.aura_atk_bonus,
            remnant_kills_on_map=rctx.remnant_kills_on_map,
            alive_remnants_on_map=rctx.alive_remnants,
            alive_ice_on_map=rctx.alive_ice,
            alive_constructs_on_map=rctx.alive_constructs,
            alive_water_on_map=rctx.alive_water,
            uncollected_gem_totals=rctx.uncollected_gem_totals,
            map_has_mediocrity_evil=rctx.map_has_mediocrity_evil,
            evaluate_q_chip=False,
        )
        assert assessed.loss == ref_loss
        assert assessed.enemy_max_hp == eff_hp
        checked += 1

    assert checked == 2

    # Real C4_Clocktower Clocktower-11 长河泡沫 (水天一色='10/5')
    w4 = compile_challenge_world("C4_Clocktower", db=scarlet_db, use_cache=False)
    st4 = _initial_py_state(w4)
    st4 = replace(st4, hero=replace(st4.hero, hp=500_000, max_hp=500_000, atk=1000))
    m_water = next(
        (
            x
            for x in w4.monsters
            if x.name == "长河泡沫" and "水天一色" in (x.enemy_dict.get("traits") or ())
        ),
        None,
    )
    assert m_water is not None
    rctx4 = _compute_py_room_ctx(w4, st4, m_water.room_idx, use_cache=False)
    eff_hp4 = compute_effective_enemy_max_hp(
        m_water.enemy_dict,
        enemy_max_hp=m_water.base_max_hp,
        aura_max_hp_bonus=rctx4.aura_max_hp_bonus,
        alive_remnants_on_map=rctx4.alive_remnants,
        alive_constructs_on_map=rctx4.alive_constructs,
        alive_water_on_map=rctx4.alive_water,
        uncollected_gem_totals=rctx4.uncollected_gem_totals,
    )
    assert eff_hp4 > m_water.base_max_hp
    eval_res4 = _eval_py_battle(w4, st4, rctx4, m_water.eid, 0, fill_ratio=1.0, use_cache=False)
    assert eval_res4 is not None
    ref_loss4 = simulate_universal_battle(
        hero_atk=st4.hero.atk,
        hero_def=st4.hero.defense,
        hero_shield=st4.hero.mdef,
        hero_speed=st4.hero.spd,
        enemy=m_water.enemy_dict,
        enemy_hp=None,
        enemy_max_hp=m_water.base_max_hp,
        enemy_phys_res=m_water.phys_res,
        enemy_mag_res=m_water.mag_res,
        aura_max_hp_bonus=rctx4.aura_max_hp_bonus,
        aura_atk_bonus=rctx4.aura_atk_bonus,
        remnant_kills_on_map=rctx4.remnant_kills_on_map,
        alive_remnants_on_map=rctx4.alive_remnants,
        alive_ice_on_map=rctx4.alive_ice,
        alive_constructs_on_map=rctx4.alive_constructs,
        alive_water_on_map=rctx4.alive_water,
        uncollected_gem_totals=rctx4.uncollected_gem_totals,
        hero_phys_res=st4.hero.phys_res,
        hero_mag_res=st4.hero.mag_res,
        hero_phys_dmg_mult=st4.hero.phys_dmg_mult,
        hero_mag_dmg_mult=st4.hero.mag_dmg_mult,
        hero_shield_effect_mult=st4.hero.shield_effect_mult,
        hero_lifesteal=st4.hero.lifesteal,
        hero_preemptive_hits=st4.hero.preemptive_hits,
        hero_immune_normal_hits=st4.hero.immune_normal_hits,
        hero_reflect_def_true_ratio=st4.hero.reflect_def_true_ratio,
        hero_atk_mag_bonus_ratio=st4.hero.atk_mag_bonus_ratio,
        hero_extra_attack_dmg_mult=st4.hero.extra_attack_dmg_mult,
        hero_phys_pen=st4.hero.phys_pen,
        hero_mag_pen=st4.hero.mag_pen,
        hero_def_ignore_ratio=st4.hero.def_ignore_ratio,
        hero_poison_stacks=st4.hero.poison_stacks,
        hero_allied_atk_bonus=rctx4.allied_atk_bonus,
        hero_has_mastered_awakening=st4.hero.has_mastered_awakening,
        enemy_atk_mult=max(0.1, 1.0 - st4.hero.enemy_atk_debuff_ratio),
        map_has_mediocrity_evil=rctx4.map_has_mediocrity_evil,
    )
    assert eval_res4[0] == ref_loss4

    # Rust macro_search exact HP-loss parity on a tribe-scaling 炼金矩阵 construct fight
    from scarlet.rust_bridge import solve_challenge_macro_with_rust

    enemy_al = {
        "hp": 1000,
        "attack": 100,
        "defense": 20,
        "speed": 10,
        "mp": 0,
        "traits": ["炼金矩阵", "人工制品"],
        "skills": {"炼金矩阵": "10/25", "人工制品": "10"},
    }
    py_al_loss = simulate_universal_battle(
        hero_atk=120,
        hero_def=20,
        hero_shield=0,
        hero_speed=10,
        enemy=enemy_al,
        enemy_hp=None,
        enemy_max_hp=1000,
        alive_constructs_on_map=1,
    )
    assert py_al_loss is not None and py_al_loss > 0
    prob_al = _make_minimal_rust_world(
        hero_overrides={"hp": 50_000, "max_hp": 50_000, "atk": 120, "def": 20, "mdef": 0, "spd": 10},
        monsters=[
            {
                "eid": 0,
                "room_idx": 0,
                "pos": [1, 0],
                "name": "ConstructMob",
                "hp": 1000,
                "atk": 100,
                "def": 20,
                "spd": 10,
                "mp": 0,
                "phys_res": 0.0,
                "mag_res": 0.0,
                "exp": 1,
                "gold": 0,
                "is_exp_monster": True,
                "is_boss": False,
                "is_construct": True,
                "traits": ["炼金矩阵", "人工制品"],
                "skills": {"炼金矩阵": "10/25", "人工制品": "10"},
            }
        ],
        exp_monsters_total=1,
    )
    rs_al = solve_challenge_macro_with_rust(prob_al)
    assert rs_al["victory"] is True
    assert rs_al["rust_replay_valid"] is True
    assert 50_000 - rs_al["remaining_hp"] == py_al_loss


def test_t5_crystal_resonance_q_chip_no_double_res_hp():
    """Q-chipping a `晶体共鸣` enemy must NOT double-add `res_hp` in residual melee combat."""
    from scarlet.universal_rules import (
        _monster_to_enemy_dict,
        assess_monster_combat,
        compute_crystal_res_hp,
        compute_effective_enemy_max_hp,
        compute_q_blood_slash_values,
        simulate_universal_battle,
    )

    hero = _make_hero_for_combat(atk=120, defense=20, mdef=0, spd=10, mp=2, max_mp=10)
    monster = {
        "event": "test_crys_q",
        "enemy_id": 9998,
        "name": "CrystalTarget",
        "pos": [1, 1],
        "hp": 1000,
        "atk": 120,
        "def": 20,
        "spd": 10,
        "mp": 0,
        "phys_res": 0.0,
        "mag_res": 0.0,
        "exp": 10,
        "gold": 10,
        "skills": {"晶体共鸣": "0/0/0/0/50"},
    }
    gems = (0, 0, 0, 0, 600)
    enemy_dict, _, _ = _monster_to_enemy_dict(monster)
    res_hp = compute_crystal_res_hp(enemy_dict, gems)
    assert res_hp == 300
    eff_max_hp = compute_effective_enemy_max_hp(enemy_dict, uncollected_gem_totals=gems)
    assert eff_max_hp == 1300

    q_dmg, q_heal = compute_q_blood_slash_values(hero, enemy_dict, enemy_phys_res=0.0)
    assert 0 < q_dmg < eff_max_hp
    rem_eff_hp = eff_max_hp - q_dmg
    expected_rem_loss = simulate_universal_battle(
        hero_atk=hero.atk,
        hero_def=hero.defense,
        hero_shield=hero.mdef,
        hero_speed=hero.spd,
        enemy=enemy_dict,
        enemy_hp=rem_eff_hp - res_hp,
        enemy_max_hp=1000,
        uncollected_gem_totals=gems,
    )
    assessed = assess_monster_combat(
        hero,
        monster,
        room_id="TestRoom",
        uncollected_gem_totals=gems,
        evaluate_q_chip=True,
    )
    assert assessed.q_casts == 1
    assert assessed.q_net_hp_loss == expected_rem_loss


# ---------------------------------------------------------------------------
# 2. time_budget_s edge cases (0.0004, +inf, NaN, bool)
# ---------------------------------------------------------------------------


def test_t5_time_budget_boundaries_python_and_rust(scarlet_db):
    from scarlet.challenge_solver import (
        compile_challenge_world,
        solve_challenge_python,
        solve_challenge_rust,
    )

    world = compile_challenge_world("C1_Relic", db=scarlet_db)

    # Sub-ms positive budget rounds UP to >= 1ms (never 0 = infinite)
    pdict_sub = world.to_rust_problem_dict(beam_width=16, max_steps=60, time_budget_s=0.0004)
    assert pdict_sub["config"]["time_budget_ms"] == 1

    # +inf maps to 0 (unlimited) without OverflowError
    pdict_inf = world.to_rust_problem_dict(beam_width=4, max_steps=5, time_budget_s=float("inf"))
    assert pdict_inf["config"]["time_budget_ms"] == 0

    # NaN and bool raise ValueError across all entrypoints
    for bad in (float("nan"), True, False):
        with pytest.raises(ValueError):
            world.to_rust_problem_dict(beam_width=4, max_steps=5, time_budget_s=bad)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            solve_challenge_python("C1_Relic", beam_width=4, max_steps=5, time_budget_s=bad, db=scarlet_db)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            solve_challenge_rust("C1_Relic", beam_width=4, max_steps=5, time_budget_s=bad, db=scarlet_db)  # type: ignore[arg-type]

    # Live execution checks: sub-ms stays bounded and +inf succeeds cleanly
    t0 = time.perf_counter()
    r_sub = solve_challenge_rust("C1_Relic", beam_width=32, max_steps=80, time_budget_s=0.0004, db=scarlet_db)
    dt_sub = time.perf_counter() - t0
    assert r_sub.replay_valid is True
    assert dt_sub < 2.0, f"Sub-ms budget appears unbounded: took {dt_sub:.3f}s"

    r_inf_rs = solve_challenge_rust("C1_Relic", beam_width=4, max_steps=5, time_budget_s=float("inf"), db=scarlet_db)
    assert r_inf_rs.replay_valid is True
    r_inf_py = solve_challenge_python("C1_Relic", beam_width=4, max_steps=5, time_budget_s=float("inf"), db=scarlet_db)
    assert r_inf_py.replay_valid is True

    # Huge finite floats (1e306, 1e308) must clamp to i32::MAX ms without OverflowError
    for huge_tb in (1e306, 1e308):
        pdict_huge = world.to_rust_problem_dict(beam_width=2, max_steps=2, time_budget_s=huge_tb)
        assert pdict_huge["config"]["time_budget_ms"] == 2_147_483_647
        r_huge_py = solve_challenge_python("C1_Relic", beam_width=2, max_steps=2, time_budget_s=huge_tb, db=scarlet_db)
        assert r_huge_py.replay_valid is True
        r_huge_rs = solve_challenge_rust("C1_Relic", beam_width=2, max_steps=2, time_budget_s=huge_tb, db=scarlet_db)
        assert r_huge_rs.replay_valid is True


# ---------------------------------------------------------------------------
# 3. blood_pool_fill_ratio non-finite rejection & cache leak prevention
# ---------------------------------------------------------------------------


def test_t5_blood_pool_fill_ratio_non_finite_and_cache_leak(scarlet_db):
    from scarlet.challenge_solver import (
        _WORLD_CACHE,
        compile_challenge_world,
        solve_challenge_python,
        solve_challenge_rust,
        verify_challenge_solution,
    )
    from scarlet.universal_rules import apply_heal_with_blood_pool, withdraw_blood_pool

    cache_before = len(_WORLD_CACHE)
    w2 = compile_challenge_world("C2_Temple", db=scarlet_db)

    for bad_ratio in (float("nan"), float("inf"), float("-inf"), True):
        with pytest.raises(ValueError):
            compile_challenge_world("C2_Temple", db=scarlet_db, blood_pool_fill_ratio=bad_ratio)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            verify_challenge_solution(w2, [], blood_pool_fill_ratio=bad_ratio)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            solve_challenge_python("C2_Temple", beam_width=4, max_steps=5, time_budget_s=0.1, blood_pool_fill_ratio=bad_ratio, db=scarlet_db)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            solve_challenge_rust("C2_Temple", beam_width=4, max_steps=5, time_budget_s=0.1, blood_pool_fill_ratio=bad_ratio, db=scarlet_db)  # type: ignore[arg-type]

    # Cache must not leak entries for rejected NaN ratios
    assert len(_WORLD_CACHE) <= cache_before + 1

    # Helper fallback parity: NaN/+inf/-inf all fall back to 1.0 (full max_hp)
    for bad_f in (float("nan"), float("inf"), float("-inf")):
        assert apply_heal_with_blood_pool(400, 1000, 0, 800, True, fill_ratio=bad_f) == (1000, 200)
        assert withdraw_blood_pool(400, 1000, 700, fill_ratio=bad_f) == (1000, 100, 600)


# ---------------------------------------------------------------------------
# 4. Replay verifier loopholes (use_bp="false", claimed_metrics, key_exchange)
# ---------------------------------------------------------------------------


def test_t5_replay_verifier_rejects_tampering(scarlet_db):
    from scarlet.challenge_solver import (
        compile_challenge_world,
        verify_challenge_solution,
    )

    w1 = compile_challenge_world("C1_Relic", db=scarlet_db)

    # Forged claimed_metrics: victory, total_remaining_keys, bosses_defeated
    ver_vic = verify_challenge_solution(
        w1, [{"kind": "collect_free"}], claimed_metrics={"victory": True}
    )
    assert ver_vic.replay_valid is False
    assert any("victory" in e for e in ver_vic.errors)

    ver_keys = verify_challenge_solution(
        w1, [{"kind": "collect_free"}], claimed_metrics={"total_remaining_keys": 99999}
    )
    assert ver_keys.replay_valid is False
    assert any("total_remaining_keys" in e for e in ver_keys.errors)

    ver_boss = verify_challenge_solution(
        w1, [{"kind": "collect_free"}], claimed_metrics={"bosses_defeated": ["FAKE_BOSS"]}
    )
    assert ver_boss.replay_valid is False
    assert any("bosses_defeated" in e for e in ver_boss.errors)

    # Non-bool use_bp="false" on a Lv5 soul-water frontier yellow door must be rejected
    w4 = compile_challenge_world("C4_Clocktower", db=scarlet_db, use_cache=False)
    lv5_items = dict(w4.snapshot.items)
    lv5_items["94"] = 1
    w4_lv5 = copy.copy(w4)
    w4_lv5.snapshot = replace(w4.snapshot, items=lv5_items)
    _, _, front_doors, _, _ = w4_lv5.reachable_frontier(0)
    y_door = next(
        (deid for deid in front_doors if w4_lv5.door_by_eid(deid).key_item_id == 1),
        None,
    )
    assert y_door is not None
    ver_bp_str = verify_challenge_solution(
        w4_lv5,
        [{"kind": "open_door", "eid": y_door, "use_bp": "false"}],
    )
    assert ver_bp_str.replay_valid is False
    assert any("use_bp" in e for e in ver_bp_str.errors)

    # Forged key_exchange fields when NPC IS actually reachable must fail on drift (not unreachable)
    w4_npc = copy.copy(w4)
    w4_npc.npc_nodes = (w4.start_node,)
    w4_npc._frontier_cache = {}
    w4_npc.snapshot = replace(w4.snapshot, keys={"yellow": 10, "blue": 10, "red": 0, "green": 0})
    ver_kex_bad = verify_challenge_solution(
        w4_npc,
        [
            {
                "kind": "key_exchange",
                "rule_idx": 0,
                "give_key_id": 999,
                "give_count": 0,
                "recv_key_id": 3,
                "recv_count": 999,
            }
        ],
    )
    assert ver_kex_bad.replay_valid is False
    assert any("drift" in e for e in ver_kex_bad.errors), f"Expected drift error, got {ver_kex_bad.errors}"
    assert not any("unreachable" in e for e in ver_kex_bad.errors)

    # Forged recv_key_id=None on a key-producing rule must also be rejected under strict verification
    ver_kex_none = verify_challenge_solution(
        w4_npc,
        [{"kind": "key_exchange", "rule_idx": 0, "recv_key_id": None}],
    )
    assert ver_kex_none.replay_valid is False
    assert any("drift" in e and "recv_key_id" in e for e in ver_kex_none.errors), (
        f"Expected recv_key_id drift error, got {ver_kex_none.errors}"
    )

    # Over-specified battle_q q_casts (1 cast kills, forged q_casts=3) must fail strict verification
    w1_strong = copy.copy(w1)
    w1_strong.initial_hero = replace(w1.initial_hero, atk=500, mp=6, max_mp=10, has_blood_slash=True)
    _, front_mons_1, _, _, _ = w1_strong.reachable_frontier(0)
    ver_over_q = verify_challenge_solution(
        w1_strong,
        [{"kind": "battle_q", "eid": front_mons_1[0], "q_casts": 3}],
    )
    assert ver_over_q.replay_valid is False, "Over-specified battle_q q_casts must fail strict replay"
    ver_exact_q = verify_challenge_solution(
        w1_strong,
        [{"kind": "battle_q", "eid": front_mons_1[0], "q_casts": 1}],
    )
    assert ver_exact_q.replay_valid is True


# ---------------------------------------------------------------------------
# 5. 魔核之心 (mana_core_refills) ordering parity between chip_q and battle_q
# ---------------------------------------------------------------------------


def test_t5_mana_core_refills_chip_q_vs_battle_q_parity(scarlet_db):
    from scarlet.challenge_solver import (
        _apply_py_action,
        _initial_py_state,
        compile_challenge_world,
    )
    from scarlet.rust_bridge import solve_challenge_macro_with_rust

    w1 = compile_challenge_world("C1_Relic", db=scarlet_db, use_cache=False)
    st0 = _initial_py_state(w1)
    st1, err = _apply_py_action(w1, st0, {"kind": "collect_free"}, fill_ratio=1.0)
    assert err is None and st1 is not None

    # Hero with mp=2, max_mp=10, mana_core_refills=1, high ATK so 1 Q kills frontier slime
    st_mc = replace(
        st1,
        hero=replace(st1.hero, mp=2, max_mp=10, atk=500, has_blood_slash=True),
        mana_core_refills=1,
    )
    _, front_mons, _, _, _ = w1.reachable_frontier(st_mc.cleared_blockers)
    target_eid = front_mons[0]

    st_chip, err_c = _apply_py_action(
        w1, st_mc, {"kind": "chip_q", "eid": target_eid}, fill_ratio=1.0, strict_verify=True
    )
    assert err_c is None and st_chip is not None
    assert (st_chip.cleared_blockers & (1 << target_eid)) != 0

    st_bq, err_b = _apply_py_action(
        w1,
        st_mc,
        {"kind": "battle_q", "eid": target_eid, "q_casts": 1},
        fill_ratio=1.0,
        strict_verify=True,
    )
    assert err_b is None and st_bq is not None

    # Both must trigger 魔核之心 (+8 on hitting 0) BEFORE +1 kill MP -> mp=9, refills=0
    assert st_chip.hero.mp == 9 and st_chip.mana_core_refills == 0
    assert st_bq.hero.mp == st_chip.hero.mp == 9
    assert st_bq.mana_core_refills == st_chip.mana_core_refills == 0

    # Also verify Rust macro solver triggers 魔核之心 identically in battle_q
    rust_prob = _make_minimal_rust_world(
        hero_overrides={
            "hp": 1000,
            "max_hp": 1000,
            "mp": 2,
            "max_mp": 10,
            "atk": 500,
            "mana_core_refills": 1,
            "has_blood_slash": True,
        },
        monsters=[
            {
                "eid": 0,
                "room_idx": 0,
                "pos": [1, 0],
                "name": "Target",
                "hp": 100,
                "atk": 900,
                "def": 0,
                "spd": 10,
                "mp": 0,
                "phys_res": 0.0,
                "mag_res": 0.0,
                "exp": 1,
                "gold": 0,
                "is_exp_monster": True,
                "is_boss": False,
                "traits": [],
                "skills": {},
            }
        ],
        exp_monsters_total=1,
    )
    res = solve_challenge_macro_with_rust(rust_prob)
    assert res["victory"] is True
    assert res["rust_replay_valid"] is True


# ---------------------------------------------------------------------------
# 6. Rust FFI & MacroWorld::validate() boundary gaps
# ---------------------------------------------------------------------------


def _make_minimal_rust_world(
    *,
    hero_overrides: dict[str, Any] | None = None,
    config_overrides: dict[str, Any] | None = None,
    monsters: list[dict[str, Any]] | None = None,
    non_blockers: list[dict[str, Any]] | None = None,
    rooms: list[dict[str, Any]] | None = None,
    comps: list[dict[str, Any]] | None = None,
    exp_monsters_total: int = 0,
) -> dict[str, Any]:
    mons = monsters or []
    nbs = non_blockers or []
    nm = len(mons)
    rms = rooms or [{"room_id": "R0", "monster_eids": list(range(nm)), "gem_cons_eids": []}]
    if comps is None:
        comps = [
            {
                "room_idx": 0,
                "adj_blockers": list(range(nm)),
                "free_events": [nm + i for i in range(len(nbs))],
                "static_teleports": [],
                "dynamic_teleports": [],
            }
        ]
    blocker_topo = [
        {
            "room_idx": m["room_idx"],
            "adj_comps": [0],
            "adj_blockers": [],
            "free_events": [],
            "static_teleports": [],
            "dynamic_teleports": [],
        }
        for m in mons
    ]
    hero = {
        "level": 1,
        "hp": 1000,
        "max_hp": 1000,
        "hp_pool": 0,
        "has_blood_pool": False,
        "mp": 10,
        "max_mp": 10,
        "blood_point": 0,
        "soul_water_level": 1,
        "soul_solvent_count": 0,
        "mana_core_refills": 0,
        "hp_get_mult": 1.0,
        "atk": 100,
        "def": 10,
        "mdef": 0,
        "spd": 10,
        "base_atk": 100,
        "base_def": 10,
        "base_mdef": 0,
        "base_spd": 10,
        "base_max_hp": 1000,
        "keys": [0, 0, 0, 0],
        "level_caps": {
            "atkmax": 999,
            "defmax": 999,
            "mdefmax": 999,
            "spdmax": 999,
            "maxhpmax": 99999,
            "equip_flat": [0, 0, 0, 0, 0],
            "equip_pct": [0.0, 0.0, 0.0, 0.0, 0.0],
        },
        "has_blood_slash": False,
        "enemy_atk_debuff_ratio": 0.0,
        "combat_spec": {
            "atk": 100,
            "def": 10,
            "mdef": 0,
            "spd": 10,
            "phys_res": 0.0,
            "mag_res": 0.0,
            "phys_dmg_mult": 1.0,
            "mag_dmg_mult": 1.0,
            "shield_effect_mult": 1.0,
            "lifesteal": 0.0,
            "preemptive_hits": 0,
            "immune_normal_hits": 0,
            "reflect_def_true_ratio": 0.0,
            "atk_mag_bonus_ratio": 0.0,
            "extra_attack_dmg_mult": 1.0,
            "phys_pen": 0.0,
            "mag_pen": 0.0,
            "def_ignore_ratio": 0.0,
            "poison_stacks": 0,
            "allied_atk_bonus": 0.0,
            "has_mastered_awakening": True,
            "skill_dmg_mult": 1.0,
            "skill_heal_mult": 1.0,
            "weiya_hp_threshold": 0.5,
        },
    }
    if hero_overrides:
        hero.update(hero_overrides)
        for k in ("atk", "def", "mdef", "spd", "has_mastered_awakening"):
            if k in hero_overrides:
                hero["combat_spec"][k] = hero_overrides[k]
    cfg = {
        "beam_width": 8,
        "max_steps": 30,
        "time_budget_ms": 500,
        "use_pareto": True,
        "blood_pool_fill_ratio": 1.0,
        "enable_q_skill": True,
        "enable_ability_door_pruning": True,
        "max_branch_battles": 8,
        "max_branch_doors": 8,
    }
    if config_overrides:
        cfg.update(config_overrides)
    return {
        "map_id": "T5_Synthetic",
        "start_node": 0,
        "exp_monsters_total": exp_monsters_total,
        "seeds_total": 0,
        "required_boss_eids": [],
        "phase3_boss_rules": [],
        "config": cfg,
        "initial_hero": hero,
        "key_exchange": {"allows_arbitrary_exchange": False, "npc_nodes": [], "rules": []},
        "rooms": rms,
        "comps": comps,
        "blocker_topo": blocker_topo,
        "monsters": mons,
        "doors": [],
        "non_blockers": nbs,
    }


def test_t5_rust_ffi_and_validate_boundaries():
    from scarlet.rust_bridge import (
        simulate_universal_combat_with_rust,
        solve_challenge_macro_with_rust,
    )
    from scarlet.universal_rules import simulate_universal_battle

    # 1. Bool skill parameter parity (`{"虚张声势": True}` -> default 30%, NOT 1%)
    enemy_py = {
        "hp": 100,
        "attack": 60,
        "defense": 0,
        "speed": 10,
        "mp": 0,
        "traits": ["虚张声势"],
        "skills": {"虚张声势": True},
    }
    py_loss = simulate_universal_battle(
        hero_atk=60, hero_def=20, hero_shield=0, hero_speed=10, enemy=enemy_py
    )
    rust_resp = simulate_universal_combat_with_rust(
        {
            "battles": [
                {
                    "hero": {"atk": 60, "def": 20, "mdef": 0, "spd": 10},
                    "enemy": {
                        "hp": 100,
                        "atk": 60,
                        "def": 0,
                        "spd": 10,
                        "traits": ["虚张声势"],
                        "skills": {"虚张声势": True},
                    },
                    "context": {},
                    "compute_q_blood_slash": False,
                }
            ]
        }
    )
    assert rust_resp["results"][0]["loss"] == py_loss == 58

    # 2. i32 key saturation: 2147483647 + 10 saturates (never wraps negative)
    prob_sat = _make_minimal_rust_world(
        hero_overrides={"keys": [2147483647, 0, 0, 0]},
        non_blockers=[
            {"kind": "item", "eid": 0, "room_idx": 0, "item_id": 1, "count": 10, "is_ability_seed": False}
        ],
    )
    res_sat = solve_challenge_macro_with_rust(prob_sat)
    assert res_sat["remaining_keys"]["1"] == 2147483647
    assert res_sat["rust_replay_valid"] is True

    # 3. Negative item count rejected by MacroWorld::validate()
    prob_neg_item = _make_minimal_rust_world(
        hero_overrides={"keys": [1, 0, 0, 0]},
        non_blockers=[
            {"kind": "item", "eid": 0, "room_idx": 0, "item_id": 1, "count": -5, "is_ability_seed": False}
        ],
    )
    with pytest.raises(ValueError):
        solve_challenge_macro_with_rust(prob_neg_item)

    # 4. Dead initial hero (hp=0) rejected by MacroWorld::validate()
    prob_dead = _make_minimal_rust_world(hero_overrides={"hp": 0})
    with pytest.raises(ValueError):
        solve_challenge_macro_with_rust(prob_dead)

    # 5. Negative initial keys rejected by MacroWorld::validate()
    prob_neg_key = _make_minimal_rust_world(hero_overrides={"keys": [-1, 0, 0, 0]})
    with pytest.raises(ValueError):
        solve_challenge_macro_with_rust(prob_neg_key)

    # 6. >128 rooms (135 rooms) handled cleanly without panic or truncation
    n_rooms = 135
    rooms_135 = [{"room_id": f"R{i}", "monster_eids": [], "gem_cons_eids": []} for i in range(n_rooms)]
    comps_135 = [
        {
            "room_idx": i,
            "adj_blockers": [],
            "free_events": [],
            "static_teleports": [i + 1] if i + 1 < n_rooms else [],
            "dynamic_teleports": [],
        }
        for i in range(n_rooms)
    ]
    prob_135 = _make_minimal_rust_world(rooms=rooms_135, comps=comps_135)
    res_135 = solve_challenge_macro_with_rust(prob_135)
    assert res_135["victory"] is True
    assert res_135["rust_replay_valid"] is True


# ---------------------------------------------------------------------------
# 7. can_open_door_with_bp rejects Python bool arguments
# ---------------------------------------------------------------------------


def test_t5_can_open_door_with_bp_rejects_bool():
    from scarlet.universal_rules import can_open_door_with_bp

    assert can_open_door_with_bp({94: 1}, True, 1, 5) == (False, 0)
    assert can_open_door_with_bp({94: 1}, 1, True, 5) == (False, 0)
    assert can_open_door_with_bp({94: 1}, 1, 1, True) == (False, 0)
    assert can_open_door_with_bp({94: 1}, 1, 1, 5) == (True, 1)


# ---------------------------------------------------------------------------
# 8. Story planner legendary weapon × Awakening priority (all 6 branches)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "wid,req_aw,bkey,blood_tid",
    [
        (15, 11, (1, 1), 8),
        (23, 24, (1, 2), 19),
        (31, 37, (1, 3), 34),
        (47, 59, (2, 1), 55),
        (38, 72, (2, 2), 68),
        (55, 85, (2, 3), 81),
    ],
)
@pytest.mark.parametrize("avail_tp", [15, 18])
def test_t5_story_planner_legendary_weapon_awakening_priority_all_six(
    scarlet_db,
    wid: int,
    req_aw: int,
    bkey: tuple[int, int],
    blood_tid: int,
    avail_tp: int,
):
    from scarlet.story_planner import plan_story_loadout_and_points

    talents_codex = scarlet_db.get_codex("talents")["entries"]
    # Invest >=42 points in this branch's Tier 1..4 talents EXCLUDING blood_tid
    branch_talents: dict[str, int] = {}
    pts = 0
    for k, entry in sorted(talents_codex.items(), key=lambda kv: int(kv[0])):
        tid = int(k)
        if tid <= 1 or tid == blood_tid or not isinstance(entry, dict):
            continue
        if (int(entry.get("talentFatherTree", 0)), int(entry.get("talentSonTree", 0))) != bkey:
            continue
        tier = int(entry.get("talentLevel", 1))
        if tier <= 4:
            branch_talents[str(tid)] = 2
            pts += 3 * tier
    assert pts >= 42

    snap = make_story_snapshot(
        scarlet_db,
        "M09_Temple",
        level=15,
        gold=0,
        talent_point=avail_tp,
        max_talent_point=pts + avail_tp,
        weapon=str(wid),
        accessories=[],
        equip_pool=[wid],
        formulas=[],
        talents=branch_talents,
    )
    plan = plan_story_loadout_and_points(snap, "M09_Temple", scarlet_db)

    assert plan.recommended_weapon.get("equip_id") == wid, (
        f"Legendary weapon {wid} dropped (got {plan.recommended_weapon}); warnings={plan.warnings}"
    )
    aw_allocs = [a for a in plan.talent_allocations if int(a["talent_id"]) == req_aw]
    assert any(int(a["to_level"]) == 2 for a in aw_allocs), (
        f"Awakening {req_aw} not mastered for legendary weapon {wid}: {plan.talent_allocations}"
    )
    assert not any("已从合法候选配装中忽略" in w for w in plan.warnings), (
        f"Contradictory legendary-drop warning emitted: {plan.warnings}"
    )


# ---------------------------------------------------------------------------
# 9. Story planner craft -> recast acquisition chain (formulaType=2 -> 3)
# ---------------------------------------------------------------------------


def test_t5_story_planner_craft_then_recast_chain(scarlet_db):
    from scarlet.story_planner import _EconomyGraph

    # F96 crafts 100 红血魔药 for 7,000G; F112 recasts 100 -> 101 红莲魔药 for 0G
    econ_unlocked = _EconomyGraph(scarlet_db, allowed_formulas=[96, 112])
    plan_101 = econ_unlocked.plan_loadout_acquisition([101], Counter(), Counter())
    assert plan_101.feasible is True
    assert plan_101.gold_cost == 7000
    actions = [s["action"] for s in plan_101.steps]
    assert actions == ["craft_new", "recast_reforge"]
    assert plan_101.steps[0]["equip_id"] == 100 and plan_101.steps[0]["formula_ids"] == [96]
    assert plan_101.steps[1]["equip_id"] == 101 and plan_101.steps[1]["formula_ids"] == [112]
    assert plan_101.steps[1]["gold_cost"] == 0
    assert all(int(s.get("gold_lost", 0)) == 0 for s in plan_101.steps)

    # Locking F112 must still block acquiring 101
    econ_locked = _EconomyGraph(scarlet_db, allowed_formulas=[96])
    plan_locked = econ_locked.plan_loadout_acquisition([101], Counter(), Counter())
    assert plan_locked.feasible is False


# ---------------------------------------------------------------------------
# 10. route_advisor.py over-MP preservation & non-finite parameter validation
# ---------------------------------------------------------------------------


def test_t5_route_advisor_over_mp_preservation_and_non_finite_params(scarlet_db):
    from scarlet.live_save import align_snapshot_to_database
    from scarlet.route_advisor import (
        ResidualRouteEnv,
        SimAction,
        plan_live_routes,
        verify_route_replay,
    )

    # Official over-MP campaigns (C3: 13/10, C5: 14/10, C6: 22/16) with Lv5 soul water (heal_mp=2)
    for map_id, expected_over_mp in (
        ("C3_AlchemistTower", 13),
        ("C5_Trials5", 14),
        ("C6_Juggernaut", 22),
    ):
        snap = make_challenge_snapshot(
            scarlet_db,
            map_id,
            override_items={"94": 1},
            override_hp=100,
            override_blood_point=3,
        )
        res = align_snapshot_to_database(snap, scarlet_db)
        level_data = scarlet_db.load_level(res.level_file)
        env = ResidualRouteEnv(res, scarlet_db, level_data, backend="python")
        assert env.initial_state.hero.mp == expected_over_mp
        nxt_pair = env.apply_action(env.initial_state, SimAction(kind="blood_heal"))
        assert nxt_pair is not None
        nxt_state, _ = nxt_pair
        assert nxt_state.hero.mp >= expected_over_mp, (
            f"{map_id} blood_heal destroyed over-MP: {expected_over_mp} -> {nxt_state.hero.mp}"
        )

    # Synthetic over-MP (15/10) across battle (+1 MP) and collect_free (MPMAX +1)
    c1_snap = make_challenge_snapshot(scarlet_db, "C1_Relic")
    c1_res = align_snapshot_to_database(c1_snap, scarlet_db)
    c1_level = scarlet_db.load_level(c1_res.level_file)
    env1 = ResidualRouteEnv(c1_res, scarlet_db, c1_level, backend="python")
    over_state = replace(
        env1.initial_state,
        hero=replace(env1.initial_state.hero, mp=15, max_mp=10, atk=500, hp=5000, max_hp=5000),
    )

    # Test battle preserving over-MP (15/10 + 1 -> 15, not 10)
    _, front_mons, _, _ = env1.reachable_frontier(over_state.blocker_mask)
    assert front_mons
    b_res = env1.apply_action(over_state, SimAction(kind="battle", target_eid=front_mons[0]))
    assert b_res is not None
    b_state, _ = b_res
    assert b_state.hero.mp == 15

    # Direct synthetic MPMAX event test via a minimal room override
    c1_level_mod = json.loads(json.dumps(c1_level))
    start_room_data = c1_level_mod["rooms"][c1_snap.room_id]
    start_room_data.setdefault("consumables", []).append(
        {
            "event": "t5_mpmax_gem",
            "pos": list(c1_snap.pos),
            "type": "MPMAX",
            "value": 1,
        }
    )
    res_mod = align_snapshot_to_database(c1_snap, scarlet_db)
    res_mod.rooms[c1_snap.room_id].consumables.append(
        {
            "event": "t5_mpmax_gem",
            "pos": list(c1_snap.pos),
            "type": "MPMAX",
            "value": 1,
        }
    )
    env_mod = ResidualRouteEnv(res_mod, scarlet_db, c1_level_mod, backend="python")
    over_mod = replace(
        env_mod.initial_state,
        hero=replace(env_mod.initial_state.hero, mp=15, max_mp=10),
    )
    cf_res = env_mod.apply_action(over_mod, SimAction(kind="collect_free"))
    assert cf_res is not None
    cf_state, _ = cf_res
    assert cf_state.hero.max_mp >= 11
    assert cf_state.hero.mp == 15, f"MPMAX destroyed over-MP: 15 -> {cf_state.hero.mp}"

    # Non-finite parameter validation
    for bad_ratio in (float("nan"), float("inf"), float("-inf"), True):
        with pytest.raises(ValueError):
            ResidualRouteEnv(c1_res, scarlet_db, c1_level, blood_pool_fill_ratio=bad_ratio)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            plan_live_routes(c1_res, scarlet_db, blood_pool_fill_ratio=bad_ratio, backend="python")  # type: ignore[arg-type]

    for bad_tb in (float("nan"), float("inf"), float("-inf"), 0.0, -10.0, True):
        with pytest.raises(ValueError):
            plan_live_routes(c1_res, scarlet_db, time_budget_ms=bad_tb, backend="python")  # type: ignore[arg-type]

    # Verify JSON-serializable output (allow_nan=False) on valid run + replay verification
    bundle = plan_live_routes(
        c1_res,
        scarlet_db,
        top_routes=2,
        horizon_steps=3,
        beam_width=8,
        time_budget_ms=150.0,
        blood_pool_fill_ratio=0.49,
        backend="python",
    )
    json.dumps(bundle.to_dict(), allow_nan=False)
    for route in bundle.routes:
        assert route.replay_valid is True


# ---------------------------------------------------------------------------
# 11. Companion HTTP adversarial error handling & GET /api/scarlet/routes parity
# ---------------------------------------------------------------------------


def test_t5_companion_post_malformed_observed_at_ms_and_get_routes_parity(tmp_path: Path):
    from scarlet.companion import make_scarlet_server

    save_dir = tmp_path / "userdata"
    save_dir.mkdir(parents=True, exist_ok=True)
    save_dict = make_save_dict(
        room_id="Relic_00",
        pos=(12, 13),
        challenge_mode=True,
        mission_id=5,
        hp=1100,
        max_hp=1100,
    )
    write_encrypted_save(save_dir / "autoSave1.save", save_dict, passphrase=SYNTHETIC_SAVE_PASSPHRASE)

    server = make_scarlet_server(
        host="127.0.0.1",
        port=0,
        userdata_dir=str(save_dir),
        save_passphrase=SYNTHETIC_SAVE_PASSPHRASE,
        use_user_config=False,
    )
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{port}"
    try:
        # 1. Malformed / null observed_at_ms MUST return HTTP 400 JSON (never RemoteDisconnected)
        for endpoint, extra in (
            ("/api/scarlet/settings", {}),
            ("/api/scarlet/context/process", {"running": True}),
            ("/api/scarlet/context/frame", {}),
            ("/api/scarlet/auto_step", {}),
        ):
            for bad_val in ("not_an_int", None, True):
                body = dict(extra)
                body["observed_at_ms"] = bad_val
                code, resp = http_json_request(f"{base}{endpoint}", method="POST", payload=body)
                assert code == 400, f"{endpoint} with observed_at_ms={bad_val!r} returned {code}: {resp}"
                assert isinstance(resp, dict) and "error" in resp

        # Omitting observed_at_ms on /api/scarlet/settings still returns 200
        code_ok, resp_ok = http_json_request(f"{base}/api/scarlet/settings", method="POST", payload={})
        assert code_ok == 200 and resp_ok.get("ok") is True

        # Missing image_path on /api/scarlet/auto_step returns HTTP 400 JSON (never crashes)
        code_img, resp_img = http_json_request(
            f"{base}/api/scarlet/auto_step",
            method="POST",
            payload={"image_path": str(tmp_path / "does_not_exist.png")},
        )
        assert code_img == 400 and isinstance(resp_img, dict) and "error" in resp_img

        # 2. GET /api/scarlet/routes strict validation for beam_width, time_budget_ms, blood_pool_fill_ratio
        invalid_queries = (
            "backend=python&beam_width=-1",
            "backend=python&beam_width=0",
            "backend=python&beam_width=abc",
            "backend=python&time_budget_ms=abc",
            "backend=python&time_budget_ms=0",
            "backend=python&time_budget_ms=-5",
            "backend=python&time_budget_ms=nan",
            "backend=python&blood_pool_fill_ratio=9.9",
            "backend=python&blood_pool_fill_ratio=-0.1",
            "backend=python&blood_pool_fill_ratio=nan",
        )
        for q in invalid_queries:
            code, resp = http_json_request(f"{base}/api/scarlet/routes?{q}", method="GET")
            assert code == 400, f"GET /api/scarlet/routes?{q} expected 400, got {code}: {resp}"
            assert isinstance(resp, dict) and "error" in resp

        # 3. GET /api/scarlet/routes valid parameters succeed and return valid JSON
        code_v, resp_v = http_json_request(
            f"{base}/api/scarlet/routes?backend=python&beam_width=8&time_budget_ms=150&blood_pool_fill_ratio=0.49",
            method="GET",
        )
        assert code_v == 200, f"Expected 200, got {code_v}: {resp_v}"
        assert resp_v.get("status") == "OK"
        assert isinstance(resp_v.get("route_plans"), dict)
        json.dumps(resp_v, allow_nan=False)
    finally:
        server.shutdown()
        server.server_close()
        t.join(timeout=5.0)


# ---------------------------------------------------------------------------
# 12. Iteration 2 Regression: chip_q followed by shrinking eff_max_hp (Python & Rust)
# ---------------------------------------------------------------------------


def test_t5_chip_q_shrinking_eff_max_hp_never_exceeds_unchipped(scarlet_db):
    from scarlet.challenge_solver import (
        _apply_py_action,
        _compute_py_room_ctx,
        _eval_py_battle,
        _initial_py_state,
        compile_challenge_world,
    )
    from scarlet.rust_bridge import solve_challenge_macro_with_rust

    # (a) Real C3_AlchemistTower 涸绝造物 (炼金矩阵): chip -> kill another construct in same room -> eff_max_hp shrinks
    w3 = compile_challenge_world("C3_AlchemistTower", db=scarlet_db, use_cache=False)
    target_m = None
    other_construct = None
    for m in w3.monsters:
        if "炼金矩阵" in (m.enemy_dict.get("traits") or ()):
            oc = next(
                (o for o in w3.monsters if o.eid != m.eid and o.room_idx == m.room_idx and o.is_construct),
                None,
            )
            if oc is not None:
                target_m, other_construct = m, oc
                break
    assert target_m is not None and other_construct is not None

    st0 = _initial_py_state(w3)
    st_rich = replace(
        st0,
        hero=replace(st0.hero, hp=500_000, max_hp=500_000, atk=1000, mp=10, max_mp=10, has_blood_slash=True),
    )
    rctx_before = _compute_py_room_ctx(w3, st_rich, target_m.room_idx, use_cache=False)
    from scarlet.universal_rules import compute_effective_enemy_max_hp, compute_q_blood_slash_values

    eff_before = compute_effective_enemy_max_hp(
        target_m.enemy_dict,
        enemy_max_hp=target_m.base_max_hp,
        aura_max_hp_bonus=rctx_before.aura_max_hp_bonus,
        alive_remnants_on_map=rctx_before.alive_remnants,
        alive_constructs_on_map=rctx_before.alive_constructs,
        alive_water_on_map=rctx_before.alive_water,
        uncollected_gem_totals=rctx_before.uncollected_gem_totals,
    )
    qdmg, _ = compute_q_blood_slash_values(st_rich.hero, target_m.enemy_dict, enemy_phys_res=target_m.phys_res)
    assert qdmg > 0 and qdmg < eff_before

    # Simulate state after 1 chip_q on target_m and killing other_construct
    st_after_shrink_unchipped = replace(
        st_rich,
        cleared_blockers=st_rich.cleared_blockers | (1 << other_construct.eid),
        done_events=st_rich.done_events | (1 << other_construct.eid),
    )
    st_after_shrink_chipped = replace(
        st_after_shrink_unchipped,
        damaged_monsters=st_after_shrink_unchipped.with_damage_dealt(target_m.eid, qdmg),
    )
    rctx_after = _compute_py_room_ctx(w3, st_after_shrink_unchipped, target_m.room_idx, use_cache=False)
    eff_after = compute_effective_enemy_max_hp(
        target_m.enemy_dict,
        enemy_max_hp=target_m.base_max_hp,
        aura_max_hp_bonus=rctx_after.aura_max_hp_bonus,
        alive_remnants_on_map=rctx_after.alive_remnants,
        alive_constructs_on_map=rctx_after.alive_constructs,
        alive_water_on_map=rctx_after.alive_water,
        uncollected_gem_totals=rctx_after.uncollected_gem_totals,
    )
    assert eff_after < eff_before

    res_unchipped = _eval_py_battle(
        w3, st_after_shrink_unchipped, rctx_after, target_m.eid, 0, fill_ratio=1.0, use_cache=False
    )
    res_chipped = _eval_py_battle(
        w3, st_after_shrink_chipped, rctx_after, target_m.eid, 0, fill_ratio=1.0, use_cache=False
    )
    assert res_unchipped is not None and res_chipped is not None
    assert res_chipped[0] < res_unchipped[0], (
        f"Chipped loss ({res_chipped[0]}) must be strictly < unchipped loss ({res_unchipped[0]}) after eff_max_hp shrink"
    )

    # (b) Rust macro solver: chip_q(eid=0) MUST execute BEFORE eid=1 (aura holder) dies and shrinks
    # eid=0's eff_max_hp from 900 -> 450!
    # Hero starts at hp=1200, max_hp=2000 (威压 ON: 1200 > 1000 -> qdmg=175, qheal=75), mp=2, atk=100.
    # - Killing eid=1 (hp=100, eff_max_hp=200, atk=250) deals 250 dmg:
    #   * If battle(1) runs first -> hero hp drops to 950 (威压 OFF -> delayed qdmg=125 -> 450-125=325 -> 3 hits*400=1200 > 1125 -> LETHAL!).
    #   * Unchipped battle(0) after shrink -> 450 HP with 虚张声势 (+30% -> 520 atk) -> 4*520=2080 -> LETHAL!
    #   * Pre-shrink chip_q(0) -> battle(1) -> battle(0):
    #     1. chip_q(0) while 威压 ON: qdmg=175, qheal=75 -> hp=1275, damage_dealt(0)=175.
    #     2. battle(1): hp=1275-250=1025, aura gone -> eid=0 eff_max_hp shrinks 900 -> 450.
    #     3. battle(0): cur_hp = 450 - 175 = 275 (虚张声势 OFF, atk=400) -> 2*400=800 -> survives with 225 HP!
    def _make_shrink_prob(*, hero_hp: int, hero_max_hp: int, enable_q: bool) -> dict:
        return {
            "map_id": "T5_ChipShrink",
            "num_comps": 1,
            "num_monsters": 2,
            "num_doors": 0,
            "num_events": 2,
            "start_node": 0,
            "exp_monsters_total": 1,
            "seeds_total": 0,
            "required_boss_eids": [0],
            "rooms": [
                {
                    "room_idx": 0,
                    "room_id": "R0",
                    "monster_eids": [0, 1],
                    "gem_cons_eids": [],
                    "allied_atk_bonus": 0.0,
                    "initial_remnant_kills": 0,
                    "has_crystal_res_monster": False,
                }
            ],
            "comps": [
                {
                    "room_idx": 0,
                    "adj_blockers": [0, 1],
                    "free_events": [],
                    "static_teleports": [],
                    "dynamic_teleports": [],
                }
            ],
            "monsters": [
                {
                    "eid": 0,
                    "room_idx": 0,
                    "pos": [1, 1],
                    "name": "T5ShrinkBoss",
                    "hp": 450,
                    "attack": 400,
                    "defense": 0,
                    "speed": 10,
                    "mp": 0,
                    "phys_res": 0.0,
                    "mag_res": 0.0,
                    "traits": ["虚张声势"],
                    "skills": {"虚张声势": "30"},
                    "exp": 10,
                    "gold": 0,
                    "is_exp_monster": True,
                    "is_boss": True,
                    "is_remnant": False,
                    "is_ice": False,
                    "is_construct": False,
                    "is_water": False,
                    "is_commander": False,
                    "aura_key_id": 0,
                    "aura_max_hp_bonus": 0.0,
                    "aura_atk_bonus": 0.0,
                },
                {
                    "eid": 1,
                    "room_idx": 0,
                    "pos": [2, 1],
                    "name": "T5AuraMinion",
                    "hp": 100,
                    "attack": 250,
                    "defense": 0,
                    "speed": 10,
                    "mp": 0,
                    "phys_res": 0.0,
                    "mag_res": 0.0,
                    "traits": [],
                    "skills": {},
                    "exp": 0,
                    "gold": 0,
                    "is_exp_monster": False,
                    "is_boss": False,
                    "is_remnant": False,
                    "is_ice": False,
                    "is_construct": False,
                    "is_water": False,
                    "is_commander": False,
                    "aura_key_id": 1,
                    "aura_max_hp_bonus": 1.0,
                    "aura_atk_bonus": 0.0,
                },
            ],
            "doors": [],
            "blocker_topo": [
                {
                    "room_idx": 0,
                    "adj_comps": [0],
                    "adj_blockers": [],
                    "static_teleports": [],
                    "dynamic_teleports": [],
                },
                {
                    "room_idx": 0,
                    "adj_comps": [0],
                    "adj_blockers": [],
                    "static_teleports": [],
                    "dynamic_teleports": [],
                },
            ],
            "non_blockers": [],
            "npc_nodes": [],
            "key_exchange": {"allows_arbitrary_exchange": False, "rules": []},
            "phase3_boss_rules": [],
            "initial_hero": {
                "level": 1,
                "hp": hero_hp,
                "max_hp": hero_max_hp,
                "hp_pool": 0,
                "has_blood_pool": False,
                "mp": 2,
                "max_mp": 10,
                "blood_point": 0,
                "soul_water_level": 1,
                "soul_solvent_count": 0,
                "mana_core_refills": 0,
                "atk": 100,
                "def": 0,
                "mdef": 0,
                "spd": 10,
                "base_atk": 100,
                "base_def": 0,
                "base_mdef": 0,
                "base_spd": 10,
                "base_max_hp": hero_max_hp,
                "hp_get_mult": 1.0,
                "enemy_atk_debuff_ratio": 0.0,
                "has_blood_slash": True,
                "has_mastered_awakening": True,
                "keys": [0, 0, 0, 0],
                "level_caps": {"atk_max": 0, "def_max": 0, "mdef_max": 0, "spd_max": 0, "max_hp_max": 0},
            },
            "config": {
                "beam_width": 16,
                "max_steps": 10,
                "time_budget_ms": 2000,
                "blood_pool_fill_ratio": 1.0,
                "enable_ability_door_pruning": True,
                "enable_q_skill": enable_q,
                "enable_key_exchange": False,
            },
        }

    # Survival-critical case: ONLY chip_q(0) -> battle(1) -> battle(0) survives!
    rs_res = solve_challenge_macro_with_rust(_make_shrink_prob(hero_hp=1200, hero_max_hp=2000, enable_q=True))
    assert rs_res["victory"] is True and rs_res["rust_replay_valid"] is True
    acts = rs_res["actions"]
    chip_idxs = [i for i, a in enumerate(acts) if a.get("kind") == "chip_q" and a.get("eid") == 0]
    shrink_idxs = [i for i, a in enumerate(acts) if a.get("kind") in ("battle", "battle_q") and a.get("eid") == 1]
    boss_idxs = [i for i, a in enumerate(acts) if a.get("kind") in ("battle", "battle_q") and a.get("eid") == 0]
    assert chip_idxs and shrink_idxs and boss_idxs, f"Expected chip_q(0) -> battle(1) -> battle(0), got {acts}"
    assert chip_idxs[0] < shrink_idxs[0] < boss_idxs[0], f"chip_q(0) must precede eff_max_hp shrink: {acts}"
    assert rs_res["remaining_hp"] == 225, f"Expected exact 225 HP (1200+75-250-800), got {rs_res['remaining_hp']}"

    # Without Q-chip, the same scenario is unwinnable
    rs_no_q = solve_challenge_macro_with_rust(_make_shrink_prob(hero_hp=1200, hero_max_hp=2000, enable_q=False))
    assert rs_no_q["victory"] is False

    # Survivable comparison (hp=2600, max_hp=5000): pre-shrink chip_q (1625 HP) strictly beats unchipped (270 HP)
    rs_hi_chip = solve_challenge_macro_with_rust(_make_shrink_prob(hero_hp=2600, hero_max_hp=5000, enable_q=True))
    rs_hi_unchip = solve_challenge_macro_with_rust(_make_shrink_prob(hero_hp=2600, hero_max_hp=5000, enable_q=False))
    assert rs_hi_chip["victory"] is True and rs_hi_chip["rust_replay_valid"] is True
    assert rs_hi_unchip["victory"] is True and rs_hi_unchip["rust_replay_valid"] is True
    hi_acts = rs_hi_chip["actions"]
    hi_chip = [i for i, a in enumerate(hi_acts) if a.get("kind") == "chip_q" and a.get("eid") == 0]
    hi_shrink = [i for i, a in enumerate(hi_acts) if a.get("kind") in ("battle", "battle_q") and a.get("eid") == 1]
    assert hi_chip and hi_shrink and hi_chip[0] < hi_shrink[0], f"Expected pre-shrink chip_q in hi-HP case: {hi_acts}"
    assert rs_hi_chip["remaining_hp"] == 1625
    assert rs_hi_unchip["remaining_hp"] == 270
    assert rs_hi_chip["remaining_hp"] > rs_hi_unchip["remaining_hp"]


# ---------------------------------------------------------------------------
# 13. Iteration 2 Regression: Rust i32/u16 overflow saturation & validate() hardening
# ---------------------------------------------------------------------------


def test_t5_rust_macro_overflow_saturation_and_validate_hardening():
    from scarlet.rust_bridge import solve_challenge_macro_with_rust

    def _base_world() -> dict:
        return {
            "map_id": "T5_Validate",
            "num_comps": 1,
            "num_monsters": 0,
            "num_doors": 0,
            "num_events": 0,
            "start_node": 0,
            "exp_monsters_total": 0,
            "seeds_total": 0,
            "required_boss_eids": [],
            "rooms": [{"room_idx": 0, "room_id": "R0", "monster_eids": [], "gem_cons_eids": [], "allied_atk_bonus": 0.0, "initial_remnant_kills": 0, "has_crystal_res_monster": False}],
            "comps": [{"room_idx": 0, "adj_blockers": [], "free_events": [], "static_teleports": [], "dynamic_teleports": []}],
            "monsters": [],
            "doors": [],
            "blocker_topo": [],
            "non_blockers": [],
            "npc_nodes": [],
            "key_exchange": {"allows_arbitrary_exchange": False, "rules": []},
            "phase3_boss_rules": [],
            "initial_hero": {
                "level": 1,
                "hp": 1000,
                "max_hp": 1000,
                "hp_pool": 0,
                "has_blood_pool": True,
                "mp": 6,
                "max_mp": 10,
                "blood_point": 0,
                "soul_water_level": 1,
                "soul_solvent_count": 0,
                "mana_core_refills": 0,
                "atk": 50,
                "def": 10,
                "mdef": 0,
                "spd": 10,
                "hp_get_mult": 1.0,
                "enemy_atk_debuff_ratio": 0.0,
                "has_blood_slash": False,
                "keys": [0, 0, 0, 0],
            },
            "config": {"beam_width": 4, "max_steps": 5, "time_budget_ms": 500},
        }

    # (a) total_keys must NOT overflow i32
    p_keys = _base_world()
    p_keys["initial_hero"]["keys"] = [2_147_483_647, 10, 0, 0]
    r_keys = solve_challenge_macro_with_rust(p_keys)
    assert r_keys["rust_replay_valid"] is True
    assert r_keys["total_remaining_keys"] == 2_147_483_657

    # (b) hp_pool overflow must saturate to i32::MAX (never wrap negative!)
    p_pool = _base_world()
    p_pool["num_events"] = 2
    p_pool["seeds_total"] = 1
    p_pool["comps"][0]["free_events"] = [0, 1]
    p_pool["non_blockers"] = [
        {"kind": "consumable", "eid": 0, "room_idx": 0, "pos": [0, 1], "ctype": "HP", "value": 100},
        {"kind": "item", "eid": 1, "room_idx": 0, "pos": [0, 2], "item_id": 74, "count": 1},
    ]
    p_pool["initial_hero"]["hp_pool"] = 2_147_483_640
    r_pool = solve_challenge_macro_with_rust(p_pool)
    assert r_pool["rust_replay_valid"] is True and r_pool["victory"] is True
    assert r_pool["hp_pool"] == 2_147_483_647

    # (c) seeds_collected count=70000 must saturate to u16::MAX (65535), never wrap mod 65536 (4464)
    p_seed = _base_world()
    p_seed["num_events"] = 1
    p_seed["seeds_total"] = 1
    p_seed["comps"][0]["free_events"] = [0]
    p_seed["non_blockers"] = [{"kind": "item", "eid": 0, "room_idx": 0, "pos": [0, 1], "item_id": 74, "count": 70000}]
    r_seed = solve_challenge_macro_with_rust(p_seed)
    assert r_seed["rust_replay_valid"] is True and r_seed["victory"] is True
    assert r_seed["seeds_collected"] == 65535

    # (d) Invalid initial_hero fields MUST raise ValueError in MacroWorld::validate()
    bad_hero_patches = [
        {"max_hp": 0},
        {"hp_pool": -100},
        {"mp": -5},
        {"max_mp": -1},
        {"blood_point": -3},
        {"soul_solvent_count": -1},
        {"mana_core_refills": -1},
        {"hp_get_mult": float("nan")},
        {"hp_get_mult": -0.5},
        {"enemy_atk_debuff_ratio": float("nan")},
    ]
    for patch in bad_hero_patches:
        p_bad = _base_world()
        p_bad["initial_hero"].update(patch)
        with pytest.raises(ValueError):
            solve_challenge_macro_with_rust(p_bad)

    # (e) Negative consumable value MUST raise ValueError
    p_neg_c = _base_world()
    p_neg_c["num_events"] = 1
    p_neg_c["comps"][0]["free_events"] = [0]
    p_neg_c["non_blockers"] = [{"kind": "consumable", "eid": 0, "room_idx": 0, "pos": [0, 1], "ctype": "HPMAX", "value": -2000}]
    with pytest.raises(ValueError):
        solve_challenge_macro_with_rust(p_neg_c)


# ---------------------------------------------------------------------------
# 14. Iteration 2 Regression: 魔核之心 multi-cast battle_q (q_casts >= 2 from mp=2)
# ---------------------------------------------------------------------------


def test_t5_mana_core_multi_cast_battle_q_parity(scarlet_db):
    from scarlet.challenge_solver import (
        _apply_py_action,
        _initial_py_state,
        compile_challenge_world,
    )
    from scarlet.rust_bridge import solve_challenge_macro_with_rust

    w1 = compile_challenge_world("C1_Relic", db=scarlet_db, use_cache=False)
    st0 = _initial_py_state(w1)
    st1, err = _apply_py_action(w1, st0, {"kind": "collect_free"}, fill_ratio=1.0)
    assert err is None and st1 is not None

    # Hero with mp=2, max_mp=10, mana_core_refills=1, atk=12 (1 Q does ~19 dmg < slime HP, 2 Q + melee kills)
    st_mc = replace(
        st1,
        hero=replace(st1.hero, mp=2, max_mp=10, atk=12, hp=1000, max_hp=1000, has_blood_slash=True),
        mana_core_refills=1,
    )
    _, front_mons, _, _, _ = w1.reachable_frontier(st_mc.cleared_blockers)
    eid = front_mons[0]

    # Sequential: chip_q -> chip_q -> battle
    s_c1, err1 = _apply_py_action(w1, st_mc, {"kind": "chip_q", "eid": eid}, fill_ratio=1.0, strict_verify=True)
    assert err1 is None and s_c1 is not None
    assert s_c1.hero.mp == 8 and s_c1.mana_core_refills == 0
    s_c2, err2 = _apply_py_action(w1, s_c1, {"kind": "chip_q", "eid": eid}, fill_ratio=1.0, strict_verify=True)
    assert err2 is None and s_c2 is not None
    if (s_c2.cleared_blockers & (1 << eid)) == 0:
        s_seq, err3 = _apply_py_action(w1, s_c2, {"kind": "battle", "eid": eid}, fill_ratio=1.0, strict_verify=True)
        assert err3 is None and s_seq is not None
    else:
        s_seq = s_c2

    # Combined battle_q(q_casts=2) must succeed and match sequential 100%!
    s_bq2, err_bq2 = _apply_py_action(
        w1, st_mc, {"kind": "battle_q", "eid": eid, "q_casts": 2}, fill_ratio=1.0, strict_verify=True
    )
    assert err_bq2 is None and s_bq2 is not None, f"battle_q(q_casts=2) with 魔核之心 failed: {err_bq2}"
    assert s_bq2.hero.hp == s_seq.hero.hp
    assert s_bq2.hero.hp_pool == s_seq.hero.hp_pool
    assert s_bq2.hero.mp == s_seq.hero.mp == 7
    assert s_bq2.mana_core_refills == s_seq.mana_core_refills == 0

    # Rust solver parity on micro-world requiring single-step battle_q(q_casts=2) from mp=2 + mana_core_refills=1
    micro = {
        "map_id": "T5_ManaCoreQ2",
        "num_comps": 1,
        "num_monsters": 1,
        "num_doors": 0,
        "num_events": 1,
        "start_node": 0,
        "exp_monsters_total": 1,
        "seeds_total": 0,
        "required_boss_eids": [0],
        "rooms": [
            {
                "room_idx": 0,
                "room_id": "R0",
                "monster_eids": [0],
                "gem_cons_eids": [],
                "allied_atk_bonus": 0.0,
                "initial_remnant_kills": 0,
                "has_crystal_res_monster": False,
            }
        ],
        "comps": [
            {
                "room_idx": 0,
                "adj_blockers": [0],
                "free_events": [],
                "static_teleports": [],
                "dynamic_teleports": [],
            }
        ],
        "monsters": [
            {
                "eid": 0,
                "room_idx": 0,
                "pos": [1, 1],
                "name": "HighDefTarget",
                "hp": 100,
                "attack": 10,
                "defense": 100,
                "speed": 5,
                "mp": 0,
                "phys_res": 0.0,
                "mag_res": 0.0,
                "traits": [],
                "skills": {},
                "exp": 10,
                "gold": 0,
                "is_exp_monster": True,
                "is_boss": True,
                "is_remnant": False,
                "is_ice": False,
                "is_construct": False,
                "is_water": False,
                "is_commander": False,
                "aura_max_hp_bonus": 0.0,
                "aura_atk_bonus": 0.0,
            }
        ],
        "doors": [],
        "blocker_topo": [{"room_idx": 0, "adj_comps": [0], "adj_blockers": [], "static_teleports": [], "dynamic_teleports": []}],
        "non_blockers": [],
        "npc_nodes": [],
        "key_exchange": {"allows_arbitrary_exchange": False, "rules": []},
        "phase3_boss_rules": [],
        "initial_hero": {
            "level": 1,
            "hp": 500,
            "max_hp": 500,
            "hp_pool": 0,
            "has_blood_pool": False,
            "mp": 2,
            "max_mp": 10,
            "blood_point": 0,
            "soul_water_level": 1,
            "soul_solvent_count": 0,
            "mana_core_refills": 1,
            "atk": 40,
            "def": 0,
            "mdef": 0,
            "spd": 10,
            "has_blood_slash": True,
            "keys": [0, 0, 0, 0],
        },
        "config": {"beam_width": 8, "max_steps": 1, "time_budget_ms": 1000, "enable_q_skill": True},
    }
    rs_mc = solve_challenge_macro_with_rust(micro)
    assert rs_mc["victory"] is True
    assert rs_mc["rust_replay_valid"] is True
    assert any(
        a.get("kind") == "battle_q" and a.get("q_casts") == 2 and a.get("eid") == 0
        for a in rs_mc["actions"]
    ), f"Expected single-step battle_q(q_casts=2) via mana_core_refills, got {rs_mc['actions']}"
    assert rs_mc["remaining_hp"] == 500


# ---------------------------------------------------------------------------
# 15. Iteration 2 Regression: simulate_cradle_battle_with_rust fractional aura HP
# ---------------------------------------------------------------------------


def test_t5_cradle_rust_fractional_aura_hp_4way_parity():
    from scarlet.cradle_rules import simulate_cradle_battle
    from scarlet.rust_bridge import (
        simulate_cradle_battle_with_rust,
        simulate_universal_combat_with_rust,
    )
    from scarlet.universal_rules import simulate_universal_battle

    # Real C1_Relic Relic_06 幻惑魂影 stats: base_hp=225, aura_max_hp_bonus=0.5 -> eff_max_hp=337.5
    enemy_plain = {"hp": 225, "attack": 100, "defense": 0, "speed": 10, "traits": []}
    py_c = simulate_cradle_battle(
        hero_atk=337, hero_def=10, hero_shield=0, hero_speed=10, enemy=enemy_plain, aura_max_hp_bonus=0.5
    )
    rs_c = simulate_cradle_battle_with_rust(
        hero_atk=337, hero_def=10, hero_shield=0, hero_speed=10, enemy=enemy_plain, aura_max_hp_bonus=0.5
    )
    py_u = simulate_universal_battle(
        hero_atk=337, hero_def=10, hero_shield=0, hero_speed=10, enemy=enemy_plain, aura_max_hp_bonus=0.5
    )
    rs_u = simulate_universal_combat_with_rust(
        {
            "hero": {"atk": 337, "def": 10, "mdef": 0, "spd": 10},
            "enemy": enemy_plain,
            "context": {"aura_max_hp_bonus": 0.5},
        }
    )["loss"]
    assert py_c == rs_c == py_u == rs_u == 90

    # With 虚张声势 (must remain active when undamaged at 337.5 HP, never turned off by int truncation to 337)
    enemy_swag = {
        "hp": 225,
        "attack": 100,
        "defense": 0,
        "speed": 10,
        "traits": ["虚张声势"],
        "swagger_ratio": 0.30,
    }
    py_cs = simulate_cradle_battle(
        hero_atk=100, hero_def=70, hero_shield=0, hero_speed=10, enemy=enemy_swag, aura_max_hp_bonus=0.5
    )
    rs_cs = simulate_cradle_battle_with_rust(
        hero_atk=100, hero_def=70, hero_shield=0, hero_speed=10, enemy=enemy_swag, aura_max_hp_bonus=0.5
    )
    py_us = simulate_universal_battle(
        hero_atk=100, hero_def=70, hero_shield=0, hero_speed=10, enemy=enemy_swag, aura_max_hp_bonus=0.5
    )
    rs_us = simulate_universal_combat_with_rust(
        {
            "hero": {"atk": 100, "def": 70, "mdef": 0, "spd": 10},
            "enemy": {**enemy_swag, "skills": {"虚张声势": "30"}},
            "context": {"aura_max_hp_bonus": 0.5},
        }
    )["loss"]
    assert py_cs == rs_cs == py_us == rs_us == 180


# ---------------------------------------------------------------------------
# 16. Iteration 2 Regression: compute_q_blood_slash_values 'defense' key & Rust FFI bool/NaN
# ---------------------------------------------------------------------------


def test_t5_q_blood_slash_defense_key_and_rust_ffi_bool_nan_guards(scarlet_db):
    from scarlet.rust_bridge import simulate_universal_combat_with_rust
    from scarlet.universal_rules import compute_hero_effective_stats, compute_q_blood_slash_values

    base_hero = compute_hero_effective_stats(make_challenge_snapshot(scarlet_db, "C1_Relic"), scarlet_db)
    hero = replace(
        base_hero,
        level=1,
        hp=1000,
        max_hp=1000,
        mp=10,
        max_mp=10,
        atk=100,
        defense=0,
        mdef=0,
        spd=10,
        phys_dmg_mult=1.0,
        skill_dmg_mult=1.0,
        skill_heal_mult=1.0,
        phys_pen=0.0,
        weiya_hp_threshold=0.50,
    )
    for trait_name, skill_val in (("盾牌格挡", "3/25"), ("圣盾格挡", "20/10")):
        enemy = {
            "hp": 1000,
            "attack": 50,
            "defense": 200,
            "speed": 10,
            "traits": [trait_name],
            "skills": {trait_name: skill_val},
        }
        py_qd, py_qh = compute_q_blood_slash_values(hero, enemy)
        rs_out = simulate_universal_combat_with_rust(
            {
                "hero": {"hp": 1000, "max_hp": 1000, "atk": 100, "def": 0, "mdef": 0, "spd": 10},
                "enemy": enemy,
                "context": {},
                "compute_q_blood_slash": True,
            }
        )
        assert (py_qd, py_qh) == (rs_out["q_damage"], rs_out["q_heal"]), (
            f"Q mismatch for {trait_name} with 'defense' key: py={(py_qd, py_qh)}, rs={(rs_out['q_damage'], rs_out['q_heal'])}"
        )
    # Verify exact expected value for 盾牌格挡 (1.65*100 + 5 = 170; - (3 + 200*0.25 = 53) = 117... wait: check hero hp=1000)
    enemy_sb = {"hp": 1000, "attack": 50, "defense": 200, "speed": 10, "traits": ["盾牌格挡"], "skills": {"盾牌格挡": "3/25"}}
    py_qd_sb, _ = compute_q_blood_slash_values(hero, enemy_sb)
    assert py_qd_sb == 117  # 170 - (3 + 50) = 117 (NOT 167!)

    # Rust FFI must reject NaN/Inf float fields with ValueError (never return i64::MAX!)
    for bad_f in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError):
            simulate_universal_combat_with_rust(
                {
                    "hero": {"atk": 100, "def": 0, "mdef": 0, "spd": 10},
                    "enemy": {"hp": 100, "atk": 50, "def": 0, "spd": 10},
                    "context": {"aura_max_hp_bonus": bad_f},
                }
            )
        with pytest.raises(ValueError):
            simulate_universal_combat_with_rust(
                {
                    "hero": {"atk": 100, "def": 0, "mdef": 0, "spd": 10, "phys_res": bad_f},
                    "enemy": {"hp": 100, "atk": 50, "def": 0, "spd": 10},
                    "context": {},
                }
            )

    # Rust FFI must NOT coerce PyBool into int/float (atk=True must NOT become atk=1)
    bool_res = simulate_universal_combat_with_rust(
        {
            "hero": {"atk": True, "def": False, "mdef": 0, "spd": 10},
            "enemy": {"hp": 100, "atk": 10, "def": 0, "spd": 10},
            "context": {"aura_max_hp_bonus": True},
        }
    )
    assert bool_res["loss"] is None, f"PyBool atk=True was coerced to numeric: {bool_res}"


# ---------------------------------------------------------------------------
# 17. Iteration 2 Regression: companion /context/* malformed JSON types never poison tracker
# ---------------------------------------------------------------------------


def test_t5_companion_context_malformed_field_types_no_poisoning(tmp_path: Path):
    from scarlet.companion import make_scarlet_server

    save_dir = tmp_path / "userdata"
    save_dir.mkdir(parents=True, exist_ok=True)
    save_dict = make_save_dict(
        room_id="Relic_00",
        pos=(12, 13),
        challenge_mode=True,
        mission_id=5,
        hp=1100,
        max_hp=1100,
    )
    write_encrypted_save(save_dir / "autoSave1.save", save_dict, passphrase=SYNTHETIC_SAVE_PASSPHRASE)

    server = make_scarlet_server(
        host="127.0.0.1",
        port=0,
        userdata_dir=str(save_dir),
        save_passphrase=SYNTHETIC_SAVE_PASSPHRASE,
        use_user_config=False,
    )
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{port}"
    try:
        # Bad process payloads MUST return HTTP 400 and NEVER poison /health, /context, /plan
        for bad_proc in (
            {"running": True, "pid": 42, "image_name": 123},
            {"running": True, "pid": "not_int", "image_name": "ChronicleOfScarlet.exe"},
            {"running": True, "pid": True, "image_name": "ChronicleOfScarlet.exe"},
            {"running": "yes", "pid": 42},
        ):
            code, resp = http_json_request(f"{base}/api/scarlet/context/process", method="POST", payload=bad_proc)
            assert code == 400 and isinstance(resp, dict) and "error" in resp

        for ep in ("/health", "/api/scarlet/context", "/api/scarlet/plan"):
            c, _ = http_json_request(f"{base}{ep}", method="GET")
            assert c == 200, f"{ep} poisoned after bad /context/process: status={c}"

        # Set valid process, then send unhashable/invalid frame & log payloads
        c_ok, _ = http_json_request(
            f"{base}/api/scarlet/context/process",
            method="POST",
            payload={
                "running": True,
                "pid": 1001,
                "image_name": "ChronicleOfScarlet.exe",
                "session_token": "tok1",
                "window_matched": True,
                "foreground": True,
            },
        )
        assert c_ok == 200

        for bad_frame in (
            {"verification_source": ["bad_unhashable"]},
            {"exploration_hud": True, "verification_source": "visible_game_ui", "verified_activity": ["bad"]},
            {"exploration_hud": "yes"},
            {"verified_mission_id": True},
        ):
            c_f, r_f = http_json_request(f"{base}/api/scarlet/context/frame", method="POST", payload=bad_frame)
            assert c_f == 400 and isinstance(r_f, dict) and "error" in r_f

        c_log, r_log = http_json_request(f"{base}/api/scarlet/context/log", method="POST", payload={"line": ["bad"]})
        assert c_log == 400 and isinstance(r_log, dict) and "error" in r_log

        for ep in ("/health", "/api/scarlet/context", "/api/scarlet/plan"):
            c, _ = http_json_request(f"{base}{ep}", method="GET")
            assert c == 200, f"{ep} poisoned after bad /context/frame: status={c}"
    finally:
        server.shutdown()
        server.server_close()
        t.join(timeout=5.0)


# ---------------------------------------------------------------------------
# 18. Iteration 2 Regression: route_advisor.py battle_q over-MP sequential clamp
# ---------------------------------------------------------------------------


def test_t5_route_advisor_battle_q_over_mp_no_phantom_gain(scarlet_db):
    from scarlet.live_save import align_snapshot_to_database
    from scarlet.route_advisor import ResidualRouteEnv, SimAction

    c1_snap = make_challenge_snapshot(scarlet_db, "C1_Relic")
    c1_res = align_snapshot_to_database(c1_snap, scarlet_db)
    c1_level = scarlet_db.load_level(c1_res.level_file)
    env = ResidualRouteEnv(c1_res, scarlet_db, c1_level, backend="python")
    _, front_mons, _, _ = env.reachable_frontier(0)
    assert front_mons
    target_eid = front_mons[0]
    # Mutate frontier monster in-place (on fresh env) to tanky target so Q×3 does not kill without melee
    env.events[target_eid].raw["hp"] = 2000
    env.events[target_eid].raw["atk"] = 40
    env.events[target_eid].raw["def"] = 5
    env.events[target_eid].raw["spd"] = 5
    env.events[target_eid].raw["skills"] = {}
    env.events[target_eid].raw["raw_skills"] = {}

    for start_mp, expected_mp in ((16, 10), (18, 12)):
        st = replace(
            env.initial_state,
            hero=replace(
                env.initial_state.hero,
                hp=50_000,
                max_hp=50_000,
                mp=start_mp,
                max_mp=10,
                atk=20,
                defense=5,
                spd=5,
                has_blood_slash=True,
            ),
        )
        res = env.apply_action(st, SimAction(kind="battle_q", target_eid=target_eid))
        assert res is not None
        nxt, _ = res
        assert nxt.hero.mp == expected_mp, (
            f"Over-MP battle_q from {start_mp}/10 gave {nxt.hero.mp}, expected {expected_mp} (no phantom +1 MP)"
        )


# ---------------------------------------------------------------------------
# 19. Iteration 2 Regression: story_planner Stage-4 accessory filter & tied branch weapon tie-break
# ---------------------------------------------------------------------------


def test_t5_story_planner_stage4_unlocked_accessories_and_tied_branch_legendary(scarlet_db):
    from scarlet.story_planner import plan_story_loadout_and_points

    lv10 = scarlet_db.get_codex("levels")["entries"]["10"]

    def _unarmed_story_snap(gold: int, formulas: list[int]):
        s = make_story_snapshot(
            scarlet_db,
            "M09_Temple",
            level=10,
            gold=gold,
            weapon="",
            accessories=[],
            equip_pool=[],
            formulas=formulas,
            talent_point=0,
            atk=int(lv10["atkmax"]),
            defense=int(lv10["defmax"]),
            mdef=int(lv10["mdefmax"]),
            spd=int(lv10["spdmax"]),
            hp=int(lv10["maxhpmax"]),
            max_hp=int(lv10["maxhpmax"]),
        )
        return replace(
            s,
            equip={"weapon": None, "jewery_1": None, "jewery_2": None, "jewery_3": None, "jewery_4": None},
        )

    # (a) Stage-4 accessory pool MUST filter by acq.feasible before slicing so unlocked accessories are never starved
    plan_e70 = plan_story_loadout_and_points(_unarmed_story_snap(5000, [20]), "M09_Temple", scarlet_db)
    rec_ids_e70 = [a["equip_id"] for a in plan_e70.recommended_accessories]
    assert 70 in rec_ids_e70, f"Unlocked E70 嗜血魔石 was starved out of Stage-4 pool: {rec_ids_e70}"

    # Multiple unlocked early formulas (7..12, 20) should recommend >1 accessory (not drop to 1)
    plan_multi = plan_story_loadout_and_points(
        _unarmed_story_snap(2000, [7, 8, 9, 10, 11, 12, 20]), "M09_Temple", scarlet_db
    )
    rec_ids_multi = [a["equip_id"] for a in plan_multi.recommended_accessories]
    assert len(rec_ids_multi) >= 3 and 70 in rec_ids_multi, (
        f"Expected >=3 unlocked accessories including E70, got {rec_ids_multi}"
    )

    # Craft -> recast unlocked accessory chain (F96 + F112 -> E101, 7000G) must be feasible via _EconomyGraph
    # and never evicted by locked codex entries when checking Stage-4 feasibility
    from collections import Counter
    from scarlet.story_planner import _EconomyGraph

    econ_chain = _EconomyGraph(scarlet_db, {96, 112})
    acq_101 = econ_chain.plan_loadout_acquisition([101], Counter(), Counter())
    assert acq_101.feasible and acq_101.gold_cost == 7000
    assert [st["action"] for st in acq_101.steps] == ["craft_new", "recast_reforge"]
    plan_chain = plan_story_loadout_and_points(_unarmed_story_snap(12000, [96, 112, 20]), "M09_Temple", scarlet_db)
    rec_ids_chain = [a["equip_id"] for a in plan_chain.recommended_accessories]
    assert {100, 70}.issubset(set(rec_ids_chain)), (
        f"Unlocked E100 + E70 starved when paired with F96+F112: {rec_ids_chain}"
    )

    # (b) Tied branch talent points (exact tie >=42 in (1,1) and (1,2)) + equipped legendary E23 (branch (1,2)) + 15 TP
    from scarlet.story_planner import _talent_points_spent_in_branch

    talents_codex = scarlet_db.get_codex("talents")["entries"]
    tied_talents: dict[str, int] = {}
    for target_branch in ((1, 1), (1, 2)):
        pts = 0
        for tid_s, t in sorted(talents_codex.items(), key=lambda kv: (int(kv[1].get("talentLevel", 0)), int(kv[0]))):
            tid = int(tid_s)
            if tid <= 1 or not isinstance(t, dict):
                continue
            if (int(t.get("talentFatherTree", 0)), int(t.get("talentSonTree", 0))) != target_branch:
                continue
            tier = int(t.get("talentLevel", 1))
            if tier >= 5:
                continue
            if pts + 3 * tier <= 42:
                tied_talents[tid_s] = 2
                pts += 3 * tier
            elif pts + tier <= 42:
                tied_talents[tid_s] = 1
                pts += tier
            if pts == 42:
                break
        assert pts == 42
    tied_int = {int(k): v for k, v in tied_talents.items()}
    assert _talent_points_spent_in_branch(tied_int, (1, 1), talents_codex) == 42
    assert _talent_points_spent_in_branch(tied_int, (1, 2), talents_codex) == 42

    for target_map in ("M09_Temple", "M37_Trials6"):
        snap_tied = make_story_snapshot(
            scarlet_db,
            target_map,
            level=25,
            gold=0,
            weapon="23",  # E23 创生/毁灭, branch (1,2), requires Awakening 24
            accessories=[],
            equip_pool=[23],
            formulas=[],
            talents=tied_talents,
            talent_point=15,
            max_talent_point=99,
        )
        plan_tied = plan_story_loadout_and_points(snap_tied, target_map, scarlet_db)
        alloc_ids = {int(a["talent_id"]) for a in plan_tied.talent_allocations}
        assert 24 in alloc_ids, f"{target_map}: expected Awakening 24 on tied branch with E23, got {alloc_ids}"
        assert plan_tied.recommended_weapon.get("equip_id") == 23, (
            f"{target_map}: expected equipped legendary E23 retained, got {plan_tied.recommended_weapon}"
        )


# ---------------------------------------------------------------------------
# 20. Iteration 3 Regression: Stage-4 owned accessories must never starve crafts/upgrades
# ---------------------------------------------------------------------------


def test_t5_story_planner_stage4_owned_accessories_never_starve_crafts(scarlet_db):
    from scarlet.story_planner import plan_story_loadout_and_points

    # (a) M09_Temple Lv10 with 18 weak owned accessories (excluding E70) + F20 unlocked -> still recommends E70 嗜血魔石
    weak_no_70 = [eid for eid in range(56, 80) if eid != 70][:18]
    plan_m09 = plan_story_loadout_and_points(
        {
            "level": 10,
            "gold": 20_000,
            "equip": {},
            "equip_pool": weak_no_70,
            "formulas": [20],
            "talent_point": 0,
        },
        "M09_Temple",
        scarlet_db,
    )
    m09_rec_ids = [a["equip_id"] for a in plan_m09.recommended_accessories]
    assert 70 in m09_rec_ids, f"E70 嗜血魔石 was starved by 18 weak owned accessories: {m09_rec_ids}"
    e70_entry = next(a for a in plan_m09.recommended_accessories if a["equip_id"] == 70)
    assert e70_entry["source"] == "craft_new"

    # (b) M21_Clocktower Lv15 with 20 weak owned Tier-1/2 accessories must NOT regress vs. owning 0 weak accessories
    f_codex = scarlet_db.get_codex("formulas")["formulas"]
    all_formulas = sorted(int(k) for k in f_codex.keys())
    lv15 = scarlet_db.get_codex("levels")["entries"]["15"]
    weak_accs_20 = list(range(56, 76))

    snap_no_weak = make_story_snapshot(
        scarlet_db,
        "M21_Clocktower",
        level=15,
        gold=50_000,
        weapon="10",
        accessories=[],
        equip_pool=[10],
        formulas=all_formulas,
        talents={"8": 2},
        talent_point=0,
        atk=int(lv15["atkmax"]),
        defense=int(lv15["defmax"]),
        mdef=int(lv15["mdefmax"]),
        spd=int(lv15["spdmax"]),
        hp=int(lv15["maxhpmax"]),
        max_hp=int(lv15["maxhpmax"]),
    )
    snap_with_20 = make_story_snapshot(
        scarlet_db,
        "M21_Clocktower",
        level=15,
        gold=50_000,
        weapon="10",
        accessories=[],
        equip_pool=[10] + weak_accs_20,
        formulas=all_formulas,
        talents={"8": 2},
        talent_point=0,
        atk=int(lv15["atkmax"]),
        defense=int(lv15["defmax"]),
        mdef=int(lv15["mdefmax"]),
        spd=int(lv15["spdmax"]),
        hp=int(lv15["maxhpmax"]),
        max_hp=int(lv15["maxhpmax"]),
    )
    plan_no_weak = plan_story_loadout_and_points(snap_no_weak, "M21_Clocktower", scarlet_db)
    plan_with_20 = plan_story_loadout_and_points(snap_with_20, "M21_Clocktower", scarlet_db)

    assert plan_with_20.projected_hp_saved >= plan_no_weak.projected_hp_saved, (
        f"Owning 20 extra accessories regressed HP saved: "
        f"{plan_with_20.projected_hp_saved} < {plan_no_weak.projected_hp_saved}"
    )
    assert plan_with_20.projected_hp_saved >= 2_628_127, (
        f"M21_Clocktower with 20 weak owned accessories underperformed: {plan_with_20.projected_hp_saved}"
    )
    non_owned_recs = [
        a for a in plan_with_20.recommended_accessories if a.get("source") in ("craft_new", "upgrade_craft", "recast_reforge")
    ]
    assert len(non_owned_recs) >= 1, (
        f"Expected crafted/upgraded Tier-3/4 accessories, got only owned: {plan_with_20.recommended_accessories}"
    )


# ---------------------------------------------------------------------------
# 21. Iteration 3 Regression: /api/scarlet/auto_step rejects invalid objective before tracker mutation
# ---------------------------------------------------------------------------


def test_t5_companion_auto_step_invalid_objective_never_mutates_tracker():
    from scarlet.companion import build_toy_reference_world, make_scarlet_server
    from scarlet.rules import ToyReferenceRuleSet

    server = make_scarlet_server(
        world=build_toy_reference_world(),
        ruleset=ToyReferenceRuleSet(),
        host="127.0.0.1",
        port=0,
        use_user_config=False,
    )
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{port}"
    try:
        # Register valid foreground game process
        c_proc, _ = http_json_request(
            f"{base}/api/scarlet/context/process",
            method="POST",
            payload={
                "running": True,
                "pid": 2027,
                "image_name": "ChronicleOfScarlet.exe",
                "session_token": "tok_auto",
                "window_matched": True,
                "foreground": True,
            },
        )
        assert c_proc == 200

        # Before auto_step: solver gate MUST be closed
        c_before, plan_before = http_json_request(f"{base}/api/scarlet/plan", method="GET")
        assert c_before == 200
        assert plan_before["status"] == "BLOCKED_BY_CONTEXT"
        assert plan_before["context"]["solver_allowed"] is False

        # Send auto_step with valid frame cues BUT bogus objective -> HTTP 400 and ZERO tracker mutation
        c_bad, resp_bad = http_json_request(
            f"{base}/api/scarlet/auto_step",
            method="POST",
            payload={
                "exploration_hud": True,
                "verification_source": "visible_game_ui",
                "verified_activity": "TOWER_SOLVING",
                "verified_region_id": "poisoned_region",
                "objective": "BOGUS_OBJECTIVE",
            },
        )
        assert c_bad == 400 and isinstance(resp_bad, dict) and "error" in resp_bad

        # Immediately verify GET /api/scarlet/plan is STILL blocked and unpoisoned
        c_after, plan_after = http_json_request(f"{base}/api/scarlet/plan", method="GET")
        assert c_after == 200
        assert plan_after["status"] == "BLOCKED_BY_CONTEXT", f"Tracker was mutated by 400 auto_step: {plan_after}"
        assert plan_after["context"]["solver_allowed"] is False
        assert plan_after["context"].get("current_region_id") != "poisoned_region"

        # Sanity check: valid objective opens gate and solves cleanly
        c_ok, resp_ok = http_json_request(
            f"{base}/api/scarlet/auto_step",
            method="POST",
            payload={
                "exploration_hud": True,
                "verification_source": "visible_game_ui",
                "verified_activity": "TOWER_SOLVING",
                "verified_region_id": "original_labyrinth",
                "objective": "min_steps_then_hp",
            },
        )
        assert c_ok == 200
        assert resp_ok["status"] == "OPTIMAL"
        assert resp_ok["context"]["solver_allowed"] is True
    finally:
        server.shutdown()
        server.server_close()
        t.join(timeout=5.0)


# ---------------------------------------------------------------------------
# 22. Iteration 3 Regression: /api/scarlet/settings & /api/scarlet/window strict type validation
# ---------------------------------------------------------------------------


def test_t5_companion_settings_and_window_strict_type_validation(tmp_path: Path):
    from scarlet.companion import make_scarlet_server

    save_dir = tmp_path / "userdata"
    save_dir.mkdir(parents=True, exist_ok=True)
    save_dict = make_save_dict(
        room_id="Relic_01",
        pos=(12, 11),
        challenge_mode=True,
        mission_id=5,
        hp=1100,
        max_hp=1100,
    )
    write_encrypted_save(save_dir / "autoSave1.save", save_dict, passphrase=SYNTHETIC_SAVE_PASSPHRASE)
    cfg_path = tmp_path / "user_config.json"

    class _SpyWindowCtrl:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []
            self.topmost = True
            self.dock_side = "right"

        def get_state(self) -> dict[str, Any]:
            return {"topmost": self.topmost, "dock_side": self.dock_side, "attached": True}

        def update(self, *, topmost=None, dock_side=None, dock_now=False) -> dict[str, Any]:
            self.calls.append({"topmost": topmost, "dock_side": dock_side, "dock_now": dock_now})
            if topmost is not None:
                self.topmost = topmost
            if dock_side is not None:
                self.dock_side = dock_side
            return self.get_state()

    ctrl = _SpyWindowCtrl()
    server = make_scarlet_server(
        host="127.0.0.1",
        port=0,
        userdata_dir=str(save_dir),
        save_passphrase=SYNTHETIC_SAVE_PASSPHRASE,
        config_path=cfg_path,
        use_user_config=True,
        window_controller=ctrl,
    )
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{port}"
    try:
        # Malformed /api/scarlet/settings payloads MUST return HTTP 400, preserve passphrase, and NEVER write config.json
        bad_settings_payloads = (
            {"clear_passphrase": "false", "remember": "false"},
            {"clear_passphrase": False, "remember": "false"},
            {"save_passphrase": ["not", "a", "string"], "remember": False},
            {"save_passphrase": 123},
            {"userdata_dir": 123},
            {"userdata_dir": ["bad", "dir"]},
        )
        for bad in bad_settings_payloads:
            code, resp = http_json_request(f"{base}/api/scarlet/settings", method="POST", payload=bad)
            assert code == 400, f"Expected 400 for settings payload {bad!r}, got {code}: {resp}"
            assert isinstance(resp, dict) and "error" in resp
            assert not cfg_path.exists(), f"Config file written on rejected settings payload {bad!r}"

        # Original passphrase MUST still be intact and able to decrypt the encrypted save
        c_set, s_resp = http_json_request(f"{base}/api/scarlet/settings", method="GET")
        assert c_set == 200 and s_resp["has_passphrase"] is True
        c_adv, adv_resp = http_json_request(f"{base}/api/scarlet/live_advice", method="GET")
        assert c_adv == 200 and adv_resp["status"] == "OK", (
            f"Original passphrase was corrupted/wiped by rejected settings calls: {adv_resp}"
        )

        # Malformed /api/scarlet/window payloads MUST return HTTP 400 and NEVER invoke window_controller.update
        bad_window_payloads = (
            {"topmost": "false"},
            {"dock_now": "false"},
            {"dock_side": 123},
            {"dock_side": "invalid_side"},
        )
        for bad_w in bad_window_payloads:
            code, resp = http_json_request(f"{base}/api/scarlet/window", method="POST", payload=bad_w)
            assert code == 400, f"Expected 400 for window payload {bad_w!r}, got {code}: {resp}"
            assert isinstance(resp, dict) and "error" in resp
        assert ctrl.calls == [], f"window_controller.update was called on rejected payloads: {ctrl.calls}"

        # Valid /api/scarlet/window payload succeeds cleanly
        c_wok, w_resp = http_json_request(
            f"{base}/api/scarlet/window",
            method="POST",
            payload={"topmost": False, "dock_side": "left", "dock_now": True},
        )
        assert c_wok == 200 and w_resp["ok"] is True
        assert w_resp["window_state"]["topmost"] is False
        assert w_resp["window_state"]["dock_side"] == "left"
        assert len(ctrl.calls) == 1
    finally:
        server.shutdown()
        server.server_close()
        t.join(timeout=5.0)


"""Tests for Additive Rust Universal Combat & Multi-Word BitSet Macro Solver (C1–C6).

Covers:
1. 100.0% combat & Q-skill parity between Rust `rust_universal_simulate_combat` and
   Python `scarlet/universal_rules.py` across ALL unique monsters in C1–C6 (771+ checks)
   plus synthetic edge cases (negative res, 不灭之躯, 神月镜盾, 凡庸之恶, 嗜血 stalemate,
   钢刃流火, 裂甲打击, 业火焚躯, 猩红诅咒, 晶体共鸣, 溯洄/溯游, allied exclusion).
2. >128-event multi-word BitSet Rust macro solving across all 6 Challenge campaigns
   (`C1_Relic` .. `C6_Juggernaut`, up to 2,139 events / 1,144 blockers) with 100%
   authoritative Python replay verification (`replay_valid == True`).
3. `compare_python_vs_rust` parity, throughput speedup (>1.0x), and schema validation.
4. Fresh-subprocess `SCARLET_DISABLE_RUST=1` graceful fallback verification.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import pytest

from scarlet.challenge_solver import (
    CHALLENGE_MAP_IDS,
    compare_python_vs_rust,
    solve_challenge,
    solve_challenge_rust,
)
from scarlet.rust_bridge import (
    is_universal_rust_available,
    simulate_universal_combat_with_rust,
)
from scarlet.universal_rules import (
    HeroEffectiveStats,
    _monster_to_enemy_dict,
    _parse_percent_ratio,
    compute_q_blood_slash_values,
    simulate_universal_battle,
)


def _hero_dict(h: HeroEffectiveStats) -> dict:
    return {
        "hp": h.hp,
        "max_hp": h.max_hp,
        "atk": h.atk,
        "def": h.defense,
        "mdef": h.mdef,
        "spd": h.spd,
        "phys_res": h.phys_res,
        "mag_res": h.mag_res,
        "phys_dmg_mult": h.phys_dmg_mult,
        "mag_dmg_mult": h.mag_dmg_mult,
        "shield_effect_mult": h.shield_effect_mult,
        "lifesteal": h.lifesteal,
        "preemptive_hits": h.preemptive_hits,
        "immune_normal_hits": h.immune_normal_hits,
        "reflect_def_true_ratio": h.reflect_def_true_ratio,
        "atk_mag_bonus_ratio": h.atk_mag_bonus_ratio,
        "extra_attack_dmg_mult": h.extra_attack_dmg_mult,
        "phys_pen": h.phys_pen,
        "mag_pen": h.mag_pen,
        "def_ignore_ratio": h.def_ignore_ratio,
        "poison_stacks": h.poison_stacks,
        "has_mastered_awakening": h.has_mastered_awakening,
        "skill_dmg_mult": h.skill_dmg_mult,
        "skill_heal_mult": h.skill_heal_mult,
        "weiya_hp_threshold": h.weiya_hp_threshold,
    }


def _make_hero(**overrides) -> HeroEffectiveStats:
    base = dict(
        level=10,
        hp=2000,
        max_hp=2000,
        mp=10,
        max_mp=10,
        atk=100,
        defense=60,
        mdef=120,
        spd=30,
        exp=0,
        gold=0,
        blood_point=3,
        hp_pool=0,
        base_atk=100,
        base_def=60,
        base_mdef=120,
        base_spd=30,
        equip_bonus={},
        has_blood_slash=True,
    )
    base.update(overrides)
    return HeroEffectiveStats(**base)


@pytest.mark.skipif(not is_universal_rust_available(), reason="Rust universal extension not built")
def test_rust_universal_combat_parity_all_c1_to_c6_monsters() -> None:
    """100.0% HP-loss & Q-skill parity across EVERY unique monster in C1–C6 (771+ evaluations)."""
    profiles = [
        _make_hero(hp=1100, max_hp=1100, atk=18, defense=10, mdef=20, spd=8),
        _make_hero(
            hp=3000,
            max_hp=3000,
            atk=95,
            defense=55,
            mdef=150,
            spd=28,
            phys_dmg_mult=1.08,
            preemptive_hits=2,
        ),
        _make_hero(
            hp=26730,
            max_hp=24300,
            atk=540,
            defense=374,
            mdef=1162,
            spd=166,
            phys_res=0.10,
            mag_res=0.15,
            shield_effect_mult=1.73,
            reflect_def_true_ratio=0.06,
            atk_mag_bonus_ratio=0.13,
            immune_normal_hits=2,
            def_ignore_ratio=0.12,
        ),
    ]

    levels_dir = Path(__file__).resolve().parent.parent / "datasets" / "scarlet" / "levels" / "challenge"
    total_checked = 0
    for cid in CHALLENGE_MAP_IDS:
        raw = json.loads((levels_dir / f"{cid}.json").read_text(encoding="utf-8"))
        uniq: dict[tuple, dict] = {}
        for rd in raw["rooms"].values():
            for m in rd.get("monsters") or ():
                if m.get("easy_only"):
                    continue
                key = (
                    m.get("enemy_id"),
                    m.get("name"),
                    m.get("hp"),
                    m.get("atk"),
                    m.get("def"),
                    m.get("spd"),
                    m.get("mp"),
                    str(m.get("phys_res")),
                    str(m.get("mag_res")),
                    tuple(sorted((m.get("skills") or {}).items())),
                )
                uniq[key] = m

        batch = []
        expected = []
        for m in uniq.values():
            enemy_d, _, _ = _monster_to_enemy_dict(m)
            pr = _parse_percent_ratio(m.get("phys_res", 0.0), 0.0)
            mr = _parse_percent_ratio(m.get("mag_res", 0.0), 0.0)
            for h in profiles:
                py_loss = simulate_universal_battle(
                    hero_atk=h.atk,
                    hero_def=h.defense,
                    hero_shield=h.mdef,
                    hero_speed=h.spd,
                    enemy=enemy_d,
                    enemy_hp=enemy_d["hp"],
                    enemy_max_hp=enemy_d["hp"],
                    enemy_phys_res=pr,
                    enemy_mag_res=mr,
                    hero_phys_res=h.phys_res,
                    hero_mag_res=h.mag_res,
                    hero_phys_dmg_mult=h.phys_dmg_mult,
                    hero_mag_dmg_mult=h.mag_dmg_mult,
                    hero_shield_effect_mult=h.shield_effect_mult,
                    hero_lifesteal=h.lifesteal,
                    hero_preemptive_hits=h.preemptive_hits,
                    hero_immune_normal_hits=h.immune_normal_hits,
                    hero_reflect_def_true_ratio=h.reflect_def_true_ratio,
                    hero_atk_mag_bonus_ratio=h.atk_mag_bonus_ratio,
                    hero_extra_attack_dmg_mult=h.extra_attack_dmg_mult,
                    hero_phys_pen=h.phys_pen,
                    hero_mag_pen=h.mag_pen,
                    hero_def_ignore_ratio=h.def_ignore_ratio,
                    hero_poison_stacks=h.poison_stacks,
                    hero_has_mastered_awakening=h.has_mastered_awakening,
                )
                qd, qh = compute_q_blood_slash_values(h, enemy_d, enemy_phys_res=pr)
                batch.append(
                    {
                        "hero": _hero_dict(h),
                        "enemy": {
                            "hp": enemy_d["hp"],
                            "max_hp": enemy_d["hp"],
                            "atk": enemy_d["attack"],
                            "def": enemy_d["defense"],
                            "spd": enemy_d["speed"],
                            "mp": enemy_d.get("mp", 0),
                            "phys_res": pr,
                            "mag_res": mr,
                            "traits": list(enemy_d["traits"]),
                            "skills": {str(k): str(v) for k, v in enemy_d["skills"].items()},
                        },
                        "context": {"enemy_hp": enemy_d["hp"], "enemy_max_hp": enemy_d["hp"]},
                        "compute_q_blood_slash": True,
                    }
                )
                expected.append((cid, m.get("name"), py_loss, qd, qh))

        rs_out = simulate_universal_combat_with_rust({"battles": batch})["results"]
        for (cid_e, name, py_loss, qd, qh), got in zip(expected, rs_out):
            total_checked += 1
            assert got["loss"] == py_loss, f"{cid_e} {name}: Rust loss={got['loss']} != Python loss={py_loss}"
            assert got["q_damage"] == qd, f"{cid_e} {name}: Rust q_dmg={got['q_damage']} != Python q_dmg={qd}"
            assert got["q_heal"] == qh, f"{cid_e} {name}: Rust q_heal={got['q_heal']} != Python q_heal={qh}"

    assert total_checked >= 750


@pytest.mark.skipif(not is_universal_rust_available(), reason="Rust universal extension not built")
def test_rust_universal_combat_parity_synthetic_edge_cases() -> None:
    """Verify exact Rust vs Python parity on negative res, 不灭之躯, 神月镜盾, 凡庸之恶, 嗜血, 钢刃流火, 裂甲打击, 业火焚躯, 猩红诅咒, 晶体共鸣, 溯洄/溯游."""
    cases = [
        (
            _make_hero(atk=40, defense=20, mdef=0, spd=10, phys_pen=0.10),
            {"hp": 120, "attack": 30, "defense": 20, "speed": 10, "mp": 0, "traits": [], "skills": {}},
            -0.25,
            0.0,
            {},
        ),
        (
            _make_hero(atk=500, defense=50, mdef=0, spd=10, reflect_def_true_ratio=0.10, immune_normal_hits=2),
            {"hp": 5, "attack": 80, "defense": 10, "speed": 10, "mp": 0, "traits": ["不灭之躯"], "skills": {"不灭之躯": ""}},
            0.0,
            0.0,
            {},
        ),
        (
            _make_hero(atk=10, defense=120, mdef=0, spd=10, reflect_def_true_ratio=0.15, immune_normal_hits=2),
            {"hp": 18, "attack": 30, "defense": 999, "speed": 10, "mp": 0, "traits": [], "skills": {}},
            0.0,
            0.0,
            {},
        ),
        (
            _make_hero(atk=200, defense=100, has_mastered_awakening=False),
            {"hp": 100, "attack": 20, "defense": 10, "speed": 10, "mp": 0, "traits": ["凡庸之恶"], "skills": {"凡庸之恶": ""}},
            0.0,
            0.0,
            {},
        ),
        (
            _make_hero(atk=180, defense=90, mdef=100, spd=40, poison_stacks=2),
            {
                "hp": 1600,
                "attack": 210,
                "defense": 100,
                "speed": 35,
                "mp": 0,
                "traits": ["钢刃流火", "裂甲打击", "嗜血"],
                "skills": {"钢刃流火": "3/300", "裂甲打击": "10/10", "嗜血": "15"},
            },
            0.0,
            0.0,
            {},
        ),
        (
            _make_hero(atk=120, defense=80, mdef=200, spd=25, mag_res=0.15),
            {
                "hp": 900,
                "attack": 150,
                "defense": 70,
                "speed": 20,
                "mp": 4,
                "traits": ["业火焚躯", "猩红诅咒", "晶体共鸣", "溯洄", "溯游"],
                "skills": {
                    "业火焚躯": "50/100",
                    "猩红诅咒": "2/100",
                    "晶体共鸣": "25/25/25/25/50",
                    "溯洄": "10",
                    "溯游": "25",
                },
            },
            0.0,
            0.0,
            {"uncollected_gem_totals": [10, 8, 20, 4, 400], "suihui_bank": 300.0, "suiyou_bank": 200.0},
        ),
    ]
    for h, enemy, pr, mr, ctx in cases:
        py_loss = simulate_universal_battle(
            hero_atk=h.atk,
            hero_def=h.defense,
            hero_shield=h.mdef,
            hero_speed=h.spd,
            enemy=enemy,
            enemy_hp=enemy["hp"],
            enemy_max_hp=enemy["hp"],
            enemy_phys_res=pr,
            enemy_mag_res=mr,
            hero_phys_res=h.phys_res,
            hero_mag_res=h.mag_res,
            hero_reflect_def_true_ratio=h.reflect_def_true_ratio,
            hero_immune_normal_hits=h.immune_normal_hits,
            hero_phys_pen=h.phys_pen,
            hero_poison_stacks=h.poison_stacks,
            hero_has_mastered_awakening=h.has_mastered_awakening,
            uncollected_gem_totals=tuple(ctx.get("uncollected_gem_totals", (0, 0, 0, 0, 0))),
            suihui_bank=ctx.get("suihui_bank", 0.0),
            suiyou_bank=ctx.get("suiyou_bank", 0.0),
        )
        rs_loss = simulate_universal_combat_with_rust(
            {
                "hero": _hero_dict(h),
                "enemy": {
                    "hp": enemy["hp"],
                    "max_hp": enemy["hp"],
                    "atk": enemy["attack"],
                    "def": enemy["defense"],
                    "spd": enemy["speed"],
                    "mp": enemy["mp"],
                    "phys_res": pr,
                    "mag_res": mr,
                    "traits": enemy["traits"],
                    "skills": enemy["skills"],
                },
                "context": {"enemy_hp": enemy["hp"], "enemy_max_hp": enemy["hp"], **ctx},
            }
        )["loss"]
        assert rs_loss == py_loss


@pytest.mark.skipif(not is_universal_rust_available(), reason="Rust universal extension not built")
@pytest.mark.parametrize("map_id", CHALLENGE_MAP_IDS)
def test_rust_macro_solver_gt_128_events_all_six_maps(map_id: str) -> None:
    """Multi-word BitSet Rust solver handles >128-event C1–C6 maps with 100% Python replay validity."""
    rs_res = solve_challenge_rust(map_id, beam_width=32, max_steps=400, time_budget_s=1.0)
    assert rs_res.backend == "rust"
    assert rs_res.replay_valid is True
    assert rs_res.remaining_hp > 0
    assert rs_res.hp_pool >= 0
    assert not any(a.get("kind") == "level_up" for a in rs_res.actions)
    assert not any(a.get("kind") == "open_door" and a.get("use_bp") for a in rs_res.actions)

    auto_res = solve_challenge(map_id, backend="auto", beam_width=16, max_steps=200, time_budget_s=0.5)
    assert auto_res.backend == "rust"
    assert auto_res.replay_valid is True


@pytest.mark.skipif(not is_universal_rust_available(), reason="Rust universal extension not built")
def test_compare_python_vs_rust_speedup_and_replay_parity() -> None:
    """compare_python_vs_rust reports replay-valid runs and >1x Rust throughput speedup."""
    rows = compare_python_vs_rust(
        ["C1", "C2", "C4"],
        python_beam_width=8,
        rust_beam_width=32,
        max_steps=300,
        time_budget_s=1.0,
    )
    assert len(rows) == 3
    for row in rows:
        assert row["python"]["replay_valid"] is True
        assert row["rust"]["replay_valid"] is True
        assert row["both_replay_valid"] is True
        assert row["states_per_sec_speedup"] is not None
        assert row["states_per_sec_speedup"] > 1.0


def test_disable_rust_env_fresh_subprocess_fallback() -> None:
    """Fresh Python subprocess with SCARLET_DISABLE_RUST=1 falls back cleanly to Python backend."""
    repo_root = Path(__file__).resolve().parent.parent
    env = dict(os.environ)
    env["SCARLET_DISABLE_RUST"] = "1"
    env["PYTHONPATH"] = str(repo_root)
    code = (
        "from scarlet.rust_bridge import is_universal_rust_available; "
        "from scarlet.challenge_solver import solve_challenge; "
        "assert not is_universal_rust_available(); "
        "r = solve_challenge('C4', backend='auto', beam_width=4, max_steps=40, time_budget_s=0.5); "
        "assert r.backend == 'python' and r.replay_valid; "
        "print('OK', r.backend, r.replay_valid)"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(repo_root),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert "OK python True" in proc.stdout


@pytest.mark.skipif(not is_universal_rust_available(), reason="Rust universal extension not built")
def test_i64_large_hp_loss_and_overworld_hazard_parity() -> None:
    """Loss > i32::MAX must not saturate to i32::MAX, and 元素禁锢/魔能潮汐 must match universal_rules."""
    from dataclasses import replace
    from scarlet.challenge_solver import compile_challenge_world

    base_h = compile_challenge_world("C1_Relic").initial_hero
    h = replace(
        base_h,
        level=1,
        hp=1000,
        max_hp=1000,
        atk=11,
        defense=0,
        mdef=0,
        spd=10,
        mp=10,
        max_mp=10,
        phys_res=0.0,
        mag_res=0.0,
        phys_dmg_mult=1.0,
        mag_dmg_mult=1.0,
        shield_effect_mult=1.0,
        lifesteal=0.0,
        preemptive_hits=0,
        immune_normal_hits=0,
        reflect_def_true_ratio=0.0,
        atk_mag_bonus_ratio=0.0,
        extra_attack_dmg_mult=1.0,
        phys_pen=0.0,
        mag_pen=0.0,
        def_ignore_ratio=0.0,
        poison_stacks=0,
    )
    enemy = {
        "name": "high_res_dummy",
        "hp": 1_000_000,
        "attack": 10,
        "defense": 10,
        "def": 10,
        "speed": 10,
        "mp": 0,
        "traits": [],
        "skills": {},
    }
    py_loss = simulate_universal_battle(
        hero_atk=h.atk,
        hero_def=h.defense,
        hero_shield=h.mdef,
        hero_speed=h.spd,
        enemy=enemy,
        enemy_hp=enemy["hp"],
        enemy_max_hp=enemy["hp"],
        enemy_phys_res=0.999999,
        enemy_mag_res=0.0,
    )
    rs_loss = simulate_universal_combat_with_rust(
        {
            "hero": _hero_dict(h),
            "enemy": {
                "hp": enemy["hp"],
                "max_hp": enemy["hp"],
                "atk": enemy["attack"],
                "def": enemy["defense"],
                "spd": enemy["speed"],
                "mp": 0,
                "phys_res": 0.999999,
                "mag_res": 0.0,
                "traits": [],
                "skills": {},
            },
            "context": {"enemy_hp": enemy["hp"], "enemy_max_hp": enemy["hp"]},
        }
    )["loss"]
    assert py_loss is not None and py_loss > 2**31 - 1
    assert rs_loss == py_loss

    # Verify 元素禁锢 / 魔能潮汐 do NOT force Cradle fast-path when combined with non-Cradle effects
    for tr_name in ("元素禁锢", "魔能潮汐"):
        e2 = {
            "name": f"test_{tr_name}",
            "hp": 120,
            "attack": 25,
            "defense": 5,
            "def": 5,
            "speed": 10,
            "mp": 0,
            "traits": [tr_name],
            "skills": {tr_name: "10%"},
        }
        h2 = replace(
            h,
            level=2,
            hp=1000,
            max_hp=1000,
            atk=30,
            defense=10,
            mdef=15,
            spd=10,
            mp=10,
            max_mp=10,
            phys_res=0.20,
        )
        pl = simulate_universal_battle(
            hero_atk=h2.atk,
            hero_def=h2.defense,
            hero_shield=h2.mdef,
            hero_speed=h2.spd,
            enemy=e2,
            enemy_hp=e2["hp"],
            enemy_max_hp=e2["hp"],
            hero_phys_res=h2.phys_res,
        )
        rl = simulate_universal_combat_with_rust(
            {
                "hero": _hero_dict(h2),
                "enemy": {
                    "hp": e2["hp"],
                    "max_hp": e2["hp"],
                    "atk": e2["attack"],
                    "def": e2["defense"],
                    "spd": e2["speed"],
                    "mp": 0,
                    "phys_res": 0.0,
                    "mag_res": 0.0,
                    "traits": e2["traits"],
                    "skills": e2["skills"],
                },
                "context": {"enemy_hp": e2["hp"], "enemy_max_hp": e2["hp"]},
            }
        )["loss"]
        assert rl == pl


@pytest.mark.skipif(not is_universal_rust_available(), reason="Rust universal extension not built")
def test_rust_macro_rejects_oob_graph_indices_cleanly() -> None:
    """Malformed/OOB graph indices passed across PyO3 must raise ValueError, never panic."""
    from scarlet.challenge_solver import compile_challenge_world
    from scarlet.rust_bridge import solve_challenge_macro_with_rust

    world = compile_challenge_world("C4_Clocktower")
    base_prob = world.to_rust_problem_dict(beam_width=2, max_steps=10, time_budget_s=0.1)

    bad_cases = []
    # OOB start_node
    p1 = dict(base_prob)
    p1["start_node"] = 999_999
    bad_cases.append(p1)

    # Negative start_node
    p2 = dict(base_prob)
    p2["start_node"] = -1
    bad_cases.append(p2)

    # OOB adj_blockers in comps[0]
    p3 = dict(base_prob)
    p3["comps"] = [dict(base_prob["comps"][0], adj_blockers=[65000])] + list(base_prob["comps"][1:])
    bad_cases.append(p3)

    # OOB room_idx in comps[0]
    p4 = dict(base_prob)
    p4["comps"] = [dict(base_prob["comps"][0], room_idx=9999)] + list(base_prob["comps"][1:])
    bad_cases.append(p4)

    for bad_p in bad_cases:
        with pytest.raises(ValueError):
            solve_challenge_macro_with_rust(bad_p)


@pytest.mark.skipif(not is_universal_rust_available(), reason="Rust universal extension not built")
def test_rust_soul_water_lv2_to_lv8_and_base_max_hp_zero_seed_cap() -> None:
    """Verify soul_water Lv5/Lv8 max_bp/heal_pct/heal_mp and base_max_hp==0 seed cap in Rust macro solver."""
    from scarlet.rust_bridge import solve_challenge_macro_with_rust

    # Minimal synthetic world with Lv5 soul_water (max_bp=9, heal_pct=0.25, heal_mp=2) & 1 solvent
    # plus 1 HPMAX seed (item 78) with base_max_hp=0 and max_hp_max=1500, equip_flat[4]=100 -> cap adds +150!
    prob = {
        "map_id": "SYNTH_SW_CAP",
        "start_node": 0,
        "exp_monsters_total": 0,
        "seeds_total": 1,
        "required_boss_eids": [],
        "config": {
            "beam_width": 4,
            "max_steps": 10,
            "time_budget_ms": 500,
            "use_pareto": True,
            "blood_pool_fill_ratio": 1.0,
            "enable_q_skill": False,
            "enable_ability_door_pruning": False,
            "max_branch_battles": 4,
            "max_branch_doors": 4,
        },
        "initial_hero": {
            "level": 2,
            "hp": 100,
            "max_hp": 1450,
            "hp_pool": 0,
            "has_blood_pool": False,
            "mp": 0,
            "max_mp": 10,
            "blood_point": 0,
            "soul_water_level": 5,
            "soul_solvent_count": 1,
            "mana_core_refills": 0,
            "hp_get_mult": 1.0,
            "atk": 20,
            "def": 10,
            "mdef": 10,
            "spd": 10,
            "base_atk": 20,
            "base_def": 10,
            "base_mdef": 10,
            "base_spd": 10,
            "base_max_hp": 0,
            "keys": [0, 0, 0, 0],
            "gold": 0,
            "exp": 0,
            "has_blood_slash": False,
            "enemy_atk_debuff_ratio": 0.0,
            "is_fuchou_branch": False,
            "level_caps": {
                "atkmax": 200,
                "defmax": 200,
                "mdefmax": 200,
                "spdmax": 200,
                "maxhpmax": 1500,
                "equip_flat": [0, 0, 0, 0, 100],
                "equip_pct": [0.0, 0.0, 0.0, 0.0, 0.0],
            },
            "combat_mods": {
                "atk": 20,
                "def": 10,
                "mdef": 10,
                "spd": 10,
            },
        },
        "key_exchange_policy": {"allows_arbitrary_exchange": False, "npc_nodes": [], "rules": []},
        "comps": [
            {
                "room_idx": 0,
                "adj_blockers": [],
                "free_events": [0],
                "static_teleports": [],
                "dynamic_teleports": [],
                "heuristic_value": 10.0,
            }
        ],
        "blocker_topo": [],
        "rooms": [
            {
                "room_idx": 0,
                "room_id": "R0",
                "monster_eids": [],
                "gem_cons_eids": [],
                "allied_atk_bonus": 0.0,
                "initial_remnant_kills": 0,
                "has_crystal_res_monster": False,
            }
        ],
        "monsters": [],
        "doors": [],
        "non_blockers": [
            {
                "kind": "item",
                "eid": 0,
                "room_idx": 0,
                "pos": [1, 1],
                "item_id": 78,
                "count": 1,
                "is_ability_seed": True,
            }
        ],
        "phase3_boss_rules": [],
    }
    res = solve_challenge_macro_with_rust(prob)
    assert res["victory"] is True
    assert res["rust_replay_valid"] is True
    # base_max_hp=0 fallback: cur_base = 1450 - 100 = 1350 -> capped at 1500 (+150) -> max_hp = 1600!
    assert res["max_hp"] == 1600


@pytest.mark.skipif(not is_universal_rust_available(), reason="Rust universal extension not built")
def test_c1_relic_rust_surpasses_legacy_57_floor() -> None:
    """Rust universal Challenge solver surpasses legacy cradle_full_solver's 57/214 no-level-up mark with 100% replay validity."""
    rs_res = solve_challenge_rust("C1_Relic", beam_width=256, max_steps=1200, time_budget_s=10.0)
    assert rs_res.replay_valid is True
    assert rs_res.exp_monsters_killed > 57, (
        f"Expected Rust C1_Relic EXP kills > 57, got {rs_res.exp_monsters_killed}/{rs_res.exp_monsters_total}"
    )


@pytest.mark.skipif(not is_universal_rust_available(), reason="Rust universal extension not built")
def test_rust_atb_overflow_saturation_and_weiya_large_hp() -> None:
    """Verify extreme ATB counts saturate cleanly to i64::MAX (never wrapping to 0/small positive) and large HP weiya matches Python."""
    from scarlet.rust_bridge import (
        simulate_universal_combat_with_rust,
        solve_challenge_macro_with_rust,
    )
    from scarlet.universal_rules import compute_q_blood_slash_values

    I64_MAX = (1 << 63) - 1
    hero_slow = {
        "atk": 11,
        "def": 0,
        "mdef": 0,
        "spd": 1,
        "hp": 1000,
        "max_hp": 1000,
    }
    # Repro 1: negative i128->i64 wraparound
    r1 = simulate_universal_combat_with_rust(
        {
            "hero": hero_slow,
            "enemy": {
                "hp": 1_000_000_000,
                "max_hp": 1_000_000_000,
                "atk": 100,
                "def": 10,
                "spd": 10,
                "mp": 0,
                "phys_res": 1.0 - 1e-9,
                "mag_res": 0.0,
                "traits": [],
                "skills": {},
            },
            "context": {"enemy_hp": 1_000_000_000, "enemy_max_hp": 1_000_000_000},
        }
    )
    assert r1["loss"] == I64_MAX

    # Repro 2: hits_needed >= i64::MAX * 2
    r2 = simulate_universal_combat_with_rust(
        {
            "hero": hero_slow,
            "enemy": {
                "hp": 2_000_000_000,
                "max_hp": 2_000_000_000,
                "atk": 100,
                "def": 10,
                "spd": 2,
                "mp": 0,
                "phys_res": 1.0 - 1e-10,
                "mag_res": 0.0,
                "traits": [],
                "skills": {},
            },
            "context": {"enemy_hp": 2_000_000_000, "enemy_max_hp": 2_000_000_000},
        }
    )
    assert r2["loss"] == I64_MAX

    # Repro 4: positive wraparound
    r4 = simulate_universal_combat_with_rust(
        {
            "hero": hero_slow,
            "enemy": {
                "hp": 1_000_000_000,
                "max_hp": 1_000_000_000,
                "atk": 1,
                "def": 10,
                "spd": 19,
                "mp": 0,
                "phys_res": 1.0 - 1e-9,
                "mag_res": 0.0,
                "traits": [],
                "skills": {},
            },
            "context": {"enemy_hp": 1_000_000_000, "enemy_max_hp": 1_000_000_000},
        }
    )
    assert r4["loss"] == I64_MAX

    # Repro 3: 1-HP hero vs Repro 1 monster in live macro solver must NOT claim victory
    prob_lethal = {
        "map_id": "SYNTH_ATB_OVERFLOW",
        "start_node": 0,
        "exp_monsters_total": 1,
        "seeds_total": 0,
        "required_boss_eids": [0],
        "config": {
            "beam_width": 4,
            "max_steps": 10,
            "time_budget_ms": 500,
            "use_pareto": True,
            "blood_pool_fill_ratio": 1.0,
            "enable_q_skill": False,
            "enable_ability_door_pruning": False,
            "max_branch_battles": 4,
            "max_branch_doors": 4,
        },
        "initial_hero": {
            "level": 1,
            "hp": 1,
            "max_hp": 1000,
            "hp_pool": 0,
            "has_blood_pool": False,
            "mp": 0,
            "max_mp": 10,
            "blood_point": 0,
            "soul_water_level": 0,
            "soul_solvent_count": 0,
            "mana_core_refills": 0,
            "hp_get_mult": 1.0,
            "atk": 11,
            "def": 0,
            "mdef": 0,
            "spd": 1,
            "base_atk": 11,
            "base_def": 0,
            "base_mdef": 0,
            "base_spd": 1,
            "base_max_hp": 1000,
            "keys": [0, 0, 0, 0],
            "gold": 0,
            "exp": 0,
            "has_blood_slash": False,
            "enemy_atk_debuff_ratio": 0.0,
            "is_fuchou_branch": False,
            "level_caps": {},
            "combat_mods": {"atk": 11, "def": 0, "mdef": 0, "spd": 1},
        },
        "key_exchange_policy": {"allows_arbitrary_exchange": False, "npc_nodes": [], "rules": []},
        "comps": [
            {
                "room_idx": 0,
                "adj_blockers": [0],
                "free_events": [],
                "static_teleports": [],
                "dynamic_teleports": [],
                "heuristic_value": 0.0,
            }
        ],
        "blocker_topo": [
            {
                "room_idx": 0,
                "adj_comps": [0],
                "adj_blockers": [],
                "free_events": [],
                "static_teleports": [],
                "dynamic_teleports": [],
            }
        ],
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
        "monsters": [
            {
                "eid": 0,
                "room_idx": 0,
                "pos": [1, 0],
                "name": "Target",
                "exp": 1,
                "gold": 0,
                "is_exp_monster": True,
                "is_boss": True,
                "hp": 1_000_000_000,
                "max_hp": 1_000_000_000,
                "atk": 100,
                "def": 10,
                "spd": 10,
                "mp": 0,
                "phys_res": 1.0 - 1e-9,
                "mag_res": 0.0,
                "traits": [],
                "skills": {},
            }
        ],
        "doors": [],
        "non_blockers": [],
        "phase3_boss_rules": [],
    }
    res_lethal = solve_challenge_macro_with_rust(prob_lethal)
    assert res_lethal["victory"] is False
    assert res_lethal["exp_monsters_killed"] == 0

    # Challenger 1 MEDIUM-2 repro: hero_hp=1.5e9, max_hp=2.0e9 (weiya active, no i32 overflow)
    from dataclasses import replace
    from scarlet.challenge_solver import compile_challenge_world

    hero_big = replace(
        compile_challenge_world("C1_Relic").initial_hero,
        level=1,
        hp=1_500_000_000,
        max_hp=2_000_000_000,
        hp_pool=0,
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
    enemy_q = {
        "name": "dummy",
        "hp": 1000,
        "attack": 10,
        "defense": 0,
        "def": 0,
        "speed": 10,
        "mp": 0,
        "traits": [],
        "skills": {},
    }
    py_qd, py_qh = compute_q_blood_slash_values(hero_big, enemy_q, enemy_phys_res=0.0)
    rs_q = simulate_universal_combat_with_rust(
        {
            "hero": {
                "atk": 100,
                "def": 0,
                "mdef": 0,
                "spd": 10,
                "hp": 1_500_000_000,
                "max_hp": 2_000_000_000,
                "weiya_hp_threshold": 0.50,
            },
            "enemy": {
                "hp": 1000,
                "max_hp": 1000,
                "atk": 10,
                "def": 0,
                "spd": 10,
                "mp": 0,
                "phys_res": 0.0,
                "mag_res": 0.0,
                "traits": [],
                "skills": {},
            },
            "context": {"enemy_hp": 1000, "enemy_max_hp": 1000},
            "compute_q_blood_slash": True,
        }
    )
    assert (py_qd, py_qh) == (10_000_165, 75)
    assert (rs_q["q_damage"], rs_q["q_heal"]) == (py_qd, py_qh)


@pytest.mark.skipif(not is_universal_rust_available(), reason="Rust universal extension not built")
def test_rust_macro_rejects_u16_wraparound_bad_eids_and_negative_key_cost() -> None:
    """Range-checked FFI decoding and MacroWorld::validate reject 65536 wraparound, bad types, mismatched eids, and negative key_cost."""
    import copy
    from scarlet.challenge_solver import compile_challenge_world
    from scarlet.rust_bridge import solve_challenge_macro_with_rust

    world = compile_challenge_world("C4_Clocktower")
    base_prob = world.to_rust_problem_dict(beam_width=2, max_steps=10, time_budget_s=0.1)

    mutations = []

    p = copy.deepcopy(base_prob)
    p["start_node"] = "abc"
    mutations.append(("start_node_str", p))

    p = copy.deepcopy(base_prob)
    p["start_node"] = True
    mutations.append(("start_node_bool", p))

    p = copy.deepcopy(base_prob)
    p["comps"][0]["room_idx"] = 65536
    mutations.append(("comp_room_idx_65536", p))

    p = copy.deepcopy(base_prob)
    p["comps"][0]["room_idx"] = -65536
    mutations.append(("comp_room_idx_neg65536", p))

    p = copy.deepcopy(base_prob)
    p["blocker_topo"][0]["room_idx"] = 65536
    mutations.append(("blocker_room_idx_65536", p))

    p = copy.deepcopy(base_prob)
    p["monsters"][0]["eid"] = 65536
    mutations.append(("monster_eid_65536", p))

    p = copy.deepcopy(base_prob)
    p["phase3_boss_rules"].append({"boss_eid": 65536, "mob_eids": [0]})
    mutations.append(("phase3_boss_eid_65536", p))

    p = copy.deepcopy(base_prob)
    p["doors"][0]["ability_door_bit"] = 65536
    mutations.append(("door_ability_bit_65536", p))

    p = copy.deepcopy(base_prob)
    p["doors"][0]["eid"] = 9999
    mutations.append(("door_eid_mismatch", p))

    p = copy.deepcopy(base_prob)
    p["non_blockers"][0]["eid"] = 9999
    mutations.append(("non_blocker_eid_mismatch", p))

    p = copy.deepcopy(base_prob)
    p["doors"][0]["key_cost"] = -5
    mutations.append(("door_negative_key_cost", p))

    p = copy.deepcopy(base_prob)
    p["doors"][0]["key_item_id"] = 5
    mutations.append(("door_invalid_key_item_id", p))

    for label, bad_p in mutations:
        with pytest.raises(ValueError, match="."):
            solve_challenge_macro_with_rust(bad_p)


@pytest.mark.skipif(not is_universal_rust_available(), reason="Rust universal extension not built")
def test_c1_relic_rust_tight_budget_mp_conserving_rollout() -> None:
    """Rust Phase-1 MP-conserving exact-door-lookahead rollouts surpass 57 kills even under a tight 2.0s budget."""
    rs_res = solve_challenge_rust("C1_Relic", beam_width=256, max_steps=1200, time_budget_s=2.0)
    assert rs_res.backend == "rust"
    assert rs_res.replay_valid is True
    assert rs_res.remaining_hp > 0
    assert rs_res.exp_monsters_killed > 57, (
        f"Expected Rust C1_Relic tight-budget EXP kills > 57, got {rs_res.exp_monsters_killed}/{rs_res.exp_monsters_total}"
    )

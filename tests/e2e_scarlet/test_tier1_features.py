"""Tier 1: Opaque-Box Feature Coverage E2E Tests (F2..F13, 60 tests = 5 per feature).

Every test exercises the public Interface Contracts in PROJECT.md against real
unpacked datasets in datasets/scarlet/ using lazy imports inside test bodies so
collection always succeeds cleanly even while M1-M5 are developed in parallel.
"""
from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

from tests.e2e_scarlet.conftest import (
    AWAKENING_TALENT_IDS,
    REPO_ROOT,
    STORY_PLAN_REQUIRED_KEYS,
    VALID_FOOD_BUFF_IDS,
    assert_awakening_mastered,
    assert_no_illegal_bp_action,
    assert_seed_purchases_obey_level_caps,
    extract_budget_total_spent,
    extract_equip_id,
    extract_item_id,
    extract_step_gold_cost,
    extract_step_kind,
    extract_story_plan_dict,
    extract_talent_id,
    extract_talent_points,
    get_room_context,
    http_json_request,
    is_combat_action_type,
    iter_all_map_ids,
    load_level_by_id,
    make_challenge_snapshot,
    make_hero_from_snapshot,
    make_save_dict,
    make_snapshot,
    make_story_snapshot,
    validate_compare_python_vs_rust_rows,
    write_encrypted_save,
)


# =============================================================================
# F2: Post-Campaign Level Settlement (Zero Mid-Stage Level-Up) — 5 tests
# =============================================================================


class TestF02PostCampaignLevelSettlement:
    def test_live_routes_produce_zero_mid_stage_level_ups_when_crossing_expmax(
        self, scarlet_db
    ):
        from scarlet.live_save import align_snapshot_to_database
        from scarlet.route_advisor import plan_live_routes

        # C1 Lv2 has expmax=350; start at 349 EXP so killing any EXP mob crosses 350.
        snap = make_challenge_snapshot(
            scarlet_db,
            "C1_Relic",
            override_room="Relic_01",
            override_pos=(12, 11),
            override_exp=349,
            override_items={"1": 2, "89": 1, "90": 1},
        )
        residual = align_snapshot_to_database(snap, scarlet_db)
        bundle = plan_live_routes(
            residual, scarlet_db, top_routes=4, horizon_steps=7, time_budget_ms=400.0
        )

        assert len(bundle.routes) >= 1
        assert any(int(r.final_state.get("exp", 0)) >= 350 for r in bundle.routes), (
            f"Expected at least one route to cross Lv2 expmax=350; got {[r.final_state for r in bundle.routes]}"
        )
        for route in bundle.routes:
            assert route.replay_valid is True
            assert route.final_state.get("level", 2) == 2, (
                f"Route {route.route_id} illegally leveled up mid-stage: {route.final_state}"
            )
            for step in route.steps:
                assert "升级" not in step.gain_summary
                assert "冲级" not in step.reason

    def test_advisor_marks_next_level_settled_after_campaign_and_omits_rush_level_text(
        self, scarlet_db
    ):
        from scarlet.advisor import generate_tactical_advice
        from scarlet.live_save import align_snapshot_to_database

        snap = make_challenge_snapshot(
            scarlet_db,
            "C1_Relic",
            override_room="Relic_01",
            override_pos=(12, 11),
            override_exp=349,
            override_items={"1": 2, "89": 1, "90": 1},
        )
        residual = align_snapshot_to_database(snap, scarlet_db)
        report = generate_tactical_advice(
            residual, scarlet_db, top_k=5, include_routes=True, route_horizon=4
        )

        assert report.next_level.get("settled_after_campaign") is True
        serialized = json.dumps(report.to_dict(), ensure_ascii=False)
        assert "冲级" not in serialized
        assert "立刻升级" not in serialized

    def test_route_advisor_labels_and_highlights_omit_mid_stage_leveling(
        self, scarlet_db
    ):
        from scarlet.live_save import align_snapshot_to_database
        from scarlet.route_advisor import plan_live_routes

        snap = make_challenge_snapshot(
            scarlet_db,
            "C1_Relic",
            override_room="Relic_01",
            override_pos=(12, 11),
            override_exp=349,
            override_items={"1": 2, "89": 1, "90": 1},
        )
        residual = align_snapshot_to_database(snap, scarlet_db)
        bundle = plan_live_routes(
            residual, scarlet_db, top_routes=4, horizon_steps=7, time_budget_ms=400.0
        )

        assert len(bundle.routes) >= 1
        assert any(int(r.final_state.get("exp", 0)) >= 350 for r in bundle.routes)
        for route in bundle.routes:
            assert route.final_state.get("level", 2) == 2
            assert "冲级" not in route.strategy_label
            assert "冲级" not in route.why_choose
        for hl in bundle.comparison_highlights:
            assert "冲级" not in hl

    def test_apply_exp_gain_post_campaign_settlement_matches_codex_levels(
        self, scarlet_db
    ):
        from scarlet.universal_rules import apply_exp_gain

        levels = scarlet_db.get_codex("levels")["entries"]
        # Lv1 -> Lv2 (expmax=250)
        lv1_snap = make_snapshot(level=1, exp=240, max_hp=1000, hp=1000, atk=5, defense=5, mdef=15, spd=5)
        hero1 = make_hero_from_snapshot(lv1_snap, scarlet_db)
        res1 = apply_exp_gain(hero1, 20, scarlet_db)
        new_hero1 = res1[0] if isinstance(res1, tuple) else res1
        assert new_hero1.level == 2
        assert new_hero1.exp == 240 + 20 - int(levels["1"]["expmax"])

        # Lv2 -> Lv3 (expmax=350)
        lv2_snap = make_snapshot(level=2, exp=340, max_hp=1100, hp=1100, atk=6, defense=6, mdef=3, spd=5)
        hero2 = make_hero_from_snapshot(lv2_snap, scarlet_db)
        res2 = apply_exp_gain(hero2, 15, scarlet_db)
        new_hero2 = res2[0] if isinstance(res2, tuple) else res2
        assert new_hero2.level == 3
        assert new_hero2.exp == 340 + 15 - int(levels["2"]["expmax"])

        # Lv6 -> Lv7 (expmax=1250)
        lv6_snap = make_snapshot(level=6, exp=1200, max_hp=3000, hp=3000, atk=20, defense=20, mdef=50, spd=9)
        hero6 = make_hero_from_snapshot(lv6_snap, scarlet_db)
        res6 = apply_exp_gain(hero6, 100, scarlet_db)
        new_hero6 = res6[0] if isinstance(res6, tuple) else res6
        assert new_hero6.level == 7
        assert new_hero6.exp == 1200 + 100 - int(levels["6"]["expmax"])

    def test_advisor_values_stat_gains_over_exp_only_combat(self, scarlet_db):
        from scarlet.advisor import generate_tactical_advice
        from scarlet.live_save import align_snapshot_to_database

        # At Relic_00 start there are free keys/gems/portals; verify advisor does
        # not assign EXP-rush bonus to monsters just because hero is 1 EXP from expmax.
        snap_low_exp = make_challenge_snapshot(
            scarlet_db, "C1_Relic", override_room="Relic_01", override_pos=(12, 11), override_exp=10
        )
        snap_near_cap = make_challenge_snapshot(
            scarlet_db, "C1_Relic", override_room="Relic_01", override_pos=(12, 11), override_exp=349
        )
        rep_low = generate_tactical_advice(
            align_snapshot_to_database(snap_low_exp, scarlet_db),
            scarlet_db,
            top_k=5,
            include_routes=False,
        )
        rep_near = generate_tactical_advice(
            align_snapshot_to_database(snap_near_cap, scarlet_db),
            scarlet_db,
            top_k=5,
            include_routes=False,
        )
        assert len(rep_low.recommendations) >= 1
        assert len(rep_near.recommendations) >= 1
        # Removing mid-stage level-up means EXP proximity must not distort top-k action scores.
        scores_low = [(r.action_type, r.title, round(r.score, 4)) for r in rep_low.recommendations]
        scores_near = [(r.action_type, r.title, round(r.score, 4)) for r in rep_near.recommendations]
        assert scores_low == scores_near


# =============================================================================
# F3: Complete Ability Seeds (74..83) & Level Stat Caps — 5 tests
# =============================================================================


class TestF03AbilitySeedsAndLevelCaps:
    def test_basic_ability_seeds_74_to_78_apply_exact_deltas_below_cap(
        self, scarlet_db
    ):
        from scarlet.universal_rules import apply_ability_seed

        # Lv13 caps: atk=150, def=150, mdef=450, spd=56, maxhp=12600
        snap = make_snapshot(
            level=13, hp=5000, max_hp=5000, atk=50, defense=50, mdef=100, spd=20, equip={"weapon": None}
        )
        hero = make_hero_from_snapshot(snap, scarlet_db)

        expected = [
            (74, "atk", 2),
            (75, "defense", 2),
            (76, "spd", 1),
            (77, "mdef", 6),
            (78, "max_hp", 200),
        ]
        for seed_id, attr, inc in expected:
            new_hero, delta = apply_ability_seed(hero, seed_id, scarlet_db)
            assert getattr(new_hero, attr) - getattr(hero, attr) == inc
            assert isinstance(delta, dict)
            assert sum(v for v in delta.values() if isinstance(v, (int, float)) and v > 0) == inc

    def test_extreme_ability_seeds_79_to_83_apply_exact_5x_deltas_below_cap(
        self, scarlet_db
    ):
        from scarlet.universal_rules import apply_ability_seed

        # Lv18 caps: atk=450, def=450, mdef=1350, spd=190, maxhp=40000
        snap = make_snapshot(
            level=18, hp=20000, max_hp=20000, atk=200, defense=200, mdef=500, spd=80, equip={"weapon": None}
        )
        hero = make_hero_from_snapshot(snap, scarlet_db)

        expected = [
            (79, "atk", 10),
            (80, "defense", 10),
            (81, "spd", 5),
            (82, "mdef", 30),
            (83, "max_hp", 1000),
        ]
        for seed_id, attr, inc in expected:
            new_hero, delta = apply_ability_seed(hero, seed_id, scarlet_db)
            assert getattr(new_hero, attr) - getattr(hero, attr) == inc
            assert sum(v for v in delta.values() if isinstance(v, (int, float)) and v > 0) == inc

    def test_ability_seed_clamps_partial_headroom_at_lv2_and_lv6_caps(
        self, scarlet_db
    ):
        from scarlet.universal_rules import apply_ability_seed

        # Lv2 caps: atkmax=6, defmax=6, mdefmax=18, spdmax=5, maxhpmax=1300
        snap_lv2 = make_snapshot(
            level=2, hp=1200, max_hp=1200, atk=5, defense=5, mdef=15, spd=4, equip={"weapon": None}
        )
        h2 = make_hero_from_snapshot(snap_lv2, scarlet_db)
        h2_atk, d_atk = apply_ability_seed(h2, 74, scarlet_db)  # +2 clamped to +1
        assert h2_atk.atk - h2.atk == 1
        assert sum(d_atk.values()) == 1
        h2_mdef, d_mdef = apply_ability_seed(h2, 77, scarlet_db)  # +6 clamped to +3
        assert h2_mdef.mdef - h2.mdef == 3
        assert sum(d_mdef.values()) == 3

        # Lv6 caps: atkmax=24, defmax=24, mdefmax=72, spdmax=14, maxhpmax=4300
        snap_lv6 = make_snapshot(
            level=6, hp=4200, max_hp=4200, atk=20, defense=20, mdef=70, spd=12, equip={"weapon": None}
        )
        h6 = make_hero_from_snapshot(snap_lv6, scarlet_db)
        h6_hp, d_hp = apply_ability_seed(h6, 78, scarlet_db)  # +200 clamped to +100
        assert h6_hp.max_hp - h6.max_hp == 100
        assert sum(d_hp.values()) == 100

    def test_apply_ability_seed_preserves_unrelated_stats_and_immutability(
        self, scarlet_db
    ):
        from scarlet.universal_rules import apply_ability_seed

        snap = make_snapshot(
            level=11, hp=4000, max_hp=4000, atk=40, defense=41, mdef=90, spd=18, equip={"weapon": None}
        )
        hero = make_hero_from_snapshot(snap, scarlet_db)
        new_hero, delta = apply_ability_seed(hero, 74, scarlet_db)

        assert hero.atk == 40
        assert new_hero.atk == 42
        assert new_hero.defense == hero.defense == 41
        assert new_hero.mdef == hero.mdef == 90
        assert new_hero.spd == hero.spd == 18
        assert new_hero.max_hp == hero.max_hp == 4000
        assert sum(delta.values()) == 2

    def test_repeated_seed_application_accumulates_monotonically_to_cap(
        self, scarlet_db
    ):
        from scarlet.universal_rules import apply_ability_seed

        # Lv2 atkmax=6; start at atk=1, apply +2 seed 4 times -> 1, 3, 5, 6, 6
        snap = make_snapshot(
            level=2, hp=1000, max_hp=1000, atk=1, defense=1, mdef=3, spd=1, equip={"weapon": None}
        )
        cur = make_hero_from_snapshot(snap, scarlet_db)
        history = [cur.atk]
        for _ in range(4):
            cur, _ = apply_ability_seed(cur, 74, scarlet_db)
            history.append(cur.atk)
        assert history == [1, 3, 5, 6, 6]


# =============================================================================
# F4: 玲珑魂水 Lv1-8 BP Door Legality & Heal/MP Scaling — 5 tests
# =============================================================================


class TestF04SoulWaterBPDoorLegality:
    def test_soul_water_lv1_to_lv4_exact_spec_and_no_bp_doors(self):
        from scarlet.universal_rules import can_open_door_with_bp, soul_water_capabilities

        # Lv0 (empty / item 89 only) and Lv1-Lv4 must NEVER allow Yellow or Blue BP doors
        for inv in ({}, {89: 1}, {90: 1}, {91: 1}, {92: 1}, {93: 1}):
            assert can_open_door_with_bp(inv, 1, 1, 8) == (False, 0)
            assert can_open_door_with_bp(inv, 2, 1, 8) == (False, 0)

        expected = {
            90: (1, 3, 0.20, 0),
            91: (2, 5, 0.20, 0),
            92: (3, 6, 0.20, 2),
            93: (4, 8, 0.20, 2),
        }
        for item_id, (lv, max_bp, heal_pct, heal_mp) in expected.items():
            spec = soul_water_capabilities({item_id: 1})
            assert spec.level == lv
            assert spec.max_bp == max_bp
            assert abs(spec.heal_pct - heal_pct) < 1e-9
            assert spec.heal_mp == heal_mp
            assert spec.yellow_door_bp_cost is None
            assert spec.blue_door_bp_cost is None
            assert spec.red_door_bp_cost is None
            assert spec.green_door_bp_cost is None

    def test_soul_water_lv5_to_lv6_exact_spec_and_yellow_only_bp(self):
        from scarlet.universal_rules import can_open_door_with_bp, soul_water_capabilities

        for item_id, lv, max_bp in ((94, 5, 9), (95, 6, 11)):
            spec = soul_water_capabilities({item_id: 1})
            assert spec.level == lv
            assert spec.max_bp == max_bp
            assert abs(spec.heal_pct - 0.25) < 1e-9
            assert spec.heal_mp == 2
            assert spec.yellow_door_bp_cost == 1
            assert spec.blue_door_bp_cost is None
            assert spec.red_door_bp_cost is None
            assert spec.green_door_bp_cost is None
            # Blue doors remain strictly forbidden at Lv5-Lv6 even with full BP
            assert can_open_door_with_bp({item_id: 1}, 2, 1, max_bp) == (False, 0)

    def test_soul_water_lv7_to_lv8_exact_spec_and_yellow_blue_bp(self):
        from scarlet.universal_rules import soul_water_capabilities

        spec7 = soul_water_capabilities({96: 1})
        assert (spec7.level, spec7.max_bp, spec7.heal_mp) == (7, 13, 2)
        assert abs(spec7.heal_pct - 0.25) < 1e-9
        assert (spec7.yellow_door_bp_cost, spec7.blue_door_bp_cost) == (1, 3)
        assert spec7.red_door_bp_cost is None and spec7.green_door_bp_cost is None

        spec8 = soul_water_capabilities({97: 1})
        assert (spec8.level, spec8.max_bp, spec8.heal_mp) == (8, 15, 3)
        assert abs(spec8.heal_pct - 0.30) < 1e-9
        assert (spec8.yellow_door_bp_cost, spec8.blue_door_bp_cost) == (1, 3)
        assert spec8.red_door_bp_cost is None and spec8.green_door_bp_cost is None

    def test_can_open_door_with_bp_allows_legal_yellow_and_blue_at_lv5_and_lv7(self):
        from scarlet.universal_rules import can_open_door_with_bp

        assert can_open_door_with_bp({94: 1}, 1, 1, 5) == (True, 1)
        assert can_open_door_with_bp({94: 1}, 1, 3, 5) == (True, 3)
        assert can_open_door_with_bp({96: 1}, 2, 1, 6) == (True, 3)
        assert can_open_door_with_bp({97: 1}, 2, 2, 6) == (True, 6)
        assert can_open_door_with_bp({97: 1}, 1, 2, 10) == (True, 2)

    def test_advisor_and_routes_on_c1_c2_never_propose_bp_doors_at_lv1(
        self, scarlet_db
    ):
        from scarlet.advisor import generate_tactical_advice
        from scarlet.live_save import align_snapshot_to_database
        from scarlet.route_advisor import plan_live_routes

        # C1_Relic at Relic_01 (14, 11) is directly adjacent to yellow_door12 (14, 12)
        # and near yellow_door10 (16, 9); with 0 keys, 3 BP, and Lv1 soul water (item 90),
        # neither advisor nor route_advisor may open a door using Blood Points.
        for map_id, room_id, pos, require_recs in (
            ("C1_Relic", "Relic_01", (14, 11), True),
            ("C2_Temple", "Temple_outside", (17, 19), False),
        ):
            snap = make_challenge_snapshot(
                scarlet_db,
                map_id,
                override_room=room_id,
                override_pos=pos,
                override_items={"1": 0, "2": 0, "3": 0, "4": 0, "89": 1, "90": 1},
                override_blood_point=3,
            )
            residual = align_snapshot_to_database(snap, scarlet_db)
            advice = generate_tactical_advice(
                residual, scarlet_db, top_k=10, include_routes=False
            )
            if require_recs:
                assert len(advice.recommendations) >= 1
            for rec in advice.recommendations:
                if "door" in rec.action_type:
                    assert "血点" not in rec.title
                    assert not rec.metrics.get("uses_blood_point", False)
                    assert not rec.metrics.get("use_bp", False)
                    assert int(rec.metrics.get("bp_cost", 0)) == 0

            bundle = plan_live_routes(
                residual, scarlet_db, top_routes=4, horizon_steps=7, time_budget_ms=400.0
            )
            assert len(bundle.routes) >= 1
            for route in bundle.routes:
                for step in route.steps:
                    if "door" in step.action_type:
                        assert "血点" not in step.cost_summary
                        assert "BP" not in step.cost_summary


# =============================================================================
# F5: 血精石 (hp_pool) Overflow, Withdrawal & Overheal Preservation — 5 tests
# =============================================================================


class TestF05BloodPoolAndOverheal:
    def test_apply_heal_with_blood_pool_banks_overflow_one_to_one(self):
        from scarlet.universal_rules import apply_heal_with_blood_pool

        new_hp, new_pool = apply_heal_with_blood_pool(
            hp=900, max_hp=1000, hp_pool=50, heal_amount=300, has_blood_pool=True
        )
        assert new_hp == 1000
        assert new_pool == 250

    def test_apply_heal_without_blood_pool_discards_overflow(self):
        from scarlet.universal_rules import apply_heal_with_blood_pool

        new_hp, new_pool = apply_heal_with_blood_pool(
            hp=900, max_hp=1000, hp_pool=0, heal_amount=300, has_blood_pool=False
        )
        assert new_hp == 1000
        assert new_pool == 0

    def test_apply_heal_with_c2_vengeance_fill_ratio_049(self):
        from scarlet.universal_rules import apply_heal_with_blood_pool

        # C2_Temple 【复仇】 starts at 1/3000; cap HP at int(3000*0.49)=1470.
        new_hp, new_pool = apply_heal_with_blood_pool(
            hp=1,
            max_hp=3000,
            hp_pool=0,
            heal_amount=2000,
            has_blood_pool=True,
            fill_ratio=0.49,
        )
        assert new_hp == 1470
        assert new_pool == 2000 - (1470 - 1)

    def test_withdraw_blood_pool_restores_up_to_fill_ratio(self):
        from scarlet.universal_rules import withdraw_blood_pool

        new_hp, new_pool, withdrawn = withdraw_blood_pool(
            hp=100, max_hp=3000, hp_pool=2000, fill_ratio=0.49
        )
        assert (new_hp, new_pool, withdrawn) == (1470, 630, 1370)

        # Full fill_ratio=1.0 when pool < missing HP
        hp2, pool2, w2 = withdraw_blood_pool(
            hp=1470, max_hp=3000, hp_pool=630, fill_ratio=1.0
        )
        assert (hp2, pool2, w2) == (2100, 0, 630)

    def test_overheal_preserved_on_c4_c5_c6_heal_banking(self):
        from scarlet.universal_rules import apply_heal_with_blood_pool

        # Real C4/C5/C6 overheal starts
        for cur_hp, max_hp in ((11742, 11400), (26730, 24300), (37141, 27900)):
            new_hp, new_pool = apply_heal_with_blood_pool(
                hp=cur_hp,
                max_hp=max_hp,
                hp_pool=100,
                heal_amount=500,
                has_blood_pool=True,
            )
            assert new_hp == cur_hp
            assert new_pool == 600


# =============================================================================
# F6: Expanded Universal Combat, Unique Equips, Allied-Unit Filter & Save — 5 tests
# =============================================================================


class TestF06UniversalCombatAndSaveSchema:
    def test_is_allied_unit_identifies_all_c6_ally_markers_and_rejects_hostiles(
        self, scarlet_db
    ):
        from scarlet.universal_rules import is_allied_unit

        c6 = load_level_by_id(scarlet_db, "C6_Juggernaut")
        ally_count = 0
        for room in c6["rooms"].values():
            for mob in room.get("monsters", []):
                skills = list((mob.get("skills") or {}).keys())
                if str(mob.get("event", "")).startswith("friend"):
                    assert is_allied_unit(skills) is True
                    ally_count += 1
        assert ally_count == 83

        assert is_allied_unit(["列阵之军", "烈火强袭"]) is False
        assert is_allied_unit(["以太涸绝阵", "炼金矩阵"]) is False
        assert is_allied_unit(["奇点炸裂", "长河虚像"]) is False

    def test_universal_combat_models_ether_drain_immortal_body_and_c2_c5_skills(
        self, scarlet_db
    ):
        from scarlet.universal_rules import assess_monster_combat, simulate_universal_battle

        snap = make_snapshot(
            level=11, hp=6500, max_hp=6500, atk=200, defense=120, mdef=200, spd=30, equip={"weapon": None}
        )
        hero = make_hero_from_snapshot(snap, scarlet_db)

        normal_mob = {
            "event": "m_norm",
            "enemy_id": 1,
            "name": "普通怪",
            "pos": [1, 1],
            "hp": 100,
            "atk": 50,
            "def": 10,
            "spd": 10,
            "mp": 0,
            "exp": 1,
            "gold": 1,
            "skills": {},
        }
        ether_mob = dict(normal_mob, event="m_ether", skills={"以太涸绝阵": ""})
        assess_norm = assess_monster_combat(hero, normal_mob, room_id="R1", evaluate_q_chip=False)
        assess_ether = assess_monster_combat(hero, ether_mob, room_id="R1", evaluate_q_chip=False)
        assert assess_ether.post_battle_mp_gain == assess_norm.post_battle_mp_gain - 1

        # 不灭之躯 caps hero's normal attack final damage to 1 per hit.
        immortal_enemy = {
            "hp": 5,
            "attack": 100,
            "defense": 0,
            "speed": 50,
            "mp": 0,
            "traits": ["不灭之躯"],
            "skills": {"不灭之躯": "0"},
        }
        loss_immortal = simulate_universal_battle(
            hero_atk=500,
            hero_def=0,
            hero_shield=0,
            hero_speed=10,
            enemy=immortal_enemy,
        )
        # Takes 5 hero hits to kill 5 HP enemy (capped at 1 dmg/hit), so enemy hits multiple times.
        assert loss_immortal is not None and loss_immortal >= 300

    def test_compute_hero_effective_stats_parses_unique_equips_and_extended_equip_arr(
        self, scarlet_db
    ):
        from scarlet.universal_rules import compute_hero_effective_stats

        # Equip 69 (轻灵便鞋 SPD+6, SPDPER+0.08), 89 (神月镜盾 PHYDAMRES 10, MAGDAMRES 15),
        # 96 (魔核之心 MAXSP+6), 127 (暗影魔珠 ATKPER+0.2, DEFPER+0.25, MDEFEFFECT+0.6)
        base_snap = make_snapshot(
            level=18,
            hp=20000,
            max_hp=20000,
            mp=10,
            max_mp=10,
            atk=200,
            defense=200,
            mdef=400,
            spd=100,
            equip={"weapon": None, "jewery_1": None, "jewery_2": None, "jewery_3": None, "jewery_4": None},
        )
        geared_snap = make_snapshot(
            level=18,
            hp=20000,
            max_hp=20000,
            mp=10,
            max_mp=10,
            atk=200,
            defense=200,
            mdef=400,
            spd=100,
            equip={"weapon": None, "jewery_1": "69", "jewery_2": "89", "jewery_3": "96", "jewery_4": "127"},
        )
        base_h = compute_hero_effective_stats(base_snap, scarlet_db)
        geared_h = compute_hero_effective_stats(geared_snap, scarlet_db)

        assert geared_h.spd > base_h.spd
        assert geared_h.max_mp >= base_h.max_mp + 6
        assert geared_h.phys_res > base_h.phys_res
        assert geared_h.mag_res > base_h.mag_res
        assert geared_h.shield_effect_mult > base_h.shield_effect_mult

    def test_live_save_snapshot_exposes_equip_pool_formulas_talent_point_hp_pool(self):
        snap = make_snapshot(
            level=13,
            hp=9000,
            max_hp=11400,
            hp_pool=4321,
            talent_point=17,
            max_talent_point=45,
            equip={"weapon": "8", "jewery_1": "69"},
            equip_pool={"5": 1, "8": 1, "69": 1, "96": 1},
            formulas=[38, 45, 64],
        )
        assert sorted(snap.equip_pool) == [5, 8, 69, 96]
        assert all(isinstance(x, int) for x in snap.equip_pool)
        assert list(snap.formulas) == [38, 45, 64]
        assert all(isinstance(x, int) for x in snap.formulas)
        assert snap.talent_point == 17
        assert snap.max_talent_point == 45
        assert snap.hp_pool == 4321

    def test_advisor_and_routes_on_c6_juggernaut_never_target_allied_units(
        self, scarlet_db
    ):
        from scarlet.advisor import generate_tactical_advice
        from scarlet.live_save import align_snapshot_to_database
        from scarlet.route_advisor import plan_live_routes
        from scarlet.universal_rules import is_allied_unit

        c6 = load_level_by_id(scarlet_db, "C6_Juggernaut")
        ally_names = {
            mob["name"]
            for room in c6["rooms"].values()
            for mob in room.get("monsters", [])
            if is_allied_unit(list((mob.get("skills") or {}).keys()))
        }
        assert len(ally_names) == 10

        # Juggernaut-03 (16, 1) has 7 allies (incl. directly adjacent friend13 at (16, 2))
        # plus 5 hostile enemies, producing live recommendations and >= 1 feasible routes.
        snap = make_challenge_snapshot(
            scarlet_db,
            "C6_Juggernaut",
            override_room="Juggernaut-03",
            override_pos=(16, 1),
        )
        residual = align_snapshot_to_database(snap, scarlet_db)
        report = generate_tactical_advice(
            residual, scarlet_db, top_k=12, include_routes=False
        )
        assert len(report.recommendations) >= 1
        for rec in report.recommendations:
            if is_combat_action_type(rec.action_type):
                for ally_name in ally_names:
                    assert ally_name not in rec.title

        bundle = plan_live_routes(
            residual, scarlet_db, top_routes=4, horizon_steps=6, time_budget_ms=400.0
        )
        assert len(bundle.routes) >= 1
        for route in bundle.routes:
            assert route.replay_valid is True
            for step in route.steps:
                if is_combat_action_type(step.action_type):
                    for ally_name in ally_names:
                        assert ally_name not in step.title


# =============================================================================
# F7: Ability Door Classification & No-Late-Skim Dominance Pruning — 5 tests
# =============================================================================


class TestF07AbilityDoorClassificationAndDominance:
    def test_classify_door_identifies_c1_ability_doors_with_stat_gain_summary(
        self, scarlet_db
    ):
        from scarlet.key_planner import classify_door

        # Dual-mode BFS zero-ambiguity 1-tile pure stat pockets:
        # Temple_Boss_01/yellow_door20 (2Y -> ATK+128) & yellow_door19 (2Y -> DEF+128)
        room_boss = get_room_context(scarlet_db, "C2_Temple", "Temple_Boss_01")
        cls1 = classify_door("yellow_door20", room_boss)
        assert cls1.kind == "ability_door"
        assert isinstance(cls1.stat_gain_summary, dict)
        assert sum(cls1.stat_gain_summary.values()) > 0

        cls2 = classify_door("yellow_door19", room_boss)
        assert cls2.kind == "ability_door"
        assert isinstance(cls2.stat_gain_summary, dict)
        assert sum(cls2.stat_gain_summary.values()) > 0

    def test_classify_door_identifies_mandatory_progression_door(self, scarlet_db):
        from scarlet.key_planner import classify_door

        # C1_Relic/Relic_14/red_door (1R -> 2-tile pocket with ONLY teleport -> Relic_18)
        room_14 = get_room_context(scarlet_db, "C1_Relic", "Relic_14")
        cls_red = classify_door("red_door", room_14)
        assert cls_red.kind == "mandatory_progression"

    def test_classify_door_identifies_resource_key_exchange_and_symmetric_entry(
        self, scarlet_db
    ):
        from scarlet.key_planner import classify_door

        # 1-tile pure HP+200 pocket
        room_01 = get_room_context(scarlet_db, "C1_Relic", "Relic_01")
        cls_res = classify_door("yellow_door12", room_01)
        assert cls_res.kind == "resource_door"

        # 2-tile pure 3Y -> 1B pocket
        room_12_1 = get_room_context(scarlet_db, "C1_Relic", "Relic_12_1")
        cls_ex = classify_door("yellow_door9", room_12_1)
        assert cls_ex.kind == "key_exchange_pocket"
        assert isinstance(cls_ex.key_pocket_delta, dict)
        assert len(cls_ex.key_pocket_delta) > 0

        # Wall-enclosed 1-tile chamber (15, 14) bounded by exact 1Y pair yellow_door13 & yellow_door14
        room_boss2 = get_room_context(scarlet_db, "C1_Relic", "Relic_Boss_02")
        cls_sym_a = classify_door("yellow_door13", room_boss2)
        cls_sym_b = classify_door("yellow_door14", room_boss2)
        assert cls_sym_a.kind == "symmetric_entry"
        assert cls_sym_b.kind == "symmetric_entry"

    def test_ability_door_dominance_prunes_skipped_door_after_combat(self):
        from scarlet.key_planner import AbilityDoorDominanceTracker

        d_open = "Relic_01:yellow_door10"
        d_skip = "Relic_01:yellow_door11"
        tracker = AbilityDoorDominanceTracker(
            initially_openable=frozenset({d_open, d_skip}),
            declined_ability_doors=frozenset(),
        )
        assert tracker.is_pruned(d_open) is False
        assert tracker.is_pruned(d_skip) is False

        # Suppose d_open was already opened before combat, while d_skip remained openable and skipped.
        after_combat = tracker.mark_skipped_after_combat([d_skip])
        assert after_combat.is_pruned(d_skip) is True
        assert after_combat.is_pruned(d_open) is False

    def test_ability_door_dominance_tracker_is_immutable_and_selective(self):
        from scarlet.key_planner import AbilityDoorDominanceTracker

        d1 = "Relic_01:yellow_door10"
        d_later = "Relic_05:yellow_door13"
        t0 = AbilityDoorDominanceTracker(
            initially_openable=frozenset({d1}),
            declined_ability_doors=frozenset(),
        )
        t1 = t0.mark_skipped_after_combat([d1])
        # Original tracker must not be mutated
        assert t0.is_pruned(d1) is False
        assert t1.is_pruned(d1) is True
        # Unseen / later-revealed ability door is not pruned before it is skipped
        assert t1.is_pruned(d_later) is False


# =============================================================================
# F8: Per-Map Key Color Exchange Policy Registry — 5 tests
# =============================================================================


class TestF08KeyExchangePolicyRegistry:
    def test_clocktower_c4_and_m21_allow_repeatable_yb_exchange(self, scarlet_db):
        from scarlet.key_planner import get_map_key_exchange_policy

        for map_id in ("C4_Clocktower", "M21_Clocktower"):
            policy = get_map_key_exchange_policy(map_id, scarlet_db)
            assert policy.map_id == map_id
            assert policy.allows_arbitrary_exchange is True
            assert policy.npc_room == "Clocktower-08"
            assert tuple(policy.npc_pos) == (16, 10)
            assert len(policy.rules) >= 2
            key_pairs = {(r.give_key_id, r.recv_key_id) for r in policy.rules}
            assert (1, 2) in key_pairs and (2, 1) in key_pairs
            assert all(r.repeatable is True for r in policy.rules)

    def test_juggernaut_c6_and_m34_allow_repeatable_yb_exchange(self, scarlet_db):
        from scarlet.key_planner import get_map_key_exchange_policy

        for map_id in ("C6_Juggernaut", "M34_Juggernaut"):
            policy = get_map_key_exchange_policy(map_id, scarlet_db)
            assert policy.map_id == map_id
            assert policy.allows_arbitrary_exchange is True
            assert policy.npc_room == "Juggernaut-03"
            assert tuple(policy.npc_pos) == (8, 2)
            assert len(policy.rules) >= 2
            key_pairs = {(r.give_key_id, r.recv_key_id) for r in policy.rules}
            assert (1, 2) in key_pairs and (2, 1) in key_pairs
            assert all(r.repeatable is True for r in policy.rules)

    def test_m15_witch_forest_has_key_to_gold_only_policy(self, scarlet_db):
        from scarlet.key_planner import get_map_key_exchange_policy

        policy = get_map_key_exchange_policy("M15_WitchForest", scarlet_db)
        assert policy.map_id == "M15_WitchForest"
        assert policy.allows_arbitrary_exchange is False
        assert policy.npc_room == "WitchForest-house"
        assert tuple(policy.npc_pos) == (7, 11)
        assert len(policy.rules) >= 1
        for rule in policy.rules:
            assert rule.recv_key_id is None
            assert rule.recv_gold > 0

    def test_c1_c2_c3_c5_forbid_arbitrary_key_exchange(self, scarlet_db):
        from scarlet.key_planner import get_map_key_exchange_policy

        for map_id in ("C1_Relic", "C2_Temple", "C3_AlchemistTower", "C5_Trials5"):
            policy = get_map_key_exchange_policy(map_id, scarlet_db)
            assert policy.map_id == map_id
            assert policy.allows_arbitrary_exchange is False
            assert policy.rules == []

    def test_exhaustive_registry_across_all_index_maps_matches_audited_rules(
        self, scarlet_db
    ):
        from scarlet.key_planner import get_map_key_exchange_policy

        all_maps = iter_all_map_ids(scarlet_db)
        assert len(all_maps) >= 44

        arbitrary_maps = set()
        coin_exchange_maps = set()
        for map_id in all_maps:
            policy = get_map_key_exchange_policy(map_id, scarlet_db)
            if policy.allows_arbitrary_exchange:
                arbitrary_maps.add(map_id)
            elif policy.rules:
                coin_exchange_maps.add(map_id)

        assert arbitrary_maps == {
            "C4_Clocktower",
            "M21_Clocktower",
            "C6_Juggernaut",
            "M34_Juggernaut",
        }
        assert coin_exchange_maps == {"M15_WitchForest"}


# =============================================================================
# F9: Story Mode Equipment Build Optimizer (出装规划) — 5 tests
# =============================================================================


class TestF09StoryEquipmentBuildOptimizer:
    def test_unique_equip_categories_exposes_all_six_categories(self):
        from scarlet.story_planner import UNIQUE_EQUIP_CATEGORIES

        expected = {"鞋类", "魔盾类", "挂坠类", "魔药类", "钥匙盒类", "传奇级别"}
        assert set(UNIQUE_EQUIP_CATEGORIES) == expected

    def test_story_planner_recommends_valid_weapon_and_non_conflicting_accessories(
        self, scarlet_db
    ):
        from scarlet.story_planner import plan_story_loadout_and_points

        equips = scarlet_db.get_codex("equips")["entries"]
        snap = make_story_snapshot(
            scarlet_db,
            "M21_Clocktower",
            gold=15000,
            talent_point=20,
            weapon="8",
            accessories=["59", "66"],
            equip_pool=[5, 8, 9, 59, 69, 83, 66, 85, 89, 94, 96],
        )
        plan = plan_story_loadout_and_points(
            snap, "M21_Clocktower", scarlet_db, sell_refund_ratio=0.50
        )
        as_dict = plan.to_dict()
        # Verify JSON serializable and all required fields present
        json.dumps(as_dict, ensure_ascii=False)
        for key in STORY_PLAN_REQUIRED_KEYS:
            assert key in as_dict

        weapon_id = extract_equip_id(plan.recommended_weapon)
        assert equips[str(weapon_id)]["equipType"] == 10

        assert len(plan.recommended_accessories) <= 4
        seen_unique_labels: set[int] = set()
        unique_label_ids = {7, 11, 12, 13, 14}
        legendary_count = 1 if equips[str(weapon_id)]["equipLevel"] == 5 else 0
        for acc in plan.recommended_accessories:
            aid = extract_equip_id(acc)
            entry = equips[str(aid)]
            assert entry["equipType"] == 11
            for lbl in entry.get("equipLabel", []):
                if lbl in unique_label_ids:
                    assert lbl not in seen_unique_labels, (
                        f"Duplicate unique accessory label {lbl} in {plan.recommended_accessories}"
                    )
                    seen_unique_labels.add(lbl)
            if entry["equipLevel"] == 5:
                legendary_count += 1
        assert legendary_count <= 1

    def test_story_planner_records_zero_loss_additive_upgrade_craft(self, scarlet_db):
        from scarlet.story_planner import plan_story_loadout_and_points

        # Owning 5 (制式铁剑 250G) + materials for F38 (5 -> 8 夜焰 2400G) and F19 (59 -> 69 轻灵便鞋)
        snap = make_story_snapshot(
            scarlet_db,
            "M08_Trials1",
            level=6,
            gold=5000,
            talent_point=10,
            weapon="5",
            accessories=["59"],
            equip_pool=[5, 59],
            items={"1": 2, "35": 4, "36": 4, "44": 4, "10": 1, "89": 1, "94": 1},
            formulas=[38, 45, 19],
        )
        plan = plan_story_loadout_and_points(
            snap, "M08_Trials1", scarlet_db, sell_refund_ratio=0.50
        )
        upgrade_steps = [
            s for s in plan.craft_or_reforge_steps if extract_step_kind(s) == "upgrade_craft"
        ]
        assert len(upgrade_steps) >= 1
        for step in upgrade_steps:
            assert int(step.get("gold_lost", 0)) == 0

    def test_story_planner_recognizes_zero_gold_recast_reforge(self, scarlet_db):
        from scarlet.story_planner import plan_story_loadout_and_points

        # Strictly Pareto-dominant 0-gold 1-hop recast F70: 154 (收割, 33+3% ATK, no MAXHP, no 【血族】)
        # -> 9 (赤红怒号, 36 ATK, +1500 MAXHP, 【威压】+【血族】) at gold=0.
        snap_f70 = make_story_snapshot(
            scarlet_db,
            "M15_WitchForest",
            level=9,
            atk=40,
            gold=0,
            talent_point=0,
            weapon="154",
            accessories=["162"],
            equip_pool=[154, 162],
            talents={"2": 2, "3": 2, "8": 2},
            formulas=[70, 71],
        )
        plan = plan_story_loadout_and_points(
            snap_f70, "M15_WitchForest", scarlet_db, sell_refund_ratio=0.50, budget_gold=0
        )
        recast_steps = [
            s for s in plan.craft_or_reforge_steps if extract_step_kind(s) == "recast_reforge"
        ]
        assert len(recast_steps) >= 1, (
            f"Expected 0-gold F70 recast (154 -> 9), got steps={plan.craft_or_reforge_steps}"
        )
        for step in recast_steps:
            assert extract_step_gold_cost(step) == 0
            assert int(step.get("gold_lost", 0)) == 0
        assert extract_equip_id(plan.recommended_weapon) == 9
        assert not any(
            extract_step_kind(s) == "sell_with_loss" and extract_equip_id(s, default=-1) == 154
            for s in plan.craft_or_reforge_steps
        )

        # Companion guard on F64 (8 -> 16): never sells 8 at a loss when 0-gold recast exists
        snap_f64 = make_story_snapshot(
            scarlet_db,
            "M15_WitchForest",
            level=9,
            gold=0,
            talent_point=0,
            weapon="8",
            accessories=["59"],
            equip_pool=[8, 59],
            talents={"15": 2, "17": 2, "19": 2},
            formulas=[64],
        )
        plan_f64 = plan_story_loadout_and_points(
            snap_f64, "M15_WitchForest", scarlet_db, sell_refund_ratio=0.50, budget_gold=0
        )
        for step in plan_f64.craft_or_reforge_steps:
            kind = extract_step_kind(step)
            if kind == "recast_reforge":
                assert extract_step_gold_cost(step) == 0
                assert int(step.get("gold_lost", 0)) == 0
            elif kind == "sell_with_loss":
                assert extract_equip_id(step, default=-1) != 8

    def test_story_planner_accounts_for_sell_loss_food_buffs_and_vampire_synergy(
        self, scarlet_db
    ):
        from scarlet.story_planner import plan_story_loadout_and_points

        equips = scarlet_db.get_codex("equips")["entries"]
        items_codex = scarlet_db.get_codex("items")["entries"]
        # Watertight F122 (9 + 66 -> 10 血色新月, Gold=8920) scenario:
        # Lv13 capped stats prevent seed spending; gold=7500 leaves 1420G shortfall that ONLY
        # selling unused 25 (暴君, 4900G) covers:
        #   at 0.50: refund=2450G, gold_lost=2450G -> 1030G left for food buffs
        #   at 0.70: refund=3430G, gold_lost=1470G -> 2010G left for food buffs
        snap = make_story_snapshot(
            scarlet_db,
            "M21_Clocktower",
            level=13,
            atk=150,
            defense=150,
            mdef=450,
            spd=56,
            max_hp=12600,
            hp=12600,
            gold=7500,
            talent_point=0,
            weapon="9",
            accessories=["162", "164"],
            equip_pool=[9, 25, 66, 162, 164],
            items={"51": 1, "38": 2, "46": 1, "1": 2, "10": 1, "89": 1, "94": 1},
            talents={"2": 2, "3": 2, "8": 2},
            formulas=[122],
        )
        plan_50 = plan_story_loadout_and_points(
            snap, "M21_Clocktower", scarlet_db, sell_refund_ratio=0.50, budget_gold=7500
        )
        plan_70 = plan_story_loadout_and_points(
            snap, "M21_Clocktower", scarlet_db, sell_refund_ratio=0.70, budget_gold=7500
        )

        # Non-vacuous sell_with_loss and sell_refund_ratio sensitivity (0.50 vs 0.70)
        sell_50 = [
            s for s in plan_50.craft_or_reforge_steps if extract_step_kind(s) == "sell_with_loss"
        ]
        sell_70 = [
            s for s in plan_70.craft_or_reforge_steps if extract_step_kind(s) == "sell_with_loss"
        ]
        assert len(sell_50) >= 1 and len(sell_70) >= 1, (
            f"Expected sell_with_loss to fund F122 shortfall; sell_50={sell_50}, sell_70={sell_70}"
        )
        for ratio, steps in ((0.50, sell_50), (0.70, sell_70)):
            for step in steps:
                lost = int(step.get("gold_lost", 0))
                assert lost > 0
                eid = extract_equip_id(step, default=-1)
                if str(eid) in equips and int(equips[str(eid)].get("equipPrice", 0)) > 0:
                    price = int(equips[str(eid)]["equipPrice"])
                    expected_lost = price - int(price * ratio)
                    assert abs(lost - expected_lost) <= 1

        lost_50 = sum(int(s.get("gold_lost", 0)) for s in sell_50)
        lost_70 = sum(int(s.get("gold_lost", 0)) for s in sell_70)
        assert lost_50 > lost_70 > 0, (
            f"Higher refund ratio 0.70 must incur strictly less gold_lost than 0.50: {lost_50} vs {lost_70}"
        )

        # Non-vacuous food buffs (never item 62 黑光发生器)
        assert len(plan_50.food_buffs) >= 1, (
            f"Expected leftover gold (~1030G) to buy >= 1 pre-campaign food buff; got {plan_50.food_buffs}"
        )
        for fb in plan_50.food_buffs:
            fid = extract_item_id(fb)
            assert fid != 62
            assert fid in VALID_FOOD_BUFF_IDS

        # Verify 【血族】 synergy equips (label 9) are favored in loadout
        chosen_ids = [extract_equip_id(plan_50.recommended_weapon)] + [
            extract_equip_id(a) for a in plan_50.recommended_accessories
        ]
        vampire_selected = [
            eid for eid in chosen_ids if 9 in equips[str(eid)].get("equipLabel", [])
        ]
        assert len(vampire_selected) >= 2

        # Budget cross-check against actual craft/seed/food sums
        eff_50, ref_50, _ = extract_budget_total_spent(plan_50, items_codex)
        eff_70, ref_70, _ = extract_budget_total_spent(plan_70, items_codex)
        assert eff_50 <= 7500 + ref_50
        assert eff_70 <= 7500 + ref_70


# =============================================================================
# F10: Story Mode Ability & Talent Point Planner (能力点规划) — 5 tests
# =============================================================================


class TestF10StoryAbilityAndTalentPlanner:
    def test_talent_allocations_respect_budget_and_tree_prerequisites(self, scarlet_db):
        from scarlet.story_planner import plan_story_loadout_and_points

        talents_codex = scarlet_db.get_codex("talents")["entries"]
        snap = make_story_snapshot(
            scarlet_db, "M21_Clocktower", level=13, gold=12000, talent_point=24
        )
        plan = plan_story_loadout_and_points(snap, "M21_Clocktower", scarlet_db)

        assert len(plan.talent_allocations) >= 1
        total_pts = 0
        # Track points per (tree_key, tier_level), seeded with any pre-existing snap.talents
        tree_tier_pts: dict[tuple[int, int], dict[int, int]] = {}
        for tid_raw, state in (snap.talents or {}).items():
            t_str = str(tid_raw)
            if t_str in talents_codex and int(state) > 0:
                te = talents_codex[t_str]
                tkey = (int(te["talentFatherTree"]), int(te["talentSonTree"]))
                lv = int(te["talentLevel"])
                pts = lv if int(state) == 1 else 3 * lv
                tree_tier_pts.setdefault(tkey, {})
                tree_tier_pts[tkey][lv] = tree_tier_pts[tkey].get(lv, 0) + pts

        for alloc in plan.talent_allocations:
            tid = str(extract_talent_id(alloc))
            assert tid in talents_codex
            t_entry = talents_codex[tid]
            cost = extract_talent_points(alloc)
            assert cost > 0
            total_pts += cost
            tkey = (int(t_entry["talentFatherTree"]), int(t_entry["talentSonTree"]))
            lv = int(t_entry["talentLevel"])
            tree_tier_pts.setdefault(tkey, {})
            tree_tier_pts[tkey][lv] = tree_tier_pts[tkey].get(lv, 0) + cost

        assert total_pts <= 24
        # Strict lower-tier prerequisite invariant: for every allocated talent at tier L > 1,
        # points in strictly lower tiers (< L) of the same tree must satisfy talentTree req.
        for alloc in plan.talent_allocations:
            tid = str(extract_talent_id(alloc))
            t_entry = talents_codex[tid]
            tier_l = int(t_entry["talentLevel"])
            req = int(t_entry["talentTree"])
            tkey = (int(t_entry["talentFatherTree"]), int(t_entry["talentSonTree"]))
            strict_lower_pts = sum(
                pts for lv, pts in tree_tier_pts.get(tkey, {}).items() if lv < tier_l
            )
            assert strict_lower_pts >= req, (
                f"Talent {tid} (Lv{tier_l}) requires {req} strictly-lower-tier pts in {tkey}, "
                f"got {strict_lower_pts} (per-tier={tree_tier_pts.get(tkey, {})})"
            )

    def test_talent_allocations_never_select_conflicting_or_dual_awakening_talents(
        self, scarlet_db
    ):
        from scarlet.story_planner import plan_story_loadout_and_points

        talents_codex = scarlet_db.get_codex("talents")["entries"]
        snap = make_story_snapshot(
            scarlet_db, "M34_Juggernaut", level=18, gold=40000, talent_point=100, max_talent_point=100
        )
        plan = plan_story_loadout_and_points(snap, "M34_Juggernaut", scarlet_db)

        chosen_ids = {extract_talent_id(a) for a in plan.talent_allocations}
        assert len(chosen_ids & AWAKENING_TALENT_IDS) <= 1
        for tid in chosen_ids:
            conflicts = talents_codex[str(tid)].get("talentConflict") or []
            for group in conflicts:
                if isinstance(group, list):
                    for cid in group:
                        assert int(cid) not in chosen_ids
                elif isinstance(group, int):
                    assert group not in chosen_ids

    def test_m43_bloodtower_banality_of_evil_triggers_awakening_mastery(
        self, scarlet_db
    ):
        from scarlet.story_planner import plan_story_loadout_and_points

        # 60 talent points is enough for 42 pts in one branch + Awakening mastery (精通).
        snap = make_story_snapshot(
            scarlet_db,
            "M43_Bloodtower",
            level=22,
            gold=80000,
            talent_point=60,
            max_talent_point=60,
            weapon="12",
            equip_pool=[12, 15, 69, 89, 106, 121],
        )
        plan = plan_story_loadout_and_points(snap, "M43_Bloodtower", scarlet_db)
        assert_awakening_mastered(plan.talent_allocations)

    def test_ability_seed_purchases_stay_within_levels_json_caps(self, scarlet_db):
        from scarlet.story_planner import plan_story_loadout_and_points

        lvl_entry = scarlet_db.get_codex("levels")["entries"]["9"]
        snap = make_story_snapshot(
            scarlet_db,
            "M15_WitchForest",
            level=9,
            gold=30000,
            talent_point=15,
            atk=40,
            defense=40,
            mdef=120,
            spd=20,
            max_hp=6500,
            formulas=[],
        )
        plan = plan_story_loadout_and_points(snap, "M15_WitchForest", scarlet_db)
        assert_seed_purchases_obey_level_caps(
            plan,
            {"atk": 40, "def": 40, "mdef": 120, "spd": 20, "max_hp": 6500},
            lvl_entry,
            require_non_empty=True,
        )

    def test_gold_budget_breakdown_never_overspends_and_projects_hp_saved(
        self, scarlet_db
    ):
        from scarlet.story_planner import plan_story_loadout_and_points

        budget = 12000
        items_codex = scarlet_db.get_codex("items")["entries"]
        snap = make_story_snapshot(
            scarlet_db, "M21_Clocktower", level=13, gold=budget, talent_point=18
        )
        plan = plan_story_loadout_and_points(
            snap, "M21_Clocktower", scarlet_db, budget_gold=budget
        )
        bd = plan.gold_budget_breakdown
        assert isinstance(bd, dict) and len(bd) > 0
        effective_spent, sell_refund, _ = extract_budget_total_spent(plan, items_codex)
        assert effective_spent <= budget + sell_refund
        assert isinstance(plan.projected_hp_saved, int)
        assert plan.projected_hp_saved >= 0


# =============================================================================
# F11: Challenge Mode Deep Python Solver — 5 tests
# =============================================================================


class TestF11ChallengeDeepPythonSolver:
    def test_solve_challenge_python_c1_relic_returns_replay_valid_result(self):
        from scarlet.challenge_solver import ChallengeSolveResult, solve_challenge_python

        res = solve_challenge_python(
            "C1_Relic", beam_width=32, max_steps=600, time_budget_s=8.0
        )
        assert isinstance(res, ChallengeSolveResult)
        assert res.map_id == "C1_Relic"
        assert res.backend == "python"
        assert res.status in ("CLEARED", "PARTIAL", "INFEASIBLE")
        assert res.replay_valid is True
        assert res.remaining_hp > 0
        assert res.steps > 0
        assert res.states_expanded > 0
        assert res.elapsed_ms >= 0.0
        assert isinstance(res.actions, list) and len(res.actions) > 0

    def test_solve_challenge_python_c1_beats_legacy_57_monster_stall(self):
        from scarlet.challenge_solver import solve_challenge_python

        res = solve_challenge_python(
            "C1_Relic", beam_width=48, max_steps=1200, time_budget_s=10.0
        )
        assert res.replay_valid is True
        assert res.victory is True or res.exp_monsters_killed > 57, (
            f"Deep Python solver did not beat legacy 57/214 stall: killed={res.exp_monsters_killed}, victory={res.victory}"
        )

    def test_solve_challenge_python_zero_illegal_bp_doors_and_zero_mid_stage_levelups(
        self,
    ):
        from scarlet.challenge_solver import solve_challenge_python

        res = solve_challenge_python(
            "C1_Relic", beam_width=24, max_steps=400, time_budget_s=5.0
        )
        assert res.replay_valid is True
        for act in res.actions:
            act_str = json.dumps(act, ensure_ascii=False)
            assert_no_illegal_bp_action(act)
            assert "level_up" not in extract_step_kind(act)
            assert "冲级" not in act_str

    def test_solve_challenge_python_tracks_ability_door_dominance_pruning(self):
        from scarlet.challenge_solver import solve_challenge_python

        res = solve_challenge_python(
            "C1_Relic", beam_width=32, max_steps=500, time_budget_s=6.0
        )
        assert res.replay_valid is True
        assert isinstance(res.pruned_late_ability_doors, int)
        assert res.pruned_late_ability_doors >= 0

    def test_solve_challenge_python_runs_cleanly_on_c2_c5_c6(self):
        from scarlet.challenge_solver import solve_challenge_python

        for map_id in ("C2_Temple", "C5_Trials5", "C6_Juggernaut"):
            res = solve_challenge_python(
                map_id, beam_width=16, max_steps=150, time_budget_s=2.5
            )
            assert res.map_id == map_id
            assert res.backend == "python"
            assert res.replay_valid is True
            assert res.remaining_hp > 0
            assert all(int(v) >= 0 for v in res.remaining_keys.values())
            assert res.total_remaining_keys == sum(
                int(v) for v in res.remaining_keys.values()
            )


# =============================================================================
# F12: Non-Overwriting Rust Universal Macro Solver & Comparison — 5 tests
# =============================================================================


class TestF12RustUniversalMacroSolverAndComparison:
    def test_solve_challenge_rust_c1_relic_returns_replay_valid_result(self):
        from scarlet.challenge_solver import ChallengeSolveResult, solve_challenge_rust

        res = solve_challenge_rust(
            "C1_Relic", beam_width=128, max_steps=1200, time_budget_s=8.0
        )
        assert isinstance(res, ChallengeSolveResult)
        assert res.map_id == "C1_Relic"
        assert res.backend == "rust"
        assert res.replay_valid is True
        assert res.states_expanded > 0
        assert res.max_depth > 0
        assert res.remaining_hp > 0

    def test_solve_challenge_auto_selects_rust_when_available(self):
        from scarlet import rust_bridge
        from scarlet.challenge_solver import solve_challenge

        assert rust_bridge.HAS_SCARLET_RUST is True
        res = solve_challenge(
            "C1_Relic", backend="auto", beam_width=64, max_steps=400, time_budget_s=5.0
        )
        assert res.backend == "rust"
        assert res.replay_valid is True
        assert res.remaining_hp > 0

    def test_scarlet_disable_rust_env_falls_back_to_python_in_subprocess(self):
        env = os.environ.copy()
        env["SCARLET_DISABLE_RUST"] = "1"
        env["PYTHONPATH"] = str(REPO_ROOT)
        code = (
            "import json\n"
            "from scarlet import rust_bridge\n"
            "from scarlet.challenge_solver import solve_challenge\n"
            "res = solve_challenge('C1_Relic', backend='auto', beam_width=12, max_steps=80, time_budget_s=3.0)\n"
            "print(json.dumps({'has_rust': rust_bridge.HAS_SCARLET_RUST, 'backend': res.backend, 'replay_valid': res.replay_valid, 'hp': res.remaining_hp}))\n"
        )
        out = subprocess.check_output(
            [sys.executable, "-c", code],
            cwd=str(REPO_ROOT),
            env=env,
            text=True,
            timeout=30,
        )
        payload = json.loads(out.strip().splitlines()[-1])
        assert payload["has_rust"] is False
        assert payload["backend"] == "python"
        assert payload["replay_valid"] is True
        assert payload["hp"] > 0

    def test_compare_python_vs_rust_reports_parity_and_metrics(self):
        from scarlet.challenge_solver import compare_python_vs_rust

        rows = compare_python_vs_rust(
            ["C1_Relic"], beam_width=32, max_steps=250, time_budget_s=4.0
        )
        validate_compare_python_vs_rust_rows(rows, ["C1_Relic"])

    def test_legacy_python_solvers_coexist_intact_alongside_new_solvers(self):
        from scarlet.challenge_solver import solve_challenge_python
        from scarlet.cradle_full_solver import load_c1_relic_map, solve_cradle_full_map
        from scarlet.route_advisor import plan_live_routes
        from scarlet.solver import oracle_enumerate, replay_actions, solve_exact

        assert callable(solve_challenge_python)
        assert callable(solve_cradle_full_map)
        assert callable(plan_live_routes)
        assert callable(solve_exact)
        assert callable(replay_actions)
        assert callable(oracle_enumerate)

        c1_map = load_c1_relic_map()
        assert c1_map.start_room == "Relic_00"
        legacy_res = solve_cradle_full_map(max_iterations=300)
        assert legacy_res.replay_valid is True


# =============================================================================
# F13: Advisor / Companion /api/scarlet/story_plan / Backend / Isolation — 5 tests
# =============================================================================


class TestF13AdvisorCompanionBackendAndIsolation:
    def test_companion_get_story_plan_with_live_story_save(
        self, companion_server, scarlet_db
    ):
        save_dict = make_save_dict(
            room_id="Clocktower-00",
            pos=(12, 14),
            challenge_mode=False,
            mission_id=21,
            level=13,
            hp=10000,
            max_hp=11400,
            atk=80,
            defense=80,
            mdef=200,
            spd=30,
            gold=15000,
            talent_point=24,
            max_talent_point=30,
            equip={"weapon": "8", "jewery_1": "59", "jewery_2": "66"},
            equip_pool={"5": 1, "8": 1, "9": 1, "59": 1, "66": 1, "69": 1},
            formulas=[38, 45, 19, 64],
            items={"1": 2, "2": 1, "10": 1, "89": 1, "94": 1},
        )
        write_encrypted_save(
            companion_server["userdata_dir"] / "autoSave1.save",
            save_dict,
            passphrase=companion_server["passphrase"],
        )

        status, body = http_json_request(
            f"{companion_server['base_url']}/api/scarlet/story_plan"
        )
        assert status == 200
        assert isinstance(body, dict)
        plan = extract_story_plan_dict(body)
        for key in STORY_PLAN_REQUIRED_KEYS:
            assert key in plan, f"Missing key {key!r} in GET /api/scarlet/story_plan: {body}"
        assert len(plan["recommended_accessories"]) <= 4

    def test_companion_post_story_plan_accepts_target_map_and_refund_ratio(
        self, companion_server
    ):
        save_dict = make_save_dict(
            room_id="Clocktower-00",
            pos=(12, 14),
            challenge_mode=False,
            mission_id=21,
            level=13,
            hp=10000,
            max_hp=11400,
            atk=80,
            defense=80,
            mdef=200,
            spd=30,
            gold=18000,
            talent_point=20,
            max_talent_point=30,
            equip={"weapon": "8", "jewery_1": "59"},
            equip_pool={"8": 1, "9": 1, "59": 1, "69": 1, "89": 1},
            formulas=[38, 45, 19],
            items={"1": 2, "2": 1, "10": 1, "89": 1, "94": 1},
        )
        write_encrypted_save(
            companion_server["userdata_dir"] / "autoSave1.save",
            save_dict,
            passphrase=companion_server["passphrase"],
        )

        status, body = http_json_request(
            f"{companion_server['base_url']}/api/scarlet/story_plan",
            method="POST",
            payload={
                "target_map_id": "M21_Clocktower",
                "sell_refund_ratio": 0.50,
            },
        )
        assert status == 200
        plan = extract_story_plan_dict(body)
        for key in STORY_PLAN_REQUIRED_KEYS:
            assert key in plan
        assert len(plan["recommended_accessories"]) <= 4
        assert isinstance(plan["gold_budget_breakdown"], dict)

    def test_route_advisor_supports_python_rust_and_auto_backends(self, scarlet_db):
        from scarlet.live_save import align_snapshot_to_database
        from scarlet.route_advisor import RoutePlanBundle, plan_live_routes

        snap = make_challenge_snapshot(
            scarlet_db, "C1_Relic", override_room="Relic_01", override_pos=(12, 11)
        )
        residual = align_snapshot_to_database(snap, scarlet_db)

        for backend in ("python", "rust", "auto"):
            bundle = plan_live_routes(
                residual,
                scarlet_db,
                top_routes=3,
                horizon_steps=4,
                time_budget_ms=400.0,
                backend=backend,
            )
            assert isinstance(bundle, RoutePlanBundle)
            assert len(bundle.routes) >= 1
            for route in bundle.routes:
                assert route.replay_valid is True

    def test_advisor_integrates_story_plan_on_story_snapshot(self, scarlet_db):
        from scarlet.advisor import generate_tactical_advice
        from scarlet.live_save import align_snapshot_to_database

        snap = make_story_snapshot(
            scarlet_db,
            "M21_Clocktower",
            level=13,
            gold=15000,
            talent_point=20,
            weapon="8",
            accessories=["59"],
            equip_pool=[8, 9, 59, 69, 89],
        )
        residual = align_snapshot_to_database(snap, scarlet_db)
        report = generate_tactical_advice(
            residual, scarlet_db, top_k=5, include_routes=False
        )
        as_dict = report.to_dict()
        assert report.next_level.get("settled_after_campaign") is True
        assert as_dict["hero"]["level"] == 13
        assert len(report.recommendations) >= 1

        story_plan = as_dict.get("story_plan")
        if story_plan is None:
            raw_attr = getattr(report, "story_plan", None)
            if hasattr(raw_attr, "to_dict"):
                story_plan = raw_attr.to_dict()
            elif isinstance(raw_attr, dict):
                story_plan = raw_attr
        assert isinstance(story_plan, dict), (
            f"Story Mode advisor report must include a populated 'story_plan' dict; got keys={list(as_dict.keys())}"
        )
        for key in STORY_PLAN_REQUIRED_KEYS:
            assert key in story_plan, (
                f"Missing required StoryBuildPlan key {key!r} in advisor story_plan"
            )
        assert len(story_plan["recommended_accessories"]) <= 4
        assert isinstance(story_plan["gold_budget_breakdown"], dict)

    def test_zero_mota_imports_in_scarlet_and_e2e_suite(self):
        forbidden = "mota"
        roots = [REPO_ROOT / "scarlet", REPO_ROOT / "tests" / "e2e_scarlet"]
        violations: list[str] = []

        for root in roots:
            for py_file in sorted(root.rglob("*.py")):
                tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            if alias.name == forbidden or alias.name.startswith(f"{forbidden}."):
                                violations.append(f"{py_file}: import {alias.name}")
                    elif isinstance(node, ast.ImportFrom):
                        mod = node.module or ""
                        if mod == forbidden or mod.startswith(f"{forbidden}."):
                            violations.append(f"{py_file}: from {mod} import ...")

        assert violations == [], f"Cross-import isolation violated: {violations}"

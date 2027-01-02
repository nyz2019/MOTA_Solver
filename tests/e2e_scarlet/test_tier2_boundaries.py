"""Tier 2: Opaque-Box Boundary, Corner & Negative E2E Tests (F2..F13, 60 tests = 5 per feature).

Covers numeric thresholds, exact caps, zero/negative inputs, malformed payloads,
invalid parameters, Godot dataset quirks, and backend fallback edge cases.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from tests.e2e_scarlet.conftest import (
    AWAKENING_TALENT_IDS,
    REPO_ROOT,
    extract_equip_id,
    extract_item_id,
    extract_step_kind,
    extract_talent_id,
    get_room_context,
    http_json_request,
    load_level_by_id,
    make_challenge_snapshot,
    make_hero_from_snapshot,
    make_save_dict,
    make_snapshot,
    make_story_snapshot,
    write_encrypted_save,
)


# =============================================================================
# F2 Boundaries: EXP & Level Settlement — 5 tests
# =============================================================================


class TestF02Boundaries:
    def test_lv1_exp_exact_boundaries_0_249_250(self, scarlet_db):
        from scarlet.universal_rules import apply_exp_gain

        base = make_hero_from_snapshot(
            make_snapshot(level=1, exp=0, max_hp=1000, hp=1000, atk=5, defense=5, mdef=15, spd=5),
            scarlet_db,
        )
        r0 = apply_exp_gain(base, 0, scarlet_db)
        h0 = r0[0] if isinstance(r0, tuple) else r0
        assert (h0.level, h0.exp) == (1, 0)

        r249 = apply_exp_gain(base, 249, scarlet_db)
        h249 = r249[0] if isinstance(r249, tuple) else r249
        assert (h249.level, h249.exp) == (1, 249)

        r250 = apply_exp_gain(base, 250, scarlet_db)
        h250 = r250[0] if isinstance(r250, tuple) else r250
        assert (h250.level, h250.exp) == (2, 0)

    def test_lv25_max_level_never_overflows_to_lv26(self, scarlet_db):
        from scarlet.universal_rules import apply_exp_gain

        lv25_entry = scarlet_db.get_codex("levels")["entries"]["25"]
        assert int(lv25_entry["expmax"]) == 99999999
        assert int(lv25_entry["talentpointup"]) == 0

        h25 = make_hero_from_snapshot(
            make_snapshot(level=25, exp=1000, max_hp=100000, hp=100000, atk=1000, defense=1000, mdef=3000, spd=500),
            scarlet_db,
        )
        res = apply_exp_gain(h25, 200_000_000, scarlet_db)
        new_h = res[0] if isinstance(res, tuple) else res
        assert new_h.level == 25

    def test_zero_and_negative_exp_gain_leaves_level_unchanged(self, scarlet_db):
        from scarlet.universal_rules import apply_exp_gain

        hero = make_hero_from_snapshot(
            make_snapshot(level=3, exp=120, max_hp=1500, hp=1500, atk=8, defense=8, mdef=20, spd=6),
            scarlet_db,
        )
        for gain in (0, -50):
            res = apply_exp_gain(hero, gain, scarlet_db)
            new_h = res[0] if isinstance(res, tuple) else res
            assert new_h.level == 3
            assert new_h.exp >= 0

    def test_multi_level_post_campaign_overflow_jump(self, scarlet_db):
        from scarlet.universal_rules import apply_exp_gain

        # Lv1 expmax=250, Lv2 expmax=350, Lv3 expmax=500 -> sum=1100.
        # Adding 1200 EXP at Lv1 exp=0 settles to Lv4 with 100 leftover EXP.
        hero = make_hero_from_snapshot(
            make_snapshot(level=1, exp=0, max_hp=1000, hp=1000, atk=5, defense=5, mdef=15, spd=5),
            scarlet_db,
        )
        res = apply_exp_gain(hero, 1200, scarlet_db)
        new_h = res[0] if isinstance(res, tuple) else res
        assert new_h.level == 4
        assert new_h.exp == 100

    def test_mid_stage_exp_crossing_multiple_thresholds_produces_zero_level_ups(
        self, scarlet_db
    ):
        from scarlet.live_save import align_snapshot_to_database
        from scarlet.route_advisor import plan_live_routes

        # Start with huge EXP (2000) at Lv2 in C1; even after combat, level stays 2 mid-stage.
        snap = make_challenge_snapshot(
            scarlet_db,
            "C1_Relic",
            override_room="Relic_01",
            override_pos=(12, 11),
            override_exp=2000,
            override_items={"1": 2, "89": 1, "90": 1},
        )
        residual = align_snapshot_to_database(snap, scarlet_db)
        bundle = plan_live_routes(
            residual, scarlet_db, top_routes=3, horizon_steps=4, time_budget_ms=300.0
        )
        assert len(bundle.routes) >= 1
        for route in bundle.routes:
            assert route.final_state.get("level", 2) == 2


# =============================================================================
# F3 Boundaries: Ability Seeds & Stat Caps — 5 tests
# =============================================================================


class TestF03Boundaries:
    def test_seed_at_exact_stat_cap_returns_zero_delta(self, scarlet_db):
        from scarlet.universal_rules import apply_ability_seed

        # Lv2 exact caps: atk=6, def=6, mdef=18, spd=5, maxhp=1300
        snap = make_snapshot(
            level=2, hp=1300, max_hp=1300, atk=6, defense=6, mdef=18, spd=5, equip={"weapon": None}
        )
        hero = make_hero_from_snapshot(snap, scarlet_db)
        for sid in range(74, 84):
            new_h, delta = apply_ability_seed(hero, sid, scarlet_db)
            assert (new_h.atk, new_h.defense, new_h.mdef, new_h.spd, new_h.max_hp) == (
                hero.atk,
                hero.defense,
                hero.mdef,
                hero.spd,
                hero.max_hp,
            )
            assert sum(delta.values()) == 0

    def test_seed_one_below_cap_clamps_basic_and_extreme_to_plus_one(self, scarlet_db):
        from scarlet.universal_rules import apply_ability_seed

        # Lv2 atkmax=6; at atk=5, both seed 74 (+2) and seed 79 (+10) clamp to +1.
        snap = make_snapshot(
            level=2, hp=1000, max_hp=1000, atk=5, defense=5, mdef=17, spd=4, equip={"weapon": None}
        )
        hero = make_hero_from_snapshot(snap, scarlet_db)
        for sid in (74, 79):
            new_h, delta = apply_ability_seed(hero, sid, scarlet_db)
            assert new_h.atk - hero.atk == 1
            assert sum(delta.values()) == 1

    def test_seed_never_decreases_already_above_cap_base_stat(self, scarlet_db):
        from scarlet.universal_rules import apply_ability_seed

        # Base atk=10 exceeds Lv2 atkmax=6; applying seed must NOT reduce atk to 6.
        snap = make_snapshot(
            level=2, hp=2000, max_hp=2000, atk=10, defense=10, mdef=30, spd=10, equip={"weapon": None}
        )
        hero = make_hero_from_snapshot(snap, scarlet_db)
        for sid in (74, 75, 76, 77, 78, 79, 83):
            new_h, delta = apply_ability_seed(hero, sid, scarlet_db)
            assert new_h.atk >= hero.atk
            assert new_h.defense >= hero.defense
            assert new_h.mdef >= hero.mdef
            assert new_h.spd >= hero.spd
            assert new_h.max_hp >= hero.max_hp
            assert sum(delta.values()) == 0

    def test_unknown_and_deprecated_seed_ids_never_raise(self, scarlet_db):
        from scarlet.universal_rules import apply_ability_seed

        snap = make_snapshot(
            level=6, hp=2000, max_hp=2000, atk=10, defense=10, mdef=20, spd=6, equip={"weapon": None}
        )
        hero = make_hero_from_snapshot(snap, scarlet_db)
        for bad_id in (0, -1, 1, 73, 84, 88, 9999):
            new_h, delta = apply_ability_seed(hero, bad_id, scarlet_db)
            assert new_h == hero
            assert isinstance(delta, dict)
            assert sum(delta.values()) == 0

    def test_lv25_high_caps_with_extreme_seeds_79_to_83(self, scarlet_db):
        from scarlet.universal_rules import apply_ability_seed

        # Lv25 caps: atk=2400, def=2400, mdef=7200, spd=1200, maxhp=240000
        snap = make_snapshot(
            level=25,
            hp=239500,
            max_hp=239500,
            atk=2395,
            defense=2395,
            mdef=7190,
            spd=1198,
            equip={"weapon": None},
        )
        hero = make_hero_from_snapshot(snap, scarlet_db)
        h_atk, d_atk = apply_ability_seed(hero, 79, scarlet_db)
        assert h_atk.atk - hero.atk == 5 and sum(d_atk.values()) == 5
        h_def, d_def = apply_ability_seed(hero, 80, scarlet_db)
        assert h_def.defense - hero.defense == 5 and sum(d_def.values()) == 5
        h_spd, d_spd = apply_ability_seed(hero, 81, scarlet_db)
        assert h_spd.spd - hero.spd == 2 and sum(d_spd.values()) == 2
        h_mdef, d_mdef = apply_ability_seed(hero, 82, scarlet_db)
        assert h_mdef.mdef - hero.mdef == 10 and sum(d_mdef.values()) == 10
        h_hp, d_hp = apply_ability_seed(hero, 83, scarlet_db)
        assert h_hp.max_hp - hero.max_hp == 500 and sum(d_hp.values()) == 500


# =============================================================================
# F4 Boundaries: 玲珑魂水 BP Door Legality — 5 tests
# =============================================================================


class TestF04Boundaries:
    def test_soul_water_level_transitions_lv0_through_lv8(self):
        from scarlet.universal_rules import can_open_door_with_bp, soul_water_capabilities

        # Lv0: no soul water item (empty or only item 89 玲珑心)
        for empty_items in ({}, {89: 1}, {90: 0}):
            spec0 = soul_water_capabilities(empty_items)
            assert spec0.level == 0
            assert spec0.yellow_door_bp_cost is None
            assert spec0.blue_door_bp_cost is None

        # Lv0-Lv4 strictly forbid Yellow BP doors even with 8 BP
        for inv in ({}, {89: 1}, {90: 1}, {91: 1}, {92: 1}, {93: 1}):
            assert can_open_door_with_bp(inv, 1, 1, 8) == (False, 0)
        # Lv0-Lv6 strictly forbid Blue BP doors even with 11 BP
        for inv in ({}, {89: 1}, {90: 1}, {91: 1}, {92: 1}, {93: 1}, {94: 1}, {95: 1}):
            assert can_open_door_with_bp(inv, 2, 1, 11) == (False, 0)

        # Exact transition Lv4 -> Lv5 unlocks Yellow
        assert soul_water_capabilities({93: 1}).yellow_door_bp_cost is None
        assert soul_water_capabilities({94: 1}).yellow_door_bp_cost == 1
        assert can_open_door_with_bp({94: 1}, 1, 1, 1) == (True, 1)
        # Exact transition Lv6 -> Lv7 unlocks Blue
        assert soul_water_capabilities({95: 1}).blue_door_bp_cost is None
        assert soul_water_capabilities({96: 1}).blue_door_bp_cost == 3
        assert can_open_door_with_bp({96: 1}, 2, 1, 3) == (True, 3)

    def test_blue_door_exact_bp_threshold_at_lv7_bp2_vs_bp3(self):
        from scarlet.universal_rules import can_open_door_with_bp

        assert can_open_door_with_bp({96: 1}, 2, 1, 2) == (False, 0)
        assert can_open_door_with_bp({96: 1}, 2, 1, 3) == (True, 3)
        # Lv6 cannot open Blue even with 11 BP
        assert can_open_door_with_bp({95: 1}, 2, 1, 11) == (False, 0)

    def test_multi_key_bp_door_costs_yellow_and_blue(self):
        from scarlet.universal_rules import can_open_door_with_bp

        # 3Y door at Lv5 needs 3 BP
        assert can_open_door_with_bp({94: 1}, 1, 3, 2) == (False, 0)
        assert can_open_door_with_bp({94: 1}, 1, 3, 3) == (True, 3)
        # 2B door at Lv7 needs 6 BP
        assert can_open_door_with_bp({96: 1}, 2, 2, 5) == (False, 0)
        assert can_open_door_with_bp({96: 1}, 2, 2, 6) == (True, 6)

    def test_red_and_green_doors_always_rejected_even_at_lv8_max_bp(self):
        from scarlet.universal_rules import can_open_door_with_bp

        for key_id in (3, 4):
            for count in (1, 2, 3):
                assert can_open_door_with_bp({97: 1}, key_id, count, 15) == (False, 0)

    def test_zero_or_negative_door_count_and_zero_bp_boundaries(self):
        from scarlet.universal_rules import can_open_door_with_bp

        assert can_open_door_with_bp({97: 1}, 1, 1, 0) == (False, 0)
        assert can_open_door_with_bp({97: 1}, 2, 1, 0) == (False, 0)
        allowed_neg, cost_neg = can_open_door_with_bp({97: 1}, 1, -1, 10)
        assert allowed_neg is False and cost_neg == 0
        allowed_zero, cost_zero = can_open_door_with_bp({97: 1}, 1, 0, 10)
        assert cost_zero == 0 and isinstance(allowed_zero, bool)


# =============================================================================
# F5 Boundaries: 血精石 (hp_pool) & Overheal — 5 tests
# =============================================================================


class TestF05Boundaries:
    def test_zero_and_negative_heal_amount_does_not_corrupt_hp_or_pool(self):
        from scarlet.universal_rules import apply_heal_with_blood_pool

        assert apply_heal_with_blood_pool(500, 1000, 200, 0, True) == (500, 200)
        assert apply_heal_with_blood_pool(500, 1000, 200, -100, True) == (500, 200)
        assert apply_heal_with_blood_pool(1200, 1000, 200, 0, True) == (1200, 200)

    def test_withdraw_from_empty_blood_pool_returns_zero(self):
        from scarlet.universal_rules import withdraw_blood_pool

        assert withdraw_blood_pool(100, 3000, 0, fill_ratio=1.0) == (100, 0, 0)

    def test_withdraw_at_full_hp_returns_zero(self):
        from scarlet.universal_rules import withdraw_blood_pool

        assert withdraw_blood_pool(3000, 3000, 1500, fill_ratio=1.0) == (3000, 1500, 0)

    def test_withdraw_while_overhealed_preserves_overheal(self):
        from scarlet.universal_rules import withdraw_blood_pool

        # C6 overheal 37141/27900 must NEVER drop to 27900 on withdrawal
        assert withdraw_blood_pool(37141, 27900, 5000, fill_ratio=1.0) == (37141, 5000, 0)

    def test_fill_ratio_edge_values_and_hp_already_above_threshold(self):
        from scarlet.universal_rules import apply_heal_with_blood_pool

        # fill_ratio=0.0 banks 100% of heal into hp_pool without reducing current hp
        assert apply_heal_with_blood_pool(500, 3000, 0, 400, True, fill_ratio=0.0) == (500, 400)
        # hp=1800 is already above 0.49*3000=1470: hp stays 1800, full heal banked
        assert apply_heal_with_blood_pool(1800, 3000, 100, 500, True, fill_ratio=0.49) == (1800, 600)
        # fill_ratio=0.50 exact threshold
        assert apply_heal_with_blood_pool(1000, 3000, 0, 800, True, fill_ratio=0.50) == (1500, 300)


# =============================================================================
# F6 Boundaries: Universal Combat & Save Schema — 5 tests
# =============================================================================


class TestF06Boundaries:
    def test_is_allied_unit_empty_mixed_and_unknown_skills(self):
        from scarlet.universal_rules import is_allied_unit

        assert is_allied_unit([]) is False
        assert is_allied_unit(["不存在的技能"]) is False
        assert is_allied_unit(["钢刃流火", "自卫反击"]) is True
        assert is_allied_unit(["暴怒", "无畏冲锋"]) is True
        assert is_allied_unit(["军团协同"]) is True

    def test_live_save_snapshot_missing_or_malformed_new_schema_fields(self):
        from scarlet.live_save import LiveSaveSnapshot

        minimal_save = {
            "time": 1750225500.0,
            "gameData": {
                "level": 2,
                "hp": 1100,
                "maxHp": 1100,
                "mp": 10,
                "maxMp": 10,
                "atk": 6,
                "def": 6,
                "mdef": 3,
                "spd": 5,
                "item": {"1": 1},
                "equip": {"weapon": "2"},
                "gameVariables": {"challengeMode": True, "SelectMissionId": 5},
            },
            "playerData": {"Player": {"mapKey": "Relic_00", "position": "(12, 13)"}},
            "mapData": {},
        }
        snap = LiveSaveSnapshot.from_save_dict(minimal_save, source_path="minimal.save")
        assert isinstance(snap.equip_pool, list)
        assert isinstance(snap.formulas, list)
        assert snap.talent_point == 0
        assert snap.max_talent_point == 0
        assert snap.hp_pool == 0

    def test_immortal_body_caps_100k_atk_to_one_damage_per_hit(self):
        from scarlet.universal_rules import simulate_universal_battle

        enemy = {
            "hp": 10,
            "attack": 100,
            "defense": 0,
            "speed": 100,
            "mp": 0,
            "traits": ["不灭之躯"],
            "skills": {"不灭之躯": "0"},
        }
        loss = simulate_universal_battle(
            hero_atk=100_000, hero_def=0, hero_shield=0, hero_speed=10, enemy=enemy
        )
        # Even with 100k ATK, hero deals 1 dmg/hit -> 10 hits needed -> enemy strikes >=9 times.
        assert loss is not None and loss >= 900

    def test_ether_drain_mp_gain_boundary_can_go_zero_or_negative(self, scarlet_db):
        from scarlet.universal_rules import assess_monster_combat

        snap = make_snapshot(level=11, hp=6500, max_hp=6500, mp=0, atk=300, defense=200, mdef=200, spd=30)
        hero = make_hero_from_snapshot(snap, scarlet_db)
        mob = {
            "event": "guanghuan",
            "enemy_id": 286,
            "name": "涸绝造物",
            "pos": [2, 10],
            "hp": 100,
            "atk": 50,
            "def": 10,
            "spd": 10,
            "mp": 0,
            "exp": 0,
            "gold": 0,
            "skills": {"以太涸绝阵": ""},
        }
        assess = assess_monster_combat(hero, mob, room_id="AlchemistTower-01", evaluate_q_chip=False)
        assert assess.post_battle_mp_gain <= 0

    def test_empty_and_zero_equip_slots_normalized_cleanly(self, scarlet_db):
        snap = make_snapshot(
            equip={"weapon": "0", "jewery_1": "", "jewery_2": None, "jewery_3": "0", "jewery_4": ""}
        )
        for v in snap.equip.values():
            assert v is None
        hero = make_hero_from_snapshot(snap, scarlet_db)
        assert hero.atk == 6 and hero.defense == 6


# =============================================================================
# F7 Boundaries: Ability Door Classification & Dominance — 5 tests
# =============================================================================


class TestF07Boundaries:
    def test_dominance_tracker_empty_initially_openable(self):
        from scarlet.key_planner import AbilityDoorDominanceTracker

        t0 = AbilityDoorDominanceTracker(
            initially_openable=frozenset(), declined_ability_doors=frozenset()
        )
        t1 = t0.mark_skipped_after_combat([])
        assert t1.declined_ability_doors == frozenset()
        assert t1.is_pruned("Relic_01:yellow_door10") is False

    def test_dominance_tracker_duplicate_doors_idempotent(self):
        from scarlet.key_planner import AbilityDoorDominanceTracker

        d = "Relic_01:yellow_door10"
        t0 = AbilityDoorDominanceTracker(
            initially_openable=frozenset({d}), declined_ability_doors=frozenset()
        )
        t1 = t0.mark_skipped_after_combat([d, d, d])
        assert t1.declined_ability_doors == frozenset({d})
        assert t1.is_pruned(d) is True

    def test_dominance_tracker_cumulative_combat_marks(self):
        from scarlet.key_planner import AbilityDoorDominanceTracker

        d1, d2 = "Relic_01:yellow_door10", "Relic_05:yellow_door13"
        t0 = AbilityDoorDominanceTracker(
            initially_openable=frozenset({d1}), declined_ability_doors=frozenset()
        )
        t1 = t0.mark_skipped_after_combat([d1])
        t2 = t1.mark_skipped_after_combat([d2])
        assert t2.is_pruned(d1) is True
        assert t2.is_pruned(d2) is True

    def test_dominance_tracker_unknown_door_is_not_pruned(self):
        from scarlet.key_planner import AbilityDoorDominanceTracker

        t = AbilityDoorDominanceTracker(
            initially_openable=frozenset({"Relic_01:yellow_door10"}),
            declined_ability_doors=frozenset({"Relic_01:yellow_door10"}),
        )
        assert t.is_pruned("Relic_99:nonexistent_door") is False

    def test_classify_door_handles_unknown_door_or_empty_room_gracefully(self):
        from scarlet.key_planner import DoorClassification, classify_door

        empty_room = {
            "room_id": "Empty",
            "doors": [],
            "monsters": [],
            "consumables": [],
            "items": [],
            "portals": [],
        }
        try:
            res = classify_door("nonexistent_door", empty_room)
            assert isinstance(res, DoorClassification)
        except (KeyError, ValueError):
            pass


# =============================================================================
# F8 Boundaries: Key Exchange Policy & Multi-Key Doors — 5 tests
# =============================================================================


class TestF08Boundaries:
    def test_unknown_or_empty_map_id_policy_handled_safely(self, scarlet_db):
        from scarlet.key_planner import MapKeyExchangePolicy, get_map_key_exchange_policy

        for bad_map in ("", "M99_NonExistent"):
            try:
                pol = get_map_key_exchange_policy(bad_map, scarlet_db)
                assert isinstance(pol, MapKeyExchangePolicy)
                assert pol.allows_arbitrary_exchange is False
                assert pol.rules == []
            except (KeyError, ValueError):
                pass

    def test_real_multi_key_door_costs_enforced_at_runtime(self, scarlet_db):
        from scarlet.advisor import generate_tactical_advice
        from scarlet.live_save import align_snapshot_to_database
        from scarlet.route_advisor import plan_live_routes
        from scarlet.universal_rules import can_open_door_with_bp

        # 1. C3_AlchemistTower/AlchemistTower-12/yellow_door19 at (13, 5) costs 5 Yellow keys.
        # Hero at walkable adjacent tile (14, 5): 4Y CANNOT open it; 5Y CAN open it.
        snap_4y = make_challenge_snapshot(
            scarlet_db,
            "C3_AlchemistTower",
            override_room="AlchemistTower-12",
            override_pos=(14, 5),
            override_items={"1": 4, "2": 0, "3": 0, "4": 0, "10": 1, "89": 1, "90": 1},
            override_blood_point=3,
        )
        res_4y = align_snapshot_to_database(snap_4y, scarlet_db)
        adv_4y = generate_tactical_advice(res_4y, scarlet_db, top_k=10, include_routes=False)
        assert not any(
            rec.action_type == "open_door" and tuple(rec.pos) == (13, 5)
            for rec in adv_4y.recommendations
        )
        routes_4y = plan_live_routes(
            res_4y, scarlet_db, top_routes=4, horizon_steps=5, time_budget_ms=400.0
        )
        for route in routes_4y.routes:
            assert not any(
                "door" in step.action_type and tuple(step.pos) == (13, 5)
                for step in route.steps
            )

        snap_5y = make_challenge_snapshot(
            scarlet_db,
            "C3_AlchemistTower",
            override_room="AlchemistTower-12",
            override_pos=(14, 5),
            override_items={"1": 5, "2": 0, "3": 0, "4": 0, "10": 1, "89": 1, "90": 1},
            override_blood_point=3,
        )
        res_5y = align_snapshot_to_database(snap_5y, scarlet_db)
        adv_5y = generate_tactical_advice(res_5y, scarlet_db, top_k=10, include_routes=False)
        door_recs = [
            rec
            for rec in adv_5y.recommendations
            if rec.action_type == "open_door" and tuple(rec.pos) == (13, 5)
        ]
        assert len(door_recs) >= 1, (
            f"Expected 5Y to unlock AlchemistTower-12/yellow_door19 at (13, 5), got {adv_5y.recommendations}"
        )
        assert not door_recs[0].metrics.get("uses_blood_point", False)
        assert int(door_recs[0].metrics.get("bp_cost", 0)) == 0

        routes_5y = plan_live_routes(
            res_5y, scarlet_db, top_routes=4, horizon_steps=5, time_budget_ms=400.0
        )
        assert len(routes_5y.routes) >= 1
        assert any(
            "door" in step.action_type
            and tuple(step.pos) == (13, 5)
            and "黄钥匙×5" in step.cost_summary
            for route in routes_5y.routes
            for step in route.steps
        ), f"Expected 5Y route to open (13, 5) with 黄钥匙×5; routes={routes_5y.routes}"

        # 2. M43_Bloodtower/Bloodtower-42/red_door14 costs 3 Green keys (id=4): never BP-openable
        lvl_m43 = load_level_by_id(scarlet_db, "M43_Bloodtower")
        d_m43 = next(
            d for d in lvl_m43["rooms"]["Bloodtower-42"]["doors"] if d["event"] == "red_door14"
        )
        assert can_open_door_with_bp(
            {97: 1}, int(d_m43["check_item_id"]), int(d_m43["check_item_value"]), 15
        ) == (False, 0)

        # 3. key_planner.classify_door handles multi-key 5Y door cleanly
        from scarlet.key_planner import DoorClassification, classify_door

        cls_5y = classify_door(
            "yellow_door19",
            get_room_context(scarlet_db, "C3_AlchemistTower", "AlchemistTower-12"),
        )
        assert isinstance(cls_5y, DoorClassification)

    def test_misnamed_godot_doors_use_check_item_id_not_event_name(self, scarlet_db):
        from scarlet.advisor import generate_tactical_advice
        from scarlet.live_save import align_snapshot_to_database
        from scarlet.route_advisor import plan_live_routes
        from scarlet.universal_rules import can_open_door_with_bp

        # 1. C5_Trials5/Trials5-16/yellow_door43 at (12, 2) has check_item_id=2, val=3 (3 Blue keys!).
        # Hero at (12, 3) with 5Y + 0B + Lv5 soul water (94) + 5 BP MUST NOT open (12, 2).
        snap_c5_wrong = make_challenge_snapshot(
            scarlet_db,
            "C5_Trials5",
            override_room="Trials5-16",
            override_pos=(12, 3),
            override_items={"1": 5, "2": 0, "3": 0, "4": 0, "10": 1, "89": 1, "94": 1},
            override_blood_point=5,
        )
        res_c5_wrong = align_snapshot_to_database(snap_c5_wrong, scarlet_db)
        adv_c5_wrong = generate_tactical_advice(
            res_c5_wrong, scarlet_db, top_k=10, include_routes=False
        )
        assert not any(
            rec.action_type == "open_door" and tuple(rec.pos) == (12, 2)
            for rec in adv_c5_wrong.recommendations
        )
        routes_c5_wrong = plan_live_routes(
            res_c5_wrong, scarlet_db, top_routes=4, horizon_steps=5, time_budget_ms=400.0
        )
        for route in routes_c5_wrong.routes:
            assert not any(
                "door" in step.action_type and tuple(step.pos) == (12, 2)
                for step in route.steps
            )

        # With 0Y + 3B, route_advisor MUST open (12, 2) as a 蓝钥匙×3 door!
        snap_c5_right = make_challenge_snapshot(
            scarlet_db,
            "C5_Trials5",
            override_room="Trials5-16",
            override_pos=(12, 3),
            override_items={"1": 0, "2": 3, "3": 0, "4": 0, "10": 1, "89": 1, "90": 1},
            override_blood_point=3,
        )
        routes_c5_right = plan_live_routes(
            align_snapshot_to_database(snap_c5_right, scarlet_db),
            scarlet_db,
            top_routes=4,
            horizon_steps=5,
            time_budget_ms=400.0,
        )
        assert len(routes_c5_right.routes) >= 1
        assert any(
            "door" in step.action_type
            and tuple(step.pos) == (12, 2)
            and "蓝钥匙×3" in step.cost_summary
            for route in routes_c5_right.routes
            for step in route.steps
        )
        # BP check for 3 Blue keys at Lv7 (item 96): 8 BP insufficient, 9 BP sufficient
        assert can_open_door_with_bp({96: 1}, 2, 3, 8) == (False, 0)
        assert can_open_door_with_bp({96: 1}, 2, 3, 9) == (True, 9)

        # 2. C2_Temple/Temple_16/yellow_door11 at (12, 9) has check_item_id=3, val=3 (3 Red keys!).
        # Hero at (12, 10) with 5Y + 5B + 0R + Lv8 soul water (97) + 8 BP MUST NOT open (12, 9).
        snap_c2_wrong = make_challenge_snapshot(
            scarlet_db,
            "C2_Temple",
            override_room="Temple_16",
            override_pos=(12, 10),
            override_items={"1": 5, "2": 5, "3": 0, "4": 0, "10": 1, "89": 1, "97": 1},
            override_blood_point=8,
        )
        res_c2_wrong = align_snapshot_to_database(snap_c2_wrong, scarlet_db)
        adv_c2_wrong = generate_tactical_advice(
            res_c2_wrong, scarlet_db, top_k=10, include_routes=False
        )
        assert not any(
            rec.action_type == "open_door" and tuple(rec.pos) == (12, 9)
            for rec in adv_c2_wrong.recommendations
        )
        routes_c2_wrong = plan_live_routes(
            res_c2_wrong, scarlet_db, top_routes=4, horizon_steps=5, time_budget_ms=400.0
        )
        for route in routes_c2_wrong.routes:
            assert not any(
                "door" in step.action_type and tuple(step.pos) == (12, 9)
                for step in route.steps
            )

        # With 0Y + 0B + 3R, route_advisor MUST open (12, 9) as a 红钥匙×3 door!
        snap_c2_right = make_challenge_snapshot(
            scarlet_db,
            "C2_Temple",
            override_room="Temple_16",
            override_pos=(12, 10),
            override_items={"1": 0, "2": 0, "3": 3, "4": 0, "10": 1, "89": 1, "90": 1},
            override_blood_point=3,
        )
        routes_c2_right = plan_live_routes(
            align_snapshot_to_database(snap_c2_right, scarlet_db),
            scarlet_db,
            top_routes=4,
            horizon_steps=5,
            time_budget_ms=400.0,
        )
        assert len(routes_c2_right.routes) >= 1
        assert any(
            "door" in step.action_type
            and tuple(step.pos) == (12, 9)
            and "红钥匙×3" in step.cost_summary
            for route in routes_c2_right.routes
            for step in route.steps
        )

        # 3. key_planner.classify_door handles misnamed door via check_item_id cleanly
        from scarlet.key_planner import DoorClassification, classify_door

        cls_misnamed = classify_door(
            "yellow_door43",
            get_room_context(scarlet_db, "C5_Trials5", "Trials5-16"),
        )
        assert isinstance(cls_misnamed, DoorClassification)

    def test_zero_key_inventory_cannot_open_single_or_multi_key_doors(self, scarlet_db):
        from scarlet.live_save import align_snapshot_to_database
        from scarlet.route_advisor import plan_live_routes

        # C3 AlchemistTower-00 has yellow_door3 (3Y); with 0Y OR 2Y (< 3Y) & Lv1 soul water, must not open.
        for y_keys in (0, 2):
            snap = make_challenge_snapshot(
                scarlet_db,
                "C3_AlchemistTower",
                override_items={"1": y_keys, "2": 0, "3": 0, "4": 0, "10": 1, "89": 1, "90": 1},
                override_blood_point=3,
            )
            residual = align_snapshot_to_database(snap, scarlet_db)
            bundle = plan_live_routes(
                residual, scarlet_db, top_routes=3, horizon_steps=4, time_budget_ms=300.0
            )
            for route in bundle.routes:
                assert route.replay_valid is True
                for step in route.steps:
                    if "door" in step.action_type:
                        assert "yellow_door3" not in step.title
                        assert "黄钥匙×3" not in step.cost_summary

    def test_m15_witch_forest_rejects_cross_color_key_swap(self, scarlet_db):
        from scarlet.key_planner import get_map_key_exchange_policy

        pol = get_map_key_exchange_policy("M15_WitchForest", scarlet_db)
        assert pol.allows_arbitrary_exchange is False
        for rule in pol.rules:
            assert rule.recv_key_id is None


# =============================================================================
# F9 Boundaries: Story Equipment Build Optimizer — 5 tests
# =============================================================================


class TestF09Boundaries:
    def test_sell_refund_ratio_validation_rejects_invalid_and_accepts_bounds(
        self, scarlet_db
    ):
        from scarlet.story_planner import plan_story_loadout_and_points

        snap = make_story_snapshot(scarlet_db, "M08_Trials1", gold=5000, talent_point=6)
        for invalid_ratio in (-0.01, -1.0, 1.0, 1.5):
            with pytest.raises(ValueError):
                plan_story_loadout_and_points(
                    snap, "M08_Trials1", scarlet_db, sell_refund_ratio=invalid_ratio
                )

        for valid_ratio in (0.0, 0.99):
            plan = plan_story_loadout_and_points(
                snap, "M08_Trials1", scarlet_db, sell_refund_ratio=valid_ratio
            )
            assert isinstance(plan.to_dict(), dict)

    def test_zero_budget_and_empty_equip_pool_produces_safe_plan(self, scarlet_db):
        from scarlet.story_planner import plan_story_loadout_and_points

        snap = make_story_snapshot(
            scarlet_db,
            "M08_Trials1",
            gold=0,
            talent_point=0,
            weapon="",
            accessories=[],
            equip_pool=[],
            formulas=[],
        )
        plan = plan_story_loadout_and_points(
            snap, "M08_Trials1", scarlet_db, budget_gold=0
        )
        assert len(plan.recommended_accessories) <= 4
        assert plan.ability_seed_purchases == []
        assert plan.talent_allocations == []

    def test_duplicate_unique_category_accessories_never_co_equipped(self, scarlet_db):
        from scarlet.story_planner import plan_story_loadout_and_points

        equips = scarlet_db.get_codex("equips")["entries"]
        # Pack multiple items of EVERY unique category into equip_pool
        snap = make_story_snapshot(
            scarlet_db,
            "M34_Juggernaut",
            level=18,
            gold=1000,
            talent_point=30,
            weapon="15",  # Legendary weapon (传奇级别)
            accessories=["59", "69"],
            equip_pool=[
                15, 23,  # Legendary weapons
                59, 69, 83, 168,  # 鞋类 (label 7)
                87, 89, 107, 120,  # 魔盾类 (label 12)
                85, 119, 166,  # 挂坠类 (label 14)
                100, 101, 102,  # 魔药类 (label 13)
                63, 75, 94,  # 钥匙盒类 (label 11)
                137,  # Legendary accessory (传奇级别)
            ],
        )
        plan = plan_story_loadout_and_points(snap, "M34_Juggernaut", scarlet_db)

        assert len(plan.recommended_accessories) <= 4
        seen_labels: set[int] = set()
        legendaries = 0
        w_id = extract_equip_id(plan.recommended_weapon, default=-1)
        if w_id > 0:
            w_entry = equips[str(w_id)]
            if w_entry["equipLevel"] == 5:
                legendaries += 1
        for acc in plan.recommended_accessories:
            a_entry = equips[str(extract_equip_id(acc))]
            for lbl in a_entry.get("equipLabel", []):
                if lbl in {7, 11, 12, 13, 14}:
                    assert lbl not in seen_labels
                    seen_labels.add(lbl)
            if a_entry["equipLevel"] == 5:
                legendaries += 1
        assert legendaries <= 1

    def test_unsellable_price_zero_legendary_weapons_yield_zero_refund(
        self, scarlet_db
    ):
        from scarlet.story_planner import plan_story_loadout_and_points

        snap = make_story_snapshot(
            scarlet_db,
            "M43_Bloodtower",
            level=22,
            gold=500,
            talent_point=60,
            weapon="15",
            equip_pool=[15, 23, 31],  # All equipPrice == 0 legendaries
        )
        plan = plan_story_loadout_and_points(
            snap, "M43_Bloodtower", scarlet_db, sell_refund_ratio=0.50
        )
        for step in plan.craft_or_reforge_steps:
            if extract_step_kind(step) == "sell_with_loss":
                eid = extract_equip_id(step, default=-1)
                if eid in (15, 23, 31, 38, 47, 55, 137):
                    assert int(step.get("gold_refund", step.get("refund", 0))) == 0

    def test_deprecated_equips_never_recommended(self, scarlet_db):
        from scarlet.story_planner import plan_story_loadout_and_points

        deprecated_ids = {13, 14, 21, 22, 29, 30, 37, 39, 45, 46, 53, 54, 90, 1000, 1001}
        snap = make_story_snapshot(
            scarlet_db,
            "M08_Trials1",
            gold=5000,
            talent_point=6,
            weapon="5",
            equip_pool=[5, 13, 14, 59, 90, 1000],
        )
        plan = plan_story_loadout_and_points(snap, "M08_Trials1", scarlet_db)
        w_id = extract_equip_id(plan.recommended_weapon, default=-1)
        if w_id > 0:
            assert w_id not in deprecated_ids
        for acc in plan.recommended_accessories:
            assert extract_equip_id(acc) not in deprecated_ids


# =============================================================================
# F10 Boundaries: Story Ability & Talent Planner — 5 tests
# =============================================================================


class TestF10Boundaries:
    def test_zero_talent_points_allocates_empty_talents(self, scarlet_db):
        from scarlet.story_planner import plan_story_loadout_and_points

        snap = make_story_snapshot(
            scarlet_db, "M08_Trials1", gold=5000, talent_point=0, max_talent_point=0
        )
        plan = plan_story_loadout_and_points(snap, "M08_Trials1", scarlet_db)
        assert plan.talent_allocations == []

    def test_insufficient_talent_points_on_m43_does_not_violate_prereqs_and_warns(
        self, scarlet_db
    ):
        from scarlet.story_planner import plan_story_loadout_and_points

        snap = make_story_snapshot(
            scarlet_db, "M43_Bloodtower", level=22, gold=20000, talent_point=10, max_talent_point=10
        )
        plan = plan_story_loadout_and_points(snap, "M43_Bloodtower", scarlet_db)
        chosen = {extract_talent_id(a) for a in plan.talent_allocations}
        # Cannot legally unlock Tier-5 Awakening (requires 42 tree pts) with only 10 pts
        assert len(chosen & AWAKENING_TALENT_IDS) == 0
        warnings_text = " ".join(plan.warnings)
        assert ("凡庸之恶" in warnings_text) or ("觉醒" in warnings_text), (
            f"Expected warning about 凡庸之恶/觉醒 with insufficient talent points, got {plan.warnings}"
        )

    def test_conflicting_awakening_pairs_never_co_selected_at_200_points(
        self, scarlet_db
    ):
        from scarlet.story_planner import plan_story_loadout_and_points

        snap = make_story_snapshot(
            scarlet_db,
            "M43_Bloodtower",
            level=22,
            gold=50000,
            talent_point=200,
            max_talent_point=200,
        )
        plan = plan_story_loadout_and_points(snap, "M43_Bloodtower", scarlet_db)
        chosen = {extract_talent_id(a) for a in plan.talent_allocations}
        assert len(chosen & AWAKENING_TALENT_IDS) <= 1

    def test_already_capped_hero_buys_zero_seeds_for_capped_stats(self, scarlet_db):
        from scarlet.story_planner import plan_story_loadout_and_points

        # Lv6 exact caps: atk=24, def=24, mdef=72, spd=14, maxhp=4300
        snap = make_story_snapshot(
            scarlet_db,
            "M08_Trials1",
            level=6,
            gold=100000,
            talent_point=10,
            atk=24,
            defense=24,
            mdef=72,
            spd=14,
            max_hp=4300,
            hp=4300,
        )
        plan = plan_story_loadout_and_points(snap, "M08_Trials1", scarlet_db)
        assert plan.ability_seed_purchases == []

    def test_zero_gold_budget_buys_zero_seeds_and_zero_paid_food(self, scarlet_db):
        from scarlet.story_planner import plan_story_loadout_and_points

        items_codex = scarlet_db.get_codex("items")["entries"]
        # Empty equip_pool ensures the planner cannot liquidate default equipment to raise gold.
        snap = make_story_snapshot(
            scarlet_db,
            "M15_WitchForest",
            level=9,
            gold=0,
            talent_point=10,
            weapon="",
            accessories=[],
            equip_pool=[],
            formulas=[],
        )
        plan = plan_story_loadout_and_points(
            snap, "M15_WitchForest", scarlet_db, budget_gold=0
        )
        assert plan.ability_seed_purchases == []
        for fb in plan.food_buffs:
            fid = str(extract_item_id(fb))
            assert int(items_codex[fid].get("itemPrice", 0)) == 0


# =============================================================================
# F11 Boundaries: Challenge Deep Python Solver — 5 tests
# =============================================================================


class TestF11Boundaries:
    def test_solve_challenge_python_invalid_map_id_raises_cleanly(self):
        from scarlet.challenge_solver import solve_challenge_python

        with pytest.raises((ValueError, KeyError)):
            solve_challenge_python("C99_InvalidMap", time_budget_s=1.0)

    def test_solve_challenge_python_tiny_max_steps_respects_step_limit(self):
        from scarlet.challenge_solver import solve_challenge_python

        res = solve_challenge_python(
            "C1_Relic", beam_width=8, max_steps=5, time_budget_s=2.0
        )
        assert res.replay_valid is True
        assert res.steps <= 5
        assert len(res.actions) <= 5

    def test_solve_challenge_python_beam_width_one_remains_replay_valid(self):
        from scarlet.challenge_solver import solve_challenge_python

        res = solve_challenge_python(
            "C1_Relic", beam_width=1, max_steps=60, time_budget_s=2.0
        )
        assert res.replay_valid is True
        assert res.remaining_hp > 0

    def test_solve_challenge_python_never_produces_negative_keys(self):
        from scarlet.challenge_solver import solve_challenge_python

        for map_id in ("C1_Relic", "C3_AlchemistTower"):
            res = solve_challenge_python(
                map_id, beam_width=12, max_steps=100, time_budget_s=2.5
            )
            assert res.replay_valid is True
            for kid, cnt in res.remaining_keys.items():
                assert int(cnt) >= 0, f"Negative key {kid}={cnt} on {map_id}"

    def test_solve_challenge_python_deterministic_repeatability(self):
        from scarlet.challenge_solver import solve_challenge_python

        r1 = solve_challenge_python(
            "C1_Relic", beam_width=8, max_steps=40, time_budget_s=3.0
        )
        r2 = solve_challenge_python(
            "C1_Relic", beam_width=8, max_steps=40, time_budget_s=3.0
        )
        assert r1.steps == r2.steps
        assert r1.exp_monsters_killed == r2.exp_monsters_killed
        assert r1.remaining_hp == r2.remaining_hp


# =============================================================================
# F12 Boundaries: Rust Universal Macro Solver & Comparison — 5 tests
# =============================================================================


class TestF12Boundaries:
    def test_solve_challenge_rust_disabled_env_raises_or_falls_back_cleanly(self):
        env = os.environ.copy()
        env["SCARLET_DISABLE_RUST"] = "1"
        env["PYTHONPATH"] = str(REPO_ROOT)
        code = (
            "import json\n"
            "from scarlet.challenge_solver import solve_challenge_rust\n"
            "try:\n"
            "    res = solve_challenge_rust('C1_Relic', beam_width=8, max_steps=30, time_budget_s=2.0)\n"
            "    print(json.dumps({'mode': 'fallback', 'backend': res.backend, 'replay_valid': res.replay_valid}))\n"
            "except (RuntimeError, ImportError) as exc:\n"
            "    print(json.dumps({'mode': 'raised', 'error_type': type(exc).__name__}))\n"
        )
        out = subprocess.check_output(
            [sys.executable, "-c", code],
            cwd=str(REPO_ROOT),
            env=env,
            text=True,
            timeout=30,
        )
        payload = json.loads(out.strip().splitlines()[-1])
        assert payload["mode"] in ("raised", "fallback")
        if payload["mode"] == "fallback":
            assert payload["backend"] == "python"
            assert payload["replay_valid"] is True

    def test_solve_challenge_invalid_backend_raises_value_error(self):
        from scarlet.challenge_solver import solve_challenge

        with pytest.raises(ValueError):
            solve_challenge("C1_Relic", backend="nonexistent_backend", max_steps=10)

    def test_compare_python_vs_rust_empty_map_list_returns_empty(self):
        from scarlet.challenge_solver import compare_python_vs_rust

        assert compare_python_vs_rust([]) == []

    def test_solve_challenge_rust_handles_over_128_events_without_overflow(self):
        from scarlet.challenge_solver import solve_challenge_rust

        # C1_Relic has >700 events across 33 playable rooms (>128 u128 limit of legacy v4)
        res = solve_challenge_rust(
            "C1_Relic", beam_width=64, max_steps=300, time_budget_s=5.0
        )
        assert res.backend == "rust"
        assert res.replay_valid is True
        assert res.steps > 0 and res.states_expanded > 0

    def test_solve_challenge_rust_respects_small_max_steps_and_time_budget(self):
        from scarlet.challenge_solver import solve_challenge_rust

        res = solve_challenge_rust(
            "C1_Relic", beam_width=16, max_steps=10, time_budget_s=1.0
        )
        assert res.backend == "rust"
        assert res.replay_valid is True
        assert res.steps <= 10


# =============================================================================
# F13 Boundaries: Companion HTTP & Route Advisor Backend Errors — 5 tests
# =============================================================================


class TestF13Boundaries:
    def test_companion_post_story_plan_rejects_invalid_sell_refund_ratio_400(
        self, companion_server
    ):
        save_dict = make_save_dict(
            room_id="Clocktower-00",
            pos=(12, 14),
            challenge_mode=False,
            mission_id=21,
            level=13,
            gold=10000,
        )
        write_encrypted_save(
            companion_server["userdata_dir"] / "autoSave1.save",
            save_dict,
            passphrase=companion_server["passphrase"],
        )
        for bad_ratio in (1.0, -0.5):
            status, body = http_json_request(
                f"{companion_server['base_url']}/api/scarlet/story_plan",
                method="POST",
                payload={"target_map_id": "M21_Clocktower", "sell_refund_ratio": bad_ratio},
            )
            assert status == 400
            assert isinstance(body, dict) and ("error" in body or body.get("status") == "ERROR")

    def test_companion_post_story_plan_rejects_malformed_json_400(
        self, companion_server
    ):
        # First verify POST /api/scarlet/story_plan is actually registered (do_POST parses
        # JSON before path routing, so malformed JSON alone would return 400 on unknown routes).
        probe_status, probe_body = http_json_request(
            f"{companion_server['base_url']}/api/scarlet/story_plan",
            method="POST",
            payload={},
        )
        assert isinstance(probe_body, dict)
        assert probe_status != 404 and probe_body.get("error") != "not_found", (
            f"POST /api/scarlet/story_plan is not registered: status={probe_status}, body={probe_body}"
        )
        assert probe_status < 500

        status, body = http_json_request(
            f"{companion_server['base_url']}/api/scarlet/story_plan",
            method="POST",
            raw_body=b"{not-valid-json",
        )
        assert status == 400
        assert isinstance(body, dict) and "error" in body

    def test_companion_get_story_plan_empty_userdata_dir_no_500(self, companion_server):
        # Empty userdata_dir (no .save files) must hit the registered /api/scarlet/story_plan
        # handler and return clean JSON (200 EMPTY or 400 domain error), NEVER 404 not_found or 500.
        status, body = http_json_request(
            f"{companion_server['base_url']}/api/scarlet/story_plan"
        )
        assert isinstance(body, dict)
        assert body.get("error") != "not_found", (
            f"GET /api/scarlet/story_plan is not registered (got generic 404): {body}"
        )
        assert status in (200, 400), f"Expected 200 or 400 for empty userdata dir, got {status}: {body}"
        assert status < 500

    def test_companion_post_live_advice_missing_save_payload_returns_400(
        self, companion_server
    ):
        status, body = http_json_request(
            f"{companion_server['base_url']}/api/scarlet/live_advice",
            method="POST",
            payload={},
        )
        assert status == 400
        assert isinstance(body, dict) and "error" in body

    def test_route_advisor_invalid_backend_raises_value_error(self, scarlet_db):
        from scarlet.live_save import align_snapshot_to_database
        from scarlet.route_advisor import plan_live_routes

        snap = make_challenge_snapshot(
            scarlet_db, "C1_Relic", override_room="Relic_01", override_pos=(12, 11)
        )
        residual = align_snapshot_to_database(snap, scarlet_db)
        with pytest.raises(ValueError):
            plan_live_routes(residual, scarlet_db, backend="unknown_backend")

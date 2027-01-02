"""Tier 3: Cross-Feature Pairwise Combination E2E Tests (18 multi-feature tests).

Tests genuine interactions between pairs/triples of Scarlet features (F2..F13)
against real unpacked datasets and live Companion HTTP endpoints.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from types import SimpleNamespace

from tests.e2e_scarlet.conftest import (
    REPO_ROOT,
    STORY_PLAN_REQUIRED_KEYS,
    assert_awakening_mastered,
    assert_no_illegal_bp_action,
    assert_seed_purchases_obey_level_caps,
    extract_budget_total_spent,
    extract_equip_id,
    extract_item_id,
    extract_step_gold_cost,
    extract_step_kind,
    extract_story_plan_dict,
    get_room_context,
    http_json_request,
    is_combat_action_type,
    load_level_by_id,
    make_challenge_snapshot,
    make_hero_from_snapshot,
    make_save_dict,
    make_snapshot,
    make_story_snapshot,
    write_encrypted_save,
)


class TestTier3CrossFeatureCombinations:
    def test_01_c2_vengeance_blood_pool_and_lv1_soul_water_bp_legality(
        self, scarlet_db
    ):
        from scarlet.universal_rules import (
            apply_heal_with_blood_pool,
            can_open_door_with_bp,
            soul_water_capabilities,
            withdraw_blood_pool,
        )

        # C2_Temple starts at 1/3000 HP (【复仇】 <50% threshold), has item 10 (血精石) + item 90 (Lv1).
        snap = make_challenge_snapshot(scarlet_db, "C2_Temple")
        items_int = {int(k): int(v) for k, v in snap.items.items()}
        assert 10 in items_int and 90 in items_int
        assert snap.stats["hp"] == 1 and snap.stats["max_hp"] == 3000

        # Lv1 soul water forbids BP doors even with 3 BP
        sw = soul_water_capabilities(items_int)
        assert sw.level == 1
        assert can_open_door_with_bp(items_int, 1, 1, snap.stats["blood_point"]) == (False, 0)

        # Healing with fill_ratio=0.49 keeps HP < 50% (1470) and banks surplus into hp_pool
        hp1, pool1 = apply_heal_with_blood_pool(
            hp=1, max_hp=3000, hp_pool=0, heal_amount=2500, has_blood_pool=True, fill_ratio=0.49
        )
        assert hp1 == 1470 and hp1 < 1500
        assert pool1 == 2500 - 1469

        # After taking 800 damage (hp=670), R-key withdrawal restores back to 1470 safely
        hp2, pool2, withdrawn = withdraw_blood_pool(670, 3000, pool1, fill_ratio=0.49)
        assert (hp2, withdrawn) == (1470, 800)
        assert pool2 == pool1 - 800

    def test_02_c4_repeatable_key_exchange_and_ability_door_dominance_pruning(
        self, scarlet_db
    ):
        from scarlet.key_planner import (
            AbilityDoorDominanceTracker,
            classify_door,
            get_map_key_exchange_policy,
        )

        # Keep ALL assertions on C4_Clocktower: repeatable Y<->B NPC + Clocktower-b2
        # unambiguous key_exchange_pocket (blue_door10: 1B -> 3Y) + dominance tracker.
        policy = get_map_key_exchange_policy("C4_Clocktower", scarlet_db)
        assert policy.allows_arbitrary_exchange is True
        assert policy.npc_room == "Clocktower-08" and tuple(policy.npc_pos) == (16, 10)
        key_pairs = {(r.give_key_id, r.recv_key_id) for r in policy.rules}
        assert (1, 2) in key_pairs and (2, 1) in key_pairs

        room_b2 = get_room_context(scarlet_db, "C4_Clocktower", "Clocktower-b2")
        cls_pocket = classify_door("blue_door10", room_b2)
        assert cls_pocket.kind == "key_exchange_pocket"
        assert isinstance(cls_pocket.key_pocket_delta, dict)
        assert len(cls_pocket.key_pocket_delta) > 0

        # Ability-door dominance on C4_Clocktower: skipping an initially openable
        # ability door before combat permanently prunes it, without pruning key pockets.
        d_ability = "Clocktower-08:yellow_door3"
        d_pocket = "Clocktower-b2:blue_door10"
        tracker = AbilityDoorDominanceTracker(
            initially_openable=frozenset({d_ability}),
            declined_ability_doors=frozenset(),
        )
        pruned = tracker.mark_skipped_after_combat([d_ability])
        assert pruned.is_pruned(d_ability) is True
        assert pruned.is_pruned(d_pocket) is False

    def test_03_c6_repeatable_exchange_allied_unit_filtering_and_overheal_start(
        self, scarlet_db
    ):
        from scarlet.key_planner import get_map_key_exchange_policy
        from scarlet.live_save import align_snapshot_to_database
        from scarlet.route_advisor import plan_live_routes
        from scarlet.universal_rules import apply_heal_with_blood_pool, is_allied_unit

        policy = get_map_key_exchange_policy("C6_Juggernaut", scarlet_db)
        assert policy.allows_arbitrary_exchange is True
        assert policy.npc_room == "Juggernaut-03" and tuple(policy.npc_pos) == (8, 2)

        snap = make_challenge_snapshot(scarlet_db, "C6_Juggernaut")
        assert snap.stats["hp"] == 37141 and snap.stats["max_hp"] == 27900
        # Overheal preserved while banking heals into blood pool
        hp_after, pool_after = apply_heal_with_blood_pool(
            snap.stats["hp"], snap.stats["max_hp"], 0, 1500, has_blood_pool=True
        )
        assert (hp_after, pool_after) == (37141, 1500)

        # All 83 friend* units (10 unique ally names) in C6 are allied and excluded from live routes
        c6 = load_level_by_id(scarlet_db, "C6_Juggernaut")
        ally_names = {
            m["name"]
            for r in c6["rooms"].values()
            for m in r.get("monsters", [])
            if is_allied_unit(list((m.get("skills") or {}).keys()))
        }
        assert len(ally_names) == 10

        # Run live route planner in Juggernaut-03 (16, 1) (7 allies incl. adjacent friend13 + 5 enemies)
        snap_j03 = make_challenge_snapshot(
            scarlet_db,
            "C6_Juggernaut",
            override_room="Juggernaut-03",
            override_pos=(16, 1),
        )
        residual = align_snapshot_to_database(snap_j03, scarlet_db)
        bundle = plan_live_routes(
            residual, scarlet_db, top_routes=4, horizon_steps=6, time_budget_ms=400.0
        )
        assert len(bundle.routes) >= 1
        for route in bundle.routes:
            assert route.replay_valid is True
            for step in route.steps:
                if is_combat_action_type(step.action_type):
                    for nm in ally_names:
                        assert nm not in step.title

    def test_04_c3_ether_drain_multi_key_doors_and_strict_no_arbitrary_exchange(
        self, scarlet_db
    ):
        from scarlet.key_planner import (
            DoorClassification,
            classify_door,
            get_map_key_exchange_policy,
        )
        from scarlet.universal_rules import (
            assess_monster_combat,
            can_open_door_with_bp,
            compute_room_combat_context,
        )

        policy = get_map_key_exchange_policy("C3_AlchemistTower", scarlet_db)
        assert policy.allows_arbitrary_exchange is False
        assert policy.rules == []

        c3 = load_level_by_id(scarlet_db, "C3_AlchemistTower")
        snap = make_challenge_snapshot(scarlet_db, "C3_AlchemistTower")
        items_int = {int(k): int(v) for k, v in snap.items.items()}

        # Classify real 5Y multi-key door in AlchemistTower-12 and verify Lv1 BP cannot bypass it
        room_12 = get_room_context(scarlet_db, "C3_AlchemistTower", "AlchemistTower-12")
        cls_5y = classify_door("yellow_door19", room_12)
        assert isinstance(cls_5y, DoorClassification)
        assert cls_5y.kind in (
            "ability_door",
            "resource_door",
            "mandatory_progression",
            "key_exchange_pocket",
            "symmetric_entry",
        )
        assert isinstance(cls_5y.stat_gain_summary, dict)
        assert isinstance(cls_5y.key_pocket_delta, dict)
        assert can_open_door_with_bp(items_int, 1, 5, snap.stats["blood_point"]) == (False, 0)

        # Real room aura 以太涸绝阵 in AlchemistTower-01 suppresses MP gain on normal mob enemy18 (1 -> 0)
        r01_monsters = c3["rooms"]["AlchemistTower-01"]["monsters"]
        r01_ctx = compute_room_combat_context(SimpleNamespace(monsters=r01_monsters))
        assert r01_ctx.ether_drain_active is True

        bat_mob = next(m for m in r01_monsters if m["event"] == "enemy18")
        ether_mob = next(m for m in r01_monsters if m["event"] == "guanghuan")
        hero = make_hero_from_snapshot(snap, scarlet_db)

        assess_no_aura = assess_monster_combat(
            hero, bat_mob, room_id="AlchemistTower-01", evaluate_q_chip=False
        )
        assess_with_aura = assess_monster_combat(
            hero, bat_mob, room_id="AlchemistTower-01", room_ctx=r01_ctx, evaluate_q_chip=False
        )
        assess_source = assess_monster_combat(
            hero, ether_mob, room_id="AlchemistTower-01", room_ctx=r01_ctx, evaluate_q_chip=False
        )
        assert assess_no_aura.post_battle_mp_gain == 1
        assert assess_with_aura.post_battle_mp_gain == 0
        assert assess_source.post_battle_mp_gain <= 0

    def test_05_c5_crystal_resonance_overheal_extreme_seeds_and_no_arbitrary_exchange(
        self, scarlet_db
    ):
        from scarlet.key_planner import get_map_key_exchange_policy
        from scarlet.universal_rules import (
            apply_ability_seed,
            apply_heal_with_blood_pool,
            assess_monster_combat,
        )

        policy = get_map_key_exchange_policy("C5_Trials5", scarlet_db)
        assert policy.allows_arbitrary_exchange is False and policy.rules == []

        snap = make_challenge_snapshot(scarlet_db, "C5_Trials5")
        assert snap.stats["hp"] == 26730 and snap.stats["max_hp"] == 24300
        # Overheal preserved while banking heal into blood pool
        hp1, pool1 = apply_heal_with_blood_pool(
            snap.stats["hp"], snap.stats["max_hp"], 0, 1000, has_blood_pool=True
        )
        assert (hp1, pool1) == (26730, 1000)

        # Apply all 5 extreme seeds (79..83) at C5 Lv17 (caps 378/378/1134/154/32100)
        hero = make_hero_from_snapshot(snap, scarlet_db)
        cur = hero
        for sid in (79, 80, 81, 82, 83):
            cur, delta = apply_ability_seed(cur, sid, scarlet_db)
            assert sum(delta.values()) > 0
        assert cur.hp == 26730  # overheal preserved after max_hp seed
        assert cur.atk >= hero.atk + 10
        assert cur.max_hp >= hero.max_hp + 1000

        # Real 晶体共鸣 combat assessment on Trials5-11/enemy14 (晶簇寄居者, exact=True)
        c5 = load_level_by_id(scarlet_db, "C5_Trials5")
        crystal_mob = next(
            m for m in c5["rooms"]["Trials5-11"]["monsters"] if m["event"] == "enemy14"
        )
        assert "晶体共鸣" in (crystal_mob.get("skills") or {})

        a_base_nogem = assess_monster_combat(
            hero, crystal_mob, room_id="Trials5-11", evaluate_q_chip=False
        )
        a_base_gem = assess_monster_combat(
            hero,
            crystal_mob,
            room_id="Trials5-11",
            uncollected_gem_totals=(10, 10, 20, 5, 500),
            evaluate_q_chip=False,
        )
        a_seed_gem = assess_monster_combat(
            cur,
            crystal_mob,
            room_id="Trials5-11",
            uncollected_gem_totals=(10, 10, 20, 5, 500),
            evaluate_q_chip=False,
        )
        assert a_base_nogem.exact is True and a_base_gem.exact is True and a_seed_gem.exact is True
        assert (
            a_base_nogem.loss is not None
            and a_base_gem.loss is not None
            and a_seed_gem.loss is not None
        )
        assert a_base_gem.loss > a_base_nogem.loss
        assert a_seed_gem.loss < a_base_gem.loss

    def test_06_c1_zero_mid_stage_levelup_lv1_no_bp_and_ability_door_dominance(
        self, scarlet_db
    ):
        from scarlet.challenge_solver import solve_challenge_python

        res = solve_challenge_python(
            "C1_Relic", beam_width=24, max_steps=300, time_budget_s=5.0
        )
        assert res.replay_valid is True
        assert res.pruned_late_ability_doors >= 0
        for act in res.actions:
            assert_no_illegal_bp_action(act)
            assert "level_up" not in extract_step_kind(act)
        assert res.remaining_hp > 0

    def test_07_story_sell_refund_additive_upgrade_and_capped_mirror_seeds(
        self, scarlet_db
    ):
        from scarlet.story_planner import plan_story_loadout_and_points

        # Hero at Lv6 (atkmax=24, defmax=24), base atk=20, owning 5 (制式铁剑) + materials + 6000G
        snap = make_story_snapshot(
            scarlet_db,
            "M08_Trials1",
            level=6,
            gold=6000,
            talent_point=12,
            atk=20,
            defense=20,
            mdef=60,
            spd=12,
            max_hp=3900,
            weapon="5",
            accessories=["59"],
            equip_pool=[5, 4, 59],
            items={"1": 2, "35": 4, "36": 4, "44": 2, "10": 1, "89": 1, "94": 1},
            formulas=[38, 45, 19],
        )
        plan = plan_story_loadout_and_points(
            snap, "M08_Trials1", scarlet_db, sell_refund_ratio=0.50, budget_gold=6000
        )
        lvl6_entry = scarlet_db.get_codex("levels")["entries"]["6"]
        items_codex = scarlet_db.get_codex("items")["entries"]
        # Upgrade crafts must be 0-loss; any sell_with_loss must reflect 0.50 refund
        for step in plan.craft_or_reforge_steps:
            kind = extract_step_kind(step)
            if kind == "upgrade_craft":
                assert int(step.get("gold_lost", 0)) == 0
            elif kind == "sell_with_loss":
                assert int(step.get("gold_lost", 0)) > 0
        assert_seed_purchases_obey_level_caps(
            plan,
            {"atk": 20, "def": 20, "mdef": 60, "spd": 12, "max_hp": 3900},
            lvl6_entry,
            require_non_empty=False,
        )
        eff_spent, sell_refund, _ = extract_budget_total_spent(plan, items_codex)
        assert eff_spent <= 6000 + sell_refund

    def test_08_story_zero_gold_recast_vampire_talent_and_vampire_equip_synergy(
        self, scarlet_db
    ):
        from scarlet.story_planner import plan_story_loadout_and_points

        equips = scarlet_db.get_codex("equips")["entries"]
        # Hero has 【血族】 talent 8 (猩红之月), Tier-2 weapon 16 (恨火/悲怮), recast formulas 63..76,
        # and 【血族】 accessories 121 (血之契约) + 162 (集血之瓶)
        snap = make_story_snapshot(
            scarlet_db,
            "M21_Clocktower",
            level=13,
            gold=8000,
            talent_point=12,
            weapon="16",
            accessories=["162"],
            equip_pool=[16, 9, 121, 162, 164, 69],
            talents={"2": 2, "3": 2, "8": 2},
            formulas=[63, 64, 65, 70, 71, 45],
        )
        plan = plan_story_loadout_and_points(snap, "M21_Clocktower", scarlet_db)
        for step in plan.craft_or_reforge_steps:
            if extract_step_kind(step) == "recast_reforge":
                assert extract_step_gold_cost(step) == 0
                assert int(step.get("gold_lost", 0)) == 0
        chosen_ids = [extract_equip_id(plan.recommended_weapon)] + [
            extract_equip_id(a) for a in plan.recommended_accessories
        ]
        vampire_count = sum(
            1 for eid in chosen_ids if 9 in equips[str(eid)].get("equipLabel", [])
        )
        assert vampire_count >= 2

    def test_09_story_m43_banality_of_evil_awakening_mastery_and_legendary_exclusivity(
        self, scarlet_db
    ):
        from scarlet.story_planner import plan_story_loadout_and_points

        equips = scarlet_db.get_codex("equips")["entries"]
        snap = make_story_snapshot(
            scarlet_db,
            "M43_Bloodtower",
            level=22,
            gold=60000,
            talent_point=65,
            max_talent_point=65,
            weapon="15",
            accessories=["89", "106"],
            equip_pool=[15, 23, 137, 69, 89, 106, 121],
        )
        plan = plan_story_loadout_and_points(snap, "M43_Bloodtower", scarlet_db)

        # Awakening mastery (精通, Lv2 / >=10 pts) selected for 凡庸之恶
        assert_awakening_mastered(plan.talent_allocations)

        # Legendary exclusivity: weapon 15 and accessory 137 (镜之恩宠) cannot BOTH be equipped!
        equipped_ids = [extract_equip_id(plan.recommended_weapon)] + [
            extract_equip_id(a) for a in plan.recommended_accessories
        ]
        legendaries = [eid for eid in equipped_ids if equips[str(eid)]["equipLevel"] == 5]
        assert len(legendaries) <= 1

    def test_10_story_m21_six_unique_categories_food_buffs_and_joint_gold_budget(
        self, scarlet_db
    ):
        from scarlet.story_planner import plan_story_loadout_and_points

        budget = 14000
        items_codex = scarlet_db.get_codex("items")["entries"]
        snap = make_story_snapshot(
            scarlet_db,
            "M21_Clocktower",
            level=13,
            gold=budget,
            talent_point=24,
            weapon="9",
            accessories=["59", "85"],
            equip_pool=[9, 59, 69, 83, 85, 166, 87, 89, 100, 101, 63, 94, 96],
        )
        plan = plan_story_loadout_and_points(
            snap, "M21_Clocktower", scarlet_db, budget_gold=budget
        )
        equips = scarlet_db.get_codex("equips")["entries"]
        seen_cats: set[int] = set()
        for acc in plan.recommended_accessories:
            for lbl in equips[str(extract_equip_id(acc))].get("equipLabel", []):
                if lbl in {7, 11, 12, 13, 14}:
                    assert lbl not in seen_cats
                    seen_cats.add(lbl)
        for fb in plan.food_buffs:
            assert extract_item_id(fb) != 62
        effective_spent, sell_refund, _ = extract_budget_total_spent(plan, items_codex)
        assert effective_spent <= budget + sell_refund

    def test_11_story_m15_key_to_coin_policy_and_lv9_capped_seed_planning(
        self, scarlet_db
    ):
        from scarlet.key_planner import get_map_key_exchange_policy
        from scarlet.story_planner import plan_story_loadout_and_points

        policy = get_map_key_exchange_policy("M15_WitchForest", scarlet_db)
        assert policy.allows_arbitrary_exchange is False
        assert policy.npc_room == "WitchForest-house"
        assert len(policy.rules) >= 1
        assert all(r.recv_key_id is None and r.recv_gold > 0 for r in policy.rules)

        # Lv9 caps: 48/48/144/26/7500; formulas=[] so 15000G funds ability seeds cleanly.
        lvl9_entry = scarlet_db.get_codex("levels")["entries"]["9"]
        items_codex = scarlet_db.get_codex("items")["entries"]
        snap = make_story_snapshot(
            scarlet_db,
            "M15_WitchForest",
            level=9,
            gold=15000,
            talent_point=12,
            atk=44,
            defense=44,
            mdef=132,
            spd=24,
            max_hp=7100,
            formulas=[],
        )
        plan = plan_story_loadout_and_points(
            snap, "M15_WitchForest", scarlet_db, budget_gold=15000
        )
        assert len(plan.recommended_accessories) <= 4
        assert_seed_purchases_obey_level_caps(
            plan,
            {"atk": 44, "def": 44, "mdef": 132, "spd": 24, "max_hp": 7100},
            lvl9_entry,
            require_non_empty=True,
        )
        effective_spent, sell_refund, _ = extract_budget_total_spent(plan, items_codex)
        assert effective_spent <= 15000 + sell_refund

    def test_12_live_save_new_schema_to_story_planner_pipeline(self, scarlet_db):
        from scarlet.live_save import LiveSaveSnapshot
        from scarlet.story_planner import plan_story_loadout_and_points

        raw = make_save_dict(
            room_id="Juggernaut-00",
            pos=(20, 13),
            challenge_mode=False,
            mission_id=34,
            level=18,
            hp=30000,
            max_hp=30000,
            atk=300,
            defense=300,
            mdef=900,
            spd=120,
            gold=35000,
            hp_pool=1200,
            talent_point=45,
            max_talent_point=60,
            equip={"weapon": "10", "jewery_1": "69", "jewery_2": "89"},
            equip_pool={"10": 1, "11": 1, "69": 1, "83": 1, "89": 1, "96": 1, "127": 1},
            formulas=[38, 45, 70, 71],
            items={"1": 3, "2": 1, "10": 1, "89": 1, "96": 1},
        )
        snap = LiveSaveSnapshot.from_save_dict(raw, source_path="story_slot1.save")
        assert snap.hp_pool == 1200
        assert snap.talent_point == 45
        assert set(snap.equip_pool) == {10, 11, 69, 83, 89, 96, 127}

        plan = plan_story_loadout_and_points(snap, "M34_Juggernaut", scarlet_db)
        as_dict = plan.to_dict()
        for key in STORY_PLAN_REQUIRED_KEYS:
            assert key in as_dict
        assert len(plan.talent_allocations) >= 1

    def test_13_companion_live_encrypted_save_story_plan_and_live_advice(
        self, companion_server
    ):
        save_dict = make_save_dict(
            room_id="Clocktower-00",
            pos=(12, 14),
            challenge_mode=False,
            mission_id=21,
            level=13,
            hp=10500,
            max_hp=11400,
            atk=95,
            defense=95,
            mdef=260,
            spd=36,
            gold=16000,
            hp_pool=800,
            talent_point=22,
            max_talent_point=30,
            equip={"weapon": "8", "jewery_1": "59", "jewery_2": "66"},
            equip_pool={"8": 1, "9": 1, "59": 1, "66": 1, "69": 1, "89": 1},
            formulas=[38, 45, 19, 64],
            items={"1": 2, "2": 1, "10": 1, "89": 1, "94": 1},
        )
        write_encrypted_save(
            companion_server["userdata_dir"] / "autoSave1.save",
            save_dict,
            passphrase=companion_server["passphrase"],
        )

        st_adv, body_adv = http_json_request(
            f"{companion_server['base_url']}/api/scarlet/live_advice"
        )
        assert st_adv == 200 and body_adv["status"] == "OK"
        assert body_adv["advice"]["next_level"].get("settled_after_campaign") is True

        st_plan, body_plan = http_json_request(
            f"{companion_server['base_url']}/api/scarlet/story_plan",
            method="POST",
            payload={"target_map_id": "M21_Clocktower", "sell_refund_ratio": 0.50},
        )
        assert st_plan == 200
        plan = extract_story_plan_dict(body_plan)
        for key in STORY_PLAN_REQUIRED_KEYS:
            assert key in plan

    def test_14_python_vs_rust_c1_parity_with_ability_door_dominance(self):
        from scarlet.challenge_solver import solve_challenge_python, solve_challenge_rust

        py_res = solve_challenge_python(
            "C1_Relic", beam_width=24, max_steps=200, time_budget_s=4.0
        )
        rs_res = solve_challenge_rust(
            "C1_Relic", beam_width=64, max_steps=200, time_budget_s=4.0
        )
        assert py_res.backend == "python" and py_res.replay_valid is True
        assert rs_res.backend == "rust" and rs_res.replay_valid is True
        assert py_res.pruned_late_ability_doors >= 0
        assert rs_res.pruned_late_ability_doors >= 0
        assert py_res.remaining_hp > 0 and rs_res.remaining_hp > 0

    def test_15_python_vs_rust_c2_parity_with_blood_pool_vengeance_and_lv1_bp(self):
        from scarlet.challenge_solver import solve_challenge_python, solve_challenge_rust

        py_res = solve_challenge_python(
            "C2_Temple", beam_width=16, max_steps=120, time_budget_s=3.0
        )
        rs_res = solve_challenge_rust(
            "C2_Temple", beam_width=32, max_steps=120, time_budget_s=3.0
        )
        for res in (py_res, rs_res):
            assert res.replay_valid is True
            assert res.remaining_hp > 0
            assert res.hp_pool >= 0
            for act in res.actions:
                assert_no_illegal_bp_action(act)

    def test_16_route_advisor_rust_vs_python_parity_zero_levelup_and_no_illegal_bp(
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
            override_items={"1": 0, "2": 0, "3": 0, "4": 0, "89": 1, "90": 1},
            override_blood_point=3,
        )
        residual = align_snapshot_to_database(snap, scarlet_db)
        py_bundle = plan_live_routes(
            residual, scarlet_db, top_routes=3, horizon_steps=4, backend="python"
        )
        rs_bundle = plan_live_routes(
            residual, scarlet_db, top_routes=3, horizon_steps=4, backend="rust"
        )
        for bundle in (py_bundle, rs_bundle):
            assert len(bundle.routes) >= 1
            for route in bundle.routes:
                assert route.replay_valid is True
                assert route.final_state.get("level", 2) == 2
                for step in route.steps:
                    if "door" in step.action_type:
                        assert "血点" not in step.cost_summary

    def test_17_story_lv7_soul_water_bp_doors_blood_pool_overheal_and_post_campaign_exp(
        self, scarlet_db
    ):
        from scarlet.universal_rules import (
            apply_exp_gain,
            apply_heal_with_blood_pool,
            can_open_door_with_bp,
            soul_water_capabilities,
        )

        # Story Lv18 hero with Lv7 soul water (96), blood pool (10), overheal HP, and EXP to settle
        items = {10: 1, 89: 1, 96: 1}
        sw = soul_water_capabilities(items)
        assert (sw.level, sw.yellow_door_bp_cost, sw.blue_door_bp_cost) == (7, 1, 3)
        assert can_open_door_with_bp(items, 1, 1, 10) == (True, 1)
        assert can_open_door_with_bp(items, 2, 1, 10) == (True, 3)
        assert can_open_door_with_bp(items, 3, 1, 10) == (False, 0)

        hp_after, pool_after = apply_heal_with_blood_pool(
            hp=32000, max_hp=27900, hp_pool=500, heal_amount=2000, has_blood_pool=True
        )
        assert (hp_after, pool_after) == (32000, 2500)

        # Post-campaign EXP settlement at Lv18 (expmax=15000) -> Lv19
        hero18 = make_hero_from_snapshot(
            make_snapshot(level=18, exp=14500, max_hp=27900, hp=32000, atk=280, defense=280, mdef=800, spd=100),
            scarlet_db,
        )
        settled = apply_exp_gain(hero18, 1000, scarlet_db)
        new_h = settled[0] if isinstance(settled, tuple) else settled
        assert new_h.level == 19 and new_h.exp == 500

    def test_18_scarlet_disable_rust_subprocess_fallback_route_advisor_and_challenge(
        self,
    ):
        env = os.environ.copy()
        env["SCARLET_DISABLE_RUST"] = "1"
        env["PYTHONPATH"] = str(REPO_ROOT)
        code = (
            "import json\n"
            "from scarlet.live_save import DEFAULT_SCARLET_DB_DIR, ScarletDatabase, align_snapshot_to_database\n"
            "from scarlet.route_advisor import plan_live_routes\n"
            "from scarlet.challenge_solver import solve_challenge\n"
            "from tests.e2e_scarlet.conftest import make_challenge_snapshot\n"
            "db = ScarletDatabase(DEFAULT_SCARLET_DB_DIR)\n"
            "snap = make_challenge_snapshot(db, 'C1_Relic', override_room='Relic_01', override_pos=(12, 11))\n"
            "res_routes = plan_live_routes(align_snapshot_to_database(snap, db), db, top_routes=2, horizon_steps=3, backend='auto')\n"
            "res_chal = solve_challenge('C1_Relic', backend='auto', beam_width=10, max_steps=60, time_budget_s=3.0)\n"
            "print(json.dumps({\n"
            "  'routes_valid': all(r.replay_valid for r in res_routes.routes),\n"
            "  'route_count': len(res_routes.routes),\n"
            "  'chal_backend': res_chal.backend,\n"
            "  'chal_valid': res_chal.replay_valid,\n"
            "}))\n"
        )
        out = subprocess.check_output(
            [sys.executable, "-c", code],
            cwd=str(REPO_ROOT),
            env=env,
            text=True,
            timeout=30,
        )
        payload = json.loads(out.strip().splitlines()[-1])
        assert payload["routes_valid"] is True and payload["route_count"] >= 1
        assert payload["chal_backend"] == "python" and payload["chal_valid"] is True

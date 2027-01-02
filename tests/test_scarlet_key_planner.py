"""Comprehensive unit and integration tests for Milestone M2 (`scarlet/key_planner.py`).

Covers:
1. Per-map key-color exchange policy registry across ALL 44 unique missions / 50 level JSONs.
2. All 5 `DoorClassification` categories on real dataset rooms AND synthetic edge cases
   (including misnamed Godot doors, multi-key doors, chained doors, OOB coordinates, allied units).
3. `AbilityDoorDominanceTracker` immutability, no-late-skim pruning, and strict non-pruning invariants.
4. `summarize_campaign_key_economy` verified across C1–C6 (including `Temple_13` dedup & C6 initial keys).
5. `scarlet/route_advisor.py` integration: dominance pruning, exact multi-key costs, repeatable NPC
   `key_exchange` reachability + anti-ping-pong + anti-arbitrage scoring, and `replay_valid=True`.
6. `scarlet/advisor.py` integration: `door_classification` annotations, `key_exchange_policy`,
   `key_economy`, no-late-skim & key-deficit warnings, and `"低血线预警"` preserved at `warnings[0]`.
7. Zero `scarlet/` <-> `mota/` cross-imports.
"""
from __future__ import annotations

import ast
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from scarlet.advisor import generate_tactical_advice
from scarlet.key_planner import (
    AbilityDoorDominanceTracker,
    DoorClassification,
    DoorRoomContext,
    KeyExchangeRule,
    MapKeyExchangePolicy,
    canonical_door_id,
    classify_door,
    get_map_key_exchange_policy,
    summarize_campaign_key_economy,
)
from scarlet.live_save import (
    LiveSaveSnapshot,
    ScarletDatabase,
    align_snapshot_to_database,
    build_challenge_initial_snapshot,
)
from scarlet.route_advisor import (
    ResidualRouteEnv,
    SimAction,
    _generate_candidate_actions,
    _score_state,
    plan_live_routes,
    verify_route_replay,
)


@pytest.fixture(scope="module")
def db() -> ScarletDatabase:
    return ScarletDatabase()


def _make_challenge_snapshot(
    db: ScarletDatabase,
    challenge_key: str,
    *,
    room_id: str | None = None,
    pos: tuple[int, int] | None = None,
    hp: int | None = None,
    atk: int | None = None,
    defense: int | None = None,
    yellow: int | None = None,
    blue: int | None = None,
    red: int | None = None,
    green: int | None = None,
) -> LiveSaveSnapshot:
    snap = build_challenge_initial_snapshot(db, challenge_key)
    keys = dict(snap.keys)
    items = dict(snap.items)
    for kname, kid, val in (
        ("yellow", "1", yellow),
        ("blue", "2", blue),
        ("red", "3", red),
        ("green", "4", green),
    ):
        if val is not None:
            keys[kname] = int(val)
            items[kid] = int(val)
    stats = dict(snap.stats)
    if hp is not None:
        stats["hp"] = int(hp)
    if atk is not None:
        stats["atk"] = int(atk)
    if defense is not None:
        stats["def"] = int(defense)
    return replace(
        snap,
        room_id=room_id if room_id is not None else snap.room_id,
        pos=pos if pos is not None else snap.pos,
        stats=stats,
        keys=keys,
        items=items,
    )


# ---------------------------------------------------------------------------
# 1. Per-Map Key Color Exchange Policy Registry (All 44 Missions / 50 JSONs)
# ---------------------------------------------------------------------------

def test_all_50_dataset_levels_audited_key_exchange_policies(db: ScarletDatabase) -> None:
    """Verify exact audited key-exchange policy across all 44 unique missions (50 JSON files)."""
    levels_by_cat = db.index["levels"]
    all_metas = [m for cat in ("challenge", "main", "side", "hub") for m in levels_by_cat[cat]]
    unique_mission_ids = {m["mission_id"] for m in all_metas}
    assert len(all_metas) == 50
    assert len(unique_mission_ids) == 44

    arbitrary_ids: set[str] = set()
    coin_only_ids: set[str] = set()
    strict_ids: set[str] = set()

    for meta in all_metas:
        mid = meta["id"]
        policy = get_map_key_exchange_policy(mid, db)
        assert isinstance(policy, MapKeyExchangePolicy)
        assert policy.map_id == mid
        serialized = policy.to_dict()
        assert serialized["map_id"] == mid

        if policy.allows_arbitrary_exchange:
            arbitrary_ids.add(mid)
            assert policy.npc_room in ("Clocktower-08", "Juggernaut-03")
            assert policy.npc_pos in ((16, 10), (8, 2))
            assert len(policy.rules) >= 2
            # Must contain repeatable Y->B and B->Y cross-color rules
            pairs = {(r.give_key_id, r.recv_key_id) for r in policy.rules}
            assert (1, 2) in pairs and (2, 1) in pairs
            assert all(r.repeatable for r in policy.rules)
        elif policy.rules:
            coin_only_ids.add(mid)
            assert mid == "M15_WitchForest"
            assert policy.npc_room == "WitchForest-house"
            assert policy.npc_pos == (7, 11)
            assert all(r.recv_key_id is None and r.recv_count == 0 and r.recv_gold > 0 for r in policy.rules)
        else:
            strict_ids.add(mid)
            assert policy.npc_room is None
            assert policy.npc_pos is None
            assert policy.rules == []

    assert arbitrary_ids == {"C4_Clocktower", "M21_Clocktower", "C6_Juggernaut", "M34_Juggernaut"}
    assert coin_only_ids == {"M15_WitchForest"}
    assert len(strict_ids) == 45
    assert {"C1_Relic", "C2_Temple", "C3_AlchemistTower", "C5_Trials5"}.issubset(strict_ids)


def test_map_key_exchange_policy_normalization_custom_ratios_and_unknown(db: ScarletDatabase) -> None:
    """Short aliases, paths, case variants, custom ratios, and unknown map IDs all resolve safely."""
    for alias, expected_room, expected_pos in (
        ("C4", "Clocktower-08", (16, 10)),
        ("c4_clocktower.json", "Clocktower-08", (16, 10)),
        ("levels/challenge/C4_Clocktower.json", "Clocktower-08", (16, 10)),
        ("M21", "Clocktower-08", (16, 10)),
        ("Clocktower", "Clocktower-08", (16, 10)),
        ("C6", "Juggernaut-03", (8, 2)),
        ("M34", "Juggernaut-03", (8, 2)),
        ("levels/main/M34_Juggernaut.json", "Juggernaut-03", (8, 2)),
        ("Juggernaut", "Juggernaut-03", (8, 2)),
    ):
        p = get_map_key_exchange_policy(alias, db)
        assert p.allows_arbitrary_exchange is True
        assert p.npc_room == expected_room
        assert p.npc_pos == expected_pos

    # Custom exchange ratios override defaults on arbitrary-exchange maps
    custom = [KeyExchangeRule(give_key_id=1, give_count=4, recv_key_id=2, recv_count=1)]
    p_custom = get_map_key_exchange_policy("C4_Clocktower", db, exchange_ratios=custom)
    assert p_custom.allows_arbitrary_exchange is True
    assert p_custom.rules == custom

    # M15 WitchForest alias -> coin only, NO arbitrary exchange
    for alias in ("M15", "WitchForest", "levels/side/M15_WitchForest.json"):
        p_wf = get_map_key_exchange_policy(alias, db)
        assert p_wf.allows_arbitrary_exchange is False
        assert p_wf.npc_room == "WitchForest-house"
        assert p_wf.npc_pos == (7, 11)
        assert len(p_wf.rules) >= 1 and all(r.recv_key_id is None and r.recv_gold > 0 for r in p_wf.rules)

    # Strict challenge aliases and unknown/empty IDs -> safe strict fallback
    for alias in ("C1", "C2", "C3", "C5", "UnknownMap_999", "", "   "):
        p_strict = get_map_key_exchange_policy(alias, db)
        assert p_strict.allows_arbitrary_exchange is False
        assert p_strict.npc_room is None
        assert p_strict.npc_pos is None
        assert p_strict.rules == []


# ---------------------------------------------------------------------------
# 2. All 5 DoorClassification Kinds (Real Dataset Rooms + Synthetic Edge Cases)
# ---------------------------------------------------------------------------

def test_classify_door_all_five_kinds_on_real_challenge_maps(db: ScarletDatabase) -> None:
    """Verify all 5 DoorClassification categories + misnamed/multi-key/chained doors on real JSON maps."""
    c1 = db.load_level("levels/challenge/C1_Relic.json")
    c2 = db.load_level("levels/challenge/C2_Temple.json")
    c3 = db.load_level("levels/challenge/C3_AlchemistTower.json")
    c5 = db.load_level("levels/challenge/C5_Trials5.json")
    c6 = db.load_level("levels/challenge/C6_Juggernaut.json")

    # 1. mandatory_progression: Ability Seed, Portal, Pickaxe chain, EXP/Boss, misnamed doors
    c1_seed = classify_door("Relic_04:red_door", c1)
    assert c1_seed.kind == "mandatory_progression"
    assert c1_seed.guards_seed is True
    assert c1_seed.guards_exp_monster is True
    assert c1_seed.guards_progression is True
    assert c1_seed.key_item_id == 3 and c1_seed.key_cost == 1

    c1_portal = classify_door("Relic_14:red_door", c1)
    assert c1_portal.kind == "mandatory_progression"
    assert c1_portal.guards_portal is True

    c3_pickaxe = classify_door("AlchemistTower-B01:blue_door19", c3)
    assert c3_pickaxe.kind == "mandatory_progression"
    assert c3_pickaxe.guards_progression is True

    # Misnamed Godot doors: MUST inspect check_item_id & check_item_value, NEVER event name
    c2_misnamed_3r = classify_door("Temple_16:yellow_door11", c2)
    assert c2_misnamed_3r.kind == "mandatory_progression"
    assert c2_misnamed_3r.key_item_id == 3
    assert c2_misnamed_3r.key_cost == 3
    assert c2_misnamed_3r.key_pocket_delta.get(3) == -3

    c5_misnamed_3b = classify_door("Trials5-16:yellow_door43", c5)
    assert c5_misnamed_3b.kind == "mandatory_progression"
    assert c5_misnamed_3b.key_item_id == 2
    assert c5_misnamed_3b.key_cost == 3

    c6_misnamed_1g = classify_door("Juggernaut-36:red_door5", c6)
    assert c6_misnamed_1g.kind == "mandatory_progression"
    assert c6_misnamed_1g.key_item_id == 4
    assert c6_misnamed_1g.key_cost == 1

    # 2. ability_door (pure permanent stats, no progression/seed/exp/boss/portal)
    c2_hpmax = classify_door("Temple_00:yellow_door13", c2)
    assert c2_hpmax.kind == "ability_door"
    assert c2_hpmax.stat_gain_summary == {"HPMAX": 200}
    assert c2_hpmax.key_item_id == 1 and c2_hpmax.key_cost == 1

    c2_2y_atk = classify_door("Temple_Boss_01:yellow_door20", c2)
    assert c2_2y_atk.kind == "ability_door"
    assert c2_2y_atk.stat_gain_summary == {"ATK": 128}
    assert c2_2y_atk.key_item_id == 1 and c2_2y_atk.key_cost == 2
    assert c2_2y_atk.key_pocket_delta == {1: -2}

    c1_pure_ability = classify_door("Relic_08:yellow_door", c1)
    assert c1_pure_ability.kind == "ability_door"
    assert c1_pure_ability.stat_gain_summary == {"ATK": 1}

    c3_mdef = classify_door("AlchemistTower-04:yellow_door14", c3)
    assert c3_mdef.kind == "ability_door"
    assert c3_mdef.stat_gain_summary == {"MDEF": 48}

    # 3. key_exchange_pocket (finite one-time physical color swap)
    c1_3y_1b = classify_door("Relic_12_1:yellow_door9", c1)
    assert c1_3y_1b.kind == "key_exchange_pocket"
    assert c1_3y_1b.key_item_id == 1 and c1_3y_1b.key_cost == 3
    assert c1_3y_1b.key_pocket_delta == {1: -3, 2: 1}

    c3_3b_1r_chain = classify_door("AlchemistTower-A01:blue_door5", c3)
    assert c3_3b_1r_chain.kind == "key_exchange_pocket"
    assert c3_3b_1r_chain.key_pocket_delta == {2: -3, 3: 1}

    c3_1r_3b = classify_door("AlchemistTower-A01:red_door", c3)
    assert c3_1r_3b.kind == "key_exchange_pocket"
    assert c3_1r_3b.key_pocket_delta == {2: 3, 3: -1}

    # 4. resource_door (HP/MP/gold only, no permanent stat gain)
    c1_hp_only = classify_door("Relic_01:yellow_door12", c1)
    assert c1_hp_only.kind == "resource_door"
    assert c1_hp_only.stat_gain_summary == {}

    # 5. symmetric_entry (multiple distinct doors opening into the SAME enclosed chamber)
    c3_sym_1 = classify_door("AlchemistTower-07:blue_door3", c3)
    assert c3_sym_1.kind == "symmetric_entry"
    assert "AlchemistTower-07:yellow_door17" in c3_sym_1.sibling_door_ids

    c3_sym_2 = classify_door("AlchemistTower-B06:blue_door15", c3)
    assert c3_sym_2.kind == "symmetric_entry"
    assert "AlchemistTower-B06:yellow_door75" in c3_sym_2.sibling_door_ids
    assert c3_sym_2.stat_gain_summary == {"ATK": 16}


def test_classify_door_synthetic_edge_cases_and_polymorphic_contexts() -> None:
    """Test ASCII grid, gridless behind-dict, OOB coords, allied filtering, cost_item=False, unknown fallback."""
    # 1. ASCII grid with symmetric Yellow (1Y) & Blue (1B) doors into a shared ATK chamber + OOB wall
    ascii_ctx = {
        "room_id": "SynthRoom",
        "grid": [
            "#######",
            "#P....#",
            "#.###.#",
            "#.....#",
            "#######",
        ],
        "doors": [
            {"event": "d_yellow", "pos": [1, 2], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
            {"event": "d_blue", "pos": [5, 2], "check_item_id": 2, "check_item_value": 1, "cost_item": True},
        ],
        "consumables": [
            {"type": "ATK", "value": 10, "pos": [3, 3]},
        ],
        "wall_cells": [[-5, -5], [99, 99]],  # OOB must not crash
    }
    c_sym = classify_door("d_yellow", ascii_ctx)
    assert c_sym.kind == "symmetric_entry"
    assert "SynthRoom:d_blue" in c_sym.sibling_door_ids
    assert c_sym.stat_gain_summary == {"ATK": 10}

    # 2. Gridless synthetic context: allied unit (`自卫反击`) MUST NOT count as hostile EXP monster
    ally_ctx = {
        "room_id": "AllyRoom",
        "door": {"event": "d_stat", "check_item_id": 1, "check_item_value": 5, "cost_item": True},
        "behind_consumables": [{"type": "DEF", "value": 12}],
        "behind_monsters": [{"name": "友军守卫", "exp": 50, "skills": {"自卫反击": 1}}],
    }
    c_ally = classify_door("d_stat", ally_ctx)
    assert c_ally.kind == "ability_door"
    assert c_ally.key_cost == 5
    assert c_ally.key_pocket_delta == {1: -5}
    assert c_ally.guards_exp_monster is False

    # 3. Gridless synthetic context: Boss (`is_boss` or `命落终影`) & cost_item=False
    boss_ctx = {
        "room_id": "BossRoom",
        "door": {"event": "d_green", "check_item_id": 4, "check_item_value": 3, "cost_item": False},
        "behind_monsters": [{"name": "终末之影", "exp": 0, "skills": {"命落终影": 1}}],
    }
    c_boss = classify_door("d_green", boss_ctx)
    assert c_boss.kind == "mandatory_progression"
    assert c_boss.guards_boss is True
    assert c_boss.key_item_id == 4 and c_boss.key_cost == 3
    assert c_boss.key_pocket_delta == {}  # cost_item=False must not deduct keys

    # 4. Script / non-key gate (check_item_id == 0)
    script_ctx = {
        "room_id": "GateRoom",
        "door": {"event": "gate0", "check_item_id": 0, "check_item_value": 0, "cost_item": False},
        "behind_consumables": [{"type": "ATK", "value": 5}],
    }
    c_gate = classify_door("gate0", script_ctx)
    assert c_gate.kind == "mandatory_progression"
    assert c_gate.key_item_id == 0 and c_gate.key_cost == 0

    # 5. Unknown / missing door_id -> safe conservative fallback (never ability_door)
    c_missing = classify_door("nonexistent_door", ascii_ctx)
    assert c_missing.kind == "mandatory_progression"
    assert c_missing.guards_progression is True


# ---------------------------------------------------------------------------
# 3. AbilityDoorDominanceTracker Immutability & Strict Non-Pruning Invariants
# ---------------------------------------------------------------------------

def test_ability_door_dominance_tracker_immutability_and_invariants() -> None:
    """Tracker must be immutable, prune skipped ability doors, and NEVER prune non-ability doors."""
    t0 = AbilityDoorDominanceTracker()
    t1 = t0.register_openable(["R1:ability_a", "R1:ability_b"])
    assert t0.initially_openable == frozenset()
    assert t1.initially_openable == frozenset({"R1:ability_a", "R1:ability_b"})
    assert not t1.is_pruned("R1:ability_a")

    # Skip ability_a before combat -> permanently pruned; ability_c never openable -> not pruned
    t2 = t1.mark_skipped_after_combat(["R1:ability_a"])
    assert not t1.is_pruned("R1:ability_a")  # immutability preserved
    assert t2.is_pruned("R1:ability_a")
    assert not t2.is_pruned("R1:ability_b")
    assert not t2.is_pruned("R1:ability_c")

    # Strict filter_prunable_ability_doors invariant
    classifications = {
        "d_pure": DoorClassification("d_pure", "ability_door", {"ATK": 4}, {1: -1}, key_item_id=1, key_cost=1),
        "d_seed": DoorClassification("d_seed", "ability_door", {"ATK": 4}, {1: -1}, key_item_id=1, key_cost=1, guards_seed=True),
        "d_exp": DoorClassification("d_exp", "ability_door", {"ATK": 4}, {1: -1}, key_item_id=1, key_cost=1, guards_exp_monster=True),
        "d_boss": DoorClassification("d_boss", "ability_door", {"ATK": 4}, {1: -1}, key_item_id=1, key_cost=1, guards_boss=True),
        "d_portal": DoorClassification("d_portal", "ability_door", {"ATK": 4}, {1: -1}, key_item_id=1, key_cost=1, guards_portal=True),
        "d_mand": DoorClassification("d_mand", "mandatory_progression", {}, {3: -1}, key_item_id=3, key_cost=1, guards_progression=True),
        "d_pocket": DoorClassification("d_pocket", "key_exchange_pocket", {}, {1: -3, 2: 1}, key_item_id=1, key_cost=3),
        "d_sym": DoorClassification("d_sym", "symmetric_entry", {"ATK": 16}, {2: -1}, key_item_id=2, key_cost=1, sibling_door_ids=("d_sym2",)),
        "d_res": DoorClassification("d_res", "resource_door", {}, {1: -1}, key_item_id=1, key_cost=1),
    }
    prunable = AbilityDoorDominanceTracker.filter_prunable_ability_doors(classifications)
    assert prunable == frozenset({"d_pure"})


# ---------------------------------------------------------------------------
# 4. Campaign Key Economy Summary Across C1–C6
# ---------------------------------------------------------------------------

def test_summarize_campaign_key_economy_c1_to_c6_verified(db: ScarletDatabase) -> None:
    """Verify exact deduplicated supply, demand, net, multi-key, and misnamed counts across C1–C6."""
    expected = {
        "C1_Relic": (
            {1: 49, 2: 8, 3: 3, 4: 0},
            {1: 100, 2: 23, 3: 3, 4: 0},
            2,
            False,
        ),
        "C2_Temple": (
            {1: 54, 2: 15, 3: 8, 4: 0},
            {1: 123, 2: 39, 3: 7, 4: 0},  # Blue demand is 39 (deduplicated Temple_13 door2), NOT 41
            27,
            False,
        ),
        "C3_AlchemistTower": (
            {1: 182, 2: 57, 3: 18, 4: 0},
            {1: 266, 2: 111, 3: 29, 4: 0},
            15,
            False,
        ),
        "C4_Clocktower": (
            {1: 67, 2: 14, 3: 11, 4: 0},
            {1: 128, 2: 30, 3: 11, 4: 0},
            8,
            True,
        ),
        "C5_Trials5": (
            {1: 61, 2: 12, 3: 4, 4: 0},
            {1: 133, 2: 18, 3: 4, 4: 0},
            17,
            False,
        ),
        "C6_Juggernaut": (
            {1: 141, 2: 47, 3: 15, 4: 5},  # includes initial_state 3Y + 1B
            {1: 254, 2: 105, 3: 31, 4: 5},
            15,
            True,
        ),
    }

    for cid, (exp_sup, exp_dem, exp_multi, exp_arb) in expected.items():
        eco = summarize_campaign_key_economy(cid, db)
        assert eco["supply"] == exp_sup, f"{cid} supply mismatch"
        assert eco["demand"] == exp_dem, f"{cid} demand mismatch"
        assert eco["net"] == {k: exp_sup[k] - exp_dem[k] for k in (1, 2, 3, 4)}
        assert eco["deficit"] == {k: max(0, exp_dem[k] - exp_sup[k]) for k in (1, 2, 3, 4)}
        assert eco["multi_key_door_count"] == exp_multi
        assert eco["policy"]["allows_arbitrary_exchange"] is exp_arb
        assert sum(eco["classification_counts"].values()) > 0


# ---------------------------------------------------------------------------
# 5. route_advisor.py Integration: Dominance Pruning, Multi-Key, Key Exchange
# ---------------------------------------------------------------------------

def test_route_advisor_prunes_late_ability_doors_and_preserves_replay(db: ScarletDatabase) -> None:
    """Skipping an openable pure-stat ability door before combat permanently prunes it in search."""
    # Place hero in C1_Relic Relic_08 (9, 4) adjacent to pure hermetic ability_door Relic_08:yellow_door (8, 4)
    snap = _make_challenge_snapshot(db, "C1", room_id="Relic_08", pos=(9, 4), atk=80, defense=40, yellow=1)
    residual = align_snapshot_to_database(snap, db)
    level_data = db.load_level(residual.level_file)
    env = ResidualRouteEnv(residual, db, level_data, max_room_hops=1)

    s0 = env.initial_state
    # First collect any free items if present so battle & open_door are on the same frontier
    res_free = env.apply_action(s0, SimAction(kind="collect_free"))
    s_ready = res_free[0] if res_free is not None else s0

    openable = env.openable_pure_ability_doors(s_ready)
    assert "Relic_08:yellow_door" in openable

    # Take a survivable battle without opening Relic_08:yellow_door
    _, front_mons, _, _ = env.reachable_frontier(s_ready.blocker_mask)
    after_battle = None
    for meid in front_mons:
        step_res = env.apply_action(s_ready, SimAction(kind="battle", target_eid=meid))
        if step_res is not None:
            after_battle = step_res[0]
            break
    assert after_battle is not None
    assert after_battle.ability_tracker.is_pruned("Relic_08:yellow_door")

    # If combat unlocked immediate free pickups, collect them first so candidate generation reaches door evaluation
    res_free2 = env.apply_action(after_battle, SimAction(kind="collect_free"))
    after_battle_clean = res_free2[0] if res_free2 is not None else after_battle
    assert after_battle_clean.ability_tracker.is_pruned("Relic_08:yellow_door")

    # Candidate generator MUST prune Relic_08:yellow_door and increment counter
    counters: dict[str, int] = {}
    cands = _generate_candidate_actions(env, after_battle_clean, allow_doors=True, counters=counters)
    pruned_eids = {eid for eid, did in env.door_ids.items() if did == "Relic_08:yellow_door"}
    assert all(not (a.kind == "open_door" and a.target_eid in pruned_eids) for a in cands)
    assert counters.get("pruned_late_ability_doors", 0) >= 1

    # Full route planning remains replay-valid and exposes pruned_late_ability_doors
    bundle = plan_live_routes(residual, db, top_routes=3, horizon_steps=6, max_room_hops=1)
    assert len(bundle.routes) >= 1
    assert "pruned_late_ability_doors" in bundle.search_stats
    assert bundle.search_stats["pruned_late_ability_doors"] >= 1
    for rt in bundle.routes:
        assert rt.replay_valid is True


def test_route_advisor_multi_key_door_exact_cost_deduction(db: ScarletDatabase) -> None:
    """Opening a 2-Yellow door (`Temple_Boss_01:yellow_door20`) requires and deducts exactly 2 Yellow keys."""
    # Hero standing right next to Temple_Boss_01 yellow_door20 [9, 13] at [9, 12] -> check reachable pos
    c2_data = db.load_level("levels/challenge/C2_Temple.json")
    sroom = c2_data["rooms"]["Temple_Boss_01"]
    walls = {tuple(p) for p in sroom["wall_cells"]} | {tuple(p) for p in sroom["water_cells"]}
    doors = {tuple(d["pos"]) for d in sroom["doors"]}
    mons = {tuple(m["pos"]) for m in sroom["monsters"]}
    # Pick an open floor tile adjacent to [9, 13]
    adj_floor = next(
        p for p in ((9, 12), (9, 14), (8, 13), (10, 13))
        if p not in walls and p not in doors and p not in mons
    )

    # With only 1 Yellow key -> illegal
    snap_1y = _make_challenge_snapshot(db, "C2", room_id="Temple_Boss_01", pos=adj_floor, yellow=1)
    res_1y = align_snapshot_to_database(snap_1y, db)
    env_1y = ResidualRouteEnv(res_1y, db, c2_data, max_room_hops=0)
    target_eid_1y = next(eid for eid, did in env_1y.door_ids.items() if did == "Temple_Boss_01:yellow_door20")
    assert env_1y.apply_action(env_1y.initial_state, SimAction(kind="open_door", target_eid=target_eid_1y)) is None

    # With 2 Yellow keys -> legal, deducts exactly 2 Yellow keys, title reflects ×2
    snap_2y = _make_challenge_snapshot(db, "C2", room_id="Temple_Boss_01", pos=adj_floor, yellow=2)
    res_2y = align_snapshot_to_database(snap_2y, db)
    env_2y = ResidualRouteEnv(res_2y, db, c2_data, max_room_hops=0)
    target_eid_2y = next(eid for eid, did in env_2y.door_ids.items() if did == "Temple_Boss_01:yellow_door20")
    out = env_2y.apply_action(env_2y.initial_state, SimAction(kind="open_door", target_eid=target_eid_2y))
    assert out is not None
    nxt, step = out
    assert nxt.keys[0] == 0
    assert nxt.keys_spent == 2
    assert "×2" in step.title


def test_route_advisor_key_exchange_reachability_strict_maps_and_anti_ping_pong(db: ScarletDatabase) -> None:
    """key_exchange works ONLY when Clocktower-08 / Juggernaut-03 NPC is reachable; blocked elsewhere."""
    # 1. C4_Clocktower at Clocktower-00 (NPC in Clocktower-08 is NOT reachable) -> FORBIDDEN
    snap_c4_start = _make_challenge_snapshot(db, "C4", yellow=6, blue=2)
    res_c4_start = align_snapshot_to_database(snap_c4_start, db)
    env_c4_start = ResidualRouteEnv(res_c4_start, db, db.load_level(res_c4_start.level_file), max_room_hops=2)
    assert env_c4_start.key_exchange_policy.allows_arbitrary_exchange is True
    assert env_c4_start.is_key_exchange_npc_reachable(0) is False
    assert env_c4_start.apply_action(env_c4_start.initial_state, SimAction(kind="key_exchange", target_eid=0)) is None

    # 2. C4_Clocktower inside Clocktower-08 adjacent to NPC (16, 10) -> ALLOWED + replay valid + anti-ping-pong + no arbitrage
    snap_c4_npc = _make_challenge_snapshot(db, "C4", room_id="Clocktower-08", pos=(16, 11), yellow=3, blue=1)
    res_c4_npc = align_snapshot_to_database(snap_c4_npc, db)
    env_c4_npc = ResidualRouteEnv(res_c4_npc, db, db.load_level(res_c4_npc.level_file), max_room_hops=1)
    assert env_c4_npc.is_key_exchange_npc_reachable(0) is True
    s0 = env_c4_npc.initial_state

    # Rule 0: 3Y -> 1B
    ex1 = env_c4_npc.apply_action(s0, SimAction(kind="key_exchange", target_eid=0))
    assert ex1 is not None
    s1, step1 = ex1
    assert s1.keys == (0, 2, 0, 0)
    assert step1.action_type == "key_exchange"
    ok_replay, end_replay, steps_replay = verify_route_replay(
        env_c4_npc, s0, (SimAction(kind="key_exchange", target_eid=0),)
    )
    assert ok_replay is True and end_replay.keys == (0, 2, 0, 0) and len(steps_replay) == 1

    # Immediate reverse Rule 1 (1B -> 2Y) without world progress MUST be rejected (anti-ping-pong)
    assert env_c4_npc.apply_action(s1, SimAction(kind="key_exchange", target_eid=1)) is None

    # Anti-arbitrage score check: 1B -> 2Y from s0 must have STRICTLY lower score than s0 across all 4 strategies
    ex_b2y = env_c4_npc.apply_action(s0, SimAction(kind="key_exchange", target_eid=1))
    assert ex_b2y is not None
    s_b2y, _ = ex_b2y
    for strat in ("balanced_optimal", "hp_optimal", "growth_optimal", "key_conserving"):
        assert _score_state(env_c4_npc, s0, s_b2y, strat) < _score_state(env_c4_npc, s0, s0, strat)

    # 3. C6_Juggernaut inside Juggernaut-03 near NPC (8, 2) -> ALLOWED
    snap_c6_npc = _make_challenge_snapshot(db, "C6", room_id="Juggernaut-03", pos=(8, 3), yellow=3, blue=0)
    res_c6_npc = align_snapshot_to_database(snap_c6_npc, db)
    env_c6_npc = ResidualRouteEnv(res_c6_npc, db, db.load_level(res_c6_npc.level_file), max_room_hops=1)
    assert env_c6_npc.is_key_exchange_npc_reachable(0) is True
    ex_c6 = env_c6_npc.apply_action(env_c6_npc.initial_state, SimAction(kind="key_exchange", target_eid=0))
    assert ex_c6 is not None and ex_c6[0].keys[0] == 0 and ex_c6[0].keys[1] == 1

    # 4. Restricted Challenge maps (C1, C2, C3, C5) -> STRICTLY FORBIDDEN
    for ck in ("C1", "C2", "C3", "C5"):
        snap_r = _make_challenge_snapshot(db, ck, yellow=9, blue=3)
        res_r = align_snapshot_to_database(snap_r, db)
        env_r = ResidualRouteEnv(res_r, db, db.load_level(res_r.level_file), max_room_hops=1)
        assert env_r.key_exchange_policy.allows_arbitrary_exchange is False
        assert env_r.is_key_exchange_npc_reachable(0) is False
        assert env_r.apply_action(env_r.initial_state, SimAction(kind="key_exchange", target_eid=0)) is None


# ---------------------------------------------------------------------------
# 6. advisor.py Integration: Door Classification, Warnings & Low-HP Ordering
# ---------------------------------------------------------------------------

def test_advisor_door_classification_policy_and_warning_ordering(db: ScarletDatabase) -> None:
    """Verify advisor surfaces door_classification, key_exchange_policy, warnings, and keeps low-HP at [0]."""
    # C1_Relic Relic_08 (9, 4) adjacent to pure ability_door Relic_08:yellow_door (8, 4) with low HP (<25%)
    snap = _make_challenge_snapshot(db, "C1", room_id="Relic_08", pos=(9, 4), hp=100, yellow=2)
    residual = align_snapshot_to_database(snap, db)
    report = generate_tactical_advice(residual, db, top_k=10, max_room_hops=1, include_routes=False)
    payload = report.to_dict()

    # 1. Policy & Economy present
    assert report.key_exchange_policy is not None
    assert payload["key_exchange_policy"]["allows_arbitrary_exchange"] is False
    assert report.key_economy is not None
    assert payload["key_economy"]["deficit"][1] > 0

    # 2. Warnings order: 低血线预警 MUST remain index 0; no-late-skim & key-deficit warnings present
    assert len(report.warnings) >= 3
    assert "低血线预警" in report.warnings[0]
    assert any("能力门若开局未咸，后期再开必亏" in w for w in report.warnings)
    assert any("钥匙缺口预警" in w for w in report.warnings)

    # 3. what_if["doors"] preserves all 8 legacy Qt6 keys AND adds door_classification
    assert len(report.what_if["doors"]) >= 1
    legacy_keys = {"room_id", "room_name", "pos", "door_name", "cost_desc", "behind_loot", "loot_value", "verdict"}
    for entry in report.what_if["doors"]:
        assert legacy_keys.issubset(entry.keys())
        assert "door_classification" in entry
        assert entry["door_classification"]["kind"] in (
            "mandatory_progression",
            "ability_door",
            "key_exchange_pocket",
            "resource_door",
            "symmetric_entry",
        )
        assert "key_item_id" in entry and "key_cost" in entry

    # 4. open_door recommendations carry door_classification both top-level and in metrics
    door_recs = [r for r in report.recommendations if r.action_type == "open_door"]
    assert len(door_recs) >= 1
    for dr in door_recs:
        assert dr.door_classification is not None
        assert dr.to_dict()["door_classification"]["kind"] == dr.metrics["door_classification"]["kind"]


def test_advisor_misnamed_multi_key_door_uses_canonical_name_and_cost(db: ScarletDatabase) -> None:
    """C2_Temple Temple_16 `yellow_door11` (3 Red keys) must display canonical Red×3, not Yellow."""
    snap = _make_challenge_snapshot(db, "C2", room_id="Temple_16", pos=(12, 10), red=3, yellow=3)
    residual = align_snapshot_to_database(snap, db)
    report = generate_tactical_advice(residual, db, top_k=10, max_room_hops=0, include_routes=False)

    matches = [d for d in report.what_if["doors"] if d.get("door_id") == "Temple_16:yellow_door11"]
    assert len(matches) == 1
    entry = matches[0]
    assert entry["door_name"] == "红钥匙"
    assert entry["key_item_id"] == 3
    assert entry["key_cost"] == 3
    assert "红钥匙" in entry["cost_desc"] and "3" in entry["cost_desc"]
    assert "黄钥匙" not in entry["cost_desc"]


def test_classify_door_polymorphic_env_and_residual_contexts(db: ScarletDatabase) -> None:
    """classify_door accepts raw room dict, ScarletResidualState, ResidualRouteEnv, and (env, state)."""
    snap = _make_challenge_snapshot(db, "C1", room_id="Relic_08", pos=(9, 4), yellow=2)
    residual = align_snapshot_to_database(snap, db)
    level_data = db.load_level(residual.level_file)
    env = ResidualRouteEnv(residual, db, level_data, max_room_hops=1)

    c_raw = classify_door("yellow_door", level_data["rooms"]["Relic_08"])
    c_res = classify_door("Relic_08:yellow_door", residual)
    c_env = classify_door("Relic_08:yellow_door", env)
    c_pair = classify_door("Relic_08:yellow_door", (env, env.initial_state))

    for c in (c_raw, c_res, c_env, c_pair):
        assert c.kind == "ability_door"
        assert c.stat_gain_summary == {"ATK": 1}
        assert c.key_item_id == 1 and c.key_cost == 1


def test_summarize_campaign_key_economy_live_residual_state(db: ScarletDatabase) -> None:
    """summarize_campaign_key_economy accepts a live ScarletResidualState and reflects held hero keys."""
    snap = _make_challenge_snapshot(db, "C1", room_id="Relic_01", pos=(12, 11), yellow=5, blue=2)
    residual = align_snapshot_to_database(snap, db)
    eco = summarize_campaign_key_economy(residual, db, include_classifications=False)
    assert eco["initial_keys"][1] == 5
    assert eco["initial_keys"][2] == 2
    assert eco["supply"][1] == 49 + 5
    assert eco["supply"][2] == 8 + 2
    assert eco["demand"][1] == 100
    assert eco["deficit"][1] == 100 - 54
    assert eco["policy"]["allows_arbitrary_exchange"] is False


# ---------------------------------------------------------------------------
# 7. Iteration 2 Regression Suite (FIX-1 through FIX-10)
# ---------------------------------------------------------------------------

def test_fix1_multi_entry_bridges_and_adjacent_monster_doors_never_prunable(db: ScarletDatabase) -> None:
    """FIX-1: Real multi-entry bridge doors & adjacent-monster doors MUST NOT classify as ability_door or enter pure_ability_door_eids."""
    # 1. Live ResidualRouteEnv checks on C3, C4, C5, C6
    cases = [
        ("C3", "AlchemistTower-A02", (25, 16), "AlchemistTower-A02:yellow_door56"),
        ("C3", "AlchemistTower-02", (12, 14), "AlchemistTower-02:yellow_door10"),
        ("C4", "Clocktower-19", (12, 14), "Clocktower-19:red_door"),
        ("C5", "Trials5-4", (12, 14), "Trials5-4:yellow_door41"),
        ("C6", "Juggernaut-23", (12, 0), "Juggernaut-23:blue_door2"),
        ("C6", "Juggernaut-20", (12, 14), "Juggernaut-20:yellow_door16"),
        ("C6", "Juggernaut-35", (12, 14), "Juggernaut-35:blue_door13"),
    ]
    for ck, rid, pos, target_did in cases:
        snap = _make_challenge_snapshot(db, ck, room_id=rid, pos=pos)
        residual = align_snapshot_to_database(snap, db)
        lvl = db.load_level(residual.level_file)
        env = ResidualRouteEnv(residual, db, lvl, max_room_hops=1)
        eid = next(e for e, d in env.door_ids.items() if d == target_did)
        cls_env = env.door_classifications[eid]
        cls_lvl = classify_door(target_did, lvl)
        assert cls_env.kind == "mandatory_progression", f"{target_did} env got {cls_env.kind}"
        assert cls_lvl.kind == "mandatory_progression", f"{target_did} lvl got {cls_lvl.kind}"
        assert eid not in env.pure_ability_door_eids
        assert AbilityDoorDominanceTracker.is_prunable_classification(cls_env) is False

    # 2. M39 Star-11:yellow_door22 under multi-entry DoorRoomContext (return teleport at (12, 0))
    m39 = db.load_level("levels/main/M39_Star.json")
    dctx_m39 = DoorRoomContext("Star-11", m39["rooms"]["Star-11"], entry_positions=((12, 14), (12, 0)))
    cls_m39 = classify_door("Star-11:yellow_door22", dctx_m39)
    assert cls_m39.kind == "mandatory_progression"
    assert cls_m39.guards_progression is True
    assert cls_m39.guards_portal is True
    assert cls_m39.guards_boss is True
    assert AbilityDoorDominanceTracker.is_prunable_classification(cls_m39) is False


def test_fix1_synthetic_corr_loop_and_loop_strict_never_ability_door() -> None:
    """FIX-1: Synthetic CorrLoop (monster directly behind door) & LoopStrict (monster-guarded seed in loop) MUST NOT be ability_door."""
    corridor_loop = {
        "room_id": "CorrLoop",
        "grid": [
            "#########",
            "#P.M.aDM#",
            "#.#####.#",
            "#.......#",
            "#########",
        ],
        "doors": [{"event": "d1", "pos": [6, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True}],
        "consumables": [{"type": "ATK", "value": 10, "pos": [5, 1]}],
        "monsters": [
            {"event": "m_front", "name": "FrontGuard", "pos": [3, 1], "exp": 10},
            {"event": "m_behind", "name": "BehindBoss", "pos": [7, 1], "exp": 100, "is_boss": True},
        ],
    }
    c_corr = classify_door("d1", corridor_loop)
    assert c_corr.kind == "mandatory_progression"
    assert c_corr.guards_boss is True
    assert c_corr.guards_exp_monster is True
    assert AbilityDoorDominanceTracker.is_prunable_classification(c_corr) is False

    loop_strict = {
        "room_id": "LoopStrict",
        "grid": [
            "#########",
            "#P..D...#",
            "#.#####.#",
            "#...M...#",
            "#########",
        ],
        "doors": [{"event": "d_loop", "pos": [4, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True}],
        "consumables": [{"type": "ATK", "value": 5, "pos": [5, 1]}],
        "monsters": [
            {"event": "m1", "name": "GuardTop", "pos": [7, 2], "exp": 20},
            {"event": "m2", "name": "GuardBot", "pos": [4, 3], "exp": 20},
        ],
        "items": [{"event": "seed1", "item_id": 74, "is_ability_seed": True, "pos": [6, 3]}],
    }
    c_loop = classify_door("d_loop", loop_strict)
    assert c_loop.kind == "mandatory_progression"
    assert c_loop.guards_seed is True
    assert c_loop.guards_exp_monster is True
    assert AbilityDoorDominanceTracker.is_prunable_classification(c_loop) is False


def test_fix2_hostile_zero_exp_monsters_behind_door_not_prunable_or_pruned_in_route_advisor(db: ScarletDatabase) -> None:
    """FIX-2: Hostile non-allied exp==0 monsters behind a door MUST NOT be ability_door or pruned after combat."""
    m35 = db.load_level("levels/side/M35_RoyalCloister.json")
    m39 = db.load_level("levels/main/M39_Star.json")

    c_royal = classify_door("Royal-B04:yellow_door2", m35)
    assert c_royal.kind == "resource_door"
    assert c_royal.stat_gain_summary.get("ATK", 0) > 0
    assert AbilityDoorDominanceTracker.is_prunable_classification(c_royal) is False

    c_star = classify_door("Star-10:yellow_door18", m39)
    assert c_star.kind == "resource_door"
    assert c_star.stat_gain_summary.get("ATK", 0) > 0
    assert AbilityDoorDominanceTracker.is_prunable_classification(c_star) is False

    # Live route_advisor check on M35_RoyalCloister Royal-B04: fighting outside enemy must NOT prune Royal-B04:yellow_door2
    save = {
        "time": 1.0,
        "gameData": {
            "gameDifficulty": 1, "level": 1, "hp": 200000, "maxHp": 200000,
            "mp": 10, "maxMp": 10, "atk": 50000, "def": 50000, "mdef": 10, "spd": 500,
            "exp": 0, "gold": 0, "bloodPoint": 0, "item": {"1": 2},
            "equip": {}, "talent": {}, "skill": [],
            "gameVariables": {"challengeMode": False, "SelectMissionId": 35, "mapName": "Royal-B04"},
        },
        "playerData": {"Player": {"mapKey": "Royal-B04", "position": "Vector2i(12, 6)", "direction": 0}},
        "mapData": {},
    }
    res = align_snapshot_to_database(LiveSaveSnapshot.from_save_dict(save), db)
    env = ResidualRouteEnv(res, db, m35, max_room_hops=1)
    deid = next(e.eid for e in env.events if e.kind == "door" and e.raw["event"] == "yellow_door2")
    assert deid not in env.pure_ability_door_eids
    st = env.initial_state
    cands = _generate_candidate_actions(env, st, max_branch=50)
    if len(cands) == 1 and cands[0].kind == "collect_free":
        st, _ = env.apply_action(st, cands[0])
        cands = _generate_candidate_actions(env, st, max_branch=50)
    battle_act = next(a for a in cands if a.kind == "battle")
    st_after, _ = env.apply_action(st, battle_act)
    assert not st_after.ability_tracker.is_pruned("Royal-B04:yellow_door2")


def test_fix3_lazy_default_codex_detects_boss_doors_without_explicit_db() -> None:
    """FIX-3: Raw level/room dicts without explicit db MUST detect Boss-guarding doors via lazy default codices."""
    import json

    root = Path(__file__).resolve().parent.parent
    boss_cases = [
        ("datasets/scarlet/levels/main/M37_Trials6.json", "Trials6-4L", "yellow_door5"),
        ("datasets/scarlet/levels/side/M35_RoyalCloister.json", "Royal-08", "yellow_door4"),
        ("datasets/scarlet/levels/side/M35_RoyalCloister.json", "Royal-C05", "yellow_door"),
        ("datasets/scarlet/levels/side/M35_RoyalCloister.json", "Royal-C05", "yellow_door2"),
    ]
    for rel_path, rid, ev in boss_cases:
        raw_lvl = json.loads((root / rel_path).read_text(encoding="utf-8"))
        c_lvl = classify_door(f"{rid}:{ev}", raw_lvl)
        c_room = classify_door(ev, raw_lvl["rooms"][rid])
        for c in (c_lvl, c_room):
            assert c.kind == "mandatory_progression"
            assert c.guards_boss is True
            assert AbilityDoorDominanceTracker.is_prunable_classification(c) is False


def test_fix4_strict_net_key_expenditure_key_profit_relic_and_free_doors(db: ScarletDatabase) -> None:
    """FIX-4: Key-profit doors, key-neutral doors, relic gates (id>4), and cost_item=False doors MUST NOT be prunable."""
    c6 = db.load_level("levels/challenge/C6_Juggernaut.json")
    c_j06 = classify_door("Juggernaut-06:yellow_door16", c6)
    assert c_j06.kind != "ability_door"
    assert AbilityDoorDominanceTracker.is_prunable_classification(c_j06) is False

    # Synthetic 1Y -> 2Y + ATK (net +1Y profit)
    c_profit = classify_door(
        "d_profit",
        {
            "door": {"event": "d_profit", "check_item_id": 1, "check_item_value": 1, "cost_item": True},
            "behind_items": [{"item_id": 1, "value": 2}],
            "behind_consumables": [{"type": "ATK", "value": 5}],
        },
    )
    assert c_profit.kind == "resource_door"
    assert c_profit.key_pocket_delta == {1: 1}
    assert c_profit.stat_gain_summary == {"ATK": 5}
    assert AbilityDoorDominanceTracker.is_prunable_classification(c_profit) is False

    # Synthetic 1Y -> 1Y + ATK (key-neutral, delta == 0)
    c_neutral = classify_door(
        "d_neutral",
        {
            "door": {"event": "d_neutral", "check_item_id": 1, "check_item_value": 1, "cost_item": True},
            "behind_items": [{"item_id": 1, "value": 1}],
            "behind_consumables": [{"type": "ATK", "value": 5}],
        },
    )
    assert c_neutral.kind == "resource_door"
    assert AbilityDoorDominanceTracker.is_prunable_classification(c_neutral) is False

    # Non-key relic gate (check_item_id=104)
    c_relic = classify_door(
        "relic_gate",
        {
            "door": {"event": "relic_gate", "check_item_id": 104, "check_item_value": 1, "cost_item": True},
            "behind_consumables": [{"type": "ATK", "value": 10}],
        },
    )
    assert c_relic.kind == "mandatory_progression"
    assert c_relic.guards_progression is True
    assert AbilityDoorDominanceTracker.is_prunable_classification(c_relic) is False

    # Free check-only door (cost_item=False)
    c_free = classify_door(
        "free_door",
        {
            "door": {"event": "free_door", "check_item_id": 1, "check_item_value": 1, "cost_item": False},
            "behind_consumables": [{"type": "ATK", "value": 10}],
        },
    )
    assert c_free.kind == "resource_door"
    assert AbilityDoorDominanceTracker.is_prunable_classification(c_free) is False

    # Direct defense-in-depth check on manually constructed DoorClassification
    fake_profit = DoorClassification("x", "ability_door", {"ATK": 5}, {1: 1}, key_item_id=1, key_cost=1, cost_item=True)
    fake_free = DoorClassification("y", "ability_door", {"ATK": 5}, {}, key_item_id=1, key_cost=1, cost_item=False)
    fake_relic = DoorClassification("z", "ability_door", {"ATK": 5}, {104: -1}, key_item_id=104, key_cost=1, cost_item=True)
    assert AbilityDoorDominanceTracker.is_prunable_classification(fake_profit) is False
    assert AbilityDoorDominanceTracker.is_prunable_classification(fake_free) is False
    assert AbilityDoorDominanceTracker.is_prunable_classification(fake_relic) is False


def test_fix5_ambiguous_raw_foyer_teleport_anchor_and_deep_door_01_bfs() -> None:
    """FIX-5: Ambiguous raw dict, teleport-anchored small foyer, and deep door behind outer door orient safely."""
    # 1. Ambiguous raw room dict without player_pos or teleports (small ATK foyer + large Boss+Seed chamber)
    raw_foyer = {
        "room_id": "RawFoyer",
        "grid": [
            "##########",
            "#..D.....#",
            "####.....#",
            "####.....#",
            "####.....#",
            "##########",
        ],
        "doors": [{"event": "boss_door", "pos": [3, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True}],
        "consumables": [{"type": "ATK", "value": 5, "pos": [1, 1]}],
        "monsters": [{"event": "m_boss", "name": "Boss", "pos": [6, 3], "exp": 50, "is_boss": True}],
        "items": [{"event": "seed", "item_id": 74, "is_ability_seed": True, "pos": [8, 3]}],
    }
    c_raw = classify_door("boss_door", raw_foyer)
    assert c_raw.kind == "mandatory_progression"
    assert c_raw.guards_boss is True
    assert c_raw.guards_seed is True
    assert AbilityDoorDominanceTracker.is_prunable_classification(c_raw) is False

    # 2. Small entrance foyer WITH teleport opening into larger Boss+Seed chamber -> teleport beats larger area
    tp_foyer = dict(raw_foyer)
    tp_foyer["teleports"] = [{"event": "tp_in", "pos": [2, 1], "target_map": "Prev"}]
    c_tp = classify_door("boss_door", tp_foyer)
    assert c_tp.kind == "mandatory_progression"
    assert c_tp.guards_boss is True
    assert c_tp.guards_seed is True
    assert c_tp.guards_portal is False  # teleport is on exterior side, Boss+Seed on behind side!

    # 3. Deep door D2 behind outer closed door D1: P -> D1 -> small vestibule(ATK) -> D2 -> large Boss+Seed chamber
    deep_room = {
        "room_id": "DeepRoom",
        "grid": [
            "#############",
            "#P.D..D.....#",
            "#######.....#",
            "#######.....#",
            "#######.....#",
            "#############",
        ],
        "doors": [
            {"event": "d1", "pos": [3, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
            {"event": "d2", "pos": [6, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
        ],
        "consumables": [{"type": "ATK", "value": 5, "pos": [4, 1]}],
        "monsters": [{"event": "m_boss", "name": "Boss", "pos": [9, 3], "exp": 50, "is_boss": True}],
        "items": [{"event": "seed", "item_id": 74, "is_ability_seed": True, "pos": [11, 3]}],
    }
    c_d2 = classify_door("d2", deep_room)
    assert c_d2.kind == "mandatory_progression"
    assert c_d2.guards_boss is True
    assert c_d2.guards_seed is True
    assert AbilityDoorDominanceTracker.is_prunable_classification(c_d2) is False


def test_fix6_difficulty_zero_retains_easy_only_ability_seed() -> None:
    """FIX-6: difficulty=0 (Easy mode) must NOT falsy-coerce to 1 and MUST retain easy_only Ability Seeds."""
    ctx_easy = {
        "room_id": "test_easy",
        "difficulty": 0,
        "grid": [
            "#####",
            "#P.D#",
            "###.#",
            "###.#",
            "#####",
        ],
        "doors": [{"event": "d1", "pos": [3, 1], "check_item_id": 1, "check_item_value": 1}],
        "consumables": [{"type": "ATK", "value": 5, "pos": [3, 2]}],
        "items": [{"item_id": 74, "value": 1, "pos": [3, 3], "easy_only": True}],
    }
    c_easy = classify_door("d1", ctx_easy)
    assert c_easy.kind == "mandatory_progression"
    assert c_easy.guards_seed is True

    # DoorRoomContext with difficulty=0 also retains easy_only items
    static_room = {
        "room_id": "easy_static",
        "width": 5,
        "height": 5,
        "wall_cells": [[x, y] for x in range(5) for y in range(5) if (x, y) not in {(1, 1), (2, 1), (3, 1), (3, 2), (3, 3)}],
        "water_cells": [],
        "doors": [{"event": "d1", "pos": [3, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True}],
        "consumables": [{"type": "ATK", "value": 5, "pos": [3, 2]}],
        "items": [{"item_id": 74, "value": 1, "pos": [3, 3], "easy_only": True}],
        "monsters": [],
        "teleports": [],
        "specials": [],
    }
    c_dctx0 = classify_door("d1", DoorRoomContext("easy_static", static_room, entry_positions=((1, 1),), difficulty=0))
    assert c_dctx0.kind == "mandatory_progression" and c_dctx0.guards_seed is True
    c_dctx1 = classify_door("d1", DoorRoomContext("easy_static", static_room, entry_positions=((1, 1),), difficulty=1))
    assert c_dctx1.kind == "ability_door" and c_dctx1.guards_seed is False


def test_fix8_ascii_grid_s_marker_with_player_p_does_not_overwrite_seed() -> None:
    """FIX-8: ASCII grid with 'P' for player and 'S' on an Ability Seed tile must NOT treat 'S' as a start pos."""
    grid_ctx = {
        "room_id": "GridSeed",
        "grid": [
            "#########",
            "#P..D.S.#",
            "#########",
        ],
        "doors": [{"event": "d1", "pos": [4, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True}],
        "items": [{"event": "seed1", "item_id": 74, "is_ability_seed": True, "pos": [6, 1]}],
    }
    c_seed = classify_door("d1", grid_ctx)
    assert c_seed.kind == "mandatory_progression"
    assert c_seed.guards_seed is True


def test_fix7_and_fix9_advisor_mandatory_door_dedup_canonical_ids_and_missing_pos(db: ScarletDatabase) -> None:
    """FIX-7 & FIX-9: Advisor recommends openable Temple_16:yellow_door11, deduplicates same-tile doors, resolves canonical M31/M36 IDs, and handles missing-pos fallback + BP ability doors."""
    # 1. C2_Temple Temple_16:yellow_door11 (3 Red keys victory gate) MUST appear in recommendations with affirmative verdict
    save_t16 = {
        "time": 1.0,
        "gameData": {
            "gameDifficulty": 1, "level": 1, "hp": 50000, "maxHp": 50000,
            "mp": 10, "maxMp": 10, "atk": 5000, "def": 5000, "mdef": 10, "spd": 10,
            "exp": 0, "gold": 0, "bloodPoint": 0, "item": {"3": 3},
            "equip": {}, "talent": {}, "skill": [],
            "gameVariables": {"challengeMode": True, "SelectMissionId": 2, "mapName": "Temple_16"},
        },
        "playerData": {"Player": {"mapKey": "Temple_16", "position": "Vector2i(12, 10)", "direction": 0}},
        "mapData": {},
    }
    res_t16 = align_snapshot_to_database(LiveSaveSnapshot.from_save_dict(save_t16), db)
    rep_t16 = generate_tactical_advice(res_t16, db, top_k=15, max_room_hops=1, include_routes=False)
    door_recs = [r for r in rep_t16.recommendations if r.action_type == "open_door"]
    assert any(r.metrics.get("door_id") == "Temple_16:yellow_door11" for r in door_recs)
    wi_t16 = [d for d in rep_t16.what_if["doors"] if d.get("door_id") == "Temple_16:yellow_door11"]
    assert len(wi_t16) == 1
    assert wi_t16[0]["verdict"] == "必开推进门"
    # Script gates (cid == 0) remain "机关门" and are NOT recommended
    for wi in rep_t16.what_if["doors"]:
        if wi["key_item_id"] == 0:
            assert wi["verdict"] == "机关门"

    # 2. Same-tile dedup in advisor.py: M42_Hereyes/Hereyes-boss4 has 2 gates at [10, 15] -> deduplicated to 1
    save_m42 = {
        "time": 1.0,
        "gameData": {
            "gameDifficulty": 1, "level": 1, "hp": 50000, "maxHp": 50000,
            "mp": 10, "maxMp": 10, "atk": 5000, "def": 5000, "mdef": 10, "spd": 10,
            "exp": 0, "gold": 0, "bloodPoint": 0, "item": {},
            "equip": {}, "talent": {}, "skill": [],
            "gameVariables": {"challengeMode": False, "SelectMissionId": 42, "mapName": "Hereyes-boss4"},
        },
        "playerData": {"Player": {"mapKey": "Hereyes-boss4", "position": "Vector2i(10, 14)", "direction": 0}},
        "mapData": {},
    }
    res_m42 = align_snapshot_to_database(LiveSaveSnapshot.from_save_dict(save_m42), db)
    rep_m42 = generate_tactical_advice(res_m42, db, top_k=10, max_room_hops=0, include_routes=False)
    at_10_15 = [d for d in rep_m42.what_if["doors"] if d["room_id"] == "Hereyes-boss4" and d["pos"] == [10, 15]]
    assert len(at_10_15) <= 1

    # 3. Canonical map_id for M31_Light_and_Shadow & M36_Black_and_White when passing raw level dicts
    by_id = {
        m["id"]: m["file"]
        for cat in ("challenge", "main", "side", "hub")
        for m in db.index["levels"][cat]
    }
    for mid in ("M31_Light_and_Shadow", "M36_Black_and_White"):
        lvl = db.load_level(by_id[mid])
        eco_dict = summarize_campaign_key_economy(lvl, db, include_classifications=False)
        eco_str = summarize_campaign_key_economy(mid, db, include_classifications=False)
        assert eco_dict["map_id"] == mid
        assert eco_dict["map_id"] == eco_str["map_id"]

    # 4. Missing-pos door in grid mode falls back safely to mandatory_progression
    missing_pos_ctx = {
        "room_id": "NoPos",
        "width": 5,
        "height": 5,
        "wall_cells": [],
        "doors": [{"event": "d_nopos", "check_item_id": 1, "check_item_value": 1}],
    }
    c_nopos = classify_door("d_nopos", missing_pos_ctx)
    assert c_nopos.kind == "mandatory_progression"
    assert c_nopos.guards_progression is True

    # 5. Story Mode Soul Water Lv5+ BP-openable pure ability door recognized by openable_pure_ability_doors
    m05 = db.load_level(by_id["M05_Relic"])
    save_bp = {
        "time": 1.0,
        "gameData": {
            "gameDifficulty": 1, "level": 1, "hp": 1000, "maxHp": 1000,
            "mp": 10, "maxMp": 10, "atk": 80, "def": 40, "mdef": 10, "spd": 10,
            "exp": 0, "gold": 0, "bloodPoint": 2, "item": {"94": 1},  # Soul Water Lv5, 0 yellow keys, 2 BP
            "equip": {}, "talent": {}, "skill": [],
            "gameVariables": {"challengeMode": False, "SelectMissionId": 5, "mapName": "Relic_08"},
        },
        "playerData": {"Player": {"mapKey": "Relic_08", "position": "Vector2i(9, 4)", "direction": 0}},
        "mapData": {},
    }
    res_bp = align_snapshot_to_database(LiveSaveSnapshot.from_save_dict(save_bp), db)
    env_bp = ResidualRouteEnv(res_bp, db, m05, max_room_hops=0)
    assert "Relic_08:yellow_door" in env_bp.openable_pure_ability_doors(env_bp.initial_state)


def test_fix10_full_50_json_and_c1_c6_live_env_safety_invariant(db: ScarletDatabase) -> None:
    """FIX-10: Sweep ALL 50 JSONs (6,861 raw doors) & C1-C6 ResidualRouteEnv verifying ZERO unsafe ability_door classifications."""
    all_metas = [m for cat in ("challenge", "main", "side", "hub") for m in db.index["levels"][cat]]
    assert len(all_metas) == 50

    total_doors = 0
    for meta in all_metas:
        lvl = db.load_level(meta["file"])
        incoming_tps: dict[str, set[tuple[int, int]]] = {}
        for rid, sroom in lvl["rooms"].items():
            for tp in sroom.get("teleports", ()):
                tr = tp.get("target_map") or tp.get("target_room")
                tpos = tp.get("target_pos")
                if tr and isinstance(tpos, (list, tuple)) and len(tpos) == 2:
                    incoming_tps.setdefault(tr, set()).add((int(tpos[0]), int(tpos[1])))
        for rid, sroom in lvl["rooms"].items():
            entries = tuple(sorted(incoming_tps.get(rid, set())))
            dctx_multi = DoorRoomContext(rid, sroom, entry_positions=entries)
            for d in sroom.get("doors", ()):
                total_doors += 1
                did = f"{rid}:{d['event']}"
                c = classify_door(did, dctx_multi)
                if c.kind == "ability_door":
                    assert AbilityDoorDominanceTracker.is_prunable_classification(c) is True
                    assert not (c.guards_progression or c.guards_seed or c.guards_exp_monster or c.guards_boss or c.guards_portal)
                    assert c.cost_item is True and c.key_cost > 0 and c.key_item_id in (1, 2, 3, 4)
                    assert c.key_pocket_delta.get(c.key_item_id, 0) < 0
                    assert not any(v > 0 for v in c.key_pocket_delta.values())
    assert total_doors == 6861

    # Also verify live ResidualRouteEnv pure_ability_door_eids across C1-C6
    for ck in ("C1", "C2", "C3", "C4", "C5", "C6"):
        snap = build_challenge_initial_snapshot(db, ck)
        res = align_snapshot_to_database(snap, db)
        lvl = db.load_level(res.level_file)
        env = ResidualRouteEnv(res, db, lvl, max_room_hops=50)
        for eid in env.pure_ability_door_eids:
            did = env.door_ids[eid]
            c_env = env.door_classifications[eid]
            c_lvl = classify_door(did, lvl)
            assert c_env.kind == "ability_door"
            assert c_lvl.kind == "ability_door"
            assert AbilityDoorDominanceTracker.is_prunable_classification(c_env) is True


# ---------------------------------------------------------------------------
# 7b. Iteration 3 Regression Tests (FIX-I3-1 through FIX-I3-6)
# ---------------------------------------------------------------------------


def test_fix_i3_1_case_b2_disconnected_entry_leak_and_legit_case_b_preserved(
    db: ScarletDatabase,
) -> None:
    """FIX-I3-1: Disconnected entry components in Case B2 MUST NOT mask monsters/bosses/portals,
    while all legitimate hermetic Case-B `ability_door`s remain preserved."""
    by_id = {
        m["id"]: m["file"]
        for cat in ("challenge", "main", "side", "hub")
        for m in db.index["levels"][cat]
    }
    c6 = db.load_level(by_id["C6_Juggernaut"])
    m34 = db.load_level(by_id["M34_Juggernaut"])
    m39 = db.load_level(by_id["M39_Star"])
    m05 = db.load_level(by_id["M05_Relic"])

    # All 6 real-corpus leaks MUST be mandatory_progression and non-prunable
    for lvl, did in (
        (c6, "Juggernaut-16:yellow_door13"),
        (m34, "Juggernaut-16:yellow_door13"),
        (c6, "Juggernaut-19:yellow_door15"),
        (m34, "Juggernaut-19:yellow_door15"),
        (m39, "Star-04:yellow_door17"),
        (m05, "Relic_03:blue_door7"),
    ):
        c = classify_door(did, lvl)
        assert c.kind == "mandatory_progression", f"{did} leaked as {c.kind}"
        assert c.guards_progression is True
        assert AbilityDoorDominanceTracker.is_prunable_classification(c) is False

    # Live C6 ResidualRouteEnv at Juggernaut-16 (17, 0) with default max_room_hops=3
    snap_c6 = build_challenge_initial_snapshot(db, "C6")
    snap_j16 = replace(
        snap_c6,
        room_id="Juggernaut-16",
        pos=(17, 0),
        stats={**snap_c6.stats, "hp": 500000, "max_hp": 500000, "atk": 50000, "def": 50000},
        keys={"yellow": 5, "blue": 0, "red": 0, "green": 0},
        items={**snap_c6.items, "1": 5},
    )
    res_j16 = align_snapshot_to_database(snap_j16, db)
    env_j16 = ResidualRouteEnv(res_j16, db, c6, max_room_hops=3)
    deid_j16 = next(e for e, d in env_j16.door_ids.items() if d == "Juggernaut-16:yellow_door13")
    assert env_j16.door_classifications[deid_j16].kind == "mandatory_progression"
    assert deid_j16 not in env_j16.pure_ability_door_eids
    # Fighting a monster in Juggernaut-16 MUST NOT prune Juggernaut-16:yellow_door13
    st = env_j16.initial_state
    cands = _generate_candidate_actions(env_j16, st, max_branch=50)
    if len(cands) == 1 and cands[0].kind == "collect_free":
        st, _ = env_j16.apply_action(st, cands[0])
        cands = _generate_candidate_actions(env_j16, st, max_branch=50)
    battle_act = next(a for a in cands if a.kind == "battle")
    st_after, _ = env_j16.apply_action(st, battle_act)
    assert not st_after.ability_tracker.is_pruned("Juggernaut-16:yellow_door13")

    # Full C6 ResidualRouteEnv (max_room_hops=50)
    res_c6 = align_snapshot_to_database(snap_c6, db)
    env_c6 = ResidualRouteEnv(res_c6, db, c6, max_room_hops=50)
    pure_c6_ids = {env_c6.door_ids[e] for e in env_c6.pure_ability_door_eids}
    assert "Juggernaut-16:yellow_door13" not in pure_c6_ids
    assert "Juggernaut-19:yellow_door15" not in pure_c6_ids
    assert "Juggernaut-18:yellow_door17" in pure_c6_ids

    # Synthetic MultiB2Loop
    multi_b2_loop = {
        "room_id": "MultiB2Loop",
        "grid": ["###########", "#P..D.a.M.#", "#.#######.#", "#.........#", "###########"],
        "doors": [{"event": "d1", "pos": [4, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True}],
        "consumables": [{"type": "ATK", "value": 5, "pos": [6, 1]}],
        "monsters": [
            {"event": "m_top", "name": "Boss", "pos": [8, 1], "exp": 100, "is_boss": True},
            {"event": "m_bot", "name": "GuardBot", "pos": [5, 3], "exp": 20},
        ],
        "entry_positions": [[1, 1], [9, 1]],
        "teleports": [{"event": "tp_ret", "pos": [9, 1], "target_map": "DeepRoom"}],
    }
    c_mb2 = classify_door("d1", multi_b2_loop)
    assert c_mb2.kind == "mandatory_progression"
    assert c_mb2.guards_boss is True
    assert c_mb2.guards_portal is True
    assert AbilityDoorDominanceTracker.is_prunable_classification(c_mb2) is False

    # Legitimate hermetic Case-B ability_doors MUST remain preserved
    c1 = db.load_level(by_id["C1_Relic"])
    c2 = db.load_level(by_id["C2_Temple"])
    c3 = db.load_level(by_id["C3_AlchemistTower"])
    c4 = db.load_level(by_id["C4_Clocktower"])
    for lvl, did in (
        (c1, "Relic_08:yellow_door"),
        (c1, "Relic_08:yellow_door2"),
        (c2, "Temple_04:yellow_door12"),
        (c3, "AlchemistTower-A02:yellow_door49"),
        (c4, "Clocktower-06:yellow_door9"),
        (c6, "Juggernaut-18:yellow_door17"),
    ):
        c_legit = classify_door(did, lvl)
        assert c_legit.kind == "ability_door", f"Legitimate Case-B {did} regressed to {c_legit.kind}"
        assert AbilityDoorDominanceTracker.is_prunable_classification(c_legit) is True


def test_fix_i3_2_chained_inner_door_orientation_preserved(db: ScarletDatabase) -> None:
    """FIX-I3-2: Inner door of a consecutive door chain MUST orient forward into its chamber,
    never flipping backwards into the hero's exterior foyer."""
    ctx_flip = {
        "room_id": "ChainedInnerDoorFlip",
        "grid": ["###########", "#P.aDD.B.S#", "###########"],
        "doors": [
            {"event": "d1", "pos": [4, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
            {"event": "d2", "pos": [5, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
        ],
        "consumables": [{"type": "ATK", "value": 5, "pos": [3, 1]}],
        "monsters": [{"event": "boss", "name": "Boss", "pos": [7, 1], "exp": 50, "is_boss": True}],
        "items": [{"event": "seed", "item_id": 74, "is_ability_seed": True, "pos": [9, 1]}],
    }
    c_d2 = classify_door("d2", ctx_flip)
    assert c_d2.kind == "mandatory_progression"
    assert c_d2.guards_boss is True
    assert c_d2.guards_seed is True
    assert c_d2.stat_gain_summary == {}
    assert AbilityDoorDominanceTracker.is_prunable_classification(c_d2) is False

    # Real C3 AlchemistTower-B01 4-door Blue chain guarding 破墙镐 at [17, 2]
    # Must orient strictly forward with monotone remaining key deltas: -4, -3, -2, -1
    c3 = db.load_level("levels/challenge/C3_AlchemistTower.json")
    for ev, expected_delta in (
        ("blue_door19", -4),
        ("blue_door14", -3),
        ("blue_door17", -2),
        ("blue_door18", -1),
    ):
        c_b01 = classify_door(f"AlchemistTower-B01:{ev}", c3)
        assert c_b01.kind == "mandatory_progression"
        assert c_b01.guards_progression is True
        assert c_b01.stat_gain_summary == {}
        assert c_b01.key_pocket_delta == {2: expected_delta}
        assert c_b01.guards_boss is False
        assert c_b01.guards_portal is False

    # Synthetic 4-door pure-stat chain: d1(-4), d2(-3), d3(-2) non-prunable resource_door; d4(-1) ability_door
    four_chain = {
        "room_id": "FourChain",
        "grid": ["############", "#P.aDDDD.b.#", "############"],
        "doors": [
            {"event": "d1", "pos": [4, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
            {"event": "d2", "pos": [5, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
            {"event": "d3", "pos": [6, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
            {"event": "d4", "pos": [7, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
        ],
        "consumables": [
            {"type": "ATK", "value": 5, "pos": [3, 1]},
            {"type": "DEF", "value": 10, "pos": [9, 1]},
        ],
    }
    for dname, expected_kind, expected_cost, expected_prunable in (
        ("d1", "resource_door", -4, False),
        ("d2", "resource_door", -3, False),
        ("d3", "resource_door", -2, False),
        ("d4", "ability_door", -1, True),
    ):
        c_fc = classify_door(dname, four_chain)
        assert c_fc.kind == expected_kind
        assert c_fc.stat_gain_summary == {"DEF": 10}
        assert c_fc.key_pocket_delta == {1: expected_cost}
        assert AbilityDoorDominanceTracker.is_prunable_classification(c_fc) is expected_prunable


def test_fix_i3_3_chained_branch_non_key_and_multi_door_chains_non_prunable(
    db: ScarletDatabase,
) -> None:
    """FIX-I3-3: Chained branching doors, non-key chained doors (script/relic), and multi-door
    stat chains MUST NEVER classify as single-door prunable `ability_door`."""
    # 1. Hidden branching door D3 -> Boss + Seed adjacent to chained D2
    c_branch = classify_door(
        "d1",
        {
            "room_id": "ChainedBranchBossWalled",
            "grid": ["########", "#P.D####", "###D.a##", "###D####", "###..B##", "########"],
            "doors": [
                {"event": "d1", "pos": [3, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
                {"event": "d2", "pos": [3, 2], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
                {"event": "d3", "pos": [3, 3], "check_item_id": 2, "check_item_value": 1, "cost_item": True},
            ],
            "consumables": [{"type": "ATK", "value": 5, "pos": [5, 2]}],
            "monsters": [{"event": "boss", "name": "HiddenBoss", "pos": [5, 4], "exp": 50, "is_boss": True}],
            "items": [{"event": "seed", "item_id": 74, "is_ability_seed": True, "pos": [4, 4]}],
        },
    )
    assert c_branch.kind == "mandatory_progression"
    assert c_branch.guards_progression is True
    assert AbilityDoorDominanceTracker.is_prunable_classification(c_branch) is False

    # 2. Non-key chained doors (cid=0 script, cid=104 relic) -> mandatory_progression
    for d2_spec in (
        {"event": "d2", "pos": [3, 2], "check_item_id": 0, "check_item_value": 0, "cost_item": False},
        {"event": "d2", "pos": [3, 2], "check_item_id": 104, "check_item_value": 1, "cost_item": True},
    ):
        c_nk = classify_door(
            "d1",
            {
                "room_id": "NonKeyChain",
                "grid": ["#######", "#P.D###", "###D.a#", "#######"],
                "doors": [
                    {"event": "d1", "pos": [3, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
                    d2_spec,
                ],
                "consumables": [{"type": "ATK", "value": 10, "pos": [5, 2]}],
            },
        )
        assert c_nk.kind == "mandatory_progression"
        assert c_nk.guards_progression is True
        assert AbilityDoorDominanceTracker.is_prunable_classification(c_nk) is False

    # 3. Pure-stat multi-door chain D1(1Y) -> D2(1B) -> ATK+10 -> resource_door (non-prunable, stats & delta preserved)
    c_multi = classify_door(
        "d1",
        {
            "room_id": "MultiDoorChain",
            "grid": ["#######", "#P.D###", "###D.a#", "#######"],
            "doors": [
                {"event": "d1", "pos": [3, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
                {"event": "d2", "pos": [3, 2], "check_item_id": 2, "check_item_value": 1, "cost_item": True},
            ],
            "consumables": [{"type": "ATK", "value": 10, "pos": [5, 2]}],
        },
    )
    assert c_multi.kind == "resource_door"
    assert c_multi.stat_gain_summary == {"ATK": 10}
    assert c_multi.key_pocket_delta == {1: -1, 2: -1}
    assert AbilityDoorDominanceTracker.is_prunable_classification(c_multi) is False

    # 4. Real M03_Tutorial2 Tutorial-Forest05:yellow_door6 (2-door yellow chain) -> resource_door (non-prunable)
    m03 = db.load_level("levels/main/M03_Tutorial2.json")
    c_m03 = classify_door("Tutorial-Forest05:yellow_door6", m03)
    assert c_m03.kind == "resource_door"
    assert c_m03.key_pocket_delta.get(1, 0) <= -2
    assert AbilityDoorDominanceTracker.is_prunable_classification(c_m03) is False


def test_fix_i3_4_case_b2_ambiguous_raw_dict_direction_protection() -> None:
    """FIX-I3-4: Raw room dicts in Case B2 without entries or teleports MUST scan both sides
    so Boss/Seed/EXP monsters on the larger side prevent prunable `ability_door` classification."""
    raw_loop = {
        "room_id": "RawLoop",
        "grid": ["##########", "#..D.....#", "#.######.#", "#M.......#", "#........#", "##########"],
        "doors": [{"event": "d_loop", "pos": [3, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True}],
        "consumables": [{"type": "ATK", "value": 5, "pos": [2, 1]}],
        "monsters": [{"event": "m_guard", "name": "Guard", "pos": [1, 3], "exp": 20}],
        "items": [{"event": "seed1", "item_id": 74, "is_ability_seed": True, "pos": [7, 3]}],
    }
    c_rl = classify_door("d_loop", raw_loop)
    assert c_rl.kind == "mandatory_progression"
    assert c_rl.guards_seed is True
    assert AbilityDoorDominanceTracker.is_prunable_classification(c_rl) is False

    case_b2_ambig = {
        "room_id": "CaseB2Ambig",
        "grid": ["##########", "#a.D.....#", "#.###....#", "#.M......#", "##########"],
        "doors": [{"event": "d_boss", "pos": [3, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True}],
        "consumables": [{"type": "ATK", "value": 5, "pos": [1, 1]}],
        "monsters": [
            {"event": "m_loop", "name": "LoopGuard", "pos": [2, 3], "exp": 10},
            {"event": "m_boss", "name": "BigBoss", "pos": [7, 2], "exp": 100, "is_boss": True},
        ],
        "items": [{"event": "seed1", "item_id": 74, "is_ability_seed": True, "pos": [8, 2]}],
    }
    c_b2a = classify_door("d_boss", case_b2_ambig)
    assert c_b2a.kind == "mandatory_progression"
    assert c_b2a.guards_boss is True
    assert c_b2a.guards_seed is True
    assert AbilityDoorDominanceTracker.is_prunable_classification(c_b2a) is False


def test_fix_i3_5_and_i3_6_one_way_exit_tp_region_barrier_empty_grid_and_residual_difficulty(
    db: ScarletDatabase,
) -> None:
    """FIX-I3-5 & FIX-I3-6: OneWayExitTP, real M20_Trials3 Trials3-3:blue_door2 RegionBarrierEvent,
    explicit empty `grid: []`, and `ScarletResidualState` difficulty forwarding."""
    # 1. OneWayExitTP (single teleport inside Boss chamber without explicit entry anchors)
    c_ow = classify_door(
        "d_exit",
        {
            "room_id": "OneWayExitTP",
            "grid": ["##########", "#a.D.....#", "####.....#", "####....T#", "##########"],
            "doors": [{"event": "d_exit", "pos": [3, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True}],
            "consumables": [{"type": "ATK", "value": 5, "pos": [1, 1]}],
            "monsters": [{"event": "m_boss", "name": "Boss", "pos": [6, 2], "exp": 50, "is_boss": True}],
            "teleports": [{"event": "exit_tp", "pos": [8, 3], "target_map": "NextRoom", "target_pos": [1, 1]}],
        },
    )
    assert c_ow.kind == "mandatory_progression"
    assert c_ow.guards_boss is True
    assert c_ow.guards_portal is True
    assert AbilityDoorDominanceTracker.is_prunable_classification(c_ow) is False

    # 1b. OneWayExitTP in Case B2 (monster loop + single exit teleport in Boss chamber)
    c_ow_b2 = classify_door(
        "d_exit",
        {
            "room_id": "OneWayExitB2",
            "grid": ["##########", "#a.D.....#", "#.###....#", "#.M...B.T#", "##########"],
            "doors": [{"event": "d_exit", "pos": [3, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True}],
            "consumables": [{"type": "ATK", "value": 5, "pos": [1, 1]}],
            "monsters": [
                {"event": "m_loop", "name": "LoopGuard", "pos": [2, 3], "exp": 10},
                {"event": "m_boss", "name": "Boss", "pos": [6, 3], "exp": 50, "is_boss": True},
            ],
            "teleports": [{"event": "exit_tp", "pos": [8, 3], "target_map": "NextRoom", "target_pos": [1, 1]}],
        },
    )
    assert c_ow_b2.kind == "mandatory_progression"
    assert c_ow_b2.guards_boss is True
    assert c_ow_b2.guards_portal is True
    assert AbilityDoorDominanceTracker.is_prunable_classification(c_ow_b2) is False

    # 1c. OneWayExitTP with Ability Seed + Exit Teleport (no Boss)
    c_ow_seed = classify_door(
        "d_exit",
        {
            "room_id": "OneWayExitSeed",
            "grid": ["##########", "#a.D.....#", "####.....#", "####..S.T#", "##########"],
            "doors": [{"event": "d_exit", "pos": [3, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True}],
            "consumables": [{"type": "ATK", "value": 5, "pos": [1, 1]}],
            "items": [{"event": "seed", "item_id": 74, "is_ability_seed": True, "pos": [6, 3]}],
            "teleports": [{"event": "exit_tp", "pos": [8, 3], "target_map": "NextRoom", "target_pos": [1, 1]}],
        },
    )
    assert c_ow_seed.kind == "mandatory_progression"
    assert c_ow_seed.guards_seed is True
    assert c_ow_seed.guards_portal is True
    assert AbilityDoorDominanceTracker.is_prunable_classification(c_ow_seed) is False

    # 2. Real M20_Trials3 Trials3-3:blue_door2 borders RegionBarrierEvent (`door2`, cid=0)
    m20 = db.load_level("levels/main/M20_Trials3.json")
    c_m20 = classify_door("Trials3-3:blue_door2", m20)
    assert c_m20.kind == "mandatory_progression"
    assert c_m20.guards_progression is True
    assert AbilityDoorDominanceTracker.is_prunable_classification(c_m20) is False

    # 2b. Walled non-key relic inner door (cid=104) behind an ability pocket
    c_wri = classify_door(
        "d1",
        {
            "room_id": "WalledRelicInner",
            "grid": ["#######", "#P.D.a#", "####D##", "#######"],
            "doors": [
                {"event": "d1", "pos": [3, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
                {"event": "d_relic", "pos": [4, 2], "check_item_id": 104, "check_item_value": 1, "cost_item": True},
            ],
            "consumables": [{"type": "ATK", "value": 5, "pos": [5, 1]}],
        },
    )
    assert c_wri.kind == "mandatory_progression"
    assert c_wri.guards_progression is True
    assert AbilityDoorDominanceTracker.is_prunable_classification(c_wri) is False

    # 3. Explicit empty `grid: []` -> conservative mandatory_progression
    c_empty = classify_door(
        "d1",
        {"room_id": "eg", "grid": [], "doors": [{"event": "d1", "pos": [0, 0], "check_item_id": 1}]},
    )
    assert c_empty.kind == "mandatory_progression"
    assert c_empty.guards_progression is True
    assert AbilityDoorDominanceTracker.is_prunable_classification(c_empty) is False

    # 4. Direct ScarletResidualState adaptation forwards snapshot.difficulty cleanly
    snap_c1 = build_challenge_initial_snapshot(db, "C1")
    snap_c1_r8 = replace(snap_c1, room_id="Relic_08", pos=(9, 4), difficulty=0)
    res_c1_r8 = align_snapshot_to_database(snap_c1_r8, db)
    c_res = classify_door("Relic_08:yellow_door", res_c1_r8)
    assert c_res.kind == "ability_door"
    assert c_res.stat_gain_summary == {"ATK": 1}


def test_iteration4_case_a_exterior_monster_bridge_and_adj_monster(db: ScarletDatabase) -> None:
    """FIX-I4-1: Case-A doors that also bridge monster-bounded exterior regions or non-front
    adjacent hostile monsters MUST NOT classify as prunable `ability_door`, while genuinely
    hermetic empty alcoves (AntiArcana-02:yellow_door41/42) remain `ability_door`."""
    # 1a. Real M43_Bloodtower Bloodtower-06:yellow_door40 (level dict + raw room dict)
    m43 = db.load_level("levels/main/M43_Bloodtower.json")
    c_m43_lvl = classify_door("Bloodtower-06:yellow_door40", m43)
    c_m43_raw = classify_door("yellow_door40", m43["rooms"]["Bloodtower-06"])
    for c_m43 in (c_m43_lvl, c_m43_raw):
        assert c_m43.kind == "mandatory_progression"
        assert c_m43.guards_progression is True
        assert c_m43.guards_exp_monster is True
        assert AbilityDoorDominanceTracker.is_prunable_classification(c_m43) is False

    # 1b. Live ResidualRouteEnv standing at (13, 3) in M43_Bloodtower Bloodtower-06
    snap_base = build_challenge_initial_snapshot(db, "C1")
    snap_m43 = replace(
        snap_base,
        room_id="Bloodtower-06",
        pos=(13, 3),
        items={**snap_base.items, 1: 10},
    )
    res_m43 = align_snapshot_to_database(snap_m43, db)
    env_m43 = ResidualRouteEnv(res_m43, db, m43, max_room_hops=3)
    pure_names = {
        f"{env_m43.events[eid].room_id}:{env_m43.events[eid].raw.get('event', '')}"
        for eid in env_m43.pure_ability_door_eids
    }
    assert "Bloodtower-06:yellow_door40" not in pure_names
    openable_names = {
        f"{env_m43.events[eid].room_id}:{env_m43.events[eid].raw.get('event', '')}"
        for eid in env_m43.openable_pure_ability_doors(env_m43.initial_state)
    }
    assert "Bloodtower-06:yellow_door40" not in openable_names

    # 1c. Real M35_RoyalCloister Royal-08:blue_door2 (Case-A adjacent hostile monster bridge)
    m35 = db.load_level("levels/side/M35_RoyalCloister.json")
    c_r08 = classify_door("Royal-08:blue_door2", m35)
    assert c_r08.kind == "mandatory_progression"
    assert c_r08.guards_progression is True
    assert c_r08.guards_portal is True
    assert AbilityDoorDominanceTracker.is_prunable_classification(c_r08) is False

    # 2. Synthetic CaseAExteriorBridge (single door bypasses Boss to reach Seed + Portal)
    c_syn = classify_door(
        "d1",
        {
            "room_id": "CaseAExteriorBridge",
            "grid": [
                "###########",
                "#P..D.a####",
                "#M##.######",
                "#...S######",
                "#...T######",
                "###########",
            ],
            "doors": [{"event": "d1", "pos": [4, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True}],
            "consumables": [{"type": "ATK", "value": 5, "pos": [6, 1]}],
            "monsters": [{"event": "boss", "name": "Boss", "pos": [1, 2], "exp": 100, "is_boss": True}],
            "items": [{"event": "seed", "item_id": 74, "is_ability_seed": True, "pos": [4, 3]}],
            "teleports": [{"event": "tp", "pos": [4, 4], "target_map": "NextRoom"}],
        },
    )
    assert c_syn.kind == "mandatory_progression"
    assert c_syn.guards_seed is True
    assert c_syn.guards_portal is True
    assert AbilityDoorDominanceTracker.is_prunable_classification(c_syn) is False

    # 3. Synthetic CaseAAdjMonsterBridge (ZeroGuard directly adjacent to D -> Seed behind WallBoss)
    c_adj = classify_door(
        "d1",
        {
            "room_id": "CaseAAdjMonsterBridge",
            "grid": [
                "##########",
                "#...S#####",
                "#M##m#####",
                "#P..D.a###",
                "##########",
            ],
            "doors": [{"event": "d1", "pos": [4, 3], "check_item_id": 1, "check_item_value": 1, "cost_item": True}],
            "consumables": [{"type": "ATK", "value": 5, "pos": [6, 3]}],
            "monsters": [
                {"event": "boss", "name": "WallBoss", "pos": [1, 2], "exp": 100, "is_boss": True},
                {"event": "m_zero", "name": "ZeroGuard", "pos": [4, 2], "exp": 0},
            ],
            "items": [{"event": "seed", "item_id": 74, "is_ability_seed": True, "pos": [4, 1]}],
        },
    )
    assert c_adj.kind == "mandatory_progression"
    assert c_adj.guards_seed is True
    assert c_adj.guards_boss is True
    assert AbilityDoorDominanceTracker.is_prunable_classification(c_adj) is False

    # 4. Preservation: M28_City AntiArcana-02:yellow_door41/42 (empty hermetic 1-tile alcoves)
    # and M39_Star Star-04:yellow_door15 (monster strictly in front) remain `ability_door`.
    m28 = db.load_level("levels/main/M28_City.json")
    for did in ("AntiArcana-02:yellow_door41", "AntiArcana-02:yellow_door42"):
        c_keep = classify_door(did, m28)
        assert c_keep.kind == "ability_door", f"{did} must remain ability_door, got {c_keep}"
        assert AbilityDoorDominanceTracker.is_prunable_classification(c_keep) is True
    m39 = db.load_level("levels/main/M39_Star.json")
    c_star15 = classify_door("Star-04:yellow_door15", m39)
    assert c_star15.kind == "ability_door"
    assert AbilityDoorDominanceTracker.is_prunable_classification(c_star15) is True


def test_iteration4_strict_exterior_approach_chain_door_filtering(db: ScarletDatabase) -> None:
    """FIX-I4-2: Adjacent chain doors must NEVER be silently dropped when they form
    alternate-route junctions, cycles, diamond detours, or boss shortcuts; pure linear
    chains and side-by-side exterior doors remain preserved."""
    # 1. ChainedLoopInnerDoor (d1[1Y] -> d2[1Y] -> {ATK+5, d3[1Y] -> Boss <- d4[1R]})
    c_loop = classify_door(
        "d2",
        {
            "room_id": "ChainedLoopInnerDoor",
            "grid": ["########", "#P.D####", "#.#Da###", "#.#D####", "#D..B###", "########"],
            "doors": [
                {"event": "d1", "pos": [3, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
                {"event": "d2", "pos": [3, 2], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
                {"event": "d3", "pos": [3, 3], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
                {"event": "d4", "pos": [1, 4], "check_item_id": 3, "check_item_value": 1, "cost_item": True},
            ],
            "consumables": [{"type": "ATK", "value": 5, "pos": [4, 2]}],
            "monsters": [{"event": "boss", "name": "Boss", "pos": [4, 4], "exp": 50, "is_boss": True}],
        },
    )
    assert c_loop.kind == "mandatory_progression"
    assert AbilityDoorDominanceTracker.is_prunable_classification(c_loop) is False

    # 2. SymTwoBranchChain (P -> da[1Y] -> d1[1Y] -> d2[1Y](ATK+5) <- d3[1Y] <- db[1R](Boss) <- P)
    c_sym = classify_door(
        "d2",
        {
            "room_id": "SymTwoBranchChain",
            "grid": ["#########", "#P.D.D###", "#.###Da##", "#.###D###", "#..D..B##", "#########"],
            "doors": [
                {"event": "da", "pos": [3, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
                {"event": "d1", "pos": [5, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
                {"event": "d2", "pos": [5, 2], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
                {"event": "d3", "pos": [5, 3], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
                {"event": "db", "pos": [3, 4], "check_item_id": 3, "check_item_value": 1, "cost_item": True},
            ],
            "consumables": [{"type": "ATK", "value": 5, "pos": [6, 2]}],
            "monsters": [{"event": "boss", "name": "Boss", "pos": [6, 4], "exp": 50, "is_boss": True}],
        },
    )
    assert c_sym.kind == "mandatory_progression"
    assert AbilityDoorDominanceTracker.is_prunable_classification(c_sym) is False

    # 3. Diamond2x2Chain (d2 connects to d4 -> Boss+Seed, bypassing 3-Red d3)
    c_dia = classify_door(
        "d2",
        {
            "room_id": "Diamond2x2Chain",
            "grid": ["##########", "#P.DD.a###", "###DD#####", "####SB####", "##########"],
            "doors": [
                {"event": "d1", "pos": [3, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
                {"event": "d2", "pos": [4, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
                {"event": "d3", "pos": [3, 2], "check_item_id": 3, "check_item_value": 3, "cost_item": True},
                {"event": "d4", "pos": [4, 2], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
            ],
            "consumables": [{"type": "ATK", "value": 5, "pos": [6, 1]}],
            "monsters": [{"event": "boss", "name": "Boss", "pos": [5, 3], "exp": 50, "is_boss": True}],
            "items": [{"event": "seed", "item_id": 74, "is_ability_seed": True, "pos": [4, 3]}],
        },
    )
    assert c_dia.kind == "mandatory_progression"
    assert AbilityDoorDominanceTracker.is_prunable_classification(c_dia) is False

    # 4. DetourChainD3 (d2 connects to d3 -> Boss+Seed, both open-corridor and 3-Red detour variants)
    for det_name, det_grid in (
        ("DetourChainD3", ["##########", "#P..DD.a##", "#D...D####", "#####B####", "#####S####", "##########"]),
        ("DetourChainD3Walled", ["##########", "#P..DD.a##", "#.###D####", "#D....####", "#####B####", "#####S####", "##########"]),
    ):
        d4_pos = [1, 2] if det_name == "DetourChainD3" else [1, 3]
        b_pos = [5, 3] if det_name == "DetourChainD3" else [5, 4]
        s_pos = [5, 4] if det_name == "DetourChainD3" else [5, 5]
        c_det = classify_door(
            "d2",
            {
                "room_id": det_name,
                "grid": det_grid,
                "doors": [
                    {"event": "d1", "pos": [4, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
                    {"event": "d2", "pos": [5, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
                    {"event": "d3", "pos": [5, 2], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
                    {"event": "d4", "pos": d4_pos, "check_item_id": 3, "check_item_value": 3, "cost_item": True},
                ],
                "consumables": [{"type": "ATK", "value": 5, "pos": [7, 1]}],
                "monsters": [{"event": "boss", "name": "Boss", "pos": b_pos, "exp": 50, "is_boss": True}],
                "items": [{"event": "seed", "item_id": 74, "is_ability_seed": True, "pos": s_pos}],
            },
        )
        assert c_det.kind == "mandatory_progression", f"{det_name}: got {c_det}"
        assert AbilityDoorDominanceTracker.is_prunable_classification(c_det) is False

    # 5. BossShortcutChain (d2 -> d3 -> Seed+Portal bypassing WallBoss; ext_door_cells floods past WallBoss)
    c_bs = classify_door(
        "d2",
        {
            "room_id": "BossShortcutChain",
            "grid": ["##########", "#P..DD.a##", "#M###D####", "#....S####", "#....T####", "##########"],
            "doors": [
                {"event": "d1", "pos": [4, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
                {"event": "d2", "pos": [5, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
                {"event": "d3", "pos": [5, 2], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
            ],
            "consumables": [{"type": "ATK", "value": 5, "pos": [7, 1]}],
            "monsters": [{"event": "boss", "name": "WallBoss", "pos": [1, 2], "exp": 100, "is_boss": True}],
            "items": [{"event": "seed", "item_id": 74, "is_ability_seed": True, "pos": [5, 3]}],
            "teleports": [{"event": "tp", "pos": [5, 4], "target_map": "Next"}],
        },
    )
    assert c_bs.kind == "mandatory_progression"
    assert AbilityDoorDominanceTracker.is_prunable_classification(c_bs) is False

    # 6. Preserved linear chains & side-by-side doors
    c_four_d4 = classify_door(
        "d4",
        {
            "room_id": "FourChain",
            "grid": ["##########", "#P.DDDD.a#", "##########"],
            "doors": [
                {"event": "d1", "pos": [3, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
                {"event": "d2", "pos": [4, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
                {"event": "d3", "pos": [5, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
                {"event": "d4", "pos": [6, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
            ],
            "consumables": [{"type": "ATK", "value": 5, "pos": [8, 1]}],
        },
    )
    assert c_four_d4.kind == "ability_door"
    assert c_four_d4.stat_gain_summary == {"ATK": 5}

    c3 = db.load_level("levels/challenge/C3_AlchemistTower.json")
    for ev_name, exp_cost in (
        ("AlchemistTower-B01:blue_door19", -4),
        ("AlchemistTower-B01:blue_door14", -3),
        ("AlchemistTower-B01:blue_door17", -2),
        ("AlchemistTower-B01:blue_door18", -1),
    ):
        c_b01 = classify_door(ev_name, c3)
        assert c_b01.kind == "mandatory_progression"
        assert c_b01.key_pocket_delta == {2: exp_cost}

    m03 = db.load_level("levels/main/M03_Tutorial2.json")
    c_tut5 = classify_door("Tutorial-Forest05:yellow_door5", m03)
    assert c_tut5.kind == "ability_door"
    assert c_tut5.stat_gain_summary == {"HPMAX": 100}

    m39 = db.load_level("levels/main/M39_Star.json")
    c_star2 = classify_door("Star-cave02R1:blue_door2", m39)
    assert c_star2.kind == "ability_door"
    assert c_star2.stat_gain_summary == {"ATK": 40, "DEF": 40}


def test_iteration4_malformed_grid_non_sequence_rows_no_crash() -> None:
    """FIX-I4-3: Malformed grids containing None or scalar rows must not raise TypeError."""
    c_mal1 = classify_door(
        "d1",
        {
            "room_id": "MalGrid",
            "grid": ["#####", None, "#####"],
            "doors": [{"event": "d1", "pos": [1, 0], "check_item_id": 1, "check_item_value": 1, "cost_item": True}],
        },
    )
    assert c_mal1.kind in ("mandatory_progression", "resource_door")
    assert AbilityDoorDominanceTracker.is_prunable_classification(c_mal1) is False

    c_mal2 = classify_door(
        "d1",
        {
            "room_id": "MalGridScalar",
            "grid": [None, 123],
            "doors": [{"event": "d1", "pos": [0, 0], "check_item_id": 1, "check_item_value": 1, "cost_item": True}],
        },
    )
    assert c_mal2.kind == "mandatory_progression"
    assert AbilityDoorDominanceTracker.is_prunable_classification(c_mal2) is False


def test_iteration5_door_approach_adj_monster_and_disconnected_multi_entry_front() -> None:
    """FIX-I5-1 & FIX-I5-2: Regression tests for all 5 chal1_iter4 counterexamples.

    1. DoorApproachSingleAdjMon: P -> d1(1Y) -> d2(1Y) -> {ATK+5, ZeroGuard -> Seed + Portal}
       bypassing WallBoss.
    2. DoorApproachSingleAdjMonRed: same bypass around a 3-Red door d3.
    3. TwoEntryFrontMonSideDoor: E1 -> m_front -> d1(1Y) -> {ATK+5, d2(1Y) -> Seed + E2}
       bypassing WallBoss.
    4. TwoTPFrontMonSideDoor: raw-dict 2-teleport variant of (3).
    5. DoorApproachD2E2: 3-door bridge E1 - d0 - d1(ATK+5) - d2 - E2 + Boss.
    """
    # 1. DoorApproachSingleAdjMon (FIX-I5-1)
    c1 = classify_door(
        "d2",
        {
            "room_id": "DoorApproachSingleAdjMon",
            "grid": [
                "############",
                "#P.DD.a#####",
                "#B##m#######",
                "#...S#######",
                "#...T#######",
                "############",
            ],
            "doors": [
                {"event": "d1", "pos": [3, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
                {"event": "d2", "pos": [4, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
            ],
            "consumables": [{"type": "ATK", "value": 5, "pos": [6, 1]}],
            "monsters": [
                {"event": "boss", "name": "WallBoss", "pos": [1, 2], "exp": 100, "is_boss": True},
                {"event": "m_zero", "name": "ZeroGuard", "pos": [4, 2], "exp": 0},
            ],
            "items": [{"event": "seed", "item_id": 74, "is_ability_seed": True, "pos": [4, 3]}],
            "teleports": [{"event": "tp", "pos": [4, 4], "target_map": "NextRoom"}],
        },
    )
    assert c1.kind == "mandatory_progression"
    assert c1.guards_seed is True
    assert c1.guards_portal is True
    assert AbilityDoorDominanceTracker.is_prunable_classification(c1) is False

    # 2. DoorApproachSingleAdjMonRed (FIX-I5-1)
    c2 = classify_door(
        "d2",
        {
            "room_id": "DoorApproachSingleAdjMonRed",
            "grid": [
                "############",
                "#P.DD.a#####",
                "#D##m#######",
                "#...S#######",
                "#...T#######",
                "############",
            ],
            "doors": [
                {"event": "d1", "pos": [3, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
                {"event": "d2", "pos": [4, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
                {"event": "d3", "pos": [1, 2], "check_item_id": 3, "check_item_value": 3, "cost_item": True},
            ],
            "consumables": [{"type": "ATK", "value": 5, "pos": [6, 1]}],
            "monsters": [{"event": "m_zero", "name": "ZeroGuard", "pos": [4, 2], "exp": 0}],
            "items": [{"event": "seed", "item_id": 74, "is_ability_seed": True, "pos": [4, 3]}],
            "teleports": [{"event": "tp", "pos": [4, 4], "target_map": "NextRoom"}],
        },
    )
    assert c2.kind == "mandatory_progression"
    assert c2.guards_seed is True
    assert c2.guards_portal is True
    assert AbilityDoorDominanceTracker.is_prunable_classification(c2) is False

    # 3. TwoEntryFrontMonSideDoor (FIX-I5-2)
    c_2e = classify_door(
        "d1",
        {
            "room_id": "TwoEntryFrontMonSideDoor",
            "grid": ["##########", "#P..mDa###", "#B###D####", "#P...S####", "##########"],
            "entry_positions": [[1, 1], [1, 3]],
            "doors": [
                {"event": "d1", "pos": [5, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
                {"event": "d2", "pos": [5, 2], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
            ],
            "consumables": [{"type": "ATK", "value": 5, "pos": [6, 1]}],
            "monsters": [
                {"event": "m_front", "name": "FrontMon", "pos": [4, 1], "exp": 0},
                {"event": "boss", "name": "WallBoss", "pos": [1, 2], "exp": 100, "is_boss": True},
            ],
            "items": [{"event": "seed", "item_id": 74, "is_ability_seed": True, "pos": [5, 3]}],
        },
    )
    assert c_2e.kind == "mandatory_progression"
    assert AbilityDoorDominanceTracker.is_prunable_classification(c_2e) is False

    # 4. TwoTPFrontMonSideDoor (FIX-I5-2)
    c_2tp = classify_door(
        "d1",
        {
            "room_id": "TwoTPFrontMonSideDoor",
            "grid": ["##########", "#T..mDa###", "#B###D####", "#T...S####", "##########"],
            "doors": [
                {"event": "d1", "pos": [5, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
                {"event": "d2", "pos": [5, 2], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
            ],
            "consumables": [{"type": "ATK", "value": 5, "pos": [6, 1]}],
            "monsters": [
                {"event": "m_front", "name": "FrontMon", "pos": [4, 1], "exp": 0},
                {"event": "boss", "name": "WallBoss", "pos": [1, 2], "exp": 100, "is_boss": True},
            ],
            "items": [{"event": "seed", "item_id": 74, "is_ability_seed": True, "pos": [5, 3]}],
            "teleports": [
                {"event": "tp1", "pos": [1, 1], "target_map": "Prev"},
                {"event": "tp2", "pos": [1, 3], "target_map": "Next"},
            ],
        },
    )
    assert c_2tp.kind == "mandatory_progression"
    assert AbilityDoorDominanceTracker.is_prunable_classification(c_2tp) is False

    # 5. DoorApproachD2E2 (FIX-I5-2)
    c_3b = classify_door(
        "d1",
        {
            "room_id": "DoorApproachD2E2",
            "grid": ["###########", "#P..#..P###", "###DDD.####", "####a#.B###", "###########"],
            "entry_positions": [[1, 1], [7, 1]],
            "doors": [
                {"event": "d0", "pos": [3, 2], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
                {"event": "d1", "pos": [4, 2], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
                {"event": "d2", "pos": [5, 2], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
            ],
            "consumables": [{"type": "ATK", "value": 5, "pos": [4, 3]}],
            "monsters": [{"event": "boss", "name": "Boss", "pos": [7, 3], "exp": 50, "is_boss": True}],
        },
    )
    assert c_3b.kind == "mandatory_progression"
    assert AbilityDoorDominanceTracker.is_prunable_classification(c_3b) is False

    # 6. Genuine sole-front-monster linear chain P -> m_front -> d1 -> d2 -> ATK+5 remains preserved
    lin_ctx = {
        "room_id": "FrontMonLinearChain",
        "grid": ["##########", "#P.mDD.a##", "##########"],
        "doors": [
            {"event": "d1", "pos": [4, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
            {"event": "d2", "pos": [5, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True},
        ],
        "consumables": [{"type": "ATK", "value": 5, "pos": [7, 1]}],
        "monsters": [{"event": "m_front", "name": "FrontMon", "pos": [3, 1], "exp": 0}],
    }
    c_lin1 = classify_door("d1", lin_ctx)
    assert c_lin1.kind == "resource_door"
    assert c_lin1.guards_progression is False
    assert c_lin1.stat_gain_summary == {"ATK": 5}
    assert c_lin1.key_pocket_delta == {1: -2}
    c_lin2 = classify_door("d2", lin_ctx)
    assert c_lin2.kind == "ability_door"
    assert c_lin2.stat_gain_summary == {"ATK": 5}
    assert c_lin2.key_pocket_delta == {1: -1}


def test_iteration6_advisor_wall_tile_doors_lookahead_and_warnings(db: ScarletDatabase) -> None:
    """BUG-I5-1 regression: advisor.py sees wall-tile doors/monsters, traverses wall-tile blockers
    during `_lookahead_behind_blocker`, handles cleared wall-tile doorways, and preserves allied-unit blocking."""
    from scarlet.advisor import _room_bfs_frontier
    from scarlet.live_save import ResidualRoomState

    def _build_save(
        mode: str,
        mission_id: int,
        room_id: str,
        pos: tuple[int, int],
        items: dict[str, int],
        *,
        map_data: dict[str, Any] | None = None,
        difficulty: int = 1,
    ) -> dict[str, Any]:
        return {
            "time": 1.0,
            "gameData": {
                "gameDifficulty": difficulty,
                "level": 10,
                "hp": 50000,
                "maxHp": 50000,
                "mp": 10,
                "maxMp": 10,
                "atk": 5000,
                "def": 5000,
                "mdef": 100,
                "spd": 100,
                "exp": 0,
                "gold": 0,
                "bloodPoint": 0,
                "item": dict(items),
                "equip": {},
                "talent": {},
                "skill": [],
                "gameVariables": {
                    "challengeMode": (mode == "challenge"),
                    "SelectMissionId": mission_id,
                    "mapName": room_id,
                },
            },
            "playerData": {
                "Player": {
                    "mapKey": room_id,
                    "position": f"Vector2i({pos[0]}, {pos[1]})",
                    "direction": 0,
                }
            },
            "mapData": map_data or {},
        }

    # 1. M03_Tutorial2 Tutorial-Forest05:yellow_door5 (pos=(8, 11) on wall_cells)
    for diff in (0, 1):
        save_m03 = _build_save(
            "campaign",
            3,
            "Tutorial-Forest05",
            (9, 11),
            {"1": 2},
            map_data={"Tutorial-Forest05": {"eventdata": {"yellow_door6": {"dead": True}}}},
            difficulty=diff,
        )
        res_m03 = align_snapshot_to_database(LiveSaveSnapshot.from_save_dict(save_m03), db)
        rep_m03 = generate_tactical_advice(res_m03, db, top_k=15, max_room_hops=0, include_routes=False)
        wi_m03 = [d for d in rep_m03.what_if["doors"] if d["door_id"] == "Tutorial-Forest05:yellow_door5"]
        assert len(wi_m03) == 1, f"diff={diff}: yellow_door5 missing from what_if"
        assert wi_m03[0]["door_classification"]["kind"] == "ability_door"
        assert wi_m03[0]["loot_value"] > 0
        assert any("最大生命+100" in tag for tag in wi_m03[0]["behind_loot"])
        assert any("血瓶+100" in tag for tag in wi_m03[0]["behind_loot"])
        recs_m03 = [
            r
            for r in rep_m03.recommendations
            if r.action_type == "open_door" and r.metrics.get("door_id") == "Tutorial-Forest05:yellow_door5"
        ]
        assert len(recs_m03) == 1
        assert recs_m03[0].door_classification is not None
        assert recs_m03[0].door_classification["kind"] == "ability_door"
        assert any("能力门若开局未咸，后期再开必亏" in w for w in rep_m03.warnings)

    # 1b. When Tutorial-Forest05:yellow_door5 (wall-tile door) is itself cleared (dead: True),
    # player at (9, 11) walks through the opened wall-tile doorway and reaches HPMAX+100 / HP+100 directly.
    save_m03_opened = _build_save(
        "campaign",
        3,
        "Tutorial-Forest05",
        (9, 11),
        {"1": 1},
        map_data={
            "Tutorial-Forest05": {
                "eventdata": {"yellow_door6": {"dead": True}, "yellow_door5": {"dead": True}}
            }
        },
        difficulty=1,
    )
    res_m03_opened = align_snapshot_to_database(LiveSaveSnapshot.from_save_dict(save_m03_opened), db)
    rep_m03_opened = generate_tactical_advice(res_m03_opened, db, top_k=15, max_room_hops=0, include_routes=False)
    pickup_recs = [r for r in rep_m03_opened.recommendations if r.action_type == "pickup_consumable"]
    assert any(r.pos == (7, 12) and r.metrics.get("type") == "HPMAX" for r in pickup_recs)

    # 2. M43_Bloodtower Bloodtower-42:red_door14 (game's ONLY 3G misnamed door, on wall_cells)
    for items, expect_openable in (({"3": 10}, False), ({"4": 2}, False), ({"4": 3}, True)):
        save_m43 = _build_save(
            "campaign",
            43,
            "Bloodtower-42",
            (12, 5),
            items,
            map_data={"Bloodtower-42": {"eventdata": {"enemy62": {"dead": True}}}},
        )
        res_m43 = align_snapshot_to_database(LiveSaveSnapshot.from_save_dict(save_m43), db)
        rep_m43 = generate_tactical_advice(res_m43, db, top_k=15, max_room_hops=0, include_routes=False)
        wi_m43 = [d for d in rep_m43.what_if["doors"] if d["door_id"] == "Bloodtower-42:red_door14"]
        assert len(wi_m43) == 1, f"items={items}: red_door14 missing from what_if"
        assert wi_m43[0]["door_name"] == "绿钥匙"
        assert wi_m43[0]["key_item_id"] == 4
        assert wi_m43[0]["key_cost"] == 3
        if expect_openable:
            assert wi_m43[0]["verdict"] != "资源不足"
            assert "消耗 3 把绿钥匙" in wi_m43[0]["cost_desc"]
        else:
            assert wi_m43[0]["verdict"] == "资源不足"
            assert "需要 3 把绿钥匙" in wi_m43[0]["cost_desc"]

    # 3. C3_AlchemistTower AlchemistTower-05-1:yellow_door15 (wall-tile door) + AlchemistTower-05:door2
    save_c3 = _build_save("challenge", 3, "AlchemistTower-05-1", (9, 7), {"1": 5})
    res_c3 = align_snapshot_to_database(LiveSaveSnapshot.from_save_dict(save_c3), db)
    rep_c3 = generate_tactical_advice(res_c3, db, top_k=15, max_room_hops=1, include_routes=False)
    c3_door_ids = {d["door_id"] for d in rep_c3.what_if["doors"]}
    assert "AlchemistTower-05-1:yellow_door15" in c3_door_ids
    assert "AlchemistTower-05:door2" in c3_door_ids

    # 4. M23_Ravine Ravine-08:yellow_door2 (wall-tile pure-stat ability_door, HPMAX+800)
    # 4a. Exterior approach side (14, 5) and (13, 4): ability_door + behind-door loot + no-late-skim warning
    for ext_pos in ((14, 5), (13, 4)):
        save_m23_ext = _build_save("campaign", 23, "Ravine-08", ext_pos, {"1": 5})
        res_m23_ext = align_snapshot_to_database(LiveSaveSnapshot.from_save_dict(save_m23_ext), db)
        rep_m23_ext = generate_tactical_advice(res_m23_ext, db, top_k=15, max_room_hops=0, include_routes=False)
        wi_m23 = [d for d in rep_m23_ext.what_if["doors"] if d["door_id"] == "Ravine-08:yellow_door2"]
        assert len(wi_m23) == 1, f"pos={ext_pos}: Ravine-08:yellow_door2 missing"
        assert wi_m23[0]["door_classification"]["kind"] == "ability_door"
        assert any("最大生命+800" in tag for tag in wi_m23[0]["behind_loot"])
        assert any("能力门若开局未咸，后期再开必亏" in w for w in rep_m23_ext.warnings)

    # 4b. Interior adjacent tile (15, 4): door is still visible in what_if["doors"]
    save_m23_int = _build_save("campaign", 23, "Ravine-08", (15, 4), {"1": 5})
    res_m23_int = align_snapshot_to_database(LiveSaveSnapshot.from_save_dict(save_m23_int), db)
    rep_m23_int = generate_tactical_advice(res_m23_int, db, top_k=15, max_room_hops=0, include_routes=False)
    wi_m23_int = [d for d in rep_m23_int.what_if["doors"] if d["door_id"] == "Ravine-08:yellow_door2"]
    assert len(wi_m23_int) == 1
    assert wi_m23_int[0]["loot_value"] > 0

    # 5. Allied-unit blocking preservation (on BOTH non-wall and wall tiles, including ignore_blocking_pos)
    for ally_on_wall in (False, True):
        static_ally = {
            "width": 7,
            "height": 3,
            "wall_cells": [[2, 1]] if ally_on_wall else [],
            "water_cells": [],
            "doors": [],
            "monsters": [],
            "items": [],
            "consumables": [],
            "teleports": [],
            "specials": [],
        }
        rroom_ally = ResidualRoomState(
            room_id="AllyTest",
            map_name="AllyTest",
            width=7,
            height=3,
            monsters=[
                {
                    "event": "ally_guard",
                    "name": "皇家护卫",
                    "pos": [2, 1],
                    "skills": {"自卫反击": 1, "军团协同": 10},
                }
            ],
            items=[],
            consumables=[{"event": "behind_gem", "type": "ATK", "value": 5, "pos": [3, 1]}],
            doors=[],
            teleports=[],
            traps_gears=[],
            specials=[],
            temp_events={},
            cleared_count=0,
        )
        # Corridors blocked at y=0 and y=2 so (2, 1) is the sole bridge from (1, 1) to (3, 1)
        static_ally["wall_cells"] = [
            [x, y]
            for x in range(7)
            for y in range(3)
            if y in (0, 2) or x in (0, 6) or (ally_on_wall and (x, y) == (2, 1))
        ]
        vis_norm, front_norm = _room_bfs_frontier(static_ally, rroom_ally, [(1, 1)])
        assert (2, 1) not in vis_norm
        assert (3, 1) not in vis_norm
        assert front_norm["monsters"] == []
        assert front_norm["consumables"] == []

        # Even if ignore_blocking_pos is passed as the allied unit's tile, it stays strictly blocked
        vis_ign, front_ign = _room_bfs_frontier(
            static_ally, rroom_ally, [(1, 1)], ignore_blocking_pos=(2, 1)
        )
        assert (2, 1) not in vis_ign
        assert (3, 1) not in vis_ign
        assert front_ign["monsters"] == []
        assert front_ign["consumables"] == []

    # Also verify real C6 allied units never appear as battle recommendations in advisor.py
    snap_c6 = build_challenge_initial_snapshot(db, "C6")
    res_c6 = align_snapshot_to_database(snap_c6, db)
    rep_c6 = generate_tactical_advice(res_c6, db, top_k=20, max_room_hops=2, include_routes=False)
    for rec in rep_c6.recommendations:
        if rec.action_type in ("battle", "battle_q"):
            assert "卫兵" not in rec.title and "护卫" not in rec.title


def test_iteration7_advisor_void_bounds_and_route_advisor_cleared_wall_tiles(
    db: ScarletDatabase,
) -> None:
    """FIX-I7-1 & FIX-I7-2 regressions:
    1. advisor._room_bfs_frontier excludes off-map specials/traps_gears from its bounding box
       (eliminating outer-void wraparound leaks on C4 Clocktower-11@(5,6) and C3 AlchemistTower-C02@(12,0))
       while still collecting in-bounds specials/traps_gears.
    2. route_advisor.ResidualRouteEnv._compile_room carves already-cleared static wall-tile doors
       and non-allied monsters (matching advisor.py) on M03 Tutorial-Forest05 and M43 Bloodtower-42.
    3. ResidualRouteEnv._compile_room preserves easy_only blocking at difficulty=1 and strict
       blocking for live allied units sharing a tile with a cleared wall-tile door.
    """
    from scarlet.advisor import _room_bfs_frontier

    # 1a. C4_Clocktower Clocktower-11@(5, 6): zero outer-void wraparound leak
    c4_file = next(m["file"] for m in db.index["levels"]["challenge"] if m["id"] == "C4_Clocktower")
    c4_lvl = db.load_level(c4_file)
    snap_c4 = replace(
        build_challenge_initial_snapshot(db, "C4_Clocktower"),
        room_id="Clocktower-11",
        map_name="Clocktower-11",
        pos=(5, 6),
    )
    res_c4 = align_snapshot_to_database(snap_c4, db)
    rep_c4 = generate_tactical_advice(res_c4, db, top_k=20, max_room_hops=0, include_routes=False)
    vis_c4, fr_c4 = _room_bfs_frontier(
        c4_lvl["rooms"]["Clocktower-11"],
        res_c4.rooms["Clocktower-11"],
        [(5, 6)],
        cleared_events=snap_c4.cleared_events_by_room.get("Clocktower-11", frozenset()),
        difficulty=int(snap_c4.difficulty),
    )
    env_c4 = ResidualRouteEnv(res_c4, db, c4_lvl, max_room_hops=0)
    ra_free_c4, ra_mons_c4, ra_doors_c4, _ = env_c4.reachable_frontier(0)

    adv_c4_door_ids = {d["door_id"] for d in rep_c4.what_if["doors"]}
    ra_c4_door_ids = {f"{env_c4.events[e].room_id}:{env_c4.events[e].raw.get('event')}" for e in ra_doors_c4}
    assert adv_c4_door_ids == {"Clocktower-11:yellow_door8"}
    assert ra_c4_door_ids == {"Clocktower-11:yellow_door8"}
    assert "Clocktower-11:yellow_door4" not in adv_c4_door_ids
    assert all(r.pos not in {(5, 4), (5, 14)} for r in rep_c4.recommendations)
    assert fr_c4["consumables"] == []
    assert tuple(ra_free_c4) == ()
    bfs_c4_mons = {(m.get("event"), tuple(m.get("live_pos") or m.get("pos"))) for m in fr_c4["monsters"]}
    ra_c4_mons = {(env_c4.events[e].raw.get("event"), env_c4.events[e].pos) for e in ra_mons_c4}
    assert bfs_c4_mons == ra_c4_mons
    assert all(ev not in {"enemy4", "enemy9"} for ev, _ in bfs_c4_mons)
    assert all(x >= 5 for x, _ in vis_c4)

    # 1b. C3_AlchemistTower AlchemistTower-C02@(12, 0): zero outer-void wraparound leak
    c3_file = next(m["file"] for m in db.index["levels"]["challenge"] if m["id"] == "C3_AlchemistTower")
    c3_lvl = db.load_level(c3_file)
    snap_c3 = replace(
        build_challenge_initial_snapshot(db, "C3_AlchemistTower"),
        room_id="AlchemistTower-C02",
        map_name="AlchemistTower-C02",
        pos=(12, 0),
    )
    res_c3 = align_snapshot_to_database(snap_c3, db)
    rep_c3 = generate_tactical_advice(res_c3, db, top_k=20, max_room_hops=0, include_routes=False)
    vis_c3, fr_c3 = _room_bfs_frontier(
        c3_lvl["rooms"]["AlchemistTower-C02"],
        res_c3.rooms["AlchemistTower-C02"],
        [(12, 0)],
        cleared_events=snap_c3.cleared_events_by_room.get("AlchemistTower-C02", frozenset()),
        difficulty=int(snap_c3.difficulty),
    )
    env_c3 = ResidualRouteEnv(res_c3, db, c3_lvl, max_room_hops=0)
    ra_free_c3, ra_mons_c3, ra_doors_c3, _ = env_c3.reachable_frontier(0)

    adv_c3_whatif_ids = {d["door_id"] for d in rep_c3.what_if["doors"]}
    bfs_c3_doors = {(d.get("event"), tuple(d.get("live_pos") or d.get("pos"))) for d in fr_c3["doors"]}
    ra_c3_doors = {(env_c3.events[e].raw.get("event"), env_c3.events[e].pos) for e in ra_doors_c3}
    bfs_c3_mons = {(m.get("event"), tuple(m.get("live_pos") or m.get("pos"))) for m in fr_c3["monsters"]}
    ra_c3_mons = {(env_c3.events[e].raw.get("event"), env_c3.events[e].pos) for e in ra_mons_c3}
    assert "AlchemistTower-C02:yellow_door87" not in adv_c3_whatif_ids
    assert bfs_c3_doors == ra_c3_doors
    assert bfs_c3_mons == ra_c3_mons
    assert all(ev != "yellow_door87" for ev, _ in bfs_c3_doors)
    assert all(x >= 6 for x, _ in vis_c3)

    # 2. M03_Tutorial2 Tutorial-Forest05: yellow_door6 & wall-tile yellow_door5@(8, 11) cleared
    m03_file = next(m["file"] for m in db.index["levels"]["main"] if m["id"] == "M03_Tutorial2")
    m03_lvl = db.load_level(m03_file)
    snap_m03 = replace(
        build_challenge_initial_snapshot(db, "C1_Relic"),
        mode="campaign",
        difficulty=1,
        mission_id=3,
        room_id="Tutorial-Forest05",
        map_name="Tutorial-Forest05",
        pos=(9, 11),
        map_data={
            "Tutorial-Forest05": {
                "eventdata": {"yellow_door6": {"dead": True}, "yellow_door5": {"dead": True}}
            }
        },
        cleared_events_by_room={"Tutorial-Forest05": frozenset({"yellow_door6", "yellow_door5"})},
    )
    res_m03 = align_snapshot_to_database(snap_m03, db)
    vis_m03, fr_m03 = _room_bfs_frontier(
        m03_lvl["rooms"]["Tutorial-Forest05"],
        res_m03.rooms["Tutorial-Forest05"],
        [(9, 11)],
        cleared_events=snap_m03.cleared_events_by_room["Tutorial-Forest05"],
        difficulty=1,
    )
    env_m03 = ResidualRouteEnv(res_m03, db, m03_lvl, max_room_hops=0)
    ra_free_m03, _, _, _ = env_m03.reachable_frontier(0)
    assert (8, 11) in vis_m03
    assert (8, 11) in env_m03.rooms["Tutorial-Forest05"].cell_node
    adv_m03_cons = {
        (tuple(c.get("live_pos") or c.get("pos")), c.get("type"), int(c.get("value", 0)))
        for c in fr_m03["consumables"]
    }
    ra_m03_cons = {
        (env_m03.events[e].pos, env_m03.events[e].raw.get("type"), int(env_m03.events[e].raw.get("value", 0)))
        for e in ra_free_m03
        if env_m03.events[e].kind == "consumable"
    }
    assert ((7, 12), "HPMAX", 100) in adv_m03_cons
    assert ((6, 13), "HP", 100) in adv_m03_cons
    assert ((7, 12), "HPMAX", 100) in ra_m03_cons
    assert ((6, 13), "HP", 100) in ra_m03_cons
    assert adv_m03_cons == ra_m03_cons

    # 3. M43_Bloodtower Bloodtower-42: wall-tile enemy62@(12, 5) cleared, player at (12, 4)
    m43_file = next(m["file"] for m in db.index["levels"]["main"] if m["id"] == "M43_Bloodtower")
    m43_lvl = db.load_level(m43_file)
    snap_m43 = replace(
        build_challenge_initial_snapshot(db, "C1_Relic"),
        mode="campaign",
        difficulty=1,
        mission_id=43,
        room_id="Bloodtower-42",
        map_name="Bloodtower-42",
        pos=(12, 4),
        map_data={"Bloodtower-42": {"eventdata": {"enemy62": {"dead": True}}}},
        cleared_events_by_room={"Bloodtower-42": frozenset({"enemy62"})},
    )
    res_m43 = align_snapshot_to_database(snap_m43, db)
    vis_m43, fr_m43 = _room_bfs_frontier(
        m43_lvl["rooms"]["Bloodtower-42"],
        res_m43.rooms["Bloodtower-42"],
        [(12, 4)],
        cleared_events=snap_m43.cleared_events_by_room["Bloodtower-42"],
        difficulty=1,
    )
    env_m43 = ResidualRouteEnv(res_m43, db, m43_lvl, max_room_hops=0)
    _, _, ra_doors_m43, _ = env_m43.reachable_frontier(0)
    assert (12, 5) in vis_m43
    assert (12, 5) in env_m43.rooms["Bloodtower-42"].cell_node
    adv_m43_doors = {
        (d.get("event"), int(d.get("check_item_id", 0)), int(d.get("check_item_value", 0)))
        for d in fr_m43["doors"]
    }
    ra_m43_doors = {
        (
            env_m43.events[e].raw.get("event"),
            int(env_m43.events[e].raw.get("check_item_id", 0)),
            int(env_m43.events[e].raw.get("check_item_value", 0)),
        )
        for e in ra_doors_m43
    }
    assert ("red_door14", 4, 3) in adv_m43_doors
    assert ("red_door14", 4, 3) in ra_m43_doors
    assert adv_m43_doors == ra_m43_doors

    # 4. Allied-unit & easy_only preservation in ResidualRouteEnv._compile_room
    from scarlet.live_save import ResidualRoomState

    base_res_syn = align_snapshot_to_database(build_challenge_initial_snapshot(db, "C1_Relic"), db)

    base_walls = [
        [x, y]
        for x in range(7)
        for y in range(3)
        if y in (0, 2) or x in (0, 6) or (x, y) == (2, 1)
    ]

    # 4a. Cleared easy_only static door on wall tile: stays walled at difficulty=1, opens at difficulty=0
    sroom_easy = {
        "width": 7,
        "height": 3,
        "map_name": "EasyWallTest",
        "wall_cells": base_walls,
        "water_cells": [],
        "doors": [
            {
                "event": "easy_wall_door",
                "pos": [2, 1],
                "check_item_id": 1,
                "check_item_value": 1,
                "cost_item": True,
                "easy_only": True,
            }
        ],
        "monsters": [],
        "items": [],
        "consumables": [{"event": "behind_atk", "type": "ATK", "value": 5, "pos": [4, 1]}],
        "teleports": [],
        "specials": [{"event": "in_bounds_sigil", "pos": [1, 1]}],
    }
    rroom_easy = ResidualRoomState(
        room_id="EasyWallTest",
        map_name="EasyWallTest",
        width=7,
        height=3,
        monsters=[],
        items=[],
        consumables=[{"event": "behind_atk", "type": "ATK", "value": 5, "pos": [4, 1]}],
        doors=[],
        teleports=[],
        traps_gears=[],
        specials=[{"event": "in_bounds_sigil", "pos": [1, 1]}],
        temp_events={},
        cleared_count=1,
    )
    lvl_easy = {"id": "SYN_EASY", "rooms": {"EasyWallTest": sroom_easy}}

    for diff, expect_open in ((1, False), (0, True)):
        snap_easy = replace(
            base_res_syn.snapshot,
            difficulty=diff,
            room_id="EasyWallTest",
            map_name="EasyWallTest",
            pos=(1, 1),
            cleared_events_by_room={"EasyWallTest": frozenset({"easy_wall_door"})},
        )
        res_easy = replace(
            base_res_syn,
            snapshot=snap_easy,
            level_id="SYN_EASY",
            level_file="SYN_EASY.json",
            rooms={"EasyWallTest": rroom_easy},
            current_room=rroom_easy,
        )
        env_easy = ResidualRouteEnv(res_easy, db, lvl_easy, max_room_hops=0)
        ra_free_easy, _, _, _ = env_easy.reachable_frontier(0)
        vis_easy, fr_easy = _room_bfs_frontier(
            sroom_easy,
            rroom_easy,
            [(1, 1)],
            cleared_events=frozenset({"easy_wall_door"}),
            difficulty=diff,
        )
        # In-bounds special is still collected by _room_bfs_frontier
        assert any(sp.get("event") == "in_bounds_sigil" for sp in fr_easy["specials"])
        if expect_open:
            assert (2, 1) in env_easy.rooms["EasyWallTest"].cell_node
            assert (2, 1) in vis_easy
            assert len(ra_free_easy) == 1
            assert len(fr_easy["consumables"]) == 1
        else:
            assert (2, 1) not in env_easy.rooms["EasyWallTest"].cell_node
            assert (2, 1) not in vis_easy
            assert tuple(ra_free_easy) == ()
            assert fr_easy["consumables"] == []

    # 4b. Live allied unit sharing a tile with a cleared wall-tile door stays strictly blocked
    sroom_ally = {
        "width": 7,
        "height": 3,
        "map_name": "AllySharedWallTest",
        "wall_cells": base_walls,
        "water_cells": [],
        "doors": [
            {
                "event": "cleared_wall_door",
                "pos": [2, 1],
                "check_item_id": 1,
                "check_item_value": 1,
                "cost_item": True,
            }
        ],
        "monsters": [
            {
                "event": "ally_guard",
                "name": "皇家护卫",
                "pos": [2, 1],
                "skills": {"自卫反击": 1, "军团协同": 10},
            }
        ],
        "items": [],
        "consumables": [{"event": "behind_atk", "type": "ATK", "value": 5, "pos": [4, 1]}],
        "teleports": [],
        "specials": [],
    }
    rroom_ally = ResidualRoomState(
        room_id="AllySharedWallTest",
        map_name="AllySharedWallTest",
        width=7,
        height=3,
        monsters=[
            {
                "event": "ally_guard",
                "name": "皇家护卫",
                "pos": [2, 1],
                "skills": {"自卫反击": 1, "军团协同": 10},
            }
        ],
        items=[],
        consumables=[{"event": "behind_atk", "type": "ATK", "value": 5, "pos": [4, 1]}],
        doors=[],
        teleports=[],
        traps_gears=[],
        specials=[],
        temp_events={},
        cleared_count=1,
    )
    lvl_ally = {"id": "SYN_ALLY", "rooms": {"AllySharedWallTest": sroom_ally}}
    snap_ally = replace(
        base_res_syn.snapshot,
        difficulty=1,
        room_id="AllySharedWallTest",
        map_name="AllySharedWallTest",
        pos=(1, 1),
        cleared_events_by_room={"AllySharedWallTest": frozenset({"cleared_wall_door"})},
    )
    res_ally = replace(
        base_res_syn,
        snapshot=snap_ally,
        level_id="SYN_ALLY",
        level_file="SYN_ALLY.json",
        rooms={"AllySharedWallTest": rroom_ally},
        current_room=rroom_ally,
    )
    env_ally = ResidualRouteEnv(res_ally, db, lvl_ally, max_room_hops=0)
    ra_free_ally, ra_mons_ally, ra_doors_ally, _ = env_ally.reachable_frontier(0)
    assert (2, 1) not in env_ally.rooms["AllySharedWallTest"].cell_node
    assert tuple(ra_free_ally) == ()
    assert tuple(ra_mons_ally) == ()
    assert tuple(ra_doors_ally) == ()


def test_iteration8_oob_staging_monsters_and_aura_bounds_protection(
    db: ScarletDatabase,
) -> None:
    """BUG-I7-1: Out-of-bounds Godot staging/aura monsters & doors MUST NOT register as
    grid blockers or stretch active room bounding boxes into unpadded outer void margins,
    while off-map room-wide aura holders (`凡庸之恶`, `愤怒之火`, etc.) remain 100% active."""
    from scarlet.advisor import _room_bfs_frontier
    from scarlet.universal_rules import AWAKENING_TALENT_IDS, compute_room_combat_context

    by_id = {
        m["id"]: (m["file"], int(m.get("mission_id") or 0))
        for cat in ("challenge", "main", "side", "hub")
        for m in db.index["levels"][cat]
    }
    base_c1 = build_challenge_initial_snapshot(db, "C1_Relic")
    enemies_codex = db.get_codex("enemies").get("entries", {})

    # 1. M42_Hereyes Hereyes-05@(12, 0) with mastered Awakening & high stats:
    #    - 0 negative-coordinate / OOB battles in plan_live_routes (exact parity with advisor)
    #    - Off-map aura holder enemy12@(-3, 4) (`凡庸之恶`) STILL active in BOTH route_advisor & advisor
    m42_file, m42_mid = by_id["M42_Hereyes"]
    m42_lvl = db.load_level(m42_file)
    aw_id = str(next(iter(AWAKENING_TALENT_IDS)))
    high_stats = {
        **base_c1.stats,
        "level": 35,
        "hp": 100000,
        "max_hp": 100000,
        "atk": 20000,
        "def": 10000,
        "mdef": 5000,
        "spd": 800,
    }
    snap_h05 = replace(
        base_c1,
        mode="main",
        mission_id=m42_mid,
        room_id="Hereyes-05",
        map_name="Hereyes-05",
        pos=(12, 0),
        stats=high_stats,
        talents={aw_id: 2},
        equip={},
    )
    res_h05 = align_snapshot_to_database(snap_h05, db)
    bundle_h05 = plan_live_routes(res_h05, db, top_routes=3, horizon_steps=5, max_room_hops=0)
    rep_h05 = generate_tactical_advice(res_h05, db, top_k=5, max_room_hops=0, include_routes=False)
    for route in bundle_h05.routes:
        for step in route.steps:
            if step.pos is not None:
                assert step.pos[0] >= 0 and step.pos[1] >= 0, (
                    f"OOB battle leaked into route: {step.action_type} {step.label} @ {step.pos}"
                )
    assert len(bundle_h05.routes) == 0
    assert rep_h05.recommendations == []

    vis_h05, fr_h05 = _room_bfs_frontier(
        m42_lvl["rooms"]["Hereyes-05"], res_h05.rooms["Hereyes-05"], [(12, 0)], difficulty=1
    )
    env_h05 = ResidualRouteEnv(res_h05, db, m42_lvl, max_room_hops=0)
    _, ra_m_h05, ra_d_h05, _ = env_h05.reachable_frontier(0)
    assert fr_h05["monsters"] == []
    assert tuple(ra_m_h05) == ()
    assert {(d.get("event"), tuple(d.get("pos", ()))) for d in fr_h05["doors"]} == {
        (env_h05.events[e].raw.get("event"), env_h05.events[e].pos) for e in ra_d_h05
    } == {("red_door4", (12, 1))}
    assert all(0 <= p[0] < 25 and 0 <= p[1] < 15 for p in vis_h05)
    assert all(0 <= p[0] < 25 and 0 <= p[1] < 15 for p in env_h05.rooms["Hereyes-05"].cell_node)
    # Off-map aura holder Hereyes-05:enemy12@(-3, 4) (`凡庸之恶`) MUST stay active
    ctx_ra_h05 = env_h05.room_combat_context_obj("Hereyes-05", 0)
    ctx_adv_h05 = compute_room_combat_context(
        res_h05.rooms["Hereyes-05"], m42_lvl["rooms"]["Hereyes-05"], enemies_codex
    )
    assert ctx_ra_h05.map_has_mediocrity_evil is True
    assert ctx_adv_h05.map_has_mediocrity_evil is True

    # 2. M37_Trials6 Trials6-6R@(13, 0), M42_Hereyes Hereyes-boss0@(12, 0), Hereyes-boss4@(16, 0):
    #    Zero OOB (y < 0 or out-of-range) enemies on ResidualRouteEnv or advisor._room_bfs_frontier
    for lid, rid, pos, expect_mediocrity in (
        ("M37_Trials6", "Trials6-6R", (13, 0), True),
        ("M42_Hereyes", "Hereyes-boss0", (12, 0), True),
        ("M42_Hereyes", "Hereyes-boss4", (16, 0), False),
    ):
        lfile, mid = by_id[lid]
        lvl = db.load_level(lfile)
        sroom = lvl["rooms"][rid]
        w, h = int(sroom["width"]), int(sroom["height"])
        snap = replace(base_c1, mode="main", mission_id=mid, room_id=rid, map_name=rid, pos=pos)
        res = align_snapshot_to_database(snap, db)
        vis, fr = _room_bfs_frontier(sroom, res.rooms[rid], [pos], difficulty=1)
        env = ResidualRouteEnv(res, db, lvl, max_room_hops=0)
        _, ra_m, ra_d, _ = env.reachable_frontier(0)
        assert all(0 <= p[0] < w and 0 <= p[1] < h for p in vis)
        assert all(0 <= p[0] < w and 0 <= p[1] < h for p in env.rooms[rid].cell_node)
        for m in fr["monsters"]:
            mp = m.get("live_pos") or m.get("pos")
            assert 0 <= mp[0] < w and 0 <= mp[1] < h, f"OOB advisor monster {lid} {rid}: {m}"
        for eid in ra_m:
            ev = env.events[eid]
            assert 0 <= ev.pos[0] < w and 0 <= ev.pos[1] < h, (
                f"OOB route_advisor monster {lid} {rid}: {ev.raw.get('event')}@{ev.pos}"
            )
        for eid in ra_d:
            ev = env.events[eid]
            assert 0 <= ev.pos[0] < w and 0 <= ev.pos[1] < h
        assert env.room_combat_context_obj(rid, 0).map_has_mediocrity_evil is expect_mediocrity

    # 3. M41_Incinerate Incinerate-02@(12, 0), Incinerate-21@(19, 10), M42_Hereyes Hereyes-01@(12, 14):
    #    Zero OOB-induced void-wraparound leaks in BOTH advisor and route_advisor + exact parity
    m41_file, m41_mid = by_id["M41_Incinerate"]
    m41_lvl = db.load_level(m41_file)
    for lid, lvl, mid, rid, pos, expected_vis, forbidden_doors in (
        ("M41_Incinerate", m41_lvl, m41_mid, "Incinerate-02", (12, 0), 101, {"blue_door10", "yellow_door72"}),
        ("M41_Incinerate", m41_lvl, m41_mid, "Incinerate-21", (19, 10), 84, set()),
        ("M42_Hereyes", m42_lvl, m42_mid, "Hereyes-01", (12, 14), 20, set()),
    ):
        sroom = lvl["rooms"][rid]
        w, h = int(sroom["width"]), int(sroom["height"])
        snap = replace(base_c1, mode="main", mission_id=mid, room_id=rid, map_name=rid, pos=pos)
        res = align_snapshot_to_database(snap, db)
        vis, fr = _room_bfs_frontier(sroom, res.rooms[rid], [pos], difficulty=1)
        env = ResidualRouteEnv(res, db, lvl, max_room_hops=0)
        ra_f, ra_m, ra_d, _ = env.reachable_frontier(0)

        assert len(vis) == expected_vis, f"{lid} {rid}@{pos}: expected vis={expected_vis}, got {len(vis)}"
        adv_doors = {d.get("event") for d in fr["doors"]}
        ra_doors = {env.events[e].raw.get("event") for e in ra_d}
        adv_mons = {m.get("event") for m in fr["monsters"]}
        ra_mons = {env.events[e].raw.get("event") for e in ra_m}
        adv_free = (
            {(c.get("event"), tuple(c.get("pos", ()))) for c in fr["consumables"]}
            | {(i.get("event"), tuple(i.get("pos", ()))) for i in fr["items"]}
        )
        ra_free = {(env.events[e].raw.get("event"), env.events[e].pos) for e in ra_f}

        assert adv_doors == ra_doors
        assert adv_mons == ra_mons
        assert adv_free == ra_free
        assert not (adv_doors & forbidden_doors), f"Void-leaked doors in {lid} {rid}: {adv_doors & forbidden_doors}"
        assert all(0 <= p[0] < w and 0 <= p[1] < h for p in vis)
        assert all(0 <= p[0] < w and 0 <= p[1] < h for p in env.rooms[rid].cell_node)
        # Off-map aura holders on these rooms (`enemy1@(-1,-1)` / `enemy11@(-3,4)`) MUST remain active
        ctx_ra = env.room_combat_context_obj(rid, 0)
        ctx_adv = compute_room_combat_context(res.rooms[rid], sroom, enemies_codex)
        assert ctx_ra.map_has_mediocrity_evil is True
        assert ctx_adv.map_has_mediocrity_evil is True
        if lid == "M41_Incinerate":
            assert ctx_ra.aura_atk_bonus > 0.0
            assert ctx_adv.aura_atk_bonus > 0.0


def test_standalone_raw_room_step2_teleport_bfs_temple_boss_01_and_one_way_exit_guard(
    db: ScarletDatabase,
) -> None:
    """Step-2 0-1 BFS teleport fallback orients deep doors in standalone raw room dicts
    (e.g. C2_Temple Temple_Boss_01:yellow_door20/19) while preserving OneWayExitTP/Seed safety."""
    c2 = db.load_level("levels/challenge/C2_Temple.json")
    raw_boss = dict(c2["rooms"]["Temple_Boss_01"])
    raw_boss["room_id"] = "Temple_Boss_01"
    raw_boss["map_id"] = "C2_Temple"

    c20_raw = classify_door("yellow_door20", raw_boss)
    c19_raw = classify_door("yellow_door19", raw_boss)
    c20_lvl = classify_door("Temple_Boss_01:yellow_door20", c2)
    c19_lvl = classify_door("Temple_Boss_01:yellow_door19", c2)

    assert c20_raw.kind == "ability_door"
    assert c20_raw.stat_gain_summary == {"ATK": 128}
    assert c20_raw.key_pocket_delta == {1: -2}
    assert c20_raw.kind == c20_lvl.kind

    assert c19_raw.kind == "ability_door"
    assert c19_raw.stat_gain_summary == {"DEF": 128}
    assert c19_raw.key_pocket_delta == {1: -2}
    assert c19_raw.kind == c19_lvl.kind

    # OneWayExitTP (single teleport directly inside Boss chamber, min_d == 0) remains mandatory_progression
    c_ow = classify_door(
        "d_exit",
        {
            "room_id": "OneWayExitTP",
            "grid": ["##########", "#a.D.....#", "####.....#", "####....T#", "##########"],
            "doors": [{"event": "d_exit", "pos": [3, 1], "check_item_id": 1, "check_item_value": 1, "cost_item": True}],
            "consumables": [{"type": "ATK", "value": 5, "pos": [1, 1]}],
            "monsters": [{"event": "m_boss", "name": "Boss", "pos": [6, 2], "exp": 50, "is_boss": True}],
            "teleports": [{"event": "exit_tp", "pos": [8, 3], "target_map": "NextRoom", "target_pos": [1, 1]}],
        },
    )
    assert c_ow.kind == "mandatory_progression"
    assert c_ow.guards_boss is True
    assert AbilityDoorDominanceTracker.is_prunable_classification(c_ow) is False


# ---------------------------------------------------------------------------
# 8. Strict Isolation Check (Zero scarlet <-> mota cross-imports)
# ---------------------------------------------------------------------------

def test_m2_files_have_zero_mota_imports() -> None:
    """Ensure scarlet/key_planner.py, route_advisor.py, and advisor.py never import `mota`."""
    root = Path(__file__).resolve().parent.parent
    for rel in ("scarlet/key_planner.py", "scarlet/route_advisor.py", "scarlet/advisor.py"):
        tree = ast.parse((root / rel).read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("mota"), f"Forbidden import {alias.name} in {rel}"
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert not mod.startswith("mota"), f"Forbidden from-import {mod} in {rel}"

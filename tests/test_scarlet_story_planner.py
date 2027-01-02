"""Unit and live HTTP integration tests for Milestone M3 Story Mode Planner (`scarlet/story_planner.py` & `scarlet/companion.py`)."""
from __future__ import annotations

import ast
from collections import Counter
import json
import math
from pathlib import Path
import socket
import threading
import time
import urllib.error
import urllib.request
from typing import Any

import pytest

from scarlet.companion import build_room_map_payload, make_scarlet_server
from scarlet.live_save import (
    DEFAULT_SCARLET_DB_DIR,
    LiveSaveSnapshot,
    ScarletDatabase,
    align_snapshot_to_database,
    build_challenge_initial_snapshot,
)
from scarlet.story_planner import (
    UNIQUE_EQUIP_CATEGORIES,
    StoryBuildPlan,
    StoryBuildPlanRequest,
    _EconomyGraph,
    plan_story_loadout_and_points,
)
from scarlet.universal_rules import (
    ABILITY_SEED_SPEC,
    AWAKENING_TALENT_IDS,
    find_unique_equip_conflicts,
    get_level_entry,
)


def _db() -> ScarletDatabase:
    if not (DEFAULT_SCARLET_DB_DIR / "index.json").is_file():
        pytest.skip("datasets/scarlet not present")
    return ScarletDatabase(DEFAULT_SCARLET_DB_DIR)


def _make_save_dict(
    *,
    level: int = 10,
    hp: int = 6000,
    max_hp: int = 6000,
    mp: int = 10,
    max_mp: int = 10,
    atk: int = 50,
    defense: int = 45,
    mdef: int = 120,
    spd: int = 25,
    gold: int = 5000,
    talent_point: int = 0,
    equip: dict[str, Any] | None = None,
    equip_pool: list[int] | None = None,
    talents: dict[str, int] | None = None,
    items: dict[str, int] | None = None,
    formulas: list[int] | None = None,
) -> dict[str, Any]:
    return {
        "time": 1234.0,
        "gameData": {
            "level": level,
            "hp": hp,
            "maxHp": max_hp,
            "mp": mp,
            "maxMp": max_mp,
            "atk": atk,
            "def": defense,
            "mdef": mdef,
            "spd": spd,
            "exp": 0,
            "gold": gold,
            "bloodPoint": 0,
            "hp_pool": 0,
            "talent_point": talent_point,
            "max_talent_point": talent_point,
            "equip": equip or {"weapon": None, "jewery_1": None, "jewery_2": None, "jewery_3": None, "jewery_4": None},
            "equip_pool": equip_pool or [],
            "talent": talents or {},
            "item": items or {},
            "formula": formulas or [],
            "skill": ["10002"],
            "gameVariables": {"challengeMode": False},
        },
        "playerData": {"Player": {"mapKey": "M06_Maincity", "position": "(5, 5)", "direction": 0}},
        "mapData": {},
    }


def _assert_budget_reconciled(plan: StoryBuildPlan) -> None:
    b = plan.gold_budget_breakdown
    assert b["available_budget"] == b["starting_gold"] + b["sell_proceeds"]
    assert b["total_spent"] == (
        b["equipment_gold_spent"] + b["ability_seeds_gold_spent"] + b["food_buffs_gold_spent"]
    )
    assert b["total_spent"] <= b["available_budget"]
    assert b["remaining_gold"] == b["available_budget"] - b["total_spent"]
    assert b["remaining_gold"] >= 0
    assert b["equipment_gold_spent"] == sum(s["gold_cost"] for s in plan.craft_or_reforge_steps)
    assert b["sell_proceeds"] == sum(
        s["refund"] for s in plan.craft_or_reforge_steps if s["action"] == "sell_with_loss"
    )
    assert b["sell_gold_lost"] == sum(
        s["gold_lost"] for s in plan.craft_or_reforge_steps if s["action"] == "sell_with_loss"
    )
    assert b["ability_seeds_gold_spent"] == sum(p["total_cost"] for p in plan.ability_seed_purchases)
    assert b["food_buffs_gold_spent"] == sum(f["gold_cost"] for f in plan.food_buffs)
    # JSON round-trip check
    d = plan.to_dict()
    encoded = json.dumps(d, ensure_ascii=False)
    decoded = json.loads(encoded)
    assert decoded["target_map_id"] == plan.target_map_id


def _assert_valid_loadout(plan: StoryBuildPlan, db: ScarletDatabase) -> None:
    equips = db.get_codex("equips")["entries"]
    assert len(plan.recommended_accessories) <= 4
    ids: list[int] = []
    if plan.recommended_weapon:
        wid = int(plan.recommended_weapon["equip_id"])
        assert equips[str(wid)]["equipType"] == 10
        assert equips[str(wid)]["equipName"] not in ("作废", "废弃")
        assert not (set(equips[str(wid)].get("equipLabel") or ()) & {8, 10, 999})
        ids.append(wid)
    for acc in plan.recommended_accessories:
        aid = int(acc["equip_id"])
        assert aid != 137, "Cheat accessory 137 镜之恩宠 must never be recommended"
        assert equips[str(aid)]["equipType"] == 11
        assert equips[str(aid)]["equipName"] not in ("作废", "废弃")
        assert not (set(equips[str(aid)].get("equipLabel") or ()) & {8, 10, 999})
        ids.append(aid)
    assert find_unique_equip_conflicts(ids, db) == {}


def _verify_talent_allocations_legal(
    initial_talents: dict[int, int],
    available_tp: int,
    allocs: list[dict[str, Any]],
    db: ScarletDatabase,
) -> dict[int, int]:
    codex = db.get_codex("talents")["entries"]
    cur = dict(initial_talents)
    spent = 0
    seen_ids: set[int] = set()

    def _branch_pts(bkey: tuple[int, int]) -> int:
        tot = 0
        for tid, lv in cur.items():
            if lv <= 0 or tid == 1:
                continue
            e = codex[str(tid)]
            if (int(e["talentFatherTree"]), int(e["talentSonTree"])) == bkey:
                t = int(e["talentLevel"])
                tot += t if lv == 1 else (3 * t)
        return tot

    aw_by_branch = {(1, 1): 11, (1, 2): 24, (1, 3): 37, (2, 1): 59, (2, 2): 72, (2, 3): 85}
    for step in allocs:
        tid = int(step["talent_id"])
        assert tid != 1, "Placeholder talent ID=1 must never be allocated"
        assert tid not in seen_ids, f"Duplicate talent allocation entry for ID={tid}"
        seen_ids.add(tid)
        e = codex[str(tid)]
        bkey = (int(e["talentFatherTree"]), int(e["talentSonTree"]))
        tier = int(e["talentLevel"])
        from_lv = int(step["from_level"])
        to_lv = int(step["to_level"])
        assert cur.get(tid, 0) == from_lv
        assert 0 <= from_lv < to_lv <= 2
        expected_cost = sum(tier if lv == 0 else (2 * tier) for lv in range(from_lv, to_lv))
        assert int(step["point_cost"]) == expected_cost
        assert _branch_pts(bkey) >= int(e["talentTree"]), f"Talent {tid} violated talentTree threshold"
        if tier >= 6:
            assert cur.get(aw_by_branch[bkey], 0) >= 2, f"Tier {tier} talent {tid} requires Awakening 精通"
        # Check declared conflicts + global Awakening exclusion
        for grp in e.get("talentConflict") or ():
            for cid in (grp if isinstance(grp, list) else [grp]):
                assert cur.get(int(cid), 0) == 0, f"Talent {tid} conflicts with {cid}"
        if tid in AWAKENING_TALENT_IDS:
            for other_aw in AWAKENING_TALENT_IDS - {tid}:
                assert cur.get(other_aw, 0) == 0, f"Multiple Awakening talents allocated: {tid} & {other_aw}"
        cur[tid] = to_lv
        spent += expected_cost

    assert spent <= available_tp
    learned_aw = [tid for tid in AWAKENING_TALENT_IDS if cur.get(tid, 0) > 0]
    assert len(learned_aw) <= 1
    return cur


# ---------------------------------------------------------------------------
# 1. Unique Category Exclusion, Deprecated Filtering & Input Validation
# ---------------------------------------------------------------------------


def test_unique_equip_categories_reexport_and_all_six_exclusions() -> None:
    db = _db()
    assert UNIQUE_EQUIP_CATEGORIES == ("鞋类", "魔盾类", "挂坠类", "魔药类", "钥匙盒类", "传奇级别")

    # Give the hero conflicting items across ALL 6 unique categories simultaneously + cheat item 137 + deprecated 138
    owned_pool = [
        15, 23,           # 传奇级别 (two legendary weapons)
        137,              # 传奇级别 cheat accessory (must be excluded)
        138, 111,         # Deprecated equips (must be excluded)
        59, 69, 168,      # 鞋类 (3 boots)
        87, 89, 120,      # 魔盾类 (3 shields)
        85, 119, 166,     # 挂坠类 (3 pendants)
        100, 101, 172,    # 魔药类 (3 potions)
        63, 75, 94,       # 钥匙盒类 (3 key boxes)
    ]
    state = {
        "level": 20,
        "atk": 450,
        "def": 420,
        "mdef": 1000,
        "spd": 200,
        "hp": 40000,
        "max_hp": 40000,
        "gold": 25000,
        "talent_point": 0,
        "talents": {"11": 2, "8": 2},
        "equip": {"weapon": "15", "jewelry_1": "69", "jewelry_2": "89", "jewelry_3": "85", "jewelry_4": "100"},
        "equip_pool": owned_pool,
    }
    plan = plan_story_loadout_and_points(state, "M34_Juggernaut", db)
    _assert_valid_loadout(plan, db)
    _assert_budget_reconciled(plan)


@pytest.mark.parametrize("bad_ratio", [-0.01, -1.0, 1.0, 1.5, float("nan"), float("inf"), True, False, "0.5"])
def test_invalid_sell_refund_ratio_rejected(bad_ratio: Any) -> None:
    db = _db()
    with pytest.raises(ValueError):
        plan_story_loadout_and_points({"gold": 1000}, "M08_Trials1", db, sell_refund_ratio=bad_ratio)


@pytest.mark.parametrize("bad_budget", [-1, -500, True, False, 12.5, "1000"])
def test_invalid_budget_gold_rejected(bad_budget: Any) -> None:
    db = _db()
    with pytest.raises(ValueError):
        plan_story_loadout_and_points({"gold": 1000}, "M08_Trials1", db, budget_gold=bad_budget)


@pytest.mark.parametrize("bad_map", ["", "   ", "NONEXISTENT_MAP_99", None, 123])
def test_unknown_target_map_id_rejected(bad_map: Any) -> None:
    db = _db()
    with pytest.raises(ValueError):
        plan_story_loadout_and_points({"gold": 1000}, bad_map, db)


# ---------------------------------------------------------------------------
# 2. Economy: upgrade_craft (0 loss), recast_reforge (0 gold), sell_with_loss
# ---------------------------------------------------------------------------


def test_recast_reforge_zero_gold_cycle_and_recast_then_upgrade() -> None:
    db = _db()
    econ = _EconomyGraph(db)

    # Direct F70 recast: 154 收割 -> 9 赤红怒号 (0 Gold, 0 loss)
    path_f70 = econ.find_recast_path(154, 9)
    assert path_f70 == [70]
    acq_recast = econ.plan_loadout_acquisition([9], Counter({154: 1}), Counter())
    assert acq_recast.feasible
    assert acq_recast.gold_cost == 0
    assert len(acq_recast.steps) == 1
    assert acq_recast.steps[0]["action"] == "recast_reforge"
    assert acq_recast.steps[0]["formula_ids"] == [70]
    assert acq_recast.steps[0]["gold_lost"] == 0

    # Recast-then-upgrade: own 154 收割 (4900G) + 66 硬质护符 (1000G) -> 10 血色新月 (17500G)
    # 100% additive: incremental cost == 17500 - 4900 - 1000 == 11600G, 0 loss!
    acq_chain = econ.plan_loadout_acquisition([10], Counter({154: 1, 66: 1}), Counter())
    assert acq_chain.feasible
    assert acq_chain.gold_cost == econ.equip_price(10) - econ.equip_price(154) - econ.equip_price(66)
    actions = [s["action"] for s in acq_chain.steps]
    assert actions == ["recast_reforge", "upgrade_craft"]
    assert all(s["gold_lost"] == 0 for s in acq_chain.steps)

    # Multi-quantity upgrade craft F40: 5x E2 腐朽树枝 -> E24 帝陨 (2400G)
    # If player owns 2x E2 (2 * 250 = 500G), incremental cost == 2400 - 500 == 1900G
    acq_f40 = econ.plan_loadout_acquisition([24], Counter({2: 2}), Counter())
    assert acq_f40.feasible
    assert acq_f40.gold_cost == 2400 - 2 * econ.equip_price(2)
    assert any(s["action"] == "upgrade_craft" and 40 in s["formula_ids"] for s in acq_f40.steps)

    # End-to-end planner with 0 Gold and owned 154 收割 MUST use 0-gold recast_reforge (not sell!)
    plan = plan_story_loadout_and_points(
        {
            "level": 13,
            "atk": 120,
            "def": 100,
            "mdef": 200,
            "spd": 45,
            "hp": 10000,
            "max_hp": 10000,
            "gold": 0,
            "equip": {"weapon": "154"},
            "equip_pool": [154],
            "talent_point": 0,
        },
        "M21_Clocktower",
        db,
    )
    _assert_valid_loadout(plan, db)
    _assert_budget_reconciled(plan)
    assert plan.gold_budget_breakdown["sell_gold_lost"] == 0
    assert any(s["action"] == "recast_reforge" and s["gold_cost"] == 0 for s in plan.craft_or_reforge_steps)


def test_upgrade_craft_preserves_100_percent_value() -> None:
    db = _db()
    econ = _EconomyGraph(db)
    # Own 5 制式铁剑 (300G) -> upgrade to 8 夜焰 (2400G) via F38 costs exactly 2100G, 0 loss
    acq = econ.plan_loadout_acquisition([8], Counter({5: 1}), Counter())
    assert acq.feasible
    assert acq.gold_cost == econ.equip_price(8) - econ.equip_price(5)
    assert acq.steps[0]["action"] == "upgrade_craft"
    assert acq.steps[0]["gold_lost"] == 0


def test_sell_with_loss_ratio_sensitivity_and_unsellable_legendaries() -> None:
    db = _db()
    # Player has 0 Gold, wears 10 血色新月 (17500G), and has an unused spare Tier-3a weapon 26 (17500G) in equip_pool.
    # Selling 26 yields floor(17500 * 0.50) = 8750G at ratio=0.50 vs floor(17500 * 0.70) = 12250G at ratio=0.70.
    base_state = {
        "level": 14,
        "atk": 130,
        "def": 110,
        "mdef": 240,
        "spd": 55,
        "hp": 11000,
        "max_hp": 11000,
        "gold": 0,
        "equip": {"weapon": "10"},
        "equip_pool": [10, 26],
        "talent_point": 0,
    }
    plan_50 = plan_story_loadout_and_points(base_state, "M21_Clocktower", db, sell_refund_ratio=0.50)
    plan_70 = plan_story_loadout_and_points(base_state, "M21_Clocktower", db, sell_refund_ratio=0.70)
    _assert_valid_loadout(plan_50, db)
    _assert_valid_loadout(plan_70, db)
    _assert_budget_reconciled(plan_50)
    _assert_budget_reconciled(plan_70)

    sell_50 = [s for s in plan_50.craft_or_reforge_steps if s["action"] == "sell_with_loss"]
    sell_70 = [s for s in plan_70.craft_or_reforge_steps if s["action"] == "sell_with_loss"]
    assert sell_50 and sell_70
    assert plan_50.gold_budget_breakdown["sell_proceeds"] == math.floor(17500 * 0.50)
    assert plan_50.gold_budget_breakdown["sell_gold_lost"] == 17500 - math.floor(17500 * 0.50)
    assert plan_70.gold_budget_breakdown["sell_proceeds"] == math.floor(17500 * 0.70)
    assert plan_70.gold_budget_breakdown["sell_gold_lost"] == 17500 - math.floor(17500 * 0.70)
    assert plan_70.gold_budget_breakdown["sell_proceeds"] > plan_50.gold_budget_breakdown["sell_proceeds"]
    assert plan_70.projected_hp_saved >= plan_50.projected_hp_saved
    assert any("折价" in w for w in plan_50.warnings)

    # Unsellable equipPrice == 0 legendaries (15, 23, 31, 38, 47, 55, 137) must NEVER be sold for profit
    leg_state = {
        "level": 13,
        "atk": 120,
        "def": 100,
        "mdef": 200,
        "spd": 45,
        "hp": 10000,
        "max_hp": 10000,
        "gold": 0,
        "equip": {"weapon": None},
        "equip_pool": [15, 23, 31, 38, 47, 55, 137],
        "talent_point": 0,
    }
    plan_leg = plan_story_loadout_and_points(leg_state, "M21_Clocktower", db, sell_refund_ratio=0.70)
    _assert_valid_loadout(plan_leg, db)
    _assert_budget_reconciled(plan_leg)
    assert plan_leg.gold_budget_breakdown["sell_proceeds"] == 0
    assert not any(s["action"] == "sell_with_loss" for s in plan_leg.craft_or_reforge_steps)


def test_no_double_counting_equipped_and_pool_items() -> None:
    db = _db()
    # Single owned weapon 10 appears in BOTH equip["weapon"] and equip_pool -> owned count MUST be 1, NOT 2!
    state = {
        "level": 13,
        "atk": 120,
        "def": 100,
        "mdef": 200,
        "spd": 45,
        "hp": 10000,
        "max_hp": 10000,
        "gold": 0,
        "equip": {"weapon": "10"},
        "equip_pool": [10],
        "talent_point": 0,
    }
    plan = plan_story_loadout_and_points(state, "M21_Clocktower", db, sell_refund_ratio=0.50)
    _assert_budget_reconciled(plan)
    # If weapon 10 is kept equipped, it cannot ALSO be sold!
    if plan.recommended_weapon.get("equip_id") == 10:
        assert not any(
            s["action"] == "sell_with_loss" and s["equip_id"] == 10 for s in plan.craft_or_reforge_steps
        )


# ---------------------------------------------------------------------------
# 3. Food Buff Filtering (`62`, `57`, `138` owned-only)
# ---------------------------------------------------------------------------


def test_food_buffs_exclude_invalid_items_and_gate_138_by_ownership() -> None:
    db = _db()
    base = {
        "level": 5,
        "atk": 16,
        "def": 16,
        "mdef": 45,
        "spd": 10,
        "hp": 3000,
        "max_hp": 3000,
        "gold": 4000,
        "talent_point": 0,
    }
    plan_unowned = plan_story_loadout_and_points(base, "M08_Trials1", db)
    food_ids_unowned = [f["item_id"] for f in plan_unowned.food_buffs]
    assert len(food_ids_unowned) == len(set(food_ids_unowned)), "Duplicate food items recommended"
    for forbidden in (57, 62, 84, 85, 86, 87, 88, 137, 138):
        assert forbidden not in food_ids_unowned

    # When 138 菠菜沙拉 is owned in items, it is allowed at 0 Gold (and still no 57/62)
    owned_138 = dict(base, items={"138": 1})
    plan_owned = plan_story_loadout_and_points(owned_138, "M08_Trials1", db)
    for f in plan_owned.food_buffs:
        assert f["item_id"] not in (57, 62, 137)
        if f["item_id"] == 138:
            assert f["gold_cost"] == 0 and f["owned"] is True


# ---------------------------------------------------------------------------
# 4. Talent Tree Prerequisites, Conflicts, Awakening Mutual Exclusion & 凡庸之恶
# ---------------------------------------------------------------------------


def test_mediocrity_evil_m43_awakening_mastery_feasible_and_infeasible() -> None:
    db = _db()

    # Feasible: 65 TP on M43_Bloodtower MUST reach a mastered Awakening (>= 2) legally
    plan_ok = plan_story_loadout_and_points(
        {"level": 22, "gold": 10000, "talent_point": 65},
        "M43_Bloodtower",
        db,
    )
    final_t = _verify_talent_allocations_legal({}, 65, plan_ok.talent_allocations, db)
    mastered_aw = [tid for tid in AWAKENING_TALENT_IDS if final_t.get(tid, 0) >= 2]
    assert len(mastered_aw) == 1
    assert plan_ok.projected_hp_saved > 0

    # Infeasible: 20 TP on M43_Bloodtower cannot reach 57 TP Awakening -> explicit 凡庸之恶 warning
    plan_low = plan_story_loadout_and_points(
        {"level": 22, "gold": 0, "talent_point": 20},
        "M43_Bloodtower",
        db,
    )
    _verify_talent_allocations_legal({}, 20, plan_low.talent_allocations, db)
    assert any("凡庸之恶" in w and "57" in w for w in plan_low.warnings)


def test_awakening_global_mutual_exclusion_including_59_and_85() -> None:
    db = _db()
    # Pre-learn Awakening 59 (协奏, whose codex talentConflict is empty!) at lv1, with 80 TP available.
    # Planner MUST NOT learn any other Awakening (11, 24, 37, 72, 85); it should master 59 instead.
    initial = {50: 2, 51: 2, 52: 2, 53: 2, 54: 2, 55: 2, 56: 2, 59: 1}
    plan = plan_story_loadout_and_points(
        {
            "level": 22,
            "gold": 0,
            "talent_point": 80,
            "talents": {str(k): v for k, v in initial.items()},
        },
        "M43_Bloodtower",
        db,
    )
    final_t = _verify_talent_allocations_legal(initial, 80, plan.talent_allocations, db)
    assert final_t.get(59) == 2
    for other_aw in AWAKENING_TALENT_IDS - {59}:
        assert final_t.get(other_aw, 0) == 0


def test_blood_clan_synergy_and_unactivated_warning() -> None:
    db = _db()
    # Equip Tier-3a 威压 label=9 weapon 10 (血色新月) with 0% sell refund & 18 TP -> keeps 10 and masters 8 (猩红之月)
    plan_with_tp = plan_story_loadout_and_points(
        {
            "level": 13,
            "atk": 120,
            "def": 100,
            "mdef": 200,
            "spd": 45,
            "hp": 10000,
            "max_hp": 10000,
            "gold": 0,
            "equip": {"weapon": "10", "jewery_1": "69", "jewery_2": "85"},
            "equip_pool": [10, 69, 85],
            "talent_point": 18,
        },
        "M21_Clocktower",
        db,
        sell_refund_ratio=0.0,
    )
    final_t = _verify_talent_allocations_legal({}, 18, plan_with_tp.talent_allocations, db)
    assert plan_with_tp.recommended_weapon["equip_id"] == 10
    assert final_t.get(8, 0) == 2

    # Equip recastable Tier-2b label=9 weapon 9 with 18 TP -> masters the recommended weapon's branch Tier-3 blood activator
    plan_t2b = plan_story_loadout_and_points(
        {
            "level": 13,
            "atk": 120,
            "def": 100,
            "mdef": 200,
            "spd": 45,
            "hp": 10000,
            "max_hp": 10000,
            "gold": 0,
            "equip": {"weapon": "9"},
            "equip_pool": [9],
            "talent_point": 18,
        },
        "M21_Clocktower",
        db,
    )
    final_t2 = _verify_talent_allocations_legal({}, 18, plan_t2b.talent_allocations, db)
    blood_by_wlabel = {0: 8, 4: 19, 1: 34, 6: 55, 3: 68, 5: 81}
    rec_labels = plan_t2b.recommended_weapon["labels"]
    expected_blood_tid = next(blood_by_wlabel[lb] for lb in rec_labels if lb in blood_by_wlabel)
    assert final_t2.get(expected_blood_tid, 0) == 2

    # Same 【血族】 weapon with 0 TP -> emits clear 【血族】 activation warning
    plan_no_tp = plan_story_loadout_and_points(
        {
            "level": 13,
            "atk": 120,
            "def": 100,
            "mdef": 200,
            "spd": 45,
            "hp": 10000,
            "max_hp": 10000,
            "gold": 0,
            "equip": {"weapon": "10"},
            "equip_pool": [10],
            "talent_point": 0,
        },
        "M21_Clocktower",
        db,
    )
    assert any("血族" in w for w in plan_no_tp.warnings)


# ---------------------------------------------------------------------------
# 5. Mirror World Ability Seeds (`74..83`) Strictly Capped by `levels.json`
# ---------------------------------------------------------------------------


def test_ability_seeds_zero_purchases_when_capped_and_no_extreme_clamping_waste() -> None:
    db = _db()
    lv10 = get_level_entry(10, db)
    assert lv10 is not None

    # Case A: All 5 base stats ALREADY at Lv10 cap -> ZERO seed purchases even with huge gold!
    capped_state = {
        "level": 10,
        "atk": int(lv10["atkmax"]),
        "def": int(lv10["defmax"]),
        "mdef": int(lv10["mdefmax"]),
        "spd": int(lv10["spdmax"]),
        "hp": int(lv10["maxhpmax"]),
        "max_hp": int(lv10["maxhpmax"]),
        "gold": 25000,
        "talent_point": 0,
    }
    plan_capped = plan_story_loadout_and_points(capped_state, "M21_Clocktower", db)
    assert plan_capped.ability_seed_purchases == []
    assert plan_capped.gold_budget_breakdown["ability_seeds_gold_spent"] == 0
    _assert_budget_reconciled(plan_capped)

    # Case B: Only ATK has headroom = 6 (< 10 = extreme delta for 79 力量之种·极), all other stats at cap.
    # Planner MUST NOT buy 79 (2500G wasted clamping); only basic 74 (500G) up to cap!
    partial_state = dict(capped_state, atk=int(lv10["atkmax"]) - 6, gold=15000, equip={"weapon": "10"}, equip_pool=[10])
    plan_partial = plan_story_loadout_and_points(partial_state, "M21_Clocktower", db)
    _assert_budget_reconciled(plan_partial)
    for sp in plan_partial.ability_seed_purchases:
        assert sp["stat"] == "atk"
        assert sp["item_id"] == 74, "Must not buy ·极 seed 79 when headroom (6) < 10!"
        assert sp["base_after"] <= int(lv10["atkmax"])
        assert sp["base_before"] < int(lv10["atkmax"])


# ---------------------------------------------------------------------------
# 6. Multi-Chapter Joint Gold Optimization & Input Normalization
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "map_id,gold,tp",
    [
        ("M08_Trials1", 3000, 6),
        ("M21_Clocktower", 20000, 30),
        ("M34_Juggernaut", 40000, 50),
        ("M43_Bloodtower", 60000, 65),
    ],
)
def test_story_chapters_joint_budget_and_combat_improvement(map_id: str, gold: int, tp: int) -> None:
    db = _db()
    plan = plan_story_loadout_and_points({"gold": gold, "talent_point": tp}, map_id, db)
    _assert_valid_loadout(plan, db)
    _assert_budget_reconciled(plan)
    _verify_talent_allocations_legal({}, tp, plan.talent_allocations, db)
    assert plan.projected_hp_saved > 0
    assert plan.recommended_weapon != {}


def test_input_normalization_snapshot_request_and_raw_save_dict() -> None:
    db = _db()
    raw = _make_save_dict(level=5, atk=14, defense=14, mdef=40, spd=9, hp=2800, max_hp=2800, gold=2500, talent_point=6)
    snap = LiveSaveSnapshot.from_save_dict(raw)
    req = StoryBuildPlanRequest(target_map_id="M08_Trials1", snapshot_or_state=snap, budget_gold=2500)

    p_snap = plan_story_loadout_and_points(snap, "M08_Trials1", db)
    p_raw = plan_story_loadout_and_points(raw, "M08_Trials1", db)
    p_req = plan_story_loadout_and_points(req, "M08_Trials1", db)
    p_none = plan_story_loadout_and_points(None, "M08_Trials1", db, budget_gold=2500)

    for p in (p_snap, p_raw, p_req, p_none):
        _assert_valid_loadout(p, db)
        _assert_budget_reconciled(p)
    assert p_snap.to_dict() == p_raw.to_dict() == p_req.to_dict()


# ---------------------------------------------------------------------------
# 7. Live HTTP Endpoints: GET / POST /api/scarlet/story_plan
# ---------------------------------------------------------------------------


def _http_get_json(url: str) -> tuple[int, dict[str, Any]]:
    try:
        with urllib.request.urlopen(url, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


def _http_post_json(url: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


def test_companion_http_story_plan_get_post_200_and_400() -> None:
    _db()
    server = make_scarlet_server(host="127.0.0.1", port=0, db_dir=DEFAULT_SCARLET_DB_DIR)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    required_keys = {
        "target_map_id",
        "sell_refund_ratio",
        "recommended_weapon",
        "recommended_accessories",
        "craft_or_reforge_steps",
        "food_buffs",
        "talent_allocations",
        "ability_seed_purchases",
        "gold_budget_breakdown",
        "projected_hp_saved",
        "warnings",
    }
    try:
        # GET 200
        code, body = _http_get_json(
            f"{base}/api/scarlet/story_plan?target_map_id=M08_Trials1&budget_gold=2500&sell_refund_ratio=0.5"
        )
        assert code == 200
        assert required_keys.issubset(body.keys())
        assert body["target_map_id"] == "M08_Trials1"
        assert body["gold_budget_breakdown"]["starting_gold"] == 2500

        # POST 200 with inline save_dict
        save_dict = _make_save_dict(level=5, atk=14, defense=14, mdef=40, spd=9, hp=2800, max_hp=2800, gold=3000, talent_point=6)
        code, body = _http_post_json(
            f"{base}/api/scarlet/story_plan",
            {"target_map_id": "M08_Trials1", "sell_refund_ratio": 0.60, "save_dict": save_dict},
        )
        assert code == 200
        assert required_keys.issubset(body.keys())
        assert body["sell_refund_ratio"] == pytest.approx(0.60)
        assert body["projected_hp_saved"] > 0

        # POST 200 with flat hero state
        code, body = _http_post_json(
            f"{base}/api/scarlet/story_plan",
            {"target_map_id": "M08_Trials1", "level": 4, "atk": 12, "def": 12, "mdef": 30, "spd": 7, "gold": 2000},
        )
        assert code == 200
        assert required_keys.issubset(body.keys())

        # GET 400 error cases
        for bad_q in (
            "target_map_id=M08_Trials1&sell_refund_ratio=1.0",
            "target_map_id=M08_Trials1&sell_refund_ratio=-0.1",
            "target_map_id=UNKNOWN_MAP_XYZ",
            "target_map_id=M08_Trials1&budget_gold=-50",
            "budget_gold=1000",  # missing target_map_id
        ):
            code, err = _http_get_json(f"{base}/api/scarlet/story_plan?{bad_q}")
            assert code == 400, f"Expected 400 for {bad_q}, got {code}: {err}"
            assert "error" in err

        # POST 400 error cases
        for bad_body in (
            {"target_map_id": "M08_Trials1", "sell_refund_ratio": 1.0},
            {"target_map_id": "M08_Trials1", "sell_refund_ratio": -0.2},
            {"target_map_id": "M08_Trials1", "sell_refund_ratio": True},
            {"target_map_id": "UNKNOWN_MAP_XYZ"},
            {"target_map_id": "M08_Trials1", "budget_gold": -100},
            {},
        ):
            code, err = _http_post_json(f"{base}/api/scarlet/story_plan", bad_body)
            assert code == 400, f"Expected 400 for {bad_body}, got {code}: {err}"
            assert "error" in err
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


# ---------------------------------------------------------------------------
# 8. Allied-Unit Filtering in `build_room_map_payload` (`C6_Juggernaut`)
# ---------------------------------------------------------------------------


def test_build_room_map_payload_filters_allied_units_c6_juggernaut() -> None:
    db = _db()
    snap_00 = build_challenge_initial_snapshot(db, "C6")
    res_00 = align_snapshot_to_database(snap_00, db)
    rm_00 = build_room_map_payload(res_00, db)
    assert rm_00 is not None
    assert rm_00["room_id"] == "Juggernaut-00"
    assert len(rm_00["monsters"]) == 0
    assert len(rm_00["allies"]) == 28

    # Move snapshot to Juggernaut-01 (6 hostile monsters + 7 allied units)
    from dataclasses import replace

    snap_01 = replace(snap_00, room_id="Juggernaut-01")
    res_01 = align_snapshot_to_database(snap_01, db)
    rm_01 = build_room_map_payload(res_01, db)
    assert rm_01 is not None
    assert rm_01["room_id"] == "Juggernaut-01"
    assert len(rm_01["monsters"]) == 6
    assert len(rm_01["allies"]) == 7


# ---------------------------------------------------------------------------
# 9. Iteration 2 Regression Tests (Fixes 1–9)
# ---------------------------------------------------------------------------


def test_noop_zero_projected_hp_saved_all_six_branches() -> None:
    db = _db()
    branch_cases = [
        ("威压", "10", {"8": 2}),
        ("复仇", "19", {"19": 2}),
        ("真红", "25", {"34": 2}),
        ("协奏", "42", {"52": 2}),
        ("充盈", "35", {"68": 2}),
        ("夜影", "51", {"82": 2}),
    ]
    for bname, wid, tals in branch_cases:
        plan = plan_story_loadout_and_points(
            {
                "level": 20,
                "atk": 450,
                "def": 420,
                "mdef": 1000,
                "spd": 200,
                "hp": 40000,
                "max_hp": 40000,
                "gold": 0,
                "talent_point": 0,
                "talents": tals,
                "equip": {"weapon": wid},
                "equip_pool": [int(wid)],
            },
            "M34_Juggernaut",
            db,
            sell_refund_ratio=0.0,
        )
        _assert_valid_loadout(plan, db)
        _assert_budget_reconciled(plan)
        assert plan.projected_hp_saved == 0, f"Zero-change plan for {bname} fabricated HP saved: {plan.projected_hp_saved}"


def test_m43_bloodtower_non_saturating_gear_differentiation() -> None:
    db = _db()

    # Case A: 10,000,000G + 70 TP on M43_Bloodtower -> genuine high-tier weapon + accessories (never bare-handed or E5)
    p_10m = plan_story_loadout_and_points({"level": 22, "gold": 10_000_000, "talent_point": 70}, "M43_Bloodtower", db)
    _assert_valid_loadout(p_10m, db)
    _assert_budget_reconciled(p_10m)
    assert p_10m.recommended_weapon != {}
    assert p_10m.recommended_weapon["equip_id"] != 5
    assert p_10m.recommended_weapon["equip_level"] >= 4
    assert len(p_10m.recommended_accessories) >= 3
    assert p_10m.gold_budget_breakdown["equipment_gold_spent"] >= 50_000

    # Case B: 60,000G + 65 TP -> genuine mid/high-tier gear investment (NOT bare 250G E5 with 0 accessories)
    p_60k = plan_story_loadout_and_points({"gold": 60000, "talent_point": 65}, "M43_Bloodtower", db)
    _assert_valid_loadout(p_60k, db)
    _assert_budget_reconciled(p_60k)
    assert p_60k.gold_budget_breakdown["equipment_gold_spent"] >= 20_000
    assert any(a["equip_level"] >= 3 for a in p_60k.recommended_accessories) or p_60k.recommended_weapon["equip_level"] >= 3

    # Case C: Lv24 hero differentiates high-tier weapon over Tier-1 E5 制式铁剑
    p_lv24 = plan_story_loadout_and_points(
        {
            "level": 24,
            "atk": 2200,
            "def": 1800,
            "mdef": 5000,
            "spd": 800,
            "hp": 120000,
            "max_hp": 120000,
            "gold": 60000,
            "talent_point": 65,
        },
        "M43_Bloodtower",
        db,
    )
    _assert_valid_loadout(p_lv24, db)
    _assert_budget_reconciled(p_lv24)
    assert p_lv24.recommended_weapon["equip_id"] != 5
    assert p_lv24.recommended_weapon["equip_level"] >= 3


def test_deprecated_invalid_unmastered_duplicate_and_conflicting_equips_sanitized() -> None:
    db = _db()

    # Deprecated equips in equip_pool (138, 139, 111, 136) must NEVER be sold for phantom gold
    p_dep = plan_story_loadout_and_points(
        {"level": 13, "gold": 0, "talent_point": 0, "equip": {"weapon": "9"}, "equip_pool": [9, 138, 139, 111, 136]},
        "M21_Clocktower",
        db,
        sell_refund_ratio=0.50,
    )
    _assert_valid_loadout(p_dep, db)
    _assert_budget_reconciled(p_dep)
    assert p_dep.gold_budget_breakdown["sell_proceeds"] == 0
    assert not any(s["action"] == "sell_with_loss" for s in p_dep.craft_or_reforge_steps)

    # Deprecated / cheat / wrong-type / non-codex / negative weapon slots are sanitized
    for bad_wid in ("138", "137", "69", "999999", "-5"):
        p_bad = plan_story_loadout_and_points(
            {"equip": {"weapon": bad_wid}, "equip_pool": [int(bad_wid)] if int(bad_wid) > 0 else [], "gold": 0},
            "M21_Clocktower",
            db,
        )
        _assert_valid_loadout(p_bad, db)
        _assert_budget_reconciled(p_bad)
        assert p_bad.recommended_weapon == {}
        assert p_bad.gold_budget_breakdown["sell_proceeds"] == 0

    # Wrong-type weapon placed in accessory slot is sanitized
    p_wrong_a = plan_story_loadout_and_points(
        {"equip": {"jewery_1": "10"}, "equip_pool": [10], "gold": 0}, "M21_Clocktower", db
    )
    _assert_valid_loadout(p_wrong_a, db)
    assert all(a["equip_id"] != 10 for a in p_wrong_a.recommended_accessories)

    # Unmastered legendary weapon 15 without mastered Awakening is sanitized with warning
    p_unm = plan_story_loadout_and_points(
        {"equip": {"weapon": "15"}, "equip_pool": [15], "gold": 0, "talent_point": 0},
        "M21_Clocktower",
        db,
    )
    _assert_valid_loadout(p_unm, db)
    assert p_unm.recommended_weapon == {}
    assert any("传奇" in w for w in p_unm.warnings)

    # Duplicate accessory [86, 86] is deduplicated cleanly
    p_dup = plan_story_loadout_and_points(
        {
            "equip": {"weapon": "10", "jewery_1": "86", "jewery_2": "86"},
            "equip_pool": [10, 86, 86],
            "gold": 0,
            "talent_point": 0,
        },
        "M34_Juggernaut",
        db,
        sell_refund_ratio=0.0,
    )
    _assert_valid_loadout(p_dup, db)
    assert [a["equip_id"] for a in p_dup.recommended_accessories] == [86]

    # Conflicting unique boots [59 麻布鞋, 69 轻灵便鞋] genuinely chooses the stronger boot 69
    p_conf = plan_story_loadout_and_points(
        {
            "level": 10,
            "atk": 50,
            "def": 50,
            "mdef": 100,
            "spd": 20,
            "hp": 5000,
            "max_hp": 5000,
            "gold": 0,
            "talent_point": 0,
            "equip": {"weapon": "10", "jewery_1": "59", "jewery_2": "69"},
            "equip_pool": [10, 59, 69],
        },
        "M21_Clocktower",
        db,
    )
    _assert_valid_loadout(p_conf, db)
    assert [a["equip_id"] for a in p_conf.recommended_accessories] == [69]


def test_exact_awakening_dp_partial_trees_and_guaranteed_mediocrity_warning() -> None:
    db = _db()

    # Partial tree with 41 pts + 16 TP -> cheapest step is +2 (43 pts) + 15 = 17 TP > 16 -> MUST warn with 17
    p_41_16 = plan_story_loadout_and_points(
        {"level": 22, "gold": 0, "talent_point": 16, "talents": {"2": 2, "5": 1, "7": 1, "8": 2, "9": 2, "10": 2}},
        "M43_Bloodtower",
        db,
    )
    _verify_talent_allocations_legal({2: 2, 5: 1, 7: 1, 8: 2, 9: 2, 10: 2}, 16, p_41_16.talent_allocations, db)
    assert any("凡庸之恶" in w and "17" in w for w in p_41_16.warnings)

    # Partial tree with 37 pts: greedy overshot by +2 (44 pts, 22 TP), exact DP finds +6 (43 pts, 21 TP)!
    init_37 = {2: 2, 3: 2, 5: 2, 4: 2, 7: 1, 6: 2, 9: 1}
    p_37_21 = plan_story_loadout_and_points(
        {"level": 22, "gold": 0, "talent_point": 21, "talents": {str(k): v for k, v in init_37.items()}},
        "M43_Bloodtower",
        db,
    )
    ft_21 = _verify_talent_allocations_legal(init_37, 21, p_37_21.talent_allocations, db)
    assert ft_21.get(11) == 2

    p_37_20 = plan_story_loadout_and_points(
        {"level": 22, "gold": 0, "talent_point": 20, "talents": {str(k): v for k, v in init_37.items()}},
        "M43_Bloodtower",
        db,
    )
    _verify_talent_allocations_legal(init_37, 20, p_37_20.talent_allocations, db)
    assert any("凡庸之恶" in w and "21" in w for w in p_37_20.warnings)

    # Sparse pre-existing Awakening Lv1 (branch_pts < 42) + 15 TP -> MUST warn across all 6 Awakenings
    for aw_id in sorted(AWAKENING_TALENT_IDS):
        p_sp = plan_story_loadout_and_points(
            {"level": 22, "gold": 0, "talent_point": 15, "talents": {str(aw_id): 1}},
            "M43_Bloodtower",
            db,
        )
        _verify_talent_allocations_legal({aw_id: 1}, 15, p_sp.talent_allocations, db)
        assert any("凡庸之恶" in w for w in p_sp.warnings)


def test_story_build_plan_request_sell_refund_ratio_and_strict_state_validation() -> None:
    db = _db()
    req = StoryBuildPlanRequest(target_map_id="M08_Trials1", snapshot_or_state={"gold": 1000}, sell_refund_ratio=0.70)
    plan = plan_story_loadout_and_points(req, "M08_Trials1", db)
    assert plan.sell_refund_ratio == pytest.approx(0.70)

    # Explicit kwarg override still takes precedence over request object
    plan_override = plan_story_loadout_and_points(req, "M08_Trials1", db, sell_refund_ratio=0.60)
    assert plan_override.sell_refund_ratio == pytest.approx(0.60)

    # Invalid sell_refund_ratio on StoryBuildPlanRequest raises ValueError
    for bad_r in (1.5, -0.1, float("nan"), True):
        bad_req = StoryBuildPlanRequest(target_map_id="M08_Trials1", snapshot_or_state={"gold": 1000}, sell_refund_ratio=bad_r)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            plan_story_loadout_and_points(bad_req, "M08_Trials1", db)

    # Strict validation on nested stats / bool / non-finite numbers
    with pytest.raises(ValueError):
        plan_story_loadout_and_points({"stats": "not_dict"}, "M08_Trials1", db)
    with pytest.raises(ValueError):
        plan_story_loadout_and_points({"level": True}, "M08_Trials1", db)
    with pytest.raises(ValueError):
        plan_story_loadout_and_points({"gold": float("inf")}, "M08_Trials1", db)

    # Nested stats.talentPoint is respected (not zeroed out)
    p_nested_tp = plan_story_loadout_and_points({"stats": {"level": 10, "talentPoint": 12}}, "M08_Trials1", db)
    assert len(p_nested_tp.talent_allocations) > 0


def test_ability_seed_effective_gain_isolated_from_food_buffs() -> None:
    db = _db()
    plan = plan_story_loadout_and_points(
        {
            "level": 18,
            "atk": 250,
            "def": 220,
            "mdef": 500,
            "spd": 100,
            "hp": 25000,
            "max_hp": 25000,
            "gold": 40000,
            "equip": {"weapon": "10"},
            "equip_pool": [10],
        },
        "M34_Juggernaut",
        db,
    )
    _assert_budget_reconciled(plan)
    assert plan.ability_seed_purchases, "Expected seed purchases with 40000G"
    for sp in plan.ability_seed_purchases:
        base_delta = sp["base_after"] - sp["base_before"]
        assert base_delta > 0
        # Pre-food equip+talent multiplier is bounded (< 3x); food flat/pct buffs must NOT contaminate effective_gain
        assert sp["effective_gain"] >= base_delta
        assert sp["effective_gain"] <= base_delta * 3, f"Food-contaminated effective_gain: {sp}"


def test_combat_evaluator_cache_key_isolates_poison_stacks() -> None:
    from scarlet.story_planner import (
        _CampaignCombatEvaluator,
        _extract_campaign_enemies,
        _normalize_input_state,
        _resolve_target_level,
    )
    from scarlet.universal_rules import compute_hero_effective_stats

    db = _db()
    _, meta, ldict = _resolve_target_level("M21_Clocktower", db)
    profiles, med, _ = _extract_campaign_enemies(ldict)
    ev = _CampaignCombatEvaluator(profiles, med)
    norm = _normalize_input_state(
        {"level": 14, "atk": 350, "def": 250, "mdef": 400, "spd": 80, "hp": 15000, "max_hp": 15000},
        meta,
        db,
        budget_gold=None,
    )
    h0 = compute_hero_effective_stats(norm.snapshot, db, poison_stacks=0)
    h5 = compute_hero_effective_stats(norm.snapshot, db, poison_stacks=5)
    loss_0 = ev.evaluate(h0).total_loss
    loss_5_cached_eval = ev.evaluate(h5).total_loss
    loss_5_fresh = _CampaignCombatEvaluator(profiles, med).evaluate(h5).total_loss
    assert loss_5_cached_eval == loss_5_fresh
    assert loss_5_cached_eval != loss_0


def test_batched_food_consistency_and_food71_weiya_interaction() -> None:
    from scarlet.story_planner import (
        _apply_food_buffs_to_hero,
        _apply_foods_with_branch_check,
        _apply_story_passive_modifiers,
        _normalize_input_state,
        _resolve_target_level,
    )
    from scarlet.universal_rules import compute_hero_effective_stats

    db = _db()
    _, meta, _ = _resolve_target_level("M21_Clocktower", db)
    eq_codex = db.get_codex("equips")["entries"]
    state = {
        "level": 14,
        "atk": 130,
        "def": 110,
        "mdef": 240,
        "spd": 55,
        "hp": 11000,
        "max_hp": 11000,
        "gold": 5000,
        "talent_point": 0,
        "talents": {"5": 2, "8": 2},
        "equip": {"weapon": "10", "jewery_1": "100"},
        "equip_pool": [10, 100],
        "items": {"71": 1},
    }
    norm = _normalize_input_state(state, meta, db, budget_gold=None)
    raw_w = compute_hero_effective_stats(norm.snapshot, db, active_branches={"威压"})
    h_weiya = _apply_story_passive_modifiers(raw_w, norm.talents, norm.snapshot.equip, eq_codex, (1, 1), False)
    raw_nw = compute_hero_effective_stats(norm.snapshot, db, active_branches=set())
    h_no_weiya = _apply_story_passive_modifiers(raw_nw, norm.talents, norm.snapshot.equip, eq_codex, (1, 1), False)
    assert h_weiya.atk > h_no_weiya.atk

    # Batched [71, 63] produces identical result regardless of order and suppresses 【威压】
    h_71_63, up_71_63 = _apply_foods_with_branch_check(h_weiya, [71, 63], hero_pre_food_no_weiya=h_no_weiya)
    h_63_71, up_63_71 = _apply_foods_with_branch_check(h_weiya, [63, 71], hero_pre_food_no_weiya=h_no_weiya)
    assert h_71_63 == h_63_71 and up_71_63 == up_63_71
    assert "威压" not in h_71_63.active_branches
    assert h_71_63.atk < _apply_food_buffs_to_hero(h_weiya, [71, 63])[0].atk

    # Batched [70, 67] is order-independent
    h_70_67, _ = _apply_foods_with_branch_check(h_weiya, [70, 67], hero_pre_food_no_weiya=h_no_weiya)
    h_67_70, _ = _apply_foods_with_branch_check(h_weiya, [67, 70], hero_pre_food_no_weiya=h_no_weiya)
    assert h_70_67 == h_67_70

    # End-to-end planner must NOT select owned 71 黑龙断魂散 when it breaks 【威压】 bonuses
    plan = plan_story_loadout_and_points(state, "M21_Clocktower", db)
    assert 71 not in [f["item_id"] for f in plan.food_buffs]


def test_companion_http_story_plan_adversarial_400_no_crash() -> None:
    _db()
    server = make_scarlet_server(host="127.0.0.1", port=0, db_dir=DEFAULT_SCARLET_DB_DIR)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    try:
        def _post_raw(raw_bytes: bytes) -> tuple[int, dict[str, Any]]:
            req = urllib.request.Request(
                f"{base}/api/scarlet/story_plan",
                data=raw_bytes,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as err:
                return err.code, json.loads(err.read().decode("utf-8"))

        bad_payloads = [
            b'{"target_map_id":"M08_Trials1","gold":Infinity}',
            b'{"target_map_id":"M08_Trials1","atk":NaN}',
            b'{"target_map_id":"M08_Trials1","level":true}',
            b'{"target_map_id":"M08_Trials1","sell_refund_ratio":null}',
            b'{"target_map_id":"M08_Trials1","save_dict":{}}',
            b'{"target_map_id":"M08_Trials1","save_dict":{"gameData":"not_a_dict"}}',
            b'{"target_map_id":"M08_Trials1","state":{"stats":"not_dict"}}',
            b"\xff\xfe\x00\x01",
        ]
        for raw in bad_payloads:
            code, err = _post_raw(raw)
            assert code == 400, f"Expected 400 for {raw!r}, got {code}: {err}"
            assert "error" in err

        # Confirm server remains healthy and serves valid 200 immediately after adversarial payloads
        code_ok, ok_body = _http_get_json(f"{base}/api/scarlet/story_plan?target_map_id=M08_Trials1&budget_gold=1000")
        assert code_ok == 200
        assert ok_body["target_map_id"] == "M08_Trials1"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


# ---------------------------------------------------------------------------
# 10. Iteration 3 Regression Tests (B1, B2, B3)
# ---------------------------------------------------------------------------


def test_b1_wrong_slot_and_duplicate_slot_equips_do_not_leak_phantom_owned_gold() -> None:
    db = _db()

    # Repro 1A: Accessory 108 in weapon slot with empty equip_pool -> ignored, 0 sell proceeds, 0 spent
    p_1a = plan_story_loadout_and_points(
        {"level": 10, "gold": 0, "equip": {"weapon": "108"}, "equip_pool": []},
        "M08_Trials1",
        db,
        sell_refund_ratio=0.50,
    )
    _assert_valid_loadout(p_1a, db)
    _assert_budget_reconciled(p_1a)
    assert any("108" in w and "已忽略" in w for w in p_1a.warnings)
    assert p_1a.gold_budget_breakdown["sell_proceeds"] == 0
    assert p_1a.gold_budget_breakdown["total_spent"] == 0
    assert p_1a.recommended_weapon == {}

    # Repro 1B: Weapon 12 placed in weapon + 4 illegal accessory slots -> at most 1 copy owned (<= 25000G, NEVER 125000G)
    p_1b = plan_story_loadout_and_points(
        {
            "level": 15,
            "gold": 0,
            "equip": {
                "weapon": "12",
                "jewery_1": "12",
                "jewery_2": "12",
                "jewery_3": "12",
                "jewery_4": "12",
            },
            "equip_pool": [],
        },
        "M34_Juggernaut",
        db,
        sell_refund_ratio=0.50,
    )
    _assert_valid_loadout(p_1b, db)
    _assert_budget_reconciled(p_1b)
    assert p_1b.gold_budget_breakdown["sell_proceeds"] <= 25000
    assert sum(1 for w in p_1b.warnings if "12" in w and "饰品槽" in w) == 4

    # Repro 1B variant: Weapon 12 placed ONLY in accessory slot -> NOT equipped and 0 sell proceeds
    p_1b_only_acc = plan_story_loadout_and_points(
        {"level": 15, "gold": 0, "equip": {"jewery_1": "12"}, "equip_pool": []},
        "M34_Juggernaut",
        db,
        sell_refund_ratio=0.50,
    )
    _assert_valid_loadout(p_1b_only_acc, db)
    _assert_budget_reconciled(p_1b_only_acc)
    assert p_1b_only_acc.recommended_weapon == {}
    assert all(a["equip_id"] != 12 for a in p_1b_only_acc.recommended_accessories)
    assert p_1b_only_acc.gold_budget_breakdown["sell_proceeds"] == 0
    assert any("12" in w and "已忽略" in w for w in p_1b_only_acc.warnings)

    # Repro 1C: Accessory 108 duplicated across all 4 accessory slots with equip_pool=[108] -> at most 1 copy owned
    p_1c = plan_story_loadout_and_points(
        {
            "level": 10,
            "gold": 0,
            "equip": {
                "jewery_1": "108",
                "jewery_2": "108",
                "jewery_3": "108",
                "jewery_4": "108",
            },
            "equip_pool": [108],
        },
        "M08_Trials1",
        db,
        sell_refund_ratio=0.50,
    )
    _assert_valid_loadout(p_1c, db)
    _assert_budget_reconciled(p_1c)
    assert p_1c.gold_budget_breakdown["sell_proceeds"] <= 10000
    if any(a["equip_id"] == 108 for a in p_1c.recommended_accessories):
        assert p_1c.gold_budget_breakdown["sell_proceeds"] == 0


def test_b2_http_oversized_content_length_and_empty_post_sell_refund_ratio() -> None:
    _db()
    server = make_scarlet_server(host="127.0.0.1", port=0, db_dir=DEFAULT_SCARLET_DB_DIR)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"

    def _raw_post_content_length(content_length_header: str, body: bytes = b"{}") -> tuple[int, dict[str, Any]]:
        req_bytes = (
            f"POST /api/scarlet/story_plan HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: {content_length_header}\r\n"
            f"Connection: close\r\n"
            f"\r\n"
        ).encode("ascii") + body
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            sock.sendall(req_bytes)
            chunks: list[bytes] = []
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                chunks.append(chunk)
        raw_resp = b"".join(chunks)
        assert raw_resp, f"Server dropped connection with empty response for Content-Length: {content_length_header}"
        head, _, payload = raw_resp.partition(b"\r\n\r\n")
        status_line = head.split(b"\r\n", 1)[0].decode("ascii")
        code = int(status_line.split()[1])
        return code, json.loads(payload.decode("utf-8"))

    try:
        # Huge Content-Length values (>= 2**63 OverflowError trigger + 100 MiB cap trigger)
        for huge_cl in ("9223372036854775808", "100000000000000000000", "104857600"):
            code, err = _raw_post_content_length(huge_cl)
            assert code == 400, f"Expected 400 for Content-Length={huge_cl}, got {code}: {err}"
            assert "error" in err

        # Explicit empty/whitespace string sell_refund_ratio in POST JSON body -> HTTP 400
        for empty_ratio in ("", "   "):
            code, err = _http_post_json(
                f"{base}/api/scarlet/story_plan",
                {"target_map_id": "M08_Trials1", "sell_refund_ratio": empty_ratio},
            )
            assert code == 400, f"Expected 400 for POST sell_refund_ratio={empty_ratio!r}, got {code}: {err}"
            assert "error" in err

        # GET empty sell_refund_ratio query param still defaults cleanly to 0.50 -> HTTP 200
        code_get, body_get = _http_get_json(
            f"{base}/api/scarlet/story_plan?target_map_id=M08_Trials1&sell_refund_ratio=&budget_gold=1000"
        )
        assert code_get == 200
        assert body_get["sell_refund_ratio"] == pytest.approx(0.50)

        # Confirm server remains completely healthy on subsequent valid POST
        code_ok, body_ok = _http_post_json(
            f"{base}/api/scarlet/story_plan",
            {"target_map_id": "M08_Trials1", "budget_gold": 1000},
        )
        assert code_ok == 200
        assert body_ok["target_map_id"] == "M08_Trials1"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_b3_strict_validation_and_o_unique_equip_pool_handling() -> None:
    from scarlet.story_planner import _normalize_input_state, _resolve_target_level

    db = _db()

    # Non-finite, bool, unparseable, or wrong-container equip_pool -> ValueError (never OverflowError or silent NaN)
    bad_states: list[dict[str, Any]] = [
        {"equip_pool": {"5": float("inf")}},
        {"equip_pool": {"5": float("-inf")}},
        {"equip_pool": {"5": float("nan")}},
        {"equip_pool": {"5": True}},
        {"equip_pool": {"5": "bad"}},
        {"equip_pool": [float("inf")]},
        {"equip_pool": [float("nan")]},
        {"equip_pool": [True]},
        {"equip_pool": ["bad"]},
        {"equip_pool": 123},
        {"equip_pool": "bad"},
        {"equip_pool": False},
        {"skills": 123},
        {"skills": "10002"},
        {"skills_ready": 123},
        {"skills_ready": {"10002": 1}},
        {"talents": "bad"},
        {"items": 123},
        {"equip": "bad"},
    ]
    for bad in bad_states:
        with pytest.raises(ValueError):
            plan_story_loadout_and_points(bad, "M08_Trials1", db)

    # StoryBuildPlanRequest strict validation: non-mapping talents/items, non-seq skills, bool difficulty=False/True
    bad_reqs = [
        StoryBuildPlanRequest(target_map_id="M08_Trials1", talents="bad"),  # type: ignore[arg-type]
        StoryBuildPlanRequest(target_map_id="M08_Trials1", items="bad"),  # type: ignore[arg-type]
        StoryBuildPlanRequest(target_map_id="M08_Trials1", skills=123),  # type: ignore[arg-type]
        StoryBuildPlanRequest(target_map_id="M08_Trials1", difficulty=False),  # type: ignore[arg-type]
        StoryBuildPlanRequest(target_map_id="M08_Trials1", difficulty=True),  # type: ignore[arg-type]
    ]
    for bad_req in bad_reqs:
        with pytest.raises(ValueError):
            plan_story_loadout_and_points(bad_req, "M08_Trials1", db)

    # Top-level alias precedence over nested stats (`talentPoint=30` beats `stats.talent_point=10`)
    _, meta, _ = _resolve_target_level("M08_Trials1", db)
    norm_prec = _normalize_input_state(
        {"talentPoint": 30, "stats": {"talent_point": 10}},
        meta,
        db,
        budget_gold=None,
    )
    assert norm_prec.available_tp == 30

    # O(unique equips) handling for huge equip_pool count (10_000_000) at both ratio=0.50 and ratio=0.01
    for ratio in (0.50, 0.01):
        t0 = time.perf_counter()
        plan_huge = plan_story_loadout_and_points(
            {"equip_pool": {"5": 10_000_000}},
            "M08_Trials1",
            db,
            sell_refund_ratio=ratio,
        )
        elapsed = time.perf_counter() - t0
        assert elapsed < 5.0, f"Huge equip_pool took too long ({elapsed:.2f}s) at ratio={ratio}"
        _assert_valid_loadout(plan_huge, db)
        _assert_budget_reconciled(plan_huge)
        assert len(plan_huge.craft_or_reforge_steps) < 100
        encoded = json.dumps(plan_huge.to_dict(), allow_nan=False, ensure_ascii=False)
        assert len(encoded) < 100_000


def test_unlocked_formulas_enforcement_and_talent_allocation_standard_keys() -> None:
    db = _db()

    # 1. Explicit unlocked formulas=[70, 71] MUST NOT traverse locked recast chain F72..F75 (154 -> 49)
    plan_f70 = plan_story_loadout_and_points(
        {
            "level": 9,
            "atk": 40,
            "def": 35,
            "mdef": 80,
            "spd": 18,
            "hp": 4500,
            "max_hp": 4500,
            "gold": 0,
            "talent_point": 0,
            "equip": {"weapon": "154", "jewery_1": "162"},
            "equip_pool": [154, 162],
            "talents": {"2": 2, "3": 2, "8": 2},
            "formulas": [70, 71],
        },
        "M15_WitchForest",
        db,
    )
    _assert_valid_loadout(plan_f70, db)
    assert plan_f70.recommended_weapon["equip_id"] == 9
    for st in plan_f70.craft_or_reforge_steps:
        for fid in st.get("formula_ids") or ():
            assert fid in (70, 71)

    # 2. Empty explicit formulas=[] forbids crafting locked gear so budget funds ability seeds
    plan_empty_f = plan_story_loadout_and_points(
        {
            "level": 9,
            "atk": 25,
            "def": 25,
            "mdef": 60,
            "spd": 12,
            "hp": 3000,
            "max_hp": 3000,
            "gold": 15000,
            "talent_point": 0,
            "formulas": [],
        },
        "M15_WitchForest",
        db,
    )
    _assert_valid_loadout(plan_empty_f, db)
    _assert_budget_reconciled(plan_empty_f)
    assert len(plan_empty_f.ability_seed_purchases) >= 1

    # 3. talent_allocations emits standard non-breaking fields (target_level, points_spent, mastered)
    plan_aw = plan_story_loadout_and_points(
        {
            "level": 22,
            "gold": 0,
            "talent_point": 25,
            "talents": {"2": 2, "3": 2, "4": 2, "5": 2, "6": 2, "7": 2, "8": 2, "9": 2, "10": 2},
        },
        "M43_Bloodtower",
        db,
    )
    assert plan_aw.talent_allocations
    for entry in plan_aw.talent_allocations:
        assert entry["target_level"] == entry["to_level"]
        assert entry["points_spent"] == entry["point_cost"]
        assert entry["mastered"] is (entry["to_level"] >= 2)
    aw_entries = [e for e in plan_aw.talent_allocations if e["talent_id"] in AWAKENING_TALENT_IDS]
    assert aw_entries and any(e["mastered"] is True and e["target_level"] >= 2 for e in aw_entries)


# ---------------------------------------------------------------------------
# 11. Strict `scarlet/` <-> `mota/` Zero Cross-Import AST Check
# ---------------------------------------------------------------------------


def test_scarlet_zero_mota_cross_imports_ast() -> None:
    scarlet_dir = Path(__file__).resolve().parent.parent / "scarlet"
    for py_file in sorted(scarlet_dir.glob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not (alias.name == "mota" or alias.name.startswith("mota.")), (
                        f"Forbidden cross-import of {alias.name} in {py_file.name}"
                    )
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert not (mod == "mota" or mod.startswith("mota.")), (
                    f"Forbidden cross-import from {mod} in {py_file.name}"
                )

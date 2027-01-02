"""Shared opaque-box fixtures and helpers for the Scarlet 4-tier E2E test suite.

All imports of parallel-milestone contract modules (`scarlet.key_planner`,
`scarlet.story_planner`, `scarlet.challenge_solver`, and newly added M1/M5
symbols) are performed lazily inside helpers/tests so pytest collection always
succeeds with zero errors. No mocks or silent skips are used.
"""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Mapping, Optional

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCARLET_DB_DIR = REPO_ROOT / "datasets" / "scarlet"
SYNTHETIC_SAVE_PASSPHRASE = "e2e-synthetic-test-pass"


@pytest.fixture(scope="session")
def scarlet_db():
    """Load the real unpacked Scarlet database from datasets/scarlet/."""
    from scarlet.live_save import DEFAULT_SCARLET_DB_DIR, ScarletDatabase

    assert (DEFAULT_SCARLET_DB_DIR / "index.json").is_file(), (
        f"Unpacked Scarlet database missing at {DEFAULT_SCARLET_DB_DIR}"
    )
    return ScarletDatabase(DEFAULT_SCARLET_DB_DIR)


def find_level_meta(db, map_id: str) -> tuple[str, dict[str, Any]]:
    """Locate (category, meta_entry) for a map_id in db.index['levels']."""
    levels_by_cat = db.index.get("levels", {})
    for category, entries in levels_by_cat.items():
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if entry.get("id") == map_id:
                return category, entry
    raise KeyError(f"Unknown map_id {map_id!r} in ScarletDatabase index")


def load_level_by_id(db, map_id: str) -> dict[str, Any]:
    """Load a full unpacked campaign JSON dict by its canonical map_id."""
    _, meta = find_level_meta(db, map_id)
    return db.load_level(meta["file"])


def iter_all_map_ids(db) -> list[str]:
    """Return every canonical map_id listed in db.index['levels']."""
    ids: list[str] = []
    for entries in db.index.get("levels", {}).values():
        if isinstance(entries, list):
            for entry in entries:
                if isinstance(entry, dict) and entry.get("id"):
                    ids.append(str(entry["id"]))
    return ids


def get_room_context(db, map_id: str, room_id: str) -> dict[str, Any]:
    """Return a copy of a real unpacked room dict augmented with map_id/room_id."""
    level_data = load_level_by_id(db, map_id)
    rooms = level_data.get("rooms", {})
    assert room_id in rooms, f"Room {room_id!r} not found in {map_id!r}"
    room = dict(rooms[room_id])
    room.setdefault("room_id", room_id)
    room.setdefault("map_id", map_id)
    return room


def make_save_dict(
    *,
    room_id: str = "Relic_00",
    pos: tuple[int, int] | str = (12, 13),
    challenge_mode: bool = True,
    mission_id: int = 5,
    difficulty: int = 1,
    level: int = 2,
    hp: int = 1100,
    max_hp: int = 1100,
    mp: int = 10,
    max_mp: int = 10,
    atk: int = 6,
    defense: int = 6,
    mdef: int = 3,
    spd: int = 5,
    exp: int = 84,
    gold: int = 182,
    blood_point: int = 3,
    hp_pool: int = 0,
    talent_point: int = 0,
    max_talent_point: int = 3,
    items: Optional[Mapping[str | int, int]] = None,
    equip: Optional[Mapping[str, Optional[str | int]]] = None,
    equip_pool: Optional[Mapping[str | int, int] | list[int]] = None,
    talents: Optional[Mapping[str | int, int]] = None,
    skills: Optional[list[str | int]] = None,
    skills_ready: Optional[list[str | int]] = None,
    formulas: Optional[list[int]] = None,
    map_data: Optional[dict[str, Any]] = None,
    map_name: Optional[str] = None,
    extra_game_variables: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Construct a realistic Godot 4 Scarlet save JSON dict."""
    if isinstance(pos, tuple):
        pos_val: Any = f"({pos[0]}, {pos[1]})"
    else:
        pos_val = pos

    item_dict: dict[str, int] = {"1": 0, "2": 0, "3": 0, "4": 0, "89": 1, "90": 1}
    if items is not None:
        item_dict = {str(k): int(v) for k, v in items.items()}

    equip_dict: dict[str, Optional[str]] = {
        "weapon": "2",
        "jewery_1": None,
        "jewery_2": None,
        "jewery_3": None,
        "jewery_4": None,
    }
    if equip is not None:
        equip_dict = {
            str(k): (None if v is None else str(v))
            for k, v in equip.items()
        }

    if equip_pool is None:
        pool_val: Any = {
            str(v): 1 for v in equip_dict.values() if v not in (None, "", "0")
        }
    elif isinstance(equip_pool, Mapping):
        pool_val = {str(k): int(v) for k, v in equip_pool.items()}
    else:
        pool_val = [int(x) for x in equip_pool]

    talent_dict = (
        {str(k): int(v) for k, v in talents.items()}
        if talents is not None
        else {"2": 2}
    )
    skill_list = [str(s) for s in (skills if skills is not None else ["10002"])]
    ready_list = [
        str(s) for s in (skills_ready if skills_ready is not None else skill_list)
    ]
    formula_list = [int(f) for f in (formulas if formulas is not None else [])]

    game_vars: dict[str, Any] = {
        "challengeMode": bool(challenge_mode),
        "SelectMissionId": int(mission_id),
        "mapName": map_name or room_id,
        "EnteredMaps": [room_id],
        "skills_battleReady": ready_list,
    }
    if extra_game_variables:
        game_vars.update(extra_game_variables)

    return {
        "saveCode": "e2e_synthetic_save",
        "time": 1750225500.0,
        "gameData": {
            "level": int(level),
            "hp": int(hp),
            "maxHp": int(max_hp),
            "mp": int(mp),
            "maxMp": int(max_mp),
            "atk": int(atk),
            "def": int(defense),
            "mdef": int(mdef),
            "spd": int(spd),
            "exp": int(exp),
            "gold": int(gold),
            "bloodPoint": int(blood_point),
            "hp_pool": int(hp_pool),
            "talent_point": int(talent_point),
            "max_talent_point": int(max_talent_point),
            "gameDifficulty": int(difficulty),
            "item": item_dict,
            "equip": equip_dict,
            "equip_pool": pool_val,
            "talent": talent_dict,
            "skill": skill_list,
            "formula": formula_list,
            "gameVariables": game_vars,
        },
        "playerData": {
            "Player": {
                "mapKey": room_id,
                "position": pos_val,
                "direction": 3,
            }
        },
        "mapData": map_data if map_data is not None else {},
    }


def make_snapshot(**kwargs):
    """Build a LiveSaveSnapshot from make_save_dict kwargs."""
    from scarlet.live_save import LiveSaveSnapshot

    source_path = kwargs.pop("source_path", "autoSave1.save")
    return LiveSaveSnapshot.from_save_dict(
        make_save_dict(**kwargs),
        source_path=source_path,
    )


def make_challenge_snapshot(
    db,
    map_id: str,
    *,
    override_room: Optional[str] = None,
    override_pos: Optional[tuple[int, int]] = None,
    override_items: Optional[Mapping[str | int, int]] = None,
    override_exp: Optional[int] = None,
    override_hp: Optional[int] = None,
    override_blood_point: Optional[int] = None,
):
    """Build a LiveSaveSnapshot matching the real initial_state of C1..C6."""
    level_data = load_level_by_id(db, map_id)
    init = level_data.get("initial_state", {})
    raw_items: dict[str, int] = {}
    for k, v in (init.get("items") or {}).items():
        raw_items[str(k)] = int(v.get("count", 1)) if isinstance(v, dict) else int(v)
    if override_items is not None:
        for k, v in override_items.items():
            raw_items[str(k)] = int(v)

    raw_equip: dict[str, Optional[str]] = {
        "weapon": None,
        "jewery_1": None,
        "jewery_2": None,
        "jewery_3": None,
        "jewery_4": None,
    }
    for slot, val in (init.get("equip") or {}).items():
        if isinstance(val, dict) and val.get("id") is not None:
            raw_equip[str(slot)] = str(val["id"])
        elif val not in (None, "", "0"):
            raw_equip[str(slot)] = str(val)

    raw_talents: dict[str, int] = {}
    init_talents = init.get("talents")
    if isinstance(init_talents, dict):
        for tk, tv in init_talents.items():
            if isinstance(tv, dict):
                raw_talents[str(tk)] = int(tv.get("level", 1))
            elif tv is not None:
                raw_talents[str(tk)] = int(tv)
    elif isinstance(init_talents, list):
        for t in init_talents:
            if isinstance(t, dict) and t.get("id") is not None:
                raw_talents[str(t["id"])] = int(t.get("level", 1))

    raw_skills = [
        str(s["id"]) if isinstance(s, dict) else str(s)
        for s in (init.get("skills") or [])
    ]

    start_pos_raw = (
        override_pos
        or init.get("start_pos")
        or level_data.get("start_pos")
        or (12, 13)
    )
    start_room = str(
        override_room
        or init.get("start_map")
        or level_data.get("start_map")
        or "Relic_00"
    )

    return make_snapshot(
        room_id=start_room,
        pos=(int(start_pos_raw[0]), int(start_pos_raw[1])),
        challenge_mode=True,
        mission_id=int(level_data.get("mission_id", 5)),
        difficulty=1,
        level=int(init.get("level", 2)),
        hp=int(override_hp if override_hp is not None else init.get("hp", 1100)),
        max_hp=int(init.get("max_hp", init.get("maxHp", 1100))),
        mp=int(init.get("mp", 10)),
        max_mp=int(init.get("max_mp", init.get("maxMp", 10))),
        atk=int(init.get("atk", 6)),
        defense=int(init.get("def", 6)),
        mdef=int(init.get("mdef", 3)),
        spd=int(init.get("spd", 5)),
        exp=int(override_exp if override_exp is not None else init.get("exp", 0)),
        gold=int(init.get("gold", 0)),
        blood_point=int(
            override_blood_point
            if override_blood_point is not None
            else init.get("blood_point", init.get("bloodPoint", 3))
        ),
        hp_pool=int(init.get("hp_pool", 0)),
        talent_point=int(init.get("talent_point", 0)),
        max_talent_point=int(init.get("max_talent_point", 0)),
        items=raw_items,
        equip=raw_equip,
        talents=raw_talents,
        skills=raw_skills,
        map_name=str(level_data.get("map_name") or start_room),
    )


def make_story_snapshot(
    db,
    map_id: str,
    *,
    level: Optional[int] = None,
    gold: int = 12000,
    talent_point: int = 12,
    max_talent_point: Optional[int] = None,
    weapon: str = "5",
    accessories: Optional[list[str]] = None,
    equip_pool: Optional[list[int]] = None,
    formulas: Optional[list[int]] = None,
    items: Optional[Mapping[str | int, int]] = None,
    talents: Optional[Mapping[str | int, int]] = None,
    hp_pool: int = 0,
    atk: Optional[int] = None,
    defense: Optional[int] = None,
    mdef: Optional[int] = None,
    spd: Optional[int] = None,
    max_hp: Optional[int] = None,
    hp: Optional[int] = None,
):
    """Build a realistic Story Mode LiveSaveSnapshot for a main/side campaign."""
    level_data = load_level_by_id(db, map_id)
    lv = int(level if level is not None else max(1, int(level_data.get("min_level", 3))))
    lvl_entry = db.get_codex("levels")["entries"][str(lv)]

    base_atk = int(atk if atk is not None else max(1, int(lvl_entry["atkmax"]) // 2))
    base_def = int(defense if defense is not None else max(1, int(lvl_entry["defmax"]) // 2))
    base_mdef = int(mdef if mdef is not None else max(1, int(lvl_entry["mdefmax"]) // 2))
    base_spd = int(spd if spd is not None else max(1, int(lvl_entry["spdmax"]) // 2))
    base_max_hp = int(
        max_hp if max_hp is not None else max(500, int(lvl_entry["maxhpmax"]) // 2)
    )
    cur_hp = int(hp if hp is not None else base_max_hp)

    acc = list(accessories or [])
    equip_dict: dict[str, Optional[str]] = {
        "weapon": str(weapon) if weapon else None,
        "jewery_1": str(acc[0]) if len(acc) > 0 else None,
        "jewery_2": str(acc[1]) if len(acc) > 1 else None,
        "jewery_3": str(acc[2]) if len(acc) > 2 else None,
        "jewery_4": str(acc[3]) if len(acc) > 3 else None,
    }
    pool = list(equip_pool) if equip_pool is not None else [
        int(v) for v in equip_dict.values() if v not in (None, "", "0")
    ]
    story_items: dict[str | int, int] = {
        "1": 2,
        "2": 1,
        "3": 0,
        "4": 0,
        "10": 1,
        "89": 1,
        "94": 1,
    }
    if items is not None:
        story_items = dict(items)

    start_pos = level_data.get("start_pos") or [12, 13]
    start_room = str(level_data.get("start_map") or next(iter(level_data["rooms"])))
    return make_snapshot(
        room_id=start_room,
        pos=(max(0, int(start_pos[0])), max(0, int(start_pos[1]))),
        challenge_mode=False,
        mission_id=int(level_data.get("mission_id", 8)),
        difficulty=1,
        level=lv,
        hp=cur_hp,
        max_hp=base_max_hp,
        mp=10,
        max_mp=10,
        atk=base_atk,
        defense=base_def,
        mdef=base_mdef,
        spd=base_spd,
        exp=0,
        gold=int(gold),
        blood_point=5,
        hp_pool=int(hp_pool),
        talent_point=int(talent_point),
        max_talent_point=int(
            max_talent_point if max_talent_point is not None else max(talent_point, 12)
        ),
        items=story_items,
        equip=equip_dict,
        equip_pool=pool,
        talents=talents if talents is not None else {},
        skills=["10002"],
        formulas=formulas if formulas is not None else [38, 45, 64, 71, 19],
        map_name=str(level_data.get("map_name") or start_room),
    )


def make_hero_from_snapshot(snap, db):
    """Build HeroEffectiveStats / HeroStats from a LiveSaveSnapshot."""
    from scarlet.universal_rules import compute_hero_effective_stats

    return compute_hero_effective_stats(snap, db)


def write_encrypted_save(
    target_path: Path,
    save_dict: dict[str, Any],
    passphrase: str = SYNTHETIC_SAVE_PASSPHRASE,
) -> Path:
    """Write a synthetic Godot GDEC encrypted .save file into tmp_path."""
    from scarlet.live_save import encode_godot_var_string, encrypt_godot_gdec

    raw_bytes = encode_godot_var_string(json.dumps(save_dict, ensure_ascii=False))
    encrypted = encrypt_godot_gdec(raw_bytes, passphrase=passphrase)
    target_path.write_bytes(encrypted)
    return target_path


def http_json_request(
    url: str,
    *,
    method: str = "GET",
    payload: Optional[Any] = None,
    raw_body: Optional[bytes] = None,
    timeout: float = 10.0,
) -> tuple[int, Any]:
    """Perform an HTTP request returning (status_code, decoded_json_or_text)."""
    headers: dict[str, str] = {}
    data: Optional[bytes] = None
    if raw_body is not None:
        data = raw_body
        headers["Content-Type"] = "application/json"
    elif payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
            try:
                return resp.status, json.loads(body)
            except json.JSONDecodeError:
                return resp.status, body
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(body)
        except json.JSONDecodeError:
            return exc.code, body


def extract_story_plan_dict(resp_json: dict[str, Any]) -> dict[str, Any]:
    """Extract StoryBuildPlan dict whether returned directly or in an envelope."""
    if isinstance(resp_json.get("story_plan"), dict):
        return resp_json["story_plan"]
    if isinstance(resp_json.get("plan"), dict):
        return resp_json["plan"]
    return resp_json


STORY_PLAN_REQUIRED_KEYS = (
    "recommended_weapon",
    "recommended_accessories",
    "craft_or_reforge_steps",
    "food_buffs",
    "talent_allocations",
    "ability_seed_purchases",
    "gold_budget_breakdown",
    "projected_hp_saved",
    "warnings",
)

AWAKENING_TALENT_IDS = frozenset({11, 24, 37, 59, 72, 85})

VALID_FOOD_BUFF_IDS = frozenset(
    {57, 59, 60, 61, 63, 64, 65, 66, 67, 68, 69, 70, 71, 72, 73, 137, 138}
)

SEED_STAT_DELTAS: dict[int, tuple[str, int]] = {
    74: ("atk", 2),
    75: ("def", 2),
    76: ("spd", 1),
    77: ("mdef", 6),
    78: ("max_hp", 200),
    79: ("atk", 10),
    80: ("def", 10),
    81: ("spd", 5),
    82: ("mdef", 30),
    83: ("max_hp", 1000),
}

_NON_SPEND_BREAKDOWN_KEYS = frozenset(
    {
        "budget_gold",
        "budget",
        "initial_gold",
        "starting_gold",
        "available_gold",
        "remaining_gold",
        "leftover_gold",
        "sell_refund",
        "sell_refund_gold",
        "refund_gold",
        "refund",
        "gold_refund",
        "gold_lost",
        "sell_loss",
        "sell_refund_ratio",
        "net_spent",
        "net_gold_spent",
        "projected_hp_saved",
    }
)


def extract_equip_id(
    entry: Optional[Mapping[str, Any]], *, default: Optional[int] = None
) -> int:
    """Extract an integer equipment ID regardless of field naming convention."""
    if isinstance(entry, Mapping):
        for key in (
            "id",
            "equip_id",
            "finished_product_id",
            "target_equip_id",
            "result_equip_id",
        ):
            if entry.get(key) is not None:
                return int(entry[key])
    if default is not None:
        return default
    raise AssertionError(f"Equipment entry missing id/equip_id key: {entry!r}")


def extract_talent_id(entry: Mapping[str, Any]) -> int:
    """Extract an integer talent ID from a talent allocation dict."""
    for key in ("id", "talent_id"):
        if entry.get(key) is not None:
            return int(entry[key])
    raise AssertionError(f"Talent entry missing id/talent_id key: {entry!r}")


def extract_talent_points(
    entry: Mapping[str, Any], *, default: Optional[int] = None
) -> int:
    """Extract points spent on a talent allocation entry."""
    for key in ("points_spent", "cost", "points", "spent"):
        if entry.get(key) is not None:
            return int(entry[key])
    if default is not None:
        return default
    raise AssertionError(f"Talent entry missing points_spent/cost key: {entry!r}")


def extract_item_id(entry: Mapping[str, Any]) -> int:
    """Extract an integer item ID from a seed purchase or food buff entry."""
    for key in ("item_id", "id"):
        if entry.get(key) is not None:
            return int(entry[key])
    raise AssertionError(f"Item entry missing item_id/id key: {entry!r}")


def extract_step_kind(step: Mapping[str, Any]) -> str:
    """Extract normalized step kind across kind/type/action/step_type conventions."""
    for key in ("kind", "type", "action", "step_type"):
        val = step.get(key)
        if val is not None:
            return str(val).strip().lower()
    return ""


def extract_step_gold_cost(step: Mapping[str, Any]) -> int:
    """Extract integer gold cost from a craft/reforge step."""
    for key in ("gold_cost", "cost", "total_cost", "gold"):
        if step.get(key) is not None:
            return int(step[key])
    return 0


def extract_budget_total_spent(
    plan: Any, items_codex: Optional[Mapping[str, Any]] = None
) -> tuple[int, int, int]:
    """Return (effective_spent, sell_refund, actual_list_spent).

    Cross-checks gold_budget_breakdown against actual craft/seed/food gold sums
    so under-reporting total_spent cannot mask a gold overspend.
    """
    bd = plan.gold_budget_breakdown
    assert isinstance(bd, Mapping), f"gold_budget_breakdown must be dict, got {type(bd)}"

    reported_spent: Optional[int] = None
    for total_key in ("total_spent", "total_gold_spent", "spent_gold", "gross_spent"):
        if bd.get(total_key) is not None:
            reported_spent = int(bd[total_key])
            break
    if reported_spent is None:
        reported_spent = sum(
            int(v)
            for k, v in bd.items()
            if isinstance(v, (int, float))
            and not isinstance(v, bool)
            and k not in _NON_SPEND_BREAKDOWN_KEYS
            and v > 0
        )

    sell_steps = [
        s for s in plan.craft_or_reforge_steps if extract_step_kind(s) == "sell_with_loss"
    ]
    step_refund_sum = sum(
        int(s.get("gold_refund", s.get("refund", s.get("refund_gold", 0))))
        for s in sell_steps
    )
    bd_refund = 0
    for rkey in ("sell_refund", "sell_refund_gold", "refund_gold", "gold_refund"):
        if bd.get(rkey) is not None:
            bd_refund = int(bd[rkey])
            break
    if not sell_steps:
        assert bd_refund == 0, (
            f"Non-zero sell_refund={bd_refund} reported with zero sell_with_loss steps"
        )
    if step_refund_sum > 0 and bd_refund > 0:
        assert bd_refund <= step_refund_sum, (
            f"gold_budget_breakdown sell_refund={bd_refund} exceeds sum of "
            f"sell_with_loss step refunds={step_refund_sum}"
        )
    sell_refund = max(0, bd_refund if bd_refund > 0 else step_refund_sum)

    craft_spent = sum(
        max(0, extract_step_gold_cost(s))
        for s in plan.craft_or_reforge_steps
        if extract_step_kind(s) != "sell_with_loss"
    )

    seed_spent = 0
    for p in plan.ability_seed_purchases:
        qty = int(p.get("count", p.get("quantity", 1)))
        if p.get("gold_cost") is not None or p.get("total_cost") is not None:
            seed_spent += int(p.get("gold_cost", p.get("total_cost", 0)))
        elif p.get("cost") is not None or p.get("price") is not None:
            seed_spent += int(p.get("cost", p.get("price", 0))) * qty
        else:
            sid = extract_item_id(p)
            unit = (
                int(items_codex[str(sid)]["itemPrice"])
                if items_codex and str(sid) in items_codex
                else (500 if sid <= 78 else 2500)
            )
            seed_spent += unit * qty

    food_spent = 0
    for fb in plan.food_buffs:
        qty = int(fb.get("count", fb.get("quantity", 1)))
        if fb.get("gold_cost") is not None or fb.get("total_cost") is not None:
            food_spent += int(fb.get("gold_cost", fb.get("total_cost", 0)))
        elif fb.get("cost") is not None or fb.get("price") is not None:
            food_spent += int(fb.get("cost", fb.get("price", 0))) * qty
        elif items_codex is not None:
            fid = str(extract_item_id(fb))
            if fid in items_codex:
                food_spent += int(items_codex[fid].get("itemPrice", 0)) * qty

    actual_spent = craft_spent + seed_spent + food_spent
    return max(reported_spent, actual_spent), sell_refund, actual_spent


def assert_awakening_mastered(talent_allocations: list[dict[str, Any]]) -> None:
    """Assert exactly 1 Awakening talent ID is allocated AND mastered (精通, Lv2 / >=10 pts).

    Uses zero passing defaults so missing level/points fields fail cleanly.
    """
    aw_entries = [
        a for a in talent_allocations if extract_talent_id(a) in AWAKENING_TALENT_IDS
    ]
    aw_ids = {extract_talent_id(a) for a in aw_entries}
    assert len(aw_ids) == 1, (
        f"Expected exactly 1 mastered Awakening talent for 凡庸之恶, got {aw_entries}"
    )
    max_level = max(
        (
            int(a[k])
            for a in aw_entries
            for k in ("target_level", "level", "rank", "stage", "state")
            if a.get(k) is not None
        ),
        default=0,
    )
    total_pts = sum(extract_talent_points(a, default=0) for a in aw_entries)
    explicit_mastered = any(
        bool(a.get("mastered"))
        or ("精通" in str(a.get("stage_name", a.get("tier_label", a.get("note", "")))))
        for a in aw_entries
    )
    assert max_level >= 2 or total_pts >= 10 or explicit_mastered, (
        f"Awakening talent {aw_ids} must reach mastery (精通, level>=2 or pts>=10), got {aw_entries}"
    )


def assert_seed_purchases_obey_level_caps(
    plan: Any,
    base_stats: Mapping[str, int],
    lvl_entry: Mapping[str, Any],
    *,
    require_non_empty: bool = False,
) -> None:
    """Verify every purchased ability seed is valid and zero seeds are bought at/above cap."""
    purchases = plan.ability_seed_purchases
    if require_non_empty:
        assert len(purchases) >= 1, (
            f"Expected at least 1 ability seed purchase for below-cap hero, got {purchases}"
        )

    caps = {
        "atk": int(lvl_entry["atkmax"]),
        "def": int(lvl_entry["defmax"]),
        "mdef": int(lvl_entry["mdefmax"]),
        "spd": int(lvl_entry["spdmax"]),
        "max_hp": int(lvl_entry["maxhpmax"]),
    }
    total_inc: dict[str, int] = {k: 0 for k in caps}
    min_seed_inc: dict[str, int] = {}

    for purchase in purchases:
        sid = extract_item_id(purchase)
        qty = int(purchase.get("count", purchase.get("quantity", 1)))
        assert sid in SEED_STAT_DELTAS, f"Unknown ability seed item_id={sid}: {purchase}"
        assert qty > 0, f"Seed purchase count must be > 0, got {purchase}"
        stat_key, inc = SEED_STAT_DELTAS[sid]
        total_inc[stat_key] += inc * qty
        if stat_key not in min_seed_inc or inc < min_seed_inc[stat_key]:
            min_seed_inc[stat_key] = inc

    for stat_key, inc_sum in total_inc.items():
        if inc_sum > 0:
            # Zero-wasted-seed cap invariant: removing the smallest purchased seed must
            # leave the stat strictly below cap (no completely wasted 0-gain seeds).
            assert int(base_stats[stat_key]) + inc_sum - min_seed_inc[stat_key] < caps[stat_key], (
                f"Over-capped seed purchases for {stat_key}: base={base_stats[stat_key]}, "
                f"inc={inc_sum}, min_seed={min_seed_inc[stat_key]}, cap={caps[stat_key]}"
            )


def is_combat_action_type(action_type: Any) -> bool:
    """Return True for any battle action type across advisor & route_advisor (incl. battle_q)."""
    at = str(action_type or "").strip().lower()
    return ("battle" in at) or (at in ("kill", "fight", "monster"))


def assert_no_illegal_bp_action(act: Mapping[str, Any]) -> None:
    """Assert a Challenge action does not illegally open a door with Blood Points."""
    assert not act.get("use_bp", False), f"Illegal use_bp=True in action: {act}"
    assert not act.get("uses_blood_point", False), (
        f"Illegal uses_blood_point=True in action: {act}"
    )
    assert int(act.get("bp_cost", 0)) == 0, f"Illegal non-zero bp_cost in action: {act}"
    kind = extract_step_kind(act)
    assert "bp_door" not in kind, f"Illegal bp_door action kind: {act}"
    is_door = (
        "door" in kind
        or "door" in str(act.get("target", "")).lower()
        or "door" in str(act.get("event", "")).lower()
    )
    if is_door:
        assert "blood_point" not in str(act).lower(), (
            f"Illegal blood_point reference in door action: {act}"
        )
        assert "血点" not in json.dumps(act, ensure_ascii=False), (
            f"Illegal 血点 reference in door action: {act}"
        )


def validate_compare_python_vs_rust_rows(
    rows: Any,
    expected_map_ids: list[str] | tuple[str, ...],
) -> None:
    """Validate compare_python_vs_rust output for both 1-row/map and 2-rows/map schemas."""
    expected_list = list(expected_map_ids)
    expected_set = set(expected_list)
    assert isinstance(rows, list), f"Expected list[dict], got {type(rows).__name__}"
    assert len(rows) in (len(expected_list), 2 * len(expected_list)), (
        f"Expected {len(expected_list)} (1/map) or {2 * len(expected_list)} "
        f"(1 per map+backend) rows, got {len(rows)}"
    )
    if not expected_list:
        return

    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        assert isinstance(row, dict), f"Comparison row must be dict, got {type(row).__name__}"
        mid = row.get("map_id")
        assert mid in expected_set, f"Unexpected map_id {mid!r} not in {expected_set}"
        grouped.setdefault(str(mid), []).append(row)

    assert set(grouped.keys()) == expected_set, (
        f"map_ids mismatch: got {set(grouped.keys())}, expected {expected_set}"
    )

    def _walk(obj: Any, counters: dict[str, int]) -> None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                kl = str(k).lower()
                if isinstance(v, bool) and any(
                    tok in kl for tok in ("replay", "valid", "parity")
                ):
                    assert v is True, (
                        f"Comparison boolean field {k!r} must be True, got {v!r}"
                    )
                    counters["bool_true"] += 1
                elif isinstance(v, (int, float)) and not isinstance(v, bool):
                    if kl == "remaining_hp" or kl.endswith("_remaining_hp"):
                        assert v > 0, (
                            f"Comparison field {k!r} must be > 0, got {v!r}"
                        )
                        counters["hp_checked"] += 1
                    elif kl == "elapsed_ms" or kl.endswith("_elapsed_ms"):
                        assert v >= 0, (
                            f"Comparison field {k!r} must be >= 0, got {v!r}"
                        )
                        counters["ms_checked"] += 1
                else:
                    _walk(v, counters)
        elif isinstance(obj, (list, tuple)):
            for item in obj:
                _walk(item, counters)

    for mid, map_rows in grouped.items():
        if len(map_rows) == 1:
            txt = json.dumps(map_rows[0], ensure_ascii=False).lower()
            assert "python" in txt and "rust" in txt, (
                f"Single row for {mid} must reference both 'python' and 'rust': {map_rows[0]}"
            )
        elif len(map_rows) == 2:
            backends = {str(r.get("backend", "")).lower() for r in map_rows}
            assert backends == {"python", "rust"}, (
                f"Per-backend rows for {mid} must cover {{'python', 'rust'}}, got {backends}"
            )
        else:
            raise AssertionError(f"Expected 1 or 2 rows for {mid}, got {len(map_rows)}")

        counters = {"bool_true": 0, "hp_checked": 0, "ms_checked": 0}
        _walk(map_rows, counters)
        assert counters["bool_true"] >= 1, (
            f"Comparison rows for {mid} must contain at least one True "
            f"replay/valid/parity boolean: {map_rows}"
        )


@pytest.fixture
def companion_server(tmp_path):
    """Spin up a live ThreadingHTTPServer companion on an ephemeral port."""
    from scarlet.companion import make_scarlet_server
    from scarlet.live_save import DEFAULT_SCARLET_DB_DIR

    server = make_scarlet_server(
        host="127.0.0.1",
        port=0,
        userdata_dir=tmp_path,
        save_passphrase=SYNTHETIC_SAVE_PASSPHRASE,
        db_dir=DEFAULT_SCARLET_DB_DIR,
    )
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield {
            "base_url": f"http://127.0.0.1:{port}",
            "port": port,
            "userdata_dir": tmp_path,
            "passphrase": SYNTHETIC_SAVE_PASSPHRASE,
            "server": server,
        }
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3.0)

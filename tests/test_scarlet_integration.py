"""Milestone M5 integration, backend parity, HTTP contract, documentation, and repo hygiene tests."""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from typing import Any, Optional

import pytest

import scarlet.rust_bridge as rust_bridge
from scarlet.advisor import format_advice_text, generate_tactical_advice
from scarlet.companion import make_scarlet_server
from scarlet.live_save import (
    DEFAULT_SCARLET_DB_DIR,
    LiveSaveSnapshot,
    ScarletDatabase,
    align_snapshot_to_database,
    encode_godot_var_string,
    encrypt_godot_gdec,
)
from scarlet.route_advisor import (
    ResidualRouteEnv,
    plan_live_routes,
    resolve_route_backend,
    verify_route_replay,
)
from scarlet.universal_rules import compute_hero_effective_stats

REPO_ROOT = Path(__file__).resolve().parents[1]


def _db() -> ScarletDatabase:
    if not (DEFAULT_SCARLET_DB_DIR / "index.json").is_file():
        pytest.skip("datasets/scarlet/index.json not present")
    return ScarletDatabase(DEFAULT_SCARLET_DB_DIR)


def _make_challenge_save_dict(
    db: ScarletDatabase,
    level_id: str,
    *,
    room_override: Optional[str] = None,
    pos_override: Optional[tuple[int, int]] = None,
    hp_override: Optional[int] = None,
    mp_override: Optional[int] = None,
) -> dict[str, Any]:
    meta = next(m for m in db.index["levels"]["challenge"] if m["id"] == level_id)
    level_data = db.load_level(meta["file"])
    init = level_data.get("initial_state") or {}
    rooms = level_data.get("rooms") or {}
    start_room = str(room_override or init.get("start_map") or next(iter(rooms)))
    start_pos = list(pos_override if pos_override is not None else (init.get("start_pos") or [1, 1]))

    max_hp = int(init.get("max_hp", 2000) or 2000)
    hp = int(hp_override if hp_override is not None else init.get("hp", max_hp))
    max_mp = int(init.get("max_mp", 10) or 10)
    mp = int(mp_override if mp_override is not None else init.get("mp", max_mp))

    raw_items = init.get("items") or init.get("item") or {}
    items = {
        str(k): int(v["count"]) if isinstance(v, dict) else int(v)
        for k, v in raw_items.items()
    }
    equips_raw = init.get("equip") or init.get("equips") or {}

    def _eq_id(v: Any) -> Optional[str]:
        if v is None:
            return None
        if isinstance(v, dict):
            return str(v.get("id")) if v.get("id") is not None else None
        return str(v) if str(v) else None

    equip_slots = {
        "weapon": _eq_id(equips_raw.get("weapon")),
        "jewery_1": _eq_id(equips_raw.get("jewery_1") or equips_raw.get("accessory1")),
        "jewery_2": _eq_id(equips_raw.get("jewery_2") or equips_raw.get("accessory2")),
        "jewery_3": _eq_id(equips_raw.get("jewery_3") or equips_raw.get("accessory3")),
        "jewery_4": _eq_id(equips_raw.get("jewery_4") or equips_raw.get("accessory4")),
    }
    talents = {
        str(k): int(v["level"]) if isinstance(v, dict) else int(v)
        for k, v in (init.get("talents") or init.get("talent") or {}).items()
    }
    skills = [
        str(s["id"]) if isinstance(s, dict) else str(s)
        for s in (init.get("skills") or init.get("skill") or ["10002"])
    ]
    return {
        "time": 1750225500.0,
        "gameData": {
            "level": int(init.get("level", 1) or 1),
            "hp": hp,
            "maxHp": max_hp,
            "mp": mp,
            "maxMp": max_mp,
            "atk": int(init.get("atk", 25) or 25),
            "def": int(init.get("def", 15) or 15),
            "mdef": int(init.get("mdef", 10) or 10),
            "spd": int(init.get("spd", 10) or 10),
            "exp": int(init.get("exp", 0) or 0),
            "gold": int(init.get("gold", 0) or 0),
            "bloodPoint": int(init.get("blood_point", init.get("bloodPoint", 2)) or 2),
            "hp_pool": int(init.get("hp_pool", 0) or 0),
            "talent_point": 0,
            "max_talent_point": 0,
            "gameDifficulty": 1,
            "item": items,
            "equip": equip_slots,
            "equip_pool": [],
            "formula": [],
            "talent": talents,
            "skill": skills,
            "gameVariables": {
                "challengeMode": True,
                "SelectMissionId": int(meta["mission_id"]),
                "mapName": rooms.get(start_room, {}).get("map_name", start_room),
                "EnteredMaps": [start_room],
                "skills_battleReady": skills,
            },
        },
        "playerData": {
            "Player": {
                "mapKey": start_room,
                "position": f"({start_pos[0]}, {start_pos[1]})",
                "direction": 3,
            }
        },
        "mapData": {},
    }


def _make_story_save_dict(
    *,
    room_id: str = "Trials1-0",
    map_name: str = "试炼之地I-0",
    pos: tuple[int, int] = (11, 3),
    mission_id: int = 8,
    hp: int = 1800,
    max_hp: int = 2000,
    gold: int = 2400,
    talent_point: int = 8,
    equip_pool: list[int] | None = None,
    formulas: list[int] | None = None,
    level: int = 8,
) -> dict[str, Any]:
    return {
        "time": 1750225500.0,
        "gameData": {
            "level": level,
            "hp": hp,
            "maxHp": max_hp,
            "mp": 8,
            "maxMp": 10,
            "atk": 45,
            "def": 35,
            "mdef": 25,
            "spd": 15,
            "exp": 0,
            "gold": gold,
            "bloodPoint": 3,
            "hp_pool": 0,
            "talent_point": talent_point,
            "max_talent_point": talent_point,
            "gameDifficulty": 1,
            "item": {"1": 2, "2": 1, "92": 1, "10": 1},
            "equip": {
                "weapon": "2",
                "jewery_1": None,
                "jewery_2": None,
                "jewery_3": None,
                "jewery_4": None,
            },
            "equip_pool": [2, 15] if equip_pool is None else list(equip_pool),
            "formula": [1, 2] if formulas is None else list(formulas),
            "talent": {},
            "skill": ["10002"],
            "gameVariables": {
                "challengeMode": False,
                "SelectMissionId": mission_id,
                "mapName": map_name,
                "EnteredMaps": [room_id],
                "skills_battleReady": ["10002"],
            },
        },
        "playerData": {
            "Player": {
                "mapKey": room_id,
                "position": f"({pos[0]}, {pos[1]})",
                "direction": 3,
            }
        },
        "mapData": {},
    }


def _http_json(
    url: str,
    *,
    method: str = "GET",
    body: Optional[dict[str, Any]] = None,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


def _write_encrypted_save(path: Path, raw_save: dict[str, Any], passphrase: str) -> None:
    payload = encode_godot_var_string(json.dumps(raw_save, ensure_ascii=False))
    path.write_bytes(encrypt_godot_gdec(payload, passphrase=passphrase))


# ---------------------------------------------------------------------------
# 1. Advisor <-> Story Planner Integration
# ---------------------------------------------------------------------------


def test_advisor_story_mode_auto_attaches_story_plan_and_preserves_invariants() -> None:
    db = _db()
    # Low HP (< 25%) to verify "低血线预警" stays at warnings[0]
    raw = _make_story_save_dict(room_id="Trials1-0", mission_id=8, hp=400, max_hp=2000)
    snap = LiveSaveSnapshot.from_save_dict(raw, source_path="story_m08.save")
    residual = align_snapshot_to_database(snap, db)

    report = generate_tactical_advice(residual, db, include_routes=False)
    assert report.story_plan is not None
    assert report.story_plan["target_map_id"] == "M08_Trials1"
    for key in (
        "recommended_weapon",
        "recommended_accessories",
        "craft_or_reforge_steps",
        "food_buffs",
        "talent_allocations",
        "ability_seed_purchases",
        "gold_budget_breakdown",
        "projected_hp_saved",
        "warnings",
    ):
        assert key in report.story_plan

    d = report.to_dict()
    json.dumps(d, ensure_ascii=False)
    assert d["story_plan"]["target_map_id"] == "M08_Trials1"
    assert d["warnings"] and d["warnings"][0].startswith("低血线预警")
    assert "doors" in d["what_if"]
    assert "key_exchange_policy" in d
    assert "key_economy" in d

    text = format_advice_text(report)
    assert "[剧情模式出装与能力点规划" in text


def test_advisor_story_mode_side_campaign_and_opt_out(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _db()
    raw = _make_story_save_dict(room_id="Relic_01", map_name="遗迹01", pos=(12, 11), mission_id=5)
    snap = LiveSaveSnapshot.from_save_dict(raw, source_path="story_m05.save")
    residual = align_snapshot_to_database(snap, db)
    assert residual.level_category == "side"
    assert residual.level_id == "M05_Relic"

    report_auto = generate_tactical_advice(residual, db, include_routes=False)
    assert report_auto.story_plan is not None
    assert report_auto.story_plan["target_map_id"] == "M05_Relic"

    import scarlet.story_planner as sp_mod

    called = 0
    orig = sp_mod.plan_story_loadout_and_points

    def _spy(*args: Any, **kwargs: Any) -> Any:
        nonlocal called
        called += 1
        return orig(*args, **kwargs)

    monkeypatch.setattr(sp_mod, "plan_story_loadout_and_points", _spy)
    report_off = generate_tactical_advice(residual, db, include_routes=False, include_story_plan=False)
    assert report_off.story_plan is None
    assert "story_plan" not in report_off.to_dict()
    assert called == 0


def test_advisor_challenge_mode_skips_story_plan_by_default_and_allows_force(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _db()
    raw = _make_challenge_save_dict(db, "C1_Relic")
    snap = LiveSaveSnapshot.from_save_dict(raw, source_path="c1.save")
    residual = align_snapshot_to_database(snap, db)

    import scarlet.story_planner as sp_mod

    called = 0
    orig = sp_mod.plan_story_loadout_and_points

    def _spy(*args: Any, **kwargs: Any) -> Any:
        nonlocal called
        called += 1
        return orig(*args, **kwargs)

    monkeypatch.setattr(sp_mod, "plan_story_loadout_and_points", _spy)
    report_auto = generate_tactical_advice(residual, db, include_routes=False)
    assert report_auto.story_plan is None
    assert "story_plan" not in report_auto.to_dict()
    assert called == 0

    report_forced = generate_tactical_advice(residual, db, include_routes=False, include_story_plan=True)
    assert report_forced.story_plan is not None
    assert report_forced.story_plan["target_map_id"] == "C1_Relic"
    assert called == 1


def test_advisor_hub_map_story_plan_behavior() -> None:
    db = _db()
    # Hub with selected Story mission_id=8 -> auto-attaches story_plan for M08_Trials1
    raw_selected = _make_story_save_dict(room_id="MaincityL1", map_name="主城", pos=(5, 5), mission_id=8)
    res_selected = align_snapshot_to_database(LiveSaveSnapshot.from_save_dict(raw_selected), db)
    assert res_selected.level_category == "hub"
    rep_sel = generate_tactical_advice(res_selected, db, include_routes=False)
    assert rep_sel.story_plan is not None
    assert rep_sel.story_plan["target_map_id"] == "M08_Trials1"

    # Hub with SelectMissionId=6 (hub itself) -> auto returns None, force returns M06_Maincity
    raw_hub_only = _make_story_save_dict(room_id="MaincityL1", map_name="主城", pos=(5, 5), mission_id=6)
    res_hub = align_snapshot_to_database(LiveSaveSnapshot.from_save_dict(raw_hub_only), db)
    rep_hub_auto = generate_tactical_advice(res_hub, db, include_routes=False)
    assert rep_hub_auto.story_plan is None
    rep_hub_forced = generate_tactical_advice(res_hub, db, include_routes=False, include_story_plan=True)
    assert rep_hub_forced.story_plan is not None
    assert rep_hub_forced.story_plan["target_map_id"] == "M06_Maincity"


def test_advisor_minimal_story_snapshot_and_validation() -> None:
    db = _db()
    raw_min = _make_story_save_dict(gold=0, talent_point=0, equip_pool=[], formulas=[])
    res_min = align_snapshot_to_database(LiveSaveSnapshot.from_save_dict(raw_min), db)
    rep_min = generate_tactical_advice(res_min, db, include_routes=False)
    assert rep_min.story_plan is not None
    assert rep_min.story_plan["gold_budget_breakdown"]["remaining_gold"] >= 0

    with pytest.raises(ValueError):
        generate_tactical_advice(res_min, db, include_routes=False, include_story_plan="bad")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        generate_tactical_advice(res_min, db, include_routes=False, story_sell_refund_ratio=1.0)
    with pytest.raises(ValueError):
        generate_tactical_advice(res_min, db, include_routes=False, story_budget_gold=-5)
    with pytest.raises(ValueError):
        generate_tactical_advice(res_min, db, include_routes=False, story_target_map_id="NONEXISTENT_MAP")
    with pytest.raises(ValueError):
        generate_tactical_advice(res_min, db, include_routes=False, route_backend="gpu")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 2. Route Advisor Selectable Python/Rust Backend
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_backend", [None, "", "Rust", "gpu", "invalid", 123, True, False])
def test_resolve_route_backend_rejects_invalid_values(bad_backend: Any) -> None:
    with pytest.raises(ValueError):
        resolve_route_backend(bad_backend)


def test_plan_live_routes_validation_and_disable_rust_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _db()
    raw = _make_challenge_save_dict(db, "C1_Relic")
    residual = align_snapshot_to_database(LiveSaveSnapshot.from_save_dict(raw), db)

    with pytest.raises(ValueError):
        plan_live_routes(residual, db, backend="invalid")  # type: ignore[arg-type]

    monkeypatch.setenv("SCARLET_DISABLE_RUST", "1")
    assert not rust_bridge.is_universal_rust_available()
    with pytest.raises(RuntimeError):
        plan_live_routes(residual, db, backend="rust")

    bundle = plan_live_routes(residual, db, top_routes=2, horizon_steps=4, backend="auto")
    assert bundle.backend == "python"
    assert bundle.to_dict()["backend"] == "python"
    assert bundle.search_stats["backend"] == "python"
    assert bundle.search_stats["rust_combat_calls"] == 0
    assert bundle.routes and all(r.replay_valid for r in bundle.routes)
    assert all(r.final_state["levels_gained"] == 0 for r in bundle.routes)


@pytest.mark.parametrize(
    ("level_id", "room_override", "pos_override"),
    [
        ("C1_Relic", None, None),
        ("C2_Temple", "Temple_01", (12, 14)),
        ("C6_Juggernaut", "Juggernaut-02", (8, 0)),
    ],
)
def test_plan_live_routes_python_vs_rust_parity_and_genuine_bridge_spy(
    level_id: str,
    room_override: Optional[str],
    pos_override: Optional[tuple[int, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not rust_bridge.is_universal_rust_available():
        pytest.skip("Universal Rust combat extension not available")

    db = _db()
    raw = _make_challenge_save_dict(db, level_id, room_override=room_override, pos_override=pos_override)
    residual = align_snapshot_to_database(LiveSaveSnapshot.from_save_dict(raw), db)

    spy_calls = 0
    orig_sim = rust_bridge.simulate_universal_combat_with_rust

    def _spy(payload: dict[str, Any]) -> dict[str, Any]:
        nonlocal spy_calls
        spy_calls += 1
        return orig_sim(payload)

    monkeypatch.setattr(rust_bridge, "simulate_universal_combat_with_rust", _spy)

    py_bundle = plan_live_routes(
        residual,
        db,
        top_routes=3,
        horizon_steps=4,
        beam_width=16,
        time_budget_ms=600.0,
        backend="python",
    )
    assert py_bundle.backend == "python"
    assert spy_calls == 0
    assert py_bundle.search_stats["rust_combat_calls"] == 0
    assert py_bundle.routes and all(r.replay_valid for r in py_bundle.routes)
    assert all(r.final_state["levels_gained"] == 0 for r in py_bundle.routes)

    rs_bundle = plan_live_routes(
        residual,
        db,
        top_routes=3,
        horizon_steps=4,
        beam_width=16,
        time_budget_ms=600.0,
        backend="rust",
    )
    assert rs_bundle.backend == "rust"
    assert rs_bundle.to_dict()["backend"] == "rust"
    assert rs_bundle.search_stats["backend"] == "rust"
    assert spy_calls >= 1
    assert rs_bundle.search_stats["rust_combat_calls"] >= 1
    assert rs_bundle.search_stats["rust_battles_simulated"] >= 1
    assert rs_bundle.routes and all(r.replay_valid for r in rs_bundle.routes)
    assert all(r.final_state["levels_gained"] == 0 for r in rs_bundle.routes)


def test_residual_env_rust_vs_python_exact_combat_parity_across_weiya_hp_boundary() -> None:
    if not rust_bridge.is_universal_rust_available():
        pytest.skip("Universal Rust combat extension not available")

    db = _db()
    cases: tuple[tuple[str, Optional[str], Optional[tuple[int, int]]], ...] = (
        ("C1_Relic", None, None),
        ("C2_Temple", "Temple_01", (12, 14)),
        ("C6_Juggernaut", "Juggernaut-02", (8, 0)),
    )
    for level_id, room_override, pos_override in cases:
        raw = _make_challenge_save_dict(db, level_id, room_override=room_override, pos_override=pos_override)
        snap = LiveSaveSnapshot.from_save_dict(raw)
        residual = align_snapshot_to_database(snap, db)
        level_data = db.load_level(residual.level_file or "")
        env_rs = ResidualRouteEnv(residual, db, level_data, max_room_hops=2, backend="rust")
        base_hero = compute_hero_effective_stats(snap, db)
        _, front_mons, _, _ = env_rs.reachable_frontier(0)
        assert front_mons

        # Evaluate every frontier monster across both HP regimes (weiya=False < 50% and weiya=True > 50%)
        low_hp = max(1, base_hero.max_hp // 3)
        high_hp = max(base_hero.max_hp, 2)
        for test_hp in (low_hp, high_hp):
            from dataclasses import replace

            hero_variant = replace(base_hero, hp=test_hp, mp=max(base_hero.mp, 6))
            for meid in front_mons:
                ev = env_rs.events[meid]
                rctx = env_rs.room_combat_context_obj(ev.room_id, 0)
                a_rs = env_rs.assess_monster(hero_variant, meid, rctx, evaluate_q_chip=True)
                a_py = env_rs.assess_monster(
                    hero_variant, meid, rctx, evaluate_q_chip=True, force_python_combat=True
                )
                assert a_rs == a_py, f"Mismatch on {level_id} monster {a_py.name} hp={test_hp}"


def test_plan_live_routes_subprocess_disable_rust_fallback() -> None:
    env = dict(os.environ)
    env["SCARLET_DISABLE_RUST"] = "1"
    env["PYTHONPATH"] = str(REPO_ROOT)
    code = "\n".join(
        [
            "from scarlet.live_save import ScarletDatabase, LiveSaveSnapshot, align_snapshot_to_database",
            "from scarlet.route_advisor import plan_live_routes, resolve_route_backend",
            "assert resolve_route_backend('auto') == 'python'",
            "try:",
            "    resolve_route_backend('rust')",
            "    raise AssertionError('expected RuntimeError')",
            "except RuntimeError:",
            "    pass",
            "db = ScarletDatabase()",
            "meta = next(m for m in db.index['levels']['challenge'] if m['id'] == 'C1_Relic')",
            "ld = db.load_level(meta['file'])",
            "init = ld['initial_state']",
            "spos = init['start_pos']",
            "raw = {",
            "    'time': 1750225500.0,",
            "    'gameData': {",
            "        'level': init['level'], 'hp': init['hp'], 'maxHp': init['max_hp'],",
            "        'mp': init['mp'], 'maxMp': init['max_mp'], 'atk': init['atk'],",
            "        'def': init['def'], 'mdef': init['mdef'], 'spd': init['spd'],",
            "        'exp': init['exp'], 'gold': init.get('gold', 0), 'bloodPoint': init.get('blood_point', 2),",
            "        'hp_pool': init.get('hp_pool', 0), 'gameDifficulty': 1,",
            "        'item': init.get('items', {}), 'equip': init.get('equips', {}),",
            "        'talent': init.get('talents', {}), 'skill': init.get('skills', ['10002']),",
            "        'gameVariables': {'challengeMode': True, 'SelectMissionId': meta['mission_id'], 'skills_battleReady': init.get('skills', ['10002'])},",
            "    },",
            "    'playerData': {'Player': {'mapKey': init['start_map'], 'position': f'({spos[0]}, {spos[1]})', 'direction': 3}},",
            "    'mapData': {},",
            "}",
            "res = align_snapshot_to_database(LiveSaveSnapshot.from_save_dict(raw), db)",
            "b = plan_live_routes(res, db, top_routes=2, horizon_steps=4, backend='auto')",
            "assert b.backend == 'python' and b.search_stats['rust_combat_calls'] == 0",
            "assert b.routes and all(r.replay_valid for r in b.routes)",
        ]
    )
    proc = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"


# ---------------------------------------------------------------------------
# 3. Companion Live HTTP Integration (/routes, /live_advice, /story_plan)
# ---------------------------------------------------------------------------


def test_companion_http_routes_live_advice_and_story_plan_integration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _db()
    pw = "m5_integration_test_pass"
    story_save = _make_story_save_dict(room_id="Trials1-0", mission_id=8, hp=1500, max_hp=2000)
    challenge_save = _make_challenge_save_dict(db, "C1_Relic")

    save_path = tmp_path / "autoSave1.save"
    _write_encrypted_save(save_path, story_save, pw)

    server = make_scarlet_server(
        host="127.0.0.1",
        port=0,
        userdata_dir=tmp_path,
        save_passphrase=pw,
        db_dir=DEFAULT_SCARLET_DB_DIR,
    )
    port = server.server_address[1]
    base = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # 1. GET /api/scarlet/routes with valid backends
        code, body_py = _http_json(f"{base}/api/scarlet/routes?backend=python&top_routes=2&horizon=4")
        assert code == 200
        assert body_py["backend"] == "python"
        assert body_py["route_plans"]["backend"] == "python"
        assert body_py["route_plans"]["search_stats"]["backend"] == "python"
        assert body_py["story_plan"] is not None

        if rust_bridge.is_universal_rust_available():
            code, body_rs = _http_json(f"{base}/api/scarlet/routes?backend=rust&top_routes=2&horizon=4")
            assert code == 200
            assert body_rs["backend"] == "rust"
            assert body_rs["route_plans"]["backend"] == "rust"
            assert body_rs["route_plans"]["search_stats"]["backend"] == "rust"

        code, body_auto = _http_json(f"{base}/api/scarlet/routes?backend=auto&top_routes=2&horizon=4")
        assert code == 200
        expected_auto = "rust" if rust_bridge.is_universal_rust_available() else "python"
        assert body_auto["backend"] == expected_auto

        # 2. Invalid and blank backend -> HTTP 400
        code, err_bad = _http_json(f"{base}/api/scarlet/routes?backend=invalid")
        assert code == 400 and "error" in err_bad
        code, err_blank = _http_json(f"{base}/api/scarlet/routes?backend=")
        assert code == 400 and "error" in err_blank

        # 3. GET /api/scarlet/live_advice Story Mode + cache isolation across include_story_plan
        code, adv_off = _http_json(f"{base}/api/scarlet/live_advice?include_story_plan=false&top_routes=2&horizon=3")
        assert code == 200
        assert adv_off["story_plan"] is None
        assert "story_plan" not in adv_off["advice"]

        code, adv_on = _http_json(f"{base}/api/scarlet/live_advice?include_story_plan=true&top_routes=2&horizon=3")
        assert code == 200
        assert adv_on["story_plan"] is not None
        assert adv_on["advice"]["story_plan"]["target_map_id"] == "M08_Trials1"

        # 4. POST /api/scarlet/routes & POST /api/scarlet/live_advice with Challenge save
        code, post_rt = _http_json(
            f"{base}/api/scarlet/routes",
            method="POST",
            body={"save_dict": challenge_save, "backend": "python", "top_routes": 2, "horizon_steps": 4},
        )
        assert code == 200
        assert post_rt["status"] == "OK"
        assert post_rt["backend"] == "python"
        assert post_rt["route_plans"]["backend"] == "python"
        assert post_rt["routes"] and all(r["replay_valid"] for r in post_rt["routes"])

        code, post_bad = _http_json(
            f"{base}/api/scarlet/routes",
            method="POST",
            body={"save_dict": challenge_save, "backend": "invalid"},
        )
        assert code == 400 and "error" in post_bad

        code, post_adv = _http_json(
            f"{base}/api/scarlet/live_advice",
            method="POST",
            body={"save_dict": challenge_save, "backend": "python", "top_routes": 2, "route_horizon": 3},
        )
        assert code == 200
        assert post_adv["backend"] == "python"
        assert post_adv["story_plan"] is None
        assert "story_plan" not in post_adv["advice"]

        # 5. GET/POST /api/scarlet/story_plan smoke check on the same server
        code, sp_get = _http_json(f"{base}/api/scarlet/story_plan?target_map_id=M08_Trials1")
        assert code == 200 and sp_get["target_map_id"] == "M08_Trials1"
        code, sp_post = _http_json(
            f"{base}/api/scarlet/story_plan",
            method="POST",
            body={"target_map_id": "M08_Trials1", "save_dict": story_save},
        )
        assert code == 200 and sp_post["target_map_id"] == "M08_Trials1"

        # 6. SCARLET_DISABLE_RUST=1 HTTP behavior (backend=rust -> 400, backend=auto -> 200 python)
        monkeypatch.setenv("SCARLET_DISABLE_RUST", "1")
        code, dis_rust = _http_json(f"{base}/api/scarlet/routes?backend=rust")
        assert code == 400 and "error" in dis_rust
        code, dis_auto = _http_json(f"{base}/api/scarlet/routes?backend=auto&top_routes=2&horizon=3")
        assert code == 200 and dis_auto["backend"] == "python"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_companion_routes_validates_backend_even_without_userdata() -> None:
    server = make_scarlet_server(
        host="127.0.0.1",
        port=0,
        userdata_dir=None,
        db_dir=DEFAULT_SCARLET_DB_DIR,
        use_user_config=False,
    )
    port = server.server_address[1]
    base = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        code, err = _http_json(f"{base}/api/scarlet/routes?backend=bad_backend")
        assert code == 400 and "error" in err
        code, err_blank = _http_json(f"{base}/api/scarlet/routes?backend=")
        assert code == 400 and "error" in err_blank
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_companion_http_rejects_malformed_save_dict_and_save_file_without_disconnect(
    tmp_path: Path,
) -> None:
    bad_save_dicts: list[Any] = [
        None,
        [],
        123,
        "bad",
        {},
        {"gameData": []},
        {"gameData": [1]},
        {"gameData": "bad"},
        {"gameData": {}, "playerData": [1]},
        {"gameData": {}, "playerData": {"Player": [1]}},
        {"gameData": {"gameVariables": [1]}},
        {"gameData": {}, "mapData": [1]},
        {"gameData": {"item": [1]}},
        {"gameData": {"equip": [1]}},
        {"gameData": {"talent": [1]}},
        {"gameData": {"hp": "not_an_int"}},
        {"gameData": {"skill": 123}},
    ]

    bad_file_player = tmp_path / "bad_player.save"
    bad_file_player.write_text(json.dumps({"gameData": {}, "playerData": [1]}), encoding="utf-8")
    bad_file_gd = tmp_path / "bad_gd_list.save"
    bad_file_gd.write_text(json.dumps({"gameData": [], "playerData": {}}), encoding="utf-8")

    server = make_scarlet_server(
        host="127.0.0.1",
        port=0,
        userdata_dir=None,
        db_dir=DEFAULT_SCARLET_DB_DIR,
        use_user_config=False,
    )
    port = server.server_address[1]
    base = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        for endpoint in ("/api/scarlet/routes", "/api/scarlet/live_advice"):
            for bad_sd in bad_save_dicts:
                code, err = _http_json(
                    f"{base}{endpoint}",
                    method="POST",
                    body={"save_dict": bad_sd},
                )
                assert code == 400, f"{endpoint} save_dict={bad_sd!r} returned {code}: {err}"
                assert "error" in err

            for bad_file in (bad_file_player, bad_file_gd):
                code, err = _http_json(
                    f"{base}{endpoint}",
                    method="POST",
                    body={"save_file": str(bad_file)},
                )
                assert code == 400, f"{endpoint} save_file={bad_file.name} returned {code}: {err}"
                assert "error" in err

        # Server remains completely healthy after all malformed payloads
        code_h, health = _http_json(f"{base}/health")
        assert code_h == 200 and health["ok"] is True
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)

    # Also verify live watcher directory with a malformed autoSave1.save returns clean 400 (no RemoteDisconnected)
    watch_dir = tmp_path / "watched_bad"
    watch_dir.mkdir()
    (watch_dir / "autoSave1.save").write_text(
        json.dumps({"gameData": {}, "playerData": [1]}),
        encoding="utf-8",
    )
    srv_watch = make_scarlet_server(
        host="127.0.0.1",
        port=0,
        userdata_dir=watch_dir,
        db_dir=DEFAULT_SCARLET_DB_DIR,
        use_user_config=False,
    )
    port_w = srv_watch.server_address[1]
    base_w = f"http://127.0.0.1:{port_w}"
    t_watch = threading.Thread(target=srv_watch.serve_forever, daemon=True)
    t_watch.start()
    try:
        for ep in ("/api/scarlet/live_advice", "/api/scarlet/routes"):
            code, err = _http_json(f"{base_w}{ep}")
            assert code == 400 and "error" in err
        code_h, health = _http_json(f"{base_w}/health")
        assert code_h == 200 and health["ok"] is True
    finally:
        srv_watch.shutdown()
        srv_watch.server_close()
        t_watch.join(timeout=3)


def test_companion_http_strict_get_query_param_validation(tmp_path: Path) -> None:
    bad_queries = [
        "horizon=abc",
        "horizon=",
        "horizon=0",
        "horizon=-5",
        "route_horizon=0",
        "route_horizon=-1",
        "route_horizon=4&horizon=abc",
        "top_routes=0",
        "top_routes=-1",
        "top_routes=abc",
        "top_routes=",
        "max_room_hops=-1",
        "max_room_hops=abc",
        "max_room_hops=",
        "top_k=0",
        "top_k=-2",
        "top_k=abc",
        "top_k=",
    ]

    # 1. Without userdata_dir (watcher is None): invalid query params MUST still return HTTP 400
    srv_none = make_scarlet_server(
        host="127.0.0.1",
        port=0,
        userdata_dir=None,
        db_dir=DEFAULT_SCARLET_DB_DIR,
        use_user_config=False,
    )
    base_none = f"http://127.0.0.1:{srv_none.server_address[1]}"
    t_none = threading.Thread(target=srv_none.serve_forever, daemon=True)
    t_none.start()
    try:
        for ep in ("/api/scarlet/routes", "/api/scarlet/live_advice", "/api/scarlet/advise"):
            for q in bad_queries:
                code, err = _http_json(f"{base_none}{ep}?{q}")
                assert code == 400, f"watcher=None {ep}?{q} returned {code}: {err}"
                assert "error" in err
        code_ok, ok_body = _http_json(f"{base_none}/api/scarlet/routes?top_k=1&max_room_hops=0&top_routes=1&horizon=1")
        assert code_ok == 200 and ok_body["status"] == "NO_USERDATA_CONFIGURED"
    finally:
        srv_none.shutdown()
        srv_none.server_close()
        t_none.join(timeout=3)

    # 2. With active watcher on a Story save: invalid query params return HTTP 400; valid boundary queries return 200
    pw = "m5_qs_strict_pass"
    story_save = _make_story_save_dict(room_id="Trials1-0", mission_id=8, hp=1600, max_hp=2000)
    _write_encrypted_save(tmp_path / "autoSave1.save", story_save, pw)
    srv_live = make_scarlet_server(
        host="127.0.0.1",
        port=0,
        userdata_dir=tmp_path,
        save_passphrase=pw,
        db_dir=DEFAULT_SCARLET_DB_DIR,
        use_user_config=False,
    )
    base_live = f"http://127.0.0.1:{srv_live.server_address[1]}"
    t_live = threading.Thread(target=srv_live.serve_forever, daemon=True)
    t_live.start()
    try:
        for ep in ("/api/scarlet/routes", "/api/scarlet/live_advice", "/api/scarlet/advise"):
            for q in bad_queries:
                code, err = _http_json(f"{base_live}{ep}?{q}")
                assert code == 400, f"watcher=active {ep}?{q} returned {code}: {err}"
                assert "error" in err
        code_ok, ok_body = _http_json(
            f"{base_live}/api/scarlet/routes?backend=python&top_k=1&max_room_hops=0&top_routes=1&route_horizon=2&horizon=4"
        )
        assert code_ok == 200 and ok_body["status"] == "OK"
        assert ok_body["route_plans"]["search_stats"]["horizon_steps"] == 2
    finally:
        srv_live.shutdown()
        srv_live.server_close()
        t_live.join(timeout=3)


def test_companion_http_post_live_advice_strict_param_validation() -> None:
    story_save = _make_story_save_dict(room_id="Trials1-0", mission_id=8, hp=1600, max_hp=2000)
    server = make_scarlet_server(
        host="127.0.0.1",
        port=0,
        userdata_dir=None,
        db_dir=DEFAULT_SCARLET_DB_DIR,
        use_user_config=False,
    )
    base = f"http://127.0.0.1:{server.server_address[1]}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        bad_overrides: list[dict[str, Any]] = [
            {"sell_refund_ratio": None},
            {"sell_refund_ratio": ""},
            {"sell_refund_ratio": "   "},
            {"sell_refund_ratio": True},
            {"sell_refund_ratio": False},
            {"sell_refund_ratio": "nan"},
            {"sell_refund_ratio": "inf"},
            {"sell_refund_ratio": -0.01},
            {"sell_refund_ratio": 1.0},
            {"sell_refund_ratio": 1.5},
            {"sell_refund_ratio": "abc"},
            {"story_target_map_id": ""},
            {"story_target_map_id": "   "},
            {"story_target_map_id": 123},
            {"story_target_map_id": True},
            {"story_target_map_id": []},
            {"story_target_map_id": "NONEXISTENT_MAP"},
            {"top_k": 0},
            {"top_k": -1},
            {"top_k": True},
            {"top_k": "abc"},
            {"max_room_hops": -1},
            {"max_room_hops": False},
            {"max_room_hops": "abc"},
            {"top_routes": 0},
            {"top_routes": -1},
            {"top_routes": True},
            {"route_horizon": 0},
            {"horizon": -5},
            {"route_horizon": 3, "horizon": 0},
            {"horizon": True},
        ]
        for extra in bad_overrides:
            payload = {"save_dict": story_save, "backend": "python", **extra}
            code, err = _http_json(f"{base}/api/scarlet/live_advice", method="POST", body=payload)
            assert code == 400, f"POST /api/scarlet/live_advice with {extra!r} returned {code}: {err}"
            assert "error" in err

        # Explicit story_target_map_id: None is accepted cleanly (treated as unset)
        code_none, body_none = _http_json(
            f"{base}/api/scarlet/live_advice",
            method="POST",
            body={
                "save_dict": story_save,
                "backend": "python",
                "story_target_map_id": None,
                "sell_refund_ratio": 0.25,
                "top_k": 1,
                "max_room_hops": 0,
                "top_routes": 1,
                "route_horizon": 2,
            },
        )
        assert code_none == 200 and body_none["status"] == "OK"
        assert body_none["story_plan"] is not None
        assert body_none["story_plan"]["sell_refund_ratio"] == pytest.approx(0.25)

        code_h, health = _http_json(f"{base}/health")
        assert code_h == 200 and health["ok"] is True
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)



# ---------------------------------------------------------------------------
# 4. Top-Level Package Exports (`scarlet/__init__.py`)
# ---------------------------------------------------------------------------


def test_scarlet_package_exports_fresh_subprocess() -> None:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    code = (
        "import scarlet; "
        "expected = ["
        "'plan_live_routes', 'resolve_route_backend', 'verify_route_replay', "
        "'is_universal_rust_available', 'simulate_universal_combat_with_rust', 'solve_challenge_macro_with_rust', "
        "'HeroStats', 'SoulWaterSpec', 'ABILITY_SEED_SPEC', 'UNIQUE_EQUIP_CATEGORIES', "
        "'soul_water_capabilities', 'can_open_door_with_bp', 'apply_ability_seed', "
        "'apply_heal_with_blood_pool', 'withdraw_blood_pool', 'is_allied_unit', "
        "'AbilityDoorDominanceTracker', 'MapKeyExchangePolicy', 'get_map_key_exchange_policy', 'classify_door', "
        "'StoryBuildPlan', 'StoryBuildPlanRequest', 'plan_story_loadout_and_points', "
        "'CHALLENGE_MAP_IDS', 'ChallengeSolveResult', 'solve_challenge', 'solve_challenge_python', "
        "'solve_challenge_rust', 'compare_python_vs_rust', "
        "'TacticalAdviceReport', 'generate_tactical_advice', 'format_advice_text'"
        "]; "
        "missing = [name for name in expected if not hasattr(scarlet, name) or name not in scarlet.__all__]; "
        "assert not missing, f'Missing exports: {missing}'"
    )
    proc = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"


# ---------------------------------------------------------------------------
# 5. README.md Integrity & Non-Regression
# ---------------------------------------------------------------------------


def test_readme_documents_m1_to_m5_and_preserves_mota_sections() -> None:
    text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")

    # Preserve existing mota/ sections
    for must_keep in (
        "mota/",
        "rust/mota_rs/",
        "MOTA-Bench",
        "H5mota",
        "RMXP",
        "分析本地 RMXP 语料",
        "主线 B",
    ):
        assert must_keep in text, f"README.md missing preserved mota section token: {must_keep}"

    # Document M1-M5 Scarlet milestones, verified numbers, benchmark link, and Next-Stage Milestones
    for must_have in (
        "key_planner.py",
        "story_planner.py",
        "challenge_solver.py",
        "/api/scarlet/story_plan",
        "玲珑魂水",
        "血精石",
        "docs/scarlet/PYTHON_VS_RUST_BENCHMARK.md",
        "73/214",
        "76/214",
        "2.97×",
        "24.30×",
        "771/771",
        "SCARLET_DISABLE_RUST=1",
        "Next-Stage Milestones",
    ):
        assert must_have in text, f"README.md missing M1-M5 documentation token: {must_have}"

    # Must NOT retain stale mid-stage level-up misconceptions
    for forbidden in ("升至下一级即可大幅降损", "触发升级/属性阈值"):
        assert forbidden not in text, f"README.md still contains stale misconception: {forbidden}"


# ---------------------------------------------------------------------------
# 6. Bidirectional Isolation & Git Hygiene
# ---------------------------------------------------------------------------


def _scan_imports(root: Path, forbidden_root: str) -> list[str]:
    violations: list[str] = []
    for py_file in sorted(root.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == forbidden_root or alias.name.startswith(f"{forbidden_root}."):
                        violations.append(f"{py_file.relative_to(REPO_ROOT)}:{node.lineno}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if mod == forbidden_root or mod.startswith(f"{forbidden_root}."):
                    violations.append(f"{py_file.relative_to(REPO_ROOT)}:{node.lineno}: from {mod} import ...")
    return violations


def test_bidirectional_scarlet_mota_ast_isolation() -> None:
    scarlet_to_mota = _scan_imports(REPO_ROOT / "scarlet", "mota")
    mota_to_scarlet = _scan_imports(REPO_ROOT / "mota", "scarlet")
    assert scarlet_to_mota == [], f"scarlet -> mota cross-imports found: {scarlet_to_mota}"
    assert mota_to_scarlet == [], f"mota -> scarlet cross-imports found: {mota_to_scarlet}"


def test_git_tracked_files_hygiene() -> None:
    if not (REPO_ROOT / ".git").exists():
        pytest.skip(".git directory not present")
    proc = subprocess.run(
        ["git", "ls-files"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    tracked = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    bad_suffixes = (".save", ".exe", ".dll", ".pck")
    bad_files = [
        f
        for f in tracked
        if f.lower().endswith(bad_suffixes) or f == ".agents" or f.startswith(".agents/")
    ]
    assert bad_files == [], f"Forbidden tracked files detected: {bad_files}"

"""Tests for scarlet.route_advisor, scarlet.desktop_overlay, and /api/scarlet/routes."""
from __future__ import annotations

import json
import threading
import urllib.request

import pytest

from scarlet.advisor import format_advice_text, generate_tactical_advice
from scarlet.companion import make_scarlet_server
from scarlet.desktop_overlay import (
    WindowRect,
    compute_docked_geometry,
    format_overlay_summary,
)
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
    SimAction,
    plan_live_routes,
    verify_route_replay,
)


def _make_snapshot(
    *,
    room_id: str = "Relic_01",
    pos: str = "(12, 11)",
    challenge_mode: bool = True,
    mission_id: int = 5,
    difficulty: int = 1,
    hp: int = 1100,
    max_hp: int = 1100,
    mp: int = 10,
    atk: int = 6,
    defense: int = 6,
    mdef: int = 3,
    spd: int = 5,
    level: int = 2,
    exp: int = 84,
    keys: dict | None = None,
    weapon: str = "2",
    blood_point: int = 3,
) -> LiveSaveSnapshot:
    item_map = {"1": 2, "2": 0, "3": 0, "4": 0}
    if keys is not None:
        item_map.update(keys)
    return LiveSaveSnapshot.from_save_dict(
        {
            "time": 1750225500.0,
            "gameData": {
                "level": level,
                "hp": hp,
                "maxHp": max_hp,
                "mp": mp,
                "maxMp": 10,
                "atk": atk,
                "def": defense,
                "mdef": mdef,
                "spd": spd,
                "exp": exp,
                "gold": 182,
                "bloodPoint": blood_point,
                "hp_pool": 0,
                "talent_point": 0,
                "max_talent_point": 3,
                "gameDifficulty": difficulty,
                "item": item_map,
                "equip": {"weapon": weapon, "jewery_1": None},
                "talent": {"2": 2},
                "skill": ["10002"],
                "formula": [],
                "gameVariables": {
                    "challengeMode": challenge_mode,
                    "SelectMissionId": mission_id,
                    "mapName": room_id,
                    "EnteredMaps": [room_id],
                    "skills_battleReady": ["10002"],
                },
            },
            "playerData": {
                "Player": {"mapKey": room_id, "position": pos, "direction": 3}
            },
            "mapData": {},
        },
        source_path="autoSave1.save",
    )


def test_plan_live_routes_c1_relic_diverse_and_replay_valid():
    if not (DEFAULT_SCARLET_DB_DIR / "index.json").is_file():
        pytest.skip("datasets/scarlet not present")
    db = ScarletDatabase(DEFAULT_SCARLET_DB_DIR)
    snap = _make_snapshot(room_id="Relic_01", pos="(12, 11)", hp=1100, atk=6, defense=6)
    residual = align_snapshot_to_database(snap, db)

    bundle = plan_live_routes(residual, db, top_routes=4, horizon_steps=7, beam_width=24)
    assert len(bundle.routes) >= 3
    assert bundle.best_route_id == bundle.routes[0].route_id
    assert bundle.routes[0].is_best is True
    assert sum(1 for r in bundle.routes if r.is_best) == 1
    assert bundle.search_stats["elapsed_ms"] < 2000.0
    assert len(bundle.comparison_highlights) >= 1

    strategy_keys = {r.strategy_key for r in bundle.routes}
    assert "key_conserving" in strategy_keys

    for route in bundle.routes:
        assert route.replay_valid is True
        assert route.exact is True
        assert len(route.steps) >= 1
        assert route.final_state["hp"] > 0
        if route.strategy_key == "key_conserving":
            assert route.final_state["keys_spent"] == 0


def test_plan_live_routes_midrun_with_q_blood_slash_replay():
    if not (DEFAULT_SCARLET_DB_DIR / "index.json").is_file():
        pytest.skip("datasets/scarlet not present")
    db = ScarletDatabase(DEFAULT_SCARLET_DB_DIR)
    # Stand beside 暗影魇蝠 [8, 4] (hp=50, atk=25, def=4, 迅翼追击:20) at (9, 4)
    snap = _make_snapshot(
        room_id="Relic_01",
        pos="(9, 4)",
        hp=900,
        max_hp=1100,
        mp=6,
        atk=9,
        defense=7,
        mdef=5,
        spd=6,
        keys={"1": 0, "2": 0, "3": 0, "4": 0},
    )
    residual = align_snapshot_to_database(snap, db)
    level_data = db.load_level(residual.level_file)
    env = ResidualRouteEnv(residual, db, level_data, max_room_hops=1)

    _, front_mons, _, _ = env.reachable_frontier(env.initial_state.blocker_mask)
    bat_eids = [eid for eid in front_mons if env.events[eid].raw.get("name") == "暗影魇蝠"]
    assert bat_eids, "Expected 暗影魇蝠 on reachable frontier from (9, 4)"

    # Verify independent replay of a Q-assisted kill action
    q_action = SimAction(kind="battle_q", target_eid=bat_eids[0], q_casts=1)
    ok, end_state, steps = verify_route_replay(env, env.initial_state, (q_action,))
    assert ok is True
    assert len(steps) == 1
    assert steps[0].action_type == "battle_q"
    assert end_state.q_used >= 1
    assert end_state.hero.mp == env.initial_state.hero.mp - 2 * end_state.q_used
    assert end_state.hero.hp > 0

    # Also ensure full route planner runs cleanly and returns replay-verified routes
    bundle = plan_live_routes(residual, db, top_routes=3, horizon_steps=5, beam_width=20)
    assert len(bundle.routes) >= 1
    assert all(r.replay_valid for r in bundle.routes)


def test_unpadded_room_bounding_box_blocks_void_wrap():
    if not (DEFAULT_SCARLET_DB_DIR / "index.json").is_file():
        pytest.skip("datasets/scarlet not present")
    db = ScarletDatabase(DEFAULT_SCARLET_DB_DIR)
    c3 = db.load_level("levels/challenge/C3_AlchemistTower.json")
    init = c3["initial_state"]
    spos = init["start_pos"]
    snap = _make_snapshot(
        room_id=init["start_map"],
        pos=f"({spos[0]}, {spos[1]})",
        challenge_mode=True,
        mission_id=c3["mission_id"],
        hp=init["hp"],
        max_hp=init["max_hp"],
        mp=init["mp"],
        atk=init["atk"],
        defense=init["def"],
        mdef=init["mdef"],
        spd=init["spd"],
        level=init["level"],
        exp=init["exp"],
        keys={"1": 0, "2": 0, "3": 0, "4": 0},
    )
    residual = align_snapshot_to_database(snap, db)
    env = ResidualRouteEnv(residual, db, c3, max_room_hops=1)
    free_eids, _, _, _ = env.reachable_frontier(env.initial_state.blocker_mask)
    free_positions = {env.events[eid].pos for eid in free_eids}
    # Outer-side consumables behind walls (e.g. [24, 5], [24, 9], [24, 17]) must NOT leak through y=20 void
    assert (24, 5) not in free_positions
    assert (24, 9) not in free_positions
    assert (24, 17) not in free_positions


def test_advisor_and_companion_routes_http_endpoint(tmp_path):
    if not (DEFAULT_SCARLET_DB_DIR / "index.json").is_file():
        pytest.skip("datasets/scarlet not present")
    db = ScarletDatabase(DEFAULT_SCARLET_DB_DIR)
    snap = _make_snapshot(room_id="Relic_01", pos="(12, 11)", hp=1100, atk=6, defense=6)
    residual = align_snapshot_to_database(snap, db)
    report = generate_tactical_advice(residual, db, top_k=5, include_routes=True, top_routes=4)
    assert report.route_plans is not None
    assert report.route_plans["route_count"] >= 3
    text = format_advice_text(report)
    assert "可行多步路线与最优结果" in text

    pw = "routes-http-test-pass"
    server = make_scarlet_server(
        host="127.0.0.1",
        port=0,
        userdata_dir=tmp_path,
        save_passphrase=pw,
        db_dir=DEFAULT_SCARLET_DB_DIR,
    )
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        raw_save = {
            "time": 1750225600.0,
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
                "exp": 84,
                "gold": 182,
                "bloodPoint": 3,
                "hp_pool": 0,
                "talent_point": 0,
                "max_talent_point": 3,
                "gameDifficulty": 1,
                "item": {"1": 2, "2": 0, "3": 0, "4": 0},
                "equip": {"weapon": "2", "jewery_1": None},
                "talent": {"2": 2},
                "skill": ["10002"],
                "formula": [],
                "gameVariables": {
                    "challengeMode": True,
                    "SelectMissionId": 5,
                    "mapName": "Relic_01",
                    "EnteredMaps": ["Relic_01"],
                    "skills_battleReady": ["10002"],
                },
            },
            "playerData": {"Player": {"mapKey": "Relic_01", "position": "(12, 11)", "direction": 3}},
            "mapData": {},
        }
        payload = encode_godot_var_string(json.dumps(raw_save, ensure_ascii=False))
        (tmp_path / "autoSave1.save").write_bytes(encrypt_godot_gdec(payload, passphrase=pw))

        with urllib.request.urlopen(f"{base}/overlay.html", timeout=5) as resp:
            html = resp.read().decode("utf-8")
            assert "可行多步路线对比与最优结果" in html

        with urllib.request.urlopen(f"{base}/api/scarlet/routes?top_routes=4&horizon=6", timeout=5) as resp:
            routes_resp = json.loads(resp.read().decode("utf-8"))
            assert routes_resp["status"] == "OK"
            assert routes_resp["route_plans"]["route_count"] >= 3
            assert routes_resp["route_plans"]["best_route_id"] is not None

        with urllib.request.urlopen(f"{base}/api/scarlet/live_advice", timeout=5) as resp:
            adv_resp = json.loads(resp.read().decode("utf-8"))
            assert adv_resp["status"] == "OK"
            assert adv_resp["advice"]["route_plans"]["route_count"] >= 3
            summary = format_overlay_summary(adv_resp)
            assert "可行多步路线与最优结果" in summary
            assert "★最优" in summary
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_desktop_overlay_docking_and_summary():
    # Right dock with room to spare
    rect = WindowRect(left=100, top=80, right=1380, bottom=800)
    x, y, w, h = compute_docked_geometry(rect, panel_width=440, screen_width=1920, screen_height=1080, side="right", gap=6)
    assert (x, y, w, h) == (1386, 80, 440, 720)

    # Left dock when game is pushed right
    rect_right = WindowRect(left=540, top=60, right=1860, bottom=860)
    lx, ly, lw, lh = compute_docked_geometry(rect_right, panel_width=440, screen_width=1920, screen_height=1080, side="left", gap=6)
    assert (lx, ly, lw, lh) == (94, 60, 440, 800)

    # Fullscreen game falls back inside screen bounds
    rect_full = WindowRect(left=0, top=0, right=1920, bottom=1080)
    fx, fy, fw, fh = compute_docked_geometry(rect_full, panel_width=440, screen_width=1920, screen_height=1080, side="right")
    assert 0 <= fx <= 1920 - fw
    assert fy == 0
    assert fh == 1040

    # Empty status formatting
    waiting = format_overlay_summary({"status": "EMPTY", "hint": "暂无存档"})
    assert "[EMPTY]" in waiting
    assert "暂无存档" in waiting

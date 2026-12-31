"""Unit tests for scarlet.universal_rules and scarlet.advisor."""
from __future__ import annotations

import json
import threading
import urllib.request

import pytest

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
from scarlet.universal_rules import (
    apply_exp_gain,
    assess_monster_combat,
    compute_hero_effective_stats,
    forecast_next_level,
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
) -> LiveSaveSnapshot:
    item_map = {"1": 2, "2": 0, "3": 0, "4": 0}
    if keys:
        item_map.update(keys)
    return LiveSaveSnapshot.from_save_dict(
        {
            "time": 1750225000.0,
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
                "bloodPoint": 3,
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


def test_effective_stats_and_level_up_forecast():
    if not (DEFAULT_SCARLET_DB_DIR / "index.json").is_file():
        pytest.skip("datasets/scarlet not present")
    db = ScarletDatabase(DEFAULT_SCARLET_DB_DIR)
    snap = _make_snapshot(atk=6, weapon="2", level=2, exp=300)
    hero = compute_hero_effective_stats(snap, db)
    # Weapon #2 (腐朽树枝) adds +1 ATK
    assert hero.base_atk == 6
    assert hero.equip_bonus["atk"] == 1
    assert hero.atk == 7
    assert hero.has_blood_slash is True

    nl = forecast_next_level(hero, db)
    assert nl["at_max_level"] is False
    assert nl["next_level"] == 3
    assert nl["exp_to_next"] == 50  # Lv2 expmax=350, 350 - 300 = 50
    assert nl["gains"]["atk"] == 1
    assert nl["gains"]["max_hp"] == 200

    up_hero, lvls = apply_exp_gain(hero, 60, db)
    assert lvls == 1
    assert up_hero.level == 3
    assert up_hero.exp == 10
    assert up_hero.atk == hero.atk + 1
    assert up_hero.max_hp == hero.max_hp + 200


def test_unverified_enemy_skill_reported_honestly():
    if not (DEFAULT_SCARLET_DB_DIR / "index.json").is_file():
        pytest.skip("datasets/scarlet not present")
    db = ScarletDatabase(DEFAULT_SCARLET_DB_DIR)
    hero = compute_hero_effective_stats(_make_snapshot(atk=15, defense=10), db)
    synthetic_mob = {
        "event": "mob_unknown",
        "enemy_id": 9999,
        "name": "测试未知怪",
        "pos": [3, 3],
        "hp": 40,
        "atk": 12,
        "def": 5,
        "spd": 5,
        "exp": 10,
        "gold": 5,
        "skills": {"未知神秘机制": "50%"},
    }
    res = assess_monster_combat(hero, synthetic_mob, room_id="Test_00")
    assert res.exact is False
    assert "未知神秘机制" in res.unverified_skills
    assert res.loss is not None


def test_advisor_generates_ranked_recommendations_and_radar_on_c1_relic():
    if not (DEFAULT_SCARLET_DB_DIR / "index.json").is_file():
        pytest.skip("datasets/scarlet not present")
    db = ScarletDatabase(DEFAULT_SCARLET_DB_DIR)
    snap = _make_snapshot(room_id="Relic_01", pos="(12, 11)", hp=1100, atk=6, defense=6)
    residual = align_snapshot_to_database(snap, db)
    report = generate_tactical_advice(residual, db, top_k=5)

    assert report.level["id"] == "C1_Relic"
    assert len(report.recommendations) >= 1
    assert report.frontier_summary["reachable_rooms"] >= 1
    assert report.frontier_summary["frontier_monsters"] >= 1
    # Every recommendation has non-empty structured reasons
    for rec in report.recommendations:
        assert rec.rank >= 1
        assert len(rec.reasons) >= 1

    text = format_advice_text(report)
    assert "王女摇篮" in text
    assert "推荐行动" in text


def test_advisor_low_hp_warning_and_c2_temple_support():
    if not (DEFAULT_SCARLET_DB_DIR / "index.json").is_file():
        pytest.skip("datasets/scarlet not present")
    db = ScarletDatabase(DEFAULT_SCARLET_DB_DIR)

    # Low HP warning check
    low_snap = _make_snapshot(room_id="Relic_01", pos="(12, 11)", hp=150, max_hp=1100)
    low_report = generate_tactical_advice(align_snapshot_to_database(low_snap, db), db, top_k=3)
    assert any("低血线预警" in w for w in low_report.warnings)

    # C2_Temple cross-challenge generalization check
    c2 = db.load_level("levels/challenge/C2_Temple.json")
    init = c2["initial_state"]
    spos = init["start_pos"]
    c2_snap = _make_snapshot(
        room_id=init["start_map"],
        pos=f"({spos[0]}, {spos[1]})",
        challenge_mode=True,
        mission_id=c2["mission_id"],
        hp=init["hp"],
        max_hp=init["max_hp"],
        atk=init["atk"],
        defense=init["def"],
        mdef=init["mdef"],
        spd=init["spd"],
        level=init["level"],
        exp=init["exp"],
    )
    c2_res = align_snapshot_to_database(c2_snap, db)
    assert c2_res.level_id == "C2_Temple"
    c2_report = generate_tactical_advice(c2_res, db, top_k=5)
    assert c2_report.level["id"] == "C2_Temple"
    assert c2_report.frontier_summary["reachable_rooms"] >= 1


def test_companion_http_live_advice_and_overlay(tmp_path):
    if not (DEFAULT_SCARLET_DB_DIR / "index.json").is_file():
        pytest.skip("datasets/scarlet not present")

    pw = "http-advisor-test-pass"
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
        with urllib.request.urlopen(f"{base}/overlay.html", timeout=5) as resp:
            html = resp.read().decode("utf-8")
            assert "实时战术顾问" in html

        # 1. Empty directory
        with urllib.request.urlopen(f"{base}/api/scarlet/live_advice", timeout=5) as resp:
            d0 = json.loads(resp.read().decode("utf-8"))
            assert d0["status"] == "EMPTY"

        # 2. Write encrypted autoSave1.save
        raw_save = {
            "time": 1750225100.0,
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
                    "mapName": "遗迹 上层",
                    "EnteredMaps": ["Relic_00", "Relic_01"],
                    "skills_battleReady": ["10002"],
                },
            },
            "playerData": {"Player": {"mapKey": "Relic_01", "position": "(12, 11)", "direction": 3}},
            "mapData": {},
        }
        enc = encrypt_godot_gdec(encode_godot_var_string(json.dumps(raw_save, ensure_ascii=False)), passphrase=pw)
        (tmp_path / "autoSave1.save").write_bytes(enc)

        with urllib.request.urlopen(f"{base}/api/scarlet/live_advice?top_k=4", timeout=5) as resp:
            d1 = json.loads(resp.read().decode("utf-8"))
            assert d1["status"] == "OK"
            assert d1["event"] == "initial"
            assert d1["advice"]["level"]["id"] == "C1_Relic"
            assert len(d1["advice"]["recommendations"]) >= 1

        # 3. Cached unchanged poll
        with urllib.request.urlopen(f"{base}/api/scarlet/live_advice?top_k=4", timeout=5) as resp:
            d2 = json.loads(resp.read().decode("utf-8"))
            assert d2["status"] == "OK"
            assert d2["event"] == "unchanged"

        # 4. POST inline save_dict
        req = urllib.request.Request(
            f"{base}/api/scarlet/live_advice",
            data=json.dumps({"save_dict": raw_save, "top_k": 3}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            d3 = json.loads(resp.read().decode("utf-8"))
            assert d3["status"] == "OK"
            assert d3["event"] == "inline"
            assert len(d3["advice"]["recommendations"]) <= 3
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)

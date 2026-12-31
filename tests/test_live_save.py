"""Unit tests for scarlet.live_save (Godot 4 GDEC codec, read-only watcher, residual world alignment)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import time

import pytest

from scarlet.live_save import (
    DEFAULT_SCARLET_DB_DIR,
    LiveSaveSnapshot,
    SaveCorruptOrIncompleteError,
    SavePassphraseMissingError,
    ScarletDatabase,
    ScarletSaveWatcher,
    _aes256_encrypt_block,
    _expand_key_256,
    aes256_cfb128_decrypt,
    aes256_cfb128_encrypt,
    align_snapshot_to_database,
    decode_godot_var_string,
    decrypt_godot_gdec,
    encode_godot_var_string,
    encrypt_godot_gdec,
    load_scarlet_save_file,
)


def _make_sample_save(
    *,
    room_id: str = "Relic_00",
    pos: str = "(12, 13)",
    challenge_mode: bool = True,
    mission_id: int = 5,
    difficulty: int = 1,
    hp: int = 1100,
    atk: int = 6,
    save_time: float = 1750225000.0,
    map_data: dict | None = None,
) -> dict:
    return {
        "saveCode": "synthetic_test_code",
        "time": save_time,
        "gameData": {
            "level": 2,
            "hp": hp,
            "maxHp": 1100,
            "mp": 10,
            "maxMp": 10,
            "atk": atk,
            "def": 6,
            "mdef": 3,
            "spd": 5,
            "exp": 84,
            "gold": 182,
            "bloodPoint": 3,
            "hp_pool": 0,
            "talent_point": 0,
            "max_talent_point": 3,
            "gameDifficulty": difficulty,
            "item": {"1": 1, "2": 0, "3": 0, "4": 0, "89": 1},
            "equip": {"weapon": "2", "jewery_1": None},
            "talent": {"1": 0, "2": 2},
            "skill": ["10002"],
            "formula": [],
            "gameVariables": {
                "challengeMode": challenge_mode,
                "SelectMissionId": mission_id,
                "mapName": "遗迹 入口",
                "EnteredMaps": [room_id],
                "skills_battleReady": ["10002"],
            },
        },
        "playerData": {
            "Player": {
                "mapKey": room_id,
                "position": pos,
                "direction": 3,
            }
        },
        "mapData": map_data if map_data is not None else {},
    }


def _write_gdec_save(path: Path, payload: dict, passphrase: str) -> None:
    var_bytes = encode_godot_var_string(json.dumps(payload, ensure_ascii=False))
    enc = encrypt_godot_gdec(var_bytes, passphrase=passphrase)
    path.write_bytes(enc)


def test_aes256_fips197_and_cfb_roundtrip():
    rks = _expand_key_256(bytes(range(32)))
    pt = bytes.fromhex("00112233445566778899aabbccddeeff")
    expected_ct = bytes.fromhex("8ea2b7ca516745bfeafc49904b496089")
    assert _aes256_encrypt_block(pt, rks) == expected_ct

    iv = bytes(range(16, 32))
    msg = b"Scarlet live save payload 0123456789!?" * 7
    ct = aes256_cfb128_encrypt(msg, bytes(range(32)), iv)
    assert aes256_cfb128_decrypt(ct, bytes(range(32)), iv) == msg


def test_godot_gdec_and_variant_roundtrip_and_errors(tmp_path, monkeypatch):
    monkeypatch.delenv("MOTA_SCARLET_SAVE_PASS", raising=False)
    monkeypatch.delenv("SCARLET_SAVE_PASS", raising=False)
    monkeypatch.delenv("MOTA_SCARLET_CONFIG", raising=False)

    sample = _make_sample_save()
    text = json.dumps(sample, ensure_ascii=False)
    var_buf = encode_godot_var_string(text)
    assert decode_godot_var_string(var_buf) == text

    gdec = encrypt_godot_gdec(var_buf, passphrase="unit-test-passphrase")
    assert decrypt_godot_gdec(gdec, passphrase="unit-test-passphrase") == var_buf

    save_file = tmp_path / "autoSave1.save"
    save_file.write_bytes(gdec)

    with pytest.raises(SavePassphraseMissingError):
        load_scarlet_save_file(save_file)

    with pytest.raises(SaveCorruptOrIncompleteError):
        load_scarlet_save_file(save_file, passphrase="wrong-passphrase")

    with pytest.raises(SaveCorruptOrIncompleteError):
        decrypt_godot_gdec(gdec[:-20], passphrase="unit-test-passphrase")

    monkeypatch.setenv("MOTA_SCARLET_SAVE_PASS", "unit-test-passphrase")
    loaded = load_scarlet_save_file(save_file)
    assert loaded["playerData"]["Player"]["mapKey"] == "Relic_00"
    assert loaded["gameData"]["hp"] == 1100

    # Plaintext JSON save also loads transparently
    plain_file = tmp_path / "plain.save"
    plain_file.write_text(text, encoding="utf-8")
    loaded_plain = load_scarlet_save_file(plain_file)
    assert loaded_plain["gameData"]["atk"] == 6


def test_watcher_lifecycle_step_room_change_undo_and_mission_change(tmp_path):
    pw = "watcher-test-pass"
    watcher = ScarletSaveWatcher(tmp_path, passphrase=pw, retry_delay_sec=0.0)

    assert watcher.poll().kind == "empty"

    # 1. Initial save
    f1 = tmp_path / "autoSave1.save"
    _write_gdec_save(f1, _make_sample_save(save_time=100.0, hp=1100, atk=6), pw)
    ev1 = watcher.poll()
    assert ev1.kind == "initial"
    assert ev1.snapshot is not None
    assert ev1.snapshot.source_kind == "auto"
    assert ev1.snapshot.slot_index == 1
    assert ev1.snapshot.pos == (12, 13)

    # 2. Unchanged poll
    assert watcher.poll().kind == "unchanged"

    # 3. Forward step in same room (kill an event, lose HP, gain ATK)
    f2 = tmp_path / "autoSave2.save"
    _write_gdec_save(
        f2,
        _make_sample_save(
            save_time=105.0,
            hp=1050,
            atk=8,
            map_data={"Relic_00": {"eventdata": {"enemy1": {"dead": True}}}},
        ),
        pw,
    )
    os.utime(f2, ns=(f1.stat().st_mtime_ns + 1_000_000, f1.stat().st_mtime_ns + 1_000_000))
    ev2 = watcher.poll()
    assert ev2.kind == "step"
    assert ev2.delta_stats["hp"] == -50
    assert ev2.delta_stats["atk"] == 2
    assert ev2.newly_cleared_in_room == ("enemy1",)

    # 4. Room change
    f3 = tmp_path / "autoSave3.save"
    _write_gdec_save(
        f3,
        _make_sample_save(
            room_id="Relic_01",
            pos="(5, 5)",
            save_time=110.0,
            hp=1050,
            atk=8,
            map_data={"Relic_00": {"eventdata": {"enemy1": {"dead": True}}}},
        ),
        pw,
    )
    os.utime(f3, ns=(f2.stat().st_mtime_ns + 1_000_000, f2.stat().st_mtime_ns + 1_000_000))
    ev3 = watcher.poll()
    assert ev3.kind == "room_change"
    assert ev3.snapshot is not None and ev3.snapshot.room_id == "Relic_01"

    # 5. Undo / load earlier state
    f4 = tmp_path / "autoSave4.save"
    _write_gdec_save(
        f4,
        _make_sample_save(room_id="Relic_00", pos="(12, 13)", save_time=100.0, hp=1100, atk=6),
        pw,
    )
    os.utime(f4, ns=(f3.stat().st_mtime_ns + 1_000_000, f3.stat().st_mtime_ns + 1_000_000))
    ev4 = watcher.poll()
    assert ev4.kind == "undo_or_load"

    # 6. Mission change
    f5 = tmp_path / "autoSave5.save"
    _write_gdec_save(
        f5,
        _make_sample_save(challenge_mode=False, mission_id=7, save_time=120.0),
        pw,
    )
    os.utime(f5, ns=(f4.stat().st_mtime_ns + 1_000_000, f4.stat().st_mtime_ns + 1_000_000))
    ev5 = watcher.poll()
    assert ev5.kind == "mission_change"


def test_align_snapshot_to_scarlet_database_challenge_and_campaign():
    if not (DEFAULT_SCARLET_DB_DIR / "index.json").is_file():
        pytest.skip("datasets/scarlet/index.json not present")

    db = ScarletDatabase(DEFAULT_SCARLET_DB_DIR)
    c1 = db.load_level("levels/challenge/C1_Relic.json")
    mob_room = None
    first_mob_name = None
    for rid, rdata in c1["rooms"].items():
        mobs = [m for m in rdata["monsters"] if not m.get("easy_only") and m.get("exp", 0) > 0]
        if mobs:
            mob_room = rid
            first_mob_name = mobs[0]["event"]
            break
    assert mob_room is not None and first_mob_name is not None

    # Challenge mode snapshot with 1 exp monster cleared
    snap_challenge = LiveSaveSnapshot.from_save_dict(
        _make_sample_save(
            room_id="Relic_00",
            pos="(12, 13)",
            challenge_mode=True,
            mission_id=5,
            difficulty=1,
            map_data={mob_room: {"eventdata": {first_mob_name: {"dead": True}}}},
        ),
        source_path="autoSave1.save",
    )
    residual = align_snapshot_to_database(snap_challenge, db)
    assert residual.level_category == "challenge"
    assert residual.level_id == "C1_Relic"
    assert residual.mission_progress["aligned"] is True
    assert residual.mission_progress["total_exp_monsters"] == 214
    assert residual.mission_progress["cleared_exp_monsters"] == 1
    assert residual.mission_progress["remaining_exp_monsters"] == 213
    assert residual.mission_progress["total_ability_seeds"] == 3
    assert residual.current_room is not None
    assert len(residual.reachable_tiles_in_room) > 1
    assert residual.resolved_loadout["equip"]["weapon"]["id"] == "2"

    # Non-challenge (side campaign) snapshot on same Relic_00 should resolve to M05_Relic
    snap_side = LiveSaveSnapshot.from_save_dict(
        _make_sample_save(
            room_id="Relic_00",
            pos="(12, 13)",
            challenge_mode=False,
            mission_id=5,
            difficulty=1,
        ),
        source_path="autoSave2.save",
    )
    residual_side = align_snapshot_to_database(snap_side, db)
    assert residual_side.level_category == "side"
    assert residual_side.level_id == "M05_Relic"

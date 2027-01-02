"""Read-only Godot 4 live save watcher and residual-world alignment for Chronicle of Scarlet.

Design boundaries:
- Strictly read-only: never writes, renames, or deletes any user save file.
- Zero secrets in repository: passphrases are supplied at runtime via argument,
  `MOTA_SCARLET_SAVE_PASS` / `SCARLET_SAVE_PASS`, or a local untracked JSON file
  pointed to by `MOTA_SCARLET_CONFIG`.
- Zero external dependencies: pure-Python FIPS-197 AES-256-CFB + Godot 4 `GDEC`
  (`FileAccessEncrypted`) + `Variant(String)` decoder/encoder.
"""
from __future__ import annotations

import argparse
from collections import deque
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import struct
import time
from typing import Any, Optional

GDEC_MAGIC = b"GDEC"
GDEC_HEADER_LEN = 44  # 4 magic + 16 md5 + 8 length + 16 iv
GODOT_VARIANT_STRING = 4

KEY_ITEM_IDS = {
    "1": "yellow",
    "2": "blue",
    "3": "red",
    "4": "green",
}

_ALLIED_UNIT_SKILLS = frozenset({"自卫反击", "无畏冲锋", "军团协同", "火之祝福"})


def _is_allied_skills(skills: Any) -> bool:
    if not skills:
        return False
    if isinstance(skills, dict):
        return any(str(k) in _ALLIED_UNIT_SKILLS for k in skills.keys())
    if isinstance(skills, str):
        return skills in _ALLIED_UNIT_SKILLS
    if isinstance(skills, (list, tuple, set, frozenset)):
        for item in skills:
            if isinstance(item, dict):
                if str(item.get("name") or item.get("skillName") or "") in _ALLIED_UNIT_SKILLS:
                    return True
            elif str(item) in _ALLIED_UNIT_SKILLS:
                return True
    return False


def _is_truthy_count(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v > 0
    if isinstance(v, str):
        s = v.strip().lower()
        if s in ("", "false", "no", "none", "null"):
            return False
        if s in ("true", "yes"):
            return True
        try:
            return float(s) > 0.0
        except ValueError:
            return False
    return bool(v)


def _parse_int_id_list(raw: Any) -> list[int]:
    """Normalize a list/tuple/set or mapping of numeric IDs into `list[int]`."""
    if not raw:
        return []
    out: list[int] = []
    if isinstance(raw, dict):
        for k, v in raw.items():
            if isinstance(k, bool):
                continue
            if isinstance(v, dict):
                cnt = v.get("count", v.get("num", 1))
                active = _is_truthy_count(cnt)
            else:
                active = _is_truthy_count(v)
            if not active:
                continue
            try:
                out.append(int(k))
            except (TypeError, ValueError):
                continue
    elif isinstance(raw, (list, tuple, set)):
        for item in raw:
            val = item.get("id") if isinstance(item, dict) else item
            if isinstance(val, bool):
                continue
            try:
                out.append(int(val))
            except (TypeError, ValueError):
                continue
    return out


DEFAULT_SCARLET_DB_DIR = Path(__file__).resolve().parent.parent / "datasets" / "scarlet"


class SaveError(Exception):
    """Base error for Scarlet save reading."""


class SavePassphraseMissingError(SaveError):
    """Raised when an encrypted GDEC save is read without a configured passphrase."""


class SaveCorruptOrIncompleteError(SaveError):
    """Raised when a save fails magic, length, MD5, or JSON validation."""


# ---------------------------------------------------------------------------
# Pure-Python FIPS-197 AES-256 + CFB-128 (zero external dependencies)
# ---------------------------------------------------------------------------

_SBOX = (
    0x63, 0x7C, 0x77, 0x7B, 0xF2, 0x6B, 0x6F, 0xC5, 0x30, 0x01, 0x67, 0x2B, 0xFE, 0xD7, 0xAB, 0x76,
    0xCA, 0x82, 0xC9, 0x7D, 0xFA, 0x59, 0x47, 0xF0, 0xAD, 0xD4, 0xA2, 0xAF, 0x9C, 0xA4, 0x72, 0xC0,
    0xB7, 0xFD, 0x93, 0x26, 0x36, 0x3F, 0xF7, 0xCC, 0x34, 0xA5, 0xE5, 0xF1, 0x71, 0xD8, 0x31, 0x15,
    0x04, 0xC7, 0x23, 0xC3, 0x18, 0x96, 0x05, 0x9A, 0x07, 0x12, 0x80, 0xE2, 0xEB, 0x27, 0xB2, 0x75,
    0x09, 0x83, 0x2C, 0x1A, 0x1B, 0x6E, 0x5A, 0xA0, 0x52, 0x3B, 0xD6, 0xB3, 0x29, 0xE3, 0x2F, 0x84,
    0x53, 0xD1, 0x00, 0xED, 0x20, 0xFC, 0xB1, 0x5B, 0x6A, 0xCB, 0xBE, 0x39, 0x4A, 0x4C, 0x58, 0xCF,
    0xD0, 0xEF, 0xAA, 0xFB, 0x43, 0x4D, 0x33, 0x85, 0x45, 0xF9, 0x02, 0x7F, 0x50, 0x3C, 0x9F, 0xA8,
    0x51, 0xA3, 0x40, 0x8F, 0x92, 0x9D, 0x38, 0xF5, 0xBC, 0xB6, 0xDA, 0x21, 0x10, 0xFF, 0xF3, 0xD2,
    0xCD, 0x0C, 0x13, 0xEC, 0x5F, 0x97, 0x44, 0x17, 0xC4, 0xA7, 0x7E, 0x3D, 0x64, 0x5D, 0x19, 0x73,
    0x60, 0x81, 0x4F, 0xDC, 0x22, 0x2A, 0x90, 0x88, 0x46, 0xEE, 0xB8, 0x14, 0xDE, 0x5E, 0x0B, 0xDB,
    0xE0, 0x32, 0x3A, 0x0A, 0x49, 0x06, 0x24, 0x5C, 0xC2, 0xD3, 0xAC, 0x62, 0x91, 0x95, 0xE4, 0x79,
    0xE7, 0xC8, 0x37, 0x6D, 0x8D, 0xD5, 0x4E, 0xA9, 0x6C, 0x56, 0xF4, 0xEA, 0x65, 0x7A, 0xAE, 0x08,
    0xBA, 0x78, 0x25, 0x2E, 0x1C, 0xA6, 0xB4, 0xC6, 0xE8, 0xDD, 0x74, 0x1F, 0x4B, 0xBD, 0x8B, 0x8A,
    0x70, 0x3E, 0xB5, 0x66, 0x48, 0x03, 0xF6, 0x0E, 0x61, 0x35, 0x57, 0xB9, 0x86, 0xC1, 0x1D, 0x9E,
    0xE1, 0xF8, 0x98, 0x11, 0x69, 0xD9, 0x8E, 0x94, 0x9B, 0x1E, 0x87, 0xE9, 0xCE, 0x55, 0x28, 0xDF,
    0x8C, 0xA1, 0x89, 0x0D, 0xBF, 0xE6, 0x42, 0x68, 0x41, 0x99, 0x2D, 0x0F, 0xB0, 0x54, 0xBB, 0x16,
)
_RCON = (0x00, 0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36)
_XTIME = tuple(((i << 1) ^ 0x1B) & 0xFF if (i & 0x80) else (i << 1) for i in range(256))


def _expand_key_256(key: bytes) -> tuple[tuple[int, ...], ...]:
    if len(key) != 32:
        raise ValueError(f"AES-256 requires a 32-byte key, got {len(key)} bytes")
    w = [list(key[i : i + 4]) for i in range(0, 32, 4)]
    for i in range(8, 60):
        temp = w[i - 1][:]
        if i % 8 == 0:
            temp = [_SBOX[b] for b in (temp[1], temp[2], temp[3], temp[0])]
            temp[0] ^= _RCON[i // 8]
        elif i % 8 == 4:
            temp = [_SBOX[b] for b in temp]
        prev = w[i - 8]
        w.append([prev[0] ^ temp[0], prev[1] ^ temp[1], prev[2] ^ temp[2], prev[3] ^ temp[3]])
    return tuple(
        tuple(b for c in range(4) for b in w[r * 4 + c])
        for r in range(15)
    )


def _aes256_encrypt_block(block: bytes | bytearray, rks: tuple[tuple[int, ...], ...]) -> bytes:
    sbox = _SBOX
    xt = _XTIME
    rk0 = rks[0]
    s0 = block[0] ^ rk0[0]
    s1 = block[1] ^ rk0[1]
    s2 = block[2] ^ rk0[2]
    s3 = block[3] ^ rk0[3]
    s4 = block[4] ^ rk0[4]
    s5 = block[5] ^ rk0[5]
    s6 = block[6] ^ rk0[6]
    s7 = block[7] ^ rk0[7]
    s8 = block[8] ^ rk0[8]
    s9 = block[9] ^ rk0[9]
    s10 = block[10] ^ rk0[10]
    s11 = block[11] ^ rk0[11]
    s12 = block[12] ^ rk0[12]
    s13 = block[13] ^ rk0[13]
    s14 = block[14] ^ rk0[14]
    s15 = block[15] ^ rk0[15]

    for rnd in range(1, 14):
        a0, a1, a2, a3 = sbox[s0], sbox[s5], sbox[s10], sbox[s15]
        a4, a5, a6, a7 = sbox[s4], sbox[s9], sbox[s14], sbox[s3]
        a8, a9, a10, a11 = sbox[s8], sbox[s13], sbox[s2], sbox[s7]
        a12, a13, a14, a15 = sbox[s12], sbox[s1], sbox[s6], sbox[s11]

        rk = rks[rnd]
        t = a0 ^ a1 ^ a2 ^ a3
        s0 = a0 ^ t ^ xt[a0 ^ a1] ^ rk[0]
        s1 = a1 ^ t ^ xt[a1 ^ a2] ^ rk[1]
        s2 = a2 ^ t ^ xt[a2 ^ a3] ^ rk[2]
        s3 = a3 ^ t ^ xt[a3 ^ a0] ^ rk[3]

        t = a4 ^ a5 ^ a6 ^ a7
        s4 = a4 ^ t ^ xt[a4 ^ a5] ^ rk[4]
        s5 = a5 ^ t ^ xt[a5 ^ a6] ^ rk[5]
        s6 = a6 ^ t ^ xt[a6 ^ a7] ^ rk[6]
        s7 = a7 ^ t ^ xt[a7 ^ a4] ^ rk[7]

        t = a8 ^ a9 ^ a10 ^ a11
        s8 = a8 ^ t ^ xt[a8 ^ a9] ^ rk[8]
        s9 = a9 ^ t ^ xt[a9 ^ a10] ^ rk[9]
        s10 = a10 ^ t ^ xt[a10 ^ a11] ^ rk[10]
        s11 = a11 ^ t ^ xt[a11 ^ a8] ^ rk[11]

        t = a12 ^ a13 ^ a14 ^ a15
        s12 = a12 ^ t ^ xt[a12 ^ a13] ^ rk[12]
        s13 = a13 ^ t ^ xt[a13 ^ a14] ^ rk[13]
        s14 = a14 ^ t ^ xt[a14 ^ a15] ^ rk[14]
        s15 = a15 ^ t ^ xt[a15 ^ a12] ^ rk[15]

    rk14 = rks[14]
    return bytes((
        sbox[s0] ^ rk14[0], sbox[s5] ^ rk14[1], sbox[s10] ^ rk14[2], sbox[s15] ^ rk14[3],
        sbox[s4] ^ rk14[4], sbox[s9] ^ rk14[5], sbox[s14] ^ rk14[6], sbox[s3] ^ rk14[7],
        sbox[s8] ^ rk14[8], sbox[s13] ^ rk14[9], sbox[s2] ^ rk14[10], sbox[s7] ^ rk14[11],
        sbox[s12] ^ rk14[12], sbox[s1] ^ rk14[13], sbox[s6] ^ rk14[14], sbox[s11] ^ rk14[15],
    ))


def aes256_cfb128_decrypt(ciphertext: bytes, key: bytes, iv: bytes) -> bytes:
    if len(iv) != 16:
        raise ValueError(f"AES-CFB requires a 16-byte IV, got {len(iv)} bytes")
    rks = _expand_key_256(key)
    out = bytearray(len(ciphertext))
    prev = iv
    for offset in range(0, len(ciphertext), 16):
        ks = _aes256_encrypt_block(prev, rks)
        blk = ciphertext[offset : offset + 16]
        for j, b in enumerate(blk):
            out[offset + j] = b ^ ks[j]
        prev = blk
    return bytes(out)


def aes256_cfb128_encrypt(plaintext: bytes, key: bytes, iv: bytes) -> bytes:
    if len(iv) != 16:
        raise ValueError(f"AES-CFB requires a 16-byte IV, got {len(iv)} bytes")
    rks = _expand_key_256(key)
    out = bytearray(len(plaintext))
    prev = iv
    for offset in range(0, len(plaintext), 16):
        ks = _aes256_encrypt_block(prev, rks)
        blk = plaintext[offset : offset + 16]
        cblk = bytes(b ^ ks[j] for j, b in enumerate(blk))
        out[offset : offset + len(cblk)] = cblk
        prev = cblk
    return bytes(out)


# ---------------------------------------------------------------------------
# Godot 4 FileAccessEncrypted (`GDEC`) + Variant(String) codec
# ---------------------------------------------------------------------------

def derive_godot_pass_key(passphrase: str) -> bytes:
    """Derive Godot 4 `FileAccess.open_encrypted_with_pass` 32-byte AES key."""
    return hashlib.md5(passphrase.encode("utf-8")).hexdigest().encode("ascii")


def default_user_config_path() -> Path:
    """Return the per-user untracked JSON config path for Scarlet Advisor."""
    env_cfg = os.environ.get("MOTA_SCARLET_CONFIG")
    if env_cfg:
        return Path(env_cfg)
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / "ScarletAdvisor" / "config.json"
    return Path.home() / ".config" / "scarlet_advisor" / "config.json"


def load_user_config(config_path: Optional[str | Path] = None) -> dict[str, Any]:
    """Load the per-user untracked JSON config; returns `{}` if missing or invalid."""
    path = Path(config_path) if config_path is not None else default_user_config_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_user_config(
    updates: dict[str, Any],
    *,
    remove_keys: tuple[str, ...] = (),
    config_path: Optional[str | Path] = None,
) -> Path:
    """Atomically persist user-local settings outside the repository."""
    path = Path(config_path) if config_path is not None else default_user_config_path()
    current = load_user_config(path)
    for k in remove_keys:
        current.pop(k, None)
    for k, v in updates.items():
        if v is not None:
            current[k] = v
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.tmp")
    tmp_path.write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_path, path)
    return path


def resolve_save_passphrase(
    explicit: Optional[str] = None,
    *,
    include_user_config: bool = False,
) -> Optional[str]:
    """Resolve local save passphrase from arg, env vars, or local untracked config."""
    if explicit:
        return explicit
    for env_key in ("MOTA_SCARLET_SAVE_PASS", "SCARLET_SAVE_PASS"):
        val = os.environ.get(env_key)
        if val:
            return val
    cfg_path = os.environ.get("MOTA_SCARLET_CONFIG")
    if cfg_path and Path(cfg_path).is_file():
        cfg = load_user_config(cfg_path)
        val = cfg.get("save_passphrase") or cfg.get("save_pass")
        if isinstance(val, str) and val:
            return val
    if include_user_config:
        cfg = load_user_config()
        val = cfg.get("save_passphrase") or cfg.get("save_pass")
        if isinstance(val, str) and val:
            return val
    return None


def decrypt_godot_gdec(
    raw: bytes,
    *,
    passphrase: Optional[str] = None,
    key: Optional[bytes] = None,
) -> bytes:
    """Decrypt a Godot 4 `GDEC` (`FileAccessEncrypted`) buffer and verify its MD5."""
    if len(raw) < GDEC_HEADER_LEN or raw[:4] != GDEC_MAGIC:
        raise SaveCorruptOrIncompleteError("Not a valid Godot 4 GDEC buffer")
    md5_expected = raw[4:20]
    plain_len = struct.unpack_from("<Q", raw, 20)[0]
    iv = raw[28:44]
    padded_len = ((plain_len + 15) // 16) * 16
    if len(raw) < GDEC_HEADER_LEN + padded_len:
        raise SaveCorruptOrIncompleteError(
            f"Truncated GDEC payload: expected {GDEC_HEADER_LEN + padded_len} bytes, got {len(raw)}"
        )

    aes_key = key
    if aes_key is None:
        resolved = resolve_save_passphrase(passphrase)
        if not resolved:
            raise SavePassphraseMissingError(
                "Encrypted Scarlet .save requires a local passphrase via `passphrase`, "
                "`MOTA_SCARLET_SAVE_PASS`, or `MOTA_SCARLET_CONFIG`."
            )
        aes_key = derive_godot_pass_key(resolved)

    ciphertext = raw[GDEC_HEADER_LEN : GDEC_HEADER_LEN + padded_len]
    plaintext = aes256_cfb128_decrypt(ciphertext, aes_key, iv)[:plain_len]
    if hashlib.md5(plaintext).digest() != md5_expected:
        raise SaveCorruptOrIncompleteError("GDEC MD5 verification failed (wrong passphrase or corrupt save)")
    return plaintext


def encrypt_godot_gdec(
    plaintext: bytes,
    *,
    passphrase: Optional[str] = None,
    key: Optional[bytes] = None,
    iv: Optional[bytes] = None,
) -> bytes:
    """Encode bytes into a Godot 4 `GDEC` (`FileAccessEncrypted`) buffer."""
    aes_key = key
    if aes_key is None:
        if not passphrase:
            raise ValueError("Either passphrase or 32-byte key is required")
        aes_key = derive_godot_pass_key(passphrase)
    iv_bytes = iv if iv is not None else secrets.token_bytes(16)
    if len(iv_bytes) != 16:
        raise ValueError("IV must be 16 bytes")
    md5_digest = hashlib.md5(plaintext).digest()
    pad_len = (-len(plaintext)) & 15
    padded = plaintext + (b"\x00" * pad_len)
    ciphertext = aes256_cfb128_encrypt(padded, aes_key, iv_bytes)
    return GDEC_MAGIC + md5_digest + struct.pack("<Q", len(plaintext)) + iv_bytes + ciphertext


def encode_godot_var_string(text: str) -> bytes:
    """Encode a string identically to Godot 4 `FileAccess.store_var(text, true)`."""
    utf8 = text.encode("utf-8")
    pad = (-len(utf8)) & 3
    body = struct.pack("<II", GODOT_VARIANT_STRING, len(utf8)) + utf8 + (b"\x00" * pad)
    return struct.pack("<I", len(body)) + body


def decode_godot_var_string(payload: bytes) -> str:
    """Decode a Godot 4 `store_var(String)` binary payload into a Python str."""
    if len(payload) < 8:
        raise SaveCorruptOrIncompleteError("Variant payload too short")
    u0, u1 = struct.unpack_from("<II", payload, 0)
    if u0 == len(payload) - 4 and u1 == GODOT_VARIANT_STRING and len(payload) >= 12:
        slen = struct.unpack_from("<I", payload, 8)[0]
        if 12 + slen > len(payload):
            raise SaveCorruptOrIncompleteError("Variant string length exceeds payload")
        return payload[12 : 12 + slen].decode("utf-8")
    if u0 == GODOT_VARIANT_STRING:
        slen = u1
        if 8 + slen > len(payload):
            raise SaveCorruptOrIncompleteError("Variant string length exceeds payload")
        return payload[8 : 8 + slen].decode("utf-8")
    raise SaveCorruptOrIncompleteError(f"Unexpected Godot Variant header: ({u0}, {u1})")


def load_scarlet_save_file(
    path: str | Path,
    *,
    passphrase: Optional[str] = None,
    key: Optional[bytes] = None,
) -> dict[str, Any]:
    """Read a Scarlet `.save` file (encrypted Godot 4 GDEC or plaintext JSON) strictly read-only."""
    save_path = Path(path)
    raw = save_path.read_bytes()
    if raw[:4] == GDEC_MAGIC:
        payload = decrypt_godot_gdec(raw, passphrase=passphrase, key=key)
        text = decode_godot_var_string(payload)
    else:
        text = raw.decode("utf-8")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise SaveCorruptOrIncompleteError(f"Invalid JSON in save {save_path.name}: {exc}") from exc
    if not isinstance(data, dict) or "gameData" not in data or "playerData" not in data:
        raise SaveCorruptOrIncompleteError(f"Save {save_path.name} missing required gameData/playerData keys")
    return data


# ---------------------------------------------------------------------------
# Structured live snapshot + read-only save watcher
# ---------------------------------------------------------------------------

_POS_RE = re.compile(r"\(\s*(-?\d+)\s*,\s*(-?\d+)\s*\)")
_SLOT_RE = re.compile(r"^(autoSave|motaSave)(\d+)\.save$", re.IGNORECASE)


def parse_godot_vec2i(raw: Any) -> tuple[int, int]:
    if isinstance(raw, (list, tuple)) and len(raw) >= 2:
        return int(raw[0]), int(raw[1])
    if isinstance(raw, str):
        m = _POS_RE.search(raw)
        if m:
            return int(m.group(1)), int(m.group(2))
    return (0, 0)


@dataclass(frozen=True)
class LiveSaveSnapshot:
    """Normalized live state snapshot extracted from a Scarlet `.save` file."""

    source_path: str
    source_kind: str  # "auto" | "manual" | "plain"
    slot_index: Optional[int]
    mtime_ns: int
    save_time: float
    mode: str  # "challenge" | "campaign"
    difficulty: int  # 0=normal, 1=catastrophe
    mission_id: Optional[int]
    room_id: str
    map_name: str
    pos: tuple[int, int]
    direction: int
    stats: dict[str, int]
    keys: dict[str, int]
    items: dict[str, int]
    equip: dict[str, Optional[str]]
    talents: dict[str, int]
    skills: tuple[str, ...]
    skills_ready: tuple[str, ...]
    formulas: list[int]
    game_variables: dict[str, Any]
    map_data: dict[str, dict[str, Any]]
    cleared_events_by_room: dict[str, frozenset[str]]
    total_cleared_events: int
    content_hash: str
    equip_pool: list[int] = field(default_factory=list)
    talent_point: int = 0
    max_talent_point: int = 0
    hp_pool: int = 0

    @classmethod
    def from_save_dict(
        cls,
        data: dict[str, Any],
        *,
        source_path: str = "",
        mtime_ns: int = 0,
    ) -> "LiveSaveSnapshot":
        gd = data.get("gameData", {}) or {}
        pd = data.get("playerData", {}) or {}
        player = pd.get("Player", {}) or {}
        gvars = gd.get("gameVariables", {}) or {}
        map_data = data.get("mapData", {}) or {}

        fname = Path(source_path).name if source_path else ""
        m_slot = _SLOT_RE.match(fname)
        if m_slot:
            source_kind = "auto" if m_slot.group(1).lower() == "autosave" else "manual"
            slot_index: Optional[int] = int(m_slot.group(2))
        else:
            source_kind = "plain"
            slot_index = None

        room_id = str(player.get("mapKey") or "")
        pos = parse_godot_vec2i(player.get("position"))
        direction = int(player.get("direction", 0) or 0)
        mode = "challenge" if bool(gvars.get("challengeMode", False)) else "campaign"
        difficulty = int(gd.get("gameDifficulty", 0) or 0)
        raw_mid = gvars.get("SelectMissionId")
        mission_id = int(raw_mid) if isinstance(raw_mid, (int, float)) else None
        map_name = str(gvars.get("mapName") or room_id)

        stats = {
            "level": int(gd.get("level", 1) or 1),
            "hp": int(gd.get("hp", 0) or 0),
            "max_hp": int(gd.get("maxHp", 0) or 0),
            "mp": int(gd.get("mp", 0) or 0),
            "max_mp": int(gd.get("maxMp", 0) or 0),
            "atk": int(gd.get("atk", 0) or 0),
            "def": int(gd.get("def", 0) or 0),
            "mdef": int(gd.get("mdef", 0) or 0),
            "spd": int(gd.get("spd", 0) or 0),
            "exp": int(gd.get("exp", 0) or 0),
            "gold": int(gd.get("gold", 0) or 0),
            "blood_point": int(gd.get("bloodPoint", 0) or 0),
            "hp_pool": int(gd.get("hp_pool", 0) or 0),
            "talent_point": int(gd.get("talent_point", 0) or 0),
            "max_talent_point": int(gd.get("max_talent_point", 0) or 0),
        }

        raw_items = gd.get("item", {}) or {}
        items = {
            str(k): int(v)
            for k, v in raw_items.items()
            if not isinstance(v, bool) and isinstance(v, (int, float)) and int(v) > 0
        }
        keys = {
            kname: (
                0
                if isinstance(raw_items.get(kid), bool)
                else int(raw_items.get(kid, 0) or 0)
            )
            for kid, kname in KEY_ITEM_IDS.items()
        }

        raw_equip = gd.get("equip", {}) or {}
        equip = {
            slot: (
                str(val).strip()
                if (not isinstance(val, bool) and val is not None and str(val).strip() not in ("", "0"))
                else None
            )
            for slot, val in raw_equip.items()
        }

        raw_talents = gd.get("talent", {}) or {}
        talents = {
            str(k): int(v)
            for k, v in raw_talents.items()
            if not isinstance(v, bool) and isinstance(v, (int, float)) and int(v) > 0
        }

        skills = tuple(str(s) for s in (gd.get("skill") or []))
        skills_ready = tuple(str(s) for s in (gvars.get("skills_battleReady") or []))
        raw_formulas = gd.get("formula")
        if raw_formulas is None:
            raw_formulas = gd.get("formulas")
        formulas = _parse_int_id_list(raw_formulas)

        raw_equip_pool = gd.get("equip_pool")
        if raw_equip_pool is None:
            raw_equip_pool = gd.get("equipPool")
        if raw_equip_pool is None:
            raw_equip_pool = gvars.get("equip_pool")
        equip_pool = _parse_int_id_list(raw_equip_pool)

        talent_point = stats["talent_point"]
        max_talent_point = stats["max_talent_point"]
        hp_pool = stats["hp_pool"]

        cleared_by_room: dict[str, frozenset[str]] = {}
        total_cleared = 0
        for rname, rdata in map_data.items():
            if not isinstance(rdata, dict):
                continue
            evdata = rdata.get("eventdata") or {}
            if not isinstance(evdata, dict):
                continue
            dead_names = frozenset(
                str(ev_name)
                for ev_name, ev_state in evdata.items()
                if isinstance(ev_state, dict) and ev_state.get("dead") is True
            )
            if dead_names:
                cleared_by_room[str(rname)] = dead_names
                total_cleared += len(dead_names)

        digest_payload = json.dumps(
            {
                "mode": mode,
                "difficulty": difficulty,
                "mission_id": mission_id,
                "room_id": room_id,
                "pos": list(pos),
                "stats": stats,
                "keys": keys,
                "items": sorted(items.items()),
                "equip": sorted(equip.items()),
                "equip_pool": equip_pool,
                "formulas": formulas,
                "talents": sorted(talents.items()),
                "skills": list(skills),
                "cleared": {k: sorted(v) for k, v in sorted(cleared_by_room.items())},
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        content_hash = hashlib.sha256(digest_payload.encode("utf-8")).hexdigest()[:16]

        return cls(
            source_path=str(source_path),
            source_kind=source_kind,
            slot_index=slot_index,
            mtime_ns=int(mtime_ns),
            save_time=float(data.get("time", 0.0) or 0.0),
            mode=mode,
            difficulty=difficulty,
            mission_id=mission_id,
            room_id=room_id,
            map_name=map_name,
            pos=pos,
            direction=direction,
            stats=stats,
            keys=keys,
            items=items,
            equip=equip,
            talents=talents,
            skills=skills,
            skills_ready=skills_ready,
            formulas=formulas,
            game_variables=dict(gvars),
            map_data=dict(map_data),
            cleared_events_by_room=cleared_by_room,
            total_cleared_events=total_cleared,
            content_hash=content_hash,
            equip_pool=equip_pool,
            talent_point=talent_point,
            max_talent_point=max_talent_point,
            hp_pool=hp_pool,
        )

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "source_path": self.source_path,
            "source_kind": self.source_kind,
            "slot_index": self.slot_index,
            "save_time": self.save_time,
            "mode": self.mode,
            "difficulty": self.difficulty,
            "mission_id": self.mission_id,
            "room_id": self.room_id,
            "map_name": self.map_name,
            "pos": list(self.pos),
            "stats": dict(self.stats),
            "keys": dict(self.keys),
            "items": dict(self.items),
            "equip": dict(self.equip),
            "equip_pool": list(self.equip_pool),
            "formulas": list(self.formulas),
            "talent_point": self.talent_point,
            "max_talent_point": self.max_talent_point,
            "hp_pool": self.hp_pool,
            "talents": dict(self.talents),
            "skills": list(self.skills),
            "total_cleared_events": self.total_cleared_events,
            "content_hash": self.content_hash,
        }


@dataclass(frozen=True)
class WatchEvent:
    kind: str  # "empty" | "initial" | "unchanged" | "step" | "room_change" | "undo_or_load" | "mission_change"
    snapshot: Optional[LiveSaveSnapshot]
    previous_snapshot: Optional[LiveSaveSnapshot] = None
    delta_stats: dict[str, int] = field(default_factory=dict)
    newly_cleared_in_room: tuple[str, ...] = ()
    reverted_in_room: tuple[str, ...] = ()


class ScarletSaveWatcher:
    """Strictly read-only watcher for Godot `user://` Scarlet auto/manual saves."""

    def __init__(
        self,
        userdata_dir: str | Path,
        *,
        passphrase: Optional[str] = None,
        key: Optional[bytes] = None,
        include_manual: bool = True,
        retries: int = 3,
        retry_delay_sec: float = 0.05,
    ) -> None:
        self.userdata_dir = Path(userdata_dir)
        self.passphrase = passphrase
        self.key = key
        self.include_manual = include_manual
        self.retries = max(1, int(retries))
        self.retry_delay_sec = max(0.0, float(retry_delay_sec))
        self._last_path: Optional[Path] = None
        self._last_mtime_ns: int = -1
        self._last_snapshot: Optional[LiveSaveSnapshot] = None

    def scan_latest_file(self) -> Optional[Path]:
        if not self.userdata_dir.is_dir():
            return None
        best_path: Optional[Path] = None
        best_mtime: int = -1
        for entry in os.scandir(self.userdata_dir):
            if not entry.is_file():
                continue
            name = entry.name
            m = _SLOT_RE.match(name)
            if not m:
                continue
            if not self.include_manual and m.group(1).lower() != "autosave":
                continue
            try:
                st = entry.stat()
            except OSError:
                continue
            if st.st_mtime_ns > best_mtime:
                best_mtime = st.st_mtime_ns
                best_path = Path(entry.path)
        return best_path

    def _read_with_retry(self, path: Path) -> LiveSaveSnapshot:
        last_exc: Optional[Exception] = None
        for attempt in range(self.retries):
            try:
                mtime_ns = path.stat().st_mtime_ns
                data = load_scarlet_save_file(path, passphrase=self.passphrase, key=self.key)
                return LiveSaveSnapshot.from_save_dict(data, source_path=str(path), mtime_ns=mtime_ns)
            except SavePassphraseMissingError:
                raise
            except (OSError, SaveCorruptOrIncompleteError) as exc:
                last_exc = exc
                if attempt + 1 < self.retries and self.retry_delay_sec > 0:
                    time.sleep(self.retry_delay_sec)
        assert last_exc is not None
        raise last_exc

    def poll(self) -> WatchEvent:
        latest = self.scan_latest_file()
        if latest is None:
            return WatchEvent(kind="empty", snapshot=None, previous_snapshot=self._last_snapshot)

        try:
            mtime_ns = latest.stat().st_mtime_ns
        except OSError:
            return WatchEvent(kind="unchanged", snapshot=self._last_snapshot, previous_snapshot=self._last_snapshot)

        if (
            self._last_snapshot is not None
            and self._last_path == latest
            and self._last_mtime_ns == mtime_ns
        ):
            return WatchEvent(kind="unchanged", snapshot=self._last_snapshot, previous_snapshot=self._last_snapshot)

        snap = self._read_with_retry(latest)
        prev = self._last_snapshot
        self._last_path = latest
        self._last_mtime_ns = snap.mtime_ns
        self._last_snapshot = snap

        if prev is None:
            return WatchEvent(kind="initial", snapshot=snap, previous_snapshot=None)

        if snap.content_hash == prev.content_hash:
            return WatchEvent(kind="unchanged", snapshot=snap, previous_snapshot=prev)

        delta_stats = {
            k: snap.stats[k] - prev.stats.get(k, 0)
            for k in snap.stats
            if snap.stats[k] != prev.stats.get(k, 0)
        }
        cur_cleared = snap.cleared_events_by_room.get(snap.room_id, frozenset())
        prev_cleared = prev.cleared_events_by_room.get(snap.room_id, frozenset())
        newly_cleared = tuple(sorted(cur_cleared - prev_cleared))
        reverted = tuple(sorted(prev_cleared - cur_cleared))

        if snap.mode != prev.mode or snap.mission_id != prev.mission_id:
            kind = "mission_change"
        elif (
            snap.save_time < prev.save_time
            or snap.total_cleared_events < prev.total_cleared_events
            or bool(reverted)
        ):
            kind = "undo_or_load"
        elif snap.room_id != prev.room_id:
            kind = "room_change"
        else:
            kind = "step"

        return WatchEvent(
            kind=kind,
            snapshot=snap,
            previous_snapshot=prev,
            delta_stats=delta_stats,
            newly_cleared_in_room=newly_cleared,
            reverted_in_room=reverted,
        )


# ---------------------------------------------------------------------------
# Residual world alignment against datasets/scarlet/
# ---------------------------------------------------------------------------

class ScarletDatabase:
    """Cached reader for `datasets/scarlet/` static levels and codex tables."""

    def __init__(self, db_dir: str | Path = DEFAULT_SCARLET_DB_DIR) -> None:
        self.db_dir = Path(db_dir)
        self.index: dict[str, Any] = json.loads((self.db_dir / "index.json").read_text(encoding="utf-8"))
        self._level_cache: dict[str, dict[str, Any]] = {}
        self._codex_cache: dict[str, dict[str, Any]] = {}
        self._room_index_built = False
        self._room_to_levels: dict[str, list[tuple[str, dict[str, Any]]]] = {}

    def get_codex(self, name: str) -> dict[str, Any]:
        if name not in self._codex_cache:
            path = self.db_dir / "codex" / f"{name}.json"
            self._codex_cache[name] = json.loads(path.read_text(encoding="utf-8"))
        return self._codex_cache[name]

    def load_level(self, rel_file: str) -> dict[str, Any]:
        if rel_file not in self._level_cache:
            path = self.db_dir / rel_file
            self._level_cache[rel_file] = json.loads(path.read_text(encoding="utf-8"))
        return self._level_cache[rel_file]

    def _ensure_room_index(self) -> None:
        if self._room_index_built:
            return
        levels_group = self.index.get("levels", {})
        for category, entries in levels_group.items():
            for meta in entries:
                rel_file = meta["file"]
                lvl = self.load_level(rel_file)
                for rid in lvl.get("rooms", {}).keys():
                    self._room_to_levels.setdefault(rid, []).append((category, meta))
        self._room_index_built = True

    def resolve_level_for_snapshot(self, snapshot: LiveSaveSnapshot) -> Optional[tuple[str, dict[str, Any], dict[str, Any]]]:
        """Resolve `(category, index_meta, level_dict)` for a live save snapshot."""
        self._ensure_room_index()
        candidates = self._room_to_levels.get(snapshot.room_id, [])
        if not candidates:
            # Fallback by mission_id if room_id is unknown
            if snapshot.mission_id is not None:
                pref_cats = ("challenge", "main", "side", "hub") if snapshot.mode == "challenge" else ("main", "side", "hub", "challenge")
                for cat in pref_cats:
                    for meta in self.index.get("levels", {}).get(cat, []):
                        if meta.get("mission_id") == snapshot.mission_id:
                            return cat, meta, self.load_level(meta["file"])
            return None

        def _score(item: tuple[str, dict[str, Any]]) -> tuple[int, int, int]:
            cat, meta = item
            mode_match = 1 if ((snapshot.mode == "challenge" and cat == "challenge") or (snapshot.mode != "challenge" and cat != "challenge")) else 0
            mission_match = 1 if (snapshot.mission_id is not None and meta.get("mission_id") == snapshot.mission_id) else 0
            non_hub = 1 if cat != "hub" else 0
            return (mode_match, mission_match, non_hub)

        best_cat, best_meta = max(candidates, key=_score)
        return best_cat, best_meta, self.load_level(best_meta["file"])


@dataclass
class ResidualRoomState:
    room_id: str
    map_name: str
    width: int
    height: int
    monsters: list[dict[str, Any]]
    items: list[dict[str, Any]]
    consumables: list[dict[str, Any]]
    doors: list[dict[str, Any]]
    teleports: list[dict[str, Any]]
    traps_gears: list[dict[str, Any]]
    specials: list[dict[str, Any]]
    temp_events: dict[str, Any]
    cleared_count: int


@dataclass
class ScarletResidualState:
    """Live player state aligned onto the active campaign's remaining entities."""

    snapshot: LiveSaveSnapshot
    level_category: Optional[str]
    level_id: Optional[str]
    level_name: str
    level_file: Optional[str]
    rooms: dict[str, ResidualRoomState]
    current_room: Optional[ResidualRoomState]
    reachable_tiles_in_room: frozenset[tuple[int, int]]
    frontier_events_in_room: dict[str, list[dict[str, Any]]]
    mission_progress: dict[str, Any]
    resolved_loadout: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "snapshot": self.snapshot.to_summary_dict(),
            "level": {
                "category": self.level_category,
                "id": self.level_id,
                "name": self.level_name,
                "file": self.level_file,
            },
            "mission_progress": dict(self.mission_progress),
            "resolved_loadout": dict(self.resolved_loadout),
            "current_room_summary": (
                None
                if self.current_room is None
                else {
                    "room_id": self.current_room.room_id,
                    "map_name": self.current_room.map_name,
                    "reachable_tile_count": len(self.reachable_tiles_in_room),
                    "remaining_monsters": len(self.current_room.monsters),
                    "remaining_items": len(self.current_room.items),
                    "remaining_consumables": len(self.current_room.consumables),
                    "remaining_doors": len(self.current_room.doors),
                    "teleports": len(self.current_room.teleports),
                    "frontier_events": self.frontier_events_in_room,
                }
            ),
        }


def _filter_room_events(
    events: list[dict[str, Any]],
    *,
    difficulty: int,
    room_evdata: dict[str, Any],
) -> tuple[list[dict[str, Any]], int]:
    remaining: list[dict[str, Any]] = []
    cleared = 0
    for ev in events:
        if difficulty == 1 and ev.get("easy_only"):
            continue
        ev_name = str(ev.get("event") or "")
        runtime = room_evdata.get(ev_name) if ev_name else None
        if isinstance(runtime, dict) and runtime.get("dead") is True:
            cleared += 1
            continue
        item = dict(ev)
        if isinstance(runtime, dict) and runtime:
            item["runtime"] = dict(runtime)
            if "movex" in runtime or "movey" in runtime:
                pos = item.get("pos")
                if isinstance(pos, (list, tuple)) and len(pos) == 2:
                    item["live_pos"] = [
                        int(pos[0]) + int(runtime.get("movex", 0)),
                        int(pos[1]) + int(runtime.get("movey", 0)),
                    ]
        remaining.append(item)
    return remaining, cleared


def _compute_room_frontier(
    static_room: dict[str, Any],
    residual_room: ResidualRoomState,
    start_pos: tuple[int, int],
) -> tuple[frozenset[tuple[int, int]], dict[str, list[dict[str, Any]]]]:
    width = int(static_room.get("width", 25))
    height = int(static_room.get("height", 15))
    blocked: set[tuple[int, int]] = set()
    for layer in ("wall_cells", "water_cells"):
        for cell in static_room.get(layer, ()):
            blocked.add((int(cell[0]), int(cell[1])))

    def _ev_pos(ev: dict[str, Any]) -> Optional[tuple[int, int]]:
        p = ev.get("live_pos") or ev.get("pos")
        if isinstance(p, (list, tuple)) and len(p) == 2:
            return (int(p[0]), int(p[1]))
        return None

    # Blocking interactables: remaining hostile monsters and remaining doors
    # Allied units (`自卫反击`/`无畏冲锋`/`军团协同`/`火之祝福`) occupy impassable tiles and never enter frontier["monsters"].
    monster_by_pos: dict[tuple[int, int], list[dict[str, Any]]] = {}
    for m in residual_room.monsters:
        p = _ev_pos(m)
        if p is None:
            continue
        if _is_allied_skills(m.get("skills")):
            if p != start_pos:
                blocked.add(p)
            continue
        monster_by_pos.setdefault(p, []).append(m)

    door_by_pos: dict[tuple[int, int], list[dict[str, Any]]] = {}
    for d in residual_room.doors:
        p = _ev_pos(d)
        if p is not None:
            door_by_pos.setdefault(p, []).append(d)

    # Passable interactables: items, consumables, teleports, traps/gears, specials
    passable_categories = {
        "items": residual_room.items,
        "consumables": residual_room.consumables,
        "teleports": residual_room.teleports,
        "traps_gears": residual_room.traps_gears,
        "specials": residual_room.specials,
    }
    passable_by_pos: dict[tuple[int, int], list[tuple[str, dict[str, Any]]]] = {}
    for cat, evs in passable_categories.items():
        for ev in evs:
            p = _ev_pos(ev)
            if p is not None:
                passable_by_pos.setdefault(p, []).append((cat, ev))

    visited: set[tuple[int, int]] = {start_pos}
    q: deque[tuple[int, int]] = deque([start_pos])
    frontier: dict[str, list[dict[str, Any]]] = {
        "monsters": [],
        "doors": [],
        "items": [],
        "consumables": [],
        "teleports": [],
        "traps_gears": [],
        "specials": [],
    }
    seen_blocking: set[tuple[int, int]] = set()

    while q:
        x, y = q.popleft()
        if (x, y) in passable_by_pos:
            for cat, ev in passable_by_pos[(x, y)]:
                frontier[cat].append(ev)
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            nx, ny = x + dx, y + dy
            if not (0 <= nx < width and 0 <= ny < height):
                continue
            np = (nx, ny)
            if np in blocked:
                continue
            if np in monster_by_pos or np in door_by_pos:
                if np not in seen_blocking:
                    seen_blocking.add(np)
                    frontier["monsters"].extend(monster_by_pos.get(np, ()))
                    frontier["doors"].extend(door_by_pos.get(np, ()))
                continue
            if np not in visited:
                visited.add(np)
                q.append(np)

    return frozenset(visited), frontier


def _resolve_loadout(snapshot: LiveSaveSnapshot, db: ScarletDatabase) -> dict[str, Any]:
    equips_codex = db.get_codex("equips").get("entries", {})
    talents_codex = db.get_codex("talents").get("entries", {})
    skills_codex = db.get_codex("skills").get("entries", {})
    items_codex = db.get_codex("items").get("entries", {})

    resolved_equip: dict[str, Any] = {}
    for slot, eid in snapshot.equip.items():
        if eid is None:
            resolved_equip[slot] = None
        else:
            entry = equips_codex.get(str(eid), {})
            resolved_equip[slot] = {
                "id": str(eid),
                "name": entry.get("equipName", f"Equip#{eid}"),
                "stats": entry.get("equipArr", {}),
            }

    resolved_talents = []
    for tid, lv in sorted(snapshot.talents.items(), key=lambda kv: int(kv[0]) if str(kv[0]).isdigit() else 9999):
        entry = talents_codex.get(str(tid), {})
        resolved_talents.append({
            "id": str(tid),
            "name": entry.get("talentName", f"Talent#{tid}"),
            "level": lv,
        })

    resolved_skills = []
    for sid in snapshot.skills:
        entry = skills_codex.get(str(sid), {})
        resolved_skills.append({
            "id": str(sid),
            "name": entry.get("skillName", f"Skill#{sid}"),
            "cost": entry.get("skillCost"),
            "ready": sid in snapshot.skills_ready,
        })

    resolved_items = []
    for iid, qty in sorted(snapshot.items.items(), key=lambda kv: int(kv[0]) if str(kv[0]).isdigit() else 9999):
        entry = items_codex.get(str(iid), {})
        resolved_items.append({
            "id": str(iid),
            "name": entry.get("itemName", f"Item#{iid}"),
            "count": qty,
        })

    return {
        "equip": resolved_equip,
        "talents": resolved_talents,
        "skills": resolved_skills,
        "items": resolved_items,
    }


def align_snapshot_to_database(
    snapshot: LiveSaveSnapshot,
    db: Optional[ScarletDatabase] = None,
) -> ScarletResidualState:
    """Align a live save snapshot onto `datasets/scarlet/` to compute exact residual state."""
    database = db or ScarletDatabase()
    resolved = database.resolve_level_for_snapshot(snapshot)
    loadout = _resolve_loadout(snapshot, database)

    if resolved is None:
        return ScarletResidualState(
            snapshot=snapshot,
            level_category=None,
            level_id=None,
            level_name=snapshot.map_name,
            level_file=None,
            rooms={},
            current_room=None,
            reachable_tiles_in_room=frozenset({snapshot.pos}),
            frontier_events_in_room={},
            mission_progress={"aligned": False, "reason": f"Room {snapshot.room_id!r} not found in database"},
            resolved_loadout=loadout,
        )

    category, meta, level = resolved
    difficulty = snapshot.difficulty
    residual_rooms: dict[str, ResidualRoomState] = {}

    total_exp_monsters = 0
    rem_exp_monsters = 0
    total_seeds = 0
    rem_seeds = 0
    rem_consumables = 0
    rem_doors_by_type: dict[str, int] = {}

    for rid, static_room in level.get("rooms", {}).items():
        rmap = snapshot.map_data.get(rid, {}) or {}
        evdata = rmap.get("eventdata", {}) or {}
        tempevent = rmap.get("tempevent", {}) or {}

        # Count totals under current difficulty
        for m in static_room.get("monsters", ()):
            if difficulty == 1 and m.get("easy_only"):
                continue
            if int(m.get("exp", 0) or 0) > 0:
                total_exp_monsters += 1
        for it in static_room.get("items", ()):
            if difficulty == 1 and it.get("easy_only"):
                continue
            if it.get("is_ability_seed"):
                total_seeds += 1

        monsters, c_m = _filter_room_events(static_room.get("monsters", []), difficulty=difficulty, room_evdata=evdata)
        items, c_i = _filter_room_events(static_room.get("items", []), difficulty=difficulty, room_evdata=evdata)
        consumables, c_c = _filter_room_events(static_room.get("consumables", []), difficulty=difficulty, room_evdata=evdata)
        doors, c_d = _filter_room_events(static_room.get("doors", []), difficulty=difficulty, room_evdata=evdata)
        teleports, c_tp = _filter_room_events(static_room.get("teleports", []), difficulty=difficulty, room_evdata=evdata)
        traps_gears, c_tg = _filter_room_events(static_room.get("traps_gears", []), difficulty=difficulty, room_evdata=evdata)
        specials, c_sp = _filter_room_events(static_room.get("specials", []), difficulty=difficulty, room_evdata=evdata)

        rem_exp_monsters += sum(1 for m in monsters if int(m.get("exp", 0) or 0) > 0)
        rem_seeds += sum(1 for it in items if it.get("is_ability_seed"))
        rem_consumables += len(consumables)
        for d in doors:
            dname = str(d.get("check_item_name") or f"item_{d.get('check_item_id', 0)}")
            rem_doors_by_type[dname] = rem_doors_by_type.get(dname, 0) + 1

        residual_rooms[rid] = ResidualRoomState(
            room_id=rid,
            map_name=str(static_room.get("map_name") or rid),
            width=int(static_room.get("width", 25)),
            height=int(static_room.get("height", 15)),
            monsters=monsters,
            items=items,
            consumables=consumables,
            doors=doors,
            teleports=teleports,
            traps_gears=traps_gears,
            specials=specials,
            temp_events=dict(tempevent) if isinstance(tempevent, dict) else {},
            cleared_count=c_m + c_i + c_c + c_d + c_tp + c_tg + c_sp,
        )

    cur_room = residual_rooms.get(snapshot.room_id)
    if cur_room is not None:
        reachable, frontier = _compute_room_frontier(
            level["rooms"][snapshot.room_id],
            cur_room,
            snapshot.pos,
        )
    else:
        reachable = frozenset({snapshot.pos})
        frontier = {}

    entered_maps = set(snapshot.game_variables.get("EnteredMaps") or [])
    level_room_ids = set(residual_rooms.keys())
    mission_progress = {
        "aligned": True,
        "total_rooms": len(residual_rooms),
        "visited_rooms": len(entered_maps & level_room_ids),
        "total_exp_monsters": total_exp_monsters,
        "cleared_exp_monsters": total_exp_monsters - rem_exp_monsters,
        "remaining_exp_monsters": rem_exp_monsters,
        "total_ability_seeds": total_seeds,
        "collected_ability_seeds": total_seeds - rem_seeds,
        "remaining_ability_seeds": rem_seeds,
        "remaining_consumables": rem_consumables,
        "remaining_doors_by_type": rem_doors_by_type,
    }

    level_name = str(
        level.get("challenge_name")
        or meta.get("map_name")
        or level.get("map_name")
        or meta.get("id")
        or ""
    )

    return ScarletResidualState(
        snapshot=snapshot,
        level_category=category,
        level_id=str(meta.get("id") or ""),
        level_name=level_name,
        level_file=str(meta.get("file") or ""),
        rooms=residual_rooms,
        current_room=cur_room,
        reachable_tiles_in_room=reachable,
        frontier_events_in_room=frontier,
        mission_progress=mission_progress,
        resolved_loadout=loadout,
    )


def build_challenge_initial_snapshot(
    db: ScarletDatabase,
    challenge_id_or_key: str | int,
) -> Optional[LiveSaveSnapshot]:
    """Build a step-0 `LiveSaveSnapshot` for Challenge Mode `C1..C6` from `datasets/scarlet`."""
    entries = db.index.get("levels", {}).get("challenge", [])
    needle = str(challenge_id_or_key).strip().casefold()
    matched: Optional[dict[str, Any]] = None
    for meta in entries:
        keys = (
            str(meta.get("id", "")).casefold(),
            str(meta.get("mission_key", "")).casefold(),
            str(meta.get("challenge_name", "")).casefold(),
            str(meta.get("mission_id", "")).casefold(),
            str(meta.get("challenge_id", "")).casefold(),
            f"c{meta.get('challenge_id', '')}".casefold(),
        )
        if needle in keys:
            matched = meta
            break
    if matched is None:
        return None

    lvl = db.load_level(matched["file"])
    init = lvl.get("initial_state") or {}
    start_map = str(init.get("start_map") or matched.get("start_map") or "")
    start_pos = init.get("start_pos") or matched.get("start_pos") or [0, 0]
    items_map = {
        str(k): int(v.get("count", v) if isinstance(v, dict) else v)
        for k, v in (init.get("items") or {}).items()
    }
    equip_map = {
        slot: (str(val["id"]) if isinstance(val, dict) and val.get("id") is not None else (str(val) if val not in (None, "", "0") else None))
        for slot, val in (init.get("equip") or {}).items()
    }
    talents_map = {
        str(k): int(v.get("level", v) if isinstance(v, dict) else v)
        for k, v in (init.get("talents") or {}).items()
    }
    skills_list = [
        str(s["id"] if isinstance(s, dict) else s)
        for s in (init.get("skills") or [])
    ]
    return LiveSaveSnapshot.from_save_dict(
        {
            "time": 0.0,
            "gameData": {
                "level": int(init.get("level", 1)),
                "hp": int(init.get("hp", 0)),
                "maxHp": int(init.get("max_hp", 0)),
                "mp": int(init.get("mp", 0)),
                "maxMp": int(init.get("max_mp", 0)),
                "atk": int(init.get("atk", 0)),
                "def": int(init.get("def", 0)),
                "mdef": int(init.get("mdef", 0)),
                "spd": int(init.get("spd", 0)),
                "exp": int(init.get("exp", 0)),
                "gold": int(init.get("gold", 0)),
                "bloodPoint": int(init.get("blood_point", 0)),
                "hp_pool": int(init.get("hp_pool", 0)),
                "talent_point": int(init.get("talent_point", 0)),
                "max_talent_point": int(init.get("max_talent_point", 0)),
                "gameDifficulty": int(init.get("difficulty", 1)),
                "item": items_map,
                "equip": equip_map,
                "equip_pool": init.get("equip_pool") or [],
                "talent": talents_map,
                "skill": skills_list,
                "formula": init.get("formula") or [],
                "gameVariables": {
                    "challengeMode": True,
                    "SelectMissionId": lvl.get("mission_id"),
                    "mapName": start_map,
                    "EnteredMaps": [start_map] if start_map else [],
                    "skills_battleReady": skills_list,
                },
            },
            "playerData": {
                "Player": {
                    "mapKey": start_map,
                    "position": f"({int(start_pos[0])}, {int(start_pos[1])})",
                    "direction": 3,
                }
            },
            "mapData": {},
        },
        source_path=f"challenge_init:{matched['id']}",
    )


_LOG_ROOM_RE = re.compile(r"^([A-Za-z0-9_-]{2,64})(?:已被卸载，正在重新加载|地图中出现了同类型事件)")
_LOG_LOAD_RE = re.compile(r"^Load at (\d+)$")
_LOG_MISSION_RE = re.compile(r"参数对象:(\{.*\})")


def detect_godot_log_session_hint(
    userdata_dir: str | Path,
    *,
    after_mtime_ns: int = 0,
) -> Optional[dict[str, Any]]:
    """Read-only tail scan of `logs/godot.log` to detect fresh game/challenge entries before first autosave."""
    log_path = Path(userdata_dir) / "logs" / "godot.log"
    try:
        st = log_path.stat()
    except OSError:
        return None
    if st.st_mtime_ns <= after_mtime_ns:
        return None
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-160:]
    except OSError:
        return None

    last_init_idx = -1
    last_load_idx = -1
    loaded_slot: Optional[int] = None
    mission_id: Optional[int] = None
    room_hints: list[str] = []

    for idx, raw in enumerate(lines):
        s = raw.strip()
        if s in ("enter maingame procedure", "GameManager Initialize"):
            last_init_idx = idx
            room_hints.clear()
            continue
        m_load = _LOG_LOAD_RE.match(s)
        if m_load:
            last_load_idx = idx
            loaded_slot = int(m_load.group(1))
            continue
        m_mis = _LOG_MISSION_RE.search(s)
        if m_mis:
            try:
                obj = json.loads(m_mis.group(1))
                if isinstance(obj, dict) and isinstance(obj.get("mission_id"), int):
                    mission_id = int(obj["mission_id"])
            except json.JSONDecodeError:
                pass
            continue
        m_room = _LOG_ROOM_RE.match(s)
        if m_room:
            tok = m_room.group(1)
            if tok not in room_hints:
                room_hints.append(tok)

    fresh_game_init = last_init_idx >= 0 and last_init_idx > last_load_idx
    return {
        "log_mtime_ns": st.st_mtime_ns,
        "fresh_game_init": fresh_game_init,
        "loaded_slot": loaded_slot if last_load_idx >= 0 else None,
        "mission_id": mission_id,
        "room_hints": room_hints[-6:],
    }


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only Scarlet live save inspector & watcher.")
    parser.add_argument("--file", type=str, help="Inspect a single .save file (GDEC or plaintext JSON).")
    parser.add_argument("--userdata", type=str, help="Godot userdata directory containing autoSave*.save.")
    parser.add_argument("--passphrase", type=str, default=None, help="Optional save passphrase (or set MOTA_SCARLET_SAVE_PASS).")
    parser.add_argument("--db-dir", type=str, default=str(DEFAULT_SCARLET_DB_DIR), help="Path to datasets/scarlet.")
    parser.add_argument("--watch", action="store_true", help="Continuously poll --userdata and print change events.")
    parser.add_argument("--interval", type=float, default=0.5, help="Polling interval in seconds for --watch.")
    args = parser.parse_args(argv)

    db = ScarletDatabase(args.db_dir)
    if args.file:
        data = load_scarlet_save_file(args.file, passphrase=args.passphrase)
        snap = LiveSaveSnapshot.from_save_dict(data, source_path=args.file, mtime_ns=Path(args.file).stat().st_mtime_ns)
        residual = align_snapshot_to_database(snap, db)
        print(json.dumps(residual.to_dict(), ensure_ascii=False, indent=2))
        return 0

    if not args.userdata:
        parser.error("Provide either --file or --userdata")

    watcher = ScarletSaveWatcher(args.userdata, passphrase=args.passphrase)
    if not args.watch:
        ev = watcher.poll()
        if ev.snapshot is None:
            print(json.dumps({"event": ev.kind}, ensure_ascii=False))
            return 0
        residual = align_snapshot_to_database(ev.snapshot, db)
        print(json.dumps({"event": ev.kind, "state": residual.to_dict()}, ensure_ascii=False, indent=2))
        return 0

    while True:
        ev = watcher.poll()
        if ev.kind not in ("unchanged", "empty") and ev.snapshot is not None:
            residual = align_snapshot_to_database(ev.snapshot, db)
            print(
                json.dumps(
                    {
                        "event": ev.kind,
                        "delta_stats": ev.delta_stats,
                        "newly_cleared_in_room": list(ev.newly_cleared_in_room),
                        "reverted_in_room": list(ev.reverted_in_room),
                        "state": residual.to_dict(),
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
        time.sleep(args.interval)


if __name__ == "__main__":
    raise SystemExit(main())

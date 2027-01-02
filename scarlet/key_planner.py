"""Key economy, frontier door classification, no-late-skim dominance, and per-map exchange policies.

Implements Milestone M2 (Features F7–F8) for Chronicle of Scarlet (`scarlet/`),
strictly isolated from `mota/`:
1. Audited 44-mission / 50-level key-color exchange policy registry:
   - `C4_Clocktower` / `M21_Clocktower` (`Clocktower-08`, `(16, 10)`): repeatable Yellow↔Blue NPC.
   - `C6_Juggernaut` / `M34_Juggernaut` (`Juggernaut-03`, `(8, 2)`): repeatable Yellow↔Blue NPC.
   - `M15_WitchForest` (`WitchForest-house`, `(7, 11)`): surplus Yellow/Blue key → coin ONLY
     (`allows_arbitrary_exchange=False`).
   - All other 41 Story/Side/Hub maps + `C1_Relic`, `C2_Temple`, `C3_AlchemistTower`, `C5_Trials5`:
     strict per-color keys (`allows_arbitrary_exchange=False`, `rules=[]`).
2. Frontier door classifier (`classify_door`) covering all 5 semantic categories:
   - `mandatory_progression`
   - `ability_door` ("咸门 / 能力门")
   - `key_exchange_pocket` (finite one-time physical color swap)
   - `resource_door`
   - `symmetric_entry` (multi-door shared enclosed region)
3. Immutable `AbilityDoorDominanceTracker` enforcing strict No-Late-Skim pruning:
   pure-stat ability doors openable before combat that are skipped are permanently
   declined (never pruned if guarding mandatory progression, seeds, EXP monsters,
   bosses, portals, symmetric entries, or cross-color key pockets).
4. Exact campaign/residual key economy summary (`summarize_campaign_key_economy`).
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Literal, Mapping, Optional, Sequence

from scarlet.live_save import (
    ResidualRoomState,
    ScarletDatabase,
    ScarletResidualState,
)
from scarlet.universal_rules import (
    ABILITY_SEED_SPEC,
    is_allied_unit,
)

# ---------------------------------------------------------------------------
# Authoritative key & door taxonomies
# ---------------------------------------------------------------------------

KEY_ITEM_ID_TO_COLOR: dict[int, str] = {
    1: "yellow",
    2: "blue",
    3: "red",
    4: "green",
}
KEY_COLOR_TO_ITEM_ID: dict[str, int] = {
    "yellow": 1,
    "blue": 2,
    "red": 3,
    "green": 4,
    "y": 1,
    "b": 2,
    "r": 3,
    "g": 4,
    "黄": 1,
    "蓝": 2,
    "红": 3,
    "绿": 4,
    "黄钥匙": 1,
    "蓝钥匙": 2,
    "红钥匙": 3,
    "绿钥匙": 4,
}
KEY_ITEM_ID_TO_NAME: dict[int, str] = {
    1: "黄钥匙",
    2: "蓝钥匙",
    3: "红钥匙",
    4: "绿钥匙",
}

PERMANENT_STAT_CONSUMABLE_TYPES: frozenset[str] = frozenset({
    "ATK",
    "DEF",
    "MDEF",
    "SPD",
    "HPMAX",
    "MPMAX",
    "ALL",
})

# Progression relics, map tools, and unique quest collectibles (`itemType` in {5, 6, 8})
PROGRESSION_ITEM_IDS: frozenset[int] = frozenset({
    5,    # 破损核心
    6,    # 孽罪之冕
    8,    # 破墙镐
    9,    # 冰冻符文
    10,   # 血精石
    11,   # 使魔·斯多葛
    12, 13, 14, 15, 16,
    89, 90, 91, 92, 93, 94, 95, 96, 97,  # 玲珑魂水 tiers
    98,   # 魂水溶剂
    101,  # 永冻冰种
    103,  # 不灭火种
    104,  # 红色血汞齐(完整)
    105,  # 蓝色血汞齐(完整)
})
PROGRESSION_ITEM_TYPES: frozenset[int] = frozenset({4, 5, 6, 8})
BOSS_EXCLUSIVE_SKILLS: frozenset[str] = frozenset({
    "命落终影",
    "长河虚像",
    "凡庸之恶",
    "不灭之躯",
})
BOSS_ENEMY_TYPES: frozenset[int] = frozenset({18, 23})

DoorKind = Literal[
    "mandatory_progression",
    "ability_door",
    "key_exchange_pocket",
    "resource_door",
    "symmetric_entry",
]


def canonical_door_id(room_id: str, door: Mapping[str, Any]) -> str:
    """Build canonical unique door identifier (`<room_id>:<event>` or `<room_id>:<x>,<y>`)."""
    ev = str(door.get("event") or door.get("door_id") or door.get("id") or "").strip()
    rid = str(room_id or "").strip()
    if ev:
        if rid and not ev.startswith(f"{rid}:"):
            return f"{rid}:{ev}"
        return ev
    pos = _extract_pos(door) or (0, 0)
    return f"{rid}:{pos[0]},{pos[1]}" if rid else f"{pos[0]},{pos[1]}"


def canonical_key_name(key_item_id: int, fallback: str = "") -> str:
    """Return authoritative Chinese key name from `check_item_id`, ignoring misnamed Godot events."""
    if key_item_id in KEY_ITEM_ID_TO_NAME:
        return KEY_ITEM_ID_TO_NAME[key_item_id]
    return fallback or f"机关门#{key_item_id}"


def _extract_pos(ev: Mapping[str, Any]) -> Optional[tuple[int, int]]:
    p = ev.get("live_pos") if ev.get("live_pos") is not None else ev.get("pos")
    if isinstance(p, (list, tuple)) and len(p) == 2:
        try:
            return (int(p[0]), int(p[1]))
        except (TypeError, ValueError):
            return None
    if isinstance(p, Mapping) and "x" in p and "y" in p:
        try:
            return (int(p["x"]), int(p["y"]))
        except (TypeError, ValueError):
            return None
    if "x" in ev and "y" in ev:
        try:
            return (int(ev["x"]), int(ev["y"]))
        except (TypeError, ValueError):
            return None
    return None


def _parse_door_key_spec(door: Mapping[str, Any]) -> tuple[int, int, bool]:
    """Return exact `(key_item_id, key_cost, cost_item)` for a door.

    NEVER infers color from Godot event `name` / `event` (31 doors in the real
    dataset have misleading event names such as `yellow_door11` = 3 Red keys!).
    """
    cost_item = bool(door.get("cost_item", True))
    if "check_item_id" in door and door.get("check_item_id") is not None:
        cid = int(door.get("check_item_id") or 0)
    elif "key_item_id" in door and door.get("key_item_id") is not None:
        cid = int(door.get("key_item_id") or 0)
    elif "key_id" in door and door.get("key_id") is not None:
        cid = int(door.get("key_id") or 0)
    elif "key_color" in door or "color" in door:
        raw_c = str(door.get("key_color") or door.get("color") or "").strip().lower()
        cid = KEY_COLOR_TO_ITEM_ID.get(raw_c, 0)
    else:
        cid = 0

    if "check_item_value" in door and door.get("check_item_value") is not None:
        raw_val = int(door.get("check_item_value") or 0)
    elif "key_cost" in door and door.get("key_cost") is not None:
        raw_val = int(door.get("key_cost") or 0)
    elif "cost" in door and door.get("cost") is not None:
        raw_val = int(door.get("cost") or 0)
    else:
        raw_val = 1 if cid in KEY_ITEM_ID_TO_COLOR else 0

    if cid in KEY_ITEM_ID_TO_COLOR:
        cval = max(1, raw_val) if raw_val > 0 else 1
    else:
        cval = max(0, raw_val)
    return cid, cval, cost_item


# ---------------------------------------------------------------------------
# 1. Per-Map Key Color Exchange Policy Registry (F8)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class KeyExchangeRule:
    """Single key exchange conversion rule."""
    give_key_id: int
    give_count: int
    recv_key_id: Optional[int]
    recv_count: int
    recv_gold: int = 0
    repeatable: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "give_key_id": self.give_key_id,
            "give_key_name": KEY_ITEM_ID_TO_NAME.get(self.give_key_id, str(self.give_key_id)),
            "give_count": self.give_count,
            "recv_key_id": self.recv_key_id,
            "recv_key_name": (
                KEY_ITEM_ID_TO_NAME.get(self.recv_key_id, str(self.recv_key_id))
                if self.recv_key_id is not None
                else None
            ),
            "recv_count": self.recv_count,
            "recv_gold": self.recv_gold,
            "repeatable": self.repeatable,
        }


@dataclass
class MapKeyExchangePolicy:
    """Audited per-map key-color exchange policy."""
    map_id: str
    allows_arbitrary_exchange: bool
    npc_room: Optional[str]
    npc_pos: Optional[tuple[int, int]]
    rules: list[KeyExchangeRule] = field(default_factory=list)
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "map_id": self.map_id,
            "allows_arbitrary_exchange": self.allows_arbitrary_exchange,
            "npc_room": self.npc_room,
            "npc_pos": list(self.npc_pos) if self.npc_pos is not None else None,
            "rules": [r.to_dict() for r in self.rules],
            "notes": self.notes,
        }


DEFAULT_ARBITRARY_EXCHANGE_RULES: tuple[KeyExchangeRule, ...] = (
    KeyExchangeRule(
        give_key_id=1,
        give_count=3,
        recv_key_id=2,
        recv_count=1,
        recv_gold=0,
        repeatable=True,
    ),
    KeyExchangeRule(
        give_key_id=2,
        give_count=1,
        recv_key_id=1,
        recv_count=2,
        recv_gold=0,
        repeatable=True,
    ),
)

WITCH_FOREST_KEY_TO_COIN_RULES: tuple[KeyExchangeRule, ...] = (
    KeyExchangeRule(
        give_key_id=1,
        give_count=1,
        recv_key_id=None,
        recv_count=0,
        recv_gold=50,
        repeatable=True,
    ),
    KeyExchangeRule(
        give_key_id=2,
        give_count=1,
        recv_key_id=None,
        recv_count=0,
        recv_gold=150,
        repeatable=True,
    ),
)

# Normalized alias table -> (canonical_map_id, policy_bucket)
# Policy buckets: "clocktower", "juggernaut", "witchforest"
_SPECIAL_MAP_ALIASES: dict[str, tuple[str, str]] = {
    # Clocktower (C4 / M21)
    "c4": ("C4_Clocktower", "clocktower"),
    "c4_clocktower": ("C4_Clocktower", "clocktower"),
    "m21": ("M21_Clocktower", "clocktower"),
    "m21_clocktower": ("M21_Clocktower", "clocktower"),
    "clocktower": ("M21_Clocktower", "clocktower"),
    "幻象钟楼": ("M21_Clocktower", "clocktower"),
    # Juggernaut (C6 / M34)
    "c6": ("C6_Juggernaut", "juggernaut"),
    "c6_juggernaut": ("C6_Juggernaut", "juggernaut"),
    "m34": ("M34_Juggernaut", "juggernaut"),
    "m34_juggernaut": ("M34_Juggernaut", "juggernaut"),
    "juggernaut": ("M34_Juggernaut", "juggernaut"),
    "主宰": ("M34_Juggernaut", "juggernaut"),
    # WitchForest (M15) — key -> copper coin ONLY (NO cross-color exchange)
    "m15": ("M15_WitchForest", "witchforest"),
    "m15_witchforest": ("M15_WitchForest", "witchforest"),
    "witchforest": ("M15_WitchForest", "witchforest"),
    "魔女花园": ("M15_WitchForest", "witchforest"),
}

_CHALLENGE_SHORT_ALIASES: dict[str, str] = {
    "c1": "C1_Relic",
    "c2": "C2_Temple",
    "c3": "C3_AlchemistTower",
    "c4": "C4_Clocktower",
    "c5": "C5_Trials5",
    "c6": "C6_Juggernaut",
}


def _normalize_map_identifier(
    map_id: Any,
    db: Optional[ScarletDatabase] = None,
) -> tuple[str, str]:
    """Return `(canonical_id, lowercase_key)` from an arbitrary map identifier or path."""
    raw = str(map_id or "").strip()
    if not raw:
        return "", ""
    # Strip directory path & `.json` suffix if present
    cleaned = raw.replace("\\", "/")
    if "/" in cleaned:
        cleaned = cleaned.rsplit("/", 1)[-1]
    if cleaned.lower().endswith(".json"):
        cleaned = cleaned[:-5]
    cleaned = cleaned.strip()
    low = cleaned.lower()

    if low in _SPECIAL_MAP_ALIASES:
        return _SPECIAL_MAP_ALIASES[low][0], low
    if low in _CHALLENGE_SHORT_ALIASES:
        return _CHALLENGE_SHORT_ALIASES[low], _CHALLENGE_SHORT_ALIASES[low].lower()

    if db is not None:
        levels = db.index.get("levels", {})
        for cat in ("challenge", "main", "side", "hub"):
            for meta in levels.get(cat, ()):
                mid_str = str(meta.get("id") or "")
                mkey = str(meta.get("mission_key") or "")
                mname = str(meta.get("map_name") or "")
                mission_num = meta.get("mission_id")
                challenge_num = meta.get("challenge_id")
                candidates = {mid_str.lower(), mkey.lower(), mname.lower()}
                if mission_num is not None:
                    candidates.add(f"m{int(mission_num):02d}")
                    candidates.add(f"m{int(mission_num)}")
                if challenge_num is not None:
                    candidates.add(f"c{int(challenge_num)}")
                if low in candidates:
                    return mid_str, mid_str.lower()

    return cleaned, low


def get_map_key_exchange_policy(
    map_id: str,
    db: Optional[ScarletDatabase] = None,
    *,
    exchange_ratios: Optional[Sequence[KeyExchangeRule]] = None,
) -> MapKeyExchangePolicy:
    """Return the audited key-color exchange policy for any of the 44 missions / 50 levels.

    Only `C4_Clocktower`/`M21_Clocktower` (`Clocktower-08`, `(16, 10)`) and
    `C6_Juggernaut`/`M34_Juggernaut` (`Juggernaut-03`, `(8, 2)`) allow arbitrary
    repeatable cross-color (Yellow↔Blue) key exchange. `M15_WitchForest` allows
    surplus key→coin sale only (`allows_arbitrary_exchange=False`). All other 41
    maps, `C1/C2/C3/C5`, and unknown map IDs strictly disallow arbitrary exchange.
    """
    canonical_id, low = _normalize_map_identifier(map_id, db)
    special = _SPECIAL_MAP_ALIASES.get(low) or _SPECIAL_MAP_ALIASES.get(canonical_id.lower())
    custom_rules = list(exchange_ratios) if exchange_ratios is not None else list(DEFAULT_ARBITRARY_EXCHANGE_RULES)

    if special is not None:
        resolved_id, bucket = special
        out_id = canonical_id if canonical_id.lower() in _SPECIAL_MAP_ALIASES else resolved_id
        if bucket == "clocktower":
            return MapKeyExchangePolicy(
                map_id=out_id,
                allows_arbitrary_exchange=True,
                npc_room="Clocktower-08",
                npc_pos=(16, 10),
                rules=custom_rules,
                notes="幻象钟楼 Clocktower-08 (16,10) 存在可重复黄↔蓝钥匙兑换事件（需实际可达后使用）。",
            )
        if bucket == "juggernaut":
            return MapKeyExchangePolicy(
                map_id=out_id,
                allows_arbitrary_exchange=True,
                npc_room="Juggernaut-03",
                npc_pos=(8, 2),
                rules=custom_rules,
                notes="主宰 Juggernaut-03 (8,2) 存在可重复黄↔蓝钥匙兑换事件（需实际可达后使用）。",
            )
        if bucket == "witchforest":
            return MapKeyExchangePolicy(
                map_id=out_id,
                allows_arbitrary_exchange=False,
                npc_room="WitchForest-house",
                npc_pos=(7, 11),
                rules=list(WITCH_FOREST_KEY_TO_COIN_RULES),
                notes="魔女花园 WitchForest-house (7,11) 仅支持富余黄/蓝钥匙换铜币，不能跨色互换钥匙。",
            )

    return MapKeyExchangePolicy(
        map_id=canonical_id or str(map_id or ""),
        allows_arbitrary_exchange=False,
        npc_room=None,
        npc_pos=None,
        rules=[],
        notes="本地图无通用钥匙兑换处，各色钥匙严格分色计费（仅限地图内有限一次性换色口袋）。",
    )


# ---------------------------------------------------------------------------
# 2. Frontier Door Classification (F7)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class DoorClassification:
    """Semantic classification of a single frontier or static door."""
    door_id: str
    kind: DoorKind
    stat_gain_summary: dict[str, int] = field(default_factory=dict)
    key_pocket_delta: dict[int, int] = field(default_factory=dict)
    key_item_id: int = 0
    key_cost: int = 0
    cost_item: bool = True
    guards_progression: bool = False
    guards_seed: bool = False
    guards_exp_monster: bool = False
    guards_boss: bool = False
    guards_portal: bool = False
    sibling_door_ids: tuple[str, ...] = ()
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "door_id": self.door_id,
            "kind": self.kind,
            "stat_gain_summary": dict(self.stat_gain_summary),
            "key_pocket_delta": {int(k): int(v) for k, v in self.key_pocket_delta.items()},
            "key_item_id": self.key_item_id,
            "key_cost": self.key_cost,
            "cost_item": self.cost_item,
            "guards_progression": self.guards_progression,
            "guards_seed": self.guards_seed,
            "guards_exp_monster": self.guards_exp_monster,
            "guards_boss": self.guards_boss,
            "guards_portal": self.guards_portal,
            "sibling_door_ids": list(self.sibling_door_ids),
            "reason": self.reason,
        }


_DEFAULT_CODICES_CACHE: Optional[tuple[dict[str, Any], dict[str, Any]]] = None


def _get_default_codices() -> tuple[dict[str, Any], dict[str, Any]]:
    """Lazily load and cache `(enemies_codex, items_codex)` from `ScarletDatabase()`."""
    global _DEFAULT_CODICES_CACHE
    if _DEFAULT_CODICES_CACHE is None:
        try:
            db = ScarletDatabase()
            enemies = db.get_codex("enemies").get("entries", {}) or {}
            items = db.get_codex("items").get("entries", {}) or {}
            _DEFAULT_CODICES_CACHE = (enemies, items)
        except Exception:
            _DEFAULT_CODICES_CACHE = ({}, {})
    return _DEFAULT_CODICES_CACHE


def _ensure_codices(
    enemies_codex: Optional[Mapping[str, Any]],
    items_codex: Optional[Mapping[str, Any]],
) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
    """Fill missing enemy/item codices from the lazily cached default database."""
    if enemies_codex is not None and items_codex is not None:
        return enemies_codex, items_codex
    def_enemies, def_items = _get_default_codices()
    return (
        enemies_codex if enemies_codex is not None else def_enemies,
        items_codex if items_codex is not None else def_items,
    )


@dataclass(frozen=True)
class DoorRoomContext:
    """Optional zero-overhead typed room context for `route_advisor` and `advisor` callers."""
    room_id: str
    static_room: Mapping[str, Any]
    residual_room: Optional[ResidualRoomState] = None
    reachable_tiles: Optional[frozenset[tuple[int, int]]] = None
    entry_positions: tuple[tuple[int, int], ...] = ()
    enemies_codex: Optional[Mapping[str, Any]] = None
    items_codex: Optional[Mapping[str, Any]] = None
    cleared_positions: frozenset[tuple[int, int]] = frozenset()
    opened_door_positions: frozenset[tuple[int, int]] = frozenset()
    difficulty: int = 1


@dataclass(frozen=True)
class _NormalizedDoorRoom:
    room_id: str
    target_door: dict[str, Any]
    target_door_id: str
    width: int
    height: int
    blocked: frozenset[tuple[int, int]]
    doors: tuple[dict[str, Any], ...]
    monsters: tuple[dict[str, Any], ...]
    items: tuple[dict[str, Any], ...]
    consumables: tuple[dict[str, Any], ...]
    teleports: tuple[dict[str, Any], ...]
    specials: tuple[dict[str, Any], ...]
    reachable_exterior: Optional[frozenset[tuple[int, int]]] = None
    entry_positions: tuple[tuple[int, int], ...] = ()
    explicit_behind: Optional[dict[str, Any]] = None
    enemies_codex: Optional[Mapping[str, Any]] = None
    items_codex: Optional[Mapping[str, Any]] = None


def _is_boss_monster(
    monster: Mapping[str, Any],
    enemies_codex: Optional[Mapping[str, Any]] = None,
) -> bool:
    if bool(monster.get("is_boss")):
        return True
    skills = monster.get("skills") or {}
    if isinstance(skills, Mapping):
        if any(s in BOSS_EXCLUSIVE_SKILLS for s in skills.keys()):
            return True
    elif isinstance(skills, (list, tuple, set, frozenset)):
        if any(str(s) in BOSS_EXCLUSIVE_SKILLS for s in skills):
            return True
    raw_skills = monster.get("raw_skills")
    if isinstance(raw_skills, str) and any(s in raw_skills for s in BOSS_EXCLUSIVE_SKILLS):
        return True
    if enemies_codex:
        eid = monster.get("enemy_id")
        if eid is not None:
            entry = enemies_codex.get(str(eid))
            if isinstance(entry, Mapping):
                if int(entry.get("enemyLevel", 0) or 0) >= 100:
                    return True
                etypes = entry.get("enemyType") or ()
                if isinstance(etypes, (list, tuple, set)) and any(int(t) in BOSS_ENEMY_TYPES for t in etypes):
                    return True
    return False


def _is_progression_item(
    item: Mapping[str, Any],
    items_codex: Optional[Mapping[str, Any]] = None,
) -> tuple[bool, bool]:
    """Return `(is_seed, is_progression_relic_or_tool)`."""
    iid = int(item.get("item_id", 0) or 0)
    is_seed = bool(item.get("is_ability_seed")) or iid in ABILITY_SEED_SPEC
    if is_seed:
        return True, True
    if bool(item.get("is_progression")) or bool(item.get("guards_progression")):
        return False, True
    if iid in KEY_ITEM_ID_TO_COLOR:
        return False, False
    if iid in PROGRESSION_ITEM_IDS:
        return False, True
    if items_codex and iid > 0:
        entry = items_codex.get(str(iid))
        if isinstance(entry, Mapping):
            itype = int(entry.get("itemType", 0) or 0)
            if itype == 4:
                return True, True
            if itype in PROGRESSION_ITEM_TYPES:
                return False, True
    return False, False


def _dedup_doors(doors: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[str, Optional[tuple[int, int]]]] = set()
    out: list[dict[str, Any]] = []
    for d in doors:
        ev = str(d.get("event") or d.get("door_id") or d.get("id") or "")
        pos = _extract_pos(d)
        key = (ev, pos)
        if key in seen:
            continue
        seen.add(key)
        out.append(dict(d))
    return out


def _door_matches_id(door_id: Any, room_id: str, door: Mapping[str, Any]) -> bool:
    target = str(door_id).strip()
    if not target:
        return False
    ev = str(door.get("event") or door.get("door_id") or door.get("id") or door.get("name") or "").strip()
    pos = _extract_pos(door)
    cands = {ev}
    if room_id and ev:
        cands.add(f"{room_id}:{ev}")
        cands.add(f"{room_id}/{ev}")
    if pos is not None:
        cands.add(f"{pos[0]},{pos[1]}")
        cands.add(f"({pos[0]},{pos[1]})")
        if room_id:
            cands.add(f"{room_id}:{pos[0]},{pos[1]}")
            cands.add(f"{room_id}:({pos[0]},{pos[1]})")
    if "eid" in door:
        cands.add(str(door["eid"]))
    return target in cands


def _split_pickups(pickups: Iterable[Mapping[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    items: list[dict[str, Any]] = []
    consumables: list[dict[str, Any]] = []
    for p in pickups:
        if "item_id" in p or "is_ability_seed" in p or "key_id" in p or "key_color" in p:
            it = dict(p)
            if "item_id" not in it:
                if "key_id" in it:
                    it["item_id"] = int(it["key_id"])
                elif "key_color" in it:
                    it["item_id"] = KEY_COLOR_TO_ITEM_ID.get(str(it["key_color"]).lower(), 0)
            items.append(it)
        elif "type" in p or "stat" in p:
            c = dict(p)
            if "type" not in c and "stat" in c:
                c["type"] = str(c["stat"]).upper()
            consumables.append(c)
    return items, consumables


def _parse_grid_obstacles(
    ctx: Mapping[str, Any],
) -> tuple[int, int, set[tuple[int, int]], list[tuple[int, int]]]:
    """Parse `grid` (ASCII `list[str]` or `list[list[int]]`) or `wall_cells`/`water_cells`."""
    blocked: set[tuple[int, int]] = set()
    grid_entries: list[tuple[int, int]] = []
    grid = ctx.get("grid")
    if isinstance(grid, (list, tuple)):
        height = len(grid)
        width = max((len(row) for row in grid if isinstance(row, (str, list, tuple))), default=0)
        entity_positions: set[tuple[int, int]] = set()
        for key in (
            "items",
            "teleports",
            "portals",
            "stairs",
            "exits",
            "monsters",
            "enemies",
            "specials",
            "consumables",
            "pickups",
            "doors",
        ):
            for ev in ctx.get(key) or ():
                if isinstance(ev, Mapping):
                    ep = _extract_pos(ev)
                    if ep is not None:
                        entity_positions.add(ep)

        explicit_starts: list[tuple[int, int]] = []
        s_starts: list[tuple[int, int]] = []
        for y, row in enumerate(grid):
            if isinstance(row, str):
                for x, ch in enumerate(row):
                    if ch in ("#", "~", "W", "X"):
                        blocked.add((x, y))
                    elif ch in ("P", "@"):
                        explicit_starts.append((x, y))
                    elif ch == "S":
                        s_starts.append((x, y))
            elif isinstance(row, (list, tuple)):
                for x, cell in enumerate(row):
                    if isinstance(cell, (int, bool)) and int(cell) != 0:
                        blocked.add((x, y))
                    elif isinstance(cell, str) and cell in ("#", "~", "W", "X"):
                        blocked.add((x, y))
                    elif isinstance(cell, str) and cell in ("P", "@"):
                        explicit_starts.append((x, y))
                    elif isinstance(cell, str) and cell == "S":
                        s_starts.append((x, y))
        if explicit_starts:
            grid_entries.extend(explicit_starts)
        else:
            grid_entries.extend(p for p in s_starts if p not in entity_positions)
        return width, height, blocked, grid_entries

    width = int(ctx["width"]) if ctx.get("width") is not None else 25
    height = int(ctx["height"]) if ctx.get("height") is not None else 15
    for layer in ("wall_cells", "water_cells", "walls", "blocked"):
        raw_cells = ctx.get(layer) or ()
        for cell in raw_cells:
            if isinstance(cell, (list, tuple)) and len(cell) == 2:
                x, y = int(cell[0]), int(cell[1])
                if 0 <= x < width and 0 <= y < height:
                    blocked.add((x, y))
    return width, height, blocked, grid_entries


def _adapt_from_dict(
    door_id: Any,
    ctx: Mapping[str, Any],
    *,
    fallback_room_id: str = "",
    extra_entries: Sequence[tuple[int, int]] = (),
    enemies_codex: Optional[Mapping[str, Any]] = None,
    items_codex: Optional[Mapping[str, Any]] = None,
    fallback_difficulty: Optional[int] = None,
) -> Optional[_NormalizedDoorRoom]:
    # Resolve codices if `db` is attached, falling back lazily to default ScarletDatabase codices
    db = ctx.get("db")
    if enemies_codex is None and isinstance(ctx.get("enemies_codex"), Mapping):
        enemies_codex = ctx["enemies_codex"]
    if items_codex is None and isinstance(ctx.get("items_codex"), Mapping):
        items_codex = ctx["items_codex"]
    if db is not None and hasattr(db, "get_codex"):
        if enemies_codex is None:
            enemies_codex = db.get_codex("enemies").get("entries", {})
        if items_codex is None:
            items_codex = db.get_codex("items").get("entries", {})
    enemies_codex, items_codex = _ensure_codices(enemies_codex, items_codex)

    if ctx.get("difficulty") is not None:
        eff_diff = int(ctx["difficulty"])
    elif fallback_difficulty is not None:
        eff_diff = int(fallback_difficulty)
    else:
        eff_diff = 1

    # 1. Explicit static_room + residual_room wrapper dict
    if "static_room" in ctx and isinstance(ctx["static_room"], Mapping):
        rroom = ctx.get("residual_room")
        rid = str(ctx.get("room_id") or ctx["static_room"].get("room_id") or fallback_room_id)
        reach = ctx.get("reachable_tiles")
        reach_set = frozenset((int(p[0]), int(p[1])) for p in reach) if reach is not None else None
        entries: list[tuple[int, int]] = list(extra_entries)
        for k in ("player_pos", "start_pos", "hero_pos"):
            p = _extract_pos({"pos": ctx.get(k)}) if ctx.get(k) is not None else None
            if p is not None:
                entries.append(p)
        for k in ("entry_positions", "entries"):
            for ep in ctx.get(k) or ():
                if isinstance(ep, (list, tuple)) and len(ep) == 2:
                    entries.append((int(ep[0]), int(ep[1])))
        dctx = DoorRoomContext(
            room_id=rid,
            static_room=ctx["static_room"],
            residual_room=rroom if isinstance(rroom, ResidualRoomState) else None,
            reachable_tiles=reach_set,
            entry_positions=tuple(dict.fromkeys(entries)),
            enemies_codex=enemies_codex,
            items_codex=items_codex,
            difficulty=eff_diff,
        )
        return _adapt_from_door_room_context(door_id, dctx)

    # 2. Full campaign dict containing `"rooms": {...}`
    if "rooms" in ctx and isinstance(ctx["rooms"], Mapping):
        rooms_map = ctx["rooms"]
        did_str = str(door_id).strip()
        init_st = ctx.get("initial_state") if isinstance(ctx.get("initial_state"), Mapping) else {}
        start_map = str(init_st.get("start_map") or ctx.get("start_map") or "")
        start_pos_raw = init_st.get("start_pos") or ctx.get("start_pos")
        start_pos = (
            (int(start_pos_raw[0]), int(start_pos_raw[1]))
            if isinstance(start_pos_raw, (list, tuple)) and len(start_pos_raw) == 2
            else None
        )

        def _incoming_entries_for(target_rid: str) -> tuple[tuple[int, int], ...]:
            ent_list: list[tuple[int, int]] = []
            if start_pos is not None and target_rid == start_map:
                ent_list.append(start_pos)
            for other_rm in rooms_map.values():
                if not isinstance(other_rm, Mapping):
                    continue
                for tp in other_rm.get("teleports") or ():
                    if not isinstance(tp, Mapping):
                        continue
                    tmap = str(tp.get("target_map") or tp.get("target_room") or "")
                    tpos = tp.get("target_pos")
                    if tmap == target_rid and isinstance(tpos, (list, tuple)) and len(tpos) == 2:
                        ent_list.append((int(tpos[0]), int(tpos[1])))
            return tuple(dict.fromkeys(ent_list))

        # Prefix match ("RoomId:event" or "RoomId/event")
        for sep in (":", "/"):
            if sep in did_str:
                prefix, rest = did_str.split(sep, 1)
                if prefix in rooms_map and isinstance(rooms_map[prefix], Mapping):
                    return _adapt_from_dict(
                        rest,
                        rooms_map[prefix],
                        fallback_room_id=prefix,
                        extra_entries=_incoming_entries_for(prefix),
                        enemies_codex=enemies_codex,
                        items_codex=items_codex,
                        fallback_difficulty=eff_diff,
                    )
        # Scan rooms (prefer start_map first)
        ordered_rids = ([start_map] if start_map in rooms_map else []) + [
            r for r in rooms_map.keys() if r != start_map
        ]
        for rid in ordered_rids:
            rm = rooms_map[rid]
            if not isinstance(rm, Mapping):
                continue
            for d in rm.get("doors") or ():
                if _door_matches_id(did_str, str(rid), d):
                    return _adapt_from_dict(
                        did_str,
                        rm,
                        fallback_room_id=str(rid),
                        extra_entries=_incoming_entries_for(str(rid)),
                        enemies_codex=enemies_codex,
                        items_codex=items_codex,
                        fallback_difficulty=eff_diff,
                    )
        return None

    rid = str(ctx.get("room_id") or fallback_room_id or "")

    # 3. Fast-path gridless synthetic dict with explicit behind-door contents
    explicit_keys = (
        "behind",
        "contents",
        "behind_consumables",
        "behind_items",
        "behind_monsters",
        "behind_teleports",
        "behind_portals",
        "behind_specials",
        "behind_doors",
        "sibling_doors",
        "sibling_door_ids",
    )
    has_grid_data = any(k in ctx for k in ("grid", "wall_cells", "walls", "blocked", "water_cells"))
    if any(k in ctx for k in explicit_keys) and not has_grid_data:
        target_door: Optional[dict[str, Any]] = None
        if isinstance(ctx.get("door"), Mapping):
            target_door = dict(ctx["door"])
        elif isinstance(ctx.get("doors"), (list, tuple)):
            for d in ctx["doors"]:
                if isinstance(d, Mapping) and _door_matches_id(door_id, rid, d):
                    target_door = dict(d)
                    break
            if target_door is None and len(ctx["doors"]) == 1 and isinstance(ctx["doors"][0], Mapping):
                if not str(door_id).strip() or _door_matches_id(door_id, rid, ctx["doors"][0]):
                    target_door = dict(ctx["doors"][0])
        elif "check_item_id" in ctx or "key_item_id" in ctx or "key_color" in ctx:
            target_door = dict(ctx)
        if target_door is None:
            return None

        behind_block = ctx.get("behind") or ctx.get("contents") or {}
        if not isinstance(behind_block, Mapping):
            behind_block = {}

        cons = list(ctx.get("behind_consumables") or behind_block.get("consumables") or ())
        items = list(ctx.get("behind_items") or behind_block.get("items") or ())
        raw_pickups = ctx.get("behind_pickups") or behind_block.get("pickups") or ()
        if raw_pickups:
            p_items, p_cons = _split_pickups(raw_pickups)
            items.extend(p_items)
            cons.extend(p_cons)
        raw_mons = list(
            ctx.get("behind_monsters")
            or behind_block.get("monsters")
            or behind_block.get("enemies")
            or ()
        )
        mons = [dict(m) for m in raw_mons if not is_allied_unit(m.get("skills") or ())]
        tps = list(
            ctx.get("behind_teleports")
            or ctx.get("behind_portals")
            or behind_block.get("teleports")
            or behind_block.get("portals")
            or behind_block.get("stairs")
            or behind_block.get("exits")
            or ()
        )
        specs = list(ctx.get("behind_specials") or behind_block.get("specials") or ())
        inner_doors = list(ctx.get("behind_doors") or behind_block.get("inner_doors") or ())
        sibs_raw = (
            ctx.get("sibling_door_ids")
            or ctx.get("sibling_doors")
            or behind_block.get("sibling_door_ids")
            or behind_block.get("sibling_doors")
            or ()
        )
        sib_ids: list[str] = []
        for s in sibs_raw:
            if isinstance(s, Mapping):
                sib_ids.append(canonical_door_id(rid, s))
            elif s:
                sib_ids.append(str(s))

        tdid = canonical_door_id(rid, target_door) if ("event" in target_door or "pos" in target_door) else str(door_id)
        return _NormalizedDoorRoom(
            room_id=rid,
            target_door=target_door,
            target_door_id=tdid,
            width=0,
            height=0,
            blocked=frozenset(),
            doors=(target_door,),
            monsters=tuple(mons),
            items=tuple(dict(i) for i in items),
            consumables=tuple(dict(c) for c in cons),
            teleports=tuple(dict(t) for t in tps),
            specials=tuple(dict(s) for s in specs),
            explicit_behind={
                "monsters": mons,
                "items": [dict(i) for i in items],
                "consumables": [dict(c) for c in cons],
                "teleports": [dict(t) for t in tps],
                "specials": [dict(s) for s in specs],
                "inner_doors": [dict(d) for d in inner_doors],
                "sibling_door_ids": tuple(dict.fromkeys(s for s in sib_ids if s != tdid)),
            },
            enemies_codex=enemies_codex,
            items_codex=items_codex,
        )

    # 4. Raw room dict or grid-based synthetic room dict
    width, height, blocked, grid_entries = _parse_grid_obstacles(ctx)
    opened_set: set[str] = {str(x) for x in (ctx.get("opened_doors") or ())}
    cleared_set: set[str] = {str(x) for x in (ctx.get("cleared_events") or ())}

    raw_doors = _dedup_doors(ctx.get("doors") or ())
    doors: list[dict[str, Any]] = []
    target_door = None
    for d in raw_doors:
        if d.get("easy_only") and eff_diff >= 1:
            continue
        ev_name = str(d.get("event") or d.get("door_id") or d.get("id") or "")
        if ev_name in opened_set or ev_name in cleared_set:
            continue
        p = _extract_pos(d)
        if p is None or not (0 <= p[0] < width and 0 <= p[1] < height):
            continue
        doors.append(d)
        if target_door is None and _door_matches_id(door_id, rid, d):
            target_door = d

    if target_door is None:
        return None

    # Carve teleports out of walls (matching Godot archway tiles)
    tps_raw = (
        ctx.get("teleports")
        or ctx.get("portals")
        or ctx.get("stairs")
        or ctx.get("exits")
        or ()
    )
    teleports: list[dict[str, Any]] = []
    for tp in tps_raw:
        p = _extract_pos(tp)
        if p is not None and 0 <= p[0] < width and 0 <= p[1] < height:
            blocked.discard(p)
            teleports.append(dict(tp))

    # Filter monsters (allied units are non-hostile impassable tiles)
    mons_raw = ctx.get("monsters") or ctx.get("enemies") or ()
    monsters: list[dict[str, Any]] = []
    for m in mons_raw:
        if m.get("easy_only") and eff_diff >= 1:
            continue
        ev_name = str(m.get("event") or "")
        if ev_name and ev_name in cleared_set:
            continue
        p = _extract_pos(m)
        if p is None or not (0 <= p[0] < width and 0 <= p[1] < height):
            continue
        if is_allied_unit(m.get("skills") or ()):
            blocked.add(p)
            continue
        monsters.append(dict(m))

    items_list: list[dict[str, Any]] = [
        dict(i)
        for i in (ctx.get("items") or ())
        if not (i.get("easy_only") and eff_diff >= 1)
        and str(i.get("event") or "") not in cleared_set
    ]
    cons_list: list[dict[str, Any]] = [
        dict(c)
        for c in (ctx.get("consumables") or ())
        if not (c.get("easy_only") and eff_diff >= 1)
        and str(c.get("event") or "") not in cleared_set
    ]
    if ctx.get("pickups"):
        p_items, p_cons = _split_pickups(ctx["pickups"])
        items_list.extend(p_items)
        cons_list.extend(p_cons)

    items_valid = [
        i for i in items_list
        if (p := _extract_pos(i)) is not None and 0 <= p[0] < width and 0 <= p[1] < height
    ]
    cons_valid = [
        c for c in cons_list
        if (p := _extract_pos(c)) is not None and 0 <= p[0] < width and 0 <= p[1] < height
    ]
    specials_valid = [
        dict(s)
        for s in (ctx.get("specials") or ())
        if (p := _extract_pos(s)) is not None and 0 <= p[0] < width and 0 <= p[1] < height
    ]

    entries_list: list[tuple[int, int]] = list(grid_entries)
    entries_list.extend(extra_entries)
    for k in ("player_pos", "start_pos", "hero_pos"):
        raw_p = ctx.get(k)
        if isinstance(raw_p, (list, tuple)) and len(raw_p) == 2:
            entries_list.append((int(raw_p[0]), int(raw_p[1])))
    for k in ("entry_positions", "entries"):
        for ep in ctx.get(k) or ():
            if isinstance(ep, (list, tuple)) and len(ep) == 2:
                entries_list.append((int(ep[0]), int(ep[1])))
    valid_entries = tuple(
        dict.fromkeys(p for p in entries_list if 0 <= p[0] < width and 0 <= p[1] < height)
    )
    for ep in valid_entries:
        blocked.discard(ep)

    reach_raw = ctx.get("reachable_tiles")
    reach_set: Optional[frozenset[tuple[int, int]]] = None
    if reach_raw is not None:
        reach_set = frozenset(
            (int(p[0]), int(p[1]))
            for p in reach_raw
            if isinstance(p, (list, tuple)) and len(p) == 2 and 0 <= int(p[0]) < width and 0 <= int(p[1]) < height
        )

    tdid = canonical_door_id(rid, target_door)
    return _NormalizedDoorRoom(
        room_id=rid,
        target_door=target_door,
        target_door_id=tdid,
        width=width,
        height=height,
        blocked=frozenset(blocked),
        doors=tuple(doors),
        monsters=tuple(monsters),
        items=tuple(items_valid),
        consumables=tuple(cons_valid),
        teleports=tuple(teleports),
        specials=tuple(specials_valid),
        reachable_exterior=reach_set,
        entry_positions=valid_entries,
        enemies_codex=enemies_codex,
        items_codex=items_codex,
    )


def _adapt_from_door_room_context(
    door_id: Any,
    dctx: DoorRoomContext,
) -> Optional[_NormalizedDoorRoom]:
    sroom = dctx.static_room
    rroom = dctx.residual_room
    rid = dctx.room_id or str(sroom.get("room_id") or "")
    width = int(sroom["width"]) if sroom.get("width") is not None else 25
    height = int(sroom["height"]) if sroom.get("height") is not None else 15
    eff_diff = int(dctx.difficulty)
    enemies_codex, items_codex = _ensure_codices(dctx.enemies_codex, dctx.items_codex)

    blocked: set[tuple[int, int]] = set()
    for layer in ("wall_cells", "water_cells"):
        for cell in sroom.get(layer, ()):
            if isinstance(cell, (list, tuple)) and len(cell) == 2:
                x, y = int(cell[0]), int(cell[1])
                if 0 <= x < width and 0 <= y < height:
                    blocked.add((x, y))

    src_tps = rroom.teleports if rroom is not None else sroom.get("teleports", ())
    teleports: list[dict[str, Any]] = []
    for tp in src_tps:
        p = _extract_pos(tp)
        if p is not None and 0 <= p[0] < width and 0 <= p[1] < height:
            blocked.discard(p)
            teleports.append(dict(tp))

    for ep in dctx.entry_positions:
        if 0 <= ep[0] < width and 0 <= ep[1] < height:
            blocked.discard(ep)

    src_doors = rroom.doors if rroom is not None else sroom.get("doors", ())
    doors: list[dict[str, Any]] = []
    target_door: Optional[dict[str, Any]] = None
    for d in _dedup_doors(src_doors):
        if rroom is None and eff_diff >= 1 and d.get("easy_only"):
            continue
        p = _extract_pos(d)
        if p is None or not (0 <= p[0] < width and 0 <= p[1] < height):
            continue
        if p in dctx.opened_door_positions:
            continue
        doors.append(d)
        if target_door is None and _door_matches_id(door_id, rid, d):
            target_door = d

    if target_door is None:
        return None

    src_mons = rroom.monsters if rroom is not None else sroom.get("monsters", ())
    monsters: list[dict[str, Any]] = []
    for m in src_mons:
        if rroom is None and eff_diff >= 1 and m.get("easy_only"):
            continue
        p = _extract_pos(m)
        if p is None or not (0 <= p[0] < width and 0 <= p[1] < height):
            continue
        if is_allied_unit(m.get("skills") or ()):
            blocked.add(p)
            continue
        if p in dctx.cleared_positions:
            continue
        monsters.append(dict(m))

    src_items = rroom.items if rroom is not None else sroom.get("items", ())
    items = [
        dict(i)
        for i in src_items
        if (rroom is not None or eff_diff < 1 or not i.get("easy_only"))
        and (p := _extract_pos(i)) is not None
        and 0 <= p[0] < width
        and 0 <= p[1] < height
        and p not in dctx.cleared_positions
    ]

    src_cons = rroom.consumables if rroom is not None else sroom.get("consumables", ())
    consumables = [
        dict(c)
        for c in src_cons
        if (rroom is not None or eff_diff < 1 or not c.get("easy_only"))
        and (p := _extract_pos(c)) is not None
        and 0 <= p[0] < width
        and 0 <= p[1] < height
        and p not in dctx.cleared_positions
    ]

    src_specs = rroom.specials if rroom is not None else sroom.get("specials", ())
    specials = [
        dict(s)
        for s in src_specs
        if (p := _extract_pos(s)) is not None
        and 0 <= p[0] < width
        and 0 <= p[1] < height
    ]

    return _NormalizedDoorRoom(
        room_id=rid,
        target_door=target_door,
        target_door_id=canonical_door_id(rid, target_door),
        width=width,
        height=height,
        blocked=frozenset(blocked),
        doors=tuple(doors),
        monsters=tuple(monsters),
        items=tuple(items),
        consumables=tuple(consumables),
        teleports=tuple(teleports),
        specials=tuple(specials),
        reachable_exterior=dctx.reachable_tiles,
        entry_positions=tuple(p for p in dctx.entry_positions if 0 <= p[0] < width and 0 <= p[1] < height),
        enemies_codex=enemies_codex,
        items_codex=items_codex,
    )


def _adapt_from_route_env(
    door_id: Any,
    env: Any,
    state: Any = None,
) -> Optional[_NormalizedDoorRoom]:
    """Adapt `(ResidualRouteEnv, Optional[SimState])` without importing `route_advisor`."""
    st = state if state is not None else getattr(env, "initial_state", None)
    done_mask = int(getattr(st, "done_mask", 0) or 0)
    blocker_mask = int(getattr(st, "blocker_mask", 0) or 0)

    target_ev = None
    # Direct integer eid match
    if isinstance(door_id, int) or (isinstance(door_id, str) and door_id.isdigit()):
        eid = int(door_id)
        if 0 <= eid < len(env.events) and env.events[eid].kind == "door":
            target_ev = env.events[eid]
    if target_ev is None:
        for ev in env.events:
            if ev.kind == "door" and _door_matches_id(door_id, ev.room_id, ev.raw):
                target_ev = ev
                break
    if target_ev is None:
        return None

    rid = target_ev.room_id
    sroom = env.level_data.get("rooms", {}).get(rid)
    rroom = env.residual.rooms.get(rid)
    if sroom is None:
        return None

    cleared_pos: set[tuple[int, int]] = set()
    opened_doors: set[tuple[int, int]] = set()
    for ev in env.events:
        if ev.room_id != rid:
            continue
        if ev.kind == "door" and (blocker_mask & (1 << ev.eid)):
            opened_doors.add(ev.pos)
        elif ev.kind != "door" and (done_mask & (1 << ev.eid)):
            cleared_pos.add(ev.pos)

    entries: list[tuple[int, int]] = []
    if rid == env.start_room:
        entries.append(env.start_pos)
    for in_pos in getattr(env, "_incoming_tp_pos", {}).get(rid, ()):
        entries.append(in_pos)

    enemies_codex = env.db.get_codex("enemies").get("entries", {}) if hasattr(env, "db") else None
    items_codex = env.db.get_codex("items").get("entries", {}) if hasattr(env, "db") else None
    snap = getattr(getattr(env, "residual", None), "snapshot", None)
    eff_diff = int(getattr(snap, "difficulty", 1)) if snap is not None else 1
    dctx = DoorRoomContext(
        room_id=rid,
        static_room=sroom,
        residual_room=rroom,
        entry_positions=tuple(dict.fromkeys(entries)),
        enemies_codex=enemies_codex,
        items_codex=items_codex,
        cleared_positions=frozenset(cleared_pos),
        opened_door_positions=frozenset(opened_doors),
        difficulty=eff_diff,
    )
    return _adapt_from_door_room_context(canonical_door_id(rid, target_ev.raw), dctx)


def _adapt_room_context(door_id: Any, room_context: Any) -> Optional[_NormalizedDoorRoom]:
    if room_context is None:
        return None
    if isinstance(room_context, DoorRoomContext):
        return _adapt_from_door_room_context(door_id, room_context)
    # `(ResidualRouteEnv, SimState)` tuple
    if (
        isinstance(room_context, tuple)
        and len(room_context) == 2
        and hasattr(room_context[0], "events")
        and hasattr(room_context[0], "level_data")
    ):
        return _adapt_from_route_env(door_id, room_context[0], room_context[1])
    # `ResidualRouteEnv` directly
    if hasattr(room_context, "events") and hasattr(room_context, "level_data") and hasattr(room_context, "residual"):
        return _adapt_from_route_env(door_id, room_context, None)
    # `ScarletResidualState` directly
    if isinstance(room_context, ScarletResidualState):
        if not room_context.level_file:
            return None
        db = ScarletDatabase()
        level_data = db.load_level(room_context.level_file)
        static_rooms = level_data.get("rooms", {})
        did_str = str(door_id).strip()
        # Try matching room prefix or current_room first
        ordered = []
        if ":" in did_str:
            p = did_str.split(":", 1)[0]
            if p in room_context.rooms:
                ordered.append(p)
        if room_context.snapshot.room_id in room_context.rooms and room_context.snapshot.room_id not in ordered:
            ordered.append(room_context.snapshot.room_id)
        for r in room_context.rooms:
            if r not in ordered:
                ordered.append(r)
        enemies_codex = db.get_codex("enemies").get("entries", {})
        items_codex = db.get_codex("items").get("entries", {})
        for rid in ordered:
            sroom = static_rooms.get(rid)
            rroom = room_context.rooms.get(rid)
            if sroom is None or rroom is None:
                continue
            if any(_door_matches_id(did_str, rid, d) for d in rroom.doors):
                entries = (room_context.snapshot.pos,) if rid == room_context.snapshot.room_id else ()
                reach = (
                    frozenset(room_context.reachable_tiles_in_room)
                    if rid == room_context.snapshot.room_id and room_context.reachable_tiles_in_room
                    else None
                )
                return _adapt_from_door_room_context(
                    did_str,
                    DoorRoomContext(
                        room_id=rid,
                        static_room=sroom,
                        residual_room=rroom,
                        reachable_tiles=reach,
                        entry_positions=entries,
                        enemies_codex=enemies_codex,
                        items_codex=items_codex,
                        difficulty=int(room_context.snapshot.difficulty),
                    ),
                )
        return None
    # Dict with `"env"`
    if isinstance(room_context, Mapping) and "env" in room_context and hasattr(room_context["env"], "events"):
        return _adapt_from_route_env(door_id, room_context["env"], room_context.get("state"))
    if isinstance(room_context, Mapping):
        return _adapt_from_dict(door_id, room_context)
    return None


def _active_bounds(norm: _NormalizedDoorRoom) -> tuple[int, int, int, int]:
    """Compute active bounding box matching `route_advisor.py` (blocks outer void wrap)."""
    all_pts: list[tuple[int, int]] = list(norm.blocked)
    for col in (norm.doors, norm.monsters, norm.items, norm.consumables, norm.teleports, norm.specials):
        for ev in col:
            p = _extract_pos(ev)
            if p is not None:
                all_pts.append(p)
    all_pts.extend(norm.entry_positions)
    if norm.reachable_exterior:
        all_pts.extend(norm.reachable_exterior)
    if not all_pts:
        return 0, norm.width - 1, 0, norm.height - 1
    xs = [p[0] for p in all_pts if 0 <= p[0] < norm.width]
    ys = [p[1] for p in all_pts if 0 <= p[1] < norm.height]
    if not xs or not ys:
        return 0, norm.width - 1, 0, norm.height - 1
    return min(xs), max(xs), min(ys), max(ys)


def _flood_component(
    start: tuple[int, int],
    *,
    min_x: int,
    max_x: int,
    min_y: int,
    max_y: int,
    impassable: set[tuple[int, int]],
) -> set[tuple[int, int]]:
    if start in impassable or not (min_x <= start[0] <= max_x and min_y <= start[1] <= max_y):
        return set()
    vis: set[tuple[int, int]] = {start}
    q: deque[tuple[int, int]] = deque([start])
    while q:
        x, y = q.popleft()
        for nx, ny in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
            if min_x <= nx <= max_x and min_y <= ny <= max_y:
                np = (nx, ny)
                if np not in vis and np not in impassable:
                    vis.add(np)
                    q.append(np)
    return vis


@dataclass
class _ChamberContents:
    monsters: list[dict[str, Any]] = field(default_factory=list)
    items: list[dict[str, Any]] = field(default_factory=list)
    consumables: list[dict[str, Any]] = field(default_factory=list)
    teleports: list[dict[str, Any]] = field(default_factory=list)
    specials: list[dict[str, Any]] = field(default_factory=list)
    inner_doors: list[dict[str, Any]] = field(default_factory=list)
    sibling_door_ids: tuple[str, ...] = ()
    chained_doors: list[dict[str, Any]] = field(default_factory=list)
    is_inter_region_bridge: bool = False
    has_non_exterior_border_monster: bool = False
    extra_guards_progression: bool = False
    extra_guards_seed: bool = False
    extra_guards_exp_monster: bool = False
    extra_guards_boss: bool = False
    extra_guards_portal: bool = False


def _zero_one_bfs_dist(
    seeds: Sequence[tuple[int, int]],
    *,
    min_x: int,
    max_x: int,
    min_y: int,
    max_y: int,
    hard_blocked: set[tuple[int, int]],
    unit_cost_cells: set[tuple[int, int]],
) -> dict[tuple[int, int], int]:
    """Compute minimum obstacle-crossing distance from `seeds` (0-cost floor, 1-cost obstacle)."""
    dist: dict[tuple[int, int], int] = {}
    dq: deque[tuple[int, int]] = deque()
    for sp in seeds:
        if sp in hard_blocked or not (min_x <= sp[0] <= max_x and min_y <= sp[1] <= max_y):
            continue
        if sp not in dist:
            dist[sp] = 0
            dq.appendleft(sp)
    while dq:
        x, y = dq.popleft()
        cur_d = dist[(x, y)]
        for nx, ny in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
            if not (min_x <= nx <= max_x and min_y <= ny <= max_y):
                continue
            np = (nx, ny)
            if np in hard_blocked:
                continue
            w = 1 if np in unit_cost_cells else 0
            nd = cur_d + w
            if nd < dist.get(np, 10**9):
                dist[np] = nd
                if w == 0:
                    dq.appendleft(np)
                else:
                    dq.append(np)
    return dist


def _scan_region_progression_flags(
    cells: set[tuple[int, int]],
    norm: _NormalizedDoorRoom,
    *,
    door_positions: set[tuple[int, int]] = frozenset(),
    exclude_doors: set[tuple[int, int]] = frozenset(),
    include_hostile_as_progression: bool = False,
) -> tuple[bool, bool, bool, bool, bool]:
    """Inspect `cells` for `(progression, seed, exp_monster, boss, portal)` flags."""
    g_prog = False
    g_seed = False
    g_exp = False
    g_boss = False
    g_portal = False
    if not cells:
        return g_prog, g_seed, g_exp, g_boss, g_portal

    for tp in norm.teleports:
        p = _extract_pos(tp)
        if p is not None and p in cells:
            g_portal = True
            g_prog = True
            break
    for it in norm.items:
        p = _extract_pos(it)
        if p is not None and p in cells:
            is_seed, is_prog = _is_progression_item(it, norm.items_codex)
            if is_seed:
                g_seed = True
            if is_prog:
                g_prog = True
    for m in norm.monsters:
        p = _extract_pos(m)
        if p is not None and p in cells:
            if include_hostile_as_progression:
                g_prog = True
            if _is_boss_monster(m, norm.enemies_codex):
                g_boss = True
                g_prog = True
            if int(m.get("exp", 0) or 0) > 0:
                g_exp = True
                g_prog = True
    for sp in norm.specials:
        p = _extract_pos(sp)
        if p is not None and p in cells:
            g_prog = True
            break
    if door_positions:
        for cell in cells:
            x, y = cell
            for np in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
                if np in door_positions and np not in exclude_doors:
                    g_prog = True
                    break
    return g_prog, g_seed, g_exp, g_boss, g_portal


def _extract_chamber_contents(norm: _NormalizedDoorRoom) -> _ChamberContents:
    if norm.explicit_behind is not None:
        eb = norm.explicit_behind
        return _ChamberContents(
            monsters=list(eb.get("monsters", ())),
            items=list(eb.get("items", ())),
            consumables=list(eb.get("consumables", ())),
            teleports=list(eb.get("teleports", ())),
            specials=list(eb.get("specials", ())),
            inner_doors=list(eb.get("inner_doors", ())),
            sibling_door_ids=tuple(eb.get("sibling_door_ids", ())),
            chained_doors=[],
        )

    dpos = _extract_pos(norm.target_door)
    if dpos is None or norm.width <= 0 or norm.height <= 0:
        return _ChamberContents()

    min_x, max_x, min_y, max_y = _active_bounds(norm)
    door_by_pos: dict[tuple[int, int], dict[str, Any]] = {}
    for d in norm.doors:
        p = _extract_pos(d)
        if p is not None:
            door_by_pos[p] = d
    door_positions = set(door_by_pos.keys())
    monsters_by_pos: dict[tuple[int, int], list[dict[str, Any]]] = {}
    for m in norm.monsters:
        p = _extract_pos(m)
        if p is not None:
            monsters_by_pos.setdefault(p, []).append(m)
    monster_positions = set(monsters_by_pos.keys())
    teleport_positions = {
        p for t in norm.teleports if (p := _extract_pos(t)) is not None
    }

    impassable_door_pass = set(norm.blocked) | door_positions
    impassable_monster_pass = impassable_door_pass | monster_positions

    def _neighbors(p: tuple[int, int]) -> list[tuple[int, int]]:
        x, y = p
        out = []
        for nx, ny in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
            if min_x <= nx <= max_x and min_y <= ny <= max_y:
                out.append((nx, ny))
        return out

    # Step 1: Identify door-bounded components adjacent to `dpos`
    adj_floor_comps: list[set[tuple[int, int]]] = []
    seen_in_comps: set[tuple[int, int]] = set()
    for nb in _neighbors(dpos):
        if nb in impassable_door_pass or nb in seen_in_comps:
            continue
        comp = _flood_component(
            nb,
            min_x=min_x,
            max_x=max_x,
            min_y=min_y,
            max_y=max_y,
            impassable=impassable_door_pass,
        )
        if comp:
            adj_floor_comps.append(comp)
            seen_in_comps.update(comp)

    # Step 2: Determine exterior door-bounded region (with 0-1 BFS for deep doors + teleport priority)
    ext_door_cells: set[tuple[int, int]] = set()
    entry_seeds: tuple[tuple[int, int], ...] = ()
    if norm.reachable_exterior:
        entry_seeds = tuple(norm.reachable_exterior)
        for ep in entry_seeds:
            if ep not in ext_door_cells and ep not in impassable_door_pass:
                ext_door_cells.update(
                    _flood_component(
                        ep,
                        min_x=min_x,
                        max_x=max_x,
                        min_y=min_y,
                        max_y=max_y,
                        impassable=impassable_door_pass,
                    )
                )
    elif norm.entry_positions:
        entry_seeds = tuple(norm.entry_positions)
        for ep in entry_seeds:
            if ep not in ext_door_cells and ep not in impassable_door_pass:
                ext_door_cells.update(
                    _flood_component(
                        ep,
                        min_x=min_x,
                        max_x=max_x,
                        min_y=min_y,
                        max_y=max_y,
                        impassable=impassable_door_pass,
                    )
                )

    has_explicit_anchor = bool(ext_door_cells and any(c & ext_door_cells for c in adj_floor_comps))
    ambiguous_direction = False

    def _has_boss_or_seed(cells: set[tuple[int, int]]) -> bool:
        if any(
            _is_boss_monster(m, norm.enemies_codex)
            for m in norm.monsters
            if (mp := _extract_pos(m)) is not None and mp in cells
        ):
            return True
        if any(
            _is_progression_item(it, norm.items_codex)[0]
            for it in norm.items
            if (ip := _extract_pos(it)) is not None and ip in cells
        ):
            return True
        return False

    # Deep door behind an outer closed door (e.g. P -> D1 -> vestibule -> D2 -> Boss) or middle
    # door of a 3+ consecutive door chain (e.g. P -> D1 -> D2 -> D3 -> D4):
    # run 0-1 BFS (crossing closed doors costs +1, excluding `dpos`) to orient exterior vs interior.
    door_dist: dict[tuple[int, int], int] = {}
    bfs_door_seeds = entry_seeds or tuple(sorted(teleport_positions))
    if not has_explicit_anchor and bfs_door_seeds:
        door_dist = _zero_one_bfs_dist(
            bfs_door_seeds,
            min_x=min_x,
            max_x=max_x,
            min_y=min_y,
            max_y=max_y,
            hard_blocked=set(norm.blocked) | {dpos},
            unit_cost_cells=door_positions,
        )
        if adj_floor_comps:
            comp_dists = [
                min((door_dist[p] for p in c if p in door_dist), default=10**9)
                for c in adj_floor_comps
            ]
            min_d = min(comp_dists)
            if min_d < 10**9:
                has_explicit_anchor = True
                ext_door_cells = set()
                for comp, dval in zip(adj_floor_comps, comp_dists):
                    if dval == min_d:
                        ext_door_cells.update(comp)
                if (
                    not entry_seeds
                    and len(adj_floor_comps) >= 2
                    and min_d == 0
                    and len(teleport_positions) == 1
                    and _has_boss_or_seed(ext_door_cells)
                ):
                    # Preserve OneWayExitTP / OneWayExitSeed safety guard:
                    # bare raw room dict with a single teleport directly inside
                    # a Boss/Seed chamber adjacent to `dpos` may be a one-way exit.
                    ambiguous_direction = True

    # Chained inner door protection (FIX-I3-2):
    # When `ext_door_cells` (or `door_dist`) is non-empty and `len(adj_floor_comps) == 1`
    # (e.g. P -> D1 -> D2 -> chamber), check whether `dpos` connects back to exterior via
    # adjacent closed doors. If so, preserve `ext_door_cells` so `adj_floor_comps[0]` is
    # properly oriented as `behind_cells`!
    if not has_explicit_anchor and (ext_door_cells or door_dist) and len(adj_floor_comps) == 1:
        reaches_ext_via_doors = any(
            nb in door_positions and nb in door_dist for nb in _neighbors(dpos)
        )
        if not reaches_ext_via_doors and ext_door_cells:
            door_q: deque[tuple[int, int]] = deque([dpos])
            door_vis: set[tuple[int, int]] = {dpos}
            while door_q and not reaches_ext_via_doors:
                cur_p = door_q.popleft()
                for nb in _neighbors(cur_p):
                    if nb in ext_door_cells:
                        reaches_ext_via_doors = True
                        break
                    if nb in door_positions and nb not in door_vis and nb not in adj_floor_comps[0]:
                        door_vis.add(nb)
                        door_q.append(nb)
        if reaches_ext_via_doors:
            has_explicit_anchor = True

    if not has_explicit_anchor and adj_floor_comps:
        any_tp_anchor = any(bool(c & teleport_positions) for c in adj_floor_comps)
        best_ext = max(
            adj_floor_comps,
            key=lambda c: (len(c & teleport_positions) > 0, len(c)),
        )
        ext_door_cells = set(best_ext)
        if len(adj_floor_comps) >= 2:
            if not any_tp_anchor:
                ambiguous_direction = True
            elif len(teleport_positions) == 1 and _has_boss_or_seed(ext_door_cells):
                # Bare raw room dict with a single teleport inside a Boss/Seed chamber may be a
                # one-way exit teleport behind a Boss/Seed (e.g. OneWayExitTP); scan both sides.
                ambiguous_direction = True

    # Collect behind-side door-bounded components
    behind_cells: set[tuple[int, int]] = set()
    for comp in adj_floor_comps:
        if not (comp & ext_door_cells):
            behind_cells.update(comp)

    # Step 3: Inter-region bridge protection (FIX-1)
    # When `dpos` strictly separates >=2 distinct door-bounded components AND every component
    # touches `ext_door_cells` (e.g. multi-entry room with return teleports), NEVER fall through
    # into Case B (`used_monster_bounded`). Mark as an inter-region progression bridge!
    if len(adj_floor_comps) >= 2 and not behind_cells:
        all_adj_cells: set[tuple[int, int]] = set()
        for comp in adj_floor_comps:
            all_adj_cells.update(comp)
        _, g_seed, g_exp, g_boss, g_portal = _scan_region_progression_flags(
            all_adj_cells, norm
        )
        return _ChamberContents(
            is_inter_region_bridge=True,
            extra_guards_progression=True,
            extra_guards_seed=g_seed,
            extra_guards_exp_monster=g_exp,
            extra_guards_boss=g_boss,
            extra_guards_portal=g_portal,
        )

    # Step 3b: Handle consecutive chained doors (0 floor tiles between adjacent closed doors)
    chained_doors: list[dict[str, Any]] = []
    if not behind_cells and len(adj_floor_comps) <= 1:
        adj_doors_of_dpos = [nb for nb in _neighbors(dpos) if nb in door_positions]

        def _is_exterior_chain_door(dp_cand: tuple[int, int]) -> bool:
            if any(n2 in ext_door_cells for n2 in _neighbors(dp_cand)):
                return True
            if dp_cand in door_dist and any(
                nb not in door_dist or door_dist[nb] > door_dist[dp_cand]
                for nb in adj_doors_of_dpos
            ):
                return True
            return False

        chain_visited: set[tuple[int, int]] = {dpos}
        chain_q: deque[tuple[int, int]] = deque()
        for nb in adj_doors_of_dpos:
            if nb not in chain_visited and not _is_exterior_chain_door(nb):
                chain_visited.add(nb)
                chain_q.append(nb)
        while chain_q:
            cur_dp = chain_q.popleft()
            chained_doors.append(door_by_pos[cur_dp])
            found_floor = False
            for nb in _neighbors(cur_dp):
                if nb in impassable_door_pass or nb in ext_door_cells:
                    continue
                comp = _flood_component(
                    nb,
                    min_x=min_x,
                    max_x=max_x,
                    min_y=min_y,
                    max_y=max_y,
                    impassable=impassable_door_pass,
                )
                if comp and not (comp & ext_door_cells):
                    behind_cells.update(comp)
                    found_floor = True
            if not found_floor:
                for nb in _neighbors(cur_dp):
                    if nb in door_positions and nb not in chain_visited:
                        if not _is_exterior_chain_door(nb):
                            chain_visited.add(nb)
                            chain_q.append(nb)

    used_monster_bounded = False
    ext_free_cells: set[tuple[int, int]] = set()
    front_free_cells: set[tuple[int, int]] = set()
    border_non_ext_monsters: list[dict[str, Any]] = []
    has_non_ext_border_monster = False
    extra_prog = False
    extra_seed = False
    extra_exp = False
    extra_boss = False
    extra_portal = False

    # Step 4: Case B (`used_monster_bounded`) — STRICTLY only when `len(adj_floor_comps) == 1`
    if not behind_cells and len(adj_floor_comps) == 1:
        used_monster_bounded = True
        if norm.reachable_exterior:
            ext_free_cells = set(norm.reachable_exterior)
        elif norm.entry_positions:
            for ep in norm.entry_positions:
                if ep not in ext_free_cells and ep not in impassable_monster_pass:
                    ext_free_cells.update(
                        _flood_component(
                            ep,
                            min_x=min_x,
                            max_x=max_x,
                            min_y=min_y,
                            max_y=max_y,
                            impassable=impassable_monster_pass,
                        )
                    )
        adj_free_comps: list[set[tuple[int, int]]] = []
        seen_free: set[tuple[int, int]] = set()
        for nb in _neighbors(dpos):
            if nb in impassable_monster_pass or nb in seen_free:
                continue
            comp = _flood_component(
                nb,
                min_x=min_x,
                max_x=max_x,
                min_y=min_y,
                max_y=max_y,
                impassable=impassable_monster_pass,
            )
            if comp:
                adj_free_comps.append(comp)
                seen_free.update(comp)

        # Subcase B1: `len(adj_free_comps) < 2` (e.g. monster directly adjacent to `dpos`)
        # NEVER populate `behind_cells`; inspect adjacent hostile monsters and regions behind them!
        if len(adj_free_comps) < 2:
            front_avoid = set(adj_free_comps[0]) if len(adj_free_comps) == 1 else set()
            adj_mon_positions = [nb for nb in _neighbors(dpos) if nb in monster_positions]
            non_ext_adj_mon_positions = [
                mp for mp in adj_mon_positions
                if not (
                    front_avoid
                    and all(
                        nb in front_avoid or nb == dpos
                        for nb in _neighbors(mp)
                        if nb not in norm.blocked
                    )
                )
            ]
            # If no exterior disambiguated which adjacent monster is behind, include all adjacent monsters
            target_mon_positions = non_ext_adj_mon_positions or adj_mon_positions
            adj_mons: list[dict[str, Any]] = []
            for mp in target_mon_positions:
                adj_mons.extend(monsters_by_pos[mp])
            if target_mon_positions:
                # Flood past adjacent monsters (avoiding connected front component & `dpos`,
                # NOT full disconnected `ext_free_cells`, so return-teleport regions behind `mp` are scanned)
                behind_mon_cells: set[tuple[int, int]] = set()
                flood_imp = impassable_door_pass | front_avoid | {dpos}
                for mp in target_mon_positions:
                    if mp in behind_mon_cells:
                        continue
                    q_m: deque[tuple[int, int]] = deque([mp])
                    behind_mon_cells.add(mp)
                    while q_m:
                        cx, cy = q_m.popleft()
                        for np in _neighbors((cx, cy)):
                            if np not in behind_mon_cells and np not in flood_imp:
                                behind_mon_cells.add(np)
                                q_m.append(np)
                g_prog, g_seed, g_exp, g_boss, g_portal = _scan_region_progression_flags(
                    behind_mon_cells,
                    norm,
                    door_positions=door_positions,
                    exclude_doors={dpos},
                )
                return _ChamberContents(
                    monsters=adj_mons,
                    chained_doors=chained_doors,
                    has_non_exterior_border_monster=True,
                    extra_guards_progression=g_prog,
                    extra_guards_seed=g_seed,
                    extra_guards_exp_monster=g_exp,
                    extra_guards_boss=g_boss,
                    extra_guards_portal=g_portal,
                )
            return _ChamberContents(chained_doors=chained_doors)

        # Subcase B2: `len(adj_free_comps) >= 2`
        if not ext_free_cells or not any(c & ext_free_cells for c in adj_free_comps):
            bfs_seeds = entry_seeds or tuple(sorted(teleport_positions))
            if bfs_seeds:
                obs_dist = _zero_one_bfs_dist(
                    bfs_seeds,
                    min_x=min_x,
                    max_x=max_x,
                    min_y=min_y,
                    max_y=max_y,
                    hard_blocked=set(norm.blocked) | {dpos},
                    unit_cost_cells=door_positions | monster_positions,
                )
                f_dists = [
                    min((obs_dist[p] for p in c if p in obs_dist), default=10**9)
                    for c in adj_free_comps
                ]
                min_fd = min(f_dists)
                if min_fd < 10**9:
                    ext_free_cells = set()
                    for comp, dval in zip(adj_free_comps, f_dists):
                        if dval == min_fd:
                            ext_free_cells.update(comp)
            if not ext_free_cells or not any(c & ext_free_cells for c in adj_free_comps):
                any_tp_free = any(bool(c & teleport_positions) for c in adj_free_comps)
                best_ext_free = max(
                    adj_free_comps,
                    key=lambda c: (len(c & teleport_positions) > 0, len(c)),
                )
                ext_free_cells = set(best_ext_free)
                if not any_tp_free and len(adj_free_comps) >= 2:
                    ambiguous_direction = True
            elif (
                not entry_seeds
                and not norm.reachable_exterior
                and len(teleport_positions) == 1
                and _has_boss_or_seed(adj_floor_comps[0])
            ):
                # Bare raw room dict in Case B2 with only a single teleport in a Boss/Seed
                # room may have an outgoing one-way exit teleport; scan both sides.
                ambiguous_direction = True

        ext_adj_free_comps = [c for c in adj_free_comps if c & ext_free_cells]
        for comp in adj_free_comps:
            if not (comp & ext_free_cells):
                behind_cells.update(comp)

        # Inter-region bridge in Case B2 (FIX-I3-1): door connects >=2 distinct entry free components
        if len(ext_adj_free_comps) >= 2 or not behind_cells:
            all_adj_free: set[tuple[int, int]] = set()
            for comp in adj_free_comps:
                all_adj_free.update(comp)
            _, g_seed, g_exp, g_boss, g_portal = _scan_region_progression_flags(
                all_adj_free, norm
            )
            return _ChamberContents(
                is_inter_region_bridge=True,
                extra_guards_progression=True,
                extra_guards_seed=g_seed,
                extra_guards_exp_monster=g_exp,
                extra_guards_boss=g_boss,
                extra_guards_portal=g_portal,
            )

        # Strictly use ONLY the connected exterior component directly adjacent to `dpos`
        # (excluding disconnected components flooded from unrelated room teleports).
        front_free_cells = set().union(*ext_adj_free_comps)

        if behind_cells:
            # Inspect ALL hostile monsters bordering `behind_cells` or `dpos`.
            # A Case-B pocket is a pure hermetic side-pocket ONLY if every bordering monster
            # directly touches `front_free_cells` AND has NO neighbor outside `front_free_cells | behind_cells | {dpos}`.
            border_mon_positions: set[tuple[int, int]] = set()
            for cell in behind_cells:
                for nb in _neighbors(cell):
                    if nb in monster_positions:
                        border_mon_positions.add(nb)
            for nb in _neighbors(dpos):
                if nb in monster_positions:
                    border_mon_positions.add(nb)

            non_ext_mon_positions: list[tuple[int, int]] = []
            for mp in sorted(border_mon_positions):
                open_nbs = [nb for nb in _neighbors(mp) if nb not in norm.blocked]
                touches_ext = any(nb in front_free_cells for nb in open_nbs)
                only_ext_and_behind = all(
                    nb in front_free_cells or nb in behind_cells or nb == dpos
                    for nb in open_nbs
                )
                adj_to_dpos = mp in _neighbors(dpos)
                if adj_to_dpos:
                    # Monster directly adjacent to `dpos` is only ignorable if strictly in front (purely front_free)
                    strictly_front = touches_ext and all(
                        nb in front_free_cells or nb == dpos for nb in open_nbs
                    )
                    if not strictly_front:
                        non_ext_mon_positions.append(mp)
                elif not (touches_ext and only_ext_and_behind):
                    non_ext_mon_positions.append(mp)

            if non_ext_mon_positions:
                has_non_ext_border_monster = True
                for mp in non_ext_mon_positions:
                    border_non_ext_monsters.extend(monsters_by_pos[mp])
                # Monster-traversing check behind non-exterior bordering monsters (avoiding `front_free_cells`,
                # NOT full disconnected `ext_free_cells`, so Boss/Seed/Portal/EXP in disconnected regions are found!)
                beyond_cells: set[tuple[int, int]] = set()
                flood_imp = impassable_door_pass | front_free_cells | behind_cells | {dpos}
                for mp in non_ext_mon_positions:
                    if mp in beyond_cells:
                        continue
                    q_m = deque([mp])
                    beyond_cells.add(mp)
                    while q_m:
                        cx, cy = q_m.popleft()
                        for np in _neighbors((cx, cy)):
                            if np not in beyond_cells and np not in flood_imp:
                                beyond_cells.add(np)
                                q_m.append(np)
                (
                    extra_prog,
                    extra_seed,
                    extra_exp,
                    extra_boss,
                    extra_portal,
                ) = _scan_region_progression_flags(
                    beyond_cells,
                    norm,
                    door_positions=door_positions,
                    exclude_doors={dpos},
                )

    if not behind_cells:
        return _ChamberContents(chained_doors=chained_doors)

    # Step 4b: Case-A exterior monster-bounded bridge & adjacent hostile monster check (FIX-I4-1)
    # In Case A (`not used_monster_bounded`), `ext_door_cells` floods ignoring monsters and can merge
    # monster-separated regions. Inspect `dpos`'s non-behind neighbors under `impassable_monster_pass`
    # so doors that ALSO bridge >=2 monster-bounded exterior regions or touch a non-front hostile
    # monster leading outside `front_free_a | behind_cells | {dpos}` are NEVER falsely pruned.
    ext_free_cells_a: set[tuple[int, int]] = set()
    front_free_a: set[tuple[int, int]] = set()
    adj_mon_positions_a: list[tuple[int, int]] = []
    if not used_monster_bounded:
        if norm.reachable_exterior:
            ext_free_cells_a = set(norm.reachable_exterior)
        elif norm.entry_positions:
            for ep in norm.entry_positions:
                if ep not in ext_free_cells_a and ep not in impassable_monster_pass:
                    ext_free_cells_a.update(
                        _flood_component(
                            ep,
                            min_x=min_x,
                            max_x=max_x,
                            min_y=min_y,
                            max_y=max_y,
                            impassable=impassable_monster_pass,
                        )
                    )

        adj_ext_free_comps: list[set[tuple[int, int]]] = []
        seen_ext_free: set[tuple[int, int]] = set()
        for nb in _neighbors(dpos):
            if nb in impassable_monster_pass or nb in behind_cells or nb in seen_ext_free:
                continue
            comp = _flood_component(
                nb,
                min_x=min_x,
                max_x=max_x,
                min_y=min_y,
                max_y=max_y,
                impassable=impassable_monster_pass,
            )
            if comp and not (comp & behind_cells):
                adj_ext_free_comps.append(comp)
                seen_ext_free.update(comp)

        if adj_ext_free_comps:
            ext_touching_a = [c for c in adj_ext_free_comps if c & ext_free_cells_a]
            if len(ext_touching_a) >= 2:
                all_bridge_cells: set[tuple[int, int]] = set(behind_cells)
                for comp in adj_ext_free_comps:
                    all_bridge_cells.update(comp)
                _, g_seed, g_exp, g_boss, g_portal = _scan_region_progression_flags(
                    all_bridge_cells, norm
                )
                return _ChamberContents(
                    is_inter_region_bridge=True,
                    extra_guards_progression=True,
                    extra_guards_seed=g_seed,
                    extra_guards_exp_monster=g_exp,
                    extra_guards_boss=g_boss,
                    extra_guards_portal=g_portal,
                )
            if len(ext_touching_a) == 1:
                front_free_a = ext_touching_a[0]
            elif len(adj_ext_free_comps) == 1:
                front_free_a = adj_ext_free_comps[0]
            else:
                bfs_seeds_a = entry_seeds or tuple(sorted(teleport_positions))
                if bfs_seeds_a:
                    obs_dist_a = _zero_one_bfs_dist(
                        bfs_seeds_a,
                        min_x=min_x,
                        max_x=max_x,
                        min_y=min_y,
                        max_y=max_y,
                        hard_blocked=set(norm.blocked) | {dpos},
                        unit_cost_cells=door_positions | monster_positions,
                    )
                    f_dists_a = [
                        min((obs_dist_a[p] for p in c if p in obs_dist_a), default=10**9)
                        for c in adj_ext_free_comps
                    ]
                    min_fda = min(f_dists_a)
                    if min_fda < 10**9:
                        closest_a = [
                            c for c, dv in zip(adj_ext_free_comps, f_dists_a) if dv == min_fda
                        ]
                        front_free_a = max(
                            closest_a,
                            key=lambda c: (len(c & teleport_positions) > 0, len(c)),
                        )
                if not front_free_a:
                    front_free_a = max(
                        adj_ext_free_comps,
                        key=lambda c: (len(c & teleport_positions) > 0, len(c)),
                    )

            # Inspect every non-front exterior monster-bounded component `c_other`.
            # Hermetic empty alcoves (e.g. M28_City AntiArcana-02:yellow_door41/42) whose bordering
            # monster touches ONLY `front_free_a | c_other | {dpos}`, or components separated from
            # `front_free_a` ONLY by a pre-approach cut-vertex monster that must already be defeated
            # to reach `front_free_a` (e.g. M03_Tutorial2 Tutorial-Forest05:yellow_door6), remain ignorable.
            cut_seeds_a = entry_seeds or tuple(sorted(teleport_positions))
            front_has_seed = bool(cut_seeds_a and (front_free_a & set(cut_seeds_a)))

            def _is_pre_approach_cut_monster(mp_cand: tuple[int, int]) -> bool:
                if front_has_seed or not cut_seeds_a:
                    return False
                avoid_cut = set(norm.blocked) | {dpos, mp_cand}
                vis_cut: set[tuple[int, int]] = set()
                q_cut: deque[tuple[int, int]] = deque()
                for sp in cut_seeds_a:
                    if sp not in avoid_cut and sp not in vis_cut:
                        vis_cut.add(sp)
                        q_cut.append(sp)
                while q_cut:
                    cx, cy = q_cut.popleft()
                    if (cx, cy) in front_free_a:
                        return False
                    for np in _neighbors((cx, cy)):
                        if np not in vis_cut and np not in avoid_cut:
                            vis_cut.add(np)
                            q_cut.append(np)
                return True

            for c_other in adj_ext_free_comps:
                if c_other is front_free_a:
                    continue
                g_prog, g_seed, g_exp, g_boss, g_portal = _scan_region_progression_flags(
                    c_other,
                    norm,
                    door_positions=door_positions,
                    exclude_doors={dpos},
                )
                extra_prog = extra_prog or g_prog
                extra_seed = extra_seed or g_seed
                extra_exp = extra_exp or g_exp
                extra_boss = extra_boss or g_boss
                extra_portal = extra_portal or g_portal

                c_other_border_mons: set[tuple[int, int]] = set()
                for cell in c_other:
                    for nb in _neighbors(cell):
                        if nb in monster_positions and nb not in norm.blocked:
                            c_other_border_mons.add(nb)

                non_hermetic_mons: list[tuple[int, int]] = []
                blocking_hermetic_mons: set[tuple[int, int]] = set()
                for mp in sorted(c_other_border_mons):
                    open_nbs = [nb for nb in _neighbors(mp) if nb not in norm.blocked]
                    touches_front = any(nb in front_free_a for nb in open_nbs)
                    is_hermetic = touches_front and all(
                        nb in front_free_a or nb in c_other or nb == dpos
                        for nb in open_nbs
                    )
                    if is_hermetic:
                        blocking_hermetic_mons.add(mp)
                    elif touches_front and _is_pre_approach_cut_monster(mp):
                        # Must already be defeated before standing at `front_free_a` -> already open!
                        continue
                    else:
                        non_hermetic_mons.append(mp)

                if non_hermetic_mons:
                    has_non_ext_border_monster = True
                    beyond_a: set[tuple[int, int]] = set(c_other)
                    flood_imp_a = impassable_door_pass | front_free_a | behind_cells | {dpos}
                    for mp in non_hermetic_mons:
                        if mp in beyond_a:
                            continue
                        q_a: deque[tuple[int, int]] = deque([mp])
                        beyond_a.add(mp)
                        while q_a:
                            cx, cy = q_a.popleft()
                            for np in _neighbors((cx, cy)):
                                if np not in beyond_a and np not in flood_imp_a:
                                    beyond_a.add(np)
                                    q_a.append(np)
                    (
                        g_prog,
                        g_seed,
                        g_exp,
                        g_boss,
                        g_portal,
                    ) = _scan_region_progression_flags(
                        beyond_a,
                        norm,
                        door_positions=door_positions,
                        exclude_doors={dpos},
                    )
                    extra_prog = extra_prog or g_prog
                    extra_seed = extra_seed or g_seed
                    extra_exp = extra_exp or g_exp
                    extra_boss = extra_boss or g_boss
                    extra_portal = extra_portal or g_portal
                else:
                    # Non-empty alcove separated from `front_free_a` by an undefeated hostile monster
                    # (e.g., key/loot behind a Boss): bypassing the monster to loot `c_other` is NOT
                    # a pure ability door.
                    c_other_has_loot = any(
                        (p := _extract_pos(e)) is not None and p in c_other
                        for e in (*norm.items, *norm.consumables)
                    )
                    if c_other_has_loot and blocking_hermetic_mons:
                        has_non_ext_border_monster = True
                        (
                            g_prog,
                            g_seed,
                            g_exp,
                            g_boss,
                            g_portal,
                        ) = _scan_region_progression_flags(
                            c_other | blocking_hermetic_mons,
                            norm,
                            door_positions=door_positions,
                            exclude_doors={dpos},
                        )
                        extra_prog = extra_prog or g_prog
                        extra_seed = extra_seed or g_seed
                        extra_exp = extra_exp or g_exp
                        extra_boss = extra_boss or g_boss
                        extra_portal = extra_portal or g_portal

        # Also check hostile monsters directly adjacent to `dpos` outside `behind_cells`.
        # If `dpos` has a non-behind free neighbor (`front_free_a`), any adjacent non-blocked monster
        # that is NOT strictly in front (i.e. has an open neighbor outside `front_free_a | behind_cells | {dpos}`
        # or doesn't touch `front_free_a`) can be reached/bridged through `dpos`.
        # If `front_free_a` is empty and `dpos` ALSO borders a non-chained closed door,
        # `adj_mon_positions_a` is NOT the sole exterior approach (player can approach via the
        # adjacent door and reach/bypass through the monster, FIX-I5-1). Only when there is
        # no adjacent closed door and `len(adj_mon_positions_a) == 1` is that monster the sole
        # exterior approach; if >=2 adjacent monsters exist, check non-closest ones.
        adj_mon_positions_a = [
            nb
            for nb in _neighbors(dpos)
            if nb in monster_positions and nb not in norm.blocked and nb not in behind_cells
        ]
        bridge_adj_mons_a: list[tuple[int, int]] = []
        if adj_mon_positions_a:
            if front_free_a:
                for mp in adj_mon_positions_a:
                    open_nbs = [nb for nb in _neighbors(mp) if nb not in norm.blocked]
                    strictly_in_front = (
                        any(nb in front_free_a for nb in open_nbs)
                        and all(
                            nb in front_free_a or nb in behind_cells or nb == dpos
                            for nb in open_nbs
                        )
                    )
                    if not strictly_in_front:
                        bridge_adj_mons_a.append(mp)
            else:
                chained_door_pos_a = {
                    p for cd in chained_doors if (p := _extract_pos(cd)) is not None
                }
                adj_doors_a = [
                    nb
                    for nb in _neighbors(dpos)
                    if nb in door_positions and nb != dpos and nb not in chained_door_pos_a
                ]
                if adj_doors_a:
                    bridge_adj_mons_a = list(adj_mon_positions_a)
                elif len(adj_mon_positions_a) >= 2:
                    bfs_seeds_m = entry_seeds or tuple(sorted(teleport_positions))
                    front_mp: Optional[tuple[int, int]] = None
                    if bfs_seeds_m:
                        obs_dist_m = _zero_one_bfs_dist(
                            bfs_seeds_m,
                            min_x=min_x,
                            max_x=max_x,
                            min_y=min_y,
                            max_y=max_y,
                            hard_blocked=set(norm.blocked) | {dpos},
                            unit_cost_cells=door_positions | monster_positions,
                        )
                        m_dists = [obs_dist_m.get(mp, 10**9) for mp in adj_mon_positions_a]
                        min_md = min(m_dists)
                        if min_md < 10**9 and m_dists.count(min_md) == 1:
                            front_mp = adj_mon_positions_a[m_dists.index(min_md)]
                    bridge_adj_mons_a = [mp for mp in adj_mon_positions_a if mp != front_mp]

        if bridge_adj_mons_a:
            has_non_ext_border_monster = True
            beyond_adj_a: set[tuple[int, int]] = set()
            avoid_adj_a = impassable_door_pass | front_free_a | behind_cells | {dpos}
            for mp in bridge_adj_mons_a:
                if mp in beyond_adj_a:
                    continue
                q_am: deque[tuple[int, int]] = deque([mp])
                beyond_adj_a.add(mp)
                while q_am:
                    cx, cy = q_am.popleft()
                    for np in _neighbors((cx, cy)):
                        if np not in beyond_adj_a and np not in avoid_adj_a:
                            beyond_adj_a.add(np)
                            q_am.append(np)
            (
                g_prog,
                g_seed,
                g_exp,
                g_boss,
                g_portal,
            ) = _scan_region_progression_flags(
                beyond_adj_a,
                norm,
                door_positions=door_positions,
                exclude_doors={dpos},
            )
            extra_prog = extra_prog or g_prog
            extra_seed = extra_seed or g_seed
            extra_exp = extra_exp or g_exp
            extra_boss = extra_boss or g_boss
            extra_portal = extra_portal or g_portal

    # Step 5: Ambiguous raw-dict safety (FIX-5, FIX-I3-4, FIX-I3-5)
    # When exterior vs interior orientation is ambiguous (no explicit anchors and no reliable
    # non-boss teleport anchor), inspect the nominal exterior side (and in Case B, the full
    # door-bounded floor component including bordering monsters) so Boss/Seed/Portal/EXP/hostile
    # on either side prevents `ability_door` classification.
    if ambiguous_direction:
        ambig_scan_cells = adj_floor_comps[0] if used_monster_bounded else ext_door_cells
        g_prog, g_seed, g_exp, g_boss, g_portal = _scan_region_progression_flags(
            ambig_scan_cells,
            norm,
            include_hostile_as_progression=True,
        )
        extra_prog = extra_prog or g_prog
        extra_seed = extra_seed or g_seed
        extra_exp = extra_exp or g_exp
        extra_boss = extra_boss or g_boss
        extra_portal = extra_portal or g_portal

    # Gather entities inside `behind_cells`
    monsters_in = (
        [
            m for m in norm.monsters
            if (p := _extract_pos(m)) is not None and p in behind_cells
        ]
        if not used_monster_bounded
        else list(border_non_ext_monsters)
    )
    items_in = [
        i for i in norm.items
        if (p := _extract_pos(i)) is not None and p in behind_cells
    ]
    cons_in = [
        c for c in norm.consumables
        if (p := _extract_pos(c)) is not None and p in behind_cells
    ]
    tps_in = [
        t for t in norm.teleports
        if (p := _extract_pos(t)) is not None and p in behind_cells
    ]
    specs_in = [
        s for s in norm.specials
        if (p := _extract_pos(s)) is not None and p in behind_cells
    ]

    # Classify other closed doors touching `behind_cells | chain_positions`:
    # - Touching BOTH `behind_cells` AND exterior -> sibling_door (symmetric_entry)
    # - Touching `behind_cells` (not exterior) -> inner_door
    # - Touching `chain_positions` (not `behind_cells`) -> pure exterior approach door ONLY when
    #   either (1) every non-blocked neighbor outside `chain_positions` lies inside monster-bounded
    #   `front_free_ext` (and at minimum `door_dist` when `door_dist` is populated), OR (2) `chain_positions`
    #   does NOT touch exterior directly AND `dp` is the sole closed door adjacent to `chain_positions`
    #   reachable from exterior (unique door-bottleneck approach, FIX-I4-2).
    chain_positions = {dpos} | {
        p for cd in chained_doors if (p := _extract_pos(cd)) is not None
    }
    ext_ref = front_free_cells if used_monster_bounded else ext_door_cells
    if used_monster_bounded:
        front_free_ext = front_free_cells
    elif front_free_a:
        front_free_ext = front_free_a
    elif ext_free_cells_a:
        front_free_ext = ext_free_cells_a
    elif teleport_positions & ext_door_cells:
        front_free_ext = set()
        for tp_ep in sorted(teleport_positions & ext_door_cells):
            if tp_ep not in front_free_ext and tp_ep not in impassable_monster_pass:
                front_free_ext.update(
                    _flood_component(
                        tp_ep,
                        min_x=min_x,
                        max_x=max_x,
                        min_y=min_y,
                        max_y=max_y,
                        impassable=impassable_monster_pass,
                    )
                )
        if not front_free_ext:
            front_free_ext = ext_door_cells
    else:
        front_free_ext = ext_door_cells

    all_chain_adj_doors = [
        dp_c
        for dp_c in door_by_pos
        if dp_c not in chain_positions
        and any(nb in chain_positions for nb in _neighbors(dp_c))
        and not any(nb in behind_cells for nb in _neighbors(dp_c))
    ]
    chain_touches_front_free = any(
        nb in front_free_ext
        for cp in chain_positions
        for nb in _neighbors(cp)
    )
    chain_touches_ext = chain_touches_front_free or any(
        nb in ext_door_cells
        for cp in chain_positions
        for nb in _neighbors(cp)
    )
    min_chain_door_dist = (
        min((door_dist[dp_c] for dp_c in all_chain_adj_doors if dp_c in door_dist), default=None)
        if door_dist
        else None
    )

    # When `not used_monster_bounded` and `not front_free_a`, `front_free_ext` may be a
    # disconnected union across multiple entries/teleports (FIX-I5-2). Disallow
    # `is_strict_front_approach` when `dpos` is fronted by an adjacent hostile monster OR when
    # `front_free_ext` neighbors of `all_chain_adj_doors` span >=2 disconnected monster-bounded
    # components.
    allow_strict_front_approach = True
    if not used_monster_bounded and not front_free_a:
        if adj_mon_positions_a:
            allow_strict_front_approach = False
        else:
            chain_adj_ext_in_front = [
                nb
                for dp_c in all_chain_adj_doors
                for nb in _neighbors(dp_c)
                if nb not in norm.blocked
                and nb not in chain_positions
                and nb in front_free_ext
            ]
            if chain_adj_ext_in_front:
                first_nb = chain_adj_ext_in_front[0]
                if first_nb in impassable_monster_pass:
                    allow_strict_front_approach = False
                else:
                    single_front_comp = _flood_component(
                        first_nb,
                        min_x=min_x,
                        max_x=max_x,
                        min_y=min_y,
                        max_y=max_y,
                        impassable=impassable_monster_pass,
                    )
                    if not all(nb in single_front_comp for nb in chain_adj_ext_in_front):
                        allow_strict_front_approach = False

    sibling_ids: list[str] = []
    inner_doors: list[dict[str, Any]] = []

    for dp, d in door_by_pos.items():
        if dp in chain_positions:
            continue
        nbs = _neighbors(dp)
        touches_behind = any(nb in behind_cells for nb in nbs)
        touches_chain = any(nb in chain_positions for nb in nbs)
        if not (touches_behind or touches_chain):
            continue

        d_cid, _, _ = _parse_door_key_spec(d)
        is_non_key_barrier = (
            d_cid not in KEY_ITEM_ID_TO_COLOR
            or "regionbarrier" in str(d.get("script") or "").lower()
        )

        if touches_behind:
            if any(nb in ext_ref for nb in nbs):
                sid = canonical_door_id(norm.room_id, d)
                if sid != norm.target_door_id:
                    sibling_ids.append(sid)
                continue
        else:
            # `touches_chain and not touches_behind`: strict exterior approach door filtering (FIX-I4-2, FIX-I5-2)
            ext_nbs = [nb for nb in nbs if nb not in norm.blocked and nb not in chain_positions]
            at_min_dist = (
                min_chain_door_dist is None
                or dp not in door_dist
                or door_dist[dp] == min_chain_door_dist
            )
            is_strict_front_approach = (
                allow_strict_front_approach
                and bool(ext_nbs)
                and all(nb in front_free_ext for nb in ext_nbs)
                and at_min_dist
            )
            is_side_by_side_front_door = (
                allow_strict_front_approach
                and not is_non_key_barrier
                and chain_touches_front_free
                and any(nb in front_free_ext for nb in ext_nbs)
                and at_min_dist
            )
            is_unique_bottleneck_approach = (
                not chain_touches_ext
                and not adj_mon_positions_a
                and len(all_chain_adj_doors) == 1
                and (
                    dp in door_dist
                    or any(nb in front_free_ext for nb in ext_nbs)
                )
            )
            if (
                is_strict_front_approach
                or is_side_by_side_front_door
                or is_unique_bottleneck_approach
            ):
                continue

        # Count as inner_door if it is a script/RegionBarrierEvent/non-key barrier OR
        # borders a deeper cell outside `behind_cells | chain_positions` (FIX-I3-3, FIX-I3-5).
        if is_non_key_barrier or any(
            nb not in norm.blocked and nb not in behind_cells and nb not in chain_positions
            for nb in nbs
        ):
            inner_doors.append(d)

    return _ChamberContents(
        monsters=monsters_in,
        items=items_in,
        consumables=cons_in,
        teleports=tps_in,
        specials=specs_in,
        inner_doors=inner_doors,
        sibling_door_ids=tuple(dict.fromkeys(sorted(sibling_ids))),
        chained_doors=chained_doors,
        is_inter_region_bridge=False,
        has_non_exterior_border_monster=has_non_ext_border_monster,
        extra_guards_progression=extra_prog,
        extra_guards_seed=extra_seed,
        extra_guards_exp_monster=extra_exp,
        extra_guards_boss=extra_boss,
        extra_guards_portal=extra_portal,
    )


def classify_door(door_id: str, room_context: Any) -> DoorClassification:
    """Classify a frontier or static door into one of 5 exact semantic categories.

    Polymorphic `room_context` supports:
    - `DoorRoomContext` (typed helper for `route_advisor` / `advisor`)
    - `ResidualRouteEnv` or `(ResidualRouteEnv, SimState)`
    - `ScarletResidualState`
    - Full campaign/level JSON dict (`{"rooms": {...}}`)
    - Raw static room dict (`level["rooms"][rid]`), ASCII/2D grid dict, or
      gridless synthetic unit-test dict (`{"door": ..., "behind_*": ...}`).

    Returns a safe conservative `mandatory_progression` fallback if `door_id`
    cannot be resolved, so `AbilityDoorDominanceTracker` NEVER falsely prunes.
    """
    norm = _adapt_room_context(door_id, room_context)
    if norm is None:
        return DoorClassification(
            door_id=str(door_id),
            kind="mandatory_progression",
            stat_gain_summary={},
            key_pocket_delta={},
            key_item_id=0,
            key_cost=0,
            cost_item=False,
            guards_progression=True,
            reason="door_not_found_conservative_fallback",
        )

    key_item_id, key_cost, cost_item = _parse_door_key_spec(norm.target_door)
    ch = _extract_chamber_contents(norm)
    monsters_in = ch.monsters
    items_in = ch.items
    cons_in = ch.consumables
    tps_in = ch.teleports
    specs_in = ch.specials
    inner_doors = ch.inner_doors
    sibling_door_ids = ch.sibling_door_ids
    chained_doors = ch.chained_doors

    # 1. Stat gain summary (permanent stats only)
    stat_gains: dict[str, int] = {}
    for c in cons_in:
        ctype = str(c.get("type") or "").upper()
        cval = int(c.get("value", 0) or 0)
        if ctype in PERMANENT_STAT_CONSUMABLE_TYPES and cval > 0:
            stat_gains[ctype] = stat_gains.get(ctype, 0) + cval

    # 2. Key pocket delta (net keys looted minus exact door/chain key cost)
    key_delta: dict[int, int] = {}
    if cost_item and key_item_id in KEY_ITEM_ID_TO_COLOR and key_cost > 0:
        key_delta[key_item_id] = key_delta.get(key_item_id, 0) - key_cost
    has_non_key_chained_door = False
    for cd in chained_doors:
        cd_id, cd_cost, cd_consume = _parse_door_key_spec(cd)
        if cd_id not in KEY_ITEM_ID_TO_COLOR:
            has_non_key_chained_door = True
        if cd_consume and cd_id in KEY_ITEM_ID_TO_COLOR and cd_cost > 0:
            key_delta[cd_id] = key_delta.get(cd_id, 0) - cd_cost

    guards_seed = bool(ch.extra_guards_seed)
    guards_progression = bool(
        ch.is_inter_region_bridge or ch.extra_guards_progression or has_non_key_chained_door
    )
    for it in items_in:
        iid = int(it.get("item_id", 0) or 0)
        ival = max(1, int(it.get("value", 1) or 1))
        if iid in KEY_ITEM_ID_TO_COLOR:
            key_delta[iid] = key_delta.get(iid, 0) + ival
        is_seed, is_prog = _is_progression_item(it, norm.items_codex)
        if is_seed:
            guards_seed = True
        if is_prog:
            guards_progression = True

    key_pocket_delta = {k: v for k, v in sorted(key_delta.items()) if v != 0}

    # 3. Progression / Boss / EXP-monster / Portal checks
    guards_portal = len(tps_in) > 0 or bool(ch.extra_guards_portal)
    guards_boss = (
        any(_is_boss_monster(m, norm.enemies_codex) for m in monsters_in)
        or bool(ch.extra_guards_boss)
    )
    guards_exp_monster = (
        any(int(m.get("exp", 0) or 0) > 0 for m in monsters_in)
        or bool(ch.extra_guards_exp_monster)
    )
    if len(specs_in) > 0 or len(inner_doors) > 0 or has_non_key_chained_door:
        guards_progression = True
    if guards_portal or guards_seed or guards_boss or guards_exp_monster:
        guards_progression = True

    has_hostile_monster = len(monsters_in) > 0 or bool(ch.has_non_exterior_border_monster)
    strict_net_key_spend = (
        cost_item is True
        and key_cost > 0
        and key_item_id in KEY_ITEM_ID_TO_COLOR
        and key_pocket_delta.get(key_item_id, 0) < 0
        and not any(v > 0 for v in key_pocket_delta.values())
    )

    # 4. Precedence classification
    kind: DoorKind
    reason_parts: list[str] = []

    if key_item_id not in KEY_ITEM_ID_TO_COLOR:
        kind = "mandatory_progression"
        guards_progression = True
        if key_item_id == 0:
            reason_parts.append("非钥匙机关/区域门（脚本或清怪解锁）")
        else:
            reason_parts.append(f"特殊道具/圣物检定门（道具#{key_item_id}）")
    elif len(sibling_door_ids) >= 1:
        kind = "symmetric_entry"
        reason_parts.append(f"与 {len(sibling_door_ids)} 扇并行门共同通向同一封闭区域")
    elif guards_portal or guards_seed or guards_boss or guards_exp_monster or guards_progression:
        kind = "mandatory_progression"
        tags = []
        if ch.is_inter_region_bridge:
            tags.append("跨区通道门")
        if guards_portal:
            tags.append("传送/通道")
        if guards_seed:
            tags.append("能力之种")
        if guards_boss:
            tags.append("Boss")
        if guards_exp_monster:
            tags.append("经验怪")
        if inner_doors:
            tags.append("深层门区")
        if specs_in:
            tags.append("特殊事件/机关")
        if not tags:
            tags.append("关键推进道具")
        reason_parts.append(f"守卫关键推进要素（{'、'.join(tags)}）")
    elif (
        cost_item
        and key_item_id in KEY_ITEM_ID_TO_COLOR
        and key_pocket_delta.get(key_item_id, 0) < 0
        and any(k != key_item_id and v > 0 for k, v in key_pocket_delta.items())
    ):
        kind = "key_exchange_pocket"
        gained = [
            f"{KEY_ITEM_ID_TO_NAME.get(k, str(k))}+{v}"
            for k, v in key_pocket_delta.items()
            if k != key_item_id and v > 0
        ]
        spent = abs(key_pocket_delta.get(key_item_id, 0))
        reason_parts.append(
            f"有限一次性跨色钥匙置换口袋（耗 {KEY_ITEM_ID_TO_NAME[key_item_id]}×{spent} → 得 {'、'.join(gained)}）"
        )
    elif has_hostile_monster:
        kind = "resource_door"
        reason_parts.append("门后含敌对守卫（战斗型可选门，非无战损纯属性能力门，不适用后期必亏剪枝）")
    elif any(v > 0 for v in stat_gains.values()) and strict_net_key_spend and not chained_doors:
        kind = "ability_door"
        stat_str = "、".join(f"{k}+{v}" for k, v in sorted(stat_gains.items()))
        reason_parts.append(f"纯属性能力门（{stat_str}），开局未咸则后期再开必亏")
    elif any(v > 0 for v in stat_gains.values()) and chained_doors:
        kind = "resource_door"
        stat_str = "、".join(f"{k}+{v}" for k, v in sorted(stat_gains.items()))
        reason_parts.append(
            f"连续多门序列增益门（{stat_str}，需连开 {1 + len(chained_doors)} 扇门，非单门立即可得属性，不适用单门后期必亏剪枝）"
        )
    elif any(v > 0 for v in stat_gains.values()):
        kind = "resource_door"
        reason_parts.append("免消耗/零净耗或净赚钥匙的增益门（非净耗钥匙能力门，不适用后期必亏剪枝）")
    else:
        kind = "resource_door"
        reason_parts.append("仅含回复/金币/同色钥匙或冗余通路，无永久属性与主线推进")

    return DoorClassification(
        door_id=norm.target_door_id,
        kind=kind,
        stat_gain_summary=stat_gains,
        key_pocket_delta=key_pocket_delta,
        key_item_id=key_item_id,
        key_cost=key_cost,
        cost_item=cost_item,
        guards_progression=guards_progression,
        guards_seed=guards_seed,
        guards_exp_monster=guards_exp_monster,
        guards_boss=guards_boss,
        guards_portal=guards_portal,
        sibling_door_ids=sibling_door_ids,
        reason="；".join(reason_parts),
    )


# ---------------------------------------------------------------------------
# 3. Ability Door Dominance Tracker — Strict No-Late-Skim Pruning (F7)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class AbilityDoorDominanceTracker:
    """Immutable dominance tracker enforcing No-Late-Skim pruning on pure-stat ability doors.

    Invariant: ONLY verified pure-stat `ability_door` IDs (never `mandatory_progression`,
    `key_exchange_pocket`, `symmetric_entry`, or any door guarding seeds/EXP/boss/portals)
    should be passed to `register_openable` / `mark_skipped_after_combat`.
    """
    initially_openable: frozenset[str] = frozenset()
    declined_ability_doors: frozenset[str] = frozenset()

    def register_openable(
        self,
        openable_ability_doors: Iterable[str],
    ) -> AbilityDoorDominanceTracker:
        """Record newly reachable pure-stat ability doors upon entering a region."""
        new_doors = frozenset(str(d) for d in openable_ability_doors if d)
        if not new_doors or new_doors.issubset(self.initially_openable):
            return self
        return AbilityDoorDominanceTracker(
            initially_openable=self.initially_openable | new_doors,
            declined_ability_doors=self.declined_ability_doors,
        )

    def mark_skipped_after_combat(
        self,
        openable_ability_doors: Iterable[str],
    ) -> AbilityDoorDominanceTracker:
        """Permanently decline pure-stat ability doors that were openable before taking combat."""
        skipped = frozenset(str(d) for d in openable_ability_doors if d)
        if not skipped:
            return self
        new_init = self.initially_openable | skipped
        new_declined = self.declined_ability_doors | skipped
        if new_init == self.initially_openable and new_declined == self.declined_ability_doors:
            return self
        return AbilityDoorDominanceTracker(
            initially_openable=new_init,
            declined_ability_doors=new_declined,
        )

    def is_pruned(self, door_id: str) -> bool:
        """Return True iff `door_id` was skipped before combat and is permanently pruned."""
        return str(door_id) in self.declined_ability_doors

    @staticmethod
    def is_prunable_classification(cls: DoorClassification) -> bool:
        """Return True ONLY for uncontested, strict net-key-spending pure-stat `ability_door`."""
        return (
            cls.kind == "ability_door"
            and cls.cost_item is True
            and cls.key_cost > 0
            and cls.key_item_id in KEY_ITEM_ID_TO_COLOR
            and cls.key_pocket_delta.get(cls.key_item_id, 0) < 0
            and not any(v > 0 for v in cls.key_pocket_delta.values())
            and not cls.guards_progression
            and not cls.guards_seed
            and not cls.guards_exp_monster
            and not cls.guards_boss
            and not cls.guards_portal
        )

    @classmethod
    def filter_prunable_ability_doors(
        cls,
        classifications: Mapping[str, DoorClassification],
    ) -> frozenset[str]:
        """Return the strict subset of `door_id`s eligible for No-Late-Skim pruning."""
        return frozenset(
            did
            for did, dcls in classifications.items()
            if cls.is_prunable_classification(dcls)
        )


# ---------------------------------------------------------------------------
# 4. Campaign & Residual Key Economy Summary Helper
# ---------------------------------------------------------------------------

def _event_name_implied_key_id(event_name: str) -> Optional[int]:
    low = str(event_name or "").lower()
    if "yellow" in low:
        return 1
    if "blue" in low:
        return 2
    if "red" in low:
        return 3
    if "green" in low:
        return 4
    return None


def _extract_item_count(raw: Any) -> int:
    if isinstance(raw, Mapping):
        raw = raw.get("count", raw.get("value", 0))
    if isinstance(raw, bool) or raw is None:
        return 0
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 0


def summarize_campaign_key_economy(
    campaign: Any,
    db: Optional[ScarletDatabase] = None,
    *,
    difficulty: int = 1,
    include_classifications: bool = True,
) -> dict[str, Any]:
    """Compute exact per-color `{1..4}` key supply, door demand, deficits, and exchange policy.

    Accepts:
    - a map ID string (e.g. `"C1_Relic"`, `"C4_Clocktower"`, `"M15_WitchForest"`),
    - a loaded level JSON dict (`db.load_level(...)`), OR
    - a live `ScarletResidualState` (computes remaining supply & demand from live save).

    Deduplicates identical `(room_id, event, pos)` doors (fixing `Temple_13` `door2`),
    excludes `easy_only` pickups/doors when `difficulty >= 1`, and sums exact
    `check_item_value` per key color.
    """
    database = db or ScarletDatabase()
    enemies_codex = database.get_codex("enemies").get("entries", {})
    items_codex = database.get_codex("items").get("entries", {})

    map_id = ""
    initial_keys: dict[int, int] = {1: 0, 2: 0, 3: 0, 4: 0}
    rooms_iter: list[tuple[str, Mapping[str, Any], Optional[ResidualRoomState]]] = []
    effective_difficulty = int(difficulty)

    if isinstance(campaign, ScarletResidualState):
        map_id = str(campaign.level_id or "")
        effective_difficulty = int(campaign.snapshot.difficulty)
        ks = campaign.snapshot.keys
        initial_keys = {
            1: int(ks.get("yellow", 0) or 0),
            2: int(ks.get("blue", 0) or 0),
            3: int(ks.get("red", 0) or 0),
            4: int(ks.get("green", 0) or 0),
        }
        level_data = database.load_level(campaign.level_file) if campaign.level_file else {}
        static_rooms = level_data.get("rooms", {}) if isinstance(level_data, Mapping) else {}
        for rid, rroom in campaign.rooms.items():
            sroom = static_rooms.get(rid, {})
            rooms_iter.append((rid, sroom, rroom))
    elif isinstance(campaign, str):
        canonical_id, low = _normalize_map_identifier(campaign, database)
        map_id = canonical_id or campaign
        rel_file: Optional[str] = None
        for cat in ("challenge", "main", "side", "hub"):
            for meta in database.index.get("levels", {}).get(cat, ()):
                if str(meta.get("id") or "").lower() == low or str(meta.get("id") or "") == canonical_id:
                    rel_file = str(meta.get("file") or "")
                    map_id = str(meta.get("id") or map_id)
                    break
            if rel_file:
                break
        if rel_file is None and Path(campaign).is_file():
            import json

            level_data = json.loads(Path(campaign).read_text(encoding="utf-8"))
        elif rel_file:
            level_data = database.load_level(rel_file)
        else:
            level_data = {}
        init_items = (level_data.get("initial_state") or {}).get("items", {})
        if isinstance(init_items, Mapping):
            for cid in (1, 2, 3, 4):
                initial_keys[cid] = _extract_item_count(init_items.get(str(cid), init_items.get(cid, 0)))
        for rid, sroom in (level_data.get("rooms") or {}).items():
            rooms_iter.append((str(rid), sroom, None))
    elif isinstance(campaign, Mapping):
        resolved_index_id = ""
        levels_index = database.index.get("levels", {})
        if campaign.get("challenge_id") is not None:
            cid_num = int(campaign["challenge_id"])
            for meta in levels_index.get("challenge", ()):
                if meta.get("challenge_id") == cid_num:
                    resolved_index_id = str(meta.get("id") or "")
                    break
        elif campaign.get("mission_id") is not None:
            mid_num = int(campaign["mission_id"])
            for cat in ("main", "side", "hub"):
                for meta in levels_index.get(cat, ()):
                    if meta.get("mission_id") == mid_num:
                        resolved_index_id = str(meta.get("id") or "")
                        break
                if resolved_index_id:
                    break

        map_id = resolved_index_id or str(
            campaign.get("id")
            or campaign.get("level_id")
            or campaign.get("mission_key")
            or ""
        )
        if not map_id and campaign.get("challenge_id") is not None:
            map_id = _CHALLENGE_SHORT_ALIASES.get(f"c{int(campaign['challenge_id'])}", "")
        elif not resolved_index_id and campaign.get("challenge_id") is not None and campaign.get("mission_key"):
            map_id = f"C{int(campaign['challenge_id'])}_{campaign['mission_key']}"
        elif not resolved_index_id and campaign.get("mission_id") is not None and campaign.get("mission_key") and not map_id.startswith(("C", "M")):
            map_id = f"M{int(campaign['mission_id']):02d}_{campaign['mission_key']}"

        init_items = (campaign.get("initial_state") or {}).get("items", {})
        if isinstance(init_items, Mapping):
            for cid in (1, 2, 3, 4):
                initial_keys[cid] = _extract_item_count(init_items.get(str(cid), init_items.get(cid, 0)))
        for rid, sroom in (campaign.get("rooms") or {}).items():
            rooms_iter.append((str(rid), sroom, None))

    pickup_keys: dict[int, int] = {1: 0, 2: 0, 3: 0, 4: 0}
    demand: dict[int, int] = {1: 0, 2: 0, 3: 0, 4: 0}
    door_counts_by_color: dict[int, int] = {1: 0, 2: 0, 3: 0, 4: 0}
    multi_key_doors: list[dict[str, Any]] = []
    misnamed_doors: list[dict[str, Any]] = []
    classification_counts: dict[str, int] = {
        "mandatory_progression": 0,
        "ability_door": 0,
        "key_exchange_pocket": 0,
        "resource_door": 0,
        "symmetric_entry": 0,
    }

    for rid, sroom, rroom in rooms_iter:
        src_items = rroom.items if rroom is not None else sroom.get("items", ())
        for it in src_items:
            if rroom is None and effective_difficulty >= 1 and it.get("easy_only"):
                continue
            iid = int(it.get("item_id", 0) or 0)
            if iid in KEY_ITEM_ID_TO_COLOR:
                val = max(1, int(it.get("value", 1) or 1))
                pickup_keys[iid] += val

        src_doors = rroom.doors if rroom is not None else sroom.get("doors", ())
        deduped_doors = _dedup_doors(src_doors)
        dctx = (
            DoorRoomContext(
                room_id=rid,
                static_room=sroom,
                residual_room=rroom,
                enemies_codex=enemies_codex,
                items_codex=items_codex,
                difficulty=effective_difficulty,
            )
            if include_classifications and sroom
            else None
        )
        for d in deduped_doors:
            if rroom is None and effective_difficulty >= 1 and d.get("easy_only"):
                continue
            cid, cval, cost_item = _parse_door_key_spec(d)
            did = canonical_door_id(rid, d)
            if cid in KEY_ITEM_ID_TO_COLOR and cost_item and cval > 0:
                door_counts_by_color[cid] += 1
                demand[cid] += cval
                if cval > 1:
                    multi_key_doors.append({
                        "door_id": did,
                        "room_id": rid,
                        "event": str(d.get("event") or ""),
                        "pos": list(_extract_pos(d) or (0, 0)),
                        "key_item_id": cid,
                        "key_name": KEY_ITEM_ID_TO_NAME[cid],
                        "key_cost": cval,
                    })
                implied = _event_name_implied_key_id(str(d.get("event") or ""))
                if implied is not None and implied != cid:
                    misnamed_doors.append({
                        "door_id": did,
                        "room_id": rid,
                        "event": str(d.get("event") or ""),
                        "implied_key_id": implied,
                        "actual_key_id": cid,
                        "actual_key_cost": cval,
                    })
            if dctx is not None:
                cls = classify_door(did, dctx)
                classification_counts[cls.kind] = classification_counts.get(cls.kind, 0) + 1

    supply = {cid: initial_keys[cid] + pickup_keys[cid] for cid in (1, 2, 3, 4)}
    net = {cid: supply[cid] - demand[cid] for cid in (1, 2, 3, 4)}
    deficit = {cid: max(0, demand[cid] - supply[cid]) for cid in (1, 2, 3, 4)}
    policy = get_map_key_exchange_policy(map_id, database)

    return {
        "map_id": policy.map_id or map_id,
        "difficulty": effective_difficulty,
        "initial_keys": initial_keys,
        "pickup_keys": pickup_keys,
        "supply": supply,
        "demand": demand,
        "net": net,
        "deficit": deficit,
        "door_counts_by_color": door_counts_by_color,
        "multi_key_doors": multi_key_doors,
        "multi_key_door_count": len(multi_key_doors),
        "misnamed_doors": misnamed_doors,
        "classification_counts": classification_counts if include_classifications else {},
        "policy": policy.to_dict(),
    }

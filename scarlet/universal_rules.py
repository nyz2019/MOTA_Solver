"""Universal codex-driven ruleset for Chronicle of Scarlet (Challenge C1–C6 + Main/Side).

Builds directly on `datasets/scarlet/codex/` and the source-verified ATB combat
kernel in `scarlet/cradle_rules.py`, extending support to:
- Full `equips.json` `equipArr` parsing (flat stats, percentage multipliers,
  physical/magic resistance & damage multipliers, shield effectiveness, lifesteal).
- 45+ source-faithful / codex-parameterized combat, aura, and active-skill traits
  covering Challenge modes C1–C6 and Main/Side campaigns.
- Explicit overworld-hazard detection (`阻击`, `伏击`, `追猎`, `忌禁封印`,
  `光铸机动`, `幻影守护`, `电荷涌动`, `暗刃`, `风暴连箭`) surfaced in warnings.
- Strict honesty: any monster carrying an unmodeled combat skill sets
  `exact=False` and enumerates `unverified_skills`.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
import math
from typing import Any, Iterable, Mapping, Optional, Sequence

from scarlet.cradle_rules import (
    VERIFIED_CRADLE_TRAITS,
    _enemy_param,
    _godot_snappedi,
    simulate_cradle_battle,
)
from scarlet.live_save import LiveSaveSnapshot, ResidualRoomState, ScarletDatabase

# Combat / aura skills modeled in `simulate_universal_battle` beyond C1-Relic
UNIVERSAL_COMBAT_SKILLS = frozenset({
    # Room-wide auras
    "愤怒之火",
    "共亡协志",
    "坍雪寒裘",
    # Passive / pre-battle stat modifiers
    "速战固守",
    "暴怒",
    "勇者骄傲",
    "嗜血",
    "无心无血",
    "残躯腐心",
    # Mitigation / shield / reflection
    "护身鳞甲",
    "圣盾格挡",
    "紧急格挡",
    "反击风暴",
    "业火焚躯",
    # Normal-attack modifiers
    "烈火强袭",
    "魔化武器",
    "裂甲打击",
    "钢刃流火",
    # Active / instant / charge skills
    "勇气之拳",
    "光之心",
    "奥能净化",
    "法力飞弹",
    "饱和充能",
    "腐蚀之毒",
    "速效坚盾",
    "不洁狂热",
    "冰封禁制",
    "岩浆迸发",
    "雪崩",
    # First-strike / turn override
    "威吓",
    "招牌技",
    "猩红诅咒",
    # C2-C6 high-frequency combat / aura / map-state skills
    "以太涸绝阵",
    "陷阵之志",
    "晶体共鸣",
    "溯洄",
    "溯游",
    "炼金矩阵",
    "水天一色",
    "魔能迸射",
    "晶化以太",
    "侵体毒素",
    "不灭之躯",
    "凡庸之恶",
})

# Non-melee tags with zero effect on a 1v1 melee duel
PURE_OVERWORLD_TAGS = frozenset({
    "人工制品",
    "适应装甲",
    "飞行姿态",
    "绝望祷言",
})

# Overworld hazard / movement-triggered tags (surfaced as tactical warnings)
OVERWORLD_HAZARD_SKILLS = frozenset({
    "暗刃",
    "风暴连箭",
    "阻击",
    "伏击",
    "追猎",
    "忌禁封印",
    "光铸机动",
    "幻影守护",
    "电荷涌动",
    "奇点炸裂",
    "列阵之军",
    "真实视域",
})

# Ally-only skill markers (`codex/skills.json:20203-20205, 20220`): friendly units cannot be attacked
ALLIED_UNIT_SKILLS = frozenset({
    "自卫反击",
    "无畏冲锋",
    "军团协同",
    "火之祝福",
})
ALLY_ONLY_SKILLS = ALLIED_UNIT_SKILLS

# 6 Talent Branch Combat States + Tier-5 Awakening Talent IDs
BRANCH_STATES = frozenset({"威压", "复仇", "真红", "协奏", "充盈", "夜影"})
AWAKENING_TALENT_IDS = frozenset({11, 24, 37, 59, 72, 85})

# 6 Mutually Exclusive Unique Equipment Categories (`codex/equips.json`)
UNIQUE_EQUIP_CATEGORIES: tuple[str, ...] = (
    "鞋类",
    "魔盾类",
    "挂坠类",
    "魔药类",
    "钥匙盒类",
    "传奇级别",
)
_UNIQUE_LABEL_TO_CATEGORY: dict[int, str] = {
    7: "鞋类",
    12: "魔盾类",
    14: "挂坠类",
    13: "魔药类",
    11: "钥匙盒类",
}

# All 10 Ability Seeds (`codex/items.json:74-83`):
# item_id -> (base_field, eff_field, stat_key, levels_cap_key, eq_flat_key, eq_pct_key, delta)
ABILITY_SEED_SPEC: dict[int, tuple[str, str, str, str, str, str, int]] = {
    74: ("base_atk", "atk", "atk", "atkmax", "atk", "atk_pct", 2),
    75: ("base_def", "defense", "def", "defmax", "def", "def_pct", 2),
    76: ("base_spd", "spd", "spd", "spdmax", "spd", "spd_pct", 1),
    77: ("base_mdef", "mdef", "mdef", "mdefmax", "mdef", "mdef_pct", 6),
    78: ("base_max_hp", "max_hp", "max_hp", "maxhpmax", "max_hp", "max_hp_pct", 200),
    79: ("base_atk", "atk", "atk", "atkmax", "atk", "atk_pct", 10),
    80: ("base_def", "defense", "def", "defmax", "def", "def_pct", 10),
    81: ("base_spd", "spd", "spd", "spdmax", "spd", "spd_pct", 5),
    82: ("base_mdef", "mdef", "mdef", "mdefmax", "mdef", "mdef_pct", 30),
    83: ("base_max_hp", "max_hp", "max_hp", "maxhpmax", "max_hp", "max_hp_pct", 1000),
}

# All skills recognized by the universal ruleset without setting `exact=False`
VERIFIED_UNIVERSAL_SKILLS = (
    VERIFIED_CRADLE_TRAITS
    | UNIVERSAL_COMBAT_SKILLS
    | PURE_OVERWORLD_TAGS
    | OVERWORLD_HAZARD_SKILLS
)

# Backwards-compatible alias
_VERIFIED_COMBAT_SKILLS = VERIFIED_UNIVERSAL_SKILLS

# Flat `equipArr` keys from codex/equips.json -> hero stat keys
_EQUIP_STAT_MAP = {
    "ATK": "atk",
    "DEF": "def",
    "MDEF": "mdef",
    "SPD": "spd",
    "MAXHP": "max_hp",
    "MAXMP": "max_mp",
    "MAXSP": "max_mp",
}

_EQUIP_PCT_MAP = {
    "ATKPER": "atk_pct",
    "DEFPER": "def_pct",
    "MDEFPER": "mdef_pct",
    "SPDPER": "spd_pct",
    "MAXHPPER": "max_hp_pct",
}


@dataclass(frozen=True)
class SoulWaterSpec:
    """Exact capabilities of `玲珑魂水` Lv0–8 (`codex/items.json:89-97`)."""

    level: int
    max_bp: int
    heal_pct: float
    heal_mp: int
    yellow_door_bp_cost: Optional[int]
    blue_door_bp_cost: Optional[int]
    red_door_bp_cost: Optional[int] = None
    green_door_bp_cost: Optional[int] = None


_SOUL_WATER_BY_LEVEL: dict[int, SoulWaterSpec] = {
    0: SoulWaterSpec(0, 0, 0.0, 0, None, None, None, None),
    1: SoulWaterSpec(1, 3, 0.20, 0, None, None, None, None),
    2: SoulWaterSpec(2, 5, 0.20, 0, None, None, None, None),
    3: SoulWaterSpec(3, 6, 0.20, 2, None, None, None, None),
    4: SoulWaterSpec(4, 8, 0.20, 2, None, None, None, None),
    5: SoulWaterSpec(5, 9, 0.25, 2, 1, None, None, None),
    6: SoulWaterSpec(6, 11, 0.25, 2, 1, None, None, None),
    7: SoulWaterSpec(7, 13, 0.25, 2, 1, 3, None, None),
    8: SoulWaterSpec(8, 15, 0.30, 3, 1, 3, None, None),
}


def soul_water_spec_for_level(level: int) -> SoulWaterSpec:
    """Return `SoulWaterSpec` for an integer soul-water tier `0..8`."""
    clamped = max(0, min(8, int(level)))
    return _SOUL_WATER_BY_LEVEL[clamped]


def soul_water_capabilities(items: Mapping[int | str, int]) -> SoulWaterSpec:
    """Determine highest owned `玲珑魂水` tier (`items 90..97`) and its exact capabilities.

    Accepts both `int` and numeric `str` keys in `items`.
    """
    best_level = 0
    if items:
        for raw_k, raw_v in items.items():
            if isinstance(raw_k, bool) or isinstance(raw_v, bool):
                continue
            try:
                cnt = int(raw_v or 0)
            except (TypeError, ValueError):
                continue
            if cnt <= 0:
                continue
            try:
                item_id = int(raw_k)
            except (TypeError, ValueError):
                continue
            if 90 <= item_id <= 97:
                lvl = item_id - 89
                if lvl > best_level:
                    best_level = lvl
    return _SOUL_WATER_BY_LEVEL[best_level]


def can_open_door_with_bp(
    items: Mapping[int | str, int],
    key_item_id: int,
    door_count: int,
    blood_point: int,
) -> tuple[bool, int]:
    """Check if `door_count` doors of color `key_item_id` can legally be opened using BP.

    Exact game rules (`codex/items.json:90-97`):
    - Lv0–4 (including all C1–C6 challenges): NEVER allowed for any door.
    - Lv5–6: Yellow (`key_item_id == 1`) costs 1 BP per key; Blue/Red/Green never allowed.
    - Lv7–8: Yellow (`1`) costs 1 BP per key; Blue (`2`) costs 3 BP per key; Red (`3`)/Green (`4`) never allowed.
    """
    if isinstance(key_item_id, bool) or isinstance(door_count, bool) or isinstance(blood_point, bool):
        return False, 0
    if door_count <= 0 or blood_point <= 0:
        return False, 0
    spec = soul_water_capabilities(items)
    if key_item_id == 1:
        unit_cost = spec.yellow_door_bp_cost
    elif key_item_id == 2:
        unit_cost = spec.blue_door_bp_cost
    else:
        return False, 0
    if unit_cost is None:
        return False, 0
    total_cost = unit_cost * int(door_count)
    if blood_point < total_cost:
        return False, 0
    return True, total_cost


def apply_heal_with_blood_pool(
    hp: int,
    max_hp: int,
    hp_pool: int,
    heal_amount: int,
    has_blood_pool: bool,
    fill_ratio: float = 1.0,
) -> tuple[int, int]:
    """Apply healing while preserving overheal and banking overflow into `血精石` (`hp_pool`).

    - Never reduces `hp` when already overhealed (`hp > max_hp`) or above `fill_ratio`.
    - Fills `hp` up to `max(hp, int(max_hp * fill_ratio))`.
    - Banks remaining positive heal 1:1 into `hp_pool` iff `has_blood_pool=True`.
    """
    if heal_amount <= 0:
        return hp, hp_pool
    f_ratio = float(fill_ratio)
    ratio = 1.0 if not math.isfinite(f_ratio) else max(0.0, min(1.0, f_ratio))
    fill_target = max(0, int(max_hp * ratio))
    effective_cap = max(hp, fill_target)
    to_hp = min(int(heal_amount), max(0, effective_cap - hp))
    overflow = int(heal_amount) - to_hp
    new_hp = hp + to_hp
    new_pool = (hp_pool + overflow) if has_blood_pool else hp_pool
    return new_hp, new_pool


def withdraw_blood_pool(
    hp: int,
    max_hp: int,
    hp_pool: int,
    fill_ratio: float = 1.0,
) -> tuple[int, int, int]:
    """Withdraw HP from `血精石` blood pool (`R` key) up to `int(max_hp * fill_ratio)`.

    Returns `(new_hp, new_hp_pool, withdrawn)`. Never lowers overheal HP.
    """
    if hp_pool <= 0:
        return hp, hp_pool, 0
    f_ratio = float(fill_ratio)
    ratio = 1.0 if not math.isfinite(f_ratio) else max(0.0, min(1.0, f_ratio))
    fill_target = max(0, int(max_hp * ratio))
    needed = max(0, fill_target - hp)
    withdrawn = min(int(hp_pool), needed)
    return hp + withdrawn, hp_pool - withdrawn, withdrawn


def is_allied_unit(enemy_skills: Any) -> bool:
    """Return True if a unit carries any ally-only skill (`自卫反击`, `无畏冲锋`, `军团协同`, `火之祝福`)."""
    if not enemy_skills:
        return False
    if isinstance(enemy_skills, Mapping):
        return any(str(k) in ALLIED_UNIT_SKILLS for k in enemy_skills.keys())
    if isinstance(enemy_skills, str):
        return enemy_skills in ALLIED_UNIT_SKILLS
    if isinstance(enemy_skills, Iterable):
        for item in enemy_skills:
            if isinstance(item, Mapping):
                name = str(item.get("name") or item.get("skillName") or "")
                if name in ALLIED_UNIT_SKILLS:
                    return True
            elif str(item) in ALLIED_UNIT_SKILLS:
                return True
    return False


def get_equip_unique_categories(
    equip_or_id: int | str | Mapping[str, Any],
    db: Optional[ScarletDatabase] = None,
) -> tuple[str, ...]:
    """Return all mutually exclusive unique-equipment categories for an equip entry or ID."""
    entry: Optional[Mapping[str, Any]] = None
    if isinstance(equip_or_id, Mapping):
        entry = equip_or_id
    elif db is not None:
        raw = db.get_codex("equips").get("entries", {}).get(str(equip_or_id))
        if isinstance(raw, Mapping):
            entry = raw
    if entry is None:
        return ()

    found: list[str] = []
    labels_raw = entry.get("equipLabel") or ()
    labels: set[int] = set()
    for lbl in labels_raw:
        try:
            labels.add(int(lbl))
        except (TypeError, ValueError):
            continue
    note = str(entry.get("equipNote") or "")
    name = str(entry.get("equipName") or "")

    for cat in UNIQUE_EQUIP_CATEGORIES:
        if cat == "传奇级别":
            is_deprecated = (name in ("作废", "废弃")) or (10 in labels) or (8 in labels) or (999 in labels)
            if (
                "传奇级别装备同时只能装备一件" in note
                or (int(entry.get("equipLevel", 0) or 0) == 5 and not is_deprecated)
            ):
                found.append(cat)
        else:
            label_match = any(_UNIQUE_LABEL_TO_CATEGORY.get(lbl) == cat for lbl in labels)
            note_match = f"{cat}装备同时只能装备一件" in note
            if label_match or note_match:
                found.append(cat)
    return tuple(found)


def get_equip_unique_category(
    equip_or_id: int | str | Mapping[str, Any],
    db: Optional[ScarletDatabase] = None,
) -> Optional[str]:
    """Return the primary mutually exclusive unique category (if any) for an equip entry or ID."""
    cats = get_equip_unique_categories(equip_or_id, db)
    return cats[0] if cats else None


def find_unique_equip_conflicts(
    equip_ids: Iterable[int | str],
    db: ScarletDatabase,
) -> dict[str, list[int]]:
    """Detect conflicting equipped items sharing any of the 6 unique categories."""
    by_cat: dict[str, list[int]] = {}
    for raw_eid in equip_ids:
        if raw_eid in (None, "", "0", 0):
            continue
        try:
            eid = int(raw_eid)
        except (TypeError, ValueError):
            continue
        for cat in get_equip_unique_categories(eid, db):
            by_cat.setdefault(cat, []).append(eid)
    return {cat: ids for cat, ids in by_cat.items() if len(ids) > 1}


check_unique_equip_conflicts = find_unique_equip_conflicts


@dataclass(frozen=True)
class RoomCombatContext:
    """Room-wide dynamic combat modifiers derived from alive/dead monsters in the room."""

    aura_max_hp_bonus: float = 0.0
    aura_atk_bonus: float = 0.0
    alive_remnants: int = 0
    remnant_kills_on_map: int = 0
    alive_ice_elements: int = 0
    ether_drain_active: bool = False
    alive_constructs: int = 0
    alive_water_elements: int = 0
    commander_positions: tuple[tuple[int, int], ...] = ()
    allied_atk_bonus: float = 0.0
    map_has_mediocrity_evil: bool = False


@dataclass(frozen=True)
class HeroEffectiveStats:
    """Effective combat/progression stats derived from live save + equipped codex bonuses."""

    level: int
    hp: int
    max_hp: int
    mp: int
    max_mp: int
    atk: int
    defense: int
    mdef: int
    spd: int
    exp: int
    gold: int
    blood_point: int
    hp_pool: int
    base_atk: int
    base_def: int
    base_mdef: int
    base_spd: int
    equip_bonus: dict[str, int]
    has_blood_slash: bool
    phys_res: float = 0.0
    mag_res: float = 0.0
    phys_dmg_mult: float = 1.0
    mag_dmg_mult: float = 1.0
    shield_effect_mult: float = 1.0
    lifesteal: float = 0.0
    hp_get_mult: float = 1.0
    active_map_skills: tuple[str, ...] = ()
    base_max_hp: int = 0
    equip_pct: dict[str, float] = field(default_factory=dict)
    equipped_ids: tuple[str, ...] = ()
    extra_attack_dmg_mult: float = 1.0
    atk_mag_bonus_ratio: float = 0.0
    mag_pen: float = 0.0
    phys_pen: float = 0.0
    def_ignore_ratio: float = 0.0
    map_dmg_mult: float = 1.0
    map_dmg_res: float = 0.0
    skill_dmg_mult: float = 1.0
    skill_heal_mult: float = 1.0
    enmity_bonus: float = 0.0
    stamina_bonus: float = 0.0
    preemptive_hits: int = 0
    immune_normal_hits: int = 0
    reflect_def_true_ratio: float = 0.0
    post_battle_aoe_true_ratio: float = 0.0
    mana_core_refills: int = 0
    mana_core_refill_amount: int = 0
    enemy_atk_debuff_ratio: float = 0.0
    key_box_bonus: tuple[int, int] = (0, 0)
    active_branches: frozenset[str] = frozenset()
    stealth_stacks: int = 0
    has_mastered_awakening: bool = False
    poison_stacks: int = 0
    weiya_hp_threshold: float = 0.50


# Contract alias (`PROJECT.md` / `SCOPE.md`)
HeroStats = HeroEffectiveStats


@dataclass(frozen=True)
class BattleAssessment:
    """Detailed combat evaluation for one monster under current hero stats."""

    event_name: str
    enemy_id: int
    name: str
    room_id: str
    pos: tuple[int, int]
    enemy_hp: int
    enemy_max_hp: int
    exp: int
    gold: int
    loss: Optional[int]
    can_survive: bool
    exact: bool
    unverified_skills: tuple[str, ...]
    q_casts: int = 0
    q_mp_cost: int = 0
    q_net_hp_loss: Optional[int] = None
    q_hp_saved: int = 0
    q_kills_without_melee: bool = False
    post_battle_mp_gain: int = 1
    overworld_hazards: tuple[str, ...] = ()


def _norm_ratio(val: float) -> float:
    """Normalize percentage values: `25` -> `0.25`, `1` -> `0.01`, `0.25` -> `0.25`, `-20` -> `-0.20`."""
    return _parse_percent_ratio(val, 0.0)


def _parse_skill_float(param: Any, default: float = 0.0) -> float:
    if isinstance(param, bool):
        return default
    if isinstance(param, (int, float)):
        return float(param)
    if isinstance(param, str):
        s = param.strip().rstrip("%")
        if not s:
            return default
        try:
            v = float(s)
            return v / 100.0 if "%" in param else v
        except ValueError:
            return default
    return default


def _parse_percent_ratio(param: Any, default_pct: float = 0.0) -> float:
    """Parse a percentage skill parameter into a ratio without double-dividing `%` strings.

    Examples: `"1"` -> `0.01`, `"2"` -> `0.02`, `"10"` -> `0.10`, `"10%"` -> `0.10`,
    `0.10` -> `0.10`, `"-20"` -> `-0.20`, `-0.20` -> `-0.20`, `"250"` -> `2.50`, `"500%"` -> `5.00`.
    """
    if param is None or isinstance(param, bool):
        return default_pct / 100.0
    if isinstance(param, (int, float)):
        v = float(param)
        if 0.0 < abs(v) < 1.0:
            return v
        return v / 100.0
    if isinstance(param, str):
        s = param.strip()
        if not s:
            return default_pct / 100.0
        has_pct = "%" in s
        num_str = s.rstrip("%").strip()
        if not num_str:
            return default_pct / 100.0
        try:
            v = float(num_str)
        except ValueError:
            return default_pct / 100.0
        if has_pct:
            return v / 100.0
        if 0.0 < abs(v) < 1.0:
            return v
        return v / 100.0
    return default_pct / 100.0


def _split_raw_skill_parts(param: Any) -> list[Any]:
    """Split slash-separated raw skill parameter tokens without stripping `%`."""
    if param is None or isinstance(param, bool):
        return []
    if isinstance(param, (int, float)):
        return [param]
    if isinstance(param, str):
        return [p.strip() for p in param.split("/") if p.strip() != ""]
    return []


def _skill_part_float(parts: list[Any], idx: int, default: float) -> float:
    if idx < len(parts):
        return _parse_skill_float(parts[idx], default)
    return default


def _skill_part_percent(parts: list[Any], idx: int, default_pct: float) -> float:
    if idx < len(parts):
        return _parse_percent_ratio(parts[idx], default_pct)
    return default_pct / 100.0


def _parse_skill_parts(param: Any, defaults: tuple[float, ...]) -> tuple[float, ...]:
    """Parse slash-separated numeric parameters like `'3/300/10/10'`."""
    if param is None:
        return defaults
    if isinstance(param, (int, float)):
        out = list(defaults)
        if out:
            out[0] = float(param)
        return tuple(out)
    if isinstance(param, str):
        raw_parts = [p.strip() for p in param.split("/") if p.strip() != ""]
        out = list(defaults)
        for i, part in enumerate(raw_parts):
            if i >= len(out):
                break
            out[i] = _parse_skill_float(part, out[i])
        return tuple(out)
    return defaults


def compute_equip_modifiers(
    equip_slots: dict[str, Optional[str]],
    equips_codex: dict[str, Any],
) -> tuple[dict[str, int], dict[str, float]]:
    """Compute `(flat_bonuses, pct_and_combat_modifiers)` from equipped codex entries."""
    flat = {"atk": 0, "def": 0, "mdef": 0, "spd": 0, "max_hp": 0, "max_mp": 0}
    mods = {
        "atk_pct": 0.0,
        "def_pct": 0.0,
        "mdef_pct": 0.0,
        "spd_pct": 0.0,
        "max_hp_pct": 0.0,
        "phys_res": 0.0,
        "mag_res": 0.0,
        "phys_dmg_pct": 0.0,
        "mag_dmg_pct": 0.0,
        "shield_effect_pct": 0.0,
        "lifesteal": 0.0,
        "hp_get_pct": 0.0,
        # 9 additional codex equipArr modifiers (exact verified scales)
        "extra_attack_dmg_pct": 0.0,  # EXTATKRAT (int %, ÷ 100)
        "atk_mag_bonus_ratio": 0.0,   # ATKMAGDAM (int %, ÷ 100)
        "mag_pen": 0.0,               # MAGRESBRK (decimal float, do NOT ÷ 100)
        "map_dmg_pct": 0.0,           # MAPDAMRAT (int %, ÷ 100)
        "map_dmg_res": 0.0,           # MAPDAMRES (int %, ÷ 100)
        "skill_dmg_pct": 0.0,         # SKDAMRAT (int %, ÷ 100)
        "skill_heal_pct": 0.0,        # SKHEAL (decimal float, e.g. 1.5 = +150%)
        "enmity_bonus": 0.0,          # ENMITY (decimal float)
        "stamina_bonus": 0.0,         # STAMINA (decimal float)
    }
    for eid in equip_slots.values():
        if not eid:
            continue
        entry = equips_codex.get(str(eid))
        if not isinstance(entry, dict):
            continue
        arr = entry.get("equipArr") or {}
        if not isinstance(arr, dict):
            continue
        for k, val in arr.items():
            if not isinstance(val, (int, float)):
                continue
            ku = str(k).upper()
            fval = float(val)
            if ku in _EQUIP_STAT_MAP:
                flat[_EQUIP_STAT_MAP[ku]] += int(val)
            elif ku in _EQUIP_PCT_MAP:
                mods[_EQUIP_PCT_MAP[ku]] += fval
            elif ku == "PHYDAMRES":
                mods["phys_res"] += fval / 100.0
            elif ku == "MAGDAMRES":
                mods["mag_res"] += fval / 100.0
            elif ku == "ALLDAMRES":
                mods["phys_res"] += fval / 100.0
                mods["mag_res"] += fval / 100.0
            elif ku == "ATKDAMRES":
                mods["phys_res"] += fval / 100.0
            elif ku == "PHYDAMRAT":
                mods["phys_dmg_pct"] += fval / 100.0
            elif ku == "MAGDAMRAT":
                mods["mag_dmg_pct"] += fval / 100.0
            elif ku == "ALLDAMRAT":
                mods["phys_dmg_pct"] += fval / 100.0
                mods["mag_dmg_pct"] += fval / 100.0
            elif ku == "MDEFEFFECT":
                mods["shield_effect_pct"] += fval
            elif ku == "ATKVAM":
                mods["lifesteal"] += _parse_percent_ratio(fval, 0.0)
            elif ku == "HPGETRAT":
                mods["hp_get_pct"] += fval
            elif ku == "EXTATKRAT":
                mods["extra_attack_dmg_pct"] += fval / 100.0
            elif ku == "ATKMAGDAM":
                mods["atk_mag_bonus_ratio"] += fval / 100.0
            elif ku == "MAGRESBRK":
                mods["mag_pen"] += fval
            elif ku == "MAPDAMRAT":
                mods["map_dmg_pct"] += fval / 100.0
            elif ku == "MAPDAMRES":
                mods["map_dmg_res"] += fval / 100.0
            elif ku == "SKDAMRAT":
                mods["skill_dmg_pct"] += fval / 100.0
            elif ku == "SKHEAL":
                mods["skill_heal_pct"] += fval
            elif ku == "ENMITY":
                mods["enmity_bonus"] += fval
            elif ku == "STAMINA":
                mods["stamina_bonus"] += fval
    return flat, mods


def compute_equip_bonuses(
    equip_slots: dict[str, Optional[str]],
    equips_codex: dict[str, Any],
) -> dict[str, int]:
    """Sum flat stat bonuses from equipped weapon and accessories."""
    flat, _ = compute_equip_modifiers(equip_slots, equips_codex)
    return flat


def compute_hero_effective_stats(
    snapshot: LiveSaveSnapshot,
    db: ScarletDatabase,
    *,
    override_equip: Optional[dict[str, Optional[str]]] = None,
    active_branches: Optional[Iterable[str]] = None,
    stealth_stacks: int = 0,
    poison_stacks: int = 0,
) -> HeroEffectiveStats:
    """Compute effective hero stats by combining live save base stats with equipped codex bonuses."""
    equips_codex = db.get_codex("equips").get("entries", {})
    active_equip = override_equip if override_equip is not None else snapshot.equip
    bonus, mods = compute_equip_modifiers(active_equip, equips_codex)
    st = snapshot.stats
    talents = snapshot.talents or {}

    equipped_ids_list: list[str] = [str(eid) for eid in active_equip.values() if eid not in (None, "", "0")]
    equipped_set = set(equipped_ids_list)

    base_atk = int(st.get("atk", 0))
    base_def = int(st.get("def", 0))
    base_mdef = int(st.get("mdef", 0))
    base_spd = int(st.get("spd", 0))
    base_max_hp = int(st.get("max_hp", 0))
    max_mp = int(st.get("max_mp", 0)) + bonus["max_mp"]
    raw_hp = int(st.get("hp", 0))
    mp = int(st.get("mp", 0))

    # Derive 6 branch states (威压 / 复仇 / 真红 / 协奏 / 充盈 / 夜影)
    est_max_hp = max(1, int(math.floor((base_max_hp + bonus["max_hp"]) * max(0.05, 1.0 + mods["max_hp_pct"]) + 1e-9))) if base_max_hp > 0 else 0
    has_dusk = int(talents.get("16", 0) or 0) >= 2  # 薄暝 shifts HP threshold to 60%
    weiya_hp_threshold = 0.60 if has_dusk else 0.50
    derived_branches: set[str] = set()
    if active_branches is not None:
        derived_branches.update(b for b in active_branches if b in BRANCH_STATES)
    else:
        if est_max_hp > 0:
            if has_dusk:
                if raw_hp > est_max_hp * weiya_hp_threshold:
                    derived_branches.add("威压")
                elif raw_hp < est_max_hp * weiya_hp_threshold:
                    derived_branches.add("复仇")
            else:
                if raw_hp * 2 > est_max_hp:
                    derived_branches.add("威压")
                elif raw_hp * 2 < est_max_hp:
                    derived_branches.add("复仇")
        has_c5_branch = any(int(talents.get(str(tid), 0) or 0) > 0 for tid in range(63, 76))
        if has_c5_branch and max_mp > 0 and mp >= max_mp:
            derived_branches.add("充盈")

    branches_frozen = frozenset(derived_branches)
    has_mastered_awakening = any(int(talents.get(str(tid), 0) or 0) >= 2 for tid in AWAKENING_TALENT_IDS)

    # Key unique equipment passive hooks (strictly inactive on C1 baseline)
    preemptive_hits = 0
    immune_normal_hits = 0
    reflect_def_true_ratio = 0.0
    post_battle_aoe_true_ratio = 0.0
    mana_core_refills = 0
    mana_core_refill_amount = 0
    enemy_atk_debuff_ratio = 0.0
    key_box_bonus = (0, 0)
    phys_pen = 0.0
    def_ignore_ratio = 0.0

    # 69 轻灵便鞋: 2 preemptive hits before enemy ATB ticks
    if "69" in equipped_set:
        preemptive_hits += 2
    # 匿影 stealth also grants 2 preemptive hits
    if stealth_stacks > 0:
        preemptive_hits += 2
    # 85 月之坠饰: immune to first 2 normal attacks; in 【协奏】: +15% dmg & -10% enemy ATK with 杖
    if "85" in equipped_set:
        immune_normal_hits += 2
        if "协奏" in branches_frozen:
            mods["phys_dmg_pct"] += 0.15
            mods["mag_dmg_pct"] += 0.15
            weapon_id = active_equip.get("weapon")
            weapon_entry = equips_codex.get(str(weapon_id)) if weapon_id else None
            if isinstance(weapon_entry, dict) and 6 in (weapon_entry.get("equipLabel") or ()):
                enemy_atk_debuff_ratio += 0.10
    # 168 影袭: post-battle 50% ATK true damage to adjacent tiles
    if "168" in equipped_set:
        post_battle_aoe_true_ratio = max(post_battle_aoe_true_ratio, 0.50)
    # 89 神月镜盾: reflect 6% hero DEF true damage on each enemy attack
    if "89" in equipped_set:
        reflect_def_true_ratio += 0.06
    # 96 魔核之心: refills 8 MP when MP hits 0 (up to 3 times per campaign)
    if "96" in equipped_set:
        mana_core_refills = 3
        mana_core_refill_amount = 8
    # 127 暗影魔珠: in 【匿影】 +20%+10%*stacks ATK; otherwise +20% MDEF
    if "127" in equipped_set:
        if stealth_stacks > 0:
            mods["atk_pct"] += 0.20 + 0.10 * stealth_stacks
        else:
            mods["mdef_pct"] += 0.20
    # 63/75/94 钥匙盒类 starting key bonuses
    if "94" in equipped_set:
        key_box_bonus = (3, 1)
    elif "75" in equipped_set:
        key_box_bonus = (3, 0)
    elif "63" in equipped_set:
        key_box_bonus = (1, 0)
    # 86 晨曦魔咒: +6% ATK bonus magic damage on attacks/follow-ups
    if "86" in equipped_set:
        mods["atk_mag_bonus_ratio"] += 0.06
    # Branch weapon passives when corresponding branch state is active
    if "25" in equipped_set and "真红" in branches_frozen:
        mods["phys_dmg_pct"] += 0.08
    if "41" in equipped_set and "协奏" in branches_frozen:
        mods["mag_pen"] += 0.05
    if "35" in equipped_set and "充盈" in branches_frozen:
        mods["atk_pct"] += 0.30
        mods["atk_mag_bonus_ratio"] += 0.07
    if "51" in equipped_set and "夜影" in branches_frozen:
        mods["atk_pct"] += 0.30
        mods["map_dmg_pct"] += 0.20
    # Branch talent hooks (only when explicit high-tier branch states/talents are active)
    if int(talents.get("82", 0) or 0) >= 1:
        def_ignore_ratio += 0.12
    if "夜影" in branches_frozen and int(talents.get("82", 0) or 0) >= 2:
        phys_pen += 0.125
        mods["mag_pen"] += 0.125
    if "协奏" in branches_frozen and int(talents.get("52", 0) or 0) >= 2:
        mods["mag_pen"] += 0.10

    eff_atk = max(0, int(math.floor((base_atk + bonus["atk"]) * max(0.05, 1.0 + mods["atk_pct"]) + 1e-9)))
    eff_def = max(0, int(math.floor((base_def + bonus["def"]) * max(0.05, 1.0 + mods["def_pct"]) + 1e-9)))
    eff_mdef = max(0, int(math.floor((base_mdef + bonus["mdef"]) * max(0.05, 1.0 + mods["mdef_pct"]) + 1e-9)))
    eff_spd = max(1, int(math.floor((base_spd + bonus["spd"]) * max(0.05, 1.0 + mods["spd_pct"]) + 1e-9)))
    max_hp = max(1, int(math.floor((base_max_hp + bonus["max_hp"]) * max(0.05, 1.0 + mods["max_hp_pct"]) + 1e-9))) if base_max_hp > 0 else 0
    # Preserve overheal HP from live saves (e.g., C4/C5/C6 start with HP > max_hp)
    hp = raw_hp

    has_q = ("10002" in snapshot.skills) or ("10002" in snapshot.skills_ready)
    active_skills = tuple(dict.fromkeys([*snapshot.skills_ready, *snapshot.skills]))
    equip_pct = {
        "atk_pct": mods["atk_pct"],
        "def_pct": mods["def_pct"],
        "mdef_pct": mods["mdef_pct"],
        "spd_pct": mods["spd_pct"],
        "max_hp_pct": mods["max_hp_pct"],
    }
    return HeroEffectiveStats(
        level=int(st.get("level", 1)),
        hp=hp,
        max_hp=max_hp,
        mp=mp,
        max_mp=max_mp,
        atk=eff_atk,
        defense=eff_def,
        mdef=eff_mdef,
        spd=eff_spd,
        exp=int(st.get("exp", 0)),
        gold=int(st.get("gold", 0)),
        blood_point=int(st.get("blood_point", 0)),
        hp_pool=int(st.get("hp_pool", 0)),
        base_atk=base_atk,
        base_def=base_def,
        base_mdef=base_mdef,
        base_spd=base_spd,
        equip_bonus=bonus,
        has_blood_slash=has_q,
        phys_res=min(0.95, mods["phys_res"]),
        mag_res=min(0.95, mods["mag_res"]),
        phys_dmg_mult=max(0.1, 1.0 + mods["phys_dmg_pct"]),
        mag_dmg_mult=max(0.1, 1.0 + mods["mag_dmg_pct"]),
        shield_effect_mult=max(0.1, 1.0 + mods["shield_effect_pct"]),
        lifesteal=max(0.0, mods["lifesteal"]),
        hp_get_mult=max(0.1, 1.0 + mods["hp_get_pct"]),
        active_map_skills=active_skills,
        base_max_hp=base_max_hp,
        equip_pct=equip_pct,
        equipped_ids=tuple(equipped_ids_list),
        extra_attack_dmg_mult=max(0.1, 1.0 + mods["extra_attack_dmg_pct"]),
        atk_mag_bonus_ratio=max(0.0, mods["atk_mag_bonus_ratio"]),
        mag_pen=max(0.0, mods["mag_pen"]),
        phys_pen=max(0.0, phys_pen),
        def_ignore_ratio=max(0.0, min(1.0, def_ignore_ratio)),
        map_dmg_mult=max(0.1, 1.0 + mods["map_dmg_pct"]),
        map_dmg_res=min(0.95, mods["map_dmg_res"]),
        skill_dmg_mult=max(0.1, 1.0 + mods["skill_dmg_pct"]),
        skill_heal_mult=max(0.1, 1.0 + mods["skill_heal_pct"]),
        enmity_bonus=mods["enmity_bonus"],
        stamina_bonus=mods["stamina_bonus"],
        preemptive_hits=preemptive_hits,
        immune_normal_hits=immune_normal_hits,
        reflect_def_true_ratio=reflect_def_true_ratio,
        post_battle_aoe_true_ratio=post_battle_aoe_true_ratio,
        mana_core_refills=mana_core_refills,
        mana_core_refill_amount=mana_core_refill_amount,
        enemy_atk_debuff_ratio=enemy_atk_debuff_ratio,
        key_box_bonus=key_box_bonus,
        active_branches=branches_frozen,
        stealth_stacks=max(0, int(stealth_stacks)),
        has_mastered_awakening=has_mastered_awakening,
        poison_stacks=max(0, int(poison_stacks)),
        weiya_hp_threshold=weiya_hp_threshold,
    )


def apply_ability_seed(
    hero: HeroStats,
    seed_item_id: int,
    db: ScarletDatabase,
) -> tuple[HeroStats, dict[str, int]]:
    """Apply one ability seed (`items 74..83`), clamping base stat gain to `codex/levels.json` caps.

    - Supports all 10 seeds (`74..78` basic, `79..83` `·极`).
    - Uses `max(cur_base, min(cap, cur_base + delta))` so stats already at/above cap are never reduced.
    - Preserves overheal HP on MaxHP seeds (`78`, `83`).
    - Never raises on unknown `seed_item_id` (returns `(hero, {})`).
    """
    try:
        sid = int(seed_item_id)
    except (TypeError, ValueError):
        return hero, {}
    spec = ABILITY_SEED_SPEC.get(sid)
    if spec is None:
        return hero, {}

    base_field, eff_field, stat_key, cap_key, eq_flat_key, eq_pct_key, raw_delta = spec
    if base_field == "base_max_hp":
        cur_base = hero.base_max_hp if hero.base_max_hp > 0 else max(0, hero.max_hp - int(hero.equip_bonus.get("max_hp", 0)))
    else:
        cur_base = int(getattr(hero, base_field))

    entry = get_level_entry(hero.level, db)
    if entry is not None and cap_key in entry:
        cap = int(entry[cap_key])
        new_base = max(cur_base, min(cap, cur_base + raw_delta))
    else:
        new_base = cur_base + raw_delta

    base_delta = new_base - cur_base
    if base_delta <= 0:
        return hero, {stat_key: 0}

    eq_pct = float(hero.equip_pct.get(eq_pct_key, 0.0)) if hero.equip_pct else 0.0
    cur_eff = int(getattr(hero, eff_field))
    if abs(eq_pct) > 1e-12:
        eq_flat = int(hero.equip_bonus.get(eq_flat_key, 0))
        scale = max(0.05, 1.0 + eq_pct)
        old_scaled = int(math.floor((cur_base + eq_flat) * scale + 1e-9))
        new_scaled = int(math.floor((new_base + eq_flat) * scale + 1e-9))
        eff_delta = max(0, new_scaled - old_scaled)
        new_eff = cur_eff + eff_delta
    else:
        eff_delta = base_delta
        new_eff = cur_eff + base_delta

    updated = replace(
        hero,
        **{
            base_field: new_base,
            eff_field: new_eff,
        },
    )
    return updated, {stat_key: eff_delta}


def get_level_entry(level: int, db: ScarletDatabase) -> Optional[dict[str, Any]]:
    levels = db.get_codex("levels").get("entries", {})
    entry = levels.get(str(level))
    return entry if isinstance(entry, dict) else None


def forecast_next_level(hero: HeroEffectiveStats, db: ScarletDatabase) -> dict[str, Any]:
    """Post-campaign settlement projection ONLY (`settled_after_campaign=True`).

    Chronicle of Scarlet settles level-ups ONLY after completing a campaign, NEVER mid-stage.
    Reads `levels.json[hero.level]` (rewards for advancing `L -> L+1`) and guards max level (Lv25).
    """
    entry = get_level_entry(hero.level, db)
    next_entry = get_level_entry(hero.level + 1, db)
    if entry is None or next_entry is None:
        return {"at_max_level": True, "settled_after_campaign": True, "exp_to_next": 0, "gains": {}}
    exp_max = int(entry.get("expmax", 0) or 0)
    if exp_max <= 0:
        return {"at_max_level": True, "settled_after_campaign": True, "exp_to_next": 0, "gains": {}}
    needed = max(0, exp_max - hero.exp)
    gains = {
        "atk": int(entry.get("atkup", 0) or 0),
        "def": int(entry.get("defup", 0) or 0),
        "mdef": int(entry.get("mdefup", 0) or 0),
        "spd": int(entry.get("spdup", 0) or 0),
        "max_hp": int(entry.get("maxhpup", 0) or 0),
        "talent_point": int(entry.get("talentpointup", 0) or 0),
    }
    return {
        "at_max_level": False,
        "settled_after_campaign": True,
        "current_level": hero.level,
        "next_level": hero.level + 1,
        "exp_current": hero.exp,
        "exp_max": exp_max,
        "exp_to_next": needed,
        "gains": gains,
    }


def apply_exp_gain(
    hero: HeroEffectiveStats,
    exp_gain: int,
    db: ScarletDatabase,
    *,
    settled_after_campaign: bool = True,
) -> tuple[HeroEffectiveStats, int]:
    """Post-campaign EXP settlement ONLY (`settled_after_campaign=True`).

    MUST NOT be called mid-stage by `advisor.py`, `route_advisor.py`, or any in-stage simulator.
    When `settled_after_campaign=False`, only accumulates EXP with 0 mid-stage level-ups.
    Reads `levels.json[cur.level]` before incrementing `level` (D12 verified) and guards Lv25.
    """
    if exp_gain <= 0:
        return hero, 0
    if not settled_after_campaign:
        return replace(hero, exp=hero.exp + exp_gain), 0
    cur = hero
    new_exp = cur.exp + exp_gain
    levels_gained = 0
    while True:
        entry = get_level_entry(cur.level, db)
        if entry is None or get_level_entry(cur.level + 1, db) is None:
            break
        exp_max = int(entry.get("expmax", 0) or 0)
        if exp_max <= 0 or new_exp < exp_max:
            break
        new_exp -= exp_max
        atk_up = int(entry.get("atkup", 0) or 0)
        def_up = int(entry.get("defup", 0) or 0)
        mdef_up = int(entry.get("mdefup", 0) or 0)
        spd_up = int(entry.get("spdup", 0) or 0)
        hp_up = int(entry.get("maxhpup", 0) or 0)
        cur_base_max_hp = cur.base_max_hp if cur.base_max_hp > 0 else cur.max_hp
        cur = replace(
            cur,
            level=cur.level + 1,
            atk=cur.atk + atk_up,
            defense=cur.defense + def_up,
            mdef=cur.mdef + mdef_up,
            spd=cur.spd + spd_up,
            max_hp=cur.max_hp + hp_up,
            hp=max(cur.hp, min(cur.max_hp + hp_up, cur.hp + hp_up)),
            base_atk=cur.base_atk + atk_up,
            base_def=cur.base_def + def_up,
            base_mdef=cur.base_mdef + mdef_up,
            base_spd=cur.base_spd + spd_up,
            base_max_hp=cur_base_max_hp + hp_up,
        )
        levels_gained += 1
    return replace(cur, exp=new_exp), levels_gained


def _enemy_has_type(monster: dict[str, Any], target_types: tuple[int, ...], enemies_codex: Optional[dict[str, Any]]) -> bool:
    if enemies_codex:
        entry = enemies_codex.get(str(monster.get("enemy_id", "")))
        if isinstance(entry, dict):
            etypes = entry.get("enemyType") or ()
            if any(t in etypes for t in target_types):
                return True
    return False


def is_remnant_enemy(monster: dict[str, Any], enemies_codex: Optional[dict[str, Any]] = None) -> bool:
    """Return True if the monster carries the 【遗骸】 tag (`enemyType` 11 or name contains 遗骸)."""
    name = str(monster.get("name") or "")
    if "遗骸" in name:
        return True
    return _enemy_has_type(monster, (11,), enemies_codex)


def is_ice_element_enemy(monster: dict[str, Any], enemies_codex: Optional[dict[str, Any]] = None) -> bool:
    """Return True if the monster carries the 【冰元素】 tag (`enemyType` 13 or 14)."""
    if _enemy_has_type(monster, (13, 14), enemies_codex):
        return True
    name = str(monster.get("name") or "")
    return any(tok in name for tok in ("坚冰", "冰凌", "冰之妖精", "雪人", "踏雪", "冰风"))


def is_construct_enemy(monster: dict[str, Any], enemies_codex: Optional[dict[str, Any]] = None) -> bool:
    """Return True if the monster carries the 【构造体】 tag (`enemyType` 0)."""
    return _enemy_has_type(monster, (0,), enemies_codex)


def is_water_element_enemy(monster: dict[str, Any], enemies_codex: Optional[dict[str, Any]] = None) -> bool:
    """Return True if the monster carries the 【水元素】 tag (`enemyType` 24)."""
    if _enemy_has_type(monster, (24,), enemies_codex):
        return True
    name = str(monster.get("name") or "")
    return any(tok in name for tok in ("汞化物", "长河泡沫", "水寒法影"))


def is_commander_enemy(monster: dict[str, Any], enemies_codex: Optional[dict[str, Any]] = None) -> bool:
    """Return True if the monster carries the 【指挥官】 tag (`enemyType` 17)."""
    return _enemy_has_type(monster, (17,), enemies_codex)


def compute_room_combat_context(
    room: ResidualRoomState,
    static_room: Optional[dict[str, Any]] = None,
    enemies_codex: Optional[dict[str, Any]] = None,
) -> RoomCombatContext:
    """Compute room-wide auras (`不屈号令`, `愤怒之火`, `以太涸绝阵`, `军团协同`, `凡庸之恶`) and tribe counts."""
    hp_aura_by_name: dict[str, float] = {}
    atk_aura_by_name: dict[str, float] = {}
    alive_remnants = 0
    alive_ice = 0
    alive_constructs = 0
    alive_water = 0
    ether_drain_active = False
    allied_atk_bonus = 0.0
    map_has_mediocrity_evil = False
    commander_positions: list[tuple[int, int]] = []

    for m in room.monsters:
        skills = m.get("skills") or {}
        if is_allied_unit(skills):
            if isinstance(skills, Mapping) and "军团协同" in skills:
                allied_atk_bonus += _parse_percent_ratio(skills["军团协同"], 10.0)
            continue

        key = str(m.get("name") or m.get("enemy_id") or "")
        if "不屈号令" in skills:
            val = _parse_percent_ratio(skills["不屈号令"], 50.0)
            hp_aura_by_name[key] = max(hp_aura_by_name.get(key, 0.0), val)
        if "愤怒之火" in skills:
            val = _parse_percent_ratio(skills["愤怒之火"], 15.0)
            atk_aura_by_name[key] = max(atk_aura_by_name.get(key, 0.0), val)
        if "以太涸绝阵" in skills:
            ether_drain_active = True
        if "凡庸之恶" in skills:
            map_has_mediocrity_evil = True
        if is_remnant_enemy(m, enemies_codex):
            alive_remnants += 1
        if is_ice_element_enemy(m, enemies_codex):
            alive_ice += 1
        if is_construct_enemy(m, enemies_codex):
            alive_constructs += 1
        if is_water_element_enemy(m, enemies_codex):
            alive_water += 1
        if is_commander_enemy(m, enemies_codex):
            p = m.get("live_pos") or m.get("pos")
            if isinstance(p, (list, tuple)) and len(p) == 2:
                commander_positions.append((int(p[0]), int(p[1])))

    remnant_kills = 0
    if static_room is not None:
        alive_events = {str(m.get("event") or "") for m in room.monsters}
        for m in static_room.get("monsters", ()):
            if m.get("easy_only") or is_allied_unit(m.get("skills") or ()):
                continue
            ev_name = str(m.get("event") or "")
            if ev_name and ev_name not in alive_events and is_remnant_enemy(m, enemies_codex):
                remnant_kills += 1

    return RoomCombatContext(
        aura_max_hp_bonus=sum(hp_aura_by_name.values()),
        aura_atk_bonus=sum(atk_aura_by_name.values()),
        alive_remnants=alive_remnants,
        remnant_kills_on_map=remnant_kills,
        alive_ice_elements=alive_ice,
        ether_drain_active=ether_drain_active,
        alive_constructs=alive_constructs,
        alive_water_elements=alive_water,
        commander_positions=tuple(commander_positions),
        allied_atk_bonus=allied_atk_bonus,
        map_has_mediocrity_evil=map_has_mediocrity_evil,
    )


def compute_room_aura_context(room: ResidualRoomState, static_room: Optional[dict[str, Any]] = None) -> tuple[float, int]:
    """Compute `(aura_max_hp_bonus, remnant_kills_on_map)` for a room's current live state."""
    ctx = compute_room_combat_context(room, static_room)
    return ctx.aura_max_hp_bonus, ctx.remnant_kills_on_map


def _monster_to_enemy_dict(monster: dict[str, Any]) -> tuple[dict[str, Any], tuple[str, ...], tuple[str, ...]]:
    skills = monster.get("skills") or {}
    traits = list(skills.keys()) if isinstance(skills, dict) else []
    unverified = tuple(sorted(t for t in traits if t not in VERIFIED_UNIVERSAL_SKILLS))
    hazards = tuple(sorted(t for t in traits if t in OVERWORLD_HAZARD_SKILLS))

    enemy: dict[str, Any] = {
        "name": str(monster.get("name") or ""),
        "hp": int(monster.get("hp", 1) or 1),
        "attack": int(monster.get("atk", 0) or 0),
        "defense": int(monster.get("def", 0) or 0),
        "def": int(monster.get("def", 0) or 0),
        "speed": int(monster.get("spd", 1) or 1),
        "mp": int(monster.get("mp", 0) or 0),
        "traits": traits,
        "skills": dict(skills) if isinstance(skills, dict) else {},
    }
    if isinstance(skills, dict):
        if "虚张声势" in skills:
            enemy["swagger_ratio"] = _parse_percent_ratio(skills["虚张声势"], 30.0)
        if "淬火之刃" in skills:
            enemy["quench_bonus"] = int(_parse_skill_float(skills["淬火之刃"], 5.0))
        if "迅翼追击" in skills:
            enemy["swift_wing_ratio"] = _parse_percent_ratio(skills["迅翼追击"], 20.0)
        if "枯朽腐骨" in skills:
            enemy["kuxiu_ratio"] = _parse_percent_ratio(skills["枯朽腐骨"], 25.0)
        if "荆棘环身" in skills:
            enemy["thorns_ratio"] = _parse_percent_ratio(skills["荆棘环身"], 25.0)
        if "撕咬" in skills:
            enemy["bite_ratio"] = _parse_percent_ratio(skills["撕咬"], 20.0)
        if "以太秘剑" in skills:
            enemy["ether_blade_ratio"] = _parse_percent_ratio(skills["以太秘剑"], 50.0)
        if "爆裂化合物" in skills:
            bc_parts = _split_raw_skill_parts(skills["爆裂化合物"])
            enemy["burst_mult"] = _skill_part_percent(bc_parts, 0, 100.0)
            enemy["burst_stun"] = int(_skill_part_float(bc_parts, 1, 2.0))
        if "焰火飞星" in skills:
            fs_parts = _split_raw_skill_parts(skills["焰火飞星"])
            enemy["firestar_charge"] = max(1, int(_skill_part_float(fs_parts, 0, 4.0)))
            enemy["firestar_mult"] = _skill_part_percent(fs_parts, 1, 600.0)
        if "盾牌格挡" in skills:
            sb_parts = _split_raw_skill_parts(skills["盾牌格挡"])
            enemy["shield_block_flat"] = _skill_part_float(sb_parts, 0, 3.0)
            enemy["shield_block_def_ratio"] = _skill_part_percent(sb_parts, 1, 25.0)
        if "敲骨吸髓" in skills:
            enemy["bone_harvest_ratio"] = _parse_percent_ratio(skills["敲骨吸髓"], 10.0)
    return enemy, unverified, hazards


def compute_crystal_res_hp(
    enemy: Mapping[str, Any],
    uncollected_gem_totals: tuple[int, int, int, int, int] = (0, 0, 0, 0, 0),
) -> int:
    """Compute flat HP bonus from `晶体共鸣` given uncollected map stat gems."""
    traits = set(enemy.get("traits", ()))
    if "晶体共鸣" not in traits or not any(uncollected_gem_totals):
        return 0
    skills = enemy.get("skills") or {}
    res_parts = _split_raw_skill_parts(skills.get("晶体共鸣"))
    ph = _skill_part_percent(res_parts, 4, 50.0)
    gh = uncollected_gem_totals[4]
    return int(math.floor(gh * ph + 1e-9))


def compute_effective_enemy_max_hp(
    enemy: Mapping[str, Any],
    *,
    enemy_max_hp: Optional[int] = None,
    aura_max_hp_bonus: float = 0.0,
    alive_remnants_on_map: int = 0,
    alive_constructs_on_map: int = 0,
    alive_water_on_map: int = 0,
    uncollected_gem_totals: tuple[int, int, int, int, int] = (0, 0, 0, 0, 0),
) -> int:
    """Authoritative effective max HP matching `simulate_universal_battle` exactly.

    Computes `floor((base_max_hp + res_hp) * (1.0 + aura_max_hp_bonus + co_death_hp_bonus + alchemy_hp_bonus + water_hp_bonus))`.
    """
    base_max_hp = int(enemy["hp"]) if enemy_max_hp is None else int(enemy_max_hp)
    traits = set(enemy.get("traits", ()))
    skills = enemy.get("skills") or {}

    co_death_hp_bonus = 0.0
    if "共亡协志" in traits and alive_remnants_on_map > 0:
        cd_parts = _split_raw_skill_parts(skills.get("共亡协志"))
        co_death_hp_bonus = _skill_part_percent(cd_parts, 1, 20.0) * alive_remnants_on_map

    alchemy_hp_bonus = 0.0
    if "炼金矩阵" in traits and alive_constructs_on_map > 0:
        al_parts = _split_raw_skill_parts(skills.get("炼金矩阵"))
        alchemy_hp_bonus = _skill_part_percent(al_parts, 1, 10.0) * alive_constructs_on_map

    water_hp_bonus = 0.0
    if "水天一色" in traits and alive_water_on_map > 0:
        wt_parts = _split_raw_skill_parts(skills.get("水天一色"))
        water_hp_bonus = _skill_part_percent(wt_parts, 1, 0.0) * alive_water_on_map

    res_hp = compute_crystal_res_hp(enemy, uncollected_gem_totals)
    return int(
        math.floor(
            float(base_max_hp + res_hp)
            * (1.0 + aura_max_hp_bonus + co_death_hp_bonus + alchemy_hp_bonus + water_hp_bonus)
        )
    )


def simulate_universal_battle(
    *,
    hero_atk: int,
    hero_def: int,
    hero_shield: int,
    hero_speed: int,
    enemy: dict[str, Any],
    enemy_hp: Optional[int] = None,
    enemy_max_hp: Optional[int] = None,
    enemy_phys_res: float = 0.0,
    enemy_mag_res: float = 0.0,
    aura_max_hp_bonus: float = 0.0,
    aura_atk_bonus: float = 0.0,
    remnant_kills_on_map: int = 0,
    alive_remnants_on_map: int = 0,
    alive_ice_on_map: int = 0,
    hero_phys_res: float = 0.0,
    hero_mag_res: float = 0.0,
    hero_phys_dmg_mult: float = 1.0,
    hero_mag_dmg_mult: float = 1.0,
    hero_shield_effect_mult: float = 1.0,
    hero_lifesteal: float = 0.0,
    hero_preemptive_hits: int = 0,
    hero_immune_normal_hits: int = 0,
    hero_reflect_def_true_ratio: float = 0.0,
    hero_atk_mag_bonus_ratio: float = 0.0,
    hero_extra_attack_dmg_mult: float = 1.0,
    hero_phys_pen: float = 0.0,
    hero_mag_pen: float = 0.0,
    hero_def_ignore_ratio: float = 0.0,
    hero_poison_stacks: int = 0,
    hero_allied_atk_bonus: float = 0.0,
    hero_has_mastered_awakening: bool = True,
    alive_constructs_on_map: int = 0,
    alive_water_on_map: int = 0,
    near_commander: bool = False,
    ether_core_stacks: int = 0,
    uncollected_gem_totals: tuple[int, int, int, int, int] = (0, 0, 0, 0, 0),
    suihui_bank: float = 0.0,
    suiyou_bank: float = 0.0,
    enemy_atk_mult: float = 1.0,
    map_has_mediocrity_evil: bool = False,
    max_turns: int = 50000,
) -> Optional[int]:
    """Universal tick-by-tick ATB combat simulator covering C1–C6 and Main/Side traits.

    Delegates directly to `simulate_cradle_battle` when only C1-Relic traits and
    baseline hero multipliers are active, guaranteeing 0.0 drift with C1 verification.
    """
    traits = set(enemy.get("traits") or ())
    if "长河虚像" in traits or is_allied_unit(traits):
        return None
    if ("凡庸之恶" in traits or map_has_mediocrity_evil) and not hero_has_mastered_awakening:
        return None

    uses_only_cradle = (
        traits.issubset(VERIFIED_CRADLE_TRAITS | PURE_OVERWORLD_TAGS | OVERWORLD_HAZARD_SKILLS)
        and aura_atk_bonus == 0.0
        and hero_phys_res == 0.0
        and hero_mag_res == 0.0
        and hero_phys_dmg_mult == 1.0
        and hero_mag_dmg_mult == 1.0
        and hero_shield_effect_mult == 1.0
        and hero_lifesteal == 0.0
        and hero_preemptive_hits == 0
        and hero_immune_normal_hits == 0
        and hero_reflect_def_true_ratio == 0.0
        and hero_atk_mag_bonus_ratio == 0.0
        and hero_extra_attack_dmg_mult == 1.0
        and hero_phys_pen == 0.0
        and hero_mag_pen == 0.0
        and hero_def_ignore_ratio == 0.0
        and hero_poison_stacks == 0
        and hero_allied_atk_bonus == 0.0
        and enemy_atk_mult == 1.0
    )
    if uses_only_cradle:
        return simulate_cradle_battle(
            hero_atk=hero_atk,
            hero_def=hero_def,
            hero_shield=hero_shield,
            hero_speed=hero_speed,
            enemy=enemy,
            enemy_hp=enemy_hp,
            enemy_max_hp=enemy_max_hp,
            enemy_phys_res=enemy_phys_res,
            aura_max_hp_bonus=aura_max_hp_bonus,
            remnant_kills_on_map=remnant_kills_on_map,
            max_turns=max_turns,
        )

    skills = enemy.get("skills") or {}
    base_max_hp = int(enemy_max_hp if enemy_max_hp is not None else enemy["hp"])
    eff_hero_atk = int(math.floor(hero_atk * max(0.05, 1.0 + hero_allied_atk_bonus) + 1e-9))

    # 共亡协志: per alive 【遗骸】 on map -> +flat ATK, +pct HP
    co_death_atk = 0
    co_death_hp_bonus = 0.0
    if "共亡协志" in traits and alive_remnants_on_map > 0:
        cd_parts = _split_raw_skill_parts(skills.get("共亡协志"))
        atk_per = _skill_part_float(cd_parts, 0, 2.0)
        co_death_atk = int(atk_per * alive_remnants_on_map)
        co_death_hp_bonus = _skill_part_percent(cd_parts, 1, 20.0) * alive_remnants_on_map

    # 炼金矩阵: per alive 【构造体】 on map -> +flat ATK, +pct HP
    alchemy_atk = 0
    alchemy_hp_bonus = 0.0
    if "炼金矩阵" in traits and alive_constructs_on_map > 0:
        al_parts = _split_raw_skill_parts(skills.get("炼金矩阵"))
        atk_per = _skill_part_float(al_parts, 0, 5.0)
        alchemy_atk = int(atk_per * alive_constructs_on_map)
        alchemy_hp_bonus = _skill_part_percent(al_parts, 1, 10.0) * alive_constructs_on_map

    # 水天一色: per alive 【水元素】 on map -> +flat ATK, +pct HP
    water_atk = 0
    water_hp_bonus = 0.0
    if "水天一色" in traits and alive_water_on_map > 0:
        wt_parts = _split_raw_skill_parts(skills.get("水天一色"))
        atk_per = _skill_part_float(wt_parts, 0, 4.0)
        water_atk = int(atk_per * alive_water_on_map)
        water_hp_bonus = _skill_part_percent(wt_parts, 1, 0.0) * alive_water_on_map

    # 坍雪寒裘: per alive 【冰元素】 on map -> +flat ATK
    snow_atk = 0
    if "坍雪寒裘" in traits and alive_ice_on_map > 0:
        snow_per = _parse_skill_float(skills.get("坍雪寒裘"), 5.0)
        snow_atk = int(snow_per * alive_ice_on_map)

    # 晶体共鸣: adds % of uncollected non-seed stat gems (ATK/DEF/MDEF/SPD/MAXHP)
    res_atk = 0
    res_def = 0
    res_shield = 0.0
    res_spd = 0
    res_hp = 0
    if "晶体共鸣" in traits and any(uncollected_gem_totals):
        res_parts = _split_raw_skill_parts(skills.get("晶体共鸣"))
        pa = _skill_part_percent(res_parts, 0, 25.0)
        pd = _skill_part_percent(res_parts, 1, 25.0)
        pm = _skill_part_percent(res_parts, 2, 25.0)
        ps = _skill_part_percent(res_parts, 3, 25.0)
        ph = _skill_part_percent(res_parts, 4, 50.0)
        ga, gd, gm, gs, gh = uncollected_gem_totals
        res_atk = int(math.floor(ga * pa + 1e-9))
        res_def = int(math.floor(gd * pd + 1e-9))
        res_shield = float(gm) * pm
        res_spd = int(math.floor(gs * ps + 1e-9))
        res_hp = int(math.floor(gh * ph + 1e-9))

    eff_max_hp = float(base_max_hp + res_hp) * (1.0 + aura_max_hp_bonus + co_death_hp_bonus + alchemy_hp_bonus + water_hp_bonus)
    cur_enemy_hp = float(eff_max_hp if enemy_hp is None else (enemy_hp + res_hp))
    if cur_enemy_hp <= 0.0:
        return 0

    # 溯洄: pre-battle enemy heal from banked map-skill damage
    if "溯洄" in traits and suihui_bank > 0.0:
        sh_ratio = _parse_percent_ratio(skills.get("溯洄"), 10.0)
        cur_enemy_hp = min(eff_max_hp, cur_enemy_hp + suihui_bank * sh_ratio)

    e_base_atk = int(enemy["attack"]) + co_death_atk + alchemy_atk + water_atk + snow_atk + res_atk
    e_base_def = int(enemy["defense"]) + res_def
    e_base_spd = max(1, int(enemy.get("speed", 5)) + res_spd)
    h_spd = max(1, int(hero_speed))

    # Pre-battle multiplicative modifiers
    atk_rate = (1.0 + aura_atk_bonus) * max(0.05, float(enemy_atk_mult))
    def_rate = 1.0
    spd_rate = 1.0
    spd_flat_bonus = 0

    if "虚张声势" in traits and cur_enemy_hp >= eff_max_hp - 1e-9:
        atk_rate += float(_enemy_param(enemy, "swagger_ratio", 0.30))
    if "敲骨吸髓" in traits and remnant_kills_on_map > 0:
        atk_rate += remnant_kills_on_map * float(_enemy_param(enemy, "bone_harvest_ratio", 0.10))
    if "速战固守" in traits:
        r = _parse_percent_ratio(skills.get("速战固守"), 15.0)
        atk_rate += r
        spd_rate += r
    if "暴怒" in traits and cur_enemy_hp < eff_max_hp - 1e-9:
        rage_parts = _split_raw_skill_parts(skills.get("暴怒"))
        atk_rate += _skill_part_percent(rage_parts, 0, 10.0)
        spd_flat_bonus += int(_skill_part_float(rage_parts, 1, 25.0))
        def_rate = max(0.0, def_rate - _skill_part_percent(rage_parts, 2, 10.0))

    # Enemy MP & active/instant skill specs
    e_mp = int(_enemy_param(enemy, "mp", 0))

    # Instant pre-battle buffs (cost MP if specified in codex)
    if "勇气之拳" in traits and e_mp >= 1:
        e_mp -= 1
        atk_rate += _parse_percent_ratio(skills.get("勇气之拳"), 25.0)
    if "光之心" in traits and e_mp >= 1:
        e_mp -= 1
        def_rate += _parse_percent_ratio(skills.get("光之心"), 15.0)

    eff_hero_shield = float(hero_shield) * hero_shield_effect_mult
    if "奥能净化" in traits:
        strip_ratio = _parse_percent_ratio(skills.get("奥能净化"), 50.0)
        eff_hero_shield *= max(0.0, 1.0 - strip_ratio)

    # Dynamic battle state
    cur_hero_def = float(hero_def)
    cur_hero_phys_res = hero_phys_res
    cur_hero_mag_res = hero_mag_res
    cur_hero_spd = float(h_spd)
    cur_e_atk = max(0, int(math.floor(e_base_atk * atk_rate + 1e-9)))
    cur_e_def = max(0, int(math.floor(e_base_def * def_rate + 1e-9)))
    cur_e_spd = max(1, int(math.floor(e_base_spd * spd_rate + 1e-9)) + spd_flat_bonus)

    hero_dmg_taken_mult = 1.0
    hero_phys_poison_mult = 1.0 + 0.10 * max(0, int(hero_poison_stacks))
    hero_stun = 0
    hero_disarm = 0
    hero_disarm_dmg = 0.0
    hero_damage_taken = 0.0
    hero_no_heal = "无心无血" in traits
    immune_normal_left = max(0, int(hero_immune_normal_hits))

    # 溯游: pre-battle true damage to hero from banked map-skill damage
    if "溯游" in traits and suiyou_bank > 0.0:
        sy_ratio = _parse_percent_ratio(skills.get("溯游"), 25.0)
        hero_damage_taken += suiyou_bank * sy_ratio

    # First-strike phase skills (`威吓`, `招牌技`)
    if "威吓" in traits:
        hero_dmg_taken_mult += _parse_percent_ratio(skills.get("威吓"), 20.0)
    if "招牌技" in traits and e_mp >= 4:
        e_mp -= 4
        sig_parts = _split_raw_skill_parts(skills.get("招牌技"))
        sig_mult = _skill_part_percent(sig_parts, 0, 400.0)
        sig_stun = _skill_part_float(sig_parts, 1, 1.0)
        hero_damage_taken += (cur_e_atk * sig_mult) * max(0.0, 1.0 - cur_hero_mag_res) * hero_dmg_taken_mult
        hero_stun += int(sig_stun)

    # 猩红诅咒: hero's first N actions hit self for Y% ATK
    curse_left = 0
    curse_mult = 0.0
    if "猩红诅咒" in traits:
        curse_parts = _split_raw_skill_parts(skills.get("猩红诅咒"))
        curse_left = int(_skill_part_float(curse_parts, 0, 1.0))
        curse_mult = _skill_part_percent(curse_parts, 1, 100.0)

    # Passive flags & parameters
    has_undying = "不灭之躯" in traits
    enemy_dmg_taken_mult = 1.0
    if "陷阵之志" in traits and near_commander:
        vanguard_red = _parse_percent_ratio(skills.get("陷阵之志"), 25.0)
        enemy_dmg_taken_mult *= max(0.0, 1.0 - vanguard_red)

    has_shield_block = "盾牌格挡" in traits
    sb_flat = float(_enemy_param(enemy, "shield_block_flat", 3.0))
    sb_def_ratio = float(_enemy_param(enemy, "shield_block_def_ratio", 0.25))

    has_holy_block = "圣盾格挡" in traits
    hb_parts = _split_raw_skill_parts(skills.get("圣盾格挡")) if has_holy_block else []
    hb_flat = _skill_part_float(hb_parts, 0, 20.0) if has_holy_block else 0.0
    hb_def_ratio = _skill_part_percent(hb_parts, 1, 10.0) if has_holy_block else 0.0

    has_scale_armor = "护身鳞甲" in traits
    sa_parts = _split_raw_skill_parts(skills.get("护身鳞甲")) if has_scale_armor else []
    sa_flat = _skill_part_float(sa_parts, 0, 15.0) if has_scale_armor else 0.0
    sa_def_ratio = _skill_part_percent(sa_parts, 1, 1.0) if has_scale_armor else 0.0

    has_emerg_block = "紧急格挡" in traits
    emerg_ratio = _parse_percent_ratio(skills.get("紧急格挡"), 50.0) if has_emerg_block else 0.0
    emerg_triggered = False
    enemy_shield = res_shield

    has_pride = "勇者骄傲" in traits
    pride_ratio = _parse_percent_ratio(skills.get("勇者骄傲"), 25.0) if has_pride else 0.0
    pride_triggered = False

    has_thorns = "荆棘环身" in traits
    thorns_ratio = float(_enemy_param(enemy, "thorns_ratio", 0.25))
    has_counter = "反击风暴" in traits
    counter_ratio = _parse_percent_ratio(skills.get("反击风暴"), 15.0) if has_counter else 0.0

    has_ether_blade = "以太秘剑" in traits
    ether_ratio = float(_enemy_param(enemy, "ether_blade_ratio", 0.50))
    has_quench = "淬火之刃" in traits
    quench_bonus = float(_enemy_param(enemy, "quench_bonus", 5.0))
    has_swift = "迅翼追击" in traits
    swift_ratio = float(_enemy_param(enemy, "swift_wing_ratio", 0.20))
    has_bite = "撕咬" in traits
    bite_ratio = float(_enemy_param(enemy, "bite_ratio", 0.20))
    bite_applied = False
    has_magic_weapon = "魔化武器" in traits
    magic_weapon_dmg = _parse_skill_float(skills.get("魔化武器"), 50.0) if has_magic_weapon else 0.0
    has_shred = "裂甲打击" in traits
    shred_parts = _split_raw_skill_parts(skills.get("裂甲打击")) if has_shred else []
    shred_flat = _skill_part_float(shred_parts, 0, 2.0) if has_shred else 0.0
    shred_ratio = _skill_part_percent(shred_parts, 1, 5.0) if has_shred else 0.0
    has_fire_strike = "烈火强袭" in traits
    fs_parts = _split_raw_skill_parts(skills.get("烈火强袭")) if has_fire_strike else []
    fs_mult = _skill_part_float(fs_parts, 0, 2.0) if has_fire_strike else 1.0
    fs_res_drop_ratio = _skill_part_percent(fs_parts, 1, 5.0) if has_fire_strike else 0.0
    fs_used = False
    has_steel_crit = "钢刃流火" in traits
    sc_parts = _split_raw_skill_parts(skills.get("钢刃流火")) if has_steel_crit else []
    sc_every = _skill_part_float(sc_parts, 0, 3.0) if has_steel_crit else 0.0
    sc_every_int = max(1, int(sc_every))
    sc_mult = _skill_part_percent(sc_parts, 1, 300.0) if has_steel_crit else 1.0
    sc_counter = 0

    enemy_lifesteal = _parse_percent_ratio(skills.get("嗜血"), 20.0) if "嗜血" in traits else 0.0
    frenzy_turns = 0
    frenzy_ls = 0.0
    if "不洁狂热" in traits and e_mp >= 1:
        e_mp -= 1
        fr_parts = _split_raw_skill_parts(skills.get("不洁狂热"))
        frenzy_turns = int(_skill_part_float(fr_parts, 0, 10.0))
        frenzy_ls = _skill_part_percent(fr_parts, 1, 30.0)

    has_hellfire = "业火焚躯" in traits
    hf_self, hf_hero = _parse_skill_parts(skills.get("业火焚躯"), (50.0, 100.0)) if has_hellfire else (0.0, 0.0)

    # Active skill counters
    burst_uses = 1 if "爆裂化合物" in traits else 0
    burst_mult = float(_enemy_param(enemy, "burst_mult", 1.0))
    burst_stun = int(_enemy_param(enemy, "burst_stun", 2))

    firestar_uses = 5 if "焰火飞星" in traits else 0
    firestar_charge = int(_enemy_param(enemy, "firestar_charge", 4))
    firestar_mult = float(_enemy_param(enemy, "firestar_mult", 6.0))

    has_magma = "岩浆迸发" in traits
    magma_parts = _split_raw_skill_parts(skills.get("岩浆迸发")) if has_magma else []
    magma_chg = _skill_part_float(magma_parts, 0, 3.0) if has_magma else 0.0
    magma_mult = _skill_part_percent(magma_parts, 1, 300.0) if has_magma else 0.0
    magma_pr_drop = _skill_part_percent(magma_parts, 2, 5.0) if has_magma else 0.0
    magma_mr_drop = _skill_part_percent(magma_parts, 3, 5.0) if has_magma else 0.0

    has_avalanche = "雪崩" in traits
    ava_parts = _split_raw_skill_parts(skills.get("雪崩")) if has_avalanche else []
    ava_chg = _skill_part_float(ava_parts, 0, 3.0) if has_avalanche else 0.0
    ava_mult = _skill_part_percent(ava_parts, 1, 400.0) if has_avalanche else 0.0
    ava_spd = _skill_part_float(ava_parts, 2, 10.0) if has_avalanche else 0.0

    has_freeze = "冰封禁制" in traits
    frz_turns, frz_dmg = _parse_skill_parts(skills.get("冰封禁制"), (3.0, 250.0)) if has_freeze else (0.0, 0.0)
    freeze_uses = 3 if has_freeze else 0

    has_poison = "腐蚀之毒" in traits
    poi_parts = _split_raw_skill_parts(skills.get("腐蚀之毒")) if has_poison else []
    poi_dmg = _skill_part_float(poi_parts, 0, 1000.0) if has_poison else 0.0
    poi_pr_drop = _skill_part_percent(poi_parts, 1, 10.0) if has_poison else 0.0
    poison_uses = 3 if has_poison else 0

    has_quick_shield = "速效坚盾" in traits
    qs_ratio = _parse_percent_ratio(skills.get("速效坚盾"), 30.0) if has_quick_shield else 0.0
    qs_uses = 2 if has_quick_shield else 0

    has_mana_bolt = "法力飞弹" in traits
    mb_mult = _parse_percent_ratio(skills.get("法力飞弹"), 150.0) if has_mana_bolt else 0.0

    has_sat_charge = "饱和充能" in traits
    sat_mult = _parse_percent_ratio(skills.get("饱和充能"), 200.0) if has_sat_charge else 0.0

    has_mana_burst = "魔能迸射" in traits
    mburst_parts = _split_raw_skill_parts(skills.get("魔能迸射")) if has_mana_burst else []
    mburst_base_mult = _skill_part_percent(mburst_parts, 0, 150.0) if has_mana_burst else 0.0
    mburst_need = _skill_part_float(mburst_parts, 1, 2.0) if has_mana_burst else 0.0
    mburst_extra_mult = _skill_part_percent(mburst_parts, 2, 300.0) if has_mana_burst else 0.0
    mburst_need_int = max(1, int(mburst_need))
    cur_ether_core_stacks = max(0, int(ether_core_stacks))

    # Active charge state: (kind, remaining_ticks)
    cast_kind = ""
    cast_remaining = 0

    def _hero_hit_damage() -> float:
        eff_e_def = cur_e_def * max(0.0, 1.0 - hero_def_ignore_ratio)
        raw = float(eff_hero_atk) - eff_e_def
        phys_dmg = 0.0
        if raw > 1e-11:
            if has_shield_block:
                raw = max(0.0, raw - (sb_flat + eff_e_def * sb_def_ratio))
            if has_holy_block:
                raw = max(0.0, raw - (hb_flat + eff_e_def * hb_def_ratio))
            # Preserve negative base resistance vulnerability; pen only reduces positive res down to 0.0
            eff_e_phys_res = min(enemy_phys_res, max(0.0, enemy_phys_res - hero_phys_pen))
            phys_dmg = raw * hero_phys_dmg_mult * max(0.0, 1.0 - eff_e_phys_res)
            if has_scale_armor:
                phys_dmg = max(0.0, phys_dmg - (sa_flat + eff_e_def * sa_def_ratio))
            phys_dmg = max(0.0, phys_dmg) * enemy_dmg_taken_mult

        if has_undying:
            # 不灭之躯: immune to all non-normal-attack damage; normal attack > 1 clamped to 1
            return min(1.0, phys_dmg) if phys_dmg > 1e-11 else 0.0

        bonus_mag = 0.0
        if hero_atk_mag_bonus_ratio > 0.0:
            eff_e_mag_res = min(enemy_mag_res, max(0.0, enemy_mag_res - hero_mag_pen))
            bonus_mag = (
                float(eff_hero_atk)
                * hero_atk_mag_bonus_ratio
                * hero_mag_dmg_mult
                * max(0.0, 1.0 - eff_e_mag_res)
                * enemy_dmg_taken_mult
            )
        return max(0.0, phys_dmg + bonus_mag)

    def _can_reflect_now() -> bool:
        return hero_reflect_def_true_ratio > 0.0 and cur_hero_def > 1e-11 and not has_undying

    if _hero_hit_damage() <= 1e-11 and not has_hellfire and not _can_reflect_now():
        return None

    # Preemptive hits phase (`轻灵便鞋` / `匿影` — attacks before ATB ticks)
    for _ in range(max(0, int(hero_preemptive_hits))):
        hit = _hero_hit_damage()
        if hit <= 1e-11:
            break
        absorbed = min(enemy_shield, hit)
        enemy_shield -= absorbed
        hp_dmg = min(cur_enemy_hp, hit - absorbed)
        cur_enemy_hp -= hp_dmg
        if has_emerg_block and not emerg_triggered and (absorbed + hp_dmg) > 0.0 and cur_enemy_hp > 1e-9:
            emerg_triggered = True
            enemy_shield += eff_max_hp * emerg_ratio
        if has_thorns and hp_dmg > 0.0:
            hero_damage_taken += hp_dmg * thorns_ratio * max(0.0, 1.0 - cur_hero_mag_res) * hero_dmg_taken_mult
        if has_counter:
            hero_damage_taken += (cur_e_atk * counter_ratio) * hero_dmg_taken_mult
        if hero_lifesteal > 0.0 and not hero_no_heal and hp_dmg > 0.0:
            hero_damage_taken = max(0.0, hero_damage_taken - hp_dmg * hero_lifesteal)
        if cur_enemy_hp <= 1e-9:
            net = max(0.0, hero_damage_taken - eff_hero_shield)
            return _godot_snappedi(net)

    hero_q = 1.0
    enemy_q = cur_hero_spd / float(cur_e_spd)

    # Sound closed-form steady-state stalemate & O(1) max_turns infeasibility tracker
    min_ehp_steady = float("inf")
    steady_hero_turns_stale = 0
    steady_enemy_turns_stale = 0
    period_active = False
    period_start_hp = 0.0
    period_start_shield = 0.0
    period_h_done = 0
    period_e_done = 0
    max_turns_checked = False

    def _reset_steady_trackers() -> None:
        nonlocal min_ehp_steady, steady_hero_turns_stale, steady_enemy_turns_stale
        nonlocal period_active, period_h_done, period_e_done, max_turns_checked
        min_ehp_steady = float("inf")
        steady_hero_turns_stale = 0
        steady_enemy_turns_stale = 0
        period_active = False
        period_h_done = 0
        period_e_done = 0
        max_turns_checked = False

    def _steady_for_stalemate() -> bool:
        if (
            cast_remaining > 0
            or frenzy_turns > 0
            or curse_left > 0
            or hero_stun > 0
            or hero_disarm > 0
            or immune_normal_left > 0
            or has_hellfire
            or (has_fire_strike and not fs_used)
            or (has_bite and not bite_applied and not has_ether_blade and float(cur_e_atk) > cur_hero_def)
            or (has_shred and cur_hero_def > 1e-11 and not has_ether_blade and float(cur_e_atk) > cur_hero_def)
        ):
            return False
        if e_mp > 0 and (
            (burst_uses > 0 and e_mp >= 1)
            or (freeze_uses > 0 and e_mp >= 3)
            or (poison_uses > 0 and e_mp >= 3)
            or (qs_uses > 0 and e_mp >= 10)
            or (firestar_uses > 0 and e_mp >= 2)
            or (has_magma and e_mp >= 3)
            or (has_avalanche and e_mp >= 5)
            or (has_mana_burst and e_mp >= 1)
            or (has_mana_bolt and e_mp >= 1)
            or (has_sat_charge and e_mp >= 1)
        ):
            return False
        return True

    def _steady_enemy_hit_stats() -> tuple[float, float]:
        """Exact `(avg_enemy_hit, normal_enemy_hit)` per enemy turn in steady state.

        Matches the normal-attack branch identically (including `has_ether_blade`,
        `has_quench`, `has_swift`, `has_magic_weapon`, `hero_phys_poison_mult`, and
        `has_steel_crit` periodic average). Note that `eff_hero_shield` is subtracted
        once at battle end from total `hero_damage_taken`, not per enemy turn.
        """
        eff_atk_this = float(cur_e_atk)
        if has_ether_blade:
            dmg = (eff_atk_this * ether_ratio) * max(0.0, 1.0 - cur_hero_mag_res) * hero_dmg_taken_mult
            return dmg, dmg
        base_phys = max(0.0, eff_atk_this - cur_hero_def)
        if base_phys <= 0.0:
            return 0.0, 0.0
        phys_scale = max(0.0, 1.0 - cur_hero_phys_res) * hero_dmg_taken_mult * hero_phys_poison_mult
        extra = 0.0
        if has_quench:
            extra += quench_bonus * phys_scale
        if has_swift:
            extra += base_phys * swift_ratio * phys_scale
        if has_magic_weapon:
            extra += magic_weapon_dmg * max(0.0, 1.0 - cur_hero_mag_res) * hero_dmg_taken_mult
        normal_hit = base_phys * phys_scale + extra
        if has_steel_crit:
            crit_hit = base_phys * sc_mult * phys_scale + extra
            avg_hit = (sc_every_int * normal_hit + crit_hit) / float(sc_every_int + 1)
            return avg_hit, normal_hit
        return normal_hit, normal_hit

    def _check_steady_exit(turns: int, acted_is_hero: bool) -> bool:
        nonlocal min_ehp_steady, steady_hero_turns_stale, steady_enemy_turns_stale
        nonlocal period_active, period_start_hp, period_start_shield, period_h_done, period_e_done
        nonlocal max_turns_checked

        if not _steady_for_stalemate():
            return False

        cur_hit = _hero_hit_damage()
        ref_dmg = cur_hero_def * hero_reflect_def_true_ratio * enemy_dmg_taken_mult if _can_reflect_now() else 0.0
        dmg_rate = cur_hero_spd * cur_hit + float(cur_e_spd) * ref_dmg

        # 1. O(1) max_turns infeasibility guard (no lifesteal, all one-time triggers settled)
        if (
            enemy_lifesteal <= 1e-11
            and (not has_emerg_block or emerg_triggered)
            and (not has_pride or pride_triggered)
        ):
            if dmg_rate <= 1e-11:
                return True
            if not max_turns_checked:
                max_turns_checked = True
                rem_turns = max(0, max_turns - 1 - turns)
                q_gap = max(0.0, enemy_q - hero_q)
                q_neg = max(0.0, hero_q - enemy_q)
                spd_sum = cur_hero_spd + float(cur_e_spd)
                max_h_turns = min(
                    float(rem_turns),
                    (rem_turns * cur_hero_spd + (1.0 + q_gap) * float(cur_e_spd)) / spd_sum + 1.0,
                )
                max_e_turns = min(
                    float(rem_turns),
                    (rem_turns * float(cur_e_spd) + cur_hero_spd + q_neg * float(cur_e_spd)) / spd_sum + 1.0,
                )
                max_achievable_dmg = max_h_turns * cur_hit + max_e_turns * ref_dmg
                if cur_enemy_hp + enemy_shield > max_achievable_dmg * (1.0 + 1e-9) + 1e-6:
                    return True
            return False

        # 2. Exact closed-form steady-state stalemate guard for 嗜血 (`enemy_lifesteal > 0.0`)
        if enemy_lifesteal > 0.0:
            avg_e_hit, normal_e_hit = _steady_enemy_hit_stats()
            avg_heal = avg_e_hit * enemy_lifesteal
            normal_heal = normal_e_hit * enemy_lifesteal
            heal_rate = float(cur_e_spd) * avg_heal

            # When steady-state damage rate strictly exceeds lifesteal heal rate,
            # hero win is mathematically guaranteed (never false-stalemate on any speed ratio).
            if dmg_rate > heal_rate + 1e-11:
                return False

            cur_ehp = cur_enemy_hp + enemy_shield
            if cur_ehp < min_ehp_steady - 1e-9:
                min_ehp_steady = cur_ehp
                steady_hero_turns_stale = 0
                steady_enemy_turns_stale = 0
            else:
                if acted_is_hero:
                    steady_hero_turns_stale += 1
                else:
                    steady_enemy_turns_stale += 1

            # Fast-path impossibility bound: if cur_enemy_hp exceeds the worst-case ATB + crit
            # downward phase oscillation, enemy HP can mathematically never reach 0.
            min_e_stale = max(2, (sc_every_int + 1) if has_steel_crit else 2)
            min_h_stale = max(2, int(math.ceil(cur_hero_spd / float(cur_e_spd))) + 1)
            if steady_enemy_turns_stale >= min_e_stale and (
                cur_hit <= 1e-11 or steady_hero_turns_stale >= min_h_stale
            ):
                sc_deficit = (
                    sc_every_int * abs(avg_heal - normal_heal) if has_steel_crit else 0.0
                )
                max_drop = (cur_hero_spd / float(cur_e_spd) + 1.0) * cur_hit + ref_dmg + sc_deficit
                if cur_enemy_hp > max_drop + 1e-6:
                    return True

            # Exact combined-period monotonicity check (handles small-HP / cur_enemy_hp <= max_drop
            # cases where an ATB beat burst either kills within 1 period or proves infinite survival).
            if cur_hero_spd == float(int(cur_hero_spd)):
                h_i = int(cur_hero_spd)
                e_i = int(cur_e_spd)
                g = math.gcd(h_i, e_i)
                p = h_i // g
                q = e_i // g
                c = (sc_every_int + 1) if has_steel_crit else 1
                l_e = math.lcm(q, c)
                l_h = p * (l_e // q)
                if not period_active:
                    period_active = True
                    period_start_hp = cur_enemy_hp
                    period_start_shield = enemy_shield
                    period_h_done = 0
                    period_e_done = 0
                else:
                    if acted_is_hero:
                        period_h_done += 1
                    else:
                        period_e_done += 1
                    if period_h_done == l_h and period_e_done == l_e:
                        if cur_enemy_hp >= period_start_hp - 1e-9 and enemy_shield >= period_start_shield - 1e-9:
                            return True
                        period_start_hp = cur_enemy_hp
                        period_start_shield = enemy_shield
                        period_h_done = 0
                        period_e_done = 0
                    elif period_h_done > l_h or period_e_done > l_e:
                        period_start_hp = cur_enemy_hp
                        period_start_shield = enemy_shield
                        period_h_done = 0
                        period_e_done = 0

        return False

    for turns in range(max_turns):
        if math.isclose(hero_q, enemy_q, rel_tol=0.0, abs_tol=1e-9):
            hero_acts = not (cur_e_spd > cur_hero_spd)
        else:
            hero_acts = hero_q < enemy_q

        if hero_acts:
            hero_q += 1.0
            if hero_stun > 0:
                hero_stun -= 1
                _reset_steady_trackers()
                continue
            if hero_disarm > 0:
                hero_disarm -= 1
                hero_damage_taken += hero_disarm_dmg * max(0.0, 1.0 - cur_hero_mag_res) * hero_dmg_taken_mult
                _reset_steady_trackers()
                continue
            if curse_left > 0:
                curse_left -= 1
                self_hit = max(0.0, eff_hero_atk * curse_mult - cur_hero_def) * max(0.0, 1.0 - cur_hero_phys_res)
                hero_damage_taken += self_hit
                _reset_steady_trackers()
                continue

            hit = _hero_hit_damage()
            if hit <= 1e-11:
                if not has_hellfire and not _can_reflect_now():
                    return None
                if not max_turns_checked and _check_steady_exit(turns, True):
                    return None
                continue

            # Apply hit against enemy shield then HP
            absorbed = min(enemy_shield, hit)
            enemy_shield -= absorbed
            hp_dmg = min(cur_enemy_hp, hit - absorbed)
            cur_enemy_hp -= hp_dmg

            if has_emerg_block and not emerg_triggered and (absorbed + hp_dmg) > 0.0 and cur_enemy_hp > 1e-9:
                emerg_triggered = True
                enemy_shield += eff_max_hp * emerg_ratio
                _reset_steady_trackers()

            if has_thorns and hp_dmg > 0.0:
                hero_damage_taken += hp_dmg * thorns_ratio * max(0.0, 1.0 - cur_hero_mag_res) * hero_dmg_taken_mult
            if has_counter:
                hero_damage_taken += (cur_e_atk * counter_ratio) * hero_dmg_taken_mult
            if hero_lifesteal > 0.0 and not hero_no_heal and hp_dmg > 0.0:
                hero_damage_taken = max(0.0, hero_damage_taken - hp_dmg * hero_lifesteal)

            if cur_enemy_hp <= 1e-9:
                net = max(0.0, hero_damage_taken - eff_hero_shield)
                return _godot_snappedi(net)

            if not max_turns_checked and _check_steady_exit(turns, True):
                return None
        else:
            enemy_q += cur_hero_spd / float(cur_e_spd)

            if has_pride and not pride_triggered and cur_enemy_hp * 2.0 < eff_max_hp:
                pride_triggered = True
                atk_rate += pride_ratio
                cur_e_atk = max(0, int(math.floor(e_base_atk * atk_rate + 1e-9)))
                _reset_steady_trackers()

            if has_hellfire:
                cur_enemy_hp -= hf_self
                hero_damage_taken += hf_hero * hero_dmg_taken_mult
                if cur_enemy_hp <= 1e-9:
                    net = max(0.0, hero_damage_taken - eff_hero_shield)
                    return _godot_snappedi(net)

            cur_ls = enemy_lifesteal + (frenzy_ls if frenzy_turns > 0 else 0.0)
            if frenzy_turns > 0:
                frenzy_turns -= 1

            enemy_attacked = False

            # 1. Continuing a charged cast
            if cast_remaining > 0:
                cast_remaining -= 1
                if cast_remaining == 0:
                    if cast_kind == "firestar":
                        dmg = (cur_e_atk * firestar_mult) * max(0.0, 1.0 - cur_hero_mag_res) * hero_dmg_taken_mult
                        hero_damage_taken += dmg
                        enemy_attacked = True
                    elif cast_kind == "magma":
                        dmg = (cur_e_atk * magma_mult) * max(0.0, 1.0 - cur_hero_mag_res) * hero_dmg_taken_mult
                        hero_damage_taken += dmg
                        cur_hero_phys_res -= magma_pr_drop
                        cur_hero_mag_res -= magma_mr_drop
                        enemy_attacked = True
                    elif cast_kind == "avalanche":
                        dmg = (cur_e_atk * ava_mult) * max(0.0, 1.0 - cur_hero_mag_res) * hero_dmg_taken_mult
                        hero_damage_taken += dmg
                        cur_hero_spd = max(1.0, cur_hero_spd - ava_spd)
                        enemy_attacked = True
                    cast_kind = ""
            # 2. Active skill triggers (in priority order)
            elif burst_uses > 0 and e_mp >= 1:
                e_mp -= 1
                burst_uses -= 1
                dmg = (cur_e_atk * burst_mult) * max(0.0, 1.0 - cur_hero_mag_res) * hero_dmg_taken_mult
                hero_damage_taken += dmg
                hero_stun += burst_stun
                enemy_attacked = True
            elif freeze_uses > 0 and e_mp >= 3:
                e_mp -= 3
                freeze_uses -= 1
                hero_disarm += int(frz_turns)
                hero_disarm_dmg = frz_dmg
            elif poison_uses > 0 and e_mp >= 3:
                e_mp -= 3
                poison_uses -= 1
                hero_damage_taken += poi_dmg * max(0.0, 1.0 - cur_hero_mag_res) * hero_dmg_taken_mult
                cur_hero_phys_res -= poi_pr_drop
                enemy_attacked = True
            elif qs_uses > 0 and e_mp >= 10:
                e_mp -= 10
                qs_uses -= 1
                enemy_shield += cur_enemy_hp * qs_ratio
            elif firestar_uses > 0 and e_mp >= 2:
                e_mp -= 2
                firestar_uses -= 1
                cast_kind = "firestar"
                cast_remaining = firestar_charge
            elif has_magma and e_mp >= 3:
                e_mp -= 3
                cast_kind = "magma"
                cast_remaining = max(1, int(magma_chg))
            elif has_avalanche and e_mp >= 5:
                e_mp -= 5
                cast_kind = "avalanche"
                cast_remaining = max(1, int(ava_chg))
            elif has_mana_burst and e_mp >= 1:
                e_mp -= 1
                burst_total_mult = mburst_base_mult
                if cur_ether_core_stacks >= mburst_need_int:
                    cur_ether_core_stacks -= mburst_need_int
                    burst_total_mult += mburst_extra_mult
                dmg = (cur_e_atk * burst_total_mult) * max(0.0, 1.0 - cur_hero_mag_res) * hero_dmg_taken_mult
                hero_damage_taken += dmg
                if cur_ls > 0.0:
                    cur_enemy_hp = min(eff_max_hp, cur_enemy_hp + dmg * cur_ls)
                enemy_attacked = True
            elif has_mana_bolt and e_mp >= 1:
                e_mp -= 1
                dmg = (cur_e_atk * mb_mult) * max(0.0, 1.0 - cur_hero_mag_res) * hero_dmg_taken_mult
                hero_damage_taken += dmg
                if cur_ls > 0.0:
                    cur_enemy_hp = min(eff_max_hp, cur_enemy_hp + dmg * cur_ls)
                enemy_attacked = True
            elif has_sat_charge and e_mp >= 1:
                e_mp -= 1
                dmg = (cur_e_atk * sat_mult) * max(0.0, 1.0 - cur_hero_mag_res) * hero_dmg_taken_mult
                hero_damage_taken += dmg
                if cur_ls > 0.0:
                    cur_enemy_hp = min(eff_max_hp, cur_enemy_hp + dmg * cur_ls)
                enemy_attacked = True
            else:
                # 3. Normal attack
                enemy_attacked = True
                if immune_normal_left > 0:
                    immune_normal_left -= 1
                else:
                    eff_atk_this = float(cur_e_atk)
                    if has_fire_strike and not fs_used:
                        fs_used = True
                        eff_atk_this *= fs_mult
                        cur_hero_phys_res -= fs_res_drop_ratio

                    if has_ether_blade:
                        dmg = (eff_atk_this * ether_ratio) * max(0.0, 1.0 - cur_hero_mag_res) * hero_dmg_taken_mult
                        hero_damage_taken += dmg
                        if cur_ls > 0.0:
                            cur_enemy_hp = min(eff_max_hp, cur_enemy_hp + dmg * cur_ls)
                    else:
                        base_phys = max(0.0, eff_atk_this - cur_hero_def)
                        if base_phys > 0.0:
                            if has_bite and not bite_applied:
                                hero_dmg_taken_mult += bite_ratio
                                bite_applied = True
                                _reset_steady_trackers()
                            crit_mult = 1.0
                            if has_steel_crit:
                                if sc_counter >= sc_every_int:
                                    crit_mult = sc_mult
                                    sc_counter = 0
                                else:
                                    sc_counter += 1
                            phys_scale = max(0.0, 1.0 - cur_hero_phys_res) * hero_dmg_taken_mult * hero_phys_poison_mult
                            hit_total = base_phys * crit_mult * phys_scale
                            if has_quench:
                                hit_total += quench_bonus * phys_scale
                            if has_swift:
                                hit_total += base_phys * swift_ratio * phys_scale
                            if has_magic_weapon:
                                hit_total += magic_weapon_dmg * max(0.0, 1.0 - cur_hero_mag_res) * hero_dmg_taken_mult
                            if has_shred:
                                cur_hero_def = max(0.0, cur_hero_def * (1.0 - shred_ratio) - shred_flat)
                                if cur_hero_def <= 1e-11 and _hero_hit_damage() <= 1e-11 and not has_hellfire:
                                    return None
                            hero_damage_taken += hit_total
                            if cur_ls > 0.0:
                                cur_enemy_hp = min(eff_max_hp, cur_enemy_hp + hit_total * cur_ls)

            # 神月镜盾: reflect % of hero DEF true damage after each enemy attack (blocked by 不灭之躯)
            if enemy_attacked and _can_reflect_now():
                ref_dmg = cur_hero_def * hero_reflect_def_true_ratio * enemy_dmg_taken_mult
                absorbed = min(enemy_shield, ref_dmg)
                enemy_shield -= absorbed
                cur_enemy_hp -= (ref_dmg - absorbed)
                if cur_enemy_hp <= 1e-9:
                    net = max(0.0, hero_damage_taken - eff_hero_shield)
                    return _godot_snappedi(net)

            if not max_turns_checked and _check_steady_exit(turns, False):
                return None

    return None


def compute_q_blood_slash_values(
    hero: HeroEffectiveStats,
    enemy: dict[str, Any],
    *,
    enemy_phys_res: float = 0.0,
) -> tuple[int, int]:
    """Compute `(enemy_damage, hero_heal)` for 1 cast of `Q` 【血嗜斩】 (`10002`)."""
    traits = set(enemy.get("traits") or ())
    if hero.weiya_hp_threshold == 0.50:
        weiya = hero.hp * 2 > hero.max_hp
    else:
        weiya = hero.hp > hero.max_hp * hero.weiya_hp_threshold
    if weiya:
        raw_dmg = 1.65 * hero.atk + 0.005 * hero.max_hp
        heal = math.floor(0.75 * hero.atk * hero.skill_heal_mult)
    else:
        raw_dmg = 1.25 * hero.atk
        heal = math.floor((1.50 * hero.atk + 0.0125 * hero.max_hp) * hero.skill_heal_mult)

    if "命落终影" in traits or "不灭之躯" in traits:
        return 0, heal

    e_def = int(enemy.get("defense") if enemy.get("defense") is not None else enemy.get("def", 0))
    if "盾牌格挡" in traits:
        sb_flat = float(_enemy_param(enemy, "shield_block_flat", 3.0))
        sb_def_ratio = float(_enemy_param(enemy, "shield_block_def_ratio", 0.25))
        raw_dmg = max(0.0, raw_dmg - (sb_flat + e_def * sb_def_ratio))

    if "圣盾格挡" in traits:
        skills = enemy.get("skills") or {}
        hb_parts = _split_raw_skill_parts(skills.get("圣盾格挡"))
        hb_flat = _skill_part_float(hb_parts, 0, 20.0)
        hb_def_ratio = _skill_part_percent(hb_parts, 1, 10.0)
        raw_dmg = max(0.0, raw_dmg - (hb_flat + e_def * hb_def_ratio))

    eff_e_phys_res = min(enemy_phys_res, max(0.0, enemy_phys_res - hero.phys_pen))
    raw_dmg = max(0.0, raw_dmg * hero.phys_dmg_mult * hero.skill_dmg_mult * max(0.0, 1.0 - eff_e_phys_res))

    if "枯朽腐骨" in traits:
        kuxiu_ratio = float(_enemy_param(enemy, "kuxiu_ratio", 0.25))
        raw_dmg *= 1.0 + kuxiu_ratio

    return max(0, math.floor(raw_dmg)), heal


def assess_monster_combat(
    hero: HeroEffectiveStats,
    monster: dict[str, Any],
    *,
    room_id: str,
    aura_max_hp_bonus: float = 0.0,
    aura_atk_bonus: float = 0.0,
    remnant_kills_on_map: int = 0,
    alive_remnants_on_map: int = 0,
    alive_ice_on_map: int = 0,
    evaluate_q_chip: bool = True,
    room_ctx: Optional[RoomCombatContext] = None,
    ether_drain_active: bool = False,
    alive_constructs_on_map: int = 0,
    alive_water_on_map: int = 0,
    near_commander: bool = False,
    ether_core_stacks: int = 0,
    uncollected_gem_totals: tuple[int, int, int, int, int] = (0, 0, 0, 0, 0),
    suihui_bank: float = 0.0,
    suiyou_bank: float = 0.0,
    map_has_mediocrity_evil: bool = False,
) -> BattleAssessment:
    """Evaluate melee battle loss and optional Q-skill chip savings for a monster."""
    pos_raw = monster.get("live_pos") or monster.get("pos") or (0, 0)
    pos = (int(pos_raw[0]), int(pos_raw[1]))

    if is_allied_unit(monster.get("skills") or ()):
        return BattleAssessment(
            event_name=str(monster.get("event") or ""),
            enemy_id=int(monster.get("enemy_id", 0) or 0),
            name=str(monster.get("name") or ""),
            room_id=room_id,
            pos=pos,
            enemy_hp=int(monster.get("hp", 1) or 1),
            enemy_max_hp=int(monster.get("hp", 1) or 1),
            exp=0,
            gold=0,
            loss=None,
            can_survive=False,
            exact=True,
            unverified_skills=(),
            post_battle_mp_gain=0,
        )

    eff_ether_drain = ether_drain_active
    eff_constructs = alive_constructs_on_map
    eff_water = alive_water_on_map
    eff_near_cmd = near_commander
    eff_allied_atk = 0.0
    eff_mediocrity = map_has_mediocrity_evil
    if room_ctx is not None:
        if aura_max_hp_bonus == 0.0:
            aura_max_hp_bonus = room_ctx.aura_max_hp_bonus
        if aura_atk_bonus == 0.0:
            aura_atk_bonus = room_ctx.aura_atk_bonus
        if remnant_kills_on_map == 0:
            remnant_kills_on_map = room_ctx.remnant_kills_on_map
        if alive_remnants_on_map == 0:
            alive_remnants_on_map = room_ctx.alive_remnants
        if alive_ice_on_map == 0:
            alive_ice_on_map = room_ctx.alive_ice_elements
        eff_ether_drain = eff_ether_drain or room_ctx.ether_drain_active
        if eff_constructs == 0:
            eff_constructs = room_ctx.alive_constructs
        if eff_water == 0:
            eff_water = room_ctx.alive_water_elements
        eff_allied_atk = room_ctx.allied_atk_bonus
        eff_mediocrity = eff_mediocrity or room_ctx.map_has_mediocrity_evil
        if not eff_near_cmd and room_ctx.commander_positions:
            eff_near_cmd = any(
                max(abs(pos[0] - cx), abs(pos[1] - cy)) <= 3
                for cx, cy in room_ctx.commander_positions
            )

    enemy, unverified, hazards = _monster_to_enemy_dict(monster)
    traits_set = set(enemy["traits"])
    base_max_hp = int(enemy["hp"])
    res_hp = compute_crystal_res_hp(enemy, uncollected_gem_totals)
    eff_max_hp = compute_effective_enemy_max_hp(
        enemy,
        enemy_max_hp=base_max_hp,
        aura_max_hp_bonus=aura_max_hp_bonus,
        alive_remnants_on_map=alive_remnants_on_map,
        alive_constructs_on_map=eff_constructs,
        alive_water_on_map=eff_water,
        uncollected_gem_totals=uncollected_gem_totals,
    )
    runtime = monster.get("runtime") or {}
    raw_rt_hp = runtime.get("hp")
    has_runtime_hp = isinstance(raw_rt_hp, (int, float)) and not isinstance(raw_rt_hp, bool)
    if has_runtime_hp:
        enemy_hp_arg: Optional[int] = int(raw_rt_hp)
        cur_hp = int(raw_rt_hp) + res_hp
    else:
        enemy_hp_arg = None
        cur_hp = eff_max_hp
    phys_res = _parse_percent_ratio(monster.get("phys_res", 0.0), 0.0)
    mag_res = _parse_percent_ratio(monster.get("mag_res", 0.0), 0.0)
    enemy_atk_mult = max(0.1, 1.0 - hero.enemy_atk_debuff_ratio)

    sim_kwargs = dict(
        hero_atk=hero.atk,
        hero_def=hero.defense,
        hero_shield=hero.mdef,
        hero_speed=hero.spd,
        enemy=enemy,
        enemy_max_hp=base_max_hp,
        enemy_phys_res=phys_res,
        enemy_mag_res=mag_res,
        aura_max_hp_bonus=aura_max_hp_bonus,
        aura_atk_bonus=aura_atk_bonus,
        remnant_kills_on_map=remnant_kills_on_map,
        alive_remnants_on_map=alive_remnants_on_map,
        alive_ice_on_map=alive_ice_on_map,
        hero_phys_res=hero.phys_res,
        hero_mag_res=hero.mag_res,
        hero_phys_dmg_mult=hero.phys_dmg_mult,
        hero_mag_dmg_mult=hero.mag_dmg_mult,
        hero_shield_effect_mult=hero.shield_effect_mult,
        hero_lifesteal=hero.lifesteal,
        hero_preemptive_hits=hero.preemptive_hits,
        hero_immune_normal_hits=hero.immune_normal_hits,
        hero_reflect_def_true_ratio=hero.reflect_def_true_ratio,
        hero_atk_mag_bonus_ratio=hero.atk_mag_bonus_ratio,
        hero_extra_attack_dmg_mult=hero.extra_attack_dmg_mult,
        hero_phys_pen=hero.phys_pen,
        hero_mag_pen=hero.mag_pen,
        hero_def_ignore_ratio=hero.def_ignore_ratio,
        hero_poison_stacks=hero.poison_stacks,
        hero_allied_atk_bonus=eff_allied_atk,
        hero_has_mastered_awakening=hero.has_mastered_awakening,
        alive_constructs_on_map=eff_constructs,
        alive_water_on_map=eff_water,
        near_commander=eff_near_cmd,
        ether_core_stacks=ether_core_stacks,
        uncollected_gem_totals=uncollected_gem_totals,
        suihui_bank=suihui_bank,
        suiyou_bank=suiyou_bank,
        enemy_atk_mult=enemy_atk_mult,
        map_has_mediocrity_evil=eff_mediocrity,
    )

    loss = simulate_universal_battle(enemy_hp=enemy_hp_arg, **sim_kwargs)

    q_casts = 0
    q_mp_cost = 0
    q_net_hp_loss: Optional[int] = loss
    q_hp_saved = 0
    q_kills_only = False

    if (
        evaluate_q_chip
        and hero.has_blood_slash
        and hero.mp >= 2
        and "命落终影" not in traits_set
        and "不灭之躯" not in traits_set
        and not (("凡庸之恶" in traits_set or eff_mediocrity) and not hero.has_mastered_awakening)
    ):
        max_casts = min(hero.mp // 2, 3)
        sim_hp = hero.hp
        sim_enemy_hp = cur_hp
        total_healed = 0
        best_net = loss if loss is not None else 10**12
        for casts in range(1, max_casts + 1):
            tmp_hero = replace(hero, hp=sim_hp)
            q_dmg, q_heal = compute_q_blood_slash_values(tmp_hero, enemy, enemy_phys_res=phys_res)
            if q_dmg <= 0:
                break
            sim_enemy_hp = max(0, sim_enemy_hp - q_dmg)
            healed_actual = min(max(0, hero.max_hp - sim_hp), q_heal)
            sim_hp += healed_actual
            total_healed += healed_actual
            if sim_enemy_hp == 0:
                net_loss = -total_healed
                if net_loss < best_net:
                    best_net = net_loss
                    q_casts = casts
                    q_mp_cost = casts * 2
                    q_net_hp_loss = net_loss
                    q_hp_saved = (loss - net_loss) if loss is not None else max(0, total_healed)
                    q_kills_only = True
                break
            rem_loss = simulate_universal_battle(enemy_hp=sim_enemy_hp - res_hp, **sim_kwargs)
            if rem_loss is not None and rem_loss < sim_hp:
                net_loss = rem_loss - total_healed
                if net_loss < best_net:
                    best_net = net_loss
                    q_casts = casts
                    q_mp_cost = casts * 2
                    q_net_hp_loss = net_loss
                    q_hp_saved = (loss - net_loss) if loss is not None else 0
                    q_kills_only = False

    can_survive = (loss is not None and loss < hero.hp) or (
        q_casts > 0 and q_net_hp_loss is not None and q_net_hp_loss < hero.hp
    )
    post_mp = (0 if "残躯腐心" in traits_set else 1) - (1 if (eff_ether_drain or "以太涸绝阵" in traits_set) else 0)

    return BattleAssessment(
        event_name=str(monster.get("event") or ""),
        enemy_id=int(monster.get("enemy_id", 0) or 0),
        name=str(monster.get("name") or ""),
        room_id=room_id,
        pos=pos,
        enemy_hp=cur_hp,
        enemy_max_hp=eff_max_hp,
        exp=int(monster.get("exp", 0) or 0),
        gold=int(monster.get("gold", 0) or 0),
        loss=loss,
        can_survive=can_survive,
        exact=len(unverified) == 0,
        unverified_skills=unverified,
        q_casts=q_casts,
        q_mp_cost=q_mp_cost,
        q_net_hp_loss=q_net_hp_loss,
        q_hp_saved=q_hp_saved,
        q_kills_without_melee=q_kills_only,
        post_battle_mp_gain=post_mp,
        overworld_hazards=hazards,
    )

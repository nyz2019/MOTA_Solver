"""Story Mode Pre-Campaign Equipment, Crafting, Food, Talent & Ability-Seed Planner.

Genuine, codex-driven Story Mode optimizer (`出装规划` + `能力点规划`) built on top of
`scarlet/universal_rules.py` and `datasets/scarlet/`:
- Equipment loadout: 1 weapon (`equipType=10`) + up to 4 accessories (`equipType=11`),
  strictly enforcing all 6 mutually exclusive unique categories (`UNIQUE_EQUIP_CATEGORIES`)
  and excluding all deprecated/placeholder equips and cheat accessory `137 镜之恩宠`.
- Crafting / Recasting / Sell-back economy (`codex/formulas.json`, `codex/equips.json`,
  `codex/items.json`, `codex/shops.json`):
  - `upgrade_craft` (`formulaType=2` with `"Equips"`): 100% additive value preservation
    (`gold_lost = 0`), supporting multi-equip merges and `qty > 1` (e.g., `F40` 5x `E2`).
  - `recast_reforge` (`formulaType=3`, `F63..F76`, `F111..F116`): 0-gold directed-cycle
    branch swapping (`gold_cost = 0`, `gold_lost = 0`), including recast-then-upgrade chains.
  - `craft_new` (`formulaType=2` without `"Equips"`): direct forge craft from Gold/materials.
  - `sell_with_loss`: explicit `floor(equipPrice * sell_refund_ratio)` refund and
    `gold_lost = equipPrice - refund` for genuinely owned unused equips with `equipPrice > 0`.
    Unsellable `equipPrice == 0` legendaries (`15, 23, 31, 38, 47, 55`, `137`) are never sold.
- Pre-campaign food buffs (`items 59..61, 63..73` purchasable; `138 菠菜沙拉` owned-only;
  excluding non-food `62 黑光发生器`, zero-effect `57 水手饼干`, deprecated `84..88`, and
  dominated `137 爱心面包`).
- Talent point & Awakening allocation (`codex/talents.json`):
  - Enforces exact `talentLevel` / `2 * talentLevel` costs, cumulative branch `talentTree`
    thresholds (`0, 1, 5, 20, 42, 57, 81`), Tier 6–7 Awakening `精通` gate, `talentConflict`,
    and global mutual exclusion across all 6 Awakening talents (`11, 24, 37, 59, 72, 85`).
  - Detects campaign-wide `凡庸之恶` across all rooms and prioritizes Awakening `精通` (`>=2`)
    when reachable, or emits an explicit deficit warning when unreachable.
  - Models `【血族】` (`label=9`) activation via each branch's Tier-3 `精通` talent
    (`8, 19, 34, 55, 68, 81`).
- Mirror World Ability Seeds (`74..83`) strictly capped by `codex/levels.json` `*_max`
  with zero wasted purchases on capped stats and zero wasted `·极` clamping.
- Joint Gold allocation across equipment upgrades/recasts, Ability Seeds, and food buffs
  evaluated directly via `assess_monster_combat` on hostile (non-allied) campaign monsters.
"""
from __future__ import annotations

from collections import Counter, deque
from dataclasses import dataclass, field, replace
import math
from typing import Any, Iterable, Mapping, Optional

from .live_save import LiveSaveSnapshot, ScarletDatabase
from .universal_rules import (
    ABILITY_SEED_SPEC,
    AWAKENING_TALENT_IDS,
    BRANCH_STATES,
    HeroEffectiveStats,
    UNIQUE_EQUIP_CATEGORIES,
    _monster_to_enemy_dict,
    _parse_percent_ratio,
    apply_ability_seed,
    assess_monster_combat,
    compute_hero_effective_stats,
    find_unique_equip_conflicts,
    get_equip_unique_categories,
    get_equip_unique_category,
    get_level_entry,
    is_allied_unit,
    simulate_universal_battle,
)

__all__ = [
    "UNIQUE_EQUIP_CATEGORIES",
    "StoryBuildPlanRequest",
    "StoryBuildPlan",
    "plan_story_loadout_and_points",
]

# Deprecated/placeholder equip labels and cheat/accessibility accessory
_DEPRECATED_EQUIP_LABELS = frozenset({8, 10, 999})
_DEPRECATED_EQUIP_NAMES = frozenset({"作废", "废弃"})
_CHEAT_ACCESSORY_IDS = frozenset({137})

# Debug shop ID in codex/shops.json (`测试商店4号`)
_DEBUG_SHOP_IDS = frozenset({4})

# Branch metadata keyed by (talentFatherTree, talentSonTree)
_BRANCH_INFO: dict[tuple[int, int], dict[str, Any]] = {
    (1, 1): {"name": "威压", "weapon_label": 0, "blood_talent": 8, "awakening_id": 11, "legendary_weapon": 15},
    (1, 2): {"name": "复仇", "weapon_label": 4, "blood_talent": 19, "awakening_id": 24, "legendary_weapon": 23},
    (1, 3): {"name": "真红", "weapon_label": 1, "blood_talent": 34, "awakening_id": 37, "legendary_weapon": 31},
    (2, 1): {"name": "协奏", "weapon_label": 6, "blood_talent": 55, "awakening_id": 59, "legendary_weapon": 47},
    (2, 2): {"name": "充盈", "weapon_label": 3, "blood_talent": 68, "awakening_id": 72, "legendary_weapon": 38},
    (2, 3): {"name": "夜影", "weapon_label": 5, "blood_talent": 81, "awakening_id": 85, "legendary_weapon": 55},
}
_GENERAL_TREE = (0, 1)
_WEAPON_LABEL_TO_BRANCH: dict[int, tuple[int, int]] = {
    info["weapon_label"]: key for key, info in _BRANCH_INFO.items()
}
_AWAKENING_TO_BRANCH: dict[int, tuple[int, int]] = {
    info["awakening_id"]: key for key, info in _BRANCH_INFO.items()
}
_BRANCH_NAME_TO_KEY: dict[str, tuple[int, int]] = {
    info["name"]: key for key, info in _BRANCH_INFO.items()
}
_LEGENDARY_WEAPON_TO_AWAKENING: dict[int, int] = {
    info["legendary_weapon"]: info["awakening_id"] for info in _BRANCH_INFO.values()
}

# Verified pre-campaign food buff effects (`codex/items.json` & `codex/shops.json`)
# Excludes: 62 黑光发生器 (itemType=8), 57 水手饼干 (0 effect), 84..88 (作废), 137 爱心面包 (dominated by 59)
_FOOD_BUFF_SPECS: dict[int, dict[str, Any]] = {
    59: {"effect_summary": "MAXHP +2%, DEF +3", "max_hp_pct": 0.02, "def_flat": 3},
    60: {"effect_summary": "MAXHP +3%, ATK +4", "max_hp_pct": 0.03, "atk_flat": 4},
    61: {"effect_summary": "HPGETRAT +5%", "hp_get_pct": 0.05},
    63: {"effect_summary": "MAXHP +10%, MDEF +100", "max_hp_pct": 0.10, "mdef_flat": 100},
    64: {"effect_summary": "ATK +8", "atk_flat": 8},
    65: {"effect_summary": "SPD +10%", "spd_pct": 0.10},
    66: {"effect_summary": "ALLDAMRAT +6%", "phys_dmg_pct": 0.06, "mag_dmg_pct": 0.06},
    67: {"effect_summary": "ATK +15, DEF +15, SPD +20, MDEF +45", "atk_flat": 15, "def_flat": 15, "spd_flat": 20, "mdef_flat": 45},
    68: {"effect_summary": "ALLDAMRES +8%", "phys_res": 0.08, "mag_res": 0.08},
    69: {"effect_summary": "先攻 +1", "preemptive_hits": 1},
    70: {"effect_summary": "ATK +10%, MAXMP +4", "atk_pct": 0.10, "max_mp_flat": 4},
    71: {
        "effect_summary": "开局生命 -50% MAXHP, ALLDAMRAT +18%",
        "phys_dmg_pct": 0.18,
        "mag_dmg_pct": 0.18,
        "start_hp_loss_pct": 0.50,
    },
    72: {"effect_summary": "护盾效能 +33%", "shield_effect_pct": 0.33},
    73: {"effect_summary": "ATK +5%, DEF +5%, MDEF +10%, SPD +8%", "atk_pct": 0.05, "def_pct": 0.05, "mdef_pct": 0.10, "spd_pct": 0.08},
    138: {"effect_summary": "ATK +5, SPD -5% (仅持有可用)", "atk_flat": 5, "spd_pct": -0.05, "owned_only": True},
}

# Ability seed stat tuples: (stat_key, basic_id, extreme_id, base_field, cap_key, basic_delta, extreme_delta)
_SEED_STAT_GROUPS: tuple[tuple[str, int, int, str, str, int, int], ...] = (
    ("atk", 74, 79, "base_atk", "atkmax", 2, 10),
    ("def", 75, 80, "base_def", "defmax", 2, 10),
    ("spd", 76, 81, "base_spd", "spdmax", 1, 5),
    ("mdef", 77, 82, "base_mdef", "mdefmax", 6, 30),
    ("max_hp", 78, 83, "base_max_hp", "maxhpmax", 200, 1000),
)

# High-value passive combat talent modifiers for Story combat projection (additive to universal_rules)
# Each entry maps talent_id -> (lv1_mods, lv2_total_mods)
_PASSIVE_TALENT_MODS: dict[int, tuple[dict[str, float], dict[str, float]]] = {
    # General tree (0, 1)
    42: ({"hp_get_pct": 0.04}, {"hp_get_pct": 0.04, "skill_heal_pct": 0.25}),
    43: ({"phys_res": 0.03, "mag_res": 0.03}, {"phys_res": 0.06, "mag_res": 0.06}),
    44: ({"phys_dmg_pct": 0.05}, {"phys_dmg_pct": 0.05, "phys_pen": 0.05}),
    45: ({"skill_dmg_pct": 0.08}, {"skill_dmg_pct": 0.08, "mag_pen": 0.06}),
    46: ({"shield_effect_pct": 0.25}, {"shield_effect_pct": 0.25}),
    47: ({"lifesteal": 0.10}, {"lifesteal": 0.10, "atk_pct": 0.04, "def_pct": 0.04}),
    48: ({}, {"spd_pct": 0.06, "mdef_pct": 0.06}),
    # 威压 (1, 1)
    3: ({"lifesteal": 0.10}, {"lifesteal": 0.20}),
    5: ({"phys_dmg_pct": 0.08}, {"phys_dmg_pct": 0.08, "atk_pct": 0.10}),
    7: ({"hp_get_pct": 0.15}, {"hp_get_pct": 0.15, "phys_dmg_pct": 0.15}),
    12: ({"atk_pct": 0.10}, {"atk_pct": 0.10, "phys_res": 0.20, "mag_res": 0.20, "max_hp_pct": 0.25}),
    13: ({"def_pct": 0.10}, {"def_pct": 0.10, "phys_dmg_pct": 0.24, "mag_dmg_pct": 0.24, "max_mp": 4}),
    14: ({"atk_pct": 0.05, "def_pct": 0.05, "mdef_pct": 0.05, "spd_pct": 0.05}, {"atk_pct": 0.15, "def_pct": 0.15, "mdef_pct": 0.15, "spd_pct": 0.15}),
    # 复仇 (1, 2)
    16: ({"phys_res": 0.07, "mag_res": 0.07}, {"phys_res": 0.07, "mag_res": 0.07}),
    18: ({"atk_pct": 0.05}, {"atk_pct": 0.05, "phys_dmg_pct": 0.11}),
    20: ({"phys_dmg_pct": 0.07}, {"phys_dmg_pct": 0.10}),
    21: ({"max_hp_pct": 0.10}, {"max_hp_pct": 0.10}),
    25: ({"atk_pct": 0.10}, {"atk_pct": 0.10, "phys_dmg_pct": 0.18}),
    26: ({"def_pct": 0.10, "phys_res": 0.15, "mag_res": 0.15}, {"def_pct": 0.10, "phys_res": 0.15, "mag_res": 0.15, "phys_dmg_pct": 0.24, "mag_dmg_pct": 0.24, "max_mp": 4}),
    27: ({"atk_pct": 0.05, "def_pct": 0.05, "mdef_pct": 0.05, "spd_pct": 0.05}, {"atk_pct": 0.15, "def_pct": 0.15, "mdef_pct": 0.15, "spd_pct": 0.15}),
    # 真红 (1, 3)
    29: ({"atk_pct": 0.07}, {"atk_pct": 0.07, "spd_pct": 0.05}),
    33: ({"hp_get_pct": 0.05, "max_mp": 3}, {"hp_get_pct": 0.05, "max_mp": 3, "skill_dmg_pct": 0.20}),
    38: ({"atk_pct": 0.10}, {"atk_pct": 0.10, "spd_pct": 0.10}),
    39: ({"def_pct": 0.10}, {"def_pct": 0.10, "phys_dmg_pct": 0.24, "mag_dmg_pct": 0.24, "max_mp": 4}),
    40: ({"atk_pct": 0.05, "def_pct": 0.05, "mdef_pct": 0.05, "spd_pct": 0.05}, {"atk_pct": 0.15, "def_pct": 0.15, "mdef_pct": 0.15, "spd_pct": 0.15}),
    # 协奏 (2, 1)
    51: ({"skill_dmg_pct": 0.10}, {"skill_dmg_pct": 0.10, "mag_dmg_pct": 0.08}),
    52: ({"skill_dmg_pct": 0.15}, {"skill_dmg_pct": 0.15}),  # mag_pen already in universal_rules
    60: ({"atk_pct": 0.10}, {"atk_pct": 0.10, "mag_dmg_pct": 0.15}),
    61: ({"def_pct": 0.10}, {"def_pct": 0.10, "phys_dmg_pct": 0.24, "mag_dmg_pct": 0.24, "max_mp": 4}),
    62: ({"atk_pct": 0.05, "def_pct": 0.05, "mdef_pct": 0.05, "spd_pct": 0.05}, {"atk_pct": 0.15, "def_pct": 0.15, "mdef_pct": 0.15, "spd_pct": 0.15}),
    # 充盈 (2, 2)
    64: ({"reflect_def_true_ratio": 0.06}, {"reflect_def_true_ratio": 0.12}),
    65: ({"atk_mag_bonus_ratio": 0.03}, {"atk_mag_bonus_ratio": 0.09}),
    66: ({"atk_mag_bonus_ratio": 0.07}, {"atk_mag_bonus_ratio": 0.16}),
    69: ({"mdef_pct": 0.07, "phys_res": 0.05, "mag_res": 0.05, "max_mp": 2}, {"mdef_pct": 0.15, "phys_res": 0.12, "mag_res": 0.12, "max_mp": 4}),
    73: ({"atk_pct": 0.10}, {"atk_pct": 0.10, "atk_mag_bonus_ratio": 0.10}),
    74: ({"def_pct": 0.10}, {"def_pct": 0.10, "phys_dmg_pct": 0.24, "mag_dmg_pct": 0.24, "max_mp": 4}),
    75: ({"atk_pct": 0.05, "def_pct": 0.05, "mdef_pct": 0.05, "spd_pct": 0.05}, {"atk_pct": 0.15, "def_pct": 0.15, "mdef_pct": 0.15, "spd_pct": 0.15}),
    # 夜影 (2, 3)
    78: ({"mdef_pct": 0.12}, {"mdef_pct": 0.12, "phys_res": 0.10, "mag_res": 0.10}),
    79: ({"skill_dmg_pct": 0.12}, {"skill_dmg_pct": 0.12, "phys_dmg_pct": 0.08}),
    81: ({"shield_effect_pct": 0.50}, {"shield_effect_pct": 0.50}),
    83: ({"max_mp": 4}, {"max_mp": 4, "mdef_pct": 0.10}),
    86: ({"def_pct": 0.10, "shield_effect_pct": 0.50}, {"def_pct": 0.10, "shield_effect_pct": 0.50, "phys_dmg_pct": 0.24, "mag_dmg_pct": 0.24, "max_mp": 4}),
    87: ({"atk_pct": 0.10}, {"atk_pct": 0.10, "phys_dmg_pct": 0.15}),
    88: ({"atk_pct": 0.05, "def_pct": 0.05, "mdef_pct": 0.05, "spd_pct": 0.05}, {"atk_pct": 0.15, "def_pct": 0.15, "mdef_pct": 0.15, "spd_pct": 0.15}),
}


@dataclass
class StoryBuildPlanRequest:
    """Normalized request object for Story Mode pre-campaign build & point planning."""

    target_map_id: str
    snapshot_or_state: Any = None
    sell_refund_ratio: float = 0.50
    budget_gold: Optional[int] = None
    level: Optional[int] = None
    hp: Optional[int] = None
    max_hp: Optional[int] = None
    mp: Optional[int] = None
    max_mp: Optional[int] = None
    atk: Optional[int] = None
    defense: Optional[int] = None
    mdef: Optional[int] = None
    spd: Optional[int] = None
    gold: Optional[int] = None
    talent_point: Optional[int] = None
    max_talent_point: Optional[int] = None
    hp_pool: Optional[int] = None
    equip: Optional[dict[str, Optional[str]]] = None
    equip_pool: Optional[list[int]] = None
    formulas: Optional[list[int]] = None
    talents: Optional[dict[str, int]] = None
    items: Optional[dict[str, int]] = None
    skills: Optional[tuple[str, ...]] = None
    difficulty: int = 0


@dataclass
class StoryBuildPlan:
    """Complete JSON-serializable Story Mode pre-campaign recommendation."""

    target_map_id: str
    sell_refund_ratio: float
    recommended_weapon: dict[str, Any]
    recommended_accessories: list[dict[str, Any]]
    craft_or_reforge_steps: list[dict[str, Any]]
    food_buffs: list[dict[str, Any]]
    talent_allocations: list[dict[str, Any]]
    ability_seed_purchases: list[dict[str, Any]]
    gold_budget_breakdown: dict[str, Any]
    projected_hp_saved: int
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_map_id": str(self.target_map_id),
            "sell_refund_ratio": float(self.sell_refund_ratio),
            "recommended_weapon": dict(self.recommended_weapon),
            "recommended_accessories": [dict(a) for a in self.recommended_accessories],
            "craft_or_reforge_steps": [dict(s) for s in self.craft_or_reforge_steps],
            "food_buffs": [dict(f) for f in self.food_buffs],
            "talent_allocations": [dict(t) for t in self.talent_allocations],
            "ability_seed_purchases": [dict(p) for p in self.ability_seed_purchases],
            "gold_budget_breakdown": dict(self.gold_budget_breakdown),
            "projected_hp_saved": int(self.projected_hp_saved),
            "warnings": [str(w) for w in self.warnings],
        }


@dataclass
class _NormalizedHeroInput:
    snapshot: LiveSaveSnapshot
    owned_equips: Counter[int]
    owned_items: Counter[int]
    talents: dict[int, int]
    available_tp: int
    starting_gold: int
    difficulty: int
    allowed_formulas: Optional[frozenset[int]] = None


@dataclass
class _EnemyProfile:
    monster: dict[str, Any]
    room_id: str
    count: int
    hp: int
    enemy_dict: dict[str, Any]
    phys_res: float
    mag_res: float


@dataclass
class _CombatScore:
    winnable_count: int
    survivable_count: int
    total_loss: int
    losses: tuple[Optional[int], ...]
    max_hp: int
    combat_power: int = 0


@dataclass
class _AcquirePlan:
    feasible: bool
    gold_cost: int
    steps: list[dict[str, Any]]
    rem_equips: Counter[int]
    rem_items: Counter[int]


def _validate_sell_refund_ratio(ratio: Any) -> float:
    if isinstance(ratio, bool) or not isinstance(ratio, (int, float)):
        raise ValueError(f"sell_refund_ratio must be a real number in [0.0, 1.0), got {ratio!r}")
    val = float(ratio)
    if math.isnan(val) or math.isinf(val) or val < 0.0 or val >= 1.0:
        raise ValueError(f"sell_refund_ratio must satisfy 0.0 <= sell_refund_ratio < 1.0, got {ratio!r}")
    return val


def _validate_budget_gold(budget_gold: Any) -> Optional[int]:
    if budget_gold is None:
        return None
    if isinstance(budget_gold, bool) or not isinstance(budget_gold, int):
        raise ValueError(f"budget_gold must be a non-negative integer or None, got {budget_gold!r}")
    if budget_gold < 0:
        raise ValueError(f"budget_gold must be >= 0, got {budget_gold!r}")
    return int(budget_gold)


def _resolve_target_level(target_map_id: Any, db: ScarletDatabase) -> tuple[str, dict[str, Any], dict[str, Any]]:
    if not isinstance(target_map_id, str) or not target_map_id.strip():
        raise ValueError(f"Unknown target_map_id: {target_map_id!r}")
    needle = target_map_id.strip()
    levels_index = db.index.get("levels") or {}
    categories = ("main", "side", "challenge", "hub")

    # Exact match pass
    for cat in categories:
        for meta in levels_index.get(cat, ()):
            if meta.get("id") == needle or meta.get("mission_key") == needle:
                return str(meta["id"]), meta, db.load_level(meta["file"])

    # Case-insensitive fallback pass
    needle_low = needle.lower()
    for cat in categories:
        for meta in levels_index.get(cat, ()):
            mid = str(meta.get("id") or "")
            mkey = str(meta.get("mission_key") or "")
            if mid.lower() == needle_low or (mkey and mkey.lower() == needle_low):
                return mid, meta, db.load_level(meta["file"])

    raise ValueError(f"Unknown target_map_id: {target_map_id!r}")


def _normalize_equip_slots(raw_equip: Any) -> dict[str, Optional[str]]:
    slots: dict[str, Optional[str]] = {
        "weapon": None,
        "jewery_1": None,
        "jewery_2": None,
        "jewery_3": None,
        "jewery_4": None,
    }
    if raw_equip is None:
        return slots
    if not isinstance(raw_equip, Mapping):
        raise ValueError(f"equip must be a mapping, got {type(raw_equip).__name__}")
    key_map = {
        "weapon": "weapon",
        "jewery_1": "jewery_1",
        "jewery_2": "jewery_2",
        "jewery_3": "jewery_3",
        "jewery_4": "jewery_4",
        "jewelry_1": "jewery_1",
        "jewelry_2": "jewery_2",
        "jewelry_3": "jewery_3",
        "jewelry_4": "jewery_4",
        "acc1": "jewery_1",
        "acc2": "jewery_2",
        "acc3": "jewery_3",
        "acc4": "jewery_4",
        "accessory_1": "jewery_1",
        "accessory_2": "jewery_2",
        "accessory_3": "jewery_3",
        "accessory_4": "jewery_4",
    }
    for k, v in raw_equip.items():
        canon = key_map.get(str(k).strip().lower())
        if canon is None:
            continue
        if v is None or isinstance(v, bool):
            continue
        s = str(v).strip()
        if s and s != "0":
            try:
                eid_int = int(s)
            except ValueError:
                continue
            if eid_int <= 0:
                continue
            slots[canon] = str(eid_int)
    return slots


def _parse_strict_int(val: Any, field_name: str) -> int:
    if isinstance(val, bool):
        raise ValueError(f"{field_name} must be a finite number, not bool: {val!r}")
    if isinstance(val, int):
        return int(val)
    if isinstance(val, float):
        if math.isnan(val) or math.isinf(val):
            raise ValueError(f"{field_name} must be finite, got {val!r}")
        return int(val)
    if isinstance(val, str):
        s_val = val.strip()
        try:
            return int(s_val)
        except ValueError:
            try:
                fv = float(s_val)
            except ValueError as exc:
                raise ValueError(f"{field_name} must be a finite number, got {val!r}") from exc
            if math.isnan(fv) or math.isinf(fv):
                raise ValueError(f"{field_name} must be finite, got {val!r}")
            return int(fv)
    raise ValueError(f"{field_name} must be a finite number, got {type(val).__name__}")


def _parse_strict_exact_int(val: Any, field_name: str) -> int:
    if isinstance(val, bool):
        raise ValueError(f"{field_name} must be a finite integer, not bool: {val!r}")
    if isinstance(val, int):
        return int(val)
    if isinstance(val, float):
        if math.isnan(val) or math.isinf(val):
            raise ValueError(f"{field_name} must be finite, got {val!r}")
        if not val.is_integer():
            raise ValueError(f"{field_name} must be an integer, got {val!r}")
        return int(val)
    if isinstance(val, str):
        s_val = val.strip()
        try:
            return int(s_val)
        except ValueError:
            try:
                fv = float(s_val)
            except ValueError as exc:
                raise ValueError(f"{field_name} must be a finite integer, got {val!r}") from exc
            if math.isnan(fv) or math.isinf(fv) or not fv.is_integer():
                raise ValueError(f"{field_name} must be a finite integer, got {val!r}")
            return int(fv)
    raise ValueError(f"{field_name} must be a finite integer, got {type(val).__name__}")


def _parse_equip_pool_counts(raw: Any, field_name: str = "equip_pool") -> Counter[int]:
    """Parse list/tuple/set or mapping form equip_pool into O(unique equips) Counter[int] with strict validation."""
    counts: Counter[int] = Counter()
    if raw is None:
        return counts
    if isinstance(raw, Mapping):
        for k, v in raw.items():
            eid = _parse_strict_exact_int(k, f"{field_name} key")
            cnt = _parse_strict_exact_int(v, f"{field_name}[{k!r}]")
            if eid > 0 and cnt > 0:
                counts[eid] += cnt
        return counts
    if isinstance(raw, (list, tuple, set, frozenset)):
        for elem in raw:
            if isinstance(elem, Mapping) and "id" in elem:
                eid = _parse_strict_exact_int(elem["id"], f"{field_name}[].id")
                cnt = (
                    _parse_strict_exact_int(elem["count"], f"{field_name}[].count")
                    if "count" in elem and elem["count"] is not None
                    else 1
                )
                if eid > 0 and cnt > 0:
                    counts[eid] += cnt
            else:
                eid = _parse_strict_exact_int(elem, f"{field_name}[]")
                if eid > 0:
                    counts[eid] += 1
        return counts
    raise ValueError(f"{field_name} must be a list/tuple/set or mapping, got {type(raw).__name__}")


def _parse_formula_ids(raw: Any, field_name: str = "formulas") -> list[int]:
    counts = _parse_equip_pool_counts(raw, field_name=field_name)
    return sorted(counts.keys())


def _parse_skill_tuple(raw: Any, field_name: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple, set, frozenset)):
        raise ValueError(f"{field_name} must be a list/tuple/set, got {type(raw).__name__}")
    out: list[str] = []
    for elem in raw:
        if isinstance(elem, bool) or not isinstance(elem, (str, int)):
            raise ValueError(f"{field_name} elements must be str or int, got {type(elem).__name__}")
        out.append(str(elem))
    return tuple(out)


def _cumulative_level_baseline(level: int, db: ScarletDatabase) -> dict[str, int]:
    """Compute reasonable default base stats for offline chapter planning when no state is provided."""
    lvl = max(1, min(25, int(level)))
    levels_entries = db.get_codex("levels").get("entries", {})
    entry = levels_entries.get(str(lvl)) or levels_entries.get("1") or {}
    # Cumulative talent points earned up to `lvl`
    cum_tp = 0
    for lv_i in range(1, lvl):
        le = levels_entries.get(str(lv_i))
        if isinstance(le, dict):
            cum_tp += int(le.get("talentpointup", 0) or 0)
    # Use ~65% of level cap as realistic un-capped Story base stats so seeds have headroom
    atk = max(5, int(int(entry.get("atkmax", 20) or 20) * 0.65))
    defense = max(5, int(int(entry.get("defmax", 20) or 20) * 0.65))
    mdef = max(10, int(int(entry.get("mdefmax", 60) or 60) * 0.65))
    spd = max(5, int(int(entry.get("spdmax", 10) or 10) * 0.65))
    max_hp = max(1000, int(int(entry.get("maxhpmax", 2000) or 2000) * 0.70))
    return {
        "level": lvl,
        "hp": max_hp,
        "max_hp": max_hp,
        "mp": 10,
        "max_mp": 10,
        "atk": atk,
        "def": defense,
        "mdef": mdef,
        "spd": spd,
        "gold": 0,
        "blood_point": 0,
        "hp_pool": 0,
        "talent_point": cum_tp,
        "max_talent_point": cum_tp,
    }


def _normalize_input_state(
    snapshot_or_state: Any,
    level_meta: dict[str, Any],
    db: ScarletDatabase,
    *,
    budget_gold: Optional[int],
) -> _NormalizedHeroInput:
    """Normalize LiveSaveSnapshot, StoryBuildPlanRequest, raw/flat dict, or None."""
    req_obj: Optional[StoryBuildPlanRequest] = None
    src = snapshot_or_state
    if isinstance(src, StoryBuildPlanRequest):
        req_obj = src
        src = req_obj.snapshot_or_state

    min_level = max(1, int(level_meta.get("min_level", 1) or 1))
    defaults = _cumulative_level_baseline(min_level, db)
    allowed_formulas: Optional[frozenset[int]] = None

    if isinstance(src, LiveSaveSnapshot):
        snap = src
        st = dict(snap.stats)
        tp = snap.talent_point if snap.talent_point != 0 else int(st.get("talent_point", 0) or 0)
        max_tp = snap.max_talent_point if snap.max_talent_point != 0 else int(st.get("max_talent_point", tp) or tp)
        hp_pool = snap.hp_pool if snap.hp_pool != 0 else int(st.get("hp_pool", 0) or 0)
        st["talent_point"] = max(0, int(tp))
        st["max_talent_point"] = max(st["talent_point"], int(max_tp))
        st["hp_pool"] = max(0, int(hp_pool))
        equip_slots = _normalize_equip_slots(snap.equip)
        equip_pool_counts = _parse_equip_pool_counts(snap.equip_pool, "equip_pool")
        talents_raw = dict(snap.talents)
        items_raw = dict(snap.items)
        formulas_list = list(snap.formulas)
        allowed_formulas = frozenset(int(x) for x in formulas_list)
        skills_tuple = tuple(snap.skills)
        skills_ready = tuple(snap.skills_ready)
        difficulty = int(snap.difficulty or 0)
    elif isinstance(src, Mapping):
        if "gameData" in src and isinstance(src["gameData"], Mapping):
            snap = LiveSaveSnapshot.from_save_dict(dict(src), source_path="story_plan_inline.save")
            st = dict(snap.stats)
            equip_slots = _normalize_equip_slots(snap.equip)
            equip_pool_counts = _parse_equip_pool_counts(snap.equip_pool, "equip_pool")
            talents_raw = dict(snap.talents)
            items_raw = dict(snap.items)
            formulas_list = list(snap.formulas)
            allowed_formulas = frozenset(int(x) for x in formulas_list)
            skills_tuple = tuple(snap.skills)
            skills_ready = tuple(snap.skills_ready)
            difficulty = int(snap.difficulty or 0)
        else:
            raw_stats = src.get("stats")
            if "stats" in src and raw_stats is not None and not isinstance(raw_stats, Mapping):
                raise ValueError("stats must be a dict")
            nested_stats = raw_stats if isinstance(raw_stats, Mapping) else {}

            lvl_val = src["level"] if ("level" in src and src["level"] is not None) else nested_stats.get("level")
            if lvl_val is not None:
                defaults = _cumulative_level_baseline(_parse_strict_int(lvl_val, "level"), db)

            def _pick_stat(keys: tuple[str, ...], default_key: str) -> int:
                for k in keys:
                    if k in src and src[k] is not None:
                        return _parse_strict_int(src[k], k)
                for k in keys:
                    if k in nested_stats and nested_stats[k] is not None:
                        return _parse_strict_int(nested_stats[k], f"stats.{k}")
                return int(defaults[default_key])

            max_hp_val = _pick_stat(("max_hp", "maxHp", "MAXHP"), "max_hp")
            hp_val = _pick_stat(("hp", "HP"), "hp")
            if "hp" not in src and "hp" not in nested_stats and "HP" not in src and "HP" not in nested_stats:
                hp_val = max_hp_val
            tp_val = _pick_stat(("talent_point", "talentPoint"), "talent_point")
            if (
                "talent_point" not in src
                and "talent_point" not in nested_stats
                and "talentPoint" not in src
                and "talentPoint" not in nested_stats
            ):
                if any(k in src for k in ("atk", "def", "defense", "gold", "equip", "equip_pool")) or bool(nested_stats):
                    tp_val = 0
            max_tp_val = _pick_stat(("max_talent_point", "maxTalentPoint"), "max_talent_point")
            if max_tp_val < tp_val:
                max_tp_val = tp_val

            st = {
                "level": max(1, _pick_stat(("level",), "level")),
                "hp": max(1, hp_val),
                "max_hp": max(1, max_hp_val),
                "mp": max(0, _pick_stat(("mp", "MP"), "mp")),
                "max_mp": max(0, _pick_stat(("max_mp", "maxMp", "MAXMP"), "max_mp")),
                "atk": max(0, _pick_stat(("atk", "ATK"), "atk")),
                "def": max(0, _pick_stat(("def", "defense", "DEF"), "def")),
                "mdef": max(0, _pick_stat(("mdef", "MDEF"), "mdef")),
                "spd": max(1, _pick_stat(("spd", "SPD"), "spd")),
                "exp": max(0, _pick_stat(("exp",), "gold") if ("exp" in src or "exp" in nested_stats) else 0),
                "gold": max(0, _pick_stat(("gold",), "gold")),
                "blood_point": max(0, _pick_stat(("blood_point", "bloodPoint"), "blood_point")),
                "hp_pool": max(0, _pick_stat(("hp_pool",), "hp_pool")),
                "talent_point": max(0, tp_val),
                "max_talent_point": max(0, max_tp_val),
            }
            equip_slots = _normalize_equip_slots(src.get("equip"))
            raw_ep = src["equip_pool"] if ("equip_pool" in src and src["equip_pool"] is not None) else src.get("equipPool")
            equip_pool_counts = _parse_equip_pool_counts(raw_ep, "equip_pool")
            raw_t = src["talents"] if ("talents" in src and src["talents"] is not None) else src.get("talent")
            talents_raw = {}
            if raw_t is not None:
                if not isinstance(raw_t, Mapping):
                    raise ValueError(f"talents must be a mapping, got {type(raw_t).__name__}")
                for k, v in raw_t.items():
                    if v is None:
                        continue
                    iv = _parse_strict_int(v, f"talents.{k}")
                    if iv > 0:
                        talents_raw[str(k)] = iv
            raw_i = src["items"] if ("items" in src and src["items"] is not None) else src.get("item")
            items_raw = {}
            if raw_i is not None:
                if not isinstance(raw_i, Mapping):
                    raise ValueError(f"items must be a mapping, got {type(raw_i).__name__}")
                for k, v in raw_i.items():
                    if v is None:
                        continue
                    iv = _parse_strict_int(v, f"items.{k}")
                    if iv > 0:
                        items_raw[str(k)] = iv
            has_explicit_formulas = (
                ("formulas" in src and src["formulas"] is not None)
                or ("formula" in src and src["formula"] is not None)
            )
            raw_f = src["formulas"] if ("formulas" in src and src["formulas"] is not None) else src.get("formula")
            formulas_list = _parse_formula_ids(raw_f, "formulas")
            if has_explicit_formulas:
                allowed_formulas = frozenset(formulas_list)
            skills_tuple = _parse_skill_tuple(src.get("skills"), "skills")
            skills_ready = _parse_skill_tuple(src.get("skills_ready"), "skills_ready")
            raw_diff = src.get("difficulty", 0)
            difficulty = _parse_strict_int(raw_diff, "difficulty") if raw_diff is not None else 0
    elif src is None:
        st = dict(defaults)
        st["exp"] = 0
        equip_slots = _normalize_equip_slots(None)
        equip_pool_counts = Counter()
        talents_raw = {}
        items_raw = {}
        formulas_list = []
        allowed_formulas = None
        skills_tuple = ()
        skills_ready = ()
        difficulty = 0
    else:
        raise ValueError(f"Unsupported snapshot_or_state type: {type(src).__name__}")

    # Apply explicit StoryBuildPlanRequest overrides if provided
    if req_obj is not None:
        if req_obj.level is not None:
            st["level"] = max(1, _parse_strict_int(req_obj.level, "level"))
        if req_obj.max_hp is not None:
            st["max_hp"] = max(1, _parse_strict_int(req_obj.max_hp, "max_hp"))
        if req_obj.hp is not None:
            st["hp"] = max(1, _parse_strict_int(req_obj.hp, "hp"))
        elif req_obj.max_hp is not None and src is None:
            st["hp"] = st["max_hp"]
        if req_obj.mp is not None:
            st["mp"] = max(0, _parse_strict_int(req_obj.mp, "mp"))
        if req_obj.max_mp is not None:
            st["max_mp"] = max(0, _parse_strict_int(req_obj.max_mp, "max_mp"))
        if req_obj.atk is not None:
            st["atk"] = max(0, _parse_strict_int(req_obj.atk, "atk"))
        if req_obj.defense is not None:
            st["def"] = max(0, _parse_strict_int(req_obj.defense, "defense"))
        if req_obj.mdef is not None:
            st["mdef"] = max(0, _parse_strict_int(req_obj.mdef, "mdef"))
        if req_obj.spd is not None:
            st["spd"] = max(1, _parse_strict_int(req_obj.spd, "spd"))
        if req_obj.gold is not None:
            st["gold"] = max(0, _parse_strict_int(req_obj.gold, "gold"))
        if req_obj.talent_point is not None:
            st["talent_point"] = max(0, _parse_strict_int(req_obj.talent_point, "talent_point"))
        if req_obj.max_talent_point is not None:
            st["max_talent_point"] = max(
                st["talent_point"], _parse_strict_int(req_obj.max_talent_point, "max_talent_point")
            )
        if req_obj.hp_pool is not None:
            st["hp_pool"] = max(0, _parse_strict_int(req_obj.hp_pool, "hp_pool"))
        if req_obj.equip is not None:
            equip_slots = _normalize_equip_slots(req_obj.equip)
        if req_obj.equip_pool is not None:
            equip_pool_counts = _parse_equip_pool_counts(req_obj.equip_pool, "equip_pool")
        if req_obj.formulas is not None:
            formulas_list = _parse_formula_ids(req_obj.formulas, "formulas")
            allowed_formulas = frozenset(formulas_list)
        if req_obj.talents is not None:
            if not isinstance(req_obj.talents, Mapping):
                raise ValueError(f"talents must be a mapping, got {type(req_obj.talents).__name__}")
            talents_raw = {}
            for k, v in req_obj.talents.items():
                if v is None:
                    continue
                iv = _parse_strict_int(v, f"talents.{k}")
                if iv > 0:
                    talents_raw[str(k)] = iv
        if req_obj.items is not None:
            if not isinstance(req_obj.items, Mapping):
                raise ValueError(f"items must be a mapping, got {type(req_obj.items).__name__}")
            items_raw = {}
            for k, v in req_obj.items.items():
                if v is None:
                    continue
                iv = _parse_strict_int(v, f"items.{k}")
                if iv > 0:
                    items_raw[str(k)] = iv
        if req_obj.skills is not None:
            skills_tuple = _parse_skill_tuple(req_obj.skills, "skills")
        if req_obj.difficulty is not None:
            parsed_diff = _parse_strict_int(req_obj.difficulty, "difficulty")
            if parsed_diff != 0 or src is None:
                difficulty = parsed_diff

    starting_gold = budget_gold if budget_gold is not None else max(0, int(st.get("gold", 0) or 0))
    st["gold"] = starting_gold

    # Validate equipped slots & equip_pool against codex BEFORE counting into owned_equips
    # (prevents wrong-slot, duplicate-slot, deprecated, cheat, or unknown equips from leaking phantom copies)
    equips_entries = db.get_codex("equips").get("entries", {})
    equipped_counts: Counter[int] = Counter()
    raw_w = equip_slots.get("weapon")
    if raw_w not in (None, "", "0"):
        wid = int(raw_w)
        w_entry = equips_entries.get(str(wid))
        if _is_valid_story_equip(wid, w_entry) and int(w_entry.get("equipType", 0)) == 10:
            equipped_counts[wid] = 1
    seen_valid_accs: set[int] = set()
    for slot_name in ("jewery_1", "jewery_2", "jewery_3", "jewery_4"):
        val = equip_slots.get(slot_name)
        if val not in (None, "", "0"):
            aid = int(val)
            if aid in seen_valid_accs:
                continue
            a_entry = equips_entries.get(str(aid))
            if _is_valid_story_equip(aid, a_entry) and int(a_entry.get("equipType", 0)) == 11:
                seen_valid_accs.add(aid)
                equipped_counts[aid] = 1
    pool_counts: Counter[int] = Counter()
    for eid, cnt in equip_pool_counts.items():
        if cnt > 0 and _is_valid_story_equip(eid, equips_entries.get(str(eid))):
            pool_counts[eid] = int(cnt)
    owned_equips: Counter[int] = Counter()
    for eid in set(equipped_counts) | set(pool_counts):
        owned_equips[eid] = max(equipped_counts[eid], pool_counts[eid])

    # Build canonical LiveSaveSnapshot for universal_rules combat simulation (O(unique equips) equip_pool)
    norm_snap = LiveSaveSnapshot(
        source_path="story_planner_state",
        source_kind="plain",
        slot_index=None,
        mtime_ns=0,
        save_time=0.0,
        mode="campaign",
        difficulty=difficulty,
        mission_id=level_meta.get("mission_id"),
        room_id=str(level_meta.get("start_map") or ""),
        map_name=str(level_meta.get("map_name") or ""),
        pos=(0, 0),
        direction=0,
        stats=st,
        keys={
            "yellow": int(items_raw.get("1", 0)),
            "blue": int(items_raw.get("2", 0)),
            "red": int(items_raw.get("3", 0)),
            "green": int(items_raw.get("4", 0)),
        },
        items=items_raw,
        equip=equip_slots,
        talents=talents_raw,
        skills=skills_tuple,
        skills_ready=skills_ready,
        formulas=formulas_list,
        game_variables={},
        map_data={},
        cleared_events_by_room={},
        total_cleared_events=0,
        content_hash="story_planner",
        equip_pool=sorted(pool_counts.keys()),
        talent_point=int(st["talent_point"]),
        max_talent_point=int(st["max_talent_point"]),
        hp_pool=int(st["hp_pool"]),
    )

    owned_items: Counter[int] = Counter()
    for k, v in items_raw.items():
        try:
            iid = int(k)
        except ValueError:
            continue
        if iid > 0 and int(v) > 0:
            owned_items[iid] = int(v)

    talents_int: dict[int, int] = {}
    for k, v in talents_raw.items():
        try:
            tid = int(k)
        except ValueError:
            continue
        if tid > 1 and int(v) > 0:
            talents_int[tid] = min(2, int(v))

    return _NormalizedHeroInput(
        snapshot=norm_snap,
        owned_equips=owned_equips,
        owned_items=owned_items,
        talents=talents_int,
        available_tp=max(0, int(st["talent_point"])),
        starting_gold=starting_gold,
        difficulty=difficulty,
        allowed_formulas=allowed_formulas,
    )


def _is_deprecated_equip(entry: Mapping[str, Any]) -> bool:
    name = str(entry.get("equipName") or "").strip()
    if name in _DEPRECATED_EQUIP_NAMES:
        return True
    labels = entry.get("equipLabel") or ()
    return any(int(lb) in _DEPRECATED_EQUIP_LABELS for lb in labels)


def _is_valid_story_equip(eid: int, entry: Optional[Mapping[str, Any]]) -> bool:
    if not isinstance(entry, Mapping):
        return False
    if eid in _CHEAT_ACCESSORY_IDS:
        return False
    if _is_deprecated_equip(entry):
        return False
    return int(entry.get("equipType", 0) or 0) in (10, 11)


class _EconomyGraph:
    """Codex-driven economy, crafting (`formulaType=2`), and recasting (`formulaType=3`) graph."""

    def __init__(
        self,
        db: ScarletDatabase,
        allowed_formulas: Optional[Iterable[int]] = None,
    ) -> None:
        self.db = db
        self.equips: dict[int, dict[str, Any]] = {}
        for k, v in db.get_codex("equips").get("entries", {}).items():
            if isinstance(v, dict):
                self.equips[int(k)] = v

        self.items: dict[int, dict[str, Any]] = {}
        for k, v in db.get_codex("items").get("entries", {}).items():
            if isinstance(v, dict):
                self.items[int(k)] = v

        self.purchasable_items: set[int] = set()
        for k, shop in db.get_codex("shops").get("entries", {}).items():
            sid = int(k)
            if sid in _DEBUG_SHOP_IDS or not isinstance(shop, dict):
                continue
            for item_id in shop.get("shopList") or ():
                iid = int(item_id)
                it = self.items.get(iid)
                if it is not None and int(it.get("itemPrice", 0) or 0) > 0:
                    self.purchasable_items.add(iid)

        formulas_codex = db.get_codex("formulas")
        allowed_set = frozenset(int(x) for x in allowed_formulas) if allowed_formulas is not None else None
        self.formulas: dict[int, dict[str, Any]] = {}
        self.craft_formulas_by_output: dict[int, list[dict[str, Any]]] = {}
        self.recast_edges: dict[int, list[tuple[int, int]]] = {}
        self.recast_sources_by_target: dict[int, list[tuple[int, int]]] = {}
        self.upgrade_targets_by_input: dict[int, list[tuple[int, int]]] = {}

        for k, f in (formulas_codex.get("formulas") or {}).items():
            if not isinstance(f, dict):
                continue
            fid = int(f.get("id", k))
            if allowed_set is not None and fid not in allowed_set:
                continue
            self.formulas[fid] = f
            ftype = int(f.get("formulaType", 0) or 0)
            out_type = int(f.get("finishedProductType", -1))
            out_id = int(f.get("finishedProductId", 0) or 0)
            mats = f.get("formulaMaterials") or {}

            if ftype == 2 and out_type == 1:
                self.craft_formulas_by_output.setdefault(out_id, []).append(f)
                for pair in mats.get("Equips") or ():
                    in_eid = int(pair[0])
                    self.upgrade_targets_by_input.setdefault(in_eid, []).append((out_id, fid))
            elif ftype == 3 and out_type == 1:
                eq_mats = mats.get("Equips") or ()
                if len(eq_mats) == 1 and int(eq_mats[0][1]) == 1:
                    src_eid = int(eq_mats[0][0])
                    self.recast_edges.setdefault(src_eid, []).append((out_id, fid))
                    self.recast_sources_by_target.setdefault(out_id, []).append((src_eid, fid))

        self._recast_cache: dict[tuple[int, int], Optional[list[int]]] = {}

    def equip_price(self, eid: int) -> int:
        entry = self.equips.get(eid)
        return int(entry.get("equipPrice", 0) or 0) if entry else 0

    def equip_name(self, eid: int) -> str:
        entry = self.equips.get(eid)
        return str(entry.get("equipName") or f"Equip#{eid}") if entry else f"Equip#{eid}"

    def item_price(self, iid: int) -> int:
        entry = self.items.get(iid)
        return int(entry.get("itemPrice", 0) or 0) if entry else 0

    def item_name(self, iid: int) -> str:
        entry = self.items.get(iid)
        return str(entry.get("itemName") or f"Item#{iid}") if entry else f"Item#{iid}"

    def find_recast_path(self, src_eid: int, dst_eid: int) -> Optional[list[int]]:
        """Shortest directed path of `formulaType=3` formula IDs from `src_eid` to `dst_eid` (0 Gold)."""
        if src_eid == dst_eid:
            return []
        key = (src_eid, dst_eid)
        if key in self._recast_cache:
            return self._recast_cache[key]
        q: deque[tuple[int, list[int]]] = deque([(src_eid, [])])
        visited = {src_eid}
        result: Optional[list[int]] = None
        while q:
            cur, path = q.popleft()
            for nxt, fid in self.recast_edges.get(cur, ()):
                if nxt == dst_eid:
                    result = path + [fid]
                    q.clear()
                    break
                if nxt not in visited:
                    visited.add(nxt)
                    q.append((nxt, path + [fid]))
        self._recast_cache[key] = result
        return result

    def recast_reachable(self, src_eid: int) -> set[int]:
        visited = {src_eid}
        q = deque([src_eid])
        while q:
            cur = q.popleft()
            for nxt, _ in self.recast_edges.get(cur, ()):
                if nxt not in visited:
                    visited.add(nxt)
                    q.append(nxt)
        return visited

    def upgrade_reachable_from_owned(self, owned_equips: Counter[int], max_depth: int = 5) -> set[int]:
        """Return all equips reachable via recast (`formulaType=3`) and/or upgrade chains (`formulaType=2`)."""
        seen: set[int] = set()
        frontier: set[int] = set(eid for eid, c in owned_equips.items() if c > 0)
        for _ in range(max_depth):
            expanded: set[int] = set()
            for eid in frontier:
                for r_eid in self.recast_reachable(eid):
                    if r_eid not in seen:
                        expanded.add(r_eid)
                    for up_eid, _ in self.upgrade_targets_by_input.get(r_eid, ()):
                        if up_eid not in seen:
                            expanded.add(up_eid)
                for up_eid, _ in self.upgrade_targets_by_input.get(eid, ()):
                    if up_eid not in seen:
                        expanded.add(up_eid)
            seen |= expanded
            frontier = expanded
            if not frontier:
                break
        return seen

    def _acquire_one(
        self,
        target_eid: int,
        rem_equips: Counter[int],
        rem_items: Counter[int],
        visiting: set[int],
    ) -> _AcquirePlan:
        """Recursively compute minimum-gold acquisition steps for 1 copy of `target_eid`."""
        if rem_equips[target_eid] > 0:
            ne = Counter(rem_equips)
            ne[target_eid] -= 1
            return _AcquirePlan(True, 0, [], ne, Counter(rem_items))

        # Check 0-gold recast from any owned equip in the same cycle
        best_recast: Optional[tuple[int, int, list[int]]] = None
        for src_eid, cnt in sorted(rem_equips.items()):
            if cnt <= 0:
                continue
            path = self.find_recast_path(src_eid, target_eid)
            if path:
                cand = (len(path), src_eid, path)
                if best_recast is None or cand < best_recast:
                    best_recast = cand
        if best_recast is not None:
            _, src_eid, path = best_recast
            ne = Counter(rem_equips)
            ne[src_eid] -= 1
            f_codes = "->".join(f"F{fid}" for fid in path)
            step = {
                "action": "recast_reforge",
                "equip_id": target_eid,
                "equip_name": self.equip_name(target_eid),
                "from_equip_ids": [src_eid],
                "formula_ids": list(path),
                "gold_cost": 0,
                "refund": 0,
                "gold_lost": 0,
                "reason": f"0金币重铸（{self.equip_name(src_eid)} -> {self.equip_name(target_eid)}，配方 {f_codes}，无折价损失）",
            }
            return _AcquirePlan(True, 0, [step], ne, Counter(rem_items))

        if target_eid in visiting:
            return _AcquirePlan(False, 0, [], rem_equips, rem_items)

        formulas = self.craft_formulas_by_output.get(target_eid, ())
        recast_preds = self.recast_sources_by_target.get(target_eid, ())
        if not formulas and not recast_preds:
            return _AcquirePlan(False, 0, [], rem_equips, rem_items)

        next_visiting = visiting | {target_eid}
        best_plan: Optional[_AcquirePlan] = None
        for f in formulas:
            fid = int(f["id"])
            mats = f.get("formulaMaterials") or {}
            cur_eq = Counter(rem_equips)
            cur_it = Counter(rem_items)
            sub_steps: list[dict[str, Any]] = []
            sub_cost = 0
            feasible = True

            # Acquire input equips (handling multi-equip merges & qty > 1 like F40: 5x E2)
            eq_inputs = mats.get("Equips") or ()
            consumed_from_ids: list[int] = []
            for pair in eq_inputs:
                in_eid, qty = int(pair[0]), int(pair[1])
                for _ in range(qty):
                    sub = self._acquire_one(in_eid, cur_eq, cur_it, next_visiting)
                    if not sub.feasible:
                        feasible = False
                        break
                    cur_eq = sub.rem_equips
                    cur_it = sub.rem_items
                    sub_steps.extend(sub.steps)
                    sub_cost += sub.gold_cost
                    consumed_from_ids.append(in_eid)
                if not feasible:
                    break
            if not feasible:
                continue

            # Acquire item materials (consume owned first, buy shortfall if sold in shops)
            step_gold = int(mats.get("Gold", 0) or 0)
            for pair in mats.get("Items") or ():
                iid, qty = int(pair[0]), int(pair[1])
                use_owned = min(cur_it[iid], qty)
                cur_it[iid] -= use_owned
                shortfall = qty - use_owned
                if shortfall > 0:
                    if iid not in self.purchasable_items:
                        feasible = False
                        break
                    step_gold += shortfall * self.item_price(iid)
            if not feasible:
                continue

            action = "upgrade_craft" if eq_inputs else "craft_new"
            if action == "upgrade_craft":
                src_names = " + ".join(self.equip_name(x) for x in consumed_from_ids)
                reason = f"无损升级锻造（消耗 {src_names}，配方 F{fid}，100% 保留前置价值）"
            else:
                reason = f"新建锻造（配方 F{fid}）"

            step = {
                "action": action,
                "equip_id": target_eid,
                "equip_name": self.equip_name(target_eid),
                "from_equip_ids": consumed_from_ids,
                "formula_ids": [fid],
                "gold_cost": int(step_gold),
                "refund": 0,
                "gold_lost": 0,
                "reason": reason,
            }
            total_cost = sub_cost + step_gold
            plan = _AcquirePlan(True, total_cost, sub_steps + [step], cur_eq, cur_it)
            if best_plan is None or (plan.gold_cost, len(plan.steps)) < (best_plan.gold_cost, len(best_plan.steps)):
                best_plan = plan

        # Also evaluate legal `craft -> recast` (`formulaType=2 -> formulaType=3`) chains
        for src_eid, fid in recast_preds:
            if src_eid in next_visiting:
                continue
            sub = self._acquire_one(src_eid, rem_equips, rem_items, next_visiting)
            if not sub.feasible:
                continue
            recast_step = {
                "action": "recast_reforge",
                "equip_id": target_eid,
                "equip_name": self.equip_name(target_eid),
                "from_equip_ids": [src_eid],
                "formula_ids": [fid],
                "gold_cost": 0,
                "refund": 0,
                "gold_lost": 0,
                "reason": f"0金币重铸（{self.equip_name(src_eid)} -> {self.equip_name(target_eid)}，配方 F{fid}，无折价损失）",
            }
            plan = _AcquirePlan(
                True,
                sub.gold_cost,
                sub.steps + [recast_step],
                sub.rem_equips,
                sub.rem_items,
            )
            if best_plan is None or (plan.gold_cost, len(plan.steps)) < (best_plan.gold_cost, len(best_plan.steps)):
                best_plan = plan

        if best_plan is None:
            return _AcquirePlan(False, 0, [], rem_equips, rem_items)
        return best_plan

    def plan_loadout_acquisition(
        self,
        target_eids: list[int],
        owned_equips: Counter[int],
        owned_items: Counter[int],
    ) -> _AcquirePlan:
        """Compute exact minimum-gold acquisition steps for an entire target loadout."""
        rem_eq = Counter(owned_equips)
        rem_it = Counter(owned_items)
        unowned_targets: list[int] = []

        # 1. Reserve directly owned target equips first (0 Gold, never accidentally consumed)
        for eid in target_eids:
            if rem_eq[eid] > 0:
                rem_eq[eid] -= 1
            else:
                unowned_targets.append(eid)

        # 2. Sort remaining targets: higher-tier items first so upgrade chains claim owned bases
        unowned_targets.sort(
            key=lambda x: (
                -int((self.equips.get(x) or {}).get("equipLevel", 0) or 0),
                -self.equip_price(x),
                x,
            )
        )

        steps: list[dict[str, Any]] = []
        total_cost = 0
        for eid in unowned_targets:
            sub = self._acquire_one(eid, rem_eq, rem_it, set())
            if not sub.feasible:
                return _AcquirePlan(False, 0, [], rem_eq, rem_it)
            rem_eq = sub.rem_equips
            rem_it = sub.rem_items
            steps.extend(sub.steps)
            total_cost += sub.gold_cost

        return _AcquirePlan(True, total_cost, steps, rem_eq, rem_it)


def _extract_campaign_enemies(
    level_dict: dict[str, Any],
    difficulty: int = 0,
) -> tuple[list[_EnemyProfile], bool, bool]:
    """Scan all rooms of a campaign: extract deduplicated hostile profiles, `凡庸之恶`, and allies flag."""
    map_has_mediocrity_evil = False
    has_allies = False
    grouped: dict[tuple[Any, ...], tuple[dict[str, Any], str, int]] = {}

    for room_id, room in (level_dict.get("rooms") or {}).items():
        for m in room.get("monsters") or ():
            skills = m.get("skills") or {}
            if isinstance(skills, Mapping):
                skill_names = set(skills.keys())
                skills_sig = tuple(sorted((str(k), str(v)) for k, v in skills.items()))
            else:
                skill_names = set(str(s) for s in skills)
                skills_sig = tuple(sorted(skill_names))

            if "凡庸之恶" in skill_names:
                map_has_mediocrity_evil = True

            if is_allied_unit(skills):
                has_allies = True
                continue

            if difficulty == 0 and m.get("hard_only"):
                continue

            hp = int(m.get("hp", 0) or 0)
            # Exclude invincible aura-carrier / story-gimmick dummies that are never killable
            if (
                "长河虚像" in skill_names
                or "命落终影" in skill_names
                or "不灭之躯" in skill_names
                or (hp <= 1 and "凡庸之恶" in skill_names)
            ):
                continue

            key = (
                int(m.get("enemy_id", 0) or 0),
                hp,
                int(m.get("atk", 0) or 0),
                int(m.get("def", 0) or 0),
                int(m.get("spd", 0) or 0),
                str(m.get("phys_res", 0)),
                str(m.get("mag_res", 0)),
                skills_sig,
            )
            if key in grouped:
                sample, rid, cnt = grouped[key]
                grouped[key] = (sample, rid, cnt + 1)
            else:
                grouped[key] = (m, str(room_id), 1)

    profiles: list[_EnemyProfile] = []
    for sample, rid, cnt in grouped.values():
        enemy_dict, _, _ = _monster_to_enemy_dict(sample)
        phys_res = _parse_percent_ratio(sample.get("phys_res", 0.0), 0.0)
        mag_res = _parse_percent_ratio(sample.get("mag_res", 0.0), 0.0)
        profiles.append(
            _EnemyProfile(
                monster=sample,
                room_id=rid,
                count=cnt,
                hp=int(enemy_dict["hp"]),
                enemy_dict=enemy_dict,
                phys_res=phys_res,
                mag_res=mag_res,
            )
        )
    profiles.sort(key=lambda p: (p.hp, int(p.monster.get("atk", 0) or 0), -p.count))
    return profiles, map_has_mediocrity_evil, has_allies


def _talent_points_spent_in_branch(
    talents: Mapping[int, int],
    branch_key: tuple[int, int],
    talents_codex: Mapping[str, Any],
) -> int:
    total = 0
    for tid, lv in talents.items():
        if lv <= 0 or tid == 1:
            continue
        entry = talents_codex.get(str(tid))
        if not isinstance(entry, Mapping):
            continue
        if (int(entry.get("talentFatherTree", 0)), int(entry.get("talentSonTree", 0))) != branch_key:
            continue
        tier = int(entry.get("talentLevel", 1))
        total += tier if lv == 1 else (3 * tier)
    return total


def _talent_conflict_ids(tid: int, talents_codex: Mapping[str, Any]) -> set[int]:
    conflicts: set[int] = set()
    entry = talents_codex.get(str(tid))
    if isinstance(entry, Mapping):
        raw_c = entry.get("talentConflict") or ()
        for item in raw_c:
            if isinstance(item, (list, tuple, set)):
                for sub in item:
                    conflicts.add(int(sub))
            elif isinstance(item, int):
                conflicts.add(int(item))
    # Enforce global mutual exclusion across all 6 Awakening talents
    if tid in AWAKENING_TALENT_IDS:
        conflicts.update(AWAKENING_TALENT_IDS - {tid})
    return conflicts


def _can_upgrade_talent(
    tid: int,
    talents: Mapping[int, int],
    remaining_tp: int,
    talents_codex: Mapping[str, Any],
) -> tuple[bool, int]:
    """Return `(is_legal, point_cost)` for upgrading talent `tid` by 1 level."""
    if tid <= 1:
        return False, 0
    entry = talents_codex.get(str(tid))
    if not isinstance(entry, Mapping):
        return False, 0
    cur_lv = int(talents.get(tid, 0))
    if cur_lv >= 2:
        return False, 0
    tier = int(entry.get("talentLevel", 1))
    cost = tier if cur_lv == 0 else (2 * tier)
    if cost > remaining_tp:
        return False, cost

    branch_key = (int(entry.get("talentFatherTree", 0)), int(entry.get("talentSonTree", 0)))
    if branch_key == (0, 0):
        return False, cost

    req_pts = int(entry.get("talentTree", 0))
    branch_pts = _talent_points_spent_in_branch(talents, branch_key, talents_codex)
    if branch_pts < req_pts:
        return False, cost

    # Tier 6 & Tier 7 require that branch's Tier-5 Awakening at 精通 (>= 2)
    if tier >= 6:
        binfo = _BRANCH_INFO.get(branch_key)
        if binfo is None or int(talents.get(binfo["awakening_id"], 0)) < 2:
            return False, cost

    # Check declared talentConflict AND global Awakening mutual exclusion
    for cid in _talent_conflict_ids(tid, talents_codex):
        if int(talents.get(cid, 0)) > 0:
            return False, cost

    return True, cost


def _apply_story_passive_modifiers(
    hero: HeroEffectiveStats,
    talents: Mapping[int, int],
    equip_slots: Mapping[str, Optional[str]],
    equips_codex: Mapping[str, Any],
    active_branch: Optional[tuple[int, int]],
    has_allies: bool,
) -> HeroEffectiveStats:
    """Apply verified Story passive talent & `【血族】` equip synergy bonuses onto HeroEffectiveStats."""
    atk_pct = float(hero.equip_pct.get("atk_pct", 0.0))
    def_pct = float(hero.equip_pct.get("def_pct", 0.0))
    mdef_pct = float(hero.equip_pct.get("mdef_pct", 0.0))
    spd_pct = float(hero.equip_pct.get("spd_pct", 0.0))
    max_hp_pct = float(hero.equip_pct.get("max_hp_pct", 0.0))

    d_atk_pct = 0.0
    d_def_pct = 0.0
    d_mdef_pct = 0.0
    d_spd_pct = 0.0
    d_max_hp_pct = 0.0
    d_max_mp = 0
    d_phys_res = 0.0
    d_mag_res = 0.0
    d_phys_dmg = 0.0
    d_mag_dmg = 0.0
    d_shield_eff = 0.0
    d_lifesteal = 0.0
    d_hp_get = 0.0
    d_phys_pen = 0.0
    d_mag_pen = 0.0
    d_def_ignore = 0.0
    d_atk_mag = 0.0
    d_reflect = 0.0
    d_skill_dmg = 0.0
    d_skill_heal = 0.0

    weiya_active = "威压" in hero.active_branches

    # 1. Passive talents from _PASSIVE_TALENT_MODS (respecting 【威压】 state gating)
    for tid, lv in talents.items():
        if lv <= 0:
            continue
        if tid == 48 and has_allies:
            continue
        if tid == 49 and lv >= 2 and has_allies:
            d_atk_pct += 0.06
            d_def_pct += 0.06
            continue
        spec = _PASSIVE_TALENT_MODS.get(tid)
        if spec is None:
            continue
        if tid == 5 and not weiya_active:
            continue
        if tid == 3 and lv >= 2 and not weiya_active:
            mods = spec[0]
        elif tid == 7 and lv >= 2 and not weiya_active:
            mods = spec[0]
        elif tid == 13 and lv >= 2 and not weiya_active:
            mods = {"def_pct": 0.10, "max_mp": 4}
        else:
            mods = spec[0] if lv == 1 else spec[1]
        d_atk_pct += mods.get("atk_pct", 0.0)
        d_def_pct += mods.get("def_pct", 0.0)
        d_mdef_pct += mods.get("mdef_pct", 0.0)
        d_spd_pct += mods.get("spd_pct", 0.0)
        d_max_hp_pct += mods.get("max_hp_pct", 0.0)
        d_max_mp += int(mods.get("max_mp", 0))
        d_phys_res += mods.get("phys_res", 0.0)
        d_mag_res += mods.get("mag_res", 0.0)
        d_phys_dmg += mods.get("phys_dmg_pct", 0.0)
        d_mag_dmg += mods.get("mag_dmg_pct", 0.0)
        d_shield_eff += mods.get("shield_effect_pct", 0.0)
        d_lifesteal += mods.get("lifesteal", 0.0)
        d_hp_get += mods.get("hp_get_pct", 0.0)
        d_phys_pen += mods.get("phys_pen", 0.0)
        d_mag_pen += mods.get("mag_pen", 0.0)
        d_atk_mag += mods.get("atk_mag_bonus_ratio", 0.0)
        d_reflect += mods.get("reflect_def_true_ratio", 0.0)
        d_skill_dmg += mods.get("skill_dmg_pct", 0.0)
        d_skill_heal += mods.get("skill_heal_pct", 0.0)

    # 2. Tier-5 Awakening universal stat package (`掌握`: +6 MaxMP, +25% MaxHP; `精通` w/ matching weapon: +5% ATK/DEF/MDEF, +10% SPD, +15% dmg)
    weapon_id_str = equip_slots.get("weapon")
    weapon_entry = equips_codex.get(str(weapon_id_str)) if weapon_id_str else None
    weapon_labels = set(weapon_entry.get("equipLabel") or ()) if isinstance(weapon_entry, Mapping) else set()
    for aw_id in AWAKENING_TALENT_IDS:
        lv = int(talents.get(aw_id, 0))
        if lv >= 1:
            d_max_mp += 6
            d_max_hp_pct += 0.25
        if lv >= 2:
            bkey = _AWAKENING_TO_BRANCH[aw_id]
            if _BRANCH_INFO[bkey]["weapon_label"] in weapon_labels:
                d_atk_pct += 0.05
                d_def_pct += 0.05
                d_mdef_pct += 0.05
                d_spd_pct += 0.10
                d_phys_dmg += 0.15
                d_mag_dmg += 0.15

    equipped_ids = [int(v) for v in equip_slots.values() if v not in (None, "", "0")]
    eq_set = set(equipped_ids)

    # 2b. Codex-verified 【威压】 state-gated weapon/accessory passives
    if weiya_active:
        if 8 in eq_set:  # 夜焰: 威压状态无视5%防御
            d_def_ignore += 0.05
        if 9 in eq_set:  # 赤红怒号: 威压状态无视6%防御
            d_def_ignore += 0.06
        if 100 in eq_set:  # 红血魔药: 威压状态最高+16.5% ATK
            d_atk_pct += 0.165
        if 172 in eq_set:  # 逆王恶血: 威压状态最高+27% ATK
            d_atk_pct += 0.27

    # 3. `【血族】` (`label=9`) activation synergy via branch Tier-3 activator at 精通 (>= 2)
    blood_active = False
    if active_branch is not None and active_branch in _BRANCH_INFO:
        btid = _BRANCH_INFO[active_branch]["blood_talent"]
        if int(talents.get(btid, 0)) >= 2:
            if active_branch != (1, 1) or weiya_active:
                blood_active = True
    if not blood_active:
        for bkey_i, binfo in _BRANCH_INFO.items():
            if int(talents.get(binfo["blood_talent"], 0)) >= 2:
                if bkey_i == (1, 1) and not weiya_active:
                    continue
                if binfo["weapon_label"] in weapon_labels or not weapon_labels:
                    blood_active = True
                    break

    if blood_active:
        blood_count = 0
        for eid in equipped_ids:
            e = equips_codex.get(str(eid))
            if isinstance(e, Mapping) and 9 in (e.get("equipLabel") or ()):
                blood_count += 1
        # Codex-verified 【血族】 conditional passives
        if 9 in eq_set:  # 赤红怒号: 激活【血族】：获得12％攻击吸血
            d_lifesteal += 0.12
        if 10 in eq_set and weiya_active:  # 血色新月: 激活【血族】且【威压】：攻击力+20％，获得15％攻击吸血
            d_atk_pct += 0.20
            d_lifesteal += 0.15
        if 106 in eq_set:  # 恶念护符: +25% ATK, +15% DEF
            d_atk_pct += 0.25
            d_def_pct += 0.15
        if 98 in eq_set:  # 红月密卷: +1.2% * level ATK (max 18%)
            d_atk_pct += min(0.18, 0.012 * hero.level)
        if 121 in eq_set:  # 血之契约: +10% lifesteal per 【血族】 equip
            d_lifesteal += 0.05 * blood_count
        if 81 in eq_set:  # 吸血鬼乳牙
            d_lifesteal += 0.06
        if 97 in eq_set:  # 真红之核
            d_phys_dmg += 0.10
        if 122 in eq_set:  # 秘血之核
            d_phys_dmg += 0.15
        if 116 in eq_set:  # 深渊曼德拉
            d_phys_res += 0.08
            d_mag_res += 0.08
        if 164 in eq_set:  # 鲜血石板
            d_atk_pct += 0.12
        if 166 in eq_set:  # 真红坠饰
            d_phys_dmg += 0.12
        if 135 in eq_set:  # 恶浊纹章
            d_phys_dmg += 0.12
        if 165 in eq_set:  # 幻惑之眼
            d_atk_pct += 0.10
            d_spd_pct += 0.10
        if 170 in eq_set:  # 星之符文
            d_mag_dmg += 0.15
        if 93 in eq_set:  # 血夜短刃
            d_atk_mag += 0.08
        if 87 in eq_set:  # 嗜能护盾
            d_shield_eff += 0.20
        if 120 in eq_set:  # 无光之盾
            d_shield_eff += 0.35
            d_mdef_pct += 0.15
        # Branch weapon 【血族】 scaling bonus for Tier-3/4/5 blood weapons (excluding explicitly modeled weapon 10)
        if weapon_id_str and int(weapon_id_str) in eq_set and int(weapon_id_str) != 10 and 9 in weapon_labels:
            w_lv = int((weapon_entry or {}).get("equipLevel", 2) or 2)
            if w_lv >= 3:
                d_phys_dmg += 0.05 * (w_lv - 2)
                d_mag_dmg += 0.05 * (w_lv - 2)

    if (
        d_atk_pct == 0.0
        and d_def_pct == 0.0
        and d_mdef_pct == 0.0
        and d_spd_pct == 0.0
        and d_max_hp_pct == 0.0
        and d_max_mp == 0
        and d_phys_res == 0.0
        and d_mag_res == 0.0
        and d_phys_dmg == 0.0
        and d_mag_dmg == 0.0
        and d_shield_eff == 0.0
        and d_lifesteal == 0.0
        and d_hp_get == 0.0
        and d_phys_pen == 0.0
        and d_mag_pen == 0.0
        and d_def_ignore == 0.0
        and d_atk_mag == 0.0
        and d_reflect == 0.0
        and d_skill_dmg == 0.0
        and d_skill_heal == 0.0
    ):
        return hero

    new_atk_pct = atk_pct + d_atk_pct
    new_def_pct = def_pct + d_def_pct
    new_mdef_pct = mdef_pct + d_mdef_pct
    new_spd_pct = spd_pct + d_spd_pct
    new_max_hp_pct = max_hp_pct + d_max_hp_pct

    eff_atk = max(0, int(math.floor((hero.base_atk + hero.equip_bonus["atk"]) * max(0.05, 1.0 + new_atk_pct) + 1e-9)))
    eff_def = max(0, int(math.floor((hero.base_def + hero.equip_bonus["def"]) * max(0.05, 1.0 + new_def_pct) + 1e-9)))
    eff_mdef = max(0, int(math.floor((hero.base_mdef + hero.equip_bonus["mdef"]) * max(0.05, 1.0 + new_mdef_pct) + 1e-9)))
    eff_spd = max(1, int(math.floor((hero.base_spd + hero.equip_bonus["spd"]) * max(0.05, 1.0 + new_spd_pct) + 1e-9)))
    new_max_hp = (
        max(1, int(math.floor((hero.base_max_hp + hero.equip_bonus["max_hp"]) * max(0.05, 1.0 + new_max_hp_pct) + 1e-9)))
        if hero.base_max_hp > 0
        else hero.max_hp
    )
    hp_delta = max(0, new_max_hp - hero.max_hp)
    new_hp = hero.hp + hp_delta

    return replace(
        hero,
        hp=new_hp,
        max_hp=new_max_hp,
        max_mp=hero.max_mp + d_max_mp,
        atk=eff_atk,
        defense=eff_def,
        mdef=eff_mdef,
        spd=eff_spd,
        phys_res=min(0.95, hero.phys_res + d_phys_res),
        mag_res=min(0.95, hero.mag_res + d_mag_res),
        phys_dmg_mult=max(0.1, hero.phys_dmg_mult + d_phys_dmg),
        mag_dmg_mult=max(0.1, hero.mag_dmg_mult + d_mag_dmg),
        shield_effect_mult=max(0.1, hero.shield_effect_mult + d_shield_eff),
        lifesteal=max(0.0, hero.lifesteal + d_lifesteal),
        hp_get_mult=max(0.1, hero.hp_get_mult + d_hp_get),
        phys_pen=max(0.0, hero.phys_pen + d_phys_pen),
        mag_pen=max(0.0, hero.mag_pen + d_mag_pen),
        def_ignore_ratio=max(0.0, min(1.0, hero.def_ignore_ratio + d_def_ignore)),
        atk_mag_bonus_ratio=max(0.0, hero.atk_mag_bonus_ratio + d_atk_mag),
        reflect_def_true_ratio=hero.reflect_def_true_ratio + d_reflect,
        skill_dmg_mult=max(0.1, hero.skill_dmg_mult + d_skill_dmg),
        skill_heal_mult=max(0.1, hero.skill_heal_mult + d_skill_heal),
        equip_pct={
            "atk_pct": new_atk_pct,
            "def_pct": new_def_pct,
            "mdef_pct": new_mdef_pct,
            "spd_pct": new_spd_pct,
            "max_hp_pct": new_max_hp_pct,
        },
    )


def _apply_food_buffs_to_hero(hero: HeroEffectiveStats, food_ids: Iterable[int]) -> tuple[HeroEffectiveStats, int]:
    """Apply selected pre-campaign food buffs onto `HeroEffectiveStats`; returns `(hero, upfront_hp_cost)`."""
    atk_flat = 0
    def_flat = 0
    mdef_flat = 0
    spd_flat = 0
    max_mp_flat = 0
    atk_pct = 0.0
    def_pct = 0.0
    mdef_pct = 0.0
    spd_pct = 0.0
    max_hp_pct = 0.0
    phys_dmg = 0.0
    mag_dmg = 0.0
    phys_res = 0.0
    mag_res = 0.0
    shield_eff = 0.0
    hp_get = 0.0
    preemptive = 0
    start_hp_loss_pct = 0.0

    for fid in food_ids:
        spec = _FOOD_BUFF_SPECS.get(fid)
        if spec is None:
            continue
        atk_flat += int(spec.get("atk_flat", 0))
        def_flat += int(spec.get("def_flat", 0))
        mdef_flat += int(spec.get("mdef_flat", 0))
        spd_flat += int(spec.get("spd_flat", 0))
        max_mp_flat += int(spec.get("max_mp_flat", 0))
        atk_pct += float(spec.get("atk_pct", 0.0))
        def_pct += float(spec.get("def_pct", 0.0))
        mdef_pct += float(spec.get("mdef_pct", 0.0))
        spd_pct += float(spec.get("spd_pct", 0.0))
        max_hp_pct += float(spec.get("max_hp_pct", 0.0))
        phys_dmg += float(spec.get("phys_dmg_pct", 0.0))
        mag_dmg += float(spec.get("mag_dmg_pct", 0.0))
        phys_res += float(spec.get("phys_res", 0.0))
        mag_res += float(spec.get("mag_res", 0.0))
        shield_eff += float(spec.get("shield_effect_pct", 0.0))
        hp_get += float(spec.get("hp_get_pct", 0.0))
        preemptive += int(spec.get("preemptive_hits", 0))
        start_hp_loss_pct = max(start_hp_loss_pct, float(spec.get("start_hp_loss_pct", 0.0)))

    new_atk = max(0, int(math.floor((hero.atk + atk_flat) * max(0.05, 1.0 + atk_pct) + 1e-9)))
    new_def = max(0, int(math.floor((hero.defense + def_flat) * max(0.05, 1.0 + def_pct) + 1e-9)))
    new_mdef = max(0, int(math.floor((hero.mdef + mdef_flat) * max(0.05, 1.0 + mdef_pct) + 1e-9)))
    new_spd = max(1, int(math.floor((hero.spd + spd_flat) * max(0.05, 1.0 + spd_pct) + 1e-9)))
    new_max_hp = max(1, int(math.floor(hero.max_hp * max(0.05, 1.0 + max_hp_pct) + 1e-9))) if hero.max_hp > 0 else hero.max_hp
    hp_delta = max(0, new_max_hp - hero.max_hp)
    upfront_hp_cost = int(math.floor(new_max_hp * start_hp_loss_pct)) if start_hp_loss_pct > 0 else 0
    new_hp = max(1, hero.hp + hp_delta - upfront_hp_cost)

    updated = replace(
        hero,
        hp=new_hp,
        max_hp=new_max_hp,
        max_mp=hero.max_mp + max_mp_flat,
        atk=new_atk,
        defense=new_def,
        mdef=new_mdef,
        spd=new_spd,
        phys_res=min(0.95, hero.phys_res + phys_res),
        mag_res=min(0.95, hero.mag_res + mag_res),
        phys_dmg_mult=max(0.1, hero.phys_dmg_mult + phys_dmg),
        mag_dmg_mult=max(0.1, hero.mag_dmg_mult + mag_dmg),
        shield_effect_mult=max(0.1, hero.shield_effect_mult + shield_eff),
        hp_get_mult=max(0.1, hero.hp_get_mult + hp_get),
        preemptive_hits=hero.preemptive_hits + preemptive,
    )
    return updated, upfront_hp_cost


def _apply_foods_with_branch_check(
    hero_pre_food: HeroEffectiveStats,
    food_ids: Iterable[int],
    *,
    hero_pre_food_no_weiya: Optional[HeroEffectiveStats] = None,
) -> tuple[HeroEffectiveStats, int]:
    """Apply `food_ids` in a single batch; suppress `【威压】` when `71 黑龙断魂散` breaks the HP threshold."""
    fids = list(food_ids)
    if not fids:
        return hero_pre_food, 0
    cand_h, upfront = _apply_food_buffs_to_hero(hero_pre_food, fids)
    if (
        hero_pre_food_no_weiya is not None
        and "威压" in hero_pre_food.active_branches
        and cand_h.max_hp > 0
        and upfront > 0
        and cand_h.hp <= int(math.ceil(cand_h.max_hp * hero_pre_food.weiya_hp_threshold))
    ):
        cand_h, upfront = _apply_food_buffs_to_hero(hero_pre_food_no_weiya, fids)
    return cand_h, upfront


class _CampaignCombatEvaluator:
    """Fast memoized combat evaluator over deduplicated hostile campaign enemy profiles."""

    def __init__(self, profiles: list[_EnemyProfile], map_has_mediocrity_evil: bool) -> None:
        self.profiles = profiles
        self.map_has_mediocrity_evil = map_has_mediocrity_evil
        # Cache battle losses purely by combat stats (independent of hero.hp / hero.max_hp)
        self._loss_cache: dict[tuple[Any, ...], tuple[int, int, tuple[Optional[int], ...]]] = {}

    def _combat_key(self, hero: HeroEffectiveStats) -> tuple[Any, ...]:
        return (
            hero.atk,
            hero.defense,
            hero.mdef,
            hero.spd,
            round(hero.phys_res, 4),
            round(hero.mag_res, 4),
            round(hero.phys_dmg_mult, 4),
            round(hero.mag_dmg_mult, 4),
            round(hero.shield_effect_mult, 4),
            round(hero.lifesteal, 4),
            hero.preemptive_hits,
            hero.immune_normal_hits,
            round(hero.reflect_def_true_ratio, 4),
            round(hero.atk_mag_bonus_ratio, 4),
            round(hero.extra_attack_dmg_mult, 4),
            round(hero.phys_pen, 4),
            round(hero.mag_pen, 4),
            round(hero.def_ignore_ratio, 4),
            round(hero.enemy_atk_debuff_ratio, 4),
            hero.poison_stacks,
            hero.has_mastered_awakening,
        )

    def evaluate(self, hero: HeroEffectiveStats, *, upfront_hp_cost: int = 0) -> _CombatScore:
        key = self._combat_key(hero)
        cached = self._loss_cache.get(key)
        if cached is None:
            enemy_atk_mult = max(0.1, 1.0 - hero.enemy_atk_debuff_ratio)
            losses_list: list[Optional[int]] = []
            for prof in self.profiles:
                loss = simulate_universal_battle(
                    hero_atk=hero.atk,
                    hero_def=hero.defense,
                    hero_shield=hero.mdef,
                    hero_speed=hero.spd,
                    enemy=prof.enemy_dict,
                    enemy_hp=prof.hp,
                    enemy_max_hp=prof.hp,
                    enemy_phys_res=prof.phys_res,
                    enemy_mag_res=prof.mag_res,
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
                    hero_has_mastered_awakening=hero.has_mastered_awakening,
                    enemy_atk_mult=enemy_atk_mult,
                    map_has_mediocrity_evil=self.map_has_mediocrity_evil,
                    max_turns=250,
                )
                losses_list.append(loss)
            cached = (0, 0, tuple(losses_list))
            self._loss_cache[key] = cached

        _, _, raw_losses = cached
        hero_hp = max(1, hero.hp)
        winnable = 0
        survivable = 0
        direct_loss = 0
        for prof, loss in zip(self.profiles, raw_losses):
            if loss is not None:
                winnable += prof.count
                direct_loss += prof.count * max(0, loss)
                if loss < hero_hp:
                    survivable += prof.count

        # Secondary combat strength metric used ONLY when all encounters are currently unwinnable (winnable == 0)
        combat_power = int(
            hero.atk * hero.phys_dmg_mult * 10
            + hero.defense * (1.0 + hero.phys_res) * 10
            + hero.mdef * hero.shield_effect_mult * 3
            + hero.spd * 6
            + hero.max_hp * 0.05
            + hero.preemptive_hits * 200
            + hero.immune_normal_hits * 200
        )

        return _CombatScore(
            winnable_count=winnable,
            survivable_count=survivable,
            total_loss=direct_loss + upfront_hp_cost,
            losses=raw_losses,
            max_hp=hero.max_hp,
            combat_power=combat_power,
        )

    def compare_hp_saved(self, baseline: _CombatScore, cand: _CombatScore) -> int:
        """Compute genuine HP saved of `cand` over `baseline` across all hostile monsters."""
        saved = 0
        ref_death_hp = max(1000, baseline.max_hp)
        for prof, b_loss, c_loss in zip(self.profiles, baseline.losses, cand.losses):
            if b_loss is not None and c_loss is not None:
                saved += prof.count * (b_loss - c_loss)
            elif b_loss is None and c_loss is not None:
                saved += prof.count * max(100, ref_death_hp - min(ref_death_hp, c_loss))
            elif b_loss is not None and c_loss is None:
                saved -= prof.count * max(100, ref_death_hp)
        b_direct = sum(p.count * max(0, l) for p, l in zip(self.profiles, baseline.losses) if l is not None)
        c_direct = sum(p.count * max(0, l) for p, l in zip(self.profiles, cand.losses) if l is not None)
        upfront_diff = (cand.total_loss - c_direct) - (baseline.total_loss - b_direct)
        saved -= upfront_diff
        return int(saved)

    def rank_key(self, score: _CombatScore, baseline: _CombatScore) -> tuple[int, int, int, int, int]:
        """Higher is better: maximize winnable enemies, minimize real battle loss, then HP saved, survivable, fallback."""
        fallback = score.combat_power if (score.winnable_count == 0 and len(self.profiles) > 0) else score.max_hp
        return (
            score.winnable_count,
            -score.total_loss,
            self.compare_hp_saved(baseline, score),
            score.survivable_count,
            fallback,
        )


def _plan_talents(
    base_talents: Mapping[int, int],
    available_tp: int,
    talents_codex: Mapping[str, Any],
    *,
    preferred_branch: tuple[int, int],
    map_has_mediocrity_evil: bool,
    has_blood_equips: bool,
    has_allies: bool,
) -> tuple[dict[int, int], list[dict[str, Any]], list[str]]:
    """Allocate `available_tp` legally across `codex/talents.json` respecting all rules."""
    cur_talents: dict[int, int] = dict(base_talents)
    rem_tp = int(available_tp)
    warnings: list[str] = []
    alloc_order: list[int] = []
    alloc_from: dict[int, int] = {}
    alloc_to: dict[int, int] = {}
    alloc_cost: dict[int, int] = {}
    alloc_reason: dict[int, str] = {}

    def _branch_label(bkey: tuple[int, int]) -> str:
        if bkey == _GENERAL_TREE:
            return "通用"
        return _BRANCH_INFO.get(bkey, {}).get("name", f"{bkey[0]}-{bkey[1]}")

    def _apply_step(tid: int, reason: str) -> bool:
        nonlocal rem_tp
        ok, cost = _can_upgrade_talent(tid, cur_talents, rem_tp, talents_codex)
        if not ok:
            return False
        prev = int(cur_talents.get(tid, 0))
        cur_talents[tid] = prev + 1
        rem_tp -= cost
        if tid not in alloc_from:
            alloc_order.append(tid)
            alloc_from[tid] = prev
            alloc_cost[tid] = 0
            alloc_reason[tid] = reason
        alloc_to[tid] = prev + 1
        alloc_cost[tid] += cost
        if "觉醒" in reason or "血族" in reason:
            alloc_reason[tid] = reason
        return True

    def _branch_talents_by_tier(bkey: tuple[int, int]) -> dict[int, list[int]]:
        by_tier: dict[int, list[int]] = {}
        for k, entry in talents_codex.items():
            tid = int(k)
            if tid <= 1 or not isinstance(entry, Mapping):
                continue
            if (int(entry.get("talentFatherTree", 0)), int(entry.get("talentSonTree", 0))) == bkey:
                tier = int(entry.get("talentLevel", 1))
                by_tier.setdefault(tier, []).append(tid)
        for t in by_tier:
            by_tier[t].sort()
        return by_tier

    existing_awakening = next((tid for tid in sorted(AWAKENING_TALENT_IDS) if int(cur_talents.get(tid, 0)) > 0), None)
    already_mastered_awakening = any(int(cur_talents.get(tid, 0)) >= 2 for tid in AWAKENING_TALENT_IDS)

    def _exact_plan_awakening_mastery(bkey: tuple[int, int]) -> Optional[tuple[int, list[tuple[int, int]]]]:
        """Exact per-branch minimum-TP DP to reach Awakening `精通` (`>= 2`), respecting all `talentTree` thresholds."""
        aw_id = _BRANCH_INFO[bkey]["awakening_id"]
        if existing_awakening is not None and existing_awakening != aw_id:
            return None
        aw_entry = talents_codex.get(str(aw_id))
        if not isinstance(aw_entry, Mapping):
            return None
        for cid in _talent_conflict_ids(aw_id, talents_codex):
            if int(cur_talents.get(cid, 0)) > 0:
                return None

        cur_aw_lv = int(cur_talents.get(aw_id, 0))
        if cur_aw_lv >= 2:
            return (0, [])

        aw_tier = int(aw_entry.get("talentLevel", 5))
        aw_req = int(aw_entry.get("talentTree", 42))
        aw_cost = (aw_tier if cur_aw_lv == 0 else 0) + (2 * aw_tier)

        cur_bpts = _talent_points_spent_in_branch(cur_talents, bkey, talents_codex)
        if cur_bpts >= aw_req:
            return (aw_cost, [])

        blood_tid = _BRANCH_INFO[bkey]["blood_talent"]
        t14_talents: list[tuple[int, int, int, int]] = []
        for k, entry in talents_codex.items():
            tid = int(k)
            if tid <= 1 or not isinstance(entry, Mapping):
                continue
            if (int(entry.get("talentFatherTree", 0)), int(entry.get("talentSonTree", 0))) != bkey:
                continue
            tier = int(entry.get("talentLevel", 1))
            if tier > 4:
                continue
            cur_lv = int(cur_talents.get(tid, 0))
            if cur_lv >= 2:
                continue
            if any(int(cur_talents.get(cid, 0)) > 0 for cid in _talent_conflict_ids(tid, talents_codex)):
                continue
            req_pts = int(entry.get("talentTree", 0))
            t14_talents.append((req_pts, tier, tid, cur_lv))

        # Processing in non-decreasing `req_pts` order guarantees every DP path is legally executable in sequence
        t14_talents.sort(key=lambda x: (x[0], x[1], x[2]))
        dp: dict[int, tuple[tuple[int, int, int], list[tuple[int, int]]]] = {cur_bpts: ((0, 0, 0), [])}
        for req_pts, tier, tid, cur_lv in t14_talents:
            upgrades = ((1, tier), (2, 3 * tier)) if cur_lv == 0 else ((1, 2 * tier),)
            new_dp = dict(dp)
            for bpts, (pref, seq) in dp.items():
                if bpts < req_pts or bpts >= aw_req:
                    continue
                for add_lvs, delta_pts in upgrades:
                    nb = bpts + delta_pts
                    pref_blood = 1 if (tid == blood_tid and cur_lv + add_lvs >= 2) else 0
                    pref_passive = add_lvs if (tid in _PASSIVE_TALENT_MODS) else 0
                    new_pref = (pref[0] + pref_blood, pref[1] + pref_passive, pref[2] - add_lvs)
                    prev_entry = new_dp.get(nb)
                    if prev_entry is None or new_pref > prev_entry[0]:
                        new_dp[nb] = (new_pref, seq + [(tid, add_lvs)])
            dp = new_dp

        reachable_bpts = [b for b in dp if b >= aw_req]
        if not reachable_bpts:
            return None
        best_bpts = min(reachable_bpts)
        t14_cost = best_bpts - cur_bpts
        return (t14_cost + aw_cost, dp[best_bpts][1])

    target_branch = preferred_branch if preferred_branch in _BRANCH_INFO else (1, 1)
    if existing_awakening is not None:
        target_branch = _AWAKENING_TO_BRANCH[existing_awakening]

    def _invest_branch_to_awakening_mastery(bkey: tuple[int, int], reason_tag: str) -> bool:
        plan_aw = _exact_plan_awakening_mastery(bkey)
        if plan_aw is None:
            return False
        total_cost, t14_steps = plan_aw
        if total_cost > rem_tp:
            return False
        aw_id = _BRANCH_INFO[bkey]["awakening_id"]
        blood_tid = _BRANCH_INFO[bkey]["blood_talent"]
        for tid, add_lvs in t14_steps:
            r = (
                f"{reason_tag}前置并激活【血族】装备"
                if tid == blood_tid
                else f"{reason_tag}同分支前置凑满42点解锁阶级5觉醒"
            )
            for _ in range(add_lvs):
                if not _apply_step(tid, r):
                    return False
        while int(cur_talents.get(aw_id, 0)) < 2:
            if not _apply_step(aw_id, f"{reason_tag}：精通阶级5【觉醒】天赋"):
                return False
        return True

    # Phase 1: `凡庸之恶` Awakening `精通` enforcement (exact minimum-cost DP)
    if map_has_mediocrity_evil and not already_mastered_awakening:
        plan_pref = _exact_plan_awakening_mastery(target_branch)
        chosen_aw_branch: Optional[tuple[int, int]] = None
        if plan_pref is not None and plan_pref[0] <= rem_tp:
            chosen_aw_branch = target_branch
        else:
            reachable: list[tuple[int, tuple[int, int]]] = []
            for bkey in _BRANCH_INFO:
                p_aw = _exact_plan_awakening_mastery(bkey)
                if p_aw is not None and p_aw[0] <= rem_tp:
                    reachable.append((p_aw[0], bkey))
            if reachable:
                reachable.sort()
                chosen_aw_branch = reachable[0][1]
                target_branch = chosen_aw_branch

        if chosen_aw_branch is not None:
            _invest_branch_to_awakening_mastery(chosen_aw_branch, "应对【凡庸之恶】")

        # Unconditionally verify Awakening `精通` was achieved; otherwise emit explicit `凡庸之恶` warning
        has_mastered = any(int(cur_talents.get(tid, 0)) >= 2 for tid in AWAKENING_TALENT_IDS)
        if not has_mastered:
            min_needed = min(
                (p[0] for bkey in _BRANCH_INFO if (p := _exact_plan_awakening_mastery(bkey)) is not None),
                default=57,
            )
            warnings.append(
                f"目标地图存在【凡庸之恶】（未精通任意阶级5觉醒天赋则全场敌人不可击败）："
                f"当前可用天赋点 {available_tp} 点，至少需要 {min_needed} 点才能达成觉醒【精通】（需先在同分支投入满42点+觉醒精通）。"
            )

    # Phase 2: Awakening mastery takes priority over Tier-3 【血族】 activator when affordable
    # (Tier-5 legendary weapons all carry 【血族】 label 9 AND require mastering Awakening;
    # `_exact_plan_awakening_mastery` already prefers `blood_tid` inside its 42-pt prerequisite DP.)
    if not any(int(cur_talents.get(tid, 0)) >= 2 for tid in AWAKENING_TALENT_IDS):
        plan_aw = _exact_plan_awakening_mastery(target_branch)
        if plan_aw is not None and plan_aw[0] <= rem_tp:
            _invest_branch_to_awakening_mastery(target_branch, "高收益觉醒爆发")

    # Phase 3: 【血族】 Tier-3 activator (after Awakening mastery or when Awakening is unaffordable)
    blood_tid = _BRANCH_INFO[target_branch]["blood_talent"]
    if has_blood_equips and int(cur_talents.get(blood_tid, 0)) < 2:
        by_tier = _branch_talents_by_tier(target_branch)
        cur_bpts = _talent_points_spent_in_branch(cur_talents, target_branch, talents_codex)
        blood_cur = int(cur_talents.get(blood_tid, 0))
        blood_cost = (9 if blood_cur == 0 else 6)
        need_for_blood = max(0, 5 - cur_bpts) + blood_cost
        if rem_tp >= need_for_blood:
            while _talent_points_spent_in_branch(cur_talents, target_branch, talents_codex) < 5:
                cands_b = []
                for tier in (1, 2):
                    for tid in by_tier.get(tier, ()):
                        ok, _ = _can_upgrade_talent(tid, cur_talents, rem_tp, talents_codex)
                        if ok:
                            cands_b.append(((0 if tid in _PASSIVE_TALENT_MODS else 1, tier, tid), tid))
                if not cands_b:
                    break
                cands_b.sort()
                if not _apply_step(cands_b[0][1], "解锁阶级3【血族】激活天赋前置"):
                    break
            while int(cur_talents.get(blood_tid, 0)) < 2:
                if not _apply_step(blood_tid, "精通阶级3天赋以激活所有【血族】装备效果"):
                    break

    # Phase 4: Spend remaining talent points on highest combat value legal talents
    def _talent_utility_score(tid: int, cur_lv: int) -> float:
        entry = talents_codex[str(tid)]
        bkey = (int(entry.get("talentFatherTree", 0)), int(entry.get("talentSonTree", 0)))
        tier = int(entry.get("talentLevel", 1))
        cost = tier if cur_lv == 0 else (2 * tier)
        score = 0.0
        if tid in AWAKENING_TALENT_IDS:
            score += 45.0 if cur_lv == 1 else 25.0
        if tid == _BRANCH_INFO.get(target_branch, {}).get("blood_talent") and has_blood_equips:
            score += 40.0
        if tid in _PASSIVE_TALENT_MODS:
            mods = _PASSIVE_TALENT_MODS[tid][0] if cur_lv == 0 else _PASSIVE_TALENT_MODS[tid][1]
            prev = {} if cur_lv == 0 else _PASSIVE_TALENT_MODS[tid][0]
            delta = {k: mods.get(k, 0.0) - prev.get(k, 0.0) for k in set(mods) | set(prev)}
            score += (
                delta.get("atk_pct", 0.0) * 260.0
                + delta.get("def_pct", 0.0) * 220.0
                + delta.get("phys_dmg_pct", 0.0) * 220.0
                + delta.get("mag_dmg_pct", 0.0) * 180.0
                + delta.get("phys_res", 0.0) * 240.0
                + delta.get("mag_res", 0.0) * 200.0
                + delta.get("spd_pct", 0.0) * 120.0
                + delta.get("mdef_pct", 0.0) * 110.0
                + delta.get("max_hp_pct", 0.0) * 90.0
                + delta.get("lifesteal", 0.0) * 160.0
                + delta.get("phys_pen", 0.0) * 150.0
                + delta.get("mag_pen", 0.0) * 140.0
                + delta.get("shield_effect_pct", 0.0) * 60.0
                + delta.get("atk_mag_bonus_ratio", 0.0) * 180.0
                + delta.get("reflect_def_true_ratio", 0.0) * 130.0
                + delta.get("hp_get_pct", 0.0) * 60.0
                + delta.get("max_mp", 0.0) * 4.0
            )
        if tid == 82:
            score += 30.0 if cur_lv == 0 else 45.0
        if tid == 52 and cur_lv == 1:
            score += 22.0
        if tid == 48 and has_allies:
            score = 0.5
        if tid == 49 and has_allies and cur_lv == 1:
            score += 28.0
        if bkey == target_branch:
            score += 8.0 + tier * 2.5
        elif bkey == _GENERAL_TREE:
            score += 5.0
        else:
            score *= 0.15
        return score / max(1, cost)

    while rem_tp > 0:
        best: Optional[tuple[float, int, str]] = None
        for k, entry in talents_codex.items():
            tid = int(k)
            if tid <= 1 or not isinstance(entry, Mapping):
                continue
            bkey = (int(entry.get("talentFatherTree", 0)), int(entry.get("talentSonTree", 0)))
            if bkey not in (target_branch, _GENERAL_TREE):
                continue
            ok, _ = _can_upgrade_talent(tid, cur_talents, rem_tp, talents_codex)
            if not ok:
                continue
            u = _talent_utility_score(tid, int(cur_talents.get(tid, 0)))
            if u <= 0.1:
                continue
            reason = (
                f"通用树高性价比战斗加成"
                if bkey == _GENERAL_TREE
                else f"{_branch_label(bkey)}分支核心战斗加成"
            )
            if best is None or (u, -tid) > (best[0], -best[1]):
                best = (u, tid, reason)
        if best is None:
            break
        if not _apply_step(best[1], best[2]):
            break

    allocations: list[dict[str, Any]] = []
    for tid in alloc_order:
        entry = talents_codex[str(tid)]
        bkey = (int(entry.get("talentFatherTree", 0)), int(entry.get("talentSonTree", 0)))
        allocations.append(
            {
                "talent_id": tid,
                "name": str(entry.get("talentName") or f"Talent#{tid}"),
                "branch": _branch_label(bkey),
                "tier": int(entry.get("talentLevel", 1)),
                "from_level": alloc_from[tid],
                "to_level": alloc_to[tid],
                "target_level": alloc_to[tid],
                "point_cost": alloc_cost[tid],
                "points_spent": alloc_cost[tid],
                "mastered": bool(alloc_to[tid] >= 2),
                "reason": alloc_reason[tid],
            }
        )

    return cur_talents, allocations, warnings


def _optimize_seeds_and_food(
    hero: HeroEffectiveStats,
    remaining_gold: int,
    owned_items: Counter[int],
    economy: _EconomyGraph,
    evaluator: _CampaignCombatEvaluator,
    baseline_score: _CombatScore,
    db: ScarletDatabase,
    *,
    hero_no_weiya: Optional[HeroEffectiveStats] = None,
) -> tuple[HeroEffectiveStats, list[dict[str, Any]], list[dict[str, Any]], int, int, int]:
    """Jointly optimize remaining gold across Mirror World Ability Seeds (`74..83`) and Food Buffs."""
    rem_gold = int(remaining_gold)
    cur_hero_pre_food = hero
    cur_hero_pre_food_nw = hero_no_weiya
    cur_hero = hero
    level_entry = get_level_entry(hero.level, db) or {}

    stat_caps: dict[str, int] = {}
    base_initial: dict[str, int] = {}
    basic_units_bought: dict[str, int] = {g[0]: 0 for g in _SEED_STAT_GROUPS}
    seed_eff_gain: dict[str, int] = {g[0]: 0 for g in _SEED_STAT_GROUPS}

    for stat_key, _basic_id, _ext_id, base_field, cap_key, _b_delta, _e_delta in _SEED_STAT_GROUPS:
        cap = int(level_entry.get(cap_key, 0) or 0)
        cur_base = int(getattr(cur_hero_pre_food, base_field))
        if base_field == "base_max_hp" and cur_base <= 0:
            cur_base = max(0, cur_hero_pre_food.max_hp - int(cur_hero_pre_food.equip_bonus.get("max_hp", 0)))
        stat_caps[stat_key] = cap if cap > 0 else cur_base
        base_initial[stat_key] = cur_base

    chosen_foods: list[int] = []
    food_hp_saved_map: dict[int, int] = {}
    food_cost_map: dict[int, int] = {}
    upfront_hp_cost = 0
    cur_score = evaluator.evaluate(cur_hero, upfront_hp_cost=0)

    def _marginal_hp_gain(prev_sc: _CombatScore, next_sc: _CombatScore) -> int:
        if prev_sc.winnable_count == next_sc.winnable_count and next_sc.winnable_count > 0:
            return int(prev_sc.total_loss - next_sc.total_loss)
        return evaluator.compare_hp_saved(prev_sc, next_sc)

    # 1. Consider owned 0-gold foods (including owned-only `138 菠菜沙拉`) using batched evaluation
    for fid, spec in _FOOD_BUFF_SPECS.items():
        if owned_items.get(fid, 0) > 0:
            test_foods = chosen_foods + [fid]
            test_hero, test_upfront = _apply_foods_with_branch_check(
                cur_hero_pre_food, test_foods, hero_pre_food_no_weiya=cur_hero_pre_food_nw
            )
            test_score = evaluator.evaluate(test_hero, upfront_hp_cost=test_upfront)
            win_gain = test_score.winnable_count - cur_score.winnable_count
            gain = _marginal_hp_gain(cur_score, test_score)
            if evaluator.rank_key(test_score, baseline_score) > evaluator.rank_key(cur_score, baseline_score) and (
                win_gain > 0 or gain > 0
            ):
                chosen_foods.append(fid)
                food_hp_saved_map[fid] = max(0, gain)
                food_cost_map[fid] = 0
                cur_hero = test_hero
                upfront_hp_cost = test_upfront
                cur_score = test_score

    basic_seed_price = economy.item_price(74) or 500
    extreme_seed_price = economy.item_price(79) or 2500

    # 2. Pre-screen purchasable foods once to compute initial combat ROI & eliminate 0-effect foods
    active_food_pool: list[int] = []
    if rem_gold > 0:
        scored_foods: list[tuple[float, int, int]] = []
        for fid, spec in _FOOD_BUFF_SPECS.items():
            if fid in chosen_foods or spec.get("owned_only"):
                continue
            price = economy.item_price(fid)
            if price <= 0 or price > rem_gold or fid not in economy.purchasable_items:
                continue
            test_h, test_upfront = _apply_foods_with_branch_check(
                cur_hero_pre_food, chosen_foods + [fid], hero_pre_food_no_weiya=cur_hero_pre_food_nw
            )
            test_sc = evaluator.evaluate(test_h, upfront_hp_cost=test_upfront)
            hp_gain = _marginal_hp_gain(cur_score, test_sc)
            win_gain = test_sc.winnable_count - cur_score.winnable_count
            if win_gain > 0 or (win_gain >= 0 and hp_gain > 0):
                scored_foods.append(((win_gain * 1e6 + hp_gain) / price, -test_sc.total_loss, fid))
        scored_foods.sort(reverse=True)
        # Keep top 6 highest-ROI foods for joint marginal optimization against Ability Seeds
        active_food_pool = [fid for _, _, fid in scored_foods[:6]]

    # 3. Joint greedy marginal optimization over Ability Seeds (500G/chunk) & active Food Buffs (batched)
    for _ in range(36):
        best_action: Optional[tuple[tuple[int, float, int, int], str, Any]] = None

        if rem_gold >= basic_seed_price:
            max_chunks = rem_gold // basic_seed_price
            # Adaptive chunking: large budgets move smoothly in 5-unit (extreme) steps, fine-tuning near cap/end
            step_units = 5 if max_chunks >= 12 else (2 if max_chunks >= 6 else 1)
            for stat_key, basic_id, _ext_id, base_field, _cap_key, b_delta, _e_delta in _SEED_STAT_GROUPS:
                cap = stat_caps[stat_key]
                cur_base = int(getattr(cur_hero_pre_food, base_field))
                if base_field == "base_max_hp" and cur_base <= 0:
                    cur_base = max(0, cur_hero_pre_food.max_hp - int(cur_hero_pre_food.equip_bonus.get("max_hp", 0)))
                headroom = cap - cur_base
                if headroom <= 0:
                    continue
                max_units_to_cap = (headroom + b_delta - 1) // b_delta
                units = min(step_units, max_chunks, max_units_to_cap)
                if units <= 0:
                    continue
                cost = units * basic_seed_price
                test_pre = cur_hero_pre_food
                actual_eff_gain = 0
                for _u in range(units):
                    test_pre, delta = apply_ability_seed(test_pre, basic_id, db)
                    actual_eff_gain += int(delta.get(stat_key, 0))
                if actual_eff_gain <= 0:
                    continue
                if stat_key == "max_hp":
                    test_pre = replace(test_pre, hp=test_pre.hp + actual_eff_gain)
                test_pre_nw = cur_hero_pre_food_nw
                if test_pre_nw is not None:
                    nw_eff = 0
                    for _u in range(units):
                        test_pre_nw, nw_delta = apply_ability_seed(test_pre_nw, basic_id, db)
                        nw_eff += int(nw_delta.get(stat_key, 0))
                    if stat_key == "max_hp" and nw_eff > 0:
                        test_pre_nw = replace(test_pre_nw, hp=test_pre_nw.hp + nw_eff)
                test_h, test_upfront = _apply_foods_with_branch_check(
                    test_pre, chosen_foods, hero_pre_food_no_weiya=test_pre_nw
                )
                test_score = evaluator.evaluate(test_h, upfront_hp_cost=test_upfront)
                hp_gain = _marginal_hp_gain(cur_score, test_score)
                win_gain = test_score.winnable_count - cur_score.winnable_count
                surv_gain = test_score.survivable_count - cur_score.survivable_count
                if win_gain > 0 or (win_gain >= 0 and hp_gain > 0) or (win_gain >= 0 and hp_gain >= 0 and surv_gain > 0):
                    eff_ratio = (hp_gain + surv_gain * 50.0) / max(1, cost)
                    cand_key = (win_gain, eff_ratio, hp_gain, -test_score.total_loss)
                    if best_action is None or cand_key > best_action[0]:
                        best_action = (
                            cand_key,
                            "seed",
                            (stat_key, units, cost, actual_eff_gain, test_pre, test_pre_nw, test_h, test_upfront, test_score),
                        )

        # Check remaining top candidate foods (always batched from pre-food hero)
        for fid in list(active_food_pool):
            if fid in chosen_foods:
                continue
            price = economy.item_price(fid)
            if price > rem_gold:
                continue
            test_h, test_upfront = _apply_foods_with_branch_check(
                cur_hero_pre_food, chosen_foods + [fid], hero_pre_food_no_weiya=cur_hero_pre_food_nw
            )
            test_score = evaluator.evaluate(test_h, upfront_hp_cost=test_upfront)
            hp_gain = _marginal_hp_gain(cur_score, test_score)
            win_gain = test_score.winnable_count - cur_score.winnable_count
            surv_gain = test_score.survivable_count - cur_score.survivable_count
            if win_gain > 0 or (win_gain >= 0 and hp_gain > 0):
                eff_ratio = (hp_gain + surv_gain * 50.0) / max(1, price)
                cand_key = (win_gain, eff_ratio, hp_gain, -test_score.total_loss)
                if best_action is None or cand_key > best_action[0]:
                    best_action = (cand_key, "food", (fid, price, test_h, test_score, test_upfront, max(0, hp_gain)))

        if best_action is None:
            break

        _, kind, payload = best_action
        if kind == "seed":
            stat_key, units, cost, actual_eff_gain, test_pre, test_pre_nw, test_h, test_upfront, test_score = payload
            basic_units_bought[stat_key] += units
            seed_eff_gain[stat_key] += actual_eff_gain
            rem_gold -= cost
            cur_hero_pre_food = test_pre
            cur_hero_pre_food_nw = test_pre_nw
            cur_hero = test_h
            upfront_hp_cost = test_upfront
            cur_score = test_score
        else:
            fid, price, test_h, test_score, test_upfront, hp_gain = payload
            chosen_foods.append(fid)
            food_hp_saved_map[fid] = hp_gain
            food_cost_map[fid] = price
            rem_gold -= price
            cur_hero = test_h
            upfront_hp_cost = test_upfront
            cur_score = test_score

    # Consolidate seed purchases into `·极` (79..83) ONLY for full 5x chunks within cap headroom + basic (74..78)
    seed_purchases: list[dict[str, Any]] = []
    seeds_gold_spent = 0
    for stat_key, basic_id, ext_id, base_field, _cap_key, b_delta, e_delta in _SEED_STAT_GROUPS:
        units = basic_units_bought[stat_key]
        if units <= 0:
            continue
        b0 = base_initial[stat_key]
        cap = stat_caps[stat_key]
        headroom = max(0, cap - b0)
        if headroom <= 0:
            continue
        max_full_extreme = headroom // e_delta
        ext_count = min(units // 5, max_full_extreme)
        bas_count = units - ext_count * 5
        # Strictly seed-only effective stat gain (isolated from food buffs!)
        total_eff_gain = max(0, int(seed_eff_gain[stat_key]))

        cur_b = b0
        if ext_count > 0:
            next_b = min(cap, cur_b + ext_count * e_delta)
            ext_cost = ext_count * extreme_seed_price
            seeds_gold_spent += ext_cost
            ext_eff_share = (
                int(round(total_eff_gain * ((next_b - cur_b) / max(1, min(cap, b0 + units * b_delta) - b0))))
                if bas_count > 0
                else total_eff_gain
            )
            seed_purchases.append(
                {
                    "item_id": ext_id,
                    "name": economy.item_name(ext_id),
                    "stat": stat_key,
                    "count": ext_count,
                    "unit_price": extreme_seed_price,
                    "total_cost": ext_cost,
                    "base_before": cur_b,
                    "base_after": next_b,
                    "cap": cap,
                    "effective_gain": ext_eff_share,
                }
            )
            cur_b = next_b
        else:
            ext_eff_share = 0

        if bas_count > 0:
            next_b = min(cap, cur_b + bas_count * b_delta)
            bas_cost = bas_count * basic_seed_price
            seeds_gold_spent += bas_cost
            seed_purchases.append(
                {
                    "item_id": basic_id,
                    "name": economy.item_name(basic_id),
                    "stat": stat_key,
                    "count": bas_count,
                    "unit_price": basic_seed_price,
                    "total_cost": bas_cost,
                    "base_before": cur_b,
                    "base_after": next_b,
                    "cap": cap,
                    "effective_gain": max(0, total_eff_gain - ext_eff_share),
                }
            )

    food_buffs: list[dict[str, Any]] = []
    food_gold_spent = 0
    for fid in chosen_foods:
        cost = food_cost_map[fid]
        food_gold_spent += cost
        food_buffs.append(
            {
                "item_id": fid,
                "name": economy.item_name(fid),
                "gold_cost": cost,
                "owned": cost == 0,
                "effect_summary": str(_FOOD_BUFF_SPECS[fid]["effect_summary"]),
                "projected_hp_saved": int(food_hp_saved_map[fid]),
            }
        )

    return cur_hero, seed_purchases, food_buffs, seeds_gold_spent, food_gold_spent, upfront_hp_cost


def _equip_item_summary(
    eid: int,
    economy: _EconomyGraph,
    db: ScarletDatabase,
    *,
    source: str,
) -> dict[str, Any]:
    entry = economy.equips.get(eid) or {}
    labels = [int(x) for x in (entry.get("equipLabel") or ())]
    return {
        "equip_id": int(eid),
        "name": str(entry.get("equipName") or f"Equip#{eid}"),
        "equip_level": int(entry.get("equipLevel", 1) or 1),
        "price": int(entry.get("equipPrice", 0) or 0),
        "unique_category": get_equip_unique_category(entry, db),
        "labels": labels,
        "is_blood_clan": 9 in labels,
        "source": source,
    }


def _quick_equip_heuristic(entry: Mapping[str, Any], preferred_weapon_label: Optional[int]) -> float:
    """Fast static stat score used ONLY for pruning the candidate pool before full combat simulation."""
    arr = entry.get("equipArr") or {}
    score = 0.0
    if isinstance(arr, Mapping):
        score += float(arr.get("ATK", 0) or 0) * 1.4
        score += float(arr.get("DEF", 0) or 0) * 1.2
        score += float(arr.get("MDEF", 0) or 0) * 0.45
        score += float(arr.get("SPD", 0) or 0) * 0.9
        score += float(arr.get("MAXHP", 0) or 0) * 0.02
        score += float(arr.get("ATKPER", 0) or 0) * 450.0
        score += float(arr.get("DEFPER", 0) or 0) * 380.0
        score += float(arr.get("MDEFPER", 0) or 0) * 160.0
        score += float(arr.get("SPDPER", 0) or 0) * 140.0
        score += float(arr.get("MAXHPPER", 0) or 0) * 120.0
        score += float(arr.get("PHYDAMRAT", 0) or 0) * 5.0
        score += float(arr.get("MAGDAMRAT", 0) or 0) * 4.0
        score += float(arr.get("ALLDAMRAT", 0) or 0) * 6.0
        score += float(arr.get("PHYDAMRES", 0) or 0) * 6.0
        score += float(arr.get("MAGDAMRES", 0) or 0) * 5.0
        score += float(arr.get("ALLDAMRES", 0) or 0) * 7.5
        score += float(arr.get("ATKVAM", 0) or 0) * 3.0
        score += float(arr.get("MDEFEFFECT", 0) or 0) * 140.0
    eid = int(entry.get("id", 0) or 0)
    if eid in (69, 85, 89, 106, 121, 127, 168):
        score += 180.0
    if eid in (98, 120, 122, 164, 166, 171):
        score += 90.0
    labels = entry.get("equipLabel") or ()
    if preferred_weapon_label is not None and preferred_weapon_label in labels:
        score += 45.0
    if 9 in labels:
        score += 25.0
    return score


def plan_story_loadout_and_points(
    snapshot_or_state: Any,
    target_map_id: str,
    db: ScarletDatabase,
    *,
    sell_refund_ratio: float = 0.50,
    budget_gold: Optional[int] = None,
) -> StoryBuildPlan:
    """Compute a genuine, codex-driven Story Mode pre-campaign equipment & point plan."""
    ratio = _validate_sell_refund_ratio(sell_refund_ratio)
    if isinstance(snapshot_or_state, StoryBuildPlanRequest):
        req_ratio = _validate_sell_refund_ratio(snapshot_or_state.sell_refund_ratio)
        req_budget = _validate_budget_gold(snapshot_or_state.budget_gold)
        if ratio == 0.50 and req_ratio != 0.50:
            ratio = req_ratio
        if budget_gold is None:
            budget_gold = req_budget

    validated_budget = _validate_budget_gold(budget_gold)
    canonical_map_id, level_meta, level_dict = _resolve_target_level(target_map_id, db)

    norm = _normalize_input_state(snapshot_or_state, level_meta, db, budget_gold=validated_budget)
    economy = _EconomyGraph(db, allowed_formulas=norm.allowed_formulas)
    equips_codex = db.get_codex("equips").get("entries", {})
    talents_codex = db.get_codex("talents").get("entries", {})

    def _can_use_legendary(eid: int, talents_map: Mapping[int, int]) -> bool:
        req_aw = _LEGENDARY_WEAPON_TO_AWAKENING.get(eid)
        if req_aw is None:
            return True
        return int(talents_map.get(req_aw, 0)) >= 2

    def _has_unique_conflict(equip_ids: list[int]) -> bool:
        return bool(find_unique_equip_conflicts(equip_ids, db))

    def _deconflict_equip_subsets(weapon_id: Optional[int], acc_ids: list[int]) -> list[list[int]]:
        """Return all maximal unique-conflict-free subsets of `acc_ids` compatible with `weapon_id`."""
        base = [weapon_id] if weapon_id is not None else []
        if not _has_unique_conflict(base + acc_ids):
            return [list(acc_ids)]
        n = len(acc_ids)
        legal: list[list[int]] = []
        for mask in range(1, 1 << n):
            sub = [acc_ids[i] for i in range(n) if (mask & (1 << i))]
            if not _has_unique_conflict(base + sub):
                legal.append(sub)
        if not legal:
            return [[]]
        # Keep maximal legal subsets (not strictly contained in any larger legal subset)
        legal_sets = [frozenset(s) for s in legal]
        maximal: list[list[int]] = []
        for s, fs in zip(legal, legal_sets):
            if not any(fs < other for other in legal_sets):
                maximal.append(s)
        return maximal or [[]]

    # 1. Extract deduplicated hostile campaign enemies + detect 凡庸之恶 & allied units
    profiles, map_has_mediocrity_evil, has_allies = _extract_campaign_enemies(level_dict, difficulty=norm.difficulty)
    evaluator = _CampaignCombatEvaluator(profiles, map_has_mediocrity_evil)

    # 2. Sanitize starting equipped weapon & accessories (reject deprecated, cheat, wrong type, non-codex, duplicates)
    input_sanitization_warnings: list[str] = []
    raw_cur_weapon_id = int(norm.snapshot.equip["weapon"]) if norm.snapshot.equip.get("weapon") else None
    cur_weapon_id: Optional[int] = None
    if raw_cur_weapon_id is not None:
        w_entry = economy.equips.get(raw_cur_weapon_id)
        if not _is_valid_story_equip(raw_cur_weapon_id, w_entry) or int(w_entry.get("equipType", 0)) != 10:
            input_sanitization_warnings.append(
                f"已忽略无效、废弃或非武器类型的输入武器槽装备（ID={raw_cur_weapon_id}）。"
            )
        else:
            cur_weapon_id = raw_cur_weapon_id

    raw_cur_acc_ids: list[int] = []
    for s in ("jewery_1", "jewery_2", "jewery_3", "jewery_4"):
        val = norm.snapshot.equip.get(s)
        if val in (None, "", "0"):
            continue
        aid = int(val)
        a_entry = economy.equips.get(aid)
        if not _is_valid_story_equip(aid, a_entry) or int(a_entry.get("equipType", 0)) != 11:
            input_sanitization_warnings.append(
                f"已忽略无效、废弃或非饰品类型的输入饰品槽装备（ID={aid}）。"
            )
            continue
        if aid in raw_cur_acc_ids:
            continue
        raw_cur_acc_ids.append(aid)

    # 2b. Identify preferred combat branch from existing Awakening, talents, or valid weapon
    cur_weapon_branch: Optional[tuple[int, int]] = None
    if cur_weapon_id is not None and cur_weapon_id in economy.equips:
        for lb in economy.equips[cur_weapon_id].get("equipLabel") or ():
            if int(lb) in _WEAPON_LABEL_TO_BRANCH:
                cur_weapon_branch = _WEAPON_LABEL_TO_BRANCH[int(lb)]
                break

    existing_aw = next((tid for tid in sorted(AWAKENING_TALENT_IDS) if norm.talents.get(tid, 0) > 0), None)
    preferred_branch: tuple[int, int] = (1, 1)
    if existing_aw is not None:
        preferred_branch = _AWAKENING_TO_BRANCH[existing_aw]
    else:
        best_b = max(
            _BRANCH_INFO.keys(),
            key=lambda bk: (
                _talent_points_spent_in_branch(norm.talents, bk, talents_codex),
                1 if bk == cur_weapon_branch else 0,
            ),
        )
        if _talent_points_spent_in_branch(norm.talents, best_b, talents_codex) > 0:
            preferred_branch = best_b
        elif cur_weapon_branch is not None:
            preferred_branch = cur_weapon_branch
        else:
            for eid in sorted(norm.owned_equips):
                e = economy.equips.get(eid)
                if e and _is_valid_story_equip(eid, e) and int(e.get("equipType", 0)) == 10:
                    for lb in e.get("equipLabel") or ():
                        if int(lb) in _WEAPON_LABEL_TO_BRANCH:
                            preferred_branch = _WEAPON_LABEL_TO_BRANCH[int(lb)]
                            break

    def _resolve_branch(
        wid: Optional[int],
        talents_map: Mapping[int, int],
        fallback_branch: tuple[int, int],
    ) -> tuple[int, int]:
        aw = next((tid for tid in sorted(AWAKENING_TALENT_IDS) if int(talents_map.get(tid, 0)) > 0), None)
        if aw is not None:
            return _AWAKENING_TO_BRANCH[aw]
        if wid is not None and wid in economy.equips:
            for lb in economy.equips[wid].get("equipLabel") or ():
                if int(lb) in _WEAPON_LABEL_TO_BRANCH:
                    return _WEAPON_LABEL_TO_BRANCH[int(lb)]
        best_b_local = max(
            _BRANCH_INFO.keys(),
            key=lambda bk: (
                _talent_points_spent_in_branch(talents_map, bk, talents_codex),
                1 if bk == fallback_branch else 0,
            ),
        )
        if _talent_points_spent_in_branch(talents_map, best_b_local, talents_codex) > 0:
            return best_b_local
        return fallback_branch

    def _hero_for_loadout(
        weapon_id: Optional[int],
        acc_ids: list[int],
        talents_map: Mapping[int, int],
        branch_key: tuple[int, int],
        *,
        suppress_weiya: bool = False,
    ) -> HeroEffectiveStats:
        eq_slots: dict[str, Optional[str]] = {
            "weapon": str(weapon_id) if weapon_id is not None else None,
            "jewery_1": str(acc_ids[0]) if len(acc_ids) > 0 else None,
            "jewery_2": str(acc_ids[1]) if len(acc_ids) > 1 else None,
            "jewery_3": str(acc_ids[2]) if len(acc_ids) > 2 else None,
            "jewery_4": str(acc_ids[3]) if len(acc_ids) > 3 else None,
        }
        snap_t = replace(
            norm.snapshot,
            equip=eq_slots,
            talents={str(k): int(v) for k, v in talents_map.items() if v > 0},
        )
        b_names = {_BRANCH_INFO[branch_key]["name"]} if branch_key in _BRANCH_INFO else set()
        if suppress_weiya:
            b_names.discard("威压")
            raw_h = compute_hero_effective_stats(snap_t, db, override_equip=eq_slots, active_branches=b_names)
        else:
            raw_h = compute_hero_effective_stats(snap_t, db, override_equip=eq_slots, active_branches=b_names or None)
        return _apply_story_passive_modifiers(raw_h, talents_map, eq_slots, equips_codex, branch_key, has_allies)

    # Evaluate baseline with the EXACT same `active_branches` & passive convention as candidates (0-change => 0 HP saved)
    base_weapon_id = cur_weapon_id if (cur_weapon_id is not None and _can_use_legendary(cur_weapon_id, norm.talents)) else None
    base_branch = _resolve_branch(base_weapon_id, norm.talents, preferred_branch)
    base_acc_subsets = _deconflict_equip_subsets(base_weapon_id, raw_cur_acc_ids)
    base_acc_ids = base_acc_subsets[0]
    if len(base_acc_subsets) > 1:
        base_acc_ids = max(
            base_acc_subsets,
            key=lambda sub: sum(_quick_equip_heuristic(economy.equips[eid], None) for eid in sub),
        )
    base_hero = _hero_for_loadout(base_weapon_id, base_acc_ids, norm.talents, base_branch)
    baseline_score = evaluator.evaluate(base_hero)

    has_any_blood_owned = any(
        _is_valid_story_equip(eid, economy.equips.get(eid))
        and 9 in ((economy.equips.get(eid) or {}).get("equipLabel") or ())
        for eid, cnt in norm.owned_equips.items()
        if cnt > 0
    )
    planned_talents, _init_allocs, _init_warns = _plan_talents(
        norm.talents,
        norm.available_tp,
        talents_codex,
        preferred_branch=preferred_branch,
        map_has_mediocrity_evil=map_has_mediocrity_evil,
        has_blood_equips=has_any_blood_owned or norm.starting_gold >= 4900,
        has_allies=has_allies,
    )
    active_aw = next((tid for tid in sorted(AWAKENING_TALENT_IDS) if planned_talents.get(tid, 0) > 0), None)
    if active_aw is not None:
        preferred_branch = _AWAKENING_TO_BRANCH[active_aw]
    preferred_w_label = _BRANCH_INFO[preferred_branch]["weapon_label"]

    if cur_weapon_id is not None and not _can_use_legendary(cur_weapon_id, planned_talents):
        req_aw = _LEGENDARY_WEAPON_TO_AWAKENING[cur_weapon_id]
        aw_name = str((talents_codex.get(str(req_aw)) or {}).get("talentName") or f"Talent#{req_aw}")
        input_sanitization_warnings.append(
            f"输入传奇武器【{economy.equip_name(cur_weapon_id)}】需要精通对应觉醒天赋【{aw_name}】（ID={req_aw}）才可生效，已从合法候选配装中忽略。"
        )
        cur_weapon_id = None

    # De-conflict input accessories cleanly so all maximal legal subsets are evaluated
    legal_cur_acc_subsets = _deconflict_equip_subsets(cur_weapon_id, raw_cur_acc_ids)
    if len(legal_cur_acc_subsets) == 1:
        cur_acc_ids = legal_cur_acc_subsets[0]
    else:
        cur_bkey_tmp = _resolve_branch(cur_weapon_id, planned_talents, preferred_branch)
        cur_acc_ids = max(
            legal_cur_acc_subsets,
            key=lambda sub: evaluator.rank_key(
                evaluator.evaluate(_hero_for_loadout(cur_weapon_id, sub, planned_talents, cur_bkey_tmp)),
                baseline_score,
            ),
        )

    max_possible_sell = sum(
        int(math.floor(economy.equip_price(eid) * ratio)) * cnt
        for eid, cnt in norm.owned_equips.items()
        if cnt > 0 and _is_valid_story_equip(eid, economy.equips.get(eid)) and economy.equip_price(eid) > 0
    )
    max_total_budget = norm.starting_gold + max_possible_sell

    def _branch_for_weapon(wid: Optional[int]) -> tuple[int, int]:
        return _resolve_branch(wid, planned_talents, preferred_branch)

    # 3. Build candidate Weapon pool & rank by genuine weapon-only combat evaluation
    reachable_from_owned = economy.upgrade_reachable_from_owned(norm.owned_equips)
    cand_weapons_set: set[int] = set()

    for eid, cnt in norm.owned_equips.items():
        if cnt > 0 and _is_valid_story_equip(eid, economy.equips.get(eid)):
            if int(economy.equips[eid]["equipType"]) == 10 and _can_use_legendary(eid, planned_talents):
                cand_weapons_set.add(eid)
    for eid in reachable_from_owned:
        if _is_valid_story_equip(eid, economy.equips.get(eid)):
            if int(economy.equips[eid]["equipType"]) == 10 and _can_use_legendary(eid, planned_talents):
                acq = economy.plan_loadout_acquisition([eid], norm.owned_equips, norm.owned_items)
                if acq.feasible and acq.gold_cost <= max_total_budget:
                    cand_weapons_set.add(eid)

    all_valid_weapons: list[tuple[float, int, int]] = []
    for eid, entry in economy.equips.items():
        if not _is_valid_story_equip(eid, entry) or int(entry.get("equipType", 0)) != 10:
            continue
        if not _can_use_legendary(eid, planned_talents):
            continue
        acq = economy.plan_loadout_acquisition([eid], norm.owned_equips, norm.owned_items)
        if not acq.feasible or acq.gold_cost > max_total_budget:
            continue
        h_val = _quick_equip_heuristic(entry, preferred_w_label)
        all_valid_weapons.append((h_val, int(entry.get("equipLevel", 1) or 1), eid))

    all_valid_weapons.sort(key=lambda x: (-x[0], x[2]))
    for _, _, eid in all_valid_weapons[:6]:
        cand_weapons_set.add(eid)
    for tier in (1, 2, 3, 4, 5):
        tier_list = [x for x in all_valid_weapons if x[1] == tier]
        for _, _, eid in tier_list[:2]:
            cand_weapons_set.add(eid)

    # Rank weapons by real combat score (keeping current, best zero-cost/recast, best zero-sale, best with-sale)
    weapon_scored: list[tuple[tuple[int, int, int, int, int], int, int]] = []
    for wid in sorted(cand_weapons_set):
        acq_w = economy.plan_loadout_acquisition([wid], norm.owned_equips, norm.owned_items)
        if not acq_w.feasible or acq_w.gold_cost > max_total_budget:
            continue
        bkey = _branch_for_weapon(wid)
        h_w = _hero_for_loadout(wid, cur_acc_ids, planned_talents, bkey)
        sc_w = evaluator.evaluate(h_w)
        weapon_scored.append((evaluator.rank_key(sc_w, baseline_score), -acq_w.gold_cost, wid))

    weapon_scored.sort(reverse=True)
    selected_weapons: list[Optional[int]] = []
    if cur_weapon_id is not None:
        selected_weapons.append(cur_weapon_id)
    # Top 4 zero-sale weapons + top 2 zero-cost/owned/recast weapons + top 3 overall (incl. sell-funded)
    for _, neg_c, wid in weapon_scored:
        if -neg_c == 0 and wid not in selected_weapons and len(selected_weapons) < 3:
            selected_weapons.append(wid)
    for _, neg_c, wid in weapon_scored:
        if -neg_c <= norm.starting_gold and wid not in selected_weapons and len(selected_weapons) < 6:
            selected_weapons.append(wid)
    for _, _, wid in weapon_scored[:4]:
        if wid not in selected_weapons and len(selected_weapons) < 8:
            selected_weapons.append(wid)
    if not selected_weapons:
        selected_weapons = [None]

    # 4. Build concise high-quality Accessory candidate pool (owned + reachable + top per category/tier)
    cand_acc_set: set[int] = set(raw_cur_acc_ids)
    for eid, cnt in norm.owned_equips.items():
        if cnt > 0 and _is_valid_story_equip(eid, economy.equips.get(eid)):
            if int(economy.equips[eid]["equipType"]) == 11:
                cand_acc_set.add(eid)
    for eid in reachable_from_owned:
        if _is_valid_story_equip(eid, economy.equips.get(eid)):
            if int(economy.equips[eid]["equipType"]) == 11:
                acq = economy.plan_loadout_acquisition([eid], norm.owned_equips, norm.owned_items)
                if acq.feasible and acq.gold_cost <= max_total_budget:
                    cand_acc_set.add(eid)

    all_valid_accs: list[tuple[float, int, Optional[str], int]] = []
    for eid, entry in economy.equips.items():
        if not _is_valid_story_equip(eid, entry) or int(entry.get("equipType", 0)) != 11:
            continue
        acq = economy.plan_loadout_acquisition([eid], norm.owned_equips, norm.owned_items)
        if not acq.feasible or acq.gold_cost > max_total_budget:
            continue
        h_val = _quick_equip_heuristic(entry, preferred_w_label)
        cat = get_equip_unique_category(entry, db)
        all_valid_accs.append((h_val, int(entry.get("equipLevel", 1) or 1), cat, eid))

    all_valid_accs.sort(key=lambda x: (-x[0], x[3]))
    for _, _, _, eid in all_valid_accs[:10]:
        cand_acc_set.add(eid)
    non_owned_valid_accs = [
        x for x in all_valid_accs if norm.owned_equips[x[3]] <= 0 and x[3] not in raw_cur_acc_ids
    ]
    for _, _, _, eid in non_owned_valid_accs[:14]:
        cand_acc_set.add(eid)
    for cat in UNIQUE_EQUIP_CATEGORIES:
        for _, _, _, eid in [x for x in all_valid_accs if x[2] == cat][:2]:
            cand_acc_set.add(eid)
    for tier in (1, 2, 3, 4):
        for _, _, _, eid in [x for x in all_valid_accs if x[1] == tier][:2]:
            cand_acc_set.add(eid)

    # Split candidate accessories into owned vs. non-owned (craftable/upgradable/recastable)
    # with dedicated quotas so owning >= 18 accessories never starves non-owned upgrades/formulas.
    def _acc_sort_key(eid: int) -> tuple[float, int]:
        return (-_quick_equip_heuristic(economy.equips[eid], preferred_w_label), eid)

    cur_acc_in_cand = [eid for eid in raw_cur_acc_ids if eid in cand_acc_set]
    cur_acc_set = set(cur_acc_in_cand)
    other_owned_accs = sorted(
        (eid for eid in cand_acc_set if (norm.owned_equips[eid] > 0 or eid in cur_acc_set) and eid not in cur_acc_set),
        key=_acc_sort_key,
    )
    owned_ranked = cur_acc_in_cand + other_owned_accs
    owned_set = set(owned_ranked)
    non_owned_ranked = sorted(
        (eid for eid in cand_acc_set if eid not in owned_set),
        key=_acc_sort_key,
    )

    total_acc_cap = 22
    owned_cap = min(len(owned_ranked), max(8, total_acc_cap - len(non_owned_ranked)))
    non_owned_cap = min(len(non_owned_ranked), total_acc_cap - owned_cap)
    owned_cap = min(len(owned_ranked), total_acc_cap - non_owned_cap)

    selected_owned = sorted(owned_ranked[:owned_cap], key=_acc_sort_key)
    selected_non_owned = non_owned_ranked[:non_owned_cap]
    cand_accs = selected_owned + selected_non_owned

    def _greedy_fill_accessories(
        weapon_id: Optional[int],
        budget_limit: int,
        branch_key: tuple[int, int],
        *,
        owned_only: bool = False,
    ) -> tuple[list[int], _AcquirePlan]:
        """Greedily pick up to 4 unique-conflict-free accessories maximizing combat score within `budget_limit`."""
        selected: list[int] = []
        base_targets = [weapon_id] if weapon_id is not None else []
        cur_acq = economy.plan_loadout_acquisition(base_targets, norm.owned_equips, norm.owned_items)
        if not cur_acq.feasible or cur_acq.gold_cost > budget_limit:
            return [], cur_acq

        owned_acc_pool = [eid for eid in cand_accs if norm.owned_equips[eid] > 0 or (eid in raw_cur_acc_ids)]
        for eid in owned_acc_pool:
            if len(selected) >= 4:
                break
            if eid in selected:
                continue
            trial = selected + [eid]
            if _has_unique_conflict(base_targets + trial):
                continue
            acq = economy.plan_loadout_acquisition(base_targets + trial, norm.owned_equips, norm.owned_items)
            if acq.feasible and acq.gold_cost <= budget_limit:
                selected = trial
                cur_acq = acq

        if owned_only:
            return selected, cur_acq

        cur_h = _hero_for_loadout(weapon_id, selected, planned_talents, branch_key)
        cur_sc = evaluator.evaluate(cur_h)

        # Fill up to 4 slots + up to 2 replacement passes (fast & conflict-free)
        for _round in range(5):
            best_move: Optional[tuple[tuple[int, int, int, int, int], int, list[int], _AcquirePlan, _CombatScore]] = None
            for eid in cand_accs:
                if eid in selected:
                    continue
                if len(selected) < 4:
                    trial = selected + [eid]
                    if not _has_unique_conflict(base_targets + trial):
                        acq = economy.plan_loadout_acquisition(base_targets + trial, norm.owned_equips, norm.owned_items)
                        if acq.feasible and acq.gold_cost <= budget_limit:
                            h = _hero_for_loadout(weapon_id, trial, planned_talents, branch_key)
                            sc = evaluator.evaluate(h)
                            rk = evaluator.rank_key(sc, baseline_score)
                            if rk > evaluator.rank_key(cur_sc, baseline_score):
                                cand_t = (rk, -acq.gold_cost, trial, acq, sc)
                                if best_move is None or (cand_t[0], cand_t[1]) > (best_move[0], best_move[1]):
                                    best_move = cand_t
                        continue
                # If already at 4 slots OR conflicting with one existing accessory, try replacing that slot
                for idx in range(len(selected)):
                    rep = list(selected)
                    rep[idx] = eid
                    if _has_unique_conflict(base_targets + rep):
                        continue
                    acq = economy.plan_loadout_acquisition(base_targets + rep, norm.owned_equips, norm.owned_items)
                    if not acq.feasible or acq.gold_cost > budget_limit:
                        continue
                    h = _hero_for_loadout(weapon_id, rep, planned_talents, branch_key)
                    sc = evaluator.evaluate(h)
                    rk = evaluator.rank_key(sc, baseline_score)
                    cur_rk = evaluator.rank_key(cur_sc, baseline_score)
                    if rk > cur_rk or (rk == cur_rk and acq.gold_cost < cur_acq.gold_cost):
                        cand_t = (rk, -acq.gold_cost, rep, acq, sc)
                        if best_move is None or (cand_t[0], cand_t[1]) > (best_move[0], best_move[1]):
                            best_move = cand_t
            if best_move is None:
                break
            _, _, selected, cur_acq, cur_sc = best_move

        return selected, cur_acq

    _MAX_UNROLLED_SELL_STEPS = 32

    def _compute_minimal_sell_steps(
        rem_equips: Counter[int],
        shortfall: int,
    ) -> Optional[tuple[list[dict[str, Any]], int, int]]:
        """Sell minimal subset of genuinely owned valid unused equips (`equipPrice > 0`) in O(unique equips)."""
        if shortfall <= 0:
            return [], 0, 0
        # Unique sellable stacks: (is_weapon, unit_loss, -unit_refund, eid, price, avail_cnt)
        sellable: list[tuple[int, int, int, int, int, int]] = []
        for eid, cnt in sorted(rem_equips.items()):
            if cnt <= 0 or not _is_valid_story_equip(eid, economy.equips.get(eid)):
                continue
            price = economy.equip_price(eid)
            if price <= 0:
                continue
            refund = int(math.floor(price * ratio))
            if refund <= 0:
                continue
            loss = price - refund
            is_weapon = 1 if int((economy.equips.get(eid) or {}).get("equipType", 0)) == 10 else 0
            sellable.append((is_weapon, loss, -refund, eid, price, int(cnt)))
        if not sellable:
            return None

        def _greedy_pick(
            ordered: list[tuple[int, int, int, int, int, int]],
        ) -> Optional[tuple[list[dict[str, Any]], int, int, int]]:
            steps_s: list[dict[str, Any]] = []
            proceeds = 0
            lost = 0
            items_sold = 0
            pct = int(round(ratio * 100))
            for _, unit_loss, neg_refund, eid, price, avail_cnt in ordered:
                unit_refund = -neg_refund
                rem_shortfall = shortfall - proceeds
                if rem_shortfall <= 0:
                    break
                take = min(avail_cnt, (rem_shortfall + unit_refund - 1) // unit_refund)
                if take <= 0:
                    continue
                eq_name = economy.equip_name(eid)
                if take <= _MAX_UNROLLED_SELL_STEPS:
                    for _ in range(take):
                        steps_s.append(
                            {
                                "action": "sell_with_loss",
                                "equip_id": eid,
                                "equip_name": eq_name,
                                "from_equip_ids": [eid],
                                "formula_ids": [],
                                "gold_cost": 0,
                                "refund": unit_refund,
                                "gold_lost": unit_loss,
                                "reason": f"出售闲置装备（原价 {price}G，按 {pct}% 返还 {unit_refund}G，折价损失 {unit_loss}G）",
                            }
                        )
                else:
                    batch_refund = take * unit_refund
                    batch_loss = take * unit_loss
                    steps_s.append(
                        {
                            "action": "sell_with_loss",
                            "equip_id": eid,
                            "equip_name": eq_name,
                            "quantity": take,
                            "from_equip_ids": [eid],
                            "formula_ids": [],
                            "gold_cost": 0,
                            "refund": batch_refund,
                            "gold_lost": batch_loss,
                            "reason": (
                                f"批量出售 {take} 件闲置装备（单价 {price}G，按 {pct}% 共返还 "
                                f"{batch_refund}G，总折价损失 {batch_loss}G）"
                            ),
                        }
                    )
                proceeds += take * unit_refund
                lost += take * unit_loss
                items_sold += take
                if proceeds >= shortfall:
                    return steps_s, proceeds, lost, items_sold
            return None

        order_a = sorted(sellable, key=lambda x: (x[0], x[1], x[2], x[3]))
        order_b = sorted(sellable, key=lambda x: (x[2], x[0], x[1], x[3]))
        valid = [r for r in (_greedy_pick(order_a), _greedy_pick(order_b)) if r is not None]
        if not valid:
            return None
        valid.sort(key=lambda r: (r[2], r[3]))
        best_steps, best_proceeds, best_lost, _ = valid[0]
        return best_steps, best_proceeds, best_lost

    # 5. Stage 1: Collect distinct, strictly legal candidate equipment builds (before seed+food optimization)
    @dataclass
    class _EquipSeedCandidate:
        weapon_id: Optional[int]
        acc_ids: list[int]
        branch_key: tuple[int, int]
        acq: _AcquirePlan
        allow_sell: bool
        pre_score: _CombatScore

    pre_candidates: list[_EquipSeedCandidate] = []
    seen_pre: set[tuple[Optional[int], tuple[int, ...], bool]] = set()

    def _add_pre(wid: Optional[int], accs: list[int], acq: _AcquirePlan, allow_sell: bool) -> None:
        if not acq.feasible:
            return
        if wid is not None:
            we = economy.equips.get(wid)
            if not _is_valid_story_equip(wid, we) or int(we.get("equipType", 0)) != 10 or not _can_use_legendary(wid, planned_talents):
                return
        clean_accs = list(dict.fromkeys(accs))[:4]
        if any(
            not _is_valid_story_equip(aid, economy.equips.get(aid))
            or int(economy.equips[aid].get("equipType", 0)) != 11
            for aid in clean_accs
        ):
            return
        if _has_unique_conflict(([wid] if wid is not None else []) + clean_accs):
            return
        key = (wid, tuple(sorted(clean_accs)), allow_sell)
        if key in seen_pre:
            return
        seen_pre.add(key)
        bkey = _branch_for_weapon(wid)
        h = _hero_for_loadout(wid, clean_accs, planned_talents, bkey)
        sc = evaluator.evaluate(h)
        pre_candidates.append(_EquipSeedCandidate(wid, clean_accs, bkey, acq, allow_sell, sc))

    # Always include all maximal legal de-conflicted subsets of current gear (seed-heavy baseline)
    for sub_accs in legal_cur_acc_subsets:
        sub_targets = ([cur_weapon_id] if cur_weapon_id is not None else []) + sub_accs
        sub_acq0 = economy.plan_loadout_acquisition(sub_targets, norm.owned_equips, norm.owned_items)
        _add_pre(cur_weapon_id, sub_accs, sub_acq0, allow_sell=False)
        if max_possible_sell > 0:
            _add_pre(cur_weapon_id, sub_accs, sub_acq0, allow_sell=True)
    initial_pre_count = len(pre_candidates)

    for wid in selected_weapons:
        bkey = _branch_for_weapon(wid)
        accs_own, acq_own = _greedy_fill_accessories(wid, norm.starting_gold, bkey, owned_only=True)
        if acq_own.feasible and acq_own.gold_cost <= norm.starting_gold:
            _add_pre(wid, accs_own, acq_own, allow_sell=False)

        accs_no_sell, acq_no_sell = _greedy_fill_accessories(wid, norm.starting_gold, bkey, owned_only=False)
        if acq_no_sell.feasible and acq_no_sell.gold_cost <= norm.starting_gold:
            _add_pre(wid, accs_no_sell, acq_no_sell, allow_sell=False)

        if max_possible_sell > 0:
            accs_sell, acq_sell = _greedy_fill_accessories(wid, max_total_budget, bkey, owned_only=False)
            if acq_sell.feasible and acq_sell.gold_cost <= max_total_budget:
                _add_pre(wid, accs_sell, acq_sell, allow_sell=True)
            accs_own_sell, acq_own_sell = _greedy_fill_accessories(wid, max_total_budget, bkey, owned_only=True)
            if acq_own_sell.feasible and acq_own_sell.gold_cost <= max_total_budget:
                _add_pre(wid, accs_own_sell, acq_own_sell, allow_sell=True)

    # Select top diverse finalists for Stage 2 full Seed + Food optimization:
    # - Legal starting gear subsets (zero-sale & with-sale)
    # - Top 3 zero-sale builds by combat score + top 2 cheap zero-sale builds (more gold left for seeds!)
    # - Top 3 with-sale builds by combat score
    finalists: list[_EquipSeedCandidate] = []
    seen_fin: set[tuple[Optional[int], tuple[int, ...], bool]] = set()

    def _keep_fin(c: _EquipSeedCandidate) -> None:
        k = (c.weapon_id, tuple(sorted(c.acc_ids)), c.allow_sell)
        if k not in seen_fin:
            seen_fin.add(k)
            finalists.append(c)

    for c in pre_candidates[: max(2, initial_pre_count)]:
        _keep_fin(c)
    zero_pre = sorted(
        [c for c in pre_candidates if not c.allow_sell],
        key=lambda c: (evaluator.rank_key(c.pre_score, baseline_score), -c.acq.gold_cost),
        reverse=True,
    )
    for c in zero_pre[:3]:
        _keep_fin(c)
        if max_possible_sell > 0 and any(
            cnt > 0 and _is_valid_story_equip(eid, economy.equips.get(eid)) and economy.equip_price(eid) > 0
            for eid, cnt in c.acq.rem_equips.items()
        ):
            _keep_fin(
                _EquipSeedCandidate(c.weapon_id, list(c.acc_ids), c.branch_key, c.acq, True, c.pre_score)
            )
    # Also keep best low-spend zero-sale build (e.g., 0-gold recast + owned accs) so seed-heavy wins when optimal
    zero_cheap = sorted(
        [c for c in pre_candidates if not c.allow_sell and c.acq.gold_cost <= norm.starting_gold // 2],
        key=lambda c: (evaluator.rank_key(c.pre_score, baseline_score), -c.acq.gold_cost),
        reverse=True,
    )
    for c in zero_cheap[:2]:
        _keep_fin(c)

    sale_pre = sorted(
        [c for c in pre_candidates if c.allow_sell],
        key=lambda c: (evaluator.rank_key(c.pre_score, baseline_score), -c.acq.gold_cost),
        reverse=True,
    )
    for c in sale_pre[:3]:
        _keep_fin(c)

    # 6. Stage 2: Full joint Seed + Food optimization on finalists
    @dataclass
    class _CandidateResult:
        weapon_id: Optional[int]
        acc_ids: list[int]
        branch_key: tuple[int, int]
        craft_steps: list[dict[str, Any]]
        sell_steps: list[dict[str, Any]]
        seed_purchases: list[dict[str, Any]]
        food_buffs: list[dict[str, Any]]
        equip_gold: int
        seed_gold: int
        food_gold: int
        sell_proceeds: int
        sell_gold_lost: int
        score: _CombatScore
        hp_saved: int

    candidates: list[_CandidateResult] = []
    for fin in finalists:
        if fin.allow_sell:
            max_rem_sell = sum(
                int(math.floor(economy.equip_price(eid) * ratio)) * cnt
                for eid, cnt in fin.acq.rem_equips.items()
                if cnt > 0 and _is_valid_story_equip(eid, economy.equips.get(eid)) and economy.equip_price(eid) > 0
            )
            avail_cap = norm.starting_gold + max_rem_sell
        else:
            avail_cap = norm.starting_gold
        if fin.acq.gold_cost > avail_cap:
            continue

        rem_for_consumables = avail_cap - fin.acq.gold_cost
        hero_eq = _hero_for_loadout(fin.weapon_id, fin.acc_ids, planned_talents, fin.branch_key)
        hero_eq_nw = (
            _hero_for_loadout(fin.weapon_id, fin.acc_ids, planned_talents, fin.branch_key, suppress_weiya=True)
            if "威压" in hero_eq.active_branches
            else None
        )
        final_hero, seed_buys, foods, seed_gold, food_gold, upfront_hp = _optimize_seeds_and_food(
            hero_eq,
            rem_for_consumables,
            fin.acq.rem_items,
            economy,
            evaluator,
            baseline_score,
            db,
            hero_no_weiya=hero_eq_nw,
        )
        total_needed = fin.acq.gold_cost + seed_gold + food_gold
        shortfall = max(0, total_needed - norm.starting_gold)

        if shortfall > 0:
            if not fin.allow_sell:
                continue
            sell_res = _compute_minimal_sell_steps(fin.acq.rem_equips, shortfall)
            if sell_res is None:
                continue
            sell_steps, sell_proceeds, sell_lost = sell_res
        else:
            sell_steps, sell_proceeds, sell_lost = [], 0, 0

        final_score = evaluator.evaluate(final_hero, upfront_hp_cost=upfront_hp)
        hp_saved = evaluator.compare_hp_saved(baseline_score, final_score)
        candidates.append(
            _CandidateResult(
                weapon_id=fin.weapon_id,
                acc_ids=list(fin.acc_ids),
                branch_key=fin.branch_key,
                craft_steps=list(fin.acq.steps),
                sell_steps=sell_steps,
                seed_purchases=seed_buys,
                food_buffs=foods,
                equip_gold=fin.acq.gold_cost,
                seed_gold=seed_gold,
                food_gold=food_gold,
                sell_proceeds=sell_proceeds,
                sell_gold_lost=sell_lost,
                score=final_score,
                hp_saved=hp_saved,
            )
        )

    # 7. Pick winning candidate with strict sell-loss discipline & non-saturating `-total_loss` ranking
    zero_sale_cands = [c for c in candidates if c.sell_gold_lost == 0]
    with_sale_cands = [c for c in candidates if c.sell_gold_lost > 0]

    def _cand_sort_key(c: _CandidateResult) -> tuple[int, int, int, int, int, int, int, int, int]:
        zero_win_power = c.score.combat_power if (c.score.winnable_count == 0 and len(profiles) > 0) else 0
        return (
            c.score.winnable_count,
            -c.score.total_loss,
            c.hp_saved,
            c.score.survivable_count,
            zero_win_power,
            -c.sell_gold_lost,
            -(c.equip_gold + c.seed_gold + c.food_gold),
            c.score.combat_power,
            c.score.max_hp,
        )

    best_zero = max(zero_sale_cands, key=_cand_sort_key) if zero_sale_cands else None
    best_sale = max(with_sale_cands, key=_cand_sort_key) if with_sale_cands else None

    if best_zero is None and best_sale is None:
        winner = _CandidateResult(
            weapon_id=cur_weapon_id,
            acc_ids=list(cur_acc_ids),
            branch_key=_branch_for_weapon(cur_weapon_id),
            craft_steps=[],
            sell_steps=[],
            seed_purchases=[],
            food_buffs=[],
            equip_gold=0,
            seed_gold=0,
            food_gold=0,
            sell_proceeds=0,
            sell_gold_lost=0,
            score=baseline_score,
            hp_saved=0,
        )
    elif best_zero is None:
        winner = best_sale  # type: ignore[assignment]
    elif best_sale is None:
        winner = best_zero
    else:
        sale_beats_zero = (
            best_sale.score.winnable_count > best_zero.score.winnable_count
            or (
                best_sale.score.winnable_count == best_zero.score.winnable_count
                and best_sale.score.winnable_count > 0
                and (
                    best_sale.score.total_loss < best_zero.score.total_loss
                    or (
                        best_sale.score.total_loss == best_zero.score.total_loss
                        and (
                            best_sale.hp_saved > best_zero.hp_saved
                            or (
                                best_sale.hp_saved == best_zero.hp_saved
                                and best_sale.score.survivable_count > best_zero.score.survivable_count
                            )
                        )
                    )
                )
            )
        )
        winner = best_sale if sale_beats_zero else best_zero

    # 8. Finalize talent allocation aligned to the winning equipment loadout
    win_eids = ([winner.weapon_id] if winner.weapon_id is not None else []) + list(winner.acc_ids)
    win_has_blood = any(9 in ((economy.equips.get(eid) or {}).get("equipLabel") or ()) for eid in win_eids)
    win_branch_pref = (
        _AWAKENING_TO_BRANCH[_LEGENDARY_WEAPON_TO_AWAKENING[winner.weapon_id]]
        if winner.weapon_id in _LEGENDARY_WEAPON_TO_AWAKENING
        else winner.branch_key
    )
    final_talents, final_talent_allocs, final_warnings = _plan_talents(
        norm.talents,
        norm.available_tp,
        talents_codex,
        preferred_branch=win_branch_pref,
        map_has_mediocrity_evil=map_has_mediocrity_evil,
        has_blood_equips=win_has_blood,
        has_allies=has_allies,
    )
    # Post-Stage-8 consistency guard: legendary weapon MUST have its required Awakening mastered (>= 2)
    if winner.weapon_id in _LEGENDARY_WEAPON_TO_AWAKENING:
        req_aw = _LEGENDARY_WEAPON_TO_AWAKENING[winner.weapon_id]
        if int(final_talents.get(req_aw, 0)) < 2:
            final_talents, final_talent_allocs, final_warnings = _plan_talents(
                norm.talents,
                norm.available_tp,
                talents_codex,
                preferred_branch=_AWAKENING_TO_BRANCH[req_aw],
                map_has_mediocrity_evil=map_has_mediocrity_evil,
                has_blood_equips=False,
                has_allies=has_allies,
            )
        if int(final_talents.get(req_aw, 0)) < 2:
            raise RuntimeError(
                f"Legendary weapon {winner.weapon_id} selected without mastered Awakening {req_aw}"
            )

    final_branch = _resolve_branch(winner.weapon_id, final_talents, winner.branch_key)
    final_hero_pre = _hero_for_loadout(winner.weapon_id, winner.acc_ids, final_talents, final_branch)
    final_hero_pre_nw = (
        _hero_for_loadout(winner.weapon_id, winner.acc_ids, final_talents, final_branch, suppress_weiya=True)
        if "威压" in final_hero_pre.active_branches
        else None
    )
    for sp in winner.seed_purchases:
        sid = int(sp["item_id"])
        for _ in range(int(sp["count"])):
            final_hero_pre, delta = apply_ability_seed(final_hero_pre, sid, db)
            if sp["stat"] == "max_hp" and delta.get("max_hp", 0) > 0:
                final_hero_pre = replace(final_hero_pre, hp=final_hero_pre.hp + int(delta["max_hp"]))
            if final_hero_pre_nw is not None:
                final_hero_pre_nw, nw_delta = apply_ability_seed(final_hero_pre_nw, sid, db)
                if sp["stat"] == "max_hp" and nw_delta.get("max_hp", 0) > 0:
                    final_hero_pre_nw = replace(
                        final_hero_pre_nw, hp=final_hero_pre_nw.hp + int(nw_delta["max_hp"])
                    )
    final_food_ids = [int(f["item_id"]) for f in winner.food_buffs]
    final_hero, final_upfront = _apply_foods_with_branch_check(
        final_hero_pre, final_food_ids, hero_pre_food_no_weiya=final_hero_pre_nw
    )
    final_score = evaluator.evaluate(final_hero, upfront_hp_cost=final_upfront)
    projected_hp_saved = max(0, evaluator.compare_hp_saved(baseline_score, final_score))

    # 9. Assemble warnings
    warnings = list(input_sanitization_warnings) + list(final_warnings)
    for s in winner.sell_steps:
        eid = int(s["equip_id"])
        e = economy.equips.get(eid) or {}
        if int(e.get("equipType", 0)) == 10:
            qty = int(s.get("quantity", 1) or 1)
            qty_suffix = f" x{qty}" if qty > 1 else ""
            w_lv = int(e.get("equipLevel", 1) or 1)
            if w_lv >= 3:
                warnings.append(
                    f"出售高阶武器【{s['equip_name']}{qty_suffix}】产生 {s['gold_lost']}G 折价损失"
                    f"（按 {int(round(ratio * 100))}% 返还 {s['refund']}G）；3阶及以上武器无法免费重铸，"
                    f"请确认换线收益大于折价损失。"
                )
            else:
                warnings.append(
                    f"出售武器【{s['equip_name']}{qty_suffix}】产生 {s['gold_lost']}G 折价损失"
                    f"（按 {int(round(ratio * 100))}% 返还 {s['refund']}G）；优先考虑无损升级或0金币重铸。"
                )

    if win_has_blood:
        btid = _BRANCH_INFO[winner.branch_key]["blood_talent"]
        bname = _BRANCH_INFO[winner.branch_key]["name"]
        bt_name = str((talents_codex.get(str(btid)) or {}).get("talentName") or f"Talent#{btid}")
        any_blood_mastered = any(
            int(final_talents.get(info["blood_talent"], 0)) >= 2 for info in _BRANCH_INFO.values()
        )
        if not any_blood_mastered:
            warnings.append(
                f"当前推荐配装包含【血族】装备，但尚未精通对应分支阶级3激活天赋（{bname}线：{bt_name}，ID={btid}），"
                f"建议优先点满该天赋以激活【血族】词条。"
            )

    if cur_weapon_id is not None and winner.weapon_id == cur_weapon_id:
        cw = economy.equips.get(cur_weapon_id) or {}
        if int(cw.get("equipLevel", 1) or 1) >= 3 and economy.equip_price(cur_weapon_id) > 0:
            sell_loss_example = economy.equip_price(cur_weapon_id) - int(math.floor(economy.equip_price(cur_weapon_id) * ratio))
            if sell_loss_example > 0 and not any("折价" in w for w in warnings):
                warnings.append(
                    f"已保留高阶武器【{economy.equip_name(cur_weapon_id)}】避免直接出售换线产生 {sell_loss_example}G 折价损失。"
                )

    # 10. Build final structured outputs and verify invariants
    all_steps = list(winner.sell_steps) + list(winner.craft_steps)
    craft_step_actions_by_eid = {int(s["equip_id"]): str(s["action"]) for s in winner.craft_steps}

    def _source_for_eid(eid: int) -> str:
        act = craft_step_actions_by_eid.get(eid)
        return act if act is not None else "owned"

    rec_weapon = (
        _equip_item_summary(winner.weapon_id, economy, db, source=_source_for_eid(winner.weapon_id))
        if winner.weapon_id is not None
        else {}
    )
    rec_accessories = [
        _equip_item_summary(eid, economy, db, source=_source_for_eid(eid))
        for eid in winner.acc_ids[:4]
    ]

    final_ids = ([winner.weapon_id] if winner.weapon_id is not None else []) + [a["equip_id"] for a in rec_accessories]
    conflicts = find_unique_equip_conflicts(final_ids, db)
    if conflicts:
        kept: list[dict[str, Any]] = []
        seen_cats: set[str] = set(get_equip_unique_categories(winner.weapon_id, db)) if winner.weapon_id else set()
        for acc in rec_accessories:
            cats = set(get_equip_unique_categories(acc["equip_id"], db))
            if cats & seen_cats:
                continue
            seen_cats |= cats
            kept.append(acc)
        rec_accessories = kept

    available_budget = norm.starting_gold + winner.sell_proceeds
    total_spent = winner.equip_gold + winner.seed_gold + winner.food_gold
    remaining_gold = available_budget - total_spent

    gold_budget_breakdown = {
        "starting_gold": int(norm.starting_gold),
        "sell_proceeds": int(winner.sell_proceeds),
        "sell_gold_lost": int(winner.sell_gold_lost),
        "available_budget": int(available_budget),
        "equipment_gold_spent": int(winner.equip_gold),
        "ability_seeds_gold_spent": int(winner.seed_gold),
        "food_buffs_gold_spent": int(winner.food_gold),
        "total_spent": int(total_spent),
        "remaining_gold": int(remaining_gold),
        "sell_refund_ratio": float(ratio),
    }

    return StoryBuildPlan(
        target_map_id=canonical_map_id,
        sell_refund_ratio=float(ratio),
        recommended_weapon=rec_weapon,
        recommended_accessories=rec_accessories,
        craft_or_reforge_steps=all_steps,
        food_buffs=winner.food_buffs,
        talent_allocations=final_talent_allocs,
        ability_seed_purchases=winner.seed_purchases,
        gold_budget_breakdown=gold_budget_breakdown,
        projected_hp_saved=int(projected_hp_saved),
        warnings=warnings,
    )

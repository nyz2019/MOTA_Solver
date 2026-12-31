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

from dataclasses import dataclass, replace
import math
from typing import Any, Optional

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
})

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
class RoomCombatContext:
    """Room-wide dynamic combat modifiers derived from alive/dead monsters in the room."""

    aura_max_hp_bonus: float = 0.0
    aura_atk_bonus: float = 0.0
    alive_remnants: int = 0
    remnant_kills_on_map: int = 0
    alive_ice_elements: int = 0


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
    """Normalize percentage values: `25` -> `0.25`, `0.25` -> `0.25`."""
    return val / 100.0 if abs(val) > 2.0 else val


def _parse_skill_float(param: Any, default: float = 0.0) -> float:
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
                mods["lifesteal"] += _norm_ratio(fval)
            elif ku == "HPGETRAT":
                mods["hp_get_pct"] += fval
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
) -> HeroEffectiveStats:
    """Compute effective hero stats by combining live save base stats with equipped codex bonuses."""
    equips_codex = db.get_codex("equips").get("entries", {})
    active_equip = override_equip if override_equip is not None else snapshot.equip
    bonus, mods = compute_equip_modifiers(active_equip, equips_codex)
    st = snapshot.stats

    base_atk = int(st.get("atk", 0))
    base_def = int(st.get("def", 0))
    base_mdef = int(st.get("mdef", 0))
    base_spd = int(st.get("spd", 0))
    base_max_hp = int(st.get("max_hp", 0))

    eff_atk = max(0, int(math.floor((base_atk + bonus["atk"]) * max(0.05, 1.0 + mods["atk_pct"]) + 1e-9)))
    eff_def = max(0, int(math.floor((base_def + bonus["def"]) * max(0.05, 1.0 + mods["def_pct"]) + 1e-9)))
    eff_mdef = max(0, int(math.floor((base_mdef + bonus["mdef"]) * max(0.05, 1.0 + mods["mdef_pct"]) + 1e-9)))
    eff_spd = max(1, int(math.floor((base_spd + bonus["spd"]) * max(0.05, 1.0 + mods["spd_pct"]) + 1e-9)))
    max_hp = max(1, int(math.floor((base_max_hp + bonus["max_hp"]) * max(0.05, 1.0 + mods["max_hp_pct"]) + 1e-9))) if base_max_hp > 0 else 0
    max_mp = int(st.get("max_mp", 0)) + bonus["max_mp"]
    raw_hp = int(st.get("hp", 0))
    # Preserve overheal HP from live saves (e.g., C4/C5/C6 start with HP > max_hp)
    hp = raw_hp
    mp = int(st.get("mp", 0))

    has_q = ("10002" in snapshot.skills) or ("10002" in snapshot.skills_ready)
    active_skills = tuple(dict.fromkeys([*snapshot.skills_ready, *snapshot.skills]))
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
    )


def get_level_entry(level: int, db: ScarletDatabase) -> Optional[dict[str, Any]]:
    levels = db.get_codex("levels").get("entries", {})
    entry = levels.get(str(level))
    return entry if isinstance(entry, dict) else None


def forecast_next_level(hero: HeroEffectiveStats, db: ScarletDatabase) -> dict[str, Any]:
    """Return EXP needed for next level and the exact stat gains upon leveling up."""
    entry = get_level_entry(hero.level, db)
    if entry is None:
        return {"at_max_level": True, "exp_to_next": 0, "gains": {}}
    exp_max = int(entry.get("expmax", 0) or 0)
    if exp_max <= 0:
        return {"at_max_level": True, "exp_to_next": 0, "gains": {}}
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
        "current_level": hero.level,
        "next_level": hero.level + 1,
        "exp_current": hero.exp,
        "exp_max": exp_max,
        "exp_to_next": needed,
        "gains": gains,
    }


def apply_exp_gain(hero: HeroEffectiveStats, exp_gain: int, db: ScarletDatabase) -> tuple[HeroEffectiveStats, int]:
    """Simulate EXP gain and any resulting immediate level-ups."""
    if exp_gain <= 0:
        return hero, 0
    cur = hero
    new_exp = cur.exp + exp_gain
    levels_gained = 0
    while True:
        entry = get_level_entry(cur.level, db)
        if entry is None:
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
        cur = replace(
            cur,
            level=cur.level + 1,
            atk=cur.atk + atk_up,
            defense=cur.defense + def_up,
            mdef=cur.mdef + mdef_up,
            spd=cur.spd + spd_up,
            max_hp=cur.max_hp + hp_up,
            hp=cur.hp + hp_up,
            base_atk=cur.base_atk + atk_up,
            base_def=cur.base_def + def_up,
            base_mdef=cur.base_mdef + mdef_up,
            base_spd=cur.base_spd + spd_up,
        )
        levels_gained += 1
    return replace(cur, exp=new_exp), levels_gained


def is_remnant_enemy(monster: dict[str, Any], enemies_codex: Optional[dict[str, Any]] = None) -> bool:
    """Return True if the monster carries the 【遗骸】 tag (`enemyType` 11 or name contains 遗骸)."""
    name = str(monster.get("name") or "")
    if "遗骸" in name:
        return True
    if enemies_codex:
        entry = enemies_codex.get(str(monster.get("enemy_id", "")))
        if isinstance(entry, dict):
            etypes = entry.get("enemyType") or ()
            if 11 in etypes:
                return True
    return False


def is_ice_element_enemy(monster: dict[str, Any], enemies_codex: Optional[dict[str, Any]] = None) -> bool:
    """Return True if the monster carries the 【冰元素】 tag (`enemyType` 13 or 14)."""
    if enemies_codex:
        entry = enemies_codex.get(str(monster.get("enemy_id", "")))
        if isinstance(entry, dict):
            etypes = entry.get("enemyType") or ()
            if 13 in etypes or 14 in etypes:
                return True
    name = str(monster.get("name") or "")
    return any(tok in name for tok in ("坚冰", "冰凌", "冰之妖精", "雪人", "踏雪", "冰风"))


def compute_room_combat_context(
    room: ResidualRoomState,
    static_room: Optional[dict[str, Any]] = None,
    enemies_codex: Optional[dict[str, Any]] = None,
) -> RoomCombatContext:
    """Compute room-wide auras (`不屈号令`, `愤怒之火`) and tribe counts (`遗骸`, `冰元素`)."""
    hp_aura_by_name: dict[str, float] = {}
    atk_aura_by_name: dict[str, float] = {}
    alive_remnants = 0
    alive_ice = 0

    for m in room.monsters:
        skills = m.get("skills") or {}
        key = str(m.get("name") or m.get("enemy_id") or "")
        if "不屈号令" in skills:
            val = _norm_ratio(_parse_skill_float(skills["不屈号令"], 0.50))
            hp_aura_by_name[key] = max(hp_aura_by_name.get(key, 0.0), val)
        if "愤怒之火" in skills:
            val = _norm_ratio(_parse_skill_float(skills["愤怒之火"], 0.15))
            atk_aura_by_name[key] = max(atk_aura_by_name.get(key, 0.0), val)
        if is_remnant_enemy(m, enemies_codex):
            alive_remnants += 1
        if is_ice_element_enemy(m, enemies_codex):
            alive_ice += 1

    remnant_kills = 0
    if static_room is not None:
        alive_events = {str(m.get("event") or "") for m in room.monsters}
        for m in static_room.get("monsters", ()):
            if m.get("easy_only"):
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
            enemy["swagger_ratio"] = _norm_ratio(_parse_skill_float(skills["虚张声势"], 0.30))
        if "淬火之刃" in skills:
            enemy["quench_bonus"] = int(_parse_skill_float(skills["淬火之刃"], 5.0))
        if "迅翼追击" in skills:
            enemy["swift_wing_ratio"] = _norm_ratio(_parse_skill_float(skills["迅翼追击"], 0.20))
        if "枯朽腐骨" in skills:
            enemy["kuxiu_ratio"] = _norm_ratio(_parse_skill_float(skills["枯朽腐骨"], 0.25))
        if "荆棘环身" in skills:
            enemy["thorns_ratio"] = _norm_ratio(_parse_skill_float(skills["荆棘环身"], 0.25))
        if "撕咬" in skills:
            enemy["bite_ratio"] = _norm_ratio(_parse_skill_float(skills["撕咬"], 0.20))
        if "以太秘剑" in skills:
            enemy["ether_blade_ratio"] = _norm_ratio(_parse_skill_float(skills["以太秘剑"], 0.50))
        if "爆裂化合物" in skills:
            m_pct, stun = _parse_skill_parts(skills["爆裂化合物"], (100.0, 2.0))
            enemy["burst_mult"] = _norm_ratio(m_pct)
            enemy["burst_stun"] = int(stun)
        if "焰火飞星" in skills:
            chg, m_pct = _parse_skill_parts(skills["焰火飞星"], (4.0, 600.0))
            enemy["firestar_charge"] = max(1, int(chg))
            enemy["firestar_mult"] = m_pct / 100.0 if m_pct > 20.0 else m_pct
        if "盾牌格挡" in skills:
            flat_b, def_pct = _parse_skill_parts(skills["盾牌格挡"], (3.0, 25.0))
            enemy["shield_block_flat"] = flat_b
            enemy["shield_block_def_ratio"] = _norm_ratio(def_pct)
    return enemy, unverified, hazards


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
    hero_shield_effect_mult: float = 1.0,
    hero_lifesteal: float = 0.0,
    max_turns: int = 50000,
) -> Optional[int]:
    """Universal tick-by-tick ATB combat simulator covering C1–C6 and Main/Side traits.

    Delegates directly to `simulate_cradle_battle` when only C1-Relic traits and
    baseline hero multipliers are active, guaranteeing 0.0 drift with C1 verification.
    """
    traits = set(enemy.get("traits") or ())
    if "长河虚像" in traits:
        return None

    uses_only_cradle = (
        traits.issubset(VERIFIED_CRADLE_TRAITS | PURE_OVERWORLD_TAGS | OVERWORLD_HAZARD_SKILLS)
        and aura_atk_bonus == 0.0
        and hero_phys_res == 0.0
        and hero_mag_res == 0.0
        and hero_phys_dmg_mult == 1.0
        and hero_shield_effect_mult == 1.0
        and hero_lifesteal == 0.0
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

    # 共亡协志: per alive 【遗骸】 on map -> +flat ATK, +pct HP
    co_death_atk = 0
    co_death_hp_bonus = 0.0
    if "共亡协志" in traits and alive_remnants_on_map > 0:
        atk_per, hp_pct = _parse_skill_parts(skills.get("共亡协志"), (2.0, 20.0))
        co_death_atk = int(atk_per * alive_remnants_on_map)
        co_death_hp_bonus = _norm_ratio(hp_pct) * alive_remnants_on_map

    # 坍雪寒裘: per alive 【冰元素】 on map -> +flat ATK
    snow_atk = 0
    if "坍雪寒裘" in traits and alive_ice_on_map > 0:
        snow_per = _parse_skill_float(skills.get("坍雪寒裘"), 5.0)
        snow_atk = int(snow_per * alive_ice_on_map)

    eff_max_hp = float(base_max_hp) * (1.0 + aura_max_hp_bonus + co_death_hp_bonus)
    cur_enemy_hp = float(eff_max_hp if enemy_hp is None else enemy_hp)
    if cur_enemy_hp <= 0.0:
        return 0

    e_base_atk = int(enemy["attack"]) + co_death_atk + snow_atk
    e_base_def = int(enemy["defense"])
    e_base_spd = max(1, int(enemy.get("speed", 5)))
    h_spd = max(1, int(hero_speed))

    # Pre-battle multiplicative modifiers
    atk_rate = 1.0 + aura_atk_bonus
    def_rate = 1.0
    spd_rate = 1.0
    spd_flat_bonus = 0

    if "虚张声势" in traits and cur_enemy_hp >= eff_max_hp - 1e-9:
        atk_rate += float(_enemy_param(enemy, "swagger_ratio", 0.30))
    if "敲骨吸髓" in traits and remnant_kills_on_map > 0:
        atk_rate += remnant_kills_on_map * float(_enemy_param(enemy, "bone_harvest_ratio", 0.10))
    if "速战固守" in traits:
        r = _norm_ratio(_parse_skill_float(skills.get("速战固守"), 15.0))
        atk_rate += r
        spd_rate += r
    if "暴怒" in traits and cur_enemy_hp < eff_max_hp - 1e-9:
        a_pct, s_add, d_pct = _parse_skill_parts(skills.get("暴怒"), (10.0, 25.0, 10.0))
        atk_rate += _norm_ratio(a_pct)
        spd_flat_bonus += int(s_add)
        def_rate = max(0.0, def_rate - _norm_ratio(d_pct))

    # Enemy MP & active/instant skill specs
    e_mp = int(_enemy_param(enemy, "mp", 0))

    # Instant pre-battle buffs (cost MP if specified in codex)
    if "勇气之拳" in traits and e_mp >= 1:
        e_mp -= 1
        atk_rate += _norm_ratio(_parse_skill_float(skills.get("勇气之拳"), 25.0))
    if "光之心" in traits and e_mp >= 1:
        e_mp -= 1
        def_rate += _norm_ratio(_parse_skill_float(skills.get("光之心"), 15.0))

    eff_hero_shield = float(hero_shield) * hero_shield_effect_mult
    if "奥能净化" in traits:
        strip_ratio = _norm_ratio(_parse_skill_float(skills.get("奥能净化"), 50.0))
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
    hero_stun = 0
    hero_disarm = 0
    hero_disarm_dmg = 0.0
    hero_damage_taken = 0.0
    hero_no_heal = "无心无血" in traits

    # First-strike phase skills (`威吓`, `招牌技`)
    if "威吓" in traits:
        hero_dmg_taken_mult += _norm_ratio(_parse_skill_float(skills.get("威吓"), 20.0))
    if "招牌技" in traits and e_mp >= 4:
        e_mp -= 4
        sig_pct, sig_stun = _parse_skill_parts(skills.get("招牌技"), (400.0, 1.0))
        sig_mult = sig_pct / 100.0 if sig_pct > 20.0 else sig_pct
        hero_damage_taken += (cur_e_atk * sig_mult) * max(0.0, 1.0 - cur_hero_mag_res) * hero_dmg_taken_mult
        hero_stun += int(sig_stun)

    # 猩红诅咒: hero's first N actions hit self for Y% ATK
    curse_left = 0
    curse_mult = 0.0
    if "猩红诅咒" in traits:
        c_cnt, c_pct = _parse_skill_parts(skills.get("猩红诅咒"), (1.0, 100.0))
        curse_left = int(c_cnt)
        curse_mult = c_pct / 100.0 if c_pct > 10.0 else c_pct

    # Passive flags & parameters
    has_shield_block = "盾牌格挡" in traits
    sb_flat = float(_enemy_param(enemy, "shield_block_flat", 3.0))
    sb_def_ratio = float(_enemy_param(enemy, "shield_block_def_ratio", 0.25))

    has_holy_block = "圣盾格挡" in traits
    hb_flat, hb_pct = _parse_skill_parts(skills.get("圣盾格挡"), (20.0, 10.0)) if has_holy_block else (0.0, 0.0)
    hb_def_ratio = _norm_ratio(hb_pct)

    has_scale_armor = "护身鳞甲" in traits
    sa_flat, sa_pct = _parse_skill_parts(skills.get("护身鳞甲"), (15.0, 1.0)) if has_scale_armor else (0.0, 0.0)
    sa_def_ratio = _norm_ratio(sa_pct)

    has_emerg_block = "紧急格挡" in traits
    emerg_ratio = _norm_ratio(_parse_skill_float(skills.get("紧急格挡"), 50.0)) if has_emerg_block else 0.0
    emerg_triggered = False
    enemy_shield = 0.0

    has_pride = "勇者骄傲" in traits
    pride_ratio = _norm_ratio(_parse_skill_float(skills.get("勇者骄傲"), 25.0)) if has_pride else 0.0
    pride_triggered = False

    has_thorns = "荆棘环身" in traits
    thorns_ratio = float(_enemy_param(enemy, "thorns_ratio", 0.25))
    has_counter = "反击风暴" in traits
    counter_ratio = _norm_ratio(_parse_skill_float(skills.get("反击风暴"), 15.0)) if has_counter else 0.0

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
    shred_flat, shred_pct = _parse_skill_parts(skills.get("裂甲打击"), (2.0, 5.0)) if has_shred else (0.0, 0.0)
    shred_ratio = _norm_ratio(shred_pct)
    has_fire_strike = "烈火强袭" in traits
    fs_mult, fs_res_drop = _parse_skill_parts(skills.get("烈火强袭"), (2.0, 5.0)) if has_fire_strike else (1.0, 0.0)
    fs_used = False
    has_steel_crit = "钢刃流火" in traits
    sc_every, sc_pct = _parse_skill_parts(skills.get("钢刃流火"), (3.0, 300.0)) if has_steel_crit else (0.0, 100.0)
    sc_every_int = max(1, int(sc_every))
    sc_mult = sc_pct / 100.0 if sc_pct > 20.0 else sc_pct
    sc_counter = 0

    enemy_lifesteal = _norm_ratio(_parse_skill_float(skills.get("嗜血"), 20.0)) if "嗜血" in traits else 0.0
    frenzy_turns = 0
    frenzy_ls = 0.0
    if "不洁狂热" in traits and e_mp >= 1:
        e_mp -= 1
        ft, fls = _parse_skill_parts(skills.get("不洁狂热"), (10.0, 30.0))
        frenzy_turns = int(ft)
        frenzy_ls = fls / 100.0 if fls > 5.0 else fls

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
    magma_chg, magma_pct, magma_pr, magma_mr = (
        _parse_skill_parts(skills.get("岩浆迸发"), (3.0, 300.0, 5.0, 5.0)) if has_magma else (0.0, 0.0, 0.0, 0.0)
    )
    has_avalanche = "雪崩" in traits
    ava_chg, ava_pct, ava_spd = (
        _parse_skill_parts(skills.get("雪崩"), (3.0, 400.0, 10.0)) if has_avalanche else (0.0, 0.0, 0.0)
    )
    has_freeze = "冰封禁制" in traits
    frz_turns, frz_dmg = _parse_skill_parts(skills.get("冰封禁制"), (3.0, 250.0)) if has_freeze else (0.0, 0.0)
    freeze_uses = 3 if has_freeze else 0

    has_poison = "腐蚀之毒" in traits
    poi_dmg, poi_pr = _parse_skill_parts(skills.get("腐蚀之毒"), (1000.0, 10.0)) if has_poison else (0.0, 0.0)
    poison_uses = 3 if has_poison else 0

    has_quick_shield = "速效坚盾" in traits
    qs_ratio = _norm_ratio(_parse_skill_float(skills.get("速效坚盾"), 30.0)) if has_quick_shield else 0.0
    qs_uses = 2 if has_quick_shield else 0

    has_mana_bolt = "法力飞弹" in traits
    mb_pct = _parse_skill_float(skills.get("法力飞弹"), 150.0) if has_mana_bolt else 0.0
    mb_mult = mb_pct / 100.0 if mb_pct > 20.0 else mb_pct

    has_sat_charge = "饱和充能" in traits
    sat_pct = _parse_skill_float(skills.get("饱和充能"), 200.0) if has_sat_charge else 0.0
    sat_mult = sat_pct / 100.0 if sat_pct > 20.0 else sat_pct

    # Active charge state: (kind, remaining_ticks)
    cast_kind = ""
    cast_remaining = 0

    def _hero_hit_damage() -> float:
        raw = float(hero_atk - cur_e_def)
        if raw <= 1e-11:
            return 0.0
        if has_shield_block:
            raw = max(0.0, raw - (sb_flat + cur_e_def * sb_def_ratio))
        if has_holy_block:
            raw = max(0.0, raw - (hb_flat + cur_e_def * hb_def_ratio))
        dmg = raw * hero_phys_dmg_mult * max(0.0, 1.0 - enemy_phys_res)
        if has_scale_armor:
            dmg = max(0.0, dmg - (sa_flat + cur_e_def * sa_def_ratio))
        return max(0.0, dmg)

    if _hero_hit_damage() <= 1e-11 and not has_hellfire:
        return None

    hero_q = 1.0
    enemy_q = cur_hero_spd / float(cur_e_spd)

    for _ in range(max_turns):
        if math.isclose(hero_q, enemy_q, rel_tol=0.0, abs_tol=1e-9):
            hero_acts = not (cur_e_spd > cur_hero_spd)
        else:
            hero_acts = hero_q < enemy_q

        if hero_acts:
            hero_q += 1.0
            if hero_stun > 0:
                hero_stun -= 1
                continue
            if hero_disarm > 0:
                hero_disarm -= 1
                hero_damage_taken += hero_disarm_dmg * max(0.0, 1.0 - cur_hero_mag_res) * hero_dmg_taken_mult
                continue
            if curse_left > 0:
                curse_left -= 1
                self_hit = max(0.0, hero_atk * curse_mult - cur_hero_def) * max(0.0, 1.0 - cur_hero_phys_res)
                hero_damage_taken += self_hit
                continue

            hit = _hero_hit_damage()
            if hit <= 1e-11:
                if not has_hellfire:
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

            if has_thorns and hp_dmg > 0.0:
                hero_damage_taken += hp_dmg * thorns_ratio * max(0.0, 1.0 - cur_hero_mag_res) * hero_dmg_taken_mult
            if has_counter:
                hero_damage_taken += (cur_e_atk * counter_ratio) * hero_dmg_taken_mult
            if hero_lifesteal > 0.0 and not hero_no_heal and hp_dmg > 0.0:
                hero_damage_taken = max(0.0, hero_damage_taken - hp_dmg * hero_lifesteal)

            if cur_enemy_hp <= 1e-9:
                net = max(0.0, hero_damage_taken - eff_hero_shield)
                return _godot_snappedi(net)
        else:
            enemy_q += cur_hero_spd / float(cur_e_spd)

            if has_pride and not pride_triggered and cur_enemy_hp * 2.0 < eff_max_hp:
                pride_triggered = True
                atk_rate += pride_ratio
                cur_e_atk = max(0, int(math.floor(e_base_atk * atk_rate + 1e-9)))

            if has_hellfire:
                cur_enemy_hp -= hf_self
                hero_damage_taken += hf_hero * hero_dmg_taken_mult
                if cur_enemy_hp <= 1e-9:
                    net = max(0.0, hero_damage_taken - eff_hero_shield)
                    return _godot_snappedi(net)

            cur_ls = enemy_lifesteal + (frenzy_ls if frenzy_turns > 0 else 0.0)
            if frenzy_turns > 0:
                frenzy_turns -= 1

            # 1. Continuing a charged cast
            if cast_remaining > 0:
                cast_remaining -= 1
                if cast_remaining == 0:
                    if cast_kind == "firestar":
                        dmg = (cur_e_atk * firestar_mult) * max(0.0, 1.0 - cur_hero_mag_res) * hero_dmg_taken_mult
                        hero_damage_taken += dmg
                    elif cast_kind == "magma":
                        mm = magma_pct / 100.0 if magma_pct > 20.0 else magma_pct
                        dmg = (cur_e_atk * mm) * max(0.0, 1.0 - cur_hero_mag_res) * hero_dmg_taken_mult
                        hero_damage_taken += dmg
                        cur_hero_phys_res -= magma_pr / 100.0
                        cur_hero_mag_res -= magma_mr / 100.0
                    elif cast_kind == "avalanche":
                        am = ava_pct / 100.0 if ava_pct > 20.0 else ava_pct
                        dmg = (cur_e_atk * am) * max(0.0, 1.0 - cur_hero_mag_res) * hero_dmg_taken_mult
                        hero_damage_taken += dmg
                        cur_hero_spd = max(1.0, cur_hero_spd - ava_spd)
                    cast_kind = ""
                continue

            # 2. Active skill triggers (in priority order)
            if burst_uses > 0 and e_mp >= 1:
                e_mp -= 1
                burst_uses -= 1
                dmg = (cur_e_atk * burst_mult) * max(0.0, 1.0 - cur_hero_mag_res) * hero_dmg_taken_mult
                hero_damage_taken += dmg
                hero_stun += burst_stun
                continue
            if freeze_uses > 0 and e_mp >= 3:
                e_mp -= 3
                freeze_uses -= 1
                hero_disarm += int(frz_turns)
                hero_disarm_dmg = frz_dmg
                continue
            if poison_uses > 0 and e_mp >= 3:
                e_mp -= 3
                poison_uses -= 1
                hero_damage_taken += poi_dmg * max(0.0, 1.0 - cur_hero_mag_res) * hero_dmg_taken_mult
                cur_hero_phys_res -= poi_pr / 100.0
                continue
            if qs_uses > 0 and e_mp >= 10:
                e_mp -= 10
                qs_uses -= 1
                enemy_shield += cur_enemy_hp * qs_ratio
                continue
            if firestar_uses > 0 and e_mp >= 2:
                e_mp -= 2
                firestar_uses -= 1
                cast_kind = "firestar"
                cast_remaining = firestar_charge
                continue
            if has_magma and e_mp >= 3:
                e_mp -= 3
                cast_kind = "magma"
                cast_remaining = max(1, int(magma_chg))
                continue
            if has_avalanche and e_mp >= 5:
                e_mp -= 5
                cast_kind = "avalanche"
                cast_remaining = max(1, int(ava_chg))
                continue
            if has_mana_bolt and e_mp >= 1:
                e_mp -= 1
                dmg = (cur_e_atk * mb_mult) * max(0.0, 1.0 - cur_hero_mag_res) * hero_dmg_taken_mult
                hero_damage_taken += dmg
                if cur_ls > 0.0:
                    cur_enemy_hp = min(eff_max_hp, cur_enemy_hp + dmg * cur_ls)
                continue
            if has_sat_charge and e_mp >= 1:
                e_mp -= 1
                dmg = (cur_e_atk * sat_mult) * max(0.0, 1.0 - cur_hero_mag_res) * hero_dmg_taken_mult
                hero_damage_taken += dmg
                if cur_ls > 0.0:
                    cur_enemy_hp = min(eff_max_hp, cur_enemy_hp + dmg * cur_ls)
                continue

            # 3. Normal attack
            eff_atk_this = float(cur_e_atk)
            if has_fire_strike and not fs_used:
                fs_used = True
                eff_atk_this *= fs_mult
                cur_hero_phys_res -= fs_res_drop / 100.0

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
                    crit_mult = 1.0
                    if has_steel_crit:
                        if sc_counter >= sc_every_int:
                            crit_mult = sc_mult
                            sc_counter = 0
                        else:
                            sc_counter += 1
                    phys_scale = max(0.0, 1.0 - cur_hero_phys_res) * hero_dmg_taken_mult
                    hit_total = base_phys * crit_mult * phys_scale
                    if has_quench:
                        hit_total += quench_bonus * phys_scale
                    if has_swift:
                        hit_total += base_phys * swift_ratio * phys_scale
                    if has_magic_weapon:
                        hit_total += magic_weapon_dmg * max(0.0, 1.0 - cur_hero_mag_res) * hero_dmg_taken_mult
                    if has_shred:
                        cur_hero_def = max(0.0, cur_hero_def * (1.0 - shred_ratio) - shred_flat)
                    hero_damage_taken += hit_total
                    if cur_ls > 0.0:
                        cur_enemy_hp = min(eff_max_hp, cur_enemy_hp + hit_total * cur_ls)

    return None


def compute_q_blood_slash_values(
    hero: HeroEffectiveStats,
    enemy: dict[str, Any],
    *,
    enemy_phys_res: float = 0.0,
) -> tuple[int, int]:
    """Compute `(enemy_damage, hero_heal)` for 1 cast of `Q` 【血嗜斩】 (`10002`)."""
    traits = set(enemy.get("traits") or ())
    weiya = hero.hp * 2 > hero.max_hp
    if weiya:
        raw_dmg = 1.65 * hero.atk + 0.005 * hero.max_hp
        heal = math.floor(0.75 * hero.atk)
    else:
        raw_dmg = 1.25 * hero.atk
        heal = math.floor(1.50 * hero.atk + 0.0125 * hero.max_hp)

    if "命落终影" in traits:
        return 0, heal

    if "盾牌格挡" in traits:
        sb_flat = float(_enemy_param(enemy, "shield_block_flat", 3.0))
        sb_def_ratio = float(_enemy_param(enemy, "shield_block_def_ratio", 0.25))
        raw_dmg = max(0.0, raw_dmg - (sb_flat + int(enemy.get("def", 0)) * sb_def_ratio))

    if "圣盾格挡" in traits:
        skills = enemy.get("skills") or {}
        hb_flat, hb_pct = _parse_skill_parts(skills.get("圣盾格挡"), (20.0, 10.0))
        raw_dmg = max(0.0, raw_dmg - (hb_flat + int(enemy.get("def", 0)) * _norm_ratio(hb_pct)))

    raw_dmg = max(0.0, raw_dmg * hero.phys_dmg_mult * (1.0 - enemy_phys_res))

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
) -> BattleAssessment:
    """Evaluate melee battle loss and optional Q-skill chip savings for a monster."""
    enemy, unverified, hazards = _monster_to_enemy_dict(monster)
    base_max_hp = int(enemy["hp"])
    scaled_max_hp = int(math.floor(base_max_hp * (1.0 + aura_max_hp_bonus)))
    runtime = monster.get("runtime") or {}
    cur_hp = int(runtime["hp"]) if isinstance(runtime.get("hp"), (int, float)) else scaled_max_hp
    phys_res = float(monster.get("phys_res", 0.0) or 0.0)
    mag_res = float(monster.get("mag_res", 0.0) or 0.0)

    loss = simulate_universal_battle(
        hero_atk=hero.atk,
        hero_def=hero.defense,
        hero_shield=hero.mdef,
        hero_speed=hero.spd,
        enemy=enemy,
        enemy_hp=cur_hp,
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
        hero_shield_effect_mult=hero.shield_effect_mult,
        hero_lifesteal=hero.lifesteal,
    )

    q_casts = 0
    q_mp_cost = 0
    q_net_hp_loss: Optional[int] = loss
    q_hp_saved = 0
    q_kills_only = False

    if evaluate_q_chip and hero.has_blood_slash and hero.mp >= 2 and "命落终影" not in set(enemy["traits"]):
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
            rem_loss = simulate_universal_battle(
                hero_atk=hero.atk,
                hero_def=hero.defense,
                hero_shield=hero.mdef,
                hero_speed=hero.spd,
                enemy=enemy,
                enemy_hp=sim_enemy_hp,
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
                hero_shield_effect_mult=hero.shield_effect_mult,
                hero_lifesteal=hero.lifesteal,
            )
            if rem_loss is not None and rem_loss < sim_hp:
                net_loss = rem_loss - total_healed
                if net_loss < best_net:
                    best_net = net_loss
                    q_casts = casts
                    q_mp_cost = casts * 2
                    q_net_hp_loss = net_loss
                    q_hp_saved = (loss - net_loss) if loss is not None else 0
                    q_kills_only = False

    pos_raw = monster.get("live_pos") or monster.get("pos") or (0, 0)
    pos = (int(pos_raw[0]), int(pos_raw[1]))
    can_survive = (loss is not None and loss < hero.hp) or (
        q_casts > 0 and q_net_hp_loss is not None and q_net_hp_loss < hero.hp
    )
    post_mp = 0 if "残躯腐心" in set(enemy["traits"]) else 1

    return BattleAssessment(
        event_name=str(monster.get("event") or ""),
        enemy_id=int(monster.get("enemy_id", 0) or 0),
        name=str(monster.get("name") or ""),
        room_id=room_id,
        pos=pos,
        enemy_hp=cur_hp,
        enemy_max_hp=scaled_max_hp,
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

"""State-aware, explainable Tactical Advisor Engine for Chronicle of Scarlet.

Given any live `ScarletResidualState` (from `scarlet.live_save`), produces:
1. Top-K ranked tactical recommendations with concrete quantitative reasons;
2. Breakpoint & turn-reduction radar (+ATK / +DEF / +SPD / Next Level);
3. What-If analysis (doors, Q map skill, and owned equipment swaps in Main/Side);
4. Risk warnings and honest verification flags for unverified enemy traits.
"""
from __future__ import annotations

import argparse
from collections import deque
from dataclasses import dataclass, field, replace
import json
import math
from pathlib import Path
from typing import Any, Optional

from scarlet.live_save import (
    DEFAULT_SCARLET_DB_DIR,
    LiveSaveSnapshot,
    ResidualRoomState,
    ScarletDatabase,
    ScarletResidualState,
    ScarletSaveWatcher,
    align_snapshot_to_database,
    load_scarlet_save_file,
)
from scarlet.universal_rules import (
    BattleAssessment,
    HeroEffectiveStats,
    RoomCombatContext,
    apply_exp_gain,
    assess_monster_combat,
    compute_hero_effective_stats,
    compute_room_combat_context,
    forecast_next_level,
)

_DOOR_KEY_MAP = {
    1: "yellow",
    2: "blue",
    3: "red",
    4: "green",
}

_CONSUMABLE_LABELS = {
    "HP": "生命恢复",
    "MP": "魔力恢复",
    "HPMAX": "最大生命",
    "MPMAX": "最大魔力",
    "ATK": "攻击",
    "DEF": "防御",
    "MDEF": "护盾",
    "SPD": "速度",
    "ALL": "全属性",
    "GOLD": "金币",
}


@dataclass(frozen=True)
class TacticalRecommendation:
    rank: int
    action_type: str  # "pickup_consumable" | "pickup_item" | "battle" | "battle_q" | "open_door" | "blood_heal"
    title: str
    room_id: str
    room_name: str
    pos: tuple[int, int]
    room_hops: int
    score: float
    exact: bool
    reasons: tuple[str, ...]
    metrics: dict[str, Any] = field(default_factory=dict)
    recommend_pct: int = 0
    short_tag: str = ""
    direction_hint: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "action_type": self.action_type,
            "title": self.title,
            "room_id": self.room_id,
            "room_name": self.room_name,
            "pos": list(self.pos),
            "room_hops": self.room_hops,
            "score": round(self.score, 2),
            "exact": self.exact,
            "reasons": list(self.reasons),
            "metrics": dict(self.metrics),
            "recommend_pct": self.recommend_pct,
            "short_tag": self.short_tag,
            "direction_hint": self.direction_hint,
        }


def _compute_direction_hint(
    hero_pos: tuple[int, int],
    target_pos: tuple[int, int],
    hops: int,
    room_name: str,
) -> str:
    if hops > 0:
        return f"去 {room_name}"
    dx = int(target_pos[0]) - int(hero_pos[0])
    dy = int(target_pos[1]) - int(hero_pos[1])
    dist = abs(dx) + abs(dy)
    if dist == 0:
        return "当前格"
    if dx == 0:
        return f"{'正上' if dy < 0 else '正下'} {abs(dy)}格"
    if dy == 0:
        return f"{'正左' if dx < 0 else '正右'} {abs(dx)}格"
    vert = "上" if dy < 0 else "下"
    horiz = "左" if dx < 0 else "右"
    return f"{horiz}{vert} {dist}格"


def _assign_recommend_percentages(ranked: list[TacticalRecommendation]) -> list[TacticalRecommendation]:
    if not ranked:
        return ranked
    if len(ranked) == 1:
        return [replace(ranked[0], recommend_pct=99)]
    scores = [float(r.score) for r in ranked]
    max_s = max(scores)
    min_s = min(scores)
    temp = max(55.0, (max_s - min_s) * 0.38)
    exps = [math.exp((s - max_s) / temp) for s in scores]
    total = sum(exps) or 1.0
    raw_pcts = [max(1, min(99, int(round((e / total) * 100.0)))) for e in exps]
    # Keep displayed percentages non-increasing matching rank order
    for i in range(1, len(raw_pcts)):
        if raw_pcts[i] > raw_pcts[i - 1]:
            raw_pcts[i] = raw_pcts[i - 1]
    return [replace(r, recommend_pct=raw_pcts[i]) for i, r in enumerate(ranked)]


@dataclass(frozen=True)
class BreakpointEntry:
    upgrade_label: str
    stat_deltas: dict[str, int]
    total_hp_saved: int
    affected_monsters: int
    top_examples: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "upgrade_label": self.upgrade_label,
            "stat_deltas": dict(self.stat_deltas),
            "total_hp_saved": self.total_hp_saved,
            "affected_monsters": self.affected_monsters,
            "top_examples": list(self.top_examples),
        }


@dataclass
class TacticalAdviceReport:
    level: dict[str, Any]
    hero: dict[str, Any]
    next_level: dict[str, Any]
    mission_progress: dict[str, Any]
    recommendations: list[TacticalRecommendation]
    breakpoint_radar: list[BreakpointEntry]
    what_if: dict[str, Any]
    warnings: list[str]
    frontier_summary: dict[str, Any]
    route_plans: Optional[dict[str, Any]] = None

    def to_dict(self) -> dict[str, Any]:
        out = {
            "level": dict(self.level),
            "hero": dict(self.hero),
            "next_level": dict(self.next_level),
            "mission_progress": dict(self.mission_progress),
            "frontier_summary": dict(self.frontier_summary),
            "recommendations": [r.to_dict() for r in self.recommendations],
            "breakpoint_radar": [b.to_dict() for b in self.breakpoint_radar],
            "what_if": dict(self.what_if),
            "warnings": list(self.warnings),
        }
        if self.route_plans is not None:
            out["route_plans"] = dict(self.route_plans)
        return out


def _ev_pos(ev: dict[str, Any]) -> Optional[tuple[int, int]]:
    p = ev.get("live_pos") or ev.get("pos")
    if isinstance(p, (list, tuple)) and len(p) == 2:
        return (int(p[0]), int(p[1]))
    return None


def _room_bfs_frontier(
    static_room: dict[str, Any],
    residual_room: ResidualRoomState,
    starts: list[tuple[int, int]],
    *,
    ignore_blocking_pos: Optional[tuple[int, int]] = None,
) -> tuple[set[tuple[int, int]], dict[str, list[dict[str, Any]]]]:
    width = int(static_room.get("width", 25))
    height = int(static_room.get("height", 15))
    blocked: set[tuple[int, int]] = set()
    for layer in ("wall_cells", "water_cells"):
        for cell in static_room.get(layer, ()):
            blocked.add((int(cell[0]), int(cell[1])))

    monster_by_pos: dict[tuple[int, int], list[dict[str, Any]]] = {}
    for m in residual_room.monsters:
        p = _ev_pos(m)
        if p is not None and p != ignore_blocking_pos:
            monster_by_pos.setdefault(p, []).append(m)

    door_by_pos: dict[tuple[int, int], list[dict[str, Any]]] = {}
    for d in residual_room.doors:
        p = _ev_pos(d)
        if p is not None and p != ignore_blocking_pos:
            door_by_pos.setdefault(p, []).append(d)

    passable_by_pos: dict[tuple[int, int], list[tuple[str, dict[str, Any]]]] = {}
    for cat, evs in (
        ("items", residual_room.items),
        ("consumables", residual_room.consumables),
        ("teleports", residual_room.teleports),
        ("traps_gears", residual_room.traps_gears),
        ("specials", residual_room.specials),
    ):
        for ev in evs:
            p = _ev_pos(ev)
            if p is not None:
                passable_by_pos.setdefault(p, []).append((cat, ev))
                if cat == "teleports":
                    blocked.discard(p)
    for sp in starts:
        blocked.discard(sp)

    all_pts: list[tuple[int, int]] = (
        list(blocked)
        + list(monster_by_pos.keys())
        + list(door_by_pos.keys())
        + list(passable_by_pos.keys())
        + list(starts)
    )
    if all_pts:
        min_x = max(0, min(p[0] for p in all_pts))
        max_x = min(width - 1, max(p[0] for p in all_pts))
        min_y = max(0, min(p[1] for p in all_pts))
        max_y = min(height - 1, max(p[1] for p in all_pts))
    else:
        min_x, max_x, min_y, max_y = 0, width - 1, 0, height - 1

    visited: set[tuple[int, int]] = set(starts)
    q: deque[tuple[int, int]] = deque(starts)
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
    seen_passable: set[tuple[int, int]] = set()

    while q:
        x, y = q.popleft()
        if (x, y) in passable_by_pos and (x, y) not in seen_passable:
            seen_passable.add((x, y))
            for cat, ev in passable_by_pos[(x, y)]:
                frontier[cat].append(ev)
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            nx, ny = x + dx, y + dy
            if not (min_x <= nx <= max_x and min_y <= ny <= max_y):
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

    return visited, frontier


def _collect_mission_frontier(
    residual: ScarletResidualState,
    level_data: dict[str, Any],
    *,
    max_room_hops: int = 4,
) -> dict[str, Any]:
    """Traverse teleports from player's current room to gather cross-room reachable frontier."""
    start_room = residual.snapshot.room_id
    start_pos = residual.snapshot.pos
    static_rooms = level_data.get("rooms", {})

    room_hops: dict[str, int] = {start_room: 0}
    room_entries: dict[str, set[tuple[int, int]]] = {start_room: {start_pos}}
    room_visited: dict[str, set[tuple[int, int]]] = {}
    room_frontiers: dict[str, dict[str, list[dict[str, Any]]]] = {}

    q: deque[str] = deque([start_room])
    while q:
        rid = q.popleft()
        hops = room_hops[rid]
        sroom = static_rooms.get(rid)
        rroom = residual.rooms.get(rid)
        if sroom is None or rroom is None:
            continue
        vis, front = _room_bfs_frontier(sroom, rroom, sorted(room_entries[rid]))
        room_visited[rid] = vis
        room_frontiers[rid] = front

        if hops >= max_room_hops:
            continue
        for tp in front["teleports"]:
            tmap = str(tp.get("target_map") or "")
            tpos = tp.get("target_pos")
            if not tmap or tmap not in residual.rooms or not isinstance(tpos, (list, tuple)) or len(tpos) != 2:
                continue
            tcoord = (int(tpos[0]), int(tpos[1]))
            prev_entries = room_entries.get(tmap, set())
            if tmap not in room_hops:
                room_hops[tmap] = hops + 1
                room_entries[tmap] = {tcoord}
                q.append(tmap)
            elif tcoord not in prev_entries:
                prev_entries.add(tcoord)
                if room_hops[tmap] <= max_room_hops:
                    q.append(tmap)

    return {
        "room_hops": room_hops,
        "room_entries": room_entries,
        "room_visited": room_visited,
        "room_frontiers": room_frontiers,
    }


def _lookahead_behind_blocker(
    static_room: dict[str, Any],
    residual_room: ResidualRoomState,
    base_visited: set[tuple[int, int]],
    base_entries: set[tuple[int, int]],
    blocker_pos: tuple[int, int],
) -> dict[str, Any]:
    """Compute newly reachable items/consumables/teleports/monsters immediately behind a blocker."""
    vis_after, front_after = _room_bfs_frontier(
        static_room,
        residual_room,
        sorted(base_entries),
        ignore_blocking_pos=blocker_pos,
    )
    new_tiles = vis_after - base_visited
    if not new_tiles:
        return {"new_tiles": 0, "consumables": [], "items": [], "teleports": [], "doors": [], "monsters": []}

    new_consumables = [c for c in front_after["consumables"] if _ev_pos(c) in new_tiles]
    new_items = [it for it in front_after["items"] if _ev_pos(it) in new_tiles]
    new_teleports = [tp for tp in front_after["teleports"] if _ev_pos(tp) in new_tiles]
    return {
        "new_tiles": len(new_tiles),
        "consumables": new_consumables,
        "items": new_items,
        "teleports": new_teleports,
    }


def _describe_loot_bundle(loot: dict[str, Any]) -> tuple[list[str], float]:
    """Return `(short_tags, heuristic_value)` for newly unlocked free loot behind a blocker."""
    tags: list[str] = []
    val = 0.0
    for c in loot.get("consumables", ()):
        ctype = str(c.get("type") or "")
        cval = int(c.get("value", 0) or 0)
        label = _CONSUMABLE_LABELS.get(ctype, ctype)
        if ctype in ("ATK", "DEF", "ALL"):
            val += cval * 90.0
            tags.append(f"{label}+{cval}")
        elif ctype == "SPD":
            val += cval * 85.0
            tags.append(f"{label}+{cval}")
        elif ctype == "MDEF":
            val += cval * 30.0
            tags.append(f"{label}+{cval}")
        elif ctype == "HPMAX":
            val += cval * 0.45
            tags.append(f"{label}+{cval}")
        elif ctype == "HP":
            val += cval * 0.25
            tags.append(f"血瓶+{cval}")
        elif ctype == "GOLD":
            val += cval * 0.15
            tags.append(f"金币+{cval}")
    for it in loot.get("items", ()):
        name = str(it.get("name") or f"道具#{it.get('item_id')}")
        if it.get("is_ability_seed"):
            val += 400.0
            tags.append(f"能力之种({name})")
        elif str(it.get("item_id")) in ("1", "2", "3", "4"):
            key_v = {"1": 70.0, "2": 150.0, "3": 260.0, "4": 220.0}[str(it.get("item_id"))]
            val += key_v
            tags.append(name)
        else:
            val += 60.0
            tags.append(name)
    for tp in loot.get("teleports", ()):
        val += 80.0
        tags.append(f"通往{tp.get('target_map')}")
    return tags, val


def _evaluate_frontier_hp_saving(
    base_hero: HeroEffectiveStats,
    upgraded_hero: HeroEffectiveStats,
    frontier_monsters: list[tuple[str, dict[str, Any], RoomCombatContext]],
    base_assessments: dict[tuple[str, str], BattleAssessment],
) -> tuple[int, int, list[dict[str, Any]]]:
    """Compare total melee battle HP loss across frontier monsters before vs. after a stat upgrade."""
    total_saved = 0
    affected = 0
    examples: list[dict[str, Any]] = []
    for rid, m, rctx in frontier_monsters:
        key = (rid, str(m.get("event") or ""))
        base = base_assessments.get(key)
        if base is None:
            continue
        new_a = assess_monster_combat(
            upgraded_hero,
            m,
            room_id=rid,
            aura_max_hp_bonus=rctx.aura_max_hp_bonus,
            aura_atk_bonus=rctx.aura_atk_bonus,
            remnant_kills_on_map=rctx.remnant_kills_on_map,
            alive_remnants_on_map=rctx.alive_remnants,
            alive_ice_on_map=rctx.alive_ice_elements,
            evaluate_q_chip=False,
        )
        if base.loss is None and new_a.loss is not None and new_a.loss < upgraded_hero.hp:
            saved = max(200, upgraded_hero.hp - new_a.loss)
            total_saved += saved
            affected += 1
            examples.append({"name": base.name, "room_id": rid, "before": "无法破防", "after": new_a.loss, "saved": saved})
        elif base.loss is not None and new_a.loss is not None and new_a.loss < base.loss:
            saved = base.loss - new_a.loss
            total_saved += saved
            affected += 1
            examples.append({"name": base.name, "room_id": rid, "before": base.loss, "after": new_a.loss, "saved": saved})
    examples.sort(key=lambda x: x["saved"], reverse=True)
    return total_saved, affected, examples[:4]


def generate_tactical_advice(
    residual: ScarletResidualState,
    db: Optional[ScarletDatabase] = None,
    *,
    top_k: int = 5,
    max_room_hops: int = 3,
    include_routes: bool = True,
    top_routes: int = 4,
    route_horizon: int = 7,
) -> TacticalAdviceReport:
    """Generate Top-K explainable recommendations, multi-step routes, breakpoint radar, and What-If analysis."""
    database = db or ScarletDatabase()
    snap = residual.snapshot
    hero = compute_hero_effective_stats(snap, database)
    # Leveling settles only after the campaign finishes; never project mid-campaign level-ups.
    next_lvl = {
        "settled_after_campaign": True,
        "at_max_level": True,
        "exp_to_next": 0,
        "next_level": hero.level,
        "gains": {},
    }

    level_info = {
        "category": residual.level_category,
        "id": residual.level_id,
        "name": residual.level_name,
        "room_id": snap.room_id,
        "map_name": snap.map_name,
        "pos": list(snap.pos),
        "mode": snap.mode,
        "difficulty": snap.difficulty,
    }
    hero_dict = {
        "level": hero.level,
        "hp": hero.hp,
        "max_hp": hero.max_hp,
        "mp": hero.mp,
        "max_mp": hero.max_mp,
        "atk": hero.atk,
        "def": hero.defense,
        "mdef": hero.mdef,
        "spd": hero.spd,
        "exp": hero.exp,
        "gold": hero.gold,
        "blood_point": hero.blood_point,
        "keys": dict(snap.keys),
        "equip_bonus": dict(hero.equip_bonus),
        "has_blood_slash": hero.has_blood_slash,
    }

    if not residual.level_file:
        return TacticalAdviceReport(
            level=level_info,
            hero=hero_dict,
            next_level=next_lvl,
            mission_progress=residual.mission_progress,
            recommendations=[],
            breakpoint_radar=[],
            what_if={"doors": [], "q_skill": [], "equip_swaps": []},
            warnings=[f"当前房间 {snap.room_id!r} 未匹配到关卡数据库，无法生成拓扑建议。"],
            frontier_summary={"reachable_rooms": 0},
        )

    level_data = database.load_level(residual.level_file)
    static_rooms = level_data.get("rooms", {})
    mf = _collect_mission_frontier(residual, level_data, max_room_hops=max_room_hops)
    room_hops: dict[str, int] = mf["room_hops"]
    room_frontiers: dict[str, dict[str, list[dict[str, Any]]]] = mf["room_frontiers"]
    room_visited: dict[str, set[tuple[int, int]]] = mf["room_visited"]
    room_entries: dict[str, set[tuple[int, int]]] = mf["room_entries"]

    # Pre-assess all reachable frontier monsters
    enemies_codex = database.get_codex("enemies").get("entries", {})
    frontier_monsters: list[tuple[str, dict[str, Any], RoomCombatContext]] = []
    base_assessments: dict[tuple[str, str], BattleAssessment] = {}
    unverified_monsters: list[str] = []
    hazard_monsters: list[str] = []

    for rid, front in room_frontiers.items():
        rroom = residual.rooms[rid]
        rctx = compute_room_combat_context(rroom, static_rooms.get(rid), enemies_codex)
        for m in front["monsters"]:
            ev_name = str(m.get("event") or "")
            key = (rid, ev_name)
            if key in base_assessments:
                continue
            frontier_monsters.append((rid, m, rctx))
            assessment = assess_monster_combat(
                hero,
                m,
                room_id=rid,
                aura_max_hp_bonus=rctx.aura_max_hp_bonus,
                aura_atk_bonus=rctx.aura_atk_bonus,
                remnant_kills_on_map=rctx.remnant_kills_on_map,
                alive_remnants_on_map=rctx.alive_remnants,
                alive_ice_on_map=rctx.alive_ice_elements,
                evaluate_q_chip=True,
            )
            base_assessments[key] = assessment
            if not assessment.exact:
                unverified_monsters.append(f"{assessment.name}({','.join(assessment.unverified_skills)})")
            if assessment.overworld_hazards:
                hazard_monsters.append(f"{assessment.name}({','.join(assessment.overworld_hazards)})")

    candidates: list[TacticalRecommendation] = []
    door_what_if: list[dict[str, Any]] = []
    q_what_if: list[dict[str, Any]] = []

    # 1. Free pickups (consumables & items)
    for rid, front in room_frontiers.items():
        hops = room_hops[rid]
        rname = residual.rooms[rid].map_name
        hop_penalty = hops * 35.0

        for c in front["consumables"]:
            pos = _ev_pos(c) or (0, 0)
            ctype = str(c.get("type") or "")
            cval = int(c.get("value", 0) or 0)
            clabel = _CONSUMABLE_LABELS.get(ctype, ctype)
            reasons: list[str] = []
            score = 0.0

            if ctype in ("ATK", "DEF", "MDEF", "SPD", "ALL"):
                up = hero
                if ctype == "ATK":
                    up = replace(hero, atk=hero.atk + cval)
                elif ctype == "DEF":
                    up = replace(hero, defense=hero.defense + cval)
                elif ctype == "MDEF":
                    up = replace(hero, mdef=hero.mdef + cval)
                elif ctype == "SPD":
                    up = replace(hero, spd=hero.spd + cval)
                elif ctype == "ALL":
                    up = replace(hero, atk=hero.atk + cval, defense=hero.defense + cval, mdef=hero.mdef + cval, spd=hero.spd + cval)
                saved, aff, _ = _evaluate_frontier_hp_saving(hero, up, frontier_monsters, base_assessments)
                score = 520.0 + cval * 60.0 + saved * 1.5 - hop_penalty
                reasons.append(f"零战损直拾永久属性 {clabel} +{cval}")
                if saved > 0:
                    reasons.append(f"拾取后可立即为当前前沿 {aff} 只怪合计减损 {saved} HP")
            elif ctype == "HPMAX":
                score = 460.0 + cval * 0.4 - hop_penalty
                reasons.append(f"零战损直拾最大生命 +{cval}（同时提升血点/回血与威压阈值）")
            elif ctype == "HP":
                missing_hp = max(0, hero.max_hp - hero.hp)
                if missing_hp == 0:
                    score = 60.0 - hop_penalty
                    reasons.append(f"当前满血（{hero.hp}/{hero.max_hp}），建议暂留该 +{cval} 血瓶避免溢出浪费")
                else:
                    eff_heal = min(missing_hp, cval)
                    score = 320.0 + eff_heal * 0.5 - hop_penalty
                    reasons.append(f"零战损回复 {eff_heal} HP（缺血 {missing_hp}，血瓶面额 {cval}）")
            elif ctype == "MP":
                missing_mp = max(0, hero.max_mp - hero.mp)
                if missing_mp == 0:
                    score = 50.0 - hop_penalty
                    reasons.append(f"当前满蓝（{hero.mp}/{hero.max_mp}），建议先消耗地图技能后再拾取")
                else:
                    score = 300.0 + min(missing_mp, cval) * 35.0 - hop_penalty
                    reasons.append(f"零战损回复 {min(missing_mp, cval)} MP，支持更多地图技能施放")
            else:
                score = 260.0 + cval * 0.2 - hop_penalty
                reasons.append(f"零战损直拾 {clabel} +{cval}")

            if hops > 0:
                reasons.append(f"位于相邻可达房间【{rname}】（需切换 {hops} 次传送）")

            if ctype in ("ATK", "DEF", "MDEF", "SPD", "ALL"):
                short_tag = f"+{cval}{ {'ATK':'攻','DEF':'防','MDEF':'盾','SPD':'速','ALL':'全'}[ctype] }"
            elif ctype == "HPMAX":
                short_tag = f"+{cval}上限"
            elif ctype == "HP":
                short_tag = "满血暂留" if hero.hp >= hero.max_hp else f"回{min(max(0, hero.max_hp - hero.hp), cval)}血"
            elif ctype == "MP":
                short_tag = "满蓝暂留" if hero.mp >= hero.max_mp else f"回{min(max(0, hero.max_mp - hero.mp), cval)}蓝"
            else:
                short_tag = "免费拾取"

            candidates.append(
                TacticalRecommendation(
                    rank=0,
                    action_type="pickup_consumable",
                    title=f"拿 {clabel} +{cval}",
                    room_id=rid,
                    room_name=rname,
                    pos=pos,
                    room_hops=hops,
                    score=score,
                    exact=True,
                    reasons=tuple(reasons),
                    metrics={"type": ctype, "value": cval},
                    short_tag=short_tag,
                    direction_hint=_compute_direction_hint(snap.pos, pos, hops, rname),
                )
            )

        for it in front["items"]:
            pos = _ev_pos(it) or (0, 0)
            iname = str(it.get("name") or f"道具#{it.get('item_id')}")
            is_seed = bool(it.get("is_ability_seed"))
            is_key = str(it.get("item_id")) in ("1", "2", "3", "4")
            score = (620.0 if is_seed else (500.0 if is_key else 420.0)) - hop_penalty
            reasons = [
                f"零战损直拾{'关键通关目标能力之种' if is_seed else ('钥匙资源' if is_key else '道具')}【{iname}】"
            ]
            if hops > 0:
                reasons.append(f"位于可达房间【{rname}】（需切换 {hops} 次传送）")
            candidates.append(
                TacticalRecommendation(
                    rank=0,
                    action_type="pickup_item",
                    title=f"拿 {iname}",
                    room_id=rid,
                    room_name=rname,
                    pos=pos,
                    room_hops=hops,
                    score=score,
                    exact=True,
                    reasons=tuple(reasons),
                    metrics={"item_id": it.get("item_id"), "is_ability_seed": is_seed},
                    short_tag=("能力之种" if is_seed else ("免费" + iname[:2] if is_key else "免费道具")),
                    direction_hint=_compute_direction_hint(snap.pos, pos, hops, rname),
                )
            )

    # 2. Frontier monsters (melee + Q-chip)
    for rid, m, _rctx in frontier_monsters:
        ev_name = str(m.get("event") or "")
        a = base_assessments[(rid, ev_name)]
        hops = room_hops[rid]
        rname = residual.rooms[rid].map_name
        hop_penalty = hops * 35.0

        if a.q_casts > 0 and a.q_hp_saved > 0:
            q_what_if.append({
                "name": a.name,
                "room_id": rid,
                "room_name": rname,
                "pos": list(a.pos),
                "q_casts": a.q_casts,
                "mp_cost": a.q_mp_cost,
                "melee_loss": a.loss,
                "q_net_loss": a.q_net_hp_loss,
                "hp_saved": a.q_hp_saved,
                "hp_saved_per_mp": round(a.q_hp_saved / max(1, a.q_mp_cost), 1),
                "kills_without_melee": a.q_kills_without_melee,
                "exact": a.exact,
            })

        if not a.can_survive:
            continue

        loot = _lookahead_behind_blocker(
            static_rooms[rid],
            residual.rooms[rid],
            room_visited[rid],
            room_entries[rid],
            a.pos,
        )
        loot_tags, loot_val = _describe_loot_bundle(loot)

        # Prefer Q-chip variant if it saves substantial HP (>= 25 HP/MP) or turns an unbeatable/lethal fight into a win
        use_q = (
            a.q_casts > 0
            and a.q_net_hp_loss is not None
            and a.q_net_hp_loss < hero.hp
            and (
                a.loss is None
                or a.loss >= hero.hp
                or (a.q_hp_saved >= 25 * a.q_mp_cost)
            )
        )
        eff_loss = a.q_net_hp_loss if use_q else a.loss
        assert eff_loss is not None

        score = (
            350.0
            - eff_loss * 1.15
            + a.exp * 1.4
            + a.gold * 0.25
            + loot_val
            - hop_penalty
        )
        if not a.exact:
            score -= 60.0

        reasons = []
        if use_q:
            action_type = "battle_q"
            title = f"Q×{a.q_casts} 打 {a.name}"
            short_tag = f"Q省{a.q_hp_saved}" if a.q_hp_saved > 0 else f"Q×{a.q_casts}"
            if a.q_kills_without_melee:
                reasons.append(f"放 {a.q_casts} 次 Q（-{a.q_mp_cost}MP）直接斩杀，回 {-eff_loss} 血")
            else:
                reasons.append(f"放 {a.q_casts} 次 Q 再打，损 {eff_loss} 血（比硬打省 {a.q_hp_saved}）")
        else:
            action_type = "battle"
            title = f"打 {a.name}"
            short_tag = "零损" if eff_loss == 0 else f"损{eff_loss}"
            if eff_loss == 0:
                reasons.append(f"零损击杀，得 {a.gold} 金币")
            else:
                reasons.append(f"损 {eff_loss} 血（剩 {hero.hp - eff_loss}），得 {a.gold} 金币")

        if loot_tags:
            reasons.append(f"打通后解锁：{', '.join(loot_tags[:3])}")
        if not a.exact:
            reasons.append(f"含未校验特技（{', '.join(a.unverified_skills)}），伤害为近似值")
        if hops > 0:
            reasons.append(f"位于【{rname}】（传送 {hops} 次）")

        candidates.append(
            TacticalRecommendation(
                rank=0,
                action_type=action_type,
                title=title,
                room_id=rid,
                room_name=rname,
                pos=a.pos,
                room_hops=hops,
                score=score,
                exact=a.exact,
                reasons=tuple(reasons),
                metrics={
                    "enemy_name": a.name,
                    "loss": eff_loss,
                    "melee_loss": a.loss,
                    "exp": a.exp,
                    "gold": a.gold,
                    "triggers_level_up": False,
                    "q_casts": a.q_casts if use_q else 0,
                    "q_mp_cost": a.q_mp_cost if use_q else 0,
                },
                short_tag=short_tag,
                direction_hint=_compute_direction_hint(snap.pos, a.pos, hops, rname),
            )
        )

    # 3. Frontier doors (Key vs Blood-Point What-If)
    for rid, front in room_frontiers.items():
        hops = room_hops[rid]
        rname = residual.rooms[rid].map_name
        hop_penalty = hops * 35.0
        for d in front["doors"]:
            pos = _ev_pos(d) or (0, 0)
            cid = int(d.get("check_item_id", 0) or 0)
            cval = int(d.get("check_item_value", 1) or 1)
            cname = str(d.get("check_item_name") or f"机关门#{cid}")
            key_color = _DOOR_KEY_MAP.get(cid)
            have_keys = snap.keys.get(key_color, 0) if key_color else 0

            loot = _lookahead_behind_blocker(
                static_rooms[rid],
                residual.rooms[rid],
                room_visited[rid],
                room_entries[rid],
                pos,
            )
            loot_tags, loot_val = _describe_loot_bundle(loot)

            can_open_with_key = (key_color is not None and have_keys >= cval)
            can_open_with_bp = (key_color in ("yellow", "blue", "red") and not can_open_with_key and hero.blood_point >= cval)

            if can_open_with_key:
                cost_desc = f"消耗 {cval} 把{cname}（余 {have_keys - cval}）"
                cost_penalty = {"yellow": 65.0, "blue": 140.0, "red": 240.0, "green": 200.0}.get(key_color or "", 100.0) * cval
                verdict = "推荐开启" if loot_val >= cost_penalty else "建议暂缓"
            elif can_open_with_bp:
                cost_desc = f"无{cname}，可消耗 {cval} 血点强开（余 {hero.blood_point - cval}）"
                cost_penalty = 220.0 * cval
                verdict = "高价值时再考虑血点强开" if loot_val >= cost_penalty else "不建议用血点硬开"
            else:
                cost_desc = f"需要 {cval} {cname}（当前不足）"
                cost_penalty = 9999.0
                verdict = "资源不足"

            door_what_if.append({
                "room_id": rid,
                "room_name": rname,
                "pos": list(pos),
                "door_name": cname,
                "cost_desc": cost_desc,
                "behind_loot": loot_tags,
                "loot_value": round(loot_val, 1),
                "verdict": verdict,
            })

            if (can_open_with_key or can_open_with_bp) and loot_val > 0:
                score = 260.0 + loot_val - cost_penalty - hop_penalty
                reasons = [cost_desc]
                if loot_tags:
                    reasons.append(f"门后立即解锁：{', '.join(loot_tags[:4])}")
                if hops > 0:
                    reasons.append(f"位于可达房间【{rname}】（需切换 {hops} 次传送）")
                candidates.append(
                    TacticalRecommendation(
                        rank=0,
                        action_type="open_door",
                        title=f"开 {cname.replace('钥匙', '门')}",
                        room_id=rid,
                        room_name=rname,
                        pos=pos,
                        room_hops=hops,
                        score=score,
                        exact=True,
                        reasons=tuple(reasons),
                        metrics={
                            "door_name": cname,
                            "uses_blood_point": can_open_with_bp,
                            "behind_loot": loot_tags,
                        },
                        short_tag=("血点开" if can_open_with_bp else f"开{cname[:1]}门"),
                        direction_hint=_compute_direction_hint(snap.pos, pos, hops, rname),
                    )
                )

    # 4. Breakpoint & Turn-Reduction Radar
    radar_probes: list[tuple[str, dict[str, int], HeroEffectiveStats]] = [
        ("+1 攻击", {"atk": 1}, replace(hero, atk=hero.atk + 1)),
        ("+2 攻击", {"atk": 2}, replace(hero, atk=hero.atk + 2)),
        ("+3 攻击", {"atk": 3}, replace(hero, atk=hero.atk + 3)),
        ("+1 防御", {"def": 1}, replace(hero, defense=hero.defense + 1)),
        ("+2 防御", {"def": 2}, replace(hero, defense=hero.defense + 2)),
        ("+3 防御", {"def": 3}, replace(hero, defense=hero.defense + 3)),
        ("+1 速度", {"spd": 1}, replace(hero, spd=hero.spd + 1)),
    ]

    breakpoint_radar: list[BreakpointEntry] = []
    for label, deltas, probe_hero in radar_probes:
        saved, aff, examples = _evaluate_frontier_hp_saving(hero, probe_hero, frontier_monsters, base_assessments)
        if saved > 0:
            breakpoint_radar.append(
                BreakpointEntry(
                    upgrade_label=label,
                    stat_deltas=deltas,
                    total_hp_saved=saved,
                    affected_monsters=aff,
                    top_examples=tuple(examples),
                )
            )
    breakpoint_radar.sort(key=lambda b: b.total_hp_saved, reverse=True)

    # 5. Owned Equipment Swap What-If (for Main/Side campaigns with equip_pool)
    equip_swaps: list[dict[str, Any]] = []
    if snap.mode != "challenge":
        equip_pool = snap.game_variables.get("equip_pool")
        if not isinstance(equip_pool, dict):
            # In Scarlet save JSON, equip_pool lives on gameData (we also check resolved_loadout)
            equip_pool = {}
        equips_codex = database.get_codex("equips").get("entries", {})
        cur_weapon = snap.equip.get("weapon")
        for eid_str in equip_pool.keys():
            if str(eid_str) == str(cur_weapon):
                continue
            entry = equips_codex.get(str(eid_str))
            if not isinstance(entry, dict) or entry.get("equipType") != 10:
                continue
            swapped_equip = dict(snap.equip)
            swapped_equip["weapon"] = str(eid_str)
            swapped_hero = compute_hero_effective_stats(snap, database, override_equip=swapped_equip)
            saved, aff, _ = _evaluate_frontier_hp_saving(hero, swapped_hero, frontier_monsters, base_assessments)
            if saved != 0:
                equip_swaps.append({
                    "slot": "weapon",
                    "equip_id": str(eid_str),
                    "equip_name": entry.get("equipName", f"Equip#{eid_str}"),
                    "total_hp_saved": saved,
                    "affected_monsters": aff,
                })
        equip_swaps.sort(key=lambda x: x["total_hp_saved"], reverse=True)

    # 6. Warnings
    warnings: list[str] = []
    if hero.max_hp > 0 and hero.hp / hero.max_hp < 0.25:
        bp_heal = math.floor(hero.max_hp * 0.20)
        warnings.append(
            f"低血线预警：当前 HP {hero.hp}/{hero.max_hp}（{hero.hp * 100 // hero.max_hp}%）。"
            + (f"剩余 {hero.blood_point} 血点，F 键单次回血 +{bp_heal} HP。" if hero.blood_point > 0 else "当前已无血点，请优先无损拾取补给。")
        )
    if hazard_monsters:
        unique_haz = sorted(set(hazard_monsters))[:5]
        warnings.append(f"前沿含地图移动/支援机制怪物（注意走位触发）：{', '.join(unique_haz)}")
    if unverified_monsters:
        unique_unv = sorted(set(unverified_monsters))[:5]
        warnings.append(f"前沿存在未源码校验特性的怪物（战损为近似值）：{', '.join(unique_unv)}")
    if not any(c.action_type in ("pickup_consumable", "pickup_item", "battle", "battle_q") for c in candidates):
        warnings.append("当前可达范围内无可存活击杀的怪物或免费资源，请检查是否需要开门、切房或使用血点/回退。")

    # Rank, trim Top-K, and compute StS2-style recommendation percentages
    candidates.sort(key=lambda c: (c.score, -c.room_hops), reverse=True)
    ranked = [replace(c, rank=i + 1) for i, c in enumerate(candidates[: max(1, top_k)])]
    ranked = _assign_recommend_percentages(ranked)
    q_what_if.sort(key=lambda x: x["hp_saved_per_mp"], reverse=True)
    door_what_if.sort(key=lambda x: x["loot_value"], reverse=True)

    route_plans_dict: Optional[dict[str, Any]] = None
    if include_routes:
        from scarlet.route_advisor import plan_live_routes

        bundle = plan_live_routes(
            residual,
            database,
            top_routes=top_routes,
            horizon_steps=route_horizon,
            max_room_hops=max_room_hops,
        )
        route_plans_dict = bundle.to_dict()

    return TacticalAdviceReport(
        level=level_info,
        hero=hero_dict,
        next_level=next_lvl,
        mission_progress=residual.mission_progress,
        recommendations=ranked,
        breakpoint_radar=breakpoint_radar[:6],
        what_if={
            "doors": door_what_if[:6],
            "q_skill": q_what_if[:5],
            "equip_swaps": equip_swaps[:5],
        },
        warnings=warnings,
        frontier_summary={
            "reachable_rooms": len(room_hops),
            "frontier_monsters": len(frontier_monsters),
            "survivable_monsters": sum(1 for a in base_assessments.values() if a.can_survive),
            "frontier_doors": len(door_what_if),
        },
        route_plans=route_plans_dict,
    )


def format_advice_text(report: TacticalAdviceReport) -> str:
    """Render a concise Chinese tactical briefing for terminal display."""
    lv = report.level
    h = report.hero
    nl = report.next_level
    lines = [
        f"=== 《绯红编年史》实时战术建议 | {lv['name']} ({lv['id']}) · {lv['map_name']} {tuple(lv['pos'])} ===",
        f"状态: Lv.{h['level']} | HP {h['hp']}/{h['max_hp']} | MP {h['mp']}/{h['max_mp']} | "
        f"攻 {h['atk']} 防 {h['def']} 盾 {h['mdef']} 速 {h['spd']} | "
        f"黄/蓝/红/绿钥匙 {h['keys']['yellow']}/{h['keys']['blue']}/{h['keys']['red']}/{h['keys']['green']} | 血点 {h['blood_point']}",
    ]
    if not nl.get("at_max_level") and not nl.get("settled_after_campaign"):
        lines.append(
            f"升级: 距 Lv.{nl['next_level']} 还差 {nl['exp_to_next']} EXP "
            f"(+{nl['gains']['atk']}攻 +{nl['gains']['def']}防 +{nl['gains']['mdef']}盾 +{nl['gains']['spd']}速 +{nl['gains']['max_hp']}上限)"
        )
    if report.warnings:
        lines.append("")
        lines.append("[预警]")
        for w in report.warnings:
            lines.append(f"  ! {w}")
    if report.route_plans and report.route_plans.get("routes"):
        lines.append("")
        lines.append(f"[可行多步路线与最优结果 (Top-{len(report.route_plans['routes'])})]")
        for hl in report.route_plans.get("comparison_highlights", ()):
            lines.append(f"  * {hl}")
        for rt in report.route_plans["routes"]:
            tag = "★推荐最优" if rt.get("is_best") else "备选"
            approx = "" if rt.get("exact") else " [近似]"
            lines.append(f"  [{tag}] {rt['strategy_label']}{approx}: {rt['summary']}")
            for st in rt.get("steps", ())[:5]:
                lines.append(
                    f"      {st['step_index']}. {st['title']} @ {st['room_name']}{tuple(st['pos'])} "
                    f"| {st['cost_summary']} -> {st['gain_summary']}"
                )
    lines.append("")
    lines.append(f"[Top-{len(report.recommendations)} 推荐行动]")
    for r in report.recommendations:
        exact_tag = "" if r.exact else " [近似]"
        lines.append(f"  {r.rank}. {r.title}{exact_tag}  @ {r.room_name} {tuple(r.pos)}")
        for reason in r.reasons:
            lines.append(f"     - {reason}")
    if report.breakpoint_radar:
        lines.append("")
        lines.append("[临界点减损雷达]")
        for b in report.breakpoint_radar[:4]:
            ex_str = ", ".join(f"{e['name']}(-{e['saved']})" for e in b.top_examples[:3])
            lines.append(f"  * {b.upgrade_label}: 影响 {b.affected_monsters} 只前沿怪，合计省 {b.total_hp_saved} HP [{ex_str}]")
    if report.what_if.get("q_skill"):
        lines.append("")
        lines.append("[Q 血嗜斩高性价比目标]")
        for q in report.what_if["q_skill"][:3]:
            lines.append(
                f"  * {q['name']} @ {q['room_name']}: Q×{q['q_casts']}(-{q['mp_cost']}MP) 省 {q['hp_saved']} HP "
                f"({q['hp_saved_per_mp']} HP/MP)"
            )
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Chronicle of Scarlet live tactical advisor CLI.")
    parser.add_argument("--file", type=str, help="Analyze a single .save file.")
    parser.add_argument("--userdata", type=str, help="Analyze the latest save in a Godot userdata directory.")
    parser.add_argument("--passphrase", type=str, default=None, help="Optional passphrase (or MOTA_SCARLET_SAVE_PASS).")
    parser.add_argument("--db-dir", type=str, default=str(DEFAULT_SCARLET_DB_DIR))
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--json", action="store_true", help="Output structured JSON instead of Chinese text.")
    args = parser.parse_args(argv)

    db = ScarletDatabase(args.db_dir)
    if args.file:
        data = load_scarlet_save_file(args.file, passphrase=args.passphrase)
        snap = LiveSaveSnapshot.from_save_dict(data, source_path=args.file, mtime_ns=Path(args.file).stat().st_mtime_ns)
    elif args.userdata:
        watcher = ScarletSaveWatcher(args.userdata, passphrase=args.passphrase)
        ev = watcher.poll()
        if ev.snapshot is None:
            print("No save files found.")
            return 1
        snap = ev.snapshot
    else:
        parser.error("Provide either --file or --userdata")

    residual = align_snapshot_to_database(snap, db)
    report = generate_tactical_advice(residual, db, top_k=args.top_k)
    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(format_advice_text(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

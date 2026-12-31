"""Live residual-state multi-step Top-K route planner for Chronicle of Scarlet.

Given any live `ScarletResidualState` (from `scarlet.live_save`) across Challenge
modes (C1–C6), Main, or Side campaigns, builds a fast component-compressed
multi-room horizon simulator and searches multiple feasible multi-step routes:
- `balanced_optimal`: Best overall end-state combat value (HP + stats/level + keys + rooms unlocked)
- `hp_optimal`: Safest / highest remaining HP route with meaningful progress
- `growth_optimal`: Level-up, EXP, stat gem, and ability-seed growth priority
- `key_conserving`: Minimizes key/door expenditure while maximizing free & safe gains

Every returned route is independently replayed from the initial live state to
guarantee `replay_valid=True` and strict survival (`hp > 0`) on every step, and
honestly reports `exact=False` whenever an enemy carries unverified skills.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field, replace
import math
import time
from typing import Any, Optional

from scarlet.live_save import (
    ResidualRoomState,
    ScarletDatabase,
    ScarletResidualState,
)
from scarlet.universal_rules import (
    HeroEffectiveStats,
    apply_exp_gain,
    assess_monster_combat,
    compute_hero_effective_stats,
    forecast_next_level,
    is_ice_element_enemy,
    is_remnant_enemy,
)

_DOOR_KEY_INDEX = {1: 0, 2: 1, 3: 2, 4: 3}  # yellow, blue, red, green
_KEY_NAMES = ("黄钥匙", "蓝钥匙", "红钥匙", "绿钥匙")
_KEY_DICT_KEYS = ("yellow", "blue", "red", "green")

# Ability seed bonuses verified from C1_Relic / items.json
_ABILITY_SEED_BONUS: dict[int, tuple[str, int]] = {
    74: ("atk", 2),
    75: ("defense", 2),
    77: ("mdef", 6),
}

_CONSUMABLE_LABELS = {
    "HP": "生命回复",
    "MP": "魔力回复",
    "HPMAX": "最大生命",
    "MPMAX": "最大魔力",
    "ATK": "攻击",
    "DEF": "防御",
    "MDEF": "护盾",
    "SPD": "速度",
    "ALL": "全属性",
    "GOLD": "金币",
}


def _ev_pos(ev: dict[str, Any]) -> Optional[tuple[int, int]]:
    p = ev.get("live_pos") or ev.get("pos")
    if isinstance(p, (list, tuple)) and len(p) == 2:
        return (int(p[0]), int(p[1]))
    return None


@dataclass(frozen=True)
class IndexedEvent:
    eid: int
    kind: str  # "monster" | "door" | "consumable" | "item"
    room_id: str
    room_name: str
    pos: tuple[int, int]
    raw: dict[str, Any]
    is_blocker: bool = False
    is_remnant: bool = False
    is_ice: bool = False
    aura_bonus: float = 0.0
    aura_atk_bonus: float = 0.0
    aura_key: str = ""


@dataclass(frozen=True)
class _CompiledRoom:
    room_id: str
    room_name: str
    # Component adjacency: comp_id -> adjacent blocker event IDs
    comp_to_blockers: dict[int, tuple[int, ...]]
    # Blocker adjacency: blocker_eid -> (adjacent comp_ids, adjacent blocker_eids)
    blocker_adj_comps: dict[int, tuple[int, ...]]
    blocker_adj_blockers: dict[int, tuple[int, ...]]
    # Free events sitting inside each component or on a blocker cell
    comp_free_events: dict[int, tuple[int, ...]]
    blocker_free_events: dict[int, tuple[int, ...]]
    # Teleports originating from a component or blocker cell: -> list of (target_room, target_comp_or_blocker)
    comp_teleports: dict[int, tuple[tuple[str, str, int], ...]]
    blocker_teleports: dict[int, tuple[tuple[str, str, int], ...]]
    # Map (x, y) -> ("comp", cid) or ("blocker", eid)
    cell_node: dict[tuple[int, int], tuple[str, int]]
    # Monster event IDs in this room (for fast dynamic aura & remnant counts)
    monster_eids: tuple[int, ...]
    initial_remnant_kills: int


@dataclass(frozen=True)
class SimAction:
    kind: str  # "collect_free" | "pickup_hp" | "battle" | "battle_q" | "open_door" | "blood_heal"
    target_eid: int = -1  # event id for single-target actions; -1 for batch/self
    q_casts: int = 0


@dataclass(frozen=True)
class SimState:
    hero: HeroEffectiveStats
    keys: tuple[int, int, int, int]
    done_mask: int
    blocker_mask: int
    hp_lost: int = 0
    q_used: int = 0
    doors_opened: int = 0
    keys_spent: int = 0
    blood_points_spent: int = 0
    monsters_killed: int = 0
    levels_gained: int = 0
    ability_seeds: int = 0
    all_exact: bool = True
    unverified_skills: frozenset[str] = frozenset()

    def keys_dict(self) -> dict[str, int]:
        return {
            "yellow": self.keys[0],
            "blue": self.keys[1],
            "red": self.keys[2],
            "green": self.keys[3],
        }


@dataclass(frozen=True)
class RouteStep:
    step_index: int
    action_type: str
    title: str
    room_id: str
    room_name: str
    pos: tuple[int, int]
    hp_before: int
    hp_after: int
    mp_before: int
    mp_after: int
    cost_summary: str
    gain_summary: str
    reason: str
    exact: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_index": self.step_index,
            "action_type": self.action_type,
            "title": self.title,
            "room_id": self.room_id,
            "room_name": self.room_name,
            "pos": [self.pos[0], self.pos[1]],
            "hp_before": self.hp_before,
            "hp_after": self.hp_after,
            "mp_before": self.mp_before,
            "mp_after": self.mp_after,
            "cost_summary": self.cost_summary,
            "gain_summary": self.gain_summary,
            "reason": self.reason,
            "exact": self.exact,
        }


@dataclass(frozen=True)
class FeasibleRoute:
    route_id: str
    strategy_key: str
    strategy_label: str
    is_best: bool
    exact: bool
    replay_valid: bool
    unverified_skills: tuple[str, ...]
    summary: str
    score: float
    final_state: dict[str, Any]
    steps: tuple[RouteStep, ...]
    why_choose: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "route_id": self.route_id,
            "strategy_key": self.strategy_key,
            "strategy_label": self.strategy_label,
            "is_best": self.is_best,
            "exact": self.exact,
            "replay_valid": self.replay_valid,
            "unverified_skills": list(self.unverified_skills),
            "summary": self.summary,
            "score": round(self.score, 2),
            "final_state": dict(self.final_state),
            "steps": [s.to_dict() for s in self.steps],
            "why_choose": list(self.why_choose),
        }


@dataclass(frozen=True)
class RoutePlanBundle:
    best_route_id: Optional[str]
    routes: tuple[FeasibleRoute, ...]
    comparison_highlights: tuple[str, ...]
    search_stats: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "best_route_id": self.best_route_id,
            "route_count": len(self.routes),
            "routes": [r.to_dict() for r in self.routes],
            "comparison_highlights": list(self.comparison_highlights),
            "search_stats": dict(self.search_stats),
        }


def _parse_aura_value(raw: Any) -> float:
    if isinstance(raw, (int, float)):
        v = float(raw)
    elif isinstance(raw, str):
        s = raw.strip().rstrip("%")
        try:
            v = float(s)
            if "%" in raw:
                v /= 100.0
        except ValueError:
            v = 0.50
    else:
        v = 0.50
    if v > 2.0:
        v /= 100.0
    return v


class ResidualRouteEnv:
    """Fast component-compressed multi-room simulator built from `ScarletResidualState`."""

    def __init__(
        self,
        residual: ScarletResidualState,
        db: ScarletDatabase,
        level_data: dict[str, Any],
        *,
        max_room_hops: int = 3,
    ) -> None:
        self.residual = residual
        self.db = db
        self.level_data = level_data
        self.start_room = residual.snapshot.room_id
        self.start_pos = residual.snapshot.pos

        static_rooms = level_data.get("rooms", {})

        # 1. Discover horizon rooms within `max_room_hops` (traversing static teleports)
        room_hops: dict[str, int] = {self.start_room: 0}
        self._incoming_tp_pos: dict[str, set[tuple[int, int]]] = {}
        q: deque[str] = deque([self.start_room])
        while q:
            rid = q.popleft()
            hops = room_hops[rid]
            rroom = residual.rooms.get(rid)
            if rroom is None:
                continue
            for tp in rroom.teleports:
                tmap = str(tp.get("target_map") or "")
                tpos = tp.get("target_pos")
                if tmap and isinstance(tpos, (list, tuple)) and len(tpos) == 2:
                    self._incoming_tp_pos.setdefault(tmap, set()).add((int(tpos[0]), int(tpos[1])))
                if hops < max_room_hops and tmap and tmap in residual.rooms and tmap in static_rooms and tmap not in room_hops:
                    room_hops[tmap] = hops + 1
                    q.append(tmap)

        self.room_hops = room_hops
        self.events: list[IndexedEvent] = []
        self.rooms: dict[str, _CompiledRoom] = {}
        self._raw_teleports: dict[str, list[tuple[tuple[int, int], str, tuple[int, int]]]] = {}
        self._frontier_cache: dict[int, tuple[tuple[int, ...], tuple[int, ...], tuple[int, ...], int]] = {}

        # 2. Index events and compile floor connected components per room
        for rid in sorted(room_hops):
            sroom = static_rooms.get(rid)
            rroom = residual.rooms.get(rid)
            if sroom is None or rroom is None:
                continue
            self._compile_room(rid, sroom, rroom)

        # 3. Link teleports to compiled target nodes
        for rid, tp_list in self._raw_teleports.items():
            croom = self.rooms.get(rid)
            if croom is None:
                continue
            comp_tps: dict[int, list[tuple[str, str, int]]] = {}
            blk_tps: dict[int, list[tuple[str, str, int]]] = {}
            for src_pos, dst_room, dst_pos in tp_list:
                target_croom = self.rooms.get(dst_room)
                if target_croom is None:
                    continue
                src_node = croom.cell_node.get(src_pos)
                dst_node = target_croom.cell_node.get(dst_pos)
                if src_node is None or dst_node is None:
                    continue
                edge = (dst_room, dst_node[0], dst_node[1])
                if src_node[0] == "comp":
                    comp_tps.setdefault(src_node[1], []).append(edge)
                else:
                    blk_tps.setdefault(src_node[1], []).append(edge)
            self.rooms[rid] = replace(
                croom,
                comp_teleports={k: tuple(dict.fromkeys(v)) for k, v in comp_tps.items()},
                blocker_teleports={k: tuple(dict.fromkeys(v)) for k, v in blk_tps.items()},
            )

        # Resolve start node
        start_croom = self.rooms.get(self.start_room)
        self.start_node: Optional[tuple[str, str, int]] = None
        if start_croom is not None:
            sn = start_croom.cell_node.get(self.start_pos)
            if sn is not None:
                self.start_node = (self.start_room, sn[0], sn[1])
            elif start_croom.cell_node:
                # Fallback to nearest walkable cell in start room if start_pos is slightly off
                nearest = min(
                    start_croom.cell_node.items(),
                    key=lambda kv: abs(kv[0][0] - self.start_pos[0]) + abs(kv[0][1] - self.start_pos[1]),
                )
                self.start_node = (self.start_room, nearest[1][0], nearest[1][1])

        hero = compute_hero_effective_stats(residual.snapshot, db)
        ks = residual.snapshot.keys
        self.initial_state = SimState(
            hero=hero,
            keys=(
                int(ks.get("yellow", 0)),
                int(ks.get("blue", 0)),
                int(ks.get("red", 0)),
                int(ks.get("green", 0)),
            ),
            done_mask=0,
            blocker_mask=0,
        )

    def _compile_room(self, rid: str, sroom: dict[str, Any], rroom: ResidualRoomState) -> None:
        width = int(sroom.get("width", 25))
        height = int(sroom.get("height", 15))
        rname = rroom.map_name or str(sroom.get("map_name") or rid)

        blocked_static: set[tuple[int, int]] = set()
        for layer in ("wall_cells", "water_cells"):
            for cell in sroom.get(layer, ()):
                blocked_static.add((int(cell[0]), int(cell[1])))
        # Godot 4 archway/staircase teleports often sit on visual wall tiles;
        # carve out teleport cells and player start cell so portals remain walkable.
        for tp in rroom.teleports:
            tp_pos = _ev_pos(tp)
            if tp_pos is not None:
                blocked_static.discard(tp_pos)
        for in_pos in self._incoming_tp_pos.get(rid, ()):
            blocked_static.discard(in_pos)
        if rid == self.start_room:
            blocked_static.discard(self.start_pos)

        blocker_at_pos: dict[tuple[int, int], int] = {}
        monster_eids: list[int] = []

        # Count already-killed remnants in this room from static vs live monsters
        enemies_codex = self.db.get_codex("enemies").get("entries", {})
        alive_ev_names = {str(m.get("event") or "") for m in rroom.monsters}
        initial_remnant_kills = 0
        for sm in sroom.get("monsters", ()):
            if sm.get("easy_only"):
                continue
            ev_name = str(sm.get("event") or "")
            if ev_name and ev_name not in alive_ev_names and is_remnant_enemy(sm, enemies_codex):
                initial_remnant_kills += 1

        for m in rroom.monsters:
            pos = _ev_pos(m)
            if pos is None:
                continue
            skills = m.get("skills") or {}
            aura_bonus = _parse_aura_value(skills["不屈号令"]) if isinstance(skills, dict) and "不屈号令" in skills else 0.0
            aura_atk = _parse_aura_value(skills["愤怒之火"]) if isinstance(skills, dict) and "愤怒之火" in skills else 0.0
            eid = len(self.events)
            name = str(m.get("name") or "")
            self.events.append(
                IndexedEvent(
                    eid=eid,
                    kind="monster",
                    room_id=rid,
                    room_name=rname,
                    pos=pos,
                    raw=m,
                    is_blocker=True,
                    is_remnant=is_remnant_enemy(m, enemies_codex),
                    is_ice=is_ice_element_enemy(m, enemies_codex),
                    aura_bonus=aura_bonus,
                    aura_atk_bonus=aura_atk,
                    aura_key=str(name or m.get("enemy_id") or ""),
                )
            )
            blocker_at_pos[pos] = eid
            monster_eids.append(eid)

        for d in rroom.doors:
            pos = _ev_pos(d)
            if pos is None or pos in blocker_at_pos:
                continue
            eid = len(self.events)
            self.events.append(
                IndexedEvent(
                    eid=eid,
                    kind="door",
                    room_id=rid,
                    room_name=rname,
                    pos=pos,
                    raw=d,
                    is_blocker=True,
                )
            )
            blocker_at_pos[pos] = eid

        # Partition walkable non-blocker cells into connected components
        cell_node: dict[tuple[int, int], tuple[str, int]] = {}
        for pos, beid in blocker_at_pos.items():
            cell_node[pos] = ("blocker", beid)

        # Restrict walkable grid to active bounding box of walls/events (prevents
        # walking through unpadded outer void margins on levels without TileSet border padding)
        all_pts: list[tuple[int, int]] = list(blocked_static) + list(blocker_at_pos.keys())
        for ev_list in (rroom.consumables, rroom.items, rroom.teleports):
            for raw in ev_list:
                p = _ev_pos(raw)
                if p is not None:
                    all_pts.append(p)
        if rid == self.start_room:
            all_pts.append(self.start_pos)
        if all_pts:
            min_x = max(0, min(p[0] for p in all_pts))
            max_x = min(width - 1, max(p[0] for p in all_pts))
            min_y = max(0, min(p[1] for p in all_pts))
            max_y = min(height - 1, max(p[1] for p in all_pts))
        else:
            min_x, max_x, min_y, max_y = 0, width - 1, 0, height - 1

        comp_id = 0
        for y in range(min_y, max_y + 1):
            for x in range(min_x, max_x + 1):
                p = (x, y)
                if p in blocked_static or p in cell_node:
                    continue
                q: deque[tuple[int, int]] = deque([p])
                cell_node[p] = ("comp", comp_id)
                while q:
                    cx, cy = q.popleft()
                    for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                        nx, ny = cx + dx, cy + dy
                        if not (min_x <= nx <= max_x and min_y <= ny <= max_y):
                            continue
                        np = (nx, ny)
                        if np in blocked_static or np in cell_node:
                            continue
                        cell_node[np] = ("comp", comp_id)
                        q.append(np)
                comp_id += 1

        # Build component <-> blocker adjacency
        comp_to_blockers: dict[int, set[int]] = {}
        blocker_adj_comps: dict[int, set[int]] = {}
        blocker_adj_blockers: dict[int, set[int]] = {}
        for pos, beid in blocker_at_pos.items():
            bx, by = pos
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                np = (bx + dx, by + dy)
                nb = cell_node.get(np)
                if nb is None:
                    continue
                if nb[0] == "comp":
                    comp_to_blockers.setdefault(nb[1], set()).add(beid)
                    blocker_adj_comps.setdefault(beid, set()).add(nb[1])
                elif nb[0] == "blocker" and nb[1] != beid:
                    blocker_adj_blockers.setdefault(beid, set()).add(nb[1])

        # Attach consumables & items to their host component or blocker
        comp_free: dict[int, list[int]] = {}
        blk_free: dict[int, list[int]] = {}
        for kind, ev_list in (("consumable", rroom.consumables), ("item", rroom.items)):
            for raw in ev_list:
                pos = _ev_pos(raw)
                if pos is None:
                    continue
                host = cell_node.get(pos)
                if host is None:
                    continue
                eid = len(self.events)
                self.events.append(
                    IndexedEvent(
                        eid=eid,
                        kind=kind,
                        room_id=rid,
                        room_name=rname,
                        pos=pos,
                        raw=raw,
                        is_blocker=False,
                    )
                )
                if host[0] == "comp":
                    comp_free.setdefault(host[1], []).append(eid)
                else:
                    blk_free.setdefault(host[1], []).append(eid)

        # Record teleports
        tp_list: list[tuple[tuple[int, int], str, tuple[int, int]]] = []
        for tp in rroom.teleports:
            src_pos = _ev_pos(tp)
            tmap = str(tp.get("target_map") or "")
            tpos = tp.get("target_pos")
            if src_pos is not None and tmap in self.room_hops and isinstance(tpos, (list, tuple)) and len(tpos) == 2:
                tp_list.append((src_pos, tmap, (int(tpos[0]), int(tpos[1]))))
        self._raw_teleports[rid] = tp_list

        self.rooms[rid] = _CompiledRoom(
            room_id=rid,
            room_name=rname,
            comp_to_blockers={k: tuple(sorted(v)) for k, v in comp_to_blockers.items()},
            blocker_adj_comps={k: tuple(sorted(v)) for k, v in blocker_adj_comps.items()},
            blocker_adj_blockers={k: tuple(sorted(v)) for k, v in blocker_adj_blockers.items()},
            comp_free_events={k: tuple(v) for k, v in comp_free.items()},
            blocker_free_events={k: tuple(v) for k, v in blk_free.items()},
            comp_teleports={},
            blocker_teleports={},
            cell_node=cell_node,
            monster_eids=tuple(monster_eids),
            initial_remnant_kills=initial_remnant_kills,
        )

    def reachable_frontier(self, blocker_mask: int) -> tuple[tuple[int, ...], tuple[int, ...], tuple[int, ...], int]:
        """Return `(reachable_free_eids, frontier_monster_eids, frontier_door_eids, reachable_room_count)`.

        Cached by `blocker_mask` for near-O(1) multi-step search speed.
        """
        cached = self._frontier_cache.get(blocker_mask)
        if cached is not None:
            return cached
        if self.start_node is None:
            empty: tuple[tuple[int, ...], tuple[int, ...], tuple[int, ...], int] = ((), (), (), 0)
            self._frontier_cache[blocker_mask] = empty
            return empty

        visited: set[tuple[str, str, int]] = {self.start_node}
        q: deque[tuple[str, str, int]] = deque([self.start_node])
        free_eids: list[int] = []
        front_monsters: set[int] = set()
        front_doors: set[int] = set()
        visited_rooms: set[str] = {self.start_node[0]}

        while q:
            rid, nkind, nid = q.popleft()
            croom = self.rooms.get(rid)
            if croom is None:
                continue
            visited_rooms.add(rid)
            if nkind == "comp":
                free_eids.extend(croom.comp_free_events.get(nid, ()))
                for beid in croom.comp_to_blockers.get(nid, ()):
                    if blocker_mask & (1 << beid):
                        nxt = (rid, "blocker", beid)
                        if nxt not in visited:
                            visited.add(nxt)
                            q.append(nxt)
                    else:
                        if self.events[beid].kind == "monster":
                            front_monsters.add(beid)
                        else:
                            front_doors.add(beid)
                for tp_edge in croom.comp_teleports.get(nid, ()):
                    if tp_edge not in visited:
                        visited.add(tp_edge)
                        q.append(tp_edge)
            else:
                # Cleared blocker cell
                free_eids.extend(croom.blocker_free_events.get(nid, ()))
                for cid in croom.blocker_adj_comps.get(nid, ()):
                    nxt = (rid, "comp", cid)
                    if nxt not in visited:
                        visited.add(nxt)
                        q.append(nxt)
                for beid in croom.blocker_adj_blockers.get(nid, ()):
                    if blocker_mask & (1 << beid):
                        nxt = (rid, "blocker", beid)
                        if nxt not in visited:
                            visited.add(nxt)
                            q.append(nxt)
                    else:
                        if self.events[beid].kind == "monster":
                            front_monsters.add(beid)
                        else:
                            front_doors.add(beid)
                for tp_edge in croom.blocker_teleports.get(nid, ()):
                    if tp_edge not in visited:
                        visited.add(tp_edge)
                        q.append(tp_edge)

        res = (
            tuple(dict.fromkeys(free_eids)),
            tuple(sorted(front_monsters)),
            tuple(sorted(front_doors)),
            len(visited_rooms),
        )
        self._frontier_cache[blocker_mask] = res
        return res

    def room_combat_context(self, room_id: str, done_mask: int) -> tuple[float, float, int, int, int]:
        """Return `(aura_hp, aura_atk, remnant_kills, alive_remnants, alive_ice)` for `done_mask`."""
        croom = self.rooms.get(room_id)
        if croom is None:
            return 0.0, 0.0, 0, 0, 0
        hp_aura: dict[str, float] = {}
        atk_aura: dict[str, float] = {}
        remnant_kills = croom.initial_remnant_kills
        alive_remnants = 0
        alive_ice = 0
        for meid in croom.monster_eids:
            ev = self.events[meid]
            if done_mask & (1 << meid):
                if ev.is_remnant:
                    remnant_kills += 1
            else:
                if ev.is_remnant:
                    alive_remnants += 1
                if ev.is_ice:
                    alive_ice += 1
                if ev.aura_bonus > 0.0:
                    hp_aura[ev.aura_key] = max(hp_aura.get(ev.aura_key, 0.0), ev.aura_bonus)
                if ev.aura_atk_bonus > 0.0:
                    atk_aura[ev.aura_key] = max(atk_aura.get(ev.aura_key, 0.0), ev.aura_atk_bonus)
        return sum(hp_aura.values()), sum(atk_aura.values()), remnant_kills, alive_remnants, alive_ice

    def room_aura_and_remnants(self, room_id: str, done_mask: int) -> tuple[float, int]:
        aura_hp, _, rem_kills, _, _ = self.room_combat_context(room_id, done_mask)
        return aura_hp, rem_kills

    def _is_auto_free_event(self, ev: IndexedEvent, state: SimState) -> bool:
        if ev.kind == "consumable":
            ctype = str(ev.raw.get("type") or "")
            if ctype == "HP":
                return False  # Defer HP potions so they are not wasted at full HP
            if ctype == "MP":
                return state.hero.mp < state.hero.max_mp
            return ctype in ("ATK", "DEF", "MDEF", "SPD", "HPMAX", "MPMAX", "ALL", "GOLD")
        if ev.kind == "item":
            iid = int(ev.raw.get("item_id", 0) or 0)
            return iid in _DOOR_KEY_INDEX or bool(ev.raw.get("is_ability_seed")) or iid in _ABILITY_SEED_BONUS
        return False

    def apply_action(self, state: SimState, action: SimAction) -> Optional[tuple[SimState, RouteStep]]:
        """Execute `action` deterministically on `state`; returns `(next_state, RouteStep)` or None if illegal."""
        free_eids, front_mons, front_doors, _ = self.reachable_frontier(state.blocker_mask)

        if action.kind == "collect_free":
            to_pick = [
                eid
                for eid in free_eids
                if not (state.done_mask & (1 << eid)) and self._is_auto_free_event(self.events[eid], state)
            ]
            if not to_pick:
                return None
            hero = state.hero
            keys = list(state.keys)
            done = state.done_mask
            seeds = state.ability_seeds
            gains: list[str] = []
            first_ev = self.events[to_pick[0]]

            for eid in to_pick:
                ev = self.events[eid]
                done |= 1 << eid
                if ev.kind == "consumable":
                    ctype = str(ev.raw.get("type") or "")
                    val = int(ev.raw.get("value", 0) or 0)
                    if ctype == "ATK":
                        hero = replace(hero, atk=hero.atk + val, base_atk=hero.base_atk + val)
                        gains.append(f"攻+{val}")
                    elif ctype == "DEF":
                        hero = replace(hero, defense=hero.defense + val, base_def=hero.base_def + val)
                        gains.append(f"防+{val}")
                    elif ctype == "MDEF":
                        hero = replace(hero, mdef=hero.mdef + val, base_mdef=hero.base_mdef + val)
                        gains.append(f"盾+{val}")
                    elif ctype == "SPD":
                        hero = replace(hero, spd=hero.spd + val, base_spd=hero.base_spd + val)
                        gains.append(f"速+{val}")
                    elif ctype == "HPMAX":
                        new_max = hero.max_hp + val
                        new_hp = min(new_max, hero.hp + val // 2)
                        hero = replace(hero, max_hp=new_max, hp=new_hp)
                        gains.append(f"上限+{val}")
                    elif ctype == "MPMAX":
                        new_mmp = hero.max_mp + val
                        hero = replace(hero, max_mp=new_mmp, mp=min(new_mmp, hero.mp + val))
                        gains.append(f"魔上限+{val}")
                    elif ctype == "MP":
                        hero = replace(hero, mp=min(hero.max_mp, hero.mp + val))
                        gains.append(f"MP+{val}")
                    elif ctype == "ALL":
                        hero = replace(
                            hero,
                            atk=hero.atk + val,
                            defense=hero.defense + val,
                            mdef=hero.mdef + val,
                            spd=hero.spd + val,
                            base_atk=hero.base_atk + val,
                            base_def=hero.base_def + val,
                            base_mdef=hero.base_mdef + val,
                            base_spd=hero.base_spd + val,
                        )
                        gains.append(f"全属性+{val}")
                    elif ctype == "GOLD":
                        hero = replace(hero, gold=hero.gold + val)
                        gains.append(f"金币+{val}")
                elif ev.kind == "item":
                    iid = int(ev.raw.get("item_id", 0) or 0)
                    val = max(1, int(ev.raw.get("value", 1) or 1))
                    if iid in _DOOR_KEY_INDEX:
                        kidx = _DOOR_KEY_INDEX[iid]
                        keys[kidx] += val
                        gains.append(f"{_KEY_NAMES[kidx]}×{val}")
                    if ev.raw.get("is_ability_seed") or iid in _ABILITY_SEED_BONUS:
                        seeds += 1
                        bonus = _ABILITY_SEED_BONUS.get(iid)
                        if bonus is not None:
                            stat_k, bval = bonus
                            if stat_k == "atk":
                                hero = replace(hero, atk=hero.atk + bval, base_atk=hero.base_atk + bval)
                            elif stat_k == "defense":
                                hero = replace(hero, defense=hero.defense + bval, base_def=hero.base_def + bval)
                            elif stat_k == "mdef":
                                hero = replace(hero, mdef=hero.mdef + bval, base_mdef=hero.base_mdef + bval)
                            gains.append(f"{ev.raw.get('name', '能力之种')}(+{bval})")
                        else:
                            gains.append(str(ev.raw.get("name", "能力之种")))

            nxt = replace(
                state,
                hero=hero,
                keys=(keys[0], keys[1], keys[2], keys[3]),
                done_mask=done,
                ability_seeds=seeds,
            )
            gain_str = "、".join(gains[:6]) + (f" 等{len(gains)}项" if len(gains) > 6 else "")
            step = RouteStep(
                step_index=0,
                action_type="collect_free",
                title=f"拾取可达免费补给 ({len(to_pick)} 项)",
                room_id=first_ev.room_id,
                room_name=first_ev.room_name,
                pos=first_ev.pos,
                hp_before=state.hero.hp,
                hp_after=hero.hp,
                mp_before=state.hero.mp,
                mp_after=hero.mp,
                cost_summary="无损",
                gain_summary=gain_str,
                reason="零战损永久成长/钥匙资源，先拾取再接战严格更优",
                exact=True,
            )
            return nxt, step

        if action.kind == "pickup_hp":
            eid = action.target_eid
            if eid not in free_eids or (state.done_mask & (1 << eid)):
                return None
            ev = self.events[eid]
            if ev.kind != "consumable" or str(ev.raw.get("type") or "") != "HP":
                return None
            if state.hero.hp >= state.hero.max_hp:
                return None
            val = int(ev.raw.get("value", 0) or 0)
            healed = min(state.hero.max_hp - state.hero.hp, val)
            if healed <= 0:
                return None
            hero = replace(state.hero, hp=state.hero.hp + healed)
            nxt = replace(state, hero=hero, done_mask=state.done_mask | (1 << eid))
            step = RouteStep(
                step_index=0,
                action_type="pickup_hp",
                title=f"拾取血瓶 (+{val} HP)",
                room_id=ev.room_id,
                room_name=ev.room_name,
                pos=ev.pos,
                hp_before=state.hero.hp,
                hp_after=hero.hp,
                mp_before=state.hero.mp,
                mp_after=hero.mp,
                cost_summary="无损",
                gain_summary=f"HP+{healed}",
                reason=f"补充生命值至 {hero.hp}/{hero.max_hp}，保障后续战斗安全线",
                exact=True,
            )
            return nxt, step

        if action.kind == "blood_heal":
            if state.hero.blood_point <= 0 or state.hero.hp >= state.hero.max_hp:
                return None
            heal = min(state.hero.max_hp - state.hero.hp, math.floor(state.hero.max_hp * 0.20))
            if heal <= 0:
                return None
            hero = replace(
                state.hero,
                hp=state.hero.hp + heal,
                blood_point=state.hero.blood_point - 1,
            )
            nxt = replace(state, hero=hero, blood_points_spent=state.blood_points_spent + 1)
            rname = self.rooms[self.start_room].room_name if self.start_room in self.rooms else self.start_room
            step = RouteStep(
                step_index=0,
                action_type="blood_heal",
                title="按 F 使用 1 点血点回血",
                room_id=self.start_room,
                room_name=rname,
                pos=self.start_pos,
                hp_before=state.hero.hp,
                hp_after=hero.hp,
                mp_before=state.hero.mp,
                mp_after=hero.mp,
                cost_summary="血点-1",
                gain_summary=f"HP+{heal}",
                reason=f"恢复 20% 最大生命至 {hero.hp}/{hero.max_hp}，解锁高收益战斗或重激活【威压】",
                exact=True,
            )
            return nxt, step

        if action.kind == "open_door":
            eid = action.target_eid
            if eid not in front_doors or (state.blocker_mask & (1 << eid)):
                return None
            ev = self.events[eid]
            d = ev.raw
            item_id = int(d.get("check_item_id", 0) or 0)
            cost_val = max(1, int(d.get("check_item_value", 1) or 1))
            cost_item = bool(d.get("cost_item", True))
            keys = list(state.keys)
            hero = state.hero
            keys_spent = state.keys_spent
            bp_spent = state.blood_points_spent
            hp_lost = state.hp_lost

            if item_id in _DOOR_KEY_INDEX:
                kidx = _DOOR_KEY_INDEX[item_id]
                if keys[kidx] >= cost_val:
                    if cost_item:
                        keys[kidx] -= cost_val
                        keys_spent += cost_val
                    cost_desc = f"{_KEY_NAMES[kidx]}×{cost_val}" if cost_item else f"检验{_KEY_NAMES[kidx]}"
                elif cost_item and item_id in (1, 2, 3) and hero.blood_point >= cost_val:
                    hero = replace(hero, blood_point=hero.blood_point - cost_val)
                    bp_spent += cost_val
                    cost_desc = f"血点强开×{cost_val}（替{_KEY_NAMES[kidx]}）"
                else:
                    return None
            elif item_id == 97 or "血" in str(d.get("check_item_name") or ""):
                if hero.blood_point >= cost_val:
                    hero = replace(hero, blood_point=hero.blood_point - cost_val)
                    bp_spent += cost_val
                    cost_desc = f"血点×{cost_val}"
                else:
                    return None
            else:
                return None  # Script/variable gate cannot be opened directly

            new_blocker = state.blocker_mask | (1 << eid)
            _, _, _, rooms_before = self.reachable_frontier(state.blocker_mask)
            _, _, _, rooms_after = self.reachable_frontier(new_blocker)
            nxt = replace(
                state,
                hero=hero,
                keys=(keys[0], keys[1], keys[2], keys[3]),
                done_mask=state.done_mask | (1 << eid),
                blocker_mask=new_blocker,
                doors_opened=state.doors_opened + 1,
                keys_spent=keys_spent,
                blood_points_spent=bp_spent,
                hp_lost=hp_lost,
            )
            door_name = str(d.get("check_item_name") or "门")
            gain_note = f"解锁新区域 (+{rooms_after - rooms_before} 房)" if rooms_after > rooms_before else "打通门后通道与补给"
            step = RouteStep(
                step_index=0,
                action_type="open_door",
                title=f"开启 {door_name}门",
                room_id=ev.room_id,
                room_name=ev.room_name,
                pos=ev.pos,
                hp_before=state.hero.hp,
                hp_after=hero.hp,
                mp_before=state.hero.mp,
                mp_after=hero.mp,
                cost_summary=cost_desc,
                gain_summary=gain_note,
                reason=f"消耗 {cost_desc} 打开门后区域",
                exact=True,
            )
            return nxt, step

        if action.kind in ("battle", "battle_q"):
            eid = action.target_eid
            if eid not in front_mons or (state.blocker_mask & (1 << eid)):
                return None
            ev = self.events[eid]
            aura_hp, aura_atk, rem_kills, alive_rem, alive_ice = self.room_combat_context(ev.room_id, state.done_mask)
            assess = assess_monster_combat(
                state.hero,
                ev.raw,
                room_id=ev.room_id,
                aura_max_hp_bonus=aura_hp,
                aura_atk_bonus=aura_atk,
                remnant_kills_on_map=rem_kills,
                alive_remnants_on_map=alive_rem,
                alive_ice_on_map=alive_ice,
                evaluate_q_chip=(action.kind == "battle_q"),
            )
            if action.kind == "battle":
                if assess.loss is None or assess.loss >= state.hero.hp:
                    return None
                net_loss = assess.loss
                mp_delta = assess.post_battle_mp_gain
                q_casts = 0
                cost_desc = f"战损 {assess.loss} HP"
                title = f"击杀 {assess.name}"
            else:
                if assess.q_casts <= 0 or assess.q_net_hp_loss is None:
                    return None
                if state.hero.mp < assess.q_mp_cost:
                    return None
                if assess.q_net_hp_loss >= state.hero.hp:
                    return None
                net_loss = assess.q_net_hp_loss
                mp_delta = -assess.q_mp_cost + (0 if assess.q_kills_without_melee else assess.post_battle_mp_gain)
                q_casts = assess.q_casts
                if assess.q_kills_without_melee:
                    cost_desc = f"Q×{q_casts} (-{assess.q_mp_cost}MP, 净回 {-net_loss} HP)"
                    title = f"Q×{q_casts} 无伤点杀 {assess.name}"
                else:
                    cost_desc = f"Q×{q_casts} (-{assess.q_mp_cost}MP) + 净损 {net_loss} HP"
                    title = f"Q×{q_casts} 削血击杀 {assess.name}"

            new_hp = min(state.hero.max_hp, state.hero.hp - net_loss) if net_loss < 0 else (state.hero.hp - net_loss)
            if new_hp <= 0:
                return None
            new_mp = max(0, min(state.hero.max_mp, state.hero.mp + mp_delta)) if mp_delta > 0 else max(0, state.hero.mp + mp_delta)
            hero_post = replace(
                state.hero,
                hp=new_hp,
                mp=new_mp,
                gold=state.hero.gold + assess.gold,
            )
            hero_after, lvls = apply_exp_gain(hero_post, assess.exp, self.db)

            gains: list[str] = []
            if assess.exp > 0:
                gains.append(f"EXP+{assess.exp}")
            if assess.gold > 0:
                gains.append(f"金币+{assess.gold}")
            if lvls > 0:
                gains.append(f"升至 Lv.{hero_after.level}!")
            if mp_delta > 0:
                gains.append(f"MP+{mp_delta}")

            nxt = replace(
                state,
                hero=hero_after,
                done_mask=state.done_mask | (1 << eid),
                blocker_mask=state.blocker_mask | (1 << eid),
                hp_lost=state.hp_lost + max(0, net_loss),
                q_used=state.q_used + q_casts,
                monsters_killed=state.monsters_killed + 1,
                levels_gained=state.levels_gained + lvls,
                all_exact=state.all_exact and assess.exact,
                unverified_skills=state.unverified_skills | frozenset(assess.unverified_skills),
            )
            reason = (
                f"Q×{q_casts} 较裸打省 {assess.q_hp_saved} HP"
                if q_casts > 0
                else (f"触发升级 Lv.{hero_after.level}" if lvls > 0 else "推进通道并积累经验/回魔")
            )
            if assess.overworld_hazards:
                reason += f"（⚠地图机制：{'/'.join(assess.overworld_hazards)}）"
            step = RouteStep(
                step_index=0,
                action_type=action.kind,
                title=title,
                room_id=ev.room_id,
                room_name=ev.room_name,
                pos=ev.pos,
                hp_before=state.hero.hp,
                hp_after=hero_after.hp,
                mp_before=state.hero.mp,
                mp_after=hero_after.mp,
                cost_summary=cost_desc,
                gain_summary="、".join(gains) if gains else "打通路径",
                reason=reason,
                exact=assess.exact,
            )
            return nxt, step

        return None


def verify_route_replay(
    env: ResidualRouteEnv,
    initial_state: SimState,
    actions: list[SimAction] | tuple[SimAction, ...],
) -> tuple[bool, SimState, list[RouteStep]]:
    """Independently replay a planned action sequence from `initial_state`."""
    cur = initial_state
    steps: list[RouteStep] = []
    for idx, act in enumerate(actions, start=1):
        res = env.apply_action(cur, act)
        if res is None:
            return False, cur, steps
        nxt, step = res
        if nxt.hero.hp <= 0:
            return False, nxt, steps
        steps.append(replace(step, step_index=idx))
        cur = nxt
    return True, cur, steps


def _score_state(
    env: ResidualRouteEnv,
    init_state: SimState,
    state: SimState,
    strategy: str,
) -> float:
    """Evaluate terminal state quality under a named strategic objective."""
    h0 = init_state.hero
    h = state.hero
    _, _, _, rooms_now = env.reachable_frontier(state.blocker_mask)
    _, _, _, rooms_init = env.reachable_frontier(init_state.blocker_mask)
    new_rooms = max(0, rooms_now - rooms_init)

    d_hp = h.hp - h0.hp
    d_max_hp = h.max_hp - h0.max_hp
    d_atk = h.atk - h0.atk
    d_def = h.defense - h0.defense
    d_mdef = h.mdef - h0.mdef
    d_spd = h.spd - h0.spd
    d_mp = h.mp - h0.mp
    d_keys = sum(state.keys) - sum(init_state.keys)
    d_exp_total = (h.exp - h0.exp) + state.levels_gained * 350

    stat_val = (
        d_atk * 220.0
        + d_def * 180.0
        + d_mdef * 32.0
        + d_spd * 65.0
        + d_max_hp * 0.75
        + state.levels_gained * 450.0
        + state.ability_seeds * 650.0
    )
    progress_val = state.monsters_killed * 45.0 + new_rooms * 180.0 + d_exp_total * 0.55

    bp_cost = max(260.0, h0.max_hp * 0.30)

    if strategy == "hp_optimal":
        # Strongly prioritize remaining HP & low damage taken while still rewarding real progress
        return (
            h.hp * 1.45
            - state.hp_lost * 0.90
            + stat_val * 0.85
            + progress_val * 0.60
            + d_keys * 120.0
            - state.blood_points_spent * (bp_cost * 1.45)
            + d_mp * 12.0
        )

    if strategy == "growth_optimal":
        # Prioritize level-ups, EXP, ATK/DEF/MDEF gems, and ability seeds
        return (
            h.hp * 0.60
            + stat_val * 1.85
            + d_exp_total * 1.40
            + state.levels_gained * 700.0
            + state.ability_seeds * 900.0
            + new_rooms * 240.0
            + d_keys * 90.0
            - state.blood_points_spent * (bp_cost * 0.95)
        )

    if strategy == "key_conserving":
        # Strongly penalize spending keys/opening doors unless net value is overwhelming
        return (
            h.hp * 1.05
            + stat_val * 1.10
            + progress_val * 0.85
            + d_keys * 340.0
            - state.keys_spent * 420.0
            - state.doors_opened * 180.0
            - state.blood_points_spent * (bp_cost * 1.15)
        )

    # balanced_optimal
    return (
        h.hp * 1.00
        + stat_val * 1.25
        + progress_val * 1.00
        + d_keys * 150.0
        + d_mp * 14.0
        - state.blood_points_spent * (bp_cost * 1.15)
    )


def _generate_candidate_actions(
    env: ResidualRouteEnv,
    state: SimState,
    *,
    allow_doors: bool = True,
    max_branch: int = 12,
) -> list[SimAction]:
    """Generate prioritized legal macro actions from `state`."""
    free_eids, front_mons, front_doors, _ = env.reachable_frontier(state.blocker_mask)

    # 1. Strictly dominating free non-HP upgrades collected first in one atomic step
    if any(not (state.done_mask & (1 << eid)) and env._is_auto_free_event(env.events[eid], state) for eid in free_eids):
        return [SimAction(kind="collect_free")]

    actions: list[tuple[float, SimAction]] = []

    # 2. Frontier monsters (melee + high-value Q chip/kill)
    for meid in front_mons:
        ev = env.events[meid]
        aura_hp, aura_atk, rem_kills, alive_rem, alive_ice = env.room_combat_context(ev.room_id, state.done_mask)
        assess = assess_monster_combat(
            state.hero,
            ev.raw,
            room_id=ev.room_id,
            aura_max_hp_bonus=aura_hp,
            aura_atk_bonus=aura_atk,
            remnant_kills_on_map=rem_kills,
            alive_remnants_on_map=alive_rem,
            alive_ice_on_map=alive_ice,
            evaluate_q_chip=True,
        )
        if assess.loss is not None and assess.loss < state.hero.hp:
            # Prefer low-loss / high-EXP monsters first when branching
            prio = assess.exp * 3.0 + assess.gold * 0.5 - assess.loss * 0.8 + (200.0 if assess.exact else 0.0)
            actions.append((prio, SimAction(kind="battle", target_eid=meid)))
        if (
            assess.q_casts > 0
            and assess.q_net_hp_loss is not None
            and assess.q_net_hp_loss < state.hero.hp
            and state.hero.mp >= assess.q_mp_cost
            and (assess.q_kills_without_melee or assess.q_hp_saved >= 45)
        ):
            prio_q = assess.exp * 3.0 + assess.q_hp_saved * 1.2 - assess.q_net_hp_loss * 0.7 - assess.q_mp_cost * 12.0
            actions.append((prio_q, SimAction(kind="battle_q", target_eid=meid, q_casts=assess.q_casts)))

    # 3. Frontier doors (keys or blood-point fallback on yellow/blue/red doors)
    if allow_doors:
        for deid in front_doors:
            d = env.events[deid].raw
            item_id = int(d.get("check_item_id", 0) or 0)
            cost_val = max(1, int(d.get("check_item_value", 1) or 1))
            cost_item = bool(d.get("cost_item", True))
            if item_id in _DOOR_KEY_INDEX and state.keys[_DOOR_KEY_INDEX[item_id]] >= cost_val:
                actions.append((120.0 - cost_val * 25.0, SimAction(kind="open_door", target_eid=deid)))
            elif cost_item and item_id in (1, 2, 3) and state.hero.blood_point >= cost_val:
                actions.append((55.0 - cost_val * 35.0, SimAction(kind="open_door", target_eid=deid)))
            elif (item_id == 97 or "血" in str(d.get("check_item_name") or "")) and state.hero.blood_point >= cost_val:
                actions.append((60.0 - cost_val * 40.0, SimAction(kind="open_door", target_eid=deid)))

    # 4. Deferred HP potions (only when injured enough to use >= 50% of potion or low HP)
    if state.hero.hp < state.hero.max_hp:
        missing = state.hero.max_hp - state.hero.hp
        best_hp_eids: list[tuple[int, int]] = []
        for eid in free_eids:
            if state.done_mask & (1 << eid):
                continue
            ev = env.events[eid]
            if ev.kind == "consumable" and str(ev.raw.get("type") or "") == "HP":
                val = int(ev.raw.get("value", 0) or 0)
                if missing >= val * 0.5 or state.hero.hp * 2 <= state.hero.max_hp:
                    best_hp_eids.append((min(missing, val), eid))
        best_hp_eids.sort(reverse=True)
        for healed, eid in best_hp_eids[:2]:
            actions.append((40.0 + healed * 0.25, SimAction(kind="pickup_hp", target_eid=eid)))

    # 5. Blood-point heal (`F`) when injured (< 65% HP or no survivable battles)
    has_battle = any(a.kind in ("battle", "battle_q") for _, a in actions)
    if (
        state.hero.blood_point > 0
        and state.hero.hp < state.hero.max_hp
        and (state.hero.hp * 100 < state.hero.max_hp * 65 or not has_battle)
    ):
        actions.append((25.0, SimAction(kind="blood_heal")))

    actions.sort(key=lambda x: x[0], reverse=True)
    return [a for _, a in actions[:max_branch]]


def _run_strategy_beam(
    env: ResidualRouteEnv,
    strategy: str,
    *,
    horizon_steps: int,
    beam_width: int,
    deadline: float,
    allow_doors: bool = True,
) -> tuple[list[tuple[float, SimState, tuple[SimAction, ...]]], int]:
    """Run bounded beam search under `strategy`; returns top terminal candidates and expanded count."""
    s0 = env.initial_state
    layer: list[tuple[float, SimState, tuple[SimAction, ...]]] = [(0.0, s0, ())]
    best_pool: list[tuple[float, SimState, tuple[SimAction, ...]]] = []
    expanded = 0

    for _depth in range(horizon_steps):
        if not layer or time.perf_counter() >= deadline:
            break
        next_by_sig: dict[tuple[Any, ...], tuple[float, SimState, tuple[SimAction, ...]]] = {}
        for _, state, acts in layer:
            if time.perf_counter() >= deadline:
                break
            expanded += 1
            cand_actions = _generate_candidate_actions(env, state, allow_doors=allow_doors)
            if not cand_actions:
                if acts:
                    sc = _score_state(env, s0, state, strategy)
                    best_pool.append((sc, state, acts))
                continue
            for act in cand_actions:
                res = env.apply_action(state, act)
                if res is None:
                    continue
                nxt, _ = res
                nxt_acts = acts + (act,)
                sc = _score_state(env, s0, nxt, strategy)
                sig = (nxt.done_mask, nxt.keys, nxt.hero.blood_point, nxt.hero.mp // 2)
                prev = next_by_sig.get(sig)
                if prev is None or sc > prev[0] or (sc == prev[0] and nxt.hero.hp > prev[1].hero.hp):
                    next_by_sig[sig] = (sc, nxt, nxt_acts)

        if not next_by_sig:
            break
        ranked = sorted(next_by_sig.values(), key=lambda item: (item[0], item[1].hero.hp), reverse=True)
        # Keep best states at every depth (in case deeper moves only worsen HP)
        best_pool.extend(ranked[:4])
        layer = ranked[:beam_width]

    best_pool.extend(item for item in layer if item[2])
    best_pool.sort(key=lambda item: (item[0], item[1].hero.hp), reverse=True)
    return best_pool, expanded


def _build_route_summary(init_state: SimState, end_state: SimState, step_count: int) -> str:
    h0, h = init_state.hero, end_state.hero
    d_hp = h.hp - h0.hp
    hp_sign = f"+{d_hp}" if d_hp >= 0 else str(d_hp)
    parts = [f"{step_count}步", f"HP {h0.hp}→{h.hp} ({hp_sign})"]
    if end_state.levels_gained > 0:
        parts.append(f"Lv.{h0.level}→{h.level}")
    stat_gains = []
    if h.atk > h0.atk:
        stat_gains.append(f"攻+{h.atk - h0.atk}")
    if h.defense > h0.defense:
        stat_gains.append(f"防+{h.defense - h0.defense}")
    if h.mdef > h0.mdef:
        stat_gains.append(f"盾+{h.mdef - h0.mdef}")
    if stat_gains:
        parts.append(" ".join(stat_gains))
    if end_state.keys_spent > 0:
        parts.append(f"耗钥 {end_state.keys_spent}")
    elif end_state.doors_opened == 0 and end_state.monsters_killed > 0:
        parts.append("0耗钥")
    if end_state.q_used > 0:
        parts.append(f"Q×{end_state.q_used}")
    return " · ".join(parts)


def plan_live_routes(
    residual: ScarletResidualState,
    db: ScarletDatabase,
    *,
    top_routes: int = 4,
    horizon_steps: int = 7,
    beam_width: int = 32,
    max_room_hops: int = 3,
    time_budget_ms: float = 400.0,
) -> RoutePlanBundle:
    """Search and replay-verify Top-K distinct feasible multi-step routes from live save state."""
    t0 = time.perf_counter()
    if not residual.level_file:
        return RoutePlanBundle(
            best_route_id=None,
            routes=(),
            comparison_highlights=("未能将当前存档映射到静态关卡数据库，无法规划多步路线。",),
            search_stats={"expanded_states": 0, "elapsed_ms": 0.0, "horizon_steps": horizon_steps, "rooms_in_scope": 0},
        )

    level_data = db.load_level(residual.level_file)
    env = ResidualRouteEnv(residual, db, level_data, max_room_hops=max_room_hops)
    s0 = env.initial_state
    _, _, _, init_rooms = env.reachable_frontier(s0.blocker_mask)

    strategies = (
        ("balanced_optimal", "综合最优路线", True),
        ("key_conserving", "省钥匙发育路线", False),
        ("hp_optimal", "最省血安全路线", True),
        ("growth_optimal", "冲级/属性成长路线", True),
    )

    total_expanded = 0
    selected_raw: list[tuple[str, str, float, SimState, tuple[SimAction, ...]]] = []
    seen_done_masks: set[int] = set()
    per_strat_ms = max(40.0, time_budget_ms / len(strategies))

    for strat_key, strat_label, allow_doors in strategies:
        deadline = time.perf_counter() + per_strat_ms / 1000.0
        pool, exp = _run_strategy_beam(
            env,
            strat_key,
            horizon_steps=horizon_steps,
            beam_width=beam_width,
            deadline=deadline,
            allow_doors=allow_doors,
        )
        total_expanded += exp

        # First pass: prefer a route whose cleared set differs AND differs meaningfully in outcome
        picked = None
        for sc, st, acts in pool:
            if not acts:
                continue
            if st.done_mask in seen_done_masks:
                continue
            # Prefer a route that either differs in keys/doors/levels or diverges early
            if strat_key != "balanced_optimal" and selected_raw:
                prev_st, prev_acts = selected_raw[0][3], selected_raw[0][4]
                same_outcome = (
                    st.hero.hp == prev_st.hero.hp
                    and st.keys_spent == prev_st.keys_spent
                    and st.levels_gained == prev_st.levels_gained
                    and st.hero.atk == prev_st.hero.atk
                    and st.hero.defense == prev_st.hero.defense
                )
                if same_outcome:
                    continue
            picked = (strat_key, strat_label, sc, st, acts)
            break
        if picked is not None:
            seen_done_masks.add(picked[3].done_mask)
            selected_raw.append(picked)

    # If fewer than `top_routes` found, mine diverse alternative branches from balanced_optimal
    if len(selected_raw) < top_routes:
        deadline = time.perf_counter() + 0.08
        extra_pool, exp = _run_strategy_beam(
            env,
            "balanced_optimal",
            horizon_steps=horizon_steps,
            beam_width=beam_width,
            deadline=deadline,
            allow_doors=True,
        )
        total_expanded += exp
        for sc, st, acts in extra_pool:
            if len(selected_raw) >= top_routes:
                break
            if not acts:
                continue
            if any(prev_st.done_mask == st.done_mask for _, _, _, prev_st, _ in selected_raw):
                continue
            selected_raw.append(("alternative", f"备选可行路线 #{len(selected_raw) + 1}", sc, st, acts))

    # Replay-verify every selected route and build rich FeasibleRoute cards
    verified_routes: list[FeasibleRoute] = []
    for idx, (strat_key, strat_label, _raw_sc, _st, acts) in enumerate(selected_raw[: max(1, top_routes)], start=1):
        ok, replayed_end, step_objs = verify_route_replay(env, s0, acts)
        if not ok or not step_objs:
            continue
        _, _, _, end_rooms = env.reachable_frontier(replayed_end.blocker_mask)
        balanced_score = _score_state(env, s0, replayed_end, "balanced_optimal")

        why: list[str] = []
        if replayed_end.levels_gained > 0:
            why.append(f"路线内升级 +{replayed_end.levels_gained} 级（到达 Lv.{replayed_end.hero.level}），显著降低后续战损")
        if replayed_end.ability_seeds > 0:
            why.append(f"收集 {replayed_end.ability_seeds} 颗能力之种，直接推进挑战目标")
        if end_rooms > init_rooms:
            why.append(f"新解锁 +{end_rooms - init_rooms} 个可达房间")
        if replayed_end.keys_spent == 0:
            why.append("全程 0 钥匙消耗，保留后续开门灵活性")
        else:
            why.append(f"消耗 {replayed_end.keys_spent} 把钥匙换取门后成长/通路")
        if replayed_end.q_used > 0:
            why.append(f"合理穿插 Q 血嗜斩 ×{replayed_end.q_used} 压低高伤怪战损")
        if not replayed_end.all_exact:
            why.append(f"含未源码校验特性（{', '.join(sorted(replayed_end.unverified_skills))}），战损为近似值")

        h = replayed_end.hero
        h0 = s0.hero
        final_dict = {
            "hp": h.hp,
            "max_hp": h.max_hp,
            "net_hp_delta": h.hp - h0.hp,
            "hp_lost": replayed_end.hp_lost,
            "mp": h.mp,
            "max_mp": h.max_mp,
            "level": h.level,
            "exp": h.exp,
            "levels_gained": replayed_end.levels_gained,
            "atk": h.atk,
            "defense": h.defense,
            "mdef": h.mdef,
            "spd": h.spd,
            "keys": replayed_end.keys_dict(),
            "keys_spent": replayed_end.keys_spent,
            "blood_point": h.blood_point,
            "blood_points_spent": replayed_end.blood_points_spent,
            "monsters_killed": replayed_end.monsters_killed,
            "doors_opened": replayed_end.doors_opened,
            "rooms_unlocked": max(0, end_rooms - init_rooms),
            "ability_seeds": replayed_end.ability_seeds,
        }
        verified_routes.append(
            FeasibleRoute(
                route_id=f"R{idx}_{strat_key}",
                strategy_key=strat_key,
                strategy_label=strat_label,
                is_best=(idx == 1),
                exact=replayed_end.all_exact,
                replay_valid=True,
                unverified_skills=tuple(sorted(replayed_end.unverified_skills)),
                summary=_build_route_summary(s0, replayed_end, len(step_objs)),
                score=balanced_score,
                final_state=final_dict,
                steps=tuple(step_objs),
                why_choose=tuple(why[:4]),
            )
        )

    # Mark the highest balanced-score verified route as `is_best`
    best_id: Optional[str] = None
    if verified_routes:
        best_idx = max(range(len(verified_routes)), key=lambda i: (verified_routes[i].score, verified_routes[i].final_state["hp"]))
        verified_routes = [
            replace(r, is_best=(i == best_idx))
            for i, r in enumerate(verified_routes)
        ]
        # Put best route first for immediate visual clarity
        verified_routes.sort(key=lambda r: (not r.is_best, -r.score))
        best_id = verified_routes[0].route_id

    # Build concise side-by-side comparison highlights
    highlights: list[str] = []
    if len(verified_routes) >= 2:
        top = verified_routes[0]
        alt = verified_routes[1]
        hp_diff = top.final_state["hp"] - alt.final_state["hp"]
        key_diff = top.final_state["keys_spent"] - alt.final_state["keys_spent"]
        lvl_diff = top.final_state["level"] - alt.final_state["level"]
        bits = []
        if hp_diff != 0:
            bits.append(f"终态血量 {'多留' if hp_diff > 0 else '少留'} {abs(hp_diff)} HP")
        if lvl_diff != 0:
            bits.append(f"等级 {'领先' if lvl_diff > 0 else '落后'} {abs(lvl_diff)} 级")
        if key_diff != 0:
            bits.append(f"{'多耗' if key_diff > 0 else '少耗'} {abs(key_diff)} 把钥匙")
        if bits:
            highlights.append(f"最优路线【{top.strategy_label}】对比【{alt.strategy_label}】：{'，'.join(bits)}。")
        safest = max(verified_routes, key=lambda r: r.final_state["hp"])
        highlights.append(
            f"最高残血结果：【{safest.strategy_label}】终态保留 {safest.final_state['hp']}/{safest.final_state['max_hp']} HP（累计战损 {safest.final_state['hp_lost']}）。"
        )
    elif len(verified_routes) == 1:
        top = verified_routes[0]
        highlights.append(f"当前残局找到 1 条主线可行路线【{top.strategy_label}】：{top.summary}。")
    else:
        highlights.append("当前可达范围内暂无可继续推进的多步可行路线，请检查是否需要读档、切房或补充血点。")

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    return RoutePlanBundle(
        best_route_id=best_id,
        routes=tuple(verified_routes),
        comparison_highlights=tuple(highlights),
        search_stats={
            "expanded_states": total_expanded,
            "elapsed_ms": elapsed_ms,
            "horizon_steps": horizon_steps,
            "rooms_in_scope": len(env.rooms),
            "events_in_scope": len(env.events),
            "mode": residual.snapshot.mode,
        },
    )

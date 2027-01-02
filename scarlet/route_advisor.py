"""Live residual-state multi-step Top-K route planner for Chronicle of Scarlet.

Given any live `ScarletResidualState` (from `scarlet.live_save`) across Challenge
modes (C1–C6), Main, or Side campaigns, builds a fast component-compressed
multi-room horizon simulator and searches multiple feasible multi-step routes:
- `balanced_optimal`: Best overall end-state combat value (HP + hp_pool + stats + keys + rooms unlocked)
- `hp_optimal`: Safest / highest remaining HP route with meaningful progress
- `growth_optimal`: Permanent stat gem, ability-seed, and resource growth priority (post-campaign leveling only)
- `key_conserving`: Minimizes key/door expenditure while maximizing free & safe gains

Every returned route is independently replayed from the initial live state to
guarantee `replay_valid=True` and strict survival (`hp > 0`) on every step, and
honestly reports `exact=False` whenever an enemy carries unverified skills.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field, replace
import math
from pathlib import Path
import time
from typing import Any, Literal, Mapping, Optional

import scarlet.rust_bridge as _rust_bridge
from scarlet.key_planner import (
    AbilityDoorDominanceTracker,
    DoorClassification,
    DoorRoomContext,
    MapKeyExchangePolicy,
    canonical_door_id,
    classify_door,
    get_map_key_exchange_policy,
)
from scarlet.live_save import (
    ResidualRoomState,
    ScarletDatabase,
    ScarletResidualState,
)
from scarlet.universal_rules import (
    ABILITY_SEED_SPEC,
    BattleAssessment,
    HeroEffectiveStats,
    RoomCombatContext,
    _monster_to_enemy_dict,
    _parse_percent_ratio,
    apply_ability_seed,
    apply_heal_with_blood_pool,
    assess_monster_combat,
    can_open_door_with_bp,
    compute_effective_enemy_max_hp,
    compute_hero_effective_stats,
    is_allied_unit,
    is_commander_enemy,
    is_construct_enemy,
    is_ice_element_enemy,
    is_remnant_enemy,
    is_water_element_enemy,
    soul_water_capabilities,
    withdraw_blood_pool,
)

_VALID_ROUTE_BACKENDS = ("auto", "python", "rust")


def resolve_route_backend(backend: Any = "auto") -> Literal["python", "rust"]:
    """Validate and resolve route planner backend ('auto' | 'python' | 'rust')."""
    if not isinstance(backend, str) or backend not in _VALID_ROUTE_BACKENDS:
        raise ValueError(
            f"Unsupported backend {backend!r}; expected one of 'auto', 'python', or 'rust'"
        )
    if backend == "python":
        return "python"
    if backend == "rust":
        if not _rust_bridge.is_universal_rust_available():
            raise RuntimeError(
                "Universal Rust combat backend unavailable (SCARLET_DISABLE_RUST=1 or _rust_core not built). "
                "Use backend='auto' or backend='python'."
            )
        return "rust"
    return "rust" if _rust_bridge.is_universal_rust_available() else "python"


def _is_weiya(hp: int, max_hp: int, threshold: float) -> bool:
    if threshold == 0.50:
        return hp * 2 > max_hp
    return hp > max_hp * threshold

_DOOR_KEY_INDEX = {1: 0, 2: 1, 3: 2, 4: 3}  # yellow, blue, red, green
_KEY_NAMES = ("黄钥匙", "蓝钥匙", "红钥匙", "绿钥匙")
_KEY_DICT_KEYS = ("yellow", "blue", "red", "green")
_KEY_SCORE_WEIGHTS = (1.0, 2.2, 3.5, 3.0)  # Prevents 1B->2Y (2.0 < 2.2) / 3Y->1B (2.2 < 3.0) score arbitrage
_REVENGE_TALENT_IDS = frozenset(str(tid) for tid in range(15, 28))


def _has_revenge_branch(talents: Mapping[Any, Any]) -> bool:
    """Return True if the hero has allocated 【复仇】 branch talents (requiring HP < 50%)."""
    if not talents:
        return False
    for tid in _REVENGE_TALENT_IDS:
        val = talents.get(tid)
        if val is None:
            val = talents.get(int(tid))
        if val is not None and not isinstance(val, bool) and int(val) > 0:
            return True
    return False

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
    is_construct: bool = False
    is_water: bool = False
    is_commander: bool = False
    has_ether_drain: bool = False
    has_mediocrity_evil: bool = False
    aura_bonus: float = 0.0
    aura_atk_bonus: float = 0.0
    aura_key: str = ""


@dataclass(frozen=True)
class _MonsterCombatMeta:
    event_name: str
    enemy_id: int
    name: str
    exp: int
    gold: int
    base_max_hp: int
    runtime_hp: Optional[int]
    phys_res: float
    mag_res: float
    unverified_skills: tuple[str, ...]
    overworld_hazards: tuple[str, ...]
    has_corrupt_heart: bool
    has_ether_drain_self: bool
    immune_q: bool
    has_mediocrity_self: bool
    enemy_dict: dict[str, Any]
    rust_enemy_payload: dict[str, Any]


def _build_monster_combat_meta(monster: dict[str, Any]) -> _MonsterCombatMeta:
    enemy_dict, unverified, hazards = _monster_to_enemy_dict(monster)
    traits_set = frozenset(enemy_dict["traits"])
    base_max_hp = int(enemy_dict["hp"])
    phys_res = _parse_percent_ratio(monster.get("phys_res", 0.0), 0.0)
    mag_res = _parse_percent_ratio(monster.get("mag_res", 0.0), 0.0)
    rt = monster.get("runtime") or {}
    raw_rt_hp = rt.get("hp")
    runtime_hp = (
        int(raw_rt_hp)
        if isinstance(raw_rt_hp, (int, float)) and not isinstance(raw_rt_hp, bool)
        else None
    )
    rust_enemy_payload = {
        "hp": base_max_hp,
        "max_hp": base_max_hp,
        "atk": int(enemy_dict["attack"]),
        "def": int(enemy_dict["defense"]),
        "spd": int(enemy_dict["speed"]),
        "mp": int(enemy_dict.get("mp", 0)),
        "phys_res": phys_res,
        "mag_res": mag_res,
        "traits": list(enemy_dict["traits"]),
        "skills": {
            str(k): ("" if v is None else str(v))
            for k, v in (enemy_dict.get("skills") or {}).items()
        },
    }
    return _MonsterCombatMeta(
        event_name=str(monster.get("event") or ""),
        enemy_id=int(monster.get("enemy_id", 0) or 0),
        name=str(monster.get("name") or ""),
        exp=int(monster.get("exp", 0) or 0),
        gold=int(monster.get("gold", 0) or 0),
        base_max_hp=base_max_hp,
        runtime_hp=runtime_hp,
        phys_res=phys_res,
        mag_res=mag_res,
        unverified_skills=unverified,
        overworld_hazards=hazards,
        has_corrupt_heart="残躯腐心" in traits_set,
        has_ether_drain_self="以太涸绝阵" in traits_set,
        immune_q=("命落终影" in traits_set or "不灭之躯" in traits_set),
        has_mediocrity_self="凡庸之恶" in traits_set,
        enemy_dict=enemy_dict,
        rust_enemy_payload=rust_enemy_payload,
    )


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
    allied_atk_bonus: float = 0.0


@dataclass(frozen=True)
class SimAction:
    kind: str  # "collect_free" | "pickup_hp" | "battle" | "battle_q" | "open_door" | "blood_heal" | "blood_pool_heal" | "key_exchange"
    target_eid: int = -1  # event id for single-target actions; rule index for key_exchange; -1 for batch/self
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
    ability_tracker: AbilityDoorDominanceTracker = field(default_factory=AbilityDoorDominanceTracker)
    exchange_dirs_since_progress: frozenset[tuple[int, int]] = frozenset()
    consecutive_exchanges: int = 0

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
    backend: Literal["python", "rust"] = "python"

    def to_dict(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "best_route_id": self.best_route_id,
            "route_count": len(self.routes),
            "routes": [r.to_dict() for r in self.routes],
            "comparison_highlights": list(self.comparison_highlights),
            "search_stats": dict(self.search_stats),
        }


def _parse_aura_value(raw: Any, default_pct: float = 50.0) -> float:
    return _parse_percent_ratio(raw, default_pct)


class ResidualRouteEnv:
    """Fast component-compressed multi-room simulator built from `ScarletResidualState`."""

    def __init__(
        self,
        residual: ScarletResidualState,
        db: ScarletDatabase,
        level_data: dict[str, Any],
        *,
        max_room_hops: int = 3,
        blood_pool_fill_ratio: Optional[float] = None,
        backend: Literal["auto", "python", "rust"] = "python",
    ) -> None:
        self.backend: Literal["python", "rust"] = resolve_route_backend(backend)
        self.rust_combat_calls: int = 0
        self.rust_battles_simulated: int = 0
        self.residual = residual
        self.db = db
        self.level_data = level_data
        self.start_room = residual.snapshot.room_id
        self.start_pos = residual.snapshot.pos
        self.items_int: dict[int, int] = {
            int(k): int(v)
            for k, v in residual.snapshot.items.items()
            if str(k).isdigit()
        }
        self.soul_water = soul_water_capabilities(self.items_int)
        self.has_blood_pool: bool = self.items_int.get(10, 0) > 0
        if blood_pool_fill_ratio is not None:
            if isinstance(blood_pool_fill_ratio, bool) or not isinstance(
                blood_pool_fill_ratio, (int, float)
            ):
                raise ValueError(
                    f"blood_pool_fill_ratio must be a finite float in [0.0, 1.0], got {blood_pool_fill_ratio!r}"
                )
            f_ratio = float(blood_pool_fill_ratio)
            if not math.isfinite(f_ratio):
                raise ValueError(
                    f"blood_pool_fill_ratio must be finite, got {blood_pool_fill_ratio!r}"
                )
            self.blood_pool_fill_ratio = max(0.0, min(1.0, f_ratio))
        else:
            self.blood_pool_fill_ratio = 0.49 if _has_revenge_branch(residual.snapshot.talents) else 1.0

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
        self._monster_meta: dict[int, _MonsterCombatMeta] = {}
        self.rooms: dict[str, _CompiledRoom] = {}
        self._raw_teleports: dict[str, list[tuple[tuple[int, int], str, tuple[int, int]]]] = {}
        self._frontier_cache: dict[int, tuple[tuple[int, ...], tuple[int, ...], tuple[int, ...], int]] = {}
        self._npc_reachable_cache: dict[int, bool] = {}
        self._melee_loss_cache: dict[tuple[Any, ...], Optional[int]] = {}
        self._q_values_cache: dict[tuple[Any, ...], tuple[int, int]] = {}
        self._assess_cache: dict[tuple[Any, ...], BattleAssessment] = {}

        map_id = (
            str(residual.level_id or "")
            or str(level_data.get("id") or "")
            or (Path(residual.level_file).stem if residual.level_file else "")
        )
        self.key_exchange_policy: MapKeyExchangePolicy = get_map_key_exchange_policy(map_id, db)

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

        # 4. Precompute key-exchange NPC reachability nodes (strictly for allows_arbitrary_exchange maps)
        npc_nodes: set[tuple[str, str, int]] = set()
        if (
            self.key_exchange_policy.allows_arbitrary_exchange
            and self.key_exchange_policy.npc_room
            and self.key_exchange_policy.npc_room in self.rooms
        ):
            npc_rid = self.key_exchange_policy.npc_room
            npc_croom = self.rooms[npc_rid]
            if self.key_exchange_policy.npc_pos is not None:
                nx, ny = self.key_exchange_policy.npc_pos
                for probe in ((nx, ny), (nx + 1, ny), (nx - 1, ny), (nx, ny + 1), (nx, ny - 1)):
                    node = npc_croom.cell_node.get(probe)
                    if node is not None:
                        npc_nodes.add((npc_rid, node[0], node[1]))
        self._exchange_npc_nodes: frozenset[tuple[str, str, int]] = frozenset(npc_nodes)

        # 5. Precompute per-door semantic classifications once for O(1) dominance checks during search
        self.door_ids: dict[int, str] = {}
        self.door_classifications: dict[int, DoorClassification] = {}
        enemies_codex = db.get_codex("enemies").get("entries", {})
        items_codex = db.get_codex("items").get("entries", {})
        room_dctx_cache: dict[str, DoorRoomContext] = {}
        pure_ability_eids: set[int] = set()
        for ev in self.events:
            if ev.kind != "door":
                continue
            did = canonical_door_id(ev.room_id, ev.raw)
            self.door_ids[ev.eid] = did
            dctx = room_dctx_cache.get(ev.room_id)
            if dctx is None:
                sroom = static_rooms.get(ev.room_id, {})
                rroom = residual.rooms.get(ev.room_id)
                entries_list: list[tuple[int, int]] = []
                if ev.room_id == self.start_room:
                    entries_list.append(self.start_pos)
                entries_list.extend(self._incoming_tp_pos.get(ev.room_id, ()))
                dctx = DoorRoomContext(
                    room_id=ev.room_id,
                    static_room=sroom,
                    residual_room=rroom,
                    entry_positions=tuple(dict.fromkeys(entries_list)),
                    enemies_codex=enemies_codex,
                    items_codex=items_codex,
                    difficulty=int(residual.snapshot.difficulty),
                )
                room_dctx_cache[ev.room_id] = dctx
            cls = classify_door(did, dctx)
            self.door_classifications[ev.eid] = cls
            if AbilityDoorDominanceTracker.is_prunable_classification(cls):
                pure_ability_eids.add(ev.eid)
        self.pure_ability_door_eids: frozenset[int] = frozenset(pure_ability_eids)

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
        s0_base = SimState(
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
        init_openable = self.openable_pure_ability_doors(s0_base)
        self.initial_state = replace(
            s0_base,
            ability_tracker=AbilityDoorDominanceTracker(initially_openable=frozenset(init_openable)),
        )

    def _compile_room(self, rid: str, sroom: dict[str, Any], rroom: ResidualRoomState) -> None:
        width = int(sroom.get("width", 25))
        height = int(sroom.get("height", 15))
        rname = rroom.map_name or str(sroom.get("map_name") or rid)

        blocked_static: set[tuple[int, int]] = set()
        for layer in ("wall_cells", "water_cells"):
            for cell in sroom.get(layer, ()):
                blocked_static.add((int(cell[0]), int(cell[1])))

        # Mirror `advisor._room_bfs_frontier`: discard already-cleared static
        # wall-tile doors and non-allied monsters (respecting `easy_only`) so
        # mid-run saves do not re-wall opened doorways or defeated wall blockers.
        cleared_wall_pts: list[tuple[int, int]] = []
        cleared_events = self.residual.snapshot.cleared_events_by_room.get(rid, frozenset())
        difficulty = int(self.residual.snapshot.difficulty)
        if cleared_events:
            for d in sroom.get("doors", ()):
                if difficulty == 1 and d.get("easy_only"):
                    continue
                ev_name = str(d.get("event") or "")
                if ev_name and ev_name in cleared_events:
                    p = _ev_pos(d)
                    if p is not None and p in blocked_static:
                        blocked_static.discard(p)
                        cleared_wall_pts.append(p)
            for m in sroom.get("monsters", ()):
                if difficulty == 1 and m.get("easy_only"):
                    continue
                ev_name = str(m.get("event") or "")
                if ev_name and ev_name in cleared_events and not is_allied_unit(m.get("skills") or ()):
                    p = _ev_pos(m)
                    if p is not None and p in blocked_static:
                        blocked_static.discard(p)
                        cleared_wall_pts.append(p)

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
            if sm.get("easy_only") or is_allied_unit(sm.get("skills") or ()):
                continue
            ev_name = str(sm.get("event") or "")
            if ev_name and ev_name not in alive_ev_names and is_remnant_enemy(sm, enemies_codex):
                initial_remnant_kills += 1

        # Collect live allied units AFTER cleared-event/teleport carving so a live
        # allied unit sharing a tile with a cleared door/monster stays strictly blocked.
        allied_positions: set[tuple[int, int]] = set()
        allied_atk_bonus = 0.0
        for m in rroom.monsters:
            pos = _ev_pos(m)
            if pos is None:
                continue
            skills = m.get("skills") or {}
            if is_allied_unit(skills):
                if isinstance(skills, dict) and "军团协同" in skills:
                    allied_atk_bonus += _parse_aura_value(skills["军团协同"])
                if (
                    0 <= pos[0] < width
                    and 0 <= pos[1] < height
                    and not (rid == self.start_room and pos == self.start_pos)
                ):
                    blocked_static.add(pos)
                    allied_positions.add(pos)

        for m in rroom.monsters:
            pos = _ev_pos(m)
            if pos is None or pos in allied_positions:
                continue
            skills = m.get("skills") or {}
            if is_allied_unit(skills):
                continue
            aura_bonus = _parse_aura_value(skills["不屈号令"]) if isinstance(skills, dict) and "不屈号令" in skills else 0.0
            aura_atk = _parse_aura_value(skills["愤怒之火"]) if isinstance(skills, dict) and "愤怒之火" in skills else 0.0
            in_bounds = 0 <= pos[0] < width and 0 <= pos[1] < height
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
                    is_blocker=in_bounds,
                    is_remnant=is_remnant_enemy(m, enemies_codex),
                    is_ice=is_ice_element_enemy(m, enemies_codex),
                    is_construct=is_construct_enemy(m, enemies_codex),
                    is_water=is_water_element_enemy(m, enemies_codex),
                    is_commander=is_commander_enemy(m, enemies_codex),
                    has_ether_drain=isinstance(skills, dict) and "以太涸绝阵" in skills,
                    has_mediocrity_evil=isinstance(skills, dict) and "凡庸之恶" in skills,
                    aura_bonus=aura_bonus,
                    aura_atk_bonus=aura_atk,
                    aura_key=str(name or m.get("enemy_id") or ""),
                )
            )
            # Off-map Godot staging/aura monsters (e.g., `深渊瞥视` carrying `凡庸之恶`
            # at (-3, 4)) MUST stay in `self.events` & `monster_eids` so room-wide auras
            # remain active in `room_combat_context_obj`, but MUST NOT register as grid
            # blockers or enter `cell_node`.
            self._monster_meta[eid] = _build_monster_combat_meta(m)
            if in_bounds:
                blocker_at_pos[pos] = eid
            monster_eids.append(eid)

        for d in rroom.doors:
            pos = _ev_pos(d)
            if (
                pos is None
                or not (0 <= pos[0] < width and 0 <= pos[1] < height)
                or pos in blocker_at_pos
                or pos in allied_positions
            ):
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

        # Restrict walkable grid to active bounding box of in-bounds walls/events (prevents
        # walking through unpadded outer void margins on levels without TileSet border padding
        # and prevents off-map Godot staging/aura entities from stretching bounds to 0).
        all_pts: list[tuple[int, int]] = (
            list(blocked_static) + list(blocker_at_pos.keys()) + cleared_wall_pts
        )
        for ev_list in (rroom.consumables, rroom.items, rroom.teleports):
            for raw in ev_list:
                p = _ev_pos(raw)
                if p is not None:
                    all_pts.append(p)
        if rid == self.start_room:
            all_pts.append(self.start_pos)
        in_bounds_pts = [p for p in all_pts if 0 <= p[0] < width and 0 <= p[1] < height]
        if in_bounds_pts:
            min_x = min(p[0] for p in in_bounds_pts)
            max_x = max(p[0] for p in in_bounds_pts)
            min_y = min(p[1] for p in in_bounds_pts)
            max_y = max(p[1] for p in in_bounds_pts)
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
            allied_atk_bonus=allied_atk_bonus,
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
            self._npc_reachable_cache[blocker_mask] = False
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

        if not self.key_exchange_policy.allows_arbitrary_exchange:
            npc_ok = False
        elif self._exchange_npc_nodes:
            npc_ok = any(node in visited for node in self._exchange_npc_nodes)
        elif self.key_exchange_policy.npc_pos is None and self.key_exchange_policy.npc_room:
            npc_ok = self.key_exchange_policy.npc_room in visited_rooms
        else:
            npc_ok = False
        self._npc_reachable_cache[blocker_mask] = npc_ok

        res = (
            tuple(dict.fromkeys(free_eids)),
            tuple(sorted(front_monsters)),
            tuple(sorted(front_doors)),
            len(visited_rooms),
        )
        self._frontier_cache[blocker_mask] = res
        return res

    def is_key_exchange_npc_reachable(self, blocker_mask: int) -> bool:
        """Return True iff this map allows arbitrary key exchange AND its NPC is reachable."""
        if not self.key_exchange_policy.allows_arbitrary_exchange:
            return False
        if blocker_mask not in self._npc_reachable_cache:
            self.reachable_frontier(blocker_mask)
        return self._npc_reachable_cache.get(blocker_mask, False)

    def openable_pure_ability_doors(self, state: SimState) -> tuple[str, ...]:
        """Return canonical door_ids of pure-stat ability doors on the frontier openable via keys or legal BP."""
        _, _, front_doors, _ = self.reachable_frontier(state.blocker_mask)
        out: list[str] = []
        for deid in front_doors:
            if deid not in self.pure_ability_door_eids:
                continue
            if state.blocker_mask & (1 << deid):
                continue
            did = self.door_ids.get(deid)
            if not did or state.ability_tracker.is_pruned(did):
                continue
            d = self.events[deid].raw
            item_id = int(d.get("check_item_id", 0) or 0)
            cost_val = max(1, int(d.get("check_item_value", 1) or 1))
            cost_item = bool(d.get("cost_item", True))
            if item_id in _DOOR_KEY_INDEX:
                if state.keys[_DOOR_KEY_INDEX[item_id]] >= cost_val:
                    out.append(did)
                elif cost_item and can_open_door_with_bp(self.items_int, item_id, cost_val, state.hero.blood_point)[0]:
                    out.append(did)
        return tuple(out)

    def room_combat_context_obj(self, room_id: str, done_mask: int) -> RoomCombatContext:
        """Return full `RoomCombatContext` for `room_id` under `done_mask`."""
        croom = self.rooms.get(room_id)
        if croom is None:
            return RoomCombatContext()
        hp_aura: dict[str, float] = {}
        atk_aura: dict[str, float] = {}
        remnant_kills = croom.initial_remnant_kills
        alive_remnants = 0
        alive_ice = 0
        alive_constructs = 0
        alive_water = 0
        ether_drain_active = False
        map_has_mediocrity_evil = False
        commander_positions: list[tuple[int, int]] = []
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
                if ev.is_construct:
                    alive_constructs += 1
                if ev.is_water:
                    alive_water += 1
                if ev.is_commander:
                    commander_positions.append(ev.pos)
                if ev.has_ether_drain:
                    ether_drain_active = True
                if ev.has_mediocrity_evil:
                    map_has_mediocrity_evil = True
                if ev.aura_bonus > 0.0:
                    hp_aura[ev.aura_key] = max(hp_aura.get(ev.aura_key, 0.0), ev.aura_bonus)
                if ev.aura_atk_bonus > 0.0:
                    atk_aura[ev.aura_key] = max(atk_aura.get(ev.aura_key, 0.0), ev.aura_atk_bonus)
        return RoomCombatContext(
            aura_max_hp_bonus=sum(hp_aura.values()),
            aura_atk_bonus=sum(atk_aura.values()),
            alive_remnants=alive_remnants,
            remnant_kills_on_map=remnant_kills,
            alive_ice_elements=alive_ice,
            ether_drain_active=ether_drain_active,
            alive_constructs=alive_constructs,
            alive_water_elements=alive_water,
            commander_positions=tuple(commander_positions),
            allied_atk_bonus=croom.allied_atk_bonus,
            map_has_mediocrity_evil=map_has_mediocrity_evil,
        )

    def room_combat_context(self, room_id: str, done_mask: int) -> tuple[float, float, int, int, int]:
        """Return `(aura_hp, aura_atk, remnant_kills, alive_remnants, alive_ice)` for `done_mask`."""
        ctx = self.room_combat_context_obj(room_id, done_mask)
        return (
            ctx.aura_max_hp_bonus,
            ctx.aura_atk_bonus,
            ctx.remnant_kills_on_map,
            ctx.alive_remnants,
            ctx.alive_ice_elements,
        )

    def room_aura_and_remnants(self, room_id: str, done_mask: int) -> tuple[float, int]:
        aura_hp, _, rem_kills, _, _ = self.room_combat_context(room_id, done_mask)
        return aura_hp, rem_kills

    def _is_auto_free_event(self, ev: IndexedEvent, state: SimState) -> bool:
        if ev.kind == "consumable":
            ctype = str(ev.raw.get("type") or "")
            if ctype == "HP":
                # With 【血精石】 (`item 10`), overflow banks 1:1 into `hp_pool` honoring fill_ratio (0 waste)
                return self.has_blood_pool
            if ctype == "MP":
                return state.hero.mp < state.hero.max_mp
            return ctype in ("ATK", "DEF", "MDEF", "SPD", "HPMAX", "MPMAX", "ALL", "GOLD")
        if ev.kind == "item":
            iid = int(ev.raw.get("item_id", 0) or 0)
            return iid in _DOOR_KEY_INDEX or bool(ev.raw.get("is_ability_seed")) or iid in ABILITY_SEED_SPEC
        return False

    @staticmethod
    def _hero_melee_sig(hero: HeroEffectiveStats) -> tuple[Any, ...]:
        """Exact signature of every hero field consumed by `simulate_universal_battle` (excludes hp/max_hp/mp)."""
        return (
            hero.atk,
            hero.defense,
            hero.mdef,
            hero.spd,
            hero.phys_res,
            hero.mag_res,
            hero.phys_dmg_mult,
            hero.mag_dmg_mult,
            hero.shield_effect_mult,
            hero.lifesteal,
            hero.preemptive_hits,
            hero.immune_normal_hits,
            hero.reflect_def_true_ratio,
            hero.atk_mag_bonus_ratio,
            hero.extra_attack_dmg_mult,
            hero.phys_pen,
            hero.mag_pen,
            hero.def_ignore_ratio,
            hero.poison_stacks,
            hero.has_mastered_awakening,
            hero.enemy_atk_debuff_ratio,
        )

    @staticmethod
    def _hero_q_sig(hero: HeroEffectiveStats) -> tuple[Any, ...]:
        """Exact signature of hero fields consumed by `compute_q_blood_slash_values` (excluding weiya bool)."""
        return (
            hero.atk,
            hero.max_hp,
            hero.phys_pen,
            hero.phys_dmg_mult,
            hero.skill_dmg_mult,
            hero.skill_heal_mult,
        )

    @staticmethod
    def _room_ctx_sig(ev: IndexedEvent, room_ctx: RoomCombatContext) -> tuple[tuple[Any, ...], bool]:
        near_commander = bool(
            room_ctx.commander_positions
            and any(
                max(abs(ev.pos[0] - cx), abs(ev.pos[1] - cy)) <= 3
                for cx, cy in room_ctx.commander_positions
            )
        )
        sig = (
            room_ctx.aura_max_hp_bonus,
            room_ctx.aura_atk_bonus,
            room_ctx.remnant_kills_on_map,
            room_ctx.alive_remnants,
            room_ctx.alive_ice_elements,
            room_ctx.alive_constructs,
            room_ctx.alive_water_elements,
            near_commander,
            room_ctx.allied_atk_bonus,
            room_ctx.map_has_mediocrity_evil,
        )
        return sig, near_commander

    @staticmethod
    def _hero_to_rust_dict(
        hero: HeroEffectiveStats,
        *,
        hero_hp: int,
        allied_atk_bonus: float,
    ) -> dict[str, Any]:
        return {
            "hp": int(hero_hp),
            "max_hp": int(hero.max_hp),
            "atk": int(hero.atk),
            "def": int(hero.defense),
            "mdef": int(hero.mdef),
            "spd": int(hero.spd),
            "phys_res": float(hero.phys_res),
            "mag_res": float(hero.mag_res),
            "phys_dmg_mult": float(hero.phys_dmg_mult),
            "mag_dmg_mult": float(hero.mag_dmg_mult),
            "shield_effect_mult": float(hero.shield_effect_mult),
            "lifesteal": float(hero.lifesteal),
            "preemptive_hits": int(hero.preemptive_hits),
            "immune_normal_hits": int(hero.immune_normal_hits),
            "reflect_def_true_ratio": float(hero.reflect_def_true_ratio),
            "atk_mag_bonus_ratio": float(hero.atk_mag_bonus_ratio),
            "extra_attack_dmg_mult": float(hero.extra_attack_dmg_mult),
            "phys_pen": float(hero.phys_pen),
            "mag_pen": float(hero.mag_pen),
            "def_ignore_ratio": float(hero.def_ignore_ratio),
            "poison_stacks": int(hero.poison_stacks),
            "allied_atk_bonus": float(allied_atk_bonus),
            "has_mastered_awakening": bool(hero.has_mastered_awakening),
            "skill_dmg_mult": float(hero.skill_dmg_mult),
            "skill_heal_mult": float(hero.skill_heal_mult),
            "weiya_hp_threshold": float(hero.weiya_hp_threshold),
        }

    @staticmethod
    def _ctx_to_rust_dict(
        meta: _MonsterCombatMeta,
        hero: HeroEffectiveStats,
        room_ctx: RoomCombatContext,
        *,
        near_commander: bool,
        enemy_hp: Optional[int],
    ) -> dict[str, Any]:
        return {
            "enemy_hp": None if enemy_hp is None else int(enemy_hp),
            "enemy_max_hp": int(meta.base_max_hp),
            "aura_max_hp_bonus": float(room_ctx.aura_max_hp_bonus),
            "aura_atk_bonus": float(room_ctx.aura_atk_bonus),
            "remnant_kills_on_map": int(room_ctx.remnant_kills_on_map),
            "alive_remnants_on_map": int(room_ctx.alive_remnants),
            "alive_ice_on_map": int(room_ctx.alive_ice_elements),
            "alive_constructs_on_map": int(room_ctx.alive_constructs),
            "alive_water_on_map": int(room_ctx.alive_water_elements),
            "near_commander": bool(near_commander),
            "enemy_atk_mult": max(0.1, 1.0 - float(hero.enemy_atk_debuff_ratio)),
            "map_has_mediocrity_evil": bool(room_ctx.map_has_mediocrity_evil),
        }

    def _run_rust_combat_batch(
        self,
        items: list[tuple[HeroEffectiveStats, int, RoomCombatContext, bool]],
    ) -> None:
        """Populate `_melee_loss_cache` and `_q_values_cache` for `items` via 1–2 batched Rust calls."""
        if not items:
            return

        pass1_jobs: list[dict[str, Any]] = []
        # Each entry: (melee_key_or_none, q_key_or_none)
        pass1_targets: list[tuple[Optional[tuple[Any, ...]], Optional[tuple[Any, ...]]]] = []
        scheduled_melee: set[tuple[Any, ...]] = set()
        scheduled_q: set[tuple[Any, ...]] = set()
        q_items: list[
            tuple[
                HeroEffectiveStats,
                int,
                RoomCombatContext,
                _MonsterCombatMeta,
                tuple[Any, ...],
                tuple[Any, ...],
                tuple[Any, ...],
                bool,
                int,
            ]
        ] = []

        for hero, eid, room_ctx, evaluate_q_chip in items:
            ev = self.events[eid]
            meta = self._monster_meta[eid]
            hero_melee_sig = self._hero_melee_sig(hero)
            room_ctx_sig, near_commander = self._room_ctx_sig(ev, room_ctx)
            eff_max_hp = compute_effective_enemy_max_hp(
                meta.enemy_dict,
                enemy_max_hp=meta.base_max_hp,
                aura_max_hp_bonus=room_ctx.aura_max_hp_bonus,
                alive_remnants_on_map=room_ctx.alive_remnants,
                alive_constructs_on_map=room_ctx.alive_constructs,
                alive_water_on_map=room_ctx.alive_water_elements,
            )
            enemy_hp_arg = meta.runtime_hp
            cur_hp = meta.runtime_hp if meta.runtime_hp is not None else eff_max_hp
            melee_key = (hero_melee_sig, eid, room_ctx_sig, enemy_hp_arg)

            q_eligible = (
                evaluate_q_chip
                and hero.has_blood_slash
                and hero.mp >= 2
                and not meta.immune_q
                and not ((meta.has_mediocrity_self or room_ctx.map_has_mediocrity_evil) and not hero.has_mastered_awakening)
            )
            hero_q_sig = self._hero_q_sig(hero) if q_eligible else ()
            weiya_now = _is_weiya(hero.hp, hero.max_hp, hero.weiya_hp_threshold) if q_eligible else False
            q_key_now = (hero_q_sig, eid, weiya_now) if q_eligible else None

            need_melee = melee_key not in self._melee_loss_cache and melee_key not in scheduled_melee
            need_q_now = q_key_now is not None and q_key_now not in self._q_values_cache and q_key_now not in scheduled_q

            if need_melee:
                scheduled_melee.add(melee_key)
                if need_q_now and q_key_now is not None:
                    scheduled_q.add(q_key_now)
                pass1_jobs.append(
                    {
                        "hero": self._hero_to_rust_dict(
                            hero, hero_hp=hero.hp, allied_atk_bonus=room_ctx.allied_atk_bonus
                        ),
                        "enemy": meta.rust_enemy_payload,
                        "context": self._ctx_to_rust_dict(
                            meta, hero, room_ctx, near_commander=near_commander, enemy_hp=enemy_hp_arg
                        ),
                        "compute_q_blood_slash": bool(need_q_now),
                    }
                )
                pass1_targets.append((melee_key, q_key_now if need_q_now else None))
            elif need_q_now and q_key_now is not None:
                # Melee loss is already cached/scheduled; O(1) enemy_hp=0 probe computes exact Q values.
                scheduled_q.add(q_key_now)
                pass1_jobs.append(
                    {
                        "hero": self._hero_to_rust_dict(
                            hero, hero_hp=hero.hp, allied_atk_bonus=room_ctx.allied_atk_bonus
                        ),
                        "enemy": meta.rust_enemy_payload,
                        "context": self._ctx_to_rust_dict(
                            meta, hero, room_ctx, near_commander=near_commander, enemy_hp=0
                        ),
                        "compute_q_blood_slash": True,
                    }
                )
                pass1_targets.append((None, q_key_now))

            if q_eligible:
                max_casts = min(hero.mp // 2, 3)
                if max_casts >= 2 and not weiya_now and hero.max_hp > 0:
                    q_key_weiya = (hero_q_sig, eid, True)
                    if q_key_weiya not in self._q_values_cache and q_key_weiya not in scheduled_q:
                        scheduled_q.add(q_key_weiya)
                        probe_hp = max(
                            hero.max_hp + 1,
                            int(math.ceil(hero.max_hp * hero.weiya_hp_threshold)) + 2,
                        )
                        pass1_jobs.append(
                            {
                                "hero": self._hero_to_rust_dict(
                                    hero, hero_hp=probe_hp, allied_atk_bonus=room_ctx.allied_atk_bonus
                                ),
                                "enemy": meta.rust_enemy_payload,
                                "context": self._ctx_to_rust_dict(
                                    meta, hero, room_ctx, near_commander=near_commander, enemy_hp=0
                                ),
                                "compute_q_blood_slash": True,
                            }
                        )
                        pass1_targets.append((None, q_key_weiya))
                q_items.append(
                    (
                        hero,
                        eid,
                        room_ctx,
                        meta,
                        hero_melee_sig,
                        hero_q_sig,
                        room_ctx_sig,
                        near_commander,
                        cur_hp,
                    )
                )

        if pass1_jobs:
            resp = _rust_bridge.simulate_universal_combat_with_rust({"battles": pass1_jobs})
            self.rust_combat_calls += 1
            self.rust_battles_simulated += len(pass1_jobs)
            results = resp.get("results", ())
            for (m_key, q_key), res in zip(pass1_targets, results):
                if m_key is not None:
                    raw_loss = res.get("loss")
                    self._melee_loss_cache[m_key] = None if raw_loss is None else int(raw_loss)
                if q_key is not None:
                    self._q_values_cache[q_key] = (
                        int(res.get("q_damage") or 0),
                        int(res.get("q_heal") or 0),
                    )

        if not q_items:
            return

        # Pass 2: collect all uncached residual melee battles after 1..3 Q casts
        pass2_jobs: list[dict[str, Any]] = []
        pass2_keys: list[tuple[Any, ...]] = []
        scheduled_rem: set[tuple[Any, ...]] = set()

        for (
            hero,
            eid,
            room_ctx,
            meta,
            hero_melee_sig,
            hero_q_sig,
            room_ctx_sig,
            near_commander,
            cur_hp,
        ) in q_items:
            max_casts = min(hero.mp // 2, 3)
            sim_hp = hero.hp
            sim_enemy_hp = cur_hp
            for _casts in range(1, max_casts + 1):
                weiya = _is_weiya(sim_hp, hero.max_hp, hero.weiya_hp_threshold)
                q_dmg, q_heal = self._q_values_cache[(hero_q_sig, eid, weiya)]
                if q_dmg <= 0:
                    break
                sim_enemy_hp = max(0, sim_enemy_hp - q_dmg)
                healed_actual = min(max(0, hero.max_hp - sim_hp), q_heal)
                sim_hp += healed_actual
                if sim_enemy_hp == 0:
                    break
                rem_key = (hero_melee_sig, eid, room_ctx_sig, sim_enemy_hp)
                if rem_key not in self._melee_loss_cache and rem_key not in scheduled_rem:
                    scheduled_rem.add(rem_key)
                    pass2_jobs.append(
                        {
                            "hero": self._hero_to_rust_dict(
                                hero, hero_hp=sim_hp, allied_atk_bonus=room_ctx.allied_atk_bonus
                            ),
                            "enemy": meta.rust_enemy_payload,
                            "context": self._ctx_to_rust_dict(
                                meta,
                                hero,
                                room_ctx,
                                near_commander=near_commander,
                                enemy_hp=sim_enemy_hp,
                            ),
                            "compute_q_blood_slash": False,
                        }
                    )
                    pass2_keys.append(rem_key)

        if pass2_jobs:
            resp2 = _rust_bridge.simulate_universal_combat_with_rust({"battles": pass2_jobs})
            self.rust_combat_calls += 1
            self.rust_battles_simulated += len(pass2_jobs)
            for rem_key, res in zip(pass2_keys, resp2.get("results", ())):
                raw_loss = res.get("loss")
                self._melee_loss_cache[rem_key] = None if raw_loss is None else int(raw_loss)

    def _build_assessment_from_caches(
        self,
        hero: HeroEffectiveStats,
        eid: int,
        room_ctx: RoomCombatContext,
        *,
        evaluate_q_chip: bool,
    ) -> BattleAssessment:
        ev = self.events[eid]
        meta = self._monster_meta[eid]
        hero_melee_sig = self._hero_melee_sig(hero)
        room_ctx_sig, _ = self._room_ctx_sig(ev, room_ctx)
        eff_max_hp = compute_effective_enemy_max_hp(
            meta.enemy_dict,
            enemy_max_hp=meta.base_max_hp,
            aura_max_hp_bonus=room_ctx.aura_max_hp_bonus,
            alive_remnants_on_map=room_ctx.alive_remnants,
            alive_constructs_on_map=room_ctx.alive_constructs,
            alive_water_on_map=room_ctx.alive_water_elements,
        )
        enemy_hp_arg = meta.runtime_hp
        cur_hp = meta.runtime_hp if meta.runtime_hp is not None else eff_max_hp
        melee_key = (hero_melee_sig, eid, room_ctx_sig, enemy_hp_arg)
        loss = self._melee_loss_cache[melee_key]

        q_casts = 0
        q_mp_cost = 0
        q_net_hp_loss: Optional[int] = loss
        q_hp_saved = 0
        q_kills_only = False

        q_eligible = (
            evaluate_q_chip
            and hero.has_blood_slash
            and hero.mp >= 2
            and not meta.immune_q
            and not ((meta.has_mediocrity_self or room_ctx.map_has_mediocrity_evil) and not hero.has_mastered_awakening)
        )
        assess_key: Optional[tuple[Any, ...]] = None
        if q_eligible:
            hero_q_sig = self._hero_q_sig(hero)
            max_casts = min(hero.mp // 2, 3)
            assess_key = (
                hero_melee_sig,
                hero_q_sig,
                eid,
                room_ctx_sig,
                room_ctx.ether_drain_active,
                hero.hp,
                hero.max_hp,
                max_casts,
                hero.weiya_hp_threshold,
            )
            cached = self._assess_cache.get(assess_key)
            if cached is not None:
                return cached
            sim_hp = hero.hp
            sim_enemy_hp = cur_hp
            total_healed = 0
            best_net = loss if loss is not None else 10**12
            for casts in range(1, max_casts + 1):
                weiya = _is_weiya(sim_hp, hero.max_hp, hero.weiya_hp_threshold)
                q_dmg, q_heal = self._q_values_cache[(hero_q_sig, eid, weiya)]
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
                rem_key = (hero_melee_sig, eid, room_ctx_sig, sim_enemy_hp)
                rem_loss = self._melee_loss_cache[rem_key]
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
        post_mp = (0 if meta.has_corrupt_heart else 1) - (
            1 if (room_ctx.ether_drain_active or meta.has_ether_drain_self) else 0
        )
        result = BattleAssessment(
            event_name=meta.event_name,
            enemy_id=meta.enemy_id,
            name=meta.name,
            room_id=ev.room_id,
            pos=ev.pos,
            enemy_hp=cur_hp,
            enemy_max_hp=eff_max_hp,
            exp=meta.exp,
            gold=meta.gold,
            loss=loss,
            can_survive=can_survive,
            exact=len(meta.unverified_skills) == 0,
            unverified_skills=meta.unverified_skills,
            q_casts=q_casts,
            q_mp_cost=q_mp_cost,
            q_net_hp_loss=q_net_hp_loss,
            q_hp_saved=q_hp_saved,
            q_kills_without_melee=q_kills_only,
            post_battle_mp_gain=post_mp,
            overworld_hazards=meta.overworld_hazards,
        )
        if assess_key is not None:
            self._assess_cache[assess_key] = result
        return result

    def prefetch_layer_combats(
        self,
        layer: list[tuple[float, SimState, tuple[SimAction, ...]]],
    ) -> None:
        """Batch-evaluate all uncached frontier monster combats for a beam layer in Rust."""
        if self.backend != "rust" or not layer:
            return
        batch_items: list[tuple[HeroEffectiveStats, int, RoomCombatContext, bool]] = []
        rctx_cache: dict[tuple[int, str], RoomCombatContext] = {}
        for _, state, _ in layer:
            free_eids, front_mons, _, _ = self.reachable_frontier(state.blocker_mask)
            if not front_mons:
                continue
            if any(
                not (state.done_mask & (1 << eid)) and self._is_auto_free_event(self.events[eid], state)
                for eid in free_eids
            ):
                continue
            for meid in front_mons:
                ev = self.events[meid]
                rk = (state.done_mask, ev.room_id)
                room_ctx = rctx_cache.get(rk)
                if room_ctx is None:
                    room_ctx = self.room_combat_context_obj(ev.room_id, state.done_mask)
                    rctx_cache[rk] = room_ctx
                batch_items.append((state.hero, meid, room_ctx, True))
        if batch_items:
            self._run_rust_combat_batch(batch_items)

    def assess_monster(
        self,
        hero: HeroEffectiveStats,
        eid: int,
        room_ctx: RoomCombatContext,
        *,
        evaluate_q_chip: bool = True,
        force_python_combat: bool = False,
    ) -> BattleAssessment:
        """Evaluate monster combat using either pure Python or batched/cached Rust universal combat."""
        ev = self.events[eid]
        if force_python_combat or self.backend == "python":
            return assess_monster_combat(
                hero,
                ev.raw,
                room_id=ev.room_id,
                room_ctx=room_ctx,
                evaluate_q_chip=evaluate_q_chip,
            )
        meta = self._monster_meta[eid]
        hero_melee_sig = self._hero_melee_sig(hero)
        room_ctx_sig, _ = self._room_ctx_sig(ev, room_ctx)
        enemy_hp_arg = meta.runtime_hp
        melee_key = (hero_melee_sig, eid, room_ctx_sig, enemy_hp_arg)
        q_eligible = (
            evaluate_q_chip
            and hero.has_blood_slash
            and hero.mp >= 2
            and not meta.immune_q
            and not ((meta.has_mediocrity_self or room_ctx.map_has_mediocrity_evil) and not hero.has_mastered_awakening)
        )
        if q_eligible:
            hero_q_sig = self._hero_q_sig(hero)
            max_casts = min(hero.mp // 2, 3)
            assess_key = (
                hero_melee_sig,
                hero_q_sig,
                eid,
                room_ctx_sig,
                room_ctx.ether_drain_active,
                hero.hp,
                hero.max_hp,
                max_casts,
                hero.weiya_hp_threshold,
            )
            cached = self._assess_cache.get(assess_key)
            if cached is not None:
                return cached
            self._run_rust_combat_batch([(hero, eid, room_ctx, True)])
            return self._build_assessment_from_caches(hero, eid, room_ctx, evaluate_q_chip=True)
        if melee_key not in self._melee_loss_cache:
            self._run_rust_combat_batch([(hero, eid, room_ctx, False)])
        return self._build_assessment_from_caches(hero, eid, room_ctx, evaluate_q_chip=False)

    def apply_action(
        self,
        state: SimState,
        action: SimAction,
        *,
        force_python_combat: bool = False,
    ) -> Optional[tuple[SimState, RouteStep]]:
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
                        hero = replace(hero, atk=hero.atk + val)
                        gains.append(f"攻+{val}")
                    elif ctype == "DEF":
                        hero = replace(hero, defense=hero.defense + val)
                        gains.append(f"防+{val}")
                    elif ctype == "MDEF":
                        hero = replace(hero, mdef=hero.mdef + val)
                        gains.append(f"盾+{val}")
                    elif ctype == "SPD":
                        hero = replace(hero, spd=hero.spd + val)
                        gains.append(f"速+{val}")
                    elif ctype == "HP":
                        new_hp, new_pool = apply_heal_with_blood_pool(
                            hero.hp,
                            hero.max_hp,
                            hero.hp_pool,
                            val,
                            self.has_blood_pool,
                            fill_ratio=self.blood_pool_fill_ratio,
                        )
                        healed = new_hp - hero.hp
                        banked = new_pool - hero.hp_pool
                        hero = replace(hero, hp=new_hp, hp_pool=new_pool)
                        if healed > 0 and banked > 0:
                            gains.append(f"HP+{healed}/血池+{banked}")
                        elif banked > 0:
                            gains.append(f"血池+{banked}")
                        elif healed > 0:
                            gains.append(f"HP+{healed}")
                    elif ctype == "HPMAX":
                        new_max = hero.max_hp + val
                        new_hp, new_pool = apply_heal_with_blood_pool(
                            hero.hp,
                            new_max,
                            hero.hp_pool,
                            val // 2,
                            self.has_blood_pool,
                            fill_ratio=self.blood_pool_fill_ratio,
                        )
                        hero = replace(hero, max_hp=new_max, hp=new_hp, hp_pool=new_pool)
                        gains.append(f"上限+{val}")
                    elif ctype == "MPMAX":
                        new_mmp = hero.max_mp + val
                        new_mp = (
                            max(hero.mp, min(new_mmp, hero.mp + val))
                            if val > 0
                            else max(0, hero.mp + val)
                        )
                        hero = replace(hero, max_mp=new_mmp, mp=new_mp)
                        gains.append(f"魔上限+{val}")
                    elif ctype == "MP":
                        new_mp = (
                            max(hero.mp, min(hero.max_mp, hero.mp + val))
                            if val > 0
                            else max(0, hero.mp + val)
                        )
                        hero = replace(hero, mp=new_mp)
                        gains.append(f"MP+{val}")
                    elif ctype == "ALL":
                        hero = replace(
                            hero,
                            atk=hero.atk + val,
                            defense=hero.defense + val,
                            mdef=hero.mdef + val,
                            spd=hero.spd + val,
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
                    if ev.raw.get("is_ability_seed") or iid in ABILITY_SEED_SPEC:
                        seeds += 1
                        total_gain = 0
                        if iid in ABILITY_SEED_SPEC:
                            for _ in range(val):
                                hero, delta = apply_ability_seed(hero, iid, self.db)
                                total_gain += sum(delta.values())
                        if total_gain > 0:
                            gains.append(f"{ev.raw.get('name', '能力之种')}(+{total_gain})")
                        else:
                            gains.append(str(ev.raw.get("name", "能力之种")))

            nxt = replace(
                state,
                hero=hero,
                keys=(keys[0], keys[1], keys[2], keys[3]),
                done_mask=done,
                ability_seeds=seeds,
                exchange_dirs_since_progress=frozenset(),
                consecutive_exchanges=0,
            )
            newly_openable = self.openable_pure_ability_doors(nxt)
            if newly_openable:
                nxt = replace(nxt, ability_tracker=nxt.ability_tracker.register_openable(newly_openable))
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
            val = int(ev.raw.get("value", 0) or 0)
            new_hp, new_pool = apply_heal_with_blood_pool(
                state.hero.hp,
                state.hero.max_hp,
                state.hero.hp_pool,
                val,
                self.has_blood_pool,
                fill_ratio=self.blood_pool_fill_ratio,
            )
            healed = new_hp - state.hero.hp
            banked = new_pool - state.hero.hp_pool
            if healed <= 0 and banked <= 0:
                return None
            hero = replace(state.hero, hp=new_hp, hp_pool=new_pool)
            nxt = replace(
                state,
                hero=hero,
                done_mask=state.done_mask | (1 << eid),
                exchange_dirs_since_progress=frozenset(),
                consecutive_exchanges=0,
            )
            gain_parts = []
            if healed > 0:
                gain_parts.append(f"HP+{healed}")
            if banked > 0:
                gain_parts.append(f"血池+{banked}")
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
                gain_summary="、".join(gain_parts),
                reason=f"补充生命值至 {hero.hp}/{hero.max_hp}（血池 {hero.hp_pool}），保障后续战斗安全线",
                exact=True,
            )
            return nxt, step

        if action.kind == "blood_pool_heal":
            if not self.has_blood_pool or state.hero.hp_pool <= 0:
                return None
            new_hp, new_pool, withdrawn = withdraw_blood_pool(
                state.hero.hp,
                state.hero.max_hp,
                state.hero.hp_pool,
                fill_ratio=self.blood_pool_fill_ratio,
            )
            if withdrawn <= 0:
                return None
            hero = replace(state.hero, hp=new_hp, hp_pool=new_pool)
            nxt = replace(state, hero=hero)
            rname = self.rooms[self.start_room].room_name if self.start_room in self.rooms else self.start_room
            step = RouteStep(
                step_index=0,
                action_type="blood_pool_heal",
                title="按 R 从血池提取生命",
                room_id=self.start_room,
                room_name=rname,
                pos=self.start_pos,
                hp_before=state.hero.hp,
                hp_after=hero.hp,
                mp_before=state.hero.mp,
                mp_after=hero.mp,
                cost_summary=f"血池-{withdrawn}",
                gain_summary=f"HP+{withdrawn}",
                reason=f"按 R 无血点消耗提取至 {hero.hp}/{hero.max_hp}（余血池 {hero.hp_pool}）",
                exact=True,
            )
            return nxt, step

        if action.kind == "blood_heal":
            if state.hero.blood_point <= 0:
                return None
            heal_pct = self.soul_water.heal_pct if self.soul_water.level > 0 else 0.20
            heal_mp = self.soul_water.heal_mp
            raw_heal = math.floor(state.hero.max_hp * heal_pct)
            new_hp, new_pool = apply_heal_with_blood_pool(
                state.hero.hp,
                state.hero.max_hp,
                state.hero.hp_pool,
                raw_heal,
                self.has_blood_pool,
                fill_ratio=self.blood_pool_fill_ratio,
            )
            new_mp = (
                max(state.hero.mp, min(state.hero.max_mp, state.hero.mp + heal_mp))
                if heal_mp > 0
                else state.hero.mp
            )
            healed = new_hp - state.hero.hp
            banked = new_pool - state.hero.hp_pool
            mp_gained = new_mp - state.hero.mp
            if healed <= 0 and banked <= 0 and mp_gained <= 0:
                return None
            hero = replace(
                state.hero,
                hp=new_hp,
                hp_pool=new_pool,
                mp=new_mp,
                blood_point=state.hero.blood_point - 1,
            )
            nxt = replace(state, hero=hero, blood_points_spent=state.blood_points_spent + 1)
            rname = self.rooms[self.start_room].room_name if self.start_room in self.rooms else self.start_room
            gain_parts = []
            if healed > 0:
                gain_parts.append(f"HP+{healed}")
            if banked > 0:
                gain_parts.append(f"血池+{banked}")
            if mp_gained > 0:
                gain_parts.append(f"MP+{mp_gained}")
            pct_label = int(round(heal_pct * 100))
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
                gain_summary="、".join(gain_parts),
                reason=f"恢复 {pct_label}% 最大生命至 {hero.hp}/{hero.max_hp}，解锁高收益战斗或重激活【威压】",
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
                elif cost_item:
                    bp_ok, bp_cost = can_open_door_with_bp(self.items_int, item_id, cost_val, hero.blood_point)
                    if not bp_ok:
                        return None
                    hero = replace(hero, blood_point=hero.blood_point - bp_cost)
                    bp_spent += bp_cost
                    cost_desc = f"血点强开×{bp_cost}（替{_KEY_NAMES[kidx]}×{cost_val}）"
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
                exchange_dirs_since_progress=frozenset(),
                consecutive_exchanges=0,
            )
            newly_openable = self.openable_pure_ability_doors(nxt)
            if newly_openable:
                nxt = replace(nxt, ability_tracker=nxt.ability_tracker.register_openable(newly_openable))
            if item_id in _DOOR_KEY_INDEX:
                door_label = _KEY_NAMES[_DOOR_KEY_INDEX[item_id]].replace("钥匙", "门")
                title = f"开启 {door_label}×{cost_val}" if cost_val > 1 else f"开启 {door_label}"
            else:
                door_name = str(d.get("check_item_name") or "门")
                title = f"开启 {door_name}门"
            gain_note = f"解锁新区域 (+{rooms_after - rooms_before} 房)" if rooms_after > rooms_before else "打通门后通道与补给"
            step = RouteStep(
                step_index=0,
                action_type="open_door",
                title=title,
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

        if action.kind == "key_exchange":
            if not self.key_exchange_policy.allows_arbitrary_exchange:
                return None
            if not self.is_key_exchange_npc_reachable(state.blocker_mask):
                return None
            ridx = action.target_eid
            if ridx < 0 or ridx >= len(self.key_exchange_policy.rules):
                return None
            rule = self.key_exchange_policy.rules[ridx]
            if (
                rule.give_key_id not in _DOOR_KEY_INDEX
                or rule.recv_key_id not in _DOOR_KEY_INDEX
                or rule.give_count <= 0
                or rule.recv_count <= 0
            ):
                return None
            if (rule.recv_key_id, rule.give_key_id) in state.exchange_dirs_since_progress:
                return None
            gidx = _DOOR_KEY_INDEX[rule.give_key_id]
            recv_idx = _DOOR_KEY_INDEX[rule.recv_key_id]
            if state.keys[gidx] < rule.give_count:
                return None
            keys = list(state.keys)
            keys[gidx] -= rule.give_count
            keys[recv_idx] += rule.recv_count
            hero = (
                replace(state.hero, gold=state.hero.gold + rule.recv_gold)
                if rule.recv_gold > 0
                else state.hero
            )
            nxt = replace(
                state,
                hero=hero,
                keys=(keys[0], keys[1], keys[2], keys[3]),
                exchange_dirs_since_progress=state.exchange_dirs_since_progress
                | frozenset({(rule.give_key_id, rule.recv_key_id)}),
                consecutive_exchanges=state.consecutive_exchanges + 1,
            )
            newly_openable = self.openable_pure_ability_doors(nxt)
            if newly_openable:
                nxt = replace(nxt, ability_tracker=nxt.ability_tracker.register_openable(newly_openable))
            npc_room = self.key_exchange_policy.npc_room or self.start_room
            npc_pos = self.key_exchange_policy.npc_pos or self.start_pos
            npc_rname = self.rooms[npc_room].room_name if npc_room in self.rooms else npc_room
            give_label = f"{_KEY_NAMES[gidx]}×{rule.give_count}"
            recv_label = f"{_KEY_NAMES[recv_idx]}×{rule.recv_count}"
            step = RouteStep(
                step_index=0,
                action_type="key_exchange",
                title=f"兑换钥匙 ({give_label} → {recv_label})",
                room_id=npc_room,
                room_name=npc_rname,
                pos=npc_pos,
                hp_before=state.hero.hp,
                hp_after=hero.hp,
                mp_before=state.hero.mp,
                mp_after=hero.mp,
                cost_summary=give_label,
                gain_summary=recv_label,
                reason=f"在 {npc_room} 可达钥匙兑换处调配钥匙颜色，解锁当前缺色门",
                exact=True,
            )
            return nxt, step

        if action.kind in ("battle", "battle_q"):
            eid = action.target_eid
            if eid not in front_mons or (state.blocker_mask & (1 << eid)):
                return None
            ev = self.events[eid]
            room_ctx = self.room_combat_context_obj(ev.room_id, state.done_mask)
            assess = self.assess_monster(
                state.hero,
                eid,
                room_ctx,
                evaluate_q_chip=(action.kind == "battle_q"),
                force_python_combat=force_python_combat,
            )
            if action.kind == "battle":
                if assess.loss is None or assess.loss >= state.hero.hp:
                    return None
                net_loss = assess.loss
                q_mp_cost = 0
                post_mp = assess.post_battle_mp_gain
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
                q_mp_cost = assess.q_mp_cost
                post_mp = 0 if assess.q_kills_without_melee else assess.post_battle_mp_gain
                q_casts = assess.q_casts
                if assess.q_kills_without_melee:
                    cost_desc = f"Q×{q_casts} (-{assess.q_mp_cost}MP, 净回 {-net_loss} HP)"
                    title = f"Q×{q_casts} 无伤点杀 {assess.name}"
                else:
                    cost_desc = f"Q×{q_casts} (-{assess.q_mp_cost}MP) + 净损 {net_loss} HP"
                    title = f"Q×{q_casts} 削血击杀 {assess.name}"

            if net_loss < 0:
                new_hp, new_pool = apply_heal_with_blood_pool(
                    state.hero.hp,
                    state.hero.max_hp,
                    state.hero.hp_pool,
                    -net_loss,
                    self.has_blood_pool,
                    fill_ratio=self.blood_pool_fill_ratio,
                )
            else:
                new_hp, new_pool = state.hero.hp - net_loss, state.hero.hp_pool
            if new_hp <= 0:
                return None
            mp_after_q = max(0, state.hero.mp - q_mp_cost)
            new_mp = (
                max(mp_after_q, min(state.hero.max_mp, mp_after_q + post_mp))
                if post_mp > 0
                else max(0, mp_after_q + post_mp)
            )
            mp_delta = new_mp - state.hero.mp
            hero_after = replace(
                state.hero,
                hp=new_hp,
                hp_pool=new_pool,
                mp=new_mp,
                gold=state.hero.gold + assess.gold,
                exp=state.hero.exp + assess.exp,
            )

            gains: list[str] = []
            if assess.exp > 0:
                gains.append(f"EXP+{assess.exp}")
            if assess.gold > 0:
                gains.append(f"金币+{assess.gold}")
            if mp_delta > 0:
                gains.append(f"MP+{mp_delta}")

            skipped_ability = self.openable_pure_ability_doors(state)
            tracker = state.ability_tracker.mark_skipped_after_combat(skipped_ability)
            nxt = replace(
                state,
                hero=hero_after,
                done_mask=state.done_mask | (1 << eid),
                blocker_mask=state.blocker_mask | (1 << eid),
                hp_lost=state.hp_lost + max(0, net_loss),
                q_used=state.q_used + q_casts,
                monsters_killed=state.monsters_killed + 1,
                levels_gained=0,
                all_exact=state.all_exact and assess.exact,
                unverified_skills=state.unverified_skills | frozenset(assess.unverified_skills),
                ability_tracker=tracker,
                exchange_dirs_since_progress=frozenset(),
                consecutive_exchanges=0,
            )
            newly_openable = self.openable_pure_ability_doors(nxt)
            if newly_openable:
                nxt = replace(nxt, ability_tracker=nxt.ability_tracker.register_openable(newly_openable))
            reason = (
                f"Q×{q_casts} 较裸打省 {assess.q_hp_saved} HP"
                if q_casts > 0
                else "推进通道并积累资源"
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
    """Independently replay a planned action sequence from `initial_state` against pure-Python rules."""
    cur = initial_state
    steps: list[RouteStep] = []
    for idx, act in enumerate(actions, start=1):
        res = env.apply_action(cur, act, force_python_combat=True)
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
    """Evaluate terminal state quality under a named strategic objective.

    Zero mid-stage EXP/level-up bias: leveling settles strictly after campaign end.
    """
    h0 = init_state.hero
    h = state.hero
    _, _, _, rooms_now = env.reachable_frontier(state.blocker_mask)
    _, _, _, rooms_init = env.reachable_frontier(init_state.blocker_mask)
    new_rooms = max(0, rooms_now - rooms_init)

    eff_hp = h.hp + h.hp_pool * 0.95
    d_max_hp = h.max_hp - h0.max_hp
    d_atk = h.atk - h0.atk
    d_def = h.defense - h0.defense
    d_mdef = h.mdef - h0.mdef
    d_spd = h.spd - h0.spd
    d_mp = h.mp - h0.mp
    d_gold = h.gold - h0.gold
    d_keys = sum(
        (state.keys[i] - init_state.keys[i]) * _KEY_SCORE_WEIGHTS[i]
        for i in range(4)
    )

    stat_val = (
        d_atk * 220.0
        + d_def * 180.0
        + d_mdef * 32.0
        + d_spd * 65.0
        + d_max_hp * 0.75
        + state.ability_seeds * 650.0
    )
    progress_val = state.monsters_killed * 45.0 + new_rooms * 180.0 + d_gold * 0.15

    bp_heal_pct = env.soul_water.heal_pct if env.soul_water.level > 0 else 0.20
    bp_cost = max(260.0, h0.max_hp * bp_heal_pct * 1.5)

    if strategy == "hp_optimal":
        # Strongly prioritize remaining HP (+ blood pool) & low damage taken while rewarding real progress
        return (
            eff_hp * 1.45
            - state.hp_lost * 0.90
            + stat_val * 0.85
            + progress_val * 0.60
            + d_keys * 120.0
            - state.blood_points_spent * (bp_cost * 1.45)
            + d_mp * 12.0
        )

    if strategy == "growth_optimal":
        # Prioritize permanent mid-stage stat gems, ability seeds, and resource unlocks (0 EXP bias)
        return (
            eff_hp * 0.60
            + stat_val * 2.00
            + state.ability_seeds * 950.0
            + new_rooms * 240.0
            + d_keys * 90.0
            + d_gold * 0.25
            - state.blood_points_spent * (bp_cost * 0.95)
        )

    if strategy == "key_conserving":
        # Strongly penalize spending keys/opening doors unless net value is overwhelming
        return (
            eff_hp * 1.05
            + stat_val * 1.10
            + progress_val * 0.85
            + d_keys * 340.0
            - state.keys_spent * 420.0
            - state.doors_opened * 180.0
            - state.blood_points_spent * (bp_cost * 1.15)
        )

    # balanced_optimal
    return (
        eff_hp * 1.00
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
    counters: Optional[dict[str, int]] = None,
) -> list[SimAction]:
    """Generate prioritized legal macro actions from `state`."""
    free_eids, front_mons, front_doors, _ = env.reachable_frontier(state.blocker_mask)

    # 1. Strictly dominating free upgrades collected first in one atomic step
    if any(not (state.done_mask & (1 << eid)) and env._is_auto_free_event(env.events[eid], state) for eid in free_eids):
        return [SimAction(kind="collect_free")]

    actions: list[tuple[float, SimAction]] = []

    # 2. Frontier monsters (melee + high-value Q chip/kill; zero EXP bias)
    for meid in front_mons:
        ev = env.events[meid]
        room_ctx = env.room_combat_context_obj(ev.room_id, state.done_mask)
        assess = env.assess_monster(
            state.hero,
            meid,
            room_ctx,
            evaluate_q_chip=True,
        )
        if assess.loss is not None and assess.loss < state.hero.hp:
            prio = assess.gold * 0.5 - assess.loss * 0.8 + (200.0 if assess.exact else 0.0)
            actions.append((prio, SimAction(kind="battle", target_eid=meid)))
        if (
            assess.q_casts > 0
            and assess.q_net_hp_loss is not None
            and assess.q_net_hp_loss < state.hero.hp
            and state.hero.mp >= assess.q_mp_cost
            and (assess.q_kills_without_melee or assess.q_hp_saved >= 45)
        ):
            prio_q = assess.gold * 0.5 + assess.q_hp_saved * 1.2 - assess.q_net_hp_loss * 0.7 - assess.q_mp_cost * 12.0
            actions.append((prio_q, SimAction(kind="battle_q", target_eid=meid, q_casts=assess.q_casts)))

    # 3. Frontier doors (keys or strictly legal soul-water BP fallback; No-Late-Skim pruning)
    unmet_key_deficits: set[int] = set()
    if allow_doors:
        for deid in front_doors:
            did = env.door_ids.get(deid)
            if did and state.ability_tracker.is_pruned(did):
                if counters is not None:
                    counters["pruned_late_ability_doors"] = counters.get("pruned_late_ability_doors", 0) + 1
                continue
            d = env.events[deid].raw
            item_id = int(d.get("check_item_id", 0) or 0)
            cost_val = max(1, int(d.get("check_item_value", 1) or 1))
            cost_item = bool(d.get("cost_item", True))
            cls = env.door_classifications.get(deid)
            early_bonus = 65.0 if (cls is not None and cls.kind in ("ability_door", "key_exchange_pocket")) else 0.0
            if item_id in _DOOR_KEY_INDEX and state.keys[_DOOR_KEY_INDEX[item_id]] >= cost_val:
                actions.append((120.0 + early_bonus - cost_val * 25.0, SimAction(kind="open_door", target_eid=deid)))
            elif item_id in _DOOR_KEY_INDEX:
                unmet_key_deficits.add(item_id)
                if cost_item:
                    bp_ok, bp_cost = can_open_door_with_bp(env.items_int, item_id, cost_val, state.hero.blood_point)
                    if bp_ok:
                        actions.append((55.0 - bp_cost * 35.0, SimAction(kind="open_door", target_eid=deid)))
            elif (item_id == 97 or "血" in str(d.get("check_item_name") or "")) and state.hero.blood_point >= cost_val:
                actions.append((60.0 - cost_val * 40.0, SimAction(kind="open_door", target_eid=deid)))

    # 3b. Repeatable NPC key exchange (strictly gated by policy + NPC reachability + frontier demand + anti-ping-pong)
    if (
        allow_doors
        and unmet_key_deficits
        and state.consecutive_exchanges < 3
        and env.key_exchange_policy.allows_arbitrary_exchange
        and env.is_key_exchange_npc_reachable(state.blocker_mask)
    ):
        for ridx, rule in enumerate(env.key_exchange_policy.rules):
            if (
                rule.give_key_id not in _DOOR_KEY_INDEX
                or rule.recv_key_id not in _DOOR_KEY_INDEX
                or rule.give_count <= 0
                or rule.recv_count <= 0
            ):
                continue
            if rule.recv_key_id not in unmet_key_deficits:
                continue
            if (rule.recv_key_id, rule.give_key_id) in state.exchange_dirs_since_progress:
                continue
            if state.keys[_DOOR_KEY_INDEX[rule.give_key_id]] >= rule.give_count:
                actions.append((145.0, SimAction(kind="key_exchange", target_eid=ridx)))

    # 4. Deferred HP potions (only when without 【血精石】 and injured enough to avoid waste)
    if not env.has_blood_pool and state.hero.hp < state.hero.max_hp:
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

    # 5. Blood-pool withdrawal (`R` key, 0 BP cost) when below configured fill_ratio
    fill_target = int(state.hero.max_hp * env.blood_pool_fill_ratio)
    if env.has_blood_pool and state.hero.hp_pool > 0 and state.hero.hp < fill_target:
        actions.append((50.0, SimAction(kind="blood_pool_heal")))

    # 6. Blood-point heal (`F` key) when injured (< 65% HP or no survivable battles)
    has_battle = any(a.kind in ("battle", "battle_q") for _, a in actions)
    if (
        state.hero.blood_point > 0
        and state.hero.hp < max(fill_target, state.hero.max_hp)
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
    counters: Optional[dict[str, int]] = None,
) -> tuple[list[tuple[float, SimState, tuple[SimAction, ...]]], int]:
    """Run bounded beam search under `strategy`; returns top terminal candidates and expanded count."""
    s0 = env.initial_state
    layer: list[tuple[float, SimState, tuple[SimAction, ...]]] = [(0.0, s0, ())]
    best_pool: list[tuple[float, SimState, tuple[SimAction, ...]]] = []
    expanded = 0

    for _depth in range(horizon_steps):
        if not layer or time.perf_counter() >= deadline:
            break
        if env.backend == "rust":
            env.prefetch_layer_combats(layer)
        next_by_sig: dict[tuple[Any, ...], tuple[float, SimState, tuple[SimAction, ...]]] = {}
        for _, state, acts in layer:
            if time.perf_counter() >= deadline:
                break
            expanded += 1
            cand_actions = _generate_candidate_actions(env, state, allow_doors=allow_doors, counters=counters)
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
                sig = (
                    nxt.done_mask,
                    nxt.keys,
                    nxt.hero.blood_point,
                    nxt.hero.mp // 2,
                    nxt.hero.hp_pool // 50,
                    nxt.ability_tracker.declined_ability_doors,
                )
                prev = next_by_sig.get(sig)
                if prev is None or sc > prev[0] or (
                    sc == prev[0] and (nxt.hero.hp + nxt.hero.hp_pool) > (prev[1].hero.hp + prev[1].hero.hp_pool)
                ):
                    next_by_sig[sig] = (sc, nxt, nxt_acts)

        if not next_by_sig:
            break
        ranked = sorted(
            next_by_sig.values(),
            key=lambda item: (item[0], item[1].hero.hp + item[1].hero.hp_pool),
            reverse=True,
        )
        # Keep best states at every depth (in case deeper moves only worsen HP)
        best_pool.extend(ranked[:4])
        layer = ranked[:beam_width]

    best_pool.extend(item for item in layer if item[2])
    best_pool.sort(key=lambda item: (item[0], item[1].hero.hp + item[1].hero.hp_pool), reverse=True)
    return best_pool, expanded


def _build_route_summary(init_state: SimState, end_state: SimState, step_count: int) -> str:
    h0, h = init_state.hero, end_state.hero
    d_hp = h.hp - h0.hp
    hp_sign = f"+{d_hp}" if d_hp >= 0 else str(d_hp)
    parts = [f"{step_count}步", f"HP {h0.hp}→{h.hp} ({hp_sign})"]
    if h.hp_pool > 0:
        parts.append(f"血池 {h.hp_pool}")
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
    blood_pool_fill_ratio: Optional[float] = None,
    backend: Literal["auto", "python", "rust"] = "auto",
) -> RoutePlanBundle:
    """Search and replay-verify Top-K distinct feasible multi-step routes from live save state."""
    t0 = time.perf_counter()
    if isinstance(beam_width, bool) or not isinstance(beam_width, int) or beam_width < 1:
        raise ValueError(f"beam_width must be an integer >= 1, got {beam_width!r}")
    if (
        isinstance(time_budget_ms, bool)
        or not isinstance(time_budget_ms, (int, float))
        or not math.isfinite(float(time_budget_ms))
        or float(time_budget_ms) <= 0.0
    ):
        raise ValueError(f"time_budget_ms must be a finite number > 0, got {time_budget_ms!r}")
    time_budget_ms = float(time_budget_ms)
    if blood_pool_fill_ratio is not None:
        if (
            isinstance(blood_pool_fill_ratio, bool)
            or not isinstance(blood_pool_fill_ratio, (int, float))
            or not math.isfinite(float(blood_pool_fill_ratio))
        ):
            raise ValueError(
                f"blood_pool_fill_ratio must be a finite float in [0.0, 1.0], got {blood_pool_fill_ratio!r}"
            )
    resolved_backend = resolve_route_backend(backend)
    if not residual.level_file:
        return RoutePlanBundle(
            best_route_id=None,
            routes=(),
            comparison_highlights=("未能将当前存档映射到静态关卡数据库，无法规划多步路线。",),
            search_stats={
                "backend": resolved_backend,
                "expanded_states": 0,
                "elapsed_ms": 0.0,
                "horizon_steps": horizon_steps,
                "rooms_in_scope": 0,
                "rust_combat_calls": 0,
                "rust_battles_simulated": 0,
            },
            backend=resolved_backend,
        )

    level_data = db.load_level(residual.level_file)
    env = ResidualRouteEnv(
        residual,
        db,
        level_data,
        max_room_hops=max_room_hops,
        blood_pool_fill_ratio=blood_pool_fill_ratio,
        backend=resolved_backend,
    )
    s0 = env.initial_state
    _, _, _, init_rooms = env.reachable_frontier(s0.blocker_mask)

    strategies = (
        ("balanced_optimal", "综合最优路线", True),
        ("key_conserving", "省钥匙发育路线", False),
        ("hp_optimal", "最省血安全路线", True),
        ("growth_optimal", "能力成长/属性收益路线", True),
    )

    total_expanded = 0
    counters: dict[str, int] = {"pruned_late_ability_doors": 0}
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
            counters=counters,
        )
        total_expanded += exp

        # First pass: prefer a route whose cleared set differs AND differs meaningfully in outcome
        picked = None
        for sc, st, acts in pool:
            if not acts:
                continue
            if st.done_mask in seen_done_masks:
                continue
            # Prefer a route that either differs in keys/doors/stats or diverges early
            if strat_key != "balanced_optimal" and selected_raw:
                prev_st = selected_raw[0][3]
                same_outcome = (
                    st.hero.hp == prev_st.hero.hp
                    and st.hero.hp_pool == prev_st.hero.hp_pool
                    and st.keys_spent == prev_st.keys_spent
                    and st.ability_seeds == prev_st.ability_seeds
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
            counters=counters,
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
        if replayed_end.ability_tracker.declined_ability_doors:
            why.append("遵循能力门早开原则：已剪枝跳过后补开的纯属性能力门")
        if not replayed_end.all_exact:
            why.append(f"含未源码校验特性（{', '.join(sorted(replayed_end.unverified_skills))}），战损为近似值")

        h = replayed_end.hero
        h0 = s0.hero
        declined_list = sorted(replayed_end.ability_tracker.declined_ability_doors)
        final_dict = {
            "hp": h.hp,
            "max_hp": h.max_hp,
            "hp_pool": h.hp_pool,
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
            "declined_ability_doors": declined_list,
            "pruned_late_ability_doors": len(declined_list),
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
        best_idx = max(
            range(len(verified_routes)),
            key=lambda i: (verified_routes[i].score, verified_routes[i].final_state["hp"] + verified_routes[i].final_state.get("hp_pool", 0)),
        )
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
        stat_diff = (top.final_state["atk"] + top.final_state["defense"]) - (
            alt.final_state["atk"] + alt.final_state["defense"]
        )
        bits = []
        if hp_diff != 0:
            bits.append(f"终态血量 {'多留' if hp_diff > 0 else '少留'} {abs(hp_diff)} HP")
        if stat_diff != 0:
            bits.append(f"攻防属性 {'领先' if stat_diff > 0 else '落后'} {abs(stat_diff)} 点")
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
            "backend": resolved_backend,
            "expanded_states": total_expanded,
            "elapsed_ms": elapsed_ms,
            "horizon_steps": horizon_steps,
            "rooms_in_scope": len(env.rooms),
            "events_in_scope": len(env.events),
            "mode": residual.snapshot.mode,
            "pruned_late_ability_doors": counters["pruned_late_ability_doors"],
            "key_exchange_policy": env.key_exchange_policy.to_dict(),
            "rust_combat_calls": env.rust_combat_calls,
            "rust_battles_simulated": env.rust_battles_simulated,
        },
        backend=resolved_backend,
    )

"""General-purpose multi-stage topological milestone relay solver for large towers.

Purely topology-driven (zero tower-name, floor-ID, or coordinate hardcoding; zero
oracle references). Imports ``mota.static_solver`` read-only and chains
progress-bucketed beam searches across automatically discovered zone bottlenecks
(stat resets, arena/gauntlet temp locks, shop unlocks, cross-zone staircases),
passing a multi-objective Pareto frontier of diverse ``Node`` seeds between
stages so the final winning ``Node`` maintains an unbroken parent chain from
``tower.initial`` through ``tower.exit_at`` (or the deepest reached milestone).
"""
from __future__ import annotations
import copy
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from time import perf_counter
from typing import Callable, Iterable, Sequence
from mota.ir import Node, StaticTowerIR
from mota.lns_polish import windowed_exact_polish
from mota.rust_core import pack_mask_u32_f64
from mota.static_solver import (
    TowerAnalysis,
    _shop_exchange_priority,
    _smooth_stat_priority,
    _tower_battle_loss,
    bucketed_beam_search,
)

@dataclass(frozen=True)
class StageMilestone:
    """One topological zone stage in a multi-stage relay plan."""
    index: int
    max_floor: int
    next_floor: int | None
    target_comp: int | None
    allowed_event_mask: int | None
    reasons: tuple[str, ...] = ()
    is_final: bool = False

@dataclass
class StageRunSummary:
    """Telemetry for a single relay stage."""
    stage_index: int
    max_floor: int
    next_floor: int | None
    is_final: bool
    reasons: tuple[str, ...]
    input_seeds: int
    reached_count: int
    retained_seeds: int
    best_hp: int | None
    best_atk: int | None
    best_def: int | None
    best_tools_total: int | None
    expanded: int
    elapsed_sec: float
    reached: bool

@dataclass
class StagedRelayResult:
    """Result returned by ``solve_staged_relay``."""
    best_node: Node | None
    full_solved: bool
    deepest_stage_index: int
    deepest_floor: int
    milestones: list[StageMilestone] = field(default_factory=list)
    stage_summaries: list[StageRunSummary] = field(default_factory=list)
    final_seeds: list[Node] = field(default_factory=list)
    total_expanded: int = 0
    elapsed_sec: float = 0.0

def _floor_sequence(tower: StaticTowerIR) -> list[int]:
    """Return sorted floor numbers present in ``tower.cells``."""
    floors = sorted({int(pos[0]) for pos in tower.cells})
    return floors

def _portal_targets_from_floor(
    tower: StaticTowerIR,
    analysis: TowerAnalysis,
    src_floor: int,
    preferred_next_floor: int | None,
    exit_floor: int,
) -> int:
    """Compute target component bitmask for stepping past ``src_floor``."""
    cell_to_comp = getattr(tower, "parts", None) or {}
    mask = 0
    if preferred_next_floor is not None:
        for src, dst in tower.portals.items():
            if int(src[0]) == src_floor and int(dst[0]) == preferred_next_floor:
                cid = cell_to_comp.get(dst)
                if cid is not None:
                    mask |= 1 << cid
    if mask:
        return mask
    for src, dst in tower.portals.items():
        if int(src[0]) == src_floor and int(dst[0]) > src_floor and int(dst[0]) != exit_floor:
            cid = cell_to_comp.get(dst)
            if cid is not None:
                mask |= 1 << cid
    if mask:
        return mask
    if preferred_next_floor is not None and preferred_next_floor != exit_floor:
        for pos in tower.cells:
            if int(pos[0]) == preferred_next_floor:
                cid = cell_to_comp.get(pos)
                if cid is not None:
                    mask |= 1 << cid
    return mask

def _event_mask_up_to_floor(tower: StaticTowerIR, max_floor: int) -> int:
    """Build bitmask of all events located on floors ``<= max_floor`` plus prereqs.

    Skips ``breakable`` events when no ``BreakSpec`` tool is available initially
    or collectible on floors ``<= max_floor`` (keeps early zones fast and focused).
    """
    sp_defs = getattr(tower, "spatial_tool_defs", None) or ()
    n_regular_tools = len(getattr(tower, "tool_defs", None) or ())
    break_slot_indices = {n_regular_tools + idx for idx, sp in enumerate(sp_defs) if type(sp).__name__ == "BreakSpec"}
    init_tools = getattr(tower.initial, "tools", ()) or ()
    has_break_tool = any(slot < len(init_tools) and int(init_tools[slot]) > 0 for slot in break_slot_indices)
    if not has_break_tool and break_slot_indices:
        for ev in tower.events:
            if int(ev.at[0]) <= max_floor and ev.kind == "tool":
                slot = ev.value[0] if isinstance(ev.value, tuple) and ev.value else ev.value
                if isinstance(slot, int) and slot in break_slot_indices:
                    has_break_tool = True
                    break
    mask = 0
    for idx, ev in enumerate(tower.events):
        if int(ev.at[0]) <= max_floor:
            if ev.kind == "breakable" and not has_break_tool:
                continue
            mask |= 1 << idx
    # Pull in any explicit event_prereqs transitively so we never lock an event inside the zone.
    prereqs = getattr(tower, "event_prereqs", None) or {}
    changed = True
    while changed:
        changed = False
        for idx, req in prereqs.items():
            if (mask & (1 << idx)) and req and (mask & req) != req:
                mask |= req
                changed = True
    return mask

def discover_stage_milestones(
    tower: StaticTowerIR,
    analysis: TowerAnalysis | None = None,
    *,
    min_floor_span: int = 7,
    max_stages: int = 6,
    stop_at_floor: int | None = None,
) -> list[StageMilestone]:
    """Automatically detect topological stage milestones for a multi-floor tower.

    Uses only generic ``StaticTowerIR`` structure:
    - ``stat_reset`` events (e.g. mid-tower capture/reset)
    - ``gauntlet`` sequential battle events
    - ``temp_cell_locks`` (arena / sealed-boss floors)
    - Shop unlock floors (``shop.at[0]``)
    - Cross-zone staircase chokepoints
    """
    if analysis is None:
        analysis = TowerAnalysis(tower)
    floors = _floor_sequence(tower)
    if not floors:
        return [
            StageMilestone(
                index=0,
                max_floor=int(tower.exit_at[0]),
                next_floor=None,
                target_comp=None,
                allowed_event_mask=None,
                reasons=("final",),
                is_final=True,
            )
        ]
    start_floor = int(tower.initial.at[0])
    exit_floor = int(tower.exit_at[0])
    effective_cap = exit_floor if stop_at_floor is None else min(int(stop_at_floor), exit_floor)
    # Collect per-floor topological bottleneck scores & reasons.
    floor_reasons: dict[int, list[str]] = {}
    floor_score: dict[int, float] = {}

    def _add(f: int, weight: float, reason: str) -> None:
        if f <= start_floor or f >= effective_cap:
            return
        floor_score[f] = floor_score.get(f, 0.0) + weight
        lst = floor_reasons.setdefault(f, [])
        if reason not in lst:
            lst.append(reason)
    cross_mask = int(getattr(tower, "cross_event_mask", 0) or 0)
    for ev_idx, ev in enumerate(tower.events):
        f = int(ev.at[0])
        if cross_mask and ((cross_mask >> ev_idx) & 1):
            _add(f, 5.5, "cross_relic")
        if ev.kind == "stat_reset":
            _add(f, 5.0, "stat_reset")
        elif ev.kind == "gauntlet":
            _add(f, 6.0, "gauntlet")
        elif ev.kind in ("item", "pct_stat"):
            _add(f, 3.0, "crucial_item")
        elif ev.kind == "stat" and isinstance(ev.value, tuple) and len(ev.value) >= 2:
            if max(int(ev.value[0]), int(ev.value[1])) >= 10:
                _add(f, 2.2, "major_equip")
    temp_locks = getattr(tower, "temp_cell_locks", None) or {}
    lock_floors: dict[int, int] = {}
    for pos in temp_locks:
        f = int(pos[0])
        lock_floors[f] = lock_floors.get(f, 0) + 1
    for f, cnt in lock_floors.items():
        _add(f, 4.5 + min(2.0, 0.2 * cnt), f"temp_lock({cnt})")
    for shop in getattr(tower, "shops", ()) or ():
        if getattr(shop, "at", None) is not None:
            _add(int(shop.at[0]), 2.5, "shop_unlock")
    # Score floors containing cells gated by cross-floor prerequisite events (e.g. secret bypasses).
    n_all_ev = len(tower.events)
    cross_gate_floors: set[int] = set()
    for c_pos, c_pm in (getattr(tower, "cell_prereqs", None) or {}).items():
        cf = int(c_pos[0])
        m_cp = int(c_pm)
        while m_cp:
            lsb = m_cp & -m_cp
            ei_cp = lsb.bit_length() - 1
            m_cp ^= lsb
            if ei_cp < n_all_ev and int(tower.events[ei_cp].at[0]) != cf:
                cross_gate_floors.add(cf)
                break
    for cf in cross_gate_floors:
        _add(cf, 5.2, "cross_floor_gate")
    # Identify cross-zone upward staircase chokepoints (floors with a single upward portal).
    up_portals: dict[int, list[tuple[tuple[int, int, int], tuple[int, int, int]]]] = {}
    for src, dst in tower.portals.items():
        if int(dst[0]) > int(src[0]):
            up_portals.setdefault(int(src[0]), []).append((src, dst))
    for f, ups in up_portals.items():
        if len(ups) == 1:
            _add(f, 0.8, "single_up_stair")
    # Small towers do not need multi-stage splitting unless explicitly capped.
    usable_floors = [f for f in floors if start_floor <= f <= effective_cap]
    if len(usable_floors) <= max(min_floor_span + 2, 4) and stop_at_floor is None:
        return [
            StageMilestone(
                index=0,
                max_floor=exit_floor,
                next_floor=None,
                target_comp=None,
                allowed_event_mask=None,
                reasons=("final_direct",),
                is_final=True,
            )
        ]
    # Select well-spaced intermediate milestone floors greedily by score while respecting min_floor_span.
    max_intermediates = max(0, max_stages - 1)
    floor_pos = {f: idx for idx, f in enumerate(usable_floors)}
    candidates = [
        f
        for f in usable_floors
        if floor_score.get(f, 0.0) >= 1.5
        and floor_pos[f] >= max(2, min_floor_span // 2)
        and (len(usable_floors) - 1 - floor_pos[f]) >= max(2, min_floor_span // 2)
    ]
    if not candidates:
        candidates = [
            f
            for f in usable_floors
            if f in floor_score
            and floor_pos[f] >= max(2, min_floor_span // 2)
            and (len(usable_floors) - 1 - floor_pos[f]) >= max(2, min_floor_span // 2)
        ]
    # Prefer high-signal bottleneck floors (temp_lock / gauntlet / stat_reset / shop_unlock).
    ranked = sorted(candidates, key=lambda f: (-floor_score[f], f))
    chosen: list[int] = []
    for f in ranked:
        if len(chosen) >= max_intermediates:
            break
        if all(abs(floor_pos[f] - floor_pos[c]) >= min_floor_span for c in chosen):
            chosen.append(f)
    # If a very large tower had sparse explicit bottlenecks, add evenly spaced fallback milestones.
    span = len(usable_floors) - 1
    if not chosen and span >= max(min_floor_span * 2, 12) and max_intermediates > 0:
        n_bins = min(max_intermediates + 1, max(2, span // max(min_floor_span, 1)))
        for k in range(1, n_bins):
            idx = int(round(k * span / n_bins))
            f = usable_floors[min(max(1, idx), len(usable_floors) - 2)]
            if f not in chosen:
                chosen.append(f)
                floor_reasons.setdefault(f, []).append("zone_stride")
    chosen.sort()
    if chosen and min_floor_span >= 4:
        max_gap, margin = min_floor_span + 1, max(2, min_floor_span // 2)
        anchors = list(chosen) + ([effective_cap] if effective_cap > chosen[-1] else [])
        extra_mid = [
            max(inner, key=lambda f: (floor_score.get(f, 0.0), -abs(floor_pos[f] - (floor_pos[a_f] + floor_pos[b_f]) // 2)))
            for a_f, b_f in zip(anchors, anchors[1:])
            if floor_pos[b_f] - floor_pos[a_f] > max_gap
            and (inner := [f for f in usable_floors[floor_pos[a_f] + margin : floor_pos[b_f] - margin + 1] if f not in chosen])
        ]
        if extra_mid:
            chosen = sorted(set(chosen) | set(extra_mid))
    milestones: list[StageMilestone] = []
    for stage_idx, mf in enumerate(chosen):
        pos_i = floor_pos[mf]
        nxt_f = usable_floors[pos_i + 1] if pos_i + 1 < len(usable_floors) else None
        t_comp = _portal_targets_from_floor(tower, analysis, mf, nxt_f, exit_floor)
        if not t_comp:
            continue
        milestones.append(
            StageMilestone(
                index=len(milestones),
                max_floor=mf,
                next_floor=nxt_f,
                target_comp=t_comp,
                allowed_event_mask=_event_mask_up_to_floor(tower, mf),
                reasons=tuple(floor_reasons.get(mf, ("milestone",))),
                is_final=False,
            )
        )
    # Final stage: either reach tower.exit_at or reach stop_at_floor's next floor.
    if stop_at_floor is not None and effective_cap < exit_floor:
        pos_cap = floor_pos.get(effective_cap, len(usable_floors) - 1)
        all_pos = {f: i for i, f in enumerate(floors)}
        cap_all_idx = all_pos.get(effective_cap, len(floors) - 1)
        nxt_after_cap = floors[cap_all_idx + 1] if cap_all_idx + 1 < len(floors) else None
        t_comp_cap = _portal_targets_from_floor(tower, analysis, effective_cap, nxt_after_cap, exit_floor)
        milestones.append(
            StageMilestone(
                index=len(milestones),
                max_floor=effective_cap,
                next_floor=nxt_after_cap,
                target_comp=t_comp_cap or None,
                allowed_event_mask=_event_mask_up_to_floor(tower, effective_cap),
                reasons=("capped_milestone",),
                is_final=not bool(t_comp_cap),
            )
        )
    else:
        milestones.append(
            StageMilestone(
                index=len(milestones),
                max_floor=exit_floor,
                next_floor=None,
                target_comp=None,
                allowed_event_mask=None,
                reasons=("exit_goal",),
                is_final=True,
            )
        )
    return milestones

def _escalating_counter_ids(tower: StaticTowerIR | None) -> tuple[int, ...]:
    """Return all shared/escalating shop counter IDs whose price grows with count."""
    if tower is None:
        return ()
    shops = getattr(tower, "shops", ()) or ()
    counts0 = list(getattr(getattr(tower, "initial", None), "shop_counts", ()) or ())
    if not shops or not counts0:
        return ()
    esc: set[int] = set()
    for sh in shops:
        cid = int(getattr(sh, "counter_id", -1))
        if cid < 0 or cid >= len(counts0) or cid in esc:
            continue
        c_next = list(counts0)
        c_next[cid] += 1
        c_next_t = tuple(c_next)
        c0_t = tuple(counts0)
        for oidx in range(len(getattr(sh, "options", ()) or ())):
            if sh.price(oidx, c_next_t) > sh.price(oidx, c0_t):
                esc.add(cid)
                break
    return tuple(sorted(esc))

def _crucial_item_event_mask(tower: StaticTowerIR | None) -> int:
    """Bitmask of permanent strategic events (cross/special items/pct_stat/major equipment/spatial tools) in ``tower``."""
    if tower is None:
        return 0
    mask = int(getattr(tower, "cross_event_mask", 0) or 0) | int(getattr(tower, "magic_immune_mask", 0) or 0)
    sp_slots = set((getattr(tower, "spatial_tool_by_slot", None) or {}).keys())
    trade_tools = getattr(tower, "trade_tool_deltas", None) or {}
    for idx, ev in enumerate(getattr(tower, "events", ()) or ()):
        if ev.kind == "item" and ev.value == "fly":
            continue
        if ev.kind in ("item", "pct_stat"):
            mask |= 1 << idx
        elif ev.kind == "tool":
            if not sp_slots or (isinstance(ev.value, tuple) and len(ev.value) >= 1 and int(ev.value[0]) in sp_slots):
                mask |= 1 << idx
        elif ev.kind == "trade" and ev.at in trade_tools:
            mask |= 1 << idx
        elif (ev.kind == "stat" and isinstance(ev.value, tuple) and len(ev.value) >= 2 and int(ev.value[1]) >= 20):
            # Major mid/late-game equipment spikes (e.g. +20/+40/+100 swords & shields)
            # save multiple escalating shop buys without perturbing early +10 gear routing.
            mask |= 1 << idx
    return mask

def _structural_prereq_event_mask(
    tower: StaticTowerIR | None,
    max_floor: int | None = None,
) -> int:
    """Bitmask of cross-floor non-combat prerequisite events unlocking cells or events.

    Includes transitive prerequisites over ``event_prereqs`` strictly when the source
    event lies on an earlier floor than its unlocked cell/event (``src_floor < dst_floor``),
    so cross-floor NPC talks or switches (e.g. an early NPC unlocking a secret passage or
    boss seal on a higher floor) stay visible inside rolling frontier windows without
    prematurely rewarding same-floor arena traps or stat-reset ambushes.
    """
    if tower is None:
        return 0
    events = getattr(tower, "events", ()) or ()
    n_ev = len(events)
    if n_ev == 0:
        return 0
    # Track the maximum unlocked target floor for each prerequisite event bit.
    max_dst_floor: dict[int, int] = {}
    portals = getattr(tower, "portals", None) or {}
    for pos, pm in (getattr(tower, "cell_prereqs", None) or {}).items():
        dst_f = int(pos[0])
        if pos in portals:
            dst_f = max(dst_f, int(portals[pos][0]))
        if max_floor is not None and dst_f > int(max_floor):
            continue
        m = int(pm)
        while m:
            lsb = m & -m
            ei = lsb.bit_length() - 1
            m ^= lsb
            if ei < n_ev and dst_f > max_dst_floor.get(ei, -1):
                max_dst_floor[ei] = dst_f
    ev_pre = getattr(tower, "event_prereqs", None) or {}
    for target_ei, pm in ev_pre.items():
        if not (0 <= int(target_ei) < n_ev):
            continue
        dst_f = int(events[target_ei].at[0])
        if max_floor is not None and dst_f > int(max_floor):
            continue
        m = int(pm)
        while m:
            lsb = m & -m
            ei = lsb.bit_length() - 1
            m ^= lsb
            if ei < n_ev and dst_f > max_dst_floor.get(ei, -1):
                max_dst_floor[ei] = dst_f
    for src_pos, f_targets in (getattr(tower, "fly_edges", None) or {}).items():
        dst_f = int(src_pos[0])
        if max_floor is not None and dst_f > int(max_floor) + 1:
            continue
        for f_entry in f_targets:
            m = int(f_entry[1])
            while m:
                lsb = m & -m
                ei = lsb.bit_length() - 1
                m ^= lsb
                if ei < n_ev and dst_f > max_dst_floor.get(ei, -1):
                    max_dst_floor[ei] = dst_f
    # Propagate max_dst_floor transitively through event_prereqs.
    queue = list(max_dst_floor.items())
    while queue:
        ei, dst_f = queue.pop()
        pm = ev_pre.get(ei, 0)
        while pm:
            lsb = pm & -pm
            pe = lsb.bit_length() - 1
            pm ^= lsb
            if pe < n_ev and dst_f > max_dst_floor.get(pe, -1):
                max_dst_floor[pe] = dst_f
                queue.append((pe, dst_f))
    out = 0
    for ei, dst_f in max_dst_floor.items():
        ev = events[ei]
        if int(ev.at[0]) < dst_f and ev.kind in ("talk", "trade", "item", "tool"):
            out |= 1 << ei
    return out

def _analyze_shared_counter_inflation(
    tower: StaticTowerIR,
    max_floor: int,
) -> dict[int, tuple[float, float]]:
    """Pre-scan all shops to detect shared-counter higher-ratio shops on upper floors.

    Returns ``{counter_id: (future_to_local_ratio, local_best_stat_gain)}`` for
    every escalating ``counter_id`` that has a strictly higher single-purchase
    stat or HP yield on floors ``> max_floor`` than on floors ``<= max_floor``.
    """
    esc_cids = set(_escalating_counter_ids(tower))
    if not esc_cids:
        return {}
    shops = getattr(tower, "shops", ()) or ()
    local_best: dict[int, float] = {}
    future_best: dict[int, float] = {}
    for sh in shops:
        cid = int(getattr(sh, "counter_id", -1))
        if cid not in esc_cids:
            continue
        stat_gain = max(
            (
                float(getattr(opt, "attack", 0))
                + float(getattr(opt, "defense", 0))
                + float(getattr(opt, "ward", 0))
                for opt in (getattr(sh, "options", ()) or ())
            ),
            default=0.0,
        )
        if stat_gain <= 0.0:
            stat_gain = max(
                (float(getattr(opt, "hp", 0)) for opt in (getattr(sh, "options", ()) or ())),
                default=0.0,
            )
        if stat_gain <= 0.0:
            continue
        sh_at = getattr(sh, "at", None)
        is_local = sh_at is None or int(sh_at[0]) <= max_floor
        if is_local:
            local_best[cid] = max(local_best.get(cid, 0.0), stat_gain)
        else:
            future_best[cid] = max(future_best.get(cid, 0.0), stat_gain)
    out: dict[int, tuple[float, float]] = {}
    for cid, loc_g in local_best.items():
        fut_g = future_best.get(cid, 0.0)
        if fut_g > loc_g > 0.0:
            out[cid] = (fut_g / loc_g, loc_g)
    return out

def _seed_feature_vec(
    node: Node,
    escalating_cids: tuple[int, ...] = (),
    crucial_mask: int = 0,
) -> tuple[int, int, int, int, int, int, int, int]:
    """Multi-objective feature vector for Pareto frontier seed retention.

    Dimensions:
    0: hp
    1: attack
    2: defense
    3: spatial tools + bombs + wands held
    4: keys total
    5: gold + xp reserve
    6: -escalating_shop_counts (fewer shared/escalating shop buys is better)
    7: crucial_items_count (permanent strategic items like cross/coin/pct_stat + spatial tools)
    """
    s = node.state
    tools_sum = (
        sum(int(x) for x in (getattr(s, "tools", ()) or ()))
        + int(getattr(s, "bombs", 0))
        + int(getattr(s, "wands", 0))
    )
    keys_tuple = getattr(s, "keys", ()) or ()
    keys_sum = sum(int(x) * (1 if i == 0 else (3 if i == 1 else 8)) for i, x in enumerate(keys_tuple))
    econ = int(getattr(s, "gold", 0)) + int(getattr(s, "xp", 0))
    sc = getattr(s, "shop_counts", ()) or ()
    if escalating_cids:
        esc_buys = sum(int(sc[cid]) for cid in escalating_cids if cid < len(sc))
    else:
        esc_buys = sum(int(x) for x in sc)
    perm_crucial = (int(s.done) & crucial_mask).bit_count() if crucial_mask else 0
    return (
        int(s.hp),
        int(s.attack),
        int(s.defense),
        tools_sum,
        keys_sum,
        econ,
        -esc_buys,
        perm_crucial,
    )

def _dominates(a: tuple[int, ...], b: tuple[int, ...]) -> bool:
    """Return True if vector ``a`` Pareto-dominates ``b`` (all >= and at least one >)."""
    ge_all = True
    gt_any = False
    for x, y in zip(a, b):
        if x < y:
            ge_all = False
            break
        if x > y:
            gt_any = True
    return ge_all and gt_any

def extract_pareto_seeds(
    nodes: Iterable[Node],
    *,
    max_seeds: int = 10,
    tower: StaticTowerIR | None = None,
) -> list[Node]:
    """Retain a diverse Pareto-frontier set of relay seeds with hard shop-buy bucketing."""
    dedup: dict[tuple, Node] = {}
    for nd in nodes:
        if nd is None:
            continue
        s = nd.state
        key = (
            s.done, s.at, s.attack, s.defense, s.ward, s.keys,
            getattr(s, "bombs", 0), getattr(s, "wands", 0),
            getattr(s, "tools", ()), getattr(s, "shop_counts", ()),
        )
        prev = dedup.get(key)
        if prev is None or (s.hp, getattr(s, "gold", 0)) > (prev.state.hp, getattr(prev.state, "gold", 0)):
            dedup[key] = nd
    pool = list(dedup.values())
    if not pool:
        return []
    esc_cids = _escalating_counter_ids(tower)
    crucial_mask = _crucial_item_event_mask(tower)
    vecs = {id(n): _seed_feature_vec(n, esc_cids, crucial_mask) for n in pool}

    def _potential_score(n: Node) -> tuple[int, int, int]:
        v = vecs[id(n)]
        return (v[7], v[0] + 30 * (v[1] + v[2]) + 120 * v[3] + 500 * v[7] + 600 * v[6] + int(0.5 * v[5]), v[0])
    pareto = [n for n in pool if not any(m is not n and _dominates(vecs[id(m)], vecs[id(n)]) for m in pool)] or pool
    selected: list[Node] = []
    seen_ids: set[int] = set()
    if crucial_mask:
        best_cr = max(pareto, key=lambda n: (vecs[id(n)][7], vecs[id(n)][6], n.state.attack + n.state.defense, n.state.hp))
        if vecs[id(best_cr)][7] > 0:
            seen_ids.add(id(best_cr))
            selected.append(best_cr)
    if esc_cids:
        by_n: dict[int, list[Node]] = {}
        for n in pool:
            if int(n.state.hp) > 0:
                by_n.setdefault(-vecs[id(n)][6], []).append(n)
        n_seat_cap = max(3, (max_seeds * 3) // 5)
        for rank_n, nv in enumerate(sorted(by_n)):
            if len(selected) >= min(max_seeds, n_seat_cap):
                break
            cands_n = by_n[nv]
            best_hp_n = max(cands_n, key=lambda x: (vecs[id(x)][7], x.state.hp + 25 * (x.state.attack + x.state.defense), vecs[id(x)][4], vecs[id(x)][5]))
            if id(best_hp_n) not in seen_ids:
                seen_ids.add(id(best_hp_n))
                selected.append(best_hp_n)
            if rank_n == 0 and len(cands_n) >= 2:
                for key_fn_0 in (
                    lambda x: (vecs[id(x)][7], vecs[id(x)][4], x.state.hp, vecs[id(x)][5]),
                    lambda x: (vecs[id(x)][7], vecs[id(x)][5], vecs[id(x)][4], x.state.hp),
                ):
                    if len(selected) >= min(max_seeds, n_seat_cap):
                        break
                    cand0 = max(cands_n, key=key_fn_0)
                    if id(cand0) not in seen_ids:
                        seen_ids.add(id(cand0))
                        selected.append(cand0)
    elif len(pool) <= max_seeds:
        pool.sort(key=_potential_score, reverse=True)
        return pool

    def _pick_best(key_fn: Callable[[Node], tuple]) -> None:
        if len(selected) >= max_seeds:
            return
        best_n = max(pareto, key=key_fn)
        if id(best_n) not in seen_ids:
            seen_ids.add(id(best_n))
            selected.append(best_n)
    # Anchor specialists across all major resource and anti-inflation dimensions.
    # Put frugal low-shop-count & crucial-item anchors first so seeds[0] is high-potential.
    _pick_best(lambda n: (vecs[id(n)][7], vecs[id(n)][6], n.state.attack + n.state.defense, n.state.hp))
    _pick_best(lambda n: (vecs[id(n)][6], vecs[id(n)][7], n.state.hp + 25 * (n.state.attack + n.state.defense)))
    _pick_best(lambda n: (n.state.hp, vecs[id(n)][6], n.state.attack + n.state.defense))
    _pick_best(lambda n: (n.state.attack, vecs[id(n)][6], n.state.hp, n.state.defense))
    _pick_best(lambda n: (n.state.defense, vecs[id(n)][6], n.state.hp, n.state.attack))
    _pick_best(lambda n: (n.state.attack + n.state.defense, vecs[id(n)][6], n.state.hp))
    _pick_best(lambda n: (vecs[id(n)][3], vecs[id(n)][7], vecs[id(n)][6], n.state.hp))  # tools + bombs
    _pick_best(lambda n: (vecs[id(n)][4], vecs[id(n)][6], n.state.hp))  # weighted keys (favors blue/red)
    _pick_best(lambda n: (int(n.state.keys[0]) if getattr(n.state, "keys", ()) else 0, vecs[id(n)][6], n.state.hp))  # yellow keys
    _pick_best(
        lambda n: (
            sum(int(x) * (1 if i == 1 else 3) for i, x in enumerate(getattr(n.state, "keys", ()) or ()) if i >= 1),
            vecs[id(n)][6],
            n.state.hp,
        )
    )  # rare keys (blue/red)
    _pick_best(lambda n: (vecs[id(n)][5], vecs[id(n)][6], n.state.hp))  # gold + xp
    # Fill remaining slots from remaining Pareto nodes, then general pool by composite potential.
    rem_pareto = [n for n in pareto if id(n) not in seen_ids]
    rem_pareto.sort(key=_potential_score, reverse=True)
    for n in rem_pareto:
        if len(selected) >= max_seeds:
            break
        seen_ids.add(id(n))
        selected.append(n)
    if len(selected) < max_seeds:
        rem_all = [n for n in pool if id(n) not in seen_ids]
        rem_all.sort(key=_potential_score, reverse=True)
        for n in rem_all:
            if len(selected) >= max_seeds:
                break
            seen_ids.add(id(n))
            selected.append(n)
    return selected

def _pack_stage_heur_spec(base_cfg: tuple, extra_masks: tuple = (), subgoal: tuple | None = None) -> tuple:
    (
        atk_w, def_w, ward_w, gold_rate, xp_rate, def_damp,
        floor_w, max_fl_cap, tool_w, infl_w, soft_cap, abs_cap,
        kw_scaled, hp_mult_slots, infl_items, desc_floor_masks, base_masks,
    ) = base_cfg
    all_masks = (*base_masks, *extra_masks)
    p: list[float] = [
        float(ward_w), float(floor_w), float(max_fl_cap), float(tool_w), float(infl_w),
        float(-1 if soft_cap is None else soft_cap), float(-1 if abs_cap is None else abs_cap),
        float(len(kw_scaled)), *(float(x) for x in kw_scaled), float(len(hp_mult_slots)),
    ]
    for sl, mr in hp_mult_slots:
        p.extend((float(sl), float(mr)))
    p.append(float(len(infl_items)))
    for cid, ratio, ref_u, base_k in infl_items:
        p.extend((float(cid), float(ratio), float(ref_u), float(base_k)))
    df_act = desc_floor_masks if floor_w else ()
    p.append(float(len(df_act)))
    for fl_v, fl_m in df_act:
        p.extend((float(fl_v), *pack_mask_u32_f64(fl_m)))
    p.append(float(len(all_masks)))
    for w_m, cap_c, min_a, early_r, m_bits in all_masks:
        p.extend((float(w_m), float(cap_c), float(min_a), 1.0 if early_r else 0.0, *pack_mask_u32_f64(m_bits)))
    if subgoal is None:
        p.append(0.0)
    else:
        (
            na, na_add, na_w, na_hit, atk_sg, nhp, hp_sg, h1_hp_m,
            ng, yk_sg, h1_yd_need, anc_yk, kt_m, h1_yd_m, kt_cm,
            forb_sh, b_sc, need_eyk, min_k, rkd,
        ) = subgoal
        p.extend((
            1.0, float(na), float(na_add), float(na_w), float(na_hit), float(atk_sg),
            float(nhp), float(hp_sg), *pack_mask_u32_f64(h1_hp_m),
            float(ng), float(yk_sg), float(h1_yd_need), float(anc_yk),
            *pack_mask_u32_f64(kt_m), *pack_mask_u32_f64(h1_yd_m), float(kt_cm),
            1.0 if forb_sh else 0.0, float(len(b_sc)), *(float(x) for x in b_sc),
            1.0 if need_eyk else 0.0, float(min_k), float(len(rkd)),
        ))
        for kc, d_cnt, dm in rkd:
            p.extend((float(kc), float(d_cnt), *pack_mask_u32_f64(dm)))
    return ("stage_local_shop", float(atk_w), float(def_w), float(gold_rate), float(xp_rate), bool(def_damp), tuple(p))

def _stage_local_shop_priority(
    tower: StaticTowerIR,
    analysis: TowerAnalysis,
    max_floor: int,
    *,
    atk_mult: float = 1.7,
    def_mult: float = 1.6,
    key_cost_scale: float = 0.5,
    gold_mult: float = 1.0,
    floor_w: float = 0.0,
    tool_w: float = 0.0,
    inflation_ratios: dict[int, tuple[float, float]] | None = None,
    inflation_penalty_w: float = 0.0,
    crucial_mask: int = 0,
    crucial_w: float = 0.0,
    soft_buy_cap: int | None = None,
    abs_buy_cap: int | None = None,
    base_shop_counts: tuple[int, ...] | None = None,
    rare_key_mode: bool = False,
    rare_key_boost: float = 1.0,
) -> Callable:
    """Stage-local HP-equivalent priority with cross-zone shared-counter inflation awareness.

    Uses local shops (floors <= max_floor) evaluated at ``base_shop_counts`` (current
    stage entry counts rather than initial zeros) so rising escalating-shop prices do
    not overvalue unspent gold and starve mid/late-zone stat purchases, while penalizing
    excessive early-zone buys on escalating ``counter_id`` shops whenever higher floors
    offer a strictly higher stat/HP yield per buy under the same counter.
    """
    local_shops = [
        sh
        for sh in (getattr(analysis, "shops", ()) or ())
        if getattr(sh, "at", None) is None or int(sh.at[0]) <= max_floor
    ]
    _exit_fl_val = int(tower.exit_at[0]) if getattr(tower, "exit_at", None) is not None else None
    hp_mult_slots = (
        tuple(
            (ti, float(int(td[2])) / float(max(1, int(td[3]))))
            for ti, td in enumerate(getattr(tower, "tool_defs", ()) or ())
            if len(td) >= 4 and int(td[2]) > 0
        )
        if (_exit_fl_val is None or max_floor >= _exit_fl_val)
        else ()
    )
    if not local_shops:
        base_fn = _smooth_stat_priority(analysis, atk_mult / 1.5, def_mult / 1.5, key_weight=0.2)
        no_shop_gold_sinks: list[tuple[int, int]] = []
        no_shop_kt_mask = 0
        for ei_ns, ev_ns in enumerate(getattr(tower, "events", ()) or ()):
            if int(ev_ns.at[0]) > max_floor:
                continue
            if ev_ns.kind == "toll" and isinstance(ev_ns.value, (int, float)) and int(ev_ns.value) > 0:
                no_shop_gold_sinks.append((1 << ei_ns, int(ev_ns.value)))
            elif ev_ns.kind == "trade" and isinstance(ev_ns.value, tuple) and len(ev_ns.value) >= 7 and ev_ns.value[0] == "gold" and int(ev_ns.value[1]) > 0:
                no_shop_gold_sinks.append((1 << ei_ns, int(ev_ns.value[1])))
                if ev_ns.value[6] and all(int(q) > 0 for _, q in ev_ns.value[6]):
                    no_shop_kt_mask |= 1 << ei_ns
        def _no_shop_prio(node: Node, spares) -> float:
            s = node.state
            val = float(base_fn(node, spares))
            if no_shop_gold_sinks and gold_mult > 0.0:
                dm_ns = int(s.done)
                rem_g_need = sum(c for bit, c in no_shop_gold_sinks if not (dm_ns & bit))
                if rem_g_need > 0:
                    val += 1.5 * gold_mult * min(int(getattr(s, "gold", 0)), rem_g_need)
                if no_shop_kt_mask:
                    val += 140.0 * (dm_ns & no_shop_kt_mask).bit_count()
            if floor_w:
                val += floor_w * min(int(s.at[0]), max_floor + 1)
            if tool_w:
                t_cnt = (
                    sum(int(x) for x in (getattr(s, "tools", ()) or ()))
                    + int(getattr(s, "bombs", 0))
                    + int(getattr(s, "wands", 0))
                )
                val += tool_w * t_cnt
            if hp_mult_slots:
                s_tl = getattr(s, "tools", ()) or ()
                for ti_m, mr_m in hp_mult_slots:
                    if ti_m < len(s_tl) and int(s_tl[ti_m]) > 0:
                        val += int(s_tl[ti_m]) * (1.05 * float(s.hp) * mr_m)
            if crucial_mask and crucial_w:
                val += crucial_w * (int(s.done) & crucial_mask).bit_count()
            return val
        return _no_shop_prio
    counts_ref = (base_shop_counts if base_shop_counts is not None else getattr(tower.initial, "shop_counts", ()))
    esc_cids = set(_escalating_counter_ids(tower))
    # Calibrate local HP scale from nearby floor potions (85th percentile) so escalating
    # shops with a small static opt.hp (e.g. +100) do not under-value upper-zone stats.
    pot_lo = max(1, int(max_floor) - 10)
    zone_pots = sorted(
        int(ev.value)
        for ev in (getattr(tower, "events", ()) or ())
        if ev.kind == "hp"
        and pot_lo <= int(ev.at[0]) <= int(max_floor)
        and isinstance(ev.value, (int, float))
        and int(ev.value) > 0
    )
    pot_scale = float(zone_pots[int(0.85 * (len(zone_pots) - 1))]) if zone_pots else 0.0

    def _eff_shop_price(sh, oidx: int) -> tuple[float, bool]:
        p0 = float(sh.price(oidx, counts_ref))
        cid = int(getattr(sh, "counter_id", -1))
        if cid in esc_cids and cid < len(counts_ref):
            c2 = list(counts_ref)
            c2[cid] = int(c2[cid]) + 2
            p2 = float(sh.price(oidx, tuple(c2)))
            if p2 > p0:
                return 0.5 * (p0 + p2), True
        return p0, (cid in esc_cids)
    hp_rates: dict[str, float] = {"gold": 0.0, "xp": 0.0, "lp": 0.0}
    for sh in local_shops:
        cur = getattr(sh, "currency", "gold")
        for idx, opt in enumerate(sh.options):
            price, is_esc = _eff_shop_price(sh, idx)
            if price > 0 and opt.hp > 0:
                eff_hp = max(float(opt.hp), 0.8 * pot_scale) if is_esc else float(opt.hp)
                hp_rates[cur] = max(hp_rates.get(cur, 0.0), eff_hp / price)
    atk_rates: list[float] = []
    def_rates: list[float] = []
    ward_rates: list[float] = []
    num_keys = len(getattr(tower.initial, "keys", ()))
    base_key_w = max(65.0, 0.45 * pot_scale) if abs_buy_cap == 0 else max(40.0, 0.25 * pot_scale)
    key_weights = [base_key_w * (1.0 if k_i == 0 else (2.0 if k_i == 1 else 5.0)) for k_i in range(num_keys)]
    for sh in local_shops:
        cur = getattr(sh, "currency", "gold")
        h_rate = hp_rates.get(cur, 0.0)
        if h_rate <= 0.0:
            h_rate = 5.0 if cur == "gold" else 10.0
        for idx, opt in enumerate(sh.options):
            price, is_esc = _eff_shop_price(sh, idx)
            if price <= 0:
                continue
            hp_eq = price * h_rate
            if is_esc and pot_scale > 0.0:
                hp_eq = max(hp_eq, 0.8 * pot_scale)
            if opt.attack > 0:
                atk_rates.append(hp_eq / opt.attack)
            if opt.defense > 0:
                def_rates.append(hp_eq / opt.defense)
            if opt.ward > 0:
                ward_rates.append(hp_eq / opt.ward)
            if opt.keys:
                for k_col, k_amt in opt.keys:
                    if k_amt > 0 and 0 <= k_col < num_keys:
                        key_weights[k_col] = min(key_weights[k_col], hp_eq / k_amt)
    if rare_key_mode and num_keys >= 2:
        base_y = max(key_weights[0], 0.55 * pot_scale, 60.0)
        key_weights[0] = base_y
        key_weights[1] = max(key_weights[1], 3.0 * rare_key_boost * base_y)
        if num_keys >= 3:
            key_weights[2] = max(key_weights[2], 8.0 * rare_key_boost * base_y)
    atk_unit = min(atk_rates) if atk_rates else 50.0
    def_unit = min(def_rates) if def_rates else 35.0
    ward_unit = min(ward_rates) if ward_rates else 0.0
    gold_rate = hp_rates.get("gold", 0.0) * (min(gold_mult, 0.25) if abs_buy_cap == 0 else gold_mult)
    xp_rate = hp_rates.get("xp", 0.0) * gold_mult
    use_ward = bool(getattr(analysis, "use_ward", False))
    kw_scaled = [w * key_cost_scale for w in key_weights]
    infl_items: tuple[tuple[int, float, float, int], ...] = tuple(
        (
            cid,
            ratio,
            max(100.0, loc_g * min(atk_unit, def_unit)),
            int(counts_ref[cid]) if cid < len(counts_ref) else 0,
        )
        for cid, (ratio, loc_g) in (inflation_ratios or {}).items()
        if ratio > 1.0
    )
    # Detect inferior lower-tier shops inside ``<= max_floor`` when a strictly higher-yield
    # shop sharing the same escalating ``(counter_id, currency)`` also exists inside ``<= max_floor``.
    all_shops = tuple(getattr(tower, "shops", ()) or ())
    a_svm = getattr(analysis, "shop_vis_mask", None)
    local_tier_best: dict[tuple[int, str], float] = {}
    local_shop_gains: dict[int, tuple[int, str, float]] = {}
    for si_all, sh_all in enumerate(all_shops):
        if a_svm is not None and (si_all >= len(a_svm) or int(a_svm[si_all]) == 0):
            continue
        sh_at = getattr(sh_all, "at", None)
        if sh_at is not None and int(sh_at[0]) > max_floor:
            continue
        cid_s = int(getattr(sh_all, "counter_id", -1))
        if cid_s not in esc_cids:
            continue
        cur_s = str(getattr(sh_all, "currency", "gold"))
        g_s = max(
            (
                float(getattr(opt, "attack", 0))
                + float(getattr(opt, "defense", 0))
                + float(getattr(opt, "ward", 0))
                for opt in (getattr(sh_all, "options", ()) or ())
            ),
            default=0.0,
        )
        if g_s > 0.0:
            local_shop_gains[si_all] = (cid_s, cur_s, g_s)
            if g_s > local_tier_best.get((cid_s, cur_s), 0.0):
                local_tier_best[(cid_s, cur_s)] = g_s
    suboptimal_shop_loss: dict[int, float] = {}
    subopt_cids_set: set[int] = set()
    stat_val_unit = max(atk_mult * atk_unit, def_mult * def_unit)
    for si_all, (cid_s, cur_s, g_s) in local_shop_gains.items():
        best_g = local_tier_best.get((cid_s, cur_s), 0.0)
        if best_g > g_s:
            suboptimal_shop_loss[si_all] = 1.5 * (best_g - g_s) * stat_val_unit
            subopt_cids_set.add(cid_s)
    subopt_base_counts: tuple[tuple[int, int], ...] = tuple(
        (cid_s, int(counts_ref[cid_s]) if cid_s < len(counts_ref) else 0)
        for cid_s in sorted(subopt_cids_set)
    )
    cond_seal_specs: list[tuple[int, int, int, int]] = []
    n_ev_all = len(getattr(tower, "events", ()) or ())
    floor_ev_masks: dict[int, int] = {}
    for ei_fl, ev_fl_obj in enumerate(getattr(tower, "events", ()) or ()):
        fl_k = int(ev_fl_obj.at[0])
        if fl_k <= max_floor + 1:
            floor_ev_masks[fl_k] = floor_ev_masks.get(fl_k, 0) | (1 << ei_fl)
    desc_floor_masks: tuple[tuple[int, int], ...] = tuple(sorted(floor_ev_masks.items(), reverse=True))
    for t_ei, cmuts in (getattr(tower, "conditional_enemy_mutations", None) or {}).items():
        if not (0 <= int(t_ei) < n_ev_all):
            continue
        t_ev = tower.events[t_ei]
        if int(t_ev.at[0]) > max_floor or t_ev.kind != "monster":
            continue
        orig_v = t_ev.value
        orig_def = int(orig_v[2]) if isinstance(orig_v, tuple) and len(orig_v) >= 3 else 0
        for req_m, forbid_m, new_v in cmuts:
            new_def = int(new_v[2]) if isinstance(new_v, tuple) and len(new_v) >= 3 else 0
            if new_def < orig_def or (
                isinstance(new_v, tuple)
                and isinstance(orig_v, tuple)
                and int(new_v[0]) < int(orig_v[0])
            ):
                cond_seal_specs.append((1 << int(t_ei), int(req_m), int(forbid_m), orig_def))

    def _prio(node: Node, spares) -> float:
        s = node.state
        val = float(s.hp)
        eff_def = (min(int(s.defense), int(s.attack) + 18) + 0.45 * max(0, int(s.defense) - int(s.attack) - 18)) if def_mult <= atk_mult * 0.8 else int(s.defense)
        val += atk_mult * atk_unit * int(s.attack) + def_mult * def_unit * eff_def
        if use_ward and ward_unit > 0.0:
            val += 0.5 * ward_unit * int(s.ward)
        if gold_rate > 0.0:
            val += gold_rate * int(getattr(s, "gold", 0))
        if xp_rate > 0.0:
            val += xp_rate * int(getattr(s, "xp", 0))
        if key_cost_scale > 0.0 and s.keys:
            for k_i, k_cnt in enumerate(s.keys):
                if k_i < len(kw_scaled):
                    val += kw_scaled[k_i] * int(k_cnt)
        if floor_w:
            eff_fl = int(s.at[0])
            dm_fl = int(s.done)
            for fl_v, fl_m in desc_floor_masks:
                if fl_v <= eff_fl:
                    break
                if dm_fl & fl_m:
                    eff_fl = fl_v
                    break
            val += floor_w * min(eff_fl, max_floor + 1)
        if tool_w:
            t_cnt = (
                sum(int(x) for x in (getattr(s, "tools", ()) or ()))
                + int(getattr(s, "bombs", 0))
                + int(getattr(s, "wands", 0))
            )
            val += tool_w * t_cnt
        if hp_mult_slots:
            s_tl = getattr(s, "tools", ()) or ()
            for ti_m, mr_m in hp_mult_slots:
                if ti_m < len(s_tl) and int(s_tl[ti_m]) > 0:
                    val += int(s_tl[ti_m]) * (1.05 * float(s.hp) * mr_m)
        if crucial_mask and crucial_w:
            val += crucial_w * (int(s.done) & crucial_mask).bit_count()
        if cond_seal_specs:
            done_m = int(s.done)
            for t_bit, req_m, forbid_m, orig_def in cond_seal_specs:
                if not (done_m & t_bit):
                    if forbid_m and (done_m & forbid_m) and int(s.attack) <= orig_def:
                        val -= 250000.0 * (done_m & forbid_m).bit_count()
                    elif req_m and (done_m & req_m):
                        val += 0.5 * stat_val_unit * (done_m & req_m).bit_count()
        if infl_items and (inflation_penalty_w > 0.0 or soft_buy_cap is not None or abs_buy_cap is not None):
            sc = getattr(s, "shop_counts", ()) or ()
            for cid, ratio, ref_unit, base_k in infl_items:
                if cid < len(sc):
                    k = int(sc[cid])
                    dk = max(0, k - base_k)
                    if dk > 0:
                        if inflation_penalty_w > 0.0:
                            # Mild linear cost for initial essential buys in this zone,
                            # quadratic brake on cumulative counter k > 3 so multi-stage
                            # dribbling never blows up the shared escalating counter.
                            quad_excess = max(0, k - 3)
                            val -= (
                                inflation_penalty_w
                                * (ratio - 1.0)
                                * ref_unit
                                * (0.15 * dk + 0.55 * quad_excess * quad_excess)
                            )
                        if soft_buy_cap is not None and dk > soft_buy_cap:
                            val -= 50000.0 * (dk - soft_buy_cap)
                    if abs_buy_cap is not None and k > abs_buy_cap:
                        val -= 50000.0 * (k - abs_buy_cap)
        if suboptimal_shop_loss:
            sc = getattr(s, "shop_counts", ()) or ()
            if any(cid_s < len(sc) and int(sc[cid_s]) > b_k for cid_s, b_k in subopt_base_counts):
                cur_n = node
                steps_left = 64
                while cur_n is not None and cur_n.parent is not None and steps_left > 0:
                    steps_left -= 1
                    c_sc = getattr(cur_n.state, "shop_counts", ()) or ()
                    if not any(cid_s < len(c_sc) and int(c_sc[cid_s]) > b_k for cid_s, b_k in subopt_base_counts):
                        break
                    ev_n = cur_n.event
                    if isinstance(ev_n, tuple) and len(ev_n) >= 2 and ev_n[0] == "shop":
                        loss_n = suboptimal_shop_loss.get(int(ev_n[1]), 0.0)
                        if loss_n > 0.0:
                            val -= loss_n
                    cur_n = cur_n.parent
        return val
    if not cond_seal_specs and not suboptimal_shop_loss:
        base_masks = ((crucial_w, 0, 0, False, crucial_mask),) if (crucial_mask and crucial_w) else ()
        _base_cfg = (
            atk_mult * atk_unit, def_mult * def_unit,
            (0.5 * ward_unit) if (use_ward and ward_unit > 0.0) else 0.0,
            gold_rate, xp_rate, bool(def_mult <= atk_mult * 0.8),
            floor_w, max_floor + 1, tool_w, inflation_penalty_w, soft_buy_cap, abs_buy_cap,
            tuple(kw_scaled) if key_cost_scale > 0.0 else (),
            hp_mult_slots, infl_items, desc_floor_masks, base_masks,
        )
        _prio._stage_heur_base = _base_cfg  # type: ignore[attr-defined]
        _prio._rust_heur_spec = _pack_stage_heur_spec(_base_cfg)  # type: ignore[attr-defined]
    return _prio

def _shop_strictly_dominates(sh_b: Any, sh_a: Any) -> bool:
    """True iff sh_b strictly Pareto-dominates sh_a across pricing and every option dimension."""
    if getattr(sh_a, "remote", False):
        rf_a, rf_b = getattr(sh_a, "remote_floors", None), getattr(sh_b, "remote_floors", None)
        if (not getattr(sh_b, "remote", False)) or (rf_b is not None and (rf_a is None or not rf_a.issubset(rf_b))):
            return False
    opts_a, opts_b = getattr(sh_a, "options", ()) or (), getattr(sh_b, "options", ()) or ()
    if not opts_a or not opts_b:
        return False
    pa, pb = getattr(sh_a, "pricing", ()), getattr(sh_b, "pricing", ())
    p_le = bool(pa and pb and pb[0] == pa[0] and len(pb) == len(pa) and all(pb[i] <= pa[i] for i in range(1, len(pa))))
    p_lt = p_le and any(pb[i] < pa[i] for i in range(1, len(pa)))
    any_strict = False
    for oa in opts_a:
        ka, matched = dict(getattr(oa, "keys", ()) or ()), False
        for ob in opts_b:
            if oa.cost is not None or ob.cost is not None:
                if oa.cost is None or ob.cost is None or ob.cost > oa.cost:
                    continue
                c_lt = ob.cost < oa.cost
            elif not p_le:
                continue
            else:
                c_lt = p_lt
            if ob.hp < oa.hp or ob.hp_step < oa.hp_step or ob.attack < oa.attack or ob.defense < oa.defense or ob.ward < oa.ward:
                continue
            kb = dict(getattr(ob, "keys", ()) or ())
            if any(kb.get(c, 0) < q for c, q in ka.items()):
                continue
            matched = True
            if (c_lt or ob.hp > oa.hp or ob.hp_step > oa.hp_step or ob.attack > oa.attack
                    or ob.defense > oa.defense or ob.ward > oa.ward or any(kb.get(c, 0) > ka.get(c, 0) for c in kb)):
                any_strict = True
            break
        if not matched:
            return False
    return any_strict

def _mask_dominated_shops(tower: StaticTowerIR, analysis: TowerAnalysis, vis_inter: int | None) -> TowerAnalysis:
    """Shallow-copy analysis with strictly Pareto-dominated escalating shops masked (clearing Rust cache)."""
    esc_cids, a_svm = set(_escalating_counter_ids(tower)), getattr(analysis, "shop_vis_mask", None)
    if not esc_cids or not analysis.shops or not a_svm:
        return analysis
    avail = [
        (si, int(getattr(sh, "counter_id", -1)), str(getattr(sh, "currency", "gold")), sh)
        for si, sh in enumerate(analysis.shops)
        if int(getattr(sh, "counter_id", -1)) in esc_cids and (vis_inter is None or (si < len(a_svm) and bool(vis_inter & a_svm[si])))
    ]
    dominated = [
        si for si, sh_a in enumerate(analysis.shops)
        if int(getattr(sh_a, "counter_id", -1)) in esc_cids and any(
            si_b != si and cid_b == int(getattr(sh_a, "counter_id", -1)) and cur_b == str(getattr(sh_a, "currency", "gold"))
            and (vis_inter is not None or getattr(sh_b, "unlock_at", None) in (None, getattr(sh_a, "unlock_at", None)))
            and _shop_strictly_dominates(sh_b, sh_a)
            for si_b, cid_b, cur_b, sh_b in avail
        )
    ]
    if not dominated:
        return analysis
    out = copy.copy(analysis)
    out._rust_bridge = None
    out._rust_int_bounds_ok = None
    vm = list(a_svm)
    for si in dominated:
        if si < len(vm):
            vm[si] = 0
    out.shop_vis_mask = tuple(vm)
    return out


def _make_stage_profiles(
    tower: StaticTowerIR,
    analysis: TowerAnalysis,
    stage: StageMilestone,
    *,
    base_shop_counts: tuple[int, ...] | None = None,
    def_over: bool = False,
) -> list[tuple[str, Callable, bool, int]]:
    """Build diverse (name, priority_fn, allow_hp_buys, diversity_mode) profiles for a stage."""
    use_tools = bool(getattr(tower, "spatial_tool_defs", None) or getattr(tower, "uses_bomb_state", False))
    mf = stage.max_floor
    inflation_ratios = {} if stage.is_final else _analyze_shared_counter_inflation(tower, mf)
    crucial_mask = _crucial_item_event_mask(tower) | _structural_prereq_event_mask(tower, mf)
    crucial_w = 1500.0 if crucial_mask else 0.0
    # Non-final stages disable HP shop buys by default to avoid wasting escalating shop counters.
    allow_hp_default = bool(stage.is_final)
    if inflation_ratios and not stage.is_final:
        max_ratio = max(r for r, _ in inflation_ratios.values())
        # Per-zone frugal cap when a much higher-yield shop exists on upper floors.
        frugal_cap = 3 if max_ratio >= 3.5 else (6 if max_ratio >= 2.0 else None)
        early_abs_cap = 3 if max_ratio >= 3.5 else (6 if max_ratio >= 2.0 else None)
        profiles: list[tuple[str, Callable, bool, int]] = []
        profiles.extend([
            ("local_frugal_strict", _stage_local_shop_priority(
                tower, analysis, mf, atk_mult=1.9 if max_ratio >= 3.0 else 2.1, def_mult=2.0 if max_ratio >= 3.0 else 2.5,
                key_cost_scale=0.55, gold_mult=1.0,
                floor_w=0.0 if max_ratio >= 3.0 else 45.0, tool_w=45.0 if use_tools else 0.0,
                inflation_ratios=inflation_ratios, inflation_penalty_w=0.14 if max_ratio >= 3.0 else 0.08,
                crucial_mask=crucial_mask, crucial_w=crucial_w, soft_buy_cap=frugal_cap,
                abs_buy_cap=early_abs_cap, base_shop_counts=base_shop_counts,
            ), False, 0),
            ("local_frugal_key_saver", _stage_local_shop_priority(
                tower, analysis, mf, atk_mult=2.0 if max_ratio >= 3.0 else 2.2, def_mult=1.9 if max_ratio >= 3.0 else 2.2,
                key_cost_scale=0.75, gold_mult=1.0, floor_w=0.0 if max_ratio >= 3.0 else 45.0,
                tool_w=55.0 if use_tools else 0.0, inflation_ratios=inflation_ratios,
                inflation_penalty_w=0.08 if max_ratio >= 3.0 else 0.06, crucial_mask=crucial_mask, crucial_w=crucial_w,
                abs_buy_cap=early_abs_cap if max_ratio >= 3.5 else None, base_shop_counts=base_shop_counts,
                rare_key_mode=True, rare_key_boost=2.2 if max_ratio < 3.0 else 1.0,
            ), False, 0),
            ("local_frugal_atk", _stage_local_shop_priority(
                tower, analysis, mf, atk_mult=3.2 if def_over else (2.6 if max_ratio >= 3.0 else 2.7), def_mult=1.2 if def_over else (1.4 if max_ratio >= 3.0 else 2.1),
                key_cost_scale=0.45 if max_ratio >= 3.0 else 0.55, gold_mult=0.95, floor_w=25.0,
                tool_w=40.0 if use_tools else 0.0, inflation_ratios=inflation_ratios,
                inflation_penalty_w=0.05 if max_ratio >= 3.0 else 0.03, crucial_mask=crucial_mask, crucial_w=crucial_w,
                base_shop_counts=base_shop_counts, rare_key_mode=(max_ratio < 3.0),
            ), False, 0),
            ("local_frugal_climb", _stage_local_shop_priority(
                tower, analysis, mf, atk_mult=2.0 if max_ratio >= 3.0 else 2.2, def_mult=1.9 if max_ratio >= 3.0 else 2.1,
                key_cost_scale=0.60, gold_mult=0.9, floor_w=120.0,
                tool_w=25.0 if use_tools else 0.0, inflation_ratios=inflation_ratios,
                inflation_penalty_w=0.05 if max_ratio >= 3.0 else 0.04, crucial_mask=crucial_mask, crucial_w=crucial_w,
                soft_buy_cap=frugal_cap if max_ratio >= 3.0 else None, abs_buy_cap=early_abs_cap if max_ratio >= 3.0 else None,
                base_shop_counts=base_shop_counts, rare_key_mode=True,
            ), False, 0),
            ("local_frugal_rescue", _stage_local_shop_priority(
                tower, analysis, mf, atk_mult=1.8, def_mult=1.8, key_cost_scale=0.45, gold_mult=1.0,
                floor_w=60.0, tool_w=25.0 if use_tools else 0.0, inflation_ratios=inflation_ratios,
                inflation_penalty_w=0.04, crucial_mask=crucial_mask, crucial_w=crucial_w,
                abs_buy_cap=early_abs_cap, base_shop_counts=base_shop_counts,
            ), True, 0),
        ])
        return profiles
    profiles = [
        ("local_hp_bal", _stage_local_shop_priority(
            tower, analysis, mf, atk_mult=1.7, def_mult=1.6, key_cost_scale=0.5, gold_mult=1.0,
            floor_w=0.0, tool_w=0.0, crucial_mask=crucial_mask, crucial_w=crucial_w, base_shop_counts=base_shop_counts,
        ), allow_hp_default, 0),
        ("local_def_heavy", _stage_local_shop_priority(
            tower, analysis, mf, atk_mult=1.4, def_mult=2.2, key_cost_scale=0.5, gold_mult=1.0,
            floor_w=10.0, tool_w=30.0 if use_tools else 0.0, crucial_mask=crucial_mask, crucial_w=crucial_w, base_shop_counts=base_shop_counts,
        ), allow_hp_default, 0),
        ("local_atk_focus", _stage_local_shop_priority(
            tower, analysis, mf, atk_mult=2.6, def_mult=1.0, key_cost_scale=0.35, gold_mult=0.95,
            floor_w=15.0, tool_w=30.0 if use_tools else 0.0, crucial_mask=crucial_mask, crucial_w=crucial_w, base_shop_counts=base_shop_counts,
        ), allow_hp_default, 0),
    ]
    if use_tools:
        profiles.append(("local_tool_saver", _stage_local_shop_priority(
            tower, analysis, mf, atk_mult=1.7, def_mult=1.6, key_cost_scale=0.6, gold_mult=1.0,
            floor_w=12.0, tool_w=180.0, crucial_mask=crucial_mask, crucial_w=crucial_w, base_shop_counts=base_shop_counts,
        ), allow_hp_default, 0))
    profiles.append(("local_fast_climb", _stage_local_shop_priority(
        tower, analysis, mf, atk_mult=1.7, def_mult=1.6, key_cost_scale=0.4, gold_mult=0.9,
        floor_w=60.0, tool_w=20.0 if use_tools else 0.0, crucial_mask=crucial_mask, crucial_w=crucial_w * 0.7, base_shop_counts=base_shop_counts,
    ), True, 0))
    return profiles

def _node_max_floor(node: Node) -> int:
    """Return the highest floor visited along a node's state position."""
    return int(node.state.at[0])

def _scope_stage_view(
    tower: StaticTowerIR,
    analysis: TowerAnalysis,
    stage: StageMilestone,
    *,
    seeds: Sequence[Node] = (),
) -> tuple[StaticTowerIR, TowerAnalysis]:
    """Build lightweight shallow stage-scoped views of ``tower`` and ``analysis``.

    Prevents upper-floor mechanics (e.g. endgame HP-punish monsters or upper-floor
    pincer/zone hazards not present on ``floors <= stage.max_floor``) from forcing
    deferred potion collection or hazard-reach overhead on early stages. Never
    mutates ``tower`` or ``analysis`` in place and preserves ``analysis.shops``
    indexing so ``state.shop_counts`` stays 100% aligned.
    """
    mask = stage.allowed_event_mask
    if stage.is_final or mask is None:
        return tower, analysis
    t_st = tower
    a_st = analysis
    hp_punish_in_stage = bool(getattr(analysis, "hp_punish_mask", 0) & mask)
    if not hp_punish_in_stage and getattr(analysis, "has_hp_punish", False):
        # Also verify no self-destruct monster exists inside the stage mask.
        has_sd_in_stage = False
        for idx, ev in enumerate(tower.events):
            if (mask & (1 << idx)) and ev.kind == "monster":
                if len(ev.value) > 9 and bool(ev.value[9]) and len(ev.value[9]) >= 9 and bool(ev.value[9][8]):
                    has_sd_in_stage = True
                    break
        if not has_sd_in_stage:
            a_st = copy.copy(analysis)
            a_st.has_hp_punish = False
            a_st.hp_punish_mask = 0
            a_st.bank_hp_mask = 0
            a_st._collect_skip_mask = analysis._collect_skip_mask & ~(analysis.hp_mask & mask)
    if getattr(tower, "has_any_hazards", False):
        pincer_m = getattr(tower, "pincer_source_mask", 0)
        snipe_m = getattr(tower, "snipe_mask", 0)
        has_pincer_hz = bool(pincer_m & mask)
        has_snipe_hz = bool(snipe_m & mask)
        hz_ev_mask = getattr(tower, "zone_source_mask", 0) | pincer_m | snipe_m
        has_ev_hz = bool(hz_ev_mask & mask)
        has_cell_hz = any(int(pos[0]) <= stage.max_floor for pos in (getattr(tower, "cell_hazards", None) or ()))
        if (not has_pincer_hz and getattr(tower, "uses_pincer_state", False)) or (
            not has_snipe_hz and getattr(tower, "uses_snipe_state", False)
        ):
            if t_st is tower:
                t_st = copy.copy(tower)
            if not has_pincer_hz:
                t_st.uses_pincer_state = False
            if not has_snipe_hz:
                t_st.uses_snipe_state = False
            t_st.uses_dynamic_walk = bool(
                t_st.uses_pincer_state or t_st.uses_snipe_state or t_st.uses_temp_cell_locks
            )
        if not has_ev_hz and not has_cell_hz:
            if t_st is tower:
                t_st = copy.copy(tower)
            t_st.has_any_hazards = False
            t_st.cell_hazards = {}
            t_st.zone_source_mask = 0
        if t_st is not tower:
            if a_st is analysis:
                a_st = copy.copy(analysis)
            a_st.tower = t_st
            a_st._init_reach_cache = {}
            a_st._zhr_cache = {}
    # Keep the maximal prefix of analysis.shops reachable on floors <= stage.max_floor
    # for fast stage-local expansion (2x+ speedup), while cross-zone shared-counter
    # inflation analysis always inspects the full ``tower.shops`` directly (never blind
    # to higher-ratio upper-floor shops sharing the same ``counter_id``).
    orig_shops = tuple(getattr(analysis, "shops", ()) or ())
    if orig_shops:
        prefix_len = 0
        for sh in orig_shops:
            if getattr(sh, "at", None) is None or int(sh.at[0]) <= stage.max_floor:
                prefix_len += 1
            else:
                break
        if prefix_len < len(orig_shops):
            if a_st is analysis:
                a_st = copy.copy(analysis)
            a_st.shops = orig_shops[:prefix_len]
            a_st.has_shops = bool(a_st.shops)
        # Mask escalating shops strictly Pareto-dominated by a shop reachable from all seeds.
        seed_vis_inter: int | None = None
        for nd in (seeds or ()):
            vis_s, _, _ = analysis.init_reach(nd.state.done, nd.state.at)
            seed_vis_inter = vis_s if seed_vis_inter is None else (seed_vis_inter & vis_s)
        a_st = _mask_dominated_shops(tower, a_st, seed_vis_inter)
    if getattr(t_st, "uses_s2_spatial", False):
        seed_done_all = ((1 << len(t_st.events)) - 1) if seeds else int(t_st.initial.done)
        for nd in seeds:
            seed_done_all &= int(nd.state.done)
        active_m = int(mask) & ~seed_done_all
        has_sd_active = any(
            ((active_m >> i) & 1) and ev.kind == "monster"
            and len(ev.value) > 9 and bool(ev.value[9]) and len(ev.value[9]) >= 9 and bool(ev.value[9][8])
            for i, ev in enumerate(t_st.events)
        )
        has_bm_stage = any(
            int(u[0]) <= stage.max_floor or int(v[0]) <= stage.max_floor
            for u, v in (getattr(t_st, "blocked_moves", None) or ())
        )
        has_bombs_active = (
            (any(int(getattr(nd.state, "bombs", 0)) > 0 for nd in seeds) if seeds else int(getattr(t_st.initial, "bombs", 0)) > 0)
            or any(((active_m >> i) & 1) and t_st.events[i].kind == "bomb" for i in range(len(t_st.events)))
        )
        has_cmut_active = any(((active_m >> int(k)) & 1) for k in (getattr(t_st, "conditional_enemy_mutations", None) or {}))
        sp_slots = getattr(t_st, "spatial_tool_by_slot", None) or {}
        non_brk_slots = {int(sl) for sl, spec in sp_slots.items() if not hasattr(spec, "target_filter")}
        has_non_brk_sp = False
        if non_brk_slots:
            if seeds:
                has_non_brk_sp = any(sl < len(getattr(nd.state, "tools", ()) or ()) and int(nd.state.tools[sl]) > 0 for nd in seeds for sl in non_brk_slots)
            else:
                init_tl = getattr(t_st.initial, "tools", ()) or ()
                has_non_brk_sp = any(sl < len(init_tl) and int(init_tl[sl]) > 0 for sl in non_brk_slots)
            if not has_non_brk_sp:
                tr_td = getattr(t_st, "trade_tool_deltas", None) or {}
                for ei_t, ev_t in enumerate(t_st.events):
                    if not ((active_m >> ei_t) & 1):
                        continue
                    if ev_t.kind == "tool" and isinstance(ev_t.value, tuple) and len(ev_t.value) >= 2 and int(ev_t.value[0]) in non_brk_slots and int(ev_t.value[1]) > 0:
                        has_non_brk_sp = True
                        break
                    td_e = tr_td.get(ev_t.at) or tr_td.get(ei_t)
                    if td_e and any(int(ti) in non_brk_slots and int(dq) > 0 for ti, dq in td_e):
                        has_non_brk_sp = True
                        break
        has_usable_brk = bool(int(getattr(t_st, "breakable_mask", 0) or 0) & active_m) and _stage_has_break_tool(t_st, mask, seeds)
        tools_deferred_ok = not getattr(t_st, "uses_tool_state", False) or (
            not stage.is_final and all(len(td) >= 4 and int(td[2]) > 0 for td in (getattr(t_st, "tool_defs", None) or ()))
        )
        if (
            not getattr(a_st, "has_hp_punish", False) and not has_sd_active
            and not getattr(t_st, "has_any_hazards", False) and not getattr(t_st, "cell_hazards", None)
            and not getattr(t_st, "uses_pincer_state", False) and not getattr(t_st, "uses_snipe_state", False)
            and not getattr(t_st, "uses_wand_state", False) and not getattr(t_st, "uses_hatred_state", False)
            and not has_bm_stage and not has_bombs_active
            and not bool(int(getattr(t_st, "battle_choice_mask", 0) or 0) & active_m)
            and not has_cmut_active and not has_non_brk_sp and not has_usable_brk and tools_deferred_ok
        ):
            if t_st is tower:
                t_st = copy.copy(tower)
            if a_st is analysis:
                a_st = copy.copy(analysis)
            t_st.uses_s2_spatial = False
            a_st.tower = t_st
            a_st.uses_s2_spatial = False
            a_st.has_self_destruct = False
            a_st._collect_skip_mask = (
                int(getattr(a_st, "_collect_skip_mask", 0))
                | int(getattr(a_st, "dest_event_mask", 0))
                | int(getattr(t_st, "breakable_mask", 0) or 0)
                | int(getattr(t_st, "temp_lock_trigger_mask", 0) or 0)
                | int(getattr(t_st, "stat_reset_or_pct_mask", 0) or 0)
                | int(getattr(t_st, "forbid_source_mask", 0) or 0)
            )
    if a_st is not analysis:
        a_st._rust_bridge = None
        a_st._rust_int_bounds_ok = None
    return t_st, a_st

def _stage_has_break_tool(
    tower: StaticTowerIR,
    stage_mask: int | None,
    seeds: Sequence[Node],
) -> bool:
    """Return True if any BreakSpec tool is held in ``seeds`` or obtainable in ``stage_mask``."""
    sp_by_slot = getattr(tower, "spatial_tool_by_slot", None)
    if sp_by_slot:
        break_specs = {int(slot): spec for slot, spec in sp_by_slot.items() if hasattr(spec, "target_filter")}
    else:
        offset = int(getattr(tower, "spatial_slot_offset", len(getattr(tower, "tool_defs", ()) or ())))
        tool_defs = getattr(tower, "spatial_tool_defs", None) or ()
        break_specs = {offset + ti: spec for ti, spec in enumerate(tool_defs) if hasattr(spec, "target_filter")}
    if not break_specs:
        return False
    break_set = set(break_specs.keys())
    done_all = (1 << len(tower.events)) - 1 if seeds else 0
    for node in seeds:
        done_all &= int(node.state.done)
        tools = getattr(node.state, "tools", ()) or ()
        for slot in break_set:
            if slot < len(tools) and int(tools[slot]) > 0:
                return True
    trade_td = getattr(tower, "trade_tool_deltas", None) or {}
    for ev_idx, ev in enumerate(tower.events):
        if stage_mask is not None and not (stage_mask & (1 << ev_idx)):
            continue
        if (done_all >> ev_idx) & 1:
            continue
        if ev.kind == "tool" and isinstance(ev.value, tuple) and len(ev.value) >= 2:
            if int(ev.value[0]) in break_set and int(ev.value[1]) > 0:
                return True
        td = trade_td.get(ev.at) or trade_td.get(ev_idx)
        if td:
            for ti, delta in td:
                if int(ti) in break_set and int(delta) > 0:
                    return True
    for shop in getattr(tower, "shops", ()) or ():
        for opt in getattr(shop, "options", ()) or ():
            for ti, delta in getattr(opt, "tool_deltas", ()) or ():
                if int(ti) in break_set and int(delta) > 0:
                    return True
    return False

class _EscapeProxyState:
    __slots__ = ("done", "tools", "at", "keys", "gold")

    def __init__(self, done: int, tools: tuple[int, ...], at=None, keys: tuple[int, ...] = (), gold: int = 0) -> None:
        self.done, self.tools, self.at, self.keys, self.gold = done, tools, at, keys, gold

def _make_topological_escape_checker(
    stage_tower: StaticTowerIR,
    stage_analysis: TowerAnalysis,
    escape_target_comp: int | None,
    avail_mask: int | None = None,
    safe_seeds: Sequence[Node] = (),
) -> Callable | None:
    """Build a cached monotone topological escape validator toward ``escape_target_comp``.

    Rejects states trapped inside one-way rooms or key/switch-locked chambers where
    even relaxing every reachable 0-key battle/item/trade, spending available keys
    via wave-budgeted door opening, and using all held or reachable spatial break/flight
    tools under current ``temp_cell_locks``, ``blocked_moves``, ``event_dests``, and
    ``cell_prereqs`` still cannot reconnect to ``escape_target_comp``.
    """
    if not escape_target_comp:
        return None
    if not (
        getattr(stage_tower, "uses_temp_cell_locks", False)
        or getattr(stage_tower, "event_dests", None)
        or getattr(stage_tower, "blocked_moves", None)
    ):
        return None
    eff_avail = int(avail_mask if avail_mask is not None else stage_analysis.all_events_mask)
    parts = stage_analysis._parts
    sp_map = getattr(stage_tower, "spatial_tool_by_slot", None) or {}
    brk_by_filter = getattr(stage_tower, "breakable_by_filter", None) or {}
    brk_floor_filter = getattr(stage_tower, "breakable_by_floor_filter", None) or {}
    all_brk = int(getattr(stage_tower, "breakable_mask", 0) or 0)
    ev_prereqs = getattr(stage_tower, "event_prereqs", None) or {}
    ev_forbids = getattr(stage_tower, "event_forbid_prereqs", None) or {}
    ev_dests = getattr(stage_tower, "event_dests", None) or {}
    trade_td = getattr(stage_tower, "trade_tool_deltas", None) or {}
    num_keys = len(getattr(stage_tower.initial, "keys", ()) or ())
    tool_grants: dict[int, tuple[tuple[int, int], ...]] = {}
    key_grants: dict[int, tuple[tuple[int, int], ...]] = {}
    gold_grants: dict[int, tuple[int, bool]] = {}
    trade_gold_cost: dict[int, int] = {}
    coin_mask = 0
    door_mask_all = 0
    doors_by_color: dict[int, int] = {}
    doors_by_floor_color: dict[tuple[int, int], int] = {}
    for ei, ev in enumerate(stage_tower.events):
        if ev.kind == "door":
            if isinstance(ev.value, int) and ev.value >= 0:
                c = int(ev.value)
                bit = 1 << ei
                door_mask_all |= bit
                doors_by_color[c] = doors_by_color.get(c, 0) | bit
                fl_c = (int(ev.at[0]), c)
                doors_by_floor_color[fl_c] = doors_by_floor_color.get(fl_c, 0) | bit
        elif ev.kind == "item" and ev.value == "coin":
            coin_mask |= 1 << ei
        elif ev.kind == "gold" and isinstance(ev.value, (int, float)) and int(ev.value) > 0:
            gold_grants[ei] = (int(ev.value), False)
        elif ev.kind == "monster" and isinstance(ev.value, tuple) and len(ev.value) >= 9 and int(ev.value[8]) > 0:
            gold_grants[ei] = (int(ev.value[8]), True)
        elif ev.kind == "key":
            if isinstance(ev.value, int) and ev.value >= 0:
                key_grants[ei] = ((int(ev.value), 1),)
            elif isinstance(ev.value, tuple):
                pairs = ((int(ev.value[0]), int(ev.value[1])),) if (len(ev.value) == 2 and isinstance(ev.value[0], int)) else tuple((int(k), int(q)) for k, q in ev.value if int(q) > 0)
                if pairs:
                    key_grants[ei] = pairs
        elif ev.kind == "tool" and isinstance(ev.value, tuple) and len(ev.value) >= 2 and int(ev.value[1]) > 0:
            tool_grants[ei] = ((int(ev.value[0]), int(ev.value[1])),)
        elif ev.kind == "trade":
            if isinstance(ev.value, tuple) and len(ev.value) >= 2 and ev.value[0] == "gold":
                c_val = int(ev.value[1])
                if c_val > 0:
                    trade_gold_cost[ei] = c_val
                elif c_val < 0:
                    gold_grants[ei] = (-c_val, False)
            if isinstance(ev.value, tuple) and len(ev.value) >= 7 and ev.value[6]:
                kp = tuple((int(k), int(q)) for k, q in ev.value[6] if int(q) > 0)
                if kp:
                    key_grants[ei] = kp
            td = trade_td.get(ev.at) or (ev.value[7] if isinstance(ev.value, tuple) and len(ev.value) > 7 else ())
            if td:
                grants = tuple((int(s), int(q)) for s, q in td if int(q) > 0)
                if grants:
                    tool_grants[ei] = grants
    shop_key_colors: list[tuple[int, int, tuple[int, ...]]] = []
    shop_vis_list = getattr(stage_analysis, "shop_vis_mask", ()) or ()
    shop_unlock_map = getattr(stage_tower, "shop_unlock_mask", None) or {}
    for s_idx, sh in enumerate(getattr(stage_analysis, "shops", ()) or ()):
        k_cols = tuple(
            sorted({
                int(kc)
                for opt in (getattr(sh, "options", ()) or ())
                for kc, kq in (getattr(opt, "keys", ()) or ())
                if int(kq) > 0 and 0 <= int(kc) < num_keys
            })
        )
        if k_cols:
            s_vm = int(shop_vis_list[s_idx]) if s_idx < len(shop_vis_list) else 0
            s_req = int(shop_unlock_map.get(s_idx, 0))
            shop_key_colors.append((s_vm, s_req, k_cols))
    perm_lock_triggers = 0
    releasable_lock_triggers = 0
    rel_req_by_trig: dict[int, int] = {}
    for _lpos, rules in (getattr(stage_tower, "temp_lock_rules_at", None) or {}).items():
        for t_bit, r_bit in rules:
            tb_i, rb_i = int(t_bit), int(r_bit)
            if rb_i == 0:
                perm_lock_triggers |= tb_i
            else:
                if (rb_i & (rb_i - 1)) == 0:
                    r_ei = rb_i.bit_length() - 1
                    if 0 <= r_ei < len(stage_tower.events) and stage_tower.events[r_ei].at == _lpos:
                        continue
                releasable_lock_triggers |= tb_i
                tm = tb_i
                while tm:
                    lb = tm & -tm
                    tm ^= lb
                    ti = lb.bit_length() - 1
                    rel_req_by_trig[ti] = rel_req_by_trig.get(ti, 0) | rb_i
    fly_slots = tuple(int(sl) for sl, spec in sp_map.items() if hasattr(spec, "mode"))
    jump_slots = tuple(int(sl) for sl, spec in sp_map.items() if hasattr(spec, "distance"))
    open_door_slots = tuple(
        (int(sl), int(spec.door_color))
        for sl, spec in sp_map.items()
        if hasattr(spec, "door_color")
    )
    break_slots = tuple(
        (int(sl), spec.target_filter, getattr(spec, "scope", "ADJ_4"), bool(getattr(spec, "reusable", False)),)
        for sl, spec in sp_map.items()
        if hasattr(spec, "target_filter")
    )
    max_slot = max((int(sl) for sl in sp_map), default=-1) + 1
    trunk_or_portal_comp = int(escape_target_comp)
    init_g = parts.get(stage_tower.initial.at, -1)
    init_comp = (1 << init_g) if init_g >= 0 else 0
    if init_comp:
        trunk_or_portal_comp |= init_comp
    for p_src, p_dst in (getattr(stage_tower, "portals", None) or {}).items():
        if int(p_src[0]) != int(p_dst[0]):
            gs = parts.get(p_src, -1)
            if gs >= 0:
                trunk_or_portal_comp |= 1 << gs
            for nb_p, _ in stage_tower.neighbors.get(p_src, ()):
                gnb = parts.get(nb_p, -1)
                if gnb >= 0 and nb_p not in getattr(stage_tower, "cell_prereqs", {}):
                    trunk_or_portal_comp |= 1 << gnb
    # Enforce round-trip connectivity back to tower.initial.at whenever the tower topology
    # supports returning from escape_target_comp to initial.at (preventing self-inflicted
    # one-way jumps that sever lower-zone shops, relics, or backtracking gates).
    require_init_return = False
    if init_comp:
        t_lsb = int(escape_target_comp) & -int(escape_target_comp)
        t_gid = t_lsb.bit_length() - 1
        t_cells = (stage_tower.groups[t_gid] if 0 <= t_gid < len(stage_tower.groups) else ())
        all_m_chk = int(stage_analysis.all_events_mask)
        if t_cells and bool(stage_analysis.init_reach(all_m_chk, t_cells[0])[0] & init_comp):
            if (not safe_seeds) or any(
                bool(stage_analysis.init_reach(all_m_chk, nd.state.at)[0] & init_comp)
                for nd in safe_seeds
            ):
                require_init_return = True

    def _goal_met(vis_m: int) -> bool:
        return bool(vis_m & escape_target_comp) and (not require_init_return or bool(vis_m & init_comp))
    cache: OrderedDict[tuple[int, int, tuple[int, ...], tuple[int, ...], int], bool] = OrderedDict()

    def _can_escape(state) -> bool:
        d0 = int(state.done)
        at0 = state.at
        v0, _, _ = stage_analysis.init_reach(d0, at0)
        if _goal_met(v0):
            return True
        g0 = parts.get(at0, -1)
        t0 = tuple(int(x) for x in (getattr(state, "tools", ()) or ()))
        k0 = tuple(int(x) for x in (getattr(state, "keys", ()) or ()))
        gold0 = int(getattr(state, "gold", 0) or 0)
        ckey = (g0, d0, k0, t0, gold0 if trade_gold_cost else 0)
        cached = cache.get(ckey)
        if cached is not None:
            cache.move_to_end(ckey)
            return cached
        cur_done = d0
        cur_gold = gold0
        has_coin = bool(cur_done & coin_mask)
        cur_keys = list(k0)
        if len(cur_keys) < num_keys:
            cur_keys.extend([0] * (num_keys - len(cur_keys)))
        cur_tools = list(t0)
        if len(cur_tools) < max_slot:
            cur_tools.extend([0] * (max_slot - len(cur_tools)))
        starts = [at0]
        seen_start_grps = {g0}
        total_vis = v0
        escaped = False
        checked_fly_vis_by_sl: dict[int, int] = {}
        checked_jmp_vis_by_sl: dict[int, int] = {}
        while True:
            # Phase 1: 0-key fixed-point closure (battles, pickups, talks, held break/flight tools).
            while True:
                vis = 0
                rc = 0
                for st_p in starts:
                    v_i, rc_i, _ = stage_analysis.init_reach(cur_done, st_p)
                    vis |= v_i
                    rc |= rc_i
                total_vis |= vis
                if _goal_met(total_vis):
                    escaped = True
                    break
                for s_vm, s_req, k_cols in shop_key_colors:
                    if (s_vm == 0 or (total_vis & s_vm)) and (cur_done & s_req) == s_req:
                        for kc in k_cols:
                            if cur_keys[kc] < 999999:
                                cur_keys[kc] = 999999
                floor_all_add = 0
                for od_slot, od_col in open_door_slots:
                    if od_slot < len(cur_tools) and cur_tools[od_slot] > 0:
                        vm = vis
                        seen_fl_d: set[int] = set()
                        while vm:
                            gb = vm & -vm
                            vm ^= gb
                            gc = stage_tower.groups[gb.bit_length() - 1]
                            if gc and gc[0][0] not in seen_fl_d:
                                seen_fl_d.add(gc[0][0])
                                floor_all_add |= int(doors_by_floor_color.get((gc[0][0], od_col), 0)) & ~cur_done
                allowed_non_door = (eff_avail & ~all_brk) & ~door_mask_all
                cand_all = ((rc & allowed_non_door) | floor_all_add) & ~cur_done
                new_bits = 0
                for mask_try in (cand_all & ~perm_lock_triggers, cand_all & perm_lock_triggers):
                    m_it = mask_try
                    while m_it:
                        lsb = m_it & -m_it
                        m_it ^= lsb
                        ei = lsb.bit_length() - 1
                        req_m = ev_prereqs.get(ei, 0)
                        if req_m and (cur_done & req_m) != req_m:
                            continue
                        forb_m = ev_forbids.get(ei, 0)
                        if forb_m and (cur_done & forb_m) != 0:
                            continue
                        t_cost = trade_gold_cost.get(ei, 0)
                        if t_cost > 0 and cur_gold < t_cost:
                            continue
                        new_bits |= lsb
                    if new_bits:
                        break
                added_start = False
                if new_bits:
                    nb = new_bits
                    while nb:
                        lsb = nb & -nb
                        nb ^= lsb
                        ei = lsb.bit_length() - 1
                        if coin_mask and (lsb & coin_mask):
                            has_coin = True
                        if ei in gold_grants:
                            g_amt, is_mon_g = gold_grants[ei]
                            cur_gold += g_amt * (2 if (is_mon_g and has_coin) else 1)
                        if ei in key_grants:
                            for kc, kq in key_grants[ei]:
                                if 0 <= kc < len(cur_keys) and cur_keys[kc] < 999999:
                                    cur_keys[kc] += kq
                        if ei in tool_grants:
                            for s_i, q_i in tool_grants[ei]:
                                if s_i >= len(cur_tools):
                                    cur_tools.extend([0] * (s_i + 1 - len(cur_tools)))
                                cur_tools[s_i] += q_i
                        if ei in ev_dests:
                            dp = stage_tower.portals.get(ev_dests[ei], ev_dests[ei])
                            dg = parts.get(dp, -1)
                            if dg >= 0 and not ((1 << dg) & vis) and dg not in seen_start_grps:
                                seen_start_grps.add(dg)
                                starts.append(dp)
                                added_start = True
                        if releasable_lock_triggers and (lsb & releasable_lock_triggers):
                            ep = stage_tower.events[ei].at
                            eg = parts.get(ep, -1)
                            if eg >= 0 and eg not in seen_start_grps:
                                seen_start_grps.add(eg)
                                starts.append(ep)
                                added_start = True
                    cur_done |= new_bits
                if not new_bits and (fly_slots or jump_slots):
                    active_fly = [sl for sl in fly_slots if sl < len(cur_tools) and cur_tools[sl] > 0]
                    active_jmp = [sl for sl in jump_slots if sl < len(cur_tools) and cur_tools[sl] > 0]
                    if active_fly or active_jmp:
                        proxy = _EscapeProxyState(cur_done, tuple(cur_tools))
                        for sl in active_fly:
                            prev_cv = checked_fly_vis_by_sl.get(sl, 0)
                            vm = vis & ~prev_cv
                            if not vm:
                                continue
                            checked_fly_vis_by_sl[sl] = prev_cv | vm
                            while vm:
                                gb = vm & -vm
                                vm ^= gb
                                for orig in stage_tower.groups[gb.bit_length() - 1]:
                                    dest = stage_tower.fly_destination(proxy, sl, orig)
                                    if dest is not None:
                                        dg = parts.get(dest, -1)
                                        if dg >= 0 and not ((1 << dg) & vis) and dg not in seen_start_grps:
                                            seen_start_grps.add(dg)
                                            starts.append(dest)
                                            added_start = True
                        for sl in active_jmp:
                            prev_cv = checked_jmp_vis_by_sl.get(sl, 0)
                            vm = vis & ~prev_cv
                            if not vm:
                                continue
                            checked_jmp_vis_by_sl[sl] = prev_cv | vm
                            while vm:
                                gb = vm & -vm
                                vm ^= gb
                                for orig in stage_tower.groups[gb.bit_length() - 1]:
                                    for jdir in ("up", "down", "left", "right"):
                                        dest = stage_tower.jump_destination(proxy, sl, orig, jdir)
                                        if dest is not None:
                                            dg = parts.get(dest, -1)
                                            if dg >= 0 and not ((1 << dg) & vis) and dg not in seen_start_grps:
                                                seen_start_grps.add(dg)
                                                starts.append(dest)
                                                added_start = True
                if not new_bits and not added_start:
                    break
            if escaped:
                break
            # Phase 2: Wave-budgeted key-door opening (1 key per color wave).
            # Never burn finite rare keys (color >= 1, e.g. Blue/Red keys) merely to crawl
            # out of an isolated one-way pocket cut off from every floor staircase & target.
            door_bits = 0
            in_oneway_pocket = not bool(total_vis & trunk_or_portal_comp)
            for c, c_mask in doors_by_color.items():
                if c >= len(cur_keys) or cur_keys[c] <= 0:
                    continue
                if in_oneway_pocket and c >= 1 and cur_keys[c] < 999999:
                    continue
                c_cand = rc & eff_avail & c_mask & ~cur_done
                if not c_cand:
                    continue
                c_open = 0
                m_dc = c_cand
                while m_dc:
                    lsb = m_dc & -m_dc
                    m_dc ^= lsb
                    ei = lsb.bit_length() - 1
                    req_m = ev_prereqs.get(ei, 0)
                    if req_m and (cur_done & req_m) != req_m:
                        continue
                    forb_m = ev_forbids.get(ei, 0)
                    if forb_m and (cur_done & forb_m) != 0:
                        continue
                    c_open |= lsb
                if c_open:
                    door_bits |= c_open
                    if cur_keys[c] < 999999:
                        cur_keys[c] -= 1
            brk_bits = 0
            for b_slot, b_filt, b_scope, b_reusable in break_slots:
                if b_slot >= len(cur_tools) or cur_tools[b_slot] <= 0:
                    continue
                b_cand = rc & eff_avail & int(brk_by_filter.get(b_filt, 0)) & ~cur_done
                if b_scope == "FLOOR_ALL" and brk_floor_filter:
                    vm = vis
                    seen_fl: set[int] = set()
                    while vm:
                        gb = vm & -vm
                        vm ^= gb
                        gc = stage_tower.groups[gb.bit_length() - 1]
                        if gc and gc[0][0] not in seen_fl:
                            seen_fl.add(gc[0][0])
                            b_cand |= int(brk_floor_filter.get((gc[0][0], b_filt), 0)) & eff_avail & ~cur_done
                if b_cand:
                    brk_bits |= b_cand
                    if not b_reusable:
                        cur_tools[b_slot] -= 1
            if not door_bits and not brk_bits:
                break
            cur_done |= door_bits | brk_bits
            checked_fly_vis_by_sl.clear()
            checked_jmp_vis_by_sl.clear()
        if len(cache) >= 32768:
            cache.popitem(last=False)
        cache[ckey] = escaped
        return escaped
    lock_trig_mask = int(getattr(stage_tower, "temp_lock_trigger_mask", 0) or 0)
    safe_trunk_comp = 0
    safe_lock_sigs: set[int] = set()
    seed_done_inter = ((1 << len(stage_tower.events)) - 1) if safe_seeds else int(stage_tower.initial.done)
    for nd_s in safe_seeds:
        seed_done_inter &= int(nd_s.state.done)
        if _can_escape(nd_s.state):
            gs = parts.get(nd_s.state.at, -1)
            if gs >= 0:
                safe_trunk_comp |= 1 << gs
                safe_lock_sigs.add(int(nd_s.state.done) & lock_trig_mask)
    if safe_seeds and not safe_trunk_comp:
        return None
    stage_max_fl = max((int(stage_tower.events[i].at[0]) for i in range(len(stage_tower.events)) if (eff_avail >> i) & 1), default=0)
    has_stage_bm = any(int(u[0]) <= stage_max_fl or int(v[0]) <= stage_max_fl for u, v in (getattr(stage_tower, "blocked_moves", None) or ()))
    if not has_stage_bm and not bool(perm_lock_triggers & eff_avail):
        zero_k, zero_t = (0,) * num_keys, (0,) * max(max_slot, 0)
        all_ok = True
        for ei_d, dst_d in ev_dests.items():
            if ((eff_avail >> int(ei_d)) & 1) and not ((seed_done_inter >> int(ei_d)) & 1):
                dp_d = stage_tower.portals.get(dst_d, dst_d)
                if not _can_escape(_EscapeProxyState(seed_done_inter | (1 << int(ei_d)), zero_t, dp_d, zero_k, 0)):
                    all_ok = False
                    break
        if all_ok:
            rel_m_chk = releasable_lock_triggers & eff_avail & ~seed_done_inter
            non_door_m = (eff_avail & ~all_brk) & ~door_mask_all
            while rel_m_chk:
                tb_c = rel_m_chk & -rel_m_chk
                rel_m_chk ^= tb_c
                ti_c = tb_c.bit_length() - 1
                req_rel = rel_req_by_trig.get(ti_c, 0)
                cur_d = seed_done_inter | tb_c | int(ev_prereqs.get(ti_c, 0))
                at_c = stage_tower.events[ti_c].at
                while req_rel and (cur_d & req_rel) != req_rel:
                    _, rc_l, _ = stage_analysis.init_reach(cur_d, at_c)
                    cand_l = (rc_l & non_door_m) & ~cur_d
                    nb_l = 0
                    while cand_l:
                        lb_l = cand_l & -cand_l
                        cand_l ^= lb_l
                        ei_l = lb_l.bit_length() - 1
                        pr_l = ev_prereqs.get(ei_l, 0)
                        fb_l = ev_forbids.get(ei_l, 0)
                        if (not pr_l or (cur_d & pr_l) == pr_l) and (not fb_l or (cur_d & fb_l) == 0) and trade_gold_cost.get(ei_l, 0) <= 0:
                            nb_l |= lb_l
                    if not nb_l:
                        break
                    cur_d |= nb_l
                if req_rel and (cur_d & req_rel) == req_rel:
                    continue
                if not _can_escape(_EscapeProxyState(seed_done_inter | tb_c, zero_t, at_c, zero_k, 0)):
                    all_ok = False
                    break
        if all_ok:
            if not require_init_return:
                return None
            def _fast_init_acc(state) -> bool:
                v_chk, _, _ = stage_analysis.init_reach(int(state.done), state.at)
                return (not bool(v_chk & escape_target_comp)) or bool(v_chk & init_comp)
            _fast_init_acc._rust_passthrough = True  # type: ignore[attr-defined]
            _fast_init_acc._rust_require_vis_mask = int(init_comp)  # type: ignore[attr-defined]
            _can_escape.beam_accept = _fast_init_acc  # type: ignore[attr-defined]
            return _can_escape

    def _beam_accept(state) -> bool:
        d0 = int(state.done)
        v0, _, _ = stage_analysis.init_reach(d0, state.at)
        if _goal_met(v0):
            return True
        if (
            safe_trunk_comp
            and (v0 & safe_trunk_comp)
            and ((d0 & lock_trig_mask) in safe_lock_sigs)
            and not (v0 & escape_target_comp)
        ):
            return True
        return _can_escape(state)
    _can_escape.beam_accept = _beam_accept  # type: ignore[attr-defined]
    return _can_escape

def _select_profile_seed_cluster(
    seeds: Sequence[Node],
    prio_fn: Callable,
    max_done_gap: int = 12,
) -> list[Node]:
    """Select a bucket-aligned subset of Pareto seeds for a single beam pass.

    ``bucketed_beam_search`` expands buckets in ascending ``done.bit_count()``
    order; when Pareto seeds span a wide gap, the sparsest seed can consume the
    entire pass deadline before denser high-stat/key seeds' buckets are popped.
    """
    if len(seeds) <= 1:
        return list(seeds)
    done_counts = [int(nd.state.done).bit_count() for nd in seeds]
    if max(done_counts) - min(done_counts) <= max_done_gap:
        return list(seeds)
    key_pos = [i for i, nd in enumerate(seeds) if sum(int(k) for k in (getattr(nd.state, "keys", ()) or ())) > 0]
    anchor_pool = key_pos if key_pos else list(range(len(seeds)))
    best_idx = max(anchor_pool, key=lambda i: (float(prio_fn(seeds[i], None)), int(seeds[i].state.hp)),)
    anchor_done = done_counts[best_idx]
    cluster = [seeds[best_idx]]
    for i, nd in enumerate(seeds):
        if i != best_idx and abs(done_counts[i] - anchor_done) <= max_done_gap:
            cluster.append(nd)
    anchor_sc = sum(int(x) for x in (getattr(seeds[best_idx].state, "shop_counts", ()) or ()))
    min_sc_idx = min(
        anchor_pool,
        key=lambda i: (
            sum(int(x) for x in (getattr(seeds[i].state, "shop_counts", ()) or ())),
            -float(prio_fn(seeds[i], None)),
        ),
    )
    if sum(int(x) for x in (getattr(seeds[min_sc_idx].state, "shop_counts", ()) or ())) < anchor_sc and seeds[min_sc_idx] not in cluster:
        cluster.insert(0, seeds[min_sc_idx])
    return cluster

def _has_key_seed(nodes: Sequence[Node], min_keys: int = 1) -> bool:
    return any(sum(int(k) for k in (getattr(nd.state, "keys", ()) or ())) >= min_keys for nd in nodes)

def _run_stage_profiles(
    stage_tower: StaticTowerIR,
    stage_analysis: TowerAnalysis,
    run_stage: StageMilestone,
    *,
    width: int,
    all_doors: int,
    seeds: Sequence[Node],
    deadline: float,
    reached_nodes: list[Node],
    fallback_pool: list[Node],
    max_profiles: int | None = None,
    force_no_stop_on_first: bool = False,
) -> int:
    """Run stage beam profiles until ``deadline`` and return total expanded nodes."""
    base_sc = None
    if seeds:
        sc0 = getattr(seeds[0].state, "shop_counts", ()) or ()
        if sc0:
            base_sc = tuple(
                min(int(getattr(nd.state, "shop_counts", sc0)[i]) for nd in seeds)
                for i in range(len(sc0))
            )
    _def_over_stage = bool(seeds) and all(int(nd.state.defense) >= int(nd.state.attack) + 12 for nd in seeds)
    profiles = _make_stage_profiles(stage_tower, stage_analysis, run_stage, base_shop_counts=base_sc, def_over=_def_over_stage)
    if max_profiles is not None and max_profiles > 0:
        profiles = profiles[:max_profiles]
    expanded = 0
    # On deep intermediate stages (max_floor >= 14), try the tight-window climb profile
    # first so straightforward frontier advances succeed in a few seconds instead of
    # burning 30s+ on low-floor junk; full-mask strict/key_saver profiles still run next
    # to enrich the Pareto frontier or handle genuine cross-zone backtracking.
    ordered_profiles = list(profiles)
    if not run_stage.is_final and run_stage.max_floor >= 14:
        _deep_order = {
            "local_frugal_climb": 0,
            "local_fast_climb": 0,
            "local_frugal_atk": 1,
            "local_atk_focus": 1,
            "local_frugal_key_saver": 2,
            "local_def_heavy": 2,
            "local_frugal_strict": 3,
            "local_tool_saver": 3,
            "local_frugal_rescue": 4,
            "local_hp_bal": 4,
        }
        ordered_profiles.sort(key=lambda p: _deep_order.get(p[0], 5))
    # Always keep currently free-reachable (zero-battle, zero-door) collectibles
    # from earlier floors visible so zero_hazard_reach can auto-collect left-behind
    # gems, potions, and keys at zero branching cost.
    free_reachable_mask = 0
    if seeds:
        for nd in seeds:
            _, cnt_s, _ = stage_analysis.init_reach(nd.state.done, nd.state.at)
            m_c = cnt_s
            while m_c:
                lsb = m_c & -m_c
                ei = lsb.bit_length() - 1
                m_c ^= lsb
                if stage_tower.events[ei].kind in ("stat", "key", "hp", "tool", "item"):
                    free_reachable_mask |= lsb
    struct_prereq_mask = _structural_prereq_event_mask(stage_tower, run_stage.max_floor)
    seed_done_any = 0
    for nd in seeds:
        seed_done_any |= int(nd.state.done)
    prereq_floors: set[int] = set()
    m_sp = struct_prereq_mask & ~seed_done_any
    while m_sp:
        lsb = m_sp & -m_sp
        ei_sp = lsb.bit_length() - 1
        m_sp ^= lsb
        prereq_floors.add(int(stage_tower.events[ei_sp].at[0]))
    st_portals = getattr(stage_tower, "portals", None) or {}
    for p_pos, p_pm in (getattr(stage_tower, "cell_prereqs", None) or {}).items():
        if p_pos in st_portals and (int(p_pm) & ~seed_done_any):
            if max(int(p_pos[0]), int(st_portals[p_pos][0])) <= int(run_stage.max_floor):
                prereq_floors.add(int(p_pos[0]))
    for ei_rk, ev_rk in enumerate(stage_tower.events):
        if ((seed_done_any >> ei_rk) & 1) or int(ev_rk.at[0]) > int(run_stage.max_floor):
            continue
        if (ev_rk.kind == "key" and isinstance(ev_rk.value, int) and ev_rk.value >= 2) or (
            ev_rk.kind == "trade"
            and isinstance(ev_rk.value, tuple)
            and len(ev_rk.value) >= 7
            and bool(ev_rk.value[6])
            and any(int(k) >= 2 and int(q) > 0 for k, q in ev_rk.value[6])
        ):
            prereq_floors.add(int(ev_rk.at[0]))

    def _frontier_window_mask(base_mask: int | None, span: int) -> int | None:
        if base_mask is None:
            return None
        win_lo = max(1, int(run_stage.max_floor) - span)
        win_mask = (free_reachable_mask | struct_prereq_mask) & base_mask
        for ev_idx, ev in enumerate(stage_tower.events):
            if not ((base_mask >> ev_idx) & 1):
                continue
            ev_fl = int(ev.at[0])
            if (
                ev_fl >= win_lo
                or ev_fl in prereq_floors
                or ev.kind in ("item", "pct_stat", "tool")
                or (ev.kind == "key" and isinstance(ev.value, int) and ev.value >= 1)
                or (
                    ev.kind == "trade"
                    and isinstance(ev.value, tuple)
                    and len(ev.value) >= 7
                    and bool(ev.value[6])
                    and any(int(k) >= 1 and int(q) > 0 for k, q in ev.value[6])
                )
                or (
                    ev.kind == "stat"
                    and isinstance(ev.value, tuple)
                    and len(ev.value) >= 2
                    and int(ev.value[1]) >= 10
                )
            ):
                win_mask |= (1 << ev_idx)
        return win_mask if win_mask else base_mask
    stage_escape_chk = (
        _make_topological_escape_checker(
            stage_tower,
            stage_analysis,
            run_stage.target_comp,
            run_stage.allowed_event_mask,
            safe_seeds=seeds,
        )
        if not run_stage.is_final
        else None
    )
    stage_beam_acc = getattr(stage_escape_chk, "beam_accept", stage_escape_chk)
    if not run_stage.is_final and run_stage.target_comp is not None:
        _tc_mask_init = int(run_stage.target_comp)
        for _nd_init in seeds:
            _, _vis_init = stage_analysis.neighborhood(_nd_init.state.done, _nd_init.state.at)
            if bool(_vis_init & _tc_mask_init) and (stage_beam_acc is None or stage_beam_acc(_nd_init.state)):
                reached_nodes.append(_nd_init)
    esc_cids_stage = _escalating_counter_ids(stage_tower)
    fast_stage = not bool(getattr(stage_tower, "uses_s2_spatial", False))
    is_initial_stage = bool(seeds) and all(nd.parent is None for nd in seeds)
    use_shop_bkt = bool(esc_cids_stage and not run_stage.is_final and is_initial_stage)
    min_seed_buys = (
        min(sum(int(getattr(nd.state, "shop_counts", ())[c]) for c in esc_cids_stage if c < len(getattr(nd.state, "shop_counts", ()))) for nd in seeds)
        if (seeds and esc_cids_stage) else 0
    )
    enrich_runs_done = 0
    if fast_stage and is_initial_stage and not run_stage.is_final and esc_cids_stage and not reached_nodes:
        from .static_solver import try_zero_buy_equipment_fastpath
        _zb_sols, _zb_exp = try_zero_buy_equipment_fastpath(
            stage_tower, stage_analysis, run_stage,
            esc_cids=esc_cids_stage, deadline=deadline, stage_beam_acc=stage_beam_acc,
            make_prio_fn=_stage_local_shop_priority,
        )
        expanded += _zb_exp
        for _nd_zb in _zb_sols:
            reached_nodes.append(_nd_zb)
    for p_idx, (p_name, prio_fn, allow_hp, div_mode) in enumerate(ordered_profiles):
        has_key_seed = _has_key_seed(reached_nodes)
        has_frugal_anchor = not use_shop_bkt or any(
            sum(int(getattr(nd.state, "shop_counts", ())[c]) for c in esc_cids_stage if c < len(getattr(nd.state, "shop_counts", ()))) <= min_seed_buys
            for nd in reached_nodes
        )
        if p_name in ("local_frugal_rescue", "local_frugal_climb") and reached_nodes and not run_stage.is_final and has_key_seed:
            continue
        if fast_stage and not run_stage.is_final and is_initial_stage and reached_nodes and has_key_seed:
            break
        p_now = perf_counter()
        p_rem = deadline - p_now
        if p_rem <= 0.1:
            break
        _skip_p = ("local_frugal_rescue", "local_frugal_climb") if (reached_nodes and not run_stage.is_final and has_key_seed) else ()
        profiles_left = max(1, sum(1 for _pn, *_ in ordered_profiles[p_idx:] if _pn not in _skip_p))
        if not reached_nodes and profiles_left > 1:
            p_budget = max(p_rem / profiles_left, min(p_rem * 0.45, 6.0)) if p_idx == 0 else (p_rem / profiles_left)
        elif not run_stage.is_final and reached_nodes and has_key_seed:
            if fast_stage and is_initial_stage:
                cap_sec = 0.45
            elif p_name == "local_frugal_key_saver":
                cap_sec = 12.0 if run_stage.max_floor >= 10 else 8.0
            elif p_name == "local_def_heavy":
                cap_sec = 8.5
            else:
                cap_sec = 8.5 if len(reached_nodes) < 2 else 4.5
            p_budget = min(p_rem / profiles_left, cap_sec)
        else:
            p_budget = p_rem / profiles_left
        p_deadline = min(deadline, p_now + p_budget)
        anchor_out: dict = {}
        # On intermediate stages, once an earlier profile already secured a fast hit, let the
        # key_saver / def_heavy / diversity profile run briefly without stop_on_first so the
        # Pareto frontier also includes rich high-HP / high-DEF / rare-key / crucial-item seeds.
        enrich_pass = (
            (not run_stage.is_final)
            and bool(reached_nodes)
            and (
                p_name in ("local_frugal_key_saver", "local_def_heavy")
                or (not p_name.startswith("local_frugal_") and p_idx == 1)
            )
        )
        stop_flag = False if (force_no_stop_on_first or enrich_pass) else (
            (not run_stage.is_final)
            or (p_name == "local_fast_climb" and not reached_nodes)
        )
        p_width = min(width, 38) if (fast_stage and is_initial_stage and not run_stage.is_final) else width
        p_event_mask = run_stage.allowed_event_mask
        # Rolling frontier window mask for deep-floor climb/atk/rescue profiles:
        # On deep stages (max_floor >= 14), 100+ uncollected low-floor potions/gems
        # otherwise dominate the beam over brief negative-HP advances on the frontier
        # floor. Restricting climb/atk/rescue profiles to a generic rolling window
        # (while always retaining crucial items/tools/pct_stats and rare keys on lower
        # floors; shops & portals remain unrestricted) lets the beam push through
        # frontier combat/equipment gates cleanly without losing full-tower legality.
        if not run_stage.is_final and p_event_mask is not None and run_stage.max_floor >= 14:
            if p_name in ("local_frugal_climb", "local_fast_climb"):
                if run_stage.max_floor >= 26:
                    _seed_min_fl = min((int(nd.state.at[0]) for nd in seeds), default=run_stage.max_floor)
                    _max_vis_fl = _seed_min_fl
                    for _nd_v in seeds[:8]:
                        _, _v_m = stage_analysis.neighborhood(_nd_v.state.done, _nd_v.state.at)
                        _vm_it = int(_v_m)
                        while _vm_it:
                            _gb = _vm_it & -_vm_it
                            _vm_it ^= _gb
                            _gc = stage_tower.groups[_gb.bit_length() - 1]
                            if _gc and int(_gc[0][0]) > _max_vis_fl and int(_gc[0][0]) <= int(run_stage.max_floor):
                                _max_vis_fl = int(_gc[0][0])
                    _local_lo = max(1, min(max(_seed_min_fl, _max_vis_fl - 1), int(run_stage.max_floor) - 1))
                    _strict_local = 0
                    for _ei_l, _ev_l in enumerate(stage_tower.events):
                        if ((p_event_mask >> _ei_l) & 1) and int(_ev_l.at[0]) >= _local_lo:
                            _strict_local |= 1 << _ei_l
                    p_event_mask = _strict_local if _strict_local else _frontier_window_mask(p_event_mask, 9)
                else:
                    p_event_mask = _frontier_window_mask(p_event_mask, 9)
            elif p_name in (
                "local_frugal_strict",
                "local_frugal_atk",
                "local_frugal_key_saver",
                "local_hp_bal",
                "local_def_heavy",
                "local_atk_focus",
                "local_tool_saver",
            ):
                _seed_low_yk = (not has_key_seed) or any(
                    len(getattr(nd.state, "keys", ()) or ()) > 0 and int(nd.state.keys[0]) <= 1
                    for nd in seeds
                )
                if not ((_seed_low_yk and run_stage.max_floor <= 16 and p_name == "local_frugal_key_saver") or (run_stage.max_floor <= 15 and p_name in ("local_frugal_strict", "local_frugal_key_saver"))):
                    p_event_mask = _frontier_window_mask(p_event_mask, 9)
            elif p_name == "local_frugal_rescue" and not reached_nodes:
                p_event_mask = _frontier_window_mask(p_event_mask, 9)
        eff_div_mode = 1 if (p_name in ("local_frugal_atk", "local_frugal_key_saver") and not run_stage.is_final and run_stage.max_floor >= 14) else div_mode
        p_seeds = _select_profile_seed_cluster(seeds, prio_fn)
        if stop_flag and run_stage.target_comp is not None and len(p_seeds) > 1:
            tc_mask = int(run_stage.target_comp)
            in_target_seeds = []
            non_target_seeds = []
            for nd in p_seeds:
                _, _vis = stage_analysis.neighborhood(nd.state.done, nd.state.at)
                if bool(_vis & tc_mask):
                    in_target_seeds.append(nd)
                else:
                    non_target_seeds.append(nd)
            if in_target_seeds and non_target_seeds:
                for _it_nd in in_target_seeds:
                    if stage_beam_acc is None or stage_beam_acc(_it_nd.state):
                        reached_nodes.append(_it_nd)
                p_seeds = non_target_seeds
        if enrich_pass:
            enrich_runs_done += 1
        p_use_shop_bkt = use_shop_bkt
        sol_node, near_node, exp = bucketed_beam_search(
            stage_tower, stage_analysis, width=p_width, allowed_doors=all_doors, priority_fn=prio_fn,
            start_node=p_seeds[0], start_nodes=p_seeds[1:] if len(p_seeds) > 1 else None,
            accept_fn=stage_beam_acc, deadline=p_deadline, allowed_event_mask=p_event_mask,
            target_comp=run_stage.target_comp, stop_on_first=stop_flag, allow_hp_buys=allow_hp,
            diversity_mode=eff_div_mode, anchor_pool_out=None if (fast_stage and is_initial_stage and not run_stage.is_final) else anchor_out,
            shop_hoard_macro=(not allow_hp and eff_div_mode == 0 and p_name not in ("local_frugal_climb", "local_fast_climb", "local_zero_buy") and not (p_name in ("local_frugal_atk", "local_frugal_key_saver") and run_stage.max_floor >= 14)),
            defer_hp_mult_tools=(not run_stage.is_final), shop_bucketing=p_use_shop_bkt, extra_solutions_out=reached_nodes,
        )
        expanded += exp
        if sol_node is not None:
            reached_nodes.append(sol_node)
        if near_node is not None:
            fallback_pool.append(near_node)
        if anchor_out:
            top_anchors = sorted(anchor_out.values(), key=lambda x: x[0], reverse=True)[:8]
            for _, cand in top_anchors:
                fallback_pool.append(cand)
            if not run_stage.is_final and run_stage.target_comp is not None:
                _tc_a = int(run_stage.target_comp)
                _anc_hits = [
                    cand for _, cand in anchor_out.values()
                    if bool(stage_analysis.neighborhood(cand.state.done, cand.state.at)[1] & _tc_a)
                    and (stage_beam_acc is None or stage_beam_acc(cand.state))
                ]
                if _anc_hits:
                    reached_nodes.append(max(_anc_hits, key=lambda n: (int(n.state.keys[0]) if getattr(n.state, "keys", ()) else 0, sum(int(k) for k in (getattr(n.state, "keys", ()) or ())), int(n.state.hp))))
    # Key-starvation recovery: if an intermediate stage only found key-starved seeds (which
    # frequently softlock on key-gated next floors), run a bounded key-preserving climb
    # pass with explicit key-count acceptance and HP buys enabled.
    min_rec_keys = 2 if run_stage.max_floor >= 12 else 1
    if (not run_stage.is_final and reached_nodes and not _has_key_seed(reached_nodes, min_keys=min_rec_keys)):
        infl_r = _analyze_shared_counter_inflation(stage_tower, run_stage.max_floor)
        crucial_m = _crucial_item_event_mask(stage_tower)
        key_rec_prio = _stage_local_shop_priority(
            stage_tower,
            stage_analysis,
            run_stage.max_floor,
            atk_mult=2.0,
            def_mult=1.9,
            key_cost_scale=0.85,
            gold_mult=1.0,
            floor_w=45.0,
            inflation_ratios=infl_r,
            inflation_penalty_w=0.06 if infl_r else 0.0,
            crucial_mask=crucial_m,
            crucial_w=1500.0 if crucial_m else 0.0,
            base_shop_counts=base_sc,
            rare_key_mode=True,
        )
        def _key_rec_acc(st) -> bool:
            if sum(int(k) for k in (getattr(st, "keys", ()) or ())) < min_rec_keys:
                return False
            return stage_beam_acc is None or stage_beam_acc(st)
        if stage_beam_acc is None or getattr(stage_beam_acc, "_rust_passthrough", False):
            _key_rec_acc._rust_passthrough = True  # type: ignore[attr-defined]
            _key_rec_acc._rust_min_keys = int(min_rec_keys)  # type: ignore[attr-defined]
            _key_rec_acc._rust_require_vis_mask = int(getattr(stage_beam_acc, "_rust_require_vis_mask", 0) or 0)  # type: ignore[attr-defined]
        rec_deadline = min(deadline, perf_counter() + (6.0 if (fast_stage and run_stage.max_floor >= 14) else (2.5 if fast_stage else 14.0)))
        rec_seeds = _select_profile_seed_cluster(seeds, key_rec_prio)
        sol_rec, near_rec, exp_rec = bucketed_beam_search(
            stage_tower, stage_analysis, width=width, allowed_doors=all_doors, priority_fn=key_rec_prio,
            start_node=rec_seeds[0], start_nodes=rec_seeds[1:] if len(rec_seeds) > 1 else None,
            accept_fn=_key_rec_acc, deadline=rec_deadline, allowed_event_mask=run_stage.allowed_event_mask,
            target_comp=run_stage.target_comp, stop_on_first=False, allow_hp_buys=True, diversity_mode=0,
            shop_hoard_macro=True, defer_hp_mult_tools=(not run_stage.is_final),
            shop_bucketing=use_shop_bkt, extra_solutions_out=reached_nodes,
        )
        expanded += exp_rec
        if sol_rec is not None:
            reached_nodes.append(sol_rec)
        if near_rec is not None:
            fallback_pool.append(near_rec)
    # Crucial-item preservation: if a combat-critical cross/relic item (cross_event_mask),
    # a major zone equipment piece (stat >= +20), or a rare red key (key >= 2) became
    # available on the recent frontier floors but none of the fast stop_on_first hits
    # collected it, run a bounded crucial-seeking pass so downstream boss floors receive
    # a seed carrying that asset.
    if not run_stage.is_final and reached_nodes and seeds:
        stage_m = (
            run_stage.allowed_event_mask
            if run_stage.allowed_event_mask is not None
            else stage_analysis.all_events_mask
        )
        crucial_m = int(getattr(stage_tower, "cross_event_mask", 0) or 0) | int(
            getattr(stage_tower, "magic_immune_mask", 0) or 0
        )
        equip_m = 0
        if run_stage.max_floor >= 14:
            recent_lo = max(1, int(run_stage.max_floor) - 9)
            for ev_idx, ev in enumerate(stage_tower.events):
                if not ((stage_m >> ev_idx) & 1):
                    continue
                ev_fl = int(ev.at[0])
                if ev_fl < recent_lo or ev_fl > int(run_stage.max_floor):
                    continue
                if ev.kind == "key" and isinstance(ev.value, int) and ev.value >= 2:
                    crucial_m |= (1 << ev_idx)
                elif (
                    ev.kind == "stat"
                    and isinstance(ev.value, tuple)
                    and len(ev.value) >= 2
                    and 20 <= int(ev.value[1]) <= 120
                ):
                    crucial_m |= (1 << ev_idx)
                    equip_m |= (1 << ev_idx)
        done_by_any_reached = 0
        for nd in reached_nodes:
            done_by_any_reached |= int(nd.state.done)
        cross_only = (
            (
                int(getattr(stage_tower, "cross_event_mask", 0) or 0)
                | int(getattr(stage_tower, "magic_immune_mask", 0) or 0)
            )
            & stage_m
        ) & ~done_by_any_reached
        missing_equip = (equip_m & stage_m) & ~done_by_any_reached
        missing_other = ((crucial_m & stage_m) & ~done_by_any_reached) & ~missing_equip & ~cross_only
        crucial_passes: list[tuple[int, float]] = []
        if missing_equip:
            crucial_passes.append((missing_equip, 14.0))
        if cross_only:
            crucial_passes.append((cross_only, 20.0))
        elif missing_other and not missing_equip:
            crucial_passes.append((missing_other, 14.0))
        all_crucial_bonus_mask = _crucial_item_event_mask(stage_tower)
        for target_crucial, pass_sec in crucial_passes:
            c_mask = (
                _frontier_window_mask(run_stage.allowed_event_mask, 9)
                if run_stage.max_floor >= 14
                else run_stage.allowed_event_mask
            )
            c_target_comp = 0
            m_tc = target_crucial
            while m_tc:
                lsb = m_tc & -m_tc
                ei = lsb.bit_length() - 1
                cid = stage_tower.parts.get(stage_tower.events[ei].at)
                if cid is not None:
                    c_target_comp |= 1 << cid
                m_tc ^= lsb
            c_h1, c_h2, c_h1_defs = (
                _compute_target_barrier_masks(
                    stage_tower,
                    stage_analysis,
                    c_target_comp,
                    c_mask if c_mask is not None else stage_analysis.all_events_mask,
                    max_hops=2,
                )
                if c_target_comp
                else (0, 0, [])
            )
            c_cur_atk = max(int(nd.state.attack) for nd in seeds)
            c_unk = [d for d in c_h1_defs if d >= c_cur_atk and d <= c_cur_atk + 30]
            c_need_atk = (min(c_unk) + 1) if c_unk else 0
            infl_r = _analyze_shared_counter_inflation(stage_tower, run_stage.max_floor)
            crucial_base_prio = _stage_local_shop_priority(
                stage_tower,
                stage_analysis,
                run_stage.max_floor,
                atk_mult=2.4,
                def_mult=2.2,
                key_cost_scale=0.80,
                gold_mult=1.0,
                floor_w=15.0,
                inflation_ratios=infl_r,
                inflation_penalty_w=0.0 if c_need_atk > c_cur_atk else (0.04 if infl_r else 0.0),
                crucial_mask=all_crucial_bonus_mask | target_crucial,
                crucial_w=4500.0,
                base_shop_counts=base_sc,
                rare_key_mode=True,
                rare_key_boost=2.0 if run_stage.max_floor >= 12 else 1.0,
            )
            def crucial_prio(node: Node, spares) -> float:
                v = float(crucial_base_prio(node, spares))
                s = node.state
                done = int(s.done)
                if c_need_atk > 0:
                    v += 420.0 * min(int(s.attack), c_need_atk + 2)
                    if int(s.attack) >= c_need_atk:
                        v += 2500.0
                if c_h1:
                    v += 1500.0 * (done & c_h1).bit_count()
                if c_h2 and (c_need_atk == 0 or int(s.attack) >= c_need_atk):
                    v += 600.0 * (done & c_h2).bit_count()
                return v
            if hasattr(crucial_base_prio, "_stage_heur_base"):
                _cm_extra = (*(((1500.0, 0, 0, False, c_h1),) if c_h1 else ()), *(((600.0, 0, c_need_atk, False, c_h2),) if c_h2 else ()))
                _c_sub = (c_need_atk, 2, 420.0, 2500.0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, False, (), False, 0, ()) if c_need_atk > 0 else None
                crucial_prio._rust_heur_spec = _pack_stage_heur_spec(crucial_base_prio._stage_heur_base, _cm_extra, _c_sub)  # type: ignore[attr-defined]
            c_deadline = min(deadline, perf_counter() + (3.5 if fast_stage else pass_sec))
            c_anchors: dict = {}
            c_seeds = _select_profile_seed_cluster(seeds, crucial_prio)
            c_escape_chk = _make_topological_escape_checker(
                stage_tower, stage_analysis, run_stage.target_comp, stage_m, safe_seeds=c_seeds
            )
            c_beam_acc = getattr(c_escape_chk, "beam_accept", c_escape_chk)
            def _crucial_accept(st) -> bool:
                if (int(st.done) & target_crucial) == 0:
                    return False
                return True if c_beam_acc is None else bool(c_beam_acc(st))
            if c_beam_acc is None or getattr(c_beam_acc, "_rust_passthrough", False):
                _crucial_accept._rust_passthrough = True  # type: ignore[attr-defined]
                _crucial_accept._rust_target_any_mask = int(target_crucial)  # type: ignore[attr-defined]
                _crucial_accept._rust_require_vis_mask = int(getattr(c_beam_acc, "_rust_require_vis_mask", 0) or 0)  # type: ignore[attr-defined]
            sol_c, near_c, exp_c = bucketed_beam_search(
                stage_tower,
                stage_analysis,
                width=width,
                allowed_doors=all_doors,
                priority_fn=crucial_prio,
                start_node=c_seeds[0],
                start_nodes=c_seeds[1:] if len(c_seeds) > 1 else None,
                accept_fn=_crucial_accept,
                deadline=c_deadline,
                allowed_event_mask=c_mask,
                target_comp=run_stage.target_comp,
                stop_on_first=False,
                allow_hp_buys=False,
                diversity_mode=0,
                anchor_pool_out=c_anchors,
                shop_hoard_macro=False,
                defer_hp_mult_tools=(not run_stage.is_final),
            )
            expanded += exp_c
            if sol_c is not None:
                reached_nodes.append(sol_c)
            if near_c is not None:
                fallback_pool.append(near_c)
            if c_anchors:
                crucial_hits = [
                    cand
                    for _, cand in c_anchors.values()
                    if (int(cand.state.done) & target_crucial) != 0
                    and (c_escape_chk is None or c_escape_chk(cand.state))
                ]
                if crucial_hits:
                    def _in_target_comp(nd: Node) -> bool:
                        if not run_stage.target_comp:
                            return False
                        v_nd, _, _ = stage_analysis.init_reach(nd.state.done, nd.state.at)
                        return bool(v_nd & run_stage.target_comp)
                    crucial_hits.sort(key=lambda nd: ( _in_target_comp(nd), int(nd.state.hp),),
                        reverse=True,
                    )
                    for cand in crucial_hits[:2]:
                        if _in_target_comp(cand):
                            reached_nodes.append(cand)
                        elif run_stage.target_comp is not None:
                            walk_sol, _, walk_exp = bucketed_beam_search(
                                stage_tower,
                                stage_analysis,
                                width=width,
                                allowed_doors=all_doors,
                                priority_fn=crucial_prio,
                                start_node=cand,
                                accept_fn=c_beam_acc,
                                deadline=perf_counter() + 5.0,
                                allowed_event_mask=c_mask,
                                target_comp=run_stage.target_comp,
                                stop_on_first=True,
                                allow_hp_buys=False,
                                diversity_mode=0,
                                shop_hoard_macro=False,
                                defer_hp_mult_tools=(not run_stage.is_final),
                            )
                            expanded += walk_exp
                            if walk_sol is not None:
                                reached_nodes.append(walk_sol)
    return expanded

def _compute_target_barrier_masks(
    tower: StaticTowerIR,
    analysis: TowerAnalysis,
    target_comp: int,
    allowed_mask: int,
    max_hops: int = 2,
) -> tuple[int, int, list[int]]:
    """Pure topological backward BFS from ``target_comp`` to find Hop-1/Hop-2 barriers.

    Uses only ``analysis.adj_origins``, ``tower.parts``, ``tower.event_prereqs``,
    ``tower.cell_prereqs``, and ``tower.dynamic_walk_edges`` (zero tower/coord
    hardcoding). Returns ``(hop1_mask, hop2_mask, hop1_monster_defs)``.
    """
    ev_comps: list[int] = []
    comp_to_evs: dict[int, list[int]] = {}
    for ei, ev in enumerate(tower.events):
        cm = 0
        for cb, _pos in analysis.adj_origins[ei]:
            cm |= int(cb)
        oc = tower.parts.get(ev.at)
        if oc is not None:
            cm |= 1 << oc
        ev_comps.append(cm)
        if not ((allowed_mask >> ei) & 1) or ev.kind not in ("monster", "door", "gauntlet"):
            continue
        m = cm
        while m:
            lsb = m & -m
            c = lsb.bit_length() - 1
            comp_to_evs.setdefault(c, []).append(ei)
            m ^= lsb
    comp_cp: dict[int, int] = {}
    for pos, pm in (getattr(tower, "cell_prereqs", None) or {}).items():
        pc = tower.parts.get(pos)
        if pc is not None:
            comp_cp[pc] = comp_cp.get(pc, 0) | int(pm)
    dwe = getattr(tower, "dynamic_walk_edges", None) or ()
    pre = getattr(tower, "event_prereqs", None) or {}
    edges_arr = getattr(analysis, "_edges", ()) or ()
    block_all_m = int(getattr(analysis, "_block_all", 0) or 0)
    rev_edges: dict[int, list[int]] = {}
    for u_idx, e_m in enumerate(edges_arr):
        em = int(e_m)
        while em:
            lsb = em & -em
            em ^= lsb
            v_idx = lsb.bit_length() - 1
            rev_edges.setdefault(v_idx, []).append(u_idx)
    for u_dwe, d_list in enumerate(dwe):
        for nb_c, _g, _pos in d_list:
            if u_dwe not in rev_edges.setdefault(int(nb_c), []):
                rev_edges[int(nb_c)].append(u_dwe)
    for p_src, p_dst in (getattr(tower, "portals", None) or {}).items():
        cs = tower.parts.get(p_src)
        cd = tower.parts.get(p_dst)
        if cs is not None and cd is not None and cs != cd:
            if cs not in rev_edges.setdefault(cd, []):
                rev_edges[cd].append(cs)
    ev_dist: dict[int, int] = {}
    comp_dist: dict[int, int] = {}
    q: deque[int] = deque()

    def _add_ev(ei: int, dist: int) -> None:
        if not ((allowed_mask >> ei) & 1) or ei in ev_dist:
            return
        ev_dist[ei] = dist
        cm = ev_comps[ei]
        while cm:
            cl = cm & -cm
            cc = cl.bit_length() - 1
            if cc not in comp_dist:
                comp_dist[cc] = dist
                q.append(cc)
            cm ^= cl
    seed_c = int(target_comp)
    for ei, ev in enumerate(tower.events):
        if not ((allowed_mask >> ei) & 1):
            continue
        c = tower.parts.get(ev.at)
        if c is not None and (target_comp & (1 << c)):
            if ev.kind not in ("monster", "door", "gauntlet"):
                seed_c |= ev_comps[ei]
            pm = pre.get(ei, 0)
            while pm:
                lsb = pm & -pm
                _add_ev(lsb.bit_length() - 1, 1)
                pm ^= lsb
    tm = seed_c
    while tm:
        lsb = tm & -tm
        c = lsb.bit_length() - 1
        if c not in comp_dist:
            comp_dist[c] = 0
            q.appendleft(c)
        tm ^= lsb
    while q:
        c = q.popleft()
        d = comp_dist[c]
        for u_prev in rev_edges.get(c, ()):
            u_cp = comp_cp.get(u_prev, 0)
            u_blocked = bool((block_all_m >> u_prev) & 1)
            if not u_blocked and not u_cp:
                if u_prev not in comp_dist or d < comp_dist[u_prev]:
                    comp_dist[u_prev] = d
                    q.appendleft(u_prev)
            elif u_cp and d < max_hops:
                pm = u_cp
                while pm:
                    lsb = pm & -pm
                    _add_ev(lsb.bit_length() - 1, d + 1)
                    pm ^= lsb
                if not u_blocked and u_prev not in comp_dist:
                    comp_dist[u_prev] = d + 1
                    q.append(u_prev)
        if d >= max_hops:
            continue
        for ei in comp_to_evs.get(c, ()):
            _add_ev(ei, d + 1)
        if c < len(dwe):
            for nb_c, _g, _pos in dwe[c]:
                pm = comp_cp.get(nb_c, 0)
                while pm:
                    lsb = pm & -pm
                    _add_ev(lsb.bit_length() - 1, d + 1)
                    pm ^= lsb
        # Also traverse temp_cell_locks release events (e.g. deferred-spawned blockers on corridor cells).
        tlock_rules = getattr(tower, "temp_lock_group_rules", None) or ()
        if tlock_rules:
            c_edges = analysis._edges[c] if c < len(analysis._edges) else 0
            for gbit, tbit, rbit in tlock_rules:
                if (c_edges & gbit) and rbit:
                    rm = int(rbit)
                    while rm:
                        lsb = rm & -rm
                        _add_ev(lsb.bit_length() - 1, d + 1)
                        rm ^= lsb
                    tm2 = int(tbit)
                    while tm2:
                        lsb = tm2 & -tm2
                        _add_ev(lsb.bit_length() - 1, d + 1)
                        tm2 ^= lsb
    hop1_mask = 0
    hop2_mask = 0
    hop1_mon_defs: list[int] = []
    for ei, d in ev_dist.items():
        if d == 1:
            hop1_mask |= 1 << ei
            ev = tower.events[ei]
            if (ev.kind == "monster" and isinstance(ev.value, tuple) and len(ev.value) >= 3):
                hop1_mon_defs.append(int(ev.value[2]))
            elif ev.kind == "gauntlet" and isinstance(ev.value, tuple):
                for g_en in ev.value:
                    if isinstance(g_en, tuple) and len(g_en) >= 3:
                        hop1_mon_defs.append(int(g_en[2]))
        elif d == 2:
            hop2_mask |= 1 << ei
    return hop1_mask, hop2_mask, hop1_mon_defs

def _compute_geodesic_corridor_masks(
    tower: StaticTowerIR,
    analysis: TowerAnalysis,
    start_vis: int,
    target_comp: int,
    allowed_mask: int,
    done_mask: int,
    *,
    return_tight_doors: bool = False,
    min_best_d: int = 2,
) -> tuple[int, int] | tuple[int, int, int]:
    """Compute forward+backward topological geodesic barrier masks from ``start_vis`` to ``target_comp``.

    Returns ``(geodesic_mask, geodesic_rare_door_mask)`` (plus ``tight_door_mask`` when
    ``return_tight_doors=True``) containing uncollected barrier
    events (monsters, doors, gauntlets, breakables) and local key grants sitting on
    shortest or near-shortest component paths between ``start_vis`` and ``target_comp``.
    """
    if not start_vis or not target_comp or (start_vis & target_comp):
        return (0, 0, 0) if return_tight_doors else (0, 0)
    active_m = int(allowed_mask) & ~int(done_mask)
    if not active_m:
        return (0, 0, 0) if return_tight_doors else (0, 0)
    n_groups = len(getattr(analysis, "_edges", ()) or ())
    edges_arr = getattr(analysis, "_edges", ()) or ()
    block_all_m = int(getattr(analysis, "_block_all", 0) or 0)
    comp_cp: dict[int, int] = {}
    for pos, pm in (getattr(tower, "cell_prereqs", None) or {}).items():
        rem_pm = int(pm) & ~int(done_mask)
        if rem_pm:
            pc = tower.parts.get(pos)
            if pc is not None:
                comp_cp[pc] = comp_cp.get(pc, 0) | rem_pm
    ev_comps: dict[int, list[int]] = {}
    comp_barriers: dict[int, list[int]] = {}
    comp_key_pickups: dict[int, int] = {}
    rare_doors_all = 0
    m_it = active_m
    while m_it:
        lsb = m_it & -m_it
        ei = lsb.bit_length() - 1
        m_it ^= lsb
        ev = tower.events[ei]
        cm = 0
        if ei < len(analysis.adj_origins):
            for cb, _p in analysis.adj_origins[ei]:
                cm |= int(cb)
        oc = tower.parts.get(ev.at)
        if oc is not None:
            cm |= 1 << oc
        if not cm:
            continue
        if ev.kind in ("key", "trade"):
            is_yk = (ev.kind == "key" and ev.value == 0) or (
                ev.kind == "trade"
                and isinstance(ev.value, tuple)
                and len(ev.value) >= 7
                and bool(ev.value[6])
                and any(int(k) == 0 and int(q) > 0 for k, q in ev.value[6])
            )
            if is_yk:
                cm_k = cm
                while cm_k:
                    b_k = cm_k & -cm_k
                    cm_k ^= b_k
                    c_k = b_k.bit_length() - 1
                    comp_key_pickups[c_k] = comp_key_pickups.get(c_k, 0) | lsb
            continue
        if ev.kind not in ("monster", "door", "gauntlet", "breakable"):
            continue
        if ev.kind == "door" and isinstance(ev.value, int) and ev.value >= 1:
            rare_doors_all |= lsb
        clist: list[int] = []
        cm2 = cm
        while cm2:
            b2 = cm2 & -cm2
            cm2 ^= b2
            c2 = b2.bit_length() - 1
            clist.append(c2)
            comp_barriers.setdefault(c2, []).append(ei)
        ev_comps[ei] = clist
    # Build 0-cost free edges and 1-cost barrier transitions between components.
    free_adj: list[list[int]] = [[] for _ in range(n_groups)]
    cp_gate_evs: dict[int, list[int]] = {}
    for c, pm in comp_cp.items():
        evs_c: list[int] = []
        m_p = pm & active_m
        while m_p:
            b_p = m_p & -m_p
            m_p ^= b_p
            ei_p = b_p.bit_length() - 1
            evs_c.append(ei_p)
            if ei_p not in ev_comps:
                cm_p = 0
                if ei_p < len(analysis.adj_origins):
                    for cb, _p in analysis.adj_origins[ei_p]:
                        cm_p |= int(cb)
                oc_p = tower.parts.get(tower.events[ei_p].at)
                if oc_p is not None:
                    cm_p |= 1 << oc_p
                cl_p: list[int] = []
                while cm_p:
                    bp2 = cm_p & -cm_p
                    cm_p ^= bp2
                    cp2 = bp2.bit_length() - 1
                    cl_p.append(cp2)
                    comp_barriers.setdefault(cp2, []).append(ei_p)
                ev_comps[ei_p] = cl_p
        cp_gate_evs[c] = evs_c
    rev_free_adj: list[list[int]] = [[] for _ in range(n_groups)]
    cp_neighbors: dict[int, list[int]] = {}

    def _add_dir_comp_edge(u_c: int, v_c: int) -> None:
        if not (0 <= u_c < n_groups and 0 <= v_c < n_groups) or u_c == v_c:
            return
        if (block_all_m >> v_c) & 1:
            return
        if v_c in comp_cp:
            lst = cp_neighbors.setdefault(u_c, [])
            if v_c not in lst:
                lst.append(v_c)
        else:
            if v_c not in free_adj[u_c]:
                free_adj[u_c].append(v_c)
                rev_free_adj[v_c].append(u_c)
    for u in range(n_groups):
        em = int(edges_arr[u])
        while em:
            b_v = em & -em
            em ^= b_v
            v = b_v.bit_length() - 1
            _add_dir_comp_edge(u, v)
    dwe_g = getattr(tower, "dynamic_walk_edges", None) or ()
    for u_d, d_list in enumerate(dwe_g):
        for nb_c, _g, _pos in d_list:
            _add_dir_comp_edge(u_d, int(nb_c))
    for p_src, p_dst in (getattr(tower, "portals", None) or {}).items():
        cs = tower.parts.get(p_src)
        cd = tower.parts.get(p_dst)
        if cs is not None and cd is not None:
            _add_dir_comp_edge(cs, cd)
    seed_t = int(target_comp)
    tm_s = int(target_comp)
    while tm_s:
        b_t = tm_s & -tm_s
        tm_s ^= b_t
        ct = b_t.bit_length() - 1
        for ei_t in comp_barriers.get(ct, ()):
            for nb_t in ev_comps.get(ei_t, ()):
                if tower.events[ei_t].kind not in ("monster", "door", "gauntlet", "breakable"):
                    seed_t |= 1 << nb_t
    for ei, ev in enumerate(tower.events):
        if not ((active_m >> ei) & 1):
            continue
        oc = tower.parts.get(ev.at)
        if oc is not None and (target_comp & (1 << oc)) and ev.kind not in ("monster", "door", "gauntlet", "breakable"):
            if ei < len(analysis.adj_origins):
                for cb, _p in analysis.adj_origins[ei]:
                    seed_t |= int(cb)
    INF = 10**6
    dist_f: dict[int, int] = {}
    ev_f: dict[int, int] = {}
    qf: deque[int] = deque()
    sm = int(start_vis)
    while sm:
        bs = sm & -sm
        sm ^= bs
        cs = bs.bit_length() - 1
        if cs < n_groups and cs not in dist_f:
            dist_f[cs] = 0
            qf.appendleft(cs)
    max_geodesic_hops = 18
    while qf:
        u = qf.popleft()
        du = dist_f[u]
        for v in free_adj[u]:
            if du < dist_f.get(v, INF):
                dist_f[v] = du
                qf.appendleft(v)
        if du >= max_geodesic_hops:
            continue
        nd = du + 1
        for ei in comp_barriers.get(u, ()):
            if nd < ev_f.get(ei, INF):
                ev_f[ei] = nd
                for v in ev_comps.get(ei, ()):
                    if nd < dist_f.get(v, INF):
                        dist_f[v] = nd
                        qf.append(v)
        for v_cp in cp_neighbors.get(u, ()):
            if nd < dist_f.get(v_cp, INF):
                dist_f[v_cp] = nd
                qf.append(v_cp)
            for ei_g in cp_gate_evs.get(v_cp, ()):
                if nd < ev_f.get(ei_g, INF):
                    ev_f[ei_g] = nd
    best_d = INF
    tm_chk = seed_t
    while tm_chk:
        bt = tm_chk & -tm_chk
        tm_chk ^= bt
        ct = bt.bit_length() - 1
        if ct in dist_f and dist_f[ct] < best_d:
            best_d = dist_f[ct]
    if best_d >= INF or best_d < int(min_best_d):
        return (0, 0, 0) if return_tight_doors else (0, 0)
    dist_b: dict[int, int] = {}
    ev_b: dict[int, int] = {}
    qb: deque[int] = deque()
    tm_b = seed_t
    while tm_b:
        bt = tm_b & -tm_b
        tm_b ^= bt
        ct = bt.bit_length() - 1
        if ct < n_groups and ct not in dist_b:
            dist_b[ct] = 0
            qb.appendleft(ct)
    rev_cp: dict[int, list[int]] = {}
    for u_c, v_list in cp_neighbors.items():
        for v_c in v_list:
            rev_cp.setdefault(v_c, []).append(u_c)
    while qb:
        v = qb.popleft()
        dv = dist_b[v]
        for u in rev_free_adj[v]:
            if dv < dist_b.get(u, INF):
                dist_b[u] = dv
                qb.appendleft(u)
        if dv >= best_d + 3:
            continue
        nd = dv + 1
        for ei in comp_barriers.get(v, ()):
            if nd < ev_b.get(ei, INF):
                ev_b[ei] = nd
                for u in ev_comps.get(ei, ()):
                    if nd < dist_b.get(u, INF):
                        dist_b[u] = nd
                        qb.append(u)
        if v in cp_gate_evs:
            for ei_g in cp_gate_evs[v]:
                if nd < ev_b.get(ei_g, INF):
                    ev_b[ei_g] = nd
                    for u_g in ev_comps.get(ei_g, ()):
                        if nd < dist_b.get(u_g, INF):
                            dist_b[u_g] = nd
                            qb.append(u_g)
            for u_prev in rev_cp.get(v, ()):
                if nd < dist_b.get(u_prev, INF):
                    dist_b[u_prev] = nd
                    qb.append(u_prev)
    geodesic_m = 0
    tight_doors_m = 0
    slack = best_d + 3
    for ei, df in ev_f.items():
        db = ev_b.get(ei, INF)
        # An event transitioned at forward step df and backward step db has total path df + db - 1.
        tot_d = df + db - 1
        if tot_d <= slack:
            geodesic_m |= 1 << ei
            if tower.events[ei].kind == "door":
                evs_c = ev_comps.get(ei, ())
                crossed_tight = False
                for u_c in evs_c:
                    df_u = dist_f.get(u_c, INF)
                    db_u = dist_b.get(u_c, INF)
                    if df_u >= INF:
                        continue
                    for v_c in evs_c:
                        if u_c == v_c:
                            continue
                        db_v = dist_b.get(v_c, INF)
                        if db_v < db_u and df_u + 1 + db_v <= best_d + 1:
                            crossed_tight = True
                            break
                    if crossed_tight:
                        break
                if not crossed_tight:
                    for v_cp, gate_list in cp_gate_evs.items():
                        if ei in gate_list:
                            db_v = dist_b.get(v_cp, INF)
                            for u_cp in rev_cp.get(v_cp, ()):
                                df_u = dist_f.get(u_cp, INF)
                                db_u = dist_b.get(u_cp, INF)
                                if db_v < db_u and df_u + 1 + db_v <= best_d + 1:
                                    crossed_tight = True
                                    break
                        if crossed_tight:
                            break
                if crossed_tight:
                    tight_doors_m |= 1 << ei
    for c_k, km in comp_key_pickups.items():
        if dist_f.get(c_k, INF) + dist_b.get(c_k, INF) <= slack:
            geodesic_m |= km
    if return_tight_doors:
        return geodesic_m, (geodesic_m & rare_doors_all), tight_doors_m
    return geodesic_m, (geodesic_m & rare_doors_all)

def _run_bottleneck_crucial_subgoals(
    stage_tower: StaticTowerIR,
    stage_analysis: TowerAnalysis,
    run_stage: StageMilestone,
    *,
    width: int,
    all_doors: frozenset[int],
    seeds: Sequence[Node],
    deadline: float,
    max_seeds: int = 10,
    verbose: bool = False,
) -> tuple[list[Node], list[Node], int]:
    """Topological barrier-guided crucial-asset sub-goal relay for bottleneck stages.

    Invoked only when a narrow stage fails and cannot bisect further. Discovers
    uncollected crucial assets on floors <= ``run_stage.max_floor`` (major equipment,
    rare keys, boss-multiplier relics), orders them by automatically inferred ATK
    barrier threshold, runs bounded barrier-guided sub-searches to acquire them,
    and retries ``run_stage.target_comp`` with barrier guidance.
    """
    if not seeds or run_stage.target_comp is None:
        return [], list(seeds), 0
    base_mask = (
        run_stage.allowed_event_mask
        if run_stage.allowed_event_mask is not None
        else stage_analysis.all_events_mask
    )
    done_any = 0
    done_all = (1 << len(stage_tower.events)) - 1 if seeds else 0
    for nd in seeds:
        d_i = int(nd.state.done)
        done_any |= d_i
        done_all &= d_i
    struct_prereq_m = _structural_prereq_event_mask(stage_tower, run_stage.max_floor)
    crucial_all_m = _crucial_item_event_mask(stage_tower)
    prereq_floors: set[int] = set()
    m_sp = (struct_prereq_m | crucial_all_m) & base_mask & ~done_all
    while m_sp:
        lsb = m_sp & -m_sp
        ei_sp = lsb.bit_length() - 1
        m_sp ^= lsb
        prereq_floors.add(int(stage_tower.events[ei_sp].at[0]))
    bn_portals = getattr(stage_tower, "portals", None) or {}
    for p_pos, p_pm in (getattr(stage_tower, "cell_prereqs", None) or {}).items():
        if p_pos in bn_portals and (int(p_pm) & ~done_any):
            if max(int(p_pos[0]), int(bn_portals[p_pos][0])) <= int(run_stage.max_floor):
                prereq_floors.add(int(p_pos[0]))
    for ei_rk, ev_rk in enumerate(stage_tower.events):
        if not ((base_mask >> ei_rk) & 1) or ((done_all >> ei_rk) & 1):
            continue
        if (ev_rk.kind == "key" and isinstance(ev_rk.value, int) and ev_rk.value >= 2) or (
            ev_rk.kind == "trade"
            and isinstance(ev_rk.value, tuple)
            and len(ev_rk.value) >= 7
            and bool(ev_rk.value[6])
            and any(int(k) >= 2 and int(q) > 0 for k, q in ev_rk.value[6])
        ):
            prereq_floors.add(int(ev_rk.at[0]))
    _bn_low_yk = (not run_stage.is_final) and any(
        len(getattr(nd.state, "keys", ()) or ()) > 0 and int(nd.state.keys[0]) <= 1
        for nd in seeds
    )
    if run_stage.max_floor >= 14 and not _bn_low_yk:
        win_lo = max(1, int(run_stage.max_floor) - 9)
        win_mask = struct_prereq_m & base_mask
        for ei, ev in enumerate(stage_tower.events):
            if not ((base_mask >> ei) & 1):
                continue
            if (
                int(ev.at[0]) >= win_lo
                or int(ev.at[0]) in prereq_floors
                or ev.kind in ("item", "pct_stat", "tool")
                or (ev.kind == "key" and isinstance(ev.value, int) and ev.value >= 1)
                or (
                    ev.kind == "trade"
                    and isinstance(ev.value, tuple)
                    and len(ev.value) >= 7
                    and bool(ev.value[6])
                    and any(int(k) >= 1 and int(q) > 0 for k, q in ev.value[6])
                )
                or (
                    ev.kind == "stat"
                    and isinstance(ev.value, tuple)
                    and len(ev.value) >= 2
                    and int(ev.value[1]) >= 10
                )
            ):
                win_mask |= 1 << ei
        if not win_mask:
            win_mask = base_mask
    else:
        win_mask = base_mask
    cross_m = int(getattr(stage_tower, "cross_event_mask", 0) or 0) | int(
        getattr(stage_tower, "magic_immune_mask", 0) or 0
    )
    has_red_key = any(len(getattr(nd.state, "keys", ()) or ()) >= 3 and int(nd.state.keys[2]) > 0 for nd in seeds)
    cur_atk = max(int(nd.state.attack) for nd in seeds)
    # Map group bit -> cell_prereqs mask so remote-switch gates expose their sentry barrier events.
    comp_cell_prereq: dict[int, int] = {}
    for c_pos, c_pm in (getattr(stage_tower, "cell_prereqs", None) or {}).items():
        c_cid = stage_tower.parts.get(c_pos)
        if c_cid is not None and c_pm:
            comp_cell_prereq[c_cid] = comp_cell_prereq.get(c_cid, 0) | int(c_pm)
    raw_ev_prereq = getattr(stage_tower, "event_prereqs", None) or {}
    ev_prereq_map: dict[int, int] = {}
    for _pe_k, _pe_v in raw_ev_prereq.items():
        _closed = int(_pe_v)
        _q_pe = _closed
        while _q_pe:
            _lsb = _q_pe & -_q_pe
            _q_pe ^= _lsb
            _sub = int(raw_ev_prereq.get(_lsb.bit_length() - 1, 0))
            _new_pe = _sub & ~_closed
            if _new_pe:
                _closed |= _new_pe
                _q_pe |= _new_pe
        ev_prereq_map[int(_pe_k)] = _closed
    ev_forbid_map = getattr(stage_tower, "event_forbid_prereqs", None) or {}
    # Discover uncollected crucial assets on floors <= run_stage.max_floor.
    sp_map_bn = getattr(stage_tower, "spatial_tool_by_slot", None) or {}
    sp_slots = set(sp_map_bn.keys())
    brk_slots_bn = {int(sl) for sl, spec in sp_map_bn.items() if hasattr(spec, "target_filter")}
    fly_specs_bn = tuple(
        (int(sl), spec)
        for sl, spec in sp_map_bn.items()
        if hasattr(spec, "mode") and getattr(spec, "mode", "") in ("up", "down")
    )
    brk_by_flt_bn = getattr(stage_tower, "breakable_by_filter", None) or {}
    brk_fl_flt_bn = getattr(stage_tower, "breakable_by_floor_filter", None) or {}
    trade_tools = getattr(stage_tower, "trade_tool_deltas", None) or {}
    cmut_map_bn = getattr(stage_tower, "conditional_enemy_mutations", None) or {}
    atk_rules_bn = getattr(stage_tower, "atk_double_rules", ()) or ()
    floors_seq_bn = _floor_sequence(stage_tower)
    fl_pos_idx_bn = {fl: idx for idx, fl in enumerate(floors_seq_bn)}

    def _hero_atk_mult_vs(ei_m: int, done_m: int) -> int:
        mult = 1
        if atk_rules_bn:
            ebit_m = 1 << ei_m
            for r_im, r_tm in atk_rules_bn:
                if (done_m & r_im) and (ebit_m & r_tm):
                    mult *= 2
        return mult

    def _achievable_monster_barrier(
        ei_m: int, done_any_m: int, done_inter_m: int
    ) -> tuple[tuple, int, int, int]:
        """Return (eff_enemy_tuple, hero_req_def, cm_req_mask, cm_forb_mask)."""
        ev_m = stage_tower.events[ei_m]
        raw_val = ev_m.value
        best_val = raw_val
        cm_req_out = 0
        cm_forb_out = 0
        for req_cm, forb_cm, weak_val in cmut_map_bn.get(ei_m, ()):
            if forb_cm and (done_inter_m & int(forb_cm)) != 0:
                continue
            if int(weak_val[2]) < int(best_val[2]) or int(weak_val[0]) < int(best_val[0]):
                best_val = weak_val
                cm_req_out = int(req_cm)
                cm_forb_out = int(forb_cm)
        mult_m = _hero_atk_mult_vs(ei_m, done_any_m)
        eff_def_hero = int(best_val[2]) // mult_m
        return best_val, eff_def_hero, cm_req_out, cm_forb_out

    def _held_breakable_masks(seed_pool: Sequence[Node], target_fl: int | None = None) -> tuple[int, int]:
        """Return (all_held_brk_mask, scoped_held_brk_mask_for_wide_pass)."""
        full_held = 0
        scoped_held = 0
        for sl in brk_slots_bn:
            if any(
                sl < len(getattr(nd.state, "tools", ()) or ()) and int(nd.state.tools[sl]) > 0
                for nd in seed_pool
            ):
                spec = sp_map_bn[sl]
                flt = spec.target_filter
                flt_m = int(brk_by_flt_bn.get(flt, 0))
                full_held |= flt_m
                if getattr(spec, "reusable", False):
                    scoped_held |= flt_m
                elif target_fl is not None:
                    scoped_held |= int(brk_fl_flt_bn.get((int(target_fl), flt), 0))
        return full_held, scoped_held

    def _discover_wave_candidates(seed_pool: Sequence[Node]) -> list[tuple[int, int, int, int, int, int]]:
        w_done_any = 0
        w_done_all = (1 << len(stage_tower.events)) - 1
        cur_rc = 0
        for nd in seed_pool:
            d_i = int(nd.state.done)
            w_done_any |= d_i
            w_done_all &= d_i
            _, rc_i, _ = stage_analysis.init_reach(d_i, nd.state.at, getattr(nd.state, "snipe_pos", ()))
            cur_rc |= int(rc_i)
        w_has_red = any(
            len(getattr(nd.state, "keys", ()) or ()) >= 3 and int(nd.state.keys[2]) > 0
            for nd in seed_pool
        )
        w_has_blue = any(
            len(getattr(nd.state, "keys", ()) or ()) >= 2 and int(nd.state.keys[1]) > 0
            for nd in seed_pool
        )
        w_max_keys = tuple(
            max(( int(nd.state.keys[c]) for nd in seed_pool if c < len(getattr(nd.state, "keys", ()) or ())),
                default=0,
            )
            for c in range(3)
        )
        w_cur_atk = max(int(nd.state.attack) for nd in seed_pool)
        w_cur_hp = max(int(nd.state.hp) for nd in seed_pool)
        w_cur_gold = max(int(getattr(nd.state, "gold", 0)) for nd in seed_pool)
        held_brk_all, _ = _held_breakable_masks(seed_pool)
        unheld_brk_all = int(getattr(stage_tower, "breakable_mask", 0) or 0) & ~(held_brk_all | w_done_any)
        reach_m = int(base_mask) & ~unheld_brk_all
        vis_w, rc_w, _ = stage_analysis.init_reach(reach_m, seed_pool[0].state.at)
        # Also include chambers reachable via held upFly/downFly that either have a static return
        # path back to vis_w OR have paired complementary fly tools (up+down) for symmetric return.
        held_fly_modes = {
            spec.mode
            for sl, spec in fly_specs_bn
            if any(sl < len(getattr(nd.state, "tools", ()) or ()) and int(nd.state.tools[sl]) > 0 for nd in seed_pool)
        }
        has_paired_fly = ("up" in held_fly_modes) and ("down" in held_fly_modes)
        fly_bypass_vis = 0
        if held_fly_modes:
            fly_blk = getattr(stage_tower, "fly_blocked_cells", frozenset()) or frozenset()
            base_vis_w = vis_w
            fly_return_gids = 0
            if getattr(stage_tower, "fly_edges", None):
                for f_src, f_targets in stage_tower.fly_edges.items():
                    f_sgid = stage_tower.parts.get(f_src)
                    if f_sgid is None:
                        continue
                    for f_dst, f_req, f_any in f_targets:
                        f_dgid = stage_tower.parts.get(f_dst)
                        if f_dgid is None or not ((base_vis_w >> f_dgid) & 1):
                            continue
                        if (w_done_any & int(f_req)) == int(f_req) and (not f_any or (w_done_any & int(f_any)) != 0):
                            fly_return_gids |= 1 << f_sgid
                            break
            for c_pos, c_gid in stage_tower.parts.items():
                if not ((base_vis_w >> c_gid) & 1):
                    continue
                fl_i = fl_pos_idx_bn.get(c_pos[0])
                if fl_i is None:
                    continue
                for f_mode, df in (("up", 1), ("down", -1)):
                    if f_mode not in held_fly_modes:
                        continue
                    nfl_i = fl_i + df
                    if not (0 <= nfl_i < len(floors_seq_bn)):
                        continue
                    dest_pos = (floors_seq_bn[nfl_i], c_pos[1], c_pos[2])
                    if dest_pos in fly_blk or dest_pos not in stage_tower.parts:
                        continue
                    if dest_pos in stage_tower.event_at and not ((reach_m >> stage_tower.event_at[dest_pos]) & 1):
                        continue
                    v_land, rc_land, _ = stage_analysis.init_reach(reach_m, dest_pos)
                    if has_paired_fly or (v_land & base_vis_w) or (v_land & fly_return_gids):
                        vis_w |= v_land
                        rc_w |= rc_land
                        fly_bypass_vis |= (v_land & ~base_vis_w)
        shop_prereq_m = 0
        if getattr(stage_tower, "shops", None) and getattr(stage_tower, "cell_prereqs", None):
            _shop_fls = {
                int(getattr(_sh_w, "at", (0,))[0])
                for _sh_w in stage_tower.shops
                if int(getattr(_sh_w, "counter_id", -1)) >= 0
                and int(getattr(_sh_w, "at", (0,))[0]) <= run_stage.max_floor
            }
            if _shop_fls:
                for _cp_p, _cp_m in stage_tower.cell_prereqs.items():
                    if int(_cp_p[0]) in _shop_fls and _cp_m and not (_cp_m & w_done_any) and int(_cp_m).bit_count() == 1:
                        shop_prereq_m |= int(_cp_m)
        w_done_skip = int(seed_pool[0].state.done) if (run_stage.is_final and seed_pool) else w_done_any
        w_cands: list[tuple[int, int, int, int, int, int]] = []
        for ei, ev in enumerate(stage_tower.events):
            if not ((base_mask >> ei) & 1) or ((w_done_skip >> ei) & 1):
                continue
            is_cross = bool((cross_m >> ei) & 1) or (
                ev.kind == "item" and ev.value != "fly"
            ) or ev.kind == "pct_stat"
            is_prereq = bool(((struct_prereq_m | shop_prereq_m) >> ei) & 1)
            is_red = (not w_has_red) and (
                (ev.kind == "key" and isinstance(ev.value, int) and ev.value >= 2)
                or (
                    ev.kind == "trade"
                    and isinstance(ev.value, tuple)
                    and len(ev.value) >= 7
                    and bool(ev.value[6])
                    and any(int(k) >= 2 and int(q) > 0 for k, q in ev.value[6])
                )
            )
            is_blue = (not w_has_blue) and run_stage.is_final and (
                (ev.kind == "key" and isinstance(ev.value, int) and ev.value == 1)
                or (
                    ev.kind == "trade"
                    and isinstance(ev.value, tuple)
                    and len(ev.value) >= 7
                    and bool(ev.value[6])
                    and any(int(k) == 1 and int(q) > 0 for k, q in ev.value[6])
                )
            )
            is_spatial_tool = (
                ev.kind == "tool"
                and (
                    not sp_slots
                    or (isinstance(ev.value, tuple) and len(ev.value) >= 1 and int(ev.value[0]) in sp_slots)
                )
            ) or (ev.kind == "trade" and ev.at in trade_tools)
            is_equip = (
                ev.kind == "stat"
                and isinstance(ev.value, tuple)
                and len(ev.value) >= 2
                and 20 <= int(ev.value[1]) <= 120
            )
            if not (is_cross or is_prereq or is_red or is_blue or is_equip or is_spatial_tool):
                continue
            cid = stage_tower.parts.get(ev.at)
            if cid is not None:
                t_comp = 1 << cid
            else:
                adj_list = (stage_analysis.adj_origins[ei] if ei < len(stage_analysis.adj_origins) else ())
                t_comp = 0
                for gbit, _orig in adj_list:
                    t_comp |= int(gbit)
                if not t_comp:
                    continue
            if not (vis_w & t_comp) and not (rc_w & (1 << ei)):
                continue
            raw_forb = int(ev_forbid_map.get(ei, 0))
            if raw_forb and all((int(nd.state.done) & raw_forb) != 0 for nd in seed_pool):
                continue
            raw_ev_req = int(ev_prereq_map.get(ei, 0)) & ~w_done_any
            impossible_req = False
            cm_extra_req = 0
            req_need_atk = 0
            rm_chk = raw_ev_req
            atk_margin = max(35, int(w_cur_atk * 0.50))
            while rm_chk:
                lsb = rm_chk & -rm_chk
                rm_ei = lsb.bit_length() - 1
                rm_chk ^= lsb
                rm_ev = stage_tower.events[rm_ei]
                if rm_ev.kind == "monster" and isinstance(rm_ev.value, tuple) and len(rm_ev.value) >= 3:
                    _bval, eff_def_h, cm_r, _cm_f = _achievable_monster_barrier(rm_ei, w_done_any, w_done_all)
                    rm_mult = max(1, int(_hero_atk_mult_vs(rm_ei, w_done_any)))
                    rm_def = eff_def_h // rm_mult
                    if rm_def > w_cur_atk + atk_margin:
                        impossible_req = True
                        break
                    if rm_def >= w_cur_atk:
                        req_need_atk = max(req_need_atk, rm_def + 1)
                    if cm_r:
                        cm_extra_req |= cm_r
            if impossible_req:
                continue
            extra_h1 = int(ev_prereq_map.get(ei, 0)) | cm_extra_req
            tm = t_comp
            while tm:
                lsb = tm & -tm
                tc_id = lsb.bit_length() - 1
                tm ^= lsb
                extra_h1 |= comp_cell_prereq.get(tc_id, 0)
            if not extra_h1 and stage_tower.cell_prereqs:
                _fl0, _x0, _y0 = ev.at
                _nrs = [int(stage_tower.cell_prereqs.get(_np, 0)) | ((1 << stage_tower.event_at[_np]) if _np in stage_tower.event_at else 0) for _dx, _dy in ((1, 0), (-1, 0), (0, 1), (0, -1)) if (_np := (_fl0, _x0 + _dx, _y0 + _dy)) in stage_tower.parts]
                if _nrs:
                    _cnr = _nrs[0]
                    for _nr in _nrs[1:]: _cnr &= _nr
                    extra_h1 |= _cnr
            extra_h1 &= win_mask
            h1, _h2, _raw_h1_defs = _compute_target_barrier_masks(
                stage_tower, stage_analysis, t_comp, win_mask, max_hops=2
            )
            h1 |= extra_h1
            if not h1 and not is_prereq and not (vis_w & t_comp):
                continue
            h1_defs: list[int] = []
            h1_mon_min_losses: list[int] = []
            req_hp_gated = False
            req_severe_hp_gated = False
            hard_req_m = raw_ev_req | extra_h1
            hm_d = h1 & ~w_done_skip
            while hm_d:
                lsb = hm_d & -hm_d
                d_ei = lsb.bit_length() - 1
                hm_d ^= lsb
                d_ev = stage_tower.events[d_ei]
                if d_ev.kind == "monster" and isinstance(d_ev.value, tuple) and len(d_ev.value) >= 3:
                    bv_d, ed_h, _cr_d, _cf_d = _achievable_monster_barrier(d_ei, w_done_any, w_done_all)
                    d_mult = max(1, int(_hero_atk_mult_vs(d_ei, w_done_any)))
                    h1_defs.append(ed_h // d_mult)
                    best_d_loss: int | None = None
                    for nd_l in seed_pool:
                        sl_s = nd_l.state
                        eff_a_l = int(sl_s.attack) * _hero_atk_mult_vs(d_ei, int(sl_s.done))
                        dl = stage_tower.battle_loss(
                            bv_d,
                            eff_a_l,
                            int(sl_s.defense),
                            int(getattr(sl_s, "ward", 0)),
                            hero_hp=max(int(sl_s.hp), 10000),
                            hatred=int(getattr(sl_s, "hatred", 0)),
                        )
                        if dl is not None and (best_d_loss is None or int(dl) < best_d_loss):
                            best_d_loss = int(dl)
                    if best_d_loss is not None:
                        h1_mon_min_losses.append(best_d_loss)
                    if (hard_req_m >> d_ei) & 1:
                        if best_d_loss is None or best_d_loss >= w_cur_hp:
                            req_hp_gated = True
                        if best_d_loss is None or best_d_loss > max(w_cur_hp * 4, 2000):
                            req_severe_hp_gated = True
            has_non_mon_h1 = bool(fly_bypass_vis & t_comp)
            hm_chk = h1 & ~w_done_any
            while hm_chk and not has_non_mon_h1:
                lsb = hm_chk & -hm_chk
                hm_ei = lsb.bit_length() - 1
                hm_chk ^= lsb
                hm_ev_chk = stage_tower.events[hm_ei]
                if hm_ev_chk.kind == "door":
                    if not (isinstance(hm_ev_chk.value, int) and hm_ev_chk.value >= 2 and not w_has_red):
                        has_non_mon_h1 = True
                        break
            all_h1_atk_gated = bool(h1_defs) and not has_non_mon_h1 and min(h1_defs) >= w_cur_atk
            if all_h1_atk_gated and min(h1_defs) > w_cur_atk + atk_margin:
                continue
            h1_need_atk = (min(h1_defs) + 1) if all_h1_atk_gated else 0
            need_atk = max(req_need_atk, h1_need_atk)
            gold_gated = (
                ev.kind == "trade"
                and isinstance(ev.value, tuple)
                and len(ev.value) >= 2
                and ev.value[0] == "gold"
                and int(ev.value[1]) > w_cur_gold
            )
            min_h1_loss = min(h1_mon_min_losses) if h1_mon_min_losses else 0
            hp_gated = req_hp_gated or (bool(h1_mon_min_losses) and not has_non_mon_h1 and min_h1_loss >= w_cur_hp)
            severe_hp_gated = req_severe_hp_gated or (
                bool(h1_mon_min_losses) and not has_non_mon_h1 and min_h1_loss > max(w_cur_hp * 4, 2000)
            )
            loss_gap = max(0, min_h1_loss - w_cur_hp) if (bool(h1_mon_min_losses) and not has_non_mon_h1) else 0
            h1_rem = h1 & ~w_done_any
            rare_door_gated = False
            if h1_rem and not bool(fly_bypass_vis & t_comp):
                has_unheld_rare_door = False
                has_free_h1_alt = False
                hm_dr = h1_rem
                while hm_dr:
                    lsb = hm_dr & -hm_dr
                    dr_ei = lsb.bit_length() - 1
                    hm_dr ^= lsb
                    dr_ev = stage_tower.events[dr_ei]
                    if dr_ev.kind == "door" and isinstance(dr_ev.value, int):
                        kc = int(dr_ev.value)
                        if kc in (1, 2) and w_max_keys[kc] == 0:
                            has_unheld_rare_door = True
                        elif kc < 3 and w_max_keys[kc] > 0:
                            has_free_h1_alt = True
                    elif dr_ev.kind != "door" and not ((extra_h1 >> dr_ei) & 1):
                        has_free_h1_alt = True
                if has_unheld_rare_door and not has_free_h1_alt:
                    rare_door_gated = True
            gate_rank = (
                3
                if (need_atk > w_cur_atk or rare_door_gated or severe_hp_gated)
                else (2 if gold_gated else (1 if hp_gated else 0))
            )
            req_cnt = int(raw_ev_req).bit_count() if raw_ev_req else 0
            direct_unblocked = bool((cur_rc >> ei) & 1) and not raw_ev_req
            if direct_unblocked:
                immediate_rank = 0
            elif h1_rem and (h1_rem & cur_rc) and req_cnt <= 1:
                immediate_rank = 1
            elif h1_rem and req_cnt <= 3:
                immediate_rank = 2
            else:
                immediate_rank = 3
            kind_rank = 0 if (is_equip or is_spatial_tool) else (1 if (is_cross or is_prereq) else 2)
            w_cands.append((gate_rank * 4 + immediate_rank, need_atk, loss_gap, kind_rank, ei, t_comp, extra_h1))
        w_cands.sort()
        dedup_w: list[tuple[int, int, int, int, int, int]] = []
        seen_fl_k: set[tuple[int, int]] = set()
        for g_r, na_r, _lg_r, kr_r, c_ei, tc_r, eh_r in w_cands:
            fl_kr = (int(stage_tower.events[c_ei].at[0]), kr_r)
            if kr_r == 2 and fl_kr in seen_fl_k:
                continue
            seen_fl_k.add(fl_kr)
            dedup_w.append((g_r, na_r, kr_r, c_ei, tc_r, eh_r))
        return dedup_w
    candidates = _discover_wave_candidates(seeds)
    infl_r = _analyze_shared_counter_inflation(stage_tower, run_stage.max_floor)
    bn_max_ratio = max((r for r, _ in infl_r.values()), default=1.0)
    base_bn_cap = 3 if bn_max_ratio >= 3.5 else (7 if bn_max_ratio >= 2.0 else None)
    min_seed_sc = min((sum(int(c) for c in (getattr(nd.state, "shop_counts", ()) or ())) for nd in seeds), default=0)
    bn_abs_cap: int | None = None if (run_stage.is_final or base_bn_cap is None) else max(base_bn_cap, (min_seed_sc + 3) if bn_max_ratio >= 3.5 else (min_seed_sc + 4))
    crucial_m = _crucial_item_event_mask(stage_tower) | struct_prereq_m
    escape_check = _make_topological_escape_checker(
        stage_tower, stage_analysis, run_stage.target_comp, base_mask, safe_seeds=seeds
    )
    beam_escape_acc = getattr(escape_check, "beam_accept", escape_check)
    cur_seeds = list(seeds)
    expanded = 0

    def _run_barrier_pass(
        target_comp: int,
        budget_sec: float,
        *,
        atk_mult: float,
        def_mult: float,
        div_mode: int,
        allow_hp: bool = False,
        stop_first: bool = True,
        need_atk_w: float = 420.0,
        abs_buy_cap: int | None = None,
        extra_h1: int = 0,
        target_ei: int | None = None,
        min_keys: int = 0,
        extra_out: list[Node] | None = None,
    ) -> Node | None:
        nonlocal expanded
        now = perf_counter()
        rem = deadline - now
        if rem <= 0.5:
            return None
        pass_deadline = min(deadline, now + min(budget_sec, rem))
        forb_target_m = int(ev_forbid_map.get(target_ei, 0)) if target_ei is not None else 0
        req_target_m = (
            ((1 << int(target_ei)) | int(ev_prereq_map.get(target_ei, 0)))
            if target_ei is not None
            else 0
        )
        chain_anchor_only = (
            run_stage.is_final
            and bool(acquired_powerups)
            and target_ei is not None
            and len(cur_seeds) > 1
            and any(((int(nd.state.done) >> int(target_ei)) & 1) for nd in cur_seeds[1:])
        )
        seed_src = [cur_seeds[0]] if chain_anchor_only else cur_seeds
        pass_seeds = [
            nd for nd in seed_src
            if (not forb_target_m or (int(nd.state.done) & forb_target_m) == 0)
            and (target_ei is None or not ((int(nd.state.done) >> int(target_ei)) & 1))
        ]
        if not pass_seeds:
            return None
        c_atk = max(int(nd.state.attack) for nd in pass_seeds)
        max_cur_hp = max(int(nd.state.hp) for nd in pass_seeds)
        max_cur_gold = max(int(getattr(nd.state, "gold", 0)) for nd in pass_seeds)
        cur_done_any = 0
        cur_done_inter_pre = (1 << len(stage_tower.events)) - 1
        for nd in pass_seeds:
            cur_done_any |= int(nd.state.done)
            cur_done_inter_pre &= int(nd.state.done)
        # Propagate conditional_enemy_mutations (e.g. seal-weakened boss prerequisites & forbidden
        # corner guards) whenever a required barrier monster is unbeatable in its unweakened form.
        req_scan_m = req_target_m & ~cur_done_any
        while req_scan_m:
            lsb_rs = req_scan_m & -req_scan_m
            rs_ei = lsb_rs.bit_length() - 1
            req_scan_m ^= lsb_rs
            rs_ev = stage_tower.events[rs_ei]
            if rs_ev.kind == "monster" and isinstance(rs_ev.value, tuple) and len(rs_ev.value) >= 3:
                _bv_rs, _ed_rs, cm_req_rs, cm_forb_rs = _achievable_monster_barrier(
                    rs_ei, cur_done_any, cur_done_inter_pre
                )
                if cm_req_rs and int(rs_ev.value[2]) > c_atk + 35:
                    req_target_m |= cm_req_rs
                    extra_h1 |= cm_req_rs
                    forb_target_m |= cm_forb_rs
        bar_win_mask = win_mask & ~forb_target_m
        h1, h2, _raw_b_defs = _compute_target_barrier_masks(
            stage_tower, stage_analysis, target_comp, bar_win_mask, max_hops=2
        )
        eh_h1_mask = 0
        if extra_h1:
            eh_masked = extra_h1 & bar_win_mask
            h1 |= eh_masked
            eh = eh_masked
            eh_comp = 0
            while eh:
                lsb = eh & -eh
                eh_ei = lsb.bit_length() - 1
                eh ^= lsb
                if not ((cur_done_any >> eh_ei) & 1):
                    eh_ev = stage_tower.events[eh_ei]
                    ec = stage_tower.parts.get(eh_ev.at)
                    if ec is not None:
                        eh_comp |= 1 << ec
                    if eh_ei < len(stage_analysis.adj_origins):
                        for gb_eh, _ in stage_analysis.adj_origins[eh_ei]:
                            eh_comp |= int(gb_eh)
            if eh_comp:
                eh_h1, eh_h2, _eh_defs = _compute_target_barrier_masks(
                    stage_tower, stage_analysis, eh_comp, bar_win_mask, max_hops=1
                )
                eh_h1_mask = eh_h1
                h1 |= eh_h1
                h2 |= eh_h2 & ~h1
        h1_defs: list[int] = []
        hm_bd = h1 & ~cur_done_any
        while hm_bd:
            lsb_bd = hm_bd & -hm_bd
            bd_ei = lsb_bd.bit_length() - 1
            hm_bd ^= lsb_bd
            bd_ev = stage_tower.events[bd_ei]
            if bd_ev.kind == "monster" and isinstance(bd_ev.value, tuple) and len(bd_ev.value) >= 3:
                _bv_bd, ed_bd, _cr_bd, _cf_bd = _achievable_monster_barrier(bd_ei, cur_done_any, cur_done_inter_pre)
                bd_mult = max(1, int(_hero_atk_mult_vs(bd_ei, cur_done_any)))
                h1_defs.append(ed_bd // bd_mult)
        unk = [d for d in h1_defs if d >= c_atk and d <= c_atk + 35]
        need_atk = (min(unk) + 1) if unk else 0
        def _seed_ev_loss(s, hm_ei: int) -> int | None:
            hm_ev = stage_tower.events[hm_ei]
            s_atk = int(s.attack)
            s_def = int(s.defense)
            s_ward = int(getattr(s, "ward", 0))
            s_hat = int(getattr(s, "hatred", 0))
            s_done = int(s.done)
            if hm_ev.kind == "gauntlet" and isinstance(hm_ev.value, tuple):
                tot = 0
                for g_en in hm_ev.value:
                    gl = stage_tower.battle_loss(
                        g_en,
                        s_atk,
                        s_def,
                        s_ward,
                        hero_hp=max(int(s.hp), 10000),
                        hatred=s_hat,
                    )
                    if gl is None:
                        return None
                    tot += int(gl)
                    if stage_tower.uses_hatred_state:
                        s_hat += stage_tower.hatred_step
                return tot
            if hm_ev.kind == "monster" and isinstance(hm_ev.value, tuple):
                cm_extra_loss = 0
                if stage_tower.conditional_enemy_mutations and hm_ei in cmut_map_bn:
                    m_val, _ed_l, cm_r_l, cm_f_l = _achievable_monster_barrier(hm_ei, s_done | cur_done_any, s_done)
                    if cm_r_l and (s_done & cm_f_l) == 0:
                        rem_cm = cm_r_l & ~s_done
                        while rem_cm:
                            lsb_cm = rem_cm & -rem_cm
                            cm_ei = lsb_cm.bit_length() - 1
                            rem_cm ^= lsb_cm
                            sub_l = _seed_ev_loss(s, cm_ei)
                            if sub_l is None:
                                return None
                            cm_extra_loss += int(sub_l)
                elif stage_tower.enemy_mutations or stage_tower.conditional_enemy_mutations:
                    m_val = stage_tower.effective_enemy(hm_ei, s_done)
                else:
                    m_val = hm_ev.value
                eff_a = s_atk * _hero_atk_mult_vs(hm_ei, s_done)
                ml = stage_tower.battle_loss(
                    m_val,
                    eff_a,
                    s_def,
                    s_ward,
                    hero_hp=max(int(s.hp), 10000),
                    hatred=s_hat,
                )
                return (int(ml) + cm_extra_loss) if ml is not None else None
            return None
        max_h1_loss = 0
        h1_hp_mask = 0
        has_low_loss_combat_h1 = False
        has_gauntlet_high_loss = False
        hm_hp = h1 & ~cur_done_any
        is_final_goal_pass = bool(run_stage.is_final and target_ei is None)
        hp_loss_cap = (max(max_cur_hp * 18, 65000) if is_final_goal_pass else max(max_cur_hp * 6, 12000))
        while hm_hp:
            lsb = hm_hp & -hm_hp
            hm_ei = lsb.bit_length() - 1
            hm_hp ^= lsb
            hm_ev = stage_tower.events[hm_ei]
            if hm_ev.kind not in ("gauntlet", "monster"):
                continue
            ev_losses = [lv for lv in (_seed_ev_loss(nd.state, hm_ei) for nd in pass_seeds) if lv is not None]
            if not ev_losses:
                continue
            min_lv = min(ev_losses)
            if min_lv < max_cur_hp:
                if hm_ev.kind == "monster":
                    has_low_loss_combat_h1 = True
            elif min_lv <= hp_loss_cap:
                if hm_ev.kind == "gauntlet":
                    has_gauntlet_high_loss = True
                if min_lv > max_h1_loss:
                    max_h1_loss = min_lv
                h1_hp_mask |= lsb
        need_hp = (
            (max_h1_loss + 1)
            if (
                max_h1_loss >= max_cur_hp
                and not getattr(stage_analysis, "has_hp_punish", False)
                and (has_gauntlet_high_loss or not has_low_loss_combat_h1)
            )
            else 0
        )
        if req_target_m:
            _req_mon_eis: list[int] = []
            _rm_hp = req_target_m & ~cur_done_any
            while _rm_hp:
                _lsb_r = _rm_hp & -_rm_hp
                _rei = _lsb_r.bit_length() - 1
                _rm_hp ^= _lsb_r
                if stage_tower.events[_rei].kind in ("monster", "gauntlet"):
                    _req_mon_eis.append(_rei)
            if _req_mon_eis:
                for _nd_rh in pass_seeds:
                    _st_rh = _nd_rh.state
                    _tot_r_loss = 0
                    for _rei in _req_mon_eis:
                        if (int(_st_rh.done) >> _rei) & 1:
                            continue
                        _lv_r = _seed_ev_loss(_st_rh, _rei)
                        if _lv_r is None:
                            continue
                        _tot_r_loss += int(_lv_r)
                    if _tot_r_loss >= int(_st_rh.hp) and _tot_r_loss <= hp_loss_cap:
                        need_hp = max(need_hp, _tot_r_loss + 1)
        _tl_high_loss = False
        _tl_trig_m = 0
        _tl_mon_eis: list[int] = []
        if target_ei is not None and getattr(stage_tower, "temp_cell_locks", None):
            _tl_probe_m = req_target_m | h1 | h2
            _t_fl = int(stage_tower.events[int(target_ei)].at[0])
            for _tl_pos, (_tl_trig, _tl_rel) in stage_tower.temp_cell_locks.items():
                _tl_rel_rem = int(_tl_rel) & ~cur_done_any
                if not ((_tl_trig & _tl_probe_m) or int(_tl_pos[0]) == _t_fl) or not _tl_rel_rem:
                    continue
                _tl_worst, _tl_impass, _rm_tl, _cur_tl_m = 0, False, _tl_rel_rem, []
                while _rm_tl:
                    _lsb_t = _rm_tl & -_rm_tl
                    _tei = _lsb_t.bit_length() - 1
                    _rm_tl ^= _lsb_t
                    if stage_tower.events[_tei].kind not in ("monster", "gauntlet"):
                        continue
                    _cur_tl_m.append(_tei)
                    _lvs = [lv for lv in (_seed_ev_loss(nd.state, _tei) for nd in pass_seeds) if lv is not None]
                    if not _lvs:
                        _tl_impass = True
                        break
                    _tl_worst += min(_lvs)
                if _tl_impass or _tl_worst >= max_cur_hp:
                    _tl_high_loss = True
                    _tl_trig_m |= int(_tl_trig) & ~cur_done_any
                    _tl_mon_eis.extend(_cur_tl_m)
        if _tl_high_loss and need_atk <= c_atk:
            _tl_req_a = c_atk + 10
            if _tl_mon_eis and pass_seeds:
                _ref_st = max(pass_seeds, key=lambda n: int(n.state.hp)).state
                _ref_d, _ref_hp = int(_ref_st.defense), max(int(_ref_st.hp), 1)
                _tl_vs = [stage_tower.effective_enemy(e, cur_done_any) if getattr(stage_tower, "enemy_mutations", None) else stage_tower.events[e].value for e in _tl_mon_eis]
                for _ca in range(c_atk + 1, c_atk + 45):
                    if all(_ca > int(v[2]) for v in _tl_vs) and sum(max(0, (int(v[0]) + _ca - int(v[2]) - 1) // (_ca - int(v[2])) - 1) * max(0, int(v[1]) - _ref_d) for v in _tl_vs) < _ref_hp:
                        _tl_req_a = max(_tl_req_a, _ca)
                        break
            need_atk = max(need_atk, _tl_req_a)
        def _next_shop_gold_cost(attr_name: str, need_v: int, cur_fn, multi: bool = False) -> int:
            if need_v <= 0 or not getattr(stage_tower, "shops", None):
                return 0
            costs: list[int] = []
            for _nd_sh in pass_seeds:
                _cur_v = int(cur_fn(_nd_sh.state))
                if _cur_v >= need_v:
                    continue
                _sc_sh = getattr(_nd_sh.state, "shop_counts", ()) or ()
                for _sh_h in stage_tower.shops:
                    if getattr(_sh_h, "currency", "") != "gold" or int(getattr(_sh_h, "at", (0,))[0]) > run_stage.max_floor:
                        continue
                    _opts = [o for o in (getattr(_sh_h, "options", ()) or ()) if int(getattr(o, attr_name, 0)) > 0]
                    if not _opts:
                        continue
                    _g_max = max(int(getattr(o, attr_name, 0)) for o in _opts)
                    _nb = min(4, max(1, (need_v - _cur_v + _g_max - 1) // _g_max)) if multi else 1
                    _pr_h = getattr(_sh_h, "pricing", ()) or ()
                    _cid_h = int(getattr(_sh_h, "counter_id", -1))
                    _cnt_h = int(_sc_sh[_cid_h]) if (0 <= _cid_h < len(_sc_sh)) else 0
                    if _pr_h and _pr_h[0] == "quadratic" and len(_pr_h) >= 3:
                        _c_h = sum(int(_pr_h[1]) + int(_pr_h[2]) * _k * (_k + 1) // 2 for _k in range(_cnt_h, _cnt_h + _nb))
                    elif _pr_h and _pr_h[0] == "linear" and len(_pr_h) >= 3:
                        _c_h = sum(int(_pr_h[1]) + int(_pr_h[2]) * _k for _k in range(_cnt_h, _cnt_h + _nb))
                    else:
                        _oc = [int(getattr(o, "cost", 0)) for o in _opts if getattr(o, "cost", None) is not None]
                        _c_h = (min(_oc) * _nb) if _oc else 0
                    if _c_h > 0:
                        costs.append(_c_h)
            return min(costs) if costs else 0
        hp_shop_gold_need = _next_shop_gold_cost("hp", need_hp if allow_hp else 0, lambda s: int(s.hp))
        target_fl_bn = int(stage_tower.events[int(target_ei)].at[0]) if target_ei is not None else None
        held_brk_full, held_brk_scoped = _held_breakable_masks(pass_seeds, target_fl=target_fl_bn)
        brk_m = int(getattr(stage_tower, "breakable_mask", 0) or 0)
        unheld_brk_full = brk_m & ~held_brk_full
        unheld_brk_wide = brk_m & ~held_brk_scoped
        no_brk_allowed = (int(base_mask) & ~unheld_brk_full) & ~forb_target_m
        start_vis_bn = 0
        start_vis_inter: int | None = None
        cur_done_inter = (1 << len(stage_tower.events)) - 1
        for nd_sv in pass_seeds:
            v_sv, _, _ = stage_analysis.init_reach(nd_sv.state.done, nd_sv.state.at)
            start_vis_bn |= v_sv
            start_vis_inter = v_sv if start_vis_inter is None else (start_vis_inter & v_sv)
            cur_done_inter &= int(nd_sv.state.done)
        prelim_geo_mask = (win_mask & ~unheld_brk_full if (win_mask & unheld_brk_full) else win_mask) & ~forb_target_m
        tight_geo_doors = 0
        geodesic_m, geodesic_rare_doors, tight_geo_doors = _compute_geodesic_corridor_masks(
            stage_tower,
            stage_analysis,
            start_vis_bn,
            target_comp,
            prelim_geo_mask,
            cur_done_inter,
            return_tight_doors=True,
        )
        geo_defs = (
            [
                _achievable_monster_barrier(gi, cur_done_any, cur_done_inter)[1] // max(1, int(_hero_atk_mult_vs(gi, cur_done_any)))
                for gi in range(len(stage_tower.events))
                if ((geodesic_m >> gi) & 1) and not ((cur_done_any >> gi) & 1) and stage_tower.events[gi].kind == "monster"
            ]
            if target_ei is not None
            else []
        )
        if geo_defs and max(geo_defs) >= c_atk and max(geo_defs) <= c_atk + 25:
            need_atk = max(need_atk, max(geo_defs) + 1)
            atk_mult = max(atk_mult, 3.8)
            def_mult = min(def_mult, 1.4)
            need_atk_w = max(need_atk_w, 1000.0)
        _free_atk_cache: dict[tuple[int, object, int, int, int], int] = {}
        _tl_trigs_bn = int(getattr(stage_tower, "temp_lock_trigger_mask", 0) or 0)
        _ev_dests_bn = getattr(stage_tower, "event_dests", None) or {}
        def _reachable_unpicked_atk(st) -> int:
            ck = (int(st.done), st.at, int(st.attack), int(st.defense), int(st.ward))
            if ck in _free_atk_cache:
                return _free_atk_cache[ck]
            d_cur, cur_a, cur_d, cur_w, gain_a = ck[0], ck[2], ck[3], ck[4], 0
            while True:
                _, rc_f, _ = stage_analysis.init_reach(d_cur, st.at)
                cand_f, add_d = int(rc_f) & no_brk_allowed & ~d_cur, 0
                while cand_f:
                    lsb_f = cand_f & -cand_f
                    cand_f ^= lsb_f
                    f_ei = lsb_f.bit_length() - 1
                    if (int(ev_prereq_map.get(f_ei, 0)) & ~d_cur) != 0:
                        continue
                    f_ev = stage_tower.events[f_ei]
                    if f_ev.kind == "stat" and isinstance(f_ev.value, tuple) and f_ev.value:
                        pairs_f = ((f_ev.value[0], f_ev.value[1]),) if isinstance(f_ev.value[0], int) and len(f_ev.value) >= 2 else (f_ev.value if isinstance(f_ev.value[0], tuple) else ())
                        for sk_f, sd_f in pairs_f:
                            if int(sk_f) == 2 and int(sd_f) > 0:
                                gain_a += int(sd_f)
                                cur_a += int(sd_f)
                            elif int(sk_f) == 3 and int(sd_f) > 0:
                                cur_d += int(sd_f)
                        add_d |= lsb_f
                    elif f_ev.kind == "equip" and isinstance(f_ev.value, tuple) and len(f_ev.value) >= 4:
                        if int(f_ev.value[1]) > 0:
                            gain_a += int(f_ev.value[1])
                            cur_a += int(f_ev.value[1])
                        add_d |= lsb_f
                    elif f_ev.kind in ("hp", "gold", "key", "item", "talk") and not ((_tl_trigs_bn >> f_ei) & 1) and f_ei not in _ev_dests_bn:
                        add_d |= lsb_f
                    elif f_ev.kind == "monster":
                        m_vf = stage_tower.effective_enemy(f_ei, d_cur) if getattr(stage_tower, "enemy_mutations", None) else f_ev.value
                        if _tower_battle_loss(stage_tower, m_vf, cur_a * _hero_atk_mult_vs(f_ei, d_cur), cur_d, cur_w, int(st.hp)) == 0:
                            add_d |= lsb_f
                if not add_d:
                    break
                d_cur |= add_d
            _free_atk_cache[ck] = gain_a
            return gain_a
        eff_c_atk = max((int(nd.state.attack) + _reachable_unpicked_atk(nd.state) for nd in pass_seeds), default=c_atk)
        atk_shop_gold_need = _next_shop_gold_cost("attack", need_atk if (target_ei is not None and need_atk > eff_c_atk) else 0, lambda s: int(s.attack) + _reachable_unpicked_atk(s), multi=not _tl_high_loss)
        if _tl_high_loss and atk_shop_gold_need > 0:
            _sh_atk_g = max(
                (int(getattr(o, "attack", 0)) for _sh_h in (getattr(stage_tower, "shops", ()) or ()) if getattr(_sh_h, "currency", "") == "gold" and int(getattr(_sh_h, "at", (0,))[0]) <= run_stage.max_floor for o in (getattr(_sh_h, "options", ()) or ())),
                default=1,
            )
            need_atk_w = max(need_atk_w, 6.5 * atk_shop_gold_need / max(1, _sh_atk_g))
        req_unmet_m = (req_target_m & ~cur_done_any) & ~((1 << int(target_ei)) if target_ei is not None else 0)
        if req_unmet_m:
            req_comp = 0
            rm_g = req_unmet_m
            while rm_g:
                lsb_rg = rm_g & -rm_g
                rg_ei = lsb_rg.bit_length() - 1
                rm_g ^= lsb_rg
                rg_cid = stage_tower.parts.get(stage_tower.events[rg_ei].at)
                if rg_cid is not None and not ((start_vis_bn >> rg_cid) & 1):
                    req_comp |= 1 << rg_cid
                elif rg_ei < len(stage_analysis.adj_origins):
                    for gbit_rg, _ in stage_analysis.adj_origins[rg_ei]:
                        if not (start_vis_bn & int(gbit_rg)):
                            req_comp |= int(gbit_rg)
            if req_comp:
                g_req, gr_req, td_req = _compute_geodesic_corridor_masks(
                    stage_tower,
                    stage_analysis,
                    start_vis_bn,
                    req_comp,
                    prelim_geo_mask,
                    cur_done_inter,
                    return_tight_doors=True,
                    min_best_d=1,
                )
                geodesic_m |= g_req
                geodesic_rare_doors |= gr_req
                tight_geo_doors |= td_req
        if tight_geo_doors and need_hp == 0:
            h1 |= tight_geo_doors
        raw_doors_by_color: dict[int, int] = {}
        hm_all = (h1 | h2) & ~cur_done_any
        while hm_all:
            lsb = hm_all & -hm_all
            d_ei = lsb.bit_length() - 1
            hm_all ^= lsb
            d_ev = stage_tower.events[d_ei]
            if d_ev.kind == "door" and isinstance(d_ev.value, int) and d_ev.value >= 0:
                k_c = int(d_ev.value)
                raw_doors_by_color[k_c] = raw_doors_by_color.get(k_c, 0) | lsb
        door_masks_by_color: dict[int, int] = {}
        for k_c, kc_dmask in raw_doors_by_color.items():
            max_held = max(
                (int(nd.state.keys[k_c]) for nd in pass_seeds if k_c < len(getattr(nd.state, "keys", ()) or ())),
                default=0,
            )
            needed_kc = max(1, (kc_dmask & tight_geo_doors).bit_count())
            if max_held < needed_kc:
                door_masks_by_color[k_c] = kc_dmask
        need_gold = 0
        key_trade_mask = 0
        key_trade_color_mask = 0
        if target_ei is not None and not ((cur_done_any >> int(target_ei)) & 1):
            t_ev_obj = stage_tower.events[int(target_ei)]
            if (
                t_ev_obj.kind == "trade"
                and isinstance(t_ev_obj.value, tuple)
                and len(t_ev_obj.value) >= 2
                and t_ev_obj.value[0] == "gold"
                and int(t_ev_obj.value[1]) > 0
            ):
                key_trade_mask |= 1 << int(target_ei)
                if int(t_ev_obj.value[1]) > max_cur_gold:
                    need_gold = max(need_gold, int(t_ev_obj.value[1]))
        if any(k_c >= 1 for k_c in door_masks_by_color):
            vis_nb_chk, rc_nb_chk, _ = stage_analysis.init_reach(no_brk_allowed, pass_seeds[0].state.at)
            for k_c in list(door_masks_by_color):
                if k_c < 1:
                    continue
                has_free_k = False
                trade_costs_kc: list[tuple[int, int]] = []
                for k_ei, k_ev in enumerate(stage_tower.events):
                    if not ((no_brk_allowed >> k_ei) & 1) or ((cur_done_any >> k_ei) & 1):
                        continue
                    k_cid = stage_tower.parts.get(k_ev.at)
                    if not ((rc_nb_chk >> k_ei) & 1) and not (k_cid is not None and ((vis_nb_chk >> k_cid) & 1)):
                        continue
                    k_req_raw = int(ev_prereq_map.get(k_ei, 0)) & ~cur_done_any
                    k_req = k_req_raw
                    imp_k = False
                    k_req_defs: list[int] = []
                    while k_req:
                        lr_k = k_req & -k_req
                        k_req ^= lr_k
                        r_ei_k = lr_k.bit_length() - 1
                        rev_k = stage_tower.events[r_ei_k]
                        if rev_k.kind == "monster" and isinstance(rev_k.value, tuple) and len(rev_k.value) >= 3:
                            _bv_k, ed_k, _cr_k, _cf_k = _achievable_monster_barrier(
                                r_ei_k, cur_done_any, cur_done_inter
                            )
                            if ed_k > c_atk + 35:
                                imp_k = True
                                break
                            k_req_defs.append(ed_k)
                    if imp_k:
                        continue
                    if k_ev.kind == "key" and k_ev.value == k_c:
                        has_free_k = True
                        h1 |= (1 << k_ei) | k_req_raw
                        if k_req_defs:
                            unk_k = [d for d in k_req_defs if d >= c_atk and d <= c_atk + 35]
                            if unk_k:
                                na_k = min(unk_k) + 1
                                need_atk = min(need_atk, na_k) if need_atk > 0 else na_k
                    elif (
                        k_ev.kind == "trade"
                        and isinstance(k_ev.value, tuple)
                        and len(k_ev.value) >= 7
                        and k_ev.value[0] == "gold"
                        and bool(k_ev.value[6])
                        and any(int(ck) == k_c and int(cq) > 0 for ck, cq in k_ev.value[6])
                    ):
                        t_cost = int(k_ev.value[1])
                        trade_costs_kc.append((t_cost, k_ei))
                        key_trade_mask |= 1 << k_ei
                        key_trade_color_mask |= 1 << k_c
                        h1 |= 1 << k_ei
                        tc_tr = (1 << k_cid) if k_cid is not None else 0
                        if k_ei < len(stage_analysis.adj_origins):
                            for gb_tr, _ in stage_analysis.adj_origins[k_ei]:
                                tc_tr |= int(gb_tr)
                        if tc_tr:
                            tr_h1, _, _ = _compute_target_barrier_masks(
                                stage_tower, stage_analysis, tc_tr, bar_win_mask, max_hops=1
                            )
                            h1 |= tr_h1
                if not has_free_k and trade_costs_kc:
                    min_tc = min(c for c, _ in trade_costs_kc)
                    if min_tc > max_cur_gold:
                        need_gold = max(need_gold, min_tc)
        h1_ydoor_mask = 0
        hm_yd = (req_target_m | eh_h1_mask | h1 | geodesic_m) & ~cur_done_any
        while hm_yd:
            lsb = hm_yd & -hm_yd
            yd_ei = lsb.bit_length() - 1
            hm_yd ^= lsb
            yd_ev = stage_tower.events[yd_ei]
            if yd_ev.kind == "door" and yd_ev.value == 0:
                h1_ydoor_mask |= lsb
        h1_ydoors_need = min(h1_ydoor_mask.bit_count(), 6)
        max_held_yk = max(
            (int(nd.state.keys[0]) for nd in pass_seeds if len(getattr(nd.state, "keys", ()) or ()) >= 1),
            default=0,
        )
        anchor_yk = (
            int(pass_seeds[0].state.keys[0])
            if (run_stage.is_final and pass_seeds and len(getattr(pass_seeds[0].state, "keys", ()) or ()) >= 1)
            else max_held_yk
        )
        anchor_gold = (
            int(getattr(pass_seeds[0].state, "gold", 0))
            if (run_stage.is_final and pass_seeds)
            else max_cur_gold
        )
        need_extra_yk = h1_ydoors_need > 0
        yk_shop_need_gold = 0
        if max_held_yk == 0 and h1_ydoors_need > 0 and getattr(stage_tower, "shops", None):
            # Check if a zero-hazard free yellow key is already reachable from the anchor seed;
            # if not, and a reachable gold shop sells yellow keys, guide gold accumulation to buy one.
            has_free_yk_now = False
            if pass_seeds:
                _sc_yk = stage_tower.state_contacts(pass_seeds[0].state, need_moves=False)
                for _yk_ei, (_yk_orig, _yk_wd, _) in _sc_yk.items():
                    if _yk_wd == 0 and ((no_brk_allowed >> _yk_ei) & 1):
                        _yk_ev = stage_tower.events[_yk_ei]
                        if (
                            _yk_ev.kind == "key"
                            and _yk_ev.value == 0
                            and (int(ev_prereq_map.get(_yk_ei, 0)) & ~int(pass_seeds[0].state.done)) == 0
                        ):
                            has_free_yk_now = True
                            break
            if not has_free_yk_now:
                _yk_shop_costs: list[int] = []
                for _sh in stage_tower.shops:
                    if getattr(_sh, "currency", "") != "gold":
                        continue
                    _sh_cid = stage_tower.parts.get(_sh.at)
                    _sh_reach = bool(getattr(_sh, "remote", False)) or (
                        _sh_cid is not None and bool((start_vis_bn >> _sh_cid) & 1)
                    )
                    if not _sh_reach:
                        _sf, _sx, _sy = _sh.at
                        for _dx, _dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                            _ncid = stage_tower.parts.get((_sf, _sx + _dx, _sy + _dy))
                            if _ncid is not None and bool((start_vis_bn >> _ncid) & 1):
                                _sh_reach = True
                                break
                    if not _sh_reach:
                        continue
                    for _opt in getattr(_sh, "options", ()) or ():
                        _oc = getattr(_opt, "cost", None)
                        _ok = getattr(_opt, "keys", ()) or ()
                        if (_oc is not None and int(_oc) > 0 and any(int(ck) == 0 and int(cq) > 0 for ck, cq in _ok)):
                            _yk_shop_costs.append(int(_oc))
                if _yk_shop_costs:
                    _min_yk_c = min(_yk_shop_costs)
                    if _min_yk_c > anchor_gold:
                        yk_shop_need_gold = _min_yk_c
                        need_gold = max(need_gold, _min_yk_c)
        geodesic_m &= ~(h1 | h2)
        req_key_doors: tuple[tuple[int, int], ...] = tuple(
            (k_c, dm) for k_c, dm in raw_doors_by_color.items()
            if k_c in door_masks_by_color or (
                k_c >= 1 and min((int(nd.state.keys[k_c]) for nd in pass_seeds if k_c < len(getattr(nd.state, "keys", ()) or ())), default=0)
                < max(1, (dm & tight_geo_doors).bit_count())
            )
        )
        sc0 = getattr(pass_seeds[0].state, "shop_counts", ()) or ()
        base_sc = tuple(min(int(getattr(nd.state, "shop_counts", sc0)[i]) for nd in pass_seeds) for i in range(len(sc0))) if sc0 else None
        pass_analysis = _mask_dominated_shops(stage_tower, stage_analysis, start_vis_inter)
        bp = _stage_local_shop_priority(
            stage_tower, pass_analysis, run_stage.max_floor,
            atk_mult=atk_mult, def_mult=def_mult, key_cost_scale=0.85,
            gold_mult=0.0 if ((need_hp > 0 and allow_hp) or atk_shop_gold_need > 0) else 1.0,
            floor_w=10.0, tool_w=450.0, inflation_ratios=infl_r,
            inflation_penalty_w=0.0 if need_atk > c_atk else (0.04 if infl_r else 0.0),
            crucial_mask=crucial_m, crucial_w=2500.0 if crucial_m else 0.0,
            abs_buy_cap=abs_buy_cap, base_shop_counts=base_sc,
            rare_key_mode=True, rare_key_boost=2.0 if run_stage.max_floor >= 12 else 1.0,
        )
        single_hp_boss_ei = (h1_hp_mask.bit_length() - 1) if (is_final_goal_pass and h1_hp_mask and h1_hp_mask.bit_count() == 1) else None
        corr_pot_doors_m = 0
        def _gp(node: Node, spares) -> float:
            v = float(bp(node, spares))
            s = node.state
            done = int(s.done)
            if target_ei is not None and ((done >> int(target_ei)) & 1):
                return v + 50000.0
            if need_atk > 0:
                v += need_atk_w * min(int(s.attack), need_atk + 4)
                if int(s.attack) >= need_atk:
                    v += 2500.0 + (5.0 * atk_shop_gold_need if atk_shop_gold_need > 0 else 0.0)
                elif atk_shop_gold_need > 0:
                    v += 5.0 * min(int(getattr(s, "gold", 0)), atk_shop_gold_need)
            if need_hp > 0:
                if h1_hp_mask and (done & h1_hp_mask):
                    v += 5.5 * (need_hp + 200) + 5000.0
                elif single_hp_boss_ei is not None:
                    live_lv = _seed_ev_loss(s, single_hp_boss_ei)
                    if live_lv is not None:
                        margin = int(s.hp) - int(live_lv)
                        v += 5.5 * (need_hp + min(margin, 400))
                        if margin >= 1:
                            v += 5000.0
                    else:
                        v += 5.5 * min(int(s.hp), need_hp + 200)
                else:
                    v += 5.5 * min(int(s.hp), need_hp + 200)
                    if int(s.hp) >= need_hp:
                        v += 1500.0 + (6.0 * hp_shop_gold_need if hp_shop_gold_need > 0 else 0.0)
                    elif hp_shop_gold_need > 0:
                        v += 6.0 * min(int(getattr(s, "gold", 0)), hp_shop_gold_need)
            if need_gold > 0:
                sat_gold = (
                    bool(done & key_trade_mask)
                    or (
                        yk_shop_need_gold > 0
                        and h1_ydoors_need > 0
                        and ((done & h1_ydoor_mask).bit_count() + (int(s.keys[0]) if s.keys else 0))
                        >= min(h1_ydoors_need, anchor_yk + 1)
                    )
                    or (
                        bool(key_trade_color_mask)
                        and any(
                            ((key_trade_color_mask >> kc) & 1)
                            and ((kc < len(s.keys) and int(s.keys[kc]) > 0) or bool(done & dm))
                            for kc, dm in req_key_doors
                        )
                    )
                )
                if sat_gold:
                    v += 6.0 * need_gold + 2500.0
                else:
                    v += 6.0 * min(int(getattr(s, "gold", 0)), need_gold)
                    if int(getattr(s, "gold", 0)) >= need_gold:
                        v += 1500.0
                    if base_sc is not None and not (need_atk > int(s.attack) or (allow_hp and (need_hp > int(s.hp) or max_cur_hp < 800))):
                        s_sc = getattr(s, "shop_counts", ()) or ()
                        if any(i < len(s_sc) and int(s_sc[i]) > int(base_sc[i]) for i in range(len(base_sc))):
                            v -= 50000.0
            if need_extra_yk:
                yk_prog = (done & (h1_ydoor_mask | corr_pot_doors_m)).bit_count() + (int(s.keys[0]) if s.keys else 0)
                v += 2500.0 * min(yk_prog, h1_ydoors_need)
            if min_keys > 0:
                v += 1800.0 * min(int(s.keys[0]) if s.keys else 0, min_keys + 1)
            if _tl_trig_m and int(s.attack) < need_atk and (done & _tl_trig_m):
                v -= 20000.0
            if req_target_m and (not _tl_high_loss or int(s.attack) >= need_atk):
                v += 1500.0 * (done & req_target_m).bit_count()
            h1_or = h1 & ~req_target_m
            if h1_or and (not _tl_high_loss or int(s.attack) >= need_atk):
                v += 1500.0 * min((done & h1_or).bit_count(), 1)
            h2_or = h2 & ~req_target_m
            if h2_or and (need_atk == 0 or int(s.attack) >= need_atk):
                v += 220.0 * min((done & h2_or).bit_count(), 2)
            if geodesic_m and (need_atk == 0 or int(s.attack) >= need_atk):
                v += 350.0 * (done & geodesic_m).bit_count()
            if geodesic_rare_doors:
                v += 1800.0 * (done & geodesic_rare_doors).bit_count()
            if req_key_doors:
                for k_col, d_mask in req_key_doors:
                    d_need_cnt = max(1, d_mask.bit_count())
                    k_prog = (done & d_mask).bit_count() + (
                        min(int(s.keys[k_col]), d_need_cnt) if k_col < len(s.keys) else 0
                    )
                    if k_prog > 0:
                        v += 1600.0 * min(k_prog, d_need_cnt)
            return v
        def _sync_gp_rust_spec() -> None:
            if not hasattr(bp, "_stage_heur_base") or single_hp_boss_ei is not None:
                return
            h1_or_m, h2_or_m = h1 & ~req_target_m, h2 & ~req_target_m
            _tl_gate = need_atk if _tl_high_loss else 0
            gp_masks = tuple(x for x in (
                (50000.0, 1, 0, True, 1 << int(target_ei)) if target_ei is not None else None,
                (-20000.0, 1, 0, False, _tl_trig_m) if _tl_trig_m else None,
                (20000.0, 1, need_atk, False, _tl_trig_m) if _tl_trig_m else None,
                (1500.0, 0, _tl_gate, False, req_target_m) if req_target_m else None,
                (1500.0, 1, _tl_gate, False, h1_or_m) if h1_or_m else None,
                (220.0, 2, need_atk, False, h2_or_m) if h2_or_m else None,
                (350.0, 0, need_atk, False, geodesic_m) if geodesic_m else None,
                (1800.0, 0, 0, False, geodesic_rare_doors) if geodesic_rare_doors else None,
            ) if x is not None)
            rkd_pack = tuple((kc, max(1, dm.bit_count()), dm) for kc, dm in req_key_doors)
            gp_sub = (
                need_atk, 4, need_atk_w, 2500.0, atk_shop_gold_need, need_hp, hp_shop_gold_need, h1_hp_mask,
                need_gold, yk_shop_need_gold, h1_ydoors_need, anchor_yk,
                key_trade_mask, h1_ydoor_mask | corr_pot_doors_m, key_trade_color_mask,
                bool(base_sc is not None and not (need_atk > 0 or (allow_hp and (need_hp > 0 or max_cur_hp < 800)))),
                base_sc or (), need_extra_yk, min_keys, rkd_pack,
            )
            _gp._rust_heur_spec = _pack_stage_heur_spec(bp._stage_heur_base, gp_masks, gp_sub)  # type: ignore[attr-defined]
        _sync_gp_rust_spec()
        need_extra_rk = any(
            d_mask.bit_count()
            > max(
                (int(nd.state.keys[k_col]) for nd in pass_seeds if k_col < len(getattr(nd.state, "keys", ()) or ())),
                default=0,
            )
            for k_col, d_mask in req_key_doors
        )
        pass_mask = win_mask
        if (
            is_final_goal_pass
            or need_hp > 0
            or need_gold > 0
            or _tl_high_loss
            or h1_ydoors_need > max_held_yk
            or need_extra_rk
            or (extra_h1 and (extra_h1 & ~cur_done_any).bit_count() >= 4)
        ):
            pass_mask = int(base_mask) & ~unheld_brk_wide
        elif need_atk > c_atk and pass_mask != base_mask:
            # When an ATK threshold must be crossed, include lower floors holding uncollected ATK gems
            # so their guarding doors/monsters/potions are reachable too.
            atk_gem_fls: set[int] = set()
            for ei, ev in enumerate(stage_tower.events):
                if (
                    ((base_mask >> ei) & 1)
                    and not ((pass_mask >> ei) & 1)
                    and not ((cur_done_any >> ei) & 1)
                    and ev.kind == "stat"
                    and isinstance(ev.value, tuple)
                    and len(ev.value) >= 2
                    and int(ev.value[0]) == 2
                    and int(ev.value[1]) > 0
                ):
                    atk_gem_fls.add(int(ev.at[0]))
            if atk_gem_fls:
                for ei, ev in enumerate(stage_tower.events):
                    if ((base_mask >> ei) & 1) and int(ev.at[0]) in atk_gem_fls:
                        pass_mask |= 1 << ei
            pass_mask &= ~unheld_brk_full
        elif brk_m and (pass_mask & unheld_brk_full):
            pass_mask = int(pass_mask) & ~unheld_brk_full
        if target_ei is not None and pass_mask != base_mask:
            tgt_fl = int(stage_tower.events[target_ei].at[0])
            pass_mask |= (h1 | h2 | geodesic_m | extra_h1 | req_target_m | (1 << target_ei)) & int(base_mask)
            for ei_tf, ev_tf in enumerate(stage_tower.events):
                if ((base_mask >> ei_tf) & 1) and int(ev_tf.at[0]) == tgt_fl:
                    pass_mask |= 1 << ei_tf
            if brk_m and (pass_mask & unheld_brk_full):
                pass_mask = int(pass_mask) & ~unheld_brk_full
        if target_ei is not None and req_key_doors and not need_extra_rk:
            for k_col, d_mask in req_key_doors:
                if k_col < 1 or not d_mask:
                    continue
                max_held_k = max(
                    (
                        int(nd.state.keys[k_col])
                        for nd in pass_seeds
                        if k_col < len(getattr(nd.state, "keys", ()) or ())
                    ),
                    default=0,
                )
                if 0 < max_held_k <= d_mask.bit_count():
                    for ei_d, ev_d in enumerate(stage_tower.events):
                        if (
                            ((pass_mask >> ei_d) & 1)
                            and not ((d_mask >> ei_d) & 1)
                            and ev_d.kind == "door"
                            and int(ev_d.value) == k_col
                        ):
                            pass_mask &= ~(1 << ei_d)
        if forb_target_m:
            pass_mask &= ~forb_target_m
        bn_seeds_filt = [nd for nd in pass_seeds if (not forb_target_m or (int(nd.state.done) & forb_target_m) == 0)]
        if not bn_seeds_filt:
            return None
        def _append_unique(dst: list[Node], nd: Node, seen: set[int]) -> None:
            if id(nd) not in seen:
                dst.append(nd)
                seen.add(id(nd))
        bn_seeds = _select_profile_seed_cluster(bn_seeds_filt, _gp)
        if run_stage.is_final and bn_seeds_filt[0] not in bn_seeds:
            bn_seeds = [bn_seeds_filt[0]] + list(bn_seeds)
        if req_key_doors:
            key_holders = [
                nd for nd in bn_seeds_filt
                if all(
                    k_col < len(getattr(nd.state, "keys", ()) or ())
                    and int(nd.state.keys[k_col]) > 0
                    for k_col, _ in req_key_doors
                )
            ]
            if key_holders:
                bn_seeds = _select_profile_seed_cluster(key_holders, _gp)
            else:
                seen_k = {id(x) for x in bn_seeds}
                for k_col, _ in req_key_doors:
                    holders = [
                        nd for nd in bn_seeds_filt
                        if k_col < len(getattr(nd.state, "keys", ()) or ())
                        and int(nd.state.keys[k_col]) > 0
                    ]
                    if holders:
                        _append_unique(bn_seeds, max(holders, key=lambda nd: _gp(nd, ())), seen_k)
        seen_bn = {id(x) for x in bn_seeds}
        if acquired_powerups and bn_seeds_filt is not acquired_powerups:
            for ap_nd in acquired_powerups:
                if ap_nd in bn_seeds_filt:
                    _append_unique(bn_seeds, ap_nd, seen_bn)
        tool_best: dict[tuple[bool, ...], Node] = {}
        for nd_t in bn_seeds_filt:
            t_tup = tuple(int(x) > 0 for x in (getattr(nd_t.state, "tools", ()) or ()))
            if any(t_tup) and (t_tup not in tool_best or _gp(nd_t, ()) > _gp(tool_best[t_tup], ())):
                tool_best[t_tup] = nd_t
        for nd_t in tool_best.values():
            _append_unique(bn_seeds, nd_t, seen_bn)
        if h1_ydoors_need > 0:
            bn_max_yk = max((int(nd.state.keys[0]) for nd in bn_seeds if getattr(nd.state, "keys", ())), default=0)
            if bn_max_yk < h1_ydoors_need:
                yk_holders = [
                    nd for nd in bn_seeds_filt
                    if getattr(nd.state, "keys", ()) and int(nd.state.keys[0]) > bn_max_yk
                ]
                if yk_holders:
                    _append_unique(
                        bn_seeds,
                        max(yk_holders, key=lambda nd: (int(nd.state.keys[0]), _gp(nd, ()))),
                        seen_bn,
                    )
        if is_final_goal_pass:
            sub_width = max(width, 90)
        elif len(stage_tower.events) >= 1500:
            sub_width = min(width, 40) if (need_atk > c_atk or need_hp > 0) else min(width, 28)
        elif need_atk > c_atk or need_hp > 0:
            sub_width = max(width, 90)
        else:
            sub_width = width
        def _low_loss_gold_monsters(seeds_in: Sequence[Node], need_g: int, limit: int = 4) -> int:
            cands_g: list[tuple[int, int, int]] = []
            mon_m = int(getattr(stage_analysis, "monster_mask", 0))
            for nd_c in seeds_in:
                st_c = nd_c.state
                if int(getattr(st_c, "gold", 0)) >= need_g:
                    continue
                d_c = int(st_c.done)
                _, rc_c, _ = stage_analysis.init_reach(d_c, st_c.at, getattr(st_c, "snipe_pos", ()))
                m_g = int(rc_c) & ~d_c & pass_mask & mon_m
                while m_g:
                    lsb = m_g & -m_g
                    gei = lsb.bit_length() - 1
                    m_g ^= lsb
                    if (int(ev_prereq_map.get(gei, 0)) & ~d_c) != 0:
                        continue
                    gval = (
                        stage_tower.effective_enemy(gei, d_c)
                        if getattr(stage_tower, "enemy_mutations", None)
                        else stage_tower.events[gei].value
                    )
                    gdrop = (
                        int(gval[8])
                        if len(gval) >= 9 and int(gval[8]) > 0
                        else (int(gval[3]) if len(gval) >= 4 else 0)
                    )
                    if gdrop <= 0:
                        continue
                    gloss = _seed_ev_loss(st_c, gei)
                    if gloss is not None and gloss < int(st_c.hp) // 2:
                        cands_g.append((int(gloss), -gdrop, gei))
            cands_g.sort()
            out_m = 0
            seen_g: set[int] = set()
            for _, _, gei in cands_g:
                if gei not in seen_g:
                    seen_g.add(gei)
                    out_m |= 1 << gei
                    if len(seen_g) >= limit:
                        break
            return out_m
        def _exec_beam(ev_mask: int, w_val: int, dl_val: float, stop_f: bool, *, is_corridor: bool = False) -> Node | None:
            nonlocal expanded
            _sync_gp_rust_spec()
            t_comp_arg = None if is_final_goal_pass else target_comp
            t_req_arg = 0 if is_final_goal_pass else req_target_m
            defer_hp_m = not is_final_goal_pass
            key_acc = (lambda st: bool(st.keys) and int(st.keys[0]) >= min_keys) if min_keys > 0 else None
            if key_acc is not None and len(getattr(stage_tower.initial, "keys", ())) <= 1:
                key_acc._rust_passthrough = True  # type: ignore[attr-defined]
                key_acc._rust_min_keys = int(min_keys)  # type: ignore[attr-defined]
            use_sb_bn = bool(_tl_high_loss)
            _ex_buf: list[Node] | None = [] if extra_out is not None else None
            sol_x, _, exp_x = bucketed_beam_search(
                stage_tower, pass_analysis, width=w_val, allowed_doors=all_doors, priority_fn=_gp,
                start_node=bn_seeds[0], start_nodes=bn_seeds[1:] if len(bn_seeds) > 1 else None,
                accept_fn=key_acc, deadline=dl_val, allowed_event_mask=ev_mask, target_comp=t_comp_arg,
                stop_on_first=stop_f, allow_hp_buys=allow_hp, diversity_mode=div_mode,
                shop_hoard_macro=False, target_req_mask=t_req_arg, defer_hp_mult_tools=defer_hp_m, shop_bucketing=use_sb_bn,
                extra_solutions_out=_ex_buf,
            )
            expanded += exp_x
            if _ex_buf and extra_out is not None:
                for _en in _ex_buf:
                    if is_final_goal_pass or escape_check is None or escape_check(_en.state):
                        extra_out.append(_en)
            if sol_x is not None and (is_final_goal_pass or escape_check is None or escape_check(sol_x.state)):
                return sol_x
            if sol_x is not None and not is_final_goal_pass and beam_escape_acc is not None and (pass_deadline - perf_counter()) > 1.5:
                dl2 = min(pass_deadline, perf_counter() + 5.0) if is_corridor else pass_deadline
                acc2 = (lambda st: bool(key_acc(st)) and bool(beam_escape_acc(st))) if key_acc is not None else beam_escape_acc
                sol_x2, _, exp_x2 = bucketed_beam_search(
                    stage_tower, pass_analysis, width=w_val, allowed_doors=all_doors, priority_fn=_gp,
                    start_node=bn_seeds[0], start_nodes=bn_seeds[1:] if len(bn_seeds) > 1 else None,
                    accept_fn=acc2, deadline=dl2, allowed_event_mask=ev_mask, target_comp=target_comp,
                    stop_on_first=stop_first, allow_hp_buys=allow_hp, diversity_mode=div_mode,
                    shop_hoard_macro=False, target_req_mask=req_target_m, defer_hp_mult_tools=defer_hp_m,
                )
                expanded += exp_x2
                return sol_x2
            return None if is_corridor else sol_x
        if (
            target_ei is not None
            and not is_final_goal_pass
            and (need_gold == 0 or yk_shop_need_gold > 0)
            and len(stage_tower.events) >= 500
        ):
            tgt_fl_c = int(stage_tower.events[int(target_ei)].at[0])
            tgt_fl_mask = 0
            for ei_cm, ev_cm in enumerate(stage_tower.events):
                if ((pass_mask >> ei_cm) & 1) and int(ev_cm.at[0]) == tgt_fl_c:
                    tgt_fl_mask |= 1 << ei_cm
            corr_mask = (tgt_fl_mask | h1 | h2 | geodesic_m | extra_h1 | req_target_m | key_trade_mask | (1 << int(target_ei))) & pass_mask
            if any(len(getattr(nd_c.state, "keys", ()) or ()) > 0 and int(nd_c.state.keys[0]) < 4 for nd_c in bn_seeds):
                fk_m = 0
                for nd_c in bn_seeds:
                    st_k = nd_c.state
                    d_c = int(st_k.done)
                    _, rc_c, _ = stage_analysis.init_reach(d_c, st_k.at, getattr(st_k, "snipe_pos", ()))
                    cand_yk = int(rc_c) & ~d_c & pass_mask
                    while cand_yk and fk_m.bit_count() < 6:
                        lsb = cand_yk & -cand_yk
                        yk_ei = lsb.bit_length() - 1
                        cand_yk ^= lsb
                        yk_ev = stage_tower.events[yk_ei]
                        if (
                            yk_ev.kind == "key"
                            and isinstance(yk_ev.value, int)
                            and yk_ev.value in (0, 1)
                            and (int(ev_prereq_map.get(yk_ei, 0)) & ~d_c) == 0
                        ):
                            fk_m |= lsb
                if fk_m:
                    corr_mask |= fk_m
            if yk_shop_need_gold > 0:
                corr_mask |= _low_loss_gold_monsters(bn_seeds, yk_shop_need_gold, limit=4)
            min_bn_hp = min((int(nd_c.state.hp) for nd_c in bn_seeds), default=0)
            max_bn_hp = max((int(nd_c.state.hp) for nd_c in bn_seeds), default=0)
            corr_pot_hp = 0
            if min_bn_hp < 600 or need_hp > 0:
                pot_cands: list[tuple[int, int, int]] = []
                for nd_c in bn_seeds:
                    st_p = nd_c.state
                    if int(st_p.hp) >= 600 and need_hp == 0:
                        continue
                    d_c = int(st_p.done)
                    _, rc_c, _ = stage_analysis.init_reach(d_c, st_p.at, getattr(st_p, "snipe_pos", ()))
                    keys_p = tuple(int(k) for k in (getattr(st_p, "keys", ()) or ()))
                    yk_p = keys_p[0] if len(keys_p) > 0 else 0
                    m_p = int(rc_c) & ~d_c & pass_mask
                    while m_p:
                        lsb = m_p & -m_p
                        pei = lsb.bit_length() - 1
                        m_p ^= lsb
                        pev = stage_tower.events[pei]
                        if pev.kind == "hp" and int(pev.value) > 0 and (int(ev_prereq_map.get(pei, 0)) & ~d_c) == 0:
                            pot_cands.append((int(pev.value), lsb, 0))
                        elif pev.kind == "door" and pev.value == 0 and yk_p > 0:
                            _, rc2, _ = stage_analysis.init_reach(d_c | lsb, pev.at, getattr(st_p, "snipe_pos", ()))
                            m2 = (int(rc2) & ~int(rc_c)) & ~d_c & pass_mask
                            while m2:
                                l2 = m2 & -m2
                                p2 = l2.bit_length() - 1
                                m2 ^= l2
                                pev2 = stage_tower.events[p2]
                                if pev2.kind == "hp" and int(pev2.value) > 0 and (int(ev_prereq_map.get(p2, 0)) & ~d_c) == 0:
                                    pot_cands.append((int(pev2.value), lsb | l2, 1))
                pot_cands.sort(key=lambda x: (x[2], -x[0]))
                for val_p, pmask, cost_p in pot_cands[:4]:
                    corr_mask |= pmask
                    corr_pot_hp += val_p
                    if cost_p >= 1:
                        corr_pot_doors_m |= pmask & int(getattr(stage_analysis, "door_mask", 0))
            corr_fl_hp = sum(
                int(stage_tower.events[ei_cm].value)
                for ei_cm in range(len(stage_tower.events))
                if ((corr_mask >> ei_cm) & 1)
                and not ((cur_done_any >> ei_cm) & 1)
                and stage_tower.events[ei_cm].kind == "hp"
            )
            corr_hp_ok = (need_hp <= 0) or (max_bn_hp + corr_pot_hp + corr_fl_hp >= need_hp)
            corr_yk_avail = max_held_yk + sum(
                1
                for ei_cm in range(len(stage_tower.events))
                if ((corr_mask >> ei_cm) & 1)
                and not ((cur_done_any >> ei_cm) & 1)
                and stage_tower.events[ei_cm].kind == "key"
                and stage_tower.events[ei_cm].value == 0
            )
            corr_yk_ok = (h1_ydoors_need <= max_held_yk) or (yk_shop_need_gold > 0) or (corr_yk_avail >= h1_ydoors_need)
            corr_rem = pass_deadline - perf_counter()
            corr_cap = min(12.0 if req_target_m.bit_count() >= 4 else 7.0, corr_rem * 0.75)
            corr_w = min(sub_width, 24)
            corr_has_bk = bool((key_trade_color_mask >> 1) & 1) or any(
                ((corr_mask >> ei_cm) & 1) and not ((cur_done_any >> ei_cm) & 1)
                and stage_tower.events[ei_cm].kind == "key" and stage_tower.events[ei_cm].value == 1
                for ei_cm in range(len(stage_tower.events))
            )
            corr_key_atk_ok = (need_atk <= c_atk + 4) and not any(
                kc_r == 2 or (kc_r == 1 and not corr_has_bk) for kc_r in door_masks_by_color
            )
            if corr_hp_ok and corr_yk_ok and corr_key_atk_ok and corr_rem > 2.5 and corr_mask.bit_count() * 2 < pass_mask.bit_count():
                sol_c = _exec_beam(
                    corr_mask,
                    corr_w,
                    min(pass_deadline, perf_counter() + corr_cap),
                    stop_first,
                    is_corridor=True,
                )
                if sol_c is not None:
                    return sol_c
        return _exec_beam(pass_mask, max(sub_width, 36) if need_atk > c_atk else sub_width, pass_deadline, stop_first, is_corridor=False)

    def _node_sig(nd: Node) -> tuple:
        st = nd.state
        return (
            int(st.done),
            int(st.hp),
            int(st.attack),
            int(st.defense),
            tuple(int(k) for k in (getattr(st, "keys", ()) or ())[:3]),
            tuple(int(x) for x in (getattr(st, "tools", ()) or ())),
        )

    def _finalize_subgoal(sol_nd: Node | None, target_ev: int) -> Node | None:
        if sol_nd is None:
            return None
        if not ((int(sol_nd.state.done) >> target_ev) & 1):
            dyn_c = stage_tower.state_contacts(sol_nd.state)
            if target_ev in dyn_c:
                nxt_s = stage_tower.resolve(sol_nd.state, target_ev, dyn_c[target_ev][0])
                if nxt_s is not None:
                    sol_nd = Node(nxt_s, sol_nd, target_ev)
        if not ((int(sol_nd.state.done) >> target_ev) & 1):
            return None
        if escape_check is not None and not escape_check(sol_nd.state):
            return None
        return sol_nd

    def _merge_anchor_seeds(new_nd: Node, pool: list[Node]) -> list[Node]:
        if run_stage.is_final:
            rest = [
                nd for nd in extract_pareto_seeds([new_nd] + pool, max_seeds=max_seeds, tower=stage_tower)
                if nd is not new_nd
            ]
            return [new_nd] + rest[: max_seeds - 1]
        return extract_pareto_seeds([new_nd] + pool, max_seeds=max_seeds, tower=stage_tower)
    # Acquire uncollected crucial assets across iterative unlocking waves (up to 6 waves on
    # final endgame stages, 2 waves on intermediate bottleneck stages).
    acquired_powerup: Node | None = None
    acquired_powerups: list[Node] = []
    acquired_rare_key: Node | None = None
    hit_relic = False
    missed_powerups: list[tuple[int, int, int, int, int]] = []
    tried_with_powerup: set[int] = set()
    max_subgoal_waves = 8 if run_stage.is_final else 2
    reserve_final_sec = 28.0 if run_stage.is_final else min(16.0, max(5.0, (deadline - perf_counter()) * 0.35))
    tried_failed_final: set[tuple[int, int]] = set()
    failed_ei_nonfinal: dict[int, int] = {}
    for wave_idx in range(max_subgoal_waves):
        if deadline - perf_counter() <= reserve_final_sec:
            break
        if wave_idx > 0:
            candidates = _discover_wave_candidates(cur_seeds)
            if not candidates:
                break
            if not run_stage.is_final and acquired_powerup is not None and not any(c[0] < 8 and stage_tower.events[c[3]].kind in ("stat", "item") for c in candidates):
                break
            if not run_stage.is_final and failed_ei_nonfinal:
                candidates = sorted(
                    candidates,
                    key=lambda c: (1 if c[0] >= 12 else 0, 1 if (c[3] in failed_ei_nonfinal and c[0] >= failed_ei_nonfinal[c[3]]) else 0),
                )
        wave_hit = False
        wave_cap = 8 if run_stage.is_final else 4
        if verbose:
            _cand_dbg = [
                (g, na, kr, e_i, stage_tower.events[e_i].kind, stage_tower.events[e_i].at)
                for g, na, kr, e_i, _tc, _eh in candidates[:wave_cap]
            ]
            print(f"[staged_relay] bottleneck wave={wave_idx} cands={len(candidates)} top={_cand_dbg}", flush=True,)
        cur_sig_h = hash(_node_sig(cur_seeds[0])) if cur_seeds else 0
        for _gated, need_atk, kind_rank, ei, t_comp, extra_h1 in candidates[:wave_cap]:
            if deadline - perf_counter() <= reserve_final_sec:
                break
            if (
                bool(cur_seeds) and ((int(cur_seeds[0].state.done) >> ei) & 1)
                if run_stage.is_final
                else any(((int(nd.state.done) >> ei) & 1) for nd in cur_seeds)
            ):
                continue
            if run_stage.is_final and (ei, cur_sig_h) in tried_failed_final:
                continue
            if acquired_powerup is not None and kind_rank == 2:
                tried_with_powerup.add(ei)
            ev = stage_tower.events[ei]
            sub_budget = (16.0 if need_atk > 0 else 10.0) if run_stage.is_final else (20.0 if need_atk > 0 else (10.0 if kind_rank == 1 else 9.0))
            _def_over = any(int(nd.state.defense) >= int(nd.state.attack) + 10 for nd in cur_seeds)
            _is_def_pu = ev.kind == "stat" and isinstance(ev.value, (tuple, list)) and len(ev.value) >= 2 and int(ev.value[0]) == 3
            atk_m = 4.0 if need_atk > 0 else (3.6 if _def_over else (2.6 if _is_def_pu else (2.4 if kind_rank == 1 else 2.0)))
            def_m = 1.2 if need_atk > 0 else (1.2 if _def_over else (1.8 if _is_def_pu else 2.2))
            _saved_wave_seeds = cur_seeds
            if run_stage.is_final and acquired_powerups and len(cur_seeds) > 1:
                _anc_s = cur_seeds[0].state
                cur_seeds = [
                    nd for nd in cur_seeds
                    if nd is cur_seeds[0]
                    or (int(nd.state.attack) >= int(_anc_s.attack) and int(nd.state.defense) >= int(_anc_s.defense))
                ] or [cur_seeds[0]]
            _low_hp = (
                max((int(nd.state.hp) for nd in cur_seeds), default=0) < 200
                and (run_stage.is_final or not _escalating_counter_ids(stage_tower))
            )
            sub_extras: list[Node] = []
            sol_sub = _run_barrier_pass(
                t_comp, sub_budget, atk_mult=atk_m, def_mult=def_m,
                div_mode=1 if (need_atk > 0 or _is_def_pu) else 0,
                allow_hp=_low_hp, stop_first=True, abs_buy_cap=bn_abs_cap,
                extra_h1=extra_h1, target_ei=ei, extra_out=sub_extras,
            )
            cur_seeds = _saved_wave_seeds
            if sol_sub is None and kind_rank in (0, 1, 2) and not (_low_hp and bn_abs_cap is None and kind_rank == 2) and (deadline - perf_counter()) > reserve_final_sec + 2.0:
                _sub_low_hp = max((int(nd.state.hp) for nd in cur_seeds), default=0) < 300
                _p2_cap = (
                    (bn_abs_cap + 2)
                    if (bn_abs_cap is not None and not run_stage.is_final and _escalating_counter_ids(stage_tower))
                    else None
                )
                sol_sub = _run_barrier_pass(
                    t_comp, 14.0 if (kind_rank == 1 and not run_stage.is_final) or (extra_h1 and extra_h1.bit_count() >= 4) else min(sub_budget, 8.0 if not run_stage.is_final else 10.0),
                    atk_mult=max(atk_m, 3.8) if kind_rank in (0, 1) else atk_m, def_mult=1.2 if kind_rank in (0, 1) else def_m,
                    div_mode=1, allow_hp=bool(run_stage.is_final or _sub_low_hp or not _escalating_counter_ids(stage_tower)), stop_first=True,
                    abs_buy_cap=_p2_cap,
                    extra_h1=extra_h1, target_ei=ei, extra_out=sub_extras,
                )
            sol_sub = _finalize_subgoal(sol_sub, ei)
            if sol_sub is not None and any(_node_sig(nd) == _node_sig(sol_sub) for nd in cur_seeds):
                sol_sub = None
            _sub_fin: list[Node] = [sol_sub] if sol_sub is not None else []
            for _ex_s in sub_extras:
                _fn_s = _finalize_subgoal(_ex_s, ei)
                if _fn_s is not None and not any(_node_sig(nd) == _node_sig(_fn_s) for nd in cur_seeds) and not any(_node_sig(nd) == _node_sig(_fn_s) for nd in _sub_fin):
                    _sub_fin.append(_fn_s)
            if _sub_fin:
                if sol_sub is None:
                    sol_sub = _sub_fin[0]
                _sub_fin = extract_pareto_seeds(_sub_fin, max_seeds=max(4, max_seeds), tower=stage_tower)
                wave_hit = True
                if verbose:
                    ss = sol_sub.state
                    print(
                        f"[staged_relay] bottleneck subgoal HIT ev={ei} ({ev.kind}@{ev.at}): "
                        f"hp={ss.hp} atk={ss.attack} def={ss.defense} keys={ss.keys[:3]} sc={ss.shop_counts} (pareto={len(_sub_fin)})",
                        flush=True,
                    )
                if kind_rank in (0, 1):
                    acquired_powerup = sol_sub
                    if kind_rank == 1 and ev.kind != "monster":
                        hit_relic = True
                else:
                    acquired_rare_key = sol_sub
                acquired_powerups.extend(_sub_fin)
                cur_seeds = _merge_anchor_seeds(sol_sub, _sub_fin + cur_seeds)
                if run_stage.is_final or kind_rank in (0, 1, 2):
                    break
            else:
                if run_stage.is_final:
                    tried_failed_final.add((ei, cur_sig_h))
                else:
                    failed_ei_nonfinal[ei] = min(failed_ei_nonfinal.get(ei, _gated), _gated)
                if kind_rank in (0, 1) and wave_idx == 0:
                    missed_powerups.append((need_atk, kind_rank, ei, t_comp, extra_h1))
        if not wave_hit or hit_relic:
            break
    # Chain-retry missed power-ups from newly acquired rare-key seed, or vice versa.
    if acquired_rare_key is not None and missed_powerups and (deadline - perf_counter()) > 8.0:
        for _m_na, _m_kr, m_ei, m_tc, m_eh in missed_powerups[:2]:
            if ((int(acquired_rare_key.state.done) >> m_ei) & 1) or (deadline - perf_counter()) <= 5.0:
                continue
            saved_seeds_m = cur_seeds
            cur_seeds = [acquired_rare_key]
            _rk_s = acquired_rare_key.state
            _rk_def_over = int(_rk_s.defense) >= int(_rk_s.attack) + 12
            _rk_sc = sum(int(c) for c in (getattr(_rk_s, "shop_counts", ()) or ()))
            sol_m = _finalize_subgoal(
                _run_barrier_pass(
                    m_tc, 12.0, atk_mult=3.8 if _rk_def_over else 2.6, def_mult=1.2 if _rk_def_over else 2.0, div_mode=0,
                    allow_hp=all(int(nd.state.hp) < 300 for nd in cur_seeds), stop_first=True,
                    abs_buy_cap=None if bn_abs_cap is None else max(bn_abs_cap, _rk_sc + 3),
                    extra_h1=m_eh, target_ei=m_ei,
                ),
                m_ei,
            )
            cur_seeds = saved_seeds_m
            if sol_m is not None:
                acquired_powerup = sol_m
                acquired_powerups.append(sol_m)
                cur_seeds = extract_pareto_seeds([sol_m] + cur_seeds, max_seeds=max_seeds, tower=stage_tower)
    if acquired_powerup is not None and (deadline - perf_counter()) > 6.0:
        ap_s = acquired_powerup.state
        ap_has_red = len(getattr(ap_s, "keys", ()) or ()) >= 3 and int(ap_s.keys[2]) > 0
        if not ap_has_red:
            for _g, _na, kr, ei_k, tc_k, eh_k in candidates:
                if kr != 2 or stage_tower.events[ei_k].kind != "key" or ((int(ap_s.done) >> ei_k) & 1) or ei_k in tried_with_powerup:
                    continue
                saved_seeds = cur_seeds
                cur_seeds = [acquired_powerup]
                sol_k = _finalize_subgoal(
                    _run_barrier_pass(
                        tc_k, min(8.0, max(3.0, (deadline - perf_counter()) * 0.45)), atk_mult=2.6 if int(ap_s.defense) >= int(ap_s.attack) + 12 else 2.2,
                        def_mult=1.8 if int(ap_s.defense) >= int(ap_s.attack) + 12 else 2.0, div_mode=0,
                        allow_hp=all(int(nd.state.hp) < 500 for nd in cur_seeds), stop_first=True, extra_h1=eh_k, target_ei=ei_k,
                    ),
                    ei_k,
                )
                cur_seeds = saved_seeds
                if sol_k is not None:
                    if verbose:
                        sks = sol_k.state
                        print(f"[staged_relay] bottleneck key-chain HIT ev={ei_k}: hp={sks.hp} atk={sks.attack} def={sks.defense} keys={sks.keys[:3]} sc={sks.shop_counts}", flush=True)
                    acquired_powerups.append(sol_k)
                    cur_seeds = extract_pareto_seeds([sol_k] + cur_seeds, max_seeds=max_seeds, tower=stage_tower)
                break
    # Final barrier-guided attempt(s) toward run_stage.target_comp.
    reached: list[Node] = []
    saved_all_seeds: list[Node] | None = None
    if acquired_powerups and (deadline - perf_counter()) > 2.0:
        saved_all_seeds = cur_seeds
        best_pu = max(acquired_powerups, key=lambda n: (int(n.state.attack) + int(n.state.defense), int(n.state.keys[2]) if len(getattr(n.state, "keys", ()) or ()) >= 3 else 0, int(n.state.hp)))
        pu_anchor_yk = int(best_pu.state.keys[0]) if getattr(best_pu.state, "keys", ()) else 0
        _init_stat = max((int(n.state.attack) + int(n.state.defense) for n in seeds), default=0)
        _best_stat = int(best_pu.state.attack) + int(best_pu.state.defense)
        _strong_pus = [n for n in acquired_powerups if _best_stat > _init_stat and ((int(n.state.attack) + int(n.state.defense)) >= _best_stat - 12 or int(n.state.attack) > int(best_pu.state.attack))]
        _pu_stronger = bool(_strong_pus)
        cur_seeds = _merge_anchor_seeds(acquired_powerups[-1], acquired_powerups) if run_stage.is_final else (extract_pareto_seeds(_strong_pus, max_seeds=max_seeds, tower=stage_tower) if _pu_stronger else _merge_anchor_seeds(best_pu, cur_seeds))
        _pu_low_hp = not run_stage.is_final and int(best_pu.state.hp) < 800
        sol_pu = _run_barrier_pass(
            run_stage.target_comp, 24.0 if run_stage.is_final else 18.0,
            atk_mult=1.4 if _pu_low_hp else 2.6, def_mult=1.4 if _pu_low_hp else (1.9 if int(best_pu.state.defense) >= int(best_pu.state.attack) + 12 else 2.1),
            div_mode=0 if _pu_low_hp else 1, allow_hp=bool(run_stage.is_final or _pu_low_hp),
            stop_first=True, abs_buy_cap=None if (run_stage.is_final or pu_anchor_yk == 0 or _pu_low_hp) else bn_abs_cap,
            extra_out=reached,
        )
        if sol_pu is not None:
            reached.append(sol_pu)
        if run_stage.is_final or not (_pu_stronger and sol_pu is not None):
            cur_seeds = saved_all_seeds
            saved_all_seeds = None
    _def_over_t = any(int(nd.state.defense) >= int(nd.state.attack) + 10 for nd in cur_seeds)
    _has_esc_t = bool(not run_stage.is_final and _escalating_counter_ids(stage_tower))
    for atk_m, def_m, allow_hp, div_m, sec, cap_i in (
        ((3.4, 1.2, False, 1, 14.0, bn_abs_cap) if _def_over_t else (2.2, 2.0, False, 1, 14.0, bn_abs_cap)),
        (3.6, 1.2, False, 1, 16.0, bn_abs_cap),
        (2.8, 1.6, (not _has_esc_t) or max((int(nd.state.hp) for nd in cur_seeds), default=0) < 400, 1, 14.0, bn_abs_cap if _has_esc_t else None),
    ):
        _has_yk = any(getattr(nd.state, "keys", ()) and int(nd.state.keys[0]) > 0 for nd in reached)
        _has_hp = any(int(nd.state.hp) >= 200 for nd in reached)
        if (reached and (run_stage.is_final or (_has_yk and _has_hp and (hit_relic or not _def_over_t or len(reached) >= 2)))) or (deadline - perf_counter()) <= 1.0:
            break
        sol_t = _run_barrier_pass(
            run_stage.target_comp, min(sec, 8.0) if reached else sec,
            atk_mult=atk_m, def_mult=def_m, div_mode=div_m, allow_hp=(allow_hp or (bool(reached) and not _has_hp)),
            stop_first=(not reached or not _has_yk), abs_buy_cap=cap_i,
            min_keys=1 if (reached and not run_stage.is_final and not _has_yk) else 0,
            extra_out=reached,
        )
        if sol_t is not None:
            reached.append(sol_t)
    if saved_all_seeds is not None:
        cur_seeds = saved_all_seeds
    return reached, cur_seeds, expanded

def solve_staged_relay(
    tower: StaticTowerIR,
    *,
    total_seconds: float = 90.0,
    width: int = 60,
    milestones: Sequence[StageMilestone] | None = None,
    max_seeds: int = 10,
    min_floor_span: int = 7,
    max_stages: int = 6,
    stop_at_floor: int | None = None,
    allow_partial: bool = True,
    polish_seconds: float = 0.0,
    polish_width: int = 200,
    initial_seeds: Sequence[Node] | None = None,
    verbose: bool = False,
) -> StagedRelayResult:
    """Solve a large multi-floor tower via multi-stage Pareto frontier relay.

    Each stage runs a diverse portfolio of ``bucketed_beam_search`` passes
    seeded by the previous stage's Pareto frontier ``Node``s. Every returned
    ``Node`` keeps its full unbroken ``.parent`` chain back to ``tower.initial``,
    so ``tower.unpack_route(result.best_node)`` and
    ``tower.verify_records(recs, require_economy=True)`` work out of the box.
    """
    t0 = perf_counter()
    global_deadline = t0 + max(1.0, float(total_seconds))
    analysis = TowerAnalysis(tower)
    all_doors = frozenset(analysis.door_indices)
    plan = (
        list(milestones)
        if milestones is not None
        else discover_stage_milestones(
            tower,
            analysis,
            min_floor_span=min_floor_span,
            max_stages=max_stages,
            stop_at_floor=stop_at_floor,
        )
    )
    if not plan:
        return StagedRelayResult(
            best_node=None,
            full_solved=False,
            deepest_stage_index=-1,
            deepest_floor=int(tower.initial.at[0]),
            milestones=[],
            stage_summaries=[],
            final_seeds=[],
            total_expanded=0,
            elapsed_sec=perf_counter() - t0,
        )
    seeds: list[Node] = list(initial_seeds) if initial_seeds else [Node(tower.initial)]
    summaries: list[StageRunSummary] = []
    total_expanded = 0
    deepest_stage_idx = -1
    deepest_floor = max((_node_max_floor(nd) for nd in seeds), default=int(tower.initial.at[0]))
    deepest_node: Node | None = seeds[0] if initial_seeds else None
    full_solved = False
    floors_seq = _floor_sequence(tower)
    floor_idx_map = {f: i for i, f in enumerate(floors_seq)}
    exit_floor = int(tower.exit_at[0])
    pending: list[tuple[StageMilestone, int]] = [
        (st, 0)
        for st in plan
        if (not initial_seeds) or st.is_final or int(st.max_floor) >= deepest_floor
    ]
    executed_plan: list[StageMilestone] = []
    prev_reached_floor = deepest_floor
    seed_history: list[list[Node]] = []
    bottleneck_tried: set[tuple[int, int | None]] = set()
    rollback_tried: set[tuple[int, int | None]] = set()
    while pending:
        stage, b_depth = pending.pop(0)
        idx = len(executed_plan)
        now = perf_counter()
        rem_total = global_deadline - now
        if rem_total <= 0.15:
            break
        stages_left = len(pending) + 1
        # Cap initial attempt on wide (>= 4 floor) stages so they bisect promptly if needed,
        # while giving narrow bottleneck stages up to 42s.
        base_budget = rem_total / stages_left
        span_floors = floor_idx_map.get(stage.max_floor, len(floors_seq) - 1) - floor_idx_map.get(prev_reached_floor, 0)
        stage_prog = floor_idx_map.get(stage.max_floor, len(floors_seq) - 1) / max(1, len(floors_seq) - 1)
        if stage.is_final and stages_left == 1:
            if b_depth < 3 and span_floors >= 3 and len(floors_seq) >= 20:
                stage_budget = min(rem_total, 20.0)
            elif len(floors_seq) >= 20 and rem_total > 45.0:
                stage_budget = min(rem_total, 26.0)
            else:
                stage_budget = rem_total
        elif b_depth == 0 and span_floors >= 5:
            _cap0 = 6.0 if (len(floors_seq) >= 25 and stage_prog < 0.5) else (10.0 if len(floors_seq) >= 25 else 14.0)
            stage_budget = min(rem_total, max(min(base_budget, _cap0), min(_cap0, rem_total * 0.10)))
        elif b_depth == 0 and span_floors >= 4:
            _cap1 = 6.0 if (len(floors_seq) >= 25 and stage_prog < 0.5) else (14.0 if len(floors_seq) >= 25 else 20.0)
            stage_budget = min(rem_total, max(min(base_budget, _cap1), min(_cap1, rem_total * 0.14)))
        elif b_depth >= 1 and len(floors_seq) >= 25 and span_floors >= 3:
            stage_budget = min(rem_total, 6.0 if stage_prog < 0.5 else 10.0)
        elif b_depth >= 1 and len(floors_seq) >= 25 and stage_prog >= 0.5 and span_floors >= 2:
            stage_budget = min(rem_total, 18.0)
        elif b_depth >= 1 and len(floors_seq) >= 25 and stage_prog >= 0.5:
            stage_budget = min(rem_total, 20.0)
        elif b_depth >= 1 and len(floors_seq) >= 25:
            stage_budget = min(rem_total, 8.5 if span_floors >= 2 else 10.0)
        elif b_depth >= 1:
            stage_budget = min(rem_total, min(30.0, max(base_budget, min(30.0, rem_total * 0.20))))
        elif len(floors_seq) >= 25 and stage_prog >= 0.5:
            stage_budget = min(rem_total, min(24.0, max(base_budget, min(24.0, rem_total * 0.18))))
        else:
            stage_budget = min(rem_total, min(48.0, max(base_budget, min(48.0, rem_total * 0.28))))
        stage_start = perf_counter()
        stage_deadline = min(global_deadline, stage_start + stage_budget)
        # If breakable walls are present in this stage's mask, check in O(1) whether the
        # stage target is topologically reachable without breaking any wall; if so, prefer
        # the lean no-breakable mask first to avoid branching on hundreds of redundant walls.
        base_mask = stage.allowed_event_mask
        brk_mask = getattr(tower, "breakable_mask", 0)
        eff_mask = base_mask
        if brk_mask:
            full_base = base_mask if base_mask is not None else analysis.all_events_mask
            cand_no_brk = full_base & ~brk_mask
            exit_cid = getattr(tower, "parts", {}).get(tower.exit_at)
            boss_idx_chk = next((i for i, e in enumerate(tower.events) if e.at == tower.boss_at), -1,)
            def _reaches_stage_goal(test_mask: int) -> bool:
                if not getattr(tower, "cell_prereqs", None):
                    vis_chk, _, _ = analysis.init_reach(test_mask, seeds[0].state.at)
                    if stage.target_comp is not None:
                        return bool(vis_chk & stage.target_comp)
                    return exit_cid is not None and bool(vis_chk & (1 << exit_cid))
                cur_m = int(seeds[0].state.done)
                while True:
                    vis_chk, rc_chk, _ = analysis.init_reach(cur_m, seeds[0].state.at)
                    if stage.target_comp is not None:
                        if vis_chk & stage.target_comp:
                            return True
                    elif exit_cid is not None and (vis_chk & (1 << exit_cid)):
                        return True
                    elif boss_idx_chk >= 0 and (((rc_chk & test_mask) >> boss_idx_chk) & 1):
                        return True
                    add_m = rc_chk & test_mask & ~cur_m
                    if not add_m:
                        return False
                    cur_m |= add_m
            if cand_no_brk != full_base and _reaches_stage_goal(cand_no_brk):
                eff_mask = (base_mask & ~brk_mask) if base_mask is not None else cand_no_brk
            else:
                brk_by_flt = getattr(tower, "breakable_by_filter", None) or {}
                cur_full = full_base
                stripped_bits = 0
                for _flt, flt_m in sorted(brk_by_flt.items(), key=lambda kv: -int(kv[1]).bit_count()):
                    cand_flt = cur_full & ~int(flt_m)
                    if cand_flt != cur_full and _reaches_stage_goal(cand_flt):
                        cur_full = cand_flt
                        stripped_bits |= int(flt_m)
                if stripped_bits:
                    eff_mask = (base_mask & ~stripped_bits) if base_mask is not None else cur_full
        skipped_brk = eff_mask != base_mask
        eff_stage = (
            StageMilestone(
                index=stage.index,
                max_floor=stage.max_floor,
                next_floor=stage.next_floor,
                target_comp=stage.target_comp,
                allowed_event_mask=eff_mask,
                reasons=stage.reasons,
                is_final=stage.is_final,
            )
            if skipped_brk
            else stage
        )
        stage_tower, stage_analysis = _scope_stage_view(tower, analysis, eff_stage, seeds=seeds)
        reached_nodes: list[Node] = []
        fallback_pool: list[Node] = []
        has_brk_tool = skipped_brk and _stage_has_break_tool(tower, base_mask, seeds)
        sp_slots_brk = {
            int(sl)
            for sl, spec in (getattr(tower, "spatial_tool_by_slot", None) or {}).items()
            if hasattr(spec, "target_filter")
        }
        held_brk_tool = bool(
            skipped_brk
            and sp_slots_brk
            and any(
                sl < len(getattr(nd.state, "tools", ()) or ()) and int(nd.state.tools[sl]) > 0
                for nd in seeds
                for sl in sp_slots_brk
            )
        )
        # Only reserve budget upfront for bonus breakable-wall enrichment when a seed already
        # holds a break tool; completeness fallback when lean fails still uses has_brk_tool.
        lean_deadline = (min(stage_deadline, stage_start + stage_budget * 0.65) if has_brk_tool else stage_deadline)
        stage_expanded = _run_stage_profiles(
            stage_tower,
            stage_analysis,
            eff_stage,
            width=width,
            all_doors=all_doors,
            seeds=seeds,
            deadline=lean_deadline,
            reached_nodes=reached_nodes,
            fallback_pool=fallback_pool,
        )
        # Completeness fallback & cross-stage breakable-resource preservation:
        # 1) If the lean no-breakable pass failed to reach the stage target (and a break
        #    tool exists), always fall back to the full base_mask (with breakable walls).
        # 2) On intermediate stages where a break tool is available, also run a bounded
        #    full base_mask pass so Pareto seeds retain resources hidden behind walls
        #    for downstream stages (even across one-way drops).
        if has_brk_tool:
            rem_after_lean = stage_deadline - perf_counter()
            if not reached_nodes and rem_after_lean > 0.1:
                full_tower, full_analysis = _scope_stage_view(tower, analysis, stage, seeds=seeds)
                stage_expanded += _run_stage_profiles(
                    full_tower,
                    full_analysis,
                    stage,
                    width=width,
                    all_doors=all_doors,
                    seeds=seeds,
                    deadline=stage_deadline,
                    reached_nodes=reached_nodes,
                    fallback_pool=fallback_pool,
                )
            elif (held_brk_tool and reached_nodes and not stage.is_final and rem_after_lean > 0.15):
                stage_brk_count = (
                    (base_mask & brk_mask).bit_count()
                    if base_mask is not None
                    else brk_mask.bit_count()
                )
                bonus_budget = min(rem_after_lean, max(0.8, stage_budget * 0.25))
                bonus_deadline = min(stage_deadline, perf_counter() + bonus_budget)
                full_tower, full_analysis = _scope_stage_view(tower, analysis, stage, seeds=seeds)
                stage_expanded += _run_stage_profiles(
                    full_tower,
                    full_analysis,
                    stage,
                    width=width,
                    all_doors=all_doors,
                    seeds=seeds,
                    deadline=bonus_deadline,
                    reached_nodes=reached_nodes,
                    fallback_pool=fallback_pool,
                    max_profiles=2,
                    force_no_stop_on_first=(stage_brk_count <= 32),
                )
        total_expanded += stage_expanded
        stage_elapsed = perf_counter() - stage_start
        reached = bool(reached_nodes)
        if reached:
            next_seeds = extract_pareto_seeds(reached_nodes, max_seeds=max_seeds, tower=tower)
            if stage.is_final:
                best_stage_node = max(next_seeds, key=lambda n: (n.state.at == tower.exit_at, int(n.state.hp)),)
            else:
                best_stage_node = next_seeds[0]
            deepest_stage_idx = idx
            deepest_node = best_stage_node
            deepest_floor = max(
                deepest_floor,
                stage.next_floor if stage.next_floor is not None else stage.max_floor,
                _node_max_floor(best_stage_node),
            )
            if stage.is_final and best_stage_node.state.at == tower.exit_at:
                full_solved = True
        else:
            next_seeds = []
            best_stage_node = None
        summaries.append(
            StageRunSummary(
                stage_index=idx,
                max_floor=stage.max_floor,
                next_floor=stage.next_floor,
                is_final=stage.is_final,
                reasons=stage.reasons,
                input_seeds=len(seeds),
                reached_count=len(reached_nodes),
                retained_seeds=len(next_seeds),
                best_hp=int(best_stage_node.state.hp) if best_stage_node is not None else None,
                best_atk=int(best_stage_node.state.attack) if best_stage_node is not None else None,
                best_def=int(best_stage_node.state.defense) if best_stage_node is not None else None,
                best_tools_total=(
                    sum(int(x) for x in (getattr(best_stage_node.state, "tools", ()) or ()))
                    + int(getattr(best_stage_node.state, "bombs", 0))
                    if best_stage_node is not None
                    else None
                ),
                expanded=stage_expanded,
                elapsed_sec=round(stage_elapsed, 3),
                reached=reached,
            )
        )
        if verbose:
            print(
                f"[staged_relay] stage={idx} max_f={stage.max_floor}->{stage.next_floor} "
                f"reached={reached} seeds={len(next_seeds)}/{len(reached_nodes)} "
                f"best_hp={summaries[-1].best_hp} atk={summaries[-1].best_atk} "
                f"def={summaries[-1].best_def} exp={stage_expanded} t={stage_elapsed:.2f}s",
                flush=True,
            )
        executed_plan.append(stage)
        if not reached:
            lo_i = floor_idx_map.get(prev_reached_floor, 0)
            hi_i = floor_idx_map.get(stage.max_floor, len(floors_seq) - 1)
            if (( (b_depth < 3 and (hi_i - lo_i) >= 2) or (b_depth <= 3 and (hi_i - lo_i) == 1 and lo_i > 0))
                and (global_deadline - perf_counter()) > 8.0
            ):
                mid_i = (lo_i + hi_i) // 2
                mid_f = floors_seq[mid_i]
                nxt_f = floors_seq[mid_i + 1] if mid_i + 1 < len(floors_seq) else None
                already_tried_mid = any(s.max_floor == mid_f and s.next_floor == nxt_f for s in executed_plan)
                t_comp = (
                    0
                    if (mid_f >= stage.max_floor or already_tried_mid)
                    else _portal_targets_from_floor(tower, analysis, mid_f, nxt_f, exit_floor)
                )
                if t_comp:
                    mid_stage = StageMilestone(
                        index=len(executed_plan),
                        max_floor=mid_f,
                        next_floor=nxt_f,
                        target_comp=t_comp,
                        allowed_event_mask=_event_mask_up_to_floor(tower, mid_f),
                        reasons=("adaptive_bisect",),
                        is_final=False,
                    )
                    if verbose:
                        print(
                            f"[staged_relay] adaptive bisect: {prev_reached_floor}->{stage.max_floor} "
                            f"via mid_f={mid_f}->{nxt_f} (depth={b_depth + 1})",
                            flush=True,
                        )
                    pending.insert(0, (stage, b_depth + 1))
                    pending.insert(0, (mid_stage, b_depth + 1))
                    continue
            # Narrow bottleneck recovery: when floor bisection can no longer split the
            # stage, run generic topological barrier-guided crucial-asset sub-goals
            # (uncollected equipment / spatial tools / rare keys / boss-multiplier relics) and retry.
            exit_cid_bn = getattr(tower, "parts", {}).get(tower.exit_at)
            bn_target_comp = (
                stage.target_comp
                if stage.target_comp is not None
                else ((1 << exit_cid_bn) if exit_cid_bn is not None else None)
            )
            bn_key = (int(stage.max_floor), bn_target_comp)
            rem_bn = global_deadline - perf_counter()
            if (bn_target_comp is not None and bn_key not in bottleneck_tried and rem_bn > 12.0):
                bottleneck_tried.add(bn_key)
                has_rb_fallback = bool(seed_history and bn_key not in rollback_tried)
                if stage.is_final and not pending:
                    bn_budget = (
                        min(rem_bn * 0.55, 75.0)
                        if (has_rb_fallback and rem_bn > 36.0)
                        else max(12.0, rem_bn - 1.0)
                    )
                else:
                    bn_budget = (
                        min(rem_bn * 0.68, 50.0)
                        if (has_rb_fallback and rem_bn > 48.0)
                        else min(rem_bn - 1.0, 110.0)
                    )
                bn_start = perf_counter()
                use_full_bn = bool(skipped_brk and _stage_has_break_tool(tower, base_mask, seeds))
                if use_full_bn:
                    bn_tower, bn_analysis = _scope_stage_view(tower, analysis, stage, seeds=seeds)
                    bn_src = stage
                else:
                    bn_tower, bn_analysis = stage_tower, stage_analysis
                    bn_src = eff_stage
                bn_run_stage = bn_src if bn_src.target_comp is not None else StageMilestone(
                    index=bn_src.index, max_floor=bn_src.max_floor, next_floor=bn_src.next_floor,
                    target_comp=bn_target_comp, allowed_event_mask=bn_src.allowed_event_mask,
                    reasons=bn_src.reasons, is_final=bn_src.is_final,
                )
                bn_reached, bn_seeds, bn_exp = _run_bottleneck_crucial_subgoals(
                    bn_tower, bn_analysis, bn_run_stage, width=width, all_doors=all_doors,
                    seeds=seeds, deadline=bn_start + bn_budget, max_seeds=max_seeds, verbose=verbose,
                )
                total_expanded += bn_exp
                if bn_reached:
                    next_seeds = extract_pareto_seeds(bn_reached, max_seeds=max_seeds, tower=tower)
                    if stage.is_final:
                        best_stage_node = max(
                            next_seeds,
                            key=lambda n: (n.state.at == tower.exit_at, int(n.state.hp)),
                        )
                        if best_stage_node.state.at == tower.exit_at:
                            full_solved = True
                    else:
                        best_stage_node = next_seeds[0]
                    deepest_stage_idx = idx
                    deepest_node = best_stage_node
                    deepest_floor = max(
                        deepest_floor,
                        stage.next_floor if stage.next_floor is not None else stage.max_floor,
                        _node_max_floor(best_stage_node),
                    )
                    if verbose:
                        print(
                            f"[staged_relay] bottleneck recovery HIT max_f={stage.max_floor}->{stage.next_floor} "
                            f"hp={best_stage_node.state.hp} atk={best_stage_node.state.attack} "
                            f"def={best_stage_node.state.defense} exp={bn_exp} t={perf_counter() - bn_start:.2f}s",
                            flush=True,
                        )
                    prev_reached_floor = max(prev_reached_floor, stage.max_floor)
                    seed_history.append(list(seeds))
                    seeds = next_seeds
                    continue
                if (
                    not bn_reached
                    and seed_history
                    and bn_key not in rollback_tried
                    and (global_deadline - perf_counter()) > 15.0
                ):
                    rollback_tried.add(bn_key)
                    rb_recovered = False
                    rb_loop_deadline = perf_counter() + 75.0
                    rb_step_caps = (40.0, 20.0, 15.0)
                    for _rb_step, _step_cap in enumerate(rb_step_caps):
                        if not seed_history or (global_deadline - perf_counter()) <= 15.0:
                            break
                        rb_start = perf_counter()
                        rb_rem = global_deadline - rb_start
                        if stage.is_final and not pending:
                            rb_budget = max(12.0, rb_rem - 1.0)
                        else:
                            rb_loop_rem = rb_loop_deadline - rb_start
                            if rb_loop_rem <= 5.0:
                                break
                            rb_budget = min(rb_rem - 1.0, rb_loop_rem, _step_cap)
                        rb_seeds = seed_history.pop()
                        if verbose:
                            print(
                                f"[staged_relay] dead-end rollback retry#{_rb_step + 1} max_f={stage.max_floor}->{stage.next_floor} "
                                f"using prev_seeds={len(rb_seeds)} budget={rb_budget:.1f}s",
                                flush=True,
                            )
                        rb_reached, _rb_out, rb_exp = _run_bottleneck_crucial_subgoals(
                            bn_tower,
                            bn_analysis,
                            bn_run_stage,
                            width=width,
                            all_doors=all_doors,
                            seeds=rb_seeds,
                            deadline=rb_start + rb_budget,
                            max_seeds=max_seeds,
                            verbose=verbose,
                        )
                        total_expanded += rb_exp
                        if rb_reached:
                            next_seeds = extract_pareto_seeds(rb_reached, max_seeds=max_seeds, tower=tower)
                            if stage.is_final:
                                best_stage_node = max(
                                    next_seeds,
                                    key=lambda n: (n.state.at == tower.exit_at, int(n.state.hp)),
                                )
                                if best_stage_node.state.at == tower.exit_at:
                                    full_solved = True
                            else:
                                best_stage_node = next_seeds[0]
                            deepest_stage_idx = idx
                            deepest_node = best_stage_node
                            deepest_floor = max(
                                deepest_floor,
                                stage.next_floor if stage.next_floor is not None else stage.max_floor,
                                _node_max_floor(best_stage_node),
                            )
                            if verbose:
                                print(
                                    f"[staged_relay] rollback recovery HIT max_f={stage.max_floor}->{stage.next_floor} "
                                    f"hp={best_stage_node.state.hp} atk={best_stage_node.state.attack} "
                                    f"def={best_stage_node.state.defense} exp={rb_exp} t={perf_counter() - rb_start:.2f}s",
                                    flush=True,
                                )
                            prev_reached_floor = max(prev_reached_floor, stage.max_floor)
                            seeds = next_seeds
                            rb_recovered = True
                            break
                    if rb_recovered:
                        continue
            break
        prev_reached_floor = max(prev_reached_floor, stage.max_floor)
        seed_history.append(list(seeds))
        seeds = next_seeds
        if full_solved:
            break
    final_node = deepest_node if (full_solved or allow_partial) else None
    if final_node is not None and polish_seconds > 0.0:
        final_node = polish_relay_boundaries(
            tower,
            final_node,
            analysis=analysis,
            seconds=float(polish_seconds),
            width=int(polish_width),
            require_complete=full_solved,
        )
    return StagedRelayResult(
        best_node=final_node,
        full_solved=full_solved,
        deepest_stage_index=deepest_stage_idx,
        deepest_floor=deepest_floor,
        milestones=executed_plan if executed_plan else plan,
        stage_summaries=summaries,
        final_seeds=seeds if deepest_stage_idx >= 0 else [],
        total_expanded=total_expanded,
        elapsed_sec=round(perf_counter() - t0, 3),
    )

class _DeferredWalkEventMap(dict):
    """``event_at`` view hiding verified unspawned walk cells from ``.get()``
    while keeping ``__getitem__`` intact for strict event resolution."""

    def __init__(self, base: dict, unspawned_walk_cells: frozenset):
        super().__init__(base)
        self._unspawned = unspawned_walk_cells

    def get(self, key, default=None):
        if key in self._unspawned:
            return default
        return super().get(key, default)

def _verify_records_with_deferred_spawns(verify_view: StaticTowerIR, recs: list[dict],):
    """Run ``verify_view.verify_records(recs, require_economy=True)``.

    If ``verify_records`` raises ``blocked walk`` strictly on a deferred-spawn
    cell (an event in ``verify_view.event_prereqs`` whose prerequisite has not
    yet fired when the player walks across the empty tile), validate every
    deferred-spawn walk strictly against ``event_prereqs`` and re-run full
    ``verify_records(require_economy=True)`` with ``_DeferredWalkEventMap``.
    Returns the ``(final_state, ..., lowest_hp)`` tuple from ``verify_records``.
    """
    try:
        return verify_view.verify_records(recs, require_economy=True)
    except ValueError as exc:
        err = exc.args[0] if exc.args else None
        prereqs = getattr(verify_view, "event_prereqs", None) or {}
        if not (isinstance(err, tuple) and len(err) == 3 and err[1] == "blocked walk" and prereqs):
            raise
        target_cell = err[2]
        ev_idx = verify_view.event_at.get(target_cell)
        if ev_idx is None or ev_idx not in prereqs:
            raise
    # Strictly verify that every walked deferred-spawn cell is either already done
    # or not yet spawned at the moment of traversal, then run full verify_records.
    prereqs = getattr(verify_view, "event_prereqs", None) or {}
    deferred_cells = {pos: idx for pos, idx in verify_view.event_at.items() if idx in prereqs}
    verified_unspawned: set[tuple[int, int, int]] = set()
    done_mask = int(verify_view.initial.done)
    pos_to_idx = verify_view.event_at
    for step, rec in enumerate(recs, 1):
        for move in rec.get("步行", ()):
            tgt = tuple(move["踏入"])
            d_idx = deferred_cells.get(tgt)
            if d_idx is not None and not (done_mask & (1 << d_idx)):
                req = prereqs[d_idx]
                if (done_mask & req) == req:
                    raise ValueError((step, "blocked walk", tgt))
                verified_unspawned.add(tgt)
        ev_pos = rec.get("事件格")
        if ev_pos is not None:
            e_i = pos_to_idx.get(tuple(ev_pos))
            if e_i is not None:
                done_mask |= 1 << e_i
    relaxed_view = copy.copy(verify_view)
    relaxed_view.event_at = _DeferredWalkEventMap(verify_view.event_at, frozenset(verified_unspawned))
    return relaxed_view.verify_records(recs, require_economy=True)

def relay_node_to_records(
    tower: StaticTowerIR,
    node: Node,
    *,
    require_complete: bool = True,
) -> list[dict]:
    """Unpack a relay ``Node`` into step-by-step verified replay records.

    When ``require_complete=True`` (full tower exit reached), validates full
    objective completion and runs ``verify_records(recs, require_economy=True)``.
    When ``require_complete=False`` (intermediate milestone ``Node``), unpacks
    all step records and verifies every single step through
    ``verify_records(recs, require_economy=True)`` against a shallow milestone
    view whose ``exit_at`` matches ``node.state.at``.
    """
    if require_complete:
        recs = list(tower.replay(node))
        _verify_records_with_deferred_spawns(tower, recs)
        return recs
    verify_view = copy.copy(tower)
    verify_view.exit_at = node.state.at
    verify_view.required = 0
    recs: list[dict] = []
    gen = verify_view.replay(node)
    try:
        for rec in gen:
            recs.append(rec)
    except RuntimeError as exc:
        if "did not finish the required objectives" not in str(exc):
            raise
    if recs and recs[-1].get("结算落点") is not None:
        verify_view.exit_at = tuple(recs[-1]["结算落点"])
    _verify_records_with_deferred_spawns(verify_view, recs)
    return recs

def _has_unbroken_chain(node: Node, initial_state) -> bool:
    """Verify ``node`` traces back to ``initial_state`` via unbroken ``.parent`` links."""
    cur = node
    seen: set[int] = set()
    while cur.parent is not None:
        oid = id(cur)
        if oid in seen:
            return False
        seen.add(oid)
        cur = cur.parent
    return cur.state == initial_state

def _extract_chain(node: Node) -> list[Node]:
    """Return the root-to-leaf ``Node`` chain from ``tower.initial`` to ``node``."""
    chain: list[Node] = []
    cur: Node | None = node
    seen: set[int] = set()
    while cur is not None:
        oid = id(cur)
        if oid in seen:
            break
        seen.add(oid)
        chain.append(cur)
        cur = cur.parent
    chain.reverse()
    return chain

def _seam_window_dp_polish(
    tower: StaticTowerIR,
    node: Node,
    *,
    deadline: float,
    max_window_events: int = 10,
    max_states: int = 128,
    require_complete: bool = True,
) -> Node:
    """Exact dominance-pruned local reordering over floor-transition seam windows.

    Identifies floor-transition indices along ``node``'s chain, extracts windows
    of pure event steps (<= ``max_window_events``) straddling each seam, and runs
    a bounded layer DP over permutations of those window events. Whenever a
    reordering reaches the exact same ``done`` mask with strictly better HP and
    no worse stats/resources, it replays the remaining suffix and validates the
    full stitched route via ``relay_node_to_records``.
    """
    best = node
    chain = _extract_chain(best)
    if len(chain) < 3:
        return best
    # Find indices where the player's floor changes (natural stage/zone seams).
    seam_indices: list[int] = []
    for i in range(1, len(chain)):
        if int(chain[i].state.at[0]) != int(chain[i - 1].state.at[0]):
            seam_indices.append(i)
    if not seam_indices:
        return best
    half = max(2, max_window_events // 2)
    tried_spans: set[tuple[int, int]] = set()
    for seam in seam_indices:
        if perf_counter() >= deadline:
            break
        lo = max(0, seam - half)
        hi = min(len(chain) - 1, seam + half)
        # Shrink window to pure integer-event steps (skip shop/tool/special actions).
        while lo < seam and any(not isinstance(chain[k].event, int) for k in range(lo + 1, hi + 1)):
            if not isinstance(chain[lo + 1].event, int):
                lo += 1
            else:
                hi -= 1
        if hi - lo < 2 or hi - lo > max_window_events:
            continue
        if any(not isinstance(chain[k].event, int) for k in range(lo + 1, hi + 1)):
            continue
        if (lo, hi) in tried_spans:
            continue
        tried_spans.add((lo, hi))
        start_node = chain[lo]
        end_node = chain[hi]
        win_mask = int(end_node.state.done) & ~int(start_node.state.done)
        n_win = win_mask.bit_count()
        if n_win < 2 or n_win > max_window_events:
            continue
        # Layer DP over exact subsets of win_mask.
        layer: dict[tuple, Node] = {
            (start_node.state.done, start_node.state.attack, start_node.state.defense, start_node.state.keys, start_node.state.gold, start_node.state.xp): start_node
        }
        for _ in range(n_win):
            if perf_counter() >= deadline or not layer:
                break
            nxt_layer: dict[tuple, Node] = {}
            for cur_n in layer.values():
                s = cur_n.state
                rem = win_mask & ~int(s.done)
                if not rem:
                    continue
                for ev_idx, orig in tower.available(s.done, s.at):
                    if not (rem & (1 << ev_idx)):
                        continue
                    ns = tower.resolve(s, ev_idx, orig)
                    if ns is None or int(ns.hp) <= 0:
                        continue
                    sig = (ns.done, ns.attack, ns.defense, ns.keys, ns.gold, ns.xp)
                    prev = nxt_layer.get(sig)
                    if prev is None or int(ns.hp) > int(prev.state.hp):
                        nxt_layer[sig] = Node(ns, parent=cur_n, event=ev_idx)
            if len(nxt_layer) > max_states:
                top = sorted(nxt_layer.items(), key=lambda kv: int(kv[1].state.hp), reverse=True)[:max_states]
                nxt_layer = dict(top)
            layer = nxt_layer
        # Check if any reordered endpoint strictly dominates end_node.
        end_s = end_node.state
        best_win_cand: Node | None = None
        for cand_n in layer.values():
            cs = cand_n.state
            if cs.done != end_s.done:
                continue
            if int(cs.hp) <= int(end_s.hp):
                continue
            if int(cs.attack) < int(end_s.attack) or int(cs.defense) < int(end_s.defense):
                continue
            if int(cs.ward) < int(end_s.ward) or int(cs.rank) < int(end_s.rank):
                continue
            if int(cs.gold) < int(end_s.gold) or int(cs.xp) < int(end_s.xp):
                continue
            if int(getattr(cs, "bombs", 0)) < int(getattr(end_s, "bombs", 0)):
                continue
            if any(int(a) < int(b) for a, b in zip(cs.keys, end_s.keys)):
                continue
            if any(int(a) < int(b) for a, b in zip(getattr(cs, "tools", ()) or (), getattr(end_s, "tools", ()) or ())):
                continue
            if hi == len(chain) - 1 and cs.at != end_s.at:
                continue
            if best_win_cand is None or int(cs.hp) > int(best_win_cand.state.hp):
                best_win_cand = cand_n
        if best_win_cand is None:
            continue
        # Replay the suffix chain[hi+1:] onto best_win_cand.
        stitched = best_win_cand
        ok_suffix = True
        for k in range(hi + 1, len(chain)):
            ev = chain[k].event
            if not isinstance(ev, int):
                ok_suffix = False
                break
            avail = {idx: orig for idx, orig in tower.available(stitched.state.done, stitched.state.at)}
            if ev not in avail:
                ok_suffix = False
                break
            ns = tower.resolve(stitched.state, ev, avail[ev])
            if ns is None or int(ns.hp) <= 0:
                ok_suffix = False
                break
            stitched = Node(ns, parent=stitched, event=ev)
        if not ok_suffix or int(stitched.state.hp) <= int(best.state.hp):
            continue
        if not _has_unbroken_chain(stitched, tower.initial):
            continue
        try:
            relay_node_to_records(tower, stitched, require_complete=require_complete)
        except Exception:
            continue
        best = stitched
        chain = _extract_chain(best)
    return best

def polish_relay_boundaries(
    tower: StaticTowerIR,
    node: Node,
    *,
    analysis: TowerAnalysis | None = None,
    seconds: float = 8.0,
    width: int = 200,
    require_complete: bool = True,
) -> Node:
    """Polish a stitched multi-stage relay ``Node`` across stage seams via local reordering + LNS.

    Combines exact dominance-pruned floor-seam window DP (``_seam_window_dp_polish``)
    with read-only ``mota.lns_polish.windowed_exact_polish`` and accepts a candidate
    strictly when:
    1) ``cand.state.hp > best.state.hp``,
    2) ``cand`` preserves an unbroken ``.parent`` chain back to ``tower.initial``, and
    3) ``relay_node_to_records(tower, cand, require_complete=require_complete)`` passes
       full economy + walk verification without errors.
    """
    if node is None or seconds <= 0.0:
        return node
    t0 = perf_counter()
    total_budget = max(0.2, float(seconds))
    deadline = t0 + total_budget
    best = _seam_window_dp_polish(tower, node, deadline=t0 + total_budget * 0.45, require_complete=require_complete,)
    if perf_counter() >= deadline - 0.05:
        return best
    if require_complete:
        view = tower
        view_analysis = analysis if analysis is not None else TowerAnalysis(tower)
    else:
        view = copy.copy(tower)
        view.exit_at = best.state.at
        view.required = 0
        view_analysis = TowerAnalysis(view)
    try:
        cand = windowed_exact_polish(
            view,
            view_analysis,
            best,
            deadline=deadline,
            width=max(32, int(width)),
            enable_macros=False,
        )
    except Exception:
        return best
    if cand is None or cand is best:
        return best
    if int(cand.state.hp) <= int(best.state.hp):
        return best
    if not _has_unbroken_chain(cand, tower.initial):
        return best
    try:
        relay_node_to_records(tower, cand, require_complete=require_complete)
    except Exception:
        return best
    return cand

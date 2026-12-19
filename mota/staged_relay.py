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
from collections import deque
from dataclasses import dataclass, field
from time import perf_counter
from typing import Callable, Iterable, Sequence

from mota.ir import Node, StaticTowerIR
from mota.lns_polish import windowed_exact_polish
from mota.static_solver import (
    TowerAnalysis,
    _shop_exchange_priority,
    _smooth_stat_priority,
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
    if preferred_next_floor is not None:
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
    break_slot_indices = {
        n_regular_tools + idx
        for idx, sp in enumerate(sp_defs)
        if type(sp).__name__ == "BreakSpec"
    }
    init_tools = getattr(tower.initial, "tools", ()) or ()
    has_break_tool = any(
        slot < len(init_tools) and int(init_tools[slot]) > 0
        for slot in break_slot_indices
    )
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
    """Bitmask of permanent strategic events (cross/special items/pct_stat/major equipment) in ``tower``."""
    if tower is None:
        return 0
    mask = int(getattr(tower, "cross_event_mask", 0) or 0)
    for idx, ev in enumerate(getattr(tower, "events", ()) or ()):
        if ev.kind in ("item", "pct_stat"):
            mask |= 1 << idx
        elif (
            ev.kind == "stat"
            and isinstance(ev.value, tuple)
            and len(ev.value) >= 2
            and int(ev.value[1]) >= 20
        ):
            # Major mid/late-game equipment spikes (e.g. +20/+40/+100 swords & shields)
            # save multiple escalating shop buys without perturbing early +10 gear routing.
            mask |= 1 << idx
    return mask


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
    keys_sum = sum(
        int(x) * (1 if i == 0 else (3 if i == 1 else 8))
        for i, x in enumerate(keys_tuple)
    )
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
    """Retain a diverse Pareto-frontier set of relay seeds across resource axes.

    Covers:
    - Fewest escalating shop buys (anti-inflation anchor)
    - Most crucial strategic items (cross / special items / pct_stat + spatial tools)
    - Highest HP pool
    - Highest ATK / highest DEF / highest ATK+DEF
    - Highest preserved spatial tools + bombs
    - Highest preserved keys and economic reserve (gold + xp)
    - Remaining slots from non-dominated Pareto frontier ordered by composite potential
    """
    dedup: dict[tuple, Node] = {}
    for nd in nodes:
        if nd is None:
            continue
        s = nd.state
        key = (
            s.done,
            s.at,
            s.attack,
            s.defense,
            s.ward,
            s.keys,
            getattr(s, "bombs", 0),
            getattr(s, "wands", 0),
            getattr(s, "tools", ()),
            getattr(s, "shop_counts", ()),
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
        # Composite potential: rewards crucial items, penalizes escalating shop inflation,
        # balances stats/tools/gold alongside HP instead of sorting purely by local HP.
        comp = (
            v[0]
            + 30 * (v[1] + v[2])
            + 120 * v[3]
            + 500 * v[7]
            + 260 * v[6]
            + int(0.5 * v[5])
        )
        return (v[7], comp, v[0])

    if len(pool) <= max_seeds:
        pool.sort(key=_potential_score, reverse=True)
        return pool

    # Filter to Pareto-non-dominated frontier when multiple distinct nodes exist.
    pareto: list[Node] = []
    for n in pool:
        vn = vecs[id(n)]
        dominated = False
        for m in pool:
            if m is n:
                continue
            if _dominates(vecs[id(m)], vn):
                dominated = True
                break
        if not dominated:
            pareto.append(n)
    if not pareto:
        pareto = pool

    selected: list[Node] = []
    seen_ids: set[int] = set()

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
    _pick_best(
        lambda n: (
            sum(
                int(x) * (1 if i == 1 else 3)
                for i, x in enumerate(getattr(n.state, "keys", ()) or ())
                if i >= 1
            ),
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
    if not local_shops:
        base_fn = _smooth_stat_priority(analysis, atk_mult / 1.5, def_mult / 1.5, key_weight=0.2)

        def _no_shop_prio(node: Node, spares) -> float:
            s = node.state
            val = float(base_fn(node, spares))
            if floor_w:
                val += floor_w * min(int(s.at[0]), max_floor + 1)
            if tool_w:
                t_cnt = (
                    sum(int(x) for x in (getattr(s, "tools", ()) or ()))
                    + int(getattr(s, "bombs", 0))
                    + int(getattr(s, "wands", 0))
                )
                val += tool_w * t_cnt
            if crucial_mask and crucial_w:
                val += crucial_w * (int(s.done) & crucial_mask).bit_count()
            return val

        return _no_shop_prio

    counts_ref = (
        base_shop_counts
        if base_shop_counts is not None
        else getattr(tower.initial, "shop_counts", ())
    )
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
    base_key_w = max(40.0, 0.25 * pot_scale)
    key_weights = [
        base_key_w * (1.0 if k_i == 0 else (2.0 if k_i == 1 else 5.0))
        for k_i in range(num_keys)
    ]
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
    gold_rate = hp_rates.get("gold", 0.0) * gold_mult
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

    def _prio(node: Node, spares) -> float:
        s = node.state
        val = float(s.hp)
        val += atk_mult * atk_unit * int(s.attack)
        val += def_mult * def_unit * int(s.defense)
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
            val += floor_w * min(int(s.at[0]), max_floor + 1)
        if tool_w:
            t_cnt = (
                sum(int(x) for x in (getattr(s, "tools", ()) or ()))
                + int(getattr(s, "bombs", 0))
                + int(getattr(s, "wands", 0))
            )
            val += tool_w * t_cnt
        if crucial_mask and crucial_w:
            val += crucial_w * (int(s.done) & crucial_mask).bit_count()
        if infl_items and (
            inflation_penalty_w > 0.0
            or soft_buy_cap is not None
            or abs_buy_cap is not None
        ):
            sc = getattr(s, "shop_counts", ()) or ()
            for cid, ratio, ref_unit, base_k in infl_items:
                if cid < len(sc):
                    k = int(sc[cid])
                    dk = max(0, k - base_k)
                    if dk > 0:
                        if inflation_penalty_w > 0.0:
                            # Mild linear cost for initial essential buys in this zone,
                            # quadratic brake kicking in after dk > 3 so early zones
                            # never blow up the shared escalating counter.
                            quad_excess = max(0, dk - 3)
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
        return val

    return _prio


def _make_stage_profiles(
    tower: StaticTowerIR,
    analysis: TowerAnalysis,
    stage: StageMilestone,
    *,
    base_shop_counts: tuple[int, ...] | None = None,
) -> list[tuple[str, Callable, bool, int]]:
    """Build diverse (name, priority_fn, allow_hp_buys, diversity_mode) profiles for a stage."""
    use_tools = bool(getattr(tower, "spatial_tool_defs", None) or getattr(tower, "uses_bomb_state", False))
    mf = stage.max_floor
    inflation_ratios = {} if stage.is_final else _analyze_shared_counter_inflation(tower, mf)
    crucial_mask = _crucial_item_event_mask(tower)
    crucial_w = 1500.0 if crucial_mask else 0.0
    # Non-final stages disable HP shop buys by default to avoid wasting escalating shop counters.
    allow_hp_default = bool(stage.is_final)

    if inflation_ratios and not stage.is_final:
        max_ratio = max(r for r, _ in inflation_ratios.values())
        # Per-zone frugal cap when a much higher-yield shop exists on upper floors.
        frugal_cap = 3 if max_ratio >= 3.5 else (6 if max_ratio >= 2.0 else None)
        early_abs_cap = 3 if max_ratio >= 3.5 else None
        profiles: list[tuple[str, Callable, bool, int]] = [
            (
                "local_frugal_strict",
                _stage_local_shop_priority(
                    tower, analysis, mf,
                    atk_mult=1.9,
                    def_mult=2.0 if max_ratio >= 3.0 else 2.5,
                    key_cost_scale=0.55, gold_mult=1.0,
                    floor_w=0.0 if max_ratio >= 3.0 else 45.0, tool_w=45.0 if use_tools else 0.0,
                    inflation_ratios=inflation_ratios, inflation_penalty_w=0.14 if max_ratio >= 3.0 else 0.08,
                    crucial_mask=crucial_mask, crucial_w=crucial_w,
                    soft_buy_cap=frugal_cap,
                    abs_buy_cap=early_abs_cap,
                    base_shop_counts=base_shop_counts,
                ),
                False,
                0,
            ),
            (
                "local_frugal_key_saver",
                _stage_local_shop_priority(
                    tower, analysis, mf,
                    atk_mult=2.0 if max_ratio >= 3.0 else 2.2,
                    def_mult=1.9 if max_ratio >= 3.0 else 2.2,
                    key_cost_scale=0.75, gold_mult=1.0,
                    floor_w=0.0 if max_ratio >= 3.0 else 45.0, tool_w=55.0 if use_tools else 0.0,
                    inflation_ratios=inflation_ratios, inflation_penalty_w=0.08 if max_ratio >= 3.0 else 0.06,
                    crucial_mask=crucial_mask, crucial_w=crucial_w,
                    abs_buy_cap=early_abs_cap,
                    base_shop_counts=base_shop_counts,
                    rare_key_mode=True,
                    rare_key_boost=2.2 if max_ratio < 3.0 else 1.0,
                ),
                False,
                0,
            ),
            (
                "local_frugal_atk",
                _stage_local_shop_priority(
                    tower, analysis, mf,
                    atk_mult=2.6 if max_ratio >= 3.0 else 3.0,
                    def_mult=1.4 if max_ratio >= 3.0 else 1.6,
                    key_cost_scale=0.45 if max_ratio >= 3.0 else 0.55, gold_mult=0.95,
                    floor_w=25.0, tool_w=40.0 if use_tools else 0.0,
                    inflation_ratios=inflation_ratios, inflation_penalty_w=0.05 if max_ratio >= 3.0 else 0.03,
                    crucial_mask=crucial_mask, crucial_w=crucial_w,
                    base_shop_counts=base_shop_counts,
                    rare_key_mode=(max_ratio < 3.0),
                ),
                False,
                0,
            ),
            (
                "local_frugal_climb",
                _stage_local_shop_priority(
                    tower, analysis, mf,
                    atk_mult=2.0 if max_ratio >= 3.0 else 2.2,
                    def_mult=1.9 if max_ratio >= 3.0 else 2.1,
                    key_cost_scale=0.60, gold_mult=0.9,
                    floor_w=120.0, tool_w=25.0 if use_tools else 0.0,
                    inflation_ratios=inflation_ratios, inflation_penalty_w=0.05 if max_ratio >= 3.0 else 0.04,
                    crucial_mask=crucial_mask, crucial_w=crucial_w,
                    soft_buy_cap=frugal_cap if max_ratio >= 3.0 else None,
                    abs_buy_cap=early_abs_cap if max_ratio >= 3.0 else None,
                    base_shop_counts=base_shop_counts,
                    rare_key_mode=True,
                ),
                False,
                0,
            ),
            (
                "local_frugal_rescue",
                _stage_local_shop_priority(
                    tower, analysis, mf,
                    atk_mult=1.8, def_mult=1.8, key_cost_scale=0.45, gold_mult=1.0,
                    floor_w=60.0, tool_w=25.0 if use_tools else 0.0,
                    inflation_ratios=inflation_ratios, inflation_penalty_w=0.04,
                    crucial_mask=crucial_mask, crucial_w=crucial_w,
                    base_shop_counts=base_shop_counts,
                ),
                True,
                0,
            ),
        ]
        return profiles

    profiles = [
        (
            "local_hp_bal",
            _stage_local_shop_priority(
                tower, analysis, mf,
                atk_mult=1.7, def_mult=1.6, key_cost_scale=0.5, gold_mult=1.0,
                floor_w=0.0, tool_w=0.0,
                crucial_mask=crucial_mask, crucial_w=crucial_w,
                base_shop_counts=base_shop_counts,
            ),
            allow_hp_default,
            0,
        ),
        (
            "local_def_heavy",
            _stage_local_shop_priority(
                tower, analysis, mf,
                atk_mult=1.4, def_mult=2.2, key_cost_scale=0.5, gold_mult=1.0,
                floor_w=10.0, tool_w=30.0 if use_tools else 0.0,
                crucial_mask=crucial_mask, crucial_w=crucial_w,
                base_shop_counts=base_shop_counts,
            ),
            allow_hp_default,
            0,
        ),
        (
            "local_atk_focus",
            _stage_local_shop_priority(
                tower, analysis, mf,
                atk_mult=2.6, def_mult=1.0, key_cost_scale=0.35, gold_mult=0.95,
                floor_w=15.0, tool_w=30.0 if use_tools else 0.0,
                crucial_mask=crucial_mask, crucial_w=crucial_w,
                base_shop_counts=base_shop_counts,
            ),
            allow_hp_default,
            0,
        ),
    ]
    if use_tools:
        profiles.append(
            (
                "local_tool_saver",
                _stage_local_shop_priority(
                    tower, analysis, mf,
                    atk_mult=1.7, def_mult=1.6, key_cost_scale=0.6, gold_mult=1.0,
                    floor_w=12.0, tool_w=180.0,
                    crucial_mask=crucial_mask, crucial_w=crucial_w,
                    base_shop_counts=base_shop_counts,
                ),
                allow_hp_default,
                0,
            )
        )
    profiles.append(
        (
            "local_fast_climb",
            _stage_local_shop_priority(
                tower, analysis, mf,
                atk_mult=1.7, def_mult=1.6, key_cost_scale=0.4, gold_mult=0.9,
                floor_w=60.0, tool_w=20.0 if use_tools else 0.0,
                crucial_mask=crucial_mask, crucial_w=crucial_w * 0.7,
                base_shop_counts=base_shop_counts,
            ),
            True,
            0,
        )
    )
    return profiles


def _node_max_floor(node: Node) -> int:
    """Return the highest floor visited along a node's state position."""
    return int(node.state.at[0])


def _scope_stage_view(
    tower: StaticTowerIR,
    analysis: TowerAnalysis,
    stage: StageMilestone,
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
        hz_ev_mask = getattr(tower, "zone_source_mask", 0) | getattr(tower, "pincer_source_mask", 0)
        has_ev_hz = bool(hz_ev_mask & mask)
        has_cell_hz = any(
            int(pos[0]) <= stage.max_floor
            for pos in (getattr(tower, "cell_hazards", None) or ())
        )
        if not has_ev_hz and not has_cell_hz:
            t_st = copy.copy(tower)
            t_st.has_any_hazards = False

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

        # Within the active stage shops, mask out strictly lower-yield shops that share
        # an escalating counter_id and currency with a strictly higher-yield shop already
        # present in this stage (preserves shop_idx alignment while preventing early-zone
        # 1x/2x shops from hijacking gold right after entering a 2x/4x/5x shop zone).
        esc_cids = set(_escalating_counter_ids(tower))
        if esc_cids and a_st.shops and hasattr(a_st, "shop_vis_mask"):
            best_yield: dict[tuple[int, str], float] = {}
            shop_yields: list[tuple[int, str, float] | None] = []
            for sh in a_st.shops:
                cid = int(getattr(sh, "counter_id", -1))
                cur = str(getattr(sh, "currency", "gold"))
                if cid not in esc_cids:
                    shop_yields.append(None)
                    continue
                g = max(
                    (
                        float(getattr(opt, "attack", 0))
                        + float(getattr(opt, "defense", 0))
                        + float(getattr(opt, "ward", 0))
                        for opt in (getattr(sh, "options", ()) or ())
                    ),
                    default=0.0,
                )
                shop_yields.append((cid, cur, g))
                key_cc = (cid, cur)
                if g > best_yield.get(key_cc, 0.0):
                    best_yield[key_cc] = g
            dominated_indices = [
                si
                for si, info in enumerate(shop_yields)
                if info is not None and info[2] > 0.0 and info[2] < best_yield.get((info[0], info[1]), 0.0)
            ]
            if dominated_indices:
                if a_st is analysis:
                    a_st = copy.copy(analysis)
                vm = list(a_st.shop_vis_mask)
                for si in dominated_indices:
                    if si < len(vm):
                        vm[si] = 0
                a_st.shop_vis_mask = tuple(vm)

    return t_st, a_st


def _stage_has_break_tool(
    tower: StaticTowerIR,
    stage_mask: int | None,
    seeds: Sequence[Node],
) -> bool:
    """Return True if any BreakSpec tool is held in ``seeds`` or obtainable in ``stage_mask``."""
    tool_defs = getattr(tower, "spatial_tool_defs", None) or ()
    break_indices = [
        ti for ti, spec in enumerate(tool_defs) if hasattr(spec, "target_filter")
    ]
    if not break_indices:
        return False
    break_set = set(break_indices)
    for ti in break_indices:
        spec = tool_defs[ti]
        if getattr(spec, "reusable", False):
            return True
        for node in seeds:
            tools = getattr(node.state, "tools", ()) or ()
            if ti < len(tools) and int(tools[ti]) > 0:
                return True
    trade_td = getattr(tower, "trade_tool_deltas", None) or {}
    for ev_idx, ev in enumerate(tower.events):
        if stage_mask is not None and not (stage_mask & (1 << ev_idx)):
            continue
        if ev.kind == "tool" and isinstance(ev.value, tuple) and len(ev.value) >= 2:
            if int(ev.value[0]) in break_set and int(ev.value[1]) > 0:
                return True
        td = trade_td.get(ev_idx)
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
    key_pos = [
        i
        for i, nd in enumerate(seeds)
        if sum(int(k) for k in (getattr(nd.state, "keys", ()) or ())) > 0
    ]
    anchor_pool = key_pos if key_pos else list(range(len(seeds)))
    best_idx = max(
        anchor_pool,
        key=lambda i: (float(prio_fn(seeds[i], None)), int(seeds[i].state.hp)),
    )
    anchor_done = done_counts[best_idx]
    cluster = [seeds[best_idx]]
    for i, nd in enumerate(seeds):
        if i != best_idx and abs(done_counts[i] - anchor_done) <= max_done_gap:
            cluster.append(nd)
    return cluster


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
    profiles = _make_stage_profiles(stage_tower, stage_analysis, run_stage, base_shop_counts=base_sc)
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
            "local_frugal_atk": 1,
            "local_frugal_key_saver": 2,
            "local_frugal_strict": 3,
            "local_frugal_rescue": 4,
        }
        ordered_profiles.sort(key=lambda p: _deep_order.get(p[0], 5))

    def _frontier_window_mask(base_mask: int | None, span: int) -> int | None:
        if base_mask is None:
            return None
        win_lo = max(1, int(run_stage.max_floor) - span)
        win_mask = 0
        for ev_idx, ev in enumerate(stage_tower.events):
            if not ((base_mask >> ev_idx) & 1):
                continue
            ev_fl = int(ev.at[0])
            if (
                ev_fl >= win_lo
                or ev.kind in ("item", "pct_stat", "tool")
                or (ev.kind == "key" and isinstance(ev.value, int) and ev.value >= 1)
                or (
                    ev.kind == "stat"
                    and isinstance(ev.value, tuple)
                    and len(ev.value) >= 2
                    and int(ev.value[1]) >= 10
                )
            ):
                win_mask |= (1 << ev_idx)
        return win_mask if win_mask else base_mask

    for p_idx, (p_name, prio_fn, allow_hp, div_mode) in enumerate(ordered_profiles):
        # Skip HP-buying rescue profile on intermediate stages once frugal profiles already succeeded.
        if p_name == "local_frugal_rescue" and reached_nodes and not run_stage.is_final:
            continue
        # Also skip aggressive floor-rush climber once clean frugal profiles already
        # reached the stage with at least one key-positive seed.
        if p_name == "local_frugal_climb" and reached_nodes and not run_stage.is_final:
            has_key_seed = any(
                sum(int(k) for k in (getattr(nd.state, "keys", ()) or ())) > 0
                for nd in reached_nodes
            )
            if has_key_seed:
                continue
        p_now = perf_counter()
        p_rem = deadline - p_now
        if p_rem <= 0.1:
            break
        profiles_left = len(ordered_profiles) - p_idx
        has_key_seed = any(
            sum(int(k) for k in (getattr(nd.state, "keys", ()) or ())) > 0
            for nd in reached_nodes
        )
        if not reached_nodes and profiles_left > 1:
            p_budget = p_rem / profiles_left
        elif not run_stage.is_final and reached_nodes and has_key_seed:
            # Once the stage is already solved with at least one key-positive seed, cap
            # secondary diversity profiles so surplus time rolls over to deeper stages,
            # while giving key_saver enough time to produce a rare-key-preserving seed.
            if p_name == "local_frugal_key_saver":
                cap_sec = 12.0 if run_stage.max_floor >= 12 else 5.0
            else:
                cap_sec = 8.5 if len(reached_nodes) < 2 else 4.5
            p_budget = min(p_rem / profiles_left, cap_sec)
        else:
            p_budget = p_rem / profiles_left
        p_deadline = min(deadline, p_now + p_budget)
        anchor_out: dict = {}
        # On intermediate stages, once an earlier profile already secured a fast hit, let the
        # key_saver / diversity profile run briefly without stop_on_first so the Pareto frontier
        # also includes rich high-HP / rare-key / crucial-item seeds (not just depth-1 stair rush).
        enrich_pass = (
            (not run_stage.is_final)
            and bool(reached_nodes)
            and (
                (p_name == "local_frugal_key_saver" and run_stage.max_floor < 14)
                or (not p_name.startswith("local_frugal_") and p_idx == 1)
            )
        )
        stop_flag = False if (force_no_stop_on_first or enrich_pass) else (
            (not run_stage.is_final)
            or (p_name == "local_fast_climb" and not reached_nodes)
        )
        p_width = width
        p_event_mask = run_stage.allowed_event_mask
        # Rolling frontier window mask for deep-floor climb/atk/rescue profiles:
        # On deep stages (max_floor >= 14), 100+ uncollected low-floor potions/gems
        # otherwise dominate the beam over brief negative-HP advances on the frontier
        # floor. Restricting climb/atk/rescue profiles to a generic rolling window
        # (while always retaining crucial items/tools/pct_stats and rare keys on lower
        # floors; shops & portals remain unrestricted) lets the beam push through
        # frontier combat/equipment gates cleanly without losing full-tower legality.
        if not run_stage.is_final and p_event_mask is not None and run_stage.max_floor >= 14:
            if p_name == "local_frugal_climb":
                p_event_mask = _frontier_window_mask(p_event_mask, 9)
            elif p_name in ("local_frugal_strict", "local_frugal_atk", "local_frugal_key_saver"):
                p_event_mask = _frontier_window_mask(p_event_mask, 9)
            elif p_name == "local_frugal_rescue" and not reached_nodes:
                p_event_mask = _frontier_window_mask(p_event_mask, 9)
        eff_div_mode = 1 if (p_name == "local_frugal_atk" and not run_stage.is_final and run_stage.max_floor >= 14) else div_mode
        p_seeds = _select_profile_seed_cluster(seeds, prio_fn)
        sol_node, near_node, exp = bucketed_beam_search(
            stage_tower,
            stage_analysis,
            width=p_width,
            allowed_doors=all_doors,
            priority_fn=prio_fn,
            start_node=p_seeds[0],
            start_nodes=p_seeds[1:] if len(p_seeds) > 1 else None,
            deadline=p_deadline,
            allowed_event_mask=p_event_mask,
            target_comp=run_stage.target_comp,
            stop_on_first=stop_flag,
            allow_hp_buys=allow_hp,
            diversity_mode=eff_div_mode,
            anchor_pool_out=anchor_out,
            shop_hoard_macro=(
                not allow_hp
                and eff_div_mode == 0
                and p_name != "local_frugal_climb"
                and not (p_name == "local_frugal_atk" and run_stage.max_floor >= 14)
            ),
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
    # Key-starvation recovery: if an intermediate stage only found 0-key seeds (which
    # frequently softlock on key-gated next floors), run a bounded key-preserving climb
    # pass to secure at least one key-positive Pareto seed before advancing.
    if (
        not run_stage.is_final
        and reached_nodes
        and not any(
            sum(int(k) for k in (getattr(nd.state, "keys", ()) or ())) > 0
            for nd in reached_nodes
        )
    ):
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
        rec_deadline = perf_counter() + 14.0
        rec_seeds = _select_profile_seed_cluster(seeds, key_rec_prio)
        sol_rec, near_rec, exp_rec = bucketed_beam_search(
            stage_tower,
            stage_analysis,
            width=width,
            allowed_doors=all_doors,
            priority_fn=key_rec_prio,
            start_node=rec_seeds[0],
            start_nodes=rec_seeds[1:] if len(rec_seeds) > 1 else None,
            deadline=rec_deadline,
            allowed_event_mask=run_stage.allowed_event_mask,
            target_comp=run_stage.target_comp,
            stop_on_first=False,
            allow_hp_buys=False,
            diversity_mode=0,
            shop_hoard_macro=True,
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
        crucial_m = int(getattr(stage_tower, "cross_event_mask", 0) or 0)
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
                    and 20 <= int(ev.value[1]) <= 60
                ):
                    crucial_m |= (1 << ev_idx)
                    equip_m |= (1 << ev_idx)
        done_by_any_reached = 0
        for nd in reached_nodes:
            done_by_any_reached |= int(nd.state.done)
        cross_only = (int(getattr(stage_tower, "cross_event_mask", 0) or 0) & stage_m) & ~done_by_any_reached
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

            c_deadline = perf_counter() + pass_sec
            c_anchors: dict = {}
            c_seeds = _select_profile_seed_cluster(seeds, crucial_prio)
            sol_c, near_c, exp_c = bucketed_beam_search(
                stage_tower,
                stage_analysis,
                width=width,
                allowed_doors=all_doors,
                priority_fn=crucial_prio,
                start_node=c_seeds[0],
                start_nodes=c_seeds[1:] if len(c_seeds) > 1 else None,
                deadline=c_deadline,
                allowed_event_mask=c_mask,
                target_comp=run_stage.target_comp,
                stop_on_first=False,
                allow_hp_buys=False,
                diversity_mode=0,
                anchor_pool_out=c_anchors,
                shop_hoard_macro=False,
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
                ]
                if crucial_hits:
                    def _in_target_comp(nd: Node) -> bool:
                        if not run_stage.target_comp:
                            return False
                        cid = stage_tower.parts.get(nd.state.at)
                        return cid is not None and bool(run_stage.target_comp & (1 << cid))

                    crucial_hits.sort(
                        key=lambda nd: (
                            _in_target_comp(nd),
                            int(nd.state.hp),
                        ),
                        reverse=True,
                    )
                    for cand in crucial_hits[:2]:
                        reached_nodes.append(cand)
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
        if not ((allowed_mask >> ei) & 1) or ev.kind not in ("monster", "door"):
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
            if ev.kind not in ("monster", "door"):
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
            if (
                ev.kind == "monster"
                and isinstance(ev.value, tuple)
                and len(ev.value) >= 3
            ):
                hop1_mon_defs.append(int(ev.value[2]))
        elif d == 2:
            hop2_mask |= 1 << ei
    return hop1_mask, hop2_mask, hop1_mon_defs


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
    if run_stage.max_floor >= 14:
        win_lo = max(1, int(run_stage.max_floor) - 9)
        win_mask = 0
        for ei, ev in enumerate(stage_tower.events):
            if not ((base_mask >> ei) & 1):
                continue
            if (
                int(ev.at[0]) >= win_lo
                or ev.kind in ("item", "pct_stat", "tool")
                or (ev.kind == "key" and isinstance(ev.value, int) and ev.value >= 1)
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

    done_any = 0
    for nd in seeds:
        done_any |= int(nd.state.done)
    cross_m = int(getattr(stage_tower, "cross_event_mask", 0) or 0)
    has_red_key = any(
        len(getattr(nd.state, "keys", ()) or ()) >= 3 and int(nd.state.keys[2]) > 0
        for nd in seeds
    )
    cur_atk = max(int(nd.state.attack) for nd in seeds)

    # Discover uncollected crucial assets on floors <= run_stage.max_floor.
    candidates: list[tuple[int, int, int, int, int]] = []
    for ei, ev in enumerate(stage_tower.events):
        if not ((base_mask >> ei) & 1) or ((done_any >> ei) & 1):
            continue
        is_cross = bool((cross_m >> ei) & 1)
        is_red = (not has_red_key) and ev.kind == "key" and isinstance(ev.value, int) and ev.value >= 2
        is_equip = (
            ev.kind == "stat"
            and isinstance(ev.value, tuple)
            and len(ev.value) >= 2
            and 20 <= int(ev.value[1]) <= 60
        )
        if not (is_cross or is_red or is_equip):
            continue
        cid = stage_tower.parts.get(ev.at)
        if cid is None:
            continue
        t_comp = 1 << cid
        h1, _h2, h1_defs = _compute_target_barrier_masks(
            stage_tower, stage_analysis, t_comp, win_mask, max_hops=2
        )
        if not h1:
            continue
        unk = [d for d in h1_defs if d >= cur_atk and d <= cur_atk + 30]
        need_atk = (min(unk) + 1) if unk else 0
        # Order: permanent power-ups (equipment, boss-multiplier relics) before consumable rare keys
        # so the stronger post-relic seed can cleanly fetch rare keys without losing them.
        kind_rank = 0 if is_equip else (1 if is_cross else 2)
        candidates.append((1 if need_atk > cur_atk else 0, need_atk, kind_rank, ei, t_comp))

    candidates.sort()
    infl_r = _analyze_shared_counter_inflation(stage_tower, run_stage.max_floor)
    crucial_m = _crucial_item_event_mask(stage_tower)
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
    ) -> Node | None:
        nonlocal expanded
        now = perf_counter()
        rem = deadline - now
        if rem <= 0.5:
            return None
        pass_deadline = min(deadline, now + min(budget_sec, rem))
        h1, h2, h1_defs = _compute_target_barrier_masks(
            stage_tower, stage_analysis, target_comp, win_mask, max_hops=2
        )
        c_atk = max(int(nd.state.attack) for nd in cur_seeds)
        unk = [d for d in h1_defs if d >= c_atk and d <= c_atk + 30]
        need_atk = (min(unk) + 1) if unk else 0
        sc0 = getattr(cur_seeds[0].state, "shop_counts", ()) or ()
        base_sc = (
            tuple(
                min(int(getattr(nd.state, "shop_counts", sc0)[i]) for nd in cur_seeds)
                for i in range(len(sc0))
            )
            if sc0
            else None
        )
        bp = _stage_local_shop_priority(
            stage_tower,
            stage_analysis,
            run_stage.max_floor,
            atk_mult=atk_mult,
            def_mult=def_mult,
            key_cost_scale=0.85,
            gold_mult=1.0,
            floor_w=10.0,
            inflation_ratios=infl_r,
            inflation_penalty_w=0.0 if need_atk > c_atk else (0.04 if infl_r else 0.0),
            crucial_mask=crucial_m,
            crucial_w=2500.0 if crucial_m else 0.0,
            base_shop_counts=base_sc,
            rare_key_mode=True,
            rare_key_boost=2.0 if run_stage.max_floor >= 12 else 1.0,
        )

        def _gp(node: Node, spares) -> float:
            v = float(bp(node, spares))
            s = node.state
            done = int(s.done)
            if need_atk > 0:
                v += need_atk_w * min(int(s.attack), need_atk + 2)
                if int(s.attack) >= need_atk:
                    v += 2500.0
            if h1:
                v += 1500.0 * (done & h1).bit_count()
            if h2 and (need_atk == 0 or int(s.attack) >= need_atk):
                v += 600.0 * (done & h2).bit_count()
            return v

        pass_mask = win_mask
        if need_atk > c_atk and pass_mask != base_mask:
            # When an ATK threshold must be crossed, also include all ATK gems on lower floors.
            for ei, ev in enumerate(stage_tower.events):
                if (
                    ((base_mask >> ei) & 1)
                    and not ((pass_mask >> ei) & 1)
                    and ev.kind == "stat"
                    and isinstance(ev.value, tuple)
                    and len(ev.value) >= 2
                    and int(ev.value[0]) == 2
                    and int(ev.value[1]) > 0
                ):
                    pass_mask |= 1 << ei

        bn_seeds = _select_profile_seed_cluster(cur_seeds, _gp)
        sol, _near, exp = bucketed_beam_search(
            stage_tower,
            stage_analysis,
            width=max(width, 80) if need_atk > c_atk else width,
            allowed_doors=all_doors,
            priority_fn=_gp,
            start_node=bn_seeds[0],
            start_nodes=bn_seeds[1:] if len(bn_seeds) > 1 else None,
            deadline=pass_deadline,
            allowed_event_mask=pass_mask,
            target_comp=target_comp,
            stop_on_first=stop_first,
            allow_hp_buys=allow_hp,
            diversity_mode=div_mode,
            shop_hoard_macro=False,
        )
        expanded += exp
        return sol

    # Acquire up to 3 uncollected crucial assets sequentially.
    acquired_powerup: Node | None = None
    for _gated, need_atk, kind_rank, ei, t_comp in candidates[:3]:
        if deadline - perf_counter() <= 8.0:
            break
        ev = stage_tower.events[ei]
        sub_budget = 30.0 if need_atk > 0 else (10.0 if kind_rank == 0 else 18.0)
        atk_m = 4.0 if need_atk > 0 else (2.4 if kind_rank == 1 else 2.0)
        def_m = 1.4 if need_atk > 0 else 2.2
        sol_sub = _run_barrier_pass(
            t_comp,
            sub_budget,
            atk_mult=atk_m,
            def_mult=def_m,
            div_mode=1 if (need_atk > 0 or kind_rank == 1) else 0,
            allow_hp=False,
            stop_first=(kind_rank != 0),
        )
        if sol_sub is not None:
            if verbose:
                ss = sol_sub.state
                print(
                    f"[staged_relay] bottleneck subgoal HIT ev={ei} ({ev.kind}@{ev.at}): "
                    f"hp={ss.hp} atk={ss.attack} def={ss.defense} keys={ss.keys[:3]} sc={ss.shop_counts}",
                    flush=True,
                )
            if kind_rank in (0, 1):
                acquired_powerup = sol_sub
            cur_seeds = extract_pareto_seeds(
                [sol_sub] + cur_seeds, max_seeds=max_seeds, tower=stage_tower
            )

    # If a permanent power-up / relic was acquired on a branch that still lacks an uncollected
    # rare key, chain a fast rare-key fetch directly from that stronger seed so the final
    # barrier pass has BOTH the relic and the rare key.
    if acquired_powerup is not None and (deadline - perf_counter()) > 10.0:
        ap_s = acquired_powerup.state
        ap_has_red = len(getattr(ap_s, "keys", ()) or ()) >= 3 and int(ap_s.keys[2]) > 0
        if not ap_has_red:
            for _g, _na, kr, ei_k, tc_k in candidates:
                if kr != 2 or ((int(ap_s.done) >> ei_k) & 1):
                    continue
                saved_seeds = cur_seeds
                cur_seeds = [acquired_powerup]
                sol_k = _run_barrier_pass(
                    tc_k,
                    12.0,
                    atk_mult=2.2,
                    def_mult=2.0,
                    div_mode=0,
                    allow_hp=False,
                    stop_first=True,
                )
                cur_seeds = saved_seeds
                if sol_k is not None:
                    if verbose:
                        sk = sol_k.state
                        ev_k = stage_tower.events[ei_k]
                        print(
                            f"[staged_relay] bottleneck chain-key HIT ev={ei_k} ({ev_k.kind}@{ev_k.at}): "
                            f"hp={sk.hp} atk={sk.attack} def={sk.defense} keys={sk.keys[:3]} sc={sk.shop_counts}",
                            flush=True,
                        )
                    cur_seeds = extract_pareto_seeds(
                        [sol_k] + cur_seeds, max_seeds=max_seeds, tower=stage_tower
                    )
                break

    # Final barrier-guided attempt(s) toward run_stage.target_comp.
    reached: list[Node] = []
    for atk_m, def_m, allow_hp, div_m, sec in (
        (2.8, 2.0, False, 1, 22.0),
        (2.4, 2.2, True, 1, 16.0),
    ):
        if reached or (deadline - perf_counter()) <= 1.0:
            break
        sol_t = _run_barrier_pass(
            run_stage.target_comp,
            sec,
            atk_mult=atk_m,
            def_mult=def_m,
            div_mode=div_m,
            allow_hp=allow_hp,
            stop_first=True,
        )
        if sol_t is not None:
            reached.append(sol_t)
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

    seeds: list[Node] = [Node(tower.initial)]
    summaries: list[StageRunSummary] = []
    total_expanded = 0
    deepest_stage_idx = -1
    deepest_floor = int(tower.initial.at[0])
    deepest_node: Node | None = None
    full_solved = False

    floors_seq = _floor_sequence(tower)
    floor_idx_map = {f: i for i, f in enumerate(floors_seq)}
    exit_floor = int(tower.exit_at[0])
    pending: list[tuple[StageMilestone, int]] = [(st, 0) for st in plan]
    executed_plan: list[StageMilestone] = []
    prev_reached_floor = int(tower.initial.at[0])
    bottleneck_tried: set[tuple[int, int | None]] = set()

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
        if stage.is_final and stages_left == 1:
            stage_budget = rem_total
        elif b_depth == 0 and span_floors >= 5:
            stage_budget = min(rem_total, max(min(base_budget, 14.0), min(14.0, rem_total * 0.12)))
        elif b_depth == 0 and span_floors >= 4:
            stage_budget = min(rem_total, max(min(base_budget, 20.0), min(20.0, rem_total * 0.16)))
        else:
            stage_budget = min(rem_total, max(base_budget, min(48.0, rem_total * 0.28)))
        stage_start = perf_counter()
        stage_deadline = min(global_deadline, stage_start + stage_budget)

        # If breakable walls are present in this stage's mask, check in O(1) whether the
        # stage target is topologically reachable without breaking any wall; if so, prefer
        # the lean no-breakable mask first to avoid branching on hundreds of redundant walls.
        base_mask = stage.allowed_event_mask
        brk_mask = getattr(tower, "breakable_mask", 0)
        eff_mask = base_mask
        if brk_mask:
            cand_no_brk = (
                (base_mask & ~brk_mask)
                if base_mask is not None
                else (analysis.all_events_mask & ~brk_mask)
            )
            if cand_no_brk != base_mask:
                vis_chk, _, _ = analysis.init_reach(cand_no_brk, seeds[0].state.at)
                if stage.target_comp is not None:
                    can_skip_brk = bool(vis_chk & stage.target_comp)
                else:
                    exit_cid = getattr(tower, "parts", {}).get(tower.exit_at)
                    can_skip_brk = exit_cid is not None and bool(vis_chk & (1 << exit_cid))
                if can_skip_brk:
                    eff_mask = cand_no_brk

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

        stage_tower, stage_analysis = _scope_stage_view(tower, analysis, eff_stage)
        reached_nodes: list[Node] = []
        fallback_pool: list[Node] = []
        has_brk_tool = skipped_brk and _stage_has_break_tool(tower, base_mask, seeds)
        # Only reserve budget for full base_mask fallback when a break tool is actually
        # available in this stage; otherwise breaking walls is impossible and 100% of
        # stage_budget belongs to the lean pass.
        lean_deadline = (
            min(stage_deadline, stage_start + stage_budget * 0.65)
            if has_brk_tool
            else stage_deadline
        )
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
                full_tower, full_analysis = _scope_stage_view(tower, analysis, stage)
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
            elif (
                reached_nodes
                and not stage.is_final
                and rem_after_lean > 0.15
            ):
                stage_brk_count = (
                    (base_mask & brk_mask).bit_count()
                    if base_mask is not None
                    else brk_mask.bit_count()
                )
                bonus_budget = min(rem_after_lean, max(0.8, stage_budget * 0.25))
                bonus_deadline = min(stage_deadline, perf_counter() + bonus_budget)
                full_tower, full_analysis = _scope_stage_view(tower, analysis, stage)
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
                best_stage_node = max(
                    next_seeds,
                    key=lambda n: (n.state.at == tower.exit_at, int(n.state.hp)),
                )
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
            if (
                b_depth < 2
                and (hi_i - lo_i) >= 2
                and (global_deadline - perf_counter()) > 8.0
            ):
                mid_i = (lo_i + hi_i) // 2
                mid_f = floors_seq[mid_i]
                nxt_f = floors_seq[mid_i + 1] if mid_i + 1 < len(floors_seq) else None
                t_comp = _portal_targets_from_floor(tower, analysis, mid_f, nxt_f, exit_floor)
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
            # (uncollected equipment / rare keys / boss-multiplier relics) and retry.
            bn_key = (int(stage.max_floor), stage.target_comp)
            rem_bn = global_deadline - perf_counter()
            if (
                not stage.is_final
                and stage.target_comp is not None
                and bn_key not in bottleneck_tried
                and rem_bn > 12.0
            ):
                bottleneck_tried.add(bn_key)
                bn_budget = min(rem_bn - 1.0, 110.0)
                bn_start = perf_counter()
                bn_reached, bn_seeds, bn_exp = _run_bottleneck_crucial_subgoals(
                    stage_tower,
                    stage_analysis,
                    eff_stage,
                    width=width,
                    all_doors=all_doors,
                    seeds=seeds,
                    deadline=bn_start + bn_budget,
                    max_seeds=max_seeds,
                    verbose=verbose,
                )
                total_expanded += bn_exp
                if bn_reached:
                    next_seeds = extract_pareto_seeds(
                        bn_reached, max_seeds=max_seeds, tower=tower
                    )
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
                    seeds = next_seeds
                    continue
            break
        prev_reached_floor = max(prev_reached_floor, stage.max_floor)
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


def _verify_records_with_deferred_spawns(
    verify_view: StaticTowerIR,
    recs: list[dict],
):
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
        if not (
            isinstance(err, tuple)
            and len(err) == 3
            and err[1] == "blocked walk"
            and prereqs
        ):
            raise
        target_cell = err[2]
        ev_idx = verify_view.event_at.get(target_cell)
        if ev_idx is None or ev_idx not in prereqs:
            raise

    # Strictly verify that every walked deferred-spawn cell is either already done
    # or not yet spawned at the moment of traversal, then run full verify_records.
    prereqs = getattr(verify_view, "event_prereqs", None) or {}
    deferred_cells = {
        pos: idx for pos, idx in verify_view.event_at.items() if idx in prereqs
    }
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
    relaxed_view.event_at = _DeferredWalkEventMap(
        verify_view.event_at, frozenset(verified_unspawned)
    )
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
    best = _seam_window_dp_polish(
        tower,
        node,
        deadline=t0 + total_budget * 0.45,
        require_complete=require_complete,
    )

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

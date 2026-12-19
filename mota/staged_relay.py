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

    for ev in tower.events:
        f = int(ev.at[0])
        if ev.kind == "stat_reset":
            _add(f, 5.0, "stat_reset")
        elif ev.kind == "gauntlet":
            _add(f, 6.0, "gauntlet")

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


def _seed_feature_vec(node: Node) -> tuple[int, int, int, int, int, int]:
    """Multi-objective feature vector for Pareto frontier seed retention."""
    s = node.state
    tools_sum = sum(int(x) for x in (getattr(s, "tools", ()) or ())) + int(getattr(s, "bombs", 0))
    keys_sum = sum(int(x) for x in (getattr(s, "keys", ()) or ()))
    econ = int(getattr(s, "gold", 0)) + int(getattr(s, "xp", 0))
    return (
        int(s.hp),
        int(s.attack),
        int(s.defense),
        tools_sum,
        keys_sum,
        econ,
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
) -> list[Node]:
    """Retain a diverse Pareto-frontier set of relay seeds across resource axes.

    Covers:
    - Highest HP pool
    - Highest ATK / highest DEF / highest ATK+DEF
    - Highest preserved spatial tools + bombs
    - Highest preserved keys and economic reserve (gold + xp)
    - Remaining slots from non-dominated Pareto frontier ordered by composite diversity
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
    if len(pool) <= max_seeds:
        pool.sort(key=lambda n: (n.state.hp, n.state.attack + n.state.defense), reverse=True)
        return pool

    vecs = {id(n): _seed_feature_vec(n) for n in pool}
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

    # Anchor specialists across all major resource dimensions.
    _pick_best(lambda n: (n.state.hp, n.state.attack + n.state.defense))
    _pick_best(lambda n: (n.state.attack, n.state.hp, n.state.defense))
    _pick_best(lambda n: (n.state.defense, n.state.hp, n.state.attack))
    _pick_best(lambda n: (n.state.attack + n.state.defense, n.state.hp))
    _pick_best(lambda n: (vecs[id(n)][3], n.state.hp, n.state.attack + n.state.defense))  # tools + bombs
    _pick_best(lambda n: (vecs[id(n)][4], n.state.hp, n.state.attack + n.state.defense))  # keys
    _pick_best(lambda n: (vecs[id(n)][5], n.state.hp, n.state.attack + n.state.defense))  # gold + xp

    # Fill remaining slots from remaining Pareto nodes, then general pool by HP + stats.
    rem_pareto = [n for n in pareto if id(n) not in seen_ids]
    rem_pareto.sort(
        key=lambda n: (
            n.state.hp + 25 * (n.state.attack + n.state.defense) + 80 * vecs[id(n)][3],
            n.state.hp,
        ),
        reverse=True,
    )
    for n in rem_pareto:
        if len(selected) >= max_seeds:
            break
        seen_ids.add(id(n))
        selected.append(n)

    if len(selected) < max_seeds:
        rem_all = [n for n in pool if id(n) not in seen_ids]
        rem_all.sort(key=lambda n: (n.state.hp, n.state.attack + n.state.defense), reverse=True)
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
) -> Callable:
    """Stage-local HP-equivalent priority using only shops located on floors <= max_floor.

    Prevents endgame high-ratio shops on upper floors from distorting early-zone
    gold/stat exchange rates during multi-stage relay.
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
                t_cnt = sum(int(x) for x in (getattr(s, "tools", ()) or ())) + int(getattr(s, "bombs", 0))
                val += tool_w * t_cnt
            return val

        return _no_shop_prio

    counts0 = getattr(tower.initial, "shop_counts", ())
    hp_rates: dict[str, float] = {"gold": 0.0, "xp": 0.0, "lp": 0.0}
    for sh in local_shops:
        cur = getattr(sh, "currency", "gold")
        for idx, opt in enumerate(sh.options):
            price = sh.price(idx, counts0)
            if price > 0 and opt.hp > 0:
                hp_rates[cur] = max(hp_rates.get(cur, 0.0), opt.hp / price)

    atk_rates: list[float] = []
    def_rates: list[float] = []
    ward_rates: list[float] = []
    num_keys = len(getattr(tower.initial, "keys", ()))
    key_weights = [40.0] * num_keys
    for sh in local_shops:
        cur = getattr(sh, "currency", "gold")
        h_rate = hp_rates.get(cur, 0.0)
        if h_rate <= 0.0:
            h_rate = 5.0 if cur == "gold" else 10.0
        for idx, opt in enumerate(sh.options):
            price = sh.price(idx, counts0)
            if price <= 0:
                continue
            hp_eq = price * h_rate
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

    atk_unit = min(atk_rates) if atk_rates else 50.0
    def_unit = min(def_rates) if def_rates else 35.0
    ward_unit = min(ward_rates) if ward_rates else 0.0
    gold_rate = hp_rates.get("gold", 0.0) * gold_mult
    xp_rate = hp_rates.get("xp", 0.0) * gold_mult
    use_ward = bool(getattr(analysis, "use_ward", False))
    kw_scaled = [w * key_cost_scale for w in key_weights]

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
            t_cnt = sum(int(x) for x in (getattr(s, "tools", ()) or ())) + int(getattr(s, "bombs", 0))
            val += tool_w * t_cnt
        return val

    return _prio


def _make_stage_profiles(
    tower: StaticTowerIR,
    analysis: TowerAnalysis,
    stage: StageMilestone,
) -> list[tuple[str, Callable, bool, int]]:
    """Build diverse (name, priority_fn, allow_hp_buys, diversity_mode) profiles for a stage."""
    use_tools = bool(getattr(tower, "spatial_tool_defs", None) or getattr(tower, "uses_bomb_state", False))
    mf = stage.max_floor

    profiles: list[tuple[str, Callable, bool, int]] = [
        (
            "local_hp_bal",
            _stage_local_shop_priority(
                tower, analysis, mf,
                atk_mult=1.7, def_mult=1.6, key_cost_scale=0.5, gold_mult=1.0,
                floor_w=0.0, tool_w=0.0,
            ),
            True,
            0,
        ),
        (
            "local_def_heavy",
            _stage_local_shop_priority(
                tower, analysis, mf,
                atk_mult=1.4, def_mult=2.2, key_cost_scale=0.5, gold_mult=1.0,
                floor_w=10.0, tool_w=30.0 if use_tools else 0.0,
            ),
            True,
            1,
        ),
        (
            "local_atk_focus",
            _stage_local_shop_priority(
                tower, analysis, mf,
                atk_mult=2.6, def_mult=1.0, key_cost_scale=0.35, gold_mult=0.95,
                floor_w=15.0, tool_w=30.0 if use_tools else 0.0,
            ),
            True,
            1,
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
                ),
                True,
                1,
            )
        )
    profiles.append(
        (
            "local_fast_climb",
            _stage_local_shop_priority(
                tower, analysis, mf,
                atk_mult=1.7, def_mult=1.6, key_cost_scale=0.4, gold_mult=0.9,
                floor_w=60.0, tool_w=20.0 if use_tools else 0.0,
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

    # Keep the maximal prefix of analysis.shops reachable on floors <= stage.max_floor.
    # Because it is strictly a prefix [0:k], shop_counts[si] indexing stays 100% aligned.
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
    profiles = _make_stage_profiles(stage_tower, stage_analysis, run_stage)
    if max_profiles is not None and max_profiles > 0:
        profiles = profiles[:max_profiles]
    expanded = 0
    for p_idx, (p_name, prio_fn, allow_hp, div_mode) in enumerate(profiles):
        p_now = perf_counter()
        p_rem = deadline - p_now
        if p_rem <= 0.1:
            break
        profiles_left = len(profiles) - p_idx
        if p_idx == 0 and not reached_nodes and profiles_left > 1:
            p_budget = max(p_rem * 0.65, p_rem / profiles_left)
        else:
            p_budget = p_rem / profiles_left
        p_deadline = min(deadline, p_now + p_budget)
        anchor_out: dict = {}
        stop_flag = False if force_no_stop_on_first else (
            (p_name == "local_fast_climb" and not reached_nodes)
            or (not run_stage.is_final and p_idx >= 1 and len(reached_nodes) >= 1)
        )
        sol_node, near_node, exp = bucketed_beam_search(
            stage_tower,
            stage_analysis,
            width=width,
            allowed_doors=all_doors,
            priority_fn=prio_fn,
            start_node=seeds[0],
            start_nodes=seeds[1:] if len(seeds) > 1 else None,
            deadline=p_deadline,
            allowed_event_mask=run_stage.allowed_event_mask,
            target_comp=run_stage.target_comp,
            stop_on_first=stop_flag,
            allow_hp_buys=allow_hp,
            diversity_mode=div_mode,
            anchor_pool_out=anchor_out,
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
    return expanded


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

    n_stages = len(plan)
    for idx, stage in enumerate(plan):
        now = perf_counter()
        rem_total = global_deadline - now
        if rem_total <= 0.15:
            break
        stages_left = n_stages - idx
        # Give slightly more budget to later/final stages while guaranteeing fair time per stage.
        stage_budget = rem_total / stages_left
        if stage.is_final and stages_left == 1:
            stage_budget = rem_total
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
        # When running the lean no-breakable fast pass, reserve 40% of stage_budget
        # so an automatic full base_mask fallback always has budget if combat lethality
        # or hidden resources require breaking walls.
        lean_deadline = (
            min(stage_deadline, stage_start + stage_budget * 0.60)
            if skipped_brk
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
        # 1) If the lean no-breakable pass failed to reach the stage target, always
        #    fall back to the full base_mask (with breakable walls enabled).
        # 2) On intermediate stages where a break tool is available, also run a bounded
        #    full base_mask pass so Pareto seeds retain resources hidden behind walls
        #    for downstream stages (even across one-way drops).
        if skipped_brk:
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
                and _stage_has_break_tool(tower, base_mask, seeds)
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
            next_seeds = extract_pareto_seeds(reached_nodes, max_seeds=max_seeds)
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

        if not reached:
            break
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
        milestones=plan,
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

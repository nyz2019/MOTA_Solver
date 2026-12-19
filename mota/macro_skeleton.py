"""General Macro Milestone & Armor-Break Skeleton Search for unsolved towers.

Invoked strictly as a fallback when primary beam search finishes with ``best is None``
and residual budget remains, guaranteeing zero overhead or regression on already-solved
towers. All bottleneck analysis, milestone extraction, and scale-tier ordering are
derived purely from the StaticTowerIR graph and TowerAnalysis (zero tower hardcoding).
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from time import perf_counter
from typing import Optional


@dataclass(frozen=True)
class FrontierBottleneck:
    """Quantitative bottleneck profile of the remaining mandatory guards at a frontier state."""

    guard_indices: tuple[int, ...]
    total_guard_loss: Optional[int]
    unbreakable_count: int
    max_guard_def: int
    max_guard_atk: int
    atk_marginal_saving: float
    def_marginal_saving: float
    regime: str


def _collect_guard_candidates(tower, analysis, done_mask: int) -> list[int]:
    """Collect undone mandatory monster indices (plus boss if monster)."""
    cand_mask = getattr(analysis, "mandatory_monsters", 0) & ~done_mask
    b_idx = getattr(analysis, "boss_index", None)
    if (
        b_idx is not None
        and b_idx < len(tower.events)
        and tower.events[b_idx].kind == "monster"
        and not ((done_mask >> b_idx) & 1)
    ):
        cand_mask |= 1 << b_idx
    indices: list[int] = []
    mm = cand_mask
    while mm:
        lsb = mm & -mm
        idx = lsb.bit_length() - 1
        mm ^= lsb
        if idx < len(tower.events) and tower.events[idx].kind == "monster":
            indices.append(idx)
    return indices


def analyze_frontier_bottleneck(
    tower,
    analysis,
    near_node,
    *,
    max_guards: int = 6,
) -> FrontierBottleneck:
    """Analyze remaining mandatory guards at ``near_node`` to derive a stat-pivot regime."""
    from .static_solver import _tower_battle_loss

    state = near_node.state
    cand_indices = _collect_guard_candidates(tower, analysis, state.done)
    if not cand_indices:
        return FrontierBottleneck(
            guard_indices=(),
            total_guard_loss=0,
            unbreakable_count=0,
            max_guard_def=0,
            max_guard_atk=0,
            atk_marginal_saving=0.0,
            def_marginal_saving=0.0,
            regime="unknown",
        )

    scored = []
    for idx in cand_indices:
        enemy = (
            tower.effective_enemy(idx, state.done)
            if getattr(tower, "enemy_mutations", None)
            else tower.events[idx].value
        )
        bl = _tower_battle_loss(
            tower, enemy, state.attack, state.defense, state.ward, state.hp
        )
        is_unb = 1 if bl is None else 0
        loss_sort = 10**15 if bl is None else bl
        scored.append((is_unb, loss_sort, enemy[2], enemy[1], idx, enemy, bl))

    scored.sort(reverse=True)
    top = scored[: max(1, max_guards)]
    guard_indices = tuple(item[4] for item in top)
    unbreakable_count = sum(item[0] for item in top)
    max_guard_def = max(item[5][2] for item in top)
    max_guard_atk = max(item[5][1] for item in top)
    total_guard_loss: Optional[int] = (
        None if unbreakable_count > 0 else sum(item[6] for item in top if item[6] is not None)
    )

    step = max(2, min(10, max(state.attack, state.defense, 20) // 25))
    atk_save = 0.0
    def_save = 0.0
    for is_unb, _, _, _, _, enemy, bl in top:
        if is_unb or bl is None or bl <= 0:
            continue
        bl_a = _tower_battle_loss(
            tower, enemy, state.attack + step, state.defense, state.ward, state.hp
        )
        if bl_a is not None and bl_a < bl:
            atk_save += (bl - bl_a) / step
        bl_d = _tower_battle_loss(
            tower, enemy, state.attack, state.defense + step, state.ward, state.hp
        )
        if bl_d is not None and bl_d < bl:
            def_save += (bl - bl_d) / step

    if unbreakable_count > 0:
        regime = "armor_break_atk"
    elif def_save > 1.35 * atk_save and def_save >= 6.0:
        regime = "armor_break_def"
    elif atk_save > 1.35 * def_save and atk_save >= 6.0:
        regime = "armor_break_atk"
    elif max(atk_save, def_save) >= 6.0:
        regime = "balanced_wall"
    else:
        regime = "hp_wall"

    return FrontierBottleneck(
        guard_indices=guard_indices,
        total_guard_loss=total_guard_loss,
        unbreakable_count=unbreakable_count,
        max_guard_def=max_guard_def,
        max_guard_atk=max_guard_atk,
        atk_marginal_saving=round(atk_save, 3),
        def_marginal_saving=round(def_save, 3),
        regime=regime,
    )


def extract_macro_milestones(
    tower,
    analysis,
    near_node,
    *,
    fractions: tuple[float, ...] = (0.55, 0.70, 0.82),
    peak_window: int = 6,
) -> list[tuple[str, object]]:
    """Extract HP-peak & shop-tier inflection checkpoints along a trajectory chain."""
    from .static_solver import _chain_nodes

    chain = _chain_nodes(near_node)
    n = len(chain)
    if n < 6:
        return []

    picked: list[tuple[str, object]] = []
    seen_done: set[int] = set()

    # 1. Shop-tier transition milestones (first time a higher shop counter increments)
    if getattr(analysis, "has_shops", False) and len(getattr(analysis, "shops", ())) > 1:
        seen_cids: set[int] = set()
        for idx in range(1, n - 1):
            sc = getattr(chain[idx].state, "shop_counts", ())
            for cid, cnt in enumerate(sc):
                if cnt > 0 and cid not in seen_cids:
                    seen_cids.add(cid)
                    if cid > 0 and idx >= max(4, n // 4):
                        # Pick local HP peak right before/at the shop tier unlock
                        lo = max(1, idx - peak_window)
                        hi = min(n - 2, idx + 2)
                        best_i = max(range(lo, hi + 1), key=lambda k: chain[k].state.hp)
                        cand = chain[best_i]
                        if cand.state.done not in seen_done:
                            seen_done.add(cand.state.done)
                            picked.append((f"shop_tier{cid}", cand))

    # 2. Fractional checkpoints nudged to local HP peaks
    for frac in fractions:
        raw_i = max(1, min(n - 2, int(n * frac)))
        lo = max(1, raw_i - peak_window)
        hi = min(n - 2, raw_i + peak_window)
        best_i = max(range(lo, hi + 1), key=lambda k: chain[k].state.hp)
        cand = chain[best_i]
        if cand.state.done not in seen_done:
            seen_done.add(cand.state.done)
            picked.append((f"p{int(round(frac * 100))}", cand))

    return picked


def compute_scale_tiers(tower, analysis) -> list[tuple[int, ...]]:
    """Order multiplicative scale events into topological reachability tiers.

    Tier 0 contains scales reachable from ``tower.initial.at`` without passing through
    any other scale cell; subsequent tiers unlock progressively deeper scales.
    """
    scale_mask = getattr(analysis, "scale_mask", 0)
    scale_ids: list[int] = []
    mm = scale_mask
    while mm:
        lsb = mm & -mm
        scale_ids.append(lsb.bit_length() - 1)
        mm ^= lsb
    if len(scale_ids) <= 1:
        return [tuple(scale_ids)] if scale_ids else []

    # Build a lightweight cell adjacency graph (ignoring doors/monsters, blocking only scales)
    cells = set(tower.cells)
    portals = getattr(tower, "portals", {}) or {}
    pos_to_scale: dict[tuple, int] = {}
    for sid in scale_ids:
        pos_to_scale[tower.events[sid].at] = sid

    remaining = set(scale_ids)
    tiers: list[tuple[int, ...]] = []

    while remaining:
        blocked_cells = {tower.events[s].at for s in remaining}
        q = deque([tower.initial.at])
        visited = {tower.initial.at}
        reached_scales: set[int] = set()
        while q:
            cur = q.popleft()
            if cur in blocked_cells:
                reached_scales.add(pos_to_scale[cur])
                continue
            fl, x, y = cur
            for nb in ((fl, x + 1, y), (fl, x - 1, y), (fl, x, y + 1), (fl, x, y - 1)):
                if nb in cells and nb not in visited:
                    visited.add(nb)
                    q.append(nb)
            p_dst = portals.get(cur)
            if p_dst is not None:
                dsts = p_dst if isinstance(p_dst, (list, tuple)) and p_dst and isinstance(p_dst[0], tuple) else (p_dst,)
                for d in dsts:
                    if d in cells and d not in visited:
                        visited.add(d)
                        q.append(d)
        if not reached_scales or reached_scales == remaining:
            # Fallback: partition by floor order if all remaining scales are mutually reachable
            by_floor: dict[int, list[int]] = {}
            for sid in sorted(remaining):
                fl = tower.events[sid].at[0]
                by_floor.setdefault(fl, []).append(sid)
            for fl in sorted(by_floor):
                tiers.append(tuple(by_floor[fl]))
            break
        tiers.append(tuple(sorted(reached_scales)))
        remaining -= reached_scales

    return tiers


def _shop_pivot_specs(analysis, bottleneck: FrontierBottleneck):
    """Build bottleneck-derived shop heuristic specs: (label, heur, allow_hp, defer_hp, dm)."""
    from .static_solver import _shop_exchange_priority

    regime = bottleneck.regime
    dm = 2 if len(analysis.shops) > 1 else 1
    if regime == "armor_break_def":
        return (
            ("def_conc_hd", _shop_exchange_priority(analysis, 1.2, 2.4, 0.5, horizon_decay=True, concave_beta=0.5, concave_ratio=1.15), True, True, dm),
            ("def_heavy_nohd", _shop_exchange_priority(analysis, 1.0, 2.8, 0.5, horizon_decay=False), True, False, 1),
            ("bal_conc_defer", _shop_exchange_priority(analysis, 1.5, 1.8, 0.5, horizon_decay=True, concave_beta=0.5, concave_ratio=1.1), True, True, dm),
        )
    if regime == "armor_break_atk":
        return (
            ("atk_break_nohp", _shop_exchange_priority(analysis, 2.6, 0.9, 0.5, horizon_decay=False), False, False, 1),
            ("atk_conc_defer", _shop_exchange_priority(analysis, 2.2, 1.2, 0.5, horizon_decay=True, concave_beta=0.4, concave_ratio=1.4), True, True, dm),
            ("bal_nohp", _shop_exchange_priority(analysis, 1.6, 1.4, 0.5, horizon_decay=False), False, False, dm),
        )
    if regime == "hp_wall":
        return (
            ("hp_conv_hd", _shop_exchange_priority(analysis, 0.8, 1.2, 0.5, horizon_decay=True), True, False, dm),
            ("def_hp_hd", _shop_exchange_priority(analysis, 0.6, 1.8, 0.5, horizon_decay=True), True, False, 1),
        )
    return (
        ("bal_conc_hd", _shop_exchange_priority(analysis, 1.5, 1.6, 0.5, horizon_decay=True, concave_beta=0.5, concave_ratio=1.15), True, True, dm),
        ("def_pivot_nohd", _shop_exchange_priority(analysis, 1.1, 2.3, 0.5, horizon_decay=False), True, False, 1),
        ("atk_pivot_defer", _shop_exchange_priority(analysis, 2.2, 1.1, 0.5, horizon_decay=True), True, True, 1),
    )


def macro_skeleton_rescue(
    tower,
    analysis,
    all_doors,
    best_near,
    deadline: float,
    *,
    width: int = 300,
    enable_macros: bool = False,
    diagnostics=None,
):
    """Run bottleneck-guided macro milestone & armor-break skeleton search.

    Returns ``(sol_node, best_near_node, total_expanded, run_logs)``.
    """
    from .static_solver import (
        _scale_deferral_heuristic,
        _shop_exchange_priority,
        _smooth_stat_priority,
        bucketed_beam_search,
    )

    if best_near is None or deadline - perf_counter() < 0.35:
        return None, best_near, 0, []

    prog_mask = tower.required if analysis.is_full_clear else (analysis.work_mask | analysis.gem_mask)
    total_expanded = 0
    sub_logs: list[dict] = []
    cur_near = best_near
    cur_prog = (cur_near.state.done & prog_mask).bit_count()

    def _maybe_update_near(cand):
        nonlocal cur_near, cur_prog
        if cand is None:
            return
        cp = (cand.state.done & prog_mask).bit_count()
        if cp > cur_prog or (cp == cur_prog and cand.state.hp > cur_near.state.hp):
            cur_near = cand
            cur_prog = cp

    # --- Case 1: Shop towers (two-stage breakthrough + bottleneck armor-break pivot) ---
    if analysis.has_shops:
        bottleneck = analyze_frontier_bottleneck(tower, analysis, cur_near)
        total_prog = max(prog_mask.bit_count(), 1)
        rem_frac = (total_prog - cur_prog) / total_prog

        # Stage 1: If stalled mid-tower on a large shop tower, run a macro-enabled breakthrough pass
        if (
            rem_frac > 0.20
            and len(tower.events) >= 400
            and deadline - perf_counter() >= 1.2
        ):
            t_s1 = perf_counter()
            s1_dl = min(deadline, t_s1 + min(3.2, (deadline - t_s1) * 0.48))
            if bottleneck.regime == "armor_break_def" and cur_near.state.attack >= bottleneck.max_guard_def:
                s1_heur = _shop_exchange_priority(analysis, 1.8, 1.5, 0.5, horizon_decay=True)
            else:
                s1_heur = _shop_exchange_priority(analysis, 2.6, 0.8, 0.5, horizon_decay=True)
            s1_w = min(max(width, 240), 320)
            sol1, near1, exp1 = bucketed_beam_search(
                tower,
                analysis,
                s1_w,
                all_doors,
                s1_heur,
                deadline=s1_dl,
                enable_macros=True,
                lazy_hp=True,
                diagnostics=diagnostics,
                allow_hp_buys=True,
                diversity_mode=1,
            )
            total_expanded += exp1
            _maybe_update_near(near1)
            sub_logs.append({
                "run": "macro_skeleton_s1_breakthrough",
                "seconds": round(perf_counter() - t_s1, 2),
                "width": s1_w,
                "expanded": exp1,
                "exit_hp": sol1.state.hp if sol1 is not None else None,
                "near_req": (near1.state.done & prog_mask).bit_count() if near1 else 0,
                "near_hp": near1.state.hp if near1 else None,
                "regime": bottleneck.regime,
            })
            if sol1 is not None:
                return sol1, cur_near, total_expanded, sub_logs
            bottleneck = analyze_frontier_bottleneck(tower, analysis, cur_near)

        # Stage 2: Extract HP-peak / shop-tier milestones & pivot using bottleneck-derived heuristics
        milestones = extract_macro_milestones(tower, analysis, cur_near)
        specs = _shop_pivot_specs(analysis, bottleneck)
        piv_w = min(max(width, 220), 360)
        use_mac = True if len(analysis.shops) > 1 else enable_macros
        for ms_label, ms_node in milestones:
            if perf_counter() >= deadline:
                break
            for sp_label, sp_heur, sp_hp, sp_defer, sp_dm in specs:
                now = perf_counter()
                rem_t = deadline - now
                if rem_t < 0.25:
                    break
                step_dl = min(deadline, now + min(1.8, max(0.35, rem_t * 0.45)))
                sol2, near2, exp2 = bucketed_beam_search(
                    tower,
                    analysis,
                    piv_w,
                    all_doors,
                    sp_heur,
                    start_node=ms_node,
                    deadline=step_dl,
                    enable_macros=use_mac,
                    lazy_hp=True,
                    diagnostics=diagnostics,
                    allow_hp_buys=sp_hp,
                    defer_hp_buys=sp_defer,
                    diversity_mode=sp_dm,
                )
                total_expanded += exp2
                _maybe_update_near(near2)
                sub_logs.append({
                    "run": f"macro_skeleton_{ms_label}_{sp_label}",
                    "seconds": round(perf_counter() - now, 2),
                    "width": piv_w,
                    "expanded": exp2,
                    "exit_hp": sol2.state.hp if sol2 is not None else None,
                    "near_req": (near2.state.done & prog_mask).bit_count() if near2 else 0,
                    "near_hp": near2.state.hp if near2 else None,
                    "regime": bottleneck.regime,
                })
                if sol2 is not None:
                    return sol2, cur_near, total_expanded, sub_logs
        return None, cur_near, total_expanded, sub_logs

    # --- Case 2: Non-shop multi-scale towers (sequential topological scale-tier unlock) ---
    if analysis.scale_mask.bit_count() >= 2:
        tiers = compute_scale_tiers(tower, analysis)
        if len(tiers) >= 2:
            s2_sp = bool(getattr(analysis, "uses_s2_spatial", False))
            tier_w = min(max(width // 2, 48), 96) if s2_sp else min(max(width, 200), 400)
            heur_sc = _scale_deferral_heuristic(analysis)
            # Check if cur_near already deferred all scales; if so, start directly from cur_near
            if (cur_near.state.done & analysis.scale_mask) == 0:
                stage_node = cur_near
            else:
                stage_node = None
            later_mask = 0
            for t_idx in range(1, len(tiers)):
                for sid in tiers[t_idx]:
                    later_mask |= 1 << sid
            allow_t0 = analysis.all_events_mask & ~later_mask
            now = perf_counter()
            t0_dl = min(deadline, now + max(0.35, (deadline - now) * 0.50))
            sol_t0, near_t0, exp_t0 = bucketed_beam_search(
                tower,
                analysis,
                tier_w,
                all_doors,
                heur_sc,
                start_node=stage_node,
                deadline=t0_dl,
                allowed_event_mask=allow_t0,
                enable_macros=enable_macros,
                diagnostics=diagnostics,
                goal_progress_bonus=200.0,
            )
            total_expanded += exp_t0
            _maybe_update_near(near_t0)
            sub_logs.append({
                "run": "macro_skeleton_scale_tier0",
                "seconds": round(perf_counter() - now, 2),
                "width": tier_w,
                "expanded": exp_t0,
                "exit_hp": sol_t0.state.hp if sol_t0 is not None else None,
                "near_req": (near_t0.state.done & prog_mask).bit_count() if near_t0 else 0,
                "near_hp": near_t0.state.hp if near_t0 else None,
            })
            if sol_t0 is not None:
                return sol_t0, cur_near, total_expanded, sub_logs
            if near_t0 is not None and deadline - perf_counter() >= 0.25:
                now2 = perf_counter()
                heur_fin = _smooth_stat_priority(analysis, 1.1, 1.2, key_weight=0.4)
                sol_fin, near_fin, exp_fin = bucketed_beam_search(
                    tower,
                    analysis,
                    tier_w,
                    all_doors,
                    heur_fin,
                    start_node=near_t0,
                    deadline=deadline,
                    enable_macros=enable_macros,
                    diagnostics=diagnostics,
                    goal_progress_bonus=300.0,
                )
                total_expanded += exp_fin
                _maybe_update_near(near_fin)
                sub_logs.append({
                    "run": "macro_skeleton_scale_unlock_all",
                    "seconds": round(perf_counter() - now2, 2),
                    "width": tier_w,
                    "expanded": exp_fin,
                    "exit_hp": sol_fin.state.hp if sol_fin is not None else None,
                    "near_req": (near_fin.state.done & prog_mask).bit_count() if near_fin else 0,
                    "near_hp": near_fin.state.hp if near_fin else None,
                })
                if sol_fin is not None:
                    return sol_fin, cur_near, total_expanded, sub_logs
        return None, cur_near, total_expanded, sub_logs

    # --- Case 3: Non-shop single-wall towers (bottleneck-derived prefix pivot) ---
    bottleneck = analyze_frontier_bottleneck(tower, analysis, cur_near)
    milestones = extract_macro_milestones(tower, analysis, cur_near, fractions=(0.60, 0.78))
    if not milestones:
        return None, cur_near, total_expanded, sub_logs
    s2_sp = bool(getattr(analysis, "uses_s2_spatial", False))
    piv_w = min(max(width, 120), 200) if s2_sp else min(max(width * 2, 300), 600)
    if bottleneck.regime == "armor_break_atk":
        heur_ns = _smooth_stat_priority(analysis, 1.8, 0.9, key_weight=0.5)
    elif bottleneck.regime == "armor_break_def":
        heur_ns = _smooth_stat_priority(analysis, 0.9, 1.8, key_weight=0.5)
    else:
        heur_ns = _smooth_stat_priority(analysis, 1.2, 1.2, key_weight=0.8)
    for ms_label, ms_node in milestones:
        now = perf_counter()
        rem_t = deadline - now
        if rem_t < 0.25:
            break
        step_dl = min(deadline, now + max(0.30, rem_t * 0.55))
        sol_ns, near_ns, exp_ns = bucketed_beam_search(
            tower,
            analysis,
            piv_w,
            all_doors,
            heur_ns,
            start_node=ms_node,
            deadline=step_dl,
            enable_macros=enable_macros,
            lazy_hp=False,
            diagnostics=diagnostics,
            goal_progress_bonus=250.0,
            diversity_mode=2,
        )
        total_expanded += exp_ns
        _maybe_update_near(near_ns)
        sub_logs.append({
            "run": f"macro_skeleton_ns_{ms_label}",
            "seconds": round(perf_counter() - now, 2),
            "width": piv_w,
            "expanded": exp_ns,
            "exit_hp": sol_ns.state.hp if sol_ns is not None else None,
            "near_req": (near_ns.state.done & prog_mask).bit_count() if near_ns else 0,
            "near_hp": near_ns.state.hp if near_ns else None,
            "regime": bottleneck.regime,
        })
        if sol_ns is not None:
            return sol_ns, cur_near, total_expanded, sub_logs

    return None, cur_near, total_expanded, sub_logs

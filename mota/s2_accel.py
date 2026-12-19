"""S2 spatial solver acceleration, C99 bitmask kernel loader, bucket compression,
and exact state domination.

Kept strictly decoupled from S1 / Rust paths so S2 work merges cleanly with S1.
"""
import heapq
import os


def _try_import_s2_kernel():
    if os.environ.get("MOTA_DISABLE_S2_KERNEL") in ("1", "true", "TRUE"):
        return None
    try:
        from . import _s2_kernel
        return _s2_kernel
    except ImportError:
        return None


_S2_EXT = _try_import_s2_kernel()
HAS_S2_C_KERNEL = _S2_EXT is not None


def make_s2_graph_kernel(edges, g_contacts, n_events):
    """Build optional C99 S2GraphKernel for bitmask flood-fill, else None."""
    if _S2_EXT is None or not edges:
        return None
    return _S2_EXT.S2GraphKernel(edges, g_contacts, int(n_events))


def normalize_snipe_pos(done, snipe_pos, snipe_indices, snipe_mask=None):
    """Canonicalize snipe_pos by zeroing (None) slots whose snipe monster is already killed.

    Exact and sound: a defeated snipe monster never blocks, fires, or moves again.
    Returns the original tuple untouched (zero allocation) when already canonical.
    """
    if not snipe_pos or not snipe_indices:
        return snipe_pos
    if snipe_mask is not None and not (done & snipe_mask):
        return snipe_pos
    needs_norm = False
    for slot, pos in enumerate(snipe_pos):
        if pos is not None and (done & (1 << snipe_indices[slot])):
            needs_norm = True
            break
    if not needs_norm:
        return snipe_pos
    return tuple(
        None if (pos is not None and (done & (1 << snipe_indices[slot]))) else pos
        for slot, pos in enumerate(snipe_pos)
    )


def _get_tower_sc_meta(tower):
    """Lazily precompute flattened group masks, event origins & C99 kernel for state_contacts."""
    meta = getattr(tower, "_s2_sc_meta", None)
    if meta is not None:
        return meta
    n_groups = len(tower.edges)
    n_events = len(tower.events)
    ns_g_contacts = [0] * n_groups
    ev_origins_lists = [[] for _ in range(n_events)]
    for g, lst in enumerate(tower.non_snipe_contacts):
        if lst:
            gbit = 1 << g
            mask = 0
            for ns_idx, ns_bit, orig_pos in lst:
                mask |= ns_bit
                ev_origins_lists[ns_idx].append((orig_pos, gbit))
            ns_g_contacts[g] = mask
    ns_g_contacts_t = tuple(ns_g_contacts)
    ns_ev_origins = tuple(
        tuple((gbit, orig_pos) for orig_pos, gbit in sorted(olst))
        for olst in ev_origins_lists
    )
    kernel = make_s2_graph_kernel(tower.edges, ns_g_contacts_t, n_events)

    uses_snipe = tower.uses_snipe_state
    sfg_mask = tower.snipe_floor_group_mask
    pincer_cells = tower.pincer_cells or {}
    cell_hazards = tower.cell_hazards or {}
    can_inline_pincer = not bool(tower.between_max)

    dw_groups_mask = 0
    dw_edges_fast = [() for _ in range(n_groups)]
    for g, lst in enumerate(tower.dynamic_walk_edges):
        if not lst:
            continue
        dw_groups_mask |= 1 << g
        flst = []
        for target_gid, dest_gid, charged in lst:
            tbit = 1 << target_gid
            dbit = 1 << dest_gid
            is_sf = bool(uses_snipe and (sfg_mask & tbit))
            fast_haz = None
            if charged is not None and not is_sf:
                p_pairs = pincer_cells.get(charged)
                if not p_pairs or can_inline_pincer:
                    haz = cell_hazards.get(charged)
                    if haz is None:
                        base_d, zpairs = 0, ()
                    else:
                        base_d, zones = haz
                        zpairs = tuple((1 << m_idx, z_dmg) for m_idx, z_dmg in zones)
                    pmasks = tuple((1 << i1) | (1 << i2) for i1, i2 in p_pairs) if p_pairs else ()
                    fast_haz = (base_d, zpairs, pmasks)
            flst.append((target_gid, tbit, dest_gid, dbit, charged, is_sf, fast_haz))
        dw_edges_fast[g] = tuple(flst)

    snipe_bits = tuple(1 << idx for idx in tower.snipe_indices) if uses_snipe else ()
    meta = (
        kernel,
        ns_g_contacts_t,
        ns_ev_origins,
        dw_groups_mask,
        tuple(dw_edges_fast),
        snipe_bits,
    )
    tower._s2_sc_meta = meta
    return meta


def _s2_non_dynamic_state_contacts(tower, state):
    """Exact state_contacts(need_moves=False) fallback when uses_dynamic_walk is False."""
    done = state.done
    hp0 = state.hp
    sc_key = ("nd", done, state.at, hp0)
    sc_cache = tower._state_contacts_cache
    cached = sc_cache.get(sc_key)
    if cached is not None:
        return cached
    moves_map = tower.state_contacts(state, need_moves=True)
    out = {
        idx: (orig, wloss, arr_snipe)
        for idx, (orig, _, wloss, arr_snipe, _, _) in moves_map.items()
    }
    if len(sc_cache) >= 16384:
        sc_cache.clear()
    sc_cache[sc_key] = out
    return out


def s2_fast_state_contacts(tower, state, *, max_pops=60, max_pushes=2):
    """Accelerated exact state_contacts(need_moves=False) for S2 spatial towers.

    Mathematically identical to StaticTowerIR.state_contacts(..., need_moves=False):
    - Dispatches non-dynamic-walk S2 towers cleanly so need_moves=False and need_moves=True agree.
    - Uses C99 bitmask BFS (`S2GraphKernel.fill`) when compiled to compute both safe
      visited groups and non-snipe event contact union in one pass.
    - Exploits Dijkstra monotonicity of (-cur_hp, pushes) to maintain a `settled_ns`
      event bitmask and per-snipe `seen_by_snipe[csnipe]` visited bitmask.
    - Skips already-seen non-snipe dynamic walk targets before hazard evaluation and
      inlines static/zone hazard damage for non-pincer, non-snipe-floor cells.
    """
    if not getattr(tower, "uses_dynamic_walk", False):
        return _s2_non_dynamic_state_contacts(tower, state)
    done = state.done
    uses_snipe = tower.uses_snipe_state
    snipe_raw = getattr(state, "snipe_pos", ()) if uses_snipe else ()
    snipe0 = (
        normalize_snipe_pos(done, snipe_raw, tower.snipe_indices, tower.snipe_mask)
        if (uses_snipe and snipe_raw)
        else snipe_raw
    )
    hp0 = state.hp
    start_grp = tower.parts[state.at]

    sc_key = (
        (done, start_grp, snipe0, hp0, state.attack, state.defense, state.ward, getattr(state, "hatred", 0), max_pops, max_pushes)
        if tower.between_max
        else (done, start_grp, snipe0, hp0, max_pops, max_pushes)
    )
    sc_cache = tower._state_contacts_cache
    cached_sc = sc_cache.get(sc_key)
    if cached_sc is not None:
        return cached_sc

    kernel, ns_g_contacts, ns_ev_origins, dw_groups_mask, dw_edges_fast, snipe_bits = _get_tower_sc_meta(tower)
    kern_fill = kernel.fill if kernel is not None else None

    base_blk_box = [None]
    parts = tower.parts
    active_haz_fn = tower.active_hazard_group_mask
    dw_mask_cache = tower._dw_mask_cache
    safe_comp_cache = tower._safe_comp_cache
    s2_comp_cache = getattr(tower, "_s2_safe_comp_cache", None)
    if s2_comp_cache is None:
        s2_comp_cache = {}
        tower._s2_safe_comp_cache = s2_comp_cache
    mask_cache = {}

    def _get_masks(csnipe):
        m = mask_cache.get(csnipe)
        if m is not None:
            return m
        dk = (done, csnipe) if uses_snipe else done
        dm = dw_mask_cache.get(dk)
        if dm is None:
            bb = base_blk_box[0]
            if bb is None:
                bb = tower._ns_block_all
                d_tmp = done
                for tbl in tower._ns_block_tables:
                    if not d_tmp:
                        break
                    bb &= ~tbl[d_tmp & 255]
                    d_tmp >>= 8
                for bit, req in tower._ns_extra_blocked:
                    if (done & req) != req:
                        bb |= bit
                base_blk_box[0] = bb
            blk = bb
            if uses_snipe and csnipe:
                for slot, s_p in enumerate(csnipe):
                    if s_p is not None and not (done & snipe_bits[slot]):
                        blk |= 1 << parts[s_p]
            ahaz = active_haz_fn(done, csnipe)
            dm = (blk, ahaz)
            if len(dw_mask_cache) >= 16384:
                dw_mask_cache.clear()
            dw_mask_cache[dk] = dm
        else:
            blk, ahaz = dm
        m = (blk, ahaz, blk | ahaz)
        mask_cache[csnipe] = m
        return m

    seen_by_snipe = {}
    best_contacts = {}
    contact_rank = {}
    pq = []
    sfg_mask = tower.snipe_floor_group_mask
    edges = tower.edges
    apply_cb = tower._apply_check_block
    snipe_indices = tower.snipe_indices
    groups = tower.groups
    neighbors = tower.neighbors
    between_ceil_add = 1 if tower.between_ceil else 0
    heappush = heapq.heappush
    heappop = heapq.heappop

    settled_ns = 0
    cur_tier_ns = 0
    last_tier = None
    inv_done = ~done

    def _ingest_safe_comp(seed_grp, cur_hp, pushes, csnipe):
        nonlocal settled_ns, cur_tier_ns, last_tier
        blk, ahaz, stop_mask = _get_masks(csnipe)
        sck = (stop_mask, seed_grp)
        comp_pair = s2_comp_cache.get(sck)
        if comp_pair is None:
            if kern_fill is not None:
                cvis, raw_ns = kern_fill(stop_mask, seed_grp)
            else:
                cvis = 0
                raw_ns = 0
                fr = 1 << seed_grp
                while fr:
                    b = fr & -fr
                    fr ^= b
                    cvis |= b
                    g0 = b.bit_length() - 1
                    fr |= edges[g0] & ~(stop_mask | cvis)
                    raw_ns |= ns_g_contacts[g0]
            comp_pair = (cvis, raw_ns)
            if len(s2_comp_cache) >= 32768:
                s2_comp_cache.clear()
            s2_comp_cache[sck] = comp_pair
            if len(safe_comp_cache) >= 32768:
                safe_comp_cache.clear()
            safe_comp_cache[sck] = cvis
        else:
            cvis, raw_ns = comp_pair
            if sck not in safe_comp_cache:
                if len(safe_comp_cache) >= 32768:
                    safe_comp_cache.clear()
                safe_comp_cache[sck] = cvis

        prev_seen = seen_by_snipe.get(csnipe, 0)
        newly = cvis & ~prev_seen
        if not newly:
            return
        cur_seen = prev_seen | newly
        seen_by_snipe[csnipe] = cur_seen

        neg_hp = -cur_hp
        tier = (neg_hp, pushes)
        if tier != last_tier:
            settled_ns |= cur_tier_ns
            cur_tier_ns = 0
            last_tier = tier

        wloss = hp0 - cur_hp

        # 1. Non-snipe event contacts: only unsettled, undone events in raw_ns
        cand_ns = raw_ns & inv_done & ~settled_ns
        while cand_ns:
            eb = cand_ns & -cand_ns
            cand_ns ^= eb
            ns_idx = eb.bit_length() - 1
            for gbit, orig_pos in ns_ev_origins[ns_idx]:
                if newly & gbit:
                    rk = (neg_hp, pushes, orig_pos, csnipe)
                    prev_rk = contact_rank.get(ns_idx)
                    if prev_rk is None or rk < prev_rk:
                        contact_rank[ns_idx] = rk
                        best_contacts[ns_idx] = (orig_pos, wloss, csnipe)
                        cur_tier_ns |= eb
                    break

        # 2. Live snipe monster contacts (only when touching snipe floors)
        if uses_snipe and csnipe and (newly & sfg_mask):
            live_snipes = {
                s_p: snipe_indices[slot]
                for slot, s_p in enumerate(csnipe)
                if s_p is not None and not (done & snipe_bits[slot])
            }
            if live_snipes:
                tmp = newly & sfg_mask
                while tmp:
                    gb = tmp & -tmp
                    tmp ^= gb
                    g = gb.bit_length() - 1
                    for pos_g in groups[g]:
                        for target, _ in neighbors[pos_g]:
                            s_idx = live_snipes.get(target)
                            if s_idx is not None:
                                rk = (neg_hp, pushes, pos_g, csnipe)
                                prev_rk = contact_rank.get(s_idx)
                                if prev_rk is None or rk < prev_rk:
                                    contact_rank[s_idx] = rk
                                    best_contacts[s_idx] = (pos_g, wloss, csnipe)

        # 3. Dynamic walk edges out of newly reached groups
        tmp = newly & dw_groups_mask
        while tmp:
            gb = tmp & -tmp
            tmp ^= gb
            g = gb.bit_length() - 1
            for target_gid, tbit, dest_gid, dbit, charged, is_sf, fast_haz in dw_edges_fast[g]:
                if charged is None:
                    if (blk & dbit) or (cur_seen & dbit):
                        continue
                    heappush(pq, (neg_hp, pushes, dest_gid, csnipe))
                else:
                    if blk & tbit:
                        continue
                    if not (ahaz & tbit):
                        if (cvis & dbit) or (cur_seen & dbit):
                            continue
                        heappush(pq, (neg_hp, pushes, dest_gid, csnipe))
                    else:
                        if not is_sf and (cur_seen & dbit):
                            continue
                        if fast_haz is not None:
                            dmg, zpairs, pmasks = fast_haz
                            if zpairs:
                                for mbit, zdmg in zpairs:
                                    if not (done & mbit):
                                        dmg += zdmg
                            nhp = cur_hp - dmg
                            if nhp <= 0:
                                continue
                            if pmasks and nhp > 1:
                                for pm in pmasks:
                                    if not (done & pm):
                                        nhp -= (nhp + between_ceil_add) >> 1
                                        break
                            heappush(pq, (-nhp, pushes, dest_gid, csnipe))
                        else:
                            nhp, next_snipe = apply_cb(charged, done, csnipe, cur_hp, state=state)
                            if nhp <= 0:
                                continue
                            npushes = pushes + (1 if next_snipe != csnipe else 0)
                            if npushes > max_pushes:
                                continue
                            if next_snipe == csnipe:
                                if cur_seen & dbit:
                                    continue
                            elif seen_by_snipe.get(next_snipe, 0) & dbit:
                                continue
                            heappush(pq, (-nhp, npushes, dest_gid, next_snipe))

    _ingest_safe_comp(start_grp, hp0, 0, snipe0)
    pops = 0
    while pq:
        neg_hp, pushes, grp, csnipe = heappop(pq)
        if seen_by_snipe.get(csnipe, 0) & (1 << grp):
            continue
        pops += 1
        if csnipe != snipe0 and pops > max_pops:
            continue
        _ingest_safe_comp(grp, -neg_hp, pushes, csnipe)

    if len(sc_cache) >= 16384:
        sc_cache.clear()
    sc_cache[sc_key] = best_contacts
    return best_contacts


def _enemy_is_hp_monotone(val):
    if not isinstance(val, tuple) or len(val) <= 9 or not val[9]:
        return True
    ex = val[9]
    if len(ex) >= 7 and bool(ex[6]):
        return False
    if len(ex) >= 6 and ex[5] and float(ex[5]) > 1.0:
        return False
    return True


def _get_s2_potion_prune_meta(tower):
    """Precompute exact single-entrance dead-end pocket cuts for HP potions on tower."""
    meta = getattr(tower, "_s2_pot_prune_meta", None)
    if meta is not None:
        return meta

    events = getattr(tower, "events", None)
    cells = getattr(tower, "cells", None)
    neighbors = getattr(tower, "neighbors", None)
    parts = getattr(tower, "parts", None)
    if not events or not cells or not neighbors or not parts:
        meta = (False, {}, 0)
        try:
            tower._s2_pot_prune_meta = meta
        except Exception:
            pass
        return meta

    for ev in events:
        if ev.kind == "monster" and not _enemy_is_hp_monotone(ev.value):
            meta = (False, {}, 0)
            tower._s2_pot_prune_meta = meta
            return meta
    for mut_list in (getattr(tower, "enemy_mutations", None) or {}).values():
        for _, new_val in mut_list:
            if not _enemy_is_hp_monotone(new_val):
                meta = (False, {}, 0)
                tower._s2_pot_prune_meta = meta
                return meta

    floor_snipe_mask = {}
    if getattr(tower, "uses_snipe_state", False):
        for s_idx in getattr(tower, "snipe_indices", ()):
            fn = events[s_idx].at[0]
            floor_snipe_mask[fn] = floor_snipe_mask.get(fn, 0) | (1 << s_idx)

    forbidden_ev = int(getattr(tower, "required", 0)) | int(getattr(tower, "sentries", 0))
    for req in (getattr(tower, "cell_prereqs", None) or {}).values():
        forbidden_ev |= int(req)
    for req in (getattr(tower, "event_prereqs", None) or {}).values():
        forbidden_ev |= int(req)
    for req in (getattr(tower, "shop_unlock_mask", None) or {}).values():
        forbidden_ev |= int(req)
    for idx_d in (getattr(tower, "event_dests", None) or {}):
        forbidden_ev |= 1 << int(idx_d)
    for mut_list in (getattr(tower, "enemy_mutations", None) or {}).values():
        for trig_bit, _ in mut_list:
            forbidden_ev |= int(trig_bit)

    portals = getattr(tower, "portals", None) or {}
    event_dests = getattr(tower, "event_dests", None) or {}
    special_cells = {
        getattr(tower, "boss_at", None),
        getattr(tower, "exit_at", None),
        getattr(tower, "gate_at", None),
    }
    special_cells.update(portals.keys())
    special_cells.update(portals.values())
    special_cells.update(event_dests.values())
    for sh in getattr(tower, "shops", ()) or ():
        if not getattr(sh, "remote", True) and getattr(sh, "at", None) is not None:
            special_cells.add(sh.at)

    out_nbrs = {u: {v for v, _ in nbrs} for u, nbrs in neighbors.items()}
    all_adj = {u: set(vs) for u, vs in out_nbrs.items()}
    for u, vs in out_nbrs.items():
        for v in vs:
            all_adj.setdefault(v, set()).add(u)

    event_at = getattr(tower, "event_at", None) or {}
    step_into_mask = int(getattr(tower, "step_into_item_mask", 0)) | int(
        getattr(tower, "step_into_trigger_mask", 0)
    )

    prunable_potions = {}
    for idx, ev in enumerate(events):
        if ev.kind != "hp" or ev.value < 0:
            continue
        ebit = 1 << idx
        if ebit & forbidden_ev:
            continue
        p0 = ev.at
        if p0 not in cells or p0 in special_cells:
            continue
        adj0 = all_adj.get(p0, ())
        if len(adj0) != 1:
            continue
        u1 = next(iter(adj0))
        if u1 not in cells or u1 not in out_nbrs.get(p0, ()) or p0 not in out_nbrs.get(u1, ()):
            continue

        cuts = []
        pocket = {p0}
        req_done = 0
        prev_c, cur_c = p0, u1
        for _ in range(16):
            if cur_c in parts:
                cuts.append((cur_c, 1 << parts[cur_c], req_done, frozenset(pocket)))
            if cur_c not in cells or cur_c in special_cells:
                break
            adj_c = all_adj.get(cur_c, ())
            if len(adj_c) != 2 or prev_c not in adj_c:
                break
            nxt_c = next(x for x in adj_c if x != prev_c)
            if (
                nxt_c in pocket
                or nxt_c not in cells
                or prev_c not in out_nbrs.get(cur_c, ())
                or nxt_c not in out_nbrs.get(cur_c, ())
                or cur_c not in out_nbrs.get(nxt_c, ())
            ):
                break
            ev_on_cur = event_at.get(cur_c)
            if ev_on_cur is not None:
                req_done |= 1 << ev_on_cur
            pocket.add(cur_c)
            prev_c, cur_c = cur_c, nxt_c

        if cuts:
            prunable_potions[idx] = (
                floor_snipe_mask.get(p0[0], 0),
                tuple(cuts),
            )

    meta = (True, prunable_potions, step_into_mask)
    tower._s2_pot_prune_meta = meta
    return meta


def s2_should_prune_loss_potion(
    tower,
    analysis,
    e,
    idx,
    ebit,
    walk_loss,
    arr_snipe,
    cur_snipe0,
    potion_unlocks_fn,
    origin,
    *,
    state=None,
    cur_safe_vis=None,
):
    """Prune provably dominated single-entrance dead-end pocket net-loss HP potions.

    Fail-closed completeness guarantees:
    - Never prunes corridor/pass-through potions (requires degree-1 cul-de-sac pocket).
    - Never prunes when any snipe monster on e.at's floor is still alive (preserves both
      step-into snipe pushes and vacating snipe retreat cells).
    - Never prunes cross-hazard room relocations (requires the pocket's sole vertex-cut
      entrance to be already reachable at 0 HP cost in cur_safe_vis).
    - Never prunes on non-HP-monotone towers (vamp_add or vamp_ratio > 1.0).
    """
    if e.kind != "hp" or state is None or cur_safe_vis is None:
        return False
    if arr_snipe != cur_snipe0:
        return False
    hp_mono, prunable_potions, step_into_mask = _get_s2_potion_prune_meta(tower)
    if not hp_mono:
        return False
    pinfo = prunable_potions.get(idx)
    if pinfo is None:
        return False
    f_snipe_mask, cuts = pinfo
    done = state.done
    if f_snipe_mask and (done & f_snipe_mask) != f_snipe_mask:
        return False
    if ebit & (
        getattr(analysis, "prereq_sources", 0)
        | getattr(analysis, "dest_event_mask", 0)
        | getattr(analysis, "mutation_trigger_mask", 0)
    ):
        return False
    if walk_loss < e.value:
        if not (step_into_mask & ebit) or not tower.has_entry_check_block(e.at, done, arr_snipe):
            return False

    cur_at = state.at
    event_at = tower.event_at
    has_zero_cost_cut = False
    for cut_cell, cut_gbit, req_done, pocket_cells in cuts:
        if not (cur_safe_vis & cut_gbit):
            continue
        if req_done and (done & req_done) != req_done:
            continue
        if cur_at in pocket_cells:
            continue
        ev_cut = event_at.get(cut_cell)
        if ev_cut is not None and not (done & (1 << ev_cut)):
            continue
        if cut_cell != cur_at and tower.has_entry_check_block(cut_cell, done, cur_snipe0):
            continue
        has_zero_cost_cut = True
        break
    if not has_zero_cost_cut:
        return False

    nxt = tower.resolve(state, idx, origin, walk_loss=walk_loss, snipe_pos=arr_snipe)
    if nxt is None:
        return False
    if nxt.hp > state.hp or getattr(nxt, "snipe_pos", ()) != cur_snipe0:
        return False
    return True


def s2_bucket_mask(tower, analysis, work_mask):
    """Compressed effective-progress bucket mask for S2 spatial towers.

    Strips non-structural HP potions and fine-grained gem/key pickups on large
    dynamic-walk / HP-punish towers so states with identical structural progress
    converge into the same bucket instead of fragmenting across 350+ micro-buckets.
    Also includes breakable-wall bits when spatial break tools are active so
    wall-breaking actions advance bucket progress cleanly instead of stalling
    at +0 progress against states that did not spend a tool.
    """
    breakable_mask = (
        getattr(tower, "breakable_mask", 0)
        if getattr(tower, "uses_spatial_tools", False)
        else 0
    )
    has_hazards = bool(getattr(tower, "has_any_hazards", False) or getattr(tower, "cell_hazards", None))
    uses_dyn = bool(getattr(tower, "uses_dynamic_walk", False))
    has_hp_punish = bool(getattr(analysis, "has_hp_punish", False))
    if not (has_hazards and (uses_dyn or has_hp_punish)):
        return work_mask | breakable_mask

    hp_mask = getattr(analysis, "hp_mask", 0)
    core = (
        getattr(analysis, "monster_mask", 0)
        | getattr(analysis, "door_mask", 0)
        | getattr(analysis, "scale_mask", 0)
        | getattr(analysis, "toll_mask", 0)
        | getattr(analysis, "paid_trade_mask", 0)
        | getattr(analysis, "mandatory_key_mask", 0)
        | getattr(analysis, "item_mask", 0)
        | breakable_mask
        | (
            getattr(analysis, "mutation_trigger_mask", 0)
            & ~getattr(analysis, "weakening_mut_triggers", 0)
        )
    ) & ~getattr(analysis, "boss_mask", 0)

    # Preserve gem/key granularity only on very small S2 towers where core progress is sparse.
    if len(tower.events) <= 96 and not uses_dyn:
        return (
            (work_mask & ~hp_mask)
            | getattr(analysis, "gem_mask", 0)
            | getattr(analysis, "key_mask", 0)
            | core
        )
    if core.bit_count() < 24:
        return (
            (work_mask & ~hp_mask)
            | getattr(analysis, "gem_mask", 0)
            | getattr(analysis, "key_mask", 0)
            | core
        )
    return core


def s2_plain_state_key(tower, analysis, st, vis_val, *, has_hazards, uses_rich_plain_key, pos_k=None):
    """Canonical domination-equivalence key for S2 non-currency-pareto buckets.

    Intentionally omits `hatred` when uses_hatred_state is active so states with
    identical (done, zero-hazard component, live snipe positions, stats/keys) can
    be compared via exact 2D (hp, -hatred) Pareto domination.
    """
    snipe_raw = getattr(st, "snipe_pos", ())
    if getattr(tower, "uses_snipe_state", False) and snipe_raw:
        snipe_norm = normalize_snipe_pos(
            st.done, snipe_raw, tower.snipe_indices, getattr(tower, "snipe_mask", None)
        )
    else:
        snipe_norm = ()

    if pos_k is None:
        if has_hazards:
            pos_k = analysis.zero_hazard_reach(st.done, st.at, snipe_norm)[0]
        else:
            pos_k = vis_val

    if not uses_rich_plain_key:
        return (st.done, pos_k)

    # Include stats/keys/resources that may vary for the same done bitmask,
    # while leaving `hatred` to 2D Pareto domination.
    return (
        st.done,
        pos_k,
        snipe_norm,
        getattr(st, "bombs", 0),
        getattr(st, "wands", 0),
        getattr(st, "tools", ()),
        st.attack,
        st.defense,
        st.ward,
        st.rank,
        st.xp,
        st.keys,
    )


def insert_s2_plain_bucket(dest_bucket, key, cand_entry, *, use_hatred_pareto=False):
    """Insert cand_entry into dest_bucket[key] with exact domination pruning.

    Returns the number of dominated states dropped (0 or >=1).
    When use_hatred_pareto is True, maintains an exact 2D Pareto frontier maximizing
    `hp` and minimizing `hatred` (since higher hatred strictly increases future
    battle damage and never provides any benefit).
    """
    if not use_hatred_pareto:
        old = dest_bucket.get(key)
        if old is None:
            dest_bucket[key] = cand_entry
            return 0
        if old[0].state.hp < cand_entry[0].state.hp:
            dest_bucket[key] = cand_entry
        return 1

    new_st = cand_entry[0].state
    new_hp = new_st.hp
    new_hat = getattr(new_st, "hatred", 0)
    prior = dest_bucket.get(key)
    if not prior:
        dest_bucket[key] = (cand_entry,)
        return 0

    kept = []
    dropped = 0
    for old_entry in prior:
        old_st = old_entry[0].state
        old_hp = old_st.hp
        old_hat = getattr(old_st, "hatred", 0)
        if old_hp >= new_hp and old_hat <= new_hat:
            return 1
        if new_hp >= old_hp and new_hat <= old_hat:
            dropped += 1
            continue
        kept.append(old_entry)
    kept.append(cand_entry)
    dest_bucket[key] = tuple(kept)
    return dropped


def flatten_s2_plain_bucket(bucket, *, use_hatred_pareto=False):
    """Return a flat list of entries from an S2 plain bucket."""
    if not use_hatred_pareto:
        return list(bucket.values())
    out = []
    for plist in bucket.values():
        out.extend(plist)
    return out


def s2_scale_deferral_width(tower, width):
    """Choose beam width for S2 scale-deferral phases."""
    if getattr(tower, "uses_dynamic_walk", False):
        return min(width, 16 if HAS_S2_C_KERNEL else 10)
    return min(width, 120)


def s2_hp_scale_factors(tower, scale_mask):
    """Return tuple of (event_bit, hp_mult) for multiplicative HP scale events."""
    if not scale_mask:
        return ()
    out = []
    rem = scale_mask
    events = tower.events
    while rem:
        sb = rem & -rem
        rem ^= sb
        ev = events[sb.bit_length() - 1]
        if isinstance(ev.value, tuple) and ev.value and ev.value[0] > 1:
            out.append((sb, float(ev.value[0])))
    return tuple(out)


def s2_remaining_hp_mult(done, hp_scale_factors):
    """Return product of uncollected HP scale multipliers for `done`."""
    mult = 1.0
    for sbit, smult in hp_scale_factors:
        if not (done & sbit):
            mult *= smult
    return mult


def s2_prescale_hp_terms(
    eff_hp,
    unlk_p,
    l_val,
    rem_hp_mult,
    *,
    scale_phase=False,
    has_live_vamp=False,
    bv_p=None,
    scc_p=None,
    gamma=0.50,
    vamp_bank_disc=0.04,
):
    """Compute pre-scale multiplier-aware (hp_term, pot_term) for S2 towers.

    Before multiplicative HP scales (e.g. HP x2 potions) are collected, each
    point of HP lost to deferrable optional monsters or hazardous walking costs
    `rem_hp_mult` points of post-scale HP. Scaling the pre-scale HP pool by
    `rem_hp_mult ** gamma` preserves smooth continuity across scale pickup
    while discouraging premature pre-scale HP burn. When vampire/HP-punish
    monsters remain alive outside `scale_phase`, a mild `vamp_bank_disc` on
    current `eff_hp` relative to uncollected safe potions preserves the
    vampire-bank balance.
    """
    eff_mult = (rem_hp_mult ** gamma) if (gamma > 0.0 and rem_hp_mult > 1.0) else 1.0
    if scale_phase and bv_p is not None and scc_p is not None:
        pot_term = (
            eff_mult * scc_p
            + (0.86 * eff_mult) * (bv_p - scc_p)
            + 0.72 * (unlk_p - bv_p)
            + l_val
        )
    else:
        pot_term = eff_mult * unlk_p + l_val

    hp_mult = eff_mult
    if (
        vamp_bank_disc > 0.0
        and not scale_phase
        and has_live_vamp
        and eff_mult > 1.0
    ):
        hp_mult = eff_mult * (1.0 - vamp_bank_disc)
    return hp_mult * eff_hp, pot_term


def s2_prescale_hatred_mult(rem_hp_mult, *, hat_gamma=0.50):
    """Scale hatred penalty while multiplicative HP scales remain uncollected."""
    if hat_gamma > 0.0 and rem_hp_mult > 1.0:
        return rem_hp_mult ** hat_gamma
    return 1.0


def s2_dual_beam_params(hp_scale_prod, *, key_scarce=False, uses_dynamic_walk=False):
    """Return complementary (Arm A, Arm B) smooth-stat heuristic specs for S2 dual-beam.

    Arm A prioritizes structural progress, gems, and scarce keys with moderate
    pre-scale awareness (gamma=0.50). Arm B prioritizes pre-scale net HP
    retention and low cumulative hatred (gamma=0.75, milder stat/key greed).
    """
    div = (hp_scale_prod ** 0.04) if hp_scale_prod > 1.0 else 1.0
    kw_a = (
        1.20
        if (key_scarce and uses_dynamic_walk)
        else (0.65 if key_scarce else 0.0)
    )
    kw_b = 0.95 if (key_scarce and uses_dynamic_walk) else (0.50 if key_scarce else 0.0)
    arm_a = {
        "atk_mult": 1.25 / div,
        "def_mult": 1.19 / div,
        "ward_mult": 1.0,
        "key_weight": kw_a,
        "prescale_gamma": 0.50 if hp_scale_prod > 1.0 else 0.0,
    }
    arm_b = {
        "atk_mult": 0.95 / div,
        "def_mult": 0.95 / div,
        "ward_mult": 0.80,
        "key_weight": kw_b,
        "prescale_gamma": 0.75 if hp_scale_prod > 1.0 else 0.0,
    }
    return arm_a, arm_b


def s2_merge_diverse_anchors(anchor_pools, analysis, *, hp_scale_prod=1.0, limit=8):
    """Merge Phase-1 S2 anchor pools and pick diverse top anchors across 3 axes.

    Axes:
      1. Composite heuristic score (with mandatory-key priority + residual HP weight)
      2. Pre-scale net HP pool (hp + unlocked_potions) with low hatred tie-break
      3. High combat stat progress (attack + defense, -hatred)
    """
    combined = []
    for pool in anchor_pools:
        if pool:
            combined.extend(pool.values())
    if not combined:
        return []
    has_mk_vals = [it for it in combined if it[0] >= 1e9]
    elig = has_mk_vals if has_mk_vals else combined
    gem_mask = getattr(analysis, "gem_mask", 0)
    if not getattr(analysis, "is_full_clear", True) and gem_mask:
        max_g = max((c.state.done & gem_mask).bit_count() for _, c in elig)
        min_g = max(0, max_g - 6)
        elig = [(sc, c) for sc, c in elig if (c.state.done & gem_mask).bit_count() >= min_g]
    if not elig:
        return []

    has_unlk = hasattr(analysis, "unlocked_potions")
    base_hp_w = (hp_scale_prod ** 0.50) if hp_scale_prod > 1.0 else 1.0
    extra_hp_w = max(0.0, hp_scale_prod * 0.65 - base_hp_w) if hp_scale_prod > 1.0 else 0.0

    def _pool_hp(node):
        st = node.state
        return st.hp + (analysis.unlocked_potions(st.done, st.at) if has_unlk else 0)

    by_score = sorted(
        elig,
        key=lambda it: it[0] + extra_hp_w * _pool_hp(it[1]),
        reverse=True,
    )
    by_hp = sorted(
        elig,
        key=lambda it: (_pool_hp(it[1]), -getattr(it[1].state, "hatred", 0), it[1].state.attack + it[1].state.defense),
        reverse=True,
    )
    by_stats = sorted(
        elig,
        key=lambda it: (it[1].state.attack + it[1].state.defense, _pool_hp(it[1]), -getattr(it[1].state, "hatred", 0)),
        reverse=True,
    )

    picked = []
    seen_done = set()
    queues = (by_score, by_hp, by_stats)
    cursors = [0, 0, 0]
    while len(picked) < limit:
        added_any = False
        for qi, q in enumerate(queues):
            while cursors[qi] < len(q):
                cand = q[cursors[qi]][1]
                cursors[qi] += 1
                if cand.state.done in seen_done:
                    continue
                seen_done.add(cand.state.done)
                picked.append(cand)
                added_any = True
                break
            if len(picked) >= limit:
                break
        if not added_any:
            break
    return picked


_PRESCALE_HARVEST_MAX_STEPS = 64


def _s2_pure_hp_mask(tower, analysis):
    """Return bitmask of pure-HP recovery events (excluding multiplicative scales)."""
    cached = getattr(analysis, "_s2_pure_hp_mask_cache", None)
    if cached is not None:
        return cached
    scale_mask = getattr(analysis, "scale_mask", 0)
    mask = 0
    for idx, ev in enumerate(tower.events):
        if scale_mask & (1 << idx):
            continue
        if ev.kind in ("hp", "potion"):
            if isinstance(ev.value, (int, float)) and ev.value > 0:
                mask |= 1 << idx
        elif ev.kind == "stat" and isinstance(ev.value, tuple) and ev.value:
            if isinstance(ev.value[0], int):
                if ev.value[0] == 0 and len(ev.value) >= 2 and ev.value[1] > 0:
                    mask |= 1 << idx
            else:
                if all(isinstance(p, tuple) and len(p) >= 2 and p[0] == 0 and p[1] > 0 for p in ev.value):
                    mask |= 1 << idx
    try:
        analysis._s2_pure_hp_mask_cache = mask
    except Exception:
        pass
    return mask


def s2_harvest_prescale_potions(tower, analysis, node, *, max_steps=_PRESCALE_HARVEST_MAX_STEPS):
    """Greedily collect reachable net-HP-positive potions before multiplicative HP scales.

    Only collects pure-HP recovery events (excluding `scale_mask`) that
    strictly increase HP with zero degradation to hatred, combat stats, keys, or
    snipe positions. Zero-walk-loss potions are collected ahead of low-loss ones.
    """
    from .static_solver import Node

    potion_mask = _s2_pure_hp_mask(tower, analysis)
    if not potion_mask or node is None:
        return node

    uses_dyn = bool(getattr(tower, "uses_dynamic_walk", False))
    cur = node
    for _ in range(max_steps):
        st = cur.state
        rem_pots = potion_mask & ~st.done
        if not rem_pots:
            break
        if uses_dyn:
            sc = tower.state_contacts(st, need_moves=False)
            avail = sc.items()
        else:
            contacts, _, dist = tower.reach_with_costs(st.done, st.at)
            avail = ((ev_i, (orig, dist[orig], None)) for ev_i, (orig, _) in contacts.items())

        st_hat = getattr(st, "hatred", 0)
        st_snipe = getattr(st, "snipe_pos", ())
        best_pick = None
        best_key = None
        for ev_idx, (origin, wloss, arr_sn) in avail:
            if not (rem_pots & (1 << ev_idx)):
                continue
            if st.hp <= wloss:
                continue
            nxt = tower.resolve(st, ev_idx, origin, walk_loss=wloss, snipe_pos=arr_sn)
            if nxt is None or nxt.hp <= st.hp:
                continue
            if (
                getattr(nxt, "hatred", 0) > st_hat
                or nxt.keys != st.keys
                or nxt.attack < st.attack
                or nxt.defense < st.defense
                or nxt.ward < st.ward
                or getattr(nxt, "snipe_pos", ()) != st_snipe
            ):
                continue
            gain = nxt.hp - st.hp
            key = (1 if wloss == 0 else 0, gain, -wloss)
            if best_key is None or key > best_key:
                best_key = key
                best_pick = (ev_idx, nxt)

        if best_pick is None:
            break
        cur = Node(best_pick[1], cur, best_pick[0])
    return cur


def s2_decoupled_scale_anchors(tower, analysis, anchors, *, max_anchors=10):
    """Build decoupled pre-scale harvested and chained-scale anchors for Phase 2.

    For towers with multiplicative HP scales (especially multiple x2 holy waters),
    harvesting safe unlocked potions before entering Phase 2 prevents beam search
    from triggering a scale event at low lazy-HP while sitting on a large pool of
    unlocked potions. Also attempts a direct harvest->scale->harvest chain when
    multiple scales are immediately reachable, while retaining original anchors
    for vampire-bank completeness.
    """
    from .static_solver import Node

    if not anchors:
        return []
    scale_mask = getattr(analysis, "scale_mask", 0)
    hp_factors = s2_hp_scale_factors(tower, scale_mask)
    if not hp_factors:
        return list(anchors)[:max_anchors]

    uses_dyn = bool(getattr(tower, "uses_dynamic_walk", False))
    hp_scale_bits = [sb for sb, _ in hp_factors]

    out = []
    seen = set()

    def _add(nd):
        if nd is None:
            return
        st = nd.state
        sig = (st.done, st.hp, getattr(st, "hatred", 0))
        if sig not in seen:
            seen.add(sig)
            out.append(nd)

    harvested_list = []
    for cand in anchors:
        harv = s2_harvest_prescale_potions(tower, analysis, cand)
        harvested_list.append((cand, harv))
        _add(harv)

    # When multiple multiplicative HP scales exist, try chaining harvest -> scale -> harvest
    if len(hp_scale_bits) >= 2:
        for _cand, harv in harvested_list[:4]:
            cur = harv
            took_any = False
            for _ in range(len(hp_scale_bits)):
                st = cur.state
                rem_sc = 0
                for sb in hp_scale_bits:
                    if not (st.done & sb):
                        rem_sc |= sb
                if not rem_sc:
                    break
                if uses_dyn:
                    sc = tower.state_contacts(st, need_moves=False)
                    avail = sc.items()
                else:
                    contacts, _, dist = tower.reach_with_costs(st.done, st.at)
                    avail = ((ev_i, (orig, dist[orig], None)) for ev_i, (orig, _) in contacts.items())
                best_sc = None
                best_hp = st.hp
                st_hat = getattr(st, "hatred", 0)
                for ev_idx, (origin, wloss, arr_sn) in avail:
                    if not (rem_sc & (1 << ev_idx)):
                        continue
                    if st.hp <= wloss:
                        continue
                    nxt = tower.resolve(st, ev_idx, origin, walk_loss=wloss, snipe_pos=arr_sn)
                    if nxt is not None and nxt.hp > best_hp and getattr(nxt, "hatred", 0) <= st_hat:
                        best_hp = nxt.hp
                        best_sc = (ev_idx, nxt)
                if best_sc is None:
                    break
                cur = Node(best_sc[1], cur, best_sc[0])
                cur = s2_harvest_prescale_potions(tower, analysis, cur)
                took_any = True
            if took_any:
                _add(cur)

    # Retain original un-harvested anchors as fallback (e.g., vampire-bank routes)
    for cand, _harv in harvested_list:
        _add(cand)

    return out[:max_anchors]


def s2_prescale_defer_polish(tower, analysis, node):
    """Harvest reachable net-HP-positive potions right before multiplicative HP scales in a chain.

    For each multiplicative HP scale event in `node`'s route, attempts inserting
    `s2_harvest_prescale_potions` immediately before the scale pickup and replaying
    the remaining suffix (skipping any potions already collected during harvest).
    Accepts strictly higher final HP (with non-worse hatred and required progress).
    """
    from .static_solver import Node, _chain_nodes

    if node is None:
        return node
    scale_mask = getattr(analysis, "scale_mask", 0)
    hp_factors = s2_hp_scale_factors(tower, scale_mask)
    if not hp_factors:
        return node
    hp_scale_mask = 0
    for sb, _ in hp_factors:
        hp_scale_mask |= sb

    uses_dyn = bool(getattr(tower, "uses_dynamic_walk", False))
    pure_hp_mask = _s2_pure_hp_mask(tower, analysis)
    best = node

    chain = _chain_nodes(best)
    scale_indices = [
        k for k in range(1, len(chain))
        if isinstance(chain[k].event, int) and (hp_scale_mask & (1 << chain[k].event))
    ]
    for _sc_k in scale_indices:
        chain = _chain_nodes(best)
        # Re-locate scale index in current best
        cur_k = None
        for k in range(1, len(chain)):
            if isinstance(chain[k].event, int) and (hp_scale_mask & (1 << chain[k].event)):
                if k >= _sc_k:
                    cur_k = k
                    break
        if cur_k is None or cur_k <= 0:
            continue
        harv = s2_harvest_prescale_potions(tower, analysis, chain[cur_k - 1])
        if harv is chain[cur_k - 1]:
            continue
        cur = harv
        ok = True
        for suf_nd in chain[cur_k:]:
            ev = suf_nd.event
            if isinstance(ev, int) and (cur.state.done & (1 << ev)):
                if pure_hp_mask & (1 << ev):
                    continue
                ok = False
                break
            if isinstance(ev, int):
                if uses_dyn:
                    sc = tower.state_contacts(cur.state, need_moves=False)
                    it = sc.get(ev)
                    if it is None or cur.state.hp <= it[1]:
                        ok = False
                        break
                    nxt = tower.resolve(cur.state, ev, it[0], walk_loss=it[1], snipe_pos=it[2])
                else:
                    contacts, _, dist = tower.reach_with_costs(cur.state.done, cur.state.at)
                    it = contacts.get(ev)
                    if it is None:
                        ok = False
                        break
                    wl = dist[it[0]]
                    if cur.state.hp <= wl:
                        ok = False
                        break
                    nxt = tower.resolve(cur.state, ev, it[0], walk_loss=wl)
                if nxt is None:
                    ok = False
                    break
                cur = Node(nxt, cur, ev)
            else:
                ok = False
                break
        if (
            ok
            and (cur.state.done & best.state.done) == best.state.done
            and cur.state.hp > best.state.hp
            and getattr(cur.state, "hatred", 0) <= getattr(best.state, "hatred", 0)
        ):
            best = cur
    return best


def _s2_stat_or_equip_gain(ev):
    """Return total absolute combat stat gain for a StaticTowerIR stat/equip event."""
    val = ev.value
    if not isinstance(val, tuple) or not val:
        return 0
    if ev.kind == "stat":
        if isinstance(val[0], int):
            return abs(val[1]) if len(val) >= 2 and isinstance(val[1], (int, float)) else 0
        total = 0
        for pair in val:
            if isinstance(pair, tuple) and len(pair) >= 2 and isinstance(pair[1], (int, float)):
                total += abs(pair[1])
        return total
    if ev.kind == "equip" and len(val) >= 4:
        return sum(abs(v) for v in val[1:4] if isinstance(v, (int, float)))
    return 0


def s2_lns_window_specs(chain, tower, analysis, *, win_size=14, stride=5):
    """Return prioritized (i, j) chain index windows for S2 LNS re-optimization.

    Prioritizes windows bracketing multiplicative HP scale pickups and large
    stat milestones ahead of standard sliding work-event windows.
    """
    n = len(chain)
    if n <= 3:
        return []
    boss_idx = getattr(analysis, "boss_index", -1)
    scale_mask = getattr(analysis, "scale_mask", 0)
    end_limit = n - (1 if chain[-1].event == boss_idx else 0)
    events = tower.events

    scale_steps = []
    work_indices = []
    for k in range(1, end_limit):
        ev = chain[k].event
        if ev == boss_idx:
            continue
        is_scale = isinstance(ev, int) and bool(scale_mask & (1 << ev))
        if is_scale:
            scale_steps.append(k)
        is_big_stat = (
            isinstance(ev, int)
            and events[ev].kind in ("stat", "equip")
            and _s2_stat_or_equip_gain(events[ev]) >= 4
        )
        if (
            is_scale
            or is_big_stat
            or chain[k].state.hp < chain[k - 1].state.hp
            or (isinstance(ev, int) and events[ev].kind == "door")
            or (isinstance(ev, tuple) and ev[0] in ("bomb", "battle_choice", "use_wand", "use_tool"))
        ):
            work_indices.append(k)

    windows = []
    seen = set()
    half = max(4, win_size // 2)
    for sk in scale_steps:
        i = max(0, sk - half)
        j = min(end_limit - 1, sk + half)
        if j > i + 1 and (i, j) not in seen:
            seen.add((i, j))
            windows.append((i, j))
        # Also bracket the immediate pre-scale segment
        i_pre = max(0, sk - win_size)
        j_pre = min(end_limit - 1, sk)
        if j_pre > i_pre + 1 and (i_pre, j_pre) not in seen:
            seen.add((i_pre, j_pre))
            windows.append((i_pre, j_pre))

    if len(work_indices) > 2:
        for start_w in range(0, len(work_indices), stride):
            end_w = min(start_w + win_size - 1, len(work_indices) - 1)
            if end_w - start_w < 3:
                continue
            i = work_indices[start_w] - 1
            j = (
                work_indices[end_w + 1] - 1
                if end_w + 1 < len(work_indices)
                else end_limit - 1
            )
            if j > i + 1 and (i, j) not in seen:
                seen.add((i, j))
                windows.append((i, j))
    return windows

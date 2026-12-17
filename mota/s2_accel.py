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


def s2_fast_state_contacts(tower, state, *, max_pops=60, max_pushes=2):
    """Accelerated exact state_contacts(need_moves=False) for S2 dynamic-walk towers.

    Mathematically identical to StaticTowerIR.state_contacts(..., need_moves=False):
    - Uses C99 bitmask BFS (`S2GraphKernel.fill`) when compiled to compute both safe
      visited groups and non-snipe event contact union in one pass.
    - Exploits Dijkstra monotonicity of (-cur_hp, pushes) to maintain a `settled_ns`
      event bitmask and per-snipe `seen_by_snipe[csnipe]` visited bitmask.
    - Skips already-seen non-snipe dynamic walk targets before hazard evaluation and
      inlines static/zone hazard damage for non-pincer, non-snipe-floor cells.
    """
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

    base_blk = tower._ns_block_all
    d_tmp = done
    for tbl in tower._ns_block_tables:
        if not d_tmp:
            break
        base_blk &= ~tbl[d_tmp & 255]
        d_tmp >>= 8
    for bit, req in tower._ns_extra_blocked:
        if (done & req) != req:
            base_blk |= bit

    parts = tower.parts
    active_haz_fn = tower.active_hazard_group_mask
    mask_cache = {}

    def _get_masks(csnipe):
        m = mask_cache.get(csnipe)
        if m is not None:
            return m
        blk = base_blk
        if uses_snipe and csnipe:
            for slot, s_p in enumerate(csnipe):
                if s_p is not None and not (done & snipe_bits[slot]):
                    blk |= 1 << parts[s_p]
        ahaz = active_haz_fn(done, csnipe)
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


def s2_should_prune_loss_potion(
    tower, analysis, e, idx, ebit, walk_loss, arr_snipe, cur_snipe0, potion_unlocks_fn, origin
):
    """Prune pure HP-losing, non-unlocking hazard-detour potion pickups.

    Exact and sound: if walking through hazards to drink a potion costs walk_loss >= e.value
    (net HP <= 0), moves no snipe monster, unlocks no new region/event, and is not a
    prerequisite/destination/required event, taking it is strictly dominated by not taking it.
    """
    if e.kind != "hp" or walk_loss <= 0 or walk_loss < e.value:
        return False
    if arr_snipe != cur_snipe0:
        return False
    if ebit & (
        getattr(tower, "required", 0)
        | getattr(analysis, "prereq_sources", 0)
        | getattr(analysis, "dest_event_mask", 0)
    ):
        return False
    if potion_unlocks_fn(idx, ebit, origin, walk_loss, arr_snipe):
        return False
    return True


def s2_bucket_mask(tower, analysis, work_mask):
    """Compressed effective-progress bucket mask for S2 spatial towers.

    Strips non-structural HP potions and fine-grained gem/key pickups on large
    dynamic-walk / HP-punish towers so states with identical structural progress
    converge into the same bucket instead of fragmenting across 350+ micro-buckets.
    """
    has_hazards = bool(getattr(tower, "has_any_hazards", False) or getattr(tower, "cell_hazards", None))
    uses_dyn = bool(getattr(tower, "uses_dynamic_walk", False))
    has_hp_punish = bool(getattr(analysis, "has_hp_punish", False))
    if not (has_hazards and (uses_dyn or has_hp_punish)):
        return work_mask

    hp_mask = getattr(analysis, "hp_mask", 0)
    core = (
        getattr(analysis, "monster_mask", 0)
        | getattr(analysis, "door_mask", 0)
        | getattr(analysis, "scale_mask", 0)
        | getattr(analysis, "toll_mask", 0)
        | getattr(analysis, "paid_trade_mask", 0)
        | getattr(analysis, "mandatory_key_mask", 0)
        | getattr(analysis, "item_mask", 0)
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
        return min(width, 12 if HAS_S2_C_KERNEL else 10)
    return min(width, 120)

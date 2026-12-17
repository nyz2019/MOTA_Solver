"""S2 spatial solver acceleration, bucket compression, and exact state domination.

Kept strictly decoupled from S1 / Rust paths so S2 work merges cleanly with S1.
"""


def normalize_snipe_pos(done, snipe_pos, snipe_indices):
    """Canonicalize snipe_pos by zeroing (None) slots whose snipe monster is already killed.

    Exact and sound: a defeated snipe monster never blocks, fires, or moves again.
    Returns the original tuple untouched (zero allocation) when already canonical.
    """
    if not snipe_pos or not snipe_indices:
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
        snipe_norm = normalize_snipe_pos(st.done, snipe_raw, tower.snipe_indices)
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
            # New entry is strictly or weakly dominated by an existing frontier state.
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
        return min(width, 10)
    return min(width, 120)

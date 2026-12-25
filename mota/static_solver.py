"""General static Magic Tower solver with incremental reachability, cut-door
pruning, exact pre-rank bounds, smooth dynamic key shadow pricing, lazy HP-pocket
pruning, 100% free-door beam search, cross-door destroy-and-repair, and LNS.
"""
import argparse
from collections import deque
from dataclasses import asdict, dataclass, field, replace
from fractions import Fraction
from functools import lru_cache
from heapq import heappop, heappush
import json
import math
from pathlib import Path
from time import perf_counter, perf_counter_ns

from .lightq_hard import PackedTower, unpack_route
from .lightq_necropolis import Necropolis, load_entry
from .lightq_sample import DATA, Node, verify_records
from .paths import REPLAY_DIR
from .rgss import load, string
from .rust_core import HAS_RUST_CORE, RustTowerBridge, tower_fits_rust_int_bounds
from .s2_accel import (
    flatten_s2_plain_bucket,
    insert_s2_plain_bucket,
    make_s2_graph_kernel,
    normalize_snipe_pos,
    s2_bucket_mask,
    s2_dual_beam_params,
    s2_hp_scale_factors,
    s2_lns_window_specs,
    s2_merge_diverse_anchors,
    s2_plain_state_key,
    s2_prescale_hatred_mult,
    s2_prescale_hp_terms,
    s2_remaining_hp_mult,
    s2_scale_deferral_width,
    s2_should_prune_loss_potion,
)


def _tower_battle_loss(tower, enemy, attack, defense, ward, hero_hp=0, hatred=0):
    if len(enemy) > 9 and enemy[9]:
        ex = enemy[9]
        has_hp = (len(ex) >= 6 and bool(ex[5])) or (len(ex) >= 9 and bool(ex[8]))
        has_hat = len(ex) >= 8 and bool(ex[7])
        if has_hp or has_hat:
            return tower.battle_loss(
                enemy,
                attack,
                defense,
                ward,
                hero_hp=hero_hp if has_hp else 0,
                hatred=hatred if has_hat else 0,
            )
    return tower.battle_loss(enemy, attack, defense, ward)


def _event_key_qty(value, color):
    """Return total quantity of `color` keys granted by a key event value."""
    if isinstance(value, int):
        return 1 if value == color else 0
    if value and isinstance(value[0], tuple):
        return sum(q for c, q in value if c == color)
    return value[1] if value[0] == color else 0


def _chunk_tables(values):
    """Build lookup tables for nonzero 8-bit chunks, in bit order."""
    total = sum(values)
    tables = []
    for start in range(0, len(values), 8):
        chunk = values[start:start + 8]
        if any(chunk):
            tables.append((start, tuple(
                sum(v for i, v in enumerate(chunk) if mask & (1 << i))
                for mask in range(256)
            )))
    return total, tuple(tables)


def _chunk_or_tables(bit_values):
    """Build 8-bit chunk OR-tables for O(N/8) remaining-bitmask queries."""
    total_or = 0
    for v in bit_values:
        total_or |= v
    tables = []
    for start in range(0, len(bit_values), 8):
        chunk = bit_values[start:start + 8]
        tbl = []
        for mask in range(256):
            acc = 0
            for i, v in enumerate(chunk):
                if mask & (1 << i):
                    acc |= v
            tbl.append(acc)
        tables.append(tuple(tbl))
    return total_or, tuple(tables)


def _remaining_sum(total, tables, done):
    rem = total
    for shift, table in tables:
        chunk = done >> shift
        if not chunk:
            break
        rem -= table[chunk & 255]
    return rem


def _remaining_or(total_or, tables, done):
    rem = total_or
    for table in tables:
        if not done:
            break
        rem &= ~table[done & 255]
        done >>= 8
    return rem


def _collect_free_s2(
    tower, analysis, node, vis, raw_contacts, blocked, allowed_mask=None, *, defer_leaf_hp=False
):
    """Zero-hazard-component auto-collection for S2 spatial/teleport towers."""
    skip_mask = (
        getattr(analysis, "_collect_skip_mask", 0)
        | getattr(analysis, "dest_event_mask", 0)
        | getattr(tower, "breakable_mask", 0)
        | getattr(tower, "temp_lock_trigger_mask", 0)
        | getattr(tower, "stat_reset_or_pct_mask", 0)
    )
    vamp_mask = getattr(analysis, "vampire_mask", 0)
    leaf_hp_mask = getattr(analysis, "leaf_hp_mask", 0)
    high_purge_mask = getattr(analysis, "high_purge_mask", 0)
    ward_gem_mask = getattr(analysis, "ward_gem_mask", 0)
    defer_leaf = bool(
        defer_leaf_hp and vamp_mask and leaf_hp_mask and (node.state.done & vamp_mask) != vamp_mask
    )
    events = tower.events
    step_reach_fn = analysis.step_reach
    free_item_mask = getattr(analysis, "_free_item_mask", 0)
    other_free_mask = getattr(analysis, "_other_free_mask", 0)
    battle_loss = getattr(tower, "battle_loss", None)
    zero_loss_fn = getattr(analysis, "zero_loss_mask", None) if battle_loss is not None else None
    resolve = tower.resolve
    pick_origin = analysis.pick_origin
    g_contacts = analysis.group_contact_mask
    step_into_mask = getattr(tower, "step_into_item_mask", 0) | getattr(tower, "step_into_trigger_mask", 0)
    has_hazards = bool(getattr(tower, "has_any_hazards", False) or getattr(tower, "cell_hazards", None))

    init_node = node
    last_stats = None
    zmask = 0
    oneway_skip = 0
    while True:
        s = node.state
        cur_snipe = getattr(s, "snipe_pos", ())
        if has_hazards:
            safe_vis, safe_rc = analysis.zero_hazard_reach(s.done, s.at, cur_snipe)
        else:
            safe_vis, safe_rc = vis, raw_contacts
        cur_skip = skip_mask
        if defer_leaf and (s.done & vamp_mask) != vamp_mask:
            cur_skip |= leaf_hp_mask
        if high_purge_mask and ward_gem_mask and (s.done & high_purge_mask) != high_purge_mask:
            cur_skip |= ward_gem_mask
        rem = (safe_rc & ~s.done) & ~(cur_skip | oneway_skip)
        if allowed_mask is not None:
            rem &= allowed_mask
        if not rem:
            if has_hazards and node is not init_node:
                vis, raw_contacts, blocked = analysis.init_reach(s.done, s.at, cur_snipe)
            return node, vis, raw_contacts, blocked

        taken = False
        sub = rem & free_item_mask
        while sub:
            ebit = sub & -sub
            sub ^= ebit
            index = ebit.bit_length() - 1
            if has_hazards and (step_into_mask & ebit) and tower.has_entry_check_block(events[index].at, s.done, cur_snipe):
                continue
            origin = pick_origin(safe_vis, index)
            if origin is None:
                continue
            successor = resolve(s, index, origin, walk_loss=0)
            if successor is not None and successor.hp >= s.hp:
                if has_hazards:
                    next_safe_vis = analysis.zero_hazard_reach(
                        successor.done, successor.at, getattr(successor, "snipe_pos", ())
                    )[0]
                else:
                    nv, nc, nb = step_reach_fn(
                        successor.done, successor.at, vis, raw_contacts, blocked, index
                    )
                    next_safe_vis = nv
                if safe_vis & ~next_safe_vis:
                    oneway_skip |= ebit
                    continue
                node = Node(successor, node, index)
                if not has_hazards:
                    vis, raw_contacts, blocked = nv, nc, nb
                oneway_skip = 0
                taken = True
                break
        if taken:
            continue

        rem_non_item = rem & ~free_item_mask
        if not rem_non_item:
            if has_hazards and node is not init_node:
                vis, raw_contacts, blocked = analysis.init_reach(s.done, s.at, cur_snipe)
            return node, vis, raw_contacts, blocked
        if zero_loss_fn is not None:
            cur_stats = (s.attack, s.defense, s.ward)
            if cur_stats != last_stats:
                last_stats = cur_stats
                zmask = zero_loss_fn(s.attack, s.defense, s.ward)
            sub = rem_non_item & (zmask | other_free_mask)
        else:
            sub = rem_non_item
        while sub:
            ebit = sub & -sub
            sub ^= ebit
            index = ebit.bit_length() - 1
            if zero_loss_fn is None:
                ev = events[index]
                if ev.kind in ("door", "goal", "toll") or ev.at == tower.boss_at:
                    continue
                if ev.kind == "monster" and battle_loss is not None:
                    loss = battle_loss(ev.value, s.attack, s.defense, s.ward)
                    if loss is None or loss > 0:
                        continue
            if has_hazards and (step_into_mask & ebit) and tower.has_entry_check_block(events[index].at, s.done, cur_snipe):
                continue
            origin = pick_origin(safe_vis, index)
            if origin is None:
                continue
            successor = resolve(s, index, origin, walk_loss=0)
            if successor is not None and successor.hp >= s.hp:
                if has_hazards:
                    next_safe_vis = analysis.zero_hazard_reach(
                        successor.done, successor.at, getattr(successor, "snipe_pos", ())
                    )[0]
                else:
                    nv, nc, nb = step_reach_fn(
                        successor.done, successor.at, vis, raw_contacts, blocked, index
                    )
                    next_safe_vis = nv
                if safe_vis & ~next_safe_vis:
                    oneway_skip |= ebit
                    continue
                node = Node(successor, node, index)
                if not has_hazards:
                    vis, raw_contacts, blocked = nv, nc, nb
                oneway_skip = 0
                taken = True
                break
        if not taken:
            if has_hazards and node is not init_node:
                vis, raw_contacts, blocked = analysis.init_reach(
                    node.state.done, node.state.at, getattr(node.state, "snipe_pos", ())
                )
            return node, vis, raw_contacts, blocked


def collect_free(
    tower, analysis, node, vis, raw_contacts, blocked, allowed_mask=None, *, defer_leaf_hp=False
):
    """Take reachable non-door, non-boss events without losing HP using incremental reach."""
    if getattr(tower, "uses_s2_spatial", False):
        return _collect_free_s2(
            tower, analysis, node, vis, raw_contacts, blocked, allowed_mask, defer_leaf_hp=defer_leaf_hp
        )
    skip_mask = getattr(analysis, "_collect_skip_mask", 0)
    vamp_mask = getattr(analysis, "vampire_mask", 0)
    leaf_hp_mask = getattr(analysis, "leaf_hp_mask", 0)
    defer_leaf = bool(
        defer_leaf_hp and vamp_mask and leaf_hp_mask and (node.state.done & vamp_mask) != vamp_mask
    )
    base_skip = (skip_mask | leaf_hp_mask) if defer_leaf else skip_mask
    rem0 = (raw_contacts & ~node.state.done) & ~base_skip
    if allowed_mask is not None:
        rem0 &= allowed_mask
    if not rem0:
        return node, vis, raw_contacts, blocked
    events = tower.events
    boss_at = tower.boss_at
    step_reach_fn = getattr(analysis, "_step_reach_inc", analysis.step_reach)
    free_item_mask = getattr(analysis, "_free_item_mask", 0)
    other_free_mask = getattr(analysis, "_other_free_mask", 0)
    battle_loss = getattr(tower, "battle_loss", None)
    zero_loss_fn = getattr(analysis, "zero_loss_mask", None) if battle_loss is not None else None
    resolve = tower.resolve
    pick_origin = analysis.pick_origin
    reset_mask = getattr(analysis, "item_mask", 0) | getattr(analysis, "prereq_sources", 0)
    is_symmetric = getattr(analysis, "is_symmetric", True)

    if zero_loss_fn is not None:
        last_stats = None
        zmask = 0
        oneway_skip = 0
        while True:
            s = node.state
            cur_skip = base_skip if (defer_leaf and (s.done & vamp_mask) != vamp_mask) else skip_mask
            rem = (raw_contacts & ~s.done) & ~(cur_skip | oneway_skip)
            if allowed_mask is not None:
                rem &= allowed_mask
            taken = False
            sub = rem & free_item_mask
            while sub:
                ebit = sub & -sub
                sub ^= ebit
                index = ebit.bit_length() - 1
                origin = pick_origin(vis, index)
                if origin is None:
                    continue
                successor = resolve(s, index, origin)
                if successor is not None and successor.hp >= s.hp:
                    nv, nc, nb = step_reach_fn(
                        successor.done, successor.at, vis, raw_contacts, blocked, index
                    )
                    if not is_symmetric and (vis & ~nv):
                        oneway_skip |= ebit
                        continue
                    node = Node(successor, node, index)
                    vis, raw_contacts, blocked = nv, nc, nb
                    oneway_skip = 0
                    taken = True
                    break
            if taken:
                continue
            cur_stats = (s.attack, s.defense, s.ward)
            if cur_stats != last_stats:
                last_stats = cur_stats
                zmask = zero_loss_fn(s.attack, s.defense, s.ward)
            sub = rem & (zmask | other_free_mask)
            while sub:
                ebit = sub & -sub
                sub ^= ebit
                index = ebit.bit_length() - 1
                origin = pick_origin(vis, index)
                if origin is None:
                    continue
                successor = resolve(s, index, origin)
                if successor is not None and successor.hp >= s.hp:
                    nv, nc, nb = step_reach_fn(
                        successor.done, successor.at, vis, raw_contacts, blocked, index
                    )
                    if not is_symmetric and (vis & ~nv):
                        oneway_skip |= ebit
                        continue
                    node = Node(successor, node, index)
                    vis, raw_contacts, blocked = nv, nc, nb
                    oneway_skip = 0
                    taken = True
                    break
            if not taken:
                return node, vis, raw_contacts, blocked

    nonzero_m = 0
    oneway_skip = 0
    while True:
        s = node.state
        rem = (raw_contacts & ~s.done) & ~(skip_mask | nonzero_m | oneway_skip)
        if allowed_mask is not None:
            rem &= allowed_mask
        taken = False
        for pass_items in (True, False):
            sub = (rem & free_item_mask) if pass_items else (rem & ~free_item_mask)
            while sub:
                ebit = sub & -sub
                sub ^= ebit
                index = ebit.bit_length() - 1
                if not pass_items:
                    event = events[index]
                    if event.kind in ("door", "goal", "toll") or event.at == boss_at:
                        continue
                    if event.kind == "monster" and battle_loss is not None:
                        loss = battle_loss(event.value, s.attack, s.defense, s.ward)
                        if loss is None or loss > 0:
                            nonzero_m |= ebit
                            continue
                origin = pick_origin(vis, index)
                if origin is None:
                    continue
                successor = resolve(s, index, origin)
                if successor is not None and successor.hp >= s.hp:
                    nv, nc, nb = step_reach_fn(
                        successor.done, successor.at, vis, raw_contacts, blocked, index
                    )
                    if not is_symmetric and (vis & ~nv):
                        oneway_skip |= ebit
                        continue
                    if (
                        successor.attack != s.attack
                        or successor.defense != s.defense
                        or successor.ward != s.ward
                        or (reset_mask and (ebit & reset_mask))
                    ):
                        nonzero_m = 0
                    oneway_skip = 0
                    node = Node(successor, node, index)
                    vis, raw_contacts, blocked = nv, nc, nb
                    taken = True
                    break
            if taken:
                break
        if not taken:
            return node, vis, raw_contacts, blocked


def _is_weakening_enemy_mutation(old_val, new_val):
    """Return True if enemy mutation strictly reduces stats/loss with non-worsening traits/rewards."""
    if len(old_val) >= 10 or len(new_val) >= 10:
        old_vamp = old_val[9] if len(old_val) > 9 else 0.0
        new_vamp = new_val[9] if len(new_val) > 9 else 0.0
        if new_vamp > old_vamp:
            return False
    old_first = int(old_val[4])
    new_first = int(new_val[4])
    old_magic = 1.0 if old_val[5] is True else (0.0 if not old_val[5] else float(old_val[5]))
    new_magic = 1.0 if new_val[5] is True else (0.0 if not new_val[5] else float(new_val[5]))
    old_hits = int(old_val[6]) if len(old_val) > 6 else 1
    new_hits = int(new_val[6]) if len(new_val) > 6 else 1
    old_gap = int(old_val[7]) if len(old_val) > 7 else 0
    new_gap = int(new_val[7]) if len(new_val) > 7 else 0
    old_gold = int(old_val[8]) if len(old_val) > 8 else 0
    new_gold = int(new_val[8]) if len(new_val) > 8 else 0
    if (
        new_val[0] > old_val[0]
        or new_val[1] > old_val[1]
        or new_val[2] > old_val[2]
        or new_val[3] < old_val[3]
        or new_gold < old_gold
        or new_first > old_first
        or new_magic > old_magic
        or new_hits > old_hits
        or new_gap > old_gap
    ):
        return False
    return new_val[0] < old_val[0] or new_val[1] < old_val[1] or new_val[2] < old_val[2]


class MonsterType:
    """Identical monster templates grouped for fast heuristic evaluation."""

    __slots__ = ("value", "mask", "final_loss", "mid_loss")

    def __init__(self, value, mask, final_loss, mid_loss):
        self.value = value
        self.mask = mask
        self.final_loss = final_loss
        self.mid_loss = mid_loss


class TowerAnalysis:
    """Exact structural, incremental-BFS, and numerical precomputation for PackedTower."""

    def __init__(self, tower, relaxed_keys=False):
        self.tower = tower
        self.relaxed_keys = relaxed_keys or bool(getattr(tower, "uses_fly_tools", False))
        self.is_full_clear = getattr(tower, "objective", "full_clear") == "full_clear"
        self.use_ward = getattr(tower, "use_ward", True)
        self.num_events = len(tower.events)
        self.num_keys = len(tower.initial.keys)
        self.boss_index = tower.event_at[tower.boss_at]
        self.boss_mask = 1 << self.boss_index
        self.all_events_mask = (1 << self.num_events) - 1

        self.monster_mask = 0
        self.gem_mask = 0
        self.hp_mask = 0
        self.key_mask = 0
        self.gold_mask = 0
        self.lp_mask = 0
        self.item_mask = 0
        self.door_mask = 0
        self.scale_mask = 0
        self.trade_mask = 0
        self.paid_trade_mask = 0
        self.free_trade_mask = 0
        goal_mask = 0
        self.doors_by_color = [0] * self.num_keys
        self.door_indices = []

        for i, e in enumerate(tower.events):
            bit = 1 << i
            if e.kind == "monster":
                self.monster_mask |= bit
            elif e.kind in ("stat", "equip"):
                self.gem_mask |= bit
            elif e.kind == "hp":
                self.hp_mask |= bit
            elif e.kind == "key":
                self.key_mask |= bit
            elif e.kind == "gold":
                self.gold_mask |= bit
            elif e.kind == "lp":
                self.lp_mask |= bit
            elif e.kind in ("item", "bomb", "wand", "tool"):
                self.item_mask |= bit
            elif e.kind == "scale":
                self.scale_mask |= bit
            elif e.kind == "trade":
                self.trade_mask |= bit
                if e.value[1] > 0 or any(q < 0 for _, q in (e.value[6] or ())):
                    self.paid_trade_mask |= bit
                else:
                    self.free_trade_mask |= bit
            elif e.kind == "goal":
                goal_mask |= bit
            elif e.kind == "door":
                self.door_mask |= bit
                self.doors_by_color[e.value] |= bit
                self.door_indices.append(i)

        self.req_monster_mask = self.monster_mask & ~self.boss_mask
        self.toll_mask = sum(1 << i for i, e in enumerate(tower.events) if e.kind == "toll")
        self.has_tolls = bool(self.toll_mask)
        self.mutated_monster_mask = 0
        self.mutation_trigger_mask = 0
        mut_targets_by_trig = {}
        for target_idx, muts in getattr(tower, "enemy_mutations", {}).items():
            self.mutated_monster_mask |= 1 << target_idx
            for trig_bit, new_val in muts:
                self.mutation_trigger_mask |= trig_bit
                mut_targets_by_trig.setdefault(trig_bit.bit_length() - 1, []).append((target_idx, new_val))
        self.weakening_mut_triggers = 0
        for trig_idx, target_list in mut_targets_by_trig.items():
            if tower.events[trig_idx].kind != "monster" and all(
                tower.events[ti].kind == "monster"
                and _is_weakening_enemy_mutation(tower.events[ti].value, nv)
                for ti, nv in target_list
            ):
                self.weakening_mut_triggers |= 1 << trig_idx
        self.prereq_sources = self.mutation_trigger_mask
        self.forbid_source_mask = 0
        for target_idx, cmuts in (getattr(tower, "conditional_enemy_mutations", None) or {}).items():
            self.mutated_monster_mask |= 1 << target_idx
            for req_m, forbid_m, _new_val in cmuts:
                self.prereq_sources |= int(req_m) | int(forbid_m)
                self.forbid_source_mask |= int(forbid_m)
        for _target_idx, forbid_m in (getattr(tower, "event_forbid_prereqs", None) or {}).items():
            self.prereq_sources |= int(forbid_m)
            self.forbid_source_mask |= int(forbid_m)
        for req_mask in getattr(tower, "event_prereqs", {}).values():
            self.prereq_sources |= req_mask
        for req_mask in getattr(tower, "cell_prereqs", {}).values():
            self.prereq_sources |= req_mask
        shop_unlock_mask = getattr(tower, "shop_unlock_mask", None) or {}
        self._shop_unlock_mask = shop_unlock_mask
        for req_mask in shop_unlock_mask.values():
            self.prereq_sources |= req_mask
        self.battle_choice_mask = getattr(tower, "battle_choice_mask", 0)
        self._collect_skip_mask = (
            self.door_mask
            | self.boss_mask
            | self.toll_mask
            | goal_mask
            | self.scale_mask
            | self.paid_trade_mask
            | self.battle_choice_mask
            | getattr(tower, "snipe_mask", 0)
            | (self.monster_mask if getattr(tower, "uses_hatred_state", False) else 0)
            | (self.mutation_trigger_mask & ~self.weakening_mut_triggers)
            | self.forbid_source_mask
        )
        self._free_item_mask = (
            self.gem_mask
            | self.hp_mask
            | self.key_mask
            | self.gold_mask
            | self.lp_mask
            | self.item_mask
            | self.free_trade_mask
        )
        self._other_free_mask = self.all_events_mask & ~(
            self.monster_mask | self._collect_skip_mask | self._free_item_mask
        )
        self.uses_s2_spatial = bool(getattr(tower, "uses_s2_spatial", False))
        self.has_self_destruct = any(
            e.kind == "monster"
            and len(e.value) > 9
            and bool(e.value[9])
            and len(e.value[9]) >= 9
            and bool(e.value[9][8])
            for e in tower.events
        )
        self.has_hp_punish = bool(
            self.uses_s2_spatial
            and (getattr(tower, "uses_pincer_state", False) or self.has_self_destruct)
        )
        if self.has_hp_punish:
            self._collect_skip_mask |= self.hp_mask
        self.dest_event_mask = sum(1 << idx for idx in getattr(tower, "event_dests", ()))
        high_purge_mask = 0
        ward_gem_mask = 0
        for idx, e in enumerate(tower.events):
            if (
                e.kind == "monster"
                and len(e.value) > 9
                and bool(e.value[9])
                and len(e.value[9]) >= 4
                and e.value[9][3] > 1.0
            ):
                high_purge_mask |= 1 << idx
            elif e.kind == "stat":
                pairs = (e.value,) if isinstance(e.value[0], int) else e.value
                if any(st == 5 and g > 0 for st, g in pairs) and not any(st in (2, 3) and g > 0 for st, g in pairs):
                    ward_gem_mask |= 1 << idx
        self.high_purge_mask = high_purge_mask
        self.ward_gem_mask = ward_gem_mask
        non_weak_non_monster_mut = (
            self.mutation_trigger_mask & ~self.monster_mask & ~self.weakening_mut_triggers
        )
        if self.uses_s2_spatial:
            hz_cells = set(getattr(tower, "cell_hazards", None) or ()) | set(getattr(tower, "pincer_cells", None) or ())
            for s_p in getattr(tower, "init_snipe_pos", ()):
                for nb_p, _ in tower.neighbors.get(s_p, ()):
                    hz_cells.add(nb_p)
            hz_item_mask = 0
            for idx, e in enumerate(tower.events):
                if e.at in hz_cells or any(nb in hz_cells for nb, _ in tower.neighbors.get(e.at, ())):
                    hz_item_mask |= 1 << idx
            if high_purge_mask:
                hz_item_mask &= ~ward_gem_mask
            self.work_mask = (
                self.monster_mask
                | self.door_mask
                | self.toll_mask
                | self.scale_mask
                | self.paid_trade_mask
                | non_weak_non_monster_mut
                | hz_item_mask
            ) & ~self.boss_mask
        else:
            self.work_mask = (
                self.monster_mask | self.door_mask | self.toll_mask | self.scale_mask | self.paid_trade_mask
                | non_weak_non_monster_mut
            ) & ~self.boss_mask
        self.total_work = self.work_mask.bit_count()

        self.event_group = [tower.parts.get(e.at, -1) for e in tower.events]
        self.group_contact_mask = tuple(
            sum(1 << idx for idx in contacts) for contacts in tower.contacts
        )

        adj_origins = [[] for _ in range(self.num_events)]
        for g, contacts in enumerate(tower.contacts):
            gbit = 1 << g
            for idx, pos in contacts.items():
                adj_origins[idx].append((gbit, pos))
        self.adj_origins = tuple(tuple(opts) for opts in adj_origins)

        self.shops = tuple(getattr(tower, "shops", ()))
        self.has_shops = bool(self.shops)
        self.has_xp_shops = any(sh.currency == "xp" for sh in self.shops)
        self.has_gold_shops = any(sh.currency == "gold" for sh in self.shops)
        self.has_lp_shops = any(sh.currency == "lp" for sh in self.shops)
        self.best_hp_per_xp = 0.0
        self.best_hp_per_lp = 0.0
        if self.has_shops:
            shop_adj = [[] for _ in range(len(self.shops))]
            group_shop = [0] * max(len(tower.contacts), len(tower.shop_contacts))
            for g, s_contacts in enumerate(tower.shop_contacts):
                gbit = 1 << g
                smask = 0
                for sidx, pos in s_contacts.items():
                    shop_adj[sidx].append((gbit, pos))
                    smask |= 1 << sidx
                group_shop[g] = smask
            for sidx, sh in enumerate(self.shops):
                rfloors = getattr(sh, "remote_floors", None)
                if sh.remote and rfloors is not None:
                    for g, group in enumerate(tower.groups):
                        match_cell = next((c for c in group if c[0] in rfloors), None)
                        if match_cell is not None:
                            shop_adj[sidx].append((1 << g, match_cell))
                            group_shop[g] |= 1 << sidx
            for sidx, u_mask in shop_unlock_mask.items():
                if 0 <= sidx < len(self.shops) and u_mask:
                    rem_u = u_mask
                    while rem_u:
                        lsb = rem_u & -rem_u
                        u_idx = lsb.bit_length() - 1
                        if 0 <= u_idx < len(self.adj_origins):
                            for gbit, _ in self.adj_origins[u_idx]:
                                group_shop[gbit.bit_length() - 1] |= 1 << sidx
                        rem_u ^= lsb
            self.shop_unlock_tuple = tuple(shop_unlock_mask.get(sidx, 0) for sidx in range(len(self.shops)))
            self.group_shop_mask = tuple(group_shop)
            self.shop_adj_origins = tuple(tuple(opts) for opts in shop_adj)
            all_groups = (1 << len(tower.groups)) - 1
            self.shop_vis_mask = tuple(
                all_groups
                if sh.remote and getattr(sh, "remote_floors", None) is None
                else sum(gbit for gbit, _ in opts)
                for sh, opts in zip(self.shops, self.shop_adj_origins)
            )
            all_shop_vis = 0
            for sm in self.shop_vis_mask:
                all_shop_vis |= sm
            self._all_shop_vis_mask = all_shop_vis
            buyable_keys = set()
            has_key_sell = False
            best_hp_g = 0.0
            for sh in self.shops:
                for opt in sh.options:
                    min_c = opt.cost if opt.cost is not None else sh.pricing[1]
                    if opt.keys:
                        for c_i, qty in opt.keys:
                            if qty > 0:
                                buyable_keys.add(c_i)
                            elif qty < 0:
                                has_key_sell = True
                    elif min_c > 0 and opt.hp > 0 and opt.attack == 0 and opt.defense == 0 and opt.ward == 0:
                        if sh.currency == "xp":
                            self.best_hp_per_xp = max(self.best_hp_per_xp, opt.hp / min_c)
                        elif sh.currency == "lp":
                            self.best_hp_per_lp = max(self.best_hp_per_lp, opt.hp / min_c)
                        else:
                            best_hp_g = max(best_hp_g, opt.hp / min_c)
            self.buyable_key_colors = frozenset(buyable_keys)
            self.has_key_sell_shops = has_key_sell
            self.best_hp_per_gold = best_hp_g
        else:
            self.shop_unlock_tuple = ()
            self.group_shop_mask = ()
            self.shop_adj_origins = ()
            self.shop_vis_mask = ()
            self._all_shop_vis_mask = 0
            self.buyable_key_colors = frozenset()
            self.has_key_sell_shops = False
            self.best_hp_per_gold = 0.0

        self.gate_grp = (
            tower.parts[tower.gate_at]
            if tower.gate_at is not None and tower.gate_at in tower.parts
            else -1
        )
        self.gate_group_bit = (1 << self.gate_grp) if self.gate_grp >= 0 else 0

        event_block_bits = [0] * self.num_events
        extra_blocked = []
        for gbit, req in tower.blocked:
            if req.bit_count() == 1:
                idx = req.bit_length() - 1
                event_block_bits[idx] |= gbit
            else:
                extra_blocked.append((gbit, req))
        self.event_block_bit = tuple(event_block_bits)
        self._block_all, self._block_tables = _chunk_or_tables(event_block_bits)
        self._extra_blocked = tuple(extra_blocked)

        self._edges = tuple(tower.edges)
        self._parts = tower.parts
        self._g_contacts = self.group_contact_mask

        # Check grid/portal reversibility and simple gate structure for incremental flood-fill
        has_complex_blocked = bool(
            (
                extra_blocked and (
                    len(extra_blocked) > 1
                    or extra_blocked[0][0] != self.gate_group_bit
                    or extra_blocked[0][1] != tower.sentries
                )
            )
            or any(not g for g in tower.groups)
        )
        all_paired = all(
            tower.portals.get(dst) == src for src, dst in tower.portals.items()
        )
        grid_sym = all(
            any(back == u for back, _ in tower.neighbors[v])
            for u, nbrs in tower.neighbors.items()
            for v, _ in nbrs
        )
        sym = (
            all_paired
            and grid_sym
            and not has_complex_blocked
            and not bool(
                getattr(tower, "cell_hazards", None)
                or getattr(tower, "event_dests", None)
                or getattr(tower, "blocked_moves", None)
            )
        )
        asym_src_mask = 0
        asym_reqs = []
        if not sym and not has_complex_blocked:
            start_grp = tower.parts.get(tower.initial.at)
            if start_grp is not None:
                edges = self._edges
                reach = 1 << start_grp
                fr = reach
                while fr:
                    b = fr & -fr
                    fr ^= b
                    g = b.bit_length() - 1
                    add = edges[g] & ~reach
                    reach |= add
                    fr |= add
                ever_blocked = 0
                for gbit, _ in tower.blocked:
                    ever_blocked |= gbit
                rem_u = reach
                while rem_u:
                    ubit = rem_u & -rem_u
                    rem_u ^= ubit
                    u = ubit.bit_length() - 1
                    u_req = 0
                    rem_v = edges[u]
                    while rem_v:
                        vbit = rem_v & -rem_v
                        rem_v ^= vbit
                        v = vbit.bit_length() - 1
                        if v == start_grp or (edges[v] & ubit):
                            continue
                        vis_b = vbit
                        q_b = vbit
                        found_ret = False
                        while q_b:
                            gb = q_b & -q_b
                            q_b ^= gb
                            gg = gb.bit_length() - 1
                            nxt_b = edges[gg]
                            if nxt_b & ubit:
                                found_ret = True
                                break
                            add_b = nxt_b & ~(ever_blocked | vis_b)
                            vis_b |= add_b
                            q_b |= add_b
                        if not found_ret:
                            parent = {v: -1}
                            queue = [v]
                            q_head = 0
                            found_full = False
                            while q_head < len(queue):
                                curr = queue[q_head]
                                q_head += 1
                                nxt_f = edges[curr]
                                if nxt_f & ubit:
                                    found_full = True
                                    path_req = 0
                                    p = curr
                                    while p != -1:
                                        pbit = 1 << p
                                        if ever_blocked & pbit:
                                            path_req |= pbit
                                        p = parent[p]
                                    if u_req != -1:
                                        u_req |= path_req
                                    break
                                while nxt_f:
                                    wbit = nxt_f & -nxt_f
                                    nxt_f ^= wbit
                                    w = wbit.bit_length() - 1
                                    if w not in parent:
                                        parent[w] = curr
                                        queue.append(w)
                            if not found_full:
                                u_req = -1
                                break
                    if u_req != 0:
                        asym_src_mask |= ubit
                        asym_reqs.append((ubit, u_req))
                if (
                    asym_src_mask == 0
                    and not self.dest_event_mask
                    and not getattr(tower, "blocked_moves", None)
                ):
                    sym = True
        self.is_symmetric = sym
        self._asym_src_mask = -1 if has_complex_blocked else asym_src_mask
        self._asym_reqs = () if has_complex_blocked else tuple(asym_reqs)
        perm_src_mask = 0
        if not has_complex_blocked:
            for ubit, u_req in asym_reqs:
                if u_req == -1:
                    perm_src_mask |= ubit
        self._perm_src_mask = perm_src_mask
        self._perm_src_count = perm_src_mask.bit_count()
        self._reach_by_blocked = lru_cache(maxsize=65536)(self._fill_from_blocked)
        self._zhr_cache = {}
        self._init_reach_cache = {}
        self._unlocked_pot_cache = {}
        self._pot_tier_cache = {}
        self._md_mask = self.door_mask
        self._dm_mask = self.door_mask | self.monster_mask
        if self.uses_s2_spatial:
            door_bvals = [
                (1 << self.event_group[i])
                if (self.door_mask & (1 << i)) and self.event_group[i] >= 0
                else 0
                for i in range(len(tower.events))
            ]
            self._door_block_all, self._door_block_tables = _chunk_or_tables(door_bvals)
            dm_bvals = [
                (1 << self.event_group[i])
                if (self._dm_mask & (1 << i)) and self.event_group[i] >= 0
                else 0
                for i in range(len(tower.events))
            ]
            self._dm_block_all, self._dm_block_tables = _chunk_or_tables(dm_bvals)
            num_grps_all = len(self._edges)
            rev_edges = [0] * num_grps_all
            for ug, em in enumerate(self._edges):
                ub = 1 << ug
                rem_e = em
                while rem_e:
                    vb = rem_e & -rem_e
                    rem_e ^= vb
                    rev_edges[vb.bit_length() - 1] |= ub
            self._rev_edges = tuple(rev_edges)
            grp_hp_ev = [0] * num_grps_all
            for pi_h, ev_h in enumerate(tower.events):
                if ev_h.kind != "hp":
                    continue
                pbit_h = 1 << pi_h
                gh = self.event_group[pi_h]
                if gh >= 0:
                    grp_hp_ev[gh] |= pbit_h
                else:
                    for og_h, _ in self.adj_origins[pi_h]:
                        rem_og = og_h
                        while rem_og:
                            ob = rem_og & -rem_og
                            rem_og ^= ob
                            grp_hp_ev[ob.bit_length() - 1] |= pbit_h
            self._group_hp_event_mask = tuple(grp_hp_ev)
            pincer_checks = []
            for p_cell, p_pairs in (getattr(tower, "pincer_cells", None) or {}).items():
                pg = self._parts.get(p_cell, -1)
                if pg >= 0 and p_pairs:
                    pincer_checks.append(
                        (1 << pg, tuple((1 << i1) | (1 << i2) for i1, i2 in p_pairs))
                    )
            self._pincer_group_checks = tuple(pincer_checks)
            self._s2_graph_kernel = make_s2_graph_kernel(
                self._edges, self._g_contacts, len(tower.events)
            )
        else:
            self._door_block_all, self._door_block_tables = 0, ()
            self._dm_block_all, self._dm_block_tables = 0, ()
            self._rev_edges = ()
            self._group_hp_event_mask = ()
            self._pincer_group_checks = ()
            self._s2_graph_kernel = None
        if not sym:
            # Directed steps share full fill cached by (done_mask, start_group).
            self._cached_directed_reach = lru_cache(maxsize=16384)(self.init_reach)
        if not sym and self.uses_s2_spatial:
            ever_rc = [self._fill_from_blocked(0, g)[1] for g in range(len(self._edges))]
            ev_dests = getattr(tower, "event_dests", None) or {}
            if ev_dests:
                dest_pairs = [
                    (1 << idx, self._parts[dst_pos])
                    for idx, dst_pos in ev_dests.items()
                    if dst_pos in self._parts
                ]
                changed = True
                while changed:
                    changed = False
                    for g in range(len(ever_rc)):
                        rc_g = ever_rc[g]
                        for ebit_d, dst_g in dest_pairs:
                            if rc_g & ebit_d:
                                merged = rc_g | ever_rc[dst_g]
                                if merged != rc_g:
                                    rc_g = merged
                                    ever_rc[g] = merged
                                    changed = True
            self.group_ever_contacts = tuple(ever_rc)
        else:
            self.group_ever_contacts = None

        self.neighborhood = lru_cache(maxsize=131072)(self._compute_neighborhood)
        self.reachable_hp_mask = lru_cache(maxsize=64)(self._compute_reachable_hp_mask)

        self.final_stats = self._compute_final_stats()
        self.heur_final_stats = self._compute_heur_final_stats()
        self.monster_types = self._build_monster_types()
        self._monster_value_masks = tuple((mt.value, mt.mask) for mt in self.monster_types)
        self._zero_loss_cache = {}
        self.mandatory_monsters = self._compute_mandatory_monsters()
        self.goal_guard_mask = self._compute_goal_guard_mask()
        self.has_nonmonotone_traits = (
            any(e.kind == "monster" and len(e.value) > 9 and e.value[9] for e in tower.events)
            or bool(getattr(tower, "enemy_mutations", None))
            or bool(getattr(tower, "conditional_enemy_mutations", None))
            or bool(getattr(tower, "event_forbid_prereqs", None))
            or bool(self.scale_mask)
            or self.uses_s2_spatial
        )
        vampire_mask = 0
        for idx, e in enumerate(tower.events):
            if (
                e.kind == "monster"
                and len(e.value) > 9
                and bool(e.value[9])
                and (
                    (len(e.value[9]) >= 6 and bool(e.value[9][5]))
                    or (len(e.value[9]) >= 9 and bool(e.value[9][8]))
                )
            ):
                vampire_mask |= 1 << idx
        self.vampire_mask = vampire_mask
        leaf_hp_mask = 0
        if vampire_mask:
            edges = self._edges
            num_groups = len(edges)
            rev_edges = [0] * num_groups
            for u, em in enumerate(edges):
                rem_e = em
                ub = 1 << u
                while rem_e:
                    vb = rem_e & -rem_e
                    rem_e ^= vb
                    rev_edges[vb.bit_length() - 1] |= ub
            non_leaf_ev = self.prereq_sources | self.boss_mask | tower.sentries
            g_contacts = self.group_contact_mask
            adj_origins = self.adj_origins
            shop_adj_origins = self.shop_adj_origins
            removed_g = 0
            hp_cands = [
                (idx, 1 << idx, self.event_group[idx])
                for idx, e in enumerate(tower.events)
                if e.kind == "hp"
                and e.value > 0
                and not ((1 << idx) & non_leaf_ev)
                and self.event_group[idx] >= 0
                and self.event_group[idx] != self.gate_grp
            ]
            changed = True
            while changed:
                changed = False
                for idx, ebit, g in hp_cands:
                    if leaf_hp_mask & ebit:
                        continue
                    if edges[g] != rev_edges[g]:
                        continue
                    gbit = 1 << g
                    blocked_g = removed_g | gbit
                    nbr_mask = edges[g] & ~blocked_g
                    if not nbr_mask:
                        continue
                    if nbr_mask.bit_count() >= 2:
                        check_nbs = nbr_mask if self.has_hp_punish else (nbr_mask & -nbr_mask)
                        disconnected = False
                        rem_nbs = check_nbs
                        while rem_nbs:
                            first_nb = rem_nbs & -rem_nbs
                            rem_nbs ^= first_nb
                            vis_wo = 0
                            frontier = first_nb
                            while frontier:
                                b = frontier & -frontier
                                frontier ^= b
                                vis_wo |= b
                                frontier |= edges[b.bit_length() - 1] & ~(blocked_g | vis_wo)
                            if (nbr_mask & ~vis_wo) != 0:
                                disconnected = True
                                break
                        if disconnected:
                            continue
                    blocks_event = False
                    closed_non_leaf = (self._block_all & ~removed_g) | gbit if self.has_hp_punish else 0
                    gc_rem = g_contacts[g]
                    while gc_rem:
                        cb = gc_rem & -gc_rem
                        gc_rem ^= cb
                        ci = cb.bit_length() - 1
                        if ci == idx or (leaf_hp_mask & (1 << ci)):
                            continue
                        if adj_origins[ci] and all((og & blocked_g) != 0 for og, _ in adj_origins[ci]):
                            blocks_event = True
                            break
                        if self.has_hp_punish and adj_origins[ci]:
                            ci_og_mask = 0
                            for og, _ in adj_origins[ci]:
                                if not (og & blocked_g):
                                    ci_og_mask |= og
                            rem_nb2 = nbr_mask
                            while rem_nb2:
                                nb_b = rem_nb2 & -rem_nb2
                                rem_nb2 ^= nb_b
                                v_cl = 0
                                fr_cl = nb_b & ~closed_non_leaf
                                while fr_cl:
                                    b2 = fr_cl & -fr_cl
                                    fr_cl ^= b2
                                    v_cl |= b2
                                    fr_cl |= edges[b2.bit_length() - 1] & ~(closed_non_leaf | v_cl)
                                if not (v_cl & ci_og_mask):
                                    blocks_event = True
                                    break
                            if blocks_event:
                                break
                    if blocks_event:
                        continue
                    blocks_shop = False
                    for si, sh in enumerate(self.shops):
                        if (
                            not sh.remote
                            and shop_adj_origins[si]
                            and all((og & blocked_g) != 0 for og, _ in shop_adj_origins[si])
                        ):
                            blocks_shop = True
                            break
                    if blocks_shop:
                        continue
                    leaf_hp_mask |= ebit
                    removed_g |= gbit
                    changed = True
        self.leaf_hp_mask = leaf_hp_mask
        self.bank_hp_mask = self.hp_mask if self.has_hp_punish else leaf_hp_mask
        self.hp_punish_mask = (
            (self.vampire_mask | getattr(tower, "pincer_source_mask", 0))
            if self.has_hp_punish
            else self.vampire_mask
        )

        leaf_ward_mask = 0
        if self.high_purge_mask and self.ward_gem_mask:
            edges = self._edges
            num_groups = len(edges)
            rev_edges = [0] * num_groups
            for u, em in enumerate(edges):
                rem_e = em
                ub = 1 << u
                while rem_e:
                    vb = rem_e & -rem_e
                    rem_e ^= vb
                    rev_edges[vb.bit_length() - 1] |= ub
            non_leaf_ev = self.prereq_sources | self.boss_mask | tower.sentries
            g_contacts = self.group_contact_mask
            adj_origins = self.adj_origins
            shop_adj_origins = self.shop_adj_origins
            removed_w_g = 0
            changed = True
            while changed:
                changed = False
                for idx, e in enumerate(tower.events):
                    ebit = 1 << idx
                    if not (self.ward_gem_mask & ebit) or (leaf_ward_mask & ebit) or (ebit & non_leaf_ev):
                        continue
                    g = self.event_group[idx]
                    if g < 0 or g == self.gate_grp or edges[g] != rev_edges[g]:
                        continue
                    gbit = 1 << g
                    blocked_g = removed_w_g | gbit
                    nbr_mask = edges[g] & ~blocked_g
                    if nbr_mask.bit_count() != 1:
                        continue
                    blocks_event = False
                    gc_rem = g_contacts[g]
                    while gc_rem:
                        cb = gc_rem & -gc_rem
                        gc_rem ^= cb
                        ci = cb.bit_length() - 1
                        if ci == idx or (leaf_ward_mask & (1 << ci)):
                            continue
                        if adj_origins[ci] and all((og & blocked_g) != 0 for og, _ in adj_origins[ci]):
                            blocks_event = True
                            break
                    if blocks_event:
                        continue
                    blocks_shop = False
                    for si, sh in enumerate(self.shops):
                        if (
                            not sh.remote
                            and shop_adj_origins[si]
                            and all((og & blocked_g) != 0 for og, _ in shop_adj_origins[si])
                        ):
                            blocks_shop = True
                            break
                    if blocks_shop:
                        continue
                    leaf_ward_mask |= ebit
                    removed_w_g |= gbit
                    changed = True
            if (self.boss_mask & self.high_purge_mask) and not self.has_shops:
                door_pos = {e.at for e in tower.events if e.kind == "door"}
                hz_pos = set(getattr(tower, "cell_hazards", None) or ())
                barrier_pos = door_pos | hz_pos
                ev_dests = getattr(tower, "event_dests", None) or {}
                ward_indices = [
                    i for i in range(len(tower.events))
                    if (self.ward_gem_mask & (1 << i)) and not (non_leaf_ev & (1 << i))
                ]

                def _reach_free_evs(skip_pos):
                    if tower.initial.at in skip_pos:
                        return 0
                    q = deque([tower.initial.at])
                    vis_p = {tower.initial.at}
                    emask = 0
                    while q:
                        u = q.popleft()
                        ei = tower.event_at.get(u)
                        if ei is not None:
                            emask |= 1 << ei
                            if ei in ev_dests:
                                d_land = tower.portals.get(ev_dests[ei], ev_dests[ei])
                                if d_land not in vis_p and d_land not in barrier_pos and d_land not in skip_pos:
                                    vis_p.add(d_land)
                                    q.append(d_land)
                        for tgt, _ in tower.neighbors.get(u, ()):
                            land = tower.portals.get(tgt, tgt)
                            if (
                                land in vis_p
                                or land in barrier_pos
                                or land in skip_pos
                                or (land not in tower.cells and land not in tower.event_at)
                            ):
                                continue
                            vis_p.add(land)
                            q.append(land)
                    return emask & ~self.ward_gem_mask

                base_free_evs = _reach_free_evs(set())
                for wi in ward_indices:
                    ebit = 1 << wi
                    if leaf_ward_mask & ebit:
                        continue
                    if _reach_free_evs({tower.events[wi].at}) == base_free_evs:
                        leaf_ward_mask |= ebit
        self.leaf_ward_mask = leaf_ward_mask
        self._build_lookup_tables()
        self._build_rank_caps()
        self._analyze_cuts()
        if self.has_hp_punish:
            self.hp_punish_mask |= self.self_destruct_mask
        self.defer_sentries_until_scales = False
        if self.uses_s2_spatial and self.scale_mask and tower.sentries:
            open_wo_sen = self.all_events_mask & ~(tower.sentries | self.boss_mask)
            _, rc_wo_sen, _ = self.init_reach(open_wo_sen, tower.initial.at)
            if (rc_wo_sen & self.scale_mask) == self.scale_mask:
                self.defer_sentries_until_scales = True
        self.defer_vampire_mask = (self.vampire_mask & self.mandatory_monsters) or self.vampire_mask
        self._compute_dead_end_opt_pockets()

    def _compute_dead_end_opt_pockets(self):
        """Identify pure optional dead-end monster pockets and conservative NPV shop rates (S1)."""
        n = self.num_events
        tower = self.tower
        # First pass: derive conservative HP-per-stat parity across shops that offer both HP and stats
        # (used to credit combo HP+ATK/DEF shop options without undervaluing their stat component).
        max_hp_per_stat = 0.0
        for sh in self.shops:
            if sh.pricing[0] == "linear" and len(sh.pricing) >= 3 and sh.pricing[2] < 0:
                continue
            sh_hp_rate = 0.0
            sh_stat_rate = 0.0
            for opt in sh.options:
                if opt.keys:
                    continue
                min_c = opt.cost if opt.cost is not None else (sh.pricing[1] if len(sh.pricing) >= 2 else 0)
                if min_c <= 0:
                    continue
                st_sum = max(0, opt.attack) + max(0, opt.defense) + max(0, opt.ward)
                if opt.hp > 0 and st_sum == 0:
                    sh_hp_rate = max(sh_hp_rate, opt.hp / min_c)
                elif st_sum > 0 and opt.hp == 0:
                    sh_stat_rate = max(sh_stat_rate, st_sum / min_c)
            if sh_hp_rate > 0.0 and sh_stat_rate > 0.0:
                max_hp_per_stat = max(max_hp_per_stat, sh_hp_rate / sh_stat_rate)

        has_gold_sink = self.has_gold_shops or self.has_tolls or bool(self.paid_trade_mask)
        if not has_gold_sink:
            npv_g = 0.0
        elif self.has_tolls or bool(self.paid_trade_mask):
            npv_g = -1.0
        else:
            max_g = 0.0
            unbounded_g = False
            for sh in self.shops:
                if sh.currency != "gold":
                    continue
                if sh.pricing[0] == "linear" and len(sh.pricing) >= 3 and sh.pricing[2] < 0:
                    unbounded_g = True
                    break
                for opt in sh.options:
                    min_c = opt.cost if opt.cost is not None else (sh.pricing[1] if len(sh.pricing) >= 2 else 0)
                    if min_c <= 0:
                        unbounded_g = True
                        break
                    if opt.hp > 0 and not opt.keys:
                        st_sum = max(0, opt.attack) + max(0, opt.defense) + max(0, opt.ward)
                        if st_sum > 0 and max_hp_per_stat <= 0.0:
                            unbounded_g = True
                            break
                        rate = (opt.hp + st_sum * max_hp_per_stat) / min_c
                        if rate > max_g:
                            max_g = rate
                if unbounded_g:
                    break
            npv_g = -1.0 if (unbounded_g or max_g <= 0.0) else max_g

        if not self.has_xp_shops:
            npv_x = 0.0
        else:
            max_x = 0.0
            unbounded_x = False
            for sh in self.shops:
                if sh.currency != "xp":
                    continue
                if sh.pricing[0] == "linear" and len(sh.pricing) >= 3 and sh.pricing[2] < 0:
                    unbounded_x = True
                    break
                for opt in sh.options:
                    min_c = opt.cost if opt.cost is not None else (sh.pricing[1] if len(sh.pricing) >= 2 else 0)
                    if min_c <= 0:
                        unbounded_x = True
                        break
                    if opt.hp > 0 and not opt.keys:
                        st_sum = max(0, opt.attack) + max(0, opt.defense) + max(0, opt.ward)
                        if st_sum > 0 and max_hp_per_stat <= 0.0:
                            unbounded_x = True
                            break
                        rate = (opt.hp + st_sum * max_hp_per_stat) / min_c
                        if rate > max_x:
                            max_x = rate
                if unbounded_x:
                    break
            npv_x = -1.0 if (unbounded_x or max_x <= 0.0) else max_x

        self.npv_hp_per_gold = float(npv_g)
        self.npv_hp_per_xp = float(npv_x)
        _best_hp_stat_ratio = 0.0
        for sh in self.shops:
            _sh_max_hp = 0
            _sh_min_stat = 1 << 60
            for opt in sh.options:
                if getattr(opt, "keys", ()):
                    continue
                if opt.hp > 0 and opt.attack == 0 and opt.defense == 0 and opt.ward == 0:
                    if opt.hp > _sh_max_hp:
                        _sh_max_hp = opt.hp
                _st_sum = opt.attack + opt.defense + opt.ward
                if _st_sum > 0 and _st_sum < _sh_min_stat:
                    _sh_min_stat = _st_sum
            if _sh_max_hp > 0 and _sh_min_stat < (1 << 60):
                _r = float(_sh_max_hp) / float(_sh_min_stat)
                if _r > _best_hp_stat_ratio:
                    _best_hp_stat_ratio = _r
        self.npv_hp_per_stat = float(_best_hp_stat_ratio)
        pocket_hp = [0] * n
        pocket_gold = [0] * n
        pocket_xp = [0] * n
        dead_mask = 0

        if (
            not self.uses_s2_spatial
            and not self.is_full_clear
            and self.is_symmetric
            and not getattr(tower, "growth", ())
            and not getattr(tower, "enemy_mutations", None)
            and not getattr(tower, "conditional_enemy_mutations", None)
            and not getattr(tower, "event_forbid_prereqs", None)
        ):
            start_grp = self._parts.get(tower.initial.at, -1)
            edges = self._edges
            n_grp = len(edges)
            if start_grp >= 0 and n_grp > 0:
                imp_g_mask = 1 << start_grp
                for sm in self.shop_vis_mask:
                    imp_g_mask |= sm
                if self.gate_grp >= 0:
                    imp_g_mask |= 1 << self.gate_grp

                structural_ev = (
                    self.gem_mask
                    | self.key_mask
                    | self.door_mask
                    | self.mandatory_monsters
                    | self.prereq_sources
                    | self.scale_mask
                    | self.toll_mask
                    | self.paid_trade_mask
                    | self.goal_guard_mask
                    | self.boss_mask
                    | self.mutated_monster_mask
                    | tower.sentries
                    | self.vampire_mask
                )
                events = tower.events
                grp_evs = [[] for _ in range(n_grp)]
                for i, ev in enumerate(events):
                    if ev.kind in ("goal", "tool", "equip", "stat"):
                        structural_ev |= 1 << i
                    eg = self.event_group[i]
                    if 0 <= eg < n_grp:
                        grp_evs[eg].append(i)

                opt_m = self.monster_mask & ~structural_ev
                rem_m = opt_m
                while rem_m:
                    mb = rem_m & -rem_m
                    rem_m ^= mb
                    m = mb.bit_length() - 1
                    g = self.event_group[m]
                    if g < 0 or (imp_g_mask & (1 << g)):
                        continue
                    gbit = 1 << g
                    nbrs = edges[g] & ~gbit
                    if nbrs.bit_count() <= 1:
                        pocket_g = 0
                    else:
                        vis = 1 << start_grp
                        fr = vis
                        while fr:
                            b = fr & -fr
                            fr ^= b
                            nxt = edges[b.bit_length() - 1] & ~(vis | gbit)
                            if nxt:
                                vis |= nxt
                                fr |= nxt
                        unreach = nbrs & ~vis
                        if not unreach:
                            continue
                        pocket_g = unreach
                        fr2 = unreach
                        while fr2:
                            b = fr2 & -fr2
                            fr2 ^= b
                            nxt = edges[b.bit_length() - 1] & ~(vis | gbit | pocket_g)
                            if nxt:
                                pocket_g |= nxt
                                fr2 |= nxt
                    if pocket_g & imp_g_mask:
                        continue
                    ok = True
                    p_hp = 0
                    mv = events[m].value
                    p_g = mv[8] if len(mv) > 8 and mv[8] > 0 else 0
                    p_x = mv[3] if mv[3] > 0 else 0
                    rem_pg = pocket_g
                    while rem_pg:
                        gb = rem_pg & -rem_pg
                        rem_pg ^= gb
                        for ei in grp_evs[gb.bit_length() - 1]:
                            if structural_ev & (1 << ei):
                                ok = False
                                break
                            ev = events[ei]
                            ek = ev.kind
                            if ek == "hp":
                                if ev.value > 0:
                                    p_hp += ev.value
                            elif ek == "gold":
                                if ev.value > 0:
                                    p_g += ev.value
                            elif ek == "xp":
                                if ev.value > 0:
                                    p_x += ev.value
                            elif ek == "monster":
                                ev_v = ev.value
                                if len(ev_v) > 8 and ev_v[8] > 0:
                                    p_g += ev_v[8]
                                if ev_v[3] > 0:
                                    p_x += ev_v[3]
                            else:
                                ok = False
                                break
                        if not ok:
                            break
                    if ok:
                        dead_mask |= mb
                        pocket_hp[m] = p_hp
                        pocket_gold[m] = p_g
                        pocket_xp[m] = p_x

        self.dead_end_opt_mask = dead_mask
        self.s1_bucket_mask = (
            (self.work_mask & ~self.dead_end_opt_mask)
            if (not self.uses_s2_spatial and not self.is_full_clear and self.dead_end_opt_mask)
            else self.work_mask
        )
        self.dead_end_pocket_hp = tuple(pocket_hp)
        self.dead_end_pocket_gold = tuple(pocket_gold)
        self.dead_end_pocket_xp = tuple(pocket_xp)

    def zero_loss_mask(self, attack, defense, ward):
        """Cached bitmask of all non-boss monsters taking 0 HP loss at given stats."""
        eff_ward = ward if self.use_ward else 0
        key = (attack, defense, eff_ward)
        cached = self._zero_loss_cache.get(key)
        if cached is not None:
            return cached
        battle_loss = self.tower.battle_loss
        zmask = 0
        mut_mask = self.mutated_monster_mask
        for val, mask in self._monster_value_masks:
            if len(val) > 9 and val[9] and (
                (len(val[9]) >= 6 and val[9][5])
                or (len(val[9]) >= 8 and val[9][7])
                or (len(val[9]) >= 9 and val[9][8])
            ):
                continue
            rem_mask = mask & ~mut_mask
            if rem_mask and battle_loss(val, attack, defense, eff_ward) == 0:
                zmask |= rem_mask
        if len(self._zero_loss_cache) >= 32768:
            self._zero_loss_cache.clear()
        self._zero_loss_cache[key] = zmask
        return zmask

    def _fill_from_blocked(self, blocked, start_grp):
        kern = self._s2_graph_kernel
        if kern is not None:
            return kern.fill(blocked, start_grp)
        edges = self._edges
        g_contacts = self._g_contacts
        visited = 0
        frontier = 1 << start_grp
        raw_contacts = 0
        while frontier:
            bit = frontier & -frontier
            frontier ^= bit
            visited |= bit
            grp = bit.bit_length() - 1
            frontier |= edges[grp] & ~(blocked | visited)
            raw_contacts |= g_contacts[grp]
        return visited, raw_contacts

    def init_reach(self, done, start, snipe_pos=()):
        """Full bitmask flood-fill returning (visited_groups, raw_contacts, blocked)."""
        start_grp = self._parts[start]
        if self.uses_s2_spatial:
            uses_sn = bool(getattr(self.tower, "uses_snipe_state", False))
            if uses_sn:
                if not snipe_pos:
                    snipe_pos = getattr(self.tower, "init_snipe_pos", ())
                snipe_pos = normalize_snipe_pos(
                    done, snipe_pos, self.tower.snipe_indices, self.tower.snipe_mask
                )
            irc = self._init_reach_cache
            ikey = (done, start_grp, snipe_pos) if uses_sn else (done, start_grp)
            cached = irc.get(ikey)
            if cached is not None:
                return cached
            eff_done = done | self.tower._forbid_vanished_mask(done) if getattr(self.tower, "event_forbid_prereqs", None) else done
            if uses_sn and snipe_pos:
                blocked = _remaining_or(self.tower._ns_block_all, self.tower._ns_block_tables, eff_done)
                for gbit, req in self.tower._ns_extra_blocked:
                    if (done & req) != req:
                        blocked |= gbit
                for slot, s_p in enumerate(snipe_pos):
                    if s_p is not None and not (done & (1 << self.tower.snipe_indices[slot])):
                        blocked |= 1 << self._parts[s_p]
                if getattr(self.tower, "uses_temp_cell_locks", False):
                    blocked |= self.tower._temp_locked_group_mask(done)
                if getattr(self.tower, "uses_any_blocked", False):
                    blocked |= self.tower._any_blocked_group_mask(done)
                visited, base_rc = self._reach_by_blocked(blocked, start_grp)
                raw_contacts = base_rc & ~self.tower.snipe_mask
                if visited & self.tower.snipe_floor_group_mask:
                    for slot, s_p in enumerate(snipe_pos):
                        s_idx = self.tower.snipe_indices[slot]
                        if s_p is None or (done & (1 << s_idx)):
                            continue
                        sfn, sx, sy = s_p
                        for dx, dy in ((0, -1), (1, 0), (0, 1), (-1, 0)):
                            orig = (sfn, sx + dx, sy + dy)
                            if (
                                orig in self._parts
                                and (orig, s_p) not in self.tower.blocked_moves
                                and (visited & (1 << self._parts[orig]))
                            ):
                                raw_contacts |= 1 << s_idx
                                break
            else:
                blocked = _remaining_or(self._block_all, self._block_tables, eff_done)
                for gbit, req in self._extra_blocked:
                    if (done & req) != req:
                        blocked |= gbit
                if getattr(self.tower, "uses_temp_cell_locks", False):
                    blocked |= self.tower._temp_locked_group_mask(done)
                if getattr(self.tower, "uses_any_blocked", False):
                    blocked |= self.tower._any_blocked_group_mask(done)
                visited, raw_contacts = self._reach_by_blocked(blocked, start_grp)
            res = (visited, raw_contacts, blocked)
            if len(irc) >= 32768:
                irc.clear()
            irc[ikey] = res
            return res
        eff_done = done | self.tower._forbid_vanished_mask(done) if getattr(self.tower, "event_forbid_prereqs", None) else done
        blocked = _remaining_or(self._block_all, self._block_tables, eff_done)
        for gbit, req in self._extra_blocked:
            if (done & req) != req:
                blocked |= gbit
        if getattr(self.tower, "uses_temp_cell_locks", False):
            blocked |= self.tower._temp_locked_group_mask(done)
        if getattr(self.tower, "uses_any_blocked", False):
            blocked |= self.tower._any_blocked_group_mask(done)
        visited, raw_contacts = self._reach_by_blocked(blocked, start_grp)
        return visited, raw_contacts, blocked

    def zero_hazard_reach(self, done, start, snipe_pos=()):
        """Fast cached (safe_visited_groups, safe_raw_contacts) avoiding active hazard/pincer/snipe cells."""
        if not (getattr(self.tower, "has_any_hazards", False) or getattr(self.tower, "cell_hazards", None)):
            vis, rc, _ = self.init_reach(done, start, snipe_pos)
            return vis, rc
        start_grp = self._parts[start]
        uses_sn = bool(getattr(self.tower, "uses_snipe_state", False))
        if uses_sn:
            init_sp = self.tower.init_snipe_pos
            if not snipe_pos:
                snipe_pos = init_sp
            snipe_pos = normalize_snipe_pos(
                done, snipe_pos, self.tower.snipe_indices, self.tower.snipe_mask
            )
            zkey = (done, start_grp, snipe_pos)
        else:
            zkey = (done, start_grp)
        zcache = self._zhr_cache
        cached = zcache.get(zkey)
        if cached is not None:
            return cached
        eff_done = done | self.tower._forbid_vanished_mask(done) if getattr(self.tower, "event_forbid_prereqs", None) else done
        if uses_sn and snipe_pos:
            blocked = _remaining_or(self.tower._ns_block_all, self.tower._ns_block_tables, eff_done)
            for gbit, req in self.tower._ns_extra_blocked:
                if (done & req) != req:
                    blocked |= gbit
            for slot, s_p in enumerate(snipe_pos):
                if s_p is not None and not (done & (1 << self.tower.snipe_indices[slot])):
                    blocked |= 1 << self._parts[s_p]
            blocked |= self.tower.active_hazard_group_mask(done, snipe_pos)
            if getattr(self.tower, "uses_temp_cell_locks", False):
                blocked |= self.tower._temp_locked_group_mask(done)
            if getattr(self.tower, "uses_any_blocked", False):
                blocked |= self.tower._any_blocked_group_mask(done)
            visited, base_rc = self._reach_by_blocked(blocked, start_grp)
            raw_contacts = base_rc & ~self.tower.snipe_mask
            if visited & self.tower.snipe_floor_group_mask:
                for slot, s_p in enumerate(snipe_pos):
                    s_idx = self.tower.snipe_indices[slot]
                    if s_p is None or (done & (1 << s_idx)):
                        continue
                    sfn, sx, sy = s_p
                    for dx, dy in ((0, -1), (1, 0), (0, 1), (-1, 0)):
                        orig = (sfn, sx + dx, sy + dy)
                        if (
                            orig in self._parts
                            and (orig, s_p) not in self.tower.blocked_moves
                            and (visited & (1 << self._parts[orig]))
                        ):
                            raw_contacts |= 1 << s_idx
                            break
            res = (visited, raw_contacts)
            if len(zcache) >= 32768:
                zcache.clear()
            zcache[zkey] = res
            return res
        blocked = _remaining_or(self._block_all, self._block_tables, eff_done) | self.tower.active_hazard_group_mask(
            done, snipe_pos
        )
        for gbit, req in self._extra_blocked:
            if (done & req) != req:
                blocked |= gbit
        if getattr(self.tower, "uses_temp_cell_locks", False):
            blocked |= self.tower._temp_locked_group_mask(done)
        if getattr(self.tower, "uses_any_blocked", False):
            blocked |= self.tower._any_blocked_group_mask(done)
        res = self._reach_by_blocked(blocked, start_grp)
        if len(zcache) >= 32768:
            zcache.clear()
        zcache[zkey] = res
        return res

    def fast_hazard_contacts(self, done, start):
        """Component-compressed Dijkstra cached by (blocked, active_zones, safe_start_comp)."""
        tower = self.tower
        if not getattr(tower, "cell_hazards", None):
            vis, rc, _ = self.init_reach(done, start)
            rem = rc & ~done
            out = {}
            pick_o = self.pick_origin
            while rem:
                eb = rem & -rem
                rem ^= eb
                idx = eb.bit_length() - 1
                orig = pick_o(vis, idx)
                if orig is not None:
                    out[idx] = (orig, 0)
            return out
        blocked = _remaining_or(self._block_all, self._block_tables, done)
        for gbit, req in self._extra_blocked:
            if (done & req) != req:
                blocked |= gbit
        if getattr(tower, "uses_temp_cell_locks", False):
            blocked |= tower._temp_locked_group_mask(done)
        if getattr(tower, "uses_any_blocked", False):
            blocked |= tower._any_blocked_group_mask(done)
        active_haz = tower.active_hazard_group_mask(done)
        start_grp = self._parts[start]
        safe_vis, _ = self._reach_by_blocked(blocked | active_haz, start_grp)
        cache = getattr(self, "_fast_hc_cache", None)
        if cache is None:
            cache = {}
            self._fast_hc_cache = cache
        ckey = (
            blocked,
            done & (tower.zone_source_mask | getattr(tower, "magic_immune_dep_mask", 0)),
            safe_vis if self.is_symmetric else start_grp,
        )
        raw_best = cache.get(ckey)
        if raw_best is None:
            import heapq
            h_edges = tower.hazard_edges
            contacts_by_g = tower.contacts
            dist_grp = {}
            pq = []

            def _ingest_comp(cvis, base_cost):
                tmp = cvis
                while tmp:
                    gb = tmp & -tmp
                    tmp ^= gb
                    g = gb.bit_length() - 1
                    if base_cost < dist_grp.get(g, 10**12):
                        dist_grp[g] = base_cost
                tmp = cvis
                while tmp:
                    gb = tmp & -tmp
                    tmp ^= gb
                    g = gb.bit_length() - 1
                    if dist_grp[g] < base_cost:
                        continue
                    for dest_gid, charged in h_edges[g]:
                        dbit = 1 << dest_gid
                        if (blocked & dbit) or (cvis & dbit):
                            continue
                        step_dmg = tower.cell_damage(charged, done) if charged is not None else 0
                        ncost = base_cost + step_dmg
                        if ncost < dist_grp.get(dest_gid, 10**12):
                            dist_grp[dest_gid] = ncost
                            heapq.heappush(pq, (ncost, dest_gid))

            _ingest_comp(safe_vis, 0)
            while pq:
                cost, grp = heapq.heappop(pq)
                if cost > dist_grp.get(grp, 10**12):
                    continue
                if not (active_haz & (1 << grp)):
                    cvis, _ = self._reach_by_blocked(blocked | active_haz, grp)
                    _ingest_comp(cvis, cost)
                else:
                    for dest_gid, charged in h_edges[grp]:
                        dbit = 1 << dest_gid
                        if blocked & dbit:
                            continue
                        step_dmg = tower.cell_damage(charged, done) if charged is not None else 0
                        ncost = cost + step_dmg
                        if ncost < dist_grp.get(dest_gid, 10**12):
                            dist_grp[dest_gid] = ncost
                            heapq.heappush(pq, (ncost, dest_gid))

            best_map = {}
            for grp, cost in dist_grp.items():
                for idx, pos in contacts_by_g[grp].items():
                    prev = best_map.get(idx)
                    if prev is None or cost < prev[1]:
                        best_map[idx] = (pos, cost)
            raw_best = tuple((idx, pos, cost) for idx, (pos, cost) in best_map.items())
            if len(cache) >= 32768:
                cache.clear()
            cache[ckey] = raw_best
        return {idx: (pos, cost) for idx, pos, cost in raw_best if not (done & (1 << idx))}

    def step_reach(self, done_next, start_next, vis, raw_contacts, blocked, idx):
        """Incremental flood-fill on symmetric graphs; cached full fill on directed graphs."""
        if not self.is_symmetric:
            reach_fn = getattr(self, "_cached_directed_reach", self.init_reach)
            return reach_fn(done_next, start_next)
        return self._step_reach_inc(done_next, start_next, vis, raw_contacts, blocked, idx)

    def _step_reach_inc(self, done_next, start_next, vis, raw_contacts, blocked, idx):
        """Incremental flood-fill while inside reversible components, falling back when directed."""
        if getattr(self.tower, "uses_temp_cell_locks", False) or getattr(self.tower, "uses_any_blocked", False) or getattr(self.tower, "event_forbid_prereqs", None):
            return self.init_reach(done_next, start_next)
        if self.dest_event_mask and (self.dest_event_mask & (1 << idx)):
            return self.init_reach(done_next, start_next)
        asym_mask = 0 if self.is_symmetric else self._asym_src_mask
        if asym_mask < 0:
            return self.init_reach(done_next, start_next)

        unblocked = blocked & self.event_block_bit[idx]
        blocked_next = blocked & ~unblocked
        g = self.event_group[idx]
        edges = self._edges
        g_contacts = self._g_contacts
        frontier = (
            (1 << g)
            if (g >= 0 and not (vis & (1 << g)) and not (blocked_next & (1 << g)))
            else 0
        )
        remote_unblocked = unblocked & ~frontier
        while remote_unblocked:
            ub = remote_unblocked & -remote_unblocked
            remote_unblocked ^= ub
            if not (vis & ub) and (edges[ub.bit_length() - 1] & vis):
                frontier |= ub
        while frontier:
            bit = frontier & -frontier
            frontier ^= bit
            vis |= bit
            grp = bit.bit_length() - 1
            frontier |= edges[grp] & ~(blocked_next | vis)
            raw_contacts |= g_contacts[grp]

        for gbit, req in self._extra_blocked:
            if (blocked_next & gbit) and (done_next & req) == req:
                blocked_next &= ~gbit
                if edges[gbit.bit_length() - 1] & vis:
                    frontier = gbit
                    while frontier:
                        bit = frontier & -frontier
                        frontier ^= bit
                        vis |= bit
                        grp = bit.bit_length() - 1
                        frontier |= edges[grp] & ~(blocked_next | vis)
                        raw_contacts |= g_contacts[grp]

        if asym_mask and (vis & asym_mask):
            for ubit, req in self._asym_reqs:
                if (vis & ubit) and (req < 0 or (blocked_next & req)):
                    vis_full, rc_full = self._reach_by_blocked(blocked_next, self._parts[start_next])
                    return vis_full, rc_full, blocked_next

        return vis, raw_contacts, blocked_next

    def pick_origin(self, vis, idx):
        """Pick an adjacent reachable cell coordinate for event idx."""
        for gbit, pos in self.adj_origins[idx]:
            if vis & gbit:
                return pos
        return None

    def _compute_neighborhood(self, done, start):
        vis, raw_contacts, _ = self.init_reach(done, start)
        rem = raw_contacts & ~done
        adj = self.adj_origins
        out = []
        while rem:
            ebit = rem & -rem
            rem ^= ebit
            idx = ebit.bit_length() - 1
            for gbit, pos in adj[idx]:
                if vis & gbit:
                    out.append((idx, pos))
                    break
        return tuple(out), vis

    def _compute_reachable_hp_mask(self, allowed_door_mask):
        cache = getattr(self, "_reachable_hp_mask_cache", None)
        if cache is None:
            cache = {}
            self._reachable_hp_mask_cache = cache
        cached = cache.get(allowed_door_mask)
        if cached is not None:
            return cached
        tower = self.tower
        reach_fn = getattr(tower, "_reach_bfs", tower.reach)
        done = 0
        while True:
            contacts, _ = reach_fn(done, tower.initial.at)
            add = 0
            for idx in contacts:
                if idx == self.boss_index:
                    continue
                if tower.events[idx].kind == "door" and not (allowed_door_mask & (1 << idx)):
                    continue
                add |= 1 << idx
            if not add:
                break
            done |= add
        res = done & self.hp_mask
        cache[allowed_door_mask] = res
        return res

    def _compute_final_stats(self):
        tower = self.tower
        init = tower.initial
        stats = {2: init.attack, 3: init.defense, 5: init.ward}
        xp = init.xp
        lp = getattr(init, "lp", 0)
        for idx_e, e in enumerate(tower.events):
            if e.kind == "monster":
                xp += e.value[3]
            elif e.kind == "stat":
                if self.high_purge_mask and (self.ward_gem_mask & (1 << idx_e)):
                    continue
                pairs = (e.value,) if isinstance(e.value[0], int) else e.value
                for stat, gain in pairs:
                    stats[stat] += gain
            elif e.kind == "lp":
                lp += e.value
            elif e.kind == "trade":
                _, _, _, da, dd, dw, _ = e.value
                stats[2] += max(0, da)
                stats[3] += max(0, dd)
                stats[5] += max(0, dw)
        eq_da, eq_dd, eq_dw = _max_equip_gain(tower)
        stats[2] += eq_da
        stats[3] += eq_dd
        stats[5] += eq_dw
        for opts in getattr(tower, "battle_choices", {}).values():
            stats[2] += max((o[1] for o in opts), default=0)
            stats[3] += max((o[2] for o in opts), default=0)
            stats[5] += max((o[3] for o in opts), default=0)
        total_xp = xp
        for threshold, da, dd, dw in tower.growth[init.rank:]:
            if xp < threshold:
                break
            xp -= threshold
            stats[2] += da
            stats[3] += dd
            stats[5] += dw

        if self.has_shops:
            total_gold = getattr(init, "gold", 0)
            for e in tower.events:
                if e.kind == "gold":
                    total_gold += int(e.value)
                elif e.kind == "monster" and len(e.value) > 8:
                    total_gold += e.value[8]
            for currency, budget in (("gold", total_gold), ("xp", total_xp if self.has_xp_shops else 0),
                                     ("lp", lp if self.has_lp_shops else 0)):
                if budget <= 0:
                    continue
                best_atk = None
                best_def = None
                for sh in self.shops:
                    if sh.currency != currency:
                        continue
                    for oidx, opt in enumerate(sh.options):
                        c0 = max(sh.price(oidx, getattr(init, "shop_counts", ())), 1)
                        if opt.attack > 0:
                            rate = opt.attack / c0
                            if best_atk is None or rate > best_atk[0]:
                                best_atk = (rate, sh, oidx, opt)
                        if opt.defense > 0:
                            rate = opt.defense / c0
                            if best_def is None or rate > best_def[0]:
                                best_def = (rate, sh, oidx, opt)
                sc_init = list(getattr(init, "shop_counts", ()))
                atk_budget = int(budget * 0.6)
                def_budget = int(budget * 0.4)
                if currency == "lp":
                    atk_budget = (budget * 3 + 4) // 5 if best_atk else 0
                    def_budget = budget - atk_budget if best_def else 0
                    if not best_def:
                        atk_budget = budget
                for budget_share, best_entry, target_stat in (
                    (atk_budget, best_atk, 2), (def_budget, best_def, 3)
                ):
                    if best_entry is None:
                        continue
                    _, sh, oidx, opt = best_entry
                    gain = opt.attack if target_stat == 2 else opt.defense
                    sc_tmp = list(sc_init)
                    rem_b = budget_share
                    for _ in range(200):
                        c_step = max(sh.price(oidx, sc_tmp), 1)
                        if rem_b < c_step:
                            break
                        rem_b -= c_step
                        stats[target_stat] += gain
                        if sh.counter_id >= 0:
                            sc_tmp[sh.counter_id] += 1

        for e in tower.events:
            if e.kind == "scale":
                _, _, atk_n, atk_d, def_n, def_d, ward_n, ward_d = e.value
                if atk_n > atk_d:
                    stats[2] = (stats[2] * atk_n) // atk_d
                if def_n > def_d:
                    stats[3] = (stats[3] * def_n) // def_d
                if ward_n > ward_d:
                    stats[5] = (stats[5] * ward_n) // ward_d

        return stats[2], stats[3], stats[5] if self.use_ward else 0

    def _compute_heur_final_stats(self):
        b_choices = getattr(self.tower, "battle_choices", None)
        if not b_choices:
            return self.final_stats
        fa, fd, fw = self.final_stats
        max_da = sum(max((o[1] for o in opts), default=0) for opts in b_choices.values())
        max_dd = sum(max((o[2] for o in opts), default=0) for opts in b_choices.values())
        max_dw = sum(max((o[3] for o in opts), default=0) for opts in b_choices.values())
        ha = max(self.tower.initial.attack, fa - max_da + int(round(max_da * 0.45)))
        hd = max(self.tower.initial.defense, fd - max_dd + int(round(max_dd * 0.40)))
        hw = max(self.tower.initial.ward, fw - max_dw + int(round(max_dw * 0.12))) if self.use_ward else 0
        return ha, hd, hw

    def _compute_mandatory_monsters(self):
        if self.is_full_clear:
            return self.req_monster_mask
        mandatory = 0
        all_non_boss = self.all_events_mask & ~self.boss_mask
        start = self.tower.initial.at
        _, all_rc, _ = self.init_reach(all_non_boss, start)
        if not (all_rc & self.boss_mask):
            return 0
        rem = self.req_monster_mask
        while rem:
            mbit = rem & -rem
            rem ^= mbit
            _, rc, _ = self.init_reach(all_non_boss & ~mbit, start)
            if not (rc & self.boss_mask):
                mandatory |= mbit
        return mandatory

    def _compute_goal_guard_mask(self):
        """Identify monsters directly guarding a 'goal' event behind no alternative tiles."""
        if self.is_full_clear:
            return 0
        boss_event = self.tower.events[self.boss_index]
        if boss_event.kind != "goal":
            return 0
        seen = {self.tower.boss_at}
        queue = deque([self.tower.boss_at])
        mask = 0
        event_at = self.tower.event_at
        events = self.tower.events
        cells = self.tower.cells
        neighbors = self.tower.neighbors
        while queue:
            at = queue.popleft()
            for nb, _ in neighbors.get(at, ()):
                if nb in seen:
                    continue
                idx = event_at.get(nb)
                if idx is not None and idx != self.boss_index:
                    seen.add(nb)
                    if events[idx].kind == "monster":
                        mask |= 1 << idx
                    continue
                if nb in cells:
                    seen.add(nb)
                    queue.append(nb)
        return mask

    def smooth_loss(self, enemy_val, atk, dfn, ward):
        e_def = enemy_val[2]
        if atk > e_def:
            return self.tower.battle_loss(enemy_val, atk, dfn, ward)
        base = self.tower.battle_loss(enemy_val, e_def + 1, dfn, ward)
        return base + 40 * (e_def + 1 - atk)

    def _build_monster_types(self):
        tower = self.tower
        init = tower.initial
        fa, fd, fw = self.final_stats
        ma = (init.attack + fa) // 2
        md = (init.defense + fd) // 2
        mw = (init.ward + fw) // 2
        by_val = {}
        for i, e in enumerate(tower.events):
            if e.kind != "monster" or i == self.boss_index:
                continue
            by_val[e.value] = by_val.get(e.value, 0) | (1 << i)
        types = []
        for val, mask in by_val.items():
            f_loss = tower.battle_loss(val, fa, fd, fw)
            if f_loss is None:
                f_loss = 10**9
            m_loss = self.smooth_loss(val, ma, md, mw)
            types.append(MonsterType(val, mask, f_loss, m_loss))
        types.sort(key=lambda t: (t.mid_loss, t.final_loss, t.value[2]))
        boss_event = tower.events[self.boss_index]
        self.boss_eval_value = boss_event.value
        self.boss_unseal_mask = 0
        if boss_event.kind == "monster":
            b_eff = boss_event.value
            weak_triggers = 0
            for trig_mask, nv in getattr(tower, "enemy_mutations", {}).get(self.boss_index, ()):
                if _is_weakening_enemy_mutation(boss_event.value, nv):
                    b_eff = nv
                    weak_triggers |= trig_mask
            self.boss_eval_value = b_eff
            boss_loss = tower.battle_loss(b_eff, fa, fd, fw)
            self.boss_final_loss = boss_loss if boss_loss is not None else 10**9
            if weak_triggers:
                total_hp = tower.initial.hp + sum(
                    e.value for e in tower.events if e.kind == "hp" and e.value > 0
                )
                base_loss = tower.battle_loss(boss_event.value, fa, fd, fw)
                if base_loss is None or base_loss > max(total_hp, self.boss_final_loss * 4):
                    self.boss_unseal_mask = weak_triggers
        else:
            self.boss_final_loss = 0
        return tuple(types)

    def _build_lookup_tables(self):
        tower = self.tower
        hp_vals = [e.value if e.kind == "hp" else 0 for e in tower.events]
        self._hp_total, self._hp_tables = _chunk_tables(hp_vals)
        leaf_hp_vals = [
            e.value if (e.kind == "hp" and (self.leaf_hp_mask & (1 << i))) else 0
            for i, e in enumerate(tower.events)
        ]
        self._leaf_hp_total, self._leaf_hp_tables = _chunk_tables(leaf_hp_vals)

        key_totals = []
        key_tables = []
        for c in range(self.num_keys):
            vals = [
                _event_key_qty(e.value, c) if e.kind == "key" else 0
                for e in tower.events
            ]
            tot, tbl = _chunk_tables(vals)
            key_totals.append(tot)
            key_tables.append(tbl)
        self._key_totals = tuple(key_totals)
        self._key_tables = tuple(key_tables)

        fa, fd, fw = self.final_stats
        active_loss_mask = self.mandatory_monsters | self.boss_mask
        loss_vals = []
        for i, e in enumerate(tower.events):
            if e.kind == "monster" and (active_loss_mask & (1 << i)):
                l = tower.battle_loss(e.value, fa, fd, fw)
                loss_vals.append(l if l is not None else 10**9)
            else:
                loss_vals.append(0)
        self._loss_total, self._loss_tables = _chunk_tables(loss_vals)

        if self.has_shops:
            gold_vals = [
                (e.value[8] if e.kind == "monster" and len(e.value) > 8 else (int(e.value) if e.kind == "gold" else 0))
                for e in tower.events
            ]
            self._gold_total, self._gold_tables = _chunk_tables(gold_vals)
        else:
            self._gold_total, self._gold_tables = 0, ()

    def _build_rank_caps(self):
        """Precompute max achievable stats at each rank, XP tables, and rank-capped losses."""
        tower = self.tower
        init = tower.initial
        stats = {2: init.attack, 3: init.defense, 5: init.ward}
        for e in tower.events:
            if e.kind == "stat":
                pairs = (e.value,) if isinstance(e.value[0], int) else e.value
                for stat, gain in pairs:
                    stats[stat] += gain
        eq_da, eq_dd, eq_dw = _max_equip_gain(tower)
        stats[2] += eq_da
        stats[3] += eq_dd
        stats[5] += eq_dw
        for opts in getattr(tower, "battle_choices", {}).values():
            stats[2] += max((o[1] for o in opts), default=0)
            stats[3] += max((o[2] for o in opts), default=0)
            stats[5] += max((o[3] for o in opts), default=0)
        caps = {}
        cur = [stats[2], stats[3], stats[5] if self.use_ward else 0]
        caps[init.rank] = tuple(cur)
        monotone = True
        for r in range(init.rank, len(tower.growth)):
            _, da, dd, dw = tower.growth[r]
            if da < 0 or dd < 0 or dw < 0:
                monotone = False
            cur[0] += da
            cur[1] += dd
            cur[2] += dw if self.use_ward else 0
            caps[r + 1] = tuple(cur)
        self.rank_caps = caps
        self.monotone_growth = monotone

        xp_vals = [
            e.value[3] if (e.kind == "monster" and i != self.boss_index) else 0
            for i, e in enumerate(tower.events)
        ]
        self._xp_total, self._xp_tables = _chunk_tables(xp_vals)

        mt_rank_loss = []
        for mt in self.monster_types:
            row = {}
            for r, (ca, cd, cw) in caps.items():
                loss = tower.battle_loss(mt.value, ca, cd, cw)
                row[r] = loss if loss is not None else 10**9
            mt_rank_loss.append(row)
        self.mt_rank_loss = tuple(mt_rank_loss)

    def rem_potions(self, done):
        return _remaining_sum(self._hp_total, self._hp_tables, done)

    def unlocked_potions(self, done, start=None):
        start_grp = self._parts.get(self.tower.initial.at, -1)
        if start_grp < 0:
            return self.rem_potions(done)
        sen_mask = self.tower.sentries
        dkey = (
            done & self.door_mask,
            (done & sen_mask) == sen_mask if sen_mask else True,
        )
        ucache = self._unlocked_pot_cache
        rel_rc = ucache.get(dkey)
        if rel_rc is None:
            ext_blk = 0
            for gbit, req in self._extra_blocked:
                if (done & req) != req:
                    ext_blk |= gbit
            dblk = _remaining_or(self._door_block_all, self._door_block_tables, done) | ext_blk
            _, rel_rc = self._reach_by_blocked(dblk, start_grp)
            ev_dests = getattr(self.tower, "event_dests", None)
            if ev_dests:
                seen_dst = set()
                changed_d = True
                while changed_d:
                    changed_d = False
                    for idx_d, dst_pos in ev_dests.items():
                        if (rel_rc & (1 << idx_d)) and dst_pos not in seen_dst and dst_pos in self._parts:
                            seen_dst.add(dst_pos)
                            _, extra_rc = self._reach_by_blocked(dblk, self._parts[dst_pos])
                            if extra_rc & ~rel_rc:
                                rel_rc |= extra_rc
                                changed_d = True
            if len(ucache) >= 16384:
                ucache.clear()
            ucache[dkey] = rel_rc
        eff_rc = rel_rc
        if start is not None and self.group_ever_contacts is not None:
            cur_g = self._parts.get(start, -1)
            if cur_g >= 0:
                eff_rc &= self.group_ever_contacts[cur_g]
        return _remaining_sum(self._hp_total, self._hp_tables, done | (self.all_events_mask & ~eff_rc))

    def scale_scc_info(self, done, start=None):
        rem_sc = self.scale_mask & ~done
        if not rem_sc or not self.has_hp_punish:
            return 0, 0, True
        sen_mask = self.tower.sentries
        skey = (
            done & self._dm_mask,
            rem_sc,
            (done & sen_mask) == sen_mask if sen_mask else True,
        )
        scache = self._pot_tier_cache
        cached = scache.get(skey)
        if cached is None:
            ext_blk = 0
            for gbit, req in self._extra_blocked:
                if (done & req) != req:
                    ext_blk |= gbit
            dmblk = _remaining_or(self._dm_block_all, self._dm_block_tables, done) | ext_blk
            pincer_blk = 0
            for pg_bit, pair_masks in self._pincer_group_checks:
                for pm in pair_masks:
                    if (done & pm) == 0:
                        pincer_blk |= pg_bit
                        break
            bblk = dmblk | pincer_blk
            fwd_e = self._edges
            rev_e = self._rev_edges
            grp_hp = self._group_hp_event_mask
            scc_vis = 0
            all_bvis = 0
            tmp_sc = rem_sc
            while tmp_sc:
                sb = tmp_sc & -tmp_sc
                tmp_sc ^= sb
                sg = self.event_group[sb.bit_length() - 1]
                if sg < 0:
                    continue
                seed_b = 1 << sg
                if bblk & seed_b:
                    continue
                fvis = 0
                ffront = seed_b
                while ffront:
                    gb = ffront & -ffront
                    ffront ^= gb
                    fvis |= gb
                    ffront |= fwd_e[gb.bit_length() - 1] & ~(bblk | fvis)
                bvis = 0
                bfront = seed_b
                while bfront:
                    gb = bfront & -bfront
                    bfront ^= gb
                    bvis |= gb
                    bfront |= rev_e[gb.bit_length() - 1] & ~(bblk | bvis)
                all_bvis |= bvis
                scc_vis |= fvis & bvis
            bvis_hp_rc = 0
            tmp_bv = all_bvis
            while tmp_bv:
                gb = tmp_bv & -tmp_bv
                tmp_bv ^= gb
                bvis_hp_rc |= grp_hp[gb.bit_length() - 1]
            scc_hp_rc = 0
            tmp_vis = scc_vis
            while tmp_vis:
                gb = tmp_vis & -tmp_vis
                tmp_vis ^= gb
                scc_hp_rc |= grp_hp[gb.bit_length() - 1]
            cached = (all_bvis, bvis_hp_rc, scc_hp_rc)
            if len(scache) >= 16384:
                scache.clear()
            scache[skey] = cached
        all_bvis, bvis_hp_rc, scc_hp_rc = cached
        at_in_bvis = True
        if start is not None:
            cg = self._parts.get(start, -1)
            at_in_bvis = cg >= 0 and bool(all_bvis & (1 << cg))
        bv_sum = (
            _remaining_sum(self._hp_total, self._hp_tables, done | (self.all_events_mask & ~bvis_hp_rc))
            if bvis_hp_rc
            else 0
        )
        sc_sum = (
            _remaining_sum(self._hp_total, self._hp_tables, done | (self.all_events_mask & ~scc_hp_rc))
            if scc_hp_rc
            else 0
        )
        return bv_sum, sc_sum, at_in_bvis

    def scale_scc_potions(self, done):
        return self.scale_scc_info(done)[0]

    def rem_leaf_potions(self, done):
        if not self.leaf_hp_mask:
            return 0
        return _remaining_sum(self._leaf_hp_total, self._leaf_hp_tables, done)

    def rem_keys(self, done, color):
        total = self._key_totals[color]
        if not total:
            return 0
        return _remaining_sum(total, self._key_tables[color], done)

    def rem_xp(self, done):
        return _remaining_sum(self._xp_total, self._xp_tables, done)

    def rem_gold(self, done):
        if not self.has_shops:
            return 0
        return _remaining_sum(self._gold_total, self._gold_tables, done)

    def is_shop_avail(self, vis, done, shop_idx):
        if not (vis & self.shop_vis_mask[shop_idx]):
            return False
        req = self.shop_unlock_tuple[shop_idx]
        return not req or (done & req) == req

    def pick_shop_origin(self, vis, shop_idx, position):
        """Use the current cell for remote shops, or a reachable contact for map shops."""
        sh = self.shops[shop_idx]
        if sh.remote:
            if not (vis & self.shop_vis_mask[shop_idx]):
                return None
            rfloors = getattr(sh, "remote_floors", None)
            if rfloors is None or position[0] in rfloors:
                return position
        for gbit, pos in self.shop_adj_origins[shop_idx]:
            if vis & gbit:
                return pos
        return None

    def min_rem_loss(self, done):
        return _remaining_sum(self._loss_total, self._loss_tables, done)

    def max_rank_copies(self, state, rem_xp, mt_xp, cnt):
        """Split cnt monster copies by the highest rank each copy can possibly reach before fighting."""
        growth = self.tower.growth
        max_r = len(growth)
        if not self.monotone_growth or state.rank >= max_r:
            return ((cnt, max_r),)
        if mt_xp <= 0:
            need = 0
            best_r = state.rank
            for r in range(state.rank + 1, max_r + 1):
                need += growth[r - 1][0]
                if rem_xp < need - state.xp:
                    break
                best_r = r
            return ((cnt, best_r),)

        need = 0
        out = []
        prev_after = cnt
        for r in range(state.rank + 1, max_r + 1):
            need += growth[r - 1][0]
            slack = rem_xp - (need - state.xp)
            after_r = 0 if slack < 0 else min(cnt, slack // mt_xp)
            must = prev_after - after_r
            if must > 0:
                out.append((must, r - 1))
            prev_after = after_r
            if prev_after == 0:
                break
        if prev_after > 0:
            out.append((prev_after, max_r))
        return tuple(out)

    def min_rem_loss_state(self, state):
        """Admissible remaining battle loss lower bound tightened by exact XP rank-up constraints."""
        if not self.monotone_growth or not self.tower.growth:
            return self.min_rem_loss(state.done)
        rem_m = self.mandatory_monsters & ~state.done
        rem_xp = self.rem_xp(state.done)
        loss = 0
        for mt, rl in zip(self.monster_types, self.mt_rank_loss):
            cnt = (rem_m & mt.mask).bit_count()
            if not cnt:
                continue
            for c_num, mr in self.max_rank_copies(state, rem_xp, mt.value[3], cnt):
                loss += c_num * rl[mr]
        if not (state.done & self.boss_mask):
            loss += self.boss_final_loss
        return loss

    def exit_hp_bound(self, state, unreachable_hp_mask=0):
        if state.at == self.tower.exit_at:
            return state.hp
        extra_hp = 0
        b_choices = getattr(self.tower, "battle_choices", None)
        if b_choices:
            for idx_c, opts in b_choices.items():
                if not (state.done & (1 << idx_c)):
                    extra_hp += max((o[0] for o in opts), default=0)
        if getattr(self.tower, "uses_wand_state", False):
            w_val = max(getattr(self.tower, "wand_heal", 0), getattr(self.tower, "win_wand_bonus", 0))
            if w_val > 0:
                rem_w = getattr(state, "wands", 0) + sum(
                    e.value
                    for i, e in enumerate(self.tower.events)
                    if e.kind == "wand" and not (state.done & (1 << i))
                )
                extra_hp += rem_w * w_val
        return (
            state.hp
            + extra_hp
            + self.rem_potions(state.done | unreachable_hp_mask)
            - self.min_rem_loss_state(state)
        )

    def _analyze_cuts(self):
        tower = self.tower
        need_mask = tower.required | self.boss_mask | self.boss_unseal_mask
        start = tower.initial.at
        # Without gate dependencies or portal/event overlaps, the packed graph
        # can open every permitted event in one flood. Raw contacts include the
        # events that are reachable for resolution, including the closed boss.
        prereqs = getattr(tower, "event_prereqs", None) or {}
        can_pack_iter = all(src not in tower.event_at for src in tower.portals)
        can_pack = (
            can_pack_iter
            and tower.gate_at is None
            and not getattr(tower, "cell_prereqs", None)
        )
        prereq_targets = 0
        if prereqs:
            for idx in prereqs:
                prereq_targets |= 1 << idx
        special_dep_mask = prereq_targets | self.prereq_sources | getattr(tower, "snipe_mask", 0)
        for _, req in self._extra_blocked:
            special_dep_mask |= req
        for _, req in getattr(tower, "_ns_extra_blocked", ()):
            special_dep_mask |= req
        for _, req in (getattr(tower, "cell_any_blocked", None) or ()):
            special_dep_mask |= req
        tl_floors = set()
        if getattr(tower, "uses_temp_cell_locks", False):
            for lpos, rules in (getattr(tower, "temp_lock_rules_at", None) or {}).items():
                tl_floors.add(lpos[0])
                for t_bit, r_bit in rules:
                    special_dep_mask |= int(t_bit) | int(r_bit)
        fb_map = getattr(tower, "event_forbid_prereqs", None) or {}
        if fb_map:
            for f_idx, f_m in fb_map.items():
                tl_floors.add(tower.events[f_idx].at[0])
                special_dep_mask |= (1 << int(f_idx)) | int(f_m)
        if tl_floors:
            for e_i, ev_o in enumerate(tower.events):
                if ev_o.at[0] in tl_floors:
                    special_dep_mask |= 1 << e_i
        pure_open_base = self.all_events_mask & ~self.boss_mask & ~special_dep_mask

        def reachable_without(door_bit):
            excluded = door_bit | self.boss_mask
            if can_pack:
                if not prereqs:
                    _, contacts, _ = self.init_reach(self.all_events_mask & ~excluded, start)
                    return contacts & ~door_bit
                base_open = self.all_events_mask & ~excluded & ~prereq_targets
                unlocked = 0
                while True:
                    _, contacts, _ = self.init_reach(base_open | unlocked, start)
                    cleared = (contacts & base_open) | unlocked
                    added = 0
                    for idx, req_m in prereqs.items():
                        ebit = 1 << idx
                        if not (unlocked & ebit) and not (excluded & ebit) and (contacts & ebit):
                            if (req_m & cleared) == req_m:
                                added |= ebit
                    if not added:
                        boss_ok = (
                            bool(contacts & self.boss_mask)
                            and not (prereqs.get(self.boss_index, 0) & ~cleared)
                        )
                        return cleared | (self.boss_mask if boss_ok else 0)
                    unlocked |= added
            if can_pack_iter:
                base_open = pure_open_base & ~door_bit
                cleared_sp = 0
                while True:
                    _, contacts, _ = self.init_reach(base_open | cleared_sp, start)
                    cleared = (contacts & base_open) | cleared_sp
                    cand = contacts & special_dep_mask & ~cleared_sp & ~excluded
                    if not cand:
                        boss_ok = (
                            bool(contacts & self.boss_mask)
                            and not (prereqs.get(self.boss_index, 0) & ~cleared)
                        )
                        return cleared | (self.boss_mask if boss_ok else 0)
                    add = 0
                    rem_c = cand
                    while rem_c:
                        eb = rem_c & -rem_c
                        rem_c ^= eb
                        idx_c = eb.bit_length() - 1
                        if not (prereqs.get(idx_c, 0) & ~cleared):
                            add |= eb
                    if not add:
                        boss_ok = (
                            bool(contacts & self.boss_mask)
                            and not (prereqs.get(self.boss_index, 0) & ~cleared)
                        )
                        return cleared | (self.boss_mask if boss_ok else 0)
                    cleared_sp |= add
            reach_fn = getattr(tower, "_reach_bfs", tower.reach)
            done = 0
            while True:
                contacts, _ = reach_fn(done, start)
                add = sum(
                    1 << idx
                    for idx in contacts
                    if not (prereqs.get(idx, 0) & ~done)
                ) & ~excluded
                if not add:
                    return done | (self.boss_mask if self.boss_index in contacts else 0)
                done |= add

        all_reachable = reachable_without(0)

        if (all_reachable & need_mask) != need_mask:
            mandatory = 0
            mandatory_by_color = [0] * self.num_keys
        else:
            door_reach = [(d, 1 << d, reachable_without(1 << d)) for d in self.door_indices]
            while True:
                mandatory = 0
                mandatory_by_color = [0] * self.num_keys
                for d, door_bit, reachable in door_reach:
                    if (reachable & need_mask) != need_mask:
                        mandatory |= door_bit
                        mandatory_by_color[tower.events[d].value] |= door_bit

                new_need = need_mask
                for c in range(self.num_keys):
                    if tower.initial.keys[c] + self._key_totals[c] == mandatory_by_color[c].bit_count():
                        for i, e in enumerate(tower.events):
                            if e.kind == "key" and _event_key_qty(e.value, c) > 0:
                                new_need |= 1 << i
                if new_need == need_mask:
                    break
                need_mask = new_need

        self.mandatory_doors = mandatory
        self.mandatory_by_color = tuple(mandatory_by_color)

        opt_doors = [d for d in self.door_indices if not (mandatory & (1 << d))]
        opt_pos = {tower.events[d].at for d in opt_doors}
        all_pos = tower.cells | set(tower.event_at.keys())
        open_pos = all_pos - opt_pos
        event_dests = getattr(tower, "event_dests", None) or {}

        undir_open = {u: [] for u in open_pos}
        for u in open_pos:
            for target, _ in tower.neighbors.get(u, ()):
                if target in opt_pos:
                    continue
                landing = tower.portals.get(target, target)
                if landing in open_pos and landing != u:
                    undir_open[u].append(landing)
                    undir_open[landing].append(u)
            ev_i = tower.event_at.get(u)
            if ev_i is not None and ev_i in event_dests:
                dest = tower.portals.get(event_dests[ev_i], event_dests[ev_i])
                if dest in open_pos and dest != u:
                    undir_open[u].append(dest)
                    undir_open[dest].append(u)

        comp_of = {}
        comp_events = []
        for seed in sorted(open_pos):
            if seed in comp_of:
                continue
            cid = len(comp_events)
            q = deque([seed])
            comp_of[seed] = cid
            ev_mask = 0
            while q:
                u = q.popleft()
                idx = tower.event_at.get(u)
                if idx is not None:
                    ev_mask |= 1 << idx
                for v in undir_open[u]:
                    if v not in comp_of:
                        comp_of[v] = cid
                        q.append(v)
            comp_events.append(ev_mask)

        c0 = comp_of[tower.initial.at]
        comp_boundary_doors = [0] * len(comp_events)
        rev_open_touch = {}
        for u in open_pos:
            for target, _ in tower.neighbors.get(u, ()):
                if target in opt_pos:
                    rev_open_touch.setdefault(target, []).append(u)
                landing = tower.portals.get(target, target)
                if landing != target and landing in opt_pos:
                    rev_open_touch.setdefault(landing, []).append(u)
            ev_i = tower.event_at.get(u)
            if ev_i is not None and ev_i in event_dests:
                dest = tower.portals.get(event_dests[ev_i], event_dests[ev_i])
                if dest in opt_pos:
                    rev_open_touch.setdefault(dest, []).append(u)
        for d in opt_doors:
            pos = tower.events[d].at
            bit = 1 << d
            touched_pos = []
            for target, _ in tower.neighbors.get(pos, ()):
                if target not in opt_pos:
                    touched_pos.append(tower.portals.get(target, target))
            touched_pos.extend(rev_open_touch.get(pos, ()))
            for landing in touched_pos:
                cid = comp_of.get(landing)
                if cid is not None and cid != c0 and (comp_events[cid] & need_mask):
                    comp_boundary_doors[cid] |= bit

        candidates = []
        multi_candidates = []
        for cid, bmask in enumerate(comp_boundary_doors):
            if not bmask:
                continue
            colors = {
                tower.events[i].value
                for i in opt_doors
                if bmask & (1 << i)
            }
            if len(colors) == 1:
                color = next(iter(colors))
                candidates.append((bmask.bit_count(), color, bmask))
            elif len(colors) >= 2 and not (colors & self.buyable_key_colors):
                multi_candidates.append((bmask.bit_count(), tuple(sorted(colors)), bmask, comp_events[cid]))

        candidates.sort(key=lambda item: item[0])
        disjoint_cuts = [[] for _ in range(self.num_keys)]
        used_doors = 0
        for _, color, bmask in candidates:
            if not (bmask & used_doors):
                disjoint_cuts[color].append(bmask)
                used_doors |= bmask
        self.disjoint_cuts = tuple(tuple(c) for c in disjoint_cuts)

        multi_candidates.sort(key=lambda item: item[0])
        multi_key_cuts = []
        for _, colors_tup, bmask, inside_ev_mask in multi_candidates:
            if not (bmask & used_doors):
                multi_key_cuts.append((colors_tup, bmask, inside_ev_mask))
                used_doors |= bmask
        self.multi_key_cuts = tuple(multi_key_cuts)

        init = tower.initial
        init_spare = []
        optional_lists = []
        for c in range(self.num_keys):
            avail = init.keys[c] + self.rem_keys(init.done, c)
            need = self.mandatory_by_color[c].bit_count() + len(self.disjoint_cuts[c])
            init_spare.append(avail - need)
            optional_lists.append(tuple(
                d for d in opt_doors if tower.events[d].value == c
            ))
        self.initial_spare = tuple(init_spare)
        self.optional_doors_by_color = tuple(optional_lists)
        self._check_key_colors = tuple(
            c
            for c in range(self.num_keys)
            if c not in self.buyable_key_colors
            and (self.mandatory_by_color[c] or self.disjoint_cuts[c])
        )
        self._check_key_specs = tuple(
            (c, self.mandatory_by_color[c], self.disjoint_cuts[c], self._key_totals[c], self._key_tables[c])
            for c in self._check_key_colors
        )
        self.unbuyable_scarce_keys = tuple(
            c
            for c in range(self.num_keys)
            if c not in self.buyable_key_colors
            and (init.keys[c] + self.rem_keys(0, c)) > 0
            and self.doors_by_color[c].bit_count() > (init.keys[c] + self.rem_keys(0, c))
        )
        gold_vals = [0] * len(tower.events)
        muts_map = getattr(tower, "enemy_mutations", None) or {}
        for idx_e, ev in enumerate(tower.events):
            g = 0
            if ev.kind == "gold" and ev.value > 0:
                g = int(ev.value)
            elif ev.kind == "monster" and len(ev.value) > 8 and ev.value[8] > 0:
                g = int(ev.value[8])
            elif ev.kind == "trade" and ev.value[0] == "gold" and ev.value[1] < 0:
                g = int(-ev.value[1])
            if idx_e in muts_map:
                for _, mv in muts_map[idx_e]:
                    if len(mv) > 8 and mv[8] > g:
                        g = int(mv[8])
            gold_vals[idx_e] = g
        self._gold_total, self._gold_tables = _chunk_tables(gold_vals)
        min_gold_key_price = [0] * self.num_keys
        buyable_gold_key_colors = []
        init_sc = getattr(init, "shop_counts", ())
        has_gold_gen_shop = False
        for sh in self.shops:
            if sh.currency != "gold":
                continue
            pricing = sh.pricing
            p_kind = pricing[0] if pricing else "fixed"
            for oi, opt in enumerate(sh.options):
                if opt.cost is not None:
                    if opt.cost < 0:
                        has_gold_gen_shop = True
                        break
                elif p_kind in ("linear", "quadratic"):
                    if pricing[1] < 0 or pricing[2] < 0:
                        has_gold_gen_shop = True
                        break
                elif p_kind == "square":
                    if pricing[1] < 0:
                        has_gold_gen_shop = True
                        break
                if sh.price(oi, init_sc) < 0:
                    has_gold_gen_shop = True
                    break
            if has_gold_gen_shop:
                break
        if not self.has_key_sell_shops and not has_gold_gen_shop and self.num_keys > 0:
            nongold_src = [False] * self.num_keys
            free_gold_src = [False] * self.num_keys
            for ev in tower.events:
                if ev.kind == "trade":
                    for kc, kq in ev.value[6]:
                        if 0 <= kc < self.num_keys and kq > 0:
                            nongold_src[kc] = True
            for sh in self.shops:
                for oi, opt in enumerate(sh.options):
                    if not opt.keys:
                        continue
                    if sh.currency != "gold":
                        for kc, kq in opt.keys:
                            if 0 <= kc < self.num_keys and kq > 0:
                                nongold_src[kc] = True
                        continue
                    pos_by_color = {}
                    for kc, kq in opt.keys:
                        if 0 <= kc < self.num_keys and kq > 0:
                            pos_by_color[kc] = pos_by_color.get(kc, 0) + int(kq)
                    if not pos_by_color:
                        continue
                    if len(pos_by_color) > 1:
                        for kc in pos_by_color:
                            free_gold_src[kc] = True
                        continue
                    price = sh.price(oi, init_sc)
                    kc, kq = next(iter(pos_by_color.items()))
                    if price <= 0:
                        free_gold_src[kc] = True
                    else:
                        unit = price // kq
                        if unit <= 0:
                            free_gold_src[kc] = True
                        elif min_gold_key_price[kc] == 0 or unit < min_gold_key_price[kc]:
                            min_gold_key_price[kc] = unit
            for c in range(self.num_keys):
                if (
                    c not in self.buyable_key_colors
                    or (not self.mandatory_by_color[c] and not self.disjoint_cuts[c])
                    or nongold_src[c]
                    or free_gold_src[c]
                ):
                    min_gold_key_price[c] = 0
                elif min_gold_key_price[c] > 0:
                    buyable_gold_key_colors.append(c)
        self.min_gold_key_price = tuple(min_gold_key_price)
        self.buyable_gold_key_colors = tuple(buyable_gold_key_colors)
        self._buyable_gold_key_specs = tuple(
            (
                c,
                self.mandatory_by_color[c],
                self.disjoint_cuts[c],
                self._key_totals[c],
                self._key_tables[c],
                self.min_gold_key_price[c],
            )
            for c in self.buyable_gold_key_colors
        )
        self.self_destruct_mask = 0
        self.mandatory_key_mask = 0
        self.mand_self_destruct_mask = 0
        if self.uses_s2_spatial:
            sd_mask = 0
            for idx_e, e in enumerate(tower.events):
                if (
                    e.kind == "monster"
                    and len(e.value) > 9
                    and bool(e.value[9])
                    and len(e.value[9]) >= 9
                    and bool(e.value[9][8])
                ):
                    sd_mask |= 1 << idx_e
            self.self_destruct_mask = sd_mask
            m_key_mask = 0
            for c in self._check_key_colors:
                if init_spare[c] == 0:
                    for idx_e, e in enumerate(tower.events):
                        if e.kind == "key" and _event_key_qty(e.value, c) > 0:
                            m_key_mask |= 1 << idx_e
            self.mandatory_key_mask = m_key_mask
            if sd_mask:
                mand_sd = sd_mask & self.mandatory_monsters
                rem_sd = sd_mask & ~mand_sd
                while rem_sd:
                    sdb = rem_sd & -rem_sd
                    rem_sd ^= sdb
                    open_wo = self.all_events_mask & ~(sdb | self.boss_mask)
                    _, rc_start, _ = self.init_reach(open_wo, start)
                    if (rc_start & (self.boss_mask | m_key_mask)) != (self.boss_mask | m_key_mask):
                        mand_sd |= sdb
                        continue
                    if m_key_mask:
                        tmp_mk = m_key_mask
                        while tmp_mk:
                            kb = tmp_mk & -tmp_mk
                            tmp_mk ^= kb
                            k_pos = tower.events[kb.bit_length() - 1].at
                            if k_pos in self._parts:
                                _, rc_k, _ = self.init_reach(open_wo, k_pos)
                                if not (rc_k & self.boss_mask):
                                    mand_sd |= sdb
                                    break
                self.mand_self_destruct_mask = mand_sd

    def _multi_cuts_ok(self, done, keys):
        key_totals = self._key_totals
        key_tables = self._key_tables
        mand = self.mandatory_by_color
        cuts = self.disjoint_cuts
        for colors_tup, bmask, inside_ev_mask in self.multi_key_cuts:
            if done & bmask:
                continue
            spare_sum = 0
            outside_avail = 0
            masked_done = done | inside_ev_mask
            for c in colors_tup:
                tot_c = key_totals[c]
                tbl_c = key_tables[c]
                avail = keys[c] + (_remaining_sum(tot_c, tbl_c, done) if tot_c else 0)
                need = (mand[c] & ~done).bit_count()
                for cut_mask in cuts[c]:
                    if not (done & cut_mask):
                        need += 1
                if avail < need:
                    return False
                spare_sum += avail - need
                outside_avail += keys[c] + (_remaining_sum(tot_c, tbl_c, masked_done) if tot_c else 0)
            if spare_sum < 1 or outside_avail < 1:
                return False
        return True

    def rem_gold(self, done):
        if not self._gold_total:
            return 0
        return _remaining_sum(self._gold_total, self._gold_tables, done)

    def min_buyable_key_gold(self, state):
        if self.relaxed_keys or not self._buyable_gold_key_specs:
            return 0
        done = state.done
        keys = state.keys
        need_gold = 0
        for c, mand_c, cuts_c, total_c, tables_c, unit_price in self._buyable_gold_key_specs:
            need = (mand_c & ~done).bit_count()
            if cuts_c:
                for cut_mask in cuts_c:
                    if not (done & cut_mask):
                        need += 1
            if keys[c] >= need:
                continue
            avail = keys[c] + (_remaining_sum(total_c, tables_c, done) if total_c else 0)
            if avail < need:
                need_gold += (need - avail) * unit_price
        return need_gold

    def gold_feasible_for_keys(self, state):
        need_gold = self.min_buyable_key_gold(state)
        if need_gold <= 0:
            return True
        cur_gold = getattr(state, "gold", 0)
        if cur_gold >= need_gold:
            return True
        return cur_gold + self.rem_gold(state.done) >= need_gold

    def keys_feasible(self, state):
        """Fast exact key-feasibility check (equivalent to keys_spare(state) is not None)."""
        if self.relaxed_keys or (
            not self._check_key_specs and not self.multi_key_cuts and not self._buyable_gold_key_specs
        ):
            return True
        done = state.done
        keys = state.keys
        for c, mand_c, cuts_c, total_c, tables_c in self._check_key_specs:
            need = (mand_c & ~done).bit_count()
            if cuts_c:
                for cut_mask in cuts_c:
                    if not (done & cut_mask):
                        need += 1
            if keys[c] >= need:
                continue
            avail = keys[c] + (_remaining_sum(total_c, tables_c, done) if total_c else 0)
            if avail < need:
                return False
        if self.multi_key_cuts and not self._multi_cuts_ok(done, keys):
            return False
        if self._buyable_gold_key_specs and not self.gold_feasible_for_keys(state):
            return False
        if self.mandatory_key_mask:
            rem_mk = self.mandatory_key_mask & ~done
            if rem_mk:
                ever_c = getattr(self, "group_ever_contacts", None)
                if ever_c is not None and state.at in self._parts:
                    if (ever_c[self._parts[state.at]] & rem_mk) != rem_mk:
                        return False
        return True

    def keys_spare(self, state):
        """Return tuple of spare keys per color, or None if infeasible."""
        if self.relaxed_keys:
            return state.keys
        spares = []
        done = state.done
        keys = state.keys
        key_totals = self._key_totals
        key_tables = self._key_tables
        mand = self.mandatory_by_color
        cuts = self.disjoint_cuts
        buyable = self.buyable_key_colors
        for c in range(self.num_keys):
            total_c = key_totals[c]
            avail = keys[c] + (_remaining_sum(total_c, key_tables[c], done) if total_c else 0)
            need = (mand[c] & ~done).bit_count()
            for cut_mask in cuts[c]:
                if not (done & cut_mask):
                    need += 1
            spare = avail - need
            if spare < 0:
                if c in buyable:
                    spare = 0
                else:
                    return None
            spares.append(spare)
        if self.multi_key_cuts and not self._multi_cuts_ok(done, keys):
            return None
        if self._buyable_gold_key_specs and not self.gold_feasible_for_keys(state):
            return None
        return tuple(spares)

    def is_unlocking(self, done, visited_groups, contact_mask, idx):
        """True if resolving event idx can expand visited cells or reveal contacts."""
        bit = 1 << idx
        if bit & (self.tower.sentries | self.toll_mask | self.prereq_sources):
            return True
        g = self.event_group[idx]
        if g < 0:
            return False
        if self._edges[g] & ~visited_groups:
            return True
        if self.has_shops:
            gsm = self.group_shop_mask[g]
            while gsm:
                sbit = gsm & -gsm
                gsm ^= sbit
                if not self.is_shop_avail(visited_groups, done, sbit.bit_length() - 1):
                    return True
        return bool(self.group_contact_mask[g] & ~(done | contact_mask))

    def scarce_key_strata(self):
        """Return list of (label, allowed_doors_set) for scarce-key stratification."""
        for c in range(self.num_keys):
            opts = self.optional_doors_by_color[c]
            if self.initial_spare[c] == 1 and 2 <= len(opts) <= 6:
                all_doors = set(self.door_indices)
                opt_set = set(opts)
                strata = []
                for d in opts:
                    e = self.tower.events[d]
                    strata.append((
                        f"color{c}_opt_Map{e.at[0]}E{e.id}",
                        (all_doors - opt_set) | {d},
                    ))
                strata.append((f"color{c}_no_opt", all_doors - opt_set))
                return strata
        return []

    def goal_distance_table(self):
        """Return cached (dist_tiers, init_dist, max_dist) by backward 0-1 BFS to boss."""
        cached = getattr(self, "_goal_dist_cache", None)
        if cached is not None:
            return cached
        edges = getattr(self, "_edges", ())
        boss_idx = getattr(self, "boss_index", None)
        gcm = getattr(self, "group_contact_mask", ())
        if not edges or not gcm or boss_idx is None:
            res = ((), 0, 0)
            self._goal_dist_cache = res
            return res

        n_groups = len(edges)
        group_is_work = [0] * n_groups
        work_mask = getattr(self, "work_mask", 0)
        block_bits = getattr(self, "event_block_bit", ())
        for idx, bmask in enumerate(block_bits):
            if work_mask & (1 << idx):
                m = bmask
                while m:
                    gb = m & -m
                    m ^= gb
                    group_is_work[gb.bit_length() - 1] = 1

        rev_adj = [[] for _ in range(n_groups)]
        for u, mask in enumerate(edges):
            m = mask
            while m:
                gb = m & -m
                m ^= gb
                rev_adj[gb.bit_length() - 1].append(u)

        boss_bit = 1 << boss_idx
        boss_groups = [g for g in range(n_groups) if gcm[g] & boss_bit]
        inf = 10**9
        dist = [inf] * n_groups
        dq = deque(boss_groups)
        for g in boss_groups:
            dist[g] = 0
        while dq:
            v = dq.popleft()
            dv = dist[v]
            w = group_is_work[v]
            for u in rev_adj[v]:
                nd = dv + w
                if nd < dist[u]:
                    dist[u] = nd
                    (dq.appendleft if w == 0 else dq.append)(u)

        by_d = {}
        for g, d in enumerate(dist):
            if d < inf:
                by_d[d] = by_d.get(d, 0) | (1 << g)
        dist_tiers = tuple(sorted(by_d.items()))
        max_d = dist_tiers[-1][0] if dist_tiers else 0
        vis0 = self.init_reach(self.tower.initial.done, self.tower.initial.at)[0]
        d0 = _min_goal_dist(vis0, dist_tiers, max_d + 1)
        res = (dist_tiers, d0, max_d)
        self._goal_dist_cache = res
        return res


def _min_goal_dist(vis, dist_tiers, fallback_d):
    """Return minimum work-barrier distance to boss among visited groups."""
    for d, mask in dist_tiers:
        if vis & mask:
            return d
    return fallback_d


def _shop_balance(state, currency):
    return getattr(state, currency, 0)


def _smooth_stat_priority(
    analysis,
    atk_mult=1.0,
    def_mult=1.0,
    ward_mult=1.0,
    key_weight=0.0,
    *,
    scale_phase=False,
    prescale_gamma=0.0,
):
    """Smooth breakable-stat priority avoiding 1/x strike and unbreakable-boss cliffs."""
    tower = analysis.tower
    fa, fd, fw = getattr(analysis, "heur_final_stats", analysis.final_stats)
    ia = tower.initial.attack
    id_ = tower.initial.defense
    use_ward = getattr(analysis, "use_ward", False)
    iw = tower.initial.ward if use_ward else 0
    blend = DynamicHeuristic(analysis, key_scale=0.0)._fast_blend_loss

    aw = dw = ww = 0.0
    for mt in analysis.monster_types:
        cnt = mt.mask.bit_count()
        m_def = mt.value[2]
        ea = max(ia + 0.55 * (fa - ia), m_def + max(3.0, 0.45 * max(fa - m_def, 1)))
        ed = id_ + 0.55 * (fd - id_)
        ew = (iw + 0.55 * (fw - iw)) if use_ward else 0.0
        l0 = blend(mt.value, ea, ed, ew)
        if l0 <= 0.0:
            continue
        da = max(0.0, l0 - blend(mt.value, ea + 1.0, ed, ew))
        dd = max(0.0, l0 - blend(mt.value, ea, ed + 1.0, ew))
        if dd > 0.0:
            da = min(da, 2.5 * dd)
        aw += cnt * da
        dw += cnt * dd
        if use_ward:
            ww += cnt * max(0.0, l0 - blend(mt.value, ea, ed, ew + 1.0))

    boss_ev = tower.events[analysis.boss_index]
    if boss_ev.kind == "monster":
        bval = analysis.boss_eval_value
        ea = max(float(fa), bval[2] + 2.0)
        bw = float(fw) if use_ward else 0.0
        l0 = blend(bval, ea, float(fd), bw)
        da = max(0.0, l0 - blend(bval, ea + 1.0, float(fd), bw))
        dd = max(0.0, l0 - blend(bval, ea, float(fd) + 1.0, bw))
        if dd > 0.0:
            da = min(da, 2.5 * dd)
        aw += da
        dw += dd
        if use_ward:
            b_dw = l0 - blend(bval, ea, float(fd), bw + 1.0)
            ww += b_dw if b_dw < 0.0 else b_dw

    aw = aw * 0.30 * atk_mult
    dw = dw * 0.30 * def_mult
    ww = (ww * ward_mult) if ww < 0.0 else (ww * 0.30 * ward_mult)
    avg_ad = 0.5 * (aw + dw)
    if avg_ad > 0.0:
        aw = 0.5 * aw + 0.5 * avg_ad * atk_mult
        dw = 0.5 * dw + 0.5 * avg_ad * def_mult

    ever_c = getattr(analysis, "group_ever_contacts", None)
    parts_map = getattr(analysis, "_parts", None)
    w_heal = getattr(tower, "wand_heal", 0)
    win_wand = getattr(tower, "win_wand_bonus", 0)
    if w_heal > 0:
        if win_wand > w_heal:
            w_unit = min(float(win_wand), max(w_heal * 1.08, avg_ad * 12.0 + w_heal * 50.0))
        else:
            w_unit = float(w_heal)
    else:
        w_unit = 0.0

    uses_hat = bool(getattr(tower, "uses_hatred_state", False))
    hat_halve = bool(getattr(tower, "hatred_halve", False))
    mand_hat_mask = (analysis.mandatory_monsters | analysis.boss_mask) & getattr(tower, "hatred_mask", 0)
    opt_hat_mask = getattr(tower, "hatred_mask", 0) & ~mand_hat_mask
    msd_mask = getattr(analysis, "mand_self_destruct_mask", 0) if getattr(analysis, "uses_s2_spatial", False) else 0
    msd_floors = (
        frozenset(
            tower.events[i].at[0]
            for i in range(len(tower.events))
            if (msd_mask & (1 << i)) and isinstance(tower.events[i].at, tuple)
        )
        if msd_mask
        else frozenset()
    )
    s2_haz = bool(
        getattr(analysis, "uses_s2_spatial", False)
        and (getattr(tower, "has_any_hazards", False) or getattr(tower, "cell_hazards", None))
        and (getattr(tower, "uses_dynamic_walk", False) or getattr(analysis, "has_hp_punish", False))
    )
    mkey_mask = getattr(analysis, "mandatory_key_mask", 0) if s2_haz else 0
    s2_sc_mask = getattr(analysis, "scale_mask", 0) if getattr(analysis, "uses_s2_spatial", False) else 0
    s2_hp_scales = (
        s2_hp_scale_factors(tower, s2_sc_mask)
        if (s2_sc_mask and prescale_gamma > 0.0)
        else ()
    )
    s2_vamp_mask = getattr(analysis, "vampire_mask", 0) if s2_hp_scales else 0
    s2_sen_mask = getattr(tower, "sentries", 0) if getattr(analysis, "uses_s2_spatial", False) else 0
    sen_unit = 3.5 * max(avg_ad, 500.0) if s2_sen_mask else 0.0
    scale_guard_by_color = [0] * len(tower.initial.keys)
    if s2_sc_mask:
        for di in getattr(analysis, "door_indices", ()):
            dg = analysis.event_group[di]
            dc = tower.events[di].value
            if dg >= 0 and isinstance(dc, int) and 0 <= dc < len(scale_guard_by_color):
                if analysis.group_contact_mask[dg] & s2_sc_mask:
                    scale_guard_by_color[dc] |= 1 << di
    scale_guard_by_color = tuple(scale_guard_by_color)
    use_unlocked_pot = bool(
        s2_haz
        and key_weight > 0.0
        and hasattr(analysis, "unlocked_potions")
    )
    # Generic scarcity opportunity-cost valuation for bombs and consumable spatial tools.
    bomb_targets = ()
    top_bomb_loss = 0.0
    if getattr(tower, "uses_bomb_state", False) and getattr(tower, "bombable_mask", 0):
        ref_hp_b = max(int(tower.initial.hp), 1000)
        ma_b = int(ia + 0.55 * (fa - ia))
        md_b = int(id_ + 0.55 * (fd - id_))
        mw_b = int(iw + 0.55 * (fw - iw)) if use_ward else 0
        bm_mask = tower.bombable_mask
        b_list = []
        tot_bombs_avail = int(getattr(tower.initial, "bombs", 0))
        for i_ev, ev_b in enumerate(tower.events):
            if ev_b.kind == "bomb":
                tot_bombs_avail += int(ev_b.value)
            elif ev_b.kind == "monster" and (bm_mask & (1 << i_ev)):
                bl_b = _tower_battle_loss(tower, ev_b.value, ma_b, md_b, mw_b, ref_hp_b)
                if bl_b is None:
                    bl_b = max(float(ref_hp_b), avg_ad * 6.0)
                else:
                    bl_b = float(bl_b)
                if bl_b > 0.0:
                    b_list.append((bl_b, 1 << i_ev))
        if b_list:
            b_list.sort(key=lambda x: x[0], reverse=True)
            cap_b = max(8, min(len(b_list), tot_bombs_avail + 12))
            bomb_targets = tuple(b_list[:cap_b])
            top_k = bomb_targets[: min(3, len(bomb_targets))]
            top_bomb_loss = sum(x[0] for x in top_k) / len(top_k)

    tool_val_specs = ()
    if getattr(tower, "uses_spatial_tools", False) and getattr(tower, "spatial_tool_by_slot", None):
        tv_list = []
        base_tool_unit = max(0.55 * avg_ad, 0.35 * top_bomb_loss, 40.0)
        br_by_filter = getattr(tower, "breakable_by_filter", None) or {}
        for sp_slot, sp_spec in tower.spatial_tool_by_slot.items():
            if getattr(sp_spec, "reusable", False):
                continue
            sp_scope = getattr(sp_spec, "scope", None)
            if sp_scope is not None:
                t_mask = br_by_filter.get(sp_spec.target_filter, 0)
                t_unit = (1.6 * base_tool_unit) if sp_scope == "FLOOR_ALL" else base_tool_unit
                tv_list.append((sp_slot, t_unit, t_mask))
            elif hasattr(sp_spec, "door_color"):
                dc = sp_spec.door_color
                t_mask = analysis.doors_by_color[dc] if 0 <= dc < len(analysis.doors_by_color) else 0
                t_unit = max(1.2 * avg_ad, 90.0)
                tv_list.append((sp_slot, t_unit, t_mask))
            elif hasattr(sp_spec, "mode") or hasattr(sp_spec, "distance"):
                tv_list.append((sp_slot, base_tool_unit, 0))
        tool_val_specs = tuple(tv_list)

    def _priority(node, spares):
        s = node.state
        rem_hp_mult = s2_remaining_hp_mult(s.done, s2_hp_scales) if s2_hp_scales else 1.0
        rem_p = analysis.rem_potions(s.done)
        at_in_scc = True
        bv_p = scc_p = None
        unlk_p = 0
        l_val = 0.0
        if use_unlocked_pot:
            unlk_p = analysis.unlocked_potions(s.done, s.at)
            eff_ever_p = rem_p
            if ever_c is not None and parts_map is not None and s.at in parts_map:
                eff_ever_p -= analysis.rem_potions(s.done | ever_c[parts_map[s.at]])
            locked_p = max(0, eff_ever_p - unlk_p)
            if locked_p > 0:
                tot_rd = 0
                tot_ak = 0
                for c_k in range(len(s.keys)):
                    rd_c = (analysis.doors_by_color[c_k] & ~s.done).bit_count()
                    if rd_c:
                        tot_rd += rd_c
                        tot_ak += min(rd_c, s.keys[c_k] + analysis.rem_keys(s.done, c_k))
                l_frac = (0.40 * tot_ak / tot_rd) if tot_rd > 0 else 0.0
                l_val = l_frac * locked_p
            if scale_phase and s2_sc_mask and getattr(analysis, "has_hp_punish", False) and (s.done & s2_sc_mask) != s2_sc_mask:
                bv_p, scc_p, at_in_scc = analysis.scale_scc_info(s.done, s.at)
                bv_p = min(unlk_p, bv_p)
                scc_p = min(bv_p, scc_p)
                rem_p = scc_p + 0.86 * (bv_p - scc_p) + 0.72 * (unlk_p - bv_p) + l_val
            else:
                rem_p = unlk_p + l_val
        elif ever_c is not None and parts_map is not None and s.at in parts_map:
            rem_p -= analysis.rem_potions(s.done | ever_c[parts_map[s.at]])
        if msd_mask:
            if msd_mask & ~s.done:
                eff_hp = s.hp if s.hp <= 450 else (450.0 + 0.05 * (s.hp - 450))
            else:
                eff_hp = s.hp + 450.0
        else:
            eff_hp = s.hp if at_in_scc else (0.72 * s.hp)
        if rem_hp_mult > 1.0:
            hp_term, pot_term = s2_prescale_hp_terms(
                eff_hp,
                unlk_p if use_unlocked_pot else rem_p,
                l_val if use_unlocked_pot else 0.0,
                rem_hp_mult,
                scale_phase=scale_phase,
                has_live_vamp=bool(s2_vamp_mask and (s.done & s2_vamp_mask) != s2_vamp_mask),
                bv_p=bv_p,
                scc_p=scc_p,
                gamma=prescale_gamma,
            )
            val = hp_term + pot_term + aw * s.attack + dw * s.defense
        else:
            val = eff_hp + rem_p + aw * s.attack + dw * s.defense
        if mkey_mask:
            val += 250.0 * (s.done & mkey_mask).bit_count()
        if s2_sen_mask and (s.done & s2_sc_mask) == s2_sc_mask:
            val += sen_unit * (s.done & s2_sen_mask).bit_count()
        if uses_hat:
            cur_hat = getattr(s, "hatred", 0)
            if cur_hat > 0:
                rh = (mand_hat_mask & ~s.done).bit_count() + min(2, (opt_hat_mask & ~s.done).bit_count() // 8)
                if rh > 0:
                    hat_m = (
                        s2_prescale_hatred_mult(rem_hp_mult, hat_gamma=prescale_gamma)
                        if rem_hp_mult > 1.0
                        else 1.0
                    )
                    val -= cur_hat * hat_m * ((2.0 - 0.5 ** (rh - 1)) if hat_halve else rh)
        if w_unit > 0.0:
            val += getattr(s, "wands", 0) * w_unit
        if use_ward:
            val += ww * s.ward
        if bomb_targets or tool_val_specs:
            bomb_hp_mult = (rem_hp_mult ** (0.50 * prescale_gamma)) if (rem_hp_mult > 1.0 and prescale_gamma > 0.0) else 1.0
            tool_hp_mult = (rem_hp_mult ** (0.25 * prescale_gamma)) if (rem_hp_mult > 1.0 and prescale_gamma > 0.0) else 1.0
            cur_b_inv = getattr(s, "bombs", 0)
            if cur_b_inv > 0 and bomb_targets:
                b_sum = 0.0
                b_cnt = 0
                s_done = s.done
                for b_loss, b_bit in bomb_targets:
                    if not (s_done & b_bit):
                        b_sum += b_loss
                        b_cnt += 1
                        if b_cnt >= cur_b_inv:
                            break
                if b_sum > 0.0:
                    val += 0.65 * b_sum * bomb_hp_mult
            if tool_val_specs:
                cur_t_inv = getattr(s, "tools", ())
                if cur_t_inv:
                    s_done = s.done
                    for sp_slot, t_unit, t_mask in tool_val_specs:
                        if sp_slot < len(cur_t_inv):
                            qty_t = cur_t_inv[sp_slot]
                            if qty_t > 0:
                                if t_mask:
                                    rem_t = (t_mask & ~s_done).bit_count()
                                    eff_q = qty_t if qty_t < rem_t else rem_t
                                else:
                                    eff_q = qty_t
                                if eff_q > 0:
                                    val += eff_q * t_unit * tool_hp_mult
        if key_weight > 0.0 and avg_ad > 0.0:
            for c, cnt in enumerate(s.keys):
                c_mult = (1.0 if c == 0 else (1.75 if c == 1 else 3.0)) if s2_haz else 1.0
                if s2_haz:
                    credit_mask = analysis.mandatory_by_color[c] | scale_guard_by_color[c]
                    if credit_mask:
                        mand_open = (credit_mask & s.done).bit_count()
                        if mand_open:
                            val += key_weight * c_mult * avg_ad * mand_open
                if cnt > 0:
                    rem_doors = (analysis.doors_by_color[c] & ~s.done).bit_count()
                    if rem_doors:
                        val += key_weight * c_mult * avg_ad * min(cnt, rem_doors)
        return val

    _priority._rust_heur_spec = (
        "smooth_stat",
        float(atk_mult),
        float(def_mult),
        float(ward_mult),
        float(key_weight),
    )
    return _priority


def _shop_exchange_priority(
    analysis,
    atk_mult=1.8,
    def_mult=0.75,
    key_cost_scale=0.0,
    gold_mult=1.0,
    horizon_decay=False,
    concave_beta=0.0,
    concave_ratio=0.0,
    marginal_brake=False,
):
    """Rank shop candidates in HP equivalents, favoring stats and shop-priced keys."""
    hp_rates = {
        currency: getattr(analysis, f"best_hp_per_{currency}", 0.0)
        for currency in ("gold", "xp", "lp")
    }
    counts = getattr(analysis.tower.initial, "shop_counts", ())
    exchange_rates = {stat: [] for stat in ("attack", "defense", "ward")}
    num_keys = len(getattr(getattr(getattr(analysis, "tower", None), "initial", None), "keys", ()))
    key_weights = [50.0] * num_keys
    for shop in getattr(analysis, "shops", ()):
        hp_rate = hp_rates.get(shop.currency, 0.0)
        if hp_rate <= 0:
            continue
        for index, option in enumerate(shop.options):
            price = shop.price(index, counts)
            if price <= 0:
                continue
            net_hp_cost = max(1.0, hp_rate * price - getattr(option, "hp", 0))
            for stat, rates in exchange_rates.items():
                gain = getattr(option, stat, 0)
                if gain > 0:
                    rates.append(net_hp_cost / gain)
            if key_cost_scale > 0:
                for kc, kg in getattr(option, "keys", ()):
                    if 0 <= kc < num_keys and kg > 0:
                        key_weights[kc] = max(key_weights[kc], key_cost_scale * hp_rate * price / kg)

    atk_unit = min(exchange_rates["attack"], default=10.0)
    def_unit = min(exchange_rates["defense"], default=10.0)
    ward_unit = min(exchange_rates["ward"], default=10.0)
    if any(r > 0 for r in hp_rates.values()):
        for currency in ("gold", "xp", "lp"):
            has_pure_hp_opt = any(
                shop.currency == currency
                and any(
                    getattr(option, "hp", 0) > 0
                    and getattr(option, "attack", 0) == 0
                    and getattr(option, "defense", 0) == 0
                    and getattr(option, "ward", 0) == 0
                    and not getattr(option, "keys", ())
                    for option in shop.options
                )
                for shop in getattr(analysis, "shops", ())
            )
            if hp_rates[currency] > 0 and has_pure_hp_opt:
                continue
            best_implied = 0.0
            for shop in getattr(analysis, "shops", ()):
                if shop.currency != currency:
                    continue
                for index, option in enumerate(shop.options):
                    if getattr(option, "keys", ()):
                        continue
                    price = shop.price(index, counts)
                    if price <= 0:
                        continue
                    val = (
                        getattr(option, "hp", 0)
                        + getattr(option, "attack", 0) * (atk_mult * atk_unit)
                        + getattr(option, "defense", 0) * (def_mult * def_unit)
                        + getattr(option, "ward", 0) * (0.5 * ward_unit)
                    )
                    best_implied = max(best_implied, val / price)
            if best_implied > 0:
                hp_rates[currency] = max(hp_rates[currency], best_implied * 0.95)
    elif key_cost_scale > 0:
        min_key_price = {}
        min_color_price = {}
        for shop in getattr(analysis, "shops", ()):
            if shop.currency not in hp_rates:
                continue
            for index, option in enumerate(shop.options):
                opt_keys = getattr(option, "keys", ())
                if not opt_keys:
                    continue
                price = shop.price(index, counts)
                if price <= 0:
                    continue
                for kc, kg in opt_keys:
                    if 0 <= kc < num_keys and kg > 0:
                        unit = price / kg
                        cur_best = min_key_price.get(shop.currency)
                        if cur_best is None or unit < cur_best:
                            min_key_price[shop.currency] = unit
                        col_best = min_color_price.get(kc)
                        if col_best is None or unit < col_best[0]:
                            min_color_price[kc] = (unit, shop.currency)
        if min_key_price:
            base_key_hp = 30.0
            for currency, min_price in min_key_price.items():
                hp_rates[currency] = base_key_hp / min_price
            for kc, (unit, currency) in min_color_price.items():
                key_weights[kc] = key_cost_scale * hp_rates[currency] * unit
            if not exchange_rates["attack"]:
                atk_unit = 15.0
            if not exchange_rates["defense"]:
                def_unit = 15.0
    if key_cost_scale > 1.0 and any(r > 0 for r in hp_rates.values()):
        scarce_unbuyable = getattr(analysis, "unbuyable_scarce_keys", ())
        if scarce_unbuyable:
            stat_anchor = max(atk_unit, def_unit)
            init_keys = analysis.tower.initial.keys
            for c in scarce_unbuyable:
                if 0 <= c < num_keys:
                    dc = analysis.doors_by_color[c].bit_count()
                    ac = init_keys[c] + analysis.rem_keys(0, c)
                    scarcity = min(dc / max(ac, 1), 3.0)
                    key_weights[c] = max(key_weights[c], key_cost_scale * stat_anchor * scarcity)

    attack_weight = atk_mult * atk_unit
    defense_weight = def_mult * def_unit
    ward_weight = 0.5 * ward_unit
    gold_rate = hp_rates["gold"] * gold_mult
    xp_rate = hp_rates["xp"]
    lp_rate = hp_rates["lp"]
    key_weights_t = tuple(key_weights)
    if num_keys == 4:
        kw0, kw1, kw2, kw3 = key_weights_t
    else:
        kw0 = kw1 = kw2 = kw3 = 50.0

    esc_hp = {}
    for sh in getattr(analysis, "shops", ()):
        cur = sh.currency
        if hp_rates.get(cur, 0.0) <= 0:
            continue
        pricing = getattr(sh, "pricing", ())
        if getattr(sh, "counter_id", -1) < 0 or not pricing:
            continue
        if pricing[0] == "square":
            if len(pricing) < 2 or pricing[1] <= 0:
                continue
        elif len(pricing) < 3 or pricing[2] <= 0:
            continue
        for oi, opt in enumerate(sh.options):
            if (
                getattr(opt, "cost", None) is None
                and getattr(opt, "hp", 0) > 0
                and getattr(opt, "attack", 0) == 0
                and getattr(opt, "defense", 0) == 0
                and getattr(opt, "ward", 0) == 0
                and not getattr(opt, "keys", ())
            ):
                esc_hp.setdefault(cur, []).append((sh, oi, opt.hp))
    esc_items = tuple(
        (cur, hp_rates[cur], tuple(opts))
        for cur, opts in esc_hp.items()
    )

    has_extra_keys = len(getattr(getattr(getattr(analysis, "tower", None), "initial", None), "keys", ())) > 4
    tw_h = getattr(analysis, "total_work", 0) if horizon_decay else 0
    work_mask_h = getattr(analysis, "work_mask", 0)
    tower_h = getattr(analysis, "tower", None)
    b_idx_h = getattr(analysis, "boss_index", None)
    boss_is_monster_h = (
        b_idx_h is not None
        and tower_h is not None
        and b_idx_h < len(tower_h.events)
        and tower_h.events[b_idx_h].kind == "monster"
    )
    c_beta = min(max(float(concave_beta), 0.0), 1.0)
    c_ratio = max(float(concave_ratio), 0.0)
    use_concave = c_beta > 0.0 and c_ratio > 0.0
    c_r2 = c_ratio * c_ratio
    c_norm = (1.0 + c_ratio) * (1.0 + c_ratio)
    guard_idx_h = b_idx_h if boss_is_monster_h else None
    if guard_idx_h is None and horizon_decay and use_concave and tower_h is not None:
        mm = getattr(analysis, "mandatory_monsters", 0)
        best_g = None
        while mm:
            lsb = mm & -mm
            idx_m = lsb.bit_length() - 1
            mm ^= lsb
            if idx_m < len(tower_h.events) and tower_h.events[idx_m].kind == "monster":
                ev_m = tower_h.events[idx_m].value
                g_key = (ev_m[2], ev_m[1], ev_m[0], idx_m)
                if best_g is None or g_key > best_g:
                    best_g = g_key
        if best_g is not None:
            guard_idx_h = best_g[3]
    b_bit_h = (1 << guard_idx_h) if guard_idx_h is not None else 0
    mb_scales = ()
    mb_mts = ()
    if marginal_brake and tower_h is not None:
        mb_scales = tuple(
            (1 << ei, float(ev.value[0]) / float(ev.value[1]))
            for ei, ev in enumerate(tower_h.events)
            if ev.kind == "scale"
            and isinstance(ev.value, tuple)
            and len(ev.value) >= 2
            and ev.value[1] > 0
            and ev.value[0] > ev.value[1]
        )
        mand_m_h = getattr(analysis, "mandatory_monsters", 0)
        mb_mts = tuple(
            (mt.value, mt.mask, mt.mask.bit_count(), 1.0 if (mand_m_h & mt.mask) else 0.35)
            for mt in getattr(analysis, "monster_types", ())
        )

    def priority(node, _spares):
        state = node.state
        keys = state.keys
        if key_cost_scale > 0:
            if num_keys == 4:
                key_score = keys[0] * kw0 + keys[1] * kw1 + keys[2] * kw2 + keys[3] * kw3
            else:
                key_score = sum(k * w for k, w in zip(keys, key_weights_t))
        else:
            key_score = 50 * sum(keys)
        eff_atk_w = attack_weight
        eff_def_w = defense_weight
        boss_pen = 0.0
        if tw_h > 0:
            dw = min((state.done & work_mask_h).bit_count(), tw_h)
            rem_frac = (tw_h - dw) / tw_h
            if rem_frac < 0.35:
                t = (0.35 - rem_frac) / 0.35
                decay = 1.0 - 0.85 * t
                eff_atk_w = attack_weight * decay
                eff_def_w = defense_weight * decay
                if guard_idx_h is not None and not (state.done & b_bit_h):
                    enemy_b = (
                        tower_h.effective_enemy(guard_idx_h, state.done)
                        if (tower_h.enemy_mutations or getattr(tower_h, "conditional_enemy_mutations", None))
                        else tower_h.events[guard_idx_h].value
                    )
                    bl = _tower_battle_loss(
                        tower_h, enemy_b, state.attack, state.defense, state.ward, state.hp
                    )
                    if bl is not None:
                        raw_pen = float(max(min(bl, 150000), 0))
                    else:
                        raw_pen = 150000.0 + float(max(enemy_b[2] + 1 - state.attack, 0)) * 500.0
                    boss_pen = (t * t) * raw_pen
        if marginal_brake and tower_h is not None:
            rem_hp_mult = 1.0
            for sbit, sm in mb_scales:
                if not (state.done & sbit):
                    rem_hp_mult *= sm
            if rem_hp_mult > 8.0:
                rem_hp_mult = 8.0
            ref_hp = max(state.hp, 1000)
            marg_atk = 0.0
            marg_def = 0.0
            rem_weight = 0.0
            unbreak_cnt = 0
            for enemy_v, mt_mask, mt_tot, mt_w in mb_mts:
                done_c = (mt_mask & state.done).bit_count()
                rem_c = mt_tot - done_c
                if rem_c <= 0:
                    continue
                eff_w = mt_w * float(rem_c)
                rem_weight += eff_w
                bl0 = _tower_battle_loss(
                    tower_h, enemy_v, state.attack, state.defense, state.ward, ref_hp
                )
                if bl0 is None:
                    unbreak_cnt += rem_c
                    marg_atk += eff_w * (atk_unit * rem_hp_mult * 1.5)
                elif bl0 > 0:
                    bla = _tower_battle_loss(
                        tower_h, enemy_v, state.attack + 1, state.defense, state.ward, ref_hp
                    )
                    if bla is not None and bla < bl0:
                        marg_atk += eff_w * float(bl0 - bla)
                    bld = _tower_battle_loss(
                        tower_h, enemy_v, state.attack, state.defense + 1, state.ward, ref_hp
                    )
                    if bld is not None and bld < bl0:
                        marg_def += eff_w * float(bl0 - bld)
            if rem_weight == 0.0:
                eff_atk_w = 0.0
                eff_def_w = 0.0
            else:
                atk_thresh = max(atk_unit * rem_hp_mult, 1.0)
                def_thresh = max(def_unit * rem_hp_mult, 1.0)
                atk_dyn = min(max(marg_atk / atk_thresh, 0.12), 1.35)
                if unbreak_cnt > 0 and atk_dyn < 1.0:
                    atk_dyn = 1.0
                def_dyn = min(max(marg_def / def_thresh, 0.08), 1.35)
                eff_atk_w *= atk_dyn
                eff_def_w *= def_dyn
        if use_concave:
            a_f = max(float(state.attack), 1.0)
            d_f = max(float(state.defense), 1.0)
            g_ad = (c_norm * a_f * d_f) / (a_f + c_r2 * d_f)
            lin_ad = state.attack * eff_atk_w + state.defense * eff_def_w
            avg_w = 0.5 * (eff_atk_w + eff_def_w)
            stat_score = (1.0 - c_beta) * lin_ad + c_beta * avg_w * g_ad
        else:
            stat_score = state.attack * eff_atk_w + state.defense * eff_def_w
        score = (
            state.hp + _shop_balance(state, "gold") * gold_rate
            + _shop_balance(state, "lp") * lp_rate + _shop_balance(state, "xp") * xp_rate
            + stat_score
            + state.ward * ward_weight + key_score
        )
        if boss_pen > 0.0:
            score -= boss_pen
        if esc_items:
            sc = getattr(state, "shop_counts", ())
            for cur, base_rate, opts in esc_items:
                bal = _shop_balance(state, cur)
                if bal <= 0:
                    continue
                live_rate = 0.0
                for sh, oi, hp_gain in opts:
                    if len(sc) > sh.counter_id:
                        p = sh.price(oi, sc)
                        if p > 0:
                            r = hp_gain / p
                            if r > live_rate:
                                live_rate = r
                if 0.0 < live_rate < base_rate:
                    score += bal * (live_rate - base_rate)
        return score

    if marginal_brake:
        priority._rust_heur_spec = (
            "shop_exchange_marginal",
            float(atk_mult),
            float(def_mult),
            float(key_cost_scale),
            float(gold_mult),
            bool(horizon_decay),
            float(c_beta),
            float(c_ratio),
        )
    elif use_concave:
        priority._rust_heur_spec = (
            "shop_exchange_concave",
            float(atk_mult),
            float(def_mult),
            float(key_cost_scale),
            float(gold_mult),
            bool(horizon_decay),
            float(c_beta),
            float(c_ratio),
        )
    else:
        priority._rust_heur_spec = (
            "shop_exchange_horizon" if horizon_decay else "shop_exchange",
            float(atk_mult),
            float(def_mult),
            float(key_cost_scale),
            float(gold_mult),
        )
    return priority


def _max_ad_exchange_priority(
    analysis, atk_bias=0.0, key_val_scale=1.10, hp_frac=0.50, cash_discount=0.88
):
    """Scale-invariant heuristic for maximizing ATK+DEF (+HP survivability cushion)."""
    shops = getattr(analysis, "shops", ())
    init_counts = getattr(getattr(getattr(analysis, "tower", None), "initial", None), "shop_counts", ())
    best_ad_rate = {"gold": 0.0, "xp": 0.0, "lp": 0.0}
    for sh in shops:
        for oi, opt in enumerate(sh.options):
            if getattr(opt, "keys", ()):
                continue
            cost = sh.price(oi, init_counts)
            ad = getattr(opt, "attack", 0) + getattr(opt, "defense", 0)
            if cost > 0 and ad > 0:
                best_ad_rate[sh.currency] = max(best_ad_rate.get(sh.currency, 0.0), ad / cost)

    best_hp_rate = {
        "gold": getattr(analysis, "best_hp_per_gold", 0.0),
        "xp": getattr(analysis, "best_hp_per_xp", 0.0),
        "lp": getattr(analysis, "best_hp_per_lp", 0.0),
    }
    hp_to_ad = max(
        (best_ad_rate[cur] / best_hp_rate[cur] for cur in ("gold", "xp", "lp") if best_hp_rate[cur] > 0.0 and best_ad_rate[cur] > 0.0),
        default=0.0,
    )
    if hp_to_ad <= 0.0:
        hp_to_ad = 0.001
    hp_weight = hp_frac * hp_to_ad
    disc = cash_discount if cash_discount > 0.0 else 1.0

    num_keys = getattr(analysis, "num_keys", 4)
    key_ad_val = [1.0] * num_keys
    key_buy_ad_val = [0.0] * num_keys
    for c in range(num_keys):
        best_sell = 0.0
        best_buy = float("inf")
        for sh in shops:
            rate = best_ad_rate.get(sh.currency, 0.0)
            for oi, opt in enumerate(sh.options):
                ok = getattr(opt, "keys", ())
                if len(ok) != 1 or ok[0][0] != c:
                    continue
                q = ok[0][1]
                cost = sh.price(oi, init_counts)
                if cost < 0 and q < 0:
                    best_sell = max(best_sell, ((-cost) / (-q)) * rate)
                elif cost > 0 and q > 0:
                    best_buy = min(best_buy, (cost / q) * rate)
        base = best_sell if best_sell > 0.0 else (best_buy if best_buy < float("inf") else 1.0)
        key_ad_val[c] = base * key_val_scale
        if best_buy < float("inf"):
            key_buy_ad_val[c] = best_buy * 1.04

    r_gold = best_ad_rate["gold"] * disc
    r_xp = best_ad_rate["xp"] * disc
    r_lp = best_ad_rate["lp"] * disc
    atk_m = 1.0 + atk_bias
    def_m = 1.0 - atk_bias
    boss_ev = analysis.tower.events[analysis.boss_index]
    boss_atk_target = 0
    boss_def_target = 0
    if boss_ev.kind == "monster" and getattr(analysis, "boss_final_loss", 0) > 0:
        be = getattr(analysis, "boss_eval_value", boss_ev.value)
        boss_atk_target = be[2] + 1
        boss_def_target = be[1] if not be[5] else 0

    relaxed_keys = getattr(analysis, "relaxed_keys", False)
    mand_by_color = analysis.mandatory_by_color
    cuts_by_color = analysis.disjoint_cuts

    def priority(node, _spares):
        st = node.state
        s = (
            st.attack * atk_m
            + st.defense * def_m
            + _shop_balance(st, "gold") * r_gold
            + _shop_balance(st, "xp") * r_xp
            + _shop_balance(st, "lp") * r_lp
            + (st.hp + analysis.rem_leaf_potions(st.done)) * hp_weight
        )
        if boss_atk_target > 0 and boss_def_target > 0 and st.attack > boss_atk_target and st.defense < boss_def_target:
            s -= 0.05 * min(st.attack - boss_atk_target, boss_def_target - st.defense)
        keys = st.keys
        for c in range(min(num_keys, len(keys))):
            have = keys[c]
            if have <= 0:
                continue
            kv = key_ad_val[c]
            kv_buy = key_buy_ad_val[c]
            if not relaxed_keys and kv_buy > kv:
                rem_mand = (mand_by_color[c] & ~st.done).bit_count()
                for cut_mask in cuts_by_color[c]:
                    if not (st.done & cut_mask):
                        rem_mand += 1
                deficit = max(0, rem_mand - analysis.rem_keys(st.done, c))
                mand_held = min(have, deficit)
                spare_held = have - mand_held
                s += mand_held * kv_buy + spare_held * kv
            else:
                s += have * kv
        return s

    priority._rust_heur_spec = (
        "max_ad_exchange",
        float(atk_bias),
        float(key_val_scale),
        float(hp_frac),
        float(cash_discount),
    )
    return priority


def _has_shop_funds(analysis, state):
    return ((analysis.has_gold_shops and _shop_balance(state, "gold") > 0)
            or (analysis.has_xp_shops and state.xp > 0)
            or (getattr(analysis, "has_lp_shops", False) and _shop_balance(state, "lp") > 0))


def _max_shop_attack(shops, currency, budget, counts):
    """Upper-bound ATK with fractional purchases and independent option counters."""
    tiers = []
    for shop in shops:
        if shop.currency != currency:
            continue
        for oi, opt in enumerate(shop.options):
            if opt.attack <= 0:
                continue
            cost = shop.price(oi, counts)
            pr = shop.pricing
            if opt.cost is None and shop.counter_id >= 0 and pr:
                if pr[0] == "square":
                    pr_step = pr[1] if len(pr) > 1 else 0
                elif len(pr) >= 3:
                    pr_step = pr[2]
                else:
                    pr_step = 0
            else:
                pr_step = 0
            escalates = pr_step != 0
            if cost <= 0 or (escalates and pr_step < 0):
                return math.inf
            if cost <= budget:
                heappush(tiers, (-Fraction(opt.attack, cost), len(tiers), cost, 0,
                                 shop, oi, tuple(counts) if escalates else ()))

    remaining = budget
    attack = 0
    while tiers and remaining > 0:
        ratio, uid, cost, spent, shop, oi, counter = heappop(tiers)
        if remaining < cost:
            # The relaxed optimum can buy a fraction of the last tier.
            return attack + int(-ratio * remaining)
        gain = shop.options[oi].attack
        if not counter:
            purchases = remaining // cost
            attack += purchases * gain
            remaining -= purchases * cost
            if remaining and not tiers:
                break
            if remaining:
                return attack + int(-ratio * remaining)
            break
        attack += gain
        remaining -= cost
        next_counts = list(counter)
        next_counts[shop.counter_id] += 1
        next_cost = shop.price(oi, next_counts)
        if spent + cost + next_cost <= budget:
            heappush(tiers, (-Fraction(gain, next_cost), uid, next_cost, spent + cost,
                             shop, oi, tuple(next_counts)))
    return attack


def _max_equip_gain(tower, done_mask=0):
    """Return net (atk, def, ward) attainable across equipment slots via monotone upgrades."""
    init_equips = getattr(tower.initial, "equips", ())
    best = {}
    for idx, event in enumerate(tower.events):
        if (done_mask & (1 << idx)) or event.kind != "equip":
            continue
        slot, ea, ed, ew = event.value
        ca, cd, cw = init_equips[slot] if slot < len(init_equips) else (0, 0, 0)
        ba, bd, bw = best.get(slot, (ca, cd, cw))
        if ea > ba:
            ba = ea
        if ed > bd:
            bd = ed
        if ew > bw:
            bw = ew
        best[slot] = (ba, bd, bw)
    da = dd = dw = 0
    for slot, (ba, bd, bw) in best.items():
        ca, cd, cw = init_equips[slot] if slot < len(init_equips) else (0, 0, 0)
        da += max(0, ba - ca)
        dd += max(0, bd - cd)
        dw += max(0, bw - cw)
    return da, dd, dw


def validate_tower_health(tower, analysis=None) -> tuple[bool, str | None]:
    """Identify a disconnected goal, a dead opening, or insufficient attainable ATK."""
    if analysis is None:
        analysis = TowerAnalysis(tower)
    init = tower.initial
    _, contacts, _ = analysis.init_reach(analysis.all_events_mask & ~analysis.boss_mask, init.at)
    if not (contacts & analysis.boss_mask):
        return False, "goal_unreachable"

    node, vis, contacts, _ = collect_free(tower, analysis, Node(init), *analysis.init_reach(init.done, init.at))
    state = node.state
    actionable = False
    for idx, event in enumerate(tower.events):
        if not (contacts & ~state.done & (1 << idx)):
            continue
        if event.kind in ("monster", "door", "toll", "goal", "scale", "trade") or not getattr(analysis, "is_symmetric", True):
            origin = analysis.pick_origin(vis, idx)
            if origin is not None and tower.resolve(state, idx, origin) is not None:
                actionable = True
                break
    if not actionable:
        for si, shop in enumerate(analysis.shops):
            origin = analysis.pick_shop_origin(vis, si, state.at)
            if origin is not None and any(
                tower.resolve_shop(state, si, oi, origin) is not None
                for oi in range(len(shop.options))
            ):
                actionable = True
                break
    if not actionable:
        return False, "opening_deadlock"

    boss = tower.events[analysis.boss_index]
    if boss.kind == "monster":
        attack = init.attack
        gold = getattr(init, "gold", 0)
        xp = init.xp
        lp = getattr(init, "lp", 0)
        for idx, event in enumerate(tower.events):
            if init.done & (1 << idx) or idx == analysis.boss_index:
                continue
            if event.kind == "stat":
                pairs = (event.value,) if isinstance(event.value[0], int) else event.value
                attack += sum(gain for stat, gain in pairs if stat == 2 and gain > 0)
            elif event.kind == "monster":
                xp += max(0, event.value[3])
                if len(event.value) > 8:
                    gold += max(0, event.value[8])
            elif event.kind == "gold":
                gold += max(0, event.value)
            elif event.kind == "lp":
                lp += max(0, event.value)
            elif event.kind == "trade":
                attack += max(0, event.value[3])
        attack += _max_equip_gain(tower, done_mask=init.done)[0]
        # Allow both rank gains and full XP spending in this optimistic bound.
        rank_xp = xp
        for threshold, gain, _, _ in tower.growth[init.rank:]:
            if rank_xp < threshold:
                break
            rank_xp -= threshold
            attack += max(0, gain)
        counts = getattr(init, "shop_counts", ())
        attack += _max_shop_attack(analysis.shops, "gold", gold, counts)
        attack += _max_shop_attack(analysis.shops, "xp", xp, counts)
        attack += _max_shop_attack(analysis.shops, "lp", lp, counts)
        for event in tower.events:
            if event.kind == "scale" and event.value[2] > event.value[3]:
                attack = (attack * event.value[2]) // event.value[3]
        min_boss_def = min(
            [boss.value[2]]
            + [v[2] for _, v in getattr(tower, "enemy_mutations", {}).get(analysis.boss_index, ())]
        )
        if attack <= min_boss_def:
            return False, "boss_unbreakable"
    return True, None


class DynamicHeuristic:
    """Rank-aware tier heuristic with live damage sorting and smooth shadow key/gold pricing."""

    def __init__(
        self,
        analysis,
        gamma=1.4,
        key_scale=2.5,
        dyn_sort=True,
        opt_door_penalty=None,
        gold_discount=0.88,
        atk_pref=1.0,
    ):
        self.analysis = analysis
        self.gamma = gamma
        self.key_scale = key_scale
        self.dyn_sort = dyn_sort
        self.opt_door_penalty = opt_door_penalty
        self.gold_discount = gold_discount
        self.atk_pref = atk_pref
        self._use_ward = getattr(analysis, "use_ward", True)
        self._opt_door_masks = tuple(
            analysis.doors_by_color[c] & ~analysis.mandatory_by_color[c]
            for c in range(analysis.num_keys)
        )
        self._inv_sqrt = tuple([0.0] + [1.0 / math.sqrt(k) for k in range(1, 256)])
        diff = analysis.tower.difficulty
        self._diff_scale = 0.90 if diff == "easy" else (0.96 if diff == "normal" else 1.0)
        self._easy = diff == "easy"
        if analysis.has_shops:
            self._shop_reach_cache = {}
            total_m = max(sum(mt.mask.bit_count() for mt in analysis.monster_types), 1)
            seen = 0
            effs = []
            for mt in analysis.monster_types:
                cnt = mt.mask.bit_count()
                avg_pos = (seen + 0.5 * (cnt + 1)) / (total_m + 1)
                seen += cnt
                effs.append(avg_pos if gamma == 1.0 else (avg_pos ** gamma))
            self._shop_mt_eff = tuple(effs)
            self._shop_boss_eff = 0.90 if gamma == 1.0 else (0.90 ** gamma)
        else:
            self._shop_reach_cache = None
            self._shop_mt_eff = ()
            self._shop_boss_eff = 0.0
            self._reach_stat_cache = {}
            self._mand_mts = tuple(
                (idx, mt.mask)
                for idx, mt in enumerate(analysis.monster_types)
                if analysis.mandatory_monsters & mt.mask
            )
            self._req_m_total = max(analysis.req_monster_mask.bit_count(), 1)
            self._boss_is_monster = analysis.tower.events[analysis.boss_index].kind == "monster"
        self._rust_heur_spec = (
            "dynamic",
            float(gamma),
            float(key_scale),
            bool(dyn_sort),
            tuple(float(x) for x in opt_door_penalty) if opt_door_penalty is not None else None,
            float(gold_discount),
            float(atk_pref),
        )

    @staticmethod
    def _eval_blend_loss(val, ea, ed, ew, use_ward, easy, diff_scale):
        """Interpolate combat loss for monster tuples including :512/:9900/:9920."""
        if len(val) >= 8:
            hp, e_atk, e_def, _, first, magic, hits, solid_gap = val[:8]
            extra = val[9] if len(val) > 9 else None
        else:
            hp, e_atk, e_def, _, first, magic, hits = val
            solid_gap = 0
            extra = None
        is_bool_magic = isinstance(magic, bool)

        def _eval(a, d, w):
            eff_w = w if use_ward else 0
            w_eval = eff_w + (eff_w // 2) if easy else eff_w
            strike = a - e_def
            breakable = strike > 0
            if breakable:
                if solid_gap > 0 and strike > solid_gap:
                    strike = solid_gap
                if easy:
                    strike = int(strike * 1.12)
                hero_turns = (hp - 1) // strike + 1
                hits_taken = hero_turns - 1 + first
            else:
                hero_turns = hp
                hits_taken = hp - 1 + first
            def_eff = (0 if magic else d) if is_bool_magic else (d - int(d * magic))
            if extra:
                break_armor = extra[0] if len(extra) > 0 else 0.0
                counter_ratio = extra[1] if len(extra) > 1 else 0.0
                counter_mode = extra[2] if len(extra) > 2 else 0
                purge_ratio = extra[3] if len(extra) > 3 else 0.0
                fixed_dmg = extra[4] if len(extra) > 4 else 0
                counter_atk = int(a * counter_ratio) if (counter_ratio and counter_mode == 2) else 0
                counter_flat = int(a * counter_ratio) if (counter_ratio and counter_mode in (1, 3)) else 0
                counter_turns = hero_turns if counter_mode == 3 else (hits_taken + 1)
                extra_dmg = (
                    (int(d * break_armor) if break_armor else 0)
                    + (int(w_eval * purge_ratio) if (purge_ratio and w_eval > 0) else 0)
                    + (counter_flat * counter_turns if counter_flat else 0)
                )
            else:
                fixed_dmg = 0
                counter_atk = 0
                extra_dmg = 0
            ret = max(0, e_atk + counter_atk - def_eff)
            loss = max(0, hits_taken * hits * ret + extra_dmg - w_eval) + fixed_dmg
            if diff_scale != 1.0:
                loss = int(loss * diff_scale)
            return loss if breakable else loss + 40 * (1 - strike)

        ia = int(ea)
        id_ = int(ed)
        iw = int(ew)
        l0 = _eval(ia, id_, iw)
        ca = ia + 1 if ea > ia else ia
        cd = id_ + 1 if ed > id_ else id_
        cw = iw + 1 if ew > iw else iw
        if ca == ia and cd == id_ and cw == iw:
            return float(l0)
        l1 = _eval(ca, cd, cw)
        if l1 == l0:
            return float(l0)
        parts = 0
        fsum = 0.0
        if ca != ia:
            parts += 1
            fsum += ea - ia
        if cd != id_:
            parts += 1
            fsum += ed - id_
        if cw != iw:
            parts += 1
            fsum += ew - iw
        return l0 + (fsum / parts) * (l1 - l0)

    def _fast_blend_loss(self, val, ea, ed, ew):
        return self._eval_blend_loss(
            val, ea, ed, ew, self._use_ward, self._easy, self._diff_scale
        )

    def _shop_blend_loss(self, val, ea, ed, ew):
        """Interpolate combat loss from the first breakable hit below the attack gate."""
        return self._eval_blend_loss(
            val, ea, ed, ew, self._use_ward, self._easy, self._diff_scale
        )

    def _get_shop_reach_table(self, sa, sd, sw):
        """Cached per-(atk, def, ward) tier-interpolated losses & marginal stat savings."""
        cache = self._shop_reach_cache
        key = (sa, sd, sw)
        hit = cache.get(key)
        if hit is not None:
            return hit
        if len(cache) > 16384:
            cache.clear()
        a = self.analysis
        fa, fd, fw = a.final_stats
        use_ward = self._use_ward
        blend = self._shop_blend_loss

        def _eval_at(val, eff, a0, d0, w0):
            ea = a0 + eff * (fa - a0) if fa > a0 else float(a0)
            ed = d0 + eff * (fd - d0) if fd > d0 else float(d0)
            ew = (w0 + eff * (fw - w0) if fw > w0 else float(w0)) if use_ward else 0.0
            return blend(val, ea, ed, ew)

        mt_rows = []
        for mt, eff in zip(a.monster_types, self._shop_mt_eff):
            val = mt.value
            l0 = _eval_at(val, eff, sa, sd, sw)
            d_atk = max(0.0, (l0 - _eval_at(val, eff, sa + 2, sd, sw)) * 0.5)
            d_def = max(0.0, (l0 - _eval_at(val, eff, sa, sd + 2, sw)) * 0.5)
            d_ward = max(0.0, (l0 - _eval_at(val, eff, sa, sd, sw + 4)) * 0.25) if use_ward else 0.0
            mt_rows.append((l0, d_atk, d_def, d_ward))

        boss_row = None
        boss_ev = a.tower.events[a.boss_index]
        if boss_ev.kind == "monster":
            bval = a.boss_eval_value
            beff = self._shop_boss_eff
            l0 = _eval_at(bval, beff, sa, sd, sw)
            d_atk = max(0.0, (l0 - _eval_at(bval, beff, sa + 2, sd, sw)) * 0.5)
            d_def = max(0.0, (l0 - _eval_at(bval, beff, sa, sd + 2, sw)) * 0.5)
            d_ward = max(0.0, (l0 - _eval_at(bval, beff, sa, sd, sw + 4)) * 0.25) if use_ward else 0.0
            boss_row = (l0, d_atk, d_def, d_ward)

        entry = (tuple(mt_rows), boss_row)
        cache[key] = entry
        return entry

    def __call__(self, node, spares=None):
        a = self.analysis
        tower = a.tower
        s = node.state
        if s.at == tower.exit_at:
            return float(s.hp + 10**7)

        if spares is None:
            spares = a.keys_spare(s)
            if spares is None:
                return -10**12

        if not a.is_full_clear:
            return self._score_reach_goal(s, spares)

        rem_m = a.req_monster_mask & ~s.done
        total_rem = rem_m.bit_count()
        rem_xp = a.rem_xp(s.done)
        fa, fd, fw = a.final_stats
        sa, sd, sw = s.attack, s.defense, s.ward
        growth = tower.growth
        use_rank = a.monotone_growth and bool(growth)
        next_growth = growth[s.rank] if s.rank < len(growth) else None

        blend = self._fast_blend_loss
        active = []
        for mt in a.monster_types:
            cnt = (rem_m & mt.mask).bit_count()
            if cnt:
                cur_l = blend(mt.value, sa, sd, sw) if self.dyn_sort else 0.0
                active.append((cur_l, mt, cnt))
        if self.dyn_sort and len(active) > 1:
            active.sort(key=lambda item: (item[0], item[1].final_loss))

        est_rem_loss = 0.0
        rank_up_gain = 0.0
        seen = 0
        denom = total_rem + 1
        gamma = self.gamma
        rank_caps = a.rank_caps

        for _, mt, cnt in active:
            avg_pos = (seen + 0.5 * (cnt + 1)) / denom
            seen += cnt
            eff_f = avg_pos if gamma == 1.0 else (avg_pos ** gamma)
            if use_rank:
                groups = a.max_rank_copies(s, rem_xp, mt.value[3], cnt)
                for c_num, mr in groups:
                    ca, cd, cw = rank_caps[mr]
                    ea = min(float(ca), sa + eff_f * (ca - sa))
                    ed = min(float(cd), sd + eff_f * (cd - sd))
                    ew = min(float(cw), sw + eff_f * (cw - sw))
                    loss_tier = blend(mt.value, ea, ed, ew)
                    est_rem_loss += c_num * loss_tier

                    if next_growth is not None and mr > s.rank:
                        _, ga, gd, gw = next_growth
                        shift = 1.0 - eff_f
                        pa = min(float(ca), ea + shift * ga)
                        pd = min(float(cd), ed + shift * gd)
                        pw = min(float(cw), ew + shift * gw)
                        loss_rank = blend(mt.value, pa, pd, pw)
                        if loss_tier > loss_rank:
                            rank_up_gain += c_num * (loss_tier - loss_rank)
            else:
                ea = sa + eff_f * (fa - sa)
                ed = sd + eff_f * (fd - sd)
                ew = sw + eff_f * (fw - sw)
                loss_tier = blend(mt.value, ea, ed, ew)
                est_rem_loss += cnt * loss_tier

                if next_growth is not None:
                    _, ga, gd, gw = next_growth
                    shift = 1.0 - eff_f
                    pa = min(float(fa), ea + shift * ga)
                    pd = min(float(fd), ed + shift * gd)
                    pw = min(float(fw), ew + shift * gw)
                    loss_rank = blend(mt.value, pa, pd, pw)
                    if loss_tier > loss_rank:
                        rank_up_gain += cnt * (loss_tier - loss_rank)

        if not (s.done & a.boss_mask):
            est_rem_loss += a.boss_final_loss

        xp_bonus = 0.0
        if next_growth is not None and rank_up_gain > 0.0:
            xp_frac = min(s.xp / next_growth[0], 1.0)
            xp_bonus = 0.7 * xp_frac * rank_up_gain

        key_bonus = 0.0
        if self.key_scale > 0.0:
            min_loss = a.min_rem_loss_state(s)
            excess = max(0.0, est_rem_loss - min_loss)
            avg_excess = excess / max(total_rem, 1)
            if avg_excess > 0.0:
                inv_sqrt = self._inv_sqrt
                n_inv = len(inv_sqrt)
                for c, sp in enumerate(spares):
                    rem_opt = (self._opt_door_masks[c] & ~s.done).bit_count()
                    if rem_opt == 0 or sp <= 0:
                        continue
                    eff_sp = min(sp, rem_opt)
                    inv_r = 1.0 / rem_opt
                    u_sum = 0.0
                    for k in range(1, eff_sp + 1):
                        w = inv_sqrt[k] if k < n_inv else (1.0 / math.sqrt(k))
                        u_sum += (0.5 + (rem_opt - k) * inv_r) * w
                    key_bonus += self.key_scale * avg_excess * u_sum

                # Small hand-liquidity tie-breaker (strictly 0 for surplus keys)
                for c, cnt in enumerate(s.keys):
                    if cnt <= 0:
                        continue
                    rem_doors = (a.doors_by_color[c] & ~s.done).bit_count()
                    if rem_doors == 0:
                        continue
                    rem_pickups = a.rem_keys(s.done, c)
                    useful_hand = min(cnt, max(rem_doors - rem_pickups, 0))
                    if useful_hand > 0:
                        key_bonus += 0.2 * self.key_scale * avg_excess * min(useful_hand, 3)

        score = s.hp + a.rem_potions(s.done) - est_rem_loss + xp_bonus + key_bonus
        if a.has_shops and _has_shop_funds(a, s):
            score += self._shop_shadow_bonus(s)
        if self.opt_door_penalty is not None:
            for c, pen in enumerate(self.opt_door_penalty):
                if pen:
                    score -= pen * (s.done & self._opt_door_masks[c]).bit_count()
        return score

    def _shop_shadow_bonus(self, s):
        a = self.analysis
        sa = s.attack
        sd = s.defense
        sw = s.ward if a.use_ward else 0
        rem_m = a.req_monster_mask & ~s.done
        blend = self._fast_blend_loss

        def _eval_loss(v, da=0, dd=0, dw=0):
            return blend(v, sa + da, sd + dd, sw + dw)

        base_loss = 0.0
        atk_save = 0.0
        def_save = 0.0
        ward_save = 0.0
        for mt in a.monster_types:
            rcnt = (rem_m & mt.mask).bit_count()
            if not rcnt:
                continue
            w = float(rcnt)
            val = mt.value
            l0 = _eval_loss(val)
            base_loss += w * l0
            la = _eval_loss(val, da=2)
            if l0 > la:
                atk_save += w * (l0 - la) * 0.5
            ld = _eval_loss(val, dd=2)
            if l0 > ld:
                def_save += w * (l0 - ld) * 0.5
            if a.use_ward:
                lw = _eval_loss(val, dw=4)
                if l0 > lw:
                    ward_save += w * (l0 - lw) * 0.25

        if not (s.done & a.boss_mask) and a.tower.events[a.boss_index].kind == "monster":
            bval = a.boss_eval_value
            l0 = _eval_loss(bval)
            base_loss += l0
            la = _eval_loss(bval, da=2)
            if l0 > la:
                atk_save += (l0 - la) * 0.5
            ld = _eval_loss(bval, dd=2)
            if l0 > ld:
                def_save += (l0 - ld) * 0.5
            if a.use_ward:
                lw = _eval_loss(bval, dw=4)
                if l0 > lw:
                    ward_save += (l0 - lw) * 0.25

        # Slight early-ATK tie-breaker when over half the map monsters remain
        total_req = max(a.req_monster_mask.bit_count(), 1)
        if rem_m.bit_count() * 2 >= total_req:
            atk_save *= 1.05

        return self._currency_shadow(s, base_loss, atk_save, def_save, ward_save)

    def _currency_shadow(self, s, base_loss, atk_save, def_save, ward_save):
        a = self.analysis
        bonus = 0.0
        sc = getattr(s, "shop_counts", ())
        for currency, enabled, hp_rate in (
            ("gold", a.has_gold_shops, a.best_hp_per_gold),
            ("xp", a.has_xp_shops, a.best_hp_per_xp),
            ("lp", a.has_lp_shops, a.best_hp_per_lp),
        ):
            if not enabled:
                continue
            funds = _shop_balance(s, currency)
            if funds <= 0:
                continue
            if currency == "lp" and (a.req_monster_mask & ~s.done).bit_count() * 4 > a.req_monster_mask.bit_count():
                hp_rate = 0.0
            best_rate = 0.0
            for sh in a.shops:
                if sh.currency != currency:
                    continue
                for oi, opt in enumerate(sh.options):
                    if opt.keys:
                        continue
                    cost = max(sh.price(oi, sc), 1)
                    hp_value = 0 if currency == "lp" and not hp_rate else opt.hp
                    value = hp_value + opt.attack * atk_save + opt.defense * def_save
                    if a.use_ward:
                        value += opt.ward * ward_save
                    best_rate = max(best_rate, value / cost)
            bonus += max(funds * hp_rate * 0.98,
                         self.gold_discount * min(funds * best_rate, base_loss + funds * hp_rate))
        return bonus

    def _score_reach_goal(self, s, spares):
        a = self.analysis
        tower = a.tower
        sa = s.attack
        sd = s.defense
        sw = s.ward if a.use_ward else 0

        if a.has_shops:
            mt_rows, boss_row = self._get_shop_reach_table(sa, sd, sw)
            rem_m = a.req_monster_mask & ~s.done
            mand_rem = a.mandatory_monsters & ~s.done
            non_mand_total = (rem_m & ~mand_rem).bit_count()
            non_mand_w = min(6.0, 0.25 * non_mand_total) / max(non_mand_total, 1)

            est_loss = 0.0
            atk_save = 0.0
            def_save = 0.0
            ward_save = 0.0
            for mt, (l0, d_atk, d_def, d_ward) in zip(a.monster_types, mt_rows):
                rcnt = (rem_m & mt.mask).bit_count()
                if not rcnt:
                    continue
                mcnt = (mand_rem & mt.mask).bit_count()
                w = mcnt + non_mand_w * (rcnt - mcnt)
                est_loss += w * l0
                atk_save += w * d_atk
                def_save += w * d_def
                if self._use_ward:
                    ward_save += w * d_ward

            if not (s.done & a.boss_mask) and boss_row is not None:
                l0, d_atk, d_def, d_ward = boss_row
                est_loss += l0
                atk_save += d_atk
                def_save += d_def
                if self._use_ward:
                    ward_save += d_ward

            key_bonus = 0.0
            if self.key_scale > 0.0:
                min_loss = a.min_rem_loss_state(s)
                scale = max(est_loss - min_loss, 40.0) / max(len(a.door_indices), 1)
                for c, cnt in enumerate(s.keys):
                    if cnt <= 0:
                        continue
                    rem_doors = (a.doors_by_color[c] & ~s.done).bit_count()
                    if rem_doors == 0:
                        continue
                    useful = min(cnt, rem_doors)
                    avail = cnt + a.rem_keys(s.done, c)
                    scarcity = 1.0 + 0.5 * min(rem_doors / max(avail, 1), 2.0)
                    key_bonus += 0.5 * self.key_scale * scale * useful * scarcity

            if rem_m.bit_count() * 2 >= max(a.req_monster_mask.bit_count(), 1):
                atk_save *= 1.05
            spend_bonus = self._currency_shadow(s, est_loss, atk_save, def_save, ward_save)
            score = s.hp - est_loss + key_bonus + spend_bonus
            if self.atk_pref != 1.0:
                init_st = tower.initial
                score += (self.atk_pref - 1.0) * (
                    (sa - init_st.attack) - (sd - init_st.defense)
                ) * 8.0
            if self.opt_door_penalty is not None:
                for c, pen in enumerate(self.opt_door_penalty):
                    if pen:
                        score -= pen * (s.done & self._opt_door_masks[c]).bit_count()
            return score

        stat_key = (sa, sd, sw)
        cached = self._reach_stat_cache.get(stat_key)
        if cached is None:
            fa, fd, fw = getattr(a, "heur_final_stats", a.final_stats)
            pa = max(float(sa), sa + 0.35 * (fa - sa))
            pd = max(float(sd), sd + 0.35 * (fd - sd))
            pw = max(float(sw), sw + 0.35 * (fw - sw)) if a.use_ward else 0.0
            blend = self._fast_blend_loss
            mt_ests = []
            weighted_all = 0.0
            for mt in a.monster_types:
                est_mt = 0.5 * blend(mt.value, sa, sd, sw) + 0.5 * blend(mt.value, pa, pd, pw)
                mt_ests.append(est_mt)
                weighted_all += mt.mask.bit_count() * est_mt
            boss_est = 0.0
            if self._boss_is_monster:
                bval = a.boss_eval_value
                boss_est = 0.5 * blend(bval, sa, sd, sw) + 0.5 * blend(bval, pa, pd, pw)
            frontier_pot = 0.25 * (weighted_all / self._req_m_total)
            cached = (tuple(mt_ests), frontier_pot, boss_est)
            if len(self._reach_stat_cache) >= 16384:
                self._reach_stat_cache.clear()
            self._reach_stat_cache[stat_key] = cached

        mt_ests, frontier_pot, boss_est = cached
        mand_loss = 0.0
        mand_rem = a.mandatory_monsters & ~s.done
        if mand_rem:
            for mt_idx, mt_mask in self._mand_mts:
                mcnt = (mand_rem & mt_mask).bit_count()
                if mcnt:
                    mand_loss += mcnt * mt_ests[mt_idx]
        if getattr(tower, "battle_choices", None):
            opt_rem = (a.req_monster_mask & ~s.done) & ~mand_rem
            if opt_rem:
                for mt_idx, mt in enumerate(a.monster_types):
                    ocnt = (opt_rem & mt.mask).bit_count()
                    if ocnt:
                        mand_loss += 0.35 * ocnt * mt_ests[mt_idx]
        if not (s.done & a.boss_mask):
            mand_loss += boss_est

        key_bonus = 0.0
        if self.key_scale > 0.0:
            min_loss = a.min_rem_loss_state(s)
            scale = max(mand_loss + frontier_pot - min_loss, 40.0) / max(len(a.door_indices), 1)
            for c, cnt in enumerate(s.keys):
                if cnt <= 0:
                    continue
                rem_doors = (a.doors_by_color[c] & ~s.done).bit_count()
                if rem_doors == 0:
                    continue
                useful = min(cnt, rem_doors)
                avail = cnt + a.rem_keys(s.done, c)
                scarcity = 1.0 + 0.5 * min(rem_doors / max(avail, 1), 2.0)
                key_bonus += 0.5 * self.key_scale * scale * useful * scarcity

        msd_mask = getattr(a, "mand_self_destruct_mask", 0) if a.uses_s2_spatial else 0
        if msd_mask:
            if msd_mask & ~s.done:
                eff_hp = s.hp if s.hp <= 450 else (450.0 + 0.05 * (s.hp - 450))
            else:
                eff_hp = s.hp + 450.0
        else:
            eff_hp = s.hp
        score = eff_hp - mand_loss - frontier_pot + key_bonus
        mkey_mask = getattr(a, "mandatory_key_mask", 0) if a.uses_s2_spatial else 0
        if mkey_mask:
            score += 250.0 * (s.done & mkey_mask).bit_count()
        if getattr(tower, "uses_hatred_state", False):
            cur_hat = getattr(s, "hatred", 0)
            if cur_hat > 0:
                mand_hm = (a.mandatory_monsters | a.boss_mask) & tower.hatred_mask
                rh = (mand_hm & ~s.done).bit_count() + min(
                    2, ((tower.hatred_mask & ~mand_hm) & ~s.done).bit_count() // 8
                )
                if rh > 0:
                    if getattr(tower, "hatred_halve", False):
                        score -= cur_hat * (2.0 - 0.5 ** (rh - 1))
                    else:
                        score -= cur_hat * rh
        w_heal = getattr(tower, "wand_heal", 0)
        if w_heal > 0:
            w_cnt = getattr(s, "wands", 0)
            if w_cnt > 0:
                w_mult = 1.08 if getattr(tower, "win_wand_bonus", 0) > w_heal else 1.0
                score += w_cnt * w_heal * w_mult
        ever_c = getattr(a, "group_ever_contacts", None)
        if ever_c is not None and s.at in a._parts:
            abandoned_hp = a.rem_potions(s.done | ever_c[a._parts[s.at]])
            if abandoned_hp:
                score -= 0.90 * abandoned_hp
        if (
            a.uses_s2_spatial
            and getattr(a, "hp_punish_mask", a.vampire_mask)
            and getattr(a, "bank_hp_mask", a.leaf_hp_mask)
            and (s.done & getattr(a, "hp_punish_mask", a.vampire_mask)) != getattr(a, "hp_punish_mask", a.vampire_mask)
        ):
            cur_sn = getattr(s, "snipe_pos", ())
            _, safe_rc = a.zero_hazard_reach(s.done, s.at, cur_sn)
            banked_leaf = safe_rc & getattr(a, "bank_hp_mask", a.leaf_hp_mask) & ~s.done
            if banked_leaf:
                step_into_m = getattr(tower, "step_into_item_mask", 0) | getattr(tower, "step_into_trigger_mask", 0)
                has_hz = bool(getattr(tower, "has_any_hazards", False) or getattr(tower, "cell_hazards", None))
                evs = tower.events
                banked_hp = 0
                while banked_leaf:
                    pb = banked_leaf & -banked_leaf
                    banked_leaf ^= pb
                    pi = pb.bit_length() - 1
                    if has_hz and (step_into_m & pb) and tower.has_entry_check_block(evs[pi].at, s.done, cur_sn):
                        continue
                    banked_hp += evs[pi].value
                score += (0.98 if msd_mask else 0.92) * banked_hp
        bombs = getattr(s, "bombs", 0)
        if bombs > 0 and getattr(tower, "bombable_mask", 0):
            rem_bombable = (a.monster_mask & ~s.done) & tower.bombable_mask
            if rem_bombable:
                best_b_est = 0.0
                for mt_idx, mt in enumerate(a.monster_types):
                    if rem_bombable & mt.mask and mt_ests[mt_idx] > best_b_est:
                        best_b_est = mt_ests[mt_idx]
                score += min(bombs, rem_bombable.bit_count()) * min(best_b_est, 400.0) * 0.5
        if self.opt_door_penalty is not None:
            for c, pen in enumerate(self.opt_door_penalty):
                if pen:
                    score -= pen * (s.done & self._opt_door_masks[c]).bit_count()
        return score


def _execute_chain(
    tower, analysis, start_node, vis, raw_contacts, blocked, seq, allowed_mask=None,
    *, defer_leaf_hp=False,
):
    """Execute a sequence of event indices step-by-step with incremental collect_free."""
    node = start_node
    step_reach_fn = getattr(analysis, "_step_reach_inc", analysis.step_reach)
    for idx in seq:
        s = node.state
        if s.done & (1 << idx):
            continue
        if not ((raw_contacts & ~s.done) & (1 << idx)):
            return None
        origin = analysis.pick_origin(vis, idx)
        if origin is None:
            return None
        nxt = tower.resolve(s, idx, origin)
        if nxt is None or analysis.keys_spare(nxt) is None:
            return None
        vis, raw_contacts, blocked = step_reach_fn(
            nxt.done, nxt.at, vis, raw_contacts, blocked, idx
        )
        node, vis, raw_contacts, blocked = collect_free(
            tower, analysis, Node(nxt, node, idx), vis, raw_contacts, blocked, allowed_mask,
            defer_leaf_hp=defer_leaf_hp,
        )
    return node, vis, raw_contacts, blocked


def _find_breakthrough_macros(analysis, state, contact_mask, visited, allowed_door_mask,
                              max_depth=2, max_popped=12):
    """Find short 2-step blocker chains unlocking gems, keys, or net-gain HP."""
    tower = analysis.tower
    events = tower.events
    base_blocked = _remaining_or(analysis._block_all, analysis._block_tables, state.done)
    for gbit, req in analysis._extra_blocked:
        if (state.done & req) != req:
            base_blocked |= gbit
    if getattr(tower, "uses_any_blocked", False):
        base_blocked |= tower._any_blocked_group_mask(state.done)

    reward_mask = analysis.gem_mask | analysis.key_mask | analysis.hp_mask
    if not (reward_mask & ~state.done):
        return ()

    edges = analysis._edges
    q = deque()
    rem_c = contact_mask
    while rem_c:
        ebit = rem_c & -rem_c
        rem_c ^= ebit
        idx = ebit.bit_length() - 1
        e = events[idx]
        if e.at == tower.boss_at:
            continue
        if e.kind == "door":
            if not (allowed_door_mask & ebit) or state.keys[e.value] <= 0:
                continue
            step_loss = 0
            keys_next = list(state.keys)
            keys_next[e.value] -= 1
            keys_next = tuple(keys_next)
        elif e.kind == "monster":
            m_val = tower.effective_enemy(idx, state.done) if tower.enemy_mutations else e.value
            loss = _tower_battle_loss(tower, m_val, state.attack, state.defense, state.ward, state.hp)
            if loss is None or loss >= state.hp:
                continue
            step_loss = loss
            keys_next = state.keys
        else:
            continue

        g = analysis.event_group[idx]
        if g < 0:
            continue
        done_next = state.done | ebit
        blocked_next = base_blocked
        if (done_next & tower.sentries) == tower.sentries:
            blocked_next &= ~analysis.gate_group_bit

        vis_next = visited
        frontier = edges[g] & ~(blocked_next | vis_next)
        new_contacts = []
        found_reward = False
        while frontier:
            bit = frontier & -frontier
            frontier ^= bit
            vis_next |= bit
            grp = bit.bit_length() - 1
            frontier |= edges[grp] & ~(blocked_next | vis_next)
            for ci in tower.contacts[grp]:
                cbit = 1 << ci
                if not (done_next & cbit) and not (contact_mask & cbit):
                    ce = events[ci]
                    if ce.kind in ("stat", "key") or (
                        ce.kind == "hp" and (ce.value >= 150 or ce.value > step_loss)
                    ):
                        found_reward = True
                        break
                    new_contacts.append(ci)
            if found_reward:
                break

        if found_reward or vis_next == visited or not new_contacts:
            continue
        q.append((vis_next, ebit, keys_next, step_loss, (idx,), tuple(new_contacts)))

    best_by_reward = {}
    popped = 0
    while q and popped < max_popped:
        vis_cur, added_cur, keys_cur, loss_cur, seq, avail_extra = q.popleft()
        popped += 1
        done_cur = state.done | added_cur

        for idx in avail_extra:
            ebit = 1 << idx
            if done_cur & ebit:
                continue
            e = events[idx]
            if e.at == tower.boss_at:
                continue
            if e.kind == "door":
                if not (allowed_door_mask & ebit) or keys_cur[e.value] <= 0:
                    continue
                step_loss = 0
                keys_next = list(keys_cur)
                keys_next[e.value] -= 1
                keys_next = tuple(keys_next)
            elif e.kind == "monster":
                m_val = tower.effective_enemy(idx, done_cur) if tower.enemy_mutations else e.value
                loss = tower.battle_loss(m_val, state.attack, state.defense, state.ward, hero_hp=state.hp - loss_cur)
                if loss is None or loss_cur + loss >= state.hp:
                    continue
                step_loss = loss
                keys_next = keys_cur
            else:
                continue

            g = analysis.event_group[idx]
            if g < 0:
                continue
            loss_next = loss_cur + step_loss
            added_next = added_cur | ebit
            done_next = state.done | added_next
            blocked_next = base_blocked
            if (done_next & tower.sentries) == tower.sentries:
                blocked_next &= ~analysis.gate_group_bit

            vis_next = vis_cur
            frontier = edges[g] & ~(blocked_next | vis_next)
            rewards_hit = 0
            next_extra = []
            while frontier:
                bit = frontier & -frontier
                frontier ^= bit
                vis_next |= bit
                grp = bit.bit_length() - 1
                frontier |= edges[grp] & ~(blocked_next | vis_next)
                for ci in tower.contacts[grp]:
                    cbit = 1 << ci
                    if done_next & cbit:
                        continue
                    ce = events[ci]
                    if ce.kind in ("stat", "key") or (
                        ce.kind == "hp" and (ce.value >= 150 or ce.value > loss_next)
                    ):
                        rewards_hit |= cbit
                    elif ce.kind in ("door", "monster"):
                        next_extra.append(ci)

            if rewards_hit:
                prev = best_by_reward.get(rewards_hit)
                if prev is None or loss_next < prev[0]:
                    best_by_reward[rewards_hit] = (loss_next, seq + (idx,))
            elif len(seq) + 1 < max_depth and next_extra:
                q.append((vis_next, added_next, keys_next, loss_next, seq + (idx,), tuple(next_extra)))

    ranked = sorted(best_by_reward.values(), key=lambda x: (x[0], len(x[1])))
    return tuple(seq for _, seq in ranked[:3])


def _find_rank_up_macro(tower, state, contact_mask, allowed_mask=None):
    """Find minimum-HP-loss subset of >=2 available monsters to reach next rank."""
    if state.rank >= len(tower.growth):
        return None
    need_xp = tower.growth[state.rank][0] - state.xp
    if need_xp <= 0:
        return None

    options = []
    rem = contact_mask if allowed_mask is None else (contact_mask & allowed_mask)
    while rem:
        ebit = rem & -rem
        rem ^= ebit
        idx = ebit.bit_length() - 1
        e = tower.events[idx]
        if e.kind != "monster" or e.at == tower.boss_at:
            continue
        xp = e.value[3]
        if xp <= 0:
            continue
        loss = _tower_battle_loss(
            tower,
            tower.effective_enemy(idx, state.done) if tower.enemy_mutations else e.value,
            state.attack,
            state.defense,
            state.ward,
            state.hp,
        )
        if loss is None or loss >= state.hp or xp >= need_xp:
            continue
        options.append((loss, xp, idx))

    if sum(xp for _, xp, _ in options) < need_xp:
        return None

    options.sort(key=lambda item: (item[0] / item[1], item[0]))
    options = options[:16]

    dp = {0: (0, ())}
    for loss, xp, idx in options:
        nxt_dp = dict(dp)
        for cur_xp, (cur_loss, seq) in dp.items():
            nl = cur_loss + loss
            if nl >= state.hp:
                continue
            nx = min(need_xp, cur_xp + xp)
            old = nxt_dp.get(nx)
            if old is None or nl < old[0]:
                nxt_dp[nx] = (nl, seq + (idx,))
        dp = nxt_dp

    hit = dp.get(need_xp)
    if hit is None or len(hit[1]) < 2:
        return None
    return hit[1]


@dataclass(slots=True)
class _SearchDiagnostics:
    """Counters for one search phase. Progress is the scheduler's work bucket index."""

    bucket_nodes_expanded: list[int]
    bucket_beam_dropped: list[int]
    # Currency Pareto keeps at most five entries (four balance axes and one sum).
    pareto_group_sizes: list[int] = field(default_factory=lambda: [0] * 6)
    max_bucket_progress: int = 0
    buckets_visited: int = 0
    nodes_expanded: int = 0
    beam_truncated_count: int = 0
    beam_dropped: int = 0
    shop_expansions: int = 0
    shop_gold_expansions: int = 0
    shop_xp_expansions: int = 0
    shop_lp_expansions: int = 0
    shop_candidates_generated: int = 0
    shop_candidates_pruned: int = 0
    shop_options_pruned: int = 0
    shop_beam_ns: int = 0
    shop_buys: int = 0
    shop_rescue_calls: int = 0
    shop_cashout_calls: int = 0
    shop_cashout_pops: int = 0
    currency_pareto_dropped: int = 0
    dominated_pruned: int = 0
    key_feasibility_pruned: int = 0
    hp_bound_pruned: int = 0
    dead_end_pruned: int = 0
    no_unlocking: int = 0
    unbreakable: int = 0
    lethal_loss: int = 0
    boss_blocked: int = 0
    deadline_hit: int = 0


def _exit_key(state, use_ward, score_mode="hp", analysis=None, is_milestone=False):
    """Ranking tuple for goal/exit or milestone states under the requested objective."""
    if score_mode == "max_ad":
        return (state.attack + state.defense, state.hp)
    wand_credit = 0
    if analysis is not None and state.at != analysis.tower.exit_at:
        wh = getattr(analysis.tower, "wand_heal", 0)
        if wh > 0:
            w_mult = 1.08 if getattr(analysis.tower, "win_wand_bonus", 0) > wh else 1.0
            wand_credit = int(getattr(state, "wands", 0) * wh * w_mult)
    if is_milestone and analysis is not None:
        wealth_hp = (
            state.hp
            + wand_credit
            + int(getattr(state, "gold", 0) * getattr(analysis, "best_hp_per_gold", 0.0))
            + int(getattr(state, "xp", 0) * getattr(analysis, "best_hp_per_xp", 0.0))
            + int(getattr(state, "lp", 0) * getattr(analysis, "best_hp_per_lp", 0.0))
        )
        return (wealth_hp, state.attack + state.defense)
    return (state.hp + wand_credit, 0)


def _ad_scale_mask(tower, analysis):
    """Bitmask of multiplicative scale events that increase attack or defense."""
    return sum(
        1 << i
        for i, e in enumerate(getattr(tower, "events", ()))
        if e.kind == "scale" and (e.value[2] > e.value[3] or e.value[4] > e.value[5])
    )


def _liquidate_surplus_keys(tower, analysis, node, vis, max_future_doors, diagnostics=None):
    """Sell provably surplus keys (>=0 above max future doors) via highest-rate key-sell shops."""
    cur = node
    if not getattr(analysis, "has_key_sell_shops", False):
        return cur
    shops = analysis.shops
    vis_masks = analysis.shop_vis_mask
    for c in range(analysis.num_keys):
        keep = max(max_future_doors[c], 0) if c < len(max_future_doors) else 0
        while cur.state.keys[c] > keep:
            s = cur.state
            sc = getattr(s, "shop_counts", ())
            best_opt = None
            for si, sh in enumerate(shops):
                if not analysis.is_shop_avail(vis, s.done, si):
                    continue
                orig = analysis.pick_shop_origin(vis, si, s.at)
                if orig is None:
                    continue
                for oi, opt in enumerate(sh.options):
                    ok = getattr(opt, "keys", ())
                    if len(ok) != 1 or ok[0][0] != c or ok[0][1] >= 0:
                        continue
                    req_q = -ok[0][1]
                    if s.keys[c] - req_q < keep:
                        continue
                    cost = sh.price(oi, sc)
                    if cost >= 0:
                        continue
                    rate = (-cost) / req_q
                    if best_opt is None or rate > best_opt[3]:
                        best_opt = (si, oi, orig, rate)
            if best_opt is None:
                break
            si, oi, orig, _ = best_opt
            nxt = tower.resolve_shop(cur.state, si, oi, cur.state.at if shops[si].remote else orig)
            if nxt is None:
                break
            cur = Node(nxt, cur, ("shop", si, oi))
            if diagnostics is not None:
                diagnostics.shop_buys += 1
    return cur


def _is_pure_hp_opt(opt):
    return (
        opt.hp > 0
        and opt.attack == 0
        and opt.defense == 0
        and opt.ward == 0
        and not opt.keys
    )


def _best_pure_fixed_rates(analysis, vis, counts, done=0):
    """Best fixed-price pure ATK and pure DEF rates per currency across reachable shops."""
    best_atk = {"gold": 0.0, "xp": 0.0, "lp": 0.0}
    best_def = {"gold": 0.0, "xp": 0.0, "lp": 0.0}
    for si, sh in enumerate(analysis.shops):
        if not analysis.is_shop_avail(vis, done, si):
            continue
        cur = sh.currency
        sh_fixed = not sh.pricing or sh.pricing[0] == "fixed"
        for oi, opt in enumerate(sh.options):
            if (
                opt.keys
                or not (opt.cost is not None or sh_fixed)
                or opt.hp != 0
                or opt.ward != 0
            ):
                continue
            cost = sh.price(oi, counts)
            if cost <= 0:
                continue
            if opt.attack > 0 and opt.defense == 0:
                r = opt.attack / cost
                if r > best_atk[cur]:
                    best_atk[cur] = r
            elif opt.defense > 0 and opt.attack == 0:
                r = opt.defense / cost
                if r > best_def[cur]:
                    best_def[cur] = r
    return best_atk, best_def


def _is_disguised_hp_opt_with_rates(sh, oi, opt, counts, best_atk, best_def):
    """True when a fixed mixed-HP option costs strictly more than pure ATK/DEF rates."""
    if opt.keys or opt.hp <= 0 or opt.ward != 0 or (opt.attack == 0 and opt.defense == 0):
        return False
    is_fixed = opt.cost is not None or not sh.pricing or sh.pricing[0] == "fixed"
    if not is_fixed:
        return False
    cost = sh.price(oi, counts)
    if cost <= 0:
        return False
    cur = sh.currency
    equiv = 0.0
    if opt.attack > 0:
        r_a = best_atk.get(cur, 0.0)
        if r_a <= 0.0:
            return False
        equiv += opt.attack / r_a
    if opt.defense > 0:
        r_d = best_def.get(cur, 0.0)
        if r_d <= 0.0:
            return False
        equiv += opt.defense / r_d
    return equiv < cost * 0.999


def _is_blocked_hp_opt_with_rates(sh, oi, opt, counts, best_atk, best_def):
    return _is_pure_hp_opt(opt) or _is_disguised_hp_opt_with_rates(
        sh, oi, opt, counts, best_atk, best_def
    )


def _greedy_ad_drain(
    tower, analysis, node, vis, allowed_shops=None, atk_bias=0.0, diagnostics=None,
    *, strict_no_hp=False,
):
    """Greedily spend remaining shop currencies for maximum attack+defense."""
    cur = node
    shops = analysis.shops
    vis_masks = analysis.shop_vis_mask
    allowed_set = set(allowed_shops) if allowed_shops is not None else None
    boss_ev = tower.events[analysis.boss_index]
    bval = (
        getattr(analysis, "boss_eval_value", boss_ev.value)
        if boss_ev.kind == "monster" and getattr(analysis, "boss_final_loss", 0) > 0
        else None
    )
    bal_tie = abs(atk_bias) <= 1e-12
    for _ in range(160):
        s = cur.state
        sc = getattr(s, "shop_counts", ())
        best_atk, best_def = _best_pure_fixed_rates(analysis, vis, sc, s.done) if strict_no_hp else (None, None)
        if not bal_tie:
            pref_mode = -1
        elif bval is not None:
            if not bval[5] and s.attack > bval[2] and s.defense < bval[1]:
                pref_mode = 1
            elif s.attack <= bval[2] and (bval[5] or s.defense >= bval[1]):
                pref_mode = 0
            else:
                pref_mode = 1 if s.defense < s.attack else 0
        else:
            pref_mode = 1 if s.defense < s.attack else 0
        best_pick = None
        for si, sh in enumerate(shops):
            if allowed_set is not None:
                if si not in allowed_set:
                    continue
            elif not analysis.is_shop_avail(vis, s.done, si):
                continue
            funds = _shop_balance(s, sh.currency)
            if funds <= 0:
                continue
            orig = analysis.pick_shop_origin(vis, si, s.at)
            if orig is None:
                continue
            for oi, opt in enumerate(sh.options):
                if opt.keys or opt.attack + opt.defense <= 0:
                    continue
                if strict_no_hp and _is_blocked_hp_opt_with_rates(
                    sh, oi, opt, sc, best_atk, best_def
                ):
                    continue
                cost = sh.price(oi, sc)
                if cost <= 0 or cost > funds:
                    continue
                val = opt.attack * (1.0 + atk_bias) + opt.defense * (1.0 - atk_bias)
                rate = val / cost
                pref_v = 0 if pref_mode < 0 else (opt.attack if pref_mode == 0 else opt.defense)
                tie = (pref_v, opt.hp)
                if best_pick is None or rate > best_pick[3] + 1e-12 or (
                    abs(rate - best_pick[3]) <= 1e-12 and tie > best_pick[4]
                ):
                    best_pick = (si, oi, orig, rate, tie)
        if best_pick is None:
            break
        si, oi, orig, _, _ = best_pick
        nxt = tower.resolve_shop(cur.state, si, oi, cur.state.at if shops[si].remote else orig)
        if nxt is None:
            break
        cur = Node(nxt, cur, ("shop", si, oi))
        if diagnostics is not None:
            diagnostics.shop_buys += 1
    return cur


def _cashout_before_boss(
    tower, analysis, node, vis, boss_idx, boss_origin, diagnostics=None,
    *, score_mode="hp", allow_hp_buys=True, is_final_boss=True,
):
    """Spend remaining currency & surplus keys at reachable shops before boss."""
    use_ward = getattr(analysis, "use_ward", False)
    strict_no_hp = (score_mode == "max_ad") and not allow_hp_buys
    best_exit = None

    def _update_exit(cand_node):
        nonlocal best_exit
        if best_exit is None or _exit_key(cand_node.state, use_ward, score_mode) > _exit_key(
            best_exit.state, use_ward, score_mode
        ):
            best_exit = cand_node

    direct = tower.resolve(node.state, boss_idx, boss_origin)
    if direct is not None:
        _update_exit(Node(direct, node, boss_idx))

    s0 = node.state
    has_keys = getattr(analysis, "has_key_sell_shops", False) and any(s0.keys)
    start_node = node
    if has_keys:
        if is_final_boss:
            future_doors = [0] * analysis.num_keys
        else:
            future_doors = [
                (analysis.doors_by_color[c] & ~s0.done).bit_count()
                for c in range(analysis.num_keys)
            ]
        liq_node = _liquidate_surplus_keys(tower, analysis, node, vis, future_doors, diagnostics)
        if liq_node is not node:
            b_liq = tower.resolve(liq_node.state, boss_idx, boss_origin)
            if b_liq is not None:
                _update_exit(Node(b_liq, liq_node, boss_idx))
            start_node = liq_node

    start_st = start_node.state
    if not _has_shop_funds(analysis, start_st):
        return best_exit

    r_shops = [si for si in range(len(analysis.shops)) if analysis.is_shop_avail(vis, start_st.done, si)]
    if not r_shops:
        return best_exit

    shop_opts = []
    best_hp_opts = {}
    best_ad_rate = {"gold": 0.0, "xp": 0.0, "lp": 0.0}
    best_pure_atk, best_pure_def = (
        _best_pure_fixed_rates(analysis, vis, start_st.shop_counts, start_st.done)
        if strict_no_hp
        else (None, None)
    )
    for si in r_shops:
        sh = analysis.shops[si]
        funds = _shop_balance(start_st, sh.currency)
        if funds <= 0:
            continue
        origin = analysis.pick_shop_origin(vis, si, start_st.at)
        if origin is None:
            continue
        for oi, opt in enumerate(sh.options):
            if opt.keys:
                continue
            if strict_no_hp and _is_blocked_hp_opt_with_rates(
                sh, oi, opt, start_st.shop_counts, best_pure_atk, best_pure_def
            ):
                continue
            shop_opts.append((si, oi, opt, origin))
            cost = sh.price(oi, start_st.shop_counts)
            if 0 < cost <= funds:
                if opt.hp > 0 and opt.attack == 0 and opt.defense == 0 and opt.ward == 0:
                    rate = opt.hp / cost
                    prev = best_hp_opts.get(sh.currency)
                    if prev is None or rate > prev[0]:
                        best_hp_opts[sh.currency] = (rate, si, oi, origin)
                if opt.attack + opt.defense > 0:
                    rate = (opt.attack + opt.defense) / cost
                    if rate > best_ad_rate.get(sh.currency, 0.0):
                        best_ad_rate[sh.currency] = rate

    if not shop_opts:
        return best_exit

    if diagnostics is not None:
        diagnostics.shop_cashout_calls += 1

    # Tiny best-first search over canonical option order (si, oi) <= cur_pair
    boss_val = tower.effective_enemy(boss_idx, start_st.done) if tower.enemy_mutations else tower.events[boss_idx].value
    boss_is_monster = tower.events[boss_idx].kind == "monster"

    def _est_score(st):
        if score_mode == "max_ad":
            ad = (
                (st.attack + st.defense)
                + st.gold * best_ad_rate["gold"]
                + st.xp * best_ad_rate["xp"]
            )
            if analysis.has_lp_shops:
                ad += st.lp * best_ad_rate["lp"]
            ad += st.hp * 0.0001
            if boss_is_monster:
                bl = _tower_battle_loss(tower, boss_val, st.attack, st.defense, st.ward, st.hp)
                if bl is None:
                    return ad - 10**6 + st.attack
            return ad
        hp = (st.hp + st.gold * analysis.best_hp_per_gold
              + st.xp * analysis.best_hp_per_xp)
        if analysis.has_lp_shops:
            hp += st.lp * analysis.best_hp_per_lp
        if boss_is_monster:
            bl = _tower_battle_loss(tower, boss_val, st.attack, st.defense, st.ward, st.hp)
            if bl is not None:
                return hp - bl
            return hp - 10**6 + st.attack * 20
        return hp

    pq = [(-_est_score(start_st), 0, -1, start_node)]
    visited = {}
    pops = 0
    uid = 0
    pop_limit = 400 if score_mode == "max_ad" else 200
    while pq and pops < pop_limit:
        _, _, last_pair_idx, cur_node = heappop(pq)
        pops += 1
        cst = cur_node.state

        # Test direct boss resolution & cashout drains
        b_try = tower.resolve(cst, boss_idx, boss_origin)
        cur_survives = b_try is not None
        if cur_survives:
            _update_exit(Node(b_try, cur_node, boss_idx))

        if score_mode == "max_ad":
            for bias in (0.0, -0.05, 0.05):
                ad_cur = _greedy_ad_drain(
                    tower, analysis, cur_node, vis, None, bias, diagnostics,
                    strict_no_hp=strict_no_hp,
                )
                if ad_cur is not cur_node:
                    b_ad = tower.resolve(ad_cur.state, boss_idx, boss_origin)
                    if b_ad is not None:
                        _update_exit(Node(b_ad, ad_cur, boss_idx))
        else:
            hp_cur = cur_node
            for _, h_si, h_oi, h_orig in best_hp_opts.values():
                for _ in range(200):
                    origin = hp_cur.state.at if analysis.shops[h_si].remote else h_orig
                    nxt_hp = tower.resolve_shop(hp_cur.state, h_si, h_oi, origin)
                    if nxt_hp is None:
                        break
                    hp_cur = Node(nxt_hp, hp_cur, ("shop", h_si, h_oi))
                    if diagnostics is not None:
                        diagnostics.shop_buys += 1
            if hp_cur is not cur_node:
                b_hp = tower.resolve(hp_cur.state, boss_idx, boss_origin)
                if b_hp is not None:
                    _update_exit(Node(b_hp, hp_cur, boss_idx))

        for p_idx in range(max(last_pair_idx, 0), len(shop_opts)):
            si, oi, opt, origin = shop_opts[p_idx]
            if score_mode != "max_ad" and not boss_is_monster and opt.hp <= 0:
                continue
            # Defer pure-HP cashout to the loop above unless needed to survive a step
            if _is_pure_hp_opt(opt):
                if score_mode == "max_ad":
                    if strict_no_hp or cur_survives:
                        continue
                elif best_exit is not None or not boss_is_monster:
                    continue
            nxt = tower.resolve_shop(cst, si, oi, cst.at if analysis.shops[si].remote else origin)
            if nxt is None:
                continue
            if diagnostics is not None:
                diagnostics.shop_buys += 1
            key = (nxt.attack, nxt.defense, nxt.ward, nxt.shop_counts)
            if analysis.has_xp_shops:
                key += (nxt.xp, p_idx)
            if analysis.has_lp_shops:
                key += (nxt.lp, p_idx)
            prev = visited.get(key)
            if prev is not None and prev[0] >= nxt.hp and prev[1] >= nxt.gold:
                continue
            visited[key] = (nxt.hp, nxt.gold)
            uid += 1
            nxt_node = Node(nxt, cur_node, ("shop", si, oi))
            heappush(pq, (-_est_score(nxt), uid, p_idx, nxt_node))

    if diagnostics is not None:
        diagnostics.shop_cashout_pops += pops
    return best_exit


def _cashout_before_oneway(
    tower, analysis, node, vis, lost_shops, diagnostics=None,
    *, max_future_doors=None, score_mode="hp", strict_no_hp=False,
):
    """Liquidate surplus keys and spend funds at shops losing access past a one-way boundary."""
    shops = analysis.shops
    use_ward = getattr(analysis, "use_ward", False)
    if max_future_doors is None:
        max_future_doors = [
            (analysis.doors_by_color[c] & ~node.state.done).bit_count()
            for c in range(analysis.num_keys)
        ]
    liq_node = _liquidate_surplus_keys(tower, analysis, node, vis, max_future_doors, diagnostics)
    results = []
    seen = set()

    def _push_unique(cand):
        if cand is not node:
            cs = cand.state
            sig = (cs.attack, cs.defense, cs.ward, cs.hp, getattr(cs, "gold", 0), cs.xp, getattr(cs, "lp", 0))
            if sig not in seen:
                seen.add(sig)
                results.append(cand)

    if score_mode == "max_ad":
        for bias in (0.0, -0.08, 0.08):
            _push_unique(_greedy_ad_drain(
                tower, analysis, liq_node, vis, lost_shops, bias, diagnostics,
                strict_no_hp=strict_no_hp,
            ))

    boss_ev = tower.events[analysis.boss_index]
    if boss_ev.kind == "monster":
        bval = getattr(analysis, "boss_eval_value", boss_ev.value)
        cur = liq_node
        hit_zero_loss = False
        for _ in range(160):
            s = cur.state
            cur_loss = tower.battle_loss(bval, s.attack, s.defense, s.ward, hero_hp=s.hp)
            if cur_loss == 0:
                hit_zero_loss = True
                break
            sc = getattr(s, "shop_counts", ())
            best_atk, best_def = _best_pure_fixed_rates(analysis, vis, sc, s.done) if strict_no_hp else (None, None)
            best_opt = None
            best_score = -1.0
            for si in lost_shops:
                sh = shops[si]
                funds = _shop_balance(s, sh.currency)
                if funds <= 0:
                    continue
                orig = analysis.pick_shop_origin(vis, si, s.at)
                if orig is None:
                    continue
                for oi, opt in enumerate(sh.options):
                    if opt.keys:
                        continue
                    if strict_no_hp and _is_blocked_hp_opt_with_rates(
                        sh, oi, opt, sc, best_atk, best_def
                    ):
                        continue
                    cost = sh.price(oi, sc)
                    if cost <= 0 or cost > funds:
                        continue
                    if cur_loss is None:
                        if opt.attack <= 0:
                            continue
                        gain = float(opt.attack)
                    else:
                        nw = s.ward + (opt.ward if use_ward else 0)
                        new_loss = tower.battle_loss(
                            bval, s.attack + opt.attack, s.defense + opt.defense, nw, hero_hp=s.hp + opt.hp
                        )
                        red = max(0, cur_loss - new_loss) if new_loss is not None else 0
                        hp_add = 0 if strict_no_hp else max(0, opt.hp)
                        gain = float(red + hp_add)
                        if gain <= 0.0:
                            continue
                    sc_val = gain / cost
                    if sc_val > best_score:
                        best_score = sc_val
                        best_opt = (si, oi, orig)
            if best_opt is None:
                break
            si, oi, orig = best_opt
            nxt = tower.resolve_shop(cur.state, si, oi, cur.state.at if shops[si].remote else orig)
            if nxt is None:
                break
            cur = Node(nxt, cur, ("shop", si, oi))
            if diagnostics is not None:
                diagnostics.shop_buys += 1
        if hit_zero_loss:
            if score_mode == "max_ad":
                cur = _greedy_ad_drain(
                    tower, analysis, cur, vis, lost_shops, 0.0, diagnostics,
                    strict_no_hp=strict_no_hp,
                )
            else:
                for _ in range(160):
                    s = cur.state
                    sc = getattr(s, "shop_counts", ())
                    best_atk, best_def = _best_pure_fixed_rates(analysis, vis, sc, s.done) if strict_no_hp else (None, None)
                    best_opt = None
                    best_score = -1.0
                    for si in lost_shops:
                        sh = shops[si]
                        funds = _shop_balance(s, sh.currency)
                        if funds <= 0:
                            continue
                        orig = analysis.pick_shop_origin(vis, si, s.at)
                        if orig is None:
                            continue
                        for oi, opt in enumerate(sh.options):
                            if opt.keys:
                                continue
                            if strict_no_hp and _is_blocked_hp_opt_with_rates(
                                sh, oi, opt, sc, best_atk, best_def
                            ):
                                continue
                            cost = sh.price(oi, sc)
                            if cost <= 0 or cost > funds:
                                continue
                            w_val = opt.ward if use_ward else 0
                            sc_val = (opt.hp * 1.0 + (opt.attack + opt.defense + w_val) * 0.01) / cost
                            if sc_val > best_score:
                                best_score = sc_val
                                best_opt = (si, oi, orig)
                    if best_opt is None:
                        break
                    si, oi, orig = best_opt
                    nxt = tower.resolve_shop(cur.state, si, oi, cur.state.at if shops[si].remote else orig)
                    if nxt is None:
                        break
                    cur = Node(nxt, cur, ("shop", si, oi))
                    if diagnostics is not None:
                        diagnostics.shop_buys += 1
        _push_unique(cur)

    starts = (liq_node, node) if liq_node is not node else (node,)
    for base in starts:
        for prof in ("atk", "def", "bal", "hp"):
            if strict_no_hp and prof == "hp":
                continue
            cur = base
            for _ in range(120):
                s = cur.state
                best_opt = None
                best_score = -1.0
                sc = getattr(s, "shop_counts", ())
                best_atk, best_def = _best_pure_fixed_rates(analysis, vis, sc, s.done) if strict_no_hp else (None, None)
                for si in lost_shops:
                    sh = shops[si]
                    funds = _shop_balance(s, sh.currency)
                    if funds <= 0:
                        continue
                    orig = analysis.pick_shop_origin(vis, si, s.at)
                    if orig is None:
                        continue
                    for oi, opt in enumerate(sh.options):
                        if opt.keys:
                            continue
                        if strict_no_hp and _is_blocked_hp_opt_with_rates(
                            sh, oi, opt, sc, best_atk, best_def
                        ):
                            continue
                        cost = sh.price(oi, sc)
                        if cost <= 0 or cost > funds:
                            continue
                        w_val = opt.ward if use_ward else 0
                        if prof == "atk":
                            val = opt.attack * 1000.0 + w_val * 200.0 + opt.defense * 10.0 + opt.hp * 0.1
                        elif prof == "def":
                            val = opt.defense * 1000.0 + w_val * 200.0 + opt.attack * 10.0 + opt.hp * 0.1
                        elif prof == "bal":
                            val = (opt.attack + opt.defense + w_val * 0.5) * 500.0 + opt.hp * 0.1
                        else:
                            val = opt.hp * 1.0 + (opt.attack + opt.defense + w_val) * 0.01
                        score = val / cost
                        if score > best_score:
                            best_score = score
                            best_opt = (si, oi, orig)
                if best_opt is None:
                    break
                si, oi, orig = best_opt
                nxt = tower.resolve_shop(cur.state, si, oi, cur.state.at if shops[si].remote else orig)
                if nxt is None:
                    break
                cur = Node(nxt, cur, ("shop", si, oi))
                if diagnostics is not None:
                    diagnostics.shop_buys += 1
            _push_unique(cur)
    return results


def _cashout_before_scale(
    tower, analysis, node, vis, contact_mask=0, diagnostics=None, *, strict_no_hp=False
):
    """Spend funds & surplus keys (incl. optional-door surplus) before an ATK/DEF scale."""
    done = node.state.done
    keep_all = [
        (analysis.doors_by_color[c] & ~done).bit_count()
        for c in range(analysis.num_keys)
    ]
    keep_mand = [
        (analysis.mandatory_by_color[c] & ~done).bit_count()
        + sum(1 for cm in analysis.disjoint_cuts[c] if not (done & cm))
        for c in range(analysis.num_keys)
    ]
    starts = []
    if keep_mand != keep_all:
        liq_mand = _liquidate_surplus_keys(tower, analysis, node, vis, keep_mand, diagnostics)
        if liq_mand is not node:
            starts.append(liq_mand)
    liq_all = _liquidate_surplus_keys(tower, analysis, node, vis, keep_all, diagnostics)
    if liq_all is not node:
        starts.append(liq_all)
    starts.append(node)
    results = []
    seen = set()
    shops = analysis.shops
    vis_masks = analysis.shop_vis_mask
    mand_by_color = analysis.mandatory_by_color

    def _buy_frontier_mand_keys(base_node):
        if not contact_mask:
            return base_node
        cur = base_node
        for c in range(analysis.num_keys):
            if not (mand_by_color[c] & contact_mask):
                continue
            s = cur.state
            if c >= len(s.keys) or s.keys[c] != 0:
                continue
            sc = getattr(s, "shop_counts", ())
            best = None
            for si, sh in enumerate(shops):
                if not analysis.is_shop_avail(vis, s.done, si):
                    continue
                funds = _shop_balance(s, sh.currency)
                if funds <= 0:
                    continue
                orig = analysis.pick_shop_origin(vis, si, s.at)
                if orig is None:
                    continue
                for oi, opt in enumerate(sh.options):
                    ok = getattr(opt, "keys", ())
                    if len(ok) != 1 or ok[0][0] != c:
                        continue
                    q = ok[0][1]
                    if q <= 0:
                        continue
                    cost = sh.price(oi, sc)
                    if cost <= 0 or cost > funds:
                        continue
                    cand_key = (cost / q, si, oi)
                    if best is None or cand_key < best[0]:
                        best = (cand_key, si, oi, orig)
            if best is not None:
                _, si, oi, orig = best
                nxt = tower.resolve_shop(s, si, oi, s.at if shops[si].remote else orig)
                if nxt is not None:
                    cur = Node(nxt, cur, ("shop", si, oi))
                    if diagnostics is not None:
                        diagnostics.shop_buys += 1
        return cur

    def _push_unique(cand):
        if cand is not node:
            st = cand.state
            sig = (st.attack, st.defense, st.hp, getattr(st, "gold", 0), st.xp, getattr(st, "lp", 0))
            if sig not in seen:
                seen.add(sig)
                results.append(cand)

    for base in starts:
        _push_unique(base)
        drain_base = _buy_frontier_mand_keys(base)
        for bias in (0.0, -0.08, 0.08):
            _push_unique(_greedy_ad_drain(
                tower, analysis, drain_base, vis, None, bias, diagnostics,
                strict_no_hp=strict_no_hp,
            ))
    return results


def _has_expensive_key_shop(analysis):
    """Return True if any shop sells keys at a price exceeding the cheapest stat buy in the same currency."""
    shops = getattr(analysis, "shops", ())
    if not shops:
        return False
    counts = getattr(getattr(getattr(analysis, "tower", None), "initial", None), "shop_counts", ())
    min_stat_by_cur = {}
    max_key_by_cur = {}
    for sh in shops:
        cur = getattr(sh, "currency", "gold")
        for oi, opt in enumerate(getattr(sh, "options", ())):
            price = sh.price(oi, counts)
            if price <= 0:
                continue
            opt_keys = getattr(opt, "keys", ())
            if opt_keys and all(qty > 0 for _, qty in opt_keys):
                prev = max_key_by_cur.get(cur, 0)
                if price > prev:
                    max_key_by_cur[cur] = price
            elif (
                getattr(opt, "attack", 0) > 0
                or getattr(opt, "defense", 0) > 0
                or getattr(opt, "ward", 0) > 0
            ):
                prev = min_stat_by_cur.get(cur)
                if prev is None or price < prev:
                    min_stat_by_cur[cur] = price
    return any(
        max_price > min_stat_by_cur[cur]
        for cur, max_price in max_key_by_cur.items()
        if cur in min_stat_by_cur
    )


def _find_higher_tier_shop_milestones(analysis):
    """Return initially-unreachable higher-tier stat shops [(shop_idx, vis_mask)]
    for currencies with >=2 independent-counter (escalating) stat shops.
    """
    shops = getattr(analysis, "shops", ())
    vis_masks = getattr(analysis, "shop_vis_mask", ())
    tower = getattr(analysis, "tower", None)
    if len(shops) < 2 or len(vis_masks) != len(shops) or tower is None:
        return []
    init = tower.initial
    vis0, _, _ = analysis.init_reach(init.done, init.at)
    counts = getattr(init, "shop_counts", ())
    by_cur = {}
    for si, sh in enumerate(shops):
        if getattr(sh, "remote", False):
            continue
        vis_m = vis_masks[si]
        if not vis_m:
            continue
        cid = getattr(sh, "counter_id", -1)
        if cid < 0:
            continue
        max_gain = 0
        for oi, opt in enumerate(getattr(sh, "options", ())):
            price = sh.price(oi, counts)
            if price <= 0:
                continue
            if getattr(opt, "keys", ()):
                continue
            gain = (
                max(0, getattr(opt, "attack", 0))
                + max(0, getattr(opt, "defense", 0))
                + max(0, getattr(opt, "ward", 0))
            )
            if gain > max_gain:
                max_gain = gain
        if max_gain > 0:
            cur = getattr(sh, "currency", "gold")
            by_cur.setdefault(cur, []).append((si, cid, max_gain, vis_m))
    milestones = []
    for cur, entries in by_cur.items():
        distinct_cids = {cid for _, cid, _, _ in entries}
        if len(distinct_cids) < 2:
            continue
        min_gain = min(g for _, _, g, _ in entries)
        for si, cid, gain, vis_m in entries:
            if gain > min_gain and (vis_m & vis0) == 0:
                milestones.append((-gain, si, vis_m))
    milestones.sort()
    return [(si, vis_m) for _, si, vis_m in milestones]


def _retain_currency_pareto(entries, candidate, use_xp, use_lp=False):
    if not entries:
        return [candidate]

    def resources(entry):
        state = entry[0].state
        balances = (state.hp, state.gold)
        if use_xp:
            balances += (state.xp,)
        if use_lp:
            balances += (state.lp,)
        return balances

    def dominates(left, right):
        return (
            left.hp >= right.hp and left.gold >= right.gold
            and (not use_xp or left.xp >= right.xp)
            and (not use_lp or left.lp >= right.lp)
        )

    state = candidate[0].state
    kept = []
    for entry in entries:
        prior = entry[0].state
        if dominates(prior, state):
            return entries
        if not dominates(state, prior):
            kept.append(entry)
    kept.append(candidate)
    dimensions = 2 + use_xp + use_lp
    if len(kept) <= dimensions + (dimensions > 2):
        return kept
    balances = [resources(entry) for entry in kept]
    extrema = [
        max(range(len(kept)), key=lambda i: (balances[i][axis], balances[i]))
        for axis in range(dimensions)
    ]
    if dimensions > 2:
        extrema.append(max(range(len(kept)), key=lambda i: sum(balances[i])))
    return [kept[i] for i in dict.fromkeys(extrema)]


def _expand_shop_beam(tower, analysis, beam, width, priority_fn, sig_mask, sig_fn,
                      diagnostics=None, allow_hp_buys=False, select_fn=None, macro_fn=None,
                      score_mode="hp", macro_cap_frac=0.70, defer_hp_buys=False):
    """Expand intra-bucket reachable shop purchases (0-buy hoard, bursts, needed keys)."""
    shops = analysis.shops
    vis_masks = analysis.shop_vis_mask
    dedup = {}

    def _keep(entry):
        st = entry[0].state
        k = (st.done, entry[1], st.attack, st.defense, st.ward, st.keys, getattr(st, "shop_counts", ()))
        if analysis.has_xp_shops:
            k += (st.rank,)
        if getattr(analysis, "uses_s2_spatial", False):
            k += (
                tower.zero_hazard_vis(st.done, st.at) if getattr(tower, "cell_hazards", None) else entry[1],
                getattr(st, "bombs", 0),
            )
        prior = dedup.get(k, ())
        kept = _retain_currency_pareto(prior, entry, analysis.has_xp_shops, analysis.has_lp_shops)
        dedup[k] = kept
        if diagnostics is not None:
            dropped = 1 + len(prior) - len(kept)
            diagnostics.currency_pareto_dropped += dropped
            diagnostics.shop_candidates_pruned += dropped

    has_sell_shops = getattr(analysis, "has_key_sell_shops", False)
    strict_no_hp = (score_mode == "max_ad") and not allow_hp_buys
    for entry in beam:
        _keep(entry)
        node, vis, rc, blk, spares = entry
        s = node.state
        if not _has_shop_funds(analysis, s) and not (has_sell_shops and any(s.keys)):
            continue

        r_shops = [si for si in range(len(shops)) if analysis.is_shop_avail(vis, s.done, si)]
        if not r_shops:
            continue

        sc = getattr(s, "shop_counts", ())
        best_pure_atk, best_pure_def = _best_pure_fixed_rates(analysis, vis, sc, s.done) if strict_no_hp else (None, None)
        stat_cands = []
        key_cands = []
        sell_cands = []
        for si in r_shops:
            sh = shops[si]
            funds = _shop_balance(s, sh.currency)
            shop_wl = 0
            if getattr(tower, "cell_hazards", None):
                sc_cost = tower.shop_contact_cost(s.done, s.at, si)
                if sc_cost is None or sc_cost[1] >= s.hp:
                    continue
                origin, shop_wl = sc_cost[0], int(sc_cost[1])
            else:
                origin = analysis.pick_shop_origin(vis, si, s.at)
            if origin is None:
                continue
            if diagnostics is not None and funds > 0:
                diagnostics.shop_expansions += 1
                if sh.currency == "gold":
                    diagnostics.shop_gold_expansions += 1
                elif sh.currency == "xp":
                    diagnostics.shop_xp_expansions += 1
                elif sh.currency == "lp":
                    diagnostics.shop_lp_expansions += 1
            for oi, opt in enumerate(sh.options):
                cost = sh.price(oi, sc)
                if opt.keys:
                    if cost < 0 and any(qty < 0 for _, qty in opt.keys):
                        if all(s.keys[c_i] + qty >= 0 for c_i, qty in opt.keys):
                            sell_cands.append((si, oi, opt, origin, shop_wl))
                    elif 0 < cost <= funds and all(qty >= 0 for _, qty in opt.keys):
                        key_cands.append((si, oi, opt, origin, shop_wl))
                    continue
                if cost <= 0 or cost > funds:
                    continue
                if opt.attack > 0 or opt.defense > 0 or opt.ward > 0:
                    if strict_no_hp and _is_disguised_hp_opt_with_rates(
                        sh, oi, opt, sc, best_pure_atk, best_pure_def
                    ):
                        if diagnostics is not None:
                            diagnostics.shop_options_pruned += 1
                        continue
                    pricing = () if opt.cost is not None else sh.pricing
                    price_group = (sh.currency, sh.counter_id, pricing)
                    rewards = (opt.hp, opt.attack, opt.defense, opt.ward)
                    stat_cands.append((si, oi, cost, origin, price_group, rewards, shop_wl))

        contact_mask = rc & ~s.done
        contact_monsters = None
        for si, oi, cost, origin, price_group, rewards, shop_wl in stat_cands:
            is_fixed_opt = not price_group[2] or price_group[2][0] == "fixed"
            if analysis.is_symmetric and any(
                group2 == price_group and cost2 <= cost and wl2 <= shop_wl
                and all(a >= b for a, b in zip(rewards2, rewards))
                and (cost2 < cost or wl2 < shop_wl or rewards2 != rewards or (si2, oi2) < (si, oi))
                for si2, oi2, cost2, _, group2, rewards2, wl2 in stat_cands
            ):
                if diagnostics is not None:
                    diagnostics.shop_options_pruned += 1
                continue
            if (
                score_mode == "max_ad"
                and is_fixed_opt
                and rewards[1] + rewards[2] > 0
                and any(
                    (si2 != si or group2 != price_group)
                    and group2[0] == price_group[0]
                    and (not group2[2] or group2[2][0] == "fixed")
                    and cost2 > 0
                    and wl2 <= shop_wl
                    and (rewards2[1] > 0) == (rewards[1] > 0)
                    and (rewards2[2] > 0) == (rewards[2] > 0)
                    and (rewards2[1] + rewards2[2]) * cost > (rewards[1] + rewards[2]) * cost2
                    for si2, _, cost2, _, group2, rewards2, wl2 in stat_cands
                )
            ):
                if diagnostics is not None:
                    diagnostics.shop_options_pruned += 1
                continue

            def _is_nondec_pricing(pg):
                pr = pg[2]
                if not pr or pr[0] == "fixed":
                    return True
                if pr[0] in ("linear", "quadratic"):
                    return pr[2] >= 0
                if pr[0] == "square":
                    return pr[1] >= 0
                return False

            max_steps = 24
            if analysis.is_symmetric and is_fixed_opt and price_group[1] < 0 and cost > 0:
                for si2, oi2, cost2, _, group2, rewards2, wl2 in stat_cands:
                    if (
                        (si2, oi2) != (si, oi)
                        and group2[0] == price_group[0]
                        and group2[1] < 0
                        and (not group2[2] or group2[2][0] == "fixed")
                        and cost2 > cost
                        and wl2 <= shop_wl
                    ):
                        for k in range(2, max_steps + 1):
                            q = (k * cost) // cost2
                            if (
                                q > 0
                                and q * rewards2[0] >= k * rewards[0]
                                and q * rewards2[1] >= k * rewards[1]
                                and q * rewards2[2] >= k * rewards[2]
                                and q * rewards2[3] >= k * rewards[3]
                                and (
                                    q * cost2 < k * cost
                                    or q * rewards2[0] > k * rewards[0]
                                    or q * rewards2[1] > k * rewards[1]
                                    or q * rewards2[2] > k * rewards[2]
                                    or q * rewards2[3] > k * rewards[3]
                                )
                            ):
                                max_steps = k - 1
                                break
            elif analysis.is_symmetric and price_group[1] >= 0 and cost > 0 and _is_nondec_pricing(price_group):
                sh_cur = analysis.shops[si]
                base_cnt = s.shop_counts[price_group[1]] if price_group[1] < len(s.shop_counts) else 0
                cum_costs = [0] * (max_steps + 1)
                acc = 0
                pr_cur = sh_cur.pricing
                for k in range(1, max_steps + 1):
                    n_k = base_cnt + (k - 1)
                    if is_fixed_opt or not pr_cur or pr_cur[0] == "fixed":
                        step_c = cost
                    elif pr_cur[0] == "linear":
                        step_c = pr_cur[1] + pr_cur[2] * n_k
                    elif pr_cur[0] == "quadratic":
                        step_c = pr_cur[1] + pr_cur[2] * n_k * (n_k + 1) // 2
                    elif pr_cur[0] == "square":
                        step_c = pr_cur[1] * (n_k + 1) * (n_k + 1)
                    else:
                        step_c = cost
                    acc = (1 << 60) if step_c <= 0 else (acc + step_c)
                    cum_costs[k] = acc
                for si2, oi2, cost2, _, group2, rewards2, wl2 in stat_cands:
                    if (
                        (si2, oi2) != (si, oi)
                        and group2[0] == price_group[0]
                        and group2[1] != price_group[1]
                        and _is_nondec_pricing(group2)
                        and cost2 > 0
                        and wl2 <= shop_wl
                    ):
                        if (
                            cost2 <= cost
                            and rewards2[0] >= rewards[0]
                            and rewards2[1] >= rewards[1]
                            and rewards2[2] >= rewards[2]
                            and rewards2[3] >= rewards[3]
                            and (cost2 < cost or rewards2 != rewards)
                        ):
                            max_steps = 1
                            break
                        if cost2 > cost:
                            for k in range(2, max_steps + 1):
                                cc = cum_costs[k]
                                if (
                                    cost2 <= cc
                                    and rewards2[0] >= k * rewards[0]
                                    and rewards2[1] >= k * rewards[1]
                                    and rewards2[2] >= k * rewards[2]
                                    and rewards2[3] >= k * rewards[3]
                                    and (
                                        cost2 < cc
                                        or rewards2[0] > k * rewards[0]
                                        or rewards2[1] > k * rewards[1]
                                        or rewards2[2] > k * rewards[2]
                                        or rewards2[3] > k * rewards[3]
                                    )
                                ):
                                    max_steps = k - 1
                                    break
            steps = []
            cur = node
            is_gold_shop = shops[si].currency == "gold"
            for step_i in range(max_steps):
                nxt = tower.resolve_shop(
                    cur.state, si, oi, origin,
                    walk_loss=(shop_wl if step_i == 0 else 0),
                )
                if nxt is None:
                    break
                if is_gold_shop and not analysis.gold_feasible_for_keys(nxt):
                    break
                cur = Node(nxt, cur, ("shop", si, oi))
                steps.append(cur)
            if not steps:
                continue
            n_steps = len(steps)
            if diagnostics is not None:
                diagnostics.shop_buys += n_steps
            base_ks = set(range(1, min(4, n_steps) + 1))
            extra_ks = []
            if n_steps > 4:
                if n_steps >= 10:
                    base_ks.add(n_steps // 2)
                base_ks.add(n_steps)
                if contact_monsters is None:
                    contact_monsters = []
                    seen_vals = set()
                    rem_c = contact_mask & getattr(analysis, "monster_mask", 0)
                    events = getattr(tower, "events", ())
                    while rem_c and len(seen_vals) < 12:
                        ebit = rem_c & -rem_c
                        rem_c ^= ebit
                        m_i = ebit.bit_length() - 1
                        val = tower.effective_enemy(m_i, s.done) if tower.enemy_mutations else events[m_i].value
                        if val in seen_vals:
                            continue
                        seen_vals.add(val)
                        if len(val) >= 8:
                            e_hp, e_atk, e_def, _, _, magic, _, solid_gap = val[:8]
                        else:
                            e_hp, e_atk, e_def, _, _, magic, _ = val
                            solid_gap = 0
                        contact_monsters.append((e_hp, e_atk, e_def, magic, solid_gap))
                if contact_monsters:
                    opt = shops[si].options[oi]
                    extra_seen = set(base_ks)
                    if opt.attack > 0:
                        for e_hp, _, e_def, _, solid_gap in contact_monsters:
                            if s.attack <= e_def:
                                kb = (e_def - s.attack) // opt.attack + 1
                                if 1 <= kb <= n_steps and kb not in extra_seen:
                                    extra_seen.add(kb)
                                    extra_ks.append(kb)
                            elif solid_gap == 0:
                                cur_turns = (e_hp - 1) // (s.attack - e_def)
                                if cur_turns > 0:
                                    need_atk = e_def + (e_hp - 1) // cur_turns + 1
                                    if need_atk > s.attack:
                                        kt = (need_atk - s.attack + opt.attack - 1) // opt.attack
                                        if 1 <= kt <= n_steps and kt not in extra_seen:
                                            extra_seen.add(kt)
                                            extra_ks.append(kt)
                                    if cur_turns >= 2:
                                        need_atk2 = e_def + (e_hp - 1) // (cur_turns // 2 + 1) + 1
                                        if need_atk2 > s.attack:
                                            kh = (need_atk2 - s.attack + opt.attack - 1) // opt.attack
                                            if 1 <= kh <= n_steps and kh not in extra_seen:
                                                extra_seen.add(kh)
                                                extra_ks.append(kh)
                    if opt.defense > 0:
                        for pass_solid in (True, False):
                            for _, e_atk, _, magic, solid_gap in contact_monsters:
                                if (solid_gap > 0) != pass_solid or magic or s.defense >= e_atk:
                                    continue
                                kz = (e_atk - s.defense + opt.defense - 1) // opt.defense
                                if 1 <= kz <= n_steps and kz not in extra_seen:
                                    extra_seen.add(kz)
                                    extra_ks.append(kz)
            for k in sorted(base_ks | set(extra_ks[:2])):
                if diagnostics is not None:
                    diagnostics.shop_candidates_generated += 1
                # Stat offers leave both the completed events and key stock intact.
                _keep((steps[k - 1], vis, rc, blk, spares))
        use_kf_shop = (
            not getattr(analysis, "is_full_clear", True)
            and hasattr(analysis, "keys_feasible")
        )
        for si, oi, opt, origin, shop_wl in key_cands:
            needed = False
            for c_i, _ in opt.keys:
                rem_doors = (analysis.doors_by_color[c_i] & ~s.done).bit_count()
                if rem_doors == 0 or s.keys[c_i] >= rem_doors:
                    continue
                if s.keys[c_i] == 0 and bool(analysis.doors_by_color[c_i] & contact_mask):
                    needed = True
                    break
            if not needed:
                if diagnostics is not None:
                    diagnostics.shop_options_pruned += 1
                continue
            nxt = tower.resolve_shop(s, si, oi, origin, walk_loss=shop_wl)
            if nxt is None:
                continue
            if diagnostics is not None:
                diagnostics.shop_buys += 1
                diagnostics.shop_candidates_generated += 1
            if use_kf_shop:
                if analysis.keys_feasible(nxt):
                    _keep((Node(nxt, node, ("shop", si, oi)), vis, rc, blk, ()))
                elif diagnostics is not None:
                    diagnostics.key_feasibility_pruned += 1
                    diagnostics.shop_candidates_pruned += 1
            else:
                nsp = analysis.keys_spare(nxt)
                if nsp is not None:
                    _keep((Node(nxt, node, ("shop", si, oi)), vis, rc, blk, nsp))
                elif diagnostics is not None:
                    diagnostics.key_feasibility_pruned += 1
                    diagnostics.shop_candidates_pruned += 1
        for si, oi, opt, origin, shop_wl in sell_cands:
            cur = node
            sell_steps = []
            for step_i in range(16):
                nxt = tower.resolve_shop(
                    cur.state, si, oi,
                    cur.state.at if shops[si].remote else origin,
                    walk_loss=(shop_wl if step_i == 0 else 0),
                )
                if nxt is None:
                    break
                if use_kf_shop:
                    if not analysis.keys_feasible(nxt):
                        break
                    nsp = ()
                else:
                    nsp = analysis.keys_spare(nxt)
                    if nsp is None:
                        break
                cur = Node(nxt, cur, ("shop", si, oi))
                sell_steps.append((cur, vis, rc, blk, nsp))
            if sell_steps:
                keep_idxs = list(range(min(4, len(sell_steps))))
                if len(sell_steps) > 4:
                    keep_idxs.append(len(sell_steps) - 1)
                for k_idx in keep_idxs:
                    if diagnostics is not None:
                        diagnostics.shop_buys += 1
                        diagnostics.shop_candidates_generated += 1
                    _keep(sell_steps[k_idx])
            elif diagnostics is not None:
                diagnostics.key_feasibility_pruned += 1
                diagnostics.shop_candidates_pruned += 1

    out = [item for plist in dedup.values() for item in plist]
    cap = max(width * 2, width)
    if len(out) > cap:
        before_cap = len(out)
        selector = select_fn or select_diverse_beam
        if macro_fn is not None:
            out = selector(
                out, cap, sig_mask, priority_fn, sig_fn=sig_fn,
                macro_fn=macro_fn, macro_cap_frac=macro_cap_frac,
            )
        else:
            out = selector(out, cap, sig_mask, priority_fn, sig_fn=sig_fn)
        if diagnostics is not None:
            dropped = before_cap - len(out)
            diagnostics.beam_truncated_count += 1
            diagnostics.beam_dropped += dropped
            diagnostics.shop_candidates_pruned += dropped
    if allow_hp_buys and not strict_no_hp:
        max_pure_hp = max(
            (opt.hp for sh in shops for opt in sh.options
             if opt.hp > 0 and not opt.keys and opt.attack == 0 and opt.defense == 0 and opt.ward == 0),
            default=0,
        )
        if max_pure_hp > 0:
            hp_extra = []
            events = getattr(tower, "events", ())
            mmask = getattr(analysis, "monster_mask", 0)
            hp_cap = (2 if defer_hp_buys else 4) * max_pure_hp
            max_hp_steps = 2 if defer_hp_buys else 4
            for node, vis, rc, blk, spares in beam:
                s = node.state
                if not _has_shop_funds(analysis, s):
                    continue
                cm = (rc & ~s.done) & mmask
                if not cm:
                    continue
                has_near_lethal = False
                has_affordable = False
                rem = cm
                while rem:
                    eb = rem & -rem
                    rem ^= eb
                    m_i = eb.bit_length() - 1
                    m_val = tower.effective_enemy(m_i, s.done) if tower.enemy_mutations else events[m_i].value
                    loss = _tower_battle_loss(tower, m_val, s.attack, s.defense, s.ward, s.hp)
                    if loss is not None:
                        if loss < s.hp:
                            has_affordable = True
                            if defer_hp_buys:
                                break
                        elif loss < s.hp + hp_cap:
                            has_near_lethal = True
                            if not defer_hp_buys:
                                break
                if not has_near_lethal or (defer_hp_buys and has_affordable):
                    continue
                for si, sh in enumerate(shops):
                    if not analysis.is_shop_avail(vis, s.done, si) or _shop_balance(s, sh.currency) <= 0:
                        continue
                    hp_shop_wl = 0
                    if getattr(tower, "cell_hazards", None):
                        sc_cost = tower.shop_contact_cost(s.done, s.at, si)
                        if sc_cost is None or sc_cost[1] >= s.hp:
                            continue
                        origin, hp_shop_wl = sc_cost[0], int(sc_cost[1])
                    else:
                        origin = analysis.pick_shop_origin(vis, si, s.at)
                    if origin is None:
                        continue
                    for oi, opt in enumerate(sh.options):
                        if opt.hp <= 0 or opt.keys or opt.attack > 0 or opt.defense > 0 or opt.ward > 0:
                            continue
                        cur = node
                        for step_i in range(max_hp_steps):
                            nxt = tower.resolve_shop(
                                cur.state, si, oi,
                                cur.state.at if sh.remote else origin,
                                walk_loss=(hp_shop_wl if step_i == 0 else 0),
                            )
                            if nxt is None:
                                break
                            if sh.currency == "gold" and not analysis.gold_feasible_for_keys(nxt):
                                break
                            cur = Node(nxt, cur, ("shop", si, oi))
                            hp_extra.append((cur, vis, rc, blk, spares))
                            if diagnostics is not None:
                                diagnostics.shop_buys += 1
                                diagnostics.shop_candidates_generated += 1
            if hp_extra:
                out.extend(hp_extra[:width])
    return out


def _drink_leaf_potions(
    tower, analysis, node, vis, raw_contacts, blocked, avail_potions, target_opt=None
):
    """Consume deferred leaf HP potions on demand (all, or minimal to beat target_opt)."""
    cur_node = node
    cur_vis = vis
    cur_rc = raw_contacts
    cur_blk = blocked
    drunk_mask = 0
    events = tower.events
    opts = []
    rem = avail_potions & ~node.state.done
    while rem:
        pb = rem & -rem
        rem ^= pb
        pi = pb.bit_length() - 1
        hv = events[pi].value if events[pi].kind == "hp" else 0
        if hv > 0:
            opts.append((hv, pi))
    if not opts:
        return cur_node, cur_vis, cur_rc, cur_blk, 0

    step_reach_fn = getattr(analysis, "_step_reach_inc", analysis.step_reach)
    if target_opt is None:
        opts.sort(key=lambda item: item[1])
        for _, pi in opts:
            orig = analysis.pick_origin(cur_vis, pi)
            if orig is None:
                continue
            ns = tower.resolve(cur_node.state, pi, orig)
            if ns is None:
                continue
            nv, nc, nb = step_reach_fn(ns.done, ns.at, cur_vis, cur_rc, cur_blk, pi)
            if not analysis.is_symmetric and (cur_vis & ~nv):
                continue
            cur_node = Node(ns, cur_node, pi)
            cur_vis, cur_rc, cur_blk = nv, nc, nb
            drunk_mask |= 1 << pi
        return cur_node, cur_vis, cur_rc, cur_blk, drunk_mask

    base_loss, m_idx, _m_origin = target_opt
    is_vamp = bool(getattr(analysis, "vampire_mask", 0) & (1 << m_idx))
    while opts:
        mo = analysis.pick_origin(cur_vis, m_idx)
        if mo is not None and tower.resolve(cur_node.state, m_idx, mo) is not None:
            break
        if is_vamp:
            pick_pos = min(range(len(opts)), key=lambda k: (opts[k][0], opts[k][1]))
        else:
            need = max(base_loss + 1 - cur_node.state.hp, 1)
            below = [k for k, (hv, _) in enumerate(opts) if hv <= need]
            if below:
                pick_pos = max(below, key=lambda k: (opts[k][0], -opts[k][1]))
            else:
                pick_pos = min(range(len(opts)), key=lambda k: (opts[k][0], opts[k][1]))
        _, pi = opts[pick_pos]
        opts[pick_pos] = opts[-1]
        opts.pop()
        orig = analysis.pick_origin(cur_vis, pi)
        if orig is None:
            continue
        ns = tower.resolve(cur_node.state, pi, orig)
        if ns is None:
            continue
        nv, nc, nb = step_reach_fn(ns.done, ns.at, cur_vis, cur_rc, cur_blk, pi)
        if not analysis.is_symmetric and (cur_vis & ~nv):
            continue
        cur_node = Node(ns, cur_node, pi)
        cur_vis, cur_rc, cur_blk = nv, nc, nb
        drunk_mask |= 1 << pi
    return cur_node, cur_vis, cur_rc, cur_blk, drunk_mask


def _drink_zero_hazard_leaf_potions(
    tower, analysis, node, vis, raw_contacts, blocked, leaf_mask, *, min_needed_hp=None, survive_check=None, keep_vis_mask=None
):
    """Drink 0-walk-damage leaf potions (all if both bounds None, else smallest sufficient prefix)."""
    step_reach_fn = getattr(analysis, "_step_reach_inc", analysis.step_reach)
    has_hazards = bool(getattr(tower, "has_any_hazards", False) or getattr(tower, "cell_hazards", None))
    step_into_mask = getattr(tower, "step_into_item_mask", 0) | getattr(tower, "step_into_trigger_mask", 0)
    events = tower.events
    cands = []
    rem = leaf_mask & ~node.state.done
    cur_snipe0 = getattr(node.state, "snipe_pos", ())
    safe_vis = analysis.zero_hazard_reach(node.state.done, node.state.at, cur_snipe0)[0] if has_hazards else vis
    while rem:
        pb = rem & -rem
        rem ^= pb
        pi = pb.bit_length() - 1
        if has_hazards and (step_into_mask & pb) and tower.has_entry_check_block(events[pi].at, node.state.done, cur_snipe0):
            continue
        orig = analysis.pick_origin(safe_vis, pi)
        if orig is not None:
            cands.append((events[pi].value, pi, orig))
    if not cands:
        return node, vis, raw_contacts, blocked, False
    want_minimal = (min_needed_hp is not None) or (survive_check is not None)
    cands.sort(key=lambda x: x[0], reverse=(not want_minimal))
    drank = False
    for _, pi, _ in cands:
        if min_needed_hp is not None and node.state.hp > min_needed_hp:
            break
        if drank and survive_check is not None and survive_check(node.state):
            break
        sv = (
            analysis.zero_hazard_reach(node.state.done, node.state.at, getattr(node.state, "snipe_pos", ()))[0]
            if has_hazards
            else vis
        )
        orig = analysis.pick_origin(sv, pi)
        if orig is None:
            continue
        nxt = tower.resolve(node.state, pi, orig, walk_loss=0)
        if nxt is None:
            continue
        if not analysis.is_symmetric:
            nxt_sv = (
                analysis.zero_hazard_reach(nxt.done, nxt.at, getattr(nxt, "snipe_pos", ()))[0]
                if has_hazards
                else step_reach_fn(nxt.done, nxt.at, vis, raw_contacts, blocked, pi)[0]
            )
            if keep_vis_mask is not None:
                if not (nxt_sv & keep_vis_mask):
                    continue
            elif sv & ~nxt_sv:
                continue
        if not has_hazards:
            vis, raw_contacts, blocked = step_reach_fn(nxt.done, nxt.at, vis, raw_contacts, blocked, pi)
        node = Node(nxt, node, pi)
        drank = True
    if drank and has_hazards:
        vis, raw_contacts, blocked = analysis.init_reach(
            node.state.done, node.state.at, getattr(node.state, "snipe_pos", ()),
        )
    return node, vis, raw_contacts, blocked, drank


def _expand_node_s2(
    tower, analysis, node, vis, raw_contacts, blocked, allowed_door_mask,
    extra_door_mask, extra_doors=0, allowed_event_mask=None,
    diagnostics=None, score_mode="hp", allow_hp_buys=False, _ward_chain_depth=0,
    defer_hp_mult_tools=False,
):
    """Exact hazard-walk, bomb, and post-battle teleport expansion for S2 towers."""
    s = node.state
    cur_snipe0 = getattr(s, "snipe_pos", ())
    if hasattr(tower, "active_hazard_group_mask"):
        ahaz_s2 = (
            tower.active_hazard_group_mask(s.done, cur_snipe0)
            if getattr(tower, "has_any_hazards", False)
            else 0
        )
        real_hazards = bool(vis & ahaz_s2)
    else:
        real_hazards = bool(
            getattr(tower, "cell_hazards", None)
            or (getattr(tower, "zone_source_mask", 0) & ~s.done)
        )
    uses_dyn_walk = bool(getattr(tower, "uses_dynamic_walk", False)) and (
        bool(getattr(tower, "uses_pincer_state", False))
        or bool(getattr(tower, "uses_snipe_state", False))
        or real_hazards
    )
    has_hazards = real_hazards or uses_dyn_walk
    if uses_dyn_walk:
        h_contacts = tower.state_contacts(s, need_moves=False)
    elif has_hazards:
        h_contacts = {
            idx: (orig, wl, cur_snipe0)
            for idx, (orig, wl) in analysis.fast_hazard_contacts(s.done, s.at).items()
        }
    else:
        rem_rc = raw_contacts & ~s.done
        if allowed_event_mask is not None:
            rem_rc &= allowed_event_mask
        brk_m_s2 = getattr(tower, "breakable_mask", 0)
        if brk_m_s2 and (rem_rc & brk_m_s2):
            has_brk_s2 = any(
                sl < len(getattr(s, "tools", ()) or ()) and s.tools[sl] > 0
                for sl, sp in (getattr(tower, "spatial_tool_by_slot", None) or {}).items()
                if hasattr(sp, "target_filter")
            )
            if not has_brk_s2:
                rem_rc &= ~brk_m_s2
        def_pre_s2 = getattr(tower, "deferred_spawn_prereqs", None) or {}
        h_contacts = {}
        pick_o = analysis.pick_origin
        while rem_rc:
            eb_c = rem_rc & -rem_rc
            rem_rc ^= eb_c
            c_i = eb_c.bit_length() - 1
            if def_pre_s2:
                dreq_c = def_pre_s2.get(c_i, 0)
                if dreq_c and (s.done & dreq_c) != dreq_c:
                    continue
            orig_c = pick_o(vis, c_i)
            if orig_c is not None:
                h_contacts[c_i] = (orig_c, 0, cur_snipe0)
        if not h_contacts and not getattr(tower, "uses_spatial_tools", False):
            return

    extra_used = (s.done & extra_door_mask).bit_count() if extra_door_mask else 0
    extra_avail = extra_used < extra_doors
    events = tower.events
    boss_at = tower.boss_at
    required = tower.required
    is_full_clear = getattr(analysis, "is_full_clear", True)
    can_rank = s.rank < len(tower.growth)
    has_shops = getattr(analysis, "has_shops", False)
    has_tolls = getattr(analysis, "has_tolls", False)
    paid_trade_mask = getattr(analysis, "paid_trade_mask", 0)
    can_spend_currency = has_shops or has_tolls or bool(paid_trade_mask & ~s.done)
    has_key_sell_shops = getattr(analysis, "has_key_sell_shops", False)
    defer_opt = (
        (score_mode == "max_ad")
        or bool(getattr(analysis, "has_hp_punish", False))
        or bool(getattr(analysis, "has_self_destruct", False))
        or bool(getattr(analysis, "vampire_mask", 0))
    )
    step_reach_fn = analysis.step_reach
    use_keys_feasible = (
        not is_full_clear
        and hasattr(analysis, "keys_feasible")
    )
    keys_feasible_fn = analysis.keys_feasible if use_keys_feasible else None
    bombable_mask = getattr(tower, "bombable_mask", 0)
    zone_source_mask = getattr(tower, "zone_source_mask", 0)
    pincer_source_mask = getattr(tower, "pincer_source_mask", 0)
    snipe_mask = getattr(tower, "snipe_mask", 0)
    battle_choices = getattr(tower, "battle_choices", None) or {}
    battle_choice_mask = getattr(tower, "battle_choice_mask", 0)
    wand_heal = getattr(tower, "wand_heal", 0)
    step_into_mask = getattr(tower, "step_into_item_mask", 0) | getattr(tower, "step_into_trigger_mask", 0)
    temp_lock_trigger_mask = getattr(tower, "temp_lock_trigger_mask", 0)
    skip_non_free_mask = (
        getattr(analysis, "_collect_skip_mask", 0)
        | getattr(analysis, "dest_event_mask", 0)
        | temp_lock_trigger_mask
        | getattr(tower, "stat_reset_or_pct_mask", 0)
    )
    special_monster_mask = (
        zone_source_mask
        | pincer_source_mask
        | snipe_mask
        | tower.sentries
        | getattr(analysis, "prereq_sources", 0)
        | getattr(analysis, "dest_event_mask", 0)
        | battle_choice_mask
    )
    vamp_mask = getattr(analysis, "vampire_mask", 0)
    hp_punish_mask = getattr(analysis, "hp_punish_mask", vamp_mask)
    static_leaf_hp_mask = getattr(analysis, "leaf_hp_mask", 0)
    leaf_hp_mask = getattr(analysis, "bank_hp_mask", static_leaf_hp_mask)
    has_hp_punish = bool(getattr(analysis, "has_hp_punish", False))
    scale_mask = getattr(analysis, "scale_mask", 0)
    defer_leaf_hp = (
        bool(
            leaf_hp_mask
            and (
                (hp_punish_mask and (s.done & hp_punish_mask) != hp_punish_mask)
                or (scale_mask and (s.done & scale_mask) != scale_mask)
            )
        )
        if has_hp_punish
        else bool(hp_punish_mask and leaf_hp_mask and (s.done & hp_punish_mask) != hp_punish_mask)
    )
    high_purge_mask = getattr(analysis, "high_purge_mask", 0)
    ward_gem_mask = getattr(analysis, "ward_gem_mask", 0)
    leaf_ward_mask = getattr(analysis, "leaf_ward_mask", 0)
    defer_ward_gem = bool(high_purge_mask and ward_gem_mask and (s.done & high_purge_mask) != high_purge_mask)
    cur_bombs = getattr(s, "bombs", 0)
    g_contacts = analysis.group_contact_mask
    contact_mask = raw_contacts & ~s.done

    safe_vis_cache = {}

    def _safe_vis_and_contacts(pos, sn_pos=cur_snipe0):
        if not has_hazards:
            return vis, contact_mask
        ck = (tower.parts[pos], sn_pos)
        cached = safe_vis_cache.get(ck)
        if cached is not None:
            return cached
        sv, src = analysis.zero_hazard_reach(s.done, pos, sn_pos)
        res = (sv, src & ~s.done)
        safe_vis_cache[ck] = res
        return res

    uses_pincer = bool(getattr(tower, "uses_pincer_state", False))

    def _recontact(st, target_idx, fb_orig, fb_wl, fb_sn, prev_at=s.at, wide_snipe=False):
        if fb_sn == getattr(st, "snipe_pos", ()):
            sv_st = analysis.zero_hazard_reach(st.done, st.at, fb_sn)[0] if has_hazards else vis
            if fb_wl == 0 and (sv_st & (1 << tower.parts[fb_orig])):
                return (fb_orig, 0, fb_sn)
            if (not (uses_pincer and st.hp != s.hp)) and (sv_st & (1 << tower.parts[prev_at])):
                return (fb_orig, fb_wl, fb_sn)
        if uses_dyn_walk:
            if wide_snipe:
                return tower.state_contacts(st, need_moves=False, max_pops=600, max_pushes=6).get(target_idx)
            return tower.state_contacts(st, need_moves=False).get(target_idx)
        if not analysis.is_symmetric and st.at != s.at:
            it2 = analysis.fast_hazard_contacts(st.done, st.at).get(target_idx)
            return (it2[0], it2[1], fb_sn) if it2 is not None else None
        return (fb_orig, fb_wl, fb_sn)

    cur_safe_vis, cur_safe_contacts = _safe_vis_and_contacts(s.at, cur_snipe0)
    avail_leaf_hp = (cur_safe_contacts & leaf_hp_mask) if defer_leaf_hp else 0
    if avail_leaf_hp and allowed_event_mask is not None:
        avail_leaf_hp &= allowed_event_mask
    if avail_leaf_hp and has_hazards and step_into_mask:
        chk_rem = avail_leaf_hp & step_into_mask
        while chk_rem:
            pb_c = chk_rem & -chk_rem
            chk_rem ^= pb_c
            if tower.has_entry_check_block(events[pb_c.bit_length() - 1].at, s.done, cur_snipe0):
                avail_leaf_hp ^= pb_c
    avail_bank_hp = (leaf_hp_mask & ~s.done) if (defer_leaf_hp and has_hp_punish) else 0
    if avail_bank_hp and allowed_event_mask is not None:
        avail_bank_hp &= allowed_event_mask
    max_zero_bank_gain = analysis.rem_potions(analysis.all_events_mask & ~avail_leaf_hp) if avail_leaf_hp else 0
    direct_haz_nets = (
        sorted(
            (
                events[pi].value - pwl
                for pi, (_, pwl, _) in h_contacts.items()
                if ((avail_bank_hp & ~avail_leaf_hp) & (1 << pi)) and pwl < s.hp and events[pi].value > pwl
            ),
            reverse=True,
        )
        if avail_bank_hp
        else ()
    )
    direct_haz_gain = sum(direct_haz_nets)
    top2_haz_gain = sum(direct_haz_nets[:2])
    probe_bank_gain = max_zero_bank_gain + direct_haz_gain

    if getattr(tower, "uses_spatial_tools", False):
        cur_sp_tools = getattr(s, "tools", ())
        for sp_slot, sp_spec in tower.spatial_tool_by_slot.items():
            if sp_slot >= len(cur_sp_tools) or cur_sp_tools[sp_slot] < 1:
                continue
            sp_scope = getattr(sp_spec, "scope", None)
            if sp_scope == "FACING_1":
                f_mask = tower.breakable_by_filter.get(sp_spec.target_filter, 0) & ~s.done
                has_pos_tools = (
                    getattr(getattr(tower, "bomb_spec", None), "scope", None) == "ADJ_4"
                    or any(
                        hasattr(sp2, "mode")
                        or hasattr(sp2, "distance")
                        or getattr(sp2, "scope", None) == "ADJ_4"
                        for sp2 in tower.spatial_tool_by_slot.values()
                    )
                )
                can_dedup_break = (not has_hazards) and (not has_pos_tools) and (not step_into_mask)
                seen_break_sigs = set() if can_dedup_break else None
                for b_idx, (b_orig, b_wl, b_sn) in h_contacts.items():
                    if not (f_mask & (1 << b_idx)) or b_wl >= s.hp:
                        continue
                    nxt_br = tower.resolve_break(s, sp_slot, b_orig, target_idx=b_idx, walk_loss=b_wl, snipe_pos=b_sn)
                    if nxt_br is not None:
                        nv, nc, nb = step_reach_fn(nxt_br.done, nxt_br.at, vis, raw_contacts, blocked, b_idx)
                        if can_dedup_break and b_wl == 0 and not (skip_non_free_mask & (1 << b_idx)):
                            g_b = analysis.event_group[b_idx]
                            self_gbit = (1 << g_b) if g_b >= 0 else 0
                            new_vis = (nv & ~vis) & ~self_gbit
                            new_cnt = (nc & ~nxt_br.done) & ~raw_contacts
                            if new_vis == 0 and new_cnt == 0 and events[b_idx].at != tower.exit_at:
                                continue
                            br_sig = (new_vis, new_cnt)
                            if br_sig in seen_break_sigs:
                                continue
                            seen_break_sigs.add(br_sig)
                        yield collect_free(
                            tower, analysis, Node(nxt_br, node, ("break", sp_slot, b_orig, b_idx)), nv, nc, nb,
                            allowed_event_mask, defer_leaf_hp=defer_opt,
                        )
            elif sp_scope == "ADJ_4":
                f_mask = tower.breakable_by_filter.get(sp_spec.target_filter, 0) & ~s.done
                seen_origs = {}
                for b_idx, (b_orig, b_wl, b_sn) in h_contacts.items():
                    if not (f_mask & (1 << b_idx)) or b_wl >= s.hp:
                        continue
                    prev_o = seen_origs.get(b_orig)
                    if prev_o is None or b_wl < prev_o[0]:
                        seen_origs[b_orig] = (b_wl, b_sn)
                for b_orig, (b_wl, b_sn) in seen_origs.items():
                    nxt_br = tower.resolve_break(s, sp_slot, b_orig, target_idx=None, walk_loss=b_wl, snipe_pos=b_sn)
                    if nxt_br is not None:
                        nv, nc, nb = analysis.init_reach(nxt_br.done, nxt_br.at, getattr(nxt_br, "snipe_pos", ()))
                        yield collect_free(
                            tower, analysis, Node(nxt_br, node, ("break", sp_slot, b_orig, None)), nv, nc, nb,
                            allowed_event_mask, defer_leaf_hp=defer_opt,
                        )
            elif sp_scope == "FLOOR_ALL":
                seen_floors = {}
                vis_iter = cur_safe_vis if has_hazards else vis
                while vis_iter:
                    gbit = vis_iter & -vis_iter
                    vis_iter ^= gbit
                    g_cells = tower.groups[gbit.bit_length() - 1]
                    if not g_cells:
                        continue
                    rep = g_cells[0]
                    fnum = rep[0]
                    if fnum in seen_floors:
                        continue
                    if tower.breakable_by_floor_filter.get((fnum, sp_spec.target_filter), 0) & ~s.done:
                        seen_floors[fnum] = rep
                for f_orig in seen_floors.values():
                    nxt_br = tower.resolve_break(s, sp_slot, f_orig, target_idx=None, walk_loss=0, snipe_pos=cur_snipe0)
                    if nxt_br is not None:
                        nv, nc, nb = analysis.init_reach(nxt_br.done, nxt_br.at, getattr(nxt_br, "snipe_pos", ()))
                        yield collect_free(
                            tower, analysis, Node(nxt_br, node, ("break", sp_slot, f_orig, None)), nv, nc, nb,
                            allowed_event_mask, defer_leaf_hp=defer_opt,
                        )
            elif hasattr(sp_spec, "mode"):
                best_by_dest_g = {}
                vis_iter = cur_safe_vis if has_hazards else vis
                parts = tower.parts
                while vis_iter:
                    gbit = vis_iter & -vis_iter
                    vis_iter ^= gbit
                    for f_orig in tower.groups[gbit.bit_length() - 1]:
                        dest = tower.fly_destination(s, sp_slot, f_orig)
                        if dest is None:
                            continue
                        dg = parts.get(dest)
                        if dg is None or (vis & (1 << dg)) or dg in best_by_dest_g:
                            continue
                        best_by_dest_g[dg] = f_orig
                for f_orig in best_by_dest_g.values():
                    nxt_fl = tower.resolve_fly(s, sp_slot, f_orig, walk_loss=0, snipe_pos=cur_snipe0)
                    if nxt_fl is not None:
                        nv, nc, nb = analysis.init_reach(nxt_fl.done, nxt_fl.at, getattr(nxt_fl, "snipe_pos", ()))
                        yield collect_free(
                            tower, analysis, Node(nxt_fl, node, ("fly", sp_slot, f_orig)), nv, nc, nb,
                            allowed_event_mask, defer_leaf_hp=defer_opt,
                        )
            elif hasattr(sp_spec, "distance"):
                best_by_dest_g = {}
                vis_iter = cur_safe_vis if has_hazards else vis
                parts = tower.parts
                while vis_iter:
                    gbit = vis_iter & -vis_iter
                    vis_iter ^= gbit
                    for j_orig in tower.groups[gbit.bit_length() - 1]:
                        for j_dir in ("up", "down", "left", "right"):
                            dest = tower.jump_destination(s, sp_slot, j_orig, j_dir)
                            if dest is None:
                                continue
                            dg = parts.get(dest)
                            if dg is None or (vis & (1 << dg)) or dg in best_by_dest_g:
                                continue
                            best_by_dest_g[dg] = (j_orig, j_dir)
                for j_orig, j_dir in best_by_dest_g.values():
                    nxt_jp = tower.resolve_jump(s, sp_slot, j_orig, j_dir, walk_loss=0, snipe_pos=cur_snipe0)
                    if nxt_jp is not None:
                        nv, nc, nb = analysis.init_reach(nxt_jp.done, nxt_jp.at, getattr(nxt_jp, "snipe_pos", ()))
                        yield collect_free(
                            tower, analysis, Node(nxt_jp, node, ("jump", sp_slot, j_orig, j_dir)), nv, nc, nb,
                            allowed_event_mask, defer_leaf_hp=defer_opt,
                        )
            elif hasattr(sp_spec, "door_color"):
                seen_floors = set()
                vis_iter = cur_safe_vis if has_hazards else vis
                while vis_iter:
                    gbit = vis_iter & -vis_iter
                    vis_iter ^= gbit
                    g_cells = tower.groups[gbit.bit_length() - 1]
                    if not g_cells:
                        continue
                    d_orig = g_cells[0]
                    if d_orig[0] in seen_floors:
                        continue
                    seen_floors.add(d_orig[0])
                    nxt_od = tower.resolve_open_floor_doors(s, sp_slot, d_orig, walk_loss=0, snipe_pos=cur_snipe0)
                    if nxt_od is not None:
                        if allowed_event_mask is not None and not ((nxt_od.done & ~s.done) & allowed_event_mask):
                            continue
                        nv, nc, nb = analysis.init_reach(nxt_od.done, nxt_od.at, getattr(nxt_od, "snipe_pos", ()))
                        yield collect_free(
                            tower, analysis, Node(nxt_od, node, ("open_floor_doors", sp_slot, d_orig)), nv, nc, nb,
                            allowed_event_mask, defer_leaf_hp=defer_opt,
                        )
    probe_hp_cap = (
        550
        if (bool(getattr(tower, "uses_snipe_state", False)) and s.at[0] in getattr(tower, "snipe_floors", ()))
        else 320
    )
    if uses_dyn_walk and probe_bank_gain > 0 and s.hp <= probe_hp_cap:
        probe_hc = tower.state_contacts(replace(s, hp=s.hp + probe_bank_gain), need_moves=False)
        if len(probe_hc) > len(h_contacts):
            merged_hc = dict(h_contacts)
            for k_idx, (p_orig, p_wl, p_sn) in probe_hc.items():
                if k_idx not in merged_hc:
                    merged_hc[k_idx] = (p_orig, max(s.hp, p_wl), p_sn)
            h_contacts = merged_hc
    if not h_contacts:
        return
    max_haz_bank_gain = (
        sum(
            events[pi].value - pwl
            for pi, (_, pwl, _) in h_contacts.items()
            if ((avail_bank_hp & ~avail_leaf_hp) & (1 << pi)) and events[pi].value > pwl
        )
        if avail_bank_hp
        else 0
    )
    max_reach_bank_gain = max_zero_bank_gain + max_haz_bank_gain
    has_direct_haz_pot = direct_haz_gain > 0
    uses_sn_tower = bool(getattr(tower, "uses_snipe_state", False))
    init_sp_tower = getattr(tower, "init_snipe_pos", ())
    ns_blk_base = (
        _remaining_or(tower._ns_block_all, tower._ns_block_tables, s.done)
        if (uses_sn_tower and has_hazards)
        else 0
    )
    if uses_sn_tower and has_hazards:
        for gbit_e, req_e in tower._ns_extra_blocked:
            if (s.done & req_e) != req_e:
                ns_blk_base |= gbit_e
        if getattr(tower, "uses_any_blocked", False):
            ns_blk_base |= tower._any_blocked_group_mask(s.done)
    safe_blk_cache = {}

    def _safe_blocked_mask(p_sn):
        cached_sb = safe_blk_cache.get(p_sn)
        if cached_sb is not None:
            return cached_sb
        if uses_sn_tower and p_sn and p_sn != init_sp_tower:
            sb = ns_blk_base
            for slot_s, sp_cell in enumerate(p_sn):
                if sp_cell is not None and not (s.done & (1 << tower.snipe_indices[slot_s])):
                    sb |= 1 << tower.parts[sp_cell]
        else:
            sb = blocked
        sb |= tower.active_hazard_group_mask(s.done, p_sn)
        safe_blk_cache[p_sn] = sb
        return sb

    def _potion_unlocks(p_idx, p_bit, p_orig, p_wl, p_sn):
        if p_bit & static_leaf_hp_mask:
            return False
        g = analysis.event_group[p_idx]
        if g < 0:
            return False
        if (analysis._edges[g] & ~(vis | blocked)) or (g_contacts[g] & ~(s.done | contact_mask)):
            return True
        if (
            has_hazards
            and p_wl == 0
            and not ((step_into_mask & p_bit) and tower.has_entry_check_block(events[p_idx].at, s.done, p_sn))
        ):
            o_sv, o_sc = _safe_vis_and_contacts(p_orig, p_sn)
            sb = _safe_blocked_mask(p_sn)
            if (analysis._edges[g] & ~(o_sv | sb)) or (g_contacts[g] & ~(s.done | o_sc)):
                return True
        return False

    def _drink_profitable_bank_for_target(base_n, base_v, base_rc, base_blk, t_idx, t_orig, t_wl, t_sn):
        t_keep_mask = (1 << tower.parts[t_orig]) if (t_wl == 0 and t_orig in tower.parts) else None

        def _sweep_zero_hazard_cluster(start_n, keep_m=None):
            cur_n = start_n
            while True:
                st_z = cur_n.state
                rem_z = leaf_hp_mask & ~st_z.done
                if allowed_event_mask is not None:
                    rem_z &= allowed_event_mask
                if not rem_z:
                    break
                if has_hazards:
                    sp_z = getattr(st_z, "snipe_pos", ())
                    _, z_sc = analysis.zero_hazard_reach(st_z.done, st_z.at, sp_z)
                    loc_z = z_sc & rem_z
                    if loc_z and step_into_mask:
                        chk_z = loc_z & step_into_mask
                        while chk_z:
                            zb = chk_z & -chk_z
                            chk_z ^= zb
                            if tower.has_entry_check_block(events[zb.bit_length() - 1].at, st_z.done, sp_z):
                                loc_z ^= zb
                else:
                    _, z_rc, _ = analysis.init_reach(st_z.done, st_z.at, getattr(st_z, "snipe_pos", ()))
                    loc_z = z_rc & rem_z
                if not loc_z:
                    break
                nxt_n, _, _, _, drank_z = _drink_zero_hazard_leaf_potions(
                    tower, analysis, cur_n, base_v, base_rc, base_blk, loc_z, keep_vis_mask=keep_m
                )
                if not drank_z or nxt_n.state.done == st_z.done:
                    break
                cur_n = nxt_n
            return cur_n

        c_node, c_vis, c_rc, c_blk = _sweep_zero_hazard_cluster(base_n, t_keep_mask), base_v, base_rc, base_blk
        rc_cur = _recontact(c_node.state, t_idx, t_orig, t_wl, t_sn)
        if (rc_cur is None or rc_cur[1] >= c_node.state.hp) and has_hp_punish and has_direct_haz_pot:
            def _reach_t(st):
                rct = _recontact(st, t_idx, t_orig, t_wl, t_sn)
                return rct is not None and rct[1] < st.hp

            c_node, c_vis, c_rc, c_blk, _ = _drink_minimal_hazard_bank(
                c_node, c_vis, c_rc, c_blk, _reach_t
            )
            rc_cur = _recontact(c_node.state, t_idx, t_orig, t_wl, t_sn)
        if rc_cur is None or not has_hp_punish:
            return c_node, c_vis, c_rc, c_blk, rc_cur
        while True:
            cst = c_node.state
            rem_bank = leaf_hp_mask & ~cst.done
            if allowed_event_mask is not None:
                rem_bank &= allowed_event_mask
            if not rem_bank:
                break
            cur_net = cst.hp - rc_cur[1]
            if uses_dyn_walk:
                hc_map = tower.state_contacts(cst, need_moves=False, max_pops=600, max_pushes=6)
            elif has_hazards:
                cur_sp = getattr(cst, "snipe_pos", ())
                hc_map = {
                    k_i: (v_o, v_wl, cur_sp)
                    for k_i, (v_o, v_wl) in analysis.fast_hazard_contacts(cst.done, cst.at).items()
                }
            else:
                break
            cst_grp = tower.parts[cst.at]
            cur_sp0 = getattr(cst, "snipe_pos", ())
            cand_pots = [
                (
                    1
                    if (
                        analysis.is_symmetric
                        or bool(analysis.init_reach(cst.done | (1 << pi), events[pi].at, psn)[0] & (1 << cst_grp))
                    )
                    else 0,
                    1 if events[pi].value > pwl else 0,
                    -sum(1 for a_s, b_s in zip(psn, cur_sp0) if a_s != b_s) if (uses_dyn_walk and cur_sp0 and psn) else 0,
                    events[pi].value - pwl,
                    pi,
                    po,
                    pwl,
                    psn,
                )
                for pi, (po, pwl, psn) in hc_map.items()
                if (rem_bank & (1 << pi)) and pwl < cst.hp
            ]
            if not cand_pots:
                break
            cand_pots.sort(reverse=True)
            best_step = None
            tried_neg_grps = set()
            for _, _, _, est_net, pi, po, pwl, psn in cand_pots:
                if est_net <= 0:
                    p_grp = tower.parts[events[pi].at]
                    if p_grp in tried_neg_grps:
                        continue
                    tried_neg_grps.add(p_grp)
                pnxt = tower.resolve(cst, pi, po, walk_loss=pwl, snipe_pos=psn)
                if pnxt is None:
                    continue
                p_node = _sweep_zero_hazard_cluster(Node(pnxt, c_node, pi))
                p_fin = p_node.state
                rc_next = _recontact(p_fin, t_idx, rc_cur[0], rc_cur[1], rc_cur[2], prev_at=cst.at, wide_snipe=True)
                if rc_next is None or rc_next[1] >= p_fin.hp:
                    continue
                if (p_fin.hp - rc_next[1]) > cur_net:
                    best_step = (p_node, rc_next)
                    break
            if best_step is None:
                break
            c_node, rc_cur = best_step
        if c_node is not base_n:
            c_vis, c_rc, c_blk = analysis.init_reach(
                c_node.state.done, c_node.state.at, getattr(c_node.state, "snipe_pos", ()),
            )
        return c_node, c_vis, c_rc, c_blk, rc_cur

    def _drink_minimal_hazard_bank(base_n, base_v, base_rc, base_blk, survive_fn):
        if not has_hp_punish:
            return base_n, base_v, base_rc, base_blk, False
        c_node = base_n
        drank_any = False
        steps_h = 0
        while steps_h < 2 and not survive_fn(c_node.state):
            steps_h += 1
            cst = c_node.state
            rem_bank = leaf_hp_mask & ~cst.done
            if allowed_event_mask is not None:
                rem_bank &= allowed_event_mask
            if not rem_bank:
                break
            if cst is s:
                hc_map = h_contacts
            elif uses_dyn_walk:
                hc_map = tower.state_contacts(cst, need_moves=False)
            elif has_hazards:
                cur_sp = getattr(cst, "snipe_pos", ())
                hc_map = {
                    k_i: (v_o, v_wl, cur_sp)
                    for k_i, (v_o, v_wl) in analysis.fast_hazard_contacts(cst.done, cst.at).items()
                }
            else:
                break
            start_grp0 = tower.parts[cst.at]
            cands_h = []
            for pi, (po, pwl, psn) in hc_map.items():
                if not (rem_bank & (1 << pi)) or pwl >= cst.hp:
                    continue
                pnxt = tower.resolve(cst, pi, po, walk_loss=pwl, snipe_pos=psn)
                if pnxt is None or pnxt.hp <= cst.hp:
                    continue
                if not analysis.is_symmetric:
                    fv1 = analysis.init_reach(pnxt.done, pnxt.at, getattr(pnxt, "snipe_pos", ()))[0]
                    if not (fv1 & (1 << start_grp0)):
                        continue
                cands_h.append((pwl, pnxt.hp - cst.hp, pi, pnxt))
            if not cands_h:
                break
            cands_h.sort(key=lambda x: (x[0], x[1]))
            _, _, pi_pick, pnxt_pick = cands_h[0]
            c_node = Node(pnxt_pick, c_node, pi_pick)
            drank_any = True
        if drank_any:
            base_v, base_rc, base_blk = analysis.init_reach(
                c_node.state.done, c_node.state.at, getattr(c_node.state, "snipe_pos", ()),
            )
        return c_node, base_v, base_rc, base_blk, drank_any

    def _heal_with_min_wands(base_n, min_needed_hp):
        bs_st = base_n.state
        if wand_heal <= 0 or getattr(bs_st, "wands", 0) <= 0:
            return None
        if bs_st.hp > min_needed_hp:
            return base_n
        k = (min_needed_hp + 1 - bs_st.hp + wand_heal - 1) // wand_heal
        if k <= 0 or k > bs_st.wands:
            return None
        ws = tower.resolve_wand(bs_st, k)
        if ws is None:
            return None
        return Node(ws, base_n, ("use_wand", k))

    def _heal_vamp_with_min_wands(base_n, m_idx, orig, wloss, sn_pos, c_idx=None):
        bs_st = base_n.state
        w_avail = getattr(bs_st, "wands", 0)
        if wand_heal <= 0 or w_avail <= 0:
            return None
        lo, hi = 1, w_avail
        ans = None
        while lo <= hi:
            mid = (lo + hi) // 2
            ws = tower.resolve_wand(bs_st, mid)
            ok = False
            if ws is not None:
                rc_w = _recontact(ws, m_idx, orig, wloss, sn_pos)
                if rc_w is not None and rc_w[1] < ws.hp:
                    ok = tower.resolve(
                        ws, m_idx, rc_w[0], walk_loss=rc_w[1], choice_idx=c_idx, snipe_pos=rc_w[2]
                    ) is not None
            if ok:
                ans = Node(ws, base_n, ("use_wand", mid))
                hi = mid - 1
            else:
                lo = mid + 1
        return ans

    yielded_any = False
    seen_s2_farm_clones = set()
    s2_clone_block_mask = (
        special_monster_mask
        | temp_lock_trigger_mask
        | getattr(tower, "forbid_source_mask", 0)
        | getattr(tower, "magic_immune_dep_mask", 0)
    )
    for idx, (origin, walk_loss, arr_snipe) in h_contacts.items():
        ebit = 1 << idx
        if allowed_event_mask is not None and not (allowed_event_mask & ebit):
            continue
        if defer_leaf_hp:
            if has_hp_punish:
                if (avail_bank_hp & ebit) and not _potion_unlocks(idx, ebit, origin, walk_loss, arr_snipe):
                    continue
            elif avail_leaf_hp & ebit:
                continue
        e = events[idx]
        if uses_dyn_walk and s2_should_prune_loss_potion(
            tower,
            analysis,
            e,
            idx,
            ebit,
            walk_loss,
            arr_snipe,
            cur_snipe0,
            _potion_unlocks,
            origin,
            state=s,
            cur_safe_vis=cur_safe_vis,
        ):
            continue
        if e.at == boss_at:
            if (s.done & required) == required:
                b_node, b_vis, b_rc, b_blk = node, vis, raw_contacts, blocked
                b_rc_target = (origin, walk_loss, arr_snipe)
                if avail_leaf_hp or avail_bank_hp:
                    b_node, b_vis, b_rc, b_blk, b_rc_target = _drink_profitable_bank_for_target(
                        b_node, b_vis, b_rc, b_blk, idx, origin, walk_loss, arr_snipe
                    )
                    if b_rc_target is None:
                        continue
                if defer_ward_gem and not (high_purge_mask & ebit):
                    _, b_sc = _safe_vis_and_contacts(b_node.state.at, getattr(b_node.state, "snipe_pos", ()))
                    avail_ward = b_sc & ward_gem_mask & ~b_node.state.done
                    if allowed_event_mask is not None:
                        avail_ward &= allowed_event_mask
                    if avail_ward:
                        b_node, b_vis, b_rc, b_blk, _ = _drink_zero_hazard_leaf_potions(
                            tower, analysis, b_node, b_vis, b_rc, b_blk, avail_ward
                        )
                bs = b_node.state
                if uses_dyn_walk:
                    b_sc_map = tower.state_contacts(bs, need_moves=False, max_pops=600, max_pushes=6)
                    if idx not in b_sc_map:
                        continue
                    b_orig, b_wloss, b_snipe = b_sc_map[idx]
                else:
                    b_contacts = analysis.fast_hazard_contacts(bs.done, bs.at)
                    if idx not in b_contacts:
                        continue
                    b_orig, b_wloss = b_contacts[idx]
                    b_snipe = getattr(bs, "snipe_pos", ())
                b_has_assets = has_shops and (_has_shop_funds(analysis, bs) or (has_key_sell_shops and any(bs.keys)))
                if b_has_assets and b_wloss == 0 and b_wloss < bs.hp and not uses_dyn_walk:
                    b_sv = tower.zero_hazard_vis(bs.done, bs.at) if has_hazards else b_vis
                    best_boss = _cashout_before_boss(
                        tower, analysis, b_node, b_sv, idx, b_orig, diagnostics,
                        score_mode=score_mode, allow_hp_buys=allow_hp_buys, is_final_boss=True,
                    )
                    if best_boss is not None:
                        yielded_any = True
                        yield best_boss, 0, 0, 0
                        continue
                b_cidx = None
                if idx in battle_choices:
                    b_cidx = max(range(len(battle_choices[idx])), key=lambda ci: battle_choices[idx][ci][0])
                b_parent = b_node
                nxt = (
                    tower.resolve(bs, idx, b_orig, walk_loss=b_wloss, choice_idx=b_cidx, snipe_pos=b_snipe)
                    if b_wloss < bs.hp
                    else None
                )
                if nxt is None and wand_heal > 0 and getattr(bs, "wands", 0) > 0:
                    if e.kind == "monster":
                        if ebit & vamp_mask or uses_dyn_walk:
                            w_node = _heal_vamp_with_min_wands(b_node, idx, b_orig, b_wloss, b_snipe, c_idx=b_cidx)
                        else:
                            m_val = tower.effective_enemy(idx, bs.done) if tower.enemy_mutations else e.value
                            b_loss = _tower_battle_loss(
                                tower, m_val, bs.attack, bs.defense, bs.ward, bs.hp, getattr(bs, "hatred", 0)
                            )
                            w_node = _heal_with_min_wands(b_node, b_wloss + b_loss) if b_loss is not None else None
                    else:
                        w_node = _heal_with_min_wands(b_node, b_wloss)
                    if w_node is not None:
                        rc_bw = _recontact(w_node.state, idx, b_orig, b_wloss, b_snipe)
                        if rc_bw is not None and rc_bw[1] < w_node.state.hp:
                            b_parent = w_node
                            nxt = tower.resolve(
                                w_node.state, idx, rc_bw[0], walk_loss=rc_bw[1], choice_idx=b_cidx, snipe_pos=rc_bw[2]
                            )
                if nxt is not None:
                    yielded_any = True
                    b_ev = ("battle_choice", idx, b_cidx) if b_cidx is not None else idx
                    yield Node(nxt, b_parent, b_ev), 0, 0, 0
                elif diagnostics is not None:
                    diagnostics.boss_blocked += 1
            continue

        if e.kind == "door":
            if not (allowed_door_mask & ebit) and not (extra_avail and (extra_door_mask & ebit)):
                continue
            if isinstance(e.value, int) and 0 <= e.value < len(s.keys) and s.keys[e.value] <= 0:
                continue
            if has_hazards:
                sv, sc_mask = _safe_vis_and_contacts(origin, arr_snipe)
                if not analysis.is_unlocking(s.done, sv, sc_mask, idx):
                    continue
            elif not analysis.is_unlocking(s.done, vis, contact_mask, idx):
                continue
            d_parent, d_vis, d_rc, d_blk = node, vis, raw_contacts, blocked
            d_orig, d_wl, d_sn = origin, walk_loss, arr_snipe
            nxt = (
                tower.resolve(s, idx, d_orig, walk_loss=d_wl, snipe_pos=d_sn)
                if d_wl < s.hp
                else None
            )
            if nxt is None and (avail_leaf_hp or (avail_bank_hp and has_direct_haz_pot)):
                def _door_survive(st, _i=idx, _o=d_orig, _wl=d_wl, _sn=d_sn):
                    rc_d = _recontact(st, _i, _o, _wl, _sn)
                    if rc_d is None or rc_d[1] >= st.hp:
                        return False
                    return tower.resolve(st, _i, rc_d[0], walk_loss=rc_d[1], snipe_pos=rc_d[2]) is not None

                h_node, h_vis, h_rc, h_blk, drank_d = (
                    _drink_zero_hazard_leaf_potions(
                        tower, analysis, d_parent, d_vis, d_rc, d_blk, avail_leaf_hp,
                        survive_check=_door_survive if uses_dyn_walk else None,
                        min_needed_hp=None if uses_dyn_walk else d_wl,
                    )
                    if avail_leaf_hp
                    else (d_parent, d_vis, d_rc, d_blk, False)
                )
                if avail_bank_hp and has_direct_haz_pot and not _door_survive(h_node.state):
                    h_node, h_vis, h_rc, h_blk, drank_d2 = _drink_minimal_hazard_bank(
                        h_node, h_vis, h_rc, h_blk, _door_survive
                    )
                    drank_d = drank_d or drank_d2
                if drank_d:
                    rc_dd = _recontact(h_node.state, idx, d_orig, d_wl, d_sn)
                    if rc_dd is not None and rc_dd[1] < h_node.state.hp:
                        d_parent, d_vis, d_rc, d_blk = h_node, h_vis, h_rc, h_blk
                        d_orig, d_wl, d_sn = rc_dd
                        nxt = tower.resolve(d_parent.state, idx, d_orig, walk_loss=d_wl, snipe_pos=d_sn)
            if nxt is None and wand_heal > 0 and getattr(d_parent.state, "wands", 0) > 0:
                w_node = (
                    _heal_vamp_with_min_wands(d_parent, idx, d_orig, d_wl, d_sn)
                    if uses_dyn_walk
                    else _heal_with_min_wands(d_parent, d_wl)
                )
                if w_node is not None:
                    rc_dw = _recontact(w_node.state, idx, d_orig, d_wl, d_sn)
                    if rc_dw is not None and rc_dw[1] < w_node.state.hp:
                        d_parent = w_node
                        d_orig, d_wl, d_sn = rc_dw
                        nxt = tower.resolve(d_parent.state, idx, d_orig, walk_loss=d_wl, snipe_pos=d_sn)
            if nxt is None:
                if diagnostics is not None and walk_loss >= s.hp:
                    diagnostics.lethal_loss += 1
                continue
            if (
                (not keys_feasible_fn(nxt))
                if keys_feasible_fn is not None
                else (analysis.keys_spare(nxt) is None)
            ):
                if diagnostics is not None:
                    diagnostics.key_feasibility_pruned += 1
                continue
            nv, nc, nb = step_reach_fn(nxt.done, nxt.at, d_vis, d_rc, d_blk, idx)
            yielded_any = True
            d_cf = collect_free(
                tower, analysis, Node(nxt, d_parent, idx), nv, nc, nb,
                allowed_event_mask, defer_leaf_hp=defer_opt,
            )
            yield d_cf
            if defer_opt and has_hp_punish:
                st_dc, v_dc, rc_dc, blk_dc = d_cf[0].state, d_cf[1], d_cf[2], d_cf[3]
                new_corr_pots = (rc_dc & ~raw_contacts) & leaf_hp_mask & ~static_leaf_hp_mask & ~st_dc.done
                if allowed_event_mask is not None:
                    new_corr_pots &= allowed_event_mask
                if new_corr_pots:
                    sp_dc = getattr(st_dc, "snipe_pos", ())
                    sv_dc, sc_dc = (
                        analysis.zero_hazard_reach(st_dc.done, st_dc.at, sp_dc)
                        if has_hazards
                        else (v_dc, rc_dc)
                    )
                    new_corr_pots &= sc_dc
                    while new_corr_pots:
                        cp_bit = new_corr_pots & -new_corr_pots
                        new_corr_pots ^= cp_bit
                        cp_idx = cp_bit.bit_length() - 1
                        if (
                            has_hazards
                            and (step_into_mask & cp_bit)
                            and tower.has_entry_check_block(events[cp_idx].at, st_dc.done, sp_dc)
                        ):
                            continue
                        cp_orig = analysis.pick_origin(sv_dc, cp_idx)
                        if cp_orig is None:
                            continue
                        cp_nxt = tower.resolve(st_dc, cp_idx, cp_orig, walk_loss=0, snipe_pos=sp_dc)
                        if cp_nxt is not None:
                            cnv, cnc, cnb = step_reach_fn(cp_nxt.done, cp_nxt.at, v_dc, rc_dc, blk_dc, cp_idx)
                            yield collect_free(
                                tower, analysis, Node(cp_nxt, d_cf[0], cp_idx), cnv, cnc, cnb,
                                allowed_event_mask, defer_leaf_hp=defer_opt,
                            )
            continue

        if e.kind == "monster":
            if (
                getattr(analysis, "defer_sentries_until_scales", False)
                and (ebit & tower.sentries)
                and (s.done & scale_mask) != scale_mask
            ):
                continue
            if (
                has_hp_punish
                and s.hp >= 2000
                and (ebit & getattr(analysis, "self_destruct_mask", 0))
                and not (ebit & getattr(analysis, "mand_self_destruct_mask", 0))
            ):
                continue
            orig_sv, orig_sc = _safe_vis_and_contacts(origin, arr_snipe) if has_hazards else (vis, contact_mask)
            is_unlock_m = analysis.is_unlocking(s.done, orig_sv, orig_sc, idx)
            must_consider = (
                is_full_clear
                or can_rank
                or can_spend_currency
                or bool(ebit & special_monster_mask)
                or is_unlock_m
            )
            if not must_consider:
                continue
            if (
                not is_full_clear
                and not is_unlock_m
                and walk_loss == 0
                and cur_bombs == 0
                and not (ebit & s2_clone_block_mask)
            ):
                clone_sig = tower.effective_enemy(idx, s.done) if tower.enemy_mutations else e.value
                if clone_sig in seen_s2_farm_clones:
                    continue
                seen_s2_farm_clones.add(clone_sig)
            if cur_bombs > 0 and walk_loss < s.hp and (bombable_mask & ebit):
                b_spec = getattr(tower, "bomb_spec", None)
                if b_spec is not None and b_spec.scope == "ADJ_4":
                    nxt_b = tower.resolve_bomb(s, None, origin, walk_loss=walk_loss, snipe_pos=arr_snipe)
                    if nxt_b is not None:
                        nv, nc, nb = analysis.init_reach(nxt_b.done, nxt_b.at, getattr(nxt_b, "snipe_pos", ()))
                        yielded_any = True
                        yield collect_free(
                            tower, analysis, Node(nxt_b, node, ("bomb_adj4", origin)), nv, nc, nb,
                            allowed_event_mask, defer_leaf_hp=defer_opt,
                        )
                else:
                    nxt_b = tower.resolve_bomb(s, idx, origin, walk_loss=walk_loss, snipe_pos=arr_snipe)
                    if nxt_b is not None:
                        nv, nc, nb = step_reach_fn(nxt_b.done, nxt_b.at, vis, raw_contacts, blocked, idx)
                        yielded_any = True
                        yield collect_free(
                            tower, analysis, Node(nxt_b, node, ("bomb", idx)), nv, nc, nb,
                            allowed_event_mask, defer_leaf_hp=defer_opt,
                        )
            is_choice_m = idx in battle_choices
            probe_cidx = 0 if is_choice_m else None
            m_parent, m_vis, m_rc, m_blk = node, vis, raw_contacts, blocked
            m_orig, m_wl, m_sn = origin, walk_loss, arr_snipe
            nxt0 = (
                tower.resolve(s, idx, m_orig, walk_loss=m_wl, choice_idx=probe_cidx, snipe_pos=m_sn)
                if m_wl < s.hp
                else None
            )
            if nxt0 is None:
                m_val = tower.effective_enemy(idx, s.done) if tower.enemy_mutations else e.value
                loss = _tower_battle_loss(
                    tower, m_val, s.attack, s.defense, s.ward,
                    max(s.hp - m_wl, 1), getattr(s, "hatred", 0),
                )
                if loss is None:
                    if diagnostics is not None:
                        diagnostics.unbreakable += 1
                    continue
                if wand_heal <= 0 or getattr(s, "wands", 0) <= 0:
                    max_try_hp = s.hp - m_wl + max_reach_bank_gain
                    if max_try_hp <= 0:
                        if diagnostics is not None:
                            diagnostics.lethal_loss += 1
                        continue
                    if not (ebit & (vamp_mask | getattr(analysis, "self_destruct_mask", 0))):
                        if max_try_hp <= loss:
                            if diagnostics is not None:
                                diagnostics.lethal_loss += 1
                            continue
                    elif ebit & vamp_mask:
                        max_loss_try = _tower_battle_loss(
                            tower, m_val, s.attack, s.defense, s.ward,
                            max_try_hp, getattr(s, "hatred", 0),
                        )
                        if max_loss_try is None or max_try_hp <= max_loss_try:
                            if diagnostics is not None:
                                diagnostics.lethal_loss += 1
                            continue
                if avail_leaf_hp or (avail_bank_hp and has_direct_haz_pot):
                    if (ebit & vamp_mask) or uses_dyn_walk or not analysis.is_symmetric or has_hp_punish:
                        def _m_survive(st, _i=idx, _o=m_orig, _wl=m_wl, _sn=m_sn, _ci=probe_cidx):
                            rc_m = _recontact(st, _i, _o, _wl, _sn)
                            if rc_m is None or rc_m[1] >= st.hp:
                                return False
                            return tower.resolve(
                                st, _i, rc_m[0], walk_loss=rc_m[1], choice_idx=_ci, snipe_pos=rc_m[2]
                            ) is not None

                        need_after_zero = max(0, (m_wl + loss + 1) - s.hp)
                        d_node, d_vis, d_rc, d_blk, drank = (
                            _drink_zero_hazard_leaf_potions(
                                tower, analysis, m_parent, m_vis, m_rc, m_blk, avail_leaf_hp,
                                survive_check=_m_survive,
                            )
                            if (
                                avail_leaf_hp
                                and (
                                    (ebit & vamp_mask)
                                    or max_zero_bank_gain >= need_after_zero
                                    or avail_bank_hp
                                )
                            )
                            else (m_parent, m_vis, m_rc, m_blk, False)
                        )
                        if not avail_leaf_hp and avail_bank_hp and has_direct_haz_pot and not _m_survive(d_node.state):
                            d_node, d_vis, d_rc, d_blk, drank2 = _drink_minimal_hazard_bank(
                                d_node, d_vis, d_rc, d_blk, _m_survive
                            )
                            drank = drank or drank2
                    else:
                        d_node, d_vis, d_rc, d_blk, drank = _drink_zero_hazard_leaf_potions(
                            tower, analysis, m_parent, m_vis, m_rc, m_blk, avail_leaf_hp,
                            min_needed_hp=m_wl + loss,
                        )
                    if drank:
                        rc_dm = _recontact(d_node.state, idx, m_orig, m_wl, m_sn)
                        if rc_dm is not None:
                            m_parent, m_vis, m_rc, m_blk = d_node, d_vis, d_rc, d_blk
                            m_orig, m_wl, m_sn = rc_dm
                            if m_parent.state.hp > m_wl:
                                nxt0 = tower.resolve(
                                    m_parent.state, idx, m_orig, walk_loss=m_wl, choice_idx=probe_cidx, snipe_pos=m_sn
                                )
                if nxt0 is None and wand_heal > 0 and getattr(m_parent.state, "wands", 0) > 0:
                    if (ebit & vamp_mask) or uses_dyn_walk:
                        w_node = _heal_vamp_with_min_wands(m_parent, idx, m_orig, m_wl, m_sn, c_idx=probe_cidx)
                    else:
                        w_node = _heal_with_min_wands(m_parent, m_wl + loss)
                    if w_node is not None:
                        rc_wm = _recontact(w_node.state, idx, m_orig, m_wl, m_sn)
                        if rc_wm is not None and rc_wm[1] < w_node.state.hp:
                            m_parent = w_node
                            m_orig, m_wl, m_sn = rc_wm
                            nxt0 = tower.resolve(
                                m_parent.state, idx, m_orig, walk_loss=m_wl, choice_idx=probe_cidx, snipe_pos=m_sn
                            )
                if nxt0 is None:
                    if diagnostics is not None:
                        diagnostics.lethal_loss += 1
                    continue
            nv0, nc0, nb0 = step_reach_fn(nxt0.done, nxt0.at, m_vis, m_rc, m_blk, idx)
            if is_choice_m:
                opts = battle_choices[idx]
                for c_idx in range(len(opts)):
                    nxt_c = (
                        nxt0
                        if c_idx == 0
                        else tower.resolve(
                            m_parent.state, idx, m_orig, walk_loss=m_wl, choice_idx=c_idx, snipe_pos=m_sn
                        )
                    )
                    if nxt_c is None:
                        continue
                    yielded_any = True
                    yield collect_free(
                        tower, analysis, Node(nxt_c, m_parent, ("battle_choice", idx, c_idx)),
                        nv0, nc0, nb0, allowed_event_mask, defer_leaf_hp=defer_opt,
                    )
            else:
                c_out = collect_free(
                    tower, analysis, Node(nxt0, m_parent, idx), nv0, nc0, nb0,
                    allowed_event_mask, defer_leaf_hp=defer_opt,
                )
                if has_hazards and (ebit & getattr(analysis, "self_destruct_mask", 0)):
                    cs = c_out[0].state
                    if (
                        cs.hp == 1
                        and cs.at != tower.exit_at
                        and getattr(cs, "wands", 0) <= 0
                        and getattr(cs, "bombs", 0) <= 0
                    ):
                        nsv0, nsc0 = analysis.zero_hazard_reach(
                            cs.done, cs.at, getattr(cs, "snipe_pos", ())
                        )
                        rem0 = nsc0 & ~cs.done
                        if allowed_event_mask is not None:
                            rem0 &= allowed_event_mask
                        if not (rem0 & analysis.hp_mask):
                            can_move0 = False
                            tmp0 = rem0
                            while tmp0:
                                b0_c = tmp0 & -tmp0
                                tmp0 ^= b0_c
                                ci0 = b0_c.bit_length() - 1
                                orig0 = analysis.pick_origin(nsv0, ci0)
                                if orig0 is not None and tower.resolve(cs, ci0, orig0, walk_loss=0) is not None:
                                    can_move0 = True
                                    break
                            if not can_move0:
                                continue
                yielded_any = True
                yield c_out
            continue

        if e.kind in ("goal", "breakable"):
            continue
        if defer_ward_gem and (ebit & ward_gem_mask):
            if ebit & leaf_ward_mask:
                continue
            orig_sv, orig_sc = _safe_vis_and_contacts(origin, arr_snipe) if has_hazards else (vis, contact_mask)
            if not analysis.is_unlocking(s.done, orig_sv, orig_sc, idx):
                continue
        elif (
            walk_loss == 0
            and analysis.is_symmetric
            and not (ebit & skip_non_free_mask)
            and not (has_hazards and (step_into_mask & ebit) and tower.has_entry_check_block(e.at, s.done, arr_snipe))
            and (cur_safe_vis & (1 << tower.parts[origin]))
        ):
            continue
        if (
            e.kind == "scale"
            and has_hp_punish
            and not is_full_clear
            and isinstance(e.value, tuple)
            and e.value[0] > 1
        ):
            mkey_req = getattr(analysis, "mandatory_key_mask", 0)
            if mkey_req and (s.done & mkey_req) != mkey_req:
                continue
            if any(s.keys):
                # Only defer taking a multiplicative HP scale if an openable door
                # directly gates an uncollected scale or mandatory key (do not block
                # on spare keys for optional rooms).
                key_gate_target = (scale_mask | mkey_req) & ~s.done & ~ebit
                has_openable_contact_door = False
                if key_gate_target:
                    for d_ci, (d_co, d_cwl, d_csn) in h_contacts.items():
                        d_cev = events[d_ci]
                        if (
                            d_cev.kind == "door"
                            and isinstance(d_cev.value, int)
                            and 0 <= d_cev.value < len(s.keys)
                            and s.keys[d_cev.value] > 0
                            and d_cwl < s.hp + max_reach_bank_gain
                        ):
                            d_grp = analysis.event_group[d_ci]
                            if d_grp >= 0:
                                if g_contacts[d_grp] & key_gate_target:
                                    has_openable_contact_door = True
                                    break
                                _, d_closure_contacts = analysis._fill_from_blocked(
                                    blocked & ~(1 << d_grp), d_grp
                                )
                                if d_closure_contacts & key_gate_target:
                                    has_openable_contact_door = True
                                    break
                if has_openable_contact_door:
                    continue
        if (
            e.kind == "scale"
            and has_hp_punish
            and has_hazards
            and isinstance(e.value, tuple)
            and e.value[0] > 1
            and (step_into_mask & ebit)
            and tower.has_entry_check_block(e.at, s.done, arr_snipe)
        ):
            other_sc = scale_mask & ~s.done & ~ebit
            if allowed_event_mask is not None:
                other_sc &= allowed_event_mask
            has_zero_entry_sc = False
            while other_sc:
                osb = other_sc & -other_sc
                other_sc ^= osb
                osi = osb.bit_length() - 1
                oev = events[osi]
                if (
                    isinstance(oev.value, tuple)
                    and oev.value[0] > 1
                    and not ((step_into_mask & osb) and tower.has_entry_check_block(oev.at, s.done, arr_snipe))
                ):
                    has_zero_entry_sc = True
                    break
            if has_zero_entry_sc:
                continue
        is_prunable_hp_scale = (
            e.kind == "scale"
            and has_hazards
            and isinstance(e.value, tuple)
            and len(e.value) >= 1
            and e.value[0] > 1
            and all(v == 1 for v in e.value[1:])
            and not (
                ebit
                & (
                    getattr(analysis, "dest_event_mask", 0)
                    | getattr(analysis, "prereq_sources", 0)
                    | tower.sentries
                    | tower.required
                )
            )
            and not getattr(tower, "enemy_mutations", None)
        )

        def _scale_is_non_unlocking_leaf(cur_st, cur_vis, cur_rc, cur_orig, cur_sn, nxt_st):
            if getattr(nxt_st, "snipe_pos", ()) != getattr(cur_st, "snipe_pos", ()):
                return False
            if analysis.is_unlocking(cur_st.done, cur_vis, cur_rc & ~cur_st.done, idx):
                return False
            sv_sc, sc_sc = analysis.zero_hazard_reach(cur_st.done, cur_orig, cur_sn)
            if analysis.is_unlocking(cur_st.done, sv_sc, sc_sc & ~cur_st.done, idx):
                return False
            return True

        if e.kind == "scale" and isinstance(e.value, tuple) and e.value[0] > 1 and (avail_leaf_hp or avail_bank_hp):
            d_node, d_vis, d_rc, d_blk, rc_sc = _drink_profitable_bank_for_target(
                node, vis, raw_contacts, blocked, idx, origin, walk_loss, arr_snipe
            )
            if d_node is not node and rc_sc is not None and rc_sc[1] < d_node.state.hp:
                nxt_sc = tower.resolve(
                    d_node.state, idx, rc_sc[0], walk_loss=rc_sc[1], snipe_pos=rc_sc[2]
                )
                if nxt_sc is not None:
                    if (
                        is_prunable_hp_scale
                        and nxt_sc.hp <= d_node.state.hp
                        and _scale_is_non_unlocking_leaf(d_node.state, d_vis, d_rc, rc_sc[0], rc_sc[2], nxt_sc)
                    ):
                        continue
                    nv_sc, nc_sc, nb_sc = step_reach_fn(nxt_sc.done, nxt_sc.at, d_vis, d_rc, d_blk, idx)
                    yielded_any = True
                    yield collect_free(
                        tower, analysis, Node(nxt_sc, d_node, idx), nv_sc, nc_sc, nb_sc,
                        allowed_event_mask, defer_leaf_hp=defer_opt,
                    )
                    continue
        nxt = (
            tower.resolve(s, idx, origin, walk_loss=walk_loss, snipe_pos=arr_snipe)
            if walk_loss < s.hp
            else None
        )
        if nxt is not None:
            if (
                is_prunable_hp_scale
                and nxt.hp <= s.hp
                and _scale_is_non_unlocking_leaf(s, vis, raw_contacts, origin, arr_snipe, nxt)
            ):
                continue
            if (ebit & temp_lock_trigger_mask) or e.kind == "stat_reset":
                nv, nc, nb = analysis.init_reach(nxt.done, nxt.at, getattr(nxt, "snipe_pos", ()))
            else:
                nv, nc, nb = step_reach_fn(nxt.done, nxt.at, vis, raw_contacts, blocked, idx)
            yielded_any = True
            yield collect_free(
                tower, analysis, Node(nxt, node, idx), nv, nc, nb,
                allowed_event_mask, defer_leaf_hp=defer_opt,
            )
        else:
            h_node, h_vis, h_rc, h_blk = node, vis, raw_contacts, blocked
            h_orig, h_wl, h_sn = origin, walk_loss, arr_snipe
            if avail_leaf_hp or (avail_bank_hp and has_direct_haz_pot):
                def _item_survive(st, _i=idx, _o=origin, _wl=walk_loss, _sn=arr_snipe):
                    rc_it = _recontact(st, _i, _o, _wl, _sn)
                    if rc_it is None or rc_it[1] >= st.hp:
                        return False
                    return tower.resolve(st, _i, rc_it[0], walk_loss=rc_it[1], snipe_pos=rc_it[2]) is not None

                use_check = uses_dyn_walk or (has_hazards and bool(step_into_mask & ebit))
                d_node, d_vis, d_rc, d_blk, drank = (
                    _drink_zero_hazard_leaf_potions(
                        tower, analysis, node, vis, raw_contacts, blocked, avail_leaf_hp,
                        survive_check=_item_survive if use_check else None,
                        min_needed_hp=None if use_check else walk_loss,
                    )
                    if avail_leaf_hp
                    else (node, vis, raw_contacts, blocked, False)
                )
                if avail_bank_hp and has_direct_haz_pot and not _item_survive(d_node.state):
                    d_node, d_vis, d_rc, d_blk, drank2 = _drink_minimal_hazard_bank(
                        d_node, d_vis, d_rc, d_blk, _item_survive
                    )
                    drank = drank or drank2
                if drank:
                    rc_d = _recontact(d_node.state, idx, origin, walk_loss, arr_snipe)
                    if rc_d is not None:
                        h_node, h_vis, h_rc, h_blk = d_node, d_vis, d_rc, d_blk
                        h_orig, h_wl, h_sn = rc_d
            dnxt = (
                tower.resolve(h_node.state, idx, h_orig, walk_loss=h_wl, snipe_pos=h_sn)
                if h_node.state.hp > h_wl
                else None
            )
            if dnxt is None and wand_heal > 0 and getattr(h_node.state, "wands", 0) > 0:
                w_node = (
                    _heal_vamp_with_min_wands(h_node, idx, h_orig, h_wl, h_sn)
                    if (uses_dyn_walk or (has_hazards and bool(step_into_mask & ebit)))
                    else _heal_with_min_wands(h_node, h_wl)
                )
                if w_node is not None:
                    rc_w = _recontact(w_node.state, idx, h_orig, h_wl, h_sn)
                    if rc_w is not None and rc_w[1] < w_node.state.hp:
                        h_node = w_node
                        h_orig, h_wl, h_sn = rc_w
                        dnxt = tower.resolve(h_node.state, idx, h_orig, walk_loss=h_wl, snipe_pos=h_sn)
            if dnxt is not None:
                nv, nc, nb = step_reach_fn(dnxt.done, dnxt.at, h_vis, h_rc, h_blk, idx)
                yielded_any = True
                yield collect_free(
                    tower, analysis, Node(dnxt, h_node, idx), nv, nc, nb,
                    allowed_event_mask, defer_leaf_hp=defer_opt,
                )
            elif diagnostics is not None:
                diagnostics.lethal_loss += 1

    if getattr(tower, "uses_tool_state", False):
        cur_tools = getattr(s, "tools", ())
        tdefs = getattr(tower, "tool_defs", ()) or ()
        for t_slot, t_cnt in enumerate(cur_tools):
            if t_cnt > 0:
                if defer_hp_mult_tools and t_slot < len(tdefs) and len(tdefs[t_slot]) >= 3 and int(tdefs[t_slot][2]) > 0:
                    continue
                tnxt = tower.resolve_tool(s, t_slot)
                if tnxt is not None:
                    yielded_any = True
                    yield collect_free(
                        tower, analysis, Node(tnxt, node, ("use_tool", t_slot)), vis, raw_contacts, blocked,
                        allowed_event_mask, defer_leaf_hp=defer_opt,
                    )


def _npv_exceeds_bound(
    loss, direct_hp, gain_gold, gain_xp, has_gold_sink, has_xp_shops, npv_g, npv_x
):
    """True when fight loss strictly exceeds the optimistic shop-equivalent HP value."""
    if loss <= 0:
        return False
    eq = float(direct_hp)
    if has_gold_sink and gain_gold > 0:
        if npv_g < 0.0:
            return False
        eq += float(gain_gold) * npv_g
    if has_xp_shops and gain_xp > 0:
        if npv_x < 0.0:
            return False
        eq += float(gain_xp) * npv_x
    return float(loss) > eq


def expand_node(tower, analysis, node, vis, raw_contacts, blocked, allowed_door_mask,
                extra_door_mask, extra_doors=0, allowed_event_mask=None,
                enable_macros=False, lazy_hp=True, diagnostics=None, score_mode="hp",
                allow_hp_buys=False, defer_hp_buys=False, defer_hp_mult_tools=False):
    """Generate (successor_node, vis, raw_contacts, blocked) tuples."""
    if getattr(tower, "uses_s2_spatial", False):
        yield from _expand_node_s2(
            tower, analysis, node, vis, raw_contacts, blocked, allowed_door_mask,
            extra_door_mask, extra_doors=extra_doors, allowed_event_mask=allowed_event_mask,
            diagnostics=diagnostics, score_mode=score_mode, allow_hp_buys=allow_hp_buys,
            defer_hp_mult_tools=defer_hp_mult_tools,
        )
        return
    s = node.state
    contact_mask = raw_contacts & ~s.done
    rem = contact_mask if allowed_event_mask is None else (contact_mask & allowed_event_mask)

    extra_used = (s.done & extra_door_mask).bit_count() if extra_door_mask else 0
    extra_avail = extra_used < extra_doors
    can_rank = s.rank < len(tower.growth)
    rem_gems_mask = analysis.gem_mask & ~s.done
    if allowed_event_mask is not None:
        rem_gems_mask &= allowed_event_mask

    events = tower.events
    boss_at = tower.boss_at
    boss_idx = getattr(tower, "event_at", {}).get(boss_at)
    goal_guard_mask = getattr(analysis, "goal_guard_mask", 0)
    required = tower.required
    hp_mask = analysis.hp_mask
    sentries = tower.sentries
    gate_bit = getattr(analysis, "gate_group_bit", 0)
    has_shops = getattr(analysis, "has_shops", False)
    has_key_sell_shops = getattr(analysis, "has_key_sell_shops", False)
    dead_end_opt_mask = getattr(analysis, "dead_end_opt_mask", 0)
    dead_end_pocket_hp = getattr(analysis, "dead_end_pocket_hp", ())
    dead_end_pocket_gold = getattr(analysis, "dead_end_pocket_gold", ())
    dead_end_pocket_xp = getattr(analysis, "dead_end_pocket_xp", ())
    npv_hp_per_gold = getattr(analysis, "npv_hp_per_gold", -1.0)
    npv_hp_per_xp = getattr(analysis, "npv_hp_per_xp", -1.0)
    npv_hp_per_stat = getattr(analysis, "npv_hp_per_stat", 0.0)
    npv_active = (not getattr(analysis, "is_full_clear", True)) and (not can_rank) and (allowed_event_mask is None)
    has_tolls = getattr(analysis, "has_tolls", False)
    toll_mask = getattr(analysis, "toll_mask", 0)
    has_xp_shops = getattr(analysis, "has_xp_shops", False)
    has_gold_shops = getattr(analysis, "has_gold_shops", has_shops)
    prereq_sources = getattr(analysis, "prereq_sources", 0)
    scale_mask = getattr(analysis, "scale_mask", 0)
    paid_trade_mask = getattr(analysis, "paid_trade_mask", 0)
    active_paid_trade = (
        (paid_trade_mask & allowed_event_mask) if allowed_event_mask is not None else paid_trade_mask
    ) & ~s.done
    has_gold_sink = has_gold_shops or has_tolls or bool(active_paid_trade)
    can_spend_gold = has_gold_sink or has_xp_shops
    is_symmetric = getattr(analysis, "is_symmetric", True)
    use_lazy = (
        lazy_hp
        and is_symmetric
        and bool(rem_gems_mask or has_shops)
        and allowed_event_mask is None
    )
    strict_no_hp = (score_mode == "max_ad") and not allow_hp_buys
    defer_opt = (score_mode == "max_ad") or bool(getattr(analysis, "has_self_destruct", False))
    vamp_mask = getattr(analysis, "vampire_mask", 0)
    leaf_hp_mask = getattr(analysis, "leaf_hp_mask", 0)
    defer_leaf_hp = bool(defer_opt and vamp_mask and leaf_hp_mask and (s.done & vamp_mask) != vamp_mask)
    avail_leaf_hp = (contact_mask & leaf_hp_mask) if defer_leaf_hp else 0
    if defer_leaf_hp and allowed_event_mask is not None:
        avail_leaf_hp &= allowed_event_mask

    non_unlocking_monsters = []
    unlocking_out = []
    hp_pocket_doors = []
    hp_pocket_monsters = []
    has_unaffordable_unlocking = False
    reached_goal = False
    unaffordable_unlock_monsters = []
    unbreakable_unlock_monsters = []
    max_unlocking_loss = 0

    step_reach_fn = getattr(analysis, "_step_reach_inc", analysis.step_reach)
    keys_feasible_fn = getattr(analysis, "keys_feasible", None)
    shop_vis_mask = getattr(analysis, "shop_vis_mask", ())
    all_shop_vis_mask = getattr(analysis, "_all_shop_vis_mask", 0)
    if has_shops and not all_shop_vis_mask and shop_vis_mask:
        for sm in shop_vis_mask:
            all_shop_vis_mask |= sm
    has_cashout_assets = has_shops and (_has_shop_funds(analysis, s) or (has_key_sell_shops and any(s.keys)))

    def _classify_reach(
        idx, nxt, loss, ebit, xp_val, origin=None, *,
        base_node=node, base_vis=vis, base_rc=raw_contacts, base_blk=blocked,
        base_contact=contact_mask, allow_defer=defer_leaf_hp, avail_leaf=avail_leaf_hp,
    ):
        nonlocal max_unlocking_loss
        bs = base_node.state
        nv, nc, nb = step_reach_fn(nxt.done, nxt.at, base_vis, base_rc, base_blk, idx)
        if not is_symmetric and origin is not None and (base_vis & ~nv):
            lost_leaf_hp = 0
            if allow_defer and avail_leaf:
                rem_lp = avail_leaf
                while rem_lp:
                    pb = rem_lp & -rem_lp
                    rem_lp ^= pb
                    pi = pb.bit_length() - 1
                    if analysis.pick_origin(nv, pi) is None:
                        lost_leaf_hp |= pb
            b_cashout = has_shops and (_has_shop_funds(analysis, bs) or (has_key_sell_shops and any(bs.keys)))
            lost_shops = (
                [
                    si
                    for si in range(len(shop_vis_mask))
                    if analysis.is_shop_avail(base_vis, bs.done, si)
                    and not analysis.is_shop_avail(nv, nxt.done, si)
                ]
                if b_cashout
                else []
            )
            c_node, c_vis, c_rc, c_blk = base_node, base_vis, base_rc, base_blk
            drunk_resolved = False
            if lost_leaf_hp:
                d_node, d_vis, d_rc, d_blk, dm = _drink_leaf_potions(
                    tower, analysis, base_node, base_vis, base_rc, base_blk, lost_leaf_hp
                )
                if dm:
                    dnxt = tower.resolve(d_node.state, idx, origin)
                    if dnxt is not None:
                        drunk_resolved = True
                        dnv, dnc, dnb = step_reach_fn(dnxt.done, dnxt.at, d_vis, d_rc, d_blk, idx)
                        unlocking_out.append(
                            collect_free(
                                tower, analysis, Node(dnxt, d_node, idx), dnv, dnc, dnb,
                                allowed_event_mask, defer_leaf_hp=defer_opt,
                            )
                        )
                    c_node, c_vis, c_rc, c_blk = d_node, d_vis, d_rc, d_blk
            if lost_shops:
                grp = analysis._parts.get(nxt.at, -1)
                if grp >= 0:
                    fut_vis, fut_contacts = analysis._fill_from_blocked(0, grp)
                else:
                    fut_vis, fut_contacts = nv, nc
                no_future_shops = not (fut_vis & all_shop_vis_mask)
                has_future_spend = bool((fut_contacts & ~nxt.done) & (toll_mask | paid_trade_mask))
                future_doors = [
                    (analysis.doors_by_color[c] & ~nxt.done & fut_contacts).bit_count()
                    for c in range(analysis.num_keys)
                ]
                cashed_resolved = False
                for cn in _cashout_before_oneway(
                    tower, analysis, c_node, c_vis, lost_shops, diagnostics,
                    max_future_doors=future_doors, score_mode=score_mode,
                    strict_no_hp=strict_no_hp,
                ):
                    cnxt = tower.resolve(cn.state, idx, origin)
                    if cnxt is not None:
                        cashed_resolved = True
                        cnv, cnc, cnb = step_reach_fn(cnxt.done, cnxt.at, c_vis, c_rc, c_blk, idx)
                        unlocking_out.append(
                            collect_free(
                                tower, analysis, Node(cnxt, cn, idx), cnv, cnc, cnb,
                                allowed_event_mask, defer_leaf_hp=defer_opt,
                            )
                        )
                if cashed_resolved and no_future_shops and not has_future_spend:
                    return
            elif drunk_resolved:
                return
        if not use_lazy or (ebit & (sentries | toll_mask | prereq_sources | scale_mask | paid_trade_mask)):
            if loss > max_unlocking_loss:
                max_unlocking_loss = loss
            unlocking_out.append(
                collect_free(
                    tower, analysis, Node(nxt, base_node, idx), nv, nc, nb,
                    allowed_event_mask, defer_leaf_hp=defer_opt,
                )
            )
            return

        imm_new = (nc & ~nxt.done) & ~base_contact
        opened_gate = bool(gate_bit and (nv & gate_bit) and not (base_vis & gate_bit))
        opened_shop = False
        if has_shops:
            for si in range(len(shop_vis_mask)):
                if analysis.is_shop_avail(nv, nxt.done, si) and not analysis.is_shop_avail(base_vis, bs.done, si):
                    opened_shop = True
                    break
        if imm_new == 0 and not opened_gate and not opened_shop:
            if xp_val >= 0:
                non_unlocking_monsters.append((loss / max(xp_val, 1), loss, idx))
            return

        cand, cv, crc, cblk = collect_free(
            tower, analysis, Node(nxt, base_node, idx), nv, nc, nb,
            allowed_event_mask, defer_leaf_hp=defer_opt,
        )
        if (imm_new & ~hp_mask) == 0 and not opened_gate and not opened_shop:
            gained = (cand.state.done & ~bs.done) & ~ebit
            after_new = (crc & ~cand.state.done) & ~base_contact
            after_gate = bool(gate_bit and (cv & gate_bit) and not (base_vis & gate_bit))
            after_shop = False
            if has_shops:
                for si in range(len(shop_vis_mask)):
                    if analysis.is_shop_avail(cv, cand.state.done, si) and not analysis.is_shop_avail(base_vis, bs.done, si):
                        after_shop = True
                        break
            if (gained & ~hp_mask) == 0 and after_new == 0 and not after_gate and not after_shop:
                if gained == 0:
                    if xp_val >= 0:
                        non_unlocking_monsters.append((loss / max(xp_val, 1), loss, idx))
                    return
                if xp_val < 0:
                    hp_pocket_doors.append((cand, cv, crc, cblk))
                else:
                    eval_v = events[idx].value
                    gold_val = eval_v[8] if len(eval_v) > 8 else 0
                    hp_pocket_monsters.append(
                        (loss / max(xp_val, 1), loss, cand.state.hp - bs.hp, gold_val, cand, cv, crc, cblk)
                    )
                return
        elif (
            not getattr(analysis, "is_full_clear", True)
            and has_shops
            and npv_hp_per_stat > 0.0
            and xp_val >= 0
            and loss > 0
            and not opened_gate
            and not opened_shop
        ):
            after_new_any = (crc & ~cand.state.done) & ~base_contact
            if not after_new_any:
                after_gate = bool(gate_bit and (cv & gate_bit) and not (base_vis & gate_bit))
                after_shop = False
                for si in range(len(shop_vis_mask)):
                    if analysis.is_shop_avail(cv, cand.state.done, si) and not analysis.is_shop_avail(base_vis, bs.done, si):
                        after_shop = True
                        break
                gained_key = any(cand.state.keys[k] > bs.keys[k] for k in range(len(bs.keys)))
                if not after_gate and not after_shop and not gained_key and cand.state.hp < bs.hp:
                    d_hp = float(max((cand.state.hp - bs.hp) + loss, 0))
                    d_stat = float(
                        max(cand.state.attack - bs.attack, 0)
                        + max(cand.state.defense - bs.defense, 0)
                        + max(cand.state.ward - bs.ward, 0)
                    )
                    d_gold = float(max(getattr(cand.state, "gold", 0) - getattr(bs, "gold", 0), 0))
                    d_xp = float(max(cand.state.xp - bs.xp, 0))
                    imm_val = (
                        d_hp
                        + d_stat * npv_hp_per_stat
                        + (d_gold * npv_hp_per_gold if npv_hp_per_gold > 0.0 else 0.0)
                        + (d_xp * npv_hp_per_xp if npv_hp_per_xp > 0.0 else 0.0)
                    )
                    if float(loss) > 3.0 * imm_val:
                        hp_pocket_doors.append((cand, cv, crc, cblk))
                        return

        if loss > max_unlocking_loss:
            max_unlocking_loss = loss
        unlocking_out.append((cand, cv, crc, cblk))

    yielded_any = False
    while rem:
        ebit = rem & -rem
        rem ^= ebit
        idx = ebit.bit_length() - 1
        if defer_leaf_hp and (avail_leaf_hp & ebit):
            g = analysis.event_group[idx]
            unlocks_non_hp = False
            if g >= 0:
                if analysis.group_contact_mask[g] & ~(s.done | contact_mask | hp_mask):
                    unlocks_non_hp = True
                elif has_shops:
                    gsm = analysis.group_shop_mask[g]
                    while gsm:
                        sb = gsm & -gsm
                        gsm ^= sb
                        if not analysis.is_shop_avail(vis, s.done, sb.bit_length() - 1):
                            unlocks_non_hp = True
                            break
            if not unlocks_non_hp:
                continue
        e = events[idx]
        if e.at == boss_at:
            if (s.done & required) == required:
                b_node, b_vis = node, vis
                if defer_leaf_hp and avail_leaf_hp:
                    b_node, b_vis, _, _, _ = _drink_leaf_potions(
                        tower, analysis, node, vis, raw_contacts, blocked, avail_leaf_hp
                    )
                origin = analysis.pick_origin(b_vis, idx)
                if origin is not None:
                    bs = b_node.state
                    b_has_assets = has_shops and (_has_shop_funds(analysis, bs) or (has_key_sell_shops and any(bs.keys)))
                    if b_has_assets:
                        best_boss = _cashout_before_boss(
                            tower, analysis, b_node, b_vis, idx, origin, diagnostics,
                            score_mode=score_mode, allow_hp_buys=(allow_hp_buys or defer_hp_buys), is_final_boss=True,
                        )
                        if best_boss is not None:
                            reached_goal = True
                            yielded_any = True
                            yield best_boss, 0, 0, 0
                    else:
                        nxt = tower.resolve(bs, idx, origin)
                        if nxt is not None:
                            reached_goal = True
                            yielded_any = True
                            yield Node(nxt, b_node, idx), 0, 0, 0
                    if not reached_goal:
                        if diagnostics is not None:
                            diagnostics.boss_blocked += 1
                        if e.kind == "monster":
                            b_val = (
                                tower.effective_enemy(idx, bs.done)
                                if tower.enemy_mutations
                                else e.value
                            )
                            b_loss = _tower_battle_loss(
                                tower, b_val, bs.attack, bs.defense, bs.ward, bs.hp
                            )
                            if b_loss is not None and b_loss > max_unlocking_loss:
                                max_unlocking_loss = b_loss
            continue

        if e.kind == "door":
            if not (allowed_door_mask & ebit) and not (extra_avail and (extra_door_mask & ebit)):
                continue
            if not analysis.is_unlocking(s.done, vis, contact_mask, idx):
                continue
            origin = analysis.pick_origin(vis, idx)
            if origin is None:
                continue
            nxt = tower.resolve(s, idx, origin)
            if nxt is None:
                continue
            if (
                (not keys_feasible_fn(nxt))
                if keys_feasible_fn is not None
                else (analysis.keys_spare(nxt) is None)
            ):
                if diagnostics is not None:
                    diagnostics.key_feasibility_pruned += 1
                continue
            _classify_reach(idx, nxt, 0, ebit, -1, origin=origin)
            continue

        if e.kind == "toll":
            if s.gold >= e.value:
                origin = analysis.pick_origin(vis, idx)
                if origin is not None:
                    nxt = tower.resolve(s, idx, origin)
                    if nxt is not None:
                        _classify_reach(idx, nxt, 0, ebit, -1, origin=origin)
            continue

        if e.kind in ("scale", "trade"):
            if e.kind == "scale" and defer_leaf_hp and e.value[0] > e.value[1] and avail_leaf_hp:
                d_node, d_vis, d_rc, d_blk, dm = _drink_leaf_potions(
                    tower, analysis, node, vis, raw_contacts, blocked, avail_leaf_hp
                )
                if dm:
                    d_orig = analysis.pick_origin(d_vis, idx)
                    if d_orig is not None:
                        d_cm = d_rc & ~d_node.state.done
                        d_st = d_node.state
                        d_assets = has_shops and (_has_shop_funds(analysis, d_st) or (has_key_sell_shops and any(d_st.keys)))
                        if d_assets and (e.value[2] > e.value[3] or e.value[4] > e.value[5]):
                            for cn in _cashout_before_scale(
                                tower, analysis, d_node, d_vis, d_cm, diagnostics, strict_no_hp=strict_no_hp
                            ):
                                cnxt = tower.resolve(cn.state, idx, d_orig)
                                if cnxt is not None:
                                    _classify_reach(
                                        idx, cnxt, 0, ebit, -1, origin=d_orig,
                                        base_node=cn, base_vis=d_vis, base_rc=d_rc, base_blk=d_blk,
                                        base_contact=d_cm, allow_defer=False, avail_leaf=0,
                                    )
                        dnxt = tower.resolve(d_st, idx, d_orig)
                        if dnxt is not None:
                            _classify_reach(
                                idx, dnxt, 0, ebit, -1, origin=d_orig,
                                base_node=d_node, base_vis=d_vis, base_rc=d_rc, base_blk=d_blk,
                                base_contact=d_cm, allow_defer=False, avail_leaf=0,
                            )
            origin = analysis.pick_origin(vis, idx)
            if origin is not None:
                if (
                    e.kind == "scale"
                    and has_cashout_assets
                    and (e.value[2] > e.value[3] or e.value[4] > e.value[5])
                ):
                    for cn in _cashout_before_scale(
                        tower, analysis, node, vis, contact_mask, diagnostics, strict_no_hp=strict_no_hp
                    ):
                        cnxt = tower.resolve(cn.state, idx, origin)
                        if cnxt is not None:
                            _classify_reach(
                                idx, cnxt, 0, ebit, -1, origin=origin,
                                base_node=cn,
                            )
                nxt = tower.resolve(s, idx, origin)
                if nxt is not None:
                    _classify_reach(idx, nxt, 0, ebit, -1, origin=origin)
            continue

        if e.kind == "monster":
            if (
                has_shops
                and (ebit & goal_guard_mask)
                and boss_idx is not None
                and (s.done & required) == required
            ):
                g_node, g_vis, g_rc, g_blk = node, vis, raw_contacts, blocked
                if defer_leaf_hp and avail_leaf_hp:
                    d_node, d_vis, d_rc, d_blk, dm = _drink_leaf_potions(
                        tower, analysis, node, vis, raw_contacts, blocked, avail_leaf_hp
                    )
                    if dm:
                        g_node, g_vis, g_rc, g_blk = d_node, d_vis, d_rc, d_blk
                gs = g_node.state
                g_assets = _has_shop_funds(analysis, gs) or (has_key_sell_shops and any(gs.keys))
                origin = analysis.pick_origin(g_vis, idx) if g_assets else None
                if origin is not None:
                    best_guard = _cashout_before_boss(
                        tower, analysis, g_node, g_vis, idx, origin, diagnostics,
                        score_mode=score_mode, allow_hp_buys=(allow_hp_buys or defer_hp_buys), is_final_boss=False,
                    )
                    if best_guard is not None:
                        nv, nc, nb = step_reach_fn(
                            best_guard.state.done, best_guard.state.at,
                            g_vis, g_rc, g_blk, idx,
                        )
                        cand, cv, crc, cblk = collect_free(
                            tower, analysis, best_guard, nv, nc, nb,
                            allowed_event_mask, defer_leaf_hp=defer_opt,
                        )
                        if ((crc & ~cand.state.done) & (1 << boss_idx)) and (cand.state.done & required) == required:
                            g_origin = analysis.pick_origin(cv, boss_idx)
                            if g_origin is not None:
                                g_nxt = tower.resolve(cand.state, boss_idx, g_origin)
                                if g_nxt is not None:
                                    reached_goal = True
                                    yielded_any = True
                                    yield Node(g_nxt, cand, boss_idx), 0, 0, 0

            m_val = tower.effective_enemy(idx, s.done) if tower.enemy_mutations else e.value
            loss = _tower_battle_loss(tower, m_val, s.attack, s.defense, s.ward, s.hp)
            if loss is None:
                if diagnostics is not None:
                    diagnostics.unbreakable += 1
                if has_shops and analysis.is_unlocking(s.done, vis, contact_mask, idx):
                    unbreakable_unlock_monsters.append((m_val[2], idx))
                continue
            if loss >= s.hp:
                if (
                    defer_leaf_hp
                    and avail_leaf_hp
                    and analysis.is_unlocking(s.done, vis, contact_mask, idx)
                ):
                    m_origin = analysis.pick_origin(vis, idx)
                    if m_origin is not None:
                        d_node, d_vis, d_rc, d_blk, dm = _drink_leaf_potions(
                            tower, analysis, node, vis, raw_contacts, blocked, avail_leaf_hp,
                            target_opt=(loss, idx, m_origin),
                        )
                        if dm:
                            m_orig2 = analysis.pick_origin(d_vis, idx)
                            if m_orig2 is not None:
                                nxt_m = tower.resolve(d_node.state, idx, m_orig2)
                                if nxt_m is not None:
                                    nv, nc, nb = step_reach_fn(
                                        nxt_m.done, nxt_m.at, d_vis, d_rc, d_blk, idx
                                    )
                                    unlocking_out.append(collect_free(
                                        tower, analysis, Node(nxt_m, d_node, idx), nv, nc, nb,
                                        allowed_event_mask, defer_leaf_hp=defer_opt,
                                    ))
                                    continue
                if diagnostics is not None:
                    diagnostics.lethal_loss += 1
                if analysis.is_unlocking(s.done, vis, contact_mask, idx):
                    if use_lazy:
                        has_unaffordable_unlocking = True
                    if has_shops:
                        unaffordable_unlock_monsters.append((loss, idx))
                continue
            if npv_active and (dead_end_opt_mask & ebit) and loss > 0:
                de_g = dead_end_pocket_gold[idx]
                de_x = dead_end_pocket_xp[idx]
                if _npv_exceeds_bound(
                    loss,
                    dead_end_pocket_hp[idx],
                    de_g,
                    de_x,
                    has_gold_sink,
                    has_xp_shops,
                    npv_hp_per_gold,
                    npv_hp_per_xp,
                ):
                    if diagnostics is not None:
                        diagnostics.dead_end_pruned += 1
                    if (has_gold_sink and de_g > 0) or (has_xp_shops and de_x > 0):
                        non_unlocking_monsters.append((loss / max(e.value[3], 1), loss, idx))
                    continue
            if analysis.is_unlocking(s.done, vis, contact_mask, idx):
                origin = analysis.pick_origin(vis, idx)
                if origin is None:
                    continue
                nxt = tower.resolve(s, idx, origin)
                if nxt is not None:
                    _classify_reach(idx, nxt, loss, ebit, e.value[3], origin=origin)
            else:
                non_unlocking_monsters.append((loss / max(e.value[3], 1), loss, idx))
            continue

        if (not is_symmetric or (defer_leaf_hp and (avail_leaf_hp & ebit)) or (analysis.work_mask & ebit)) and e.kind != "goal":
            origin = analysis.pick_origin(vis, idx)
            if origin is not None:
                nxt = tower.resolve(s, idx, origin)
                if nxt is not None:
                    _classify_reach(idx, nxt, 0, ebit, -1, origin=origin)

    has_unlocking = bool(unlocking_out)
    for out in unlocking_out:
        yielded_any = True
        yield out

    for try_hp_rescue in ((False, True) if defer_hp_buys else (True, False)):
        if has_unlocking or not has_shops or not _has_shop_funds(analysis, s):
            break
        if try_hp_rescue and not strict_no_hp and (not defer_hp_buys or allow_hp_buys) and unaffordable_unlock_monsters:
            _, m_idx = min(unaffordable_unlock_monsters, key=lambda item: item[0])
            m_origin = analysis.pick_origin(vis, m_idx)
            if m_origin is not None:
                if diagnostics is not None:
                    diagnostics.shop_rescue_calls += 1
                for si in range(len(analysis.shops)):
                    if not analysis.is_shop_avail(vis, s.done, si):
                        continue
                    sh = analysis.shops[si]
                    if _shop_balance(s, sh.currency) <= 0:
                        continue
                    sh_orig = analysis.pick_shop_origin(vis, si, s.at)
                    if sh_orig is None:
                        continue
                    for oi, opt in enumerate(sh.options):
                        if opt.hp <= 0 or opt.keys:
                            continue
                        cur = node
                        rescued = False
                        max_r1 = 48 if (not sh.pricing or sh.pricing[0] == "fixed") else 16
                        for _ in range(max_r1):
                            nxt_sh = tower.resolve_shop(cur.state, si, oi, cur.state.at if sh.remote else sh_orig)
                            if nxt_sh is None or (
                                sh.currency == "gold" and not analysis.gold_feasible_for_keys(nxt_sh)
                            ):
                                break
                            cur = Node(nxt_sh, cur, ("shop", si, oi))
                            if diagnostics is not None:
                                diagnostics.shop_buys += 1
                            nxt_m = tower.resolve(cur.state, m_idx, m_origin)
                            if nxt_m is not None:
                                nv, nc, nb = step_reach_fn(
                                    nxt_m.done, nxt_m.at, vis, raw_contacts, blocked, m_idx
                                )
                                yielded_any = True
                                yield collect_free(
                                    tower, analysis, Node(nxt_m, cur, m_idx), nv, nc, nb,
                                    allowed_event_mask, defer_leaf_hp=defer_opt,
                                )
                                has_unlocking = True
                                rescued = True
                                break
                        if rescued:
                            break
                    if has_unlocking:
                        break

        if (not try_hp_rescue) and (unaffordable_unlock_monsters or unbreakable_unlock_monsters):
            r_best_atk, r_best_def = (
                _best_pure_fixed_rates(analysis, vis, s.shop_counts, s.done) if strict_no_hp else (None, None)
            )
            if unaffordable_unlock_monsters:
                prev_loss0, m_idx = min(unaffordable_unlock_monsters, key=lambda item: item[0])
                m_origin = analysis.pick_origin(vis, m_idx)
                if m_origin is not None:
                    if diagnostics is not None:
                        diagnostics.shop_rescue_calls += 1
                    m_val = tower.effective_enemy(m_idx, s.done) if tower.enemy_mutations else events[m_idx].value
                    magic = m_val[5]
                    solid_gap = m_val[7] if len(m_val) >= 8 else 0
                    for si in range(len(analysis.shops)):
                        if not analysis.is_shop_avail(vis, s.done, si):
                            continue
                        sh = analysis.shops[si]
                        if _shop_balance(s, sh.currency) <= 0:
                            continue
                        sh_orig = analysis.pick_shop_origin(vis, si, s.at)
                        if sh_orig is None:
                            continue
                        for oi, opt in enumerate(sh.options):
                            if opt.keys or not (
                                (opt.defense > 0 and not magic)
                                or (opt.attack > 0 and solid_gap == 0)
                                or (analysis.use_ward and opt.ward > 0)
                            ):
                                continue
                            if strict_no_hp and _is_blocked_hp_opt_with_rates(
                                sh, oi, opt, s.shop_counts, r_best_atk, r_best_def
                            ):
                                continue
                            cur = node
                            prev_loss = prev_loss0
                            for _ in range(16):
                                nxt_sh = tower.resolve_shop(cur.state, si, oi, cur.state.at if sh.remote else sh_orig)
                                if nxt_sh is None or (
                                    sh.currency == "gold" and not analysis.gold_feasible_for_keys(nxt_sh)
                                ):
                                    break
                                cur = Node(nxt_sh, cur, ("shop", si, oi))
                                if diagnostics is not None:
                                    diagnostics.shop_buys += 1
                                nxt_m = tower.resolve(cur.state, m_idx, m_origin)
                                if nxt_m is not None:
                                    nv, nc, nb = step_reach_fn(
                                        nxt_m.done, nxt_m.at, vis, raw_contacts, blocked, m_idx
                                    )
                                    yielded_any = True
                                    yield collect_free(
                                        tower, analysis, Node(nxt_m, cur, m_idx), nv, nc, nb,
                                        allowed_event_mask, defer_leaf_hp=defer_opt,
                                    )
                                    has_unlocking = True
                                    break
                                new_loss = _tower_battle_loss(tower, m_val, cur.state.attack, cur.state.defense, cur.state.ward, cur.state.hp)
                                if new_loss is None or new_loss >= prev_loss:
                                    break
                                prev_loss = new_loss
                            if has_unlocking:
                                break
                        if has_unlocking:
                            break
            elif unbreakable_unlock_monsters:
                e_def, m_idx = min(unbreakable_unlock_monsters, key=lambda item: item[0])
                m_origin = analysis.pick_origin(vis, m_idx)
                if m_origin is not None:
                    if diagnostics is not None:
                        diagnostics.shop_rescue_calls += 1
                    m_val = tower.effective_enemy(m_idx, s.done) if tower.enemy_mutations else events[m_idx].value
                    for si in range(len(analysis.shops)):
                        if not analysis.is_shop_avail(vis, s.done, si):
                            continue
                        sh = analysis.shops[si]
                        if _shop_balance(s, sh.currency) <= 0:
                            continue
                        sh_orig = analysis.pick_shop_origin(vis, si, s.at)
                        if sh_orig is None:
                            continue
                        for oi, opt in enumerate(sh.options):
                            if opt.keys or opt.attack <= 0:
                                continue
                            if strict_no_hp and _is_blocked_hp_opt_with_rates(
                                sh, oi, opt, s.shop_counts, r_best_atk, r_best_def
                            ):
                                continue
                            k_break = (e_def - s.attack) // opt.attack + 1
                            if not (1 <= k_break <= 16):
                                continue
                            cur = node
                            for _ in range(k_break):
                                nxt_sh = tower.resolve_shop(cur.state, si, oi, cur.state.at if sh.remote else sh_orig)
                                if nxt_sh is None or (
                                    sh.currency == "gold" and not analysis.gold_feasible_for_keys(nxt_sh)
                                ):
                                    cur = None
                                    break
                                cur = Node(nxt_sh, cur, ("shop", si, oi))
                                if diagnostics is not None:
                                    diagnostics.shop_buys += 1
                            if cur is None:
                                continue
                            nxt_m = tower.resolve(cur.state, m_idx, m_origin)
                            if nxt_m is not None:
                                nv, nc, nb = step_reach_fn(
                                    nxt_m.done, nxt_m.at, vis, raw_contacts, blocked, m_idx
                                )
                                yielded_any = True
                                yield collect_free(
                                    tower, analysis, Node(nxt_m, cur, m_idx), nv, nc, nb,
                                    allowed_event_mask, defer_leaf_hp=defer_opt,
                                )
                                has_unlocking = True
                                break
                            prev_loss = _tower_battle_loss(tower, m_val, cur.state.attack, cur.state.defense, cur.state.ward, cur.state.hp)
                            for _ in range(2):
                                nxt_sh = tower.resolve_shop(cur.state, si, oi, cur.state.at if sh.remote else sh_orig)
                                if nxt_sh is None or (
                                    sh.currency == "gold" and not analysis.gold_feasible_for_keys(nxt_sh)
                                ):
                                    break
                                cur = Node(nxt_sh, cur, ("shop", si, oi))
                                if diagnostics is not None:
                                    diagnostics.shop_buys += 1
                                nxt_m = tower.resolve(cur.state, m_idx, m_origin)
                                if nxt_m is not None:
                                    nv, nc, nb = step_reach_fn(
                                        nxt_m.done, nxt_m.at, vis, raw_contacts, blocked, m_idx
                                    )
                                    yielded_any = True
                                    yield collect_free(
                                        tower, analysis, Node(nxt_m, cur, m_idx), nv, nc, nb,
                                        allowed_event_mask, defer_leaf_hp=defer_opt,
                                    )
                                    has_unlocking = True
                                    break
                                new_loss = _tower_battle_loss(tower, m_val, cur.state.attack, cur.state.defense, cur.state.ward, cur.state.hp)
                                if new_loss is None or (prev_loss is not None and new_loss >= prev_loss):
                                    break
                                prev_loss = new_loss
                            if has_unlocking:
                                break
                        if has_unlocking:
                            break

    if enable_macros and (rem_gems_mask or (analysis.key_mask & ~s.done)):
        seqs = _find_breakthrough_macros(
            analysis, s, contact_mask, vis, allowed_door_mask
        )
        for seq in seqs:
            if allowed_event_mask is not None and any(
                not (allowed_event_mask & (1 << i)) for i in seq
            ):
                continue
            out = _execute_chain(
                tower, analysis, node, vis, raw_contacts, blocked, seq, allowed_event_mask,
                defer_leaf_hp=defer_opt,
            )
            if out is not None:
                has_unlocking = True
                yielded_any = True
                yield out

    if enable_macros and can_rank:
        rank_seq = _find_rank_up_macro(tower, s, contact_mask, allowed_event_mask)
        if rank_seq is not None:
            out = _execute_chain(
                tower, analysis, node, vis, raw_contacts, blocked, rank_seq, allowed_event_mask,
                defer_leaf_hp=defer_opt,
            )
            if out is not None:
                yielded_any = True
                yield out

    if diagnostics is not None and not (has_unlocking or reached_goal):
        diagnostics.no_unlocking += 1

    if hp_pocket_doors and (
        not has_unlocking or has_unaffordable_unlocking or s.hp <= max_unlocking_loss
    ):
        for out in hp_pocket_doors:
            yielded_any = True
            yield out

    extra_non_unlock = []
    is_full_clear = getattr(analysis, "is_full_clear", True)
    if hp_pocket_monsters:
        need_hp = not has_unlocking or has_unaffordable_unlocking
        for ratio, loss, net_hp, gold_val, cand, cv, crc, cblk in hp_pocket_monsters:
            earns_currency = ((has_gold_sink and gold_val > 0)
                              or (has_xp_shops and cand.state.xp > s.xp))
            if not is_full_clear and net_hp <= 0 and not can_rank and not earns_currency:
                continue
            if (
                npv_active
                and net_hp <= 0
                and _npv_exceeds_bound(
                    loss,
                    max(0, net_hp + loss),
                    gold_val,
                    max(0, cand.state.xp - s.xp),
                    has_gold_sink,
                    has_xp_shops,
                    npv_hp_per_gold,
                    npv_hp_per_xp,
                )
            ):
                if diagnostics is not None:
                    diagnostics.dead_end_pruned += 1
                if earns_currency:
                    extra_non_unlock.append((ratio, loss, gold_val, cand, cv, crc, cblk))
                continue
            if need_hp or (net_hp > 0 and s.hp <= max_unlocking_loss + loss):
                yielded_any = True
                yield cand, cv, crc, cblk
            else:
                extra_non_unlock.append((ratio, loss, gold_val, cand, cv, crc, cblk))

    if non_unlocking_monsters or extra_non_unlock:
        if is_full_clear and (not rem_gems_mask or not has_unlocking):
            for _, _, idx in non_unlocking_monsters:
                origin = analysis.pick_origin(vis, idx)
                if origin is not None:
                    nxt = tower.resolve(s, idx, origin)
                    if nxt is not None:
                        nv, nc, nb = step_reach_fn(nxt.done, nxt.at, vis, raw_contacts, blocked, idx)
                        yielded_any = True
                        yield collect_free(
                            tower, analysis, Node(nxt, node, idx), nv, nc, nb,
                            allowed_event_mask, defer_leaf_hp=defer_opt,
                        )
            for _, _, _, cand, cv, crc, cblk in extra_non_unlock:
                yielded_any = True
                yield cand, cv, crc, cblk
        elif can_rank:
            comb = (
                [(r, l, i, None) for r, l, i in non_unlocking_monsters]
                + [(r, l, -1, (cand, cv, crc, cblk)) for r, l, _, cand, cv, crc, cblk in extra_non_unlock]
            )
            comb.sort(key=lambda item: (item[0], item[1]))
            for _, _, idx, cached in comb[:2]:
                if cached is not None:
                    yielded_any = True
                    yield cached
                else:
                    origin = analysis.pick_origin(vis, idx)
                    if origin is not None:
                        nxt = tower.resolve(s, idx, origin)
                        if nxt is not None:
                            nv, nc, nb = step_reach_fn(nxt.done, nxt.at, vis, raw_contacts, blocked, idx)
                            yielded_any = True
                            yield collect_free(
                            tower, analysis, Node(nxt, node, idx), nv, nc, nb,
                            allowed_event_mask, defer_leaf_hp=defer_opt,
                        )
        elif can_spend_gold:
            currency_cands = []
            low_hp_cap = s.hp // 4
            stuck_mode = (not has_unlocking) or bool(unaffordable_unlock_monsters)
            seen_farm_clones = set()
            for _, loss, idx in non_unlocking_monsters:
                ev = events[idx].value
                g_drop = ev[8] if len(ev) > 8 else 0
                x_drop = ev[3]
                if dead_end_opt_mask & (1 << idx):
                    if dead_end_pocket_gold[idx] > g_drop:
                        g_drop = dead_end_pocket_gold[idx]
                    if dead_end_pocket_xp[idx] > x_drop:
                        x_drop = dead_end_pocket_xp[idx]
                reward = max(g_drop if has_gold_sink else 0, x_drop if has_xp_shops else 0)
                if reward <= 0:
                    continue
                if stuck_mode or loss == 0 or loss <= low_hp_cap:
                    clone_key = (loss, g_drop, x_drop)
                    if clone_key in seen_farm_clones:
                        continue
                    seen_farm_clones.add(clone_key)
                    currency_cands.append((loss / reward, loss, idx, None))
            for _, loss, g_drop, cand, cv, crc, cblk in extra_non_unlock:
                reward = max(g_drop if has_gold_sink else 0, cand.state.xp - s.xp if has_xp_shops else 0)
                if reward <= 0:
                    continue
                if stuck_mode or loss == 0 or loss <= low_hp_cap:
                    currency_cands.append((loss / reward, loss, -1, (cand, cv, crc, cblk)))
            currency_cands.sort(key=lambda item: (item[0], item[1]))
            limit = 3 if stuck_mode else 2
            for _, _, idx, cached in currency_cands[:limit]:
                if cached is not None:
                    yielded_any = True
                    yield cached
                else:
                    origin = analysis.pick_origin(vis, idx)
                    if origin is not None:
                        nxt = tower.resolve(s, idx, origin)
                        if nxt is not None:
                            nv, nc, nb = step_reach_fn(nxt.done, nxt.at, vis, raw_contacts, blocked, idx)
                            yielded_any = True
                            yield collect_free(
                            tower, analysis, Node(nxt, node, idx), nv, nc, nb,
                            allowed_event_mask, defer_leaf_hp=defer_opt,
                        )

    if not yielded_any and defer_leaf_hp and avail_leaf_hp:
        d_node, d_vis, d_rc, d_blk, dm = _drink_leaf_potions(
            tower, analysis, node, vis, raw_contacts, blocked, avail_leaf_hp
        )
        if dm:
            yield collect_free(
                tower, analysis, d_node, d_vis, d_rc, d_blk,
                allowed_event_mask, defer_leaf_hp=defer_opt,
            )


def select_diverse_beam(
    entries,
    width,
    sig_mask,
    priority_fn,
    sig_fn=None,
    macro_fn=None,
    macro_cap_frac=0.70,
    pareto_ad=False,
    n_bucket_fn=None,
):
    """Two-pass diversity selection: optional 2D (ATK, DEF) Pareto seeds, per-signature/macro quota, then backfill."""
    if len(entries) <= width:
        return list(entries)

    scored = sorted(
        entries,
        key=lambda item: priority_fn(item[0], item[4]),
        reverse=True,
    )
    quota = max(width // 12, 1)
    macro_keys = [macro_fn(item) for item in scored] if macro_fn is not None else None
    use_macro = macro_keys is not None and len(set(macro_keys)) >= 2
    macro_cap = max(int(width * macro_cap_frac), 1) if use_macro else width
    macro_counts = {}
    group_counts = {}
    selected = []
    skipped = []
    picked = [False] * len(scored)

    if n_bucket_fn is not None and len(scored) > width:
        by_n = {}
        for rank_pos, item in enumerate(scored):
            by_n.setdefault(n_bucket_fn(item), []).append(rank_pos)
        if len(by_n) >= 2:
            distinct_ns = sorted(by_n.keys())[:3]
            has_zero_n = distinct_ns[0] == 0
            total_n_cap = max(4, (width * 3) // 5) if has_zero_n else max(2, width // 2)
            zero_q = max(4, min(16, (width * 2) // 5))
            min_q = max(2, min(8, width // 5))
            other_q = max(1, min(3, width // 16))
            for ni, nv in enumerate(distinct_ns):
                n_quota = min(zero_q if nv == 0 else (min_q if ni == 0 else other_q), total_n_cap - len(selected))
                taken_n = 0
                rlist = by_n[nv]
                seen_sub = set()
                for pass_i in (0, 1):
                    for rank_pos in rlist:
                        if picked[rank_pos]:
                            continue
                        item = scored[rank_pos]
                        st = item[0].state
                        sig = sig_fn(item) if sig_fn is not None else (st.done & sig_mask)
                        if pass_i == 0 and len(rlist) > n_quota:
                            ks = getattr(st, "keys", ()) or ()
                            yk = int(ks[0]) if len(ks) > 0 else 0
                            bk = int(ks[1]) if len(ks) > 1 else 0
                            gt = min(max(int(getattr(st, "gold", 0)) // 25, 0), 8)
                            sk = (sig, int(st.attack), int(st.defense), yk, bk, gt)
                            if sk in seen_sub:
                                continue
                            seen_sub.add(sk)
                        picked[rank_pos] = True
                        group_counts[sig] = group_counts.get(sig, 0) + 1
                        if use_macro:
                            mk = macro_keys[rank_pos]
                            macro_counts[mk] = macro_counts.get(mk, 0) + 1
                        selected.append(item)
                        taken_n += 1
                        if len(selected) >= total_n_cap or len(selected) == width or taken_n >= n_quota:
                            break
                    if len(selected) >= total_n_cap or len(selected) == width or taken_n >= n_quota:
                        break
                if len(selected) >= total_n_cap or len(selected) == width:
                    break
            if len(selected) == width:
                return selected

    if pareto_ad and len(scored) > width:
        best_by_ad = {}
        for rank_pos, item in enumerate(scored):
            st = item[0].state
            ad_key = (st.attack, st.defense)
            if ad_key not in best_by_ad:
                best_by_ad[ad_key] = rank_pos
        ad_pts = sorted(
            ((a, d, rp) for (a, d), rp in best_by_ad.items()),
            key=lambda x: (-x[0], -x[1]),
        )
        pareto_ranks = []
        best_def = None
        for _, d, rp in ad_pts:
            if best_def is None or d > best_def:
                pareto_ranks.append(rp)
                best_def = d
        if len(pareto_ranks) >= 2:
            pareto_cap = min(max(width // 5, 1), len(pareto_ranks))
            pn = len(pareto_ranks)
            for k in range(pareto_cap):
                p_i = (k * (pn - 1)) // (pareto_cap - 1) if pareto_cap > 1 else 0
                rank_pos = pareto_ranks[p_i]
                if picked[rank_pos]:
                    continue
                item = scored[rank_pos]
                sig = sig_fn(item) if sig_fn is not None else (item[0].state.done & sig_mask)
                picked[rank_pos] = True
                group_counts[sig] = group_counts.get(sig, 0) + 1
                if use_macro:
                    mk = macro_keys[rank_pos]
                    macro_counts[mk] = macro_counts.get(mk, 0) + 1
                selected.append(item)
                if len(selected) == width:
                    return selected

    for idx, item in enumerate(scored):
        if picked[idx]:
            continue
        sig = sig_fn(item) if sig_fn is not None else (item[0].state.done & sig_mask)
        cnt = group_counts.get(sig, 0)
        if use_macro:
            mk = macro_keys[idx]
            mcnt = macro_counts.get(mk, 0)
            if mcnt >= macro_cap or cnt >= quota:
                skipped.append(item)
                continue
            macro_counts[mk] = mcnt + 1
        elif cnt >= quota:
            skipped.append(item)
            continue
        group_counts[sig] = cnt + 1
        selected.append(item)
        if len(selected) == width:
            return selected

    need = width - len(selected)
    if need > 0 and skipped:
        selected.extend(skipped[:need])
    return selected


def bucketed_beam_search(
    tower,
    analysis,
    width,
    allowed_doors,
    priority_fn,
    start_node=None,
    accept_fn=None,
    deadline=None,
    extra_doors=0,
    allowed_event_mask=None,
    target_done=None,
    target_comp=None,
    enable_macros=False,
    stop_on_first=False,
    lazy_hp=True,
    diagnostics=None,
    allow_hp_buys=False,
    defer_hp_buys=False,
    goal_progress_bonus=0.0,
    macro_cap_frac=None,
    diversity_mode=0,
    score_mode="hp",
    start_nodes=None,
    anchor_pool_out=None,
    shop_hoard_macro=False,
    target_req_mask=0,
    defer_hp_mult_tools=False,
    shop_bucketing=False,
    extra_solutions_out=None,
):
    """Progress-bucketed diverse beam search over PackedTower with incremental BFS."""
    door_mask = sum(1 << i for i in allowed_doors)
    extra_mask = (analysis.door_mask & ~door_mask) if extra_doors > 0 else 0

    heur_spec = getattr(priority_fn, "_rust_heur_spec", None)
    s2_spatial = bool(getattr(tower, "uses_s2_spatial", False))
    hp_bound_gt = getattr(accept_fn, "_rust_hp_bound_gt", None) if accept_fn is not None else None
    accept_rust_ok = (
        accept_fn is None
        or hasattr(accept_fn, "_rust_hp_bound_gt")
        or bool(getattr(accept_fn, "_rust_passthrough", False))
    )
    tools_rust_ok = (
        not getattr(tower, "uses_tool_state", False)
        or (
            defer_hp_mult_tools
            and all(int(td[2]) > 0 for td in (getattr(tower, "tool_defs", None) or ()))
        )
    )
    if (
        HAS_RUST_CORE
        and not s2_spatial
        and not getattr(analysis, "has_self_destruct", False)
        and heur_spec is not None
        and hasattr(tower, "parts")
        and hasattr(analysis, "_collect_skip_mask")
        and accept_rust_ok
        and tools_rust_ok
        and tower_fits_rust_int_bounds(
            tower,
            analysis,
            start_node=start_node,
            hp_bound_gt=hp_bound_gt,
            start_nodes=start_nodes,
        )
    ):
        bridge = getattr(analysis, "_rust_bridge", None)
        if bridge is None:
            bridge = RustTowerBridge.from_analysis(tower, analysis)
            analysis._rust_bridge = bridge
        unreachable_hp = (
            (analysis.hp_mask & ~analysis.reachable_hp_mask(door_mask))
            if (extra_doors == 0 and hp_bound_gt is not None)
            else 0
        )
        root_in = start_node if start_node is not None else Node(tower.initial)
        target_any_mask = int(getattr(accept_fn, "_rust_target_any_mask", 0) or 0) if accept_fn is not None else 0
        require_vis_mask = int(getattr(accept_fn, "_rust_require_vis_mask", 0) or 0) if accept_fn is not None else 0
        min_total_keys = int(getattr(accept_fn, "_rust_min_keys", 0) or 0) if accept_fn is not None else 0
        return bridge.bucketed_beam_search(
            width,
            door_mask,
            extra_mask,
            heur_spec,
            root_in,
            start_nodes=start_nodes,
            hp_bound_gt=hp_bound_gt,
            deadline=deadline,
            extra_doors=extra_doors,
            allowed_event_mask=allowed_event_mask,
            target_done=target_done,
            target_comp=target_comp,
            target_req_mask=target_req_mask,
            target_any_mask=target_any_mask,
            require_vis_mask=require_vis_mask,
            min_total_keys=min_total_keys,
            shop_bucketing=shop_bucketing,
            anchor_pool_out=anchor_pool_out,
            extra_solutions_out=extra_solutions_out,
            enable_macros=enable_macros,
            stop_on_first=stop_on_first,
            lazy_hp=lazy_hp,
            diagnostics=diagnostics,
            allow_hp_buys=allow_hp_buys,
            defer_hp_buys=defer_hp_buys,
            goal_progress_bonus=goal_progress_bonus,
            unreachable_hp=unreachable_hp,
            macro_cap_frac=macro_cap_frac,
            diversity_mode=diversity_mode,
            score_mode=score_mode,
        )

    if deadline is not None and perf_counter() >= deadline:
        if diagnostics is not None:
            diagnostics.deadline_hit += 1
        return None, None, 0

    _defer_leaf = (
        (score_mode == "max_ad")
        or bool(getattr(analysis, "has_hp_punish", False))
        or bool(getattr(analysis, "has_self_destruct", False))
        or (
            getattr(analysis, "uses_s2_spatial", False)
            and bool(getattr(analysis, "vampire_mask", 0))
        )
    )
    root_in = start_node if start_node is not None else Node(tower.initial)
    _sp0 = getattr(root_in.state, "snipe_pos", ())
    vis0, rc0, blk0 = (
        analysis.init_reach(root_in.state.done, root_in.state.at, _sp0)
        if _sp0
        else analysis.init_reach(root_in.state.done, root_in.state.at)
    )
    root, vis0, rc0, blk0 = collect_free(
        tower, analysis, root_in, vis0, rc0, blk0, allowed_event_mask,
        defer_leaf_hp=_defer_leaf,
    )
    item_mask = getattr(analysis, "item_mask", 0)
    sig_mask = door_mask | extra_mask | item_mask
    has_shops = getattr(analysis, "has_shops", False)
    has_tolls = getattr(analysis, "has_tolls", False)
    has_xp_shops = getattr(analysis, "has_xp_shops", False)
    has_lp_shops = getattr(analysis, "has_lp_shops", False)
    paid_trade_mask = getattr(analysis, "paid_trade_mask", 0)
    stage_paid_trades = (
        (paid_trade_mask & allowed_event_mask) if allowed_event_mask is not None else paid_trade_mask
    )
    use_currency_pareto = has_shops or has_tolls or bool(stage_paid_trades)

    use_ward = getattr(analysis, "use_ward", False)
    sig_fn = None
    macro_fn = None
    user_macro_cap = macro_cap_frac
    macro_cap_frac = user_macro_cap if user_macro_cap is not None else (0.35 if diversity_mode != 0 else 0.70)
    perm_src_mask = getattr(analysis, "_perm_src_mask", 0)
    unbuyable_scarce = getattr(analysis, "unbuyable_scarce_keys", ())
    if has_shops:
        init_atk = tower.initial.attack
        init_def = tower.initial.defense
        min_cost = {}
        atk_rate = 0.0
        def_rate = 0.0
        for sh in analysis.shops:
            for oi, opt in enumerate(sh.options):
                cost = sh.price(oi, tower.initial.shop_counts)
                if cost > 0:
                    min_cost[sh.currency] = min(cost, min_cost.get(sh.currency, cost))
                    if not getattr(opt, "keys", ()):
                        if getattr(opt, "attack", 0) > 0 and getattr(opt, "defense", 0) == 0:
                            atk_rate = max(atk_rate, opt.attack / cost)
                        if getattr(opt, "defense", 0) > 0 and getattr(opt, "attack", 0) == 0:
                            def_rate = max(def_rate, opt.defense / cost)
        def_scale = (atk_rate / def_rate) if (atk_rate > 0.0 and def_rate > 0.0) else 1.0
        max_toll = max((e.value for e in tower.events if e.kind == "toll"), default=0) if has_tolls else 0
        toll_mask = getattr(analysis, "toll_mask", 0)
        paid_trades = []
        pt_rem = paid_trade_mask
        while pt_rem:
            eb = pt_rem & -pt_rem
            pt_rem ^= eb
            ti = eb.bit_length() - 1
            tval = tower.events[ti].value
            paid_trades.append((ti, eb, tval[0], tval[1]))

        def _shop_sig(item):
            st = item[0].state
            diff_ad = (st.attack - init_atk) - (st.defense - init_def)
            bias = 1 if diff_ad > 3 else (-1 if diff_ad < -3 else 0)
            hoard = any(_shop_balance(st, currency) >= 2 * cost for currency, cost in min_cost.items())
            if max_toll > 0 and (st.done & toll_mask) != toll_mask:
                toll_tier = 2 if st.gold >= max_toll else (1 if st.gold * 2 >= max_toll else 0)
                return (st.done & sig_mask, bias, hoard, toll_tier)
            return (st.done & sig_mask, bias, hoard)

        def _shop_macro_key(item):
            st = item[0].state
            da = st.attack - init_atk
            dd = (st.defense - init_def) * def_scale
            tot = max(abs(da) + abs(dd), 1.0)
            ratio = (da - dd) / tot
            tilt = 2 if ratio > 0.45 else (1 if ratio > 0.12 else (-2 if ratio < -0.45 else (-1 if ratio < -0.12 else 0)))
            hoard = any(_shop_balance(st, currency) >= 2 * cost for currency, cost in min_cost.items())
            if diversity_mode != 0:
                trade_hoard = any(
                    not (st.done & eb) and tcost > 0 and _shop_balance(st, tcur) >= tcost // 2
                    for _, eb, tcur, tcost in paid_trades
                )
                key = ((tilt + 10) << 2) | (int(hoard) << 1) | int(trade_hoard)
                if diversity_mode == 2 and len(analysis.shops) > 1:
                    smask = 0
                    for si in range(min(len(analysis.shops), 8)):
                        if analysis.is_shop_avail(item[1], st.done, si):
                            smask |= 1 << si
                    key = (key << 8) | smask
                if perm_src_mask:
                    key = (key << 8) | ((item[1] & perm_src_mask).bit_count() & 0xFF)
                if unbuyable_scarce:
                    ksum = min(max(sum(min(st.keys[c], 4) for c in unbuyable_scarce), 0), 7)
                    key = (key << 4) | ksum
                return key
            return (tilt, hoard)

        sig_fn = _shop_sig
        if s2_spatial:
            z_src = (
                getattr(tower, "zone_source_mask", 0)
                | getattr(tower, "pincer_source_mask", 0)
                | getattr(tower, "snipe_mask", 0)
                | getattr(tower, "magic_immune_dep_mask", 0)
                | getattr(analysis, "self_destruct_mask", 0)
                | getattr(analysis, "mandatory_key_mask", 0)
                | getattr(analysis, "scale_mask", 0)
                | getattr(analysis, "dest_event_mask", 0)
            )
            has_hz = bool(getattr(tower, "has_any_hazards", False) or getattr(tower, "cell_hazards", None))
            sig_fn = lambda item, _bs=_shop_sig, _zs=z_src, _hz=has_hz: (
                _bs(item),
                getattr(item[0].state, "bombs", 0),
                getattr(item[0].state, "wands", 0),
                getattr(item[0].state, "hatred", 0) // 10,
                getattr(item[0].state, "snipe_pos", ()),
                item[0].state.done & _zs,
                analysis.zero_hazard_reach(
                    item[0].state.done, item[0].state.at, getattr(item[0].state, "snipe_pos", ())
                )[0]
                if _hz
                else 0,
            )
        if allow_hp_buys or diversity_mode != 0 or shop_hoard_macro:
            macro_fn = _shop_macro_key
    else:
        b_choices_map = getattr(tower, "battle_choices", None) or {}
        dest_ev_mask = getattr(analysis, "dest_event_mask", 0)
        if s2_spatial:
            sig_mask |= (
                getattr(tower, "zone_source_mask", 0)
                | getattr(tower, "pincer_source_mask", 0)
                | getattr(tower, "snipe_mask", 0)
                | getattr(tower, "magic_immune_dep_mask", 0)
                | getattr(analysis, "self_destruct_mask", 0)
                | getattr(analysis, "mandatory_key_mask", 0)
                | getattr(analysis, "scale_mask", 0)
                | getattr(tower, "sentries", 0)
                | dest_ev_mask
            )
        if b_choices_map:
            init_a = tower.initial.attack
            init_d = tower.initial.defense
            init_w = tower.initial.ward
            sample_opts = next(iter(b_choices_map.values()))
            unit_a = max(max((o[1] for o in sample_opts), default=1), 1)
            unit_d = max(max((o[2] for o in sample_opts), default=1), 1)
            unit_w = max(max((o[3] for o in sample_opts), default=1), 1)

            def _choice_build_buckets(st):
                pa = (st.attack - init_a) / unit_a
                pd = (st.defense - init_d) / unit_d
                pw = (st.ward - init_w) / unit_w
                tot_ad = max(abs(pa) + abs(pd), 1.0)
                ratio = (pa - pd) / tot_ad
                tilt = (
                    2 if ratio > 0.40 else (
                        1 if ratio > 0.12 else (
                            -2 if ratio < -0.40 else (-1 if ratio < -0.12 else 0)
                        )
                    )
                )
                w_tier = 2 if pw >= 8.0 else (1 if pw >= 2.0 else 0)
                return tilt, w_tier

            def _choice_sig(item):
                st = item[0].state
                tilt, w_tier = _choice_build_buckets(st)
                return (st.done & sig_mask, tilt, w_tier, getattr(st, "wands", 0) // 2)

            def _choice_macro(item):
                st = item[0].state
                tilt, w_tier = _choice_build_buckets(st)
                return (st.done & dest_ev_mask, tilt, 1 if w_tier > 0 else 0)

            sig_fn = _choice_sig
            macro_fn = _choice_macro
            if user_macro_cap is None:
                macro_cap_frac = 0.35
        elif s2_spatial and (
            getattr(tower, "uses_dynamic_walk", False)
            or (diversity_mode != 0 and getattr(analysis, "has_hp_punish", False))
        ):
            f_ids = sorted({e.at[0] for e in tower.events if isinstance(e.at, tuple) and len(e.at) >= 1})
            f_masks = tuple(
                (
                    fid,
                    sum(
                        1 << i
                        for i, e in enumerate(tower.events)
                        if isinstance(e.at, tuple) and len(e.at) >= 1 and e.at[0] == fid
                    ),
                )
                for fid in f_ids
            )
            sc_m = getattr(analysis, "scale_mask", 0)
            mk_m = getattr(analysis, "mandatory_key_mask", 0)
            sen_m = getattr(tower, "sentries", 0)
            stat_gains = []
            for e in tower.events:
                if e.kind == "stat":
                    v = e.value
                    if isinstance(v, tuple) and v:
                        if isinstance(v[0], int) and len(v) >= 2 and v[0] in (2, 3):
                            stat_gains.append(int(v[1]))
                        elif isinstance(v[0], tuple):
                            g_ad = sum(int(d) for st_k, d in v if st_k in (2, 3))
                            if g_ad > 0:
                                stat_gains.append(g_ad)
            stat_gains.sort()
            med_st = stat_gains[len(stat_gains) // 2] if stat_gains else 0
            major_thr = max(2 * med_st, med_st + 3) if med_st > 0 else 4
            big_st_m = 0
            for i, e in enumerate(tower.events):
                if e.kind == "equip":
                    big_st_m |= 1 << i
                elif e.kind == "stat":
                    v = e.value
                    if isinstance(v, tuple) and v:
                        g_ad = (
                            int(v[1])
                            if (isinstance(v[0], int) and len(v) >= 2 and v[0] in (2, 3))
                            else (
                                sum(int(d) for st_k, d in v if st_k in (2, 3))
                                if isinstance(v[0], tuple)
                                else 0
                            )
                        )
                        if g_ad >= major_thr:
                            big_st_m |= 1 << i
            sig_mask |= big_st_m
            macro_eq_m = big_st_m if (0 < big_st_m.bit_count() <= 8) else 0

            def _s2_max_floor(done_val):
                mf = 0
                for fid, fm in f_masks:
                    if done_val & fm:
                        mf = fid
                return mf

            def _s2_dyn_sig(item):
                st = item[0].state
                return (
                    st.done & sig_mask,
                    _s2_max_floor(st.done),
                    st.attack // 3,
                    st.defense // 3,
                )

            def _s2_dyn_macro(item):
                st = item[0].state
                if macro_eq_m:
                    return (
                        _s2_max_floor(st.done),
                        st.done & sc_m,
                        (st.done & sen_m).bit_count(),
                        st.done & mk_m,
                        st.done & macro_eq_m,
                    )
                return (_s2_max_floor(st.done), st.done & sc_m, (st.done & sen_m).bit_count(), st.done & mk_m)

            sig_fn = _s2_dyn_sig
            macro_fn = _s2_dyn_macro
            if user_macro_cap is None:
                macro_cap_frac = 0.28
        elif s2_spatial and (
            getattr(tower, "uses_spatial_tools", False)
            or (getattr(tower, "uses_bomb_state", False) and diversity_mode != 0)
        ):
            sc_m = getattr(analysis, "scale_mask", 0)
            br_m = getattr(tower, "breakable_mask", 0)
            has_sp_tools = bool(getattr(tower, "uses_spatial_tools", False))
            has_bombs = bool(getattr(tower, "uses_bomb_state", False))

            def _s2_spatial_sig(item):
                st = item[0].state
                rc = item[2]
                return (
                    st.done & sig_mask,
                    (st.done & br_m) if br_m else 0,
                    getattr(st, "bombs", 0) if has_bombs else 0,
                    getattr(st, "tools", ()) if has_sp_tools else (),
                    ((rc | st.done) & sc_m) if sc_m else 0,
                )

            init_a_ns = tower.initial.attack
            init_d_ns = tower.initial.defense

            def _s2_spatial_macro(item):
                st = item[0].state
                rc = item[2]
                b_cnt = min(getattr(st, "bombs", 0), 2) if has_bombs else 0
                t_cnt = min(sum(getattr(st, "tools", ())), 2) if has_sp_tools else 0
                sc_avail = ((rc | st.done) & sc_m).bit_count() if sc_m else 0
                tilt_ns = 0
                if not has_shops and diversity_mode != 0:
                    da = float(st.attack - init_a_ns)
                    dd = float(st.defense - init_d_ns)
                    tot = max(abs(da) + abs(dd), 1.0)
                    ratio = (da - dd) / tot
                    tilt_ns = 2 if ratio > 0.45 else (1 if ratio > 0.12 else (-2 if ratio < -0.45 else (-1 if ratio < -0.12 else 0)))
                if not has_sp_tools and unbuyable_scarce:
                    ksum = min(max(sum(min(st.keys[c], 4) for c in unbuyable_scarce), 0), 7)
                    return (b_cnt, sc_avail, ksum, tilt_ns) if (not has_shops and diversity_mode != 0) else (b_cnt, sc_avail, ksum)
                return (b_cnt, t_cnt, sc_avail, tilt_ns) if (not has_shops and diversity_mode != 0) else (b_cnt, t_cnt, sc_avail)

            sig_fn = _s2_spatial_sig
            macro_fn = _s2_spatial_macro
            if user_macro_cap is None:
                macro_cap_frac = 0.45
        elif diversity_mode != 0:
            init_a_ns = tower.initial.attack
            init_d_ns = tower.initial.defense

            def _free_macro_key(item):
                st = item[0].state
                da = float(st.attack - init_a_ns)
                dd = float(st.defense - init_d_ns)
                tot = max(abs(da) + abs(dd), 1.0)
                ratio = (da - dd) / tot
                tilt = 2 if ratio > 0.45 else (1 if ratio > 0.12 else (-2 if ratio < -0.45 else (-1 if ratio < -0.12 else 0)))
                key = tilt + 10
                if perm_src_mask:
                    key = (key << 8) | ((item[1] & perm_src_mask).bit_count() & 0xFF)
                if unbuyable_scarce:
                    ksum = min(max(sum(min(st.keys[c], 4) for c in unbuyable_scarce), 0), 7)
                    key = (key << 4) | ksum
                return key

            macro_fn = _free_macro_key
        elif perm_src_mask:
            macro_fn = lambda item, _pm=perm_src_mask: (item[1] & _pm).bit_count()
            if user_macro_cap is None:
                macro_cap_frac = 0.25

    use_pareto_ad = bool(diversity_mode >= 2 and not has_shops)
    esc_cids_beam = (
        tuple(
            sorted(
                {
                    int(sh.counter_id)
                    for sh in getattr(tower, "shops", ())
                    if getattr(sh, "pricing", None) and sh.pricing[0] != "fixed" and int(getattr(sh, "counter_id", -1)) >= 0
                }
            )
        )
        if (shop_bucketing and has_shops)
        else ()
    )
    n_bucket_fn = None
    if esc_cids_beam:
        def _n_buy_state(st, _cids=esc_cids_beam):
            sc = getattr(st, "shop_counts", ())
            return min(sum(int(sc[c]) for c in _cids if c < len(sc)), 15)

        n_bucket_fn = lambda item, _nf=_n_buy_state: _nf(item[0].state)
        if sig_fn is not None:
            _prev_sig = sig_fn
            sig_fn = lambda item, _ps=_prev_sig, _nf=_n_buy_state: (_ps(item), _nf(item[0].state))
        if macro_fn is not None:
            _prev_mac = macro_fn
            macro_fn = lambda item, _pm=_prev_mac, _nf=_n_buy_state: (_pm(item), _nf(item[0].state))

    def _select_beam(entries, cap_width, _sig_mask, _prio_fn, sig_fn=None, macro_fn=None, macro_cap_frac=0.70):
        return select_diverse_beam(
            entries,
            cap_width,
            _sig_mask,
            _prio_fn,
            sig_fn=sig_fn,
            macro_fn=macro_fn,
            macro_cap_frac=macro_cap_frac,
            pareto_ad=use_pareto_ad,
            n_bucket_fn=n_bucket_fn,
        )

    if goal_progress_bonus > 0.0 and not getattr(analysis, "is_full_clear", True) and hasattr(analysis, "goal_distance_table"):
        dist_tiers, d0, max_d = analysis.goal_distance_table()
        if dist_tiers:
            fallback_d = max_d + 1

            def _select_beam(entries, cap_width, _sig_mask, _prio_fn, sig_fn=None, macro_fn=None, macro_cap_frac=0.70):
                vis_map = {id(it[0]): it[1] for it in entries}

                def p_wrap(node, spares):
                    sc = _prio_fn(node, spares)
                    vis_entry = vis_map.get(id(node))
                    if vis_entry is not None:
                        sc += goal_progress_bonus * (d0 - _min_goal_dist(vis_entry, dist_tiers, fallback_d))
                    return sc

                def s_wrap(item):
                    base_sig = sig_fn(item) if sig_fn is not None else (item[0].state.done & _sig_mask)
                    return (_min_goal_dist(item[1], dist_tiers, fallback_d), base_sig)

                if macro_fn is not None:
                    return select_diverse_beam(
                        entries,
                        cap_width,
                        _sig_mask,
                        p_wrap,
                        sig_fn=s_wrap,
                        macro_fn=macro_fn,
                        macro_cap_frac=macro_cap_frac,
                        pareto_ad=use_pareto_ad,
                    )
                return select_diverse_beam(
                    entries,
                    cap_width,
                    _sig_mask,
                    p_wrap,
                    sig_fn=s_wrap,
                    pareto_ad=use_pareto_ad,
                )

    if s2_spatial and getattr(analysis, "scale_mask", 0) and getattr(tower, "uses_spatial_tools", False):
        _scale_evs = tuple(
            (1 << si, float(ev.value[0]) / float(ev.value[1]))
            for si, ev in enumerate(tower.events)
            if ev.kind == "scale" and isinstance(ev.value, tuple) and len(ev.value) >= 2 and ev.value[1] > 0 and ev.value[0] > ev.value[1]
        )
        if _scale_evs:
            _prev_select_beam = _select_beam

            def _select_beam(entries, cap_width, _sig_mask, _prio_fn, sig_fn=None, macro_fn=None, macro_cap_frac=0.70):
                rc_map = {id(it[0]): it[2] for it in entries}

                def p_scale_wrap(node, spares):
                    sc = _prio_fn(node, spares)
                    rc_val = rc_map.get(id(node), 0)
                    st = node.state
                    done_v = st.done
                    full_m = 1.0
                    adj_m = 1.0
                    for sbit, sm in _scale_evs:
                        if not (done_v & sbit):
                            full_m *= sm
                            if rc_val & sbit:
                                adj_m *= sm
                            else:
                                adj_m *= sm ** 0.70
                    if adj_m < full_m:
                        sc -= st.hp * (full_m - adj_m)
                    return sc

                if macro_fn is not None:
                    return _prev_select_beam(entries, cap_width, _sig_mask, p_scale_wrap, sig_fn=sig_fn, macro_fn=macro_fn, macro_cap_frac=macro_cap_frac)
                return _prev_select_beam(entries, cap_width, _sig_mask, p_scale_wrap, sig_fn=sig_fn)

    unreachable_hp = (
        (analysis.hp_mask & ~analysis.reachable_hp_mask(door_mask))
        if extra_doors == 0
        else 0
    )
    exit_cid_target = (
        tower.parts.get(tower.exit_at)
        if isinstance(getattr(tower, "parts", None), dict)
        else None
    )
    target_allows_exit = bool(
        target_comp is not None
        and exit_cid_target is not None
        and (int(target_comp) & (1 << exit_cid_target))
    )
    is_milestone_comp = target_done is None and target_comp is not None and not target_allows_exit
    caller_accept_fn = accept_fn
    if (
        target_done is None
        and target_comp is None
        and accept_fn is None
        and not analysis.relaxed_keys
        and not use_currency_pareto
        and not getattr(analysis, "has_nonmonotone_traits", False)
    ):
        if getattr(analysis, "is_full_clear", True) or (
            getattr(analysis, "boss_final_loss", 0) < 10**9
            and analysis.exit_hp_bound(root.state, unreachable_hp) >= 1
        ):
            accept_fn = lambda s, uhp=unreachable_hp: analysis.exit_hp_bound(s, uhp) >= 1

    def is_target(state, visited):
        if target_done is not None:
            if caller_accept_fn is not None and not caller_accept_fn(state):
                return False
            return state.done == target_done and visited == target_comp
        if target_comp is not None:
            if target_allows_exit:
                if state.at != tower.exit_at and not bool(visited & target_comp):
                    return False
            elif state.at == tower.exit_at or not bool(visited & target_comp):
                return False
            if target_req_mask and (int(state.done) & target_req_mask) != target_req_mask:
                return False
            if caller_accept_fn is not None and not caller_accept_fn(state):
                return False
            return True
        return state.at == tower.exit_at

    use_keys_feasible = (
        not getattr(analysis, "is_full_clear", True)
        and hasattr(analysis, "keys_feasible")
    )
    keys_feasible_fn = analysis.keys_feasible if use_keys_feasible else None
    if use_keys_feasible:
        if not keys_feasible_fn(root.state):
            if diagnostics is not None:
                diagnostics.key_feasibility_pruned += 1
            return None, None, 0
        spares0 = ()
    else:
        spares0 = analysis.keys_spare(root.state)
        if spares0 is None:
            if diagnostics is not None:
                diagnostics.key_feasibility_pruned += 1
            return None, None, 0
    if is_target(root.state, vis0):
        return root, root, 0

    work_mask = analysis.work_mask
    has_hazards = bool(
        getattr(tower, "cell_hazards", None)
        or getattr(tower, "uses_pincer_state", False)
        or getattr(tower, "uses_snipe_state", False)
        or getattr(tower, "zone_source_mask", 0)
    )
    bucket_mask = (
        s2_bucket_mask(tower, analysis, work_mask)
        if s2_spatial
        else getattr(analysis, "s1_bucket_mask", work_mask)
    )
    use_s2_hatred_pareto = bool(s2_spatial and not use_currency_pareto and getattr(tower, "uses_hatred_state", False))
    use_s2_plain_dom = bool(use_s2_hatred_pareto or (s2_spatial and getattr(tower, "uses_snipe_state", False)))
    gem_prog = analysis.gem_mask & ~(analysis.ward_gem_mask if getattr(analysis, "high_purge_mask", 0) else 0)
    prog_mask = tower.required if getattr(analysis, "is_full_clear", True) else (work_mask | gem_prog)
    uses_rich_plain_key = bool(
        getattr(tower, "uses_bomb_state", False)
        or getattr(tower, "uses_wand_state", False)
        or getattr(tower, "battle_choices", None)
        or getattr(tower, "uses_hatred_state", False)
        or getattr(tower, "uses_snipe_state", False)
        or getattr(tower, "uses_tool_state", False)
    )

    def _plain_state_key(st, vis_val):
        if use_s2_plain_dom:
            return s2_plain_state_key(
                tower,
                analysis,
                st,
                vis_val,
                has_hazards=has_hazards,
                uses_rich_plain_key=uses_rich_plain_key,
            )
        pos_k = (
            analysis.zero_hazard_reach(st.done, st.at, getattr(st, "snipe_pos", ()))[0]
            if has_hazards
            else vis_val
        )
        if uses_rich_plain_key:
            return (
                st.done, pos_k, getattr(st, "bombs", 0), getattr(st, "wands", 0),
                getattr(st, "hatred", 0), getattr(st, "snipe_pos", ()),
                getattr(st, "tools", ()),
                st.attack, st.defense, st.ward, st.rank, st.xp, st.keys,
            )
        return (st.done, pos_k)

    buckets = {}
    seed_roots = [(root, vis0, rc0, blk0, spares0)]
    if start_nodes:
        for extra_sn in start_nodes:
            _esp = getattr(extra_sn.state, "snipe_pos", ())
            ev0, erc0, eblk0 = (
                analysis.init_reach(extra_sn.state.done, extra_sn.state.at, _esp)
                if _esp
                else analysis.init_reach(extra_sn.state.done, extra_sn.state.at)
            )
            eroot, ev0, erc0, eblk0 = collect_free(
                tower, analysis, extra_sn, ev0, erc0, eblk0, allowed_event_mask,
                defer_leaf_hp=_defer_leaf,
            )
            if use_keys_feasible:
                if not keys_feasible_fn(eroot.state):
                    continue
                esp0 = ()
            else:
                esp0 = analysis.keys_spare(eroot.state)
                if esp0 is None:
                    continue
            seed_roots.append((eroot, ev0, erc0, eblk0, esp0))

    min_b0 = None
    for s_node, s_vis, s_rc, s_blk, s_sp in seed_roots:
        sb = (s_node.state.done & bucket_mask).bit_count()
        if min_b0 is None or sb < min_b0:
            min_b0 = sb
        s_entry = (s_node, s_vis, s_rc, s_blk, s_sp)
        dest_sb = buckets.setdefault(sb, {})
        if use_currency_pareto:
            rs = s_node.state
            rk = (rs.done, s_vis, rs.attack, rs.defense, rs.ward, rs.keys, getattr(rs, "shop_counts", ()))
            if has_xp_shops:
                rk += (rs.rank,)
            if s2_spatial:
                rk += (
                    analysis.zero_hazard_reach(rs.done, rs.at, getattr(rs, "snipe_pos", ()))[0] if has_hazards else s_vis,
                    getattr(rs, "bombs", 0),
                    getattr(rs, "wands", 0),
                    getattr(rs, "hatred", 0),
                    getattr(rs, "snipe_pos", ()),
                )
            dest_sb[rk] = _retain_currency_pareto(dest_sb.get(rk, ()), s_entry, has_xp_shops, has_lp_shops)
        else:
            pk = _plain_state_key(s_node.state, s_vis)
            if use_s2_hatred_pareto:
                insert_s2_plain_bucket(dest_sb, pk, s_entry, use_hatred_pareto=True)
            else:
                old_s = dest_sb.get(pk)
                if old_s is None or old_s[0].state.hp < s_node.state.hp:
                    dest_sb[pk] = s_entry
    b0 = min_b0 if min_b0 is not None else 0

    best = None
    sol_by_n = {}
    best_near = root
    best_near_req = (root.state.done & prog_mask).bit_count()
    best_near_key = (
        (best_near_req, root.state.attack + root.state.defense, root.state.hp)
        if score_mode == "max_ad"
        else (best_near_req, root.state.hp)
    )
    expanded = 0
    anchor_mk_mask = getattr(analysis, "mandatory_key_mask", 0) if anchor_pool_out is not None else 0

    max_b = max(analysis.total_work, bucket_mask.bit_count())
    if diagnostics is not None and max_b + 1 > len(diagnostics.bucket_nodes_expanded):
        extra0 = max_b + 1 - len(diagnostics.bucket_nodes_expanded)
        diagnostics.bucket_nodes_expanded.extend([0] * extra0)
        diagnostics.bucket_beam_dropped.extend([0] * extra0)
    b = b0 - 1
    while b < max_b:
        b += 1
        bucket = buckets.pop(b, None)
        if not bucket:
            continue
        if diagnostics is not None:
            diagnostics.buckets_visited += 1
            diagnostics.max_bucket_progress = max(diagnostics.max_bucket_progress, b)
            drops_before = diagnostics.beam_dropped
        if use_currency_pareto:
            raw_entries = []
            for plist in bucket.values():
                raw_entries.extend(plist)
                if diagnostics is not None:
                    diagnostics.pareto_group_sizes[len(plist)] += 1
            if macro_fn is not None:
                beam = _select_beam(
                    raw_entries, width, sig_mask, priority_fn, sig_fn=sig_fn,
                    macro_fn=macro_fn, macro_cap_frac=macro_cap_frac,
                )
            else:
                beam = _select_beam(raw_entries, width, sig_mask, priority_fn, sig_fn=sig_fn)
            dropped = len(raw_entries) - len(beam)
            if diagnostics is not None and dropped:
                diagnostics.beam_truncated_count += 1
                diagnostics.beam_dropped += dropped
            if has_shops:
                if diagnostics is not None:
                    shop_start = perf_counter_ns()
                beam = _expand_shop_beam(
                    tower, analysis, beam, width, priority_fn, sig_mask, sig_fn, diagnostics,
                    allow_hp_buys=allow_hp_buys, select_fn=_select_beam, macro_fn=macro_fn,
                    score_mode=score_mode, macro_cap_frac=macro_cap_frac,
                    defer_hp_buys=defer_hp_buys,
                )
                if diagnostics is not None:
                    diagnostics.shop_beam_ns += perf_counter_ns() - shop_start
        else:
            plain_entries = (
                flatten_s2_plain_bucket(bucket, use_hatred_pareto=True)
                if use_s2_hatred_pareto
                else list(bucket.values())
            )
            if macro_fn is not None:
                beam = _select_beam(
                    plain_entries, width, sig_mask, priority_fn, sig_fn=sig_fn,
                    macro_fn=macro_fn, macro_cap_frac=macro_cap_frac,
                )
            else:
                beam = _select_beam(plain_entries, width, sig_mask, priority_fn, sig_fn=sig_fn)
            dropped = len(plain_entries) - len(beam)
            if diagnostics is not None and dropped:
                diagnostics.beam_truncated_count += 1
                diagnostics.beam_dropped += dropped

        if diagnostics is not None:
            diagnostics.bucket_beam_dropped[b] += diagnostics.beam_dropped - drops_before

        for idx_in_beam, (node, vis, rc, blk, _) in enumerate(beam):
            if deadline is not None and (idx_in_beam & 7) == 0 and perf_counter() >= deadline:
                if diagnostics is not None:
                    diagnostics.deadline_hit += 1
                    diagnostics.nodes_expanded += idx_in_beam
                    diagnostics.bucket_nodes_expanded[b] += idx_in_beam
                return best, best_near, expanded

            before_node = expanded
            for cand, cand_vis, cand_rc, cand_blk in expand_node(
                tower, analysis, node, vis, rc, blk,
                door_mask, extra_mask, extra_doors=extra_doors,
                allowed_event_mask=allowed_event_mask,
                enable_macros=enable_macros,
                lazy_hp=lazy_hp,
                diagnostics=diagnostics,
                score_mode=score_mode,
                allow_hp_buys=allow_hp_buys,
                defer_hp_buys=defer_hp_buys,
                defer_hp_mult_tools=defer_hp_mult_tools,
            ):
                new = cand.state
                expanded += 1
                if new.at == tower.exit_at and target_done is None and not is_milestone_comp:
                    if best is None or _exit_key(new, use_ward, score_mode) > _exit_key(
                        best.state, use_ward, score_mode
                    ):
                        best = cand
                    if stop_on_first:
                        if diagnostics is not None:
                            diagnostics.nodes_expanded += idx_in_beam + 1
                            diagnostics.bucket_nodes_expanded[b] += idx_in_beam + 1
                        return best, best_near, expanded
                    continue

                req_cnt = (new.done & prog_mask).bit_count()
                near_key = (
                    (req_cnt, new.attack + new.defense, new.hp)
                    if score_mode == "max_ad"
                    else (req_cnt, new.hp)
                )
                if near_key > best_near_key:
                    best_near = cand
                    best_near_key = near_key

                if is_target(new, cand_vis):
                    if extra_solutions_out is not None and esc_cids_beam:
                        nb_k = _n_buy_state(new)
                        prev_nb = sol_by_n.get(nb_k)
                        if prev_nb is None or _exit_key(
                            new, use_ward, score_mode, analysis, is_milestone_comp
                        ) > _exit_key(
                            prev_nb.state, use_ward, score_mode, analysis, is_milestone_comp
                        ):
                            sol_by_n[nb_k] = cand
                    if best is None or _exit_key(
                        new, use_ward, score_mode, analysis, is_milestone_comp
                    ) > _exit_key(
                        best.state, use_ward, score_mode, analysis, is_milestone_comp
                    ):
                        best = cand
                    if stop_on_first:
                        if diagnostics is not None:
                            diagnostics.nodes_expanded += idx_in_beam + 1
                            diagnostics.bucket_nodes_expanded[b] += idx_in_beam + 1
                        if extra_solutions_out is not None and sol_by_n:
                            for k_n in sorted(sol_by_n):
                                extra_solutions_out.append(sol_by_n[k_n])
                        return best, best_near, expanded
                    continue
                if is_milestone_comp and new.at == tower.exit_at:
                    continue

                if accept_fn is not None and not accept_fn(new):
                    if diagnostics is not None:
                        diagnostics.hp_bound_pruned += 1
                    continue
                if keys_feasible_fn is not None:
                    if not keys_feasible_fn(new):
                        if diagnostics is not None:
                            diagnostics.key_feasibility_pruned += 1
                        continue
                    spares = ()
                else:
                    spares = analysis.keys_spare(new)
                    if spares is None:
                        if diagnostics is not None:
                            diagnostics.key_feasibility_pruned += 1
                        continue
                dest_b = (new.done & bucket_mask).bit_count()
                if dest_b <= b:
                    dest_b = b + 1
                if dest_b > max_b:
                    max_b = dest_b
                    if diagnostics is not None:
                        extra = max_b + 1 - len(diagnostics.bucket_nodes_expanded)
                        if extra > 0:
                            diagnostics.bucket_nodes_expanded.extend([0] * extra)
                            diagnostics.bucket_beam_dropped.extend([0] * extra)
                if anchor_pool_out is not None:
                    has_all_mk = (new.done & anchor_mk_mask) == anchor_mk_mask
                    a_sig = (has_all_mk, new.done & sig_mask, new.attack // 2, new.defense // 2)
                    a_sc = (1e9 if has_all_mk else 0.0) + priority_fn(cand, spares)
                    prev_a = anchor_pool_out.get(a_sig)
                    if prev_a is None or a_sc > prev_a[0]:
                        anchor_pool_out[a_sig] = (a_sc, cand)
                dest_bucket = buckets.setdefault(dest_b, {})
                cand_entry = (cand, cand_vis, cand_rc, cand_blk, spares)
                if use_currency_pareto:
                    k = (
                        new.done, cand_vis, new.attack, new.defense,
                        new.ward, new.keys, getattr(new, "shop_counts", ()),
                    )
                    if has_xp_shops:
                        k += (new.rank,)
                    if s2_spatial:
                        k += (
                            analysis.zero_hazard_reach(new.done, new.at, getattr(new, "snipe_pos", ()))[0]
                            if has_hazards
                            else cand_vis,
                            getattr(new, "bombs", 0),
                            getattr(new, "wands", 0),
                            getattr(new, "hatred", 0),
                            getattr(new, "snipe_pos", ()),
                            getattr(new, "tools", ()),
                        )
                    prior = dest_bucket.get(k, ())
                    kept = _retain_currency_pareto(prior, cand_entry, has_xp_shops, has_lp_shops)
                    dest_bucket[k] = kept
                    if diagnostics is not None:
                        diagnostics.currency_pareto_dropped += 1 + len(prior) - len(kept)
                else:
                    k = _plain_state_key(new, cand_vis)
                    if use_s2_hatred_pareto:
                        dom_drop = insert_s2_plain_bucket(
                            dest_bucket, k, cand_entry, use_hatred_pareto=True
                        )
                        if diagnostics is not None and dom_drop:
                            diagnostics.dominated_pruned += dom_drop
                    else:
                        old = dest_bucket.get(k)
                        if old is None or old[0].state.hp < new.hp:
                            dest_bucket[k] = cand_entry
                        if diagnostics is not None and old is not None:
                            diagnostics.dominated_pruned += 1
            if diagnostics is not None and before_node == expanded:
                diagnostics.dead_end_pruned += 1

        if diagnostics is not None:
            diagnostics.nodes_expanded += len(beam)
            diagnostics.bucket_nodes_expanded[b] += len(beam)

    if extra_solutions_out is not None and sol_by_n:
        for k_n in sorted(sol_by_n):
            extra_solutions_out.append(sol_by_n[k_n])
    return best, best_near, expanded


def _hp_only_priority(n, _):
    return float(n.state.hp)


_hp_only_priority._rust_heur_spec = ("hp_only",)


def _make_exit_hp_gt_accept(analysis, target_hp):
    fn = lambda s, thp=target_hp: analysis.exit_hp_bound(s) > thp
    fn._rust_hp_bound_gt = int(target_hp)
    return fn


def finish_to_exit(tower, analysis, node, allowed_doors=None, diagnostics=None):
    """Complete any remaining doors/boss from a required-complete node."""
    if node is None:
        return None
    if node.state.at == tower.exit_at:
        return node
    if (node.state.done & tower.required) != tower.required:
        return None
    doors = frozenset(analysis.door_indices) if allowed_doors is None else allowed_doors
    sol, _, _ = bucketed_beam_search(
        tower,
        analysis,
        width=100,
        allowed_doors=doors,
        priority_fn=_hp_only_priority,
        start_node=node,
        enable_macros=False,
        diagnostics=diagnostics,
    )
    return sol


def _chain_nodes(end_node):
    chain = []
    cur = end_node
    while cur is not None:
        chain.append(cur)
        cur = cur.parent
    chain.reverse()
    return chain


def _splice_window(tower, analysis, chain, start_idx, end_idx, new_end):
    """Splice an improved window node chain into full route and verify suffix."""
    anchor = chain[start_idx]
    mid_chain = _chain_nodes(new_end)[1:]
    cur = anchor
    for n in mid_chain:
        cur = Node(n.state, cur, n.event)

    wand_heal = getattr(tower, "wand_heal", 0)
    uses_dyn_walk = bool(getattr(tower, "uses_dynamic_walk", False))
    for suffix_node in chain[end_idx + 1:]:
        ev = suffix_node.event
        if isinstance(ev, tuple) and len(ev) == 2 and ev[0] == "use_wand":
            continue
        if isinstance(ev, tuple) and len(ev) == 2 and ev[0] == "use_tool":
            nxt = tower.resolve_tool(cur.state, ev[1])
            if nxt is None:
                return None
            cur = Node(nxt, cur, ev)
            continue
        if uses_dyn_walk:
            dyn_sc = tower.state_contacts(cur.state, need_moves=False)
            contacts, dist = None, None
        elif hasattr(tower, "reach_with_costs"):
            dyn_sc = None
            contacts, _, dist = tower.reach_with_costs(cur.state.done, cur.state.at)
        else:
            dyn_sc = None
            contacts, parents = tower.reach(cur.state.done, cur.state.at)
            dist = {c: 0 for c in parents}
        if isinstance(ev, tuple) and len(ev) == 2 and ev[0] == "bomb_adj4":
            if uses_dyn_walk or ev[1] not in dist:
                return None
            wloss = dist[ev[1]]
            nxt = tower.resolve_bomb(cur.state, None, ev[1], walk_loss=wloss) if cur.state.hp > wloss else None
        elif isinstance(ev, tuple) and len(ev) == 4 and ev[0] == "break":
            if uses_dyn_walk or ev[2] not in dist:
                return None
            wloss = dist[ev[2]]
            nxt = (
                tower.resolve_break(cur.state, ev[1], ev[2], target_idx=ev[3], walk_loss=wloss)
                if cur.state.hp > wloss
                else None
            )
        elif isinstance(ev, tuple) and len(ev) == 3 and ev[0] == "fly":
            if uses_dyn_walk or ev[2] not in dist:
                return None
            wloss = dist[ev[2]]
            nxt = tower.resolve_fly(cur.state, ev[1], ev[2], walk_loss=wloss) if cur.state.hp > wloss else None
        elif isinstance(ev, tuple) and len(ev) == 4 and ev[0] == "jump":
            if uses_dyn_walk or ev[2] not in dist:
                return None
            wloss = dist[ev[2]]
            nxt = tower.resolve_jump(cur.state, ev[1], ev[2], ev[3], walk_loss=wloss) if cur.state.hp > wloss else None
        elif isinstance(ev, tuple) and len(ev) == 3 and ev[0] == "open_floor_doors":
            if uses_dyn_walk or ev[2] not in dist:
                return None
            wloss = dist[ev[2]]
            nxt = (
                tower.resolve_open_floor_doors(cur.state, ev[1], ev[2], walk_loss=wloss)
                if cur.state.hp > wloss
                else None
            )
        elif isinstance(ev, tuple) and len(ev) == 2 and ev[0] == "bomb":
            if uses_dyn_walk:
                item = dyn_sc.get(ev[1])
                if item is None:
                    return None
                origin, wloss, arr_sn = item
            else:
                item = contacts.get(ev[1])
                if item is None:
                    return None
                origin, _ = item
                wloss, arr_sn = dist[origin], None
            if cur.state.hp <= wloss and wand_heal > 0 and getattr(cur.state, "wands", 0) > 0:
                k = (wloss + 1 - cur.state.hp + wand_heal - 1) // wand_heal
                if 1 <= k <= cur.state.wands:
                    ws = tower.resolve_wand(cur.state, k)
                    if ws is not None:
                        cur = Node(ws, cur, ("use_wand", k))
                        if uses_dyn_walk:
                            it2 = tower.state_contacts(cur.state, need_moves=False).get(ev[1])
                            if it2 is None:
                                return None
                            origin, wloss, arr_sn = it2
            nxt = tower.resolve_bomb(cur.state, ev[1], origin, walk_loss=wloss, snipe_pos=arr_sn)
        elif (
            isinstance(ev, int)
            or (isinstance(ev, tuple) and len(ev) == 3 and ev[0] == "battle_choice")
        ):
            if isinstance(ev, int):
                ev_idx, c_idx = ev, None
            else:
                _, ev_idx, c_idx = ev
            if uses_dyn_walk:
                item = dyn_sc.get(ev_idx)
                if item is None:
                    return None
                origin, wloss, arr_sn = item
            else:
                item = contacts.get(ev_idx)
                if item is None:
                    return None
                origin, _ = item
                wloss, arr_sn = dist[origin], None
            nxt = (
                (
                    tower.resolve(cur.state, ev_idx, origin, walk_loss=wloss, choice_idx=c_idx, snipe_pos=arr_sn)
                    if (wloss or c_idx is not None or arr_sn is not None)
                    else tower.resolve(cur.state, ev_idx, origin)
                )
                if cur.state.hp > wloss
                else None
            )
            if nxt is None and wand_heal > 0 and getattr(cur.state, "wands", 0) > 0:
                e_obj = tower.events[ev_idx]
                if e_obj.kind == "monster":
                    m_val = tower.effective_enemy(ev_idx, cur.state.done) if getattr(tower, "enemy_mutations", None) else e_obj.value
                    loss = _tower_battle_loss(
                        tower, m_val, cur.state.attack, cur.state.defense, cur.state.ward,
                        max(cur.state.hp - wloss, 1), getattr(cur.state, "hatred", 0),
                    )
                    need_hp = (wloss + loss) if loss is not None else None
                else:
                    need_hp = wloss
                if need_hp is not None and cur.state.hp <= need_hp:
                    k = (need_hp + 1 - cur.state.hp + wand_heal - 1) // wand_heal
                    if 1 <= k <= cur.state.wands:
                        ws = tower.resolve_wand(cur.state, k)
                        if ws is not None:
                            cur = Node(ws, cur, ("use_wand", k))
                            if uses_dyn_walk:
                                it2 = tower.state_contacts(cur.state, need_moves=False).get(ev_idx)
                                if it2 is not None:
                                    origin, wloss, arr_sn = it2
                            nxt = (
                                tower.resolve(
                                    cur.state, ev_idx, origin, walk_loss=wloss, choice_idx=c_idx, snipe_pos=arr_sn
                                )
                                if (wloss or c_idx is not None or arr_sn is not None)
                                else tower.resolve(cur.state, ev_idx, origin)
                            )
        else:
            return None
        if nxt is None:
            return None
        cur = Node(nxt, cur, ev)

    end_target = chain[-1].state
    if cur.state.done != end_target.done:
        return None
    s2_sp = bool(getattr(analysis, "uses_s2_spatial", False))
    if s2_sp and getattr(tower, "uses_hatred_state", False):
        cur_hat = getattr(cur.state, "hatred", 0)
        tgt_hat = getattr(end_target, "hatred", 0)
        better_pareto = (
            (cur.state.hp > end_target.hp and cur_hat <= tgt_hat)
            or (cur.state.hp >= end_target.hp and cur_hat < tgt_hat)
            or (cur.state.hp - end_target.hp > max(0, cur_hat - tgt_hat) * 4)
        )
        if not better_pareto:
            return None
    elif cur.state.hp <= end_target.hp:
        return None
    if cur.state.at != end_target.at:
        if end_target.at == tower.exit_at:
            return None
        if s2_sp and (getattr(tower, "has_any_hazards", False) or getattr(tower, "cell_hazards", None)):
            cur_z = analysis.zero_hazard_reach(cur.state.done, cur.state.at, getattr(cur.state, "snipe_pos", ()))[0]
            tgt_z = analysis.zero_hazard_reach(end_target.done, end_target.at, getattr(end_target, "snipe_pos", ()))[0]
            if cur_z != tgt_z:
                return None
        else:
            _, cur_comp = analysis.neighborhood(cur.state.done, cur.state.at)
            _, tgt_comp = analysis.neighborhood(end_target.done, end_target.at)
            if cur_comp != tgt_comp:
                return None
    return cur


def lns_optimize(tower, analysis, route_node, deadline, width=400, enable_macros=False,
                 diagnostics=None, priority_fn=None):
    """Sliding-window LNS re-optimization over verified route or pre-boss chains."""
    from .lns_polish import windowed_exact_polish

    return windowed_exact_polish(
        tower,
        analysis,
        route_node,
        deadline,
        width=width,
        enable_macros=enable_macros,
        diagnostics=diagnostics,
        priority_fn=priority_fn,
    )


def cross_door_repair(tower, analysis, best_node, heuristic, deadline, width=400,
                      step_back=6, enable_macros=False, diagnostics=None):
    """Iteratively challenge each optional door with all other doors free."""
    total_expanded = 0
    repair_logs = []
    all_doors = frozenset(analysis.door_indices)
    opt_door_mask = analysis.door_mask & ~analysis.mandatory_doors

    while perf_counter() < deadline:
        improved = False
        chain = _chain_nodes(best_node)
        opt_steps = [
            (pos, chain[pos].event)
            for pos in range(1, len(chain))
            if isinstance(chain[pos].event, int)
            and chain[pos].event >= 0
            and (opt_door_mask & (1 << chain[pos].event))
        ]
        opt_steps.reverse()

        for pos, door_idx in opt_steps:
            if perf_counter() >= deadline:
                break
            start_pos = max(0, pos - step_back)
            if chain[start_pos].state.done & (1 << door_idx):
                start_pos = pos - 1
            thp = best_node.state.hp
            allowed = all_doors - {door_idx}
            cand, _, exp = bucketed_beam_search(
                tower,
                analysis,
                width,
                allowed,
                heuristic,
                start_node=chain[start_pos],
                accept_fn=(
                    None
                    if getattr(analysis, "has_nonmonotone_traits", False)
                    else _make_exit_hp_gt_accept(analysis, thp)
                ),
                deadline=deadline,
                enable_macros=enable_macros,
                lazy_hp=True,
                diagnostics=diagnostics,
            )
            total_expanded += exp
            if cand is not None and cand.state.hp > best_node.state.hp:
                e = tower.events[door_idx]
                repair_logs.append({
                    "forbade": f"Map{e.at[0]}E{e.id}",
                    "from_step": start_pos,
                    "before_hp": best_node.state.hp,
                    "after_hp": cand.state.hp,
                    "expanded": exp,
                })
                best_node = cand
                improved = True
                break
        if not improved:
            break

    return best_node, total_expanded, repair_logs


def _update_near(tower, analysis, near, best_near, best_near_key, heur, best_near_heur, req_complete_nears):
    if near is None:
        return best_near, best_near_key, best_near_heur
    prog_mask = tower.required if analysis.is_full_clear else (analysis.work_mask | analysis.gem_mask)
    n_req = (near.state.done & prog_mask).bit_count()
    n_key = (n_req, near.state.hp)
    if n_key > best_near_key:
        best_near = near
        best_near_key = n_key
        best_near_heur = heur
    if analysis.is_full_clear and (near.state.done & tower.required) == tower.required:
        req_complete_nears.append(near)
    return best_near, best_near_key, best_near_heur


def _find_bleed_spike(tower, node):
    """Return (event_idx, max_loss, total_loss) for the costliest fight in node."""
    chain = _chain_nodes(node)
    events = tower.events
    m_spike = None
    max_loss = 0
    total_loss = 0
    for k in range(1, len(chain)):
        ev = chain[k].event
        if isinstance(ev, int) and events[ev].kind == "monster":
            loss = chain[k - 1].state.hp - chain[k].state.hp
            total_loss += loss
            if loss > max_loss:
                max_loss = loss
                m_spike = ev
    return m_spike, max_loss, total_loss


def _splice_shop_window(
    tower, analysis, chain, start_idx, end_idx, new_end, *, preserve_terminal_resources=True
):
    """Splice a shop-aware window chain into full prefix/route and replay suffix."""
    anchor = chain[start_idx]
    cur = anchor
    for n in _chain_nodes(new_end)[1:]:
        cur = Node(n.state, cur, n.event)

    for suffix_node in chain[end_idx + 1:]:
        ev = suffix_node.event
        if isinstance(ev, tuple) and ev[0] == "shop":
            si, oi = ev[1], ev[2]
            sh = tower.shops[si]
            vis, _, _ = analysis.init_reach(cur.state.done, cur.state.at)
            if not analysis.is_shop_avail(vis, cur.state.done, si):
                return None
            origin = cur.state.at if sh.remote else analysis.pick_shop_origin(vis, si, cur.state.at)
            if origin is None:
                return None
            nxt = tower.resolve_shop(cur.state, si, oi, origin)
            if nxt is None:
                return None
            cur = Node(nxt, cur, ev)
        else:
            contacts, _ = tower.reach(cur.state.done, cur.state.at)
            item = contacts.get(ev)
            if item is None:
                return None
            origin, _ = item
            nxt = tower.resolve(cur.state, ev, origin)
            if nxt is None:
                return None
            cur = Node(nxt, cur, ev)

    end_target = chain[-1].state
    if cur.state.done != end_target.done:
        return None
    if cur.state.hp <= end_target.hp:
        return None
    if not preserve_terminal_resources:
        return cur
    if (
        cur.state.attack >= end_target.attack
        and cur.state.defense >= end_target.defense
        and cur.state.ward >= end_target.ward
        and cur.state.gold >= end_target.gold
        and cur.state.shop_counts == end_target.shop_counts
        and getattr(cur.state, "equips", ()) == getattr(end_target, "equips", ())
    ):
        return cur
    return None


def _shop_lns_polish(
    tower, analysis, node, priority_fn, deadline, width=70, *, preserve_terminal_resources=True
):
    """Sliding-window shop-aware LNS optimizing HP while preserving suffix legality."""
    best = node
    for win_size, stride in ((18, 8), (28, 12)):
        sw = 0
        while perf_counter() < deadline:
            chain = _chain_nodes(best)
            work_indices = [
                k for k in range(1, len(chain))
                if isinstance(chain[k].event, int)
                and chain[k].event != analysis.boss_index
                and (
                    chain[k].state.hp < chain[k - 1].state.hp
                    or tower.events[chain[k].event].kind == "door"
                )
            ]
            if sw >= len(work_indices):
                break
            ew = min(sw + win_size - 1, len(work_indices) - 1)
            if ew - sw < 3:
                break
            i = work_indices[sw] - 1
            j = work_indices[ew + 1] - 1 if ew + 1 < len(work_indices) else len(chain) - 1
            sw += stride
            while j > i + 1 and chain[j].state.at not in analysis._parts:
                j -= 1
            if j <= i + 1 or chain[i].state.at not in analysis._parts:
                continue
            st_i = chain[i].state
            st_j = chain[j].state
            delta_done = st_j.done & ~st_i.done
            if not delta_done:
                continue
            win_doors = frozenset(idx for idx in analysis.door_indices if delta_done & (1 << idx))
            _, target_comp = analysis.neighborhood(st_j.done, st_j.at)
            max_sc = st_j.shop_counts
            accept = lambda s, msc=max_sc: all(a <= b for a, b in zip(s.shop_counts, msc))
            cand, _, _ = bucketed_beam_search(
                tower, analysis, width, win_doors, priority_fn,
                start_node=Node(st_i), accept_fn=accept,
                deadline=min(deadline, perf_counter() + 0.25),
                allowed_event_mask=delta_done, target_done=st_j.done,
                target_comp=target_comp, lazy_hp=False,
            )
            if cand is None or not all(a <= b for a, b in zip(cand.state.shop_counts, max_sc)):
                continue
            spliced = _splice_shop_window(
                tower,
                analysis,
                chain,
                i,
                j,
                cand,
                preserve_terminal_resources=preserve_terminal_resources,
            )
            if spliced is not None and spliced.state.hp > best.state.hp:
                best = spliced
    return best


def _shop_tail_window_rescue(
    tower, analysis, anchor, all_doors, deadline, *, width=200, enable_macros=False, diagnostics=None
):
    """Multi-heuristic tail-window rescue from a high-progress shop-tower near node."""
    chain = _chain_nodes(anchor)
    if len(chain) < 6 or perf_counter() >= deadline:
        return None, None, 0
    heurs = (
        ("def", _shop_exchange_priority(analysis, 1.1, 2.0, 0.5), True),
        ("atk", _shop_exchange_priority(analysis, 2.2, 1.0, 0.4), True),
        ("bal_nohp", _shop_exchange_priority(analysis, 1.45, 1.45, 1.0), False),
    )
    fracs = (0.90, 0.80, 0.68) if len(chain) >= 24 else (0.75, 0.50)
    total_exp = 0
    best_near = None
    best_near_key = None
    for frac in fracs:
        if perf_counter() >= deadline:
            break
        cp_idx = max(1, min(len(chain) - 2, int(len(chain) * frac)))
        start_node = chain[cp_idx]
        for _, rheur, allow_hp in heurs:
            now = perf_counter()
            if now >= deadline:
                break
            step_dl = min(deadline, now + min(0.85, max(0.20, (deadline - now) * 0.40)))
            sol, near, expanded = bucketed_beam_search(
                tower,
                analysis,
                width,
                all_doors,
                rheur,
                start_node=start_node,
                deadline=step_dl,
                enable_macros=enable_macros,
                lazy_hp=True,
                diagnostics=diagnostics,
                allow_hp_buys=allow_hp,
                goal_progress_bonus=300.0,
                macro_cap_frac=0.25,
                diversity_mode=1,
            )
            total_exp += expanded
            if sol is not None:
                return sol, near or best_near, total_exp
            if near is not None:
                nkey = ((near.state.done & (analysis.work_mask | analysis.gem_mask)).bit_count(), near.state.hp)
                if best_near_key is None or nkey > best_near_key:
                    best_near = near
                    best_near_key = nkey
    return None, best_near, total_exp


def _choke_point_deferral_search(
    tower, analysis, near_node, all_doors, deadline, *, width=60,
    enable_macros=False, diagnostics=None,
):
    """Defer the costliest bleed choke point to clear earlier resources, then punch through."""
    m_spike, max_loss, total_loss = _find_bleed_spike(tower, near_node)
    if (
        m_spike is None
        or max_loss < 150
        or max_loss * 8 < total_loss
        or deadline - perf_counter() < 3.5
    ):
        return None, None, 0

    total_exp = 0
    pre_mask = analysis.all_events_mask & ~(1 << m_spike)
    rem = deadline - perf_counter()
    pre_heur = _shop_exchange_priority(analysis, 1.4, 1.4, 4.0)
    _, pre_cp, exp2a = bucketed_beam_search(
        tower, analysis, min(width, 40), all_doors, pre_heur,
        deadline=min(deadline, perf_counter() + min(4.2, rem * 0.42)),
        allowed_event_mask=pre_mask, enable_macros=enable_macros,
        lazy_hp=True, diagnostics=diagnostics,
    )
    total_exp += exp2a
    if pre_cp is None:
        return None, None, total_exp

    rem = deadline - perf_counter()
    sol, best_near, exp2b = bucketed_beam_search(
        tower, analysis, min(width, 56), all_doors,
        _shop_exchange_priority(analysis, 2.2, 0.6, 2.0),
        start_node=pre_cp,
        deadline=min(deadline, perf_counter() + min(4.8, rem * 0.65)),
        enable_macros=enable_macros, lazy_hp=True, diagnostics=diagnostics,
        allow_hp_buys=True, goal_progress_bonus=300.0,
    )
    total_exp += exp2b
    if sol is not None:
        return sol, best_near, total_exp

    if deadline - perf_counter() >= 2.0:
        lns_budget = min(1.2, (deadline - perf_counter()) * 0.35)
        pre_cp_opt = _shop_lns_polish(
            tower, analysis, pre_cp, pre_heur, perf_counter() + lns_budget, width=70,
        )
        sol2, near2, exp2c = bucketed_beam_search(
            tower, analysis, min(width, 56), all_doors,
            _shop_exchange_priority(analysis, 2.5, 0.5, 2.0),
            start_node=pre_cp_opt, deadline=deadline,
            enable_macros=enable_macros, lazy_hp=True, diagnostics=diagnostics,
            allow_hp_buys=True, goal_progress_bonus=300.0,
        )
        total_exp += exp2c
        if sol2 is not None:
            return sol2, near2, total_exp
        if near2 is not None and (
            best_near is None
            or (near2.state.done.bit_count(), near2.state.hp)
            > (best_near.state.done.bit_count(), best_near.state.hp)
        ):
            best_near = near2
    return None, best_near, total_exp


def _scale_deferral_heuristic(analysis):
    if analysis.has_shops:
        ks = 2.0 if getattr(analysis, "has_key_sell_shops", False) else 1.0
        return _shop_exchange_priority(analysis, 1.4, 1.4, ks)
    tower = analysis.tower
    key_scarce = (
        not getattr(analysis, "is_full_clear", True)
        and getattr(analysis, "door_indices", None) is not None
        and hasattr(analysis, "rem_keys")
        and len(analysis.door_indices)
        > sum(tower.initial.keys)
        + sum(analysis.rem_keys(0, c) for c in range(len(tower.initial.keys)))
    )
    s2_sp = bool(getattr(analysis, "uses_s2_spatial", False))
    hp_scale_prod = 1.0
    if s2_sp and analysis.scale_mask:
        rem_sc = analysis.scale_mask
        while rem_sc:
            sb = rem_sc & -rem_sc
            rem_sc ^= sb
            ev_sc = tower.events[sb.bit_length() - 1]
            if isinstance(ev_sc.value, tuple) and ev_sc.value and ev_sc.value[0] > 1:
                hp_scale_prod *= float(ev_sc.value[0])
    div = (hp_scale_prod ** 0.04) if hp_scale_prod > 1.0 else 1.0
    kw = (
        1.20
        if (s2_sp and key_scarce and getattr(tower, "uses_dynamic_walk", False))
        else (0.65 if (s2_sp and key_scarce) else 0.0)
    )
    ps_gamma = 0.50 if (s2_sp and hp_scale_prod > 1.0) else 0.0
    return _smooth_stat_priority(
        analysis,
        atk_mult=1.25 / div,
        def_mult=1.19 / div,
        ward_mult=1.0,
        key_weight=kw,
        prescale_gamma=ps_gamma,
    )


def _scale_deferral_search(
    tower, analysis, all_doors, deadline, *, width=200,
    enable_macros=False, diagnostics=None, heur=None,
    score_mode="hp", diversity_mode=0, macro_cap_frac=None,
    allow_hp_buys=None,
):
    """Defer ATK/DEF or S2 HP multiplicative scale events until stats accumulate, then unlock and finish."""
    defer_mask = _ad_scale_mask(tower, analysis) or analysis.scale_mask
    if not defer_mask or deadline - perf_counter() < 0.4:
        return None, None, 0
    if heur is None:
        heur = _scale_deferral_heuristic(analysis)
    eff_allow_hp = analysis.has_shops if allow_hp_buys is None else allow_hp_buys
    pre_mask = analysis.all_events_mask & ~defer_mask
    _, pre_scale_contacts, _ = analysis.init_reach(pre_mask, tower.initial.at)
    post_scale_frac = (analysis.work_mask & ~pre_scale_contacts).bit_count() / max(analysis.total_work, 1)
    s2_sp = bool(getattr(analysis, "uses_s2_spatial", False))
    hp_sc_prod = 1.0
    if s2_sp and analysis.scale_mask:
        rem_sc_p0 = analysis.scale_mask
        while rem_sc_p0:
            sb_p0 = rem_sc_p0 & -rem_sc_p0
            rem_sc_p0 ^= sb_p0
            ev_p0 = tower.events[sb_p0.bit_length() - 1]
            if isinstance(ev_p0.value, tuple) and ev_p0.value and ev_p0.value[0] > 1:
                hp_sc_prod *= float(ev_p0.value[0])
    if s2_sp:
        run_w = s2_scale_deferral_width(tower, width)
    else:
        run_w = (
            width
            if score_mode == "max_ad"
            else (min(width, 280) if (post_scale_frac > 0.05 and width >= 280) else min(width, 200))
        )
    if s2_sp and score_mode != "max_ad":
        p1_share = 0.72 if hp_sc_prod > 1.0 else 0.50
    elif post_scale_frac <= 0.05:
        p1_share = 0.82 if score_mode == "max_ad" else (0.78 if analysis.has_shops else 0.65)
    elif score_mode == "max_ad":
        p1_share = min(0.82, max(0.74, 0.86 - 0.5 * post_scale_frac))
    else:
        p1_share = min(0.65, max(0.55, 0.70 - 0.6 * post_scale_frac))
    rem = deadline - perf_counter()
    anchor_pool = {} if s2_sp else None
    p1_goal_bonus = (
        200.0
        if (s2_sp and getattr(tower, "uses_dynamic_walk", False))
        else (0.0 if s2_sp else 300.0)
    )
    use_s2_dual = bool(
        s2_sp
        and getattr(tower, "uses_dynamic_walk", False)
        and hp_sc_prod > 1.0
        and score_mode != "max_ad"
        and not analysis.has_shops
        and rem >= 5.0
    )
    p1_total = rem * p1_share
    if use_s2_dual:
        arm_w = max(8, min(run_w, int(round(run_w * min(1.0, p1_total / 16.0)))))
        p1_a_deadline = min(deadline, perf_counter() + p1_total * 0.55)
        sol1, pre_cp, exp1 = bucketed_beam_search(
            tower, analysis, arm_w, all_doors, heur,
            deadline=p1_a_deadline,
            allowed_event_mask=pre_mask, enable_macros=enable_macros,
            allow_hp_buys=eff_allow_hp, goal_progress_bonus=p1_goal_bonus,
            diagnostics=diagnostics,
            macro_cap_frac=macro_cap_frac, diversity_mode=diversity_mode,
            score_mode=score_mode, anchor_pool_out=anchor_pool,
        )
        if sol1 is not None:
            return sol1, pre_cp, exp1
        key_scarce = (
            not getattr(analysis, "is_full_clear", True)
            and getattr(analysis, "door_indices", None) is not None
            and hasattr(analysis, "rem_keys")
            and len(analysis.door_indices)
            > sum(tower.initial.keys)
            + sum(analysis.rem_keys(0, c) for c in range(len(tower.initial.keys)))
        )
        _, arm_b_spec = s2_dual_beam_params(
            hp_sc_prod, key_scarce=key_scarce, uses_dynamic_walk=True
        )
        heur_b = _smooth_stat_priority(analysis, **arm_b_spec)
        anchor_pool_b = {}
        p1_b_deadline = min(deadline, perf_counter() + p1_total * 0.45)
        if p1_b_deadline - perf_counter() >= 0.8:
            sol1b, pre_cp_b, exp1b = bucketed_beam_search(
                tower, analysis, arm_w, all_doors, heur_b,
                deadline=p1_b_deadline,
                allowed_event_mask=pre_mask, enable_macros=enable_macros,
                allow_hp_buys=eff_allow_hp, goal_progress_bonus=p1_goal_bonus,
                diagnostics=diagnostics,
                macro_cap_frac=macro_cap_frac, diversity_mode=diversity_mode,
                score_mode=score_mode, anchor_pool_out=anchor_pool_b,
            )
            exp1 += exp1b
            if sol1b is not None:
                return sol1b, pre_cp_b, exp1
            if pre_cp is None or (pre_cp_b is not None and pre_cp_b.state.hp > pre_cp.state.hp):
                pre_cp = pre_cp_b
        extra_starts = None
        picked = s2_merge_diverse_anchors(
            (anchor_pool, anchor_pool_b), analysis, hp_scale_prod=hp_sc_prod, limit=8
        )
        if picked:
            if hp_sc_prod > 1.0:
                from .s2_accel import s2_decoupled_scale_anchors
                picked = s2_decoupled_scale_anchors(tower, analysis, picked, max_anchors=10)
            pre_cp = picked[0]
            extra_starts = picked[1:]
    else:
        sol1, pre_cp, exp1 = bucketed_beam_search(
            tower, analysis, run_w, all_doors, heur,
            deadline=min(deadline, perf_counter() + p1_total),
            allowed_event_mask=pre_mask, enable_macros=enable_macros,
            allow_hp_buys=eff_allow_hp, goal_progress_bonus=p1_goal_bonus,
            diagnostics=diagnostics,
            macro_cap_frac=macro_cap_frac, diversity_mode=diversity_mode,
            score_mode=score_mode, anchor_pool_out=anchor_pool,
        )
        if sol1 is not None:
            return sol1, pre_cp, exp1
        extra_starts = None
        if anchor_pool:
            pool_vals = list(anchor_pool.values())
            has_mk_vals = [it for it in pool_vals if it[0] >= 1e9]
            elig_vals = has_mk_vals if has_mk_vals else pool_vals
            if s2_sp and not analysis.is_full_clear and analysis.gem_mask:
                max_g_prog = max((c.state.done & analysis.gem_mask).bit_count() for _, c in elig_vals)
                min_g_prog = max(0, max_g_prog - 6)
                elig_vals = [
                    (sc_a, c)
                    for sc_a, c in elig_vals
                    if (c.state.done & analysis.gem_mask).bit_count() >= min_g_prog
                ]
            else:
                prog_m_anc = tower.required if analysis.is_full_clear else (analysis.work_mask | analysis.gem_mask)
                max_anc_prog = max((c.state.done & prog_m_anc).bit_count() for _, c in elig_vals)
                min_anc_prog = max(0, max_anc_prog - (18 if has_mk_vals else 12))
                elig_vals = [
                    (sc_a, c)
                    for sc_a, c in elig_vals
                    if (c.state.done & prog_m_anc).bit_count() >= min_anc_prog
                ]
            if hp_sc_prod > 1.0 and hasattr(analysis, "unlocked_potions"):
                base_hp_w = (hp_sc_prod ** 0.50) if s2_sp else 1.0
                extra_hp_w = max(0.0, hp_sc_prod * 0.65 - base_hp_w)
                ranked_anchors = sorted(
                    (
                        (
                            sc_a + extra_hp_w * (
                                cand_a.state.hp
                                + analysis.unlocked_potions(cand_a.state.done, cand_a.state.at)
                            ),
                            cand_a,
                        )
                        for sc_a, cand_a in elig_vals
                    ),
                    key=lambda x: x[0],
                    reverse=True,
                )
            else:
                ranked_anchors = sorted(elig_vals, key=lambda x: x[0], reverse=True)
            picked = []
            seen_done = set()
            for _, cand_a in ranked_anchors:
                if cand_a.state.done in seen_done:
                    continue
                seen_done.add(cand_a.state.done)
                picked.append(cand_a)
                if len(picked) >= 6:
                    break
            if pre_cp is not None and pre_cp.state.done not in seen_done and not has_mk_vals:
                picked.insert(0, pre_cp)
                picked = picked[:6]
            if picked:
                if s2_sp and hp_sc_prod > 1.0:
                    from .s2_accel import s2_decoupled_scale_anchors
                    picked = s2_decoupled_scale_anchors(tower, analysis, picked, max_anchors=8)
                pre_cp = picked[0]
                extra_starts = picked[1:]
    if pre_cp is None or perf_counter() >= deadline:
        return None, pre_cp, exp1
    p2_goal_bonus = (
        (2.0 if getattr(heur, "_rust_heur_spec", ("",))[0] == "max_ad_exchange" else 50.0)
        if score_mode == "max_ad"
        else (180.0 if s2_sp else 300.0)
    )
    p2_heur = (
        _smooth_stat_priority(
            analysis,
            atk_mult=0.58 if use_s2_dual else 0.65,
            def_mult=0.62 if use_s2_dual else 0.70,
            ward_mult=0.40 if use_s2_dual else 0.45,
            key_weight=0.38 if use_s2_dual else 0.45,
            scale_phase=True,
            prescale_gamma=(1.0 if use_s2_dual else 0.85) if hp_sc_prod > 1.0 else 0.0,
        )
        if (s2_sp and score_mode != "max_ad" and not analysis.has_shops and not _ad_scale_mask(tower, analysis))
        else heur
    )
    p2_w = (
        max(10, min(run_w, int(round(run_w * min(1.0, max(0.0, deadline - perf_counter()) / 6.0)))))
        if use_s2_dual
        else run_w
    )
    sol2, near2, exp2 = bucketed_beam_search(
        tower, analysis, p2_w, all_doors, p2_heur,
        start_node=pre_cp, start_nodes=extra_starts, deadline=deadline,
        enable_macros=enable_macros, allow_hp_buys=eff_allow_hp,
        goal_progress_bonus=p2_goal_bonus, diagnostics=diagnostics,
        macro_cap_frac=macro_cap_frac, diversity_mode=diversity_mode,
        score_mode=score_mode,
    )
    return sol2, near2 or pre_cp, exp1 + exp2


def _select_r3_anchors(anchors, best_near, prog_mask, limit=2):
    """Deduplicate and rank Phase R3 prefix-rescue anchors, protecting healthy high-HP near-max anchors."""
    pool = []
    for node in anchors:
        if node is not None and node not in pool:
            pool.append(node)
    if best_near is not None and best_near not in pool:
        pool.append(best_near)
    if not pool:
        return []
    pool.sort(
        key=lambda n: ((n.state.done & prog_mask).bit_count(), n.state.hp),
        reverse=True,
    )
    max_p = (pool[0].state.done & prog_mask).bit_count()
    near_top = [n for n in pool if (n.state.done & prog_mask).bit_count() >= max_p - 3]
    healthiest = max(near_top, key=lambda n: n.state.hp)
    if healthiest is not pool[0] and healthiest.state.hp >= pool[0].state.hp + 600:
        ordered = [healthiest] + [n for n in pool if n is not healthiest]
        return ordered[:limit]
    return pool[:limit]


def solve_tower(
    tower, seconds=90.0, width=600, enable_macros=False,
    *, collect_diagnostics: bool = False, score_mode: str = "hp",
):
    """Run the search portfolio, with optional aggregate and per-run diagnostics in meta."""
    if score_mode not in ("hp", "max_ad"):
        raise ValueError(f"unsupported score_mode: {score_mode!r}")
    start_time = perf_counter()
    deadline = start_time + seconds
    analysis = TowerAnalysis(tower)
    all_doors = frozenset(analysis.door_indices)

    total_expanded = 0
    best = None
    best_heur = None
    best_near = None
    best_near_key = (-1, -1, -1) if score_mode == "max_ad" else (-1, -1)
    best_near_heur = None
    req_complete_nears = []
    run_logs = []
    portfolio_budget_exhausted = False
    use_ward = getattr(analysis, "use_ward", False)

    def _better_sol(cand):
        return cand is not None and (
            best is None
            or _exit_key(cand.state, use_ward, score_mode) > _exit_key(best.state, use_ward, score_mode)
        )

    def new_diagnostics():
        if not collect_diagnostics:
            return None
        return _SearchDiagnostics(
            [0] * (analysis.total_work + 1), [0] * (analysis.total_work + 1)
        )

    def log_run(run, diagnostics):
        if diagnostics is not None:
            run["diagnostics"] = diagnostics
        run_logs.append(run)

    if score_mode == "max_ad":
        ad_defer_mask = _ad_scale_mask(tower, analysis) or analysis.scale_mask
        prog_mask = tower.required if analysis.is_full_clear else (analysis.work_mask | analysis.gem_mask)
        if analysis.has_shops:
            large_opt = analysis.total_work > 150 and not analysis.is_full_clear
            very_large_opt = analysis.total_work > 360 and not analysis.is_full_clear
            use_sd = bool(ad_defer_mask and not analysis.is_full_clear)
            v_mcap = 0.40 if getattr(analysis, "_shop_unlock_mask", None) else None
            if seconds <= 25.0 and large_opt:
                if very_large_opt:
                    max_ad_primary = (
                        ("max_ad_nohp_bal", _max_ad_exchange_priority(analysis, 0.0, 1.08, 0.50, 0.88), min(width, 300), 0.68, False, 0, v_mcap),
                        ("max_ad_nohp_sbal", _max_ad_exchange_priority(analysis, 0.0, 1.08, 0.55, 0.88), min(width, 300), 0.22, False, 1, v_mcap),
                    )
                    tail_nohp = ("max_ad_nohp_def", _max_ad_exchange_priority(analysis, -0.03, 1.08, 0.52, 0.88), min(width, 260), 0.10, False, 1, v_mcap)
                    tail_hp = ("max_ad_hp_fallback", _shop_exchange_priority(analysis, 1.5, 1.5, 1.15, gold_mult=0.92), min(width, 240), 0.10, True, 1, v_mcap)
                else:
                    max_ad_primary = (
                        ("max_ad_nohp_bal", _max_ad_exchange_priority(analysis, 0.0, 1.08, 0.50, 0.88), min(width, 300), 0.58, False, 1, 0.40),
                        ("max_ad_nohp_sbal", _max_ad_exchange_priority(analysis, 0.0, 1.08, 0.55, 0.88), min(width, 300), 0.27, False, 1, 0.40),
                    )
                    tail_nohp = ("max_ad_nohp_def", _max_ad_exchange_priority(analysis, -0.03, 1.08, 0.52, 0.88), min(width, 260), 0.15, False, 1, 0.40)
                    tail_hp = ("max_ad_hp_fallback", _shop_exchange_priority(analysis, 1.5, 1.5, 1.15, gold_mult=0.92), min(width, 240), 0.15, True, 1, 0.40)
            else:
                if very_large_opt:
                    sbal_w = min(width, 400 if v_mcap else 500)
                    max_ad_primary = (
                        ("max_ad_nohp_bal_fast", _max_ad_exchange_priority(analysis, 0.0, 1.08, 0.50, 0.88), min(width, 300), 0.18, False, 0, None),
                        ("max_ad_nohp_sbal", _max_ad_exchange_priority(analysis, 0.0, 1.08, 0.55, 0.88), sbal_w, 0.28, False, 1, v_mcap),
                        ("max_ad_nohp_bal_div", _max_ad_exchange_priority(analysis, 0.0, 1.08, 0.50, 0.88), min(width, 300), 0.18, False, 1, v_mcap),
                        ("max_ad_nohp_sbal_wide", _max_ad_exchange_priority(analysis, 0.0, 1.08, 0.56, 0.88), min(width, 650), 0.26, False, 1, v_mcap),
                    )
                    tail_nohp = ("max_ad_nohp_sbal_mid", _max_ad_exchange_priority(analysis, 0.0, 1.08, 0.54, 0.88), min(width, 400), 0.10, False, 0, v_mcap)
                    tail_hp = ("max_ad_hp_fallback", _shop_exchange_priority(analysis, 1.5, 1.5, 1.15, gold_mult=0.92), min(width, 300), 0.10, True, 1, v_mcap)
                else:
                    w_mid = min(width, 500) if large_opt else width
                    w_sbal = min(width, max(300, int(width * 0.50))) if large_opt else width
                    w_wide = min(width, max(300, int(width * 0.55))) if large_opt else width
                    w_def = min(width, max(300, int(width * 0.45))) if large_opt else width
                    w_tail = min(width, 400) if large_opt else width
                    max_ad_primary = (
                        ("max_ad_nohp_bal_mid", _max_ad_exchange_priority(analysis, 0.0, 1.08, 0.50, 0.88), w_mid, 0.24, False, 1, 0.40),
                        ("max_ad_nohp_sbal", _max_ad_exchange_priority(analysis, 0.0, 1.08, 0.55, 0.88), w_sbal, 0.28, False, 1, 0.40),
                        ("max_ad_nohp_bal_wide", _max_ad_exchange_priority(analysis, 0.0, 1.08, 0.52, 0.88), w_wide, 0.24, False, 1, 0.40),
                        ("max_ad_nohp_def", _max_ad_exchange_priority(analysis, -0.02, 1.08, 0.54, 0.88), w_def, 0.16, False, 1, 0.40),
                    )
                    tail_nohp = ("max_ad_nohp_atk", _max_ad_exchange_priority(analysis, 0.02, 1.08, 0.54, 0.88), w_tail, 0.08, False, 1, 0.40)
                    tail_hp = ("max_ad_hp_fallback", _shop_exchange_priority(analysis, 1.5, 1.5, 1.15, gold_mult=0.92), min(width, 300), 0.08, True, 1, 0.40)

            tail_weight = tail_nohp[3]
            for ridx, (rlabel, heur, rw, rweight, r_allow_hp, r_div, r_mcap) in enumerate(max_ad_primary):
                now = perf_counter()
                if now >= deadline:
                    portfolio_budget_exhausted = True
                    break
                rem_w = sum(w for _, _, _, w, _, _, _ in max_ad_primary[ridx:]) + tail_weight
                run_deadline = min(deadline, now + (deadline - now) * (rweight / rem_w))
                rdiag = new_diagnostics()
                if use_sd:
                    sol, near, expanded = _scale_deferral_search(
                        tower, analysis, all_doors, run_deadline,
                        width=rw, enable_macros=enable_macros,
                        diagnostics=rdiag, heur=heur,
                        score_mode="max_ad", diversity_mode=r_div, macro_cap_frac=r_mcap,
                        allow_hp_buys=r_allow_hp,
                    )
                else:
                    sol, near, expanded = bucketed_beam_search(
                        tower, analysis, rw, all_doors, heur,
                        deadline=run_deadline, enable_macros=enable_macros,
                        lazy_hp=True, diagnostics=rdiag, allow_hp_buys=r_allow_hp,
                        macro_cap_frac=r_mcap, diversity_mode=r_div, score_mode="max_ad",
                    )
                total_expanded += expanded
                if _better_sol(sol):
                    best = sol
                    best_heur = heur
                if near is not None:
                    n_req = (near.state.done & prog_mask).bit_count()
                    n_key = (n_req, near.state.attack + near.state.defense, near.state.hp)
                    if n_key > best_near_key:
                        best_near = near
                        best_near_key = n_key
                        best_near_heur = heur
                log_run({
                    "run": rlabel,
                    "seconds": round(perf_counter() - now, 2),
                    "width": rw,
                    "expanded": expanded,
                    "exit_hp": sol.state.hp if sol is not None else None,
                    "exit_ad": (sol.state.attack + sol.state.defense) if sol is not None else None,
                    "near_req": (near.state.done & prog_mask).bit_count() if near else 0,
                    "near_hp": near.state.hp if near else None,
                }, rdiag)

            now = perf_counter()
            if now >= deadline:
                portfolio_budget_exhausted = True
            else:
                rlabel, heur, rw, _, r_allow_hp, r_div, r_mcap = tail_hp if best is None else tail_nohp
                rdiag = new_diagnostics()
                if use_sd:
                    sol, near, expanded = _scale_deferral_search(
                        tower, analysis, all_doors, deadline,
                        width=rw, enable_macros=enable_macros,
                        diagnostics=rdiag, heur=heur,
                        score_mode="max_ad", diversity_mode=r_div, macro_cap_frac=r_mcap,
                        allow_hp_buys=r_allow_hp,
                    )
                else:
                    sol, near, expanded = bucketed_beam_search(
                        tower, analysis, rw, all_doors, heur,
                        deadline=deadline, enable_macros=enable_macros,
                        lazy_hp=True, diagnostics=rdiag, allow_hp_buys=r_allow_hp,
                        macro_cap_frac=r_mcap, diversity_mode=r_div, score_mode="max_ad",
                    )
                total_expanded += expanded
                if _better_sol(sol):
                    best = sol
                    best_heur = heur
                if near is not None:
                    n_req = (near.state.done & prog_mask).bit_count()
                    n_key = (n_req, near.state.attack + near.state.defense, near.state.hp)
                    if n_key > best_near_key:
                        best_near = near
                        best_near_key = n_key
                        best_near_heur = heur
                log_run({
                    "run": rlabel,
                    "seconds": round(perf_counter() - now, 2),
                    "width": rw,
                    "expanded": expanded,
                    "exit_hp": sol.state.hp if sol is not None else None,
                    "exit_ad": (sol.state.attack + sol.state.defense) if sol is not None else None,
                    "near_req": (near.state.done & prog_mask).bit_count() if near else 0,
                    "near_hp": near.state.hp if near else None,
                }, rdiag)
        else:
            free_ad_runs = (
                ("max_ad_free_ex", bool(ad_defer_mask and not analysis.is_full_clear), _max_ad_exchange_priority(analysis), 0.55),
                ("max_ad_free_smooth", bool(ad_defer_mask and not analysis.is_full_clear), _smooth_stat_priority(analysis, atk_mult=1.0, def_mult=1.0), 0.45),
            )
            for ridx, (rlabel, use_sd, heur, rweight) in enumerate(free_ad_runs):
                now = perf_counter()
                if now >= deadline:
                    portfolio_budget_exhausted = True
                    break
                rem_w = sum(w for _, _, _, w in free_ad_runs[ridx:])
                run_deadline = min(deadline, now + (deadline - now) * (rweight / rem_w))
                rdiag = new_diagnostics()
                if use_sd:
                    sol, near, expanded = _scale_deferral_search(
                        tower, analysis, all_doors, run_deadline,
                        width=width, enable_macros=enable_macros,
                        diagnostics=rdiag, heur=heur,
                        score_mode="max_ad", diversity_mode=1,
                    )
                else:
                    sol, near, expanded = bucketed_beam_search(
                        tower, analysis, width, all_doors, heur,
                        deadline=run_deadline, enable_macros=enable_macros,
                        lazy_hp=True, diagnostics=rdiag,
                        diversity_mode=1, score_mode="max_ad",
                    )
                total_expanded += expanded
                if _better_sol(sol):
                    best = sol
                    best_heur = heur
                if near is not None:
                    n_req = (near.state.done & prog_mask).bit_count()
                    n_key = (n_req, near.state.attack + near.state.defense, near.state.hp)
                    if n_key > best_near_key:
                        best_near = near
                        best_near_key = n_key
                        best_near_heur = heur
                log_run({
                    "run": rlabel,
                    "seconds": round(perf_counter() - now, 2),
                    "width": width,
                    "expanded": expanded,
                    "exit_hp": sol.state.hp if sol is not None else None,
                    "exit_ad": (sol.state.attack + sol.state.defense) if sol is not None else None,
                    "near_req": (near.state.done & prog_mask).bit_count() if near else 0,
                    "near_hp": near.state.hp if near else None,
                }, rdiag)

        elapsed = perf_counter() - start_time
        best_near_req = (best_near.state.done & prog_mask).bit_count() if best_near else 0
        meta = {
            "elapsed_seconds": round(elapsed, 2),
            "expanded": total_expanded,
            "runs": run_logs,
            "score_mode": score_mode,
            "best_hp": best.state.hp if best is not None else None,
            "best_ad": (best.state.attack + best.state.defense) if best is not None else None,
            "best_near_req": best_near_req,
            "best_near_hp": best_near.state.hp if best_near is not None else None,
            "best_near_state": asdict(best_near.state) if best_near is not None else None,
        }
        if collect_diagnostics:
            diagnostics = asdict(new_diagnostics())
            for run in run_logs:
                counters = asdict(run["diagnostics"])
                for key, count in counters.items():
                    if key == "max_bucket_progress":
                        diagnostics[key] = max(diagnostics[key], count)
                    elif isinstance(count, list):
                        if len(count) > len(diagnostics[key]):
                            diagnostics[key].extend([0] * (len(count) - len(diagnostics[key])))
                        for i, value in enumerate(count):
                            diagnostics[key][i] += value
                    else:
                        diagnostics[key] += count
                if "near_req" in run:
                    counters["stop_reason"] = (
                        "solved" if run["exit_hp"] is not None else
                        "timeout" if counters["deadline_hit"] else "frontier_exhausted"
                    )
                run["diagnostics"] = counters
            diagnostics["stop_reason"] = (
                "solved" if best is not None else
                "timeout" if portfolio_budget_exhausted or diagnostics["deadline_hit"] or elapsed >= seconds
                else "frontier_exhausted"
            )
            diagnostics["total_progress"] = analysis.total_work
            diagnostics["shop_expansions_by_currency"] = {
                currency: diagnostics.pop(f"shop_{currency}_expansions") for currency in ("gold", "xp", "lp")
            }
            meta["diagnostics"] = diagnostics
        return best, meta

    # Stage 1: Multi-regime 100% free-door portfolio (~60% of budget)
    key_scarce = False
    if analysis.has_shops:
        short_large_shop = seconds <= 25.0 and analysis.total_work > 100
        has_hp_exchange = any(
            getattr(analysis, f"best_hp_per_{c}", 0.0) > 0 for c in ("gold", "xp", "lp")
        )
        mandatory_doors = getattr(analysis, "mandatory_doors", 0)
        has_buyable_key_deficit = (
            not analysis.is_full_clear
            and getattr(analysis, "buyable_key_colors", None)
            and hasattr(analysis, "rem_keys")
            and any(
                c in analysis.buyable_key_colors
                and (mandatory_doors & analysis.doors_by_color[c]).bit_count()
                > tower.initial.keys[c] + analysis.rem_keys(0, c)
                for c in range(analysis.num_keys)
            )
        )
        large_exchange_shop = short_large_shop or (
            has_buyable_key_deficit and seconds <= 45.0 and analysis.total_work > 100
        )
        if large_exchange_shop and not analysis.is_full_clear and has_hp_exchange:
            if getattr(analysis, "unbuyable_scarce_keys", ()):
                regimes = (
                    ("shop_exchange_key_conserve", 1.6, 1.4, 0.56, 15.0, 0.10),
                    ("shop_exchange_key_mid", 1.6, 1.0, 0.17, 4.0, 0.20),
                    ("shop_exchange_balanced", 1.6, 1.4, 0.14, 1.00, 1.00),
                    ("shop_exchange_attack", 1.8, 0.75, 0.13, 0.00, 1.00),
                )
            elif has_buyable_key_deficit:
                kg_ap = 1.00 if getattr(analysis, "_shop_unlock_mask", None) else 0.25
                regimes = (
                    ("shop_exchange_key_gold", 1.2, 1.3, 0.62, 5.00, kg_ap),
                    ("shop_exchange_balanced", 1.6, 1.4, 0.15, 1.00, 1.00),
                    ("shop_exchange_attack", 1.8, 0.75, 0.12, 0.00, 1.00),
                    ("shop_exchange_defense", 1.2, 1.5, 0.11, 1.00, 0.28),
                )
            else:
                regimes = (
                    ("shop_exchange_balanced", 1.6, 1.4, 0.33, 1.00, 1.00),
                    ("shop_exchange_attack", 1.8, 0.75, 0.21, 0.00, 1.00),
                    ("shop_exchange_compact", 1.6, 1.4, 0.19, 1.00, 0.75),
                    ("shop_exchange_defense", 1.2, 1.5, 0.27, 1.00, 0.28),
                )
            stage1_width = min(width, 160)
        elif short_large_shop and not analysis.is_full_clear and getattr(analysis, "buyable_key_colors", ()):
            regimes = (
                ("shop_exchange_key_narrow", 1.6, 1.4, 0.55, 1.00, 0.09),
                ("shop_atk_burst", 2.0, 1.4, 0.25, 0.60, 1.15),
                ("shop_balanced", 1.6, 1.4, 0.20, 0.78, 1.00),
            )
            stage1_width = min(width, 160)
        elif short_large_shop and not analysis.is_full_clear and not has_hp_exchange:
            regimes = (
                ("shop_narrow_fast", 2.0, 1.4, 0.25, 0.78, 1.00),
                ("shop_atk_burst", 2.0, 1.4, 0.35, 0.60, 1.15),
                ("shop_balanced", 1.6, 1.4, 0.22, 0.78, 1.00),
                ("shop_def_patient", 1.2, 1.3, 0.18, 0.90, 0.90),
            )
            stage1_width = min(width, 160)
        else:
            regimes = (
                ("shop_atk_burst", 2.0, 1.4, 0.50, 0.60, 1.15),
                ("shop_balanced", 1.6, 1.4, 0.28, 0.78, 1.00),
                ("shop_def_patient", 1.2, 1.3, 0.22, 0.90, 0.90),
            )
            if short_large_shop:
                stage1_width = min(width, 160)
            elif seconds <= 30.0:
                stage1_width = min(width, 240)
            else:
                stage1_width = min(width, 350)
        stage1_end = min(deadline, start_time + (seconds if seconds <= 30.0 else seconds * 0.85))
    else:
        key_scarce = (
            not getattr(analysis, "is_full_clear", True)
            and getattr(analysis, "door_indices", None) is not None
            and hasattr(analysis, "rem_keys")
            and len(analysis.door_indices)
            > sum(tower.initial.keys)
            + sum(analysis.rem_keys(0, c) for c in range(len(tower.initial.keys)))
        )
        has_b_choices = bool(getattr(tower, "battle_choices", None))
        if not analysis.is_full_clear and has_b_choices:
            kw_bc = 0.35 if key_scarce else 0.0
            regimes = (
                ("free_smooth_stat", kw_bc, 1.0, 0.72, 1.30, 0.85),
                ("free_smooth_stat", kw_bc, 1.0, 0.18, 1.18, 0.92),
                ("free_balanced_k1.6", 1.6, 1.4, 0.10, 0.88, 1.0),
            )
        elif key_scarce and getattr(analysis, "uses_s2_spatial", False) and (
            getattr(tower, "uses_dynamic_walk", False) or getattr(analysis, "has_hp_punish", False)
        ):
            regimes = (
                ("free_smooth_stat", 0.65, 1.0, 0.48, 1.25, 1.15),
                ("free_tight_k2.5", 2.5, 1.4, 0.30, 0.88, 1.0),
                ("free_balanced_k1.6", 1.6, 1.4, 0.22, 0.88, 1.0),
            )
        elif key_scarce and getattr(analysis, "uses_s2_spatial", False) and (
            getattr(tower, "uses_bomb_state", False) or getattr(tower, "uses_spatial_tools", False)
        ):
            regimes = (
                ("free_conv_k0.2", 0.2, 1.0, 0.22, 0.88, 1.0),
                ("free_smooth_stat", 0.50, 1.0, 0.30, 1.00, 1.00),
                ("free_smooth_stat", 0.45, 1.0, 0.26, 1.65, 1.00),
                ("free_smooth_stat", 0.45, 1.0, 0.22, 1.00, 1.65),
            )
        elif key_scarce:
            regimes = (
                ("free_conv_k0.2", 0.2, 1.0, 0.30, 0.88, 1.0),
                ("free_tight_k2.5", 2.5, 1.4, 0.42, 0.88, 1.0),
                ("free_balanced_k1.6", 1.6, 1.4, 0.28, 0.88, 1.0),
            )
        elif not analysis.is_full_clear:
            regimes = (
                ("free_smooth_stat", 0.0, 1.0, 0.62, 0.90, 1.10),
                ("free_tight_k2.5", 2.5, 1.4, 0.23, 0.88, 1.0),
                ("free_balanced_k1.6", 1.6, 1.4, 0.15, 0.88, 1.0),
            )
        else:
            regimes = (
                ("free_tight_k2.5", 2.5, 1.4, 0.50, 0.88, 1.0),
                ("free_balanced_k1.6", 1.6, 1.4, 0.28, 0.88, 1.0),
                ("free_loose_k1.0", 1.0, 1.2, 0.22, 0.88, 1.0),
            )
        stage1_end = min(
            deadline,
            start_time + seconds * (
                0.85 if (getattr(analysis, "uses_s2_spatial", False) and analysis.scale_mask)
                else (
                    0.82 if (not analysis.is_full_clear and has_b_choices)
                    else (0.72 if (not analysis.is_full_clear and not key_scarce) else 0.60)
                )
            ),
        )
        stage1_width = min(width, 600)
        if getattr(analysis, "uses_s2_spatial", False):
            if getattr(tower, "cell_hazards", None):
                stage1_width = min(stage1_width, 84)
            elif has_b_choices and seconds < 10.0:
                stage1_width = min(stage1_width, 180)
            else:
                stage1_width = min(stage1_width, 220)
        elif not analysis.is_full_clear and analysis.total_work > 100 and seconds <= 25.0:
            stage1_width = min(stage1_width, 220)

    choke_deferral_ran = False
    if (
        analysis.scale_mask
        and not analysis.is_full_clear
        and deadline - perf_counter() >= 0.5
    ):
        sd_start = perf_counter()
        s2_dyn_sd = bool(
            getattr(analysis, "uses_s2_spatial", False)
            and getattr(tower, "uses_dynamic_walk", False)
            and not analysis.has_shops
        )
        sd_budget = (
            seconds * 0.74
            if s2_dyn_sd
            else min(
                seconds * (
                    0.72
                    if (getattr(analysis, "uses_s2_spatial", False) and not analysis.has_shops)
                    else (
                        0.34
                        if (analysis.total_work > 360 and getattr(analysis, "boss_final_loss", 0) > 0)
                        else (0.42 if analysis.total_work > 360 else (0.64 if analysis.has_shops else 0.50))
                    )
                ),
                12.5,
            )
        )
        sd_w = min(width, 280) if (analysis.total_work > 360 and width >= 280) else min(width, 200)
        sd_diag = new_diagnostics()
        sd_heur = _scale_deferral_heuristic(analysis)
        s_sol, s_near, s_exp = _scale_deferral_search(
            tower, analysis, all_doors,
            min(deadline, sd_start + sd_budget),
            width=sd_w, enable_macros=enable_macros,
            diagnostics=sd_diag, heur=sd_heur,
        )
        total_expanded += s_exp
        if s_sol is not None:
            best = s_sol
            best_heur = sd_heur
        best_near, best_near_key, best_near_heur = _update_near(
            tower, analysis, s_near, best_near, best_near_key, sd_heur, best_near_heur, req_complete_nears
        )
        prog_mask = tower.required if analysis.is_full_clear else (analysis.work_mask | analysis.gem_mask)
        log_run({
            "run": "scale_deferral",
            "seconds": round(perf_counter() - sd_start, 2),
            "width": sd_w,
            "expanded": s_exp,
            "exit_hp": s_sol.state.hp if s_sol is not None else None,
            "near_req": (s_near.state.done & prog_mask).bit_count() if s_near else 0,
            "near_hp": s_near.state.hp if s_near else None,
        }, sd_diag)
        if (
            best is None
            and analysis.has_shops
            and _ad_scale_mask(tower, analysis)
            and getattr(analysis, "boss_final_loss", 0) > 0
            and deadline - perf_counter() >= 1.5
        ):
            sd2_start = perf_counter()
            sd2_w = min(width, 400 if getattr(analysis, "_shop_unlock_mask", None) else 300)
            sd2_diag = new_diagnostics()
            sd2_heur = _max_ad_exchange_priority(
                analysis, 0.0, 1.08,
                0.55 if getattr(analysis, "_shop_unlock_mask", None) else 0.50,
                0.88,
            )
            s2_sol, s2_near, s2_exp = _scale_deferral_search(
                tower, analysis, all_doors,
                min(deadline, sd2_start + min(seconds * 0.55, 16.0)),
                width=sd2_w, enable_macros=enable_macros,
                diagnostics=sd2_diag, heur=sd2_heur,
                score_mode="max_ad", diversity_mode=1,
                macro_cap_frac=(0.40 if getattr(analysis, "_shop_unlock_mask", None) else None),
                allow_hp_buys=False,
            )
            total_expanded += s2_exp
            if s2_sol is not None:
                best = s2_sol
                best_heur = sd2_heur
            best_near, best_near_key, best_near_heur = _update_near(
                tower, analysis, s2_near, best_near, best_near_key, sd2_heur, best_near_heur, req_complete_nears
            )
            log_run({
                "run": "scale_deferral_nohp",
                "seconds": round(perf_counter() - sd2_start, 2),
                "width": sd2_w,
                "expanded": s2_exp,
                "exit_hp": s2_sol.state.hp if s2_sol is not None else None,
                "near_req": (s2_near.state.done & prog_mask).bit_count() if s2_near else 0,
                "near_hp": s2_near.state.hp if s2_near else None,
            }, sd2_diag)

    for ridx, (rlabel, ks, gm, rweight, gd, ap) in enumerate(regimes):
        if best is not None:
            break
        if rlabel == "shop_exchange_compact" and best is None:
            continue
        now = perf_counter()
        if now >= stage1_end:
            portfolio_budget_exhausted = True
            break
        rem_w = sum(w for _, _, _, w, _, _ in regimes[ridx:])
        run_deadline = min(deadline, now + (stage1_end - now) * (rweight / rem_w))
        if rlabel == "shop_exchange_key_gold":
            heur = _shop_exchange_priority(analysis, ks, gm, gd, gold_mult=2.0)
            run_width = max(1, min(stage1_width, round(stage1_width * ap)))
        elif rlabel.startswith("shop_exchange_"):
            heur = _shop_exchange_priority(analysis, ks, gm, gd)
            run_width = max(1, min(stage1_width, round(stage1_width * ap)))
        elif rlabel == "free_smooth_stat":
            ps_g = (
                1.0
                if (
                    getattr(analysis, "uses_s2_spatial", False)
                    and analysis.scale_mask
                    and not getattr(tower, "uses_dynamic_walk", False)
                )
                else 0.0
            )
            heur = _smooth_stat_priority(
                analysis, atk_mult=gd, def_mult=ap, key_weight=ks, prescale_gamma=ps_g
            )
            run_width = min(stage1_width, 400)
        else:
            heur = DynamicHeuristic(
                analysis, gamma=gm, key_scale=ks, dyn_sort=True, gold_discount=gd, atk_pref=ap
            )
            run_width = min(stage1_width, 60) if rlabel in ("free_conv_k0.2", "shop_narrow_fast") else stage1_width
        accept = (
            None if (analysis.has_shops or getattr(analysis, "has_nonmonotone_traits", False))
            else (_make_exit_hp_gt_accept(analysis, best.state.hp) if best is not None else None)
        )
        run_diagnostics = new_diagnostics()
        sol, near, expanded = bucketed_beam_search(
            tower,
            analysis,
            run_width,
            all_doors,
            heur,
            accept_fn=accept,
            deadline=run_deadline,
            enable_macros=enable_macros,
            lazy_hp=True,
            diagnostics=run_diagnostics,
        )
        total_expanded += expanded
        if sol is not None and (best is None or sol.state.hp > best.state.hp):
            best = sol
            best_heur = heur
        best_near, best_near_key, best_near_heur = _update_near(
            tower, analysis, near, best_near, best_near_key, heur, best_near_heur, req_complete_nears
        )
        prog_mask = tower.required if analysis.is_full_clear else (analysis.work_mask | analysis.gem_mask)
        log_run({
            "run": rlabel,
            "seconds": round(perf_counter() - now, 2),
            "width": run_width,
            "expanded": expanded,
            "exit_hp": sol.state.hp if sol is not None else None,
            "near_req": (near.state.done & prog_mask).bit_count() if near else 0,
            "near_hp": near.state.hp if near else None,
        }, run_diagnostics)
        if (
            rlabel == "shop_exchange_key_mid"
            and best is None
            and best_near is not None
            and not choke_deferral_ran
            and deadline - perf_counter() >= 4.5
        ):
            choke_deferral_ran = True
            choke_start = perf_counter()
            choke_diag = new_diagnostics()
            c_sol, c_near, c_exp = _choke_point_deferral_search(
                tower, analysis, best_near, all_doors,
                min(deadline, choke_start + 9.5),
                width=min(width, 60), enable_macros=enable_macros,
                diagnostics=choke_diag,
            )
            total_expanded += c_exp
            if c_sol is not None and (best is None or c_sol.state.hp > best.state.hp):
                best = c_sol
                best_heur = heur
            best_near, best_near_key, best_near_heur = _update_near(
                tower, analysis, c_near, best_near, best_near_key, heur, best_near_heur, req_complete_nears
            )
            log_run({
                "run": "shop_choke_deferral",
                "seconds": round(perf_counter() - choke_start, 2),
                "width": min(width, 60),
                "expanded": c_exp,
                "exit_hp": c_sol.state.hp if c_sol is not None else None,
                "near_req": (c_near.state.done & prog_mask).bit_count() if c_near else 0,
                "near_hp": c_near.state.hp if c_near else None,
            }, choke_diag)
            if best is not None:
                break

    # Wider fallback if no full solution was found in Stage 1
    fallback_end = deadline if analysis.has_shops else min(deadline, start_time + seconds * (0.98 if not req_complete_nears else 0.70))
    if (
        analysis.has_shops
        and not analysis.is_full_clear
        and best is None
        and best_near is not None
        and not choke_deferral_ran
        and fallback_end - perf_counter() >= 4.5
    ):
        choke_deferral_ran = True
        choke_start = perf_counter()
        choke_diag = new_diagnostics()
        c_sol, c_near, c_exp = _choke_point_deferral_search(
            tower, analysis, best_near, all_doors,
            min(fallback_end, choke_start + 8.5),
            width=min(width, 60), enable_macros=enable_macros,
            diagnostics=choke_diag,
        )
        total_expanded += c_exp
        if c_sol is not None:
            best = c_sol
            best_heur = best_near_heur
        best_near, best_near_key, best_near_heur = _update_near(
            tower, analysis, c_near, best_near, best_near_key, best_near_heur, best_near_heur, req_complete_nears
        )
        prog_mask = analysis.work_mask | analysis.gem_mask
        log_run({
            "run": "shop_choke_deferral",
            "seconds": round(perf_counter() - choke_start, 2),
            "width": min(width, 60),
            "expanded": c_exp,
            "exit_hp": c_sol.state.hp if c_sol is not None else None,
            "near_req": (c_near.state.done & prog_mask).bit_count() if c_near else 0,
            "near_hp": c_near.state.hp if c_near else None,
        }, choke_diag)
    if (
        best is None
        and total_expanded > 0
        and analysis.has_shops
        and not analysis.is_full_clear
        and perf_counter() < fallback_end
    ):
        hp_fb_width = min(width, 100) if fallback_end - perf_counter() >= 4.0 else min(width, 60)
        hp_fb_regimes = (
            ("shop_narrow_hp_bal", 1.7, 1.6, 0.5, 1.0, 0.85),
            ("shop_narrow_hp_atk", 3.5, 0.4, 0.0, 0.0, 0.15),
        )
        hp_fb_start = perf_counter()
        hp_fb_total = max(fallback_end - hp_fb_start, 0.0)
        hp_fb_spent = 0.0
        for rlabel, atk_m, def_m, ks_val, gold_m, frac in hp_fb_regimes:
            now = perf_counter()
            if now >= fallback_end or best is not None:
                break
            hp_fb_spent += hp_fb_total * frac
            rdeadline = min(fallback_end, hp_fb_start + hp_fb_spent)
            rheur = _shop_exchange_priority(analysis, atk_m, def_m, key_cost_scale=ks_val, gold_mult=gold_m)
            rdiag = new_diagnostics()
            sol, near, expanded = bucketed_beam_search(
                tower,
                analysis,
                hp_fb_width,
                all_doors,
                rheur,
                deadline=rdeadline,
                enable_macros=enable_macros,
                lazy_hp=True,
                diagnostics=rdiag,
                allow_hp_buys=True,
            )
            total_expanded += expanded
            if sol is not None and (best is None or sol.state.hp > best.state.hp):
                best = sol
                best_heur = rheur
            best_near, best_near_key, best_near_heur = _update_near(
                tower, analysis, near, best_near, best_near_key, best_near_heur or rheur, best_near_heur, req_complete_nears
            )
            prog_mask = analysis.work_mask | analysis.gem_mask
            log_run({
                "run": rlabel,
                "seconds": round(perf_counter() - now, 2),
                "width": hp_fb_width,
                "expanded": expanded,
                "exit_hp": sol.state.hp if sol is not None else None,
                "near_req": (near.state.done & prog_mask).bit_count() if near else 0,
                "near_hp": near.state.hp if near else None,
            }, rdiag)
            if best is not None:
                break
    if (
        best is None
        and total_expanded > 0
        and not analysis.has_shops
        and not analysis.is_full_clear
        and key_scarce
        and perf_counter() < fallback_end
    ):
        now = perf_counter()
        if getattr(analysis, "_perm_src_count", 0) >= 2:
            sm_deadline = min(fallback_end, now + (fallback_end - now) * 0.94)
            sm_width = min(max(width, 400), 450)
            sm_heur = _smooth_stat_priority(analysis, atk_mult=1.20, def_mult=0.90, key_weight=0.0)
        else:
            sm_deadline = min(fallback_end, now + (fallback_end - now) * 0.82)
            sm_width = min(max(width, 150), 160)
            sm_heur = _smooth_stat_priority(analysis, atk_mult=1.20, def_mult=0.90, key_weight=0.35)
        sm_diag = new_diagnostics()
        sol, near, expanded = bucketed_beam_search(
            tower,
            analysis,
            sm_width,
            all_doors,
            sm_heur,
            deadline=sm_deadline,
            enable_macros=enable_macros,
            lazy_hp=True,
            diagnostics=sm_diag,
        )
        total_expanded += expanded
        if sol is not None:
            best = sol
            best_heur = sm_heur
        best_near, best_near_key, best_near_heur = _update_near(
            tower, analysis, near, best_near, best_near_key, best_near_heur or sm_heur, best_near_heur, req_complete_nears
        )
        prog_mask = tower.required if analysis.is_full_clear else (analysis.work_mask | analysis.gem_mask)
        log_run({
            "run": "free_smooth_fallback",
            "seconds": round(perf_counter() - now, 2),
            "width": sm_width,
            "expanded": expanded,
            "exit_hp": sol.state.hp if sol is not None else None,
            "near_req": (near.state.done & prog_mask).bit_count() if near else 0,
            "near_hp": near.state.hp if near else None,
        }, sm_diag)
    if best is None and perf_counter() < fallback_end:
        now = perf_counter()
        if analysis.has_shops:
            fb_width = min(max(width, 180), 280)
        elif getattr(analysis, "uses_s2_spatial", False):
            fb_width = (
                min(max(width, 130), 140)
                if getattr(tower, "cell_hazards", None)
                else min(max(width, 320), 360)
            )
        elif not analysis.is_full_clear and seconds <= 25.0:
            fb_width = min(max(width, 450), 500)
        else:
            fb_width = min(max(width * 2, 1200), 2000)
        boss_unbroken = (
            best_near is None
            or (
                tower.events[analysis.boss_index].kind == "monster"
                and _tower_battle_loss(
                    tower,
                    tower.effective_enemy(analysis.boss_index, best_near.state.done)
                    if tower.enemy_mutations
                    else tower.events[analysis.boss_index].value,
                    best_near.state.attack,
                    best_near.state.defense,
                    best_near.state.ward,
                    best_near.state.hp,
                ) is None
            )
        )
        if not analysis.has_shops and not analysis.is_full_clear and (best_near_heur is None or boss_unbroken):
            fb_heur = _smooth_stat_priority(
                analysis, atk_mult=0.95, def_mult=1.05, key_weight=0.35 if key_scarce else 0.0
            )
        else:
            fb_heur = (
                best_near_heur
                if best_near_heur is not None
                else DynamicHeuristic(analysis, gamma=1.4, key_scale=2.0, dyn_sort=True)
            )
        run_diagnostics = new_diagnostics()
        sol, near, expanded = bucketed_beam_search(
            tower,
            analysis,
            fb_width,
            all_doors,
            fb_heur,
            deadline=fallback_end,
            enable_macros=enable_macros,
            lazy_hp=True,
            diagnostics=run_diagnostics,
        )
        total_expanded += expanded
        if sol is not None:
            best = sol
            best_heur = fb_heur
        best_near, best_near_key, best_near_heur = _update_near(
            tower, analysis, near, best_near, best_near_key, fb_heur, best_near_heur, req_complete_nears
        )
        prog_mask = tower.required if analysis.is_full_clear else (analysis.work_mask | analysis.gem_mask)
        log_run({
            "run": "free_wide_fallback",
            "seconds": round(perf_counter() - now, 2),
            "width": fb_width,
            "expanded": expanded,
            "exit_hp": sol.state.hp if sol is not None else None,
            "near_req": (near.state.done & prog_mask).bit_count() if near else 0,
            "near_hp": near.state.hp if near else None,
        }, run_diagnostics)

    # Phase R3: Multi-core Rust iterative widening & residual-budget prefix rescue (only if best is None)
    if (
        best is None
        and HAS_RUST_CORE
        and not getattr(analysis, "has_self_destruct", False)
        and total_expanded > 0
        and not analysis.is_full_clear
        and hasattr(tower, "parts")
        and fallback_end - perf_counter() >= 0.4
    ):
        rem_r3 = fallback_end - perf_counter()
        if analysis.has_shops:
            rescue_reserve = (
                min(5.6, rem_r3 * 0.48)
                if (rem_r3 >= 1.8 and len(analysis.shops) > 1 and len(tower.events) >= 500)
                else (min(4.5, rem_r3 * 0.36) if rem_r3 >= 1.8 else 0.0)
            )
            wide_end = min(fallback_end, perf_counter() + max(0.0, rem_r3 - rescue_reserve))
            if getattr(analysis, "unbuyable_scarce_keys", ()):
                base_ks_w = min(max(width * 2, 480), 600) if len(tower.events) >= 500 else min(max(width * 5, 1500), 1600)
                smooth_ks_w = 320 if len(tower.events) >= 500 else min(max(width * 4, 800), 1200)
                r3_wide_runs = (
                    ("rust_wide_smooth_ks_d2", _smooth_stat_priority(analysis, 1.5, 1.5, 0.85), smooth_ks_w, True, 2, None, 0.65),
                    ("rust_wide_ex_ks1", _shop_exchange_priority(analysis, 1.6, 1.4, 1.0), base_ks_w, False, 0, None, 0.35),
                )
            elif has_buyable_key_deficit:
                base_kg_w = min(max(width, 320), 420)
                if len(analysis.shops) > 1:
                    base_d2_w = min(max(width * 2, 560), 600) if len(tower.events) >= 500 else 800
                    r3_wide_runs = (
                        ("rust_wide_ex_key_gold", _shop_exchange_priority(analysis, 1.2, 1.3, 5.0, gold_mult=2.0), base_kg_w, False, 1, 0.35, 0.36),
                        ("rust_wide_ex_bal_d2", _shop_exchange_priority(analysis, 1.6, 1.4, 0.33), base_d2_w, False, 2, 0.35, 0.64),
                    )
                else:
                    r3_wide_runs = (
                        ("rust_wide_ex_key_gold", _shop_exchange_priority(analysis, 1.2, 1.3, 5.0, gold_mult=2.0), base_kg_w, False, 1, 0.35, 0.55),
                        ("rust_wide_ex_bal_d1", _shop_exchange_priority(analysis, 1.6, 1.4, 0.33), min(base_kg_w + 120, 700), True, 1, 0.35, 0.45),
                    )
            else:
                base_bal_w = min(max(width * 2, 480), 600) if len(tower.events) >= 500 else 800
                if len(analysis.shops) > 1:
                    if len(tower.events) < 500:
                        r3_wide_runs = (
                            ("rust_wide_ex_bal_d1_nohp", _shop_exchange_priority(analysis, 1.6, 1.4, 0.33), base_bal_w, False, 1, 0.35, 0.30),
                            ("rust_wide_ex_mb_d2", _shop_exchange_priority(analysis, 1.6, 1.4, 0.33, horizon_decay=True, marginal_brake=True), base_bal_w, True, 2, 0.35, 0.35),
                            ("rust_wide_ex_hd_d2", _shop_exchange_priority(analysis, 1.8, 1.2, 0.33, horizon_decay=True), base_bal_w, True, 2, 0.35, 0.35),
                        )
                    else:
                        r3_wide_runs = (
                            ("rust_wide_ex_bal_d1_nohp", _shop_exchange_priority(analysis, 1.6, 1.4, 0.33), base_bal_w, False, 1, 0.35, 0.88),
                            ("rust_wide_ex_bal_d2", _shop_exchange_priority(analysis, 1.6, 1.4, 0.33), min(base_bal_w, 600), True, 2, 0.35, 0.12),
                        )
                else:
                    r3_wide_runs = (
                        ("rust_wide_ex_bal", _shop_exchange_priority(analysis, 1.6, 1.4, 0.33), base_bal_w, False, 0, None, 0.50),
                        ("rust_wide_ex_bal_d1", _shop_exchange_priority(analysis, 1.6, 1.4, 0.33), min(base_bal_w + 100, 700) if len(tower.events) >= 500 else 1200, True, 1, 0.35, 0.50),
                    )
            r3_anchors = []
            hi_shop_milestones = _find_higher_tier_shop_milestones(analysis)
            ms_ran = False
            if hi_shop_milestones and (wide_end - perf_counter()) >= 2.5 and best is None:
                hi_si, hi_vis = hi_shop_milestones[0]
                ms_start = perf_counter()
                ms_dl = min(wide_end, ms_start + min(2.8, (wide_end - ms_start) * 0.42))
                ms_heur = _shop_exchange_priority(analysis, 2.0, 1.0, 0.33)
                ms_w = min(max(width, 140), 160)
                rdiag = new_diagnostics()
                ms_sol, ms_near, ms_exp = bucketed_beam_search(
                    tower,
                    analysis,
                    ms_w,
                    all_doors,
                    ms_heur,
                    deadline=ms_dl,
                    enable_macros=True,
                    lazy_hp=True,
                    diagnostics=rdiag,
                    allow_hp_buys=False,
                    stop_on_first=True,
                    macro_cap_frac=0.35,
                    diversity_mode=2,
                    target_comp=hi_vis,
                )
                total_expanded += ms_exp
                prog_mask = analysis.work_mask | analysis.gem_mask
                log_run({
                    "run": f"rust_ms_shop{hi_si}",
                    "seconds": round(perf_counter() - ms_start, 2),
                    "width": ms_w,
                    "expanded": ms_exp,
                    "exit_hp": ms_sol.state.hp if ms_sol is not None else None,
                    "near_req": (ms_sol.state.done & prog_mask).bit_count() if ms_sol else ((ms_near.state.done & prog_mask).bit_count() if ms_near else 0),
                    "near_hp": ms_sol.state.hp if ms_sol else (ms_near.state.hp if ms_near else None),
                }, rdiag)
                if ms_sol is not None:
                    ms_ran = True
                    ms_cont_end = wide_end
                    ms_cont_runs = (
                        ("rust_ms_hd_atk_defer", _shop_exchange_priority(analysis, 2.6, 0.6, 0.33, horizon_decay=True), min(max(width * 2, 420), 450) if len(tower.events) >= 500 else 800, True, True, 2, 0.35, 0.52),
                        ("rust_ms_hd_concave_defer", _shop_exchange_priority(analysis, 2.0, 1.0, 0.33, horizon_decay=True, concave_beta=0.35, concave_ratio=1.8), min(max(width * 2, 420), 450) if len(tower.events) >= 500 else 800, True, True, 2, 0.35, 0.48),
                    )
                    mc_start = perf_counter()
                    mc_total = max(ms_cont_end - mc_start, 0.0)
                    mc_spent = 0.0
                    for mlabel, mheur, mw, m_hp, m_defer_hp, m_dm, m_mcap, mfrac in ms_cont_runs:
                        now = perf_counter()
                        if now >= ms_cont_end or best is not None:
                            break
                        mc_spent += mc_total * mfrac
                        mdl = min(ms_cont_end, mc_start + mc_spent)
                        rdiag = new_diagnostics()
                        sol, near, expanded = bucketed_beam_search(
                            tower,
                            analysis,
                            mw,
                            all_doors,
                            mheur,
                            start_node=ms_sol,
                            deadline=mdl,
                            enable_macros=True,
                            lazy_hp=True,
                            diagnostics=rdiag,
                            allow_hp_buys=m_hp,
                            defer_hp_buys=m_defer_hp,
                            macro_cap_frac=m_mcap,
                            diversity_mode=m_dm,
                        )
                        total_expanded += expanded
                        if sol is not None and (best is None or sol.state.hp > best.state.hp):
                            best = sol
                            best_heur = mheur
                        best_near, best_near_key, best_near_heur = _update_near(
                            tower, analysis, near, best_near, best_near_key, mheur, best_near_heur, req_complete_nears
                        )
                        if near is not None and near not in r3_anchors:
                            r3_anchors.append(near)
                        log_run({
                            "run": mlabel,
                            "seconds": round(perf_counter() - now, 2),
                            "width": mw,
                            "expanded": expanded,
                            "exit_hp": sol.state.hp if sol is not None else None,
                            "near_req": (near.state.done & prog_mask).bit_count() if near else 0,
                            "near_hp": near.state.hp if near else None,
                        }, rdiag)
                        if best is not None:
                            break
            w_start = perf_counter()
            w_total = max(wide_end - w_start, 0.0)
            w_spent = 0.0
            for rlabel, rheur, rw, r_hp_buy, r_dmode, r_mcap, rfrac in (() if ms_ran else r3_wide_runs):
                now = perf_counter()
                if now >= wide_end or best is not None:
                    break
                w_spent += w_total * rfrac
                rdeadline = min(wide_end, w_start + w_spent)
                rdiag = new_diagnostics()
                r3_macros = True if (len(analysis.shops) > 1 or rlabel == "rust_wide_smooth_ks_d2") else enable_macros
                sol, near, expanded = bucketed_beam_search(
                    tower,
                    analysis,
                    rw,
                    all_doors,
                    rheur,
                    deadline=rdeadline,
                    enable_macros=r3_macros,
                    lazy_hp=True,
                    diagnostics=rdiag,
                    allow_hp_buys=r_hp_buy,
                    macro_cap_frac=r_mcap,
                    diversity_mode=r_dmode,
                )
                total_expanded += expanded
                if sol is not None and (best is None or sol.state.hp > best.state.hp):
                    best = sol
                    best_heur = rheur
                best_near, best_near_key, best_near_heur = _update_near(
                    tower, analysis, near, best_near, best_near_key, rheur, best_near_heur, req_complete_nears
                )
                if near is not None and near not in r3_anchors:
                    r3_anchors.append(near)
                prog_mask = analysis.work_mask | analysis.gem_mask
                log_run({
                    "run": rlabel,
                    "seconds": round(perf_counter() - now, 2),
                    "width": rw,
                    "expanded": expanded,
                    "exit_hp": sol.state.hp if sol is not None else None,
                    "near_req": (near.state.done & prog_mask).bit_count() if near else 0,
                    "near_hp": near.state.hp if near else None,
                }, rdiag)
                if best is not None:
                    break

            if best is None and perf_counter() < fallback_end:
                prog_mask_r3 = analysis.work_mask | analysis.gem_mask
                cp_anchors = list(_select_r3_anchors(r3_anchors, best_near, prog_mask_r3, limit=2))
                cp_hd = bool(hi_shop_milestones)
                cp_heur = _shop_exchange_priority(analysis, 1.8, 1.2, 0.5, horizon_decay=cp_hd)
                cp_def_heur = _shop_exchange_priority(analysis, 1.1, 2.0, 0.5, horizon_decay=cp_hd)
                cp_bal_heur = _shop_exchange_priority(analysis, 1.45, 1.45, 1.0, horizon_decay=cp_hd)
                cp_cash_heur = _shop_exchange_priority(analysis, 1.25, 1.0, 0.5, gold_mult=1.35, horizon_decay=cp_hd)
                cp_cash_nohp_heur = _shop_exchange_priority(analysis, 1.15, 0.9, 0.5, gold_mult=1.45, horizon_decay=cp_hd)
                cp_dmode = 2 if len(analysis.shops) > 1 else 1
                cp_w = min(max(width * 2, 700), 750) if len(tower.events) >= 500 else min(max(width * 5, 1500), 1500)
                rescue_specs = [
                    (0.78, cp_cash_heur, True, 0.0, 0.35, cp_dmode, "78_cash"),
                    (0.85, cp_cash_nohp_heur, False, 0.0, 0.35, cp_dmode, "85_cash_nohp"),
                    (0.90, cp_def_heur, True, 300.0, 0.25, 1, "90_def"),
                    (0.85, cp_heur, True, 300.0, 0.25, 1, "85"),
                    (0.80, cp_def_heur, True, 300.0, 0.25, 1, "80_def"),
                    (0.75, cp_bal_heur, True, 0.0, 0.35, cp_dmode, "75_bal_hp"),
                    (0.75, cp_bal_heur, False, 300.0, 0.25, 1, "75_nohp"),
                    (0.62, cp_bal_heur, True, 0.0, 0.35, cp_dmode, "62_roll_hp"),
                ]
                if len(analysis.shops) > 1 and cp_hd:
                    cp_hd_atk_heur = _shop_exchange_priority(
                        analysis, 2.4, 0.7, 0.33, horizon_decay=True
                    )
                    rescue_specs.insert(0, (0.85, cp_hd_atk_heur, True, 0.0, 0.35, cp_dmode, "85_hd_defer"))
                if len(analysis.shops) > 1 and not cp_hd and len(tower.events) < 500:
                    cp_mb_heur = _shop_exchange_priority(
                        analysis, 1.6, 1.4, 0.5, horizon_decay=True, marginal_brake=True
                    )
                    cp_hd_heur = _shop_exchange_priority(
                        analysis, 1.8, 1.2, 0.5, horizon_decay=True
                    )
                    rescue_specs.insert(0, (0.75, cp_hd_heur, True, 300.0, 0.35, cp_dmode, "75_hd"))
                    rescue_specs.insert(0, (0.72, cp_mb_heur, True, 0.0, 0.35, cp_dmode, "72_mb"))
                if getattr(analysis, "unbuyable_scarce_keys", ()):
                    cp_smooth_atk = _smooth_stat_priority(analysis, 1.8, 1.2, 0.6)
                    cp_smooth_atk2 = _smooth_stat_priority(analysis, 2.0, 1.0, 0.6)
                    rescue_specs = [
                        (0.70, cp_smooth_atk, True, 0.0, None, 2, "70_smooth_atk"),
                        (0.65, cp_smooth_atk2, True, 0.0, None, 2, "65_smooth_atk"),
                    ] + rescue_specs
                if _has_expensive_key_shop(analysis):
                    cp_key_reserve_heur = _shop_exchange_priority(
                        analysis, 1.35, 1.35, key_cost_scale=1.5, gold_mult=1.65
                    )
                    rescue_specs.insert(2, (0.80, cp_key_reserve_heur, False, 300.0, 0.25, 1, "80_key_reserve"))
                init_anchor_cnt = len(cp_anchors)
                a_idx = 0
                while a_idx < len(cp_anchors):
                    anchor = cp_anchors[a_idx]
                    is_rolling_anchor = a_idx >= init_anchor_cnt
                    a_idx += 1
                    if best is not None or perf_counter() >= fallback_end:
                        break
                    chain = _chain_nodes(anchor)
                    if len(chain) < 20:
                        continue
                    anchor_prog = (anchor.state.done & prog_mask_r3).bit_count()
                    rem_init_anchors = max(1, init_anchor_cnt - (a_idx - 1))
                    anchor_now = perf_counter()
                    anchor_end = (
                        min(fallback_end, anchor_now + max(0.8, (fallback_end - anchor_now) / rem_init_anchors))
                        if not is_rolling_anchor and rem_init_anchors > 1 and len(tower.events) < 500
                        else fallback_end
                    )
                    max_tail_hp = max((n.state.hp for n in chain[len(chain) // 2:]), default=anchor.state.hp)
                    hp_floor = min(350, max(160, int(max_tail_hp * 0.25)))
                    for frac, r_cp_heur, r_cp_hp, r_gbonus, r_mcap, r_dm, r_suffix in rescue_specs:
                        now = perf_counter()
                        if now >= anchor_end or best is not None:
                            break
                        cp_idx = max(1, min(len(chain) - 2, int(len(chain) * frac)))
                        if is_rolling_anchor and r_gbonus == 0.0:
                            while cp_idx > len(chain) // 3 and chain[cp_idx].state.hp < hp_floor:
                                cp_idx -= 1
                        rem_fb = anchor_end - now
                        is_smooth_rescue = r_suffix.endswith("_smooth_atk")
                        slice_cap = 2.6 if is_smooth_rescue else (1.8 if r_suffix in ("78_cash", "85_cash_nohp") else 1.5)
                        cp_dl = min(anchor_end, now + min(slice_cap, max(0.3, rem_fb * (0.68 if is_smooth_rescue else 0.55))))
                        rdiag = new_diagnostics()
                        cp_macros = True if (is_smooth_rescue or r_suffix == "75_hd" or (r_gbonus == 0.0 and len(analysis.shops) > 1)) else enable_macros
                        run_cp_w = (
                            min(cp_w, 400)
                            if (is_smooth_rescue and len(tower.events) >= 500)
                            else (min(cp_w, 800) if r_suffix == "75_hd" else cp_w)
                        )
                        sol, near, expanded = bucketed_beam_search(
                            tower,
                            analysis,
                            run_cp_w,
                            all_doors,
                            r_cp_heur,
                            start_node=chain[cp_idx],
                            deadline=cp_dl,
                            enable_macros=cp_macros,
                            lazy_hp=True,
                            diagnostics=rdiag,
                            allow_hp_buys=r_cp_hp,
                            defer_hp_buys=(r_suffix == "85_hd_defer"),
                            goal_progress_bonus=r_gbonus,
                            macro_cap_frac=r_mcap,
                            diversity_mode=r_dm,
                        )
                        total_expanded += expanded
                        if sol is not None and (best is None or sol.state.hp > best.state.hp):
                            best = sol
                            best_heur = r_cp_heur
                        best_near, best_near_key, best_near_heur = _update_near(
                            tower, analysis, near, best_near, best_near_key, r_cp_heur, best_near_heur, req_complete_nears
                        )
                        near_prog = (near.state.done & prog_mask_r3).bit_count() if near else 0
                        if (
                            best is None
                            and near is not None
                            and len(cp_anchors) < 4
                            and near_prog >= anchor_prog + 18
                            and near.state.hp >= 220
                            and all(near.state.done != a.state.done for a in cp_anchors)
                        ):
                            cp_anchors.append(near)
                        prog_mask = analysis.work_mask | analysis.gem_mask
                        log_run({
                            "run": f"rust_prefix_rescue_{r_suffix}",
                            "seconds": round(perf_counter() - now, 2),
                            "width": run_cp_w,
                            "expanded": expanded,
                            "exit_hp": sol.state.hp if sol is not None else None,
                            "near_req": near_prog,
                            "near_hp": near.state.hp if near else None,
                        }, rdiag)
                        if best is not None:
                            break
        elif key_scarce and getattr(analysis, "_perm_src_count", 0) >= 2:
            now = perf_counter()
            rheur = _smooth_stat_priority(analysis, atk_mult=1.0, def_mult=1.0, key_weight=2.5)
            rw = 1500
            rdiag = new_diagnostics()
            sol, near, expanded = bucketed_beam_search(
                tower,
                analysis,
                rw,
                all_doors,
                rheur,
                deadline=fallback_end,
                enable_macros=True,
                lazy_hp=True,
                diagnostics=rdiag,
                macro_cap_frac=0.20,
                diversity_mode=1,
            )
            total_expanded += expanded
            if sol is not None:
                best = sol
                best_heur = rheur
            best_near, best_near_key, best_near_heur = _update_near(
                tower, analysis, near, best_near, best_near_key, rheur, best_near_heur, req_complete_nears
            )
            prog_mask = analysis.work_mask | analysis.gem_mask
            log_run({
                "run": "rust_wide_perm_key_d1",
                "seconds": round(perf_counter() - now, 2),
                "width": rw,
                "expanded": expanded,
                "exit_hp": sol.state.hp if sol is not None else None,
                "near_req": (near.state.done & prog_mask).bit_count() if near else 0,
                "near_hp": near.state.hp if near else None,
            }, rdiag)
        elif not analysis.has_shops:
            ns_start = perf_counter()
            ns_total = max(fallback_end - ns_start, 0.0)
            if getattr(analysis, "uses_s2_spatial", False):
                ns_w = min(max(width, 160), 200)
                ns_runs = (
                    ("nonshop_s2_smooth_bal_d2", _smooth_stat_priority(analysis, 1.2, 1.2, 0.5 if key_scarce else 0.0), ns_w, True, 2, 0.55),
                    ("nonshop_s2_smooth_atk_d2", _smooth_stat_priority(analysis, 1.5, 1.0, 0.35 if key_scarce else 0.0), ns_w, False, 2, 0.45),
                )
            else:
                ns_w = min(max(width * 10, 4000), 4000) if len(tower.events) < 250 else min(max(width * 5, 1500), 2000)
                ns_kw = 0.5 if key_scarce else 0.0
                ns_runs = (
                    ("rust_wide_nonshop_def_d2", _smooth_stat_priority(analysis, 1.0, 1.5, ns_kw), ns_w, True, 2, 0.35),
                    ("rust_wide_nonshop_atk_d2", _smooth_stat_priority(analysis, 1.5, 1.0, ns_kw), ns_w, True, 2, 0.35),
                    ("rust_wide_nonshop_nolazy_d2", _smooth_stat_priority(analysis, 1.2, 1.2, ns_kw), min(ns_w, 2000), False, 2, 0.30),
                )
            ns_spent = 0.0
            for rlabel, rheur, rw, r_lazy, r_dmode, rfrac in ns_runs:
                now = perf_counter()
                if now >= fallback_end or best is not None:
                    break
                ns_spent += ns_total * rfrac
                rdeadline = min(fallback_end, ns_start + ns_spent)
                rdiag = new_diagnostics()
                sol, near, expanded = bucketed_beam_search(
                    tower,
                    analysis,
                    rw,
                    all_doors,
                    rheur,
                    deadline=rdeadline,
                    enable_macros=enable_macros,
                    lazy_hp=r_lazy,
                    diagnostics=rdiag,
                    diversity_mode=r_dmode,
                )
                total_expanded += expanded
                if sol is not None and (best is None or sol.state.hp > best.state.hp):
                    best = sol
                    best_heur = rheur
                best_near, best_near_key, best_near_heur = _update_near(
                    tower, analysis, near, best_near, best_near_key, rheur, best_near_heur, req_complete_nears
                )
                prog_mask = analysis.work_mask | analysis.gem_mask
                log_run({
                    "run": rlabel,
                    "seconds": round(perf_counter() - now, 2),
                    "width": rw,
                    "expanded": expanded,
                    "exit_hp": sol.state.hp if sol is not None else None,
                    "near_req": (near.state.done & prog_mask).bit_count() if near else 0,
                    "near_hp": near.state.hp if near else None,
                }, rdiag)
                if best is not None:
                    break

    # Stage 2: Cross-door destroy & repair (up to 65% on S2 / 80% on S0-S1; disabled for shop towers)
    s2_sp_post = bool(getattr(analysis, "uses_s2_spatial", False))
    stage2_frac = 0.65 if s2_sp_post else 0.80
    stage2_end = min(deadline, start_time + seconds * stage2_frac)
    if not analysis.has_shops and best is not None and perf_counter() < stage2_end:
        t_rep = perf_counter()
        before_hp = best.state.hp
        repair_heur = (
            best_heur
            if best_heur is not None
            else DynamicHeuristic(analysis, gamma=1.4, key_scale=2.5, dyn_sort=True)
        )
        run_diagnostics = new_diagnostics()
        rep_w = min(width, 64) if s2_sp_post else min(width, 400)
        best, rep_exp, rep_logs = cross_door_repair(
            tower,
            analysis,
            best,
            repair_heur,
            stage2_end,
            width=rep_w,
            enable_macros=enable_macros,
            diagnostics=run_diagnostics,
        )
        total_expanded += rep_exp
        log_run({
            "run": "cross_door_repair",
            "seconds": round(perf_counter() - t_rep, 2),
            "expanded": rep_exp,
            "before_hp": before_hp,
            "after_hp": best.state.hp,
            "improvements": rep_logs,
        }, run_diagnostics)

    # Stage 3: Sliding-window LNS polishing (remaining budget)
    if analysis.has_shops and score_mode == "hp" and best is not None and deadline - perf_counter() >= 0.25:
        from .lns_polish import shop_sequence_polish

        lns_start = perf_counter()
        before_hp = best.state.hp
        lns_heur = (
            best_heur
            if best_heur is not None
            else _shop_exchange_priority(analysis, 1.5, 1.4, 0.5)
        )
        seq_dl = min(deadline, lns_start + min(1.5, (deadline - lns_start) * 0.45))
        best = shop_sequence_polish(tower, analysis, best, seq_dl)
        if deadline - perf_counter() >= 0.25:
            lns_dl = min(deadline, perf_counter() + min(2.0, (deadline - perf_counter()) * 0.65))
            best = _shop_lns_polish(
                tower,
                analysis,
                best,
                lns_heur,
                lns_dl,
                width=min(max(width // 4, 48), 80),
                preserve_terminal_resources=False,
            )
        if deadline - perf_counter() >= 0.15:
            seq2_dl = min(deadline, perf_counter() + 1.2)
            best = shop_sequence_polish(tower, analysis, best, seq2_dl)
        log_run({
            "run": "shop_lns_exit",
            "seconds": round(perf_counter() - lns_start, 2),
            "before_hp": before_hp,
            "after_hp": best.state.hp,
        }, new_diagnostics())
    elif analysis.has_shops and score_mode == "hp" and best is None and best_near is not None and deadline - perf_counter() >= 0.25:
        rem_res = deadline - perf_counter()
        tail_dl = min(deadline, perf_counter() + rem_res * 0.50) if rem_res >= 1.5 else deadline
        rescue_start = perf_counter()
        rescue_diag = new_diagnostics()
        sol, near, expanded = _shop_tail_window_rescue(
            tower,
            analysis,
            best_near,
            all_doors,
            tail_dl,
            width=min(max(width, 160), 320),
            enable_macros=enable_macros,
            diagnostics=rescue_diag,
        )
        total_expanded += expanded
        if sol is not None:
            best = sol
            best_heur = best_near_heur or _shop_exchange_priority(analysis, 1.5, 1.4, 0.5)
        best_near, best_near_key, best_near_heur = _update_near(
            tower, analysis, near, best_near, best_near_key, best_near_heur, best_near_heur, req_complete_nears
        )
        prog_mask = tower.required if analysis.is_full_clear else (analysis.work_mask | analysis.gem_mask)
        log_run({
            "run": "shop_tail_rescue",
            "seconds": round(perf_counter() - rescue_start, 2),
            "expanded": expanded,
            "exit_hp": sol.state.hp if sol is not None else None,
            "near_req": (near.state.done & prog_mask).bit_count() if near else 0,
            "near_hp": near.state.hp if near else None,
        }, rescue_diag)
        if best is None and best_near is not None and deadline - perf_counter() >= 0.45:
            from .macro_skeleton import macro_skeleton_rescue

            ms_diag = new_diagnostics()
            ms_sol, ms_near, ms_exp, ms_logs = macro_skeleton_rescue(
                tower,
                analysis,
                all_doors,
                best_near,
                deadline,
                width=min(max(width, 220), 320),
                enable_macros=enable_macros,
                diagnostics=ms_diag,
            )
            total_expanded += ms_exp
            if ms_sol is not None:
                best = ms_sol
                best_heur = best_near_heur or _shop_exchange_priority(analysis, 1.5, 1.4, 0.5)
            best_near, best_near_key, best_near_heur = _update_near(
                tower, analysis, ms_near, best_near, best_near_key, best_near_heur, best_near_heur, req_complete_nears
            )
            for mlog in ms_logs:
                log_run(mlog, ms_diag)
    elif not analysis.has_shops and best is not None and perf_counter() < deadline:
        from .lns_polish import cross_milestone_polish, scarce_tool_polish

        lns_start = perf_counter()
        before_hp = best.state.hp
        run_diagnostics = new_diagnostics()
        polish_heur = (
            best_heur
            if best_heur is not None
            else DynamicHeuristic(analysis, gamma=1.4, key_scale=1.5, dyn_sort=True)
        )
        # 3a: Scarce tool (battle_choice / bomb) fast polish first
        if deadline - perf_counter() >= 0.25:
            st_dl = min(deadline, perf_counter() + min(1.0, (deadline - perf_counter()) * 0.25))
            best = scarce_tool_polish(tower, analysis, best, st_dl, priority_fn=polish_heur)
        # 3b: Windowed exact DP + full-width sliding-window LNS
        if perf_counter() < deadline:
            has_opt_doors = bool(analysis.door_mask & ~analysis.mandatory_doors)
            lns_frac = 0.75 if has_opt_doors else 1.0
            lns_dl = min(deadline, perf_counter() + max(0.35, (deadline - perf_counter()) * lns_frac))
            best = lns_optimize(
                tower, analysis, best, lns_dl, width=min(width, 500), enable_macros=enable_macros,
                diagnostics=run_diagnostics, priority_fn=polish_heur,
            )
        # 3c: Cross-milestone polish-before-accept LNS for optional-door towers
        if perf_counter() < deadline and (analysis.door_mask & ~analysis.mandatory_doors):
            best = cross_milestone_polish(
                tower, analysis, best, polish_heur, deadline,
                width=min(width, 400), enable_macros=enable_macros, diagnostics=run_diagnostics,
            )
        # 3d: Final fast scarce-tool sweep if time remains
        if deadline - perf_counter() >= 0.15:
            best = scarce_tool_polish(tower, analysis, best, deadline, priority_fn=polish_heur)
        log_run({
            "run": "lns_exit",
            "seconds": round(perf_counter() - lns_start, 2),
            "before_hp": before_hp,
            "after_hp": best.state.hp,
        }, run_diagnostics)
    elif not analysis.has_shops and best is None and req_complete_nears and perf_counter() < deadline:
        best_req_near = max(req_complete_nears, key=lambda n: n.state.hp)
        lns_start = perf_counter()
        before_hp = best_req_near.state.hp
        run_diagnostics = new_diagnostics()
        improved_near = lns_optimize(
            tower, analysis, best_req_near, deadline, width=min(width, 500), enable_macros=enable_macros,
            diagnostics=run_diagnostics,
        )
        best_near = improved_near
        exit_try = finish_to_exit(tower, analysis, improved_near, all_doors, diagnostics=run_diagnostics)
        if exit_try is not None:
            best = exit_try
            if perf_counter() < deadline:
                best = lns_optimize(
                    tower, analysis, best, deadline, width=min(width, 400), enable_macros=enable_macros,
                    diagnostics=run_diagnostics,
                )
        log_run({
            "run": "lns_near",
            "seconds": round(perf_counter() - lns_start, 2),
            "before_hp": before_hp,
            "after_near_hp": improved_near.state.hp,
            "exit_hp": best.state.hp if best is not None else None,
        }, run_diagnostics)
    elif (
        not analysis.has_shops
        and best is None
        and best_near is not None
        and getattr(analysis, "uses_s2_spatial", False)
        and analysis.scale_mask
        and deadline - perf_counter() >= 0.4
    ):
        if analysis.scale_mask.bit_count() >= 2 and deadline - perf_counter() >= 0.9:
            from .macro_skeleton import macro_skeleton_rescue

            ms_diag = new_diagnostics()
            ms_dl = min(deadline, perf_counter() + (deadline - perf_counter()) * 0.55)
            ms_sol, ms_near, ms_exp, ms_logs = macro_skeleton_rescue(
                tower,
                analysis,
                all_doors,
                best_near,
                ms_dl,
                width=width,
                enable_macros=enable_macros,
                diagnostics=ms_diag,
            )
            total_expanded += ms_exp
            if ms_sol is not None:
                best = ms_sol
            best_near, best_near_key, best_near_heur = _update_near(
                tower, analysis, ms_near, best_near, best_near_key, best_near_heur, best_near_heur, req_complete_nears
            )
            for mlog in ms_logs:
                log_run(mlog, ms_diag)
        if best is None and deadline - perf_counter() >= 0.35:
            lns_start = perf_counter()
            before_hp = best_near.state.hp
            run_diagnostics = new_diagnostics()
            from .s2_accel import s2_prescale_defer_polish
            best_near = s2_prescale_defer_polish(tower, analysis, best_near)
            improved_near = lns_optimize(
                tower,
                analysis,
                best_near,
                deadline,
                width=min(width, 16),
                enable_macros=enable_macros,
                diagnostics=run_diagnostics,
                priority_fn=best_near_heur,
            )
            improved_flag = improved_near is not best_near
            best_near = improved_near
            if improved_flag and deadline - perf_counter() >= 0.15:
                exit_try, _, _ = bucketed_beam_search(
                    tower,
                    analysis,
                    min(width, 16),
                    all_doors,
                    _hp_only_priority,
                    start_node=improved_near,
                    deadline=deadline,
                    enable_macros=False,
                    diagnostics=run_diagnostics,
                )
                if exit_try is not None:
                    best = exit_try
            log_run({
                "run": "lns_s2_scale_near",
                "seconds": round(perf_counter() - lns_start, 2),
                "before_hp": before_hp,
                "after_near_hp": improved_near.state.hp,
                "exit_hp": best.state.hp if best is not None else None,
            }, run_diagnostics)
    elif (
        not analysis.has_shops
        and best is None
        and best_near is not None
        and deadline - perf_counter() >= 0.45
    ):
        from .macro_skeleton import macro_skeleton_rescue

        ms_diag = new_diagnostics()
        ms_sol, ms_near, ms_exp, ms_logs = macro_skeleton_rescue(
            tower,
            analysis,
            all_doors,
            best_near,
            deadline,
            width=width,
            enable_macros=enable_macros,
            diagnostics=ms_diag,
        )
        total_expanded += ms_exp
        if ms_sol is not None:
            best = ms_sol
        best_near, best_near_key, best_near_heur = _update_near(
            tower, analysis, ms_near, best_near, best_near_key, best_near_heur, best_near_heur, req_complete_nears
        )
        for mlog in ms_logs:
            log_run(mlog, ms_diag)

    elapsed = perf_counter() - start_time
    prog_mask = tower.required if analysis.is_full_clear else (analysis.work_mask | analysis.gem_mask)
    best_near_req = (best_near.state.done & prog_mask).bit_count() if best_near else 0
    meta = {
        "elapsed_seconds": round(elapsed, 2),
        "expanded": total_expanded,
        "runs": run_logs,
        "score_mode": score_mode,
        "best_hp": best.state.hp if best is not None else None,
        "best_ad": (best.state.attack + best.state.defense) if best is not None else None,
        "best_near_req": best_near_req,
        "best_near_hp": best_near.state.hp if best_near is not None else None,
        "best_near_state": asdict(best_near.state) if best_near is not None else None,
    }
    if collect_diagnostics:
        diagnostics = asdict(new_diagnostics())
        for run in run_logs:
            counters = asdict(run["diagnostics"])
            for key, count in counters.items():
                if key == "max_bucket_progress":
                    diagnostics[key] = max(diagnostics[key], count)
                elif isinstance(count, list):
                    if len(count) > len(diagnostics[key]):
                        diagnostics[key].extend([0] * (len(count) - len(diagnostics[key])))
                    for i, value in enumerate(count):
                        diagnostics[key][i] += value
                else:
                    diagnostics[key] += count
            if "near_req" in run:
                counters["stop_reason"] = (
                    "solved" if run["exit_hp"] is not None else
                    "timeout" if counters["deadline_hit"] else "frontier_exhausted"
                )
            run["diagnostics"] = counters
        diagnostics["stop_reason"] = (
            "solved" if best is not None else
            "timeout" if portfolio_budget_exhausted or diagnostics["deadline_hit"] or elapsed >= seconds
            else "frontier_exhausted"
        )
        diagnostics["total_progress"] = analysis.total_work
        diagnostics["shop_expansions_by_currency"] = {
            currency: diagnostics.pop(f"shop_{currency}_expansions") for currency in ("gold", "xp", "lp")
        }
        meta["diagnostics"] = diagnostics
    return best, meta


def _load_monster_display_names():
    """Load RMXP Enemy display names indexed by event name ('怪物NNN' -> '见习法师')."""
    enemy_path = DATA / "Enemy.rxdata"
    if not enemy_path.exists():
        return {}
    try:
        enemies = load(enemy_path)
    except OSError:
        return {}
    names = {}
    for eid in range(1, len(enemies)):
        enemy = enemies[eid]
        if enemy is not None and hasattr(enemy, "name"):
            display = string(enemy.name)
            names[f"怪物{eid:03d}"] = display
            names[f"怪物{eid}"] = display
    return names


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tower", choices=("tip", "necropolis"), required=True)
    parser.add_argument("--difficulty", choices=("hard", "normal", "easy"), default="hard")
    parser.add_argument("--entry", type=Path, default=REPLAY_DIR / "LIGHTQ_HARD_ROUTE.json")
    parser.add_argument("--seconds", type=float, default=90.0)
    parser.add_argument("--width", type=int, default=600)
    parser.add_argument("--macros", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()

    if args.tower == "tip":
        tower = PackedTower(difficulty=args.difficulty)
    else:
        if args.difficulty != "hard":
            parser.error("necropolis entry requires hard mode")
        tower = Necropolis(load_entry(args.entry))

    best, meta = solve_tower(
        tower, seconds=args.seconds, width=args.width, enable_macros=args.macros
    )
    print(json.dumps(meta, ensure_ascii=False, indent=2))
    if best is None:
        raise SystemExit("No full-clear route found within budget")

    if hasattr(tower, "unpack_route"):
        records = tower.unpack_route(best)
        final, counts, minimum = tower.verify_records(records)
    else:
        records = unpack_route(tower, best)
        final, counts, minimum = verify_records(tower, records)
    monster_names = _load_monster_display_names()
    dmg_by_name = {}
    cnt_by_name = {}
    for rec in records:
        if rec["类别"] == "monster":
            label = monster_names.get(rec["事件"], rec["事件"])
            if rec["事件"] in monster_names:
                rec["怪物名"] = label
            dmg_by_name[label] = dmg_by_name.get(label, 0) - rec["HP变化"]
            cnt_by_name[label] = cnt_by_name.get(label, 0) + 1

    mode = {"hard": "困难", "normal": "普通", "easy": "简单"}[args.difficulty]
    doc = {
        "塔": args.tower,
        "难度": mode,
        "出塔HP": final.hp,
        "最低HP": minimum,
        "统计": counts,
        "元信息": meta,
        "回放": records,
    }
    if args.output:
        args.output.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"VERIFIED: exit_hp={final.hp}, min_hp={minimum}, counts={counts}, state={final}")
    if dmg_by_name:
        summary = ", ".join(
            f"{name}x{cnt_by_name[name]}={dmg}HP"
            for name, dmg in sorted(dmg_by_name.items(), key=lambda kv: (-kv[1], kv[0]))
            if dmg > 0
        )
        if summary:
            print(f"怪物战损统计: {summary}")


def try_zero_buy_equipment_fastpath(
    t, an, st, *, esc_cids, deadline: float, stage_beam_acc, make_prio_fn,
):
    """100% generic zero-shop equipment-milestone fast path for initial escalating-shop stages."""
    base_mask = int(st.allowed_event_mask or 0)
    s0 = t.initial
    if not base_mask or st.target_comp is None or s0.at not in an._parts or deadline - perf_counter() < 1.0:
        return [], 0
    w_ei = sh_ei = None
    w_atk = sh_def = 0
    for ei, ev in enumerate(t.events):
        if ((base_mask >> ei) & 1) and ev.kind == "stat" and isinstance(ev.value, tuple) and len(ev.value) >= 2:
            sid, sval = int(ev.value[0]), int(ev.value[1])
            if sid == 2 and sval > w_atk and sval >= 6: w_ei, w_atk = ei, sval
            if sid == 3 and sval > sh_def and sval >= 6: sh_ei, sh_def = ei, sval
    if w_ei is None or sh_ei is None:
        return [], 0
    n_c = len(an._edges)
    start_c = an._parts[s0.at]
    ev_at_c = {an._parts[ev.at]: ei for ei, ev in enumerate(t.events) if ev.at in an._parts}
    def _hp_val(ev) -> int:
        if ev.kind == "hp": return int(ev.value) if isinstance(ev.value, (int, float)) else int(ev.value[1])
        if ev.kind == "stat" and isinstance(ev.value, tuple) and len(ev.value) >= 2 and int(ev.value[0]) == 1:
            return int(ev.value[1])
        return 0
    def _comp_mask(ei: int) -> int:
        m = 1 << an._parts[t.events[ei].at]
        for cb, _ in an.adj_origins[ei]: m |= int(cb)
        return m
    def _peel_yd(rm_in: int, keep_cs: set[int], hp_thresh: int | None):
        cc, yd, yk_c, hp_c = [0] * n_c, {}, set(), {}
        for ei, ev in enumerate(t.events):
            c = an._parts.get(ev.at)
            if c is None: continue
            if not ((rm_in >> ei) & 1): cc[c] = -1
            elif ev.kind == "door" and ev.value == 0: cc[c] = 1; yd[ei] = c
            else:
                if ev.kind == "key" and ev.value == 0: yk_c.add(c)
                hv = _hp_val(ev)
                if hv > 0: hp_c[c] = hp_c.get(c, 0) + hv
        adj = [[] for _ in range(n_c)]
        for u in range(n_c):
            if cc[u] < 0: continue
            m = int(an._edges[u])
            while m:
                lsb = m & -m; v = lsb.bit_length() - 1; m ^= lsb
                if v < n_c and cc[v] >= 0: adj[u].append(v)
        for ei, ev in enumerate(t.events):
            if ((rm_in >> ei) & 1) and ev.kind == "warp" and isinstance(ev.value, tuple) and len(ev.value) == 3:
                cu, cv = an._parts.get(ev.at), an._parts.get(ev.value)
                if cu is not None and cv is not None and cc[cu] >= 0 and cc[cv] >= 0:
                    adj[cu].append(cv); adj[cv].append(cu)
        zcc, zkeep = [-1] * n_c, []
        for c in range(n_c):
            if zcc[c] != -1 or cc[c] != 0: continue
            zid, q = len(zkeep), deque([c]); zcc[c] = zid
            yk_n, hp_s, sp = (1 if c in yk_c else 0), hp_c.get(c, 0), (c in keep_cs)
            while q:
                u = q.popleft()
                for v in adj[u]:
                    if zcc[v] == -1 and cc[v] == 0:
                        zcc[v] = zid
                        if v in yk_c: yk_n += 1
                        hp_s += hp_c.get(v, 0)
                        if v in keep_cs: sp = True
                        q.append(v)
            zkeep.append(sp or yk_n >= 2 or (hp_thresh is not None and hp_s >= hp_thresh))
        nz, dl = len(zkeep), list(yd.items())
        dn = {ei: nz + i for i, (ei, _) in enumerate(dl)}
        dc_n = {dc: nz + i for i, (_, dc) in enumerate(dl)}
        nn = nz + len(dl); ga = [set() for _ in range(nn)]; kn = list(zkeep) + [False] * len(dl)
        for ei, dc in dl:
            u = dn[ei]
            for v in adj[dc]:
                if cc[v] == 0: zn = zcc[v]; ga[u].add(zn); ga[zn].add(u)
                elif v in dc_n and dc_n[v] != u: ga[u].add(dc_n[v]); ga[dc_n[v]].add(u)
        rem, deg = [False] * nn, [len(ga[i]) for i in range(nn)]
        q = deque([i for i in range(nn) if not kn[i] and deg[i] <= 1])
        while q:
            u = q.popleft()
            if rem[u]: continue
            rem[u] = True
            for v in ga[u]:
                if not rem[v]:
                    deg[v] -= 1
                    if not kn[v] and deg[v] <= 1: q.append(v)
        keep_d = frozenset(ei for ei, _ in dl if not rem[dn[ei]])
        rm_out = rm_in
        for ei in yd:
            if ei not in keep_d: rm_out &= ~(1 << ei)
        return rm_out, keep_d
    def _reach(rm_in: int, skip: set[int]) -> list[bool]:
        vis = [False] * n_c; q = deque([start_c]); vis[start_c] = True
        while q:
            u = q.popleft(); m = int(an._edges[u])
            while m:
                lsb = m & -m; v = lsb.bit_length() - 1; m ^= lsb
                if v < n_c and not vis[v]:
                    ei = ev_at_c.get(v)
                    if ei is not None and (not ((rm_in >> ei) & 1) or ei in skip): continue
                    vis[v] = True; q.append(v)
            ei = ev_at_c.get(u)
            if ei is not None and t.events[ei].kind == "warp" and isinstance(t.events[ei].value, tuple) and len(t.events[ei].value) == 3:
                cv = an._parts.get(t.events[ei].value)
                if cv is not None and not vis[cv]: vis[cv] = True; q.append(cv)
        return vis
    def _rush_mask(atk_c: int, def_c: int, atk_n: int, def_n: int, sav: int, ml: int, goals: list[int]):
        rm = base_mask
        for ei, ev in enumerate(t.events):
            if not ((rm >> ei) & 1): continue
            if ev.kind == "monster":
                lp = _tower_battle_loss(t, ev.value, atk_c, def_c, 0)
                lq = _tower_battle_loss(t, ev.value, atk_n, def_n, 0)
                if lp is None or lp >= ml or (lq is not None and (lp - lq) >= sav): rm &= ~(1 << ei)
            elif (ev.kind == "door" and ev.value != 0) or ev.kind == "shop": rm &= ~(1 << ei)
        return _peel_yd(rm, {start_c} | {an._parts[t.events[g].at] for g in goals if t.events[g].at in an._parts}, None)
    infl = {c: (2.0, 2.0) for c in range(len(s0.shop_counts))}
    eff_hp, eff_atk, eff_def = int(s0.hp), int(s0.attack), int(s0.defense)
    for ei, ev in enumerate(t.events):
        if ((base_mask >> ei) & 1) and ev.kind == "stat_reset" and isinstance(ev.value, tuple) and len(ev.value) >= 3:
            if ev.value[0] is not None: eff_hp = min(eff_hp, int(ev.value[0]))
            if ev.value[1] is not None: eff_atk = min(eff_atk, int(ev.value[1]))
            if ev.value[2] is not None: eff_def = min(eff_def, int(ev.value[2]))
    exp_tot = 0
    rm_1a, d_1a = _rush_mask(eff_atk, eff_def, eff_atk + w_atk, eff_def, 10 * w_atk, max(120, int(0.15 * int(s0.hp))), [w_ei])
    pf_1a = make_prio_fn(t, an, st.max_floor, atk_mult=0.0, def_mult=0.0, floor_w=40.0, gold_mult=0.0, abs_buy_cap=0, key_cost_scale=0.5, inflation_ratios=infl, inflation_penalty_w=1.0, crucial_mask=(1 << w_ei), crucial_w=2000.0)
    sols_1a: list[Node] = []
    sol_1a, _, e1a = bucketed_beam_search(t, an, width=16, allowed_doors=d_1a, priority_fn=pf_1a, deadline=min(deadline, perf_counter() + 1.2), allowed_event_mask=rm_1a, target_comp=_comp_mask(w_ei), stop_on_first=False, shop_bucketing=False, extra_solutions_out=sols_1a, defer_hp_mult_tools=True)
    exp_tot += e1a
    if sol_1a and sol_1a not in sols_1a: sols_1a.append(sol_1a)
    if not sols_1a: return [], exp_tot
    sols_1a.sort(key=lambda nd: -(nd.state.hp + sum(_hp_val(ev) for ei, ev in enumerate(t.events) if ((base_mask >> ei) & 1) and not ((nd.state.done >> ei) & 1))))
    s1a = sols_1a[0].state
    rm_1b, d_1b = _rush_mask(s1a.attack, s1a.defense, s1a.attack, s1a.defense + sh_def, 5 * sh_def, max(120, int(0.18 * s1a.hp)), [w_ei, sh_ei])
    b1b = _reach(rm_1b, set()); p1b_p: set[int] = set()
    for _, ei in sorted(((-l0, ei) for ei, ev in enumerate(t.events) if ((rm_1b >> ei) & 1) and ev.kind == "monster" and (l0 := _tower_battle_loss(t, ev.value, s1a.attack, s1a.defense, 0)) is not None and l0 > 0)):
        r_no = _reach(rm_1b, p1b_p | {ei})
        if not any(((rm_1b >> j) & 1) and j != ei and j not in p1b_p and (c := an._parts.get(e2.at)) is not None and b1b[c] and not r_no[c] for j, e2 in enumerate(t.events)):
            rm_1b &= ~(1 << ei); p1b_p.add(ei)
    rm_1b_t = rm_1b
    for ei, ev in enumerate(t.events):
        if ((rm_1b_t >> ei) & 1) and ev.kind == "monster" and ((l0 := _tower_battle_loss(t, ev.value, s1a.attack, s1a.defense, 0)) is None or l0 >= int(0.12 * s1a.hp)):
            rm_1b_t &= ~(1 << ei)
    pf_1b = make_prio_fn(t, an, st.max_floor, atk_mult=0.0, def_mult=0.0, floor_w=60.0, gold_mult=0.0, abs_buy_cap=0, key_cost_scale=1.5, inflation_ratios=infl, inflation_penalty_w=1.0, crucial_mask=(1 << w_ei) | (1 << sh_ei), crucial_w=2000.0)
    sols_1b: list[Node] = []
    sol_1b, _, e1b = bucketed_beam_search(t, an, width=28, allowed_doors=d_1b, priority_fn=pf_1b, deadline=min(deadline, perf_counter() + 0.30), allowed_event_mask=rm_1b_t, target_comp=_comp_mask(sh_ei), stop_on_first=False, start_nodes=sols_1a[:6], shop_bucketing=False, extra_solutions_out=sols_1b, defer_hp_mult_tools=True)
    exp_tot += e1b
    if not sols_1b and sol_1b is None:
        sol_1b, _, e1b2 = bucketed_beam_search(t, an, width=28, allowed_doors=d_1b, priority_fn=pf_1b, deadline=min(deadline, perf_counter() + 0.30), allowed_event_mask=rm_1b, target_comp=_comp_mask(sh_ei), stop_on_first=False, start_nodes=sols_1a[:6], shop_bucketing=False, extra_solutions_out=sols_1b, defer_hp_mult_tools=True)
        exp_tot += e1b2
    if sol_1b and sol_1b not in sols_1b: sols_1b.append(sol_1b)
    if not sols_1b: return [], exp_tot
    sols_1b.sort(key=lambda nd: -(nd.state.hp + sum(_hp_val(ev) for ei, ev in enumerate(t.events) if ((base_mask >> ei) & 1) and not ((nd.state.done >> ei) & 1))))
    s1b = sols_1b[0].state
    rm_p2 = base_mask; crucial_p2 = (1 << w_ei) | (1 << sh_ei)
    prot = int(getattr(t, "temp_lock_trigger_mask", 0) or 0) | int(getattr(t, "step_into_trigger_mask", 0) or 0) | int(getattr(t, "magic_immune_dep_mask", 0) or 0)
    for grp in getattr(t, "temp_lock_group_rules", ()):
        for y in (grp if isinstance(grp, (tuple, list)) else (grp,)):
            if isinstance(y, int) and y > 0:
                prot |= y
    for ei, ev in enumerate(t.events):
        if not ((rm_p2 >> ei) & 1): continue
        if ev.kind == "shop": rm_p2 &= ~(1 << ei)
        elif ev.kind == "key" and ev.value == 2: crucial_p2 |= (1 << ei)
        elif ev.kind == "stat" and isinstance(ev.value, tuple) and len(ev.value) >= 2 and int(ev.value[0]) in (2, 3) and ev.at[0] == st.max_floor: crucial_p2 |= (1 << ei)
        if ev.kind == "monster" and ev.at[0] == st.max_floor and ev.value[0] >= 90: prot |= (1 << ei)
    pruned: set[int] = set(); tc_mask = int(st.target_comp)
    def _prune_m(rm_cur: int) -> int:
        br = _reach(rm_cur, pruned)
        for neg_l0, ei in sorted(((-l0, ei) for ei, ev in enumerate(t.events) if ((rm_cur >> ei) & 1) and not ((prot >> ei) & 1) and ei not in pruned and ev.kind == "monster" and (l0 := _tower_battle_loss(t, ev.value, s1b.attack, s1b.defense, 0)) is not None and l0 > 0)):
            r_no = _reach(rm_cur, pruned | {ei}); val, lhp = False, 0
            for j, e2 in enumerate(t.events):
                if not ((rm_cur >> j) & 1) or j == ei or j in pruned or (c := an._parts.get(e2.at)) is None or not br[c] or r_no[c]: continue
                if ((tc_mask >> c) & 1) or ((prot >> j) & 1) or e2.kind in ("key", "trade", "warp") or (e2.kind == "stat" and isinstance(e2.value, tuple) and len(e2.value) >= 2 and int(e2.value[0]) in (2, 3)):
                    val = True; break
                lhp += _hp_val(e2)
            if not val and lhp <= -neg_l0: rm_cur &= ~(1 << ei); pruned.add(ei)
        return rm_cur
    rm_p2 = _prune_m(rm_p2)
    keep_c2 = {start_c}; tc_m = tc_mask
    while tc_m: lsb = tc_m & -tc_m; keep_c2.add(lsb.bit_length() - 1); tc_m ^= lsb
    for ei, ev in enumerate(t.events):
        if not ((rm_p2 >> ei) & 1): continue
        if (c := an._parts.get(ev.at)) is not None and ((ev.kind == "key" and ev.value >= 1) or (ev.kind == "stat" and isinstance(ev.value, tuple) and len(ev.value) >= 2 and int(ev.value[0]) in (2, 3)) or ev.kind == "trade" or ((prot >> ei) & 1)):
            keep_c2.add(c)
    rm_p2, _ = _peel_yd(rm_p2, keep_c2, 100)
    rm_p2 = _prune_m(rm_p2)
    p2_doors = frozenset(d for d in an.door_indices if ((rm_p2 >> d) & 1))
    rm_2a = rm_p2
    for ei, ev in enumerate(t.events):
        if ((rm_2a >> ei) & 1) and ev.kind == "monster" and ((l0 := _tower_battle_loss(t, ev.value, s1b.attack, s1b.defense, 0)) is None or l0 >= max(350, s1b.hp)):
            rm_2a &= ~(1 << ei)
    pf_2a = make_prio_fn(t, an, st.max_floor, atk_mult=4.0, def_mult=4.0, floor_w=5.0, gold_mult=0.0, abs_buy_cap=0, key_cost_scale=0.6, inflation_ratios=infl, inflation_penalty_w=1.0, crucial_mask=crucial_p2, crucial_w=50.0)
    sol2a, best2a, e2a = bucketed_beam_search(t, an, width=12, allowed_doors=p2_doors, priority_fn=pf_2a, deadline=min(deadline, perf_counter() + 0.85), allowed_event_mask=rm_2a, target_comp=st.target_comp, stop_on_first=True, start_nodes=sols_1b[:4], shop_bucketing=False, defer_hp_mult_tools=True)
    exp_tot += e2a
    seeds_2a: list[Node] = []
    for base_nd in (sol2a, best2a):
        if base_nd is None: continue
        seeds_2a.append(base_nd)
        cur, need_k = base_nd.parent, [1, 2, 3]
        while cur is not None and need_k:
            if cur.state.keys and cur.state.keys[0] >= need_k[0]: seeds_2a.append(cur); need_k.pop(0)
            cur = cur.parent
    if not seeds_2a: return [], exp_tot
    pf_2b = make_prio_fn(t, an, st.max_floor, atk_mult=6.0, def_mult=4.0, floor_w=8.0, gold_mult=0.0, abs_buy_cap=0, key_cost_scale=1.0, inflation_ratios=infl, inflation_penalty_w=1.0, crucial_mask=crucial_p2, crucial_w=800.0)
    sols_2b: list[Node] = []
    sol2b, _, e2b = bucketed_beam_search(t, an, width=16, allowed_doors=p2_doors, priority_fn=pf_2b, deadline=min(deadline, perf_counter() + 0.55), allowed_event_mask=rm_p2, target_comp=st.target_comp, stop_on_first=False, start_nodes=seeds_2a, shop_bucketing=False, extra_solutions_out=sols_2b, accept_fn=stage_beam_acc, defer_hp_mult_tools=True)
    exp_tot += e2b
    if sol2b and sol2b not in sols_2b: sols_2b.append(sol2b)
    zero_sols = [nd for nd in sols_2b if sum(int(getattr(nd.state, "shop_counts", ())[c]) for c in esc_cids if c < len(getattr(nd.state, "shop_counts", ()))) == 0]
    return zero_sols, exp_tot


if __name__ == "__main__":
    main()

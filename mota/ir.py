"""Unified static Magic Tower Intermediate Representation (Layer 2) and Replay Oracle."""
from collections import deque
from dataclasses import dataclass, replace
from functools import lru_cache
import heapq
import math

from .fast_kernel import HAS_C_KERNEL, battle_loss_fast
from .h5_spatial_tools import BombSpec, BreakSpec, FlySpec, JumpSpec, OpenFloorDoorsSpec
from .lightq_sample import DIRECTIONS, Node, State
from .s2_accel import s2_fast_state_contacts


class UnsupportedTowerError(ValueError):
    """Raised when a tower contains dynamic or unsupported mechanics for static IR."""


_MISS = object()
_FAST_BATTLE_LOSS = battle_loss_fast if HAS_C_KERNEL else None


@dataclass(frozen=True)
class EventIR:
    """Normalized map interaction event in the unified static Magic Tower IR."""

    id: int
    at: tuple
    kind: str  # "monster" | "stat" | "hp" | "key" | "door" | "gold" | "lp" | "toll" | "goal" | "talk" | "equip"
    value: object
    name: str
    display_name: str = ""


@dataclass(frozen=True)
class IRState(State):
    """Extended immutable search state carrying currency, shop counters, equip slots, bombs, and wands."""

    gold: int = 0
    shop_counts: tuple = ()
    lp: int = 0
    equips: tuple = ()
    bombs: int = 0
    wands: int = 0
    hatred: int = 0
    snipe_pos: tuple = ()
    tools: tuple = ()


def _has_vampire_trait(enemy):
    return len(enemy) > 9 and bool(enemy[9]) and len(enemy[9]) >= 6 and bool(enemy[9][5])


def _has_self_destruct_trait(enemy):
    return len(enemy) > 9 and bool(enemy[9]) and len(enemy[9]) >= 9 and bool(enemy[9][8])


def _has_hp_trait(enemy):
    return _has_vampire_trait(enemy) or _has_self_destruct_trait(enemy)


def _has_hatred_trait(enemy):
    return len(enemy) > 9 and bool(enemy[9]) and len(enemy[9]) >= 8 and bool(enemy[9][7])


@dataclass(frozen=True)
class ShopOption:
    """Single purchasable option inside a persistent static ShopIR."""

    label: str
    cost: int | None
    hp: int = 0
    attack: int = 0
    defense: int = 0
    ward: int = 0
    keys: tuple = ()
    hp_step: int = 0


@dataclass(frozen=True)
class ShopIR:
    """Persistent map shop with options and a shared or local purchase counter."""

    id: int
    at: tuple
    name: str
    currency: str
    pricing: tuple
    counter_id: int
    options: tuple
    remote: bool = False
    remote_floors: frozenset | None = None
    unlock_at: tuple | None = None

    def price(self, option_idx, shop_counts=()):
        """Compute current cost for option_idx given current global/local shop_counts."""
        opt = self.options[option_idx]
        if opt.cost is not None:
            return opt.cost
        k = shop_counts[self.counter_id] if self.counter_id >= 0 else 0
        kind = self.pricing[0]
        if kind == "linear":
            return self.pricing[1] + self.pricing[2] * k
        if kind == "quadratic":
            return self.pricing[1] + self.pricing[2] * k * (k + 1) // 2
        if kind == "square":
            return self.pricing[1] * (k + 1) ** 2
        raise ValueError(f"Unsupported shop pricing {self.pricing!r}")


def _key_pairs(value):
    """Normalize a key event value into ((color_idx, qty), ...) pairs."""
    if type(value) is int or isinstance(value, int):
        return ((value, 1),)
    if value and isinstance(value[0], tuple):
        return value
    return (value,)


def _verify_economy_field(record, field, expected, step, *, required):
    if required or field in record:
        actual = record.get(field)
        if type(actual) is not type(expected) or actual != expected:
            raise ValueError((step, f"{field} differs", record["事件位置"]))


class StaticTowerIR:
    """Engine-agnostic static Magic Tower representation with bitmask walk graph and Oracle."""

    _loss_cache = None
    event_prereqs = None

    def __init__(
        self,
        name,
        cells,
        portals,
        events,
        initial,
        boss_at,
        exit_at,
        objective="reach_goal",
        growth=(),
        difficulty="hard",
        use_ward=True,
        gate_at=None,
        sentry_events=frozenset(),
        key_names=("黄", "蓝", "红", "绿"),
        shops=(),
        metadata=None,
        event_prereqs=None,
        cell_prereqs=None,
        enemy_mutations=None,
        cell_hazards=None,
        step_into_items=None,
        step_into_triggers=None,
        bombable_events=None,
        event_dests=None,
        blocked_moves=None,
        battle_choices=None,
        wand_heal=0,
        win_wand_bonus=0,
        hatred_step=0,
        hatred_halve=False,
        init_hatred=0,
        pincer_cells=None,
        between_ceil=False,
        between_max=False,
        snipe_enemies=None,
        snipe_static_blocks=None,
        snipe_check_move=False,
        tool_defs=None,
        spatial_tool_defs=None,
        bomb_spec=None,
        floor_dims=None,
        fly_blocked_cells=None,
        airwall_cells=None,
        temp_cell_locks=None,
        cross_events=None,
        cross_targets=None,
        atk_double_rules=None,
        deferred_spawn_events=None,
        conditional_enemy_mutations=None,
        event_forbid_prereqs=None,
        trade_tool_deltas=None,
        magic_immune_set_cells=None,
        magic_immune_clear_cells=None,
        magic_immune_init=False,
        fly_edges=None,
    ):
        if objective not in ("full_clear", "reach_goal"):
            raise ValueError(f"Unsupported objective {objective!r}")
        self.name = name
        self.objective = objective
        self.difficulty = difficulty
        self.use_ward = use_ward
        self.growth = tuple(growth)
        self.key_names = tuple(key_names)
        self.boss_at = boss_at
        self.exit_at = exit_at
        self.gate_at = gate_at
        self.sentry_events = frozenset(sentry_events)
        self.metadata = dict(metadata or {})
        self._loss_cache = {}

        self.events = list(events)
        self.shops = tuple(shops)
        tolls = [event for event in self.events if event.kind == "toll"]
        if any(type(event.value) is not int or event.value < 1 for event in tolls):
            raise ValueError("Toll cost must be a positive integer")
        self.bomb_spec = bomb_spec
        self.floor_dims = dict(floor_dims or {})
        self.fly_blocked_cells = frozenset(fly_blocked_cells or ())
        self.airwall_cells = frozenset(airwall_cells or ())
        self.uses_gold_state = bool(
            self.shops
            or tolls
            or (self.bomb_spec is not None and self.bomb_spec.grant_gold)
            or any(
                e.kind == "trade" and e.value[0] == "gold" and e.value[1] != 0
                for e in self.events
            )
            or any(e.kind == "gauntlet" for e in self.events)
        )
        self.uses_lp_state = (bool(getattr(initial, "lp", 0))
                              or any(s.currency == "lp" for s in self.shops)
                              or any(
                                  e.kind == "lp" or (e.kind == "trade" and e.value[0] == "lp")
                                  for e in self.events
                              ))
        self.uses_equip_state = any(e.kind == "equip" for e in self.events) or bool(getattr(initial, "equips", ()))
        init_bombs = int(self.metadata.get("init_bombs", getattr(initial, "bombs", 0)))
        self.uses_bomb_state = bool(
            init_bombs
            or bombable_events
            or any(e.kind == "bomb" for e in self.events)
        )
        self.wand_heal = int(wand_heal or 0)
        self.win_wand_bonus = int(win_wand_bonus or 0)
        init_wands = int(self.metadata.get("init_wands", getattr(initial, "wands", 0)))
        self.uses_wand_state = bool(
            init_wands
            or self.wand_heal > 0
            or self.win_wand_bonus > 0
            or any(e.kind == "wand" for e in self.events)
        )
        self.hatred_step = int(hatred_step or 0)
        self.hatred_halve = bool(hatred_halve)
        init_hatred_val = int(self.metadata.get("init_hatred", getattr(initial, "hatred", init_hatred or 0)))
        self.hatred_mask = sum(
            1 << i
            for i, e in enumerate(self.events)
            if e.kind == "monster" and _has_hatred_trait(e.value)
        )
        for t_pos, muts in (enemy_mutations or {}).items():
            for _, nval in muts:
                if _has_hatred_trait(nval):
                    for i, e in enumerate(self.events):
                        if e.at == t_pos:
                            self.hatred_mask |= 1 << i
        self.uses_hatred_state = bool(self.hatred_mask and (self.hatred_step > 0 or init_hatred_val > 0))
        self.between_ceil = bool(between_ceil)
        self.between_max = bool(between_max)
        raw_snipes = list(snipe_enemies or ())
        self.uses_snipe_state = bool(raw_snipes)
        self.uses_pincer_state = bool(pincer_cells)
        self.shop_at = {s.at: i for i, s in enumerate(self.shops)}
        map_shop_at = {s.at: i for i, s in enumerate(self.shops) if not s.remote}
        self._shop_refs = {(s.at, s.id): i for i, s in enumerate(self.shops)}

        max_counter = max((s.counter_id for s in self.shops), default=-1)
        default_counts = tuple(self.metadata.get("init_shop_counts", ()))
        if len(default_counts) <= max_counter:
            default_counts = default_counts + (0,) * (max_counter + 1 - len(default_counts))

        init_equips = tuple(tuple(x) for x in getattr(initial, "equips", ()))
        if self.uses_equip_state:
            num_slots = max([len(init_equips)] + [e.value[0] + 1 for e in self.events if e.kind == "equip"])
            if len(init_equips) < num_slots:
                init_equips = init_equips + ((0, 0, 0),) * (num_slots - len(init_equips))

        ev_idx_by_at_pre = {e.at: i for i, e in enumerate(self.events)}
        snipe_entries = []
        for s_ref, s_dmg, s_sq in raw_snipes:
            s_idx = s_ref if isinstance(s_ref, int) else ev_idx_by_at_pre[s_ref]
            if self.events[s_idx].kind != "monster":
                raise ValueError(f"Snipe source {s_ref!r} must be a monster")
            snipe_entries.append((s_idx, int(s_dmg), bool(s_sq)))
        snipe_entries.sort(key=lambda x: x[0])
        self.snipe_indices = tuple(x[0] for x in snipe_entries)
        self.snipe_specs = tuple((x[1], x[2]) for x in snipe_entries)
        self.snipe_slot_by_idx = {idx: slot for slot, idx in enumerate(self.snipe_indices)}
        self.snipe_mask = sum(1 << idx for idx in self.snipe_indices)
        self.init_snipe_pos = tuple(self.events[idx].at for idx in self.snipe_indices)
        self.snipe_static_blocks = frozenset(tuple(p) for p in (snipe_static_blocks or ()))
        self.snipe_check_move = bool(snipe_check_move)
        init_snipe_tuple = getattr(initial, "snipe_pos", ()) or self.init_snipe_pos

        parsed_tool_defs = []
        tool_slot_by_id = {}
        tool_stat_hp = {}
        for raw_td in (tool_defs or ()):
            if len(raw_td) == 11:
                t_id, t_name, hp_n, hp_d, dh, da, dd, dw, s_num, s_den, s_mul = raw_td
                s_num, s_den, s_mul = int(s_num), int(s_den), int(s_mul)
                if s_num < 0 or s_den < 1 or s_mul < 1:
                    raise ValueError(f"Invalid tool stat_hp spec {(s_num, s_den, s_mul)!r} for {t_id!r}")
            else:
                t_id, t_name, hp_n, hp_d, dh, da, dd, dw = raw_td
                s_num, s_den, s_mul = 0, 1, 1
            if not isinstance(t_id, str) or not t_id or t_id in tool_slot_by_id:
                raise ValueError(f"Invalid or duplicate tool_def id {t_id!r}")
            hp_n, hp_d = int(hp_n), int(hp_d)
            dh, da, dd, dw = int(dh), int(da), int(dd), int(dw)
            if hp_n < 1 or hp_d < 1:
                raise ValueError(f"Invalid tool HP multiplier {(hp_n, hp_d)!r} for {t_id!r}")
            if hp_n == hp_d and dh == 0 and da == 0 and dd == 0 and dw == 0 and s_num == 0:
                raise ValueError(f"Tool {t_id!r} has no stat or HP effect")
            slot_i = len(parsed_tool_defs)
            tool_slot_by_id[t_id] = slot_i
            parsed_tool_defs.append((t_id, str(t_name), hp_n, hp_d, dh, da, dd, dw))
            if s_num > 0:
                tool_stat_hp[slot_i] = (s_num, s_den, s_mul)
        self.tool_defs = tuple(parsed_tool_defs)
        self.tool_stat_hp = tool_stat_hp
        self._tool_slot_by_id = tool_slot_by_id
        self.spatial_tool_defs = tuple(spatial_tool_defs or ())
        self.spatial_slot_offset = len(self.tool_defs)
        self.spatial_tool_by_slot = {}
        self._spatial_slot_by_id = {}
        for s_i, s_spec in enumerate(self.spatial_tool_defs):
            if not isinstance(s_spec, (BreakSpec, FlySpec, JumpSpec, OpenFloorDoorsSpec)):
                raise ValueError(f"Unsupported spatial_tool_def {s_spec!r}")
            slot_idx = self.spatial_slot_offset + s_i
            if s_spec.item_id in tool_slot_by_id or s_spec.item_id in self._spatial_slot_by_id:
                raise ValueError(f"Duplicate spatial tool id {s_spec.item_id!r}")
            self.spatial_tool_by_slot[slot_idx] = s_spec
            self._spatial_slot_by_id[s_spec.item_id] = slot_idx
        self.total_tool_slots = len(self.tool_defs) + len(self.spatial_tool_defs)
        self.uses_spatial_tools = bool(self.spatial_tool_defs)
        self.uses_fly_tools = any(type(s).__name__ in ("FlySpec", "JumpSpec", "OpenFloorDoorsSpec") for s in self.spatial_tool_defs)
        self.breakable_mask = sum(
            1 << i for i, e in enumerate(self.events) if e.kind == "breakable"
        )
        brk_by_filt = {}
        brk_by_fl_filt = {}
        for i, e in enumerate(self.events):
            if e.kind == "breakable":
                filt = str(e.value)
                ebit = 1 << i
                brk_by_filt[filt] = brk_by_filt.get(filt, 0) | ebit
                key_ff = (e.at[0], filt)
                brk_by_fl_filt[key_ff] = brk_by_fl_filt.get(key_ff, 0) | ebit
        self.breakable_by_filter = brk_by_filt
        self.breakable_by_floor_filter = brk_by_fl_filt
        raw_init_tools = self.metadata.get("init_tools", getattr(initial, "tools", ()))
        init_tools = tuple(int(x) for x in (raw_init_tools or ()))
        if any(x < 0 for x in init_tools):
            raise ValueError(f"Negative initial tool count in {init_tools!r}")
        for ev in self.events:
            if ev.kind == "tool":
                t_slot, t_qty = ev.value
                if (
                    type(t_slot) is not int
                    or type(t_qty) is not int
                    or not (0 <= t_slot < self.total_tool_slots)
                    or t_qty < 1
                ):
                    raise ValueError(f"Invalid tool event value {ev.value!r}")
        self.uses_tool_state = bool(self.total_tool_slots or any(init_tools))
        if self.uses_tool_state:
            if len(init_tools) > self.total_tool_slots:
                raise ValueError("init_tools exceeds tool_defs length")
            if len(init_tools) < self.total_tool_slots:
                init_tools = init_tools + (0,) * (self.total_tool_slots - len(init_tools))

        need_ir_state = (
            self.uses_gold_state
            or self.uses_lp_state
            or self.uses_equip_state
            or self.uses_bomb_state
            or self.uses_wand_state
            or self.uses_hatred_state
            or self.uses_pincer_state
            or self.uses_snipe_state
            or self.uses_tool_state
            or bool(battle_choices)
        )
        if need_ir_state and not isinstance(initial, IRState):
            self.initial = IRState(
                at=initial.at,
                hp=initial.hp,
                attack=initial.attack,
                defense=initial.defense,
                ward=initial.ward,
                xp=initial.xp,
                rank=initial.rank,
                keys=initial.keys,
                done=initial.done,
                gold=int(self.metadata.get("init_gold", 0)),
                shop_counts=default_counts,
                equips=init_equips,
                bombs=init_bombs,
                wands=init_wands,
                hatred=init_hatred_val if self.uses_hatred_state else 0,
                snipe_pos=init_snipe_tuple if self.uses_snipe_state else (),
                tools=init_tools if self.uses_tool_state else (),
            )
        elif self.shops and len(initial.shop_counts) <= max_counter:
            self.initial = replace(
                initial,
                shop_counts=initial.shop_counts + (0,) * (max_counter + 1 - len(initial.shop_counts)),
                equips=init_equips if self.uses_equip_state else initial.equips,
                bombs=init_bombs if self.uses_bomb_state else getattr(initial, "bombs", 0),
                wands=init_wands if self.uses_wand_state else getattr(initial, "wands", 0),
                hatred=init_hatred_val if self.uses_hatred_state else getattr(initial, "hatred", 0),
                snipe_pos=init_snipe_tuple if self.uses_snipe_state else getattr(initial, "snipe_pos", ()),
                tools=init_tools if self.uses_tool_state else getattr(initial, "tools", ()),
            )
        elif (
            (self.uses_equip_state and initial.equips != init_equips)
            or (self.uses_bomb_state and getattr(initial, "bombs", 0) != init_bombs)
            or (self.uses_wand_state and getattr(initial, "wands", 0) != init_wands)
            or (self.uses_hatred_state and getattr(initial, "hatred", 0) != init_hatred_val)
            or (self.uses_snipe_state and getattr(initial, "snipe_pos", ()) != init_snipe_tuple)
            or (self.uses_tool_state and getattr(initial, "tools", ()) != init_tools)
        ):
            self.initial = replace(
                initial,
                equips=init_equips if self.uses_equip_state else initial.equips,
                bombs=init_bombs if self.uses_bomb_state else getattr(initial, "bombs", 0),
                wands=init_wands if self.uses_wand_state else getattr(initial, "wands", 0),
                hatred=init_hatred_val if self.uses_hatred_state else getattr(initial, "hatred", 0),
                snipe_pos=init_snipe_tuple if self.uses_snipe_state else getattr(initial, "snipe_pos", ()),
                tools=init_tools if self.uses_tool_state else getattr(initial, "tools", ()),
            )
        else:
            self.initial = initial

        self.cells = set(cells) - (map_shop_at.keys() - {self.initial.at})
        self.cells.add(self.initial.at)
        self.cells.update(event.at for event in tolls)
        self.portals = dict(portals)
        self.event_at = {}
        events_at_lists = {}
        for i, e in enumerate(self.events):
            self.event_at.setdefault(e.at, i)
            events_at_lists.setdefault(e.at, []).append(i)
        self.events_at = {pos: tuple(idxs) for pos, idxs in events_at_lists.items()}
        fly_edges_map = {}
        fly_prereq_mask = 0
        for f_item in (fly_edges or ()):
            if len(f_item) == 3:
                src_pos, dst_pos, req_pos = f_item
                any_req = None
            elif len(f_item) == 4:
                src_pos, dst_pos, req_pos, any_req = f_item
            else:
                raise ValueError(f"Invalid fly_edges entry {f_item!r}")
            if src_pos not in self.cells or dst_pos not in self.cells:
                continue
            req_bit = 0
            if req_pos is not None:
                if req_pos not in self.event_at:
                    raise ValueError(f"Unknown fly edge prerequisite {req_pos!r}")
                req_bit = 1 << self.event_at[req_pos]
                fly_prereq_mask |= req_bit
            any_mask = 0
            if any_req is not None:
                if isinstance(any_req, int):
                    if any_req < 0:
                        raise ValueError(f"Negative fly edge any_req mask {any_req!r}")
                    any_mask = any_req
                else:
                    for a_ref in any_req:
                        if isinstance(a_ref, int):
                            if 0 <= a_ref < len(self.events):
                                any_mask |= 1 << a_ref
                        elif a_ref in self.event_at:
                            any_mask |= 1 << self.event_at[a_ref]
                if any_mask == 0:
                    continue
            fly_edges_map.setdefault(src_pos, []).append((dst_pos, req_bit, any_mask))
        self.fly_edges = {k: tuple(v) for k, v in fly_edges_map.items()}
        self.fly_prereq_mask = fly_prereq_mask
        self.event_prereqs = {}
        for target_ref, req_positions in (event_prereqs or {}).items():
            if isinstance(target_ref, int):
                if not (0 <= target_ref < len(self.events)):
                    raise ValueError(f"Unknown prerequisite target index {target_ref!r}")
                t_idx = target_ref
            else:
                if target_ref not in self.event_at:
                    raise ValueError(f"Unknown prerequisite target {target_ref!r}")
                t_idx = self.event_at[target_ref]
            req_mask = 0
            for req in req_positions:
                if isinstance(req, int):
                    if not (0 <= req < len(self.events)):
                        raise ValueError(f"Unknown prerequisite source index {req!r}")
                    r_idx = req
                else:
                    if req not in self.event_at:
                        raise ValueError(f"Unknown prerequisite source {req!r}")
                    r_idx = self.event_at[req]
                req_mask |= 1 << r_idx
            if req_mask:
                self.event_prereqs[t_idx] = self.event_prereqs.get(t_idx, 0) | req_mask

        self.cell_prereqs = {}
        for target_pos, req_positions in (cell_prereqs or {}).items():
            if target_pos not in self.cells:
                raise ValueError(f"Unknown cell prerequisite target {target_pos!r}")
            req_mask = 0
            for req in req_positions:
                if req not in self.event_at:
                    raise ValueError(f"Unknown cell prerequisite source {req!r}")
                req_mask |= 1 << self.event_at[req]
            if req_mask:
                self.cell_prereqs[target_pos] = req_mask

        self.enemy_mutations = {}
        for target_pos, muts in (enemy_mutations or {}).items():
            if target_pos not in self.event_at:
                raise ValueError(f"Unknown mutation target {target_pos!r}")
            parsed = []
            for trig_pos, new_val in muts:
                if trig_pos not in self.event_at:
                    raise ValueError(f"Unknown mutation trigger {trig_pos!r}")
                parsed.append((1 << self.event_at[trig_pos], tuple(new_val)))
            if parsed:
                self.enemy_mutations[self.event_at[target_pos]] = tuple(parsed)

        self.conditional_enemy_mutations = {}
        for target_pos, muts in (conditional_enemy_mutations or {}).items():
            if target_pos not in self.event_at:
                raise ValueError(f"Unknown conditional mutation target {target_pos!r}")
            parsed_c = []
            for req_positions, forbid_positions, new_val in muts:
                req_m = 0
                for rp in req_positions:
                    if rp not in self.event_at:
                        raise ValueError(f"Unknown conditional mutation req {rp!r}")
                    req_m |= 1 << self.event_at[rp]
                forbid_m = 0
                for fp in forbid_positions:
                    if fp not in self.event_at:
                        raise ValueError(f"Unknown conditional mutation forbid {fp!r}")
                    forbid_m |= 1 << self.event_at[fp]
                parsed_c.append((req_m, forbid_m, tuple(new_val)))
            if parsed_c:
                self.conditional_enemy_mutations[self.event_at[target_pos]] = tuple(parsed_c)

        self.event_forbid_prereqs = {}
        for target_pos, forbid_positions in (event_forbid_prereqs or {}).items():
            if target_pos not in self.event_at:
                raise ValueError(f"Unknown forbid prerequisite target {target_pos!r}")
            f_mask = 0
            for fp in forbid_positions:
                if fp not in self.event_at:
                    raise ValueError(f"Unknown forbid prerequisite source {fp!r}")
                f_mask |= 1 << self.event_at[fp]
            if f_mask:
                self.event_forbid_prereqs[self.event_at[target_pos]] = f_mask

        self.trade_tool_deltas = {
            pos: tuple((int(s), int(q)) for s, q in deltas)
            for pos, deltas in (trade_tool_deltas or {}).items()
            if deltas
        }

        self.shop_unlock_mask = {}
        for sidx, sh in enumerate(self.shops):
            if sh.unlock_at is not None:
                if sh.unlock_at not in self.event_at:
                    raise ValueError(f"Unknown shop unlock target {sh.unlock_at!r}")
                self.shop_unlock_mask[sidx] = 1 << self.event_at[sh.unlock_at]

        self.cell_hazards = {}
        zone_source_mask = 0
        for pos, spec in (cell_hazards or {}).items():
            if pos not in self.cells:
                continue
            base_dmg, raw_zones = spec
            base_dmg = int(base_dmg)
            if base_dmg < 0:
                raise ValueError(f"Negative cell hazard damage at {pos!r}")
            parsed_zones = []
            for m_ref, z_dmg in raw_zones:
                z_val = int(z_dmg)
                if z_val < 0:
                    raise ValueError(f"Negative zone damage at {pos!r}")
                if z_val == 0:
                    continue
                if isinstance(m_ref, int):
                    m_idx = m_ref
                else:
                    if m_ref not in self.event_at:
                        raise ValueError(f"Unknown zone monster source {m_ref!r}")
                    m_idx = self.event_at[m_ref]
                parsed_zones.append((m_idx, z_val))
                zone_source_mask |= 1 << m_idx
            if base_dmg > 0 or parsed_zones:
                self.cell_hazards[pos] = (base_dmg, tuple(parsed_zones))
        self.zone_source_mask = zone_source_mask

        self.step_into_item_mask = 0
        for ref in (step_into_items or ()):
            idx = ref if isinstance(ref, int) else self.event_at[ref]
            self.step_into_item_mask |= 1 << idx

        self.step_into_trigger_mask = 0
        for ref in (step_into_triggers or ()):
            idx = ref if isinstance(ref, int) else self.event_at[ref]
            self.step_into_trigger_mask |= 1 << idx

        self.bombable_mask = 0
        for ref in (bombable_events or ()):
            idx = ref if isinstance(ref, int) else self.event_at[ref]
            if self.events[idx].kind != "monster":
                raise ValueError(f"Bombable target {ref!r} must be a monster")
            self.bombable_mask |= 1 << idx

        self.event_dests = {}
        for src_ref, dst_pos in (event_dests or {}).items():
            idx = src_ref if isinstance(src_ref, int) else self.event_at[src_ref]
            if dst_pos not in self.cells:
                raise ValueError(f"Event destination {dst_pos!r} is not a walkable cell")
            self.event_dests[idx] = dst_pos

        self.blocked_moves = {
            (tuple(u), tuple(v)) for u, v in (blocked_moves or ())
        }

        self.battle_choices = {}
        self.battle_choice_mask = 0
        for m_ref, raw_opts in (battle_choices or {}).items():
            idx = m_ref if isinstance(m_ref, int) else self.event_at[m_ref]
            if self.events[idx].kind != "monster" or not raw_opts:
                raise ValueError(f"Invalid battle_choices entry for {m_ref!r}")
            opts = tuple(
                (int(dh), int(da), int(dd), int(dw))
                for dh, da, dd, dw in raw_opts
            )
            self.battle_choices[idx] = opts
            self.battle_choice_mask |= 1 << idx

        self.pincer_cells = {}
        pincer_src_mask = 0
        for pos, raw_pairs in (pincer_cells or {}).items():
            cpos = tuple(pos)
            if cpos not in self.cells:
                continue
            parsed_pairs = []
            for m1_ref, m2_ref in raw_pairs:
                i1 = m1_ref if isinstance(m1_ref, int) else self.event_at[tuple(m1_ref)]
                i2 = m2_ref if isinstance(m2_ref, int) else self.event_at[tuple(m2_ref)]
                parsed_pairs.append((i1, i2))
                pincer_src_mask |= (1 << i1) | (1 << i2)
            if parsed_pairs:
                self.pincer_cells[cpos] = tuple(parsed_pairs)
        self.temp_cell_locks = {}
        temp_lock_lists = {}
        self.temp_lock_trigger_mask = 0
        for lock_pos, (trig_ref, rel_ref) in (temp_cell_locks or {}).items():
            lpos = tuple(lock_pos)
            if lpos not in self.cells:
                raise ValueError(f"Unknown temp_cell_lock target {lock_pos!r}")
            t_idx = trig_ref if isinstance(trig_ref, int) else self.event_at[trig_ref]
            r_bit = 0
            if rel_ref is not None:
                if isinstance(rel_ref, (list, tuple)) and rel_ref and not (
                    len(rel_ref) == 3 and all(isinstance(x, int) for x in rel_ref)
                ):
                    for rr in rel_ref:
                        r_idx = rr if isinstance(rr, int) else self.event_at[rr]
                        r_bit |= 1 << r_idx
                else:
                    r_idx = rel_ref if isinstance(rel_ref, int) else self.event_at[rel_ref]
                    r_bit = 1 << r_idx
            t_bit = 1 << t_idx
            self.temp_cell_locks[lpos] = (t_bit, r_bit)
            temp_lock_lists.setdefault(lpos, []).append((t_bit, r_bit))
            self.temp_lock_trigger_mask |= t_bit
        deferred_pos_set = {
            tuple(p) for p in (deferred_spawn_events or ()) if not isinstance(p, int)
        }
        deferred_idx_set = {
            int(p) for p in (deferred_spawn_events or ()) if isinstance(p, int)
        }
        self.deferred_spawn_prereqs = {
            idx: req_mask
            for idx, req_mask in self.event_prereqs.items()
            if (idx in deferred_idx_set or self.events[idx].at in deferred_pos_set)
            and self.events[idx].at in self.cells
            and self.events[idx].at not in self.cell_prereqs
        }
        for idx, req_mask in self.deferred_spawn_prereqs.items():
            lpos = self.events[idx].at
            rule = (req_mask, 1 << idx)
            if lpos not in self.temp_cell_locks:
                self.temp_cell_locks[lpos] = rule
            if rule not in temp_lock_lists.get(lpos, ()):
                temp_lock_lists.setdefault(lpos, []).append(rule)
                self.temp_lock_trigger_mask |= req_mask
        self.temp_lock_rules_at = {
            pos: tuple(rules) for pos, rules in temp_lock_lists.items()
        }
        self.uses_temp_cell_locks = bool(self.temp_lock_rules_at)
        self.stat_reset_or_pct_mask = sum(
            1 << i
            for i, ev in enumerate(self.events)
            if ev.kind in ("stat_reset", "pct_stat", "gauntlet")
        )

        self.cross_event_mask = 0
        for ref in (cross_events or ()):
            idx = ref if isinstance(ref, int) else self.event_at[ref]
            self.cross_event_mask |= 1 << idx
        self.cross_double_mask = 0
        for ref in (cross_targets or ()):
            idx = ref if isinstance(ref, int) else self.event_at[ref]
            self.cross_double_mask |= 1 << idx
        parsed_atk_rules = []
        if atk_double_rules:
            for item_refs, target_refs in atk_double_rules:
                im = 0
                for ref in (item_refs or ()):
                    idx = ref if isinstance(ref, int) else self.event_at[ref]
                    im |= 1 << idx
                tm = 0
                for ref in (target_refs or ()):
                    idx = ref if isinstance(ref, int) else self.event_at[ref]
                    tm |= 1 << idx
                if im and tm:
                    parsed_atk_rules.append((im, tm))
                    self.cross_event_mask |= im
                    self.cross_double_mask |= tm
        elif self.cross_event_mask and self.cross_double_mask:
            parsed_atk_rules.append((self.cross_event_mask, self.cross_double_mask))
        self.atk_double_rules = tuple(parsed_atk_rules)
        self.uses_cross_state = bool(self.atk_double_rules)

        self.pincer_source_mask = pincer_src_mask
        self.magic_immune_mask = 0
        for ref in (magic_immune_set_cells or ()):
            idx = ref if isinstance(ref, int) else self.event_at.get(ref)
            if idx is not None:
                self.magic_immune_mask |= 1 << idx
        self.magic_immune_clear_mask = 0
        for ref in (magic_immune_clear_cells or ()):
            idx = ref if isinstance(ref, int) else self.event_at.get(ref)
            if idx is not None:
                self.magic_immune_clear_mask |= 1 << idx
        self.magic_immune_init = bool(magic_immune_init)
        self.magic_immune_dep_mask = self.magic_immune_mask | self.magic_immune_clear_mask
        self.uses_pincer_state = bool(self.pincer_cells)
        self.uses_dynamic_walk = bool(
            self.uses_pincer_state or self.uses_snipe_state or self.uses_temp_cell_locks
        )
        self.has_any_hazards = bool(self.cell_hazards or self.uses_dynamic_walk)
        self.non_snipe_event_at = {}
        ns_events_at_lists = {}
        for i, e in enumerate(self.events):
            if i not in self.snipe_slot_by_idx:
                self.non_snipe_event_at.setdefault(e.at, i)
                ns_events_at_lists.setdefault(e.at, []).append(i)
        self.non_snipe_events_at = {
            pos: tuple(idxs) for pos, idxs in ns_events_at_lists.items()
        }
        self._event_idx_by_id = {e.id: i for i, e in enumerate(self.events)}

        self.uses_s2_spatial = bool(
            self.cell_hazards
            or self.uses_bomb_state
            or self.event_dests
            or self.blocked_moves
            or self.battle_choices
            or self.uses_wand_state
            or self.uses_hatred_state
            or self.uses_pincer_state
            or self.uses_snipe_state
            or self.uses_tool_state
            or self.uses_temp_cell_locks
            or self.uses_cross_state
            or any(e.kind in ("stat_reset", "pct_stat") for e in self.events)
        )

        if self.objective == "full_clear":
            self.required = sum(
                1 << i
                for i, e in enumerate(self.events)
                if e.kind in ("monster", "stat") and e.at != self.boss_at
            )
        else:
            self.required = 0

        self.sentries = sum(
            1 << i
            for i, e in enumerate(self.events)
            if (e.at[0], e.id) in self.sentry_events
        )

        walkable_or_nodes = self.cells | self.event_at.keys() | map_shop_at.keys()
        self.neighbors = {}
        for pos in walkable_or_nodes:
            mid, x, y = pos
            self.neighbors[pos] = [
                ((mid, x + dx, y + dy), label)
                for dx, dy, label in DIRECTIONS
                if (mid, x + dx, y + dy) in walkable_or_nodes
                and (pos, (mid, x + dx, y + dy)) not in self.blocked_moves
            ]

        self._build_packed_graph(map_shop_at)
        self._zero_keys_on_exit = bool(self.metadata.get("zero_keys_on_exit", False))
        self._neighborhood_cache = lru_cache(maxsize=40000)(self._compute_neighborhood)
        if self.uses_s2_spatial:
            self._hazard_contacts_cache = lru_cache(maxsize=65536)(self._compute_hazard_contacts_by_group)
            self._zero_hazard_vis_cache = lru_cache(maxsize=65536)(self._compute_zero_hazard_vis_by_group)
        else:
            self._hazard_contacts_cache = None
            self._zero_hazard_vis_cache = None

    def _build_packed_graph(self, map_shop_at):
        blockers_at = {}
        for p, idxs in self.events_at.items():
            if p in self.cells:
                non_def = tuple(i for i in idxs if i not in self.deferred_spawn_prereqs)
                if non_def:
                    blockers_at[p] = non_def
        blocked_endpoints = (
            ({u for u, _ in self.blocked_moves} | {v for _, v in self.blocked_moves}) & self.cells
        )
        snipe_floors = {self.events[idx].at[0] for idx in self.snipe_indices}
        snipe_floor_cells = (
            {p for p in self.cells if p[0] in snipe_floors} if snipe_floors else set()
        )
        dynamic = (
            blockers_at.keys()
            | self.cell_prereqs.keys()
            | self.temp_lock_rules_at.keys()
            | self.cell_hazards.keys()
            | self.pincer_cells.keys()
            | snipe_floor_cells
            | blocked_endpoints
            | self.fly_edges.keys()
            | ({self.gate_at} if self.gate_at is not None else set())
        )
        gated_portals = {p for p in self.portals if p in dynamic and p in self.cells}
        links = {
            p: {
                self.portals.get(target, target)
                for target, _ in self.neighbors[p]
                if target in self.cells and target not in gated_portals
            }
            for p in self.cells
        }
        self.parts = {}
        self.groups = []
        for start in sorted(self.cells):
            if start in self.parts:
                continue
            group_id = len(self.groups)
            group = [start]
            self.parts[start] = group_id
            if start not in dynamic:
                for current in group:
                    for target in links[current]:
                        if (
                            target not in self.parts
                            and target not in dynamic
                            and current in links[target]
                        ):
                            self.parts[target] = group_id
                            group.append(target)
            self.groups.append(group)

        relay_id = {}
        for gp in sorted(gated_portals):
            relay_id[gp] = len(self.groups)
            self.groups.append([])
        fly_relay_entries = []
        for f_src, f_targets in sorted(self.fly_edges.items()):
            for f_dst, f_req, f_any in f_targets:
                if f_src in self.parts and f_dst in self.parts:
                    rid = len(self.groups)
                    self.groups.append([])
                    fly_relay_entries.append((f_src, f_dst, f_req, f_any, rid))

        self.edges = []
        self.contacts = []
        self.shop_contacts = []
        self.blocked = []
        for group_id, group in enumerate(self.groups):
            edges = 0
            contacts = {}
            s_contacts = {}
            for position in group:
                for target in links[position]:
                    if target in self.parts:
                        edges |= 1 << self.parts[target]
                for target, _ in self.neighbors[position]:
                    if target in gated_portals:
                        edges |= 1 << relay_id[target]
                    if target in self.events_at:
                        for ev_i in self.events_at[target]:
                            contacts[ev_i] = position
                    elif target in map_shop_at:
                        s_contacts[map_shop_at[target]] = position
            bit = 1 << group_id
            self.edges.append(edges & ~bit)
            self.contacts.append(contacts)
            self.shop_contacts.append(s_contacts)
            if len(group) == 1:
                position = group[0]
                if position in blockers_at:
                    for blk_i in blockers_at[position]:
                        self.blocked.append((bit, 1 << blk_i))
                if position in self.cell_prereqs:
                    self.blocked.append((bit, self.cell_prereqs[position]))
                if self.gate_at is not None and position == self.gate_at:
                    self.blocked.append((bit, self.sentries))

        for gp, rid in relay_id.items():
            landing = self.portals[gp]
            if landing in self.parts:
                self.edges[rid] = 1 << self.parts[landing]
            rbit = 1 << rid
            if gp in blockers_at:
                for blk_i in blockers_at[gp]:
                    self.blocked.append((rbit, 1 << blk_i))
            if gp in self.cell_prereqs:
                self.blocked.append((rbit, self.cell_prereqs[gp]))
            if self.gate_at is not None and gp == self.gate_at:
                self.blocked.append((rbit, self.sentries))
        blocked_any = []
        for f_src, f_dst, f_req, f_any, rid in fly_relay_entries:
            self.edges[self.parts[f_src]] |= 1 << rid
            self.edges[rid] = 1 << self.parts[f_dst]
            if f_req:
                self.blocked.append((1 << rid, f_req))
            if f_any:
                blocked_any.append((1 << rid, f_any))
        self.blocked_any = tuple(blocked_any)
        self.uses_any_blocked = bool(self.blocked_any)

        self.temp_lock_group_rules = tuple(
            (1 << self.parts[pos], tbit, rbit)
            for pos, rules in self.temp_lock_rules_at.items()
            if pos in self.parts
            for tbit, rbit in rules
        )
        self.base_hazard_group_mask = 0
        self.zone_hazard_group_masks = ()
        self.pincer_group_masks = ()
        self.hazard_edges = ()
        self.dynamic_walk_edges = ()
        self.non_snipe_contacts = ()
        self.non_snipe_blocked = ()
        self.snipe_floor_group_mask = 0
        self._ns_block_all = 0
        self._ns_block_tables = ()
        self._ns_extra_blocked = ()
        self._ahaz_cache = {}
        self._state_contacts_cache = {}
        self._safe_comp_cache = {}
        self._dw_mask_cache = {}
        if self.uses_pincer_state:
            pmasks = []
            for pos, pairs in self.pincer_cells.items():
                gbit = 1 << self.parts[pos]
                for i1, i2 in pairs:
                    pmasks.append(((1 << i1) | (1 << i2), gbit))
            self.pincer_group_masks = tuple(pmasks)
        if self.uses_snipe_state:
            snipe_floors = {self.events[idx].at[0] for idx in self.snipe_indices}
            sfg = 0
            for gid, grp in enumerate(self.groups):
                if grp and grp[0][0] in snipe_floors:
                    sfg |= 1 << gid
            self.snipe_floor_group_mask = sfg
        if self.uses_dynamic_walk:
            self.non_snipe_contacts = tuple(
                tuple(
                    (idx, 1 << idx, pos)
                    for idx, pos in cdict.items()
                    if idx not in self.snipe_slot_by_idx
                )
                for cdict in self.contacts
            )
            self.non_snipe_blocked = tuple(
                (gbit, req)
                for gbit, req in self.blocked
                if not (req.bit_count() == 1 and (req.bit_length() - 1) in self.snipe_slot_by_idx)
            )
            num_ev = len(self.events)
            ev_gbits = [0] * num_ev
            ns_extra = []
            for gbit, req in self.non_snipe_blocked:
                if req and (req & (req - 1)) == 0:
                    eidx = req.bit_length() - 1
                    if eidx < num_ev:
                        ev_gbits[eidx] |= gbit
                    else:
                        ns_extra.append((gbit, req))
                elif req:
                    ns_extra.append((gbit, req))
            ns_all = 0
            for v in ev_gbits:
                ns_all |= v
            ns_tbls = []
            for st_i in range(0, num_ev, 8):
                chunk = ev_gbits[st_i:st_i + 8]
                tbl = []
                for m8 in range(256):
                    acc = 0
                    for bi, bv in enumerate(chunk):
                        if m8 & (1 << bi):
                            acc |= bv
                    tbl.append(acc)
                ns_tbls.append(tuple(tbl))
            self._ns_block_all = ns_all
            self._ns_block_tables = tuple(ns_tbls)
            self._ns_extra_blocked = tuple(ns_extra)
            dw_edges = []
            for group_id, group in enumerate(self.groups):
                edge_list = []
                seen_e = set()
                for position in group:
                    for target, _ in self.neighbors[position]:
                        if target not in self.cells:
                            continue
                        target_gid = self.parts[target]
                        if target in gated_portals:
                            dest_gid = relay_id[target]
                        else:
                            landing = self.portals.get(target, target)
                            if landing not in self.parts:
                                continue
                            dest_gid = self.parts[landing]
                        if dest_gid == group_id and target_gid == group_id:
                            continue
                        ekey = (target_gid, dest_gid, target)
                        if ekey not in seen_e:
                            seen_e.add(ekey)
                            edge_list.append(ekey)
                edge_list.sort()
                dw_edges.append(tuple(edge_list))
            for gp, rid in relay_id.items():
                landing = self.portals[gp]
                if landing in self.parts:
                    dw_edges[rid] = ((self.parts[landing], self.parts[landing], None),)
            for f_src, f_dst, f_req, f_any, rid in fly_relay_entries:
                sg = self.parts[f_src]
                dg = self.parts[f_dst]
                dw_edges[sg] = tuple(dw_edges[sg]) + ((rid, rid, None),)
                dw_edges[rid] = ((dg, dg, None),)
            self.dynamic_walk_edges = tuple(dw_edges)
        if self.cell_hazards:
            zone_gmasks = {}
            for pos, (base_dmg, zones) in self.cell_hazards.items():
                gbit = 1 << self.parts[pos]
                if base_dmg > 0:
                    self.base_hazard_group_mask |= gbit
                for m_idx, _ in zones:
                    zone_gmasks[m_idx] = zone_gmasks.get(m_idx, 0) | gbit
            for gp, rid in relay_id.items():
                if gp in self.cell_hazards:
                    base_dmg, zones = self.cell_hazards[gp]
                    rbit = 1 << rid
                    if base_dmg > 0:
                        self.base_hazard_group_mask |= rbit
                    for m_idx, _ in zones:
                        zone_gmasks[m_idx] = zone_gmasks.get(m_idx, 0) | rbit
            self.zone_hazard_group_masks = tuple(
                (1 << m_idx, gmask) for m_idx, gmask in sorted(zone_gmasks.items())
            )
            h_edges = []
            for group_id, group in enumerate(self.groups):
                edge_set = set()
                for position in group:
                    for target, _ in self.neighbors[position]:
                        if target not in self.cells:
                            continue
                        if target in gated_portals:
                            dest_gid = relay_id[target]
                        else:
                            landing = self.portals.get(target, target)
                            if landing not in self.parts:
                                continue
                            dest_gid = self.parts[landing]
                        if dest_gid == group_id:
                            continue
                        charged = target if target in self.cell_hazards else None
                        edge_set.add((dest_gid, charged))
                h_edges.append(tuple(sorted(edge_set, key=lambda x: (x[0], x[1] is not None, x[1] or ()))))
            for gp, rid in relay_id.items():
                landing = self.portals[gp]
                if landing in self.parts:
                    h_edges[rid] = ((self.parts[landing], None),)
            for f_src, f_dst, f_req, f_any, rid in fly_relay_entries:
                sg = self.parts[f_src]
                dg = self.parts[f_dst]
                h_edges[sg] = tuple(h_edges[sg]) + ((rid, None),)
                h_edges[rid] = ((dg, None),)
            self.hazard_edges = tuple(h_edges)

    def _is_temp_locked(self, pos, done):
        rules = self.temp_lock_rules_at.get(pos)
        if not rules:
            return False
        for tbit, rbit in rules:
            if (done & tbit) == tbit and (rbit == 0 or (done & rbit) != rbit):
                return True
        return False

    def _temp_locked_group_mask(self, done):
        if not self.temp_lock_group_rules:
            return 0
        mask = 0
        for gbit, tbit, rbit in self.temp_lock_group_rules:
            if (done & tbit) == tbit and (rbit == 0 or (done & rbit) != rbit):
                mask |= gbit
        return mask

    def _any_blocked_group_mask(self, done):
        if not self.blocked_any:
            return 0
        mask = 0
        for gbit, any_mask in self.blocked_any:
            if (done & any_mask) == 0:
                mask |= gbit
        return mask

    def _has_magic_immune(self, done):
        if self.magic_immune_mask and (done & self.magic_immune_mask):
            return True
        if self.magic_immune_init and not (done & self.magic_immune_clear_mask):
            return True
        return False

    def cell_damage(self, pos, done):
        """Return active checkBlock hazard damage when stepping onto pos under bitmask done."""
        haz = self.cell_hazards.get(pos)
        if haz is None:
            return 0
        base_dmg, zones = haz
        dmg = base_dmg
        if zones and not self._has_magic_immune(done):
            for m_idx, z_dmg in zones:
                if not (done & (1 << m_idx)):
                    dmg += z_dmg
        return dmg

    def active_hazard_group_mask(self, done, snipe_pos=()):
        """Bitmask of packed groups currently triggering checkBlock effects under (done, snipe_pos)."""
        if not self.has_any_hazards:
            return 0
        dep_done = done & (
            self.zone_source_mask
            | self.pincer_source_mask
            | self.snipe_mask
            | self.magic_immune_dep_mask
        )
        ckey = (dep_done, snipe_pos) if self.uses_snipe_state else dep_done
        cached = self._ahaz_cache.get(ckey)
        if cached is not None:
            return cached
        mask = self.base_hazard_group_mask
        immune = self._has_magic_immune(dep_done)
        if not immune:
            for m_bit, gmask in self.zone_hazard_group_masks:
                if not (dep_done & m_bit):
                    mask |= gmask
            for pair_mask, gbit in self.pincer_group_masks:
                if not (dep_done & pair_mask):
                    mask |= gbit
        if self.uses_snipe_state and snipe_pos:
            for slot, s_pos in enumerate(snipe_pos):
                if s_pos is None or (dep_done & (1 << self.snipe_indices[slot])):
                    continue
                fn, sx, sy = s_pos
                _, s_sq = self.snipe_specs[slot]
                if s_sq:
                    for dx in (-1, 0, 1):
                        for dy in (-1, 0, 1):
                            if (dx or dy) and (fn, sx + dx, sy + dy) in self.parts:
                                mask |= 1 << self.parts[(fn, sx + dx, sy + dy)]
                else:
                    for dx, dy in ((0, -1), (1, 0), (0, 1), (-1, 0)):
                        if (fn, sx + dx, sy + dy) in self.parts:
                            mask |= 1 << self.parts[(fn, sx + dx, sy + dy)]
        if len(self._ahaz_cache) >= 32768:
            self._ahaz_cache.clear()
        self._ahaz_cache[ckey] = mask
        return mask

    def has_entry_check_block(self, pos, done, snipe_pos=()):
        if self.cell_damage(pos, done) > 0:
            return True
        if self.pincer_cells and pos in self.pincer_cells and not self._has_magic_immune(done):
            for i1, i2 in self.pincer_cells[pos]:
                if not (done & ((1 << i1) | (1 << i2))):
                    return True
        if self.uses_snipe_state and snipe_pos:
            fn, px, py = pos
            for slot, s_pos in enumerate(snipe_pos):
                if s_pos is None or s_pos[0] != fn or (done & (1 << self.snipe_indices[slot])):
                    continue
                dx, dy = px - s_pos[1], py - s_pos[2]
                _, s_sq = self.snipe_specs[slot]
                if (max(abs(dx), abs(dy)) == 1) if s_sq else (abs(dx) + abs(dy) == 1):
                    return True
        return False

    def _apply_check_block(self, pos, done, snipe_pos, cur_hp, *, state=None, done_for_retreat=None):
        """Apply mota-js checkBlock (lavaNet + zone + snipe + pincer + snipe retreat) at pos."""
        immune = self._has_magic_immune(done)
        base_d = self.cell_damage(pos, done)
        triggered_snipes = None
        if self.uses_snipe_state and snipe_pos:
            fn, px, py = pos
            for slot, s_pos in enumerate(snipe_pos):
                if s_pos is None or s_pos[0] != fn or (done & (1 << self.snipe_indices[slot])):
                    continue
                dx, dy = px - s_pos[1], py - s_pos[2]
                s_dmg, s_sq = self.snipe_specs[slot]
                if (max(abs(dx), abs(dy)) == 1) if s_sq else (abs(dx) + abs(dy) == 1):
                    if not immune:
                        base_d += s_dmg
                    if triggered_snipes is None:
                        triggered_snipes = []
                    triggered_snipes.append((slot, s_pos, dx, dy))
        hp_after = cur_hp - base_d
        if hp_after <= 0:
            return 0, snipe_pos
        if self.pincer_cells and pos in self.pincer_cells and hp_after > 1 and not immune:
            active_m = None
            for i1, i2 in self.pincer_cells[pos]:
                if not (done & ((1 << i1) | (1 << i2))):
                    if active_m is None:
                        active_m = []
                    active_m.append(i1)
            if active_m is not None:
                val = (hp_after + (1 if self.between_ceil else 0)) // 2
                if self.between_max and state is not None:
                    hat = getattr(state, "hatred", 0)
                    for m_idx in active_m:
                        edmg = self.battle_loss(
                            self.effective_enemy(m_idx, done),
                            state.attack, state.defense, state.ward,
                            hero_hp=cur_hp, hatred=hat,
                        )
                        if edmg is not None and edmg < val:
                            val = edmg
                if val > 0:
                    hp_after -= val
        if triggered_snipes is not None:
            ret_done = done if done_for_retreat is None else done_for_retreat
            new_snipe = list(snipe_pos)
            occ_snipes = {
                p for k2, p in enumerate(snipe_pos)
                if p is not None and not (done & (1 << self.snipe_indices[k2]))
            }
            gate_closed = (ret_done & self.sentries) != self.sentries
            for slot, (sfn, sx, sy), dx, dy in triggered_snipes:
                rpos = (sfn, sx - dx, sy - dy)
                if rpos not in self.cells or rpos in self.snipe_static_blocks or rpos in occ_snipes:
                    continue
                if gate_closed and rpos == self.gate_at:
                    continue
                creq = self.cell_prereqs.get(rpos)
                if creq and (ret_done & creq) != creq:
                    continue
                if any(
                    not (ret_done & (1 << ns_ev))
                    and not (self.event_forbid_prereqs.get(ns_ev, 0) & ret_done)
                    and (
                        ns_ev not in self.deferred_spawn_prereqs
                        or (ret_done & self.deferred_spawn_prereqs[ns_ev]) == self.deferred_spawn_prereqs[ns_ev]
                    )
                    for ns_ev in self.non_snipe_events_at.get(rpos, ())
                ):
                    continue
                if self.snipe_check_move and ((sfn, sx, sy), rpos) in self.blocked_moves:
                    continue
                new_snipe[slot] = rpos
            snipe_pos = tuple(new_snipe)
        return hp_after, snipe_pos

    def state_contacts(self, state, *, need_moves=False, max_pops=60, max_pushes=2):
        """Max-surviving-HP walk search under dynamic pincer & snipe state."""
        if not need_moves and getattr(self, "uses_s2_spatial", False) and not self.uses_temp_cell_locks and not self.uses_any_blocked and not self.event_forbid_prereqs:
            return s2_fast_state_contacts(
                self, state, max_pops=max_pops, max_pushes=max_pushes
            )
        done = state.done
        snipe0 = getattr(state, "snipe_pos", ()) if self.uses_snipe_state else ()
        hp0 = state.hp
        gate_closed = (done & self.sentries) != self.sentries

        if need_moves:
            start_key = (state.at, snipe0)
            best_cell = {start_key: (-hp0, 0, 0)}
            parents = {start_key: None}
            best_contacts = {}
            contact_rank = {}
            pq = [(-hp0, 0, 0, state.at, snipe0)]
            pops = 0
            while pq:
                neg_hp, pushes, steps, at, cur_snipe = heapq.heappop(pq)
                ckey = (at, cur_snipe)
                if (neg_hp, pushes, steps) > best_cell[ckey]:
                    continue
                pops += 1
                if cur_snipe != snipe0 and pops > 900:
                    continue
                cur_hp = -neg_hp
                live_snipes = (
                    {
                        s_p: self.snipe_indices[slot]
                        for slot, s_p in enumerate(cur_snipe)
                        if s_p is not None and s_p[0] == at[0] and not (done & (1 << self.snipe_indices[slot]))
                    }
                    if self.uses_snipe_state and cur_snipe
                    else {}
                )
                for target, direction in self.neighbors[at]:
                    s_idx = live_snipes.get(target)
                    if s_idx is not None:
                        rk = (neg_hp, pushes, at, cur_snipe)
                        prev_rk = contact_rank.get(s_idx)
                        if prev_rk is None or rk < prev_rk:
                            contact_rank[s_idx] = rk
                            best_contacts[s_idx] = (ckey, at, direction, hp0 - cur_hp, cur_snipe, target)
                        continue
                    ns_list = self.non_snipe_events_at.get(target)
                    if ns_list:
                        active_ns = False
                        for ns_idx in ns_list:
                            if not (done & (1 << ns_idx)):
                                fmask = self.event_forbid_prereqs.get(ns_idx)
                                if fmask and (done & fmask):
                                    continue
                                dreq = self.deferred_spawn_prereqs.get(ns_idx)
                                if not dreq or (done & dreq) == dreq:
                                    rk = (neg_hp, pushes, at, cur_snipe)
                                    prev_rk = contact_rank.get(ns_idx)
                                    if prev_rk is None or rk < prev_rk:
                                        contact_rank[ns_idx] = rk
                                        best_contacts[ns_idx] = (ckey, at, direction, hp0 - cur_hp, cur_snipe, target)
                                    active_ns = True
                        if active_ns:
                            continue
                    if target not in self.cells or (gate_closed and target == self.gate_at):
                        continue
                    creq = self.cell_prereqs.get(target)
                    if creq and (done & creq) != creq:
                        continue
                    if self.uses_temp_cell_locks and self._is_temp_locked(target, done):
                        continue
                    nhp, next_snipe = self._apply_check_block(target, done, cur_snipe, cur_hp, state=state)
                    if nhp <= 0:
                        continue
                    npushes = pushes + (1 if next_snipe != cur_snipe else 0)
                    if npushes > 3:
                        continue
                    landing = self.portals.get(target, target)
                    if landing not in self.cells:
                        continue
                    nkey = (landing, next_snipe)
                    nrk = (-nhp, npushes, steps + 1)
                    if nrk < best_cell.get(nkey, (1, 99, 10**9)):
                        best_cell[nkey] = nrk
                        parents[nkey] = (ckey, direction, target, landing)
                        heapq.heappush(pq, (nrk[0], nrk[1], nrk[2], landing, next_snipe))
                if self.fly_edges and at in self.fly_edges:
                    for landing, f_req, f_any in self.fly_edges[at]:
                        if f_req and (done & f_req) != f_req:
                            continue
                        if f_any and (done & f_any) == 0:
                            continue
                        if landing not in self.cells:
                            continue
                        nkey = (landing, cur_snipe)
                        nrk = (neg_hp, pushes, steps + 1)
                        if nrk < best_cell.get(nkey, (1, 99, 10**9)):
                            best_cell[nkey] = nrk
                            parents[nkey] = (ckey, "fly", landing, landing)
                            heapq.heappush(pq, (nrk[0], nrk[1], nrk[2], landing, cur_snipe))
            out = {}
            for idx, (ckey, orig, direction, wloss, arr_snipe, live_t) in best_contacts.items():
                moves = []
                cur_k = ckey
                while parents[cur_k] is not None:
                    prev_k, d_step, stepped, arrived = parents[cur_k]
                    moves.append({"方向": d_step, "踏入": stepped, "抵达": arrived})
                    cur_k = prev_k
                moves.reverse()
                out[idx] = (orig, direction, wloss, arr_snipe, live_t, moves)
            return out

        start_grp = self.parts[state.at]
        has_break_tools = bool(
            self.breakable_mask
            and any(
                sl < len(getattr(state, "tools", ())) and state.tools[sl] > 0
                for sl, sp in self.spatial_tool_by_slot.items()
                if getattr(sp, "scope", None) is not None
            )
        )
        sc_key = (
            (done, start_grp, snipe0, hp0, state.attack, state.defense, state.ward, getattr(state, "hatred", 0), max_pops, max_pushes, has_break_tools)
            if self.between_max
            else (done, start_grp, snipe0, hp0, max_pops, max_pushes, has_break_tools)
        )
        cached_sc = self._state_contacts_cache.get(sc_key)
        if cached_sc is not None:
            return cached_sc

        base_blk_box = [None]
        dw_mask_cache = self._dw_mask_cache
        safe_comp_cache = self._safe_comp_cache
        uses_sn = self.uses_snipe_state

        def _get_masks(csnipe):
            m = mask_cache.get(csnipe)
            if m is not None:
                return m
            dk = (done, csnipe) if uses_sn else done
            m = dw_mask_cache.get(dk)
            if m is None:
                bb = base_blk_box[0]
                if bb is None:
                    bb = self._ns_block_all
                    d_tmp = done | self._forbid_vanished_mask(done) if self.event_forbid_prereqs else done
                    for tbl in self._ns_block_tables:
                        if not d_tmp:
                            break
                        bb &= ~tbl[d_tmp & 255]
                        d_tmp >>= 8
                    for bit, req in self._ns_extra_blocked:
                        if (done & req) != req:
                            bb |= bit
                    if self.temp_lock_group_rules:
                        bb |= self._temp_locked_group_mask(done)
                    if self.blocked_any:
                        bb |= self._any_blocked_group_mask(done)
                    base_blk_box[0] = bb
                blk = bb
                if uses_sn and csnipe:
                    for slot, s_p in enumerate(csnipe):
                        if s_p is not None and not (done & (1 << self.snipe_indices[slot])):
                            blk |= 1 << self.parts[s_p]
                ahaz = self.active_hazard_group_mask(done, csnipe)
                m = (blk, ahaz)
                if len(dw_mask_cache) >= 16384:
                    dw_mask_cache.clear()
                dw_mask_cache[dk] = m
            mask_cache[csnipe] = m
            return m

        best_grp = {}
        best_contacts = {}
        contact_rank = {}
        pq = []
        mask_cache = {}
        sfg_mask = self.snipe_floor_group_mask
        ns_contacts = self.non_snipe_contacts
        dw_edges = self.dynamic_walk_edges
        edges = self.edges

        def _ingest_safe_comp(seed_grp, cur_hp, pushes, csnipe):
            blk, ahaz = _get_masks(csnipe)
            stop_mask = blk | ahaz
            sck = (stop_mask, seed_grp)
            cvis = safe_comp_cache.get(sck)
            if cvis is None:
                cvis = 0
                fr = 1 << seed_grp
                while fr:
                    b = fr & -fr
                    fr ^= b
                    cvis |= b
                    fr |= edges[b.bit_length() - 1] & ~(stop_mask | cvis)
                if len(safe_comp_cache) >= 32768:
                    safe_comp_cache.clear()
                safe_comp_cache[sck] = cvis
            neg_hp = -cur_hp
            newly = 0
            tmp = cvis
            while tmp:
                gb = tmp & -tmp
                tmp ^= gb
                g = gb.bit_length() - 1
                gkey = (g, csnipe) if self.uses_snipe_state else g
                if (neg_hp, pushes) < best_grp.get(gkey, (1, 99)):
                    best_grp[gkey] = (neg_hp, pushes)
                    newly |= gb
            if not newly:
                return
            live_snipes = (
                {
                    s_p: self.snipe_indices[slot]
                    for slot, s_p in enumerate(csnipe)
                    if s_p is not None and not (done & (1 << self.snipe_indices[slot]))
                }
                if (self.uses_snipe_state and csnipe and (newly & sfg_mask))
                else None
            )
            wloss = hp0 - cur_hp
            tmp = newly
            while tmp:
                gb = tmp & -tmp
                tmp ^= gb
                g = gb.bit_length() - 1
                bmask_skip = 0 if has_break_tools else self.breakable_mask
                for ns_idx, ns_bit, orig_pos in ns_contacts[g]:
                    if (done & ns_bit) or (bmask_skip & ns_bit):
                        continue
                    dreq = self.deferred_spawn_prereqs.get(ns_idx)
                    if dreq and (done & dreq) != dreq:
                        continue
                    rk = (neg_hp, pushes, orig_pos, csnipe)
                    prev_rk = contact_rank.get(ns_idx)
                    if prev_rk is None or rk < prev_rk:
                        contact_rank[ns_idx] = rk
                        best_contacts[ns_idx] = (orig_pos, wloss, csnipe)
                if live_snipes is not None and (gb & sfg_mask):
                    for pos_g in self.groups[g]:
                        for target, _ in self.neighbors[pos_g]:
                            s_idx = live_snipes.get(target)
                            if s_idx is not None:
                                rk = (neg_hp, pushes, pos_g, csnipe)
                                prev_rk = contact_rank.get(s_idx)
                                if prev_rk is None or rk < prev_rk:
                                    contact_rank[s_idx] = rk
                                    best_contacts[s_idx] = (pos_g, wloss, csnipe)
                for target_gid, dest_gid, charged in dw_edges[g]:
                    if charged is None:
                        if blk & (1 << dest_gid):
                            continue
                        nhp, next_snipe, npushes = cur_hp, csnipe, pushes
                    else:
                        tbit = 1 << target_gid
                        if blk & tbit:
                            continue
                        if not (ahaz & tbit):
                            if cvis & (1 << dest_gid):
                                continue
                            nhp, next_snipe, npushes = cur_hp, csnipe, pushes
                        else:
                            nhp, next_snipe = self._apply_check_block(charged, done, csnipe, cur_hp, state=state)
                            if nhp <= 0:
                                continue
                            npushes = pushes + (1 if next_snipe != csnipe else 0)
                            if npushes > max_pushes:
                                continue
                    dkey = (dest_gid, next_snipe) if self.uses_snipe_state else dest_gid
                    if (-nhp, npushes) < best_grp.get(dkey, (1, 99)):
                        heapq.heappush(pq, (-nhp, npushes, dest_gid, next_snipe))

        _ingest_safe_comp(start_grp, hp0, 0, snipe0)
        pops = 0
        while pq:
            neg_hp, pushes, grp, csnipe = heapq.heappop(pq)
            gkey_pop = (grp, csnipe) if self.uses_snipe_state else grp
            if (neg_hp, pushes) >= best_grp.get(gkey_pop, (1, 99)):
                continue
            pops += 1
            if csnipe != snipe0 and pops > max_pops:
                continue
            _ingest_safe_comp(grp, -neg_hp, pushes, csnipe)
        if len(self._state_contacts_cache) >= 16384:
            self._state_contacts_cache.clear()
        self._state_contacts_cache[sc_key] = best_contacts
        return best_contacts

    def _compute_zero_hazard_vis_by_group(self, done, start_grp):
        blocked = self.active_hazard_group_mask(done)
        for bit, required in self.blocked:
            if (done & required) != required:
                blocked |= bit
        if self.temp_lock_group_rules:
            blocked |= self._temp_locked_group_mask(done)
        if self.blocked_any:
            blocked |= self._any_blocked_group_mask(done)
        visited = 0
        frontier = 1 << start_grp
        while frontier:
            bit = frontier & -frontier
            frontier ^= bit
            visited |= bit
            group = bit.bit_length() - 1
            frontier |= self.edges[group] & ~(blocked | visited)
        return visited

    def zero_hazard_vis(self, done, start):
        """Bitmask of open groups reachable from start with 0 walk damage."""
        start_grp = self.parts[start]
        if self._zero_hazard_vis_cache is not None:
            return self._zero_hazard_vis_cache(done, start_grp)
        return self._compute_zero_hazard_vis_by_group(done, start_grp)

    def _compute_hazard_contacts_by_group(self, done, start_grp):
        blocked = 0
        for bit, required in self.blocked:
            if (done & required) != required:
                blocked |= bit
        if self.temp_lock_group_rules:
            blocked |= self._temp_locked_group_mask(done)
        if self.blocked_any:
            blocked |= self._any_blocked_group_mask(done)
        if not self.cell_hazards:
            visited = 0
            frontier = 1 << start_grp
            contacts = {}
            dist_grp = {}
            while frontier:
                bit = frontier & -frontier
                frontier ^= bit
                visited |= bit
                grp = bit.bit_length() - 1
                dist_grp[grp] = 0
                frontier |= self.edges[grp] & ~(blocked | visited)
                for idx, pos in self.contacts[grp].items():
                    if not (done & (1 << idx)) and idx not in contacts:
                        contacts[idx] = (pos, 0)
            return contacts, dist_grp

        dist_grp = {start_grp: 0}
        pq = [(0, start_grp)]
        while pq:
            cost, grp = heapq.heappop(pq)
            if cost > dist_grp[grp]:
                continue
            for dest_gid, charged in self.hazard_edges[grp]:
                if blocked & (1 << dest_gid):
                    continue
                step_dmg = self.cell_damage(charged, done) if charged is not None else 0
                ncost = cost + step_dmg
                if ncost < dist_grp.get(dest_gid, 10**12):
                    dist_grp[dest_gid] = ncost
                    heapq.heappush(pq, (ncost, dest_gid))

        best_contacts = {}
        for grp, cost in dist_grp.items():
            for idx, pos in self.contacts[grp].items():
                if done & (1 << idx):
                    continue
                prev = best_contacts.get(idx)
                if prev is None or cost < prev[1]:
                    best_contacts[idx] = (pos, cost)
        return best_contacts, dist_grp

    def hazard_contacts(self, done, start):
        """Return ({event_idx: (min_dmg_origin, min_walk_loss)}, {group_id: min_walk_loss})."""
        start_grp = self.parts[start]
        if self._hazard_contacts_cache is not None:
            return self._hazard_contacts_cache(done, start_grp)
        return self._compute_hazard_contacts_by_group(done, start_grp)

    def shop_contact_cost(self, done, start, shop_idx):
        """Return (origin, min_walk_loss) to reach shop_idx from start under done, or None."""
        req = self.shop_unlock_mask.get(shop_idx, 0)
        if req and (done & req) != req:
            return None
        shop = self.shops[shop_idx]
        _, dist_grp = self.hazard_contacts(done, start)
        if shop.remote:
            rfloors = shop.remote_floors
            if rfloors is None:
                return start, 0
            if start[0] in rfloors:
                return start, 0
            best = None
            for grp, cost in dist_grp.items():
                g_cells = self.groups[grp]
                if g_cells and g_cells[0][0] in rfloors:
                    if best is None or cost < best[1]:
                        best = (g_cells[0], cost)
            return best
        best = None
        for grp, cost in dist_grp.items():
            pos = self.shop_contacts[grp].get(shop_idx)
            if pos is not None and (best is None or cost < best[1]):
                best = (pos, cost)
        return best

    def effective_enemy(self, index, done):
        """Return effective enemy tuple for event index after applying triggered mutations."""
        val = self.events[index].value
        muts = self.enemy_mutations.get(index)
        if muts:
            for trig_bit, new_val in muts:
                if done & trig_bit:
                    val = new_val
        cmuts = self.conditional_enemy_mutations.get(index)
        if cmuts:
            for req_m, forbid_m, new_val in cmuts:
                if (done & req_m) == req_m and (done & forbid_m) == 0:
                    val = new_val
        return val

    def battle_loss(self, enemy, attack, defense, ward, hero_hp=0, hatred=0):
        """Compute HP loss for 7-, 8-, 9-, or 10-tuple static enemy templates."""
        eff_ward = ward if self.use_ward else 0
        has_hp_dep = _has_hp_trait(enemy)
        has_hat_dep = _has_hatred_trait(enemy)
        cache = self._loss_cache
        cache_key = None
        is_tuple = type(enemy) is tuple or isinstance(enemy, tuple)
        if cache is not None and is_tuple:
            if has_hp_dep or has_hat_dep:
                cache_key = (
                    enemy, attack, defense, eff_ward, self.difficulty,
                    hero_hp if has_hp_dep else 0,
                    hatred if has_hat_dep else 0,
                )
            else:
                cache_key = (enemy, attack, defense, eff_ward, self.difficulty)
            cached = cache.get(cache_key, _MISS)
            if cached is not _MISS:
                return cached

        if (
            _FAST_BATTLE_LOSS is not None
            and is_tuple
            and (len(enemy) <= 9 or not enemy[9] or len(enemy[9]) <= 4)
        ):
            loss = _FAST_BATTLE_LOSS(enemy, attack, defense, eff_ward, self.difficulty)
            if cache_key is not None:
                if len(cache) >= 65536:
                    cache.clear()
                cache[cache_key] = loss
            return loss

        if len(enemy) >= 8:
            hp, enemy_attack, enemy_defense, _, first, magic, hits, solid_gap = enemy[:8]
            extra = enemy[9] if len(enemy) > 9 else None
        else:
            hp, enemy_attack, enemy_defense, _, first, magic, hits = enemy
            solid_gap = 0
            extra = None

        strike = attack - enemy_defense
        if strike <= 0:
            if cache_key is not None:
                if len(cache) >= 65536:
                    cache.clear()
                cache[cache_key] = None
            return None
        if solid_gap > 0 and strike > solid_gap:
            strike = solid_gap

        if self.difficulty == "easy":
            strike = int(strike * 1.12)
            eff_ward = eff_ward + (eff_ward // 2)

        if isinstance(magic, bool):
            def_eff = 0 if magic else defense
        else:
            def_eff = defense - int(defense * float(magic))

        break_dmg = counter_flat = counter_atk = purge_dmg = fixed_dmg = vamp_dmg = 0
        counter_mode = 0
        vamp_add = False
        has_hatred = False
        self_destruct = False
        if extra:
            n_ex = len(extra)
            if n_ex >= 9:
                (
                    break_armor, counter_ratio, counter_mode, purge_ratio,
                    fixed_dmg, vamp_ratio, vamp_add, has_hatred, self_destruct,
                ) = extra[:9]
                if vamp_ratio and hero_hp > 0:
                    vamp_dmg = int(hero_hp * vamp_ratio)
            elif n_ex >= 8:
                (
                    break_armor, counter_ratio, counter_mode, purge_ratio,
                    fixed_dmg, vamp_ratio, vamp_add, has_hatred,
                ) = extra[:8]
                if vamp_ratio and hero_hp > 0:
                    vamp_dmg = int(hero_hp * vamp_ratio)
            elif n_ex >= 7:
                break_armor, counter_ratio, counter_mode, purge_ratio, fixed_dmg, vamp_ratio, vamp_add = extra[:7]
                if vamp_ratio and hero_hp > 0:
                    vamp_dmg = int(hero_hp * vamp_ratio)
            elif n_ex >= 6:
                break_armor, counter_ratio, counter_mode, purge_ratio, fixed_dmg, vamp_ratio = extra[:6]
                if vamp_ratio and hero_hp > 0:
                    vamp_dmg = int(hero_hp * vamp_ratio)
            elif n_ex >= 5:
                break_armor, counter_ratio, counter_mode, purge_ratio, fixed_dmg = extra[:5]
            else:
                break_armor, counter_ratio, counter_mode, purge_ratio = extra
            if break_armor:
                break_dmg = int(defense * break_armor)
            if counter_ratio and counter_mode == 2:
                counter_atk = int(attack * counter_ratio)
            elif counter_ratio and counter_mode in (1, 3):
                counter_flat = int(attack * counter_ratio)
            if purge_ratio and eff_ward > 0:
                purge_dmg = int(eff_ward * purge_ratio)

        retaliation = max(0, enemy_attack + counter_atk - def_eff)
        eff_hp = hp + vamp_dmg if vamp_add else hp
        hero_turns = (eff_hp - 1) // strike + 1
        hits_taken = hero_turns - 1 + first
        counter_turns = hero_turns if counter_mode == 3 else (hits_taken + 1)
        extra_dmg = break_dmg + purge_dmg + vamp_dmg + (counter_flat * counter_turns if counter_flat else 0)
        loss = (
            max(0, hits_taken * hits * retaliation + extra_dmg - eff_ward)
            + fixed_dmg
            + (hatred if has_hatred else 0)
        )
        if self.difficulty == "normal":
            loss = int(loss * 0.96)
        elif self.difficulty == "easy":
            loss = int(loss * 0.90)
        if self_destruct and hero_hp > 0 and loss < hero_hp:
            loss = hero_hp - 1
        if cache_key is not None:
            if len(cache) >= 65536:
                cache.clear()
            cache[cache_key] = loss
        return loss

    def reach_with_costs(self, done, start):
        """Oriented walk + portal search returning (contacts, parents, dist_by_cell)."""
        if not self.cell_hazards:
            contacts, parents = self._reach_bfs(done, start)
            return contacts, parents, {c: 0 for c in parents}
        parents = {start: None}
        best_dist = {start: (0, 0)}
        contacts = {}
        contact_rank = {}
        pq = [(0, 0, start)]
        gate_closed = (done & self.sentries) != self.sentries
        while pq:
            cost, steps, at = heapq.heappop(pq)
            if (cost, steps) > best_dist[at]:
                continue
            for target, direction in self.neighbors[at]:
                ev_list = self.events_at.get(target)
                if ev_list:
                    active_ev = False
                    for index in ev_list:
                        if not (done & (1 << index)):
                            fmask = self.event_forbid_prereqs.get(index)
                            if fmask and (done & fmask):
                                continue
                            dreq = self.deferred_spawn_prereqs.get(index)
                            if not dreq or (done & dreq) == dreq:
                                rk = (cost, steps)
                                if index not in contact_rank or rk < contact_rank[index]:
                                    contact_rank[index] = rk
                                    contacts[index] = (at, direction)
                                active_ev = True
                    if active_ev:
                        continue
                if target not in self.cells or (gate_closed and target == self.gate_at):
                    continue
                cell_req = self.cell_prereqs.get(target)
                if cell_req and (done & cell_req) != cell_req:
                    continue
                if self.uses_temp_cell_locks and self._is_temp_locked(target, done):
                    continue
                step_dmg = self.cell_damage(target, done)
                landing = self.portals.get(target, target)
                if landing not in self.cells:
                    continue
                nrk = (cost + step_dmg, steps + 1)
                if nrk < best_dist.get(landing, (10**12, 10**12)):
                    best_dist[landing] = nrk
                    parents[landing] = at, direction, target
                    heapq.heappush(pq, (nrk[0], nrk[1], landing))
            if self.fly_edges and at in self.fly_edges:
                for landing, f_req, f_any in self.fly_edges[at]:
                    if f_req and (done & f_req) != f_req:
                        continue
                    if f_any and (done & f_any) == 0:
                        continue
                    if landing not in self.cells:
                        continue
                    nrk = (cost, steps + 1)
                    if nrk < best_dist.get(landing, (10**12, 10**12)):
                        best_dist[landing] = nrk
                        parents[landing] = at, "fly", landing
                        heapq.heappush(pq, (nrk[0], nrk[1], landing))
        return contacts, parents, {c: rk[0] for c, rk in best_dist.items()}

    def _forbid_vanished_mask(self, done):
        ef = self.event_forbid_prereqs
        if not ef:
            return 0
        m = 0
        for idx, fmask in ef.items():
            if done & fmask:
                m |= 1 << idx
        return m

    def _reach_bfs(self, done, start):
        parents = {start: None}
        contacts = {}
        queue = deque([start])
        gate_closed = (done & self.sentries) != self.sentries
        while queue:
            at = queue.popleft()
            for target, direction in self.neighbors[at]:
                ev_list = self.events_at.get(target)
                if ev_list:
                    active_ev = False
                    for index in ev_list:
                        if not (done & (1 << index)):
                            fmask = self.event_forbid_prereqs.get(index)
                            if fmask and (done & fmask):
                                continue
                            dreq = self.deferred_spawn_prereqs.get(index)
                            if not dreq or (done & dreq) == dreq:
                                contacts.setdefault(index, (at, direction))
                                active_ev = True
                    if active_ev:
                        continue
                if target not in self.cells or (gate_closed and target == self.gate_at):
                    continue
                cell_req = self.cell_prereqs.get(target)
                if cell_req and (done & cell_req) != cell_req:
                    continue
                if self.uses_temp_cell_locks and self._is_temp_locked(target, done):
                    continue
                landing = self.portals.get(target, target)
                if landing not in parents and landing in self.cells:
                    parents[landing] = at, direction, target
                    queue.append(landing)
            if self.fly_edges and at in self.fly_edges:
                for landing, f_req, f_any in self.fly_edges[at]:
                    if f_req and (done & f_req) != f_req:
                        continue
                    if f_any and (done & f_any) == 0:
                        continue
                    if landing not in parents and landing in self.cells:
                        parents[landing] = at, "fly", landing
                        queue.append(landing)
        return contacts, parents

    def reach(self, done, start):
        """Oriented walk + portal search returning ({event_idx: (origin, dir)}, parents)."""
        if not self.cell_hazards:
            return self._reach_bfs(done, start)
        contacts, parents, _ = self.reach_with_costs(done, start)
        return contacts, parents

    def _compute_neighborhood(self, done, start):
        blocked = 0
        for bit, required in self.blocked:
            if (done & required) != required:
                blocked |= bit
        if self.temp_lock_group_rules:
            blocked |= self._temp_locked_group_mask(done)
        if self.blocked_any:
            blocked |= self._any_blocked_group_mask(done)
        visited = 0
        frontier = 1 << self.parts[start]
        contacts = {}
        while frontier:
            bit = frontier & -frontier
            frontier ^= bit
            visited |= bit
            group = bit.bit_length() - 1
            frontier |= self.edges[group] & ~(blocked | visited)
            contacts.update(self.contacts[group])
        return tuple((i, p) for i, p in contacts.items() if not (done & (1 << i))), visited

    def neighborhood(self, done, start):
        return self._neighborhood_cache(done, start)

    def available(self, done, start):
        return self.neighborhood(done, start)[0]

    def resolve(self, state, index, origin, walk_loss=0, choice_idx=None, snipe_pos=None):
        """Apply single interaction event at index from contact origin; return new State or None."""
        if walk_loss < 0 or state.hp - walk_loss <= 0:
            return None
        event_prereqs = self.event_prereqs
        if event_prereqs:
            prereq = event_prereqs.get(index)
            if prereq and (state.done & prereq) != prereq:
                return None
        event_forbid = self.event_forbid_prereqs
        if event_forbid:
            fmask = event_forbid.get(index)
            if fmask and (state.done & fmask):
                return None
        event = self.events[index]
        value = event.value
        kind = event.kind
        ebit = 1 << index
        is_ir = type(state) is IRState or isinstance(state, IRState)
        cur_snipe = (
            (state.snipe_pos if is_ir else getattr(state, "snipe_pos", ()))
            if snipe_pos is None
            else snipe_pos
        )
        hatred = state.hatred if is_ir else getattr(state, "hatred", 0)
        at, hp, keys = origin, state.hp - walk_loss, state.keys
        if self.step_into_trigger_mask & ebit:
            if self.uses_dynamic_walk:
                hp, cur_snipe = self._apply_check_block(event.at, state.done, cur_snipe, hp, state=state)
            else:
                hp -= self.cell_damage(event.at, state.done)
            if hp <= 0:
                return None
            at = self.portals.get(event.at, event.at)
        attack, defense, ward, xp, rank = state.attack, state.defense, state.ward, state.xp, state.rank
        gold_gain = 0
        lp = state.lp if is_ir else getattr(state, "lp", 0)
        equips = state.equips if is_ir else getattr(state, "equips", ())
        bombs = state.bombs if is_ir else getattr(state, "bombs", 0)
        wands = state.wands if is_ir else getattr(state, "wands", 0)
        tools = state.tools if is_ir else getattr(state, "tools", ())
        is_boss = event.at == self.boss_at

        if kind == "goal":
            if is_boss:
                if (state.done & self.required) != self.required:
                    return None
                if self.win_wand_bonus > 0 and wands > 0:
                    hp += wands * self.win_wand_bonus
                at = self.exit_at
                if self._zero_keys_on_exit:
                    keys = (0, 0, 0) + keys[3:]
        elif kind == "monster":
            if is_boss and (state.done & self.required) != self.required:
                return None
            if self.enemy_mutations or self.conditional_enemy_mutations:
                value = self.effective_enemy(index, state.done)
            need_hp_arg = _has_hp_trait(value)
            need_hat_arg = _has_hatred_trait(value)
            eff_attack = attack
            if self.uses_cross_state:
                for r_imask, r_tmask in self.atk_double_rules:
                    if (state.done & r_imask) and (ebit & r_tmask):
                        eff_attack *= 2
            loss = (
                self.battle_loss(
                    value, eff_attack, defense, ward,
                    hero_hp=hp if need_hp_arg else 0,
                    hatred=hatred if need_hat_arg else 0,
                )
                if (need_hp_arg or need_hat_arg)
                else self.battle_loss(value, eff_attack, defense, ward)
            )
            if loss is None or loss >= hp:
                return None
            hp -= loss
            if self.uses_hatred_state:
                if need_hat_arg and self.hatred_halve:
                    hatred //= 2
                hatred += self.hatred_step
            if self.uses_snipe_state and index in self.snipe_slot_by_idx:
                sn_list = list(cur_snipe)
                sn_list[self.snipe_slot_by_idx[index]] = None
                cur_snipe = tuple(sn_list)
            xp += value[3]
            if len(value) > 8:
                gold_gain = value[8]
            growth = self.growth
            if growth:
                n_growth = len(growth)
                while rank < n_growth:
                    threshold, a, d, m = growth[rank]
                    if xp < threshold:
                        break
                    xp -= threshold
                    rank += 1
                    attack += a
                    defense += d
                    ward += m
            if self.battle_choices and index in self.battle_choices:
                opts = self.battle_choices[index]
                c_i = 0 if choice_idx is None else choice_idx
                if type(c_i) is not int or not (0 <= c_i < len(opts)):
                    return None
                dh, da, dd, dw = opts[c_i]
                hp += dh
                if hp <= 0:
                    return None
                attack += da
                defense += dd
                if self.use_ward:
                    ward += dw
            if is_boss:
                if self.win_wand_bonus > 0 and wands > 0:
                    hp += wands * self.win_wand_bonus
                at = self.exit_at
                if self._zero_keys_on_exit:
                    keys = (0, 0, 0) + keys[3:]
        elif kind == "stat":
            pairs = (value,) if type(value[0]) is int or isinstance(value[0], int) else value
            for stat, gain in pairs:
                if stat == 2:
                    attack += gain
                elif stat == 3:
                    defense += gain
                elif stat == 5:
                    ward += gain
                else:
                    raise ValueError(f"Unsupported stat {stat}")
        elif kind == "hp":
            hp += value
        elif kind == "gold":
            gold_gain = int(value)
        elif kind == "lp":
            if state.done & (1 << index):
                return None
            lp += value
        elif kind == "toll":
            cur_gold = state.gold if is_ir else getattr(state, "gold", 0)
            if state.done & (1 << index) or cur_gold < value:
                return None
            gold_gain = -value
        elif kind == "key":
            key_list = list(keys)
            for color_idx, qty in _key_pairs(value):
                key_list[color_idx] += qty
            keys = tuple(key_list)
        elif kind == "door":
            if not keys[value]:
                return None
            keys = keys[:value] + (keys[value] - 1,) + keys[value + 1:]
        elif kind == "equip":
            slot, ea, ed, ew = value
            eff_ew = ew if self.use_ward else 0
            ca, cd, cw = equips[slot] if slot < len(equips) else (0, 0, 0)
            eff_cw = cw if self.use_ward else 0
            if ea >= ca and ed >= cd and eff_ew >= eff_cw and (ea > ca or ed > cd or eff_ew > eff_cw):
                attack += ea - ca
                defense += ed - cd
                ward += eff_ew - eff_cw
                eq_list = list(equips)
                if len(eq_list) <= slot:
                    eq_list.extend([(0, 0, 0)] * (slot + 1 - len(eq_list)))
                eq_list[slot] = (ea, ed, eff_ew)
                equips = tuple(eq_list)
        elif kind == "scale":
            hp_n, hp_d, atk_n, atk_d, def_n, def_d, ward_n, ward_d = value
            hp = (hp * hp_n) // hp_d
            if hp <= 0:
                return None
            attack = (attack * atk_n) // atk_d
            defense = (defense * def_n) // def_d
            if self.use_ward:
                ward = (ward * ward_n) // ward_d
        elif kind == "trade":
            currency, cost, dh, da, dd, dw, keys_delta = value[:7]
            tools_delta = self.trade_tool_deltas.get(event.at, ()) or (value[7] if len(value) > 7 else ())
            if currency == "gold":
                cur_gold = state.gold if is_ir else getattr(state, "gold", 0)
                if cur_gold < cost:
                    return None
                gold_gain = -cost
            elif currency == "xp":
                if xp < cost:
                    return None
                xp -= cost
            elif currency == "lp":
                if lp < cost:
                    return None
                lp -= cost
            else:
                raise ValueError(f"Unsupported trade currency {currency!r}")
            hp += dh
            if hp <= 0:
                return None
            attack += da
            defense += dd
            if self.use_ward:
                ward += dw
            if keys_delta:
                kl = list(keys)
                for color_idx, qty in _key_pairs(keys_delta):
                    if kl[color_idx] + qty < 0:
                        return None
                    kl[color_idx] += qty
                keys = tuple(kl)
            if tools_delta:
                t_list = list(tools)
                for t_slot, t_qty in tools_delta:
                    if t_list[t_slot] + int(t_qty) < 0:
                        return None
                    t_list[t_slot] += int(t_qty)
                tools = tuple(t_list)
        elif kind == "bomb":
            if state.done & ebit:
                return None
            bombs += int(value)
        elif kind == "wand":
            if state.done & ebit:
                return None
            wands += int(value)
        elif kind == "tool":
            if state.done & ebit:
                return None
            t_slot, t_qty = value
            t_list = list(tools)
            t_list[t_slot] += int(t_qty)
            tools = tuple(t_list)
        elif kind == "stat_reset":
            nhp, natk, ndef, nward = value
            if nhp is not None:
                hp = int(nhp)
            if natk is not None:
                attack = int(natk)
            if ndef is not None:
                defense = int(ndef)
            if nward is not None and self.use_ward:
                ward = int(nward)
            if hp <= 0:
                return None
        elif kind == "pct_stat":
            atk_n, atk_d, def_n, def_d = value
            if atk_n:
                attack += int(math.floor((attack * atk_n) / atk_d + 0.5))
            if def_n:
                defense += int(math.floor((defense * def_n) / def_d + 0.5))
        elif kind == "gauntlet":
            cur_hp = hp
            for g_enemy in value:
                need_hp_g = _has_hp_trait(g_enemy)
                need_hat_g = _has_hatred_trait(g_enemy)
                g_loss = (
                    self.battle_loss(
                        g_enemy, attack, defense, ward,
                        hero_hp=cur_hp if need_hp_g else 0,
                        hatred=hatred if need_hat_g else 0,
                    )
                    if (need_hp_g or need_hat_g)
                    else self.battle_loss(g_enemy, attack, defense, ward)
                )
                if g_loss is None or g_loss >= cur_hp:
                    return None
                cur_hp -= g_loss
                if self.uses_hatred_state:
                    if need_hat_g and self.hatred_halve:
                        hatred //= 2
                    hatred += self.hatred_step
                xp += g_enemy[3]
                if len(g_enemy) > 8:
                    gold_gain += g_enemy[8]
            hp = cur_hp
        elif kind == "item":
            pass
        elif kind == "breakable":
            return None

        done_next = state.done | ebit
        if self.step_into_item_mask & ebit:
            if self.uses_dynamic_walk:
                hp, cur_snipe = self._apply_check_block(
                    event.at, state.done, cur_snipe, hp,
                    state=state, done_for_retreat=done_next,
                )
            else:
                hp -= self.cell_damage(event.at, state.done)
            if hp <= 0:
                return None
            if not is_boss:
                at = self.portals.get(event.at, event.at)
        if not is_boss and self.event_dests and index in self.event_dests:
            at = self.event_dests[index]

        if (
            self.uses_gold_state
            or self.uses_lp_state
            or self.uses_equip_state
            or self.uses_bomb_state
            or self.uses_wand_state
            or self.uses_hatred_state
            or self.uses_pincer_state
            or self.uses_snipe_state
            or self.uses_tool_state
            or is_ir
        ):
            return IRState(
                at,
                hp,
                attack,
                defense,
                ward,
                xp,
                rank,
                keys,
                done_next,
                gold=(state.gold if is_ir else getattr(state, "gold", 0)) + gold_gain,
                shop_counts=state.shop_counts if is_ir else getattr(state, "shop_counts", ()),
                lp=lp,
                equips=equips,
                bombs=bombs,
                wands=wands,
                hatred=hatred,
                snipe_pos=cur_snipe,
                tools=tools,
            )
        return State(at, hp, attack, defense, ward, xp, rank, keys, done_next)

    def resolve_wand(self, state, count, walk_loss=0, origin=None, snipe_pos=None):
        """Consume count >= 1 lifeWands in inventory to heal count * wand_heal HP."""
        if self.wand_heal <= 0 or walk_loss < 0 or state.hp - walk_loss <= 0:
            return None
        wands = getattr(state, "wands", 0)
        if type(count) is not int or count < 1 or count > wands:
            return None
        cur_snipe = getattr(state, "snipe_pos", ()) if snipe_pos is None else snipe_pos
        return IRState(
            state.at if origin is None else origin,
            state.hp - walk_loss + count * self.wand_heal,
            state.attack,
            state.defense,
            state.ward,
            state.xp,
            state.rank,
            state.keys,
            state.done,
            gold=getattr(state, "gold", 0),
            shop_counts=getattr(state, "shop_counts", ()),
            lp=getattr(state, "lp", 0),
            equips=getattr(state, "equips", ()),
            bombs=getattr(state, "bombs", 0),
            wands=wands - count,
            hatred=getattr(state, "hatred", 0),
            snipe_pos=cur_snipe,
            tools=getattr(state, "tools", ()),
        )

    def resolve_tool(self, state, slot, walk_loss=0, origin=None, snipe_pos=None):
        """Consume 1 one-time usable tool in inventory at slot and apply its static effect."""
        if not self.uses_tool_state or walk_loss < 0 or state.hp - walk_loss <= 0:
            return None
        if type(slot) is not int or not (0 <= slot < len(self.tool_defs)):
            return None
        tools = getattr(state, "tools", ())
        if slot >= len(tools) or tools[slot] < 1:
            return None
        _, _, hp_n, hp_d, dh, da, dd, dw = self.tool_defs[slot]
        if slot in self.tool_stat_hp:
            s_num, s_den, s_mul = self.tool_stat_hp[slot]
            dh += int(math.floor(((state.attack + state.defense) * s_num) / s_den + 0.5)) * s_mul
        new_hp = ((state.hp - walk_loss) * hp_n) // hp_d + dh
        if new_hp <= 0:
            return None
        new_ward = state.ward + (dw if self.use_ward else 0)
        new_tools = tools[:slot] + (tools[slot] - 1,) + tools[slot + 1:]
        cur_snipe = getattr(state, "snipe_pos", ()) if snipe_pos is None else snipe_pos
        return IRState(
            state.at if origin is None else origin,
            new_hp,
            state.attack + da,
            state.defense + dd,
            new_ward,
            state.xp,
            state.rank,
            state.keys,
            state.done,
            gold=getattr(state, "gold", 0),
            shop_counts=getattr(state, "shop_counts", ()),
            lp=getattr(state, "lp", 0),
            equips=getattr(state, "equips", ()),
            bombs=getattr(state, "bombs", 0),
            wands=getattr(state, "wands", 0),
            hatred=getattr(state, "hatred", 0),
            snipe_pos=cur_snipe,
            tools=new_tools,
        )

    def _monster_is_bombable(self, state, index):
        ebit = 1 << index
        if (state.done & ebit) or not (self.bombable_mask & ebit):
            return False
        req = self.event_prereqs.get(index, 0)
        if req and (state.done & req) != req:
            return False
        spec = self.bomb_spec
        if spec is not None and spec.pred == "hp_lt" and spec.hp_lt is not None:
            enemy_val = self.effective_enemy(index, state.done) if self.enemy_mutations else self.events[index].value
            if int(enemy_val[0]) >= spec.hp_lt:
                return False
        return True

    def resolve_bomb(self, state, index, origin, walk_loss=0, snipe_pos=None):
        """Use 1 bomb from origin to eliminate bombable monster(s) per BombSpec."""
        if walk_loss < 0 or state.hp - walk_loss <= 0:
            return None
        bombs = getattr(state, "bombs", 0)
        if bombs < 1:
            return None
        spec = self.bomb_spec
        is_adj4 = spec is not None and spec.scope == "ADJ_4"
        if is_adj4:
            targets = []
            fnum, ox, oy = origin
            for dx, dy, _ in DIRECTIONS:
                nb = (fnum, ox + dx, oy + dy)
                nb_idx = self.event_at.get(nb)
                if nb_idx is not None and self._monster_is_bombable(state, nb_idx):
                    targets.append(nb_idx)
            if not targets:
                return None
            if index is not None and index not in targets:
                return None
        else:
            if index is None or not self._monster_is_bombable(state, index):
                return None
            targets = [index]

        cur_snipe = getattr(state, "snipe_pos", ()) if snipe_pos is None else snipe_pos
        sn_list = list(cur_snipe) if self.uses_snipe_state else None
        cleared_mask = 0
        gold_gain = 0
        xp_gain = 0
        dest_at = origin
        for t_idx in targets:
            cleared_mask |= 1 << t_idx
            if sn_list is not None and t_idx in self.snipe_slot_by_idx:
                sn_list[self.snipe_slot_by_idx[t_idx]] = None
            if spec is not None and (spec.grant_gold or spec.grant_xp):
                ev_val = self.effective_enemy(t_idx, state.done) if self.enemy_mutations else self.events[t_idx].value
                if spec.grant_gold and len(ev_val) > 8:
                    gold_gain += int(ev_val[8])
                if spec.grant_xp and len(ev_val) > 3:
                    xp_gain += int(ev_val[3])
            if spec is not None and spec.run_after_battle and self.event_dests and t_idx in self.event_dests:
                dest_at = self.event_dests[t_idx]
        if sn_list is not None:
            cur_snipe = tuple(sn_list)

        new_hp = state.hp - walk_loss
        new_atk = state.attack
        new_def = state.defense
        new_ward = state.ward
        new_xp = state.xp + xp_gain
        new_rank = state.rank
        if xp_gain and self.growth:
            while new_rank < len(self.growth) and new_xp >= self.growth[new_rank][0]:
                need, datk, ddef, dward = self.growth[new_rank]
                new_xp -= need
                new_atk += datk
                new_def += ddef
                new_ward += dward
                new_rank += 1
        new_bombs = bombs if (spec is not None and spec.reusable) else (bombs - 1)
        return IRState(
            dest_at,
            new_hp,
            new_atk,
            new_def,
            new_ward,
            new_xp,
            new_rank,
            state.keys,
            state.done | cleared_mask,
            gold=getattr(state, "gold", 0) + gold_gain,
            shop_counts=getattr(state, "shop_counts", ()),
            lp=getattr(state, "lp", 0),
            equips=getattr(state, "equips", ()),
            bombs=new_bombs,
            wands=getattr(state, "wands", 0),
            hatred=getattr(state, "hatred", 0),
            snipe_pos=cur_snipe,
            tools=getattr(state, "tools", ()),
        )

    def resolve_break(self, state, slot, origin, target_idx=None, walk_loss=0, snipe_pos=None):
        """Use a BreakSpec spatial tool from origin to clear breakable tile(s)."""
        if walk_loss < 0 or state.hp - walk_loss <= 0:
            return None
        spec = self.spatial_tool_by_slot.get(slot)
        if not isinstance(spec, BreakSpec):
            return None
        tools = getattr(state, "tools", ())
        if slot >= len(tools) or tools[slot] < 1:
            return None
        fnum, ox, oy = origin
        if spec.scope == "FACING_1":
            if target_idx is None:
                return None
            ebit = 1 << target_idx
            if (state.done & ebit) or not (self.breakable_by_filter.get(spec.target_filter, 0) & ebit):
                return None
            ev_at = self.events[target_idx].at
            if ev_at[0] != fnum or abs(ev_at[1] - ox) + abs(ev_at[2] - oy) != 1:
                return None
            cleared_mask = ebit
        elif spec.scope == "ADJ_4":
            filt_mask = self.breakable_by_filter.get(spec.target_filter, 0) & ~state.done
            cleared_mask = 0
            for dx, dy, _ in DIRECTIONS:
                nb_idx = self.event_at.get((fnum, ox + dx, oy + dy))
                if nb_idx is not None and (filt_mask & (1 << nb_idx)):
                    cleared_mask |= 1 << nb_idx
            if not cleared_mask:
                return None
        elif spec.scope == "FLOOR_ALL":
            cleared_mask = self.breakable_by_floor_filter.get((fnum, spec.target_filter), 0) & ~state.done
            if not cleared_mask:
                return None
        else:
            return None
        new_tools = tools if spec.reusable else (tools[:slot] + (tools[slot] - 1,) + tools[slot + 1:])
        cur_snipe = getattr(state, "snipe_pos", ()) if snipe_pos is None else snipe_pos
        return IRState(
            origin,
            state.hp - walk_loss,
            state.attack,
            state.defense,
            state.ward,
            state.xp,
            state.rank,
            state.keys,
            state.done | cleared_mask,
            gold=getattr(state, "gold", 0),
            shop_counts=getattr(state, "shop_counts", ()),
            lp=getattr(state, "lp", 0),
            equips=getattr(state, "equips", ()),
            bombs=getattr(state, "bombs", 0),
            wands=getattr(state, "wands", 0),
            hatred=getattr(state, "hatred", 0),
            snipe_pos=cur_snipe,
            tools=new_tools,
        )

    def fly_destination(self, state, slot, origin):
        """Compute dynamically validated FlySpec landing coordinate or None."""
        spec = self.spatial_tool_by_slot.get(slot)
        if not isinstance(spec, FlySpec):
            return None
        tools = getattr(state, "tools", ())
        if slot >= len(tools) or tools[slot] < 1:
            return None
        fnum, ox, oy = origin
        dims = self.floor_dims.get(fnum)
        if dims is None:
            return None
        if spec.mode == "center":
            w, h = dims
            dest = (fnum, w - 1 - ox, h - 1 - oy)
        elif spec.mode == "up":
            fidx = fnum - 1
            if spec.max_floor_idx is not None and fidx > spec.max_floor_idx:
                return None
            if (fnum + 1) not in self.floor_dims:
                return None
            nw, nh = self.floor_dims[fnum + 1]
            if not (0 <= ox < nw and 0 <= oy < nh):
                return None
            dest = (fnum + 1, ox, oy)
        elif spec.mode == "down":
            fidx = fnum - 1
            if spec.min_floor_idx is not None and fidx < spec.min_floor_idx:
                return None
            if (fnum - 1) not in self.floor_dims:
                return None
            nw, nh = self.floor_dims[fnum - 1]
            if not (0 <= ox < nw and 0 <= oy < nh):
                return None
            dest = (fnum - 1, ox, oy)
        else:
            return None
        if dest == origin:
            return None
        if dest not in self.cells:
            return None
        if dest in self.fly_blocked_cells:
            if not (spec.allow_airwall and dest in self.airwall_cells):
                return None
        ev_idx = self.event_at.get(dest)
        if ev_idx is not None and not (state.done & (1 << ev_idx)):
            return None
        if self.gate_at is not None and dest == self.gate_at and (state.done & self.sentries) != self.sentries:
            return None
        cell_req = self.cell_prereqs.get(dest)
        if cell_req and (state.done & cell_req) != cell_req:
            return None
        return dest

    def jump_destination(self, state, slot, origin, direction):
        """Compute dynamically validated JumpSpec landing coordinate or None."""
        spec = self.spatial_tool_by_slot.get(slot)
        if not isinstance(spec, JumpSpec):
            return None
        tools = getattr(state, "tools", ())
        if slot >= len(tools) or tools[slot] < 1:
            return None
        fnum, ox, oy = origin
        dims = self.floor_dims.get(fnum)
        if dims is None:
            return None
        delta = {"up": (0, -1), "down": (0, 1), "left": (-1, 0), "right": (1, 0)}.get(direction)
        if delta is None:
            return None
        w, h = dims
        tx, ty = ox + delta[0] * spec.distance, oy + delta[1] * spec.distance
        if not (0 <= tx < w and 0 <= ty < h):
            return None
        dest = (fnum, tx, ty)
        if dest not in self.cells or dest in self.fly_blocked_cells:
            return None
        ev_idx = self.event_at.get(dest)
        if ev_idx is not None and not (state.done & (1 << ev_idx)):
            return None
        if self.gate_at is not None and dest == self.gate_at and (state.done & self.sentries) != self.sentries:
            return None
        cell_req = self.cell_prereqs.get(dest)
        if cell_req and (state.done & cell_req) != cell_req:
            return None
        tlock = self.temp_cell_locks.get(dest)
        if tlock is not None:
            lock_bit, unlock_bit = tlock
            if (state.done & lock_bit) and not (unlock_bit and (state.done & unlock_bit)):
                return None
        return dest

    def resolve_open_floor_doors(self, state, slot, origin, walk_loss=0, snipe_pos=None):
        """Use an OpenFloorDoorsSpec tool to open all matching unlocked doors on origin's floor."""
        if walk_loss < 0 or state.hp - walk_loss <= 0:
            return None
        spec = self.spatial_tool_by_slot.get(slot)
        if not isinstance(spec, OpenFloorDoorsSpec):
            return None
        tools = getattr(state, "tools", ())
        if slot >= len(tools) or tools[slot] <= 0:
            return None
        fnum = origin[0]
        add_mask = 0
        for idx, ev in enumerate(self.events):
            if ev.kind != "door" or ev.value != spec.door_color or ev.at[0] != fnum:
                continue
            bit = 1 << idx
            if state.done & bit:
                continue
            req = self.event_prereqs.get(idx, 0)
            if (state.done & req) != req:
                continue
            add_mask |= bit
        if not add_mask:
            return None
        new_tools = tools if spec.reusable else (tools[:slot] + (tools[slot] - 1,) + tools[slot + 1:])
        cur_snipe = getattr(state, "snipe_pos", ()) if snipe_pos is None else snipe_pos
        return IRState(
            origin,
            state.hp - walk_loss,
            state.attack,
            state.defense,
            state.ward,
            state.xp,
            state.rank,
            state.keys,
            state.done | add_mask,
            gold=getattr(state, "gold", 0),
            shop_counts=getattr(state, "shop_counts", ()),
            lp=getattr(state, "lp", 0),
            equips=getattr(state, "equips", ()),
            bombs=getattr(state, "bombs", 0),
            wands=getattr(state, "wands", 0),
            hatred=getattr(state, "hatred", 0),
            snipe_pos=cur_snipe,
            tools=new_tools,
        )

    def resolve_jump(self, state, slot, origin, direction, walk_loss=0, snipe_pos=None):
        """Use a JumpSpec spatial tool from origin facing direction to leap onto validated empty tile."""
        if walk_loss < 0 or state.hp - walk_loss <= 0:
            return None
        dest = self.jump_destination(state, slot, origin, direction)
        if dest is None:
            return None
        spec = self.spatial_tool_by_slot[slot]
        tools = getattr(state, "tools", ())
        new_tools = tools if spec.reusable else (tools[:slot] + (tools[slot] - 1,) + tools[slot + 1:])
        cur_snipe = getattr(state, "snipe_pos", ()) if snipe_pos is None else snipe_pos
        return IRState(
            dest,
            state.hp - walk_loss,
            state.attack,
            state.defense,
            state.ward,
            state.xp,
            state.rank,
            state.keys,
            state.done,
            gold=getattr(state, "gold", 0),
            shop_counts=getattr(state, "shop_counts", ()),
            lp=getattr(state, "lp", 0),
            equips=getattr(state, "equips", ()),
            bombs=getattr(state, "bombs", 0),
            wands=getattr(state, "wands", 0),
            hatred=getattr(state, "hatred", 0),
            snipe_pos=cur_snipe,
            tools=new_tools,
        )

    def resolve_fly(self, state, slot, origin, walk_loss=0, snipe_pos=None):
        """Use a FlySpec spatial tool from origin to teleport to its validated landing tile."""
        if walk_loss < 0 or state.hp - walk_loss <= 0:
            return None
        dest = self.fly_destination(state, slot, origin)
        if dest is None:
            return None
        spec = self.spatial_tool_by_slot[slot]
        tools = getattr(state, "tools", ())
        new_tools = tools if spec.reusable else (tools[:slot] + (tools[slot] - 1,) + tools[slot + 1:])
        cur_snipe = getattr(state, "snipe_pos", ()) if snipe_pos is None else snipe_pos
        return IRState(
            dest,
            state.hp - walk_loss,
            state.attack,
            state.defense,
            state.ward,
            state.xp,
            state.rank,
            state.keys,
            state.done,
            gold=getattr(state, "gold", 0),
            shop_counts=getattr(state, "shop_counts", ()),
            lp=getattr(state, "lp", 0),
            equips=getattr(state, "equips", ()),
            bombs=getattr(state, "bombs", 0),
            wands=getattr(state, "wands", 0),
            hatred=getattr(state, "hatred", 0),
            snipe_pos=cur_snipe,
            tools=new_tools,
        )

    def resolve_shop(self, state, shop_idx, option_idx, origin, walk_loss=0, snipe_pos=None):
        """Apply single shop purchase from contact origin; return new IRState or None."""
        if walk_loss < 0 or state.hp - walk_loss <= 0:
            return None
        req = self.shop_unlock_mask.get(shop_idx, 0)
        if req and (state.done & req) != req:
            return None
        shop = self.shops[shop_idx]
        opt = shop.options[option_idx]
        shop_counts = getattr(state, "shop_counts", ())
        cost = shop.price(option_idx, shop_counts)
        gold = getattr(state, "gold", 0)
        xp = state.xp
        lp = getattr(state, "lp", 0)
        if shop.currency == "gold":
            if gold < cost:
                return None
            gold -= cost
        elif shop.currency == "xp":
            if xp < cost:
                return None
            xp -= cost
        elif shop.currency == "lp":
            if lp < cost:
                return None
            lp -= cost
        else:
            raise ValueError(f"Unsupported shop currency {shop.currency!r}")

        k_cnt = shop_counts[shop.counter_id] if shop.counter_id >= 0 else 0
        new_hp = state.hp - walk_loss + opt.hp + opt.hp_step * k_cnt
        if new_hp <= 0:
            return None

        keys = state.keys
        if opt.keys:
            kl = list(keys)
            for c_idx, qty in opt.keys:
                if kl[c_idx] + qty < 0:
                    return None
                kl[c_idx] += qty
            keys = tuple(kl)

        if shop.counter_id >= 0:
            sc = list(shop_counts)
            sc[shop.counter_id] += 1
            shop_counts = tuple(sc)

        new_ward = state.ward + (opt.ward if self.use_ward else 0)
        cur_snipe = getattr(state, "snipe_pos", ()) if snipe_pos is None else snipe_pos
        return IRState(
            origin,
            new_hp,
            state.attack + opt.attack,
            state.defense + opt.defense,
            new_ward,
            xp,
            state.rank,
            keys,
            state.done,
            gold=gold,
            shop_counts=shop_counts,
            lp=lp,
            equips=getattr(state, "equips", ()),
            bombs=getattr(state, "bombs", 0),
            wands=getattr(state, "wands", 0),
            hatred=getattr(state, "hatred", 0),
            snipe_pos=cur_snipe,
            tools=getattr(state, "tools", ()),
        )

    def _find_shop_contact(self, parents, shop, position, preferred=None, dist=None):
        if shop.remote:
            rfloors = shop.remote_floors
            if rfloors is None:
                return position, "remote"
            if dist is None:
                if preferred is not None and preferred in parents and preferred[0] in rfloors:
                    return preferred, "remote"
                if position[0] in rfloors:
                    return position, "remote"
                for origin in parents:
                    if origin[0] in rfloors:
                        return origin, "remote"
                return None
            if position[0] in rfloors:
                return position, "remote"
            best = None
            for origin in parents:
                if origin[0] in rfloors:
                    rk = (dist[origin], 0 if origin == preferred else 1)
                    if best is None or rk < best[0]:
                        best = (rk, origin)
            return (best[1], "remote") if best is not None else None
        if dist is None:
            if preferred is not None and preferred in parents:
                for target, direction in self.neighbors[preferred]:
                    if target == shop.at:
                        return preferred, direction
            for origin in parents:
                for target, direction in self.neighbors[origin]:
                    if target == shop.at:
                        return origin, direction
            return None
        best = None
        for origin in parents:
            for target, direction in self.neighbors[origin]:
                if target == shop.at:
                    rk = (dist[origin], 0 if origin == preferred else 1)
                    if best is None or rk < best[0]:
                        best = (rk, origin, direction)
        return (best[1], best[2]) if best is not None else None

    def replay(self, end):
        """Reconstruct step-by-step walk & event/shop/bomb replay records from search Node."""
        chain = []
        while end.parent is not None:
            chain.append(end)
            end = end.parent
        state = end.state
        for node in reversed(chain):
            dyn_contacts = self.state_contacts(state, need_moves=True) if self.uses_dynamic_walk else None
            contacts, parents, dist = (
                ({}, {}, {})
                if (dyn_contacts is not None and not self.shops)
                else self.reach_with_costs(state.done, state.at)
            )
            ev_ref = node.event
            is_shop = isinstance(ev_ref, tuple) and len(ev_ref) == 3 and ev_ref[0] == "shop"
            is_bomb = isinstance(ev_ref, tuple) and len(ev_ref) == 2 and ev_ref[0] == "bomb"
            is_bomb_adj4 = isinstance(ev_ref, tuple) and len(ev_ref) == 2 and ev_ref[0] == "bomb_adj4"
            is_break = isinstance(ev_ref, tuple) and len(ev_ref) == 4 and ev_ref[0] == "break"
            is_fly = isinstance(ev_ref, tuple) and len(ev_ref) == 3 and ev_ref[0] == "fly"
            is_jump = isinstance(ev_ref, tuple) and len(ev_ref) == 4 and ev_ref[0] == "jump"
            is_open_floor_doors = isinstance(ev_ref, tuple) and len(ev_ref) == 3 and ev_ref[0] == "open_floor_doors"
            is_wand = isinstance(ev_ref, tuple) and len(ev_ref) == 2 and ev_ref[0] == "use_wand"
            is_tool = isinstance(ev_ref, tuple) and len(ev_ref) == 2 and ev_ref[0] == "use_tool"
            is_bchoice = isinstance(ev_ref, tuple) and len(ev_ref) == 3 and ev_ref[0] == "battle_choice"
            live_target = None
            precomputed_moves = None
            if is_shop:
                _, shop_idx, option_idx = ev_ref
                shop = self.shops[shop_idx]
                opt = shop.options[option_idx]
                contact = self._find_shop_contact(
                    parents, shop, state.at, preferred=node.state.at,
                    dist=dist if self.cell_hazards else None,
                )
                if contact is None:
                    raise RuntimeError("shop unreachable during replay", shop)
                origin, direction = contact
                walk_loss = dist[origin]
                cost = shop.price(option_idx, getattr(state, "shop_counts", ()))
                result = (
                    self.resolve_shop(state, shop_idx, option_idx, origin, walk_loss=walk_loss)
                    if walk_loss
                    else self.resolve_shop(state, shop_idx, option_idx, origin)
                )
                if result != node.state:
                    raise RuntimeError("replayed shop state differs from search", shop, opt)
            elif is_wand:
                _, wand_cnt = ev_ref
                origin, direction = state.at, "self"
                walk_loss = 0
                precomputed_moves = []
                result = self.resolve_wand(state, wand_cnt)
                if result != node.state:
                    raise RuntimeError("replayed wand state differs from search", wand_cnt)
            elif is_tool:
                _, tool_slot = ev_ref
                origin, direction = state.at, "self"
                walk_loss = 0
                precomputed_moves = []
                result = self.resolve_tool(state, tool_slot)
                if result != node.state:
                    raise RuntimeError("replayed tool state differs from search", tool_slot)
            elif is_bomb:
                _, target_idx = ev_ref
                if dyn_contacts is not None:
                    origin, direction, walk_loss, arr_snipe, live_target, precomputed_moves = dyn_contacts[target_idx]
                    result = self.resolve_bomb(state, target_idx, origin, walk_loss=walk_loss, snipe_pos=arr_snipe)
                else:
                    origin, direction = contacts[target_idx]
                    if origin != node.state.at and node.state.at in parents:
                        ev_at = self.events[target_idx].at
                        if not self.cell_hazards or dist[node.state.at] == dist[origin]:
                            for target, alt_dir in self.neighbors[node.state.at]:
                                if target == ev_at:
                                    origin, direction = node.state.at, alt_dir
                                    break
                    walk_loss = dist[origin]
                    result = self.resolve_bomb(state, target_idx, origin, walk_loss=walk_loss)
                if result != node.state:
                    raise RuntimeError("replayed bomb state differs from search", self.events[target_idx])
            elif is_bomb_adj4:
                _, origin = ev_ref
                direction = "self"
                walk_loss = dist[origin]
                result = self.resolve_bomb(state, None, origin, walk_loss=walk_loss)
                if result != node.state:
                    raise RuntimeError("replayed adj4 bomb state differs from search", origin)
            elif is_break:
                _, b_slot, origin, b_target_idx = ev_ref
                b_spec = self.spatial_tool_by_slot[b_slot]
                if b_spec.scope == "FACING_1":
                    ev_at = self.events[b_target_idx].at
                    direction = next(
                        (d for nb, d in self.neighbors[origin] if nb == ev_at),
                        None,
                    )
                    if direction is None:
                        raise RuntimeError("break target not adjacent to origin", origin, ev_at)
                else:
                    direction = "self"
                walk_loss = dist[origin]
                result = self.resolve_break(state, b_slot, origin, target_idx=b_target_idx, walk_loss=walk_loss)
                if result != node.state:
                    raise RuntimeError("replayed break state differs from search", b_spec, origin)
            elif is_fly:
                _, f_slot, origin = ev_ref
                f_spec = self.spatial_tool_by_slot[f_slot]
                direction = "self"
                walk_loss = dist[origin]
                result = self.resolve_fly(state, f_slot, origin, walk_loss=walk_loss)
                if result != node.state:
                    raise RuntimeError("replayed fly state differs from search", f_spec, origin)
            elif is_jump:
                _, j_slot, origin, direction = ev_ref
                j_spec = self.spatial_tool_by_slot[j_slot]
                walk_loss = dist[origin]
                result = self.resolve_jump(state, j_slot, origin, direction, walk_loss=walk_loss)
                if result != node.state:
                    raise RuntimeError("replayed jump state differs from search", j_spec, origin, direction)
            elif is_open_floor_doors:
                _, d_slot, origin = ev_ref
                d_spec = self.spatial_tool_by_slot[d_slot]
                direction = "self"
                walk_loss = dist[origin]
                result = self.resolve_open_floor_doors(state, d_slot, origin, walk_loss=walk_loss)
                if result != node.state:
                    raise RuntimeError("replayed open_floor_doors state differs from search", d_spec, origin)
            else:
                ev_idx = ev_ref[1] if is_bchoice else ev_ref
                c_idx = ev_ref[2] if is_bchoice else None
                if dyn_contacts is not None:
                    origin, direction, walk_loss, arr_snipe, live_target, precomputed_moves = dyn_contacts[ev_idx]
                    result = self.resolve(
                        state, ev_idx, origin, walk_loss=walk_loss,
                        choice_idx=c_idx, snipe_pos=arr_snipe,
                    )
                else:
                    origin, direction = contacts[ev_idx]
                    ebit = 1 << ev_idx
                    stays_at_origin = (
                        not ((self.step_into_item_mask | self.step_into_trigger_mask) & ebit)
                        and ev_idx not in self.event_dests
                        and self.events[ev_idx].at != self.boss_at
                    )
                    if stays_at_origin and origin != node.state.at and node.state.at in parents:
                        ev_at = self.events[ev_idx].at
                        if not self.cell_hazards or dist[node.state.at] == dist[origin]:
                            for target, alt_dir in self.neighbors[node.state.at]:
                                if target == ev_at:
                                    origin, direction = node.state.at, alt_dir
                                    break
                    walk_loss = dist[origin]
                    if c_idx is not None:
                        result = self.resolve(state, ev_idx, origin, walk_loss=walk_loss, choice_idx=c_idx)
                    elif walk_loss:
                        result = self.resolve(state, ev_idx, origin, walk_loss=walk_loss)
                    else:
                        result = self.resolve(state, ev_idx, origin)
                if result != node.state:
                    if not (
                        dyn_contacts is not None
                        and result is not None
                        and replace(result, at=node.state.at) == node.state
                    ):
                        raise RuntimeError("replayed state differs from search", self.events[ev_idx])

            if precomputed_moves is not None:
                ordered_moves = precomputed_moves
            else:
                moves = []
                at = origin
                while parents[at] is not None:
                    source, step, target = parents[at]
                    moves.append({"方向": step, "踏入": target, "抵达": at})
                    at = source
                ordered_moves = list(reversed(moves))

            if is_shop:
                rec = {
                    "步行": ordered_moves,
                    "起格": origin,
                    "接触方向": direction,
                    "事件位置": shop.at,
                    "事件ID": shop.id,
                    "事件": shop.name,
                    "类别": "shop",
                    "选项": opt.label,
                    "选项索引": option_idx,
                    "花费": cost,
                    "货币": shop.currency,
                    "HP变化": result.hp - state.hp,
                    "HP": result.hp,
                    "攻": result.attack,
                    "防": result.defense,
                    "魔防": result.ward,
                    "EXP": result.xp,
                    "境界": result.rank,
                    "钥匙": result.keys,
                    "金币": result.gold,
                    "商店计数": result.shop_counts,
                    "结算落点": result.at,
                }
                if self.uses_equip_state:
                    rec["装备"] = result.equips
            elif is_wand:
                rec = {
                    "步行": [],
                    "起格": origin,
                    "接触方向": "self",
                    "事件位置": origin,
                    "事件ID": -1,
                    "事件": f"生命魔杖x{wand_cnt}",
                    "类别": "use_wand",
                    "花费": wand_cnt,
                    "货币": "lifeWand",
                    "HP变化": result.hp - state.hp,
                    "HP": result.hp,
                    "攻": result.attack,
                    "防": result.defense,
                    "魔防": result.ward,
                    "EXP": result.xp,
                    "境界": result.rank,
                    "钥匙": result.keys,
                    "结算落点": result.at,
                }
                if self.uses_gold_state or isinstance(result, IRState):
                    rec["金币"] = result.gold
                if self.shops or self.uses_gold_state:
                    rec["商店计数"] = result.shop_counts
                if self.uses_equip_state:
                    rec["装备"] = result.equips
            elif is_tool:
                t_id, t_name = self.tool_defs[tool_slot][:2]
                rec = {
                    "步行": [],
                    "起格": origin,
                    "接触方向": "self",
                    "事件位置": origin,
                    "事件ID": -1,
                    "事件": t_name,
                    "类别": "use_tool",
                    "花费": 1,
                    "货币": t_id,
                    "HP变化": result.hp - state.hp,
                    "HP": result.hp,
                    "攻": result.attack,
                    "防": result.defense,
                    "魔防": result.ward,
                    "EXP": result.xp,
                    "境界": result.rank,
                    "钥匙": result.keys,
                    "结算落点": result.at,
                }
                if self.uses_gold_state or isinstance(result, IRState):
                    rec["金币"] = result.gold
                if self.shops or self.uses_gold_state:
                    rec["商店计数"] = result.shop_counts
                if self.uses_equip_state:
                    rec["装备"] = result.equips
            elif is_bomb:
                event = self.events[target_idx]
                rec = {
                    "步行": ordered_moves,
                    "起格": origin,
                    "接触方向": direction,
                    "事件位置": live_target if live_target is not None else event.at,
                    "事件ID": event.id,
                    "事件": f"炸弹：{event.name}",
                    "类别": "use_bomb",
                    "花费": 1,
                    "货币": "bomb",
                    "HP变化": result.hp - state.hp,
                    "HP": result.hp,
                    "攻": result.attack,
                    "防": result.defense,
                    "魔防": result.ward,
                    "EXP": result.xp,
                    "境界": result.rank,
                    "钥匙": result.keys,
                    "结算落点": result.at,
                }
                if self.uses_gold_state or isinstance(result, IRState):
                    rec["金币"] = result.gold
                if self.shops or self.uses_gold_state:
                    rec["商店计数"] = result.shop_counts
                if event.display_name:
                    rec["怪物名"] = event.display_name
                if self.uses_equip_state:
                    rec["装备"] = result.equips
            elif is_bomb_adj4:
                b_item_id = self.bomb_spec.item_id if self.bomb_spec is not None else "bomb"
                b_name = self.bomb_spec.name if self.bomb_spec is not None else "炸弹"
                rec = {
                    "步行": ordered_moves,
                    "起格": origin,
                    "接触方向": "self",
                    "事件位置": origin,
                    "事件ID": -1,
                    "事件": f"{b_name}(四向)",
                    "类别": "use_bomb",
                    "花费": 0 if (self.bomb_spec is not None and self.bomb_spec.reusable) else 1,
                    "货币": b_item_id,
                    "HP变化": result.hp - state.hp,
                    "HP": result.hp,
                    "攻": result.attack,
                    "防": result.defense,
                    "魔防": result.ward,
                    "EXP": result.xp,
                    "境界": result.rank,
                    "钥匙": result.keys,
                    "结算落点": result.at,
                }
                if self.uses_gold_state or isinstance(result, IRState):
                    rec["金币"] = result.gold
                if self.shops or self.uses_gold_state:
                    rec["商店计数"] = result.shop_counts
                if self.uses_equip_state:
                    rec["装备"] = result.equips
            elif is_break:
                _, b_slot, _, b_target_idx = ev_ref
                b_spec = self.spatial_tool_by_slot[b_slot]
                b_ev = self.events[b_target_idx] if b_target_idx is not None else None
                rec = {
                    "步行": ordered_moves,
                    "起格": origin,
                    "接触方向": direction,
                    "事件位置": b_ev.at if b_ev is not None else origin,
                    "事件ID": b_ev.id if b_ev is not None else -1,
                    "事件": b_spec.name,
                    "类别": "use_break",
                    "花费": 0 if b_spec.reusable else 1,
                    "货币": b_spec.item_id,
                    "HP变化": result.hp - state.hp,
                    "HP": result.hp,
                    "攻": result.attack,
                    "防": result.defense,
                    "魔防": result.ward,
                    "EXP": result.xp,
                    "境界": result.rank,
                    "钥匙": result.keys,
                    "结算落点": result.at,
                }
                if self.uses_gold_state or isinstance(result, IRState):
                    rec["金币"] = result.gold
                if self.shops or self.uses_gold_state:
                    rec["商店计数"] = result.shop_counts
                if self.uses_equip_state:
                    rec["装备"] = result.equips
            elif is_fly:
                _, f_slot, _ = ev_ref
                f_spec = self.spatial_tool_by_slot[f_slot]
                rec = {
                    "步行": ordered_moves,
                    "起格": origin,
                    "接触方向": "self",
                    "事件位置": origin,
                    "事件ID": -1,
                    "事件": f_spec.name,
                    "类别": "use_fly",
                    "花费": 0 if f_spec.reusable else 1,
                    "货币": f_spec.item_id,
                    "HP变化": result.hp - state.hp,
                    "HP": result.hp,
                    "攻": result.attack,
                    "防": result.defense,
                    "魔防": result.ward,
                    "EXP": result.xp,
                    "境界": result.rank,
                    "钥匙": result.keys,
                    "结算落点": result.at,
                }
                if self.uses_gold_state or isinstance(result, IRState):
                    rec["金币"] = result.gold
                if self.shops or self.uses_gold_state:
                    rec["商店计数"] = result.shop_counts
                if self.uses_equip_state:
                    rec["装备"] = result.equips
            elif is_jump:
                _, j_slot, _, _ = ev_ref
                j_spec = self.spatial_tool_by_slot[j_slot]
                rec = {
                    "步行": ordered_moves,
                    "起格": origin,
                    "接触方向": direction,
                    "事件位置": origin,
                    "事件ID": -1,
                    "事件": j_spec.name,
                    "类别": "use_jump",
                    "花费": 0 if j_spec.reusable else 1,
                    "货币": j_spec.item_id,
                    "HP变化": result.hp - state.hp,
                    "HP": result.hp,
                    "攻": result.attack,
                    "防": result.defense,
                    "魔防": result.ward,
                    "EXP": result.xp,
                    "境界": result.rank,
                    "钥匙": result.keys,
                    "结算落点": result.at,
                }
                if self.uses_gold_state or isinstance(result, IRState):
                    rec["金币"] = result.gold
                if self.shops or self.uses_gold_state:
                    rec["商店计数"] = result.shop_counts
                if self.uses_equip_state:
                    rec["装备"] = result.equips
            elif is_open_floor_doors:
                _, d_slot, _ = ev_ref
                d_spec = self.spatial_tool_by_slot[d_slot]
                rec = {
                    "步行": ordered_moves,
                    "起格": origin,
                    "接触方向": "self",
                    "事件位置": origin,
                    "事件ID": -1,
                    "事件": d_spec.name,
                    "类别": "use_open_floor_doors",
                    "花费": 0 if d_spec.reusable else 1,
                    "货币": d_spec.item_id,
                    "HP变化": result.hp - state.hp,
                    "HP": result.hp,
                    "攻": result.attack,
                    "防": result.defense,
                    "魔防": result.ward,
                    "EXP": result.xp,
                    "境界": result.rank,
                    "钥匙": result.keys,
                    "结算落点": result.at,
                }
                if self.uses_gold_state or isinstance(result, IRState):
                    rec["金币"] = result.gold
                if self.shops or self.uses_gold_state:
                    rec["商店计数"] = result.shop_counts
                if self.uses_equip_state:
                    rec["装备"] = result.equips
            else:
                ev_idx = ev_ref[1] if is_bchoice else ev_ref
                event = self.events[ev_idx]
                rec = {
                    "步行": ordered_moves,
                    "起格": origin,
                    "接触方向": direction,
                    "事件位置": live_target if live_target is not None else event.at,
                    "事件ID": event.id,
                    "事件": event.name,
                    "类别": event.kind,
                    "HP变化": result.hp - state.hp,
                    "HP": result.hp,
                    "攻": result.attack,
                    "防": result.defense,
                    "魔防": result.ward,
                    "EXP": result.xp,
                    "境界": result.rank,
                    "钥匙": result.keys,
                    "结算落点": result.at,
                }
                if is_bchoice:
                    rec["加点选项"] = ev_ref[2]
                elif self.battle_choices and ev_idx in self.battle_choices:
                    rec["加点选项"] = 0
                if self.uses_gold_state or isinstance(result, IRState):
                    rec["金币"] = result.gold
                if self.shops or self.uses_gold_state:
                    rec["商店计数"] = result.shop_counts
                if event.kind == "toll":
                    rec["花费"] = event.value
                    rec["货币"] = "gold"
                if event.kind == "monster" and event.display_name:
                    rec["怪物名"] = event.display_name
                if self.uses_equip_state:
                    rec["装备"] = result.equips
            if self.has_any_hazards:
                rec["步行伤害"] = walk_loss
            if self.uses_lp_state:
                rec["属性点"] = result.lp
            if self.uses_bomb_state:
                rec["炸弹"] = result.bombs
            if self.uses_wand_state:
                rec["生命魔杖"] = result.wands
            if self.uses_hatred_state:
                rec["仇恨"] = result.hatred
            if self.uses_tool_state:
                rec["道具库存"] = result.tools
            yield rec
            state = result
        if state.at != self.exit_at or (state.done & self.required) != self.required:
            raise RuntimeError("route did not finish the required objectives")

    def unpack_route(self, result):
        """Replay from search Node while verifying agreement with packed cell graph."""
        order = []
        cur = result
        while cur.parent is not None:
            order.append(cur)
            cur = cur.parent
        node = Node(self.initial)
        for packed_node in reversed(order):
            item = packed_node.event
            if self.uses_dynamic_walk:
                dyn_c = self.state_contacts(node.state, need_moves=False)
                if isinstance(item, tuple) and len(item) == 2 and item[0] == "use_wand":
                    _, wand_cnt = item
                    successor = self.resolve_wand(node.state, wand_cnt)
                    if successor is None:
                        raise ValueError("packed wand use cannot be replayed")
                elif isinstance(item, tuple) and len(item) == 2 and item[0] == "use_tool":
                    _, tool_slot = item
                    successor = self.resolve_tool(node.state, tool_slot)
                    if successor is None:
                        raise ValueError("packed tool use cannot be replayed")
                elif isinstance(item, tuple) and len(item) == 2 and item[0] == "bomb":
                    _, target_idx = item
                    origin, wloss, arr_snipe = dyn_c[target_idx]
                    successor = self.resolve_bomb(
                        node.state, target_idx, origin, walk_loss=wloss, snipe_pos=arr_snipe
                    )
                    if successor is None:
                        raise ValueError("packed bomb use cannot be replayed")
                elif isinstance(item, tuple) and len(item) == 3 and item[0] == "battle_choice":
                    _, target_idx, c_idx = item
                    origin, wloss, arr_snipe = dyn_c[target_idx]
                    successor = self.resolve(
                        node.state, target_idx, origin, walk_loss=wloss,
                        choice_idx=c_idx, snipe_pos=arr_snipe,
                    )
                    if successor is None:
                        raise ValueError("packed battle choice cannot be replayed")
                elif isinstance(item, int):
                    origin, wloss, arr_snipe = dyn_c[item]
                    successor = self.resolve(
                        node.state, item, origin, walk_loss=wloss, snipe_pos=arr_snipe
                    )
                    if successor is None:
                        raise ValueError("packed route cannot be replayed")
                else:
                    contacts, cells, dist = self.reach_with_costs(node.state.done, node.state.at)
                    _, shop_idx, opt_idx = item
                    sc = self._find_shop_contact(
                        cells, self.shops[shop_idx], node.state.at,
                        preferred=packed_node.state.at,
                        dist=dist if self.cell_hazards else None,
                    )
                    if sc is None:
                        raise ValueError("packed shop unreachable during unpack")
                    origin, _ = sc
                    wloss = dist[origin]
                    successor = self.resolve_shop(node.state, shop_idx, opt_idx, origin, walk_loss=wloss)
                    if successor is None:
                        raise ValueError("packed shop purchase cannot be replayed")
            else:
                contacts, cells, dist = self.reach_with_costs(node.state.done, node.state.at)
                candidates, groups = self.neighborhood(node.state.done, node.state.at)
                packed_cells = {
                    p for i, group in enumerate(self.groups) if groups & (1 << i) for p in group
                }
                if set(cells) != packed_cells or contacts.keys() != dict(candidates).keys():
                    raise ValueError("packed walk graph disagrees with coordinate graph")
                if isinstance(item, tuple) and len(item) == 3 and item[0] == "shop":
                    _, shop_idx, opt_idx = item
                    sc = self._find_shop_contact(
                        cells, self.shops[shop_idx], node.state.at,
                        preferred=packed_node.state.at,
                        dist=dist if self.cell_hazards else None,
                    )
                    if sc is None:
                        raise ValueError("packed shop unreachable during unpack")
                    origin, _ = sc
                    wloss = dist[origin]
                    successor = (
                        self.resolve_shop(node.state, shop_idx, opt_idx, origin, walk_loss=wloss)
                        if wloss
                        else self.resolve_shop(node.state, shop_idx, opt_idx, origin)
                    )
                    if successor is None:
                        raise ValueError("packed shop purchase cannot be replayed")
                elif isinstance(item, tuple) and len(item) == 2 and item[0] == "use_wand":
                    _, wand_cnt = item
                    successor = self.resolve_wand(node.state, wand_cnt)
                    if successor is None:
                        raise ValueError("packed wand use cannot be replayed")
                elif isinstance(item, tuple) and len(item) == 2 and item[0] == "use_tool":
                    _, tool_slot = item
                    successor = self.resolve_tool(node.state, tool_slot)
                    if successor is None:
                        raise ValueError("packed tool use cannot be replayed")
                elif isinstance(item, tuple) and len(item) == 2 and item[0] == "bomb":
                    _, target_idx = item
                    origin, _ = contacts[target_idx]
                    successor = self.resolve_bomb(
                        node.state, target_idx, origin, walk_loss=dist[origin]
                    )
                    if successor is None:
                        raise ValueError("packed bomb use cannot be replayed")
                elif isinstance(item, tuple) and len(item) == 2 and item[0] == "bomb_adj4":
                    _, origin = item
                    if origin not in dist:
                        raise ValueError("packed adj4 bomb origin unreachable")
                    successor = self.resolve_bomb(
                        node.state, None, origin, walk_loss=dist[origin]
                    )
                    if successor is None:
                        raise ValueError("packed adj4 bomb use cannot be replayed")
                elif isinstance(item, tuple) and len(item) == 4 and item[0] == "break":
                    _, b_slot, origin, b_target_idx = item
                    if origin not in dist:
                        raise ValueError("packed break origin unreachable")
                    successor = self.resolve_break(
                        node.state, b_slot, origin, target_idx=b_target_idx, walk_loss=dist[origin]
                    )
                    if successor is None:
                        raise ValueError("packed break use cannot be replayed")
                elif isinstance(item, tuple) and len(item) == 3 and item[0] == "fly":
                    _, f_slot, origin = item
                    if origin not in dist:
                        raise ValueError("packed fly origin unreachable")
                    successor = self.resolve_fly(
                        node.state, f_slot, origin, walk_loss=dist[origin]
                    )
                    if successor is None:
                        raise ValueError("packed fly use cannot be replayed")
                elif isinstance(item, tuple) and len(item) == 4 and item[0] == "jump":
                    _, j_slot, origin, j_dir = item
                    if origin not in dist:
                        raise ValueError("packed jump origin unreachable")
                    successor = self.resolve_jump(
                        node.state, j_slot, origin, j_dir, walk_loss=dist[origin]
                    )
                    if successor is None:
                        raise ValueError("packed jump use cannot be replayed")
                elif isinstance(item, tuple) and len(item) == 3 and item[0] == "open_floor_doors":
                    _, d_slot, origin = item
                    if origin not in dist:
                        raise ValueError("packed open_floor_doors origin unreachable")
                    successor = self.resolve_open_floor_doors(
                        node.state, d_slot, origin, walk_loss=dist[origin]
                    )
                    if successor is None:
                        raise ValueError("packed open_floor_doors use cannot be replayed")
                elif isinstance(item, tuple) and len(item) == 3 and item[0] == "battle_choice":
                    _, target_idx, c_idx = item
                    origin, _ = contacts[target_idx]
                    successor = self.resolve(
                        node.state, target_idx, origin, walk_loss=dist[origin], choice_idx=c_idx
                    )
                    if successor is None:
                        raise ValueError("packed battle choice cannot be replayed")
                else:
                    origin, _ = contacts[item]
                    wloss = dist[origin]
                    successor = (
                        self.resolve(node.state, item, origin, walk_loss=wloss)
                        if wloss
                        else self.resolve(node.state, item, origin)
                    )
                    if successor is None:
                        raise ValueError("packed route cannot be replayed")
            if self.uses_lp_state and successor.lp != packed_node.state.lp:
                raise ValueError("packed level point state differs")
            if self.uses_bomb_state and successor.bombs != packed_node.state.bombs:
                raise ValueError("packed bomb state differs")
            if self.uses_wand_state and successor.wands != packed_node.state.wands:
                raise ValueError("packed wand state differs")
            if self.uses_hatred_state and successor.hatred != packed_node.state.hatred:
                raise ValueError("packed hatred state differs")
            if self.uses_snipe_state and successor.snipe_pos != packed_node.state.snipe_pos:
                raise ValueError("packed snipe state differs")
            if self.uses_tool_state and successor.tools != packed_node.state.tools:
                raise ValueError("packed tool state differs")
            node = Node(successor, node, item)
        records = list(self.replay(node))
        self.verify_records(records, require_economy=True)
        return records

    def verify_records(self, records, *, require_economy=False):
        """Replay step by step, allowing older routes to omit newly exported fields."""
        state = self.initial
        counts = {"monster": 0, "stat": 0}
        if self.shops:
            counts["shop"] = 0
        if self.uses_bomb_state:
            counts["use_bomb"] = 0
        if self.uses_wand_state:
            counts["use_wand"] = 0
        if self.uses_tool_state:
            counts["use_tool"] = 0
        lowest = state.hp
        for step, record in enumerate(records, 1):
            position = state.at
            walk_hp = state.hp
            cur_snipe = getattr(state, "snipe_pos", ()) if self.uses_snipe_state else ()
            for move in record["步行"]:
                if move["方向"] == "fly":
                    dest = tuple(move["抵达"])
                    if not any(
                        land == dest
                        and (f_req == 0 or (state.done & f_req) == f_req)
                        and (f_any == 0 or (state.done & f_any) != 0)
                        for land, f_req, f_any in self.fly_edges.get(position, ())
                    ):
                        raise ValueError((step, "invalid fly move", position, dest))
                    position = dest
                    continue
                target = tuple(move["踏入"])
                if (target, move["方向"]) not in self.neighbors[position]:
                    raise ValueError((step, "nonadjacent walk", position, target))
                if self.uses_snipe_state:
                    ns_blocked = any(
                        not (state.done & (1 << ns_idx))
                        and not (self.event_forbid_prereqs.get(ns_idx, 0) & state.done)
                        and (
                            ns_idx not in self.deferred_spawn_prereqs
                            or (state.done & self.deferred_spawn_prereqs[ns_idx]) == self.deferred_spawn_prereqs[ns_idx]
                        )
                        for ns_idx in self.non_snipe_events_at.get(target, ())
                    )
                    live_snipe_blocked = any(
                        s_p == target and not (state.done & (1 << self.snipe_indices[sl]))
                        for sl, s_p in enumerate(cur_snipe)
                    )
                    if (
                        target not in self.cells
                        or live_snipe_blocked
                        or ns_blocked
                    ):
                        raise ValueError((step, "blocked walk", target))
                else:
                    ev_blocked = any(
                        not (state.done & (1 << index))
                        and not (self.event_forbid_prereqs.get(index, 0) & state.done)
                        and (
                            index not in self.deferred_spawn_prereqs
                            or (state.done & self.deferred_spawn_prereqs[index]) == self.deferred_spawn_prereqs[index]
                        )
                        for index in self.events_at.get(target, ())
                    )
                    if target not in self.cells or ev_blocked:
                        raise ValueError((step, "blocked walk", target))
                if self.gate_at is not None and target == self.gate_at and (state.done & self.sentries) != self.sentries:
                    raise ValueError((step, "guarded passage"))
                cell_req = self.cell_prereqs.get(target)
                if cell_req and (state.done & cell_req) != cell_req:
                    raise ValueError((step, "prereq blocked passage"))
                if self.uses_temp_cell_locks and self._is_temp_locked(target, state.done):
                    raise ValueError((step, "temp locked passage", target))
                if self.uses_dynamic_walk:
                    walk_hp, cur_snipe = self._apply_check_block(
                        target, state.done, cur_snipe, walk_hp, state=state
                    )
                    if walk_hp <= 0:
                        raise ValueError((step, "lethal hazard walk", target))
                    lowest = min(lowest, walk_hp)
                elif self.cell_hazards:
                    step_dmg = self.cell_damage(target, state.done)
                    walk_hp -= step_dmg
                    if walk_hp <= 0:
                        raise ValueError((step, "lethal hazard walk", target))
                    lowest = min(lowest, walk_hp)
                position = self.portals.get(target, target)
                if position != tuple(move["抵达"]):
                    raise ValueError((step, "incorrect stair landing", position))
            walk_loss = state.hp - walk_hp
            if self.has_any_hazards and "步行伤害" in record and record["步行伤害"] != walk_loss:
                raise ValueError((step, "walk hazard damage differs", position))
            target = tuple(record["事件位置"])
            previous_hp = state.hp
            if record["类别"] == "shop":
                shop_idx = self._shop_refs.get((target, record["事件ID"]))
                if shop_idx is None:
                    raise ValueError((step, "invalid shop input", target))
                shop = self.shops[shop_idx]
                req = self.shop_unlock_mask.get(shop_idx, 0)
                if req and (state.done & req) != req:
                    raise ValueError((step, "locked quick shop", target))
                direction = record["接触方向"]
                valid_contact = (
                    (direction == "remote" and (shop.remote_floors is None or position[0] in shop.remote_floors))
                    if shop.remote
                    else ((target, direction) in self.neighbors[position])
                )
                if (
                    position != tuple(record["起格"])
                    or not valid_contact
                ):
                    raise ValueError((step, "invalid shop input", target))
                option_idx = record["选项索引"]
                expected_price = shop.price(option_idx, state.shop_counts)
                need_payment = (
                    require_economy or shop.currency == "lp" or "花费" in record or "货币" in record
                )
                if need_payment and record.get("花费") != expected_price:
                    raise ValueError((step, "shop payment differs", "花费", target))
                if need_payment and record.get("货币") != shop.currency:
                    raise ValueError((step, "shop payment differs", "货币", target))
                if self.uses_snipe_state:
                    state = self.resolve_shop(
                        state, shop_idx, option_idx, position,
                        walk_loss=walk_loss, snipe_pos=cur_snipe,
                    )
                elif walk_loss:
                    state = self.resolve_shop(state, shop_idx, option_idx, position, walk_loss=walk_loss)
                else:
                    state = self.resolve_shop(state, shop_idx, option_idx, position)
            elif record["类别"] == "use_wand":
                wand_cnt = record.get("花费")
                if (
                    position != tuple(record["起格"])
                    or position != target
                    or record.get("接触方向") != "self"
                    or record.get("货币") != "lifeWand"
                    or type(wand_cnt) is not int
                    or wand_cnt < 1
                ):
                    raise ValueError((step, "invalid wand input", target))
                state = self.resolve_wand(
                    state, wand_cnt, walk_loss=walk_loss,
                    origin=position,
                    snipe_pos=cur_snipe if self.uses_snipe_state else None,
                )
            elif record["类别"] == "use_tool":
                t_cost = record.get("花费")
                t_id = record.get("货币")
                t_slot = self._tool_slot_by_id.get(t_id) if self.uses_tool_state else None
                if (
                    not self.uses_tool_state
                    or t_slot is None
                    or position != tuple(record["起格"])
                    or position != target
                    or record.get("接触方向") != "self"
                    or type(t_cost) is not int
                    or t_cost != 1
                ):
                    raise ValueError((step, "invalid tool input", target))
                state = self.resolve_tool(
                    state, t_slot, walk_loss=walk_loss,
                    origin=position,
                    snipe_pos=cur_snipe if self.uses_snipe_state else None,
                )
            elif record["类别"] == "use_break":
                b_cost = record.get("花费")
                b_id = record.get("货币")
                b_slot = self._spatial_slot_by_id.get(b_id) if self.uses_spatial_tools else None
                b_spec = self.spatial_tool_by_slot.get(b_slot) if b_slot is not None else None
                if (
                    not isinstance(b_spec, BreakSpec)
                    or position != tuple(record["起格"])
                    or type(b_cost) is not int
                    or b_cost != (0 if b_spec.reusable else 1)
                ):
                    raise ValueError((step, "invalid break input", target))
                if b_spec.scope == "FACING_1":
                    b_idx = self.event_at.get(target)
                    if (
                        b_idx is None
                        or (target, record["接触方向"]) not in self.neighbors[position]
                        or (state.done & (1 << b_idx))
                        or self.events[b_idx].id != record["事件ID"]
                    ):
                        raise ValueError((step, "invalid break target", target))
                else:
                    b_idx = None
                    if position != target or record.get("接触方向") != "self":
                        raise ValueError((step, "invalid break origin", target))
                state = self.resolve_break(
                    state, b_slot, position, target_idx=b_idx, walk_loss=walk_loss,
                    snipe_pos=cur_snipe if self.uses_snipe_state else None,
                )
            elif record["类别"] == "use_fly":
                f_cost = record.get("花费")
                f_id = record.get("货币")
                f_slot = self._spatial_slot_by_id.get(f_id) if self.uses_spatial_tools else None
                f_spec = self.spatial_tool_by_slot.get(f_slot) if f_slot is not None else None
                if (
                    not isinstance(f_spec, FlySpec)
                    or position != tuple(record["起格"])
                    or position != target
                    or record.get("接触方向") != "self"
                    or type(f_cost) is not int
                    or f_cost != (0 if f_spec.reusable else 1)
                ):
                    raise ValueError((step, "invalid fly input", target))
                state = self.resolve_fly(
                    state, f_slot, position, walk_loss=walk_loss,
                    snipe_pos=cur_snipe if self.uses_snipe_state else None,
                )
            elif record["类别"] == "use_jump":
                j_cost = record.get("花费")
                j_id = record.get("货币")
                j_dir = record.get("接触方向")
                j_slot = self._spatial_slot_by_id.get(j_id) if self.uses_spatial_tools else None
                j_spec = self.spatial_tool_by_slot.get(j_slot) if j_slot is not None else None
                if (
                    not isinstance(j_spec, JumpSpec)
                    or position != tuple(record["起格"])
                    or position != target
                    or j_dir not in ("up", "down", "left", "right")
                    or type(j_cost) is not int
                    or j_cost != (0 if j_spec.reusable else 1)
                ):
                    raise ValueError((step, "invalid jump input", target))
                state = self.resolve_jump(
                    state, j_slot, position, j_dir, walk_loss=walk_loss,
                    snipe_pos=cur_snipe if self.uses_snipe_state else None,
                )
            elif record["类别"] == "use_open_floor_doors":
                d_cost = record.get("花费")
                d_id = record.get("货币")
                d_slot = self._spatial_slot_by_id.get(d_id) if self.uses_spatial_tools else None
                d_spec = self.spatial_tool_by_slot.get(d_slot) if d_slot is not None else None
                if (
                    not isinstance(d_spec, OpenFloorDoorsSpec)
                    or position != tuple(record["起格"])
                    or position != target
                    or record.get("接触方向") != "self"
                    or type(d_cost) is not int
                    or d_cost != (0 if d_spec.reusable else 1)
                ):
                    raise ValueError((step, "invalid open_floor_doors input", target))
                state = self.resolve_open_floor_doors(
                    state, d_slot, position, walk_loss=walk_loss,
                    snipe_pos=cur_snipe if self.uses_snipe_state else None,
                )
            elif record["类别"] == "use_bomb":
                if self.bomb_spec is not None and self.bomb_spec.scope == "ADJ_4" and record.get("接触方向") == "self":
                    exp_cost = 0 if self.bomb_spec.reusable else 1
                    if (
                        position != tuple(record["起格"])
                        or position != target
                        or (
                            (require_economy or "花费" in record or "货币" in record)
                            and (record.get("花费"), record.get("货币")) != (exp_cost, self.bomb_spec.item_id)
                        )
                    ):
                        raise ValueError((step, "invalid adj4 bomb input", target))
                    state = self.resolve_bomb(
                        state, None, position, walk_loss=walk_loss,
                        snipe_pos=cur_snipe if self.uses_snipe_state else None,
                    )
                else:
                    if self.uses_snipe_state:
                        index = None
                        for sl, s_p in enumerate(cur_snipe):
                            s_i = self.snipe_indices[sl]
                            if s_p == target and not (state.done & (1 << s_i)) and self.events[s_i].id == record.get("事件ID"):
                                index = s_i
                                break
                        if index is None:
                            index = self.non_snipe_event_at.get(target)
                    else:
                        index = self.event_at.get(target)
                    req = self.event_prereqs.get(index, 0) if index is not None else 0
                    if (
                        index is None
                        or position != tuple(record["起格"])
                        or (target, record["接触方向"]) not in self.neighbors[position]
                        or (state.done & (1 << index))
                        or not (self.bombable_mask & (1 << index))
                        or (req and (state.done & req) != req)
                        or self.events[index].id != record["事件ID"]
                    ):
                        raise ValueError((step, "invalid bomb input", target))
                    exp_bid = self.bomb_spec.item_id if self.bomb_spec is not None else "bomb"
                    if (require_economy or "花费" in record or "货币" in record) and (
                        record.get("花费"), record.get("货币")
                    ) != (1, exp_bid):
                        raise ValueError((step, "bomb payment differs", target))
                    state = self.resolve_bomb(
                        state, index, position, walk_loss=walk_loss,
                        snipe_pos=cur_snipe if self.uses_snipe_state else None,
                    )
            else:
                if self.uses_snipe_state:
                    index = None
                    for sl, s_p in enumerate(cur_snipe):
                        s_i = self.snipe_indices[sl]
                        if s_p == target and not (state.done & (1 << s_i)) and self.events[s_i].id == record.get("事件ID"):
                            index = s_i
                            break
                    if index is None:
                        ns_cands = self.non_snipe_events_at.get(target, ())
                        index = next(
                            (i for i in ns_cands if self.events[i].id == record.get("事件ID")),
                            ns_cands[0] if ns_cands else None,
                        )
                    if index is None:
                        raise ValueError((step, "invalid event input", target))
                else:
                    ev_cands = self.events_at.get(target, ())
                    if not ev_cands:
                        raise ValueError((step, "invalid event input", target))
                    index = next(
                        (i for i in ev_cands if self.events[i].id == record.get("事件ID")),
                        ev_cands[0],
                    )
                if (
                    position != tuple(record["起格"])
                    or (target, record["接触方向"]) not in self.neighbors[position]
                    or (state.done & (1 << index))
                    or self.events[index].id != record["事件ID"]
                    or self.events[index].kind != record["类别"]
                ):
                    raise ValueError((step, "invalid event input", target))
                if self.events[index].kind == "toll" and (
                    record.get("花费"), record.get("货币")
                ) != (self.events[index].value, "gold"):
                    raise ValueError((step, "toll payment differs", target))
                sn_arg = cur_snipe if self.uses_snipe_state else None
                if self.battle_choices and index in self.battle_choices:
                    c_idx = record.get("加点选项")
                    if type(c_idx) is not int or not (0 <= c_idx < len(self.battle_choices[index])):
                        raise ValueError((step, "invalid battle choice", target))
                    state = self.resolve(
                        state, index, position, walk_loss=walk_loss,
                        choice_idx=c_idx, snipe_pos=sn_arg,
                    )
                else:
                    state = (
                        self.resolve(state, index, position, walk_loss=walk_loss, snipe_pos=sn_arg)
                        if (walk_loss or sn_arg is not None)
                        else self.resolve(state, index, position)
                    )

            if state is None or (
                state.hp,
                state.hp - previous_hp,
                state.attack,
                state.defense,
                state.ward,
                state.xp,
                state.rank,
                state.keys,
                state.at,
            ) != (
                record["HP"],
                record["HP变化"],
                record["攻"],
                record["防"],
                record["魔防"],
                record["EXP"],
                record["境界"],
                tuple(record["钥匙"]),
                tuple(record["结算落点"]),
            ):
                raise ValueError((step, "event result differs", target))

            if self.uses_gold_state or isinstance(state, IRState):
                _verify_economy_field(
                    record, "金币", state.gold, step,
                    required=require_economy or self.uses_gold_state or bool(self.shops),
                )
            if self.shops and state.shop_counts != tuple(record["商店计数"]):
                raise ValueError((step, "shop state result differs", target))
            elif self.uses_gold_state and "商店计数" in record and state.shop_counts != tuple(record["商店计数"]):
                raise ValueError((step, "currency state result differs", target))
            if self.uses_lp_state or "属性点" in record:
                if getattr(state, "lp", 0) != record.get("属性点"):
                    raise ValueError((step, "level point state differs", target))
            if self.uses_equip_state or "装备" in record:
                if getattr(state, "equips", ()) != tuple(tuple(x) for x in record.get("装备", ())):
                    raise ValueError((step, "equip state differs", target))
            if self.uses_bomb_state or "炸弹" in record:
                if getattr(state, "bombs", 0) != record.get("炸弹"):
                    raise ValueError((step, "bomb state differs", target))
            if self.uses_wand_state or "生命魔杖" in record:
                if getattr(state, "wands", 0) != record.get("生命魔杖"):
                    raise ValueError((step, "wand state differs", target))
            if self.uses_hatred_state or "仇恨" in record:
                _verify_economy_field(
                    record, "仇恨", getattr(state, "hatred", 0), step,
                    required=require_economy and self.uses_hatred_state,
                )
            if self.uses_tool_state or "道具库存" in record:
                raw_tools = record.get("道具库存")
                if not isinstance(raw_tools, (list, tuple)) or any(type(x) is not int for x in raw_tools):
                    raise ValueError((step, "tool state differs", target))
                if getattr(state, "tools", ()) != tuple(raw_tools):
                    raise ValueError((step, "tool state differs", target))

            if record["类别"] == "shop":
                kind = "shop"
            elif record["类别"] == "use_bomb":
                kind = "use_bomb"
            elif record["类别"] == "use_wand":
                kind = "use_wand"
            elif record["类别"] == "use_tool":
                kind = "use_tool"
            elif record["类别"] in ("use_break", "use_fly", "use_jump", "use_open_floor_doors"):
                kind = record["类别"]
            else:
                kind = self.events[index].kind
            if kind in counts:
                counts[kind] += 1
            lowest = min(lowest, state.hp)
        if state.at != self.exit_at or (state.done & self.required) != self.required:
            raise ValueError("incomplete route")
        return state, counts, lowest

"""Optional PyO3 Rust acceleration bridge with graceful pure-Python fallback."""
import os

from .ir import IRState, _key_pairs
from .lightq_sample import Node, State

_DIFF_MAP = {"hard": 0, "normal": 1, "easy": 2}
_CURRENCY_MAP = {"gold": 0, "xp": 1, "lp": 2}
_PRICING_MAP = {"fixed": 0, "linear": 1, "quadratic": 2, "square": 3}


def _try_import_rust():
    if os.environ.get("MOTA_DISABLE_RUST") in ("1", "true", "TRUE"):
        return None
    try:
        from . import _rust_core
        return _rust_core
    except ImportError:
        return None


_EXT = _try_import_rust()
HAS_RUST_CORE = _EXT is not None


def int_to_le_bytes(mask: int, nbytes: int) -> bytes:
    """Serialize non-negative Python bitmask integer into fixed-length LE bytes."""
    if mask <= 0:
        return b"\x00" * nbytes
    needed = (mask.bit_length() + 7) // 8
    raw = mask.to_bytes(max(needed, nbytes), "little")
    return raw[:nbytes]


def le_bytes_to_int(data: bytes) -> int:
    """Deserialize fixed-length LE bytes back into a Python bitmask integer."""
    return int.from_bytes(data, "little")


def encode_enemy_tuple(enemy):
    """Pack 7-, 8-, 9-, or 10-tuple StaticTowerIR enemy template for Rust FFI."""
    if len(enemy) >= 8:
        hp, enemy_attack, enemy_defense, xp, first, magic, hits, solid_gap = enemy[:8]
        gold = enemy[8] if len(enemy) > 8 else 0
        extra = enemy[9] if len(enemy) > 9 else None
    else:
        hp, enemy_attack, enemy_defense, xp, first, magic, hits = enemy
        solid_gap = 0
        gold = 0
        extra = None

    if isinstance(magic, bool):
        magic_kind = 1 if magic else 0
        magic_ratio = 0.0
    else:
        magic_kind = 2
        magic_ratio = float(magic)

    if extra:
        if len(extra) >= 5:
            break_armor, counter_ratio, counter_mode, purge_ratio, fixed_dmg = extra[:5]
        else:
            break_armor, counter_ratio, counter_mode, purge_ratio = extra
            fixed_dmg = 0
        extra_tup = (
            True,
            float(break_armor),
            float(counter_ratio),
            int(counter_mode),
            float(purge_ratio),
            int(fixed_dmg),
        )
    else:
        extra_tup = (False, 0.0, 0.0, 0, 0.0, 0)

    base_tup = (
        int(hp),
        int(enemy_attack),
        int(enemy_defense),
        int(xp),
        int(first),
        int(magic_kind),
        float(magic_ratio),
        int(hits),
        int(solid_gap),
        int(gold),
    )
    return (base_tup, extra_tup)


def battle_loss_direct(enemy, attack, defense, ward, use_ward=True, difficulty="hard"):
    """Compute battle HP loss for an arbitrary enemy tuple via Rust kernel."""
    if _EXT is None:
        raise RuntimeError("Rust core extension is not loaded")
    return _EXT.battle_loss_direct(
        encode_enemy_tuple(enemy),
        int(attack),
        int(defense),
        int(ward),
        bool(use_ward),
        _DIFF_MAP.get(difficulty, 0),
    )


class RustTowerBridge:
    """One-shot compiled Rust tower tables + bit-exact differential test wrapper."""

    def __init__(
        self,
        raw_core,
        tower,
        cell_to_id,
        id_to_cell,
        event_bytes,
        group_bytes,
        use_ir_state,
        uses_equip_state,
    ):
        self.core = raw_core
        self.tower = tower
        self.cell_to_id = cell_to_id
        self.id_to_cell = id_to_cell
        self.event_bytes = event_bytes
        self.group_bytes = group_bytes
        self._use_ir_state = use_ir_state
        self._uses_equip_state = uses_equip_state

    @classmethod
    def from_analysis(cls, tower, analysis):
        """Compile flat Rust tables from StaticTowerIR and TowerAnalysis."""
        if _EXT is None:
            raise RuntimeError("Rust core extension is not loaded")

        num_events = len(tower.events)
        num_groups = len(getattr(tower, "groups", ()))
        event_bytes = max(1, (num_events + 7) // 8)
        group_bytes = max(1, (num_groups + 7) // 8)

        cells = sorted(tower.parts.keys())
        cell_to_id = {c: i for i, c in enumerate(cells)}
        id_to_cell = list(cells)
        for extra_c in (tower.initial.at, tower.exit_at, tower.boss_at, *(tower.cells or ())):
            if extra_c is not None and extra_c not in cell_to_id:
                cell_to_id[extra_c] = len(id_to_cell)
                id_to_cell.append(extra_c)
        for opts in getattr(analysis, "adj_origins", ()):
            for _, pos in opts:
                if pos not in cell_to_id:
                    cell_to_id[pos] = len(id_to_cell)
                    id_to_cell.append(pos)
        for s_opts in getattr(analysis, "shop_adj_origins", ()):
            for _, pos in s_opts:
                if pos not in cell_to_id:
                    cell_to_id[pos] = len(id_to_cell)
                    id_to_cell.append(pos)

        cell_to_group = [tower.parts.get(c, -1) for c in id_to_cell]
        exit_cell = cell_to_id[tower.exit_at]

        event_specs = []
        for e in tower.events:
            k = e.kind
            v = e.value
            if k == "monster":
                event_specs.append((0, encode_enemy_tuple(v), 0, 0, 0, 0, 0, []))
            elif k == "stat":
                pairs = (v,) if (type(v[0]) is int or isinstance(v[0], int)) else v
                da = dd = dw = 0
                for stat_id, gain in pairs:
                    if stat_id == 2:
                        da += int(gain)
                    elif stat_id == 3:
                        dd += int(gain)
                    elif stat_id == 5:
                        dw += int(gain)
                    else:
                        raise ValueError(f"Unsupported stat {stat_id}")
                event_specs.append((1, None, da, dd, dw, 0, 0, []))
            elif k == "hp":
                event_specs.append((2, None, 0, 0, 0, int(v), 0, []))
            elif k == "gold":
                event_specs.append((3, None, 0, 0, 0, int(v), 0, []))
            elif k == "lp":
                event_specs.append((4, None, 0, 0, 0, int(v), 0, []))
            elif k == "toll":
                event_specs.append((5, None, 0, 0, 0, int(v), 0, []))
            elif k == "key":
                kp = [(int(c), int(q)) for c, q in _key_pairs(v)]
                event_specs.append((6, None, 0, 0, 0, 0, 0, kp))
            elif k == "door":
                event_specs.append((7, None, 0, 0, 0, 0, int(v), []))
            elif k == "equip":
                slot, ea, ed, ew = v
                event_specs.append((8, None, int(ea), int(ed), int(ew), 0, int(slot), []))
            elif k == "goal":
                event_specs.append((9, None, 0, 0, 0, 0, 0, []))
            elif k == "item":
                event_specs.append((10, None, 0, 0, 0, 0, 0, []))
            else:
                event_specs.append((11, None, 0, 0, 0, 0, 0, []))

        prereqs = getattr(tower, "event_prereqs", None) or {}
        prereq_pairs = [
            (int(idx), int_to_le_bytes(mask, event_bytes))
            for idx, mask in prereqs.items()
            if mask
        ]

        growth = [
            (int(t), int(a), int(d), int(m))
            for t, a, d, m in getattr(tower, "growth", ())
        ]

        shop_specs = []
        for sh in getattr(tower, "shops", ()):
            pkind = _PRICING_MAP.get(sh.pricing[0], 0)
            p1 = int(sh.pricing[1]) if len(sh.pricing) > 1 else 0
            p2 = int(sh.pricing[2]) if len(sh.pricing) > 2 else 0
            opts = [
                (
                    None if o.cost is None else int(o.cost),
                    int(o.hp),
                    int(o.attack),
                    int(o.defense),
                    int(o.ward),
                    [(int(c), int(q)) for c, q in getattr(o, "keys", ())],
                )
                for o in sh.options
            ]
            shop_specs.append((
                _CURRENCY_MAP[sh.currency],
                pkind,
                p1,
                p2,
                int(sh.counter_id),
                bool(sh.remote),
                opts,
            ))

        edges_bytes = [int_to_le_bytes(m, group_bytes) for m in getattr(tower, "edges", ())]
        group_contact_bytes = [
            int_to_le_bytes(m, event_bytes)
            for m in getattr(analysis, "group_contact_mask", ())
        ]
        event_group = [int(g) for g in getattr(analysis, "event_group", ())]
        event_block_bytes = [
            int_to_le_bytes(m, group_bytes)
            for m in getattr(analysis, "event_block_bit", ())
        ]
        extra_blocked_pairs = [
            (int(gbit.bit_length() - 1), int_to_le_bytes(req, event_bytes))
            for gbit, req in getattr(analysis, "_extra_blocked", ())
        ]
        gate_grp = getattr(analysis, "gate_grp", -1)
        gate_opt = None if gate_grp is None or gate_grp < 0 else int(gate_grp)

        adj_origins = [
            [(int(gbit.bit_length() - 1), int(cell_to_id[pos])) for gbit, pos in opts]
            for opts in getattr(analysis, "adj_origins", ())
        ]

        asym_src = getattr(analysis, "_asym_src_mask", 0)
        has_complex_blocked = bool(asym_src < 0)
        asym_src_u = 0 if asym_src < 0 else asym_src
        perm_src = getattr(analysis, "_perm_src_mask", 0)
        asym_req_pairs = [
            (
                int(ubit.bit_length() - 1),
                None if req < 0 else int_to_le_bytes(req, group_bytes),
            )
            for ubit, req in getattr(analysis, "_asym_reqs", ())
        ]

        monster_group_specs = [
            (encode_enemy_tuple(val), int_to_le_bytes(mask, event_bytes))
            for val, mask in getattr(analysis, "_monster_value_masks", ())
        ]

        num_keys = len(tower.initial.keys)
        num_counters = len(getattr(tower.initial, "shop_counts", ()))
        uses_equip_state = bool(getattr(tower, "uses_equip_state", False))
        num_equip_slots = len(getattr(tower.initial, "equips", ()))
        use_ir_state = bool(
            getattr(tower, "uses_gold_state", False)
            or getattr(tower, "uses_lp_state", False)
            or uses_equip_state
            or isinstance(tower.initial, IRState)
        )
        boss_idx = tower.event_at.get(tower.boss_at) if getattr(tower, "boss_at", None) is not None else None

        raw = _EXT.PyRustTowerCore(
            num_events,
            num_groups,
            num_keys,
            num_counters,
            num_equip_slots,
            event_bytes,
            group_bytes,
            _DIFF_MAP.get(getattr(tower, "difficulty", "hard"), 0),
            bool(getattr(tower, "use_ward", True)),
            bool(getattr(tower, "_zero_keys_on_exit", False)),
            bool(getattr(analysis, "is_symmetric", True)),
            has_complex_blocked,
            boss_idx,
            exit_cell,
            event_specs,
            prereq_pairs,
            growth,
            shop_specs,
            int_to_le_bytes(getattr(tower, "required", 0), event_bytes),
            int_to_le_bytes(getattr(tower, "sentries", 0), event_bytes),
            edges_bytes,
            group_contact_bytes,
            event_group,
            event_block_bytes,
            extra_blocked_pairs,
            gate_opt,
            cell_to_group,
            adj_origins,
            int_to_le_bytes(asym_src_u, group_bytes),
            int_to_le_bytes(perm_src, group_bytes),
            asym_req_pairs,
            int_to_le_bytes(getattr(analysis, "_collect_skip_mask", 0), event_bytes),
            int_to_le_bytes(getattr(analysis, "_free_item_mask", 0), event_bytes),
            int_to_le_bytes(getattr(analysis, "_other_free_mask", 0), event_bytes),
            monster_group_specs,
        )
        return cls(
            raw,
            tower,
            cell_to_id,
            id_to_cell,
            event_bytes,
            group_bytes,
            use_ir_state,
            uses_equip_state,
        )

    def bit_tier(self) -> str:
        return self.core.bit_tier()

    def state_size_bytes(self) -> int:
        return self.core.state_size_bytes()

    def _encode_state(self, state):
        is_ir = isinstance(state, IRState)
        return (
            self.cell_to_id[state.at],
            int(state.hp),
            int(state.attack),
            int(state.defense),
            int(state.ward),
            int(state.xp),
            int(state.rank),
            [int(k) for k in state.keys],
            int_to_le_bytes(state.done, self.event_bytes),
            int(state.gold if is_ir else getattr(state, "gold", 0)),
            [int(c) for c in (state.shop_counts if is_ir else getattr(state, "shop_counts", ()))],
            int(state.lp if is_ir else getattr(state, "lp", 0)),
            [(int(a), int(d), int(w)) for a, d, w in (state.equips if is_ir else getattr(state, "equips", ()))],
        )

    def _decode_state(self, tup, force_ir=False):
        (at_cell, hp, atk, df, wd, xp, rank, keys, done_b), (gold, sc, lp, equips) = tup
        at = self.id_to_cell[at_cell]
        done = le_bytes_to_int(done_b)
        keys_t = tuple(keys)
        if self._use_ir_state or force_ir:
            eq_t = tuple(tuple(x) for x in equips) if (self._uses_equip_state or equips) else ()
            return IRState(
                at=at,
                hp=hp,
                attack=atk,
                defense=df,
                ward=wd,
                xp=xp,
                rank=rank,
                keys=keys_t,
                done=done,
                gold=gold,
                shop_counts=tuple(sc),
                lp=lp,
                equips=eq_t,
            )
        return State(at, hp, atk, df, wd, xp, rank, keys_t, done)

    def battle_loss(self, event_idx, attack, defense, ward):
        return self.core.battle_loss(event_idx, int(attack), int(defense), int(ward))

    def init_reach(self, done, start):
        vb, rcb, bb = self.core.init_reach(
            int_to_le_bytes(done, self.event_bytes),
            self.cell_to_id[start],
        )
        return le_bytes_to_int(vb), le_bytes_to_int(rcb), le_bytes_to_int(bb)

    def step_reach_inc(self, done_next, start_next, vis, raw_contacts, blocked, idx):
        vb, rcb, bb = self.core.step_reach_inc(
            int_to_le_bytes(done_next, self.event_bytes),
            self.cell_to_id[start_next],
            int_to_le_bytes(vis, self.group_bytes),
            int_to_le_bytes(raw_contacts, self.event_bytes),
            int_to_le_bytes(blocked, self.group_bytes),
            int(idx),
        )
        return le_bytes_to_int(vb), le_bytes_to_int(rcb), le_bytes_to_int(bb)

    def resolve(self, state, index, origin):
        args = self._encode_state(state)
        out = self.core.resolve(*args, int(index), self.cell_to_id[origin])
        if out is None:
            return None
        return self._decode_state(out, force_ir=isinstance(state, IRState))

    def resolve_shop(self, state, shop_idx, option_idx, origin):
        args = self._encode_state(state)
        out = self.core.resolve_shop(*args, int(shop_idx), int(option_idx), self.cell_to_id[origin])
        if out is None:
            return None
        return self._decode_state(out, force_ir=True)

    def collect_free(self, node, vis, raw_contacts, blocked, allowed_mask=None):
        args = self._encode_state(node.state)
        allowed_b = None if allowed_mask is None else int_to_le_bytes(allowed_mask, self.event_bytes)
        st_tup, vb, rcb, bb, taken = self.core.collect_free(
            *args,
            int_to_le_bytes(vis, self.group_bytes),
            int_to_le_bytes(raw_contacts, self.event_bytes),
            int_to_le_bytes(blocked, self.group_bytes),
            allowed_b,
        )
        final_state = self._decode_state(st_tup, force_ir=isinstance(node.state, IRState))
        cur_node = node
        if taken:
            cur_node = Node(final_state, node, taken[-1])
        return (
            cur_node,
            le_bytes_to_int(vb),
            le_bytes_to_int(rcb),
            le_bytes_to_int(bb),
            list(taken),
        )

    def bench_trajectory(self, state, actions, iterations):
        """Run pure-Rust no-GIL trajectory benchmark returning (elapsed_s, ops, checksum)."""
        args = self._encode_state(state)
        encoded_actions = [
            (int(kind), int(a), int(b), int(self.cell_to_id[origin]))
            for kind, a, b, origin in actions
        ]
        return self.core.bench_trajectory(*args, encoded_actions, int(iterations))

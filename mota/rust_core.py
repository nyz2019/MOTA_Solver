"""Optional PyO3 Rust acceleration bridge with graceful pure-Python fallback."""
import os
from time import perf_counter

from .ir import IRState, _key_pairs
from .lightq_sample import Node, State

_DIFF_MAP = {"hard": 0, "normal": 1, "easy": 2}
_CURRENCY_MAP = {"gold": 0, "xp": 1, "lp": 2}
_PRICING_MAP = {"fixed": 0, "linear": 1, "quadratic": 2, "square": 3}

_I64_MIN = -(1 << 63)
_I64_MAX = (1 << 63) - 1
_I32_MIN = -(1 << 31)
_I32_MAX = (1 << 31) - 1
_U32_MAX = (1 << 32) - 1


def _fits_i64(val) -> bool:
    return _I64_MIN <= int(val) <= _I64_MAX


def _fits_i32(val) -> bool:
    return _I32_MIN <= int(val) <= _I32_MAX


def _clamp_i64(val) -> int:
    iv = int(val)
    if iv > _I64_MAX:
        return _I64_MAX
    if iv < _I64_MIN:
        return _I64_MIN
    return iv


def _state_fits_rust_int_bounds(state) -> bool:
    if not (
        _fits_i64(state.hp)
        and _fits_i64(state.attack)
        and _fits_i64(state.defense)
        and _fits_i64(state.ward)
        and _fits_i64(state.xp)
        and _fits_i64(getattr(state, "gold", 0))
        and _fits_i64(getattr(state, "lp", 0))
    ):
        return False
    for k in state.keys:
        if not _fits_i32(k):
            return False
    for c in getattr(state, "shop_counts", ()):
        if not (0 <= int(c) <= _U32_MAX):
            return False
    for eq in getattr(state, "equips", ()):
        if not (_fits_i64(eq[0]) and _fits_i64(eq[1]) and _fits_i64(eq[2])):
            return False
    for tq in getattr(state, "tools", ()):
        if not _fits_i32(tq):
            return False
    return True


def _enemy_fits_i64(enemy) -> bool:
    if len(enemy) >= 8:
        hp, atk, df, xp, first, _magic, hits, solid_gap = enemy[:8]
        gold = enemy[8] if len(enemy) > 8 else 0
        extra = enemy[9] if len(enemy) > 9 else None
    else:
        hp, atk, df, xp, first, _magic, hits = enemy
        solid_gap = 0
        gold = 0
        extra = None
    if not (
        _fits_i64(hp)
        and _fits_i64(atk)
        and _fits_i64(df)
        and _fits_i64(xp)
        and _fits_i64(first)
        and _fits_i64(hits)
        and _fits_i64(solid_gap)
        and _fits_i64(gold)
    ):
        return False
    if extra and len(extra) >= 5 and not _fits_i64(extra[4]):
        return False
    return True


def _tower_static_fits_rust_int_bounds(tower, analysis=None) -> bool:
    init = tower.initial
    if not _state_fits_rust_int_bounds(init):
        return False

    max_hp = max(0, int(init.hp))
    max_atk = max(0, int(init.attack))
    max_def = max(0, int(init.defense))
    max_ward = max(0, int(init.ward))
    max_xp = max(0, int(init.xp))
    max_gold = max(0, int(getattr(init, "gold", 0)))
    max_lp = max(0, int(getattr(init, "lp", 0)))
    max_keys = [max(0, int(k)) for k in init.keys]
    scale_factors = []
    pct_factors = []

    for e in tower.events:
        k = e.kind
        v = e.value
        if k == "monster":
            if not _enemy_fits_i64(v):
                return False
            ex_xp = int(v[3])
            ex_gold = int(v[8]) if len(v) > 8 else 0
            if ex_xp > 0:
                max_xp += ex_xp
            if ex_gold > 0:
                max_gold += ex_gold
        elif k == "stat":
            pairs = (v,) if (type(v[0]) is int or isinstance(v[0], int)) else v
            da = dd = dw = 0
            for stat_id, gain in pairs:
                ig = int(gain)
                if not _fits_i64(ig):
                    return False
                if stat_id == 2:
                    da += ig
                elif stat_id == 3:
                    dd += ig
                elif stat_id == 5:
                    dw += ig
            if not (_fits_i64(da) and _fits_i64(dd) and _fits_i64(dw)):
                return False
            if da > 0:
                max_atk += da
            if dd > 0:
                max_def += dd
            if dw > 0:
                max_ward += dw
        elif k == "hp":
            iv = int(v)
            if not _fits_i64(iv):
                return False
            if iv > 0:
                max_hp += iv
        elif k == "gold":
            iv = int(v)
            if not _fits_i64(iv):
                return False
            if iv > 0:
                max_gold += iv
        elif k == "lp":
            iv = int(v)
            if not _fits_i64(iv):
                return False
            if iv > 0:
                max_lp += iv
        elif k == "toll":
            iv = int(v)
            if not _fits_i64(iv):
                return False
            if iv < 0:
                max_gold += -iv
        elif k == "key":
            for c, q in _key_pairs(v):
                ci, qi = int(c), int(q)
                if not _fits_i32(qi):
                    return False
                if 0 <= ci < len(max_keys) and qi > 0:
                    max_keys[ci] += qi
        elif k == "equip":
            _slot, ea, ed, ew = v
            if not (_fits_i64(ea) and _fits_i64(ed) and _fits_i64(ew)):
                return False
            if ea > 0:
                max_atk += int(ea)
            if ed > 0:
                max_def += int(ed)
            if ew > 0:
                max_ward += int(ew)
        elif k == "scale":
            if any(not _fits_i64(x) for x in v):
                return False
            scale_factors.append(tuple(int(x) for x in v))
        elif k == "trade":
            _cur_s, cost, dh, da, dd, dw, kd = v[:7]
            if not (
                _fits_i64(cost)
                and _fits_i64(dh)
                and _fits_i64(da)
                and _fits_i64(dd)
                and _fits_i64(dw)
            ):
                return False
            icost = int(cost)
            if icost < 0:
                if _cur_s == "gold":
                    max_gold += -icost
                elif _cur_s == "xp":
                    max_xp += -icost
                elif _cur_s == "lp":
                    max_lp += -icost
            if dh > 0:
                max_hp += int(dh)
            if da > 0:
                max_atk += int(da)
            if dd > 0:
                max_def += int(dd)
            if dw > 0:
                max_ward += int(dw)
            if kd:
                for c, q in _key_pairs(kd):
                    ci, qi = int(c), int(q)
                    if not _fits_i32(qi):
                        return False
                    if 0 <= ci < len(max_keys) and qi > 0:
                        max_keys[ci] += qi
            if len(v) > 7 and v[7]:
                for ts, tq in v[7]:
                    if not (0 <= int(ts) < 64 and _fits_i32(tq)):
                        return False
        elif k == "tool":
            t_slot, t_qty = v
            if not (0 <= int(t_slot) < 64 and _fits_i32(t_qty)):
                return False
        elif k == "stat_reset":
            nhp, natk, ndef, nward = v
            for sv in (nhp, natk, ndef, nward):
                if sv is not None and not _fits_i64(sv):
                    return False
            if nhp is not None and int(nhp) > max_hp:
                max_hp = int(nhp)
            if natk is not None and int(natk) > max_atk:
                max_atk = int(natk)
            if ndef is not None and int(ndef) > max_def:
                max_def = int(ndef)
            if nward is not None and int(nward) > max_ward:
                max_ward = int(nward)
        elif k == "pct_stat":
            if len(v) < 4 or any(not _fits_i64(x) for x in v[:4]):
                return False
            atk_n, atk_d, def_n, def_d = (int(x) for x in v[:4])
            if (atk_n != 0 and atk_d == 0) or (def_n != 0 and def_d == 0):
                return False
            pct_factors.append((atk_n, atk_d, def_n, def_d))
        elif k == "gauntlet":
            for ge in v:
                if not _enemy_fits_i64(ge):
                    return False
                gx = int(ge[3])
                gg = int(ge[8]) if len(ge) > 8 else 0
                if gx > 0:
                    max_xp += gx
                if gg > 0:
                    max_gold += gg

    for t, a, d, m in getattr(tower, "growth", ()):
        if not (_fits_i64(t) and _fits_i64(a) and _fits_i64(d) and _fits_i64(m)):
            return False
        if a > 0:
            max_atk += int(a)
        if d > 0:
            max_def += int(d)
        if m > 0:
            max_ward += int(m)

    for _target_idx, muts in getattr(tower, "enemy_mutations", {}).items():
        mut_max_xp = 0
        mut_max_gold = 0
        for _trig_bit, val in muts:
            if not _enemy_fits_i64(val):
                return False
            mut_max_xp = max(mut_max_xp, int(val[3]))
            mut_max_gold = max(mut_max_gold, int(val[8]) if len(val) > 8 else 0)
        max_xp += mut_max_xp
        max_gold += mut_max_gold

    init_sc = tuple(getattr(init, "shop_counts", ()))
    shops = getattr(tower, "shops", ())
    # Pass 1: validate shop literals and account for negative-cost currency inflows (e.g. key-sell shops).
    for sh in shops:
        pkind = sh.pricing[0]
        p1 = int(sh.pricing[1]) if len(sh.pricing) > 1 else 0
        p2 = int(sh.pricing[2]) if len(sh.pricing) > 2 else 0
        if not (_fits_i64(p1) and _fits_i64(p2)):
            return False
        for oi, opt in enumerate(sh.options):
            if opt.cost is not None and not _fits_i64(opt.cost):
                return False
            if not (
                _fits_i64(opt.hp)
                and _fits_i64(opt.attack)
                and _fits_i64(opt.defense)
                and _fits_i64(opt.ward)
            ):
                return False
            for _c, q in getattr(opt, "keys", ()):
                if not _fits_i32(q):
                    return False
            base_cost = sh.price(oi, init_sc)
            if base_cost < 0:
                if opt.cost is None and pkind in ("linear", "quadratic") and p2 > 0:
                    neg_buys = ((-base_cost) // p2) + 1
                else:
                    neg_keys = [(int(c), -int(q)) for c, q in getattr(opt, "keys", ()) if int(q) < 0]
                    if neg_keys:
                        neg_buys = min(
                            (max_keys[c] // need) if 0 <= c < len(max_keys) else 0
                            for c, need in neg_keys
                        )
                    elif opt.hp < 0:
                        neg_buys = max_hp // (-int(opt.hp))
                    else:
                        return False
                inflow = neg_buys * (-base_cost)
                if sh.currency == "gold":
                    max_gold += inflow
                elif sh.currency == "xp":
                    max_xp += inflow
                else:
                    max_lp += inflow

    # Pass 2: bound stat and key gains across all shop options using updated currency budgets.
    for sh in shops:
        pkind = sh.pricing[0]
        p2 = int(sh.pricing[2]) if len(sh.pricing) > 2 else 0
        cur_budget = (
            max_gold if sh.currency == "gold" else (max_xp if sh.currency == "xp" else max_lp)
        )
        for oi, opt in enumerate(sh.options):
            base_cost = sh.price(oi, init_sc)
            if base_cost > 0:
                max_buys = (cur_budget // base_cost) if cur_budget > 0 else 0
            elif opt.cost is None and pkind in ("linear", "quadratic") and p2 > 0:
                free_buys = ((-base_cost) // p2) + 1
                max_buys = free_buys + ((cur_budget // p2) if cur_budget > 0 else 0)
            else:
                neg_keys = [(int(c), -int(q)) for c, q in getattr(opt, "keys", ()) if int(q) < 0]
                if neg_keys:
                    max_buys = min(
                        (max_keys[c] // need) if 0 <= c < len(max_keys) else 0
                        for c, need in neg_keys
                    )
                elif opt.hp < 0:
                    max_buys = max_hp // (-int(opt.hp))
                else:
                    has_pos_gain = (
                        opt.hp > 0
                        or opt.attack > 0
                        or opt.defense > 0
                        or opt.ward > 0
                        or any(int(q) > 0 for _, q in getattr(opt, "keys", ()))
                    )
                    if has_pos_gain:
                        return False
                    max_buys = 0
            if max_buys > 0:
                if opt.hp > 0:
                    max_hp += max_buys * int(opt.hp)
                if opt.attack > 0:
                    max_atk += max_buys * int(opt.attack)
                if opt.defense > 0:
                    max_def += max_buys * int(opt.defense)
                if opt.ward > 0:
                    max_ward += max_buys * int(opt.ward)
                for c, q in getattr(opt, "keys", ()):
                    ci, qi = int(c), int(q)
                    if 0 <= ci < len(max_keys) and qi > 0:
                        max_keys[ci] += max_buys * qi

    for hp_n, hp_d, atk_n, atk_d, def_n, def_d, ward_n, ward_d in scale_factors:
        if hp_d > 0 and hp_n > hp_d:
            max_hp = (max_hp * hp_n) // hp_d
        if atk_d > 0 and atk_n > atk_d:
            max_atk = (max_atk * atk_n) // atk_d
        if def_d > 0 and def_n > def_d:
            max_def = (max_def * def_n) // def_d
        if ward_d > 0 and ward_n > ward_d:
            max_ward = (max_ward * ward_n) // ward_d

    for atk_n, atk_d, def_n, def_d in pct_factors:
        if atk_n > 0 and atk_d > 0:
            max_atk += (max_atk * atk_n) // atk_d + 1
        if def_n > 0 and def_d > 0:
            max_def += (max_def * def_n) // def_d + 1
    if getattr(tower, "atk_double_rules", ()):
        max_atk *= 2

    if not (
        max_hp <= _I64_MAX
        and max_atk <= _I64_MAX
        and max_def <= _I64_MAX
        and max_ward <= _I64_MAX
        and max_xp <= _I64_MAX
        and max_gold <= _I64_MAX
        and max_lp <= _I64_MAX
    ):
        return False
    if any(mk > _I32_MAX for mk in max_keys):
        return False

    if analysis is not None:
        fs = getattr(analysis, "final_stats", (0, 0, 0))
        if any(not _fits_i64(x) for x in fs):
            return False
        for rc in getattr(analysis, "rank_caps", {}).values():
            if any(not _fits_i64(x) for x in rc):
                return False
    return True


def tower_fits_rust_int_bounds(
    tower, analysis=None, start_node=None, hp_bound_gt=None, start_nodes=None
) -> bool:
    """Return True iff tower, analysis, and dynamic root safely fit Rust i64/i32 bounds."""
    if analysis is not None:
        cached = getattr(analysis, "_rust_int_bounds_ok", None)
        if cached is None:
            cached = _tower_static_fits_rust_int_bounds(tower, analysis)
            analysis._rust_int_bounds_ok = cached
        if not cached:
            return False
    else:
        if not _tower_static_fits_rust_int_bounds(tower, None):
            return False
    if start_node is not None and not _state_fits_rust_int_bounds(start_node.state):
        return False
    if start_nodes:
        for sn in start_nodes:
            if not _state_fits_rust_int_bounds(sn.state):
                return False
    if hp_bound_gt is not None and not _fits_i64(hp_bound_gt):
        return False
    return True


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


def _ev_key_qty(val, color: int) -> int:
    return sum(qty for kc, qty in _key_pairs(val) if kc == color)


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
        if len(extra) >= 7:
            break_armor, counter_ratio, counter_mode, purge_ratio, fixed_dmg, vamp_ratio, vamp_add = extra[:7]
        elif len(extra) >= 6:
            break_armor, counter_ratio, counter_mode, purge_ratio, fixed_dmg, vamp_ratio = extra[:6]
            vamp_add = False
        elif len(extra) >= 5:
            break_armor, counter_ratio, counter_mode, purge_ratio, fixed_dmg = extra[:5]
            vamp_ratio = 0.0
            vamp_add = False
        else:
            break_armor, counter_ratio, counter_mode, purge_ratio = extra
            fixed_dmg = 0
            vamp_ratio = 0.0
            vamp_add = False
        extra_tup = (
            True,
            float(break_armor),
            float(counter_ratio),
            int(counter_mode),
            float(purge_ratio),
            int(fixed_dmg),
            float(vamp_ratio),
            bool(vamp_add),
        )
    else:
        extra_tup = (False, 0.0, 0.0, 0, 0.0, 0, 0.0, False)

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


def pack_mask_u32_f64(mask: int) -> list:
    """Encode an arbitrary non-negative Python bitmask into lossless u32 f64 limbs."""
    im = int(mask or 0)
    if im <= 0:
        return [0.0]
    limbs = []
    while im:
        limbs.append(float(im & 0xFFFFFFFF))
        im >>= 32
    return [float(len(limbs)), *limbs]


def encode_heur_spec(spec):
    """Convert Python _rust_heur_spec tuple into Rust FFI PyHeurSpecTuple."""
    kind = spec[0]
    if kind == "dynamic":
        _, gamma, key_scale, dyn_sort, opt_pen, gold_discount, atk_pref = spec
        pen_arg = [float(x) for x in opt_pen] if opt_pen is not None else None
        return (0, (float(gamma), float(key_scale), float(gold_discount), float(atk_pref)), bool(dyn_sort), pen_arg)
    if kind == "shop_exchange":
        _, atk_mult, def_mult, key_cost_scale, gold_mult = spec
        return (1, (float(atk_mult), float(def_mult), float(key_cost_scale), float(gold_mult)), False, None)
    if kind == "shop_exchange_horizon":
        _, atk_mult, def_mult, key_cost_scale, gold_mult = spec
        return (5, (float(atk_mult), float(def_mult), float(key_cost_scale), float(gold_mult)), False, None)
    if kind == "shop_exchange_concave":
        _, atk_mult, def_mult, key_cost_scale, gold_mult, horizon_decay, concave_beta, concave_ratio = spec
        return (
            6,
            (float(atk_mult), float(def_mult), float(key_cost_scale), float(gold_mult)),
            bool(horizon_decay),
            [float(concave_beta), float(concave_ratio)],
        )
    if kind == "shop_exchange_marginal":
        _, atk_mult, def_mult, key_cost_scale, gold_mult, horizon_decay, concave_beta, concave_ratio = spec
        return (
            7,
            (float(atk_mult), float(def_mult), float(key_cost_scale), float(gold_mult)),
            bool(horizon_decay),
            [float(concave_beta), float(concave_ratio)],
        )
    if kind == "smooth_stat":
        _, atk_mult, def_mult, ward_mult, key_weight = spec
        return (2, (float(atk_mult), float(def_mult), float(ward_mult), float(key_weight)), False, None)
    if kind == "max_ad_exchange":
        _, atk_bias, key_val_scale, hp_frac, cash_discount = spec
        return (4, (float(atk_bias), float(key_val_scale), float(hp_frac), float(cash_discount)), False, None)
    if kind == "stage_local_shop":
        _, atk_w, def_w, gold_rate, xp_rate, def_overflow_damp, params = spec
        return (
            8,
            (float(atk_w), float(def_w), float(gold_rate), float(xp_rate)),
            bool(def_overflow_damp),
            [float(x) for x in params],
        )
    return (3, (0.0, 0.0, 0.0, 0.0), False, None)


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
    """One-shot compiled Rust tower tables + Phase R1/R2 execution wrapper."""

    def __init__(
        self,
        raw_core,
        tower,
        analysis,
        cell_to_id,
        id_to_cell,
        event_bytes,
        group_bytes,
        use_ir_state,
        uses_equip_state,
        uses_tool_state,
    ):
        self.core = raw_core
        self.tower = tower
        self.analysis = analysis
        self.cell_to_id = cell_to_id
        self.id_to_cell = id_to_cell
        self.event_bytes = event_bytes
        self.group_bytes = group_bytes
        self._use_ir_state = use_ir_state
        self._uses_equip_state = uses_equip_state
        self._uses_tool_state = uses_tool_state

    @classmethod
    def from_analysis(cls, tower, analysis):
        """Compile flat Rust tables from StaticTowerIR and TowerAnalysis."""
        if _EXT is None:
            raise RuntimeError("Rust core extension is not loaded")

        num_events = len(tower.events)
        num_groups = max(
            len(getattr(tower, "groups", ())),
            len(getattr(tower, "edges", ())),
        )
        event_bytes = max(1, (num_events + 7) // 8)
        group_bytes = max(1, (num_groups + 7) // 8)

        cells = sorted(tower.parts.keys())
        cell_to_id = {c: i for i, c in enumerate(cells)}
        id_to_cell = list(cells)
        portals = getattr(tower, "portals", None) or {}
        ev_dests = getattr(tower, "event_dests", None) or {}
        extra_cells = [
            tower.initial.at,
            tower.exit_at,
            tower.boss_at,
            *(tower.cells or ()),
            *(e.at for e in tower.events),
            *(portals.get(e.at, e.at) for e in tower.events),
            *ev_dests.values(),
        ]
        for extra_c in extra_cells:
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
        gauntlet_specs = []
        trade_td_map = getattr(tower, "trade_tool_deltas", None) or {}
        for ev_idx, e in enumerate(tower.events):
            k = e.kind
            v = e.value
            if k == "monster":
                event_specs.append((0, encode_enemy_tuple(v), 0, 0, 0, 0, 0, [], []))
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
                event_specs.append((1, None, da, dd, dw, 0, 0, [], []))
            elif k == "hp":
                event_specs.append((2, None, 0, 0, 0, int(v), 0, [], []))
            elif k == "gold":
                event_specs.append((3, None, 0, 0, 0, int(v), 0, [], []))
            elif k == "lp":
                event_specs.append((4, None, 0, 0, 0, int(v), 0, [], []))
            elif k == "toll":
                event_specs.append((5, None, 0, 0, 0, int(v), 0, [], []))
            elif k == "key":
                kp = [(int(c), int(q)) for c, q in _key_pairs(v)]
                event_specs.append((6, None, 0, 0, 0, 0, 0, kp, []))
            elif k == "door":
                event_specs.append((7, None, 0, 0, 0, 0, int(v), [], []))
            elif k == "equip":
                slot, ea, ed, ew = v
                event_specs.append((8, None, int(ea), int(ed), int(ew), 0, int(slot), [], []))
            elif k == "goal":
                event_specs.append((9, None, 0, 0, 0, 0, 0, [], []))
            elif k == "item":
                event_specs.append((10, None, 0, 0, 0, 0, 0, [], []))
            elif k == "scale":
                event_specs.append((11, None, 0, 0, 0, 0, 0, [], [int(x) for x in v]))
            elif k == "trade":
                cur_s, cost, dh, da, dd, dw, kd = v[:7]
                kp = [(int(c), int(q)) for c, q in _key_pairs(kd)] if kd else []
                td = trade_td_map.get(e.at, ()) or (v[7] if len(v) > 7 else ())
                extra = [_CURRENCY_MAP.get(cur_s, 0), int(cost), int(dh), int(da), int(dd), int(dw)]
                for t_slot, t_qty in (td or ()):
                    extra.append(int(t_slot))
                    extra.append(int(t_qty))
                event_specs.append((12, None, 0, 0, 0, 0, 0, kp, extra))
            elif k == "tool":
                t_slot, t_qty = v
                event_specs.append((13, None, 0, 0, 0, int(t_qty), int(t_slot), [], []))
            elif k == "stat_reset":
                nhp, natk, ndef, nward = v
                extra = [
                    0 if nhp is None else 1,
                    0 if nhp is None else int(nhp),
                    0 if natk is None else 1,
                    0 if natk is None else int(natk),
                    0 if ndef is None else 1,
                    0 if ndef is None else int(ndef),
                    0 if nward is None else 1,
                    0 if nward is None else int(nward),
                ]
                event_specs.append((14, None, 0, 0, 0, 0, 0, [], extra))
            elif k == "pct_stat":
                event_specs.append((15, None, 0, 0, 0, 0, 0, [], [int(x) for x in v[:4]]))
            elif k == "breakable":
                event_specs.append((16, None, 0, 0, 0, 0, 0, [], []))
            elif k == "gauntlet":
                event_specs.append((17, None, 0, 0, 0, 0, 0, [], []))
                gauntlet_specs.append((int(ev_idx), [encode_enemy_tuple(ge) for ge in v]))
            else:
                event_specs.append((18, None, 0, 0, 0, 0, 0, [], []))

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
        shops = getattr(analysis, "shops", None)
        if shops is None:
            shops = getattr(tower, "shops", ())
        shop_unlock_mask = getattr(tower, "shop_unlock_mask", None) or {}
        for sidx, sh in enumerate(shops):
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
            u_mask = shop_unlock_mask.get(sidx, 0)
            u_mask_bytes = int_to_le_bytes(u_mask, event_bytes) if u_mask else None
            shop_specs.append((
                _CURRENCY_MAP[sh.currency],
                pkind,
                p1,
                p2,
                int(sh.counter_id),
                bool(sh.remote and getattr(sh, "remote_floors", None) is None),
                u_mask_bytes,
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
        init_sc = tuple(getattr(tower.initial, "shop_counts", ()))
        num_counters = len(init_sc)
        uses_equip_state = bool(getattr(tower, "uses_equip_state", False))
        num_equip_slots = len(getattr(tower.initial, "equips", ()))
        num_tool_slots = len(getattr(tower.initial, "tools", ()) or ())
        uses_tool_state = bool(getattr(tower, "uses_tool_state", False) or num_tool_slots > 0)
        use_ir_state = bool(
            getattr(tower, "uses_gold_state", False)
            or getattr(tower, "uses_lp_state", False)
            or uses_equip_state
            or uses_tool_state
            or isinstance(tower.initial, IRState)
        )
        boss_idx = tower.event_at.get(tower.boss_at) if getattr(tower, "boss_at", None) is not None else None

        # Phase R2 static data extraction
        is_full_clear = bool(getattr(analysis, "is_full_clear", True))
        has_shops = bool(getattr(analysis, "has_shops", False))
        has_tolls = bool(getattr(analysis, "has_tolls", False))
        r2_scalars = (
            is_full_clear,
            bool(getattr(analysis, "relaxed_keys", False)),
            has_shops,
            has_tolls,
            bool(getattr(analysis, "has_xp_shops", False)),
            bool(getattr(analysis, "has_gold_shops", False)),
            bool(getattr(analysis, "has_lp_shops", False)),
            bool(getattr(analysis, "has_nonmonotone_traits", False)),
            int(getattr(analysis, "total_work", 0)),
            int(tower.initial.rank),
            bool(getattr(analysis, "has_key_sell_shops", False)),
        )

        r2_stats_a = (
            int(tower.initial.attack),
            int(tower.initial.defense),
            int(tower.initial.ward),
            tuple(int(x) for x in getattr(analysis, "final_stats", (0, 0, 0))),
            _clamp_i64(getattr(analysis, "boss_final_loss", 0)),
            bool(getattr(analysis, "monotone_growth", True)),
        )

        min_cost = {}
        atk_rate = 0.0
        def_rate = 0.0
        for sh in shops:
            for oi, opt in enumerate(sh.options):
                c = sh.price(oi, init_sc)
                if c > 0:
                    min_cost[sh.currency] = min(c, min_cost.get(sh.currency, c))
                    if not getattr(opt, "keys", ()):
                        if getattr(opt, "attack", 0) > 0 and getattr(opt, "defense", 0) == 0:
                            atk_rate = max(atk_rate, opt.attack / c)
                        if getattr(opt, "defense", 0) > 0 and getattr(opt, "attack", 0) == 0:
                            def_rate = max(def_rate, opt.defense / c)
        def_scale = (atk_rate / def_rate) if (atk_rate > 0.0 and def_rate > 0.0) else 1.0
        max_toll = max((int(e.value) for e in tower.events if e.kind == "toll"), default=0) if has_tolls else 0
        max_pure_hp_buy = max(
            (int(opt.hp) for sh in shops for opt in sh.options
             if opt.hp > 0 and not opt.keys and opt.attack == 0 and opt.defense == 0 and opt.ward == 0),
            default=0,
        )
        min_shop_cost = [int(min_cost.get("gold", 0)), int(min_cost.get("xp", 0)), int(min_cost.get("lp", 0))]

        r2_stats_b = (
            float(getattr(analysis, "best_hp_per_gold", 0.0)),
            float(getattr(analysis, "best_hp_per_xp", 0.0)),
            float(getattr(analysis, "best_hp_per_lp", 0.0)),
            int(max_toll),
            float(def_scale),
            int(max_pure_hp_buy),
            min_shop_cost,
        )

        rank_caps_dict = getattr(analysis, "rank_caps", {})
        rank_caps = [
            tuple(int(x) for x in rank_caps_dict[r])
            for r in range(tower.initial.rank, len(growth) + 1)
            if r in rank_caps_dict
        ]
        group_contacts_list = [
            [int(ci) for ci in contacts.keys()]
            for contacts in getattr(tower, "contacts", ())
        ]
        group_shops = [
            [si for si in range(len(shops)) if sm & (1 << si)]
            for sm in getattr(analysis, "group_shop_mask", ())
        ]
        shop_vis_raw = getattr(analysis, "shop_vis_mask", ())
        shop_vis_mask_bytes = [
            int_to_le_bytes(m, group_bytes)
            for m in shop_vis_raw[: len(shops)]
        ]
        shop_adj_raw = getattr(analysis, "shop_adj_origins", ())
        shop_adj_origins = [
            [(int(gbit.bit_length() - 1), int(cell_to_id[pos])) for gbit, pos in opts]
            for opts in shop_adj_raw[: len(shops)]
        ]
        all_shop_vis_bytes = int_to_le_bytes(getattr(analysis, "_all_shop_vis_mask", 0), group_bytes)
        ever_c = getattr(analysis, "group_ever_contacts", None)
        group_ever_contacts_bytes = (
            [int_to_le_bytes(m, event_bytes) for m in ever_c]
            if ever_c is not None
            else []
        )
        r2_arrays = (
            [int(k) for k in tower.initial.keys],
            [int(c) for c in init_sc],
            rank_caps,
            group_contacts_list,
            group_shops,
            shop_vis_mask_bytes,
            shop_adj_origins,
            all_shop_vis_bytes,
            group_ever_contacts_bytes,
        )

        r2_masks_a = (
            int_to_le_bytes(getattr(analysis, "monster_mask", 0), event_bytes),
            int_to_le_bytes(getattr(analysis, "req_monster_mask", 0), event_bytes),
            int_to_le_bytes(getattr(analysis, "gem_mask", 0), event_bytes),
            int_to_le_bytes(getattr(analysis, "hp_mask", 0), event_bytes),
            int_to_le_bytes(getattr(analysis, "key_mask", 0), event_bytes),
            int_to_le_bytes(getattr(analysis, "door_mask", 0), event_bytes),
        )
        r2_masks_b = (
            int_to_le_bytes(getattr(analysis, "toll_mask", 0), event_bytes),
            int_to_le_bytes(getattr(analysis, "item_mask", 0), event_bytes),
            int_to_le_bytes(getattr(analysis, "work_mask", 0), event_bytes),
            int_to_le_bytes(getattr(analysis, "prereq_sources", 0), event_bytes),
            int_to_le_bytes(getattr(analysis, "mandatory_monsters", 0), event_bytes),
            int_to_le_bytes(getattr(analysis, "goal_guard_mask", 0), event_bytes),
            int_to_le_bytes(getattr(analysis, "boss_mask", 0), event_bytes),
            int_to_le_bytes(getattr(analysis, "mutated_monster_mask", 0), event_bytes),
            int_to_le_bytes(getattr(analysis, "scale_mask", 0), event_bytes),
            int_to_le_bytes(getattr(analysis, "paid_trade_mask", 0), event_bytes),
        )

        doors_by_color = getattr(analysis, "doors_by_color", ())
        mandatory_by_color = getattr(analysis, "mandatory_by_color", ())
        opt_door_masks_b = [
            int_to_le_bytes(dm & ~mm, event_bytes)
            for dm, mm in zip(doors_by_color, mandatory_by_color)
        ]
        disjoint_cuts_b = [
            [int_to_le_bytes(cm, event_bytes) for cm in cuts_c]
            for cuts_c in getattr(analysis, "disjoint_cuts", ())
        ]
        buyable_cols = getattr(analysis, "buyable_key_colors", ())
        buyable_key_colors = [c in buyable_cols for c in range(num_keys)]

        hp_vals = [int(e.value) if e.kind == "hp" else 0 for e in tower.events]
        xp_vals = [
            int(e.value[3]) if (e.kind == "monster" and i != boss_idx) else 0
            for i, e in enumerate(tower.events)
        ]
        fa, fd, fw = r2_stats_a[3]
        active_loss_mask = getattr(analysis, "mandatory_monsters", 0) | getattr(analysis, "boss_mask", 0)
        loss_vals = []
        for i, e in enumerate(tower.events):
            if e.kind == "monster" and (active_loss_mask & (1 << i)):
                l_val = tower.battle_loss(e.value, fa, fd, fw)
                loss_vals.append(_clamp_i64(l_val) if l_val is not None else 10**9)
            else:
                loss_vals.append(0)
        key_val_lists = [
            [_ev_key_qty(e.value, c) if e.kind == "key" else 0 for e in tower.events]
            for c in range(num_keys)
        ]
        r2_cuts = (
            [int_to_le_bytes(m, event_bytes) for m in doors_by_color],
            [int_to_le_bytes(m, event_bytes) for m in mandatory_by_color],
            opt_door_masks_b,
            disjoint_cuts_b,
            buyable_key_colors,
            [int(c) for c in getattr(analysis, "_check_key_colors", ())],
            [int(c) for c in getattr(analysis, "unbuyable_scarce_keys", ())],
            hp_vals,
            xp_vals,
            loss_vals,
            key_val_lists,
        )

        mand_m = getattr(analysis, "mandatory_monsters", 0)
        mt_rank_loss = getattr(analysis, "mt_rank_loss", ())
        monster_types_spec = []
        for mt, rl_dict in zip(getattr(analysis, "monster_types", ()), mt_rank_loss):
            rl = [
                _clamp_i64(rl_dict[r])
                for r in range(tower.initial.rank, len(growth) + 1)
                if r in rl_dict
            ]
            monster_types_spec.append((
                encode_enemy_tuple(mt.value),
                int_to_le_bytes(mt.mask, event_bytes),
                int(mt.mask.bit_count()),
                _clamp_i64(mt.final_loss),
                rl,
                bool(mand_m & mt.mask),
            ))

        if not is_full_clear and hasattr(analysis, "goal_distance_table"):
            dist_tiers, d0, max_d = analysis.goal_distance_table()
            goal_tiers_b = [(int(d), int_to_le_bytes(mask, group_bytes)) for d, mask in dist_tiers]
            goal_fallback_d = int(max_d + 1)
            goal_d0 = int(d0)
        else:
            goal_tiers_b = []
            goal_d0 = 0
            goal_fallback_d = 1

        enemy_mutations_spec = [
            (
                int(target_idx),
                [
                    (int(trig_bit.bit_length() - 1), encode_enemy_tuple(val))
                    for trig_bit, val in muts
                ],
            )
            for target_idx, muts in getattr(tower, "enemy_mutations", {}).items()
            if muts
        ]

        boss_is_monster = boss_idx is not None and tower.events[boss_idx].kind == "monster"
        r2_monsters_goal = (
            monster_types_spec,
            int(getattr(analysis, "req_monster_mask", 0).bit_count()),
            bool(boss_is_monster),
            goal_tiers_b,
            goal_d0,
            goal_fallback_d,
            enemy_mutations_spec,
        )

        r2_npv = (
            int_to_le_bytes(getattr(analysis, "dead_end_opt_mask", 0), event_bytes),
            [int(x) for x in getattr(analysis, "dead_end_pocket_hp", (0,) * num_events)],
            [int(x) for x in getattr(analysis, "dead_end_pocket_gold", (0,) * num_events)],
            [int(x) for x in getattr(analysis, "dead_end_pocket_xp", (0,) * num_events)],
            float(getattr(analysis, "npv_hp_per_gold", -1.0)),
            float(getattr(analysis, "npv_hp_per_xp", -1.0)),
            int_to_le_bytes(getattr(analysis, "s1_bucket_mask", getattr(analysis, "work_mask", 0)), event_bytes),
        )

        cell_floors = [
            int(c[0]) if (isinstance(c, tuple) and len(c) >= 1 and isinstance(c[0], int)) else 0
            for c in id_to_cell
        ]
        step_into_trigger_bytes = int_to_le_bytes(
            getattr(tower, "step_into_trigger_mask", 0), event_bytes
        )
        step_into_item_bytes = int_to_le_bytes(
            getattr(tower, "step_into_item_mask", 0), event_bytes
        )
        step_into_cells = [int(cell_to_id[portals.get(e.at, e.at)]) for e in tower.events]
        event_dest_pairs = [
            (int(idx), int(cell_to_id[dst]))
            for idx, dst in ev_dests.items()
            if dst in cell_to_id
        ]
        forbid_map = getattr(tower, "event_forbid_prereqs", None) or {}
        forbid_pairs = [
            (int(idx), int_to_le_bytes(fmask, event_bytes))
            for idx, fmask in forbid_map.items()
            if fmask
        ]
        temp_lock_rules = [
            (
                int(gbit.bit_length() - 1),
                int_to_le_bytes(tbit, event_bytes),
                int_to_le_bytes(rbit, event_bytes),
            )
            for gbit, tbit, rbit in (getattr(tower, "temp_lock_group_rules", None) or ())
            if gbit > 0
        ]
        blocked_any_pairs = [
            (int(gbit.bit_length() - 1), int_to_le_bytes(amask, event_bytes))
            for gbit, amask in (getattr(tower, "blocked_any", None) or ())
            if gbit > 0 and amask
        ]
        atk_double_pairs = [
            (int_to_le_bytes(im, event_bytes), int_to_le_bytes(tm, event_bytes))
            for im, tm in (getattr(tower, "atk_double_rules", None) or ())
            if im and tm
        ]
        esc_cid_set = set()
        for sh_all in getattr(tower, "shops", ()) or ():
            cid_a = int(getattr(sh_all, "counter_id", -1))
            pr_a = getattr(sh_all, "pricing", ()) or ()
            if cid_a >= 0 and pr_a and pr_a[0] in ("linear", "quadratic", "square"):
                if len(pr_a) < 3 or int(pr_a[2]) > 0:
                    esc_cid_set.add(cid_a)
        r3_stage = (
            int(num_tool_slots),
            cell_floors,
            step_into_trigger_bytes,
            step_into_item_bytes,
            step_into_cells,
            event_dest_pairs,
            forbid_pairs,
            temp_lock_rules,
            blocked_any_pairs,
            atk_double_pairs,
            gauntlet_specs,
            sorted(esc_cid_set),
        )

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
            r2_scalars,
            r2_stats_a,
            r2_stats_b,
            r2_arrays,
            r2_masks_a,
            r2_masks_b,
            r2_cuts,
            r2_monsters_goal,
            r2_npv,
            r3_stage,
        )
        return cls(
            raw,
            tower,
            analysis,
            cell_to_id,
            id_to_cell,
            event_bytes,
            group_bytes,
            use_ir_state,
            uses_equip_state,
            uses_tool_state,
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
            [int(t) for t in (state.tools if is_ir else getattr(state, "tools", ()))],
        )

    def _encode_start_tuple(self, state):
        enc = self._encode_state(state)
        return (enc[:9], enc[9:])

    def _decode_state(self, tup, force_ir=False):
        (at_cell, hp, atk, df, wd, xp, rank, keys, done_b), (gold, sc, lp, equips, tools_v) = tup
        at = self.id_to_cell[at_cell]
        done = le_bytes_to_int(done_b)
        keys_t = tuple(keys)
        if self._use_ir_state or force_ir:
            eq_t = tuple(tuple(x) for x in equips) if (self._uses_equip_state or equips) else ()
            tl_t = tuple(int(x) for x in tools_v) if (self._uses_tool_state or tools_v) else ()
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
                tools=tl_t,
            )
        return State(at, hp, atk, df, wd, xp, rank, keys_t, done)

    def battle_loss(self, event_idx, attack, defense, ward, hero_hp=0, done=None):
        done_b = None if done is None else int_to_le_bytes(done, self.event_bytes)
        return self.core.battle_loss(event_idx, int(attack), int(defense), int(ward), int(hero_hp), done_b)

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

    def eval_heuristic(self, state, spares, heur_spec):
        args = self._encode_state(state)
        sp_arg = None if spares is None else [int(x) for x in spares]
        return self.core.eval_heuristic(*args, sp_arg, encode_heur_spec(heur_spec))

    def _replay_actions(self, start_node, actions):
        if actions is None:
            return None
        node = start_node
        if not actions:
            return node
        st = node.state
        vis, rc, blk = self.analysis.init_reach(st.done, st.at)
        for kind, a, b in actions:
            if kind == 0:
                origin = self.analysis.pick_origin(vis, a)
                if origin is None:
                    raise RuntimeError(f"Rust trace event {a} unreachable during node replay")
                nxt = self.tower.resolve(st, a, origin)
                if nxt is None:
                    raise RuntimeError(f"Rust trace event {a} failed resolve during node replay")
                if nxt.at != self.tower.exit_at and nxt.at in self.tower.parts:
                    vis, rc, blk = self.analysis._step_reach_inc(nxt.done, nxt.at, vis, rc, blk, a)
                node = Node(nxt, node, a)
                st = nxt
            else:
                origin = self.analysis.pick_shop_origin(vis, a, st.at)
                if origin is None:
                    raise RuntimeError(f"Rust trace shop ({a}, {b}) unreachable during node replay")
                nxt = self.tower.resolve_shop(st, a, b, origin)
                if nxt is None:
                    raise RuntimeError(f"Rust trace shop ({a}, {b}) failed resolve during node replay")
                node = Node(nxt, node, ("shop", a, b))
                st = nxt
        return node

    def bucketed_beam_search(
        self,
        width,
        door_mask,
        extra_mask,
        heur_spec,
        start_node,
        *,
        start_nodes=None,
        hp_bound_gt=None,
        deadline=None,
        extra_doors=0,
        allowed_event_mask=None,
        target_done=None,
        target_comp=None,
        target_req_mask=0,
        target_any_mask=0,
        require_vis_mask=0,
        min_total_keys=0,
        shop_bucketing=False,
        anchor_pool_out=None,
        extra_solutions_out=None,
        enable_macros=False,
        stop_on_first=False,
        lazy_hp=True,
        diagnostics=None,
        allow_hp_buys=False,
        defer_hp_buys=False,
        goal_progress_bonus=0.0,
        unreachable_hp=0,
        macro_cap_frac=None,
        diversity_mode=0,
        score_mode="hp",
    ):
        deadline_secs = None if deadline is None else max(0.0, deadline - perf_counter())
        all_seeds = [start_node] + (list(start_nodes) if start_nodes else [])
        args = self._encode_state(start_node.state)
        extra_starts_arg = [self._encode_start_tuple(sn.state) for sn in all_seeds[1:]]
        hp_buy_mode = (1 if allow_hp_buys else 0) | (2 if defer_hp_buys else 0)
        opts = (
            int(width),
            int(extra_doors),
            bool(enable_macros),
            bool(stop_on_first),
            bool(lazy_hp),
            int(hp_buy_mode),
            float(goal_progress_bonus),
            None if hp_bound_gt is None else int(hp_bound_gt),
            deadline_secs,
            None if macro_cap_frac is None else float(macro_cap_frac),
            int(diversity_mode),
            1 if score_mode == "max_ad" else 0,
        )
        masks = (
            int_to_le_bytes(door_mask, self.event_bytes),
            int_to_le_bytes(extra_mask, self.event_bytes),
            None if allowed_event_mask is None else int_to_le_bytes(allowed_event_mask, self.event_bytes),
            None if target_done is None else int_to_le_bytes(target_done, self.event_bytes),
            None if target_comp is None else int_to_le_bytes(target_comp, self.group_bytes),
            int_to_le_bytes(unreachable_hp, self.event_bytes),
        )
        want_anchors = anchor_pool_out is not None
        has_stage_opts = bool(
            min_total_keys > 0
            or shop_bucketing
            or want_anchors
            or target_req_mask
            or target_any_mask
            or require_vis_mask
        )
        stage_opts = (
            (
                int(min_total_keys),
                bool(shop_bucketing),
                bool(want_anchors),
                int_to_le_bytes(target_req_mask, self.event_bytes) if target_req_mask else None,
                int_to_le_bytes(target_any_mask, self.event_bytes) if target_any_mask else None,
                int_to_le_bytes(require_vis_mask, self.group_bytes) if require_vis_mask else None,
            )
            if has_stage_opts
            else None
        )
        (
            (sol_sidx, sol_actions, _sol_hp, near_sidx, near_actions, _near_hp),
            (extra_sols, raw_anchors, expanded),
            (ds, dbe, dbd, dpg),
        ) = self.core.bucketed_beam_search(
            *args, opts, masks, encode_heur_spec(heur_spec), extra_starts_arg, stage_opts
        )

        if diagnostics is not None:
            (
                max_bp, bv, ne, btc, bd, se, sge, sxe, sle, scg, scp, sop, sb_ns, sb,
                src, scc, scp_p, cpd, dp, kfp, hbp, dep, nu, ub, ll, bb, dlh,
            ) = ds
            diagnostics.max_bucket_progress = max(diagnostics.max_bucket_progress, max_bp)
            diagnostics.buckets_visited += bv
            diagnostics.nodes_expanded += ne
            diagnostics.beam_truncated_count += btc
            diagnostics.beam_dropped += bd
            diagnostics.shop_expansions += se
            diagnostics.shop_gold_expansions += sge
            diagnostics.shop_xp_expansions += sxe
            diagnostics.shop_lp_expansions += sle
            diagnostics.shop_candidates_generated += scg
            diagnostics.shop_candidates_pruned += scp
            diagnostics.shop_options_pruned += sop
            diagnostics.shop_beam_ns += sb_ns
            diagnostics.shop_buys += sb
            diagnostics.shop_rescue_calls += src
            diagnostics.shop_cashout_calls += scc
            diagnostics.shop_cashout_pops += scp_p
            diagnostics.currency_pareto_dropped += cpd
            diagnostics.dominated_pruned += dp
            diagnostics.key_feasibility_pruned += kfp
            diagnostics.hp_bound_pruned += hbp
            diagnostics.dead_end_pruned += dep
            diagnostics.no_unlocking += nu
            diagnostics.unbreakable += ub
            diagnostics.lethal_loss += ll
            diagnostics.boss_blocked += bb
            diagnostics.deadline_hit += dlh
            if len(diagnostics.bucket_nodes_expanded) < len(dbe):
                ext = len(dbe) - len(diagnostics.bucket_nodes_expanded)
                diagnostics.bucket_nodes_expanded.extend([0] * ext)
                diagnostics.bucket_beam_dropped.extend([0] * ext)
            for bi, cnt in enumerate(dbe):
                diagnostics.bucket_nodes_expanded[bi] += cnt
            for bi, cnt in enumerate(dbd):
                diagnostics.bucket_beam_dropped[bi] += cnt
            for si, cnt in enumerate(dpg):
                if si < len(diagnostics.pareto_group_sizes):
                    diagnostics.pareto_group_sizes[si] += cnt

        sol_root = all_seeds[sol_sidx] if 0 <= int(sol_sidx) < len(all_seeds) else start_node
        near_root = all_seeds[near_sidx] if 0 <= int(near_sidx) < len(all_seeds) else start_node
        sol_node = self._replay_actions(sol_root, sol_actions)
        near_node = self._replay_actions(near_root, near_actions)
        if extra_solutions_out is not None and extra_sols:
            for es_idx, es_acts, _es_hp in extra_sols:
                es_root = all_seeds[es_idx] if 0 <= int(es_idx) < len(all_seeds) else start_node
                es_node = self._replay_actions(es_root, es_acts)
                if es_node is not None:
                    extra_solutions_out.append(es_node)
        if anchor_pool_out is not None and raw_anchors:
            for ai, (asc, as_idx, as_acts) in enumerate(raw_anchors):
                as_root = all_seeds[as_idx] if 0 <= int(as_idx) < len(all_seeds) else start_node
                as_node = self._replay_actions(as_root, as_acts)
                if as_node is not None:
                    anchor_pool_out[("rust_anchor", ai)] = (float(asc), as_node)
        return sol_node, near_node, int(expanded)

    def bench_trajectory(self, state, actions, iterations):
        """Run pure-Rust no-GIL trajectory benchmark returning (elapsed_s, ops, checksum)."""
        args = self._encode_state(state)
        encoded_actions = [
            (int(kind), int(a), int(b), int(self.cell_to_id[origin]))
            for kind, a, b, origin in actions
        ]
        return self.core.bench_trajectory(*args, encoded_actions, int(iterations))

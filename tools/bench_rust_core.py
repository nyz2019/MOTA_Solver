"""Pure-kernel micro-benchmark comparing Python IR/reach/collect_free vs pure-Rust no-GIL loop."""
import os
from time import perf_counter

from mota.adapters import load_rmxp_7630
from mota.lightq_sample import Node
from mota.paths import resolve_corpus_root
from mota.rust_core import HAS_RUST_CORE, RustTowerBridge
from mota.static_solver import (
    TowerAnalysis,
    _shop_exchange_priority,
    _smooth_stat_priority,
    bucketed_beam_search,
    collect_free,
)


def _capture_replayable_trajectory(ir, an, beam_seconds=1.8, width=40):
    heur = _shop_exchange_priority(an) if an.has_shops else _smooth_stat_priority(an)
    sol, near, _ = bucketed_beam_search(
        ir, an, width, an.door_indices, heur, deadline=perf_counter() + beam_seconds
    )
    end = sol or near
    raw_actions = []
    cur = end
    while cur is not None and cur.parent is not None:
        raw_actions.append(cur.event)
        cur = cur.parent
    raw_actions.reverse()

    # Filter out events already consumed by collect_free on the preceding step
    # so both Python and Rust benchmark loops follow identical non-redundant trajectories.
    actions = []
    st = ir.initial
    vis, rc, blk = an.init_reach(st.done, st.at)
    for ev in raw_actions:
        if isinstance(ev, tuple) and len(ev) == 3 and ev[0] == "shop":
            _, sidx, oidx = ev
            origin = an.pick_shop_origin(vis, sidx, st.at)
            if origin is None and ir.shops[sidx].remote:
                origin = st.at
            if origin is None:
                continue
            nxt = ir.resolve_shop(st, sidx, oidx, origin)
            if nxt is not None:
                actions.append((1, sidx, oidx, origin))
                st = nxt
        else:
            idx = ev
            if st.done & (1 << idx):
                continue
            origin = an.pick_origin(vis, idx)
            if origin is None:
                continue
            nxt = ir.resolve(st, idx, origin)
            if nxt is None:
                continue
            nv, nc, nb = an._step_reach_inc(nxt.done, nxt.at, vis, rc, blk, idx)
            cf_node, cv, crc, cblk = collect_free(ir, an, Node(nxt), nv, nc, nb)
            actions.append((0, idx, 0, origin))
            st = cf_node.state
            vis, rc, blk = cv, crc, cblk
    return actions


def _py_bench_trajectory(ir, an, actions, iterations):
    monster_values = [e.value for e in ir.events if e.kind == "monster"]
    resolve = ir.resolve
    resolve_shop = ir.resolve_shop
    pick_origin = an.pick_origin
    init_reach = an.init_reach
    step_reach_inc = an._step_reach_inc
    battle_loss = ir.battle_loss
    init = ir.initial

    total_ops = 0
    checksum = 0
    mask64 = (1 << 64) - 1
    for _ in range(iterations):
        st = init
        vis, rc, blk = init_reach(st.done, st.at)
        for kind, a, b, origin_hint in actions:
            if kind == 0:
                origin = pick_origin(vis, a) or origin_hint
                nxt = resolve(st, a, origin)
                if nxt is not None:
                    nv, nc, nb = step_reach_inc(nxt.done, nxt.at, vis, rc, blk, a)
                    base = Node(nxt)
                    cf_node, cv, crc, cblk = collect_free(ir, an, base, nv, nc, nb)
                    taken = 0
                    cur = cf_node
                    while cur is not base:
                        taken += 1
                        cur = cur.parent
                    st = cf_node.state
                    vis, rc, blk = cv, crc, cblk
                    total_ops += 1 + taken
            else:
                nxt = resolve_shop(st, a, b, origin_hint)
                if nxt is not None:
                    st = nxt
                    total_ops += 1
        sweep = 0
        atk, df, wd = st.attack, st.defense, st.ward
        for mv in monster_values:
            loss = battle_loss(mv, atk, df, wd)
            if loss is not None:
                sweep = (sweep + loss) & mask64
        checksum = (
            checksum * 1315423911
            + (st.hp & mask64)
            + (getattr(st, "gold", 0) & mask64)
            + vis.bit_count()
            + sweep
        ) & mask64
    return total_ops, checksum


def main():
    if not HAS_RUST_CORE:
        raise RuntimeError("mota._rust_core extension is not built")

    root = resolve_corpus_root()
    targets = [
        ("已知作者的魔塔/结界卫兵 - 魔塔——拯救小亮", "拯救小亮", "medium"),
        ("已知作者的魔塔/925slm_jl - 拍拍运-10层正式版", "拍拍运-10层", "medium"),
        ("已知作者的魔塔/愛缘 - 魔塔——拯救小红", "拯救小红", "large"),
        ("已知作者的魔塔/结界卫兵 - 魔塔——寻找10000元", "寻找10000元", "large"),
    ]

    print(
        f"{'Tower':<14} {'Scale':<7} {'Tier':<6} {'StateB':>6} {'Steps':>5} "
        f"{'Py ops/s':>12} {'Rust ops/s':>13} {'Speedup':>9}"
    )
    print("-" * 82)

    for rel, label, scale in targets:
        ir, _ = load_rmxp_7630(os.path.join(root, rel))
        an = TowerAnalysis(ir)
        bridge = RustTowerBridge.from_analysis(ir, an)
        actions = _capture_replayable_trajectory(ir, an)

        # Verify 1-iteration exact parity between Python and Rust kernel loops.
        py_ops1, py_cs1 = _py_bench_trajectory(ir, an, actions, 1)
        _, rs_ops1, rs_cs1 = bridge.bench_trajectory(ir.initial, actions, 1)
        assert py_ops1 == rs_ops1, f"{label}: ops mismatch {py_ops1} != {rs_ops1}"
        assert py_cs1 == rs_cs1, f"{label}: checksum mismatch {py_cs1} != {rs_cs1}"

        # Clear caches before timing realistic cold-to-warm Python traversal,
        # or run multiple passes matching solver workload.
        py_iters = max(20, min(80, 12000 // max(1, py_ops1)))
        t0 = perf_counter()
        py_ops, py_cs = _py_bench_trajectory(ir, an, actions, py_iters)
        py_dt = perf_counter() - t0
        py_rate = py_ops / py_dt

        rs_iters = max(400, 100000 // max(1, rs_ops1))
        rs_dt, rs_ops, rs_cs = bridge.bench_trajectory(ir.initial, actions, rs_iters)
        rs_rate = rs_ops / rs_dt
        speedup = rs_rate / py_rate

        print(
            f"{label:<14} {scale:<7} {bridge.bit_tier():<6} {bridge.state_size_bytes():>6} "
            f"{py_ops1:>5} {py_rate:>12,.0f} {rs_rate:>13,.0f} {speedup:>8.1f}x"
        )


if __name__ == "__main__":
    main()

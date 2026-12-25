import json
import os
from pathlib import Path
import random
import subprocess
import sys
from time import perf_counter
import unittest

from mota.adapters import load_lightq_necropolis, load_lightq_tip, load_rmxp_7630
from mota.ir import EventIR, IRState, ShopIR, ShopOption, StaticTowerIR
from mota.lightq_sample import Node, State
from mota.paths import REPLAY_DIR, resolve_corpus_root
from mota.rust_core import HAS_RUST_CORE, RustTowerBridge, battle_loss_direct
from mota.static_solver import (
    DynamicHeuristic,
    TowerAnalysis,
    _max_ad_exchange_priority,
    _shop_exchange_priority,
    _smooth_stat_priority,
    bucketed_beam_search,
    collect_free,
    solve_tower,
)


def _py_collect_taken(root_node, end_node):
    taken = []
    cur = end_node
    while cur is not root_node and cur is not None:
        taken.append(cur.event)
        cur = cur.parent
    taken.reverse()
    return taken


def _states_equal(a, b):
    if type(a) is not type(b):
        return False, f"type differs: {type(a)} vs {type(b)}"
    for attr in ("at", "hp", "attack", "defense", "ward", "xp", "rank", "keys", "done"):
        if getattr(a, attr) != getattr(b, attr):
            return False, f"{attr} differs: {getattr(a, attr)!r} vs {getattr(b, attr)!r}"
    if isinstance(a, IRState):
        for attr in ("gold", "shop_counts", "lp", "equips"):
            if getattr(a, attr) != getattr(b, attr):
                return False, f"{attr} differs: {getattr(a, attr)!r} vs {getattr(b, attr)!r}"
    return True, ""


def _build_chain_tower(num_events, *, with_oneway=False, with_shops=False):
    # Start room + a compact 12-step gated corridor + wide floor of non-blocking events
    # so large-tier graphs (up to 2100 events) construct and analyze in milliseconds.
    cols = max(32, (num_events // 8) + 8)
    cells = {(1, 0, 0), (1, 1, 0), (1, 2, 0)}
    for x in range(cols):
        cells.add((1, x, 1))
    events = []
    # Put key/door/stat/monster/one-way test events near start and tail, potions in between.
    events.append(EventIR(1, (1, 1, 0), "key", 0, "Key0"))
    events.append(EventIR(2, (1, 2, 0), "door", 0, "Door0"))
    for i in range(2, num_events - 1):
        gx = 2 + ((i - 2) % (cols - 2))
        gy = 2 + ((i - 2) // (cols - 2))
        # Connect each cell vertically via walkable strip on gy-1 or adjacent row.
        cells.add((1, gx, gy))
        if i % 150 == 10:
            events.append(EventIR(i + 1, (1, gx, gy), "stat", (2, 2), f"Gem{i}"))
        elif i % 300 == 20:
            events.append(EventIR(i + 1, (1, gx, gy), "monster", (20, 12, 5, 3, 0, False, 1), f"Slime{i}"))
        else:
            events.append(EventIR(i + 1, (1, gx, gy), "hp", 10, f"Pot{i}"))
    # Ensure walkable backbone so every row is connected without blocking cut explosion.
    max_gy = 2 + ((num_events - 3) // (cols - 2)) if num_events > 3 else 2
    for gy in range(1, max_gy + 1):
        cells.add((1, 0, gy))
        cells.add((1, 1, gy))
    goal_pos = (1, cols - 1, max_gy + 1)
    cells.add((1, 1, max_gy + 1))
    for gx in range(1, cols):
        cells.add((1, gx, max_gy + 1))
    events.append(EventIR(num_events, goal_pos, "goal", 1, "ExitGoal"))

    portals = {}
    if with_oneway and num_events >= 10:
        cells.add((2, 0, 0))
        cells.add((2, 1, 0))
        portals[(1, 0, max_gy + 1)] = (2, 0, 0)
    shops = ()
    if with_shops:
        shops = (
            ShopIR(
                999,
                (1, 0, 0),
                "Shop",
                "gold",
                ("linear", 10, 5),
                0,
                (ShopOption("+1Atk", None, attack=1),),
                remote=True,
            ),
        )
    init = IRState(
        (1, 0, 0),
        500,
        15,
        10,
        5,
        0,
        0,
        (2, 0, 0, 0),
        0,
        gold=50,
        shop_counts=(0,) if with_shops else (),
    )
    return StaticTowerIR(
        f"syn_chain_{num_events}",
        cells,
        portals,
        events,
        init,
        goal_pos,
        goal_pos,
        objective="reach_goal",
        shops=shops,
    )


@unittest.skipUnless(HAS_RUST_CORE, "mota._rust_core extension is not built")
class TestRustCoreDiff(unittest.TestCase):
    def assertStateBitExact(self, a, b, ctx=""):
        ok, msg = _states_equal(a, b)
        self.assertTrue(ok, f"{ctx}: {msg}")

    def test_disable_rust_env_fallback(self):
        env = dict(os.environ)
        env["MOTA_DISABLE_RUST"] = "1"
        out = subprocess.check_output(
            [sys.executable, "-c", "from mota.rust_core import HAS_RUST_CORE; print(HAS_RUST_CORE)"],
            env=env,
            text=True,
        ).strip()
        self.assertEqual(out, "False")

    def test_battle_loss_edge_cases(self):
        # Minimal tower so StaticTowerIR.battle_loss handles difficulty and use_ward identically.
        cells = {(1, 0, 0), (1, 1, 0)}
        goal = EventIR(1, (1, 1, 0), "goal", 1, "Goal")
        init = State((1, 0, 0), 1000, 10, 10, 0, 0, 0, (0, 0, 0, 0), 0)

        enemies = [
            (100, 20, 10, 5, 0, False, 1),                      # unbreakable / exact
            (0, 50, 0, 0, 0, False, 1),                         # hp == 0 edge (-1 // s + 1 == 0)
            (200, 45, 5, 10, 1, True, 2, 10),                   # magic + first + hits + solid_gap
            (500, 60, 10, 10, 0, 0.35, 3, 25, 40),              # fractional magic + gold
            (300, 80, 15, 20, 1, False, 1, 0, 10, (0.2, 0.15, 1, 0.3)),         # 4-tuple extra mode 1
            (300, 80, 15, 20, 0, True, 2, 0, 10, (0.0, 0.25, 2, 0.0, 77)),      # 5-tuple extra mode 2 + fixed
            (400, 75, 12, 15, 1, 0.5, 1, 20, 5, (0.1, 0.2, 3, 0.5, 13)),        # extra mode 3 + purge
            (10**12, 10**9, 100, 0, 1, False, 5, 0, 0),         # huge i64 / i128 stress
        ]
        stats = [
            (10, 10, 0),
            (11, 10, 5),
            (25, 31, 99),
            (100, 50, 3),
            (10**9 + 200, 10**9, 10**5 + 1),
        ]
        for difficulty in ("hard", "normal", "easy"):
            for use_ward in (True, False):
                ir = StaticTowerIR(
                    "bl_check",
                    cells,
                    {},
                    [goal],
                    init,
                    (1, 1, 0),
                    (1, 1, 0),
                    difficulty=difficulty,
                    use_ward=use_ward,
                )
                for enemy in enemies:
                    for atk, df, wd in stats:
                        py_loss = ir.battle_loss(enemy, atk, df, wd)
                        rs_loss = battle_loss_direct(enemy, atk, df, wd, use_ward=use_ward, difficulty=difficulty)
                        self.assertEqual(
                            rs_loss,
                            py_loss,
                            f"diff={difficulty} use_ward={use_ward} enemy={enemy} stats={(atk, df, wd)}",
                        )

    def test_resolve_and_shop_edge_cases(self):
        cells = {(1, x, 0) for x in range(12)}
        events = [
            EventIR(1, (1, 1, 0), "stat", ((2, 5), (3, 3), (5, 7)), "MultiGem"),
            EventIR(2, (1, 2, 0), "hp", 200, "Potion"),
            EventIR(3, (1, 3, 0), "hp", -50, "Poison"),
            EventIR(4, (1, 4, 0), "key", ((0, 2), (2, 1)), "KeyPack"),
            EventIR(5, (1, 5, 0), "door", 0, "YDoor"),
            EventIR(6, (1, 6, 0), "gold", 300, "Coin"),
            EventIR(7, (1, 7, 0), "lp", 50, "LpOrb"),
            EventIR(8, (1, 8, 0), "toll", 40, "Toll"),
            EventIR(9, (1, 9, 0), "equip", (0, 10, 6, 12), "Sword1"),
            EventIR(10, (1, 9, 0), "equip", (0, 8, 4, 5), "WeakSword"),
            EventIR(11, (1, 10, 0), "monster", (60, 20, 5, 25, 0, False, 1, 0, 15), "Guard"),
            EventIR(12, (1, 11, 0), "goal", 1, "BossGoal"),
        ]
        # Place equip2 at (1, 0, 0) neighbor or distinct pos to keep event_at 1:1.
        events[9] = EventIR(10, (1, 1, 1), "equip", (0, 8, 4, 5), "WeakSword")
        cells.add((1, 1, 1))
        shops = (
            ShopIR(
                100,
                (1, 0, 1),
                "GoldShop",
                "gold",
                ("quadratic", 20, 20),
                0,
                (
                    ShopOption("Atk", None, attack=4, defense=1, ward=5),
                    ShopOption("Key", 30, keys=((1, 1),)),
                    ShopOption("BloodTrade", 10, hp=-99999),
                ),
            ),
            ShopIR(
                101,
                (1, 0, 0),
                "XpShop",
                "xp",
                ("linear", 15, 10),
                1,
                (ShopOption("Def", None, defense=3, ward=6),),
                remote=True,
            ),
            ShopIR(
                102,
                (1, 0, 0),
                "LpShop",
                "lp",
                ("square", 10),
                2,
                (ShopOption("Hp", None, hp=150, ward=3),),
                remote=True,
            ),
        )
        cells.add((1, 0, 1))
        init = IRState(
            (1, 0, 0),
            300,
            12,
            8,
            4,
            10,
            0,
            (0, 0, 1, 0),
            0,
            gold=100,
            shop_counts=(0, 0, 0),
            lp=20,
            equips=((0, 0, 0),),
        )
        ir = StaticTowerIR(
            "resolve_shop_all",
            cells,
            {},
            events,
            init,
            (1, 11, 0),
            (1, 11, 0),
            objective="reach_goal",
            growth=((20, 2, 2, 3), (30, 5, 5, 5)),
            use_ward=False,
            shops=shops,
            event_prereqs={(1, 11, 0): ((1, 10, 0),)},
            metadata={"zero_keys_on_exit": True},
        )
        an = TowerAnalysis(ir)
        bridge = RustTowerBridge.from_analysis(ir, an)

        # Compare resolve on each event and verify prereq + zero_keys_on_exit + use_ward=False.
        st = ir.initial
        for idx, ev in enumerate(ir.events):
            py_s = ir.resolve(st, idx, (1, 0, 0))
            rs_s = bridge.resolve(st, idx, (1, 0, 0))
            if py_s is None:
                self.assertIsNone(rs_s, f"idx={idx} {ev.kind}")
            else:
                self.assertIsNotNone(rs_s, f"idx={idx} {ev.kind}")
                self.assertStateBitExact(py_s, rs_s, f"resolve idx={idx} {ev.kind}")
                st = py_s

        # Verify prereq-unlocked boss goal and zero_keys_on_exit.
        py_boss = ir.resolve(st, 11, (1, 10, 0))
        rs_boss = bridge.resolve(st, 11, (1, 10, 0))
        self.assertStateBitExact(py_boss, rs_boss, "boss goal")
        self.assertEqual(rs_boss.keys[:3], (0, 0, 0))

        # Compare multi-shop sequences across gold/xp/lp + hp<=0 rejection.
        for sidx in range(len(shops)):
            for oidx in range(len(shops[sidx].options)):
                for _ in range(3):
                    py_ns = ir.resolve_shop(st, sidx, oidx, (1, 0, 0))
                    rs_ns = bridge.resolve_shop(st, sidx, oidx, (1, 0, 0))
                    if py_ns is None:
                        self.assertIsNone(rs_ns, f"shop={sidx} opt={oidx}")
                    else:
                        self.assertStateBitExact(py_ns, rs_ns, f"shop={sidx} opt={oidx}")
                        st = py_ns

    def test_reach_and_collect_free_edge_cases(self):
        # Graph with sentry gate + one-way portal + monster whose loss hits 0 after gem pickup.
        cells = {(1, 0, 0), (1, 1, 0), (1, 2, 0), (1, 3, 0), (1, 4, 0), (1, 5, 0), (2, 0, 0), (2, 1, 0)}
        events = [
            EventIR(1, (1, 1, 0), "stat", (2, 5), "AtkGem"),
            EventIR(2, (1, 2, 0), "monster", (30, 10, 12, 5, 0, False, 1), "SentryGuard"),
            EventIR(3, (1, 5, 0), "hp", 50, "GatePotion"),
            EventIR(4, (2, 1, 0), "goal", 1, "Boss"),
        ]
        # Gate at (1, 4, 0) blocked by SentryGuard (eid 2 on map 1). Portal (1, 3, 0) -> (2, 0, 0) one-way!
        init = IRState((1, 0, 0), 200, 10, 10, 0, 0, 0, (0, 0, 0, 0), 0)
        ir = StaticTowerIR(
            "reach_collect_edge",
            cells,
            {(1, 3, 0): (2, 0, 0)},
            events,
            init,
            (2, 1, 0),
            (2, 1, 0),
            gate_at=(1, 4, 0),
            sentry_events={(1, 2)},
            objective="reach_goal",
        )
        an = TowerAnalysis(ir)
        bridge = RustTowerBridge.from_analysis(ir, an)

        py_init = an.init_reach(init.done, init.at)
        rs_init = bridge.init_reach(init.done, init.at)
        self.assertEqual(rs_init, py_init)

        # Allowed mask covering only AtkGem + SentryGuard, then full allowed.
        for allowed in ((1 << 0) | (1 << 1), None):
            py_n = Node(init)
            rs_n = Node(init)
            py_out = collect_free(ir, an, py_n, *py_init, allowed_mask=allowed)
            rs_out = bridge.collect_free(rs_n, *rs_init, allowed_mask=allowed)
            self.assertStateBitExact(py_out[0].state, rs_out[0].state, f"collect allowed={allowed}")
            self.assertEqual(rs_out[1:4], py_out[1:4])
            self.assertEqual(rs_out[4], _py_collect_taken(py_n, py_out[0]))

    def test_bitset_width_tiers_64_256_512_1024_2048_dyn(self):
        cases = [
            (90, "B256"),
            (300, "B512"),
            (600, "B1024"),
            (1100, "B2048"),
            (2100, "B4096"),
            (4200, "BDyn"),
        ]
        for num_events, expected_tier in cases:
            with self.subTest(num_events=num_events, expected_tier=expected_tier):
                ir = _build_chain_tower(num_events, with_oneway=(num_events >= 90), with_shops=True)
                an = TowerAnalysis(ir)
                bridge = RustTowerBridge.from_analysis(ir, an)
                self.assertEqual(bridge.bit_tier(), expected_tier)

                vis, rc, blk = an.init_reach(ir.initial.done, ir.initial.at)
                r_vis, r_rc, r_blk = bridge.init_reach(ir.initial.done, ir.initial.at)
                self.assertEqual((r_vis, r_rc, r_blk), (vis, rc, blk))

                py_n = Node(ir.initial)
                rs_n = Node(ir.initial)
                py_res = collect_free(ir, an, py_n, vis, rc, blk)
                rs_res = bridge.collect_free(rs_n, r_vis, r_rc, r_blk)
                self.assertStateBitExact(py_res[0].state, rs_res[0].state, f"tier={expected_tier}")
                self.assertEqual(rs_res[1:4], py_res[1:4])
                self.assertEqual(rs_res[4], _py_collect_taken(py_n, py_res[0]))

                # Take up to 40 remaining reachable steps across the chain boundary.
                st = py_res[0].state
                vis, rc, blk = py_res[1:4]
                for _ in range(40):
                    rem = rc & ~st.done & ~an.boss_mask
                    progressed = False
                    while rem:
                        eb = rem & -rem
                        rem ^= eb
                        idx = eb.bit_length() - 1
                        origin = an.pick_origin(vis, idx)
                        if origin is None:
                            continue
                        py_ns = ir.resolve(st, idx, origin)
                        rs_ns = bridge.resolve(st, idx, origin)
                        if py_ns is None:
                            self.assertIsNone(rs_ns)
                            continue
                        self.assertStateBitExact(py_ns, rs_ns, f"tier={expected_tier} step idx={idx}")
                        py_r = an._step_reach_inc(py_ns.done, py_ns.at, vis, rc, blk, idx)
                        rs_r = bridge.step_reach_inc(rs_ns.done, rs_ns.at, vis, rc, blk, idx)
                        self.assertEqual(rs_r, py_r)

                        p_base = Node(py_ns)
                        r_base = Node(rs_ns)
                        py_cf = collect_free(ir, an, p_base, *py_r)
                        rs_cf = bridge.collect_free(r_base, *rs_r)
                        self.assertStateBitExact(py_cf[0].state, rs_cf[0].state, f"tier={expected_tier} cf")
                        self.assertEqual(rs_cf[1:4], py_cf[1:4])
                        self.assertEqual(rs_cf[4], _py_collect_taken(p_base, py_cf[0]))
                        st = py_cf[0].state
                        vis, rc, blk = py_cf[1:4]
                        progressed = True
                        break
                    if not progressed:
                        break

    def _run_real_tower_diff(self, ir, label, beam_seconds=1.8, width=40):
        an = TowerAnalysis(ir)
        bridge = RustTowerBridge.from_analysis(ir, an)
        heur = _shop_exchange_priority(an) if an.has_shops else _smooth_stat_priority(an)
        sol, near, _ = bucketed_beam_search(
            ir, an, width, an.door_indices, heur, deadline=perf_counter() + beam_seconds
        )
        end = sol or near
        self.assertIsNotNone(end, f"{label}: search returned no node")
        actions = []
        cur = end
        while cur.parent is not None:
            actions.append(cur.event)
            cur = cur.parent
        actions.reverse()

        py_ir = an.init_reach(ir.initial.done, ir.initial.at)
        rs_ir = bridge.init_reach(ir.initial.done, ir.initial.at)
        self.assertEqual(rs_ir, py_ir, f"{label}: init_reach diff")

        monster_indices = [i for i, e in enumerate(ir.events) if e.kind == "monster"]
        sample_monsters = monster_indices[:40] if len(monster_indices) > 40 else monster_indices

        st = ir.initial
        vis, rc, blk = py_ir
        for step, ev in enumerate(actions):
            if step % 60 == 0:
                for mi in sample_monsters:
                    py_l = ir.battle_loss(ir.events[mi].value, st.attack, st.defense, st.ward)
                    rs_l = bridge.battle_loss(mi, st.attack, st.defense, st.ward)
                    self.assertEqual(rs_l, py_l, f"{label} step={step} monster={mi}")

            if isinstance(ev, tuple) and len(ev) == 3 and ev[0] == "shop":
                _, sidx, oidx = ev
                sh = ir.shops[sidx]
                origin = an.pick_shop_origin(vis, sidx, st.at)
                if origin is None and sh.remote:
                    origin = st.at
                self.assertIsNotNone(origin, f"{label} step={step} shop unreachable")
                py_ns = ir.resolve_shop(st, sidx, oidx, origin)
                rs_ns = bridge.resolve_shop(st, sidx, oidx, origin)
                self.assertStateBitExact(py_ns, rs_ns, f"{label} step={step} shop=({sidx},{oidx})")
                st = py_ns
            else:
                idx = ev
                origin = an.pick_origin(vis, idx)
                self.assertIsNotNone(origin, f"{label} step={step} event={idx} unreachable")
                py_ns = ir.resolve(st, idx, origin)
                rs_ns = bridge.resolve(st, idx, origin)
                self.assertStateBitExact(py_ns, rs_ns, f"{label} step={step} resolve idx={idx}")
                py_step = an._step_reach_inc(py_ns.done, py_ns.at, vis, rc, blk, idx)
                rs_step = bridge.step_reach_inc(rs_ns.done, rs_ns.at, vis, rc, blk, idx)
                self.assertEqual(rs_step, py_step, f"{label} step={step} step_reach_inc idx={idx}")

                # Check collect_free bit-exactness on non-trivial points along the real trace.
                if step % 15 == 0:
                    p_base = Node(py_ns)
                    r_base = Node(rs_ns)
                    py_cf = collect_free(ir, an, p_base, *py_step)
                    rs_cf = bridge.collect_free(r_base, *rs_step)
                    self.assertStateBitExact(py_cf[0].state, rs_cf[0].state, f"{label} step={step} cf")
                    self.assertEqual(rs_cf[1:4], py_cf[1:4], f"{label} step={step} cf reach")
                    self.assertEqual(rs_cf[4], _py_collect_taken(p_base, py_cf[0]), f"{label} step={step} cf taken")

                st = py_ns
                vis, rc, blk = py_step

        return len(actions)

    def test_real_lightq_hard_full_route_diff(self):
        ir = load_lightq_tip(difficulty="hard", objective="full_clear")
        an = TowerAnalysis(ir)
        bridge = RustTowerBridge.from_analysis(ir, an)
        route_path = REPLAY_DIR / "LIGHTQ_HARD_ROUTE.json"
        records = json.loads(route_path.read_text(encoding="utf-8-sig"))["回放"]

        st = ir.initial
        vis, rc, blk = an.init_reach(st.done, st.at)
        self.assertEqual(bridge.init_reach(st.done, st.at), (vis, rc, blk))

        for step, rec in enumerate(records, 1):
            idx = ir.event_at[tuple(rec["事件位置"])]
            origin = tuple(rec["起格"])
            py_ns = ir.resolve(st, idx, origin)
            rs_ns = bridge.resolve(st, idx, origin)
            self.assertStateBitExact(py_ns, rs_ns, f"LightQ route step={step}")
            py_step = an._step_reach_inc(py_ns.done, py_ns.at, vis, rc, blk, idx)
            rs_step = bridge.step_reach_inc(rs_ns.done, rs_ns.at, vis, rc, blk, idx)
            self.assertEqual(rs_step, py_step, f"LightQ reach step={step}")

            # Also verify collect_free parity after each route step on cloned state.
            p_base = Node(py_ns)
            r_base = Node(rs_ns)
            py_cf = collect_free(ir, an, p_base, *py_step)
            rs_cf = bridge.collect_free(r_base, *rs_step)
            self.assertStateBitExact(py_cf[0].state, rs_cf[0].state, f"LightQ cf step={step}")
            self.assertEqual(rs_cf[1:4], py_cf[1:4])
            self.assertEqual(rs_cf[4], _py_collect_taken(p_base, py_cf[0]))

            st = py_ns
            vis, rc, blk = py_step

        self.assertEqual(st.hp, 88)

    def test_real_corpus_towers_long_trajectory_diff(self):
        try:
            root = resolve_corpus_root()
        except FileNotFoundError:
            self.skipTest("Corpus directory not present")

        targets = [
            ("未知作者的魔塔/逃出魔塔", "逃出魔塔 (small+shops)"),
            ("已知作者的魔塔/结界卫兵 - 魔塔——拯救小亮", "拯救小亮 (medium+shops)"),
            ("已知作者的魔塔/925slm_jl - 拍拍运-10层正式版", "拍拍运 (medium+oneway+equip)"),
            ("已知作者的魔塔/愛缘 - 魔塔——拯救小红", "拯救小红 (large+shops)"),
            ("已知作者的魔塔/结界卫兵 - 魔塔——寻找10000元", "寻找10000元 (large+shops)"),
        ]
        for rel, label in targets:
            with self.subTest(tower=rel):
                ir, _ = load_rmxp_7630(os.path.join(root, rel))
                steps = self._run_real_tower_diff(ir, label, beam_seconds=1.8, width=40)
                self.assertGreaterEqual(steps, 40, f"{label} explored too few steps")

        # Also replay a solved S0 route end-to-end (逃出魔塔).
        ir_escape, _ = load_rmxp_7630(os.path.join(root, "未知作者的魔塔/逃出魔塔"))
        sol, _ = solve_tower(ir_escape, seconds=10.0, width=150)
        if sol is not None:
            an = TowerAnalysis(ir_escape)
            bridge = RustTowerBridge.from_analysis(ir_escape, an)
            records = ir_escape.unpack_route(sol)
            st = ir_escape.initial
            vis, rc, blk = an.init_reach(st.done, st.at)
            self.assertEqual(bridge.init_reach(st.done, st.at), (vis, rc, blk))
            for step, rec in enumerate(records, 1):
                origin = tuple(rec["起格"])
                if rec["类别"] == "shop":
                    sidx = ir_escape._shop_refs[(tuple(rec["事件位置"]), rec["事件ID"])]
                    oidx = rec["选项索引"]
                    py_ns = ir_escape.resolve_shop(st, sidx, oidx, origin)
                    rs_ns = bridge.resolve_shop(st, sidx, oidx, origin)
                    self.assertStateBitExact(py_ns, rs_ns, f"逃出魔塔 replay shop step={step}")
                    st = py_ns
                else:
                    idx = ir_escape.event_at[tuple(rec["事件位置"])]
                    py_ns = ir_escape.resolve(st, idx, origin)
                    rs_ns = bridge.resolve(st, idx, origin)
                    self.assertStateBitExact(py_ns, rs_ns, f"逃出魔塔 replay step={step}")
                    py_step = an._step_reach_inc(py_ns.done, py_ns.at, vis, rc, blk, idx)
                    rs_step = bridge.step_reach_inc(rs_ns.done, rs_ns.at, vis, rc, blk, idx)
                    self.assertEqual(rs_step, py_step)
                    st = py_ns
                    vis, rc, blk = py_step

    def test_heuristic_parity_dynamic_shop_smooth(self):
        # 1. LightQ hard (full_clear + XP growth)
        ir_tip = load_lightq_tip(difficulty="hard", objective="full_clear")
        an_tip = TowerAnalysis(ir_tip)
        br_tip = RustTowerBridge.from_analysis(ir_tip, an_tip)
        dh_tip = DynamicHeuristic(an_tip, gamma=2.5, key_scale=1.4, dyn_sort=True)
        route_tip = json.loads((REPLAY_DIR / "LIGHTQ_HARD_ROUTE.json").read_text(encoding="utf-8-sig"))["回放"]
        st = ir_tip.initial
        sample_states = [st]
        for step, rec in enumerate(route_tip[:40], 1):
            idx = ir_tip.event_at[tuple(rec["事件位置"])]
            st = ir_tip.resolve(st, idx, tuple(rec["起格"]))
            if step % 4 == 0:
                sample_states.append(st)
        for s in sample_states:
            spares = an_tip.keys_spare(s)
            py_val = dh_tip(Node(s), spares)
            rs_val = br_tip.eval_heuristic(s, spares, dh_tip._rust_heur_spec)
            self.assertAlmostEqual(
                rs_val, py_val, delta=1e-6 * max(1.0, abs(py_val)),
                msg=f"LightQ DynamicHeuristic diff at done={s.done}: py={py_val} rs={rs_val}",
            )

        # 2. Corpus towers: reach_goal + shops (逃出魔塔) and reach_goal + non-shop (拍拍运)
        try:
            root = resolve_corpus_root()
        except FileNotFoundError:
            return

        for rel in (
            "未知作者的魔塔/逃出魔塔",
            "已知作者的魔塔/925slm_jl - 拍拍运-10层正式版",
        ):
            ir, _ = load_rmxp_7630(os.path.join(root, rel))
            an = TowerAnalysis(ir)
            br = RustTowerBridge.from_analysis(ir, an)
            dh = DynamicHeuristic(an, gamma=1.4, key_scale=2.0, dyn_sort=True, gold_discount=0.88, atk_pref=1.0)
            sm = _smooth_stat_priority(an, atk_mult=1.20, def_mult=0.90, key_weight=0.0)
            heurs = [("dyn", dh), ("smooth", sm)]
            if an.has_shops:
                heurs.append(("shop_ex", _shop_exchange_priority(an, 1.6, 1.4, 0.33, gold_mult=1.0)))
                heurs.append(("shop_key", _shop_exchange_priority(an, 1.2, 1.3, 5.0, gold_mult=2.0)))

            sol, near, _ = bucketed_beam_search(ir, an, 40, an.door_indices, heurs[-1][1], deadline=perf_counter() + 1.5)
            end = sol or near
            chain = []
            cur = end
            while cur is not None:
                chain.append(cur.state)
                cur = cur.parent
            chain.reverse()
            step_stride = max(1, len(chain) // 12)
            for s in chain[::step_stride]:
                for hname, hfn in heurs:
                    spares = () if (not an.is_full_clear and hname == "dyn") else None
                    py_v = hfn(Node(s), spares)
                    rs_v = br.eval_heuristic(s, spares, hfn._rust_heur_spec)
                    self.assertAlmostEqual(
                        rs_v, py_v, delta=1e-6 * max(1.0, abs(py_v)),
                        msg=f"{rel} {hname} diff: py={py_v} rs={rs_v}",
                    )

    def test_rust_search_strict_determinism(self):
        try:
            root = resolve_corpus_root()
        except FileNotFoundError:
            self.skipTest("Corpus directory not present")

        for rel, width in (
            ("未知作者的魔塔/逃出魔塔", 120),
            ("已知作者的魔塔/925slm_jl - 拍拍运-10层正式版", 120),
        ):
            ir, _ = load_rmxp_7630(os.path.join(root, rel))
            an = TowerAnalysis(ir)
            heur = _shop_exchange_priority(an, 1.6, 1.4, 0.33) if an.has_shops else _smooth_stat_priority(an, 1.2, 0.9, key_weight=0.0)
            sigs = []
            for _ in range(10):
                sol, near, exp = bucketed_beam_search(ir, an, width, an.door_indices, heur)
                def _path_sig(nd):
                    if nd is None:
                        return None
                    out = []
                    c = nd
                    while c is not None and c.parent is not None:
                        out.append(c.event)
                        c = c.parent
                    out.reverse()
                    return (nd.state.hp, tuple(out))
                sigs.append((_path_sig(sol), _path_sig(near), exp))
            for i in range(1, 10):
                self.assertEqual(sigs[i], sigs[0], f"{rel} non-deterministic run #{i}")

    def test_solve_tower_dual_mode_rust_vs_python(self):
        # Synthetic shop tower verified under both Rust default and MOTA_DISABLE_RUST=1.
        cells = {(1, x, 0) for x in range(8)}
        events = [
            EventIR(1, (1, 1, 0), "gold", 120, "Gold1"),
            EventIR(2, (1, 2, 0), "monster", (40, 14, 12, 5, 0, False, 1, 0, 20), "Slime"),
            EventIR(3, (1, 3, 0), "stat", (2, 4), "AtkGem"),
            EventIR(4, (1, 4, 0), "key", 0, "YKey"),
            EventIR(5, (1, 5, 0), "door", 0, "YDoor"),
            EventIR(6, (1, 6, 0), "monster", (120, 22, 18, 10, 0, False, 1, 0, 50), "Boss"),
        ]
        shops = (
            ShopIR(
                100, (1, 0, 0), "Shop", "gold", ("linear", 20, 10), 0,
                (ShopOption("+3Atk", None, attack=3), ShopOption("+100HP", None, hp=100)),
                remote=True,
            ),
        )
        init = IRState((1, 0, 0), 300, 10, 8, 0, 0, 0, (0, 0, 0, 0), 0, gold=20, shop_counts=(0,))
        ir = StaticTowerIR("dual_mode_syn", cells, {}, events, init, (1, 6, 0), (1, 6, 0), objective="reach_goal", shops=shops)
        sol_rs, _ = solve_tower(ir, seconds=3.0, width=60)
        self.assertIsNotNone(sol_rs)
        recs_rs = ir.unpack_route(sol_rs)
        fin_rs, _, min_rs = ir.verify_records(recs_rs, require_economy=True)
        self.assertGreaterEqual(min_rs, 1)

        # Verify pure-Python fallback produces verified pass on same real small tower (逃出魔塔).
        try:
            root = resolve_corpus_root()
        except FileNotFoundError:
            return
        escape_path = os.path.join(root, "未知作者的魔塔/逃出魔塔")
        ir_esc, _ = load_rmxp_7630(escape_path)
        sol_esc, _ = solve_tower(ir_esc, seconds=15.0, width=200)
        self.assertIsNotNone(sol_esc)
        recs_esc = ir_esc.unpack_route(sol_esc)
        fin_esc, _, min_esc = ir_esc.verify_records(recs_esc, require_economy=True)
        self.assertGreaterEqual(min_esc, 1)

        env = dict(os.environ)
        env["MOTA_DISABLE_RUST"] = "1"
        code = (
            "import os; "
            "from mota.rust_core import HAS_RUST_CORE; assert not HAS_RUST_CORE; "
            "from mota.adapters import load_rmxp_7630; "
            "from mota.static_solver import solve_tower; "
            f"ir, _ = load_rmxp_7630({escape_path!r}); "
            "sol, _ = solve_tower(ir, seconds=15.0, width=200); "
            "assert sol is not None; "
            "recs = ir.unpack_route(sol); "
            "fin, _, mhp = ir.verify_records(recs, require_economy=True); "
            "assert mhp >= 1; print(fin.hp, mhp)"
        )
        out = subprocess.check_output([sys.executable, "-c", code], env=env, text=True).strip()
        py_hp, py_min = map(int, out.split())
        self.assertGreaterEqual(py_min, 1)
        self.assertGreaterEqual(fin_esc.hp, 3000)
        self.assertGreaterEqual(py_hp, 1000)

    def test_rayon_cross_thread_determinism(self):
        try:
            root = resolve_corpus_root()
        except FileNotFoundError:
            self.skipTest("Corpus directory not present")

        worker_code = """
import json
import os
from dataclasses import asdict
from mota.adapters import load_lightq_necropolis, load_rmxp_7630
from mota.static_solver import (
    DynamicHeuristic,
    TowerAnalysis,
    _SearchDiagnostics,
    _shop_exchange_priority,
    _smooth_stat_priority,
    bucketed_beam_search,
)

def _node_sig(nd):
    if nd is None:
        return None
    out = []
    c = nd
    while c is not None and c.parent is not None:
        out.append(list(c.event) if isinstance(c.event, tuple) else c.event)
        c = c.parent
    out.reverse()
    return [nd.state.hp, out]

root = os.environ["MOTA_DET_ROOT"]
results = {}

ir_shop, _ = load_rmxp_7630(os.path.join(root, "未知作者的魔塔/逃出魔塔"))
an_shop = TowerAnalysis(ir_shop)
shop_cases = [
    ("shop_ex_base", _shop_exchange_priority(an_shop, 1.6, 1.4, 0.33), 150, False, 0, None),
    ("shop_dyn_hp_d1", DynamicHeuristic(an_shop, gamma=1.4, key_scale=2.0, dyn_sort=True), 150, True, 1, 0.35),
]
for label, heur, width, allow_hp, dmode, mcap in shop_cases:
    diag = _SearchDiagnostics([0] * (an_shop.total_work + 1), [0] * (an_shop.total_work + 1))
    sol, near, exp = bucketed_beam_search(
        ir_shop, an_shop, width, an_shop.door_indices, heur,
        allow_hp_buys=allow_hp, diversity_mode=dmode, macro_cap_frac=mcap, diagnostics=diag,
    )
    d = asdict(diag)
    d.pop("shop_beam_ns", None)
    results[label] = [_node_sig(sol), _node_sig(near), exp, d]

ir_nec = load_lightq_necropolis()
an_nec = TowerAnalysis(ir_nec)
diag_n = _SearchDiagnostics([0] * (an_nec.total_work + 1), [0] * (an_nec.total_work + 1))
heur_n = _smooth_stat_priority(an_nec, 1.2, 0.9, key_weight=0.35)
sol_n, near_n, exp_n = bucketed_beam_search(
    ir_nec, an_nec, 120, an_nec.door_indices, heur_n,
    diversity_mode=1, macro_cap_frac=0.35, diagnostics=diag_n,
)
dn = asdict(diag_n)
dn.pop("shop_beam_ns", None)
results["nec_smooth_d1"] = [_node_sig(sol_n), _node_sig(near_n), exp_n, dn]

print(json.dumps(results, sort_keys=True))
"""
        outputs = {}
        for tval in ("1", "8", None):
            env = dict(os.environ)
            env["MOTA_DET_ROOT"] = str(root)
            if tval is None:
                env.pop("RAYON_NUM_THREADS", None)
            else:
                env["RAYON_NUM_THREADS"] = tval
            raw = subprocess.check_output([sys.executable, "-c", worker_code], env=env, text=True).strip()
            outputs[str(tval)] = json.loads(raw)

        ref = outputs["1"]
        for k in ("8", "None"):
            self.assertEqual(outputs[k], ref, f"RAYON_NUM_THREADS={k} diverged from 1-thread baseline")

    def test_h5_24f_mechanics_parity(self):
        # Cover vampire_ratio, scale, trade, enemy_mutations, gated-portal relay, remote_floors & key-sell.
        cells = {(1, x, 0) for x in range(8)} | {(2, 0, 0), (2, 1, 0), (2, 2, 0), (1, 0, 1), (1, 0, 2)}
        events = [
            EventIR(1, (1, 1, 0), "stat", (2, 4), "Gem"),
            EventIR(2, (1, 2, 0), "monster", (40, 12, 4, 5, 0, False, 1, 0, 15, (0.0, 0.0, 0, 0.0, 0, 0.25)), "VampBat"),
            EventIR(3, (1, 3, 0), "trade", ("gold", 10, 40, 2, 2, 0, ()), "TradeSage"),
            EventIR(4, (1, 4, 0), "scale", (2, 1, 2, 1, 2, 1, 1, 1), "ScaleFairy"),
            EventIR(5, (2, 1, 0), "monster", (60, 10, 6, 10, 0, False, 1), "BossGuard"),
            EventIR(6, (2, 2, 0), "goal", 1, "Win"),
        ]
        shops = (
            ShopIR(
                100,
                (1, 0, 1),
                "QuickShop",
                "gold",
                ("fixed", 10, 0),
                -1,
                (ShopOption("Atk+4", 10, attack=4),),
                remote=True,
                remote_floors=frozenset({1}),
            ),
            ShopIR(
                101,
                (1, 0, 2),
                "SellShop",
                "gold",
                ("fixed", -7, 0),
                -1,
                (ShopOption("SellY", -7, keys=((0, -1),)),),
                remote=True,
                remote_floors=frozenset({1}),
            ),
        )
        # Portal (1, 7, 0) -> (2, 0, 0) gated by TradeSage; BossGuard mutates when VampBat dies.
        init = IRState((1, 0, 0), 120, 6, 4, 0, 0, 0, (1, 0, 0, 0), 0, gold=10)
        ir = StaticTowerIR(
            "h5_24f_parity",
            cells,
            {(1, 7, 0): (2, 0, 0)},
            events,
            init,
            (2, 2, 0),
            (2, 2, 0),
            shops=shops,
            objective="reach_goal",
            cell_prereqs={(1, 7, 0): {(1, 3, 0)}},
            enemy_mutations={(2, 1, 0): (((1, 2, 0), (30, 8, 4, 10, 0, False, 1)),)},
        )
        an = TowerAnalysis(ir)
        bridge = RustTowerBridge.from_analysis(ir, an)

        vamp = events[1].value
        for hero_hp in (50, 100, 121):
            py_l = ir.battle_loss(vamp, 8, 4, 0, hero_hp=hero_hp)
            rs_l = bridge.battle_loss(1, 8, 4, 0, hero_hp=hero_hp)
            self.assertEqual(rs_l, py_l)

        py_r = an.init_reach(init.done, init.at)
        rs_r = bridge.init_reach(init.done, init.at)
        self.assertEqual(rs_r, py_r)
        py_cf = collect_free(ir, an, Node(init), *py_r)
        rs_cf = bridge.collect_free(Node(init), *rs_r)
        self.assertStateBitExact(py_cf[0].state, rs_cf[0].state, "collect_free")
        self.assertEqual(rs_cf[1:4], py_cf[1:4])

        for oidx_s, shop_i in ((0, 1), (0, 0)):
            py_s = ir.resolve_shop(py_cf[0].state, shop_i, oidx_s, (1, 0, 0))
            rs_s = bridge.resolve_shop(py_cf[0].state, shop_i, oidx_s, (1, 0, 0))
            if py_s is None:
                self.assertIsNone(rs_s)
            else:
                self.assertStateBitExact(py_s, rs_s, f"shop_{shop_i}")

        st = py_cf[0].state
        for idx in (1, 2, 3):
            origin = an.pick_origin(an.init_reach(st.done, st.at)[0], idx)
            self.assertIsNotNone(origin)
            py_n = ir.resolve(st, idx, origin)
            rs_n = bridge.resolve(st, idx, origin)
            self.assertStateBitExact(py_n, rs_n, f"event_{idx}")
            st = py_n
            py_step = an.step_reach(st.done, st.at, *an.init_reach(st.done ^ (1 << idx), st.at), idx)
            rs_step = bridge.step_reach_inc(st.done, st.at, *bridge.init_reach(st.done ^ (1 << idx), st.at), idx)
            self.assertEqual(rs_step, py_step)

        boss_origin = an.pick_origin(an.init_reach(st.done, st.at)[0], 4)
        self.assertIsNotNone(boss_origin)
        self.assertStateBitExact(
            ir.resolve(st, 4, boss_origin),
            bridge.resolve(st, 4, boss_origin),
            "mutated_boss",
        )

        sol_rs, _ = solve_tower(ir, seconds=3.0, width=80)
        self.assertIsNotNone(sol_rs)
        fin_rs, _, min_rs = ir.verify_records(ir.unpack_route(sol_rs), require_economy=True)
        self.assertGreaterEqual(min_rs, 1)
        out = subprocess.check_output(
            [
                sys.executable,
                "-c",
                "from mota.ir import EventIR, IRState, ShopIR, ShopOption, StaticTowerIR; "
                "from mota.static_solver import solve_tower; "
                "cells={(1,x,0) for x in range(8)}|{(2,0,0),(2,1,0),(2,2,0),(1,0,1),(1,0,2)}; "
                "events=[EventIR(1,(1,1,0),'stat',(2,4),'Gem'),"
                "EventIR(2,(1,2,0),'monster',(40,12,4,5,0,False,1,0,15,(0.0,0.0,0,0.0,0,0.25)),'VampBat'),"
                "EventIR(3,(1,3,0),'trade',('gold',10,40,2,2,0,()),'TradeSage'),"
                "EventIR(4,(1,4,0),'scale',(2,1,2,1,2,1,1,1),'ScaleFairy'),"
                "EventIR(5,(2,1,0),'monster',(60,10,6,10,0,False,1),'BossGuard'),"
                "EventIR(6,(2,2,0),'goal',1,'Win')]; "
                "shops=(ShopIR(100,(1,0,1),'QuickShop','gold',('fixed',10,0),-1,(ShopOption('Atk+4',10,attack=4),),remote=True,remote_floors=frozenset({1})),"
                "ShopIR(101,(1,0,2),'SellShop','gold',('fixed',-7,0),-1,(ShopOption('SellY',-7,keys=((0,-1),)),),remote=True,remote_floors=frozenset({1}))); "
                "init=IRState((1,0,0),120,6,4,0,0,0,(1,0,0,0),0,gold=10); "
                "ir=StaticTowerIR('h5_24f_parity',cells,{(1,7,0):(2,0,0)},events,init,(2,2,0),(2,2,0),shops=shops,objective='reach_goal',cell_prereqs={(1,7,0):{(1,3,0)}},enemy_mutations={(2,1,0):(((1,2,0),(30,8,4,10,0,False,1)),)}); "
                "sol,_=solve_tower(ir,seconds=3.0,width=80); "
                "fin,_,m=ir.verify_records(ir.unpack_route(sol),require_economy=True); "
                "print(fin.hp,m)",
            ],
            env={**os.environ, "MOTA_DISABLE_RUST": "1"},
            text=True,
        ).strip()
        py_hp, py_min = [int(x) for x in out.split()]
        self.assertGreaterEqual(py_min, 1)
        self.assertEqual(fin_rs.hp, py_hp)

    def test_max_ad_exchange_and_terminal_cashout_parity(self):
        from mota.static_solver import _max_ad_exchange_priority

        script = (
            "from mota.ir import EventIR, IRState, ShopIR, ShopOption, StaticTowerIR; "
            "from mota.static_solver import solve_tower; "
            "cells={(1,x,0) for x in range(7)}|{(1,0,1),(1,0,2),(2,0,0),(2,1,0),(2,2,0)}; "
            "events=[EventIR(1,(1,1,0),'door',0,'OptY'),"
            "EventIR(2,(1,2,0),'stat',(2,1),'OptGem'),"
            "EventIR(3,(1,3,0),'scale',(2,1,1,1,1,1,1,1),'HpScale'),"
            "EventIR(4,(1,4,0),'scale',(1,1,2,1,2,1,1,1),'AdScale'),"
            "EventIR(5,(1,5,0),'monster',(20,4,2,0,0,False,1,0,10),'Guard'),"
            "EventIR(6,(2,1,0),'monster',(20,4,2,0,0,False,1,0,0),'Boss'),"
            "EventIR(7,(2,2,0),'goal',1,'Win')]; "
            "shops=(ShopIR(100,(1,0,1),'Shop','gold',('fixed',10,0),-1,"
            "(ShopOption('HP+200',10,hp=200),ShopOption('ATK+2',5,attack=2),ShopOption('ATK+5',10,attack=5),ShopOption('DEF+5',10,defense=5)),"
            "remote=True,remote_floors=frozenset({1})),"
            "ShopIR(101,(1,0,2),'KeySell','gold',('fixed',-10,0),-1,"
            "(ShopOption('SellY',-10,keys=((0,-1),)),),remote=True,remote_floors=frozenset({1}))); "
            "init=IRState((1,0,0),100,10,10,0,0,0,(2,0,0,0),0,gold=20); "
            "ir=StaticTowerIR('max_ad_parity',cells,{(1,6,0):(2,0,0)},events,init,(2,2,0),(2,2,0),shops=shops,objective='reach_goal'); "
        )
        ns = {}
        exec(script, ns)
        ir = ns["ir"]

        an = TowerAnalysis(ir)
        heur = _max_ad_exchange_priority(an)
        self.assertEqual(heur._rust_heur_spec[0], "max_ad_exchange")

        rs_vals = {}
        for mode in ("hp", "max_ad"):
            sol_rs, _ = solve_tower(ir, seconds=3.0, width=80, score_mode=mode)
            self.assertIsNotNone(sol_rs)
            fin_rs, _, min_rs = ir.verify_records(ir.unpack_route(sol_rs), require_economy=True)
            self.assertGreaterEqual(min_rs, 1)
            self.assertEqual(fin_rs.keys[:3], (0, 0, 0))
            rs_vals[mode] = (fin_rs.hp, fin_rs.attack, fin_rs.defense, fin_rs.keys)

            out = subprocess.check_output(
                [
                    sys.executable,
                    "-c",
                    script
                    + f"sol,_=solve_tower(ir,seconds=3.0,width=80,score_mode={mode!r}); "
                    "fin,_,m=ir.verify_records(ir.unpack_route(sol),require_economy=True); "
                    "print(fin.hp,fin.attack,fin.defense,m,*fin.keys)",
                ],
                env={**os.environ, "MOTA_DISABLE_RUST": "1"},
                text=True,
            ).strip()
            vals = [int(x) for x in out.split()]
            py_hp, py_a, py_d, py_min, *py_k = vals
            self.assertGreaterEqual(py_min, 1)
            self.assertEqual((py_hp, py_a, py_d, tuple(py_k)), rs_vals[mode], f"mode={mode}")

        self.assertGreater(
            rs_vals["max_ad"][1] + rs_vals["max_ad"][2],
            rs_vals["hp"][1] + rs_vals["hp"][2],
        )


    def test_max_ad_vampire_leaf_deferral_and_parity(self):
        # Asymmetric tower with a vampire drain, room-corner leaf potions, an alcove potion
        # hiding a key, and a final high-HP guard so deferring leaf HP in max_ad saves HP.
        cells = (
            {(1, x, y) for x in range(5) for y in range(2)}
            | {(1, 5, 1), (2, 0, 0), (2, 1, 0), (2, 2, 0)}
        )
        events = [
            EventIR(1, (1, 0, 1), "hp", 400, "CornerPotA"),
            EventIR(2, (1, 4, 1), "hp", 100, "AlcovePot"),
            EventIR(3, (1, 5, 1), "key", 0, "AlcoveKey"),
            EventIR(
                4,
                (1, 1, 0),
                "monster",
                (50, 20, 10, 0, 0, False, 1, 0, 0, (0.0, 0.0, 0, 0.0, 0, 0.5)),
                "VampireBat",
            ),
            EventIR(5, (1, 3, 0), "hp", 50, "CorridorPot"),
            EventIR(6, (2, 1, 0), "door", 0, "Door2"),
            EventIR(7, (2, 2, 0), "monster", (50, 350, 0, 0, 0, True, 1, 0, 0), "Guard"),
            EventIR(8, (2, 2, 0) if False else (2, 2, 0), "item", 0, "Unused") if False else EventIR(8, (2, 2, 0), "goal", 1, "Exit"),
        ]
        # Place Goal at (2,3,0) adjacent to Guard at (2,2,0)
        cells.add((2, 3, 0))
        events[-1] = EventIR(8, (2, 3, 0), "goal", 1, "Exit")
        portals = {(1, 4, 0): (2, 0, 0)}
        init = IRState((1, 0, 0), 200, 60, 50, 0, 0, 0, (0, 0, 0, 0), 0, gold=0, shop_counts=())
        tower = StaticTowerIR(
            "syn_vamp_leaf_defer",
            cells,
            portals,
            events,
            init,
            (2, 3, 0),
            (2, 3, 0),
            objective="reach_goal",
        )
        analysis = TowerAnalysis(tower)
        self.assertEqual(analysis.vampire_mask.bit_count(), 1)
        self.assertGreaterEqual(analysis.leaf_hp_mask.bit_count(), 1)
        self.assertTrue(bool(analysis.leaf_hp_mask & 1))  # CornerPotA (index 0) is leaf

        # hp mode does not defer CornerPotA at root; max_ad mode defers it
        v0, rc0, b0 = analysis.init_reach(init.done, init.at)
        py_hp_root, *_ = collect_free(tower, analysis, Node(init), v0, rc0, b0, defer_leaf_hp=False)
        py_ad_root, *_ = collect_free(tower, analysis, Node(init), v0, rc0, b0, defer_leaf_hp=True)
        self.assertTrue(bool(py_hp_root.state.done & 1))
        self.assertFalse(bool(py_ad_root.state.done & 1))

        # Rust solve vs Python fallback parity in max_ad
        sol_rs, _ = solve_tower(tower, seconds=5.0, width=60, score_mode="max_ad")
        self.assertIsNotNone(sol_rs)
        recs_rs = tower.unpack_route(sol_rs)
        st_rs, _, _ = tower.verify_records(recs_rs, require_economy=True)

        script = """
import json, os, sys
from mota.ir import EventIR, IRState, StaticTowerIR
from mota.static_solver import solve_tower
cells = set((1, x, y) for x in range(5) for y in range(2)) | {(1, 5, 1), (2, 0, 0), (2, 1, 0), (2, 2, 0), (2, 3, 0)}
events = [
    EventIR(1, (1, 0, 1), "hp", 400, "CornerPotA"),
    EventIR(2, (1, 4, 1), "hp", 100, "AlcovePot"),
    EventIR(3, (1, 5, 1), "key", 0, "AlcoveKey"),
    EventIR(4, (1, 1, 0), "monster", (50, 20, 10, 0, 0, False, 1, 0, 0, (0.0, 0.0, 0, 0.0, 0, 0.5)), "VampireBat"),
    EventIR(5, (1, 3, 0), "hp", 50, "CorridorPot"),
    EventIR(6, (2, 1, 0), "door", 0, "Door2"),
    EventIR(7, (2, 2, 0), "monster", (50, 350, 0, 0, 0, True, 1, 0, 0), "Guard"),
    EventIR(8, (2, 3, 0), "goal", 1, "Exit"),
]
init = IRState((1, 0, 0), 200, 60, 50, 0, 0, 0, (0, 0, 0, 0), 0, gold=0, shop_counts=())
tower = StaticTowerIR("syn_vamp_leaf_defer", cells, {(1, 4, 0): (2, 0, 0)}, events, init, (2, 3, 0), (2, 3, 0), objective="reach_goal")
sol, _ = solve_tower(tower, seconds=5.0, width=60, score_mode="max_ad")
recs = tower.unpack_route(sol)
st, _, _ = tower.verify_records(recs, require_economy=True)
print(json.dumps({"hp": st.hp, "atk": st.attack, "def": st.defense, "done": st.done}))
"""
        proc = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            check=True,
            env={**os.environ, "MOTA_DISABLE_RUST": "1"},
        )
        py_res = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(py_res["hp"], st_rs.hp)
        self.assertEqual(py_res["atk"], st_rs.attack)
        self.assertEqual(py_res["def"], st_rs.defense)
        self.assertEqual(py_res["done"], st_rs.done)

    def test_max_ad_zero_hp_disguised_lvup_rust_vs_python_parity(self):
        script = """
import json
from mota.ir import EventIR, IRState, ShopIR, ShopOption, StaticTowerIR
from mota.static_solver import solve_tower
cells = {(1, x, 0) for x in range(5)}
events = [
    EventIR(1, (1, 2, 0), "monster", (50, 10, 5, 0, 0, False, 1, 0, 0), "Slime"),
    EventIR(2, (1, 4, 0), "goal", 1, "Exit"),
]
shops = (ShopIR(1, (1, 0, 0), "XP Elder", "xp", ("fixed", 90, 0), -1, (
    ShopOption("Lv3 (+3000HP/+20A/+20D)", 270, hp=3000, attack=20, defense=20),
    ShopOption("+17 ATK (90)", 90, attack=17),
    ShopOption("+17 DEF (90)", 90, defense=17),
    ShopOption("+500 HP (50)", 50, hp=500),
), remote=True),)
init = IRState((1, 0, 0), 100, 20, 20, 0, 270, 0, (0, 0, 0, 0), 0, gold=0, shop_counts=())
tower = StaticTowerIR("syn_disguised", cells, {}, events, init, (1, 4, 0), (1, 4, 0), objective="reach_goal", shops=shops)
sol, _ = solve_tower(tower, seconds=5.0, width=60, score_mode="max_ad")
recs = tower.unpack_route(sol)
st, _, _ = tower.verify_records(recs, require_economy=True)
print(json.dumps({"hp": st.hp, "atk": st.attack, "def": st.defense, "xp": st.xp, "done": st.done}))
"""
        rs_proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True)
        py_proc = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            check=True,
            env={**os.environ, "MOTA_DISABLE_RUST": "1"},
        )
        rs_res = json.loads(rs_proc.stdout.strip().splitlines()[-1])
        py_res = json.loads(py_proc.stdout.strip().splitlines()[-1])
        self.assertEqual(rs_res, py_res)
        self.assertGreaterEqual(rs_res["atk"] + rs_res["def"], 91)

    def test_leaf_hp_mask_preserves_parallel_corridor_connectivity(self):
        # Two parallel corridor potions connecting entry (1,0,0) to (1,3,0): neither alone is a cut,
        # but removing both disconnects the vampire boss and exit.
        cells = {
            (1, 0, 0), (1, 0, 1), (1, 1, 0), (1, 1, 1),
            (1, 2, 0), (1, 2, 1), (1, 3, 0),
        }
        events = [
            EventIR(1, (1, 1, 0), "hp", 100, "CorridorPotA"),
            EventIR(2, (1, 1, 1), "hp", 100, "CorridorPotB"),
            EventIR(3, (1, 3, 0), "monster", (50, 20, 10, 0, 0, False, 1, 0, 0, (0.0, 0.0, 0, 0.0, 0, 0.5)), "VampBoss"),
        ]
        init = IRState((1, 0, 0), 200, 60, 50, 0, 0, 0, (0, 0, 0, 0), 0, gold=0, shop_counts=())
        tower = StaticTowerIR("syn_parallel_leaf_hp", cells, {}, events, init, (1, 3, 0), (1, 3, 0), objective="reach_goal")
        an = TowerAnalysis(tower)
        self.assertNotEqual(an.leaf_hp_mask & 0b11, 0b11)
        done_wo_leaf = ((1 << len(events)) - 1) & ~an.leaf_hp_mask & ~an.boss_mask
        _, rc, _ = an.init_reach(done_wo_leaf, init.at)
        self.assertTrue(bool(rc & an.boss_mask))

    def test_boss_unseal_weakening_talk_deficit_keys_and_scale_frontier_parity(self):
        cells = {(1, x, 0) for x in range(6)}
        events = [
            EventIR(1, (1, 1, 0), "talk", 1, "UnsealTalk"),
            EventIR(2, (1, 2, 0), "scale", (4, 3, 4, 3, 4, 3, 1, 1), "ScaleCross"),
            EventIR(3, (1, 3, 0), "door", 2, "MandRedDoor"),
            EventIR(4, (1, 5, 0), "monster", (99999, 9999, 5000, 0, 0, False, 1, 0, 0), "SealedDragon"),
        ]
        # Weakening mutation triggered by UnsealTalk (1,1,0) cuts SealedDragon -> BloodShadow (20000, 5000, 4000)
        muts = {(1, 5, 0): (((1, 1, 0), (20000, 5000, 4000, 0, 0, False, 1, 0, 0)),)}
        shops = (
            ShopIR(
                1,
                (1, 0, 0),
                "StatShop",
                "gold",
                ("fixed", 10, 0),
                -1,
                (
                    ShopOption("Atk+4", 10, attack=4),
                    ShopOption("Def+4", 10, defense=4),
                    ShopOption("BuyRed", 100, keys=((2, 1),)),
                    ShopOption("SellRed", -70, keys=((2, -1),)),
                    ShopOption("PureHP", 10, hp=500),
                ),
                remote=True,
            ),
        )
        init = IRState((1, 0, 0), 50000, 3200, 3500, 0, 0, 0, (0, 0, 0, 0), 0, gold=140, shop_counts=())
        tower = StaticTowerIR(
            "syn_unseal_deficit",
            cells,
            {},
            events,
            init,
            (1, 5, 0),
            (1, 5, 0),
            shops=shops,
            objective="reach_goal",
            enemy_mutations=muts,
        )
        an = TowerAnalysis(tower)
        self.assertTrue(bool(an.weakening_mut_triggers & 1))
        self.assertTrue(bool(an.boss_unseal_mask & 1))
        self.assertTrue(bool(an.mandatory_by_color[2] & (1 << 2)))
        self.assertGreater(an.boss_final_loss, 0)

        bridge = RustTowerBridge.from_analysis(tower, an)
        v0, rc0, b0 = an.init_reach(init.done, init.at)
        py_cf = collect_free(tower, an, Node(init), v0, rc0, b0, defer_leaf_hp=True)
        rs_cf = bridge.collect_free(Node(init), v0, rc0, b0)
        self.assertStateBitExact(py_cf[0].state, rs_cf[0].state, "weak_talk_collect_free")
        self.assertTrue(bool(py_cf[0].state.done & 1))

        # Parity of MaxAdExchangeRuntime with deficit key valuation & excess-ATK gate
        py_heur = _max_ad_exchange_priority(an, 0.0, 1.08, 0.50, 0.88)
        s_after_talk = py_cf[0].state
        s_with_key = IRState(
            s_after_talk.at, s_after_talk.hp, s_after_talk.attack, s_after_talk.defense,
            s_after_talk.ward, s_after_talk.xp, s_after_talk.rank, (0, 0, 1, 0),
            s_after_talk.done, gold=40, shop_counts=(),
        )
        s_excess_atk = IRState(
            s_after_talk.at, s_after_talk.hp, 4500, 4800,
            s_after_talk.ward, s_after_talk.xp, s_after_talk.rank, (0, 0, 1, 0),
            s_after_talk.done, gold=40, shop_counts=(),
        )
        for label_s, st in [("no_key", s_after_talk), ("with_key", s_with_key), ("excess_atk", s_excess_atk)]:
            self.assertAlmostEqual(
                py_heur(Node(st), None),
                bridge.eval_heuristic(st, None, py_heur._rust_heur_spec),
                places=9,
                msg=f"MaxAdExchange parity mismatch on {label_s}",
            )

        # Both Rust and Python solve with zero pure-HP buys and protect the frontier red door key before scale
        sol_rs, _ = solve_tower(tower, seconds=5.0, width=80, score_mode="max_ad")
        self.assertIsNotNone(sol_rs)
        recs_rs = tower.unpack_route(sol_rs)
        st_rs, _, _ = tower.verify_records(recs_rs, require_economy=True)
        self.assertTrue(all("PureHP" not in r["事件"] for r in recs_rs if r["类别"] == "shop"))

        script = """
import json
from mota.ir import EventIR, IRState, ShopIR, ShopOption, StaticTowerIR
from mota.static_solver import solve_tower
cells = {(1, x, 0) for x in range(6)}
events = [
    EventIR(1, (1, 1, 0), "talk", 1, "UnsealTalk"),
    EventIR(2, (1, 2, 0), "scale", (4, 3, 4, 3, 4, 3, 1, 1), "ScaleCross"),
    EventIR(3, (1, 3, 0), "door", 2, "MandRedDoor"),
    EventIR(4, (1, 5, 0), "monster", (99999, 9999, 5000, 0, 0, False, 1, 0, 0), "SealedDragon"),
]
muts = {(1, 5, 0): (((1, 1, 0), (20000, 5000, 4000, 0, 0, False, 1, 0, 0)),)}
shops = (ShopIR(1, (1, 0, 0), "StatShop", "gold", ("fixed", 10, 0), -1, (
    ShopOption("Atk+4", 10, attack=4), ShopOption("Def+4", 10, defense=4),
    ShopOption("BuyRed", 100, keys=((2, 1),)), ShopOption("SellRed", -70, keys=((2, -1),)),
    ShopOption("PureHP", 10, hp=500),
), remote=True),)
init = IRState((1, 0, 0), 50000, 3200, 3500, 0, 0, 0, (0, 0, 0, 0), 0, gold=140, shop_counts=())
tower = StaticTowerIR("syn_unseal_deficit", cells, {}, events, init, (1, 5, 0), (1, 5, 0), shops=shops, objective="reach_goal", enemy_mutations=muts)
sol, _ = solve_tower(tower, seconds=5.0, width=80, score_mode="max_ad")
recs = tower.unpack_route(sol)
st, _, _ = tower.verify_records(recs, require_economy=True)
print(json.dumps({"hp": st.hp, "atk": st.attack, "def": st.defense, "gold": st.gold, "done": st.done}))
"""
        py_proc = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            check=True,
            env={**os.environ, "MOTA_DISABLE_RUST": "1"},
        )
        py_res = json.loads(py_proc.stdout.strip().splitlines()[-1])
        self.assertEqual(py_res["hp"], st_rs.hp)
        self.assertEqual(py_res["atk"], st_rs.attack)
        self.assertEqual(py_res["def"], st_rs.defense)
        self.assertEqual(py_res["gold"], st_rs.gold)
        self.assertEqual(py_res["done"], st_rs.done)

    def test_cross_tier_fixed_shop_horizon_and_milestone_diff(self):
        if not HAS_RUST_CORE:
            self.skipTest("Rust extension not compiled")

        import mota.static_solver as ss

        cells = {(1, x, 0) for x in range(6)}
        events = [
            EventIR(1, (1, 1, 0), "gold", 200, "Gold1"),
            EventIR(2, (1, 2, 0), "door", 0, "YellowDoor"),
            EventIR(3, (1, 3, 0), "gold", 200, "Gold2"),
            EventIR(4, (1, 5, 0), "monster", (400, 60, 20, 0, 0, False, 1, 0, 0), "Boss"),
        ]
        shops = (
            ShopIR(
                1,
                (1, 0, 0),
                "Tier1",
                "gold",
                ("fixed", 25, 0),
                -1,
                (ShopOption("Atk+4", 25, attack=4), ShopOption("HP+200", 25, hp=200)),
                remote=True,
            ),
            ShopIR(
                2,
                (1, 4, 1),
                "Tier2",
                "gold",
                ("fixed", 100, 0),
                -1,
                (ShopOption("Atk+20", 100, attack=20), ShopOption("HP+1000", 100, hp=1000)),
                remote=False,
            ),
        )
        init = IRState((1, 0, 0), 500, 25, 10, 0, 0, 0, (1, 0, 0, 0), 0, gold=100, shop_counts=())
        tower = StaticTowerIR(
            "syn_cross_tier_milestone",
            cells,
            {},
            events,
            init,
            (1, 5, 0),
            (1, 5, 0),
            shops=shops,
            objective="reach_goal",
        )
        an = TowerAnalysis(tower)
        heur = _shop_exchange_priority(an, 1.6, 1.4, 0.33, horizon_decay=True)
        tc = an.shop_vis_mask[1]

        rs_ms, _, rs_ms_exp = bucketed_beam_search(
            tower, an, 40, an.door_indices, heur, target_comp=tc, diversity_mode=2
        )
        rs_sol, _, rs_exp = bucketed_beam_search(
            tower, an, 40, an.door_indices, heur, diversity_mode=2
        )
        old_flag = ss.HAS_RUST_CORE
        try:
            ss.HAS_RUST_CORE = False
            py_ms, _, py_ms_exp = bucketed_beam_search(
                tower, an, 40, an.door_indices, heur, target_comp=tc, diversity_mode=2
            )
            py_sol, _, py_exp = bucketed_beam_search(
                tower, an, 40, an.door_indices, heur, diversity_mode=2
            )
        finally:
            ss.HAS_RUST_CORE = old_flag

        self.assertIsNotNone(rs_ms)
        self.assertIsNotNone(py_ms)
        self.assertStateBitExact(py_ms.state, rs_ms.state, "milestone target_comp")
        self.assertEqual(rs_ms_exp, py_ms_exp)

        self.assertIsNotNone(rs_sol)
        self.assertIsNotNone(py_sol)
        self.assertStateBitExact(py_sol.state, rs_sol.state, "horizon + diversity_mode=2")
        self.assertEqual(rs_exp, py_exp)
        recs = tower.unpack_route(rs_sol)
        st, _, _ = tower.verify_records(recs, require_economy=True)
        self.assertEqual(st.hp, rs_sol.state.hp)

    def test_cross_tier_linear_throttling_completeness_and_xp_implied_parity(self):
        import mota.static_solver as ss

        # 1) Adversarial shared-counter completeness: shop[0] (counter 0, 100g+0, +3 ATK) is
        #    initially worse than shop[1] (counter 1, 99g+1000*m, +3 ATK), EXCEPT shop[1] also
        #    shares counter 1 with a required +500 DEF option that costs 99g at m=0 but 1099g at m=1.
        #    Completeness-preserving throttling caps shop[0] at k=1 (never k=0), so buying +3 ATK
        #    at shop[0] and +500 DEF at shop[1] still solves the tower in both Python and Rust.
        cells = {(1, x, 0) for x in range(5)} | {(1, 0, 1), (1, 1, 1)}
        events = [
            EventIR(1, (1, 3, 0), "monster", (100, 505, 10, 0, 0, False, 1, 0, 0), "WallBoss"),
            EventIR(2, (1, 4, 0), "goal", 1, "Exit"),
        ]
        shops_adv = (
            ShopIR(
                1,
                (1, 0, 1),
                "EarlyLinear",
                "gold",
                ("linear", 100, 1),
                0,
                (ShopOption("Atk+3", 100, attack=3),),
                remote=False,
            ),
            ShopIR(
                2,
                (1, 1, 1),
                "SteepSharedLinear",
                "gold",
                ("linear", 99, 1000),
                1,
                (
                    ShopOption("Atk+3", 99, attack=3),
                    ShopOption("Def+500", 99, defense=500),
                ),
                remote=False,
            ),
        )
        init_adv = IRState(
            (1, 0, 0), 20, 10, 10, 0, 0, 0, (0, 0, 0, 0), 0, gold=199, shop_counts=(0, 0)
        )
        tower_adv = StaticTowerIR(
            "syn_adv_shared_counter",
            cells,
            {},
            events,
            init_adv,
            (1, 4, 0),
            (1, 4, 0),
            shops=shops_adv,
            objective="reach_goal",
        )
        an_adv = TowerAnalysis(tower_adv)
        heur_adv = _shop_exchange_priority(an_adv, 1.6, 1.4, 0.33)
        rs_sol, _, rs_exp = bucketed_beam_search(
            tower_adv, an_adv, 40, an_adv.door_indices, heur_adv, enable_macros=True
        )
        old_flag = ss.HAS_RUST_CORE
        try:
            ss.HAS_RUST_CORE = False
            py_sol, _, py_exp = bucketed_beam_search(
                tower_adv, an_adv, 40, an_adv.door_indices, heur_adv, enable_macros=True
            )
        finally:
            ss.HAS_RUST_CORE = old_flag
        self.assertIsNotNone(rs_sol)
        self.assertIsNotNone(py_sol)
        self.assertStateBitExact(py_sol.state, rs_sol.state, "adv_shared_counter")
        self.assertEqual(rs_exp, py_exp)
        recs = tower_adv.unpack_route(rs_sol)
        st, _, _ = tower_adv.verify_records(recs, require_economy=True)
        self.assertEqual(st.hp, rs_sol.state.hp)
        self.assertEqual(st.shop_counts, (1, 1))

        # 2) Multi-tier bundle XP shops (no pure-HP option) + unreachable higher-tier linear shop:
        #    verify best_implied weighted stat calibration parity and _find_higher_tier_shop_milestones.
        cells2 = {(1, x, 0) for x in range(6)} | {(1, 0, 1), (1, 1, 1), (1, 3, 1), (1, 4, 1)}
        events2 = [
            EventIR(1, (1, 2, 0), "door", 0, "Gate"),
            EventIR(2, (1, 4, 0), "monster", (50, 20, 10, 0, 0, False, 1, 0, 0), "Guard"),
            EventIR(3, (1, 5, 0), "goal", 1, "Exit"),
        ]
        shops2 = (
            ShopIR(
                1,
                (1, 0, 1),
                "GoldTier1",
                "gold",
                ("linear", 20, 1),
                0,
                (ShopOption("Atk+3", 20, attack=3), ShopOption("Def+3", 20, defense=3), ShopOption("HP+500", 20, hp=500)),
                remote=False,
            ),
            ShopIR(
                2,
                (1, 3, 1),
                "GoldTier2",
                "gold",
                ("linear", 50, 2),
                1,
                (ShopOption("Atk+6", 50, attack=6), ShopOption("Def+6", 50, defense=6), ShopOption("HP+800", 50, hp=800)),
                remote=False,
            ),
            ShopIR(
                3,
                (1, 1, 1),
                "XpTier1",
                "xp",
                ("fixed", 70, 0),
                -1,
                (ShopOption("Lv1", 70, hp=300, attack=3, defense=3),),
                remote=False,
            ),
            ShopIR(
                4,
                (1, 4, 1),
                "XpTier2",
                "xp",
                ("fixed", 190, 0),
                -1,
                (ShopOption("Lv3", 190, hp=1000, attack=10, defense=10),),
                remote=False,
            ),
        )
        init2 = IRState(
            (1, 0, 0), 500, 30, 20, 0, 200, 0, (1, 0, 0, 0), 0, gold=200, shop_counts=(0, 0)
        )
        tower2 = StaticTowerIR(
            "syn_xp_implied_and_milestones",
            cells2,
            {},
            events2,
            init2,
            (1, 5, 0),
            (1, 5, 0),
            shops=shops2,
            objective="reach_goal",
        )
        an2 = TowerAnalysis(tower2)
        milestones = ss._find_higher_tier_shop_milestones(an2)
        self.assertEqual([si for si, _ in milestones], [1])

        bridge2 = RustTowerBridge.from_analysis(tower2, an2)
        h_xp = _shop_exchange_priority(an2, 2.2, 0.8, 0.33, horizon_decay=True)
        # Compare Python vs Rust heuristic evaluation on pre-buy vs inferior-XP-buy states
        s_base = init2
        s_inf_xp = IRState(
            (1, 1, 0), 800, 33, 23, 0, 130, 0, (1, 0, 0, 0), 0, gold=200, shop_counts=(0, 0)
        )
        for lbl, st_chk in [("base", s_base), ("inf_xp", s_inf_xp)]:
            self.assertAlmostEqual(
                h_xp(Node(st_chk), None),
                bridge2.eval_heuristic(st_chk, None, h_xp._rust_heur_spec),
                places=5,
                msg=f"xp_implied parity mismatch on {lbl}",
            )
        # Inferior XP shop buy should NOT gain score over holding XP for XpTier2
        self.assertLess(h_xp(Node(s_inf_xp), None), h_xp(Node(s_base), None))

    def test_unbuyable_scarce_keys_escalating_shop_smooth_stat_and_parity(self):
        import mota.static_solver as ss
        # Synthetic scarce-key tower: 2 yellow doors vs 1 yellow key (no key shop),
        # escalating linear gold shop (+2 ATK / +2 DEF / +400 HP), decoy door vs boss gate.
        cells = {
            (1, 0, 0), (1, 1, 0), (1, 2, 0), (1, 3, 0), (1, 4, 0),
            (1, 1, 1), (1, 1, 2),
            (1, 0, 1), (1, 0, 2),
        }
        events = [
            EventIR(1, (1, 0, 1), "key", (0, 1), "YKey"),
            EventIR(2, (1, 1, 1), "door", 0, "DecoyYDoor"),
            EventIR(3, (1, 1, 2), "gold", 30, "DecoyGold"),
            EventIR(4, (1, 2, 0), "door", 0, "MandYDoor"),
            EventIR(5, (1, 3, 0), "monster", (120, 40, 26, 50, 0, False, 1, 0, 0), "Guard"),
            EventIR(6, (1, 4, 0), "monster", (240, 56, 34, 0, 0, False, 1, 0, 0), "Boss"),
        ]
        shops = (
            ShopIR(
                1,
                (1, 0, 2),
                "LinearShop",
                "gold",
                ("linear", 20, 1),
                0,
                (
                    ShopOption("Atk+2", 20, attack=2),
                    ShopOption("Def+2", 20, defense=2),
                    ShopOption("HP+400", 20, hp=400),
                ),
                remote=False,
            ),
        )
        init = IRState(
            (1, 0, 0), 800, 24, 18, 0, 0, 0, (0, 0, 0, 0), 0, gold=600, shop_counts=(0,)
        )
        tower = StaticTowerIR(
            "syn_unbuyable_scarce_linear_shop",
            cells,
            {},
            events,
            init,
            (1, 4, 0),
            (1, 4, 0),
            shops=shops,
            objective="reach_goal",
        )
        an = TowerAnalysis(tower)
        self.assertEqual(an.unbuyable_scarce_keys, (0,))

        bridge = RustTowerBridge.from_analysis(tower, an)
        for tag, h in [
            ("smooth_bal", ss._smooth_stat_priority(an, 1.5, 1.5, 0.85)),
            ("smooth_atk", ss._smooth_stat_priority(an, 1.8, 1.2, 0.6)),
        ]:
            self.assertAlmostEqual(
                h(Node(init), None),
                bridge.eval_heuristic(init, None, h._rust_heur_spec),
                places=5,
                msg=f"{tag} parity mismatch on unbuyable_scarce_keys tower",
            )

        sol, _ = solve_tower(tower, seconds=5.0, width=80)
        self.assertIsNotNone(sol)
        recs = tower.unpack_route(sol)
        fin, _, min_hp = tower.verify_records(recs, require_economy=True)
        self.assertGreater(fin.hp, 0)
        self.assertGreater(min_hp, 0)

    def test_h3_audit_shop_pricing_keys_remote_smooth_and_unlock_parity(self):
        """Regression suite for H3 audit bugs (H3-1 through H3-7) across Python & Rust."""
        import mota.static_solver as ss
        from mota.static_solver import (
            _shop_exchange_priority,
            _smooth_stat_priority,
            bucketed_beam_search,
            validate_tower_health,
        )

        # H3-1: ('square', a) pricing in validate_tower_health and esc_items parity
        cells1 = {(1, x, 0) for x in range(4)} | {(1, 0, 1)}
        events1 = [
            EventIR(1, (1, 2, 0), "monster", (50, 25, 15, 0, 0, False, 1, 0, 0), "Boss"),
            EventIR(2, (1, 3, 0), "goal", 1, "Exit"),
        ]
        shops1 = (
            ShopIR(
                1,
                (1, 0, 1),
                "SqShop",
                "gold",
                ("square", 10),
                0,
                (ShopOption("Atk+5", None, attack=5), ShopOption("HP+200", None, hp=200)),
            ),
        )
        init1 = IRState((1, 0, 0), 300, 12, 10, 0, 0, 0, (0, 0, 0, 0), 0, gold=60, shop_counts=(0,))
        t1 = StaticTowerIR("h3_1_sq", cells1, {}, events1, init1, (1, 2, 0), (1, 3, 0), shops=shops1)
        ok1, reason1 = validate_tower_health(t1)
        self.assertTrue(ok1, f"H3-1a failed: {reason1}")
        an1 = TowerAnalysis(t1)
        h1 = _shop_exchange_priority(an1, 1.5, 1.0, 0.5)
        b1 = RustTowerBridge.from_analysis(t1, an1)
        st_after = IRState((1, 0, 0), 300, 17, 10, 0, 0, 0, (0, 0, 0, 0), 0, gold=50, shop_counts=(2,))
        st_initc = IRState((1, 0, 0), 300, 17, 10, 0, 0, 0, (0, 0, 0, 0), 0, gold=50, shop_counts=(0,))
        self.assertLess(h1(Node(st_after), ()), h1(Node(st_initc), ()))
        self.assertAlmostEqual(
            h1(Node(st_after), ()), b1.eval_heuristic(st_after, (), h1._rust_heur_spec), places=6
        )
        self.assertAlmostEqual(
            h1(Node(st_initc), ()), b1.eval_heuristic(st_initc, (), h1._rust_heur_spec), places=6
        )

        # H3-2: 3-key and 5-key towers in _shop_exchange_priority with Rust parity
        cells2 = {(1, x, 0) for x in range(4)} | {(1, 0, 1)}
        shops2 = (ShopIR(1, (1, 0, 1), "G", "gold", ("fixed", 10, 0), -1, (ShopOption("HP", 10, hp=100),)),)
        events3k = [EventIR(1, (1, 1, 0), "door", 0, "YDoor"), EventIR(2, (1, 3, 0), "goal", 1, "Exit")]
        init3k = IRState((1, 0, 0), 100, 10, 10, 0, 0, 0, (1, 0, 0), 0, gold=20)
        t3k = StaticTowerIR("h3_2_3k", cells2, {}, events3k, init3k, (1, 3, 0), (1, 3, 0), key_names=("Y", "B", "R"), shops=shops2)
        an3k = TowerAnalysis(t3k)
        h3k = _shop_exchange_priority(an3k, 1.5, 1.0, 1.2)
        b3k = RustTowerBridge.from_analysis(t3k, an3k)
        self.assertAlmostEqual(
            h3k(Node(init3k), ()), b3k.eval_heuristic(init3k, (), h3k._rust_heur_spec), places=6
        )

        events5k = [EventIR(1, (1, 1, 0), "door", 4, "K5Door"), EventIR(2, (1, 3, 0), "goal", 1, "Exit")]
        init5k = IRState((1, 0, 0), 100, 10, 10, 0, 0, 0, (0, 0, 0, 0, 1), 0, gold=20)
        t5k = StaticTowerIR("h3_2_5k", cells2, {}, events5k, init5k, (1, 3, 0), (1, 3, 0), key_names=("Y", "B", "R", "G", "P"), shops=shops2)
        an5k = TowerAnalysis(t5k)
        h5k = _shop_exchange_priority(an5k, 1.5, 1.0, 1.5)
        b5k = RustTowerBridge.from_analysis(t5k, an5k)
        self.assertAlmostEqual(
            h5k(Node(init5k), ()), b5k.eval_heuristic(init5k, (), h5k._rust_heur_spec), places=6
        )

        # H3-4: Fixed-cost option inside high-counter shop (width=1 must not lock max_steps=1)
        cells4 = {(1, x, 0) for x in range(5)} | {(1, 0, 1), (1, 1, 1)}
        events4 = [
            EventIR(1, (1, 2, 0), "monster", (10, 15, 17, 0, 0, False, 1, 0, 0), "MidGate"),
            EventIR(2, (1, 4, 0), "monster", (10, 10, 0, 0, 0, False, 1, 0, 0), "Boss"),
        ]
        shops4 = (
            ShopIR(1, (1, 0, 1), "CntFixedOpt", "gold", ("linear", 20, 100), 0, (ShopOption("A2Fix", 20, attack=2),)),
            ShopIR(2, (1, 1, 1), "ExpShop", "gold", ("fixed", 80, 0), -1, (ShopOption("A6", 80, attack=6),)),
        )
        init4 = IRState((1, 0, 0), 50, 10, 10, 0, 0, 0, (0, 0, 0, 0), 0, gold=80, shop_counts=(10,))
        t4 = StaticTowerIR("h3_4_fixopt", cells4, {}, events4, init4, (1, 4, 0), (1, 4, 0), shops=shops4)
        an4 = TowerAnalysis(t4)
        heur4 = _shop_exchange_priority(an4)
        rs4, _, _ = bucketed_beam_search(t4, an4, 1, an4.door_indices, heur4, enable_macros=False)
        old_flag = ss.HAS_RUST_CORE
        try:
            ss.HAS_RUST_CORE = False
            py4, _, _ = bucketed_beam_search(t4, an4, 1, an4.door_indices, heur4, enable_macros=False)
        finally:
            ss.HAS_RUST_CORE = old_flag
        self.assertIsNotNone(rs4)
        self.assertIsNotNone(py4)

        # H3-5: Floor-restricted remote shop in stair-merged group
        cells5 = {(1, 0, 0), (1, 1, 0), (1, 2, 0), (2, 0, 0), (2, 1, 0)}
        portals5 = {(1, 1, 0): (2, 0, 0), (2, 0, 0): (1, 1, 0)}
        events5 = [EventIR(1, (1, 2, 0), "monster", (100, 30, 15, 0, 0, False, 1, 0, 0), "Boss")]
        shops5 = (
            ShopIR(
                1,
                (2, 9, 9),
                "F2Remote",
                "gold",
                ("fixed", 20, 0),
                -1,
                (ShopOption("A10", 20, attack=10), ShopOption("HP200", 20, hp=200)),
                remote=True,
                remote_floors=frozenset({2}),
            ),
        )
        init5 = IRState((1, 0, 0), 150, 10, 10, 0, 0, 0, (0, 0, 0, 0), 0, gold=40)
        t5 = StaticTowerIR("h3_5_rf", cells5, portals5, events5, init5, (1, 2, 0), (1, 2, 0), shops=shops5)
        # Also verify merged cross-floor group explicitly picks the matching floor cell
        t5.groups = [[(1, 0, 0), (1, 1, 0), (2, 0, 0), (2, 1, 0)], [(1, 2, 0)]]
        t5.part = {c: 0 for c in t5.groups[0]}
        t5.part[(1, 2, 0)] = 1
        t5.edges = [2, 1]
        t5.contacts = [{0: (1, 1, 0)}, {0: (1, 2, 0)}]
        t5.shop_contacts = [{}, {}]
        an5_merged = TowerAnalysis(t5)
        self.assertNotEqual(an5_merged.shop_vis_mask[0], 0)
        self.assertEqual(an5_merged.shop_adj_origins[0][0][1][0], 2)
        t5_clean = StaticTowerIR("h3_5_rf_clean", cells5, portals5, events5, init5, (1, 2, 0), (1, 2, 0), shops=shops5)
        rs5_sol, _ = solve_tower(t5_clean, seconds=2.0)
        self.assertIsNotNone(rs5_sol)
        t5_clean.verify_records(t5_clean.unpack_route(rs5_sol), require_economy=True)
        try:
            ss.HAS_RUST_CORE = False
            py5_sol, _ = solve_tower(t5_clean, seconds=2.0)
        finally:
            ss.HAS_RUST_CORE = old_flag
        self.assertIsNotNone(py5_sol)
        t5_clean.verify_records(t5_clean.unpack_route(py5_sol), require_economy=True)

        # H3-6: _smooth_stat_priority parity on high-purge boss + one-way portal
        cells6 = {(1, 0, 0), (1, 0, 1), (1, 0, 2), (1, 1, 0), (2, 0, 0), (2, 1, 0)}
        portals6 = {(1, 1, 0): (2, 0, 0)}
        boss6 = (200, 30, 10, 0, 0, False, 1, 0, 0, (0.0, 0.0, 0, 5.0, 0, 0.0, False, False, False))
        events6 = [
            EventIR(1, (1, 0, 1), "monster", (20, 12, 5, 0, 0, False, 1, 0, 0), "SideGuard"),
            EventIR(2, (1, 0, 2), "hp", 500, "LeftBehindPot"),
            EventIR(3, (2, 1, 0), "monster", boss6, "PurgeBoss"),
        ]
        init6 = IRState((1, 0, 0), 500, 20, 10, 10, 0, 0, (0, 0, 0, 0), 0)
        t6 = StaticTowerIR("h3_6_smooth", cells6, portals6, events6, init6, (2, 1, 0), (2, 1, 0), objective="reach_goal")
        an6 = TowerAnalysis(t6)
        h6 = _smooth_stat_priority(an6, 1.0, 1.0, 1.0, 0.5)
        b6 = RustTowerBridge.from_analysis(t6, an6)
        st_f2 = IRState((2, 0, 0), 500, 20, 10, 15, 0, 0, (0, 0, 0, 0), 0)
        self.assertAlmostEqual(
            h6(Node(st_f2), ()), b6.eval_heuristic(st_f2, (), h6._rust_heur_spec), places=6
        )

        # H3-7: Multi-bit shop_unlock_mask full bitmask check in Rust
        cells7 = {(1, x, 0) for x in range(5)} | {(1, 0, 1), (1, 1, 1), (1, 2, 1)}
        events7 = [
            EventIR(1, (1, 0, 1), "item", 1, "SwitchA"),
            EventIR(2, (1, 1, 1), "item", 1, "SwitchB"),
            EventIR(3, (1, 3, 0), "monster", (100, 30, 20, 0, 0, False, 1, 0, 0), "Boss"),
            EventIR(4, (1, 4, 0), "goal", 1, "Exit"),
        ]
        shops7 = (ShopIR(1, (1, 2, 1), "DualLockShop", "gold", ("fixed", 10, 0), -1, (ShopOption("A15", 10, attack=15),)),)
        init7 = IRState((1, 0, 0), 200, 10, 10, 0, 0, 0, (0, 0, 0, 0), 0, gold=20)
        t7 = StaticTowerIR("h3_7_lock", cells7, {}, events7, init7, (1, 3, 0), (1, 4, 0), shops=shops7, objective="reach_goal")
        t7.shop_unlock_mask[0] = 0b11
        an7 = TowerAnalysis(t7)
        b7 = RustTowerBridge.from_analysis(t7, an7)
        st_only_b = IRState((1, 0, 0), 200, 10, 10, 0, 0, 0, (0, 0, 0, 0), 0b10, gold=20)
        self.assertIsNone(t7.resolve_shop(st_only_b, 0, 0, (1, 2, 0)))
        self.assertIsNone(b7.resolve_shop(st_only_b, 0, 0, (1, 2, 0)))
        st_both = IRState((1, 0, 0), 200, 10, 10, 0, 0, 0, (0, 0, 0, 0), 0b11, gold=20)
        py_ok = t7.resolve_shop(st_both, 0, 0, (1, 2, 0))
        rs_ok = b7.resolve_shop(st_both, 0, 0, (1, 2, 0))
        self.assertIsNotNone(py_ok)
        self.assertIsNotNone(rs_ok)
        self.assertStateBitExact(py_ok, rs_ok, "h3_7_both_switches")

    def test_audit_h8_bigint_overflow_and_fallback(self):
        """H8-1..H8-5: Big-int overflow, i32 key overflow, shop price truncation, and battle_loss parity."""
        from mota.rust_core import battle_loss_direct, tower_fits_rust_int_bounds
        from mota.static_solver import solve_tower

        def _make_linear(
            init_hp=1000,
            init_atk=100,
            init_def=100,
            init_gold=0,
            init_keys=(0, 0, 0, 0),
            events=(),
            shops=(),
            difficulty="hard",
        ):
            n = len(events) + 2
            cells = {(0, 0, x) for x in range(n)}
            ev_list = []
            for idx, (kind, val) in enumerate(events):
                ev_list.append(EventIR(idx, (0, 0, idx + 1), kind, val, f"{kind}_{idx}"))
            ev_list.append(EventIR(len(ev_list), (0, 0, n - 1), "goal", 0, "Goal"))
            sc = tuple(0 for s in shops if s.counter_id >= 0)
            init = IRState(
                at=(0, 0, 0),
                hp=init_hp,
                attack=init_atk,
                defense=init_def,
                ward=0,
                xp=0,
                rank=0,
                keys=init_keys,
                done=0,
                gold=init_gold,
                shop_counts=sc,
            )
            return StaticTowerIR(
                name="h8_test",
                cells=cells,
                portals={},
                events=ev_list,
                initial=init,
                boss_at=(0, 0, n - 1),
                exit_at=(0, 0, n - 1),
                shops=tuple(shops),
                objective="reach_goal",
                difficulty=difficulty,
            )

        # H8-1: > i64::MAX initial HP & HP event cleanly falls back to Python without OverflowError.
        t1 = _make_linear(
            init_hp=10**19,
            init_atk=1000,
            init_def=1000,
            events=[("hp", 10**19), ("monster", (1000, 2000, 500, 0, 0, False, 1, 0, 0))],
        )
        an1 = TowerAnalysis(t1)
        self.assertFalse(tower_fits_rust_int_bounds(t1, an1))
        sol1, _ = solve_tower(t1, width=32, seconds=1.0)
        self.assertIsNotNone(sol1)
        self.assertEqual(sol1.state.hp, 2 * 10**19 - 1000)

        # H8-2: Inputs < i64::MAX whose cumulative sum/scale/gold exceeds i64::MAX fall back cleanly.
        half = 6 * 10**18
        big_dmg_mob = (200, 10**18 + 100, 0, 0, 0, False, 1, 0, 0)  # atk=100,def=100 => 1e18 loss
        t2a = _make_linear(init_hp=half, events=[("hp", half), ("monster", big_dmg_mob)])
        self.assertFalse(tower_fits_rust_int_bounds(t2a, TowerAnalysis(t2a)))
        sol2a, _ = solve_tower(t2a, width=32, seconds=1.0)
        self.assertIsNotNone(sol2a)
        self.assertEqual(sol2a.state.hp, 11 * 10**18)

        t2b = _make_linear(
            init_hp=half,
            events=[("scale", (2, 1, 1, 1, 1, 1, 1, 1)), ("monster", big_dmg_mob)],
        )
        self.assertFalse(tower_fits_rust_int_bounds(t2b, TowerAnalysis(t2b)))
        sol2b, _ = solve_tower(t2b, width=32, seconds=1.0)
        self.assertIsNotNone(sol2b)
        self.assertEqual(sol2b.state.hp, 11 * 10**18)

        sh2c = ShopIR(
            0,
            (0, 1, 0),
            "BigShop",
            "gold",
            ("fixed", 0, 0),
            -1,
            (ShopOption("Atk+100", 8 * 10**18, attack=100),),
            remote=True,
        )
        t2c = _make_linear(
            init_hp=1000,
            init_atk=10,
            init_def=100,
            init_gold=half,
            events=[("gold", half), ("monster", (100, 100, 50, 0, 0, False, 1, 0, 0))],
            shops=(sh2c,),
        )
        self.assertFalse(tower_fits_rust_int_bounds(t2c, TowerAnalysis(t2c)))
        sol2c, _ = solve_tower(t2c, width=32, seconds=1.0)
        self.assertIsNotNone(sol2c)
        self.assertEqual(sol2c.state.hp, 1000)

        # H8-3: ShopData::price i128->i64 overflow must not wrap negative and allow illegal buys.
        sh3 = ShopIR(
            0,
            (0, 1, 0),
            "SquareShop",
            "gold",
            ("square", 3 * 10**18, 0),
            0,
            (ShopOption("Atk+50", None, attack=50),),
            remote=True,
        )
        t3 = _make_linear(
            init_hp=100,
            init_atk=10,
            init_def=0,
            init_gold=4 * 10**18,
            events=[("monster", (50, 10, 50, 0, 0, False, 1, 0, 0))],
            shops=(sh3,),
        )
        an3 = TowerAnalysis(t3)
        b3 = RustTowerBridge.from_analysis(t3, an3)
        st_after_1 = b3.resolve_shop(t3.initial, 0, 0, (0, 0, 0))
        self.assertIsNotNone(st_after_1)
        # Second purchase costs 1.2e19 > i64::MAX; must be rejected (None), not wrapped negative.
        self.assertIsNone(b3.resolve_shop(st_after_1, 0, 0, (0, 0, 0)))
        sol3, _ = solve_tower(t3, width=32, seconds=1.0)
        self.assertIsNotNone(sol3)
        # Only 1 legal purchase (atk 10->60, 4 hits * 10 = 40 dmg => 60 HP); illegal 2nd buy would give 100 HP.
        self.assertEqual(sol3.state.hp, 60)

        # H8-4: KeyArray i32 overflow (2^31 - 1 + 1 and init 2^31) falls back cleanly to Python.
        t4a = _make_linear(init_keys=(2**31 - 1, 0, 0, 0), events=[("key", 0), ("door", 0)])
        self.assertFalse(tower_fits_rust_int_bounds(t4a, TowerAnalysis(t4a)))
        sol4a, _ = solve_tower(t4a, width=32, seconds=1.0)
        self.assertIsNotNone(sol4a)
        self.assertEqual(sol4a.state.hp, 1000)

        t4b = _make_linear(init_keys=(2**31, 0, 0, 0), events=[("door", 0)])
        self.assertFalse(tower_fits_rust_int_bounds(t4b, TowerAnalysis(t4b)))
        sol4b, _ = solve_tower(t4b, width=32, seconds=1.0)
        self.assertIsNotNone(sol4b)
        self.assertEqual(sol4b.state.hp, 1000)

        # H8-5: battle_loss_direct returns exact > i64::MAX loss; in-tower > i64::MAX loss does not crash.
        enemy_huge = (2 * 10**18, 100, 0, 0, 0, False, 1, 0, 0)
        py_loss = _make_linear().battle_loss(enemy_huge, 1, 0, 0)
        rs_loss = battle_loss_direct(enemy_huge, 1, 0, 0, True, "hard")
        self.assertEqual(rs_loss, py_loss)
        self.assertGreater(rs_loss, (1 << 63) - 1)

        enemy_wrap = (10**18, 100, 0, 0, 0, False, 1, 0, 0)
        t5 = _make_linear(init_hp=100, init_atk=10, init_def=0, events=[("monster", enemy_wrap)])
        an5 = TowerAnalysis(t5)
        b5 = RustTowerBridge.from_analysis(t5, an5)
        self.assertIsNone(b5.resolve(t5.initial, 0, (0, 0, 0)))
        sol5, _ = solve_tower(t5, width=32, seconds=1.0)
        self.assertIsNone(sol5)

        # Positive control: standard towers still fit Rust bounds and use Rust acceleration.
        t_ok = _make_linear(init_hp=1000, events=[("hp", 500), ("key", 0), ("door", 0)])
        self.assertTrue(tower_fits_rust_int_bounds(t_ok, TowerAnalysis(t_ok)))

        # V1: Zero/free-base-cost escalating shops (linear(0,10) & quadratic(0,10)) must not bypass bounds.
        boss_v1 = (2, 5 * 10**18, 0, 0, 0, False, 2, 0, 0)
        for pricing in (("linear", 0, 10), ("quadratic", 0, 10)):
            sh_v1 = ShopIR(
                0,
                (0, 1, 0),
                "FreeFirstShop",
                "gold",
                pricing,
                0,
                (ShopOption("HP+6e18", None, hp=6 * 10**18),),
                remote=False,
            )
            t_v1 = _make_linear(
                init_hp=5 * 10**18,
                init_atk=1,
                init_def=0,
                init_gold=10,
                events=[("monster", boss_v1)],
                shops=(sh_v1,),
            )
            self.assertFalse(tower_fits_rust_int_bounds(t_v1, TowerAnalysis(t_v1)))
            sol_v1, _ = solve_tower(t_v1, width=32, seconds=1.0)
            self.assertIsNotNone(sol_v1)
            self.assertEqual(sol_v1.state.hp, 7 * 10**18)

        # V2: Negative-cost trade (selling key for 6e18 gold) & negative toll must count toward currency bounds.
        t_v2 = _make_linear(
            init_hp=1000,
            init_atk=10,
            init_def=0,
            init_gold=6 * 10**18,
            init_keys=(1, 0, 0, 0),
            events=[
                ("trade", ("gold", -6 * 10**18, 0, 0, 0, 0, ((0, -1),))),
                ("toll", 5 * 10**18),
                ("toll", 5 * 10**18),
                ("monster", (1, 1, 0, 0, 0, False, 1, 0, 0)),
            ],
        )
        self.assertFalse(tower_fits_rust_int_bounds(t_v2, TowerAnalysis(t_v2)))
        sol_v2, _ = solve_tower(t_v2, width=32, seconds=1.0)
        self.assertIsNotNone(sol_v2)
        self.assertEqual(sol_v2.state.hp, 1000)

    def test_shop_exchange_concave_rust_python_parity(self):
        from dataclasses import replace
        from mota.ir import EventIR, IRState, ShopIR, ShopOption, StaticTowerIR
        from mota.static_solver import (
            Node,
            TowerAnalysis,
            _shop_exchange_priority,
            bucketed_beam_search,
        )

        cells = {(1, x, 0) for x in range(7)} | {(1, 1, 1), (1, 4, 1)}
        events = [
            EventIR(1, (1, 2, 0), "monster", (80, 35, 15, 20, 0, False, 1, 0, 50), "m1"),
            EventIR(2, (1, 3, 0), "monster", (120, 48, 22, 20, 0, False, 1, 0, 60), "m2"),
            EventIR(3, (1, 5, 0), "monster", (200, 70, 42, 0, 0, False, 1, 0, 0), "guard_boss"),
            EventIR(4, (1, 6, 0), "goal", 0, "goal"),
        ]
        shops = (
            ShopIR(
                0, (1, 1, 1), "GoldShop", "gold", ("linear", 20, 2), 0,
                (
                    ShopOption("+4ATK", None, attack=4),
                    ShopOption("+4DEF", None, defense=4),
                    ShopOption("+400HP", None, hp=400),
                ),
            ),
            ShopIR(
                1, (1, 4, 1), "XpShop", "xp", ("fixed",), -1,
                (ShopOption("Lv+2", 30, hp=200, attack=5, defense=5),),
            ),
        )
        init = IRState(
            at=(1, 0, 0),
            hp=800,
            attack=24,
            defense=18,
            ward=0,
            xp=20,
            rank=0,
            keys=(0, 0, 0, 0),
            done=0,
            gold=160,
            shop_counts=(0,),
        )
        ir = StaticTowerIR("concave_parity", cells, {}, events, init, (1, 6, 0), (1, 6, 0), shops=shops, objective="reach_goal")
        an = TowerAnalysis(ir)
        h = _shop_exchange_priority(
            an, 1.8, 1.2, 0.33, horizon_decay=True, concave_beta=0.45, concave_ratio=1.6
        )
        # Rust beam search vs pure-Python beam search must match exactly
        sol_rs, _, _ = bucketed_beam_search(
            ir, an, 64, an.door_indices, h,
            enable_macros=True, lazy_hp=True, allow_hp_buys=True,
            macro_cap_frac=0.35, diversity_mode=2,
        )
        self.assertIsNotNone(sol_rs)
        recs_rs = ir.unpack_route(sol_rs)
        fin_rs, _, mhp_rs = ir.verify_records(recs_rs, require_economy=True)
        self.assertGreaterEqual(mhp_rs, 1)

        # Force Python fallback by stripping _rust_heur_spec on a wrapper
        def h_py(node, spares):
            return h(node, spares)

        sol_py, _, _ = bucketed_beam_search(
            ir, an, 64, an.door_indices, h_py,
            enable_macros=True, lazy_hp=True, allow_hp_buys=True,
            macro_cap_frac=0.35, diversity_mode=2,
        )
        self.assertIsNotNone(sol_py)
        self.assertEqual(sol_rs.state.hp, sol_py.state.hp)
        self.assertEqual(sol_rs.state.attack, sol_py.state.attack)
        self.assertEqual(sol_rs.state.defense, sol_py.state.defense)

    def test_dead_end_opt_npv_pruning_rust_python_parity(self):
        from mota.ir import EventIR, IRState, ShopIR, ShopOption, StaticTowerIR
        from mota.static_solver import (
            _SearchDiagnostics,
            TowerAnalysis,
            _shop_exchange_priority,
            bucketed_beam_search,
        )

        # Case 1: Pure optional multi-monster dead-end pocket (neg-NPV) + positive-NPV pocket
        # Layout:
        #   (1,0,0) start -- (1,1,0) shop -- (1,2,0) hub -- (1,3,0) goal_guard -- (1,4,0) goal
        #   Neg-NPV multi-monster pocket north of hub: (1,2,1) m_bad -> (1,2,2) m_inner -> (1,2,3) pot(+100)
        #   Pos-NPV pocket south of hub: (1,2,-1) m_good -> (1,2,-2) pot(+400)
        cells = {
            (1, 0, 0), (1, 0, 1), (1, 1, 0), (1, 2, 0), (1, 3, 0), (1, 4, 0),
            (1, 2, 1), (1, 2, 2), (1, 2, 3),
            (1, 2, -1), (1, 2, -2),
        }
        events = [
            EventIR(1, (1, 3, 0), "monster", (60, 20, 10, 0, 0, False, 1, 0, 0), "guard"),
            EventIR(2, (1, 4, 0), "goal", 0, "goal"),
            # m_bad: atk=25, def=10, hp=200 => at hero(20/10) takes 19*15=285? Wait: hero(25/10): 14 hits => 13*15=195?
            # Make hero(20/10) vs m_bad(hp=300, atk=60, def=10, gold=5, xp=0): 30 hits => 29*50 = 1450 loss!
            # Pocket has m_inner(gold=5) + pot(+100); shop gives +200 HP / 20G => 10 HP/G.
            # Max pocket eqHP = 100 + 10*10 = 200 << 1450 => strictly negative NPV!
            EventIR(3, (1, 2, 1), "monster", (300, 60, 10, 0, 0, False, 1, 0, 5), "m_bad"),
            EventIR(4, (1, 2, 2), "monster", (20, 15, 5, 0, 0, False, 1, 0, 5), "m_inner"),
            EventIR(5, (1, 2, 3), "hp", 100, "pot_bad"),
            # m_good: hp=40, atk=25, def=10, gold=10 => at hero(20/10): 4 hits => 3*15 = 45 loss << 400 + 100 = 500 eqHP!
            EventIR(6, (1, 2, -1), "monster", (40, 25, 10, 0, 0, False, 1, 0, 10), "m_good"),
            EventIR(7, (1, 2, -2), "hp", 400, "pot_good"),
        ]
        shops = (
            ShopIR(
                0, (1, 0, 1), "GoldShop", "gold", ("linear", 20, 5), 0,
                (
                    ShopOption("+2ATK", None, attack=2),
                    ShopOption("+200HP", None, hp=200),
                ),
            ),
        )
        init = IRState(
            at=(1, 0, 0), hp=2000, attack=20, defense=10, ward=0, xp=0, rank=0,
            keys=(0, 0, 0, 0), done=0, gold=0, shop_counts=(0,),
        )
        ir = StaticTowerIR("npv_dead_end_parity", cells, {}, events, init, (1, 4, 0), (1, 4, 0), shops=shops, objective="reach_goal")
        an = TowerAnalysis(ir)
        # m_bad (idx=2) and m_good (idx=5) must both be detected as pure dead-end optional pockets
        self.assertTrue(bool(an.dead_end_opt_mask & (1 << 2)))
        self.assertTrue(bool(an.dead_end_opt_mask & (1 << 5)))
        self.assertEqual(an.dead_end_pocket_hp[2], 100)
        self.assertEqual(an.dead_end_pocket_gold[2], 10)
        self.assertEqual(an.dead_end_pocket_hp[5], 400)
        self.assertEqual(an.dead_end_pocket_gold[5], 10)
        self.assertAlmostEqual(an.npv_hp_per_gold, 10.0, places=6)

        h = _shop_exchange_priority(an, 1.5, 1.0, 0.33)
        diag_rs = _SearchDiagnostics([], [])
        sol_rs, _, _ = bucketed_beam_search(
            ir, an, 32, an.door_indices, h,
            enable_macros=False, lazy_hp=True, allow_hp_buys=True,
            diagnostics=diag_rs,
        )
        self.assertIsNotNone(sol_rs)
        self.assertGreater(diag_rs.dead_end_pruned, 0)
        # Must NOT fight m_bad (idx=2), MUST take m_good (idx=5) + pot_good (idx=6)
        self.assertFalse(bool(sol_rs.state.done & (1 << 2)))
        self.assertTrue(bool(sol_rs.state.done & (1 << 5)))

        def h_py(node, spares):
            return h(node, spares)

        diag_py = _SearchDiagnostics([], [])
        sol_py, _, _ = bucketed_beam_search(
            ir, an, 32, an.door_indices, h_py,
            enable_macros=False, lazy_hp=True, allow_hp_buys=True,
            diagnostics=diag_py,
        )
        self.assertIsNotNone(sol_py)
        self.assertEqual(sol_rs.state.hp, sol_py.state.hp)
        self.assertEqual(sol_rs.state.done, sol_py.state.done)
        self.assertEqual(diag_rs.dead_end_pruned, diag_py.dead_end_pruned)

        # Case 2: Stat-only shop (no HP option) => npv_hp_per_gold == -1.0 (unbounded, never falsely prunes)
        shops_stat_only = (
            ShopIR(
                0, (1, 0, 1), "StatOnlyShop", "gold", ("fixed",), -1,
                (ShopOption("+5ATK", 10, attack=5),),
            ),
        )
        ir_stat = StaticTowerIR(
            "npv_stat_only", cells, {}, events,
            IRState((1, 0, 0), 2000, 20, 10, 0, 0, 0, (0, 0, 0, 0), 0, gold=0, shop_counts=()),
            (1, 4, 0), (1, 4, 0), shops=shops_stat_only, objective="reach_goal",
        )
        an_stat = TowerAnalysis(ir_stat)
        self.assertEqual(an_stat.npv_hp_per_gold, -1.0)

        # Case 3: Key-shop deadlock fallback: must fight negative-NPV dead-end monster in stuck_mode to buy yellow key!
        cells_k = {(1, 0, 0), (1, 1, 0), (1, 1, -1), (1, 2, 0), (1, 3, 0), (1, 1, 1)}
        events_k = [
            EventIR(1, (1, 2, 0), "door", 0, "YDoor"),
            EventIR(2, (1, 3, 0), "goal", 0, "Goal"),
            # Dead-end leaf monster: loss = 5*50 = 250 > 20G * 5 HP/G = 100 eqHP,
            # but hero has 0 keys & 0 gold and MUST fight it to buy the 20G yellow key!
            EventIR(3, (1, 1, 1), "monster", (60, 60, 10, 0, 0, False, 1, 0, 20), "m_key_fund"),
        ]
        shops_k = (
            ShopIR(
                0, (1, 1, -1), "KeyAndHpShop", "gold", ("fixed",), -1,
                (
                    ShopOption("+100HP", 20, hp=100),
                    ShopOption("YKey", 20, keys=((0, 1),)),
                ),
            ),
        )
        init_k = IRState((1, 0, 0), 500, 20, 10, 0, 0, 0, (0, 0, 0, 0), 0, gold=0, shop_counts=())
        ir_k = StaticTowerIR("npv_key_fallback", cells_k, {}, events_k, init_k, (1, 3, 0), (1, 3, 0), shops=shops_k, objective="reach_goal")
        an_k = TowerAnalysis(ir_k)
        self.assertTrue(bool(an_k.dead_end_opt_mask & (1 << 2)))
        self.assertAlmostEqual(an_k.npv_hp_per_gold, 5.0, places=6)
        hk = _shop_exchange_priority(an_k, 1.0, 1.0, 0.33)
        sol_k_rs, _, _ = bucketed_beam_search(ir_k, an_k, 32, an_k.door_indices, hk, lazy_hp=True, allow_hp_buys=True)
        self.assertIsNotNone(sol_k_rs)
        sol_k_py, _, _ = bucketed_beam_search(
            ir_k, an_k, 32, an_k.door_indices, lambda n, sp: hk(n, sp), lazy_hp=True, allow_hp_buys=True
        )
        self.assertIsNotNone(sol_k_py)
        self.assertEqual(sol_k_rs.state.hp, sol_k_py.state.hp)
        self.assertEqual(sol_k_rs.state.done, sol_k_py.state.done)

    def test_wave2_s1_bucket_mask_decoupling_rust_python_parity(self):
        """Wave 2: s1_bucket_mask decouples dead-end optional monsters from bucket progression while preserving work_mask."""
        from mota.static_solver import _SearchDiagnostics

        # Dead-end leaf monster m_opt (idx=1) is profitable (loss=20 <= 10G * 10 HP/G = 100),
        # so it is NOT pruned by NPV, yet it must be excluded from s1_bucket_mask while remaining in work_mask.
        cells = {
            (1, 0, 0), (1, 1, 0), (1, 2, 0), (1, 3, 0),
            (1, 0, -1),  # shop
            (1, 1, 1),   # dead-end optional monster
        }
        events = [
            EventIR(1, (1, 2, 0), "monster", (30, 15, 10, 0, 0, False, 1, 0, 0), "m_mand"),
            # m_opt: hp=30, atk=20, def=10, gold=10; hero atk=20,def=10 -> 2 hits -> loss = 2*(20-10) = 20
            EventIR(2, (1, 1, 1), "monster", (30, 20, 10, 0, 0, False, 1, 0, 10), "m_opt"),
            EventIR(3, (1, 3, 0), "goal", 0, "Goal"),
        ]
        shops = (
            ShopIR(
                0, (1, 0, -1), "Shop", "gold", ("linear", 20, 10), 0,
                (
                    ShopOption("+200HP", None, hp=200),
                    ShopOption("+2ATK", None, attack=2),
                ),
            ),
        )
        init = IRState((1, 0, 0), 500, 20, 10, 0, 0, 0, (0, 0, 0, 0), 0, gold=10, shop_counts=(0,))
        ir = StaticTowerIR(
            "w2_bucket_mask", cells, {}, events, init,
            (1, 3, 0), (1, 3, 0), shops=shops, objective="reach_goal",
        )
        an = TowerAnalysis(ir)
        self.assertTrue(bool(an.dead_end_opt_mask & (1 << 1)))
        self.assertTrue(bool(an.work_mask & (1 << 1)))
        self.assertFalse(bool(an.s1_bucket_mask & (1 << 1)))
        self.assertTrue(bool(an.s1_bucket_mask & (1 << 0)))

        h = _shop_exchange_priority(an, 1.5, 1.0, 0.33)
        diag_rs = _SearchDiagnostics([], [])
        sol_rs, _, exp_rs = bucketed_beam_search(
            ir, an, 32, an.door_indices, h,
            enable_macros=False, lazy_hp=True, allow_hp_buys=True,
            diagnostics=diag_rs,
        )
        diag_py = _SearchDiagnostics([], [])
        sol_py, _, exp_py = bucketed_beam_search(
            ir, an, 32, an.door_indices, lambda n, sp: h(n, sp),
            enable_macros=False, lazy_hp=True, allow_hp_buys=True,
            diagnostics=diag_py,
        )
        self.assertIsNotNone(sol_rs)
        self.assertIsNotNone(sol_py)
        self.assertStateBitExact(sol_py.state, sol_rs.state, "w2 s1_bucket_mask decoupling")
        self.assertEqual(exp_rs, exp_py)
        recs = ir.unpack_route(sol_rs)
        fin, _, lowest = ir.verify_records(recs, require_economy=True)
        self.assertGreaterEqual(lowest, 1)
        self.assertEqual(fin.hp, sol_rs.state.hp)

    def test_dead_end_opt_npv_armor_break_completeness_rust_python_parity(self):
        """Critic regression: NPV-exceeding dead-end currency monsters must demote (not hard-prune) for ATK/DEF armor-break."""
        from mota.static_solver import _SearchDiagnostics

        # Case A (Gold shop ATK threshold): OptSlime loss=60 > 10G * 5.0 HP/G = 50 eqHP,
        # but +10G is mandatory to buy +5 ATK at the Gold shop to break Boss DEF=14.
        cells_a = {(1, 0, 0), (1, 1, 0), (1, 0, 1), (1, 0, 2), (1, -1, 0)}
        events_a = [
            EventIR(1, (1, 1, 0), "monster", (40, 20, 0, 0, 0, False, 1, 0, 10), "OptSlime"),
            EventIR(2, (1, 0, 1), "monster", (100, 1, 14, 0, 0, True, 1, 0, 0), "Boss"),
            EventIR(3, (1, 0, 2), "goal", 1, "Exit"),
        ]
        shops_a = (
            ShopIR(
                1, (1, -1, 0), "MixedGoldShop", "gold", ("fixed", 20, 0), -1,
                (
                    ShopOption("+100 HP", 20, hp=100),
                    ShopOption("+5 ATK", 20, attack=5),
                ),
                remote=False,
            ),
        )
        init_a = IRState((1, 0, 0), 200, 10, 0, 0, 0, 0, (0, 0, 0, 0), 0, gold=10, shop_counts=(0,))
        ir_a = StaticTowerIR("ce_gold_atk_threshold", cells_a, {}, events_a, init_a, (1, 0, 2), (1, 0, 2), shops=shops_a, objective="reach_goal")
        an_a = TowerAnalysis(ir_a)
        self.assertTrue(bool(an_a.dead_end_opt_mask & (1 << 0)))
        self.assertAlmostEqual(an_a.npv_hp_per_gold, 5.0, places=6)

        h_a = _shop_exchange_priority(an_a, 1.5, 1.0, 0.33)
        diag_a_rs = _SearchDiagnostics([], [])
        sol_a_rs, _, exp_a_rs = bucketed_beam_search(
            ir_a, an_a, 64, an_a.door_indices, h_a,
            enable_macros=False, lazy_hp=True, allow_hp_buys=True,
            diagnostics=diag_a_rs,
        )
        diag_a_py = _SearchDiagnostics([], [])
        sol_a_py, _, exp_a_py = bucketed_beam_search(
            ir_a, an_a, 64, an_a.door_indices, lambda n, sp: h_a(n, sp),
            enable_macros=False, lazy_hp=True, allow_hp_buys=True,
            diagnostics=diag_a_py,
        )
        self.assertIsNotNone(sol_a_rs)
        self.assertIsNotNone(sol_a_py)
        self.assertEqual(sol_a_rs.state.hp, 41)
        self.assertStateBitExact(sol_a_py.state, sol_a_rs.state, "CE-A gold armor-break")
        self.assertEqual(exp_a_rs, exp_a_py)
        self.assertEqual(diag_a_rs.dead_end_pruned, diag_a_py.dead_end_pruned)
        self.assertGreater(diag_a_rs.dead_end_pruned, 0)
        fin_a, _, low_a = ir_a.verify_records(ir_a.unpack_route(sol_a_rs), require_economy=True)
        self.assertGreaterEqual(low_a, 1)
        self.assertEqual(fin_a.hp, 41)

        # Case B (XP shop ATK threshold): OptXpSlime loss=60 > 10XP * 5.0 HP/XP = 50 eqHP,
        # but +10XP is mandatory to buy +5 ATK at the XP shop to break Boss DEF=14.
        events_b = [
            EventIR(1, (1, 1, 0), "monster", (40, 20, 0, 10, 0, False, 1, 0, 0), "OptXpSlime"),
            EventIR(2, (1, 0, 1), "monster", (100, 1, 14, 0, 0, True, 1, 0, 0), "Boss"),
            EventIR(3, (1, 0, 2), "goal", 1, "Exit"),
        ]
        shops_b = (
            ShopIR(
                1, (1, -1, 0), "MixedXpShop", "xp", ("linear", 20, 10), -1,
                (
                    ShopOption("+100 HP", None, hp=100),
                    ShopOption("+5 ATK", None, attack=5),
                ),
                remote=False,
            ),
        )
        init_b = IRState((1, 0, 0), 200, 10, 0, 0, 10, 0, (0, 0, 0, 0), 0, gold=0, shop_counts=(0,))
        ir_b = StaticTowerIR("ce_xp_atk_threshold", cells_a, {}, events_b, init_b, (1, 0, 2), (1, 0, 2), shops=shops_b, objective="reach_goal")
        an_b = TowerAnalysis(ir_b)
        self.assertTrue(bool(an_b.dead_end_opt_mask & (1 << 0)))
        self.assertAlmostEqual(an_b.npv_hp_per_xp, 5.0, places=6)

        h_b = _shop_exchange_priority(an_b, 1.5, 1.0, 0.33)
        diag_b_rs = _SearchDiagnostics([], [])
        sol_b_rs, _, exp_b_rs = bucketed_beam_search(
            ir_b, an_b, 64, an_b.door_indices, h_b,
            enable_macros=False, lazy_hp=True, allow_hp_buys=True,
            diagnostics=diag_b_rs,
        )
        diag_b_py = _SearchDiagnostics([], [])
        sol_b_py, _, exp_b_py = bucketed_beam_search(
            ir_b, an_b, 64, an_b.door_indices, lambda n, sp: h_b(n, sp),
            enable_macros=False, lazy_hp=True, allow_hp_buys=True,
            diagnostics=diag_b_py,
        )
        self.assertIsNotNone(sol_b_rs)
        self.assertIsNotNone(sol_b_py)
        self.assertEqual(sol_b_rs.state.hp, 41)
        self.assertStateBitExact(sol_b_py.state, sol_b_rs.state, "CE-B xp armor-break")
        self.assertEqual(exp_b_rs, exp_b_py)
        self.assertEqual(diag_b_rs.dead_end_pruned, diag_b_py.dead_end_pruned)
        self.assertGreater(diag_b_rs.dead_end_pruned, 0)
        fin_b, _, low_b = ir_b.verify_records(ir_b.unpack_route(sol_b_rs), require_economy=True)
        self.assertGreaterEqual(low_b, 1)
        self.assertEqual(fin_b.hp, 41)

        # Case C (Dead-end monster with 0 gold drop guarding a +10G coin behind it):
        cells_c = {(1, 0, 0), (1, 1, 0), (1, 2, 0), (1, 0, 1), (1, 0, 2), (1, -1, 0)}
        events_c = [
            EventIR(1, (1, 1, 0), "monster", (40, 20, 0, 0, 0, False, 1, 0, 0), "GuardSlime"),
            EventIR(2, (1, 2, 0), "gold", 10, "Coin10"),
            EventIR(3, (1, 0, 1), "monster", (100, 1, 14, 0, 0, True, 1, 0, 0), "Boss"),
            EventIR(4, (1, 0, 2), "goal", 1, "Exit"),
        ]
        ir_c = StaticTowerIR("ce_pocket_coin_atk_threshold", cells_c, {}, events_c, init_a, (1, 0, 2), (1, 0, 2), shops=shops_a, objective="reach_goal")
        an_c = TowerAnalysis(ir_c)
        self.assertTrue(bool(an_c.dead_end_opt_mask & (1 << 0)))
        self.assertEqual(an_c.dead_end_pocket_gold[0], 10)
        h_c = _shop_exchange_priority(an_c, 1.5, 1.0, 0.33)
        sol_c_rs, _, exp_c_rs = bucketed_beam_search(ir_c, an_c, 64, an_c.door_indices, h_c, enable_macros=False, lazy_hp=True, allow_hp_buys=True)
        sol_c_py, _, exp_c_py = bucketed_beam_search(ir_c, an_c, 64, an_c.door_indices, lambda n, sp: h_c(n, sp), enable_macros=False, lazy_hp=True, allow_hp_buys=True)
        self.assertIsNotNone(sol_c_rs)
        self.assertIsNotNone(sol_c_py)
        self.assertEqual(sol_c_rs.state.hp, 41)
        self.assertStateBitExact(sol_c_py.state, sol_c_rs.state, "CE-C pocket coin armor-break")
        self.assertEqual(exp_c_rs, exp_c_py)

    def test_wave2_defer_hp_buys_and_soft_pocket_parity(self):
        """Wave 2: Rust/Python 1:1 parity for defer_hp_buys (stat-first rescue + boss cashout)
        and soft leaf-pocket deferral (preserving armor-break completeness)."""
        # Case 1: defer_hp_buys=True, allow_hp_buys=False pushes ATK then cashes out HP at boss.
        cells_1 = {(1, 0, 0), (1, -1, 0), (1, 0, 1), (1, 0, 2), (1, 0, 3)}
        events_1 = [
            EventIR(1, (1, 0, 1), "monster", (20, 5, 0, 0, 0, False, 1, 0, 20), "Scout"),
            EventIR(2, (1, 0, 2), "monster", (100, 40, 10, 0, 0, True, 1, 0, 0), "Boss"),
            EventIR(3, (1, 0, 3), "goal", 1, "Exit"),
        ]
        shops_1 = (
            ShopIR(
                1, (1, -1, 0), "GoldShop", "gold", ("linear", 20, 0), 0,
                (
                    ShopOption("+200 HP", None, hp=200),
                    ShopOption("+5 ATK", None, attack=5),
                ),
                remote=False,
            ),
        )
        init_1 = IRState((1, 0, 0), 100, 20, 0, 0, 0, 0, (0, 0, 0, 0), 0, gold=20, shop_counts=(0,))
        ir_1 = StaticTowerIR("w2_defer_boss_cashout", cells_1, {}, events_1, init_1, (1, 0, 3), (1, 0, 3), shops=shops_1, objective="reach_goal")
        an_1 = TowerAnalysis(ir_1)
        self.assertAlmostEqual(an_1.npv_hp_per_stat, 40.0, places=6)
        h_1 = _shop_exchange_priority(an_1, 2.0, 1.0, 0.33)
        sol_1_rs, _, exp_1_rs = bucketed_beam_search(
            ir_1, an_1, 64, an_1.door_indices, h_1,
            enable_macros=False, lazy_hp=True, allow_hp_buys=False, defer_hp_buys=True,
        )
        sol_1_py, _, exp_1_py = bucketed_beam_search(
            ir_1, an_1, 64, an_1.door_indices, lambda n, sp: h_1(n, sp),
            enable_macros=False, lazy_hp=True, allow_hp_buys=False, defer_hp_buys=True,
        )
        self.assertIsNotNone(sol_1_rs)
        self.assertIsNotNone(sol_1_py)
        self.assertStateBitExact(sol_1_py.state, sol_1_rs.state, "W2 defer_hp_buys boss cashout")
        self.assertEqual(exp_1_rs, exp_1_py)
        fin_1, _, low_1 = ir_1.verify_records(ir_1.unpack_route(sol_1_rs), require_economy=True)
        self.assertGreaterEqual(low_1, 1)
        self.assertEqual(fin_1.hp, sol_1_rs.state.hp)

        # Case 2: defer_hp_buys=True, allow_hp_buys=True prefers Stat Rescue over pure HP Rescue.
        cells_2 = {(1, 0, 0), (1, -1, 0), (1, 0, 1), (1, 0, 2)}
        events_2 = [
            EventIR(1, (1, 0, 1), "monster", (100, 100, 10, 0, 0, False, 1, 0, 0), "GateGuard"),
            EventIR(2, (1, 0, 2), "goal", 1, "Exit"),
        ]
        shops_2 = (
            ShopIR(
                1, (1, -1, 0), "RescueShop", "gold", ("linear", 20, 0), 0,
                (
                    ShopOption("+500 HP", None, hp=500),
                    ShopOption("+40 ATK", None, attack=40),
                ),
                remote=False,
            ),
        )
        init_2 = IRState((1, 0, 0), 150, 20, 0, 0, 0, 0, (0, 0, 0, 0), 0, gold=20, shop_counts=(0,))
        ir_2 = StaticTowerIR("w2_defer_stat_rescue", cells_2, {}, events_2, init_2, (1, 0, 2), (1, 0, 2), shops=shops_2, objective="reach_goal")
        an_2 = TowerAnalysis(ir_2)
        h_2 = _shop_exchange_priority(an_2, 2.0, 1.0, 0.33)
        sol_2_rs, _, exp_2_rs = bucketed_beam_search(
            ir_2, an_2, 64, an_2.door_indices, h_2,
            enable_macros=False, lazy_hp=True, allow_hp_buys=True, defer_hp_buys=True,
        )
        sol_2_py, _, exp_2_py = bucketed_beam_search(
            ir_2, an_2, 64, an_2.door_indices, lambda n, sp: h_2(n, sp),
            enable_macros=False, lazy_hp=True, allow_hp_buys=True, defer_hp_buys=True,
        )
        self.assertIsNotNone(sol_2_rs)
        self.assertIsNotNone(sol_2_py)
        self.assertStateBitExact(sol_2_py.state, sol_2_rs.state, "W2 stat-first rescue")
        self.assertEqual(exp_2_rs, exp_2_py)
        fin_2, _, low_2 = ir_2.verify_records(ir_2.unpack_route(sol_2_rs), require_economy=True)
        self.assertGreaterEqual(low_2, 1)
        self.assertEqual(fin_2.hp, sol_2_rs.state.hp)

        # Case 3: Wave 2(b) soft leaf-pocket deferral preserves armor-break completeness.
        # SideGuard deals loss=900 > 3 * (5 ATK * 40 HP/stat = 200) to guard a +5 ATK gem,
        # yet Boss DEF=24 requires that +5 ATK gem to break armor (hero starts at ATK=20, 0 gold).
        cells_3 = {(1, 0, 0), (1, -1, 0), (1, 1, 0), (1, 2, 0), (1, 0, 1), (1, 0, 2)}
        events_3 = [
            EventIR(1, (1, 1, 0), "monster", (200, 100, 0, 0, 0, False, 1, 0, 0), "SideGuard"),
            EventIR(2, (1, 2, 0), "stat", (2, 5), "AtkGem5"),
            EventIR(3, (1, 0, 1), "monster", (20, 1, 24, 0, 0, True, 1, 0, 0), "HighDefBoss"),
            EventIR(4, (1, 0, 2), "goal", 1, "Exit"),
        ]
        init_3 = IRState((1, 0, 0), 1000, 20, 0, 0, 0, 0, (0, 0, 0, 0), 0, gold=0, shop_counts=(0,))
        ir_3 = StaticTowerIR("w2_soft_pocket_armor_break", cells_3, {}, events_3, init_3, (1, 0, 2), (1, 0, 2), shops=shops_1, objective="reach_goal")
        an_3 = TowerAnalysis(ir_3)
        h_3 = _shop_exchange_priority(an_3, 2.0, 1.0, 0.33)
        sol_3_rs, _, exp_3_rs = bucketed_beam_search(
            ir_3, an_3, 64, an_3.door_indices, h_3,
            enable_macros=False, lazy_hp=True, allow_hp_buys=True, defer_hp_buys=True,
        )
        sol_3_py, _, exp_3_py = bucketed_beam_search(
            ir_3, an_3, 64, an_3.door_indices, lambda n, sp: h_3(n, sp),
            enable_macros=False, lazy_hp=True, allow_hp_buys=True, defer_hp_buys=True,
        )
        self.assertIsNotNone(sol_3_rs)
        self.assertIsNotNone(sol_3_py)
        self.assertStateBitExact(sol_3_py.state, sol_3_rs.state, "W2 soft pocket armor-break")
        self.assertEqual(exp_3_rs, exp_3_py)
        fin_3, _, low_3 = ir_3.verify_records(ir_3.unpack_route(sol_3_rs), require_economy=True)
        self.assertGreaterEqual(low_3, 1)
        self.assertEqual(fin_3.hp, sol_3_rs.state.hp)

    def test_wave1_boss_pocket_gold_floor_and_ward_parity(self):
        """Wave 1 differential parity: boss_blocked hp_pocket release, buyable-key gold floor,
        and ward-shop priority must match bit-exact between Rust and Python."""
        if not HAS_RUST_CORE:
            self.skipTest("Rust core not compiled")

        # Case 1: boss_blocked releases hp_pocket door
        cells_1 = {(1, 0, 0), (1, 1, 0), (1, 0, 1), (1, 0, 2), (1, -1, 0), (1, -2, 0)}
        events_1 = [
            EventIR(1, (1, -1, 0), "door", 0, "YellowDoor"),
            EventIR(2, (1, -2, 0), "hp", 250, "BigPotion"),
            EventIR(3, (1, 1, 0), "key", 0, "YellowKey"),
            EventIR(4, (1, 0, 2), "monster", (60, 150, 0, 0, 0, False, 1), "Boss"),
        ]
        init_1 = IRState((1, 0, 0), 100, 20, 0, 0, 0, 0, (0, 0, 0, 0), 0)
        ir_1 = StaticTowerIR(
            "w1_diff_boss_pocket", cells_1, {}, events_1, init_1, (1, 0, 2), (1, 0, 2), objective="reach_goal"
        )
        an_1 = TowerAnalysis(ir_1)
        h_1 = DynamicHeuristic(an_1, 1.0, 1.0, 0.5)
        sol_1_rs, _, exp_1_rs = bucketed_beam_search(ir_1, an_1, 64, an_1.door_indices, h_1, lazy_hp=True)
        sol_1_py, _, exp_1_py = bucketed_beam_search(
            ir_1, an_1, 64, an_1.door_indices, lambda n, sp: h_1(n, sp), lazy_hp=True
        )
        self.assertIsNotNone(sol_1_rs)
        self.assertIsNotNone(sol_1_py)
        self.assertStateBitExact(sol_1_py.state, sol_1_rs.state, "W1 boss_blocked hp_pocket")
        self.assertEqual(exp_1_rs, exp_1_py)

        # Case 2: buyable-key gold floor + ward-shop valuation parity
        cells_2 = {(1, 0, 0), (1, -1, 0), (1, 1, 0), (1, 0, 1), (1, 0, 2), (1, 0, 3)}
        events_2 = [
            EventIR(1, (1, 0, 1), "door", 0, "MandatoryYellowDoor"),
            EventIR(2, (1, 0, 2), "monster", (80, 35, 5, 0, 0, False, 1), "Guard"),
            EventIR(3, (1, 0, 3), "goal", 1, "Exit"),
        ]
        shops_2 = (
            ShopIR(
                1,
                (1, -1, 0),
                "WardStatShop",
                "gold",
                ("linear", 30, 0),
                0,
                (
                    ShopOption("+1000 HP", None, hp=1000),
                    ShopOption("+2 ATK", None, attack=2),
                    ShopOption("+4 DEF", None, defense=4),
                    ShopOption("+24 WARD", None, ward=24),
                ),
                remote=True,
            ),
            ShopIR(
                2,
                (1, 1, 0),
                "KeyShop",
                "gold",
                ("linear", 0, 0),
                1,
                (ShopOption("YellowKey", 30, keys=((0, 1),)),),
                remote=True,
            ),
        )
        init_2 = IRState(
            (1, 0, 0), 200, 15, 10, 0, 0, 0, (0, 0, 0, 0), 0, gold=60, shop_counts=(0, 0)
        )
        ir_2 = StaticTowerIR(
            "w1_diff_gold_floor_ward",
            cells_2,
            {},
            events_2,
            init_2,
            (1, 0, 3),
            (1, 0, 3),
            shops=shops_2,
            use_ward=True,
            objective="reach_goal",
        )
        an_2 = TowerAnalysis(ir_2)
        h_2 = _shop_exchange_priority(an_2, 1.8, 2.0, 0.5)
        sol_2_rs, _, exp_2_rs = bucketed_beam_search(
            ir_2, an_2, 32, an_2.door_indices, h_2, enable_macros=False, lazy_hp=True
        )
        sol_2_py, _, exp_2_py = bucketed_beam_search(
            ir_2, an_2, 32, an_2.door_indices, lambda n, sp: h_2(n, sp), enable_macros=False, lazy_hp=True
        )
        self.assertIsNotNone(sol_2_rs)
        self.assertIsNotNone(sol_2_py)
        self.assertStateBitExact(sol_2_py.state, sol_2_rs.state, "W1 gold_floor + ward_shop")
        self.assertEqual(exp_2_rs, exp_2_py)
        fin_2, _, low_2 = ir_2.verify_records(ir_2.unpack_route(sol_2_rs), require_economy=True)
        self.assertGreaterEqual(low_2, 1)
        self.assertEqual(fin_2.hp, sol_2_rs.state.hp)

        # Case 3 (Critic Fix Blocker 3.1): multi-color key bundle shop must not double-count gold
        cells_3 = {(1, 0, 0), (1, 1, 0), (1, 0, 1), (1, 0, 2), (1, 0, 3)}
        events_3 = [
            EventIR(1, (1, 0, 1), "door", 0, "MandY"),
            EventIR(2, (1, 0, 2), "door", 1, "MandB"),
            EventIR(3, (1, 0, 3), "goal", 1, "Exit"),
        ]
        shops_3 = (
            ShopIR(
                1,
                (1, 1, 0),
                "BundleKeyShop",
                "gold",
                ("linear", 0, 0),
                0,
                (ShopOption("KeyBundle", 30, keys=((0, 1), (1, 1))),),
                remote=True,
            ),
        )
        init_3 = IRState(
            (1, 0, 0), 100, 10, 10, 0, 0, 0, (0, 0, 0, 0), 0, gold=30, shop_counts=(0,)
        )
        ir_3 = StaticTowerIR(
            "w1_diff_key_bundle",
            cells_3,
            {},
            events_3,
            init_3,
            (1, 0, 3),
            (1, 0, 3),
            shops=shops_3,
            objective="reach_goal",
        )
        an_3 = TowerAnalysis(ir_3)
        h_3 = _shop_exchange_priority(an_3, 1.8, 2.0, 0.5)
        sol_3_rs, _, exp_3_rs = bucketed_beam_search(
            ir_3, an_3, 32, an_3.door_indices, h_3, enable_macros=False, lazy_hp=True
        )
        sol_3_py, _, exp_3_py = bucketed_beam_search(
            ir_3, an_3, 32, an_3.door_indices, lambda n, sp: h_3(n, sp), enable_macros=False, lazy_hp=True
        )
        self.assertIsNotNone(sol_3_rs)
        self.assertIsNotNone(sol_3_py)
        self.assertStateBitExact(sol_3_py.state, sol_3_rs.state, "W1 multi-color key bundle")
        self.assertEqual(exp_3_rs, exp_3_py)
        self.assertEqual(sol_3_rs.state.hp, 100)

        # Case 4 (Critic Fix Blocker 3.2): negative-price gold shop must disable buyable_gold_key_colors in Rust & Python
        cells_4 = {(1, 0, 0), (1, -1, 0), (1, 1, 0), (1, 0, 1), (1, 0, 2)}
        events_4 = [
            EventIR(1, (1, 0, 1), "door", 0, "MandY"),
            EventIR(2, (1, 0, 2), "goal", 1, "Exit"),
        ]
        shops_4 = (
            ShopIR(
                1,
                (1, -1, 0),
                "BloodBank",
                "gold",
                ("linear", 0, 0),
                0,
                (ShopOption("SellHP", -30, hp=-40),),
                remote=True,
            ),
            ShopIR(
                2,
                (1, 1, 0),
                "KeyShop",
                "gold",
                ("linear", 0, 0),
                1,
                (ShopOption("YKey", 30, keys=((0, 1),)),),
                remote=True,
            ),
        )
        init_4 = IRState(
            (1, 0, 0), 100, 10, 10, 0, 0, 0, (0, 0, 0, 0), 0, gold=0, shop_counts=(0, 0)
        )
        ir_4 = StaticTowerIR(
            "w1_diff_neg_gold_shop",
            cells_4,
            {},
            events_4,
            init_4,
            (1, 0, 2),
            (1, 0, 2),
            shops=shops_4,
            objective="reach_goal",
        )
        an_4 = TowerAnalysis(ir_4)
        self.assertEqual(an_4.buyable_gold_key_colors, ())
        self.assertTrue(an_4.gold_feasible_for_keys(init_4))
        h_4 = _shop_exchange_priority(an_4, 1.8, 2.0, 0.5)
        sol_4_rs, near_4_rs, exp_4_rs = bucketed_beam_search(
            ir_4, an_4, 32, an_4.door_indices, h_4, enable_macros=False, lazy_hp=True
        )
        sol_4_py, near_4_py, exp_4_py = bucketed_beam_search(
            ir_4, an_4, 32, an_4.door_indices, lambda n, sp: h_4(n, sp), enable_macros=False, lazy_hp=True
        )
        self.assertEqual(sol_4_rs is None, sol_4_py is None)
        self.assertEqual(exp_4_rs, exp_4_py)
        if near_4_rs is not None and near_4_py is not None:
            self.assertStateBitExact(near_4_py.state, near_4_rs.state, "W1 neg-gold shop near")

    def test_wave2_nonshop_pareto_ad_and_marginal_brake_rust_python_parity(self):
        """Wave 2 differential parity: Rust vs Python 1:1 exactness for
        shop_exchange_marginal (kind_id=7) and non-shop diversity_mode=2
        (5-bin ATK/DEF tilt + 2D Pareto-frontier seed preservation)."""
        # Part A: shop_exchange_marginal heuristic + beam search parity
        cells_a = {(1, x, 0) for x in range(6)} | {(1, 0, 1), (1, 0, -1)}
        events_a = [
            EventIR(1, (1, 1, 0), "gold", 60, "GoldPile"),
            EventIR(2, (1, 2, 0), "scale", (2, 1, 1, 1, 1, 1, 1, 1), "HolyWater2x"),
            EventIR(3, (1, 3, 0), "monster", (20, 12, 5, 0, 0, False, 1), "WeakSlime"),
            EventIR(4, (1, 4, 0), "monster", (80, 20, 22, 0, 0, False, 1), "ArmorGuard"),
            EventIR(5, (1, 5, 0), "goal", 1, "Exit"),
        ]
        shops_a = (
            ShopIR(
                1,
                (1, 0, 1),
                "StatShop",
                "gold",
                ("linear", 30, 0),
                0,
                (
                    ShopOption("+1000 HP", None, hp=1000),
                    ShopOption("+2 ATK", None, attack=2),
                    ShopOption("+4 DEF", None, defense=4),
                ),
                remote=True,
            ),
            ShopIR(
                2,
                (1, 0, -1),
                "KeyShop",
                "gold",
                ("linear", 0, 0),
                1,
                (ShopOption("YKey", 30, keys=((0, 1),)),),
                remote=True,
            ),
        )
        init_a = IRState((1, 0, 0), 200, 18, 15, 0, 0, 0, (0, 0, 0, 0), 0, gold=60, shop_counts=(0, 0))
        ir_a = StaticTowerIR(
            "w2_diff_marginal_brake",
            cells_a,
            {},
            events_a,
            init_a,
            (1, 5, 0),
            (1, 5, 0),
            shops=shops_a,
            objective="reach_goal",
        )
        an_a = TowerAnalysis(ir_a)
        br_a = RustTowerBridge.from_analysis(ir_a, an_a)
        h_mb = _shop_exchange_priority(
            an_a, 1.6, 1.4, 0.33, horizon_decay=True, marginal_brake=True
        )
        test_states = [
            init_a,
            IRState((1, 0, 0), 200, 24, 15, 0, 0, 0, (0, 0, 0, 0), 1 << 1, gold=30, shop_counts=(1, 0)),
            IRState((1, 0, 0), 500, 24, 22, 0, 0, 0, (0, 0, 0, 0), (1 << 1) | (1 << 2), gold=30, shop_counts=(1, 0)),
            IRState((1, 0, 0), 1200, 26, 22, 0, 0, 0, (0, 0, 0, 0), (1 << 2) | (1 << 3), gold=30, shop_counts=(2, 0)),
        ]
        for idx_s, st in enumerate(test_states):
            py_v = h_mb(Node(st), None)
            rs_v = br_a.eval_heuristic(st, None, h_mb._rust_heur_spec)
            self.assertAlmostEqual(
                rs_v, py_v, delta=1e-6 * max(1.0, abs(py_v)),
                msg=f"shop_exchange_marginal diff at state #{idx_s}: py={py_v} rs={rs_v}",
            )
        sol_a_rs, _, exp_a_rs = bucketed_beam_search(
            ir_a, an_a, 48, an_a.door_indices, h_mb, allow_hp_buys=True, diversity_mode=2
        )
        sol_a_py, _, exp_a_py = bucketed_beam_search(
            ir_a, an_a, 48, an_a.door_indices, lambda n, sp: h_mb(n, sp), allow_hp_buys=True, diversity_mode=2
        )
        self.assertIsNotNone(sol_a_rs)
        self.assertIsNotNone(sol_a_py)
        self.assertStateBitExact(sol_a_py.state, sol_a_rs.state, "W2 shop_exchange_marginal search")
        self.assertEqual(exp_a_rs, exp_a_py)

        # Part B: non-shop diversity_mode=2 (5-bin tilt + 2D Pareto-frontier) Rust vs Python parity
        cells_b = {
            (1, 0, 0), (1, 1, 0),
            (1, -1, 0), (1, -2, 0),
            (1, 0, -1), (1, 0, -2),
            (1, 0, 1), (1, 0, 2),
            (1, 2, 0), (1, 3, 0),
        }
        events_b = [
            EventIR(1, (1, 1, 0), "key", 0, "YKey"),
            EventIR(2, (1, -1, 0), "door", 0, "DoorA"),
            EventIR(3, (1, -2, 0), "stat", (2, 12), "AtkGem"),
            EventIR(4, (1, 0, -1), "door", 0, "DoorB"),
            EventIR(5, (1, 0, -2), "stat", (3, 12), "DefGem"),
            EventIR(6, (1, 0, 1), "door", 0, "DoorC"),
            EventIR(7, (1, 0, 2), "hp", 400, "BigPot"),
            EventIR(8, (1, 2, 0), "monster", (40, 15, 20, 0, 0, False, 1), "FinalGuard"),
            EventIR(9, (1, 3, 0), "goal", 1, "Exit"),
        ]
        init_b = IRState((1, 0, 0), 100, 12, 10, 0, 0, 0, (0, 0, 0, 0), 0)
        ir_b = StaticTowerIR(
            "w2_diff_nonshop_pareto",
            cells_b,
            {},
            events_b,
            init_b,
            (1, 3, 0),
            (1, 3, 0),
            objective="reach_goal",
        )
        an_b = TowerAnalysis(ir_b)
        h_b = _smooth_stat_priority(an_b, 1.0, 1.0, key_weight=0.0)
        sol_b_rs, _, exp_b_rs = bucketed_beam_search(
            ir_b, an_b, 16, an_b.door_indices, h_b, lazy_hp=False, diversity_mode=2
        )
        sol_b_py, _, exp_b_py = bucketed_beam_search(
            ir_b, an_b, 16, an_b.door_indices, lambda n, sp: h_b(n, sp), lazy_hp=False, diversity_mode=2
        )
        self.assertIsNotNone(sol_b_rs)
        self.assertIsNotNone(sol_b_py)
        self.assertStateBitExact(sol_b_py.state, sol_b_rs.state, "W2 non-shop Pareto d2 search")
        self.assertEqual(exp_b_rs, exp_b_py)


if __name__ == "__main__":
    unittest.main()

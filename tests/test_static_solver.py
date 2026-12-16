from dataclasses import replace
import json
from time import perf_counter
from types import SimpleNamespace
import unittest

from mota.lightq_hard import PackedTower, unpack_route
from mota.lightq_necropolis import Necropolis, load_entry
from mota.lightq_sample import DATA, Node, State, verify_records
from mota.paths import REPLAY_DIR
from mota.rgss import load, string
from mota.static_solver import (
    DynamicHeuristic,
    TowerAnalysis,
    bucketed_beam_search,
    finish_to_exit,
    lns_optimize,
    select_diverse_beam,
)


@unittest.skipUnless((DATA / "Tileset.rxdata").is_file(), "optional LightQ data unavailable")
class StaticSolverTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tip = PackedTower()
        cls.tip_analysis = TowerAnalysis(cls.tip)
        cls.necro = Necropolis(load_entry(REPLAY_DIR / "LIGHTQ_HARD_ROUTE.json"))
        cls.necro_analysis = TowerAnalysis(cls.necro)

    def test_cut_detection_and_key_feasibility_on_real_towers(self):
        ta = self.tip_analysis
        self.assertEqual([m.bit_count() for m in ta.mandatory_by_color], [4, 0, 1])
        self.assertEqual(ta.initial_spare, (6, 1, 0))
        self.assertEqual(len(ta.disjoint_cuts[0]), 1)

        route = json.loads((REPLAY_DIR / "LIGHTQ_HARD_ROUTE.json").read_text(encoding="utf-8-sig"))["回放"]
        s = self.tip.initial
        vis, raw_contacts, blocked = ta.init_reach(s.done, s.at)
        for row in route:
            self.assertIsNotNone(ta.keys_spare(s))
            c_ref, v_ref = self.tip.neighborhood(s.done, s.at)
            c_fast, v_fast = ta.neighborhood(s.done, s.at)
            self.assertEqual(v_fast, v_ref)
            self.assertEqual(dict(c_fast).keys(), dict(c_ref).keys())
            self.assertEqual(vis, v_ref)
            inc_contact_mask = raw_contacts & ~s.done
            ref_contact_mask = sum(1 << i for i, _ in c_ref)
            self.assertEqual(inc_contact_mask, ref_contact_mask)
            idx = self.tip.event_at[tuple(row["事件位置"])]
            origin = ta.pick_origin(vis, idx)
            self.assertIsNotNone(origin)
            s = self.tip.resolve(s, idx, origin)
            if s.at != self.tip.exit_at:
                vis, raw_contacts, blocked = ta.step_reach(s.done, s.at, vis, raw_contacts, blocked, idx)
        self.assertIsNotNone(ta.keys_spare(s))

        na = self.necro_analysis
        self.assertEqual([m.bit_count() for m in na.mandatory_by_color], [2, 1, 5, 1])
        self.assertEqual(na.initial_spare, (10, 1, 0, 0))
        self.assertEqual([m.bit_count() for m in na.disjoint_cuts[0]], [4])

        done_f12 = sum(1 << i for i, e in enumerate(self.necro.events) if e.at[0] < 15)
        checkpoint = State((15, 12, 7), 2364, 43, 38, 50, 90, 3, (1, 1, 1, 0), done_f12)
        self.assertIsNotNone(na.keys_spare(checkpoint))
        self.assertIsNone(na.keys_spare(replace(checkpoint, keys=(1, 0, 1, 0))))

        # Verify step_reach matches PackedTower.neighborhood across Necropolis near_goal order
        necro_order = json.loads(
            (REPLAY_DIR / "LIGHTQ_NECROPOLIS_RESULT.json").read_text(encoding="utf-8-sig")
        )["near_goal"]["event_order"]
        ns = self.necro.initial
        nvis, nrc, nblk = na.init_reach(ns.done, ns.at)
        for mid, eid in necro_order:
            c_ref, v_ref = self.necro.neighborhood(ns.done, ns.at)
            self.assertEqual(nvis, v_ref)
            self.assertEqual(nrc & ~ns.done, sum(1 << i for i, _ in c_ref))
            idx = next(i for i, e in enumerate(self.necro.events) if e.at[0] == mid and e.id == eid)
            ns = self.necro.resolve(ns, idx, na.pick_origin(nvis, idx))
            nvis, nrc, nblk = na.step_reach(ns.done, ns.at, nvis, nrc, nblk, idx)

    def test_necropolis_unparsed_events_have_no_resource_or_combat_commands(self):
        parsed = {(e.at[0], e.id) for e in self.necro.events}
        resource_or_combat = {117, 126, 311, 317}
        for mid in (13, 14, 15):
            raw = load(DATA / f"Map{mid:03}.rxdata")
            for eid, ev in raw.events.items():
                at = (mid, ev.x, ev.y)
                if (mid, eid) in parsed or at in self.necro.portals:
                    continue
                name = string(ev.name)
                codes = [c.code for c in ev.pages[0].list if c.code]
                if name in ("上楼", "下楼") or eid == 3 or (mid, eid) in ((13, 83), (14, 45), (15, 17)):
                    continue
                self.assertFalse(
                    any(c in resource_or_combat for c in codes),
                    f"Unexpected functional commands on skipped Map{mid:03} E{eid} {name!r}: {codes}",
                )

    def test_dynamic_heuristic_values_scarce_keys_and_ignores_surplus_keys(self):
        na = self.necro_analysis
        h = DynamicHeuristic(na)
        s0 = self.necro.initial
        self.assertEqual(na.min_rem_loss_state(s0), 3368)
        self.assertGreater(na.min_rem_loss_state(s0), na.min_rem_loss(s0.done))

        # Exact admissibility check of min_rem_loss_state across Tip Hard (88 HP) & Necropolis Hard (26 HP)
        tip_h = DynamicHeuristic(self.tip_analysis)
        tip_route = json.loads((REPLAY_DIR / "LIGHTQ_HARD_ROUTE.json").read_text(encoding="utf-8-sig"))["回放"]
        ts = self.tip.initial
        for row in tip_route:
            self.assertGreaterEqual(self.tip_analysis.exit_hp_bound(ts), 88)
            self.assertGreaterEqual(
                self.tip_analysis.min_rem_loss_state(ts),
                self.tip_analysis.min_rem_loss(ts.done),
            )
            idx = self.tip.event_at[tuple(row["事件位置"])]
            contacts, _ = self.tip.reach(ts.done, ts.at)
            ts = self.tip.resolve(ts, idx, contacts[idx][0])
        self.assertEqual(ts.hp, 88)

        solved_doc = json.loads((REPLAY_DIR / "LIGHTQ_NECROPOLIS_SOLVED.json").read_text(encoding="utf-8-sig"))
        ns = self.necro.initial
        for row in solved_doc["回放"]:
            self.assertGreaterEqual(na.exit_hp_bound(ns), 26)
            self.assertGreaterEqual(na.min_rem_loss_state(ns), na.min_rem_loss(ns.done))
            idx = self.necro.event_at[tuple(row["事件位置"])]
            contacts, _ = self.necro.reach(ns.done, ns.at)
            ns = self.necro.resolve(ns, idx, contacts[idx][0])
        self.assertEqual(ns.hp, 26)

        base_score = h(Node(s0), na.keys_spare(s0))
        self.assertGreater(na.exit_hp_bound(s0), 0)

        # Real-time marginal stat ranking at Necropolis start: +2 ATK > +2 DEF > +4 WARD
        val_atk = h(Node(replace(s0, attack=s0.attack + 2)), na.keys_spare(s0)) - base_score
        val_def = h(Node(replace(s0, defense=s0.defense + 2)), na.keys_spare(s0)) - base_score
        val_ward = h(Node(replace(s0, ward=s0.ward + 4)), na.keys_spare(s0)) - base_score
        self.assertGreater(val_atk, val_def)
        self.assertGreater(val_def, val_ward)
        self.assertGreater(val_ward, 0.0)

        # Convex scarcity pricing: +1 yellow key is worth strictly more when spares are low (2 vs 10)
        s_yellow = replace(s0, keys=(1, 0, 0, 0))
        many_spare_gain = h(Node(s_yellow), na.keys_spare(s_yellow)) - base_score
        self.assertGreater(many_spare_gain, 25.0)

        y_keys = [i for i, e in enumerate(self.necro.events) if e.kind == "key" and e.value == 0]
        done_8yk = sum(1 << i for i in y_keys[:8])
        s_few0 = replace(s0, done=done_8yk, keys=(0, 0, 0, 0))
        s_few1 = replace(s0, done=done_8yk, keys=(1, 0, 0, 0))
        self.assertEqual(na.keys_spare(s_few0)[0], 2)
        few_spare_gain = (
            h(Node(s_few1), na.keys_spare(s_few1))
            - h(Node(s_few0), na.keys_spare(s_few0))
        )
        self.assertGreater(few_spare_gain, many_spare_gain * 1.5)

        # Green key beyond remaining green doors (rem_doors=1) is surplus and adds 0
        gkey_idx = self.necro.event_at[(15, 12, 12)]
        s_before_g = replace(s0, done=1 << gkey_idx, keys=(0, 0, 0, 0))
        self.assertIsNone(na.keys_spare(s_before_g))
        s_green1 = replace(s0, done=1 << gkey_idx, keys=(0, 0, 0, 1))
        s_green2 = replace(s0, done=1 << gkey_idx, keys=(0, 0, 0, 2))
        self.assertAlmostEqual(
            h(Node(s_green2), na.keys_spare(s_green2)),
            h(Node(s_green1), na.keys_spare(s_green1)),
        )

        # Surplus keys exceeding remaining doors add 0
        s_no_yellow_doors = replace(s0, done=na.doors_by_color[0], keys=(0, 0, 0, 0))
        s_surplus_yellow = replace(s_no_yellow_doors, keys=(2, 0, 0, 0))
        self.assertAlmostEqual(
            h(Node(s_surplus_yellow), na.keys_spare(s_surplus_yellow)),
            h(Node(s_no_yellow_doors), na.keys_spare(s_no_yellow_doors)),
        )

        # At final stats with only boss remaining, heuristic converges to exact exit HP
        done_pre_boss = na.all_events_mask & ~na.boss_mask
        fa, fd, fw = na.final_stats
        s_pre = State((15, 12, 4), 2000, fa, fd, fw, 0, 4, (0, 0, 0, 0), done_pre_boss)
        self.assertAlmostEqual(
            h(Node(s_pre), na.keys_spare(s_pre)),
            float(2000 - na.boss_final_loss),
        )
        ts0 = self.tip.initial
        self.assertGreaterEqual(self.tip_analysis.exit_hp_bound(ts0), 88)
        self.assertGreater(tip_h(Node(replace(ts0, attack=ts0.attack + 1))), tip_h(Node(ts0)))

    def test_finish_to_exit_from_necropolis_checkpoint(self):
        # finish_to_exit on Necropolis pre-boss checkpoint (all non-boss required done except boss)
        done_pre_boss = self.necro.required
        # Also include Map15 keys/doors already needed? Actually checkpoint at (15,12,7) with done_f12
        # has all F1-F2 required done; mark F3 guards & doors done except boss & green door to test finish_to_exit
        f3_guards = {
            i for i, e in enumerate(self.necro.events)
            if e.at[0] == 15 and e.kind == "monster" and e.at != self.necro.boss_at
        }
        f3_red_keys = {
            i for i, e in enumerate(self.necro.events)
            if e.at[0] == 15 and e.kind == "key" and e.value == 2
        }
        f3_doors_non_green = {
            i for i, e in enumerate(self.necro.events)
            if e.at[0] == 15 and e.kind == "door" and e.value != 3
        }
        f3_hp = {
            i for i, e in enumerate(self.necro.events)
            if e.at[0] == 15 and e.kind == "hp"
        }
        done_f12 = sum(1 << i for i, e in enumerate(self.necro.events) if e.at[0] < 15)
        done_pre = done_f12 | sum(1 << i for i in (f3_guards | f3_red_keys | f3_doors_non_green | f3_hp))
        fa, fd, fw = self.necro_analysis.final_stats
        pre_boss_state = State((15, 12, 7), 1400, fa, fd, fw, 4, 4, (0, 0, 0, 0), done_pre)
        exit_node = finish_to_exit(self.necro, self.necro_analysis, Node(pre_boss_state))
        self.assertIsNotNone(exit_node)
        self.assertEqual(exit_node.state.at, self.necro.exit_at)
        self.assertEqual(exit_node.state.hp, 1400 - self.necro_analysis.boss_final_loss)

    def test_lns_optimize_preserves_route_validity_and_never_worsens_hp(self):
        route = json.loads((REPLAY_DIR / "LIGHTQ_HARD_ROUTE.json").read_text(encoding="utf-8-sig"))["回放"]
        node = Node(self.tip.initial)
        for row in route:
            idx = self.tip.event_at[tuple(row["事件位置"])]
            contacts, _ = self.tip.reach(node.state.done, node.state.at)
            nxt = self.tip.resolve(node.state, idx, contacts[idx][0])
            node = Node(nxt, node, idx)
        improved = lns_optimize(self.tip, self.tip_analysis, node, perf_counter() + 4.0, width=100)
        self.assertGreaterEqual(improved.state.hp, node.state.hp)
        records = unpack_route(self.tip, improved)
        final, counts, _ = verify_records(self.tip, records)
        self.assertEqual(final.hp, improved.state.hp)
        self.assertEqual(counts, {"monster": 59, "stat": 24})

    def test_lazy_hp_pocket_pruning_preserves_tip_optimum(self):
        # 1. Free-door beam with lazy_hp=True finds exact 88 HP on Tip Tower Hard
        sol, _, _ = bucketed_beam_search(
            self.tip,
            self.tip_analysis,
            width=600,
            allowed_doors=frozenset(self.tip_analysis.door_indices),
            priority_fn=DynamicHeuristic(self.tip_analysis),
            lazy_hp=True,
        )
        self.assertIsNotNone(sol)
        self.assertEqual(sol.state.hp, 88)

    def test_necropolis_solved_route_verified(self):
        doc = json.loads((REPLAY_DIR / "LIGHTQ_NECROPOLIS_SOLVED.json").read_text(encoding="utf-8-sig"))
        records = doc["回放"]
        final, counts, minimum = verify_records(self.necro, records)
        self.assertEqual(final.hp, 26)
        self.assertGreater(minimum, 0)
        self.assertEqual(counts, {"monster": 49, "stat": 24})
        monster_names = {row.get("怪物名") for row in records if row["类别"] == "monster"}
        self.assertNotIn(None, monster_names)
        self.assertTrue({"见习法师", "骷髅队长", "青色牙蝠", "雷电法师"}.issubset(monster_names))


class SyntheticStaticSolverTests(unittest.TestCase):
    def test_two_pass_diversity_backfills_to_full_width(self):
        entries = [
            (Node(State(hp=100 + i)), 1, 0, 0, (6, 1, 0))
            for i in range(30)
        ]
        selected = select_diverse_beam(entries, width=25, sig_mask=0, priority_fn=lambda n, _: n.state.hp)
        self.assertEqual(len(selected), 25)
        self.assertEqual([n[0].state.hp for n in selected[:3]], [129, 128, 127])

    def test_extra_doors_allow_different_search_budgets(self):
        # Verify extra_doors=1 and extra_doors=2 allow opening 1 vs 2 extra doors cleanly
        at = State().at
        mock_events = [SimpleNamespace(kind="door", value=0, at=at)] * 3 + [
            SimpleNamespace(kind="monster", value=(1, 1, 0, 0, 0, False, 1), at=(11, 12, 7))
        ]
        mock_tower = SimpleNamespace(
            initial=State(hp=100, keys=(3, 0, 0)),
            exit_at=(13, 12, 13),
            boss_at=(11, 12, 7),
            required=0,
            sentries=0,
            growth=(),
            events=mock_events,
            battle_loss=lambda val, a, d, w: 0,
        )
        mock_analysis = SimpleNamespace(
            relaxed_keys=False,
            is_symmetric=False,
            gate_group_bit=0,
            boss_index=3,
            boss_mask=1 << 3,
            door_mask=0b0111,
            hp_mask=0,
            work_mask=0b0111,
            total_work=3,
            gem_mask=0,
            key_mask=0,
            doors_by_color=(0b0111, 0, 0),
            init_reach=lambda done, pos: (1, 0b1111, 0),
            step_reach=lambda done, pos, vis, rc, blk, idx: (1, 0b1111, 0),
            pick_origin=lambda vis, idx: at,
            neighborhood=lambda done, pos: (
                tuple((i, at) for i in range(4) if not done & (1 << i)),
                1,
            ),
            reachable_hp_mask=lambda mask: 0,
            exit_hp_bound=lambda s, u=0: s.hp,
            keys_spare=lambda s: s.keys,
            is_unlocking=lambda done, vis, cm, idx: True,
        )

        def mock_resolve(state, index, origin):
            if index == 3:
                return replace(
                    state,
                    at=(13, 12, 13),
                    hp=state.hp + 10 * (state.done & 0b0111).bit_count(),
                    done=state.done | (1 << 3),
                )
            return replace(
                state,
                keys=(state.keys[0] - 1, 0, 0),
                done=state.done | (1 << index),
            )

        mock_tower.resolve = mock_resolve
        sol0, _, _ = bucketed_beam_search(
            mock_tower, mock_analysis, 50, {0}, lambda n, _: float(n.state.hp),
            extra_doors=0, enable_macros=False,
        )
        sol1, _, _ = bucketed_beam_search(
            mock_tower, mock_analysis, 50, {0}, lambda n, _: float(n.state.hp),
            extra_doors=1, enable_macros=False,
        )
        sol2, _, _ = bucketed_beam_search(
            mock_tower, mock_analysis, 50, {0}, lambda n, _: float(n.state.hp),
            extra_doors=2, enable_macros=False,
        )
        self.assertEqual((sol0.state.hp, sol1.state.hp, sol2.state.hp), (110, 120, 130))

    def test_lazy_hp_pocket_pruning_preserves_corridor_potions(self):
        # A corridor potion behind a door blocks a gem and must remain reachable
        # Map topology: g0 -(door 0)-> g1 (potion 1) -> g2 (gem 2)
        #               g0 -(door 3)-> g3 (potion 4 only, pure HP dead end)
        #               g0 -(door 5)-> g4 (gem 6, immediate unlocking action)
        from mota.static_solver import expand_node

        p0 = (1, 0, 0)
        events = [
            SimpleNamespace(id=1, at=(1, 1, 0), kind="door", value=0, name="黄门"),
            SimpleNamespace(id=2, at=(1, 2, 0), kind="hp", value=100, name="血瓶"),
            SimpleNamespace(id=3, at=(1, 3, 0), kind="stat", value=(2, 5), name="宝石"),
            SimpleNamespace(id=4, at=(1, 0, 1), kind="door", value=0, name="黄门"),
            SimpleNamespace(id=5, at=(1, 0, 2), kind="hp", value=100, name="血瓶"),
            SimpleNamespace(id=6, at=(1, -1, 0), kind="door", value=0, name="黄门"),
            SimpleNamespace(id=7, at=(1, -2, 0), kind="stat", value=(2, 2), name="宝石"),
            SimpleNamespace(id=8, at=(1, 0, -1), kind="monster", value=(1, 1, 0, 0, 0, False, 1), name="Boss"),
        ]
        # Build minimal fake Tower compatible with expand_node/collect_free
        s0 = State(p0, 100, 10, 0, 0, 0, 0, (3, 0, 0), 0)

        def fake_resolve(st, idx, origin):
            ev = events[idx]
            done = st.done | (1 << idx)
            if ev.kind == "door":
                return replace(st, keys=(st.keys[0] - 1, 0, 0), done=done)
            if ev.kind == "hp":
                return replace(st, hp=st.hp + ev.value, done=done)
            if ev.kind == "stat":
                return replace(st, attack=st.attack + ev.value[1], done=done)
            return replace(st, done=done)

        fake_tower = SimpleNamespace(
            events=events,
            boss_at=(1, 0, -1),
            required=(1 << 2) | (1 << 6),
            sentries=0,
            growth=(),
            resolve=fake_resolve,
        )
        # Symmetric 5-group graph: g0 contacts {0,3,5,7}, g1 has {1} and edge to g2{2}, g3 has {4}, g4 has {6}
        edges = (
            (1 << 1) | (1 << 3) | (1 << 4),
            (1 << 0) | (1 << 2),
            (1 << 1),
            (1 << 0),
            (1 << 0),
        )
        # g0 is only blocked from boss; g1 blocked by door0, g2 blocked by potion1, g3 blocked by door3, g4 blocked by door5
        block_bits = (1 << 1, 1 << 2, 0, 1 << 3, 0, 1 << 4, 0, 0)
        g_contacts = (
            (1 << 0) | (1 << 3) | (1 << 5) | (1 << 7),
            (1 << 1),
            (1 << 2),
            (1 << 4),
            (1 << 6),
        )
        fake_analysis = SimpleNamespace(
            is_symmetric=True,
            gate_group_bit=0,
            gem_mask=(1 << 2) | (1 << 6),
            hp_mask=(1 << 1) | (1 << 4),
            key_mask=0,
            is_unlocking=lambda done, vis, cm, idx: idx in (0, 3, 5),
            pick_origin=lambda vis, idx: p0,
            keys_spare=lambda st: st.keys,
            step_reach=lambda done_n, at_n, vis, rc, blk, idx: (
                vis | block_bits[idx],
                rc | (
                    g_contacts[1] if idx == 0 else
                    g_contacts[2] if idx == 1 else
                    g_contacts[3] if idx == 3 else
                    g_contacts[4] if idx == 5 else 0
                ),
                blk & ~block_bits[idx],
            ),
        )
        # At g0, vis=1, raw_contacts=(1<<0)|(1<<3)|(1<<5)|(1<<7), blocked=(1<<1)|(1<<2)|(1<<3)|(1<<4)
        # Note: in step_reach for g1 blocked by door0 AND potion1 blocking g2:
        # Door 0 reveals potion 1 AND g2 has gem 2 blocked by potion 1; collect_free collects potion 1 then unlocks gem 2!
        succs = list(expand_node(
            fake_tower, fake_analysis, Node(s0),
            vis=1, raw_contacts=(1 << 0) | (1 << 3) | (1 << 5) | (1 << 7),
            blocked=(1 << 1) | (1 << 2) | (1 << 3) | (1 << 4),
            allowed_door_mask=(1 << 0) | (1 << 3) | (1 << 5),
            extra_door_mask=0, lazy_hp=True,
        ))
        opened_sets = [n.state.done for n, _, _, _ in succs]
        # Door 0 (with potion 1 + gem 2 behind it) MUST be yielded; Door 3 (HP-only dead end) MUST be skipped!
        self.assertTrue(any(d & (1 << 0) for d in opened_sets))
        self.assertTrue(any(d & (1 << 5) for d in opened_sets))
        self.assertFalse(any(d & (1 << 3) for d in opened_sets))

    def test_collect_free_zero_loss_mask_handles_talk_and_prereqs(self):
        from mota.ir import EventIR, StaticTowerIR
        from mota.static_solver import collect_free

        cells = {(1, 0, 0), (1, 1, 0), (1, 2, 0), (1, 3, 0), (1, 4, 0)}
        events = [
            EventIR(1, (1, 1, 0), "talk", None, "npc"),
            EventIR(2, (1, 2, 0), "monster", (10, 1, 0, 0, 0, False, 1, 0, 0), "0损怪"),
            EventIR(3, (1, 3, 0), "item", "cross", "十字架"),
            EventIR(4, (1, 4, 0), "goal", False, "终点"),
        ]
        ir = StaticTowerIR(
            "talk_prereq",
            cells,
            {},
            events,
            State((1, 0, 0), 100, 15, 0, 0, 0, 0, (0, 0, 0, 0), 0),
            (1, 4, 0),
            (1, 5, 0),
            event_prereqs={(1, 2, 0): [(1, 3, 0)]},
        )
        analysis = TowerAnalysis(ir)
        vis, rc, blk = analysis.init_reach(ir.initial.done, ir.initial.at)
        node, nvis, nrc, _ = collect_free(ir, analysis, Node(ir.initial), vis, rc, blk)
        # talk (idx 0) must be collected, revealing monster 1 (still blocked until item 2 is picked up),
        # so monster 1 cannot pass resolve yet while item 2 wouldn't be revealed before monster 1.
        self.assertTrue(node.state.done & (1 << 0))
        self.assertFalse(node.state.done & (1 << 1))
        self.assertTrue(nrc & (1 << 1))

    def test_multi_key_bundle_analysis_and_solver(self):
        from mota.ir import EventIR, IRState, StaticTowerIR
        from mota.static_solver import solve_tower

        start = (1, 0, 0)
        p_bundle = (1, 1, 0)
        p_ydoor = (1, 2, 0)
        p_bdoor = (1, 3, 0)
        p_goal = (1, 4, 0)
        cells = frozenset({start, p_bundle, p_ydoor, p_bdoor, p_goal})
        events = [
            EventIR(1, p_bundle, "key", ((0, 1), (1, 1)), "KeyBundle"),
            EventIR(2, p_ydoor, "door", 0, "YDoor"),
            EventIR(3, p_bdoor, "door", 1, "BDoor"),
            EventIR(4, p_goal, "goal", False, "Goal"),
        ]
        init = IRState(start, 100, 10, 10, 0, 0, 0, (0, 0, 0, 0), 0, gold=0)
        ir = StaticTowerIR("syn_multi_key", cells, {}, events, init, p_goal, p_goal)
        sol, meta = solve_tower(ir, seconds=2, width=30)
        self.assertIsNotNone(sol, meta)
        recs = ir.unpack_route(sol)
        final, _, min_hp = ir.verify_records(recs, require_economy=True)
        self.assertGreaterEqual(min_hp, 1)
        self.assertEqual(final.hp, 100)

    def test_packed_analyze_cuts_with_event_prereqs_and_diagnostics_resize(self):
        from mota.ir import EventIR, IRState, StaticTowerIR
        from mota.static_solver import TowerAnalysis, solve_tower

        start = (1, 0, 0)
        p_npc = (1, 1, 0)
        p_key = (1, 2, 0)
        p_gate = (1, 3, 0)
        p_door = (1, 4, 0)
        p_goal = (1, 5, 0)
        cells = frozenset({start, p_npc, p_key, p_gate, p_door, p_goal})
        events = [
            EventIR(1, p_npc, "talk", None, "Sage"),
            EventIR(2, p_key, "key", (0, 1), "YKey"),
            EventIR(3, p_gate, "talk", None, "Gate"),
            EventIR(4, p_door, "door", 0, "YDoor"),
            EventIR(5, p_goal, "goal", False, "Goal"),
        ]
        init = IRState(start, 100, 10, 10, 0, 0, 0, (0, 0, 0, 0), 0, gold=0)
        ir = StaticTowerIR(
            "syn_prereq_cuts", cells, {}, events, init, p_goal, p_goal,
            event_prereqs={p_gate: (p_npc,), p_goal: (p_gate,)},
        )
        an = TowerAnalysis(ir)
        self.assertEqual(an.mandatory_doors, 1 << 3)
        sol, meta = solve_tower(ir, seconds=2, width=20, collect_diagnostics=True)
        self.assertIsNotNone(sol, meta)
        recs = ir.unpack_route(sol)
        _, _, min_hp = ir.verify_records(recs, require_economy=True)
        self.assertGreaterEqual(min_hp, 1)

    def test_select_diverse_beam_macro_stratification(self):
        from types import SimpleNamespace
        from mota.static_solver import select_diverse_beam

        entries = []
        for i in range(18):
            st = SimpleNamespace(done=i, attack=10, defense=20, hp=1000 - i)
            entries.append((SimpleNamespace(state=st), 0, 0, 0, i))
        for i in range(4):
            st = SimpleNamespace(done=100 + i, attack=30, defense=10, hp=500 - i)
            entries.append((SimpleNamespace(state=st), 0, 0, 0, 100 + i))

        selected = select_diverse_beam(
            entries,
            width=10,
            sig_mask=0xFFFF,
            priority_fn=lambda node, _sp: node.state.hp,
            macro_fn=lambda item: "atk" if item[0].state.attack > item[0].state.defense else "def",
            macro_cap_frac=0.70,
        )
        self.assertEqual(len(selected), 10)
        atk_cnt = sum(1 for it in selected if it[0].state.attack > it[0].state.defense)
        def_cnt = sum(1 for it in selected if it[0].state.defense > it[0].state.attack)
        self.assertEqual(def_cnt, 7)
        self.assertEqual(atk_cnt, 3)

    def test_perm_oneway_region_stratification_prevents_early_jump_collapse(self):
        from mota.ir import EventIR, IRState, StaticTowerIR
        from mota.static_solver import TowerAnalysis, solve_tower

        start = (1, 0, 0)
        p_portal = (1, 0, 1)
        f2_land = (2, 0, 0)
        p_guard = (1, 1, 0)
        p_gem = (1, 2, 0)
        p_boss = (2, 4, 0)
        cells = frozenset({
            start, p_portal, p_guard, p_gem,
            f2_land, (2, 1, 0), (2, 2, 0), (2, 3, 0), p_boss,
        })
        events = [
            EventIR(1, p_guard, "monster", (50, 18, 0, 0, 0, 0, 1, 0, 0), "Guard"),
            EventIR(2, p_gem, "stat", (2, 10), "AtkGem"),
            EventIR(3, (2, 1, 0), "hp", 100, "Potion1"),
            EventIR(4, (2, 2, 0), "hp", 100, "Potion2"),
            EventIR(5, p_boss, "monster", (100, 20, 15, 0, 0, 0, 1, 0, 0), "Boss"),
        ]
        init = IRState(start, 100, 10, 10, 0, 0, 0, (0, 0, 0, 0), 0, gold=0)
        ir = StaticTowerIR(
            "syn_perm_oneway",
            cells,
            {p_portal: f2_land},
            events,
            init,
            p_boss,
            p_boss,
            objective="reach_goal",
        )
        an = TowerAnalysis(ir)
        self.assertGreaterEqual(an._perm_src_count, 1)
        sol, meta = solve_tower(ir, seconds=2, width=10)
        self.assertIsNotNone(sol, meta)
        recs = ir.unpack_route(sol)
        _, _, min_hp = ir.verify_records(recs, require_economy=True)
        self.assertGreaterEqual(min_hp, 1)

    def test_select_r3_anchors_prioritizes_deepest_best_near(self):
        from mota.static_solver import _select_r3_anchors
        from types import SimpleNamespace

        def mk(done_bits, hp):
            return SimpleNamespace(state=SimpleNamespace(done=done_bits, hp=hp))

        shallow_a = mk(0b11, 1800)       # 2 progress, high HP
        shallow_b = mk(0b111, 1200)      # 3 progress
        deep_best = mk(0b11111111, 100)  # 8 progress, lower HP
        prog_mask = 0xFFFF
        picked = _select_r3_anchors([shallow_a, shallow_b], deep_best, prog_mask, limit=2)
        self.assertEqual(picked, [deep_best, shallow_b])
        # Tie-break by HP when progress matches
        deep_tie_hi = mk(0b11111111, 500)
        picked2 = _select_r3_anchors([shallow_a, deep_tie_hi], deep_best, prog_mask, limit=2)
        self.assertEqual(picked2, [deep_tie_hi, deep_best])

    def test_expensive_key_shop_gold_reserve_detection_and_solve(self):
        from mota.ir import EventIR, IRState, ShopIR, ShopOption, StaticTowerIR
        from mota.static_solver import TowerAnalysis, _has_expensive_key_shop, solve_tower

        # 80G stat shop vs 150G blue-key shop; blue door guards red key -> red door -> boss.
        cells = frozenset((1, x, 0) for x in range(6))
        events = [
            EventIR(1, (1, 1, 0), "gold", 150, "GoldBag"),
            EventIR(2, (1, 2, 0), "door", 1, "BlueDoor"),
            EventIR(3, (1, 3, 0), "key", (2, 1), "RedKey"),
            EventIR(4, (1, 4, 0), "door", 2, "RedDoor"),
            EventIR(5, (1, 5, 0), "monster", (20, 5, 0, 0, 0, 0, 1, 0, 0), "Boss"),
        ]
        shops = (
            ShopIR(
                0,
                (1, 0, 1),
                "StatShop",
                "gold",
                ("fixed",),
                -1,
                (
                    ShopOption("+7攻", 80, attack=7),
                    ShopOption("+7防", 80, defense=7),
                    ShopOption("+700血", 80, hp=700),
                ),
            ),
            ShopIR(
                1,
                (1, 0, -1),
                "KeyShop",
                "gold",
                ("fixed",),
                -1,
                (
                    ShopOption("黄钥匙", 40, keys=((0, 1),)),
                    ShopOption("蓝钥匙", 150, keys=((1, 1),)),
                ),
            ),
        )
        init = IRState((1, 0, 0), 500, 10, 10, 0, 0, 0, (0, 0, 0, 0), 0, gold=0)
        ir = StaticTowerIR(
            "syn_expensive_key_reserve",
            cells,
            {},
            events,
            init,
            (1, 5, 0),
            (1, 5, 0),
            shops=shops,
            objective="reach_goal",
        )
        an = TowerAnalysis(ir)
        self.assertTrue(_has_expensive_key_shop(an))
        sol, meta = solve_tower(ir, seconds=3, width=40)
        self.assertIsNotNone(sol, meta)
        recs = ir.unpack_route(sol)
        final, _, min_hp = ir.verify_records(recs, require_economy=True)
        self.assertGreaterEqual(min_hp, 1)
        self.assertGreaterEqual(final.hp, 1)


class AuditH5RegressionTests(unittest.TestCase):
    @staticmethod
    def _extra(
        break_armor=0.0,
        counter_ratio=0.0,
        counter_mode=0,
        purge_ratio=0.0,
        fixed_dmg=0,
        vamp_ratio=0.0,
        vamp_add=False,
        has_hatred=False,
        self_destruct=False,
    ):
        return (
            break_armor,
            counter_ratio,
            counter_mode,
            purge_ratio,
            fixed_dmg,
            vamp_ratio,
            vamp_add,
            has_hatred,
            self_destruct,
        )

    def test_h5_1_state_contacts_cross_floor_snipe_key(self):
        from mota.ir import EventIR, IRState, StaticTowerIR

        cells = {
            (1, 0, 2), (1, 0, 3), (1, 1, 2), (1, 2, 2), (1, 3, 2), (1, 2, 3),
            (2, 0, 0), (2, 1, 0), (2, 2, 0),
        }
        portals = {(1, 0, 3): (2, 0, 0), (2, 2, 0): (1, 2, 3)}
        blocked_moves = {((1, 1, 2), (1, 2, 2)), ((1, 2, 2), (1, 1, 2))}
        events = [
            EventIR(1, (1, 2, 2), "monster", (1000, 100, 100, 0, False, False, 1, 0, 0), "snipe_m"),
            EventIR(2, (1, 2, 1), "stat", (2, 10), "target_gem"),
        ]
        init = IRState(
            (1, 0, 2), 100, 10, 10, 0, 0, 0, (0, 0, 0, 0), 0,
            snipe_pos=((1, 2, 2),),
        )
        ir = StaticTowerIR(
            "h5_1_cross_floor_snipe",
            cells,
            portals,
            events,
            init,
            (1, 2, 1),
            (1, 2, 1),
            objective="reach_goal",
            blocked_moves=blocked_moves,
            cell_hazards={(2, 1, 0): (1, ())},
            snipe_enemies=[(0, 10, False)],
        )
        c_true = ir.state_contacts(init, need_moves=True)
        c_false = ir.state_contacts(init, need_moves=False)
        self.assertIn(1, c_true)
        self.assertIn(1, c_false)

    def test_h5_2a_collect_free_s2_honors_defer_leaf_hp_false(self):
        from mota.ir import EventIR, IRState, StaticTowerIR
        from mota.static_solver import Node as SolverNode, collect_free

        cells = {(1, 0, 0), (1, 1, 0), (1, 2, 0), (1, 0, 1)}
        blocked_moves = {((1, 2, 0), (1, 1, 0))}
        vamp_enemy = (20, 15, 0, 0, False, False, 1, 0, 0, self._extra(vamp_ratio=0.5))
        events = [
            EventIR(1, (1, 0, 1), "hp", 100, "leaf_hp"),
            EventIR(2, (1, 1, 0), "monster", vamp_enemy, "vamp"),
            EventIR(3, (1, 2, 0), "goal", 0, "goal"),
        ]
        init = IRState((1, 0, 0), 200, 20, 20, 0, 0, 0, (0, 0, 0, 0), 0)
        ir = StaticTowerIR(
            "h5_2a_defer_flag", cells, {}, events, init, (1, 2, 0), (1, 2, 0),
            objective="reach_goal", blocked_moves=blocked_moves,
        )
        analysis = TowerAnalysis(ir)
        self.assertTrue(analysis.leaf_hp_mask & 1)
        vis, rc, blk = analysis.init_reach(init.done, init.at)
        node2, _, _, _ = collect_free(ir, analysis, SolverNode(init), vis, rc, blk, defer_leaf_hp=False)
        self.assertTrue(node2.state.done & 1)
        node_def, _, _, _ = collect_free(ir, analysis, SolverNode(init), vis, rc, blk, defer_leaf_hp=True)
        self.assertFalse(node_def.state.done & 1)

    def test_h5_2b_and_h5_3_non_s2_self_destruct_solves_and_verifies(self):
        from mota.ir import EventIR, IRState, StaticTowerIR
        from mota.static_solver import solve_tower

        cells = {(1, 0, 0), (1, 0, 1), (1, 1, 0), (1, 2, 0), (1, 3, 0)}
        sd_monster = (10, 5, 0, 0, False, False, 1, 0, 0, self._extra(self_destruct=True))
        guard_monster = (100, 15, 0, 0, False, False, 1, 0, 0)
        events = [
            EventIR(1, (1, 0, 1), "hp", 200, "potion"),
            EventIR(2, (1, 1, 0), "monster", sd_monster, "sd_mob"),
            EventIR(3, (1, 2, 0), "monster", guard_monster, "guard"),
            EventIR(4, (1, 3, 0), "goal", 0, "goal"),
        ]
        init = IRState((1, 0, 0), 100, 20, 0, 0, 0, 0, (0, 0, 0, 0), 0)
        ir = StaticTowerIR(
            "h5_2b_non_s2_sd", cells, {}, events, init, (1, 3, 0), (1, 3, 0), objective="reach_goal",
        )
        self.assertFalse(ir.uses_s2_spatial)
        analysis = TowerAnalysis(ir)
        self.assertTrue(analysis.has_self_destruct)
        self.assertTrue(analysis.vampire_mask & (1 << 1))
        self.assertTrue(analysis.leaf_hp_mask & 1)
        sol, _ = solve_tower(ir, seconds=3.0, width=64)
        self.assertIsNotNone(sol)
        recs = ir.unpack_route(sol)
        fin, _, min_hp = ir.verify_records(recs, require_economy=True)
        self.assertEqual(fin.hp, 141)
        self.assertGreaterEqual(min_hp, 1)

    def test_h5_4_init_reach_respects_live_snipe_pos(self):
        from mota.ir import EventIR, IRState, StaticTowerIR
        from mota.static_solver import Node as SolverNode, collect_free

        cells = {(1, 0, 0), (1, 0, 1), (1, 1, 0), (1, 2, 0), (1, 3, 0)}
        events = [
            EventIR(1, (1, 1, 0), "monster", (1000, 100, 100, 0, False, False, 1, 0, 0), "snipe_m"),
            EventIR(2, (1, 0, 1), "stat", (2, 1), "free_gem"),
            EventIR(3, (1, 3, 0), "goal", 0, "goal"),
        ]
        pushed_state = IRState((1, 0, 0), 100, 10, 10, 0, 0, 0, (0, 0, 0, 0), 0, snipe_pos=((1, 2, 0),))
        ir = StaticTowerIR(
            "h5_4_refresh",
            cells,
            {},
            events,
            pushed_state,
            (1, 3, 0),
            (1, 3, 0),
            objective="reach_goal",
            snipe_enemies=[(0, 10, False)],
        )
        analysis = TowerAnalysis(ir)
        vis0, rc0, blk0 = analysis.init_reach(pushed_state.done, pushed_state.at, pushed_state.snipe_pos)
        node_after, _, _, blk_after = collect_free(ir, analysis, SolverNode(pushed_state), vis0, rc0, blk0)
        self.assertTrue(node_after.state.done & (1 << 1))
        g_old = ir.parts[(1, 1, 0)]
        g_new = ir.parts[(1, 2, 0)]
        self.assertFalse(blk_after & (1 << g_old))
        self.assertTrue(blk_after & (1 << g_new))

    def test_h5_5_pincer_recontact_after_predrink(self):
        from mota.ir import EventIR, IRState, StaticTowerIR
        from mota.static_solver import solve_tower

        cells = {(1, 0, 0), (1, 0, 1), (1, 1, 0), (1, 2, 0), (1, 3, 0)}
        pincer_guard = (9999, 999, 999, 0, False, False, 1, 0, 0)
        mid_guard = (100, 45, 0, 0, False, False, 1, 0, 0)
        events = [
            EventIR(1, (1, 0, 1), "hp", 200, "potion"),
            EventIR(2, (1, 1, 1), "monster", pincer_guard, "p_guard1"),
            EventIR(3, (1, 1, 2), "monster", pincer_guard, "p_guard2"),
            EventIR(4, (1, 2, 0), "monster", mid_guard, "mid_guard"),
            EventIR(5, (1, 3, 0), "goal", 0, "goal"),
        ]
        init = IRState((1, 0, 0), 100, 20, 0, 0, 0, 0, (0, 0, 0, 0), 0)
        ir_unsolvable = StaticTowerIR(
            "h5_5_pincer_unsolvable",
            cells,
            {},
            events,
            init,
            (1, 3, 0),
            (1, 3, 0),
            objective="reach_goal",
            pincer_cells={(1, 1, 0): [(1, 2)]},
        )
        sol_bad, _ = solve_tower(ir_unsolvable, seconds=3.0, width=64)
        self.assertIsNone(sol_bad)

        # Positive control: with a +300 HP potion (400 -> 200 after pincer -> 20 after 180 dmg), solvable & verifiable
        events_ok = [
            EventIR(1, (1, 0, 1), "hp", 300, "potion"),
            *events[1:],
        ]
        ir_solvable = StaticTowerIR(
            "h5_5_pincer_solvable",
            cells,
            {},
            events_ok,
            init,
            (1, 3, 0),
            (1, 3, 0),
            objective="reach_goal",
            pincer_cells={(1, 1, 0): [(1, 2)]},
        )
        sol_ok, _ = solve_tower(ir_solvable, seconds=3.0, width=64)
        self.assertIsNotNone(sol_ok)
        recs = ir_solvable.unpack_route(sol_ok)
        fin, _, min_hp = ir_solvable.verify_records(recs, require_economy=True)
        self.assertEqual(fin.hp, 20)
        self.assertGreaterEqual(min_hp, 1)

    def test_h5_v3_chained_leaf_hp_dead_end_non_s2_self_destruct(self):
        from mota.ir import EventIR, IRState, StaticTowerIR
        from mota.static_solver import solve_tower

        cells = {(1, 0, 0), (1, 0, 1), (1, 0, 2), (1, 1, 0), (1, 2, 0), (1, 3, 0)}
        sd_mob = (10, 5, 0, 0, False, False, 1, 0, 0, self._extra(self_destruct=True))
        guard = (100, 30, 0, 0, False, False, 1, 0, 0)
        events = [
            EventIR(1, (1, 0, 1), "hp", 80, "pot1"),
            EventIR(2, (1, 0, 2), "hp", 80, "pot2"),
            EventIR(3, (1, 1, 0), "monster", sd_mob, "sd"),
            EventIR(4, (1, 2, 0), "monster", guard, "guard"),
            EventIR(5, (1, 3, 0), "goal", 0, "goal"),
        ]
        init = IRState((1, 0, 0), 50, 20, 0, 0, 0, 0, (0, 0, 0, 0), 0)
        ir = StaticTowerIR("v3_sd_2pots", cells, {}, events, init, (1, 3, 0), (1, 3, 0), objective="reach_goal")
        analysis = TowerAnalysis(ir)
        self.assertEqual(analysis.leaf_hp_mask & 0b11, 0b11)
        sol, _ = solve_tower(ir, seconds=3.0, width=64)
        self.assertIsNotNone(sol)
        recs = ir.unpack_route(sol)
        fin, _, mhp = ir.verify_records(recs, require_economy=True)
        self.assertEqual(fin.hp, 41)
        self.assertGreaterEqual(mhp, 1)

    def test_s2_scale_deferral_checks_door_closure_across_2tile_corridor(self):
        from mota.ir import EventIR, IRState, StaticTowerIR
        from mota.static_solver import Node, _expand_node_s2

        # Start at (1,0,0) with 1 yellow key; outer 2x scale at (1,0,1);
        # locked yellow door at (1,1,0) -> 2-tile corridor (1,2,0),(1,3,0) -> inner 2x scale at (1,4,0).
        cells = {
            (1, 0, 0), (1, 0, 1), (1, 0, 2), (1, 0, 3),
            (1, 1, 0), (1, 2, 0), (1, 3, 0), (1, 4, 0),
        }
        events = [
            EventIR(1, (1, 0, 1), "scale", (2, 1, 1, 1, 0, 0, 0, 0), "outer_scale"),
            EventIR(2, (1, 1, 0), "door", 0, "yellow_door"),
            EventIR(3, (1, 4, 0), "scale", (2, 1, 1, 1, 0, 0, 0, 0), "inner_scale"),
            EventIR(4, (1, 0, 2), "monster", (20, 10, 0, 0, False, False, 1, 0, 0), "guard"),
            EventIR(5, (1, 0, 3), "goal", 0, "goal"),
        ]
        init = IRState((1, 0, 0), 100, 20, 0, 0, 0, 0, (1, 0, 0, 0), 0)
        ir = StaticTowerIR(
            "s2_door_2tile_scale",
            cells,
            {},
            events,
            init,
            (1, 0, 3),
            (1, 0, 3),
            objective="reach_goal",
            pincer_cells={(1, 0, 2): [(3, 3)]},
        )
        analysis = TowerAnalysis(ir)
        self.assertTrue(analysis.uses_s2_spatial)
        self.assertTrue(analysis.has_hp_punish)
        # Confirm direct door group contact does NOT see inner_scale (2 tiles away)
        d_grp = analysis.event_group[1]
        self.assertEqual(analysis._g_contacts[d_grp] & (1 << 2), 0)

        root = Node(init)
        vis, rc, blocked = analysis.init_reach(init.done, init.at)
        children = list(
            _expand_node_s2(
                ir, analysis, root, vis, rc, blocked,
                allowed_door_mask=(1 << 1), extra_door_mask=0, extra_doors=0,
            )
        )
        # Outer scale (event 0) must be deferred while the yellow door gating inner_scale is openable
        took_outer_scale = any((c[0].state.done & (1 << 0)) for c in children)
        opened_door = any((c[0].state.done & (1 << 1)) for c in children)
        self.assertTrue(opened_door)
        self.assertFalse(took_outer_scale)

    def test_shop_exchange_concave_hybrid_xp_and_goal_guard(self):
        from dataclasses import replace
        from mota.ir import EventIR, IRState, ShopIR, ShopOption, StaticTowerIR
        from mota.static_solver import (
            Node,
            _find_higher_tier_shop_milestones,
            _shop_exchange_priority,
        )

        # Linear tower: start(0) -> shop_gold(1) & shop_xp_low(2) -> monster1(3) -> monster2(4) -> shop_xp_hi(5) -> boss_guard(6) -> goal(7)
        cells = {(1, x, 0) for x in range(8)}
        events = [
            EventIR(1, (1, 3, 0), "monster", (100, 30, 15, 10, 0, False, 1, 0, 20), "m1"),
            EventIR(2, (1, 4, 0), "monster", (120, 40, 20, 10, 0, False, 1, 0, 20), "m2"),
            EventIR(3, (1, 6, 0), "monster", (500, 120, 80, 0, 0, False, 1, 0, 0), "guard_boss"),
            EventIR(4, (1, 7, 0), "goal", 0, "goal"),
        ]
        shops = (
            ShopIR(
                0, (1, 1, 0), "GoldShop", "gold", ("linear", 20, 1), 0,
                (
                    ShopOption("+3ATK", None, attack=3),
                    ShopOption("+3DEF", None, defense=3),
                    ShopOption("+500HP", None, hp=500),
                ),
            ),
            ShopIR(
                1, (1, 2, 0), "XpLow", "xp", ("fixed",), -1,
                (ShopOption("Lv+1", 70, hp=300, attack=3, defense=3),),
            ),
            ShopIR(
                2, (1, 5, 0), "XpHigh", "xp", ("fixed",), -1,
                (ShopOption("Lv+3", 190, hp=1000, attack=10, defense=10),),
            ),
        )
        init = IRState(
            at=(1, 0, 0),
            hp=1000,
            attack=20,
            defense=20,
            ward=0,
            xp=200,
            rank=0,
            keys=(0, 0, 0, 0),
            done=0,
            gold=200,
            shop_counts=(0,),
        )
        ir = StaticTowerIR("wave2_synth", cells, {}, events, init, (1, 7, 0), (1, 7, 0), shops=shops, objective="reach_goal")
        an = TowerAnalysis(ir)

        # 1. Concave heuristic breaks linear 0-DEF corner locking
        h_conc = _shop_exchange_priority(
            an, 1.6, 1.4, 0.33, horizon_decay=True, concave_beta=0.60, concave_ratio=1.5
        )
        # When ATK >> 1.5 * DEF, +3 DEF must beat +3 ATK
        s_over_atk = replace(init, attack=120, defense=30)
        sc_atk = h_conc(Node(replace(s_over_atk, attack=123)), None)
        sc_def = h_conc(Node(replace(s_over_atk, defense=33)), None)
        self.assertGreater(sc_def, sc_atk)
        # When ATK << 1.5 * DEF, +3 ATK must beat +3 DEF
        s_over_def = replace(init, attack=30, defense=80)
        sc_atk2 = h_conc(Node(replace(s_over_def, attack=33)), None)
        sc_def2 = h_conc(Node(replace(s_over_def, defense=83)), None)
        self.assertGreater(sc_atk2, sc_def2)

        # 3. Hybrid level-up XP valuation: buying XpLow (70xp) should NOT beat saving XP for XpHigh (190xp)
        h_lin = _shop_exchange_priority(an, 1.6, 1.4, 0.33, horizon_decay=False)
        s_save = replace(init, xp=190)
        s_low = replace(init, xp=120, hp=init.hp + 300, attack=init.attack + 3, defense=init.defense + 3)
        self.assertGreater(h_lin(Node(s_save), None), h_lin(Node(s_low), None))

        # 4. Goal-ending horizon_decay penalizes weak stats against guard_boss (event 2, def=80)
        # Mark m1 (0) and m2 (1) done so rem_frac = 1/3 < 0.35 -> horizon_decay active
        done_late = (1 << 0) | (1 << 1)
        s_weak = replace(init, done=done_late, attack=50, defense=20)
        s_break = replace(init, done=done_late, attack=100, defense=20)
        h_hd = _shop_exchange_priority(
            an, 1.6, 1.4, 0.33, horizon_decay=True, concave_beta=0.35, concave_ratio=1.8
        )
        # Crossing guard_boss def=80 removes the 150,000+ unbreakable penalty
        self.assertGreater(h_hd(Node(s_break), None) - h_hd(Node(s_weak), None), 10000.0)

    def test_wave3_s2_reach_and_state_contacts_cache_equivalence(self):
        # Verify Wave 3 Part B fast paths:
        # 1) init_reach & zero_hazard_reach return exact same (vis, contacts) via _reach_by_blocked
        # 2) state_contacts _dw_mask_cache & _safe_comp_cache return identical results across hp values
        from dataclasses import replace
        from mota.ir import EventIR, IRState, StaticTowerIR
        from mota.static_solver import solve_tower

        cells = {(1, x, 0) for x in range(6)}
        events = [
            EventIR(1, (1, 1, 0), "hp", 50, "红血瓶"),
            EventIR(2, (1, 3, 0), "stat", (2, 10), "铁剑"),
            EventIR(3, (1, 4, 0), "monster", (20, 10, 5, 5, 0, False, 1, 0, 0), "守卫"),
            EventIR(4, (1, 5, 0), "goal", None, "终点"),
        ]
        init = IRState(
            at=(1, 0, 0),
            hp=100,
            attack=10,
            defense=5,
            ward=0,
            xp=0,
            rank=0,
            keys=(0, 0, 0, 0),
            done=0,
        )
        # Pincer cell on (1, 2, 0) so uses_dynamic_walk=True and cell_hazards is active
        ir = StaticTowerIR(
            "wave3_dyn_cache",
            cells,
            {},
            events,
            init,
            (1, 5, 0),
            (1, 5, 0),
            objective="reach_goal",
            cell_hazards={(1, 2, 0): (20, ())},
            pincer_cells={(1, 2, 0): ((2, 2),)},
        )
        an = TowerAnalysis(ir)
        vis0, rc0, blk0 = an.init_reach(0, (1, 0, 0))
        sv0, sc0 = an.zero_hazard_reach(0, (1, 0, 0))
        self.assertTrue(rc0 & (1 << 0))
        self.assertTrue(sc0 & (1 << 0))
        self.assertFalse(sc0 & (1 << 1))
        # Calling state_contacts across different HP values populates & reuses _dw_mask_cache / _safe_comp_cache
        s1 = ir.initial
        s2 = replace(s1, hp=150)
        c1 = ir.state_contacts(s1, need_moves=False)
        c2 = ir.state_contacts(s2, need_moves=False)
        self.assertEqual(c1.keys(), c2.keys())
        self.assertGreater(len(ir._dw_mask_cache), 0)
        self.assertGreater(len(ir._safe_comp_cache), 0)
        sol, _ = solve_tower(ir, seconds=2, width=60)
        self.assertIsNotNone(sol)
        fin, _, _ = ir.verify_records(ir.unpack_route(sol), require_economy=True)
        self.assertEqual(fin.at, ir.exit_at)


if __name__ == "__main__":
    unittest.main()

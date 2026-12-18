"""Unit tests for mota.s2_accel (S2 bucket compression and exact state domination)."""
from types import SimpleNamespace
import unittest

from mota.s2_accel import (
    HAS_S2_C_KERNEL,
    flatten_s2_plain_bucket,
    insert_s2_plain_bucket,
    make_s2_graph_kernel,
    normalize_snipe_pos,
    s2_bucket_mask,
    s2_plain_state_key,
    s2_scale_deferral_width,
    s2_should_prune_loss_potion,
)


def _mk_entry(hp, hatred=0, done=0, snipe_pos=(), atk=10, df=10, wd=0, keys=(0, 0, 0, 0)):
    st = SimpleNamespace(
        hp=hp,
        hatred=hatred,
        done=done,
        at=(1, 0, 0),
        snipe_pos=snipe_pos,
        bombs=0,
        wands=0,
        attack=atk,
        defense=df,
        ward=wd,
        rank=0,
        xp=0,
        keys=keys,
    )
    node = SimpleNamespace(state=st)
    return (node, 1, 0, 0, ())


class TestS2Accel(unittest.TestCase):
    def test_normalize_snipe_pos_zeroes_killed_slots_only(self):
        snipe_indices = (5, 8, 12)
        pos = ((5, 1, 2), (5, 3, 4), (5, 5, 6))
        # None killed -> returns identical tuple object (zero allocation)
        out0 = normalize_snipe_pos(0, pos, snipe_indices)
        self.assertIs(out0, pos)
        # Kill slot 1 (event 8)
        out1 = normalize_snipe_pos(1 << 8, pos, snipe_indices)
        self.assertEqual(out1, ((5, 1, 2), None, (5, 5, 6)))
        # Already canonical -> zero allocation
        out2 = normalize_snipe_pos(1 << 8, out1, snipe_indices)
        self.assertIs(out2, out1)

    def test_s2_bucket_mask_compresses_large_dynamic_tower(self):
        events = [SimpleNamespace(kind="monster")] * 150
        tower = SimpleNamespace(events=events, has_any_hazards=True, uses_dynamic_walk=True)
        analysis = SimpleNamespace(
            has_hp_punish=True,
            hp_mask=(1 << 200) | (1 << 201),
            gem_mask=(1 << 210) | (1 << 211),
            key_mask=(1 << 220),
            monster_mask=(1 << 30) - 1,  # 30 monsters
            door_mask=1 << 40,
            scale_mask=1 << 41,
            toll_mask=0,
            paid_trade_mask=0,
            mandatory_key_mask=1 << 42,
            item_mask=0,
            mutation_trigger_mask=0,
            weakening_mut_triggers=0,
            boss_mask=1 << 0,
        )
        work_mask = analysis.monster_mask | analysis.door_mask | analysis.hp_mask | analysis.gem_mask
        bm = s2_bucket_mask(tower, analysis, work_mask)
        # Strips hp_mask, gem_mask, non-mandatory key_mask, and boss_mask
        self.assertEqual(bm & analysis.hp_mask, 0)
        self.assertEqual(bm & analysis.gem_mask, 0)
        self.assertEqual(bm & analysis.key_mask, 0)
        self.assertEqual(bm & analysis.boss_mask, 0)
        # Keeps structural masks
        self.assertTrue(bm & analysis.door_mask)
        self.assertTrue(bm & analysis.scale_mask)
        self.assertTrue(bm & analysis.mandatory_key_mask)

    def test_hatred_pareto_domination_is_exact(self):
        bucket = {}
        k = ("k",)
        # Insert (hp=100, hat=20)
        self.assertEqual(insert_s2_plain_bucket(bucket, k, _mk_entry(100, 20), use_hatred_pareto=True), 0)
        # Dominated by existing: (hp=90, hat=25) -> dropped=1
        self.assertEqual(insert_s2_plain_bucket(bucket, k, _mk_entry(90, 25), use_hatred_pareto=True), 1)
        # Equal hp, higher hatred: (hp=100, hat=25) -> dropped=1
        self.assertEqual(insert_s2_plain_bucket(bucket, k, _mk_entry(100, 25), use_hatred_pareto=True), 1)
        # Incomparable trade-off: (hp=130, hat=30) -> both kept
        self.assertEqual(insert_s2_plain_bucket(bucket, k, _mk_entry(130, 30), use_hatred_pareto=True), 0)
        self.assertEqual(len(flatten_s2_plain_bucket(bucket, use_hatred_pareto=True)), 2)
        # Strictly dominates both: (hp=140, hat=15) -> drops 2
        self.assertEqual(insert_s2_plain_bucket(bucket, k, _mk_entry(140, 15), use_hatred_pareto=True), 2)
        flat = flatten_s2_plain_bucket(bucket, use_hatred_pareto=True)
        self.assertEqual(len(flat), 1)
        self.assertEqual((flat[0][0].state.hp, flat[0][0].state.hatred), (140, 15))

    def test_plain_state_key_omits_hatred_and_normalizes_killed_snipe(self):
        tower = SimpleNamespace(uses_snipe_state=True, snipe_indices=(3,))
        analysis = SimpleNamespace(zero_hazard_reach=lambda d, at, sn: (7, 0))
        e1 = _mk_entry(100, hatred=10, done=1 << 3, snipe_pos=((5, 1, 1),))[0].state
        e2 = _mk_entry(120, hatred=50, done=1 << 3, snipe_pos=((5, 2, 2),))[0].state
        k1 = s2_plain_state_key(tower, analysis, e1, 7, has_hazards=True, uses_rich_plain_key=True)
        k2 = s2_plain_state_key(tower, analysis, e2, 7, has_hazards=True, uses_rich_plain_key=True)
        self.assertEqual(k1, k2)

    def test_scale_deferral_width(self):
        expected = 16 if HAS_S2_C_KERNEL else 10
        self.assertEqual(s2_scale_deferral_width(SimpleNamespace(uses_dynamic_walk=True), 200), expected)
        self.assertEqual(s2_scale_deferral_width(SimpleNamespace(uses_dynamic_walk=False), 200), 120)

    def test_normalize_snipe_pos_fast_mask_path(self):
        snipe_indices = (5, 8, 12)
        snipe_mask = (1 << 5) | (1 << 8) | (1 << 12)
        pos = ((5, 1, 2), (5, 3, 4), (5, 5, 6))
        self.assertIs(normalize_snipe_pos(1 << 2, pos, snipe_indices, snipe_mask), pos)
        self.assertEqual(
            normalize_snipe_pos(1 << 12, pos, snipe_indices, snipe_mask),
            ((5, 1, 2), (5, 3, 4), None),
        )

    def test_s2_graph_kernel_fill_and_fill_only_parity(self):
        # 130-group graph spanning >2 uint64 words to exercise multi-word bitmask BFS
        n = 130
        edges = [0] * n
        g_contacts = [0] * n
        for i in range(n - 1):
            edges[i] |= 1 << (i + 1)
            edges[i + 1] |= 1 << i
            g_contacts[i] = 1 << (i * 2)
        g_contacts[n - 1] = 1 << (n * 2 - 1)
        kern = make_s2_graph_kernel(tuple(edges), tuple(g_contacts), n * 2 + 4)
        if kern is None:
            self.skipTest("Optional C99 _s2_kernel not compiled")
        blocked = (1 << 10) | (1 << 75)
        v_c, rc_c = kern.fill(blocked, 0)
        v_only = kern.fill_only(blocked, 0)
        # Pure Python reference BFS
        vis = 0
        rc = 0
        fr = 1 << 0
        while fr:
            b = fr & -fr
            fr ^= b
            vis |= b
            g = b.bit_length() - 1
            fr |= edges[g] & ~(blocked | vis)
            rc |= g_contacts[g]
        self.assertEqual(v_c, vis)
        self.assertEqual(rc_c, rc)
        self.assertEqual(v_only, vis)

    def test_should_prune_loss_potion(self):
        from mota.ir import EventIR, IRState, StaticTowerIR
        from mota.static_solver import TowerAnalysis, solve_tower

        # 1. True single-entrance dead-end hazard pocket potion (net loss) -> pruned
        cells = {
            (1, 0, 0), (1, 1, 0), (1, 2, 0), (1, 3, 0),
            (1, 0, 1), (1, 0, 2),
            (2, 0, 0),
        }
        evs = [
            EventIR(1, (1, 0, 2), "hp", 30, "pot_dead_end"),
            EventIR(2, (2, 0, 0), "monster", (999, 99, 99, 0, False, False, 1), "snipe_other_floor"),
            EventIR(3, (1, 2, 0), "monster", (50, 20, 10, 0, False, False, 1), "boss"),
        ]
        init = IRState(at=(1, 0, 0), hp=300, attack=30, defense=15, ward=0, xp=0, rank=0, keys=(0, 0, 0, 0), done=0)
        tower = StaticTowerIR(
            "unit_dead_end_pot",
            cells,
            {(1, 2, 0): (1, 3, 0)},
            evs,
            init,
            boss_at=(1, 2, 0),
            exit_at=(1, 3, 0),
            objective="reach_goal",
            cell_hazards={(1, 0, 1): (50, ())},
            snipe_enemies=[(1, 10, False)],
        )
        analysis = TowerAnalysis(tower)
        sv, _ = analysis.zero_hazard_reach(init.done, init.at, init.snipe_pos)
        no_unlock = lambda idx, ebit, orig, wl, sn: False
        self.assertTrue(
            s2_should_prune_loss_potion(
                tower, analysis, evs[0], 0, 1, 50, init.snipe_pos, init.snipe_pos,
                no_unlock, (1, 0, 1), state=init, cur_safe_vis=sv,
            )
        )
        # Net HP gain (walk_loss=10 < value=30) -> NOT pruned
        self.assertFalse(
            s2_should_prune_loss_potion(
                tower, analysis, evs[0], 0, 1, 10, init.snipe_pos, init.snipe_pos,
                no_unlock, (1, 0, 1), state=init, cur_safe_vis=sv,
            )
        )
        # Live snipe on SAME floor -> NOT pruned (preserves retreat-cell vacating & step-into snipe push)
        tower_same_floor_snipe = StaticTowerIR(
            "unit_same_floor_snipe",
            cells | {(1, 5, 5)},
            {(1, 2, 0): (1, 3, 0)},
            [
                EventIR(1, (1, 0, 2), "hp", 30, "pot_dead_end"),
                EventIR(2, (1, 5, 5), "monster", (999, 99, 99, 0, False, False, 1), "snipe_same_floor"),
                EventIR(3, (1, 2, 0), "monster", (50, 20, 10, 0, False, False, 1), "boss"),
            ],
            init,
            boss_at=(1, 2, 0),
            exit_at=(1, 3, 0),
            objective="reach_goal",
            cell_hazards={(1, 0, 1): (50, ())},
            snipe_enemies=[(1, 10, False)],
        )
        a_sfs = TowerAnalysis(tower_same_floor_snipe)
        st_sfs = tower_same_floor_snipe.initial
        sv_sfs, _ = a_sfs.zero_hazard_reach(st_sfs.done, st_sfs.at, st_sfs.snipe_pos)
        self.assertFalse(
            s2_should_prune_loss_potion(
                tower_same_floor_snipe, a_sfs, tower_same_floor_snipe.events[0], 0, 1, 50,
                st_sfs.snipe_pos, st_sfs.snipe_pos, no_unlock, (1, 0, 1),
                state=st_sfs, cur_safe_vis=sv_sfs,
            )
        )

        # 2. Cross-hazard room relocation potion (walk_loss=50 >= value=40, but relocates into Boss room!) -> MUST SOLVE
        cells_reloc = {(1, 0, 0), (1, 1, 0), (1, 2, 0), (1, 2, 1), (1, 3, 0), (1, 4, 0), (2, 0, 0)}
        evs_reloc = [
            EventIR(1, (1, 2, 1), "hp", 40, "room2_pot"),
            EventIR(2, (2, 0, 0), "monster", (999, 99, 99, 0, False, False, 1), "snipe_f2"),
            EventIR(3, (1, 3, 0), "monster", (275, 290, 0, 0, True, False, 1), "boss"),
        ]
        init_reloc = IRState(at=(1, 0, 0), hp=300, attack=275, defense=15, ward=0, xp=0, rank=0, keys=(0, 0, 0, 0), done=0)
        t_reloc = StaticTowerIR(
            "unit_cross_hazard_reloc",
            cells_reloc,
            {(1, 3, 0): (1, 4, 0)},
            evs_reloc,
            init_reloc,
            boss_at=(1, 3, 0),
            exit_at=(1, 4, 0),
            objective="reach_goal",
            cell_hazards={(1, 1, 0): (50, ())},
            snipe_enemies=[(1, 10, False)],
        )
        sol_reloc, _ = solve_tower(t_reloc, seconds=2.0, width=50)
        self.assertIsNotNone(sol_reloc)
        self.assertEqual(sol_reloc.state.hp, 15)

        # 3. Non-HP-monotone tower (vamp_add=True) -> NEVER prunes loss potions
        vamp_add_extra = (0.0, 0.0, 0, 0.0, 0, 0.5, True, False, False)
        t_vamp_add = StaticTowerIR(
            "unit_vamp_add_nonmono",
            cells,
            {(1, 2, 0): (1, 3, 0)},
            [
                EventIR(1, (1, 0, 2), "hp", 30, "pot_dead_end"),
                EventIR(2, (2, 0, 0), "monster", (999, 99, 99, 0, False, False, 1), "snipe_other_floor"),
                EventIR(3, (1, 2, 0), "monster", (100, 150, 0, 0, False, False, 1, 0, 0, vamp_add_extra), "boss"),
            ],
            init,
            boss_at=(1, 2, 0),
            exit_at=(1, 3, 0),
            objective="reach_goal",
            cell_hazards={(1, 0, 1): (50, ())},
            snipe_enemies=[(1, 10, False)],
        )
        a_va = TowerAnalysis(t_vamp_add)
        sv_va, _ = a_va.zero_hazard_reach(init.done, init.at, init.snipe_pos)
        self.assertFalse(
            s2_should_prune_loss_potion(
                t_vamp_add, a_va, t_vamp_add.events[0], 0, 1, 50,
                init.snipe_pos, init.snipe_pos, no_unlock, (1, 0, 1),
                state=init, cur_safe_vis=sv_va,
            )
        )

    def test_non_dynamic_s2_state_contacts_matches_need_moves(self):
        from mota.ir import EventIR, StaticTowerIR
        from mota.lightq_sample import State

        cells_nd = {(1, 0, 0), (1, 1, 0), (1, 2, 0), (1, 3, 0)}
        evs_nd = [EventIR(1, (1, 2, 0), "monster", (50, 20, 5, 0, False, False, 1), "boss")]
        t_nd = StaticTowerIR(
            "unit_pure_domain_s2",
            cells_nd,
            {(1, 2, 0): (1, 3, 0)},
            evs_nd,
            State(at=(1, 0, 0), hp=200, attack=30, defense=10, ward=0, xp=0, rank=0, keys=(0, 0, 0, 0), done=0),
            boss_at=(1, 2, 0),
            exit_at=(1, 3, 0),
            cell_hazards={(1, 1, 0): (15, ())},
        )
        self.assertTrue(t_nd.uses_s2_spatial)
        self.assertFalse(t_nd.uses_dynamic_walk)
        sc_false = t_nd.state_contacts(t_nd.initial, need_moves=False)
        sc_true = t_nd.state_contacts(t_nd.initial, need_moves=True)
        self.assertEqual(set(sc_false.keys()), set(sc_true.keys()))
        self.assertEqual(sc_false[0], ((1, 1, 0), 15, ()))

    def test_s2_hp_scale_factors_and_remaining_mult(self):
        from mota.ir import EventIR
        from mota.s2_accel import s2_hp_scale_factors, s2_remaining_hp_mult

        evs = [
            EventIR(0, (1, 0, 0), "scale", (2, 1, 1, 1, 1, 1, 1, 1), "water1"),
            EventIR(1, (1, 1, 0), "scale", (1, 2, 1, 1, 1, 1, 1, 1), "atk_x2"),
            EventIR(2, (1, 2, 0), "scale", (2, 1, 1, 1, 1, 1, 1, 1), "water2"),
        ]
        tower = SimpleNamespace(events=evs)
        factors = s2_hp_scale_factors(tower, 0b111)
        self.assertEqual(factors, ((1, 2.0), (4, 2.0)))
        self.assertEqual(s2_remaining_hp_mult(0, factors), 4.0)
        self.assertEqual(s2_remaining_hp_mult(1, factors), 2.0)
        self.assertEqual(s2_remaining_hp_mult(5, factors), 1.0)

    def test_s2_prescale_hp_terms_and_vamp_bank_balance(self):
        from mota.s2_accel import s2_prescale_hatred_mult, s2_prescale_hp_terms

        # Identity fallback when no HP scale remains
        hp_t0, pot_t0 = s2_prescale_hp_terms(500, 1000, 200.0, 1.0, has_live_vamp=True)
        self.assertAlmostEqual(hp_t0, 500.0)
        self.assertAlmostEqual(pot_t0, 1200.0)
        self.assertAlmostEqual(s2_prescale_hatred_mult(1.0), 1.0)

        # Pre-scale multiplier amplifies HP pool & hatred penalty; live vampire applies mild bank discount
        hp_no_v, pot_no_v = s2_prescale_hp_terms(500, 1000, 200.0, 4.0, has_live_vamp=False, gamma=0.50)
        hp_with_v, pot_with_v = s2_prescale_hp_terms(500, 1000, 200.0, 4.0, has_live_vamp=True, gamma=0.50)
        self.assertAlmostEqual(hp_no_v, 1000.0)
        self.assertAlmostEqual(pot_no_v, 2200.0)
        self.assertLess(hp_with_v, hp_no_v)
        self.assertAlmostEqual(pot_with_v, pot_no_v)
        self.assertAlmostEqual(s2_prescale_hatred_mult(4.0, hat_gamma=0.50), 2.0)

        # In scale_phase, scc_p gets full eff_mult while non-bv unlk_p stays at 0.72
        hp_s, pot_s = s2_prescale_hp_terms(
            500, 1000, 100.0, 4.0, scale_phase=True, has_live_vamp=True, bv_p=600, scc_p=400, gamma=0.50
        )
        self.assertAlmostEqual(hp_s, 1000.0)
        self.assertAlmostEqual(pot_s, 2.0 * 400 + 0.86 * 2.0 * 200 + 0.72 * 400 + 100.0)

    def test_s2_prescale_heuristic_amplifies_loss_and_hatred_only_on_s2(self):
        from dataclasses import replace
        from mota.ir import EventIR, State, StaticTowerIR
        from mota.lightq_sample import Node
        from mota.static_solver import TowerAnalysis, _scale_deferral_heuristic

        cells = {(1, 0, 0), (1, 1, 0), (1, 2, 0), (1, 3, 0), (1, 4, 0)}
        evs = [
            EventIR(0, (1, 1, 0), "hp", 300, "pot"),
            EventIR(1, (1, 2, 0), "scale", (2, 1, 1, 1, 1, 1, 1, 1), "water"),
            EventIR(2, (1, 3, 0), "monster", (100, 30, 5, 0, False, False, 1, 0, 0, (0.0, 0.0, 0, 0.0, 0, 0.1, 0, 1)), "boss"),
        ]
        init = State(at=(1, 0, 0), hp=1000, attack=20, defense=10, ward=0, xp=0, rank=0, keys=(0, 0, 0, 0), done=0)
        t_s2 = StaticTowerIR(
            "unit_s2_prescale",
            cells,
            {(1, 3, 0): (1, 4, 0)},
            evs,
            init,
            boss_at=(1, 3, 0),
            exit_at=(1, 4, 0),
            cell_hazards={(1, 1, 0): (10, ())},
            hatred_step=5,
        )
        self.assertTrue(t_s2.uses_s2_spatial)
        a_s2 = TowerAnalysis(t_s2)
        h_s2 = _scale_deferral_heuristic(a_s2)
        # Before collecting scale (rem_hp_mult=2 -> eff_mult=sqrt(2)), losing 100 HP costs > 130 score
        # (even with 4% vampire-bank discount: sqrt(2) * 0.96 * 100 ~= 135.76)
        st0 = t_s2.initial
        n_base = Node(st0)
        n_loss = Node(replace(st0, hp=900))
        n_hat = Node(replace(st0, hatred=100))
        self.assertGreater(h_s2(n_base, ()) - h_s2(n_loss, ()), 130.0)
        self.assertGreater(h_s2(n_base, ()) - h_s2(n_hat, ()), 130.0)
        # After collecting scale (done & (1<<1)), rem_hp_mult=1 -> losing 100 HP costs 100 score
        n_post = Node(replace(st0, done=2))
        n_post_loss = Node(replace(st0, done=2, hp=900))
        self.assertAlmostEqual(h_s2(n_post, ()) - h_s2(n_post_loss, ()), 100.0, places=3)

    def test_s2_dual_beam_params_and_diverse_anchor_merge(self):
        from mota.s2_accel import s2_dual_beam_params, s2_merge_diverse_anchors

        arm_a, arm_b = s2_dual_beam_params(4.0, key_scarce=True, uses_dynamic_walk=True)
        self.assertAlmostEqual(arm_a["prescale_gamma"], 0.50)
        self.assertAlmostEqual(arm_b["prescale_gamma"], 0.75)
        self.assertGreater(arm_a["atk_mult"], arm_b["atk_mult"])
        self.assertGreater(arm_a["key_weight"], arm_b["key_weight"])

        # Anchor merge should pick across score, net HP pool, and combat stats without duplicates
        n_sc = _mk_entry(200, hatred=200, done=0b1111, atk=30, df=25)[0]
        n_hp = _mk_entry(1500, hatred=50, done=0b1110, atk=28, df=24)[0]
        n_st = _mk_entry(300, hatred=80, done=0b1101, atk=38, df=34)[0]
        analysis = SimpleNamespace(
            is_full_clear=False,
            gem_mask=0b1111,
            unlocked_potions=lambda done, at: 5000 if done == 0b1110 else 1000,
        )
        picked = s2_merge_diverse_anchors(
            ({1: (1e9 + 9000, n_sc)}, {2: (1e9 + 4000, n_hp), 3: (1e9 + 5000, n_st)}),
            analysis,
            hp_scale_prod=4.0,
            limit=3,
        )
        self.assertEqual(len(picked), 3)
        self.assertEqual({n.state.done for n in picked}, {0b1111, 0b1110, 0b1101})

    def test_s2_lns_window_specs_prioritizes_scale_windows(self):
        from mota.ir import EventIR
        from mota.s2_accel import _s2_stat_or_equip_gain, s2_lns_window_specs

        # Small single-stat gems (stat_id=3 gain=1, stat_id=5 gain=2) must NOT be miscounted via stat_id
        self.assertEqual(_s2_stat_or_equip_gain(EventIR(0, (1, 0, 0), "stat", (3, 1), "blue_gem")), 1)
        self.assertEqual(_s2_stat_or_equip_gain(EventIR(0, (1, 0, 0), "stat", (5, 2), "green_gem")), 2)
        self.assertEqual(_s2_stat_or_equip_gain(EventIR(0, (1, 0, 0), "stat", (2, 4), "sword_gem")), 4)
        self.assertEqual(
            _s2_stat_or_equip_gain(EventIR(0, (1, 0, 0), "stat", ((2, 6), (3, 4)), "compound_gem")),
            10,
        )
        self.assertEqual(
            _s2_stat_or_equip_gain(EventIR(0, (1, 0, 0), "equip", (0, 6, 2, 0), "iron_sword")),
            8,
        )

        evs = [
            EventIR(0, (1, 0, 0), "monster", (10, 5, 0, 0, False, False, 1), "m0"),
            EventIR(1, (1, 1, 0), "stat", (3, 1), "small_blue_gem"),
            EventIR(2, (1, 2, 0), "scale", (2, 1, 1, 1, 1, 1, 1, 1), "water"),
            EventIR(3, (1, 3, 0), "stat", ((2, 4), (3, 2)), "compound_sword"),
            EventIR(4, (1, 4, 0), "monster", (50, 20, 5, 0, False, False, 1), "boss"),
        ]
        tower = SimpleNamespace(events=evs)
        analysis = SimpleNamespace(boss_index=4, scale_mask=(1 << 2))
        chain = [
            SimpleNamespace(event=None, state=SimpleNamespace(hp=100, done=0)),
            SimpleNamespace(event=0, state=SimpleNamespace(hp=90, done=1)),
            SimpleNamespace(event=1, state=SimpleNamespace(hp=90, done=3)),
            SimpleNamespace(event=2, state=SimpleNamespace(hp=180, done=7)),
            SimpleNamespace(event=3, state=SimpleNamespace(hp=180, done=15)),
            SimpleNamespace(event=4, state=SimpleNamespace(hp=140, done=31)),
        ]
        wins = s2_lns_window_specs(chain, tower, analysis, win_size=6, stride=2)
        self.assertTrue(len(wins) >= 1)
        # First window must bracket the scale event at index 3
        self.assertTrue(wins[0][0] < 3 <= wins[0][1])

        # Verify small (3, 1) and (5, 2) gems alone do not create spurious big-stat work_indices
        evs_small = [
            EventIR(0, (1, 0, 0), "stat", (3, 1), "b1"),
            EventIR(1, (1, 1, 0), "stat", (5, 2), "g1"),
            EventIR(2, (1, 2, 0), "stat", ((2, 1), (3, 1)), "c_small"),
            EventIR(3, (1, 3, 0), "stat", (3, 1), "b2"),
            EventIR(4, (1, 4, 0), "monster", (50, 20, 5, 0, False, False, 1), "boss"),
        ]
        chain_small = [
            SimpleNamespace(event=None, state=SimpleNamespace(hp=100, done=0)),
            SimpleNamespace(event=0, state=SimpleNamespace(hp=100, done=1)),
            SimpleNamespace(event=1, state=SimpleNamespace(hp=100, done=3)),
            SimpleNamespace(event=2, state=SimpleNamespace(hp=100, done=7)),
            SimpleNamespace(event=3, state=SimpleNamespace(hp=100, done=15)),
            SimpleNamespace(event=4, state=SimpleNamespace(hp=60, done=31)),
        ]
        self.assertEqual(
            s2_lns_window_specs(
                chain_small,
                SimpleNamespace(events=evs_small),
                SimpleNamespace(boss_index=4, scale_mask=0),
                win_size=4,
                stride=1,
            ),
            [],
        )

    def test_s2_lns_compound_and_single_stat_end_to_end(self):
        from time import perf_counter
        from mota.ir import EventIR, IRState, StaticTowerIR
        from mota.static_solver import TowerAnalysis, lns_optimize, solve_tower

        cells = {(1, x, 0) for x in range(8)}
        evs = [
            EventIR(0, (1, 1, 0), "hp", 100, "pot"),
            EventIR(1, (1, 2, 0), "stat", (3, 1), "small_blue_gem"),
            EventIR(2, (1, 3, 0), "stat", (5, 2), "small_green_gem"),
            EventIR(3, (1, 4, 0), "stat", ((2, 6), (3, 4)), "compound_gem"),
            EventIR(4, (1, 5, 0), "scale", (2, 1, 1, 1, 1, 1, 1, 1), "water"),
            EventIR(5, (1, 6, 0), "monster", (50, 20, 5, 0, False, False, 1), "boss"),
        ]
        tower = StaticTowerIR(
            "s2_lns_compound_stat_e2e",
            cells,
            {(1, 6, 0): (1, 7, 0)},
            evs,
            IRState(
                at=(1, 0, 0), hp=200, attack=20, defense=10, ward=0,
                xp=0, rank=0, keys=(0, 0, 0, 0), done=0,
            ),
            boss_at=(1, 6, 0),
            exit_at=(1, 7, 0),
            objective="reach_goal",
            cell_hazards={(1, 1, 0): (10, ())},
        )
        sol, _ = solve_tower(tower, seconds=3.0, width=40)
        self.assertIsNotNone(sol)
        analysis = TowerAnalysis(tower)
        improved = lns_optimize(tower, analysis, sol, perf_counter() + 0.8, width=20)
        self.assertGreaterEqual(improved.state.hp, sol.state.hp)
        recs = tower.unpack_route(improved)
        final_st, _, lowest_hp = tower.verify_records(recs, require_economy=True)
        self.assertEqual(final_st.hp, improved.state.hp)
        self.assertGreater(lowest_hp, 0)


if __name__ == "__main__":
    unittest.main()

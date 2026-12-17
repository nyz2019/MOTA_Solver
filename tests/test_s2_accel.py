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
        expected = 12 if HAS_S2_C_KERNEL else 10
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
        tower = SimpleNamespace(required=0)
        analysis = SimpleNamespace(prereq_sources=0, dest_event_mask=0)
        ev_hp = SimpleNamespace(kind="hp", value=200)
        ev_stat = SimpleNamespace(kind="stat", value=(2, 1))
        no_unlock = lambda idx, ebit, orig, wl, sn: False
        does_unlock = lambda idx, ebit, orig, wl, sn: True
        # Pure HP-losing, non-unlocking, no snipe move -> pruned
        self.assertTrue(
            s2_should_prune_loss_potion(tower, analysis, ev_hp, 3, 1 << 3, 250, (), (), no_unlock, (1, 0, 0))
        )
        # Net HP positive -> kept
        self.assertFalse(
            s2_should_prune_loss_potion(tower, analysis, ev_hp, 3, 1 << 3, 150, (), (), no_unlock, (1, 0, 0))
        )
        # Unlocks new region -> kept
        self.assertFalse(
            s2_should_prune_loss_potion(tower, analysis, ev_hp, 3, 1 << 3, 250, (), (), does_unlock, (1, 0, 0))
        )
        # Moves a snipe monster -> kept
        self.assertFalse(
            s2_should_prune_loss_potion(tower, analysis, ev_hp, 3, 1 << 3, 250, ((5, 1, 2),), ((5, 1, 1),), no_unlock, (1, 0, 0))
        )
        # Non-hp event -> kept
        self.assertFalse(
            s2_should_prune_loss_potion(tower, analysis, ev_stat, 3, 1 << 3, 250, (), (), no_unlock, (1, 0, 0))
        )


if __name__ == "__main__":
    unittest.main()

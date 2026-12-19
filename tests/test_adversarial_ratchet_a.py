"""Adversarial ratchet unit tests for Track A search polish (mota.lns_polish).

All behavioral tests construct real StaticTowerIR instances and verify every
produced route with unpack_route + verify_records(require_economy=True).
"""

from pathlib import Path
from time import perf_counter
import unittest

from mota.ir import EventIR, IRState, ShopIR, ShopOption, StaticTowerIR
from mota.lns_polish import (
    battle_choice_polish,
    cross_milestone_polish,
    exact_window_reorder,
    scarce_tool_polish,
    windowed_exact_polish,
)
from mota.static_solver import (
    DynamicHeuristic,
    Node,
    TowerAnalysis,
    _shop_exchange_priority,
    bucketed_beam_search,
    solve_tower,
)


def _step_resolve(tower, cur, ev_idx, *, choice_idx=None, bomb=False):
    contacts, _, dist = tower.reach_with_costs(cur.state.done, cur.state.at)
    origin, _ = contacts[ev_idx]
    wloss = dist[origin]
    if bomb:
        nxt = tower.resolve_bomb(cur.state, ev_idx, origin, walk_loss=wloss)
        assert nxt is not None, f"bomb resolve failed on ev={ev_idx}"
        return Node(nxt, cur, ("bomb", ev_idx))
    nxt = tower.resolve(cur.state, ev_idx, origin, walk_loss=wloss, choice_idx=choice_idx)
    assert nxt is not None, f"resolve failed on ev={ev_idx} choice={choice_idx}"
    ev = ("battle_choice", ev_idx, choice_idx) if choice_idx is not None else ev_idx
    return Node(nxt, cur, ev)


class TestAdversarialRatchetA(unittest.TestCase):
    def test_exact_window_reorder_improves_suboptimal_order(self):
        # Room with 4 pre-boss events: 3 monsters (ev=1,2,3) and a +4 ATK gem (ev=0), plus boss (ev=4).
        # Fighting monsters before picking up AtkGem takes more damage than AtkGem -> monsters.
        cells = {(1, x, y) for x in range(8) for y in (0, 1)}
        events = [
            EventIR(1, (1, 1, 0), "stat", (2, 4), "AtkGem"),
            EventIR(2, (1, 2, 0), "monster", (40, 20, 5, 0, 0, False, 1), "Guard1"),
            EventIR(3, (1, 3, 0), "monster", (30, 18, 5, 0, 0, False, 1), "Guard2"),
            EventIR(4, (1, 4, 0), "monster", (30, 18, 5, 0, 0, False, 1), "Guard3"),
            EventIR(5, (1, 5, 0), "monster", (30, 18, 5, 0, 0, False, 1), "Guard4"),
            EventIR(6, (1, 7, 0), "monster", (10, 10, 5, 0, 0, False, 1), "Boss"),
        ]
        init = IRState((1, 0, 0), 600, 10, 5, 0, 0, 0, (0, 0, 0, 0), 0)
        tower = StaticTowerIR(
            "syn_exact_window", cells, {}, events, init, (1, 7, 0), (1, 7, 0), objective="reach_goal"
        )
        analysis = TowerAnalysis(tower)

        # Build suboptimal route: fight Guards (1, 2, 3, 4) BEFORE AtkGem (0), then Boss (5)
        cur = Node(tower.initial)
        cur = _step_resolve(tower, cur, 1)
        cur = _step_resolve(tower, cur, 2)
        cur = _step_resolve(tower, cur, 3)
        cur = _step_resolve(tower, cur, 4)
        cur = _step_resolve(tower, cur, 0)
        pre_boss_done = cur.state.done
        _, pre_comp = analysis.neighborhood(pre_boss_done, cur.state.at)
        sub_hp_pre = cur.state.hp
        cur = _step_resolve(tower, cur, 5)
        sub_final_hp = cur.state.hp

        # Exact window reorder on pre-boss events must find gem -> Guard
        opt_pre = exact_window_reorder(
            tower, analysis, tower.initial, pre_boss_done, pre_comp,
            deadline=perf_counter() + 2.0,
        )
        self.assertIsNotNone(opt_pre)
        self.assertGreater(opt_pre.state.hp, sub_hp_pre)

        opt_full = windowed_exact_polish(
            tower, analysis, cur, deadline=perf_counter() + 2.0, width=50
        )
        self.assertGreater(opt_full.state.hp, sub_final_hp)
        recs = tower.unpack_route(opt_full)
        fin, _, low = tower.verify_records(recs, require_economy=True)
        self.assertEqual(fin.hp, opt_full.state.hp)
        self.assertGreater(low, 0)

    def test_battle_choice_polish_preserves_wands_and_raises_hp(self):
        # Corridor with a battle_choice monster (choice 0: +1 DEF, choice 1: +8 ATK)
        # followed by a high-HP low-ATK monster and boss, with win_wand_bonus >> wand_heal.
        cells = {(1, x, 0) for x in range(5)}
        events = [
            EventIR(1, (1, 1, 0), "monster", (10, 10, 5, 0, 0, False, 1), "Trainer"),
            EventIR(2, (1, 2, 0), "monster", (120, 22, 5, 0, 0, False, 1), "Tank"),
            EventIR(3, (1, 4, 0), "monster", (20, 12, 5, 0, 0, False, 1), "Boss"),
        ]
        init = IRState((1, 0, 0), 200, 10, 5, 0, 0, 0, (0, 0, 0, 0), 0, wands=5)
        tower = StaticTowerIR(
            "syn_choice_wand",
            cells,
            {},
            events,
            init,
            (1, 4, 0),
            (1, 4, 0),
            objective="reach_goal",
            wand_heal=100,
            win_wand_bonus=10000,
            battle_choices={(1, 1, 0): ((0, 0, 1, 0), (0, 8, 0, 0))},
        )
        analysis = TowerAnalysis(tower)

        # Suboptimal choice 0 (+1 DEF): Tank deals huge damage and burns wands
        cur = Node(tower.initial)
        cur = _step_resolve(tower, cur, 0, choice_idx=0)
        # Need wand heal to survive Tank
        ws = tower.resolve_wand(cur.state, 2)
        self.assertIsNotNone(ws)
        cur = Node(ws, cur, ("use_wand", 2))
        cur = _step_resolve(tower, cur, 1)
        cur = _step_resolve(tower, cur, 2)
        sub_hp = cur.state.hp

        polished = battle_choice_polish(tower, analysis, cur, deadline=perf_counter() + 2.0)
        self.assertGreater(polished.state.hp, sub_hp)
        self.assertGreater(polished.state.wands, cur.state.wands)
        recs = tower.unpack_route(polished)
        fin, _, low = tower.verify_records(recs, require_economy=True)
        self.assertEqual(fin.hp, polished.state.hp)
        self.assertGreater(low, 0)

    def test_scarce_bomb_relocation_moves_bomb_to_costlier_monster(self):
        # Corridor: weak monster (ev=0, 15 dmg) -> strong monster (ev=1, 200 dmg) -> boss (ev=2).
        # Starting with 1 bomb: bombing ev=0 wastes it; relocating to ev=1 saves ~185 HP.
        cells = {(1, x, 0) for x in range(5)}
        events = [
            EventIR(1, (1, 1, 0), "monster", (15, 20, 5, 0, 0, False, 1), "Weak"),
            EventIR(2, (1, 2, 0), "monster", (60, 45, 5, 0, 0, False, 1), "Strong"),
            EventIR(3, (1, 4, 0), "monster", (10, 10, 5, 0, 0, False, 1), "Boss"),
        ]
        init = IRState((1, 0, 0), 400, 15, 5, 0, 0, 0, (0, 0, 0, 0), 0, bombs=1)
        tower = StaticTowerIR(
            "syn_bomb_swap",
            cells,
            {},
            events,
            init,
            (1, 4, 0),
            (1, 4, 0),
            objective="reach_goal",
            bombable_events=[(1, 1, 0), (1, 2, 0)],
        )
        analysis = TowerAnalysis(tower)

        # Suboptimal route: bomb Weak (ev=0), fight Strong (ev=1), fight Boss (ev=2)
        cur = Node(tower.initial)
        cur = _step_resolve(tower, cur, 0, bomb=True)
        cur = _step_resolve(tower, cur, 1)
        cur = _step_resolve(tower, cur, 2)
        sub_hp = cur.state.hp

        polished = scarce_tool_polish(tower, analysis, cur, deadline=perf_counter() + 2.0)
        self.assertGreater(polished.state.hp, sub_hp)
        recs = tower.unpack_route(polished)
        fin, _, low = tower.verify_records(recs, require_economy=True)
        self.assertEqual(fin.hp, polished.state.hp)
        self.assertGreater(low, 0)

    def test_cross_milestone_polish_switches_optional_door_subset(self):
        # Hub with 1 yellow key and 2 optional yellow doors:
        # Door A (ev=0) guards +10 HP potion (ev=1)
        # Door B (ev=2) guards +120 HP potion (ev=3)
        # Boss (ev=4) is directly reachable from hub.
        cells = {
            (1, 0, 0), (1, 1, 0), (1, 2, 0),  # Hub -> Door A -> Pot10
            (1, 0, 1), (1, 0, 2),             # Hub -> Door B -> Pot120
            (1, 1, 1), (1, 2, 1),             # Hub -> Boss
        }
        events = [
            EventIR(1, (1, 1, 0), "door", 0, "DoorA"),
            EventIR(2, (1, 2, 0), "hp", 10, "Pot10"),
            EventIR(3, (1, 0, 1), "door", 0, "DoorB"),
            EventIR(4, (1, 0, 2), "hp", 120, "Pot120"),
            EventIR(5, (1, 2, 1), "monster", (20, 20, 5, 0, 0, False, 1), "Boss"),
        ]
        init = IRState((1, 0, 0), 100, 15, 5, 0, 0, 0, (1, 0, 0, 0), 0)
        tower = StaticTowerIR(
            "syn_opt_door_swap", cells, {}, events, init, (1, 2, 1), (1, 2, 1), objective="reach_goal"
        )
        analysis = TowerAnalysis(tower)
        heur = DynamicHeuristic(analysis, gamma=1.2, key_scale=0.5, dyn_sort=True)

        # Suboptimal route: open Door A -> Pot10 -> Boss
        cur = Node(tower.initial)
        cur = _step_resolve(tower, cur, 0)
        cur = _step_resolve(tower, cur, 1)
        cur = _step_resolve(tower, cur, 4)
        sub_hp = cur.state.hp

        polished = cross_milestone_polish(
            tower, analysis, cur, heur, deadline=perf_counter() + 2.0, width=50
        )
        self.assertGreater(polished.state.hp, sub_hp)
        recs = tower.unpack_route(polished)
        fin, _, low = tower.verify_records(recs, require_economy=True)
        self.assertEqual(fin.hp, polished.state.hp)
        self.assertGreater(low, 0)

    def test_s2_prescale_harvest_and_decoupled_anchors(self):
        """Wave 2(a): Harvesting safe potions before double x2 holy water unlocks high-HP boss clear."""
        from mota.s2_accel import (
            s2_decoupled_scale_anchors,
            s2_harvest_prescale_potions,
            s2_prescale_defer_polish,
            s2_prescale_hp_terms,
        )

        # Verify exact conservation at gamma=1.0: drinking x2 prematurely must not beat keeping potions
        hp_pre, pot_pre = s2_prescale_hp_terms(
            500, 1000, 0, 4.0, scale_phase=True, bv_p=1000, scc_p=1000, gamma=1.0
        )
        hp_post, pot_post = s2_prescale_hp_terms(
            1000, 1000, 0, 2.0, scale_phase=True, bv_p=1000, scc_p=1000, gamma=1.0
        )
        self.assertGreater(hp_pre + pot_pre, hp_post + pot_post)

        # Build real S2 StaticTowerIR with 2 potions (+300 each), 2 x2 HP scales, and boss needing >2000 HP
        # Start (1,0,0) with 100 HP.
        # Potions at (1,1,0) and (1,0,1) (+300 each).
        # Scales at (1,2,0) and (1,3,0) (x2 HP each).
        # Boss at (1,4,0): hp=40, atk=250, def=0 -> hero atk=10 takes 3 hits * (250-0) = 750? Make boss loss = 2100:
        # Boss (40, 700, 0) -> 4 hits by hero (atk=10), 3 enemy hits * 700 = 2100 loss!
        # If scales taken before potions: 100*4 + 600 = 1000 < 2100 (DEAD).
        # If potions harvested before scales: (100+600)*4 = 2800 > 2100 -> 700 HP clear!
        cells = {(1, x, y) for x in range(5) for y in (0, 1)}
        events = (
            EventIR(1, (1, 0, 1), "hp", 300, "Pot1"),
            EventIR(2, (1, 1, 1), "hp", 300, "Pot2"),
            EventIR(3, (1, 2, 0), "scale", (2, 1, 1, 1, 1, 1, 1, 1), "HolyWater1"),
            EventIR(4, (1, 3, 0), "scale", (2, 1, 1, 1, 1, 1, 1, 1), "HolyWater2"),
            EventIR(5, (1, 4, 0), "monster", (40, 700, 0, 0, 0, False, 1, 0, 0), "Boss"),
        )
        init = IRState((1, 0, 0), 100, 10, 0, 0, 0, 0, (0, 0, 0, 0), 0)
        tower = StaticTowerIR(
            "ratchet_s2_double_holy_water",
            cells,
            {},
            list(events),
            init,
            (1, 4, 0),
            (1, 4, 0),
            objective="reach_goal",
        )
        analysis = TowerAnalysis(tower)
        root = Node(tower.initial)

        # Direct harvest should collect both +300 HP potions -> 700 HP
        harv = s2_harvest_prescale_potions(tower, analysis, root)
        self.assertEqual(harv.state.hp, 700)

        # Decoupled anchors should include chained 2800 HP post-scale seed
        dec = s2_decoupled_scale_anchors(tower, analysis, [root])
        self.assertTrue(any(n.state.hp == 2800 for n in dec))

        # Premature scale chain (scale1 -> pot1 -> pot2) should be improved by s2_prescale_defer_polish
        c0 = root
        for ev_i in (2, 0, 1):
            contacts, _, dist = tower.reach_with_costs(c0.state.done, c0.state.at)
            orig, _ = contacts[ev_i]
            nxt = tower.resolve(c0.state, ev_i, orig, walk_loss=dist[orig])
            self.assertIsNotNone(nxt)
            c0 = Node(nxt, c0, ev_i)
        # Before polish: 100*2 + 600 = 800; after polish: (100+600)*2 = 1400
        self.assertEqual(c0.state.hp, 800)
        pol = s2_prescale_defer_polish(tower, analysis, c0)
        self.assertEqual(pol.state.hp, 1400)

        # End-to-end solve_tower must clear with 700 HP and pass verify_records
        sol, _meta = solve_tower(tower, seconds=3.0)
        self.assertIsNotNone(sol)
        self.assertEqual(sol.state.hp, 700)
        recs = tower.unpack_route(sol)
        fin, _, low = tower.verify_records(recs, require_economy=True)
        self.assertEqual(fin.hp, 700)
        self.assertGreater(low, 0)

    def test_shop_sequence_polish_liquidation_scale_defer_and_stat_to_hp(self):
        """Wave 2(b): Cross-shop polish liquidates surplus keys/gold before one-way boss, swaps excess DEF->HP, and defers pure-HP scale."""
        from mota.ir import ShopIR, ShopOption
        from mota.lns_polish import shop_sequence_polish

        # Floor 1: start (1,0,0), shop (1,1,0) & key-sell (1,0,1), pure-HP x2 scale (1,2,0), one-way portal (1,3,0)->(2,0,0)
        # Floor 2 (one-way, no shops): boss (2,1,0) (hp=20, atk=10, def=0 -> 0 dmg if def>=10)
        cells = {(1, x, y) for x in range(4) for y in (0, 1)} | {(2, 0, 0), (2, 1, 0)}
        portals = {(1, 3, 0): (2, 0, 0)}
        events = (
            EventIR(1, (1, 2, 0), "scale", (2, 1, 1, 1, 1, 1, 1, 1), "HolyWater"),
            EventIR(2, (2, 1, 0), "monster", (20, 10, 0, 0, 0, False, 1, 0, 0), "Boss"),
        )
        shops = (
            ShopIR(
                100,
                (1, 1, 1),
                "GoldShop",
                "gold",
                ("fixed",),
                -1,
                (
                    ShopOption("+200HP", 20, hp=200),
                    ShopOption("+5DEF", 20, defense=5),
                    ShopOption("+5ATK", 20, attack=5),
                ),
                remote=False,
            ),
            ShopIR(
                101,
                (1, 0, 1),
                "KeyBuyer",
                "gold",
                ("fixed",),
                -1,
                (ShopOption("SellYKey", -20, keys=((0, -1),)),),
                remote=False,
            ),
        )
        # Initial: 100 HP, 10 ATK, 10 DEF (already 0 dmg vs boss!), 40 Gold, 2 Yellow Keys
        init = IRState((1, 0, 0), 100, 10, 10, 0, 0, 0, (2, 0, 0, 0), 0, gold=40, shop_counts=())
        tower = StaticTowerIR(
            "ratchet_shop_oneway_polish",
            cells,
            portals,
            list(events),
            init,
            (2, 1, 0),
            (2, 1, 0),
            objective="reach_goal",
            shops=shops,
        )
        analysis = TowerAnalysis(tower)

        # Build a suboptimal route: drink HolyWater early (100->200), buy excess +5DEF (20G), leave 20G+2keys unspent, fight Boss -> 200 HP
        cur = Node(tower.initial)
        # Step 1: HolyWater (ev 0)
        cs, _ = tower.reach(cur.state.done, cur.state.at)
        cur = Node(tower.resolve(cur.state, 0, cs[0][0]), cur, 0)
        # Step 2: Buy +5DEF at shop 0 opt 1
        vis, _, _ = analysis.init_reach(cur.state.done, cur.state.at)
        orig = analysis.pick_shop_origin(vis, 0, cur.state.at)
        cur = Node(tower.resolve_shop(cur.state, 0, 1, orig), cur, ("shop", 0, 1))
        # Step 3: Boss (ev 1) on one-way floor 2
        cs, _ = tower.reach(cur.state.done, cur.state.at)
        cur = Node(tower.resolve(cur.state, 1, cs[1][0]), cur, 1)
        self.assertEqual(cur.state.hp, 200)

        polished = shop_sequence_polish(tower, analysis, cur, perf_counter() + 2.0)
        # Optimal: sell 2 keys (+40G -> 80G), drop excess DEF (+20G already in 80G), buy 4x +200HP (+800 -> 900 HP),
        # defer HolyWater x2 -> 1800 HP, beat boss -> 1800 HP!
        self.assertEqual(polished.state.hp, 1800)
        recs = tower.unpack_route(polished)
        fin, _, low = tower.verify_records(recs, require_economy=True)
        self.assertEqual(fin.hp, 1800)
        self.assertGreater(low, 0)

    def test_shop_sequence_polish_respects_cell_hazards_walk_loss(self):
        """Critic Wave 2 ratchet: shop_sequence_polish & solve_tower must deduct cell_hazards walk_loss."""
        from mota.ir import ShopIR, ShopOption
        from mota.lns_polish import shop_sequence_polish
        from mota.static_solver import Node, solve_tower

        # Start(1,0,0) -> GoldShop(1,0,1) | (1,1,0) lava(20 dmg) -> Boss(1,2,0)
        cells = {(1, 0, 0), (1, 0, 1), (1, 1, 0), (1, 2, 0)}
        events = [
            EventIR(1, (1, 2, 0), "monster", (20, 10, 0, 0, 0, False, 1), "Boss"),
        ]
        shops = (
            ShopIR(
                100,
                (1, 0, 1),
                "GoldShop",
                "gold",
                ("fixed",),
                -1,
                (
                    ShopOption("+50HP", 20, hp=50),
                    ShopOption("+2ATK", 20, attack=2),
                ),
                remote=False,
            ),
        )
        init = IRState((1, 0, 0), 100, 10, 5, 0, 0, 0, (0, 0, 0, 0), 0, gold=40, shop_counts=())
        tower = StaticTowerIR(
            "ratchet_shop_hazard",
            cells,
            {},
            events,
            init,
            (1, 2, 0),
            (1, 2, 0),
            objective="reach_goal",
            shops=shops,
            cell_hazards={(1, 1, 0): (20, ())},
        )
        analysis = TowerAnalysis(tower)

        # Initial valid route: walk across lava (20 dmg) + beat Boss (5 dmg) -> 75 HP, 40G unspent
        cur = Node(tower.initial)
        contacts, _, dist = tower.reach_with_costs(cur.state.done, cur.state.at)
        orig, _ = contacts[0]
        wloss = dist[orig]
        self.assertEqual(wloss, 20)
        cur = Node(tower.resolve(cur.state, 0, orig, walk_loss=wloss), cur, 0)
        recs0 = tower.unpack_route(cur)
        fin0, _, low0 = tower.verify_records(recs0, require_economy=True)
        self.assertEqual(fin0.hp, cur.state.hp)
        self.assertEqual(fin0.hp, 75)
        self.assertGreater(low0, 0)

        polished = shop_sequence_polish(tower, analysis, cur, perf_counter() + 2.0)
        recs_p = tower.unpack_route(polished)
        fin_p, _, low_p = tower.verify_records(recs_p, require_economy=True)
        # Buy 2x +50HP (+100 -> 200), walk lava (-20 -> 180), Boss (-5 -> 175)
        self.assertEqual(polished.state.hp, fin_p.hp)
        self.assertEqual(fin_p.hp, 175)
        self.assertGreater(low_p, 0)

        sol, _ = solve_tower(tower, seconds=2.0)
        self.assertIsNotNone(sol)
        recs_s = tower.unpack_route(sol)
        fin_s, _, low_s = tower.verify_records(recs_s, require_economy=True)
        self.assertEqual(sol.state.hp, fin_s.hp)
        self.assertEqual(fin_s.hp, 175)
        self.assertGreater(low_s, 0)

    def test_windowed_exact_polish_nondynamic_s2_full_width_and_window(self):
        """Critic Wave 2 Fix ratchet: non-dynamic S2 towers must use full width & wide windows in Pass 2."""
        from mota.lns_polish import windowed_exact_polish
        from mota.static_solver import Node

        # Build a real non-dynamic S2 tower (cell_hazards -> uses_s2_spatial=True, uses_dynamic_walk=False)
        # with 16 work events (> _EXACT_MAX_WINDOW_EVENTS=14) so Pass 2 wide sliding window must optimize it.
        cells = {(1, 0, x) for x in range(18)} | {(1, 1, 0), (1, 2, 0)}
        events = []
        # 15 monsters on row 0 (cols 1..15), each takes 20 dmg at ATK=10, 0 dmg at ATK=15
        for i in range(15):
            events.append(EventIR(i + 1, (1, 0, i + 1), "monster", (15, 20, 0, 0, 0, False, 1), f"M{i}"))
        # ATK +5 gem on (1, 2, 0) behind 5-dmg lava cell (1, 1, 0)
        events.append(EventIR(100, (1, 2, 0), "stat", (2, 5), "AtkGem"))
        # Goal boss on (1, 0, 17)
        events.append(EventIR(200, (1, 0, 17), "monster", (10, 10, 0, 0, 0, False, 1), "Boss"))
        init = IRState((1, 0, 0), 500, 10, 0, 0, 0, 0, (0, 0, 0, 0), 0)
        tower = StaticTowerIR(
            "ratchet_nondyn_s2_wide_window",
            cells,
            {},
            events,
            init,
            (1, 0, 17),
            (1, 0, 17),
            objective="reach_goal",
            cell_hazards={(1, 1, 0): (5, ())},
        )
        analysis = TowerAnalysis(tower)
        self.assertTrue(analysis.uses_s2_spatial)
        self.assertFalse(tower.uses_dynamic_walk)

        # Suboptimal route: fight all 15 monsters first (300 dmg), grab AtkGem (+5 lava), walk back (+5 lava), Boss (0) -> 190 HP
        cur = Node(tower.initial)
        for ev_idx in list(range(15)) + [15, 16]:
            contacts, _, dist = tower.reach_with_costs(cur.state.done, cur.state.at)
            orig, _ = contacts[ev_idx]
            wloss = dist[orig]
            nxt = tower.resolve(cur.state, ev_idx, orig, walk_loss=wloss)
            self.assertIsNotNone(nxt)
            cur = Node(nxt, cur, ev_idx)
        self.assertEqual(cur.state.hp, 195)

        polished = windowed_exact_polish(tower, analysis, cur, perf_counter() + 2.0, width=200)
        recs = tower.unpack_route(polished)
        fin, _, low = tower.verify_records(recs, require_economy=True)
        # Wide window moves AtkGem ahead of the 15 monsters -> saves ~300 HP (490 HP vs 195 HP)
        self.assertEqual(polished.state.hp, fin.hp)
        self.assertGreater(fin.hp, 400)
        self.assertGreater(low, 0)

    def test_boss_blocked_releases_hp_pocket_and_solves(self):
        """Wave 1 ratchet: when Boss is reachable & breakable but unaffordable,
        deferred hp_pocket potions must be released so the hero can heal and win."""
        # Start at (1,0,0), HP=100, ATK=20, DEF=0.
        # Side pocket behind door (ev=0) holds a +120 HP potion (ev=1); key (ev=2) is free.
        # Boss at (1,0,2) has (HP=60, ATK=150, DEF=0) -> 2 hits (loss=150 > 100), so hero MUST
        # open the hp_pocket door to heal to 220 HP before fighting Boss.
        cells = {
            (1, 0, 0),
            (1, 1, 0),  # key
            (1, 0, 1),  # corridor to boss
            (1, 0, 2),  # boss
            (1, -1, 0),  # door guarding hp pocket
            (1, -2, 0),  # +120 hp potion
        }
        events = [
            EventIR(1, (1, -1, 0), "door", 0, "YellowDoor"),
            EventIR(2, (1, -2, 0), "hp", 250, "BigPotion"),
            EventIR(3, (1, 1, 0), "key", 0, "YellowKey"),
            EventIR(4, (1, 0, 2), "monster", (60, 150, 0, 0, 0, False, 1), "Boss"),
        ]
        init = IRState((1, 0, 0), 100, 20, 0, 0, 0, 0, (0, 0, 0, 0), 0)
        tower = StaticTowerIR(
            "ratchet_boss_blocked_hp_pocket",
            cells,
            {},
            events,
            init,
            (1, 0, 2),
            (1, 0, 2),
            objective="reach_goal",
        )
        an = TowerAnalysis(tower)
        h = DynamicHeuristic(an, 1.0, 1.0, 0.5)
        sol, _, _ = bucketed_beam_search(tower, an, 64, an.door_indices, h, lazy_hp=True)
        self.assertIsNotNone(sol)
        recs = tower.unpack_route(sol)
        fin, _, low = tower.verify_records(recs, require_economy=True)
        self.assertEqual(fin.hp, sol.state.hp)
        self.assertEqual(fin.hp, 50)
        self.assertGreater(low, 0)

    def test_buyable_key_gold_floor_prevents_shop_deadlock(self):
        """Wave 1 ratchet: when a mandatory door color has no remaining map keys
        and must be bought at a gold key shop, stat/HP buys must not spend below
        the required key gold floor."""
        cells = {(1, 0, 0), (1, -1, 0), (1, 1, 0), (1, 0, 1), (1, 0, 2)}
        events = [
            EventIR(1, (1, 0, 1), "door", 0, "MandatoryYellowDoor"),
            EventIR(2, (1, 0, 2), "goal", 1, "Exit"),
        ]
        shops = (
            ShopIR(
                1,
                (1, -1, 0),
                "StatShop",
                "gold",
                ("linear", 20, 0),
                0,
                (
                    ShopOption("+5 ATK", None, attack=5),
                    ShopOption("+500 HP", None, hp=500),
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
        # Hero has 30G: buying +5 ATK (20G) would leave 10G < 30G and deadlock on the mandatory door.
        init = IRState(
            (1, 0, 0), 100, 10, 10, 0, 0, 0, (0, 0, 0, 0), 0, gold=30, shop_counts=(0, 0)
        )
        tower = StaticTowerIR(
            "ratchet_buyable_key_gold_floor",
            cells,
            {},
            events,
            init,
            (1, 0, 2),
            (1, 0, 2),
            shops=shops,
            objective="reach_goal",
        )
        an = TowerAnalysis(tower)
        self.assertEqual(an.min_gold_key_price[0], 30)
        self.assertIn(0, an.buyable_gold_key_colors)
        h = _shop_exchange_priority(an, 2.0, 2.0, 0.5)
        sol, _, _ = bucketed_beam_search(
            tower, an, 16, an.door_indices, h, enable_macros=False, lazy_hp=True
        )
        self.assertIsNotNone(sol)
        recs = tower.unpack_route(sol)
        fin, _, low = tower.verify_records(recs, require_economy=True)
        self.assertEqual(fin.hp, sol.state.hp)
        self.assertGreater(low, 0)

    def test_gold_floor_excludes_multicolor_key_bundle_no_overprune(self):
        """Wave 1 Critic Fix ratchet (Blocker 3.1): multi-color key bundle shop option
        must not double-count gold cost across colors and prune solvable routes."""
        cells = {(1, 0, 0), (1, 1, 0), (1, 0, 1), (1, 0, 2), (1, 0, 3)}
        events = [
            EventIR(1, (1, 0, 1), "door", 0, "MandY"),
            EventIR(2, (1, 0, 2), "door", 1, "MandB"),
            EventIR(3, (1, 0, 3), "goal", 1, "Exit"),
        ]
        shops = (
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
        init = IRState(
            (1, 0, 0), 100, 10, 10, 0, 0, 0, (0, 0, 0, 0), 0, gold=30, shop_counts=(0,)
        )
        tower = StaticTowerIR(
            "ratchet_bundle_key_gold_floor",
            cells,
            {},
            events,
            init,
            (1, 0, 3),
            (1, 0, 3),
            shops=shops,
            objective="reach_goal",
        )
        an = TowerAnalysis(tower)
        self.assertEqual(an.buyable_gold_key_colors, ())
        self.assertEqual(an.min_buyable_key_gold(init), 0)
        self.assertTrue(an.gold_feasible_for_keys(init))
        h = _shop_exchange_priority(an, 1.8, 2.0, 0.5)
        sol, _, _ = bucketed_beam_search(
            tower, an, 32, an.door_indices, h, enable_macros=False, lazy_hp=True
        )
        self.assertIsNotNone(sol)
        recs = tower.unpack_route(sol)
        fin, _, low = tower.verify_records(recs, require_economy=True)
        self.assertEqual(fin.hp, 100)
        self.assertEqual(fin.hp, sol.state.hp)
        self.assertGreater(low, 0)

    def test_gold_floor_excludes_negative_gold_shop_and_negative_slope(self):
        """Wave 1 Critic Fix ratchet (Blocker 3.2): gold-generating shops (price < 0)
        and decreasing-price gold shops must disable buyable_gold_key_colors."""
        cells = {(1, 0, 0), (1, -1, 0), (1, 1, 0), (1, 0, 1), (1, 0, 2)}
        events = [
            EventIR(1, (1, 0, 1), "door", 0, "MandY"),
            EventIR(2, (1, 0, 2), "goal", 1, "Exit"),
        ]
        # Case A: fixed negative-price gold-generating shop (BloodBank)
        shops_neg = (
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
        init = IRState(
            (1, 0, 0), 100, 10, 10, 0, 0, 0, (0, 0, 0, 0), 0, gold=0, shop_counts=(0, 0)
        )
        tower_neg = StaticTowerIR(
            "ratchet_neg_gold_shop",
            cells,
            {},
            events,
            init,
            (1, 0, 2),
            (1, 0, 2),
            shops=shops_neg,
            objective="reach_goal",
        )
        an_neg = TowerAnalysis(tower_neg)
        self.assertEqual(an_neg.buyable_gold_key_colors, ())
        self.assertEqual(an_neg.min_buyable_key_gold(init), 0)
        self.assertTrue(an_neg.gold_feasible_for_keys(init))

        # Case B: decreasing-price linear gold shop (step < 0)
        shops_dec = (
            ShopIR(
                1,
                (1, -1, 0),
                "DiscountShop",
                "gold",
                ("linear", 50, -10),
                0,
                (ShopOption("ATK", None, attack=1),),
                remote=True,
            ),
            shops_neg[1],
        )
        tower_dec = StaticTowerIR(
            "ratchet_dec_gold_shop",
            cells,
            {},
            events,
            init,
            (1, 0, 2),
            (1, 0, 2),
            shops=shops_dec,
            objective="reach_goal",
        )
        an_dec = TowerAnalysis(tower_dec)
        self.assertEqual(an_dec.buyable_gold_key_colors, ())
        self.assertEqual(an_dec.min_buyable_key_gold(init), 0)
        self.assertTrue(an_dec.gold_feasible_for_keys(init))

    def test_macro_skeleton_bottleneck_analysis_and_armor_break_pivot(self):
        from mota.macro_skeleton import (
            analyze_frontier_bottleneck,
            extract_macro_milestones,
            macro_skeleton_rescue,
        )

        # Two-regime shop tower:
        # Early monsters drop 40G each (ATK=15, DEF=20 -> 0 dmg once ATK=120).
        # Late mandatory Guard has HP=2400, ATK=70, DEF=0:
        # - At ATK=120, DEF=10: 20 hits (19 taken) * 60 = 1140 dmg (lethal with 300 HP).
        # - +1 DEF saves 19 HP while +1 ATK saves ~7.5 HP -> clear DEF-deficit regime!
        # - Pivoting 120G into +60 DEF (DEF=70) reduces Guard damage to 0!
        cells = {(1, x, 0) for x in range(10)} | {(1, 0, 1)}
        events = [
            EventIR(1, (1, 1, 0), "monster", (20, 15, 20, 0, 0, False, 1, 0, 40), "Early1"),
            EventIR(2, (1, 2, 0), "monster", (20, 15, 20, 0, 0, False, 1, 0, 40), "Early2"),
            EventIR(3, (1, 3, 0), "monster", (20, 15, 20, 0, 0, False, 1, 0, 40), "Early3"),
            EventIR(4, (1, 4, 0), "monster", (20, 15, 20, 0, 0, False, 1, 0, 40), "Early4"),
            EventIR(5, (1, 5, 0), "monster", (20, 15, 20, 0, 0, False, 1, 0, 40), "Early5"),
            EventIR(6, (1, 6, 0), "monster", (20, 15, 20, 0, 0, False, 1, 0, 40), "Early6"),
            EventIR(7, (1, 7, 0), "monster", (20, 15, 20, 0, 0, False, 1, 0, 40), "Early7"),
            EventIR(8, (1, 8, 0), "monster", (2400, 70, 0, 0, 0, False, 1), "EndGuard"),
            EventIR(9, (1, 9, 0), "goal", 0, "Exit"),
        ]
        shops = (
            ShopIR(
                1,
                (1, 0, 1),
                "StatShop",
                "gold",
                ("linear", 20, 0),
                0,
                (
                    ShopOption("HP", None, hp=60),
                    ShopOption("ATK", None, attack=5),
                    ShopOption("DEF", None, defense=10),
                ),
                remote=True,
            ),
        )
        init = IRState((1, 0, 0), 300, 120, 10, 0, 0, 0, (0, 0, 0, 0), 0, shop_counts=(0,))
        tower = StaticTowerIR(
            "ratchet_macro_armor_break",
            cells,
            {},
            events,
            init,
            (1, 9, 0),
            (1, 9, 0),
            shops=shops,
            objective="reach_goal",
        )
        an = TowerAnalysis(tower)

        # Simulate a pure-ATK trajectory that cleared Early1..Early7 and stalled before EndGuard
        cur = Node(tower.initial)
        for ev_i in range(7):
            cur = _step_resolve(tower, cur, ev_i)
        bn = analyze_frontier_bottleneck(tower, an, cur)
        self.assertIn(7, bn.guard_indices)
        self.assertEqual(bn.unbreakable_count, 0)
        self.assertGreater(bn.def_marginal_saving, bn.atk_marginal_saving)
        self.assertEqual(bn.regime, "armor_break_def")

        milestones = extract_macro_milestones(tower, an, cur)
        self.assertGreaterEqual(len(milestones), 1)

        all_doors = {i for i in range(len(tower.events)) if (an.door_mask >> i) & 1}
        sol, _, _, logs = macro_skeleton_rescue(
            tower, an, all_doors, cur, deadline=perf_counter() + 4.0, width=80
        )
        self.assertIsNotNone(sol, f"macro_skeleton_rescue failed to solve; logs={logs}")
        recs = tower.unpack_route(sol)
        fin, _, low = tower.verify_records(recs, require_economy=True)
        self.assertEqual(fin.hp, sol.state.hp)
        self.assertGreater(low, 0)

    def test_macro_skeleton_sequential_scale_tiers(self):
        from mota.macro_skeleton import compute_scale_tiers, macro_skeleton_rescue

        # Floor 1: Pot(+300 HP) -> Scale1 (x2 HP) -> Portal to Floor 2
        # Floor 2: MidGuard (deals 600 dmg) -> Scale2 (x2 HP) -> Boss (deals 1000 dmg)
        cells = {
            (1, 0, 0), (1, 1, 0), (1, 2, 0), (1, 3, 0),
            (2, 0, 0), (2, 1, 0), (2, 2, 0), (2, 3, 0),
        }
        portals = {(1, 3, 0): (2, 0, 0)}
        events = [
            EventIR(1, (1, 1, 0), "hp", 300, "Pot1"),
            EventIR(2, (1, 2, 0), "scale", (2, 1, 1, 1, 1, 1, 1, 1), "Scale1"),
            EventIR(3, (2, 1, 0), "monster", (100, 70, 0, 0, 0, False, 1), "MidGuard"),
            EventIR(4, (2, 2, 0), "scale", (2, 1, 1, 1, 1, 1, 1, 1), "Scale2"),
            EventIR(5, (2, 3, 0), "monster", (100, 120, 0, 0, 0, False, 1), "Boss"),
        ]
        # Init HP=200, ATK=10, DEF=10:
        # Take Pot1 -> 500 -> Scale1 -> 1000 -> MidGuard (9 hits * 60 = 540 dmg) -> 460
        # -> Scale2 -> 920 -> wait: Boss (9 hits * 110 = 990 dmg), so make init HP=300:
        # 300+300=600 -> x2=1200 -> -540=660 -> x2=1320 -> -990=330 HP!
        init = IRState((1, 0, 0), 300, 10, 10, 0, 0, 0, (0, 0, 0, 0), 0)
        tower = StaticTowerIR(
            "ratchet_seq_scales",
            cells,
            portals,
            events,
            init,
            (2, 3, 0),
            (2, 3, 0),
            objective="reach_goal",
        )
        an = TowerAnalysis(tower)
        tiers = compute_scale_tiers(tower, an)
        self.assertEqual(tiers, [(1,), (3,)])

        # Start from pre-scale near node (only Pot1 taken)
        cur = _step_resolve(tower, Node(tower.initial), 0)
        all_doors = {i for i in range(len(tower.events)) if (an.door_mask >> i) & 1}
        sol, _, _, logs = macro_skeleton_rescue(
            tower, an, all_doors, cur, deadline=perf_counter() + 4.0, width=60
        )
        self.assertIsNotNone(sol, f"sequential scale macro skeleton failed; logs={logs}")
        recs = tower.unpack_route(sol)
        fin, _, low = tower.verify_records(recs, require_economy=True)
        self.assertEqual(fin.hp, sol.state.hp)
        self.assertGreater(low, 0)

    def test_wave1_bomb_scarcity_opportunity_cost(self):
        from mota.h5_spatial_tools import BombSpec
        from mota.static_solver import _smooth_stat_priority, solve_tower

        # Corridor: @ -> Bomb(+1) -> TinySlime (low loss) -> HugeGuard (high loss) -> Boss
        cells = {(1, x, 0) for x in range(6)}
        events = [
            EventIR(1, (1, 1, 0), "bomb", 1, "Bomb"),
            EventIR(2, (1, 2, 0), "monster", (20, 15, 5, 0, 0, False, 1), "TinySlime"),
            EventIR(3, (1, 3, 0), "monster", (300, 60, 5, 0, 0, False, 1), "HugeGuard"),
            EventIR(4, (1, 5, 0), "monster", (100, 30, 5, 0, 0, False, 1), "Boss"),
        ]
        # Init HP=300, ATK=15, DEF=10:
        # TinySlime loss = 1 hit * 5 = 5; HugeGuard loss = 29 hits * 50 = 1450 (fatal without bomb);
        # Boss loss = 9 hits * 20 = 180. Must save bomb for HugeGuard!
        init = IRState((1, 0, 0), 300, 15, 10, 0, 0, 0, (0, 0, 0, 0), 0)
        bspec = BombSpec(item_id="bomb", name="炸弹", scope="FACING_1", pred="not_not_bomb")
        tower = StaticTowerIR(
            "ratchet_wave1_bomb_scarcity",
            cells,
            {},
            events,
            init,
            (1, 5, 0),
            (1, 5, 0),
            objective="reach_goal",
            bombable_events=(1, 2),
            bomb_spec=bspec,
        )
        an = TowerAnalysis(tower)
        pfn = _smooth_stat_priority(an, atk_mult=1.0, def_mult=1.0, key_weight=0.5)
        n_bomb = _step_resolve(tower, Node(tower.initial), 0)
        # Fight TinySlime (keep bomb) vs bomb TinySlime (lose bomb)
        n_fight_tiny = _step_resolve(tower, n_bomb, 1)
        st_bombed_tiny = tower.resolve_bomb(n_bomb.state, 1, (1, 1, 0))
        self.assertIsNotNone(st_bombed_tiny)
        n_bomb_tiny = Node(st_bombed_tiny, n_bomb, ("bomb", 1))
        self.assertGreater(
            pfn(n_fight_tiny, ()),
            pfn(n_bomb_tiny, ()),
            "Bomb scarcity valuation must prefer keeping the bomb for HugeGuard over bombing TinySlime",
        )
        sol, _ = solve_tower(tower, seconds=5.0, width=80)
        self.assertIsNotNone(sol)
        recs = tower.unpack_route(sol)
        fin, _, low = tower.verify_records(recs, require_economy=True)
        self.assertEqual(fin.hp, 115)
        self.assertGreater(low, 0)

    def test_wave1_breakable_bucket_and_equiv_dedup(self):
        from mota.h5_spatial_tools import BreakSpec
        from mota.s2_accel import s2_bucket_mask
        from mota.static_solver import _expand_node_s2, solve_tower

        # Room A: (0,0), (0,1), (0,2), (1,0), (1,1), (1,2)
        # Parallel breakable walls at (2,0) and (2,1) both bridge Room A <-> Room B {(3,0),(3,1)}
        # Dead-end breakable wall at (0,3) leads nowhere.
        cells = {
            (1, 0, 0), (1, 0, 1), (1, 0, 2), (1, 1, 0), (1, 1, 1), (1, 1, 2),
            (1, 2, 0), (1, 2, 1), (1, 0, 3),
            (1, 3, 0), (1, 3, 1), (1, 4, 0),
        }
        bspec = BreakSpec(item_id="pickaxe", name="破墙镐", scope="FACING_1", target_filter="canBreak")
        events = [
            EventIR(1, (1, 1, 0), "tool", (0, 1), "Pickaxe"),
            EventIR(2, (1, 2, 0), "breakable", "canBreak", "WallA"),
            EventIR(3, (1, 2, 1), "breakable", "canBreak", "WallB"),
            EventIR(4, (1, 0, 3), "breakable", "canBreak", "DeadWall"),
            EventIR(5, (1, 4, 0), "monster", (20, 15, 5, 0, 0, False, 1), "Boss"),
        ]
        init = IRState((1, 0, 0), 100, 15, 10, 0, 0, 0, (0, 0, 0, 0), 0, tools=(0,))
        tower = StaticTowerIR(
            "ratchet_wave1_break_dedup",
            cells,
            {},
            events,
            init,
            (1, 4, 0),
            (1, 4, 0),
            objective="reach_goal",
            spatial_tool_defs=(bspec,),
        )
        an = TowerAnalysis(tower)
        bmask = s2_bucket_mask(tower, an, an.work_mask)
        self.assertEqual(bmask & tower.breakable_mask, tower.breakable_mask)

        # After picking up Pickaxe, _expand_node_s2 should prune DeadWall and dedup WallA/WallB into 1 break
        n0 = _step_resolve(tower, Node(tower.initial), 0)
        vis0, rc0, blk0 = an.init_reach(n0.state.done, n0.state.at)
        kids = list(_expand_node_s2(tower, an, n0, vis0, rc0, blk0, 0, 0))
        break_kids = [k[0].event for k in kids if isinstance(k[0].event, tuple) and k[0].event[0] == "break"]
        self.assertEqual(len(break_kids), 1, f"Expected 1 deduplicated break branch, got {break_kids}")
        self.assertIn(break_kids[0][3], (1, 2))

        sol, _ = solve_tower(tower, seconds=5.0, width=80)
        self.assertIsNotNone(sol)
        recs = tower.unpack_route(sol)
        fin, _, low = tower.verify_records(recs, require_economy=True)
        self.assertEqual(fin.hp, 95)
        self.assertGreater(low, 0)

    def test_wave1_locked_scale_vault_unlock_and_deferral(self):
        from mota.h5_spatial_tools import BreakSpec
        from mota.static_solver import solve_tower

        # Start (0,2) with 1 Pickaxe at (1,2) & 400 HP.
        # DecoyWall (1,1) -> DecoyPot(+200) at (1,0); VaultWall (1,3) -> VaultScale(2x) at (1,4).
        # Open corridor (1,2)->(2,2)->(3,2)->(4,2) has MainPot(+300) at (2,2) and Boss (1100 dmg) at (4,2).
        cells = {
            (1, 0, 2), (1, 1, 2), (1, 2, 2), (1, 3, 2), (1, 4, 2),
            (1, 1, 1), (1, 1, 0),
            (1, 1, 3), (1, 1, 4),
        }
        bspec = BreakSpec(item_id="pickaxe", name="破墙镐", scope="FACING_1", target_filter="canBreak")
        events = [
            EventIR(1, (1, 1, 2), "tool", (0, 1), "Pickaxe"),
            EventIR(2, (1, 1, 1), "breakable", "canBreak", "DecoyWall"),
            EventIR(3, (1, 1, 0), "hp", 200, "DecoyPot"),
            EventIR(4, (1, 1, 3), "breakable", "canBreak", "VaultWall"),
            EventIR(5, (1, 1, 4), "scale", (2, 1, 1, 1, 1, 1, 1, 1), "VaultScale"),
            EventIR(6, (1, 2, 2), "hp", 300, "MainPot"),
            EventIR(7, (1, 4, 2), "monster", (120, 110, 0, 0, 0, False, 1), "Boss"),
        ]
        init = IRState((1, 0, 2), 400, 10, 10, 0, 0, 0, (0, 0, 0, 0), 0, tools=(0,))
        tower = StaticTowerIR(
            "ratchet_wave1_locked_scale_vault",
            cells,
            {},
            events,
            init,
            (1, 4, 2),
            (1, 4, 2),
            objective="reach_goal",
            spatial_tool_defs=(bspec,),
        )
        sol, _ = solve_tower(tower, seconds=5.0, width=80)
        self.assertIsNotNone(sol)
        recs = tower.unpack_route(sol)
        fin, _, low = tower.verify_records(recs, require_economy=True)
        self.assertEqual(fin.hp, 300, f"recs={recs}")
        self.assertGreater(low, 0)

    def test_wave1_adj4_bomb_preserves_dead_wall_stand_cell(self):
        """Wave 1 Critic Fix ratchet (Axis 2 advisory): when ADJ_4 BombSpec or
        ADJ_4 BreakSpec exists, FACING_1 break dedup must NOT prune a wall cell
        that opens 0 new events/contacts directly, because standing on it lets
        an ADJ_4 tool hit multiple adjacent targets simultaneously."""
        from mota.h5_spatial_tools import BombSpec, BreakSpec
        from mota.static_solver import _expand_node_s2, solve_tower

        # Hero starts at (0,1); Pickaxe(FACING_1) at (-1,0), Bomb(ADJ_4) at (-1,2).
        # Outer corridors reach (1,-1) (adjacent to GuardA at (1,0)) and (1,3) (adjacent to GuardB at (1,2)),
        # so GuardA and GuardB are ALREADY in raw_contacts before breaking StandWall at (1,1).
        # Breaking StandWall at (1,1) opens 0 new visible/contact events, yet standing on (1,1)
        # lets 1 ADJ_4 bomb eliminate BOTH GuardA and GuardB to grab Key at (2,0) and Exit at (3,2).
        cells = {
            (1, 0, 1),
            (1, -1, 1), (1, -1, 0), (1, -1, -1), (1, 0, -1), (1, 1, -1),
            (1, -1, 2), (1, -1, 3), (1, 0, 3), (1, 1, 3),
            (1, 1, 0), (1, 1, 1), (1, 1, 2),
            (1, 2, 0), (1, 2, 2), (1, 3, 2),
        }
        bspec_f1 = BreakSpec(item_id="pickaxe", name="破墙镐", scope="FACING_1", target_filter="canBreak")
        bomb_adj4 = BombSpec(item_id="bomb", name="四向炸弹", scope="ADJ_4", pred="not_not_bomb")
        events = [
            EventIR(1, (1, -1, 0), "tool", (0, 1), "Pickaxe"),
            EventIR(2, (1, -1, 2), "bomb", 1, "Adj4Bomb"),
            EventIR(3, (1, 1, 1), "breakable", "canBreak", "StandWall"),
            EventIR(4, (1, 1, 0), "monster", (500, 200, 0, 0, 0, False, 1), "GuardA"),
            EventIR(5, (1, 1, 2), "monster", (500, 200, 0, 0, 0, False, 1), "GuardB"),
            EventIR(6, (1, 2, 0), "key", 0, "YellowKey"),
            EventIR(7, (1, 2, 2), "door", 0, "YellowDoor"),
            EventIR(8, (1, 3, 2), "goal", 1, "Exit"),
        ]
        init = IRState((1, 0, 1), 100, 10, 0, 0, 0, 0, (0, 0, 0, 0), 0, tools=(0,))
        tower = StaticTowerIR(
            "ratchet_wave1_adj4_bomb_stand_wall",
            cells,
            {},
            events,
            init,
            (1, 3, 2),
            (1, 3, 2),
            objective="reach_goal",
            bombable_events=(3, 4),
            bomb_spec=bomb_adj4,
            spatial_tool_defs=(bspec_f1,),
        )
        an = TowerAnalysis(tower)
        n1 = _step_resolve(tower, _step_resolve(tower, Node(tower.initial), 0), 1)
        vis1, rc1, blk1 = an.init_reach(n1.state.done, n1.state.at)
        kids = list(_expand_node_s2(tower, an, n1, vis1, rc1, blk1, 0, 0))
        break_kids = [k[0].event for k in kids if isinstance(k[0].event, tuple) and k[0].event[0] == "break"]
        self.assertTrue(
            any(ev[3] == 2 for ev in break_kids),
            f"StandWall (idx=2) must NOT be pruned when ADJ_4 BombSpec is active; got {break_kids}",
        )

        # Contrast control: on the exact same map with FACING_1 BombSpec, StandWall opens 0
        # new visible/contact events and IS pruned by can_dedup_break.
        bomb_f1 = BombSpec(item_id="bomb", name="单向炸弹", scope="FACING_1", pred="not_not_bomb")
        tower_f1 = StaticTowerIR(
            "ratchet_wave1_f1_bomb_prunes_dead_wall",
            cells,
            {},
            events,
            init,
            (1, 3, 2),
            (1, 3, 2),
            objective="reach_goal",
            bombable_events=(3, 4),
            bomb_spec=bomb_f1,
            spatial_tool_defs=(bspec_f1,),
        )
        an_f1 = TowerAnalysis(tower_f1)
        nf1 = _step_resolve(tower_f1, _step_resolve(tower_f1, Node(tower_f1.initial), 0), 1)
        vf1, rcf1, blkf1 = an_f1.init_reach(nf1.state.done, nf1.state.at)
        kids_f1 = list(_expand_node_s2(tower_f1, an_f1, nf1, vf1, rcf1, blkf1, 0, 0))
        break_kids_f1 = [k[0].event for k in kids_f1 if isinstance(k[0].event, tuple) and k[0].event[0] == "break"]
        self.assertFalse(
            any(ev[3] == 2 for ev in break_kids_f1),
            f"Control check: StandWall (idx=2) should be pruned when only FACING_1 tools exist; got {break_kids_f1}",
        )

        # Also verify ADJ_4 BreakSpec disables FACING_1 dead-wall pruning
        bspec_adj4 = BreakSpec(item_id="quake", name="四向震墙", scope="ADJ_4", target_filter="canBreak")
        events_br = [
            EventIR(1, (1, -1, 0), "tool", (0, 1), "Pickaxe"),
            EventIR(2, (1, -1, 2), "tool", (1, 1), "QuakeHammer"),
            EventIR(3, (1, 1, 1), "breakable", "canBreak", "StandWall"),
            EventIR(4, (1, 1, 0), "breakable", "canBreak", "WallA"),
            EventIR(5, (1, 1, 2), "breakable", "canBreak", "WallB"),
            EventIR(6, (1, 2, 0), "key", 0, "YellowKey"),
            EventIR(7, (1, 2, 2), "door", 0, "YellowDoor"),
            EventIR(8, (1, 3, 2), "goal", 1, "Exit"),
        ]
        init_br = IRState((1, 0, 1), 100, 10, 0, 0, 0, 0, (0, 0, 0, 0), 0, tools=(0, 0))
        tower_br = StaticTowerIR(
            "ratchet_wave1_adj4_break_stand_wall",
            cells,
            {},
            events_br,
            init_br,
            (1, 3, 2),
            (1, 3, 2),
            objective="reach_goal",
            spatial_tool_defs=(bspec_f1, bspec_adj4),
        )
        an_br = TowerAnalysis(tower_br)
        nb1 = _step_resolve(tower_br, _step_resolve(tower_br, Node(tower_br.initial), 0), 1)
        vb1, rcb1, blkb1 = an_br.init_reach(nb1.state.done, nb1.state.at)
        kids_br = list(_expand_node_s2(tower_br, an_br, nb1, vb1, rcb1, blkb1, 0, 0))
        break_kids_br = [k[0].event for k in kids_br if isinstance(k[0].event, tuple) and k[0].event[0] == "break"]
        self.assertTrue(
            any(ev[1] == 0 and ev[3] == 2 for ev in break_kids_br),
            f"StandWall (idx=2) must NOT be pruned when ADJ_4 BreakSpec is active; got {break_kids_br}",
        )

    def test_wave1_bomb_only_key_scarce_s2_portfolio_no_regression(self):
        """Wave 1 Critic Fix ratchet (Axis 5): bomb-only key-scarce S2 towers
        without spatial tools must retain fast DynamicHeuristic convergence and
        key-scarcity macro stratification."""
        from mota.h5_spatial_tools import BombSpec
        from mota.static_solver import solve_tower

        # 1 YellowKey total, 2 YellowDoors: DecoyDoor -> +50 HP, RealDoor -> Bomb + Boss -> Exit.
        cells = {
            (1, 0, 0), (1, 1, 0),
            (1, 0, -1), (1, 0, -2),
            (1, 0, 1), (1, 0, 2), (1, 0, 3), (1, 0, 4),
        }
        bspec = BombSpec(item_id="bomb", name="炸弹", scope="FACING_1", pred="not_not_bomb")
        events = [
            EventIR(1, (1, 1, 0), "key", 0, "OnlyYellowKey"),
            EventIR(2, (1, 0, -1), "door", 0, "DecoyDoor"),
            EventIR(3, (1, 0, -2), "hp", 50, "DecoyPot"),
            EventIR(4, (1, 0, 1), "door", 0, "RealDoor"),
            EventIR(5, (1, 0, 2), "bomb", 1, "Bomb"),
            EventIR(6, (1, 0, 3), "monster", (500, 120, 0, 0, 0, False, 1), "Guard"),
            EventIR(7, (1, 0, 4), "goal", 1, "Exit"),
        ]
        init = IRState((1, 0, 0), 100, 10, 0, 0, 0, 0, (0, 0, 0, 0), 0)
        tower = StaticTowerIR(
            "ratchet_wave1_bomb_only_key_scarce",
            cells,
            {},
            events,
            init,
            (1, 0, 4),
            (1, 0, 4),
            objective="reach_goal",
            bombable_events=(5,),
            bomb_spec=bspec,
        )
        an = TowerAnalysis(tower)
        self.assertTrue(an.uses_s2_spatial)
        self.assertTrue(tower.uses_bomb_state)
        self.assertFalse(tower.uses_spatial_tools)
        sol, _ = solve_tower(tower, seconds=5.0, width=80)
        self.assertIsNotNone(sol)
        recs = tower.unpack_route(sol)
        fin, _, low = tower.verify_records(recs, require_economy=True)
        self.assertEqual(fin.hp, 100)
        self.assertGreater(low, 0)

    def test_wave2_nonshop_2d_pareto_ad_preserves_stat_pivot(self):
        """Wave 2 ratchet: non-shop 2D (ATK, DEF) Pareto-frontier seed preservation
        and 5-bin tilt stratification preserve extreme ATK/DEF trajectories under
        a narrow beam so late-game armor-break guards remain solvable."""
        from mota.static_solver import Node, _smooth_stat_priority, select_diverse_beam

        # Real non-shop StaticTowerIR: 3 parallel branches behind 1-key yellow doors
        # (hero has 1 yellow key):
        # - Branch A (ATK-heavy): +12 ATK gem -> breaks FinalGuard (DEF=20)
        # - Branch B (DEF-heavy): +12 DEF gem -> high defense, cannot break FinalGuard
        # - Branch C (HP-heavy):  +400 HP potion -> highest naive HP score, cannot break FinalGuard
        cells = {
            (1, 0, 0), (1, 1, 0),  # start + key
            (1, -1, 0), (1, -2, 0),  # Branch A door + ATK+12
            (1, 0, -1), (1, 0, -2),  # Branch B door + DEF+12
            (1, 0, 1), (1, 0, 2),    # Branch C door + HP+400
            (1, 2, 0), (1, 3, 0),    # FinalGuard + Exit
        }
        events = [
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
        init = IRState((1, 0, 0), 100, 12, 10, 0, 0, 0, (0, 0, 0, 0), 0)
        tower = StaticTowerIR(
            "ratchet_wave2_nonshop_pareto_ad",
            cells,
            {},
            events,
            init,
            (1, 3, 0),
            (1, 3, 0),
            objective="reach_goal",
        )
        an = TowerAnalysis(tower)
        self.assertFalse(an.has_shops)

        # Direct select_diverse_beam(pareto_ad=True) check with 6 states of same sig
        # where 4 HP-heavy balanced states outscore the ATK-heavy and DEF-heavy Pareto extremes.
        st_bal = [
            IRState((1, 0, 0), 500 - i * 10, 12, 10, 0, 0, 0, (0, 0, 0, 0), 0)
            for i in range(4)
        ]
        st_atk = IRState((1, 0, 0), 120, 24, 10, 0, 0, 0, (0, 0, 0, 0), 0)
        st_def = IRState((1, 0, 0), 120, 12, 22, 0, 0, 0, (0, 0, 0, 0), 0)
        entries = [(Node(s), 0, 0, 0, ()) for s in (st_bal + [st_atk, st_def])]
        # Width=3: without pareto_ad, top-3 by pure HP are all st_bal[0..2];
        # with pareto_ad=True, both (24,10) and (12,22) lie on the 2D Pareto front
        # and at least one extreme Pareto seed is guaranteed to survive.
        picked_no_p = select_diverse_beam(
            entries, 3, 0, lambda n, _sp: float(n.state.hp), pareto_ad=False
        )
        picked_with_p = select_diverse_beam(
            entries, 3, 0, lambda n, _sp: float(n.state.hp), pareto_ad=True
        )
        ad_no_p = {(it[0].state.attack, it[0].state.defense) for it in picked_no_p}
        ad_with_p = {(it[0].state.attack, it[0].state.defense) for it in picked_with_p}
        self.assertEqual(ad_no_p, {(12, 10)})
        self.assertTrue((24, 10) in ad_with_p or (12, 22) in ad_with_p, f"Expected Pareto seed in {ad_with_p}")

        # End-to-end bucketed_beam_search with diversity_mode=2 solves the tower cleanly.
        h = _smooth_stat_priority(an, 1.0, 1.0, key_weight=0.0)
        sol, _, _ = bucketed_beam_search(
            tower, an, 16, an.door_indices, h, lazy_hp=False, diversity_mode=2
        )
        self.assertIsNotNone(sol)
        recs = tower.unpack_route(sol)
        fin, _, low = tower.verify_records(recs, require_economy=True)
        self.assertEqual(fin.hp, sol.state.hp)
        self.assertGreater(low, 0)

    def test_wave2_shop_exchange_marginal_brake_and_armor_break_floor(self):
        """Wave 2 ratchet: _shop_exchange_priority(..., marginal_brake=True) brakes
        stat valuation when remaining monster marginal damage reduction falls below
        shop HP exchange rate, while preserving the armor-break ATK floor when
        unbreakable guards remain."""
        from mota.static_solver import Node

        cells = {(1, x, 0) for x in range(6)} | {(1, 0, 1), (1, 0, -1)}
        events = [
            EventIR(1, (1, 1, 0), "gold", 60, "GoldPile"),
            EventIR(2, (1, 2, 0), "scale", (2, 1, 1, 1, 1, 1, 1, 1), "HolyWater2x"),
            EventIR(3, (1, 3, 0), "monster", (20, 12, 5, 0, 0, False, 1), "WeakSlime"),
            EventIR(4, (1, 4, 0), "monster", (80, 20, 22, 0, 0, False, 1), "ArmorGuard"),
            EventIR(5, (1, 5, 0), "goal", 1, "Exit"),
        ]
        shops = (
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
        init = IRState((1, 0, 0), 200, 18, 15, 0, 0, 0, (0, 0, 0, 0), 0, gold=60, shop_counts=(0, 0))
        tower = StaticTowerIR(
            "ratchet_wave2_marginal_brake",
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
        h_base = _shop_exchange_priority(an, 1.6, 1.4, 0.33, horizon_decay=False, marginal_brake=False)
        h_mb = _shop_exchange_priority(an, 1.6, 1.4, 0.33, horizon_decay=False, marginal_brake=True)

        # Case 1: Both monsters already dead -> marginal_brake zeros stat weight (prefers HP over stats).
        done_all_m = (1 << 2) | (1 << 3)
        st_hp_buy = IRState((1, 0, 0), 1200, 18, 15, 0, 0, 0, (0, 0, 0, 0), done_all_m, gold=30, shop_counts=(1, 0))
        st_atk_buy = IRState((1, 0, 0), 200, 20, 15, 0, 0, 0, (0, 0, 0, 0), done_all_m, gold=30, shop_counts=(1, 0))
        self.assertGreater(h_mb(Node(st_hp_buy), None), h_mb(Node(st_atk_buy), None))
        # Marginal value of +2 ATK when no monsters remain is 0 under marginal_brake, >0 under base.
        delta_mb_clear = h_mb(Node(st_atk_buy), None) - h_mb(Node(IRState((1, 0, 0), 200, 18, 15, 0, 0, 0, (0, 0, 0, 0), done_all_m, gold=30, shop_counts=(1, 0))), None)
        delta_base_clear = h_base(Node(st_atk_buy), None) - h_base(Node(IRState((1, 0, 0), 200, 18, 15, 0, 0, 0, (0, 0, 0, 0), done_all_m, gold=30, shop_counts=(1, 0))), None)
        self.assertAlmostEqual(delta_mb_clear, 0.0, places=6)
        self.assertGreater(delta_base_clear, 100.0)

        # Case 2: ArmorGuard (DEF=22) still alive and unbreakable at ATK=18 -> armor-break floor keeps ATK weight >= base.
        st_unbreak = IRState((1, 0, 0), 200, 18, 15, 0, 0, 0, (0, 0, 0, 0), 0, gold=60, shop_counts=(0, 0))
        st_unbreak_p1 = IRState((1, 0, 0), 200, 19, 15, 0, 0, 0, (0, 0, 0, 0), 0, gold=60, shop_counts=(0, 0))
        delta_mb_unbreak = h_mb(Node(st_unbreak_p1), None) - h_mb(Node(st_unbreak), None)
        delta_base_unbreak = h_base(Node(st_unbreak_p1), None) - h_base(Node(st_unbreak), None)
        self.assertGreaterEqual(delta_mb_unbreak, delta_base_unbreak - 1e-6)

        # Case 3: End-to-end solve with marginal_brake=True verifies cleanly.
        sol, _, _ = bucketed_beam_search(
            tower, an, 64, an.door_indices, h_mb, allow_hp_buys=True, diversity_mode=2
        )
        self.assertIsNotNone(sol)
        recs = tower.unpack_route(sol)
        fin, _, low = tower.verify_records(recs, require_economy=True)
        self.assertEqual(fin.hp, sol.state.hp)
        self.assertGreater(low, 0)

    def test_lns_polish_anti_cheating_and_no_hardcoding(self):
        root = Path(__file__).resolve().parent.parent
        for rel in ("mota/lns_polish.py", "mota/s2_accel.py", "mota/macro_skeleton.py"):
            src = (root / rel).read_text(encoding="utf-8")
            for forbidden in (
                "h5_oracle",
                "leaderboard",
                "top1_score",
                "Hedgehogqinmin1",
                "h5mota_jdst",
                "point_practice",
                "wucengxiaota",
                "zhlx10",
                "h5mota_24",
                "拯救小红",
            ):
                self.assertNotIn(forbidden, src)


if __name__ == "__main__":
    unittest.main()

"""Adversarial ratchet unit tests for Track A search polish (mota.lns_polish).

All behavioral tests construct real StaticTowerIR instances and verify every
produced route with unpack_route + verify_records(require_economy=True).
"""

from pathlib import Path
from time import perf_counter
import unittest

from mota.ir import EventIR, IRState, StaticTowerIR
from mota.lns_polish import (
    battle_choice_polish,
    cross_milestone_polish,
    exact_window_reorder,
    scarce_tool_polish,
    windowed_exact_polish,
)
from mota.static_solver import DynamicHeuristic, Node, TowerAnalysis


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

    def test_lns_polish_anti_cheating_and_no_hardcoding(self):
        src = (Path(__file__).resolve().parent.parent / "mota" / "lns_polish.py").read_text(encoding="utf-8")
        for forbidden in (
            "h5_oracle",
            "leaderboard",
            "top1_score",
            "Hedgehogqinmin1",
            "h5mota_jdst",
            "point_practice",
            "wucengxiaota",
            "zhlx10",
        ):
            self.assertNotIn(forbidden, src)


if __name__ == "__main__":
    unittest.main()

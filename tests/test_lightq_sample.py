import json
from dataclasses import replace
from types import SimpleNamespace
import unittest

from mota.lightq_sample import DATA, SearchExpired, State, Tower, solve, verify_records
from mota.lightq_hard import ExitHPBound, PackedTower, unpack_route
from mota.lightq_necropolis import Necropolis, load_entry
from mota.paths import REPLAY_DIR


require_lightq = unittest.skipUnless(
    (DATA / "Tileset.rxdata").is_file(), "optional LightQ data unavailable"
)


class LightQSampleTests(unittest.TestCase):
    @require_lightq
    def test_necropolis_uses_the_previous_exit_and_distinct_stairs(self):
        tower = Necropolis(load_entry(REPLAY_DIR / "LIGHTQ_HARD_ROUTE.json"))
        self.assertEqual(tower.initial, State((13, 12, 13), 88, 14, 12, 20, 28, 2,
                                              (0, 0, 0, 0)))
        for x, y in ((6, 7), (12, 1), (18, 7)):
            self.assertEqual(tower.portals[13, x, y], (14, x, y))
            self.assertEqual(tower.portals[14, x, y], (13, x, y))
        self.assertEqual(sum(e.kind == "monster" for e in tower.events), 49)
        self.assertEqual(sum(e.kind == "stat" for e in tower.events), 24)

        key = tower.event_at[15, 12, 12]
        door = tower.event_at[15, 12, 6]
        self.assertIsNone(tower.resolve(tower.initial, door, (15, 12, 7)))
        picked = tower.resolve(tower.initial, key, (15, 12, 11))
        self.assertEqual(picked.keys, (0, 0, 0, 1))
        opened = tower.resolve(picked, door, (15, 12, 7))
        self.assertEqual((opened.at, opened.keys), ((15, 12, 7), (0, 0, 0, 0)))

    @require_lightq
    def test_necropolis_final_floor_survival_threshold_after_full_clear(self):
        tower = Necropolis(load_entry(REPLAY_DIR / "LIGHTQ_HARD_ROUTE.json"))
        done = sum(1 << i for i, event in enumerate(tower.events) if event.at[0] < 15)
        doors = {i for i, event in enumerate(tower.events) if event.kind == "door"}
        checkpoint = State((15, 12, 7), 2364, 43, 38, 50, 90, 3, (1, 1, 1, 0), done)

        tower.initial = replace(checkpoint, hp=2363)
        self.assertIsNone(solve(tower, 600, doors)[0])
        tower.initial = checkpoint
        route, _ = solve(tower, 600, doors)
        final, counts, minimum = verify_records(tower, unpack_route(tower, route))
        self.assertEqual((final.hp, final.rank, final.xp, minimum), (1, 4, 54, 1))
        self.assertEqual(counts, {"monster": 3, "stat": 0})

    def test_search_can_open_at_most_one_door_outside_the_seed(self):
        at = State().at
        tower = SimpleNamespace(
            initial=State(), exit_at=(13, 12, 13), boss_at=(11, 12, 7),
            events=[SimpleNamespace(kind="door")] * 3 + [
                SimpleNamespace(kind="monster", at=(11, 12, 7))
            ],
            available=lambda done, position: tuple((i, at) for i in range(4)
                                                  if not done & (1 << i)),
            neighborhood=lambda done, position: ((), 1),
        )

        def resolve(state, index, origin):
            if index == 3:
                if not state.done & 1:
                    return None
                return replace(state, at=(13, 12, 13), hp=state.hp+10*state.done.bit_count())
            return replace(state, done=state.done | (1 << index))

        tower.resolve = resolve
        fixed, _ = solve(tower, 100, {0}, on_solution=lambda node: False)
        extra, _ = solve(tower, 100, {0}, on_solution=lambda node: False, extra_door=True)
        self.assertEqual((fixed.state.hp, extra.state.hp), (110, 120))
        self.assertIn(extra.state.done, (0b011, 0b101))

    def test_search_can_keep_a_solution_when_improvement_budget_expires(self):
        at = State().at
        tower = SimpleNamespace(
            initial=State(), exit_at=(13, 12, 13), boss_at=(11, 12, 7),
            events=[SimpleNamespace(kind="door")] * 2,
            available=lambda done, position: ((0, at), (1, at)),
            resolve=lambda state, index, origin: replace(state, at=(13, 12, 13),
                                                         hp=(34, 88)[index]),
        )

        def stop_after_one(state, index, origin):
            if index == 1:
                raise SearchExpired
            return tower.resolve(state, index, origin)

        budget = SimpleNamespace(resolve=stop_after_one)
        first, _ = solve(tower, 20, {0, 1}, budget=budget, on_solution=lambda node: False)
        self.assertEqual(first.state.hp, 34)
        best, _ = solve(tower, 20, {0, 1}, on_solution=lambda node: False)
        self.assertEqual(best.state.hp, 88)

    @require_lightq
    def test_promotion_consumes_current_threshold(self):
        tower = Tower()
        index = next(i for i, e in enumerate(tower.events)
                     if (e.at[0], e.id) == (9, 7))  # one EXP
        first = tower.resolve(State(attack=20, xp=19), index, (9, 15, 12))
        self.assertEqual((first.xp, first.rank, first.attack, first.defense, first.ward),
                         (0, 1, 21, 1, 5))
        second = tower.resolve(State(attack=20, xp=39, rank=1), index, (9, 15, 12))
        self.assertEqual((second.xp, second.rank, second.attack, second.defense, second.ward),
                         (0, 2, 22, 2, 5))

    @require_lightq
    def test_exported_normal_route(self):
        data = json.loads((REPLAY_DIR / "LIGHTQ_NORMAL_ROUTE.json").read_text(encoding="utf-8-sig"))
        self.assertEqual(data["难度"], "普通")
        final, counts, minimum = verify_records(Tower(difficulty="normal"), data["回放"])
        self.assertEqual(counts, {"monster": 59, "stat": 24})
        self.assertEqual((final.at, final.hp, final.xp, final.rank, minimum),
                         ((13, 12, 13), 49, 28, 2, 22))

    @require_lightq
    def test_exported_hard_route_and_packed_walk_graph(self):
        data = json.loads((REPLAY_DIR / "LIGHTQ_HARD_ROUTE.json").read_text(encoding="utf-8-sig"))
        self.assertEqual(data["难度"], "困难")
        tower = PackedTower()
        final, counts, minimum = verify_records(tower, data["回放"])
        self.assertEqual(counts, {"monster": 59, "stat": 24})
        self.assertEqual((final.at, final.hp, final.xp, minimum),
                         ((13, 12, 13), 88, 28, 21))
        bound = ExitHPBound(tower)
        self.assertGreaterEqual(bound(State()), 88)
        done = 0
        for row in data["回放"]:
            done |= 1 << tower.event_at[tuple(row["事件位置"])]
            checkpoint = State(at=tuple(row["结算落点"]), hp=row["HP"], done=done)
            self.assertGreaterEqual(bound(checkpoint), 88)
        self.assertEqual(bound(final), 88)
        for start in ((9, 12, 13), (10, 12, 13), (11, 12, 13)):
            with self.subTest(start=start):
                contacts, cells = tower.reach(0, start)
                packed_contacts, groups = tower.neighborhood(0, start)
                self.assertEqual(contacts.keys(), dict(packed_contacts).keys())
                self.assertEqual(set(cells), {p for i, group in enumerate(tower.groups)
                                              if groups & (1 << i) for p in group})

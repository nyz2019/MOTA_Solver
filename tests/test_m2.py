import unittest

from mota.exact import (
    is_silent, movement_and_contacts, replay, resource_frontier,
    search_atomic, search_events, state_key,
)
from mota.m2 import FINISH_FROM_KEY, build, key_route
from mota.model import Action, Event


class ExactSearchTests(unittest.TestCase):
    def check_experiment(self, exp):
        atomic = search_atomic(exp.simulator, exp.start, exp.goal)
        events = search_events(exp.simulator, exp.start, exp.goal)
        self.assertEqual(atomic.terminals.keys(), events.terminals.keys())
        self.assertEqual(resource_frontier(atomic.terminals), resource_frontier(events.terminals))
        self.assertTrue(events.terminals)
        self.assertLess(events.nodes, atomic.nodes)
        for result in (atomic, events):
            steps = list(replay(exp.simulator, exp.start, result.route))
            final = steps[-1][1].state
            self.assertTrue(exp.goal(final))
            self.assertIn(state_key(final), atomic.terminals)
        self.assertTrue(any(len(chunk) > 1 for chunk in events.route))
        return events

    def test_static(self):
        exp = build()
        approaches = [list(replay(exp.simulator, exp.start, key_route(d)))
                      for d in ("up", "down")]
        self.assertNotEqual(approaches[0][0][1].state.pos, approaches[1][0][1].state.pos)
        self.assertEqual(approaches[0][-1][1].state, approaches[1][-1][1].state)
        result = self.check_experiment(exp)
        for direction in ("up", "down"):
            steps = list(replay(exp.simulator, exp.start, key_route(direction) + FINISH_FROM_KEY))
            final = steps[-1][1].state
            self.assertIn(state_key(final), result.terminals)
            self.assertEqual(final.hero.hp, 14)
        self.assertEqual(resource_frontier(result.terminals), ([1], {(17, 5, 1, 0, 3, 1, 5, 0)}))

    def test_field_keeps_health_states_and_safe_corridor(self):
        exp = build(field=True)
        sim = exp.simulator
        safe = list(replay(sim, exp.start, key_route("up")))
        hurt = list(replay(sim, exp.start, key_route("down")))
        self.assertEqual((safe[-1][1].state.hero.hp, hurt[-1][1].state.hero.hp), (12, 6))
        self.assertEqual(safe[-1][1].state.pos, hurt[-1][1].state.pos)
        self.assertEqual(safe[-1][1].state.done, hurt[-1][1].state.done)
        self.assertEqual(safe[-1][1].state.hero.inventory, {1: 1})

        before = state_key(hurt[0][1].state)
        after = state_key(hurt[1][1].state)
        self.assertFalse(is_silent(before, after, hurt[1][1].log))
        back = sim.step(hurt[1][1].state, Action("walk", "left"))
        self.assertTrue(is_silent(after, state_key(back.state), back.log))
        self.assertEqual(back.state.pos, hurt[0][1].state.pos)
        self.assertEqual(back.state.hero.hp, 10)

        self.assertTrue(is_silent(state_key(safe[0][1].state),
                                  state_key(safe[1][1].state), safe[1][1].log))
        result = self.check_experiment(exp)
        for direction, hp in (("up", 10), ("down", 4)):
            steps = list(replay(sim, exp.start, key_route(direction) + FINISH_FROM_KEY))
            final = steps[-1][1].state
            self.assertIn(state_key(final), result.terminals)
            self.assertEqual(final.hero.hp, hp)
        self.assertTrue(any(action.kind == "walk" and
                            any(e["event"] == "field" for e in step.log)
                            for action, step in replay(sim, exp.start, result.route)))

    def test_flight_enumerates_nonentry_origin(self):
        exp = build()
        exp.simulator.world.floors[1].center = (6, 2)
        exp.start.hero.give(13, 1)
        goal = lambda s: s.pos == exp.exit and not s.hero.count(13) and (1, 12) not in s.done
        atomic = search_atomic(exp.simulator, exp.start, goal)
        events = search_events(exp.simulator, exp.start, goal)
        self.assertEqual(atomic.terminals.keys(), events.terminals.keys())
        self.assertIsNotNone(events.route)
        before = exp.start
        origins = []
        for action, result in replay(exp.simulator, exp.start, events.route):
            if action.kind == "fly":
                origins.append(before.pos)
                self.assertEqual(result.state.pos, exp.exit)
            before = result.state
        self.assertEqual(origins, [(5, 2)])

    def test_transporter_candidates_use_floor_and_actual_landing(self):
        exp = build()
        floor = exp.simulator.world.floors[1]
        floor.events[1] = Event(1, "下楼", (1, 1), "inert")
        floor.events[2] = Event(2, "上楼", (5, 1), "inert")
        exp.start.hero.give(12, 1)
        sim = exp.simulator
        for threshold, landing in ((0, (1, 1)), (1, (5, 1))):
            with self.subTest(threshold=threshold):
                exp.start.threshold97 = threshold
                actions = [a for a in movement_and_contacts(sim, exp.start)
                           if a.kind == "teleport"]
                self.assertEqual(actions, [Action("teleport", 0)])
                result = sim.step(exp.start, actions[0])
                self.assertEqual((result.status, result.state.pos), ("ok", landing))
                self.assertTrue(is_silent(state_key(exp.start), state_key(result.state), result.log))


if __name__ == "__main__":
    unittest.main()

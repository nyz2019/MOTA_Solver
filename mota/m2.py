"""Run M2-A and M2-B against the existing M1 simulator."""
from dataclasses import dataclass
from statistics import median
from time import perf_counter
import tracemalloc

from .exact import replay, resource_frontier, search_atomic, search_events, state_key
from .model import Action, Enemy, Event, Floor, Hero, State, World
from .simulator import Simulator


LAYOUT = (
    "#########",
    "#.....###",
    "#S###kDE#",
    "#.....#m#",
    "##gfp####",
    "#########",
)


@dataclass
class Experiment:
    simulator: Simulator
    start: State
    exit: tuple

    def goal(self, state):
        return (state.floor == 1 and state.pos == self.exit
                and {(1, 13), (1, 15)} <= state.killed and (1, 12) in state.done)


def build(field=False):
    points = {symbol: (x, y) for y, row in enumerate(LAYOUT)
              for x, symbol in enumerate(row) if symbol not in "#."}
    tiles = tuple((1, 390 if c == "#" else 0, 0) for row in LAYOUT for c in row)
    events = (
        Event(11, "黄钥匙", points["k"], "item", 1),
        Event(12, "黄门", points["D"], "door", 1),
        Event(13, "怪物001", points["f"], "monster", 1),
        Event(14, "红宝石:2", points["g"], "stat", ("attack", 2)),
        Event(15, "怪物002", points["m"], "monster", 2),
        Event(16, "血瓶:5", points["p"], "stat", ("hp", 5)),
    )
    floor = Floor(1, 0, len(LAYOUT[0]), len(LAYOUT), tiles,
                  (0,) * 390 + (15,), (5,) + (0,) * 390,
                  {event.id: event for event in events}, center=(4, 2))
    enemies = {
        1: Enemy(1, "领域怪" if field else "普通怪甲", 5, 4, 0, 1, 2,
                 traits=frozenset({9}) if field else frozenset(),
                 radius=1, field_damage=2 if field else 0),
        2: Enemy(2, "普通怪乙", 5, 3, 0, 2, 3),
    }
    world = World({1: floor}, enemies, {1: (100, 100, 100)}, {1: (10, (0, 1, 0))})
    start = State(1, points["S"], Hero(12, 3, 1, 0), {0})
    return Experiment(Simulator(world), start, points["E"])


def key_route(direction):
    """Approach the same key from opposite ends of the loop."""
    toward_key = "down" if direction == "up" else "up"
    return ((Action("walk", direction),) + (Action("walk", "right"),) * 4
            + (Action("interact", toward_key), Action("walk", toward_key),
               Action("turn", "right")),)


# Identical suffix for both approaches to the key. Each entry is an M1 input.
FINISH_FROM_KEY = (tuple(Action(kind, direction) for kind, direction in (
    ("walk", "down"), ("walk", "left"), ("interact", "down"), ("walk", "down"),
    ("interact", "left"), ("walk", "left"), ("interact", "left"), ("walk", "up"),
    ("walk", "right"), ("walk", "right"), ("walk", "up"), ("walk", "right"),
    ("walk", "right"), ("walk", "right"), ("interact", "down"),
)),)


def measure(search, exp):
    elapsed = []
    for _ in range(3):
        started = perf_counter()
        result = search(exp.simulator, exp.start, exp.goal)
        elapsed.append(perf_counter() - started)
    tracemalloc.start()
    try:
        search(exp.simulator, exp.start, exp.goal)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    return result, median(elapsed), peak


def report():
    for label, exp in (("M2-A", build()), ("M2-B", build(field=True))):
        print(label)
        results = []
        for name, search in (("atomic", search_atomic), ("events", search_events)):
            result, seconds, peak = measure(search, exp)
            print(f"{name}: nodes={result.nodes} atomic_expansions={result.positions} "
                  f"calls={result.calls} time={seconds:.4f}s peak={peak / 1024:.1f} KiB")
            results.append(result)
        atomic, events = results
        assert atomic.terminals.keys() == events.terminals.keys()
        assert events.terminals
        items, front = resource_frontier(events.terminals)
        print(f"matching terminals={len(events.terminals)}, "
              f"HPs={sorted({s.hero.hp for s in events.terminals.values()})}")
        print(f"frontier [HP, ATK, DEF, WARD, GOLD, LV, XP, items {items}] = {sorted(front)}")
        for direction in ("up", "down"):
            rows = list(replay(exp.simulator, exp.start, key_route(direction)))
            state = rows[-1][1].state
            damage = [e["damage"] for _, r in rows for e in r.log if e["event"] == "field"]
            finished = list(replay(exp.simulator, state, FINISH_FROM_KEY))[-1][1].state
            assert state_key(finished) in events.terminals
            print(f"key via {direction}: pos={state.pos} HP={state.hero.hp} "
                  f"field_hits={damage} exit_HP={finished.hero.hp}")
        print("event witness")
        for i, chunk in enumerate(events.route, 1):
            print(i, " | ".join(f"{a.kind} {a.arg}" for a in chunk))
        for i, (action, result) in enumerate(replay(exp.simulator, exp.start, events.route), 1):
            state = result.state
            kinds = [e["event"] for e in result.log]
            print(f"{i:02} {action.kind} {action.arg}: {state.pos} HP={state.hero.hp} "
                  f"ATK={state.hero.attack} key={state.hero.count(1)} "
                  f"done={sorted(eid for _, eid in state.done)} {kinds}")
        assert state_key(state) in events.terminals


if __name__ == "__main__":
    report()

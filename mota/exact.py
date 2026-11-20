"""Finite exact search over an explicit set of M1 action candidates."""
from collections import deque
from dataclasses import dataclass, fields, is_dataclass, field

from .model import Action, DIR, State, Unsupported


def freeze(value):
    if is_dataclass(value):
        return tuple(freeze(getattr(value, f.name)) for f in fields(value))
    if isinstance(value, set):
        return frozenset(value)
    if isinstance(value, dict):
        return tuple(sorted(value.items()))
    return value


def state_key(state):
    return tuple(freeze(getattr(state, f.name)) for f in fields(State))


POSITION_FIELDS = {i for i, f in enumerate(fields(State))
                   if f.name in {"floor", "pos", "facing"}}


def is_silent(before, after, log):
    return (all(e["event"] in {"move", "turn", "transfer"} for e in log)
            and all(a == b for i, (a, b) in enumerate(zip(before, after))
                    if i not in POSITION_FIELDS))


def movement_and_contacts(sim, state):
    # Both searchers use this same action set. All candidates go through step.
    for direction in DIR:
        yield Action("walk", direction)
        yield Action("interact", direction)
        yield Action("turn", direction)
    if state.hero.count(13):
        yield Action("fly")
    for number in sorted(sim.teleport_targets(state)):
        yield Action("teleport", number)


@dataclass
class SearchResult:
    terminals: dict = field(default_factory=dict)
    route: tuple | None = None  # chunks of original actions
    nodes: int = 0              # expanded outer queue entries
    positions: int = 0          # expanded full atomic states
    calls: int = 0


def _successors(sim, candidates, totals, state, key):
    totals.positions += 1
    for action in candidates(sim, state):
        result = sim.step(state, action)
        totals.calls += 1
        if result.status == "unsupported":
            raise Unsupported((state.floor, state.pos, action, result.log))
        if result.status != "ok":
            continue
        after = state_key(result.state)
        if after != key:
            yield action, result, after


def _record_goal(totals, key, state, path):
    totals.terminals[key] = state
    if totals.route is None:
        totals.route = path()


def _path(parents, key):
    chunks = []
    while parents[key] is not None:
        key, actions = parents[key]
        chunks.append(actions)
    return tuple(reversed(chunks))


def search_atomic(sim, start, goal, candidates=movement_and_contacts):
    """Reference BFS with a full state key, including the exact facing."""
    totals = SearchResult()
    start_key = state_key(start)
    pending = deque([(start_key, start)])
    parents = {start_key: None}
    while pending:
        key, state = pending.popleft()
        if goal(state):
            _record_goal(totals, key, state, lambda: _path(parents, key))
            continue
        totals.nodes += 1
        for action, result, after in _successors(sim, candidates, totals, state, key):
            if after not in parents:
                parents[after] = key, (action,)
                pending.append((after, result.state))
    return totals


def search_events(sim, start, goal, candidates=movement_and_contacts):
    """Expand a directed silent closure at each event boundary.

    Coverage is tracked by full keys. A one-way silent path gives access
    to its destination's actions, never to actions in the reverse direction.
    """
    totals = SearchResult()
    start_key = state_key(start)
    pending = deque([(start_key, start)])
    parents = {start_key: None}
    covered = set()
    while pending:
        root, state = pending.popleft()
        if root in covered:
            continue
        if goal(state):
            _record_goal(totals, root, state, lambda: _path(parents, root))
            continue
        totals.nodes += 1
        silent = deque([(root, state, ())])
        covered.add(root)
        while silent:
            key, position, prefix = silent.popleft()
            for action, result, after in _successors(sim, candidates, totals, position, key):
                if after in covered:
                    continue
                if not goal(result.state) and is_silent(key, after, result.log):
                    covered.add(after)
                    silent.append((after, result.state, prefix + (action,)))
                elif after not in parents:
                    parents[after] = root, prefix + (action,)
                    pending.append((after, result.state))
    return totals


def replay(sim, start, route):
    state = start
    for chunk in route:
        for action in chunk:
            result = sim.step(state, action)
            if result.status != "ok":
                raise RuntimeError((state.pos, action, result.status, result.log))
            state = result.state
            yield action, result


def resource_frontier(terminals):
    """Maximize HP, base combat stats, gold, XP, level, and fixture items."""
    items = sorted({i for s in terminals.values() for i in s.hero.inventory})
    vectors = set()
    for state in terminals.values():
        h = state.hero
        vectors.add((h.hp, h.attack, h.defense, h.ward, h.gold, h.level, h.xp,
                     *(h.count(item) for item in items)))
    front = {v for v in vectors if not any(
        v != w and all(a <= b for a, b in zip(v, w)) for w in vectors)}
    return items, front

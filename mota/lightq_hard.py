"""Hard-mode search for the audited 尖角塔 sample."""
import argparse
from functools import lru_cache
import json
from pathlib import Path

from .lightq_sample import GROWTH, Node, Tower, replay, solve, verify_records


class PackedTower(Tower):
    """Precompute mutually reachable empty corridors and preserve directed stairs."""

    def __init__(self, difficulty="hard"):
        super().__init__(difficulty=difficulty)
        blockers = {p: self.event_at[p] for p in self.cells if p in self.event_at}
        dynamic = blockers.keys() | {self.gate_at}
        links = {p: {self.portals.get(target, target)
                     for target, _ in self.neighbors[p] if target in self.cells}
                 for p in self.cells}
        self.parts = {}
        self.groups = []
        for start in sorted(self.cells):
            if start in self.parts:
                continue
            group_id = len(self.groups)
            group = [start]
            self.parts[start] = group_id
            if start not in dynamic:
                for current in group:
                    for target in links[current]:
                        if (target not in self.parts and target not in dynamic
                                and current in links[target]):
                            self.parts[target] = group_id
                            group.append(target)
            self.groups.append(group)

        self.edges = []
        self.contacts = []
        self.blocked = []
        for group_id, group in enumerate(self.groups):
            edges = 0
            contacts = {}
            for position in group:
                for target in links[position]:
                    edges |= 1 << self.parts[target]
                for target, _ in self.neighbors[position]:
                    if target in self.event_at:
                        contacts[self.event_at[target]] = position
            bit = 1 << group_id
            self.edges.append(edges & ~bit)
            self.contacts.append(contacts)
            if len(group) == 1:
                position = group[0]
                if position in blockers:
                    self.blocked.append((bit, 1 << blockers[position]))
                if position == self.gate_at:
                    self.blocked.append((bit, self.sentries))

    @lru_cache(maxsize=40000)
    def neighborhood(self, done, start):
        blocked = 0
        for bit, required in self.blocked:
            if done & required != required:
                blocked |= bit
        visited = 0
        frontier = 1 << self.parts[start]
        contacts = {}
        while frontier:
            bit = frontier & -frontier
            frontier ^= bit
            visited |= bit
            group = bit.bit_length() - 1
            frontier |= self.edges[group] & ~(blocked | visited)
            contacts.update(self.contacts[group])
        return tuple((i, p) for i, p in contacts.items() if not done & (1 << i)), visited


def combat_progress(node):
    s = node.state
    earned_exp = s.xp + sum(threshold for threshold, *_ in GROWTH[:s.rank])
    return s.hp + 120*s.attack + 70*s.defense + 4*s.ward + 11*earned_exp


def hard_priority(node):
    s = node.state
    stock = sum(weight * min(count, 3) for weight, count in zip((45, 90, 35), s.keys))
    return combat_progress(node) + stock


def fixed_plan_priority(node):
    return combat_progress(node) + 45*node.state.keys[0]


class ExitHPBound:
    """Upper bound using all remaining healing and fully developed combat stats."""

    def __init__(self, tower):
        initial = tower.initial
        self.exit_at = tower.exit_at
        stats = {2: initial.attack, 3: initial.defense, 5: initial.ward}
        xp = initial.xp + sum(e.value[3] for e in tower.events if e.kind == "monster")
        for threshold, attack, defense, ward in tower.growth[initial.rank:]:
            if xp < threshold:
                break
            xp -= threshold
            stats[2] += attack
            stats[3] += defense
            stats[5] += ward
        for e in tower.events:
            if e.kind == "stat":
                stat, gain = e.value
                stats[stat] += gain

        values = []
        for e in tower.events:
            if e.kind == "hp":
                value = e.value
            elif e.kind == "monster":
                value = -tower.battle_loss(e.value, stats[2], stats[3], stats[5])
            else:
                value = 0
            values.append(value)
        self.total = sum(values)
        self.tables = []
        for start in range(0, len(values), 8):
            chunk = values[start:start+8]
            self.tables.append(tuple(sum(v for i, v in enumerate(chunk) if mask & (1 << i))
                                     for mask in range(256)))

    def __call__(self, state):
        if state.at == self.exit_at:
            return state.hp
        done = state.done
        remaining = self.total
        for table in self.tables:
            remaining -= table[done & 255]
            done >>= 8
        return state.hp + remaining


def unpack_route(tower, result):
    order = []
    while result.parent is not None:
        order.append(result.event)
        result = result.parent
    # Reconstruct real trigger coordinates with the uncompressed walk graph.
    node = Node(tower.initial)
    for index in reversed(order):
        contacts, cells = tower.reach(node.state.done, node.state.at)
        candidates, groups = tower.neighborhood(node.state.done, node.state.at)
        packed_cells = {p for i, group in enumerate(tower.groups) if groups & (1 << i) for p in group}
        if set(cells) != packed_cells or contacts.keys() != dict(candidates).keys():
            raise ValueError("packed walk graph disagrees with the coordinate graph")
        origin, _ = contacts[index]
        successor = tower.resolve(node.state, index, origin)
        if successor is None:
            raise ValueError("packed route cannot be replayed")
        node = Node(successor, node, index)
    records = list(replay(tower, node))
    verify_records(tower, records)
    return records


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--width", type=int, default=800)
    parser.add_argument("--target-hp", type=int)
    parser.add_argument("--door-plan", type=Path,
                        help="restrict doors to those opened in an exported route")
    args = parser.parse_args()
    tower = PackedTower()
    doors = {i for i, event in enumerate(tower.events) if event.kind == "door"}
    priority = hard_priority
    if args.door_plan:
        records = json.loads(args.door_plan.read_text(encoding="utf-8-sig"))["回放"]
        selected = set()
        for row in records:
            if row["类别"] != "door":
                continue
            index = tower.event_at[tuple(row["事件位置"])]
            if index not in doors or tower.events[index].id != row["事件ID"]:
                parser.error(f"invalid door in plan: {row['事件位置']}")
            selected.add(index)
        doors = selected
        priority = fixed_plan_priority
    bound = ExitHPBound(tower)
    accept = None if args.target_hp is None else lambda state: bound(state) >= args.target_hp
    result, expanded = solve(tower, args.width, doors, priority=priority, accept=accept)
    if result is None:
        raise SystemExit(f"No matching hard-mode route at width {args.width}, {expanded} successors")
    records = unpack_route(tower, result)
    print(json.dumps({"难度": "困难", "束宽": args.width, "有效后继": expanded, "目标HP": args.target_hp,
                      "回放": records}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

"""Unified static Magic Tower Intermediate Representation (Layer 2) and Replay Oracle."""
from collections import deque
from dataclasses import dataclass
from functools import lru_cache

from .lightq_sample import DIRECTIONS, Node, State


class UnsupportedTowerError(ValueError):
    """Raised when a tower contains dynamic or unsupported mechanics for static IR."""


@dataclass(frozen=True)
class EventIR:
    """Normalized map interaction event in the unified static Magic Tower IR."""

    id: int
    at: tuple
    kind: str  # "monster" | "stat" | "hp" | "key" | "door" | "goal" | "talk"
    value: object
    name: str
    display_name: str = ""


class StaticTowerIR:
    """Engine-agnostic static Magic Tower representation with bitmask walk graph and Oracle."""

    def __init__(
        self,
        name,
        cells,
        portals,
        events,
        initial,
        boss_at,
        exit_at,
        objective="reach_goal",
        growth=(),
        difficulty="hard",
        use_ward=True,
        gate_at=None,
        sentry_events=frozenset(),
        key_names=("黄", "蓝", "红", "绿"),
        metadata=None,
    ):
        if objective not in ("full_clear", "reach_goal"):
            raise ValueError(f"Unsupported objective {objective!r}")
        self.name = name
        self.objective = objective
        self.difficulty = difficulty
        self.use_ward = use_ward
        self.growth = tuple(growth)
        self.key_names = tuple(key_names)
        self.initial = initial
        self.boss_at = boss_at
        self.exit_at = exit_at
        self.gate_at = gate_at
        self.sentry_events = frozenset(sentry_events)
        self.metadata = dict(metadata or {})

        self.cells = set(cells)
        self.cells.add(initial.at)
        self.portals = dict(portals)
        self.events = list(events)
        self.event_at = {e.at: i for i, e in enumerate(self.events)}

        if self.objective == "full_clear":
            self.required = sum(
                1 << i
                for i, e in enumerate(self.events)
                if e.kind in ("monster", "stat") and e.at != self.boss_at
            )
        else:
            self.required = 0

        self.sentries = sum(
            1 << i
            for i, e in enumerate(self.events)
            if (e.at[0], e.id) in self.sentry_events
        )

        self.neighbors = {}
        for pos in self.cells | self.event_at.keys():
            mid, x, y = pos
            self.neighbors[pos] = [
                ((mid, x + dx, y + dy), label)
                for dx, dy, label in DIRECTIONS
                if (mid, x + dx, y + dy) in self.cells or (mid, x + dx, y + dy) in self.event_at
            ]

        self._build_packed_graph()
        self._neighborhood_cache = lru_cache(maxsize=40000)(self._compute_neighborhood)

    def _build_packed_graph(self):
        blockers = {p: self.event_at[p] for p in self.cells if p in self.event_at}
        dynamic = blockers.keys() | ({self.gate_at} if self.gate_at is not None else set())
        links = {
            p: {
                self.portals.get(target, target)
                for target, _ in self.neighbors[p]
                if target in self.cells
            }
            for p in self.cells
        }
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
                        if (
                            target not in self.parts
                            and target not in dynamic
                            and current in links[target]
                        ):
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
                    if target in self.parts:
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
                if self.gate_at is not None and position == self.gate_at:
                    self.blocked.append((bit, self.sentries))

    def battle_loss(self, enemy, attack, defense, ward):
        """Compute HP loss for 7-tuple or 8-tuple static enemy templates."""
        if len(enemy) > 7:
            hp, enemy_attack, enemy_defense, _, first, magic, hits, solid_gap = enemy
        else:
            hp, enemy_attack, enemy_defense, _, first, magic, hits = enemy
            solid_gap = 0

        strike = attack - enemy_defense
        if strike <= 0:
            return None
        if solid_gap > 0 and strike > solid_gap:
            strike = solid_gap

        eff_ward = ward if self.use_ward else 0
        if self.difficulty == "easy":
            strike = int(strike * 1.12)
            eff_ward = eff_ward + (eff_ward // 2)

        if isinstance(magic, bool):
            retaliation = max(0, enemy_attack - (0 if magic else defense))
        else:
            magic_ratio = float(magic)
            def_eff = defense - int(defense * magic_ratio)
            retaliation = max(0, enemy_attack - def_eff)

        hits_taken = (hp - 1) // strike + first
        loss = max(0, hits_taken * hits * retaliation - eff_ward)
        if self.difficulty == "normal":
            return int(loss * 0.96)
        if self.difficulty == "easy":
            return int(loss * 0.90)
        return loss

    def reach(self, done, start):
        """Oriented walk + portal BFS returning ({event_idx: (origin, dir)}, parents)."""
        parents = {start: None}
        contacts = {}
        queue = deque([start])
        gate_closed = (done & self.sentries) != self.sentries
        while queue:
            at = queue.popleft()
            for target, direction in self.neighbors[at]:
                index = self.event_at.get(target)
                if index is not None and not (done & (1 << index)):
                    contacts.setdefault(index, (at, direction))
                    continue
                if target not in self.cells or (gate_closed and target == self.gate_at):
                    continue
                landing = self.portals.get(target, target)
                if landing not in parents and landing in self.cells:
                    parents[landing] = at, direction, target
                    queue.append(landing)
        return contacts, parents

    def _compute_neighborhood(self, done, start):
        blocked = 0
        for bit, required in self.blocked:
            if (done & required) != required:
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
        return tuple((i, p) for i, p in contacts.items() if not (done & (1 << i))), visited

    def neighborhood(self, done, start):
        return self._neighborhood_cache(done, start)

    def available(self, done, start):
        return self.neighborhood(done, start)[0]

    def resolve(self, state, index, origin):
        """Apply single interaction event at index from contact origin; return new State or None."""
        event = self.events[index]
        value = event.value
        at, hp, keys = origin, state.hp, state.keys
        attack, defense, ward, xp, rank = state.attack, state.defense, state.ward, state.xp, state.rank
        is_boss = event.at == self.boss_at

        if event.kind == "goal":
            if is_boss:
                if (state.done & self.required) != self.required:
                    return None
                at = self.exit_at
                if self.metadata.get("zero_keys_on_exit", False):
                    keys = (0, 0, 0) + keys[3:]
        elif event.kind == "monster":
            if is_boss and (state.done & self.required) != self.required:
                return None
            loss = self.battle_loss(value, attack, defense, ward)
            if loss is None or loss >= hp:
                return None
            hp -= loss
            xp += value[3]
            while rank < len(self.growth):
                threshold, a, d, m = self.growth[rank]
                if xp < threshold:
                    break
                xp -= threshold
                rank += 1
                attack += a
                defense += d
                ward += m
            if is_boss:
                at = self.exit_at
                if self.metadata.get("zero_keys_on_exit", False):
                    keys = (0, 0, 0) + keys[3:]
        elif event.kind == "stat":
            pairs = (value,) if isinstance(value[0], int) else value
            for stat, gain in pairs:
                if stat == 2:
                    attack += gain
                elif stat == 3:
                    defense += gain
                elif stat == 5:
                    ward += gain
                else:
                    raise ValueError(f"Unsupported stat {stat}")
        elif event.kind == "hp":
            hp += value
        elif event.kind == "key":
            color_idx, qty = (value, 1) if isinstance(value, int) else value
            count = keys[color_idx] + qty
            keys = keys[:color_idx] + (count,) + keys[color_idx + 1:]
        elif event.kind == "door":
            if not keys[value]:
                return None
            keys = keys[:value] + (keys[value] - 1,) + keys[value + 1:]

        return State(at, hp, attack, defense, ward, xp, rank, keys, state.done | (1 << index))

    def replay(self, end):
        """Reconstruct step-by-step walk & event replay records from search Node."""
        chain = []
        while end.parent is not None:
            chain.append(end)
            end = end.parent
        state = end.state
        for node in reversed(chain):
            contacts, parents = self.reach(state.done, state.at)
            origin, direction = contacts[node.event]
            moves = []
            at = origin
            while parents[at] is not None:
                source, step, target = parents[at]
                moves.append({"方向": step, "踏入": target, "抵达": at})
                at = source
            result = self.resolve(state, node.event, origin)
            if result != node.state:
                raise RuntimeError("replayed state differs from search", self.events[node.event])
            event = self.events[node.event]
            rec = {
                "步行": list(reversed(moves)),
                "起格": origin,
                "接触方向": direction,
                "事件位置": event.at,
                "事件ID": event.id,
                "事件": event.name,
                "类别": event.kind,
                "HP变化": result.hp - state.hp,
                "HP": result.hp,
                "攻": result.attack,
                "防": result.defense,
                "魔防": result.ward,
                "EXP": result.xp,
                "境界": result.rank,
                "钥匙": result.keys,
                "结算落点": result.at,
            }
            if event.kind == "monster" and event.display_name:
                rec["怪物名"] = event.display_name
            yield rec
            state = result
        if state.at != self.exit_at or (state.done & self.required) != self.required:
            raise RuntimeError("route did not finish the required objectives")

    def unpack_route(self, result):
        """Replay from search Node while verifying agreement with packed cell graph."""
        order = []
        cur = result
        while cur.parent is not None:
            order.append(cur.event)
            cur = cur.parent
        node = Node(self.initial)
        for index in reversed(order):
            contacts, cells = self.reach(node.state.done, node.state.at)
            candidates, groups = self.neighborhood(node.state.done, node.state.at)
            packed_cells = {
                p for i, group in enumerate(self.groups) if groups & (1 << i) for p in group
            }
            if set(cells) != packed_cells or contacts.keys() != dict(candidates).keys():
                raise ValueError("packed walk graph disagrees with coordinate graph")
            origin, _ = contacts[index]
            successor = self.resolve(node.state, index, origin)
            if successor is None:
                raise ValueError("packed route cannot be replayed")
            node = Node(successor, node, index)
        records = list(self.replay(node))
        self.verify_records(records)
        return records

    def verify_records(self, records):
        """Independent Replay Oracle walking exported inputs step-by-step."""
        state = self.initial
        counts = {"monster": 0, "stat": 0}
        lowest = state.hp
        for step, record in enumerate(records, 1):
            position = state.at
            for move in record["步行"]:
                target = tuple(move["踏入"])
                if (target, move["方向"]) not in self.neighbors[position]:
                    raise ValueError((step, "nonadjacent walk", position, target))
                index = self.event_at.get(target)
                if target not in self.cells or (index is not None and not (state.done & (1 << index))):
                    raise ValueError((step, "blocked walk", target))
                if self.gate_at is not None and target == self.gate_at and (state.done & self.sentries) != self.sentries:
                    raise ValueError((step, "guarded passage"))
                position = self.portals.get(target, target)
                if position != tuple(move["抵达"]):
                    raise ValueError((step, "incorrect stair landing", position))
            target = tuple(record["事件位置"])
            index = self.event_at[target]
            if (
                position != tuple(record["起格"])
                or (target, record["接触方向"]) not in self.neighbors[position]
                or (state.done & (1 << index))
                or self.events[index].id != record["事件ID"]
            ):
                raise ValueError((step, "invalid event input", target))
            previous_hp = state.hp
            state = self.resolve(state, index, position)
            if state is None or (
                state.hp,
                state.hp - previous_hp,
                state.attack,
                state.defense,
                state.ward,
                state.xp,
                state.rank,
                state.keys,
                state.at,
            ) != (
                record["HP"],
                record["HP变化"],
                record["攻"],
                record["防"],
                record["魔防"],
                record["EXP"],
                record["境界"],
                tuple(record["钥匙"]),
                tuple(record["结算落点"]),
            ):
                raise ValueError((step, "event result differs", target))
            kind = self.events[index].kind
            if kind in counts:
                counts[kind] += 1
            lowest = min(lowest, state.hp)
        if state.at != self.exit_at or (state.done & self.required) != self.required:
            raise ValueError("incomplete route")
        return state, counts, lowest

"""Hard-mode route finder for LightQ's three-floor 尖角塔 sample."""
from collections import deque
from dataclasses import dataclass
from functools import lru_cache
from heapq import heappop, heappush
import json
from pathlib import Path

from .rgss import load, string

DATA = Path(__file__).resolve().parents[1] / "光明崎岖第二公测版" / "Data"
DIRECTIONS = ((0, -1, "上"), (1, 0, "右"), (0, 1, "下"), (-1, 0, "左"))
KEYS = {"黄": 0, "蓝": 1, "红": 2}
# CE21 sets the initial threshold. CE24 adds to it on each promotion.
GROWTH = ((20, 1, 1, 5), (40, 2, 2, 5), (75, 4, 4, 10), (150, 7, 7, 20))


@dataclass(frozen=True)
class Event:
    id: int
    at: tuple
    kind: str
    value: object
    name: str


@dataclass(frozen=True)
class State:
    at: tuple = (9, 12, 13)
    hp: int = 100
    attack: int = 1
    defense: int = 0
    ward: int = 0
    xp: int = 0
    rank: int = 0
    keys: tuple = (0, 0, 0)
    done: int = 0


@dataclass
class Node:
    state: State
    parent: object = None
    event: int = -1


class Tower:
    maps = (9, 10, 11)
    initial = State()
    boss_at = (11, 12, 7)
    exit_at = (13, 12, 13)
    growth = GROWTH
    key_names = KEYS
    gate_at = (11, 12, 10)
    sentry_events = {(11, 19), (11, 22), (11, 23)}

    def __init__(self, data=DATA, difficulty="hard"):
        self.difficulty = difficulty
        tileset = load(data / "Tileset.rxdata")[1]
        enemies = load(data / "Enemy.rxdata")
        self.events = []
        self.portals = {}
        self.cells = set()
        for mid in self.maps:
            raw = load(data / f"Map{mid:03}.rxdata")
            for y in range(raw.height):
                for x in range(raw.width):
                    for z in (2, 1, 0):
                        tile = raw.data.at(x, y, z)
                        if tileset.passages.at(tile) & 15:
                            break
                        if tileset.priorities.at(tile) == 0:
                            self.cells.add((mid, x, y))
                            break
            for eid, event in sorted(raw.events.items()):
                self._read_event(mid, eid, event, enemies)
        self.event_at = {event.at: i for i, event in enumerate(self.events)}
        self.required = sum(1 << i for i, e in enumerate(self.events)
                            if e.kind in {"monster", "stat"} and e.at != self.boss_at)
        self.sentries = sum(1 << i for i, e in enumerate(self.events)
                            if (e.at[0], e.id) in self.sentry_events)
        self.neighbors = {}
        for pos in self.cells | self.event_at.keys():
            mid, x, y = pos
            self.neighbors[pos] = [((mid, x+dx, y+dy), label)
                                   for dx, dy, label in DIRECTIONS
                                   if (mid, x+dx, y+dy) in self.cells or
                                   (mid, x+dx, y+dy) in self.event_at]

    def _read_event(self, mid, eid, event, enemies):
        at = mid, event.x, event.y
        name = string(event.name)
        commands = event.pages[0].list
        transfers = [c.parameters for c in commands if c.code == 201]
        if transfers and at != self.boss_at:
            _, destination, x, y, _, _ = transfers[0]
            self.portals[at] = destination, x, y
            return
        if name.startswith("怪物"):
            enemy = enemies[int(name[2:])]
            marks = {i for i, v in enumerate(enemy.element_ranks.values) if v == 1}
            if marks - {5, 7, 8}:
                raise ValueError((mid, eid, marks))
            kind = "monster"
            value = (enemy.maxhp, enemy.atk, enemy.pdef, enemy.exp,
                     int(5 in marks), 7 in marks, enemy.eva if 8 in marks else 1)
        elif name == "宝石" and commands[0].code == 317:
            kind, value = "stat", (commands[0].parameters[1], commands[0].parameters[4])
        elif name == "血瓶" and commands[0].code == 311:
            kind, value = "hp", commands[0].parameters[3]
        elif len(name) == 3 and name[1:] == "钥匙" and name[0] in self.key_names:
            kind, value = "key", self.key_names[name[0]]
        elif len(name) == 2 and name[1] == "门" and name[0] in self.key_names:
            kind, value = "door", self.key_names[name[0]]
        elif (mid, eid) in {(9, 15), (11, 7)}:
            kind, value = "talk", None
        else:
            return
        self.events.append(Event(eid, at, kind, value, name))

    def reach(self, done, start):
        """Follow only real oriented walk/stair edges; keep contact origins."""
        parents = {start: None}
        contacts = {}
        queue = deque([start])
        gate_closed = done & self.sentries != self.sentries
        while queue:
            at = queue.popleft()
            for target, direction in self.neighbors[at]:
                index = self.event_at.get(target)
                if index is not None and not done & (1 << index):
                    contacts.setdefault(index, (at, direction))
                    continue
                if target not in self.cells or (gate_closed and target == self.gate_at):
                    continue
                landing = self.portals.get(target, target)
                if landing not in parents:
                    parents[landing] = at, direction, target
                    queue.append(landing)
        return contacts, parents

    @lru_cache(maxsize=4096)
    def neighborhood(self, done, start):
        contacts, reachable = self.reach(done, start)
        return tuple((i, at) for i, (at, _) in contacts.items()), frozenset(reachable)

    def available(self, done, start):
        return self.neighborhood(done, start)[0]

    def battle_loss(self, enemy, attack, defense, ward, hero_hp=0):
        hp, enemy_attack, enemy_defense, _, first, magic, hits = enemy
        strike = attack - enemy_defense
        if strike <= 0:
            return None
        retaliation = max(0, enemy_attack - (0 if magic else defense))
        if self.difficulty == "easy":
            strike = int(strike * 1.12)
            ward += ward // 2
        loss = max(0, ((hp - 1) // strike + first) * hits * retaliation - ward)
        if self.difficulty == "normal":
            return int(loss * .96)
        if self.difficulty == "easy":
            return int(loss * .90)
        return loss

    def resolve(self, state, index, origin):
        event = self.events[index]
        value = event.value
        at, hp, keys = origin, state.hp, state.keys
        attack, defense, ward, xp, rank = state.attack, state.defense, state.ward, state.xp, state.rank
        if event.kind == "monster":
            boss = event.at == self.boss_at
            if boss and state.done & self.required != self.required:
                return None
            # S104 L383–385 sets $zhaohuanno=true for a standalone encounter.
            # The hard-mode branch therefore leaves the initial ward reduction in place.
            loss = self.battle_loss(value, attack, defense, ward)
            if loss is None or loss >= hp:
                return None
            hp -= loss
            xp += value[3]
            # CE17 -> CE23/24, at the stable input boundary after this battle.
            while rank < len(self.growth):
                threshold, a, d, m = self.growth[rank]
                if xp < threshold:
                    break
                xp -= threshold
                rank += 1
                attack += a
                defense += d
                ward += m
            if boss:
                at, keys = self.exit_at, (0, 0, 0)+keys[3:]
        elif event.kind == "stat":
            stat, gain = value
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
        elif event.kind in {"key", "door"}:
            if event.kind == "door" and not keys[value]:
                return None
            count = keys[value] + (1 if event.kind == "key" else -1)
            keys = keys[:value] + (count,) + keys[value+1:]
        return State(at, hp, attack, defense, ward, xp, rank, keys, state.done | (1 << index))


def score(node):
    s = node.state
    return s.hp + 50*s.attack + 38*s.defense + 6*s.xp + sum(
        weight*min(count, 3) for weight, count in zip((33, 80, 38), s.keys))


def collect_free(tower, node, resolve=None):
    """Take reachable pickups and zero-loss non-boss fights before branching."""
    if resolve is None:
        resolve = tower.resolve
    while True:
        s = node.state
        for index, origin in tower.available(s.done, s.at):
            event = tower.events[index]
            if event.kind == "door" or event.at == tower.boss_at:
                continue
            successor = resolve(s, index, origin)
            if successor is not None and successor.hp >= s.hp:
                node = Node(successor, node, index)
                break
        else:
            return node


def door_plans(tower):
    """Propose door sets by temporarily ignoring combat losses."""
    doors = {i: e for i, e in enumerate(tower.events) if e.kind == "door"}
    keys = {i: e for i, e in enumerate(tower.events) if e.kind == "key"}
    boss = tower.event_at[tower.boss_at]
    seen = set()
    pending = []

    def enqueue(done, opened):
        while True:
            contacts, _ = tower.reach(done, tower.initial.at)
            grown = done | sum(1 << i for i in contacts if i not in doors and i != boss)
            if grown == done:
                break
            done = grown
        if done not in seen:
            seen.add(done)
            progress = (done & tower.required).bit_count()
            heappush(pending, (-progress, len(opened), opened, done, contacts))

    enqueue(tower.initial.done, ())
    while pending:
        _, _, opened, done, contacts = heappop(pending)
        if done & tower.required == tower.required and boss in contacts:
            yield frozenset(opened)
        inventory = list(tower.initial.keys)
        for i, event in keys.items():
            if done & (1 << i):
                inventory[event.value] += 1
        for i in opened:
            inventory[doors[i].value] -= 1
        for i in contacts:
            if i in doors and inventory[doors[i].value] > 0:
                enqueue(done | (1 << i), opened + (i,))


class SearchExpired(Exception):
    pass


def solve(tower, width, allowed_doors, priority=score, accept=None,
          budget=None, on_solution=None, extra_door=False):
    """Find a first route, or stream routes until the supplied callback stops."""
    resolve = tower.resolve if budget is None else budget.resolve
    try:
        layer = [collect_free(tower, Node(tower.initial), resolve)]
    except SearchExpired:
        return None, 0
    best = None
    expanded = 0
    door_mask = sum(1 << i for i in allowed_doors)
    extra_mask = (sum(1 << i for i, event in enumerate(tower.events)
                      if event.kind == "door") & ~door_mask) if extra_door else 0
    signature_mask = door_mask | extra_mask
    for _ in range(len(tower.events)):
        following = {}
        for node in layer:
            state = node.state
            extra_available = extra_mask and not state.done & extra_mask
            for index, at in tower.available(state.done, state.at):
                if tower.events[index].kind == "door" and index not in allowed_doors:
                    if not extra_available:
                        continue
                try:
                    new = resolve(state, index, at)
                except SearchExpired:
                    return best, expanded
                if new is None or (accept is not None and not accept(new)):
                    continue
                expanded += 1
                candidate = Node(new, node, index)
                if new.at == tower.exit_at:
                    if best is None or new.hp > best.state.hp:
                        best = candidate
                    if on_solution is None or on_solution(candidate):
                        return best, expanded
                    continue
                try:
                    candidate = collect_free(tower, candidate, resolve)
                except SearchExpired:
                    return best, expanded
                new = candidate.state
                if accept is not None and not accept(new):
                    continue
                # Equal directed closures include both starts, so each can reach the other.
                key = new.done, tower.neighborhood(new.done, new.at)[1]
                old = following.get(key)
                if old is None or old.state.hp < new.hp:
                    following[key] = candidate
        if not following:
            break
        ranked = sorted(following.values(), key=priority, reverse=True)
        group_size = {}
        layer = []
        for candidate in ranked:
            signature = candidate.state.done & signature_mask
            if group_size.get(signature, 0) >= max(width // 20, 1):
                continue
            group_size[signature] = group_size.get(signature, 0) + 1
            layer.append(candidate)
            if len(layer) == width:
                break
    return best, expanded


def find_route(tower, width, max_plans=12):
    from itertools import islice

    expanded = 0
    # First try retaining the valid blue-door choice while letting red and
    # yellow choices compete during the resource search.
    loose_plans = set()
    for count, doors in enumerate(islice(door_plans(tower), max_plans), 1):
        loose = frozenset(i for i, e in enumerate(tower.events)
                          if e.kind == "door" and (e.value != 1 or i in doors))
        for allowed in (loose, doors):
            if allowed in loose_plans:
                continue
            loose_plans.add(allowed)
            end, attempts = solve(tower, width, allowed)
            expanded += attempts
            if end is not None:
                return end, expanded, count
    return None, expanded, max_plans


def replay(tower, end):
    chain = []
    while end.parent is not None:
        chain.append(end)
        end = end.parent
    state = end.state
    for node in reversed(chain):
        contacts, parents = tower.reach(state.done, state.at)
        origin, direction = contacts[node.event]
        moves = []
        at = origin
        while parents[at] is not None:
            source, step, target = parents[at]
            moves.append({"方向": step, "踏入": target, "抵达": at})
            at = source
        result = tower.resolve(state, node.event, origin)
        if result != node.state:
            raise RuntimeError("replayed state differs from search", tower.events[node.event])
        event = tower.events[node.event]
        yield {"步行": list(reversed(moves)), "起格": origin, "接触方向": direction,
               "事件位置": event.at, "事件ID": event.id, "事件": event.name,
               "类别": event.kind, "HP变化": result.hp-state.hp,
               "HP": result.hp, "攻": result.attack, "防": result.defense, "魔防": result.ward,
               "EXP": result.xp, "境界": result.rank, "钥匙": result.keys, "结算落点": result.at}
        state = result
    if state.at != tower.exit_at or state.done & tower.required != tower.required:
        raise RuntimeError("route did not finish the required objectives")


def verify_records(tower, records):
    """Walk the exported inputs without regenerating the search's paths."""
    state = tower.initial
    counts = {"monster": 0, "stat": 0}
    lowest = state.hp
    for step, record in enumerate(records, 1):
        position = state.at
        for move in record["步行"]:
            target = tuple(move["踏入"])
            if (target, move["方向"]) not in tower.neighbors[position]:
                raise ValueError((step, "nonadjacent walk", position, target))
            index = tower.event_at.get(target)
            if target not in tower.cells or (index is not None and not state.done & (1 << index)):
                raise ValueError((step, "blocked walk", target))
            if target == tower.gate_at and state.done & tower.sentries != tower.sentries:
                raise ValueError((step, "guarded passage"))
            position = tower.portals.get(target, target)
            if position != tuple(move["抵达"]):
                raise ValueError((step, "incorrect stair landing", position))
        target = tuple(record["事件位置"])
        index = tower.event_at[target]
        if (position != tuple(record["起格"]) or
                (target, record["接触方向"]) not in tower.neighbors[position] or
                state.done & (1 << index) or tower.events[index].id != record["事件ID"]):
            raise ValueError((step, "invalid event input", target))
        previous_hp = state.hp
        state = tower.resolve(state, index, position)
        if state is None or (state.hp, state.hp - previous_hp, state.attack, state.defense,
                             state.ward, state.xp, state.rank, state.keys, state.at) != (
                                 record["HP"], record["HP变化"], record["攻"], record["防"],
                                 record["魔防"], record["EXP"], record["境界"],
                                 tuple(record["钥匙"]), tuple(record["结算落点"])):
            raise ValueError((step, "event result differs", target))
        kind = tower.events[index].kind
        if kind in counts:
            counts[kind] += 1
        lowest = min(lowest, state.hp)
    if state.at != tower.exit_at or state.done & tower.required != tower.required:
        raise ValueError("incomplete route")
    return state, counts, lowest


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--width", type=int, default=600)
    parser.add_argument("--difficulty", choices=("hard", "normal", "easy"), default="hard")
    parser.add_argument("--replay", type=Path)
    args = parser.parse_args()
    if args.replay:
        document = json.loads(args.replay.read_text(encoding="utf-8-sig"))
        difficulty = {"困难": "hard", "普通": "normal", "简单": "easy"}[document["难度"]]
        print(verify_records(Tower(difficulty=difficulty), document["回放"]))
        raise SystemExit
    tower = Tower(difficulty=args.difficulty)
    end, expanded, plans = find_route(tower, args.width)
    if end is None:
        raise SystemExit(f"No route at width {args.width}, {expanded} valid successors")
    records = list(replay(tower, end))
    verify_records(tower, records)
    mode = {"hard": "困难", "normal": "普通", "easy": "简单"}[args.difficulty]
    print(json.dumps({"难度": mode, "有效后继": expanded, "束宽": args.width, "检查门组合": plans,
                      "回放": records}, ensure_ascii=False, indent=2))

"""Dynamic Mechanics IR v2 (switches, active items, aura zones, blood pool, skills) & solver."""
from collections import deque
from dataclasses import dataclass, replace
from time import perf_counter


@dataclass(frozen=True)
class DynamicEvent:
    id: int
    at: tuple[int, int, int]
    kind: str  # monster, key, door, stat, hp, switch, switch_door, item, goal
    value: object
    name: str
    requires_switch: int = 0  # bitmask of switches required before interacting/passing


@dataclass(frozen=True)
class ActiveItemSpec:
    name: str
    kind: str  # "double_hp", "pickaxe", "mirror_jump", "compass", "heal_flat"
    value: int = 0
    consumable: bool = True


@dataclass(frozen=True)
class SkillSpec:
    name: str
    kind: str  # "next_battle_atk", "next_battle_shield", "heal"
    value: int
    cooldown: int


@dataclass(frozen=True)
class DynamicState:
    at: tuple[int, int, int]
    hp: int
    attack: int
    defense: int
    keys: tuple[int, ...] = (0, 0, 0)
    done: int = 0
    switches: int = 0
    items: tuple[int, ...] = ()
    blood_pool: int = 0
    cooldowns: tuple[int, ...] = ()
    buff_atk: int = 0
    buff_shield: int = 0
    visited_floors: int = 0


@dataclass(frozen=True)
class DynamicNode:
    state: DynamicState
    parent: "DynamicNode | None" = None
    action: object = None


class DynamicTower:
    """Extensible dynamic Magic Tower model for StarTower / Chronicle of Scarlet style mechanics."""

    def __init__(
        self,
        name: str,
        cells: set[tuple[int, int, int]],
        events: list[DynamicEvent],
        initial: DynamicState,
        goal_at: tuple[int, int, int],
        *,
        portals: dict[tuple[int, int, int], tuple[int, int, int]] | None = None,
        aura_zones: dict[tuple[int, int, int], int] | None = None,
        aura_nonlethal: bool = False,
        item_specs: tuple[ActiveItemSpec, ...] = (),
        skill_specs: tuple[SkillSpec, ...] = (),
        floor_bounds: dict[int, tuple[int, int]] | None = None,
        floor_entries: dict[int, tuple[int, int, int]] | None = None,
    ):
        self.name = name
        self.cells = frozenset(cells)
        self.events = tuple(events)
        self.event_at = {ev.at: i for i, ev in enumerate(self.events)}
        self.initial = replace(
            initial,
            visited_floors=initial.visited_floors | (1 << initial.at[0]),
        )
        self.goal_at = goal_at
        self.portals = dict(portals or {})
        self.aura_zones = dict(aura_zones or {})
        self.aura_nonlethal = aura_nonlethal
        self.item_specs = tuple(item_specs)
        self.skill_specs = tuple(skill_specs)
        self.floor_bounds = dict(floor_bounds or {})
        self.floor_entries = dict(floor_entries or {})
        self.goal_index = self.event_at[goal_at]

        self.neighbors = {}
        for pos in self.cells:
            f, x, y = pos
            adj = []
            for dx, dy, direction in ((0, -1, "上"), (0, 1, "下"), (-1, 0, "左"), (1, 0, "右")):
                nxt = (f, x + dx, y + dy)
                if nxt in self.cells:
                    adj.append((nxt, direction))
            self.neighbors[pos] = tuple(adj)

    @staticmethod
    def battle_loss(monster_val, attack, defense, *, buff_atk=0, buff_shield=0):
        hp, m_atk, m_def = monster_val[0], monster_val[1], monster_val[2]
        eff_atk = attack + buff_atk
        if eff_atk <= m_def:
            return None
        hits_taken = (hp - 1) // (eff_atk - m_def)
        retal = max(0, m_atk - defense)
        return max(0, hits_taken * retal - buff_shield)

    def _tick_cooldowns(self, cooldowns):
        if not cooldowns:
            return ()
        return tuple(max(0, c - 1) for c in cooldowns)

    def _apply_aura(self, hp: int, aura_cost: int) -> int:
        if aura_cost <= 0:
            return hp
        if self.aura_nonlethal:
            return max(1, hp - aura_cost)
        return hp - aura_cost

    def _is_passable(self, pos, done, switches):
        idx = self.event_at.get(pos)
        if idx is None:
            return True
        if done & (1 << idx):
            return True
        ev = self.events[idx]
        if ev.kind == "switch_door" and (switches & ev.requires_switch) == ev.requires_switch:
            return True
        return False

    def reach(self, state: DynamicState):
        """Shortest aura-damage path to every reachable event contact from state.at."""
        # Dijkstra over walkable cells minimizing aura_zone HP loss
        import heapq

        dist = {state.at: 0}
        pq = [(0, state.at)]
        contacts = {}
        while pq:
            cost, pos = heapq.heappop(pq)
            if cost > dist[pos]:
                continue
            for nxt, direction in self.neighbors[pos]:
                idx = self.event_at.get(nxt)
                if idx is not None and not self._is_passable(nxt, state.done, state.switches):
                    if idx not in contacts or cost < contacts[idx][0]:
                        contacts[idx] = (cost, pos, direction)
                    continue
                step_cost = cost + self.aura_zones.get(nxt, 0)
                landed = self.portals.get(nxt, nxt)
                if step_cost < dist.get(landed, 10**9):
                    dist[landed] = step_cost
                    heapq.heappush(pq, (step_cost, landed))
        return contacts, dist

    def resolve_event(self, state: DynamicState, idx: int, aura_cost: int):
        if state.done & (1 << idx):
            return None
        ev = self.events[idx]
        if ev.requires_switch and (state.switches & ev.requires_switch) != ev.requires_switch:
            return None
        hp_after_walk = self._apply_aura(state.hp, aura_cost)
        if hp_after_walk <= 0:
            return None

        done = state.done | (1 << idx)
        landed = self.portals.get(ev.at, ev.at)
        visited = state.visited_floors | (1 << landed[0])
        cds = state.cooldowns

        if ev.kind == "monster":
            loss = self.battle_loss(
                ev.value, state.attack, state.defense,
                buff_atk=state.buff_atk, buff_shield=state.buff_shield,
            )
            if loss is None or hp_after_walk <= loss:
                return None
            return replace(
                state,
                at=landed,
                hp=hp_after_walk - loss,
                done=done,
                visited_floors=visited,
                cooldowns=self._tick_cooldowns(cds),
                buff_atk=0,
                buff_shield=0,
            )
        if ev.kind == "door":
            color = ev.value
            if state.keys[color] <= 0:
                return None
            keys = list(state.keys)
            keys[color] -= 1
            return replace(state, at=landed, hp=hp_after_walk, keys=tuple(keys), done=done, visited_floors=visited)
        if ev.kind == "key":
            color = ev.value
            keys = list(state.keys)
            keys[color] += 1
            return replace(state, at=landed, hp=hp_after_walk, keys=tuple(keys), done=done, visited_floors=visited)
        if ev.kind == "stat":
            stat_id, gain = ev.value
            if stat_id == 2:
                return replace(state, at=landed, hp=hp_after_walk, attack=state.attack + gain, done=done, visited_floors=visited)
            return replace(state, at=landed, hp=hp_after_walk, defense=state.defense + gain, done=done, visited_floors=visited)
        if ev.kind == "hp":
            return replace(state, at=landed, hp=hp_after_walk + ev.value, done=done, visited_floors=visited)
        if ev.kind == "switch":
            return replace(state, at=landed, hp=hp_after_walk, switches=state.switches | (1 << ev.value), done=done, visited_floors=visited)
        if ev.kind == "item":
            item_idx, qty = ev.value
            items = list(state.items)
            items[item_idx] += qty
            return replace(state, at=landed, hp=hp_after_walk, items=tuple(items), done=done, visited_floors=visited)
        if ev.kind == "goal":
            return replace(state, at=landed, hp=hp_after_walk, done=done, visited_floors=visited)
        return None

    def resolve_active_item(self, state: DynamicState, item_idx: int, *, target_floor: int | None = None):
        if item_idx < 0 or item_idx >= len(self.item_specs) or state.items[item_idx] <= 0:
            return None
        spec = self.item_specs[item_idx]
        items = list(state.items)
        if spec.consumable:
            items[item_idx] -= 1
        new_items = tuple(items)
        if spec.kind == "double_hp":
            return replace(state, hp=state.hp * 2, items=new_items)
        if spec.kind == "heal_flat":
            return replace(state, hp=state.hp + spec.value, items=new_items)
        if spec.kind == "mirror_jump":
            f, x, y = state.at
            if f not in self.floor_bounds:
                return None
            max_x, max_y = self.floor_bounds[f]
            target = (f, max_x - x, max_y - y)
            if target not in self.cells or not self._is_passable(target, state.done, state.switches):
                return None
            if target == state.at:
                return None
            return replace(state, at=target, items=new_items)
        if spec.kind == "compass":
            if target_floor is None or target_floor == state.at[0]:
                return None
            if not (state.visited_floors & (1 << target_floor)):
                return None
            entry = self.floor_entries.get(target_floor)
            if entry is None or entry not in self.cells or not self._is_passable(entry, state.done, state.switches):
                return None
            return replace(state, at=entry, items=new_items)
        return None

    def resolve_blood_pool(self, state: DynamicState, amount: int):
        if amount <= 0 or state.blood_pool < amount:
            return None
        return replace(state, hp=state.hp + amount, blood_pool=state.blood_pool - amount)

    def resolve_skill(self, state: DynamicState, skill_idx: int):
        if skill_idx < 0 or skill_idx >= len(self.skill_specs):
            return None
        if state.cooldowns[skill_idx] > 0:
            return None
        spec = self.skill_specs[skill_idx]
        cds = list(state.cooldowns)
        cds[skill_idx] = spec.cooldown
        if spec.kind == "next_battle_atk":
            if state.buff_atk >= spec.value:
                return None
            return replace(state, buff_atk=state.buff_atk + spec.value, cooldowns=tuple(cds))
        if spec.kind == "next_battle_shield":
            if state.buff_shield >= spec.value:
                return None
            return replace(state, buff_shield=state.buff_shield + spec.value, cooldowns=tuple(cds))
        if spec.kind == "heal":
            return replace(state, hp=state.hp + spec.value, cooldowns=tuple(cds))
        return None

    def is_goal(self, state: DynamicState) -> bool:
        return bool(state.done & (1 << self.goal_index))

    def verify_actions(self, actions):
        """Independent Replay Oracle for DynamicTower action sequences."""
        state = self.initial
        lowest = state.hp
        for step, act in enumerate(actions, 1):
            kind = act[0]
            if kind == "event":
                idx = act[1]
                contacts, _ = self.reach(state)
                if idx not in contacts:
                    raise ValueError((step, "unreachable_event", idx))
                aura_cost = contacts[idx][0]
                nxt = self.resolve_event(state, idx, aura_cost)
            elif kind == "item":
                target_floor = act[2] if len(act) > 2 else None
                nxt = self.resolve_active_item(state, act[1], target_floor=target_floor)
            elif kind == "blood_pool":
                nxt = self.resolve_blood_pool(state, act[1])
            elif kind == "skill":
                nxt = self.resolve_skill(state, act[1])
            else:
                raise ValueError((step, "unknown_action", act))
            if nxt is None or nxt.hp <= 0:
                raise ValueError((step, "illegal_action", act))
            state = nxt
            lowest = min(lowest, state.hp)
        if not self.is_goal(state):
            raise ValueError("incomplete_dynamic_route")
        return state, lowest


def solve_dynamic_tower(tower: DynamicTower, *, seconds=5.0, width=200):
    """Budgeted beam search over DynamicTower states."""
    deadline = perf_counter() + seconds
    root = DynamicNode(tower.initial)
    if tower.is_goal(root.state):
        return root, []

    frontier = [root]
    best_goal = None
    seen = {}

    def state_key(s: DynamicState):
        return (
            s.at, s.done, s.switches, s.keys, s.items,
            s.blood_pool, s.cooldowns, s.buff_atk, s.buff_shield, s.visited_floors,
        )

    def score(s: DynamicState):
        return s.hp + 25 * s.attack + 25 * s.defense + 40 * s.done.bit_count() + 60 * s.switches.bit_count()

    seen[state_key(root.state)] = root.state.hp

    while frontier and perf_counter() < deadline:
        next_layer = []
        for node in frontier:
            if perf_counter() >= deadline:
                break
            st = node.state
            contacts, _ = tower.reach(st)

            # 1. Event interactions
            for idx, (aura_cost, _origin, _dir) in contacts.items():
                nxt = tower.resolve_event(st, idx, aura_cost)
                if nxt is None:
                    continue
                child = DynamicNode(nxt, node, ("event", idx))
                if tower.is_goal(nxt):
                    if best_goal is None or nxt.hp > best_goal.state.hp:
                        best_goal = child
                    continue
                k = state_key(nxt)
                if nxt.hp > seen.get(k, -1):
                    seen[k] = nxt.hp
                    next_layer.append(child)

            # 2. Active items (including multi-floor compass warps)
            for item_idx, spec in enumerate(tower.item_specs):
                if spec.kind == "compass":
                    for target_floor in tower.floor_entries:
                        nxt = tower.resolve_active_item(st, item_idx, target_floor=target_floor)
                        if nxt is None:
                            continue
                        k = state_key(nxt)
                        if nxt.hp > seen.get(k, -1):
                            seen[k] = nxt.hp
                            next_layer.append(DynamicNode(nxt, node, ("item", item_idx, target_floor)))
                else:
                    nxt = tower.resolve_active_item(st, item_idx)
                    if nxt is None:
                        continue
                    k = state_key(nxt)
                    if nxt.hp > seen.get(k, -1):
                        seen[k] = nxt.hp
                        next_layer.append(DynamicNode(nxt, node, ("item", item_idx)))

            # 3. Blood pool (draw full remaining pool when needed)
            if st.blood_pool > 0:
                nxt = tower.resolve_blood_pool(st, st.blood_pool)
                if nxt is not None:
                    k = state_key(nxt)
                    if nxt.hp > seen.get(k, -1):
                        seen[k] = nxt.hp
                        next_layer.append(DynamicNode(nxt, node, ("blood_pool", st.blood_pool)))

            # 4. Active skills
            for skill_idx in range(len(tower.skill_specs)):
                nxt = tower.resolve_skill(st, skill_idx)
                if nxt is None:
                    continue
                k = state_key(nxt)
                if nxt.hp > seen.get(k, -1):
                    seen[k] = nxt.hp
                    next_layer.append(DynamicNode(nxt, node, ("skill", skill_idx)))

        next_layer.sort(key=lambda n: score(n.state), reverse=True)
        frontier = next_layer[:width]

    if best_goal is None:
        return None, []

    actions = []
    cur = best_goal
    while cur.parent is not None:
        actions.append(cur.action)
        cur = cur.parent
    actions.reverse()
    return best_goal, actions

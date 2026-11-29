"""Core domain model for Chronicle of Scarlet (绯红编年史): characters, weapons, map/battle skills, hazards & undo stack."""
from collections import deque
from dataclasses import dataclass, replace
import heapq

from .combat import MonsterTraits, compute_battle_loss, select_best_weapon


@dataclass(frozen=True)
class TalentNode:
    """Passive talent node modifying combat or economy parameters."""
    id: str
    name: str
    atk_flat: int = 0
    def_flat: int = 0
    shield_flat: int = 0
    speed_flat: int = 0
    atk_pct: float = 0.0
    def_pct: float = 0.0
    damage_reduction_pct: float = 0.0
    lifesteal_on_kill: int = 0
    mp_on_kill: int = 0
    blood_pool_bonus_pct: float = 0.0


@dataclass(frozen=True)
class EquipmentItem:
    """Equipped or swappable gear piece contributing stats and passive combat modifiers."""
    id: str
    slot: str  # "weapon", "armor", "accessory"
    name: str
    atk_flat: int = 0
    def_flat: int = 0
    speed_flat: int = 0
    shield_per_battle: int = 0
    armor_pierce_pct: float = 0.0
    lifesteal_on_kill: int = 0
    nuke_bonus: int = 0


@dataclass(frozen=True)
class BuildModifiers:
    """Aggregated effective modifiers from active equipment and talents."""
    atk_flat: int = 0
    def_flat: int = 0
    shield_flat: int = 0
    speed_flat: int = 0
    atk_pct: float = 0.0
    def_pct: float = 0.0
    shield_per_battle: int = 0
    armor_pierce_pct: float = 0.0
    damage_reduction_pct: float = 0.0
    lifesteal_on_kill: int = 0
    mp_on_kill: int = 0
    blood_pool_bonus_pct: float = 0.0
    nuke_bonus: int = 0

    @classmethod
    def aggregate(cls, equipments=(), talents=()):
        atk_flat = sum(e.atk_flat for e in equipments) + sum(t.atk_flat for t in talents)
        def_flat = sum(e.def_flat for e in equipments) + sum(t.def_flat for t in talents)
        shield_flat = sum(t.shield_flat for t in talents)
        speed_flat = sum(e.speed_flat for e in equipments) + sum(t.speed_flat for t in talents)
        atk_pct = sum(t.atk_pct for t in talents)
        def_pct = sum(t.def_pct for t in talents)
        shield = sum(e.shield_per_battle for e in equipments)
        pierce = min(1.0, sum(e.armor_pierce_pct for e in equipments))
        dr = min(0.9, sum(t.damage_reduction_pct for t in talents))
        lifesteal = sum(e.lifesteal_on_kill for e in equipments) + sum(t.lifesteal_on_kill for t in talents)
        mp_on_kill = sum(t.mp_on_kill for t in talents)
        bp_bonus = sum(t.blood_pool_bonus_pct for t in talents)
        nuke = sum(e.nuke_bonus for e in equipments)
        return cls(
            atk_flat=atk_flat,
            def_flat=def_flat,
            shield_flat=shield_flat,
            speed_flat=speed_flat,
            atk_pct=atk_pct,
            def_pct=def_pct,
            shield_per_battle=shield,
            armor_pierce_pct=pierce,
            damage_reduction_pct=dr,
            lifesteal_on_kill=lifesteal,
            mp_on_kill=mp_on_kill,
            blood_pool_bonus_pct=bp_bonus,
            nuke_bonus=nuke,
        )

    def with_weapon(self, weapon: EquipmentItem | None) -> "BuildModifiers":
        if weapon is None:
            return self
        return replace(
            self,
            atk_flat=self.atk_flat + weapon.atk_flat,
            def_flat=self.def_flat + weapon.def_flat,
            speed_flat=self.speed_flat + weapon.speed_flat,
            shield_per_battle=self.shield_per_battle + weapon.shield_per_battle,
            armor_pierce_pct=min(1.0, self.armor_pierce_pct + weapon.armor_pierce_pct),
            lifesteal_on_kill=self.lifesteal_on_kill + weapon.lifesteal_on_kill,
            nuke_bonus=self.nuke_bonus + weapon.nuke_bonus,
        )


@dataclass(frozen=True)
class ScarletSkill:
    """Active battle skill bound to Q / W / E slot."""
    slot: str  # "Q", "W", "E"
    name: str
    kind: str  # "atk_buff", "shield", "nuke", "pierce_buff", "heal"
    value: int
    cooldown: int
    blood_point_cost: int = 0
    mp_cost: int = 0
    pct_value: float = 0.0


@dataclass(frozen=True)
class MapSkillSpec:
    """Character-specific overworld map skill (wall break, hazard disarm, map snipe)."""
    id: str
    character: str
    name: str
    kind: str  # "wall_break", "disarm_hazard", "snipe"
    mp_cost: int = 0
    blood_point_cost: int = 0
    value: int = 0  # flat damage for snipe


@dataclass(frozen=True)
class ScarletEnemy:
    """Enemy definition in a Chronicle of Scarlet campaign or challenge map."""
    name: str
    hp: int
    attack: int
    defense: int
    gold: int = 0
    xp: int = 0
    first_strike: int = 0
    magic_pierce: float = 0.0
    multi_hit: int = 1
    boss: bool = False
    traits: MonsterTraits | None = None

    def effective_traits(self) -> MonsterTraits:
        if self.traits is not None:
            return self.traits
        return MonsterTraits(
            first_strike=self.first_strike,
            magic_pierce=self.magic_pierce,
            multi_hit=self.multi_hit,
        )


@dataclass(frozen=True)
class ScarletEvent:
    """Interactive tile event on a local Scarlet campaign or challenge map."""
    id: int
    at: tuple[int, int, int]
    kind: str  # "monster", "key", "door", "stat", "hp", "mp", "blood_pool", "blood_point", "goal"
    value: object
    name: str


@dataclass(frozen=True)
class ScarletState:
    """Live hero state snapshot aligned with Scarlet HUD (HP/MP/BloodPool/ATK/DEF/Shield/Speed/4 Keys)."""
    at: tuple[int, int, int]
    hp: int
    max_hp: int
    base_attack: int
    base_defense: int
    base_shield: int = 0
    speed: int = 0
    mp: int = 0
    max_mp: int = 12
    keys: tuple[int, ...] = (0, 0, 0, 0)
    gold: int = 0
    xp: int = 0
    blood_pool: int = 0
    blood_points: int = 0
    done: int = 0
    broken_walls: int = 0
    cleared_hazards: int = 0
    sniped_monsters: int = 0  # bitmask of monsters weakened by map snipe
    cooldowns: tuple[int, int, int] = (0, 0, 0)
    buff_atk: int = 0
    buff_shield: int = 0
    buff_pierce: float = 0.0
    buff_nuke: int = 0

    def effective_stats(self, mods: BuildModifiers):
        atk = int((self.base_attack + mods.atk_flat) * (1.0 + mods.atk_pct)) + self.buff_atk
        dfn = int((self.base_defense + mods.def_flat) * (1.0 + mods.def_pct))
        return max(0, atk), max(0, dfn)


class UndoStack:
    """Tracks up to 50 undoable key actions (matching Chronicle of Scarlet's A / Backspace undo)."""

    def __init__(self, initial: ScarletState, *, max_depth: int = 50):
        self.max_depth = max_depth
        self._history: list[tuple[ScarletState, str]] = [(initial, "init")]

    @property
    def current(self) -> ScarletState:
        return self._history[-1][0]

    @property
    def depth(self) -> int:
        return len(self._history) - 1

    def push(self, state: ScarletState, action_label: str) -> None:
        self._history.append((state, action_label))
        if len(self._history) > self.max_depth + 1:
            self._history.pop(0)

    def undo(self) -> ScarletState | None:
        if len(self._history) <= 1:
            return None
        self._history.pop()
        return self.current


class ScarletRegion:
    """Local campaign or fixed-start Challenge Mode region with weapons, map skills, hazards & monsters."""

    def __init__(
        self,
        name: str,
        cells: set[tuple[int, int, int]],
        events: list[ScarletEvent],
        initial: ScarletState,
        goal_at: tuple[int, int, int],
        *,
        character: str = "芙兰朵露",
        skills: tuple[ScarletSkill, ...] = (),
        map_skills: tuple[MapSkillSpec, ...] = (),
        weapons: tuple[EquipmentItem, ...] = (),
        mods: BuildModifiers = BuildModifiers(),
        breakable_walls: tuple[tuple[int, int, int], ...] = (),
        hazards: dict[tuple[int, int, int], int] | None = None,
        portals: dict[tuple[int, int, int], tuple[int, int, int]] | None = None,
        objective: str = "reach_goal",  # "reach_goal" or "full_clear"
        snipe_damage: int = 0,
    ):
        self.name = name
        self.character = character
        self.breakable_walls = tuple(breakable_walls)
        self.wall_at = {pos: i for i, pos in enumerate(self.breakable_walls)}
        self.hazards = dict(hazards or {})
        self.hazard_list = tuple(sorted(self.hazards.keys()))
        self.hazard_at = {pos: i for i, pos in enumerate(self.hazard_list)}
        # Include breakable wall coordinates in full cell set so adjacency edges exist once broken
        self.cells = frozenset(set(cells) | set(self.breakable_walls))
        self.events = tuple(events)
        self.event_at = {ev.at: i for i, ev in enumerate(self.events)}
        self.initial = initial
        self.goal_at = goal_at
        self.goal_index = self.event_at[goal_at]
        self.skills = tuple(skills)
        self.map_skills = tuple(map_skills)
        self.weapons = tuple(weapons)
        self.mods = mods
        self.portals = dict(portals or {})
        self.objective = objective
        self.snipe_damage = snipe_damage
        self.required_monsters = sum(
            1 << i for i, ev in enumerate(self.events) if ev.kind == "monster"
        )

        self.neighbors = {}
        for pos in self.cells:
            f, x, y = pos
            adj = []
            for dx, dy, direction in ((0, -1, "上"), (0, 1, "下"), (-1, 0, "左"), (1, 0, "右")):
                nxt = (f, x + dx, y + dy)
                if nxt in self.cells:
                    adj.append((nxt, direction))
            self.neighbors[pos] = tuple(adj)

    def battle_loss(
        self,
        enemy: ScarletEnemy,
        state: ScarletState,
        *,
        weapon_override: EquipmentItem | None = None,
        sniped: bool = False,
    ) -> int | None:
        """Compute exact HP loss for fighting enemy with active build, optional weapon swap, and buffs."""
        mods = self.mods.with_weapon(weapon_override)
        atk, dfn = state.effective_stats(mods)
        hero_shield = state.base_shield + mods.shield_flat + mods.shield_per_battle + state.buff_shield
        hero_speed = state.speed + mods.speed_flat
        pierce = min(1.0, mods.armor_pierce_pct + state.buff_pierce)
        nuke = mods.nuke_bonus + state.buff_nuke + (self.snipe_damage if sniped else 0)
        return compute_battle_loss(
            enemy.hp,
            enemy.attack,
            enemy.defense,
            enemy.effective_traits(),
            atk,
            dfn,
            hero_shield,
            hero_speed,
            armor_pierce_pct=pierce,
            damage_reduction_pct=mods.damage_reduction_pct,
            nuke_damage=nuke,
        )

    def _is_wall_blocking(self, pos, state: ScarletState) -> bool:
        w_idx = self.wall_at.get(pos)
        return w_idx is not None and not (state.broken_walls & (1 << w_idx))

    def _hazard_cost(self, pos, state: ScarletState) -> int:
        h_idx = self.hazard_at.get(pos)
        if h_idx is None or (state.cleared_hazards & (1 << h_idx)):
            return 0
        return self.hazards[pos]

    def reach(self, state: ScarletState):
        """Shortest hazard-damage path to reachable event contacts, breakable walls & active hazards."""
        dist = {state.at: 0}
        pq = [(0, state.at)]
        contacts = {}
        adj_walls = {}
        adj_hazards = {}

        while pq:
            cost, pos = heapq.heappop(pq)
            if cost > dist[pos]:
                continue
            for nxt, direction in self.neighbors[pos]:
                if self._is_wall_blocking(nxt, state):
                    w_idx = self.wall_at[nxt]
                    if w_idx not in adj_walls or cost < adj_walls[w_idx][0]:
                        adj_walls[w_idx] = (cost, pos, direction)
                    continue
                h_idx = self.hazard_at.get(nxt)
                if h_idx is not None and not (state.cleared_hazards & (1 << h_idx)):
                    if h_idx not in adj_hazards or cost < adj_hazards[h_idx][0]:
                        adj_hazards[h_idx] = (cost, pos, direction)

                ev_idx = self.event_at.get(nxt)
                if ev_idx is not None and not (state.done & (1 << ev_idx)):
                    if ev_idx not in contacts or cost < contacts[ev_idx][0]:
                        contacts[ev_idx] = (cost, pos, direction)
                    continue

                step_cost = cost + self._hazard_cost(nxt, state)
                landed = self.portals.get(nxt, nxt)
                if step_cost < dist.get(landed, 10**9):
                    dist[landed] = step_cost
                    heapq.heappush(pq, (step_cost, landed))

        return contacts, adj_walls, adj_hazards

    def resolve_blood_pool(self, state: ScarletState, target_hp: int | None = None) -> ScarletState | None:
        if state.blood_pool <= 0:
            return None
        cap = state.max_hp if target_hp is None else min(state.max_hp, target_hp)
        missing = cap - state.hp
        if missing <= 0:
            return None
        eff_rate = 1.0 + self.mods.blood_pool_bonus_pct
        max_heal = int(state.blood_pool * eff_rate)
        heal = min(missing, max_heal)
        spent = min(state.blood_pool, max(1, int((heal + eff_rate - 1e-9) / eff_rate)))
        return replace(state, hp=state.hp + heal, blood_pool=state.blood_pool - spent)

    def resolve_blood_point_boost(self, state: ScarletState, *, atk_bonus: int = 4) -> ScarletState | None:
        if state.blood_points <= 0:
            return None
        return replace(
            state,
            blood_points=state.blood_points - 1,
            buff_atk=state.buff_atk + atk_bonus,
        )

    def resolve_skill(self, state: ScarletState, skill_idx: int) -> ScarletState | None:
        if skill_idx < 0 or skill_idx >= len(self.skills):
            return None
        if state.cooldowns[skill_idx] > 0:
            return None
        skill = self.skills[skill_idx]
        if state.blood_points < skill.blood_point_cost or state.mp < skill.mp_cost:
            return None
        cds = list(state.cooldowns)
        cds[skill_idx] = skill.cooldown
        bp = state.blood_points - skill.blood_point_cost
        mp = state.mp - skill.mp_cost

        if skill.kind == "atk_buff":
            return replace(state, mp=mp, blood_points=bp, buff_atk=state.buff_atk + skill.value, cooldowns=tuple(cds))
        if skill.kind == "shield":
            return replace(state, mp=mp, blood_points=bp, buff_shield=state.buff_shield + skill.value, cooldowns=tuple(cds))
        if skill.kind == "nuke":
            return replace(state, mp=mp, blood_points=bp, buff_nuke=state.buff_nuke + skill.value, cooldowns=tuple(cds))
        if skill.kind == "pierce_buff":
            return replace(
                state,
                mp=mp,
                blood_points=bp,
                buff_pierce=min(1.0, state.buff_pierce + skill.pct_value),
                cooldowns=tuple(cds),
            )
        if skill.kind == "heal":
            healed = min(state.max_hp, state.hp + skill.value)
            if healed <= state.hp:
                return None
            return replace(state, hp=healed, mp=mp, blood_points=bp, cooldowns=tuple(cds))
        return None

    def resolve_map_skill(
        self,
        state: ScarletState,
        map_skill_idx: int,
        target_idx: int,
        *,
        walk_hazard_cost: int = 0,
        origin: tuple[int, int, int] | None = None,
    ) -> ScarletState | None:
        """Execute a character overworld map skill (wall_break, disarm_hazard, snipe)."""
        if map_skill_idx < 0 or map_skill_idx >= len(self.map_skills):
            return None
        ms = self.map_skills[map_skill_idx]
        if state.mp < ms.mp_cost or state.blood_points < ms.blood_point_cost:
            return None
        hp_after = state.hp - walk_hazard_cost
        if hp_after <= 0:
            return None
        at = origin if origin is not None else state.at
        mp = state.mp - ms.mp_cost
        bp = state.blood_points - ms.blood_point_cost

        if ms.kind == "wall_break":
            if target_idx < 0 or target_idx >= len(self.breakable_walls):
                return None
            if state.broken_walls & (1 << target_idx):
                return None
            return replace(state, at=at, hp=hp_after, mp=mp, blood_points=bp, broken_walls=state.broken_walls | (1 << target_idx))

        if ms.kind == "disarm_hazard":
            if target_idx < 0 or target_idx >= len(self.hazard_list):
                return None
            if state.cleared_hazards & (1 << target_idx):
                return None
            return replace(state, at=at, hp=hp_after, mp=mp, blood_points=bp, cleared_hazards=state.cleared_hazards | (1 << target_idx))

        if ms.kind == "snipe":
            if target_idx < 0 or target_idx >= len(self.events):
                return None
            if (state.done & (1 << target_idx)) or (state.sniped_monsters & (1 << target_idx)):
                return None
            if self.events[target_idx].kind != "monster":
                return None
            return replace(state, at=at, hp=hp_after, mp=mp, blood_points=bp, sniped_monsters=state.sniped_monsters | (1 << target_idx))

        return None

    def resolve_event(
        self,
        state: ScarletState,
        idx: int,
        *,
        walk_hazard_cost: int = 0,
        weapon_idx: int | None = None,
    ) -> tuple[ScarletState | None, int | None]:
        """Resolve an event interaction, returning (next_state, chosen_weapon_idx)."""
        if state.done & (1 << idx):
            return None, None
        hp_after_walk = state.hp - walk_hazard_cost
        if hp_after_walk <= 0:
            return None, None

        ev = self.events[idx]
        done = state.done | (1 << idx)
        landed = self.portals.get(ev.at, ev.at)

        if ev.kind == "monster":
            enemy: ScarletEnemy = ev.value
            sniped = bool(state.sniped_monsters & (1 << idx))
            if weapon_idx is not None:
                weapon = self.weapons[weapon_idx]
                loss = self.battle_loss(enemy, state, weapon_override=weapon, sniped=sniped)
                chosen_w = weapon_idx
            elif self.weapons:
                chosen_w = None
                loss = None
                for wi, w in enumerate(self.weapons):
                    cand = self.battle_loss(enemy, state, weapon_override=w, sniped=sniped)
                    if cand is not None and (loss is None or cand < loss):
                        loss = cand
                        chosen_w = wi
            else:
                chosen_w = None
                loss = self.battle_loss(enemy, state, sniped=sniped)

            if loss is None or hp_after_walk <= loss:
                return None, None
            mods = self.mods.with_weapon(self.weapons[chosen_w] if chosen_w is not None else None)
            new_hp = min(state.max_hp, hp_after_walk - loss + mods.lifesteal_on_kill)
            new_mp = min(state.max_mp, state.mp + mods.mp_on_kill)
            new_cds = tuple(max(0, c - 1) for c in state.cooldowns)
            return replace(
                state,
                at=landed,
                hp=new_hp,
                mp=new_mp,
                gold=state.gold + enemy.gold,
                xp=state.xp + enemy.xp,
                done=done,
                cooldowns=new_cds,
                buff_atk=0,
                buff_shield=0,
                buff_pierce=0.0,
                buff_nuke=0,
            ), chosen_w

        if ev.kind == "door":
            color = int(ev.value)
            if color >= len(state.keys) or state.keys[color] <= 0:
                return None, None
            keys = list(state.keys)
            keys[color] -= 1
            return replace(state, at=landed, hp=hp_after_walk, keys=tuple(keys), done=done), None
        if ev.kind == "key":
            color = int(ev.value)
            keys = list(state.keys)
            keys[color] += 1
            return replace(state, at=landed, hp=hp_after_walk, keys=tuple(keys), done=done), None
        if ev.kind == "stat":
            stat_name, gain = ev.value
            if stat_name == "atk":
                return replace(state, at=landed, hp=hp_after_walk, base_attack=state.base_attack + gain, done=done), None
            if stat_name == "def":
                return replace(state, at=landed, hp=hp_after_walk, base_defense=state.base_defense + gain, done=done), None
            if stat_name == "shield":
                return replace(state, at=landed, hp=hp_after_walk, base_shield=state.base_shield + gain, done=done), None
            if stat_name == "speed":
                return replace(state, at=landed, hp=hp_after_walk, speed=state.speed + gain, done=done), None
            if stat_name == "max_hp":
                return replace(state, at=landed, hp=hp_after_walk + gain, max_hp=state.max_hp + gain, done=done), None
            return None, None
        if ev.kind == "hp":
            return replace(state, at=landed, hp=min(state.max_hp, hp_after_walk + int(ev.value)), done=done), None
        if ev.kind == "mp":
            return replace(state, at=landed, hp=hp_after_walk, mp=min(state.max_mp, state.mp + int(ev.value)), done=done), None
        if ev.kind == "blood_pool":
            return replace(state, at=landed, hp=hp_after_walk, blood_pool=state.blood_pool + int(ev.value), done=done), None
        if ev.kind == "blood_point":
            return replace(state, at=landed, hp=hp_after_walk, blood_points=state.blood_points + int(ev.value), done=done), None
        if ev.kind == "goal":
            if self.objective == "full_clear" and (state.done & self.required_monsters) != self.required_monsters:
                return None, None
            return replace(state, at=landed, hp=hp_after_walk, done=done), None
        return None, None

    def is_goal(self, state: ScarletState) -> bool:
        if not (state.done & (1 << self.goal_index)):
            return False
        if self.objective == "full_clear":
            return (state.done & self.required_monsters) == self.required_monsters
        return True

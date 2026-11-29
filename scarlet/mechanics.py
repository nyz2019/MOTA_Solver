"""Core domain model for Chronicle of Scarlet (绯红编年史): builds, blood pool, blood points, Q/W/E skills & undo stack."""
from dataclasses import dataclass, field, replace


@dataclass(frozen=True)
class TalentNode:
    """Passive talent node modifying combat or economy parameters."""
    id: str
    name: str
    atk_flat: int = 0
    def_flat: int = 0
    atk_pct: float = 0.0
    def_pct: float = 0.0
    damage_reduction_pct: float = 0.0
    lifesteal_on_kill: int = 0
    blood_pool_bonus_pct: float = 0.0


@dataclass(frozen=True)
class EquipmentItem:
    """Equipped gear piece contributing stats and passive combat modifiers."""
    id: str
    slot: str  # "weapon", "armor", "accessory"
    name: str
    atk_flat: int = 0
    def_flat: int = 0
    shield_per_battle: int = 0
    armor_pierce_pct: float = 0.0
    lifesteal_on_kill: int = 0


@dataclass(frozen=True)
class BuildModifiers:
    """Aggregated effective modifiers from active equipment and talents."""
    atk_flat: int = 0
    def_flat: int = 0
    atk_pct: float = 0.0
    def_pct: float = 0.0
    shield_per_battle: int = 0
    armor_pierce_pct: float = 0.0
    damage_reduction_pct: float = 0.0
    lifesteal_on_kill: int = 0
    blood_pool_bonus_pct: float = 0.0

    @classmethod
    def aggregate(cls, equipments=(), talents=()):
        atk_flat = sum(e.atk_flat for e in equipments) + sum(t.atk_flat for t in talents)
        def_flat = sum(e.def_flat for e in equipments) + sum(t.def_flat for t in talents)
        atk_pct = sum(t.atk_pct for t in talents)
        def_pct = sum(t.def_pct for t in talents)
        shield = sum(e.shield_per_battle for e in equipments)
        pierce = min(1.0, sum(e.armor_pierce_pct for e in equipments))
        dr = min(0.9, sum(t.damage_reduction_pct for t in talents))
        lifesteal = sum(e.lifesteal_on_kill for e in equipments) + sum(t.lifesteal_on_kill for t in talents)
        bp_bonus = sum(t.blood_pool_bonus_pct for t in talents)
        return cls(
            atk_flat=atk_flat,
            def_flat=def_flat,
            atk_pct=atk_pct,
            def_pct=def_pct,
            shield_per_battle=shield,
            armor_pierce_pct=pierce,
            damage_reduction_pct=dr,
            lifesteal_on_kill=lifesteal,
            blood_pool_bonus_pct=bp_bonus,
        )


@dataclass(frozen=True)
class ScarletSkill:
    """Active skill bound to Q / W / E slot."""
    slot: str  # "Q", "W", "E"
    name: str
    kind: str  # "atk_buff", "shield", "nuke", "pierce_buff", "heal"
    value: int
    cooldown: int
    blood_point_cost: int = 0
    mp_cost: int = 0
    pct_value: float = 0.0


@dataclass(frozen=True)
class ScarletEnemy:
    """Enemy definition in a Chronicle of Scarlet campaign map."""
    name: str
    hp: int
    attack: int
    defense: int
    gold: int = 0
    xp: int = 0
    first_strike: int = 0
    magic_pierce: float = 0.0  # 0.0 = physical, 1.0 = ignores defense
    multi_hit: int = 1
    boss: bool = False


@dataclass(frozen=True)
class ScarletEvent:
    """Interactive tile event on a local Scarlet campaign map."""
    id: int
    at: tuple[int, int, int]
    kind: str  # "monster", "key", "door", "stat", "hp", "blood_pool", "blood_point", "goal"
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
    base_shield: int = 0       # 护盾 (HUD 3rd stat)
    speed: int = 0             # 速度 (HUD 4th stat)
    mp: int = 0                # 技能能量/法力 (e.g. 3/12)
    max_mp: int = 12
    keys: tuple[int, ...] = (0, 0, 0, 0)  # 黄/蓝/红/特殊花钥
    gold: int = 0
    xp: int = 0
    blood_pool: int = 0       # R key reserve HP
    blood_points: int = 0     # F key tactical resource
    done: int = 0
    cooldowns: tuple[int, int, int] = (0, 0, 0)  # Q, W, E remaining turns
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
    """Local campaign/floor subgraph for real-time horizon planning in Chronicle of Scarlet."""

    def __init__(
        self,
        name: str,
        cells: set[tuple[int, int, int]],
        events: list[ScarletEvent],
        initial: ScarletState,
        goal_at: tuple[int, int, int],
        *,
        skills: tuple[ScarletSkill, ...] = (),
        mods: BuildModifiers = BuildModifiers(),
        portals: dict[tuple[int, int, int], tuple[int, int, int]] | None = None,
    ):
        self.name = name
        self.cells = frozenset(cells)
        self.events = tuple(events)
        self.event_at = {ev.at: i for i, ev in enumerate(self.events)}
        self.initial = initial
        self.goal_at = goal_at
        self.goal_index = self.event_at[goal_at]
        self.skills = tuple(skills)
        self.mods = mods
        self.portals = dict(portals or {})

        self.neighbors = {}
        for pos in self.cells:
            f, x, y = pos
            adj = []
            for dx, dy, direction in ((0, -1, "上"), (0, 1, "下"), (-1, 0, "左"), (1, 0, "右")):
                nxt = (f, x + dx, y + dy)
                if nxt in self.cells:
                    adj.append((nxt, direction))
            self.neighbors[pos] = tuple(adj)

    def battle_loss(self, enemy: ScarletEnemy, state: ScarletState) -> int | None:
        """Compute net HP loss for fighting enemy given current state, build mods, and active buffs."""
        atk, dfn = state.effective_stats(self.mods)
        pierce = min(1.0, self.mods.armor_pierce_pct + state.buff_pierce)
        eff_enemy_def = int(enemy.defense * (1.0 - pierce))
        strike = atk - eff_enemy_def
        if strike <= 0:
            return None

        eff_enemy_hp = max(1, enemy.hp - state.buff_nuke)
        hero_turns = (eff_enemy_hp - 1) // strike + 1
        hits_taken = hero_turns - 1 + enemy.first_strike
        eff_hero_def = int(dfn * (1.0 - enemy.magic_pierce))
        retal = max(0, enemy.attack - eff_hero_def)
        raw_dmg = hits_taken * enemy.multi_hit * retal
        reduced = int(raw_dmg * (1.0 - self.mods.damage_reduction_pct))
        shield = state.base_shield + self.mods.shield_per_battle + state.buff_shield
        return max(0, reduced - shield)

    def reach(self, state: ScarletState):
        """BFS over walkable cells returning reachable event contacts {idx: (origin, direction)}."""
        from collections import deque

        visited = {state.at}
        queue = deque([state.at])
        contacts = {}
        while queue:
            pos = queue.popleft()
            for nxt, direction in self.neighbors[pos]:
                idx = self.event_at.get(nxt)
                if idx is not None and not (state.done & (1 << idx)):
                    contacts.setdefault(idx, (pos, direction))
                    continue
                landed = self.portals.get(nxt, nxt)
                if landed not in visited and landed in self.cells:
                    visited.add(landed)
                    queue.append(landed)
        return contacts

    def resolve_blood_pool(self, state: ScarletState, target_hp: int | None = None) -> ScarletState | None:
        """Simulate pressing R to draw from blood pool up to target_hp (default: max_hp)."""
        if state.blood_pool <= 0:
            return None
        cap = state.max_hp if target_hp is None else min(state.max_hp, target_hp)
        missing = cap - state.hp
        if missing <= 0:
            return None
        # Blood pool bonus amplifies healing efficiency per reserve point
        eff_rate = 1.0 + self.mods.blood_pool_bonus_pct
        max_heal = int(state.blood_pool * eff_rate)
        heal = min(missing, max_heal)
        spent = min(state.blood_pool, max(1, int((heal + eff_rate - 1e-9) / eff_rate)))
        return replace(state, hp=state.hp + heal, blood_pool=state.blood_pool - spent)

    def resolve_blood_point_boost(self, state: ScarletState, *, atk_bonus: int = 4) -> ScarletState | None:
        """Simulate pressing F to spend 1 blood point for a next-battle surge."""
        if state.blood_points <= 0:
            return None
        return replace(
            state,
            blood_points=state.blood_points - 1,
            buff_atk=state.buff_atk + atk_bonus,
        )

    def resolve_skill(self, state: ScarletState, skill_idx: int) -> ScarletState | None:
        """Simulate pressing Q / W / E active skill."""
        if skill_idx < 0 or skill_idx >= len(self.skills):
            return None
        if state.cooldowns[skill_idx] > 0:
            return None
        skill = self.skills[skill_idx]
        if state.blood_points < skill.blood_point_cost:
            return None
        cds = list(state.cooldowns)
        cds[skill_idx] = skill.cooldown
        bp = state.blood_points - skill.blood_point_cost

        if skill.kind == "atk_buff":
            return replace(state, blood_points=bp, buff_atk=state.buff_atk + skill.value, cooldowns=tuple(cds))
        if skill.kind == "shield":
            return replace(state, blood_points=bp, buff_shield=state.buff_shield + skill.value, cooldowns=tuple(cds))
        if skill.kind == "nuke":
            return replace(state, blood_points=bp, buff_nuke=state.buff_nuke + skill.value, cooldowns=tuple(cds))
        if skill.kind == "pierce_buff":
            return replace(
                state,
                blood_points=bp,
                buff_pierce=min(1.0, state.buff_pierce + skill.pct_value),
                cooldowns=tuple(cds),
            )
        if skill.kind == "heal":
            healed = min(state.max_hp, state.hp + skill.value)
            if healed <= state.hp:
                return None
            return replace(state, hp=healed, blood_points=bp, cooldowns=tuple(cds))
        return None

    def resolve_event(self, state: ScarletState, idx: int) -> ScarletState | None:
        if state.done & (1 << idx):
            return None
        ev = self.events[idx]
        done = state.done | (1 << idx)
        landed = self.portals.get(ev.at, ev.at)

        if ev.kind == "monster":
            enemy: ScarletEnemy = ev.value
            loss = self.battle_loss(enemy, state)
            if loss is None or state.hp <= loss:
                return None
            new_hp = min(state.max_hp, state.hp - loss + self.mods.lifesteal_on_kill)
            new_cds = tuple(max(0, c - 1) for c in state.cooldowns)
            return replace(
                state,
                at=landed,
                hp=new_hp,
                gold=state.gold + enemy.gold,
                xp=state.xp + enemy.xp,
                done=done,
                cooldowns=new_cds,
                buff_atk=0,
                buff_shield=0,
                buff_pierce=0.0,
                buff_nuke=0,
            )
        if ev.kind == "door":
            color = int(ev.value)
            if state.keys[color] <= 0:
                return None
            keys = list(state.keys)
            keys[color] -= 1
            return replace(state, at=landed, keys=tuple(keys), done=done)
        if ev.kind == "key":
            color = int(ev.value)
            keys = list(state.keys)
            keys[color] += 1
            return replace(state, at=landed, keys=tuple(keys), done=done)
        if ev.kind == "stat":
            stat_name, gain = ev.value
            if stat_name == "atk":
                return replace(state, at=landed, base_attack=state.base_attack + gain, done=done)
            if stat_name == "def":
                return replace(state, at=landed, base_defense=state.base_defense + gain, done=done)
            if stat_name == "max_hp":
                return replace(state, at=landed, max_hp=state.max_hp + gain, hp=state.hp + gain, done=done)
            return None
        if ev.kind == "hp":
            return replace(state, at=landed, hp=min(state.max_hp, state.hp + int(ev.value)), done=done)
        if ev.kind == "blood_pool":
            return replace(state, at=landed, blood_pool=state.blood_pool + int(ev.value), done=done)
        if ev.kind == "blood_point":
            return replace(state, at=landed, blood_points=state.blood_points + int(ev.value), done=done)
        if ev.kind == "goal":
            return replace(state, at=landed, done=done)
        return None

    def is_goal(self, state: ScarletState) -> bool:
        return bool(state.done & (1 << self.goal_index))

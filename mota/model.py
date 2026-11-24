"""Map definitions are shared. Only State is copied by an atomic transition."""
from dataclasses import dataclass, field

Point = tuple[int, int]
Key = tuple[int, int]  # map id, event id
DIR = {"down": (0, 1), "left": (-1, 0), "right": (1, 0), "up": (0, -1)}
BIT = {"down": 1, "left": 2, "right": 4, "up": 8}
BACK = {"down": "up", "up": "down", "left": "right", "right": "left"}


class Unsupported(Exception):
    """No verified rule covers this transition."""


class Illegal(Exception):
    """Action unavailable in the current state."""


@dataclass(frozen=True)
class Event:
    id: int
    name: str
    pos: Point
    kind: str
    arg: object = None
    tile: int = 0
    direction: int = 2
    pages: tuple = field(default=(), repr=False, compare=False)


@dataclass
class Floor:
    id: int
    number: int | None
    width: int
    height: int
    layers: tuple  # row-major cells, each containing bottom, middle, top tile IDs
    passages: tuple
    priorities: tuple
    events: dict[int, Event]
    center: Point = (12, 7)
    unsupported: str = ""

    def inside(self, p):
        return 0 <= p[0] < self.width and 0 <= p[1] < self.height

    def tiles(self, p, state):
        bottom, middle, top = self.layers[p[0] + self.width*p[1]]
        return bottom, 0 if (self.id, p) in state.broken else middle, top

    def at(self, state, p):
        return [e for e in self.events.values()
                if (self.id, e.id) not in state.done
                and state.positions.get((self.id, e.id), e.pos) == p]


@dataclass(frozen=True)
class Enemy:
    id: int
    name: str
    hp: int
    attack: int
    defense: int
    gold: int = 0
    xp: int = 0
    traits: frozenset = frozenset()
    hits: int = 1
    purge: int = 0
    radius: int = 0
    field_damage: int = 0
    drops: bool = False


@dataclass
class Hero:
    hp: int
    attack: int
    defense: int
    ward: int
    level: int = 1
    xp: int = 0
    gold: int = 0
    inventory: dict[int, int] = field(default_factory=dict)
    insights: set[int] = field(default_factory=lambda: {1})
    equipped: int = 1

    def count(self, item):
        return self.inventory.get(item, 0)

    def give(self, item, amount):
        self.inventory[item] = min(999, max(0, self.count(item) + amount))


@dataclass
class Shop:
    price: int = 0      # V260, current price is authoritative
    gain: int = 0       # V261
    increment: int = 0  # V262, CE14 initializes zero to three
    hp_tier: int = 0    # V180
    bought: int = 0
    remote: bool = False
    offer: int = 0      # pending choice at CE41 #84 or #109


@dataclass
class State:
    floor: int
    pos: Point
    hero: Hero
    visited: set[int]  # numeric floors in the ordinary main tower
    facing: str = "down"
    threshold97: int = 0
    dead: bool = False  # death event reached, distinct from intro's scripted HP=0
    done: set[Key] = field(default_factory=set)
    killed: set[Key] = field(default_factory=set)
    broken: set = field(default_factory=set)
    positions: dict[Key, Point] = field(default_factory=dict)
    headings: dict[Key, int] = field(default_factory=dict)
    shop: Shop = field(default_factory=Shop)
    hate: int = 0       # V111, +V110 after a fight
    no_green: bool = True
    auto_loot: bool = False       # switch 199, separate frame-driven plugin
    auto_zero_damage: bool = False  # switch 198
    eternal_river: bool = False   # switch 115
    no_teleport: bool = False     # switch 22

    @property
    def deepest(self):
        return max(self.visited, default=0)


@dataclass
class World:
    floors: dict[int, Floor]
    enemies: dict[int, Enemy]
    rates: dict[int, tuple[int, int, int]]
    # current level -> (required XP, attack/defense/ward increase)
    growth: dict[int, tuple[int, tuple[int, int, int]]]

    def stats(self, h):
        base = h.attack, h.defense, h.ward
        if h.equipped in (0, 1):  # unequipped / 平砍 have no rate-bearing state
            return base
        return tuple(int(n * (r / 100.0)) for n, r in zip(base, self.rates[h.equipped]))

    def floor_number(self, number):
        for f in self.floors.values():
            if f.number == number:
                return f
        raise Unsupported(f"ordinary floor {number} outside loaded sample")


@dataclass(frozen=True)
class Action:
    kind: str
    arg: object = None


@dataclass
class Result:
    status: str
    state: State
    log: list


"""Import the authored three-floor GaoDeBuChou/MagicTowerGame maps as solver data."""

import ast
from dataclasses import replace
from pathlib import Path

from ..ir import EventIR, IRState, ShopIR, ShopOption, StaticTowerIR, UnsupportedTowerError


_FLOOR_NAMES = ("STOREY1", "STOREY2", "STOREY3")
_INITIAL = IRState(at=(1, 7, 14), hp=50, attack=2, defense=0, keys=(0,))
_SHOP_OPTIONS = (
    ShopOption("+30 HP", 10, hp=30),
    ShopOption("+1 attack", 10, attack=1),
    ShopOption("+1 defense", 10, defense=1),
)
_EVENT_TILES = {
    4: ("hp", 30),
    5: ("key", 0),
    6: ("door", 0),
    7: ("stat", (2, 1)),
    8: ("stat", (3, 1)),
    9: ("goal", None),
}


class _GaoTower(StaticTowerIR):
    def resolve(self, state, index, origin):
        result = super().resolve(state, index, origin)
        event = self.events[index]
        # A successful interaction clears the tile and the same directional input
        # enters it. The victory star ends play before the player can enter it.
        if result is not None and event.kind != "goal":
            return replace(result, at=event.at)
        return result


def _read_source(source):
    try:
        module = ast.parse(source)
        assignments = {}
        for statement in module.body:
            if not isinstance(statement, ast.Assign) or len(statement.targets) != 1:
                continue
            target = statement.targets[0]
            if isinstance(target, ast.Name) and target.id in (*_FLOOR_NAMES, "MONSTERS"):
                if target.id in assignments:
                    raise ValueError(f"duplicate assignment to {target.id}")
                assignments[target.id] = statement.value
        floors = [ast.literal_eval(assignments[name]) for name in _FLOOR_NAMES]
        monsters = assignments["MONSTERS"]
        if not isinstance(monsters, ast.List) or len(monsters.elts) != 6:
            raise ValueError("expected six monster definitions")
        stats = []
        for monster in monsters.elts:
            if not isinstance(monster, ast.Dict):
                raise ValueError("expected a dictionary for each monster")
            fields = {
                key.value: ast.literal_eval(value)
                for key, value in zip(monster.keys, monster.values)
                if isinstance(key, ast.Constant) and key.value in ("hp", "atk", "def", "money")
            }
            hp, attack, defense, gold = (fields[key] for key in ("hp", "atk", "def", "money"))
            if any(type(value) is not int or value < 0 for value in fields.values()) or hp == 0:
                raise ValueError("invalid monster statistics")
            stats.append((hp, attack, defense, gold))
    except (KeyError, SyntaxError, TypeError, ValueError) as exc:
        raise UnsupportedTowerError(f"Invalid MagicTowerGame source: {exc}") from exc

    for floor in floors:
        if (
            not isinstance(floor, list)
            or len(floor) != 15
            or any(not isinstance(row, list) or len(row) != 15 for row in floor)
        ):
            raise UnsupportedTowerError("Expected three 15×15 MagicTowerGame floors")
    return floors, stats


def load_tower(source: Path) -> StaticTowerIR:
    """Read only source literals from the manifest-pinned MagicTower.py."""
    floors, monsters = _read_source(source.read_text(encoding="utf-8-sig"))
    cells = set()
    portals = {}
    events = []
    shops = []
    goals = []

    for floor, rows in enumerate(floors, 1):
        for y, row in enumerate(rows):
            for x, tile in enumerate(row):
                at = (floor, x, y)
                if type(tile) is not int:
                    raise UnsupportedTowerError(f"Expected an integer tile at {at}")
                if tile in (1, 21, 22, 23):
                    continue  # Walls and NPCs are impassable. NPCs only show text.
                if tile == 10:
                    shops.append(ShopIR(
                        id=len(shops) + 1,
                        at=at,
                        name="gold shop",
                        currency="gold",
                        pricing=("fixed",),
                        counter_id=-1,
                        options=_SHOP_OPTIONS,
                    ))
                    continue
                cells.add(at)
                if tile == 0:
                    continue
                if tile in (2, 3):
                    direction = 1 if tile == 2 else -1
                    dest_floor = floor + direction
                    matching_tile = 3 if tile == 2 else 2
                    if (
                        not 1 <= dest_floor <= len(floors)
                        or floors[dest_floor - 1][y][x] != matching_tile
                    ):
                        raise UnsupportedTowerError(f"Unpaired stairs at {at}")
                    portals[at] = (dest_floor, x, y)
                    continue
                if 11 <= tile <= 16:
                    hp, attack, defense, gold = monsters[tile - 11]
                    # Enemy 15 strikes for defense + 10 in the game, so the
                    # equivalent IR rule is a 10-damage magic hit.
                    magic = tile == 15
                    kind = "monster"
                    value = (hp, 10 if magic else attack, defense, 0, 0, magic, 1, 0, gold)
                elif tile in _EVENT_TILES:
                    kind, value = _EVENT_TILES[tile]
                else:
                    raise UnsupportedTowerError(f"Unsupported MagicTowerGame tile {tile} at {at}")
                if kind == "goal":
                    goals.append(at)
                events.append(EventIR(len(events) + 1, at, kind, value, f"{kind}-{tile}"))

    if _INITIAL.at not in cells or len(goals) != 1:
        raise UnsupportedTowerError("MagicTowerGame requires a walkable start and one victory star")

    max_gold = sum(event.value[8] for event in events if event.kind == "monster")
    max_hp = _INITIAL.hp + sum(event.value for event in events if event.kind == "hp")
    if shops:
        max_hp += max_gold // _SHOP_OPTIONS[0].cost * _SHOP_OPTIONS[0].hp
    if max_hp > 9999:
        raise UnsupportedTowerError("Hero could survive the game's 9999-HP ineffective attack")

    return _GaoTower(
        name="gaodebuchou-magic-tower-game",
        cells=cells,
        portals=portals,
        events=events,
        initial=_INITIAL,
        boss_at=goals[0],
        exit_at=(-1, -1, -1),
        key_names=("key",),
        shops=shops,
        use_ward=False,
    )

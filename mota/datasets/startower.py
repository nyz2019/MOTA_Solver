"""Import StarTower's 3F and 5F arrivals into the static solver."""

from dataclasses import replace
import json
from pathlib import Path
import re

from ..ir import EventIR, IRState, ShopIR, ShopOption, StaticTowerIR, UnsupportedTowerError


_SIZE = 11
_NEIGHBORS = ((0, -1), (0, 1), (-1, 0), (1, 0))  # Up, down, left, right in the native engine.
_COUNTERPART = ((0, 0), (1, 0), (-1, 0), (0, 1), (0, -1))
_TERRAIN = frozenset(".#^vybr")
_DOORS = {glyph: index for index, glyph in enumerate("ybr")}
_ITEMS = {
    "redCrystal": ("stat", (2, 2)), "blueCrystal": ("stat", (3, 2)),
    "redPotion": ("hp", 50), "bluePotion": ("hp", 150),
    "yellowKey": ("key", 0), "blueKey": ("key", 1), "redKey": ("key", 2),
}
_NPCS = frozenset({"guide", "altar"})
_MONSTER = re.compile(
    r"\{ name: '([^']+)', hp: (\d+), atk: (\d+), def: (\d+), gold: (\d+), "
    r"traits: \[(\{ type: 'magic' \})?\] \},"
)


class _StarOpening(StaticTowerIR):
    def resolve(self, state, index, origin):
        result = super().resolve(state, index, origin)
        event = self.events[index]
        if result is not None and event.kind in ("key", "hp", "stat"):
            return replace(result, at=event.at)
        return result


def _maps(path):
    source = path.read_text(encoding="utf-8").strip()
    prefix = "export default "
    if not source.startswith(prefix):
        raise UnsupportedTowerError(f"Expected a literal StarTower map export in {path.name}")
    maps = json.loads(source[len(prefix):].removesuffix(";"))
    if not isinstance(maps, list):
        raise UnsupportedTowerError(f"Expected a StarTower map list in {path.name}")
    return maps


def _tile(floor, x, y):
    if 0 <= x < _SIZE and 0 <= y < _SIZE:
        return floor["grid"][y][x]
    return "#"


def _entry(floor):
    x, y = floor["entry"]["x"], floor["entry"]["y"]
    if _tile(floor, x, y) != ".":
        raise UnsupportedTowerError(f"Unsupported StarTower entry on {floor['index']}F")
    return floor["index"], x, y


def _landing(floor, marker, x, y):
    for dx, dy in _COUNTERPART:
        sx, sy = x + dx, y + dy
        if _tile(floor, sx, sy) != marker:
            continue
        for ox, oy in _NEIGHBORS:
            tx, ty = sx + ox, sy + oy
            glyph = _tile(floor, tx, ty)
            if glyph == ".":
                return floor["index"], tx, ty
            if glyph in _DOORS or (glyph not in _TERRAIN and floor["legend"].get(glyph) not in _NPCS):
                raise UnsupportedTowerError(f"State-dependent StarTower stair landing on {floor['index']}F")
        raise UnsupportedTowerError(f"No stable StarTower stair landing on {floor['index']}F")
    return _entry(floor)


def _monster(table, entity):
    definitions = re.findall(rf"^\s*{re.escape(entity)}: ([^\n]*)$", table, re.MULTILINE)
    match = _MONSTER.fullmatch(definitions[0].strip()) if len(definitions) == 1 else None
    if match is None:
        raise UnsupportedTowerError(f"Unsupported StarTower entity or monster rule: {entity}")
    label, hp, attack, defense, gold, magic = match.groups()
    return (int(hp), int(attack), int(defense), 0, 0, bool(magic), 1, 0, int(gold)), label


def _checkpoint(floors, table, target):
    cells, portals, events, shops = set(), {}, [], []
    goal = exit_at = None
    for level in range(1, target):
        floor = floors[level]
        # Dialogue is excluded. Other triggers could mutate maps during movement or battle.
        if floor.get("stairTo") or any(event["trigger"].get("op") != "talked" for event in floor["events"]):
            raise UnsupportedTowerError(f"Unsupported StarTower floor events on {level}F")
        for y, row in enumerate(floor["grid"]):
            for x, glyph in enumerate(row):
                at = (level, x, y)
                entity = None if glyph in _TERRAIN else floor["legend"].get(glyph)
                if glyph == "#" or entity == "guide":
                    continue
                if entity == "altar":
                    if level != 4 or not floor.get("altar") or shops:
                        raise UnsupportedTowerError(f"Unsupported StarTower altar at {at}")
                    shops.append(ShopIR(1, at, "altar", "gold", ("square", 20), 0, (
                        ShopOption("hp", None, hp=150), ShopOption("atk", None, attack=2),
                        ShopOption("def", None, defense=3),
                    )))
                    continue
                cells.add(at)
                if glyph == ".":
                    continue
                if glyph in "^v":
                    destination = level + (1 if glyph == "^" else -1)
                    if destination not in floors:
                        raise UnsupportedTowerError(f"Invalid StarTower stair at {at}")
                    landing = _landing(floors[destination], "v" if glyph == "^" else "^", x, y)
                    if destination != target:
                        portals[at] = landing
                        continue
                    if goal is not None:
                        raise UnsupportedTowerError(f"Multiple StarTower exits to {target}F")
                    goal, exit_at = at, landing
                    kind, value, name, label = "goal", None, f"{target}F", ""
                elif glyph in _DOORS:
                    kind, value, name, label = "door", _DOORS[glyph], glyph, ""
                elif entity in _ITEMS:
                    kind, value = _ITEMS[entity]
                    name, label = entity, ""
                elif entity is not None:
                    value, label = _monster(table, entity)
                    kind, name = "monster", entity
                else:
                    raise UnsupportedTowerError(f"Unsupported StarTower tile {glyph!r} at {at}")
                events.append(EventIR(len(events) + 1, at, kind, value, name, label))
    if goal is None:
        raise UnsupportedTowerError(f"Missing StarTower stair to {target}F")
    _, lx, ly = exit_at
    final_floor = floors[target]
    for dx, dy in _NEIGHBORS:
        glyph = _tile(final_floor, lx + dx, ly + dy)
        entity = final_floor["legend"].get(glyph)
        if entity in _NPCS or entity in _ITEMS or glyph in _TERRAIN:
            continue
        # Combat traits supported by this adapter, including magic, never cause an aura on arrival.
        _monster(table, entity or glyph)
    return _StarOpening(
        f"startower-1f-to-{target}f", cells | {exit_at}, portals, events,
        IRState(at=_entry(floors[1]), hp=1000, attack=10, defense=10, keys=(0, 0, 0)),
        goal, exit_at, difficulty="standard", use_ward=False, key_names=("黄", "蓝", "红"), shops=shops,
        metadata={"scope": "opening_stair_checkpoint", "start_floor": 1, "target_floor": target},
    )


def load_towers(root: Path):
    base = root / "project/src/game/star"
    data = _maps(base / "maps/floors-01-04.js") + _maps(base / "maps/floors-05-15.js")
    opening = [floor for floor in data if 1 <= floor["index"] <= 5]
    floors = {floor["index"]: floor for floor in opening}
    if len(opening) != 5 or set(floors) != set(range(1, 6)) or any(
        len(floor["grid"]) != _SIZE or any(len(row) != _SIZE for row in floor["grid"]) for floor in floors.values()
    ):
        raise UnsupportedTowerError("StarTower requires five 11×11 opening maps")
    source = (base / "data.js").read_text(encoding="utf-8")
    _, delimiter, table = source.partition("export const MONSTERS = {\n")
    if not delimiter or "\n}" not in table:
        raise UnsupportedTowerError("Missing StarTower monster table")
    table = table.split("\n}", 1)[0]
    for target in (3, 5):
        yield _checkpoint(floors, table, target)

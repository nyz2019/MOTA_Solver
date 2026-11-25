"""Read static opening checkpoints from the pinned Mosaico fan campaign."""

from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
import re

from ..ir import EventIR, IRState, StaticTowerIR, UnsupportedTowerError


OPENING_TARGET_FLOOR = 6
ADVANCED_TARGET_FLOOR = 8
_FLOOR_ARRAY = re.compile(
    r"static const char \*const tower_floor_(\d{2})_rows\[\]\s*=\s*\{([^{}]+)\};"
)
_ROW = re.compile(r'\s*"([#A-Za-z.!%]+)"\s*,')
_GLYPHS = frozenset("#.UDnybrYBRpPadsvkXmgwM")
_KEY_COLORS = ("黄", "蓝", "红")
# The rules below come from tower_new, enemy_base, enemy_gold, preview_for and
# tower_move in the pinned tower.c. Later regions do not use this scaling.
_MONSTERS = {
    "s": ("Slime", 24, 6, 2, 3),
    "v": ("Bat", 35, 11, 4, 6),
    "k": ("Knight", 70, 20, 8, 12),
    "X": ("Sentinel", 999, 200, 120, 60),
    "m": ("Mage", 120, 22, 10, 18),
    "g": ("Golem", 180, 30, 16, 26),
    "w": ("Wraith", 260, 36, 22, 34),
    "M": ("Demon King", 700, 58, 46, 150),
}
_ITEMS = {
    "p": ("hp", 30),
    "P": ("hp", 80),
    "a": ("stat", (2, 5)),
    "d": ("stat", (3, 3)),
    **{key: ("key", color) for color, key in enumerate("ybr")},
    **{door: ("door", color) for color, door in enumerate("YBR")},
}


class _MosaicoCheckpoint(StaticTowerIR):
    def resolve(self, state, index, origin):
        result = super().resolve(state, index, origin)
        event = self.events[index]
        if result is None or event.kind == "goal":
            return result
        # Mosaico consumes the interaction tile and ends movement on it.
        return replace(result, at=event.at)


def _read_floors(path, max_target_floor):
    floors = {}
    for label, body in _FLOOR_ARRAY.findall(path.read_text(encoding="utf-8")):
        number = int(label)
        if number > max_target_floor:
            continue
        rows = _ROW.findall(body)
        if (
            number in floors
            or not rows
            or _ROW.sub("", body).strip()
            or len({len(row) for row in rows}) != 1
        ):
            raise UnsupportedTowerError(f"Invalid Mosaico floor array {label}")
        floors[number] = rows
    if set(floors) != set(range(1, max_target_floor + 1)):
        raise UnsupportedTowerError("Missing Mosaico checkpoint floor arrays")
    return floors


def _stairs(floor, rows, tile):
    stairs = [
        (floor, x, y)
        for y, row in enumerate(rows)
        for x, glyph in enumerate(row)
        if glyph == tile
    ]
    if len(stairs) != 1:
        raise UnsupportedTowerError(f"Expected one {tile} stair on Mosaico {floor}F")
    return stairs[0]


def load_towers(source: Path, *, max_target_floor=OPENING_TARGET_FLOOR) -> Iterator[StaticTowerIR]:
    """Yield 1F-to-stair tasks, optionally including the shop-free 7F and 8F cases."""
    if not 2 <= max_target_floor <= ADVANCED_TARGET_FLOOR:
        raise ValueError(f"Unsupported Mosaico checkpoint floor: {max_target_floor}")
    floors = _read_floors(source / "main" / "tower_floors.c", max_target_floor)
    down = {number: _stairs(number, rows, "D") for number, rows in floors.items()}
    up = {number: _stairs(number, rows, "U") for number, rows in floors.items()
          if number < max_target_floor}

    cells, portals, events = set(), {}, []
    for floor in range(1, max_target_floor):
        for y, row in enumerate(floors[floor]):
            for x, glyph in enumerate(row):
                # The advanced cases deliberately avoid the 6F shop tile.
                if floor == OPENING_TARGET_FLOOR and glyph == "S":
                    continue
                if glyph not in _GLYPHS:
                    raise UnsupportedTowerError(f"Unsupported Mosaico tile {glyph!r} on {floor}F")
                if glyph == "#":
                    continue
                position = (floor, x, y)
                cells.add(position)
                if glyph in _ITEMS:
                    kind, value = _ITEMS[glyph]
                    events.append(EventIR(len(events) + 1, position, kind, value, glyph))
                elif glyph in _MONSTERS:
                    name, hp, attack, defense, gold = _MONSTERS[glyph]
                    scale = 100 + 10 * (floor - 1)
                    stats = tuple(value * scale // 100 for value in (hp, attack, defense))
                    events.append(EventIR(
                        len(events) + 1, position, "monster",
                        (*stats, 0, 0, False, 1, 0, gold), name,
                    ))
        if floor > 1:
            portals[up[floor - 1]] = down[floor]
            portals[down[floor]] = up[floor - 1]

        target_floor = floor + 1
        scope = "opening_stair_checkpoint" if target_floor <= OPENING_TARGET_FLOOR else "stair_checkpoint_without_shops"
        exit_at = down[target_floor]
        goal = EventIR(len(events) + 1, up[floor], "goal", False, f"Enter {target_floor}F")
        yield _MosaicoCheckpoint(
            name=f"mosaico-1f-to-{target_floor}f",
            cells=cells | {exit_at},
            portals=portals,
            events=[*events, goal],
            initial=IRState(at=down[1], hp=100, attack=12, defense=4, keys=(0, 0, 0)),
            boss_at=goal.at,
            exit_at=exit_at,
            use_ward=False,
            key_names=_KEY_COLORS,
            metadata={
                "scope": scope,
                "start_floor": 1,
                "target_floor": target_floor,
                "uses_fast_travel": False,
                "movement": "step_onto_consumed_tile",
            },
        )

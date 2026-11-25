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
# Map glyphs, display names and IR stat slots are part of the adapter's vocabulary.
_MONSTER_TILES = {"s": "SLIME", "v": "BAT", "k": "KNIGHT", "X": "SENTINEL",
                  "m": "MAGE", "g": "GOLEM", "w": "WRAITH", "M": "DEMON"}


def _function(source, name):
    # The pinned C file closes its function definitions at column zero.
    pattern = rf"^[\w *]+\b{name}\([^;{{}}]*\)\s*\{{(.*?)^\}}$"
    bodies = re.findall(pattern, source, re.MULTILINE | re.DOTALL)
    if len(bodies) != 1:
        raise UnsupportedTowerError(f"Missing or ambiguous Mosaico function {name}")
    return " ".join(bodies[0].split())


def _literal_pattern(statement):
    return re.escape(statement).replace("NUMBER", r"(0|[1-9][0-9]*)[uU]?")


def _constants(body, statement, rule, *, entire=False):
    pattern = _literal_pattern(statement)
    if entire:
        pattern = "^" + pattern + "$"
    matches = list(re.finditer(pattern, body))
    if len(matches) != 1:
        raise UnsupportedTowerError(f"Missing or ambiguous Mosaico rule {rule}")
    return tuple(map(int, matches[0].groups()))


def _monster_table(source, name, statement, default):
    body = _function(source, name)
    switch = re.fullmatch(r"switch \(t\) \{ case (.+) default: return " + default + r"; \}", body)
    if not switch:
        raise UnsupportedTowerError(f"Unsupported Mosaico switch in {name}")
    result = {}
    for case in switch[1].split(" case "):
        row = re.fullmatch(r"TOWER_TILE_([A-Z_]+): " + _literal_pattern(statement), case)
        if not row or row[1] in result:
            raise UnsupportedTowerError(f"Invalid Mosaico monster case in {name}")
        result[row[1]] = tuple(map(int, row.groups()[1:]))
    if result.keys() != set(_MONSTER_TILES.values()):
        raise UnsupportedTowerError(f"Unexpected Mosaico monster set in {name}")
    return result


def _read_rules(path, start):
    # Read the literal assignments of this revision. A new C expression needs
    # review before it can supply a number to a training trajectory.
    source = re.sub(r"/\*.*?\*/|//[^\n]*", " ", path.read_text(encoding="utf-8"), flags=re.DOTALL)
    hp, attack, defense = _constants(
        _function(source, "tower_new"),
        "if (!h) return; memset(&h->state, 0, sizeof h->state); memset(h->flags, 0, sizeof h->flags); "
        "h->state.phase = TOWER_PHASE_PLAY; h->state.status = TOWER_STATUS_READY; "
        "h->state.hp = NUMBER; h->state.attack = NUMBER; h->state.defence = NUMBER; "
        "mark_explored(h, 0); place_at_stairs(h, 0, TOWER_TILE_DOWN);",
        "initial state", entire=True,
    )
    initial = IRState(at=start, hp=hp, attack=attack, defense=defense, keys=(0,) * len(_KEY_COLORS))
    base = _monster_table(source, "enemy_base",
                          "*hp = NUMBER; *attack = NUMBER; *defence = NUMBER; return true;", "false")
    gold = _monster_table(source, "enemy_gold", "return NUMBER;", "0")
    monsters = {glyph: ("Demon King" if tile == "DEMON" else tile.title(), *base[tile], *gold[tile])
                for glyph, tile in _MONSTER_TILES.items()}
    base_scale, per_floor, hp_div, attack_div, defense_div = _constants(
        _function(source, "preview_for"),
        "scale = NUMBER + NUMBER * floor; p->tile = tile; p->hp = hp * scale / NUMBER; "
        "p->attack = attack * scale / NUMBER; p->defence = defence * scale / NUMBER;",
        "opening monster scaling",
    )
    if not (hp_div > 0 and hp_div == attack_div == defense_div):
        raise UnsupportedTowerError("Unsupported Mosaico monster scaling divisors")
    move = _function(source, "tower_move")
    potion, big_potion = _constants(
        move, "if (tile == TOWER_TILE_POTION || tile == TOWER_TILE_BIG_POTION) { "
        "h->state.hp += tile == TOWER_TILE_POTION ? NUMBER : NUMBER; status = TOWER_STATUS_ITEM; }",
        "potion",
    )
    items = {"p": ("hp", potion), "P": ("hp", big_potion),
             **{key: ("key", i) for i, key in enumerate("ybr")},
             **{door: ("door", i) for i, door in enumerate("YBR")}}
    for glyph, stat, slot in (("a", "attack", 2), ("d", "defence", 3)):
        gain, = _constants(move, f"if (tile == TOWER_TILE_{stat.upper()}) {{ "
                           f"h->state.{stat} += NUMBER; status = TOWER_STATUS_ITEM; }}", stat)
        items[glyph] = ("stat", (slot, gain))
    return initial, monsters, items, (base_scale, per_floor, hp_div)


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

    initial, monsters, items, scaling = _read_rules(source / "main" / "tower.c", down[1])
    base_scale, per_floor, divisor = scaling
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
                if glyph in items:
                    kind, value = items[glyph]
                    events.append(EventIR(len(events) + 1, position, kind, value, glyph))
                elif glyph in monsters:
                    name, hp, attack, defense, gold = monsters[glyph]
                    scale = base_scale + per_floor * (floor - 1)
                    stats = tuple(value * scale // divisor for value in (hp, attack, defense))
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
            initial=initial,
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

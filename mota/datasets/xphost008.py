"""Normal-mode opening of 砖需's Magic Tower Remake 2, through first arrival on 3F."""

import ast
from dataclasses import replace
from pathlib import Path

from ..ir import EventIR, IRState, StaticTowerIR, UnsupportedTowerError


_COLORS = ("yellow", "blue", "red", "green")


class _Opening(StaticTowerIR):
    def battle_loss(self, enemy, attack, defense, ward, hero_hp=0):
        hp, enemy_attack, enemy_defense = enemy[:3]
        strike = attack - enemy_defense
        if strike <= 0:
            return None
        # main.py:reduce_hp uses Python's nearest-even round, including on the last hit.
        return round(hp / strike) * max(0, enemy_attack - defense)

    def resolve(self, state, index, origin):
        result = super().resolve(state, index, origin)
        event = self.events[index]
        if result is None or event.kind in ("goal", "talk"):
            return result
        return replace(result, at=event.at)


def _fields(node):
    if not isinstance(node, ast.Dict):
        raise ValueError("expected a configuration dictionary")
    return {ast.literal_eval(key): value for key, value in zip(node.keys, node.values)}


def _source(path):
    # Texture paths in level.config are calls to os.path.join. Read only the
    # literals used by this checkpoint, without importing the game or pygame.
    try:
        module = ast.parse(path.read_text(encoding="utf-8-sig"))
        node, = [stmt.value for stmt in module.body if isinstance(stmt, ast.Assign)
                 and any(isinstance(t, ast.Name) and t.id == "config" for t in stmt.targets)]
        fields = _fields(node)
        floors = ast.literal_eval(fields["floor"])[:3]
        normal = ast.literal_eval(fields["difficulty"])["normal"]
        monsters = {}
        for name, node in _fields(fields["monster"]).items():
            monster = _fields(node)
            hp, attack, defense, gold = (ast.literal_eval(monster[key])
                                         for key in ("health", "attack", "defence", "money"))
            monsters[name] = (hp, attack, defense, 0, 0, False, 1, 0, gold)
        items = {"emerald": ("hp", ast.literal_eval(fields["emerald"])),
                 "ruby": ("stat", (2, ast.literal_eval(fields["ruby"]))),
                 "sapphire": ("stat", (3, ast.literal_eval(fields["sapphire"])))}
        items.update({f"{color}-key": ("key", i) for i, color in enumerate(_COLORS)})
        items.update({key: ("talk", None) for key in _fields(fields["messenger"])})
    except (KeyError, SyntaxError, TypeError, ValueError) as exc:
        raise UnsupportedTowerError(f"Invalid xphost008 level.py: {exc}") from exc
    if len(floors) != 3 or any(len(floor) != 11 or any(len(row) != 11 for row in floor)
                               for floor in floors):
        raise UnsupportedTowerError("Expected three 11×11 opening maps")
    return floors, normal, monsters, items


def _unique(floor, number, name):
    matches = [(number, x, y) for y, row in enumerate(floor)
               for x, tile in enumerate(row) if tile == name]
    if len(matches) != 1:
        raise UnsupportedTowerError(f"Expected one {name} on {number}F")
    return matches[0]


def _stair_approach(stair, cells):
    floor, x, y = stair
    approaches = [(floor, x + dx, y + dy) for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1))
                  if (floor, x + dx, y + dy) in cells]
    if len(approaches) != 1:
        raise UnsupportedTowerError(f"Variable return landing at {stair}")
    return approaches[0]


def load_tower(source: Path) -> StaticTowerIR:
    floors, normal, monsters, items = _source(source)
    first, second, third = floors
    start = _unique(first, 1, "player")
    spawn2 = _unique(second, 2, "player")
    spawn3 = _unique(third, 3, "player")
    up1 = _unique(first, 1, "upstairs")
    down2 = _unique(second, 2, "downstairs")
    goal = _unique(second, 2, "upstairs")

    # The native 2F mechanism needs the two high guards defeated. Even all
    # opening rubies together cannot pierce either guard in this revision.
    rubies = sum(row.count("ruby") for floor in floors[:2] for row in floor)
    max_attack = normal["attack"] + rubies * items["ruby"][1][1]
    if (_unique(second, 2, "magic-door") != (2, 4, 2)
            or second[1][3] != "high-guard" or second[1][5] != "high-guard"
            or max_attack > monsters["high-guard"][2]):
        raise UnsupportedTowerError("The 2F magic door is not provably sealed")

    cells = {spawn3}
    events = []
    for number, floor in enumerate(floors[:2], 1):
        for y, row in enumerate(floor):
            for x, tile in enumerate(row):
                at = (number, x, y)
                if tile in ("wall", "lava") or at == (2, 4, 2):
                    continue
                cells.add(at)
                if at == goal:
                    kind, value = "goal", None
                elif tile in ("player", "floor") or at in (up1, down2):
                    continue
                elif tile in monsters:
                    kind, value = "monster", monsters[tile]
                elif tile in items:
                    kind, value = items[tile]
                else:
                    raise UnsupportedTowerError(f"Unsupported xphost008 tile {tile!r} at {at}")
                events.append(EventIR(len(events) + 1, at, kind, value, tile))

    # main.py saves the *approach* tile when leaving and restores the saved
    # player tile on return. Both sides of this stair have one approach.
    if _stair_approach(down2, cells) != spawn2:
        raise UnsupportedTowerError("Variable landing on return to 2F")
    return _Opening(
        name="xphost008-normal-1f-to-3f", cells=cells, events=events,
        portals={up1: spawn2, down2: _stair_approach(up1, cells)},
        initial=IRState(at=start, hp=normal["health"], attack=normal["attack"],
                        defense=normal["defence"], gold=normal["money"], keys=(0,) * len(_COLORS)),
        boss_at=goal, exit_at=spawn3, key_names=_COLORS, use_ward=False, difficulty="normal",
        metadata={"scope": "opening_stair_checkpoint", "start_floor": 1, "target_floor": 3},
    )

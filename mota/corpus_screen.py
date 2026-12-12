"""Three-stage automated screening pipeline for Magic Tower corpora (RMXP & siblings)."""
import argparse
from collections import Counter, deque
from concurrent.futures import ProcessPoolExecutor
import json
import os
from pathlib import Path
import re
from stat import S_ISDIR
from time import perf_counter
import zlib

from .paths import OUTPUT_DIR, REPORTS_DIR, resolve_corpus_root
from .rgss import load, script_source, string


SKIP_CATEGORIES = frozenset({"字体", "魔塔素材", "魔塔软件", "魔塔脚本"})

CATEGORY_MAP = {
    "已知作者的魔塔": "known_author",
    "未知作者的魔塔": "unknown_author",
    "比赛用过的魔塔": "contest",
    "魔塔样板": "template",
    "flash魔塔及其衍生版本": "flash",
    "手机魔塔": "mobile",
}

CORE_STATIC_TRAITS = frozenset({"先攻", "魔攻", "连击", "坚固"})
EXTENDED_STATIC_TRAITS = frozenset({
    "破甲", "反击", "净化", "模仿", "重剑", "屠龙", "神圣", "魔防",
})
NAMED_ENEMY_TRAIT_NAMES = {
    4: "吸血",
    8: "坚固",
    16: "先攻",
    64: "魔攻",
    128: "连击",
    512: "破甲",
    2048: "无敌",
    4096: "模仿",
    9900: "反击",
    9920: "净化",
    9940: "自爆",
    9960: "仇恨",
}

STANDARD_KEY_NAMES = frozenset({"黄钥匙", "蓝钥匙", "红钥匙", "绿钥匙"})
KEY_SHORT_COLORS = {"黄": "黄钥匙", "蓝": "蓝钥匙", "红": "红钥匙", "绿": "绿钥匙"}
STANDARD_DOOR_NAMES = frozenset({"黄门", "蓝门", "红门", "绿门", "铁门"})
OBSTACLE_KEYWORDS = ("暗墙", "暗门", "网", "岩浆", "路障", "冰")
ENDING_KEYWORDS = ("结局", "通关", "魔王", "公主")
VICTORY_TEXT_RE = re.compile(r"恭喜[^。！？]*通关|你(?:已经)?通关了|你赢了|勇士消灭了|游戏胜利|测试完毕|(?:完美|最终|普通|隐藏|真正)结局")
FORCED_DEATH_RE = re.compile(r"(?:胜败|胜负|输赢|赢(?:或|还是)输|胜(?:或|还是)败)(?:皆|都(?:是|会|要|得)?|必)死")
DEATH_ENDING_RE = re.compile(r"结局[^。！？]*勇士(?:已经|最终)?(?:死亡|死了|死喽|死掉|死[。！？!]|死$)")
ENDING_CODES = frozenset({353, 354})

PASSIVE_ITEM_KEYWORDS = (
    "手册", "记录册", "传送器", "罗盘", "记事本", "帮助", "存档", "快捷", "指南", "攻略", "说明",
    "楼层", "飞行图鉴", "图鉴", "风向标", "成就", "未达成",
)
SPATIAL_OR_HIGH_TOOLS = (
    "破墙", "镐", "地震", "炸弹", "飞行", "对称飞", "任意门", "随意门",
    "圣水", "冰冻", "万能", "大黄门", "穿墙", "跳跃", "时光", "回溯", "魔杖",
)
SPATIAL_DESC_RE = re.compile(
    r"(?P<wall>摧毁一面墙|摧毁[^。！？]*墙|破墙|炸毁[^。！？]*墙)"
    r"|(?P<freeze>冰冻[^。！？]*熔岩|消去[^。！？]*熔岩)"
    r"|(?P<fly>对称飞)"
)
ENEMY_MUTATION_RE = re.compile(r"\$data_enemies\s*\[[^\]]+\]\.\w+\s*[+\-*/]?=")
SCRATCH_MAP_KEYWORDS = ("开始地图", "魔塔样板", "空白地图", "素材", "备用", "复制", "测试", "样板")
STANDARD_SWITCHES = frozenset({2, 9, 10, 46})
MONSTER_NAME_RE = re.compile(r"^怪物(\d+)(?:[A-Za-z_][A-Za-z0-9_]*)?$")
FLOOR_COLON_RE = re.compile(r"^(\d+)\s*[:：]\s*(-?\d+)$")
FLOOR_V1_RE = re.compile(r"^(\d)([0-9-])(\d{2})$")
FLOOR_3D_RE = re.compile(r"^([1-9])(\d{2})$")
RAND_CALL_RE = re.compile(r"(?<![A-Za-z0-9_])rand\s*\(")
VANILLA_RMXP_RAND_RE = re.compile(
    r"@current_action\.speed\b|roulette\[rand|@encounter_count\b|encounter_list\.size"
    r"|rand\(100\)\s*<\s*(?:eva|4\s*\*|second_hit)|rand\(amp|@wait_count\s*=\s*.*rand\("
)
BENIGN_RUBY_RE = re.compile(
    r"^(?:\$game_variables\[2\]\s*=|\$game_screen\.|\$game_system\.|Audio\.|Graphics\.|\$game_map\.events\[@event_id\]\.erase\b|erase\b)"
)


def _resolve_case_map(directory):
    return {e.name.lower(): Path(e.path) for e in os.scandir(directory)}


def _detect_engine(base_dir, *, excluded=()):
    try:
        entries = list(os.scandir(base_dir))
    except OSError:
        return None
    names = {e.name.lower(): e for e in entries if not excluded or Path(e.path) not in excluded}
    data_entry = names.get("data")
    if data_entry is not None and data_entry.is_dir():
        try:
            dnames = {de.name.lower() for de in os.scandir(data_entry.path)}
        except OSError:
            dnames = set()
        if any(n.endswith(".rxdata") for n in dnames):
            return "RMXP_unpacked"
        if any(n.endswith(".rvdata") for n in dnames):
            return "RMVX_unpacked"
        if any(n.endswith(".rvdata2") for n in dnames):
            return "RMVXA_unpacked"
        if "system.json" in dnames and any(n.endswith(".json") for n in dnames):
            return "RMMV_json"
    for archive_name in ("game.rgssad", "game.rgss2a", "game.rgss3a"):
        if archive_name in names:
            return "RGSS_encrypted"
    proj = names.get("project")
    if proj is not None and proj.is_dir() and "index.html" in names:
        return "HTML5_mota"
    if any(n.endswith(".swf") for n in names):
        return "Flash"
    if "game.exe" in names:
        return "Other_EXE"
    return None


def validate_corpus_root(root):
    root_path = Path(root)
    if not S_ISDIR(root_path.stat().st_mode):
        raise NotADirectoryError(f"Corpus root is not a directory: {root_path}")
    return root_path


def discover_corpus(root, *, exclude_dirs=()):
    """Detect a single game or the games in a caller-supplied directory tree."""
    root_path = validate_corpus_root(root)
    excluded = set()
    for entry in map(Path, exclude_dirs):
        if entry.anchor or not entry.parts or ".." in entry.parts:
            raise ValueError(f"Excluded directory must be relative to the corpus root: {entry}")
        excluded.add(root_path / entry)
    rmxp_games = []
    engine_counts = Counter()
    category_counts = Counter()
    asset_dirs = {"data", "graphics", "audio", "fonts", "save", "movies"}

    for dirpath, dirnames, _ in os.walk(root_path):
        engine = _detect_engine(dirpath, excluded=excluded)
        dirnames[:] = sorted(
            name for name in dirnames
            if name not in SKIP_CATEGORIES
            and name.lower() != ".git"
            and (not excluded or Path(dirpath, name) not in excluded)
            and (engine is None or name.lower() not in asset_dirs)
        )
        if engine is None:
            continue
        rel_path = Path(dirpath).relative_to(root_path)
        top_entry = rel_path.parts[0] if rel_path.parts else root_path.name
        category = CATEGORY_MAP.get(top_entry, "uncategorized")
        engine_counts[engine] += 1
        category_counts[category] += 1
        if engine == "RMXP_unpacked" and category not in ("template", "flash", "mobile"):
            rmxp_games.append((dirpath, rel_path.as_posix(), category))

    inventory = {
        "total_detected": sum(engine_counts.values()),
        "engine_counts": dict(engine_counts.most_common()),
        "category_counts": dict(category_counts.most_common()),
        "rmxp_candidates": len(rmxp_games),
    }
    return rmxp_games, inventory


def _detect_template_family(ce_list):
    names = [
        string(ce_list[i].name).strip() if (i < len(ce_list) and ce_list[i] is not None) else ""
        for i in range(1, 8)
    ]
    c1 = names[0] if len(names) > 0 else ""
    c2 = names[1] if len(names) > 1 else ""
    c3 = names[2] if len(names) > 2 else ""
    c4 = names[3] if len(names) > 3 else ""
    if "战斗" in c1 and "血" in c2 and ("攻防" in c3 or "能力" in c3 or "双人" in c3):
        if "双人" in c3:
            return "7630_dual"
        if "路障" in c4 or "机关" in c4 or "暗" in c4:
            return "7630_v2"
        if c4 == "开门":
            return "7630_v1"
        return "7630_other"
    return "other_rmxp"


def _has_rand_in_code(src):
    for raw_line in src.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if line and RAND_CALL_RE.search(line) and not VANILLA_RMXP_RAND_RE.search(line):
            return True
    return False


def _detect_combat_rng(ce_list, scripts):
    if len(ce_list) > 1 and ce_list[1] is not None:
        cmd_list = getattr(ce_list[1], "list", ()) or ()
        ruby_lines = []
        for cmd in cmd_list:
            if cmd.code in (355, 655) and cmd.parameters:
                ruby_lines.append(string(cmd.parameters[0]))
        if ruby_lines and _has_rand_in_code("\n".join(ruby_lines)):
            return True

    if not scripts:
        return False
    vanilla_battle_titles = frozenset({
        "Game_Battler 2", "Game_Battler 3",
        "Scene_Battle 1", "Scene_Battle 2", "Scene_Battle 3", "Scene_Battle 4",
    })
    combat_keywords = ("伤害", "战斗", "怪物", "EnemyView", "EnemyDate", "Battle", "Battler")
    for row in scripts:
        if not isinstance(row, list) or len(row) < 3 or not row[2]:
            continue
        title = string(row[1])
        if title in vanilla_battle_titles or not any(k in title for k in combat_keywords):
            continue
        try:
            src = script_source(row)
        except Exception:
            continue
        if _has_rand_in_code(src):
            return True
    return False


def _uses_named_enemy_property(scripts):
    """Detect whether Scripts.rxdata uses 7630_v1 Enemy_property @p1/@p2 named traits."""
    header = {
        "classEnemy_property",
        "@p1=$data_enemies[@enemyid].name.split(':')[1].to_i",
        "@p2=$data_enemies[@enemyid].name.split(':')[2].to_i",
    }
    for row in scripts or ():
        if not isinstance(row, list) or len(row) < 3 or not row[2]:
            continue
        if not re.search(r"enemy[ _]property", string(row[1]), re.I):
            continue
        try:
            lines = script_source(row).splitlines()
        except (ValueError, zlib.error):
            continue
        stripped = {"".join(line.split("#", 1)[0].split()) for line in lines}
        if header <= stripped:
            return True
    return False


def _event_messages(cmd_list):
    """Yield complete RMXP messages, joining only consecutive continuation lines."""
    lines = []
    for cmd in cmd_list:
        if cmd.code == 401 and cmd.parameters and lines:
            lines.append(string(cmd.parameters[0]))
            continue
        if lines:
            yield "".join(lines)
            lines = []
        if cmd.code == 101 and cmd.parameters:
            lines.append(string(cmd.parameters[0]))
    if lines:
        yield "".join(lines)


def _detect_nonstandard_gimmick(maps, common_events, scripts_data):
    command_lists = [
        page.list
        for mid in (1, 2)
        if getattr(maps.get(mid), "events", None)
        for event in maps[mid].events.values()
        for page in event.pages
    ]
    if len(common_events) > 1 and common_events[1] is not None:
        command_lists.append(common_events[1].list)

    def detect(message):
        message = re.sub(r"\s+", "", message)
        if "双方轮流" in message or "两名玩家A与B" in message or re.search(r"一名玩家[^。！？]*另一名玩家[^。！？]*轮流", message):
            return "two_player_alternating_turns"
        if re.search(r"本游戏要求勇士(?:必须)?死|(?<![不非])(?:自杀|死亡)通关", message):
            return "forced_death_objective"
        return None

    for commands in command_lists:
        for message in _event_messages(commands):
            if reason := detect(message):
                return reason
    for row in scripts_data or ():
        if not isinstance(row, list) or len(row) < 3 or not row[2]:
            continue
        try:
            source = script_source(row)
        except (ValueError, zlib.error):
            continue
        for literal in re.findall(r'["\x27]([^"\x27\r\n]+)["\x27]', source):
            if reason := detect(literal):
                return reason
    return None


def _detect_custom_combat_formula(scripts_data):
    """Find non-template variable inputs to hero/enemy combat arithmetic."""
    standard_vars = {1, 42, 44, 45, 46, 47, 53, 54, 55, 57, 58, 60, 70, 71, 104, 111, 116}
    combat_value = re.compile(
        r"@(?:ma|md|ea|ed|mhp|ehp|mmd|epdef|eatk|magicatk|edam|edamage|eatimes|reatk|purge)\b"
        r"|\.(?:atk|pdef|str|dex|damage)\b|\b(?:atk|attack|defense|damage)\b",
        re.I,
    )
    for row in scripts_data or ():
        if not isinstance(row, list) or len(row) < 3 or not row[2]:
            continue
        title = string(row[1])
        if not re.search(r"enemy[ _]property|战斗|伤害|combat|damage", title, re.I):
            continue
        try:
            source = script_source(row)
        except (ValueError, zlib.error):
            continue
        for raw_line in source.splitlines():
            line = raw_line.split("#", 1)[0]
            if not combat_value.search(line):
                continue
            for match in re.finditer(r"\$game_variables\[\s*(\d+)\s*\]", line):
                var = int(match.group(1))
                # Template indices and variable assignments are not formula inputs.
                if var in standard_vars or re.match(r"\s*(?:[+\-*/%]?=(?!=))", line[match.end():]):
                    continue
                operand = re.escape(match[0])
                if re.search(rf"[+\-*/%]\s*\(?\s*{operand}|{operand}\s*\)?\s*[+\-*/%]", line):
                    return f"{title.strip()}: V[{var}] in combat formula"
    return None


def _is_benign_ruby(blocks):
    for line in blocks:
        stripped = line.split("#", 1)[0].strip()
        if not stripped:
            continue
        if not BENIGN_RUBY_RE.match(stripped):
            return False
    return True


def _extract_ruby_blocks(cmd_list):
    blocks = []
    cur = []
    for cmd in cmd_list:
        if cmd.code == 355:
            if cur:
                blocks.append("\n".join(cur))
            cur = [string(cmd.parameters[0])] if cmd.parameters else []
        elif cmd.code == 655:
            if cmd.parameters:
                cur.append(string(cmd.parameters[0]))
        else:
            if cur:
                blocks.append("\n".join(cur))
                cur = []
    if cur:
        blocks.append("\n".join(cur))
    return blocks


def _common_commands(common_events, cid):
    return common_events[cid].list if 0 < cid < len(common_events) and common_events[cid] is not None else ()


def _literal_var_test(cmd):
    p = cmd.parameters
    if cmd.code == 111 and len(p) == 5 and p[0] == 1 and p[2] == p[4] == 0:
        return p[1], p[3]
    return None


def _with_var_tests(commands):
    """Associate each command with the enclosing literal equality tests and branch polarity."""
    guards = {}
    for cmd in commands:
        previous = guards.get(cmd.indent)
        guards = {depth: test for depth, test in guards.items() if depth < cmd.indent}
        yield cmd, tuple(guards.values())
        if test := _literal_var_test(cmd):
            guards[cmd.indent] = (*test, True)
        elif cmd.code == 411 and previous is not None:
            guards[cmd.indent] = (*previous[:2], False)


_CE11_CATEGORIES = {1: "item", 2: "weapon", 3: "armor"}
_CE11_GAIN_RE = re.compile(
    r"\$game_party\.gain_(item|weapon|armor)\(\s*\$game_variables\[\s*20\s*\]\s*,\s*\+?1\s*\)"
)


def _ce11_mode(common_events):
    commands = _common_commands(common_events, 11)
    gains = set()
    for i, (cmd, guards) in enumerate(_with_var_tests(commands)):
        if cmd.code != 355:
            continue
        lines = [string(cmd.parameters[0])]
        for j in range(i + 1, len(commands)):
            if commands[j].code != 655:
                break
            lines.append(string(commands[j].parameters[0]))
        code = "\n".join(line.split("#", 1)[0].rstrip("\\") for line in lines)
        categories = frozenset((val, matched) for var, val, matched in guards if var == 78)
        gains.update((categories, kind) for kind in _CE11_GAIN_RE.findall(code))
    if gains == {(frozenset({(cat, True)}), kind) for cat, kind in _CE11_CATEGORIES.items()}:
        return "category"
    if gains == {(frozenset(), "item")}:
        return "item_only"
    return "empty"


def _ce11_grant_kind(mode, category):
    if mode == "item_only":
        return "item"
    if mode == "category":
        return _CE11_CATEGORIES.get(category)
    return None


def _update_ce11_args(args, parameters):
    first, last, operation, operand_type, value = parameters[:5]
    for vid in (20, 78):
        if first <= vid <= last:
            args[vid] = value if operation == operand_type == 0 else None


def _item_grants(commands, ce11_mode):
    """Yield (kind, database ID, quantity) for explicit item increases and CE 11 calls."""
    args = {}
    for cmd in commands:
        p = cmd.parameters
        if cmd.code == 126 and len(p) >= 4 and p[1:3] == [0, 0]:
            yield "item", p[0], p[3]
        elif cmd.code == 127 and len(p) >= 4 and p[1:3] == [0, 0]:
            yield "weapon", p[0], p[3]
        elif cmd.code == 128 and len(p) >= 4 and p[1:3] == [0, 0]:
            yield "armor", p[0], p[3]
        elif cmd.code == 122 and len(p) >= 5:
            _update_ce11_args(args, p)
        elif cmd.code == 117 and p == [11] and (args.get(20) or 0) > 0:
            if kind := _ce11_grant_kind(ce11_mode, args.get(78)):
                yield kind, args[20], 1
        elif cmd.code in (402, 403, 404, 411, 412):
            args.clear()


def _death_disabled_on_combat(common_events):
    ending = _common_commands(common_events, 12)
    if any(_literal_var_test(cmd) == (19, 1) for cmd in ending):
        return False
    endings = [tests for cmd, tests in _with_var_tests(ending) if cmd.code in ENDING_CODES]
    if not endings or not all((19, 2, True) in tests for tests in endings):
        return False

    seen = {1}
    pending = [1]
    while pending:
        commands = [cmd for cmd in _common_commands(common_events, pending.pop())
                    if cmd.code not in (0, 108, 408)]
        for i, cmd in enumerate(commands):
            if cmd.code != 117 or not cmd.parameters:
                continue
            cid = cmd.parameters[0]
            if cid == 12:
                if i and commands[i - 1].indent == cmd.indent and (
                    commands[i - 1].code == 122 and commands[i - 1].parameters[:5] == [19, 19, 0, 0, 1]
                ):
                    return True
            elif cid not in seen:
                seen.add(cid)
                pending.append(cid)
    return False


def _map_pages(map_obj):
    for event in map_obj.events.values():
        yield from event.pages


def _forced_death_battle(commands):
    battle_seen = False
    for cmd in commands:
        if cmd.code == 117 and cmd.parameters == [1]:
            battle_seen = True
        elif battle_seen and cmd.code in ENDING_CODES:
            messages = [re.sub(r"\s+", "", msg) for msg in _event_messages(commands)]
            return any(FORCED_DEATH_RE.search(msg) for msg in messages) and any(
                DEATH_ENDING_RE.search(msg) for msg in messages
            )
    return False


def _blank_template_floor(map_obj):
    roles = set()
    for page in _map_pages(map_obj):
        cmds = [cmd for cmd in page.list if cmd.code not in (0, 108, 408)]
        if not cmds:
            graphic = page.graphic
            if graphic.tile_id or graphic.character_name:
                return False
            continue
        if len(cmds) == 1 and cmds[0].code == 117 and cmds[0].parameters == [17]:
            roles.add("maintenance")
        elif len(cmds) == 2 and cmds[0].code == 121 and cmds[1].code == 117 and cmds[1].parameters == [7]:
            if cmds[0].parameters == [2, 2, 1]:
                roles.add("up")
            elif cmds[0].parameters == [2, 2, 0]:
                roles.add("down")
            else:
                return False
        elif cmds[0].code != 241 or any(cmd.code not in (241, 116) for cmd in cmds):
            return False
    return roles == {"up", "down", "maintenance"} and not any(
        map_obj.data.at(x, y, z)
        for z in (1, 2) for y in range(map_obj.height) for x in range(map_obj.width)
    )


def _unfinished_top_floor(file_map, sys_obj, minfos, playable_mids, maps):
    names = {mid: string(info.name).strip() for mid, info in minfos.items()}
    all_names = set(names.values())
    floors = {}
    for mid in playable_mids:
        name = names[mid]
        if match := FLOOR_COLON_RE.fullmatch(name):
            tower_id, level = match.groups()
            floors.setdefault((tower_id, ":"), []).append((int(level), mid))
        elif match := FLOOR_V1_RE.fullmatch(name):
            tower_id, sign, level = match.groups()
            floors.setdefault((tower_id, ""), []).append((int(sign + level), mid))

    for (tower_id, separator), levels in floors.items():
        top, mid = max(levels)
        next_name = f"{tower_id}:{top + 1}" if separator else f"{tower_id}{top + 1:03d}"
        if top <= 0 or next_name in all_names or not maps.get(mid):
            continue
        if not separator and top == 101 and (1 in playable_mids or f"{tower_id}001" in all_names):
            continue
        if not _blank_template_floor(maps[mid]):
            continue
        if not any(
            cmd.code == 301 or (cmd.code == 117 and cmd.parameters == [1])
            for level, lower in levels if level < top and maps.get(lower)
            for page in _map_pages(maps[lower]) for cmd in page.list
        ):
            continue
        break
    else:
        return False

    # A candidate can have an ending on a map outside the reachable floor set.
    playable_and_start = {*playable_mids, sys_obj.start_map_id}
    for filename, path in file_map.items():
        match = re.fullmatch(r"map(\d+)\.rxdata", filename)
        if not match:
            continue
        mid = int(match[1])
        map_obj = maps.get(mid)
        if map_obj is None:
            try:
                map_obj = load(path)
            except (OSError, ValueError):
                return False
        for page in _map_pages(map_obj):
            if any(cmd.code in ENDING_CODES for cmd in page.list):
                return False
            if mid in playable_and_start and (
                any(cmd.code == 117 and cmd.parameters == [12] for cmd in page.list)
                or any(VICTORY_TEXT_RE.search(msg) for msg in _event_messages(page.list))
            ):
                return False
    return True


def _page_has_graphic(page):
    graphic = getattr(page, "graphic", None)
    return bool(graphic and (getattr(graphic, "tile_id", 0) or string(getattr(graphic, "character_name", ""))))


def _page_has_condition(page):
    cond = getattr(page, "condition", None)
    return bool(
        cond and (
            getattr(cond, "switch1_valid", False)
            or getattr(cond, "switch2_valid", False)
            or getattr(cond, "variable_valid", False)
            or getattr(cond, "self_switch_valid", False)
        )
    )


def _is_three_page_gate(pages):
    if len(pages) != 3:
        return False
    pg0, pg1, pg2 = pages
    if any(c.code for c in (getattr(pg2, "list", ()) or ())) or _page_has_graphic(pg2):
        return False
    c2 = getattr(pg2, "condition", None)
    if c2 and (getattr(c2, "switch1_valid", False) or getattr(c2, "switch2_valid", False) or getattr(c2, "variable_valid", False)):
        return False
    if _page_has_condition(pg0):
        return False
    c1 = getattr(pg1, "condition", None)
    if c1 and getattr(c1, "self_switch_valid", False):
        return False
    for c in (getattr(pg0, "list", ()) or ()):
        if not c.code:
            continue
        if (
            c.code in (101, 401, 108, 408, 115, 250, 411, 412)
            or (c.code == 111 and c.parameters == [0, 9, 0])
            or (c.code == 121 and len(c.parameters) >= 3 and all(sw in STANDARD_SWITCHES for sw in range(c.parameters[0], c.parameters[1] + 1)))
        ):
            continue
        return False
    return True


def _detect_static_gimmicks(playable_mids, maps):
    """Detect non-classic dynamic, puzzle, and trap mechanics on playable maps."""
    gate_switches = set()
    gate_vars = set()
    sw_on_counts = Counter()
    sw_off_counts = Counter()
    var_inc_mon = set()
    var_set_pos_mon = set()

    for mid in playable_mids:
        mobj = maps.get(mid)
        if mobj is None or not hasattr(mobj, "events"):
            continue
        mutex_pickups = Counter()
        for ev in mobj.events.values():
            pages = getattr(ev, "pages", ()) or ()
            if not pages:
                continue
            ename = string(getattr(ev, "name", "")).strip()
            pg0 = pages[0]
            cmds0 = getattr(pg0, "list", ()) or ()

            if (
                len(pages) >= 2
                and not any(c.code for c in cmds0)
                and not _page_has_graphic(pg0)
                and not _page_has_condition(pg0)
                and any(
                    _page_has_graphic(pg)
                    and (
                        getattr(getattr(pg, "condition", None), "switch1_valid", False)
                        or getattr(getattr(pg, "condition", None), "switch2_valid", False)
                        or getattr(getattr(pg, "condition", None), "variable_valid", False)
                    )
                    for pg in pages[1:]
                )
            ):
                return "appearing_wall_trap"

            last = pages[-1]
            last_cond = getattr(last, "condition", None)
            if (
                len(pages) >= 2
                and not any(c.code for c in (getattr(last, "list", ()) or ()))
                and not _page_has_graphic(last)
                and last_cond is not None
                and getattr(last_cond, "switch1_valid", False)
                and last_cond.switch1_id not in STANDARD_SWITCHES
            ):
                sw = last_cond.switch1_id
                is_pickup = any(
                    (c.code == 117 and c.parameters in ([2], [3], [11])) or c.code in (126, 311, 317)
                    for c in cmds0
                )
                sets_sw = any(
                    c.code == 121 and len(c.parameters) >= 3
                    and c.parameters[0] <= sw <= c.parameters[1] and c.parameters[2] == 0
                    for c in cmds0
                )
                if is_pickup and sets_sw:
                    mutex_pickups[sw] += 1

            if _is_three_page_gate(pages):
                c1 = getattr(pages[1], "condition", None)
                if c1 is not None:
                    if getattr(c1, "switch1_valid", False) and c1.switch1_id not in STANDARD_SWITCHES:
                        gate_switches.add(c1.switch1_id)
                    if getattr(c1, "switch2_valid", False) and c1.switch2_id not in STANDARD_SWITCHES:
                        gate_switches.add(c1.switch2_id)
                    if getattr(c1, "variable_valid", False) and c1.variable_id > 20:
                        gate_vars.add(c1.variable_id)

            all_cmds = [c for pg in pages for c in (getattr(pg, "list", ()) or ()) if c.code]
            is_monster = bool(MONSTER_NAME_RE.match(ename)) or any(
                c.code == 301 or (c.code == 117 and c.parameters == [1]) for c in all_cmds
            )

            for pg in pages:
                pg_cmds = getattr(pg, "list", ()) or ()
                has_facing_check = any(
                    c.code == 111 and len(c.parameters) >= 2 and c.parameters[0] == 6 and c.parameters[1] == -1
                    for c in pg_cmds
                )
                has_self_step = any(
                    c.code == 209 and len(c.parameters) >= 2 and c.parameters[0] == 0
                    and any(
                        1 <= getattr(mc, "code", 0) <= 14
                        for mc in (getattr(c.parameters[1], "list", ()) or ())
                    )
                    for c in pg_cmds
                )
                if has_facing_check and has_self_step:
                    return "push_block_puzzle"

                has_transfer = any(c.code == 201 for c in pg_cmds)
                has_stat_strip = any(
                    c.code == 317 and len(c.parameters) >= 4 and c.parameters[2] == 1 and c.parameters[1] in (2, 3)
                    for c in pg_cmds
                )
                if has_transfer and has_stat_strip:
                    return "portal_stat_strip_trap"

                for blk in _extract_ruby_blocks(pg_cmds):
                    if ENEMY_MUTATION_RE.search(blk):
                        return "dynamic_enemy_mutation"

                for idx_c, c in enumerate(pg_cmds):
                    if c.code == 111 and len(c.parameters) >= 3 and c.parameters[0] == 0:
                        sw_id = int(c.parameters[1])
                        cond_val = int(c.parameters[2])
                        if sw_id not in STANDARD_SWITCHES and cond_val in (0, 1):
                            ind = c.indent
                            in_else = False
                            then_ops = set()
                            else_ops = set()
                            for cj in pg_cmds[idx_c + 1:]:
                                if cj.indent == ind and cj.code == 411:
                                    in_else = True
                                    continue
                                if cj.indent == ind and cj.code == 412:
                                    break
                                if cj.indent < ind:
                                    break
                                if cj.code == 121 and len(cj.parameters) >= 3:
                                    if int(cj.parameters[0]) <= sw_id <= int(cj.parameters[1]):
                                        (else_ops if in_else else then_ops).add(int(cj.parameters[2]))
                            if (cond_val == 0 and 1 in then_ops and 0 in else_ops) or (
                                cond_val == 1 and 0 in then_ops and 1 in else_ops
                            ):
                                return "non_monotone_switch_toggle"

                for c in pg_cmds:
                    if c.code == 121 and len(c.parameters) >= 3:
                        for sw in range(c.parameters[0], c.parameters[1] + 1):
                            if sw not in STANDARD_SWITCHES:
                                if c.parameters[2] == 0:
                                    sw_on_counts[sw] += 1
                                elif c.parameters[2] == 1:
                                    sw_off_counts[sw] += 1
                    elif is_monster and c.code == 122 and len(c.parameters) >= 5:
                        v0, v1, op, src, val = c.parameters[:5]
                        for vid in range(v0, v1 + 1):
                            if vid > 20:
                                if op == 1:
                                    var_inc_mon.add(vid)
                                elif op == 0 and src == 0 and val > 0:
                                    var_set_pos_mon.add(vid)

        if any(cnt >= 2 for cnt in mutex_pickups.values()):
            return "mutually_exclusive_pickup_choice"

    if any(sw_on_counts[sw] >= 1 and sw_off_counts[sw] >= 1 for sw in gate_switches):
        return "nonmonotone_switch_puzzle"
    if any(v in var_inc_mon and v in var_set_pos_mon for v in gate_vars):
        return "nonmonotone_var_reset_puzzle"
    return None


def _extract_screen_equip_sets(actors, classes):
    if len(actors) <= 1 or actors[1] is None:
        return None, None, {}
    a1 = actors[1]
    init_ids = {}
    wid = int(getattr(a1, "weapon_id", 0) or 0)
    if wid > 0:
        init_ids[0] = ("weapon", wid)
    for idx in range(1, 5):
        aid = int(getattr(a1, f"armor{idx}_id", 0) or 0)
        if aid > 0:
            init_ids[idx] = ("armor", aid)
    cid = int(getattr(a1, "class_id", 0) or 0)
    if not classes or cid <= 0 or cid >= len(classes) or classes[cid] is None:
        return None, None, init_ids
    cls = classes[cid]
    wset = set(getattr(cls, "weapon_set", ()) or ())
    aset = set(getattr(cls, "armor_set", ()) or ())
    return wset, aset, init_ids


def _parse_screen_equip_item(kind, iid, weapons, armors, weapon_set, armor_set):
    if kind == "weapon":
        if not weapons or iid <= 0 or iid >= len(weapons) or weapons[iid] is None:
            return None
        if weapon_set is not None and iid not in weapon_set:
            return None
        eq = weapons[iid]
        if (
            int(getattr(eq, "atk", 0) or 0) != 0
            or int(getattr(eq, "pdef", 0) or 0) != 0
            or int(getattr(eq, "mdef", 0) or 0) != 0
            or int(getattr(eq, "agi_plus", 0) or 0) != 0
            or bool(getattr(eq, "plus_state_set", ()) or ())
        ):
            return None
        ea = int(getattr(eq, "str_plus", 0) or 0)
        ed = int(getattr(eq, "dex_plus", 0) or 0)
        ew = int(getattr(eq, "int_plus", 0) or 0)
        if ea < 0 or ed < 0 or ew < 0:
            return None
        return 0, ea, ed, ew
    if kind == "armor":
        if not armors or iid <= 0 or iid >= len(armors) or armors[iid] is None:
            return None
        if armor_set is not None and iid not in armor_set:
            return None
        eq = armors[iid]
        if (
            int(getattr(eq, "pdef", 0) or 0) != 0
            or int(getattr(eq, "mdef", 0) or 0) != 0
            or int(getattr(eq, "agi_plus", 0) or 0) != 0
            or int(getattr(eq, "auto_state_id", 0) or 0) != 0
        ):
            return None
        fields = getattr(eq, "fields", None)
        if isinstance(fields, dict) and "kind" in fields:
            akind = int(fields["kind"])
        else:
            raw_k = getattr(eq, "kind", 0)
            akind = int(raw_k) if isinstance(raw_k, int) else int(getattr(eq, "armor_kind", 0))
        if akind < 0 or akind > 3:
            return None
        ea = int(getattr(eq, "str_plus", 0) or 0)
        ed = int(getattr(eq, "dex_plus", 0) or 0)
        ew = int(getattr(eq, "int_plus", 0) or 0)
        if ea < 0 or ed < 0 or ew < 0:
            return None
        return 1 + akind, ea, ed, ew
    return None


def _has_manual_equip_slot(playable_mids, maps, ce11_mode, actors, classes, weapons, armors):
    """Detect non-monotone or active/zero-stat equipment switching mechanics."""
    if ce11_mode != "category" and not any(weapons[1:]) and not any(armors[1:]):
        return False
    weapon_set, armor_set, init_ids = _extract_screen_equip_sets(actors, classes)
    equips_by_slot = {}
    for mid in playable_mids:
        mobj = maps.get(mid)
        if mobj is None or not hasattr(mobj, "events"):
            continue
        for ev in mobj.events.values():
            pages = getattr(ev, "pages", ()) or ()
            if not pages:
                continue
            equip_grants = [
                (kind, iid)
                for pg in pages
                for kind, iid, qty in _item_grants(getattr(pg, "list", ()) or (), ce11_mode)
                if kind in ("weapon", "armor") and qty > 0
            ]
            if not equip_grants:
                continue
            all_cmds = [c for pg in pages for c in (getattr(pg, "list", ()) or ()) if c.code]
            ce_calls = {c.parameters[0] for c in all_cmds if c.code == 117 and c.parameters}
            codes_present = {c.code for c in all_cmds}
            if (14 in ce_calls) or (302 in codes_present) or (125 in codes_present and 102 in codes_present):
                return True
            parsed = [
                _parse_screen_equip_item(k, iid, weapons, armors, weapon_set, armor_set)
                for k, iid in equip_grants
            ]
            nonzero = [pe for pe in parsed if pe is not None and (pe[1] or pe[2] or pe[3])]
            if not all(pe is not None for pe in parsed) or len(nonzero) != 1:
                return True
            raw_slot, ea, ed, ew = nonzero[0]
            equips_by_slot.setdefault(raw_slot, []).append((ea, ed, ew))

    for raw_slot, stats_seq in equips_by_slot.items():
        if raw_slot in init_ids:
            init_kind, init_iid = init_ids[raw_slot]
            parsed_init = _parse_screen_equip_item(init_kind, init_iid, weapons, armors, weapon_set, armor_set)
            if parsed_init is not None and any(parsed_init[1:4]):
                stats_seq = [*stats_seq, parsed_init[1:4]]
        uniq = list(dict.fromkeys(stats_seq))
        is_monotone = all(
            all(x <= y for x, y in zip(a, b)) or all(x >= y for x, y in zip(a, b))
            for i, a in enumerate(uniq)
            for b in uniq[i + 1:]
        )
        if not is_monotone:
            return True
    return False


def _detect_p1_gimmick(file_map, sys_obj, minfos, common_events, playable_mids, maps):
    if _death_disabled_on_combat(common_events):
        return "death_disabled_on_combat"
    if any(
        _forced_death_battle(page.list)
        for mid in playable_mids if maps.get(mid)
        for page in _map_pages(maps[mid])
    ):
        return "forced_death_objective"
    if _unfinished_top_floor(file_map, sys_obj, minfos, playable_mids, maps):
        return "unfinished_top_floor"
    return None


def find_playable_maps(file_map, sys_obj, minfos, ce_list=None):
    """Discover reachable playable floor map IDs excluding title/template scratch maps."""
    name_by_mid = {}
    name_to_mids = {}
    for mid, info in sorted(minfos.items()):
        mname = string(getattr(info, "name", "")).strip()
        name_by_mid[mid] = mname
        name_to_mids.setdefault(mname, []).append(mid)

    start_mid = getattr(sys_obj, "start_map_id", 0) or 0
    ce_list = ce_list or ()
    use_3d_floors = sum(1 for mname in name_by_mid.values() if FLOOR_3D_RE.match(mname)) >= 2

    def _is_scratch(mid):
        if mid not in minfos:
            return True
        mname = name_by_mid[mid]
        if mid == start_mid and ("开始" in mname or not mname):
            return True
        return any(kw in mname for kw in SCRATCH_MAP_KEYWORDS)

    loaded_maps = {}

    def _load_map(mid):
        if mid in loaded_maps:
            return loaded_maps[mid]
        mp = file_map.get(f"map{mid:03d}.rxdata")
        if mp is None:
            loaded_maps[mid] = None
            return None
        try:
            mobj = load(mp)
        except Exception:
            mobj = None
        loaded_maps[mid] = mobj
        return mobj

    seeds = []
    has_difficulty_choice = False
    if start_mid in minfos:
        smap = _load_map(start_mid)
        if smap is not None and hasattr(smap, "events"):
            checked_ce = set()
            for ev in smap.events.values():
                for pg in getattr(ev, "pages", ()) or ():
                    for cmd in getattr(pg, "list", ()) or ():
                        if cmd.code == 102:
                            has_difficulty_choice = True
                        elif cmd.code == 201 and cmd.parameters and cmd.parameters[0] == 0:
                            dst = cmd.parameters[1]
                            if dst in minfos and not _is_scratch(dst):
                                seeds.append(dst)
                        elif cmd.code == 117 and cmd.parameters:
                            cid = cmd.parameters[0]
                            if cid not in checked_ce and 0 < cid < len(ce_list) and ce_list[cid] is not None:
                                checked_ce.add(cid)
                                for ccmd in getattr(ce_list[cid], "list", ()) or ():
                                    if ccmd.code == 201 and ccmd.parameters and ccmd.parameters[0] == 0:
                                        dst = ccmd.parameters[1]
                                        if dst in minfos and not _is_scratch(dst):
                                            seeds.append(dst)

    if not seeds:
        if start_mid in minfos and not _is_scratch(start_mid):
            seeds.append(start_mid)
        elif 1 in minfos and not _is_scratch(1):
            m1_name = name_by_mid.get(1, "")
            if m1_name.startswith(("00", "OO")) or m1_name in ("0", "0层"):
                seeds.append(1)
        if not seeds:
            for candidate_name in ("1:1", "1001"):
                for mid in name_to_mids.get(candidate_name, ()):
                    if not _is_scratch(mid):
                        seeds.append(mid)
                        break
                if seeds:
                    break
        if not seeds:
            for mid, mname in sorted(name_by_mid.items()):
                if not _is_scratch(mid) and (
                    FLOOR_COLON_RE.match(mname)
                    or FLOOR_V1_RE.match(mname)
                    or (use_3d_floors and FLOOR_3D_RE.match(mname))
                ):
                    seeds.append(mid)
                    break

    visited = []
    seen = set()
    q = deque()
    for s in seeds:
        if s in minfos and s not in seen and not _is_scratch(s):
            seen.add(s)
            q.append(s)

    while q:
        mid = q.popleft()
        visited.append(mid)
        mobj = _load_map(mid)
        if mobj is None or not hasattr(mobj, "events"):
            continue
        mname = name_by_mid.get(mid, "")
        colon_match = FLOOR_COLON_RE.match(mname)
        v1_match = FLOOR_V1_RE.match(mname) if colon_match is None else None
        m3_match = FLOOR_3D_RE.match(mname) if (use_3d_floors and colon_match is None and v1_match is None) else None
        has_up_stair = False
        has_down_stair = False
        tower_switches = set()

        for ev in mobj.events.values():
            ename = string(getattr(ev, "name", "")).strip()
            for pg in getattr(ev, "pages", ()) or ():
                cmds = getattr(pg, "list", ()) or ()
                if not any(c.code for c in cmds):
                    continue
                calls_ce7 = False
                set_sw2_down = False
                set_sw2_up = False
                ev_tower_ids = set()
                for cmd in cmds:
                    if cmd.code == 201 and cmd.parameters and cmd.parameters[0] == 0:
                        dst = cmd.parameters[1]
                        if dst in minfos and dst not in seen and not _is_scratch(dst):
                            seen.add(dst)
                            q.append(dst)
                    elif cmd.code == 117 and cmd.parameters == [7]:
                        calls_ce7 = True
                    elif cmd.code == 121 and len(cmd.parameters) >= 3 and cmd.parameters[0] <= 2 <= cmd.parameters[1]:
                        if cmd.parameters[2] == 0:
                            set_sw2_down = True
                        else:
                            set_sw2_up = True
                    elif cmd.code == 122 and len(cmd.parameters) >= 5 and cmd.parameters[0] == 3 and cmd.parameters[1] == 3:
                        if cmd.parameters[2] == 0 and cmd.parameters[3] == 0:
                            ev_tower_ids.add(str(cmd.parameters[4]))

                if calls_ce7:
                    tower_switches.update(ev_tower_ids)
                    if "上楼" in ename or set_sw2_up:
                        has_up_stair = True
                    if "下楼" in ename or set_sw2_down:
                        has_down_stair = True
                    if not ("上楼" in ename or "下楼" in ename or set_sw2_up or set_sw2_down):
                        has_up_stair = True
                        has_down_stair = True

        stair_targets = []
        if colon_match is not None:
            t_id, fl = colon_match.group(1), int(colon_match.group(2))
            if has_up_stair:
                nxt = fl + 1
                if nxt == 0:
                    if 1 in minfos:
                        stair_targets.append(1)
                    stair_targets.extend(name_to_mids.get(f"{t_id}:0", ()))
                    stair_targets.extend(name_to_mids.get(f"{t_id}:1", ()))
                else:
                    stair_targets.extend(name_to_mids.get(f"{t_id}:{nxt}", ()))
            if has_down_stair:
                prv = fl - 1
                if prv == 0:
                    if 1 in minfos:
                        stair_targets.append(1)
                    stair_targets.extend(name_to_mids.get(f"{t_id}:0", ()))
                    stair_targets.extend(name_to_mids.get(f"{t_id}:-1", ()))
                else:
                    stair_targets.extend(name_to_mids.get(f"{t_id}:{prv}", ()))
            for t_sw in tower_switches:
                stair_targets.extend(name_to_mids.get(f"{t_sw}:1", ()))
                stair_targets.extend(name_to_mids.get(f"{t_sw}:-1", ()))
        elif v1_match is not None:
            t_id, sign_ch, dd = v1_match.group(1), v1_match.group(2), v1_match.group(3)
            if sign_ch == "-":
                fl = int(dd)
                if has_up_stair:
                    if fl == 1:
                        if 1 in minfos:
                            stair_targets.append(1)
                        stair_targets.extend(name_to_mids.get(f"{t_id}001", ()))
                    else:
                        stair_targets.extend(name_to_mids.get(f"{t_id}-{fl - 1:02d}", ()))
                if has_down_stair:
                    stair_targets.extend(name_to_mids.get(f"{t_id}-{fl + 1:02d}", ()))
            else:
                num = int(sign_ch + dd)
                if has_up_stair:
                    stair_targets.extend(name_to_mids.get(f"{t_id}{num + 1:03d}", ()))
                    if num == 101:
                        if 1 in minfos:
                            stair_targets.append(1)
                        stair_targets.extend(name_to_mids.get(f"{t_id}001", ()))
                if has_down_stair:
                    if num == 1:
                        if 1 in minfos:
                            stair_targets.append(1)
                        for key in (f"{t_id}000", f"{t_id}-01", f"{t_id}101"):
                            stair_targets.extend(name_to_mids.get(key, ()))
                    else:
                        stair_targets.extend(name_to_mids.get(f"{t_id}{num - 1:03d}", ()))
            for t_sw in tower_switches:
                for key in (f"{t_sw}001", f"{t_sw}101", f"{t_sw}-01", f"{t_sw}:1", f"{t_sw}:-1"):
                    stair_targets.extend(name_to_mids.get(key, ()))
        elif m3_match is not None:
            t_id, fl = m3_match.group(1), int(m3_match.group(2))
            if has_up_stair:
                stair_targets.extend(name_to_mids.get(f"{t_id}{fl + 1:02d}", ()))
            if has_down_stair:
                if fl == 1:
                    if 1 in minfos:
                        stair_targets.append(1)
                    stair_targets.extend(name_to_mids.get("00", ()))
                    stair_targets.extend(name_to_mids.get(f"{t_id}00", ()))
                else:
                    stair_targets.extend(name_to_mids.get(f"{t_id}{fl - 1:02d}", ()))
            for t_sw in tower_switches:
                stair_targets.extend(name_to_mids.get(f"{t_sw}01", ()))
        elif mid == 1 or mname.startswith(("00", "OO")):
            t_ids = {"1"} | tower_switches
            for t_id in t_ids:
                if has_up_stair:
                    for key in (f"{t_id}:1", f"{t_id}001", f"{t_id}01"):
                        stair_targets.extend(name_to_mids.get(key, ()))
                if has_down_stair:
                    for key in (f"{t_id}:-1", f"{t_id}-01", f"{t_id}101", f"{t_id}001"):
                        stair_targets.extend(name_to_mids.get(key, ()))

        for dst in stair_targets:
            if dst in minfos and dst not in seen and not _is_scratch(dst):
                seen.add(dst)
                q.append(dst)

    for mid in (1, 2):
        _load_map(mid)  # Intro text can live outside the playable floor set.
    return visited, loaded_maps, has_difficulty_choice


def _classify_item_name(item_name):
    if item_name in STANDARD_KEY_NAMES:
        return "key", item_name
    if any(kw in item_name for kw in PASSIVE_ITEM_KEYWORDS) and not any(
        skw in item_name for skw in ("万能", "铁门", "大黄门", "破墙", "地震", "飞行")
    ):
        return "passive", item_name
    return "special", item_name


def _assign_scale(monsters_total):
    if monsters_total < 5:
        return "empty"
    if monsters_total <= 40:
        return "micro"
    if monsters_total <= 120:
        return "small"
    if monsters_total <= 300:
        return "medium"
    return "large"


def classify_tower(rec):
    """Assign purity tier (S0/S1/S2/D/X), scale bucket, and reasons from extracted features."""
    scale = _assign_scale(rec.get("monsters_total", 0))
    gimmick_reasons = [
        f"{flag}:{rec[flag]}"
        for flag in ("nonstandard_gimmick", "custom_combat_formula")
        if rec.get(flag)
    ]
    if gimmick_reasons and not rec.get("parse_error"):
        return "S2_gimmick_or_unsupported", scale, gimmick_reasons

    if rec.get("parse_error") or rec.get("playable_maps", 0) == 0 or rec.get("monsters_total", 0) < 5:
        reasons = []
        if rec.get("parse_error"):
            reasons.append(f"parse_error:{rec['parse_error']}")
        if rec.get("playable_maps", 0) == 0:
            reasons.append("no_playable_maps")
        if rec.get("monsters_total", 0) < 5:
            reasons.append("monsters_lt_5")
        return "X_invalid_or_empty", scale, reasons
    reasons = []
    if rec.get("template_family") in ("other_rmxp", "7630_dual"):
        reasons.append(f"template:{rec['template_family']}")
    if rec.get("has_combat_rng"):
        reasons.append("combat_rng")
    if rec.get("has_event_rng"):
        reasons.append("event_rng")
    if rec.get("monster_choice_count", 0) > 0:
        reasons.append(f"monster_choices={rec['monster_choice_count']}")
    if rec.get("monster_ruby_count", 0) > 0:
        reasons.append(f"monster_ruby={rec['monster_ruby_count']}")
    if rec.get("nonstandard_ce_calls", 0) > 3:
        reasons.append(f"nonstd_ce={rec['nonstandard_ce_calls']}")
    if rec.get("custom_ruby_events", 0) > 8:
        reasons.append(f"custom_ruby={rec['custom_ruby_events']}")
    if reasons:
        return "D_dynamic_or_custom", scale, reasons

    if rec.get("static_gimmick"):
        return "S2_gimmick_or_unsupported", scale, [f"static_gimmick:{rec['static_gimmick']}"]

    dyn_traits = rec.get("dynamic_spatial_traits", ())
    ext_traits = rec.get("extended_static_traits", ())
    special_tools = rec.get("special_tools", ())

    if (
        not dyn_traits
        and not ext_traits
        and rec.get("shops_count", 0) == 0
        and not special_tools
        and rec.get("dark_wall_count", 0) == 0
        and rec.get("custom_ruby_events", 0) == 0
        and rec.get("nonstandard_ce_calls", 0) == 0
        and rec.get("switch_gate_count", 0) <= 2
    ):
        return "S0_pure_static", scale, []

    s1_reasons = []
    if dyn_traits:
        s1_reasons.append(f"dyn_traits:{','.join(dyn_traits[:4])}")
    if rec.get("custom_ruby_events", 0) > 3:
        s1_reasons.append(f"custom_ruby={rec['custom_ruby_events']}")
    if rec.get("nonstandard_ce_calls", 0) > 1:
        s1_reasons.append(f"nonstd_ce={rec['nonstandard_ce_calls']}")
    high_tools = [
        tool for tool in special_tools
        if any(kw in tool for kw in SPATIAL_OR_HIGH_TOOLS)
    ]
    if high_tools:
        s1_reasons.append(f"high_tools:{','.join(high_tools[:4])}")

    if not s1_reasons:
        if ext_traits:
            reasons.append(f"ext_traits:{','.join(ext_traits[:4])}")
        if rec.get("shops_count", 0) > 0:
            reasons.append(f"shops={rec['shops_count']}")
        if special_tools:
            reasons.append(f"tools:{','.join(special_tools[:4])}")
        if rec.get("dark_wall_count", 0) > 0:
            reasons.append(f"dark_walls={rec['dark_wall_count']}")
        if rec.get("custom_ruby_events", 0) > 0:
            reasons.append(f"custom_ruby={rec['custom_ruby_events']}")
        if rec.get("nonstandard_ce_calls", 0) > 0:
            reasons.append(f"nonstd_ce={rec['nonstandard_ce_calls']}")
        if rec.get("switch_gate_count", 0) > 2:
            reasons.append(f"switches={rec['switch_gate_count']}")
        return "S1_classic_static", scale, reasons

    return "S2_spatial_or_tool_static", scale, s1_reasons


def screen_rmxp_tower(game_dir_str, rel_path, category):
    """Stage 2: Load core RMXP databases and audit playable maps for one tower."""
    game_dir = Path(game_dir_str)
    rec = {
        "rel_path": rel_path,
        "name": game_dir.name,
        "category": category,
        "parse_error": None,
        "template_family": "unknown",
        "has_combat_rng": False,
        "has_event_rng": False,
        "nonstandard_gimmick": None,
        "static_gimmick": None,
        "custom_combat_formula": None,
        "has_difficulty_choice": False,
        "total_maps": 0,
        "playable_maps": 0,
        "monsters_total": 0,
        "monster_types": 0,
        "gems_count": 0,
        "potions_count": 0,
        "doors_total": 0,
        "doors_by_name": {},
        "keys_total": 0,
        "keys_by_name": {},
        "shops_count": 0,
        "dark_wall_count": 0,
        "switch_gate_count": 0,
        "monster_choice_count": 0,
        "monster_ruby_count": 0,
        "custom_ruby_events": 0,
        "nonstandard_ce_calls": 0,
        "has_ending": False,
        "enemy_traits_used": [],
        "core_static_traits": [],
        "extended_static_traits": [],
        "dynamic_spatial_traits": [],
        "special_tools": [],
        "passive_items": [],
    }

    try:
        top_map = _resolve_case_map(game_dir)
        data_dir = top_map.get("data")
        if data_dir is None:
            rec["parse_error"] = "missing_data_dir"
            tier, scale, reasons = classify_tower(rec)
            rec.update({"tier": tier, "scale": scale, "tier_reasons": reasons})
            return rec

        fmap = _resolve_case_map(data_dir)
        sys_p = fmap.get("system.rxdata")
        mi_p = fmap.get("mapinfos.rxdata")
        ce_p = fmap.get("commonevents.rxdata") or fmap.get("commonevent.rxdata")
        en_p = fmap.get("enemies.rxdata") or fmap.get("enemy.rxdata")
        it_p = fmap.get("items.rxdata")
        sc_p = fmap.get("scripts.rxdata") or fmap.get("script.rxdata")

        if not (sys_p and mi_p and ce_p and en_p):
            rec["parse_error"] = "missing_core_rxdata"
            tier, scale, reasons = classify_tower(rec)
            rec.update({"tier": tier, "scale": scale, "tier_reasons": reasons})
            return rec

        sys_obj = load(sys_p)
        minfos = load(mi_p)
        ce_list = load(ce_p) or []
        enemies = load(en_p) or []
        items = load(it_p) if it_p else []
        scripts = load(sc_p) if sc_p else []
        wp_p = fmap.get("weapons.rxdata")
        ar_p = fmap.get("armors.rxdata")
        ac_p = fmap.get("actors.rxdata")
        cl_p = fmap.get("classes.rxdata")
        weapons = (load(wp_p) or []) if wp_p else []
        armors = (load(ar_p) or []) if ar_p else []
        actors = (load(ac_p) or []) if ac_p else []
        classes = (load(cl_p) or []) if cl_p else []

        rec["total_maps"] = len(minfos)
        rec["template_family"] = _detect_template_family(ce_list)
        rec["has_combat_rng"] = _detect_combat_rng(ce_list, scripts)

        playable_mids, loaded_maps, has_diff = find_playable_maps(
            fmap, sys_obj, minfos, ce_list
        )
        rec["playable_maps"] = len(playable_mids)
        rec["has_difficulty_choice"] = has_diff
        rec["nonstandard_gimmick"] = (
            _detect_p1_gimmick(fmap, sys_obj, minfos, ce_list, playable_mids, loaded_maps)
            or _detect_nonstandard_gimmick(loaded_maps, ce_list, scripts)
        )
        ce11_mode = _ce11_mode(ce_list)
        rec["static_gimmick"] = _detect_static_gimmicks(playable_mids, loaded_maps)
        if rec["static_gimmick"] is None and _has_manual_equip_slot(
            playable_mids, loaded_maps, ce11_mode, actors, classes, weapons, armors
        ):
            rec["static_gimmick"] = "manual_equip_slot"
        if not rec.get("custom_script"):
            rec["custom_combat_formula"] = _detect_custom_combat_formula(scripts)

        item_names = {}
        item_descs = {}
        for idx, it in enumerate(items):
            if it is not None and hasattr(it, "name"):
                item_names[idx] = string(it.name).strip()
                item_descs[idx] = string(getattr(it, "description", "")).strip()

        elem_names = [string(el).strip() for el in getattr(sys_obj, "elements", ()) or ()]
        placed_enemy_ids = set()
        doors_by_name = Counter()
        keys_by_name = Counter()
        special_tools = set()
        passive_items = set()

        for mid in playable_mids:
            mobj = loaded_maps.get(mid)
            if mobj is None or not hasattr(mobj, "events"):
                continue
            for eid, ev in mobj.events.items():
                pages = getattr(ev, "pages", ()) or ()
                if not pages:
                    continue
                ename = string(getattr(ev, "name", "")).strip()
                pg0 = pages[0]
                cmds0 = getattr(pg0, "list", ()) or ()

                # Skip standard 7630 parallel floor handler boilerplate
                if getattr(pg0, "trigger", 0) == 4 or eid == 3 and ename == "EV003":
                    codes_nz = [c.code for c in cmds0 if c.code]
                    if all(
                        (c.code == 117 and c.parameters in ([17], [10]))
                        or (c.code == 121 and len(c.parameters) >= 2 and c.parameters[0] in STANDARD_SWITCHES)
                        or c.code in (108, 408)
                        for c in cmds0 if c.code
                    ):
                        continue

                all_cmds = []
                for pg in pages:
                    all_cmds.extend(getattr(pg, "list", ()) or ())
                if not any(c.code for c in all_cmds):
                    continue

                ce_calls = {
                    c.parameters[0]
                    for c in all_cmds
                    if c.code == 117 and c.parameters
                }
                codes_present = {c.code for c in all_cmds if c.code}
                ruby_blocks = _extract_ruby_blocks(all_cmds) if (355 in codes_present or 655 in codes_present) else ()
                has_non_benign_ruby = bool(ruby_blocks) and not all(
                    _is_benign_ruby(blk.splitlines()) for blk in ruby_blocks
                )

                # Identify enemy ID if monster
                mm = MONSTER_NAME_RE.match(ename)
                is_monster = bool(mm) or (1 in ce_calls)
                is_gem = (not is_monster) and ((3 in ce_calls) or (317 in codes_present) or ("宝石" in ename))
                is_potion = (not is_monster) and ((2 in ce_calls) or (311 in codes_present) or ("血瓶" in ename))
                is_door = (not is_monster) and ((4 in ce_calls) or (ename in STANDARD_DOOR_NAMES))
                is_dark = (not is_monster) and ((15 in ce_calls) or any(kw in ename for kw in OBSTACLE_KEYWORDS))
                is_shop = (14 in ce_calls) or ("商店" in ename)

                if is_monster:
                    rec["monsters_total"] += 1
                    enemy_id = int(mm.group(1)) if mm else None
                    if enemy_id is None:
                        for c in all_cmds:
                            if c.code == 122 and len(c.parameters) >= 5 and c.parameters[0] == 4 and c.parameters[1] == 4:
                                enemy_id = c.parameters[4]
                                break
                    if enemy_id is not None and 0 < enemy_id < len(enemies) and enemies[enemy_id] is not None:
                        placed_enemy_ids.add(enemy_id)
                    if 102 in codes_present:
                        rec["monster_choice_count"] += 1
                    if has_non_benign_ruby:
                        rec["monster_ruby_count"] += 1

                if is_gem:
                    rec["gems_count"] += 1
                    if has_non_benign_ruby:
                        rec["monster_ruby_count"] += 1

                if is_potion:
                    rec["potions_count"] += 1

                if is_door:
                    dname = ename if ename in STANDARD_DOOR_NAMES else "其他门"
                    doors_by_name[dname] += 1
                    rec["doors_total"] += 1

                if is_dark:
                    rec["dark_wall_count"] += 1

                if is_shop:
                    rec["shops_count"] += 1

                if (12 in ce_calls) or (354 in codes_present) or any(kw in ename for kw in ENDING_KEYWORDS):
                    rec["has_ending"] = True

                # Event RNG (Control Variables Random)
                if any(c.code == 122 and len(c.parameters) >= 4 and c.parameters[3] == 2 for c in all_cmds):
                    rec["has_event_rng"] = True

                # HP multiplier / Holy Water event (copies Actor 1 HP to variable then adds to HP)
                for pg in pages:
                    pg_cmds = getattr(pg, "list", ()) or ()
                    hp_copy_vars = set()
                    for c in pg_cmds:
                        p = c.parameters
                        if c.code == 122 and len(p) >= 6 and p[2] == 0 and p[3] == 4 and p[4] == 1 and p[5] == 2:
                            hp_copy_vars.update(range(p[0], p[1] + 1))
                        elif hp_copy_vars and c.code == 311 and len(p) >= 4 and p[1] == 0 and p[2] == 1 and p[3] in hp_copy_vars:
                            special_tools.add("圣水")
                            break

                # Direct 126 item grants + 7630 CE 11 V[20] grants
                items_gained = [
                    (iid, qty) for page in pages
                    for kind, iid, qty in _item_grants(page.list, ce11_mode)
                    if kind == "item" and qty > 0
                ]
                # A variable-operand gain still identifies an item even when its quantity is unknown.
                items_gained.extend(
                    (c.parameters[0], 1) for c in all_cmds
                    if c.code == 126 and len(c.parameters) >= 4 and c.parameters[1:3] == [0, 1]
                )

                counted_std_key = False
                for iid, qty in items_gained:
                    iname = item_names.get(iid, f"item_{iid}")
                    if not iname:
                        continue
                    kind, label = _classify_item_name(iname)
                    if kind == "key":
                        keys_by_name[label] += qty
                        rec["keys_total"] += qty
                        counted_std_key = True
                    elif kind == "passive":
                        passive_items.add(label)
                    else:
                        special_tools.add(label)
                        if m_desc := SPATIAL_DESC_RE.search(item_descs.get(iid, "")):
                            tag = "破墙" if m_desc.group("wall") else ("冰冻" if m_desc.group("freeze") else "对称飞")
                            special_tools.add(f"{label}({tag})")

                # Item possession checks (code 111, p[0] == 8) can reference spatial tools placed elsewhere
                for c in all_cmds:
                    if c.code == 111 and len(c.parameters) >= 2 and c.parameters[0] == 8:
                        iid = c.parameters[1]
                        iname = item_names.get(iid, "")
                        if not iname:
                            continue
                        kind, label = _classify_item_name(iname)
                        if kind == "special":
                            if any(kw in label for kw in SPATIAL_OR_HIGH_TOOLS):
                                special_tools.add(label)
                            elif m_desc := SPATIAL_DESC_RE.search(item_descs.get(iid, "")):
                                tag = "破墙" if m_desc.group("wall") else ("冰冻" if m_desc.group("freeze") else "对称飞")
                                special_tools.add(f"{label}({tag})")

                if not counted_std_key and 11 not in ce_calls and ename in STANDARD_KEY_NAMES and not is_monster and not is_door:
                    keys_by_name[ename] += 1
                    rec["keys_total"] += 1

                # Custom Ruby outside monster/gem/potion/door events
                if not (is_monster or is_gem) and has_non_benign_ruby:
                    rec["custom_ruby_events"] += 1

                # Nonstandard CE calls (> 17)
                nonstd = sum(1 for cid in ce_calls if cid > 17)
                rec["nonstandard_ce_calls"] += nonstd

                # Non-boilerplate switch gates (code == 121 outside STANDARD_SWITCHES)
                has_custom_sw = any(
                    c.code == 121
                    and len(c.parameters) >= 2
                    and any(sw not in STANDARD_SWITCHES for sw in range(c.parameters[0], c.parameters[1] + 1))
                    for c in all_cmds
                )
                if has_custom_sw:
                    rec["switch_gate_count"] += 1

        used_traits = set()
        uses_named_traits = _uses_named_enemy_property(scripts)
        for enemy_id in placed_enemy_ids:
            en = enemies[enemy_id]
            if uses_named_traits:
                disp = string(getattr(en, "name", "")).strip()
                for field in disp.split(":", 3)[1:3]:
                    if m_code := re.match(r"\s*[+-]?[0-9]+(?:_[0-9]+)*", field):
                        code = int(m_code[0])
                        if code:
                            used_traits.add(NAMED_ENEMY_TRAIT_NAMES.get(code, f"named_{code}"))
                continue
            eranks = getattr(getattr(en, "element_ranks", None), "values", None)
            if not eranks:
                continue
            for ei, rank in enumerate(eranks):
                if 0 < ei < len(elem_names) and rank == 1 and elem_names[ei]:
                    used_traits.add(elem_names[ei])

        rec["monster_types"] = len(placed_enemy_ids)
        rec["doors_by_name"] = dict(doors_by_name)
        rec["keys_by_name"] = dict(keys_by_name)
        rec["special_tools"] = sorted(special_tools)
        rec["passive_items"] = sorted(passive_items)
        rec["enemy_traits_used"] = sorted(used_traits)
        rec["core_static_traits"] = sorted(t for t in used_traits if t in CORE_STATIC_TRAITS)
        rec["extended_static_traits"] = sorted(t for t in used_traits if t in EXTENDED_STATIC_TRAITS)
        rec["dynamic_spatial_traits"] = sorted(
            t for t in used_traits if t not in CORE_STATIC_TRAITS and t not in EXTENDED_STATIC_TRAITS
        )

    except Exception as exc:
        rec["parse_error"] = f"{type(exc).__name__}:{str(exc)[:80]}"

    tier, scale, reasons = classify_tower(rec)
    rec["tier"] = tier
    rec["scale"] = scale
    rec["tier_reasons"] = reasons
    return rec


def _worker_star(args):
    return screen_rmxp_tower(*args)


def screen_corpus(root, json_out=None, report_out=None, workers=None, *, exclude_dirs=()):
    """Run Stage 1 discovery -> parallel Stage 2 feature audit -> Stage 3 classification & report."""
    t0 = perf_counter()
    rmxp_games, inventory = discover_corpus(root, exclude_dirs=exclude_dirs)
    worker_count = workers or min(max((os.cpu_count() or 4) // 2, 1), 16)

    if worker_count > 1 and len(rmxp_games) > 20:
        with ProcessPoolExecutor(max_workers=worker_count) as pool:
            catalog = list(pool.map(_worker_star, rmxp_games, chunksize=8))
    else:
        catalog = [screen_rmxp_tower(*g) for g in rmxp_games]

    elapsed = perf_counter() - t0
    tier_counts = Counter(r["tier"] for r in catalog)
    family_counts = Counter(r["template_family"] for r in catalog)

    summary = {
        "elapsed_seconds": round(elapsed, 2),
        "workers": worker_count,
        "inventory": inventory,
        "screened_rmxp_games": len(catalog),
        "tier_counts": dict(tier_counts.most_common()),
        "template_family_counts": dict(family_counts.most_common()),
    }

    if json_out is not None:
        json_path = Path(json_out)
        json_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(
            json.dumps({"summary": summary, "towers": catalog}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    if report_out is not None:
        md = generate_report(summary, catalog)
        report_path = Path(report_out)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(md, encoding="utf-8")

    return summary, catalog


def _shortlist_key(rec):
    return (
        1 if rec["has_ending"] else 0,
        1 if (rec["doors_total"] > 0 and rec["gems_count"] > 0) else 0,
        -abs(rec["monsters_total"] - 70),
        rec["rel_path"],
    )


def generate_report(summary, catalog):
    """Render concise Markdown summary, Tier x Scale matrix, and curated shortlists."""
    inv = summary["inventory"]
    lines = [
        "# 静态魔塔自动筛选报告",
        "",
        f"- 筛选耗时：{summary['elapsed_seconds']}s（并行进程：{summary['workers']}）",
        f"- 发现作品/样板总数：**{inv['total_detected']}**",
        f"- 纳入静态筛选的 RMXP 解包作品：**{summary['screened_rmxp_games']}**",
        "",
        "## 一、 引擎与目录全量盘点",
        "",
        "| 引擎签名 | 数量 | 目录分类 | 数量 |",
        "| :--- | ---: | :--- | ---: |",
    ]
    eng_items = list(inv["engine_counts"].items())
    cat_items = list(inv["category_counts"].items())
    for i in range(max(len(eng_items), len(cat_items))):
        e_k, e_v = eng_items[i] if i < len(eng_items) else ("", "")
        c_k, c_v = cat_items[i] if i < len(cat_items) else ("", "")
        lines.append(f"| `{e_k}` | {e_v} | `{c_k}` | {c_v} |")

    lines.extend([
        "",
        "## 二、 RMXP 样板家族分布",
        "",
        "| 样板家族 | 作品数 | 说明 |",
        "| :--- | ---: | :--- |",
    ])
    fam_desc = {
        "7630_v2": "7630 样板（含开门/路障/机关判断）",
        "7630_v1": "7630 早期样板（基础开门）",
        "7630_dual": "双人/特殊 7630 改版",
        "7630_other": "其他 7630 衍生变体",
        "other_rmxp": "非 7630 魔塔样板",
    }
    for fam, cnt in summary["template_family_counts"].items():
        lines.append(f"| `{fam}` | {cnt} | {fam_desc.get(fam, fam)} |")

    tiers = [
        "S0_pure_static",
        "S1_classic_static",
        "S2_spatial_or_tool_static",
        "S2_gimmick_or_unsupported",
        "D_dynamic_or_custom",
        "X_invalid_or_empty",
    ]
    scales = ["micro", "small", "medium", "large", "empty"]
    matrix = Counter((r["tier"], r["scale"]) for r in catalog)

    lines.extend([
        "",
        "## 三、 静态纯净度 × 规模分布矩阵",
        "",
        "| 层级 \\ 怪数量规模 | micro (5–40) | small (41–120) | medium (121–300) | large (>300) | empty (<5) | 合计 |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    for t in tiers:
        row_vals = [matrix[(t, s)] for s in scales]
        lines.append(
            f"| `{t}` | {row_vals[0]} | {row_vals[1]} | {row_vals[2]} | {row_vals[3]} | {row_vals[4]} | **{sum(row_vals)}** |"
        )

    def _append_shortlist(title, tier_name, limit_per_scale=10):
        lines.extend(["", f"## {title}", ""])
        for sc in ("micro", "small", "medium", "large"):
            sub = [r for r in catalog if r["tier"] == tier_name and r["scale"] == sc]
            sub.sort(key=_shortlist_key, reverse=True)
            lines.append(f"### `{sc}`（共 {len(sub)} 座，列出前 {min(len(sub), limit_per_scale)} 座）")
            if not sub:
                lines.append("")
                lines.append("_无_")
                lines.append("")
                continue
            lines.extend([
                "",
                "| 相对路径 | 可达层 | 怪总数/种 | 门/钥匙/宝石/血瓶 | 特性 | 说明/特性备注 |",
                "| :--- | ---: | ---: | :--- | :--- | :--- |",
            ])
            for r in sub[:limit_per_scale]:
                traits = ",".join(r["enemy_traits_used"]) or "无"
                note = "有结局" if r["has_ending"] else "无显式结局"
                if r["tier_reasons"]:
                    note += "; " + ", ".join(r["tier_reasons"][:3])
                stats_str = f"{r['doors_total']}门/{r['keys_total']}匙/{r['gems_count']}gem/{r['potions_count']}hp"
                lines.append(
                    f"| `{r['rel_path']}` | {r['playable_maps']}/{r['total_maps']} | {r['monsters_total']}/{r['monster_types']} | {stats_str} | {traits} | {note} |"
                )
            lines.append("")

    _append_shortlist("四、 S0 纯净基础静态塔推荐候选", "S0_pure_static", limit_per_scale=12)
    _append_shortlist("五、 S1 经典静态塔（含商店/暗墙/常见扩展）推荐候选", "S1_classic_static", limit_per_scale=10)

    # Feature frequencies for IR design
    trait_freq = Counter()
    tool_freq = Counter()
    reason_freq = Counter()
    for r in catalog:
        for tr in r["enemy_traits_used"]:
            trait_freq[tr] += 1
        for tl in r["special_tools"]:
            tool_freq[tl] += 1
        for rs in r["tier_reasons"]:
            reason_freq[rs.split("=")[0].split(":")[0]] += 1

    lines.extend([
        "## 六、 实装特性与道具高频统计（供统一 IR 设计参考）",
        "",
        "| 高频怪物属性（实装上塔） | 出现塔数 | 高频地图道具 | 出现塔数 |",
        "| :--- | ---: | :--- | ---: |",
    ])
    tr_top = trait_freq.most_common(25)
    tl_top = tool_freq.most_common(25)
    for i in range(max(len(tr_top), len(tl_top))):
        tk, tv = tr_top[i] if i < len(tr_top) else ("", "")
        dk, dv = tl_top[i] if i < len(tl_top) else ("", "")
        lines.append(f"| `{tk}` | {tv} | `{dk}` | {dv} |")

    lines.append("")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, help="Game or collection directory (default: MOTA_LEGACY_CORPUS)")
    parser.add_argument("--exclude-dir", action="append", default=[], metavar="RELATIVE_DIR",
                        help="Skip a directory relative to --root (repeatable)")
    parser.add_argument("--json", type=Path, help="Write the screening catalog to this path")
    parser.add_argument("--report", type=Path, help="Write the Markdown report to this path")
    parser.add_argument("--workers", type=int, help="Number of screening processes")
    args = parser.parse_args()

    root = resolve_corpus_root(args.root)
    if root is None:
        parser.error("Pass --root or set MOTA_LEGACY_CORPUS to the game or collection directory")
    if args.workers is not None and args.workers < 1:
        parser.error("--workers must be positive")
    try:
        summary, catalog = screen_corpus(
            root, json_out=args.json, report_out=args.report, workers=args.workers,
            exclude_dirs=args.exclude_dir,
        )
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    parse_errs = sum(1 for r in catalog if r["parse_error"])
    print(f"Screened {len(catalog)} RMXP games (parse_errors={parse_errs})")
    if args.report is not None:
        print(f"Report written to {args.report}")
    if args.json is not None:
        print(f"Catalog written to {args.json}")


if __name__ == "__main__":
    main()

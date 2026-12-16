"""General Adapter for 7630-family unpacked RMXP Magic Towers into StaticTowerIR."""
from collections import Counter, defaultdict
from pathlib import Path
import re
from types import SimpleNamespace
import zlib

from ..corpus_screen import (
    FLOOR_3D_RE,
    FLOOR_COLON_RE,
    FLOOR_V1_RE,
    MONSTER_NAME_RE,
    OBSTACLE_KEYWORDS,
    STANDARD_KEY_NAMES,
    STANDARD_SWITCHES,
    VICTORY_TEXT_RE,
    _ce11_grant_kind,
    _ce11_mode,
    _detect_custom_combat_formula,
    _detect_nonstandard_gimmick,
    _detect_p1_gimmick,
    _event_messages,
    _item_grants,
    _resolve_case_map,
    _update_ce11_args,
    find_playable_maps,
)
from ..ir import EventIR, IRState, ShopIR, ShopOption, StaticTowerIR, UnsupportedTowerError
from ..lightq_sample import State
from ..rgss import load, script_source, string


COLOR_INDEX = {"黄": 0, "蓝": 1, "红": 2, "绿": 3}
DOOR_COLOR_MAP = {"黄门": 0, "蓝门": 1, "红门": 2, "绿门": 3}
KEY_COLOR_MAP = {"黄钥匙": 0, "蓝钥匙": 1, "红钥匙": 2, "绿钥匙": 3}
GOAL_NAME_KEYWORDS = ("结局", "通关", "公主", "出口")
BOSS_NAME_KEYWORDS = ("魔王", "魔神", "BOSS", "Boss", "boss", "终极")
PASSIVE_ITEM_IDS = frozenset({4, 5, 12})
PASSIVE_ITEM_KEYWORDS = ("手册", "传送", "罗盘", "笔记", "记事", "图鉴", "情报", "放大镜")

_HERO_ACTOR_RE = r"\$game_actors\[\s*(?:1|\$game_variables\[1\]\s*\+\s*1)\s*\]"
ACTOR_STAT_RE = re.compile(
    r"\$game_actors\[(?:[^\[\]]+|\[[^\]]+\])+\]\.(hp|str|dex|int)\s*=\s*(\d+)"
)
ACTOR_GAIN_RE = re.compile(_HERO_ACTOR_RE + r"\.(hp|str|dex|int)\s*\+=\s*(\d+)")
ENEMY_OVERRIDE_RE = re.compile(r"\$data_enemies\[(\d+)\]\.(maxhp|atk|pdef|exp|gold|eva)\s*=\s*(\d+)")
VAR_ASSIGN_RE = re.compile(r"\$game_variables\[(\d+)\]\s*=\s*(-?\d+(?:\.\d+)?)")
SW_ASSIGN_RE = re.compile(r"\$game_switches\[(\d+)\]\s*=\s*(true|false)")
GAIN_ITEM_RE = re.compile(r"\$game_party\.gain_item\(\s*(\d+)\s*,\s*(-?\d+)\s*\)")
GAIN_GOLD_RE = re.compile(r"\$game_party\.gain_gold\(\s*(-?\d+)\s*\)")
GOLD_VAR_COND_RE = re.compile(r"\$game_party\.gold\s*>=\s*\$game_variables\[(\d+)\]")
GOLD_CONST_COND_RE = re.compile(r"\$game_party\.gold\s*>=\s*(\d+)")
RUBY_WHEN_RE = re.compile(r"when\s+(\d+)(?:\s*(\.\.\.|\.\.)\s*(\d+))?")
RUBY_V49_RE = re.compile(r"\$game_variables\[49\]\s*=\s*(\d+)")

EXP_MIN_RE = re.compile(_HERO_ACTOR_RE + r"\.exp\s*>=\s*(\d+)")
EXP_COST_RE = re.compile(_HERO_ACTOR_RE + r"\.exp\s*-=\s*(\d+)")
ACTOR_LEVEL_GAIN_RE = re.compile(_HERO_ACTOR_RE + r"\.level\s*\+=\s*(\d+)")


def _extract_cmds_selected_branch(cmds):
    """Collect commands excluding non-first choice branches (`code == 402, branch > 0`)."""
    out = []
    skip_indent = None
    for cmd in cmds or ():
        if skip_indent is not None:
            if cmd.code in (402, 403, 404) and cmd.indent <= skip_indent:
                if cmd.code == 404:
                    skip_indent = None
                    continue
                if cmd.code == 402 and cmd.parameters and cmd.parameters[0] == 0:
                    skip_indent = None
                    continue
            continue
        if cmd.code == 402 and cmd.parameters and cmd.parameters[0] != 0:
            skip_indent = cmd.indent
            continue
        out.append(cmd)
    return out


def _tile_passable(tileset, raw_map, x, y):
    if tileset is None:
        return True
    passages = tileset.passages
    priorities = tileset.priorities
    n_pass = len(passages.values)
    for z in (2, 1, 0):
        tile = raw_map.data.at(x, y, z)
        if tile <= 0 or tile >= n_pass:
            continue
        if passages.at(tile) & 15:
            return False
        if priorities.at(tile) == 0:
            return True
    return True


def _ce4_key_item_map(ce_list, allow_color3=False):
    """Infer item_id -> key_color (0..3) from CE 4's V[5]==k door branches."""
    if not ce_list or len(ce_list) <= 4 or ce_list[4] is None:
        return {}
    v5_guards = {}
    consumed_by_k = defaultdict(set)
    for c in getattr(ce_list[4], "list", ()) or ():
        if not c.code:
            continue
        ind = c.indent
        if c.code == 411 and ind in v5_guards:
            v5_guards[ind] = None
            continue
        if c.code == 412 and ind in v5_guards:
            del v5_guards[ind]
            continue
        v5_guards = {d: v for d, v in v5_guards.items() if d < ind}
        if c.code == 111 and len(c.parameters) >= 5 and c.parameters[:3] == [1, 5, 0] and c.parameters[4] == 0:
            v5_guards[ind] = int(c.parameters[3])
            continue
        if c.code == 126 and len(c.parameters) >= 4 and c.parameters[1] == 1 and c.parameters[2] == 0 and c.parameters[3] == 1:
            active_ks = [v for v in v5_guards.values() if v is not None]
            if len(active_ks) == 1:
                consumed_by_k[active_ks[0]].add(int(c.parameters[0]))

    key_map = {}
    for k in (1, 2, 3):
        iids = consumed_by_k.get(k, ())
        if len(iids) == 1:
            key_map[next(iter(iids))] = k - 1
    if allow_color3:
        iids4 = consumed_by_k.get(4, ())
        if len(iids4) == 1:
            iid4 = next(iter(iids4))
            if iid4 not in key_map:
                key_map[iid4] = 3
    return key_map


def _item_key_color(iid, item_names, ce4_key_map):
    if iid in ce4_key_map:
        return ce4_key_map[iid]
    return KEY_COLOR_MAP.get(item_names.get(iid, ""))


def _parse_ce9_consumable_effects(ce_list, items, vars_init):
    """Extract stat/HP gains per unit for consumable items dispatched through CE 9."""
    if not ce_list or len(ce_list) <= 9 or ce_list[9] is None:
        return {}
    cmds = [c for c in (getattr(ce_list[9], "list", ()) or ()) if c.code]
    sections = []
    cur_iid = None
    cur_cmds = []
    for c in cmds:
        if c.indent == 0 and c.code == 111 and len(c.parameters) >= 5 and c.parameters[:3] == [1, 20, 0] and c.parameters[4] == 0:
            if cur_iid is not None:
                sections.append((cur_iid, cur_cmds))
            cur_iid = int(c.parameters[3])
            cur_cmds = []
        elif c.indent == 0 and c.code == 412 and cur_iid is not None:
            sections.append((cur_iid, cur_cmds))
            cur_iid = None
            cur_cmds = []
        elif cur_iid is not None:
            cur_cmds.append(c)
    if cur_iid is not None:
        sections.append((cur_iid, cur_cmds))

    hp_re = re.compile(r"addhp\s*=\s*\$game_variables\[(\d+)\]\s*\*\s*\$game_variables\[13\]")
    hp_apply_re = re.compile(r"\.hp\s*\+=\s*addhp\b")
    stat_re = re.compile(r"\.(str|dex|int)\s*\+=\s*\$game_variables\[(\d+)\]\s*\*\s*\$game_variables\[13\]")
    stat_map = {"str": "attack", "dex": "defense", "int": "ward"}
    effects = {}
    for iid, sec_cmds in sections:
        if iid <= 0 or iid >= len(items) or items[iid] is None:
            continue
        if int(getattr(items[iid], "common_event_id", 0) or 0) != 9:
            continue
        if any(c.code in (125, 127, 128, 201, 315, 316) for c in sec_cmds):
            continue
        found = set()
        for block in _join_scripts(sec_cmds):
            if hp_apply_re.search(block):
                for m in hp_re.finditer(block):
                    gain = int(vars_init.get(int(m.group(1)), 0))
                    if gain > 0:
                        found.add(("hp", gain))
            for m in stat_re.finditer(block):
                gain = int(vars_init.get(int(m.group(2)), 0))
                if gain > 0:
                    found.add((stat_map[m.group(1)], gain))
        if len(found) == 1:
            effects[iid] = next(iter(found))
    return effects


def _extract_unconditional_enemy_overrides(cmds):
    """Extract deterministic top-level `$data_enemies[id].attr = const` overrides outside branches."""
    overrides = {}
    ruby_block_depth = 0
    for cmd in cmds or ():
        if getattr(cmd, "indent", 0) > 0:
            continue
        if getattr(cmd, "code", 0) not in (355, 655) or not getattr(cmd, "parameters", ()):
            continue
        line = string(cmd.parameters[0]).split("#", 1)[0].strip()
        if not line:
            continue
        if re.match(r"^(if|unless|case|for|while|until|begin)\b", line):
            ruby_block_depth += 1
            continue
        if re.match(r"^end\b", line):
            ruby_block_depth = max(0, ruby_block_depth - 1)
            continue
        if ruby_block_depth > 0 or " if " in line or " unless " in line:
            continue
        for m in ENEMY_OVERRIDE_RE.finditer(line):
            overrides.setdefault(int(m.group(1)), {})[m.group(2)] = int(m.group(3))
    return overrides


def _parse_init(fmap, sys_obj, minfos, ce_list, actors, items, playable_set, ce4_key_map=None):
    start_mid = getattr(sys_obj, "start_map_id", 0) or 0
    vars_init = {54: 1, 55: 1, 57: 1, 58: 0.9, 70: 0.1, 104: 3}
    actor_stats = {}
    if len(actors) > 1 and actors[1] is not None and hasattr(actors[1], "parameters"):
        p = actors[1].parameters
        actor_stats = {
            "hp": int(p.at(0, 1)),
            "str": int(p.at(2, 1)),
            "dex": int(p.at(3, 1)),
            "int": int(p.at(5, 1)),
        }
    enemy_overrides = {}
    sw_state = {}
    start_keys = [0, 0, 0, 0]
    start_gold = 0
    start_transfer = None
    ce11_mode = _ce11_mode(ce_list)
    ce11_args = {}
    ignored_equip_items = 0

    item_names = {}
    item_prices = {}
    for idx, it in enumerate(items or ()):
        if it is not None and hasattr(it, "name"):
            item_names[idx] = string(it.name).strip()
            item_prices[idx] = int(getattr(it, "price", 0) or 0)

    def _add_key_item(iid, qty):
        c_i = _item_key_color(iid, item_names, ce4_key_map or {})
        if c_i is not None:
            start_keys[c_i] += qty
        elif iid in (1, 2, 3, 4) and not item_names.get(iid, ""):
            start_keys[iid - 1] += qty

    NON_INIT_CES = frozenset({1, 2, 3, 4, 7, 10, 11, 12, 13, 14, 17})
    active_ces = set()
    executed_ces = set()

    def _scan_cmds(cmds, depth=0):
        nonlocal start_transfer, start_gold, ignored_equip_items
        for cmd in _extract_cmds_selected_branch(cmds):
            if cmd.code == 121 and len(cmd.parameters) >= 3:
                val = cmd.parameters[2] == 0
                for sw in range(cmd.parameters[0], cmd.parameters[1] + 1):
                    sw_state[sw] = val
            elif cmd.code == 122 and len(cmd.parameters) >= 5:
                _update_ce11_args(ce11_args, cmd.parameters)
                v0, v1, op, src, val = cmd.parameters[:5]
                if v0 == v1 and op == 0 and src == 0:
                    vars_init[v0] = val
            elif cmd.code == 125 and len(cmd.parameters) >= 3:
                op, src, amt = cmd.parameters[:3]
                if src == 0:
                    start_gold += amt if op == 0 else -amt
            elif cmd.code == 126 and len(cmd.parameters) >= 4:
                iid, op, src, amt = cmd.parameters[:4]
                if op == 0 and src == 0:
                    _add_key_item(iid, amt)
            elif cmd.code == 201 and cmd.parameters and cmd.parameters[0] == 0:
                _, dst_mid, dst_x, dst_y = cmd.parameters[:4]
                if dst_mid in playable_set:
                    start_transfer = (dst_mid, dst_x, dst_y)
            elif cmd.code == 117 and cmd.parameters:
                cid = cmd.parameters[0]
                if cid == 11:
                    iid = ce11_args.get(20)
                    if iid and iid > 0:
                        kind = _ce11_grant_kind(ce11_mode, ce11_args.get(78))
                        if kind == "item":
                            _add_key_item(iid, 1)
                        elif kind in ("weapon", "armor"):
                            ignored_equip_items += 1
                elif (
                    cid not in NON_INIT_CES
                    and cid not in active_ces
                    and cid not in executed_ces
                    and depth < 4
                    and 0 < cid < len(ce_list)
                    and ce_list[cid] is not None
                ):
                    active_ces.add(cid)
                    executed_ces.add(cid)
                    _scan_cmds(getattr(ce_list[cid], "list", ()) or (), depth=depth + 1)
                    active_ces.discard(cid)
            elif cmd.code in (355, 655) and cmd.parameters:
                line = string(cmd.parameters[0]).split("#", 1)[0].strip()
                if not line:
                    continue
                for m in ACTOR_STAT_RE.finditer(line):
                    actor_stats[m.group(1)] = int(m.group(2))
                for m in ENEMY_OVERRIDE_RE.finditer(line):
                    eid = int(m.group(1))
                    enemy_overrides.setdefault(eid, {})[m.group(2)] = int(m.group(3))
                for m in VAR_ASSIGN_RE.finditer(line):
                    vid = int(m.group(1))
                    raw_num = m.group(2)
                    vars_init[vid] = float(raw_num) if "." in raw_num else int(raw_num)
                    if vid in (20, 78):
                        ce11_args[vid] = int(raw_num) if "." not in raw_num else None
                for m in SW_ASSIGN_RE.finditer(line):
                    sw_state[int(m.group(1))] = m.group(2) == "true"
                for m in GAIN_ITEM_RE.finditer(line):
                    _add_key_item(int(m.group(1)), int(m.group(2)))
                for m in GAIN_GOLD_RE.finditer(line):
                    start_gold += int(m.group(1))

    smap = None
    start_ce_calls = set()
    if start_mid in minfos:
        mp = fmap.get(f"map{start_mid:03d}.rxdata")
        if mp is not None:
            try:
                smap = load(mp)
            except Exception:
                smap = None
            if smap is not None and hasattr(smap, "events"):
                for _, ev in sorted(smap.events.items()):
                    for pg in getattr(ev, "pages", ()) or ():
                        for cmd in _extract_cmds_selected_branch(getattr(pg, "list", ()) or ()):
                            if cmd.code == 117 and cmd.parameters:
                                start_ce_calls.add(cmd.parameters[0])

    # Scan unconditional top-level $data_enemies overrides in CE#17 (7630 per-floor parallel script)
    # before StartMap/init CEs so explicit StartMap overrides still take precedence.
    if 17 < len(ce_list) and ce_list[17] is not None:
        for eid, attrs in _extract_unconditional_enemy_overrides(getattr(ce_list[17], "list", ()) or ()).items():
            enemy_overrides.setdefault(eid, {}).update(attrs)

    # Run uncalled 7630 init template CEs first so StartMap overrides always win
    for extra_cid in (6, 21):
        if (
            extra_cid not in start_ce_calls
            and extra_cid not in executed_ces
            and extra_cid < len(ce_list)
            and ce_list[extra_cid] is not None
        ):
            name_ce = string(getattr(ce_list[extra_cid], "name", "")).strip()
            if "初始化" in name_ce:
                active_ces.add(extra_cid)
                executed_ces.add(extra_cid)
                _scan_cmds(getattr(ce_list[extra_cid], "list", ()) or (), depth=1)
                active_ces.discard(extra_cid)

    if smap is not None and hasattr(smap, "events"):
        for _, ev in sorted(smap.events.items()):
            for pg in getattr(ev, "pages", ()) or ():
                _scan_cmds(getattr(pg, "list", ()) or (), depth=0)

    if start_transfer is None:
        if start_mid in playable_set:
            start_transfer = (
                start_mid,
                getattr(sys_obj, "start_x", 12),
                getattr(sys_obj, "start_y", 12),
            )
        else:
            first_mid = sorted(playable_set)[0]
            start_transfer = (first_mid, 12, 12)

    return {
        "actor_stats": actor_stats,
        "vars": vars_init,
        "enemy_overrides": enemy_overrides,
        "sw_state": sw_state,
        "start_keys": tuple(start_keys),
        "start_gold": max(start_gold, 0),
        "start_at": start_transfer,
        "item_names": item_names,
        "item_prices": item_prices,
        "ce11_mode": ce11_mode,
        "ignored_equip_items": ignored_equip_items,
    }


def _parse_ce_tables(ce_list, vars_init):
    """Parse CE2 (V[9]->hp gain) and CE3 (V[11]->(stat_code, gain)) tables dynamically."""
    hp_table = {}
    if len(ce_list) > 2 and ce_list[2] is not None:
        active_v9 = []
        for cmd in getattr(ce_list[2], "list", ()) or ():
            while active_v9 and cmd.indent <= active_v9[-1][0]:
                active_v9.pop()
            if cmd.code == 111 and len(cmd.parameters) >= 5:
                if cmd.parameters[0] == 1 and cmd.parameters[1] == 9 and cmd.parameters[2] == 0 and cmd.parameters[4] == 0:
                    active_v9.append((cmd.indent, cmd.parameters[3]))
            elif cmd.code == 122 and len(cmd.parameters) >= 5 and active_v9:
                v0, v1, op, src, val = cmd.parameters[:5]
                if v0 == 10 and v1 == 10 and op == 0:
                    amount = val if src == 0 else vars_init.get(val)
                    if isinstance(amount, (int, float)):
                        hp_table[active_v9[-1][1]] = int(amount)

    stat_table = {}
    if len(ce_list) > 3 and ce_list[3] is not None:
        active_v11 = []
        for cmd in getattr(ce_list[3], "list", ()) or ():
            while active_v11 and cmd.indent <= active_v11[-1][0]:
                active_v11.pop()
            if cmd.code == 111 and len(cmd.parameters) >= 5:
                if cmd.parameters[0] == 1 and cmd.parameters[1] == 11 and cmd.parameters[2] == 0 and cmd.parameters[4] == 0:
                    active_v11.append((cmd.indent, cmd.parameters[3]))
            elif cmd.code == 122 and len(cmd.parameters) >= 5 and active_v11:
                v0, v1, op, src, val = cmd.parameters[:5]
                if v0 == 13 and v1 == 13 and op == 0:
                    k = active_v11[-1][1]
                    stat_code = 2 if k <= 50 else (3 if k <= 100 else (5 if k <= 200 else 0))
                    if stat_code:
                        amount = val if src == 0 else vars_init.get(val)
                        if isinstance(amount, (int, float)):
                            stat_table[k] = (stat_code, int(amount))

    # Fallbacks if standard defaults were trimmed
    default_hp = {
        1: vars_init.get(61, 50),
        2: vars_init.get(62, 200),
        3: vars_init.get(63, 500),
        4: vars_init.get(64, 1000),
    }
    for k, v in default_hp.items():
        hp_table.setdefault(k, int(v))

    default_stat = {
        1: (2, int(vars_init.get(65, 1))),
        51: (3, int(vars_init.get(66, 1))),
        151: (5, int(vars_init.get(67, 1))),
    }
    for k, pair in default_stat.items():
        stat_table.setdefault(k, pair)

    return hp_table, stat_table


def _extract_floor_number(mname):
    colon_m = FLOOR_COLON_RE.match(mname)
    if colon_m is not None:
        return abs(int(colon_m.group(2)))
    v1_m = FLOOR_V1_RE.match(mname)
    if v1_m is not None:
        sign_ch, dd = v1_m.group(2), v1_m.group(3)
        if sign_ch == "-":
            return abs(int(dd))
        num = int(sign_ch + dd)
        return num - 100 if num > 100 else num
    m3 = FLOOR_3D_RE.match(mname)
    if m3 is not None:
        return int(m3.group(2))
    return 1


def _join_scripts(cmds):
    """Merge RMXP 355+655 script commands into complete Ruby text blocks."""
    out = []
    i = 0
    while i < len(cmds):
        c = cmds[i]
        if c.code == 355 and c.parameters:
            lines = [string(c.parameters[0])]
            j = i + 1
            while j < len(cmds) and cmds[j].code == 655 and cmds[j].parameters:
                nxt_line = string(cmds[j].parameters[0])
                if lines[-1].endswith("\\"):
                    lines[-1] = lines[-1][:-1] + nxt_line
                else:
                    lines.append(nxt_line)
                j += 1
            out.append("\n".join(lines))
            i = j
        else:
            i += 1
    return out


def _parse_ce14_shop_spec(ce_list, vars_init):
    """Parse 7630 CE 14 global quadratic gold shop formula and floor tiers."""
    if len(ce_list) <= 14 or ce_list[14] is None:
        return None
    raw_cmds = [c for c in (getattr(ce_list[14], "list", ()) or ()) if c.code]
    if not raw_cmds:
        return None

    pre_choice = []
    for c in raw_cmds:
        if c.code == 102:
            break
        pre_choice.append(c)

    tiers = []
    for block in _join_scripts(pre_choice):
        cur_range = None
        for line in block.splitlines():
            clean = line.split("#", 1)[0].strip()
            if not clean:
                continue
            wm = RUBY_WHEN_RE.search(clean)
            if wm is not None:
                lo = int(wm.group(1))
                if wm.group(2) == "..":
                    hi = int(wm.group(3))
                elif wm.group(2) == "...":
                    hi = max(lo, int(wm.group(3)) - 1)
                else:
                    hi = lo
                cur_range = (lo, hi)
                continue
            vm = RUBY_V49_RE.search(clean)
            if vm is not None and cur_range is not None:
                tiers.append((cur_range[0], cur_range[1], int(vm.group(1))))
            elif "end" == clean or "else" == clean:
                cur_range = None

    v49_const = None
    def_from_49 = [1, 0]
    def_const = None
    hp_from_49 = [1, 0]
    hp_const = None
    saw_v50 = False
    saw_v48 = False
    saw_v13 = False
    uses_v28 = False
    step_mul = 0
    step_add = 0

    for c in pre_choice:
        if c.code != 122 or len(c.parameters) < 5:
            continue
        v0, v1, op, src, val = c.parameters[:5]
        if v0 != v1:
            continue
        if v0 == 49 and op == 0 and src == 0:
            v49_const = int(val)
        elif v0 == 50:
            saw_v50 = True
            if op == 0 and src == 1 and val == 49:
                def_from_49, def_const = [1, 0], None
            elif op == 0 and src == 0:
                def_const = int(val)
            elif op == 3 and src == 0:
                if def_const is not None:
                    def_const *= int(val)
                else:
                    def_from_49[0] *= int(val)
                    def_from_49[1] *= int(val)
            elif op == 1 and src == 0:
                if def_const is not None:
                    def_const += int(val)
                else:
                    def_from_49[1] += int(val)
        elif v0 == 48:
            saw_v48 = True
            if op == 0 and src == 1 and val == 49:
                hp_from_49, hp_const = [1, 0], None
            elif op == 0 and src == 0:
                hp_const = int(val)
            elif op == 3 and src == 0:
                if hp_const is not None:
                    hp_const *= int(val)
                else:
                    hp_from_49[0] *= int(val)
                    hp_from_49[1] *= int(val)
            elif op == 1 and src == 0:
                if hp_const is not None:
                    hp_const += int(val)
                else:
                    hp_from_49[1] += int(val)
        elif v0 == 13:
            saw_v13 = True
            if op == 0 and src == 1 and val == 29:
                step_mul = 1
                step_add = 0
            elif op == 0 and src == 0:
                step_mul = 0
                step_add = int(val)
            elif op == 3 and src == 0:
                step_mul *= int(val)
            elif op == 1 and src == 1 and val == 28:
                uses_v28 = True
            elif op == 1 and src == 0:
                step_add += int(val)

    if not saw_v50:
        def_from_49 = [2, 0]
    if not saw_v48:
        hp_from_49 = [125, 150]
    if not saw_v13:
        uses_v28 = True
        step_mul = 20

    post_choice = raw_cmds[len(pre_choice):]
    sets_v28_from_v13 = any(
        c.code == 122 and len(c.parameters) >= 5 and c.parameters[:5] == [28, 28, 0, 1, 13]
        for c in post_choice
    )
    v28_inc = sum(
        int(c.parameters[4])
        for c in post_choice
        if c.code == 122 and len(c.parameters) >= 5 and c.parameters[:4] == [28, 28, 1, 0]
    )

    return {
        "tiers": tuple(sorted(tiers)),
        "v49_default": v49_const if v49_const is not None else int(vars_init.get(49, 2)),
        "def_from_49": tuple(def_from_49),
        "def_const": def_const,
        "hp_from_49": tuple(hp_from_49),
        "hp_const": hp_const,
        "uses_v28": uses_v28,
        "step": max(step_mul, 0),
        "step_add": step_add,
        "sets_v28_from_v13": sets_v28_from_v13,
        "v28_inc": max(v28_inc, 0),
    }


def _build_ce14_shop(ce14_spec, floor_num, vars_init, get_counter, eid, pos, ename):
    tiers = ce14_spec["tiers"]
    v49 = ce14_spec["v49_default"]
    if tiers:
        matched = [val for lo, hi, val in tiers if lo <= floor_num <= hi]
        if matched:
            v49 = matched[0]
        else:
            _, _, v49 = min(tiers, key=lambda item: min(abs(floor_num - item[0]), abs(floor_num - item[1])))

    d_atk = max(int(v49), 0)
    if ce14_spec["def_const"] is not None:
        d_def = ce14_spec["def_const"]
    else:
        dm, da = ce14_spec["def_from_49"]
        d_def = max(v49 * dm + da, 0)
    if ce14_spec["hp_const"] is not None:
        d_hp = ce14_spec["hp_const"]
    else:
        hm, ha = ce14_spec["hp_from_49"]
        d_hp = max(v49 * hm + ha, 0)

    options = []
    if d_atk > 0:
        options.append(ShopOption(f"加{d_atk}攻击", None, attack=d_atk))
    if d_def > 0:
        options.append(ShopOption(f"加{d_def}防御", None, defense=d_def))
    if d_hp > 0:
        options.append(ShopOption(f"加{d_hp}生命", None, hp=d_hp))
    if not options:
        return None

    init_k = max(int(vars_init.get(29, 0)), 0)
    if ce14_spec["uses_v28"]:
        p0 = max(int(vars_init.get(28, 20)), 1)
        if ce14_spec["step"] == 0 and not ce14_spec.get("sets_v28_from_v13") and ce14_spec.get("v28_inc", 0) > 0:
            pricing = ("linear", p0, ce14_spec["v28_inc"])
            init_k = 0
        else:
            pricing = ("quadratic", p0, ce14_spec["step"])
    else:
        base = max(ce14_spec["step_add"] + init_k * ce14_spec["step"], 1)
        pricing = ("linear", base, ce14_spec["step"])
    cid = get_counter("ce14", init_k)
    return ShopIR(
        id=eid,
        at=pos,
        name=ename or "商店",
        currency="gold",
        pricing=pricing,
        counter_id=cid,
        options=tuple(options),
    )


def _strip_inner_else(cmds):
    out = []
    else_indents = []
    for c in cmds:
        while else_indents and c.indent < else_indents[-1]:
            else_indents.pop()
        if else_indents and c.indent == else_indents[-1] and c.code == 412:
            else_indents.pop()
            continue
        if else_indents:
            continue
        if c.code == 411:
            else_indents.append(c.indent)
            continue
        out.append(c)
    return out


def _has_page_gate(page):
    condition = page.condition
    return condition.switch1_valid or condition.switch2_valid or condition.variable_valid


def _has_graphic(page):
    graphic = getattr(page, "graphic", None)
    return bool(graphic and (graphic.tile_id or string(graphic.character_name)))


def _blank_final_page(pages):
    return len(pages) > 1 and not _has_graphic(pages[-1]) and not any(c.code for c in pages[-1].list)


def _active_initial_page(pages):
    """Return the unconditionally active RMXP initial page before a blank final page, else None."""
    if not _blank_final_page(pages) or _has_page_gate(pages[-1]) or not pages[-1].condition.self_switch_valid:
        return None
    for page in reversed(pages[:-1]):
        if _has_page_gate(page):
            return None
        if not page.condition.self_switch_valid:
            return page
    return None


def _clears_final_page(cmd, pages):
    if not _blank_final_page(pages):
        return False
    condition = pages[-1].condition
    if not condition.self_switch_valid:
        return False
    switch = string(condition.self_switch_ch)
    if cmd.code == 117:
        return cmd.parameters == [13] and switch == "A"
    return cmd.code == 123 and len(cmd.parameters) == 2 and cmd.parameters[1] == 0 and string(cmd.parameters[0]) == switch


def _standard_switch_command(cmd):
    return len(cmd.parameters) >= 3 and all(
        switch in STANDARD_SWITCHES for switch in range(cmd.parameters[0], cmd.parameters[1] + 1)
    )


def _is_template_arg_var(cmd):
    return (
        cmd.code == 122
        and len(cmd.parameters) >= 5
        and cmd.parameters[0] == cmd.parameters[1]
        and cmd.parameters[0] in (9, 10, 11, 20, 78)
        and cmd.parameters[2] == 0
        and cmd.parameters[3] == 0
    )


def _presentation_command(cmd):
    if cmd.code in (101, 104, 106, 108, 207, 210, 221, 222, 223, 224, 225, 250, 251, 401, 408, 509):
        return True
    if cmd.code == 121:
        return _standard_switch_command(cmd)
    if cmd.code == 209 and cmd.parameters[0] == 0:
        # A local event's animation, graphic and facing may change while it clears.
        return all(c.code in {0, 15, *range(17, 27), *range(29, 44)} for c in cmd.parameters[1].list)
    return False


def _interaction_paths(cmds, *, allow_loop=False):
    """Yield (conditions, choice label, commands) for structured 111/102 blocks."""
    if not cmds:
        yield (), None, ()
        return
    first, *rest = cmds
    if first.code in (115, 353, 354) or (allow_loop and first.code == 113):
        yield (), None, (first,)
        return
    if allow_loop and first.code in (112, 413):
        yield from _interaction_paths(rest, allow_loop=allow_loop)
        return
    if first.code not in (111, 102):
        for guards, label, body in _interaction_paths(rest, allow_loop=allow_loop):
            yield guards, label, (first, *body)
        return

    markers = (411, 412) if first.code == 111 else (402, 403, 404)
    end_code = markers[-1]
    bounds = []
    for i, cmd in enumerate(rest):
        if cmd.indent == first.indent and cmd.code in markers:
            bounds.append(i)
            if cmd.code == end_code:
                break
    if not bounds or rest[bounds[-1]].code != end_code:
        return
    end = bounds[-1]
    if first.code == 111:
        split = bounds[0]
        alternatives = [
            ((first, True), None, rest[:split]),
            ((first, False), None, rest[split + 1:end]),
        ]
    else:
        alternatives = [
            (None, string(rest[start].parameters[1]) if rest[start].code == 402 else None, rest[start + 1:stop])
            for start, stop in zip(bounds, bounds[1:])
        ]

    for guard, label, branch in alternatives:
        for inner_guards, inner_label, body in _interaction_paths(branch, allow_loop=allow_loop):
            conditions = (guard, *inner_guards) if guard else inner_guards
            choice = inner_label if inner_label is not None else label
            if body and (body[-1].code in (115, 353, 354) or (allow_loop and body[-1].code == 113)):
                yield conditions, choice, body
                continue
            for later_guards, later_label, later_body in _interaction_paths(rest[end + 1:], allow_loop=allow_loop):
                yield conditions + later_guards, later_label if later_label is not None else choice, body + later_body


def _payment_guard(guards, currency, exp_vars=(), *, exp_var_pos=None, cmd_pos=None):
    cost = None
    for command, taken in guards:
        params = command.parameters
        if params == [0, 9, 0] and not taken:  # Outside a common event (Switch 9).
            continue
        if not taken or cost is not None:
            return None
        if currency == "gold" and len(params) == 3 and params[0] == 7 and params[2] == 0:
            cost = params[1]
        elif currency == "xp" and len(params) == 2 and params[0] == 12:
            match = EXP_MIN_RE.fullmatch(string(params[1]).strip())
            if match:
                cost = int(match[1])
        elif (
            currency == "xp"
            and (exp_vars or exp_var_pos)
            and len(params) >= 5
            and params[0] == 1
            and params[2] == 0
            and params[4] == 1
            and (
                (
                    exp_var_pos is not None
                    and cmd_pos is not None
                    and params[1] in exp_var_pos
                    and exp_var_pos[params[1]] < cmd_pos.get(id(command), -1)
                )
                or (exp_var_pos is None and params[1] in exp_vars)
            )
        ):
            cost = params[3]
        if type(cost) is not int or cost < 1:
            return None
    return cost


def _flat_actor_levels(scripts, actors, party_members):
    """Recognize the 7630 actor implementation that uses a level counter only."""
    if party_members != [1] or len(actors) < 2 or actors[1] is None:
        return False
    actor_rows = [row for row in scripts if row[2] and re.search(r"\bGame_Actor\b", string(row[1]))]
    if len(actor_rows) != 1:
        return False
    source = "\n".join(line.split("#", 1)[0] for line in script_source(actor_rows[0]).splitlines())
    if re.search(r"\.parameters\[[^\]\n]*\b(?:@level|level)\b", source):
        return False
    level = re.search(r"^\s*def level=\(level\)\s*(.*?)^\s*end\b", source, re.M | re.S)
    exp = re.search(r"^\s*def exp=\(exp\)\s*(.*?)^\s*end\b", source, re.M | re.S)
    return bool(
        level and level[1].split() == [
            "level", "=", "[[level,", "$data_actors[@actor_id].final_level].min,", "1].max",
            "@level", "+=", "level", "-", "self.level",
        ] and exp and re.fullmatch(r"@exp\s*=\s*\[\[exp,\s*\d+\]\.min,\s*0\]\.max", exp[1].strip())
    )


def _parse_level_point_options(scripts, sw_state):
    """Read the 7630 Scene_Lvup's fixed, one-point allocations."""
    rows = [row for row in scripts if row[2] and "level point" in string(row[1]).lower()]
    if len(rows) != 1:
        return ()
    lines = [line.split("#", 1)[0].strip() for line in script_source(rows[0]).splitlines()]
    source = "\n".join(line for line in lines if line)
    _, marker, scene = source.partition("\nclass Scene_Lvup\n")
    balance = "$game_variables[@actor.id + LEVEL_UP_VARIABLE]"
    if not (marker and re.search(r"^LEVEL_UP_VARIABLE\s*=\s*80$", source, re.M)
            and f"\n$point = {balance}\n" in scene and f"\n{balance} = $point\n" in scene
            and "\nif $point == 0\n" in scene):
        return ()

    main = scene.split("\ndef main\n", 1)[-1].split("\ndef ", 1)[0]
    allocations = scene.split("\ncase @command_window.index\n", 2)
    if len(allocations) != 3:
        return ()
    branches = dict(re.findall(r"^when (\d+)\n(.*?)(?=^when \d+\n|\Z)", allocations[1], re.M | re.S))
    options = []
    targets = dict(hp="hp", str="attack", dex="defense", int="ward")
    for index, label in (("0", "加血"), ("1", "加攻"), ("2", "加防"), ("3", "加魔防")):
        if index == "3" and not sw_state.get(19, False):
            continue
        branch = branches.get(index, "")
        if (branch.splitlines().count("$point -= 1") != 1
                or (index == "3" and "if !$game_switches[19]\n" not in branch)):
            return ()
        gains = {}
        for stat, var in re.findall(r"^\$temp_(\w+)\s*\+=\s*@(\w+)$", branch, re.M):
            values = re.findall(rf"^@{var}\s*=\s*(\d+)$", main, re.M)
            actor_stat = "maxsp" if stat == "sp" else stat
            if len(values) != 1 or not re.search(rf"^@actor\.{actor_stat}\s*\+=\s*\$temp_{stat}$", scene, re.M):
                return ()
            if int(values[0]):
                if stat not in targets:
                    return ()
                gains[targets[stat]] = int(values[0])
        if not gains:
            return ()
        options.append(ShopOption(label, 1, **gains))
    return tuple(options)


def _has_level_point_events(ce_list):
    if len(ce_list) <= 13 or any(ce_list[i] is None for i in (3, 6, 13)):
        return False
    gems, menu, clear = (ce_list[i] for i in (3, 6, 13))
    ruby = re.sub(r"\s+", "", "\n".join(_join_scripts(gems.list)))
    return (
        "$game_variables[$game_variables[1]+81]+=$game_variables[80]*$game_variables[13]" in ruby
        and any(c.code == 122 and c.parameters == [13, 13, 0, 1, 68] for c in gems.list)
        and any(c.code == 117 and c.indent == 0 and c.parameters == [13] for c in gems.list)
        and any(c.code == 123 and string(c.parameters[0]) == "A" and c.parameters[1] == 0
                for c in clear.list)
        and menu.trigger == 2
        and any(c.code == 111 and c.parameters == [12, b"Kboard.press?($R_Key_A)"] for c in menu.list)
        and any(c.code == 355 and string(c.parameters[0]).strip() == "$scene = Scene_Lvup.new"
                for c in menu.list)
    )


def _level_point_gain(vars_init, sw_state, flat_levels, options):
    if options and flat_levels and sw_state.get(42, False) and not sw_state.get(29, False):
        return max(0, int(vars_init.get(68, 0) * vars_init.get(80, 0)))
    return 0


def _initial_level_points(vars_init, sw_state, flat_levels, options):
    if options and flat_levels and sw_state.get(42, False) and not sw_state.get(29, False):
        return max(0, int(vars_init.get(81, 0)))
    return 0


def _level_pickup(pages, selectors, gain, audit):
    if (gain and selectors == [201] and len(pages) == 2
            and pages[0].trigger in (1, 2)
            and not any(_has_page_gate(page) for page in pages)
            and not pages[0].condition.self_switch_valid
            and [(c.code, c.parameters) for c in pages[0].list
                 if c.code not in (0, 108, 408)] == [(122, [11, 11, 0, 0, 201]), (117, [3])]
            and _blank_final_page(pages)
            and pages[1].condition.self_switch_valid
            and string(pages[1].condition.self_switch_ch) == "A"):
        return gain
    audit["ignored_level_items"] += sum(k >= 201 for k in selectors)
    return 0


def _is_actor_exp_var_copy(c, actor_selectors):
    p = c.parameters
    return (
        c.code == 122
        and len(p) >= 6
        and p[0] == p[1]
        and p[2:4] == [0, 4]
        and p[4] in actor_selectors
        and p[5] == 1
    )


def _parse_exp_shop(pages, flat_levels, actor_selectors, eid, pos, ename):
    if any(_has_page_gate(page) for page in pages) or pages[0].condition.self_switch_valid:
        return None
    if len(pages) > 1 and (
        len(pages) != 2 or not _blank_final_page(pages) or not pages[-1].condition.self_switch_valid
    ):
        return None
    cmds = [c for c in pages[0].list if c.code]
    cmd_pos = {id(c): idx for idx, c in enumerate(cmds)}
    options = []
    for guards, label, branch in _interaction_paths(cmds, allow_loop=True):
        exp_var_pos = {}
        for c in branch:
            if _is_actor_exp_var_copy(c, actor_selectors):
                exp_var_pos.setdefault(c.parameters[0], cmd_pos[id(c)])
        changes = [
            c for c in branch
            if not _presentation_command(c)
            and c.code not in (112, 113, 115, 353, 354, 413)
            and not _is_actor_exp_var_copy(c, actor_selectors)
        ]
        if not changes:
            continue
        cost = _payment_guard(guards, "xp", exp_var_pos=exp_var_pos, cmd_pos=cmd_pos)
        if cost is None or any(c.code in (115, 353, 354) for c in branch):
            return None
        charges = []
        gains = {0: 0, 2: 0, 3: 0, 5: 0}
        for c in changes:
            p = c.parameters
            if c.code == 315 and len(p) >= 4 and p[0] in actor_selectors and p[1:3] == [1, 0]:
                charges.append(p[3])
            elif c.code == 311 and len(p) >= 4 and p[0] in actor_selectors and p[1:3] == [0, 0] and p[3] > 0:
                gains[0] += p[3]
            elif c.code == 317 and len(p) >= 5 and p[0] in actor_selectors and p[1] in (2, 3, 5) and p[2:4] == [0, 0] and p[4] > 0:
                gains[p[1]] += p[4]
            elif c.code == 316 and flat_levels and len(p) >= 4 and p[0] in actor_selectors and p[1:3] == [0, 0] and p[3] > 0:
                continue
            elif c.code in (355, 655) and p:
                line = string(p[0]).strip()
                if not line or line.startswith("#"):
                    continue
                if match := EXP_COST_RE.fullmatch(line):
                    charges.append(int(match[1]))
                elif match := ACTOR_GAIN_RE.fullmatch(line):
                    stat_map = {"hp": 0, "str": 2, "dex": 3, "int": 5}
                    amt = int(match[2])
                    if amt <= 0:
                        return None
                    gains[stat_map[match[1]]] += amt
                elif flat_levels and (match := ACTOR_LEVEL_GAIN_RE.fullmatch(line)) and int(match[1]) > 0:
                    continue
                else:
                    return None
            else:
                return None
        if charges != [cost] or not any(gains.values()):
            return None
        options.append(ShopOption(label or ename, cost, hp=gains[0], attack=gains[2], defense=gains[3], ward=gains[5]))
    if options:
        return ShopIR(eid, pos, ename or "经验商店", "xp", ("fixed",), -1, tuple(options))
    return None


def _parse_paid_toll(pages):
    if len(pages) != 2 or any(_has_page_gate(page) for page in pages) or pages[0].condition.self_switch_valid:
        return None
    if pages[0].through or not _has_graphic(pages[0]):
        return None
    cost = None
    cmds = [c for c in pages[0].list if c.code]
    for guards, _, branch in _interaction_paths(cmds):
        effects = [c for c in branch if not _presentation_command(c) and c.code not in (115, 353, 354)]
        if not effects:
            continue
        if len(effects) != 2 or any(c.code in (115, 353, 354) for c in branch):
            return None
        charge, clear = effects
        branch_cost = _payment_guard(guards, "gold")
        if (
            branch_cost is None
            or charge.code != 125
            or charge.parameters != [1, 0, branch_cost]
            or not _clears_final_page(clear, pages)
            or cost not in (None, branch_cost)
        ):
            return None
        cost = branch_cost
    return cost


def _is_cosmetic_dark_wall(pages):
    active = _active_initial_page(pages)
    if active is None:
        return False
    cmds = [c for c in active.list if c.code]
    if any(
        not (_presentation_command(c) or _clears_final_page(c, pages)
             or (c.code == 111 and c.parameters == [0, 9, 0]) or c.code in (115, 411, 412))
        for c in cmds
    ):
        return False
    active_paths = [
        branch
        for guards, _, branch in _interaction_paths(cmds)
        if not any(taken for _, taken in guards)
    ]
    return bool(active_paths) and all(any(_clears_final_page(c, pages) for c in branch) for branch in active_paths)


CE4_VAR5_NAME_RE = re.compile(r"\$game_variables\[5\]\s*=\s*(-?\d+)\s+if\s+@a\s*==\s*[\"']([^\"']+)[\"']")
CE4_VAR5_DEFAULT_RE = re.compile(r"\$game_variables\[5\]\s*=\s*0(?:\s|$|#)")
CE4_NAME_COND_RE = re.compile(r"@a\s*==\s*[\"']([^\"']+)[\"']")


def _ce4_free_zero_info(ce_list):
    """Detect whether CE 4 defines an uncosted V[5]==0 clear branch and track name overrides."""
    if len(ce_list) <= 4 or not ce_list[4]:
        return False, False, frozenset()
    cmds = [c for c in (getattr(ce_list[4], "list", ()) or ()) if c.code]
    resets_v5_zero = False
    nonzero_names = set()
    for block in _join_scripts(cmds):
        for line in block.splitlines():
            if CE4_VAR5_DEFAULT_RE.search(line):
                resets_v5_zero = True
            for m in CE4_VAR5_NAME_RE.finditer(line):
                if int(m.group(1)) != 0:
                    nonzero_names.add(m.group(2))
    for c in cmds:
        if c.code == 111 and len(c.parameters) >= 2 and c.parameters[0] == 12:
            cond_s = string(c.parameters[1])
            for nm in CE4_NAME_COND_RE.findall(cond_s):
                nonzero_names.add(nm)
        elif c.code == 122 and len(c.parameters) >= 5 and c.parameters[:5] == [5, 5, 0, 0, 0]:
            resets_v5_zero = True
    for idx, c in enumerate(cmds):
        if c.code == 111 and len(c.parameters) >= 5 and c.parameters[:5] == [1, 5, 0, 0, 0]:
            base_indent = c.indent
            branch = []
            j = idx + 1
            while j < len(cmds):
                cj = cmds[j]
                if cj.indent == base_indent and cj.code in (411, 412):
                    break
                if cj.indent > base_indent:
                    branch.append(cj)
                j += 1
            clears = any(
                (bc.code == 117 and bc.parameters == [13])
                or bc.code == 214
                or (bc.code == 123 and len(bc.parameters) >= 2 and bc.parameters[1] == 0)
                for bc in branch
            )
            consumes_item = any(
                bc.code == 126 and len(bc.parameters) >= 2 and bc.parameters[1] == 1
                for bc in branch
            )
            has_inner_cond = any(bc.code == 111 for bc in branch)
            if clears and not consumes_item and not has_inner_cond:
                return True, resets_v5_zero, frozenset(nonzero_names)
    return False, resets_v5_zero, frozenset(nonzero_names)


def _is_ce4_free_dark_wall(
    pages, ename, v5_vals, ce4_has_free_zero, ce4_resets_v5_zero, ce4_nonzero_names, vars_init
):
    if not ce4_has_free_zero or ename in ce4_nonzero_names or ename in DOOR_COLOR_MAP:
        return False
    active = _active_initial_page(pages)
    if active is None:
        return False
    last_cond = pages[-1].condition
    if not (last_cond.self_switch_valid and string(last_cond.self_switch_ch) == "A"):
        return False
    cmds = [c for c in active.list if c.code]
    active_paths = [
        branch
        for guards, _, branch in _interaction_paths(cmds)
        if not any(taken for _, taken in guards)
    ]
    if not active_paths or not all(
        any(c.code == 117 and c.parameters == [4] for c in branch)
        for branch in active_paths
    ):
        return False
    active_v5_vals = [
        c.parameters[4]
        for branch in active_paths
        for c in branch
        if c.code == 122 and len(c.parameters) >= 5 and c.parameters[:4] == [5, 5, 0, 0]
    ]
    if not active_v5_vals:
        if not (ce4_resets_v5_zero or int(vars_init.get(5, 0)) == 0):
            return False
    elif any(v != 0 for v in active_v5_vals):
        return False
    for c in cmds:
        if (
            (c.code == 117 and c.parameters in ([4], [5], [13]))
            or (c.code == 122 and len(c.parameters) >= 5 and c.parameters[:5] == [5, 5, 0, 0, 0])
            or (c.code == 121 and len(c.parameters) >= 3 and c.parameters[2] == 0 and getattr(c, "indent", 0) == 0)
            or _presentation_command(c)
            or _clears_final_page(c, pages)
            or (c.code == 111 and c.parameters == [0, 9, 0])
            or c.code in (115, 411, 412)
        ):
            continue
        return False
    return True


def _is_three_page_gate_shell(pages):
    """Verify standard 3-page gate layout: ungated benign p0, non-self-switch p1, blank p2."""
    if len(pages) != 3 or not _blank_final_page(pages) or _has_page_gate(pages[-1]):
        return False
    pg0, pg1, _ = pages
    if _has_page_gate(pg0) or pg0.condition.self_switch_valid or pg1.condition.self_switch_valid:
        return False
    cmds0 = [c for c in (getattr(pg0, "list", ()) or ()) if c.code]
    for c in cmds0:
        if (
            c.code in (101, 401, 108, 408, 115, 250, 411, 412)
            or (c.code == 111 and c.parameters == [0, 9, 0])
            or (c.code == 121 and _standard_switch_command(c))
        ):
            continue
        return False
    return True


def _gate_pg1_clears(
    pages,
    ename,
    ce4_has_free_zero,
    ce4_resets_v5_zero,
    ce4_nonzero_names,
    vars_init,
    *,
    reset_var_id=None,
):
    """Return (clears, resets_self) if gate page 1 cleanly clears to blank page 2."""
    pg2 = pages[2]
    can_ce4_clear = (
        ce4_has_free_zero
        and ename not in ce4_nonzero_names
        and ename not in DOOR_COLOR_MAP
        and (ce4_resets_v5_zero or int(vars_init.get(5, 0)) == 0)
        and pg2.condition.self_switch_valid
        and string(pg2.condition.self_switch_ch) == "A"
    )
    has_clear = False
    resets_self = False
    cmds1 = [c for c in (getattr(pages[1], "list", ()) or ()) if c.code]
    for c in cmds1:
        if _clears_final_page(c, pages) or c.code == 214 or (c.code == 117 and c.parameters == [13]):
            has_clear = True
            continue
        if c.code == 117 and c.parameters == [4]:
            if not can_ce4_clear:
                return False, False
            has_clear = True
            continue
        if c.code == 117 and c.parameters == [5]:
            continue
        if c.code == 122 and len(c.parameters) >= 5:
            if reset_var_id is not None and c.parameters[:5] == [reset_var_id, reset_var_id, 0, 0, 0]:
                resets_self = True
                continue
            if c.parameters[:5] == [115, 115, 0, 0, 0]:
                continue
        if _presentation_command(c) or (c.code == 111 and c.parameters == [0, 9, 0]) or c.code in (115, 411, 412):
            continue
        return False, False
    return has_clear, resets_self


def _two_page_111_var_gate(pages):
    """Return (var_id, threshold, resets_self) for a 2-page conditional 111 var barrier, else None."""
    if len(pages) != 2:
        return None
    pg0, pg1 = pages[0], pages[1]
    if (
        _has_page_gate(pg0)
        or pg0.condition.self_switch_valid
        or pg0.through
        or not _has_graphic(pg0)
        or not _blank_final_page(pages)
        or not pg1.condition.self_switch_valid
    ):
        return None
    cmds = [c for c in (getattr(pg0, "list", ()) or ()) if c.code]
    if not cmds:
        return None
    spec = None
    resets_self = False
    has_clear = False
    for guards, _, branch in _interaction_paths(cmds):
        effects = [c for c in branch if not _presentation_command(c) and c.code not in (115, 353, 354)]
        if not effects:
            continue
        if any(c.code in (115, 353, 354) for c in branch):
            return None
        active = [(cmd, taken) for cmd, taken in guards if cmd.parameters != [0, 9, 0] or taken]
        if len(active) != 1 or not active[0][1]:
            return None
        p = active[0][0].parameters
        if not (active[0][0].code == 111 and len(p) >= 5 and p[0] == 1 and p[2] == 0 and p[4] in (0, 1)):
            return None
        vid, kval = int(p[1]), int(p[3])
        if vid <= 20 or kval <= 0:
            return None
        if spec is None:
            spec = (vid, kval)
        elif spec != (vid, kval):
            return None
        branch_clear = False
        for c in effects:
            if _clears_final_page(c, pages) or c.code == 214:
                branch_clear = True
            elif c.code == 122 and len(c.parameters) >= 5 and c.parameters[:5] == [vid, vid, 0, 0, 0]:
                resets_self = True
            else:
                return None
        if not branch_clear:
            return None
        has_clear = True
    if not has_clear or spec is None:
        return None
    return spec[0], spec[1], resets_self


def _var_gate_spec(
    pages, ename, ce4_has_free_zero, ce4_resets_v5_zero, ce4_nonzero_names, vars_init
):
    """Return (var_id, threshold, resets_self) for a 3-page or 2-page variable-counter barrier, else None."""
    if not _is_three_page_gate_shell(pages):
        return _two_page_111_var_gate(pages)
    cond1 = pages[1].condition
    if not cond1.variable_valid or cond1.switch1_valid or cond1.switch2_valid:
        return None
    vid = int(cond1.variable_id)
    kval = int(cond1.variable_value)
    if vid <= 20 or kval <= 0:
        return None
    clears, resets_self = _gate_pg1_clears(
        pages, ename, ce4_has_free_zero, ce4_resets_v5_zero, ce4_nonzero_names, vars_init,
        reset_var_id=vid,
    )
    if not clears:
        return None
    return vid, kval, resets_self


def _switch_gate_spec(
    pages, ename, ce4_has_free_zero, ce4_resets_v5_zero, ce4_nonzero_names, vars_init, sw_state
):
    """Return required custom switch tuple for a 3-page switch-gated barrier, else None."""
    if not _is_three_page_gate_shell(pages):
        return None
    cond1 = pages[1].condition
    if cond1.variable_valid or not (cond1.switch1_valid or cond1.switch2_valid):
        return None
    req_switches = tuple(dict.fromkeys(
        int(sw)
        for valid, sw in ((cond1.switch1_valid, cond1.switch1_id), (cond1.switch2_valid, cond1.switch2_id))
        if valid
    ))
    if not req_switches or any(sw in STANDARD_SWITCHES or sw_state.get(sw, False) for sw in req_switches):
        return None
    clears, _ = _gate_pg1_clears(
        pages, ename, ce4_has_free_zero, ce4_resets_v5_zero, ce4_nonzero_names, vars_init,
    )
    if not clears:
        return None
    return req_switches


def _collect_custom_switch_writes(pages):
    """Return (uncond_on, impure) sets of non-standard switches written across pages."""
    uncond_on = set()
    impure = set()
    all_cmds = []
    for pg in pages:
        for c in getattr(pg, "list", ()) or ():
            if not c.code:
                continue
            all_cmds.append(c)
            if c.code == 121 and len(c.parameters) >= 3:
                s0, s1, op = int(c.parameters[0]), int(c.parameters[1]), int(c.parameters[2])
                for sw in range(s0, s1 + 1):
                    if sw in STANDARD_SWITCHES:
                        continue
                    if op == 0 and getattr(c, "indent", 0) == 0:
                        uncond_on.add(sw)
                    else:
                        impure.add(sw)
    for block in _join_scripts(all_cmds):
        for m in SW_ASSIGN_RE.finditer(block):
            sw = int(m.group(1))
            if sw not in STANDARD_SWITCHES:
                impure.add(sw)
    uncond_on -= impure
    return uncond_on, impure


def _record_non_monster_var_writes(pages, impure_vars):
    """Record variables (> 20) written by non-monster events, ignoring gate self/template resets."""
    two_pg = _two_page_111_var_gate(pages)
    two_pg_reset = two_pg[0] if (two_pg is not None and two_pg[2]) else None
    for idx, pg in enumerate(pages):
        ignored_resets = set()
        if idx == 0 and two_pg_reset is not None:
            ignored_resets.add(two_pg_reset)
        if (
            len(pages) == 3
            and idx == 1
            and _blank_final_page(pages)
            and not pg.condition.self_switch_valid
            and (pg.condition.variable_valid or pg.condition.switch1_valid or pg.condition.switch2_valid)
        ):
            ignored_resets.add(115)
            if pg.condition.variable_valid:
                ignored_resets.add(int(pg.condition.variable_id))
        for c in getattr(pg, "list", ()) or ():
            if c.code == 122 and len(c.parameters) >= 5:
                v0, v1, op, src, val = (
                    int(c.parameters[0]),
                    int(c.parameters[1]),
                    int(c.parameters[2]),
                    int(c.parameters[3]),
                    int(c.parameters[4]),
                )
                for vid in range(v0, v1 + 1):
                    if vid > 20:
                        if vid in ignored_resets and v0 == v1 and op == 0 and src == 0 and val == 0:
                            continue
                        impure_vars.add(vid)


def _is_explicit_ending(pages, ename, is_monster):
    for page in pages:
        cmds = page.list
        if any(c.code == 117 and c.parameters == [12] for c in cmds):
            return True
        if any(c.code == 303 for c in cmds):
            continue
        endings = [c for c in cmds if c.code in (353, 354)]
        if is_monster and any(c.code == 354 and c.indent == 0 for c in endings):
            return True
        if any(VICTORY_TEXT_RE.search(message) for message in _event_messages(cmds)) and (
            endings or (any(kw in ename for kw in GOAL_NAME_KEYWORDS) and any(_clears_final_page(c, pages) for c in cmds))
        ):
            return True
    return False


def _is_gold_shop_111(cmd, gold_vars, lazy_init_vars):
    """Return True iff a 111 conditional branch is a benign gold check or lazy-init check."""
    p = cmd.parameters
    if not p:
        return False
    if p[0] == 7 and len(p) >= 3 and p[2] == 0:
        return True
    if p[0] == 12 and len(p) >= 2:
        expr = string(p[1]).strip()
        while expr.startswith("(") and expr.endswith(")"):
            depth = 0
            balanced = True
            for i_ch, ch in enumerate(expr):
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0 and i_ch < len(expr) - 1:
                        balanced = False
                        break
            if not balanced or depth != 0:
                break
            expr = expr[1:-1].strip()
        return bool(GOLD_VAR_COND_RE.fullmatch(expr) or GOLD_CONST_COND_RE.fullmatch(expr))
    if p[0] == 1 and len(p) >= 5:
        if p[1] in gold_vars and p[4] == 1:
            return True
        if p[2] == 0 and p[3] == 0 and p[4] == 0 and int(p[1]) in lazy_init_vars:
            return True
    return False


def _has_forbidden_shop_scripts(cmds):
    """Return True if any non-comment 355/655 script line is outside the benign gain whitelist."""
    for block in _join_scripts(cmds):
        for raw_line in block.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if m := ACTOR_GAIN_RE.fullmatch(line):
                if int(m.group(2)) <= 0:
                    return True
            elif m := GAIN_ITEM_RE.fullmatch(line):
                if int(m.group(2)) < 0:
                    return True
            else:
                return True
    return False


def _is_benign_outer_switch_shop_111(cmds, open_idx, cmd, allowed_on_switches):
    """Return True iff an outer `111 [0, sw, 0]` switch-ON guard is provably activatable
    and its optional `411` else branch contains only presentation commands."""
    if not allowed_on_switches:
        return False
    p = cmd.parameters
    if not p or len(p) < 3 or p[0] != 0 or p[2] != 0:
        return False
    if int(p[1]) not in allowed_on_switches:
        return False
    g_indent = cmd.indent
    in_else = False
    for c in cmds[open_idx + 1:]:
        if c.indent < g_indent:
            break
        if c.indent == g_indent:
            if c.code == 411:
                in_else = True
                continue
            if c.code == 412:
                break
            if in_else:
                break
        elif in_else:
            if not _presentation_command(c):
                return False
    return True


def _parse_hand_gold_shop(
    pages, vars_init, init_info, get_counter, eid, pos, ename,
    ce4_key_map=None, allowed_on_switches=None,
):
    """Parse hand-written RMXP 102+125 gold shop (fixed or linear escalating)."""
    item_names = init_info["item_names"]
    kmap = ce4_key_map or {}
    # In RMXP, the highest-index page with no unsatisfied conditions is active at game start.
    active_pg = None
    for pg in reversed(pages):
        cond = getattr(pg, "condition", None)
        if cond is None or (not _has_page_gate(pg) and not cond.self_switch_valid):
            active_pg = pg
            break
    if active_pg is None:
        return None

    cmds = [c for c in (getattr(active_pg, "list", ()) or ()) if c.code]
    lazy_init_vars = {}
    gold_vars = set()
    open_111 = []
    for idx, cmd in enumerate(cmds):
        while open_111 and cmd.indent <= open_111[-1][0]:
            if cmd.indent == open_111[-1][0] and cmd.code in (411, 412):
                open_111.pop()
                break
            open_111.pop()
        if cmd.code == 111:
            # Collect top-level unconditional lazy initializations (`if V[k] == 0: V[k] = const`) before choices.
            if (
                not open_111
                and len(cmd.parameters) >= 5
                and cmd.parameters[0] == 1
                and cmd.parameters[2] == 0
                and cmd.parameters[3] == 0
                and cmd.parameters[4] == 0
            ):
                vid = int(cmd.parameters[1])
                body_k = []
                has_else = False
                m_i = idx + 1
                while m_i < len(cmds):
                    mc = cmds[m_i]
                    if mc.indent < cmd.indent:
                        break
                    if mc.indent == cmd.indent:
                        if mc.code == 411:
                            has_else = True
                            break
                        if mc.code == 412:
                            break
                        break
                    body_k.append(mc)
                    m_i += 1
                if (
                    not has_else
                    and len(body_k) == 1
                    and body_k[0].code == 122
                    and len(body_k[0].parameters) >= 5
                    and body_k[0].parameters[:4] == [vid, vid, 0, 0]
                    and int(body_k[0].parameters[4]) > 0
                ):
                    lazy_init_vars.setdefault(vid, int(body_k[0].parameters[4]))
            open_111.append((cmd.indent, cmd, idx))
            continue
        if (
            cmd.code == 122
            and len(cmd.parameters) >= 5
            and cmd.parameters[0] == cmd.parameters[1]
            and cmd.parameters[2:5] == [0, 7, 2]
        ):
            gold_vars.add(int(cmd.parameters[0]))
            continue
        if cmd.code != 102 or not cmd.parameters:
            continue
        if any(
            not _is_gold_shop_111(g_cmd, gold_vars, lazy_init_vars)
            and not _is_benign_outer_switch_shop_111(cmds, g_idx, g_cmd, allowed_on_switches)
            for _, g_cmd, g_idx in open_111
        ):
            continue
        raw_labels = cmd.parameters[0] or ()
        labels = [string(x) if isinstance(x, bytes) else str(x) for x in raw_labels]
        c_indent = cmd.indent

        # Collect 402 branch blocks belonging to this 102 choice
        branches = {}
        cur_b = None
        j = idx + 1
        while j < len(cmds):
            c = cmds[j]
            if c.indent == c_indent and c.code in (402, 403, 404):
                if c.code == 402 and c.parameters:
                    cur_b = int(c.parameters[0])
                    branches[cur_b] = []
                elif c.code == 403:
                    cur_b = None
                elif c.code == 404:
                    break
            elif cur_b is not None and c.indent > c_indent:
                branches[cur_b].append(c)
            j += 1

        if not branches:
            continue

        # Collect shared post-choice gold deduction & linear price increment after 404.
        shared_cost_const = 0
        shared_cost_var = None
        shared_step_vars = {}
        shared_bad = False
        post_cmds = []
        if j < len(cmds) and cmds[j].code == 404 and cmds[j].indent == c_indent:
            k_post = j + 1
            while k_post < len(cmds):
                pc = cmds[k_post]
                if pc.indent < c_indent:
                    break
                if pc.indent == c_indent:
                    if pc.code in (102, 111, 115, 402, 403, 404, 411, 412):
                        break
                    post_cmds.append(pc)
                    if pc.code in (123, 201, 301, 353, 354):
                        shared_bad = True
                        break
                    if pc.code == 121 and not _standard_switch_command(pc):
                        shared_bad = True
                        break
                    if pc.code == 315 and len(pc.parameters) >= 4 and pc.parameters[1] == 1:
                        shared_bad = True
                        break
                    if pc.code in (126, 127, 128) and len(pc.parameters) >= 2 and pc.parameters[1] == 1:
                        shared_bad = True
                        break
                    if pc.code == 311 and not (
                        len(pc.parameters) >= 4
                        and pc.parameters[0] in (0, 1)
                        and pc.parameters[1] == 0
                        and pc.parameters[2] == 0
                        and int(pc.parameters[3]) > 0
                    ):
                        shared_bad = True
                        break
                    if pc.code == 317 and not (
                        len(pc.parameters) >= 5
                        and pc.parameters[0] in (0, 1)
                        and pc.parameters[1] in (2, 3, 5)
                        and pc.parameters[2] == 0
                        and pc.parameters[3] == 0
                        and int(pc.parameters[4]) > 0
                    ):
                        shared_bad = True
                        break
                    if pc.code == 125 and len(pc.parameters) >= 3 and pc.parameters[0] == 1:
                        if pc.parameters[1] == 0:
                            shared_cost_const += int(pc.parameters[2])
                        elif pc.parameters[1] == 1:
                            shared_cost_var = int(pc.parameters[2])
                    elif pc.code == 122 and len(pc.parameters) >= 5:
                        v0, v1, op, src, val = pc.parameters[:5]
                        if v0 == v1 and op == 1 and src == 0:
                            shared_step_vars[v0] = shared_step_vars.get(v0, 0) + int(val)
                k_post += 1
        if not shared_bad and _has_forbidden_shop_scripts(post_cmds):
            shared_bad = True

        parsed_branches = []
        has_mdef = False
        for b_idx, b_raw in sorted(branches.items()):
            b_cmds = _strip_inner_else(b_raw)
            branch_gold_vars = set(gold_vars)
            cost_const = 0
            cost_var = None
            step_vars = {}
            d_hp = 0
            d_atk = 0
            d_def = 0
            d_ward = 0
            key_gains = {}
            bad_branch = False
            exits_early = any(bc.code == 115 for bc in b_cmds)

            for bc in b_cmds:
                if bc.code in (123, 201, 301, 353, 354):
                    bad_branch = True
                    break
                if bc.code == 121 and not _standard_switch_command(bc):
                    bad_branch = True
                    break
                if bc.code == 111:
                    if not _is_gold_shop_111(bc, branch_gold_vars, lazy_init_vars):
                        bad_branch = True
                        break
                elif bc.code == 315 and len(bc.parameters) >= 4 and bc.parameters[1] == 1:
                    bad_branch = True
                    break
                elif bc.code in (126, 127, 128) and len(bc.parameters) >= 2 and bc.parameters[1] == 1:
                    bad_branch = True
                    break
                elif bc.code == 125 and len(bc.parameters) >= 3 and bc.parameters[0] == 1:
                    if bc.parameters[1] == 0:
                        cost_const += int(bc.parameters[2])
                    elif bc.parameters[1] == 1:
                        cost_var = int(bc.parameters[2])
                elif bc.code == 122 and len(bc.parameters) >= 5:
                    v0, v1, op, src, val = bc.parameters[:5]
                    if v0 == v1 and op == 0 and src == 7 and val == 2:
                        branch_gold_vars.add(int(v0))
                    elif v0 == v1 and op == 1 and src == 0:
                        step_vars[v0] = step_vars.get(v0, 0) + int(val)
                elif bc.code == 317:
                    if (
                        len(bc.parameters) >= 5
                        and bc.parameters[0] in (0, 1)
                        and bc.parameters[1] in (2, 3, 5)
                        and bc.parameters[2] == 0
                        and bc.parameters[3] == 0
                        and int(bc.parameters[4]) > 0
                    ):
                        sc, gain = int(bc.parameters[1]), int(bc.parameters[4])
                        if sc == 2:
                            d_atk += gain
                        elif sc == 3:
                            d_def += gain
                        elif sc == 5:
                            d_ward += gain
                    else:
                        bad_branch = True
                        break
                elif bc.code == 311:
                    if (
                        len(bc.parameters) >= 4
                        and bc.parameters[0] in (0, 1)
                        and bc.parameters[1] == 0
                        and bc.parameters[2] == 0
                        and int(bc.parameters[3]) > 0
                    ):
                        d_hp += int(bc.parameters[3])
                    else:
                        bad_branch = True
                        break

            if not exits_early and shared_bad:
                bad_branch = True

            if not bad_branch and not exits_early and cost_const == 0 and cost_var is None and (shared_cost_const > 0 or shared_cost_var is not None):
                cost_const = shared_cost_const
                cost_var = shared_cost_var
                for sv_k, sv_v in shared_step_vars.items():
                    step_vars[sv_k] = step_vars.get(sv_k, 0) + sv_v

            if not bad_branch:
                for kind, iid, qty in _item_grants(b_cmds, init_info["ce11_mode"]):
                    if kind == "item":
                        c_i = _item_key_color(iid, item_names, kmap)
                        if c_i is not None:
                            key_gains[c_i] = key_gains.get(c_i, 0) + qty

                for block in _join_scripts(b_cmds):
                    for raw_line in block.splitlines():
                        line = raw_line.strip()
                        if not line or line.startswith("#"):
                            continue
                        if m := ACTOR_GAIN_RE.fullmatch(line):
                            stat_nm, amt = m.group(1), int(m.group(2))
                            if amt <= 0:
                                bad_branch = True
                                break
                            if stat_nm == "hp":
                                d_hp += amt
                            elif stat_nm == "str":
                                d_atk += amt
                            elif stat_nm == "dex":
                                d_def += amt
                            elif stat_nm == "int":
                                d_ward += amt
                        elif m := GAIN_ITEM_RE.fullmatch(line):
                            if int(m.group(2)) < 0:
                                bad_branch = True
                                break
                        else:
                            bad_branch = True
                            break
                    if bad_branch:
                        break

            if bad_branch:
                continue
            if d_ward > 0:
                has_mdef = True
            has_reward = (d_hp > 0 or d_atk > 0 or d_def > 0 or d_ward > 0 or bool(key_gains))
            has_cost = (cost_const > 0) or (cost_var is not None)
            if not (has_reward and has_cost):
                continue

            label = labels[b_idx] if b_idx < len(labels) else f"选项{b_idx + 1}"
            step = step_vars.get(cost_var, 0) if cost_var is not None else 0
            keys_tup = tuple((c_i, q) for c_i, q in sorted(key_gains.items()) if q > 0)
            parsed_branches.append((label, cost_const, cost_var, step, d_hp, d_atk, d_def, d_ward, keys_tup))

        if not parsed_branches:
            continue

        esc_vars = {(cv, st) for _, cc, cv, st, *_ in parsed_branches if cc == 0 and cv is not None and st > 0}
        if len(esc_vars) == 1 and all(cc == 0 and cv is not None and st > 0 for _, cc, cv, st, *_ in parsed_branches):
            var_id, step = next(iter(esc_vars))
            raw_init = int(vars_init.get(var_id, 0))
            base = raw_init if raw_init > 0 else lazy_init_vars.get(var_id, 0)
            if base <= 0:
                continue
            cid = get_counter(("var", var_id), 0)
            opts = tuple(
                ShopOption(lbl, None, hp=hp, attack=atk, defense=dfn, ward=wrd, keys=kt)
                for lbl, _, _, _, hp, atk, dfn, wrd, kt in parsed_branches
            )
            return ShopIR(eid, pos, ename or "商店", "gold", ("linear", base, step), cid, opts), has_mdef

        # Fixed prices (resolve any non-escalating variable cost from vars_init)
        fixed_opts = []
        for lbl, cc, cv, _, hp, atk, dfn, wrd, kt in parsed_branches:
            eff_cost = cc if cv is None else cc + int(vars_init.get(cv, 0))
            if eff_cost > 0:
                fixed_opts.append(ShopOption(lbl, eff_cost, hp=hp, attack=atk, defense=dfn, ward=wrd, keys=kt))
        if fixed_opts:
            return ShopIR(eid, pos, ename or "商店", "gold", ("fixed",), -1, tuple(fixed_opts)), has_mdef
    return None


def _parse_rmxp_302_shop(all_cmds, init_info, ce4_key_map, ce9_effects, eid, pos, ename):
    """Parse RMXP built-in Shop Processing (302/605) selling keys or CE 9 consumables."""
    item_names = init_info["item_names"]
    item_prices = init_info["item_prices"]
    opts = []
    seen = set()
    has_mdef = False
    for c in all_cmds:
        if c.code in (302, 605) and len(c.parameters) >= 2 and c.parameters[0] == 0:
            iid = int(c.parameters[1])
            iname = item_names.get(iid, "")
            price = item_prices.get(iid, 0)
            if price <= 0:
                continue
            c_i = _item_key_color(iid, item_names, ce4_key_map)
            if c_i is not None:
                if ("key", c_i) not in seen:
                    seen.add(("key", c_i))
                    opts.append(ShopOption(f"买{iname}", price, keys=((c_i, 1),)))
            elif iid in ce9_effects and ("item", iid) not in seen:
                seen.add(("item", iid))
                stat, gain = ce9_effects[iid]
                if stat == "ward":
                    has_mdef = True
                opts.append(ShopOption(f"买{iname}", price, **{stat: gain}))
    if not opts:
        return None
    only_keys = all(o.keys for o in opts)
    return ShopIR(eid, pos, ename or ("钥匙商店" if only_keys else "商店"), "gold", ("fixed",), -1, tuple(opts)), has_mdef


def _parse_rmxp_302_key_shop(all_cmds, init_info, eid, pos, ename):
    res = _parse_rmxp_302_shop(all_cmds, init_info, {}, {}, eid, pos, ename)
    return res[0] if res is not None else None


def _resolve_ce7_target(mid, mname, direction, tower_switches, name_to_mids, playable_set, name_by_mid=None, use_3d_floors=False):
    def _is_hub_m1():
        if 1 not in playable_set:
            return False
        if name_by_mid is None:
            return True
        m1_name = name_by_mid.get(1, "")
        if m1_name.startswith(("00", "OO")):
            return True
        return (
            FLOOR_COLON_RE.match(m1_name) is None
            and FLOOR_V1_RE.match(m1_name) is None
            and (not use_3d_floors or FLOOR_3D_RE.match(m1_name) is None)
        )

    candidates = []
    colon_m = FLOOR_COLON_RE.match(mname)
    v1_m = FLOOR_V1_RE.match(mname) if colon_m is None else None
    m3_m = FLOOR_3D_RE.match(mname) if (use_3d_floors and colon_m is None and v1_m is None) else None
    if colon_m is not None:
        t_id, fl = colon_m.group(1), int(colon_m.group(2))
        nxt = fl + direction
        if nxt == 0:
            candidates.extend(name_to_mids.get(f"{t_id}:0", ()))
            if _is_hub_m1():
                candidates.append(1)
            candidates.extend(name_to_mids.get(f"{t_id}:{direction}", ()))
        else:
            candidates.extend(name_to_mids.get(f"{t_id}:{nxt}", ()))
    elif v1_m is not None:
        t_id, sign_ch, dd = v1_m.group(1), v1_m.group(2), v1_m.group(3)
        if sign_ch == "-":
            fl = int(dd)
            nxt_fl = fl - direction  # moving up (+1) goes -2 -> -1 -> 0
            if nxt_fl == 0:
                if _is_hub_m1():
                    candidates.append(1)
                candidates.extend(name_to_mids.get(f"{t_id}001", ()))
            else:
                candidates.extend(name_to_mids.get(f"{t_id}-{nxt_fl:02d}", ()))
        else:
            num = int(sign_ch + dd)
            if direction < 0 and num == 1:
                if _is_hub_m1():
                    candidates.append(1)
                candidates.extend(name_to_mids.get(f"{t_id}000", ()))
                candidates.extend(name_to_mids.get(f"{t_id}-01", ()))
                candidates.extend(name_to_mids.get(f"{t_id}101", ()))
            elif direction > 0 and num == 101:
                if _is_hub_m1():
                    candidates.append(1)
                candidates.extend(name_to_mids.get(f"{t_id}001", ()))
            else:
                candidates.extend(name_to_mids.get(f"{t_id}{num + direction:03d}", ()))
    elif m3_m is not None:
        t_id, fl = m3_m.group(1), int(m3_m.group(2))
        nxt = fl + direction
        if nxt == 0:
            candidates.extend(name_to_mids.get("00", ()))
            candidates.extend(name_to_mids.get(f"{t_id}00", ()))
            if _is_hub_m1():
                candidates.append(1)
        else:
            candidates.extend(name_to_mids.get(f"{t_id}{nxt:02d}", ()))
    elif mid == 1 or mname.startswith(("00", "OO")):
        t_ids = list(tower_switches) or ["1"]
        for t_id in t_ids:
            if direction > 0:
                candidates.extend(name_to_mids.get(f"{t_id}:1", ()))
                candidates.extend(name_to_mids.get(f"{t_id}001", ()))
                if use_3d_floors:
                    candidates.extend(name_to_mids.get(f"{t_id}01", ()))
            else:
                candidates.extend(name_to_mids.get(f"{t_id}:-1", ()))
                candidates.extend(name_to_mids.get(f"{t_id}-01", ()))
                candidates.extend(name_to_mids.get(f"{t_id}101", ()))

    for dst in candidates:
        if dst in playable_set and dst != mid:
            return dst
    return None


def _pick_ce7_landing(dst_mid, dst_map, direction, use_alt_stair, cells):
    # CE7: Down (@switch[2]=true) lands at @evid=2 (or 5) ("上楼"),
    # Up (@switch[2]=false) lands at @evid=1 (or 4) ("下楼").
    candidates = []
    seen = set()

    def _add_cand(xy):
        if xy not in seen:
            seen.add(xy)
            candidates.append(xy)

    pref_eid = (5 if use_alt_stair else 2) if direction < 0 else (4 if use_alt_stair else 1)
    alt_eid = (2 if use_alt_stair else 5) if direction < 0 else (1 if use_alt_stair else 4)
    for eid in (pref_eid, alt_eid):
        if eid in dst_map.events:
            ev = dst_map.events[eid]
            _add_cand((ev.x, ev.y))

    target_kw = "上楼" if direction < 0 else "下楼"
    for eid, ev in sorted(dst_map.events.items()):
        if eid not in (1, 2, 4, 5) and target_kw in string(getattr(ev, "name", "")):
            _add_cand((ev.x, ev.y))

    connected = [
        (x, y) for x, y in candidates
        if any((dst_mid, x + dx, y + dy) in cells for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)))
    ]
    if dst_map.width >= 17:
        for x, y in connected:
            if x >= 6:
                return x, y
    if connected:
        return connected[0]
    return candidates[0] if candidates else None


def _detect_named_enemy_traits(scripts):
    """Detect Enemy_property @p1/@p2 named traits implemented by the script."""
    header = {
        "classEnemy_property",
        "@p1=$data_enemies[@enemyid].name.split(':')[1].to_i",
        "@p2=$data_enemies[@enemyid].name.split(':')[2].to_i",
    }
    trait_sigs = {
        8: (("solid", {"if@p1==8or@p2==8", "@epdef=(@ma-$game_variables[54]).to_i"}),),
        16: (("first", {"if@p1==16or@p2==16", "@first=$game_variables[55]"}),),
        64: (("magic", {"if@p1==64or@p2==64", "@magicatk=@md*$game_variables[57]"}),),
        128: (("multi", {"if@p1==128or@p2==128", "@turnatk=$data_enemies[@enemyid].eva"}),),
        512: (("break_armor", {"if@p1==512or@p2==512", "@edam=(@md*$game_variables[58]).to_i"}),),
        9900: (
            ("counter_per_turn", {"if@p1==9900or@p2==9900", "@reatk=(@ma*$game_variables[70]).to_i", "@reatk*=(@eatimes+1)"}),
            ("counter_add_atk", {"if@p1==9900or@p2==9900", "@reatk=(@ma*$game_variables[70]).to_i", "if@md-@magicatk>=@ea+@reatk"}),
        ),
        9920: (("purge", {"if@p1==9920or@p2==9920", "@purge=(@mmd*$game_variables[104]).to_i"}),),
    }
    for row in scripts:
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
            detected = {}
            for code, variants in trait_sigs.items():
                for mode, sig in variants:
                    if sig <= stripped:
                        detected[code] = mode
                        break
            return detected
    return {}


def _uses_named_magic_trait(scripts):
    """Compatibility helper reporting whether :64 named magic attack is active."""
    return 64 in _detect_named_enemy_traits(scripts)


def _extract_actor_equip_sets(actors, classes):
    """Return (weapon_set, armor_set, init_slot_ids) for actor 1, or (None, None, {})."""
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


def _parse_equip_item(kind, iid, weapons, armors, weapon_set, armor_set):
    """Parse a pure str/dex/int RMXP equip into (raw_slot, atk, def, ward, name), or None."""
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
        return 0, ea, ed, ew, string(getattr(eq, "name", "")).strip() or f"Weapon{iid}"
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
        return 1 + akind, ea, ed, ew, string(getattr(eq, "name", "")).strip() or f"Armor{iid}"
    return None


def load_rmxp_7630(game_dir, objective="auto"):
    """Load an unpacked 7630-family RMXP static Magic Tower into StaticTowerIR."""
    root_path = Path(game_dir)
    top_map = _resolve_case_map(root_path)
    data_dir = top_map.get("data")
    if data_dir is None:
        raise UnsupportedTowerError(f"Missing Data directory under {game_dir}")

    fmap = _resolve_case_map(data_dir)
    sys_obj = load(fmap["system.rxdata"])
    minfos = load(fmap["mapinfos.rxdata"])
    tilesets = load(fmap["tilesets.rxdata"])
    ce_list = load(fmap.get("commonevents.rxdata") or fmap.get("commonevent.rxdata")) or []
    enemies = load(fmap.get("enemies.rxdata") or fmap.get("enemy.rxdata")) or []
    items = load(fmap["items.rxdata"]) if "items.rxdata" in fmap else []
    actors = load(fmap["actors.rxdata"]) if "actors.rxdata" in fmap else []
    weapons = load(fmap["weapons.rxdata"]) if "weapons.rxdata" in fmap else []
    armors = load(fmap["armors.rxdata"]) if "armors.rxdata" in fmap else []
    classes = load(fmap["classes.rxdata"]) if "classes.rxdata" in fmap else []

    scripts_path = fmap.get("scripts.rxdata") or fmap.get("script.rxdata")
    scripts = (load(scripts_path) or []) if scripts_path else []
    playable_mids, loaded_maps, _ = find_playable_maps(fmap, sys_obj, minfos, ce_list)
    if reason := (
        _detect_p1_gimmick(fmap, sys_obj, minfos, ce_list, playable_mids, loaded_maps)
        or _detect_nonstandard_gimmick(loaded_maps, ce_list, scripts)
    ):
        raise UnsupportedTowerError(f"Non-standard tower gimmick: {reason}")
    if reason := _detect_custom_combat_formula(scripts):
        raise UnsupportedTowerError(f"Custom combat formula: {reason}")
    if not playable_mids:
        raise UnsupportedTowerError(f"No reachable playable maps in {game_dir}")

    playable_set = set(playable_mids)
    # Verify static enemy assumption (no autonomous moving events)
    for mid in playable_mids:
        mobj = loaded_maps.get(mid)
        if mobj is None or not hasattr(mobj, "events"):
            continue
        for ev in mobj.events.values():
            pages = getattr(ev, "pages", ()) or ()
            if pages and getattr(pages[0], "move_type", 0) != 0:
                if any(c.code for c in getattr(pages[0], "list", ()) or ()):
                    raise UnsupportedTowerError("Tower contains autonomous moving events")

    has_green_door_v5 = False
    has_iron_door_v4 = False
    for mid in playable_mids:
        mobj = loaded_maps.get(mid)
        if mobj is None or not hasattr(mobj, "events"):
            continue
        for ev in mobj.events.values():
            if string(getattr(ev, "name", "")).strip() == "绿门":
                has_green_door_v5 = True
            pages = getattr(ev, "pages", ()) or ()
            acmds = [c for pg in pages for c in (getattr(pg, "list", ()) or ()) if c.code]
            if any(c.code == 117 and c.parameters == [4] for c in acmds):
                for c in acmds:
                    if c.code == 122 and len(c.parameters) >= 5 and c.parameters[:4] == [5, 5, 0, 0]:
                        if c.parameters[4] == 5:
                            has_green_door_v5 = True
                        elif c.parameters[4] == 4:
                            has_iron_door_v4 = True

    ce4_key_map = _ce4_key_item_map(ce_list, allow_color3=(has_iron_door_v4 and not has_green_door_v5))
    init_info = _parse_init(fmap, sys_obj, minfos, ce_list, actors, items, playable_set, ce4_key_map=ce4_key_map)
    vars_init = init_info["vars"]
    sw_state = init_info["sw_state"]
    hp_table, stat_table = _parse_ce_tables(ce_list, vars_init)
    ce9_effects = _parse_ce9_consumable_effects(ce_list, items, vars_init)
    use_3d_floors = sum(
        1 for mi in minfos.values()
        if mi is not None and FLOOR_3D_RE.match(string(getattr(mi, "name", "")).strip())
    ) >= 2

    name_by_mid = {mid: string(getattr(minfos[mid], "name", "")).strip() for mid in playable_mids}
    name_to_mids = {}
    for mid in playable_mids:
        name_to_mids.setdefault(name_by_mid[mid], []).append(mid)

    elem_names = [string(el).strip().replace(" ", "") for el in getattr(sys_obj, "elements", ()) or ()]
    elem_idx = {nm: i for i, nm in enumerate(elem_names) if nm}
    solid_gap_val = int(vars_init.get(54, 1))
    first_val = int(vars_init.get(55, 1))
    magic_ratio_val = vars_init.get(57, 1)
    break_armor_val = float(vars_init.get(58, 0.9))
    counter_ratio_val = float(vars_init.get(70, 0.1))
    purge_ratio_val = float(vars_init.get(104, 3))
    named_traits = _detect_named_enemy_traits(scripts)
    unmodeled_named_traits = Counter()

    cells = set()
    portals = {}
    blocked_npc_cells = set()
    events = []
    occupied_coords = set()

    has_mdef_gem = False
    explicit_goals = []
    explicit_boss_monsters = []
    all_monsters = []
    shops = []
    counter_map = {}
    init_shop_counts = []

    def _get_counter(key, init_val=0):
        cid = counter_map.get(key)
        if cid is None:
            cid = len(init_shop_counts)
            counter_map[key] = cid
            init_shop_counts.append(init_val)
        return cid

    ce14_spec = _parse_ce14_shop_spec(ce_list, vars_init)
    ce4_has_free_zero, ce4_resets_v5_zero, ce4_nonzero_names = _ce4_free_zero_info(ce_list)
    party_members = getattr(sys_obj, "party_members", [])
    flat_levels = _flat_actor_levels(scripts, actors, party_members)
    actor_selectors = (0, 1) if party_members == [1] else (1,)
    lp_options = ()
    if flat_levels and sw_state.get(42, False) and not sw_state.get(29, False):
        if _has_level_point_events(ce_list):
            lp_options = _parse_level_point_options(scripts, sw_state)
    lp_gain = _level_point_gain(vars_init, sw_state, flat_levels, lp_options)
    has_lp_pickup = False

    audit = {
        "ignored_shops": 0,
        "shops_parsed": 0,
        "exp_shops_parsed": 0,
        "tolls_parsed": 0,
        "pure_dark_walls_opened": 0,
        "var_gates_parsed": 0,
        "switch_gates_parsed": 0,
        "gold_pickups": 0,
        "ignored_npcs": 0,
        "ignored_passive_items": 0,
        "equip_items_parsed": 0,
        "ignored_equip_items": init_info["ignored_equip_items"],
        "ignored_level_items": 0,
        "unhandled_events": 0,
        "goal_source": None,
        "resolved_objective": objective,
    }
    weapon_set, armor_set, init_equip_ids = _extract_actor_equip_sets(actors, classes)
    candidate_equips = []
    monster_var_incs = defaultdict(list)
    impure_vars = set()
    candidate_var_gates = []
    impure_switches = set()
    raw_switch_on_events = []
    candidate_switch_gates = []
    candidate_switch_shops = []
    switch_npc_candidates = {}
    seen_remote_shops = set()

    use_alt_stair_global = sw_state.get(34, False)

    # Pass 1: populate passable cells across all playable maps before resolving landings
    for mid in playable_mids:
        mobj = loaded_maps.get(mid)
        if mobj is None or not hasattr(mobj, "events"):
            continue
        ts = tilesets[mobj.tileset_id] if mobj.tileset_id < len(tilesets) else None
        for y in range(mobj.height):
            for x in range(mobj.width):
                if _tile_passable(ts, mobj, x, y):
                    cells.add((mid, x, y))

    # Pass 2: extract portals and tower events
    for floor_order, mid in enumerate(playable_mids):
        mobj = loaded_maps.get(mid)
        if mobj is None or not hasattr(mobj, "events"):
            continue
        mname = name_by_mid[mid]
        for eid, ev in sorted(mobj.events.items()):
            pages = getattr(ev, "pages", ()) or ()
            if not pages:
                continue
            pg0 = pages[0]
            cmds0 = getattr(pg0, "list", ()) or ()
            ename = string(getattr(ev, "name", "")).strip()
            pos = (mid, ev.x, ev.y)

            # Skip boilerplate Map parallel event EV003
            if (getattr(pg0, "trigger", 0) == 4 or (eid == 3 and ename == "EV003")) and all(
                (c.code == 117 and c.parameters in ([17], [10]))
                or (c.code == 121 and len(c.parameters) >= 2 and c.parameters[0] in STANDARD_SWITCHES)
                or c.code in (108, 408)
                for c in cmds0 if c.code
            ):
                continue

            all_cmds = [c for pg in pages for c in (getattr(pg, "list", ()) or ()) if c.code]
            if not all_cmds:
                continue

            uncond_sw_on, sw_imp = _collect_custom_switch_writes(pages)
            impure_switches.update(sw_imp)
            if uncond_sw_on:
                raw_switch_on_events.append((eid, pos, uncond_sw_on))

            ce_calls = {c.parameters[0] for c in all_cmds if c.code == 117 and c.parameters}
            codes_present = {c.code for c in all_cmds}
            mm = MONSTER_NAME_RE.match(ename)
            is_monster = (1 in ce_calls) or (301 in codes_present) or (bool(mm) and 101 not in codes_present)
            if not is_monster:
                _record_non_monster_var_writes(pages, impure_vars)

            # 1. Direct transfer / CE 7 stair portals (ignore in-place cutscene self-transfers)
            direct_201 = [
                c.parameters for c in all_cmds
                if c.code == 201 and c.parameters and c.parameters[0] == 0 and c.parameters[1] in playable_set
                and (c.parameters[1], c.parameters[2], c.parameters[3]) != pos
            ]
            if direct_201 and not (1 in ce_calls or mm):
                _, dst_mid, dst_x, dst_y = direct_201[0][:4]
                dst_pos = (dst_mid, dst_x, dst_y)
                portals[pos] = dst_pos
                cells.add(pos)
                cells.add(dst_pos)
                continue

            if 7 in ce_calls:
                set_sw2_down = any(
                    c.code == 121 and len(c.parameters) >= 3 and c.parameters[0] <= 2 <= c.parameters[1] and c.parameters[2] == 0
                    for c in all_cmds
                )
                set_sw2_up = any(
                    c.code == 121 and len(c.parameters) >= 3 and c.parameters[0] <= 2 <= c.parameters[1] and c.parameters[2] != 0
                    for c in all_cmds
                )
                direction = 1 if ("上楼" in ename or set_sw2_up) else (-1 if ("下楼" in ename or set_sw2_down) else 0)
                if direction != 0:
                    tw_sw = {
                        str(c.parameters[4])
                        for c in all_cmds
                        if c.code == 122 and len(c.parameters) >= 5 and c.parameters[:4] == [3, 3, 0, 0]
                    }
                    use_alt = use_alt_stair_global or any(
                        c.code == 121 and len(c.parameters) >= 3 and c.parameters[0] <= 34 <= c.parameters[1] and c.parameters[2] == 0
                        for c in all_cmds
                    )
                    dst_mid = _resolve_ce7_target(
                        mid, mname, direction, tw_sw, name_to_mids, playable_set,
                        name_by_mid=name_by_mid, use_3d_floors=use_3d_floors,
                    )
                    if dst_mid is not None and dst_mid in loaded_maps:
                        landing_xy = _pick_ce7_landing(dst_mid, loaded_maps[dst_mid], direction, use_alt, cells)
                        if landing_xy is not None:
                            dst_pos = (dst_mid, landing_xy[0], landing_xy[1])
                            portals[pos] = dst_pos
                            cells.add(pos)
                            cells.add(dst_pos)
                            continue

            if pos in occupied_coords:
                continue

            if not is_monster and 125 in codes_present and 111 in codes_present:
                cost = _parse_paid_toll(pages)
                if cost is not None:
                    events.append(EventIR(eid, pos, "toll", cost, ename))
                    occupied_coords.add(pos)
                    cells.add(pos)
                    audit["tolls_parsed"] += 1
                    continue

            is_explicit_end = _is_explicit_ending(pages, ename, is_monster)

            # 2. Monsters
            if is_monster:
                enemy_id = int(mm.group(1)) if mm else None
                if enemy_id is None:
                    for c in all_cmds:
                        if c.code == 122 and len(c.parameters) >= 5 and c.parameters[:4] == [4, 4, 0, 0]:
                            enemy_id = c.parameters[4]
                            break
                if enemy_id is None or enemy_id <= 0 or enemy_id >= len(enemies) or enemies[enemy_id] is None:
                    audit["unhandled_events"] += 1
                    continue
                en = enemies[enemy_id]
                ov = init_info["enemy_overrides"].get(enemy_id, {})
                maxhp = int(ov.get("maxhp", getattr(en, "maxhp", 1)))
                atk = int(ov.get("atk", getattr(en, "atk", 0)))
                pdef = int(ov.get("pdef", getattr(en, "pdef", 0)))
                exp = int(ov.get("exp", getattr(en, "exp", 0)))
                eva = int(ov.get("eva", getattr(en, "eva", 1)))
                ranks = getattr(getattr(en, "element_ranks", None), "values", ()) or ()

                def _has_trait(trait_name):
                    ei = elem_idx.get(trait_name)
                    return ei is not None and ei < len(ranks) and ranks[ei] == 1

                disp = string(getattr(en, "name", "")).strip()
                trait_codes = set()
                if named_traits:
                    # Enemy_property calls Ruby's to_i on only the first two fields after the name.
                    for field in disp.split(":", 3)[1:3]:
                        if code := re.match(r"\s*[+-]?[0-9]+(?:_[0-9]+)*", field):
                            val_code = int(code[0])
                            if val_code:
                                trait_codes.add(val_code)
                                if val_code not in named_traits:
                                    unmodeled_named_traits[val_code] += 1
                has_solid = (8 in trait_codes) if 8 in named_traits else _has_trait("坚固")
                has_first = (16 in trait_codes) if 16 in named_traits else _has_trait("先攻")
                has_magic = (64 in trait_codes) if 64 in named_traits else _has_trait("魔攻")
                has_multi = (128 in trait_codes) if 128 in named_traits else _has_trait("连击")
                has_break_armor = 512 in named_traits and 512 in trait_codes
                counter_variant = named_traits.get(9900) if 9900 in trait_codes else None
                has_purge = 9920 in named_traits and 9920 in trait_codes
                first = first_val if has_first else 0
                magic = magic_ratio_val if has_magic else 0
                hits = max(eva, 1) if has_multi else 1
                solid = solid_gap_val if has_solid else 0
                gold = int(ov.get("gold", getattr(en, "gold", 0)))
                break_armor = break_armor_val if has_break_armor else 0
                counter_mode = (
                    1 if counter_variant == "counter_per_turn"
                    else (2 if counter_variant == "counter_add_atk" else 0)
                )
                counter_ratio = counter_ratio_val if counter_mode else 0
                purge_ratio = purge_ratio_val if has_purge else 0
                if break_armor or counter_mode or purge_ratio:
                    extra = (break_armor, counter_ratio, counter_mode, purge_ratio)
                    val = (maxhp, atk, pdef, exp, first, magic, hits, solid, gold, extra)
                else:
                    val = (maxhp, atk, pdef, exp, first, magic, hits, solid, gold)

                ev_ir = EventIR(eid, pos, "monster", val, ename, display_name=disp or ename)
                ev_idx = len(events)
                events.append(ev_ir)
                occupied_coords.add(pos)
                cells.add(pos)
                all_monsters.append((floor_order, ev_idx, ev_ir))
                if is_explicit_end:
                    explicit_boss_monsters.append((floor_order, ev_idx, ev_ir))
                inc_by_var = {}
                for pg in pages:
                    page_inc = {}
                    for c in getattr(pg, "list", ()) or ():
                        if c.code == 122 and len(c.parameters) >= 5:
                            v0, v1, op, src, val_c = (
                                int(c.parameters[0]),
                                int(c.parameters[1]),
                                int(c.parameters[2]),
                                int(c.parameters[3]),
                                int(c.parameters[4]),
                            )
                            for vid in range(v0, v1 + 1):
                                if vid > 20:
                                    if v0 == v1 and op == 1 and src == 0 and val_c > 0:
                                        page_inc[vid] = page_inc.get(vid, 0) + val_c
                                    else:
                                        impure_vars.add(vid)
                    for vid, amt in page_inc.items():
                        if vid in inc_by_var:
                            impure_vars.add(vid)
                        else:
                            inc_by_var[vid] = amt
                for vid, amt in inc_by_var.items():
                    if vid not in impure_vars:
                        monster_var_incs[vid].append((pos, amt))
                continue

            # 3. Non-monster explicit ending / goal
            if is_explicit_end:
                requires_full = any(
                    c.code == 122 and len(c.parameters) >= 6 and c.parameters[2] == 0 and c.parameters[3] == 4 and c.parameters[4] == 1 and c.parameters[5] == 1
                    for c in all_cmds
                )
                ev_ir = EventIR(eid, pos, "goal", requires_full, ename, display_name=ename)
                ev_idx = len(events)
                events.append(ev_ir)
                occupied_coords.add(pos)
                cells.add(pos)
                explicit_goals.append((floor_order, ev_idx, ev_ir, requires_full))
                continue

            item_grants = [
                grant for page in pages for grant in _item_grants(page.list, init_info["ce11_mode"])
            ]
            equip_grants = sum(kind in ("weapon", "armor") for kind, _, _ in item_grants)
            is_shop_like = (14 in ce_calls) or (302 in codes_present) or (125 in codes_present and 102 in codes_present)
            exp_purchase = any(
                (c.code == 315 and len(c.parameters) >= 2 and c.parameters[1] == 1)
                or (c.code in (355, 655) and c.parameters and re.search(r"\.exp\s*-=", string(c.parameters[0])))
                or (c.code == 111 and len(c.parameters) == 2 and c.parameters[0] == 12
                    and EXP_MIN_RE.fullmatch(string(c.parameters[1]).strip()))
                for c in all_cmds
            )
            if (
                equip_grants
                and not is_shop_like
                and not exp_purchase
                and ename not in DOOR_COLOR_MAP
                and not any(kw in ename for kw in OBSTACLE_KEYWORDS)
                and not any(
                    iid in PASSIVE_ITEM_IDS or any(kw in init_info["item_names"].get(iid, "") for kw in PASSIVE_ITEM_KEYWORDS)
                    for kind, iid, _ in item_grants if kind == "item"
                )
                and all(
                    _is_template_arg_var(c) or _presentation_command(c)
                    or c.code == 214 or (c.code == 117 and c.parameters in ([11], [13]))
                    for c in all_cmds
                )
            ):
                parsed_eqs = [
                    _parse_equip_item(kind, iid, weapons, armors, weapon_set, armor_set)
                    for kind, iid, _ in item_grants
                    if kind in ("weapon", "armor")
                ]
                nonzero_eqs = [pe for pe in parsed_eqs if pe is not None and (pe[1] or pe[2] or pe[3])]
                if all(pe is not None for pe in parsed_eqs) and len(nonzero_eqs) == 1:
                    raw_slot, ea, ed, ew, disp = nonzero_eqs[0]
                    candidate_equips.append((eid, pos, ename, disp, raw_slot, ea, ed, ew))
                else:
                    audit["ignored_equip_items"] += equip_grants
                cells.add(pos)
                continue
            audit["ignored_equip_items"] += equip_grants

            # EXP purchases must be claimed before the pickup parsers inspect their rewards.
            if exp_purchase:
                shop = _parse_exp_shop(pages, flat_levels, actor_selectors, eid, pos, ename)
                occupied_coords.add(pos)
                blocked_npc_cells.add(pos)
                if shop is None:
                    audit["ignored_shops"] += 1
                else:
                    shops.append(shop)
                    has_mdef_gem |= any(option.ward > 0 for option in shop.options)
                    audit["shops_parsed"] += 1
                    audit["exp_shops_parsed"] += 1
                continue

            # 4. Gems / stat upgrades (CE 3 or direct 317)
            if (3 in ce_calls) or (317 in codes_present) or ("宝石" in ename):
                stat_pairs = []
                v11_vals = [
                    c.parameters[4]
                    for c in all_cmds
                    if c.code == 122 and len(c.parameters) >= 5 and c.parameters[:4] == [11, 11, 0, 0]
                ]
                if v11_vals and (3 in ce_calls):
                    if any(k >= 201 for k in v11_vals):
                        points = _level_pickup(pages, v11_vals, lp_gain, audit)
                        if points:
                            events.append(EventIR(eid, pos, "lp", points, ename))
                            occupied_coords.add(pos)
                            cells.add(pos)
                            has_lp_pickup = True
                            continue
                    for k in v11_vals:
                        if k >= 201:
                            continue
                        if k in stat_table:
                            stat_pairs.append(stat_table[k])
                        else:
                            sc = 2 if k <= 50 else (3 if k <= 100 else (5 if k <= 200 else 0))
                            if sc:
                                var_k = 65 if sc == 2 else (66 if sc == 3 else 67)
                                stat_pairs.append((sc, int(vars_init.get(var_k, 1))))
                else:
                    # Direct 317 change parameters (skip gold-conditional shops!)
                    if 102 not in codes_present and 125 not in codes_present:
                        for c in all_cmds:
                            if c.code == 317 and len(c.parameters) >= 5 and c.parameters[2] == 0 and c.parameters[3] == 0:
                                sc, gain = c.parameters[1], c.parameters[4]
                                if sc in (2, 3, 5) and gain != 0:
                                    stat_pairs.append((sc, gain))
                if stat_pairs:
                    if any(sc == 5 for sc, _ in stat_pairs):
                        has_mdef_gem = True
                    val = stat_pairs[0] if len(stat_pairs) == 1 else tuple(stat_pairs)
                    events.append(EventIR(eid, pos, "stat", val, ename))
                    occupied_coords.add(pos)
                    cells.add(pos)
                    continue

            # 5. Potions (CE 2 or direct 311)
            if (2 in ce_calls) or (311 in codes_present) or ("血瓶" in ename):
                total_hp = 0
                v9_vals = [
                    c.parameters[4]
                    for c in all_cmds
                    if c.code == 122 and len(c.parameters) >= 5 and c.parameters[:4] == [9, 9, 0, 0]
                ]
                v10_vals = [
                    c.parameters[4]
                    for c in all_cmds
                    if c.code == 122 and len(c.parameters) >= 5 and c.parameters[:4] == [10, 10, 0, 0]
                ]
                if v9_vals and (2 in ce_calls):
                    for k in v9_vals:
                        total_hp += hp_table.get(k, 0)
                elif v10_vals and (2 in ce_calls):
                    total_hp += sum(v10_vals)
                elif 102 not in codes_present and 125 not in codes_present:
                    local_consts = {}
                    for c in all_cmds:
                        p = c.parameters
                        if c.code == 122 and len(p) >= 5:
                            v0, v1, op, src, val = p[:5]
                            if v0 == v1 and op == 0 and src == 0:
                                local_consts[v0] = int(val)
                            else:
                                for vid in range(v0, v1 + 1):
                                    local_consts.pop(vid, None)
                        elif c.code in (402, 411, 412):
                            local_consts.clear()
                        elif c.code == 311 and len(p) >= 4 and p[1] == 0:
                            if p[2] == 0:
                                total_hp += p[3]
                            elif p[2] == 1 and p[3] in local_consts:
                                total_hp += local_consts[p[3]]
                if total_hp > 0:
                    events.append(EventIR(eid, pos, "hp", total_hp, ename))
                    occupied_coords.add(pos)
                    cells.add(pos)
                    continue

            # 5.5 Shops (CE 14 quadratic, 102+125 fixed/linear, RMXP 302 key shop, or custom CE gold shop)
            custom_shop_ces = [
                cid for cid in sorted(ce_calls)
                if cid > 17 and cid < len(ce_list) and ce_list[cid] is not None
                and not (codes_present & {101, 102, 111, 125, 126, 311, 317})
            ]
            if (14 in ce_calls) or (302 in codes_present) or (102 in codes_present and 125 in codes_present) or custom_shop_ces:
                parsed_shop = None
                if 14 in ce_calls and ce14_spec is not None:
                    fl_num = _extract_floor_number(mname)
                    parsed_shop = _build_ce14_shop(ce14_spec, fl_num, vars_init, _get_counter, eid, pos, ename)
                if parsed_shop is None and (102 in codes_present and 125 in codes_present):
                    res = _parse_hand_gold_shop(pages, vars_init, init_info, _get_counter, eid, pos, ename, ce4_key_map=ce4_key_map)
                    if res is not None:
                        parsed_shop, shop_has_mdef = res
                        if shop_has_mdef:
                            has_mdef_gem = True
                    elif 111 in codes_present:
                        candidate_switch_shops.append((pages, eid, pos, ename))
                if parsed_shop is None and (302 in codes_present):
                    res302 = _parse_rmxp_302_shop(all_cmds, init_info, ce4_key_map, ce9_effects, eid, pos, ename)
                    if res302 is not None:
                        parsed_shop, shop_has_mdef = res302
                        if shop_has_mdef:
                            has_mdef_gem = True
                if parsed_shop is None and custom_shop_ces:
                    for cid in custom_shop_ces:
                        ce_cmds = getattr(ce_list[cid], "list", ()) or ()
                        ce_codes = {c.code for c in ce_cmds if c.code}
                        if 102 in ce_codes and 125 in ce_codes:
                            res_ce = _parse_hand_gold_shop(
                                [SimpleNamespace(list=ce_cmds, condition=pg0.condition)],
                                vars_init, init_info, _get_counter, eid, pos, ename, ce4_key_map=ce4_key_map,
                            )
                            if res_ce is not None:
                                parsed_shop, shop_has_mdef = res_ce
                                if shop_has_mdef:
                                    has_mdef_gem = True
                                break
                if parsed_shop is not None:
                    is_remote_hotkey = (
                        getattr(pg0, "trigger", 0) == 4
                        and any(c.code == 111 and c.parameters and c.parameters[0] == 11 for c in cmds0)
                    )
                    if is_remote_hotkey:
                        sig = (parsed_shop.currency, parsed_shop.pricing, parsed_shop.counter_id, parsed_shop.options)
                        if sig not in seen_remote_shops:
                            seen_remote_shops.add(sig)
                            shops.append(ShopIR(
                                id=parsed_shop.id,
                                at=parsed_shop.at,
                                name=parsed_shop.name,
                                currency=parsed_shop.currency,
                                pricing=parsed_shop.pricing,
                                counter_id=parsed_shop.counter_id,
                                options=parsed_shop.options,
                                remote=True,
                            ))
                            audit["shops_parsed"] += 1
                        continue
                    shops.append(parsed_shop)
                    occupied_coords.add(pos)
                    blocked_npc_cells.add(pos)
                    audit["shops_parsed"] += 1
                    continue

            # 6. Keys (CE 11 or 126 or standard key name) and passive utility pickups
            granted_keys = []
            non_key_items = []
            for kind, iid, qty in item_grants:
                if kind != "item":
                    continue
                c_i = _item_key_color(iid, init_info["item_names"], ce4_key_map)
                if c_i is not None:
                    granted_keys.append((c_i, qty))
                else:
                    non_key_items.append((iid, init_info["item_names"].get(iid, "")))
            if granted_keys:
                key_totals = {}
                for c_idx, qty in granted_keys:
                    key_totals[c_idx] = key_totals.get(c_idx, 0) + qty
                key_val = next(iter(key_totals.items())) if len(key_totals) == 1 else tuple(sorted(key_totals.items()))
                events.append(EventIR(eid, pos, "key", key_val, ename))
                occupied_coords.add(pos)
                cells.add(pos)
                continue
            if 11 not in ce_calls and ename in KEY_COLOR_MAP:
                events.append(EventIR(eid, pos, "key", (KEY_COLOR_MAP[ename], 1), ename))
                occupied_coords.add(pos)
                cells.add(pos)
                continue
            is_shop_like = (14 in ce_calls) or (302 in codes_present) or (125 in codes_present and 102 in codes_present)
            if (
                not is_shop_like
                and any(
                    iid in PASSIVE_ITEM_IDS or any(kw in iname for kw in PASSIVE_ITEM_KEYWORDS)
                    for iid, iname in non_key_items
                )
            ):
                audit["ignored_passive_items"] += 1
                cells.add(pos)
                continue

            # 7. Doors (name or CE 4 V[5])
            if ename in DOOR_COLOR_MAP:
                events.append(EventIR(eid, pos, "door", DOOR_COLOR_MAP[ename], ename))
                occupied_coords.add(pos)
                cells.add(pos)
                continue
            if 4 in ce_calls:
                v5_vals = [
                    c.parameters[4]
                    for c in all_cmds
                    if c.code == 122 and len(c.parameters) >= 5 and c.parameters[:4] == [5, 5, 0, 0]
                ]
                if v5_vals and 1 <= v5_vals[0] <= 4:
                    events.append(EventIR(eid, pos, "door", v5_vals[0] - 1, ename))
                    occupied_coords.add(pos)
                    cells.add(pos)
                    continue
                if _is_ce4_free_dark_wall(
                    pages,
                    ename,
                    v5_vals,
                    ce4_has_free_zero,
                    ce4_resets_v5_zero,
                    ce4_nonzero_names,
                    vars_init,
                ):
                    occupied_coords.add(pos)
                    cells.add(pos)
                    audit["pure_dark_walls_opened"] += 1
                    continue

            # 7.5 Loose map gold pickups
            if (125 in codes_present) and (14 not in ce_calls) and (302 not in codes_present) and (102 not in codes_present):
                gold_amt = sum(
                    int(c.parameters[2])
                    for c in all_cmds
                    if c.code == 125 and len(c.parameters) >= 3 and c.parameters[0] == 0 and c.parameters[1] == 0
                )
                if gold_amt > 0:
                    events.append(EventIR(eid, pos, "gold", gold_amt, ename))
                    occupied_coords.add(pos)
                    cells.add(pos)
                    audit["gold_pickups"] += 1
                    continue

            is_dark = 15 in ce_calls or any(kw in ename for kw in OBSTACLE_KEYWORDS)
            if is_dark and 15 not in ce_calls and _is_cosmetic_dark_wall(pages):
                occupied_coords.add(pos)
                cells.add(pos)
                audit["pure_dark_walls_opened"] += 1
                continue

            vg_spec = _var_gate_spec(
                pages,
                ename,
                ce4_has_free_zero,
                ce4_resets_v5_zero,
                ce4_nonzero_names,
                vars_init,
            )
            if vg_spec is not None:
                candidate_var_gates.append((eid, pos, ename, vg_spec[0], vg_spec[1], vg_spec[2]))
            else:
                sg_spec = _switch_gate_spec(
                    pages,
                    ename,
                    ce4_has_free_zero,
                    ce4_resets_v5_zero,
                    ce4_nonzero_names,
                    vars_init,
                    sw_state,
                )
                if sg_spec is not None:
                    candidate_switch_gates.append((eid, pos, ename, sg_spec))

            # 8. Remaining ignored shops/NPCs/decorations: remove permanently blocking tiles from cells
            is_shop = is_shop_like or ("商店" in ename)
            if is_shop:
                audit["ignored_shops"] += 1
            elif ename == "npc" or (101 in codes_present and not codes_present - {101, 401, 108, 408, 121, 111, 115, 411, 412, 250, 106, 123, 117}):
                audit["ignored_npcs"] += 1
            else:
                audit["unhandled_events"] += 1

            sel_cmds0 = _extract_cmds_selected_branch(cmds0)
            has_real_guard = any(
                (c.code == 111 and c.parameters and c.parameters[0] in (1, 7, 8, 12))
                or (c.code == 125 and c.parameters and c.parameters[0] == 1)
                or c.code == 102
                for c in all_cmds
            )
            has_command_gate = any(
                (c.code == 111 and c.parameters and c.parameters[0] in (1, 7, 8, 12))
                or (c.code == 121 and not _standard_switch_command(c))
                or (c.code == 122 and not _is_template_arg_var(c))
                or (c.code == 125 and c.parameters and c.parameters[0] == 1)
                for c in all_cmds
            )
            has_vanish_cmd = any(
                (c.code == 214)
                or (c.code == 117 and c.parameters == [13])
                or (c.code == 123 and len(c.parameters) >= 2 and c.parameters[1] == 0)
                for c in sel_cmds0
            )
            has_page_gate = any(_has_page_gate(page) for page in pages)
            has_gate = has_command_gate or has_page_gate
            is_autorun_cutscene = (
                not (is_shop or is_dark or has_command_gate)
                and len(pages) >= 2
                and getattr(pg0, "trigger", 0) == 3
                and not pg0.condition.variable_valid
                and _blank_final_page(pages)
                and not _has_page_gate(pages[-1])
                and any(_clears_final_page(c, pages) for c in sel_cmds0)
            )
            is_uncond_vanish_npc = (
                not (is_shop or is_dark or has_real_guard or has_page_gate)
                and (
                    has_vanish_cmd
                    or (
                        _blank_final_page(pages)
                        and all(
                            any(
                                c.code == 214
                                or (c.code == 117 and c.parameters == [13])
                                or (c.code == 123 and len(c.parameters) >= 2 and c.parameters[1] == 0)
                                for c in (getattr(pg, "list", ()) or ())
                            )
                            for pg in pages[:-1]
                        )
                    )
                )
            )
            is_vanishing = is_autorun_cutscene or is_uncond_vanish_npc or (
                not (is_shop or is_dark or has_gate)
                and (has_vanish_cmd or _blank_final_page(pages))
            )
            if uncond_sw_on and not (is_shop or is_dark or has_real_guard or has_page_gate):
                switch_npc_candidates[pos] = (eid, ename)
            if not is_vanishing and any(_has_graphic(page) and not page.through for page in pages):
                blocked_npc_cells.add(pos)

    event_prereqs = {}
    var_gate_maps_by_vid = defaultdict(set)
    for _, pos, _, vid, _, _ in candidate_var_gates:
        var_gate_maps_by_vid[vid].add(pos[0])

    for eid, pos, ename, vid, kval, resets_self in candidate_var_gates:
        if pos in occupied_coords or vid in impure_vars:
            continue
        incs = monster_var_incs.get(vid, ())
        init_v = int(vars_init.get(vid, 0))
        req_incs = None
        if incs and init_v < kval and init_v + sum(d for _, d in incs) == kval:
            req_incs = incs
        else:
            map_incs = [item for item in incs if item[0][0] == pos[0]]
            other_map_gates = var_gate_maps_by_vid[vid] - {pos[0]}
            if map_incs and init_v == 0 and sum(d for _, d in map_incs) == kval and (resets_self or not other_map_gates):
                req_incs = map_incs
        if not req_incs:
            continue
        req_positions = tuple(dict.fromkeys(mpos for mpos, _ in req_incs))
        if not all(mpos in occupied_coords for mpos in req_positions):
            continue
        events.append(EventIR(eid, pos, "talk", None, ename))
        occupied_coords.add(pos)
        blocked_npc_cells.discard(pos)
        cells.add(pos)
        event_prereqs[pos] = req_positions
        audit["var_gates_parsed"] += 1

    ev_kind_by_pos = {ev.at: (ev.id, ev.kind) for ev in events}
    switch_setters_on = defaultdict(list)
    for eid, pos, uncond_sw_on in raw_switch_on_events:
        ev_match = ev_kind_by_pos.get(pos)
        if ev_match is not None and ev_match[0] == eid and ev_match[1] in (
            "monster", "door", "stat", "hp", "key", "gold", "lp", "equip",
        ):
            for sw in uncond_sw_on:
                switch_setters_on[sw].append(pos)
        elif pos not in occupied_coords and pos in switch_npc_candidates:
            for sw in uncond_sw_on:
                switch_setters_on[sw].append(pos)
        else:
            impure_switches.update(uncond_sw_on)

    activatable_switches = {sw for sw, val in sw_state.items() if val} | set(switch_setters_on)
    if activatable_switches and candidate_switch_shops:
        for s_pages, s_eid, s_pos, s_ename in candidate_switch_shops:
            if s_pos in occupied_coords:
                continue
            res_sw = _parse_hand_gold_shop(
                s_pages, vars_init, init_info, _get_counter, s_eid, s_pos, s_ename,
                ce4_key_map=ce4_key_map, allowed_on_switches=activatable_switches,
            )
            if res_sw is not None:
                parsed_sw_shop, sw_has_mdef = res_sw
                if sw_has_mdef:
                    has_mdef_gem = True
                shops.append(parsed_sw_shop)
                occupied_coords.add(s_pos)
                blocked_npc_cells.add(s_pos)
                audit["shops_parsed"] += 1

    for eid, pos, ename, req_switches in candidate_switch_gates:
        if pos in occupied_coords:
            continue
        if any(
            sw in impure_switches
            or sw_state.get(sw, False)
            or len(dict.fromkeys(switch_setters_on.get(sw, ()))) != 1
            for sw in req_switches
        ):
            continue
        req_positions = tuple(dict.fromkeys(switch_setters_on[sw][0] for sw in req_switches))
        if not all(mpos in occupied_coords or mpos in switch_npc_candidates for mpos in req_positions):
            continue
        for mpos in req_positions:
            if mpos not in occupied_coords:
                npc_eid, npc_ename = switch_npc_candidates[mpos]
                events.append(EventIR(npc_eid, mpos, "talk", None, npc_ename))
                occupied_coords.add(mpos)
                blocked_npc_cells.discard(mpos)
                cells.add(mpos)
        events.append(EventIR(eid, pos, "talk", None, ename))
        occupied_coords.add(pos)
        blocked_npc_cells.discard(pos)
        cells.add(pos)
        event_prereqs[pos] = req_positions
        audit["switch_gates_parsed"] += 1

    init_slot_stats = {}
    for raw_slot, (kind, iid) in init_equip_ids.items():
        parsed_init = _parse_equip_item(kind, iid, weapons, armors, weapon_set, armor_set)
        if parsed_init is not None:
            init_slot_stats[parsed_init[0]] = parsed_init[1:4]

    equips_by_slot = defaultdict(list)
    for item in candidate_equips:
        equips_by_slot[item[4]].append(item)

    init_equip_list = []
    init_eq_atk = init_eq_def = init_eq_ward = 0
    for raw_slot in sorted(equips_by_slot):
        slot_items = equips_by_slot[raw_slot]
        stats_seq = [it[5:8] for it in slot_items]
        init_st = init_slot_stats.get(raw_slot, (0, 0, 0))
        if any(init_st):
            stats_seq.append(init_st)
        uniq_stats = list(dict.fromkeys(stats_seq))
        is_monotone = all(
            all(x <= y for x, y in zip(a, b)) or all(x >= y for x, y in zip(a, b))
            for i, a in enumerate(uniq_stats)
            for b in uniq_stats[i + 1:]
        )
        if not is_monotone:
            audit["ignored_equip_items"] += len(slot_items)
            continue
        slot_idx = len(init_equip_list)
        init_equip_list.append(init_st)
        init_eq_atk += init_st[0]
        init_eq_def += init_st[1]
        init_eq_ward += init_st[2]
        for eid, pos, ename, disp, _, ea, ed, ew in slot_items:
            events.append(EventIR(eid, pos, "equip", (slot_idx, ea, ed, ew), ename, display_name=disp))
            occupied_coords.add(pos)
            cells.add(pos)
            if ew > 0:
                has_mdef_gem = True
            audit["equip_items_parsed"] += 1
    init_equips_tuple = tuple(init_equip_list)

    start_at = init_info["start_at"]
    cells -= (blocked_npc_cells - {start_at})
    cells.add(start_at)
    for src, dst in portals.items():
        cells.add(src)
        cells.add(dst)

    if not all_monsters and not explicit_goals:
        raise UnsupportedTowerError(f"No monsters or goal events extracted from {game_dir}")

    # Resolve boss/goal and objective mode
    resolved_objective = objective
    if explicit_boss_monsters:
        _, _, boss_ev = max(
            explicit_boss_monsters,
            key=lambda item: (item[0], item[2].value[0] * max(item[2].value[1], 1)),
        )
        boss_at = boss_ev.at
        audit["goal_source"] = "explicit_boss"
        if resolved_objective == "auto":
            resolved_objective = "reach_goal"
    elif explicit_goals:
        # Prefer goal requiring full_clear or located on highest floor
        _, _, goal_ev, req_full = max(explicit_goals, key=lambda item: (1 if item[3] else 0, item[0]))
        boss_at = goal_ev.at
        audit["goal_source"] = "explicit_goal"
        if resolved_objective == "auto":
            resolved_objective = "full_clear" if req_full else "reach_goal"
    else:
        named_bosses = [
            item for item in all_monsters
            if any(kw in item[2].display_name for kw in BOSS_NAME_KEYWORDS)
        ]
        if named_bosses:
            _, _, boss_ev = max(
                named_bosses,
                key=lambda item: (item[0], item[2].value[0] * max(item[2].value[1], 1)),
            )
            boss_at = boss_ev.at
            audit["goal_source"] = "boss_name"
        else:
            top_floor = max(item[0] for item in all_monsters)
            top_monsters = [item for item in all_monsters if item[0] == top_floor]
            _, _, boss_ev = max(
                top_monsters,
                key=lambda item: (item[2].value[0] * max(item[2].value[1], 1), item[1]),
            )
            boss_at = boss_ev.at
            audit["goal_source"] = "strongest_top_floor"
        if resolved_objective == "auto":
            resolved_objective = "reach_goal"

    audit["resolved_objective"] = resolved_objective
    audit["unmodeled_named_traits"] = dict(sorted(unmodeled_named_traits.items()))
    if audit["ignored_equip_items"]:
        audit["ignored_equip_reason"] = "manual_equip_slot"

    # Determine effective ward usage (Switch[19] in 7630)
    if 19 in sw_state:
        use_ward = sw_state[19]
    else:
        use_ward = (init_info["actor_stats"].get("int", 0) + init_eq_ward) > 0 or has_mdef_gem

    init_lp = _initial_level_points(vars_init, sw_state, flat_levels, lp_options)
    if has_lp_pickup or init_lp > 0:
        shops.append(ShopIR(0, (0, 0, 0), "属性加点", "lp", ("fixed",), -1, lp_options, remote=True))
        audit["shops_parsed"] += 1

    a_stats = init_info["actor_stats"]
    init_hp = max(a_stats.get("hp", 100), 1)
    init_atk = a_stats.get("str", 10) + init_eq_atk
    init_def = a_stats.get("dex", 10) + init_eq_def
    init_ward = (a_stats.get("int", 0) + init_eq_ward) if use_ward else 0
    if shops or audit["tolls_parsed"] or audit["equip_items_parsed"]:
        initial = IRState(
            at=start_at,
            hp=init_hp,
            attack=init_atk,
            defense=init_def,
            ward=init_ward,
            xp=0,
            rank=0,
            keys=init_info["start_keys"],
            done=0,
            gold=init_info["start_gold"],
            shop_counts=tuple(init_shop_counts),
            lp=init_lp,
            equips=tuple((eq[0], eq[1], eq[2] if use_ward else 0) for eq in init_equips_tuple),
        )
    else:
        initial = State(
            at=start_at,
            hp=init_hp,
            attack=init_atk,
            defense=init_def,
            ward=init_ward,
            xp=0,
            rank=0,
            keys=init_info["start_keys"],
            done=0,
        )
    exit_at = (-1, -1, -1)

    ir = StaticTowerIR(
        name=root_path.name,
        cells=cells,
        portals=portals,
        events=events,
        initial=initial,
        boss_at=boss_at,
        exit_at=exit_at,
        objective=resolved_objective,
        growth=(),
        difficulty="hard",
        use_ward=use_ward,
        gate_at=None,
        sentry_events=frozenset(),
        key_names=("黄", "蓝", "红", "绿"),
        shops=shops,
        metadata={"source": str(game_dir), "audit": audit},
        event_prereqs=event_prereqs,
    )
    return ir, audit

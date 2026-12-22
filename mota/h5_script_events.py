"""General Fail-Closed AST/Action compilers for deterministic H5 mota-js script events."""
import math
import re

_COSMETIC_ACTION_TYPES = frozenset({
    "text",
    "comment",
    "sleep",
    "playSound",
    "stopSound",
    "playBgm",
    "pauseBgm",
    "resumeBgm",
    "setText",
    "showImage",
    "hideImage",
    "moveImage",
    "animate",
    "tip",
    "setCurtain",
    "screenFlash",
    "waitAsync",
    "setBgFgBlock",
    "vibrate",
    "setVolume",
    "setWeather",
})

_FORBIDDEN_JS_TOKENS = re.compile(
    r"\b(?:setStatus|addStatus|setItem|addItem|removeItem|useItem|setBlock|hideBlock|showBlock|"
    r"openDoor|closeDoor|changeFloor|battle|doAction|insertAction|trigger|win|lose|restart|"
    r"setHeroLoc|moveHero|moveBlock|setEnemy|getEnemy|eval|Function|Math\.random)\b"
)

_ALLOWED_UI_CORE_PROPS = frozenset({
    "isReplaying",
    "domStyle",
    "canvas",
    "clearMap",
    "drawImage",
    "drawMap",
    "fillText",
    "strokeRect",
    "fillRect",
    "updateStatusBar",
    "drawTip",
    "playSound",
    "material",
    "getHeroLoc",
    "getFlag",
    "addFlag",
    "status",
    "ui",
    "dymaps",
    "animate",
    "maps",
    "drawBlock",
    "fillBoldText",
    "setAlpha",
    "setFont",
    "setFillStyle",
    "setStrokeStyle",
    "setLineWidth",
    "setTextAlign",
    "floors",
    "calValue",
    "statusBar",
})

_STEP_DELTAS = {
    "up": (0, -1),
    "down": (0, 1),
    "left": (-1, 0),
    "right": (1, 0),
    "leftup": (-1, -1),
    "rightup": (1, -1),
    "leftdown": (-1, 1),
    "rightdown": (1, 1),
}

_KEY_ITEM_MAP = {
    "yellowKey": 0,
    "blueKey": 1,
    "redKey": 2,
    "greenKey": 3,
}


def strip_js_comments(src):
    """Remove // and /* */ comments while preserving string/template literals."""
    out = []
    i = 0
    n = len(src)
    in_quote = None
    while i < n:
        ch = src[i]
        if in_quote:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(src[i + 1])
                i += 2
                continue
            if ch == in_quote:
                in_quote = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            in_quote = ch
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and src[i + 1] == "/":
            i += 2
            while i < n and src[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and src[i + 1] == "*":
            i += 2
            while i + 1 < n and not (src[i] == "*" and src[i + 1] == "/"):
                i += 1
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def is_pure_ui_function(js_src):
    """Return (ok, telemetry_flag_patterns) if js_src only performs pure UI/drawing/telemetry."""
    if not isinstance(js_src, str) or not js_src.strip():
        return False, set()
    code = strip_js_comments(js_src).strip()
    if _FORBIDDEN_JS_TOKENS.search(code):
        return False, set()
    # Reject any reference to hero/flags/items (prevents aliasing e.g. var h = core.status.hero; h.atk += 999)
    if re.search(r"\b(?:hero|flags|items)\b", code):
        return False, set()
    # Reject computed bracket indexing on core/status (prevents core['addItem'] or core.status['hero'])
    if re.search(r"\b(?:core|status)\s*\[", code):
        return False, set()
    # Restrict core.status.* reads strictly to known read-only UI/map metadata fields (never bare core.status alias)
    if re.search(r"\bcore\.status\b(?!\.(?:floorId|thisMap|played|event|heroCenter|automaticRoute)\b)", code):
        return False, set()
    if re.search(r"\bcore\.setFlag\s*\(", code):
        return False, set()
    for m in re.finditer(r"\bcore\.([A-Za-z_$][\w$]*)", code):
        prop = m.group(1)
        if prop not in _ALLOWED_UI_CORE_PROPS:
            return False, set()
    # Collect any core.addFlag(...) telemetry patterns so caller can verify unread
    telemetry = set()
    for m in re.finditer(r"\bcore\.addFlag\s*\(\s*([`'\"])(.*?)\1\s*,", code):
        raw_name = m.group(2)
        # Strip ${...} interpolation to extract static suffix/token for unread check
        static_part = re.sub(r"\$\{[^}]*\}", "", raw_name).strip()
        if not static_part:
            return False, set()
        telemetry.add(static_part)
    return True, telemetry


def _is_pure_leave_choice(choice):
    """Return True if a choices entry is a pure no-op / cancel / leave option with zero gameplay effects."""
    if not isinstance(choice, dict):
        return False
    c_acts = [a for a in _normalize_action_list(choice.get("action")) if not _is_cosmetic_action(a)]
    for ca in c_acts:
        if isinstance(ca, dict) and ca.get("type") in ("exit", "break"):
            continue
        return False
    return True


def is_valid_fly_can_use(js_src):
    """Return True if fly.canUseItemEffect is standard true, nearStair, or canMoveDirectly."""
    if not isinstance(js_src, str):
        return False
    code = strip_js_comments(js_src).strip()
    if re.fullmatch(r"(?:return\s+)?true\s*;?", code):
        return True
    if re.fullmatch(r"(?:return\s+)?core\.nearStair\(\)\s*;?", code):
        return True
    if _FORBIDDEN_JS_TOKENS.search(code):
        return False
    if re.search(r"\bhero\b", code):
        return False
    if re.search(r"\b(?:core|status)\s*\[", code):
        return False
    if re.search(r"\bcore\.status(?!\.(?:maps|floorId|thisMap|played)\b)", code):
        return False
    if re.search(r"[+\-*/%]=", code):
        return False
    if "core.nearStair()" not in code and "core.canMoveDirectly" not in code and "canFlyFrom" not in code and "canFlyTo" not in code:
        return False
    allowed = {
        "nearStair", "status", "floors", "canMoveDirectly", "flags",
        "getFlag", "drawTip", "material", "maps", "utils",
    }
    for m in re.finditer(r"\bcore\.([A-Za-z_$][\w$]*)", code):
        if m.group(1) not in allowed:
            return False
    return True


def _is_pure_ui_actions(actions, self_common_name=None):
    """Return True if an action list only performs UI/text/choices/cosmetic actions."""
    for a in _normalize_action_list(actions):
        if _is_cosmetic_action(a):
            continue
        if not isinstance(a, dict):
            return False
        t = a.get("type")
        if t == "function":
            ok, _ = is_pure_ui_function(a.get("function", ""))
            if not ok:
                return False
            continue
        if t == "choices":
            for ch in a.get("choices") or ():
                if not isinstance(ch, dict) or not _is_pure_ui_actions(ch.get("action"), self_common_name):
                    return False
            continue
        if t == "if":
            if not _is_pure_ui_actions(a.get("true"), self_common_name) or not _is_pure_ui_actions(a.get("false"), self_common_name):
                return False
            continue
        if t == "while":
            if not _is_pure_ui_actions(a.get("data"), self_common_name):
                return False
            continue
        if t == "insert" and self_common_name and a.get("name") == self_common_name:
            continue
        if t == "setValue" and isinstance(a.get("name"), str) and a["name"].startswith("flag:"):
            # Only allow simple integer/string UI state assignments (e.g. notebook pagination flag)
            val_s = str(a.get("value", "")).strip()
            if "status:" not in val_s and "item:" not in val_s and "core." not in val_s:
                continue
        if t in ("break", "exit", "continue", "callBook", "callFly"):
            continue
        return False
    return True


def is_benign_constant_item(item, common_events=None):
    """Return True if an item dict is a pure UI/notebook constant item with no gameplay effect."""
    if not isinstance(item, dict) or item.get("cls") != "constants":
        return False
    if any(item.get(k) for k in ("useItemEvent", "equip")):
        return False
    if item.get("itemEffect") and not item.get("hideInReplay"):
        return False
    use_eff = item.get("useItemEffect")
    if use_eff is None or use_eff == "":
        return True
    if not isinstance(use_eff, str):
        return False
    ok, _ = is_pure_ui_function(use_eff)
    if ok:
        return True
    if re.fullmatch(r"\s*core\.ui\.\w+\([^;]*\)\s*;?\s*", use_eff):
        return True
    if re.fullmatch(r"\s*core\.drawTip\([^;]*\)\s*;?\s*", use_eff):
        return True
    m_ce = re.fullmatch(r"\s*core\.insertCommonEvent\(\s*(['\"])(.*?)\1\s*\)\s*;?\s*", use_eff)
    if m_ce and isinstance(common_events, dict) and m_ce.group(2) in common_events:
        return _is_pure_ui_actions(common_events[m_ce.group(2)], self_common_name=m_ce.group(2))
    return False


def _strip_outer_parens(expr):
    s = str(expr).strip()
    while s.startswith("(") and s.endswith(")"):
        depth = 0
        matched = True
        for i, ch in enumerate(s):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and i < len(s) - 1:
                    matched = False
                    break
        if matched and depth == 0:
            s = s[1:-1].strip()
        else:
            break
    return s


def _parse_int_literal(val):
    if isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, str):
        s = _strip_outer_parens(val)
        if re.fullmatch(r"-?\d+", s):
            return int(s)
    return None


def _eval_const_expr(expr, flag_env):
    """Evaluate simple integer arithmetic with flag:<name> substitutions."""
    s = str(expr).strip()
    def _sub(m):
        k = m.group(1)
        if k not in flag_env:
            raise ValueError(f"unbound flag {k}")
        return str(int(flag_env[k]))
    try:
        s2 = re.sub(r"\bflag:([\w$\u4e00-\u9fff]+)", _sub, s)
    except ValueError:
        return None
    if not re.fullmatch(r"[\d\s+\-*/()]+", s2):
        return None
    try:
        val = eval(s2, {"__builtins__": {}}, {})  # noqa: S307
    except Exception:
        return None
    if isinstance(val, (int, float)) and float(val).is_integer():
        return int(val)
    return None


def _apply_move_steps(x, y, steps):
    """Apply mota-js move/generateMove step list like ['up:3', 'right:2'] -> (nx, ny)."""
    cx, cy = int(x), int(y)
    for st in (steps or ()):
        if not isinstance(st, str):
            return None
        if ":" in st:
            d, cnt_s = st.split(":", 1)
            if not re.fullmatch(r"\d+", cnt_s.strip()):
                return None
            cnt = int(cnt_s.strip())
        else:
            d, cnt = st.strip(), 1
        delta = _STEP_DELTAS.get(d.strip().lower())
        if delta is None:
            return None
        cx += delta[0] * cnt
        cy += delta[1] * cnt
    return (cx, cy)


def _normalize_action_list(raw):
    if raw is None:
        return []
    if isinstance(raw, dict):
        if "data" in raw and isinstance(raw["data"], list):
            return list(raw["data"])
        return [raw]
    if isinstance(raw, list):
        return list(raw)
    return [raw]


def _is_cosmetic_action(act):
    if isinstance(act, str):
        return True
    if isinstance(act, dict) and act.get("type") in _COSMETIC_ACTION_TYPES:
        return True
    return False


def compile_start_first_arrive(actions, items_catalog, floor_id_to_num, where):
    """Compile deterministic starting-floor firstArrive with binary feature-toggle choices."""
    ui_flags = set()
    ui_flag_patterns = set()
    init_flag_values = {}
    start_choices = []
    initial_hidden = []
    has_fly = False

    def _handle_hide(act):
        fid = act.get("floorId")
        locs = act.get("loc")
        if locs is None:
            return False
        if isinstance(locs, list) and locs and isinstance(locs[0], int):
            locs = [locs]
        if not isinstance(locs, list):
            return False
        if fid is None:
            return False
        fnum = floor_id_to_num.get(fid)
        if fnum is None:
            return False
        for loc in locs:
            if not isinstance(loc, list) or len(loc) != 2:
                return False
            initial_hidden.append((fnum, int(loc[0]), int(loc[1])))
        return True

    for act in actions:
        if _is_cosmetic_action(act):
            continue
        if not isinstance(act, dict):
            return None
        kind = act.get("type")
        if kind == "function":
            ok, pats = is_pure_ui_function(act.get("function", ""))
            if not ok:
                return None
            ui_flag_patterns.update(pats)
            continue
        if kind in ("setValue", "addValue"):
            name = act.get("name", "")
            op = "+=" if kind == "addValue" else act.get("operator")
            val_raw = act.get("value")
            if isinstance(name, str) and name.startswith("flag:") and op in (None, "="):
                vs = str(val_raw).strip().lower()
                if vs in ("true", "false", "0", "1"):
                    fname = name[5:]
                    ui_flags.add(fname)
                    init_flag_values[fname] = 1 if vs in ("true", "1") else 0
                    continue
            if isinstance(name, str) and name.startswith("item:") and op in (None, "=", "+="):
                iid = name[5:]
                ival = _parse_int_literal(val_raw)
                if ival is None or ival < 0:
                    return None
                if iid == "fly":
                    if ival > 0:
                        has_fly = True
                    continue
                if iid == "book":
                    continue
                item_def = items_catalog.get(iid) if isinstance(items_catalog, dict) else None
                if item_def is not None and is_benign_constant_item(item_def):
                    continue
                return None
            return None
        if kind == "choices":
            ch_list = act.get("choices")
            if not isinstance(ch_list, list) or len(ch_list) < 2:
                return None
            # Every option must be a pure toggle (setValue flag:* = 0/1/true/false, optional hide/cosmetic)
            off_idx = None
            off_effects = None
            for ci, opt in enumerate(ch_list):
                if not isinstance(opt, dict):
                    return None
                opt_acts = _normalize_action_list(opt.get("action"))
                opt_flags = {}
                opt_hides = []
                for oa in opt_acts:
                    if _is_cosmetic_action(oa):
                        continue
                    if not isinstance(oa, dict):
                        return None
                    okind = oa.get("type")
                    if okind == "setValue" and oa.get("operator") in (None, "="):
                        oname = oa.get("name", "")
                        oval = str(oa.get("value", "")).strip().lower()
                        if isinstance(oname, str) and oname.startswith("flag:") and oval in ("0", "1", "true", "false"):
                            opt_flags[oname[5:]] = 1 if oval in ("1", "true") else 0
                            continue
                    if okind == "hide":
                        fid = oa.get("floorId")
                        locs = oa.get("loc")
                        if fid not in floor_id_to_num or not isinstance(locs, list):
                            return None
                        if locs and isinstance(locs[0], int):
                            locs = [locs]
                        fnum = floor_id_to_num[fid]
                        for loc in locs:
                            if not isinstance(loc, list) or len(loc) != 2:
                                return None
                            opt_hides.append((fnum, int(loc[0]), int(loc[1])))
                        continue
                    return None
                if not opt_flags:
                    return None
                if all(v == 0 for v in opt_flags.values()) and off_idx is None:
                    off_idx = ci
                    off_effects = (opt_flags, opt_hides)
            if off_idx is None:
                return None
            start_choices.append(off_idx)
            for fk, fv in off_effects[0].items():
                ui_flags.add(fk)
                init_flag_values[fk] = fv
            initial_hidden.extend(off_effects[1])
            continue
        if kind == "hide":
            if not _handle_hide(act):
                return None
            continue
        return None

    return {
        "ui_flags": ui_flags,
        "ui_flag_patterns": ui_flag_patterns,
        "init_flag_values": init_flag_values,
        "start_choices": start_choices,
        "initial_hidden": initial_hidden,
        "has_fly": has_fly,
    }


def _parse_price_formula(expr, flag_env):
    """Parse shop price formula -> (pricing_tuple, counter_flag_or_None) or None."""
    s = re.sub(r"\s+", "", str(expr))
    # Constant integer
    c = _eval_const_expr(s, flag_env)
    if c is not None and c >= 0:
        return ("linear", c, 0), None
    # Quadratic: B + S*(flag:T+1)*flag:T  or  B + S*flag:T*(flag:T+1)
    m = re.fullmatch(
        r"(\d+)\+(\d+)\*\(flag:([\w$]+)\+1\)\*flag:([\w$]+)", s
    )
    if m and m.group(3) == m.group(4):
        return ("quadratic", int(m.group(1)), int(m.group(2)) * 2), m.group(3)
    m = re.fullmatch(
        r"(\d+)\+(\d+)\*flag:([\w$]+)\*\(flag:([\w$]+)\+1\)", s
    )
    if m and m.group(3) == m.group(4):
        return ("quadratic", int(m.group(1)), int(m.group(2)) * 2), m.group(3)
    # Linear: B + S*flag:T  or  B + flag:T*S
    m = re.fullmatch(r"(\d+)\+(\d+)\*flag:([\w$]+)", s)
    if m:
        return ("linear", int(m.group(1)), int(m.group(2))), m.group(3)
    m = re.fullmatch(r"(\d+)\+flag:([\w$]+)\*(\d+)", s)
    if m:
        return ("linear", int(m.group(1)), int(m.group(3))), m.group(2)
    return None


def compile_common_event_shop(raw_actions, common_events, where, init_flags=None):
    """Compile parameterized commonEvent shop or while(true) local/fake-wall/key-sell shop."""
    acts = _normalize_action_list(raw_actions)
    needs_fake_wall_open = False
    init_f = init_flags or {}

    # Unwrap fake-wall switch:A pattern:
    # if switch:A: true=[shop_loop], false=[playSound?, openDoor, setBlock <npc>, setValue switch:A=true]
    if (
        len(acts) == 1
        and isinstance(acts[0], dict)
        and acts[0].get("type") == "if"
        and _strip_outer_parens(acts[0].get("condition", "")) == "switch:A"
    ):
        false_acts = [a for a in _normalize_action_list(acts[0].get("false")) if not _is_cosmetic_action(a)]
        has_open = any(isinstance(a, dict) and a.get("type") == "openDoor" for a in false_acts)
        has_set_sw = any(
            isinstance(a, dict)
            and a.get("type") == "setValue"
            and a.get("name") == "switch:A"
            and str(a.get("value", "")).strip().lower() == "true"
            for a in false_acts
        )
        allowed_false = all(
            isinstance(a, dict) and a.get("type") in ("openDoor", "setBlock", "setValue")
            for a in false_acts
        )
        if not (has_open and has_set_sw and allowed_false):
            return None
        needs_fake_wall_open = True
        acts = _normalize_action_list(acts[0].get("true"))

    # Collect parameter flag bindings + optional insert <commonEvent>
    flag_env = {}
    expanded = []
    for a in acts:
        if _is_cosmetic_action(a):
            continue
        if not isinstance(a, dict):
            return None
        atype = a.get("type")
        if atype == "setValue" and a.get("operator") in (None, "="):
            nm = a.get("name", "")
            val = _parse_int_literal(a.get("value"))
            if isinstance(nm, str) and nm.startswith("flag:") and val is not None:
                flag_env[nm[5:]] = val
                continue
        if atype == "insert":
            cname = a.get("name")
            if not isinstance(common_events, dict) or cname not in common_events:
                return None
            expanded.extend(_normalize_action_list(common_events[cname]))
            continue
        expanded.append(a)

    # Expect a single while(true) loop
    non_cos = [a for a in expanded if not _is_cosmetic_action(a)]
    if len(non_cos) != 1 or not isinstance(non_cos[0], dict) or non_cos[0].get("type") != "while":
        return None
    wcond = _strip_outer_parens(non_cos[0].get("condition", "")).lower()
    if wcond not in ("true", "1"):
        return None
    loop_acts = [a for a in _normalize_action_list(non_cos[0].get("data")) if not _is_cosmetic_action(a)]
    if not loop_acts:
        return None

    price_var = None
    pricing = None
    counter_flag = None
    choices_act = None
    for la in loop_acts:
        if not isinstance(la, dict):
            return None
        ltype = la.get("type")
        if ltype == "setValue" and la.get("operator") in (None, "="):
            nm = la.get("name", "")
            if not isinstance(nm, str) or not nm.startswith("flag:"):
                return None
            parsed_p = _parse_price_formula(la.get("value", ""), flag_env)
            if parsed_p is None:
                return None
            price_var = nm
            pricing, counter_flag = parsed_p
        elif ltype == "choices" and choices_act is None:
            choices_act = la
        else:
            return None

    if choices_act is None or not isinstance(choices_act.get("choices"), list):
        return None

    options = []
    ui_flag_patterns = set()
    ui_flags = set()
    currency = None

    for ch in choices_act["choices"]:
        if not isinstance(ch, dict):
            return None
        ch_cond = ch.get("condition")
        if ch_cond not in (None, "", True, "true"):
            cc = _strip_outer_parens(re.sub(r"\s+", "", str(ch_cond)))
            m_cf = re.fullmatch(r"flag:([\w$\u4e00-\u9fff]+)", cc)
            if m_cf and m_cf.group(1) in init_f:
                if init_f[m_cf.group(1)] == 0:
                    continue
                # init_f == 1: option is active; fall through and compile it
            else:
                return None
        ch_acts = [a for a in _normalize_action_list(ch.get("action")) if not _is_cosmetic_action(a)]
        if len(ch_acts) == 1 and isinstance(ch_acts[0], dict) and ch_acts[0].get("type") in ("break", "exit"):
            continue
        if len(ch_acts) != 1 or not isinstance(ch_acts[0], dict) or ch_acts[0].get("type") != "if":
            return None
        if_act = ch_acts[0]
        # False branch must be cosmetic only
        for fa in _normalize_action_list(if_act.get("false")):
            if not _is_cosmetic_action(fa):
                return None
        cond = _strip_outer_parens(re.sub(r"\s+", "", str(if_act.get("condition", ""))))
        # Key-selling option: if (item:<keyId> >= <qty>) { item:<keyId> -= <qty>; status:money += <gain>; [flag:T += <qty>] }
        m_ksell = re.fullmatch(r"item:([\w$]+)>=(\d+)", cond)
        if m_ksell:
            k_id, k_qty = m_ksell.group(1), int(m_ksell.group(2))
            kidx = _KEY_ITEM_MAP.get(k_id)
            if kidx is None or k_qty < 1:
                return None
            if currency is None:
                currency = "gold"
            elif currency != "gold":
                return None
            if pricing is None:
                pricing = ("fixed",)
            paid_key = False
            gold_gain = 0
            sell_all_var = None
            sell_all_zeroed = False
            sell_all_rate = None
            for ta in _normalize_action_list(if_act.get("true")):
                if _is_cosmetic_action(ta):
                    continue
                if not isinstance(ta, dict) or ta.get("type") not in ("setValue", "addValue"):
                    return None
                nm = ta.get("name", "")
                op = "+=" if ta.get("type") == "addValue" else ta.get("operator")
                raw_v = str(ta.get("value", "")).strip()
                iv = _parse_int_literal(ta.get("value"))
                if nm == f"item:{k_id}" and op == "-=" and iv == k_qty:
                    paid_key = True
                    continue
                if nm == "status:money" and op == "+=" and iv is not None and iv > 0:
                    gold_gain += iv
                    continue
                if isinstance(nm, str) and nm.startswith("flag:") and op == "+=" and iv is not None and iv > 0:
                    ui_flags.add(nm[5:])
                    continue
                # Redundant bulk sell-all shortcut: flag:T = item:<k>; item:<k> = 0; status:money += <rate>*flag:T; [flag:U += flag:T]
                if k_qty == 1 and isinstance(nm, str) and nm.startswith("flag:") and op in (None, "=") and re.sub(r"\s+", "", raw_v) == f"item:{k_id}":
                    sell_all_var = nm
                    ui_flags.add(nm[5:])
                    continue
                if sell_all_var is not None and nm == f"item:{k_id}" and op in (None, "=") and iv == 0:
                    sell_all_zeroed = True
                    continue
                if sell_all_var is not None and nm == "status:money" and op == "+=":
                    vcompact = re.sub(r"\s+", "", raw_v)
                    m_sr = re.fullmatch(rf"(\d+)\*{re.escape(sell_all_var)}|{re.escape(sell_all_var)}\*(\d+)", vcompact)
                    if m_sr:
                        sell_all_rate = int(m_sr.group(1) or m_sr.group(2))
                        continue
                if sell_all_var is not None and isinstance(nm, str) and nm.startswith("flag:") and op == "+=" and re.sub(r"\s+", "", raw_v) == sell_all_var:
                    ui_flags.add(nm[5:])
                    continue
                return None
            if sell_all_var is not None and sell_all_zeroed and sell_all_rate is not None:
                # Fail-Closed: only skip sell-all if an exact 1-key option with identical rate already exists
                if any(
                    o["keys"] == ((kidx, -1),) and o["cost"] == -sell_all_rate
                    for o in options
                ):
                    continue
                return None
            if not paid_key or gold_gain <= 0:
                return None
            options.append({
                "label": str(ch.get("text", "")),
                "cost": -gold_gain,
                "hp": 0,
                "hp_step": 0,
                "attack": 0,
                "defense": 0,
                "ward": 0,
                "keys": ((kidx, -k_qty),),
            })
            continue
        m_cond = re.fullmatch(r"status:(money|exp)>=(.+)", cond)
        if not m_cond:
            return None
        cur_kind = "gold" if m_cond.group(1) == "money" else "xp"
        if currency is None:
            currency = cur_kind
        elif currency != cur_kind:
            return None
        rhs = m_cond.group(2)
        opt_cost = None
        if price_var is not None and rhs == price_var:
            opt_cost = None
        else:
            cval = _eval_const_expr(rhs, flag_env)
            if cval is None or cval < 1:
                return None
            opt_cost = cval
            if pricing is None:
                pricing = ("linear", cval, 0)

        hp = hp_step = atk = def_ = ward = 0
        keys = []
        paid = False
        inc_seen = False
        for ta in _normalize_action_list(if_act.get("true")):
            if _is_cosmetic_action(ta):
                continue
            if not isinstance(ta, dict):
                return None
            tt = ta.get("type")
            if tt == "function":
                ok, pats = is_pure_ui_function(ta.get("function", ""))
                if not ok:
                    return None
                ui_flag_patterns.update(pats)
                continue
            if tt not in ("setValue", "addValue"):
                return None
            nm = ta.get("name", "")
            op = "+=" if tt == "addValue" else ta.get("operator")
            val_s = re.sub(r"\s+", "", str(ta.get("value", "")))
            if nm == f"status:{m_cond.group(1)}" and op == "-=":
                if price_var is not None and val_s == price_var:
                    paid = True
                    continue
                cv = _eval_const_expr(val_s, flag_env)
                if opt_cost is not None and cv == opt_cost:
                    paid = True
                    continue
                return None
            if counter_flag is not None and nm == f"flag:{counter_flag}" and op == "+=" and val_s == "1":
                inc_seen = True
                continue
            if nm == "status:hp" and op == "+=":
                # Check linear-in-counter: C*(flag:T+1)
                if counter_flag is not None:
                    m_hs = re.fullmatch(
                        rf"(\d+)\*\(flag:{re.escape(counter_flag)}\+1\)", val_s
                    )
                    if m_hs:
                        step_c = int(m_hs.group(1))
                        if inc_seen:
                            hp += step_c * 2
                            hp_step += step_c
                        else:
                            hp += step_c
                            hp_step += step_c
                        continue
                cv = _eval_const_expr(val_s, flag_env)
                if cv is None or cv <= 0:
                    return None
                hp += cv
                continue
            if nm in ("status:atk", "status:def", "status:mdef") and op == "+=":
                cv = _eval_const_expr(val_s, flag_env)
                if cv is None or cv <= 0:
                    return None
                if nm == "status:atk":
                    atk += cv
                elif nm == "status:def":
                    def_ += cv
                else:
                    ward += cv
                continue
            if isinstance(nm, str) and nm.startswith("item:") and op == "+=":
                kidx = _KEY_ITEM_MAP.get(nm[5:])
                cv = _eval_const_expr(val_s, flag_env)
                if kidx is None or cv is None or cv <= 0:
                    return None
                keys.append((kidx, cv))
                continue
            return None

        if not paid:
            return None
        if counter_flag is not None and opt_cost is None and not inc_seen:
            return None
        if hp == 0 and hp_step == 0 and atk == 0 and def_ == 0 and ward == 0 and not keys:
            return None
        options.append({
            "label": str(ch.get("text", "")),
            "cost": opt_cost,
            "hp": hp,
            "hp_step": hp_step,
            "attack": atk,
            "defense": def_,
            "ward": ward,
            "keys": tuple(keys),
        })

    if not options or currency is None or pricing is None:
        return None
    return {
        "currency": currency,
        "pricing": pricing,
        "counter_flag": counter_flag,
        "options": options,
        "needs_fake_wall_open": needs_fake_wall_open,
        "ui_flag_patterns": ui_flag_patterns,
        "ui_flags": ui_flags,
        "param_flags": set(flag_env.keys()),
    }


def _split_and_clauses(cond):
    """Recursively split a parenthesized conjunction `a && (b && c)` into stripped leaf clauses."""
    s = _strip_outer_parens(cond)
    if not s:
        return []
    parts = []
    depth = 0
    start = 0
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0 and ch == "&" and i + 1 < n and s[i + 1] == "&":
            parts.append(s[start:i])
            i += 2
            start = i
            continue
        i += 1
    if not parts:
        return [s]
    parts.append(s[start:])
    out = []
    for p in parts:
        out.extend(_split_and_clauses(p))
    return out


def _is_pure_animate_flash_fn(fn_str):
    """Strictly match a pure canvas animate-layer drawImage + setTimeout(clearMap) cutscene FX."""
    if not isinstance(fn_str, str):
        return False
    m = re.fullmatch(
        r"\s*function\s*\(\s*\)\s*\{\s*"
        r"core\.drawImage\(\s*(['\"])animate\1\s*,\s*core\.statusBar\.icons\.battle\s*(?:,\s*[\d\s+\-*/()]+){8}\)\s*;\s*"
        r"setTimeout\(\s*function\s*\(\s*\)\s*\{\s*"
        r"core\.clearMap\(\s*(['\"])animate\2\s*(?:,\s*[\d\s+\-*/()]+){4}\)\s*;?\s*"
        r"\}\s*,\s*\d+\s*\)\s*;?\s*\}\s*",
        fn_str,
    )
    return bool(m)


def _is_pure_ui_for_loop(act):
    """Return True if a `for` action only runs pure UI functions and cosmetic actions."""
    if not isinstance(act, dict) or act.get("type") != "for":
        return False, set()
    pats = set()
    for sub in _normalize_action_list(act.get("data")):
        if _is_cosmetic_action(sub):
            continue
        if isinstance(sub, dict) and sub.get("type") == "function":
            ok, sp = is_pure_ui_function(sub.get("function", ""))
            if not ok:
                return False, set()
            pats.update(sp)
            continue
        return False, set()
    return True, pats


def _extract_gauntlet_coords(js_src, at_x, at_y):
    """Strictly parse deterministic arena gauntlet JS loop over coordinate array `a`."""
    if not isinstance(js_src, str) or not js_src.strip():
        return None
    code = strip_js_comments(js_src).strip()
    # Reject any non-gauntlet dangerous mutations
    if re.search(
        r"\b(?:setStatus|addStatus|setItem|addItem|removeItem|useItem|openDoor|closeDoor|"
        r"changeFloor|win|lose|restart|setHeroLoc|moveHero|setEnemy|getEnemy|eval|Function|"
        r"Math\.random|setFlag|addFlag)\b",
        code,
    ):
        return None
    if re.search(r"\b(?:hero|flags|items|setValue|addValue)\b", code):
        return None
    if re.search(r"\b(?:status|item|flag):", code):
        return None
    if re.search(r"\b(?:core\s*\[|todo\.push\b)", code):
        return None
    # Verify targetX/targetY match trigger cell
    m_tx = re.search(r"\btargetX\s*=\s*(\d+)", code)
    m_ty = re.search(r"\btargetY\s*=\s*(\d+)", code)
    if not m_tx or not m_ty or int(m_tx.group(1)) != at_x or int(m_ty.group(1)) != at_y:
        return None
    # Extract coordinate array `var a = new Array([x, y], ...)`
    m_arr = re.search(r"\bvar\s+a\s*=\s*new\s+Array\s*\((.*?)\)\s*;", code, re.DOTALL)
    if not m_arr:
        return None
    coords = [
        (int(m.group(1)), int(m.group(2)))
        for m in re.finditer(r"\[\s*(\d+)\s*,\s*(\d+)\s*\]", m_arr.group(1))
    ]
    if not coords:
        return None
    # Verify core.* calls are strictly limited to getBlockId, push, insertAction
    for m_c in re.finditer(r"\bcore\.([A-Za-z_$][\w$]*)", code):
        if m_c.group(1) not in ("getBlockId", "push", "insertAction"):
            return None
    # Verify every pushed action type in code is strictly in gauntlet allowlist
    pushed_types = [m.group(3) for m in re.finditer(r"(['\"])type\1\s*:\s*(['\"])([^'\"]+)\2", code)]
    if not pushed_types or "battle" not in pushed_types:
        return None
    if any(t not in ("sleep", "move", "battle", "waitAsync", "setBlock") for t in pushed_types):
        return None
    if "core.insertAction(todo)" not in code:
        return None
    return coords


def _is_impassable_wall_setblock(act_obj, maps_data):
    """Return True iff act_obj is a setBlock placing an impassable terrain/wall tile."""
    if not isinstance(act_obj, dict) or act_obj.get("type") != "setBlock":
        return False
    num = act_obj.get("number")
    if num is None:
        return False
    snum = str(num)
    meta = None
    if isinstance(maps_data, dict):
        if snum in maps_data and isinstance(maps_data[snum], dict):
            meta = maps_data[snum]
        else:
            for v in maps_data.values():
                if isinstance(v, dict) and v.get("id") == snum:
                    meta = v
                    break
    if not isinstance(meta, dict):
        return False
    if meta.get("cls") not in ("terrains", "animates", "autotile"):
        return False
    if meta.get("noPass") is False or meta.get("canPass"):
        return False
    if meta.get("trigger") or meta.get("event"):
        return False
    return True


def compile_script_event(raw_actions, at, floor_num, floor_id_to_num, maps_data, where, init_flags=None):
    """Compile general deterministic cell script events."""
    acts = _normalize_action_list(raw_actions)
    if not acts:
        return None
    init_f = init_flags or {}

    # Pattern 1: post-flag pure dialogue/animation noop (e.g. if flag:X: true=[dialogue/move/hide], false=[])
    if (
        len(acts) == 1
        and isinstance(acts[0], dict)
        and acts[0].get("type") == "if"
        and re.fullmatch(r"flag:[\w$\u4e00-\u9fff]+", _strip_outer_parens(acts[0].get("condition", "")))
        and not [a for a in _normalize_action_list(acts[0].get("false")) if not _is_cosmetic_action(a)]
    ):
        t_acts = _normalize_action_list(acts[0].get("true"))
        if all(
            _is_cosmetic_action(a)
            or (isinstance(a, dict) and a.get("type") in ("move", "generateMove", "hide"))
            for a in t_acts
        ):
            # Only pure dialogue/move/hide of self (no gameplay effect)
            if not any(isinstance(a, dict) and a.get("type") == "hide" and a.get("loc") for a in t_acts):
                return {"kind": "noop_dialogue"}

    # Pattern 2: fake-wall item NPC (if switch:A: true=[choices -> add item + hide], false=[openDoor, setBlock, switch:A=true])
    if (
        len(acts) == 1
        and isinstance(acts[0], dict)
        and acts[0].get("type") == "if"
        and _strip_outer_parens(acts[0].get("condition", "")) == "switch:A"
    ):
        false_acts = [a for a in _normalize_action_list(acts[0].get("false")) if not _is_cosmetic_action(a)]
        has_open = any(isinstance(a, dict) and a.get("type") == "openDoor" for a in false_acts)
        has_sw = any(
            isinstance(a, dict)
            and a.get("type") == "setValue"
            and a.get("name") == "switch:A"
            and str(a.get("value", "")).strip().lower() == "true"
            for a in false_acts
        )
        if has_open and has_sw and all(
            isinstance(a, dict) and a.get("type") in ("openDoor", "setBlock", "setValue")
            for a in false_acts
        ):
            t_acts = [a for a in _normalize_action_list(acts[0].get("true")) if not _is_cosmetic_action(a)]
            if len(t_acts) == 1 and isinstance(t_acts[0], dict) and t_acts[0].get("type") == "choices":
                ch_list = t_acts[0].get("choices", [])
                if len(ch_list) == 1:
                    c_acts = [a for a in _normalize_action_list(ch_list[0].get("action")) if not _is_cosmetic_action(a)]
                    item_grants = []
                    hides_self = False
                    ok = True
                    for ca in c_acts:
                        if not isinstance(ca, dict):
                            ok = False
                            break
                        ct = ca.get("type")
                        if ct in ("setValue", "addValue") and str(ca.get("name", "")).startswith("item:"):
                            op = "+=" if ct == "addValue" else ca.get("operator")
                            qv = _parse_int_literal(ca.get("value"))
                            if op == "+=" and qv is not None and qv > 0:
                                item_grants.append((ca["name"][5:], qv))
                                continue
                        if ct == "hide" and not ca.get("loc"):
                            hides_self = True
                            continue
                        ok = False
                        break
                    if ok and len(item_grants) == 1 and hides_self:
                        return {
                            "kind": "fake_wall_item",
                            "item_id": item_grants[0][0],
                            "qty": item_grants[0][1],
                            "choice_idx": 0,
                        }

    # Pattern 3: pct_stat blessing choices (e.g. atk += Math.round(atk*0.03); def += Math.round(def*0.03); hide)
    non_cos = [a for a in acts if not _is_cosmetic_action(a)]
    if len(non_cos) == 1 and isinstance(non_cos[0], dict) and non_cos[0].get("type") == "choices":
        ch_list = non_cos[0].get("choices", [])
        if len(ch_list) >= 1 and all(_is_pure_leave_choice(c) for c in ch_list[1:]):
            opt0 = ch_list[0]
            o_acts = [a for a in _normalize_action_list(opt0.get("action")) if not _is_cosmetic_action(a)]
            atk_pct = None
            def_pct = None
            hides_self = False
            ok = True
            for oa in o_acts:
                if not isinstance(oa, dict):
                    ok = False
                    break
                ot = oa.get("type")
                if ot in ("setValue", "addValue"):
                    nm = oa.get("name", "")
                    op = "+=" if ot == "addValue" else oa.get("operator")
                    vs = re.sub(r"\s+", "", str(oa.get("value", "")))
                    m_p = re.fullmatch(
                        r"Math\.round\(status:(atk|def)\*([0-9]+(?:\.[0-9]+)?)\)", vs
                    )
                    if op == "+=" and m_p and nm == f"status:{m_p.group(1)}":
                        rate = float(m_p.group(2))
                        # Convert decimal like 0.03 -> (3, 100)
                        den = 10000
                        num = int(round(rate * den))
                        g = math.gcd(num, den)
                        if m_p.group(1) == "atk":
                            atk_pct = (num // g, den // g)
                        else:
                            def_pct = (num // g, den // g)
                        continue
                if ot == "hide" and not oa.get("loc"):
                    hides_self = True
                    continue
                ok = False
                break
            if ok and hides_self and (atk_pct is not None or def_pct is not None):
                return {
                    "kind": "pct_stat",
                    "atk_pct": atk_pct or (0, 1),
                    "def_pct": def_pct or (0, 1),
                    "choice_idx": 0,
                }

    # Pattern 4: stat_reset + changeFloor plot event (e.g. MT3 (5,9))
    has_cf = any(isinstance(a, dict) and a.get("type") == "changeFloor" for a in non_cos)
    has_stat_set = any(
        isinstance(a, dict)
        and a.get("type") == "setValue"
        and a.get("operator") in (None, "=")
        and str(a.get("name", "")).startswith("status:")
        for a in non_cos
    )
    if has_cf and has_stat_set:
        spawned_temp = set()
        hidden_temp = set()
        stat_sets = {}
        ui_flags = set()
        ui_flag_patterns = set()
        flag_sets = {}
        cf_dest = None
        hides_self = False
        ok = True
        for a in non_cos:
            if not isinstance(a, dict):
                ok = False
                break
            at_t = a.get("type")
            if at_t == "function":
                uok, pats = is_pure_ui_function(a.get("function", ""))
                if not uok:
                    ok = False
                    break
                ui_flag_patterns.update(pats)
                continue
            if at_t == "setBlock":
                locs = a.get("loc") or []
                if locs and isinstance(locs[0], int):
                    locs = [locs]
                for loc in locs:
                    spawned_temp.add((int(loc[0]), int(loc[1])))
                continue
            if at_t == "hide":
                locs = a.get("loc")
                if not locs:
                    hides_self = True
                else:
                    if locs and isinstance(locs[0], int):
                        locs = [locs]
                    for loc in locs:
                        p = (int(loc[0]), int(loc[1]))
                        if p == (at[1], at[2]):
                            hides_self = True
                        else:
                            hidden_temp.add(p)
                continue
            if at_t == "setValue" and a.get("operator") in (None, "="):
                nm = a.get("name", "")
                if isinstance(nm, str) and nm.startswith("status:"):
                    iv = _parse_int_literal(a.get("value"))
                    if iv is None or iv < 0:
                        ok = False
                        break
                    stat_sets[nm[7:]] = iv
                    continue
                if isinstance(nm, str) and nm.startswith("flag:"):
                    vs = str(a.get("value", "")).strip().lower()
                    if vs in ("0", "1", "true", "false", "null"):
                        ui_flags.add(nm[5:])
                        flag_sets[nm[5:]] = vs
                        continue
                ok = False
                break
            if at_t == "changeFloor":
                fid = a.get("floorId")
                loc = a.get("loc")
                if fid not in floor_id_to_num or not isinstance(loc, list) or len(loc) != 2:
                    ok = False
                    break
                cf_dest = (floor_id_to_num[fid], int(loc[0]), int(loc[1]))
                continue
            ok = False
            break
        if ok and cf_dest is not None and hides_self and spawned_temp.issubset(hidden_temp):
            return {
                "kind": "stat_reset_warp",
                "stat_sets": stat_sets,
                "dest": cf_dest,
                "hide_cells": [(at[0], p[0], p[1]) for p in sorted(hidden_temp)],
                "ui_flags": ui_flags,
                "ui_flag_patterns": ui_flag_patterns,
                "flag_sets": flag_sets,
            }

    # Pattern 5: Pure dialogue + optional self move + self hide (no gameplay mutations; requires actual dialogue/text)
    has_dialogue = any(
        isinstance(a, str) or (isinstance(a, dict) and a.get("type") in ("text", "tip"))
        for a in acts
    )
    if (
        has_dialogue
        and any(isinstance(a, dict) and a.get("type") == "hide" and not a.get("loc") for a in non_cos)
        and all(
            isinstance(a, dict)
            and (
                (a.get("type") == "hide" and not a.get("loc"))
                or (a.get("type") == "move" and (not a.get("loc") or a.get("loc") == [at[1], at[2]]))
            )
            for a in non_cos
        )
    ):
        return {"kind": "pure_dialogue_hide"}

    # Pattern 6: Thief / NPC openDoor or setBlock("0") + optional show + move + hide self
    if any(
        isinstance(a, dict) and (a.get("type") == "openDoor" or (a.get("type") == "setBlock" and str(a.get("number", "")) == "0"))
        for a in non_cos
    ) and not any(
        isinstance(a, dict) and (a.get("type") in ("closeDoor", "if") or (a.get("type") == "setBlock" and str(a.get("number", "")) != "0"))
        for a in non_cos
    ):
        open_doors = []
        show_cells = []
        hides_self = False
        ok = True
        for a in non_cos:
            if not isinstance(a, dict):
                ok = False
                break
            at_t = a.get("type")
            if at_t == "openDoor":
                loc = a.get("loc")
                fid = a.get("floorId")
                fnum = floor_id_to_num.get(fid, floor_num) if fid is not None else floor_num
                if not isinstance(loc, list) or len(loc) != 2:
                    ok = False
                    break
                open_doors.append((fnum, int(loc[0]), int(loc[1])))
                continue
            if at_t == "setBlock" and str(a.get("number", "")) == "0":
                locs = a.get("loc") or []
                if locs and isinstance(locs[0], int):
                    locs = [locs]
                fid = a.get("floorId")
                fnum = floor_id_to_num.get(fid, floor_num) if fid is not None else floor_num
                if fid is not None and fid not in floor_id_to_num:
                    ok = False
                    break
                for loc in locs:
                    if not isinstance(loc, list) or len(loc) != 2:
                        ok = False
                        break
                    open_doors.append((fnum, int(loc[0]), int(loc[1])))
                continue
            if at_t == "show":
                locs = a.get("loc") or []
                if locs and isinstance(locs[0], int):
                    locs = [locs]
                fid = a.get("floorId")
                fnum = floor_id_to_num.get(fid, floor_num) if fid is not None else floor_num
                for loc in locs:
                    if not isinstance(loc, list) or len(loc) != 2:
                        ok = False
                        break
                    show_cells.append((fnum, int(loc[0]), int(loc[1])))
                continue
            if at_t == "move":
                loc = a.get("loc")
                if not a.get("keep") and (not loc or loc == [at[1], at[2]]):
                    hides_self = True
                continue
            if at_t == "generateMove":
                continue
            if at_t == "hide":
                locs = a.get("loc")
                if not locs or locs == [[at[1], at[2]]] or locs == [at[1], at[2]]:
                    hides_self = True
                    continue
                ok = False
                break
            ok = False
            break
        if ok and open_doors and hides_self:
            return {
                "kind": "open_door_talk",
                "open_doors": open_doors,
                "show_cells": show_cells,
            }

    # Pattern 7: Deterministic Arena Trigger (closeDoor/openDoor/setBlock/move/generateMove/setValue flag=true/hide self)
    if any(
        isinstance(a, dict) and a.get("type") in ("closeDoor", "setBlock")
        for a in non_cos
    ):
        door_states = {}  # (f, x, y) -> "open" | "closed"
        spawned_blocks = {}  # (f, x, y) -> block_id_or_num
        moved_from = set()  # (f, x, y) original enemy positions vacated by move
        cleared_cells = set()  # (f, x, y) setBlock 0
        set_flags = {}
        hides_self = False
        ok = True

        def _process_move_act(ma, expected_id=None):
            loc = ma.get("loc")
            steps = ma.get("steps")
            if not isinstance(loc, list) or len(loc) != 2:
                return False
            sx, sy = int(loc[0]), int(loc[1])
            dst = _apply_move_steps(sx, sy, steps)
            if dst is None:
                return False
            keep = bool(ma.get("keep", False))
            if ma.get("type") == "move":
                moved_from.add((floor_num, sx, sy))
                # If an enemy was just spawned at (sx, sy) and moves without keep, remove it
                if (floor_num, sx, sy) in spawned_blocks:
                    blk = spawned_blocks.pop((floor_num, sx, sy))
                    if keep:
                        spawned_blocks[(floor_num, dst[0], dst[1])] = blk
                elif keep and expected_id is not None:
                    spawned_blocks[(floor_num, dst[0], dst[1])] = expected_id
            elif ma.get("type") == "generateMove":
                if keep and ma.get("id") is not None:
                    spawned_blocks[(floor_num, dst[0], dst[1])] = ma.get("id")
            return True

        for a in non_cos:
            if not isinstance(a, dict):
                ok = False
                break
            at_t = a.get("type")
            if at_t == "closeDoor":
                loc = a.get("loc")
                if not isinstance(loc, list) or len(loc) != 2:
                    ok = False
                    break
                door_states[(floor_num, int(loc[0]), int(loc[1]))] = "closed"
                continue
            if at_t == "openDoor":
                loc = a.get("loc")
                if not isinstance(loc, list) or len(loc) != 2:
                    ok = False
                    break
                door_states[(floor_num, int(loc[0]), int(loc[1]))] = "open"
                continue
            if at_t == "setBlock":
                num = a.get("number")
                locs = a.get("loc") or []
                if locs and isinstance(locs[0], int):
                    locs = [locs]
                for loc in locs:
                    if not isinstance(loc, list) or len(loc) != 2:
                        ok = False
                        break
                    pos = (floor_num, int(loc[0]), int(loc[1]))
                    if str(num) == "0":
                        cleared_cells.add(pos)
                        spawned_blocks.pop(pos, None)
                    elif str(num) == "specialDoor":
                        door_states[pos] = "closed"
                    else:
                        spawned_blocks[pos] = num
                continue
            if at_t in ("move", "generateMove"):
                if not _process_move_act(a):
                    ok = False
                    break
                continue
            if at_t == "if":
                # Deterministic enemy relocation guard: if (blockId:x,y==='enemyId'): move else generateMove
                cond = _strip_outer_parens(re.sub(r"\s+", "", str(a.get("condition", ""))))
                m_blk = re.fullmatch(r"blockId:(\d+),(\d+)===['\"]([\w$]+)['\"]", cond)
                if not m_blk:
                    ok = False
                    break
                bx, by, bid = int(m_blk.group(1)), int(m_blk.group(2)), m_blk.group(3)
                t_sub = [x for x in _normalize_action_list(a.get("true")) if not _is_cosmetic_action(x)]
                if len(t_sub) != 1 or not isinstance(t_sub[0], dict) or t_sub[0].get("type") != "move":
                    ok = False
                    break
                t_loc = t_sub[0].get("loc")
                t_dst = (
                    _apply_move_steps(int(t_loc[0]), int(t_loc[1]), t_sub[0].get("steps"))
                    if isinstance(t_loc, list) and len(t_loc) == 2
                    else None
                )
                f_sub = [x for x in _normalize_action_list(a.get("false")) if not _is_cosmetic_action(x)]
                if f_sub:
                    if len(f_sub) != 1 or not isinstance(f_sub[0], dict) or f_sub[0].get("type") not in ("move", "generateMove"):
                        ok = False
                        break
                    f_act = f_sub[0]
                    f_loc = f_act.get("loc")
                    if not isinstance(f_loc, list) or len(f_loc) != 2:
                        ok = False
                        break
                    f_dst = _apply_move_steps(int(f_loc[0]), int(f_loc[1]), f_act.get("steps"))
                    if f_dst is None or f_dst != t_dst or bool(f_act.get("keep", False)) != bool(t_sub[0].get("keep", False)):
                        ok = False
                        break
                    if f_act.get("type") == "generateMove" and f_act.get("keep") and f_act.get("id") != bid:
                        ok = False
                        break
                if not _process_move_act(t_sub[0], expected_id=bid):
                    ok = False
                    break
                continue
            if at_t == "setValue" and a.get("operator") in (None, "="):
                nm = a.get("name", "")
                vs = str(a.get("value", "")).strip().lower()
                if isinstance(nm, str) and nm.startswith("flag:") and vs in ("true", "false", "0", "1"):
                    set_flags[nm[5:]] = 1 if vs in ("true", "1") else 0
                    continue
                if isinstance(nm, str) and nm.startswith("switch:") and vs in ("true", "false", "0", "1"):
                    continue
                ok = False
                break
            if at_t == "hide":
                locs = a.get("loc")
                if not locs or locs == [[at[1], at[2]]] or locs == [at[1], at[2]]:
                    hides_self = True
                    continue
                ok = False
                break
            ok = False
            break
        if ok and hides_self and (door_states or spawned_blocks):
            return {
                "kind": "arena_trigger",
                "closed_doors": [p for p, st in door_states.items() if st == "closed"],
                "opened_doors": [p for p, st in door_states.items() if st == "open"],
                "spawned_blocks": spawned_blocks,
                "moved_from": moved_from,
                "cleared_cells": cleared_cells,
                "set_flags": set_flags,
            }

    # 8. Flag-guarded unlock event (MT26 (6,6)), fallback on a cell overwritten by an arena trigger,
    # OR flag-guarded pure cosmetic NPC cutscene (generateMove + move(keep=False) + self hide):
    if (
        len(non_cos) == 1
        and isinstance(non_cos[0], dict)
        and non_cos[0].get("type") == "if"
    ):
        cond = _strip_outer_parens(re.sub(r"\s+", "", str(non_cos[0].get("condition", ""))))
        m_fg = re.fullmatch(r"flag:([\w$\u4e00-\u9fff]+)", cond)
        if m_fg:
            t_acts = [x for x in _normalize_action_list(non_cos[0].get("true")) if not _is_cosmetic_action(x)]
            f_acts = [x for x in _normalize_action_list(non_cos[0].get("false")) if not _is_cosmetic_action(x)]
            if not t_acts and f_acts:
                fname = m_fg.group(1)
                clear_cells = []
                wall_blocks = []
                show_cells = []
                sets_flag = False
                ok_fu = True
                for fa in f_acts:
                    if not isinstance(fa, dict):
                        ok_fu = False
                        break
                    ft = fa.get("type")
                    if ft == "setBlock":
                        num = str(fa.get("number", ""))
                        fid = fa.get("floorId")
                        fnum = floor_id_to_num.get(fid, floor_num) if fid is not None else floor_num
                        if fid is not None and fid not in floor_id_to_num:
                            ok_fu = False
                            break
                        locs = fa.get("loc") or []
                        if locs and isinstance(locs[0], int):
                            locs = [locs]
                        for loc in locs:
                            if not isinstance(loc, list) or len(loc) != 2:
                                ok_fu = False
                                break
                            pos = (fnum, int(loc[0]), int(loc[1]))
                            if num == "0":
                                clear_cells.append(pos)
                            else:
                                wall_blocks.append((pos, num))
                    elif ft == "show":
                        fid = fa.get("floorId")
                        fnum = floor_id_to_num.get(fid, floor_num) if fid is not None else floor_num
                        if fid is not None and fid not in floor_id_to_num:
                            ok_fu = False
                            break
                        locs = fa.get("loc") or []
                        if locs and isinstance(locs[0], int):
                            locs = [locs]
                        for loc in locs:
                            if not isinstance(loc, list) or len(loc) != 2:
                                ok_fu = False
                                break
                            show_cells.append((fnum, int(loc[0]), int(loc[1])))
                    elif (
                        ft == "setValue"
                        and fa.get("name") == f"flag:{fname}"
                        and fa.get("operator") in (None, "=")
                        and str(fa.get("value", "")).strip().lower() in ("true", "1")
                    ):
                        sets_flag = True
                    else:
                        ok_fu = False
                        break
                if ok_fu and sets_flag:
                    return {
                        "kind": "flag_unlock_event",
                        "flag": fname,
                        "clear_cells": clear_cells,
                        "wall_blocks": wall_blocks,
                        "show_cells": show_cells,
                    }
            if not t_acts:
                return {
                    "kind": "flag_guarded_noop",
                    "flag": m_fg.group(1),
                }
            if not f_acts:
                # Verify true branch is a zero-net-effect cosmetic NPC cutscene
                temp_npcs = set()
                cutscene_ok = True
                for ta in t_acts:
                    if not isinstance(ta, dict):
                        cutscene_ok = False
                        break
                    tt = ta.get("type")
                    if tt == "generateMove":
                        loc = ta.get("loc")
                        dst = _apply_move_steps(loc[0], loc[1], ta.get("steps")) if isinstance(loc, list) and len(loc) == 2 else None
                        if dst is None:
                            cutscene_ok = False
                            break
                        if ta.get("keep"):
                            temp_npcs.add(dst)
                    elif tt == "move" and not ta.get("keep"):
                        loc = ta.get("loc")
                        if isinstance(loc, list) and len(loc) == 2 and (int(loc[0]), int(loc[1])) in temp_npcs:
                            temp_npcs.discard((int(loc[0]), int(loc[1])))
                        else:
                            cutscene_ok = False
                            break
                    elif tt == "hide":
                        locs = ta.get("loc")
                        if not locs or locs == [[at[1], at[2]]] or locs == [at[1], at[2]]:
                            continue
                        cutscene_ok = False
                        break
                    else:
                        cutscene_ok = False
                        break
                if cutscene_ok and not temp_npcs:
                    return {"kind": "noop_dialogue"}

    # 9. Wall-touch fake wall (MT23 whiteWall2): [hide(self), closeDoor(id=wall, loc=None)]
    if (
        len(non_cos) == 2
        and isinstance(non_cos[0], dict) and non_cos[0].get("type") == "hide" and not non_cos[0].get("loc")
        and isinstance(non_cos[1], dict) and non_cos[1].get("type") == "closeDoor"
        and not non_cos[1].get("loc") and isinstance(non_cos[1].get("id"), str)
    ):
        return {"kind": "wall_touch", "wall_id": non_cos[1]["id"]}

    # 10. Flag-gated portal (MT24 (6,2), MT40 (6,1)): if (flag:F) { [cosmetic/pure-UI for]*, changeFloor } else { [] }
    if (
        len(non_cos) == 1
        and isinstance(non_cos[0], dict)
        and non_cos[0].get("type") == "if"
    ):
        cond = _strip_outer_parens(re.sub(r"\s+", "", str(non_cos[0].get("condition", ""))))
        m_fp = re.fullmatch(r"flag:([\w$\u4e00-\u9fff]+)", cond)
        f_sub = [x for x in _normalize_action_list(non_cos[0].get("false")) if not _is_cosmetic_action(x)]
        if m_fp and not f_sub:
            t_sub = [x for x in _normalize_action_list(non_cos[0].get("true")) if not _is_cosmetic_action(x)]
            cf_act = None
            ui_pats = set()
            ok_fp = True
            for ta in t_sub:
                if not isinstance(ta, dict):
                    ok_fp = False
                    break
                tt = ta.get("type")
                if tt == "changeFloor" and cf_act is None:
                    cf_act = ta
                elif tt == "for":
                    ok_for, fpats = _is_pure_ui_for_loop(ta)
                    if not ok_for:
                        ok_fp = False
                        break
                    ui_pats.update(fpats)
                elif tt == "function":
                    ok_u, fpats = is_pure_ui_function(ta.get("function", ""))
                    if not ok_u:
                        ok_fp = False
                        break
                    ui_pats.update(fpats)
                else:
                    ok_fp = False
                    break
            if ok_fp and cf_act is not None:
                return {
                    "kind": "flag_gated_portal",
                    "flag": m_fp.group(1),
                    "portal": cf_act,
                    "ui_flag_patterns": ui_pats,
                }

    # 11. Flag-unlock event (MT26 (6,6)): if (flag:F) { cosmetic } else { cosmetic, setBlock*, show*, setValue(flag:F=true) }
    if (
        len(non_cos) == 1
        and isinstance(non_cos[0], dict)
        and non_cos[0].get("type") == "if"
    ):
        cond = _strip_outer_parens(re.sub(r"\s+", "", str(non_cos[0].get("condition", ""))))
        m_fu = re.fullmatch(r"flag:([\w$\u4e00-\u9fff]+)", cond)
        t_sub = [x for x in _normalize_action_list(non_cos[0].get("true")) if not _is_cosmetic_action(x)]
        f_sub = [x for x in _normalize_action_list(non_cos[0].get("false")) if not _is_cosmetic_action(x)]
        if m_fu and not t_sub and f_sub:
            fname = m_fu.group(1)
            clear_cells = []
            wall_blocks = []
            show_cells = []
            sets_flag = False
            ok_fu = True
            for fa in f_sub:
                if not isinstance(fa, dict):
                    ok_fu = False
                    break
                ft = fa.get("type")
                if ft == "setBlock":
                    num = str(fa.get("number", ""))
                    fid = fa.get("floorId")
                    fnum = floor_id_to_num.get(fid, floor_num) if fid is not None else floor_num
                    if fid is not None and fid not in floor_id_to_num:
                        ok_fu = False
                        break
                    locs = fa.get("loc") or []
                    if locs and isinstance(locs[0], int):
                        locs = [locs]
                    for loc in locs:
                        if not isinstance(loc, list) or len(loc) != 2:
                            ok_fu = False
                            break
                        pos = (fnum, int(loc[0]), int(loc[1]))
                        if num == "0":
                            clear_cells.append(pos)
                        else:
                            wall_blocks.append((pos, num))
                elif ft == "show":
                    fid = fa.get("floorId")
                    fnum = floor_id_to_num.get(fid, floor_num) if fid is not None else floor_num
                    if fid is not None and fid not in floor_id_to_num:
                        ok_fu = False
                        break
                    locs = fa.get("loc") or []
                    if locs and isinstance(locs[0], int):
                        locs = [locs]
                    for loc in locs:
                        if not isinstance(loc, list) or len(loc) != 2:
                            ok_fu = False
                            break
                        show_cells.append((fnum, int(loc[0]), int(loc[1])))
                elif (
                    ft == "setValue"
                    and fa.get("name") == f"flag:{fname}"
                    and fa.get("operator") in (None, "=")
                    and str(fa.get("value", "")).strip().lower() in ("true", "1")
                ):
                    sets_flag = True
                else:
                    ok_fu = False
                    break
            if ok_fu and sets_flag:
                return {
                    "kind": "flag_unlock_event",
                    "flag": fname,
                    "clear_cells": clear_cells,
                    "wall_blocks": wall_blocks,
                    "show_cells": show_cells,
                }

    # 12. searchBlock-gated open_door_talk (MT29 (6,2)):
    # if (core.searchBlock('tileId', 'fid').length > 0) { cosmetic (after folding init_flags) } else { open_door_talk }
    if (
        len(non_cos) == 1
        and isinstance(non_cos[0], dict)
        and non_cos[0].get("type") == "if"
    ):
        cond = _strip_outer_parens(re.sub(r"\s+", "", str(non_cos[0].get("condition", ""))))
        m_sb = re.fullmatch(r"core\.searchBlock\(['\"]([\w$]+)['\"],['\"]([\w$-]+)['\"]\)\.length>0", cond)
        if m_sb and m_sb.group(2) in floor_id_to_num:
            req_tid, req_fnum = m_sb.group(1), floor_id_to_num[m_sb.group(2)]
            t_sub = [x for x in _normalize_action_list(non_cos[0].get("true")) if not _is_cosmetic_action(x)]
            # Fold constant init_flags inside true branch
            t_folded = []
            for ta in t_sub:
                if isinstance(ta, dict) and ta.get("type") == "if":
                    ic = _strip_outer_parens(re.sub(r"\s+", "", str(ta.get("condition", ""))))
                    m_ic = re.fullmatch(r"flag:([\w$\u4e00-\u9fff]+)", ic)
                    if m_ic and m_ic.group(1) in init_f:
                        branch = ta.get("true") if init_f[m_ic.group(1)] else ta.get("false")
                        t_folded.extend(x for x in _normalize_action_list(branch) if not _is_cosmetic_action(x))
                        continue
                t_folded.append(ta)
            if not t_folded:
                sub_odt = compile_script_event(
                    non_cos[0].get("false"), at, floor_num, floor_id_to_num, maps_data, where, init_flags=init_f
                )
                if sub_odt is not None and sub_odt.get("kind") == "open_door_talk":
                    sub_odt["require_clear_tile"] = (req_fnum, req_tid)
                    return sub_odt
            else:
                sub_t = compile_script_event(
                    t_folded, at, floor_num, floor_id_to_num, maps_data, where, init_flags=init_f
                )
                sub_f = compile_script_event(
                    non_cos[0].get("false"), at, floor_num, floor_id_to_num, maps_data, where, init_flags=init_f
                )
                if (
                    sub_t is not None and sub_f is not None
                    and sub_t.get("kind") == "open_door_talk"
                    and sub_f.get("kind") == "open_door_talk"
                    and sub_t["open_doors"] == sub_f["open_doors"]
                    and sub_t["show_cells"] == sub_f["show_cells"]
                ):
                    return sub_f

    # 13. Scripted battle (MT32 (6,10)): setEnemy(eid, special=1), hide*, setBlock/move, battle(eid), move*, setEnemy(eid, special=0), hide(self)
    if any(isinstance(a, dict) and a.get("type") == "setEnemy" for a in non_cos) and any(
        isinstance(a, dict) and a.get("type") == "if" and "canBattle" in str(a.get("condition", ""))
        for a in non_cos
    ):
        overrides = {}
        reverted = set()
        battle_eid = None
        hide_cells = []
        sb_set_blocks = []
        hides_self = False
        ok_sb = True
        for a in non_cos:
            if not isinstance(a, dict):
                ok_sb = False
                break
            at_t = a.get("type")
            if at_t == "setEnemy":
                eid, fld, val = a.get("id"), a.get("name"), _parse_int_literal(a.get("value"))
                if not isinstance(eid, str) or fld != "special" or val is None:
                    ok_sb = False
                    break
                if battle_eid is None:
                    overrides[(eid, fld)] = val
                elif val == 0 and (eid, fld) in overrides:
                    reverted.add((eid, fld))
                else:
                    ok_sb = False
                    break
            elif at_t == "hide":
                locs = a.get("loc")
                if not locs:
                    hides_self = True
                else:
                    if isinstance(locs, list) and locs and isinstance(locs[0], int):
                        locs = [locs]
                    for loc in locs:
                        if not isinstance(loc, list) or len(loc) != 2:
                            ok_sb = False
                            break
                        hide_cells.append((floor_num, int(loc[0]), int(loc[1])))
            elif at_t == "setBlock":
                sb_set_blocks.append((str(a.get("number")), a.get("loc")))
                continue
            elif at_t == "move":
                continue
            elif at_t == "if":
                c_b = _strip_outer_parens(re.sub(r"\s+", "", str(a.get("condition", ""))))
                m_cb = re.fullmatch(r"core\.canBattle\(['\"]([\w$]+)['\"]\)", c_b)
                if not m_cb:
                    ok_sb = False
                    break
                ceid = m_cb.group(1)
                t_b = [x for x in _normalize_action_list(a.get("true")) if not _is_cosmetic_action(x)]
                f_b = [x for x in _normalize_action_list(a.get("false")) if not _is_cosmetic_action(x)]
                # Fold constant flag:开启特性 in false branch
                if len(f_b) == 1 and isinstance(f_b[0], dict) and f_b[0].get("type") == "if":
                    fc = _strip_outer_parens(re.sub(r"\s+", "", str(f_b[0].get("condition", ""))))
                    m_fc = re.search(r"flag:([\w$\u4e00-\u9fff]+)", fc)
                    if "&&" in fc and any(
                        init_f.get(m_x.group(1)) == 0
                        for m_x in re.finditer(r"(?<!!)flag:([\w$\u4e00-\u9fff]+)", fc)
                    ):
                        f_b = [x for x in _normalize_action_list(f_b[0].get("false")) if not _is_cosmetic_action(x)]
                if (
                    len(t_b) == 1 and isinstance(t_b[0], dict) and t_b[0].get("type") == "battle" and t_b[0].get("id") == ceid
                    and len(f_b) == 1 and isinstance(f_b[0], dict) and f_b[0].get("type") == "battle" and f_b[0].get("id") == ceid
                ):
                    battle_eid = ceid
                else:
                    ok_sb = False
                    break
            else:
                ok_sb = False
                break
        if (
            ok_sb
            and battle_eid is not None
            and hides_self
            and set(overrides.keys()) == reverted
            and all(num == battle_eid for num, _ in sb_set_blocks)
        ):
            return {
                "kind": "scripted_battle",
                "enemy_id": battle_eid,
                "overrides": {fld: val for (eid, fld), val in overrides.items() if eid == battle_eid},
                "hide_cells": hide_cells,
            }

    # 14. Conditional arena trigger (MT33 (10,5)):
    # setBlock(wall, loc)*, if (all getBlockCls(x,y)!=='enemys') { hide(self) } else { setBlock(specialDoor, locs), setValue(flag:F=true), hide(self) }
    if (
        len(non_cos) >= 1
        and isinstance(non_cos[-1], dict)
        and non_cos[-1].get("type") == "if"
        and all(_is_impassable_wall_setblock(x, maps_data) for x in non_cos[:-1])
    ):
        cond = _strip_outer_parens(re.sub(r"\s+", "", str(non_cos[-1].get("condition", ""))))
        clauses = _split_and_clauses(cond)
        if clauses and all(re.fullmatch(r"core\.getBlockCls\(\d+,\d+\)!==?['\"]enemys['\"]", c) for c in clauses):
            t_sub = [x for x in _normalize_action_list(non_cos[-1].get("true")) if not _is_cosmetic_action(x)]
            f_sub = [x for x in _normalize_action_list(non_cos[-1].get("false")) if not _is_cosmetic_action(x)]
            if len(t_sub) == 1 and isinstance(t_sub[0], dict) and t_sub[0].get("type") == "hide" and not t_sub[0].get("loc"):
                closed_doors = []
                set_flags = {}
                hides_self = False
                ok_ca = True
                for fa in f_sub:
                    if not isinstance(fa, dict):
                        ok_ca = False
                        break
                    ft = fa.get("type")
                    if ft == "setBlock" and str(fa.get("number")) == "specialDoor":
                        locs = fa.get("loc") or []
                        if locs and isinstance(locs[0], int):
                            locs = [locs]
                        for loc in locs:
                            if not isinstance(loc, list) or len(loc) != 2:
                                ok_ca = False
                                break
                            closed_doors.append((floor_num, int(loc[0]), int(loc[1])))
                    elif ft == "setValue" and str(fa.get("name", "")).startswith("flag:") and str(fa.get("value", "")).strip().lower() in ("true", "1"):
                        set_flags[fa["name"][5:]] = 1
                    elif ft == "hide" and not fa.get("loc"):
                        hides_self = True
                    else:
                        ok_ca = False
                        break
                if ok_ca and closed_doors and hides_self:
                    return {
                        "kind": "arena_trigger",
                        "closed_doors": closed_doors,
                        "opened_doors": [],
                        "spawned_blocks": {},
                        "moved_from": set(),
                        "cleared_cells": set(),
                        "set_flags": set_flags,
                    }

    # 15. Battle gauntlet (MT40 (6,7)): setEnemy(special=1)*, function(coord loop), setEnemy(special=0)*, setBlock(loot)*, setValue(flag=true)?, show*, hide(self)
    if any(isinstance(a, dict) and a.get("type") == "function" and "core.insertAction(todo)" in str(a.get("function", "")) for a in non_cos):
        overrides = {}
        reverted = set()
        gauntlet_coords = None
        spawn_blocks = {}
        set_flags = {}
        show_cells = []
        hides_self = False
        ok_bg = True
        for a in non_cos:
            if not isinstance(a, dict):
                ok_bg = False
                break
            at_t = a.get("type")
            if at_t == "setEnemy":
                eid, fld, val = a.get("id"), a.get("name"), _parse_int_literal(a.get("value"))
                if not isinstance(eid, str) or fld != "special" or val is None:
                    ok_bg = False
                    break
                if gauntlet_coords is None:
                    overrides[eid] = val
                elif val == 0 and eid in overrides:
                    reverted.add(eid)
                else:
                    ok_bg = False
                    break
            elif at_t == "function" and gauntlet_coords is None:
                gauntlet_coords = _extract_gauntlet_coords(a.get("function", ""), at[1], at[2])
                if gauntlet_coords is None:
                    ok_bg = False
                    break
            elif at_t == "setBlock":
                num = a.get("number")
                locs = a.get("loc") or []
                if locs and isinstance(locs[0], int):
                    locs = [locs]
                for loc in locs:
                    if not isinstance(loc, list) or len(loc) != 2:
                        ok_bg = False
                        break
                    spawn_blocks[(floor_num, int(loc[0]), int(loc[1]))] = num
            elif at_t == "setValue" and str(a.get("name", "")).startswith("flag:") and a.get("operator") in (None, "="):
                vs = str(a.get("value", "")).strip().lower()
                if vs in ("true", "1", "false", "0"):
                    set_flags[a["name"][5:]] = 1 if vs in ("true", "1") else 0
                else:
                    ok_bg = False
                    break
            elif at_t == "show":
                locs = a.get("loc") or []
                if locs and isinstance(locs[0], int):
                    locs = [locs]
                for loc in locs:
                    if not isinstance(loc, list) or len(loc) != 2:
                        ok_bg = False
                        break
                    show_cells.append((floor_num, int(loc[0]), int(loc[1])))
            elif at_t == "hide":
                locs = a.get("loc")
                if not locs or locs == [[at[1], at[2]]] or locs == [at[1], at[2]]:
                    hides_self = True
                else:
                    ok_bg = False
                    break
            else:
                ok_bg = False
                break
        if ok_bg and gauntlet_coords and hides_self and set(overrides.keys()) == reverted:
            return {
                "kind": "battle_gauntlet",
                "enemy_coords": [(floor_num, cx, cy) for cx, cy in gauntlet_coords],
                "special_override": overrides,
                "spawn_blocks": spawn_blocks,
                "set_flags": set_flags,
                "show_cells": show_cells,
            }

    # 16. Conditional spawn enemy (MT41 (10,2)):
    # if (flag:F==1 && status:x===X && status:y===Y && core.hasVisitedFloor(fid)) { setBlock(num), setValue(flag:F=2) } else { [] }
    if (
        len(non_cos) == 1
        and isinstance(non_cos[0], dict)
        and non_cos[0].get("type") == "if"
        and not [x for x in _normalize_action_list(non_cos[0].get("false")) if not _is_cosmetic_action(x)]
    ):
        cond = _strip_outer_parens(re.sub(r"\s+", "", str(non_cos[0].get("condition", ""))))
        t_sub = [x for x in _normalize_action_list(non_cos[0].get("true")) if not _is_cosmetic_action(x)]
        csf_fnames = []
        ok_csf_cond = "||" not in cond
        if ok_csf_cond:
            csf_clauses = _split_and_clauses(cond)
            if not csf_clauses:
                ok_csf_cond = False
            for cl in csf_clauses:
                m_f1 = re.fullmatch(r"flag:([\w$\u4e00-\u9fff]+)===?1", cl)
                if m_f1:
                    csf_fnames.append(m_f1.group(1))
                elif re.fullmatch(r"status:[xy]===?\d+", cl):
                    continue
                elif re.fullmatch(r"core\.hasVisitedFloor\(['\"][\w$]+['\"]\)", cl):
                    continue
                else:
                    ok_csf_cond = False
                    break
        if ok_csf_cond and len(csf_fnames) == 1 and len(t_sub) == 2:
            fname = csf_fnames[0]
            a0, a1 = t_sub[0], t_sub[1]
            if (
                isinstance(a0, dict) and a0.get("type") == "setBlock" and not a0.get("loc")
                and isinstance(a1, dict) and a1.get("type") == "setValue"
                and a1.get("name") == f"flag:{fname}"
                and _parse_int_literal(a1.get("value")) == 2
            ):
                return {
                    "kind": "conditional_spawn_enemy",
                    "req_flag": fname,
                    "block_num": a0.get("number"),
                }

    # 17. Cutscene hide (MT42 (5,10)): move(NPC)+setBlock(temp)+pure_ui_fn+hide(temp & moved NPC)+hide(self)
    if any(isinstance(a, dict) and a.get("type") == "hide" and not a.get("loc") for a in non_cos) and any(
        isinstance(a, dict) and a.get("type") == "setBlock" for a in non_cos
    ):
        spawned_cs = set()
        moved_cs_dests = {}  # dest -> src
        hidden_cs = set()
        hides_self = False
        ok_cs = True
        for a in non_cos:
            if not isinstance(a, dict):
                ok_cs = False
                break
            at_t = a.get("type")
            if at_t == "setBlock":
                locs = a.get("loc") or []
                if locs and isinstance(locs[0], int):
                    locs = [locs]
                for loc in locs:
                    if not isinstance(loc, list) or len(loc) != 2:
                        ok_cs = False
                        break
                    spawned_cs.add((int(loc[0]), int(loc[1])))
            elif at_t == "move":
                loc = a.get("loc")
                if not isinstance(loc, list) or len(loc) != 2:
                    ok_cs = False
                    break
                dst = _apply_move_steps(int(loc[0]), int(loc[1]), a.get("steps"))
                if dst is None:
                    ok_cs = False
                    break
                if a.get("keep"):
                    moved_cs_dests[dst] = (int(loc[0]), int(loc[1]))
            elif at_t == "function":
                fn_s = a.get("function", "")
                uok, _ = is_pure_ui_function(fn_s)
                if not uok and not _is_pure_animate_flash_fn(fn_s):
                    ok_cs = False
                    break
            elif at_t == "hide":
                locs = a.get("loc")
                if not locs:
                    hides_self = True
                else:
                    if isinstance(locs, list) and locs and isinstance(locs[0], int):
                        locs = [locs]
                    for loc in locs:
                        if not isinstance(loc, list) or len(loc) != 2:
                            ok_cs = False
                            break
                        hidden_cs.add((int(loc[0]), int(loc[1])))
            else:
                ok_cs = False
                break
        if ok_cs and hides_self and spawned_cs.issubset(hidden_cs) and set(moved_cs_dests.keys()).issubset(hidden_cs):
            return {
                "kind": "cutscene_hide",
                "hide_cells": [(floor_num, p[0], p[1]) for p in moved_cs_dests.values()],
            }

    # 18. Conditional door trap (MT43 (8,1)):
    # if (blockId:x,y==='yellowDoor') { if (item:yellowKey>=1) { openDoor(needKey), setBlock(0), show } }
    # else { if (blockId:ex,ey==='enemyId') { close walls + move enemy + hide(self) } }
    if (
        len(non_cos) == 1
        and isinstance(non_cos[0], dict)
        and non_cos[0].get("type") == "if"
    ):
        c0 = _strip_outer_parens(re.sub(r"\s+", "", str(non_cos[0].get("condition", ""))))
        m_dt = re.fullmatch(rf"blockId:{at[1]},{at[2]}===['\"](yellowDoor|blueDoor|redDoor)['\"]", c0)
        if m_dt:
            t_sub = [x for x in _normalize_action_list(non_cos[0].get("true")) if not _is_cosmetic_action(x)]
            f_sub = [x for x in _normalize_action_list(non_cos[0].get("false")) if not _is_cosmetic_action(x)]
            if (
                len(t_sub) == 1 and isinstance(t_sub[0], dict) and t_sub[0].get("type") == "if"
                and len(f_sub) == 1 and isinstance(f_sub[0], dict) and f_sub[0].get("type") == "if"
            ):
                cf = _strip_outer_parens(re.sub(r"\s+", "", str(f_sub[0].get("condition", ""))))
                m_ge = re.fullmatch(r"blockId:(\d+),(\d+)===['\"]([\w$]+)['\"]", cf)
                if m_ge and not [x for x in _normalize_action_list(f_sub[0].get("false")) if not _is_cosmetic_action(x)]:
                    door_id = m_dt.group(1)
                    key_id = door_id.replace("Door", "Key")
                    ct = _strip_outer_parens(re.sub(r"\s+", "", str(t_sub[0].get("condition", ""))))
                    at_xy = [at[1], at[2]]
                    ok_dt = (
                        bool(re.fullmatch(rf"item:{key_id}(?:>=1|>0)", ct))
                        and not [x for x in _normalize_action_list(t_sub[0].get("false")) if not _is_cosmetic_action(x)]
                    )
                    has_open_door = False
                    if ok_dt:
                        for ta in _normalize_action_list(t_sub[0].get("true")):
                            if _is_cosmetic_action(ta):
                                continue
                            if not isinstance(ta, dict):
                                ok_dt = False
                                break
                            tt = ta.get("type")
                            tloc = ta.get("loc")
                            if tt == "openDoor" and ta.get("needKey") is True and (not tloc or tloc == at_xy):
                                has_open_door = True
                            elif tt == "setBlock" and str(ta.get("number")) == "0" and (not tloc or tloc == at_xy or tloc == [at_xy]):
                                continue
                            elif tt == "show" and (not tloc or tloc == at_xy or tloc == [at_xy]):
                                continue
                            else:
                                ok_dt = False
                                break
                    has_hide_self = False
                    if ok_dt and has_open_door:
                        for fa in _normalize_action_list(f_sub[0].get("true")):
                            if _is_cosmetic_action(fa):
                                continue
                            if not isinstance(fa, dict):
                                ok_dt = False
                                break
                            ft = fa.get("type")
                            if _is_impassable_wall_setblock(fa, maps_data):
                                continue
                            elif ft in ("closeDoor", "move"):
                                continue
                            elif ft == "hide" and not fa.get("loc"):
                                has_hide_self = True
                            else:
                                ok_dt = False
                                break
                    if ok_dt and has_open_door and has_hide_self:
                        return {
                            "kind": "conditional_door_trap",
                            "door_id": door_id,
                            "guard_enemy": (floor_num, int(m_ge.group(1)), int(m_ge.group(2))),
                        }

    # 19. Boss spawn talk (MT50 (6,5)): hide(self), setEnemy(eid, field=val)*, setBlock(eid, self), show(self), setValue(flag=true)?
    if any(isinstance(a, dict) and a.get("type") == "setEnemy" for a in non_cos) and any(
        isinstance(a, dict) and a.get("type") == "setBlock" and not a.get("loc") for a in non_cos
    ):
        boss_eid = None
        overrides = {}
        set_flags = {}
        hides_self = False
        shows_self = False
        ok_bs = True
        for a in non_cos:
            if not isinstance(a, dict):
                ok_bs = False
                break
            at_t = a.get("type")
            if at_t == "hide" and not a.get("loc"):
                hides_self = True
            elif at_t == "show" and not a.get("loc"):
                shows_self = True
            elif at_t == "setEnemy":
                eid, fld, val = a.get("id"), a.get("name"), _parse_int_literal(a.get("value"))
                if not isinstance(eid, str) or fld not in ("hp", "atk", "def", "special") or val is None:
                    ok_bs = False
                    break
                overrides[fld] = val
                boss_eid = eid
            elif at_t == "setBlock" and not a.get("loc"):
                if boss_eid is not None and str(a.get("number")) != boss_eid:
                    ok_bs = False
                    break
                boss_eid = str(a.get("number"))
            elif at_t == "setValue" and str(a.get("name", "")).startswith("flag:") and a.get("operator") in (None, "="):
                vs = str(a.get("value", "")).strip().lower()
                if vs in ("true", "1", "false", "0"):
                    set_flags[a["name"][5:]] = 1 if vs in ("true", "1") else 0
                else:
                    ok_bs = False
                    break
            else:
                ok_bs = False
                break
        if ok_bs and boss_eid is not None and hides_self and shows_self:
            return {
                "kind": "boss_spawn_talk",
                "enemy_id": boss_eid,
                "overrides": overrides,
                "set_flags": set_flags,
            }

    return None


def compile_one_way_secret_wall_tile(tile, floor_id, at):
    """Compile a maps.js tile with a one-way single-use secret-wall `event` + `outEvent`.

    Matches:
      event: [switch(core.status.floorId) { case '<fid>': if (status:direction==='<dir>') { moveHero ['<dir>:1'] } else { hide, closeDoor } }]
      outEvent: [hide, closeDoor]
    Returns {'dir': <dir>} or None (Fail-Closed).
    """
    if not isinstance(tile, dict):
        return None
    ev = [a for a in _normalize_action_list(tile.get("event")) if not _is_cosmetic_action(a)]
    out_ev = [a for a in _normalize_action_list(tile.get("outEvent")) if not _is_cosmetic_action(a)]
    if len(ev) != 1 or not isinstance(ev[0], dict) or ev[0].get("type") != "switch":
        return None
    if re.sub(r"\s+", "", str(ev[0].get("condition", ""))) != "core.status.floorId":
        return None
    # Verify outEvent is purely [hide(self), closeDoor(self)]
    if (
        len(out_ev) != 2
        or not isinstance(out_ev[0], dict) or out_ev[0].get("type") != "hide" or out_ev[0].get("loc")
        or not isinstance(out_ev[1], dict) or out_ev[1].get("type") != "closeDoor" or out_ev[1].get("loc")
    ):
        return None
    cases = ev[0].get("caseList")
    if not isinstance(cases, list):
        return None
    matched_action = None
    for c in cases:
        if not isinstance(c, dict):
            return None
        cval = str(c.get("case", "")).strip()
        if cval in (f"'{floor_id}'", f'"{floor_id}"'):
            matched_action = [a for a in _normalize_action_list(c.get("action")) if not _is_cosmetic_action(a)]
            break
    if not matched_action or len(matched_action) != 1 or not isinstance(matched_action[0], dict):
        return None
    if_act = matched_action[0]
    if if_act.get("type") != "if":
        return None
    cond = _strip_outer_parens(re.sub(r"\s+", "", str(if_act.get("condition", ""))))
    m_dir = re.fullmatch(r"status:direction===['\"](up|down|left|right)['\"]", cond)
    if not m_dir:
        return None
    d = m_dir.group(1)
    t_acts = [a for a in _normalize_action_list(if_act.get("true")) if not _is_cosmetic_action(a)]
    f_acts = [a for a in _normalize_action_list(if_act.get("false")) if not _is_cosmetic_action(a)]
    if (
        len(t_acts) != 1 or not isinstance(t_acts[0], dict)
        or t_acts[0].get("type") != "moveHero"
        or t_acts[0].get("steps") != [f"{d}:1"]
    ):
        return None
    if (
        len(f_acts) != 2
        or not isinstance(f_acts[0], dict) or f_acts[0].get("type") != "hide"
        or not isinstance(f_acts[1], dict) or f_acts[1].get("type") != "closeDoor"
    ):
        return None
    return {"dir": d}


def compile_after_battle_script(raw_actions, floor_num, floor_id_to_num, where, init_flags=None):
    """Compile general deterministic afterBattle scripts (guard counter, loot/door/show/hide/closeDoor)."""
    init_f = init_flags or {}
    raw_list = [a for a in _normalize_action_list(raw_actions) if not _is_cosmetic_action(a)]
    if not raw_list:
        return None
    # Fold constant init_flags `if (flag:F)` branches
    acts = []
    for a in raw_list:
        if isinstance(a, dict) and a.get("type") == "if":
            ic = _strip_outer_parens(re.sub(r"\s+", "", str(a.get("condition", ""))))
            m_ic = re.fullmatch(r"flag:([\w$\u4e00-\u9fff]+)", ic)
            if m_ic and m_ic.group(1) in init_f:
                branch = a.get("true") if init_f[m_ic.group(1)] else a.get("false")
                acts.extend(x for x in _normalize_action_list(branch) if not _is_cosmetic_action(x))
                continue
        acts.append(a)
    if not acts:
        return None
    open_doors = []
    close_doors = []
    spawn_blocks = {}  # (f, x, y) -> block_num_or_id
    clear_blocks = []  # (f, x, y) setBlock(0) targets for Fail-Closed verification
    show_cells = []
    hide_cells = []
    set_flags = {}
    inc_gates = []  # (flag_name, threshold, [door_pos, ...])
    pending_inc = None

    for a in acts:
        if not isinstance(a, dict):
            return None
        at_t = a.get("type")
        if at_t in ("setValue", "addValue"):
            nm = a.get("name", "")
            op = "+=" if at_t == "addValue" else a.get("operator")
            vs = str(a.get("value", "")).strip().lower()
            if isinstance(nm, str) and nm.startswith("flag:"):
                if op == "+=" and vs == "1":
                    pending_inc = nm[5:]
                    continue
                if op in (None, "=") and vs in ("true", "false", "0", "1"):
                    set_flags[nm[5:]] = 1 if vs in ("true", "1") else 0
                    continue
            return None
        if at_t == "if" and pending_inc is None:
            # Guard toggle/counter pattern: if (flag:X) or if (flag:X == N) { openDoor... } else { flag:X += 1 | = true | = 1 }
            cond = _strip_outer_parens(re.sub(r"\s+", "", str(a.get("condition", ""))))
            m_f = re.fullmatch(r"flag:([\w$]+)", cond)
            m_fn = re.fullmatch(r"flag:([\w$]+)(?:===|==|>=)(\d+)", cond)
            if m_f:
                fname, thr = m_f.group(1), 2
            elif m_fn and int(m_fn.group(2)) >= 1:
                fname, thr = m_fn.group(1), int(m_fn.group(2)) + 1
            else:
                return None
            f_acts = [x for x in _normalize_action_list(a.get("false")) if not _is_cosmetic_action(x)]
            if len(f_acts) != 1 or not isinstance(f_acts[0], dict):
                return None
            fa = f_acts[0]
            fa_t = fa.get("type")
            fa_op = "+=" if fa_t == "addValue" else fa.get("operator")
            fa_val = str(fa.get("value", "")).strip().lower()
            if not (
                fa_t in ("setValue", "addValue")
                and fa.get("name") == f"flag:{fname}"
                and ((fa_op == "+=" and fa_val == "1") or (thr == 2 and fa_op in (None, "=") and fa_val in ("true", "1")))
            ):
                return None
            t_doors = []
            for ta in _normalize_action_list(a.get("true")):
                if _is_cosmetic_action(ta):
                    continue
                if not isinstance(ta, dict) or ta.get("type") != "openDoor":
                    return None
                loc = ta.get("loc")
                fid = ta.get("floorId")
                fnum = floor_id_to_num.get(fid, floor_num) if fid is not None else floor_num
                if not isinstance(loc, list) or len(loc) != 2:
                    return None
                t_doors.append((fnum, int(loc[0]), int(loc[1])))
            if not t_doors:
                return None
            inc_gates.append((fname, thr, t_doors))
            continue
        if at_t == "if" and pending_inc is not None:
            cond = _strip_outer_parens(re.sub(r"\s+", "", str(a.get("condition", ""))))
            m_g = re.fullmatch(rf"flag:{re.escape(pending_inc)}(?:===|==|>=)(\d+)", cond)
            if not m_g:
                return None
            thr = int(m_g.group(1))
            if [x for x in _normalize_action_list(a.get("false")) if not _is_cosmetic_action(x)]:
                return None
            t_doors = []
            for ta in _normalize_action_list(a.get("true")):
                if _is_cosmetic_action(ta):
                    continue
                if not isinstance(ta, dict) or ta.get("type") != "openDoor":
                    return None
                loc = ta.get("loc")
                fid = ta.get("floorId")
                fnum = floor_id_to_num.get(fid, floor_num) if fid is not None else floor_num
                if not isinstance(loc, list) or len(loc) != 2:
                    return None
                t_doors.append((fnum, int(loc[0]), int(loc[1])))
            if not t_doors:
                return None
            inc_gates.append((pending_inc, thr, t_doors))
            pending_inc = None
            continue
        if at_t == "openDoor":
            loc = a.get("loc")
            fid = a.get("floorId")
            fnum = floor_id_to_num.get(fid, floor_num) if fid is not None else floor_num
            if not isinstance(loc, list) or len(loc) != 2:
                return None
            open_doors.append((fnum, int(loc[0]), int(loc[1])))
            continue
        if at_t == "closeDoor":
            loc = a.get("loc")
            fid = a.get("floorId")
            fnum = floor_id_to_num.get(fid, floor_num) if fid is not None else floor_num
            if not isinstance(loc, list) or len(loc) != 2:
                return None
            close_doors.append((fnum, int(loc[0]), int(loc[1])))
            continue
        if at_t == "setBlock":
            num = a.get("number")
            locs = a.get("loc") or []
            if locs and isinstance(locs[0], int):
                locs = [locs]
            fid = a.get("floorId")
            fnum = floor_id_to_num.get(fid, floor_num) if fid is not None else floor_num
            for loc in locs:
                if not isinstance(loc, list) or len(loc) != 2:
                    return None
                pos = (fnum, int(loc[0]), int(loc[1]))
                if str(num) == "0":
                    clear_blocks.append(pos)
                else:
                    spawn_blocks[pos] = num
            continue
        if at_t == "show":
            locs = a.get("loc") or []
            if locs and isinstance(locs[0], int):
                locs = [locs]
            fid = a.get("floorId")
            fnum = floor_id_to_num.get(fid, floor_num) if fid is not None else floor_num
            for loc in locs:
                if not isinstance(loc, list) or len(loc) != 2:
                    return None
                show_cells.append((fnum, int(loc[0]), int(loc[1])))
            continue
        if at_t == "hide":
            locs = a.get("loc")
            if not locs:
                continue
            if isinstance(locs, list) and locs and isinstance(locs[0], int):
                locs = [locs]
            fid = a.get("floorId")
            fnum = floor_id_to_num.get(fid, floor_num) if fid is not None else floor_num
            for loc in locs:
                if not isinstance(loc, list) or len(loc) != 2:
                    return None
                hide_cells.append((fnum, int(loc[0]), int(loc[1])))
            continue
        return None

    if pending_inc is not None:
        return None
    if not (open_doors or close_doors or spawn_blocks or clear_blocks or show_cells or hide_cells or set_flags or inc_gates):
        return None
    return {
        "open_doors": open_doors,
        "close_doors": close_doors,
        "spawn_blocks": spawn_blocks,
        "clear_blocks": clear_blocks,
        "show_cells": show_cells,
        "hide_cells": hide_cells,
        "set_flags": set_flags,
        "inc_gates": inc_gates,
    }


def _is_valid_ranking_alt_actions(actions, depth=0):
    """Recursively validate alternate ranking choices in MT50 win menu (no stat/item mutations)."""
    if depth > 4:
        return False
    for a in _normalize_action_list(actions):
        if _is_cosmetic_action(a):
            continue
        if not isinstance(a, dict):
            return False
        t = a.get("type")
        if t == "break":
            continue
        if t == "setValue":
            name = str(a.get("name", ""))
            op = a.get("operator")
            if name.startswith("flag:") and op in (None, "", "="):
                continue
            if name == "status:hp" and op in (None, "", "=") and a.get("norefresh") is True:
                continue
            return False
        if t == "choices":
            sub_chs = a.get("choices") or []
            if not sub_chs or not all(
                isinstance(sc, dict) and _is_valid_ranking_alt_actions(sc.get("action"), depth + 1)
                for sc in sub_chs
            ):
                return False
            continue
        if t == "function":
            fn_s = strip_js_comments(str(a.get("function", "")))
            if re.search(
                r"\b(?:setStatus|addStatus|setItem|addItem|removeItem|useItem|openDoor|closeDoor|"
                r"setBlock|changeFloor|setEnemy|eval|Function|Math\.random|win|lose|restart)\b",
                fn_s,
            ):
                return False
            if re.search(r"\bhero\.(?:hpmax|atk|def|mdef|money|exp|lv)\s*[+\-*/%]?=", fn_s):
                return False
            if re.search(r"\bhero\.hp\s*[+\-*/%]=", fn_s):
                return False
            continue
        return False
    return True


def is_ranking_win_after_battle(raw_actions, init_flags=None):
    """Return True if afterBattle is a deterministic win sequence with a UI ranking-choice menu."""
    init_f = init_flags or {}
    acts = [a for a in _normalize_action_list(raw_actions) if not _is_cosmetic_action(a)]
    if not acts:
        return False
    has_win = False
    for a in acts:
        if not isinstance(a, dict):
            return False
        at_t = a.get("type")
        if at_t == "win":
            has_win = True
            continue
        if at_t == "if":
            ic = _strip_outer_parens(re.sub(r"\s+", "", str(a.get("condition", ""))))
            m_ic = re.fullmatch(r"flag:([\w$\u4e00-\u9fff]+)", ic)
            if not m_ic:
                return False
            # Both branches must only set UI flags or win
            for bkey in ("true", "false"):
                for ba in _normalize_action_list(a.get(bkey)):
                    if _is_cosmetic_action(ba):
                        continue
                    if not isinstance(ba, dict):
                        return False
                    bt = ba.get("type")
                    if bt == "win":
                        continue
                    if bt == "setValue" and str(ba.get("name", "")).startswith("flag:"):
                        continue
                    if bt == "if" and m_ic.group(1) in init_f and init_f[m_ic.group(1)] == 0 and bkey == "true":
                        continue
                    return False
            continue
        if at_t == "while":
            w_acts = [x for x in _normalize_action_list(a.get("data")) if not _is_cosmetic_action(x)]
            if len(w_acts) != 1 or not isinstance(w_acts[0], dict) or w_acts[0].get("type") != "choices":
                return False
            chs = w_acts[0].get("choices") or []
            if not chs or not isinstance(chs[0], dict):
                return False
            # Option 0 (default HP ranking) must only set UI flag(s) and break
            opt0_acts = [x for x in _normalize_action_list(chs[0].get("action")) if not _is_cosmetic_action(x)]
            if not opt0_acts or not any(isinstance(x, dict) and x.get("type") == "break" for x in opt0_acts):
                return False
            for oa in opt0_acts:
                if not isinstance(oa, dict):
                    return False
                if oa.get("type") == "break":
                    continue
                if oa.get("type") == "setValue" and str(oa.get("name", "")).startswith("flag:") and oa.get("operator") in (None, "", "="):
                    continue
                return False
            for alt_ch in chs[1:]:
                if not isinstance(alt_ch, dict) or not _is_valid_ranking_alt_actions(alt_ch.get("action")):
                    return False
            continue
        return False
    return has_win


def compile_auto_event_page(page, ax, ay, floor_num, bounds, common_events, where):
    """Compile autoEvent page supporting:
    1. flag:X === N -> openDoor(s)
    2. clear_cells / forbid_cells -> openDoor(s) and/or setBlock(s) + optional hide
    3. clear_cells / forbid_cells -> setEnemy(hp/atk/def /= N) (enemy_stat_scale)
    """
    if not isinstance(page, dict) or page.get("multiExecute"):
        return None
    extra_keys = set(page) - {
        "condition", "currentFloor", "priority", "delayExecute", "multiExecute", "data",
    }
    if extra_keys:
        return None
    cond_raw = re.sub(r"\s+", "", str(page.get("condition", "")))
    cond = _strip_outer_parens(cond_raw)
    p_acts = [a for a in _normalize_action_list(page.get("data")) if not _is_cosmetic_action(a)]
    if not p_acts:
        return None

    # Parse condition clauses first (or flag_threshold)
    m_flag = re.fullmatch(r"flag:([\w$\u4e00-\u9fff]+)(?:===|==|>=)(\d+)", cond)

    # Check enemy_stat_scale actions (e.g. MT49 autoEvent['1,1']):
    if any(isinstance(pa, dict) and pa.get("type") == "setEnemy" for pa in p_acts):
        enemy_id = None
        divisors = {}
        ui_flags = set()
        ok_es = True
        for pa in p_acts:
            if not isinstance(pa, dict):
                ok_es = False
                break
            pt = pa.get("type")
            if pt == "setEnemy":
                eid = pa.get("id")
                fld = pa.get("name")
                op = pa.get("operator")
                iv = _parse_int_literal(pa.get("value"))
                if not isinstance(eid, str) or fld not in ("hp", "atk", "def") or op != "/=" or iv is None or iv < 2:
                    ok_es = False
                    break
                if enemy_id is None:
                    enemy_id = eid
                elif enemy_id != eid:
                    ok_es = False
                    break
                divisors[fld] = iv
            elif pt == "update":
                continue
            elif pt == "if":
                # Allow unread UI/ending flag toggle: if (flag:X) { setValue(flag:Y=true) } else { [] }
                ic = _strip_outer_parens(re.sub(r"\s+", "", str(pa.get("condition", ""))))
                f_b = [x for x in _normalize_action_list(pa.get("false")) if not _is_cosmetic_action(x)]
                t_b = [x for x in _normalize_action_list(pa.get("true")) if not _is_cosmetic_action(x)]
                if (
                    re.fullmatch(r"flag:[\w$\u4e00-\u9fff]+", ic)
                    and not f_b
                    and all(
                        isinstance(x, dict) and x.get("type") == "setValue" and str(x.get("name", "")).startswith("flag:")
                        for x in t_b
                    )
                ):
                    for x in t_b:
                        ui_flags.add(x["name"][5:])
                    continue
                ok_es = False
                break
            else:
                ok_es = False
                break
        if ok_es and enemy_id is not None and divisors:
            clauses = _split_and_clauses(cond)
            req_clear = []
            forbid_clear = []
            for cl in clauses:
                m_null = re.fullmatch(r"core\.getBlock(?:Id)?\((\d+),(\d+)\)===?null", cl)
                m_alive = re.fullmatch(r"core\.getBlockId\((\d+),(\d+)\)===?['\"]([\w$]+)['\"]", cl)
                if m_null:
                    cx, cy = int(m_null.group(1)), int(m_null.group(2))
                    if (cx, cy) not in bounds:
                        return None
                    req_clear.append((floor_num, cx, cy))
                elif m_alive:
                    cx, cy = int(m_alive.group(1)), int(m_alive.group(2))
                    if (cx, cy) not in bounds:
                        return None
                    forbid_clear.append((floor_num, cx, cy))
                else:
                    return None
            if req_clear:
                return {
                    "kind": "enemy_stat_scale",
                    "enemy_id": enemy_id,
                    "divisors": divisors,
                    "req_clear_cells": req_clear,
                    "forbid_clear_cells": forbid_clear,
                    "ui_flags": ui_flags,
                    "door_pos": (floor_num, ax, ay),
                }
        return None

    # Parse actions: openDoor(s), setBlock(s), optional hide
    door_positions = []
    spawn_blocks = []
    hide_cells = []
    for pa in p_acts:
        if not isinstance(pa, dict):
            return None
        pt = pa.get("type")
        if pt == "openDoor":
            if pa.get("needKey"):
                return None
            loc = pa.get("loc")
            if loc is None:
                door_positions.append((floor_num, ax, ay))
            elif isinstance(loc, list) and len(loc) == 2:
                door_positions.append((floor_num, int(loc[0]), int(loc[1])))
            else:
                return None
        elif pt == "setBlock":
            num = pa.get("number")
            locs = pa.get("loc")
            if locs is None:
                spawn_blocks.append(((floor_num, ax, ay), num))
            elif isinstance(locs, list) and len(locs) == 2 and isinstance(locs[0], int):
                spawn_blocks.append(((floor_num, int(locs[0]), int(locs[1])), num))
            elif isinstance(locs, list) and all(isinstance(x, list) and len(x) == 2 for x in locs):
                for loc in locs:
                    spawn_blocks.append(((floor_num, int(loc[0]), int(loc[1])), num))
            else:
                return None
        elif pt == "hide":
            locs = pa.get("loc") or [[ax, ay]]
            if isinstance(locs, list) and locs and isinstance(locs[0], int):
                locs = [locs]
            for loc in locs:
                if not isinstance(loc, list) or len(loc) != 2:
                    return None
                hide_cells.append((floor_num, int(loc[0]), int(loc[1])))
        else:
            return None
    if not door_positions and not spawn_blocks:
        return None

    # Condition kind A: flag:X === N
    if m_flag and int(m_flag.group(2)) >= 1 and len(door_positions) == 1 and not spawn_blocks:
        return {
            "kind": "flag_threshold",
            "flag": m_flag.group(1),
            "threshold": int(m_flag.group(2)),
            "door_pos": door_positions[0],
        }

    # Condition kind B/C: conjunction of flag:X, getBlockCls!=='enemys', getBlock(Id)===null, getBlock!==null
    clauses = _split_and_clauses(cond)
    if not clauses:
        return None
    req_flags = []
    req_clear_cells = []
    forbid_clear_cells = []
    for cl in clauses:
        m_f = re.fullmatch(r"flag:([\w$\u4e00-\u9fff]+)", cl)
        if m_f:
            req_flags.append(m_f.group(1))
            continue
        m_cls = re.fullmatch(r"core\.getBlockCls\((\d+),(\d+)\)!==?['\"]enemys['\"]", cl)
        if m_cls:
            cx, cy = int(m_cls.group(1)), int(m_cls.group(2))
            if (cx, cy) not in bounds:
                return None
            req_clear_cells.append((floor_num, cx, cy))
            continue
        m_id = re.fullmatch(r"core\.getBlock(?:Id)?\((\d+),(\d+)\)===?null", cl)
        if m_id:
            cx, cy = int(m_id.group(1)), int(m_id.group(2))
            if (cx, cy) not in bounds:
                return None
            req_clear_cells.append((floor_num, cx, cy))
            continue
        m_ne = re.fullmatch(r"core\.getBlock(?:Id)?\((\d+),(\d+)\)!==?null", cl)
        if m_ne:
            cx, cy = int(m_ne.group(1)), int(m_ne.group(2))
            if (cx, cy) not in bounds:
                return None
            forbid_clear_cells.append((floor_num, cx, cy))
            continue
        return None

    if not req_clear_cells:
        return None
    return {
        "kind": "clear_cells_gate",
        "req_flags": req_flags,
        "req_clear_cells": req_clear_cells,
        "forbid_clear_cells": forbid_clear_cells,
        "door_pos": door_positions[0] if door_positions else (floor_num, ax, ay),
        "door_positions": door_positions,
        "spawn_block": spawn_blocks[0] if len(spawn_blocks) == 1 else None,
        "spawn_blocks": spawn_blocks,
        "hide_cells": hide_cells,
    }


def parse_plugin_system_events(plugins_source):
    """Extract deterministic core.registerSystemEvent('<trigger>', ...) -> commonEvent dispatch specs."""
    specs = {}
    if isinstance(plugins_source, str):
        sources = [plugins_source]
    elif isinstance(plugins_source, dict):
        sources = [v for v in plugins_source.values() if isinstance(v, str)]
    else:
        return specs
    pattern = re.compile(
        r"""core\.registerSystemEvent\(\s*['"]([\w$-]+)['"]\s*,\s*function\s*\(\s*data\s*,\s*callback\s*\)\s*\{(.*?)\}\s*\)\s*;""",
        re.DOTALL,
    )
    for src in sources:
        if "registerSystemEvent" not in src:
            continue
        for m in pattern.finditer(src):
            trig = m.group(1)
            body = m.group(2)
            # Remove single-line comments and trailing `if (callback) callback();`
            clean = re.sub(r"//[^\n]*", "", body).strip()
            clean_no_cb = re.sub(r"if\s*\(\s*callback\s*\)\s*callback\s*\(\s*\)\s*;?", "", clean).strip()
            # Pattern A: direct commonEvent insert with [a, b, c, 0]
            m_dir = re.search(
                r"""var\s+a\s*=\s*parseInt\(core\.status\.floorId\.substring\(2\)\)\s*;.*?"""
                r"""core\.insertAction\(\s*\[\s*\{\s*['"]type['"]\s*:\s*['"]insert['"]\s*,\s*['"]name['"]\s*:\s*['"]([^'"]+)['"]\s*,\s*['"]args['"]\s*:\s*\[\s*a\s*,\s*b\s*,\s*c\s*,\s*(\d+)\s*\]\s*\}\s*,?\s*\]\s*\)""",
                clean_no_cb,
                re.DOTALL,
            )
            if m_dir and "if (" not in clean_no_cb and "if(" not in clean_no_cb:
                specs[trig] = {
                    "kind": "direct_common",
                    "common_name": m_dir.group(1),
                    "arg4": int(m_dir.group(2)),
                }
                continue
            # Pattern B: switch:A guarded commonEvent dispatch
            m_sw = re.search(
                r"""var\s+name\s*=\s*core\.status\.floorId\s*\+\s*['"]@['"]\s*\+\s*data\.x\s*\+\s*['"]@['"]\s*\+\s*data\.y\s*\+\s*['"]@['"]\s*\+\s*['"]A['"]\s*;.*?"""
                r"""if\s*\(\s*core\.getFlag\(\s*name\s*,\s*0\s*\)\s*==\s*1\s*\)\s*\{.*?"""
                r"""['"]name['"]\s*:\s*['"]([^'"]+)['"].*?"""
                r"""\}\s*else\s*\{.*?"""
                r"""['"]name['"]\s*:\s*['"]([^'"]+)['"]""",
                clean,
                re.DOTALL,
            )
            if m_sw:
                specs[trig] = {
                    "kind": "switch_common",
                    "after_common": m_sw.group(1),
                    "before_common": m_sw.group(2),
                }
    return specs


def _select_switch_case(sw_act, val_str):
    case_list = sw_act.get("caseList")
    if not isinstance(case_list, list):
        return None
    default_act = None
    for item in case_list:
        if not isinstance(item, dict):
            continue
        c = str(item.get("case", ""))
        if c == val_str:
            return _normalize_action_list(item.get("action"))
        if c == "default":
            default_act = _normalize_action_list(item.get("action"))
    return default_act


def compile_system_event_common(spec, common_events, floor_id, x, y, benign_items, where):
    """Symbolically compile a plugin-registered commonEvent system trigger at (floor_id, x, y)."""
    if not isinstance(common_events, dict):
        return None
    if not isinstance(floor_id, str) or len(floor_id) <= 2 or not floor_id[2:].isdigit():
        return None
    arg1_val = str(int(floor_id[2:]))
    key_map = {"yellowKey": 0, "blueKey": 1, "redKey": 2, "greenKey": 3, "steelKey": 4}

    if spec["kind"] == "direct_common":
        cname = spec["common_name"]
        if cname not in common_events:
            return None
        env = {"arg1": arg1_val, "arg2": str(x), "arg3": str(y), "arg4": int(spec.get("arg4", 0))}
        money_d = 0
        hp_d = 0
        atk_d = 0
        def_d = 0
        ward_d = 0
        keys_d = {}
        hides_self = False
        choice_idx = None
        ui_flags = set()
        ui_flag_patterns = set()

        def _exec_seq(seq):
            nonlocal money_d, hp_d, atk_d, def_d, ward_d, hides_self, choice_idx
            for a in seq:
                if _is_cosmetic_action(a):
                    continue
                if not isinstance(a, dict):
                    return False
                at_t = a.get("type")
                if at_t == "switch":
                    cond = _strip_outer_parens(re.sub(r"\s+", "", str(a.get("condition", ""))))
                    if not cond.startswith("flag:"):
                        return False
                    k = cond[5:]
                    if k not in env:
                        return False
                    branch = _select_switch_case(a, str(env[k]))
                    if branch is None:
                        return False
                    if not _exec_seq(branch):
                        return False
                    continue
                if at_t == "if":
                    cond = _strip_outer_parens(re.sub(r"\s+", "", str(a.get("condition", ""))))
                    if not cond.startswith("flag:"):
                        return False
                    k = cond[5:]
                    truthy = bool(env.get(k, 0))
                    branch = _normalize_action_list(a.get("true") if truthy else a.get("false"))
                    if not _exec_seq(branch):
                        return False
                    continue
                if at_t in ("setValue", "addValue"):
                    nm = a.get("name", "")
                    op = "+=" if at_t == "addValue" else (a.get("operator") or "=")
                    raw_val = a.get("value")
                    if isinstance(nm, str) and nm.startswith("flag:") and op == "=":
                        fk = nm[5:]
                        sval = str(raw_val).strip()
                        if sval.lower() in ("true", "1"):
                            env[fk] = 1
                        elif sval.lower() in ("false", "0"):
                            env[fk] = 0
                        else:
                            env[fk] = sval
                        ui_flags.add(fk)
                        continue
                    ival = _parse_int_literal(raw_val)
                    if ival is None or op != "+=":
                        return False
                    if nm == "status:money":
                        money_d += ival
                        continue
                    if nm == "status:hp":
                        hp_d += ival
                        continue
                    if nm == "status:atk":
                        atk_d += ival
                        continue
                    if nm == "status:def":
                        def_d += ival
                        continue
                    if nm == "status:mdef":
                        ward_d += ival
                        continue
                    if isinstance(nm, str) and nm.startswith("item:"):
                        iid = nm[5:]
                        if iid in key_map:
                            keys_d[key_map[iid]] = keys_d.get(key_map[iid], 0) + ival
                            continue
                        if iid in benign_items:
                            continue
                    return False
                if at_t == "choices":
                    chs = a.get("choices")
                    if not isinstance(chs, list) or not chs:
                        return False
                    if not all(_is_pure_leave_choice(c) for c in chs[1:]):
                        return False
                    choice_idx = 0
                    if not _exec_seq(_normalize_action_list(chs[0].get("action"))):
                        return False
                    continue
                if at_t == "function":
                    fn_str = str(a.get("function", ""))
                    ok_ui, pats = is_pure_ui_function(fn_str)
                    if ok_ui:
                        ui_flag_patterns.update(pats)
                        continue
                    # Allow dialogue-log flag setter: let f = `对话${core.getFlag('arg1')}`; ... core.setFlag(f, true)
                    code_fn = strip_js_comments(fn_str).strip()
                    if (
                        not _FORBIDDEN_JS_TOKENS.search(code_fn)
                        and not re.search(r"\b(?:hero|flags|items|status)\b", code_fn)
                        and not re.search(r"\bcore\s*\[", code_fn)
                        and re.search(r"\bcore\.setFlag\s*\([^)]*,\s*true\s*\)", code_fn)
                        and all(
                            m.group(1) in ("getFlag", "setFlag", "addFlag", "hasFlag")
                            for m in re.finditer(r"\bcore\.([A-Za-z_$][\w$]*)", code_fn)
                        )
                    ):
                        ui_flag_patterns.add(r"^对话\d+(?:02)?$")
                        continue
                    return False
                if at_t == "hide":
                    locs = a.get("loc")
                    if not locs or (isinstance(locs, list) and len(locs) == 2 and str(locs[0]).strip() == "flag:arg2" and str(locs[1]).strip() == "flag:arg3"):
                        hides_self = True
                        continue
                    return False
                if at_t == "break":
                    return False
                return False
            return True

        if not _exec_seq(_normalize_action_list(common_events[cname])):
            return None
        if not hides_self:
            return None
        k_pairs = tuple(sorted((k, v) for k, v in keys_d.items() if v))
        if money_d == 0 and hp_d == 0 and atk_d == 0 and def_d == 0 and ward_d == 0 and not k_pairs:
            return {
                "kind": "talk_hide",
                "choice_idx": choice_idx,
                "ui_flags": ui_flags,
                "ui_flag_patterns": ui_flag_patterns,
            }
        return {
            "kind": "trade",
            "cost": -money_d,
            "hp": hp_d,
            "atk": atk_d,
            "def": def_d,
            "ward": ward_d,
            "keys": k_pairs,
            "choice_idx": choice_idx,
            "ui_flags": ui_flags,
            "ui_flag_patterns": ui_flag_patterns,
        }

    if spec["kind"] == "switch_common":
        cname = spec["before_common"]
        if cname not in common_events:
            return None
        env = {"arg1": arg1_val, "arg2": str(x), "arg3": str(y)}
        acts = [a for a in _normalize_action_list(common_events[cname]) if not _is_cosmetic_action(a)]
        price = None
        choices_act = None
        ui_flags = set()
        for a in acts:
            if not isinstance(a, dict):
                return None
            at_t = a.get("type")
            if at_t == "switch":
                cond = _strip_outer_parens(re.sub(r"\s+", "", str(a.get("condition", ""))))
                if cond != "flag:arg1":
                    return None
                branch = _select_switch_case(a, arg1_val)
                if branch is None:
                    return None
                for ba in branch:
                    if _is_cosmetic_action(ba):
                        continue
                    if not isinstance(ba, dict) or ba.get("type") != "setValue":
                        return None
                    nm = ba.get("name", "")
                    if nm == "flag:money":
                        price = _parse_int_literal(ba.get("value"))
                        if price is None or price < 0:
                            return None
                        ui_flags.add("money")
                    elif isinstance(nm, str) and nm.startswith("flag:"):
                        ui_flags.add(nm[5:])
                    else:
                        return None
            elif at_t == "choices" and choices_act is None:
                choices_act = a
            elif at_t == "setValue" and isinstance(a.get("name"), str) and a["name"].startswith("flag:"):
                ui_flags.add(a["name"][5:])
            else:
                return None
        if price is None or choices_act is None:
            return None
        chs = choices_act.get("choices")
        if not isinstance(chs, list) or len(chs) < 1:
            return None
        # Option 0 must be the purchase branch; remaining options must be no-op decline
        for decl in chs[1:]:
            if not isinstance(decl, dict):
                return None
            if [x for x in _normalize_action_list(decl.get("action")) if not _is_cosmetic_action(x)]:
                return None
        buy_acts = [x for x in _normalize_action_list(chs[0].get("action")) if not _is_cosmetic_action(x)]
        if len(buy_acts) != 1 or not isinstance(buy_acts[0], dict) or buy_acts[0].get("type") != "if":
            return None
        if_act = buy_acts[0]
        cond = _strip_outer_parens(re.sub(r"\s+", "", str(if_act.get("condition", ""))))
        if cond != "status:money>=flag:money":
            return None
        if [x for x in _normalize_action_list(if_act.get("false")) if not _is_cosmetic_action(x)]:
            return None
        hp_d = 0
        atk_d = 0
        def_d = 0
        ward_d = 0
        keys_d = {}
        extra_items_d = {}
        paid = False
        set_sw = False
        for ta in _normalize_action_list(if_act.get("true")):
            if _is_cosmetic_action(ta):
                continue
            if not isinstance(ta, dict):
                return None
            tt = ta.get("type")
            if tt == "setValue" and ta.get("name") == "status:money" and ta.get("operator") == "-=" and str(ta.get("value", "")).strip() == "flag:money":
                paid = True
                continue
            if tt == "switch":
                scond = _strip_outer_parens(re.sub(r"\s+", "", str(ta.get("condition", ""))))
                if scond != "flag:arg1":
                    return None
                branch = _select_switch_case(ta, arg1_val)
                if branch is None:
                    return None
                for ba in branch:
                    if _is_cosmetic_action(ba):
                        continue
                    if not isinstance(ba, dict) or ba.get("type") not in ("setValue", "addValue"):
                        return None
                    bnm = ba.get("name", "")
                    bop = "+=" if ba.get("type") == "addValue" else ba.get("operator")
                    bval = _parse_int_literal(ba.get("value"))
                    if bop != "+=" or bval is None:
                        return None
                    if bnm == "status:hp":
                        hp_d += bval
                    elif bnm == "status:atk":
                        atk_d += bval
                    elif bnm == "status:def":
                        def_d += bval
                    elif bnm == "status:mdef":
                        ward_d += bval
                    elif isinstance(bnm, str) and bnm.startswith("item:") and bnm[5:] in key_map:
                        keys_d[key_map[bnm[5:]]] = keys_d.get(key_map[bnm[5:]], 0) + bval
                    elif isinstance(bnm, str) and bnm.startswith("item:") and bval > 0:
                        iid = bnm[5:]
                        extra_items_d[iid] = extra_items_d.get(iid, 0) + bval
                    else:
                        return None
                continue
            if tt == "function":
                fn_s = str(ta.get("function", ""))
                code_fn = strip_js_comments(fn_s).strip()
                if (
                    "core.setFlag(name, 1)" in code_fn
                    and not _FORBIDDEN_JS_TOKENS.search(code_fn)
                    and not re.search(r"\b(?:hero|flags|items)\b", code_fn)
                    and not re.search(r"\b(?:core|status)\s*\[", code_fn)
                    and not re.search(r"\bcore\.status\b(?!\.floorId\b)", code_fn)
                    and all(
                        m.group(1) in ("getFlag", "setFlag", "hasFlag", "status")
                        for m in re.finditer(r"\bcore\.([A-Za-z_$][\w$]*)", code_fn)
                    )
                ):
                    set_sw = True
                    continue
            return None
        if not (paid and set_sw):
            return None
        k_pairs = tuple(sorted((k, v) for k, v in keys_d.items() if v))
        extra_pairs = tuple(sorted((k, v) for k, v in extra_items_d.items() if v))
        if hp_d == 0 and atk_d == 0 and def_d == 0 and ward_d == 0 and not k_pairs and not extra_pairs:
            return None
        return {
            "kind": "trade",
            "cost": price,
            "hp": hp_d,
            "atk": atk_d,
            "def": def_d,
            "ward": ward_d,
            "keys": k_pairs,
            "extra_items": extra_pairs,
            "choice_idx": 0,
            "ui_flags": ui_flags,
            "ui_flag_patterns": set(),
        }
    return None

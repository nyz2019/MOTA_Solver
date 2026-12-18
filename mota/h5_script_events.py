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
    if "core.nearStair()" not in code and "core.canMoveDirectly" not in code and "canFlyFrom" not in code:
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


def compile_common_event_shop(raw_actions, common_events, where):
    """Compile parameterized commonEvent shop or while(true) local/fake-wall shop."""
    acts = _normalize_action_list(raw_actions)
    needs_fake_wall_open = False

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
    currency = None

    for ch in choices_act["choices"]:
        if not isinstance(ch, dict):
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
        "param_flags": set(flag_env.keys()),
    }


def compile_script_event(raw_actions, at, floor_num, floor_id_to_num, maps_data, where):
    """Compile general deterministic cell script events (stat_reset+warp, pct_stat, thief, fake_wall_item, arena_trigger, pure_dialogue)."""
    acts = _normalize_action_list(raw_actions)
    if not acts:
        return None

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
            }

    # Pattern 5: Pure dialogue + self hide (no gameplay mutations; requires actual dialogue/text)
    has_dialogue = any(
        isinstance(a, str) or (isinstance(a, dict) and a.get("type") in ("text", "tip"))
        for a in acts
    )
    if has_dialogue and all(
        isinstance(a, dict) and a.get("type") == "hide" and not a.get("loc")
        for a in non_cos
    ) and len(non_cos) >= 1:
        return {"kind": "pure_dialogue_hide"}

    # Pattern 6: Thief / NPC openDoor + optional show + move + hide self
    if any(isinstance(a, dict) and a.get("type") == "openDoor" for a in non_cos) and not any(
        isinstance(a, dict) and a.get("type") in ("closeDoor", "setBlock", "if")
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

    # 8. Flag-guarded fallback on a cell overwritten by an arena trigger,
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

    return None


def compile_after_battle_script(raw_actions, floor_num, floor_id_to_num, where):
    """Compile general deterministic afterBattle scripts (guard counter, loot/door/show/hide)."""
    acts = [a for a in _normalize_action_list(raw_actions) if not _is_cosmetic_action(a)]
    if not acts:
        return None
    open_doors = []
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
            # Two-guard toggle pattern: if (flag:X) { openDoor... } else { flag:X += 1 | = true | = 1 }
            cond = _strip_outer_parens(re.sub(r"\s+", "", str(a.get("condition", ""))))
            m_f = re.fullmatch(r"flag:([\w$]+)", cond)
            if not m_f:
                return None
            fname = m_f.group(1)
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
                and ((fa_op == "+=" and fa_val == "1") or (fa_op in (None, "=") and fa_val in ("true", "1")))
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
            inc_gates.append((fname, 2, t_doors))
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
            locs = a.get("loc") or []
            if not locs:
                return None
            if locs and isinstance(locs[0], int):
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
    return {
        "open_doors": open_doors,
        "spawn_blocks": spawn_blocks,
        "clear_blocks": clear_blocks,
        "show_cells": show_cells,
        "hide_cells": hide_cells,
        "set_flags": set_flags,
        "inc_gates": inc_gates,
    }


def compile_auto_event_page(page, ax, ay, floor_num, bounds, common_events, where):
    """Compile autoEvent page supporting:
    1. flag:X === N -> openDoor
    2. core.getBlockCls(x,y)!=='enemys' && ... -> openDoor (+ optional setBlock item)
    3. flag:X && core.getBlockId(x,y)===null && ... -> openDoor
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

    # Parse actions: openDoor + optional setBlock
    door_pos = None
    spawn_block = None
    for pa in p_acts:
        if not isinstance(pa, dict):
            return None
        pt = pa.get("type")
        if pt == "openDoor" and door_pos is None:
            if pa.get("needKey"):
                return None
            loc = pa.get("loc")
            if loc is None:
                door_pos = (floor_num, ax, ay)
            elif isinstance(loc, list) and len(loc) == 2:
                door_pos = (floor_num, int(loc[0]), int(loc[1]))
            else:
                return None
        elif pt == "setBlock" and spawn_block is None:
            num = pa.get("number")
            locs = pa.get("loc")
            if locs is None:
                spos = (floor_num, ax, ay)
            elif isinstance(locs, list) and len(locs) == 2 and isinstance(locs[0], int):
                spos = (floor_num, int(locs[0]), int(locs[1]))
            elif isinstance(locs, list) and len(locs) == 1 and isinstance(locs[0], list) and len(locs[0]) == 2:
                spos = (floor_num, int(locs[0][0]), int(locs[0][1]))
            else:
                return None
            spawn_block = (spos, num)
        else:
            return None
    if door_pos is None:
        return None

    # Condition kind A: flag:X === N
    m_flag = re.fullmatch(r"flag:([\w$\u4e00-\u9fff]+)(?:===|==|>=)(\d+)", cond)
    if m_flag and int(m_flag.group(2)) >= 1 and spawn_block is None:
        return {
            "kind": "flag_threshold",
            "flag": m_flag.group(1),
            "threshold": int(m_flag.group(2)),
            "door_pos": door_pos,
        }

    # Condition kind B/C: conjunction of flag:X and/or core.getBlockCls(x,y)!=='enemys' / core.getBlockId(x,y)===null
    clauses = [_strip_outer_parens(c) for c in cond.split("&&") if c]
    if not clauses:
        return None
    req_flags = []
    req_clear_cells = []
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
        m_id = re.fullmatch(r"core\.getBlockId\((\d+),(\d+)\)===?null", cl)
        if m_id:
            cx, cy = int(m_id.group(1)), int(m_id.group(2))
            if (cx, cy) not in bounds:
                return None
            req_clear_cells.append((floor_num, cx, cy))
            continue
        return None

    if not req_clear_cells:
        return None
    return {
        "kind": "clear_cells_gate",
        "req_flags": req_flags,
        "req_clear_cells": req_clear_cells,
        "door_pos": door_pos,
        "spawn_block": spawn_block,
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
        if hp_d == 0 and atk_d == 0 and def_d == 0 and ward_d == 0 and not k_pairs:
            return None
        return {
            "kind": "trade",
            "cost": price,
            "hp": hp_d,
            "atk": atk_d,
            "def": def_d,
            "ward": ward_d,
            "keys": k_pairs,
            "choice_idx": 0,
            "ui_flags": ui_flags,
            "ui_flag_patterns": set(),
        }
    return None

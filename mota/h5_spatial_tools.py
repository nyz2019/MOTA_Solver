"""Parameterized spatial tool primitives for H5 mota-js towers.

Extracts `BreakSpec`, `BombSpec`, `FlySpec`, and `PickupGrantSpec` strictly from
normalized `project/items.js` script structure (never hardcoded by item ID).
Any unrecognized or mutated script returns `None` so callers Fail-Closed with
`_reject("unsupported_item")`.

Also provides `select_tactical_break_targets` to pre-compile only sparse,
tactically valuable breakable tiles (connectivity bridges or hazard bypasses)
as virtual clearable blocking events so the packed bitmask connectivity graph
does not degrade.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import re


@dataclass(frozen=True)
class BreakSpec:
    """Parameterized wall / ice / lava breaking tool."""

    item_id: str
    name: str
    scope: str          # "FACING_1" | "ADJ_4" | "FLOOR_ALL"
    target_filter: str  # "canBreak" | "ice" | "lava"
    reusable: bool = False


@dataclass(frozen=True)
class BombSpec:
    """Parameterized monster-eliminating bomb tool."""

    item_id: str
    name: str
    scope: str          # "FACING_1" | "ADJ_4"
    pred: str           # "not_not_bomb" | "hp_lt"
    hp_lt: int | None = None
    grant_gold: bool = False
    grant_xp: bool = False
    run_after_battle: bool = False
    reusable: bool = False


@dataclass(frozen=True)
class FlySpec:
    """Parameterized spatial teleportation tool (centerFly / upFly / downFly)."""

    item_id: str
    name: str
    mode: str           # "center" | "up" | "down"
    reusable: bool = False
    min_floor_idx: int | None = None
    max_floor_idx: int | None = None
    allow_airwall: bool = False


@dataclass(frozen=True)
class JumpSpec:
    """Directional obstacle-leaping tool (e.g. jumpShoes: leap fixed distance onto empty cell)."""

    item_id: str
    name: str
    distance: int = 2
    reusable: bool = False


@dataclass(frozen=True)
class OpenFloorDoorsSpec:
    """Floor-wide door-opening tool (e.g. bigKey: opens all yellowDoor on current floor)."""

    item_id: str
    name: str
    door_id: str
    door_color: int
    reusable: bool = False


@dataclass(frozen=True)
class PickupGrantSpec:
    """Immediate-pickup item that adds charges of another item (e.g. centerFly3 -> +3 centerFly)."""

    item_id: str
    name: str
    grant_item_id: str
    quantity: int


SpatialToolSpec = BreakSpec | BombSpec | FlySpec | JumpSpec | OpenFloorDoorsSpec | PickupGrantSpec


_FORBIDDEN_TOKENS = (
    "hero.hp",
    "hero.hpmax",
    "hero.atk",
    "hero.def",
    "hero.mdef",
    "hero.mana",
    "hero.lv",
    "hero.items",
    "hero.flags",
    "core.addItem(",
    "core.setItem(",
    "core.removeItem(",
    "core.useItem(",
    "core.getItem(",
    "core.addStatus(",
    "core.setStatus(",
    "core.addFlag(",
    "core.getFlag(",
    "core.hasFlag(",
    "core.removeFlag(",
    "flag:",
    "Math.random",
    "core.setBuff(",
    "core.addBuff(",
    "core.setGlobalFlag(",
    "core.setGlobalAttribute(",
    "core.eval(",
    "eval(",
    "Function(",
    "core.win(",
    "core.lose(",
    "core.triggerDebuff(",
    "core.insertCommonEvent(",
    "core.insertAction(",
    "core.doAction(",
    "core.trigger(",
    "core.setBlock(",
    "core.showBlock(",
    "core.hideBlock(",
    "core.openDoor(",
    "core.loadEquip(",
    "core.unloadEquip(",
    "core.battle(",
    "core.jumpHero(",
    "jumpHero",
    "core.ui.draw",
    "core.plugin.",
)


def strip_js_comments(source: str) -> str:
    """Remove JS // and /* */ comments while preserving string literals."""
    out = []
    i = 0
    n = len(source)
    while i < n:
        ch = source[i]
        if ch in ("'", '"', "`"):
            quote = ch
            out.append(ch)
            i += 1
            while i < n:
                c = source[i]
                out.append(c)
                if c == "\\" and i + 1 < n:
                    out.append(source[i + 1])
                    i += 2
                    continue
                i += 1
                if c == quote:
                    break
            continue
        if ch == "/" and i + 1 < n and source[i + 1] == "/":
            i += 2
            while i < n and source[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and source[i + 1] == "*":
            i += 2
            while i + 1 < n and not (source[i] == "*" and source[i + 1] == "/"):
                i += 1
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _norm_js(source: str | None) -> str:
    if not isinstance(source, str):
        return ""
    return re.sub(r"\s+", "", strip_js_comments(source))


def _has_forbidden_side_effects(
    norm: str,
    *,
    allow_talking_flag: bool = False,
    allow_money_exp: bool = False,
    allow_modeled_insert_action: bool = False,
) -> bool:
    cleaned = norm
    # Authentic mota-js snow/pickaxe/bomb refund themselves via core.addItem(itemId, 1) on failure;
    # any literal item id (e.g. core.addItem('yellowKey', 5)) remains strictly forbidden.
    cleaned = cleaned.replace("core.addItem(itemId,1)", "")
    if allow_modeled_insert_action:
        cleaned = re.sub(r"core\.insertAction\((?:todo|actions|ab|afterBattle)\)", "", cleaned)
        cleaned = re.sub(
            r'core\.insertAction\(\{"type":"openDoor","loc":\[[^\]]*\]\}\)',
            "",
            cleaned,
        )
        cleaned = re.sub(
            r'core\.insertAction\(\[\{"type":"changeFloor","loc":\[[^\]]*\],"floorId":floorId\},\{"type":"tip","text":[^}]*\}\]\)',
            "",
            cleaned,
        )
    for tok in _FORBIDDEN_TOKENS:
        if tok in cleaned:
            return True
    if not allow_money_exp and ("hero.money" in cleaned or "hero.exp" in cleaned):
        return True
    if allow_talking_flag:
        cleaned = cleaned.replace("core.setFlag('talking',0)", "").replace('core.setFlag("talking",0)', "")
    if "setFlag(" in cleaned:
        return True
    return False


def _extract_pickup_grant(item_id: str, name: str, item_def: dict) -> PickupGrantSpec | None:
    if item_def.get("cls") != "items":
        return None
    if any(item_def.get(k) for k in ("useItemEffect", "useItemEvent", "equip")):
        return None
    raw = item_def.get("itemEffect")
    if not isinstance(raw, str) or not raw.strip():
        return None
    stmts = [s.strip() for s in re.split(r"[;\n]+", strip_js_comments(raw)) if s.strip()]
    ui_re = re.compile(r"^core\.(?:playSound|drawTip|updateStatusBar)\([^()]*\)$")
    core_stmts = [re.sub(r"\s+", "", s) for s in stmts if not ui_re.fullmatch(s)]
    if len(core_stmts) != 1:
        return None
    m = re.fullmatch(r"core\.addItem\((['\"])([\w$]+)\1,(\d+)\)", core_stmts[0])
    if not m:
        return None
    qty = int(m.group(3))
    if qty < 1:
        return None
    return PickupGrantSpec(
        item_id=item_id,
        name=name,
        grant_item_id=m.group(2),
        quantity=qty,
    )


def _extract_break_spec(
    item_id: str,
    name: str,
    use_norm: str,
    can_norm: str,
    reusable: bool,
    flags: dict,
) -> BreakSpec | None:
    if _has_forbidden_side_effects(
        use_norm, allow_modeled_insert_action=True
    ) or _has_forbidden_side_effects(can_norm):
        return None
    if "hero.money+=" in use_norm or "hero.exp+=" in use_norm or "changeFloor(" in use_norm:
        return None

    # 1. FLOOR_ALL canBreak (earthquake: standard removeBlockByIndexes or 50F searchBlockWithFilter+openDoor)
    is_floor_all_std = (
        ("core.status.thisMap.blocks.forEach" in use_norm or "incore.status.thisMap.blocks" in use_norm)
        and "block.event.canBreak" in use_norm
        and "removeBlockByIndexes" in use_norm
        and "core.nextX(" not in use_norm
        and "core.utils.scan" not in use_norm
    )
    is_floor_all_50f = (
        "core.searchBlockWithFilter(" in use_norm
        and "block.event.canBreak" in use_norm
        and ('"type":"openDoor"' in use_norm or "'type':'openDoor'" in use_norm)
        and "core.insertAction(" in use_norm
        and "core.nextX(" not in use_norm
        and "core.utils.scan" not in use_norm
    )
    if is_floor_all_std or is_floor_all_50f:
        can_ok = (
            can_norm in ("", "true")
            or ("block.event.canBreak" in can_norm and (".length>0" in can_norm or "searchBlockWithFilter" in can_norm))
        )
        if not can_ok:
            return None
        return BreakSpec(
            item_id=item_id,
            name=name,
            scope="FLOOR_ALL",
            target_filter="canBreak",
            reusable=reusable,
        )

    # 2. FACING_1 / ADJ_4 canBreak (pickaxe: template or 50F)
    if "block.event.canBreak" in use_norm and (
        "core.removeBlock(" in use_norm
        or "removeBlockByIndexes" in use_norm
        or '"type":"openDoor"' in use_norm
        or "'type':'openDoor'" in use_norm
    ):
        if "varpickaxeFourDirections=true" in use_norm:
            scope = "ADJ_4"
        elif "varpickaxeFourDirections=false" in use_norm:
            scope = "FACING_1"
        elif "core.flags.pickaxeFourDirections" in use_norm:
            scope = "ADJ_4" if flags.get("pickaxeFourDirections") else "FACING_1"
        elif "core.utils.scan" in use_norm and "core.nextX(" not in use_norm:
            scope = "ADJ_4"
        elif "core.nextX()" in use_norm and "core.nextY()" in use_norm:
            scope = "FACING_1"
        else:
            return None
        can_ok = (
            can_norm in ("", "true")
            or ("canBreak" in can_norm)
            or ("core.nextX()" in can_norm)
        )
        if not can_ok:
            return None
        return BreakSpec(
            item_id=item_id,
            name=name,
            scope=scope,
            target_filter="canBreak",
            reusable=reusable,
        )

    # 3. FACING_1 ice (icePickaxe)
    has_ice_check = (
        "getBlockId(core.nextX(),core.nextY())=='ice'" in can_norm
        or 'getBlockId(core.nextX(),core.nextY())=="ice"' in can_norm
        or "getBlockId(core.nextX(),core.nextY())==='ice'" in can_norm
        or 'getBlockId(core.nextX(),core.nextY())==="ice"' in can_norm
    )
    has_ice_action = (
        "core.removeBlock(core.nextX(),core.nextY())" in use_norm
        or (
            ('"type":"openDoor"' in use_norm or "'type':'openDoor'" in use_norm)
            and "core.nextX()" in use_norm
            and "core.nextY()" in use_norm
        )
    )
    if has_ice_check and has_ice_action:
        return BreakSpec(
            item_id=item_id,
            name=name,
            scope="FACING_1",
            target_filter="ice",
            reusable=reusable,
        )

    # 4. FACING_1 / ADJ_4 lava (snow / freezeBadge)
    has_lava = (
        "=='lava'" in use_norm
        or '=="lava"' in use_norm
        or "==='lava'" in use_norm
        or '==="lava"' in use_norm
    )
    if has_lava and (
        "core.removeBlock(" in use_norm
        or "removeBlockByIndexes" in use_norm
        or '"type":"openDoor"' in use_norm
        or "'type':'openDoor'" in use_norm
    ):
        if "varsnowFourDirections=true" in use_norm:
            scope = "ADJ_4"
        elif "varsnowFourDirections=false" in use_norm:
            scope = "FACING_1"
        elif "core.flags.snowFourDirections" in use_norm:
            scope = "ADJ_4" if flags.get("snowFourDirections") else "FACING_1"
        elif "core.utils.scan" in use_norm and "core.nextX(" not in use_norm:
            scope = "ADJ_4"
        elif "core.nextX()" in use_norm and "core.nextY()" in use_norm:
            scope = "FACING_1"
        else:
            return None
        can_ok = (
            can_norm in ("", "true")
            or ("'lava'" in can_norm or '"lava"' in can_norm)
        )
        if not can_ok:
            return None
        return BreakSpec(
            item_id=item_id,
            name=name,
            scope=scope,
            target_filter="lava",
            reusable=reusable,
        )

    return None


def _extract_bomb_spec(
    item_id: str,
    name: str,
    use_norm: str,
    can_norm: str,
    reusable: bool,
    flags: dict,
) -> BombSpec | None:
    if _has_forbidden_side_effects(
        use_norm, allow_money_exp=True, allow_modeled_insert_action=True
    ) or _has_forbidden_side_effects(can_norm):
        return None
    if "changeFloor(" in use_norm:
        return None
    has_enemy_check = (
        "cls.indexOf('enemy')===0" in use_norm
        or 'cls.indexOf("enemy")===0' in use_norm
        or "cls.indexOf('enemy')==0" in use_norm
        or 'cls.indexOf("enemy")==0' in use_norm
        or "cls.indexOf('enemy')!=0" in use_norm
        or 'cls.indexOf("enemy")!=0' in use_norm
        or "cls.indexOf('enemy')!==0" in use_norm
        or 'cls.indexOf("enemy")!==0' in use_norm
    ) and "core.material.enemys[" in use_norm
    has_remove = ("core.removeBlock(" in use_norm or "removeBlockByIndexes" in use_norm)
    if not (has_enemy_check and has_remove):
        return None

    # Scope
    if "if(false){" in use_norm and "bomb(core.nextX(),core.nextY())" in use_norm:
        scope = "FACING_1"
    elif "core.flags.bombFourDirections" in use_norm:
        scope = "ADJ_4" if flags.get("bombFourDirections") else "FACING_1"
    elif "core.utils.scan" in use_norm and "bomb(core.nextX(),core.nextY())" not in use_norm:
        scope = "ADJ_4"
    elif "bomb(core.nextX(),core.nextY())" in use_norm:
        scope = "FACING_1"
    else:
        return None

    # Predicate
    m_hp_lt = re.search(
        r"core\.getEnemyValue\(enemy,(['\"])hp\1,x,y\)<(\d+)",
        use_norm,
    )
    if m_hp_lt:
        hp_lt_val = int(m_hp_lt.group(2))
    else:
        m_hp_var = re.search(
            r"varhp=core\.getEnemyValue\(enemy,(['\"])hp\1,x,y\);returnhp<(\d+)",
            use_norm,
        )
        if m_hp_var:
            hp_lt_val = int(m_hp_var.group(2))
        else:
            m_hp_direct = re.search(r"enemy\.hp<(\d+)", use_norm)
            hp_lt_val = int(m_hp_direct.group(1)) if m_hp_direct else None

    if hp_lt_val is not None:
        pred = "hp_lt"
        if "!enemy.notBomb" in use_norm:
            return None
    elif "!enemy.notBomb" in use_norm:
        pred = "not_not_bomb"
    else:
        return None

    grant_gold = "core.status.hero.money+=" in use_norm
    grant_xp = "core.status.hero.exp+=" in use_norm
    run_after_battle = ("core.insertAction(todo)" in use_norm and "afterBattle" in use_norm)
    can_ok = (
        can_norm in ("", "true")
        or ("canBomb" in can_norm)
        or ("core.nextX()" in can_norm)
        or ("core.utils.scan" in can_norm)
    )
    if not can_ok:
        return None
    return BombSpec(
        item_id=item_id,
        name=name,
        scope=scope,
        pred=pred,
        hp_lt=hp_lt_val,
        grant_gold=grant_gold,
        grant_xp=grant_xp,
        run_after_battle=run_after_battle,
        reusable=reusable,
    )


def _extract_fly_spec(
    item_id: str,
    name: str,
    use_norm: str,
    can_norm: str,
    reusable: bool,
) -> FlySpec | None:
    if _has_forbidden_side_effects(
        use_norm, allow_talking_flag=True, allow_modeled_insert_action=True
    ) or _has_forbidden_side_effects(can_norm):
        return None
    if "hero.money+=" in use_norm or "hero.exp+=" in use_norm:
        return None

    # 1. centerFly
    has_center_coords = (
        "core.bigmap.width-1-core.getHeroLoc('x')" in use_norm
        or 'core.bigmap.width-1-core.getHeroLoc("x")' in use_norm
    ) and (
        "core.bigmap.height-1-core.getHeroLoc('y')" in use_norm
        or 'core.bigmap.height-1-core.getHeroLoc("y")' in use_norm
    )
    has_center_can = (
        "core.bigmap.width-1-core.getHeroLoc('x')" in can_norm
        or 'core.bigmap.width-1-core.getHeroLoc("x")' in can_norm
    ) and (
        "core.bigmap.height-1-core.getHeroLoc('y')" in can_norm
        or 'core.bigmap.height-1-core.getHeroLoc("y")' in can_norm
    ) and (
        "getBlockId(" in can_norm or "getBlock(" in can_norm
    ) and (
        "==null" in can_norm or "===null" in can_norm
    )
    if has_center_coords and has_center_can and (
        "core.setHeroLoc(" in use_norm or "core.moveDirectly(" in use_norm
    ):
        allow_airwall = ("'airwall'" in can_norm or '"airwall"' in can_norm)
        return FlySpec(
            item_id=item_id,
            name=name,
            mode="center",
            reusable=reusable,
            allow_airwall=allow_airwall,
        )

    # 2. upFly / downFly
    has_up = (
        ("core.floorIds[index+1]" in use_norm or "core.floorIds[core.floorIds.indexOf(core.status.floorId)+1]" in use_norm)
        and "core.floorIds[index+1]" in can_norm
    )
    has_down = (
        ("core.floorIds[index-1]" in use_norm or "core.floorIds[core.floorIds.indexOf(core.status.floorId)-1]" in use_norm)
        and "core.floorIds[index-1]" in can_norm
    )
    if (has_up or has_down) and not (has_up and has_down):
        if "core.changeFloor(" not in use_norm:
            return None
        if not (("getBlock(" in can_norm or "getBlockId(" in can_norm) and ("==null" in can_norm or "===null" in can_norm)):
            return None
        mode = "up" if has_up else "down"
        min_idx = None
        max_idx = None
        m_ge = re.search(r"if\(index>=(\d+)\)(?:\{[^{}]*)?returnfalse", can_norm)
        if m_ge:
            max_idx = int(m_ge.group(1)) - 1
        m_lt = re.search(r"if\(index<(\d+)\)(?:\{[^{}]*)?returnfalse", can_norm)
        if m_lt:
            min_idx = int(m_lt.group(1))
        m_le = re.search(r"if\(index<=(\d+)\)(?:\{[^{}]*)?returnfalse", can_norm)
        if m_le:
            min_idx = int(m_le.group(1)) + 1
        return FlySpec(
            item_id=item_id,
            name=name,
            mode=mode,
            reusable=reusable,
            min_floor_idx=min_idx,
            max_floor_idx=max_idx,
        )

    return None


def _extract_jump_spec(
    item_id: str,
    name: str,
    use_norm: str,
    can_norm: str,
    reusable: bool,
) -> JumpSpec | None:
    if _has_forbidden_side_effects(can_norm):
        return None
    m_ins = re.search(
        r'core\.insertAction\(\{"type":"jumpHero","loc":\[core\.nextX\((\d+)\),core\.nextY\((\d+)\)\]\}\)',
        use_norm,
    )
    m_dir = re.search(r"core\.jumpHero\(core\.nextX\((\d+)\),core\.nextY\((\d+)\)\)", use_norm)
    m_use = m_ins or m_dir
    if not m_use:
        return None
    dx_d, dy_d = int(m_use.group(1)), int(m_use.group(2))
    if dx_d != dy_d or dx_d < 1 or dx_d > 5:
        return None
    # Strip ONLY the exact validated jump action + benign playSound/drawTip, then Fail-Closed check
    rest = use_norm[: m_use.start()] + use_norm[m_use.end() :]
    rest = re.sub(r"core\.(?:playSound|drawTip)\([^()]*\);?", "", rest)
    rest = rest.replace(";", "").strip()
    if rest or _has_forbidden_side_effects(rest):
        return None
    if "||" in can_norm:
        return None
    # Strictly parse jump canUseItemEffect: optional IIFE + optional var nx/ny + 5 exact && clauses
    body = can_norm.strip()
    m_iife = re.fullmatch(r"\(function\(\)\{(.*)\}\)\(\);?", body)
    if m_iife:
        body = m_iife.group(1).strip()
    nx_tok = f"core.nextX({dx_d})"
    ny_tok = f"core.nextY({dx_d})"
    m_var = re.match(
        rf"var\s*([A-Za-z_$][\w$]*)=core\.nextX\({dx_d}\),([A-Za-z_$][\w$]*)=core\.nextY\({dx_d}\);(.*)",
        body,
    )
    if m_var:
        nx_tok, ny_tok, body = m_var.group(1), m_var.group(2), m_var.group(3).strip()
    if body.startswith("return"):
        body = body[6:].strip()
    body = body.rstrip(";").strip()
    while body.startswith("(") and body.endswith(")"):
        depth = 0
        wraps = True
        for i, ch in enumerate(body):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and i < len(body) - 1:
                    wraps = False
                    break
        if wraps and depth == 0:
            body = body[1:-1].strip()
        else:
            break
    clauses = [c.strip() for c in body.split("&&") if c.strip()]
    if len(clauses) != 5:
        return None
    nx_e = re.escape(nx_tok)
    ny_e = re.escape(ny_tok)
    expected_pats = [
        rf"(?:{nx_e}>=0|0<={nx_e})",
        rf"(?:{nx_e}<core\.bigmap\.width|core\.bigmap\.width>{nx_e})",
        rf"(?:{ny_e}>=0|0<={ny_e})",
        rf"(?:{ny_e}<core\.bigmap\.height|core\.bigmap\.height>{ny_e})",
        rf"(?:core\.getBlock(?:Id)?\({nx_e},{ny_e}\)===?null|null===?core\.getBlock(?:Id)?\({nx_e},{ny_e}\))",
    ]
    matched_idx: set[int] = set()
    for cl in clauses:
        hit = None
        for idx, pat in enumerate(expected_pats):
            if idx not in matched_idx and re.fullmatch(pat, cl):
                hit = idx
                break
        if hit is None:
            return None
        matched_idx.add(hit)
    if len(matched_idx) != 5:
        return None
    return JumpSpec(
        item_id=item_id,
        name=name,
        distance=dx_d,
        reusable=reusable,
    )


_DOOR_ID_TO_COLOR = {
    "yellowDoor": 0,
    "blueDoor": 1,
    "redDoor": 2,
    "greenDoor": 3,
}


def _extract_open_floor_doors_spec(
    item_id: str,
    name: str,
    use_norm: str,
    can_norm: str,
    reusable: bool,
) -> OpenFloorDoorsSpec | None:
    if _has_forbidden_side_effects(use_norm, allow_modeled_insert_action=True) or _has_forbidden_side_effects(can_norm):
        return None
    if can_norm not in ("", "true"):
        return None
    m = re.fullmatch(
        r"\(function\(\)\{"
        r"varactions=core\.searchBlock\((['\"])(yellowDoor|blueDoor|redDoor|greenDoor)\1\)\.map\(function\(block\)\{"
        r"return\{['\"]type['\"]:['\"]openDoor['\"],['\"]loc['\"]:\[block\.x,block\.y\](?:,['\"]async['\"]:true)?\};?"
        r"\}\);"
        r"(?:actions\.push\(\{['\"]type['\"]:['\"]waitAsync['\"]\}\);)?"
        r"(?:actions\.push\(\{['\"]type['\"]:['\"]tip['\"],['\"]text['\"]:[^;]+\}\);)?"
        r"core\.insertAction\(actions\);?"
        r"\}\)\(\);?",
        use_norm,
    )
    if not m:
        return None
    door_id = m.group(2)
    return OpenFloorDoorsSpec(
        item_id=item_id,
        name=name,
        door_id=door_id,
        door_color=_DOOR_ID_TO_COLOR[door_id],
        reusable=reusable,
    )


def extract_spatial_tool_spec(
    item_id: str,
    item_def: dict,
    *,
    flags: dict | None = None,
    values: dict | None = None,
) -> SpatialToolSpec | None:
    """Extract a parameterized spatial tool spec strictly from normalized JS structure.

    Returns `None` for any unrecognized or tampered script (Fail-Closed).
    """
    if not isinstance(item_def, dict):
        return None
    name = str(item_def.get("name") or item_id)
    cls = item_def.get("cls")
    flags = flags or {}

    if cls == "items":
        return _extract_pickup_grant(item_id, name, item_def)

    if cls not in ("tools", "constants"):
        return None
    if any(item_def.get(k) for k in ("itemEffect", "useItemEvent", "equip")):
        return None
    raw_use = item_def.get("useItemEffect")
    if not isinstance(raw_use, str) or not raw_use.strip():
        return None
    raw_can = item_def.get("canUseItemEffect")
    if raw_can is True:
        can_norm = "true"
    elif raw_can is None:
        can_norm = ""
    elif isinstance(raw_can, str):
        can_norm = _norm_js(raw_can).rstrip(";")
    else:
        return None
    use_norm = _norm_js(raw_use)
    reusable = (cls == "constants")

    spec = _extract_break_spec(item_id, name, use_norm, can_norm, reusable, flags)
    if spec is not None:
        return spec
    spec = _extract_bomb_spec(item_id, name, use_norm, can_norm, reusable, flags)
    if spec is not None:
        return spec
    spec = _extract_fly_spec(item_id, name, use_norm, can_norm, reusable)
    if spec is not None:
        return spec
    spec = _extract_jump_spec(item_id, name, use_norm, can_norm, reusable)
    if spec is not None:
        return spec
    spec = _extract_open_floor_doors_spec(item_id, name, use_norm, can_norm, reusable)
    if spec is not None:
        return spec
    return None


def _floor_components(cells_on_floor: set[tuple[int, int, int]]) -> dict[tuple[int, int, int], int]:
    comp: dict[tuple[int, int, int], int] = {}
    cid = 0
    for start in sorted(cells_on_floor):
        if start in comp:
            continue
        cid += 1
        q = deque([start])
        comp[start] = cid
        while q:
            f, x, y = q.popleft()
            for dx, dy in ((0, -1), (0, 1), (-1, 0), (1, 0)):
                nb = (f, x + dx, y + dy)
                if nb in cells_on_floor and nb not in comp:
                    comp[nb] = cid
                    q.append(nb)
    return comp


def _add_shortest_multi_bridges(
    ftiles: set[tuple[int, int, int]],
    comp_map: dict[tuple[int, int, int], int],
    fnum: int,
    filt: str,
    max_half_depth: int,
    selected: dict[tuple[int, int, int], str],
) -> None:
    if len(set(comp_map.values())) < 2:
        return
    dist: dict[tuple[int, int, int], tuple[int, int, tuple[int, int, int] | None]] = {}
    q: deque[tuple[int, int, int]] = deque()
    for pos in sorted(ftiles):
        _, x, y = pos
        adj_c = sorted({
            comp_map[(fnum, x + dx, y + dy)]
            for dx, dy in ((0, -1), (0, 1), (-1, 0), (1, 0))
            if (fnum, x + dx, y + dy) in comp_map
        })
        if len(adj_c) == 1:
            dist[pos] = (1, adj_c[0], None)
            q.append(pos)
    best_pair: dict[tuple[int, int], tuple[int, tuple[int, int, int], tuple[int, int, int]]] = {}
    while q:
        cur = q.popleft()
        cd, cc, _ = dist[cur]
        if cd >= max_half_depth:
            continue
        _, cx, cy = cur
        for dx, dy in ((0, -1), (0, 1), (-1, 0), (1, 0)):
            nb = (fnum, cx + dx, cy + dy)
            if nb not in ftiles:
                continue
            if nb not in dist:
                dist[nb] = (cd + 1, cc, cur)
                q.append(nb)
            else:
                nd, nc, _ = dist[nb]
                if nc != cc:
                    pair = (min(cc, nc), max(cc, nc))
                    total_len = cd + nd
                    prev = best_pair.get(pair)
                    if prev is None or total_len < prev[0]:
                        best_pair[pair] = (total_len, cur, nb)
    for _, u, v in best_pair.values():
        for end in (u, v):
            p = end
            while p is not None:
                selected[p] = filt
                p = dist[p][2]


def select_tactical_break_targets(
    walkable_cells: set[tuple[int, int, int]],
    event_positions: set[tuple[int, int, int]],
    shop_positions: set[tuple[int, int, int]],
    breakable_by_filter: dict[str, set[tuple[int, int, int]]],
    active_break_specs: list[BreakSpec] | tuple[BreakSpec, ...],
    *,
    hazard_cells: set[tuple[int, int, int]] | None = None,
    blocking_cells: set[tuple[int, int, int]] | None = None,
) -> dict[tuple[int, int, int], str]:
    """Select only sparse tactically valuable breakable tiles for graph pre-compilation.

    A breakable tile is kept iff clearing it either:
    1. Directly bridges >= 2 distinct connected components of traversable/event cells, or
    2. Directly bridges >= 2 distinct free-walk components (bypassing locked doors,
       strong monsters, tolls, or hazards), or
    3. Lies on a shortest same-filter tile bridge connecting two distinct components
       (handles multi-tile lava/ice strips, thick canBreak walls for multiple pickaxes,
       or thick walls cleared by FLOOR_ALL).
    """
    if not active_break_specs:
        return {}

    active_filters = {spec.target_filter for spec in active_break_specs}
    floor_all_filters = {spec.target_filter for spec in active_break_specs if spec.scope == "FLOOR_ALL"}
    hazard_set = set(hazard_cells or ())
    blocking_set = (
        (set(blocking_cells) | hazard_set)
        if blocking_cells is not None
        else (set(event_positions) | hazard_set)
    )

    # Group traversable/interaction nodes per floor
    nodes_by_floor: dict[int, set[tuple[int, int, int]]] = {}
    for pos in walkable_cells | event_positions | shop_positions:
        nodes_by_floor.setdefault(pos[0], set()).add(pos)

    selected: dict[tuple[int, int, int], str] = {}

    for filt in sorted(active_filters):
        raw_tiles = breakable_by_filter.get(filt)
        if not raw_tiles:
            continue
        by_floor: dict[int, set[tuple[int, int, int]]] = {}
        for pos in raw_tiles:
            by_floor.setdefault(pos[0], set()).add(pos)

        max_half_depth = 6 if (filt in ("lava", "ice") or filt in floor_all_filters) else 3

        for fnum, ftiles in by_floor.items():
            fnodes = nodes_by_floor.get(fnum, set())
            if not fnodes:
                continue
            comp_all = _floor_components(fnodes)
            free_nodes = fnodes - blocking_set
            comp_free = _floor_components(free_nodes) if free_nodes else {}

            # Pass 1: 1-tile direct bridges (connectivity or door/monster/hazard bypass)
            for pos in sorted(ftiles):
                _, x, y = pos
                adj_all = set()
                adj_free = set()
                for dx, dy in ((0, -1), (0, 1), (-1, 0), (1, 0)):
                    nb = (fnum, x + dx, y + dy)
                    c1 = comp_all.get(nb)
                    if c1 is not None:
                        adj_all.add(c1)
                    c2 = comp_free.get(nb)
                    if c2 is not None:
                        adj_free.add(c2)
                if len(adj_all) >= 2 or len(adj_free) >= 2:
                    selected[pos] = filt

            # Pass 2: sparse shortest multi-tile bridge between distinct components
            # (handles 2+ tile ice/lava strips, multi-pickaxe thick walls, and earthquake)
            _add_shortest_multi_bridges(ftiles, comp_all, fnum, filt, max_half_depth, selected)
            if comp_free:
                _add_shortest_multi_bridges(ftiles, comp_free, fnum, filt, min(max_half_depth, 2), selected)

    return selected

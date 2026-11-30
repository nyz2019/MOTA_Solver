"""Import the declarative, static subset of mota-js projects without running JavaScript."""
import json
import math
import re
from collections import Counter
from hashlib import sha256
from pathlib import Path

from ..ir import EventIR, IRState, ShopIR, ShopOption, StaticTowerIR, UnsupportedTowerError


_KEYS = ("yellowKey", "blueKey", "redKey", "greenKey")
_KEY_NAMES = ("黄", "蓝", "红", "绿")
_ALL_KEYS = (*_KEYS, "steelKey")
_ALL_KEY_NAMES = (*_KEY_NAMES, "铁")
_DOORS = {key.removesuffix("Key") + "Door": key for key in _KEYS}
_STATS = {"atk": 2, "def": 3, "mdef": 5}
_GEMS = {"redGem": "atk", "blueGem": "def", "greenGem": "mdef"}
_POTIONS = {"redPotion", "bluePotion", "yellowPotion", "greenPotion", "whitePotion"}
_ITEMS = _GEMS | dict.fromkeys(_POTIONS, "hp")
_UI_ACTIONS = {"comment", "text", "autoText", "scrollText", "tip", "playSound",
               "playBgm", "pauseBgm", "resumeBgm", "showStatusBar", "hideStatusBar",
               "setText", "sleep"}
_TOKEN = re.compile(
    r"(?P<skip>[ \t\v\f\r\n\u2028\u2029\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000\ufeff]+"
    r"|//[^\r\n\u2028\u2029]*|/\*[\s\S]*?\*/)"
    r"|(?P<string>\"(?:\\[\s\S]|[^\"\\\r\n])*\"|'(?:\\[\s\S]|[^'\\\r\n])*')"
    r"|(?P<number>-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?)"
    r"|(?P<ident>[^\W\d][\w$]*|\$[\w$]*)|(?P<punct>[\s\S])"
)
_ESCAPE = re.compile(r"\\(u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}|\r\n|[\s\S])")
_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f", "v": "\v", "0": "\0",
            "\r": "", "\n": "", "\r\n": ""}
_RNG = re.compile(
    r"\b(?:Math\s*(?:\.\s*random\b|\[\s*['\"]random['\"]\s*\])"
    r"|core\s*\.\s*(?:rand2?|random)\b|rand2?\s*\()"
)
_COMBAT_HOOK = re.compile(r"\b(?:getDamageInfo|getRealDamage|getDamage|getEnemyInfo|checkBlock|"
                          r"beforeBattle|afterBattle|battle)\b")
# ckcz123/mota-js@3efb548e407ad2b8007b498cb98401e2012a0b55, project/functions.js.
# Match the whole script so changes outside the named combat hooks also fail the check.
_STANDARD_FUNCTIONS_SHA256 = frozenset({
    "88121031495093224005d52e373418dc909e7286bab6d86e37254e91a722e9ec",
    # v2.8-release, same special 0–6 damage/award rules in the supported subset.
    "39db1e691274723cfbb76cb5af313451b5a93ca613be96395e57fa8ffdde3c75",
    # v2.8.1-release (verified identical combat/event semantics).
    "925eea30a4a0dd0807a90745e9a2deb3d1378170f79d16b2b43094882235eead",
    # v2.9-release (verified identical combat/event semantics).
    "7ea52bf6b0c8eb5735e72b31ca23d2adec6b8d65db3ed921ab58b9d3be338c3a",
})
_V28_FUNCTIONS_SHA256 = frozenset({
    "39db1e691274723cfbb76cb5af313451b5a93ca613be96395e57fa8ffdde3c75",
    "925eea30a4a0dd0807a90745e9a2deb3d1378170f79d16b2b43094882235eead",
})
# Function spans (character count, LF-normalized SHA-256) from mota-js.
# Fixed spans let us skip approved code without lexing arbitrary JavaScript bodies.
# Existing v2.10.3-release spans come first where a v2.8/v2.9-release span was added.
_STANDARD_PLUGIN_BODIES: dict[str, tuple[tuple[int, str], ...]] = {
    "init": (
        (93, "99a6b795aaf952beb05ace927828ec014a4bc37cee7a537bb5f8bcbf3b666226"),
        (567, "6053bf77b94c124ffa217748ed7eb859834db7032884cb64a1ff7517c9b853b1"),
        (412, "81feb56e044a8d759b8ab82fd3c7c58c3c7b708eecd8f77425340136755ab4d5"),
    ),
    "drawLight": (
        (2346, "d2778d0d64309e914efff7f19ca213ff64a81950a85bb497f2ad0c9498825920"),
        (2267, "e3076ef3d9685e5e97b9ec244e1dd5d5d2b7574d4c73f57db659cee0c94323a1"),
        (2266, "b4133250478f8987477dad2b4ff00462148439ef4927e3cfda4e14c2475f56b5"),
        (2320, "2f21fc0528b0b7487e5ea33537075791b4e8664ca2ec1ab4d3083415b29dad67"),
    ),
    "shop": (
        (6304, "eab62c1ff27acd16b2c8c466364290d7a1b80be52baea0a874f3fa422d576011"),
        (4456, "4a6291c1809cc393f81cfe1b9aea280d7c7f9a8eaceafe5e59a7fd68df1842e2"),
        (6267, "2ec36f1e0a9f3d1d023bff934a9eea9faefc57a6b0904c0de66d441e5c89373e"),
    ),
    "removeMap": (
        (3248, "c60c9e446cbc32b1623a0274d7b3792c60aca472eb707f1dbba8f0a9e950d73f"),
        (3167, "bf7858dc241b6936334e292602f776a45820906a0338e5b816f2592bbd1ac11f"),
    ),
    "fiveLayers": (
        (5466, "21a69929bc7e5f7b6ca808038c92570b55e6e544e09be5c0c312a05d4ef5d2a0"),
        (5370, "073904f2a7e64d925b762550e65da0b0fb8a18740cd8c1d9fda0970c2db9ccf4"),
        (5426, "603529e7fae97405cbe7081ab67a7d054dba2f65ac3d5f64fbea77590256845a"),
    ),
    "itemShop": (
        (9948, "9e439d6eccceb88bb99b57a1d37c2ffa7912e71a79b88fec7cea7b30076a2ef5"),
        (9554, "37dcc5a33022fcc932bbcfa26107ec5c5dd5aa2f2eb4eb64d76bf74c528c60d0"),
    ),
    "enemyLevel": (
        (3445, "d889fdb1ce1c6ab5c4eb84bd3220f24ae66b6c1c2b28178401a6fd42f60e5dd1"),
        (3340, "247f8140239da0ef4a32ad3bd40cbcc6f31447201a45736ff448f0e5b10b9f89"),
        (3447, "5360759712dd615ae6c565828299d6b142570f1e2f5305f34bc1abf54c6c08af"),
    ),
    "dynamicHp": (
        (710, "3ca4b8602e53215ebb9f12c5aea2e3119948cc868a602611dfa5f663c323bb01"),
        (737, "e3e4afca6f4c577c97f5c52d78426c3feb23d543130cbce996b521902f303ba3"),
    ),
    "multiHeros": (
        (4543, "add13f9494585e0d28b38c728acdecf1a554334d415dc50ad75a0ebe3ecc61e5"),
        (4377, "aa0fa97c3d363bb1a4d19ebde55cca394d963cfbe1e09abcb8abccdc5df16aa3"),
    ),
    "flyHideFloors": (
        (2699, "30695cdf1bc93a837a4abd4b94302c698fd26c45bdf375d629e56ca26317ee7a"),
    ),
    "itemCategory": (
        (3883, "84a7abbb0df16fc27c9dfd1fe497284d1904a036f8b0c89433ab1fdf29e92612"),
        (3963, "6da81b8a9ba9f9c11890702281efeab8fca6c140e32ecfd100416b906a01b9df"),
    ),
    "heroFourFrames": (
        (2019, "c9fbd1f677cc9a6393534423d194bd545491ec47064aa35de224acade738eeb7"),
        (1701, "515d4272cdb2f829ea98b0155688ed468cc192ce4899fead183eb18f81b7c1c9"),
        (2020, "d59a4fa74cf8c30ab15c98ec9629e366a325740a4c53cc4b7f692a548cf3b61b"),
    ),
    "startCanvas": (
        (2985, "4fa70441a782d4279a1bc92156435ddec1cd54318f42f76906e8bf4afd4a84aa"),
    ),
    "routeFixing": ((3768, "5a1e0d64340b426430b646bf97e7dad70a888cb0e16e7879f626024bf67224e5"),),
    "numpad": ((6463, "d764925df930db71beb1c06b888e413d8258340b8a4e307fafbd0555c006e684"),),
    "sprites": ((5751, "93cc3360015144b63da9dca78e5cfc68c2541acc24f4de8fc65fb04823c6cc59"),),
    "hotReload": ((7533, "7bbf4a3e034d8708bca768a991dec76fd206c6b7aae3c6b9e617b947566f5884"),),
    # h5mota.com/games/51/project/plugins.js: only the viewport-size entry.
    "resizeTo11": ((691, "162f7be7fcbcc51d3e552d9b5357b175e479696e117e40fb9b5595ba93b038f2"),),
}
_PLUGIN_COMBAT_KEYS = {"override", "checkBlock", "getDamageInfo", "getDamage", "getEnemyInfo", "battle"}


def _unquote(token):
    def decode(match):
        code = match[1]
        if len(code) > 1 and code[0] in "ux":
            return chr(int(code[1:], 16))
        return _ESCAPES.get(code, code)

    return _ESCAPE.sub(decode, token[1:-1])


def _code(source):
    """Blank comments while preserving string literals and token boundaries."""
    return "".join(
        " " if match.lastgroup == "skip" else match[0] for match in _TOKEN.finditer(source)
    )


def _reject(reason, where, detail):
    raise UnsupportedTowerError(f"{reason}:{where}: {detail}")


def _check_rng(value, where):
    if isinstance(value, str) and _RNG.search(_code(value)):
        _reject("rng", where, "random expression")


class _LiteralParser:
    def __init__(self, source, where):
        self.where = where
        self.source = source
        self.seek(0)

    def seek(self, offset):
        self.tokens = (m for m in _TOKEN.finditer(self.source, offset) if m.lastgroup != "skip")
        self.current = next(self.tokens, None)

    def take(self, expected=None):
        match = self.current
        if match is None or (expected is not None and match[0] != expected):
            self.fail(f"expected {expected or 'a token'}")
        self.current = next(self.tokens, None)
        return match

    def accept(self, token):
        if self.current is not None and self.current[0] == token:
            self.take()
            return True
        return False

    def fail(self, message):
        found = "end of file" if self.current is None else repr(self.current[0][:40])
        _reject("parse_error", self.where, f"{message}, found {found}")

    def assignment(self, family, floor_id=None):
        if self.current is None and family == "functions":
            return {}
        self.accept("var") or self.accept("let") or self.accept("const")
        lhs = self.take()[0]
        if floor_id is not None and lhs == "main":
            self.take(".")
            self.take("floors")
            if self.accept("."):
                lhs = self.take()[0]
            else:
                self.take("[")
                token = self.take()
                if token.lastgroup != "string":
                    self.fail("expected a quoted floor ID")
                lhs = _unquote(token[0])
                self.take("]")
            if lhs != floor_id:
                self.fail(f"expected floor assignment for {floor_id}")
        elif family == "plugins":
            if not re.fullmatch(r"plugins_[A-Za-z0-9_$]+", lhs):
                self.fail("expected a plugins_* assignment")
        elif not (lhs == family or lhs.startswith(f"{family}_")):
            self.fail(f"expected {family} assignment")
        self.take("=")
        value = self.plugins() if family == "plugins" else self.value()
        self.accept(";")
        if self.current is not None:
            self.fail("unexpected code after assignment")
        return _object(value, self.where)

    def plugins(self):
        self.take("{")
        entries = {}
        while not self.accept("}"):
            token = self.take()
            if token.lastgroup not in ("ident", "string") or "\\" in token[0]:
                self.fail("expected a literal plugin key without escapes")
            name = token[0][1:-1] if token.lastgroup == "string" else token[0]
            if name in entries or name == "__proto__":
                self.fail(f"duplicate or reserved plugin key {name!r}")
            self.take(":")
            entries[name] = None if (self.accept("null") or self.accept("undefined")) else self.plugin_function(name)
            if self.accept("}"):
                break
            self.take(",")
        return entries

    def plugin_function(self, name):
        if self.current is None or self.current[0] != "function":
            self.fail("expected a plugin function or null")
        start = self.current.start()
        for length, digest in _STANDARD_PLUGIN_BODIES.get(name, ()):
            if sha256(self.source[start:start + length].encode("utf-8")).hexdigest() == digest:
                self.seek(start + length)
                return True
        if name == "init":
            # Legacy empty init stubs can only install an empty post-load callback.
            for token in ("function", "(", ")", "{"):
                self.take(token)
            if self.accept("this"):
                for token in (".", "_afterLoadResources", "=", "function", "(", ")", "{", "}"):
                    self.take(token)
                self.accept(";")
            if self.accept("}"):
                return True
        reason = "custom_combat_formula" if name in _PLUGIN_COMBAT_KEYS else "nonstandard_gimmick"
        _reject(reason, self.where, f"unrecognized body for plugin {name!r}")

    def value(self):
        if self.accept("{"):
            return self.collection("}", {})
        if self.accept("["):
            return self.collection("]", [])
        match = self.take()
        token = match[0]
        if match.lastgroup == "string":
            return _unquote(token)
        if match.lastgroup == "number":
            return float(token) if any(c in token for c in ".eE") else int(token)
        if token in ("true", "false", "null"):
            return {"true": True, "false": False, "null": None}[token]
        self.fail(f"unsupported JavaScript value {token!r}")

    def collection(self, end, value):
        while not self.accept(end):
            if isinstance(value, dict):
                key = self.take()
                if key.lastgroup not in ("string", "ident", "number"):
                    self.fail("expected an object key")
                name = _unquote(key[0]) if key.lastgroup == "string" else key[0]
                self.take(":")
                value[name] = self.value()
            else:
                value.append(self.value())
            if self.accept(end):
                break
            self.take(",")
        return value


def functions_digest(source):
    """Hash functions.js consistently across BOM and newline styles."""
    normalized = source.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
    return sha256(normalized.encode("utf-8")).hexdigest()


def _parse_source(source, where, family, floor_id=None):
    if family == "functions" and functions_digest(source) in _STANDARD_FUNCTIONS_SHA256:
        return {}

    if family == "functions":
        code = _code(source)
        hook = _COMBAT_HOOK.search(code)
        if hook:
            _reject("custom_combat_formula", where, f"{hook[0]} in unrecognized script")
        _check_rng(code, where)
        # Retain support for empty legacy script stubs.
        code = re.sub(r"\bfunction\s*\(\s*\)\s*\{\s*this\s*\.\s*_afterLoadResources"
                      r"\s*=\s*function\s*\(\s*\)\s*\{\s*\}\s*;?\s*\}", "null", code)
        code = re.sub(r"\bfunction\s*\(\s*\)\s*\{\s*\}", "null", code)
        try:
            stubs = _LiteralParser(code, where).assignment(family)
        except UnsupportedTowerError:
            _reject("nonstandard_gimmick", where, "unrecognized executable script hook")
        if any(value is not None for value in stubs.values()):
            _reject("nonstandard_gimmick", where, "unrecognized script hook")
        return stubs

    try:
        if family == "plugins":
            source = source.replace("\r\n", "\n").replace("\r", "\n")
        return _LiteralParser(source, where).assignment(family, floor_id)
    except UnsupportedTowerError:
        if family != "plugins":
            _check_rng(source, where)
        raise
    except (RecursionError, ValueError) as exc:
        _reject("parse_error", where, str(exc))


def _read(path, family, floor_id=None):
    where = f"floors/{path.name}" if floor_id is not None else path.name
    try:
        source = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        _reject("parse_error", where, str(exc))
    return _parse_source(source, where, family, floor_id)


def _object(value, where):
    if not isinstance(value, dict):
        _reject("parse_error", where, "expected an object")
    return value


def _array(value, where):
    if not isinstance(value, list):
        _reject("parse_error", where, "expected an array")
    return value


def _number(value, where, minimum=0):
    if isinstance(value, str) and re.fullmatch(r"\d+", value.strip()):
        value = int(value)
    if type(value) is not int or value < minimum:
        _reject("unsupported_value", where, f"expected an integer >= {minimum}, got {value!r}")
    return value


def _hero_inventory(hero):
    inventory = Counter()
    for name, entry in _object(hero.get("items", {}), "data.js hero.items").items():
        where = f"hero.items.{name}"
        if name in ("keys", "tools", "constants", "equips"):
            inventory.update({key: _number(count, f"{where}.{key}")
                              for key, count in _object(entry, where).items()})
        else:
            inventory[name] += _number(entry, where)
    for name, count in inventory.items():
        if count and name not in (*_ALL_KEYS, "book", "fly", "cross"):
            _reject("unsupported_item", "data.js hero.items", name)
    return inventory


def _xy(value, where):
    if isinstance(value, str):
        value = value.split(",")
    if not isinstance(value, (tuple, list)) or len(value) != 2:
        _reject("parse_error", where, f"invalid coordinate {value!r}")
    return tuple(_number(part, where) for part in value)


def _executables(value, where):
    """Scan executable fields, without interpreting dialogue as JavaScript."""
    if isinstance(value, list):
        for entry in value:
            _executables(entry, where)
    elif isinstance(value, dict):
        if value.get("type") in ("comment", "text"):
            return
        for name, entry in value.items():
            if name in {"condition", "function", "itemEffect", "canUseItemEffect", "useItemEffect",
                        "need", "parallelDo", "script", "value"}:
                _check_rng(entry, where)
            _executables(entry, where)


def _actions(raw, where, common, stack=()):
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = [raw]
    result = []
    for action in _array(raw, where):
        if isinstance(action, str):
            continue
        action = _object(action, where)
        kind = action.get("type")
        if kind in _UI_ACTIONS:
            continue
        if kind == "insert":
            name = action.get("name")
            if not isinstance(name, str) or name not in common or name in stack or action.get("args"):
                _reject("dynamic_event", where, f"unsupported common event insertion {name!r}")
            result.extend(_actions(common[name], where, common, (*stack, name)))
        else:
            result.append(action)
    return result


def _price(value, where):
    expr = re.sub(r"\s+", "", str(value))
    if expr.isdecimal():
        return int(expr), 0, None
    # The editor emits e.g. 20+2*flag:shop1, with -= and a separate counter increment.
    base, sep, increment = expr.partition("+")
    if not sep or not base.isdecimal():
        _reject("unsupported_shop", where, f"unsupported price {value!r}")
    factors = increment.split("*")
    if len(factors) == 1:
        factors.insert(0, "1")
    if len(factors) == 2:
        step, flag = factors
        if flag.isdecimal():
            step, flag = flag, step
        if step.isdecimal() and int(step) > 0 and re.fullmatch(r"flag:[\w$]+", flag):
            return int(base), int(step), flag[5:]
    _reject("unsupported_shop", where, f"unsupported price {value!r}")


def _shop_choice(choice, where, common, *, declared=False):
    choice = _object(choice, where)
    if choice.get("condition") not in (None, "", "true", True) or choice.get("_disabled"):
        _reject("unsupported_shop", where, "conditional choice")
    gains = Counter()
    price = currency = counter = None
    actions = _actions(choice.get("action"), where, common)
    if "need" not in choice and actions in ([], [{"type": "break"}]):
        return None
    for action in actions:
        kind = action.get("type")
        if kind == "break" and action is actions[-1]:
            continue
        name = action.get("name")
        operator = "+=" if kind == "addValue" else action.get("operator")
        value = action.get("value")
        if kind not in ("setValue", "addValue") or not isinstance(name, str):
            _reject("unsupported_shop", where, f"unsupported purchase action {kind!r}")
        if name in ("status:money", "status:exp") and operator == "-=" and price is None:
            currency = name
            price = _price(value, where)
            if counter is not None:
                _reject("unsupported_shop", where, "counter advances before payment")
        elif name.startswith("flag:") and operator == "+=" and counter is None and str(value) == "1":
            counter = name[5:]
        elif operator == "+=" and (name in {"status:hp", "status:atk", "status:def", "status:mdef"}
                                   or name in {f"item:{key}" for key in _ALL_KEYS}):
            gains[name] += _number(value, where)
        else:
            _reject("unsupported_shop", where, f"unsupported purchase effect {name!r}")
    need = re.sub(r"\s+", "", str(choice.get("need", "")))
    if currency is None or not need.startswith(currency + ">=") or not gains:
        _reject("unsupported_shop", where, "expected a guarded currency payment and fixed rewards")
    if _price(need.split(">=", 1)[1], where) != price or (price[2] and price[2] != counter):
        _reject("unsupported_shop", where, "purchase guard, payment, or price counter disagree")
    base, step, _ = price
    if base <= 0:
        _reject("unsupported_shop", where, "base price must be positive")
    option = ShopOption(
        str(choice.get("text", "")), None if step else base, gains["status:hp"],
        gains["status:atk"], gains["status:def"], gains["status:mdef"],
        tuple((index, gains[f"item:{key}"]) for index, key in enumerate(_ALL_KEYS)
              if gains[f"item:{key}"]),
    )
    return currency, counter, (base, step), option


def _ratio(value, where):
    if isinstance(value, str) and re.fullmatch(r"\d+(?:\.\d+)?", value.strip()):
        value = float(value) if "." in value else int(value)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        _reject("unsupported_value", where, f"expected a non-negative finite number, got {value!r}")
    return float(value)


_LEVEL_CHOOSE_ENEMY_NUM_FIELDS = frozenset({"hp", "atk", "def", "money", "exp", "n", "damage"})
_LEVEL_CHOOSE_ENEMY_RATIO_FIELDS = frozenset({"defValue", "atkValue", "breakArmor", "counterAttack", "purify"})


def _parse_enemy_override_value(field, raw, where):
    if field == "special":
        parsed = raw
        if isinstance(parsed, str):
            try:
                parsed = json.loads(parsed)
            except json.JSONDecodeError as exc:
                _reject("dynamic_event", where, f"invalid special override {raw!r}: {exc}")
        if type(parsed) is int:
            return parsed
        if isinstance(parsed, list) and all(type(x) is int for x in parsed):
            return list(parsed)
        _reject("dynamic_event", where, f"unsupported special override {raw!r}")
    if field in _LEVEL_CHOOSE_ENEMY_NUM_FIELDS:
        return _number(raw, where)
    if field in _LEVEL_CHOOSE_ENEMY_RATIO_FIELDS:
        return _ratio(raw, where)
    _reject("dynamic_event", where, f"unsupported enemy override field {field!r}")


def _enemy(enemy, where, flags, values=None, *, legacy_v28=False):
    special = enemy.get("special", 0)
    special = special if isinstance(special, list) else [special]
    if any(type(entry) is not int or (entry not in range(10) and entry not in (20, 22)) for entry in special):
        _reject("unsupported_enemy", where, f"special {special!r} cannot be modeled by IR")
    if flags.get("enableAddPoint") and enemy.get("point", 0):
        _reject("unsupported_enemy", where, "battle triggers an attribute point event")
    hits = (2 if 4 in special else 1) * (3 if 5 in special else 1)
    if 6 in special:
        hits *= _number(enemy.get("n") or 4, where, 1)
    vals = values or {}
    break_armor = (
        _ratio((enemy.get("defValue") if legacy_v28 else enemy.get("breakArmor")) or vals.get("breakArmor"),
               f"{where} breakArmor")
        if 7 in special else 0.0
    )
    counter_ratio = (
        _ratio((enemy.get("atkValue") if legacy_v28 else enemy.get("counterAttack")) or vals.get("counterAttack"),
               f"{where} counterAttack")
        if 8 in special else 0.0
    )
    purge_ratio = (
        _ratio((enemy.get("n") if legacy_v28 else enemy.get("purify")) or vals.get("purify"),
               f"{where} purify")
        if 9 in special else 0.0
    )
    fixed_damage = _number(enemy.get("damage", 0), f"{where} damage") if 22 in special else 0
    base = (
        _number(enemy.get("hp"), where, 1),
        _number(enemy.get("atk"), where),
        _number(enemy.get("def"), where),
        _number(enemy.get("exp", 0), where),
        int(1 in special), 2 in special, hits, int(3 in special),
        _number(enemy.get("money", 0), where),
    )
    if fixed_damage:
        return base + ((break_armor, counter_ratio, 3 if counter_ratio else 0, purge_ratio, fixed_damage),)
    if any((break_armor, counter_ratio, purge_ratio)):
        return base + ((break_armor, counter_ratio, 3 if counter_ratio else 0, purge_ratio),)
    return base


def _item_effects(item_id, item, ratio, values, where):
    effect = item.get("itemEffect")
    if effect is None:
        stat = _ITEMS.get(item_id)
        if stat is None:
            _reject("unsupported_item", where, "item has no known static effect")
        return [(stat, _number(values.get(item_id), where) * ratio)]
    if isinstance(effect, str):
        parts = [part.strip() for part in effect.split(";") if part.strip()]
        effects = []
        for part in parts:
            match = re.fullmatch(
                r"core\.status\.hero\.(hp|atk|def|mdef)\s*\+=\s*"
                r"(\d+|core\.values\.[\w$]+)(\s*\*\s*core\.status\.thisMap\.ratio)?",
                part,
            )
            if not match:
                _reject("unsupported_item", where, "custom itemEffect")
            stat, amount, multiply = match.groups()
            if amount.startswith("core.values."):
                amount = values.get(amount.removeprefix("core.values."))
            effects.append((stat, _number(amount, where) * (ratio if multiply else 1)))
        if effects:
            return effects
    _reject("unsupported_item", where, "custom itemEffect")


def _is_positive_exp_only_shop(definition, common):
    if definition.get("item") or definition.get("commonEvent"):
        return False
    raw_choices = definition.get("choices")
    if not isinstance(raw_choices, list) or not raw_choices:
        return False
    saw_choice = False
    for raw in raw_choices:
        if not isinstance(raw, dict):
            return False
        if raw.get("condition") not in (None, "", "true", True) or raw.get("_disabled"):
            return False
        try:
            actions = _actions(raw.get("action"), "shop", common)
        except UnsupportedTowerError:
            return False
        if "need" not in raw and actions in ([], [{"type": "break"}]):
            continue
        need = re.sub(r"\s+", "", str(raw.get("need", "")))
        if not need.startswith("status:exp>="):
            return False
        try:
            base, _, _ = _price(need.split(">=", 1)[1], "shop")
        except UnsupportedTowerError:
            return False
        if base <= 0:
            return False
        has_exp_payment = any(
            act.get("type") in ("setValue", "addValue")
            and act.get("name") == "status:exp"
            and act.get("operator") == "-="
            for act in actions
        )
        if not has_exp_payment:
            return False
        saw_choice = True
    return saw_choice


class _Project:
    def __init__(self, directory, difficulty=None):
        root = Path(directory)
        self.directory = root if (root / "data.js").is_file() else root / "project"
        self.difficulty = difficulty
        self.report = {
            "name": root.name, "template_family": "mota-js", "parse_error": None,
            "nonstandard_gimmick": None, "custom_combat_formula": None, "has_combat_rng": False,
            "total_maps": 0, "playable_maps": 0, "monsters_total": 0, "monster_types": 0,
            "keys_total": 0, "keys_by_name": {}, "doors_total": 0, "doors_by_name": {},
            "gems_count": 0, "potions_count": 0, "shops_count": 0, "has_ending": False,
        }
        self.cells = set()
        self.events = {}
        self.goals = set()
        self.portals = {}
        self.shops = []
        self.counters = {}
        self.enemy_ids = set()
        self.shop_defs = {}
        self.shop_locations = {}
        self.stairs = {}
        self.free_doors = set()
        self.special_doors = set()
        self.sentry_gates = {}
        self.gate_at = None
        self.sentry_events = frozenset()
        self.cross_positions = []
        self.invincible_enemies = set()
        self.event_prereqs = {}
        self.has_initial_cross = False
        self.uses_steel_key = False
        self.has_fly = False
        self.level_choices = []
        self.functions_sha256 = None

    def scan(self):
        self.plugins = self.read("plugins")
        func_path = self.directory / "functions.js"
        if func_path.is_file():
            try:
                func_src = func_path.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeError) as exc:
                _reject("parse_error", "functions.js", str(exc))
            self.functions_sha256 = functions_digest(func_src)
            self.read("functions")
        data = self.read("data")
        main = _object(data.get("main", {}), "data.js main")
        first = _object(data.get("firstData"), "data.js firstData")
        self.first = first
        self.hero = _object(first.get("hero"), "data.js hero")
        self.flags = _object(data.get("flags", {}), "data.js flags")
        self.hero_flags = _object(self.hero.get("flags", {}), "data.js hero.flags")
        self.values = _object(data.get("values", {}), "data.js values")
        self.enemies = self.read("enemys")
        self.items = self.read("items")
        self.tiles = self.read("maps")
        common = self.read("events")
        self.common = _object(common.get("commonEvent", {}), "events.js commonEvent")
        _executables(common, "events.js")
        if set(common) - {"commonEvent"}:
            _reject("dynamic_event", "events.js", "unrecognized global events")

        floor_ids = _array(main.get("floorIds"), "data.js main.floorIds")
        self.report["total_maps"] = len(floor_ids)
        self.floors = {}
        self.floor_numbers = {}
        self.floor_id_by_num = {}
        for index, floor_id in enumerate(floor_ids, 1):
            if (not isinstance(floor_id, str) or not re.fullmatch(r"[\w-]+", floor_id)
                    or floor_id in self.floor_numbers):
                _reject("parse_error", "data.js main.floorIds", f"invalid or repeated floor ID {floor_id!r}")
            floor = _read(self.directory / "floors" / f"{floor_id}.js", "floor", floor_id)
            if floor.get("floorId", floor_id) != floor_id:
                _reject("parse_error", floor_id, "declared floorId differs from assignment")
            self.floor_numbers[floor_id] = index
            self.floor_id_by_num[index] = floor_id
            self.floors[floor_id] = floor
        if not self.floors:
            _reject("parse_error", "data.js main.floorIds", "no floors")

        self._validate_configuration(main, first)
        self.quick_shop_availability = {floor.get("canUseQuickShop") is not False for floor in self.floors.values()}
        visited = _object(self.hero_flags.get("__shops__", {}), "hero.flags.__shops__")
        for shop in _array(first.get("shops", []), "data.js firstData.shops"):
            shop = _object(shop, "data.js firstData.shops")
            shop_id = shop.get("id")
            if not isinstance(shop_id, str) or shop_id in self.shop_defs:
                _reject("parse_error", "data.js firstData.shops", f"invalid or repeated shop ID {shop_id!r}")
            self.shop_defs[shop_id] = shop
        self.explicit_visited_shops = {
            shop_id for shop_id in self.shop_defs
            if _object(visited.get(shop_id, {}), f"hero.flags.__shops__.{shop_id}").get("visited")
        }
        self.auto_quick_shops = {
            shop_id for shop_id, sdef in self.shop_defs.items()
            if not sdef.get("item") and not sdef.get("commonEvent") and not sdef.get("mustEnable")
        }
        self.previsited_shops = self.explicit_visited_shops | self.auto_quick_shops
        for floor_id, floor in self.floors.items():
            self._scan_floor(floor_id, floor)
        self._finalize_sentry_gates()
        self._resolve_portals()
        self._remote_shops()

        self.initial = self._initial_state()
        self._finalize_invincibles()
        if self.has_fly and (
            self.flags.get("flyRecordPosition")
            or any(floor.get("flyPoint") for floor in self.floors.values())
            or not all(self.portals.get(dst) == src for src, dst in self.portals.items())
        ):
            _reject("unsupported_item", "fly", "fly tool is not reachability-equivalent to symmetric stairs")
        self.report["has_ending"] = bool(self.goals)
        if len(self.goals) > 1:
            _reject("unsupported_ending", "floors", "multiple win coordinates")
        if self.initial.at in self.goals:
            _reject("unsupported_ending", "floors", "win on the initial coordinate")

    def read(self, family):
        return _read(self.directory / f"{family}.js", family)

    def _validate_configuration(self, main, first):
        if main.get("floorPartitions") or self.flags.get("startUsingCanvas"):
            _reject("dynamic_event", "data.js", "floor partitions or executable start canvas")
        difficulty = _array(main.get("levelChoose", []), "data.js main.levelChoose")
        empty_choices = 0
        has_static_bonus = False
        static_stats = {"status:hp", "status:atk", "status:def", "status:mdef", "status:money", "status:exp"}
        self.level_choices = []
        for choice in difficulty:
            choice = _object(choice, "data.js main.levelChoose")
            actions = _actions(choice.get("action"), "data.js main.levelChoose", self.common)
            name_val = choice.get("name")
            title_val = choice.get("title")
            label = str(name_val or title_val or f"choice_{len(self.level_choices) + 1}")
            if not actions:
                empty_choices += 1
                self.level_choices.append((label, name_val, title_val, (), (), ()))
                continue
            overrides = []
            enemy_overrides = []
            value_overrides = []
            for act in actions:
                kind = act.get("type")
                name = act.get("name")
                op = "+=" if kind == "addValue" else act.get("operator")
                if kind == "setEnemy" and isinstance(act.get("id"), str) and isinstance(name, str):
                    enemy_id = act["id"]
                    if enemy_id not in self.enemies or not isinstance(self.enemies[enemy_id], dict):
                        _reject("dynamic_event", "data.js main.levelChoose", f"unknown enemy {enemy_id!r}")
                    enemy_overrides.append((enemy_id, name, _parse_enemy_override_value(name, act.get("value"), "data.js main.levelChoose")))
                elif kind == "setGlobalValue" and isinstance(name, str) and op in (None, "="):
                    value_overrides.append((name, _number(act.get("value"), "data.js main.levelChoose")))
                elif kind in ("setValue", "addValue") and op in (None, "=", "+=") and name in static_stats:
                    overrides.append((name.removeprefix("status:"), op, _number(act.get("value"), "data.js main.levelChoose")))
                else:
                    _reject("dynamic_event", "data.js main.levelChoose",
                            f"unsupported actions {[a.get('type') for a in actions]!r}")
            self.level_choices.append(
                (label, name_val, title_val, tuple(overrides), tuple(enemy_overrides), tuple(value_overrides))
            )
            has_static_bonus = True
        if has_static_bonus and empty_choices != 1:
            _reject("dynamic_event", "data.js main.levelChoose", "ambiguous default difficulty in levelChoose")
        if self.level_choices:
            self.report["difficulties"] = [entry[0] for entry in self.level_choices]
        if self.difficulty is not None:
            matched_choice = next(
                (entry for entry in self.level_choices if self.difficulty in (entry[0], entry[1], entry[2])),
                None,
            )
            if matched_choice is None:
                _reject("unsupported_value", "data.js main.levelChoose", f"unknown difficulty {self.difficulty!r}")
            _, _, _, _, enemy_ovs, value_ovs = matched_choice
            if enemy_ovs:
                self.enemies = dict(self.enemies)
                for enemy_id, field, val in enemy_ovs:
                    self.enemies[enemy_id] = {**self.enemies[enemy_id], field: val}
            if value_ovs:
                self.values = {**self.values, **{k: v for k, v in value_ovs}}
        status_bar = _array(self.flags.get("statusBarItems", []), "data.js flags.statusBarItems")
        for flag in ("enableNegativeDamage", "enableHPMax"):
            if self.flags.get(flag) or flag in status_bar:
                _reject("nonstandard_gimmick", "data.js flags", flag)
        if first.get("levelUp") and ("enableLevelUp" in status_bar or self.flags.get("enableLevelUp")):
            _reject("dynamic_event", "data.js firstData.levelUp", "automatic level-up")
        for flag in ("poison", "weak", "curse", "skill", "enemyOnPoint", "__extraTurn__"):
            if self.hero_flags.get(flag):
                _reject("nonstandard_gimmick", "data.js hero.flags", flag)
        self._effect(first.get("startText"), "data.js firstData.startText")

    def _position(self, floor_id, coord, where):
        if not isinstance(floor_id, str) or floor_id not in self.floor_numbers:
            _reject("unsupported_floor", where, f"unknown floor {floor_id!r}")
        return self.floor_numbers[floor_id], *_xy(coord, where)

    def _initial_state(self):
        hero = self.hero
        loc = _object(hero.get("loc"), "data.js hero.loc")
        at = self._position(self.first.get("floorId"), (loc.get("x"), loc.get("y")), "data.js hero.loc")
        if at not in self.cells or at in self.events or at in self.free_doors or at in self.special_doors:
            _reject("unsupported_floor", "data.js hero.loc", "initial position is not clear ground")
        if hero.get("equipment"):
            _reject("unsupported_item", "data.js hero.equipment", "equipped items")
        inventory = _hero_inventory(hero)
        if inventory.get("fly", 0) > 0:
            self._validate_fly_item("data.js hero.items")
            self.has_fly = True
        if inventory.get("cross", 0) > 0:
            self._validate_cross_item("data.js hero.items")
            self.has_initial_cross = True
        if inventory.get("steelKey", 0) > 0:
            self.uses_steel_key = True
        stats = {
            "hp": _number(hero.get("hp"), "hero.hp", 1),
            "atk": _number(hero.get("atk"), "hero.atk"),
            "def": _number(hero.get("def"), "hero.def"),
            "mdef": _number(hero.get("mdef", 0), "hero.mdef"),
            "exp": _number(hero.get("exp", 0), "hero.exp"),
            "money": _number(hero.get("money", 0), "hero.money"),
        }
        if self.difficulty is not None:
            matched = next(
                (overrides for label, name_val, title_val, overrides, _, _ in self.level_choices
                 if self.difficulty in (label, name_val, title_val)),
                None,
            )
            if matched is None:
                _reject("unsupported_value", "data.js main.levelChoose", f"unknown difficulty {self.difficulty!r}")
            for key, op, value in matched:
                stats[key] = stats[key] + value if op == "+=" else value
            if stats["hp"] < 1:
                _reject("unsupported_value", "data.js main.levelChoose", "hero hp must be >= 1")
        active_keys = _ALL_KEYS if self.uses_steel_key else _KEYS
        return IRState(
            at=at, hp=stats["hp"],
            attack=stats["atk"], defense=stats["def"],
            ward=stats["mdef"], xp=stats["exp"],
            rank=_number(hero.get("lv", 1), "hero.lv", 1) - 1,
            keys=tuple(inventory[key] for key in active_keys), gold=stats["money"],
            shop_counts=tuple(_number(self.hero_flags.get(name, 0), f"hero.flags.{name}")
                              for name in self.counters),
        )

    def _effect(self, raw, where, allowed=()):
        _executables(raw, where)
        actions = _actions(raw, where, self.common)
        if not actions:
            return None
        kind = actions[0].get("type")
        if len(actions) == 1 and kind in allowed:
            return actions[0]
        _reject("dynamic_event", where, f"unsupported actions {[act.get('type') for act in actions]!r}")

    def _coordinate_table(self, floor, key, bounds, where):
        entries = _object(floor.get(key) or {}, f"{where} {key}")
        table = {}
        for coord, value in entries.items():
            pos = _xy(coord, f"{where} {key}")
            if pos not in bounds or pos in table:
                _reject("parse_error", f"{where} {key}", f"out of bounds or repeated coordinate {coord!r}")
            if value is not None:
                table[pos] = value
        return table

    def _scan_first_arrive(self, floor_id, raw, where):
        if floor_id != self.first.get("floorId"):
            self._effect(raw, where)
            return
        actions = _actions(raw, where, self.common)
        for act in actions:
            kind = act.get("type")
            name = act.get("name")
            op = "+=" if kind == "addValue" else act.get("operator")
            if kind not in ("setValue", "addValue") or name not in ("item:book", "item:fly") or op not in (None, "=", "+="):
                _reject("dynamic_event", where, f"unsupported actions {[a.get('type') for a in actions]!r}")
            val = _number(act.get("value"), where)
            if name == "item:fly" and val > 0:
                self._validate_fly_item(where)
                self.has_fly = True

    def _validate_fly_item(self, where):
        item = _object(self.items.get("fly"), f"{where} item fly")
        _executables(item, where)
        if item.get("cls") != "constants" or any(item.get(k) for k in ("itemEffect", "useItemEvent", "equip")):
            _reject("unsupported_item", where, "custom effect on 'fly'")
        use_effect = item.get("useItemEffect")
        if use_effect is not None and (
            not isinstance(use_effect, str)
            or not re.fullmatch(r"\s*core\.ui\.drawFly\([^;]*\)\s*;?\s*", use_effect)
        ):
            _reject("unsupported_item", where, "custom useItemEffect on 'fly'")

    def _validate_book_item(self, where):
        item = _object(self.items.get("book"), f"{where} item book")
        _executables(item, where)
        if any(item.get(k) for k in ("itemEffect", "useItemEvent", "equip")):
            _reject("unsupported_item", where, "custom effect on 'book'")
        use_effect = item.get("useItemEffect")
        if use_effect is not None and (
            not isinstance(use_effect, str)
            or not re.fullmatch(r"\s*core\.ui\.drawBook\([^;]*\)\s*;?\s*", use_effect)
        ):
            _reject("unsupported_item", where, "custom useItemEffect on 'book'")

    def _validate_cross_item(self, where):
        item = _object(self.items.get("cross"), f"{where} item cross")
        _executables(item, where)
        if item.get("cls") != "constants" or any(
            item.get(k) for k in ("itemEffect", "useItemEffect", "useItemEvent", "equip")
        ):
            _reject("unsupported_item", where, "custom effect on 'cross'")

    def _try_passive_self_hide(self, raw, where):
        actions = _actions(raw, where, self.common)
        if not actions or not any(act.get("type") == "hide" for act in actions):
            return False
        has_hide = False
        grant_fly = False
        has_book = False
        neg_targets = {"status:hp", "status:atk", "status:def", "status:mdef", "status:money", "status:exp"} | {
            f"item:{key}" for key in _ALL_KEYS
        }
        for act in actions:
            kind = act.get("type")
            if kind == "hide":
                if act.get("remove") is not True or act.get("loc") is not None or act.get("floorId") is not None:
                    return False
                has_hide = True
            elif kind in ("setValue", "addValue"):
                name = act.get("name")
                op = "+=" if kind == "addValue" else act.get("operator")
                if name not in ("item:book", "item:fly") or op not in (None, "=", "+="):
                    return False
                val = _number(act.get("value"), where)
                if name == "item:book" and val > 0:
                    has_book = True
                elif name == "item:fly" and val > 0:
                    grant_fly = True
            elif kind == "choices":
                if act.get("timeout"):
                    return False
                raw_choices = _array(act.get("choices"), where)
                has_free_opt = False
                for raw_opt in raw_choices:
                    opt = _object(raw_opt, where)
                    if opt.get("_disabled") or opt.get("condition") not in (None, "", "true", True):
                        return False
                    sub = _actions(opt.get("action"), where, self.common)
                    if not opt.get("need") and not sub:
                        has_free_opt = True
                        continue
                    if not sub:
                        return False
                    for sub_act in sub:
                        if (
                            sub_act.get("type") != "setValue"
                            or sub_act.get("operator") != "-="
                            or sub_act.get("name") not in neg_targets
                        ):
                            return False
                        sub_val = sub_act.get("value")
                        if isinstance(sub_val, str) and re.fullmatch(r"\d+", sub_val.strip()):
                            sub_val = int(sub_val)
                        if type(sub_val) is not int or sub_val < 1:
                            return False
                if not has_free_opt:
                    return False
            else:
                return False
        if not has_hide:
            return False
        if has_book:
            self._validate_book_item(where)
        if grant_fly:
            self._validate_fly_item(where)
            self.has_fly = True
        return True

    def _scan_floor(self, floor_id, floor):
        where = f"floors/{floor_id}.js"
        _executables(floor, where)
        if any(floor.get(field) for field in ("cannotMove", "cannotMoveIn", "autoEvent", "parallelDo")):
            _reject("dynamic_event", where, "directional movement, auto, or parallel events")
        self._scan_first_arrive(floor_id, floor.get("firstArrive"), f"{where} firstArrive")
        self._effect(floor.get("eachArrive"), f"{where} eachArrive")
        for layer in ("bg2map", "fg2map"):
            raw_layer = floor.get(layer)
            if raw_layer is not None:
                rows_layer = _array(raw_layer, f"{where} {layer}")
                for row in rows_layer:
                    for cell in _array(row, f"{where} {layer}"):
                        if cell != 0:
                            _reject("unsupported_floor", where, f"non-empty {layer} layer")
        rows = _array(floor.get("map"), where)
        height = _number(floor.get("height", len(rows)), where, 1)
        width = _number(floor.get("width", len(rows[0]) if rows and isinstance(rows[0], list) else 0),
                        where, 1)
        if len(rows) != height or any(not isinstance(row, list) or len(row) != width for row in rows):
            _reject("parse_error", where, "map dimensions do not match grid")
        bounds = {(x, y) for y in range(height) for x in range(width)}
        for (x, y), action in self._coordinate_table(floor, "beforeBattle", bounds, where).items():
            self._effect(action, f"{where} ({x},{y}) beforeBattle")
        tables = {key: self._coordinate_table(floor, key, bounds, where)
                  for key in ("events", "changeFloor", "afterBattle", "afterOpenDoor", "afterGetItem")}
        ratio = _number(floor.get("ratio", 1), f"{where} ratio", 1)
        floor_num = self.floor_numbers[floor_id]
        for y, row in enumerate(rows):
            for x, tile in enumerate(row):
                at = (floor_num, x, y)
                loc = f"{where} ({x},{y})"
                entries = {key: table.get((x, y)) for key, table in tables.items()}
                self._scan_cell(at, tile, entries, ratio, loc)
        self.report["playable_maps"] += 1

    def _scan_cell(self, at, number, entries, ratio, where):
        tile_key = str(_number(number, where))
        tile = _object(self.tiles.get(tile_key, {}) if tile_key == "0" else self.tiles.get(tile_key), where)
        tile_id = tile.get("id", "")
        cls = tile.get("cls", "")
        if not isinstance(tile_id, str) or not isinstance(cls, str):
            _reject("parse_error", where, "invalid map tile ID or class")
        _executables(tile, where)
        if tile.get("script") or tile.get("event") or tile.get("cannotMove") or tile.get("cannotMoveIn"):
            _reject("dynamic_event", where, f"script or movement restriction on tile {tile_id!r}")

        walkable = tile_key == "0" or (not tile["noPass"] if tile.get("noPass") is not None
                                      else tile.get("canPass", cls == "items"))
        trigger = tile.get("trigger")
        raw = entries["events"]
        if isinstance(raw, dict):
            extra = set(raw) - {"data", "trigger", "enable", "noPass", "animate", "opacity", "filter"}
            if extra or raw.get("enable") is False or raw.get("trigger") not in (None, "action"):
                _reject("dynamic_event", where, f"unsupported tile event override {sorted(extra)!r}")
            if raw.get("noPass") is not None:
                walkable = not raw["noPass"]
            trigger = raw.get("trigger") or trigger
            raw = raw.get("data")

        is_enemy = cls.startswith("enemy") or trigger == "battle"
        is_door = tile_id in _DOORS or trigger == "openDoor"
        is_item = cls == "items" or trigger == "getItem"
        if sum((is_enemy, is_door, is_item)) > 1:
            _reject("unsupported_tile", where, f"ambiguous tile {tile_id!r}")

        passive_hidden = (
            raw is not None
            and not is_enemy
            and not is_door
            and not is_item
            and not walkable
            and entries["changeFloor"] is None
            and self._try_passive_self_hide(raw, where)
        )
        event = None if passive_hidden else self._effect(raw, where, ("win", "changeFloor", "choices", "openShop"))

        if is_enemy:
            if walkable or event or trigger not in (None, "battle"):
                _reject("unsupported_enemy", where, f"nonstandard trigger or passability for {tile_id!r}")
            self.report["monsters_total"] += 1
            self.enemy_ids.add(tile_id)
            self.report["monster_types"] = len(self.enemy_ids)
            enemy = _object(self.enemies.get(tile_id), f"{where} enemy {tile_id}")
            _executables(enemy, where)
            enemy_where = f"{where} enemy {tile_id}"
            self._effect(enemy.get("beforeBattle"), f"{enemy_where} beforeBattle")
            ending = self._effect_combined(entries["afterBattle"], enemy.get("afterBattle"), enemy_where, at=at)
            if ending:
                self.goals.add(at)
            raw_special = enemy.get("special", 0)
            special_list = raw_special if isinstance(raw_special, list) else [raw_special]
            if 20 in special_list:
                self.invincible_enemies.add(at)
            self._add_event(
                at, "monster",
                _enemy(
                    enemy, enemy_where, self.flags, self.values,
                    legacy_v28=(self.functions_sha256 in _V28_FUNCTIONS_SHA256),
                ),
                enemy.get("name") or tile_id,
            )
        elif is_door:
            if walkable or event or trigger not in (None, "openDoor"):
                _reject("unsupported_door", where, f"nonstandard trigger or passability for {tile_id!r}")
            default = {_DOORS[tile_id]: 1} if tile_id in _DOORS else {}
            door = _object(tile.get("doorInfo", {}), where)
            keys = _object(door.get("keys", default), where)
            if all(type(count) is int and count == 0 for count in keys.values()):
                if door.get("condition") or door.get("event"):
                    _reject("unsupported_door", where, f"conditional free door {tile_id!r}")
                self._effect(door.get("afterOpenDoor"), f"{where} door afterOpenDoor")
                self.free_doors.add(at)
            elif keys == {"specialKey": 1}:
                if door.get("condition") or door.get("event"):
                    _reject("unsupported_door", where, f"conditional gate door {tile_id!r}")
                self._effect(door.get("afterOpenDoor"), f"{where} door afterOpenDoor")
                self.special_doors.add(at)
            else:
                if len(keys) != 1:
                    _reject("unsupported_door", where, f"door requires {keys!r}")
                key, count = next(iter(keys.items()))
                if key not in _ALL_KEYS or type(count) is not int or count != 1:
                    _reject("unsupported_door", where, f"door requires {keys!r}")
                color = _ALL_KEYS.index(key)
                if color == 4:
                    self.uses_steel_key = True
                name = tile.get("name") or f"{_ALL_KEY_NAMES[color]}门"
                self._count_named("doors", name)
                self._add_event(at, "door", color, name)
        elif is_item:
            if event or trigger not in (None, "getItem"):
                _reject("unsupported_item", where, f"nonstandard trigger for {tile_id!r}")
            self._scan_item(at, tile_id, ratio, where)
        elif trigger not in (None, "null", "action", "changeFloor"):
            _reject("unsupported_tile", where, f"{tile_id!r} uses trigger {trigger!r}")
        elif tile_id == "lavaNet" and _number(self.values.get("lavaDamage", 100), where) == 0:
            walkable = True
        elif tile_id in ("lavaNet", "poisonNet", "weakNet", "curseNet", "ice"):
            _reject("unsupported_tile", where, f"hazard {tile_id!r}")

        for key, applies in (("afterBattle", is_enemy), ("afterOpenDoor", is_door), ("afterGetItem", is_item)):
            if key != "afterBattle" or not applies:
                self._effect(entries[key], f"{where} {key}")

        if walkable or is_enemy or is_door or is_item or passive_hidden:
            self.cells.add(at)
        if passive_hidden:
            self.free_doors.add(at)
        if tile_id in ("upFloor", "downFloor"):
            self.stairs.setdefault((at[0], tile_id), []).append(at)
        portal = entries["changeFloor"]
        if event:
            kind = event["type"]
            if kind == "win":
                self.goals.add(at)
                self._add_event(at, "goal", None, event.get("reason") or "胜利")
            elif kind == "changeFloor" and portal is None:
                portal = event
            elif kind in ("choices", "openShop") and portal is None and not walkable:
                self._local_shop(at, event, where)
            else:
                _reject("dynamic_event", where, f"unsupported {kind} placement")
        if portal is not None:
            if at not in self.cells or at in self.events or at in self.free_doors or at in self.special_doors:
                _reject("unsupported_portal", where, "portal overlaps a blocker or interaction")
            self.portals[at] = _object(portal, where)
        elif trigger == "changeFloor":
            _reject("unsupported_portal", where, "missing changeFloor destination")

    def _count_named(self, category, name):
        self.report[f"{category}_total"] += 1
        counts = self.report[f"{category}_by_name"]
        counts[name] = counts.get(name, 0) + 1

    def _add_event(self, at, kind, value, name):
        self.events[at] = EventIR(len(self.events) + 1, at, kind, value, str(name), str(name))

    def _parse_open_door_action(self, act, floor_num, where):
        if act.get("type") != "openDoor":
            return None
        target_floor = act.get("floorId")
        if target_floor is None or target_floor == ":now":
            target_fid = self.floor_id_by_num[floor_num]
        elif target_floor in (":before", ":next"):
            idx = floor_num + (-1 if target_floor == ":before" else 1)
            target_fid = self.floor_id_by_num.get(idx)
            if target_fid is None:
                return None
        elif isinstance(target_floor, str):
            target_fid = target_floor
        else:
            return None
        if target_fid not in self.floor_numbers:
            return None
        return self._position(target_fid, act.get("loc"), where)

    def _effect_combined(self, first, second, where, *, at=None):
        actions = _actions(first, where, self.common) + _actions(second, where, self.common)
        if not actions:
            return False
        if len(actions) == 1 and actions[0].get("type") == "win":
            return True
        if at is not None:
            if len(actions) == 1 and actions[0].get("type") == "openDoor":
                gate_pos = self._parse_open_door_action(actions[0], at[0], where)
                if gate_pos is not None:
                    self.sentry_gates.setdefault((None, 1, gate_pos), []).append(at)
                    return False
            if len(actions) == 2 and actions[0].get("type") in ("setValue", "addValue") and actions[1].get("type") == "if":
                inc, branch = actions
                inc_name = inc.get("name")
                inc_op = "+=" if inc.get("type") == "addValue" else inc.get("operator")
                if (
                    isinstance(inc_name, str)
                    and inc_name.startswith("flag:")
                    and inc_op == "+="
                    and str(inc.get("value")).strip() == "1"
                ):
                    flag_name = inc_name[5:]
                    cond = str(branch.get("condition", "")).strip()
                    while len(cond) >= 2 and cond[0] == "(" and cond[-1] == ")":
                        cond = cond[1:-1].strip()
                    m = re.fullmatch(r"flag:([\w$]+)\s*(?:===|==|>=)\s*(\d+)", cond)
                    false_acts = _actions(branch.get("false"), where, self.common)
                    true_acts = _actions(branch.get("true"), where, self.common)
                    if (
                        m
                        and m.group(1) == flag_name
                        and int(m.group(2)) >= 1
                        and not false_acts
                        and len(true_acts) == 1
                        and true_acts[0].get("type") == "openDoor"
                    ):
                        gate_pos = self._parse_open_door_action(true_acts[0], at[0], where)
                        if gate_pos is not None:
                            self.sentry_gates.setdefault((flag_name, int(m.group(2)), gate_pos), []).append(at)
                            return False
        _reject("dynamic_event", where, f"unsupported afterBattle actions {[act.get('type') for act in actions]!r}")

    def _finalize_sentry_gates(self):
        if not self.sentry_gates and not self.special_doors:
            return
        if len(self.sentry_gates) != 1 or self.special_doors != {pos for _, _, pos in self.sentry_gates}:
            _reject("unsupported_door", "floors", "specialDoor requires a unique matching sentry gate")
        (flag_name, threshold, gate_pos), sentries = next(iter(self.sentry_gates.items()))
        if len(sentries) != threshold or (flag_name is not None and self.hero_flags.get(flag_name, 0) != 0):
            _reject("unsupported_door", "floors", "specialDoor sentry count or flag state mismatch")
        self.gate_at = gate_pos
        self.sentry_events = frozenset((pos[0], self.events[pos].id) for pos in sentries)

    def _finalize_invincibles(self):
        if not self.invincible_enemies or self.has_initial_cross:
            return
        if len(self.cross_positions) != 1:
            _reject("unsupported_enemy", "floors", "invincible enemy requires a unique cross item")
        cross_pos = self.cross_positions[0]
        self.event_prereqs = {pos: (cross_pos,) for pos in self.invincible_enemies}

    def _scan_item(self, at, tile_id, ratio, where):
        item = _object(self.items.get(tile_id), f"{where} item {tile_id}")
        _executables(item, where)
        name = str(item.get("name") or tile_id)
        if tile_id in (*_ALL_KEYS, "book", "fly", "cross"):
            if tile_id == "fly":
                self._validate_fly_item(where)
                self.has_fly = True
                return
            if tile_id == "book":
                self._validate_book_item(where)
                return
            if tile_id == "cross":
                self._validate_cross_item(where)
                self.cross_positions.append(at)
                self._add_event(at, "item", "cross", name)
                return
            if any(item.get(k) for k in ("itemEffect", "useItemEffect", "useItemEvent", "equip")):
                _reject("unsupported_item", where, f"custom effect on {tile_id!r}")
            idx = _ALL_KEYS.index(tile_id)
            if idx == 4:
                self.uses_steel_key = True
            self._count_named("keys", name)
            self._add_event(at, "key", idx, name)
            return
        cls = item.get("cls", "items")
        is_classic_equip = (
            cls == "equips"
            and not self.flags.get("equipboxButton")
            and not item.get("useItemEvent")
            and not item.get("useItemEffect")
            and bool(item.get("itemEffect"))
        )
        if item.get("useItemEvent") or (not is_classic_equip and (item.get("equip") or cls != "items")):
            _reject("unsupported_item", where, f"usable or equippable item {tile_id!r}")
        effects = _item_effects(tile_id, item, ratio, self.values, f"{where} item {tile_id}")
        if all(stat == "hp" for stat, _ in effects):
            self.report["potions_count"] += 1
            self._add_event(at, "hp", sum(amount for _, amount in effects), name)
        elif all(stat in _STATS for stat, _ in effects):
            self.report["gems_count"] += 1
            if len(effects) == 1:
                stat, amount = effects[0]
                self._add_event(at, "stat", (_STATS[stat], amount), name)
            else:
                self._add_event(at, "stat", tuple((_STATS[stat], amount) for stat, amount in effects), name)
        else:
            _reject("unsupported_item", where, "mixed hp and stat itemEffect")


    def _local_shop(self, at, event, where):
        if event["type"] == "choices":
            if event.get("timeout"):
                _reject("unsupported_shop", where, "timed choices")
            self._add_shop(event, where, at)
            return
        shop_id = event.get("id")
        if not isinstance(shop_id, str) or shop_id not in self.shop_defs:
            _reject("unsupported_shop", where, f"unknown shop {shop_id!r}")
        if not self.plugins.get("shop"):
            _reject("unsupported_shop", where, "openShop requires the standard shop plugin")
        if shop_id in self.shop_locations:
            _reject("unsupported_shop", where, f"openShop {shop_id!r} appears at multiple coordinates")
        self.shop_locations[shop_id] = at
        if True in self.quick_shop_availability and shop_id not in self.previsited_shops:
            _reject("unsupported_shop", where, "openShop dynamically unlocks quick shopping")
        if event.get("open") is not True:
            _reject("unsupported_shop", where, "openShop must open the shop immediately")
        if True not in self.quick_shop_availability:
            self._add_shop(self.shop_defs[shop_id], where, at, declared=True)

    def _remote_shops(self):
        diff_xp = 0
        if self.difficulty is not None:
            matched = next(
                (overrides for label, name_val, title_val, overrides, _, _ in self.level_choices
                 if self.difficulty in (label, name_val, title_val)),
                (),
            )
            diff_xp = sum(val for key, _, val in matched if key == "exp")
        max_xp = (
            _number(self.hero.get("exp", 0), "hero.exp")
            + diff_xp
            + sum(e.value[3] for e in self.events.values() if e.kind == "monster")
        )
        for shop_id, definition in self.shop_defs.items():
            if shop_id not in self.previsited_shops or True not in self.quick_shop_availability:
                continue
            if (
                shop_id in self.auto_quick_shops
                and shop_id not in self.explicit_visited_shops
                and shop_id not in self.shop_locations
                and max_xp == 0
                and _is_positive_exp_only_shop(definition, self.common)
            ):
                continue
            where = f"data.js shop {shop_id}"
            if len(self.quick_shop_availability) > 1:
                _reject("unsupported_shop", where, "quick shop availability varies by floor")
            if not self.plugins.get("shop"):
                _reject("unsupported_shop", where, "quick shop requires the standard shop plugin")
            self._add_shop(definition, where, (0, len(self.shops), 0), remote=True, declared=True)

    def _add_shop(self, definition, where, at, *, remote=False, declared=False):
        if definition.get("item") or definition.get("commonEvent"):
            _reject("unsupported_shop", where, "item shop or common-event shop")
        _executables(definition, where)
        choices = []
        for raw in _array(definition.get("choices"), where):
            choice = _shop_choice(raw, where, self.common, declared=declared)
            if choice is not None:
                choices.append(choice)
        if not choices:
            _reject("unsupported_shop", where, "no purchase options")
        if any(kc == 4 for _, _, _, option in choices for kc, _ in option.keys):
            self.uses_steel_key = True
        currency, counter, _, _ = choices[0]
        if any(c[:2] != (currency, counter) for c in choices):
            _reject("unsupported_shop", where, "choices must share currency and counter update")
        linear = {price for _, _, price, option in choices if option.cost is None}
        if len(linear) > 1:
            _reject("unsupported_shop", where, "choices must share the same linear price")
        counter_id = self.counters.setdefault(counter, len(self.counters)) if counter is not None else -1
        pricing = ("linear", *next(iter(linear))) if linear else ("fixed",)
        name = definition.get("textInList") or definition.get("id") or "商店"
        self.shops.append(ShopIR(
            len(self.shops) + 1, at, str(name), "gold" if currency == "status:money" else "xp",
            pricing, counter_id, tuple(option for _, _, _, option in choices), remote,
        ))
        self.report["shops_count"] += 1

    def _resolve_portals(self):
        floor_ids = list(self.floors)
        for at, portal in self.portals.items():
            index, x, y = at
            offset = {":before": -1, ":next": 1}
            floor_id = portal.get("floorId")
            if floor_id is None or floor_id == ":now":
                floor_id = floor_ids[index - 1]
            elif isinstance(floor_id, str) and floor_id in offset:
                target_index = index - 1 + offset[floor_id]
                if not 0 <= target_index < len(floor_ids):
                    _reject("unsupported_portal", at, f"relative floor {floor_id} is out of range")
                floor_id = floor_ids[target_index]
            where = f"changeFloor at {floor_ids[index - 1]} ({x},{y})"
            if not isinstance(floor_id, str) or floor_id not in self.floors:
                _reject("unsupported_portal", where, f"unknown floor {floor_id!r}")
            stair = portal.get("stair")
            if stair in ("upFloor", "downFloor", "flyPoint"):
                coord = self.floors[floor_id].get(stair)
                if coord is None:
                    positions = self.stairs.get((self.floor_numbers[floor_id], stair), ())
                    if len(positions) != 1:
                        _reject("unsupported_portal", where, f"target {stair}: expected one landing")
                    coord = positions[0][1:]
            elif stair in (None, ""):
                coord = portal.get("loc") or (x, y)
            elif stair == ":now":
                coord = (x, y)
            else:
                _reject("unsupported_portal", where, f"unsupported stair {stair!r}")
            target = self._position(floor_id, coord, where)
            if target not in self.cells or target in self.events or target in self.free_doors or target in self.special_doors:
                _reject("unsupported_portal", where, f"landing {floor_id} {coord!r} is not clear ground")
            self.portals[at] = target

    def tower(self, objective):
        goal = next(iter(self.goals), None)
        mode = "reach_goal"
        if isinstance(objective, (list, tuple)) and len(objective) == 3:
            at = self._position(objective[0], objective[1:], "objective")
            if goal is not None and at != goal:
                _reject("unsupported_ending", "objective", "target differs from the project's terminal win")
            goal = at
        elif objective in ("full_clear", "reach_goal"):
            mode = objective
        elif objective != "auto":
            _reject("unsupported_ending", "objective", f"unsupported objective {objective!r}")
        if goal is None:
            _reject("unsupported_ending", "objective", "no win event; specify (floorId, x, y)")
        at = goal
        if (at == self.initial.at or at in self.portals or at in self.portals.values()
                or at in self.free_doors or at in self.special_doors
                or (at not in self.cells and at not in self.events)):
            _reject("unsupported_ending", "objective", "target is an initial position, portal, or blocked tile")
        existing = self.events.get(at)
        if existing is None:
            self._add_event(at, "goal", None, "目标")
        elif existing.kind not in ("goal", "monster"):
            _reject("unsupported_ending", "objective", "target overlaps a non-terminal interaction")
        self.cells.add(at)
        meta = {"floor_ids": dict(self.floor_numbers), "engine": "h5mota"}
        if self.difficulty is not None:
            meta["difficulty"] = self.difficulty
        key_names = _ALL_KEY_NAMES if self.uses_steel_key else _KEY_NAMES
        return StaticTowerIR(
            str(self.first.get("title") or self.report["name"]), self.cells, self.portals,
            self.events.values(), self.initial, at, at, objective=mode,
            gate_at=self.gate_at, sentry_events=self.sentry_events,
            shops=self.shops, key_names=key_names, metadata=meta,
            event_prereqs=self.event_prereqs,
        )


def _scan(project_dir, difficulty=None):
    project = _Project(project_dir, difficulty=difficulty)
    report = project.report
    try:
        project.scan()
    except UnsupportedTowerError as exc:
        reason = str(exc)
        code, _, detail = reason.partition(":")
        if code in ("parse_error", "custom_combat_formula"):
            report[code] = detail
        elif code == "rng":
            report["has_combat_rng"] = True
        else:
            report["nonstandard_gimmick"] = reason
        tier, reasons, gimmicks = "S2_gimmick_or_unsupported", [reason], [reason]
    else:
        tier, reasons, gimmicks = "S0_pure_static", [], []
        if project.shops:
            tier = "S1_classic_static"
            reasons.append(f"shops={len(project.shops)}")
        if not project.goals:
            reasons.append("explicit_objective_required")
    report.update(tier=tier, reasons=reasons, tier_reasons=reasons, gimmick_reasons=gimmicks)
    return project


def screen_h5mota_project(project_dir):
    """Screen a game root or its project/ directory and report static-model blockers."""
    return _scan(project_dir).report


def load_h5mota(project_dir, objective="auto", difficulty=None):
    """Import a static project. Use a win event or a (floorId, x, y) target.

    'reach_goal' and 'full_clear' select the IR mode for an in-project win.
    Portals model manual step-by-step movement and the replay is an IR replay.
    """
    project = _scan(project_dir, difficulty=difficulty)
    if project.report["gimmick_reasons"]:
        raise UnsupportedTowerError(project.report["gimmick_reasons"][0])
    return project.tower(objective)

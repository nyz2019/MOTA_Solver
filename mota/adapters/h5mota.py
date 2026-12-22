"""Import the declarative, static subset of mota-js projects without running JavaScript."""
import json
import math
import re
from collections import Counter
from hashlib import sha256
from pathlib import Path

from ..h5_script_events import (
    compile_after_battle_script,
    compile_auto_event_page,
    compile_common_event_shop,
    compile_one_way_secret_wall_tile,
    compile_script_event,
    compile_start_first_arrive,
    compile_system_event_common,
    is_benign_constant_item,
    is_ranking_win_after_battle,
    is_valid_fly_can_use,
    parse_plugin_system_events,
)
from ..h5_spatial_tools import (
    BombSpec,
    BreakSpec,
    FlySpec,
    PickupGrantSpec,
    extract_spatial_tool_spec,
    select_tactical_break_targets,
)
from ..ir import EventIR, IRState, ShopIR, ShopOption, StaticTowerIR, UnsupportedTowerError


_KEYS = ("yellowKey", "blueKey", "redKey", "greenKey")
_KEY_NAMES = ("黄", "蓝", "红", "绿")
_ALL_KEYS = (*_KEYS, "steelKey")
_ALL_KEY_NAMES = (*_KEY_NAMES, "铁")
_DOORS = {key.removesuffix("Key") + "Door": key for key in _KEYS}
_STATS = {"atk": 2, "def": 3, "mdef": 5}
_GEMS = {
    "redGem": "atk", "blueGem": "def", "greenGem": "mdef",
    "redJewel": "atk", "blueJewel": "def", "greenJewel": "mdef",
}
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
    # v2.8.2-release 4-space editor format (verified identical v2.8 combat/specials with zoneSquare snipe).
    "633d08ea7748d878d3ad8bd8aee195dbe6efecaf38f76ec3c6bce61c2f770f7a",
    # v2.9-release (verified identical combat/event semantics).
    "7ea52bf6b0c8eb5735e72b31ca23d2adec6b8d65db3ed921ab58b9d3be338c3a",
    # v2.10-release with deterministic combat option (verified identical static rules).
    "20c6edbf18fdd6a80b67399d83c1d80adb7eba6b21b1a3ebcbb6597aa459c1c5",
    # v2.10.3-release reformatted with 4-space indent (0 non-comment/ws diff vs 88121031).
    "b71b87e404e5c975595576fc109867b52c449dfbb6ac5b2bb1c7719188fef1a3",
    # v2.10.3-release with only UI drawAbout title/author text updated.
    "5dc4faf6cb4922c7cde5be17fbe88be7cc425c97c78b463a9399f54c986221ab",
    # v2.7.2-release (verified identical combat/event semantics to v2.8).
    "0b25189b1ac8893b0a857a10e69a7a5025bb93cada5990790f8266b99c3f262e",
    # v2.6.6-release (verified identical specials 1-11 & 20 combat/event semantics).
    "a40fa2678d7f4799a722a797b12f3fc3c666cea49aef118b6929dee89bcfed2c",
    # h5mota 51F classic (verified identical combat/event semantics; UI/sound/flyTo wrappers).
    "1b50f43b86b19d8ea0a94faf9093d1e32a44d774091342d9ae865f8c3e0f0519",
})
_V28_FUNCTIONS_SHA256 = frozenset({
    "39db1e691274723cfbb76cb5af313451b5a93ca613be96395e57fa8ffdde3c75",
    "925eea30a4a0dd0807a90745e9a2deb3d1378170f79d16b2b43094882235eead",
    "633d08ea7748d878d3ad8bd8aee195dbe6efecaf38f76ec3c6bce61c2f770f7a",
    "0b25189b1ac8893b0a857a10e69a7a5025bb93cada5990790f8266b99c3f262e",
    "1b50f43b86b19d8ea0a94faf9093d1e32a44d774091342d9ae865f8c3e0f0519",
})
_V28_SNIPE_SQUARE_SHA256 = frozenset({
    "633d08ea7748d878d3ad8bd8aee195dbe6efecaf38f76ec3c6bce61c2f770f7a",
    "1b50f43b86b19d8ea0a94faf9093d1e32a44d774091342d9ae865f8c3e0f0519",
})
_V26_FUNCTIONS_SHA256 = frozenset({
    "a40fa2678d7f4799a722a797b12f3fc3c666cea49aef118b6929dee89bcfed2c",
})
# Function spans (character count, LF-normalized SHA-256) from mota-js.
# Fixed spans let us skip approved code without lexing arbitrary JavaScript bodies.
# Existing v2.10.3-release spans come first where a v2.8/v2.9-release span was added.
_STANDARD_PLUGIN_BODIES: dict[str, tuple[tuple[int, str], ...]] = {
    "init": (
        (93, "99a6b795aaf952beb05ace927828ec014a4bc37cee7a537bb5f8bcbf3b666226"),
        (117, "c663790f1fbdc609f4efddd000cead3f5d09d8db4e265132a1fba5bff08f4306"),
        (567, "6053bf77b94c124ffa217748ed7eb859834db7032884cb64a1ff7517c9b853b1"),
        (412, "81feb56e044a8d759b8ab82fd3c7c58c3c7b708eecd8f77425340136755ab4d5"),
        (400, "65ef5a7dfb1b2fab8a76309de128d23f4531e649e8e4b0cdd25935501d27f43a"),
    ),
    "drawLight": (
        (2346, "d2778d0d64309e914efff7f19ca213ff64a81950a85bb497f2ad0c9498825920"),
        (2838, "ef44b6158b2d046033e4a963cffdb08df5d8813721f3e8a95b1d930855a62b3a"),
        (2267, "e3076ef3d9685e5e97b9ec244e1dd5d5d2b7574d4c73f57db659cee0c94323a1"),
        (2266, "b4133250478f8987477dad2b4ff00462148439ef4927e3cfda4e14c2475f56b5"),
        (2320, "2f21fc0528b0b7487e5ea33537075791b4e8664ca2ec1ab4d3083415b29dad67"),
    ),
    "shop": (
        (6304, "eab62c1ff27acd16b2c8c466364290d7a1b80be52baea0a874f3fa422d576011"),
        (8389, "238a1e1655966a85ad0f3b411264c7f6cf07dee75963482938b84c8f476d7049"),
        (4456, "4a6291c1809cc393f81cfe1b9aea280d7c7f9a8eaceafe5e59a7fd68df1842e2"),
        (6267, "2ec36f1e0a9f3d1d023bff934a9eea9faefc57a6b0904c0de66d441e5c89373e"),
        (6053, "336bf86f35b6b32afd19c94371e6fb7e11fdf4ae9a90afd6c69065588965c234"),
    ),
    "removeMap": (
        (3248, "c60c9e446cbc32b1623a0274d7b3792c60aca472eb707f1dbba8f0a9e950d73f"),
        (4058, "7a6f0c99ba5b80071ca2e60246447c7635e9370bfd9081f9eb6c8ebd246edb13"),
        (3167, "bf7858dc241b6936334e292602f776a45820906a0338e5b816f2592bbd1ac11f"),
        (2796, "923b7eea60e3f12ed6a40d77338824284dfd452f477cd7156e6d0fe09962a9b2"),
    ),
    "fiveLayers": (
        (5466, "21a69929bc7e5f7b6ca808038c92570b55e6e544e09be5c0c312a05d4ef5d2a0"),
        (6885, "d1402ed64de6e0199d08470b37b3a7182b1ba2d2d8c2c15a607aa24655df7f36"),
        (5370, "073904f2a7e64d925b762550e65da0b0fb8a18740cd8c1d9fda0970c2db9ccf4"),
        (5426, "603529e7fae97405cbe7081ab67a7d054dba2f65ac3d5f64fbea77590256845a"),
        (5215, "258a0019212f1fc6fe930f79ab9923c5a9d5b47411eaee6a3039bf9eec873cd8"),
        (5278, "57a232c7da959ae48f4bfafaed31598388e668416efc36bd5daacc19d144d273"),
    ),
    "itemShop": (
        (9948, "9e439d6eccceb88bb99b57a1d37c2ffa7912e71a79b88fec7cea7b30076a2ef5"),
        (13275, "1081b88261ee67d64f088eb3729b4321f1f35aa37026aa7ea6d82f66683e2dc2"),
        (9554, "37dcc5a33022fcc932bbcfa26107ec5c5dd5aa2f2eb4eb64d76bf74c528c60d0"),
        (10578, "498aa019bdb7bbcb4d28a2f57f807b85df2e3e8e2500d5439127b8956f039b09"),
        (9625, "116a91337cd9e464c261aa9b1eba7b25acdd9de32de0603e9c99573777e8bd05"),
    ),
    "enemyLevel": (
        (3445, "d889fdb1ce1c6ab5c4eb84bd3220f24ae66b6c1c2b28178401a6fd42f60e5dd1"),
        (4360, "cc73a06e0848469cb8dd0fbcd6588e140be0efcc9364bb3adbdc405f1f701da2"),
        (3340, "247f8140239da0ef4a32ad3bd40cbcc6f31447201a45736ff448f0e5b10b9f89"),
        (3447, "5360759712dd615ae6c565828299d6b142570f1e2f5305f34bc1abf54c6c08af"),
    ),
    "dynamicHp": (
        (710, "3ca4b8602e53215ebb9f12c5aea2e3119948cc868a602611dfa5f663c323bb01"),
        (737, "e3e4afca6f4c577c97f5c52d78426c3feb23d543130cbce996b521902f303ba3"),
    ),
    "multiHeros": (
        (4543, "add13f9494585e0d28b38c728acdecf1a554334d415dc50ad75a0ebe3ecc61e5"),
        (5809, "68954be395a0069d1b8c429674a74b4344a5c4d5ad71406093357e61efcfb3f4"),
        (4377, "aa0fa97c3d363bb1a4d19ebde55cca394d963cfbe1e09abcb8abccdc5df16aa3"),
        (4410, "a3d1f9b4e34d5cece4b5709850977a96f55dfee6e5f4074d64a7b7ba857e53ac"),
    ),
    "flyHideFloors": (
        (2699, "30695cdf1bc93a837a4abd4b94302c698fd26c45bdf375d629e56ca26317ee7a"),
    ),
    "itemCategory": (
        (3883, "84a7abbb0df16fc27c9dfd1fe497284d1904a036f8b0c89433ab1fdf29e92612"),
        (3963, "6da81b8a9ba9f9c11890702281efeab8fca6c140e32ecfd100416b906a01b9df"),
        (3839, "60286e2e7de915c4ce70856b256af890a92f6f2b0d05ace05c37d122aff0ab73"),
    ),
    "heroFourFrames": (
        (2019, "c9fbd1f677cc9a6393534423d194bd545491ec47064aa35de224acade738eeb7"),
        (2448, "60c92a7ece4726a95bea7215e5aae623431d19ab35f27e02d08b3758e6a8714d"),
        (1701, "515d4272cdb2f829ea98b0155688ed468cc192ce4899fead183eb18f81b7c1c9"),
        (2020, "d59a4fa74cf8c30ab15c98ec9629e366a325740a4c53cc4b7f692a548cf3b61b"),
        (1972, "bd9fc8257ebe892ddc3cbdcb0fad7f419192e2e7a487e1a23dbbab69dee02b7b"),
    ),
    "startCanvas": (
        (2985, "4fa70441a782d4279a1bc92156435ddec1cd54318f42f76906e8bf4afd4a84aa"),
        (2904, "3a90de02b84b0b1729b1a5fe37ad4b09ef4f7755c411d7b250bd7d34ffc50624"),
    ),
    "routeFixing": (
        (3768, "5a1e0d64340b426430b646bf97e7dad70a888cb0e16e7879f626024bf67224e5"),
        (4761, "37a2d7900e7c657d772aba16e9c5c85239601e5401c2f608c4ced5330d1a6720"),
    ),
    "numpad": (
        (6463, "d764925df930db71beb1c06b888e413d8258340b8a4e307fafbd0555c006e684"),
        (10585, "dafe0af8ea3015cdb775754367193d00a16bcd9b2aa09b9c171b3489b26dd94d"),
    ),
    "sprites": (
        (5751, "93cc3360015144b63da9dca78e5cfc68c2541acc24f4de8fc65fb04823c6cc59"),
        (7650, "2f6aaa323b7e54c5faab8a656545066eed6b613600ff67ac472f8a9a8f316979"),
    ),
    "hotReload": (
        (7533, "7bbf4a3e034d8708bca768a991dec76fd206c6b7aae3c6b9e617b947566f5884"),
        (2337, "b2b160d3589161ff3b58564cada7828b9841bcc5a9d37b0a6ac595e0c729d69b"),
        (1776, "bd375df98bf4e727c35e4a6a3d967d3de395c3fdd3f45bfef1ef42936aba2c78"),
    ),
    "smoothCamera": (
        (4387, "47c8097804d657b284ab58935a95d0f4a157ebe0c12a9a78bb4e517a240a70e2"),
        (4383, "a97d9ae8c36ee2d81e30aa7d8611fbb8c9fa70a784e6ad6922f5df6291a38f54"),
    ),
    "drawHero": ((1516, "f75642fd70fe5c2009bd504e713207eea95c10940adeef93a3e98c2b256ad7fd"),),
    # h5mota.com/games/51/project/plugins.js: audited UI/FX/statusBar & 11x11 viewport entries.
    "resizeTo11": ((691, "162f7be7fcbcc51d3e552d9b5357b175e479696e117e40fb9b5595ba93b038f2"),),
    "statusBar": ((204052, "68e9c207382b94ebeb021bf0fc3bf9a31b42a99ecbf8a49c9eff25297784e5e8"),),
    # Audited pure UI/FX/UX convenience plugins (non-combat, deterministic).
    "函数覆写": ((37036, "32cf0ccf938fbb7263d323568463081e5ce4663ade7c514026e0a463317f79e2"),),
    "animate": ((23513, "5414e151625663cd39bdd16797aa29e0f8a6d4c9a544fbc8e3c8513bdb641730"),),
    "自动操作": ((14276, "6c8dc35c5aa3202894e1c0072003b0c7a40ae6784442bf4415f1e6f6c7586ea2"),),
    "额外功能": ((20435, "f8e4295a93217924a5e0c92f28233a4bc72fc1f75b7b51935634a506c984a7f9"),),
    "战斗动画": ((18287, "f3545321c87eed43c6b61c8344acb009f0c591cabef1bcf5c28dbb21a7c07670"),),
    "额外楼传": ((11705, "b1c63599b09c6a7f12b8bfcad336dc0e2aaef738ff14ea3714bda3ae0750a3f4"),),
    "物品显示信息": ((8154, "d5d4705cc3afb9b17a9cb7903443cfcded0581cbe91c50ae12fde97aeec881a5"),),
}
_PLUGIN_COMBAT_KEYS = {"override", "checkBlock", "getDamageInfo", "getDamage", "getEnemyInfo", "battle"}
_PURE_UI_INIT_METHODS = frozenset({"init", "resize", "clearUI", "drawStatusBar", "updateStatusBar"})
_PURE_VIEWPORT_PROPS = frozenset({
    ("core", "__SIZE__"),
    ("core", "__PIXELS__"),
    ("core", "__HALF_SIZE__"),
    ("core", "actions", "SIZE"),
    ("core", "actions", "HSIZE"),
    ("core", "actions", "LAST"),
    ("core", "actions", "CHOICES_LEFT"),
    ("core", "actions", "CHOICES_RIGHT"),
    ("core", "ui", "SIZE"),
    ("core", "ui", "HSIZE"),
    ("core", "ui", "LAST"),
    ("core", "ui", "PIXEL"),
    ("core", "ui", "HPIXEL"),
})
_FORBIDDEN_UI_PLUGIN_IDENTS = frozenset({
    "eval", "Function", "window", "globalThis", "document", "fetch", "XMLHttpRequest",
    "Proxy", "Reflect", "constructor", "__proto__", "prototype", "setTimeout", "setInterval",
    "hero", "flags", "setFlag", "addFlag", "removeFlag", "setStatus", "addStatus",
    "setItem", "addItem", "removeItem", "useItem", "openShop",
    "battle", "afterBattle", "beforeBattle", "getDamage", "getDamageInfo", "getRealDamage",
    "getEnemyInfo", "checkBlock", "changeFloor", "moveHero", "insertAction",
    "events", "maps", "blocks", "items", "lose", "win", "gameOver", "plugin",
    "random", "rand", "rand2", "main",
    "status", "material", "openDoor", "removeBlock", "setBlock", "control",
    "showBlock", "hideBlock",
})
_MUTATING_UI_HOOK_IDENTS = frozenset({
    "delete", "assign", "defineProperty", "defineProperties", "setPrototypeOf",
    "__defineGetter__", "__defineSetter__",
    "push", "pop", "shift", "unshift", "splice", "reverse", "fill", "copyWithin",
    "set", "clear", "add",
})
_REGEX_PREFIX_CHARS = frozenset("=([,:;!&|?{+-*~^%")
_REGEX_PREFIX_WORDS = frozenset({"return", "typeof", "void", "in", "of", "case", "throw"})


def _scan_js_block(source, open_brace_idx):
    """Scan a balanced JS { ... } block, returning (end_idx, stripped_code) or (None, None)."""
    n = len(source)
    if open_brace_idx >= n or source[open_brace_idx] != "{":
        return None, None
    i = open_brace_idx
    depth = 0
    out = []
    prev_sig = "{"
    prev_word = ""
    while i < n:
        ch = source[i]
        if ch == "`":
            return None, None
        if ch in ("'", '"'):
            quote = ch
            i += 1
            while i < n:
                c = source[i]
                if c == "\\":
                    i += 2
                    continue
                if c == quote:
                    i += 1
                    break
                if c in ("\r", "\n"):
                    return None, None
                i += 1
            else:
                return None, None
            out.append(" ")
            prev_sig = "str"
            prev_word = ""
            continue
        if ch == "/" and i + 1 < n and source[i + 1] == "/":
            i += 2
            while i < n and source[i] not in ("\r", "\n", "\u2028", "\u2029"):
                i += 1
            out.append(" ")
            continue
        if ch == "/" and i + 1 < n and source[i + 1] == "*":
            end = source.find("*/", i + 2)
            if end == -1:
                return None, None
            i = end + 2
            out.append(" ")
            continue
        if ch == "/" and (prev_sig in _REGEX_PREFIX_CHARS or prev_word in _REGEX_PREFIX_WORDS):
            i += 1
            in_class = False
            while i < n:
                c = source[i]
                if c == "\\":
                    i += 2
                    continue
                if c == "[":
                    in_class = True
                elif c == "]":
                    in_class = False
                elif c == "/" and not in_class:
                    i += 1
                    while i < n and source[i].isalpha():
                        i += 1
                    break
                elif c in ("\r", "\n"):
                    return None, None
                i += 1
            else:
                return None, None
            out.append(" ")
            prev_sig = "re"
            prev_word = ""
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                out.append("}")
                return i + 1, "".join(out)
        out.append(ch)
        if not ch.isspace():
            if ch.isalnum() or ch in ("_", "$"):
                prev_word = prev_word + ch if prev_sig == "word" else ch
                prev_sig = "word"
            else:
                prev_sig = ch
                prev_word = ""
        i += 1
    return None, None


def _is_pure_ui_hook_body(stripped_code, allowed_core_props, *, allow_mutation=True):
    """Verify a stripped JS callback body touches only allowed pure-UI core properties."""
    if not stripped_code:
        return False
    if re.search(r"\b(?:core|this)\s*\[", stripped_code):
        return False
    # Reject bare `core` references (e.g. `var c = core;`) not immediately followed by property access.
    if re.search(r"\bcore\b(?!\s*\.)", stripped_code):
        return False
    if not allow_mutation and re.search(
        r"(?<![=!<>])=(?!=)|\+\+|--|\]\s*\)*\s*\(|\b(?:Object|Array|Map|Set|WeakMap|WeakSet)\s*\[",
        stripped_code,
    ):
        return False
    for ident in re.findall(r"[A-Za-z_$][\w$]*", stripped_code):
        if ident in _FORBIDDEN_UI_PLUGIN_IDENTS:
            return False
        if not allow_mutation and ident in _MUTATING_UI_HOOK_IDENTS:
            return False
    for match in re.finditer(r"\bcore\s*\.\s*([A-Za-z_$][\w$]*)", stripped_code):
        if match.group(1) not in allowed_core_props:
            return False
    return True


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

    def _take_dotted_ident(self):
        parts = [self.take().group(0)]
        while self.accept("."):
            tok = self.take()
            if tok.lastgroup != "ident":
                return None
            parts.append(tok[0])
        return tuple(parts)

    def _consume_literal_args(self):
        if not self.accept("("):
            return False
        if self.accept(")"):
            return True
        while True:
            tok = self.current
            if tok is None or not (
                tok.lastgroup in ("string", "number") or tok[0] in ("true", "false", "null")
            ):
                return False
            self.take()
            if self.accept(")"):
                return True
            if not self.accept(","):
                return False

    def _consume_ident_params(self):
        if not self.accept("("):
            return None
        params = []
        if self.accept(")"):
            return params
        while True:
            tok = self.current
            if tok is None or tok.lastgroup != "ident":
                return None
            params.append(self.take()[0])
            if self.accept(")"):
                return params
            if not self.accept(","):
                return None

    def _try_parse_pure_ui_init(self, start):
        self.seek(start)
        for token in ("function", "(", ")", "{"):
            if not self.accept(token):
                return False
        while not self.accept("}"):
            if self.accept(";"):
                continue
            if self.current is None or self.current.lastgroup != "ident":
                return False
            lhs = self._take_dotted_ident()
            if lhs is None:
                return False
            if lhs == ("console", "log"):
                if not self._consume_literal_args():
                    return False
                self.accept(";")
                continue
            if lhs == ("this", "_afterLoadResources"):
                if not (self.accept("=") and self.accept("function") and self.accept("(") and self.accept(")") and self.accept("{")):
                    return False
                while not self.accept("}"):
                    if self.accept(";"):
                        continue
                    if self.current is None or self.current.lastgroup != "ident":
                        return False
                    sub = self._take_dotted_ident()
                    if sub is None:
                        return False
                    if sub == ("console", "log"):
                        if not self._consume_literal_args():
                            return False
                    elif len(sub) == 4 and sub[:2] == ("core", "ui") and sub[3] in _PURE_UI_INIT_METHODS:
                        if not self._consume_literal_args():
                            return False
                    elif len(sub) == 3 and sub[:2] == ("core", "domStyle"):
                        if not self.accept("="):
                            return False
                        tok = self.current
                        if tok is None or not (
                            tok.lastgroup in ("string", "number") or tok[0] in ("true", "false", "null")
                        ):
                            return False
                        self.take()
                    else:
                        return False
                    self.accept(";")
                self.accept(";")
                continue
            if lhs in (
                ("core", "utils", "setStatusBarInnerHTML"),
                ("core", "enemys", "_getCurrentEnemys_sort"),
            ):
                if not (self.accept("=") and self.accept("function")):
                    return False
                if self._consume_ident_params() is None:
                    return False
                if self.current is None or self.current[0] != "{":
                    return False
                end_idx, stripped = _scan_js_block(self.source, self.current.start())
                if end_idx is None:
                    return False
                is_status_hook = lhs == ("core", "utils", "setStatusBarInnerHTML")
                allowed_core = (
                    frozenset({"statusBar", "formatBigNumber", "strlen", "utils"})
                    if is_status_hook
                    else frozenset()
                )
                if not _is_pure_ui_hook_body(stripped, allowed_core, allow_mutation=is_status_hook):
                    return False
                self.seek(end_idx)
                self.accept(";")
                continue
            return False
        return True

    def _try_parse_pure_ui_viewport_plugin(self, start):
        self.seek(start)
        for token in ("function", "(", ")", "{"):
            if not self.accept(token):
                return False
        saw_assign = False
        while not self.accept("}"):
            if self.accept(";"):
                continue
            if self.accept("if"):
                if not self.accept("("):
                    return False
                cond_lhs = self._take_dotted_ident()
                if cond_lhs != ("main", "mode"):
                    return False
                if not (self.accept("=") and self.accept("=")):
                    return False
                self.accept("=")
                tok = self.current
                if tok is None or tok.lastgroup != "string" or _unquote(tok[0]) != "editor":
                    return False
                self.take()
                if not self.accept(")"):
                    return False
                if self.accept("{"):
                    if not self.accept("return"):
                        return False
                    self.accept(";")
                    if not self.accept("}"):
                        return False
                else:
                    if not self.accept("return"):
                        return False
                    self.accept(";")
                continue
            if self.current is None or self.current.lastgroup != "ident":
                return False
            lhs = self._take_dotted_ident()
            if lhs not in _PURE_VIEWPORT_PROPS or not self.accept("="):
                return False
            saw_assign = True
            # Pure arithmetic over numbers and whitelisted viewport constants.
            expect_operand = True
            paren_depth = 0
            while self.current is not None:
                tok = self.current
                if not expect_operand and tok[0] in (";", "}"):
                    break
                if expect_operand:
                    if tok[0] == "(":
                        self.take()
                        paren_depth += 1
                    elif tok.lastgroup == "number":
                        self.take()
                        expect_operand = False
                    elif tok.lastgroup == "ident":
                        rhs = self._take_dotted_ident()
                        if rhs not in _PURE_VIEWPORT_PROPS:
                            return False
                        expect_operand = False
                    else:
                        return False
                else:
                    if tok[0] == ")" and paren_depth > 0:
                        self.take()
                        paren_depth -= 1
                    elif tok[0] in ("+", "-", "*", "/"):
                        self.take()
                        expect_operand = True
                    else:
                        return False
            if expect_operand or paren_depth != 0:
                return False
            self.accept(";")
        return saw_assign

    def plugin_function(self, name):
        if self.current is None or self.current[0] != "function":
            self.fail("expected a plugin function or null")
        start = self.current.start()
        for length, digest in _STANDARD_PLUGIN_BODIES.get(name, ()):
            if sha256(self.source[start:start + length].encode("utf-8")).hexdigest() == digest:
                self.seek(start + length)
                return True
        if name == "init":
            if self._try_parse_pure_ui_init(start):
                return True
            brace_idx = self.source.find("{", start)
            if brace_idx != -1:
                _, stripped = _scan_js_block(self.source, brace_idx)
                hook = _COMBAT_HOOK.search(stripped or "")
                if hook:
                    _reject("custom_combat_formula", self.where, f"plugin 'init' overrides combat/damage hook {hook[0]!r}")
        elif re.fullmatch(r"resizeTo\d+", name) or name == "resizeViewport":
            if self._try_parse_pure_ui_viewport_plugin(start):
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


_DEBUFF_WINE_ITEMS = frozenset({"poisonWine", "weakWine", "curseWine", "superWine"})


def _hero_inventory(hero, *, allow_unknown=False):
    inventory = Counter()
    for name, entry in _object(hero.get("items", {}), "data.js hero.items").items():
        where = f"hero.items.{name}"
        if name in ("keys", "tools", "constants", "equips"):
            inventory.update({key: _number(count, f"{where}.{key}")
                              for key, count in _object(entry, where).items()})
        else:
            inventory[name] += _number(entry, where)
    if not allow_unknown:
        for name, count in inventory.items():
            if count and name not in (*_ALL_KEYS, "book", "fly", "cross", "bomb", "amulet", "shoes", "lifeWand"):
                _reject("unsupported_item", "data.js hero.items", name)
    return inventory


_DIR_DELTA = {"up": (0, -1), "right": (1, 0), "down": (0, 1), "left": (-1, 0)}
_DIR_BACK = {"up": "down", "down": "up", "left": "right", "right": "left"}


def _parse_dir_list(raw, where):
    vals = _array(raw, where)
    out = []
    for d in vals:
        if d not in _DIR_DELTA:
            _reject("parse_error", where, f"invalid direction {d!r}")
        out.append(d)
    return tuple(out)


def _is_noop_lavanet_script(script):
    if script is None:
        return True
    if not isinstance(script, str):
        return False
    stripped = _code(script).strip()
    return bool(
        not stripped
        or re.fullmatch(r"\(\s*function\s*\(\s*\)\s*\{\s*\}\s*\)\s*\(\s*\)\s*;?", stripped)
    )


_FG_REPULSE_SCRIPT_RE = re.compile(
    r"function isValidPosition\(x, y\) \{ return x >= \d+ && x <= \d+ && y >= \d+ && y <= \d+; \} "
    r"for \(var direction in core\.utils\.scan\) \{ "
    r"var delta = core\.utils\.scan\[direction\]; "
    r"var nx = x \+ delta\.x, ny = y \+ delta\.y; "
    r"if \(!isValidPosition\(nx, ny\)\) continue; "
    r"var nnx = x \+ 2 \* delta\.x, nny = y \+ 2 \* delta\.y; "
    r"if \(core\.getBlockId\(nx, ny\) === (['\"])([A-Za-z_]\w*)\1\) \{ "
    r"core\.removeBlock\(x, y\); "
    r"let id = core\.getBlockId\(nnx, nny, null, true\); "
    r"if \(!isValidPosition\(nnx, nny\)\) continue; "
    r"if \(id === (['\"])([A-Za-z_]\w*)\3 \|\| id === null\) \{ "
    r"core\.removeBlock\(nx, ny\); "
    r"core\.setBlock\((['\"])([A-Za-z_]\w*)\5, nnx, nny\); "
    r"if \(id === (['\"])([A-Za-z_]\w*)\7\) \{ "
    r"if \(isValidPosition\(nnx \+ delta\.x, nny \+ delta\.y\) && "
    r"core\.getBlock\(nnx \+ delta\.x, nny \+ delta\.y, null, true\) === null\) "
    r"core\.setBlock\((['\"])([A-Za-z_]\w*)\9, nnx \+ delta\.x, nny \+ delta\.y\); "
    r"core\.setBlock\((['\"])([A-Za-z_]\w*)\11, nx, ny\); "
    r"\} \} \} \}"
)


def _parse_fg_repulse_script(script, tile_id):
    if not isinstance(script, str) or not tile_id:
        return None
    norm = re.sub(r"\s+", " ", _code(script)).strip()
    m = _FG_REPULSE_SCRIPT_RE.fullmatch(norm)
    if not m:
        return None
    eid1, mid1, eid2, mid2, mid3, mid4 = (
        m.group(2), m.group(4), m.group(6), m.group(8), m.group(10), m.group(12)
    )
    if eid1 != eid2 or any(mid != tile_id for mid in (mid1, mid2, mid3, mid4)):
        return None
    return eid1


def _normalize_items_catalog(raw_items, where):
    items_obj = _object(raw_items, where)
    sub_items = items_obj.get("items")
    legacy_top_keys = {
        "items", "itemEffect", "itemEffectTip",
        "useItemEffect", "useItemEvent", "canUseItemEffect", "equipCondition",
    }
    if (
        isinstance(sub_items, dict)
        and "cls" not in sub_items
        and set(items_obj) <= legacy_top_keys
    ):
        eff_map = _object(items_obj.get("itemEffect", {}), f"{where} itemEffect")
        tip_map = _object(items_obj.get("itemEffectTip", {}), f"{where} itemEffectTip")
        use_eff_map = _object(items_obj.get("useItemEffect", {}), f"{where} useItemEffect")
        use_ev_map = _object(items_obj.get("useItemEvent", {}), f"{where} useItemEvent")
        can_use_map = _object(items_obj.get("canUseItemEffect", {}), f"{where} canUseItemEffect")
        flat = {}
        for iid, entry in sub_items.items():
            d = dict(_object(entry, f"{where} item {iid}"))
            if d.get("cls") == "keys":
                d["cls"] = "tools"
            for k, table in (
                ("itemEffect", eff_map),
                ("itemEffectTip", tip_map),
                ("useItemEffect", use_eff_map),
                ("useItemEvent", use_ev_map),
                ("canUseItemEffect", can_use_map),
            ):
                if k not in d and iid in table and table[iid] is not None:
                    d[k] = table[iid]
            flat[iid] = d
        return flat
    return items_obj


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
        if kind == "changePos" and "loc" not in action:
            continue
        if kind == "insert":
            name = action.get("name")
            if not isinstance(name, str) or name not in common or name in stack or action.get("args"):
                _reject("dynamic_event", where, f"unsupported common event insertion {name!r}")
            result.extend(_actions(common[name], where, common, (*stack, name)))
        else:
            result.append(action)
    return result


def _strip_parens(text):
    cond = str(text or "").strip()
    while len(cond) >= 2 and cond[0] == "(" and cond[-1] == ")":
        depth = 0
        matched = True
        for i, ch in enumerate(cond):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and i != len(cond) - 1:
                    matched = False
                    break
        if not matched or depth != 0:
            break
        cond = cond[1:-1].strip()
    return cond


def _parse_js_func_stmts(src):
    """Parse strictly declarative core.addItem / core.setEnemy inline JS function bodies."""
    if not isinstance(src, str):
        return None
    m = re.fullmatch(r"\s*function\s*\(\s*\)\s*\{([\s\S]*)\}\s*", src)
    if not m:
        return None
    body = _code(m.group(1)).strip()
    if not body:
        return []
    stmts = []
    for raw in re.split(r"[;\n]+", body):
        s = raw.strip()
        if not s:
            continue
        m_add = re.fullmatch(r"core\s*\.\s*addItem\s*\(\s*(['\"])([\w$]+)\1(?:\s*,\s*(\d+))?\s*\)", s)
        if m_add:
            stmts.append(("addItem", m_add.group(2), int(m_add.group(3)) if m_add.group(3) else 1))
            continue
        m_set = re.fullmatch(
            r"core\s*\.\s*setEnemy\s*\(\s*(['\"])([\w$]+)\1\s*,\s*(['\"])([\w$]+)\3\s*,\s*([^)]+)\)",
            s,
        )
        if m_set:
            val_raw = m_set.group(5).strip()
            if re.fullmatch(r"-?\d+(?:\.\d+)?", val_raw):
                val = float(val_raw) if "." in val_raw else int(val_raw)
                stmts.append(("setEnemy", m_set.group(2), m_set.group(4), val))
                continue
        return None
    return stmts


def _normalize_floor_target(target_floor, floor_num, floor_id_by_num):
    """Resolve ':now', ':before', ':next', or explicit floorId relative to floor_num."""
    if target_floor is None or target_floor == ":now":
        return floor_id_by_num.get(floor_num)
    if target_floor == ":before":
        return floor_id_by_num.get(floor_num - 1)
    if target_floor == ":next":
        return floor_id_by_num.get(floor_num + 1)
    if isinstance(target_floor, str):
        return target_floor
    return None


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


def _try_key_sell_choice(choice, actions, where, common):
    """Parse guarded key-sell choices: need='true' with single `if (item:key >= Q)`."""
    need_str = re.sub(r"\s+", "", str(choice.get("need", "")))
    if need_str not in ("true", "") or len(actions) != 1 or actions[0].get("type") != "if":
        return None
    branch = actions[0]
    if _actions(branch.get("false"), where, common):
        return None
    cond = _strip_parens(re.sub(r"\s+", "", str(branch.get("condition", ""))))
    m_cond = re.fullmatch(r"item:([\w$]+)>=(\d+)", cond)
    if not m_cond or m_cond.group(1) not in _ALL_KEYS:
        return None
    req_key = m_cond.group(1)
    req_qty = int(m_cond.group(2))
    if req_qty < 1:
        return None
    spent = 0
    currency = None
    gain = 0
    telemetry_flags = []
    true_actions = _actions(branch.get("true"), where, common)
    for act in true_actions:
        if not isinstance(act, dict):
            return None
        kind = act.get("type")
        if kind == "break" and act is true_actions[-1]:
            continue
        name = act.get("name")
        op = "+=" if kind == "addValue" else act.get("operator")
        if kind not in ("setValue", "addValue") or not isinstance(name, str):
            return None
        if name == f"item:{req_key}" and op == "-=":
            spent += _number(act.get("value"), where, 1)
        elif name in ("status:money", "status:exp") and op == "+=":
            if currency is not None and currency != name:
                return None
            currency = name
            gain += _number(act.get("value"), where, 1)
        elif name.startswith("flag:") and op == "+=" and str(act.get("value")) == "1":
            if telemetry_flags:
                return None
            telemetry_flags.append(name[5:])
        else:
            return None
    if spent != req_qty or currency is None or gain < 1:
        return None
    k_idx = _ALL_KEYS.index(req_key)
    option = ShopOption(str(choice.get("text", "")), -gain, 0, 0, 0, 0, ((k_idx, -req_qty),))
    return currency, None, (-gain, 0), option


def _shop_choice(choice, where, common, *, declared=False, enable_level_up=False, price_flags=frozenset()):
    choice = _object(choice, where)
    if choice.get("condition") not in (None, "", "true", True) or choice.get("_disabled"):
        _reject("unsupported_shop", where, "conditional choice")
    gains = Counter()
    price = currency = counter = None
    telemetry_flags = []
    actions = _actions(choice.get("action"), where, common)
    if "need" not in choice and actions in ([], [{"type": "break"}]):
        return None
    if sell := _try_key_sell_choice(choice, actions, where, common):
        return sell
    saw_lv = False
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
            if counter is not None or telemetry_flags:
                _reject("unsupported_shop", where, "counter advances before payment")
        elif name.startswith("flag:") and operator == "+=" and str(value) == "1":
            fname = name[5:]
            if fname in price_flags or price is None or price[2] == fname:
                if counter is not None or telemetry_flags:
                    prev = counter or telemetry_flags[0]
                    _reject("unsupported_shop", where, f"multiple counters 'flag:{prev}', 'flag:{fname}'")
                counter = fname
            else:
                if telemetry_flags or counter is not None:
                    prev = counter or telemetry_flags[0]
                    _reject("unsupported_shop", where, f"multiple counters 'flag:{prev}', 'flag:{fname}'")
                telemetry_flags.append(fname)
        elif name == "status:lv" and operator == "+=" and not enable_level_up:
            _number(value, where, 1)
            saw_lv = True
        elif operator == "+=" and (name in {"status:hp", "status:atk", "status:def", "status:mdef"}
                                   or name in {f"item:{key}" for key in _ALL_KEYS}):
            gains[name] += _number(value, where)
        else:
            _reject("unsupported_shop", where, f"unsupported purchase effect {name!r}")
    if saw_lv and not gains:
        _reject("unsupported_shop", where, "unsupported purchase effect 'status:lv'")
    need = re.sub(r"\s+", "", str(choice.get("need", "")))
    if currency is None or not need.startswith(currency + ">=") or not gains:
        _reject("unsupported_shop", where, "expected a guarded currency payment and fixed rewards")
    if _price(need.split(">=", 1)[1], where) != price or (price[2] and price[2] != counter):
        _reject("unsupported_shop", where, "purchase guard, payment, or price counter disagree")
    if len(telemetry_flags) > 1 or (counter is not None and telemetry_flags) or (not price[2] and counter is not None):
        _reject("unsupported_shop", where, "unsupported or extra shop counter update")
    base, step, _ = price
    if base <= 0:
        _reject("unsupported_shop", where, "base price must be positive")
    _ = saw_lv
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


_LEVEL_CHOOSE_ENEMY_NUM_FIELDS = frozenset({
    "hp", "atk", "def", "money", "exp", "n", "damage", "fixedDamage", "zone", "range", "value",
})
_LEVEL_CHOOSE_ENEMY_RATIO_FIELDS = frozenset({"defValue", "atkValue", "breakArmor", "counterAttack", "purify", "vampire"})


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


def _enemy(
    enemy, where, flags, values=None, *,
    legacy_v28=False, legacy_v26=False, allow_add_point=False,
    special22_field="damage",
):
    special = enemy.get("special", 0)
    special = special if isinstance(special, list) else [special]
    if any(
        type(entry) is not int or (entry not in range(10) and entry not in (11, 15, 16, 17, 18, 19, 20, 22))
        for entry in special
    ):
        _reject("unsupported_enemy", where, f"special {special!r} cannot be modeled by IR")
    if legacy_v26 and 22 in special:
        _reject("unsupported_enemy", where, "special 22 is not implemented in v2.6 functions.js")
    if flags.get("enableAddPoint") and enemy.get("point", 0) and not allow_add_point:
        _reject("unsupported_enemy", where, "battle triggers an attribute point event")
    hits = (2 if 4 in special else 1) * (3 if 5 in special else 1)
    if 6 in special:
        hits *= _number(enemy.get("n") or 4, where, 1)
    vals = values or {}
    break_armor = (
        _ratio(
            vals.get("breakArmor")
            if legacy_v26
            else ((enemy.get("defValue") if legacy_v28 else enemy.get("breakArmor")) or vals.get("breakArmor")),
            f"{where} breakArmor",
        )
        if 7 in special else 0.0
    )
    counter_ratio = (
        _ratio(
            vals.get("counterAttack")
            if legacy_v26
            else ((enemy.get("atkValue") if legacy_v28 else enemy.get("counterAttack")) or vals.get("counterAttack")),
            f"{where} counterAttack",
        )
        if 8 in special else 0.0
    )
    purge_ratio = (
        _ratio(
            vals.get("purify")
            if legacy_v26
            else ((enemy.get("n") if legacy_v28 else enemy.get("purify")) or vals.get("purify")),
            f"{where} purify",
        )
        if 9 in special else 0.0
    )
    fixed_raw = enemy.get(special22_field)
    fixed_raw = 0 if fixed_raw is None else fixed_raw
    fixed_damage = _number(fixed_raw, f"{where} {special22_field}") if 22 in special else 0
    vamp_raw = enemy.get("value") if (legacy_v28 or legacy_v26) else enemy.get("vampire")
    vamp_ratio = _ratio(vamp_raw, f"{where} vampire") if 11 in special else 0.0
    vamp_add = bool(enemy.get("add")) if (11 in special and vamp_ratio) else False
    exp_raw = enemy.get("exp")
    if exp_raw is None:
        exp_raw = enemy.get("experience", 0) if legacy_v26 else 0
    atk_raw = enemy.get("atk")
    def_raw = enemy.get("def")
    money_raw = enemy.get("money")
    base = (
        _number(enemy.get("hp"), where, 1),
        _number(0 if atk_raw is None else atk_raw, where),
        _number(0 if def_raw is None else def_raw, where),
        _number(exp_raw, where),
        int(1 in special), 2 in special, hits, int(3 in special),
        _number(0 if money_raw is None else money_raw, where),
    )
    has_hatred = 17 in special
    self_destruct = 19 in special
    if self_destruct:
        return base + (
            (
                break_armor, counter_ratio, 3 if counter_ratio else 0, purge_ratio,
                fixed_damage, vamp_ratio, int(vamp_add), int(has_hatred), 1,
            ),
        )
    if has_hatred:
        return base + (
            (
                break_armor, counter_ratio, 3 if counter_ratio else 0, purge_ratio,
                fixed_damage, vamp_ratio, int(vamp_add), 1,
            ),
        )
    if vamp_ratio:
        if vamp_add:
            return base + ((break_armor, counter_ratio, 3 if counter_ratio else 0, purge_ratio, fixed_damage, vamp_ratio, 1),)
        return base + ((break_armor, counter_ratio, 3 if counter_ratio else 0, purge_ratio, fixed_damage, vamp_ratio),)
    if fixed_damage:
        return base + ((break_armor, counter_ratio, 3 if counter_ratio else 0, purge_ratio, fixed_damage),)
    if any((break_armor, counter_ratio, purge_ratio)):
        return base + ((break_armor, counter_ratio, 3 if counter_ratio else 0, purge_ratio),)
    return base


def _detect_checkblock_magic_immune_flag(func_src):
    """Detect a single custom !core.hasFlag(F) guard shared by zone(15), snipe-damage(18), and pincer(16) in updateCheckBlock."""
    if not isinstance(func_src, str) or "updateCheckBlock" not in func_src:
        return None
    m_cb = re.search(
        r'["\']?updateCheckBlock["\']?\s*:\s*function\b[\s\S]*?(?=\n\s*["\']?[A-Za-z_]\w*["\']?\s*:\s*function\b|\Z)',
        func_src,
    )
    if not m_cb:
        return None
    cb_src = m_cb.group(0)
    std_flags = {"no_zone", "no_repulse", "no_snipe", "no_betweenAttack", "no_laser", "no_ambush"}

    def _custom_flags(pat):
        m = re.search(pat, cb_src)
        if not m:
            return set()
        return {
            f for f in re.findall(r"!\s*core\.hasFlag\s*\(\s*['\"]([\w$\u4e00-\u9fff]+)['\"]\s*\)", m.group(0))
            if f not in std_flags
        }

    f15 = _custom_flags(r"hasSpecial\s*\([^)]*,\s*15\s*\)[^\n{]*\{")
    f16 = _custom_flags(r"hasSpecial\s*\([^)]*,\s*16\s*\)[^\n{]*\{")
    f18 = _custom_flags(r"hasSpecial\s*\([^)]*,\s*18\s*\)[\s\S]{0,600}?damage\[currloc\]")
    common = f15 & f16 & f18
    if len(common) == 1:
        return next(iter(common))
    return None


def _item_effects(item_id, item, ratio, values, where, *, enable_level_up=False, ui_flags_out=None, set_flags_out=None):
    effect = item.get("itemEffect")
    if effect is None:
        stat = _ITEMS.get(item_id)
        if stat is None:
            _reject("unsupported_item", where, "item has no known static effect")
        return [(stat, _number(values.get(item_id), where) * ratio)]
    if isinstance(effect, str):
        parts = [part.strip() for part in re.split(r"[;\n]+", effect) if part.strip()]
        effects = []
        saw_lv = False
        for part in parts:
            match = re.fullmatch(
                r"core\.status\.hero\.(hp|atk|def|mdef)\s*\+=\s*"
                r"(\d+|core\.values\.[\w$]+)(\s*\*\s*(?:core\.status\.thisMap\.)?ratio)?",
                part,
            )
            if match:
                stat, amount, multiply = match.groups()
                if amount.startswith("core.values."):
                    amount = values.get(amount.removeprefix("core.values."))
                effects.append((stat, _number(amount, where) * (ratio if multiply else 1)))
                continue
            m_gold = re.fullmatch(
                r"core\.status\.hero\.money\s*\+=\s*(\d+)(\s*\*\s*(?:core\.status\.thisMap\.)?ratio)?",
                part,
            )
            if m_gold:
                amt = _number(m_gold.group(1), where) * (ratio if m_gold.group(2) else 1)
                effects.append(("money", amt))
                continue
            m_scale = re.fullmatch(r"core\.status\.hero\.hp\s*\*=\s*(\d+)", part)
            if m_scale:
                mult = int(m_scale.group(1))
                if mult >= 1:
                    effects.append(("hp_scale", mult))
                    continue
            m_add = re.fullmatch(
                r"core\.addItem\s*\(\s*(['\"])([\w$]+)\1(?:\s*,\s*(\d+))?\s*\)",
                part,
            )
            if m_add and m_add.group(2) in _ALL_KEYS:
                qty = int(m_add.group(3)) if m_add.group(3) else 1
                effects.append((f"item:{m_add.group(2)}", qty))
                continue
            m_v26_key = re.fullmatch(
                r"core\.status\.hero\.items\.keys\.(yellowKey|blueKey|redKey|greenKey|steelKey)\s*\+\+",
                part,
            )
            if m_v26_key:
                effects.append((f"item:{m_v26_key.group(1)}", 1))
                continue
            m_lv = re.fullmatch(r"core\.status\.hero\.lv\s*\+=\s*(\d+)", part)
            if m_lv and not enable_level_up:
                saw_lv = True
                continue
            m_flag = re.fullmatch(
                r"core\.setFlag\s*\(\s*(['\"])([\w$\u4e00-\u9fff]+)\1\s*,\s*((['\"]).*?\4|-?\d+|true|false|null)\s*\)",
                part,
            )
            if m_flag:
                fname = m_flag.group(2)
                fval = m_flag.group(3).strip().lower()
                if set_flags_out is not None:
                    set_flags_out[fname] = fval
                if ui_flags_out is not None:
                    ui_flags_out.add(fname)
                continue
            _reject("unsupported_item", where, "custom itemEffect")
        if effects:
            _ = saw_lv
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
        self.deferred_spawn_events = set()
        self.cell_prereqs = {}
        self.disabled_cells = set()
        self.walkable_ground_cells = set()
        self.disabled_uncompiled_events = set()
        self.pending_flag_guarded_noops = {}
        self.pending_orphan_after_battles = {}
        self.remote_hide_targets = {}
        self.remote_show_targets = {}
        self.item_positions = {}
        self.npc_item_prereqs = {}
        self.wall_setblock_targets = {}
        self.lockout_flag_npcs = []
        self.branch_switch_flags = set()
        self.branch_flag_transitions = {}
        self.bypassed_win_flags = []
        self.targeted_enemy_replacements = []
        self.decorative_setblock_targets = []
        self.pending_npc_block_prereqs = []
        self.pending_ground_cond_hides = []
        self.npc_cond_block_sigs = []
        self.keep_post_win = False
        self.ui_flags_set = set()
        self.flags_read = set()
        self.enemy_id_at = {}
        self.enemy_overrides_at = {}
        self.mutation_sources = {}
        self.enemy_mutations = {}
        self.post_win_portals = set()
        self.pending_blocked_portals = {}
        self.can_fly_floor = {}
        self.npc_event_tiles = set()
        self.has_initial_cross = False
        self.has_initial_amulet = False
        self.init_bombs = 0
        self.bomb_items_count = 0
        self.bombable_candidates = set()
        self.after_battle_side_effects = set()
        self.lava_net_positions = set()
        self.zone_enemies = []
        self.floor_dims = {}
        self.step_into_items = set()
        self.step_into_triggers = set()
        self.pending_after_battle_portals = {}
        self.event_dests = {}
        self.blocked_moves = set()
        self.one_way_cells = set()
        self.unit_point_choices = None
        self.battle_choices = {}
        self.init_wands = 0
        self.wand_items_count = 0
        self.wand_heal = 0
        self.win_wand_bonus_at = {}
        self.tool_defs = []
        self.tool_slot_by_id = {}
        self.init_tools = {}
        self.tool_items_count = 0
        self.spatial_tool_defs = []
        self.spatial_tool_slot_by_id = {}
        self.init_spatial_tools = {}
        self.spatial_tool_items_count = 0
        self.bomb_spec = None
        self.breakable_tiles = {"canBreak": set(), "ice": set(), "lava": set()}
        self.fly_blocked_cells = set()
        self.airwall_cells = set()
        self.pincer_enemies = []
        self.pincer_cells = {}
        self.snipe_enemies = []
        self.snipe_static_blocks = set()
        self.fg_repulse_cells = {}
        self.self_destruct_count = 0
        self.hatred_enemy_count = 0
        self.hatred_step = 0
        self.hatred_halve = False
        self.init_hatred = 0
        self.pending_auto_gates = []
        self.flag_unit_increments = {}
        self.is_legacy_v26 = False
        self.uses_steel_key = False
        self.has_fly = False
        self.has_initial_fly = False
        self.fly_positions = []
        self.fly_item_name = None
        self.fly_edges = []
        self.level_choices = []
        self.functions_sha256 = None
        self.magic_immune_flag = None
        self.magic_immune_set_cells = set()
        self.magic_immune_clear_cells = set()
        self.special22_field = "damage"
        self.equip_names = ()
        self.start_choices = []
        self.initial_hidden_cells = set()
        self.ui_flag_patterns = set()
        self.temp_cell_locks = {}
        self.cross_target_ids = set()
        self.relic_atk_double_rules = {}
        self.fake_wall_shop_cells = set()
        self.fake_wall_item_cells = set()
        self.pct_stat_choices = {}
        self.pending_arena_triggers = []
        self.pending_clear_gates = []
        self.pending_after_battle_scripts = []
        self.pending_script_open_doors = []
        self.moved_away_enemies = set()
        self.floor_ratios = {}
        self.max_floor_id = None
        self.max_floor_num = None
        self.common_shop_counter_ids = {}
        self.next_custom_shop_id = 1
        self.init_flag_values = {}
        self.tile_touch_events_by_id = {}
        self.pending_flag_gated_portals = []
        self.flag_unlock_setters = {}
        self.pending_flag_unlocks = []
        self.pending_battle_gauntlets = []
        self.pending_cond_enemy_spawns = []
        self.pending_door_trap_prereqs = []
        self.pending_enemy_stat_scales = []
        self.conditional_enemy_mutations = {}
        self.event_forbid_prereqs = {}
        self.trade_tool_deltas = {}
        self.first_arrive_show_cells = set()
        self.pending_cutscene_enemy_blockers = {}
        self.next_event_id = 0
        self.phased_spawn_events = []

    def scan(self, *, keep_post_win=False, max_floor_id=None):
        self.keep_post_win = bool(keep_post_win)
        self.max_floor_id = max_floor_id
        self.plugins = self.read("plugins")
        plugins_js_path = self.directory / "plugins.js"
        self.plugin_system_events = (
            parse_plugin_system_events(plugins_js_path.read_text(encoding="utf-8", errors="ignore"))
            if plugins_js_path.is_file()
            else {}
        )
        func_path = self.directory / "functions.js"
        if func_path.is_file():
            try:
                func_src = func_path.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeError) as exc:
                _reject("parse_error", "functions.js", str(exc))
            self.functions_sha256 = functions_digest(func_src)
            self.magic_immune_flag = _detect_checkblock_magic_immune_flag(func_src)
            s22_match = re.search(
                r"hasSpecial\s*\([^)]*\b22\b[^)]*\)[^{]*\{([^}]*)\}",
                func_src,
            )
            if s22_match and re.search(r"\benemy\s*\.\s*fixedDamage\b", s22_match.group(1)):
                self.special22_field = "fixedDamage"
            for m_rel in re.finditer(
                r"core\.hasItem\(\s*['\"]([\w$]+)['\"]\s*\)\s*&&\s*(?:\[([^\]]+)\]\.indexOf\(\s*enemy\.id\s*\)\s*(?:>=\s*0|!=\s*-1|!==\s*-1|>-\s*1|>\s*-1)?|enemy\.id\s*===?\s*['\"]([\w$]+)['\"])\s*\)\s*\{?\s*hero_atk\s*\*=\s*2\s*;",
                func_src,
            ):
                r_item = m_rel.group(1)
                if m_rel.group(2) is not None:
                    t_ids = set(re.findall(r"['\"]([\w$]+)['\"]", m_rel.group(2)))
                else:
                    t_ids = {m_rel.group(3)}
                if t_ids:
                    self.relic_atk_double_rules.setdefault(r_item, set()).update(t_ids)
            cr_match = re.search(
                r"core\.hasItem\(\s*['\"]cross['\"]\s*\)\s*&&\s*\[([^\]]+)\]\.indexOf\(\s*enemy\.id\s*\)",
                func_src,
            )
            if cr_match:
                cr_ids = set(re.findall(r"['\"]([\w$]+)['\"]", cr_match.group(1)))
                self.cross_target_ids = cr_ids
                if cr_ids:
                    self.relic_atk_double_rules.setdefault("cross", set()).update(cr_ids)
            elif "cross" in self.relic_atk_double_rules:
                self.cross_target_ids = set(self.relic_atk_double_rules["cross"])
            self.read("functions")
        data = self.read("data")
        main = _object(data.get("main", {}), "data.js main")
        first = _object(data.get("firstData"), "data.js firstData")
        raw_styles = main.get("styles") if isinstance(main.get("styles"), dict) else {}
        raw_gattr = (
            data.get("globalAttribute")
            if isinstance(data.get("globalAttribute"), dict)
            else main.get("globalAttribute")
            if isinstance(main.get("globalAttribute"), dict)
            else first.get("globalAttribute")
            if isinstance(first.get("globalAttribute"), dict)
            else raw_styles
        )
        raw_eq_names = (
            main.get("equipName")
            if isinstance(main.get("equipName"), list)
            else raw_gattr.get("equipName")
            if isinstance(raw_gattr, dict)
            else None
        )
        self.equip_names = tuple(raw_eq_names) if isinstance(raw_eq_names, list) else ()
        self.first = first
        self.hero = _object(first.get("hero"), "data.js hero")
        self.flags = _object(data.get("flags", {}), "data.js flags")
        self.hero_flags = _object(self.hero.get("flags", {}), "data.js hero.flags")
        self.values = _object(data.get("values", {}), "data.js values")
        self.enemies = self.read("enemys")
        raw_items_obj = self.read("items")
        self.is_legacy_v26 = (
            self.functions_sha256 in _V26_FUNCTIONS_SHA256
            or (isinstance(raw_items_obj, dict) and isinstance(raw_items_obj.get("items"), dict) and "itemEffect" in raw_items_obj)
        )
        libs_maps = self.directory.parent / "libs" / "maps.js"
        if libs_maps.is_file():
            try:
                lm_src = libs_maps.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                lm_src = ""
            if "_canMoveHero_checkCannotInOut" in lm_src:
                self.cannot_in_direct = "turnDirection" not in lm_src.split("_canMoveHero_checkCannotInOut", 1)[1][:400]
            else:
                self.cannot_in_direct = None
        else:
            self.cannot_in_direct = None
        self.items = _normalize_items_catalog(raw_items_obj, "items.js")
        self.tiles = self.read("maps")
        common = self.read("events")
        self.common = _object(common.get("commonEvent", {}), "events.js commonEvent")
        _executables(common, "events.js")
        if set(common) - {"commonEvent"}:
            _reject("dynamic_event", "events.js", "unrecognized global events")
        if self.flags.get("enableAddPoint"):
            self.unit_point_choices = self._parse_add_point_common_event()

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
        raw_shops = first.get("shops")
        for shop in ([] if raw_shops is None else _array(raw_shops, "data.js firstData.shops")):
            shop = _object(shop, "data.js firstData.shops")
            shop_id = shop.get("id")
            if not isinstance(shop_id, str) or shop_id in self.shop_defs:
                _reject("parse_error", "data.js firstData.shops", f"invalid or repeated shop ID {shop_id!r}")
            self.shop_defs[shop_id] = shop
        self.explicit_visited_shops = {
            shop_id for shop_id in self.shop_defs
            if _object(visited.get(shop_id, {}), f"hero.flags.__shops__.{shop_id}").get("visited")
        }
        # In mota-js `shop` plugin (`_convertShop`), `mustEnable: false` only unlocks read-only
        # preview mode; actual purchasing requires `core.isShopVisited(id)` (either pre-set in
        # `hero.flags.__shops__[id].visited` or unlocked by touching an `openShop` event).
        self.previsited_shops = set(self.explicit_visited_shops)
        self.scanned_floors = []
        if self.max_floor_id is not None:
            if self.max_floor_id not in self.floor_numbers:
                _reject("parse_error", "max_floor_id", f"unknown floor {self.max_floor_id!r}")
            self.max_floor_num = self.floor_numbers[self.max_floor_id]
        for floor_id, floor in self.floors.items():
            if self.max_floor_num is not None and self.floor_numbers[floor_id] > self.max_floor_num:
                continue
            if not keep_post_win and self.goals and self.post_win_portals:
                if floor_id not in self._pre_win_reachable_floors():
                    continue
            self.scanned_floors.append(floor_id)
            self._scan_floor(floor_id, floor)
        self.quick_shop_availability = {
            self.floors[fid].get("canUseQuickShop") is not False for fid in self.scanned_floors
        }
        self.quick_shop_disabled_floors = frozenset(
            self.floor_numbers[fid]
            for fid in self.scanned_floors
            if self.floors[fid].get("canUseQuickShop") is False
        )
        self._finalize_script_events()
        self._finalize_remote_effects()
        self._finalize_sentry_gates()
        self._resolve_portals()
        self._finalize_enemy_mutations()
        self._remote_shops()

        self.initial = self._initial_state()
        self._finalize_invincibles()
        self._finalize_s2_mechanics()
        self._finalize_spatial_tools()
        self._validate_equip_monotonicity()
        if self.ui_flags_set & self.flags_read:
            _reject("dynamic_event", "firstArrive", "UI flag referenced by gameplay condition")
        for pat in self.ui_flag_patterns:
            if any(pat in rf for rf in self.flags_read):
                _reject("dynamic_event", "script", f"telemetry flag pattern {pat!r} referenced by gameplay condition")
        if self.has_fly and (
            self.flags.get("flyRecordPosition")
            or any(
                self.floors[fid].get("flyPoint") and self.floors[fid].get("canFlyTo") is not False
                for fid in self.scanned_floors
            )
            or (self.max_floor_num is None and not self._check_fly_portal_symmetry())
        ):
            _reject("unsupported_item", "fly", "fly tool is not reachability-equivalent to symmetric stairs")
        if self.has_fly and not self.flags.get("flyRecordPosition"):
            self._finalize_fly_return_edges()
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
        raw_lc = main.get("levelChoose")
        difficulty = [] if raw_lc is None else _array(raw_lc, "data.js main.levelChoose")
        empty_choices = 0
        has_static_bonus = False
        static_stats = {"status:hp", "status:atk", "status:def", "status:mdef", "status:money", "status:exp"}
        self.level_choices = []
        for choice in difficulty:
            if isinstance(choice, list) and len(choice) == 2 and all(isinstance(x, str) for x in choice):
                choice = {"title": choice[0], "name": choice[1], "action": []}
            else:
                choice = _object(choice, "data.js main.levelChoose")
            raw_actions = _actions(choice.get("action"), "data.js main.levelChoose", self.common)
            actions = [a for a in raw_actions if a.get("type") != "comment"]
            name_val = choice.get("name")
            title_val = choice.get("title")
            label = str(name_val or title_val or f"choice_{len(self.level_choices) + 1}")
            if not actions:
                empty_choices += 1
                self.level_choices.append((label, name_val, title_val, (), (), (), False))
                continue
            overrides = []
            enemy_overrides = []
            value_overrides = []
            grants_fly = False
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
                elif kind in ("setValue", "addValue") and op in (None, "=", "+=") and name in ("item:fly", "item:book"):
                    val = _number(act.get("value"), "data.js main.levelChoose")
                    if name == "item:fly":
                        self._validate_fly_item("data.js main.levelChoose")
                        if val > 0:
                            grants_fly = True
                    else:
                        self._validate_book_item("data.js main.levelChoose")
                else:
                    _reject("dynamic_event", "data.js main.levelChoose",
                            f"unsupported actions {[a.get('type') for a in actions]!r}")
            self.level_choices.append(
                (label, name_val, title_val, tuple(overrides), tuple(enemy_overrides), tuple(value_overrides), grants_fly)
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
            _, _, _, _, enemy_ovs, value_ovs, grants_fly = matched_choice
            if grants_fly:
                self.has_fly = True
            if enemy_ovs:
                self.enemies = dict(self.enemies)
                for enemy_id, field, val in enemy_ovs:
                    self.enemies[enemy_id] = {**self.enemies[enemy_id], field: val}
            if value_ovs:
                self.values = {**self.values, **{k: v for k, v in value_ovs}}
        raw_sb = self.flags.get("statusBarItems")
        status_bar = [] if raw_sb is None else _array(raw_sb, "data.js flags.statusBarItems")
        for flag in ("enableNegativeDamage", "enableHPMax"):
            if self.flags.get(flag) or flag in status_bar:
                _reject("nonstandard_gimmick", "data.js flags", flag)
        if first.get("levelUp") and ("enableLevelUp" in status_bar or self.flags.get("enableLevelUp")):
            _reject("dynamic_event", "data.js firstData.levelUp", "automatic level-up")
        for flag in ("poison", "weak", "curse", "skill", "enemyOnPoint", "__extraTurn__"):
            if self.hero_flags.get(flag):
                _reject("nonstandard_gimmick", "data.js hero.flags", flag)
        self.start_text_stats = []
        self.start_text_items = []
        self._scan_start_text(first.get("startText"), "data.js firstData.startText")

    def _scan_start_text(self, raw, where):
        actions = _actions(raw, where, self.common)
        if not actions:
            return
        ui_only_types = _UI_ACTIONS | {"setVolume", "waitAsync"}
        gameplay_start_flags = frozenset({
            "poison", "weak", "curse", "skill", "skillName", "enemyOnPoint",
            "__extraTurn__", "hatred", "开启暴击",
        })
        add_item_re = re.compile(
            r"^core\s*\.\s*addItem\s*\(\s*(['\"])([^'\"]+)\1(?:\s*,\s*(-?\d+))?\s*\)$"
        )
        hide_block_re = re.compile(
            r"^core\s*\.\s*hideBlock\s*\(\s*(\d+)\s*,\s*(\d+)(?:\s*,\s*(['\"])([^'\"]+)\3)?\s*\)$"
        )
        set_block_re = re.compile(
            r"^core\s*\.\s*setBlock\s*\(\s*(['\"])([^'\"]+)\1\s*,\s*(\d+)\s*,\s*(\d+)(?:\s*,\s*(['\"])([^'\"]+)\5)?\s*\)$"
        )
        default_fid = self.first.get("floorId")
        hero_loc = (self.first.get("hero") or {}).get("loc") or {}
        init_hx = hero_loc.get("x")
        init_hy = hero_loc.get("y")

        def _parse_add_item_stmts(js_body):
            items = {}
            stmts = [s.strip() for s in re.split(r"[;\r\n]+", js_body) if s.strip()]
            if not stmts:
                return None
            for stmt in stmts:
                m = add_item_re.match(stmt)
                if not m:
                    return None
                item_id = m.group(2)
                cnt = int(m.group(3)) if m.group(3) is not None else 1
                items[item_id] = items.get(item_id, 0) + cnt
            return items

        def _is_equivalent_intro_skip(js_body):
            stmts = [s.strip() for s in re.split(r"[;\r\n]+", js_body) if s.strip()]
            if not stmts:
                return False
            skip_items = {}
            skip_hides = []
            skip_sets = []
            for stmt in stmts:
                m = add_item_re.match(stmt)
                if m:
                    item_id = m.group(2)
                    cnt = int(m.group(3)) if m.group(3) is not None else 1
                    skip_items[item_id] = skip_items.get(item_id, 0) + cnt
                    continue
                m = hide_block_re.match(stmt)
                if m:
                    hfid = m.group(4) or default_fid
                    skip_hides.append((hfid, int(m.group(1)), int(m.group(2))))
                    continue
                m = set_block_re.match(stmt)
                if m:
                    sfid = m.group(6) or default_fid
                    skip_sets.append((sfid, int(m.group(3)), int(m.group(4)), m.group(2)))
                    continue
                return False
            if len(skip_hides) != 1:
                return False
            hfid, hx, hy = skip_hides[0]
            if (
                hfid != default_fid
                or not isinstance(init_hx, int)
                or not isinstance(init_hy, int)
                or abs(hx - init_hx) + abs(hy - init_hy) > 1
            ):
                return False
            fl = self.floors.get(hfid)
            if not isinstance(fl, dict):
                return False
            ev_raw = (fl.get("events") or {}).get(f"{hx},{hy}")
            if not ev_raw:
                return False
            ev_acts = _actions(ev_raw, where, self.common)
            ev_items = {}
            ev_sets = []
            ev_hides_self = False
            for ea in ev_acts:
                ek = ea.get("type")
                if ek in ui_only_types:
                    continue
                if ek == "hide":
                    loc = ea.get("loc")
                    if loc is None or loc == [hx, hy] or loc == [[hx, hy]]:
                        ev_hides_self = True
                        continue
                    return False
                if ek == "setBlock":
                    num = ea.get("number")
                    loc = ea.get("loc")
                    sfid = ea.get("floorId") or hfid
                    if isinstance(num, str) and isinstance(loc, list):
                        pts = loc if (loc and isinstance(loc[0], list)) else [loc]
                        for pt in pts:
                            if not (isinstance(pt, list) and len(pt) == 2 and all(isinstance(v, int) for v in pt)):
                                return False
                            ev_sets.append((sfid, pt[0], pt[1], num))
                        continue
                    return False
                if ek == "function" and isinstance(ea.get("function"), str):
                    ebody = re.sub(
                        r"^\s*function\s*\(\s*\)\s*\{([\s\S]*)\}\s*$",
                        r"\1",
                        _code(ea["function"]),
                    ).strip()
                    parsed_items = _parse_add_item_stmts(ebody)
                    if parsed_items is None:
                        return False
                    for iid, cnt in parsed_items.items():
                        ev_items[iid] = ev_items.get(iid, 0) + cnt
                    continue
                if ek in ("setValue", "addValue"):
                    ename = ea.get("name")
                    eop = "+=" if ek == "addValue" else ea.get("operator")
                    if isinstance(ename, str) and ename.startswith("item:") and eop == "+=":
                        val = _number(ea.get("value"), where)
                        ev_items[ename[5:]] = ev_items.get(ename[5:], 0) + val
                        continue
                return False
            return ev_hides_self and skip_items == ev_items and sorted(skip_sets) == sorted(ev_sets)

        static_start_stats = {"status:hp", "status:atk", "status:def", "status:mdef", "status:money", "status:exp"}

        def _walk(acts, top_level=True):
            for act in acts:
                k = act.get("type")
                if k in ui_only_types:
                    continue
                if k in ("setValue", "addValue"):
                    name = act.get("name")
                    op = "+=" if k == "addValue" else act.get("operator")
                    if name in ("item:book", "item:fly") and op in (None, "=", "+="):
                        val = _number(act.get("value"), where)
                        if val > 0:
                            if name == "item:book":
                                self._validate_book_item(where)
                            else:
                                self._validate_fly_item(where)
                                self.has_fly = True
                        continue
                    if top_level and name in static_start_stats and op in (None, "=", "+="):
                        val = _number(act.get("value"), where, -10**12)
                        self.start_text_stats.append((name.removeprefix("status:"), op, val))
                        continue
                    if top_level and isinstance(name, str) and name.startswith("item:") and op in (None, "=", "+="):
                        item_id = name[5:]
                        if not item_id:
                            _reject("unsupported_item", where, name)
                        val = _number(act.get("value"), where, -10**9)
                        self.start_text_items.append((item_id, op, val))
                        continue
                    if isinstance(name, str) and name.startswith("flag:") and op in (None, "=", "+="):
                        flag_key = name[5:]
                        v_str = str(act.get("value")).strip().lower()
                        if v_str in ("true", "false") or v_str.isdecimal():
                            if flag_key in gameplay_start_flags and v_str not in ("false", "0"):
                                _reject(
                                    "rng" if flag_key == "开启暴击" else "nonstandard_gimmick",
                                    where,
                                    f"startText sets gameplay flag {flag_key}={v_str}",
                                )
                            if op in (None, "="):
                                continue
                elif k == "confirm":
                    yes_acts = _actions(act.get("yes"), where, self.common)
                    _walk(yes_acts, top_level=False)
                    yes_is_pure_ui = all(ya.get("type") in ui_only_types for ya in yes_acts)
                    no_acts = _actions(act.get("no"), where, self.common)
                    for na in no_acts:
                        if yes_is_pure_ui and na.get("type") == "function" and isinstance(na.get("function"), str):
                            body = re.sub(r"^\s*function\s*\(\s*\)\s*\{([\s\S]*)\}\s*$", r"\1", _code(na["function"])).strip()
                            if body and _is_equivalent_intro_skip(body):
                                continue
                        _walk([na], top_level=False)
                    continue
                elif k == "choices":
                    for opt in _array(act.get("choices"), where):
                        opt = _object(opt, where)
                        if opt.get("_disabled") or str(opt.get("condition", "")).strip() in ("false", "False"):
                            continue
                        _walk(_actions(opt.get("action"), where, self.common), top_level=False)
                    continue
                _reject("dynamic_event", where, f"unsupported actions {[a.get('type') for a in acts]!r}")

        _walk(actions, top_level=True)

    def _position(self, floor_id, coord, where):
        if not isinstance(floor_id, str) or floor_id not in self.floor_numbers:
            _reject("unsupported_floor", where, f"unknown floor {floor_id!r}")
        return self.floor_numbers[floor_id], *_xy(coord, where)

    def _initial_state(self):
        hero = self.hero
        loc = _object(hero.get("loc"), "data.js hero.loc")
        at = self._position(self.first.get("floorId"), (loc.get("x"), loc.get("y")), "data.js hero.loc")
        if (
            at not in self.cells
            or (at in self.events and at not in self.step_into_items)
            or at in self.free_doors
            or at in self.special_doors
        ):
            _reject("unsupported_floor", "data.js hero.loc", "initial position is not clear ground")
        if hero.get("equipment"):
            _reject("unsupported_item", "data.js hero.equipment", "equipped items")
        inventory = _hero_inventory(hero, allow_unknown=True)
        known_init = {*_ALL_KEYS, "book", "fly", "cross", "bomb", "amulet", "shoes", "lifeWand"}
        for item_id, op, val in getattr(self, "start_text_items", ()):
            if item_id not in known_init and item_id not in self.items:
                _reject("unsupported_item", "data.js firstData.startText", item_id)
            cur = inventory.get(item_id, 0)
            new_v = (cur + val) if op == "+=" else val
            if new_v < 0:
                _reject("unsupported_value", "data.js firstData.startText", f"negative initial count for {item_id}")
            inventory[item_id] = new_v
        for inv_name, inv_count in inventory.items():
            if not inv_count or inv_name in known_init:
                continue
            if inv_name in _DEBUFF_WINE_ITEMS:
                self._validate_debuff_wine_item("data.js hero.items", inv_name)
                continue
            t_slot = self._parse_static_one_time_tool("data.js hero.items", inv_name)
            if t_slot is not None:
                self.init_tools[t_slot] = self.init_tools.get(t_slot, 0) + inv_count
                continue
            sp_res = self._register_spatial_tool("data.js hero.items", inv_name)
            if sp_res is not None:
                if sp_res[0] == "bomb":
                    self.init_bombs += sp_res[1] * inv_count
                else:
                    _, s_idx, s_qty = sp_res
                    self.init_spatial_tools[s_idx] = self.init_spatial_tools.get(s_idx, 0) + s_qty * inv_count
                continue
            if is_benign_constant_item(self.items.get(inv_name), self.common):
                continue
            _reject("unsupported_item", "data.js hero.items", inv_name)
        if inventory.get("fly", 0) > 0:
            self._validate_fly_item("data.js hero.items")
            self.has_fly = True
            self.has_initial_fly = True
        if inventory.get("cross", 0) > 0:
            self._validate_cross_item("data.js hero.items")
            self.has_initial_cross = True
        if inventory.get("amulet", 0) > 0:
            self._validate_amulet_item("data.js hero.items", "amulet")
            if not self.is_legacy_v26:
                self.has_initial_amulet = True
        if inventory.get("shoes", 0) > 0:
            if not self.is_legacy_v26:
                _reject("unsupported_item", "data.js hero.items", "shoes")
            self._validate_amulet_item("data.js hero.items", "shoes")
            self.has_initial_amulet = True
        if inventory.get("bomb", 0) > 0:
            self._validate_bomb_item("data.js hero.items")
            self.init_bombs = inventory["bomb"]
        if inventory.get("lifeWand", 0) > 0:
            self._validate_lifewand_item("data.js hero.items")
            self.init_wands = inventory["lifeWand"]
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
                (overrides for label, name_val, title_val, overrides, _, _, _ in self.level_choices
                 if self.difficulty in (label, name_val, title_val)),
                None,
            )
            if matched is None:
                _reject("unsupported_value", "data.js main.levelChoose", f"unknown difficulty {self.difficulty!r}")
            for key, op, value in matched:
                stats[key] = stats[key] + value if op == "+=" else value
            if stats["hp"] < 1:
                _reject("unsupported_value", "data.js main.levelChoose", "hero hp must be >= 1")
        for skey, op, val in getattr(self, "start_text_stats", ()):
            stats[skey] = (stats[skey] + val) if op == "+=" else val
        if stats["hp"] < 1 or any(stats[k] < 0 for k in ("atk", "def", "mdef", "exp", "money")):
            _reject("unsupported_value", "data.js firstData.startText", "invalid initial hero stats from startText")
        active_keys = _ALL_KEYS if self.uses_steel_key else _KEYS
        total_tools = len(self.tool_defs) + len(self.spatial_tool_defs)
        init_tool_vec = ()
        if total_tools:
            offset = len(self.tool_defs)
            init_tool_vec = tuple(
                self.init_tools.get(i, 0)
                if i < offset
                else self.init_spatial_tools.get(i - offset, 0)
                for i in range(total_tools)
            )
        return IRState(
            at=at, hp=stats["hp"],
            attack=stats["atk"], defense=stats["def"],
            ward=stats["mdef"], xp=stats["exp"],
            rank=_number(hero.get("lv", 1), "hero.lv", 1) - 1,
            keys=tuple(inventory[key] for key in active_keys), gold=stats["money"],
            shop_counts=tuple(_number(self.hero_flags.get(name, 0), f"hero.flags.{name}")
                              for name in self.counters),
            bombs=self.init_bombs,
            wands=self.init_wands,
            tools=init_tool_vec,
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
            if raw:
                actions = _actions(raw, where, self.common)
                all_ui = True
                show_locs = []
                for act in actions:
                    kind = act.get("type")
                    name = act.get("name")
                    op = "+=" if kind == "addValue" else act.get("operator")
                    if kind in ("setValue", "addValue") and isinstance(name, str) and name.startswith("flag:") and op in (None, "="):
                        if str(act.get("value")).strip().lower() in ("true", "false", "0", "1"):
                            self.ui_flags_set.add(name[5:])
                            continue
                    if kind == "show" and act.get("loc"):
                        fid = act.get("floorId") or floor_id
                        if fid in self.floor_numbers:
                            fnum = self.floor_numbers[fid]
                            locs = act["loc"]
                            if isinstance(locs, list) and locs and isinstance(locs[0], int):
                                locs = [locs]
                            if isinstance(locs, list) and all(isinstance(p, list) and len(p) == 2 for p in locs):
                                for p in locs:
                                    show_locs.append((fnum, int(p[0]), int(p[1])))
                                continue
                    all_ui = False
                    break
                if all_ui:
                    self.first_arrive_show_cells.update(show_locs)
                    return
            self._effect(raw, where)
            return
        actions = _actions(raw, where, self.common)
        compiled = compile_start_first_arrive(actions, self.items, self.floor_numbers, where)
        if compiled is None:
            _reject("dynamic_event", where, f"unsupported actions {[a.get('type') for a in actions]!r}")
        self.ui_flags_set.update(compiled["ui_flags"])
        self.ui_flag_patterns.update(compiled["ui_flag_patterns"])
        self.init_flag_values.update(compiled.get("init_flag_values", {}))
        self.start_choices.extend(compiled["start_choices"])
        self.initial_hidden_cells.update(compiled["initial_hidden"])
        if compiled["has_fly"]:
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
        can_use = item.get("canUseItemEffect")
        if isinstance(can_use, str) and can_use.strip() and not is_valid_fly_can_use(can_use):
            _reject("unsupported_item", where, "custom canUseItemEffect on 'fly'")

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

    def _validate_amulet_item(self, where, item_id="amulet"):
        item = _object(self.items.get(item_id), f"{where} item {item_id}")
        _executables(item, where)
        if item.get("cls") != "constants" or any(
            item.get(k) for k in ("itemEffect", "useItemEffect", "useItemEvent", "equip")
        ):
            _reject("unsupported_item", where, f"custom effect on {item_id!r}")

    def _validate_bomb_item(self, where, tile_id="bomb"):
        item = _object(self.items.get(tile_id), f"{where} item {tile_id}")
        _executables(item, where)
        if item.get("cls") != "tools" or any(
            item.get(k) for k in ("itemEffect", "useItemEvent", "equip")
        ):
            _reject("unsupported_item", where, f"custom effect on {tile_id!r}")
        use_effect = item.get("useItemEffect")
        if use_effect is None:
            if self.flags.get("bombFourDirections"):
                _reject("unsupported_item", where, "four-direction bomb flag enabled")
            spec = BombSpec(
                item_id=tile_id,
                name=str(item.get("name") or tile_id),
                scope="FACING_1",
                pred="not_not_bomb",
                hp_lt=None,
                grant_gold=False,
                grant_xp=False,
                run_after_battle=False,
                reusable=False,
            )
        else:
            spec = extract_spatial_tool_spec(tile_id, item, flags=self.flags, values=self.values)
            if not isinstance(spec, BombSpec):
                _reject("unsupported_item", where, f"custom useItemEffect on {tile_id!r}")
        if self.bomb_spec is not None and self.bomb_spec != spec:
            _reject("unsupported_item", where, f"conflicting bomb definition on {tile_id!r}")
        self.bomb_spec = spec

    def _register_spatial_tool(self, where, tile_id, _depth=0):
        if _depth > 2:
            return None
        item = self.items.get(tile_id)
        if not isinstance(item, dict):
            return None
        spec = extract_spatial_tool_spec(tile_id, item, flags=self.flags, values=self.values)
        if spec is None:
            return None
        if isinstance(spec, PickupGrantSpec):
            target_res = self._register_spatial_tool(where, spec.grant_item_id, _depth=_depth + 1)
            if target_res is None:
                return None
            if target_res[0] == "bomb":
                return ("bomb", target_res[1] * spec.quantity)
            return ("spatial", target_res[1], target_res[2] * spec.quantity)
        if isinstance(spec, BombSpec):
            if self.bomb_spec is not None and self.bomb_spec != spec:
                _reject("unsupported_item", where, f"conflicting bomb definition for {tile_id!r}")
            self.bomb_spec = spec
            return ("bomb", 1)
        existing = self.spatial_tool_slot_by_id.get(tile_id)
        if existing is not None:
            if self.spatial_tool_defs[existing] != spec:
                _reject("unsupported_item", where, f"conflicting spatial tool definition for {tile_id!r}")
            return ("spatial", existing, 1)
        slot = len(self.spatial_tool_defs)
        self.spatial_tool_defs.append(spec)
        self.spatial_tool_slot_by_id[tile_id] = slot
        return ("spatial", slot, 1)

    def _finalize_spatial_tools(self):
        offset = len(self.tool_defs)
        for pos, ev in list(self.events.items()):
            if ev.kind == "spatial_tool":
                s_idx, s_qty = ev.value
                self.events[pos] = EventIR(
                    ev.id, ev.at, "tool", (offset + s_idx, s_qty), ev.name, ev.display_name
                )
            elif ev.kind == "trade" and len(ev.value) > 7 and ev.value[7]:
                mapped_tools = tuple(
                    (offset + s_idx, s_qty) for s_idx, s_qty in ev.value[7]
                )
                self.events[pos] = EventIR(
                    ev.id, ev.at, "trade", (*ev.value[:7], mapped_tools), ev.name, ev.display_name
                )
        if offset and self.trade_tool_deltas:
            self.trade_tool_deltas = {
                pos: tuple((offset + s_idx, s_qty) for s_idx, s_qty in deltas)
                for pos, deltas in self.trade_tool_deltas.items()
            }
        active_breaks = [s for s in self.spatial_tool_defs if isinstance(s, BreakSpec)]
        if active_breaks:
            shop_pos = {s.at for s in self.shops if not s.remote}
            blocking_cells = {
                pos for pos, ev in self.events.items()
                if ev.kind in ("door", "monster", "toll", "trap", "trade")
            } | set(self.cell_hazards.keys()) | set(self.special_doors)
            tactical = select_tactical_break_targets(
                self.cells,
                set(self.events.keys()),
                shop_pos,
                self.breakable_tiles,
                active_breaks,
                hazard_cells=set(self.cell_hazards.keys()),
                blocking_cells=blocking_cells,
            )
            for pos, filt in sorted(tactical.items()):
                if pos not in self.events and pos not in self.free_doors and pos not in self.special_doors:
                    self.cells.add(pos)
                    self._add_event(pos, "breakable", filt, f"可破({filt})")

    def _validate_lifewand_item(self, where):
        item = _object(self.items.get("lifeWand"), f"{where} item lifeWand")
        _executables({k: v for k, v in item.items() if k != "useItemEvent"}, where)
        if item.get("cls") != "tools" or any(
            item.get(k) for k in ("itemEffect", "useItemEffect", "equip")
        ):
            _reject("unsupported_item", where, "custom effect on 'lifeWand'")
        ev_list = _array(item.get("useItemEvent"), f"{where} lifeWand.useItemEvent")
        saw_restore_one = False
        saw_input = False
        heal_per_wand = None
        for act in ev_list:
            if isinstance(act, str):
                continue
            act = _object(act, where)
            kind = act.get("type")
            if kind in ("comment", "playSound"):
                continue
            if kind == "function":
                fn_norm = re.sub(r"\s+", "", _code(str(act.get("function") or "")))
                if fn_norm in (
                    "function(){core.addItem('lifeWand',1);}",
                    'function(){core.addItem("lifeWand",1);}',
                ):
                    saw_restore_one = True
                    continue
                _reject("unsupported_item", where, "custom function in lifeWand.useItemEvent")
            if kind == "input":
                saw_input = True
                continue
            if kind == "if":
                c1 = _strip_parens(re.sub(r"\s+", "", str(act.get("condition", ""))))
                if c1 not in ("flag:input<=item:lifeWand", "item:lifeWand>=flag:input"):
                    _reject("unsupported_item", where, "nonstandard lifeWand input bound")
                t1 = [a for a in _array(act.get("true", []), where) if isinstance(a, dict) and a.get("type") not in ("comment", "playSound")]
                if len(t1) == 1 and t1[0].get("type") == "if":
                    c2 = _strip_parens(re.sub(r"\s+", "", str(t1[0].get("condition", ""))))
                    if c2 not in ("flag:input>=0", "0<=flag:input"):
                        _reject("unsupported_item", where, "nonstandard lifeWand lower bound")
                    inner_acts = [a for a in _array(t1[0].get("true", []), where) if isinstance(a, dict) and a.get("type") not in ("comment", "playSound")]
                else:
                    inner_acts = t1
                saw_deduct = False
                for ia in inner_acts:
                    if ia.get("type") not in ("setValue", "addValue"):
                        _reject("unsupported_item", where, "nonstandard lifeWand inner action")
                    nm = ia.get("name")
                    op = "+=" if ia.get("type") == "addValue" else ia.get("operator")
                    val_s = _strip_parens(re.sub(r"\s+", "", str(ia.get("value", ""))))
                    if nm == "item:lifeWand" and op == "-=" and val_s == "flag:input":
                        saw_deduct = True
                    elif nm == "status:hp" and op == "+=":
                        m_hp = re.fullmatch(r"flag:input\*(\d+)|(\d+)\*flag:input", val_s)
                        if not m_hp:
                            _reject("unsupported_item", where, f"nonstandard lifeWand heal {val_s!r}")
                        heal_per_wand = int(m_hp.group(1) or m_hp.group(2))
                    else:
                        _reject("unsupported_item", where, f"unexpected lifeWand mutation {nm!r}")
                if not saw_deduct or not heal_per_wand:
                    _reject("unsupported_item", where, "incomplete lifeWand mutation")
                continue
            _reject("unsupported_item", where, f"unexpected lifeWand action {kind!r}")
        if not (saw_restore_one and saw_input and heal_per_wand and heal_per_wand > 0):
            _reject("unsupported_item", where, "unrecognized lifeWand useItemEvent")
        if self.wand_heal and self.wand_heal != heal_per_wand:
            _reject("unsupported_item", where, "conflicting lifeWand heal values")
        self.wand_heal = heal_per_wand

    def _validate_debuff_wine_item(self, where, tile_id):
        item = self.items.get(tile_id)
        if (
            not isinstance(item, dict)
            or item.get("cls") != "tools"
            or any(item.get(k) for k in ("itemEffect", "useItemEvent", "equip"))
        ):
            _reject("unsupported_item", where, f"custom effect on {tile_id!r}")
        raw_use = item.get("useItemEffect")
        if not isinstance(raw_use, str) or not raw_use.strip():
            _reject("unsupported_item", where, f"custom effect on {tile_id!r}")
        ui_call_re = re.compile(r"^core\.(?:playSound|drawTip|updateStatusBar)\([^()]*\)$")
        stmts = []
        for part in re.split(r"[;\n]+", _code(raw_use)):
            s = part.strip()
            if not s or ui_call_re.fullmatch(s):
                continue
            stmts.append(re.sub(r"\s+", "", s))
        if len(stmts) != 1:
            _reject("unsupported_item", where, f"custom effect on {tile_id!r}")
        stmt = stmts[0]
        expected_single = {
            "poisonWine": "poison",
            "weakWine": "weak",
            "curseWine": "curse",
        }
        if tile_id in expected_single:
            debuff = expected_single[tile_id]
            if stmt not in (
                f"core.triggerDebuff('remove','{debuff}')",
                f'core.triggerDebuff("remove","{debuff}")',
            ):
                _reject("unsupported_item", where, f"custom effect on {tile_id!r}")
            return
        m_arr = re.fullmatch(
            r"core\.triggerDebuff\((['\"])remove\1,\[([^\]]+)\]\)",
            stmt,
        )
        if not m_arr:
            _reject("unsupported_item", where, f"custom effect on {tile_id!r}")
        raw_elems = [e.strip() for e in m_arr.group(2).split(",") if e.strip()]
        allowed_debuffs = {"'poison'", '"poison"', "'weak'", '"weak"', "'curse'", '"curse"'}
        if not raw_elems or any(e not in allowed_debuffs for e in raw_elems):
            _reject("unsupported_item", where, f"custom effect on {tile_id!r}")

    def _parse_static_one_time_tool(self, where, tile_id):
        item = self.items.get(tile_id)
        if (
            not isinstance(item, dict)
            or item.get("cls") != "tools"
            or any(item.get(k) for k in ("itemEffect", "useItemEvent", "equip"))
        ):
            return None
        can_use = item.get("canUseItemEffect")
        if can_use is True:
            can_use_ok = True
        elif isinstance(can_use, str):
            can_use_ok = _code(can_use).strip().rstrip(";").strip() == "true"
        else:
            can_use_ok = False
        if not can_use_ok:
            return None
        raw_use = item.get("useItemEffect")
        if not isinstance(raw_use, str) or not raw_use.strip():
            return None
        # Check proportional (atk + def) heal tool (e.g. superPotion)
        m_prop = re.search(
            r"var\s+(\w+)\s*=\s*Math\.round\(\s*([0-9]+(?:\.[0-9]+)?)\s*\*\s*\(\s*core\.status\.hero\.atk\s*\+\s*core\.status\.hero\.def\s*\)\s*\)\s*\*\s*(\d+)\s*;?\s*"
            r"core\.status\.hero\.hp\s*\+=\s*\1\s*;?",
            _code(raw_use),
        )
        if m_prop:
            rest = _code(raw_use)[m_prop.end():].strip()
            rest_ok = not rest or bool(re.fullmatch(
                r"core\.insertAction\(\s*\[\s*(?:\{\s*['\"]type['\"]\s*:\s*['\"](?:playSound|tip)['\"][^}]*\}\s*,?\s*)+\]\s*\)\s*;?",
                rest,
                flags=re.S,
            ))
            if rest_ok:
                rate = float(m_prop.group(2))
                den = 10000
                num = int(round(rate * den))
                import math as _math
                g = _math.gcd(num, den)
                s_num, s_den, s_mul = num // g, den // g, int(m_prop.group(3))
                t_name = str(item.get("name") or tile_id)
                spec = (tile_id, t_name, 1, 1, 0, 0, 0, 0, s_num, s_den, s_mul)
                existing = self.tool_slot_by_id.get(tile_id)
                if existing is not None:
                    if self.tool_defs[existing] != spec:
                        _reject("unsupported_item", where, f"conflicting tool definition for {tile_id!r}")
                    return existing
                slot = len(self.tool_defs)
                self.tool_defs.append(spec)
                self.tool_slot_by_id[tile_id] = slot
                return slot
        ui_call_re = re.compile(r"^core\.(?:playSound|drawTip|updateStatusBar)\([^()]*\)$")
        hp_mul_re = re.compile(r"^core\.status\.hero\.hp\s*\*=\s*(\d+)$")
        add_re = re.compile(
            r"^core\.status\.hero\.(hp|atk|def|mdef)\s*\+=\s*(\d+|core\.values\.[\w$]+)$"
        )
        hp_num = 1
        dh = da = dd = dw = 0
        for part in re.split(r"[;\n]+", _code(raw_use)):
            s = part.strip()
            if not s or ui_call_re.fullmatch(s):
                continue
            m_mul = hp_mul_re.fullmatch(s)
            if m_mul:
                mult = int(m_mul.group(1))
                if mult < 2 or hp_num != 1 or dh != 0:
                    return None
                hp_num = mult
                continue
            m_add = add_re.fullmatch(s)
            if m_add:
                stat, raw_val = m_add.group(1), m_add.group(2)
                if raw_val.startswith("core.values."):
                    key_v = raw_val.removeprefix("core.values.")
                    val = self.values.get(key_v)
                    if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
                        return None
                else:
                    val = int(raw_val)
                    if val <= 0:
                        return None
                if stat == "hp":
                    dh += val
                elif stat == "atk":
                    da += val
                elif stat == "def":
                    dd += val
                elif stat == "mdef":
                    dw += val
                continue
            return None
        if hp_num == 1 and dh == 0 and da == 0 and dd == 0 and dw == 0:
            return None
        t_name = str(item.get("name") or tile_id)
        spec = (tile_id, t_name, hp_num, 1, dh, da, dd, dw)
        existing = self.tool_slot_by_id.get(tile_id)
        if existing is not None:
            if self.tool_defs[existing] != spec:
                _reject("unsupported_item", where, f"conflicting tool definition for {tile_id!r}")
            return existing
        slot = len(self.tool_defs)
        self.tool_defs.append(spec)
        self.tool_slot_by_id[tile_id] = slot
        return slot

    def _parse_add_point_common_event(self):
        raw_ev = self.common.get("加点事件")
        if raw_ev is None:
            return None
        acts = _actions(raw_ev, "events.js commonEvent.加点事件", self.common)
        if len(acts) != 1 or acts[0].get("type") != "choices" or acts[0].get("timeout"):
            return None
        raw_choices = _array(acts[0].get("choices"), "events.js commonEvent.加点事件")
        if not raw_choices:
            return None
        parsed_opts = []
        for raw_opt in raw_choices:
            opt = _object(raw_opt, "events.js commonEvent.加点事件")
            if opt.get("need") or opt.get("_disabled") or opt.get("condition") not in (None, "", "true", True):
                return None
            sub = _actions(opt.get("action"), "events.js commonEvent.加点事件", self.common)
            if not sub:
                return None
            dh = da = dd = dw = 0
            for sa in sub:
                if sa.get("type") not in ("setValue", "addValue"):
                    return None
                op = "+=" if sa.get("type") == "addValue" else sa.get("operator")
                nm = sa.get("name")
                if op != "+=" or nm not in ("status:hp", "status:atk", "status:def", "status:mdef"):
                    return None
                vs = _strip_parens(re.sub(r"\s+", "", str(sa.get("value", ""))))
                if vs == "flag:arg1":
                    mult = 1
                else:
                    m_arg = re.fullmatch(r"(\d+)\*flag:arg1|flag:arg1\*(\d+)", vs)
                    if not m_arg:
                        return None
                    mult = int(m_arg.group(1) or m_arg.group(2))
                if nm == "status:hp":
                    dh += mult
                elif nm == "status:atk":
                    da += mult
                elif nm == "status:def":
                    dd += mult
                elif nm == "status:mdef":
                    dw += mult
            parsed_opts.append((dh, da, dd, dw))
        return tuple(parsed_opts)

    def _record_tile_dir_restrictions(self, at, tile, where):
        fn, x, y = at
        c_out = tile.get("cannotOut")
        c_in = tile.get("cannotIn")
        out_dirs = _parse_dir_list(c_out, f"{where} cannotOut") if c_out else ()
        in_dirs = _parse_dir_list(c_in, f"{where} cannotIn") if c_in else ()
        if not out_dirs and not in_dirs:
            return
        self.one_way_cells.add(at)
        for d in out_dirs:
            dx, dy = _DIR_DELTA[d]
            self.blocked_moves.add((at, (fn, x + dx, y + dy)))
        # In mota-js v2.6, cannotIn lists forbidden movement directions directly (e.g. arrowRight has cannotOut=['up','down','left'] & cannotIn=['left']);
        # in mota-js v2.7+, cannotIn is compared against turnDirection(':back', direction) (e.g. arrowRight has cannotIn=['right']).
        direct_in = (
            self.cannot_in_direct
            if self.cannot_in_direct is not None
            else self.is_legacy_v26
        )
        for d in in_dirs:
            if direct_in:
                dx, dy = _DIR_DELTA[d]
                self.blocked_moves.add(((fn, x - dx, y - dy), at))
            else:
                bdx, bdy = _DIR_DELTA[d]
                self.blocked_moves.add(((fn, x + bdx, y + bdy), at))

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

    def _scan_auto_events(self, auto_ev, floor_num, bounds, where):
        if not auto_ev:
            return
        if not isinstance(auto_ev, dict):
            _reject("dynamic_event", where, "directional movement, auto, or parallel events")
        for coord_key, pages in auto_ev.items():
            if pages is None:
                continue
            if not isinstance(pages, dict):
                _reject("dynamic_event", where, "directional movement, auto, or parallel events")
            active_pages = [p for p in pages.values() if p is not None]
            if not active_pages:
                continue
            if not isinstance(coord_key, str) or "," not in coord_key:
                _reject("dynamic_event", where, "directional movement, auto, or parallel events")
            parts = coord_key.split(",")
            if len(parts) != 2 or not all(re.fullmatch(r"\s*-?\d+\s*", p) for p in parts):
                _reject("dynamic_event", where, "directional movement, auto, or parallel events")
            ax, ay = int(parts[0]), int(parts[1])
            if (ax, ay) not in bounds:
                _reject("dynamic_event", where, "directional movement, auto, or parallel events")
            for page in active_pages:
                compiled_ae = compile_auto_event_page(
                    page, ax, ay, floor_num, bounds, self.common, f"{where} autoEvent ({ax},{ay})"
                )
                if compiled_ae is None:
                    _reject("dynamic_event", where, "directional movement, auto, or parallel events")
                if page.get("currentFloor") and compiled_ae["door_pos"][0] != floor_num:
                    _reject("dynamic_event", where, "directional movement, auto, or parallel events")
                if compiled_ae["kind"] == "flag_threshold":
                    self.pending_auto_gates.append((
                        compiled_ae["flag"], compiled_ae["threshold"], compiled_ae["door_pos"]
                    ))
                elif compiled_ae["kind"] == "enemy_stat_scale":
                    self.ui_flags_set.update(compiled_ae.get("ui_flags", ()))
                    self.pending_enemy_stat_scales.append(compiled_ae)
                else:
                    self.pending_clear_gates.append(compiled_ae)

    def _scan_floor(self, floor_id, floor):
        where = f"floors/{floor_id}.js"
        _executables(floor, where)
        if floor.get("parallelDo"):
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
        floor_num = self.floor_numbers[floor_id]
        self._scan_auto_events(floor.get("autoEvent"), floor_num, bounds, where)
        for (x, y), dirs_raw in self._coordinate_table(floor, "cannotMove", bounds, where).items():
            at_cm = (floor_num, x, y)
            cm_dirs = _parse_dir_list(dirs_raw, f"{where} ({x},{y}) cannotMove")
            if cm_dirs:
                self.one_way_cells.add(at_cm)
                for d in cm_dirs:
                    dx, dy = _DIR_DELTA[d]
                    self.blocked_moves.add((at_cm, (floor_num, x + dx, y + dy)))
        for (x, y), dirs_raw in self._coordinate_table(floor, "cannotMoveIn", bounds, where).items():
            at_cmi = (floor_num, x, y)
            cmi_dirs = _parse_dir_list(dirs_raw, f"{where} ({x},{y}) cannotMoveIn")
            if cmi_dirs:
                self.one_way_cells.add(at_cmi)
                for back_d in cmi_dirs:
                    bdx, bdy = _DIR_DELTA[back_d]
                    self.blocked_moves.add(((floor_num, x + bdx, y + bdy), at_cmi))
        for layer in ("bgmap", "fgmap"):
            raw_layer = floor.get(layer)
            if not raw_layer:
                continue
            rows_layer = _array(raw_layer, f"{where} {layer}")
            if len(rows_layer) != height or any(not isinstance(r, list) or len(r) != width for r in rows_layer):
                _reject("parse_error", where, f"{layer} dimensions do not match grid")
            for ly, lrow in enumerate(rows_layer):
                for lx, lnum in enumerate(lrow):
                    lk = str(_number(lnum, f"{where} {layer} ({lx},{ly})"))
                    if lk == "0":
                        continue
                    ltile = self.tiles.get(lk)
                    if not isinstance(ltile, dict):
                        continue
                    _executables(ltile, f"{where} {layer} ({lx},{ly})")
                    ltid = str(ltile.get("id") or "")
                    ltrig = ltile.get("trigger")
                    if layer == "fgmap" and ltile.get("script"):
                        repulse_eid = _parse_fg_repulse_script(ltile.get("script"), ltid)
                        if repulse_eid is None:
                            _reject("unsupported_tile", f"{where} {layer} ({lx},{ly})", f"unsupported fgmap script on {ltid!r}")
                        self.fg_repulse_cells.setdefault(repulse_eid, set()).add((floor_num, lx, ly))
                    # In mota-js, bgmap/fgmap are purely visual layers (drawBg/drawFg)
                    # and never execute tile-level `script`; only `map` layer blocks do
                    # (except verified fgmap repulse triggers handled above).
                    if ltrig not in (None, "null") or ltile.get("cannotMove") or ltile.get("cannotMoveIn"):
                        _reject("unsupported_tile", f"{where} {layer} ({lx},{ly})", f"active {layer} tile {ltid!r}")
                    if ltile.get("cannotOut") or ltile.get("cannotIn"):
                        self._record_tile_dir_restrictions((floor_num, lx, ly), ltile, f"{where} {layer} ({lx},{ly})")
        for (x, y), action in self._coordinate_table(floor, "beforeBattle", bounds, where).items():
            self._effect(action, f"{where} ({x},{y}) beforeBattle")
        tables = {key: self._coordinate_table(floor, key, bounds, where)
                  for key in ("events", "changeFloor", "afterBattle", "afterOpenDoor", "afterGetItem")}
        raw_ratio = floor.get("ratio")
        if raw_ratio is None:
            raw_ratio = floor.get("item_ratio", 1)
        ratio = _number(raw_ratio, f"{where} ratio", 0)
        floor_num = self.floor_numbers[floor_id]
        self.floor_ratios[floor_num] = ratio
        self.floor_dims[floor_num] = (width, height)
        self.can_fly_floor[floor_num] = (bool(floor.get("canFlyFrom")), floor.get("canFlyTo") is not False)
        for y, row in enumerate(rows):
            for x, tile in enumerate(row):
                at = (floor_num, x, y)
                loc = f"{where} ({x},{y})"
                entries = {key: table.get((x, y)) for key, table in tables.items()}
                self._scan_cell(at, tile, entries, ratio, loc)
        self.report["playable_maps"] += 1

    def _scan_cell(self, at, number, entries, ratio, where):
        if at in self.initial_hidden_cells:
            self.cells.add(at)
            return
        tile_key = str(_number(number, where))
        if tile_key == "0":
            raw_tile = self.tiles.get(tile_key, {})
        elif tile_key == "17" and tile_key not in self.tiles:
            # Built-in mota-js engine constant (libs/maps.js initBlock): id 17 = airwall
            raw_tile = {"cls": "terrains", "id": "airwall", "noPass": True}
        else:
            raw_tile = self.tiles.get(tile_key)
        tile = _object(raw_tile, where)
        tile_id = tile.get("id", "")
        cls = tile.get("cls", "")
        if not isinstance(tile_id, str) or not isinstance(cls, str):
            _reject("parse_error", where, "invalid map tile ID or class")
        _executables(tile, where)
        has_bad_script = bool(tile.get("script")) and not (
            tile_id == "lavaNet" and _is_noop_lavanet_script(tile.get("script"))
        )
        has_dir_lock = bool(tile.get("cannotOut") or tile.get("cannotIn"))
        if has_bad_script or tile.get("cannotMove") or tile.get("cannotMoveIn"):
            _reject("dynamic_event", where, f"script or movement restriction on tile {tile_id!r}")
        tile_ev_handled = False
        one_way_secret_wall = False
        if tile.get("event"):
            if entries["events"] is None and self._try_tile_event_pickup(
                at, tile_id, tile, ratio, tile["event"], where
            ):
                tile_ev_handled = True
            elif entries["events"] is None:
                owsw = compile_one_way_secret_wall_tile(tile, self.floor_id_by_num[at[0]], at)
                if owsw is None:
                    _reject("dynamic_event", where, f"script or movement restriction on tile {tile_id!r}")
                d = owsw["dir"]
                dx, dy = _DIR_DELTA[d]
                self._add_event(at, "talk", None, str(tile.get("name") or "单向暗墙"))
                self.event_dests[at] = (at[0], at[1] + dx, at[2] + dy)
                for d2, (dx2, dy2) in _DIR_DELTA.items():
                    if d2 != d:
                        self.blocked_moves.add(((at[0], at[1] - dx2, at[2] - dy2), at))
                self.one_way_cells.add(at)
                one_way_secret_wall = True
                tile_ev_handled = True
            else:
                _reject("dynamic_event", where, f"script or movement restriction on tile {tile_id!r}")

        walkable = tile_key == "0" or (not tile["noPass"] if tile.get("noPass") is not None
                                      else tile.get("canPass", cls == "items"))
        trigger = tile.get("trigger")
        raw = entries["events"]
        cell_disabled = False
        if isinstance(raw, dict):
            extra = set(raw) - {"data", "trigger", "enable", "noPass", "animate", "opacity", "filter", "displayDamage"}
            if extra or raw.get("trigger") not in (None, "action"):
                _reject("dynamic_event", where, f"unsupported tile event override {sorted(extra)!r}")
            if raw.get("enable") is False:
                cell_disabled = True
            if raw.get("noPass") is not None:
                walkable = not raw["noPass"]
            trigger = raw.get("trigger") or trigger
            raw = raw.get("data")

        is_enemy = cls.startswith("enemy") or trigger == "battle"
        is_door = tile_id in _DOORS or trigger == "openDoor"
        is_item = cls == "items" or trigger == "getItem"
        portal_door_override = False
        if (
            entries["changeFloor"] is not None
            and raw is None
            and not is_enemy
            and not is_item
            and tile_id not in _DOORS
            and is_door
        ):
            is_door = False
            trigger = "changeFloor"
            portal_door_override = True
        if sum((is_enemy, is_door, is_item)) > 1:
            _reject("unsupported_tile", where, f"ambiguous tile {tile_id!r}")
        if is_item and raw is not None and trigger in (None, "action", "getItem"):
            if self._try_item_action_override(at, tile_id, raw, where):
                trigger = "getItem"
                raw = None

        passive_hidden = (
            raw is not None
            and not is_enemy
            and not is_door
            and not is_item
            and not cell_disabled
            and entries["changeFloor"] is None
            and self._try_passive_self_hide(raw, where)
        )
        npc_handled = False
        script_shop_handled = False
        keep_impassable = False
        boss_spawn_handled = False
        is_free_fake_wall = (
            is_door
            and tile_id in ("fakeWall", "fakeWall2")
            and raw is not None
            and not cell_disabled
            and entries["changeFloor"] is None
        )
        if (
            raw is None
            and not is_enemy
            and not is_door
            and not is_item
            and not cell_disabled
            and entries["changeFloor"] is None
            and trigger in self.plugin_system_events
        ):
            benign_ids = {k for k, v in self.items.items() if isinstance(v, dict) and v.get("cls") in ("constants", "tools") and is_benign_constant_item(v, self.common)} | {"book"}
            sys_ev = compile_system_event_common(
                self.plugin_system_events[trigger],
                self.common,
                self.floor_id_by_num[at[0]],
                at[1],
                at[2],
                benign_ids,
                where,
            )
            if sys_ev is not None:
                self.ui_flags_set.update(sys_ev["ui_flags"])
                self.ui_flag_patterns.update(sys_ev["ui_flag_patterns"])
                if sys_ev.get("choice_idx") is not None:
                    self.pct_stat_choices[at] = sys_ev["choice_idx"]
                if sys_ev["kind"] == "talk_hide":
                    self._add_event(at, "talk", None, str(tile.get("name") or trigger))
                elif sys_ev["kind"] == "trade":
                    trade_tools = []
                    extra_ok = True
                    for extra_iid, extra_qty in sys_ev.get("extra_items") or ():
                        sp_res = self._register_spatial_tool(where, extra_iid)
                        if sp_res is None or sp_res[0] != "spatial":
                            extra_ok = False
                            break
                        self.spatial_tool_items_count += sp_res[2] * extra_qty
                        trade_tools.append((sp_res[1], sp_res[2] * extra_qty))
                    if not extra_ok:
                        sys_ev = None
                    else:
                        trade_val = (
                            "gold",
                            sys_ev["cost"],
                            sys_ev["hp"],
                            sys_ev["atk"],
                            sys_ev["def"],
                            sys_ev["ward"],
                            sys_ev["keys"],
                        )
                        if trade_tools:
                            self.trade_tool_deltas[at] = tuple(trade_tools)
                        self._add_event(
                            at,
                            "trade",
                            trade_val,
                            str(tile.get("name") or trigger),
                        )
                if sys_ev is not None:
                    npc_handled = True
                    trigger = "action"
        if (
            is_enemy
            and raw is not None
            and not cell_disabled
            and entries["changeFloor"] is None
        ):
            if trigger == "action" and isinstance(raw, list) and not [a for a in raw if not isinstance(a, str)]:
                self.pending_cutscene_enemy_blockers[at] = where
                is_enemy = False
                keep_impassable = True
                npc_handled = True
            else:
                en_scr = compile_script_event(
                    raw, at, at[0], self.floor_numbers, self.tiles, where, init_flags=self.init_flag_values
                )
                if en_scr is not None and en_scr.get("kind") == "flag_gated_portal":
                    self.pending_flag_gated_portals.append((at, en_scr["flag"], en_scr["portal"], where))
                    self.ui_flag_patterns.update(en_scr.get("ui_flag_patterns", ()))
                    tile_ev_handled = True
        if (
            is_door
            and not is_free_fake_wall
            and raw is not None
            and not cell_disabled
            and entries["changeFloor"] is None
        ):
            door_scr = compile_script_event(
                raw, at, at[0], self.floor_numbers, self.tiles, where, init_flags=self.init_flag_values
            )
            if door_scr is not None and door_scr.get("kind") == "noop_dialogue":
                tile_ev_handled = True
            elif door_scr is not None and door_scr.get("kind") == "conditional_door_trap":
                self.pending_door_trap_prereqs.append((at, door_scr["guard_enemy"]))
                tile_ev_handled = True
                trigger = "openDoor"
        if (
            raw is not None
            and not is_enemy
            and (not is_door or is_free_fake_wall)
            and not is_item
            and not passive_hidden
            and not cell_disabled
            and entries["changeFloor"] is None
        ):
            ce_shop = compile_common_event_shop(raw, self.common, where, init_flags=self.init_flag_values)
            if ce_shop is not None:
                self.ui_flag_patterns.update(ce_shop["ui_flag_patterns"])
                self.ui_flags_set.update(ce_shop["param_flags"])
                self.ui_flags_set.update(ce_shop.get("ui_flags", ()))
                cflag = ce_shop["counter_flag"]
                if cflag is not None:
                    if cflag not in self.common_shop_counter_ids:
                        self.common_shop_counter_ids[cflag] = len(self.common_shop_counter_ids)
                    cid = self.common_shop_counter_ids[cflag]
                else:
                    cid = -1
                opts = tuple(
                    ShopOption(
                        label=o["label"],
                        cost=o["cost"],
                        hp=o["hp"],
                        hp_step=o["hp_step"],
                        attack=o["attack"],
                        defense=o["defense"],
                        ward=o["ward"],
                        keys=o["keys"],
                    )
                    for o in ce_shop["options"]
                )
                sid = f"script_shop_{self.next_custom_shop_id}"
                self.next_custom_shop_id += 1
                self.shops.append(ShopIR(
                    id=sid,
                    at=at,
                    name=str(tile.get("name") or sid),
                    currency=ce_shop["currency"],
                    pricing=ce_shop["pricing"],
                    counter_id=cid,
                    options=opts,
                    remote=False,
                ))
                if ce_shop["needs_fake_wall_open"]:
                    self.fake_wall_shop_cells.add(at)
                is_door = False
                walkable = False
                script_shop_handled = True
                npc_handled = True
            else:
                scr = compile_script_event(
                    raw, at, at[0], self.floor_numbers, self.tiles, where, init_flags=self.init_flag_values
                )
                if scr is not None:
                    sk = scr["kind"]
                    if sk == "noop_dialogue":
                        is_door = False
                        npc_handled = True
                    elif sk == "pure_dialogue_hide" and not is_enemy:
                        self._add_event(at, "talk", None, str(tile.get("name") or "剧情"))
                        is_door = False
                        npc_handled = True
                    elif sk == "fake_wall_item":
                        self._scan_item(at, scr["item_id"], ratio, where)
                        self.fake_wall_item_cells.add(at)
                        is_door = False
                        walkable = False
                        npc_handled = True
                    elif sk == "pct_stat":
                        an, ad = scr["atk_pct"]
                        dn, dd = scr["def_pct"]
                        self._add_event(at, "pct_stat", (an, ad, dn, dd), str(tile.get("name") or "商人祝福"))
                        self.pct_stat_choices[at] = scr["choice_idx"]
                        is_door = False
                        npc_handled = True
                    elif sk == "stat_reset_warp":
                        ss = scr["stat_sets"]
                        self._add_event(
                            at, "stat_reset",
                            (ss.get("hp"), ss.get("atk"), ss.get("def"), ss.get("mdef")),
                            str(tile.get("name") or "魔王剧情"),
                        )
                        self.event_dests[at] = scr["dest"]
                        for hpos in scr.get("hide_cells", ()):
                            self.remote_hide_targets.setdefault(hpos, []).append((at,))
                        self.ui_flags_set.update(scr["ui_flags"])
                        self.ui_flag_patterns.update(scr["ui_flag_patterns"])
                        if self.magic_immune_flag and self.magic_immune_flag in scr.get("flag_sets", {}):
                            mval = scr["flag_sets"][self.magic_immune_flag]
                            if mval in ("false", "0", "null"):
                                self.magic_immune_clear_cells.add(at)
                            elif mval in ("true", "1"):
                                self.magic_immune_set_cells.add(at)
                            self.ui_flags_set.discard(self.magic_immune_flag)
                        is_door = False
                        npc_handled = True
                    elif sk == "open_door_talk":
                        self._add_event(at, "talk", None, str(tile.get("name") or "小偷"))
                        self.pending_script_open_doors.append(
                            (at, scr["open_doors"], scr["show_cells"], scr.get("require_clear_tile"), where)
                        )
                        is_door = False
                        npc_handled = True
                    elif sk == "arena_trigger":
                        self._add_event(at, "talk", None, str(tile.get("name") or "机关触发"))
                        self.pending_arena_triggers.append((at, scr))
                        self.moved_away_enemies.update(scr["moved_from"])
                        is_door = False
                        npc_handled = True
                    elif sk == "flag_guarded_noop":
                        self.pending_flag_guarded_noops[at] = (scr["flag"], where)
                        is_door = False
                        npc_handled = True
                    elif sk == "wall_touch":
                        self._add_event(at, "talk", None, str(tile.get("name") or tile_id))
                        self.tile_touch_events_by_id.setdefault((at[0], tile_id), []).append(at)
                        keep_impassable = True
                        is_door = False
                        npc_handled = True
                    elif sk == "flag_gated_portal":
                        self.pending_flag_gated_portals.append((at, scr["flag"], scr["portal"], where))
                        self.ui_flag_patterns.update(scr.get("ui_flag_patterns", ()))
                        keep_impassable = True
                        is_door = False
                        npc_handled = True
                    elif sk == "flag_unlock_event":
                        self._add_event(at, "talk", None, str(tile.get("name") or "机关"))
                        self.flag_unlock_setters[scr["flag"]] = at
                        self.pending_flag_unlocks.append((at, scr))
                        keep_impassable = True
                        is_door = False
                        npc_handled = True
                    elif sk == "scripted_battle":
                        beid = scr["enemy_id"]
                        base_en = _object(self.enemies.get(beid), f"{where} enemy {beid}")
                        ov_en = dict(base_en)
                        ov_en.update(scr["overrides"])
                        legacy_v28 = self.functions_sha256 in _V28_FUNCTIONS_SHA256
                        legacy_v26 = self.is_legacy_v26
                        self.enemy_id_at[at] = beid
                        self.enemy_overrides_at[at] = (ov_en, f"{where} scripted {beid}")
                        self._add_event(
                            at, "monster",
                            _enemy(
                                ov_en, f"{where} scripted {beid}", self.flags, self.values,
                                legacy_v28=legacy_v28, legacy_v26=legacy_v26,
                                allow_add_point=bool(self.unit_point_choices),
                                special22_field=self.special22_field,
                            ),
                            ov_en.get("name") or beid,
                        )
                        for hpos in scr.get("hide_cells", ()):
                            self.remote_hide_targets.setdefault(hpos, []).append((at,))
                        is_door = False
                        npc_handled = True
                    elif sk == "battle_gauntlet":
                        self.pending_battle_gauntlets.append((at, scr, where))
                        is_door = False
                        npc_handled = True
                    elif sk == "conditional_spawn_enemy":
                        self.pending_cond_enemy_spawns.append((at, scr, where))
                        is_door = False
                        npc_handled = True
                    elif sk == "cutscene_hide":
                        self._add_event(at, "talk", None, str(tile.get("name") or "剧情"))
                        for hpos in scr.get("hide_cells", ()):
                            self.remote_hide_targets.setdefault(hpos, []).append((at,))
                        is_door = False
                        npc_handled = True
                    elif sk == "boss_spawn_talk":
                        beid = scr["enemy_id"]
                        base_en = _object(self.enemies.get(beid), f"{where} enemy {beid}")
                        ov_en = dict(base_en)
                        ov_en.update(scr["overrides"])
                        legacy_v28 = self.functions_sha256 in _V28_FUNCTIONS_SHA256
                        legacy_v26 = self.is_legacy_v26
                        self.enemy_id_at[at] = beid
                        self.enemy_overrides_at[at] = (ov_en, f"{where} boss {beid}")
                        self.ui_flags_set.update(scr.get("set_flags", {}).keys())
                        self._add_event(
                            at, "monster",
                            _enemy(
                                ov_en, f"{where} boss {beid}", self.flags, self.values,
                                legacy_v28=legacy_v28, legacy_v26=legacy_v26,
                                allow_add_point=bool(self.unit_point_choices),
                                special22_field=self.special22_field,
                            ),
                            ov_en.get("name") or beid,
                        )
                        if entries["afterBattle"] is not None:
                            ab_acts = _actions(entries["afterBattle"], f"{where} boss {beid}", self.common)
                            if not ov_en.get("afterBattle") and is_ranking_win_after_battle(ab_acts, init_flags=self.init_flag_values):
                                self.goals.add(at)
                            else:
                                ab_ending = self._effect_combined(
                                    entries["afterBattle"], ov_en.get("afterBattle"), f"{where} boss {beid}", at=at
                                )
                                if ab_ending:
                                    self.goals.add(at)
                        boss_spawn_handled = True
                        is_door = False
                        npc_handled = True
            if not npc_handled and not is_door:
                npc_handled = self._try_npc_or_plot_event(at, tile_id, tile, ratio, raw, where, walkable=walkable)
        if cell_disabled and raw and not (passive_hidden or npc_handled or tile_ev_handled):
            dis_scr = compile_script_event(
                raw, at, at[0], self.floor_numbers, self.tiles, where, init_flags=self.init_flag_values
            )
            if dis_scr is not None and dis_scr.get("kind") == "open_door_talk" and not is_enemy:
                self._add_event(at, "talk", None, str(tile.get("name") or "小偷"))
                self.pending_script_open_doors.append(
                    (at, dis_scr["open_doors"], dis_scr["show_cells"], dis_scr.get("require_clear_tile"), where)
                )
                is_door = False
                npc_handled = True
                event = None
            elif dis_scr is not None and dis_scr.get("kind") == "pure_dialogue_hide" and not is_enemy:
                self._add_event(at, "talk", None, str(tile.get("name") or "剧情"))
                is_door = False
                npc_handled = True
                event = None
            else:
                try:
                    event = self._effect(raw, where, ("win", "changeFloor", "openShop"))
                except UnsupportedTowerError:
                    self.disabled_uncompiled_events.add(at)
                    event = None
        else:
            event = (
                None
                if (passive_hidden or npc_handled or tile_ev_handled)
                else self._effect(raw, where, ("win", "changeFloor", "choices", "openShop"))
            )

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
            legacy_v28 = self.functions_sha256 in _V28_FUNCTIONS_SHA256
            legacy_v26 = self.is_legacy_v26
            if 15 in special_list and not self.hero_flags.get("no_zone") and not cell_disabled:
                raw_zone = enemy.get("value") if (legacy_v28 or legacy_v26) else enemy.get("zone")
                zone_dmg = _number(raw_zone or 0, f"{enemy_where} zone")
                zone_range = _number(enemy.get("range") or 1, f"{enemy_where} range", 1)
                zone_square = bool(enemy.get("zoneSquare"))
                if zone_dmg > 0:
                    self.zone_enemies.append((at, zone_range, zone_square, zone_dmg))
            if not cell_disabled:
                if 16 in special_list and not self.hero_flags.get("no_betweenAttack"):
                    self.pincer_enemies.append((at, tile_id))
                if 17 in special_list:
                    self.hatred_enemy_count += 1
                if 18 in special_list:
                    no_snipe = bool(self.hero_flags.get("no_snipe")) if legacy_v26 else bool(self.hero_flags.get("no_repulse"))
                    if not no_snipe:
                        if legacy_v28 or legacy_v26:
                            raw_snipe = enemy.get("value")
                            snipe_sq = (
                                bool(enemy.get("zoneSquare"))
                                if self.functions_sha256 in _V28_SNIPE_SQUARE_SHA256
                                else False
                            )
                        else:
                            raw_snipe = (
                                enemy.get("repulse")
                                if (self.functions_sha256 is not None or enemy.get("repulse") is not None)
                                else enemy.get("value")
                            )
                            snipe_sq = bool(enemy.get("zoneSquare"))
                        snipe_dmg = _number(raw_snipe or 0, f"{enemy_where} snipe")
                        if snipe_dmg < 0:
                            _reject("unsupported_enemy", enemy_where, "negative snipe damage")
                        self.snipe_enemies.append((at, snipe_dmg, snipe_sq))
                if 19 in special_list:
                    self.self_destruct_count += 1
            if not enemy.get("notBomb"):
                self.bombable_candidates.add(at)
            if self.flags.get("enableAddPoint") and enemy.get("point", 0):
                pt = _number(enemy.get("point"), f"{enemy_where} point", 1)
                if not self.unit_point_choices:
                    _reject("unsupported_enemy", enemy_where, "battle triggers an attribute point event")
                self.battle_choices[at] = tuple(
                    (dh * pt, da * pt, dd * pt, dw * pt)
                    for dh, da, dd, dw in self.unit_point_choices
                )
            self.enemy_id_at[at] = tile_id
            self.enemy_overrides_at[at] = (enemy, enemy_where)
            self._add_event(
                at, "monster",
                _enemy(
                    enemy, enemy_where, self.flags, self.values,
                    legacy_v28=legacy_v28,
                    legacy_v26=legacy_v26,
                    allow_add_point=bool(self.unit_point_choices),
                    special22_field=self.special22_field,
                ),
                enemy.get("name") or tile_id,
            )
        elif is_door:
            if walkable or event or trigger not in (None, "openDoor"):
                _reject("unsupported_door", where, f"nonstandard trigger or passability for {tile_id!r}")
            if tile_id in _DOORS:
                default = {_DOORS[tile_id]: 1}
            elif tile_id == "specialDoor":
                default = {"specialKey": 1}
            elif tile_id == "steelDoor":
                default = {} if self.flags.get("steelDoorWithoutKey") else {"steelKey": 1}
            else:
                default = {}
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
            if at in self.events:
                self.step_into_items.add(at)
        elif tile_id == "lavaNet" and trigger in (None, "null", "passNet"):
            if event:
                _reject("unsupported_tile", where, f"active event on {tile_id!r}")
            walkable = True
            self.lava_net_positions.add(at)
        elif tile_id == "ice" and not walkable and trigger in (None, "null") and not event:
            self.breakable_tiles["ice"].add(at)
        elif tile_id in ("poisonNet", "weakNet", "curseNet", "ice"):
            _reject("unsupported_tile", where, f"hazard {tile_id!r}")
        elif trigger not in (None, "null", "action", "changeFloor"):
            _reject("unsupported_tile", where, f"{tile_id!r} uses trigger {trigger!r}")
        else:
            if not walkable and not is_enemy and not is_door and not is_item and trigger in (None, "null") and not event:
                if tile_id == "lava":
                    self.breakable_tiles["lava"].add(at)
                if tile.get("canBreak"):
                    self.breakable_tiles["canBreak"].add(at)

        for key, applies in (("afterBattle", is_enemy), ("afterOpenDoor", is_door), ("afterGetItem", is_item)):
            if key == "afterOpenDoor" and applies and entries[key] and at in self.free_doors:
                aod_acts = _actions(entries[key], f"{where} afterOpenDoor", self.common)
                if len(aod_acts) == 1 and aod_acts[0].get("type") == "setBlock":
                    bnum = aod_acts[0].get("number")
                    blocs = aod_acts[0].get("loc")
                    if blocs is None or blocs == [[at[1], at[2]]] or blocs == [at[1], at[2]]:
                        btile_id = str(bnum)
                        if btile_id in self.tiles:
                            btile_id = str(self.tiles[btile_id].get("id") or btile_id)
                        self.free_doors.discard(at)
                        self._scan_item(at, btile_id, ratio, where)
                        self.fake_wall_item_cells.add(at)
                        continue
            if key == "afterGetItem" and applies and entries[key]:
                agi_acts = _actions(entries[key], f"{where} afterGetItem", self.common)
                if all(
                    a.get("type") in ("setValue", "addValue")
                    and isinstance(a.get("name"), str)
                    and a["name"].startswith("flag:")
                    and (a.get("operator") in (None, "=") if a.get("type") == "setValue" else False)
                    and str(a.get("value")).strip().lower() in ("true", "false", "0", "1")
                    for a in agi_acts
                ):
                    for a in agi_acts:
                        self.ui_flags_set.add(a["name"][5:])
                    continue
            if key == "afterBattle" and not applies and entries[key]:
                if boss_spawn_handled:
                    continue
                if not _actions(entries[key], f"{where} afterBattle", self.common):
                    continue
                self.pending_orphan_after_battles[at] = where
                continue
            if key != "afterBattle" or not applies:
                self._effect(entries[key], f"{where} {key}")

        is_stair_portal = (tile_id in ("upFloor", "downFloor") or portal_door_override) and (
            entries["changeFloor"] is not None
            or trigger == "changeFloor"
            or (event is not None and event.get("type") == "changeFloor")
        )
        if walkable or is_enemy or is_door or is_item or passive_hidden or is_stair_portal or (tile_ev_handled and not one_way_secret_wall) or (npc_handled and not script_shop_handled and not keep_impassable):
            self.cells.add(at)
        if tile_key != "0" and not (is_enemy or is_door or is_item or passive_hidden):
            self.snipe_static_blocks.add(at)
            if tile_id == "airwall":
                self.airwall_cells.add(at)
            self.fly_blocked_cells.add(at)
        if walkable and tile_key == "0":
            self.walkable_ground_cells.add(at)
        if cell_disabled:
            self.disabled_cells.add(at)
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
        if has_dir_lock:
            if not walkable or is_enemy or is_door or is_item or passive_hidden or npc_handled or tile_ev_handled or at in self.events:
                _reject("dynamic_event", where, f"script or movement restriction on tile {tile_id!r}")
            self._record_tile_dir_restrictions(at, tile, where)
        if walkable and not is_item and at in self.events and self.events[at].kind != "goal":
            if tile_ev_handled:
                self.step_into_items.add(at)
            else:
                self.step_into_triggers.add(at)
        if portal is not None:
            if at not in self.cells and at not in self.events and at not in self.free_doors and at not in self.special_doors:
                self.pending_blocked_portals[at] = _object(portal, where)
            elif at not in self.cells or at in self.events or at in self.free_doors or at in self.special_doors:
                _reject("unsupported_portal", where, "portal overlaps a blocker or interaction")
            else:
                self.portals[at] = _object(portal, where)
        elif trigger == "changeFloor":
            _reject("unsupported_portal", where, "missing changeFloor destination")

    def _count_named(self, category, name):
        self.report[f"{category}_total"] += 1
        counts = self.report[f"{category}_by_name"]
        counts[name] = counts.get(name, 0) + 1

    def _add_event(self, at, kind, value, name):
        self.next_event_id += 1
        self.events[at] = EventIR(self.next_event_id, at, kind, value, str(name), str(name))

    def _parse_open_door_action(self, act, floor_num, where, *, default_at=None):
        if act.get("type") != "openDoor" or act.get("needKey"):
            return None
        if act.get("loc") is None and act.get("floorId") is None and default_at is not None:
            return default_at
        target_fid = _normalize_floor_target(act.get("floorId"), floor_num, self.floor_id_by_num)
        if target_fid is None or target_fid not in self.floor_numbers:
            return None
        return self._position(target_fid, act.get("loc"), where)

    def _resolve_locs(self, act, floor_num, where):
        target_fid = _normalize_floor_target(act.get("floorId"), floor_num, self.floor_id_by_num)
        if target_fid is None or target_fid not in self.floor_numbers:
            _reject("unsupported_floor", where, f"unknown target floor {act.get('floorId')!r}")
        raw_locs = act.get("loc")
        if isinstance(raw_locs, list) and raw_locs and isinstance(raw_locs[0], int):
            raw_locs = [raw_locs]
        elif not isinstance(raw_locs, list):
            _reject("parse_error", where, f"invalid loc list {raw_locs!r}")
        return [self._position(target_fid, coord, where) for coord in raw_locs]

    def _collect_func_mutations_and_items(self, actions, at, where):
        added_items = []
        mutations = []
        for act in actions:
            if act.get("type") != "function":
                continue
            stmts = _parse_js_func_stmts(act.get("function"))
            if stmts is None:
                return None, None
            for st in stmts:
                if st[0] == "addItem":
                    added_items.append((st[1], st[2]))
                elif st[0] == "setEnemy":
                    mutations.append((st[1], st[2], _parse_enemy_override_value(st[2], st[3], where)))
        return added_items, mutations

    def _is_ui_win_sequence(self, acts, where):
        has_win = False
        for act in acts:
            k = act.get("type")
            if k == "win":
                has_win = True
            elif k in ("setCurtain", "hideStatusBar"):
                continue
            elif k == "confirm":
                for branch_key in ("yes", "no"):
                    if any(a.get("type") not in _UI_ACTIONS and a.get("type") != "setCurtain"
                           for a in _actions(act.get(branch_key), where, self.common)):
                        return False
            elif k == "if":
                cond = _strip_parens(re.sub(r"\s+", "", str(act.get("condition", ""))))
                if not re.fullmatch(r"flag:[\w$]+", cond):
                    return False
                self.flags_read.add(cond[5:])
                if not self._is_ui_win_sequence(_actions(act.get("true"), where, self.common), where):
                    return False
                if not self._is_ui_win_sequence(_actions(act.get("false"), where, self.common), where):
                    return False
                has_win = True
            elif k == "while":
                t_acts = _actions(act.get("data"), where, self.common)
                if not t_acts or len(t_acts) != 1 or t_acts[0].get("type") != "choices":
                    return False
            else:
                return False
        return has_win

    def _effect_combined(self, first, second, where, *, at=None):
        actions = _actions(first, where, self.common) + _actions(second, where, self.common)
        if not actions:
            return False
        if len(actions) == 1 and actions[0].get("type") == "win":
            return True
        if at is not None and len(actions) == 2 and actions[0].get("type") in ("setValue", "addValue") and actions[1].get("type") == "win":
            act0 = actions[0]
            op0 = "+=" if act0.get("type") == "addValue" else act0.get("operator")
            v0 = _strip_parens(re.sub(r"\s+", "", str(act0.get("value", ""))))
            m_wb = re.fullmatch(r"item:lifeWand\*(\d+)|(\d+)\*item:lifeWand", v0)
            if act0.get("name") == "status:hp" and op0 == "+=" and m_wb:
                self.win_wand_bonus_at[at] = int(m_wb.group(1) or m_wb.group(2))
                return True
        if at is not None:
            if len(actions) == 1 and actions[0].get("type") == "changeFloor":
                self.pending_after_battle_portals[at] = _object(actions[0], where)
                self.after_battle_side_effects.add(at)
                return False
            if len(actions) == 1 and actions[0].get("type") == "openDoor":
                gate_pos = self._parse_open_door_action(actions[0], at[0], where)
                if gate_pos is not None:
                    self.sentry_gates.setdefault((None, 1, gate_pos), []).append(at)
                    self.after_battle_side_effects.add(at)
                    return False
            if len(actions) == 1 and actions[0].get("type") in ("setValue", "addValue"):
                inc = actions[0]
                inc_name = inc.get("name")
                inc_op = "+=" if inc.get("type") == "addValue" else inc.get("operator")
                if (
                    isinstance(inc_name, str)
                    and inc_name.startswith("flag:")
                    and inc_op == "+="
                    and str(inc.get("value")).strip() == "1"
                ):
                    self.flag_unit_increments.setdefault(inc_name[5:], []).append(at)
                    self.after_battle_side_effects.add(at)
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
                    cond = _strip_parens(str(branch.get("condition", "")))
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
                            self.after_battle_side_effects.add(at)
                            return False
            mutations = []
            has_win = False
            bypassed_cond_win = False
            post_portals = []
            post_hides = []
            all_parsed = True
            for act in actions:
                k = act.get("type")
                if k == "function":
                    added_items, fn_muts = self._collect_func_mutations_and_items([act], at, where)
                    if added_items or fn_muts is None:
                        all_parsed = False
                        break
                    mutations.extend(fn_muts)
                elif k == "win":
                    has_win = True
                elif k == "confirm":
                    if any(
                        a.get("type") not in _UI_ACTIONS and a.get("type") != "setCurtain"
                        for branch_key in ("yes", "no")
                        for a in _actions(act.get(branch_key), where, self.common)
                    ):
                        all_parsed = False
                        break
                elif k == "if":
                    cond = _strip_parens(re.sub(r"\s+", "", str(act.get("condition", ""))))
                    m_zero = re.fullmatch(r"flag:([\w$]+)==0", cond)
                    m_flag = re.fullmatch(r"flag:([\w$]+)", cond)
                    if m_zero and self.hero_flags.get(m_zero.group(1), 0) == 0 and not act.get("false"):
                        t_acts = _actions(act.get("true"), where, self.common)
                        if self._is_ui_win_sequence(t_acts, where):
                            self.flags_read.add(m_zero.group(1))
                            if self.keep_post_win:
                                self.bypassed_win_flags.append((at, m_zero.group(1)))
                                bypassed_cond_win = True
                            else:
                                has_win = True
                            continue
                    if self._is_ui_win_sequence([act], where):
                        has_win = True
                        continue
                    if m_flag and not self.hero_flags.get(m_flag.group(1)) and not act.get("false"):
                        # Unreachable timed-challenge branch when flag starts false.
                        self.flags_read.add(m_flag.group(1))
                        continue
                    all_parsed = False
                    break
                elif k == "setBlock" and act.get("number") in ("upFloor", "downFloor"):
                    post_portals.extend(self._resolve_locs(act, at[0], where))
                elif k == "hide" and act.get("loc"):
                    post_hides.extend(self._resolve_locs(act, at[0], where))
                else:
                    all_parsed = False
                    break
            if (post_portals or post_hides) and not (has_win or bypassed_cond_win):
                all_parsed = False
            if all_parsed and (mutations or has_win or bypassed_cond_win):
                if bypassed_cond_win and not has_win:
                    for pos in post_portals:
                        self.remote_show_targets.setdefault(pos, []).append((at,))
                    for pos in post_hides:
                        self.remote_hide_targets.setdefault(pos, []).append((at,))
                else:
                    for pos in post_portals:
                        self.post_win_portals.add(pos)
                if mutations:
                    self.mutation_sources[at] = mutations
                if not has_win:
                    self.after_battle_side_effects.add(at)
                return has_win
        if at is not None:
            if is_ranking_win_after_battle(actions, init_flags=self.init_flag_values):
                return True
            ab_scr = compile_after_battle_script(
                actions, at[0], self.floor_numbers, where, init_flags=self.init_flag_values
            )
            if ab_scr is not None:
                self.pending_after_battle_scripts.append((at, ab_scr, where))
                self.after_battle_side_effects.add(at)
                return False
        _reject("dynamic_event", where, f"unsupported afterBattle actions {[act.get('type') for act in actions]!r}")

    def _finalize_script_events(self):
        # 0. Apply floor firstArrive show cells (unhiding initially disabled tiles on arrival)
        for spos in self.first_arrive_show_cells:
            self.disabled_cells.discard(spos)

        # 0b. Process battle gauntlets (e.g. MT40 (6,7)) before removing moved_away_enemies
        gated_portal_positions = {p[0] for p in self.pending_flag_gated_portals}
        for gpos, scr, gwhere in self.pending_battle_gauntlets:
            legacy_v28 = self.functions_sha256 in _V28_FUNCTIONS_SHA256
            legacy_v26 = self.is_legacy_v26
            enemy_tuples = []
            for epos in scr["enemy_coords"]:
                ev = self.events.get(epos)
                if ev is None or ev.kind != "monster" or epos not in self.enemy_id_at:
                    _reject("dynamic_event", gwhere, f"gauntlet enemy missing at {epos}")
                eid = self.enemy_id_at[epos]
                if eid in scr["special_override"]:
                    base_en = _object(self.enemies.get(eid), f"{gwhere} gauntlet {eid}")
                    ov_en = dict(base_en)
                    ov_en["special"] = scr["special_override"][eid]
                    etup = _enemy(
                        ov_en, f"{gwhere} gauntlet {eid}", self.flags, self.values,
                        legacy_v28=legacy_v28, legacy_v26=legacy_v26,
                        allow_add_point=bool(self.unit_point_choices),
                        special22_field=self.special22_field,
                    )
                else:
                    etup = ev.value
                enemy_tuples.append(etup)
            was_walkable_g = gpos in self.cells
            for epos in scr["enemy_coords"]:
                self.events.pop(epos, None)
                self.enemy_id_at.pop(epos, None)
                self.enemy_overrides_at.pop(epos, None)
                self.bombable_candidates.discard(epos)
                if epos != gpos:
                    self._add_cell_prereq(epos, gpos)
            self._add_event(gpos, "gauntlet", tuple(enemy_tuples), "连战事件")
            self.cells.add(gpos)
            if was_walkable_g:
                self.step_into_triggers.add(gpos)
            for fk, fv in scr.get("set_flags", {}).items():
                if fv:
                    self.flag_unlock_setters[fk] = gpos
            for spos, bnum in scr["spawn_blocks"].items():
                btile = self.tiles.get(str(bnum))
                btid = str(btile.get("id") if isinstance(btile, dict) else bnum)
                if btid in ("upFloor", "downFloor") and spos in gated_portal_positions:
                    continue
                fratio = self.floor_ratios.get(spos[0], 1)
                self._scan_item(spos, btid, fratio, f"{gwhere} gauntlet spawn {spos}")
                self.cells.add(spos)
                if spos in self.events:
                    self._add_event_prereq(spos, gpos)
                    self.deferred_spawn_events.add(spos)
            for spos in scr["show_cells"]:
                self.remote_show_targets.setdefault(spos, []).append((gpos,))

        # 1. Remove outer enemies vacated by arena_trigger moves
        for mpos in self.moved_away_enemies:
            self.events.pop(mpos, None)
            self.enemy_id_at.pop(mpos, None)
            self.enemy_overrides_at.pop(mpos, None)
            self.bombable_candidates.discard(mpos)

        # 2. Process arena triggers (spawned enemies, opened/closed doors, cleared airwalls)
        arena_closed_by_door = {}  # door_pos -> trig_pos
        arena_overwritten_with_flags = {}  # pos -> set of flags set by the arena trigger
        for trig_pos, scr in self.pending_arena_triggers:
            trig_flags_on = {fk for fk, fv in scr.get("set_flags", {}).items() if fv}
            for spos in scr["spawned_blocks"]:
                arena_overwritten_with_flags.setdefault(spos, set()).update(trig_flags_on)
            for cpos in scr["cleared_cells"]:
                self.cells.add(cpos)
                self.airwall_cells.discard(cpos)
                self.snipe_static_blocks.discard(cpos)
                self.fly_blocked_cells.discard(cpos)
            for dpos in scr["opened_doors"]:
                self.special_doors.discard(dpos)
                self.free_doors.discard(dpos)
                self.cells.add(dpos)
                self._add_cell_prereq(dpos, trig_pos)
            for dpos in scr["closed_doors"]:
                arena_closed_by_door[dpos] = trig_pos
            for spos, bnum in scr["spawned_blocks"].items():
                btile = self.tiles.get(str(bnum))
                btid = str(btile.get("id") if isinstance(btile, dict) else bnum)
                if btid in self.enemies:
                    enemy = _object(self.enemies[btid], f"arena spawn {btid}")
                    legacy_v28 = self.functions_sha256 in _V28_FUNCTIONS_SHA256
                    legacy_v26 = self.is_legacy_v26
                    self.enemy_id_at[spos] = btid
                    self.enemy_overrides_at[spos] = (enemy, f"arena spawn {btid}")
                    self.events.pop(spos, None)
                    self._add_event(
                        spos, "monster",
                        _enemy(
                            enemy, f"arena spawn {btid}", self.flags, self.values,
                            legacy_v28=legacy_v28, legacy_v26=legacy_v26,
                            allow_add_point=bool(self.unit_point_choices),
                            special22_field=self.special22_field,
                        ),
                        enemy.get("name") or btid,
                    )
                    self.cells.add(spos)
                    self._add_event_prereq(spos, trig_pos)
                    self.deferred_spawn_events.add(spos)
                    fid = self.floor_id_by_num[spos[0]]
                    fl_ab = self.floors[fid].get("afterBattle") or {}
                    ab_raw = fl_ab.get(f"{spos[1]},{spos[2]}")
                    if ab_raw:
                        ab_scr = compile_after_battle_script(
                            _actions(ab_raw, f"floors/{fid}.js ({spos[1]},{spos[2]}) afterBattle", self.common),
                            spos[0], self.floor_numbers, f"floors/{fid}.js ({spos[1]},{spos[2]}) afterBattle",
                            init_flags=self.init_flag_values,
                        )
                        if ab_scr is None:
                            _reject("dynamic_event", f"floors/{fid}.js ({spos[1]},{spos[2]})", "unsupported spawned boss afterBattle")
                        self.pending_after_battle_scripts.append((spos, ab_scr, f"floors/{fid}.js ({spos[1]},{spos[2]})"))
                        self.after_battle_side_effects.add(spos)

        # 2b. Process conditional enemy spawns (e.g. MT41 (10,2))
        for cpos, scr, cwhere in self.pending_cond_enemy_spawns:
            req_flag = scr["req_flag"]
            setters = [
                epos for epos, ab_s, _ in self.pending_after_battle_scripts
                if ab_s.get("set_flags", {}).get(req_flag) == 1
            ]
            if len(setters) != 1:
                _reject("dynamic_event", cwhere, f"conditional spawn flag {req_flag!r} needs unique setter, found {len(setters)}")
            setter_pos = setters[0]
            bnum = scr["block_num"]
            btile = self.tiles.get(str(bnum))
            btid = str(btile.get("id") if isinstance(btile, dict) else bnum)
            if btid not in self.enemies:
                _reject("dynamic_event", cwhere, f"conditional spawn non-enemy {btid!r}")
            enemy = _object(self.enemies[btid], f"{cwhere} spawn {btid}")
            legacy_v28 = self.functions_sha256 in _V28_FUNCTIONS_SHA256
            legacy_v26 = self.is_legacy_v26
            self.enemy_id_at[cpos] = btid
            self.enemy_overrides_at[cpos] = (enemy, f"{cwhere} spawn {btid}")
            self.events.pop(cpos, None)
            self._add_event(
                cpos, "monster",
                _enemy(
                    enemy, f"{cwhere} spawn {btid}", self.flags, self.values,
                    legacy_v28=legacy_v28, legacy_v26=legacy_v26,
                    allow_add_point=bool(self.unit_point_choices),
                    special22_field=self.special22_field,
                ),
                enemy.get("name") or btid,
            )
            self.cells.add(cpos)
            self._add_event_prereq(cpos, setter_pos)
            self.deferred_spawn_events.add(cpos)
            fid = self.floor_id_by_num[cpos[0]]
            fl_ab = self.floors[fid].get("afterBattle") or {}
            ab_raw = fl_ab.get(f"{cpos[1]},{cpos[2]}")
            if ab_raw:
                ab_scr = compile_after_battle_script(
                    _actions(ab_raw, f"floors/{fid}.js ({cpos[1]},{cpos[2]}) afterBattle", self.common),
                    cpos[0], self.floor_numbers, f"floors/{fid}.js ({cpos[1]},{cpos[2]}) afterBattle",
                    init_flags=self.init_flag_values,
                )
                if ab_scr is None:
                    _reject("dynamic_event", f"floors/{fid}.js ({cpos[1]},{cpos[2]})", "unsupported spawned enemy afterBattle")
                self.pending_after_battle_scripts.append((cpos, ab_scr, f"floors/{fid}.js ({cpos[1]},{cpos[2]})"))
                self.after_battle_side_effects.add(cpos)

        # 2c. Process flag-unlock events (e.g. MT26 (6,6)) & flag-gated portals (MT24 (6,2), MT40 (6,1))
        for upos, scr in self.pending_flag_unlocks:
            for cpos in scr["clear_cells"]:
                self.cells.add(cpos)
                self._add_cell_prereq(cpos, upos)
            for spos in scr["show_cells"]:
                self.remote_show_targets.setdefault(spos, []).append((upos,))
        for ppos, pflag, pdict, pwhere in self.pending_flag_gated_portals:
            if pflag not in self.flag_unlock_setters:
                _reject("dynamic_event", pwhere, f"unmatched flag-gated portal {pflag!r}")
            setter_pos = self.flag_unlock_setters[pflag]
            self.cells.add(ppos)
            self.portals[ppos] = _object(pdict, pwhere)
            self._add_cell_prereq(ppos, setter_pos)

        # Verify every flag_guarded_noop and orphan afterBattle was overwritten by an arena trigger
        for fg_pos, (fg_flag, fg_where) in self.pending_flag_guarded_noops.items():
            if fg_flag not in arena_overwritten_with_flags.get(fg_pos, ()):
                _reject("dynamic_event", fg_where, f"unverified flag-guarded fallback on {fg_flag!r}")
        for ab_pos, ab_where in self.pending_orphan_after_battles.items():
            if ab_pos not in self.enemy_id_at:
                _reject("dynamic_event", ab_where, "orphan afterBattle on non-enemy cell")
        for cb_pos, cb_where in self.pending_cutscene_enemy_blockers.items():
            if cb_pos not in self.remote_hide_targets:
                _reject("unsupported_enemy", cb_where, "nonstandard action-only enemy not cleared by cutscene")

        # 3. Process thief/NPC openDoor + show scripts
        for trig_pos, open_doors, show_cells, req_clear_tile, trig_where in self.pending_script_open_doors:
            if req_clear_tile is not None:
                touch_list = self.tile_touch_events_by_id.get(req_clear_tile)
                if not touch_list:
                    _reject("dynamic_event", trig_where, f"unmatched searchBlock tile {req_clear_tile!r}")
                for wpos in touch_list:
                    self._add_event_prereq(trig_pos, wpos)
            for dpos in open_doors:
                self.special_doors.discard(dpos)
                self.free_doors.discard(dpos)
                if dpos in self.events and self.events[dpos].kind == "door":
                    self.events.pop(dpos, None)
                self.cells.add(dpos)
                self._add_cell_prereq(dpos, trig_pos)
            for spos in show_cells:
                self.remote_show_targets.setdefault(spos, []).append((trig_pos,))

        # 4. Process afterBattle scripts (guard gates, loot spawns, show/hide, arena unlock)
        for enemy_pos, ab_scr, where in self.pending_after_battle_scripts:
            for flag_name, thr, doors in ab_scr["inc_gates"]:
                for dpos in doors:
                    if dpos in self.events and self.events[dpos].kind == "door":
                        self.events.pop(dpos, None)
                    self.free_doors.discard(dpos)
                    self.special_doors.add(dpos)
                    self.sentry_gates.setdefault((flag_name, thr, dpos), []).append(enemy_pos)
        sentry_gate_positions = {pos for _, _, pos in self.sentry_gates}
        for enemy_pos, ab_scr, where in self.pending_after_battle_scripts:
            for dpos in ab_scr["open_doors"]:
                if dpos in arena_closed_by_door:
                    trig_pos = arena_closed_by_door.pop(dpos)
                    if dpos in sentry_gate_positions:
                        self.cells.add(dpos)
                        self.temp_cell_locks[dpos] = (trig_pos, enemy_pos)
                    elif dpos in self.special_doors:
                        self.special_doors.discard(dpos)
                        self.cells.add(dpos)
                        self._add_cell_prereq(dpos, enemy_pos)
                    else:
                        self.cells.add(dpos)
                        self.temp_cell_locks[dpos] = (trig_pos, enemy_pos)
                elif dpos in sentry_gate_positions:
                    # Redundant safety openDoor on a gate already opened by its sentry kill counter
                    continue
                else:
                    self.special_doors.discard(dpos)
                    self.free_doors.discard(dpos)
                    if dpos in self.events and self.events[dpos].kind == "door":
                        self.events.pop(dpos, None)
                    self.cells.add(dpos)
                    self._add_cell_prereq(dpos, enemy_pos)
            close_set = set(ab_scr.get("close_doors", ()))
            for cpos in close_set:
                self.cells.add(cpos)
                self.temp_cell_locks[cpos] = (enemy_pos, None)
            show_set = set(ab_scr["show_cells"])
            for cpos in ab_scr.get("clear_blocks", ()):
                if cpos not in show_set and cpos not in close_set:
                    _reject("dynamic_event", where, f"unsupported afterBattle setBlock(0) at {cpos}")
            hide_set = set(ab_scr["hide_cells"])
            for hpos in hide_set:
                if hpos in self.events and self.events[hpos].kind == "door" and hpos in show_set:
                    continue
                if hpos in self.events and self.events[hpos].kind == "monster":
                    if hpos != enemy_pos:
                        prev_fb = self.event_forbid_prereqs.get(hpos, ())
                        if enemy_pos not in prev_fb:
                            self.event_forbid_prereqs[hpos] = (*prev_fb, enemy_pos)
                    continue
                self.events.pop(hpos, None)
                self.special_doors.discard(hpos)
                self.free_doors.discard(hpos)
                self.cells.add(hpos)
                self._add_cell_prereq(hpos, enemy_pos)
            for spos in ab_scr["show_cells"]:
                if spos in self.events and self.events[spos].kind == "door" and spos not in self.disabled_cells:
                    continue
                self.remote_show_targets.setdefault(spos, []).append((enemy_pos,))
            for spos, bnum in ab_scr["spawn_blocks"].items():
                btile = self.tiles.get(str(bnum))
                if not isinstance(btile, dict):
                    btile = next(
                        (t for t in self.tiles.values() if isinstance(t, dict) and t.get("id") == str(bnum)),
                        None,
                    )
                btid = str(btile.get("id") if isinstance(btile, dict) else bnum)
                if (
                    isinstance(btile, dict)
                    and btile.get("cls") in ("terrains", "animates", "autotile")
                    and btile.get("noPass") is not False
                    and not btile.get("canPass")
                    and not btile.get("trigger")
                    and not btile.get("event")
                ):
                    if spos in self.cells or spos in self.events:
                        self.temp_cell_locks[spos] = (enemy_pos, None)
                    continue
                if spos in self.events:
                    prev_ev = self.events[spos]
                    if (
                        (
                            spos in self.cells
                            and prev_ev.kind in ("talk", "item", "hp", "stat", "key", "gold", "tool")
                            and self._is_transitive_event_prereq(spos, enemy_pos)
                        )
                        or (prev_ev.kind == "monster" and spos != enemy_pos and spos in hide_set)
                    ):
                        saved_events = dict(self.events)
                        self.events.pop(spos)
                        fratio = self.floor_ratios.get(spos[0], 1)
                        self._scan_item(spos, btid, fratio, f"{where} spawn {spos}")
                        spawned_ev = self.events.pop(spos, None)
                        self.events = saved_events
                        if spawned_ev is not None:
                            self.cells.add(spos)
                            self.phased_spawn_events.append((spawned_ev, (enemy_pos,)))
                            if spos in self.remote_show_targets:
                                rem_rg = [g for g in self.remote_show_targets[spos] if g != (enemy_pos,)]
                                if rem_rg:
                                    self.remote_show_targets[spos] = rem_rg
                                else:
                                    self.remote_show_targets.pop(spos, None)
                            continue
                    self.temp_cell_locks[spos] = (enemy_pos, None)
                    continue
                fratio = self.floor_ratios.get(spos[0], 1)
                self._scan_item(spos, btid, fratio, f"{where} spawn {spos}")
                self.cells.add(spos)
                if spos in self.events:
                    self._add_event_prereq(spos, enemy_pos)
                    self.deferred_spawn_events.add(spos)

        # 5. Process clear-cells autoEvent gates (e.g. MT10, MT14, MT33, MT34, MT39)
        for cg in self.pending_clear_gates:
            req_events = [cpos for cpos in cg["req_clear_cells"] if cpos in self.events]
            for dpos in cg.get("door_positions", ()):
                if dpos in arena_closed_by_door:
                    trig_pos = arena_closed_by_door.pop(dpos)
                    self.cells.add(dpos)
                    self.temp_cell_locks[dpos] = (trig_pos, tuple(req_events) if req_events else None)
                else:
                    self.special_doors.discard(dpos)
                    self.free_doors.discard(dpos)
                    self.cells.add(dpos)
                    for rpos in req_events:
                        self._add_cell_prereq(dpos, rpos)
            for spos, bnum in cg.get("spawn_blocks", ()):
                was_walkable = spos in self.cells
                if spos in self.events and self.events[spos].kind == "door" and spos in cg.get("door_positions", ()):
                    self.events.pop(spos, None)
                btile = self.tiles.get(str(bnum))
                btid = str(btile.get("id") if isinstance(btile, dict) else bnum)
                fratio = self.floor_ratios.get(spos[0], 1)
                self._scan_item(spos, btid, fratio, f"autoEvent spawn {spos}")
                self.cells.add(spos)
                if not was_walkable and req_events:
                    for rpos in req_events:
                        self._add_cell_prereq(spos, rpos)
                if spos in self.events:
                    for rpos in req_events:
                        self._add_event_prereq(spos, rpos)
                    self.deferred_spawn_events.add(spos)
                    forbid_evs = [
                        fp for fp in cg.get("forbid_clear_cells", ())
                        if fp in self.events and fp != spos
                    ]
                    if forbid_evs:
                        self.event_forbid_prereqs[spos] = tuple(forbid_evs)

        # 5b. Process conditional door trap prereqs (e.g. MT43 (8,1))
        for dpos, gpos in self.pending_door_trap_prereqs:
            if gpos not in self.events:
                _reject("dynamic_event", "floors", f"conditional door trap guard {gpos} missing")
            self._add_event_prereq(dpos, gpos)

        # 5c. Process enemy stat-scale autoEvents (e.g. MT49 seal weakening redKing // 10)
        for esc in self.pending_enemy_stat_scales:
            fnum = esc["door_pos"][0]
            target_eid = esc["enemy_id"]
            targets = [
                epos for epos, eid in self.enemy_id_at.items()
                if epos[0] == fnum and eid == target_eid and epos in self.events
            ]
            if not targets:
                _reject("dynamic_event", "floors", f"enemy_stat_scale target {target_eid!r} missing on floor {fnum}")
            req_events = tuple(p for p in esc["req_clear_cells"] if p in self.events)
            forbid_events = tuple(p for p in esc["forbid_clear_cells"] if p in self.events)
            legacy_v28 = self.functions_sha256 in _V28_FUNCTIONS_SHA256
            legacy_v26 = self.is_legacy_v26
            for epos in targets:
                base_en, ewhere = self.enemy_overrides_at[epos]
                weak_en = dict(base_en)
                for fld, div in esc["divisors"].items():
                    weak_en[fld] = int(weak_en.get(fld, 0)) // div
                weak_tup = _enemy(
                    weak_en, f"{ewhere} scaled", self.flags, self.values,
                    legacy_v28=legacy_v28, legacy_v26=legacy_v26,
                    allow_add_point=bool(self.unit_point_choices),
                    special22_field=self.special22_field,
                )
                self.conditional_enemy_mutations.setdefault(epos, []).append(
                    (req_events, forbid_events, weak_tup)
                )

        for dpos, trig_pos in arena_closed_by_door.items():
            if dpos not in self.special_doors:
                self.cells.add(dpos)
                self.temp_cell_locks[dpos] = (trig_pos, None)

    def _finalize_sentry_gates(self):
        if self.pending_auto_gates or self.flag_unit_increments:
            auto_flags = {fname for fname, _, _ in self.pending_auto_gates}
            orphan_flags = set(self.flag_unit_increments) - auto_flags
            if orphan_flags:
                _reject("dynamic_event", "floors", f"unsupported afterBattle flag increment {sorted(orphan_flags)[0]!r}")
            if auto_flags & (self.flags_read | self.branch_switch_flags | set(self.branch_flag_transitions)):
                _reject("dynamic_event", "floors", "autoEvent sentry flag is referenced elsewhere")
            for flag_name, threshold, gate_pos in self.pending_auto_gates:
                sentries = self.flag_unit_increments.get(flag_name, ())
                key = (flag_name, threshold, gate_pos)
                if key in self.sentry_gates or not sentries:
                    _reject("unsupported_door", "floors", "specialDoor sentry count or flag state mismatch")
                self.sentry_gates[key] = list(sentries)
        if not self.sentry_gates and not self.special_doors:
            return
        gate_positions = [pos for _, _, pos in self.sentry_gates]
        # Permanently sealed specialDoors with no matching sentry gate or openDoor event
        # (e.g. MT48 (8,8) sealed barrier bypassed via spatial tools) remain impassable walls.
        unreferenced_special = self.special_doors - set(gate_positions)
        for spos in list(unreferenced_special):
            self.special_doors.discard(spos)
            self.cells.discard(spos)
        if not self.sentry_gates and not self.special_doors:
            return
        if len(gate_positions) != len(set(gate_positions)) or self.special_doors != set(gate_positions):
            _reject("unsupported_door", "floors", "specialDoor requires a unique matching sentry gate")
        for (flag_name, threshold, _), sentries in self.sentry_gates.items():
            if len(sentries) != threshold or (flag_name is not None and self.hero_flags.get(flag_name, 0) != 0):
                _reject("unsupported_door", "floors", "specialDoor sentry count or flag state mismatch")
        if len(self.sentry_gates) == 1:
            (_, _, gate_pos), sentries = next(iter(self.sentry_gates.items()))
            self.gate_at = gate_pos
            self.cells.add(gate_pos)
            self.sentry_events = frozenset((pos[0], self.events[pos].id) for pos in sentries)
        else:
            for (_, _, gate_pos), sentries in self.sentry_gates.items():
                self.special_doors.discard(gate_pos)
                self.cells.add(gate_pos)
                for pos in sentries:
                    self._add_cell_prereq(gate_pos, pos)

    def _add_event_prereq(self, target_pos, req_pos):
        cur = list(self.event_prereqs.get(target_pos, ()))
        if req_pos not in cur:
            cur.append(req_pos)
        self.event_prereqs[target_pos] = tuple(cur)

    def _is_transitive_event_prereq(self, src_pos, dst_pos):
        if src_pos == dst_pos:
            return False

        def _direct_prereqs(pos):
            res = list(self.event_prereqs.get(pos, ()))
            if pos in self.disabled_cells:
                rg = self.remote_show_targets.get(pos)
                if rg and len(rg) == 1:
                    res.extend(rg[0])
            return res

        stack = _direct_prereqs(dst_pos)
        seen = set(stack)
        while stack:
            cur = stack.pop()
            if cur == src_pos:
                return True
            for nxt in _direct_prereqs(cur):
                if nxt not in seen:
                    seen.add(nxt)
                    stack.append(nxt)
        return False

    def _add_cell_prereq(self, target_pos, req_pos):
        cur = list(self.cell_prereqs.get(target_pos, ()))
        if req_pos not in cur:
            cur.append(req_pos)
        self.cell_prereqs[target_pos] = tuple(cur)

    def _finalize_invincibles(self):
        if not self.invincible_enemies or self.has_initial_cross:
            return
        if len(self.cross_positions) != 1:
            _reject("unsupported_enemy", "floors", "invincible enemy requires a unique cross item")
        cross_pos = self.cross_positions[0]
        for pos in self.invincible_enemies:
            self._add_event_prereq(pos, cross_pos)

    def _finalize_s2_mechanics(self):
        if self.fg_repulse_cells:
            zone_by_pos = {pos: (zr, zsq, zdmg) for pos, zr, zsq, zdmg in self.zone_enemies}
            promoted_repulse = set()
            existing_snipes = {pos for pos, _, _ in self.snipe_enemies}
            for target_eid, raw_triggers in sorted(self.fg_repulse_cells.items()):
                walkable_triggers = raw_triggers & self.cells
                if not walkable_triggers:
                    continue
                matched_enemies = set()
                covered_triggers = set()
                for at, eid in self.enemy_id_at.items():
                    if eid != target_eid or at in self.disabled_cells:
                        continue
                    fn, mx, my = at
                    adj_t = [
                        (fn, mx + dx, my + dy)
                        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1))
                        if (fn, mx + dx, my + dy) in walkable_triggers
                    ]
                    if adj_t:
                        matched_enemies.add(at)
                        covered_triggers.update(adj_t)
                uncovered = walkable_triggers - covered_triggers
                if uncovered:
                    _reject(
                        "unsupported_tile",
                        sorted(uncovered)[0],
                        f"fgmap repulse trigger without adjacent {target_eid!r}",
                    )
                for at in sorted(matched_enemies):
                    if at in existing_snipes:
                        continue
                    if at in zone_by_pos:
                        zr, zsq, zdmg = zone_by_pos[at]
                        if zr != 1 or zsq:
                            _reject(
                                "unsupported_enemy",
                                at,
                                f"fgmap repulse enemy {target_eid!r} has non-orthogonal/non-unit zone",
                            )
                        self.snipe_enemies.append((at, zdmg, False))
                    else:
                        self.snipe_enemies.append((at, 0, False))
                    promoted_repulse.add(at)
                    existing_snipes.add(at)
            if promoted_repulse:
                self.zone_enemies = [z for z in self.zone_enemies if z[0] not in promoted_repulse]

        lava_dmg = 0 if self.has_initial_amulet else _number(self.values.get("lavaDamage", 100), "data.js values.lavaDamage")
        if lava_dmg > 0 and self.lava_net_positions and (
            ("shoes" if self.is_legacy_v26 else "amulet") in self.item_positions
        ):
            _reject("unsupported_item", "floors", "mid-game 'amulet' pickup with active lavaNet")

        zone_sources = {pos for pos, _, _, _ in self.zone_enemies}
        if zone_sources:
            if zone_sources & (set(self.remote_show_targets) | set(self.remote_hide_targets)):
                _reject("unsupported_enemy", "floors", "remote show/hide on special 15 zone enemy")
            if zone_sources & set(self.enemy_mutations):
                _reject("unsupported_enemy", "floors", "dynamic mutation on special 15 zone enemy")

        hazards = {}
        if lava_dmg > 0:
            for pos in self.lava_net_positions:
                if pos in self.cells:
                    hazards[pos] = [lava_dmg, []]
        if not self.hero_flags.get("no_zone"):
            for src_at, z_range, z_square, z_dmg in self.zone_enemies:
                ev = self.events.get(src_at)
                if ev is None or ev.kind != "monster":
                    continue
                fn, mx, my = src_at
                w, h = self.floor_dims[fn]
                for dx in range(-z_range, z_range + 1):
                    for dy in range(-z_range, z_range + 1):
                        if dx == 0 and dy == 0:
                            continue
                        if not z_square and abs(dx) + abs(dy) > z_range:
                            continue
                        nx, ny = mx + dx, my + dy
                        if 0 <= nx < w and 0 <= ny < h:
                            cpos = (fn, nx, ny)
                            if cpos in self.cells:
                                entry = hazards.setdefault(cpos, [0, []])
                                entry[1].append((src_at, z_dmg))
        self.cell_hazards = {
            pos: (base_d, tuple(z_list))
            for pos, (base_d, z_list) in hazards.items()
            if base_d > 0 or z_list
        }

        snipe_sources = {pos for pos, _, _ in self.snipe_enemies}
        if snipe_sources:
            if snipe_sources & (set(self.remote_show_targets) | set(self.remote_hide_targets)):
                _reject("unsupported_enemy", "floors", "remote show/hide on special 18 snipe enemy")
            if snipe_sources & set(self.enemy_mutations):
                _reject("unsupported_enemy", "floors", "dynamic mutation on special 18 snipe enemy")
            if snipe_sources & (set(self.event_dests) | self.goals):
                _reject("unsupported_enemy", "floors", "special 18 snipe enemy cannot be a terminal boss or warp trigger")
            self.snipe_enemies = [
                (pos, dmg, sq)
                for pos, dmg, sq in self.snipe_enemies
                if pos in self.events and self.events[pos].kind == "monster"
            ]
            self.snipe_static_blocks -= set(self.remote_hide_targets)

        pincer_sources = {pos for pos, _ in self.pincer_enemies}
        if pincer_sources:
            if pincer_sources & (set(self.remote_show_targets) | set(self.remote_hide_targets)):
                _reject("unsupported_enemy", "floors", "remote show/hide on special 16 pincer enemy")
            if pincer_sources & set(self.enemy_mutations):
                _reject("unsupported_enemy", "floors", "dynamic mutation on special 16 pincer enemy")
            if pincer_sources & snipe_sources:
                _reject("unsupported_enemy", "floors", "combined special 16 pincer and special 18 snipe enemy")
            pincer_by_at = {
                pos: tid
                for pos, tid in self.pincer_enemies
                if pos in self.events and self.events[pos].kind == "monster"
            }
            p_cells = {}
            for cpos in sorted(self.cells):
                fn, cx, cy = cpos
                pairs = []
                left, right = (fn, cx - 1, cy), (fn, cx + 1, cy)
                if left in pincer_by_at and right in pincer_by_at and pincer_by_at[left] == pincer_by_at[right]:
                    pairs.append((left, right))
                top, bot = (fn, cx, cy - 1), (fn, cx, cy + 1)
                if top in pincer_by_at and bot in pincer_by_at and pincer_by_at[top] == pincer_by_at[bot]:
                    pairs.append((top, bot))
                if pairs:
                    p_cells[cpos] = tuple(pairs)
            self.pincer_cells = p_cells

        self.hatred_step = _number(self.values.get("hatred", 0), "data.js values.hatred")
        self.init_hatred = _number(self.hero_flags.get("hatred", 0), "data.js hero.flags.hatred")
        if self.hatred_step < 0 or self.init_hatred < 0:
            _reject("unsupported_value", "data.js", "negative hatred value")
        self.hatred_halve = bool(self.flags.get("hatredDecrease")) if self.is_legacy_v26 else True

        if (
            (self.cell_hazards or self.pincer_cells or self.snipe_enemies)
            and self.flags.get("disableShopOnDamage")
            and any(sh.remote for sh in self.shops)
        ):
            _reject("nonstandard_gimmick", "data.js flags", "disableShopOnDamage with active hazards")

        has_bombs = self.init_bombs > 0 or self.bomb_items_count > 0
        if has_bombs and not (self.bomb_spec is not None and self.bomb_spec.run_after_battle):
            bad_bomb_after = (self.bombable_candidates & self.after_battle_side_effects) - self.goals
            if bad_bomb_after:
                _reject("unsupported_enemy", sorted(bad_bomb_after)[0], "bombable enemy has afterBattle side effects")

    def _pre_win_reachable_floors(self):
        init_fid = self.first.get("floorId")
        if not init_fid or init_fid not in self.floors:
            return set(self.floors)
        post_by_floor = {
            self.floor_id_by_num[fnum]: (x, y)
            for fnum, x, y in self.post_win_portals
            if fnum in self.floor_id_by_num
        }
        seen = {init_fid}
        queue = [init_fid]
        while queue:
            fid = queue.pop()
            floor = self.floors[fid]
            fnum = self.floor_numbers[fid]
            skip_coord = f"{post_by_floor[fid][0]},{post_by_floor[fid][1]}" if fid in post_by_floor else None
            portals_here = []
            for k, v in (floor.get("changeFloor") or {}).items():
                if k != skip_coord and isinstance(v, dict):
                    portals_here.append(v)
            for k, ev in (floor.get("events") or {}).items():
                if k == skip_coord:
                    continue
                data = ev.get("data") if isinstance(ev, dict) else ev
                if isinstance(data, list):
                    for act in data:
                        if isinstance(act, dict) and act.get("type") == "changeFloor":
                            portals_here.append(act)
            for p in portals_here:
                tfid = _normalize_floor_target(p.get("floorId"), fnum, self.floor_id_by_num)
                if tfid in self.floors and tfid not in seen:
                    seen.add(tfid)
                    queue.append(tfid)
        return seen

    def _check_fly_portal_symmetry(self):
        for src, dst in self.portals.items():
            if self.portals.get(dst) == src:
                continue
            src_from, src_to = self.can_fly_floor.get(src[0], (True, True))
            dst_from, dst_to = self.can_fly_floor.get(dst[0], (True, True))
            if (not src_from and not src_to) or (not dst_from and not dst_to):
                continue
            if not src_to:
                # Cannot fly back to src, so one-way src -> dst gains no fly-return edge
                continue
            if not dst_to and any(s2[0] == dst[0] for s2 in self.portals):
                # Cannot fly into dst, and dst has an outgoing stair/portal (pass-through floor)
                continue
            if not src_to and not dst_to:
                adj_on_dst = [
                    dst2
                    for src2, dst2 in self.portals.items()
                    if src2[0] == dst[0] and abs(dst[1] - src2[1]) + abs(dst[2] - src2[2]) <= 1
                ]
                has_return_to_src = any(
                    src2[0] == dst[0] and dst2[0] == src[0]
                    for src2, dst2 in self.portals.items()
                )
                if adj_on_dst and has_return_to_src:
                    continue
            matched = any(
                src2[0] == dst[0]
                and dst2[0] == src[0]
                and abs(src[1] - dst2[1]) + abs(src[2] - dst2[2]) <= 1
                and abs(dst[1] - src2[1]) + abs(dst[2] - src2[2]) <= 1
                for src2, dst2 in self.portals.items()
            )
            if not matched:
                return False
        return True

    def _finalize_fly_return_edges(self):
        """Synthesize authentic core.flyTo return edges when fly tool is available.

        For each floor ``f`` with ``canFlyFrom=True``, finds its nearest strictly
        dominating predecessor ``prev_f`` (guaranteed already visited in engine
        ``__visited__``) with ``canFlyTo=True``. Any legal departure cell on ``f``
        that cannot statically walk unobstructed to a portal returning to ``prev_f``
        gets a ``fly``-gated edge ``dep -> landing(prev_f)``, keeping graph size O(F).
        """
        from collections import deque

        req_pos = None
        if not self.has_initial_fly:
            if not self.fly_positions:
                return
            req_pos = self.fly_positions[0]

        start_f = self.initial.at[0]
        adj = {}
        for src, dst in self.portals.items():
            if src[0] != dst[0]:
                adj.setdefault(src[0], set()).add(dst[0])
        for src, dst in self.event_dests.items():
            if src[0] != dst[0]:
                adj.setdefault(src[0], set()).add(dst[0])
        floor_nums = sorted(self.floor_id_by_num)
        for st_def in self.spatial_tool_defs:
            st_kind = getattr(st_def, "kind", "")
            if st_kind == "up_fly":
                for fn in floor_nums:
                    if (fn + 1) in self.floor_id_by_num:
                        adj.setdefault(fn, set()).add(fn + 1)
            elif st_kind == "down_fly":
                for fn in floor_nums:
                    if (fn - 1) in self.floor_id_by_num:
                        adj.setdefault(fn, set()).add(fn - 1)

        reach = {start_f}
        q = deque([start_f])
        while q:
            u = q.popleft()
            for v in adj.get(u, ()):
                if v not in reach:
                    reach.add(v)
                    q.append(v)

        preds = {f: set() for f in reach}
        for u in reach:
            for v in adj.get(u, ()):
                if v in reach:
                    preds[v].add(u)

        dom = {f: ({start_f} if f == start_f else set(reach)) for f in reach}
        changed = True
        while changed:
            changed = False
            for f in reach:
                if f == start_f:
                    continue
                if preds[f]:
                    inter = set.intersection(*(dom[p] for p in preds[f]))
                else:
                    inter = set()
                nd = inter | {f}
                if nd != dom[f]:
                    dom[f] = nd
                    changed = True

        fly_near_stair = bool(self.flags.get("flyNearStair"))
        sp_base = len(self.tool_defs)
        bypass_slots = {
            sp_base + idx
            for idx, st_def in enumerate(self.spatial_tool_defs)
            if hasattr(st_def, "mode") or hasattr(st_def, "distance")
        }
        min_bypass_floor = None
        if bypass_slots:
            init_tools = getattr(self.initial, "tools", ()) or ()
            if any(sl < len(init_tools) and int(init_tools[sl]) > 0 for sl in bypass_slots):
                min_bypass_floor = start_f
            else:
                for pos_ev, ev_obj in self.events.items():
                    if (
                        ev_obj.kind == "tool"
                        and isinstance(ev_obj.value, tuple)
                        and len(ev_obj.value) >= 1
                        and int(ev_obj.value[0]) in bypass_slots
                    ):
                        if min_bypass_floor is None or pos_ev[0] < min_bypass_floor:
                            min_bypass_floor = pos_ev[0]
                    elif ev_obj.kind == "trade" and pos_ev in self.trade_tool_deltas:
                        if any(int(sl) in bypass_slots and int(dq) > 0 for sl, dq in self.trade_tool_deltas[pos_ev]):
                            if min_bypass_floor is None or pos_ev[0] < min_bypass_floor:
                                min_bypass_floor = pos_ev[0]
        edges = []
        seen_edges = set()
        for dst_floor in sorted(reach):
            dst_from, _ = self.can_fly_floor.get(dst_floor, (True, True))
            if not dst_from:
                continue
            dom_cands = [
                p for p in dom[dst_floor]
                if p != dst_floor and self.can_fly_floor.get(p, (True, True))[1]
            ]
            if not dom_cands:
                continue
            src_floor = max(dom_cands, key=lambda p: (len(dom[p]), -abs(dst_floor - p)))
            src_fid = self.floor_id_by_num.get(src_floor)
            dst_fid = self.floor_id_by_num.get(dst_floor)
            if not src_fid or not dst_fid:
                continue
            src_fl = self.floors.get(src_fid) or {}
            dst_fl = self.floors.get(dst_fid) or {}
            stair_key = "downFloor" if dst_floor <= src_floor else "upFloor"
            raw_loc = src_fl.get(stair_key)
            if not (isinstance(raw_loc, (list, tuple)) and len(raw_loc) == 2):
                continue
            landing = (src_floor, int(raw_loc[0]), int(raw_loc[1]))
            if landing not in self.cells or landing in self.portals or landing in self.events:
                continue

            temp_lock_cells = {pos for pos, _, _ in self.temp_cell_locks}
            use_strict_free = (min_bypass_floor is not None and dst_floor >= min_bypass_floor)
            free_cells = {
                c for c in self.cells
                if c[0] == dst_floor
                and c not in self.portals
                and c not in self.events
                and c not in self.cell_prereqs
                and c not in temp_lock_cells
                and c != self.gate_at
            }
            ret_walk_cells = (
                free_cells
                if use_strict_free
                else {
                    c for c in self.cells
                    if c[0] == dst_floor
                    and c not in self.portals
                    and not (c in self.events and self.events[c].kind == "breakable")
                }
            )
            valid_dep_cells = {
                c for c in self.cells
                if c[0] == dst_floor and c not in self.portals and c not in self.events
            }
            ret_portals = {
                s for s, d in self.portals.items()
                if s[0] == dst_floor and d[0] == src_floor
            }
            can_walk_ret = set()
            if ret_portals:
                bq = deque()
                for rp in ret_portals:
                    for dx, dy in ((0, -1), (1, 0), (0, 1), (-1, 0)):
                        nb = (dst_floor, rp[1] + dx, rp[2] + dy)
                        if (
                            nb in ret_walk_cells
                            and nb not in can_walk_ret
                            and (nb, rp) not in self.blocked_moves
                        ):
                            can_walk_ret.add(nb)
                            bq.append(nb)
                while bq:
                    cur = bq.popleft()
                    for dx, dy in ((0, -1), (1, 0), (0, 1), (-1, 0)):
                        nb = (dst_floor, cur[1] + dx, cur[2] + dy)
                        if (
                            nb in ret_walk_cells
                            and nb not in can_walk_ret
                            and (nb, cur) not in self.blocked_moves
                        ):
                            can_walk_ret.add(nb)
                            bq.append(nb)

            dep_cells = []
            if fly_near_stair:
                stair_cells = []
                for y, row in enumerate(dst_fl.get("map") or ()):
                    for x, v in enumerate(row):
                        t = self.tiles.get(str(v))
                        if isinstance(t, dict) and t.get("id") in ("upFloor", "downFloor"):
                            stair_cells.append((dst_floor, x, y))
                # Also include deferred/spawned upFloor/downFloor portals adjacent to floor stair landings
                stair_landings = set()
                for sk in ("upFloor", "downFloor"):
                    sl = dst_fl.get(sk)
                    if isinstance(sl, (list, tuple)) and len(sl) == 2:
                        stair_landings.add((dst_floor, int(sl[0]), int(sl[1])))
                for ps, pd in self.portals.items():
                    if ps[0] != dst_floor or pd[0] == dst_floor or ps in stair_cells:
                        continue
                    if any(
                        (dst_floor, ps[1] + dx, ps[2] + dy) in stair_landings
                        for dx, dy in ((0, -1), (1, 0), (0, 1), (-1, 0))
                    ):
                        stair_cells.append(ps)
                for sc in stair_cells:
                    for dx, dy in ((0, -1), (1, 0), (0, 1), (-1, 0)):
                        cand = (dst_floor, sc[1] + dx, sc[2] + dy)
                        if (
                            cand in valid_dep_cells
                            and cand not in can_walk_ret
                            and cand not in dep_cells
                        ):
                            dep_cells.append(cand)
            else:
                rem = sorted(free_cells - can_walk_ret)
                seen_comp = set()
                for start_c in rem:
                    if start_c in seen_comp:
                        continue
                    dep_cells.append(start_c)
                    cq = deque([start_c])
                    seen_comp.add(start_c)
                    while cq:
                        cur = cq.popleft()
                        for dx, dy in ((0, -1), (1, 0), (0, 1), (-1, 0)):
                            nb = (dst_floor, cur[1] + dx, cur[2] + dy)
                            if nb in free_cells and nb not in seen_comp and (cur, nb) not in self.blocked_moves:
                                seen_comp.add(nb)
                                cq.append(nb)
            for dep in dep_cells:
                ekey = (dep, landing, req_pos)
                if ekey not in seen_edges:
                    seen_edges.add(ekey)
                    edges.append(ekey)

        # Upward visited-gated fly_edges: for floors reachable across barriers/gaps
        # where walking upward unobstructed from the nearest canFlyFrom dominating
        # predecessor is impossible, synthesize fly_edges gated by
        # has_fly AND (done & floor_visited_witness_mask[hi_floor]) != 0.
        # Any completed event on any floor dominated by hi_floor mathematically
        # guarantees __visited__[hi_floor] == True in authentic mota-js.
        floor_ev_positions = {}
        for pos_ev in self.events:
            floor_ev_positions.setdefault(pos_ev[0], []).append(pos_ev)

        def _floor_stair_cells(fl_num, fl_obj):
            sc_list = []
            for y, row in enumerate(fl_obj.get("map") or ()):
                for x, v in enumerate(row):
                    t = self.tiles.get(str(v))
                    if isinstance(t, dict) and t.get("id") in ("upFloor", "downFloor"):
                        sc_list.append((fl_num, x, y))
            st_landings = set()
            for sk in ("upFloor", "downFloor"):
                sl = fl_obj.get(sk)
                if isinstance(sl, (list, tuple)) and len(sl) == 2:
                    st_landings.add((fl_num, int(sl[0]), int(sl[1])))
            for ps, pd in self.portals.items():
                if ps[0] != fl_num or pd[0] == fl_num or ps in sc_list:
                    continue
                if any(
                    (fl_num, ps[1] + dx, ps[2] + dy) in st_landings
                    for dx, dy in ((0, -1), (1, 0), (0, 1), (-1, 0))
                ):
                    sc_list.append(ps)
            return sc_list

        temp_lock_cells_all = {pos for pos, _, _ in self.temp_cell_locks}
        for hi_floor in sorted(reach):
            _, hi_to = self.can_fly_floor.get(hi_floor, (True, True))
            if not hi_to:
                continue
            hi_fid = self.floor_id_by_num.get(hi_floor)
            if not hi_fid:
                continue
            hi_fl = self.floors.get(hi_fid) or {}
            witness = []
            for f_dom in sorted(reach):
                if hi_floor in dom[f_dom]:
                    witness.extend(floor_ev_positions.get(f_dom, ()))
            if not witness:
                continue
            witness_t = tuple(witness)
            dom_up_cands = [
                p for p in dom[hi_floor]
                if p < hi_floor
                and self.can_fly_floor.get(p, (True, True))[0]
                and self.can_fly_floor.get(p, (True, True))[1]
            ]
            if not dom_up_cands:
                continue
            lo_floor = max(dom_up_cands, key=lambda p: (len(dom[p]), -abs(hi_floor - p)))
            lo_fid = self.floor_id_by_num.get(lo_floor)
            if not lo_fid:
                continue
            lo_fl = self.floors.get(lo_fid) or {}
            raw_up_loc = hi_fl.get("flyPoint")
            if not (isinstance(raw_up_loc, (list, tuple)) and len(raw_up_loc) == 2):
                raw_up_loc = hi_fl.get("downFloor")
            if not (isinstance(raw_up_loc, (list, tuple)) and len(raw_up_loc) == 2):
                continue
            up_landing = (hi_floor, int(raw_up_loc[0]), int(raw_up_loc[1]))
            if up_landing not in self.cells or up_landing in self.portals or up_landing in self.events:
                continue

            use_strict_up = (min_bypass_floor is not None and hi_floor >= min_bypass_floor)
            lo_free_cells = {
                c for c in self.cells
                if c[0] == lo_floor
                and c not in self.portals
                and c not in self.events
                and c not in self.cell_prereqs
                and c not in temp_lock_cells_all
                and c != self.gate_at
            }
            up_walk_cells = (
                lo_free_cells
                if use_strict_up
                else {
                    c for c in self.cells
                    if c[0] == lo_floor
                    and c not in self.portals
                    and not (c in self.events and self.events[c].kind == "breakable")
                }
            )
            lo_valid_dep = {
                c for c in self.cells
                if c[0] == lo_floor and c not in self.portals and c not in self.events
            }
            up_portals = {
                s for s, d in self.portals.items()
                if s[0] == lo_floor and d[0] == hi_floor
            }
            can_walk_up = set()
            if up_portals:
                uq = deque()
                for up_p in up_portals:
                    for dx, dy in ((0, -1), (1, 0), (0, 1), (-1, 0)):
                        nb = (lo_floor, up_p[1] + dx, up_p[2] + dy)
                        if (
                            nb in up_walk_cells
                            and nb not in can_walk_up
                            and (nb, up_p) not in self.blocked_moves
                        ):
                            can_walk_up.add(nb)
                            uq.append(nb)
                while uq:
                    cur = uq.popleft()
                    for dx, dy in ((0, -1), (1, 0), (0, 1), (-1, 0)):
                        nb = (lo_floor, cur[1] + dx, cur[2] + dy)
                        if (
                            nb in up_walk_cells
                            and nb not in can_walk_up
                            and (nb, cur) not in self.blocked_moves
                        ):
                            can_walk_up.add(nb)
                            uq.append(nb)
            up_dep_cells = []
            if fly_near_stair:
                for sc in _floor_stair_cells(lo_floor, lo_fl):
                    for dx, dy in ((0, -1), (1, 0), (0, 1), (-1, 0)):
                        cand = (lo_floor, sc[1] + dx, sc[2] + dy)
                        if (
                            cand in lo_valid_dep
                            and cand not in can_walk_up
                            and cand not in up_dep_cells
                        ):
                            up_dep_cells.append(cand)
            else:
                rem_u = sorted(lo_free_cells - can_walk_up)
                seen_u = set()
                for start_u in rem_u:
                    if start_u in seen_u:
                        continue
                    up_dep_cells.append(start_u)
                    cq = deque([start_u])
                    seen_u.add(start_u)
                    while cq:
                        cur = cq.popleft()
                        for dx, dy in ((0, -1), (1, 0), (0, 1), (-1, 0)):
                            nb = (lo_floor, cur[1] + dx, cur[2] + dy)
                            if nb in lo_free_cells and nb not in seen_u and (cur, nb) not in self.blocked_moves:
                                seen_u.add(nb)
                                cq.append(nb)
            for dep in up_dep_cells:
                ekey = (dep, up_landing, req_pos)
                if ekey not in seen_edges:
                    seen_edges.add(ekey)
                    edges.append((dep, up_landing, req_pos, witness_t))
        if edges and req_pos is not None and req_pos not in self.events:
            self._add_event(req_pos, "item", "fly", self.fly_item_name or "楼层传送器")
            self.step_into_items.add(req_pos)
        self.fly_edges = edges

    def _try_item_action_override(self, at, tile_id, raw, where):
        actions = _actions(raw, where, self.common)
        if not actions:
            return False
        added_items, fn_muts = self._collect_func_mutations_and_items(actions, at, where)
        if added_items is None or fn_muts:
            return False
        if added_items != [(tile_id, 1)]:
            return False
        has_hide = False
        wall_targets = []
        for act in actions:
            k = act.get("type")
            if k == "function":
                continue
            if k == "hide" and act.get("loc") is None and act.get("floorId") is None:
                has_hide = True
            elif k in ("setValue", "addValue") and isinstance(act.get("name"), str) and act["name"].startswith("flag:"):
                continue
            elif k == "setBlock" and act.get("loc") is not None:
                wall_targets.extend(self._resolve_locs(act, at[0], where))
            else:
                return False
        if not has_hide:
            return False
        for wp in wall_targets:
            self.wall_setblock_targets.setdefault(wp, []).append(at)
        return True

    def _item_as_deltas(self, item_id, ratio, where):
        item = _object(self.items.get(item_id), f"{where} item {item_id}")
        _executables(item, where)
        effects = _item_effects(
            item_id, item, ratio, self.values, f"{where} item {item_id}",
            enable_level_up=bool(self.flags.get("enableLevelUp")),
        )
        hp_d = sum(a for st, a in effects if st == "hp")
        atk_d = sum(a for st, a in effects if st == "atk")
        def_d = sum(a for st, a in effects if st == "def")
        ward_d = sum(a for st, a in effects if st == "mdef")
        gold_d = sum(a for st, a in effects if st == "money")
        k_pairs = tuple((_ALL_KEYS.index(st[5:]), a) for st, a in effects if st.startswith("item:"))
        if not all(st in ("hp", "money", *_STATS) or st.startswith("item:") for st, _ in effects):
            _reject("unsupported_item", where, f"unsupported item {item_id!r} in event")
        return hp_d, atk_d, def_d, ward_d, gold_d, k_pairs

    def _grant_item_as_event(self, at, item_id, ratio, where, fallback_name):
        item = _object(self.items.get(item_id), f"{where} item {item_id}")
        _executables(item, where)
        name = str(item.get("name") or fallback_name)
        cls = item.get("cls", "items")
        if cls == "constants" and not any(
            item.get(k) for k in ("itemEffect", "useItemEffect", "useItemEvent", "equip")
        ):
            self.item_positions.setdefault(item_id, []).append(at)
            self._add_event(at, "item", item_id, name)
            return
        hp_d, atk_d, def_d, ward_d, gold_d, k_pairs = self._item_as_deltas(item_id, ratio, where)
        if hp_d == 0 and gold_d == 0 and not k_pairs and any((atk_d, def_d, ward_d)):
            pairs = tuple((_STATS[st], d) for st, d in (("atk", atk_d), ("def", def_d), ("mdef", ward_d)) if d)
            self._add_event(at, "stat", pairs[0] if len(pairs) == 1 else pairs, name)
        elif atk_d == 0 and def_d == 0 and ward_d == 0 and gold_d == 0 and not k_pairs and hp_d:
            self._add_event(at, "hp", hp_d, name)
        else:
            self._add_event(at, "trade", ("gold", -gold_d, hp_d, atk_d, def_d, ward_d, k_pairs), name)

    def _try_tile_event_pickup(self, at, tile_id, tile, ratio, raw, where):
        acts = _actions(raw, where, self.common)
        if len(acts) != 2:
            return False
        fn_act, hide_act = acts
        if (
            fn_act.get("type") != "function"
            or hide_act.get("type") != "hide"
            or hide_act.get("loc") is not None
            or hide_act.get("floorId") is not None
        ):
            return False
        src = fn_act.get("function")
        if not isinstance(src, str):
            return False
        m = re.fullmatch(r"\s*function\s*\(\s*\)\s*\{([\s\S]*)\}\s*", src)
        if not m:
            return False
        body = _code(m.group(1)).strip()
        # Strip optional trailing UI-only drawTip / showTextPopup block before parsing stat effects.
        m_ui = re.search(r"\bif\s*\(\s*core\.hasFlag\s*\([^)]+\)\s*\)\s*\{[\s\S]*$", body)
        if m_ui:
            tail = m_ui.group(0)
            if "drawTip" not in tail and "showTextPopup" not in tail:
                return False
            if re.search(r"core\.status\.hero|core\.addItem|core\.setEnemy|core\.setFlag", tail):
                return False
            body = body[: m_ui.start()].strip()
        body = re.sub(r"\s+(?=core\.)", ";", body)
        try:
            effects = _item_effects(
                tile_id, {"itemEffect": body}, ratio, self.values, where,
                enable_level_up=bool(self.flags.get("enableLevelUp")),
            )
        except UnsupportedTowerError:
            return False
        hp_d = sum(a for st, a in effects if st == "hp")
        atk_d = sum(a for st, a in effects if st == "atk")
        def_d = sum(a for st, a in effects if st == "def")
        ward_d = sum(a for st, a in effects if st == "mdef")
        gold_d = sum(a for st, a in effects if st == "money")
        k_pairs = tuple((_ALL_KEYS.index(st[5:]), a) for st, a in effects if st.startswith("item:"))
        if not all(st in ("hp", "money", *_STATS) or st.startswith("item:") for st, _ in effects):
            return False
        name = str(tile.get("name") or tile_id)
        self._add_event(at, "trade", ("gold", -gold_d, hp_d, atk_d, def_d, ward_d, k_pairs), name)
        return True

    def _try_npc_or_plot_event(self, at, tile_id, tile, ratio, raw, where, *, walkable=False):
        actions = _actions(raw, where, self.common)
        if not actions:
            return False
        npc_name = str(tile.get("name") or tile_id or "NPC")

        # Pattern 3: `if (core.getBlockCls(x,y)=='npcs') { hide; flag:N=1 }` branch toggle
        if len(actions) == 1 and actions[0].get("type") == "if":
            b0 = actions[0]
            c0 = _strip_parens(re.sub(r"\s+", "", str(b0.get("condition", ""))))
            if (
                re.fullmatch(r"core\.getBlockCls\(\d+,\d+\)==['\"]npcs['\"]", c0)
                and not _actions(b0.get("false"), where, self.common)
            ):
                t_acts = _actions(b0.get("true"), where, self.common)
                flags_set = []
                has_self_hide = False
                ok_lock = True
                for sa in t_acts:
                    sk = sa.get("type")
                    if sk == "hide" and sa.get("loc") is None and sa.get("floorId") is None:
                        has_self_hide = True
                        continue
                    if (
                        sk in ("setValue", "addValue")
                        and isinstance(sa.get("name"), str)
                        and sa["name"].startswith("flag:")
                        and sa.get("operator") in (None, "=")
                    ):
                        flags_set.append(sa["name"][5:])
                    else:
                        ok_lock = False
                        break
                if ok_lock and len(flags_set) == 1:
                    self.lockout_flag_npcs.append((at, flags_set[0], has_self_hide, npc_name))
                    return True

        # Pattern 2: Currency trade NPC: `if (status:exp|money < C) [] else [give, deduct, hide]`
        if len(actions) == 1 and actions[0].get("type") == "if":
            b0 = actions[0]
            c0 = _strip_parens(re.sub(r"\s+", "", str(b0.get("condition", ""))))
            m_lt = re.fullmatch(r"(status:(?:exp|money))<(\d+)", c0)
            m_ge = re.fullmatch(r"(status:(?:exp|money))>=(\d+)", c0)
            trade_acts = None
            cur_name = None
            cost_val = None
            b_true = _actions(b0.get("true"), where, self.common)
            b_false = _actions(b0.get("false"), where, self.common)
            if m_lt and not b_true and b_false:
                cur_name, cost_val = m_lt.group(1), int(m_lt.group(2))
                trade_acts = b_false
            elif m_ge and not b_false and b_true:
                cur_name, cost_val = m_ge.group(1), int(m_ge.group(2))
                trade_acts = b_true
            if trade_acts is not None and cost_val > 0:
                spent = 0
                has_hide = False
                gained_items = []
                gained_stats = Counter()
                ok_trade = True
                for sa in trade_acts:
                    sk = sa.get("type")
                    sn = sa.get("name")
                    sop = "+=" if sk == "addValue" else sa.get("operator")
                    if sk == "hide" and sa.get("loc") is None and sa.get("floorId") is None:
                        has_hide = True
                    elif sk in ("setValue", "addValue") and sn == cur_name and sop == "-=":
                        spent += _number(sa.get("value"), where, 1)
                    elif sk in ("setValue", "addValue") and isinstance(sn, str) and sop == "+=":
                        if sn.startswith("item:"):
                            iid = sn[5:]
                            qty = _number(sa.get("value"), where, 1)
                            gained_items.extend([iid] * qty)
                        elif sn in ("status:hp", "status:atk", "status:def", "status:mdef"):
                            gained_stats[sn] += _number(sa.get("value"), where)
                        else:
                            ok_trade = False
                            break
                    else:
                        ok_trade = False
                        break
                if ok_trade and has_hide and spent == cost_val and (gained_items or gained_stats):
                    hp_d = gained_stats["status:hp"]
                    atk_d = gained_stats["status:atk"]
                    def_d = gained_stats["status:def"]
                    ward_d = gained_stats["status:mdef"]
                    gold_d = 0
                    k_counter = Counter()
                    for iid in gained_items:
                        if iid in _ALL_KEYS:
                            k_counter[_ALL_KEYS.index(iid)] += 1
                        else:
                            dh, da, dd, dw, dg, kp = self._item_as_deltas(iid, ratio, where)
                            hp_d += dh
                            atk_d += da
                            def_d += dd
                            ward_d += dw
                            gold_d += dg
                            for kc, kq in kp:
                                k_counter[kc] += kq
                    if gold_d == 0:
                        k_pairs = tuple(sorted(k_counter.items()))
                        cur_s = "xp" if cur_name == "status:exp" else "gold"
                        self.cells.add(at)
                        self._add_event(at, "trade", (cur_s, cost_val, hp_d, atk_d, def_d, ward_d, k_pairs), npc_name)
                        return True

        # Pattern 4: Rational scale + remote show (with optional `flag:X == 1` branch-switch)
        scale_node = None
        if len(actions) == 1 and actions[0].get("type") == "if":
            b0 = actions[0]
            c0 = _strip_parens(re.sub(r"\s+", "", str(b0.get("condition", ""))))
            m_eq = re.fullmatch(r"flag:([\w$]+)==1", c0)
            if m_eq and self.hero_flags.get(m_eq.group(1), 0) == 0:
                t_acts = _actions(b0.get("true"), where, self.common)
                if t_acts and all(
                    sa.get("type") in ("setValue", "addValue")
                    and isinstance(sa.get("name"), str)
                    and sa["name"].startswith("flag:")
                    and sa.get("operator") in (None, "=")
                    for sa in t_acts
                ):
                    for sa in t_acts:
                        val_str = re.sub(r"\s+", "", str(sa.get("value", "")))
                        if val_str.lower() in ("true", "1") or (val_str.lstrip("-").isdigit() and int(val_str) > 0):
                            self.branch_flag_transitions[sa["name"][5:]] = (m_eq.group(1), at)
                f_acts = _actions(b0.get("false"), where, self.common)
                if len(f_acts) == 1 and f_acts[0].get("type") == "if":
                    self.branch_switch_flags.add(m_eq.group(1))
                    scale_node = f_acts[0]
            elif c0.startswith("item:"):
                scale_node = b0
        if scale_node is not None and not _actions(scale_node.get("false"), where, self.common):
            c_item = _strip_parens(re.sub(r"\s+", "", str(scale_node.get("condition", ""))))
            m_it = re.fullmatch(r"item:([\w$]+)", c_item)
            if m_it:
                req_item = m_it.group(1)
                t_acts = _actions(scale_node.get("true"), where, self.common)
                has_hide = False
                cleared_item = False
                show_locs = []
                scales = {}
                ok_scale = True
                for sa in t_acts:
                    sk = sa.get("type")
                    if (
                        sk == "if"
                        and not _actions(sa.get("false"), where, self.common)
                        and not _actions(sa.get("true"), where, self.common)
                    ):
                        continue
                    if sk == "hide" and sa.get("loc") is None and sa.get("floorId") is None:
                        has_hide = True
                    elif sk == "show" and sa.get("loc") is not None:
                        show_locs.extend(self._resolve_locs(sa, at[0], where))
                    elif sk in ("setValue", "addValue"):
                        sn = sa.get("name")
                        sop = sa.get("operator")
                        sv = re.sub(r"\s+", "", str(sa.get("value", "")))
                        if sn == f"item:{req_item}" and sop in (None, "=") and sv == "0":
                            cleared_item = True
                        elif isinstance(sn, str) and sn in ("status:hp", "status:atk", "status:def", "status:mdef") and sop in (None, "="):
                            st_key = sn.removeprefix("status:")
                            m_rat = re.fullmatch(rf"status:{st_key}\*(\d+)/(\d+)", sv)
                            m_mul = re.fullmatch(rf"status:{st_key}\*(\d+)", sv)
                            if m_rat:
                                scales[st_key] = (int(m_rat.group(1)), int(m_rat.group(2)))
                            elif m_mul:
                                scales[st_key] = (int(m_mul.group(1)), 1)
                            else:
                                ok_scale = False
                                break
                        else:
                            ok_scale = False
                            break
                    else:
                        ok_scale = False
                        break
                if ok_scale and has_hide and cleared_item and scales:
                    val_tuple = (
                        *scales.get("hp", (1, 1)),
                        *scales.get("atk", (1, 1)),
                        *scales.get("def", (1, 1)),
                        *scales.get("mdef", (1, 1)),
                    )
                    for sp in show_locs:
                        self.remote_show_targets.setdefault(sp, []).append((at,))
                    self.npc_item_prereqs.setdefault(at, []).append(req_item)
                    self.cells.add(at)
                    self._add_event(at, "scale", val_tuple, npc_name)
                    return True

        # Pattern 5: 1-stage or 2-stage `switch:X` remote show/hide NPC
        if len(actions) == 1 and actions[0].get("type") == "if":
            b0 = actions[0]
            c0 = _strip_parens(re.sub(r"\s+", "", str(b0.get("condition", ""))))
            m_sw = re.fullmatch(r"switch:([\w$]+)", c0)
            if m_sw:
                sw_name = m_sw.group(1)
                f_acts = _actions(b0.get("false"), where, self.common)
                t_acts = _actions(b0.get("true"), where, self.common)
                ok_sw = True
                saw_sw_set = False
                stage1_shows = []
                stage1_hides = []
                for sa in f_acts:
                    sk = sa.get("type")
                    if sk == "show" and sa.get("loc") is not None:
                        stage1_shows.extend(self._resolve_locs(sa, at[0], where))
                    elif sk == "hide" and sa.get("loc") is not None:
                        stage1_hides.extend(self._resolve_locs(sa, at[0], where))
                    elif (
                        sk == "setValue"
                        and sa.get("name") == f"switch:{sw_name}"
                        and sa.get("operator") in (None, "=")
                        and str(sa.get("value")).strip().lower() == "true"
                    ):
                        saw_sw_set = True
                    else:
                        ok_sw = False
                        break
                stage2_reqs = []
                if ok_sw and saw_sw_set and t_acts:
                    if (
                        len(t_acts) == 1
                        and t_acts[0].get("type") == "if"
                        and not _actions(t_acts[0].get("false"), where, self.common)
                    ):
                        c2 = _strip_parens(re.sub(r"\s+", "", str(t_acts[0].get("condition", ""))))
                        m_it2 = re.fullmatch(r"item:([\w$]+)", c2)
                        if not m_it2:
                            ok_sw = False
                        else:
                            req_item2 = m_it2.group(1)
                            s2_shows = []
                            s2_hides = []
                            for sa in _actions(t_acts[0].get("true"), where, self.common):
                                sk = sa.get("type")
                                if sk == "hide" and sa.get("loc") is None and sa.get("floorId") is None:
                                    continue
                                if sk == "show" and sa.get("loc") is not None:
                                    s2_shows.extend(self._resolve_locs(sa, at[0], where))
                                elif sk == "hide" and sa.get("loc") is not None:
                                    s2_hides.extend(self._resolve_locs(sa, at[0], where))
                                elif sk == "setValue" and sa.get("name") == f"item:{req_item2}" and str(sa.get("value")).strip() == "0":
                                    continue
                                else:
                                    ok_sw = False
                                    break
                            if ok_sw:
                                stage2_reqs.append((req_item2, s2_shows, s2_hides))
                    else:
                        ok_sw = False
                if ok_sw and saw_sw_set and (stage1_shows or stage1_hides or stage2_reqs):
                    for sp in stage1_shows:
                        self.remote_show_targets.setdefault(sp, []).append((at,))
                    for hp_pos in stage1_hides:
                        self.remote_hide_targets.setdefault(hp_pos, []).append((at,))
                    for req_item2, s2_shows, s2_hides in stage2_reqs:
                        for sp in s2_shows:
                            self.remote_show_targets.setdefault(sp, []).append((at, ("item", req_item2)))
                        for hp_pos in s2_hides:
                            self.remote_hide_targets.setdefault(hp_pos, []).append((at, ("item", req_item2)))
                    self._add_event(at, "talk", None, npc_name)
                    return True

        # Pattern 6: `if (core.getBlock(...) || ...) {} else { setBlock(enemy)/show/hide }` unsealing
        if (
            (len(actions) == 1 and actions[0].get("type") == "if" and not walkable)
            or (
                len(actions) == 2
                and actions[0].get("type") == "if"
                and actions[1].get("type") == "hide"
                and actions[1].get("loc") is None
                and actions[1].get("floorId") is None
                and walkable
            )
        ):
            b0 = actions[0]
            c0 = _strip_parens(re.sub(r"\s+", "", str(b0.get("condition", ""))))
            terms = [t for t in c0.split("||") if t]
            req_blocks = []
            ok_cond = bool(terms)
            cur_fid = self.floor_id_by_num[at[0]]
            for term in terms:
                m_blk = re.fullmatch(r"core\.getBlock\((\d+),(\d+)(?:,['\"]([\w-]+)['\"])?\)", term)
                if not m_blk:
                    ok_cond = False
                    break
                bx, by = int(m_blk.group(1)), int(m_blk.group(2))
                bfid = m_blk.group(3) or cur_fid
                req_blocks.append(self._position(bfid, (bx, by), where))
            t_acts = _actions(b0.get("true"), where, self.common)
            f_acts = _actions(b0.get("false"), where, self.common)
            if ok_cond and not t_acts and f_acts:
                has_self_hide = False
                remote_shows = []
                remote_hides = []
                enemy_repls = []
                decor_locs = []
                ok_unseal = True
                for sa in f_acts:
                    sk = sa.get("type")
                    if sk == "hide":
                        if sa.get("loc") is None and sa.get("floorId") is None:
                            has_self_hide = True
                        else:
                            remote_hides.extend(self._resolve_locs(sa, at[0], where))
                    elif sk == "show" and sa.get("loc") is not None:
                        remote_shows.extend(self._resolve_locs(sa, at[0], where))
                    elif sk == "setBlock" and sa.get("loc") is not None and sa.get("number") is not None:
                        num_str = str(sa.get("number"))
                        locs = self._resolve_locs(sa, at[0], where)
                        if num_str in self.enemies:
                            for p in locs:
                                enemy_repls.append((p, num_str))
                        elif num_str in self.tiles and str(self.tiles[num_str].get("cls", "")).startswith("enemy"):
                            eid = str(self.tiles[num_str].get("id") or "")
                            if eid in self.enemies:
                                for p in locs:
                                    enemy_repls.append((p, eid))
                            else:
                                ok_unseal = False
                                break
                        elif (
                            num_str in self.tiles
                            and self.tiles[num_str].get("cls") in ("npcs", "terrains", "animates", "autotile")
                            and not self.tiles[num_str].get("event")
                            and not self.tiles[num_str].get("trigger")
                            and not self.tiles[num_str].get("doorInfo")
                        ):
                            decor_locs.extend(locs)
                        else:
                            ok_unseal = False
                            break
                    else:
                        ok_unseal = False
                        break
                if ok_unseal and (enemy_repls or remote_shows or remote_hides):
                    reqs_t = tuple(sorted(set(req_blocks)))
                    repls_t = tuple(sorted(enemy_repls))
                    if walkable:
                        self.pending_ground_cond_hides.append((at, reqs_t, repls_t))
                        return True
                    for rp in req_blocks:
                        self.pending_npc_block_prereqs.append((at, rp))
                    for tpos, eid in enemy_repls:
                        self.targeted_enemy_replacements.append((at, tpos, eid))
                    for dpos in decor_locs:
                        self.decorative_setblock_targets.append((at, dpos))
                    for sp in remote_shows:
                        self.remote_show_targets.setdefault(sp, []).append((at,))
                    for hp_pos in remote_hides:
                        self.remote_hide_targets.setdefault(hp_pos, []).append((at,))
                    self.npc_cond_block_sigs.append((at, reqs_t, repls_t))
                    if has_self_hide:
                        self.cells.add(at)
                    self._add_event(at, "talk", None, npc_name)
                    return True

        # Pattern 1: Flat NPC event (dialogue/self-hide/keys/items/equips/setBlock)
        added_items_fn, fn_muts = self._collect_func_mutations_and_items(actions, at, where)
        if added_items_fn is None or fn_muts:
            return False
        has_hide = False
        granted_items = list(added_items_fn)
        spawned_locs = []
        show_locs = []
        hide_locs = []
        for act in actions:
            k = act.get("type")
            if k == "function":
                continue
            if k == "hide":
                if act.get("loc") is not None:
                    hide_locs.extend(self._resolve_locs(act, at[0], where))
                else:
                    has_hide = True
            elif k == "show" and act.get("loc") is not None:
                show_locs.extend(self._resolve_locs(act, at[0], where))
            elif k == "setBlock" and act.get("loc") is not None:
                spawned_locs.extend(self._resolve_locs(act, at[0], where))
            elif k in ("setValue", "addValue"):
                nm = act.get("name")
                op = "+=" if k == "addValue" else act.get("operator")
                if not isinstance(nm, str) or not nm.startswith("item:") or op not in ("+=", None, "="):
                    return False
                qty = _number(act.get("value"), where, 1)
                granted_items.append((nm[5:], qty))
            else:
                return False

        if not (has_hide or granted_items or show_locs or hide_locs):
            return False

        if not granted_items and not spawned_locs and not show_locs and not hide_locs and has_hide:
            self.cells.add(at)
            self.free_doors.add(at)
            return True

        for sp in show_locs:
            self.remote_show_targets.setdefault(sp, []).append((at,))
        for hp_pos in hide_locs:
            self.remote_hide_targets.setdefault(hp_pos, []).append((at,))
        for sp_loc in spawned_locs:
            self._add_event_prereq(sp_loc, at)

        if not granted_items:
            if has_hide:
                self.cells.add(at)
            self._add_event(at, "talk", None, npc_name)
            return True

        key_counter = Counter()
        non_keys = []
        for iid, qty in granted_items:
            if iid in _ALL_KEYS:
                key_counter[_ALL_KEYS.index(iid)] += qty
            else:
                non_keys.append((iid, qty))
        if key_counter and not non_keys:
            pairs = tuple(sorted(key_counter.items()))
            for kc, kq in pairs:
                self._count_named("keys", f"{_ALL_KEY_NAMES[kc]}钥匙")
                if kc == 4:
                    self.uses_steel_key = True
            if has_hide:
                self.cells.add(at)
            self._add_event(at, "key", pairs if len(pairs) > 1 else pairs[0][0], npc_name)
            return True
        if len(non_keys) == 1 and not key_counter:
            iid, qty = non_keys[0]
            if iid == "lifeWand" and qty >= 1:
                self._validate_lifewand_item(where)
                self.wand_items_count += qty
                if has_hide:
                    self.cells.add(at)
                self._add_event(at, "wand", qty, npc_name)
                return True
            if qty == 1:
                if has_hide:
                    self.cells.add(at)
                self._grant_item_as_event(at, iid, ratio, where, npc_name)
                return True
        return False

    def _resolve_req_entry(self, req):
        if isinstance(req, tuple) and len(req) == 2 and req[0] == "item":
            locs = self.item_positions.get(req[1], ())
            if len(locs) != 1:
                _reject("unsupported_item", "floors", f"prerequisite item {req[1]!r} must appear once")
            return locs[0]
        return req

    def _finalize_remote_effects(self):
        for target_pos, req_groups in self.remote_show_targets.items():
            if (
                target_pos in self.cells
                and target_pos in self.walkable_ground_cells
                and target_pos not in self.disabled_cells
                and target_pos not in self.events
                and target_pos not in self.portals
            ):
                continue
            self.cells.add(target_pos)
            for grp in req_groups:
                for req in grp:
                    self._add_cell_prereq(target_pos, self._resolve_req_entry(req))
        for target_pos, req_groups in self.remote_hide_targets.items():
            if (
                target_pos in self.cells
                and target_pos in self.walkable_ground_cells
                and target_pos not in self.disabled_cells
                and target_pos not in self.events
                and target_pos not in self.special_doors
            ):
                continue
            self.special_doors.discard(target_pos)
            self.cells.add(target_pos)
            for grp in req_groups:
                for req in grp:
                    self._add_cell_prereq(target_pos, self._resolve_req_entry(req))
        for pos in self.disabled_uncompiled_events & set(self.remote_show_targets):
            _reject("dynamic_event", pos, "disabled event shown later is not compiled")
        unshown_disabled = self.disabled_cells - set(self.remote_show_targets)
        for pos in unshown_disabled:
            if pos in self.portals:
                _reject("unsupported_portal", pos, "disabled portal is never shown")
            if pos in self.events:
                self.events.pop(pos, None)
            if pos not in self.walkable_ground_cells:
                self.cells.discard(pos)
        if unshown_disabled:
            for cpos, reqs in list(self.cell_prereqs.items()):
                if any(r in unshown_disabled for r in reqs):
                    self.cell_prereqs.pop(cpos, None)
                    self.cells.discard(cpos)
            for epos, reqs in list(self.event_prereqs.items()):
                if any(r in unshown_disabled for r in reqs):
                    self.event_prereqs.pop(epos, None)
                    self.events.pop(epos, None)
        for pos, portal_dict in self.pending_blocked_portals.items():
            if pos in self.post_win_portals:
                continue
            if pos in self.cells and pos not in self.events and pos not in self.free_doors and pos not in self.special_doors:
                self.portals[pos] = portal_dict
            else:
                _reject("unsupported_portal", pos, "portal overlaps a blocker or interaction")
        for target_pos, item_names in self.npc_item_prereqs.items():
            for iname in item_names:
                locs = self.item_positions.get(iname, ())
                if len(locs) != 1:
                    _reject("unsupported_item", target_pos, f"prerequisite item {iname!r} must appear once")
                self._add_event_prereq(target_pos, locs[0])
        handled_lockout_flags = set()
        for boss_pos, bypass_flag in self.bypassed_win_flags:
            trans = self.branch_flag_transitions.get(bypass_flag)
            if trans is None:
                _reject("dynamic_event", boss_pos, f"missing flag transition for {bypass_flag!r}")
            src_flag, trans_pos = trans
            matched_npcs = [
                (npc_pos, has_self_hide, npc_name)
                for npc_pos, fname, has_self_hide, npc_name in self.lockout_flag_npcs
                if fname == src_flag
            ]
            if len(matched_npcs) != 1:
                _reject("dynamic_event", boss_pos, f"missing unique lockout NPC for flag {src_flag!r}")
            npc_pos, has_self_hide, npc_name = matched_npcs[0]
            handled_lockout_flags.add(npc_pos)
            if has_self_hide:
                self.cells.add(npc_pos)
            self._add_event(npc_pos, "talk", None, npc_name)
            for wall_setter in self.wall_setblock_targets.get(npc_pos, ()):
                self._add_event_prereq(wall_setter, npc_pos)
            self._add_event_prereq(trans_pos, npc_pos)
            self._add_event_prereq(boss_pos, trans_pos)
        for npc_pos, fname, _, _ in self.lockout_flag_npcs:
            if npc_pos in handled_lockout_flags:
                continue
            if npc_pos not in self.wall_setblock_targets and fname not in self.branch_switch_flags:
                _reject("dynamic_event", npc_pos, "unsupported core.getBlockCls conditional event")
        for npc_pos, req_pos in self.pending_npc_block_prereqs:
            if req_pos not in self.events:
                _reject("dynamic_event", npc_pos, f"missing block prereq target {req_pos!r}")
            self._add_event_prereq(npc_pos, req_pos)
        for trig_pos, dpos in self.decorative_setblock_targets:
            if dpos in self.cells or dpos in self.events:
                _reject("dynamic_event", trig_pos, f"decorative setBlock overlaps playable cell {dpos!r}")
        for g_at, req_blocks, enemy_repls in self.pending_ground_cond_hides:
            if any(rp not in self.events for rp in req_blocks):
                _reject("dynamic_event", g_at, "conditional ground hide prereq missing")
            if not any(
                n_at[0] == g_at[0] and (n_reqs, n_repls) == (req_blocks, enemy_repls)
                for n_at, n_reqs, n_repls in self.npc_cond_block_sigs
            ):
                _reject("dynamic_event", g_at, "unpaired conditional ground hide event")

    def _finalize_enemy_mutations(self):
        if not self.mutation_sources and not self.targeted_enemy_replacements:
            return
        by_id = {}
        for pos, eid in self.enemy_id_at.items():
            by_id.setdefault(eid, []).append(pos)
        legacy_v28 = self.functions_sha256 in _V28_FUNCTIONS_SHA256
        legacy_v26 = self.functions_sha256 in _V26_FUNCTIONS_SHA256
        running_dicts = {pos: dict(self.enemy_overrides_at[pos][0]) for pos in self.enemy_overrides_at}
        for trig_pos in sorted(self.mutation_sources):
            changed_by_eid = {}
            for eid, field, val in self.mutation_sources[trig_pos]:
                changed_by_eid.setdefault(eid, []).append((field, val))
            for eid, updates in changed_by_eid.items():
                for target_pos in by_id.get(eid, ()):
                    cur = running_dicts[target_pos]
                    for field, val in updates:
                        cur[field] = val
                    where = self.enemy_overrides_at[target_pos][1]
                    new_tup = _enemy(
                        cur, where, self.flags, self.values,
                        legacy_v28=legacy_v28, legacy_v26=legacy_v26,
                        special22_field=self.special22_field,
                    )
                    self.enemy_mutations.setdefault(target_pos, []).append((trig_pos, new_tup))
        for trig_pos, target_pos, eid in sorted(self.targeted_enemy_replacements):
            ev = self.events.get(target_pos)
            if ev is None or ev.kind != "monster":
                _reject("dynamic_event", trig_pos, f"enemy replacement target {target_pos!r} is not a monster")
            enemy_obj = _object(self.enemies.get(eid), f"replacement {eid}")
            new_tup = _enemy(
                enemy_obj, f"replacement {eid}", self.flags, self.values,
                legacy_v28=legacy_v28, legacy_v26=legacy_v26,
                special22_field=self.special22_field,
            )
            self.enemy_mutations.setdefault(target_pos, []).append((trig_pos, new_tup))
        self.enemy_mutations = {k: tuple(v) for k, v in self.enemy_mutations.items()}

    def _scan_item(self, at, tile_id, ratio, where):
        item = _object(self.items.get(tile_id), f"{where} item {tile_id}")
        name = str(item.get("name") or tile_id)
        if tile_id == "lifeWand":
            self._validate_lifewand_item(where)
            self.wand_items_count += 1
            self._add_event(at, "wand", 1, name)
            return
        _executables(item, where)
        if tile_id in (*_ALL_KEYS, "book", "fly", "cross", "bomb", "amulet") or (
            tile_id == "shoes" and self.is_legacy_v26
        ):
            if tile_id == "fly":
                self._validate_fly_item(where)
                self.has_fly = True
                if at not in self.fly_positions:
                    self.fly_positions.append(at)
                if not self.fly_item_name:
                    self.fly_item_name = name
                return
            if tile_id == "book":
                self._validate_book_item(where)
                return
            if tile_id == "cross":
                self._validate_cross_item(where)
                self.cross_positions.append(at)
                self.item_positions.setdefault("cross", []).append(at)
                self._add_event(at, "item", "cross", name)
                return
            if tile_id in ("amulet", "shoes"):
                self._validate_amulet_item(where, tile_id)
                self.item_positions.setdefault(tile_id, []).append(at)
                self._add_event(at, "item", tile_id, name)
                return
            if tile_id == "bomb":
                self._validate_bomb_item(where)
                self.bomb_items_count += 1
                self._add_event(at, "bomb", 1, name)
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
        if cls == "constants":
            sp_res = self._register_spatial_tool(where, tile_id)
            if sp_res is not None:
                if sp_res[0] == "bomb":
                    self.bomb_items_count += sp_res[1]
                    self._add_event(at, "bomb", sp_res[1], name)
                else:
                    self.spatial_tool_items_count += sp_res[2]
                    self._add_event(at, "spatial_tool", (sp_res[1], sp_res[2]), name)
                return
            if (
                tile_id not in _ITEMS
                and not any(item.get(k) for k in ("itemEffect", "useItemEffect", "useItemEvent", "equip"))
            ):
                self.item_positions.setdefault(tile_id, []).append(at)
                self._add_event(at, "item", tile_id, name)
                return
            if is_benign_constant_item(item, self.common):
                return
            _reject("unsupported_item", where, f"usable or equippable item {tile_id!r}")
        if tile_id in _DEBUFF_WINE_ITEMS:
            self._validate_debuff_wine_item(where, tile_id)
            self.item_positions.setdefault(tile_id, []).append(at)
            self._add_event(at, "item", tile_id, name)
            return
        if cls == "tools" and not item.get("useItemEvent") and not item.get("itemEffect") and not item.get("equip"):
            t_slot = self._parse_static_one_time_tool(where, tile_id)
            if t_slot is not None:
                self.tool_items_count += 1
                self._add_event(at, "tool", (t_slot, 1), name)
                return
            sp_res = self._register_spatial_tool(where, tile_id)
            if sp_res is not None:
                if sp_res[0] == "bomb":
                    self.bomb_items_count += sp_res[1]
                    self._add_event(at, "bomb", sp_res[1], name)
                else:
                    self.spatial_tool_items_count += sp_res[2]
                    self._add_event(at, "spatial_tool", (sp_res[1], sp_res[2]), name)
                return
        if cls == "equips":
            equip_val = self._parse_equip_value(tile_id, item, where)
            self._add_event(at, "equip", equip_val, name)
            return
        if cls == "items" and item.get("itemEffect"):
            sp_res = self._register_spatial_tool(where, tile_id)
            if sp_res is not None:
                if sp_res[0] == "bomb":
                    self.bomb_items_count += sp_res[1]
                    self._add_event(at, "bomb", sp_res[1], name)
                else:
                    self.spatial_tool_items_count += sp_res[2]
                    self._add_event(at, "spatial_tool", (sp_res[1], sp_res[2]), name)
                return
        if cls != "items" or item.get("useItemEvent"):
            _reject("unsupported_item", where, f"usable or equippable item {tile_id!r}")
        if tile_id not in _ITEMS and not item.get("itemEffect"):
            self.item_positions.setdefault(tile_id, []).append(at)
            self._add_event(at, "item", tile_id, name)
            return
        item_flag_sets = {}
        effects = _item_effects(
            tile_id, item, ratio, self.values, f"{where} item {tile_id}",
            enable_level_up=bool(self.flags.get("enableLevelUp")),
            ui_flags_out=self.ui_flags_set,
            set_flags_out=item_flag_sets,
        )
        if self.magic_immune_flag and self.magic_immune_flag in item_flag_sets:
            mval = item_flag_sets[self.magic_immune_flag]
            if mval in ("true", "1"):
                self.magic_immune_set_cells.add(at)
            elif mval in ("false", "0", "null"):
                self.magic_immune_clear_cells.add(at)
            else:
                _reject("unsupported_item", where, f"non-boolean magic immune flag {self.magic_immune_flag!r}")
            self.ui_flags_set.discard(self.magic_immune_flag)
        if len(effects) == 1 and effects[0][0] == "hp_scale":
            self._add_event(at, "scale", (effects[0][1], 1, 1, 1, 1, 1, 1, 1), name)
        elif all(stat == "hp" for stat, _ in effects):
            self.report["potions_count"] += 1
            self._add_event(at, "hp", sum(amount for _, amount in effects), name)
        elif all(stat in _STATS for stat, _ in effects):
            self.report["gems_count"] += 1
            if len(effects) == 1:
                stat, amount = effects[0]
                self._add_event(at, "stat", (_STATS[stat], amount), name)
            else:
                self._add_event(at, "stat", tuple((_STATS[stat], amount) for stat, amount in effects), name)
        elif all(stat == "money" for stat, _ in effects):
            self._add_event(at, "gold", sum(amount for _, amount in effects), name)
        elif all(stat.startswith("item:") for stat, _ in effects):
            pairs = tuple((_ALL_KEYS.index(stat[5:]), amount) for stat, amount in effects)
            for _, qty in pairs:
                self.report["keys_total"] += qty
            for idx_k, _ in pairs:
                if idx_k == 4:
                    self.uses_steel_key = True
            self._add_event(at, "key", pairs if len(pairs) > 1 else pairs[0][0], name)
        elif all(stat in ("hp", "money", *_STATS) or stat.startswith("item:") for stat, _ in effects):
            hp_d = sum(a for st, a in effects if st == "hp")
            atk_d = sum(a for st, a in effects if st == "atk")
            def_d = sum(a for st, a in effects if st == "def")
            ward_d = sum(a for st, a in effects if st == "mdef")
            gold_d = sum(a for st, a in effects if st == "money")
            k_pairs = tuple((_ALL_KEYS.index(st[5:]), a) for st, a in effects if st.startswith("item:"))
            self._add_event(at, "trade", ("gold", -gold_d, hp_d, atk_d, def_d, ward_d, k_pairs), name)
        else:
            _reject("unsupported_item", where, "mixed hp and stat itemEffect")

    def _parse_equip_value(self, tile_id, item, where):
        if item.get("useItemEvent"):
            _reject("unsupported_item", where, f"equippable item {tile_id!r} has useItemEvent")
        can_use = item.get("canUseItemEffect")
        if can_use not in (None, "", "true", True):
            _reject("unsupported_item", where, f"conditional equippable item {tile_id!r}")
        equip = item.get("equip")
        if not isinstance(equip, dict):
            _reject("unsupported_item", where, f"equippable item {tile_id!r} missing equip spec")
        if equip.get("equipEvent") or equip.get("unequipEvent"):
            _reject("unsupported_item", where, f"equippable item {tile_id!r} has equip/unequip event")
        pct = equip.get("percentage")
        if pct is not None:
            if not isinstance(pct, dict):
                _reject("unsupported_item", where, f"invalid percentage equip {tile_id!r}")
            for pk, pv in pct.items():
                if pv not in (None, 0, 0.0):
                    _reject("unsupported_item", where, f"percentage equip {tile_id!r} ({pk}={pv!r})")
        raw_type = equip.get("type")
        if isinstance(raw_type, int) and not isinstance(raw_type, bool) and raw_type >= 0:
            slot_idx = int(raw_type)
        elif isinstance(raw_type, str) and raw_type in self.equip_names:
            slot_idx = self.equip_names.index(raw_type)
        else:
            _reject("unsupported_item", where, f"unsupported equip slot {raw_type!r} on {tile_id!r}")
        raw_val = equip.get("value")
        if raw_val is None:
            raw_val = {}
        if not isinstance(raw_val, dict):
            _reject("unsupported_item", where, f"invalid equip value on {tile_id!r}")
        stats = {"atk": 0, "def": 0, "mdef": 0}
        for sk, sv in raw_val.items():
            if sv in (None, 0):
                continue
            if sk not in stats:
                _reject("unsupported_item", where, f"unsupported equip stat {sk!r} on {tile_id!r}")
            if not isinstance(sv, int) or isinstance(sv, bool) or sv < 0:
                _reject("unsupported_item", where, f"unsupported equip stat value {sk}={sv!r} on {tile_id!r}")
            stats[sk] = int(sv)
        return (slot_idx, stats["atk"], stats["def"], stats["mdef"])

    def _validate_equip_monotonicity(self):
        use_ward = bool(self.flags.get("enableMDef", True))
        by_slot = {}
        for ev in self.events.values():
            if ev.kind == "equip":
                slot, ea, ed, ew = ev.value
                vec = (ea, ed, ew if use_ward else 0)
                by_slot.setdefault(slot, []).append((vec, ev.name))
        for slot, items in by_slot.items():
            for i in range(len(items)):
                a, na = items[i]
                for j in range(i + 1, len(items)):
                    b, nb = items[j]
                    a_le_b = a[0] <= b[0] and a[1] <= b[1] and a[2] <= b[2]
                    b_le_a = b[0] <= a[0] and b[1] <= a[1] and b[2] <= a[2]
                    if not (a_le_b or b_le_a):
                        _reject(
                            "unsupported_item",
                            "items.js",
                            f"incomparable equips in slot {slot}: {na!r} vs {nb!r}",
                        )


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
        if event.get("open") is not True:
            _reject("unsupported_shop", where, "openShop must open the shop immediately")
        self.shop_locations[shop_id] = (at, where)

    def _remote_shops(self):
        if not self.shop_defs:
            return
        hidden_never_shown = self.disabled_cells - set(self.remote_show_targets)
        if True not in self.quick_shop_availability:
            for shop_id, (at, loc_where) in self.shop_locations.items():
                if at in hidden_never_shown:
                    continue
                self._add_shop(self.shop_defs[shop_id], loc_where, at, declared=True)
            return

        remote_floors = None
        if len(self.quick_shop_availability) > 1:
            disabled = self.quick_shop_disabled_floors
            if not disabled or not all(
                not self.can_fly_floor.get(fn, (True, True))[0]
                and not self.can_fly_floor.get(fn, (True, True))[1]
                for fn in disabled
            ):
                _reject("unsupported_shop", "data.js firstData.shops", "quick shop availability varies by floor")
            scanned_nums = frozenset(self.floor_numbers[fid] for fid in self.scanned_floors)
            remote_floors = scanned_nums - disabled

        for shop_id, definition in self.shop_defs.items():
            where = f"data.js shop {shop_id}"
            if shop_id in self.explicit_visited_shops:
                if not self.plugins.get("shop"):
                    _reject("unsupported_shop", where, "quick shop requires the standard shop plugin")
                self._add_shop(
                    definition, where, (0, len(self.shops), 0),
                    remote=True, declared=True, remote_floors=remote_floors, unlock_at=None,
                )
            elif shop_id in self.shop_locations:
                at, loc_where = self.shop_locations[shop_id]
                if at in hidden_never_shown:
                    continue
                if not self.plugins.get("shop"):
                    _reject("unsupported_shop", loc_where, "openShop requires the standard shop plugin")
                sname = definition.get("textInList") or definition.get("id") or "商店"
                self._add_event(at, "talk", None, f"开启商店：{sname}")
                if at in self.cell_prereqs:
                    for bit_idx in range(self.cell_prereqs[at].bit_length()):
                        if self.cell_prereqs[at] & (1 << bit_idx):
                            # Preserve remote-show prerequisites if the shop NPC starts hidden
                            pass
                self._add_shop(
                    definition, where, at,
                    remote=True, declared=True, remote_floors=remote_floors, unlock_at=at,
                )

    def _add_shop(self, definition, where, at, *, remote=False, declared=False,
                  remote_floors=None, unlock_at=None):
        if definition.get("item") or definition.get("commonEvent"):
            _reject("unsupported_shop", where, "item shop or common-event shop")
        _executables(definition, where)
        raw_choices = _array(definition.get("choices"), where)
        price_flags = set()
        for raw_c in raw_choices:
            if isinstance(raw_c, dict):
                n_str = re.sub(r"\s+", "", str(raw_c.get("need", "")))
                if ">=" in n_str:
                    m_pf = re.search(r"flag:([\w$]+)", n_str.split(">=", 1)[1])
                    if m_pf:
                        price_flags.add(m_pf.group(1))
        choices = []
        for raw in raw_choices:
            choice = _shop_choice(
                raw, where, self.common, declared=declared,
                enable_level_up=bool(self.flags.get("enableLevelUp")),
                price_flags=frozenset(price_flags),
            )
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
            remote_floors=remote_floors, unlock_at=unlock_at,
        ))
        self.report["shops_count"] += 1

    def _resolve_single_portal(self, at, portal, floor_ids, event_landings, *, kind_label="changeFloor"):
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
        where = f"{kind_label} at {floor_ids[index - 1]} ({x},{y})"
        if not isinstance(floor_id, str) or floor_id not in self.floors:
            _reject("unsupported_portal", where, f"unknown floor {floor_id!r}")
        stair = portal.get("stair")
        if stair in ("upFloor", "downFloor", "flyPoint"):
            coord = self.floors[floor_id].get(stair)
            if coord is None:
                positions = self.stairs.get((self.floor_numbers[floor_id], stair), ())
                if len(positions) == 0:
                    # mota-js changeFloor falls back to current (x, y) when target stair is absent
                    coord = (x, y)
                elif len(positions) == 1:
                    coord = positions[0][1:]
                else:
                    _reject("unsupported_portal", where, f"target {stair}: expected one landing")
        elif stair in (None, ""):
            coord = portal.get("loc") or (x, y)
        elif stair == ":now":
            coord = (x, y)
        else:
            _reject("unsupported_portal", where, f"unsupported stair {stair!r}")
        target = self._position(floor_id, coord, where)
        if target not in self.cells or target in self.free_doors or target in self.special_doors:
            _reject("unsupported_portal", where, f"landing {floor_id} {coord!r} is not clear ground")
        if target in self.events:
            event_landings.append((at, target, where, coord))
        return target

    def _resolve_portals(self):
        floor_ids = list(self.floors)
        event_landings = []
        to_remove = []
        for at, portal in list(self.portals.items()):
            if self.max_floor_num is not None and at[0] == self.max_floor_num:
                raw_fid = portal.get("floorId")
                cur_idx = self.floor_numbers[self.floor_id_by_num[at[0]]] - 1
                if raw_fid == ":next":
                    target_num = cur_idx + 2
                elif raw_fid in self.floor_numbers:
                    target_num = self.floor_numbers[raw_fid]
                else:
                    target_num = None
                if target_num is not None and target_num > self.max_floor_num:
                    self.goals.add(at)
                    to_remove.append(at)
                    continue
            self.portals[at] = self._resolve_single_portal(at, portal, floor_ids, event_landings)
        for at in to_remove:
            self.portals.pop(at, None)
        for at, portal in self.pending_after_battle_portals.items():
            if at in self.events and self.events[at].kind == "monster":
                self.event_dests[at] = self._resolve_single_portal(
                    at, portal, floor_ids, event_landings, kind_label="afterBattle changeFloor"
                )
        if event_landings:
            hero_loc = _object(self.hero.get("loc"), "data.js hero.loc")
            start_pos = self._position(self.first.get("floorId"), (hero_loc.get("x"), hero_loc.get("y")), "start")
            for src_at, target, where, coord in event_landings:
                # Permit landing on a cleared event only if start -> src_at strictly requires clearing target first.
                seen = {start_pos}
                queue = [start_pos]
                reached = False
                while queue:
                    cur = queue.pop()
                    if cur == src_at:
                        reached = True
                        break
                    fn, cx, cy = cur
                    for dx, dy in ((0, -1), (1, 0), (0, 1), (-1, 0)):
                        nxt = (fn, cx + dx, cy + dy)
                        if nxt == target or nxt not in self.cells or target in self.cell_prereqs.get(nxt, ()):
                            continue
                        land = self.portals.get(nxt, nxt)
                        if land == target or land not in self.cells or land in seen:
                            continue
                        seen.add(land)
                        queue.append(land)
                if reached:
                    _reject("unsupported_portal", where, f"landing {target} {coord!r} is reachable before clear")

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
        if self.start_choices:
            meta["start_choices"] = list(self.start_choices)
        if self.fake_wall_shop_cells:
            meta["fake_wall_shop_cells"] = sorted(self.fake_wall_shop_cells)
        if self.fake_wall_item_cells:
            meta["fake_wall_item_cells"] = sorted(self.fake_wall_item_cells)
        if self.pct_stat_choices:
            meta["pct_stat_choices"] = dict(self.pct_stat_choices)
        if self.max_floor_id is not None:
            meta["max_floor_id"] = self.max_floor_id
        if self.difficulty is not None:
            meta["difficulty"] = self.difficulty
        if self.init_bombs > 0:
            meta["init_bombs"] = self.init_bombs
        if self.init_wands > 0:
            meta["init_wands"] = self.init_wands
        key_names = _ALL_KEY_NAMES if self.uses_steel_key else _KEY_NAMES
        has_bombs = self.init_bombs > 0 or self.bomb_items_count > 0
        if has_bombs and self.bomb_spec is not None and self.bomb_spec.pred == "hp_lt":
            bombable_events = {
                pos for pos, ev in self.events.items()
                if ev.kind == "monster" and pos != at
            }
        else:
            bombable_events = (
                {
                    pos for pos in self.bombable_candidates
                    if pos in self.events and self.events[pos].kind == "monster" and pos != at
                }
                if has_bombs
                else None
            )
        need_step_into = bool(
            self.cell_hazards
            or self.pincer_cells
            or self.snipe_enemies
            or self.temp_cell_locks
            or any(src in self.step_into_items for src, _ in self.blocked_moves)
        )
        all_events = list(self.events.values())
        ev_prereqs = dict(self.event_prereqs)
        deferred_spawns = set(self.deferred_spawn_events)
        phased_step_items = set()
        for spawned_ev, req_positions in self.phased_spawn_events:
            phased_idx = len(all_events)
            all_events.append(spawned_ev)
            ev_prereqs[phased_idx] = tuple(req_positions)
            deferred_spawns.add(phased_idx)
            phased_step_items.add(phased_idx)
        step_items = (
            ((self.step_into_items & self.events.keys()) | phased_step_items)
            if need_step_into
            else None
        )
        step_trigs = (self.step_into_triggers & self.events.keys()) if need_step_into else None
        b_choices = {pos: opts for pos, opts in self.battle_choices.items() if pos in self.events} or None
        win_w_bonus = self.win_wand_bonus_at.get(at, 0)
        cross_targets = [
            pos for pos, eid in self.enemy_id_at.items()
            if eid in self.cross_target_ids and pos in self.events
        ]
        atk_double_rules = []
        for r_item, t_eids in self.relic_atk_double_rules.items():
            r_ev_idxs = [
                idx for idx, ev in enumerate(all_events)
                if ev.kind == "item" and ev.value == r_item
            ]
            t_ev_idxs = [
                idx for idx, ev in enumerate(all_events)
                if ev.kind == "monster" and self.enemy_id_at.get(ev.at) in t_eids
            ]
            if r_ev_idxs and t_ev_idxs:
                atk_double_rules.append((tuple(r_ev_idxs), tuple(t_ev_idxs)))
        return StaticTowerIR(
            str(self.first.get("title") or self.report["name"]), self.cells, self.portals,
            all_events, self.initial, at, at, objective=mode,
            gate_at=self.gate_at, sentry_events=self.sentry_events,
            shops=self.shops, key_names=key_names, metadata=meta,
            event_prereqs=ev_prereqs,
            cell_prereqs=self.cell_prereqs,
            enemy_mutations=self.enemy_mutations,
            cell_hazards=self.cell_hazards or None,
            step_into_items=step_items or None,
            step_into_triggers=step_trigs or None,
            bombable_events=bombable_events or None,
            event_dests=self.event_dests or None,
            blocked_moves=self.blocked_moves or None,
            battle_choices=b_choices,
            wand_heal=self.wand_heal,
            win_wand_bonus=win_w_bonus,
            hatred_step=self.hatred_step,
            hatred_halve=self.hatred_halve,
            init_hatred=self.init_hatred,
            pincer_cells=self.pincer_cells or None,
            between_ceil=bool(self.flags.get("betweenAttackCeil")),
            between_max=bool(self.flags.get("betweenAttackMax")),
            snipe_enemies=self.snipe_enemies or None,
            snipe_static_blocks=self.snipe_static_blocks or None,
            snipe_check_move=not self.is_legacy_v26,
            tool_defs=self.tool_defs or None,
            spatial_tool_defs=self.spatial_tool_defs or None,
            bomb_spec=self.bomb_spec,
            floor_dims=self.floor_dims or None,
            fly_blocked_cells=self.fly_blocked_cells or None,
            airwall_cells=self.airwall_cells or None,
            temp_cell_locks=self.temp_cell_locks or None,
            cross_events=self.cross_positions or None,
            cross_targets=cross_targets or None,
            atk_double_rules=atk_double_rules or None,
            deferred_spawn_events=deferred_spawns or None,
            conditional_enemy_mutations=self.conditional_enemy_mutations or None,
            event_forbid_prereqs=self.event_forbid_prereqs or None,
            trade_tool_deltas=self.trade_tool_deltas or None,
            magic_immune_set_cells=self.magic_immune_set_cells or None,
            magic_immune_clear_cells=self.magic_immune_clear_cells or None,
            magic_immune_init=bool(self.magic_immune_flag and self.hero_flags.get(self.magic_immune_flag)),
            fly_edges=self.fly_edges or None,
        )


def _scan(project_dir, difficulty=None, *, keep_post_win=False, max_floor_id=None):
    project = _Project(project_dir, difficulty=difficulty)
    report = project.report
    try:
        project.scan(keep_post_win=keep_post_win, max_floor_id=max_floor_id)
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
        report["shops_count"] = len(project.shops)
        if project.shops:
            tier = "S1_classic_static"
            reasons.append(f"shops={len(project.shops)}")
        active_lavanets = sum(1 for base_d, _ in project.cell_hazards.values() if base_d > 0)
        active_zones = len({m_pos for _, z_list in project.cell_hazards.values() for m_pos, _ in z_list})
        total_bombs = project.init_bombs + project.bomb_items_count
        s2_tags = []
        if active_lavanets:
            s2_tags.append(f"lavaNet={active_lavanets}")
        if active_zones:
            s2_tags.append(f"zone={active_zones}")
        if total_bombs:
            s2_tags.append(f"bombs={total_bombs}")
        if project.event_dests:
            s2_tags.append(f"afterBattle_teleport={len(project.event_dests)}")
        if project.one_way_cells:
            s2_tags.append(f"oneWay={len(project.one_way_cells)}")
        if project.battle_choices:
            s2_tags.append(f"addPoint={len(project.battle_choices)}")
        total_wands = project.init_wands + project.wand_items_count
        if total_wands:
            s2_tags.append(f"lifeWand={total_wands}")
        if project.pincer_cells:
            s2_tags.append(f"pincer={len(project.pincer_cells)}")
        if project.hatred_enemy_count and (project.hatred_step > 0 or project.init_hatred > 0):
            s2_tags.append(f"hatred={project.hatred_enemy_count}")
        if project.snipe_enemies:
            s2_tags.append(f"snipe={len(project.snipe_enemies)}")
        if project.self_destruct_count:
            s2_tags.append(f"selfDestruct={project.self_destruct_count}")
        if project.tool_defs:
            s2_tags.append(f"tools={len(project.tool_defs)}")
        if project.spatial_tool_defs:
            s2_tags.append(f"spatialTools={len(project.spatial_tool_defs)}")
        if s2_tags:
            tier = "S2_spatial_or_tool_static"
            reasons.extend(s2_tags)
        if not project.goals:
            reasons.append("explicit_objective_required")
    report.update(tier=tier, reasons=reasons, tier_reasons=reasons, gimmick_reasons=gimmicks)
    return project


def screen_h5mota_project(project_dir):
    """Screen a game root or its project/ directory and report static-model blockers."""
    return _scan(project_dir).report


def load_h5mota(project_dir, objective="auto", difficulty=None, *, max_floor_id=None):
    """Import a static project. Use a win event or a (floorId, x, y) target.

    'reach_goal' and 'full_clear' select the IR mode for an in-project win.
    Portals model manual step-by-step movement and the replay is an IR replay.
    """
    keep_post_win = isinstance(objective, (list, tuple)) and len(objective) == 3
    project = _scan(project_dir, difficulty=difficulty, keep_post_win=keep_post_win, max_floor_id=max_floor_id)
    if project.report["gimmick_reasons"]:
        raise UnsupportedTowerError(project.report["gimmick_reasons"][0])
    return project.tower(objective)

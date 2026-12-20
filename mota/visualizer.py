"""Zero-dependency offline interactive HTML route visualizer for Magic Tower replays.

Supports two decoupled rendering tiers:
1. Tier 1 (Default, 100% pure code, zero external assets): Built-in classic pixel/vector
   SVG sprites (brick walls, stone floors, stairs, 4-color doors & keys, faceted gems,
   tiered potion flasks, swords/shields, shop shrines, 10 monster archetypes, 4-direction
   armored hero) + real-time monster battle damage & critical ATK breakpoint overlays.
2. Tier 2 (Optional export-time local sprite extraction via ``asset_dir`` / ``--game-dir``):
   Crops only the used 32x32 / 32x48 tiles from a local unpacked H5mota (``mota-js``) or
   RMXP (LightQ / 7630) directory into deduplicated ``data:image/png;base64,...`` entries
   inside the generated HTML, keeping the repository and unit tests 100% asset-free.
"""
import argparse
import base64
from collections import Counter
from hashlib import sha1
import html
from io import BytesIO
import json
import os
from pathlib import Path

from .paths import PROJECT_ROOT

try:
    from PIL import Image
except ImportError:  # pragma: no cover - graceful fallback when Pillow is absent
    Image = None


# Official RPG Maker XP 48-entry autotile quarter-tile table (0-indexed into 6x8 16x16 grid).
_RMXP_AUTOTILE_QUARTERS = (
    (26, 27, 32, 33), (4, 27, 32, 33), (26, 5, 32, 33), (4, 5, 32, 33),
    (26, 27, 32, 11), (4, 27, 32, 11), (26, 5, 32, 11), (4, 5, 32, 11),
    (26, 27, 10, 33), (4, 27, 10, 33), (26, 5, 10, 33), (4, 5, 10, 33),
    (26, 27, 10, 11), (4, 27, 10, 11), (26, 5, 10, 11), (4, 5, 10, 11),
    (24, 25, 30, 31), (24, 5, 30, 31), (24, 25, 30, 11), (24, 5, 30, 11),
    (14, 15, 20, 21), (14, 15, 20, 11), (14, 15, 10, 21), (14, 15, 10, 11),
    (28, 29, 34, 35), (28, 29, 10, 35), (4, 29, 34, 35), (4, 29, 10, 35),
    (38, 39, 44, 45), (4, 39, 44, 45), (38, 5, 44, 45), (4, 5, 44, 45),
    (24, 29, 30, 35), (14, 15, 44, 45), (12, 13, 18, 19), (12, 13, 18, 11),
    (16, 17, 22, 23), (16, 17, 10, 23), (40, 41, 46, 47), (4, 41, 46, 47),
    (36, 37, 42, 43), (36, 5, 42, 43), (12, 17, 18, 23), (12, 13, 42, 43),
    (36, 41, 42, 47), (16, 17, 46, 47), (12, 17, 42, 47), (0, 1, 6, 7),
)

_DIR_CN_TO_KEY = {"下": "down", "左": "left", "右": "right", "上": "up"}


def _pos3(raw, default=(0, 0, 0)):
    if raw is None or len(raw) < 3:
        return default
    return int(raw[0]), int(raw[1]), int(raw[2])


def _safe_json_for_script(obj):
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    return (
        raw.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _serialize_enemy_tuple(val):
    """Serialize StaticTowerIR enemy tuple into compact JSON list for live browser combat math."""
    if not isinstance(val, (tuple, list)) or len(val) < 7:
        return None
    hp = int(val[0])
    atk = int(val[1])
    dfn = int(val[2])
    exp = int(val[3])
    first = 1 if val[4] else 0
    magic = 1.0 if val[5] is True else (0.0 if val[5] is False else float(val[5]))
    hits = int(val[6])
    solid = int(val[7]) if len(val) >= 8 else 0
    gold = int(val[8]) if len(val) >= 9 else 0
    extra = list(val[9]) if len(val) >= 10 and val[9] else []
    return [hp, atk, dfn, exp, first, magic, hits, solid, gold, extra]


def _describe_event_value(ev, key_names):
    kind = ev.kind
    val = ev.value
    if kind == "hp" and isinstance(val, (int, float)):
        return f"HP +{int(val)}"
    if kind == "gold" and isinstance(val, (int, float)):
        return f"金币 +{int(val)}"
    if kind == "lp" and isinstance(val, (int, float)):
        return f"属性点 +{int(val)}"
    if kind == "toll" and isinstance(val, (int, float)):
        return f"过路费 -{int(val)} 金币"
    if kind == "stat" and isinstance(val, (tuple, list)) and val:
        stat_labels = {2: "攻", 3: "防", 5: "魔防"}
        if isinstance(val[0], (tuple, list)) or (len(val) == 2 and isinstance(val[0], int) and val[0] in stat_labels):
            pairs = val if isinstance(val[0], (tuple, list)) else (val,)
            parts = []
            for item in pairs:
                if isinstance(item, (tuple, list)) and len(item) >= 2 and isinstance(item[0], int):
                    sid, gain = item[0], item[1]
                    if gain:
                        lbl = stat_labels.get(sid, f"属性{sid}")
                        parts.append(f"{lbl}{'+' if gain > 0 else ''}{gain}")
            return " / ".join(parts) or "属性提升"
        if len(val) >= 3:
            parts = []
            if val[0]:
                parts.append(f"攻+{val[0]}")
            if val[1]:
                parts.append(f"防+{val[1]}")
            if val[2]:
                parts.append(f"魔防+{val[2]}")
            if len(val) >= 4 and val[3]:
                parts.append(f"HP+{val[3]}")
            return " / ".join(parts) or "属性提升"
    if kind == "equip" and isinstance(val, (tuple, list)) and len(val) >= 4:
        parts = [f"槽位#{val[0]}"]
        if val[1]:
            parts.append(f"攻+{val[1]}")
        if val[2]:
            parts.append(f"防+{val[2]}")
        if val[3]:
            parts.append(f"魔防+{val[3]}")
        return " ".join(parts)
    if kind == "key":
        if isinstance(val, int):
            kn = key_names[val] if 0 <= val < len(key_names) else f"钥匙{val}"
            return f"{kn}钥匙 +1"
        if isinstance(val, (tuple, list)):
            pairs = val if (val and isinstance(val[0], (tuple, list))) else (val,)
            parts = []
            for item in pairs:
                if isinstance(item, (tuple, list)) and len(item) >= 2:
                    c, q = int(item[0]), int(item[1])
                    kn = key_names[c] if 0 <= c < len(key_names) else f"钥匙{c}"
                    parts.append(f"{kn}钥匙{'+' if q >= 0 else ''}{q}")
            return " ".join(parts)
    if kind == "door" and isinstance(val, int):
        if val < 0:
            return "机关门/事件门"
        kn = key_names[val] if 0 <= val < len(key_names) else f"#{val}"
        return f"消耗 1 把{kn}钥匙"
    if kind == "breakable":
        return "可破除障碍（破墙镐/破冰镐/雪花/地震）"
    if kind == "bomb":
        cnt = int(val) if isinstance(val, (int, float)) else 1
        return f"炸弹 +{cnt}"
    if kind == "wand":
        cnt = int(val) if isinstance(val, (int, float)) else 1
        return f"生命魔杖 +{cnt}"
    if kind == "tool":
        return "空间/功能道具"
    if kind == "pct_stat" and isinstance(val, (tuple, list)):
        if len(val) >= 4:
            atk_p = round(100 * val[0] / val[1]) if val[1] else 0
            def_p = round(100 * val[2] / val[3]) if val[3] else 0
            return f"百分比祝福（攻 +{atk_p}% / 防 +{def_p}%）"
        if len(val) >= 2:
            return f"百分比祝福（攻 {val[0]}% / 防 {val[1]}%）"
    if kind == "stat_reset":
        return "剧情属性重置"
    if kind == "gauntlet":
        return "连续战斗事件"
    if kind == "trade":
        return "NPC 交易/交换"
    return ""


def _infer_icon_hint(kind, name, value=None):
    """Map an IR event into a rich semantic Tier-1 built-in sprite key."""
    nm = str(name or "")
    if kind == "door":
        if isinstance(value, int):
            if value == 0 or "黄" in nm:
                return "door-yellow"
            if value == 1 or "蓝" in nm:
                return "door-blue"
            if value == 2 or "红" in nm:
                return "door-red"
            if value == 3 or "绿" in nm:
                return "door-green"
            if value == 4 or "铁" in nm:
                return "door-steel"
            if value < 0:
                return "door-special"
        for kw, key in (("黄", "door-yellow"), ("蓝", "door-blue"), ("红", "door-red"),
                        ("绿", "door-green"), ("铁", "door-steel")):
            if kw in nm:
                return key
        return "door-special"

    if kind == "key":
        cidx = value if isinstance(value, int) else (
            value[0][0] if isinstance(value, (tuple, list)) and value and isinstance(value[0], (tuple, list))
            else (value[0] if isinstance(value, (tuple, list)) and value else -1)
        )
        if isinstance(value, (tuple, list)) and len(value) > 1 and isinstance(value[0], (tuple, list)):
            return "key-bundle"
        if cidx == 0 or "黄" in nm:
            return "key-yellow"
        if cidx == 1 or "蓝" in nm:
            return "key-blue"
        if cidx == 2 or "红" in nm:
            return "key-red"
        if cidx == 3 or "绿" in nm:
            return "key-green"
        return "key-steel"

    if kind == "equip":
        if "盾" in nm or (isinstance(value, (tuple, list)) and len(value) >= 3 and value[2] > value[1]):
            return "shield"
        return "sword"

    if kind == "stat":
        if "剑" in nm or "刀" in nm or "杖" in nm:
            return "sword"
        if "盾" in nm or "甲" in nm or "铠" in nm:
            return "shield"
        if isinstance(value, (tuple, list)) and value:
            if isinstance(value[0], (tuple, list)) or (
                len(value) == 2 and isinstance(value[0], int) and value[0] in (2, 3, 5)
            ):
                pairs = value if isinstance(value[0], (tuple, list)) else (value,)
                gains = {2: 0, 3: 0, 5: 0}
                for item in pairs:
                    if isinstance(item, (tuple, list)) and len(item) >= 2 and item[0] in gains:
                        gains[item[0]] += item[1]
                nonzero = sum(1 for g in gains.values() if g)
                if nonzero >= 2:
                    return "gem-all"
                if gains[2] > 0:
                    return "gem-red"
                if gains[3] > 0:
                    return "gem-blue"
                if gains[5] > 0:
                    return "gem-green"
            elif len(value) >= 3:
                nonzero = sum(1 for x in value[:3] if x)
                if nonzero >= 2:
                    return "gem-all"
                if value[0] > 0:
                    return "gem-red"
                if value[1] > 0:
                    return "gem-blue"
                if value[2] > 0:
                    return "gem-green"
        if "蓝" in nm or "防" in nm:
            return "gem-blue"
        if "绿" in nm or "魔" in nm:
            return "gem-green"
        return "gem-red"

    if kind == "hp":
        amt = int(value) if isinstance(value, (int, float)) else 0
        if "绿" in nm or amt >= 1200:
            return "potion-green"
        if "黄" in nm or amt >= 500:
            return "potion-yellow"
        if "蓝" in nm or amt >= 200:
            return "potion-blue"
        return "potion-red"

    if kind in ("gold", "toll"):
        return "coin"
    if kind == "goal":
        return "goal"
    if kind == "shop":
        return "shop"
    if kind == "breakable":
        return "wall-break"
    if kind == "bomb":
        return "tool-bomb"
    if kind == "wand":
        return "tool-wand"
    if kind == "tool":
        if any(k in nm for k in ("镐", "雪花", "地震", "破")):
            return "tool-pickaxe"
        if any(k in nm for k in ("飞", "跳", "楼", "翼")):
            return "tool-fly"
        if "钥匙" in nm:
            return "key-bundle"
        return "tool-item"
    if kind == "pct_stat":
        return "gem-all"
    if kind == "stat_reset":
        return "portal"
    if kind == "gauntlet":
        return "mon-boss"
    if kind == "monster":
        # Archetype + color tint solved on client or via semantic key
        if any(k in nm for k in ("魔王", "魔龙", "血影", "章鱼", "魔神", "教皇", "大法师", "冥灵", "死灵")):
            return "mon-boss"
        if "蝠" in nm or "吸血鬼" in nm:
            return "mon-bat"
        if "骷髅" in nm:
            return "mon-skeleton"
        if "丧尸" in nm or "僵尸" in nm or "幽灵" in nm or "鬼" in nm:
            return "mon-zombie"
        if any(k in nm for k in ("法师", "巫师", "祭司", "术士", "魔导", "衣")):
            return "mon-wizard"
        if "骑士" in nm or "队长" in nm:
            return "mon-knight"
        if "剑" in nm or "武士" in nm:
            return "mon-swordsman"
        if "石" in nm or "岩" in nm:
            return "mon-golem"
        if any(k in nm for k in ("卫兵", "守卫", "兵", "战士", "警卫")):
            return "mon-guard"
        if "莱姆" in nm or "球" in nm:
            return "mon-slime"
        return "mon-guard"

    return "npc"


class _SpritePool:
    """Deduplicate RGBA Pillow images into compact base64 PNG data URIs."""

    def __init__(self):
        self.sprites = {}
        self._digest_to_id = {}

    def add(self, img):
        if img is None:
            return None
        rgba = img.convert("RGBA")
        # Skip completely transparent tiles so underlying CSS/ground shows cleanly
        extrema = rgba.getextrema()
        if extrema and extrema[3][1] == 0:
            return None
        buf = BytesIO()
        rgba.save(buf, format="PNG", optimize=True)
        raw = buf.getvalue()
        digest = sha1(raw).hexdigest()[:12]
        sid = self._digest_to_id.get(digest)
        if sid is None:
            sid = f"s{len(self.sprites)}"
            self._digest_to_id[digest] = sid
            b64 = base64.b64encode(raw).decode("ascii")
            self.sprites[sid] = f"data:image/png;base64,{b64}"
        return sid


def _case_map(directory):
    try:
        return {e.name.lower(): Path(e.path) for e in os.scandir(directory)}
    except OSError:
        return {}


def _find_graphic_file(folder, stem):
    if not folder or not stem:
        return None
    cmap = _case_map(folder)
    low = stem.lower()
    if low in cmap and cmap[low].is_file():
        return cmap[low]
    for ext in (".png", ".jpg", ".jpeg", ".bmp", ".gif"):
        cand = cmap.get(low + ext)
        if cand is not None and cand.is_file():
            return cand
    return None


def _apply_rmxp_hue(img, hue):
    """Rotate RGBA sprite hue by `hue` degrees (0..359) matching RGSS Bitmap#hue_change."""
    if img is None:
        return None
    deg = int(hue or 0) % 360
    if deg == 0:
        return img
    rgba = img.convert("RGBA")
    shift = int(round(deg * 256.0 / 360.0)) & 0xFF
    if shift == 0:
        return rgba
    r, g, b, a = rgba.split()
    h, s, v = Image.merge("RGB", (r, g, b)).convert("HSV").split()
    h = h.point(lambda x, _s=shift: (x + _s) & 0xFF)
    nr, ng, nb = Image.merge("HSV", (h, s, v)).convert("RGB").split()
    return Image.merge("RGBA", (nr, ng, nb, a))


def _render_rmxp_autotile(sheet_img, pattern):
    """Compose a 32x32 RMXP autotile from a 96x128 / 384x128 / 32x32 autotile sheet."""
    if sheet_img is None:
        return None
    w, h = sheet_img.size
    if h <= 32:
        return sheet_img.crop((0, 0, min(32, w), h)).convert("RGBA")
    pat = max(0, min(47, int(pattern)))
    quarters = _RMXP_AUTOTILE_QUARTERS[pat]
    out = Image.new("RGBA", (32, 32), (0, 0, 0, 0))
    offsets = ((0, 0), (16, 0), (0, 16), (16, 16))
    for q_idx, (dx, dy) in zip(quarters, offsets):
        sx = (q_idx % 6) * 16
        sy = (q_idx // 6) * 16
        if sx + 16 <= w and sy + 16 <= h:
            out.paste(sheet_img.crop((sx, sy, sx + 16, sy + 16)), (dx, dy))
    return out


def _autotile_pattern_from_neighbors(same_fn, x, y):
    """Compute standard RMXP 0..47 autotile pattern index from 8-neighbor predicate."""
    n = bool(same_fn(x, y - 1))
    e = bool(same_fn(x + 1, y))
    s = bool(same_fn(x, y + 1))
    w = bool(same_fn(x - 1, y))
    ne = bool(n and e and same_fn(x + 1, y - 1))
    se = bool(s and e and same_fn(x + 1, y + 1))
    sw = bool(s and w and same_fn(x - 1, y + 1))
    nw = bool(n and w and same_fn(x - 1, y - 1))

    card = (1 if n else 0) | (2 if e else 0) | (4 if s else 0) | (8 if w else 0)
    if card == 15:
        c = (0 if nw else 1) | (0 if ne else 2) | (0 if se else 4) | (0 if sw else 8)
        return c
    if card == 14:  # E, S, W (missing N -> top edge 20..23)
        return 20 + ((0 if se else 1) | (0 if sw else 2))
    if card == 13:  # N, S, W (missing E -> right edge 24..27)
        return 24 + ((0 if sw else 1) | (0 if nw else 2))
    if card == 11:  # N, E, W (missing S -> bottom edge 28..31)
        return 28 + ((0 if nw else 1) | (0 if ne else 2))
    if card == 7:  # N, E, S (missing W -> left edge 16..19)
        return 16 + ((0 if ne else 1) | (0 if se else 2))
    if card == 5:  # N, S vertical corridor
        return 32
    if card == 10:  # E, W horizontal corridor
        return 33
    if card == 6:  # E, S (top-left corner)
        return 34 if se else 35
    if card == 12:  # S, W (top-right corner)
        return 36 if sw else 37
    if card == 9:  # N, W (bottom-right corner)
        return 38 if nw else 39
    if card == 3:  # N, E (bottom-left corner)
        return 40 if ne else 41
    if card == 4:  # only S (top cap)
        return 42
    if card == 2:  # only E (left cap)
        return 43
    if card == 1:  # only N (bottom cap)
        return 44
    if card == 8:  # only W (right cap)
        return 45
    return 47


def _resolve_h5_asset_candidate(cand: Path) -> Path:
    """If cand is a text-only h5_corpus/h5mota_<id> dir, prefer local full sprites in 魔塔大集合/h5mota/<id>."""
    if not cand.is_dir():
        return cand
    proj_check = cand / "project" if (cand / "project").is_dir() else cand
    if (proj_check / "materials").is_dir() or (proj_check / "images").is_dir():
        return cand
    for p in reversed(cand.parts):
        if p.startswith("h5mota_"):
            tid = p[len("h5mota_"):]
            alt = PROJECT_ROOT / "魔塔大集合" / "h5mota" / tid
            alt_candidates = [alt]
            if alt.is_dir():
                try:
                    alt_candidates.extend(
                        sub for sub in sorted(alt.iterdir()) if sub.is_dir()
                    )
                except OSError:
                    pass
            for ac in alt_candidates:
                alt_proj = ac / "project" if (ac / "project").is_dir() else ac
                if (alt_proj / "materials").is_dir() or (alt_proj / "images").is_dir():
                    return ac
            break
    return cand


def _resolve_asset_dir(tower, asset_dir):
    if asset_dir is None:
        return None
    if str(asset_dir).lower() == "auto":
        if tower is None:
            return None
        src = str(tower.metadata.get("source") or tower.metadata.get("project_dir") or "")
        if src.startswith("lightq_"):
            cand = PROJECT_ROOT / "光明崎岖第二公测版"
            return cand if cand.is_dir() else None
        if src:
            cand = Path(src)
            if cand.is_dir():
                return _resolve_h5_asset_candidate(cand)
        return None
    cand = Path(asset_dir)
    if not cand.exists():
        return None
    return _resolve_h5_asset_candidate(cand)


def _extract_h5_sprites(proj_dir, tower, floors, pool):
    """Extract native 32x32 / 32x48 sprites from a local mota-js project directory."""
    from .adapters.h5mota import _array, _object, _parse_source

    icons_path = proj_dir / "icons.js"
    maps_path = proj_dir / "maps.js"
    data_path = proj_dir / "data.js"
    enemys_path = proj_dir / "enemys.js"
    if not (icons_path.is_file() and maps_path.is_file() and data_path.is_file()):
        return None

    icons = _object(_parse_source(icons_path.read_text(encoding="utf-8-sig"), "icons.js", "icons"), "icons.js")
    maps_cfg = _object(_parse_source(maps_path.read_text(encoding="utf-8-sig"), "maps.js", "maps"), "maps.js")
    data_cfg = _object(_parse_source(data_path.read_text(encoding="utf-8-sig"), "data.js", "data"), "data.js")
    enemys_cfg = (
        _object(_parse_source(enemys_path.read_text(encoding="utf-8-sig"), "enemys.js", "enemys"), "enemys.js")
        if enemys_path.is_file()
        else {}
    )

    mat_dir = proj_dir / "materials"
    img_dir = proj_dir / "images"
    auto_dir = proj_dir / "autotiles"
    sheets = {}
    for sname in ("terrains", "items", "enemys", "npcs", "animates", "enemy48", "npc48"):
        p = _find_graphic_file(mat_dir, sname)
        if p is not None:
            sheets[sname] = Image.open(p).convert("RGBA")

    autotile_imgs = {}
    if auto_dir.is_dir():
        for p in auto_dir.iterdir():
            if p.is_file() and p.suffix.lower() in (".png", ".jpg", ".bmp"):
                autotile_imgs[p.stem] = Image.open(p).convert("RGBA")

    # Ground base image
    ground_img = None
    for gp in (_find_graphic_file(mat_dir, "ground"), _find_graphic_file(img_dir, "ground")):
        if gp is not None:
            ground_img = Image.open(gp).convert("RGBA").crop((0, 0, 32, 32))
            break
    if ground_img is None and "terrains" in sheets:
        g_idx = int((icons.get("terrains") or {}).get("ground", 0))
        ground_img = sheets["terrains"].crop((0, g_idx * 32, 32, (g_idx + 1) * 32))
    if ground_img is None:
        ground_img = Image.new("RGBA", (32, 32), (28, 34, 48, 255))

    # Hero 4-direction sprites
    hero_sprites = {}
    hero_file = None
    declared_imgs = (data_cfg.get("main") or {}).get("images") or []
    for cand_name in ("hero", "brave"):
        if any(cand_name in str(x) for x in declared_imgs):
            hero_file = _find_graphic_file(img_dir, cand_name)
            if hero_file:
                break
    if hero_file is None:
        hero_file = _find_graphic_file(img_dir, "hero") or _find_graphic_file(img_dir, "brave")
    if not sheets and not autotile_imgs and hero_file is None:
        return None
    if hero_file is not None:
        himg = Image.open(hero_file).convert("RGBA")
        hw, hh = himg.size
        hero_meta = icons.get("hero") or {}
        cw = max(16, hw // 4)
        ch = int(hero_meta.get("height") or (hh // 4))
        if ch * 4 > hh:
            ch = max(16, hh // 4)
        for dkey, def_row in (("down", 0), ("left", 1), ("right", 2), ("up", 3)):
            dinfo = hero_meta.get(dkey) if isinstance(hero_meta.get(dkey), dict) else {}
            row = int(dinfo.get("loc", def_row))
            col = int(dinfo.get("stop", 0))
            if (col + 1) * cw <= hw and (row + 1) * ch <= hh:
                sid = pool.add(himg.crop((col * cw, row * ch, (col + 1) * cw, (row + 1) * ch)))
                if sid:
                    hero_sprites[dkey] = sid

    def crop_icon(cls_name, item_id, autotile_pat=47):
        if cls_name == "autotile":
            aimg = autotile_imgs.get(item_id) or autotile_imgs.get("autotile")
            return _render_rmxp_autotile(aimg, autotile_pat)
        sheet = sheets.get(cls_name)
        cls_map = icons.get(cls_name)
        if sheet is None or not isinstance(cls_map, dict) or item_id not in cls_map:
            return None
        idx = int(cls_map[item_id])
        th = 48 if cls_name in ("enemy48", "npc48") else 32
        if (idx + 1) * th > sheet.height:
            return None
        return sheet.crop((0, idx * th, min(32, sheet.width), (idx + 1) * th))

    # Map enemy display name / stats -> (cls, enemy_id) for mutated enemies (e.g. 24F 魔龙 -> 血影)
    enemy_icon_by_id = {}
    enemy_icon_by_name = {}
    for eid_key, edata in enemys_cfg.items():
        cls_e = "enemy48" if eid_key in (icons.get("enemy48") or {}) else "enemys"
        enemy_icon_by_id[eid_key] = (cls_e, eid_key)
        if isinstance(edata, dict) and edata.get("name"):
            enemy_icon_by_name.setdefault(str(edata["name"]), (cls_e, eid_key))

    num_to_block = {}
    for k, blk in maps_cfg.items():
        if isinstance(blk, dict) and "cls" in blk and "id" in blk:
            try:
                num_to_block[int(k)] = (str(blk["cls"]), str(blk["id"]))
            except ValueError:
                pass

    floor_ids_meta = (tower.metadata.get("floor_ids") if tower is not None else None) or {}
    num_to_fid = {int(v): str(k) for k, v in floor_ids_meta.items()}
    if not num_to_fid:
        fids = _array((data_cfg.get("main") or {}).get("floorIds") or [], "data.js")
        num_to_fid = {i + 1: str(fid) for i, fid in enumerate(fids)}

    event_pos_set = { (int(e.at[0]), int(e.at[1]), int(e.at[2])) for e in (tower.events if tower else ()) }
    shop_pos_set = {
        (int(s.at[0]), int(s.at[1]), int(s.at[2]))
        for s in (tower.shops if tower else ()) if not s.remote
    }
    portal_src_set = { (int(p[0]), int(p[1]), int(p[2])) for p in (tower.portals if tower else {}) }
    walkable_set = { (int(c[0]), int(c[1]), int(c[2])) for c in (tower.cells if tower else ()) }

    for f_key, fdata in floors.items():
        fnum = int(fdata["floor"])
        fid = num_to_fid.get(fnum)
        if not fid:
            continue
        fpath = proj_dir / "floors" / f"{fid}.js"
        if not fpath.is_file():
            continue
        f_obj = _object(
            _parse_source(fpath.read_text(encoding="utf-8-sig"), fpath.name, "floor", floor_id=fid),
            fpath.name,
        )
        ftitle = str(f_obj.get("title") or f_obj.get("name") or fid)
        fdata["title"] = f"{ftitle} ({fid})" if ftitle != fid else fid

        def_ground_id = str(f_obj.get("defaultGround") or "ground")
        f_ground = crop_icon("terrains", def_ground_id) if def_ground_id != "ground" else None
        base_tile = f_ground if f_ground is not None else ground_img

        raw_map = f_obj.get("map") or []
        raw_bg = f_obj.get("bgmap") or []

        def get_grid_num(grid, gx, gy):
            if 0 <= gy < len(grid):
                row = grid[gy]
                if isinstance(row, list) and 0 <= gx < len(row):
                    val = row[gx]
                    return int(val) if isinstance(val, (int, float)) else 0
            return 0

        if raw_map:
            map_h = len(raw_map)
            map_w = max((len(r) for r in raw_map if isinstance(r, list)), default=0)
            if map_w > 0 and map_h > 0:
                max_x = min(fdata["min_x"] + fdata["width"] - 1, map_w - 1)
                max_y = min(fdata["min_y"] + fdata["height"] - 1, map_h - 1)
                fdata["min_x"] = min(fdata["min_x"], max_x)
                fdata["min_y"] = min(fdata["min_y"], max_y)
                fdata["width"] = max_x - fdata["min_x"] + 1
                fdata["height"] = max_y - fdata["min_y"] + 1

        min_x, min_y = fdata["min_x"], fdata["min_y"]
        width, height = fdata["width"], fdata["height"]

        ev_lookup = {}
        for ev in fdata["events"]:
            ev_lookup.setdefault((ev["x"], ev["y"]), ev)
        sh_lookup = {(sh["x"], sh["y"]): sh for sh in fdata["shops"]}

        bg_grid = []
        for dy in range(height):
            y = min_y + dy
            row_sids = []
            for dx in range(width):
                x = min_x + dx
                cell_img = base_tile.copy()

                bg_num = get_grid_num(raw_bg, x, y)
                if bg_num and bg_num in num_to_block:
                    b_cls, b_id = num_to_block[bg_num]
                    b_crop = crop_icon(b_cls, b_id)
                    if b_crop is not None:
                        if b_crop.height > 32:
                            b_crop = b_crop.crop((0, b_crop.height - 32, 32, b_crop.height))
                        cell_img.alpha_composite(b_crop)

                m_num = get_grid_num(raw_map, x, y)
                pos3 = (fnum, x, y)
                if m_num and m_num in num_to_block:
                    m_cls, m_id = num_to_block[m_num]
                    pat = 47
                    if m_cls == "autotile":
                        pat = _autotile_pattern_from_neighbors(
                            lambda nx, ny, _n=m_num: get_grid_num(raw_map, nx, ny) == _n,
                            x,
                            y,
                        )
                    m_crop = crop_icon(m_cls, m_id, autotile_pat=pat)
                    if pos3 in event_pos_set and (x, y) in ev_lookup:
                        ev_obj = ev_lookup[(x, y)]
                        if m_crop is not None:
                            ev_obj["sprite"] = pool.add(m_crop)
                        if pos3 not in walkable_set and ev_obj.get("kind") != "breakable" and m_crop is not None:
                            bc = m_crop.crop((0, m_crop.height - 32, 32, m_crop.height)) if m_crop.height > 32 else m_crop
                            cell_img.alpha_composite(bc)
                    elif pos3 in shop_pos_set and (x, y) in sh_lookup:
                        if m_crop is not None:
                            sh_lookup[(x, y)]["sprite"] = pool.add(m_crop)
                    elif pos3 in portal_src_set or pos3 not in walkable_set or m_cls == "terrains":
                        if m_crop is not None:
                            if m_crop.height > 32:
                                m_crop = m_crop.crop((0, m_crop.height - 32, 32, m_crop.height))
                            cell_img.alpha_composite(m_crop)

                row_sids.append(pool.add(cell_img))
            bg_grid.append(row_sids)
        fdata["bg_grid"] = bg_grid

        # Attach sprites for enemy mutations (e.g. sealed boss -> weakened boss)
        for ev_obj in fdata["events"]:
            if ev_obj.get("sprite") is None and ev_obj["kind"] == "monster":
                pair = enemy_icon_by_id.get(ev_obj.get("raw_name")) or enemy_icon_by_name.get(ev_obj["name"])
                if pair:
                    ev_obj["sprite"] = pool.add(crop_icon(*pair))
            for mut in ev_obj.get("mutations") or ():
                pair = enemy_icon_by_name.get(mut.get("name"))
                if pair:
                    mut["sprite"] = pool.add(crop_icon(*pair))

    return {"engine": "h5mota", "hero_sprites": hero_sprites}


def _extract_rmxp_sprites(game_dir, tower, floors, pool):
    """Extract native 32x32 / character sprites from an unpacked RMXP tower directory."""
    from .rgss import load, string

    top = _case_map(game_dir)
    data_dir = top.get("data")
    gfx_dir = top.get("graphics")
    if data_dir is None or gfx_dir is None:
        return None

    dmap = _case_map(data_dir)
    gmap = _case_map(gfx_dir)
    ts_dir = gmap.get("tilesets")
    auto_dir = gmap.get("autotiles")
    char_dir = gmap.get("characters")

    # Respect Game.ini Scripts=Data\Script.rxdata (singular modded RGSS, e.g. LightQ) vs standard plural
    prefer_singular = False
    ini_path = top.get("game.ini")
    if ini_path is not None and ini_path.is_file():
        try:
            ini_txt = ini_path.read_text(encoding="gbk", errors="ignore").lower()
            if "script.rxdata" in ini_txt and "scripts.rxdata" not in ini_txt:
                prefer_singular = True
        except OSError:
            pass
    if not prefer_singular and "tileset.rxdata" in dmap and "tilesets.rxdata" in dmap:
        try:
            ts_pl = load(dmap["tilesets.rxdata"]) or []
            ts_sg = load(dmap["tileset.rxdata"]) or []
            n_pl = string(getattr(ts_pl[1], "tileset_name", "")) if len(ts_pl) > 1 and ts_pl[1] else ""
            n_sg = string(getattr(ts_sg[1], "tileset_name", "")) if len(ts_sg) > 1 and ts_sg[1] else ""
            if n_pl == "001-Grassland01" and n_sg and n_sg != n_pl:
                prefer_singular = True
        except Exception:
            pass

    if prefer_singular:
        ts_file = dmap.get("tileset.rxdata") or dmap.get("tilesets.rxdata")
        ac_file = dmap.get("actor.rxdata") or dmap.get("actors.rxdata")
        mi_file = dmap.get("mapinfo.rxdata") or dmap.get("mapinfos.rxdata")
    else:
        ts_file = dmap.get("tilesets.rxdata") or dmap.get("tileset.rxdata")
        ac_file = dmap.get("actors.rxdata") or dmap.get("actor.rxdata")
        mi_file = dmap.get("mapinfos.rxdata") or dmap.get("mapinfo.rxdata")
    if ts_file is None:
        return None

    tilesets = load(ts_file) or []
    actors = (load(ac_file) or []) if ac_file else []
    map_infos = (load(mi_file) or {}) if mi_file else {}

    img_cache = {}

    def open_cached(folder, stem):
        if not stem:
            return None
        key = (str(folder), stem.lower())
        if key not in img_cache:
            fp = _find_graphic_file(folder, stem)
            img_cache[key] = Image.open(fp).convert("RGBA") if fp is not None else None
        return img_cache[key]

    def crop_character(char_name, direction=2, pattern=0, hue=0):
        cimg = open_cached(char_dir, char_name)
        if cimg is None:
            return None
        cw = max(1, cimg.width // 4)
        ch = max(1, cimg.height // 4)
        row = {2: 0, 4: 1, 6: 2, 8: 3}.get(int(direction or 2), 0)
        col = max(0, min(3, int(pattern or 0)))
        tile = cimg.crop((col * cw, row * ch, (col + 1) * cw, (row + 1) * ch))
        return _apply_rmxp_hue(tile, hue)

    def crop_tile(tileset_obj, tile_id):
        tid = int(tile_id or 0)
        if tid < 48 or tileset_obj is None:
            return None
        if tid < 384:
            slot = (tid // 48) - 1
            anames = getattr(tileset_obj, "autotile_names", ()) or ()
            if 0 <= slot < len(anames):
                aname = string(anames[slot]).strip()
                aimg = open_cached(auto_dir, aname)
                return _render_rmxp_autotile(aimg, tid % 48)
            return None
        ts_name = string(getattr(tileset_obj, "tileset_name", "")).strip()
        ts_img = open_cached(ts_dir, ts_name)
        if ts_img is None:
            return None
        rel = tid - 384
        sx = (rel % 8) * 32
        sy = (rel // 8) * 32
        if sx + 32 <= ts_img.width and sy + 32 <= ts_img.height:
            return ts_img.crop((sx, sy, sx + 32, sy + 32))
        return None

    # Hero 4-direction sprites from Actor 1
    hero_sprites = {}
    if len(actors) > 1 and actors[1] is not None:
        hname = string(getattr(actors[1], "character_name", "")).strip()
        hhue = int(getattr(actors[1], "character_hue", 0) or 0)
        if hname:
            for dkey, rm_dir in (("down", 2), ("left", 4), ("right", 6), ("up", 8)):
                sid = pool.add(crop_character(hname, direction=rm_dir, pattern=0, hue=hhue))
                if sid:
                    hero_sprites[dkey] = sid

    event_pos_set = {(int(e.at[0]), int(e.at[1]), int(e.at[2])) for e in (tower.events if tower else ())}
    shop_pos_set = {
        (int(s.at[0]), int(s.at[1]), int(s.at[2]))
        for s in (tower.shops if tower else ()) if not s.remote
    }
    portal_src_set = {(int(p[0]), int(p[1]), int(p[2])) for p in (tower.portals if tower else {})}
    walkable_set = {(int(c[0]), int(c[1]), int(c[2])) for c in (tower.cells if tower else ())}

    for f_key, fdata in floors.items():
        mid = int(fdata["floor"])
        mfile = dmap.get(f"map{mid:03d}.rxdata")
        if mfile is None:
            continue
        raw_map = load(mfile)
        if mid in map_infos and map_infos[mid] is not None:
            mname = string(getattr(map_infos[mid], "name", "")).strip()
            if mname:
                fdata["title"] = mname

        ts_id = int(getattr(raw_map, "tileset_id", 1) or 1)
        ts_obj = tilesets[ts_id] if 0 <= ts_id < len(tilesets) else None

        raw_ev_by_xy = {}
        for _, rev in sorted((getattr(raw_map, "events", None) or {}).items()):
            if rev is not None:
                raw_ev_by_xy[(int(rev.x), int(rev.y))] = rev

        if raw_map.width > 0 and raw_map.height > 0:
            max_x = min(fdata["min_x"] + fdata["width"] - 1, raw_map.width - 1)
            max_y = min(fdata["min_y"] + fdata["height"] - 1, raw_map.height - 1)
            fdata["min_x"] = min(fdata["min_x"], max_x)
            fdata["min_y"] = min(fdata["min_y"], max_y)
            fdata["width"] = max_x - fdata["min_x"] + 1
            fdata["height"] = max_y - fdata["min_y"] + 1

        def extract_page0_graphic(rev):
            pages = getattr(rev, "pages", ()) or ()
            if not pages:
                return None, False
            pg0 = pages[0]
            cond = getattr(pg0, "condition", None)
            has_cond = bool(
                cond is not None
                and (
                    getattr(cond, "switch1_valid", False)
                    or getattr(cond, "switch2_valid", False)
                    or getattr(cond, "variable_valid", False)
                )
            )
            gfx = getattr(pg0, "graphic", None)
            if gfx is None:
                return None, has_cond
            tid = int(getattr(gfx, "tile_id", 0) or 0)
            if tid >= 48:
                return crop_tile(ts_obj, tid), has_cond
            cname = string(getattr(gfx, "character_name", "")).strip()
            if cname:
                return (
                    crop_character(
                        cname,
                        direction=getattr(gfx, "direction", 2),
                        pattern=getattr(gfx, "pattern", 0),
                        hue=getattr(gfx, "character_hue", 0),
                    ),
                    has_cond,
                )
            return None, has_cond

        min_x, min_y = fdata["min_x"], fdata["min_y"]
        width, height = fdata["width"], fdata["height"]
        ev_lookup = {}
        for ev in fdata["events"]:
            ev_lookup.setdefault((ev["x"], ev["y"]), ev)
        sh_lookup = {(sh["x"], sh["y"]): sh for sh in fdata["shops"]}

        bg_grid = []
        for dy in range(height):
            y = min_y + dy
            row_sids = []
            for dx in range(width):
                x = min_x + dx
                cell_img = Image.new("RGBA", (32, 32), (18, 24, 38, 255))
                if 0 <= x < raw_map.width and 0 <= y < raw_map.height:
                    for z in (0, 1, 2):
                        tid = raw_map.data.at(x, y, z)
                        if tid >= 48:
                            tcrop = crop_tile(ts_obj, tid)
                            if tcrop is not None:
                                cell_img.alpha_composite(tcrop)

                pos3 = (mid, x, y)
                rev = raw_ev_by_xy.get((x, y))
                if rev is not None:
                    egfx, has_cond = extract_page0_graphic(rev)
                    if pos3 in event_pos_set and (x, y) in ev_lookup:
                        if egfx is not None:
                            ev_lookup[(x, y)]["sprite"] = pool.add(egfx)
                            if pos3 not in walkable_set:
                                cx = max(0, (egfx.width - 32) // 2)
                                cy = max(0, egfx.height - 32)
                                bc = egfx.crop((cx, cy, min(egfx.width, cx + 32), min(egfx.height, cy + 32)))
                                cell_img.alpha_composite(bc)
                    elif pos3 in shop_pos_set and (x, y) in sh_lookup:
                        if egfx is not None:
                            sh_lookup[(x, y)]["sprite"] = pool.add(egfx)
                    elif egfx is not None and not has_cond and (
                        pos3 in portal_src_set or pos3 not in walkable_set
                    ):
                        if egfx.height > 32 or egfx.width != 32:
                            cx = max(0, (egfx.width - 32) // 2)
                            cy = max(0, egfx.height - 32)
                            egfx = egfx.crop((cx, cy, min(egfx.width, cx + 32), min(egfx.height, cy + 32)))
                        cell_img.alpha_composite(egfx)

                row_sids.append(pool.add(cell_img))
            bg_grid.append(row_sids)
        fdata["bg_grid"] = bg_grid

    return {"engine": "rmxp", "hero_sprites": hero_sprites}


def _attach_local_sprites(tower, asset_dir, floors):
    """Best-effort extraction of local H5mota or RMXP sprites; never raises on missing assets."""
    if Image is None:
        return {}, {}
    resolved = _resolve_asset_dir(tower, asset_dir)
    if resolved is None:
        return {}, {}
    pool = _SpritePool()
    try:
        for h5_sub in (resolved, resolved / "project", resolved / "dist" / "project"):
            if (h5_sub / "data.js").is_file() and (h5_sub / "icons.js").is_file():
                meta = _extract_h5_sprites(h5_sub, tower, floors, pool)
                if meta is not None:
                    return pool.sprites, meta.get("hero_sprites", {})
        top = _case_map(resolved)
        if "data" in top and "graphics" in top:
            meta = _extract_rmxp_sprites(resolved, tower, floors, pool)
            if meta is not None:
                return pool.sprites, meta.get("hero_sprites", {})
    except Exception:
        return {}, {}
    return {}, {}


def _build_action_narration(rec, prev_step, key_names):
    """Compose a concise, human-friendly Chinese explanation of what happened in this step."""
    kind = str(rec.get("类别", ""))
    label = str(rec.get("怪物名") or rec.get("事件") or kind)
    hp = int(rec.get("HP", 0))
    hp_delta = int(rec.get("HP变化", 0))
    atk = int(rec.get("攻", 0))
    dfn = int(rec.get("防", 0))
    ward = int(rec.get("魔防", 0))
    gold = int(rec.get("金币", 0))
    option = str(rec.get("选项", ""))
    cost = int(rec.get("花费", 0)) if rec.get("花费") is not None else 0
    currency = str(rec.get("货币", ""))
    cur_cn = {"gold": "金币", "exp": "经验", "lp": "属性点"}.get(currency, currency or "金币")

    d_atk = atk - prev_step["atk"]
    d_def = dfn - prev_step["def"]
    d_ward = ward - prev_step["ward"]
    d_gold = gold - prev_step["gold"]

    if kind == "monster":
        loss = -hp_delta
        loss_txt = "无损击杀" if loss == 0 else (f"战损 -{loss}" if loss > 0 else f"恢复 +{ -loss }")
        gain_parts = []
        if d_gold > 0:
            gain_parts.append(f"金币+{d_gold}")
        if "加点选项" in rec:
            gain_parts.append(f"战后加点#{rec['加点选项']}")
            if d_atk > 0:
                gain_parts.append(f"攻+{d_atk}")
            if d_def > 0:
                gain_parts.append(f"防+{d_def}")
            if d_ward > 0:
                gain_parts.append(f"魔防+{d_ward}")
        else:
            if d_atk > 0:
                gain_parts.append(f"升级攻+{d_atk}")
            if d_def > 0:
                gain_parts.append(f"防+{d_def}")
        extra = f"，{' / '.join(gain_parts)}" if gain_parts else ""
        return f"击败 {label}（{loss_txt} → 剩余 HP {hp}{extra}）"

    if kind == "use_break":
        ev_pos = _pos3(rec.get("事件位置"))
        cdir = str(rec.get("接触方向", ""))
        if cdir == "self":
            return f"使用 {label} 清除当前层/周围障碍（HP {hp}）"
        return f"使用 {label} 破除 ({ev_pos[1]},{ev_pos[2]}) 处障碍（已开通道路）"

    if kind == "use_bomb":
        bombs_left = rec.get("炸弹")
        b_txt = f"，剩余炸弹 {bombs_left}" if bombs_left is not None else ""
        if str(rec.get("接触方向", "")) == "self" or "四向" in label:
            return f"使用 {label} 炸毁周围相邻怪物（零战损{b_txt}）"
        mname = str(rec.get("怪物名") or label.replace("炸弹：", ""))
        return f"使用炸弹轰杀 {mname}（零战损{b_txt}）"

    if kind == "use_fly":
        orig = _pos3(rec.get("起格"))
        dest = _pos3(rec.get("结算落点"), orig)
        if orig[0] != dest[0]:
            return f"使用 {label} 跨层飞跃 F{orig[0]} → F{dest[0]} ({dest[1]},{dest[2]})"
        return f"使用 {label} 飞跃 ({orig[1]},{orig[2]}) → ({dest[1]},{dest[2]})"

    if kind == "use_jump":
        orig = _pos3(rec.get("起格"))
        dest = _pos3(rec.get("结算落点"), orig)
        cdir = str(rec.get("接触方向", ""))
        dir_txt = f"向{cdir}" if cdir and cdir != "self" else ""
        return f"使用 {label} {dir_txt}跳跃至 ({dest[1]},{dest[2]})"

    if kind == "use_open_floor_doors":
        return f"使用 {label} 一键开启本层全部对应门"

    if kind == "use_wand":
        wands_left = rec.get("生命魔杖")
        w_txt = f"，剩余魔杖 {wands_left}" if wands_left is not None else ""
        return f"使用 {label} 恢复 HP +{hp_delta} → {hp}{w_txt}"

    if kind == "use_tool":
        changes = []
        if hp_delta:
            changes.append(f"HP{'+' if hp_delta > 0 else ''}{hp_delta}→{hp}")
        if d_atk:
            changes.append(f"攻{'+' if d_atk > 0 else ''}{d_atk}→{atk}")
        if d_def:
            changes.append(f"防{'+' if d_def > 0 else ''}{d_def}→{dfn}")
        c_txt = f"（{'，'.join(changes)}）" if changes else ""
        return f"使用道具 {label}{c_txt}"

    if kind == "pct_stat":
        changes = []
        if d_atk:
            changes.append(f"攻{'+' if d_atk > 0 else ''}{d_atk}→{atk}")
        if d_def:
            changes.append(f"防{'+' if d_def > 0 else ''}{d_def}→{dfn}")
        if hp_delta:
            changes.append(f"HP{'+' if hp_delta > 0 else ''}{hp_delta}→{hp}")
        c_txt = f"（{'，'.join(changes)}）" if changes else ""
        return f"触发百分比祝福 {label}{c_txt}"

    if kind == "stat_reset":
        return f"触发属性重置 {label}（HP {hp} / 攻 {atk} / 防 {dfn}）"

    if kind == "gauntlet":
        loss = -hp_delta
        loss_txt = f"战损 -{loss}" if loss > 0 else f"HP {'+' if hp_delta >= 0 else ''}{hp_delta}"
        return f"完成连战 {label}（{loss_txt} → 剩余 HP {hp}）"

    if kind == "trade":
        return f"完成交易 {label}（HP {hp}，金币 {gold}）"

    if kind in ("bomb", "wand", "tool"):
        return f"拾取道具 {label}"

    if kind == "shop":
        cost_txt = f"花费 {cost} {cur_cn}" if cost >= 0 else f"回收 +{ -cost } {cur_cn}"
        return f"{label}：购买 [{option or '选项'}]（{cost_txt}）"

    if kind == "door":
        keys_now = [int(k) for k in rec.get("钥匙", ())]
        keys_prev = prev_step["keys"]
        used = []
        for i in range(min(len(keys_now), len(keys_prev))):
            diff = keys_now[i] - keys_prev[i]
            if diff < 0:
                kn = key_names[i] if i < len(key_names) else f"#{i}"
                used.append(f"{kn}钥匙 {keys_prev[i]}→{keys_now[i]}")
        u_txt = f"（{', '.join(used)}）" if used else ""
        return f"开启 {label}{u_txt}"

    if kind == "key":
        keys_now = [int(k) for k in rec.get("钥匙", ())]
        keys_prev = prev_step["keys"]
        gained = []
        for i in range(min(len(keys_now), len(keys_prev))):
            diff = keys_now[i] - keys_prev[i]
            if diff > 0:
                kn = key_names[i] if i < len(key_names) else f"#{i}"
                gained.append(f"{kn}钥匙+{diff}→{keys_now[i]}")
        g_txt = f"（{', '.join(gained)}）" if gained else ""
        return f"拾取 {label}{g_txt}"

    if kind in ("stat", "equip"):
        changes = []
        if d_atk:
            changes.append(f"攻{'+' if d_atk > 0 else ''}{d_atk}→{atk}")
        if d_def:
            changes.append(f"防{'+' if d_def > 0 else ''}{d_def}→{dfn}")
        if d_ward:
            changes.append(f"魔防{'+' if d_ward > 0 else ''}{d_ward}→{ward}")
        if hp_delta:
            changes.append(f"HP{'+' if hp_delta > 0 else ''}{hp_delta}→{hp}")
        c_txt = f"（{'，'.join(changes)}）" if changes else ""
        verb = "装备" if kind == "equip" else "拾取"
        return f"{verb} {label}{c_txt}"

    if kind == "hp":
        return f"饮用 {label}（HP +{hp_delta} → {hp}）"
    if kind == "gold":
        return f"拾取 {label}（金币 +{d_gold} → {gold}）"
    if kind == "toll":
        return f"支付 {label}（-{cost} 金币 → 剩余 {gold}）"
    if kind == "goal":
        return f"抵达终点：{label}（通关 HP {hp}）"
    return f"触发 {label}"


def build_route_payload(tower, records, *, title=None, asset_dir=None):
    """Build structured JSON-serializable visualization payload from IR + replay records."""
    rec_list = list(records or ())
    tower_name = title or (tower.name if tower is not None else "魔塔路线复盘")
    key_names = list(tower.key_names) if tower is not None else ["黄", "蓝", "红", "绿"]
    difficulty = str(getattr(tower, "difficulty", "hard") if tower is not None else "hard")
    use_ward = bool(getattr(tower, "use_ward", True) if tower is not None else True)

    # Build tool slot name list for inventory display
    tool_slot_names = []
    if tower is not None:
        for td in getattr(tower, "tool_defs", None) or ():
            tool_slot_names.append(str(td[1] if len(td) > 1 else td[0]))
        for sp in getattr(tower, "spatial_tool_defs", None) or ():
            tool_slot_names.append(str(getattr(sp, "name", None) or getattr(sp, "item_id", "道具")))

    def _pack_tools_inv(raw_tools):
        if not raw_tools:
            return []
        res = []
        for idx_t, cnt in enumerate(raw_tools):
            nm = tool_slot_names[idx_t] if idx_t < len(tool_slot_names) else f"道具#{idx_t}"
            res.append([nm, int(cnt)])
        return res

    # Pre-index spatial tool specs & events for multi-cell dynamic board clearing
    spatial_by_id = {}
    events_by_pos_map = {}
    event_idx_by_pos_map = {}
    event_idx_by_id_map = {}
    events_on_floor_list = {}
    if tower is not None:
        for sp in getattr(tower, "spatial_tool_defs", None) or ():
            sid = getattr(sp, "item_id", None)
            if sid:
                spatial_by_id[str(sid)] = sp
        for ev_idx, ev in enumerate(tower.events):
            p3 = _pos3(ev.at)
            events_by_pos_map.setdefault(p3, ev)
            event_idx_by_pos_map.setdefault(p3, ev_idx)
            event_idx_by_id_map[ev.id] = ev_idx
            events_on_floor_list.setdefault(p3[0], []).append((p3, ev))

    cleared_step_by_pos = {}
    cleared_step_by_idx = {}
    cleared_done_mask = 0
    broken_cells_by_floor = {}
    affected_by_step = {}
    bomb_spec = getattr(tower, "bomb_spec", None) if tower is not None else None
    bombable_mask = int(getattr(tower, "bombable_mask", 0) or 0) if tower is not None else 0
    event_prereqs = getattr(tower, "event_prereqs", None) or {} if tower is not None else {}
    enemy_mutations = getattr(tower, "enemy_mutations", None) if tower is not None else None
    for step_idx, rec in enumerate(rec_list, 1):
        kind_r = str(rec.get("类别", ""))
        step_aff = []
        if kind_r == "use_break":
            b_id = str(rec.get("货币", ""))
            b_spec = spatial_by_id.get(b_id)
            ev_p = _pos3(rec.get("事件位置"))
            orig_p = _pos3(rec.get("起格"), ev_p)
            scope = getattr(b_spec, "scope", None)
            t_ids = set(getattr(b_spec, "target_ids", ()) or ())
            if scope == "FACING_1" or (scope is None and str(rec.get("接触方向", "")) != "self"):
                if ev_p not in cleared_step_by_pos:
                    cleared_step_by_pos[ev_p] = step_idx
                    if ev_p in event_idx_by_pos_map:
                        cleared_done_mask |= 1 << event_idx_by_pos_map[ev_p]
                    broken_cells_by_floor.setdefault(ev_p[0], []).append([ev_p[1], ev_p[2], step_idx])
                step_aff.append([ev_p[1], ev_p[2]])
            elif scope == "ADJ_4":
                f0, ox, oy = orig_p
                for nx, ny in ((ox + 1, oy), (ox - 1, oy), (ox, oy + 1), (ox, oy - 1)):
                    p_nb = (f0, nx, ny)
                    ev_nb = events_by_pos_map.get(p_nb)
                    if ev_nb is not None and ev_nb.kind == "breakable" and (not t_ids or ev_nb.name in t_ids):
                        if p_nb not in cleared_step_by_pos:
                            cleared_step_by_pos[p_nb] = step_idx
                            if p_nb in event_idx_by_pos_map:
                                cleared_done_mask |= 1 << event_idx_by_pos_map[p_nb]
                            broken_cells_by_floor.setdefault(f0, []).append([nx, ny, step_idx])
                        step_aff.append([nx, ny])
            elif scope == "FLOOR_ALL":
                f0 = orig_p[0]
                for p_nb, ev_nb in events_on_floor_list.get(f0, ()):
                    if ev_nb.kind == "breakable" and (not t_ids or ev_nb.name in t_ids):
                        if p_nb not in cleared_step_by_pos:
                            cleared_step_by_pos[p_nb] = step_idx
                            if p_nb in event_idx_by_pos_map:
                                cleared_done_mask |= 1 << event_idx_by_pos_map[p_nb]
                            broken_cells_by_floor.setdefault(f0, []).append([p_nb[1], p_nb[2], step_idx])
                        step_aff.append([p_nb[1], p_nb[2]])
        elif kind_r == "use_bomb":
            ev_p = _pos3(rec.get("事件位置"))
            orig_p = _pos3(rec.get("起格"), ev_p)
            if str(rec.get("接触方向", "")) == "self":
                f0, ox, oy = orig_p
                for nx, ny in ((ox + 1, oy), (ox - 1, oy), (ox, oy + 1), (ox, oy - 1)):
                    p_nb = (f0, nx, ny)
                    ev_nb = events_by_pos_map.get(p_nb)
                    ev_idx = event_idx_by_pos_map.get(p_nb)
                    if ev_nb is None or ev_nb.kind != "monster" or p_nb in cleared_step_by_pos or ev_idx is None:
                        continue
                    if not (bombable_mask & (1 << ev_idx)):
                        continue
                    req = event_prereqs.get(ev_idx, 0)
                    if req and (cleared_done_mask & req) != req:
                        continue
                    if (
                        bomb_spec is not None
                        and getattr(bomb_spec, "pred", None) == "hp_lt"
                        and getattr(bomb_spec, "hp_lt", None) is not None
                    ):
                        enemy_val = tower.effective_enemy(ev_idx, cleared_done_mask) if enemy_mutations else ev_nb.value
                        if int(enemy_val[0]) >= int(bomb_spec.hp_lt):
                            continue
                    cleared_step_by_pos[p_nb] = step_idx
                    cleared_done_mask |= 1 << ev_idx
                    step_aff.append([nx, ny])
            else:
                if ev_p not in cleared_step_by_pos:
                    cleared_step_by_pos[ev_p] = step_idx
                    if ev_p in event_idx_by_pos_map:
                        cleared_done_mask |= 1 << event_idx_by_pos_map[ev_p]
                step_aff.append([ev_p[1], ev_p[2]])
        elif kind_r == "use_open_floor_doors":
            d_id = str(rec.get("货币", ""))
            d_spec = spatial_by_id.get(d_id)
            orig_p = _pos3(rec.get("起格"))
            d_color = getattr(d_spec, "door_color", 0)
            f0 = orig_p[0]
            for p_nb, ev_nb in events_on_floor_list.get(f0, ()):
                if ev_nb.kind == "door" and ev_nb.value == d_color and p_nb not in cleared_step_by_pos:
                    cleared_step_by_pos[p_nb] = step_idx
                    if p_nb in event_idx_by_pos_map:
                        cleared_done_mask |= 1 << event_idx_by_pos_map[p_nb]
                    step_aff.append([p_nb[1], p_nb[2]])
        elif kind_r not in ("shop", "use_wand", "use_tool", "use_fly", "use_jump") and "事件位置" in rec:
            pos = _pos3(rec["事件位置"])
            rec_eid = rec.get("事件ID")
            matched_idx = event_idx_by_id_map.get(rec_eid) if rec_eid is not None else None
            if matched_idx is not None and matched_idx not in cleared_step_by_idx:
                cleared_step_by_idx[matched_idx] = step_idx
                cleared_done_mask |= 1 << matched_idx
            if pos not in cleared_step_by_pos:
                cleared_step_by_pos[pos] = step_idx
                if matched_idx is None and pos in event_idx_by_pos_map:
                    e_i = event_idx_by_pos_map[pos]
                    cleared_step_by_idx.setdefault(e_i, step_idx)
                    cleared_done_mask |= 1 << e_i
        if step_aff:
            affected_by_step[step_idx] = step_aff

    if tower is not None:
        init = tower.initial
        init_pos = _pos3(init.at)
        init_step = {
            "step": 0,
            "floor": init_pos[0],
            "x": init_pos[1],
            "y": init_pos[2],
            "ev_floor": init_pos[0],
            "ev_x": init_pos[1],
            "ev_y": init_pos[2],
            "dir": "down",
            "kind": "start",
            "label": "起点",
            "narration": f"初始登场（HP {int(init.hp)}，攻 {int(init.attack)}，防 {int(init.defense)}）",
            "option": "",
            "cost": 0,
            "currency": "",
            "hp_delta": 0,
            "hp": int(init.hp),
            "atk": int(init.attack),
            "def": int(init.defense),
            "ward": int(init.ward),
            "gold": int(getattr(init, "gold", 0)),
            "xp": int(init.xp),
            "hatred": int(getattr(init, "hatred", 0)),
            "keys": [int(k) for k in init.keys],
            "bombs": int(getattr(init, "bombs", 0)),
            "wands": int(getattr(init, "wands", 0)),
            "tools": _pack_tools_inv(getattr(init, "tools", ()) or ()),
            "walk": [[init_pos[0], init_pos[1], init_pos[2]]],
        }
    elif rec_list:
        first = rec_list[0]
        start_pos = _pos3(first.get("起格"))
        if first.get("步行"):
            m0 = first["步行"][0]
            start_pos = _pos3(m0.get("踏入"), start_pos)
        init_hp = int(first.get("HP", 0)) - int(first.get("HP变化", 0))
        init_step = {
            "step": 0,
            "floor": start_pos[0],
            "x": start_pos[1],
            "y": start_pos[2],
            "ev_floor": start_pos[0],
            "ev_x": start_pos[1],
            "ev_y": start_pos[2],
            "dir": "down",
            "kind": "start",
            "label": "起点",
            "narration": f"初始状态（HP {init_hp}）",
            "option": "",
            "cost": 0,
            "currency": "",
            "hp_delta": 0,
            "hp": init_hp,
            "atk": int(first.get("攻", 0)),
            "def": int(first.get("防", 0)),
            "ward": int(first.get("魔防", 0)),
            "gold": int(first.get("金币", 0)),
            "xp": int(first.get("EXP", 0)),
            "hatred": int(first.get("仇恨", 0)),
            "keys": [int(k) for k in first.get("钥匙", (0, 0, 0, 0))],
            "bombs": int(first.get("炸弹", 0)),
            "wands": int(first.get("生命魔杖", 0)),
            "tools": _pack_tools_inv(first.get("道具库存") or ()),
            "walk": [[start_pos[0], start_pos[1], start_pos[2]]],
        }
    else:
        init_step = {
            "step": 0, "floor": 0, "x": 0, "y": 0, "ev_floor": 0, "ev_x": 0, "ev_y": 0,
            "dir": "down", "kind": "start", "label": "起点", "narration": "起点",
            "option": "", "cost": 0, "currency": "", "hp_delta": 0,
            "hp": 0, "atk": 0, "def": 0, "ward": 0, "gold": 0, "xp": 0, "hatred": 0,
            "keys": [0, 0, 0, 0], "bombs": 0, "wands": 0, "tools": [], "walk": [],
        }

    steps = [init_step]
    lowest_hp = init_step["hp"]
    lowest_step = 0
    monster_kills = 0
    door_opens = 0
    shop_buys = 0
    shop_counter = Counter()
    shop_spent = Counter()
    top_losses = []
    key_moments = []

    inferred_cells = set()
    inferred_events = {}
    if init_step["walk"]:
        inferred_cells.add(tuple(init_step["walk"][0]))

    for idx, rec in enumerate(rec_list, 1):
        prev_step = steps[-1]
        kind = str(rec.get("类别", ""))
        ev_pos = _pos3(rec.get("事件位置"))
        end_pos = _pos3(rec.get("结算落点"), ev_pos)
        origin_pos = _pos3(rec.get("起格"), end_pos)
        hp = int(rec.get("HP", 0))
        hp_delta = int(rec.get("HP变化", 0))
        atk = int(rec.get("攻", 0))
        dfn = int(rec.get("防", 0))
        ward = int(rec.get("魔防", 0))
        gold = int(rec.get("金币", 0))
        xp = int(rec.get("EXP", 0))
        keys = [int(k) for k in rec.get("钥匙", (0, 0, 0, 0))]
        option = str(rec.get("选项", ""))
        cost = int(rec.get("花费", 0)) if rec.get("花费") is not None else 0
        currency = str(rec.get("货币", ""))
        label = str(rec.get("怪物名") or rec.get("事件") or kind)

        walk = [[prev_step["floor"], prev_step["x"], prev_step["y"]]]
        last_move_dir = None
        for mv in rec.get("步行") or ():
            t_pos = _pos3(mv.get("踏入"))
            a_pos = _pos3(mv.get("抵达"), t_pos)
            walk.append([t_pos[0], t_pos[1], t_pos[2]])
            if a_pos != t_pos:
                walk.append([a_pos[0], a_pos[1], a_pos[2]])
            if mv.get("方向") in _DIR_CN_TO_KEY:
                last_move_dir = _DIR_CN_TO_KEY[mv["方向"]]
            inferred_cells.add(t_pos)
            inferred_cells.add(a_pos)
        if [end_pos[0], end_pos[1], end_pos[2]] != walk[-1]:
            walk.append([end_pos[0], end_pos[1], end_pos[2]])

        contact_cn = str(rec.get("接触方向", ""))
        hero_dir = _DIR_CN_TO_KEY.get(contact_cn) or last_move_dir or prev_step["dir"]

        inferred_cells.add(origin_pos)
        inferred_cells.add(end_pos)
        if kind not in ("shop", "use_wand", "use_tool", "use_fly", "use_jump", "use_open_floor_doors"):
            inferred_events.setdefault(ev_pos, (kind, label, idx))

        narration = _build_action_narration(rec, prev_step, key_names)
        jump_arc = None
        cross_floor_fly = None
        if kind in ("use_fly", "use_jump"):
            if origin_pos[0] == end_pos[0] and origin_pos != end_pos:
                jump_arc = [origin_pos[1], origin_pos[2], end_pos[1], end_pos[2]]
            elif origin_pos[0] != end_pos[0]:
                cross_floor_fly = [origin_pos[0], end_pos[0]]
        step_obj = {
            "step": idx,
            "floor": end_pos[0],
            "x": end_pos[1],
            "y": end_pos[2],
            "ev_floor": ev_pos[0],
            "ev_x": ev_pos[1],
            "ev_y": ev_pos[2],
            "dir": hero_dir,
            "kind": kind,
            "label": label,
            "narration": narration,
            "option": option,
            "cost": cost,
            "currency": currency,
            "hp_delta": hp_delta,
            "hp": hp,
            "atk": atk,
            "def": dfn,
            "ward": ward,
            "gold": gold,
            "xp": xp,
            "hatred": int(rec.get("仇恨", 0)),
            "keys": keys,
            "bombs": int(rec.get("炸弹", prev_step.get("bombs", 0))),
            "wands": int(rec.get("生命魔杖", prev_step.get("wands", 0))),
            "tools": _pack_tools_inv(rec.get("道具库存")) if "道具库存" in rec else list(prev_step.get("tools") or []),
            "walk": walk,
        }
        if jump_arc is not None:
            step_obj["jump_arc"] = jump_arc
        if cross_floor_fly is not None:
            step_obj["cross_floor_fly"] = cross_floor_fly
        if idx in affected_by_step:
            step_obj["affected_cells"] = affected_by_step[idx]
        steps.append(step_obj)

        if hp < lowest_hp:
            lowest_hp = hp
            lowest_step = idx

        if kind == "monster":
            monster_kills += 1
            loss = max(0, -hp_delta)
            if loss > 0:
                top_losses.append({
                    "step": idx,
                    "floor": ev_pos[0],
                    "x": ev_pos[1],
                    "y": ev_pos[2],
                    "name": label,
                    "loss": loss,
                    "hp_after": hp,
                    "atk": atk,
                    "def": dfn,
                })
        elif kind == "door":
            door_opens += 1
            key_moments.append({
                "step": idx,
                "floor": ev_pos[0],
                "kind": "door",
                "desc": f"开启 {label} ({ev_pos[1]},{ev_pos[2]})",
                "hp": hp,
            })
        elif kind == "shop":
            shop_buys += 1
            shop_key = option or label
            shop_counter[shop_key] += 1
            if cost > 0:
                shop_spent[currency or "gold"] += cost
            key_moments.append({
                "step": idx,
                "floor": ev_pos[0] or end_pos[0],
                "kind": "shop",
                "desc": f"{label}: {option or '购买'} ({'-' if cost >= 0 else '+'}{abs(cost)} {currency or 'gold'})",
                "hp": hp,
            })
        elif kind in (
            "equip", "goal", "toll", "use_break", "use_bomb", "use_fly", "use_jump",
            "use_open_floor_doors", "use_wand", "use_tool", "pct_stat", "stat_reset", "gauntlet",
        ):
            key_moments.append({
                "step": idx,
                "floor": end_pos[0] if kind in ("use_fly", "use_jump", "use_open_floor_doors", "use_wand", "use_tool") else ev_pos[0],
                "kind": kind,
                "desc": narration,
                "hp": hp,
            })

    top_losses.sort(key=lambda r: (-r["loss"], r["step"]))
    top_losses = top_losses[:15]

    floors = {}
    if tower is not None:
        all_coords_by_floor = {}
        for f, x, y in tower.cells:
            all_coords_by_floor.setdefault(int(f), set()).add((int(x), int(y)))
        for ev in tower.events:
            f, x, y = _pos3(ev.at)
            all_coords_by_floor.setdefault(f, set()).add((x, y))
        for sh in tower.shops:
            if not sh.remote:
                f, x, y = _pos3(sh.at)
                all_coords_by_floor.setdefault(f, set()).add((x, y))
        for src, dst in tower.portals.items():
            sf, sx, sy = _pos3(src)
            df, dx, dy = _pos3(dst)
            all_coords_by_floor.setdefault(sf, set()).add((sx, sy))
            all_coords_by_floor.setdefault(df, set()).add((dx, dy))

        # Map event index -> cleared step for enemy_mutations & deferred spawn resolution
        ev_cleared_by_idx = {
            i: cleared_step_by_idx.get(i, cleared_step_by_pos.get(_pos3(ev.at)))
            for i, ev in enumerate(tower.events)
        }
        deferred_prereqs_raw = getattr(tower, "deferred_spawn_prereqs", None) or {}
        enemy_muts_raw = getattr(tower, "enemy_mutations", None) or {}

        events_by_floor = {}
        for ev_idx, ev in enumerate(tower.events):
            f, x, y = _pos3(ev.at)
            disp = ev.display_name or ev.name
            c_step = cleared_step_by_idx.get(
                ev_idx,
                cleared_step_by_pos.get((f, x, y)) if ev_idx not in deferred_prereqs_raw else None,
            )
            spawn_step = None
            d_mask = deferred_prereqs_raw.get(ev_idx, 0)
            if d_mask:
                req_steps = []
                m_tmp = int(d_mask)
                while m_tmp:
                    lsb = m_tmp & -m_tmp
                    r_i = lsb.bit_length() - 1
                    m_tmp ^= lsb
                    rs = ev_cleared_by_idx.get(r_i)
                    if rs is None:
                        req_steps = []
                        spawn_step = 10**9
                        break
                    req_steps.append(rs)
                if req_steps:
                    spawn_step = max(req_steps)
            ev_entry = {
                "x": x,
                "y": y,
                "kind": ev.kind,
                "name": disp,
                "raw_name": ev.name,
                "icon": _infer_icon_hint(ev.kind, disp, ev.value),
                "val_desc": _describe_event_value(ev, key_names),
                "cleared_step": c_step,
            }
            if spawn_step is not None:
                ev_entry["spawn_step"] = spawn_step
            if ev.kind == "monster":
                ev_entry["enemy"] = _serialize_enemy_tuple(ev.value)
                mut_list = []
                for trig_bit, new_val in enemy_muts_raw.get(ev_idx) or ():
                    trig_idx = (trig_bit & -trig_bit).bit_length() - 1
                    t_step = ev_cleared_by_idx.get(trig_idx)
                    if t_step is not None:
                        # Infer mutated boss display name if recorded at kill step
                        k_step = cleared_step_by_pos.get((f, x, y))
                        m_name = steps[k_step]["label"] if (k_step and k_step < len(steps)) else disp
                        mut_list.append({
                            "trigger_step": t_step,
                            "name": m_name,
                            "icon": _infer_icon_hint("monster", m_name, new_val),
                            "enemy": _serialize_enemy_tuple(new_val),
                        })
                if mut_list:
                    mut_list.sort(key=lambda m: m["trigger_step"])
                    ev_entry["mutations"] = mut_list
            events_by_floor.setdefault(f, []).append(ev_entry)

        shops_by_floor = {}
        for sh in tower.shops:
            if not sh.remote:
                f, x, y = _pos3(sh.at)
                opts_txt = " / ".join(o.label for o in sh.options[:4])
                shops_by_floor.setdefault(f, []).append({
                    "x": x,
                    "y": y,
                    "name": sh.name,
                    "options": opts_txt,
                })

        portals_by_floor = {}
        for src, dst in tower.portals.items():
            sf, sx, sy = _pos3(src)
            df, dx, dy = _pos3(dst)
            portals_by_floor.setdefault(sf, []).append([sx, sy, df, dx, dy])

        floor_ids_meta = tower.metadata.get("floor_ids") or {}
        num_to_fid = {int(v): str(k) for k, v in floor_ids_meta.items()}

        for f in sorted(all_coords_by_floor):
            coords = all_coords_by_floor[f]
            xs = [c[0] for c in coords]
            ys = [c[1] for c in coords]
            # Pad bounding box by 1 tile so outer walls frame the floor cleanly
            min_x = max(0, min(xs) - 1)
            min_y = max(0, min(ys) - 1)
            max_x = max(xs) + 1
            max_y = max(ys) + 1
            walkable = sorted([int(x), int(y)] for cf, x, y in tower.cells if int(cf) == f)
            floors[str(f)] = {
                "floor": f,
                "title": num_to_fid.get(f, f"F{f}"),
                "min_x": min_x,
                "min_y": min_y,
                "width": max_x - min_x + 1,
                "height": max_y - min_y + 1,
                "cells": walkable,
                "broken_cells": broken_cells_by_floor.get(f, []),
                "events": events_by_floor.get(f, []),
                "shops": shops_by_floor.get(f, []),
                "portals": portals_by_floor.get(f, []),
            }
    else:
        coords_by_floor = {}
        for f, x, y in inferred_cells:
            coords_by_floor.setdefault(f, set()).add((x, y))
        for (f, x, y) in inferred_events:
            coords_by_floor.setdefault(f, set()).add((x, y))
        for f in sorted(coords_by_floor):
            coords = coords_by_floor[f]
            xs = [c[0] for c in coords]
            ys = [c[1] for c in coords]
            min_x, max_x = min(xs), max(xs)
            min_y, max_y = min(ys), max(ys)
            evs = [
                {
                    "x": x,
                    "y": y,
                    "kind": k,
                    "name": nm,
                    "icon": _infer_icon_hint(k, nm),
                    "val_desc": "",
                    "cleared_step": st,
                }
                for (ef, x, y), (k, nm, st) in inferred_events.items()
                if ef == f
            ]
            floors[str(f)] = {
                "floor": f,
                "title": f"F{f}",
                "min_x": min_x,
                "min_y": min_y,
                "width": max_x - min_x + 1,
                "height": max_y - min_y + 1,
                "cells": sorted([x, y] for x, y in coords),
                "broken_cells": broken_cells_by_floor.get(f, []),
                "events": evs,
                "shops": [],
                "portals": [],
            }

    sprites, hero_sprites = _attach_local_sprites(tower, asset_dir, floors)

    last = steps[-1]
    shop_summary = [
        {"option": opt, "count": cnt}
        for opt, cnt in shop_counter.most_common()
    ]
    summary = {
        "title": tower_name,
        "difficulty": difficulty,
        "use_ward": use_ward,
        "has_native_sprites": bool(sprites),
        "total_steps": len(rec_list),
        "final_hp": last["hp"],
        "lowest_hp": lowest_hp,
        "lowest_step": lowest_step,
        "final_attack": last["atk"],
        "final_defense": last["def"],
        "final_ward": last["ward"],
        "final_gold": last["gold"],
        "final_xp": last["xp"],
        "final_keys": last["keys"],
        "key_names": key_names,
        "monster_kills": monster_kills,
        "door_opens": door_opens,
        "shop_buys": shop_buys,
        "shop_summary": shop_summary,
        "shop_spent": dict(shop_spent),
        "tool_names": tool_slot_names,
        "has_tools": bool(
            tool_slot_names
            or any((s.get("bombs") or 0) > 0 or (s.get("wands") or 0) > 0 or s.get("tools") for s in steps)
        ),
    }

    return {
        "summary": summary,
        "sprites": sprites,
        "hero_sprites": hero_sprites,
        "floors": floors,
        "steps": steps,
        "top_losses": top_losses,
        "key_moments": key_moments,
    }


def _svg_polyline(values, width, height, pad_l, pad_r, pad_t, pad_b, max_v=None):
    n = len(values)
    plot_w = max(1.0, width - pad_l - pad_r)
    plot_h = max(1.0, height - pad_t - pad_b)
    hi = max_v if max_v is not None else max(values or [1])
    hi = max(hi, 1)
    pts = []
    for i, val in enumerate(values):
        x = pad_l + (plot_w * i / max(1, n - 1))
        y = pad_t + plot_h * (1.0 - max(0, val) / hi)
        pts.append((x, y))
    return pts


def render_svg_charts(payload):
    """Render inline zero-dependency SVG charts for HP and ATK/DEF/Gold evolution."""
    steps = payload["steps"]
    summary = payload["summary"]
    top_loss_steps = {row["step"] for row in payload["top_losses"][:5]}

    w, h = 640, 210
    pl, pr, pt, pb = 54, 18, 18, 28

    hps = [s["hp"] for s in steps]
    max_hp = max(hps or [1])
    hp_pts = _svg_polyline(hps, w, h, pl, pr, pt, pb, max_v=max_hp)
    hp_poly = " ".join(f"{x:.1f},{y:.1f}" for x, y in hp_pts)
    base_y = h - pb
    area_poly = f"{pl:.1f},{base_y:.1f} {hp_poly} {hp_pts[-1][0]:.1f},{base_y:.1f}" if hp_pts else ""

    low_idx = min(summary["lowest_step"], len(hp_pts) - 1) if hp_pts else 0
    low_x, low_y = hp_pts[low_idx] if hp_pts else (pl, base_y)
    spike_dots = []
    for idx in sorted(top_loss_steps):
        if 0 <= idx < len(hp_pts):
            sx, sy = hp_pts[idx]
            spike_dots.append(
                f'<circle class="chart-jump" data-step="{idx}" cx="{sx:.1f}" cy="{sy:.1f}" r="4" '
                f'fill="#fb7185" stroke="#0f172a" stroke-width="1">'
                f"<title>点击跳至第 #{idx} 步: {html.escape(steps[idx]['label'])} (HP变化 {steps[idx]['hp_delta']})</title></circle>"
            )

    grid_lines = []
    for frac in (0.0, 0.5, 1.0):
        gy = pt + (h - pt - pb) * (1.0 - frac)
        gval = int(round(max_hp * frac))
        grid_lines.append(
            f'<line x1="{pl}" y1="{gy:.1f}" x2="{w - pr}" y2="{gy:.1f}" stroke="#1e293b" stroke-dasharray="3,3"/>'
            f'<text x="{pl - 6}" y="{gy + 4:.1f}" text-anchor="end" fill="#94a3b8" font-size="11">{gval}</text>'
        )

    hp_svg = (
        f'<svg viewBox="0 0 {w} {h}" class="chart-svg" role="img" aria-label="HP演化曲线">'
        + "".join(grid_lines)
        + (f'<polygon points="{area_poly}" fill="rgba(52,211,153,0.14)"/>' if area_poly else "")
        + (f'<polyline points="{hp_poly}" fill="none" stroke="#34d399" stroke-width="2.2"/>' if hp_poly else "")
        + "".join(spike_dots)
        + f'<circle class="chart-jump" data-step="{summary["lowest_step"]}" cx="{low_x:.1f}" cy="{low_y:.1f}" '
        f'r="5.5" fill="#f59e0b" stroke="#0f172a" stroke-width="1.5">'
        f"<title>最低血线: 第 #{summary['lowest_step']} 步 HP={summary['lowest_hp']}</title></circle>"
        + f'<text x="{min(w - 120, max(pl + 6, low_x + 8)):.1f}" y="{max(pt + 12, low_y - 6):.1f}" '
        f'fill="#fbbf24" font-size="11" font-weight="600">最低 {summary["lowest_hp"]} (步#{summary["lowest_step"]})</text>'
        + f'<text x="{w - pr}" y="{h - 6}" text-anchor="end" fill="#64748b" font-size="11">总步数 {summary["total_steps"]}</text>'
        + "</svg>"
    )

    atks = [s["atk"] for s in steps]
    defs = [s["def"] for s in steps]
    golds = [s["gold"] for s in steps]
    stat_max = max(max(atks or [1]), max(defs or [1]), 1)
    gold_max = max(golds or [1])
    atk_pts = _svg_polyline(atks, w, h, pl, pr, pt, pb, max_v=stat_max)
    def_pts = _svg_polyline(defs, w, h, pl, pr, pt, pb, max_v=stat_max)
    gold_pts = _svg_polyline(golds, w, h, pl, pr, pt, pb, max_v=max(gold_max, 1))

    atk_poly = " ".join(f"{x:.1f},{y:.1f}" for x, y in atk_pts)
    def_poly = " ".join(f"{x:.1f},{y:.1f}" for x, y in def_pts)
    gold_poly = " ".join(f"{x:.1f},{y:.1f}" for x, y in gold_pts)

    stat_grid = []
    for frac in (0.0, 0.5, 1.0):
        gy = pt + (h - pt - pb) * (1.0 - frac)
        gval = int(round(stat_max * frac))
        stat_grid.append(
            f'<line x1="{pl}" y1="{gy:.1f}" x2="{w - pr}" y2="{gy:.1f}" stroke="#1e293b" stroke-dasharray="3,3"/>'
            f'<text x="{pl - 6}" y="{gy + 4:.1f}" text-anchor="end" fill="#94a3b8" font-size="11">{gval}</text>'
        )

    stat_svg = (
        f'<svg viewBox="0 0 {w} {h}" class="chart-svg" role="img" aria-label="攻防金币演化曲线">'
        + "".join(stat_grid)
        + (f'<polyline points="{gold_poly}" fill="none" stroke="#facc15" stroke-width="1.6" stroke-dasharray="4,2"/>' if gold_poly else "")
        + (f'<polyline points="{atk_poly}" fill="none" stroke="#f87171" stroke-width="2.0"/>' if atk_poly else "")
        + (f'<polyline points="{def_poly}" fill="none" stroke="#60a5fa" stroke-width="2.0"/>' if def_poly else "")
        + f'<text x="{pl + 6}" y="{pt + 12}" fill="#f87171" font-size="11">攻 {summary["final_attack"]}</text>'
        + f'<text x="{pl + 74}" y="{pt + 12}" fill="#60a5fa" font-size="11">防 {summary["final_defense"]}</text>'
        + f'<text x="{pl + 142}" y="{pt + 12}" fill="#facc15" font-size="11">金币(归一化, 峰值 {gold_max})</text>'
        + f'<text x="{w - pr}" y="{h - 6}" text-anchor="end" fill="#64748b" font-size="11">总步数 {summary["total_steps"]}</text>'
        + "</svg>"
    )
    return hp_svg, stat_svg


def render_route_html(tower, records, *, title=None, asset_dir=None):
    """Render a self-contained single-file offline interactive HTML route visualizer."""
    payload = build_route_payload(tower, records, title=title, asset_dir=asset_dir)
    summary = payload["summary"]
    hp_svg, stat_svg = render_svg_charts(payload)
    esc_title = html.escape(summary["title"])

    if summary["shop_summary"]:
        shop_text = " / ".join(
            f"{html.escape(item['option'])}×{item['count']}"
            for item in summary["shop_summary"][:4]
        )
    else:
        shop_text = "无商店购买"

    top_loss_rows = []
    for row in payload["top_losses"]:
        top_loss_rows.append(
            f'<tr class="jump-row" data-step="{row["step"]}">'
            f'<td>#{row["step"]}</td>'
            f'<td>F{row["floor"]} ({row["x"]},{row["y"]})</td>'
            f'<td>{html.escape(row["name"])}</td>'
            f'<td class="neg">-{row["loss"]}</td>'
            f'<td>{row["hp_after"]}</td>'
            f'<td>{row["atk"]}/{row["def"]}</td>'
            f"</tr>"
        )
    if not top_loss_rows:
        top_loss_rows.append('<tr><td colspan="6" class="muted">本路线无掉血战斗</td></tr>')

    moment_rows = []
    for m in payload["key_moments"][:120]:
        moment_rows.append(
            f'<tr class="jump-row" data-step="{m["step"]}" data-kind="{html.escape(m["kind"])}">'
            f'<td>#{m["step"]}</td>'
            f'<td>F{m["floor"]}</td>'
            f'<td><span class="tag tag-{html.escape(m["kind"])}">{html.escape(m["kind"])}</span></td>'
            f'<td>{html.escape(m["desc"])}</td>'
            f'<td>{m["hp"]}</td>'
            f"</tr>"
        )
    if not moment_rows:
        moment_rows.append('<tr><td colspan="5" class="muted">无商店/开门/装备事件</td></tr>')

    data_json = _safe_json_for_script(payload)
    mode_badge = "原版游戏贴图 + 矢量双模" if summary["has_native_sprites"] else "内置像素矢量贴图"

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc_title} — 魔塔路线复盘可视化</title>
<style>
:root {{
  --bg: #0b1120;
  --panel: #111827;
  --border: #1f2937;
  --text: #e2e8f0;
  --muted: #94a3b8;
  --accent: #38bdf8;
  --good: #34d399;
  --warn: #fbbf24;
  --bad: #fb7185;
  --cell-size: 36px;
}}
* {{ box-sizing: border-box; }}
body {{
  margin: 0;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft YaHei", sans-serif;
  background: var(--bg);
  color: var(--text);
  line-height: 1.5;
}}
.wrap {{ max-width: 1340px; margin: 0 auto; padding: 18px 20px; }}
header {{
  display: flex; flex-wrap: wrap; justify-content: space-between; align-items: baseline;
  border-bottom: 1px solid var(--border); padding-bottom: 10px; margin-bottom: 16px; gap: 8px;
}}
h1 {{ margin: 0; font-size: 1.4rem; display: flex; align-items: center; gap: 10px; }}
.mode-pill {{
  font-size: 0.75rem; font-weight: 600; padding: 2px 8px; border-radius: 999px;
  background: rgba(56, 189, 248, 0.16); color: #7dd3fc; border: 1px solid rgba(56, 189, 248, 0.35);
}}
.subtitle {{ color: var(--muted); font-size: 0.86rem; }}
.kpi-grid {{
  display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: 12px; margin-bottom: 16px;
}}
.kpi {{
  background: var(--panel); border: 1px solid var(--border);
  border-radius: 10px; padding: 11px 14px;
}}
.kpi .label {{ color: var(--muted); font-size: 0.78rem; }}
.kpi .val {{ font-size: 1.32rem; font-weight: 700; margin-top: 2px; }}
.kpi .sub {{ color: var(--muted); font-size: 0.77rem; margin-top: 2px; }}
.good {{ color: var(--good); }}
.warn {{ color: var(--warn); }}
.neg {{ color: var(--bad); font-weight: 600; }}
.muted {{ color: var(--muted); }}
.charts-grid {{
  display: grid; grid-template-columns: repeat(auto-fit, minmax(360px, 1fr));
  gap: 14px; margin-bottom: 16px;
}}
.card {{
  background: var(--panel); border: 1px solid var(--border);
  border-radius: 10px; padding: 14px;
}}
.card h2 {{ margin: 0 0 10px; font-size: 1.0rem; color: #f8fafc; }}
.chart-svg {{ width: 100%; height: auto; display: block; }}
.chart-jump {{ cursor: pointer; }}
.replay-layout {{
  display: grid; grid-template-columns: minmax(360px, 1.2fr) minmax(310px, 0.8fr);
  gap: 14px; margin-bottom: 16px;
}}
@media (max-width: 960px) {{ .replay-layout {{ grid-template-columns: 1fr; }} }}
.controls {{
  display: flex; flex-wrap: wrap; gap: 6px; align-items: center; margin-bottom: 8px;
}}
button, input[type="search"] {{
  background: #1e293b; color: var(--text); border: 1px solid #334155;
  border-radius: 6px; padding: 5px 10px; font-size: 0.82rem; cursor: pointer;
}}
button:hover {{ border-color: var(--accent); }}
button.active-btn {{ background: #0369a1; border-color: #38bdf8; color: #fff; }}
input[type="range"] {{ flex: 1; min-width: 150px; accent-color: var(--accent); }}
.floor-tabs {{
  display: flex; flex-wrap: wrap; gap: 4px; margin-bottom: 8px; max-height: 62px; overflow-y: auto;
}}
.floor-tab {{
  padding: 2px 7px; font-size: 0.75rem; border-radius: 5px; background: #0f172a;
  border: 1px solid #1e293b; color: #94a3b8; cursor: pointer;
}}
.floor-tab.hero-floor {{ border-color: rgba(56, 189, 248, 0.6); color: #bae6fd; }}
.floor-tab.active-floor {{ background: #0284c7; border-color: #38bdf8; color: #fff; font-weight: 600; }}
.step-banner {{
  background: #0f172a; border: 1px solid var(--border); border-radius: 8px;
  padding: 9px 12px; margin-bottom: 9px; font-size: 0.88rem;
}}
.step-banner strong {{ color: #7dd3fc; }}
.grid-wrap {{
  overflow: auto; background: #020617; border: 1px solid var(--border);
  border-radius: 8px; padding: 12px; display: flex; justify-content: center;
}}
.stage-box {{ position: relative; display: inline-block; }}
.floor-grid {{
  display: grid; gap: 1px; background: #090d16; padding: 2px; border-radius: 6px;
}}
.trail-overlay {{
  position: absolute; inset: 2px; pointer-events: none; z-index: 4;
}}
.cell {{
  width: var(--cell-size); height: var(--cell-size);
  display: flex; align-items: center; justify-content: center;
  position: relative; user-select: none;
  background-repeat: no-repeat; background-position: center center;
  background-size: 100% 100%; image-rendering: pixelated;
}}
.cell:hover {{ outline: 1.5px solid rgba(250, 204, 21, 0.85); z-index: 6; }}
.cell-wall-vec {{
  background:
    linear-gradient(180deg, rgba(255,255,255,0.08) 0%, rgba(0,0,0,0.22) 100%),
    repeating-linear-gradient(0deg, #334155 0px, #334155 8px, #1e293b 8px, #1e293b 10px);
  box-shadow: inset 0 1px 0 rgba(148,163,184,0.25), inset 0 -2px 0 rgba(2,6,23,0.6);
}}
.cell-floor-vec {{
  background: #141c2e;
  box-shadow: inset 0 0 0 1px rgba(30, 41, 59, 0.55);
}}
.cell-trail {{
  box-shadow: inset 0 0 0 2px rgba(56, 189, 248, 0.45);
}}
.cell-target {{
  box-shadow: inset 0 0 0 2px rgba(251, 191, 36, 0.85);
}}
.cell-effect {{
  box-shadow: inset 0 0 0 2px rgba(244, 114, 182, 0.92);
  background-color: rgba(244, 114, 182, 0.16);
}}
.tool-bar {{
  display: flex; flex-wrap: wrap; gap: 6px; margin: -4px 0 9px;
}}
.tool-chip {{
  font-size: 0.76rem; padding: 2px 8px; border-radius: 999px;
  background: #1e293b; border: 1px solid #334155; color: #e2e8f0;
}}
.tool-chip.has-qty {{
  background: rgba(56, 189, 248, 0.14); border-color: rgba(56, 189, 248, 0.45); color: #bae6fd;
}}
.sp-fg {{
  width: 100%; height: 135%; position: absolute; left: 0; bottom: 0;
  background-repeat: no-repeat; background-position: center bottom;
  background-size: contain; image-rendering: pixelated; pointer-events: none; z-index: 2;
}}
.vec-svg {{
  width: 88%; height: 88%; display: block; pointer-events: none; z-index: 2;
  filter: drop-shadow(0 1px 1px rgba(0,0,0,0.65));
}}
.cell-player-ring {{
  outline: 2px solid #38bdf8; box-shadow: 0 0 10px rgba(56, 189, 248, 0.8); z-index: 5;
}}
.dmg-badge {{
  position: absolute; right: 1px; bottom: 0px; z-index: 3;
  font-size: 8.5px; line-height: 1.0; font-weight: 700;
  padding: 1px 2.5px; border-radius: 3px; pointer-events: none;
  background: rgba(2, 6, 23, 0.76); border: 1px solid rgba(51, 65, 85, 0.6);
}}
.dmg-zero {{ color: #4ade80; border-color: rgba(74, 222, 128, 0.45); }}
.dmg-ok {{ color: #fef08a; }}
.dmg-high {{ color: #fb923c; }}
.dmg-dead {{ color: #fb7185; border-color: rgba(251, 113, 133, 0.5); }}
.dmg-inf {{ color: #94a3b8; }}
.trait-dot {{
  position: absolute; left: 1px; top: 1px; z-index: 3;
  font-size: 8px; line-height: 1; font-weight: 700; color: #f9a8d4;
  background: rgba(2, 6, 23, 0.72); padding: 1px 2px; border-radius: 2px; pointer-events: none;
}}
.inspector-box {{
  background: #0b1324; border: 1px solid #1e293b; border-radius: 8px;
  padding: 10px 12px; margin-bottom: 10px; font-size: 0.84rem; min-height: 82px;
}}
.inspector-title {{ font-weight: 700; color: #f8fafc; margin-bottom: 3px; }}
.legend {{
  display: flex; flex-wrap: wrap; gap: 10px; font-size: 0.77rem;
  color: var(--muted); margin-top: 8px;
}}
.tables-grid {{
  display: grid; grid-template-columns: repeat(auto-fit, minmax(380px, 1fr));
  gap: 14px;
}}
.table-scroll {{ max-height: 310px; overflow: auto; }}
table {{ width: 100%; border-collapse: collapse; font-size: 0.83rem; }}
th, td {{ padding: 6px 8px; border-bottom: 1px solid var(--border); text-align: left; }}
th {{ position: sticky; top: 0; background: #0f172a; color: var(--muted); z-index: 1; }}
tr.jump-row {{ cursor: pointer; }}
tr.jump-row:hover {{ background: rgba(56, 189, 248, 0.12); }}
tr.active-row {{ background: rgba(56, 189, 248, 0.24); }}
.tag {{
  display: inline-block; padding: 1px 6px; border-radius: 4px; font-size: 0.74rem;
  background: #1e293b; color: #e2e8f0;
}}
.tag-shop {{ background: #312e81; color: #c7d2fe; }}
.tag-door {{ background: #78350f; color: #fde68a; }}
.tag-goal {{ background: #701a75; color: #f5d0fe; }}
.tag-equip {{ background: #065f46; color: #a7f3d0; }}
.tag-use_break, .tag-use_open_floor_doors {{ background: #9a3412; color: #fed7aa; }}
.tag-use_bomb {{ background: #991b1b; color: #fecaca; }}
.tag-use_fly, .tag-use_jump {{ background: #075985; color: #bae6fd; }}
.tag-use_wand, .tag-use_tool {{ background: #065f46; color: #a7f3d0; }}
.tag-pct_stat, .tag-stat_reset, .tag-gauntlet {{ background: #581c87; color: #e9d5ff; }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>{esc_title} <span class="mode-pill">{mode_badge}</span></h1>
    <div class="subtitle">离线单文件交互式路线复盘 · 悬停任意格子查看怪物战损/临界 · 支持 ← / → 键步进</div>
  </header>

  <section class="kpi-grid">
    <div class="kpi">
      <div class="label">终局出塔 HP</div>
      <div class="val good">{summary["final_hp"]}</div>
      <div class="sub">总交互步数 {summary["total_steps"]} · 击杀 {summary["monster_kills"]} 怪 · 开门 {summary["door_opens"]}</div>
    </div>
    <div class="kpi">
      <div class="label">途中最低血线</div>
      <div class="val warn">{summary["lowest_hp"]}</div>
      <div class="sub">险情发生于第 #{summary["lowest_step"]} 步</div>
    </div>
    <div class="kpi">
      <div class="label">终局面板（攻 / 防 / 魔防 / 金币）</div>
      <div class="val">{summary["final_attack"]} / {summary["final_defense"]} / {summary["final_ward"]} / {summary["final_gold"]}</div>
      <div class="sub">攻防和 {summary["final_attack"] + summary["final_defense"]} · EXP {summary["final_xp"]}</div>
    </div>
    <div class="kpi">
      <div class="label">商店购买摘要（共 {summary["shop_buys"]} 次）</div>
      <div class="val" style="font-size:0.98rem">{shop_text}</div>
      <div class="sub">终局钥匙 {" / ".join(f"{html.escape(k)}:{v}" for k, v in zip(summary["key_names"], summary["final_keys"]))}</div>
    </div>
  </section>

  <section class="charts-grid">
    <div class="card">
      <h2>HP 演化曲线（圆点可点击跳步）</h2>
      {hp_svg}
    </div>
    <div class="card">
      <h2>攻防与金币演化曲线</h2>
      {stat_svg}
    </div>
  </section>

  <section class="replay-layout">
    <div class="card">
      <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:6px;margin-bottom:8px">
        <h2 id="floor-heading" style="margin:0">交互式楼层地图</h2>
        <div style="display:flex;gap:6px;flex-wrap:wrap">
          <button id="btn-sprite-mode" type="button" style="display:none">贴图: 原版</button>
          <button id="btn-dmg-toggle" type="button" class="active-btn">战损角标: 开</button>
          <button id="btn-trail-toggle" type="button" class="active-btn">步内轨迹: 开</button>
        </div>
      </div>
      <div class="controls">
        <button id="btn-prev" type="button">← 上一步</button>
        <button id="btn-play" type="button">播放</button>
        <button id="btn-next" type="button">下一步 →</button>
        <input id="step-slider" type="range" min="0" max="{summary["total_steps"]}" value="0">
        <span id="step-counter" class="muted">0 / {summary["total_steps"]}</span>
      </div>
      <div id="floor-tabs" class="floor-tabs"></div>
      <div id="step-banner" class="step-banner">加载中...</div>
      <div class="grid-wrap">
        <div class="stage-box">
          <div id="floor-grid" class="floor-grid"></div>
          <svg id="trail-svg" class="trail-overlay"></svg>
        </div>
      </div>
      <div class="legend">
        <span>🟢 右下角绿字 0 = 当前无损击杀</span>
        <span>🟡 黄/橙字 = 当前实时战损</span>
        <span>🔴 致死/??? = 当前血量不足或未破防</span>
        <span>🔹 青色连线 = 本步移动轨迹</span>
      </div>
    </div>

    <div class="card">
      <h2>格子透视面板 & 勇士状态</h2>
      <div id="state-detail" class="step-banner"></div>
      <div id="tool-bar" class="tool-bar" style="display:none"></div>
      <div id="cell-inspector" class="inspector-box">
        <div class="inspector-title">将鼠标悬停在地图任意格子上</div>
        <div class="muted">可实时查看该怪物的攻防血金、特殊属性、当前战损、下一攻临界减伤，以及本路线将在第几步处理它。</div>
      </div>
      <h2 style="margin-top:10px">当前步临界点雷达 Top-3（+1/+2/+5 攻防）</h2>
      <div class="table-scroll" style="max-height:140px">
        <table>
          <thead><tr><th>怪物</th><th>当前损血</th><th>最高收益临界</th></tr></thead>
          <tbody id="radar-tbody"></tbody>
        </table>
      </div>
      <h2 style="margin-top:10px">近期动作序列（点击跳步）</h2>
      <div class="table-scroll" style="max-height:255px">
        <table>
          <thead><tr><th>步</th><th>层</th><th>动作解读</th><th>HP变化</th></tr></thead>
          <tbody id="nearby-tbody"></tbody>
        </table>
      </div>
    </div>
  </section>

  <section class="tables-grid">
    <div class="card">
      <h2>Top 战损排行（点击跳转对应回合）</h2>
      <div class="table-scroll">
        <table>
          <thead><tr><th>步</th><th>位置</th><th>怪物</th><th>战损</th><th>战后HP</th><th>攻/防</th></tr></thead>
          <tbody>{"".join(top_loss_rows)}</tbody>
        </table>
      </div>
    </div>

    <div class="card">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:8px">
        <h2 style="margin:0">关键加点 / 开门 / 商店时刻</h2>
        <input id="moment-filter" type="search" placeholder="筛选关键字...">
      </div>
      <div class="table-scroll">
        <table>
          <thead><tr><th>步</th><th>楼层</th><th>类别</th><th>说明</th><th>HP</th></tr></thead>
          <tbody id="moment-tbody">{"".join(moment_rows)}</tbody>
        </table>
      </div>
    </div>
  </section>
</div>

<script id="route-data" type="application/json">{data_json}</script>
<script>
(function() {{
  const DATA = JSON.parse(document.getElementById("route-data").textContent);
  const steps = DATA.steps;
  const floors = DATA.floors;
  const sprites = DATA.sprites || {{}};
  const heroSprites = DATA.hero_sprites || {{}};
  const hasNative = Boolean(DATA.summary.has_native_sprites && Object.keys(sprites).length > 0);
  const keyNames = DATA.summary.key_names || ["黄", "蓝", "红", "绿"];
  const difficulty = DATA.summary.difficulty || "hard";
  const useWard = DATA.summary.use_ward !== false;

  let cur = 0;
  let viewFloor = steps[0] ? steps[0].floor : 1;
  let timer = null;
  let useNativeSprites = hasNative;
  let showDamage = true;
  let showTrail = true;

  const slider = document.getElementById("step-slider");
  const counter = document.getElementById("step-counter");
  const banner = document.getElementById("step-banner");
  const floorHeading = document.getElementById("floor-heading");
  const floorTabsEl = document.getElementById("floor-tabs");
  const gridEl = document.getElementById("floor-grid");
  const trailSvg = document.getElementById("trail-svg");
  const detailEl = document.getElementById("state-detail");
  const toolBarEl = document.getElementById("tool-bar");
  const inspectorEl = document.getElementById("cell-inspector");
  const nearbyBody = document.getElementById("nearby-tbody");
  const playBtn = document.getElementById("btn-play");
  const spriteBtn = document.getElementById("btn-sprite-mode");
  const dmgBtn = document.getElementById("btn-dmg-toggle");
  const trailBtn = document.getElementById("btn-trail-toggle");

  if (hasNative) {{
    spriteBtn.style.display = "";
    spriteBtn.classList.add("active-btn");
    spriteBtn.addEventListener("click", () => {{
      useNativeSprites = !useNativeSprites;
      spriteBtn.textContent = useNativeSprites ? "贴图: 原版" : "贴图: 矢量";
      spriteBtn.classList.toggle("active-btn", useNativeSprites);
      render();
    }});
  }}
  dmgBtn.addEventListener("click", () => {{
    showDamage = !showDamage;
    dmgBtn.textContent = "战损角标: " + (showDamage ? "开" : "关");
    dmgBtn.classList.toggle("active-btn", showDamage);
    render();
  }});
  trailBtn.addEventListener("click", () => {{
    showTrail = !showTrail;
    trailBtn.textContent = "步内轨迹: " + (showTrail ? "开" : "关");
    trailBtn.classList.toggle("active-btn", showTrail);
    render();
  }});

  // Exact browser mirror of StaticTowerIR.battle_loss
  function battleLoss(enemy, atk, def, ward, heroHp, hatred = 0) {{
    if (!enemy || enemy.length < 7) return null;
    const hp = enemy[0], eAtk = enemy[1], eDef = enemy[2];
    const first = Boolean(enemy[4]), magic = enemy[5], hits = Math.max(1, enemy[6] || 1);
    const solid = enemy[7] || 0;
    const extra = enemy[9] || [];
    let effWard = useWard ? ward : 0;

    let strike = atk - eDef;
    if (strike <= 0) return null;
    if (solid > 0 && strike > solid) strike = solid;
    if (difficulty === "easy") {{
      strike = Math.trunc(strike * 1.12);
      effWard = effWard + Math.floor(effWard / 2);
    }}
    let defEff = (magic === 1 || magic === true) ? 0 : (def - Math.trunc(def * Number(magic || 0)));
    let breakDmg = 0, counterFlat = 0, counterAtk = 0, purgeDmg = 0, fixedDmg = 0, vampDmg = 0;
    let counterMode = 0, vampAdd = false, hasHatred = false, selfDestruct = false;
    if (extra.length > 0) {{
      const breakArmor = extra[0] || 0, counterRatio = extra[1] || 0;
      counterMode = extra[2] || 0;
      const purgeRatio = extra[3] || 0;
      fixedDmg = extra[4] || 0;
      const vampRatio = extra[5] || 0;
      vampAdd = Boolean(extra[6]);
      hasHatred = Boolean(extra[7]);
      selfDestruct = Boolean(extra[8]);
      if (vampRatio && heroHp > 0) vampDmg = Math.trunc(heroHp * vampRatio);
      if (breakArmor) breakDmg = Math.trunc(def * breakArmor);
      if (counterRatio && counterMode === 2) counterAtk = Math.trunc(atk * counterRatio);
      else if (counterRatio && (counterMode === 1 || counterMode === 3)) counterFlat = Math.trunc(atk * counterRatio);
      if (purgeRatio && effWard > 0) purgeDmg = Math.trunc(effWard * purgeRatio);
    }}
    const effHp = vampAdd ? (hp + vampDmg) : hp;
    const heroTurns = Math.floor((effHp + strike - 1) / strike);
    const enemyTurns = heroTurns - 1 + (first ? 1 : 0);
    const perHit = Math.max(0, eAtk + counterAtk - defEff);
    const counterTurns = (counterMode === 3) ? heroTurns : (enemyTurns + 1);
    const extraDmg = breakDmg + purgeDmg + vampDmg + (counterFlat ? counterTurns * counterFlat : 0);
    let loss = Math.max(0, enemyTurns * perHit * hits + extraDmg - effWard) + fixedDmg + (hasHatred ? (hatred || 0) : 0);
    if (difficulty === "normal") {{
      loss = Math.trunc(loss * 0.96);
    }} else if (difficulty === "easy") {{
      loss = Math.trunc(loss * 0.90);
    }}
    if (selfDestruct && heroHp > 0 && loss < heroHp) {{
      loss = heroHp - 1;
    }}
    return loss;
  }}

  function enemyTraits(enemy) {{
    if (!enemy) return [];
    const t = [];
    if (enemy[4]) t.push("先攻");
    if (enemy[5] === 1 || enemy[5] === true) t.push("魔攻");
    else if (enemy[5] > 0) t.push("穿防" + Math.round(enemy[5] * 100) + "%");
    if ((enemy[6] || 1) > 1) t.push(enemy[6] + "连击");
    if ((enemy[7] || 0) > 0) t.push("坚固(" + enemy[7] + ")");
    const ex = enemy[9] || [];
    if (ex[0]) t.push("破甲");
    if (ex[1]) t.push("反击");
    if (ex[3]) t.push("净化");
    if (ex[4]) t.push("固伤" + ex[4]);
    if (ex[5]) t.push((ex[6] ? "吸血+" : "吸血") + Math.round(ex[5] * 100) + "%");
    if (ex[7]) t.push("仇恨");
    if (ex[8]) t.push("自爆");
    return t;
  }}

  function resolveMonsterAtStep(ev, stepIdx) {{
    let name = ev.name, icon = ev.icon, enemy = ev.enemy, sp = ev.sprite;
    if (ev.mutations) {{
      for (const m of ev.mutations) {{
        if (stepIdx >= m.trigger_step) {{
          if (m.name) name = m.name;
          if (m.icon) icon = m.icon;
          if (m.enemy) enemy = m.enemy;
          if (m.sprite) sp = m.sprite;
        }}
      }}
    }}
    return {{ name, icon, enemy, sprite: sp }};
  }}

  function monsterColor(name, icon) {{
    if (name.includes("绿") || name.includes("青")) return "#4ade80";
    if (name.includes("红") || name.includes("血") || name.includes("火")) return "#f87171";
    if (name.includes("黑") || name.includes("暗") || name.includes("冥")) return "#94a3b8";
    if (name.includes("金") || name.includes("黄")) return "#facc15";
    if (name.includes("蓝") || name.includes("冰") || name.includes("水")) return "#60a5fa";
    if (name.includes("紫") || name.includes("魔")) return "#c084fc";
    if (name.includes("白") || name.includes("银")) return "#e2e8f0";
    if (icon === "mon-slime") return "#4ade80";
    if (icon === "mon-bat") return "#a78bfa";
    if (icon === "mon-skeleton") return "#cbd5e1";
    if (icon === "mon-wizard") return "#c084fc";
    if (icon === "mon-boss") return "#fb7185";
    return "#fb923c";
  }}

  // Built-in Tier-1 crisp pixel-vector SVG icons (zero external assets)
  function renderVectorSvg(icon, name) {{
    const c = monsterColor(name || "", icon);
    const shapes = {{
      "hero-down": '<circle cx="16" cy="9" r="5" fill="#fde68a"/><path d="M10 8c0-4 12-4 12 0l-2-2h-8z" fill="#0284c7"/><rect x="11" y="14" width="10" height="10" rx="2" fill="#38bdf8"/><rect x="7" y="15" width="5" height="9" rx="1.5" fill="#e2e8f0" stroke="#0284c7"/><path d="M23 11l3 9-3 2z" fill="#f8fafc"/><rect x="12" y="24" width="3" height="5" fill="#475569"/><rect x="17" y="24" width="3" height="5" fill="#475569"/>',
      "hero-up": '<path d="M10 9c0-5 12-5 12 0v4H10z" fill="#0284c7"/><rect x="11" y="14" width="10" height="10" rx="2" fill="#0369a1"/><path d="M9 14h14l-2 10H11z" fill="#dc2626"/><rect x="12" y="24" width="3" height="5" fill="#475569"/><rect x="17" y="24" width="3" height="5" fill="#475569"/>',
      "hero-left": '<circle cx="15" cy="9" r="5" fill="#fde68a"/><path d="M11 6h10v5h-6z" fill="#0284c7"/><rect x="12" y="14" width="8" height="10" rx="2" fill="#38bdf8"/><path d="M6 12l5 4v6l-5-4z" fill="#f8fafc"/><rect x="13" y="24" width="5" height="5" fill="#475569"/>',
      "hero-right": '<circle cx="17" cy="9" r="5" fill="#fde68a"/><path d="M11 6h10v5h-4z" fill="#0284c7"/><rect x="12" y="14" width="8" height="10" rx="2" fill="#38bdf8"/><path d="M26 12l-5 4v6l5-4z" fill="#f8fafc"/><rect x="14" y="24" width="5" height="5" fill="#475569"/>',
      "stair-up": '<rect x="4" y="22" width="24" height="5" fill="#64748b"/><rect x="9" y="16" width="19" height="6" fill="#94a3b8"/><rect x="14" y="10" width="14" height="6" fill="#cbd5e1"/><rect x="19" y="4" width="9" height="6" fill="#e2e8f0"/><path d="M7 13l5-6 5 6h-3v5h-4v-5z" fill="#38bdf8"/>',
      "stair-down": '<rect x="4" y="5" width="9" height="6" fill="#e2e8f0"/><rect x="4" y="11" width="14" height="6" fill="#cbd5e1"/><rect x="4" y="17" width="19" height="6" fill="#94a3b8"/><rect x="4" y="23" width="24" height="5" fill="#64748b"/><path d="M22 6h4v5h3l-5 6-5-6h3z" fill="#fbbf24"/>',
      "portal": '<circle cx="16" cy="16" r="11" fill="none" stroke="#38bdf8" stroke-width="2.5" stroke-dasharray="4,2"/><circle cx="16" cy="16" r="6" fill="rgba(56,189,248,0.35)"/>',
      "shop": '<path d="M6 25h20v4H6z" fill="#64748b"/><path d="M9 13h14l2 12H7z" fill="#6366f1"/><circle cx="16" cy="9" r="4.5" fill="#fbbf24"/><path d="M12 18h8v3h-8z" fill="#fde68a"/>',
      "goal": '<path d="M6 23l3-12 7 6 7-6 3 12z" fill="#facc15" stroke="#ca8a04"/><circle cx="9" cy="9" r="2" fill="#f472b6"/><circle cx="16" cy="7" r="2.2" fill="#38bdf8"/><circle cx="23" cy="9" r="2" fill="#4ade80"/>',
      "coin": '<circle cx="16" cy="16" r="10" fill="#facc15" stroke="#ca8a04" stroke-width="2"/><text x="16" y="20" text-anchor="middle" font-size="12" font-weight="700" fill="#713f12">G</text>',
      "sword": '<path d="M23 5l4 4-12 12-4-4z" fill="#e2e8f0"/><path d="M9 17l6 6-2 2-6-6z" fill="#facc15"/><path d="M6 24l3-3 2 2-3 3z" fill="#92400e"/>',
      "shield": '<path d="M16 4l10 4v8c0 6-4.5 10.5-10 12-5.5-1.5-10-6-10-12V8z" fill="#3b82f6" stroke="#e2e8f0" stroke-width="2"/><path d="M16 7v18" stroke="#93c5fd" stroke-width="1.8"/>',
      "wall-break": '<rect x="3" y="3" width="26" height="26" rx="2" fill="#78350f" stroke="#fbbf24" stroke-width="1.6" stroke-dasharray="4,2"/><path d="M9 11l6 5-4 6m11-11l-5 6 4 5" stroke="#fde68a" stroke-width="1.8" fill="none"/>',
      "tool-bomb": '<circle cx="16" cy="18" r="8" fill="#1e293b" stroke="#f87171" stroke-width="2"/><path d="M16 10c1-4 4-5 7-4" fill="none" stroke="#fbbf24" stroke-width="2"/><circle cx="24" cy="6" r="2.2" fill="#facc15"/>',
      "tool-wand": '<line x1="8" y1="26" x2="22" y2="10" stroke="#a78bfa" stroke-width="3" stroke-linecap="round"/><polygon points="22,4 24,9 29,9 25,12 26,17 22,14 18,17 19,12 15,9 20,9" fill="#fde047"/>',
      "tool-pickaxe": '<line x1="8" y1="25" x2="20" y2="13" stroke="#d97706" stroke-width="3" stroke-linecap="round"/><path d="M12 7c6 0 11 4 13 10l-4 1c-1-4-5-7-9-7z" fill="#cbd5e1" stroke="#38bdf8" stroke-width="1.2"/>',
      "tool-fly": '<path d="M5 19c4-9 12-13 22-12-3 6-7 10-13 12l-5 5z" fill="#38bdf8" stroke="#e0f2fe" stroke-width="1.4"/><path d="M10 18l9-6" stroke="#0f172a" stroke-width="1.5"/>',
      "tool-item": '<rect x="7" y="7" width="18" height="18" rx="4" fill="#0ea5e9" stroke="#e0f2fe" stroke-width="1.6"/><circle cx="16" cy="16" r="4" fill="#fde047"/>',
      "npc": '<circle cx="16" cy="10" r="5" fill="#fcd34d"/><path d="M9 26c0-6 14-6 14 0z" fill="#a855f7"/>'
    }};
    if (icon.startsWith("door-")) {{
      const dc = {{ "door-yellow": "#eab308", "door-blue": "#0284c7", "door-red": "#dc2626", "door-green": "#16a34a", "door-steel": "#64748b", "door-special": "#9333ea" }}[icon] || "#eab308";
      return '<svg viewBox="0 0 32 32" class="vec-svg"><path d="M5 29V11a11 11 0 0 1 22 0v18z" fill="' + dc + '" stroke="#cbd5e1" stroke-width="1.8"/><line x1="16" y1="3" x2="16" y2="29" stroke="rgba(0,0,0,0.45)" stroke-width="1.6"/><circle cx="19.5" cy="17" r="2" fill="#0f172a"/></svg>';
    }}
    if (icon.startsWith("key-")) {{
      const kc = {{ "key-yellow": "#facc15", "key-blue": "#38bdf8", "key-red": "#f87171", "key-green": "#4ade80", "key-bundle": "#f59e0b", "key-steel": "#cbd5e1" }}[icon] || "#facc15";
      return '<svg viewBox="0 0 32 32" class="vec-svg"><circle cx="11" cy="11" r="5.5" fill="none" stroke="' + kc + '" stroke-width="3"/><path d="M15 15l11 11m-3-3l-3 3m-2-5l-3 3" stroke="' + kc + '" stroke-width="2.8" stroke-linecap="round"/></svg>';
    }}
    if (icon.startsWith("gem-")) {{
      const gc = {{ "gem-red": "#fb7185", "gem-blue": "#38bdf8", "gem-green": "#4ade80", "gem-all": "#e879f9" }}[icon] || "#fb7185";
      return '<svg viewBox="0 0 32 32" class="vec-svg"><polygon points="16,4 27,13 16,28 5,13" fill="' + gc + '" stroke="#fff" stroke-width="1.3"/><polygon points="16,4 22,13 16,28 10,13" fill="rgba(255,255,255,0.22)"/></svg>';
    }}
    if (icon.startsWith("potion-")) {{
      const pc = {{ "potion-red": "#f43f5e", "potion-blue": "#38bdf8", "potion-yellow": "#facc15", "potion-green": "#34d399" }}[icon] || "#f43f5e";
      return '<svg viewBox="0 0 32 32" class="vec-svg"><rect x="13" y="4" width="6" height="4" rx="1" fill="#d97706"/><path d="M13 8h6v3l6 8a7 7 0 0 1-5 10H12a7 7 0 0 1-5-10l6-8z" fill="rgba(226,232,240,0.25)" stroke="#cbd5e1" stroke-width="1.5"/><path d="M8.5 19h15a6 6 0 0 1-4 8.5h-7a6 6 0 0 1-4-8.5z" fill="' + pc + '"/></svg>';
    }}
    if (icon === "mon-slime") {{
      return '<svg viewBox="0 0 32 32" class="vec-svg"><path d="M5 24c0-9 5-15 11-15s11 6 11 15c0 3-4 4-11 4S5 27 5 24z" fill="' + c + '" stroke="#0f172a" stroke-width="1.5"/><circle cx="12" cy="18" r="2" fill="#0f172a"/><circle cx="20" cy="18" r="2" fill="#0f172a"/><circle cx="11.5" cy="17.5" r="0.8" fill="#fff"/><circle cx="19.5" cy="17.5" r="0.8" fill="#fff"/></svg>';
    }}
    if (icon === "mon-bat") {{
      return '<svg viewBox="0 0 32 32" class="vec-svg"><path d="M2 12c5-4 9-1 10 3l4-3 4 3c1-4 5-7 10-3-2 6-5 9-9 7l-5 6-5-6c-4 2-7-1-9-7z" fill="' + c + '" stroke="#0f172a" stroke-width="1.3"/><circle cx="14" cy="15" r="1.4" fill="#fef08a"/><circle cx="18" cy="15" r="1.4" fill="#fef08a"/></svg>';
    }}
    if (icon === "mon-skeleton" || icon === "mon-zombie") {{
      return '<svg viewBox="0 0 32 32" class="vec-svg"><circle cx="16" cy="12" r="7.5" fill="' + c + '"/><rect x="12" y="18" width="8" height="6" rx="1" fill="' + c + '"/><circle cx="13" cy="12" r="2" fill="#0f172a"/><circle cx="19" cy="12" r="2" fill="#0f172a"/><line x1="14" y1="21" x2="14" y2="24" stroke="#0f172a"/><line x1="16" y1="21" x2="16" y2="24" stroke="#0f172a"/><line x1="18" y1="21" x2="18" y2="24" stroke="#0f172a"/></svg>';
    }}
    if (icon === "mon-wizard") {{
      return '<svg viewBox="0 0 32 32" class="vec-svg"><path d="M16 3l8 11H8z" fill="' + c + '"/><path d="M6 14h20l-3 2H9z" fill="#facc15"/><path d="M9 16h14l2 12H7z" fill="' + c + '"/><circle cx="13.5" cy="18.5" r="1.3" fill="#fef08a"/><circle cx="18.5" cy="18.5" r="1.3" fill="#fef08a"/></svg>';
    }}
    if (icon === "mon-boss") {{
      return '<svg viewBox="0 0 32 32" class="vec-svg"><path d="M6 6l5 6 5-5 5 5 5-6-2 10H8z" fill="' + c + '" stroke="#fde047" stroke-width="1.3"/><rect x="8" y="15" width="16" height="12" rx="3" fill="' + c + '"/><circle cx="12.5" cy="20" r="2" fill="#fef08a"/><circle cx="19.5" cy="20" r="2" fill="#fef08a"/></svg>';
    }}
    if (icon.startsWith("mon-")) {{
      return '<svg viewBox="0 0 32 32" class="vec-svg"><path d="M9 10a7 7 0 0 1 14 0v14H9z" fill="' + c + '" stroke="#e2e8f0" stroke-width="1.3"/><rect x="11" y="13" width="10" height="3" fill="#0f172a"/><circle cx="13.5" cy="14.5" r="1" fill="#f87171"/><circle cx="18.5" cy="14.5" r="1" fill="#f87171"/><path d="M25 8v18" stroke="#e2e8f0" stroke-width="2"/></svg>';
    }}
    return '<svg viewBox="0 0 32 32" class="vec-svg">' + (shapes[icon] || shapes["npc"]) + '</svg>';
  }}

  function setStep(idx) {{
    cur = Math.max(0, Math.min(steps.length - 1, idx));
    viewFloor = steps[cur].floor;
    slider.value = String(cur);
    counter.textContent = cur + " / " + (steps.length - 1);
    render();
  }}

  function renderFloorTabs(heroFloor) {{
    floorTabsEl.innerHTML = "";
    const fkeys = Object.keys(floors).sort((a, b) => Number(a) - Number(b));
    if (fkeys.length <= 1) return;
    for (const fk of fkeys) {{
      const fd = floors[fk];
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "floor-tab"
        + (fd.floor === heroFloor ? " hero-floor" : "")
        + (fd.floor === viewFloor ? " active-floor" : "");
      btn.textContent = fd.title || ("F" + fd.floor);
      btn.addEventListener("click", () => {{
        viewFloor = fd.floor;
        render();
      }});
      floorTabsEl.appendChild(btn);
    }}
  }}

  function formatCompactDmg(loss) {{
    if (loss === null) return "???";
    if (loss >= 100000) return Math.round(loss / 1000) + "k";
    if (loss >= 10000) return (loss / 1000).toFixed(1) + "k";
    return String(loss);
  }}

  function updateInspector(info) {{
    inspectorEl.innerHTML = "";
    const titleDiv = document.createElement("div");
    titleDiv.className = "inspector-title";
    titleDiv.textContent = info.title;
    const bodyDiv = document.createElement("div");
    bodyDiv.textContent = info.body;
    inspectorEl.append(titleDiv, bodyDiv);
    if (info.sub) {{
      const subDiv = document.createElement("div");
      subDiv.className = "muted";
      subDiv.style.marginTop = "3px";
      subDiv.textContent = info.sub;
      inspectorEl.appendChild(subDiv);
    }}
  }}

  function render() {{
    const s = steps[cur];
    const fdata = floors[String(viewFloor)] || floors[String(s.floor)];
    const fTitle = fdata ? (fdata.title || ("F" + fdata.floor)) : ("F" + viewFloor);
    floorHeading.textContent = "楼层地图 · " + fTitle + (viewFloor !== s.floor ? "（预览他层，勇者在 F" + s.floor + "）" : "");

    banner.innerHTML = "";
    const stStrong = document.createElement("strong");
    stStrong.textContent = "第 #" + s.step + " 步";
    banner.append(stStrong, document.createTextNode(" · " + fTitle + " (" + s.x + "," + s.y + ") · " + (s.narration || s.label)));

    const kStr = (s.keys || []).map((v, i) => (keyNames[i] || ("K" + i)) + ":" + v).join("  ");
    detailEl.textContent = "HP " + s.hp + " | 攻 " + s.atk + " | 防 " + s.def
      + " | 魔防 " + s.ward + " | 金币 " + s.gold + " | EXP " + s.xp + " | 钥匙 " + kStr;

    if (toolBarEl) {{
      const chips = [];
      if ((s.bombs || 0) > 0 || (DATA.summary.has_tools && s.bombs !== undefined && steps.some(st => (st.bombs || 0) > 0))) {{
        chips.push(["炸弹", s.bombs || 0]);
      }}
      if ((s.wands || 0) > 0 || (DATA.summary.has_tools && s.wands !== undefined && steps.some(st => (st.wands || 0) > 0))) {{
        chips.push(["生命魔杖", s.wands || 0]);
      }}
      for (const pair of (s.tools || [])) {{
        chips.push([pair[0], pair[1]]);
      }}
      toolBarEl.innerHTML = "";
      if (chips.length > 0) {{
        toolBarEl.style.display = "flex";
        for (const [nm, qty] of chips) {{
          const sp = document.createElement("span");
          sp.className = "tool-chip" + (qty > 0 ? " has-qty" : "");
          sp.textContent = nm + ": " + qty;
          toolBarEl.appendChild(sp);
        }}
      }} else {{
        toolBarEl.style.display = "none";
      }}
    }}

    renderFloorTabs(s.floor);
    renderGrid(s, fdata);
    renderRadar(s, fdata);
    renderNearby(cur);
  }}

  function renderRadar(s, fdata) {{
    const radarBody = document.getElementById("radar-tbody");
    if (!radarBody) return;
    radarBody.innerHTML = "";
    const deltas = [1, 2, 5];
    const items = [];
    const seen = new Set();
    const scanFloor = (fd) => {{
      if (!fd) return;
      for (const ev of fd.events || []) {{
        if (ev.kind !== "monster") continue;
        if (ev.cleared_step !== null && ev.cleared_step !== undefined && ev.cleared_step <= cur) continue;
        const resolved = resolveMonsterAtStep(ev, cur);
        const en = resolved.enemy;
        if (!en) continue;
        const key = (resolved.name || ev.name) + "|" + en.join(",");
        if (seen.has(key)) continue;
        seen.add(key);
        const baseLoss = battleLoss(en, s.atk, s.def, s.ward, s.hp, s.hatred || 0);
        let bestSave = 0;
        let breaksDef = false;
        let bestTip = "";
        for (const d of deltas) {{
          const atkLoss = battleLoss(en, s.atk + d, s.def, s.ward, s.hp, s.hatred || 0);
          if (atkLoss !== null) {{
            if (baseLoss === null) {{
              if (!breaksDef) {{
                breaksDef = true;
                bestSave = 1e9 - d;
                bestTip = "+" + d + "攻破防(损" + atkLoss + ")";
              }}
            }} else if (atkLoss < baseLoss) {{
              const saved = baseLoss - atkLoss;
              if (saved > bestSave) {{
                bestSave = saved;
                bestTip = "+" + d + "攻省" + saved + "血";
              }}
            }}
          }}
          const defLoss = battleLoss(en, s.atk, s.def + d, s.ward, s.hp, s.hatred || 0);
          if (defLoss !== null && baseLoss !== null && defLoss < baseLoss) {{
            const saved = baseLoss - defLoss;
            if (saved > bestSave) {{
              bestSave = saved;
              bestTip = "+" + d + "防省" + saved + "血";
            }}
          }}
        }}
        if (bestSave > 0) {{
          items.push({{
            name: resolved.name || ev.name,
            floor: fd.floor,
            x: ev.x,
            y: ev.y,
            baseLoss,
            bestSave,
            breaksDef,
            bestTip,
            en,
            ev
          }});
        }}
      }}
    }};
    scanFloor(fdata);
    items.sort((a, b) => (b.bestSave - a.bestSave) || ((a.baseLoss === null ? 1 : 0) - (b.baseLoss === null ? 1 : 0)) || ((a.baseLoss || 0) - (b.baseLoss || 0)));
    const top = items.slice(0, 3);
    if (top.length === 0) {{
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 3;
      td.className = "muted";
      td.textContent = "本层当前无可优化临界点";
      tr.appendChild(td);
      radarBody.appendChild(tr);
      return;
    }}
    for (const item of top) {{
      const tr = document.createElement("tr");
      tr.className = "jump-row";
      const td1 = document.createElement("td");
      td1.textContent = item.name;
      const td2 = document.createElement("td");
      td2.textContent = item.baseLoss === null ? "未破防" : String(item.baseLoss);
      td2.className = item.baseLoss === null || item.baseLoss >= s.hp ? "neg" : "warn";
      const td3 = document.createElement("td");
      td3.textContent = item.bestTip;
      td3.className = "good";
      tr.append(td1, td2, td3);
      tr.addEventListener("click", () => {{
        const traits = enemyTraits(item.en);
        const planTxt = item.ev.cleared_step ? ("本路线将在第 #" + item.ev.cleared_step + " 步处理") : "本路线未触发/保留到终局";
        updateInspector({{
          title: item.name + " @ F" + item.floor + " (" + item.x + "," + item.y + ")  [" + (traits.join(" / ") || "普通怪") + "]",
          body: "HP " + item.en[0] + " · 攻 " + item.en[1] + " · 防 " + item.en[2] + " ｜ " + item.bestTip,
          sub: planTxt
        }});
      }});
      radarBody.appendChild(tr);
    }}
  }}

  function renderGrid(s, fdata) {{
    gridEl.innerHTML = "";
    trailSvg.innerHTML = "";
    if (!fdata) {{
      gridEl.textContent = "无楼层网格数据";
      return;
    }}
    const cellPx = 36, gapPx = 1, padPx = 2;
    gridEl.style.gridTemplateColumns = "repeat(" + fdata.width + ", " + cellPx + "px)";

    const cellSet = new Set(fdata.cells.map(c => c[0] + "," + c[1]));
    for (const bc of (fdata.broken_cells || [])) {{
      if (bc[2] <= cur) {{
        cellSet.add(bc[0] + "," + bc[1]);
      }}
    }}
    const affectedSet = new Set((s.affected_cells || []).map(p => p[0] + "," + p[1]));
    const walkOnFloor = (s.walk || []).filter(p => p[0] === fdata.floor);
    const trailSet = new Set(walkOnFloor.map(p => p[1] + "," + p[2]));

    const evMap = new Map();
    for (const ev of fdata.events || []) {{
      if (ev.spawn_step !== undefined && ev.spawn_step !== null && cur < ev.spawn_step) continue;
      if (ev.cleared_step === null || ev.cleared_step === undefined || ev.cleared_step > cur) {{
        if (!evMap.has(ev.x + "," + ev.y)) {{
          evMap.set(ev.x + "," + ev.y, ev);
        }}
      }}
    }}
    const shopMap = new Map((fdata.shops || []).map(sh => [sh.x + "," + sh.y, sh]));
    const portalMap = new Map((fdata.portals || []).map(p => [p[0] + "," + p[1], p]));
    const bgGrid = fdata.bg_grid || null;

    const frag = document.createDocumentFragment();
    for (let dy = 0; dy < fdata.height; dy++) {{
      const y = fdata.min_y + dy;
      for (let dx = 0; dx < fdata.width; dx++) {{
        const x = fdata.min_x + dx;
        const key = x + "," + y;
        const div = document.createElement("div");
        div.className = "cell";

        const bgSid = (useNativeSprites && bgGrid && bgGrid[dy]) ? bgGrid[dy][dx] : null;
        if (bgSid && sprites[bgSid]) {{
          div.style.backgroundImage = 'url("' + sprites[bgSid] + '")';
        }} else {{
          const isWalkable = cellSet.has(key) || evMap.has(key) || shopMap.has(key) || portalMap.has(key);
          div.classList.add(isWalkable ? "cell-floor-vec" : "cell-wall-vec");
        }}

        if (showTrail && fdata.floor === s.floor && trailSet.has(key)) {{
          div.classList.add("cell-trail");
        }}
        if (fdata.floor === s.ev_floor && x === s.ev_x && y === s.ev_y && cur > 0) {{
          div.classList.add("cell-target");
        }}
        if (cur > 0 && affectedSet.has(key)) {{
          div.classList.add("cell-effect");
        }}

        let inspectInfo = {{
          title: (fdata.title || ("F" + fdata.floor)) + " (" + x + ", " + y + ")",
          body: cellSet.has(key) ? "可通行地面" : "墙体 / 障碍",
          sub: ""
        }};

        // Static portal indicator in vector mode
        if (portalMap.has(key)) {{
          const p = portalMap.get(key);
          const dstTitle = floors[String(p[2])] ? floors[String(p[2])].title : ("F" + p[2]);
          inspectInfo.body = "楼梯 / 传送点 → " + dstTitle + " (" + p[3] + ", " + p[4] + ")";
          if (!bgSid) {{
            const pIcon = p[2] > fdata.floor ? "stair-up" : (p[2] < fdata.floor ? "stair-down" : "portal");
            div.insertAdjacentHTML("beforeend", renderVectorSvg(pIcon, ""));
          }}
        }}

        // Dynamic event or shop foreground
        if (evMap.has(key)) {{
          const ev = evMap.get(key);
          const resolved = ev.kind === "monster" ? resolveMonsterAtStep(ev, cur) : ev;
          const spId = useNativeSprites ? resolved.sprite : null;
          if (spId && sprites[spId]) {{
            const fg = document.createElement("div");
            fg.className = "sp-fg";
            fg.style.backgroundImage = 'url("' + sprites[spId] + '")';
            div.appendChild(fg);
          }} else {{
            div.insertAdjacentHTML("beforeend", renderVectorSvg(resolved.icon || ev.icon || "npc", resolved.name || ev.name));
          }}

          const planTxt = ev.cleared_step ? ("本路线将在第 #" + ev.cleared_step + " 步处理") : "本路线未触发/保留到终局";
          if (ev.kind === "monster" && resolved.enemy) {{
            const en = resolved.enemy;
            const loss = battleLoss(en, s.atk, s.def, s.ward, s.hp, s.hatred || 0);
            const nextLoss = battleLoss(en, s.atk + 1, s.def, s.ward, s.hp, s.hatred || 0);
            const traits = enemyTraits(en);

            if (showDamage) {{
              const b = document.createElement("span");
              b.className = "dmg-badge ";
              if (loss === null) {{ b.className += "dmg-inf"; b.textContent = "???"; }}
              else if (loss === 0) {{ b.className += "dmg-zero"; b.textContent = "0"; }}
              else if (loss >= s.hp) {{ b.className += "dmg-dead"; b.textContent = formatCompactDmg(loss); }}
              else if (loss * 3 >= s.hp) {{ b.className += "dmg-high"; b.textContent = formatCompactDmg(loss); }}
              else {{ b.className += "dmg-ok"; b.textContent = formatCompactDmg(loss); }}
              div.appendChild(b);

              if (traits.length > 0) {{
                const td = document.createElement("span");
                td.className = "trait-dot";
                td.textContent = traits[0].slice(0, 2);
                div.appendChild(td);
              }}
            }}

            const lossDesc = loss === null ? "未破防（无法击杀）"
              : (loss >= s.hp ? ("战损 " + loss + "（当前血量不足）") : ("当前战损 " + loss));
            let critDesc = "";
            if (loss !== null && loss > 0 && nextLoss !== null && nextLoss < loss) {{
              critDesc = " · +1攻可省 " + (loss - nextLoss) + " 血";
            }} else if (loss === null && nextLoss !== null) {{
              critDesc = " · +1攻即可破防（战损 " + nextLoss + "）";
            }}
            inspectInfo = {{
              title: resolved.name + "  [" + (traits.join(" / ") || "普通怪") + "]",
              body: "HP " + en[0] + " · 攻 " + en[1] + " · 防 " + en[2] + " · 金 " + (en[8] || 0) + " · 经 " + (en[3] || 0) + " ｜ " + lossDesc + critDesc,
              sub: planTxt
            }};
          }} else {{
            inspectInfo = {{
              title: ev.name + " (" + ev.kind + ")",
              body: ev.val_desc || "地图交互事件",
              sub: planTxt
            }};
          }}
        }} else if (shopMap.has(key)) {{
          const sh = shopMap.get(key);
          if (useNativeSprites && sh.sprite && sprites[sh.sprite]) {{
            const fg = document.createElement("div");
            fg.className = "sp-fg";
            fg.style.backgroundImage = 'url("' + sprites[sh.sprite] + '")';
            div.appendChild(fg);
          }} else if (!bgSid) {{
            div.insertAdjacentHTML("beforeend", renderVectorSvg("shop", sh.name));
          }}
          inspectInfo = {{
            title: "商店 · " + sh.name,
            body: sh.options ? ("可购项: " + sh.options) : "属性/钥匙商店",
            sub: "可在右侧关键时刻列表检索全部购买记录"
          }};
        }}

        // Player sprite rendered on top with facing direction
        if (fdata.floor === s.floor && x === s.x && y === s.y) {{
          div.classList.add("cell-player-ring");
          const hDir = s.dir || "down";
          const hSid = useNativeSprites ? (heroSprites[hDir] || heroSprites.down) : null;
          if (hSid && sprites[hSid]) {{
            const hfg = document.createElement("div");
            hfg.className = "sp-fg";
            hfg.style.zIndex = "4";
            hfg.style.backgroundImage = 'url("' + sprites[hSid] + '")';
            div.appendChild(hfg);
          }} else {{
            div.insertAdjacentHTML("beforeend", renderVectorSvg("hero-" + hDir, "勇者"));
          }}
          inspectInfo.sub = "★ 勇者当前所在位置（朝向: " + ({{down:"下",left:"左",right:"右",up:"上"}}[hDir] || "下") + "）";
        }}

        div.title = inspectInfo.title + " — " + inspectInfo.body;
        div.addEventListener("mouseenter", () => updateInspector(inspectInfo));
        frag.appendChild(div);
      }}
    }}
    gridEl.appendChild(frag);

    // Draw step walk trajectory polyline overlay & spatial fly/jump arc
    const hasWalkOverlay = showTrail && fdata.floor === s.floor && walkOnFloor.length >= 2;
    const hasJumpArc = showTrail && fdata.floor === s.floor && Array.isArray(s.jump_arc) && s.jump_arc.length === 4;
    if (hasWalkOverlay || hasJumpArc) {{
      const totalW = fdata.width * cellPx + (fdata.width - 1) * gapPx;
      const totalH = fdata.height * cellPx + (fdata.height - 1) * gapPx;
      trailSvg.setAttribute("viewBox", "0 0 " + totalW + " " + totalH);
      trailSvg.setAttribute("width", String(totalW));
      trailSvg.setAttribute("height", String(totalH));
      let svgParts = "";
      if (hasWalkOverlay) {{
        const pts = [];
        for (const p of walkOnFloor) {{
          const cx = (p[1] - fdata.min_x) * (cellPx + gapPx) + cellPx / 2;
          const cy = (p[2] - fdata.min_y) * (cellPx + gapPx) + cellPx / 2;
          if (pts.length === 0 || pts[pts.length - 1] !== (cx + "," + cy)) {{
            pts.push(cx + "," + cy);
          }}
        }}
        if (pts.length >= 2) {{
          const firstPt = pts[0].split(",");
          svgParts +=
            '<circle cx="' + firstPt[0] + '" cy="' + firstPt[1] + '" r="4" fill="#38bdf8" opacity="0.85"/>' +
            '<polyline points="' + pts.join(" ") + '" fill="none" stroke="#38bdf8" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round" stroke-dasharray="5,3" opacity="0.88"/>';
        }}
      }}
      if (hasJumpArc) {{
        const [ox, oy, ex, ey] = s.jump_arc;
        const x1 = (ox - fdata.min_x) * (cellPx + gapPx) + cellPx / 2;
        const y1 = (oy - fdata.min_y) * (cellPx + gapPx) + cellPx / 2;
        const x2 = (ex - fdata.min_x) * (cellPx + gapPx) + cellPx / 2;
        const y2 = (ey - fdata.min_y) * (cellPx + gapPx) + cellPx / 2;
        const mx = (x1 + x2) / 2;
        const my = Math.min(y1, y2) - Math.max(18, Math.hypot(x2 - x1, y2 - y1) * 0.25);
        svgParts +=
          '<circle cx="' + x1 + '" cy="' + y1 + '" r="4.5" fill="#fbbf24" opacity="0.9"/>' +
          '<path d="M ' + x1 + ' ' + y1 + ' Q ' + mx.toFixed(1) + ' ' + my.toFixed(1) + ' ' + x2 + ' ' + y2 + '" fill="none" stroke="#facc15" stroke-width="3" stroke-linecap="round" stroke-dasharray="6,3" opacity="0.95"/>' +
          '<circle cx="' + x2 + '" cy="' + y2 + '" r="6" fill="none" stroke="#f472b6" stroke-width="2.2" opacity="0.95"/>';
      }}
      trailSvg.innerHTML = svgParts;
    }}
  }}

  function renderNearby(idx) {{
    nearbyBody.innerHTML = "";
    const lo = Math.max(0, idx - 4);
    const hi = Math.min(steps.length - 1, idx + 8);
    for (let i = lo; i <= hi; i++) {{
      const s = steps[i];
      const tr = document.createElement("tr");
      tr.className = "jump-row" + (i === idx ? " active-row" : "");
      const td1 = document.createElement("td"); td1.textContent = "#" + s.step;
      const td2 = document.createElement("td"); td2.textContent = "F" + s.floor;
      const td3 = document.createElement("td"); td3.textContent = s.narration || s.label;
      const td4 = document.createElement("td");
      td4.textContent = s.hp_delta > 0 ? "+" + s.hp_delta : String(s.hp_delta);
      if (s.hp_delta < 0) td4.className = "neg";
      else if (s.hp_delta > 0) td4.className = "good";
      tr.append(td1, td2, td3, td4);
      tr.addEventListener("click", () => setStep(i));
      nearbyBody.appendChild(tr);
    }}
  }}

  document.getElementById("btn-prev").addEventListener("click", () => setStep(cur - 1));
  document.getElementById("btn-next").addEventListener("click", () => setStep(cur + 1));
  slider.addEventListener("input", () => setStep(Number(slider.value)));
  playBtn.addEventListener("click", () => {{
    if (timer) {{
      clearInterval(timer); timer = null; playBtn.textContent = "播放";
    }} else {{
      if (cur >= steps.length - 1) setStep(0);
      playBtn.textContent = "暂停";
      timer = setInterval(() => {{
        if (cur >= steps.length - 1) {{ clearInterval(timer); timer = null; playBtn.textContent = "播放"; return; }}
        setStep(cur + 1);
      }}, 360);
    }}
  }});
  document.addEventListener("keydown", (e) => {{
    if (e.target && e.target.tagName === "INPUT" && e.target.type === "search") return;
    if (e.key === "ArrowLeft") setStep(cur - 1);
    else if (e.key === "ArrowRight") setStep(cur + 1);
  }});
  document.querySelectorAll("tr.jump-row[data-step], .chart-jump[data-step]").forEach((el) => {{
    el.addEventListener("click", () => setStep(Number(el.dataset.step)));
  }});
  const filterEl = document.getElementById("moment-filter");
  filterEl.addEventListener("input", () => {{
    const q = filterEl.value.trim().toLowerCase();
    document.querySelectorAll("#moment-tbody tr").forEach((tr) => {{
      tr.style.display = !q || tr.textContent.toLowerCase().includes(q) ? "" : "none";
    }});
  }});
  setStep(0);
}})();
</script>
</body>
</html>
"""


def _load_replay_json(path):
    raw = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if isinstance(raw, list):
        return raw, None
    if isinstance(raw, dict):
        for key in ("records", "route", "steps", "回放"):
            if isinstance(raw.get(key), list):
                return raw[key], raw.get("title") or raw.get("name") or raw.get("塔")
    raise ValueError(f"Unsupported replay JSON structure in {path}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replay", type=Path, required=True, help="Path to replay JSON file")
    parser.add_argument("--out", type=Path, required=True, help="Output single-file HTML path")
    parser.add_argument("--title", type=str, default=None, help="Optional HTML report title")
    parser.add_argument(
        "--game-dir",
        type=Path,
        default=None,
        help="Optional local unpacked H5mota or RMXP directory for native sprite extraction",
    )
    args = parser.parse_args(argv)

    records, inferred_title = _load_replay_json(args.replay)
    tower = None
    if args.game_dir is not None:
        from .adapters import load_h5mota, load_rmxp_7630

        gdir = Path(args.game_dir)
        try:
            if any((sub / "data.js").is_file() for sub in (gdir, gdir / "project", gdir / "dist" / "project")):
                tower = load_h5mota(gdir)
            elif "data" in _case_map(gdir):
                res = load_rmxp_7630(gdir)
                tower = res[0] if isinstance(res, tuple) else res
        except Exception:
            tower = None

    html_text = render_route_html(
        tower,
        records,
        title=args.title or inferred_title or args.replay.stem,
        asset_dir=args.game_dir,
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(html_text, encoding="utf-8")
    print(f"Wrote route visualizer HTML ({len(records)} steps) -> {args.out}")


if __name__ == "__main__":
    main()

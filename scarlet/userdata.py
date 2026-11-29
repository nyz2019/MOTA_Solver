"""Plaintext Godot ConfigFile & userdata directory reader for Chronicle of Scarlet.

Reads non-encrypted files from the user's Godot userdata folder:
- Config.cfg (chapters unlocked, autopickup, mapvaluedisplay, speed)
- PlayerHandBook.cfg (unlocked Equip / Skill / Item / Tutorial IDs)
- PlayerMerit.cfg (unlocked Merit IDs)
- motaSave*.png inventory (lossless 1004x753 save snapshots, newest-first)

Encrypted `.save` (`GDEC`) files are intentionally skipped without decryption.
"""
import json
from pathlib import Path
import re


def parse_godot_cfg(text: str) -> dict[str, dict]:
    """Parse Godot ConfigFile text (sections + JSON-like dict/scalar values)."""
    sections: dict[str, dict] = {}
    current = None
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        raw = lines[i].strip()
        i += 1
        if not raw or raw.startswith(";") or raw.startswith("#"):
            continue
        if raw.startswith("[") and raw.endswith("]"):
            sec_name = raw[1:-1].strip()
            current = sections.setdefault(sec_name, {})
            continue
        if current is None or "=" not in raw:
            continue
        key, val_str = raw.split("=", 1)
        key = key.strip()
        val_str = val_str.strip()
        if val_str.startswith("{"):
            buf = [val_str]
            depth = val_str.count("{") - val_str.count("}")
            while depth > 0 and i < len(lines):
                nxt = lines[i]
                i += 1
                buf.append(nxt)
                depth += nxt.count("{") - nxt.count("}")
            blob = "\n".join(buf)
            # Clean trailing commas before } for strict JSON parsing
            blob = re.sub(r",\s*}", "}", blob)
            try:
                current[key] = json.loads(blob)
            except json.JSONDecodeError:
                current[key] = blob
        elif val_str in ("true", "false"):
            current[key] = (val_str == "true")
        elif re.fullmatch(r"-?\d+", val_str):
            current[key] = int(val_str)
        elif re.fullmatch(r"-?\d+\.\d+", val_str):
            current[key] = float(val_str)
        elif len(val_str) >= 2 and val_str[0] == '"' and val_str[-1] == '"':
            current[key] = val_str[1:-1]
        else:
            current[key] = val_str
    return sections


def load_scarlet_userdata_summary(userdata_dir) -> dict:
    """Summarize readable plaintext profile data & save PNG index from a Scarlet userdata folder."""
    root = Path(userdata_dir)
    if not root.is_dir():
        raise FileNotFoundError(f"Scarlet userdata directory not found: {userdata_dir}")

    summary = {
        "userdata_dir": str(root),
        "config": {},
        "chapters_unlocked": [],
        "handbook_counts": {},
        "merits_unlocked": 0,
        "merits_total": 0,
        "encrypted_saves": 0,
        "save_pngs": [],
    }

    cfg_path = root / "Config.cfg"
    if cfg_path.is_file():
        cfg = parse_godot_cfg(cfg_path.read_text(encoding="utf-8", errors="replace"))
        summary["config"] = {
            "map_value_display": cfg.get("MapValueDisplay", {}).get("mapvaluedisplay"),
            "auto_pickup": cfg.get("Autopickup", {}).get("autopickup"),
            "player_speed": cfg.get("Playerspeed", {}).get("speed"),
        }
        chapters = cfg.get("Chapter", {})
        summary["chapters_unlocked"] = sorted(k for k, v in chapters.items() if v is True)

    hb_path = root / "PlayerHandBook.cfg"
    if hb_path.is_file():
        hb = parse_godot_cfg(hb_path.read_text(encoding="utf-8", errors="replace"))
        for section, table in hb.items():
            for key, mapping in table.items():
                if isinstance(mapping, dict):
                    unlocked = sum(1 for v in mapping.values() if v is True)
                    summary["handbook_counts"][f"{section}.{key}"] = {
                        "unlocked": unlocked,
                        "total": len(mapping),
                    }

    merit_path = root / "PlayerMerit.cfg"
    if merit_path.is_file():
        merit_cfg = parse_godot_cfg(merit_path.read_text(encoding="utf-8", errors="replace"))
        merits = merit_cfg.get("Merit", {}).get("Merits", {})
        if isinstance(merits, dict):
            summary["merits_unlocked"] = sum(1 for v in merits.values() if v is True)
            summary["merits_total"] = len(merits)

    saves = list(root.glob("*.save"))
    summary["encrypted_saves"] = len(saves)

    pngs = sorted(root.glob("motaSave*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
    summary["save_pngs"] = [p.name for p in pngs[:20]]
    return summary

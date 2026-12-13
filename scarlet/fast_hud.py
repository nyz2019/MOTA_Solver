"""Fast zero-OCR deterministic pixel-template HUD decoder & Grid Tile Scanner.

Replaces slow disk-based screenshots + general OCR / multimodal calls with:
1. `FastHudDecoder`: learns normalized 12x16 glyph templates (`0-9`, `/`) from a
   small set of labeled 4:3 frames and decodes exploration HUD numbers in ~5-15ms
   per frame with zero external OCR/ML dependencies.
2. `GridTileScanner`: slices the map viewport into a `cols x rows` grid, computes
   deterministic perceptual tile hashes, clusters identical tiles (walls, floors,
   doors, potions, gems, repeated monsters), and maintains an O(1) reusable
   `tile_registry` across floors and Challenge Mode stages.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import time
from typing import Any, Optional, Union

from .vision import CANONICAL_SIZE, classify_hud_surface

# Pixel ROIs in canonical 1004x753 exploration HUD coordinates
EXPLORATION_DIGIT_ROIS: dict[str, tuple[int, int, int, int]] = {
    "hp": (255, 23, 445, 43),
    "mp": (255, 48, 425, 68),
    "atk": (115, 226, 215, 260),
    "def": (115, 290, 215, 326),
    "shd": (115, 354, 215, 390),
    "spd": (115, 418, 215, 454),
    "key_a": (175, 495, 235, 535),
    "key_b": (175, 560, 235, 600),
    "key_c": (175, 625, 235, 665),
    "flower": (175, 690, 235, 730),
}

# Default playable map viewport in canonical 1004x753 coordinates
DEFAULT_MAP_VIEWPORT: tuple[int, int, int, int] = (240, 20, 990, 735)


def _to_canonical_rgb(image_or_path: Union[str, Path, Any]):
    from PIL import Image

    if isinstance(image_or_path, (str, Path)):
        im = Image.open(image_or_path)
    else:
        im = image_or_path
    if im.size != CANONICAL_SIZE or im.mode != "RGB":
        return im.convert("RGB").resize(CANONICAL_SIZE)
    return im


def _iter_pixels(gray_crop) -> list[int]:
    if hasattr(gray_crop, "get_flattened_data"):
        return list(gray_crop.get_flattened_data())
    return list(gray_crop.getdata())


def extract_glyph_bitmaps(
    im,
    box: tuple[int, int, int, int],
    *,
    thresh: int = 190,
    norm_size: tuple[int, int] = (12, 16),
    max_width: int = 16,
    min_height: int = 8,
    filter_bar_bg: Optional[str] = None,
) -> list[tuple[int, ...]]:
    """Segment bright white HUD glyphs in `box` into normalized binary bitmaps."""
    from PIL import Image

    x0, y0, x1, y1 = box
    px = im.load()

    def _is_valid_col(x: int) -> bool:
        if filter_bar_bg == "red":
            # Ensure column sits inside the crimson HP bar rather than snow/white map background
            top_r, top_g, top_b = px[x, max(0, y0 - 2)]
            bot_r, bot_g, bot_b = px[x, min(im.height - 1, y1 + 1)]
            if not ((top_r > top_b + 25) or (bot_r > bot_b + 25) or (top_r < 90 and top_g < 90 and top_b < 90)):
                return False
        elif filter_bar_bg == "blue":
            top_r, top_g, top_b = px[x, max(0, y0 - 2)]
            bot_r, bot_g, bot_b = px[x, min(im.height - 1, y1 + 1)]
            if not ((top_b > top_r + 15) or (bot_b > bot_r + 15) or (top_r < 90 and top_g < 90 and top_b < 90)):
                return False
        return any(
            px[x, y][0] >= thresh and px[x, y][1] >= thresh and px[x, y][2] >= thresh
            for y in range(y0, y1)
        )

    cols = [_is_valid_col(x) for x in range(x0, x1)]
    spans: list[tuple[int, int]] = []
    in_seg = False
    start = 0
    for i, fg in enumerate(cols):
        if fg and not in_seg:
            start = i
            in_seg = True
        elif not fg and in_seg:
            w = i - start
            if 2 <= w <= max_width:
                spans.append((x0 + start, x0 + i))
            in_seg = False
    if in_seg:
        w = len(cols) - start
        if 2 <= w <= max_width:
            spans.append((x0 + start, x0 + len(cols)))

    bitmaps: list[tuple[int, ...]] = []
    for sx0, sx1 in spans:
        ys = [
            y
            for y in range(y0, y1)
            if any(px[x, y][0] >= thresh and px[x, y][1] >= thresh and px[x, y][2] >= thresh for x in range(sx0, sx1))
        ]
        if not ys or (max(ys) - min(ys) + 1) < min_height:
            continue
        sy0, sy1 = min(ys), max(ys) + 1
        crop = im.crop((sx0, sy0, sx1, sy1)).convert("L").resize(norm_size, Image.Resampling.BILINEAR)
        vals = _iter_pixels(crop)
        bitmaps.append(tuple(1 if v >= (thresh - 25) else 0 for v in vals))
    return bitmaps


class FastHudDecoder:
    """Zero-OCR pixel-template decoder for Chronicle of Scarlet exploration HUDs."""

    def __init__(self, templates: Optional[dict[str, tuple[float, ...]]] = None, norm_size: tuple[int, int] = (12, 16)):
        self.templates: dict[str, tuple[float, ...]] = dict(templates or {})
        self.norm_size = norm_size

    def fit_from_samples(self, samples: list[tuple[Union[str, Path, Any], dict[str, str]]]) -> dict[str, int]:
        """Learn per-character averaged bitmaps from `(image, {field: expected_str})` pairs."""
        buckets: dict[str, list[tuple[int, ...]]] = {}
        for image_or_path, targets in samples:
            im = _to_canonical_rgb(image_or_path)
            for field, expected in targets.items():
                if not expected or field not in EXPLORATION_DIGIT_ROIS:
                    continue
                bms = self._extract_field_bitmaps(im, field)
                if len(bms) == len(expected):
                    for ch, bm in zip(expected, bms):
                        buckets.setdefault(ch, []).append(bm)
        self.templates = {}
        counts: dict[str, int] = {}
        for ch, bms in buckets.items():
            n = len(bms)
            dim = len(bms[0])
            self.templates[ch] = tuple(sum(bm[i] for bm in bms) / n for i in range(dim))
            counts[ch] = n
        return counts

    def _extract_field_bitmaps(self, im, field: str) -> list[tuple[int, ...]]:
        if field == "hp":
            return extract_glyph_bitmaps(im, EXPLORATION_DIGIT_ROIS[field], thresh=195, norm_size=self.norm_size, filter_bar_bg="red")
        if field == "mp":
            return extract_glyph_bitmaps(im, EXPLORATION_DIGIT_ROIS[field], thresh=195, norm_size=self.norm_size, filter_bar_bg="blue")
        return extract_glyph_bitmaps(im, EXPLORATION_DIGIT_ROIS[field], thresh=190, norm_size=self.norm_size)

    def _match_bitmap(self, bm: tuple[int, ...]) -> tuple[str, float]:
        best_ch = "?"
        best_dist = float("inf")
        for ch, tmpl in self.templates.items():
            dist = sum((bm[i] - tmpl[i]) ** 2 for i in range(len(bm)))
            if dist < best_dist:
                best_dist = dist
                best_ch = ch
        return best_ch, best_dist / max(1, len(bm))

    def decode_field_raw(self, im, field: str) -> tuple[str, float]:
        if not self.templates:
            raise RuntimeError("FastHudDecoder has no templates loaded; call fit_from_samples or load_templates first.")
        bms = self._extract_field_bitmaps(im, field)
        if not bms:
            return "", 1.0
        chars: list[str] = []
        dists: list[float] = []
        for bm in bms:
            ch, dist = self._match_bitmap(bm)
            chars.append(ch)
            dists.append(dist)
        return "".join(chars), round(sum(dists) / len(dists), 4)

    def decode_frame(self, image_or_path: Union[str, Path, Any]) -> dict[str, Any]:
        """Decode all exploration HUD fields from an image in milliseconds."""
        t0 = time.perf_counter()
        im = _to_canonical_rgb(image_or_path)
        surface = classify_hud_surface(im)
        if surface["hud_visual_variant"] != "exploration_hud":
            return {
                "hud_visual_variant": surface["hud_visual_variant"],
                "decoded": {},
                "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
            }

        raw: dict[str, str] = {}
        errors: dict[str, float] = {}
        for field in EXPLORATION_DIGIT_ROIS:
            text, err = self.decode_field_raw(im, field)
            raw[field] = text
            errors[field] = err

        def _parse_int(val: str) -> Optional[int]:
            return int(val) if val.isdigit() else None

        def _parse_pair(val: str) -> tuple[Optional[int], Optional[int]]:
            if "/" not in val:
                return None, None
            left, right = val.split("/", 1)
            return _parse_int(left), _parse_int(right)

        hp_cur, hp_max = _parse_pair(raw["hp"])
        mp_cur, mp_max = _parse_pair(raw["mp"])
        decoded = {
            "hp_current": hp_cur,
            "hp_max": hp_max,
            "mp_current": mp_cur,
            "mp_max": mp_max,
            "attack": _parse_int(raw["atk"]),
            "defense": _parse_int(raw["def"]),
            "shield": _parse_int(raw["shd"]),
            "speed": _parse_int(raw["spd"]),
            "key_a": _parse_int(raw["key_a"]),
            "key_b": _parse_int(raw["key_b"]),
            "key_c": _parse_int(raw["key_c"]),
            "flower_icon": _parse_int(raw["flower"]),
        }
        return {
            "hud_visual_variant": "exploration_hud",
            "raw": raw,
            "decoded": decoded,
            "mean_mse": errors,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
        }

    def save_templates(self, path: str | Path) -> None:
        payload = {
            "norm_size": list(self.norm_size),
            "templates": {ch: list(vec) for ch, vec in sorted(self.templates.items())},
        }
        Path(path).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    @classmethod
    def load_templates(cls, path: str | Path) -> FastHudDecoder:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        tmpls = {ch: tuple(float(v) for v in vec) for ch, vec in payload["templates"].items()}
        return cls(templates=tmpls, norm_size=tuple(payload.get("norm_size", (12, 16))))


class GridTileScanner:
    """Fast perceptual tile-hash scanner for automatic Magic Tower room grid extraction."""

    def __init__(
        self,
        tile_registry: Optional[dict[str, dict[str, Any]]] = None,
        *,
        viewport: tuple[int, int, int, int] = DEFAULT_MAP_VIEWPORT,
    ):
        self.tile_registry: dict[str, dict[str, Any]] = dict(tile_registry or {})
        self.viewport = viewport

    @staticmethod
    def hash_tile(tile_im, *, hash_size: int = 8) -> str:
        """Compute a fast deterministic perceptual hash for a single grid tile."""
        from PIL import Image

        small = tile_im.convert("RGB").resize((hash_size, hash_size), Image.Resampling.BILINEAR)
        # Quantize RGB to 4-bit per channel (16 levels) to absorb tiny scaling jitter
        quantized = bytes((c >> 4) for px in _iter_pixels(small) for c in px)
        return hashlib.sha1(quantized).hexdigest()[:12]

    def register_tile(self, tile_hash: str, label: str, kind: str = "unknown", meta: Optional[dict[str, Any]] = None) -> None:
        self.tile_registry[tile_hash] = {"label": label, "kind": kind, "meta": dict(meta or {})}

    def scan_room(
        self,
        image_or_path: Union[str, Path, Any],
        *,
        cols: int,
        rows: int,
        viewport: Optional[tuple[int, int, int, int]] = None,
    ) -> dict[str, Any]:
        """Slice a room viewport into `cols x rows`, cluster identical tiles, and resolve known labels."""
        t0 = time.perf_counter()
        im = _to_canonical_rgb(image_or_path)
        vx0, vy0, vx1, vy1 = viewport or self.viewport
        cell_w = (vx1 - vx0) / cols
        cell_h = (vy1 - vy0) / rows

        grid_hashes: list[list[str]] = []
        clusters: dict[str, list[tuple[int, int]]] = {}
        unknown_hashes: set[str] = set()
        resolved_entities: list[dict[str, Any]] = []

        for r in range(rows):
            row_hashes: list[str] = []
            for c in range(cols):
                # Crop inner 80% of cell to avoid grid-border bleeding
                px0 = int(vx0 + (c + 0.1) * cell_w)
                py0 = int(vy0 + (r + 0.1) * cell_h)
                px1 = max(px0 + 2, int(vx0 + (c + 0.9) * cell_w))
                py1 = max(py0 + 2, int(vy0 + (r + 0.9) * cell_h))
                h = self.hash_tile(im.crop((px0, py0, px1, py1)))
                row_hashes.append(h)
                clusters.setdefault(h, []).append((c, r))
                if h in self.tile_registry:
                    entry = self.tile_registry[h]
                    resolved_entities.append({
                        "pos": [c, r],
                        "tile_hash": h,
                        "label": entry["label"],
                        "kind": entry["kind"],
                        "meta": entry.get("meta", {}),
                    })
                else:
                    unknown_hashes.add(h)
            grid_hashes.append(row_hashes)

        return {
            "cols": cols,
            "rows": rows,
            "unique_tile_clusters": len(clusters),
            "known_entities": resolved_entities,
            "unknown_tile_hashes": sorted(unknown_hashes),
            "clusters": {h: [list(p) for p in pts] for h, pts in sorted(clusters.items(), key=lambda kv: -len(kv[1]))},
            "grid_hashes": grid_hashes,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
        }


class RoomGraphBuilder:
    """Automatic 2D grid -> compressed macro-graph & directional key-sequence builder.

    Eliminates manual coordinate transcription and step-by-step F12 screenshot waits:
    - Converts a `cols x rows` walkable/entity grid into a compact vertex/edge graph
      keeping only hero start, goal/portals, events, and corridor junctions.
    - Precomputes exact directional keystroke macros (`Up`/`Down`/`Left`/`Right`)
      between every pair of connected macro-vertices so the local Windows runner can
      execute entire corridors in one burst and capture frames only at key checkpoints.
    """

    _DIRS: tuple[tuple[int, int, str], ...] = (
        (0, -1, "Up"),
        (0, 1, "Down"),
        (-1, 0, "Left"),
        (1, 0, "Right"),
    )

    @classmethod
    def build_compressed_room(
        cls,
        *,
        region_id: str,
        cols: int,
        rows: int,
        walkable: set[tuple[int, int]],
        poi_positions: set[tuple[int, int]],
        prefix: str = "v",
    ) -> dict[str, Any]:
        """Compress a 2D walkable grid into POI/junction vertices, edges, and keystroke macros."""
        from collections import deque

        def _neighbors(pos: tuple[int, int]) -> list[tuple[tuple[int, int], str]]:
            x, y = pos
            out = []
            for dx, dy, kname in cls._DIRS:
                nx, ny = x + dx, y + dy
                if 0 <= nx < cols and 0 <= ny < rows and (nx, ny) in walkable:
                    out.append(((nx, ny), kname))
            return out

        # Keep every POI plus any corridor junction (degree >= 3) as macro-vertices
        keep: set[tuple[int, int]] = set(poi_positions & walkable)
        for pos in walkable:
            if len(_neighbors(pos)) >= 3:
                keep.add(pos)

        def _vid(pos: tuple[int, int]) -> str:
            return f"{prefix}_{pos[0]}_{pos[1]}"

        vertices = [{"id": _vid(pos), "region_id": region_id, "x": pos[0], "y": pos[1]} for pos in sorted(keep)]
        edges: list[dict[str, Any]] = []
        macro_keys: dict[str, list[str]] = {}

        # BFS from each kept vertex without crossing other kept vertices
        for src in sorted(keep):
            q: deque[tuple[tuple[int, int], list[str]]] = deque([(src, [])])
            seen: set[tuple[int, int]] = {src}
            while q:
                cur, keys = q.popleft()
                for nxt, kname in _neighbors(cur):
                    if nxt in seen:
                        continue
                    seen.add(nxt)
                    nxt_keys = keys + [kname]
                    if nxt in keep:
                        u, v = _vid(src), _vid(nxt)
                        edge_key = f"{u}->{v}"
                        if edge_key not in macro_keys or len(nxt_keys) < len(macro_keys[edge_key]):
                            macro_keys[edge_key] = nxt_keys
                            edges.append({"from": u, "to": v, "grid_steps": len(nxt_keys)})
                    else:
                        q.append((nxt, nxt_keys))

        # Deduplicate edges keeping shortest macro per (from, to)
        dedup_edges: dict[tuple[str, str], dict[str, Any]] = {}
        for e in edges:
            pair = (e["from"], e["to"])
            if pair not in dedup_edges or e["grid_steps"] < dedup_edges[pair]["grid_steps"]:
                dedup_edges[pair] = e

        return {
            "region_id": region_id,
            "original_walkable_cells": len(walkable),
            "compressed_vertices": len(vertices),
            "vertices": vertices,
            "edges": sorted(dedup_edges.values(), key=lambda e: (e["from"], e["to"])),
            "macro_keys": macro_keys,
        }


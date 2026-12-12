"""Zero-dependency offline interactive HTML route visualizer for Magic Tower replays."""
import argparse
from collections import Counter
import html
import json
from pathlib import Path

from .ir import StaticTowerIR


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


def build_route_payload(tower, records, *, title=None):
    """Build structured JSON-serializable visualization payload from IR + replay records."""
    rec_list = list(records or ())
    tower_name = title or (tower.name if tower is not None else "魔塔路线复盘")
    key_names = list(tower.key_names) if tower is not None else ["黄", "蓝", "红", "绿"]

    # Map event position -> cleared step (1-indexed)
    cleared_step_by_pos = {}
    for step_idx, rec in enumerate(rec_list, 1):
        if rec.get("类别") != "shop" and "事件位置" in rec:
            pos = _pos3(rec["事件位置"])
            if pos not in cleared_step_by_pos:
                cleared_step_by_pos[pos] = step_idx

    # Determine initial state (step 0)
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
            "kind": "start",
            "label": "起点",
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
            "keys": [int(k) for k in init.keys],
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
            "kind": "start",
            "label": "起点",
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
            "keys": [int(k) for k in first.get("钥匙", (0, 0, 0, 0))],
            "walk": [[start_pos[0], start_pos[1], start_pos[2]]],
        }
    else:
        init_step = {
            "step": 0,
            "floor": 0,
            "x": 0,
            "y": 0,
            "ev_floor": 0,
            "ev_x": 0,
            "ev_y": 0,
            "kind": "start",
            "label": "起点",
            "option": "",
            "cost": 0,
            "currency": "",
            "hp_delta": 0,
            "hp": 0,
            "atk": 0,
            "def": 0,
            "ward": 0,
            "gold": 0,
            "xp": 0,
            "keys": [0, 0, 0, 0],
            "walk": [],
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

        walk = []
        for mv in rec.get("步行") or ():
            t_pos = _pos3(mv.get("踏入"))
            a_pos = _pos3(mv.get("抵达"), t_pos)
            walk.append([t_pos[0], t_pos[1], t_pos[2]])
            inferred_cells.add(t_pos)
            inferred_cells.add(a_pos)
        inferred_cells.add(origin_pos)
        inferred_cells.add(end_pos)
        if kind != "shop":
            inferred_events.setdefault(ev_pos, (kind, label, idx))

        step_obj = {
            "step": idx,
            "floor": end_pos[0],
            "x": end_pos[1],
            "y": end_pos[2],
            "ev_floor": ev_pos[0],
            "ev_x": ev_pos[1],
            "ev_y": ev_pos[2],
            "kind": kind,
            "label": label,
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
            "keys": keys,
            "walk": walk,
        }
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
            if cost:
                shop_spent[currency or "gold"] += cost
            key_moments.append({
                "step": idx,
                "floor": ev_pos[0],
                "kind": "shop",
                "desc": f"{label}: {option or '购买'} (-{cost} {currency or 'gold'})",
                "hp": hp,
            })
        elif kind in ("equip", "goal", "toll"):
            key_moments.append({
                "step": idx,
                "floor": ev_pos[0],
                "kind": kind,
                "desc": f"{label} ({ev_pos[1]},{ev_pos[2]})",
                "hp": hp,
            })

    top_losses.sort(key=lambda r: (-r["loss"], r["step"]))
    top_losses = top_losses[:15]

    # Build floor maps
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

        events_by_floor = {}
        for ev in tower.events:
            f, x, y = _pos3(ev.at)
            events_by_floor.setdefault(f, []).append({
                "x": x,
                "y": y,
                "kind": ev.kind,
                "name": ev.display_name or ev.name,
                "cleared_step": cleared_step_by_pos.get((f, x, y)),
            })
        shops_by_floor = {}
        for sh in tower.shops:
            if not sh.remote:
                f, x, y = _pos3(sh.at)
                shops_by_floor.setdefault(f, []).append({"x": x, "y": y, "name": sh.name})
        portals_by_floor = {}
        for src, dst in tower.portals.items():
            sf, sx, sy = _pos3(src)
            df, dx, dy = _pos3(dst)
            portals_by_floor.setdefault(sf, []).append([sx, sy, df, dx, dy])

        for f in sorted(all_coords_by_floor):
            coords = all_coords_by_floor[f]
            xs = [c[0] for c in coords]
            ys = [c[1] for c in coords]
            min_x, max_x = min(xs), max(xs)
            min_y, max_y = min(ys), max(ys)
            walkable = sorted(
                [int(x), int(y)] for cf, x, y in tower.cells if int(cf) == f
            )
            floors[str(f)] = {
                "floor": f,
                "min_x": min_x,
                "min_y": min_y,
                "width": max_x - min_x + 1,
                "height": max_y - min_y + 1,
                "cells": walkable,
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
                {"x": x, "y": y, "kind": k, "name": nm, "cleared_step": st}
                for (ef, x, y), (k, nm, st) in inferred_events.items()
                if ef == f
            ]
            floors[str(f)] = {
                "floor": f,
                "min_x": min_x,
                "min_y": min_y,
                "width": max_x - min_x + 1,
                "height": max_y - min_y + 1,
                "cells": sorted([x, y] for x, y in coords),
                "events": evs,
                "shops": [],
                "portals": [],
            }

    last = steps[-1]
    shop_summary = [
        {"option": opt, "count": cnt}
        for opt, cnt in shop_counter.most_common()
    ]
    summary = {
        "title": tower_name,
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
    }

    return {
        "summary": summary,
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

    # Chart 1: HP curve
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
                f'<circle cx="{sx:.1f}" cy="{sy:.1f}" r="3.5" fill="#fb7185" stroke="#0f172a" stroke-width="1">'
                f"<title>第 {idx} 步: {html.escape(steps[idx]['label'])} (HP变化 {steps[idx]['hp_delta']})</title></circle>"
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
        + f'<circle cx="{low_x:.1f}" cy="{low_y:.1f}" r="5" fill="#f59e0b" stroke="#0f172a" stroke-width="1.5">'
        f"<title>最低血线: 第 {summary['lowest_step']} 步 HP={summary['lowest_hp']}</title></circle>"
        + f'<text x="{min(w - 110, max(pl + 6, low_x + 8)):.1f}" y="{max(pt + 12, low_y - 6):.1f}" '
        f'fill="#fbbf24" font-size="11" font-weight="600">最低 {summary["lowest_hp"]} (步#{summary["lowest_step"]})</text>'
        + f'<text x="{w - pr}" y="{h - 6}" text-anchor="end" fill="#64748b" font-size="11">总步数 {summary["total_steps"]}</text>'
        + "</svg>"
    )

    # Chart 2: ATK / DEF / Gold normalized curves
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


def render_route_html(tower, records, *, title=None):
    """Render a self-contained single-file offline interactive HTML route visualizer."""
    payload = build_route_payload(tower, records, title=title)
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
    for m in payload["key_moments"][:80]:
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
}}
* {{ box-sizing: border-box; }}
body {{
  margin: 0;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft YaHei", sans-serif;
  background: var(--bg);
  color: var(--text);
  line-height: 1.5;
}}
.wrap {{ max-width: 1280px; margin: 0 auto; padding: 20px; }}
header {{
  display: flex; flex-wrap: wrap; justify-content: space-between; align-items: baseline;
  border-bottom: 1px solid var(--border); padding-bottom: 12px; margin-bottom: 18px;
}}
h1 {{ margin: 0; font-size: 1.45rem; }}
.subtitle {{ color: var(--muted); font-size: 0.9rem; }}
.kpi-grid {{
  display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
  gap: 12px; margin-bottom: 18px;
}}
.kpi {{
  background: var(--panel); border: 1px solid var(--border);
  border-radius: 10px; padding: 12px 14px;
}}
.kpi .label {{ color: var(--muted); font-size: 0.8rem; }}
.kpi .val {{ font-size: 1.35rem; font-weight: 700; margin-top: 2px; }}
.kpi .sub {{ color: var(--muted); font-size: 0.78rem; margin-top: 2px; }}
.good {{ color: var(--good); }}
.warn {{ color: var(--warn); }}
.neg {{ color: var(--bad); font-weight: 600; }}
.muted {{ color: var(--muted); }}
.charts-grid {{
  display: grid; grid-template-columns: repeat(auto-fit, minmax(360px, 1fr));
  gap: 14px; margin-bottom: 18px;
}}
.card {{
  background: var(--panel); border: 1px solid var(--border);
  border-radius: 10px; padding: 14px;
}}
.card h2 {{ margin: 0 0 10px; font-size: 1.02rem; color: #f8fafc; }}
.chart-svg {{ width: 100%; height: auto; display: block; }}
.replay-layout {{
  display: grid; grid-template-columns: minmax(320px, 1.15fr) minmax(300px, 0.85fr);
  gap: 14px; margin-bottom: 18px;
}}
@media (max-width: 900px) {{ .replay-layout {{ grid-template-columns: 1fr; }} }}
.controls {{
  display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-bottom: 10px;
}}
button, input[type="search"] {{
  background: #1e293b; color: var(--text); border: 1px solid #334155;
  border-radius: 6px; padding: 5px 10px; font-size: 0.85rem; cursor: pointer;
}}
button:hover {{ border-color: var(--accent); }}
input[type="range"] {{ flex: 1; min-width: 160px; accent-color: var(--accent); }}
.step-banner {{
  background: #0f172a; border: 1px solid var(--border); border-radius: 8px;
  padding: 10px 12px; margin-bottom: 10px; font-size: 0.88rem;
}}
.grid-wrap {{
  overflow: auto; background: #020617; border: 1px solid var(--border);
  border-radius: 8px; padding: 10px; display: flex; justify-content: center;
}}
.floor-grid {{
  display: grid; gap: 2px; background: #0f172a; padding: 4px; border-radius: 6px;
}}
.cell {{
  width: 28px; height: 28px; border-radius: 4px; font-size: 11px;
  display: flex; align-items: center; justify-content: center;
  position: relative; user-select: none; color: #cbd5e1;
}}
.cell-wall {{ background: #1e293b; color: #475569; }}
.cell-floor {{ background: #0f172a; }}
.cell-trail {{ background: rgba(56, 189, 248, 0.22); }}
.cell-monster {{ background: #7f1d1d; color: #fecaca; font-weight: 700; }}
.cell-door {{ background: #78350f; color: #fde68a; font-weight: 700; }}
.cell-item {{ background: #064e3b; color: #a7f3d0; }}
.cell-shop {{ background: #312e81; color: #c7d2fe; font-weight: 700; }}
.cell-portal {{ background: #1e3a8a; color: #bfdbfe; }}
.cell-goal {{ background: #701a75; color: #f5d0fe; font-weight: 700; }}
.cell-player {{
  outline: 2px solid #38bdf8; box-shadow: 0 0 8px rgba(56, 189, 248, 0.85);
  background: #0284c7 !important; color: #fff !important; font-weight: 700;
}}
.legend {{
  display: flex; flex-wrap: wrap; gap: 10px; font-size: 0.78rem;
  color: var(--muted); margin-top: 8px;
}}
.tables-grid {{
  display: grid; grid-template-columns: repeat(auto-fit, minmax(380px, 1fr));
  gap: 14px;
}}
.table-scroll {{ max-height: 320px; overflow: auto; }}
table {{ width: 100%; border-collapse: collapse; font-size: 0.84rem; }}
th, td {{ padding: 6px 8px; border-bottom: 1px solid var(--border); text-align: left; }}
th {{ position: sticky; top: 0; background: #0f172a; color: var(--muted); }}
tr.jump-row {{ cursor: pointer; }}
tr.jump-row:hover {{ background: rgba(56, 189, 248, 0.12); }}
tr.active-row {{ background: rgba(56, 189, 248, 0.22); }}
.tag {{
  display: inline-block; padding: 1px 6px; border-radius: 4px; font-size: 0.75rem;
  background: #1e293b; color: #e2e8f0;
}}
.tag-shop {{ background: #312e81; color: #c7d2fe; }}
.tag-door {{ background: #78350f; color: #fde68a; }}
.tag-goal {{ background: #701a75; color: #f5d0fe; }}
.tag-equip {{ background: #065f46; color: #a7f3d0; }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>{esc_title}</h1>
    <div class="subtitle">离线单文件交互式路线复盘 · 支持 ← / → 键步进与表格点击跳转</div>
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
      <div class="sub">EXP {summary["final_xp"]}</div>
    </div>
    <div class="kpi">
      <div class="label">商店购买摘要（共 {summary["shop_buys"]} 次）</div>
      <div class="val" style="font-size:1.0rem">{shop_text}</div>
      <div class="sub">终局钥匙 {" / ".join(f"{html.escape(k)}:{v}" for k, v in zip(summary["key_names"], summary["final_keys"]))}</div>
    </div>
  </section>

  <section class="charts-grid">
    <div class="card">
      <h2>HP 演化曲线（标出最低血线与高战损尖峰）</h2>
      {hp_svg}
    </div>
    <div class="card">
      <h2>攻防与金币演化曲线</h2>
      {stat_svg}
    </div>
  </section>

  <section class="replay-layout">
    <div class="card">
      <h2>交互式楼层网格与步进回放</h2>
      <div class="controls">
        <button id="btn-prev" type="button">← 上一步</button>
        <button id="btn-play" type="button">播放</button>
        <button id="btn-next" type="button">下一步 →</button>
        <input id="step-slider" type="range" min="0" max="{summary["total_steps"]}" value="0">
        <span id="step-counter" class="muted">0 / {summary["total_steps"]}</span>
      </div>
      <div id="step-banner" class="step-banner">加载中...</div>
      <div class="grid-wrap"><div id="floor-grid" class="floor-grid"></div></div>
      <div class="legend">
        <span>🟦 玩家</span><span>🟥 怪物</span><span>🟨 门</span>
        <span>🟩 道具/血瓶/宝石</span><span>🟪 商店/终点</span><span>🔷 传送/楼梯</span>
      </div>
    </div>

    <div class="card">
      <h2>当前步状态与近期动作</h2>
      <div id="state-detail" class="step-banner"></div>
      <div class="table-scroll" style="max-height:280px">
        <table>
          <thead><tr><th>步</th><th>楼层</th><th>类别</th><th>事件</th><th>HP变化</th></tr></thead>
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
  const keyNames = DATA.summary.key_names || ["黄", "蓝", "红", "绿"];
  let cur = 0;
  let timer = null;

  const slider = document.getElementById("step-slider");
  const counter = document.getElementById("step-counter");
  const banner = document.getElementById("step-banner");
  const gridEl = document.getElementById("floor-grid");
  const detailEl = document.getElementById("state-detail");
  const nearbyBody = document.getElementById("nearby-tbody");
  const playBtn = document.getElementById("btn-play");

  function setStep(idx) {{
    cur = Math.max(0, Math.min(steps.length - 1, idx));
    slider.value = String(cur);
    counter.textContent = cur + " / " + (steps.length - 1);
    render();
  }}

  function render() {{
    const s = steps[cur];
    const deltaStr = s.hp_delta > 0 ? "+" + s.hp_delta : String(s.hp_delta);
    const optStr = s.option ? " [" + s.option + "]" : "";
    banner.textContent = "第 #" + s.step + " 步 · F" + s.floor + " (" + s.x + "," + s.y + ") · "
      + s.kind + " · " + s.label + optStr + " · HP变化 " + deltaStr;

    const kStr = (s.keys || []).map((v, i) => (keyNames[i] || ("K" + i)) + ":" + v).join("  ");
    detailEl.textContent = "HP " + s.hp + " | 攻 " + s.atk + " | 防 " + s.def
      + " | 魔防 " + s.ward + " | 金币 " + s.gold + " | EXP " + s.xp + " | 钥匙 " + kStr;

    renderGrid(s);
    renderNearby(cur);
  }}

  function renderGrid(s) {{
    const fdata = floors[String(s.floor)];
    gridEl.innerHTML = "";
    if (!fdata) {{
      gridEl.textContent = "无楼层网格数据";
      return;
    }}
    gridEl.style.gridTemplateColumns = "repeat(" + fdata.width + ", 28px)";
    const cellSet = new Set(fdata.cells.map(c => c[0] + "," + c[1]));
    const trailSet = new Set((s.walk || []).filter(p => p[0] === s.floor).map(p => p[1] + "," + p[2]));
    const evMap = new Map();
    for (const ev of fdata.events || []) {{
      if (ev.cleared_step === null || ev.cleared_step > cur) {{
        evMap.set(ev.x + "," + ev.y, ev);
      }}
    }}
    const shopMap = new Map((fdata.shops || []).map(sh => [sh.x + "," + sh.y, sh]));
    const portalMap = new Map((fdata.portals || []).map(p => [p[0] + "," + p[1], p]));

    const frag = document.createDocumentFragment();
    for (let dy = 0; dy < fdata.height; dy++) {{
      const y = fdata.min_y + dy;
      for (let dx = 0; dx < fdata.width; dx++) {{
        const x = fdata.min_x + dx;
        const key = x + "," + y;
        const div = document.createElement("div");
        div.className = "cell";
        let txt = "";
        let tip = "F" + s.floor + " (" + x + "," + y + ")";
        if (x === s.x && y === s.y) {{
          div.classList.add("cell-player");
          txt = "勇";
          tip += " 玩家当前位置";
        }} else if (evMap.has(key)) {{
          const ev = evMap.get(key);
          tip += " " + ev.kind + ": " + ev.name;
          if (ev.kind === "monster") {{ div.classList.add("cell-monster"); txt = "怪"; }}
          else if (ev.kind === "door") {{ div.classList.add("cell-door"); txt = "门"; }}
          else if (ev.kind === "goal") {{ div.classList.add("cell-goal"); txt = "终"; }}
          else {{ div.classList.add("cell-item"); txt = "物"; }}
        }} else if (shopMap.has(key)) {{
          div.classList.add("cell-shop");
          txt = "店";
          tip += " 商店: " + shopMap.get(key).name;
        }} else if (portalMap.has(key)) {{
          div.classList.add("cell-portal");
          txt = "梯";
          const p = portalMap.get(key);
          tip += " 传送至 F" + p[2] + " (" + p[3] + "," + p[4] + ")";
        }} else if (cellSet.has(key)) {{
          div.classList.add(trailSet.has(key) ? "cell-trail" : "cell-floor");
        }} else {{
          div.classList.add("cell-wall");
        }}
        div.textContent = txt;
        div.title = tip;
        frag.appendChild(div);
      }}
    }}
    gridEl.appendChild(frag);
  }}

  function renderNearby(idx) {{
    nearbyBody.innerHTML = "";
    const lo = Math.max(0, idx - 4);
    const hi = Math.min(steps.length - 1, idx + 8);
    for (let i = lo; i <= hi; i++) {{
      const s = steps[i];
      const tr = document.createElement("tr");
      tr.className = "jump-row" + (i === idx ? " active-row" : "");
      tr.dataset.step = String(i);
      const td1 = document.createElement("td"); td1.textContent = "#" + s.step;
      const td2 = document.createElement("td"); td2.textContent = "F" + s.floor;
      const td3 = document.createElement("td"); td3.textContent = s.kind;
      const td4 = document.createElement("td"); td4.textContent = s.label + (s.option ? " (" + s.option + ")" : "");
      const td5 = document.createElement("td");
      td5.textContent = s.hp_delta > 0 ? "+" + s.hp_delta : String(s.hp_delta);
      if (s.hp_delta < 0) td5.className = "neg";
      tr.append(td1, td2, td3, td4, td5);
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
      playBtn.textContent = "暂停";
      timer = setInterval(() => {{
        if (cur >= steps.length - 1) {{ clearInterval(timer); timer = null; playBtn.textContent = "播放"; return; }}
        setStep(cur + 1);
      }}, 350);
    }}
  }});
  document.addEventListener("keydown", (e) => {{
    if (e.target && e.target.tagName === "INPUT" && e.target.type === "search") return;
    if (e.key === "ArrowLeft") setStep(cur - 1);
    else if (e.key === "ArrowRight") setStep(cur + 1);
  }});
  document.querySelectorAll("tr.jump-row[data-step]").forEach((tr) => {{
    tr.addEventListener("click", () => setStep(Number(tr.dataset.step)));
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
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(raw, list):
        return raw, None
    if isinstance(raw, dict):
        for key in ("records", "route", "steps"):
            if isinstance(raw.get(key), list):
                return raw[key], raw.get("title") or raw.get("name")
    raise ValueError(f"Unsupported replay JSON structure in {path}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replay", type=Path, required=True, help="Path to replay JSON file")
    parser.add_argument("--out", type=Path, required=True, help="Output single-file HTML path")
    parser.add_argument("--title", type=str, default=None, help="Optional HTML report title")
    args = parser.parse_args(argv)

    records, inferred_title = _load_replay_json(args.replay)
    html_text = render_route_html(None, records, title=args.title or inferred_title or args.replay.stem)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(html_text, encoding="utf-8")
    print(f"Wrote route visualizer HTML ({len(records)} steps) -> {args.out}")


if __name__ == "__main__":
    main()

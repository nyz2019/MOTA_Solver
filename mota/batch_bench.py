"""Batch Unified-IR benchmark runner over LightQ regression, S0, and shop corpora."""
import argparse
from collections import Counter
import json
from pathlib import Path, PureWindowsPath
import re
from time import perf_counter

from .adapters import load_lightq_necropolis, load_lightq_tip, load_rmxp_7630
from .corpus_screen import discover_corpus, screen_rmxp_tower, validate_corpus_root
from .ir import UnsupportedTowerError
from .paths import OUTPUT_DIR, REPLAY_DIR, REPORTS_DIR, resolve_corpus_root
from .static_solver import TowerAnalysis, solve_tower, validate_tower_health


# Preserve the selection and order of the report from legacy (34e1f1a).
CURATED_S1_SHOP_RELS = (
    "未知作者的魔塔/魔界迷踪1.1",
    "已知作者的魔塔/地獄魔魂 - 诡计魔塔（陷阱魔塔）",
    "已知作者的魔塔/挖出兔宝宝 - 拯救小明",
    "已知作者的魔塔/结界卫兵 - 结界卫兵拯救神隐之风",
    "已知作者的魔塔/逆徊十六天 - ETD改塔v1.0（红海）",
    "已知作者的魔塔/魔羊羊1 - 兔魔塔/魔羊羊1 - 兔魔塔",
    "已知作者的魔塔/数码宝贝51 - 魔塔水潭",
    "已知作者的魔塔/红魔圣帝 - 七彩vs中级",
    "未知作者的魔塔/AA魔塔10层正式版",
    "未知作者的魔塔/寻死之路",
    "已知作者的魔塔/herbsmog - 魔塔——恶魔刀锋10层测试版",
)
# Named traits whose damage mutates global battle-history variables (e.g. 9960 仇恨 V[111]).
_STATEFUL_DYNAMIC_NAMED_TRAITS = frozenset({9960})


def _tower_fingerprint(ir):
    sample_events = tuple((e.at, e.kind, e.value, e.name) for e in ir.events[:15])
    shops = tuple((sh.at, sh.currency, sh.pricing, sh.counter_id, sh.options) for sh in ir.shops)
    tolls = tuple((e.at, e.value) for e in ir.events if e.kind == "toll")
    return (
        len(ir.events),
        len(ir.cells),
        len(ir.portals),
        ir.initial.hp,
        ir.initial.attack,
        ir.initial.defense,
        ir.initial.ward,
        ir.initial.keys,
        getattr(ir.initial, "gold", 0),
        ir.initial.xp,
        getattr(ir.initial, "shop_counts", ()),
        shops,
        tolls,
        ir.boss_at,
        ir.objective,
        sample_events,
    )


def _format_monster_losses(records):
    dmg_by_name = {}
    cnt_by_name = {}
    for rec in records:
        if rec["类别"] == "monster":
            label = rec.get("怪物名") or rec["事件"]
            if not label or re.fullmatch(r"怪物\s*\d+", label):
                continue
            dmg_by_name[label] = dmg_by_name.get(label, 0) - rec["HP变化"]
            cnt_by_name[label] = cnt_by_name.get(label, 0) + 1
    parts = [
        f"{nm}x{cnt_by_name[nm]}={dmg}"
        for nm, dmg in sorted(dmg_by_name.items(), key=lambda kv: (-kv[1], kv[0]))
        if dmg > 0
    ]
    return ", ".join(parts[:4])


def _format_shop_buys(ir, records):
    cnt = Counter()
    for rec in records:
        if rec["类别"] != "shop":
            continue
        sh = ir.shops[ir.shop_at[tuple(rec["事件位置"])]]
        opt = sh.options[rec["选项索引"]]
        tags = []
        if opt.attack:
            tags.append(f"+{opt.attack}攻")
        if opt.defense:
            tags.append(f"+{opt.defense}防")
        if opt.ward:
            tags.append(f"+{opt.ward}魔")
        if opt.hp:
            tags.append(f"+{opt.hp}血")
        if opt.keys:
            tags.append("钥匙")
        lbl = "/".join(tags) if tags else (rec.get("选项") or "购买")
        cnt[lbl] += 1
    if not cnt:
        return "-"
    return ", ".join(f"{k}x{v}" for k, v in sorted(cnt.items(), key=lambda kv: (-kv[1], kv[0])))


def _summarize_pricing(ir):
    if not getattr(ir, "shops", ()):
        return "-"
    kinds = sorted({f"{sh.currency}/{sh.pricing[0]}" for sh in ir.shops})
    if any(opt.keys for sh in ir.shops for opt in sh.options):
        kinds.append("key")
    return "+".join(kinds)


def _run_lightq_suite(solve_necro=True):
    """Run Unified-IR Tip Hard & Necropolis Hard verification (exact baseline parity)."""
    lightq_rows = []
    tip_ir = load_lightq_tip(difficulty="hard", objective="full_clear")
    tip_ref_route = json.loads((REPLAY_DIR / "LIGHTQ_HARD_ROUTE.json").read_text(encoding="utf-8-sig"))["回放"]
    tip_ref_final, _, _ = tip_ir.verify_records(tip_ref_route)
    t0 = perf_counter()
    tip_sol, _ = solve_tower(tip_ir, seconds=60.0, width=600)
    tip_dt = perf_counter() - t0
    if tip_sol is not None:
        tip_rec = tip_ir.unpack_route(tip_sol)
        tip_fin, tip_cnt, tip_min = tip_ir.verify_records(tip_rec)
        lightq_rows.append({
            "name": "尖角塔 (困难)",
            "objective": tip_ir.objective,
            "ref_hp": tip_ref_final.hp,
            "solved_hp": tip_fin.hp,
            "min_hp": tip_min,
            "monsters": tip_cnt["monster"],
            "gems": tip_cnt["stat"],
            "seconds": round(tip_dt, 2),
            "verified": True,
            "top_losses": _format_monster_losses(tip_rec),
        })
    else:
        lightq_rows.append({
            "name": "尖角塔 (困难)",
            "objective": tip_ir.objective,
            "ref_hp": tip_ref_final.hp,
            "solved_hp": None,
            "verified": False,
            "seconds": round(tip_dt, 2),
        })

    necro_ir = load_lightq_necropolis(REPLAY_DIR / "LIGHTQ_HARD_ROUTE.json", objective="full_clear")
    necro_ref_route = json.loads((REPLAY_DIR / "LIGHTQ_NECROPOLIS_SOLVED.json").read_text(encoding="utf-8-sig"))["回放"]
    necro_ref_final, necro_ref_counts, _ = necro_ir.verify_records(necro_ref_route)
    if solve_necro:
        t0 = perf_counter()
        necro_sol, _ = solve_tower(necro_ir, seconds=90.0, width=600)
        necro_dt = perf_counter() - t0
        if necro_sol is not None:
            necro_rec = necro_ir.unpack_route(necro_sol)
            necro_fin, necro_cnt, necro_min = necro_ir.verify_records(necro_rec)
            lightq_rows.append({
                "name": "死灵之塔 (困难)",
                "objective": necro_ir.objective,
                "ref_hp": necro_ref_final.hp,
                "solved_hp": necro_fin.hp,
                "min_hp": necro_min,
                "monsters": necro_cnt["monster"],
                "gems": necro_cnt["stat"],
                "seconds": round(necro_dt, 2),
                "verified": True,
                "top_losses": _format_monster_losses(necro_rec),
            })
        else:
            lightq_rows.append({
                "name": "死灵之塔 (困难)",
                "objective": necro_ir.objective,
                "ref_hp": necro_ref_final.hp,
                "solved_hp": None,
                "verified": False,
                "seconds": round(necro_dt, 2),
            })
    else:
        lightq_rows.append({
            "name": "死灵之塔 (困难, 回放校验)",
            "objective": necro_ir.objective,
            "ref_hp": necro_ref_final.hp,
            "solved_hp": necro_ref_final.hp,
            "min_hp": None,
            "monsters": necro_ref_counts["monster"],
            "gems": necro_ref_counts["stat"],
            "seconds": 0.0,
            "verified": True,
            "top_losses": _format_monster_losses(necro_ref_route),
        })
    return lightq_rows


def _evaluate_rmxp_tower(root, rel, family, scale, seconds, width, seen_fp=None, extra_meta=None):
    gdir = root / rel
    entry = {
        "rel_path": rel,
        "family": family,
        "scale": scale,
        "status": "unknown",
        "duplicate_of": None,
        "objective": None,
        "use_ward": None,
        "init_stats": "-",
        "monsters_map": 0,
        "shops_parsed": 0,
        "exp_shops_parsed": 0,
        "tolls_parsed": 0,
        "pure_dark_walls_opened": 0,
        "shops_ignored": 0,
        "pricing": "-",
        "ignored_level_items": 0,
        "solved_hp": None,
        "min_hp": None,
        "steps": None,
        "killed": None,
        "shop_buys": 0,
        "shop_detail": "-",
        "seconds": 0.0,
        "verified": False,
        "note": "",
    }
    if extra_meta:
        entry.update(extra_meta)

    try:
        ir, audit = load_rmxp_7630(gdir, objective="auto")
    except UnsupportedTowerError as exc:
        entry["status"] = "unsupported"
        entry["note"] = str(exc)
        return entry, None
    except Exception as exc:
        entry["status"] = "parse_error"
        entry["note"] = f"{type(exc).__name__}:{str(exc)[:80]}"
        return entry, None

    entry["init_stats"] = f"{ir.initial.hp}/{ir.initial.attack}/{ir.initial.defense}/{ir.initial.ward}"
    entry["objective"] = ir.objective
    entry["use_ward"] = ir.use_ward
    entry["monsters_map"] = sum(1 for e in ir.events if e.kind == "monster")
    entry["shops_parsed"] = audit.get("shops_parsed", len(ir.shops))
    for counter in (
        "exp_shops_parsed",
        "tolls_parsed",
        "pure_dark_walls_opened",
        "equip_items_parsed",
        "ignored_equip_items",
        "ignored_npcs",
        "ignored_passive_items",
        "unhandled_events",
    ):
        entry[counter] = audit.get(counter, 0)
    entry["shops_ignored"] = audit.get("ignored_shops", 0)
    entry["pricing"] = _summarize_pricing(ir)
    entry["ignored_level_items"] = audit.get("ignored_level_items", 0)
    entry["unmodeled_named_traits"] = dict(audit.get("unmodeled_named_traits") or {})

    if seen_fp is not None:
        fp = _tower_fingerprint(ir)
        if fp in seen_fp:
            entry["status"] = "duplicate"
            entry["duplicate_of"] = seen_fp[fp]
            entry["note"] = f"同构镜像于 `{seen_fp[fp]}`"
            return entry, ir
        seen_fp[fp] = rel

    dyn_traits = {
        code: count for code, count in entry["unmodeled_named_traits"].items()
        if code in _STATEFUL_DYNAMIC_NAMED_TRAITS
    }
    if dyn_traits:
        entry["status"] = "unsupported"
        entry["note"] = f"unmodeled_dynamic_traits:{dyn_traits}"
        return entry, ir

    healthy, reason = validate_tower_health(ir)
    if not healthy:
        entry["status"] = "invalid_static"
        entry["note"] = f"health_check:{reason}"
        return entry, ir

    t0 = perf_counter()
    sol, meta = solve_tower(ir, seconds=seconds, width=width)
    entry["seconds"] = round(perf_counter() - t0, 2)

    if sol is None:
        entry.update(status="unsolved", best_near_req=meta["best_near_req"], best_near_hp=meta["best_near_hp"])
        st = meta.get("best_near_state") or {}
        reach_shops = []
        if ir.shops:
            ta = TowerAnalysis(ir)
            vis_near, _, _ = ta.init_reach(st.get("done", 0), st.get("at", ir.initial.at))
            reach_shops = [si for si in range(len(ir.shops)) if vis_near & ta.shop_vis_mask[si]]
        parts = [
            f"goal={audit.get('goal_source')}",
            f"near_prog={entry['best_near_req']}",
            f"near_hp={entry['best_near_hp']}",
        ]
        if ir.shops:
            parts.append(f"reach_shops={reach_shops}")
            parts.append(f"near_stats={st.get('attack')}/{st.get('defense')}/{st.get('gold', 0)}G/{st.get('xp', 0)}XP")
        if entry["shops_ignored"]:
            parts.append(f"shops_ignored={entry['shops_ignored']}")
        if entry["ignored_level_items"]:
            parts.append(f"ign_lv={entry['ignored_level_items']}")
        if entry.get("dark_wall_count", 0):
            parts.append(f"dw={entry['dark_wall_count']}")
        entry["note"] = ", ".join(parts)
        return entry, ir

    try:
        records = ir.unpack_route(sol)
        final, counts, minimum = ir.verify_records(records, require_economy=True)
        if minimum < 1:
            raise ValueError(f"min_hp {minimum} < 1")
        entry["verified"] = True
        entry["status"] = "solved"
        entry["solved_hp"] = final.hp
        entry["min_hp"] = minimum
        entry["steps"] = len(records)
        entry["killed"] = counts["monster"]
        entry["shop_buys"] = counts.get("shop", 0)
        entry["shop_detail"] = _format_shop_buys(ir, records)
        notes = [
            f"goal={audit.get('goal_source')}",
            f"shops={entry['shops_parsed']}/{entry['shops_ignored']}",
        ]
        if entry["shop_buys"]:
            notes.append(f"购:{entry['shop_detail']}")
        losses = _format_monster_losses(records)
        if losses:
            notes.append(losses)
        entry["note"] = "; ".join(notes)
    except Exception as exc:
        entry["status"] = "verify_error"
        entry["note"] = f"{type(exc).__name__}:{str(exc)[:80]}"

    return entry, ir


def _screening_records(root, catalog_path):
    if catalog_path is None:
        games, _ = discover_corpus(root)
        return [screen_rmxp_tower(path, rel, category) for path, rel, category in games]

    catalog = json.loads(Path(catalog_path).read_text(encoding="utf-8"))
    for record in catalog["towers"]:
        value = record["rel_path"]
        rel_path = Path(value)
        if rel_path.anchor or ".." in rel_path.parts:
            raise ValueError(f"Catalog path must remain inside the corpus root: {rel_path}")
        if "\\" in value and not (root / rel_path).is_dir():
            rel_path = PureWindowsPath(value)
            if rel_path.anchor or ".." in rel_path.parts:
                raise ValueError(f"Catalog path must remain inside the corpus root: {rel_path}")
        record["rel_path"] = rel_path.as_posix()
    return catalog["towers"]


def run_benchmark(
    corpus_root,
    catalog_path=None,
    report_path=None,
    seconds_per_s0=15.0,
    width_s0=400,
    solve_necro=True,
    lightq_rows=None,
    *,
    include_lightq=False,
):
    """Batch-solve and replay-verify S0 towers, optionally including LightQ."""
    root = validate_corpus_root(corpus_root)
    s0_list = [
        record for record in _screening_records(root, catalog_path)
        if record["tier"] == "S0_pure_static"
    ]
    if lightq_rows is None:
        lightq_rows = _run_lightq_suite(solve_necro=solve_necro) if include_lightq else []

    s0_list.sort(key=lambda r: (r["monsters_total"], r["rel_path"]))
    seen_fp = {}
    s0_results = []
    for r in s0_list:
        entry, _ = _evaluate_rmxp_tower(
            root,
            r["rel_path"],
            r["template_family"],
            r["scale"],
            seconds=seconds_per_s0,
            width=width_s0,
            seen_fp=seen_fp,
        )
        s0_results.append(entry)

    md = _render_report(lightq_rows, s0_results, seconds=seconds_per_s0, width=width_s0)
    if report_path is not None:
        out_path = Path(report_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(md, encoding="utf-8")
    return lightq_rows, s0_results


def run_shop_benchmark(
    corpus_root,
    catalog_path=None,
    report_path=None,
    seconds_per_tower=15.0,
    width=300,
    solve_necro=True,
    lightq_rows=None,
    *,
    include_lightq=False,
    all_s1=False,
):
    """Benchmark gold/EXP shops, using the historical S1 sample by default."""
    root = validate_corpus_root(corpus_root)
    records = _screening_records(root, catalog_path)
    s0_list = [record for record in records if record["tier"] == "S0_pure_static"]
    if lightq_rows is None:
        lightq_rows = _run_lightq_suite(solve_necro=solve_necro) if include_lightq else []

    s0_list.sort(key=lambda r: (r["monsters_total"], r["rel_path"]))
    seen_s0 = {}
    s0_shop_rows = []
    for r in s0_list:
        rel = r["rel_path"]
        try:
            ir_probe, audit_probe = load_rmxp_7630(root / rel, objective="auto")
        except Exception:
            continue
        if not ir_probe.shops and audit_probe.get("ignored_shops", 0) == 0:
            continue
        entry, _ = _evaluate_rmxp_tower(
            root,
            rel,
            r["template_family"],
            r["scale"],
            seconds=seconds_per_tower,
            width=width,
            seen_fp=seen_s0,
        )
        if entry["status"] != "duplicate":
            s0_shop_rows.append(entry)

    missing_s1 = []
    if all_s1:
        s1_list = [
            record for record in records
            if record["tier"] == "S1_classic_static" and record.get("shops_count", 0) > 0
        ]
        s1_list.sort(key=lambda record: (record["monsters_total"], record["rel_path"]))
    else:
        by_rel = {Path(record["rel_path"]): record for record in records}
        s1_list = []
        for rel in CURATED_S1_SHOP_RELS:
            path = Path(rel)
            if path in by_rel and (root / path).is_dir():
                s1_list.append(by_rel[path])
            else:
                missing_s1.append(rel)
    s1_shop_rows = []
    seen_s1 = {} if all_s1 else None
    for record in s1_list:
        entry, _ = _evaluate_rmxp_tower(
            root,
            record["rel_path"],
            record["template_family"],
            record["scale"],
            seconds=seconds_per_tower,
            width=width,
            seen_fp=seen_s1,
            extra_meta={"dark_wall_count": record.get("dark_wall_count", 0)},
        )
        if entry["status"] != "duplicate":
            s1_shop_rows.append(entry)

    md = _render_shop_report(
        lightq_rows, s0_shop_rows, s1_shop_rows,
        all_s1=all_s1, missing_s1=missing_s1, seconds=seconds_per_tower, width=width,
    )
    if report_path is not None:
        out_path = Path(report_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(md, encoding="utf-8")
    return lightq_rows, s0_shop_rows, s1_shop_rows


def _cluster_s1_blockers(rows):
    """Aggregate S1 statuses, health reasons, unmodeled traits, and audit gaps."""
    status_counts = Counter(r["status"] for r in rows)
    invalid_reasons = Counter()
    unsup_reasons = Counter()
    trait_counts = Counter()
    unsolved_reasons = Counter()
    for r in rows:
        if r["status"] == "invalid_static":
            invalid_reasons[r["note"]] += 1
        elif r["status"] == "unsupported":
            reason = r["note"].split(":", 1)[0]
            unsup_reasons[reason] += 1
        elif r["status"] == "unsolved":
            if r.get("shops_ignored"):
                unsolved_reasons["shops_ignored"] += 1
            elif r.get("ignored_level_items"):
                unsolved_reasons["ignored_level_items"] += 1
            elif r.get("ignored_equip_items"):
                unsolved_reasons["ignored_equip_items"] += 1
            elif r.get("dark_wall_count", 0) > r.get("pure_dark_walls_opened", 0):
                unsolved_reasons["unparsed_dark_walls"] += 1
            else:
                unsolved_reasons["search_or_budget"] += 1
        for code in (r.get("unmodeled_named_traits") or {}):
            trait_counts[int(code)] += 1
    return {
        "statuses": dict(status_counts),
        "invalid_reasons": dict(invalid_reasons),
        "unsupported_reasons": dict(unsup_reasons),
        "unmodeled_trait_towers": dict(trait_counts),
        "unsolved_clusters": dict(unsolved_reasons),
    }


def run_s1_full_benchmark(
    corpus_root,
    catalog_path=None,
    report_path=None,
    seconds_per_tower=15.0,
    width=300,
    baseline_rows=None,
    save_json_path=None,
):
    """Run batch conversion, solving, and replay verification across all cataloged S1 towers."""
    root = validate_corpus_root(corpus_root)
    records = _screening_records(root, catalog_path)
    s1_list = [record for record in records if record["tier"] == "S1_classic_static"]
    s1_list.sort(key=lambda r: (r["monsters_total"], r["rel_path"]))

    seen_fp = {}
    rows = []
    for idx, r in enumerate(s1_list, 1):
        entry, _ = _evaluate_rmxp_tower(
            root,
            r["rel_path"],
            r["template_family"],
            r["scale"],
            seconds=seconds_per_tower,
            width=width,
            seen_fp=seen_fp,
            extra_meta={
                "dark_wall_count": r.get("dark_wall_count", 0),
                "ext_traits": list(r.get("extended_static_traits", ())),
            },
        )
        rows.append(entry)
        if idx % 10 == 0 or idx == len(s1_list):
            solved_so_far = sum(1 for row in rows if row["status"] == "solved" and row["verified"])
            print(f"[S1 {idx}/{len(s1_list)}] solved={solved_so_far} last={r['rel_path']} -> {entry['status']} ({entry['seconds']}s)", flush=True)

    if save_json_path is not None:
        json_path = Path(save_json_path)
        json_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(json.dumps(rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    md = _render_s1_full_report(
        rows, seconds=seconds_per_tower, width=width, baseline_rows=baseline_rows,
    )
    if report_path is not None:
        out_path = Path(report_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(md, encoding="utf-8")
    return rows


def _render_s1_full_report(rows, *, seconds, width, baseline_rows=None):
    unique = [r for r in rows if r["status"] != "duplicate"]
    supported = [r for r in unique if r["status"] not in ("unsupported", "parse_error")]
    valid = _valid_static_rows(supported)
    solved = [r for r in valid if r["status"] == "solved" and r["verified"]]
    invalid = [r for r in supported if r["status"] == "invalid_static"]
    unsup = [r for r in unique if r["status"] == "unsupported"]
    parse_errs = [r for r in unique if r["status"] == "parse_error"]
    clusters = _cluster_s1_blockers(unique)

    lines = [
        "# RMXP S1 全量静态塔批量实测与阻塞归因报告",
        "",
        "## 一、 总览",
        "",
        f"- 每塔搜索预算：`seconds={seconds:g}`、`width={width}`，全量通过路线均经 `verify_records(..., require_economy=True)` 校验。",
        f"- S1 候选条目：**{len(rows)}**（去重后独立作品：**{len(unique)}**，同构重复：{len(rows) - len(unique)}）",
        f"- 不支持 / 解析失败：**{len(unsup)}** `unsupported` + **{len(parse_errs)}** `parse_error`",
        f"- 成功转入 `StaticTowerIR` 独立塔：**{len(supported)}**（有效静态塔 **{len(valid)}**，`invalid_static` **{len(invalid)}**）",
        f"- **完整通关且独立回放验算通过／有效静态塔：`{len(solved)} / {len(valid)}`**（占比 **{100.0 * len(solved) / max(len(valid), 1):.1f}%**）",
        f"- EXP 店／收费门／开放纯装饰暗墙累计解析：**{_audit_counts(supported)}**",
    ]
    if baseline_rows is not None:
        base_unique = [r for r in baseline_rows if r["status"] != "duplicate"]
        base_valid = _valid_static_rows(base_unique)
        base_solved = [r for r in base_valid if r["status"] == "solved" and r["verified"]]
        base_map = {r["rel_path"]: r for r in baseline_rows}
        newly_solved = [
            r["rel_path"] for r in solved
            if base_map.get(r["rel_path"], {}).get("status") != "solved"
        ]
        lines.append(
            f"- 与 Phase 2A 基线对比：**{len(base_solved)} / {len(base_valid)} -> {len(solved)} / {len(valid)}**"
            f"（净增通关 **{len(newly_solved)}** 座）"
        )
    else:
        newly_solved = []

    lines.extend([
        "",
        "## 二、 按规模分层汇总",
        "",
        "| 规模 | 候选数 | 独立塔 | `unsupported` | `invalid_static` | 有效静态塔 | 通关且验算 PASS | 有效通过率 |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    for scale in ("micro", "small", "medium", "large"):
        s_all = [r for r in rows if r["scale"] == scale]
        s_uniq = [r for r in unique if r["scale"] == scale]
        s_unsup = [r for r in s_uniq if r["status"] in ("unsupported", "parse_error")]
        s_inv = [r for r in s_uniq if r["status"] == "invalid_static"]
        s_val = _valid_static_rows(s_uniq)
        s_sol = [r for r in s_val if r["status"] == "solved" and r["verified"]]
        pct = f"{100.0 * len(s_sol) / max(len(s_val), 1):.1f}%" if s_val else "-"
        lines.append(
            f"| `{scale}` | {len(s_all)} | {len(s_uniq)} | {len(s_unsup)} | {len(s_inv)} | "
            f"{len(s_val)} | **{len(s_sol)}** | {pct} |"
        )

    lines.extend(["", "## 三、 未解与阻塞原因聚类", ""])
    if newly_solved:
        lines.append("- **本轮新增通关作品**：" + "、".join(f"`{rel}`" for rel in newly_solved))
    lines.append(f"- 状态分布：`{clusters['statuses']}`")
    if clusters["invalid_reasons"]:
        lines.append(f"- `invalid_static` 分布：`{clusters['invalid_reasons']}`")
    if clusters["unsupported_reasons"]:
        lines.append(f"- `unsupported` 分布：`{clusters['unsupported_reasons']}`")
    if clusters["unsolved_clusters"]:
        lines.append(f"- `unsolved` 主因聚类：`{clusters['unsolved_clusters']}`")
    if clusters["unmodeled_trait_towers"]:
        lines.append(f"- 含未建模 Named Traits 的独立塔统计：`{clusters['unmodeled_trait_towers']}`")

    lines.extend([
        "",
        "## 四、 逐塔明细",
        "",
        "| 相对路径 | 规模 | 地图怪 | 商店 | 初始(HP/攻/防/魔) | 状态 | 出塔HP (最低) | 耗时(s) | 说明 / 阻塞摘要 |",
        "| :--- | :--- | ---: | ---: | :--- | :---: | :---: | ---: | :--- |",
    ])
    for r in rows:
        hp_col = f"{r['solved_hp']} ({r['min_hp']})" if r["solved_hp"] is not None else "-"
        lines.append(
            f"| `{r['rel_path']}` | `{r['scale']}` | {r['monsters_map']} | {r['shops_parsed']} | "
            f"`{r['init_stats']}` | **{r['status']}**{' (PASS)' if r['verified'] else ''} | "
            f"{hp_col} | {r['seconds']} | {r['note']} |"
        )
    lines.append("")
    return "\n".join(lines)


def _render_lightq_section(lines, lightq_rows):
    lines.extend(["## 一、 LightQ 基准回归（经 Unified IR 重算与验算）", ""])
    if not lightq_rows:
        lines.append("未运行 LightQ 回归。")
        return
    lines.extend([
        "| 塔 | 目标模式 | 参考最优HP | IR重算HP | 最低HP | 怪/宝石 | 耗时(s) | 独立验算 | 核心战损 |",
        "| :--- | :--- | ---: | ---: | ---: | :---: | ---: | :---: | :--- |",
    ])
    for r in lightq_rows:
        m_g = f"{r.get('monsters', '-')}/{r.get('gems', '-')}"
        lines.append(
            f"| {r['name']} | `{r['objective']}` | {r['ref_hp']} | {r['solved_hp']} | "
            f"{r.get('min_hp', '-')} | {m_g} | {r['seconds']} | "
            f"{'PASS' if r['verified'] else 'FAIL'} | {r.get('top_losses', '')} |"
        )


def _valid_static_rows(rows):
    return [r for r in rows if r["status"] in ("solved", "unsolved", "verify_error")]


def _audit_counts(rows):
    return "/".join(str(sum(r.get(field, 0) for r in rows)) for field in (
        "exp_shops_parsed", "tolls_parsed", "pure_dark_walls_opened",
    ))


def _render_report(lightq_rows, s0_results, *, seconds, width):
    unique = [r for r in s0_results if r["status"] != "duplicate"]
    supported = [r for r in unique if r["status"] not in ("unsupported", "parse_error")]
    valid = _valid_static_rows(supported)
    solved = [r for r in valid if r["status"] == "solved" and r["verified"]]
    invalid = [r for r in supported if r["status"] == "invalid_static"]
    unsup = [r for r in unique if r["status"] == "unsupported"]
    unsolved = [r for r in valid if r["status"] != "solved"]
    total_shops_parsed = sum(r["shops_parsed"] for r in supported)
    total_shops_ignored = sum(r["shops_ignored"] for r in supported)

    lines = ["# 统一静态求解中间层（StaticTowerIR）回归与 S0 批量实测报告", ""]
    _render_lightq_section(lines, lightq_rows)
    lines.extend([
        "",
        "## 二、 S0_pure_static 批量转化与求解汇总",
        "",
        f"- 每塔搜索预算为 `seconds={seconds:g}`、`width={width}`。",
        f"- 发现 S0 候选条目：**{len(s0_results)}**（去重后独立作品：**{len(unique)}**，跳过镜像重复：{len(s0_results) - len(unique)}）",
        f"- 拒绝不支持机制（`UnsupportedTowerError`，如自主移动怪）：**{len(unsup)}**",
        f"- 成功转为 `StaticTowerIR` 独立塔 **{len(supported)}**（商店解析 {total_shops_parsed}，忽略 {total_shops_ignored}）",
        f"- EXP 店／收费门／开放纯装饰暗墙合计 **{_audit_counts(supported)}**",
        "- 历史基线（完整通关／原分母） **8/23**",
        f"- 分诊后完整通关且回放验算／有效静态塔 **{len(solved)} / {len(valid)}**（`invalid_static` {len(invalid)}）",
        "",
        "| 相对路径 | 样板 | 规模 | 初始(HP/攻/防/魔) | 目标模式 | 商店(解析/购) | EXP店/收费门/开放暗墙 | 地图怪数 | 出塔HP (最低) | 步数/杀怪 | 耗时(s) | 状态 / 战损与审计说明 |",
        "| :--- | :--- | :--- | :--- | :--- | :---: | :---: | ---: | :---: | :---: | ---: | :--- |",
    ])
    for r in s0_results:
        hp_col = f"{r['solved_hp']} ({r['min_hp']})" if r["solved_hp"] is not None else "-"
        sk_col = f"{r['steps']}/{r['killed']}" if r["steps"] is not None else "-"
        sh_col = (
            f"{r['shops_parsed']}/{r['shop_buys']}"
            if r["shops_parsed"] or r["shop_buys"]
            else "-"
        )
        lines.append(
            f"| `{r['rel_path']}` | `{r['family']}` | `{r['scale']}` | `{r['init_stats']}` | `{r['objective'] or '-'}` | "
            f"{sh_col} | {_audit_counts((r,))} | {r['monsters_map']} | {hp_col} | {sk_col} | {r['seconds']} | "
            f"**{r['status']}**: {r['note']} |"
        )

    if invalid or unsolved or unsup:
        lines.extend(["", "## 三、 未解或拒绝详情分析", ""])
        for r in invalid + unsolved:
            lines.append(f"- `{r['rel_path']}` (`{r['status']}`): {r['note']}")
        for r in unsup:
            lines.append(f"- `{r['rel_path']}` (`unsupported`): {r['note']}")

    lines.append("")
    return "\n".join(lines)


def _render_shop_report(lightq_rows, s0_shop_rows, s1_shop_rows, *, all_s1, missing_s1, seconds, width):
    all_rows = s0_shop_rows + s1_shop_rows
    solved_s0 = sum(1 for r in s0_shop_rows if r["status"] == "solved" and r["verified"])
    solved_s1 = sum(1 for r in s1_shop_rows if r["status"] == "solved" and r["verified"])
    valid_s0 = len(_valid_static_rows(s0_shop_rows))
    valid_s1 = len(_valid_static_rows(s1_shop_rows))
    lines = ["# 金币与 EXP 商店回归与专项实测报告", ""]
    _render_lightq_section(lines, lightq_rows)
    lines.extend([
        "",
        "## 二、 S0 独立商店塔专项汇总",
        "",
        f"- S0 和 S1 每塔搜索预算为 `seconds={seconds:g}`、`width={width}`。",
        f"- 覆盖 S0 独立商店塔 **{len(s0_shop_rows)}**",
        "- 历史基线（完整通关／原分母） **1/7**",
        f"- 分诊后完整通关且回放验算／有效静态塔 **{solved_s0} / {valid_s0}**",
        f"- EXP 店／收费门／开放纯装饰暗墙合计 **{_audit_counts(s0_shop_rows)}**",
        "",
        "| 相对路径 | 商店数/机制 | EXP店/收费门/开放暗墙 | 初始(HP/攻/防/魔) | 状态 | 出塔HP (最低) | 商店购买明细 | 耗时(s) | 审计 / 战损说明 |",
        "| :--- | :---: | :---: | :--- | :---: | :---: | :--- | ---: | :--- |",
    ])
    for r in s0_shop_rows:
        hp_col = f"{r['solved_hp']} ({r['min_hp']})" if r["solved_hp"] is not None else "-"
        lines.append(
            f"| `{r['rel_path']}` | {r['shops_parsed']} (`{r['pricing']}`) | {_audit_counts((r,))} | `{r['init_stats']}` | "
            f"**{r['status']}**{' (PASS)' if r['verified'] else ''} | {hp_col} | {r['shop_detail']} | "
            f"{r['seconds']} | {r['note']} |"
        )

    lines.extend([
        "",
        "## 三、 S1 典型商店塔抽样",
        "",
    ])
    if all_s1:
        lines.append("- 样本集合为目录清单中所有检出商店的 S1 作品，按地图指纹去重。")
    else:
        lines.append(f"- 历史固定名单覆盖 **{len(s1_shop_rows)} / {len(CURATED_S1_SHOP_RELS)}**。")
        if missing_s1:
            lines.append("- 目录或目录清单缺少 " + "、".join(f"`{rel}`" for rel in missing_s1) + "。")
    lines.extend([
        f"- 覆盖 S1 抽样 **{len(s1_shop_rows)}**",
        "- 历史基线（完整通关／原分母） **2/11**",
        f"- 分诊后完整通关且回放验算／有效静态塔 **{solved_s1} / {valid_s1}**",
        f"- EXP 店／收费门／开放纯装饰暗墙合计 **{_audit_counts(s1_shop_rows)}**",
        "",
        "| 相对路径 | 商店数/机制 | EXP店/收费门/开放暗墙 | 初始(HP/攻/防/魔) | 状态 | 出塔HP (最低) | 商店购买明细 | 耗时(s) | 审计 / 战损与阻塞机制 |",
        "| :--- | :---: | :---: | :--- | :---: | :---: | :--- | ---: | :--- |",
    ])
    for r in s1_shop_rows:
        hp_col = f"{r['solved_hp']} ({r['min_hp']})" if r["solved_hp"] is not None else "-"
        lines.append(
            f"| `{r['rel_path']}` | {r['shops_parsed']} (`{r['pricing']}`) | {_audit_counts((r,))} | `{r['init_stats']}` | "
            f"**{r['status']}**{' (PASS)' if r['verified'] else ''} | {hp_col} | {r['shop_detail']} | "
            f"{r['seconds']} | {r['note']} |"
        )

    unsolved_all = [r for r in all_rows if r["status"] != "solved"]
    if unsolved_all:
        lines.extend(["", "## 四、 未解与分诊详情", ""])
        for r in unsolved_all:
            lines.append(f"- `{r['rel_path']}` (`{r['status']}`, `{r['pricing']}`): {r['note']}")

    lines.append("")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, help="Game or collection directory (default: MOTA_LEGACY_CORPUS)")
    parser.add_argument("--catalog", type=Path, help="Use an existing screening catalog")
    parser.add_argument("--report", type=Path, help="Write the S0 Markdown report")
    parser.add_argument("--shop-report", type=Path, help="Run the shop benchmark and write its report")
    parser.add_argument("--s1-full-report", type=Path, help="Run the full 86-tower S1 benchmark and write its report")
    parser.add_argument("--save-json", type=Path, help="Save raw S1 full benchmark rows to JSON")
    parser.add_argument("--baseline-json", type=Path, help="Optional baseline JSON for S1 comparison")
    parser.add_argument("--all-s1", action="store_true", help="Use all cataloged S1 shop towers for the shop report")
    parser.add_argument("--seconds", type=float, default=15.0)
    parser.add_argument("--width", type=int, default=400)
    parser.add_argument("--shop-width", type=int, default=300)
    parser.add_argument("--lightq", action="store_true", help="Include LightQ tests using local data")
    parser.add_argument("--skip-necro-solve", action="store_true", help="Only verify the Necropolis replay when using --lightq")
    args = parser.parse_args()

    root = resolve_corpus_root(args.root)
    if root is None:
        parser.error("Pass --root or set MOTA_LEGACY_CORPUS to the game or collection directory")
    if args.all_s1 and args.shop_report is None:
        parser.error("--all-s1 requires --shop-report")
    s1_only = (
        args.s1_full_report is not None
        and args.report is None
        and args.shop_report is None
        and not args.lightq
    )
    try:
        lightq_rows = []
        s0_results = []
        if not s1_only:
            lightq_rows, s0_results = run_benchmark(
                corpus_root=root,
                catalog_path=args.catalog,
                report_path=args.report,
                seconds_per_s0=args.seconds,
                width_s0=args.width,
                solve_necro=not args.skip_necro_solve,
                include_lightq=args.lightq,
            )
        shop_results = None
        if args.shop_report is not None:
            shop_results = run_shop_benchmark(
                corpus_root=root,
                catalog_path=args.catalog,
                report_path=args.shop_report,
                seconds_per_tower=args.seconds,
                width=args.shop_width,
                lightq_rows=lightq_rows,
                all_s1=args.all_s1,
            )
        s1_full_rows = None
        if args.s1_full_report is not None:
            baseline_rows = (
                json.loads(args.baseline_json.read_text(encoding="utf-8"))
                if args.baseline_json is not None
                else None
            )
            s1_full_rows = run_s1_full_benchmark(
                corpus_root=root,
                catalog_path=args.catalog,
                report_path=args.s1_full_report,
                seconds_per_tower=args.seconds,
                width=args.shop_width,
                baseline_rows=baseline_rows,
                save_json_path=args.save_json,
            )
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    if args.lightq:
        print("LightQ Unified-IR results:", json.dumps(lightq_rows, ensure_ascii=False))
    if s0_results:
        solved = sum(1 for r in s0_results if r["status"] == "solved")
        supported = len(_valid_static_rows(s0_results))
        print(f"S0 unique solved & verified: {solved}/{supported} (total rows={len(s0_results)})")
    if args.report is not None:
        print(f"Report written to {args.report}")
    if shop_results is not None:
        _, s0_shop_rows, s1_shop_rows = shop_results
        print(
            f"Shop benchmark: S0 solved={sum(1 for r in s0_shop_rows if r['status'] == 'solved')}/{len(_valid_static_rows(s0_shop_rows))}, "
            f"S1 solved={sum(1 for r in s1_shop_rows if r['status'] == 'solved')}/{len(_valid_static_rows(s1_shop_rows))}"
        )
        print(f"Shop report written to {args.shop_report}")
    if s1_full_rows is not None:
        s1_val = _valid_static_rows([r for r in s1_full_rows if r["status"] != "duplicate"])
        s1_sol = sum(1 for r in s1_val if r["status"] == "solved" and r["verified"])
        print(f"S1 full benchmark: solved={s1_sol}/{len(s1_val)} (total rows={len(s1_full_rows)})")
        print(f"S1 report written to {args.s1_full_report}")


if __name__ == "__main__":
    main()

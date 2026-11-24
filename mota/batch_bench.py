"""Batch Unified-IR benchmark runner over LightQ regression, S0, and shop corpora."""
import argparse
from collections import Counter
import json
from pathlib import Path
import re
from time import perf_counter

from .adapters import load_lightq_necropolis, load_lightq_tip, load_rmxp_7630
from .corpus_screen import discover_corpus, screen_rmxp_tower
from .ir import UnsupportedTowerError
from .paths import OUTPUT_DIR, REPLAY_DIR, REPORTS_DIR
from .static_solver import TowerAnalysis, solve_tower, validate_tower_health


DEFAULT_ROOT = Path("魔塔大集合/魔塔大集合2019")

CURATED_S1_SHOP_RELS = (
    r"未知作者的魔塔\魔界迷踪1.1",
    r"已知作者的魔塔\地獄魔魂 - 诡计魔塔（陷阱魔塔）",
    r"已知作者的魔塔\挖出兔宝宝 - 拯救小明",
    r"已知作者的魔塔\结界卫兵 - 结界卫兵拯救神隐之风",
    r"已知作者的魔塔\逆徊十六天 - ETD改塔v1.0（红海）",
    r"已知作者的魔塔\魔羊羊1 - 兔魔塔\魔羊羊1 - 兔魔塔",
    r"已知作者的魔塔\数码宝贝51 - 魔塔水潭",
    r"已知作者的魔塔\红魔圣帝 - 七彩vs中级",
    r"未知作者的魔塔\AA魔塔10层正式版",
    r"未知作者的魔塔\寻死之路",
    r"已知作者的魔塔\herbsmog - 魔塔——恶魔刀锋10层测试版",
)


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
    for counter in ("exp_shops_parsed", "tolls_parsed", "pure_dark_walls_opened"):
        entry[counter] = audit.get(counter, 0)
    entry["shops_ignored"] = audit.get("ignored_shops", 0)
    entry["pricing"] = _summarize_pricing(ir)
    entry["ignored_level_items"] = audit.get("ignored_level_items", 0)

    if seen_fp is not None:
        fp = _tower_fingerprint(ir)
        if fp in seen_fp:
            entry["status"] = "duplicate"
            entry["duplicate_of"] = seen_fp[fp]
            entry["note"] = f"同构镜像于 `{seen_fp[fp]}`"
            return entry, ir
        seen_fp[fp] = rel

    healthy, reason = validate_tower_health(ir)
    if not healthy:
        entry["status"] = "invalid_static"
        entry["note"] = f"health_check:{reason}"
        return entry, ir

    t0 = perf_counter()
    sol, meta = solve_tower(ir, seconds=seconds, width=width)
    entry["seconds"] = round(perf_counter() - t0, 2)

    if sol is None:
        entry["status"] = "unsolved"
        st = meta.get("best_near_state") or {}
        reach_shops = []
        if ir.shops:
            ta = TowerAnalysis(ir)
            vis_near, _, _ = ta.init_reach(st.get("done", 0), st.get("at", ir.initial.at))
            reach_shops = [si for si in range(len(ir.shops)) if vis_near & ta.shop_vis_mask[si]]
        parts = [
            f"goal={audit.get('goal_source')}",
            f"near_prog={meta.get('best_near_req')}",
            f"near_hp={meta.get('best_near_hp')}",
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
        final, counts, minimum = ir.verify_records(records)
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


def run_benchmark(
    corpus_root=DEFAULT_ROOT,
    catalog_path=OUTPUT_DIR / "CORPUS_SCREEN_CATALOG.json",
    report_path=REPORTS_DIR / "S0_BENCHMARK_REPORT.md",
    seconds_per_s0=15.0,
    width_s0=400,
    solve_necro=True,
    lightq_rows=None,
):
    """Verify LightQ via StaticTowerIR and batch-solve + replay-verify S0_pure_static towers."""
    root = Path(corpus_root)
    if lightq_rows is None:
        lightq_rows = _run_lightq_suite(solve_necro=solve_necro)

    if catalog_path is not None and Path(catalog_path).exists():
        cat = json.loads(Path(catalog_path).read_text(encoding="utf-8"))
        s0_list = [r for r in cat["towers"] if r["tier"] == "S0_pure_static"]
    else:
        games, _ = discover_corpus(root)
        s0_list = []
        for gdir, rel, cat_name in games:
            rec = screen_rmxp_tower(gdir, rel, cat_name)
            if rec["tier"] == "S0_pure_static":
                s0_list.append(rec)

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

    md = _render_report(lightq_rows, s0_results)
    if report_path is not None:
        out_path = Path(report_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(md, encoding="utf-8")
    return lightq_rows, s0_results


def run_shop_benchmark(
    corpus_root=DEFAULT_ROOT,
    catalog_path=OUTPUT_DIR / "CORPUS_SCREEN_CATALOG.json",
    report_path=REPORTS_DIR / "SHOP_BENCHMARK_REPORT.md",
    seconds_per_tower=15.0,
    width=300,
    solve_necro=True,
    lightq_rows=None,
):
    """Verify LightQ parity and benchmark shop towers across S0 and curated S1."""
    root = Path(corpus_root)
    if lightq_rows is None:
        lightq_rows = _run_lightq_suite(solve_necro=solve_necro)

    by_rel = {}
    if catalog_path is not None and Path(catalog_path).exists():
        cat = json.loads(Path(catalog_path).read_text(encoding="utf-8"))
        by_rel = {r["rel_path"]: r for r in cat["towers"]}
        s0_list = [r for r in cat["towers"] if r["tier"] == "S0_pure_static"]
    else:
        games, _ = discover_corpus(root)
        s0_list = []
        for gdir, rel, cat_name in games:
            rec = screen_rmxp_tower(gdir, rel, cat_name)
            by_rel[rel] = rec
            if rec["tier"] == "S0_pure_static":
                s0_list.append(rec)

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

    s1_shop_rows = []
    for rel in CURATED_S1_SHOP_RELS:
        gdir = root / rel
        if not gdir.exists():
            continue
        meta_r = by_rel.get(rel) or screen_rmxp_tower(gdir, rel, "curated_s1")
        entry, _ = _evaluate_rmxp_tower(
            root,
            rel,
            meta_r.get("template_family", "7630"),
            meta_r.get("scale", "-"),
            seconds=seconds_per_tower,
            width=width,
            seen_fp=None,
            extra_meta={"dark_wall_count": meta_r.get("dark_wall_count", 0)},
        )
        s1_shop_rows.append(entry)

    md = _render_shop_report(lightq_rows, s0_shop_rows, s1_shop_rows)
    if report_path is not None:
        out_path = Path(report_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(md, encoding="utf-8")
    return lightq_rows, s0_shop_rows, s1_shop_rows


def _render_lightq_section(lines, lightq_rows):
    lines.extend([
        "## 一、 LightQ 基准回归（经 Unified IR 重算与验算）",
        "",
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


def _render_report(lightq_rows, s0_results):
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


def _render_shop_report(lightq_rows, s0_shop_rows, s1_shop_rows):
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
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--catalog", type=Path, default=OUTPUT_DIR / "CORPUS_SCREEN_CATALOG.json")
    parser.add_argument("--report", type=Path, default=REPORTS_DIR / "S0_BENCHMARK_REPORT.md")
    parser.add_argument("--shop-report", type=Path, default=None)
    parser.add_argument("--seconds", type=float, default=15.0)
    parser.add_argument("--width", type=int, default=400)
    parser.add_argument("--shop-width", type=int, default=300)
    parser.add_argument("--skip-necro-solve", action="store_true")
    args = parser.parse_args()

    lightq_rows = _run_lightq_suite(solve_necro=not args.skip_necro_solve)
    _, s0_results = run_benchmark(
        corpus_root=args.root,
        catalog_path=args.catalog,
        report_path=args.report,
        seconds_per_s0=args.seconds,
        width_s0=args.width,
        solve_necro=not args.skip_necro_solve,
        lightq_rows=lightq_rows,
    )
    print("LightQ Unified-IR results:", json.dumps(lightq_rows, ensure_ascii=False))
    solved = sum(1 for r in s0_results if r["status"] == "solved")
    supported = len(_valid_static_rows(s0_results))
    print(f"S0 unique solved & verified: {solved}/{supported} (total rows={len(s0_results)})")
    print(f"Report written to {args.report}")

    if args.shop_report is not None:
        _, s0_shop_rows, s1_shop_rows = run_shop_benchmark(
            corpus_root=args.root,
            catalog_path=args.catalog,
            report_path=args.shop_report,
            seconds_per_tower=args.seconds,
            width=args.shop_width,
            solve_necro=not args.skip_necro_solve,
            lightq_rows=lightq_rows,
        )
        print(
            f"Shop benchmark: S0 solved={sum(1 for r in s0_shop_rows if r['status'] == 'solved')}/{len(_valid_static_rows(s0_shop_rows))}, "
            f"S1 solved={sum(1 for r in s1_shop_rows if r['status'] == 'solved')}/{len(_valid_static_rows(s1_shop_rows))}"
        )
        print(f"Shop report written to {args.shop_report}")


if __name__ == "__main__":
    main()

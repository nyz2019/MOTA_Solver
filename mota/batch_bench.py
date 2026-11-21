"""Batch Unified-IR benchmark runner over LightQ regression & curated S0 corpus."""
import argparse
from dataclasses import asdict
import json
from pathlib import Path
from time import perf_counter

from .adapters import load_lightq_necropolis, load_lightq_tip, load_rmxp_7630
from .corpus_screen import discover_corpus, screen_rmxp_tower
from .ir import UnsupportedTowerError
from .static_solver import solve_tower


DEFAULT_ROOT = Path("魔塔大集合/魔塔大集合2019")


def _tower_fingerprint(ir):
    sample_events = tuple((e.at, e.kind, e.value, e.name) for e in ir.events[:15])
    return (
        len(ir.events),
        len(ir.cells),
        len(ir.portals),
        ir.initial.hp,
        ir.initial.attack,
        ir.initial.defense,
        ir.initial.ward,
        ir.initial.keys,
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
            dmg_by_name[label] = dmg_by_name.get(label, 0) - rec["HP变化"]
            cnt_by_name[label] = cnt_by_name.get(label, 0) + 1
    parts = [
        f"{nm}x{cnt_by_name[nm]}={dmg}"
        for nm, dmg in sorted(dmg_by_name.items(), key=lambda kv: (-kv[1], kv[0]))
        if dmg > 0
    ]
    return ", ".join(parts[:4])


def run_benchmark(
    corpus_root=DEFAULT_ROOT,
    catalog_path=Path("CORPUS_SCREEN_CATALOG.json"),
    report_path=Path("S0_BENCHMARK_REPORT.md"),
    seconds_per_s0=15.0,
    width_s0=400,
    solve_necro=True,
):
    """Verify LightQ via StaticTowerIR and batch-solve + replay-verify S0_pure_static towers."""
    root = Path(corpus_root)
    lightq_rows = []

    # 1. LightQ Unified-IR verification
    tip_ir = load_lightq_tip(difficulty="hard", objective="full_clear")
    tip_ref_route = json.loads(Path("LIGHTQ_HARD_ROUTE.json").read_text(encoding="utf-8-sig"))["回放"]
    tip_ref_final, tip_ref_counts, _ = tip_ir.verify_records(tip_ref_route)
    t0 = perf_counter()
    tip_sol, tip_meta = solve_tower(tip_ir, seconds=60.0, width=600)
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

    necro_ir = load_lightq_necropolis(Path("LIGHTQ_HARD_ROUTE.json"), objective="full_clear")
    necro_ref_route = json.loads(Path("LIGHTQ_NECROPOLIS_SOLVED.json").read_text(encoding="utf-8-sig"))["回放"]
    necro_ref_final, necro_ref_counts, _ = necro_ir.verify_records(necro_ref_route)
    if solve_necro:
        t0 = perf_counter()
        necro_sol, necro_meta = solve_tower(necro_ir, seconds=90.0, width=600)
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

    # 2. Load S0_pure_static candidates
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
        rel = r["rel_path"]
        gdir = root / rel
        entry = {
            "rel_path": rel,
            "family": r["template_family"],
            "scale": r["scale"],
            "status": "unknown",
            "duplicate_of": None,
            "objective": None,
            "use_ward": None,
            "init_stats": "-",
            "monsters_map": 0,
            "solved_hp": None,
            "min_hp": None,
            "steps": None,
            "killed": None,
            "seconds": 0.0,
            "verified": False,
            "note": "",
        }
        try:
            ir, audit = load_rmxp_7630(gdir, objective="auto")
        except UnsupportedTowerError as exc:
            entry["status"] = "unsupported"
            entry["note"] = str(exc)
            s0_results.append(entry)
            continue
        except Exception as exc:
            entry["status"] = "parse_error"
            entry["note"] = f"{type(exc).__name__}:{str(exc)[:80]}"
            s0_results.append(entry)
            continue

        entry["init_stats"] = f"{ir.initial.hp}/{ir.initial.attack}/{ir.initial.defense}/{ir.initial.ward}"
        fp = _tower_fingerprint(ir)
        if fp in seen_fp:
            entry["status"] = "duplicate"
            entry["duplicate_of"] = seen_fp[fp]
            entry["objective"] = ir.objective
            entry["use_ward"] = ir.use_ward
            entry["monsters_map"] = sum(1 for e in ir.events if e.kind == "monster")
            entry["note"] = f"同构镜像于 `{seen_fp[fp]}`"
            s0_results.append(entry)
            continue
        seen_fp[fp] = rel

        entry["objective"] = ir.objective
        entry["use_ward"] = ir.use_ward
        entry["monsters_map"] = sum(1 for e in ir.events if e.kind == "monster")

        t0 = perf_counter()
        sol, meta = solve_tower(ir, seconds=seconds_per_s0, width=width_s0)
        dt = perf_counter() - t0
        entry["seconds"] = round(dt, 2)

        if sol is None:
            entry["status"] = "unsolved"
            entry["note"] = (
                f"goal={audit.get('goal_source')}, "
                f"near_prog={meta.get('best_near_req')}, near_hp={meta.get('best_near_hp')}, "
                f"shops_ignored={audit.get('ignored_shops', 0)}"
            )
            s0_results.append(entry)
            continue

        try:
            records = ir.unpack_route(sol)
            final, counts, minimum = ir.verify_records(records)
            entry["verified"] = True
            entry["status"] = "solved"
            entry["solved_hp"] = final.hp
            entry["min_hp"] = minimum
            entry["steps"] = len(records)
            entry["killed"] = counts["monster"]
            notes = [
                f"goal={audit.get('goal_source')}",
                f"shops_ignored={audit.get('ignored_shops', 0)}",
            ]
            losses = _format_monster_losses(records)
            if losses:
                notes.append(losses)
            entry["note"] = "; ".join(notes)
        except Exception as exc:
            entry["status"] = "verify_error"
            entry["note"] = f"{type(exc).__name__}:{str(exc)[:80]}"

        s0_results.append(entry)

    md = _render_report(lightq_rows, s0_results)
    if report_path is not None:
        Path(report_path).write_text(md, encoding="utf-8")
    return lightq_rows, s0_results


def _render_report(lightq_rows, s0_results):
    unique = [r for r in s0_results if r["status"] != "duplicate"]
    supported = [r for r in unique if r["status"] not in ("unsupported", "parse_error")]
    solved = [r for r in supported if r["status"] == "solved" and r["verified"]]
    unsup = [r for r in unique if r["status"] == "unsupported"]
    unsolved = [r for r in supported if r["status"] != "solved"]

    lines = [
        "# 统一静态求解中间层（StaticTowerIR）回归与 S0 批量实测报告",
        "",
        "## 一、 LightQ 基准回归（经 Unified IR 重算与验算）",
        "",
        "| 塔 | 目标模式 | 参考最优HP | IR重算HP | 最低HP | 怪/宝石 | 耗时(s) | 独立验算 | 核心战损 |",
        "| :--- | :--- | ---: | ---: | ---: | :---: | ---: | :---: | :--- |",
    ]
    for r in lightq_rows:
        m_g = f"{r.get('monsters', '-')}/{r.get('gems', '-')}"
        lines.append(
            f"| {r['name']} | `{r['objective']}` | {r['ref_hp']} | {r['solved_hp']} | "
            f"{r.get('min_hp', '-')} | {m_g} | {r['seconds']} | "
            f"{'PASS' if r['verified'] else 'FAIL'} | {r.get('top_losses', '')} |"
        )

    lines.extend([
        "",
        "## 二、 S0_pure_static 批量转化与求解汇总",
        "",
        f"- 发现 S0 候选条目：**{len(s0_results)}**（去重后独立作品：**{len(unique)}**，跳过镜像重复：{len(s0_results) - len(unique)}）",
        f"- 拒绝不支持机制（`UnsupportedTowerError`，如自主移动怪）：**{len(unsup)}**",
        f"- 成功转为 `StaticTowerIR` 独立塔：**{len(supported)}**",
        f"- **求得完整通关解并通过 Replay Oracle 验算**：**{len(solved)} / {len(supported)}**",
        "",
        "| 相对路径 | 样板 | 规模 | 初始(HP/攻/防/魔) | 目标模式 | 魔防 | 地图怪数 | 出塔HP (最低) | 步数/杀怪 | 耗时(s) | 状态 / 战损与审计说明 |",
        "| :--- | :--- | :--- | :--- | :--- | :---: | ---: | :---: | :---: | ---: | :--- |",
    ])
    for r in s0_results:
        hp_col = f"{r['solved_hp']} ({r['min_hp']})" if r["solved_hp"] is not None else "-"
        sk_col = f"{r['steps']}/{r['killed']}" if r["steps"] is not None else "-"
        ward_col = "开" if r["use_ward"] is True else ("关" if r["use_ward"] is False else "-")
        lines.append(
            f"| `{r['rel_path']}` | `{r['family']}` | `{r['scale']}` | `{r['init_stats']}` | `{r['objective'] or '-'}` | "
            f"{ward_col} | {r['monsters_map']} | {hp_col} | {sk_col} | {r['seconds']} | "
            f"**{r['status']}**: {r['note']} |"
        )

    if unsolved:
        lines.extend(["", "## 三、 未解或拒绝详情分析", ""])
        for r in unsolved:
            lines.append(f"- `{r['rel_path']}` (`{r['status']}`): {r['note']}")
    if unsup:
        if not unsolved:
            lines.extend(["", "## 三、 未解或拒绝详情分析", ""])
        for r in unsup:
            lines.append(f"- `{r['rel_path']}` (`unsupported`): {r['note']}")

    lines.append("")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--catalog", type=Path, default=Path("CORPUS_SCREEN_CATALOG.json"))
    parser.add_argument("--report", type=Path, default=Path("S0_BENCHMARK_REPORT.md"))
    parser.add_argument("--seconds", type=float, default=15.0)
    parser.add_argument("--width", type=int, default=400)
    parser.add_argument("--skip-necro-solve", action="store_true")
    args = parser.parse_args()

    lightq_rows, s0_results = run_benchmark(
        corpus_root=args.root,
        catalog_path=args.catalog,
        report_path=args.report,
        seconds_per_s0=args.seconds,
        width_s0=args.width,
        solve_necro=not args.skip_necro_solve,
    )
    print("LightQ Unified-IR results:", json.dumps(lightq_rows, ensure_ascii=False))
    solved = sum(1 for r in s0_results if r["status"] == "solved")
    supported = sum(1 for r in s0_results if r["status"] not in ("duplicate", "unsupported", "parse_error"))
    print(f"S0 unique solved & verified: {solved}/{supported} (total rows={len(s0_results)})")
    print(f"Report written to {args.report}")


if __name__ == "__main__":
    main()

"""MOTA-Bench: standardized cross-suite benchmark runner (PCG, Dynamic IR v2, H5mota)."""
import argparse
import json
from pathlib import Path
from time import perf_counter

from .datasets.pcg import THEMES as PCG_THEMES, evaluate_tower_aesthetics, generate_tower
from .dynamic_ir import (
    ActiveItemSpec,
    DynamicEvent,
    DynamicState,
    DynamicTower,
    SkillSpec,
    solve_dynamic_tower,
)


def build_dynamic_benchmark_cases():
    """Construct reproducible Dynamic IR v2 benchmark towers (StarTower / Scarlet mechanics)."""
    # Case 1: Switch-door + Aura zone + Double-HP active item
    cells1 = {(1, x, 0) for x in range(7)} | {(1, 1, 1), (1, 1, 2)}
    events1 = [
        DynamicEvent(1, (1, 1, 1), "switch", 0, "机关拉杆"),
        DynamicEvent(2, (1, 1, 2), "item", (0, 1), "倍血圣水"),
        DynamicEvent(3, (1, 3, 0), "switch_door", 0, "机关门", requires_switch=1),
        DynamicEvent(4, (1, 5, 0), "monster", (60, 22, 6), "灼域守卫"),
        DynamicEvent(5, (1, 6, 0), "goal", None, "通关口"),
    ]
    tower1 = DynamicTower(
        name="dynamic_switch_aura_doublehp",
        cells=cells1,
        events=events1,
        initial=DynamicState(at=(1, 0, 0), hp=120, attack=12, defense=6, items=(0,)),
        goal_at=(1, 6, 0),
        aura_zones={(1, 4, 0): 40},
        item_specs=(ActiveItemSpec("倍血圣水", "double_hp"),),
    )

    # Case 2: Blood pool + Active ATK-buff skill with cooldown (Chronicle of Scarlet style)
    cells2 = {(1, x, 0) for x in range(5)}
    events2 = [
        DynamicEvent(1, (1, 1, 0), "monster", (40, 20, 8), "红魔卫兵"),
        DynamicEvent(2, (1, 2, 0), "stat", (2, 2), "红宝石"),
        DynamicEvent(3, (1, 3, 0), "monster", (90, 28, 12), "绯红首领"),
        DynamicEvent(4, (1, 4, 0), "goal", None, "通关口"),
    ]
    tower2 = DynamicTower(
        name="dynamic_bloodpool_skills",
        cells=cells2,
        events=events2,
        initial=DynamicState(
            at=(1, 0, 0), hp=100, attack=11, defense=6,
            blood_pool=300, cooldowns=(0, 0),
        ),
        goal_at=(1, 4, 0),
        skill_specs=(
            SkillSpec("狂暴斩(Q)", "next_battle_atk", 6, cooldown=2),
            SkillSpec("绯红护盾(W)", "next_battle_shield", 80, cooldown=2),
        ),
    )
    return (tower1, tower2)


def run_mota_bench(*, suites=("pcg", "dynamic"), seconds=4.0, width=200):
    """Run standardized MOTA-Bench suites and return structured results + Markdown table."""
    rows = []

    if "pcg" in suites:
        for idx, theme in enumerate(PCG_THEMES):
            tower = generate_tower(100 + idx, floors=2, theme=theme)
            t0 = perf_counter()
            qa = evaluate_tower_aesthetics(tower, seconds=seconds, width=width)
            elapsed = round(perf_counter() - t0, 3)
            rows.append({
                "suite": "pcg",
                "tower": tower.name,
                "status": "verified" if qa["passed"] else qa["reason"],
                "optimal_hp": qa.get("optimal_hp"),
                "minimum_hp": qa.get("minimum_hp"),
                "greedy_hp": qa.get("greedy_hp"),
                "anti_greedy_gap": qa.get("anti_greedy_gap"),
                "elapsed_s": elapsed,
                "verified": bool(qa["passed"]),
            })

    if "dynamic" in suites:
        for tower in build_dynamic_benchmark_cases():
            t0 = perf_counter()
            sol, actions = solve_dynamic_tower(tower, seconds=seconds, width=width)
            elapsed = round(perf_counter() - t0, 3)
            if sol is None:
                rows.append({
                    "suite": "dynamic",
                    "tower": tower.name,
                    "status": "unsolved",
                    "optimal_hp": None,
                    "minimum_hp": None,
                    "greedy_hp": None,
                    "anti_greedy_gap": None,
                    "elapsed_s": elapsed,
                    "verified": False,
                })
            else:
                final, lowest = tower.verify_actions(actions)
                rows.append({
                    "suite": "dynamic",
                    "tower": tower.name,
                    "status": "verified",
                    "optimal_hp": final.hp,
                    "minimum_hp": lowest,
                    "greedy_hp": None,
                    "anti_greedy_gap": None,
                    "elapsed_s": elapsed,
                    "verified": True,
                })

    verified_count = sum(1 for r in rows if r["verified"])
    summary = {
        "suites": list(suites),
        "cases": len(rows),
        "verified": verified_count,
        "seconds_budget": seconds,
        "width": width,
    }
    return {"schema_version": 1, "summary": summary, "results": rows}


def render_markdown(report):
    lines = [
        "# MOTA-Bench 标准化评测报告",
        "",
        f"- 套件：`{', '.join(report['summary']['suites'])}`",
        f"- 通过率：**{report['summary']['verified']} / {report['summary']['cases']}**",
        f"- 预算：`seconds={report['summary']['seconds_budget']}`、`width={report['summary']['width']}`",
        "",
        "| 套件 | 塔名 | 状态 | 终局 HP | 最低 HP | 贪心 HP | 反贪心差距 | 耗时(s) |",
        "| :--- | :--- | :---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for r in report["results"]:
        gap = f"{r['anti_greedy_gap']:.1%}" if r["anti_greedy_gap"] is not None else "-"
        lines.append(
            f"| `{r['suite']}` | `{r['tower']}` | **{r['status']}** | "
            f"{r['optimal_hp'] if r['optimal_hp'] is not None else '-'} | "
            f"{r['minimum_hp'] if r['minimum_hp'] is not None else '-'} | "
            f"{r['greedy_hp'] if r['greedy_hp'] is not None else '-'} | "
            f"{gap} | {r['elapsed_s']} |"
        )
    lines.append("")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", action="append", choices=("pcg", "dynamic"), help="Benchmark suite (repeatable)")
    parser.add_argument("--seconds", type=float, default=4.0)
    parser.add_argument("--width", type=int, default=200)
    parser.add_argument("--markdown", type=Path, help="Optional Markdown report output path")
    args = parser.parse_args(argv)

    suites = tuple(args.suite) if args.suite else ("pcg", "dynamic")
    report = run_mota_bench(suites=suites, seconds=args.seconds, width=args.width)
    if args.markdown is not None:
        args.markdown.parent.mkdir(parents=True, exist_ok=True)
        args.markdown.write_text(render_markdown(report), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

"""Tower Designer Audit / Lint tool: detects softlocks, key imbalances, triviality, and skips."""
import argparse
from collections import Counter
import json

from .datasets.pcg import run_greedy_baseline
from .ir import StaticTowerIR
from .static_solver import solve_tower, validate_tower_health


def audit_tower(tower: StaticTowerIR, *, seconds=5.0, width=200):
    """Run designer-oriented structural, balance, and skip checks on a StaticTowerIR."""
    findings = []
    is_healthy, health_reason = validate_tower_health(tower)
    if not is_healthy:
        findings.append({
            "severity": "error",
            "code": f"health_check:{health_reason}",
            "message": f"静态健康检查失败: {health_reason}",
        })

    # Key supply vs. door demand check (supports multi-key tuples and shop key supply)
    key_supply = list(tower.initial.keys)
    shop_key_supply = [False] * len(key_supply)
    door_demand = [0] * len(key_supply)
    total_monsters = 0
    total_doors = 0
    for ev in tower.events:
        if ev.kind == "key":
            if isinstance(ev.value, int) and 0 <= ev.value < len(key_supply):
                key_supply[ev.value] += 1
            elif isinstance(ev.value, (tuple, list)):
                for item in ev.value:
                    if isinstance(item, (tuple, list)) and len(item) >= 2 and isinstance(item[0], int):
                        c_idx, cnt = item[0], int(item[1])
                        if 0 <= c_idx < len(key_supply) and cnt > 0:
                            key_supply[c_idx] += cnt
        elif ev.kind == "trade" and isinstance(ev.value, (tuple, list)):
            if len(ev.value) >= 7 and ev.value[6]:
                kd = ev.value[6]
                pairs = (
                    (kd,)
                    if (isinstance(kd, (tuple, list)) and len(kd) == 2 and isinstance(kd[0], int))
                    else kd
                )
                for item in pairs:
                    if isinstance(item, (tuple, list)) and len(item) >= 2 and isinstance(item[0], int):
                        c_idx, dk = item[0], int(item[1])
                        if 0 <= c_idx < len(key_supply) and dk > 0:
                            key_supply[c_idx] += dk
            elif len(ev.value) >= 3 and isinstance(ev.value[2], dict) and ev.value[2].get("keys"):
                for c_idx, dk in enumerate(ev.value[2]["keys"]):
                    if c_idx < len(key_supply) and dk > 0:
                        key_supply[c_idx] += int(dk)
        elif ev.kind == "door" and isinstance(ev.value, int) and 0 <= ev.value < len(door_demand):
            door_demand[ev.value] += 1
            total_doors += 1
        elif ev.kind == "monster":
            total_monsters += 1

    for shop in tower.shops:
        for opt in shop.options:
            for item in opt.keys or ():
                if isinstance(item, (tuple, list)) and len(item) >= 2 and isinstance(item[0], int):
                    c_idx, dk = item[0], int(item[1])
                    if 0 <= c_idx < len(shop_key_supply) and dk > 0:
                        shop_key_supply[c_idx] = True

    for color_idx, (sup, dem) in enumerate(zip(key_supply, door_demand)):
        cname = tower.key_names[color_idx] if color_idx < len(tower.key_names) else f"color_{color_idx}"
        if dem > 0 and sup == 0 and not shop_key_supply[color_idx]:
            findings.append({
                "severity": "warning",
                "code": "zero_key_supply",
                "message": f"{cname}门有 {dem} 扇，但地图、初始库存与商店中均无{cname}钥匙",
            })

    sol, _ = solve_tower(tower, seconds=seconds, width=width)
    summary = {
        "tower": tower.name,
        "healthy": is_healthy,
        "solved": sol is not None,
        "total_monsters": total_monsters,
        "total_doors": total_doors,
        "optimal_hp": None,
        "minimum_hp": None,
        "greedy_hp": None,
        "monsters_killed": None,
        "doors_opened": None,
        "top_losses": [],
        "unused_shops": [],
        "bottleneck_step": None,
    }

    if sol is None:
        findings.append({
            "severity": "error",
            "code": "unsolved_in_budget",
            "message": f"在 {seconds:g}s / width={width} 预算内未能求得通关解（可能存在隐藏死锁或数值过紧）",
        })
        return {"summary": summary, "findings": findings}

    route = tower.unpack_route(sol)
    final, counts, lowest = tower.verify_records(route, require_economy=True)
    greedy_final = run_greedy_baseline(tower)
    greedy_hp = greedy_final.hp if greedy_final is not None else None

    doors_opened = sum(1 for step in route if step["类别"] == "door")
    monsters_killed = counts.get("monster", 0)
    loss_by_monster = Counter()
    used_shop_ids = set()
    bottleneck_step = None
    for step_idx, step in enumerate(route, start=1):
        if step["类别"] == "monster" and step["HP变化"] < 0:
            loss_by_monster[step.get("怪物名") or str(step["事件ID"])] += -step["HP变化"]
        elif step["类别"] == "shop":
            used_shop_ids.add(step.get("商店ID", step.get("事件ID")))
        if bottleneck_step is None and step["HP"] == lowest:
            bottleneck_step = {
                "step": step_idx,
                "at": list(step["事件位置"]),
                "kind": step["类别"],
                "name": step.get("怪物名") or str(step["事件ID"]),
                "hp_delta": step["HP变化"],
                "hp_after": step["HP"],
            }

    unused_shops = []
    for s_idx, shop in enumerate(tower.shops):
        if shop.id not in used_shop_ids:
            req = tower.shop_unlock_mask.get(s_idx, 0)
            unlocked = (not req) or ((final.done & req) == req)
            unused_shops.append({
                "shop_index": s_idx,
                "shop_name": shop.name,
                "unlocked": unlocked,
            })

    summary.update({
        "optimal_hp": final.hp,
        "minimum_hp": lowest,
        "greedy_hp": greedy_hp,
        "monsters_killed": monsters_killed,
        "doors_opened": doors_opened,
        "top_losses": [{"monster": k, "loss": v} for k, v in loss_by_monster.most_common(5)],
        "unused_shops": unused_shops,
        "bottleneck_step": bottleneck_step,
    })

    if unused_shops:
        labels = [
            f"{u['shop_name']}({'已解锁未用' if u['unlocked'] else '未解锁'})"
            for u in unused_shops
        ]
        findings.append({
            "severity": "info",
            "code": "unused_shop",
            "message": f"最优路线中存在未使用的冗余商店: {', '.join(labels)}",
        })

    if bottleneck_step is not None and lowest <= max(10, tower.initial.hp // 10):
        findings.append({
            "severity": "info",
            "code": "tight_hp_bottleneck",
            "message": (
                f"最高压血线瓶颈出现在第 #{bottleneck_step['step']} 步 "
                f"({bottleneck_step['name']} @ {bottleneck_step['at']}): "
                f"HP 降至 {bottleneck_step['hp_after']}"
            ),
        })

    if greedy_hp is not None and final.hp > 0:
        gap = (final.hp - greedy_hp) / final.hp
        if gap < 0.03:
            findings.append({
                "severity": "info",
                "code": "low_tactical_depth",
                "message": f"贪心路线 ({greedy_hp} HP) 与最优解 ({final.hp} HP) 差距仅 {gap:.1%}，策略区分度偏低",
            })

    if tower.objective == "reach_goal" and total_monsters >= 4 and monsters_killed * 2 < total_monsters:
        findings.append({
            "severity": "warning",
            "code": "possible_skip_route",
            "message": f"检测到潜在逃课路线：仅击杀 {monsters_killed}/{total_monsters} 只怪物即可通关",
        })

    if sum(final.keys) >= 3:
        findings.append({
            "severity": "info",
            "code": "surplus_keys",
            "message": f"通关时剩余较多钥匙 {list(final.keys)}，可检查钥匙投放是否过剩",
        })

    return {"summary": summary, "findings": findings}


def _load_tower_from_args(args):
    if args.h5 is not None:
        from .adapters.h5mota import load_h5mota
        return load_h5mota(args.h5, objective=args.objective, difficulty=getattr(args, "difficulty", None))
    if args.rmxp is not None:
        from .adapters.rmxp_7630 import load_rmxp_7630
        tower, _ = load_rmxp_7630(args.rmxp, objective=args.objective)
        return tower
    from .datasets.pcg import generate_tower
    return generate_tower(args.seed, floors=args.floors, theme=args.theme)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    src = parser.add_mutually_exclusive_group()
    src.add_argument("--demo-pcg", action="store_true", help="Audit a generated PCG tower")
    src.add_argument("--h5", type=str, help="Path to an H5mota (mota-js) project directory")
    src.add_argument("--rmxp", type=str, help="Path to an unpacked RMXP 7630 tower directory")
    parser.add_argument("--objective", default="auto", choices=("auto", "reach_goal", "full_clear"))
    parser.add_argument("--difficulty", type=str, help="Named difficulty from data.js levelChoose (H5mota)")
    parser.add_argument("--theme", default="breakpoint")
    parser.add_argument("--seed", type=int, default=100)
    parser.add_argument("--floors", type=int, default=2)
    parser.add_argument("--seconds", type=float, default=5.0)
    parser.add_argument("--width", type=int, default=200)
    args = parser.parse_args(argv)

    tower = _load_tower_from_args(args)
    report = audit_tower(tower, seconds=args.seconds, width=args.width)
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

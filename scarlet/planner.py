"""Local-horizon planner, Q/W/E skill optimizer, and breakpoint radar for Chronicle of Scarlet."""
from dataclasses import dataclass, replace
from time import perf_counter

from .mechanics import ScarletEnemy, ScarletRegion, ScarletState


@dataclass(frozen=True)
class _SearchNode:
    state: ScarletState
    parent: "_SearchNode | None" = None
    action: tuple | None = None


def best_skill_plan_for_enemy(region: ScarletRegion, state: ScarletState, enemy: ScarletEnemy):
    """Compare no-skill vs. single/combined Q/W/E skill & F blood-point usage on a target enemy."""
    base_loss = region.battle_loss(enemy, state)
    plans = [{
        "combo": "无技能",
        "actions": [],
        "loss": base_loss,
        "hp_saved": 0,
        "blood_points_spent": 0,
    }]

    # Evaluate subsets of ready skills (up to 3 slots -> at most 7 non-empty subsets)
    ready = [i for i, sk in enumerate(region.skills) if state.cooldowns[i] == 0]
    n = len(ready)
    for mask in range(1, 1 << n):
        cur = state
        labels = []
        acts = []
        valid = True
        for bit in range(n):
            if not (mask & (1 << bit)):
                continue
            s_idx = ready[bit]
            nxt = region.resolve_skill(cur, s_idx)
            if nxt is None:
                valid = False
                break
            cur = nxt
            sk = region.skills[s_idx]
            labels.append(f"{sk.slot}:{sk.name}")
            acts.append(("skill", s_idx))
        if not valid:
            continue
        loss = region.battle_loss(enemy, cur)
        if loss is None:
            continue
        saved = (10**9 if base_loss is None else max(0, base_loss - loss))
        plans.append({
            "combo": " + ".join(labels),
            "actions": acts,
            "loss": loss,
            "hp_saved": saved,
            "blood_points_spent": state.blood_points - cur.blood_points,
        })

    # Also test spending 1 blood point (F) alone
    if state.blood_points > 0:
        boosted = region.resolve_blood_point_boost(state)
        if boosted is not None:
            loss = region.battle_loss(enemy, boosted)
            if loss is not None:
                saved = (10**9 if base_loss is None else max(0, base_loss - loss))
                plans.append({
                    "combo": "F:血点爆发",
                    "actions": [("blood_point", 1)],
                    "loss": loss,
                    "hp_saved": saved,
                    "blood_points_spent": 1,
                })

    plans.sort(key=lambda p: (p["loss"] is None, p["loss"] if p["loss"] is not None else 10**9, p["blood_points_spent"]))
    return plans


def compute_scarlet_radar(region: ScarletRegion, state: ScarletState, *, deltas=(2, 4, 6), top_n=6):
    """Rank reachable enemies by ATK/DEF breakpoints AND best Q/W/E skill combo savings."""
    contacts = region.reach(state)
    radar = []
    for idx in contacts:
        ev = region.events[idx]
        if ev.kind != "monster":
            continue
        enemy: ScarletEnemy = ev.value
        base_loss = region.battle_loss(enemy, state)
        skill_plans = best_skill_plan_for_enemy(region, state, enemy)
        best_skill = skill_plans[0]

        atk_tips = {}
        def_tips = {}
        best_stat_save = 0
        stat_tip = "无伤" if base_loss == 0 else "暂无近期临界点"
        for d in deltas:
            atk_loss = region.battle_loss(enemy, replace(state, base_attack=state.base_attack + d))
            if atk_loss is not None:
                if base_loss is None:
                    atk_tips[f"+{d}atk"] = f"破防(损{atk_loss})"
                    if best_stat_save < 10**9:
                        best_stat_save = 10**9
                        stat_tip = f"+{d}攻可破防(损{atk_loss})"
                elif atk_loss < base_loss:
                    saved = base_loss - atk_loss
                    atk_tips[f"+{d}atk"] = saved
                    if saved > best_stat_save:
                        best_stat_save = saved
                        stat_tip = f"+{d}攻省{saved}血"
            def_loss = region.battle_loss(enemy, replace(state, base_defense=state.base_defense + d))
            if def_loss is not None and base_loss is not None and def_loss < base_loss:
                saved = base_loss - def_loss
                def_tips[f"+{d}def"] = saved
                if saved > best_stat_save:
                    best_stat_save = saved
                    stat_tip = f"+{d}防省{saved}血"

        radar.append({
            "event_index": idx,
            "at": list(ev.at),
            "name": enemy.name,
            "boss": enemy.boss,
            "current_loss": base_loss,
            "unbreakable": base_loss is None,
            "best_skill_combo": best_skill["combo"],
            "best_skill_loss": best_skill["loss"],
            "stat_tip": stat_tip,
            "atk_savings": atk_tips,
            "def_savings": def_tips,
        })

    radar.sort(key=lambda r: (not r["boss"], r["current_loss"] is None, -(r["current_loss"] or 0)))
    return radar[:top_n]


def solve_scarlet_region(region: ScarletRegion, state: ScarletState | None = None, *, seconds=1.5, width=160):
    """Budgeted local-horizon beam search over a Chronicle of Scarlet campaign region."""
    deadline = perf_counter() + seconds
    start_state = state if state is not None else region.initial
    root = _SearchNode(start_state)
    if region.is_goal(start_state):
        return root, []

    frontier = [root]
    best_goal = None
    seen = {}

    def key_of(s: ScarletState):
        return (
            s.at, s.done, s.keys, s.blood_points, s.cooldowns,
            s.buff_atk, s.buff_shield, s.buff_pierce, s.buff_nuke,
        )

    def value_of(s: ScarletState):
        return s.hp + int(0.85 * s.blood_pool) + 25 * s.base_attack + 25 * s.base_defense + 40 * s.done.bit_count()

    seen[key_of(start_state)] = start_state.hp + start_state.blood_pool

    while frontier and perf_counter() < deadline:
        nxt_layer = []
        for node in frontier:
            if perf_counter() >= deadline:
                break
            st = node.state
            contacts = region.reach(st)

            # 1. Map events
            for idx in contacts:
                nxt = region.resolve_event(st, idx)
                if nxt is None:
                    continue
                child = _SearchNode(nxt, node, ("event", idx))
                if region.is_goal(nxt):
                    if best_goal is None or (nxt.hp + nxt.blood_pool) > (best_goal.state.hp + best_goal.state.blood_pool):
                        best_goal = child
                    continue
                k = key_of(nxt)
                tot = nxt.hp + nxt.blood_pool
                if tot > seen.get(k, -1):
                    seen[k] = tot
                    nxt_layer.append(child)

            # 2. Blood pool (R): draw to max_hp when injured
            if st.blood_pool > 0 and st.hp < st.max_hp:
                nxt = region.resolve_blood_pool(st)
                if nxt is not None:
                    k = key_of(nxt)
                    tot = nxt.hp + nxt.blood_pool
                    if tot > seen.get(k, -1):
                        seen[k] = tot
                        nxt_layer.append(_SearchNode(nxt, node, ("blood_pool", nxt.hp - st.hp)))

            # 3. Active Q/W/E skills
            for s_idx in range(len(region.skills)):
                nxt = region.resolve_skill(st, s_idx)
                if nxt is None:
                    continue
                k = key_of(nxt)
                tot = nxt.hp + nxt.blood_pool
                if tot > seen.get(k, -1):
                    seen[k] = tot
                    nxt_layer.append(_SearchNode(nxt, node, ("skill", s_idx)))

            # 4. Blood point surge (F)
            if st.blood_points > 0 and st.buff_atk == 0:
                nxt = region.resolve_blood_point_boost(st)
                if nxt is not None:
                    k = key_of(nxt)
                    tot = nxt.hp + nxt.blood_pool
                    if tot > seen.get(k, -1):
                        seen[k] = tot
                        nxt_layer.append(_SearchNode(nxt, node, ("blood_point", 1)))

        nxt_layer.sort(key=lambda n: value_of(n.state), reverse=True)
        frontier = nxt_layer[:width]

    if best_goal is None:
        return None, []
    actions = []
    cur = best_goal
    while cur.parent is not None:
        actions.append((cur.action, cur.state))
        cur = cur.parent
    actions.reverse()
    return best_goal, actions


def advise_scarlet_live(region: ScarletRegion, state: ScarletState | None = None, *, seconds=1.5, width=160, lookahead=6):
    """Produce live advisory JSON for Chronicle of Scarlet companion overlay."""
    t0 = perf_counter()
    st = state if state is not None else region.initial
    eff_atk, eff_def = st.effective_stats(region.mods)
    radar = compute_scarlet_radar(region, st)
    sol, trace = solve_scarlet_region(region, st, seconds=seconds, width=width)

    steps = []
    if sol is not None:
        prev_hp = st.hp
        for act, after in trace[:lookahead]:
            kind = act[0]
            if kind == "event":
                ev = region.events[act[1]]
                label = f"{ev.kind}: {ev.name} @({','.join(map(str, ev.at))})"
            elif kind == "skill":
                sk = region.skills[act[1]]
                label = f"施放技能 [{sk.slot}] {sk.name}"
            elif kind == "blood_pool":
                label = f"按 R 抽取血池 (+{act[1]} HP)"
            else:
                label = "按 F 消耗 1 血点爆发 (+4 攻)"
            steps.append({
                "action": list(act),
                "label": label,
                "hp_delta": after.hp - prev_hp,
                "hp_after": after.hp,
                "blood_pool_after": after.blood_pool,
            })
            prev_hp = after.hp

    warnings = []
    if st.blood_pool > 0 and st.hp < st.max_hp * 0.4:
        warnings.append({"code": "suggest_blood_pool", "message": f"当前血量偏低 ({st.hp}/{st.max_hp})，血池尚余 {st.blood_pool}，建议按 R 补血"})
    if sol is None:
        warnings.append({"code": "region_unsolved", "message": "当前预算内未找到本区域通关路线，请检查天赋/装备或使用 A 键撤回"})

    return {
        "region": region.name,
        "status": "solved" if sol is not None else "partial",
        "elapsed_ms": round((perf_counter() - t0) * 1000.0, 2),
        "hero": {
            "at": list(st.at),
            "hp": st.hp,
            "max_hp": st.max_hp,
            "effective_atk": eff_atk,
            "effective_def": eff_def,
            "blood_pool": st.blood_pool,
            "blood_points": st.blood_points,
            "cooldowns": list(st.cooldowns),
            "keys": list(st.keys),
        },
        "projected_final_hp": sol.state.hp if sol is not None else None,
        "projected_blood_pool": sol.state.blood_pool if sol is not None else None,
        "recommended_steps": steps,
        "radar": radar,
        "warnings": warnings,
    }

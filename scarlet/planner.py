"""Local-horizon & Challenge Mode solver, weapon/skill optimizer, radar & Replay Oracle for Chronicle of Scarlet."""
from dataclasses import dataclass, replace
from time import perf_counter

from .mechanics import ScarletEnemy, ScarletRegion, ScarletState


@dataclass(frozen=True)
class _SearchNode:
    state: ScarletState
    parent: "_SearchNode | None" = None
    action: tuple | None = None


def best_skill_plan_for_enemy(region: ScarletRegion, state: ScarletState, enemy: ScarletEnemy, *, sniped: bool = False):
    """Compare no-skill vs. single/combined Q/W/E skill & F blood-point usage (with optimal weapon swap)."""
    def eval_loss(st: ScarletState):
        if region.weapons:
            best_w, best_l = None, None
            for wi, w in enumerate(region.weapons):
                l = region.battle_loss(enemy, st, weapon_override=w, sniped=sniped)
                if l is not None and (best_l is None or l < best_l):
                    best_l, best_w = l, w.name
            return best_l, best_w
        return region.battle_loss(enemy, st, sniped=sniped), None

    base_loss, base_weapon = eval_loss(state)
    plans = [{
        "combo": "无技能",
        "weapon": base_weapon,
        "actions": [],
        "loss": base_loss,
        "hp_saved": 0,
        "mp_spent": 0,
        "blood_points_spent": 0,
    }]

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
        loss, w_name = eval_loss(cur)
        if loss is None:
            continue
        saved = (10**9 if base_loss is None else max(0, base_loss - loss))
        plans.append({
            "combo": " + ".join(labels),
            "weapon": w_name,
            "actions": acts,
            "loss": loss,
            "hp_saved": saved,
            "mp_spent": state.mp - cur.mp,
            "blood_points_spent": state.blood_points - cur.blood_points,
        })

    if state.blood_points > 0:
        boosted = region.resolve_blood_point_boost(state)
        if boosted is not None:
            loss, w_name = eval_loss(boosted)
            if loss is not None:
                saved = (10**9 if base_loss is None else max(0, base_loss - loss))
                plans.append({
                    "combo": "F:血点爆发",
                    "weapon": w_name,
                    "actions": [("blood_point", 1)],
                    "loss": loss,
                    "hp_saved": saved,
                    "mp_spent": 0,
                    "blood_points_spent": 1,
                })

    plans.sort(key=lambda p: (
        p["loss"] is None,
        p["loss"] if p["loss"] is not None else 10**9,
        p["mp_spent"] + p["blood_points_spent"] * 2,
    ))
    return plans


def compute_scarlet_radar(region: ScarletRegion, state: ScarletState, *, deltas=(2, 4, 6), top_n=6):
    """Rank reachable enemies by ATK/DEF breakpoints AND best weapon + Q/W/E skill combo savings."""
    contacts, _, _ = region.reach(state)
    radar = []
    for idx in contacts:
        ev = region.events[idx]
        if ev.kind != "monster":
            continue
        enemy: ScarletEnemy = ev.value
        sniped = bool(state.sniped_monsters & (1 << idx))
        skill_plans = best_skill_plan_for_enemy(region, state, enemy, sniped=sniped)
        no_skill = next(p for p in skill_plans if p["combo"] == "无技能")
        base_loss = no_skill["loss"]
        best_skill = skill_plans[0]

        atk_tips = {}
        def_tips = {}
        best_stat_save = 0
        stat_tip = "无伤" if base_loss == 0 else "暂无近期临界点"
        best_w = next((w for w in region.weapons if w.name == no_skill["weapon"]), None)
        for d in deltas:
            atk_loss = region.battle_loss(
                enemy, replace(state, base_attack=state.base_attack + d),
                weapon_override=best_w, sniped=sniped,
            )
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
            def_loss = region.battle_loss(
                enemy, replace(state, base_defense=state.base_defense + d),
                weapon_override=best_w, sniped=sniped,
            )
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
            "recommended_weapon": best_skill["weapon"],
            "best_skill_combo": best_skill["combo"],
            "best_skill_loss": best_skill["loss"],
            "stat_tip": stat_tip,
            "atk_savings": atk_tips,
            "def_savings": def_tips,
        })

    radar.sort(key=lambda r: (not r["boss"], r["current_loss"] is None, -(r["current_loss"] or 0)))
    return radar[:top_n]


def verify_scarlet_actions(region: ScarletRegion, actions, initial: ScarletState | None = None):
    """Independent Replay Oracle verifying every event, weapon swap, map skill, battle skill & blood pool step."""
    state = initial if initial is not None else region.initial
    lowest_hp = state.hp
    for step, act in enumerate(actions, 1):
        kind = act[0]
        if kind == "event":
            idx = act[1]
            weapon_idx = act[2] if len(act) > 2 else None
            contacts, _, _ = region.reach(state)
            if idx not in contacts:
                raise ValueError((step, "unreachable_event", idx))
            hazard_cost = contacts[idx][0]
            nxt, _ = region.resolve_event(state, idx, walk_hazard_cost=hazard_cost, weapon_idx=weapon_idx)
        elif kind == "map_skill":
            ms_idx, target_idx = act[1], act[2]
            ms = region.map_skills[ms_idx]
            contacts, adj_walls, adj_hazards = region.reach(state)
            if ms.kind == "wall_break":
                if target_idx not in adj_walls:
                    raise ValueError((step, "unreachable_wall", target_idx))
                hcost, origin, _ = adj_walls[target_idx]
            elif ms.kind == "disarm_hazard":
                if target_idx not in adj_hazards:
                    raise ValueError((step, "unreachable_hazard", target_idx))
                hcost, origin, _ = adj_hazards[target_idx]
            elif ms.kind == "snipe":
                if target_idx not in contacts:
                    raise ValueError((step, "unreachable_snipe_target", target_idx))
                hcost, origin, _ = contacts[target_idx]
            else:
                raise ValueError((step, "unknown_map_skill_kind", ms.kind))
            nxt = region.resolve_map_skill(state, ms_idx, target_idx, walk_hazard_cost=hcost, origin=origin)
        elif kind == "skill":
            nxt = region.resolve_skill(state, act[1])
        elif kind == "blood_pool":
            nxt = region.resolve_blood_pool(state)
        elif kind == "blood_point":
            nxt = region.resolve_blood_point_boost(state)
        else:
            raise ValueError((step, "unknown_action", act))
        if nxt is None or nxt.hp <= 0:
            raise ValueError((step, "illegal_action", act))
        state = nxt
        lowest_hp = min(lowest_hp, state.hp)
    if not region.is_goal(state):
        raise ValueError("incomplete_scarlet_route")
    return state, lowest_hp


def solve_scarlet_region(
    region: ScarletRegion,
    state: ScarletState | None = None,
    *,
    seconds=2.0,
    width=180,
    score_mode="max_hp",  # "max_hp" or "min_steps"
):
    """Budgeted beam search with weapon auto-selection, map skills & resource dominance pruning."""
    deadline = perf_counter() + seconds
    start_state = state if state is not None else region.initial
    root = _SearchNode(start_state)
    if region.is_goal(start_state):
        return root, []

    frontier = [root]
    best_goal = None
    best_goal_steps = 10**9
    # Dominance map: key -> best (hp + blood_pool, mp)
    seen: dict[tuple, tuple[int, int]] = {}

    def key_of(s: ScarletState):
        return (
            s.at, s.done, s.broken_walls, s.cleared_hazards, s.sniped_monsters,
            s.keys, s.blood_points, s.cooldowns,
            s.buff_atk, s.buff_shield, s.buff_pierce, s.buff_nuke,
        )

    def dominated(k, s: ScarletState) -> bool:
        tot_hp = s.hp + s.blood_pool
        prev = seen.get(k)
        if prev is not None and prev[0] >= tot_hp and prev[1] >= s.mp:
            return True
        if prev is None or (tot_hp > prev[0] and s.mp >= prev[1]) or (tot_hp >= prev[0] and s.mp > prev[1]):
            seen[k] = (tot_hp, s.mp)
        return False

    def value_of(s: ScarletState):
        return (
            s.hp
            + int(0.85 * s.blood_pool)
            + 20 * s.mp
            + 25 * s.base_attack
            + 25 * s.base_defense
            + 12 * s.base_shield
            + 15 * s.speed
            + 45 * s.done.bit_count()
            + 30 * s.broken_walls.bit_count()
            + 30 * s.cleared_hazards.bit_count()
        )

    seen[key_of(start_state)] = (start_state.hp + start_state.blood_pool, start_state.mp)
    depth = 0

    while frontier and perf_counter() < deadline:
        depth += 1
        nxt_layer = []
        for node in frontier:
            if perf_counter() >= deadline:
                break
            st = node.state
            contacts, adj_walls, adj_hazards = region.reach(st)

            # 1. Map events (with automatic best-weapon selection per monster fight!)
            for idx, (hcost, _origin, _dir) in contacts.items():
                nxt, chosen_w = region.resolve_event(st, idx, walk_hazard_cost=hcost)
                if nxt is None:
                    continue
                act = ("event", idx, chosen_w) if chosen_w is not None else ("event", idx)
                child = _SearchNode(nxt, node, act)
                if region.is_goal(nxt):
                    if score_mode == "min_steps":
                        better = (
                            best_goal is None
                            or depth < best_goal_steps
                            or (depth == best_goal_steps and (nxt.hp + nxt.blood_pool) > (best_goal.state.hp + best_goal.state.blood_pool))
                        )
                    else:
                        better = (
                            best_goal is None
                            or (nxt.hp + nxt.blood_pool) > (best_goal.state.hp + best_goal.state.blood_pool)
                        )
                    if better:
                        best_goal = child
                        best_goal_steps = depth
                    continue
                k = key_of(nxt)
                if not dominated(k, nxt):
                    nxt_layer.append(child)

            # 2. Overworld Map Skills (pruned to actual adjacent walls / hazards / monsters!)
            for ms_idx, ms in enumerate(region.map_skills):
                if st.mp < ms.mp_cost or st.blood_points < ms.blood_point_cost:
                    continue
                if ms.kind == "wall_break":
                    for w_idx, (hcost, origin, _dir) in adj_walls.items():
                        nxt = region.resolve_map_skill(st, ms_idx, w_idx, walk_hazard_cost=hcost, origin=origin)
                        if nxt is not None and not dominated(key_of(nxt), nxt):
                            nxt_layer.append(_SearchNode(nxt, node, ("map_skill", ms_idx, w_idx)))
                elif ms.kind == "disarm_hazard":
                    for h_idx, (hcost, origin, _dir) in adj_hazards.items():
                        nxt = region.resolve_map_skill(st, ms_idx, h_idx, walk_hazard_cost=hcost, origin=origin)
                        if nxt is not None and not dominated(key_of(nxt), nxt):
                            nxt_layer.append(_SearchNode(nxt, node, ("map_skill", ms_idx, h_idx)))
                elif ms.kind == "snipe":
                    for idx, (hcost, origin, _dir) in contacts.items():
                        if region.events[idx].kind != "monster":
                            continue
                        nxt = region.resolve_map_skill(st, ms_idx, idx, walk_hazard_cost=hcost, origin=origin)
                        if nxt is not None and not dominated(key_of(nxt), nxt):
                            nxt_layer.append(_SearchNode(nxt, node, ("map_skill", ms_idx, idx)))

            # 3. Blood pool (R)
            if st.blood_pool > 0 and st.hp < st.max_hp:
                nxt = region.resolve_blood_pool(st)
                if nxt is not None and not dominated(key_of(nxt), nxt):
                    nxt_layer.append(_SearchNode(nxt, node, ("blood_pool", nxt.hp - st.hp)))

            # 4. Active Q/W/E battle skills
            for s_idx in range(len(region.skills)):
                nxt = region.resolve_skill(st, s_idx)
                if nxt is not None and not dominated(key_of(nxt), nxt):
                    nxt_layer.append(_SearchNode(nxt, node, ("skill", s_idx)))

            # 5. Blood point surge (F)
            if st.blood_points > 0 and st.buff_atk == 0:
                nxt = region.resolve_blood_point_boost(st)
                if nxt is not None and not dominated(key_of(nxt), nxt):
                    nxt_layer.append(_SearchNode(nxt, node, ("blood_point", 1)))

        nxt_layer.sort(key=lambda n: value_of(n.state), reverse=True)
        frontier = nxt_layer[:width]

    if best_goal is None:
        return None, []
    trace = []
    cur = best_goal
    while cur.parent is not None:
        trace.append((cur.action, cur.state))
        cur = cur.parent
    trace.reverse()
    return best_goal, trace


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
                w_note = ""
                if len(act) > 2 and act[2] is not None and act[2] < len(region.weapons):
                    w_note = f" [切武器:{region.weapons[act[2]].name}]"
                label = f"{ev.kind}: {ev.name}{w_note} @({','.join(map(str, ev.at))})"
            elif kind == "map_skill":
                ms = region.map_skills[act[1]]
                label = f"地图技能 [{ms.character}:{ms.name}] -> #{act[2]}"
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
                "mp_after": after.mp,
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
        "character": region.character,
        "status": "solved" if sol is not None else "partial",
        "elapsed_ms": round((perf_counter() - t0) * 1000.0, 2),
        "hero": {
            "at": list(st.at),
            "hp": st.hp,
            "max_hp": st.max_hp,
            "mp": st.mp,
            "max_mp": st.max_mp,
            "effective_atk": eff_atk,
            "effective_def": eff_def,
            "shield": st.base_shield + region.mods.shield_flat,
            "speed": st.speed + region.mods.speed_flat,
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

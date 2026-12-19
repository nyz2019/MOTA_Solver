"""General-purpose local exact subproblem polish, cross-milestone LNS, and scarce-tool optimizers.

All mechanisms here are tower-agnostic and operate strictly through StaticTowerIR
transitions (`resolve`, `resolve_bomb`, `resolve_wand`, `resolve_tool`, `reach_with_costs`,
`state_contacts`) without any oracle or tower-specific branching.
"""

from __future__ import annotations

from time import perf_counter

from .s2_accel import s2_lns_window_specs


# At most 2 empirical constants per mechanism:
_EXACT_MAX_WINDOW_EVENTS = 14
_EXACT_LAYER_CAP = 192
_S2_LNS_WIDTH_CAP = 20
_S2_LNS_WIN_SEC = 0.45
_NEAR_ACCEPT_RATIO = 0.70
_CROSS_MILESTONE_STEP_BACK = 10


def _wand_score_unit(tower) -> float:
    """Return effective per-wand score weight for local window comparison."""
    w_heal = getattr(tower, "wand_heal", 0)
    if w_heal <= 0:
        return 0.0
    win_bonus = getattr(tower, "win_wand_bonus", 0)
    if win_bonus > w_heal:
        return float(win_bonus)
    return float(w_heal)


def _node_better(tower, analysis, cand_state, ref_state) -> bool:
    """Return True if cand_state strictly improves upon ref_state for local polish."""
    s2_sp = bool(getattr(analysis, "uses_s2_spatial", False))
    s2_hat = bool(s2_sp and getattr(tower, "uses_hatred_state", False))
    w_unit = _wand_score_unit(tower)
    cand_score = cand_state.hp + getattr(cand_state, "wands", 0) * w_unit
    ref_score = ref_state.hp + getattr(ref_state, "wands", 0) * w_unit
    if cand_score > ref_score:
        return True
    if s2_hat and cand_score >= ref_score:
        return getattr(cand_state, "hatred", 0) < getattr(ref_state, "hatred", 0)
    return False


def _reach_costs(tower, done, start):
    if hasattr(tower, "reach_with_costs"):
        return tower.reach_with_costs(done, start)
    contacts, parents = tower.reach(done, start)
    return contacts, parents, {c: 0 for c in parents}


def _resolve_ev(tower, st, ev_idx, origin, wloss=0, c_idx=None, arr_sn=None):
    if wloss or c_idx is not None or arr_sn is not None:
        return tower.resolve(st, ev_idx, origin, walk_loss=wloss, choice_idx=c_idx, snipe_pos=arr_sn)
    return tower.resolve(st, ev_idx, origin)


def _try_lazy_wand_resolve(tower, cur_node, ev_idx, origin, wloss, c_idx, arr_sn, Node, battle_loss_fn):
    """Resolve an event, inserting minimum required wand heals on death if available."""
    st = cur_node.state
    nxt = (
        _resolve_ev(tower, st, ev_idx, origin, wloss, c_idx, arr_sn)
        if st.hp > wloss
        else None
    )
    if nxt is not None:
        return cur_node, nxt
    wand_heal = getattr(tower, "wand_heal", 0)
    if wand_heal <= 0 or getattr(st, "wands", 0) <= 0:
        return cur_node, None
    e_obj = tower.events[ev_idx]
    if e_obj.kind == "monster":
        m_val = tower.effective_enemy(ev_idx, st.done) if getattr(tower, "enemy_mutations", None) else e_obj.value
        loss = battle_loss_fn(
            tower, m_val, st.attack, st.defense, st.ward,
            max(st.hp - wloss, 1), getattr(st, "hatred", 0),
        )
        need_hp = (wloss + loss) if loss is not None else None
    else:
        need_hp = wloss
    if need_hp is None or st.hp > need_hp:
        return cur_node, None
    k = (need_hp + 1 - st.hp + wand_heal - 1) // wand_heal
    if not (1 <= k <= st.wands):
        return cur_node, None
    ws = tower.resolve_wand(st, k)
    if ws is None:
        return cur_node, None
    w_node = Node(ws, cur_node, ("use_wand", k))
    if getattr(tower, "uses_dynamic_walk", False):
        it2 = tower.state_contacts(ws, need_moves=False).get(ev_idx)
        if it2 is None:
            return cur_node, None
        origin, wloss, arr_sn = it2
    nxt2 = _resolve_ev(tower, ws, ev_idx, origin, wloss, c_idx, arr_sn)
    return w_node, nxt2


def exact_window_reorder(
    tower,
    analysis,
    start_state,
    target_done: int,
    target_comp: int,
    *,
    deadline: float,
    max_states: int = _EXACT_LAYER_CAP,
    max_window_events: int = _EXACT_MAX_WINDOW_EVENTS,
):
    """Exact dominance-pruned layer DP over a local event window.

    Explores all reachable orderings of `delta_done = target_done & ~start_state.done`
    (including battle choices, bomb vs fight, and minimal lazy wand heals), pruning
    dominated states per exact resource signature and capping layer width by `max_states`.
    """
    from .static_solver import Node, _tower_battle_loss

    delta_done = target_done & ~start_state.done
    n_delta = delta_done.bit_count()
    if n_delta <= 1 or n_delta > max_window_events or perf_counter() >= deadline:
        return None
    if getattr(tower, "uses_tool_state", False) or getattr(analysis, "has_shops", False):
        return None

    uses_dyn_walk = bool(getattr(tower, "uses_dynamic_walk", False))
    s2_sp = bool(getattr(analysis, "uses_s2_spatial", False))
    uses_hat = bool(s2_sp and getattr(tower, "uses_hatred_state", False))
    has_haz = bool(s2_sp and (getattr(tower, "has_any_hazards", False) or getattr(tower, "cell_hazards", None)))
    battle_choices = getattr(tower, "battle_choices", None) or {}
    bombable_mask = getattr(tower, "bombable_mask", 0)
    w_unit = _wand_score_unit(tower)
    events = tower.events

    def _state_rank(st):
        score = st.hp + getattr(st, "wands", 0) * w_unit
        if uses_hat:
            return (score, -getattr(st, "hatred", 0))
        return (score, 0)

    def _comp_id(st):
        if has_haz:
            return analysis.zero_hazard_reach(st.done, st.at, getattr(st, "snipe_pos", ()))[0]
        _, c_id = analysis.neighborhood(st.done, st.at)
        return c_id

    def _dom_key(st):
        return (
            st.done,
            _comp_id(st),
            st.attack,
            st.defense,
            st.ward,
            st.keys,
            getattr(st, "bombs", 0),
            getattr(st, "equips", ()),
            getattr(st, "hatred", 0) if uses_hat else 0,
        )

    layer = { _dom_key(start_state): Node(start_state) }

    for _step in range(n_delta):
        if not layer or perf_counter() >= deadline:
            return None
        next_layer = {}
        nodes_list = list(layer.values())
        if len(nodes_list) > max_states:
            nodes_list.sort(key=lambda n: _state_rank(n.state), reverse=True)
            nodes_list = nodes_list[:max_states]

        for cur in nodes_list:
            if perf_counter() >= deadline:
                return None
            st = cur.state
            rem_mask = delta_done & ~st.done
            if not rem_mask:
                continue
            if uses_dyn_walk:
                dyn_sc = tower.state_contacts(st, need_moves=False)
                contacts, dist = None, None
            else:
                dyn_sc = None
                contacts, _, dist = _reach_costs(tower, st.done, st.at)

            # Iterate only over reachable events inside rem_mask
            avail = dyn_sc.items() if uses_dyn_walk else contacts.items()
            for ev_idx, info in avail:
                if not (rem_mask & (1 << ev_idx)):
                    continue
                if uses_dyn_walk:
                    origin, wloss, arr_sn = info
                else:
                    origin, _ = info
                    wloss, arr_sn = dist[origin], None

                # Option 1: battle choices or normal resolve
                choices = battle_choices.get(ev_idx)
                if choices:
                    for c_idx in range(len(choices)):
                        p_node, nxt = _try_lazy_wand_resolve(
                            tower, cur, ev_idx, origin, wloss, c_idx, arr_sn, Node, _tower_battle_loss
                        )
                        if nxt is not None:
                            k = _dom_key(nxt)
                            prev_n = next_layer.get(k)
                            if prev_n is None or _state_rank(nxt) > _state_rank(prev_n.state):
                                next_layer[k] = Node(nxt, p_node, ("battle_choice", ev_idx, c_idx))
                else:
                    p_node, nxt = _try_lazy_wand_resolve(
                        tower, cur, ev_idx, origin, wloss, None, arr_sn, Node, _tower_battle_loss
                    )
                    if nxt is not None:
                        k = _dom_key(nxt)
                        prev_n = next_layer.get(k)
                        if prev_n is None or _state_rank(nxt) > _state_rank(prev_n.state):
                            next_layer[k] = Node(nxt, p_node, ev_idx)

                # Option 2: bomb monster if hero holds a bomb and monster is bombable
                b_spec = getattr(tower, "bomb_spec", None)
                if (
                    getattr(st, "bombs", 0) > 0
                    and (b_spec is None or b_spec.scope != "ADJ_4")
                    and events[ev_idx].kind == "monster"
                    and (bombable_mask & (1 << ev_idx))
                    and st.hp > wloss
                ):
                    bnxt = tower.resolve_bomb(st, ev_idx, origin, walk_loss=wloss, snipe_pos=arr_sn)
                    if bnxt is not None:
                        k = _dom_key(bnxt)
                        prev_n = next_layer.get(k)
                        if prev_n is None or _state_rank(bnxt) > _state_rank(prev_n.state):
                            next_layer[k] = Node(bnxt, cur, ("bomb", ev_idx))

        layer = next_layer

    best_end = None
    best_rank = None
    for cand in layer.values():
        st = cand.state
        if st.done != target_done:
            continue
        if not has_haz:
            _, c_id = analysis.neighborhood(st.done, st.at)
            if c_id != target_comp:
                continue
        rk = _state_rank(st)
        if best_rank is None or rk > best_rank:
            best_rank = rk
            best_end = cand
    return best_end


def _build_window_pairs(chain, tower, analysis, win_size: int, stride: int):
    """Build (i, j) chain window pairs for sliding-window LNS."""
    s2_sp = bool(getattr(analysis, "uses_s2_spatial", False))
    if s2_sp and getattr(analysis, "scale_mask", 0):
        return s2_lns_window_specs(chain, tower, analysis, win_size=win_size, stride=stride)
    work_indices = [
        k for k in range(1, len(chain))
        if chain[k].event != analysis.boss_index
        and (
            chain[k].state.hp < chain[k - 1].state.hp
            or (isinstance(chain[k].event, int) and tower.events[chain[k].event].kind == "door")
            or (
                isinstance(chain[k].event, tuple)
                and chain[k].event[0] in (
                    "bomb",
                    "bomb_adj4",
                    "break",
                    "fly",
                    "jump",
                    "open_floor_doors",
                    "battle_choice",
                    "use_wand",
                    "use_tool",
                )
            )
        )
    ]
    if len(work_indices) <= 2:
        return []
    end_limit = len(chain) - (1 if chain[-1].event == analysis.boss_index else 0)
    win_pairs = []
    for start_w in range(0, len(work_indices), stride):
        end_w = min(start_w + win_size - 1, len(work_indices) - 1)
        if end_w - start_w < 3:
            continue
        i = work_indices[start_w] - 1
        j = (
            work_indices[end_w + 1] - 1
            if end_w + 1 < len(work_indices)
            else end_limit - 1
        )
        if j > i + 1:
            win_pairs.append((i, j))
    return win_pairs


def windowed_exact_polish(
    tower,
    analysis,
    route_node,
    deadline: float,
    *,
    width: int = 400,
    enable_macros: bool = False,
    diagnostics=None,
    priority_fn=None,
):
    """Multi-round sliding-window polish combining exact local DP and adaptive-width beam LNS."""
    from .static_solver import (
        Node,
        DynamicHeuristic,
        _chain_nodes,
        _splice_window,
        bucketed_beam_search,
    )

    best = route_node
    priority = (
        priority_fn
        if priority_fn is not None
        else DynamicHeuristic(analysis, gamma=1.4, key_scale=1.5, dyn_sort=True)
    )
    s2_sp = bool(getattr(analysis, "uses_s2_spatial", False))
    s2_dyn = bool(s2_sp and getattr(tower, "uses_dynamic_walk", False))
    s2_hat = bool(s2_sp and getattr(tower, "uses_hatred_state", False))

    # Only cap width/per-window time for dynamic-walk S2 (slow per-state Dijkstra);
    # non-dynamic S2 and S1 use full width and full window configs.
    if s2_dyn:
        eff_width = min(width, _S2_LNS_WIDTH_CAP)
        window_configs = ((10, 4), (16, 6))
    else:
        eff_width = width
        window_configs = ((14, 5), (22, 7), (30, 10))

    # Pass 1: Compact exact DP windows first for fast provably-optimal local reordering
    if perf_counter() < deadline and not getattr(analysis, "has_shops", False):
        exact_dl = min(deadline, perf_counter() + min(0.6, max(0.20, (deadline - perf_counter()) * 0.20)))
        while perf_counter() < exact_dl:
            improved_exact = False
            chain = _chain_nodes(best)
            exact_pairs = _build_window_pairs(chain, tower, analysis, win_size=10, stride=4)
            for i, j in exact_pairs:
                if perf_counter() >= exact_dl:
                    break
                window_mask = chain[j].state.done & ~chain[i].state.done
                if window_mask.bit_count() > _EXACT_MAX_WINDOW_EVENTS or not window_mask:
                    continue
                _, target_comp = analysis.neighborhood(chain[j].state.done, chain[j].state.at)
                per_win_dl = min(exact_dl, perf_counter() + 0.12)
                new_end = exact_window_reorder(
                    tower, analysis, chain[i].state, chain[j].state.done, target_comp,
                    deadline=per_win_dl,
                )
                if new_end is not None and _node_better(tower, analysis, new_end.state, chain[j].state):
                    spliced = _splice_window(tower, analysis, chain, i, j, new_end)
                    if spliced is not None and (
                        spliced.state.hp > best.state.hp
                        or (
                            s2_hat
                            and spliced.state.hp >= best.state.hp
                            and getattr(spliced.state, "hatred", 0) < getattr(best.state, "hatred", 0)
                        )
                    ):
                        best = spliced
                        improved_exact = True
                        break
            if not improved_exact:
                break

    # Pass 2: Multi-round adaptive-width sliding-window beam LNS
    while perf_counter() < deadline:
        improved_pass = False
        for win_size, stride in window_configs:
            chain = _chain_nodes(best)
            win_pairs = _build_window_pairs(chain, tower, analysis, win_size=win_size, stride=stride)
            for i, j in win_pairs:
                if perf_counter() >= deadline:
                    break
                window_mask = chain[j].state.done & ~chain[i].state.done
                if not window_mask:
                    continue
                _, target_comp = analysis.neighborhood(chain[j].state.done, chain[j].state.at)
                window_doors = {
                    d for d in analysis.door_indices if window_mask & (1 << d)
                }
                win_deadline = (
                    min(deadline, perf_counter() + _S2_LNS_WIN_SEC)
                    if s2_dyn
                    else deadline
                )
                new_end, _, _ = bucketed_beam_search(
                    tower,
                    analysis,
                    eff_width,
                    window_doors,
                    priority,
                    start_node=Node(chain[i].state),
                    deadline=win_deadline,
                    allowed_event_mask=window_mask,
                    target_done=chain[j].state.done,
                    target_comp=target_comp,
                    enable_macros=enable_macros,
                    lazy_hp=False,
                    diagnostics=diagnostics,
                )
                if new_end is not None and _node_better(tower, analysis, new_end.state, chain[j].state):
                    spliced = _splice_window(tower, analysis, chain, i, j, new_end)
                    if spliced is not None and (
                        spliced.state.hp > best.state.hp
                        or (
                            s2_hat
                            and spliced.state.hp >= best.state.hp
                            and getattr(spliced.state, "hatred", 0) < getattr(best.state, "hatred", 0)
                        )
                    ):
                        best = spliced
                        improved_pass = True
                        break
            if improved_pass or perf_counter() >= deadline:
                break
        if not improved_pass:
            break
    return best


def battle_choice_polish(tower, analysis, route_node, deadline: float):
    """Fast invariant-done coordinate descent over battle_choice selections (ATK/DEF/etc.)."""
    from .static_solver import Node, _chain_nodes, _tower_battle_loss

    battle_choices = getattr(tower, "battle_choices", None)
    if not battle_choices or getattr(tower, "uses_dynamic_walk", False) or perf_counter() >= deadline:
        return route_node

    chain = _chain_nodes(route_node)
    has_choice_step = any(
        isinstance(n.event, tuple) and n.event[0] == "battle_choice"
        for n in chain[1:]
    )
    if not has_choice_step:
        return route_node

    # Precompute invariant (ev, origin, wloss) for every non-wand step
    steps = []
    for k in range(1, len(chain)):
        ev = chain[k].event
        if isinstance(ev, tuple) and ev[0] == "use_wand":
            continue
        if isinstance(ev, tuple) and ev[0] in (
            "use_tool",
            "shop",
            "bomb_adj4",
            "break",
            "fly",
            "jump",
            "open_floor_doors",
        ):
            return route_node
        prev = chain[k - 1].state
        contacts, _, dist = _reach_costs(tower, prev.done, prev.at)
        ev_idx = ev[1] if isinstance(ev, tuple) else ev
        item = contacts.get(ev_idx)
        if item is None:
            return route_node
        origin, _ = item
        steps.append((ev, origin, dist[origin]))

    init_state = chain[0].state
    wand_heal = getattr(tower, "wand_heal", 0)

    def _eval_fast(step_list):
        st = init_state
        for ev, origin, wloss in step_list:
            if isinstance(ev, tuple) and ev[0] == "bomb":
                if st.hp <= wloss and wand_heal > 0 and getattr(st, "wands", 0) > 0:
                    kk = (wloss + 1 - st.hp + wand_heal - 1) // wand_heal
                    if 1 <= kk <= st.wands:
                        st = tower.resolve_wand(st, kk)
                        if st is None:
                            return None
                nxt = tower.resolve_bomb(st, ev[1], origin, walk_loss=wloss)
            else:
                if isinstance(ev, tuple) and ev[0] == "battle_choice":
                    _, ev_idx, c_idx = ev
                else:
                    ev_idx, c_idx = ev, None
                nxt = _resolve_ev(tower, st, ev_idx, origin, wloss, c_idx) if st.hp > wloss else None
                if nxt is None and wand_heal > 0 and getattr(st, "wands", 0) > 0:
                    e_obj = tower.events[ev_idx]
                    if e_obj.kind == "monster":
                        m_val = tower.effective_enemy(ev_idx, st.done) if getattr(tower, "enemy_mutations", None) else e_obj.value
                        loss = _tower_battle_loss(
                            tower, m_val, st.attack, st.defense, st.ward,
                            max(st.hp - wloss, 1), getattr(st, "hatred", 0),
                        )
                        need = (wloss + loss) if loss is not None else None
                    else:
                        need = wloss
                    if need is not None and st.hp <= need:
                        kk = (need + 1 - st.hp + wand_heal - 1) // wand_heal
                        if 1 <= kk <= st.wands:
                            st = tower.resolve_wand(st, kk)
                            if st is None:
                                return None
                            nxt = _resolve_ev(tower, st, ev_idx, origin, wloss, c_idx)
            if nxt is None:
                return None
            st = nxt
        return st

    def _materialize(step_list):
        cur = Node(init_state)
        for ev, origin, wloss in step_list:
            st = cur.state
            if isinstance(ev, tuple) and ev[0] == "bomb":
                if st.hp <= wloss and wand_heal > 0 and getattr(st, "wands", 0) > 0:
                    kk = (wloss + 1 - st.hp + wand_heal - 1) // wand_heal
                    if 1 <= kk <= st.wands:
                        ws = tower.resolve_wand(st, kk)
                        if ws is None:
                            return None
                        cur = Node(ws, cur, ("use_wand", kk))
                        st = ws
                nxt = tower.resolve_bomb(st, ev[1], origin, walk_loss=wloss)
                if nxt is None:
                    return None
                cur = Node(nxt, cur, ev)
            else:
                if isinstance(ev, tuple) and ev[0] == "battle_choice":
                    _, ev_idx, c_idx = ev
                else:
                    ev_idx, c_idx = ev, None
                p_node, nxt = _try_lazy_wand_resolve(
                    tower, cur, ev_idx, origin, wloss, c_idx, None, Node, _tower_battle_loss
                )
                if nxt is None:
                    return None
                cur = Node(nxt, p_node, ev)
        return cur

    cur_steps = list(steps)
    cur_st = _eval_fast(cur_steps)
    if cur_st is None:
        return route_node
    changed = False

    while perf_counter() < deadline:
        improved = False
        for idx, (ev, origin, wloss) in enumerate(cur_steps):
            if perf_counter() >= deadline:
                break
            if not (isinstance(ev, tuple) and ev[0] == "battle_choice"):
                continue
            _, ev_idx, c_idx = ev
            n_choices = len(battle_choices.get(ev_idx, ()))
            if n_choices <= 1:
                continue
            best_c = c_idx
            best_st = cur_st
            for alt_c in range(n_choices):
                if alt_c == c_idx:
                    continue
                cur_steps[idx] = (("battle_choice", ev_idx, alt_c), origin, wloss)
                st_try = _eval_fast(cur_steps)
                if st_try is not None and st_try.hp > best_st.hp:
                    best_st = st_try
                    best_c = alt_c
            cur_steps[idx] = (("battle_choice", ev_idx, best_c), origin, wloss)
            if best_c != c_idx:
                cur_st = best_st
                changed = True
                improved = True
        if not improved:
            break

    if not changed or cur_st.hp <= route_node.state.hp:
        return route_node
    rebuilt = _materialize(cur_steps)
    if rebuilt is not None and rebuilt.state.hp > route_node.state.hp:
        return rebuilt
    return route_node


def _direct_bomb_swap_polish(tower, analysis, route_node, deadline: float):
    """Try swapping each bomb use to a later higher-loss bombable monster in the route."""
    from .static_solver import Node, _chain_nodes, _tower_battle_loss

    if getattr(tower, "uses_dynamic_walk", False) or perf_counter() >= deadline:
        return route_node
    best = route_node
    bombable_mask = getattr(tower, "bombable_mask", 0)
    b_spec = getattr(tower, "bomb_spec", None)
    if not bombable_mask or (b_spec is not None and b_spec.scope == "ADJ_4"):
        return best

    while perf_counter() < deadline:
        improved = False
        chain = _chain_nodes(best)
        bomb_positions = [
            k for k in range(1, len(chain))
            if isinstance(chain[k].event, tuple) and chain[k].event[0] == "bomb"
        ]
        if not bomb_positions:
            break

        for bp in bomb_positions:
            if perf_counter() >= deadline:
                break
            old_ev = chain[bp].event[1]
            # Rank later bombable monsters by HP loss
            cands = []
            for k in range(bp + 1, len(chain)):
                ev = chain[k].event
                if isinstance(ev, int) and tower.events[ev].kind == "monster":
                    if bombable_mask & (1 << ev):
                        loss = chain[k - 1].state.hp - chain[k].state.hp
                        if loss > 0:
                            cands.append((loss, k, ev))
            cands.sort(reverse=True)
            for _loss, tk, tev in cands[:5]:
                if perf_counter() >= deadline:
                    break
                cur = chain[bp - 1]
                ok = True
                for s_idx in range(bp, len(chain)):
                    ev = chain[s_idx].event
                    if isinstance(ev, tuple) and ev[0] == "use_wand":
                        continue
                    if isinstance(ev, tuple) and ev[0] == "use_tool":
                        nxt = tower.resolve_tool(cur.state, ev[1])
                        if nxt is None:
                            ok = False
                            break
                        cur = Node(nxt, cur, ev)
                        continue
                    contacts, _, dist = _reach_costs(tower, cur.state.done, cur.state.at)
                    if s_idx == bp:
                        item = contacts.get(old_ev)
                        if item is None:
                            ok = False
                            break
                        origin, _ = item
                        cur, nxt = _try_lazy_wand_resolve(
                            tower, cur, old_ev, origin, dist[origin], None, None, Node, _tower_battle_loss
                        )
                        new_ev = old_ev
                    elif s_idx == tk:
                        item = contacts.get(tev)
                        if item is None or cur.state.hp <= dist[item[0]]:
                            ok = False
                            break
                        origin, _ = item
                        nxt = tower.resolve_bomb(cur.state, tev, origin, walk_loss=dist[origin])
                        new_ev = ("bomb", tev)
                    elif isinstance(ev, tuple) and ev[0] == "bomb":
                        item = contacts.get(ev[1])
                        if item is None or cur.state.hp <= dist[item[0]]:
                            ok = False
                            break
                        origin, _ = item
                        nxt = tower.resolve_bomb(cur.state, ev[1], origin, walk_loss=dist[origin])
                        new_ev = ev
                    elif isinstance(ev, tuple) and ev[0] == "battle_choice":
                        _, ev_idx, c_idx = ev
                        item = contacts.get(ev_idx)
                        if item is None:
                            ok = False
                            break
                        origin, _ = item
                        cur, nxt = _try_lazy_wand_resolve(
                            tower, cur, ev_idx, origin, dist[origin], c_idx, None, Node, _tower_battle_loss
                        )
                        new_ev = ev
                    elif isinstance(ev, int):
                        item = contacts.get(ev)
                        if item is None:
                            ok = False
                            break
                        origin, _ = item
                        cur, nxt = _try_lazy_wand_resolve(
                            tower, cur, ev, origin, dist[origin], None, None, Node, _tower_battle_loss
                        )
                        new_ev = ev
                    else:
                        ok = False
                        break
                    if nxt is None:
                        ok = False
                        break
                    cur = Node(nxt, cur, new_ev)
                if ok and cur.state.done == chain[-1].state.done and cur.state.hp > best.state.hp:
                    best = cur
                    improved = True
                    break
            if improved:
                break
        if not improved:
            break
    return best


def scarce_tool_polish(tower, analysis, route_node, deadline: float, *, priority_fn=None):
    """Optimize scarce one-shot tools (bombs, wands) and battle_choice upgrades."""
    best = route_node
    if perf_counter() >= deadline:
        return best

    # 1. Fast invariant-done battle_choice coordinate descent (also preserves wands)
    if getattr(tower, "battle_choices", None):
        bc_dl = min(deadline, perf_counter() + max(0.3, (deadline - perf_counter()) * 0.45))
        best = battle_choice_polish(tower, analysis, best, bc_dl)

    # 2. Direct scarce bomb swap to higher-loss bombable monsters
    if getattr(tower, "uses_bomb_state", False) and perf_counter() < deadline:
        best = _direct_bomb_swap_polish(tower, analysis, best, deadline)

    return best


def cross_milestone_polish(
    tower,
    analysis,
    route_node,
    priority_fn,
    deadline: float,
    *,
    width: int = 300,
    enable_macros: bool = False,
    diagnostics=None,
):
    """Polish-before-accept cross-door / cross-milestone LNS for optional-door towers.

    Standard cross_door_repair rejects raw beam candidates whose unpolished HP is below
    the already-LNS-polished best. Here we accept near-best raw candidates
    (>= _NEAR_ACCEPT_RATIO * best.hp) and apply a fast windowed polish pass before
    deciding acceptance, unlocking strictly better optional-door subsets.
    """
    from .static_solver import _chain_nodes, bucketed_beam_search

    if getattr(analysis, "has_shops", False) or perf_counter() >= deadline:
        return route_node
    opt_door_mask = analysis.door_mask & ~analysis.mandatory_doors
    if not opt_door_mask:
        return route_node

    s2_sp = bool(getattr(analysis, "uses_s2_spatial", False))
    eff_width = min(width, _S2_LNS_WIDTH_CAP) if s2_sp else min(width, 320)
    per_door_sec = 0.45 if s2_sp else 0.20
    polish_sec = 0.50 if s2_sp else 0.22

    best = route_node
    all_doors = frozenset(analysis.door_indices)
    tried_signatures = set()

    while perf_counter() < deadline:
        improved = False
        chain = _chain_nodes(best)
        opt_steps = [
            (pos, chain[pos].event)
            for pos in range(1, len(chain))
            if isinstance(chain[pos].event, int)
            and chain[pos].event >= 0
            and (opt_door_mask & (1 << chain[pos].event))
        ]
        opt_steps.reverse()

        for pos, door_idx in opt_steps:
            if perf_counter() >= deadline:
                break
            sig = (best.state.hp, door_idx)
            if sig in tried_signatures:
                continue
            tried_signatures.add(sig)

            start_pos = max(0, pos - _CROSS_MILESTONE_STEP_BACK)
            if chain[start_pos].state.done & (1 << door_idx):
                start_pos = pos - 1

            step_dl = min(deadline, perf_counter() + per_door_sec)
            cand, _, _ = bucketed_beam_search(
                tower,
                analysis,
                eff_width,
                all_doors - {door_idx},
                priority_fn,
                start_node=chain[start_pos],
                deadline=step_dl,
                enable_macros=enable_macros,
                lazy_hp=True,
                diagnostics=diagnostics,
            )
            if cand is None:
                continue
            if cand.state.hp > best.state.hp:
                # Immediately polish the improved candidate too
                p_dl = min(deadline, perf_counter() + polish_sec)
                opt = windowed_exact_polish(
                    tower, analysis, cand, p_dl,
                    width=eff_width, enable_macros=enable_macros,
                    diagnostics=diagnostics, priority_fn=priority_fn,
                )
                best = opt if opt.state.hp >= cand.state.hp else cand
                improved = True
                break
            if cand.state.hp >= best.state.hp * _NEAR_ACCEPT_RATIO and perf_counter() < deadline:
                p_dl = min(deadline, perf_counter() + polish_sec)
                opt = windowed_exact_polish(
                    tower, analysis, cand, p_dl,
                    width=eff_width, enable_macros=enable_macros,
                    diagnostics=diagnostics, priority_fn=priority_fn,
                )
                if opt.state.hp > best.state.hp:
                    best = opt
                    improved = True
                    break
        if not improved:
            break
    return best


_SHOP_SWAP_MAX_BATCH = 32


def _tower_has_hazards(tower):
    return bool(
        getattr(tower, "uses_dynamic_walk", False)
        or getattr(tower, "has_any_hazards", False)
        or getattr(tower, "cell_hazards", None)
    )


def _shop_origin_and_loss(tower, analysis, state, si, vis, dist):
    """Return (origin, walk_loss) for shop si from state, respecting cell_hazards."""
    sh = tower.shops[si]
    req = analysis.shop_unlock_tuple[si]
    if req and (state.done & req) != req:
        return None, 0
    if sh.remote:
        if not analysis.is_shop_avail(vis, state.done, si):
            return None, 0
        rfloors = getattr(sh, "remote_floors", None)
        if rfloors is None or state.at[0] in rfloors:
            return state.at, 0
    if dist is None:
        if not analysis.is_shop_avail(vis, state.done, si):
            return None, 0
        orig = analysis.pick_shop_origin(vis, si, state.at)
        return orig, 0
    best_orig = None
    best_wl = None
    for _gbit, pos in analysis.shop_adj_origins[si]:
        wl = dist.get(pos)
        if wl is not None and (best_wl is None or wl < best_wl):
            best_wl = wl
            best_orig = pos
    if best_orig is None:
        return None, 0
    return best_orig, best_wl


def _replay_shop_events(tower, analysis, start_node, events_seq, deadline=None):
    """Replay a mixed sequence of int events and ('shop', si, oi) tuples from start_node."""
    from .static_solver import Node

    if getattr(tower, "uses_dynamic_walk", False):
        return None
    has_hz = _tower_has_hazards(tower)
    cur = start_node
    cached_key = None
    cached_vis = None
    cached_contacts = None
    cached_dist = None
    for step_i, ev in enumerate(events_seq):
        if deadline is not None and (step_i & 31) == 0 and perf_counter() >= deadline:
            return None
        key = (cur.state.done, cur.state.at)
        if isinstance(ev, tuple) and ev[0] == "shop":
            si, oi = ev[1], ev[2]
            if key != cached_key:
                cached_vis, _, _ = analysis.init_reach(cur.state.done, cur.state.at)
                if has_hz:
                    cached_contacts, _, cached_dist = tower.reach_with_costs(cur.state.done, cur.state.at)
                else:
                    cached_contacts, cached_dist = None, None
                cached_key = key
            origin, wloss = _shop_origin_and_loss(tower, analysis, cur.state, si, cached_vis, cached_dist)
            if origin is None or cur.state.hp <= wloss:
                return None
            nxt = tower.resolve_shop(cur.state, si, oi, origin, walk_loss=wloss)
            if nxt is None:
                return None
            cur = Node(nxt, cur, ev)
            if nxt.at != key[1] or nxt.done != key[0]:
                cached_key = None
        elif isinstance(ev, int):
            if has_hz:
                if key == cached_key and cached_contacts is not None:
                    contacts, dist = cached_contacts, cached_dist
                else:
                    contacts, _, dist = _reach_costs(tower, cur.state.done, cur.state.at)
                item = contacts.get(ev)
                if item is None:
                    return None
                origin, _ = item
                wloss = dist[origin]
                if cur.state.hp <= wloss:
                    return None
                nxt = tower.resolve(cur.state, ev, origin, walk_loss=wloss)
            else:
                contacts, _ = tower.reach(cur.state.done, cur.state.at)
                item = contacts.get(ev)
                if item is None:
                    return None
                origin, _ = item
                nxt = tower.resolve(cur.state, ev, origin)
            if nxt is None:
                return None
            cur = Node(nxt, cur, ev)
            cached_key = None
        else:
            return None
    return cur


def _shop_cur_balance(state, currency):
    if currency == "gold":
        return state.gold
    if currency == "xp":
        return state.xp
    return getattr(state, "lp", 0)


def _liquidate_node_surplus(tower, analysis, node, reserve_keys):
    """Sell surplus keys (above reserve_keys) and spend surplus currency on best HP shop options."""
    from .static_solver import Node

    if getattr(tower, "uses_dynamic_walk", False):
        return node
    has_hz = _tower_has_hazards(tower)
    cur = node
    cached_key = None
    vis = None
    dist = None

    def _refresh_reach(st):
        nonlocal cached_key, vis, dist
        key = (st.done, st.at)
        if key != cached_key:
            vis, _, _ = analysis.init_reach(st.done, st.at)
            if has_hz:
                _, _, dist = tower.reach_with_costs(st.done, st.at)
            else:
                dist = None
            cached_key = key

    _refresh_reach(cur.state)
    avail_shops = [
        si for si in range(len(tower.shops))
        if _shop_origin_and_loss(tower, analysis, cur.state, si, vis, dist)[0] is not None
    ]
    if not avail_shops:
        return cur

    # 1. Sell surplus keys if any reachable key-sell shop exists
    for _ in range(128):
        st = cur.state
        _refresh_reach(st)
        best_sell = None
        best_gain = 0.0
        for si in avail_shops:
            origin, wloss = _shop_origin_and_loss(tower, analysis, st, si, vis, dist)
            if origin is None or st.hp <= wloss:
                continue
            sh = tower.shops[si]
            for oi, opt in enumerate(sh.options):
                ok = getattr(opt, "keys", ())
                if len(ok) != 1:
                    continue
                kc, kq = ok[0]
                if kq >= 0:
                    continue
                need_k = -kq
                if kc >= len(st.keys) or st.keys[kc] - need_k < reserve_keys[kc]:
                    continue
                price = sh.price(oi, st.shop_counts)
                if price < 0:
                    gain = (-price) / need_k
                    if gain > best_gain:
                        best_gain = gain
                        best_sell = (si, oi, origin, wloss)
        if best_sell is None:
            break
        si, oi, origin, wloss = best_sell
        nxt = tower.resolve_shop(st, si, oi, origin, walk_loss=wloss)
        if nxt is None:
            break
        cur = Node(nxt, cur, ("shop", si, oi))

    # 2. Spend surplus gold/xp/lp on highest hp/cost reachable shop option
    for _ in range(256):
        st = cur.state
        _refresh_reach(st)
        best_buy = None
        best_rate = 0.0
        for si in avail_shops:
            origin, wloss = _shop_origin_and_loss(tower, analysis, st, si, vis, dist)
            if origin is None or st.hp <= wloss:
                continue
            sh = tower.shops[si]
            bal = _shop_cur_balance(st, sh.currency)
            if bal <= 0:
                continue
            for oi, opt in enumerate(sh.options):
                if getattr(opt, "hp", 0) <= 0 or getattr(opt, "keys", ()):
                    continue
                price = sh.price(oi, st.shop_counts)
                if 0 < price <= bal:
                    net_hp = opt.hp - wloss
                    if net_hp <= 0:
                        continue
                    rate = net_hp / price
                    if rate > best_rate:
                        best_rate = rate
                        best_buy = (si, oi, origin, wloss)
        if best_buy is None:
            break
        si, oi, origin, wloss = best_buy
        nxt = tower.resolve_shop(st, si, oi, origin, walk_loss=wloss)
        if nxt is None or nxt.hp <= st.hp:
            break
        cur = Node(nxt, cur, ("shop", si, oi))
    return cur


def _suffix_needed_keys(tower, events_seq):
    """Count doors by color in events_seq to protect required keys during liquidation."""
    num_k = len(tower.initial.keys)
    need = [0] * num_k
    events = tower.events
    for ev in events_seq:
        if isinstance(ev, int) and events[ev].kind == "door":
            c = events[ev].value
            if isinstance(c, int) and 0 <= c < num_k:
                need[c] += 1
    return tuple(need)


def _liquidate_route_at_idx(tower, analysis, chain, liq_idx, target_done, deadline=None):
    """Insert surplus liquidation at chain[liq_idx], replay suffix, return improved node or None."""
    suffix_evs = [n.event for n in chain[liq_idx + 1:]]
    reserve_k = _suffix_needed_keys(tower, suffix_evs)
    liq_node = _liquidate_node_surplus(tower, analysis, chain[liq_idx], reserve_k)
    if liq_node is chain[liq_idx]:
        return None
    fin = _replay_shop_events(tower, analysis, liq_node, suffix_evs, deadline=deadline)
    if fin is not None and fin.state.done == target_done and fin.state.hp > chain[-1].state.hp:
        return fin
    return None


def _is_pure_hp_scale(tower, ev_idx):
    ev = tower.events[ev_idx]
    if ev.kind != "scale" or not isinstance(ev.value, tuple) or len(ev.value) < 6:
        return False
    hp_n, hp_d, a_n, a_d, d_n, d_d = ev.value[:6]
    return hp_n > hp_d and hp_d > 0 and a_n == a_d and d_n == d_d


def shop_sequence_polish(tower, analysis, route_node, deadline):
    """General cross-shop purchase sequence polish for solved shop towers.

    Performs four tower-agnostic passes strictly via StaticTowerIR transitions:
      1. Surplus resource liquidation (sell unneeded keys, spend leftover currency
         on highest-HP/cost reachable shop before exit and before HP scales).
      2. Pure-HP multiplicative scale deferral (move non-blocking HP-only scale
         events like holy water to right before exit after surplus HP buying).
      3. Excess stat-buy -> HP-buy conversion and cross-tier reinvestment
         (replace or drop late ATK/DEF purchases in halving batches and reinvest
         freed currency at the best HP shop / pre-scale anchor).
      4. Cross-shop ATK <-> DEF ratio swap polish.
    """
    from .static_solver import _chain_nodes

    if (
        not getattr(analysis, "has_shops", False)
        or getattr(tower, "uses_dynamic_walk", False)
        or route_node is None
        or perf_counter() >= deadline
    ):
        return route_node

    best = route_node
    target_done = best.state.done
    boss_idx = getattr(analysis, "boss_index", -1)
    scale_mask = getattr(analysis, "scale_mask", 0)

    def _exit_liq_idx(chain):
        """Return the last chain index (before boss) where at least one shop is reachable."""
        hi = len(chain) - 2 if (len(chain) >= 2 and chain[-1].event == boss_idx) else len(chain) - 1
        for idx_c in range(hi, -1, -1):
            st = chain[idx_c].state
            vis, _, _ = analysis.init_reach(st.done, st.at)
            if any(analysis.is_shop_avail(vis, st.done, si) for si in range(len(tower.shops))):
                return idx_c
        return hi

    # Pass 1: Surplus liquidation before exit and before any HP scale events
    if perf_counter() < deadline:
        chain = _chain_nodes(best)
        liq_positions = []
        if scale_mask:
            for k in range(1, len(chain)):
                ev = chain[k].event
                if isinstance(ev, int) and (scale_mask & (1 << ev)) and _is_pure_hp_scale(tower, ev):
                    liq_positions.append(k - 1)
        liq_positions.append(_exit_liq_idx(chain))
        for pos in liq_positions:
            if perf_counter() >= deadline:
                break
            chain = _chain_nodes(best)
            if 0 <= pos < len(chain):
                cand = _liquidate_route_at_idx(tower, analysis, chain, pos, target_done)
                if cand is not None:
                    best = cand

    # Pass 2: Defer pure-HP multiplicative scales to right before exit (after liquidation)
    if scale_mask and perf_counter() < deadline:
        chain = _chain_nodes(best)
        scale_positions = [
            (k, chain[k].event)
            for k in range(1, len(chain))
            if isinstance(chain[k].event, int)
            and (scale_mask & (1 << chain[k].event))
            and _is_pure_hp_scale(tower, chain[k].event)
        ]
        for _k, sc_ev in scale_positions:
            if perf_counter() >= deadline:
                break
            chain = _chain_nodes(best)
            cur_pos = None
            for idx_c in range(1, len(chain)):
                if chain[idx_c].event == sc_ev:
                    cur_pos = idx_c
                    break
            if cur_pos is None:
                continue
            end_pos = _exit_liq_idx(chain)
            if cur_pos >= end_pos:
                continue
            mid_evs = [n.event for n in chain[cur_pos + 1:end_pos + 1]]
            tail_evs = [n.event for n in chain[end_pos + 1:]]
            mid_end = _replay_shop_events(tower, analysis, chain[cur_pos - 1], mid_evs, deadline=deadline)
            if mid_end is None:
                # Try liquidating surplus before cur_pos to survive mid_evs without early scale
                pre_res_k = _suffix_needed_keys(tower, mid_evs + [sc_ev] + tail_evs)
                pre_liq = _liquidate_node_surplus(tower, analysis, chain[cur_pos - 1], pre_res_k)
                if pre_liq is not chain[cur_pos - 1]:
                    mid_end = _replay_shop_events(tower, analysis, pre_liq, mid_evs, deadline=deadline)
            if mid_end is None:
                continue
            reserve_k = _suffix_needed_keys(tower, [sc_ev] + tail_evs)
            liq_mid = _liquidate_node_surplus(tower, analysis, mid_end, reserve_k)
            fin = _replay_shop_events(tower, analysis, liq_mid, [sc_ev] + tail_evs, deadline=deadline)
            if fin is not None and fin.state.done == target_done and fin.state.hp > best.state.hp:
                best = fin

    # Pass 3: Excess stat buy -> HP buy / drop-and-reinvest polish
    if perf_counter() < deadline:
        for _round in range(4):
            if perf_counter() >= deadline:
                break
            improved_any = False
            chain = _chain_nodes(best)
            by_shop_opt = {}
            for k in range(1, len(chain)):
                ev = chain[k].event
                if isinstance(ev, tuple) and ev[0] == "shop":
                    si, oi = ev[1], ev[2]
                    opt = tower.shops[si].options[oi]
                    if (getattr(opt, "attack", 0) > 0 or getattr(opt, "defense", 0) > 0) and not getattr(opt, "keys", ()):
                        by_shop_opt.setdefault((si, oi), []).append(k)
            ordered_keys = sorted(
                by_shop_opt.keys(),
                key=lambda key: (
                    1 if getattr(tower.shops[key[0]].options[key[1]], "defense", 0) > 0 else 0,
                    len(by_shop_opt[key]),
                ),
                reverse=True,
            )
            for si, oi in ordered_keys:
                if perf_counter() >= deadline:
                    break
                sh = tower.shops[si]
                same_hp_oi = None
                best_same_hp = 0.0
                for o2, opt2 in enumerate(sh.options):
                    if o2 == oi or getattr(opt2, "hp", 0) <= 0 or getattr(opt2, "keys", ()):
                        continue
                    c2 = opt2.cost if opt2.cost is not None else 1
                    rate2 = opt2.hp / max(c2, 1)
                    if rate2 > best_same_hp:
                        best_same_hp = rate2
                        same_hp_oi = o2

                while perf_counter() < deadline:
                    chain = _chain_nodes(best)
                    occ = [
                        k for k in range(1, len(chain))
                        if chain[k].event == ("shop", si, oi)
                    ]
                    if not occ:
                        break
                    batch = min(_SHOP_SWAP_MAX_BATCH, 1 << (len(occ).bit_length() - 1))
                    step_improved = False
                    while batch >= 1 and perf_counter() < deadline:
                        drop_set = set(occ[-batch:])
                        first_k = min(drop_set)
                        liq_k = _exit_liq_idx(chain)
                        if scale_mask:
                            for sk in range(first_k, len(chain)):
                                sev = chain[sk].event
                                if isinstance(sev, int) and (scale_mask & (1 << sev)) and _is_pure_hp_scale(tower, sev):
                                    liq_k = sk - 1
                                    break

                        evs_pre = [
                            chain[idx_c].event
                            for idx_c in range(first_k, liq_k + 1)
                            if idx_c not in drop_set
                        ]
                        evs_post = [
                            chain[idx_c].event
                            for idx_c in range(liq_k + 1, len(chain))
                            if idx_c not in drop_set
                        ]
                        mid_nd = _replay_shop_events(tower, analysis, chain[first_k - 1], evs_pre, deadline=deadline)
                        cand_best = None
                        if mid_nd is not None:
                            res_k = _suffix_needed_keys(tower, evs_post)
                            liq_nd = _liquidate_node_surplus(tower, analysis, mid_nd, res_k)
                            fin_b = _replay_shop_events(tower, analysis, liq_nd, evs_post, deadline=deadline)
                            if fin_b is not None and fin_b.state.done == target_done and fin_b.state.hp > best.state.hp:
                                cand_best = fin_b

                        if same_hp_oi is not None and perf_counter() < deadline:
                            evs_rep = [
                                ("shop", si, same_hp_oi) if idx_c in drop_set else chain[idx_c].event
                                for idx_c in range(first_k, len(chain))
                            ]
                            fin_a = _replay_shop_events(tower, analysis, chain[first_k - 1], evs_rep, deadline=deadline)
                            if fin_a is not None and fin_a.state.done == target_done:
                                ref_hp = cand_best.state.hp if cand_best is not None else best.state.hp
                                if fin_a.state.hp > ref_hp:
                                    cand_best = fin_a

                        if cand_best is not None:
                            best = cand_best
                            step_improved = True
                            improved_any = True
                            break
                        batch //= 2
                    if not step_improved:
                        break
            if not improved_any:
                break

    # Pass 4: Cross-shop ATK <-> DEF ratio swap polish
    if perf_counter() < deadline:
        for si, sh in enumerate(tower.shops):
            if perf_counter() >= deadline:
                break
            atk_ois = [
                oi for oi, o in enumerate(sh.options)
                if getattr(o, "attack", 0) > 0 and getattr(o, "defense", 0) == 0 and not getattr(o, "keys", ())
            ]
            def_ois = [
                oi for oi, o in enumerate(sh.options)
                if getattr(o, "defense", 0) > 0 and getattr(o, "attack", 0) == 0 and not getattr(o, "keys", ())
            ]
            if not atk_ois or not def_ois:
                continue
            for src_oi, dst_oi in ((atk_ois[0], def_ois[0]), (def_ois[0], atk_ois[0])):
                while perf_counter() < deadline:
                    chain = _chain_nodes(best)
                    occ = [k for k in range(1, len(chain)) if chain[k].event == ("shop", si, src_oi)]
                    if not occ:
                        break
                    batch = min(8, 1 << (len(occ).bit_length() - 1))
                    swapped = False
                    while batch >= 1 and perf_counter() < deadline:
                        swap_set = set(occ[-batch:])
                        first_k = min(swap_set)
                        evs_sw = [
                            ("shop", si, dst_oi) if idx_c in swap_set else chain[idx_c].event
                            for idx_c in range(first_k, len(chain))
                        ]
                        fin_sw = _replay_shop_events(tower, analysis, chain[first_k - 1], evs_sw, deadline=deadline)
                        if fin_sw is not None and fin_sw.state.done == target_done and fin_sw.state.hp > best.state.hp:
                            best = fin_sw
                            swapped = True
                            break
                        batch //= 2
                    if not swapped:
                        break

    # Pass 4b: Re-try pure-HP scale deferral after stat->HP conversion freed HP buffer
    if scale_mask and perf_counter() < deadline:
        chain = _chain_nodes(best)
        scale_positions = [
            (k, chain[k].event)
            for k in range(1, len(chain))
            if isinstance(chain[k].event, int)
            and (scale_mask & (1 << chain[k].event))
            and _is_pure_hp_scale(tower, chain[k].event)
        ]
        for _k, sc_ev in scale_positions:
            if perf_counter() >= deadline:
                break
            chain = _chain_nodes(best)
            cur_pos = None
            for idx_c in range(1, len(chain)):
                if chain[idx_c].event == sc_ev:
                    cur_pos = idx_c
                    break
            if cur_pos is None:
                continue
            end_pos = _exit_liq_idx(chain)
            if cur_pos >= end_pos:
                continue
            mid_evs = [n.event for n in chain[cur_pos + 1:end_pos + 1]]
            tail_evs = [n.event for n in chain[end_pos + 1:]]
            mid_end = _replay_shop_events(tower, analysis, chain[cur_pos - 1], mid_evs, deadline=deadline)
            if mid_end is None:
                continue
            reserve_k = _suffix_needed_keys(tower, [sc_ev] + tail_evs)
            liq_mid = _liquidate_node_surplus(tower, analysis, mid_end, reserve_k)
            fin = _replay_shop_events(tower, analysis, liq_mid, [sc_ev] + tail_evs, deadline=deadline)
            if fin is not None and fin.state.done == target_done and fin.state.hp > best.state.hp:
                best = fin

    # Pass 5: Final liquidation sweep
    if perf_counter() < deadline:
        chain = _chain_nodes(best)
        cand = _liquidate_route_at_idx(tower, analysis, chain, _exit_liq_idx(chain), target_done, deadline=deadline)
        if cand is not None:
            best = cand
    return best

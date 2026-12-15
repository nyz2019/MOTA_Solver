"""Real-time companion advisory engine (Local-Horizon Solver, Breakpoint Radar, What-If Shop Advice)."""
import argparse
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from time import perf_counter

from .ir import StaticTowerIR
from .static_solver import solve_tower


def with_live_state(tower: StaticTowerIR, live_state) -> StaticTowerIR:
    """Create a live StaticTowerIR view starting from an arbitrary mid-game state."""
    event_prereqs = {
        tower.events[idx].at: [
            tower.events[j].at for j in range(len(tower.events)) if mask & (1 << j)
        ]
        for idx, mask in getattr(tower, "event_prereqs", {}).items()
    } or None
    cell_prereqs = {
        pos: [
            tower.events[j].at for j in range(len(tower.events)) if mask & (1 << j)
        ]
        for pos, mask in getattr(tower, "cell_prereqs", {}).items()
    } or None
    enemy_mutations = {
        tower.events[idx].at: [
            (tower.events[trig_bit.bit_length() - 1].at, new_val)
            for trig_bit, new_val in muts
        ]
        for idx, muts in getattr(tower, "enemy_mutations", {}).items()
    } or None
    step_into_items = [
        i for i in range(len(tower.events)) if getattr(tower, "step_into_item_mask", 0) & (1 << i)
    ] or None
    step_into_triggers = [
        i for i in range(len(tower.events)) if getattr(tower, "step_into_trigger_mask", 0) & (1 << i)
    ] or None
    bombable_events = [
        i for i in range(len(tower.events)) if getattr(tower, "bombable_mask", 0) & (1 << i)
    ] or None
    pincer_cells = {
        pos: [(tower.events[i1].at, tower.events[i2].at) for i1, i2 in pairs]
        for pos, pairs in getattr(tower, "pincer_cells", {}).items()
    } or None
    snipe_indices = getattr(tower, "snipe_indices", ())
    snipe_specs = getattr(tower, "snipe_specs", ())
    snipe_enemies = [
        (idx, dmg, sq) for idx, (dmg, sq) in zip(snipe_indices, snipe_specs)
    ] or None
    meta = dict(tower.metadata)
    for k in ("init_wands", "init_bombs", "init_hatred", "init_gold", "init_shop_counts"):
        meta.pop(k, None)
    return StaticTowerIR(
        name=f"{tower.name}@live",
        cells=tower.cells,
        portals=tower.portals,
        events=tower.events,
        initial=live_state,
        boss_at=tower.boss_at,
        exit_at=tower.exit_at,
        objective=tower.objective,
        difficulty=tower.difficulty,
        growth=tower.growth,
        key_names=tower.key_names,
        gate_at=tower.gate_at,
        sentry_events=tower.sentry_events,
        use_ward=tower.use_ward,
        shops=tower.shops,
        metadata=meta,
        event_prereqs=event_prereqs,
        cell_prereqs=cell_prereqs,
        enemy_mutations=enemy_mutations,
        cell_hazards=getattr(tower, "cell_hazards", None) or None,
        step_into_items=step_into_items,
        step_into_triggers=step_into_triggers,
        bombable_events=bombable_events,
        event_dests=getattr(tower, "event_dests", None) or None,
        blocked_moves=getattr(tower, "blocked_moves", None) or None,
        battle_choices=getattr(tower, "battle_choices", None) or None,
        wand_heal=getattr(tower, "wand_heal", 0),
        win_wand_bonus=getattr(tower, "win_wand_bonus", 0),
        hatred_step=getattr(tower, "hatred_step", 0),
        hatred_halve=getattr(tower, "hatred_halve", False),
        init_hatred=getattr(live_state, "hatred", 0),
        pincer_cells=pincer_cells,
        between_ceil=getattr(tower, "between_ceil", False),
        between_max=getattr(tower, "between_max", False),
        snipe_enemies=snipe_enemies,
        snipe_static_blocks=getattr(tower, "snipe_static_blocks", None) or None,
        snipe_check_move=getattr(tower, "snipe_check_move", False),
    )


def _live_contacts_and_cells(tower: StaticTowerIR, state, *, need_cells=True):
    """Return (contacts_map, reachable_cells) respecting dynamic snipe/pincer/hazard state."""
    if getattr(tower, "uses_snipe_state", False) or getattr(tower, "uses_pincer_state", False):
        contacts = tower.state_contacts(state)
        if not need_cells:
            return contacts, set()
        if getattr(tower, "uses_snipe_state", False):
            done = state.done
            snipe0 = getattr(state, "snipe_pos", ())
            live_snipes = {
                s_p
                for slot, s_p in enumerate(snipe0)
                if s_p is not None and not (done & (1 << tower.snipe_indices[slot]))
            }
            gate_closed = (done & tower.sentries) != tower.sentries
            cells = {state.at}
            stack = [state.at]
            while stack:
                cur = stack.pop()
                for target, _dir in tower.neighbors.get(cur, ()):
                    if target in live_snipes:
                        continue
                    ns_idx = tower.non_snipe_event_at.get(target)
                    if ns_idx is not None and not (done & (1 << ns_idx)):
                        continue
                    if target not in tower.cells or (gate_closed and target == tower.gate_at):
                        continue
                    creq = tower.cell_prereqs.get(target)
                    if creq and (done & creq) != creq:
                        continue
                    landing = tower.portals.get(target, target)
                    if landing in tower.cells and landing not in cells:
                        cells.add(landing)
                        stack.append(landing)
            return contacts, cells
        _, cells = tower.reach(state.done, state.at)
        return contacts, cells
    raw_contacts, cells = tower.reach(state.done, state.at)
    cur_snipe = getattr(state, "snipe_pos", ())
    contacts = {idx: (orig, 0, cur_snipe) for idx, (orig, _direction) in raw_contacts.items()}
    return contacts, cells


def compute_breakpoint_radar(tower: StaticTowerIR, state, *, deltas=(1, 2, 3, 5), top_n=8):
    """Rank reachable monsters by HP saved from small ATK/DEF increments (临界点雷达)."""
    contacts, _ = _live_contacts_and_cells(tower, state, need_cells=False)
    hatred = getattr(state, "hatred", 0)
    entries = []
    for idx in contacts:
        ev = tower.events[idx]
        if ev.kind != "monster":
            continue
        eff_enemy = tower.effective_enemy(idx, state.done)
        base_loss = tower.battle_loss(
            eff_enemy, state.attack, state.defense, state.ward, hero_hp=state.hp, hatred=hatred,
        )
        atk_gains = {}
        def_gains = {}
        best_save = 0
        best_tip = None

        for d in deltas:
            new_atk_loss = tower.battle_loss(
                eff_enemy, state.attack + d, state.defense, state.ward, hero_hp=state.hp, hatred=hatred,
            )
            if new_atk_loss is not None:
                if base_loss is None:
                    atk_gains[f"+{d}atk"] = "breaks_defense"
                    if best_tip is None:
                        best_save = max(best_save, 10**9)
                        best_tip = f"+{d}攻可破防(损{new_atk_loss})"
                elif new_atk_loss < base_loss:
                    saved = base_loss - new_atk_loss
                    atk_gains[f"+{d}atk"] = saved
                    if saved > best_save:
                        best_save = saved
                        best_tip = f"+{d}攻省{saved}血"

            new_def_loss = tower.battle_loss(
                eff_enemy, state.attack, state.defense + d, state.ward, hero_hp=state.hp, hatred=hatred,
            )
            if new_def_loss is not None and base_loss is not None and new_def_loss < base_loss:
                saved = base_loss - new_def_loss
                def_gains[f"+{d}def"] = saved
                if saved > best_save:
                    best_save = saved
                    best_tip = f"+{d}防省{saved}血"

        entries.append({
            "event_index": idx,
            "at": list(ev.at),
            "name": ev.display_name or ev.name,
            "current_loss": base_loss,
            "unbreakable": base_loss is None,
            "atk_savings": atk_gains,
            "def_savings": def_gains,
            "best_save": best_save,
            "tip": best_tip or ("无伤" if base_loss == 0 else "暂无近期临界点"),
        })

    entries.sort(key=lambda item: (-item["best_save"], item["current_loss"] is None, item["current_loss"] or 0))
    return entries[:top_n]


def compute_shop_what_if(tower: StaticTowerIR, state):
    """Evaluate marginal value of each reachable shop option against currently reachable monsters."""
    if not tower.shops:
        return []
    contacts, cells = _live_contacts_and_cells(tower, state)
    hatred = getattr(state, "hatred", 0)
    reachable_monsters = [
        (idx, tower.effective_enemy(idx, state.done))
        for idx in contacts
        if tower.events[idx].kind == "monster"
    ]
    advice = []

    for s_idx, shop in enumerate(tower.shops):
        req = tower.shop_unlock_mask.get(s_idx, 0)
        if req and (state.done & req) != req:
            continue
        sc = tower._find_shop_contact(cells, shop, state.at)
        if sc is None:
            continue
        origin, _ = sc
        for o_idx, opt in enumerate(shop.options):
            price = shop.price(o_idx, getattr(state, "shop_counts", ()))
            affordable = tower.resolve_shop(state, s_idx, o_idx, origin) is not None

            # Estimate immediate HP value: direct HP gain + damage saved across reachable monsters
            saved_total = opt.hp
            broken_count = 0
            if opt.attack or opt.defense or opt.ward:
                after_hp = max(1, state.hp + opt.hp)
                for _m_idx, eff_enemy in reachable_monsters:
                    before = tower.battle_loss(
                        eff_enemy, state.attack, state.defense, state.ward, hero_hp=state.hp, hatred=hatred,
                    )
                    after = tower.battle_loss(
                        eff_enemy,
                        state.attack + opt.attack,
                        state.defense + opt.defense,
                        state.ward + opt.ward,
                        hero_hp=after_hp,
                        hatred=hatred,
                    )
                    if before is None and after is not None:
                        broken_count += 1
                    elif before is not None and after is not None and after < before:
                        saved_total += before - after

            value_per_cost = round(saved_total / max(1, price), 3)
            advice.append({
                "shop_index": s_idx,
                "shop_name": shop.name,
                "option_index": o_idx,
                "option": opt.label,
                "currency": shop.currency,
                "price": price,
                "affordable": affordable,
                "direct_hp": opt.hp,
                "estimated_hp_value": saved_total,
                "unlocks_unbreakable": broken_count,
                "value_per_cost": value_per_cost,
            })

    advice.sort(key=lambda item: (not item["affordable"], -item["unlocks_unbreakable"], -item["value_per_cost"]))
    return advice


def compute_live_warnings(tower: StaticTowerIR, state):
    """Detect immediate tactical warnings (unbreakable blockers, scarce keys, no safe move)."""
    contacts, cells = _live_contacts_and_cells(tower, state)
    hatred = getattr(state, "hatred", 0)
    bombs = getattr(state, "bombs", 0)
    bombable_mask = getattr(tower, "bombable_mask", 0)
    battle_choices = getattr(tower, "battle_choices", {})
    warnings = []
    safe_moves = 0
    unbreakable = []
    locked_doors = []

    for idx, (origin, walk_loss, new_snipe) in contacts.items():
        ev = tower.events[idx]
        c_idx = 0 if idx in battle_choices else None
        nxt = tower.resolve(state, idx, origin, walk_loss=walk_loss, choice_idx=c_idx, snipe_pos=new_snipe)
        if nxt is not None:
            safe_moves += 1
        else:
            if ev.kind == "monster":
                if (
                    bombs > 0
                    and (bombable_mask & (1 << idx))
                    and tower.resolve_bomb(state, idx, origin, walk_loss=walk_loss, snipe_pos=new_snipe) is not None
                ):
                    safe_moves += 1
                eff_enemy = tower.effective_enemy(idx, state.done)
                loss = tower.battle_loss(
                    eff_enemy, state.attack, state.defense, state.ward, hero_hp=state.hp, hatred=hatred,
                )
                if loss is None:
                    unbreakable.append(ev.display_name or ev.name)
            elif ev.kind == "door":
                locked_doors.append(ev.name)

    if getattr(state, "wands", 0) > 0 and getattr(tower, "wand_heal", 0) > 0:
        if tower.resolve_wand(state, 1) is not None:
            safe_moves += 1

    if tower.shops:
        for s_idx, shop in enumerate(tower.shops):
            req = tower.shop_unlock_mask.get(s_idx, 0)
            if req and (state.done & req) != req:
                continue
            sc = tower._find_shop_contact(cells, shop, state.at)
            if sc is None:
                continue
            origin, _ = sc
            for o_idx in range(len(shop.options)):
                if tower.resolve_shop(state, s_idx, o_idx, origin) is not None:
                    safe_moves += 1
                    break

    if safe_moves == 0 and not (state.at == tower.exit_at and (state.done & tower.required) == tower.required):
        warnings.append({"code": "no_safe_action", "message": "当前状态无任何可存活的推进动作，疑似已死锁！"})
    if unbreakable:
        warnings.append({
            "code": "unbreakable_blocker",
            "message": f"存在无法破防的可接触怪物: {', '.join(unbreakable[:4])}",
        })
    if locked_doors:
        warnings.append({
            "code": "scarce_keys",
            "message": f"当前缺少钥匙开启门: {', '.join(locked_doors[:4])}",
        })
    return warnings


def advise_live_state(tower: StaticTowerIR, live_state=None, *, seconds=1.5, width=150, lookahead=5):
    """Produce real-time companion advice from any live game state within a short time budget."""
    t0 = perf_counter()
    state = live_state if live_state is not None else tower.initial
    live_tower = with_live_state(tower, state)

    radar = compute_breakpoint_radar(live_tower, state)
    shop_advice = compute_shop_what_if(live_tower, state)
    warnings = compute_live_warnings(live_tower, state)

    solution, _ = solve_tower(live_tower, seconds=seconds, width=width)
    recommended = []
    projected_final_hp = None
    projected_min_hp = None
    status = "partial"

    if solution is not None:
        route = live_tower.unpack_route(solution)
        final, _counts, lowest = live_tower.verify_records(route, require_economy=True)
        status = "solved"
        projected_final_hp = final.hp
        projected_min_hp = lowest
        for step in route[:lookahead]:
            recommended.append({
                "kind": step["类别"],
                "at": list(step["事件位置"]),
                "direction": step["接触方向"],
                "name": step.get("怪物名") or step.get("事件ID"),
                "hp_delta": step["HP变化"],
                "hp_after": step["HP"],
                "walk_steps": len(step["步行"]),
            })

    return {
        "tower": tower.name,
        "status": status,
        "elapsed_ms": round((perf_counter() - t0) * 1000.0, 2),
        "live_state": {
            "at": list(state.at),
            "hp": state.hp,
            "attack": state.attack,
            "defense": state.defense,
            "ward": state.ward,
            "keys": list(state.keys),
            "gold": getattr(state, "gold", 0),
        },
        "projected_final_hp": projected_final_hp,
        "projected_min_hp": projected_min_hp,
        "recommended_steps": recommended,
        "breakpoint_radar": radar,
        "shop_advice": shop_advice,
        "warnings": warnings,
    }


def make_companion_server(tower: StaticTowerIR, *, host="127.0.0.1", port=8765, seconds=1.5, width=150):
    """Create a lightweight local HTTP/JSON companion server for browser/desktop overlays."""

    class CompanionHandler(BaseHTTPRequestHandler):
        def _send_json(self, code, payload):
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_OPTIONS(self):
            self._send_json(204, {})

        def do_GET(self):
            if self.path == "/health":
                self._send_json(200, {"ok": True, "tower": tower.name})
                return
            self._send_json(404, {"error": "not_found"})

        def do_POST(self):
            if self.path != "/api/advise":
                self._send_json(404, {"error": "not_found"})
                return
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                body = json.loads(raw.decode("utf-8"))
                overrides = {}
                if "at" in body:
                    overrides["at"] = tuple(body["at"])
                for field in (
                    "hp", "attack", "defense", "ward", "xp", "rank", "done", "gold",
                    "lp", "bombs", "wands", "hatred",
                ):
                    if field in body and hasattr(tower.initial, field):
                        overrides[field] = int(body[field])
                if "keys" in body:
                    overrides["keys"] = tuple(int(k) for k in body["keys"])
                if "shop_counts" in body and hasattr(tower.initial, "shop_counts"):
                    overrides["shop_counts"] = tuple(int(c) for c in body["shop_counts"])
                if "snipe_pos" in body and hasattr(tower.initial, "snipe_pos"):
                    overrides["snipe_pos"] = tuple(
                        (None if p is None else tuple(int(c) for c in p))
                        for p in body["snipe_pos"]
                    )
                live = replace(tower.initial, **overrides) if overrides else tower.initial
                budget = float(body.get("seconds", seconds))
                result = advise_live_state(tower, live, seconds=budget, width=width)
                self._send_json(200, result)
            except Exception as exc:
                self._send_json(400, {"error": str(exc)})

        def log_message(self, format, *args):
            return

    return ThreadingHTTPServer((host, port), CompanionHandler)


def _load_tower_from_args(args):
    if args.h5 is not None:
        from .adapters.h5mota import load_h5mota
        return load_h5mota(args.h5, objective=args.objective, difficulty=getattr(args, "difficulty", None))
    if args.rmxp is not None:
        from .adapters.rmxp_7630 import load_rmxp_7630
        tower, _audit = load_rmxp_7630(args.rmxp, objective=args.objective)
        return tower
    from .datasets.pcg import generate_tower
    return generate_tower(args.seed, floors=args.floors, theme=args.theme)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    src = parser.add_mutually_exclusive_group()
    src.add_argument("--demo-pcg", action="store_true", help="Run live advisor demo on a generated PCG tower")
    src.add_argument("--h5", type=str, help="Path to an H5mota (mota-js) project directory")
    src.add_argument("--rmxp", type=str, help="Path to an unpacked RMXP 7630 tower directory")
    parser.add_argument("--objective", default="auto", choices=("auto", "reach_goal", "full_clear"))
    parser.add_argument("--difficulty", type=str, help="Named difficulty from data.js levelChoose (H5mota)")
    parser.add_argument("--theme", default="shop_tactical", help="PCG theme for --demo-pcg")
    parser.add_argument("--seed", type=int, default=102, help="PCG seed for --demo-pcg")
    parser.add_argument("--floors", type=int, default=2, help="PCG floor count for --demo-pcg")
    parser.add_argument("--serve", action="store_true", help="Start local HTTP/JSON companion server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--seconds", type=float, default=1.5)
    parser.add_argument("--width", type=int, default=150)
    args = parser.parse_args(argv)

    tower = _load_tower_from_args(args)

    if args.serve:
        server = make_companion_server(tower, host=args.host, port=args.port, seconds=args.seconds, width=args.width)
        print(f"MOTA Companion Server listening on http://{args.host}:{args.port} (tower={tower.name})")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            server.shutdown()
        return

    advice = advise_live_state(tower, seconds=args.seconds, width=args.width)
    print(json.dumps(advice, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

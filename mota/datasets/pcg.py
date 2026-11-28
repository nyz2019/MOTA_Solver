"""Aesthetically grounded Procedural Magic Tower Generator (PCG) with Solver-in-the-Loop QA."""
from dataclasses import asdict
import json
from pathlib import Path
import random
from tempfile import NamedTemporaryFile

from ..ir import EventIR, IRState, ShopIR, ShopOption, StaticTowerIR
from ..static_solver import solve_tower, validate_tower_health


THEMES = ("breakpoint", "red_sea", "shop_tactical")

# Classic 9x9 symmetrical Magic Tower room-and-corridor floor blueprint.
# '#' = wall, '.' = walkable corridor/chamber, 'S' = start/down-stair, 'U' = up-stair/goal
# 'L'/'R' = symmetric wing doors, 'A'/'B' = left/right inner chambers, 'C' = hub center
FLOOR_TEMPLATE = (
    "#########",
    "#A#.U.#B#",
    "#.##.##.#",
    "#..L.R..#",
    "####.####",
    "#...C...#",
    "#.##.##.#",
    "#.#.S.#.#",
    "#########",
)

# Symmetric 9x9 template with 2 side pockets (top wings + bottom alcoves)
TEMPLATE_WIDTH = 9
TEMPLATE_HEIGHT = 9


def _template_cells(floor_id):
    cells = set()
    markers = {}
    for y, row in enumerate(FLOOR_TEMPLATE):
        for x, ch in enumerate(row):
            if ch != "#":
                pos = (floor_id, x, y)
                cells.add(pos)
                if ch != ".":
                    markers[ch] = pos
    return cells, markers


def _make_monster(hp, atk, dfn, gold=0, xp=0, first=0, magic=0, hits=1, solid=0):
    # IR monster value tuple: (hp, atk, def, xp, first, magic, hits, solid, gold)
    return (hp, atk, dfn, xp, first, magic, hits, solid, gold)


def generate_tower(seed, *, floors=2, theme="breakpoint"):
    """Generate a structured, symmetric multi-floor Magic Tower IR from a seed."""
    if theme not in THEMES:
        raise ValueError(f"Unknown theme {theme!r}; choose from {', '.join(THEMES)}")
    if floors < 1 or floors > 5:
        raise ValueError("floors must be between 1 and 5")

    rng = random.Random(seed)
    cells = set()
    portals = {}
    events = []
    shops = []
    next_eid = 1

    def add_event(pos, kind, value, name, display_name=""):
        nonlocal next_eid
        events.append(EventIR(next_eid, pos, kind, value, name, display_name or name))
        next_eid += 1

    # Baseline hero stats by theme
    if theme == "breakpoint":
        init_hp, init_atk, init_def = 420 + rng.randint(0, 60), 10, 6
        init_keys = (1, 0, 0)
    elif theme == "red_sea":
        init_hp, init_atk, init_def = 650 + rng.randint(0, 80), 12, 8
        init_keys = (1, 0, 0)
    else:  # shop_tactical
        init_hp, init_atk, init_def = 480 + rng.randint(0, 60), 10, 6
        init_keys = (1, 0, 0)

    # Track expected hero progression across floors to anchor breakpoint curves
    exp_atk = init_atk
    exp_def = init_def
    start_pos = (1, 4, 7)
    exit_at = (-1, -1, -1)
    boss_at = None

    for f in range(1, floors + 1):
        f_cells, _ = _template_cells(f)
        cells |= f_cells

        # Aligned staircases between floor f and f+1
        if f > 1:
            # Down-stair landing at (f, 4, 7) matches previous floor up-stair at (f-1, 4, 1)
            portals[(f - 1, 4, 1)] = (f, 4, 7)
            portals[(f, 4, 7)] = (f - 1, 4, 1)

        # Symmetrical layout coordinates on floor f:
        # Lower alcoves: left (1, 7) & (1, 5), right (7, 7) & (7, 5)
        # Hub center: (4, 5), mid corridor: (4, 3)
        # Left wing: door at (3, 3), chamber at (1, 3) & (1, 1)
        # Right wing: door at (5, 3), chamber at (7, 3) & (7, 1)
        # Upper boss/stair guard: (4, 2) guarding (4, 1)

        atk_gem = 3 if theme == "breakpoint" else 2
        def_gem = 2 if theme != "red_sea" else 3
        gold_base = 12 * f if theme == "shop_tactical" else 5 * f

        # 1. Lower-left alcove: introductory guard + key (creates immediate key routing)
        ll_guard_dfn = max(2, exp_atk - (4 if theme == "breakpoint" else 5))
        ll_guard_atk = exp_def + 6 + 2 * f
        ll_guard_hp = 24 + 10 * f + rng.randint(0, 6)
        add_event(
            (f, 1, 6), "monster",
            _make_monster(ll_guard_hp, ll_guard_atk, ll_guard_dfn, gold=gold_base),
            f"哨兵F{f}",
        )
        if floors == 1:
            add_event((f, 1, 7), "key", 1, "蓝钥匙")
        else:
            add_event((f, 1, 7), "key", 0, "黄钥匙")

        # 2. Lower-right alcove: optional/early guard + potion (tempts greedy HP grab)
        lr_guard_dfn = max(2, exp_atk - 2) if theme == "breakpoint" else max(2, exp_atk - 4)
        lr_guard_atk = exp_def + 10 + 3 * f
        lr_guard_hp = 38 + 14 * f + rng.randint(0, 8)
        add_event(
            (f, 7, 6), "monster",
            _make_monster(lr_guard_hp, lr_guard_atk, lr_guard_dfn, gold=gold_base + 4),
            f"铁甲卫F{f}",
        )
        add_event((f, 7, 7), "hp", 140 + 40 * f, "红血瓶")

        # 3. Left wing (behind yellow door at (3, 3)): high-leverage ATK gem + light guard
        # Opening this wing BEFORE fighting the right wing or floor boss creates a sharp breakpoint!
        add_event((f, 3, 3), "door", 0, "黄门")
        lw_guard_dfn = max(1, exp_atk - 4)
        lw_guard_atk = exp_def + 5 + 2 * f
        lw_guard_hp = 20 + 8 * f
        add_event(
            (f, 2, 3), "monster",
            _make_monster(lw_guard_hp, lw_guard_atk, lw_guard_dfn, gold=gold_base),
            f"史莱姆F{f}",
        )
        add_event((f, 1, 3), "stat", (2, atk_gem), "红宝石")
        # Cross-floor dependency: penultimate floor left wing holds the blue key for the final floor
        is_blue_key = floors >= 2 and f == floors - 1
        add_event((f, 1, 1), "key", 1 if is_blue_key else 0, "蓝钥匙" if is_blue_key else "黄钥匙")

        # 4. Right wing (behind yellow door at (5, 3)): DEF gem + heavier guard (breakpoint target)
        add_event((f, 5, 3), "door", 0, "黄门")
        rw_guard_dfn = exp_atk - 1 if theme == "breakpoint" else exp_atk - 3
        rw_guard_atk = exp_def + 11 + 3 * f
        rw_guard_hp = 46 + 16 * f + rng.randint(0, 8)
        add_event(
            (f, 6, 3), "monster",
            _make_monster(rw_guard_hp, rw_guard_atk, rw_guard_dfn, gold=gold_base + 8),
            f"黑骑士F{f}",
        )
        add_event((f, 7, 3), "stat", (3, def_gem), "蓝宝石")
        add_event((f, 7, 1), "hp", 160 + 50 * f, "蓝血瓶")

        # 5. Optional hub shop on floor 1 for shop_tactical theme (recessed wall slot adjacent to hub)
        if theme == "shop_tactical" and f == 1:
            shop_at = (1, 3, 6)
            shops.append(
                ShopIR(
                    id=900 + f,
                    at=shop_at,
                    name="金币祭坛",
                    currency="gold",
                    pricing=("linear", 20, 10),
                    counter_id=0,
                    options=(
                        ShopOption("atk", 20, attack=3),
                        ShopOption("def", 20, defense=3),
                        ShopOption("hp", 20, hp=220),
                    ),
                )
            )
            exp_atk += 3  # account for typical shop investment

        # Advance expected hero stats after wing gems
        exp_atk += atk_gem
        exp_def += def_gem

        # 6. Floor gatekeeper at (4, 2) guarding stairs / final goal at (4, 1)
        if f < floors:
            gate_dfn = max(2, exp_atk - 4)
            gate_atk = exp_def + 6 + 2 * f
            gate_hp = 36 + 12 * f
            add_event(
                (f, 4, 2), "monster",
                _make_monster(gate_hp, gate_atk, gate_dfn, gold=gold_base + 10),
                f"层主F{f}",
            )
        else:
            # Final floor: blue door at (4, 3) + Boss at (4, 2) + Goal at (4, 1)
            add_event((f, 4, 3), "door", 1, "蓝门")
            boss_dfn = max(3, exp_atk - 5)
            boss_atk = exp_def + 8 + 2 * f
            boss_hp = 54 + 16 * f + rng.randint(0, 8)
            boss_at = (f, 4, 1)
            add_event(
                (f, 4, 2), "monster",
                _make_monster(boss_hp, boss_atk, boss_dfn, gold=gold_base + 20),
                "塔主魔王",
            )
            add_event(boss_at, "goal", False, "通关祭坛")

    initial = IRState(
        at=start_pos,
        hp=init_hp,
        attack=init_atk,
        defense=init_def,
        ward=0,
        xp=0,
        rank=0,
        keys=init_keys,
        done=0,
        gold=20 if theme == "shop_tactical" else 0,
        shop_counts=(0,) * len(shops),
    )

    return StaticTowerIR(
        name=f"pcg_{theme}_f{floors}_s{seed}",
        cells=cells,
        portals=portals,
        events=events,
        initial=initial,
        boss_at=boss_at,
        exit_at=exit_at,
        objective="reach_goal",
        difficulty="hard",
        use_ward=False,
        shops=tuple(shops),
        metadata={
            "scope": "full_tower",
            "pcg_seed": seed,
            "pcg_theme": theme,
            "pcg_floors": floors,
        },
    )


def run_greedy_baseline(tower, *, max_steps=500):
    """Run a naive myopic greedy player (lowest-loss reachable action first)."""
    state = tower.initial
    for _ in range(max_steps):
        if state.at == tower.exit_at and (state.done & tower.required) == tower.required:
            return state
        contacts, cells = tower.reach(state.done, state.at)
        # 1. Always grab free items/keys/goals first
        free_action = None
        for idx, (origin, _direction) in contacts.items():
            ev = tower.events[idx]
            if ev.kind in ("goal", "key", "stat", "hp", "gold", "item"):
                nxt = tower.resolve(state, idx, origin)
                if nxt is not None:
                    free_action = nxt
                    if ev.kind == "goal":
                        break
        if free_action is not None:
            state = free_action
            continue

        # 2. Otherwise pick the reachable monster/door with minimum immediate HP loss
        # (intentionally naive: favors low-cost doors/fights without lookahead)
        candidates = []
        for idx, (origin, _direction) in contacts.items():
            ev = tower.events[idx]
            nxt = tower.resolve(state, idx, origin)
            if nxt is None:
                continue
            loss = state.hp - nxt.hp
            # Greedy heuristic: prefer doors with available keys only after zero-loss fights,
            # or fight the lowest-loss monster (breaks ties by reverse coordinate to mimic right-first bias)
            priority = (loss, 0 if ev.kind == "monster" else 1, -ev.at[1], ev.at[2])
            candidates.append((priority, nxt))

        # 3. Also consider immediate shop HP/DEF buy if affordable and no zero-loss action
        if tower.shops:
            for s_idx, shop in enumerate(tower.shops):
                sc = tower._find_shop_contact(cells, shop, state.at)
                if sc is None:
                    continue
                origin, _ = sc
                for o_idx, opt in enumerate(shop.options):
                    nxt = tower.resolve_shop(state, s_idx, o_idx, origin)
                    if nxt is not None and opt.hp > 0:
                        candidates.append(((5, 2, s_idx, o_idx), nxt))

        if not candidates:
            return None
        candidates.sort(key=lambda item: item[0])
        state = candidates[0][1]
    return None


def compute_layout_symmetry(tower):
    """Measure horizontal mirror symmetry across all floors (0.0 to 1.0)."""
    by_floor = {}
    for f, x, y in tower.cells:
        by_floor.setdefault(f, set()).add((x, y))
    if not by_floor:
        return 0.0
    scores = []
    for pts in by_floor.values():
        xs = [x for x, _ in pts]
        min_x, max_x = min(xs), max(xs)
        matched = sum(1 for x, y in pts if (min_x + max_x - x, y) in pts)
        scores.append(matched / len(pts))
    return round(sum(scores) / len(scores), 4)


def count_breakpoint_monsters(tower):
    """Count monsters where a +3 ATK gain reduces battle loss by >= 30%."""
    atk0 = tower.initial.attack
    def0 = tower.initial.defense
    ward0 = tower.initial.ward
    count = 0
    for ev in tower.events:
        if ev.kind != "monster":
            continue
        base_loss = tower.battle_loss(ev.value, atk0, def0, ward0)
        boosted_loss = tower.battle_loss(ev.value, atk0 + 3, def0, ward0)
        if boosted_loss is None:
            continue
        if base_loss is None or (base_loss > 0 and (base_loss - boosted_loss) / base_loss >= 0.30):
            count += 1
    return count


def evaluate_tower_aesthetics(tower, *, seconds=5.0, width=200, min_anti_greedy_gap=0.05):
    """Run Solver-in-the-Loop verification and compute Magic Tower aesthetic quality metrics."""
    is_healthy, health_reason = validate_tower_health(tower)
    if not is_healthy:
        return {"passed": False, "reason": f"health_check:{health_reason}"}

    solution, _ = solve_tower(tower, seconds=seconds, width=width)
    if solution is None:
        return {"passed": False, "reason": "unsolved"}

    route = tower.unpack_route(solution)
    final, counts, lowest = tower.verify_records(route, require_economy=True)

    greedy_final = run_greedy_baseline(tower)
    greedy_hp = greedy_final.hp if greedy_final is not None else None
    if greedy_hp is None:
        anti_greedy_gap = 1.0
    else:
        anti_greedy_gap = round(max(0.0, (final.hp - greedy_hp) / max(1, final.hp)), 4)

    symmetry = compute_layout_symmetry(tower)
    breakpoints = count_breakpoint_monsters(tower)
    min_hp_ratio = round(lowest / max(1, tower.initial.hp), 4)

    # Composite aesthetic score (0-100)
    score = 0.0
    score += 30.0 * symmetry
    score += 30.0 * min(1.0, anti_greedy_gap / 0.25)
    score += 20.0 * min(1.0, breakpoints / 4.0)
    # Tension bonus: sweet spot is lowest HP between 5% and 70% of initial HP
    if 0.05 <= min_hp_ratio <= 0.75:
        score += 20.0
    elif min_hp_ratio > 0:
        score += 10.0

    passed = (
        symmetry >= 0.75
        and breakpoints >= 1
        and anti_greedy_gap >= min_anti_greedy_gap
        and lowest > 0
    )

    return {
        "passed": passed,
        "reason": "ok" if passed else "aesthetic_gate_failed",
        "aesthetic_score": round(score, 2),
        "symmetry_score": symmetry,
        "breakpoint_monsters": breakpoints,
        "optimal_hp": final.hp,
        "minimum_hp": lowest,
        "min_hp_ratio": min_hp_ratio,
        "greedy_hp": greedy_hp,
        "anti_greedy_gap": anti_greedy_gap,
        "counts": counts,
        "route": route,
        "final_gold": getattr(final, "gold", None),
    }


def generate_synthetic_dataset(
    output_path,
    *,
    count=6,
    seed_start=100,
    floors=2,
    themes=THEMES,
    seconds=5.0,
    width=200,
    min_anti_greedy_gap=0.05,
):
    """Generate verified, aesthetically filtered synthetic towers as JSONL (split='synthetic')."""
    records = []
    seed = seed_start
    attempts = 0
    max_attempts = max(count * 8, 20)

    while len(records) < count and attempts < max_attempts:
        theme = themes[attempts % len(themes)]
        tower = generate_tower(seed, floors=floors, theme=theme)
        qa = evaluate_tower_aesthetics(
            tower, seconds=seconds, width=width, min_anti_greedy_gap=min_anti_greedy_gap,
        )
        attempts += 1
        seed += 1
        if not qa["passed"]:
            continue

        records.append({
            "schema_version": 1,
            "work": {
                "id": f"pcg-{theme}-s{seed - 1}",
                "title": f"Synthetic {theme} Tower #{seed - 1}",
                "source_url": "synthetic://mota-pcg/v1",
                "revision": f"pcg-v1-s{seed - 1}",
                "license": "CC0-1.0",
                "split": "synthetic",
            },
            "tower": {
                "id": tower.name,
                "scope": "full_tower",
                "objective": tower.objective,
                "initial": asdict(tower.initial),
                "goal_event": tower.boss_at,
                "terminal_position": tower.exit_at,
                "key_names": tower.key_names,
            },
            "search": {"seconds": seconds, "width": width},
            "pcg": {
                "seed": seed - 1,
                "theme": theme,
                "floors": floors,
                "aesthetic_score": qa["aesthetic_score"],
                "symmetry_score": qa["symmetry_score"],
                "breakpoint_monsters": qa["breakpoint_monsters"],
                "greedy_hp": qa["greedy_hp"],
                "anti_greedy_gap": qa["anti_greedy_gap"],
            },
            "label": {
                "final_hp": qa["optimal_hp"],
                "minimum_hp": qa["minimum_hp"],
                "final_gold": qa["final_gold"],
                "counts": qa["counts"],
                "route": qa["route"],
            },
        })

    if output_path is not None:
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        encoded = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)
        with NamedTemporaryFile(dir=out.parent, delete=False) as handle:
            pending = Path(handle.name)
            try:
                handle.write(encoded.encode("utf-8"))
                handle.close()
                pending.replace(out)
            finally:
                pending.unlink(missing_ok=True)

    return records

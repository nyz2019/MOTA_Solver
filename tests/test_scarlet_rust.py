"""Differential tests for `rust/scarlet_rs` PyO3 acceleration, RoomGraphBuilder, and fallback safety."""
import os
from pathlib import Path
import subprocess
import sys

import pytest

from scarlet.cradle_rules import CradleRuleSet, build_cradle_loadout, cradle_dominance_key, load_cradle_world
from scarlet.domain import EventSpec, EventState, Location, ResourceBar, ScarletState, StatTriple, WorldSpec
from scarlet.fast_hud import RoomGraphBuilder
from scarlet.rust_bridge import HAS_SCARLET_RUST, solve_cradle_beam_with_rust, solve_cradle_with_rust
from scarlet.solver import solve_exact


def test_room_graph_builder_compresses_corridors_and_builds_macro_keys():
    # 5x3 L-shaped corridor with a junction at (2, 1) and POIs at (0, 1), (4, 1), (2, 2)
    walkable = {(0, 1), (1, 1), (2, 1), (3, 1), (4, 1), (2, 2)}
    pois = {(0, 1), (4, 1), (2, 2)}
    res = RoomGraphBuilder.build_compressed_room(
        region_id="test_room",
        cols=5,
        rows=3,
        walkable=walkable,
        poi_positions=pois,
        prefix="r",
    )
    assert res["original_walkable_cells"] == 6
    # Intermediate corridor tiles (1,1) and (3,1) are compressed out; junction (2,1) + 3 POIs remain
    assert res["compressed_vertices"] == 4
    assert res["macro_keys"]["r_0_1->r_2_1"] == ["Right", "Right"]
    assert res["macro_keys"]["r_2_1->r_4_1"] == ["Right", "Right"]
    assert res["macro_keys"]["r_2_1->r_2_2"] == ["Down"]
    assert res["macro_keys"]["r_2_2->r_2_1"] == ["Up"]


def _build_micro_cradle_world(*, include_unknown_branch: bool = False) -> tuple[WorldSpec, ScarletState]:
    rules = CradleRuleSet()
    bat = {
        "name": "暗影魔蝠",
        "hp": 50,
        "attack": 25,
        "defense": 4,
        "speed": 7,
        "traits": ["迅翼追击"],
    }
    specs = [
        EventSpec("gem", "r", "G", "pickup", priority=10, once=True, effect=(("atk_delta", 1), ("shield_delta", 3))),
        EventSpec("bat", "r", "M", "battle", priority=10, once=True, effect=tuple(sorted(bat.items()))),
    ]
    ev_states = [
        EventState("bat", True, False, "available", "M", values=(("enemy_hp", 50),)),
        EventState("gem", True, False, "available", "G"),
    ]
    vertices = ["S", "G", "M", "X"]
    edges = [("S", "G"), ("G", "S"), ("S", "M"), ("M", "X")]
    if include_unknown_branch:
        guard = {"name": "测试未知怪", "hp": 300, "attack": 60, "defense": 20, "speed": 2, "traits": ["未知神秘特性"]}
        specs.append(EventSpec("guard", "r", "U", "battle", priority=10, once=True, effect=tuple(sorted(guard.items()))))
        ev_states.append(EventState("guard", True, False, "available", "U", values=(("enemy_hp", 300),)))
        vertices.append("U")
        edges.append(("S", "U"))

    s0 = ScarletState(
        ruleset_id=rules.ruleset_id,
        location=Location("r", "S"),
        hp=ResourceBar(1100, 1100, "health"),
        second_bar=ResourceBar(6, 10, "mp"),
        attack=StatTriple(7),
        defense=StatTriple(6),
        shield=StatTriple(3),
        speed=StatTriple(5),
        key_a=0,
        key_b=0,
        key_c=0,
        flower_icon=1,
        loadout=build_cradle_loadout(),
        events=tuple(sorted(ev_states, key=lambda e: e.id)),
        completeness="fully_known_for_ruleset",
    )
    world = WorldSpec(
        world_id="micro_cradle_diff",
        ruleset_id=rules.ruleset_id,
        region_id="r",
        vertices=tuple(vertices),
        edges=tuple(edges),
        goal_vertex="X",
        event_specs=tuple(specs),
        initial_state=s0,
    )
    return world, s0


def test_rust_vs_python_exact_differential_and_unknown_honesty():
    if not HAS_SCARLET_RUST:
        pytest.skip("scarlet._rust_core native extension not built in this environment")

    rules = CradleRuleSet()
    world, s0 = _build_micro_cradle_world(include_unknown_branch=False)
    py_res = solve_exact(world, rules, initial_state=s0, objective="min_hp_then_steps", dominance_fn=cradle_dominance_key, use_rust=False)
    rs_res = solve_cradle_with_rust(world, rules, initial_state=s0, objective="min_hp_then_steps", use_pareto=True)

    assert rs_res.status == py_res.status == "OPTIMAL"
    assert rs_res.optimal_proven is True
    assert rs_res.replay_valid is True
    assert rs_res.cumulative_cost == py_res.cumulative_cost == (0, 5)  # 3x Q + move M + move X
    assert rs_res.final_state.hp.current == py_res.final_state.hp.current

    beam_res = solve_cradle_beam_with_rust(world, rules, initial_state=s0, beam_width=32, max_depth=16)
    assert beam_res.status == "HEURISTIC"
    assert beam_res.optimal_proven is False
    assert beam_res.replay_valid is True
    assert beam_res.cumulative_cost[0] == 0

    # With an unverified trait branch reachable, Rust MUST NOT claim OPTIMAL
    unk_world, unk_s0 = _build_micro_cradle_world(include_unknown_branch=True)
    unk_rs = solve_cradle_with_rust(unk_world, rules, initial_state=unk_s0, objective="min_hp_then_steps", use_pareto=True)
    assert unk_rs.status == "INCOMPLETE"
    assert unk_rs.optimal_proven is False
    assert unk_rs.unknown_branch_count > 0


def test_disable_rust_env_falls_back_cleanly():
    env = dict(os.environ)
    env["SCARLET_DISABLE_RUST"] = "1"
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    out = subprocess.check_output(
        [sys.executable, "-c", "from scarlet.rust_bridge import HAS_SCARLET_RUST; print(HAS_SCARLET_RUST)"],
        env=env,
        text=True,
    ).strip()
    assert out == "False"


def test_optional_external_rust_parity_on_all_three_real_cradle_worlds():
    if not HAS_SCARLET_RUST:
        pytest.skip("scarlet._rust_core native extension not built in this environment")

    cases = [
        ("/home/antigravity/scarlet_game/cradle_handoff/cradle_out/cradle_world.json", (243, 19), 982),
        ("/home/antigravity/scarlet_game/fast_cradle_handoff/fast_out/cradle_mid_world.json", (938, 13), 249),
        ("/home/antigravity/scarlet_game/fast_cradle_handoff_v2/fast_out/cradle_mid_world.json", (1848, 29), 66),
    ]
    rules = CradleRuleSet()
    ran = 0
    for path_str, expected_cost, expected_hp in cases:
        p = Path(path_str)
        if not p.is_file():
            continue
        ran += 1
        w, s0 = load_cradle_world(p)
        res = solve_cradle_with_rust(w, rules, initial_state=s0, objective="min_hp_then_steps", max_expansions=200_000, use_pareto=True)
        assert res.status == "OPTIMAL"
        assert res.optimal_proven is True
        assert res.replay_valid is True
        assert res.cumulative_cost == expected_cost
        assert res.final_state.hp.current == expected_hp
    if ran == 0:
        pytest.skip("No external real Cradle worlds mounted")


def test_rust_v4_differential_parity_all_c1_relic_enemies():
    import json
    from pathlib import Path
    from scarlet.cradle_rules import simulate_cradle_battle
    from scarlet.live_save import DEFAULT_SCARLET_DB_DIR
    from scarlet.rust_bridge import HAS_SCARLET_RUST, simulate_cradle_battle_with_rust

    if not HAS_SCARLET_RUST:
        pytest.skip("scarlet._rust_core not built")
    c1_path = DEFAULT_SCARLET_DB_DIR / "levels" / "challenge" / "C1_Relic.json"
    if not c1_path.is_file():
        pytest.skip("C1_Relic.json dataset not present")

    c1 = json.loads(c1_path.read_text(encoding="utf-8"))
    unique_enemies = {}
    for room in c1["rooms"].values():
        for m in room.get("monsters", ()):
            unique_enemies[m["name"]] = m
    assert len(unique_enemies) >= 40

    for name, m in unique_enemies.items():
        skills = m.get("skills") or {}
        enemy = {
            "name": name,
            "hp": int(m["hp"]),
            "attack": int(m["atk"]),
            "defense": int(m["def"]),
            "speed": int(m["spd"]),
            "mp": int(m.get("mp", 0) or 0),
            "traits": list(skills.keys()),
        }
        phys_res = float(m.get("phys_res", 0.0) or 0.0)
        for hatk, hdef, hshd, hspd in ((10, 8, 5, 6), (25, 18, 25, 10), (50, 35, 60, 15)):
            py_loss = simulate_cradle_battle(
                hero_atk=hatk,
                hero_def=hdef,
                hero_shield=hshd,
                hero_speed=hspd,
                enemy=enemy,
                enemy_phys_res=phys_res,
            )
            rs_loss = simulate_cradle_battle_with_rust(
                hero_atk=hatk,
                hero_def=hdef,
                hero_shield=hshd,
                hero_speed=hspd,
                enemy=enemy,
                enemy_phys_res=phys_res,
            )
            assert rs_loss == py_loss, f"Mismatch on {name} ({hatk}/{hdef}): rust={rs_loss} != py={py_loss}"


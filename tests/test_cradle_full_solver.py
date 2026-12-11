"""Unit tests for 《王女摇篮》 (C1-Relic) full-map simulator and solver."""

from __future__ import annotations

from scarlet.cradle_full_solver import (
    CradleFullAction,
    CradleFullSimulator,
    load_c1_relic_map,
    solve_cradle_full_map,
)


def test_load_c1_relic_map_ground_truth() -> None:
    cmap = load_c1_relic_map()
    assert len(cmap.rooms) == 33
    assert cmap.start_room == "Relic_00"
    assert cmap.start_pos == (12, 13)
    assert len(cmap.exp_monster_indices) == 214
    assert len(cmap.ability_seed_indices) == 3
    assert cmap.sentinel_boss_idx is not None
    assert set(cmap.boss_phase_idx.keys()) == {1, 2, 3}
    # Verify exact TileSet passability: all playable doors/items/consumables sit on walkable tiles
    for d in cmap.doors:
        assert d.pos not in cmap.rooms[d.room_id].blocked
    for it in cmap.items:
        assert it.pos not in cmap.rooms[it.room_id].blocked
    for c in cmap.consumables:
        assert c.pos not in cmap.rooms[c.room_id].blocked


def test_initial_reachability_and_relic00_free_items() -> None:
    cmap = load_c1_relic_map()
    sim = CradleFullSimulator(cmap)
    s0 = sim.make_initial_state()
    assert s0.hp == 1100 and s0.max_hp == 1100
    assert s0.atk == 7 and s0.defense == 6 and s0.shield == 3 and s0.speed == 5
    reach = sim.compute_reachability(s0, allow_traps=False)
    free_item_names = [cmap.items[i].name for i, _ in reach["free_items"]]
    assert free_item_names.count("黄钥匙") >= 2
    assert "魂水溶剂" in free_item_names


def test_blood_point_door_fallback_and_hpmax_consumable() -> None:
    cmap = load_c1_relic_map()
    # Level 1 blood point cannot open yellow/blue doors via blood points
    sim_lv1 = CradleFullSimulator(cmap, blood_point_level_override=1)
    s1 = sim_lv1.make_initial_state()
    ydoor = next(d.idx for d in cmap.doors if d.check_item_id == 1)
    bdoor = next(d.idx for d in cmap.doors if d.check_item_id == 2)
    assert sim_lv1.can_open_door(s1, ydoor, use_blood_point=True) == (False, 0, 0)
    assert sim_lv1.can_open_door(s1, bdoor, use_blood_point=True) == (False, 0, 0)

    # Level 7 blood point unlocks both yellow (-1 BP) and blue (-3 BP) door fallback
    sim_lv7 = CradleFullSimulator(cmap, blood_point_level_override=7)
    s7 = sim_lv7.make_initial_state()
    s7.blood_points = 5
    assert sim_lv7.can_open_door(s7, ydoor, use_blood_point=True) == (True, 0, 1)
    assert sim_lv7.can_open_door(s7, bdoor, use_blood_point=True) == (True, 0, 3)

    # HPMAX consumable increases max_hp by v and current hp by v // 2
    hpmax_idx = next(c.idx for c in cmap.consumables if c.ctype == "HPMAX")
    v = cmap.consumables[hpmax_idx].value
    s_hp = sim_lv1.make_initial_state()
    s_hp.hp = 500
    nxt = sim_lv1.apply_action(s_hp, CradleFullAction("collect_consumable", hpmax_idx))
    assert nxt is not None
    assert nxt.max_hp == 1100 + v
    assert nxt.hp == 500 + v // 2


def test_immediate_level_up_growth() -> None:
    cmap = load_c1_relic_map()
    sim = CradleFullSimulator(cmap, immediate_level_up=True)
    s = sim.make_initial_state()
    lv_before, atk_before, max_hp_before = s.level, s.atk, s.max_hp
    # Grant enough EXP to trigger at least one level up from codex/levels.json
    sim._grant_exp(s, 300)
    assert s.level > lv_before
    assert s.atk > atk_before
    assert s.max_hp > max_hp_before


def test_aura_remnant_and_q_skill_interactions() -> None:
    cmap = load_c1_relic_map()
    sim = CradleFullSimulator(cmap)
    s = sim.make_initial_state()

    # Relic_09 秘法祭司 (不屈号令 50%) boosts effective HP of Relic_09 monsters by +50%
    priest_idx = next(m.idx for m in cmap.monsters if m.room_id == "Relic_09" and m.name == "秘法祭司")
    assert sim.room_aura_hp_bonus(s, "Relic_09") == 0.5
    assert sim.effective_monster_hp(s, priest_idx) == 900

    # Q【血嗜斩】 with 威压 (HP > 50% max_hp) deals 1.65*ATK + 0.005*max_hp; at ATK=29, max_hp=2600 -> 60
    s.atk = 29
    s.max_hp = 2600
    s.hp = 2000
    dmg_high, heal_high = sim.preview_q_skill(s, priest_idx)
    assert dmg_high == 60 and heal_high == 21
    # Apply 1 Q cast and verify effective HP drops by exactly 60 (900 -> 840)
    s_after_q = sim.apply_action(s, CradleFullAction("cast_q", priest_idx))
    assert s_after_q is not None
    assert sim.effective_monster_hp(s_after_q, priest_idx) == 840

    # 命落终影 (Phase 2 Boss) is immune to Q map damage
    b2_idx = cmap.boss_phase_idx[2]
    dmg_b2, _ = sim.preview_q_skill(s, b2_idx)
    assert dmg_b2 == 0


def test_boss_phase3_20_mob_true_damage_execution() -> None:
    cmap = load_c1_relic_map()
    sim = CradleFullSimulator(cmap)
    s = sim.make_initial_state()
    s.atk = 500
    s.defense = 500
    s.shield = 500
    s.max_hp = 50000
    s.hp = 50000

    b3_idx = cmap.boss_phase_idx[3]
    # Phase 3 Boss has 长河虚像 -> direct melee is blocked (None)
    assert sim.preview_battle_loss(s, b3_idx) is None

    # Killing all 20 mobs in Relic_Boss_03 deals 20 * 5% = 100% max HP true damage, executing Phase 3 Boss
    b3_mobs = [m.idx for m in cmap.monsters if m.room_id == "Relic_Boss_03" and m.boss_phase == 0]
    assert len(b3_mobs) == 20
    for i, midx in enumerate(b3_mobs):
        nxt = sim.apply_action(s, CradleFullAction("fight", midx))
        assert nxt is not None
        s = nxt
        if i < 19:
            assert b3_idx in s.alive_monsters
            assert s.monster_hp[b3_idx] == 1000 - (i + 1) * 50
    assert s.boss3_mob_kills == 20
    assert b3_idx not in s.alive_monsters
    assert 3 in s.boss_phases_cleared


def test_q_skill_chips_aura_boss_below_aura_bonus() -> None:
    """Verify Q【血嗜斩】 chips an 【不屈号令】 aura holder all the way from 900 -> 0 (not stuck at 301)."""
    cmap = load_c1_relic_map()
    sim = CradleFullSimulator(cmap)
    s = sim.make_initial_state()
    s.atk = 29
    s.max_hp = 2600
    s.hp = 2000
    priest_idx = next(m.idx for m in cmap.monsters if m.room_id == "Relic_09" and m.name == "秘法祭司")
    assert sim.effective_monster_hp(s, priest_idx) == 900
    # 15 Q casts at 60 dmg each = 900 dmg -> kills 秘法祭司 cleanly and removes the +50% room aura
    for step in range(15):
        s.mp = 10
        nxt = sim.apply_action(s, CradleFullAction("cast_q", priest_idx))
        assert nxt is not None
        s = nxt
        expected = max(0, 900 - (step + 1) * 60)
        assert sim.effective_monster_hp(s, priest_idx) == expected
    assert priest_idx not in s.alive_monsters
    assert sim.room_aura_hp_bonus(s, "Relic_09") == 0.0


def test_full_map_topology_reachability_all_objectives() -> None:
    """Verify all 33 rooms, 214 EXP monsters, 3 ability seeds, and 3 boss phases are reachable."""
    from scarlet.cradle_full_solver import _collect_free_non_hp

    cmap = load_c1_relic_map()
    sim = CradleFullSimulator(cmap)
    st = sim.make_initial_state()
    st.atk = 300
    st.defense = 300
    st.shield = 1000
    st.hp = 50000
    st.max_hp = 50000
    st.keys = {1: 50, 2: 20, 3: 10, 4: 5}
    acts: list[CradleFullAction] = []
    for _ in range(1000):
        st = _collect_free_non_hp(sim, st, acts)
        if sim.is_victory(st):
            break
        reach = sim.compute_reachability(st, allow_traps=True)
        moved = False
        for didx, tc in reach["frontier_doors"].items():
            if sim.can_open_door(st, didx)[0]:
                nxt = sim.apply_action(st, CradleFullAction("open_door", didx), trap_cost=tc)
                if nxt is not None:
                    st = nxt
                    moved = True
                    break
        if moved:
            continue
        for midx, tc in reach["frontier_monsters"].items():
            if "长河虚像" in cmap.monsters[midx].trait_names():
                continue
            nxt = sim.apply_action(st, CradleFullAction("fight", midx), trap_cost=tc)
            if nxt is not None:
                st = nxt
                moved = True
                break
        if not moved:
            break
    assert sim.is_victory(st) is True
    assert st.exp_monsters_killed == 214
    assert len(st.ability_seeds) == 3
    assert sorted(st.boss_phases_cleared) == [1, 2, 3]
    assert st.boss3_mob_kills == 20


def test_solve_cradle_full_map_replay_integrity() -> None:
    res = solve_cradle_full_map(max_iterations=1500)
    assert res.replay_valid is True
    assert res.exp_monsters_total == 214
    assert res.ability_seeds_total == 3
    assert res.rooms_visited >= 13
    assert res.exp_monsters_killed >= 55
    assert len(res.actions) > 0

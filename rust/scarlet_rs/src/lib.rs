//! Isolated Rust/PyO3 exact & parallel beam search engine for Chronicle of Scarlet (`scarlet/`).

pub mod combat;
pub mod model;
pub mod search;

#[cfg(feature = "python")]
mod py_bindings {
    use pyo3::exceptions::PyValueError;
    use pyo3::prelude::*;

    use crate::combat::{
        compute_atb_enemy_attacks, compute_blood_slash_q, compute_swift_wing_battle_loss,
        compute_vanilla_battle_loss, simulate_cradle_v4_battle,
    };
    use crate::model::{
        ActionCore, BattleSpec, CradleV4Traits, EnemyTraitProfile, EventKindCore, EventSpecCore,
        ObjectiveCore, PickupSpec, StateCore, WorldCore,
    };
    use crate::search::{solve_beam_core, solve_exact_core, SearchResultCore};

    #[pyfunction]
    fn py_compute_atb_enemy_attacks(hits_needed: i32, hero_speed: i32, enemy_speed: i32) -> i32 {
        compute_atb_enemy_attacks(hits_needed, hero_speed, enemy_speed)
    }

    #[pyfunction]
    #[pyo3(signature = (hero_atk, hero_def, hero_shield, hero_speed, enemy_hp, enemy_atk, enemy_def, enemy_speed, enemy_phys_res=0.0, preemptive_hits=0))]
    fn py_compute_vanilla_battle_loss(
        hero_atk: i32,
        hero_def: i32,
        hero_shield: i32,
        hero_speed: i32,
        enemy_hp: i32,
        enemy_atk: i32,
        enemy_def: i32,
        enemy_speed: i32,
        enemy_phys_res: f64,
        preemptive_hits: i32,
    ) -> Option<i32> {
        compute_vanilla_battle_loss(
            hero_atk,
            hero_def,
            hero_shield,
            hero_speed,
            enemy_hp,
            enemy_atk,
            enemy_def,
            enemy_speed,
            enemy_phys_res,
            preemptive_hits,
        )
    }

    #[pyfunction]
    fn py_compute_swift_wing_battle_loss(
        hero_atk: i32,
        hero_def: i32,
        hero_shield: i32,
        hero_speed: i32,
        enemy_hp: i32,
        enemy_atk: i32,
        enemy_def: i32,
        enemy_speed: i32,
        extra_ratio_bps: i32,
    ) -> Option<i32> {
        compute_swift_wing_battle_loss(
            hero_atk,
            hero_def,
            hero_shield,
            hero_speed,
            enemy_hp,
            enemy_atk,
            enemy_def,
            enemy_speed,
            extra_ratio_bps,
        )
    }

    #[pyfunction]
    fn py_compute_blood_slash_q(atk: i32, hp_cur: i32, hp_max: i32, kuxiu: bool) -> (i32, i32) {
        compute_blood_slash_q(atk, hp_cur, hp_max, kuxiu)
    }

    fn decode_v4_traits(p: &[i32]) -> CradleV4Traits {
        let g = |i: usize| p.get(i).copied().unwrap_or(0);
        CradleV4Traits {
            enemy_mp: g(0),
            swagger_bps: g(1),
            quench_bonus: g(2),
            swift_wing_bps: g(3),
            ether_blade_bps: g(4),
            shield_block_flat: g(5),
            shield_block_def_bps: g(6),
            bite_bps: g(7),
            burst_uses: g(8),
            burst_mult_bps: g(9),
            burst_stun: g(10),
            firestar_uses: g(11),
            firestar_charge: g(12),
            firestar_mult_bps: g(13),
            thorns_bps: g(14),
            kuxiu_bps: g(15),
            immune_map_damage: g(16) != 0,
            unbeatable_melee: g(17) != 0,
            bone_harvest_bps: g(18),
            aura_max_hp_bps: g(19),
            remnant_kills: g(20),
        }
    }

    #[pyfunction]
    #[pyo3(signature = (hero_atk, hero_def, hero_shield, hero_speed, enemy_cur_hp, enemy_max_hp, enemy_atk, enemy_def, enemy_speed, enemy_phys_res, trait_ints))]
    fn py_simulate_cradle_battle(
        hero_atk: i32,
        hero_def: i32,
        hero_shield: i32,
        hero_speed: i32,
        enemy_cur_hp: i32,
        enemy_max_hp: i32,
        enemy_atk: i32,
        enemy_def: i32,
        enemy_speed: i32,
        enemy_phys_res: f64,
        trait_ints: Vec<i32>,
    ) -> Option<i32> {
        let t = decode_v4_traits(&trait_ints);
        simulate_cradle_v4_battle(
            hero_atk,
            hero_def,
            hero_shield,
            hero_speed,
            enemy_cur_hp,
            enemy_max_hp,
            enemy_atk,
            enemy_def,
            enemy_speed,
            enemy_phys_res,
            &t,
        )
    }

    /// Tuple encoding for a single event from Python:
    /// `(id, vertex, priority, once, kind_code, payload_ints, phys_res)`
    /// - `kind_code`: 0=Door, 1=Battle, 2=Pickup, 3=Unknown
    type PyEventTuple = (u16, u16, i32, bool, u8, Vec<i32>, f64);

    /// Tuple encoding for initial state:
    /// `([vertex, hp, hp_max, mp, mp_max, atk, def, shield, speed, key_a, key_b, key_c, flower], (consumed_lo, consumed_hi), damaged_enemies)`
    type PyStateTuple = (Vec<i32>, (u64, u64), Vec<(u16, i32)>);

    fn decode_state(s: PyStateTuple) -> PyResult<StateCore> {
        let (vals, (mask_lo, mask_hi), mut damaged) = s;
        if vals.len() < 13 {
            return Err(PyValueError::new_err("initial_state scalars require 13 ints"));
        }
        let consumed_mask = (mask_lo as u128) | ((mask_hi as u128) << 64);
        damaged.sort_by_key(|&(id, _)| id);
        Ok(StateCore {
            vertex: vals[0] as u16,
            hp: vals[1],
            hp_max: vals[2],
            mp: vals[3],
            mp_max: vals[4],
            atk: vals[5],
            def: vals[6],
            shield: vals[7],
            speed: vals[8],
            key_a: vals[9],
            key_b: vals[10],
            key_c: vals[11],
            flower: vals[12],
            consumed_mask,
            damaged_enemies: damaged,
        })
    }

    fn encode_result(py: Python<'_>, res: SearchResultCore) -> PyResult<PyObject> {
        let dict = pyo3::types::PyDict::new_bound(py);
        dict.set_item("status", res.status)?;
        dict.set_item("optimal_proven", res.optimal_proven)?;
        dict.set_item("hp_loss", res.hp_loss)?;
        dict.set_item("steps", res.steps)?;
        dict.set_item("path", res.path)?;
        let actions_py: Vec<(&'static str, u16)> = res
            .actions
            .iter()
            .map(|a| match *a {
                ActionCore::Move(dst) => ("move", dst),
                ActionCore::CastSkillQ(dst) => ("cast_q", dst),
                ActionCore::UseBloodPoint => ("use_blood_point", 0),
            })
            .collect();
        dict.set_item("actions", actions_py)?;
        dict.set_item("expanded_count", res.expanded_count)?;
        dict.set_item("unknown_branch_count", res.unknown_branch_count)?;
        dict.set_item("cutoff_reason", res.cutoff_reason)?;
        dict.set_item("replay_valid", res.replay_valid)?;
        if let Some(st) = res.final_state {
            let st_dict = pyo3::types::PyDict::new_bound(py);
            st_dict.set_item("vertex", st.vertex)?;
            st_dict.set_item("hp", st.hp)?;
            st_dict.set_item("hp_max", st.hp_max)?;
            st_dict.set_item("mp", st.mp)?;
            st_dict.set_item("mp_max", st.mp_max)?;
            st_dict.set_item("atk", st.atk)?;
            st_dict.set_item("def", st.def)?;
            st_dict.set_item("shield", st.shield)?;
            st_dict.set_item("speed", st.speed)?;
            st_dict.set_item("key_a", st.key_a)?;
            st_dict.set_item("key_b", st.key_b)?;
            st_dict.set_item("key_c", st.key_c)?;
            st_dict.set_item("flower", st.flower)?;
            st_dict.set_item("consumed_lo", st.consumed_mask as u64)?;
            st_dict.set_item("consumed_hi", (st.consumed_mask >> 64) as u64)?;
            st_dict.set_item("damaged_enemies", st.damaged_enemies)?;
            dict.set_item("final_state", st_dict)?;
        } else {
            dict.set_item("final_state", py.None())?;
        }
        Ok(dict.into_py(py))
    }

    #[pyclass]
    pub struct ScarletRustWorld {
        core: WorldCore,
    }

    #[pymethods]
    impl ScarletRustWorld {
        #[new]
        #[pyo3(signature = (num_vertices, goal_vertex, edges, events, allow_blood_point=true, allow_skill_q=true, preemptive_hits=0))]
        fn new(
            num_vertices: u16,
            goal_vertex: u16,
            edges: Vec<(u16, u16)>,
            events: Vec<PyEventTuple>,
            allow_blood_point: bool,
            allow_skill_q: bool,
            preemptive_hits: i32,
        ) -> PyResult<Self> {
            if events.len() > 128 {
                return Err(PyValueError::new_err(
                    "scarlet_rs supports up to 128 events in u128 bitmask",
                ));
            }
            let mut adj: Vec<Vec<u16>> = vec![Vec::new(); num_vertices as usize];
            for (src, dst) in edges {
                if src < num_vertices && dst < num_vertices {
                    adj[src as usize].push(dst);
                }
            }
            for nbrs in &mut adj {
                nbrs.sort_unstable();
                nbrs.dedup();
            }

            let mut ev_cores: Vec<EventSpecCore> = Vec::with_capacity(events.len());
            let mut events_at: Vec<Vec<u16>> = vec![Vec::new(); num_vertices as usize];

            for (idx, (id, vertex, priority, once, kind_code, payload, phys_res)) in
                events.into_iter().enumerate()
            {
                if id as usize != idx {
                    return Err(PyValueError::new_err("event ids must be contiguous 0..N-1"));
                }
                let kind = match kind_code {
                    0 => {
                        let key_slot = payload.first().copied().unwrap_or(0) as u8;
                        EventKindCore::Door { key_slot }
                    }
                    1 => {
                        if payload.len() < 9 {
                            return Err(PyValueError::new_err("battle payload requires 9 ints"));
                        }
                        let melee_profile = match payload[4] {
                            0 => EnemyTraitProfile::Vanilla,
                            1 => EnemyTraitProfile::SwiftWing {
                                extra_ratio_bps: payload[5],
                            },
                            3 => {
                                if payload.len() < 30 {
                                    return Err(PyValueError::new_err(
                                        "CradleV4 battle payload requires 30 ints",
                                    ));
                                }
                                EnemyTraitProfile::CradleV4(decode_v4_traits(&payload[9..30]))
                            }
                            _ => EnemyTraitProfile::Unverified,
                        };
                        EventKindCore::Battle(BattleSpec {
                            hp: payload[0],
                            attack: payload[1],
                            defense: payload[2],
                            speed: payload[3],
                            phys_res,
                            melee_profile,
                            has_kuxiu: payload[6] != 0,
                            skill_q_unverified: payload[7] != 0,
                            mp_delta: payload[8],
                        })
                    }
                    2 => {
                        if payload.len() < 10 {
                            return Err(PyValueError::new_err("pickup payload requires 10 ints"));
                        }
                        EventKindCore::Pickup(PickupSpec {
                            key_a: payload[0],
                            key_b: payload[1],
                            key_c: payload[2],
                            atk: payload[3],
                            def: payload[4],
                            shield: payload[5],
                            speed: payload[6],
                            hp_max: payload[7],
                            hp_cur: payload[8],
                            mp: payload[9],
                        })
                    }
                    _ => EventKindCore::Unknown,
                };
                if vertex < num_vertices {
                    events_at[vertex as usize].push(id);
                }
                ev_cores.push(EventSpecCore {
                    id,
                    vertex,
                    priority,
                    once,
                    kind,
                });
            }

            for list in &mut events_at {
                list.sort_by_key(|&id| (ev_cores[id as usize].priority, id));
            }

            Ok(Self {
                core: WorldCore {
                    num_vertices,
                    goal_vertex,
                    adj,
                    events_at,
                    events: ev_cores,
                    allow_blood_point,
                    allow_skill_q,
                    preemptive_hits,
                },
            })
        }

        #[pyo3(signature = (initial_state, objective="min_hp_then_steps", max_expansions=200000, use_pareto=true))]
        fn solve_exact(
            &self,
            py: Python<'_>,
            initial_state: PyStateTuple,
            objective: &str,
            max_expansions: usize,
            use_pareto: bool,
        ) -> PyResult<PyObject> {
            let obj = match objective {
                "min_hp_then_steps" => ObjectiveCore::MinHpThenSteps,
                "min_steps_then_hp" => ObjectiveCore::MinStepsThenHp,
                _ => return Err(PyValueError::new_err(format!("Unsupported objective: {objective}"))),
            };
            let s0 = decode_state(initial_state)?;
            let res = py.allow_threads(|| {
                solve_exact_core(&self.core, &s0, obj, max_expansions, use_pareto)
            });
            encode_result(py, res)
        }

        #[pyo3(signature = (initial_state, beam_width=256, max_depth=64))]
        fn solve_beam(
            &self,
            py: Python<'_>,
            initial_state: PyStateTuple,
            beam_width: usize,
            max_depth: usize,
        ) -> PyResult<PyObject> {
            let s0 = decode_state(initial_state)?;
            let res = py.allow_threads(|| solve_beam_core(&self.core, &s0, beam_width, max_depth));
            encode_result(py, res)
        }
    }

    #[pymodule]
    fn _rust_core(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_class::<ScarletRustWorld>()?;
        m.add_function(wrap_pyfunction!(py_compute_atb_enemy_attacks, m)?)?;
        m.add_function(wrap_pyfunction!(py_compute_vanilla_battle_loss, m)?)?;
        m.add_function(wrap_pyfunction!(py_compute_swift_wing_battle_loss, m)?)?;
        m.add_function(wrap_pyfunction!(py_compute_blood_slash_q, m)?)?;
        m.add_function(wrap_pyfunction!(py_simulate_cradle_battle, m)?)?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use crate::combat::{
        compute_atb_enemy_attacks, compute_blood_slash_q, compute_swift_wing_battle_loss,
        compute_vanilla_battle_loss,
    };
    use crate::model::{
        BattleSpec, EnemyTraitProfile, EventKindCore, EventSpecCore, ObjectiveCore, PickupSpec,
        StateCore, WorldCore,
    };
    use crate::search::{solve_beam_core, solve_exact_core};

    #[test]
    fn test_verified_atb_and_swift_wing_tie_break() {
        assert_eq!(compute_atb_enemy_attacks(10, 5, 7), 14);
        assert_eq!(compute_atb_enemy_attacks(10, 5, 5), 9);

        // Empirical Stone Slime (《绯染灾变》) 0-error checks
        assert_eq!(
            compute_vanilla_battle_loss(113, 72, 192, 33, 1150, 148, 79, 25, 0.01, 2),
            Some(1632)
        );
        assert_eq!(
            compute_vanilla_battle_loss(115, 72, 204, 33, 1150, 148, 79, 25, 0.01, 2),
            Some(1544)
        );

        // Empirical Shadow Bat & Young Bat tie-break checks
        assert_eq!(
            compute_swift_wing_battle_loss(7, 6, 3, 5, 50, 25, 4, 7, 2000),
            Some(521)
        );
        assert_eq!(
            compute_swift_wing_battle_loss(7, 7, 9, 5, 50, 25, 4, 7, 2000),
            Some(488)
        );
        assert_eq!(
            compute_swift_wing_battle_loss(8, 7, 6, 5, 40, 25, 4, 7, 2000),
            Some(296)
        );
        assert_eq!(
            compute_swift_wing_battle_loss(8, 7, 9, 5, 40, 25, 4, 7, 2000),
            Some(293)
        );
        assert_eq!(
            compute_swift_wing_battle_loss(7, 7, 3, 5, 80, 40, 6, 9, 2500),
            Some(5937)
        );
        assert_eq!(
            compute_swift_wing_battle_loss(8, 7, 12, 5, 80, 40, 6, 9, 2500),
            Some(2958)
        );
    }

    #[test]
    fn test_verified_q_blood_slash_and_kuxiu() {
        assert_eq!(compute_blood_slash_q(7, 1100, 1100, false), (17, 5));
        assert_eq!(compute_blood_slash_q(7, 550, 1100, false), (8, 24));
        assert_eq!(compute_blood_slash_q(7, 1100, 1100, true), (21, 5));
        assert_eq!(compute_blood_slash_q(7, 550, 1100, true), (10, 24));
    }

    #[test]
    fn test_exact_pareto_and_beam_on_micro_cradle() {
        // S(0) -> G(1, +1 ATK, +3 SHD) & S(0) -> M(2, Shadow Bat) -> X(3)
        let world = WorldCore {
            num_vertices: 4,
            goal_vertex: 3,
            adj: vec![vec![1, 2], vec![0], vec![3], vec![]],
            events_at: vec![vec![], vec![0], vec![1], vec![]],
            events: vec![
                EventSpecCore {
                    id: 0,
                    vertex: 1,
                    priority: 10,
                    once: true,
                    kind: EventKindCore::Pickup(PickupSpec {
                        key_a: 0,
                        key_b: 0,
                        key_c: 0,
                        atk: 1,
                        def: 0,
                        shield: 3,
                        speed: 0,
                        hp_max: 0,
                        hp_cur: 0,
                        mp: 0,
                    }),
                },
                EventSpecCore {
                    id: 1,
                    vertex: 2,
                    priority: 10,
                    once: true,
                    kind: EventKindCore::Battle(BattleSpec {
                        hp: 50,
                        attack: 25,
                        defense: 4,
                        speed: 7,
                        phys_res: 0.0,
                        melee_profile: EnemyTraitProfile::SwiftWing {
                            extra_ratio_bps: 2000,
                        },
                        has_kuxiu: false,
                        skill_q_unverified: false,
                        mp_delta: 1,
                    }),
                },
            ],
            allow_blood_point: false,
            allow_skill_q: true,
            preemptive_hits: 0,
        };
        let s0 = StateCore {
            vertex: 0,
            hp: 1100,
            hp_max: 1100,
            mp: 6,
            mp_max: 10,
            atk: 7,
            def: 6,
            shield: 3,
            speed: 5,
            key_a: 0,
            key_b: 0,
            key_c: 0,
            flower: 0,
            consumed_mask: 0,
            damaged_enemies: Vec::new(),
        };
        let exact = solve_exact_core(&world, &s0, ObjectiveCore::MinHpThenSteps, 50_000, true);
        assert_eq!(exact.status, "OPTIMAL");
        assert!(exact.optimal_proven);
        assert!(exact.replay_valid);
        // 3x Q kills 50 HP Shadow Bat (17*3=51) for 0 HP loss!
        assert_eq!(exact.hp_loss, 0);

        let beam = solve_beam_core(&world, &s0, 32, 16);
        assert_eq!(beam.status, "HEURISTIC");
        assert!(beam.replay_valid);
        assert_eq!(beam.hp_loss, 0);
    }

    #[test]
    fn test_cradle_v4_traits_parity() {
        use crate::combat::{compute_blood_slash_q_v4, simulate_cradle_v4_battle};
        use crate::model::CradleV4Traits;

        // 1. 虚张声势 (+30% ATK at full HP only)
        let swagger = CradleV4Traits {
            swagger_bps: 3000,
            ..Default::default()
        };
        let full_loss = simulate_cradle_v4_battle(12, 8, 5, 6, 100, 100, 20, 6, 5, 0.0, &swagger).unwrap();
        let chip_loss = simulate_cradle_v4_battle(12, 8, 5, 6, 99, 100, 20, 6, 5, 0.0, &swagger).unwrap();
        assert!(full_loss > chip_loss);

        // 2. 盾牌格挡 reduces both melee and Q Blood Slash
        let sb = CradleV4Traits {
            shield_block_flat: 3,
            shield_block_def_bps: 2500,
            ..Default::default()
        };
        let (q_dmg, _) = compute_blood_slash_q_v4(10, 1100, 1100, 8, 0.0, &sb);
        let (q_plain, _) = compute_blood_slash_q_v4(10, 1100, 1100, 8, 0.0, &CradleV4Traits::default());
        assert_eq!(q_plain - q_dmg, 5); // 3 + 0.25*8 = 5

        // 3. 爆裂化合物 + 焰火飞星 active ATB loop & 荆棘环身 reflect
        let mage = CradleV4Traits {
            enemy_mp: 10,
            burst_uses: 1,
            burst_mult_bps: 10_000,
            burst_stun: 2,
            firestar_uses: 5,
            firestar_charge: 4,
            firestar_mult_bps: 60_000,
            ..Default::default()
        };
        let mage_loss = simulate_cradle_v4_battle(15, 10, 10, 5, 120, 120, 20, 5, 5, 0.0, &mage).unwrap();
        assert!(mage_loss > 0);

        let thorns = CradleV4Traits {
            thorns_bps: 2500,
            ..Default::default()
        };
        let t_loss = simulate_cradle_v4_battle(20, 20, 0, 10, 100, 100, 10, 5, 5, 0.0, &thorns).unwrap();
        assert_eq!(t_loss, 25); // 25% of 100 dealt

        // 4. 命落终影 & 长河虚像
        let boss = CradleV4Traits {
            immune_map_damage: true,
            unbeatable_melee: true,
            ..Default::default()
        };
        assert_eq!(compute_blood_slash_q_v4(15, 1100, 1100, 0, 0.0, &boss).0, 0);
        assert_eq!(simulate_cradle_v4_battle(99, 99, 99, 99, 100, 100, 10, 0, 5, 0.0, &boss), None);
    }
}

//! Isolated Rust/PyO3 exact & parallel beam search engine for Chronicle of Scarlet (`scarlet/`).

pub mod combat;
pub mod macro_search;
pub mod model;
pub mod search;
pub mod universal_combat;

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
        enemy_cur_hp: Option<i32>,
        enemy_max_hp: i32,
        enemy_atk: i32,
        enemy_def: i32,
        enemy_speed: i32,
        enemy_phys_res: f64,
        trait_ints: Vec<i32>,
    ) -> Option<i32> {
        let t = decode_v4_traits(&trait_ints);
        if let Some(cur_hp) = enemy_cur_hp {
            return simulate_cradle_v4_battle(
                hero_atk,
                hero_def,
                hero_shield,
                hero_speed,
                cur_hp,
                enemy_max_hp,
                enemy_atk,
                enemy_def,
                enemy_speed,
                enemy_phys_res,
                &t,
            );
        }
        // Undamaged battle: route through exact f64 Cradle simulator so fractional
        // aura-scaled HP (e.g. 225 * 1.5 = 337.5) is never truncated to int before combat.
        let hero_spec = UniversalHeroSpec {
            atk: hero_atk,
            def: hero_def,
            shield: hero_shield,
            speed: hero_speed,
            ..UniversalHeroSpec::default()
        };
        let empty_skills: HashMap<String, String> = HashMap::new();
        let mut enemy_spec = UniversalEnemySpec::from_raw(
            enemy_max_hp,
            enemy_atk,
            enemy_def,
            enemy_speed,
            t.enemy_mp,
            enemy_phys_res,
            0.0,
            &[],
            &empty_skills,
        );
        enemy_spec.is_unbeatable_melee = t.unbeatable_melee;
        enemy_spec.has_immune_map_dmg = t.immune_map_damage;
        if t.swagger_bps > 0 {
            enemy_spec.has_swagger = true;
            enemy_spec.swagger_ratio = (t.swagger_bps as f64) / 10_000.0;
        }
        if t.bone_harvest_bps > 0 {
            enemy_spec.has_bone_harvest = true;
            enemy_spec.bone_harvest_ratio = (t.bone_harvest_bps as f64) / 10_000.0;
        }
        if t.shield_block_flat > 0 || t.shield_block_def_bps > 0 {
            enemy_spec.has_shield_block = true;
            enemy_spec.sb_flat = t.shield_block_flat as f64;
            enemy_spec.sb_def_ratio = (t.shield_block_def_bps as f64) / 10_000.0;
        }
        if t.thorns_bps > 0 {
            enemy_spec.has_thorns = true;
            enemy_spec.thorns_ratio = (t.thorns_bps as f64) / 10_000.0;
        }
        if t.ether_blade_bps > 0 {
            enemy_spec.has_ether_blade = true;
            enemy_spec.ether_ratio = (t.ether_blade_bps as f64) / 10_000.0;
        }
        if t.quench_bonus > 0 {
            enemy_spec.has_quench = true;
            enemy_spec.quench_bonus = t.quench_bonus as f64;
        }
        if t.swift_wing_bps > 0 {
            enemy_spec.has_swift = true;
            enemy_spec.swift_ratio = (t.swift_wing_bps as f64) / 10_000.0;
        }
        if t.bite_bps > 0 {
            enemy_spec.has_bite = true;
            enemy_spec.bite_ratio = (t.bite_bps as f64) / 10_000.0;
        }
        if t.kuxiu_bps > 0 {
            enemy_spec.has_kuxiu = true;
            enemy_spec.kuxiu_ratio = (t.kuxiu_bps as f64) / 10_000.0;
        }
        if t.burst_uses > 0 {
            enemy_spec.has_burst = true;
            enemy_spec.burst_mult = (t.burst_mult_bps as f64) / 10_000.0;
            enemy_spec.burst_stun = t.burst_stun;
        }
        if t.firestar_uses > 0 {
            enemy_spec.has_firestar = true;
            enemy_spec.firestar_charge = t.firestar_charge.max(1);
            enemy_spec.firestar_mult = (t.firestar_mult_bps as f64) / 10_000.0;
        }
        let bctx = UniversalBattleContext {
            enemy_hp: None,
            enemy_max_hp: Some(enemy_max_hp),
            aura_max_hp_bonus: (t.aura_max_hp_bps as f64) / 10_000.0,
            remnant_kills_on_map: t.remnant_kills,
            ..UniversalBattleContext::default()
        };
        simulate_cradle_f64(&hero_spec, &enemy_spec, &bctx)
            .map(|v| v.clamp(0, i32::MAX as i64) as i32)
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

    // -------------------------------------------------------------------------
    // Additive Universal Combat & Challenge Macro Solver PyO3 Bindings (M4)
    // Uses CPython stdlib `json` to decode/encode cleanly with 0 extra crates
    // and releases the GIL (`py.allow_threads`) for all Rust/Rayon work.
    // -------------------------------------------------------------------------

    use std::collections::HashMap;
    use pyo3::types::{PyAnyMethods, PyBool, PyDict, PyDictMethods, PyList, PyListMethods};

    use crate::macro_search::{
        solve_macro_beam, ConsumableType, MacroAction, MacroBlockerTopo, MacroCompNode,
        MacroConfig, MacroConsumable, MacroDoor, MacroInitialHero, MacroItem,
        MacroKeyExchangePolicy, MacroKeyExchangeRule, MacroLevelCaps, MacroMonster, MacroRoomInfo,
        MacroWorld, NonBlockerEvent, Phase3BossRule,
    };
    use crate::universal_combat::{
        compute_q_blood_slash_values, simulate_cradle_f64, simulate_universal_battle,
        UniversalBattleContext, UniversalEnemySpec, UniversalHeroSpec,
    };

    fn dict_i32(d: &Bound<'_, PyDict>, key: &str, default: i32) -> i32 {
        d.get_item(key)
            .ok()
            .flatten()
            .and_then(|v| {
                if v.is_none() || v.is_instance_of::<PyBool>() {
                    None
                } else {
                    v.extract::<i32>()
                        .ok()
                        .or_else(|| {
                            v.extract::<f64>()
                                .ok()
                                .filter(|f| f.is_finite())
                                .map(|f| f as i32)
                        })
                }
            })
            .unwrap_or(default)
    }

    fn dict_opt_i32(d: &Bound<'_, PyDict>, key: &str) -> Option<i32> {
        d.get_item(key).ok().flatten().and_then(|v| {
            if v.is_none() || v.is_instance_of::<PyBool>() {
                None
            } else {
                v.extract::<i32>()
                    .ok()
                    .or_else(|| {
                        v.extract::<f64>()
                            .ok()
                            .filter(|f| f.is_finite())
                            .map(|f| f as i32)
                    })
            }
        })
    }

    fn dict_f64(d: &Bound<'_, PyDict>, key: &str, default: f64) -> f64 {
        d.get_item(key)
            .ok()
            .flatten()
            .and_then(|v| {
                if v.is_none() || v.is_instance_of::<PyBool>() {
                    None
                } else {
                    v.extract::<f64>()
                        .ok()
                        .or_else(|| v.extract::<i64>().ok().map(|i| i as f64))
                }
            })
            .unwrap_or(default)
    }

    fn dict_f64_finite(d: &Bound<'_, PyDict>, key: &str, default: f64) -> PyResult<f64> {
        let Some(v) = d.get_item(key)? else {
            return Ok(default);
        };
        if v.is_none() || v.is_instance_of::<PyBool>() {
            return Ok(default);
        }
        let val = if let Ok(f) = v.extract::<f64>() {
            f
        } else if let Ok(i) = v.extract::<i64>() {
            i as f64
        } else {
            return Ok(default);
        };
        if !val.is_finite() {
            return Err(PyValueError::new_err(format!(
                "field '{key}' must be finite, got {val}"
            )));
        }
        Ok(val)
    }

    fn dict_bool(d: &Bound<'_, PyDict>, key: &str, default: bool) -> bool {
        d.get_item(key)
            .ok()
            .flatten()
            .and_then(|v| if v.is_none() { None } else { v.extract::<bool>().ok() })
            .unwrap_or(default)
    }

    fn dict_string(d: &Bound<'_, PyDict>, key: &str, default: &str) -> String {
        d.get_item(key)
            .ok()
            .flatten()
            .and_then(|v| {
                if v.is_none() {
                    None
                } else {
                    v.extract::<String>().ok()
                }
            })
            .unwrap_or_else(|| default.to_string())
    }

    fn decode_hero_spec(d: &Bound<'_, PyDict>) -> PyResult<UniversalHeroSpec> {
        Ok(UniversalHeroSpec {
            atk: dict_i32(d, "atk", 0),
            def: dict_i32(d, "def", 0),
            shield: dict_i32(d, "mdef", dict_i32(d, "shield", 0)),
            speed: dict_i32(d, "spd", dict_i32(d, "speed", 5)),
            phys_res: dict_f64_finite(d, "phys_res", 0.0)?,
            mag_res: dict_f64_finite(d, "mag_res", 0.0)?,
            phys_dmg_mult: dict_f64_finite(d, "phys_dmg_mult", 1.0)?,
            mag_dmg_mult: dict_f64_finite(d, "mag_dmg_mult", 1.0)?,
            shield_effect_mult: dict_f64_finite(d, "shield_effect_mult", 1.0)?,
            lifesteal: dict_f64_finite(d, "lifesteal", 0.0)?,
            preemptive_hits: dict_i32(d, "preemptive_hits", 0),
            immune_normal_hits: dict_i32(d, "immune_normal_hits", 0),
            reflect_def_true_ratio: dict_f64_finite(d, "reflect_def_true_ratio", 0.0)?,
            atk_mag_bonus_ratio: dict_f64_finite(d, "atk_mag_bonus_ratio", 0.0)?,
            extra_attack_dmg_mult: dict_f64_finite(d, "extra_attack_dmg_mult", 1.0)?,
            phys_pen: dict_f64_finite(d, "phys_pen", 0.0)?,
            mag_pen: dict_f64_finite(d, "mag_pen", 0.0)?,
            def_ignore_ratio: dict_f64_finite(d, "def_ignore_ratio", 0.0)?,
            poison_stacks: dict_i32(d, "poison_stacks", 0),
            allied_atk_bonus: dict_f64_finite(d, "allied_atk_bonus", 0.0)?,
            has_mastered_awakening: dict_bool(d, "has_mastered_awakening", true),
            skill_dmg_mult: dict_f64_finite(d, "skill_dmg_mult", 1.0)?,
            skill_heal_mult: dict_f64_finite(d, "skill_heal_mult", 1.0)?,
            weiya_hp_threshold: dict_f64_finite(d, "weiya_hp_threshold", 0.50)?,
        })
    }

    fn decode_enemy_spec(d: &Bound<'_, PyDict>) -> PyResult<UniversalEnemySpec> {
        let hp = dict_i32(d, "hp", 1);
        let attack = dict_i32(d, "atk", dict_i32(d, "attack", 0));
        let defense = dict_i32(d, "def", dict_i32(d, "defense", 0));
        let speed = dict_i32(d, "spd", dict_i32(d, "speed", 5));
        let mp = dict_i32(d, "mp", 0);
        let phys_res = dict_f64_finite(d, "phys_res", 0.0)?;
        let mag_res = dict_f64_finite(d, "mag_res", 0.0)?;

        let mut traits: Vec<String> = Vec::new();
        if let Ok(Some(t_any)) = d.get_item("traits") {
            if let Ok(t_list) = t_any.downcast::<PyList>() {
                for item in t_list.iter() {
                    if let Ok(s) = item.extract::<String>() {
                        traits.push(s);
                    }
                }
            }
        }

        let mut skills: HashMap<String, String> = HashMap::new();
        if let Ok(Some(s_any)) = d.get_item("skills") {
            if let Ok(s_dict) = s_any.downcast::<PyDict>() {
                for (k, v) in s_dict.iter() {
                    if let Ok(ks) = k.extract::<String>() {
                        let vs = if v.is_none() || v.is_instance_of::<PyBool>() {
                            String::new()
                        } else if let Ok(sv) = v.extract::<String>() {
                            sv
                        } else if let Ok(iv) = v.extract::<i64>() {
                            iv.to_string()
                        } else if let Ok(fv) = v.extract::<f64>() {
                            fv.to_string()
                        } else {
                            String::new()
                        };
                        skills.insert(ks, vs);
                    }
                }
            }
        }

        Ok(UniversalEnemySpec::from_raw(
            hp, attack, defense, speed, mp, phys_res, mag_res, &traits, &skills,
        ))
    }

    fn decode_battle_context(d: &Bound<'_, PyDict>) -> PyResult<UniversalBattleContext> {
        let mut gems = [0i32; 5];
        if let Ok(Some(g_any)) = d.get_item("uncollected_gem_totals") {
            if let Ok(g_list) = g_any.downcast::<PyList>() {
                for (i, item) in g_list.iter().take(5).enumerate() {
                    gems[i] = if item.is_instance_of::<PyBool>() {
                        0
                    } else {
                        item.extract::<i32>().unwrap_or(0)
                    };
                }
            }
        }
        Ok(UniversalBattleContext {
            enemy_hp: dict_opt_i32(d, "enemy_hp"),
            enemy_max_hp: dict_opt_i32(d, "enemy_max_hp"),
            aura_max_hp_bonus: dict_f64_finite(d, "aura_max_hp_bonus", 0.0)?,
            aura_atk_bonus: dict_f64_finite(d, "aura_atk_bonus", 0.0)?,
            remnant_kills_on_map: dict_i32(d, "remnant_kills_on_map", 0),
            alive_remnants_on_map: dict_i32(d, "alive_remnants_on_map", 0),
            alive_ice_on_map: dict_i32(d, "alive_ice_on_map", 0),
            alive_constructs_on_map: dict_i32(d, "alive_constructs_on_map", 0),
            alive_water_on_map: dict_i32(d, "alive_water_on_map", 0),
            near_commander: dict_bool(d, "near_commander", false),
            ether_core_stacks: dict_i32(d, "ether_core_stacks", 0),
            uncollected_gem_totals: gems,
            suihui_bank: dict_f64_finite(d, "suihui_bank", 0.0)?,
            suiyou_bank: dict_f64_finite(d, "suiyou_bank", 0.0)?,
            enemy_atk_mult: dict_f64_finite(d, "enemy_atk_mult", 1.0)?,
            map_has_mediocrity_evil: dict_bool(d, "map_has_mediocrity_evil", false),
            max_turns: dict_i32(d, "max_turns", 50_000),
        })
    }

    struct SingleCombatJob {
        hero: UniversalHeroSpec,
        hero_hp: i32,
        hero_max_hp: i32,
        enemy: UniversalEnemySpec,
        ctx: UniversalBattleContext,
        compute_q: bool,
    }

    fn decode_single_combat_job(item: &Bound<'_, PyDict>) -> PyResult<SingleCombatJob> {
        let hero_dict = item
            .get_item("hero")?
            .ok_or_else(|| PyValueError::new_err("missing 'hero' in combat payload"))?;
        let hero_dict = hero_dict.downcast::<PyDict>()?;
        let enemy_dict = item
            .get_item("enemy")?
            .ok_or_else(|| PyValueError::new_err("missing 'enemy' in combat payload"))?;
        let enemy_dict = enemy_dict.downcast::<PyDict>()?;

        let hero = decode_hero_spec(hero_dict)?;
        let hero_hp = dict_i32(hero_dict, "hp", 1000);
        let hero_max_hp = dict_i32(hero_dict, "max_hp", hero_hp.max(1));
        let enemy = decode_enemy_spec(enemy_dict)?;
        let mut ctx = if let Ok(Some(c_any)) = item.get_item("context") {
            if let Ok(c_dict) = c_any.downcast::<PyDict>() {
                decode_battle_context(c_dict)?
            } else {
                UniversalBattleContext::default()
            }
        } else {
            UniversalBattleContext::default()
        };
        if ctx.enemy_max_hp.is_none() {
            ctx.enemy_max_hp = dict_opt_i32(enemy_dict, "max_hp");
        }
        let compute_q = dict_bool(item, "compute_q_blood_slash", false);

        Ok(SingleCombatJob {
            hero,
            hero_hp,
            hero_max_hp,
            enemy,
            ctx,
            compute_q,
        })
    }

    #[pyfunction]
    fn rust_universal_simulate_combat(py: Python<'_>, payload_json: &str) -> PyResult<String> {
        let json_mod = py.import_bound("json")?;
        let parsed = json_mod.call_method1("loads", (payload_json,))?;
        let root = parsed.downcast::<PyDict>()?;

        if let Some(battles_any) = root.get_item("battles")? {
            let battles_list = battles_any.downcast::<PyList>()?;
            let mut jobs = Vec::with_capacity(battles_list.len());
            for b in battles_list.iter() {
                let bd = b.downcast::<PyDict>()?;
                jobs.push(decode_single_combat_job(bd)?);
            }
            let results: Vec<(Option<i64>, bool, Option<(i32, i32)>)> = py.allow_threads(|| {
                jobs.iter()
                    .map(|j| {
                        let loss = simulate_universal_battle(&j.hero, &j.enemy, &j.ctx);
                        let q = if j.compute_q {
                            Some(compute_q_blood_slash_values(
                                &j.hero,
                                j.hero_hp,
                                j.hero_max_hp,
                                &j.enemy,
                            ))
                        } else {
                            None
                        };
                        (loss, j.enemy.is_allied, q)
                    })
                    .collect()
            });

            let py_results = PyList::empty_bound(py);
            for (loss, is_allied, q) in results {
                let rd = PyDict::new_bound(py);
                rd.set_item("loss", loss)?;
                rd.set_item("is_allied", is_allied)?;
                if let Some((qd, qh)) = q {
                    rd.set_item("q_damage", qd)?;
                    rd.set_item("q_heal", qh)?;
                } else {
                    rd.set_item("q_damage", py.None())?;
                    rd.set_item("q_heal", py.None())?;
                }
                py_results.append(rd)?;
            }
            let out_dict = PyDict::new_bound(py);
            out_dict.set_item("results", py_results)?;
            let dumped: String = json_mod.call_method1("dumps", (out_dict,))?.extract()?;
            return Ok(dumped);
        }

        let job = decode_single_combat_job(root)?;
        let (loss, is_allied, q) = py.allow_threads(|| {
            let loss = simulate_universal_battle(&job.hero, &job.enemy, &job.ctx);
            let q = if job.compute_q {
                Some(compute_q_blood_slash_values(
                    &job.hero,
                    job.hero_hp,
                    job.hero_max_hp,
                    &job.enemy,
                ))
            } else {
                None
            };
            (loss, job.enemy.is_allied, q)
        });
        let out_dict = PyDict::new_bound(py);
        out_dict.set_item("loss", loss)?;
        out_dict.set_item("is_allied", is_allied)?;
        if let Some((qd, qh)) = q {
            out_dict.set_item("q_damage", qd)?;
            out_dict.set_item("q_heal", qh)?;
        } else {
            out_dict.set_item("q_damage", py.None())?;
            out_dict.set_item("q_heal", py.None())?;
        }
        let dumped: String = json_mod.call_method1("dumps", (out_dict,))?.extract()?;
        Ok(dumped)
    }

    fn extract_strict_i64(v: &Bound<'_, PyAny>, field_name: &str) -> PyResult<i64> {
        if v.is_instance_of::<PyBool>() {
            return Err(PyValueError::new_err(format!(
                "invalid integer in '{field_name}': bool not allowed"
            )));
        }
        v.extract::<i64>()
            .map_err(|_| PyValueError::new_err(format!("invalid integer in '{field_name}'")))
    }

    fn extract_u16_field(d: &Bound<'_, PyDict>, key: &str, default: u16) -> PyResult<u16> {
        let Some(v) = d.get_item(key)? else {
            return Ok(default);
        };
        if v.is_none() {
            return Ok(default);
        }
        let raw = extract_strict_i64(&v, key)?;
        if raw < 0 || raw > (u16::MAX as i64) {
            return Err(PyValueError::new_err(format!(
                "field '{key}' value {raw} out of u16 range (0..={})",
                u16::MAX
            )));
        }
        Ok(raw as u16)
    }

    fn extract_i16_field(d: &Bound<'_, PyDict>, key: &str, default: i16) -> PyResult<i16> {
        let Some(v) = d.get_item(key)? else {
            return Ok(default);
        };
        if v.is_none() {
            return Ok(default);
        }
        let raw = extract_strict_i64(&v, key)?;
        if raw < (i16::MIN as i64) || raw > (i16::MAX as i64) {
            return Err(PyValueError::new_err(format!(
                "field '{key}' value {raw} out of i16 range ({}..={})",
                i16::MIN,
                i16::MAX
            )));
        }
        Ok(raw as i16)
    }

    fn extract_u32_field(d: &Bound<'_, PyDict>, key: &str, default: u32) -> PyResult<u32> {
        let Some(v) = d.get_item(key)? else {
            return Ok(default);
        };
        if v.is_none() {
            return Ok(default);
        }
        let raw = extract_strict_i64(&v, key)?;
        if raw < 0 || raw > (u32::MAX as i64) {
            return Err(PyValueError::new_err(format!(
                "field '{key}' value {raw} out of u32 range (0..={})",
                u32::MAX
            )));
        }
        Ok(raw as u32)
    }

    fn extract_i32_field(d: &Bound<'_, PyDict>, key: &str, default: i32) -> PyResult<i32> {
        let Some(v) = d.get_item(key)? else {
            return Ok(default);
        };
        if v.is_none() {
            return Ok(default);
        }
        let raw = extract_strict_i64(&v, key)?;
        if raw < (i32::MIN as i64) || raw > (i32::MAX as i64) {
            return Err(PyValueError::new_err(format!(
                "field '{key}' value {raw} out of i32 range ({}..={})",
                i32::MIN,
                i32::MAX
            )));
        }
        Ok(raw as i32)
    }

    fn extract_vec_u16(d: &Bound<'_, PyDict>, key: &str) -> PyResult<Vec<u16>> {
        let mut out = Vec::new();
        if let Some(any) = d.get_item(key)? {
            let list = any.downcast::<PyList>()?;
            for v in list.iter() {
                let raw = extract_strict_i64(&v, key)?;
                if raw < 0 || raw > (u16::MAX as i64) {
                    return Err(PyValueError::new_err(format!(
                        "index {raw} out of u16 range in '{key}'"
                    )));
                }
                out.push(raw as u16);
            }
        }
        Ok(out)
    }

    fn extract_vec_u32(d: &Bound<'_, PyDict>, key: &str) -> PyResult<Vec<u32>> {
        let mut out = Vec::new();
        if let Some(any) = d.get_item(key)? {
            let list = any.downcast::<PyList>()?;
            for v in list.iter() {
                let raw = extract_strict_i64(&v, key)?;
                if raw < 0 || raw > (u32::MAX as i64) {
                    return Err(PyValueError::new_err(format!(
                        "index {raw} out of u32 range in '{key}'"
                    )));
                }
                out.push(raw as u32);
            }
        }
        Ok(out)
    }

    fn extract_dyn_tps(d: &Bound<'_, PyDict>, key: &str) -> PyResult<Vec<(u16, u32)>> {
        let mut out = Vec::new();
        if let Some(any) = d.get_item(key)? {
            let list = any.downcast::<PyList>()?;
            for item in list.iter() {
                let pair = item.downcast::<PyList>()?;
                if pair.len() < 2 {
                    return Err(PyValueError::new_err(format!(
                        "dynamic_teleports entry must have 2 elements in '{key}'"
                    )));
                }
                let req = extract_strict_i64(&pair.get_item(0)?, key)?;
                let dst = extract_strict_i64(&pair.get_item(1)?, key)?;
                if req < 0 || req > (u16::MAX as i64) || dst < 0 || dst > (u32::MAX as i64) {
                    return Err(PyValueError::new_err(format!(
                        "dynamic_teleports ({req}, {dst}) out of range in '{key}'"
                    )));
                }
                out.push((req as u16, dst as u32));
            }
        }
        Ok(out)
    }

    fn extract_pos(d: &Bound<'_, PyDict>, key: &str) -> (i32, i32) {
        if let Ok(Some(any)) = d.get_item(key) {
            if let Ok(list) = any.downcast::<PyList>() {
                if list.len() >= 2 {
                    let x = list
                        .get_item(0)
                        .ok()
                        .and_then(|v| v.extract::<i32>().ok())
                        .unwrap_or(0);
                    let y = list
                        .get_item(1)
                        .ok()
                        .and_then(|v| v.extract::<i32>().ok())
                        .unwrap_or(0);
                    return (x, y);
                }
            }
        }
        (0, 0)
    }

    fn decode_macro_world(root: &Bound<'_, PyDict>) -> PyResult<MacroWorld> {
        let map_id = dict_string(root, "map_id", "UNKNOWN");
        let start_node = extract_u32_field(root, "start_node", 0)?;
        let exp_monsters_total = dict_i32(root, "exp_monsters_total", 0).max(0) as usize;
        let seeds_total = dict_i32(root, "seeds_total", 0).max(0) as usize;
        let required_boss_eids = extract_vec_u16(root, "required_boss_eids")?;

        let cfg_dict = root
            .get_item("config")?
            .ok_or_else(|| PyValueError::new_err("missing 'config'"))?;
        let cfg_dict = cfg_dict.downcast::<PyDict>()?;
        let time_budget_ms: u64 = match cfg_dict.get_item("time_budget_ms")? {
            None => 10_000,
            Some(v) if v.is_none() => 10_000,
            Some(v) if v.is_instance_of::<PyBool>() => {
                return Err(PyValueError::new_err("time_budget_ms must not be bool"));
            }
            Some(v) => {
                if let Ok(iv) = v.extract::<i64>() {
                    if iv <= 0 { 0 } else { (iv as u64).min(i32::MAX as u64) }
                } else if let Ok(fv) = v.extract::<f64>() {
                    if fv.is_nan() {
                        return Err(PyValueError::new_err("time_budget_ms must not be NaN"));
                    } else if fv.is_infinite() || fv <= 0.0 {
                        0
                    } else {
                        (fv.ceil() as u64).clamp(1, i32::MAX as u64)
                    }
                } else {
                    return Err(PyValueError::new_err("invalid time_budget_ms"));
                }
            }
        };
        let config = MacroConfig {
            beam_width: dict_i32(cfg_dict, "beam_width", 256).max(1) as usize,
            max_steps: dict_i32(cfg_dict, "max_steps", 1200).max(1) as usize,
            time_budget_ms,
            use_pareto: dict_bool(cfg_dict, "use_pareto", true),
            blood_pool_fill_ratio: dict_f64(cfg_dict, "blood_pool_fill_ratio", 1.0),
            enable_q_skill: dict_bool(cfg_dict, "enable_q_skill", true),
            enable_ability_door_pruning: dict_bool(cfg_dict, "enable_ability_door_pruning", true),
            max_branch_battles: dict_i32(cfg_dict, "max_branch_battles", 10).max(1) as usize,
            max_branch_doors: dict_i32(cfg_dict, "max_branch_doors", 8).max(1) as usize,
        };

        // Initial hero
        let h_dict = root
            .get_item("initial_hero")?
            .ok_or_else(|| PyValueError::new_err("missing 'initial_hero'"))?;
        let h_dict = h_dict.downcast::<PyDict>()?;
        let mut keys = [0i32; 4];
        if let Ok(Some(k_any)) = h_dict.get_item("keys") {
            if let Ok(k_list) = k_any.downcast::<PyList>() {
                for (i, v) in k_list.iter().take(4).enumerate() {
                    keys[i] = v.extract::<i32>().unwrap_or(0);
                }
            }
        }
        let mut level_caps = MacroLevelCaps::default();
        if let Ok(Some(lc_any)) = h_dict.get_item("level_caps") {
            if let Ok(lc) = lc_any.downcast::<PyDict>() {
                level_caps.atk_max = dict_i32(lc, "atkmax", 0);
                level_caps.def_max = dict_i32(lc, "defmax", 0);
                level_caps.mdef_max = dict_i32(lc, "mdefmax", 0);
                level_caps.spd_max = dict_i32(lc, "spdmax", 0);
                level_caps.max_hp_max = dict_i32(lc, "maxhpmax", 0);
                if let Ok(Some(ef_any)) = lc.get_item("equip_flat") {
                    if let Ok(ef) = ef_any.downcast::<PyList>() {
                        for (i, v) in ef.iter().take(5).enumerate() {
                            level_caps.equip_flat[i] = v.extract::<i32>().unwrap_or(0);
                        }
                    }
                }
                if let Ok(Some(ep_any)) = lc.get_item("equip_pct") {
                    if let Ok(ep) = ep_any.downcast::<PyList>() {
                        for (i, v) in ep.iter().take(5).enumerate() {
                            level_caps.equip_pct[i] = v.extract::<f64>().unwrap_or(0.0);
                        }
                    }
                }
            }
        }
        let combat_spec = if let Ok(Some(cs_any)) = h_dict.get_item("combat_mods") {
            if let Ok(cs) = cs_any.downcast::<PyDict>() {
                decode_hero_spec(cs)?
            } else {
                decode_hero_spec(h_dict)?
            }
        } else {
            decode_hero_spec(h_dict)?
        };
        let initial_hero = MacroInitialHero {
            level: dict_i32(h_dict, "level", 1),
            hp: dict_i32(h_dict, "hp", 1000),
            max_hp: dict_i32(h_dict, "max_hp", 1000),
            hp_pool: dict_i32(h_dict, "hp_pool", 0),
            has_blood_pool: dict_bool(h_dict, "has_blood_pool", false),
            mp: dict_i32(h_dict, "mp", 10),
            max_mp: dict_i32(h_dict, "max_mp", 10),
            blood_point: dict_i32(h_dict, "blood_point", 3),
            soul_water_level: dict_i32(h_dict, "soul_water_level", 1),
            soul_solvent_count: dict_i32(h_dict, "soul_solvent_count", 0),
            mana_core_refills: dict_i32(h_dict, "mana_core_refills", 0),
            hp_get_mult: dict_f64(h_dict, "hp_get_mult", 1.0),
            atk: dict_i32(h_dict, "atk", 1),
            def: dict_i32(h_dict, "def", 0),
            mdef: dict_i32(h_dict, "mdef", 0),
            spd: dict_i32(h_dict, "spd", 5),
            base_atk: dict_i32(h_dict, "base_atk", dict_i32(h_dict, "atk", 1)),
            base_def: dict_i32(h_dict, "base_def", dict_i32(h_dict, "def", 0)),
            base_mdef: dict_i32(h_dict, "base_mdef", dict_i32(h_dict, "mdef", 0)),
            base_spd: dict_i32(h_dict, "base_spd", dict_i32(h_dict, "spd", 5)),
            base_max_hp: dict_i32(h_dict, "base_max_hp", dict_i32(h_dict, "max_hp", 1000)),
            keys,
            gold: dict_i32(h_dict, "gold", 0),
            exp: dict_i32(h_dict, "exp", 0),
            has_blood_slash: dict_bool(h_dict, "has_blood_slash", false),
            enemy_atk_debuff_ratio: dict_f64(h_dict, "enemy_atk_debuff_ratio", 0.0),
            is_fuchou_branch: dict_bool(h_dict, "is_fuchou_branch", false),
            level_caps,
            combat_spec,
        };

        // Key exchange policy
        let mut key_exchange = MacroKeyExchangePolicy::default();
        if let Ok(Some(ke_any)) = root.get_item("key_exchange_policy") {
            if let Ok(ke) = ke_any.downcast::<PyDict>() {
                key_exchange.allows_arbitrary_exchange =
                    dict_bool(ke, "allows_arbitrary_exchange", false);
                key_exchange.npc_nodes = extract_vec_u32(ke, "npc_nodes")?;
                if let Ok(Some(r_any)) = ke.get_item("rules") {
                    if let Ok(r_list) = r_any.downcast::<PyList>() {
                        for r in r_list.iter() {
                            if let Ok(rd) = r.downcast::<PyDict>() {
                                key_exchange.rules.push(MacroKeyExchangeRule {
                                    give_key_id: extract_i32_field(rd, "give_key_id", 0)?,
                                    give_count: extract_i32_field(rd, "give_count", 1)?,
                                    recv_key_id: extract_i32_field(rd, "recv_key_id", 0)?,
                                    recv_count: extract_i32_field(rd, "recv_count", 0)?,
                                    recv_gold: extract_i32_field(rd, "recv_gold", 0)?,
                                    repeatable: dict_bool(rd, "repeatable", true),
                                });
                            }
                        }
                    }
                }
            }
        }

        // Components
        let mut comps = Vec::new();
        if let Ok(Some(c_any)) = root.get_item("comps") {
            let c_list = c_any.downcast::<PyList>()?;
            for item in c_list.iter() {
                let cd = item.downcast::<PyDict>()?;
                comps.push(MacroCompNode {
                    room_idx: extract_u16_field(cd, "room_idx", 0)?,
                    adj_blockers: extract_vec_u16(cd, "adj_blockers")?,
                    free_events: extract_vec_u16(cd, "free_events")?,
                    static_teleports: extract_vec_u32(cd, "static_teleports")?,
                    dynamic_teleports: extract_dyn_tps(cd, "dynamic_teleports")?,
                    heuristic_value: dict_f64(cd, "heuristic_value", 0.0),
                });
            }
        }

        // Blocker topology
        let mut blocker_topo = Vec::new();
        if let Ok(Some(bt_any)) = root.get_item("blocker_topo") {
            let bt_list = bt_any.downcast::<PyList>()?;
            for item in bt_list.iter() {
                let bd = item.downcast::<PyDict>()?;
                blocker_topo.push(MacroBlockerTopo {
                    room_idx: extract_u16_field(bd, "room_idx", 0)?,
                    adj_comps: extract_vec_u32(bd, "adj_comps")?,
                    adj_blockers: extract_vec_u16(bd, "adj_blockers")?,
                    free_events: extract_vec_u16(bd, "free_events")?,
                    static_teleports: extract_vec_u32(bd, "static_teleports")?,
                    dynamic_teleports: extract_dyn_tps(bd, "dynamic_teleports")?,
                });
            }
        }

        // Rooms
        let mut rooms = Vec::new();
        if let Ok(Some(rm_any)) = root.get_item("rooms") {
            let rm_list = rm_any.downcast::<PyList>()?;
            for item in rm_list.iter() {
                let rd = item.downcast::<PyDict>()?;
                rooms.push(MacroRoomInfo {
                    room_idx: extract_u16_field(rd, "room_idx", 0)?,
                    room_id: dict_string(rd, "room_id", ""),
                    monster_eids: extract_vec_u16(rd, "monster_eids")?,
                    gem_cons_eids: extract_vec_u16(rd, "gem_cons_eids")?,
                    allied_atk_bonus: dict_f64(rd, "allied_atk_bonus", 0.0),
                    initial_remnant_kills: dict_i32(rd, "initial_remnant_kills", 0),
                    has_crystal_res_monster: dict_bool(rd, "has_crystal_res_monster", false),
                });
            }
        }

        // Monsters (eids 0..num_monsters)
        let mut monsters = Vec::new();
        if let Ok(Some(m_any)) = root.get_item("monsters") {
            let m_list = m_any.downcast::<PyList>()?;
            for item in m_list.iter() {
                let md = item.downcast::<PyDict>()?;
                let enemy = decode_enemy_spec(md)?;
                monsters.push(MacroMonster {
                    eid: extract_u16_field(md, "eid", 0)?,
                    room_idx: extract_u16_field(md, "room_idx", 0)?,
                    pos: extract_pos(md, "pos"),
                    name: dict_string(md, "name", ""),
                    exp: dict_i32(md, "exp", 0),
                    gold: dict_i32(md, "gold", 0),
                    is_exp_monster: dict_bool(md, "is_exp_monster", false),
                    is_boss: dict_bool(md, "is_boss", false),
                    is_remnant: dict_bool(md, "is_remnant", false),
                    is_ice: dict_bool(md, "is_ice", false),
                    is_construct: dict_bool(md, "is_construct", false),
                    is_water: dict_bool(md, "is_water", false),
                    is_commander: dict_bool(md, "is_commander", false),
                    aura_key_id: extract_u16_field(md, "aura_key_id", 0)?,
                    aura_max_hp_bonus: dict_f64(md, "aura_max_hp_bonus", 0.0),
                    aura_atk_bonus: dict_f64(md, "aura_atk_bonus", 0.0),
                    enemy,
                });
            }
        }

        // Doors (eids num_monsters..num_blockers)
        let mut doors = Vec::new();
        if let Ok(Some(d_any)) = root.get_item("doors") {
            let d_list = d_any.downcast::<PyList>()?;
            for item in d_list.iter() {
                let dd = item.downcast::<PyDict>()?;
                doors.push(MacroDoor {
                    eid: extract_u16_field(dd, "eid", 0)?,
                    room_idx: extract_u16_field(dd, "room_idx", 0)?,
                    pos: extract_pos(dd, "pos"),
                    door_id: dict_string(dd, "door_id", ""),
                    key_item_id: extract_i32_field(dd, "key_item_id", 0)?,
                    key_cost: extract_i32_field(dd, "key_cost", 0)?,
                    cost_item: dict_bool(dd, "cost_item", true),
                    is_pure_ability_door: dict_bool(dd, "is_pure_ability_door", false),
                    ability_door_bit: extract_i16_field(dd, "ability_door_bit", -1)?,
                    is_progression_door: dict_bool(dd, "is_progression_door", false),
                    is_key_pocket_door: dict_bool(dd, "is_key_pocket_door", false),
                    is_symmetric_entry: dict_bool(dd, "is_symmetric_entry", false),
                });
            }
        }

        // Non-blockers (eids num_blockers..num_events)
        let mut non_blockers = Vec::new();
        if let Ok(Some(nb_any)) = root.get_item("non_blockers") {
            let nb_list = nb_any.downcast::<PyList>()?;
            for item in nb_list.iter() {
                let nd = item.downcast::<PyDict>()?;
                let kind = dict_string(nd, "kind", "item");
                if kind == "item" {
                    non_blockers.push(NonBlockerEvent::Item(MacroItem {
                        eid: extract_u16_field(nd, "eid", 0)?,
                        room_idx: extract_u16_field(nd, "room_idx", 0)?,
                        pos: extract_pos(nd, "pos"),
                        item_id: dict_i32(nd, "item_id", 0),
                        count: dict_i32(nd, "count", 1),
                        is_ability_seed: dict_bool(nd, "is_ability_seed", false),
                    }));
                } else {
                    let ct = dict_string(nd, "ctype", "OTHER");
                    non_blockers.push(NonBlockerEvent::Consumable(MacroConsumable {
                        eid: extract_u16_field(nd, "eid", 0)?,
                        room_idx: extract_u16_field(nd, "room_idx", 0)?,
                        pos: extract_pos(nd, "pos"),
                        ctype: ConsumableType::from_str_code(&ct),
                        value: dict_i32(nd, "value", 0),
                    }));
                }
            }
        }

        // Phase-3 true-damage boss rules
        let mut phase3_boss_rules = Vec::new();
        if let Ok(Some(p3_any)) = root.get_item("phase3_boss_rules") {
            if let Ok(p3_list) = p3_any.downcast::<PyList>() {
                for item in p3_list.iter() {
                    if let Ok(pd) = item.downcast::<PyDict>() {
                        phase3_boss_rules.push(Phase3BossRule {
                            boss_eid: extract_u16_field(pd, "boss_eid", 0)?,
                            mob_eids: extract_vec_u16(pd, "mob_eids")?,
                        });
                    }
                }
            }
        }

        let num_comps = comps.len();
        let num_monsters = monsters.len();
        let num_doors = doors.len();
        let num_events = num_monsters + num_doors + non_blockers.len();

        Ok(MacroWorld {
            map_id,
            start_node,
            num_comps,
            num_monsters,
            num_doors,
            num_events,
            exp_monsters_total,
            seeds_total,
            required_boss_eids,
            phase3_boss_rules,
            comps,
            blocker_topo,
            rooms,
            monsters,
            doors,
            non_blockers,
            initial_hero,
            key_exchange,
            config,
        })
    }

    #[pyfunction]
    fn rust_solve_challenge_macro(py: Python<'_>, problem_json: &str) -> PyResult<String> {
        let json_mod = py.import_bound("json")?;
        let parsed = json_mod.call_method1("loads", (problem_json,))?;
        let root = parsed.downcast::<PyDict>()?;
        let world = decode_macro_world(root)?;

        let result = py
            .allow_threads(|| solve_macro_beam(&world))
            .map_err(PyValueError::new_err)?;

        let out = PyDict::new_bound(py);
        out.set_item("map_id", result.map_id)?;
        out.set_item("backend", "rust")?;
        out.set_item("status", result.status)?;
        out.set_item("victory", result.victory)?;
        out.set_item("exp_monsters_killed", result.exp_monsters_killed)?;
        out.set_item("exp_monsters_total", result.exp_monsters_total)?;
        out.set_item("seeds_collected", result.seeds_collected)?;
        out.set_item("seeds_total", result.seeds_total)?;
        out.set_item("bosses_defeated", result.bosses_defeated)?;
        out.set_item("remaining_hp", result.remaining_hp)?;
        out.set_item("max_hp", result.max_hp)?;
        out.set_item("hp_pool", result.hp_pool)?;
        let keys_dict = PyDict::new_bound(py);
        keys_dict.set_item("1", result.remaining_keys[0])?;
        keys_dict.set_item("2", result.remaining_keys[1])?;
        keys_dict.set_item("3", result.remaining_keys[2])?;
        keys_dict.set_item("4", result.remaining_keys[3])?;
        out.set_item("remaining_keys", keys_dict)?;
        out.set_item("total_remaining_keys", result.total_remaining_keys)?;
        out.set_item("steps", result.steps)?;
        out.set_item("states_expanded", result.states_expanded)?;
        out.set_item("max_depth", result.max_depth)?;
        out.set_item("elapsed_ms", result.elapsed_ms)?;
        out.set_item("pruned_late_ability_doors", result.pruned_late_ability_doors)?;
        out.set_item("rust_replay_valid", result.rust_replay_valid)?;

        let py_actions = PyList::empty_bound(py);
        for act in &result.actions {
            let ad = PyDict::new_bound(py);
            match *act {
                MacroAction::CollectFree => {
                    ad.set_item("kind", "collect_free")?;
                }
                MacroAction::Battle {
                    eid,
                    q_casts,
                    hp_loss,
                } => {
                    let m = &world.monsters[eid as usize];
                    let rid = &world.rooms[m.room_idx as usize].room_id;
                    if q_casts > 0 {
                        ad.set_item("kind", "battle_q")?;
                        ad.set_item("q_casts", q_casts)?;
                        ad.set_item("net_hp_loss", hp_loss)?;
                    } else {
                        ad.set_item("kind", "battle")?;
                        ad.set_item("hp_loss", hp_loss)?;
                    }
                    ad.set_item("eid", eid)?;
                    ad.set_item("room_id", rid)?;
                    ad.set_item("pos", vec![m.pos.0, m.pos.1])?;
                    ad.set_item("enemy_name", &m.name)?;
                }
                MacroAction::ChipQ { eid, damage, heal } => {
                    let m = &world.monsters[eid as usize];
                    let rid = &world.rooms[m.room_idx as usize].room_id;
                    ad.set_item("kind", "chip_q")?;
                    ad.set_item("eid", eid)?;
                    ad.set_item("room_id", rid)?;
                    ad.set_item("pos", vec![m.pos.0, m.pos.1])?;
                    ad.set_item("enemy_name", &m.name)?;
                    ad.set_item("q_damage", damage)?;
                    ad.set_item("q_heal", heal)?;
                }
                MacroAction::OpenDoor { eid, use_bp } => {
                    let d = world.door_by_eid(eid);
                    let rid = &world.rooms[d.room_idx as usize].room_id;
                    ad.set_item("kind", "open_door")?;
                    ad.set_item("eid", eid)?;
                    ad.set_item("door_id", &d.door_id)?;
                    ad.set_item("room_id", rid)?;
                    ad.set_item("pos", vec![d.pos.0, d.pos.1])?;
                    ad.set_item("key_item_id", d.key_item_id)?;
                    ad.set_item("key_cost", d.key_cost)?;
                    ad.set_item("use_bp", use_bp)?;
                }
                MacroAction::PickupHp { eid } => {
                    ad.set_item("kind", "pickup_hp")?;
                    ad.set_item("eid", eid)?;
                    if let NonBlockerEvent::Consumable(c) = world.non_blocker_by_eid(eid) {
                        let rid = &world.rooms[c.room_idx as usize].room_id;
                        ad.set_item("room_id", rid)?;
                        ad.set_item("pos", vec![c.pos.0, c.pos.1])?;
                    }
                }
                MacroAction::BloodHeal => {
                    ad.set_item("kind", "blood_heal")?;
                }
                MacroAction::BloodPoolHeal => {
                    ad.set_item("kind", "blood_pool_heal")?;
                }
                MacroAction::UseSoulSolvent => {
                    ad.set_item("kind", "use_soul_solvent")?;
                }
                MacroAction::KeyExchange { rule_idx } => {
                    ad.set_item("kind", "key_exchange")?;
                    ad.set_item("rule_idx", rule_idx)?;
                    if let Some(r) = world.key_exchange.rules.get(rule_idx as usize) {
                        ad.set_item("give_key_id", r.give_key_id)?;
                        ad.set_item("give_count", r.give_count)?;
                        if r.recv_key_id == 0 {
                            ad.set_item("recv_key_id", py.None())?;
                        } else {
                            ad.set_item("recv_key_id", r.recv_key_id)?;
                        }
                        ad.set_item("recv_count", r.recv_count)?;
                    }
                }
            }
            py_actions.append(ad)?;
        }
        out.set_item("actions", py_actions)?;

        let dumped: String = json_mod.call_method1("dumps", (out,))?.extract()?;
        Ok(dumped)
    }

    #[pymodule]
    fn _rust_core(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_class::<ScarletRustWorld>()?;
        m.add_function(wrap_pyfunction!(py_compute_atb_enemy_attacks, m)?)?;
        m.add_function(wrap_pyfunction!(py_compute_vanilla_battle_loss, m)?)?;
        m.add_function(wrap_pyfunction!(py_compute_swift_wing_battle_loss, m)?)?;
        m.add_function(wrap_pyfunction!(py_compute_blood_slash_q, m)?)?;
        m.add_function(wrap_pyfunction!(py_simulate_cradle_battle, m)?)?;
        m.add_function(wrap_pyfunction!(rust_universal_simulate_combat, m)?)?;
        m.add_function(wrap_pyfunction!(rust_solve_challenge_macro, m)?)?;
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

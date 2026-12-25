pub mod bitset;
pub mod collect;
pub mod combat;
pub mod heuristic;
pub mod model;
pub mod reach;
pub mod search;

#[cfg(feature = "python")]
mod py_bridge {
    use crate::bitset::{BitSet, DynBits, FixedBits};
    use crate::combat;
    use crate::heuristic::{HeuristicRuntime, HeuristicSpec};
    use crate::model::{
        ChunkSumTable, Difficulty, EnemyData, EventKindData, KeyArray, MagicKind, MonsterTypeData,
        ShopCountArray, ShopCurrency, ShopData, ShopOptionData, ShopPricing, StateCore, ToolArray,
        TowerCore, TowerEngine,
    };
    use crate::search::{bucketed_beam_search_multi, SearchConfig, SearchDiag};
    use pyo3::exceptions::PyValueError;
    use pyo3::prelude::*;
    use pyo3::types::PyBytes;
    use std::time::Instant;

    type PyStateCoreTuple<'py> = (
        u32,                 // at_cell
        i64,                 // hp
        i64,                 // attack
        i64,                 // defense
        i64,                 // ward
        i64,                 // xp
        u32,                 // rank
        Vec<i32>,            // keys
        Bound<'py, PyBytes>, // done LE bytes
    );
    type PyStateExtTuple = (
        i64,                  // gold
        Vec<u32>,             // shop_counts
        i64,                  // lp
        Vec<(i64, i64, i64)>, // equips
        Vec<i32>,             // tools
    );
    type PyStateTuple<'py> = (PyStateCoreTuple<'py>, PyStateExtTuple);
    type PyRawStartCore = (
        u32,      // at_cell
        i64,      // hp
        i64,      // attack
        i64,      // defense
        i64,      // ward
        i64,      // xp
        u32,      // rank
        Vec<i32>, // keys
        Vec<u8>,  // done LE bytes
    );
    type PyRawStartTuple = (PyRawStartCore, PyStateExtTuple);

    type PyEnemyBase = (i64, i64, i64, i64, i64, u8, f64, i64, i64, i64);
    type PyEnemyExtra = (bool, f64, f64, u8, f64, i64, f64, bool);
    type PyEnemyTuple = (PyEnemyBase, PyEnemyExtra);

    type PyEventTuple = (
        u8,
        Option<PyEnemyTuple>,
        i64,
        i64,
        i64,
        i64,
        u16,
        Vec<(u16, i32)>,
        Vec<i64>,
    );

    type PyShopOptTuple = (Option<i64>, i64, i64, i64, i64, Vec<(u16, i32)>);
    type PyShopTuple = (u8, u8, i64, i64, i32, bool, Option<Vec<u8>>, Vec<PyShopOptTuple>);

    type PyR2Scalars = (bool, bool, bool, bool, bool, bool, bool, bool, usize, u32, bool);
    type PyR2StatsA = (i64, i64, i64, (i64, i64, i64), i64, bool);
    type PyR2StatsB = (f64, f64, f64, i64, f64, i64, [i64; 3]);
    type PyR2Arrays = (
        Vec<i32>,
        Vec<u32>,
        Vec<(i64, i64, i64)>,
        Vec<Vec<u32>>,
        Vec<Vec<u16>>,
        Vec<Vec<u8>>,
        Vec<Vec<(usize, u32)>>,
        Vec<u8>,
        Vec<Vec<u8>>,
    );
    type PyR2EvMasksA = (Vec<u8>, Vec<u8>, Vec<u8>, Vec<u8>, Vec<u8>, Vec<u8>);
    type PyR2EvMasksB = (
        Vec<u8>,
        Vec<u8>,
        Vec<u8>,
        Vec<u8>,
        Vec<u8>,
        Vec<u8>,
        Vec<u8>,
        Vec<u8>,
        Vec<u8>,
        Vec<u8>,
    );
    type PyR2CutsTables = (
        Vec<Vec<u8>>,
        Vec<Vec<u8>>,
        Vec<Vec<u8>>,
        Vec<Vec<Vec<u8>>>,
        Vec<bool>,
        Vec<usize>,
        Vec<usize>,
        Vec<i64>,
        Vec<i64>,
        Vec<i64>,
        Vec<Vec<i64>>,
    );
    type PyMonsterTypeSpec = (PyEnemyTuple, Vec<u8>, u32, i64, Vec<i64>, bool);
    type PyEnemyMutationsList = Vec<(usize, Vec<(usize, EnemyData)>)>;
    type PyR2MonstersGoal = (
        Vec<PyMonsterTypeSpec>,
        u32,
        bool,
        Vec<(i32, Vec<u8>)>,
        i32,
        i32,
        Vec<(usize, Vec<(usize, PyEnemyTuple)>)>,
    );
    type PyR2Npv = (Vec<u8>, Vec<i64>, Vec<i64>, Vec<i64>, f64, f64, Vec<u8>);
    type PyR3Stage = (
        usize,                               // num_tool_slots
        Vec<i32>,                            // cell_floors
        Vec<u8>,                             // step_into_trigger_bytes
        Vec<u8>,                             // step_into_item_bytes
        Vec<u32>,                            // step_into_cells
        Vec<(usize, u32)>,                   // event_dest_pairs
        Vec<(usize, Vec<u8>)>,               // forbid_pairs
        Vec<(usize, Vec<u8>, Vec<u8>)>,      // temp_lock_rules (grp, tmask, rmask)
        Vec<(usize, Vec<u8>)>,               // blocked_any_pairs (grp, any_mask)
        Vec<(Vec<u8>, Vec<u8>)>,             // atk_double_pairs (imask, tmask)
        Vec<(usize, Vec<PyEnemyTuple>)>,     // gauntlet_specs
        Vec<usize>,                          // escalating_cids
    );
    type PyStageSearchOpts = (
        i32,              // min_total_keys
        bool,             // shop_bucketing
        bool,             // want_anchors
        Option<Vec<u8>>,  // target_req_mask
        Option<Vec<u8>>,  // target_any_mask
        Option<Vec<u8>>,  // require_vis_mask
    );

    type PyHeurSpecTuple = (u8, (f64, f64, f64, f64), bool, Option<Vec<f64>>);
    type PySearchOptsTuple = (
        usize,       // width
        u32,         // extra_doors
        bool,        // enable_macros
        bool,        // stop_on_first
        bool,        // lazy_hp
        u8,          // hp_buy_mode (bit0=allow_hp_buys, bit1=defer_hp_buys)
        f64,         // goal_progress_bonus
        Option<i64>, // hp_bound_gt
        Option<f64>, // deadline_secs
        Option<f64>, // macro_cap_frac_override
        u8,          // diversity_mode
        u8,          // score_mode
    );
    type PySearchMasksTuple = (
        Vec<u8>,         // allowed_door_mask
        Vec<u8>,         // extra_door_mask
        Option<Vec<u8>>, // allowed_event_mask
        Option<Vec<u8>>, // target_done
        Option<Vec<u8>>, // target_comp
        Vec<u8>,         // unreachable_hp
    );
    type PySearchSolPart = (
        u32,                         // sol_seed_idx
        Option<Vec<(u8, u32, u32)>>, // sol_actions
        Option<i64>,                 // sol_hp
        u32,                         // near_seed_idx
        Option<Vec<(u8, u32, u32)>>, // near_actions
        Option<i64>,                 // near_hp
    );
    type PySearchExtraPart = (
        Vec<(u32, Vec<(u8, u32, u32)>, i64)>, // extra_solutions
        Vec<(f64, u32, Vec<(u8, u32, u32)>)>, // anchors
        u64,                                  // expanded
    );
    type PySearchDiagPart = (
        Vec<u64>, // diag scalars (27 fields)
        Vec<u64>, // bucket_nodes_expanded
        Vec<u64>, // bucket_beam_dropped
        Vec<u64>, // pareto_group_sizes (6)
    );
    type PySearchReturn = (PySearchSolPart, PySearchExtraPart, PySearchDiagPart);

    fn enemy_from_tuple(t: PyEnemyTuple) -> EnemyData {
        let (
            (hp, attack, defense, xp, first, magic_kind, magic_ratio, hits, solid_gap, gold),
            (has_extra, break_armor, counter_ratio, counter_mode, purge_ratio, fixed_dmg, vampire_ratio, vampire_add),
        ) = t;
        let magic = match magic_kind {
            1 => MagicKind::Full,
            2 => MagicKind::Ratio(magic_ratio),
            _ => MagicKind::None,
        };
        EnemyData {
            hp,
            attack,
            defense,
            xp,
            first,
            magic,
            hits,
            solid_gap,
            gold,
            has_extra,
            break_armor,
            counter_ratio,
            counter_mode,
            purge_ratio,
            fixed_dmg,
            vampire_ratio,
            vampire_add,
        }
    }

    fn parse_heur_spec(spec: PyHeurSpecTuple) -> HeuristicSpec {
        let (kind, (f0, f1, f2, f3), b0, opt_pen) = spec;
        match kind {
            0 => HeuristicSpec::Dynamic {
                gamma: f0,
                key_scale: f1,
                dyn_sort: b0,
                opt_door_penalty: opt_pen,
                gold_discount: f2,
                atk_pref: f3,
            },
            1 => HeuristicSpec::ShopExchange {
                atk_mult: f0,
                def_mult: f1,
                key_cost_scale: f2,
                gold_mult: f3,
            },
            2 => HeuristicSpec::SmoothStat {
                atk_mult: f0,
                def_mult: f1,
                ward_mult: f2,
                key_weight: f3,
            },
            4 => HeuristicSpec::MaxAdExchange {
                atk_bias: f0,
                key_val_scale: f1,
                hp_frac: f2,
                cash_discount: f3,
            },
            5 => HeuristicSpec::ShopExchangeHorizon {
                atk_mult: f0,
                def_mult: f1,
                key_cost_scale: f2,
                gold_mult: f3,
            },
            6 => {
                let (concave_beta, concave_ratio) = match opt_pen.as_deref() {
                    Some([beta, ratio, ..]) => (*beta, *ratio),
                    _ => (0.0, 0.0),
                };
                HeuristicSpec::ShopExchangeConcave {
                    atk_mult: f0,
                    def_mult: f1,
                    key_cost_scale: f2,
                    gold_mult: f3,
                    horizon_decay: b0,
                    concave_beta,
                    concave_ratio,
                }
            }
            7 => {
                let (concave_beta, concave_ratio) = match opt_pen.as_deref() {
                    Some([beta, ratio, ..]) => (*beta, *ratio),
                    _ => (0.0, 0.0),
                };
                HeuristicSpec::ShopExchangeMarginal {
                    atk_mult: f0,
                    def_mult: f1,
                    key_cost_scale: f2,
                    gold_mult: f3,
                    horizon_decay: b0,
                    concave_beta,
                    concave_ratio,
                }
            }
            8 => HeuristicSpec::StageLocalShop {
                atk_w: f0,
                def_w: f1,
                gold_rate: f2,
                xp_rate: f3,
                def_overflow_damp: b0,
                params: opt_pen.unwrap_or_default(),
            },
            _ => HeuristicSpec::HpOnly,
        }
    }

    fn encode_diag(d: &SearchDiag) -> (Vec<u64>, Vec<u64>, Vec<u64>, Vec<u64>) {
        let scalars = vec![
            d.max_bucket_progress as u64,
            d.buckets_visited,
            d.nodes_expanded,
            d.beam_truncated_count,
            d.beam_dropped,
            d.shop_expansions,
            d.shop_gold_expansions,
            d.shop_xp_expansions,
            d.shop_lp_expansions,
            d.shop_candidates_generated,
            d.shop_candidates_pruned,
            d.shop_options_pruned,
            d.shop_beam_ns,
            d.shop_buys,
            d.shop_rescue_calls,
            d.shop_cashout_calls,
            d.shop_cashout_pops,
            d.currency_pareto_dropped,
            d.dominated_pruned,
            d.key_feasibility_pruned,
            d.hp_bound_pruned,
            d.dead_end_pruned,
            d.no_unlocking,
            d.unbreakable,
            d.lethal_loss,
            d.boss_blocked,
            d.deadline_hit,
        ];
        (
            scalars,
            d.bucket_nodes_expanded.clone(),
            d.bucket_beam_dropped.clone(),
            d.pareto_group_sizes.to_vec(),
        )
    }

    #[allow(clippy::too_many_arguments)]
    fn build_core<B: BitSet>(
        num_events: usize,
        num_groups: usize,
        num_keys: usize,
        num_counters: usize,
        num_equip_slots: usize,
        event_bytes: usize,
        group_bytes: usize,
        difficulty: Difficulty,
        use_ward: bool,
        zero_keys_on_exit: bool,
        is_symmetric: bool,
        has_complex_blocked: bool,
        boss_index: Option<usize>,
        exit_cell: u32,
        events: Box<[EventKindData]>,
        prereq_pairs: &[(usize, Vec<u8>)],
        growth: Box<[(i64, i64, i64, i64)]>,
        shops: Box<[ShopData]>,
        shop_unlock_bytes: &[Option<Vec<u8>>],
        required_bytes: &[u8],
        sentries_bytes: &[u8],
        edges_bytes: &[Vec<u8>],
        group_contact_bytes: &[Vec<u8>],
        event_group: Box<[i32]>,
        event_block_bytes: &[Vec<u8>],
        extra_blocked_pairs: &[(usize, Vec<u8>)],
        gate_grp: Option<usize>,
        cell_to_group: Box<[i32]>,
        adj_origins: Box<[Box<[(usize, u32)]>]>,
        asym_src_bytes: &[u8],
        perm_src_bytes: &[u8],
        asym_req_pairs: &[(usize, Option<Vec<u8>>)],
        collect_skip_bytes: &[u8],
        free_item_bytes: &[u8],
        other_free_bytes: &[u8],
        monster_group_specs: &[(EnemyData, Vec<u8>)],
        r2_scalars: &PyR2Scalars,
        r2_stats_a: &PyR2StatsA,
        r2_stats_b: &PyR2StatsB,
        r2_arrays: &PyR2Arrays,
        r2_masks_a: &PyR2EvMasksA,
        r2_masks_b: &PyR2EvMasksB,
        r2_cuts: &PyR2CutsTables,
        r2_mg: &(Vec<(EnemyData, Vec<u8>, u32, i64, Vec<i64>, bool)>, u32, bool, Vec<(i32, Vec<u8>)>, i32, i32, PyEnemyMutationsList),
        r2_npv: &PyR2Npv,
        r3_stage: &(
            usize,
            Vec<i32>,
            Vec<u8>,
            Vec<u8>,
            Vec<u32>,
            Vec<(usize, u32)>,
            Vec<(usize, Vec<u8>)>,
            Vec<(usize, Vec<u8>, Vec<u8>)>,
            Vec<(usize, Vec<u8>)>,
            Vec<(Vec<u8>, Vec<u8>)>,
            Vec<usize>,
        ),
    ) -> TowerCore<B> {
        let words = num_events.max(num_groups).max(1).div_ceil(64);
        let mut event_prereqs = vec![None; num_events].into_boxed_slice();
        for (idx, bs) in prereq_pairs {
            event_prereqs[*idx] = Some(B::from_le_bytes(bs, words));
        }
        let mut enemy_mutations_vec: Vec<Box<[(usize, EnemyData)]>> =
            vec![Box::new([]); num_events];
        for (target_idx, muts) in &r2_mg.6 {
            if *target_idx < num_events {
                enemy_mutations_vec[*target_idx] = muts.clone().into_boxed_slice();
            }
        }
        let enemy_mutations = enemy_mutations_vec.into_boxed_slice();

        let edges: Box<[B]> = edges_bytes
            .iter()
            .map(|b| B::from_le_bytes(b, words))
            .collect::<Vec<_>>()
            .into_boxed_slice();
        let group_contact_mask: Box<[B]> = group_contact_bytes
            .iter()
            .map(|b| B::from_le_bytes(b, words))
            .collect::<Vec<_>>()
            .into_boxed_slice();
        let event_block_bit: Box<[B]> = event_block_bytes
            .iter()
            .map(|b| B::from_le_bytes(b, words))
            .collect::<Vec<_>>()
            .into_boxed_slice();
        let single_blockers: Box<[(usize, B)]> = event_block_bit
            .iter()
            .enumerate()
            .filter(|(_, m)| !m.is_zero())
            .map(|(idx, m)| (idx, m.clone()))
            .collect::<Vec<_>>()
            .into_boxed_slice();
        let extra_blocked: Box<[(usize, B)]> = extra_blocked_pairs
            .iter()
            .map(|(g, b)| (*g, B::from_le_bytes(b, words)))
            .collect::<Vec<_>>()
            .into_boxed_slice();
        let asym_reqs: Box<[(usize, Option<B>)]> = asym_req_pairs
            .iter()
            .map(|(u, opt_b)| (*u, opt_b.as_ref().map(|b| B::from_le_bytes(b, words))))
            .collect::<Vec<_>>()
            .into_boxed_slice();
        let monster_groups: Box<[(EnemyData, B)]> = monster_group_specs
            .iter()
            .map(|(ed, b)| (*ed, B::from_le_bytes(b, words)))
            .collect::<Vec<_>>()
            .into_boxed_slice();

        let (
            is_full_clear,
            relaxed_keys,
            has_shops,
            has_tolls,
            has_xp_shops,
            has_gold_shops,
            has_lp_shops,
            has_nonmonotone_traits,
            total_work,
            base_rank,
            has_key_sell_shops,
        ) = *r2_scalars;
        let (init_attack, init_defense, init_ward, final_stats, boss_final_loss, monotone_growth) =
            *r2_stats_a;
        let (
            best_hp_per_gold,
            best_hp_per_xp,
            best_hp_per_lp,
            max_toll,
            def_scale,
            max_pure_hp_buy,
            min_shop_cost,
        ) = *r2_stats_b;

        let group_contacts_list = r2_arrays
            .3
            .iter()
            .map(|v| v.clone().into_boxed_slice())
            .collect::<Vec<_>>()
            .into_boxed_slice();
        let group_shops = r2_arrays
            .4
            .iter()
            .map(|v| v.clone().into_boxed_slice())
            .collect::<Vec<_>>()
            .into_boxed_slice();
        let shop_vis_mask = r2_arrays
            .5
            .iter()
            .map(|b| B::from_le_bytes(b, words))
            .collect::<Vec<_>>()
            .into_boxed_slice();
        let shop_unlock_mask = shop_unlock_bytes
            .iter()
            .map(|opt_b| opt_b.as_ref().map(|b| B::from_le_bytes(b, words)))
            .collect::<Vec<_>>()
            .into_boxed_slice();
        let shop_adj_origins = r2_arrays
            .6
            .iter()
            .map(|v| v.clone().into_boxed_slice())
            .collect::<Vec<_>>()
            .into_boxed_slice();
        let group_ever_contacts = if r2_arrays.8.is_empty() {
            None
        } else {
            Some(
                r2_arrays
                    .8
                    .iter()
                    .map(|b| B::from_le_bytes(b, words))
                    .collect::<Vec<_>>()
                    .into_boxed_slice(),
            )
        };

        let doors_by_color = r2_cuts
            .0
            .iter()
            .map(|b| B::from_le_bytes(b, words))
            .collect::<Vec<_>>()
            .into_boxed_slice();
        let mandatory_by_color = r2_cuts
            .1
            .iter()
            .map(|b| B::from_le_bytes(b, words))
            .collect::<Vec<_>>()
            .into_boxed_slice();
        let opt_door_masks = r2_cuts
            .2
            .iter()
            .map(|b| B::from_le_bytes(b, words))
            .collect::<Vec<_>>()
            .into_boxed_slice();
        let disjoint_cuts = r2_cuts
            .3
            .iter()
            .map(|list| {
                list.iter()
                    .map(|b| B::from_le_bytes(b, words))
                    .collect::<Vec<_>>()
                    .into_boxed_slice()
            })
            .collect::<Vec<_>>()
            .into_boxed_slice();

        let hp_sum = ChunkSumTable::from_values(&r2_cuts.7);
        let xp_sum = ChunkSumTable::from_values(&r2_cuts.8);
        let mut gold_vals = vec![0i64; num_events];
        for (i, ev) in events.iter().enumerate() {
            let mut g: i64 = match ev {
                EventKindData::Gold(v) if *v > 0 => *v,
                EventKindData::Monster(en) if en.gold > 0 => en.gold,
                EventKindData::Trade {
                    currency: ShopCurrency::Gold,
                    cost,
                    ..
                } if *cost < 0 => -(*cost),
                EventKindData::Gauntlet(ens) => ens
                    .iter()
                    .filter(|e| e.gold > 0)
                    .map(|e| e.gold)
                    .fold(0i64, |a, b| a.saturating_add(b)),
                _ => 0,
            };
            if i < enemy_mutations.len() {
                for &(_, ref mut_en) in enemy_mutations[i].iter() {
                    if mut_en.gold > g {
                        g = mut_en.gold;
                    }
                }
            }
            gold_vals[i] = g;
        }
        let gold_sum = ChunkSumTable::from_values(&gold_vals);
        let mut min_gold_key_price = vec![0i64; num_keys];
        let mut buyable_gold_key_colors: Vec<usize> = Vec::new();
        let init_sc = ShopCountArray::from_slice(&r2_arrays.1, num_counters);
        let mut has_gold_gen_shop = false;
        for sh in shops.iter() {
            if sh.currency != ShopCurrency::Gold {
                continue;
            }
            for (oi, opt) in sh.options.iter().enumerate() {
                if let Some(c) = opt.cost {
                    if c < 0 {
                        has_gold_gen_shop = true;
                        break;
                    }
                } else {
                    match sh.pricing {
                        ShopPricing::Linear(b, s) | ShopPricing::Quadratic(b, s) => {
                            if b < 0 || s < 0 {
                                has_gold_gen_shop = true;
                                break;
                            }
                        }
                        ShopPricing::Square(b) => {
                            if b < 0 {
                                has_gold_gen_shop = true;
                                break;
                            }
                        }
                        ShopPricing::Fixed => {}
                    }
                }
                if sh.price(oi, &init_sc) < 0 {
                    has_gold_gen_shop = true;
                    break;
                }
            }
            if has_gold_gen_shop {
                break;
            }
        }
        if !has_key_sell_shops && !has_gold_gen_shop && num_keys > 0 {
            let mut nongold_src = vec![false; num_keys];
            let mut free_gold_src = vec![false; num_keys];
            for ev in events.iter() {
                if let EventKindData::Trade { keys, .. } = ev {
                    for &(kc, kq) in keys.iter() {
                        let ci = kc as usize;
                        if ci < num_keys && kq > 0 {
                            nongold_src[ci] = true;
                        }
                    }
                }
            }
            for sh in shops.iter() {
                for (oi, opt) in sh.options.iter().enumerate() {
                    if opt.keys.is_empty() {
                        continue;
                    }
                    if sh.currency != ShopCurrency::Gold {
                        for &(kc, kq) in opt.keys.iter() {
                            let ci = kc as usize;
                            if ci < num_keys && kq > 0 {
                                nongold_src[ci] = true;
                            }
                        }
                        continue;
                    }
                    let mut pos_by_color = vec![0i64; num_keys];
                    let mut distinct_pos = 0usize;
                    let mut single_ci = 0usize;
                    for &(kc, kq) in opt.keys.iter() {
                        let ci = kc as usize;
                        if ci < num_keys && kq > 0 {
                            if pos_by_color[ci] == 0 {
                                distinct_pos += 1;
                                single_ci = ci;
                            }
                            pos_by_color[ci] = pos_by_color[ci].saturating_add(kq as i64);
                        }
                    }
                    if distinct_pos == 0 {
                        continue;
                    }
                    if distinct_pos > 1 {
                        for ci in 0..num_keys {
                            if pos_by_color[ci] > 0 {
                                free_gold_src[ci] = true;
                            }
                        }
                        continue;
                    }
                    let price = sh.price(oi, &init_sc);
                    let kq = pos_by_color[single_ci];
                    if price <= 0 {
                        free_gold_src[single_ci] = true;
                    } else {
                        let unit = price / kq;
                        if unit <= 0 {
                            free_gold_src[single_ci] = true;
                        } else if min_gold_key_price[single_ci] == 0
                            || unit < min_gold_key_price[single_ci]
                        {
                            min_gold_key_price[single_ci] = unit;
                        }
                    }
                }
            }
            for c in 0..num_keys {
                let is_buyable = c < r2_cuts.4.len() && r2_cuts.4[c];
                let has_cut = !mandatory_by_color[c].is_zero() || !disjoint_cuts[c].is_empty();
                if !is_buyable || !has_cut || nongold_src[c] || free_gold_src[c] {
                    min_gold_key_price[c] = 0;
                } else if min_gold_key_price[c] > 0 {
                    buyable_gold_key_colors.push(c);
                }
            }
        }
        let loss_sum = ChunkSumTable::from_values(&r2_cuts.9);
        let key_sums = r2_cuts
            .10
            .iter()
            .map(|vals| ChunkSumTable::from_values(vals))
            .collect::<Vec<_>>()
            .into_boxed_slice();

        let monster_types = r2_mg
            .0
            .iter()
            .map(|(ed, mb, tc, fl, rl, hm)| MonsterTypeData {
                enemy: *ed,
                mask: B::from_le_bytes(mb, words),
                total_count: *tc,
                final_loss: *fl,
                rank_losses: rl.clone().into_boxed_slice(),
                has_mandatory: *hm,
            })
            .collect::<Vec<_>>()
            .into_boxed_slice();
        let goal_dist_tiers = r2_mg
            .3
            .iter()
            .map(|(d, mb)| (*d, B::from_le_bytes(mb, words)))
            .collect::<Vec<_>>()
            .into_boxed_slice();

        let prereq_sources = B::from_le_bytes(&r2_masks_b.3, words);
        let boss_mask = B::from_le_bytes(&r2_masks_b.6, words);
        let sentries = B::from_le_bytes(sentries_bytes, words);

        let mut vampire_mask = B::zero(words);
        for (i, ev) in events.iter().enumerate() {
            if let EventKindData::Monster(en) = ev {
                if en.vampire_ratio > 0.0 {
                    vampire_mask.set(i);
                }
            }
        }
        let mut leaf_hp_mask = B::zero(words);
        let mut leaf_hp_vals = vec![0i64; num_events];
        if !vampire_mask.is_zero() {
            for (i, ev) in events.iter().enumerate() {
                let hp_val = match ev {
                    EventKindData::Hp(v) if *v > 0 => *v,
                    _ => continue,
                };
                if prereq_sources.test(i) || boss_mask.test(i) || sentries.test(i) {
                    continue;
                }
                let g_raw = event_group[i];
                if g_raw < 0 {
                    continue;
                }
                let g = g_raw as usize;
                if gate_grp == Some(g) {
                    continue;
                }
                // Both-direction bidirectionality: never mark a cell on a one-way edge as a leaf.
                let mut bidir = true;
                for u in 0..num_groups {
                    if edges[u].test(g) != edges[g].test(u) {
                        bidir = false;
                        break;
                    }
                }
                if !bidir {
                    continue;
                }
                // Check !is_cut: removing g leaves all neighbors mutually connected.
                let mut nbrs = Vec::new();
                let mut e_g = edges[g].clone();
                while let Some(nb) = e_g.pop_lsb() {
                    if nb != g {
                        nbrs.push(nb);
                    }
                }
                let mut is_cut = false;
                if nbrs.len() >= 2 {
                    let mut blk = B::zero(words);
                    blk.set(g);
                    let mut vis_wo = B::zero(words);
                    let mut frontier = B::zero(words);
                    frontier.set(nbrs[0]);
                    while let Some(grp) = frontier.pop_lsb() {
                        vis_wo.set(grp);
                        frontier.or_and_not2(&edges[grp], &blk, &vis_wo);
                    }
                    if nbrs[1..].iter().any(|&nb| !vis_wo.test(nb)) {
                        is_cut = true;
                    }
                }
                if is_cut {
                    continue;
                }
                let mut blocks_event = false;
                let mut gc = group_contact_mask[g].clone();
                while let Some(ci) = gc.pop_lsb() {
                    if ci != i && adj_origins[ci].iter().all(|&(og, _)| og == g) {
                        blocks_event = true;
                        break;
                    }
                }
                if blocks_event {
                    continue;
                }
                let mut blocks_shop = false;
                for (si, sh) in shops.iter().enumerate() {
                    if !sh.remote
                        && !shop_adj_origins[si].is_empty()
                        && shop_adj_origins[si].iter().all(|&(og, _)| og == g)
                    {
                        blocks_shop = true;
                        break;
                    }
                }
                if blocks_shop {
                    continue;
                }
                leaf_hp_mask.set(i);
                leaf_hp_vals[i] = hp_val;
            }
        }
        let leaf_hp_sum = ChunkSumTable::from_values(&leaf_hp_vals);

        let npv_hp_per_stat = {
            let mut best_ratio = 0.0f64;
            for sh in &shops {
                let mut sh_max_hp = 0i64;
                let mut sh_min_stat = i64::MAX;
                for opt in &sh.options {
                    if !opt.keys.is_empty() {
                        continue;
                    }
                    if opt.hp > 0 && opt.attack == 0 && opt.defense == 0 && opt.ward == 0 {
                        if opt.hp > sh_max_hp {
                            sh_max_hp = opt.hp;
                        }
                    }
                    let st_sum = opt.attack + opt.defense + opt.ward;
                    if st_sum > 0 && st_sum < sh_min_stat {
                        sh_min_stat = st_sum;
                    }
                }
                if sh_max_hp > 0 && sh_min_stat < i64::MAX {
                    let r = (sh_max_hp as f64) / (sh_min_stat as f64);
                    if r > best_ratio {
                        best_ratio = r;
                    }
                }
            }
            best_ratio
        };

        let num_tool_slots = r3_stage.0;
        let cell_floors = r3_stage.1.clone().into_boxed_slice();
        let mut floor_vis_map: std::collections::BTreeMap<i32, B> = std::collections::BTreeMap::new();
        for (cidx, &fl) in cell_floors.iter().enumerate() {
            if let Some(&g) = cell_to_group.get(cidx) {
                if g >= 0 {
                    floor_vis_map
                        .entry(fl)
                        .or_insert_with(|| B::zero(words))
                        .set(g as usize);
                }
            }
        }
        let mut floor_vis_masks_vec: Vec<(i32, B)> = floor_vis_map.into_iter().collect();
        floor_vis_masks_vec.reverse();
        let floor_vis_masks = floor_vis_masks_vec.into_boxed_slice();
        let step_into_trigger_mask = B::from_le_bytes(&r3_stage.2, words);
        let step_into_item_mask = B::from_le_bytes(&r3_stage.3, words);
        let step_into_cells = if r3_stage.4.len() >= num_events {
            r3_stage.4.clone().into_boxed_slice()
        } else {
            vec![0u32; num_events].into_boxed_slice()
        };
        let mut event_dests_vec: Vec<Option<u32>> = vec![None; num_events];
        let mut dest_event_mask = B::zero(words);
        for &(eidx, dcell) in &r3_stage.5 {
            if eidx < num_events {
                event_dests_vec[eidx] = Some(dcell);
                dest_event_mask.set(eidx);
            }
        }
        let event_dests = event_dests_vec.into_boxed_slice();

        let mut event_forbid_vec: Vec<Option<B>> = vec![None; num_events];
        let mut forbid_list_vec: Vec<(usize, B)> = Vec::with_capacity(r3_stage.6.len());
        for (eidx, fbytes) in &r3_stage.6 {
            if *eidx < num_events {
                let fb = B::from_le_bytes(fbytes, words);
                if !fb.is_zero() {
                    event_forbid_vec[*eidx] = Some(fb.clone());
                    forbid_list_vec.push((*eidx, fb));
                }
            }
        }
        let event_forbid_prereqs = event_forbid_vec.into_boxed_slice();
        let forbid_list = forbid_list_vec.into_boxed_slice();

        let temp_lock_group_rules: Box<[(usize, B, B)]> = r3_stage
            .7
            .iter()
            .filter(|(grp, _, _)| *grp < num_groups)
            .map(|(grp, tb, rb)| {
                (
                    *grp,
                    B::from_le_bytes(tb, words),
                    B::from_le_bytes(rb, words),
                )
            })
            .collect::<Vec<_>>()
            .into_boxed_slice();

        let blocked_any: Box<[(usize, B)]> = r3_stage
            .8
            .iter()
            .filter(|(grp, _)| *grp < num_groups)
            .map(|(grp, ab)| (*grp, B::from_le_bytes(ab, words)))
            .collect::<Vec<_>>()
            .into_boxed_slice();

        let atk_double_rules: Box<[(B, B)]> = r3_stage
            .9
            .iter()
            .map(|(ib, tb)| (B::from_le_bytes(ib, words), B::from_le_bytes(tb, words)))
            .collect::<Vec<_>>()
            .into_boxed_slice();

        let has_dynamic_reach = !forbid_list.is_empty()
            || !temp_lock_group_rules.is_empty()
            || !blocked_any.is_empty();
        let has_stat_reset_or_pct = events.iter().any(|ev| {
            matches!(
                ev,
                EventKindData::StatReset { .. }
                    | EventKindData::PctStat { .. }
                    | EventKindData::Gauntlet(_)
            )
        });
        let escalating_cids = r3_stage.10.clone().into_boxed_slice();

        TowerCore {
            num_events,
            num_groups,
            words,
            num_keys,
            num_counters,
            num_equip_slots,
            num_tool_slots,
            event_bytes,
            group_bytes,
            difficulty,
            use_ward,
            zero_keys_on_exit,
            is_symmetric,
            has_complex_blocked,
            boss_index,
            exit_cell,
            is_full_clear,
            relaxed_keys,
            has_shops,
            has_tolls,
            has_xp_shops,
            has_gold_shops,
            has_lp_shops,
            has_key_sell_shops,
            has_nonmonotone_traits,
            total_work,
            init_attack,
            init_defense,
            init_ward,
            init_keys: r2_arrays.0.clone().into_boxed_slice(),
            init_shop_counts: r2_arrays.1.clone().into_boxed_slice(),
            final_stats,
            boss_final_loss,
            monotone_growth,
            rank_caps: r2_arrays.2.clone().into_boxed_slice(),
            base_rank,
            best_hp_per_gold,
            best_hp_per_xp,
            best_hp_per_lp,
            max_toll,
            def_scale,
            min_shop_cost,
            max_pure_hp_buy,
            events,
            event_prereqs,
            enemy_mutations,
            growth,
            shops,
            required: B::from_le_bytes(required_bytes, words),
            sentries,
            edges,
            group_contact_mask,
            group_contacts_list,
            event_group,
            event_block_bit,
            single_blockers,
            extra_blocked,
            gate_grp,
            cell_to_group,
            adj_origins,
            shop_vis_mask,
            shop_unlock_mask,
            all_shop_vis_mask: B::from_le_bytes(&r2_arrays.7, words),
            shop_adj_origins,
            group_shops,
            group_ever_contacts,
            asym_src_mask: B::from_le_bytes(asym_src_bytes, words),
            perm_src_mask: B::from_le_bytes(perm_src_bytes, words),
            asym_reqs,
            monster_mask: B::from_le_bytes(&r2_masks_a.0, words),
            req_monster_mask: B::from_le_bytes(&r2_masks_a.1, words),
            gem_mask: B::from_le_bytes(&r2_masks_a.2, words),
            hp_mask: B::from_le_bytes(&r2_masks_a.3, words),
            key_mask: B::from_le_bytes(&r2_masks_a.4, words),
            door_mask: B::from_le_bytes(&r2_masks_a.5, words),
            toll_mask: B::from_le_bytes(&r2_masks_b.0, words),
            item_mask: B::from_le_bytes(&r2_masks_b.1, words),
            work_mask: B::from_le_bytes(&r2_masks_b.2, words),
            prereq_sources,
            mandatory_monsters: B::from_le_bytes(&r2_masks_b.4, words),
            goal_guard_mask: B::from_le_bytes(&r2_masks_b.5, words),
            boss_mask,
            mutated_monster_mask: B::from_le_bytes(&r2_masks_b.7, words),
            scale_mask: B::from_le_bytes(&r2_masks_b.8, words),
            paid_trade_mask: B::from_le_bytes(&r2_masks_b.9, words),
            vampire_mask,
            leaf_hp_mask,
            collect_skip_mask: B::from_le_bytes(collect_skip_bytes, words),
            free_item_mask: B::from_le_bytes(free_item_bytes, words),
            other_free_mask: B::from_le_bytes(other_free_bytes, words),
            doors_by_color,
            mandatory_by_color,
            opt_door_masks,
            disjoint_cuts,
            buyable_key_colors: r2_cuts.4.clone().into_boxed_slice(),
            check_key_colors: r2_cuts.5.clone().into_boxed_slice(),
            unbuyable_scarce_keys: r2_cuts.6.clone().into_boxed_slice(),
            hp_sum,
            leaf_hp_sum,
            xp_sum,
            gold_sum,
            loss_sum,
            key_sums,
            min_gold_key_price: min_gold_key_price.into_boxed_slice(),
            buyable_gold_key_colors: buyable_gold_key_colors.into_boxed_slice(),
            monster_groups,
            monster_types,
            req_monster_total: r2_mg.1,
            boss_is_monster: r2_mg.2,
            goal_dist_tiers,
            goal_d0: r2_mg.4,
            goal_fallback_d: r2_mg.5,
            dead_end_opt_mask: B::from_le_bytes(&r2_npv.0, words),
            dead_end_pocket_hp: r2_npv.1.clone().into_boxed_slice(),
            dead_end_pocket_gold: r2_npv.2.clone().into_boxed_slice(),
            dead_end_pocket_xp: r2_npv.3.clone().into_boxed_slice(),
            npv_hp_per_gold: r2_npv.4,
            npv_hp_per_xp: r2_npv.5,
            npv_hp_per_stat,
            bucket_mask: B::from_le_bytes(&r2_npv.6, words),
            cell_floors,
            floor_vis_masks,
            step_into_trigger_mask,
            step_into_item_mask,
            step_into_cells,
            event_dests,
            dest_event_mask,
            event_forbid_prereqs,
            forbid_list,
            temp_lock_group_rules,
            blocked_any,
            atk_double_rules,
            has_dynamic_reach,
            has_stat_reset_or_pct,
            escalating_cids,
        }
    }

    #[allow(clippy::too_many_arguments)]
    fn make_state<B: BitSet>(
        core: &TowerCore<B>,
        at_cell: u32,
        hp: i64,
        attack: i64,
        defense: i64,
        ward: i64,
        xp: i64,
        rank: u32,
        keys: &[i32],
        done_bytes: &[u8],
        gold: i64,
        shop_counts: &[u32],
        lp: i64,
        equips: &[(i64, i64, i64)],
        tools: &[i32],
    ) -> StateCore<B> {
        let eq_opt = if core.num_equip_slots > 0 || !equips.is_empty() {
            let len = core.num_equip_slots.max(equips.len());
            let mut buf = vec![(0, 0, 0); len];
            let n = equips.len().min(len);
            buf[..n].copy_from_slice(&equips[..n]);
            Some(buf.into_boxed_slice())
        } else {
            None
        };
        let t_len = core.num_tool_slots.max(tools.len());
        let tool_arr = if t_len > 0 {
            ToolArray::from_slice(tools, t_len)
        } else {
            ToolArray::empty()
        };
        StateCore {
            hp,
            attack,
            defense,
            ward,
            xp,
            gold,
            lp,
            at_cell,
            rank,
            keys: KeyArray::from_slice(keys, core.num_keys),
            shop_counts: ShopCountArray::from_slice(shop_counts, core.num_counters),
            tools: tool_arr,
            equips: eq_opt,
            done: B::from_le_bytes(done_bytes, core.words),
        }
    }

    fn state_to_py<'py, B: BitSet>(
        py: Python<'py>,
        core: &TowerCore<B>,
        st: &StateCore<B>,
    ) -> PyStateTuple<'py> {
        let done_py = PyBytes::new(py, &st.done.to_le_bytes(core.event_bytes));
        let equips_vec = match &st.equips {
            Some(slice) => slice.to_vec(),
            None => Vec::new(),
        };
        let tools_vec = if core.num_tool_slots > 0 {
            st.tools.to_vec(core.num_tool_slots)
        } else {
            Vec::new()
        };
        (
            (
                st.at_cell,
                st.hp,
                st.attack,
                st.defense,
                st.ward,
                st.xp,
                st.rank,
                st.keys.to_vec(core.num_keys),
                done_py,
            ),
            (
                st.gold,
                st.shop_counts.to_vec(core.num_counters),
                st.lp,
                equips_vec,
                tools_vec,
            ),
        )
    }

    #[pyclass]
    pub struct PyRustTowerCore {
        engine: TowerEngine,
    }

    macro_rules! dispatch_engine {
        ($self:expr, $core:ident => $body:expr) => {
            match &$self.engine {
                TowerEngine::B256($core) => $body,
                TowerEngine::B512($core) => $body,
                TowerEngine::B1024($core) => $body,
                TowerEngine::B2048($core) => $body,
                TowerEngine::B4096($core) => $body,
                TowerEngine::BDyn($core) => $body,
            }
        };
    }

    #[pymethods]
    impl PyRustTowerCore {
        #[new]
        #[allow(clippy::too_many_arguments)]
        fn new(
            num_events: usize,
            num_groups: usize,
            num_keys: usize,
            num_counters: usize,
            num_equip_slots: usize,
            event_bytes: usize,
            group_bytes: usize,
            difficulty_code: u8,
            use_ward: bool,
            zero_keys_on_exit: bool,
            is_symmetric: bool,
            has_complex_blocked: bool,
            boss_index: Option<usize>,
            exit_cell: u32,
            event_specs: Vec<PyEventTuple>,
            prereq_pairs: Vec<(usize, Vec<u8>)>,
            growth: Vec<(i64, i64, i64, i64)>,
            shop_specs: Vec<PyShopTuple>,
            required_bytes: Vec<u8>,
            sentries_bytes: Vec<u8>,
            edges_bytes: Vec<Vec<u8>>,
            group_contact_bytes: Vec<Vec<u8>>,
            event_group: Vec<i32>,
            event_block_bytes: Vec<Vec<u8>>,
            extra_blocked_pairs: Vec<(usize, Vec<u8>)>,
            gate_grp: Option<usize>,
            cell_to_group: Vec<i32>,
            adj_origins: Vec<Vec<(usize, u32)>>,
            asym_src_bytes: Vec<u8>,
            perm_src_bytes: Vec<u8>,
            asym_req_pairs: Vec<(usize, Option<Vec<u8>>)>,
            collect_skip_bytes: Vec<u8>,
            free_item_bytes: Vec<u8>,
            other_free_bytes: Vec<u8>,
            monster_group_specs: Vec<(PyEnemyTuple, Vec<u8>)>,
            r2_scalars: PyR2Scalars,
            r2_stats_a: PyR2StatsA,
            r2_stats_b: PyR2StatsB,
            r2_arrays: PyR2Arrays,
            r2_masks_a: PyR2EvMasksA,
            r2_masks_b: PyR2EvMasksB,
            r2_cuts: PyR2CutsTables,
            r2_monsters_goal: PyR2MonstersGoal,
            r2_npv: PyR2Npv,
            r3_stage: PyR3Stage,
        ) -> PyResult<Self> {
            let mut gauntlet_map: std::collections::HashMap<usize, Box<[EnemyData]>> =
                std::collections::HashMap::new();
            for (gidx, gen_list) in r3_stage.10 {
                let conv: Vec<EnemyData> = gen_list.into_iter().map(enemy_from_tuple).collect();
                gauntlet_map.insert(gidx, conv.into_boxed_slice());
            }

            let events: Box<[EventKindData]> = event_specs
                .into_iter()
                .enumerate()
                .map(|(ev_idx, (kind_code, enemy_opt, da, dd, dw, val, slot, key_pairs, extra_ints))| {
                    match kind_code {
                        0 => EventKindData::Monster(enemy_from_tuple(
                            enemy_opt.expect("monster event requires enemy tuple"),
                        )),
                        1 => EventKindData::Stat { da, dd, dw },
                        2 => EventKindData::Hp(val),
                        3 => EventKindData::Gold(val),
                        4 => EventKindData::Lp(val),
                        5 => EventKindData::Toll(val),
                        6 => EventKindData::Key(key_pairs.into_boxed_slice()),
                        7 => EventKindData::Door(slot),
                        8 => EventKindData::Equip {
                            slot,
                            ea: da,
                            ed: dd,
                            ew: dw,
                        },
                        9 => EventKindData::Goal,
                        10 => EventKindData::Item,
                        11 => EventKindData::Scale {
                            hp_n: extra_ints[0],
                            hp_d: extra_ints[1],
                            atk_n: extra_ints[2],
                            atk_d: extra_ints[3],
                            def_n: extra_ints[4],
                            def_d: extra_ints[5],
                            ward_n: extra_ints[6],
                            ward_d: extra_ints[7],
                        },
                        12 => {
                            let mut t_pairs: Vec<(u16, i32)> = Vec::new();
                            let mut ti = 6usize;
                            while ti + 1 < extra_ints.len() {
                                t_pairs.push((extra_ints[ti] as u16, extra_ints[ti + 1] as i32));
                                ti += 2;
                            }
                            EventKindData::Trade {
                                currency: ShopCurrency::from_u8(extra_ints[0] as u8),
                                cost: extra_ints[1],
                                dh: extra_ints[2],
                                da: extra_ints[3],
                                dd: extra_ints[4],
                                dw: extra_ints[5],
                                keys: key_pairs.into_boxed_slice(),
                                tools: t_pairs.into_boxed_slice(),
                            }
                        }
                        13 => EventKindData::Tool {
                            slot,
                            qty: val as i32,
                        },
                        14 => EventKindData::StatReset {
                            hp: if extra_ints.get(0).copied().unwrap_or(0) != 0 {
                                extra_ints.get(1).copied()
                            } else {
                                None
                            },
                            attack: if extra_ints.get(2).copied().unwrap_or(0) != 0 {
                                extra_ints.get(3).copied()
                            } else {
                                None
                            },
                            defense: if extra_ints.get(4).copied().unwrap_or(0) != 0 {
                                extra_ints.get(5).copied()
                            } else {
                                None
                            },
                            ward: if extra_ints.get(6).copied().unwrap_or(0) != 0 {
                                extra_ints.get(7).copied()
                            } else {
                                None
                            },
                        },
                        15 => EventKindData::PctStat {
                            atk_n: extra_ints.get(0).copied().unwrap_or(0),
                            atk_d: extra_ints.get(1).copied().unwrap_or(1),
                            def_n: extra_ints.get(2).copied().unwrap_or(0),
                            def_d: extra_ints.get(3).copied().unwrap_or(1),
                        },
                        16 => EventKindData::Breakable,
                        17 => EventKindData::Gauntlet(
                            gauntlet_map.remove(&ev_idx).unwrap_or_default(),
                        ),
                        _ => EventKindData::Other,
                    }
                })
                .collect::<Vec<_>>()
                .into_boxed_slice();

            let mut shop_unlock_bytes: Vec<Option<Vec<u8>>> = Vec::with_capacity(shop_specs.len());
            let shops: Box<[ShopData]> = shop_specs
                .into_iter()
                .map(|(currency, pricing_kind, p1, p2, counter_id, remote, unlock_mask, opts)| {
                    shop_unlock_bytes.push(unlock_mask);
                    let pricing = match pricing_kind {
                        1 => ShopPricing::Linear(p1, p2),
                        2 => ShopPricing::Quadratic(p1, p2),
                        3 => ShopPricing::Square(p1),
                        _ => ShopPricing::Fixed,
                    };
                    let options = opts
                        .into_iter()
                        .map(|(cost, hp, attack, defense, ward, keys)| ShopOptionData {
                            cost,
                            hp,
                            attack,
                            defense,
                            ward,
                            keys: keys.into_boxed_slice(),
                        })
                        .collect::<Vec<_>>()
                        .into_boxed_slice();
                    ShopData {
                        currency: ShopCurrency::from_u8(currency),
                        pricing,
                        counter_id,
                        remote,
                        options,
                    }
                })
                .collect::<Vec<_>>()
                .into_boxed_slice();

            let growth_box = growth.into_boxed_slice();
            let event_group_box = event_group.into_boxed_slice();
            let cell_to_group_box = cell_to_group.into_boxed_slice();
            let adj_origins_box: Box<[Box<[(usize, u32)]>]> = adj_origins
                .into_iter()
                .map(|v| v.into_boxed_slice())
                .collect::<Vec<_>>()
                .into_boxed_slice();
            let mg_specs: Vec<(EnemyData, Vec<u8>)> = monster_group_specs
                .into_iter()
                .map(|(e, b)| (enemy_from_tuple(e), b))
                .collect();

            let mt_conv: Vec<(EnemyData, Vec<u8>, u32, i64, Vec<i64>, bool)> = r2_monsters_goal
                .0
                .into_iter()
                .map(|(et, mb, tc, fl, rl, hm)| (enemy_from_tuple(et), mb, tc, fl, rl, hm))
                .collect();
            let muts_conv: PyEnemyMutationsList = r2_monsters_goal
                .6
                .into_iter()
                .map(|(tidx, muts)| {
                    (
                        tidx,
                        muts.into_iter()
                            .map(|(trig, et)| (trig, enemy_from_tuple(et)))
                            .collect(),
                    )
                })
                .collect();
            let r2_mg = (
                mt_conv,
                r2_monsters_goal.1,
                r2_monsters_goal.2,
                r2_monsters_goal.3,
                r2_monsters_goal.4,
                r2_monsters_goal.5,
                muts_conv,
            );

            let r3_core = (
                r3_stage.0,
                r3_stage.1,
                r3_stage.2,
                r3_stage.3,
                r3_stage.4,
                r3_stage.5,
                r3_stage.6,
                r3_stage.7,
                r3_stage.8,
                r3_stage.9,
                r3_stage.11,
            );

            let max_bits = num_events.max(num_groups).max(1);
            let diff = Difficulty::from_u8(difficulty_code);

            macro_rules! mk {
                ($bt:ty) => {
                    build_core::<$bt>(
                        num_events,
                        num_groups,
                        num_keys,
                        num_counters,
                        num_equip_slots,
                        event_bytes,
                        group_bytes,
                        diff,
                        use_ward,
                        zero_keys_on_exit,
                        is_symmetric,
                        has_complex_blocked,
                        boss_index,
                        exit_cell,
                        events,
                        &prereq_pairs,
                        growth_box,
                        shops,
                        &shop_unlock_bytes,
                        &required_bytes,
                        &sentries_bytes,
                        &edges_bytes,
                        &group_contact_bytes,
                        event_group_box,
                        &event_block_bytes,
                        &extra_blocked_pairs,
                        gate_grp,
                        cell_to_group_box,
                        adj_origins_box,
                        &asym_src_bytes,
                        &perm_src_bytes,
                        &asym_req_pairs,
                        &collect_skip_bytes,
                        &free_item_bytes,
                        &other_free_bytes,
                        &mg_specs,
                        &r2_scalars,
                        &r2_stats_a,
                        &r2_stats_b,
                        &r2_arrays,
                        &r2_masks_a,
                        &r2_masks_b,
                        &r2_cuts,
                        &r2_mg,
                        &r2_npv,
                        &r3_core,
                    )
                };
            }

            let engine = if max_bits <= 256 {
                TowerEngine::B256(mk!(FixedBits<4>))
            } else if max_bits <= 512 {
                TowerEngine::B512(mk!(FixedBits<8>))
            } else if max_bits <= 1024 {
                TowerEngine::B1024(mk!(FixedBits<16>))
            } else if max_bits <= 2048 {
                TowerEngine::B2048(mk!(FixedBits<32>))
            } else if max_bits <= 4096 {
                TowerEngine::B4096(mk!(FixedBits<64>))
            } else {
                TowerEngine::BDyn(mk!(DynBits))
            };

            Ok(Self { engine })
        }

        fn bit_tier(&self) -> &'static str {
            match &self.engine {
                TowerEngine::B256(_) => "B256",
                TowerEngine::B512(_) => "B512",
                TowerEngine::B1024(_) => "B1024",
                TowerEngine::B2048(_) => "B2048",
                TowerEngine::B4096(_) => "B4096",
                TowerEngine::BDyn(_) => "BDyn",
            }
        }

        fn state_size_bytes(&self) -> usize {
            match &self.engine {
                TowerEngine::B256(_) => std::mem::size_of::<StateCore<FixedBits<4>>>(),
                TowerEngine::B512(_) => std::mem::size_of::<StateCore<FixedBits<8>>>(),
                TowerEngine::B1024(_) => std::mem::size_of::<StateCore<FixedBits<16>>>(),
                TowerEngine::B2048(_) => std::mem::size_of::<StateCore<FixedBits<32>>>(),
                TowerEngine::B4096(_) => std::mem::size_of::<StateCore<FixedBits<64>>>(),
                TowerEngine::BDyn(_) => std::mem::size_of::<StateCore<DynBits>>(),
            }
        }

        #[pyo3(signature = (event_idx, attack, defense, ward, hero_hp=0, done=None))]
        fn battle_loss(
            &self,
            event_idx: usize,
            attack: i64,
            defense: i64,
            ward: i64,
            hero_hp: i64,
            done: Option<&[u8]>,
        ) -> Option<i64> {
            dispatch_engine!(self, core => {
                let done_b = done.map(|bs| BitSet::from_le_bytes(bs, core.words));
                core.battle_loss(event_idx, attack, defense, ward, hero_hp, done_b.as_ref())
            })
        }

        fn init_reach<'py>(
            &self,
            py: Python<'py>,
            done: &[u8],
            start_cell: u32,
        ) -> (
            Bound<'py, PyBytes>,
            Bound<'py, PyBytes>,
            Bound<'py, PyBytes>,
        ) {
            dispatch_engine!(self, core => {
                let done_b = BitSet::from_le_bytes(done, core.words);
                let (vis, rc, blk) = core.init_reach(&done_b, start_cell);
                (
                    PyBytes::new(py, &vis.to_le_bytes(core.group_bytes)),
                    PyBytes::new(py, &rc.to_le_bytes(core.event_bytes)),
                    PyBytes::new(py, &blk.to_le_bytes(core.group_bytes)),
                )
            })
        }

        #[allow(clippy::too_many_arguments)]
        fn step_reach_inc<'py>(
            &self,
            py: Python<'py>,
            done_next: &[u8],
            start_next_cell: u32,
            vis: &[u8],
            raw_contacts: &[u8],
            blocked: &[u8],
            idx: usize,
        ) -> (
            Bound<'py, PyBytes>,
            Bound<'py, PyBytes>,
            Bound<'py, PyBytes>,
        ) {
            dispatch_engine!(self, core => {
                let dn = BitSet::from_le_bytes(done_next, core.words);
                let v = BitSet::from_le_bytes(vis, core.words);
                let rc = BitSet::from_le_bytes(raw_contacts, core.words);
                let blk = BitSet::from_le_bytes(blocked, core.words);
                let (nv, nrc, nblk) = core.step_reach_inc(&dn, start_next_cell, &v, &rc, &blk, idx);
                (
                    PyBytes::new(py, &nv.to_le_bytes(core.group_bytes)),
                    PyBytes::new(py, &nrc.to_le_bytes(core.event_bytes)),
                    PyBytes::new(py, &nblk.to_le_bytes(core.group_bytes)),
                )
            })
        }

        #[allow(clippy::too_many_arguments)]
        fn resolve<'py>(
            &self,
            py: Python<'py>,
            at_cell: u32,
            hp: i64,
            attack: i64,
            defense: i64,
            ward: i64,
            xp: i64,
            rank: u32,
            keys: Vec<i32>,
            done: &[u8],
            gold: i64,
            shop_counts: Vec<u32>,
            lp: i64,
            equips: Vec<(i64, i64, i64)>,
            tools: Vec<i32>,
            index: usize,
            origin_cell: u32,
        ) -> Option<PyStateTuple<'py>> {
            dispatch_engine!(self, core => {
                let st = make_state(core, at_cell, hp, attack, defense, ward, xp, rank, &keys, done, gold, &shop_counts, lp, &equips, &tools);
                core.resolve(&st, index, origin_cell).map(|ns| state_to_py(py, core, &ns))
            })
        }

        #[allow(clippy::too_many_arguments)]
        fn resolve_shop<'py>(
            &self,
            py: Python<'py>,
            at_cell: u32,
            hp: i64,
            attack: i64,
            defense: i64,
            ward: i64,
            xp: i64,
            rank: u32,
            keys: Vec<i32>,
            done: &[u8],
            gold: i64,
            shop_counts: Vec<u32>,
            lp: i64,
            equips: Vec<(i64, i64, i64)>,
            tools: Vec<i32>,
            shop_idx: usize,
            option_idx: usize,
            origin_cell: u32,
        ) -> Option<PyStateTuple<'py>> {
            dispatch_engine!(self, core => {
                let st = make_state(core, at_cell, hp, attack, defense, ward, xp, rank, &keys, done, gold, &shop_counts, lp, &equips, &tools);
                core.resolve_shop(&st, shop_idx, option_idx, origin_cell).map(|ns| state_to_py(py, core, &ns))
            })
        }

        #[allow(clippy::too_many_arguments)]
        #[pyo3(signature = (
            at_cell, hp, attack, defense, ward, xp, rank, keys, done, gold, shop_counts, lp, equips, tools,
            vis, raw_contacts, blocked, allowed_mask=None
        ))]
        fn collect_free<'py>(
            &self,
            py: Python<'py>,
            at_cell: u32,
            hp: i64,
            attack: i64,
            defense: i64,
            ward: i64,
            xp: i64,
            rank: u32,
            keys: Vec<i32>,
            done: &[u8],
            gold: i64,
            shop_counts: Vec<u32>,
            lp: i64,
            equips: Vec<(i64, i64, i64)>,
            tools: Vec<i32>,
            vis: &[u8],
            raw_contacts: &[u8],
            blocked: &[u8],
            allowed_mask: Option<&[u8]>,
        ) -> (
            PyStateTuple<'py>,
            Bound<'py, PyBytes>,
            Bound<'py, PyBytes>,
            Bound<'py, PyBytes>,
            Vec<u32>,
        ) {
            dispatch_engine!(self, core => {
                let st = make_state(core, at_cell, hp, attack, defense, ward, xp, rank, &keys, done, gold, &shop_counts, lp, &equips, &tools);
                let v = BitSet::from_le_bytes(vis, core.words);
                let rc = BitSet::from_le_bytes(raw_contacts, core.words);
                let blk = BitSet::from_le_bytes(blocked, core.words);
                let allowed_b = allowed_mask.map(|b| BitSet::from_le_bytes(b, core.words));
                let (ns, nv, nrc, nblk, taken) = core.collect_free(st, v, rc, blk, allowed_b.as_ref(), false);
                (
                    state_to_py(py, core, &ns),
                    PyBytes::new(py, &nv.to_le_bytes(core.group_bytes)),
                    PyBytes::new(py, &nrc.to_le_bytes(core.event_bytes)),
                    PyBytes::new(py, &nblk.to_le_bytes(core.group_bytes)),
                    taken,
                )
            })
        }

        #[allow(clippy::too_many_arguments)]
        fn eval_heuristic(
            &self,
            at_cell: u32,
            hp: i64,
            attack: i64,
            defense: i64,
            ward: i64,
            xp: i64,
            rank: u32,
            keys: Vec<i32>,
            done: &[u8],
            gold: i64,
            shop_counts: Vec<u32>,
            lp: i64,
            equips: Vec<(i64, i64, i64)>,
            tools: Vec<i32>,
            spares: Option<Vec<i32>>,
            heur_spec: PyHeurSpecTuple,
        ) -> f64 {
            let hs = parse_heur_spec(heur_spec);
            dispatch_engine!(self, core => {
                let st = make_state(core, at_cell, hp, attack, defense, ward, xp, rank, &keys, done, gold, &shop_counts, lp, &equips, &tools);
                let mut rt = HeuristicRuntime::from_spec(core, &hs);
                let sp_arr = spares.map(|sv| KeyArray::from_slice(&sv, core.num_keys));
                rt.score(core, &st, sp_arr.as_ref())
            })
        }

        #[allow(clippy::too_many_arguments)]
        #[pyo3(signature = (
            at_cell, hp, attack, defense, ward, xp, rank, keys, done, gold, shop_counts, lp, equips, tools,
            opts, masks, heur_spec, extra_starts=Vec::new(), stage_opts=None
        ))]
        fn bucketed_beam_search(
            &self,
            py: Python<'_>,
            at_cell: u32,
            hp: i64,
            attack: i64,
            defense: i64,
            ward: i64,
            xp: i64,
            rank: u32,
            keys: Vec<i32>,
            done: &[u8],
            gold: i64,
            shop_counts: Vec<u32>,
            lp: i64,
            equips: Vec<(i64, i64, i64)>,
            tools: Vec<i32>,
            opts: PySearchOptsTuple,
            masks: PySearchMasksTuple,
            heur_spec: PyHeurSpecTuple,
            extra_starts: Vec<PyRawStartTuple>,
            stage_opts: Option<PyStageSearchOpts>,
        ) -> PySearchReturn {
            let hs = parse_heur_spec(heur_spec);
            let (
                width,
                extra_doors,
                enable_macros,
                stop_on_first,
                lazy_hp,
                hp_buy_mode,
                goal_progress_bonus,
                hp_bound_gt,
                deadline_secs,
                macro_cap_frac_override,
                diversity_mode,
                score_mode,
            ) = opts;
            let allow_hp_buys = (hp_buy_mode & 1) != 0;
            let defer_hp_buys = (hp_buy_mode & 2) != 0;
            let (adm_b, edm_b, aem_b, td_b, tc_b, uhp_b) = masks;
            let (
                min_total_keys,
                shop_bucketing,
                want_anchors,
                treq_b,
                tany_b,
                rvis_b,
            ) = stage_opts.unwrap_or((0, false, false, None, None, None));

            macro_rules! run_tier {
                ($core:expr) => {{
                    let st = make_state($core, at_cell, hp, attack, defense, ward, xp, rank, &keys, done, gold, &shop_counts, lp, &equips, &tools);
                    let extra_sts: Vec<StateCore<_>> = extra_starts
                        .iter()
                        .map(|((eac, ehp, eatk, edef, ewd, exp, erk, ekeys, edone), (egold, esc, elp, eeq, etools))| {
                            make_state($core, *eac, *ehp, *eatk, *edef, *ewd, *exp, *erk, ekeys, edone, *egold, esc, *elp, eeq, etools)
                        })
                        .collect();
                    let cfg = SearchConfig {
                        width,
                        allowed_door_mask: BitSet::from_le_bytes(&adm_b, $core.words),
                        extra_door_mask: BitSet::from_le_bytes(&edm_b, $core.words),
                        extra_doors,
                        allowed_event_mask: aem_b.map(|b| BitSet::from_le_bytes(&b, $core.words)),
                        target_done: td_b.map(|b| BitSet::from_le_bytes(&b, $core.words)),
                        target_comp: tc_b.map(|b| BitSet::from_le_bytes(&b, $core.words)),
                        enable_macros,
                        stop_on_first,
                        lazy_hp,
                        allow_hp_buys,
                        goal_progress_bonus,
                        hp_bound_gt,
                        deadline_secs,
                        macro_cap_frac_override,
                        diversity_mode,
                        score_mode,
                        defer_hp_buys,
                        target_req_mask: treq_b.map(|b| BitSet::from_le_bytes(&b, $core.words)),
                        target_any_mask: tany_b.map(|b| BitSet::from_le_bytes(&b, $core.words)),
                        require_vis_mask: rvis_b.map(|b| BitSet::from_le_bytes(&b, $core.words)),
                        min_total_keys,
                        shop_bucketing,
                        want_anchors,
                        heur_spec: hs,
                    };
                    let uhp = BitSet::from_le_bytes(&uhp_b, $core.words);
                    let res = py.detach(|| bucketed_beam_search_multi($core, st, &extra_sts, &uhp, &cfg));
                    let (ds, dbe, dbd, dpg) = encode_diag(&res.diag);
                    (
                        (
                            res.sol_seed_idx,
                            res.sol_actions,
                            res.sol_hp,
                            res.near_seed_idx,
                            res.near_actions,
                            res.near_hp,
                        ),
                        (res.extra_solutions, res.anchors, res.expanded),
                        (ds, dbe, dbd, dpg),
                    )
                }};
            }

            match &self.engine {
                TowerEngine::B256(core) => run_tier!(core),
                TowerEngine::B512(core) => run_tier!(core),
                TowerEngine::B1024(core) => run_tier!(core),
                TowerEngine::B2048(core) => run_tier!(core),
                TowerEngine::B4096(core) => run_tier!(core),
                TowerEngine::BDyn(core) => run_tier!(core),
            }
        }

        #[allow(clippy::too_many_arguments)]
        fn bench_trajectory(
            &self,
            py: Python<'_>,
            at_cell: u32,
            hp: i64,
            attack: i64,
            defense: i64,
            ward: i64,
            xp: i64,
            rank: u32,
            keys: Vec<i32>,
            done: &[u8],
            gold: i64,
            shop_counts: Vec<u32>,
            lp: i64,
            equips: Vec<(i64, i64, i64)>,
            tools: Vec<i32>,
            actions: Vec<(u8, u32, u32, u32)>,
            iterations: u32,
        ) -> PyResult<(f64, u64, u64)> {
            if iterations == 0 {
                return Err(PyValueError::new_err("iterations must be positive"));
            }
            Ok(match &self.engine {
                TowerEngine::B256(core) => {
                    let st = make_state(core, at_cell, hp, attack, defense, ward, xp, rank, &keys, done, gold, &shop_counts, lp, &equips, &tools);
                    py.detach(|| {
                        let t0 = Instant::now();
                        let (ops, csum) = core.bench_trajectory(&st, &actions, iterations);
                        (t0.elapsed().as_secs_f64(), ops, csum)
                    })
                }
                TowerEngine::B512(core) => {
                    let st = make_state(core, at_cell, hp, attack, defense, ward, xp, rank, &keys, done, gold, &shop_counts, lp, &equips, &tools);
                    py.detach(|| {
                        let t0 = Instant::now();
                        let (ops, csum) = core.bench_trajectory(&st, &actions, iterations);
                        (t0.elapsed().as_secs_f64(), ops, csum)
                    })
                }
                TowerEngine::B1024(core) => {
                    let st = make_state(core, at_cell, hp, attack, defense, ward, xp, rank, &keys, done, gold, &shop_counts, lp, &equips, &tools);
                    py.detach(|| {
                        let t0 = Instant::now();
                        let (ops, csum) = core.bench_trajectory(&st, &actions, iterations);
                        (t0.elapsed().as_secs_f64(), ops, csum)
                    })
                }
                TowerEngine::B2048(core) => {
                    let st = make_state(core, at_cell, hp, attack, defense, ward, xp, rank, &keys, done, gold, &shop_counts, lp, &equips, &tools);
                    py.detach(|| {
                        let t0 = Instant::now();
                        let (ops, csum) = core.bench_trajectory(&st, &actions, iterations);
                        (t0.elapsed().as_secs_f64(), ops, csum)
                    })
                }
                TowerEngine::B4096(core) => {
                    let st = make_state(core, at_cell, hp, attack, defense, ward, xp, rank, &keys, done, gold, &shop_counts, lp, &equips, &tools);
                    py.detach(|| {
                        let t0 = Instant::now();
                        let (ops, csum) = core.bench_trajectory(&st, &actions, iterations);
                        (t0.elapsed().as_secs_f64(), ops, csum)
                    })
                }
                TowerEngine::BDyn(core) => {
                    let st = make_state(core, at_cell, hp, attack, defense, ward, xp, rank, &keys, done, gold, &shop_counts, lp, &equips, &tools);
                    py.detach(|| {
                        let t0 = Instant::now();
                        let (ops, csum) = core.bench_trajectory(&st, &actions, iterations);
                        (t0.elapsed().as_secs_f64(), ops, csum)
                    })
                }
            })
        }
    }

    #[pyfunction]
    #[pyo3(signature = (enemy, attack, defense, ward, use_ward, difficulty_code, hero_hp=0))]
    fn battle_loss_direct(
        enemy: PyEnemyTuple,
        attack: i64,
        defense: i64,
        ward: i64,
        use_ward: bool,
        difficulty_code: u8,
        hero_hp: i64,
    ) -> Option<i128> {
        let ed = enemy_from_tuple(enemy);
        combat::battle_loss_enemy_i128(
            &ed,
            attack,
            defense,
            ward,
            use_ward,
            Difficulty::from_u8(difficulty_code),
            hero_hp,
        )
    }

    #[pymodule]
    fn _rust_core(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_class::<PyRustTowerCore>()?;
        m.add_function(wrap_pyfunction!(battle_loss_direct, m)?)?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::bitset::{BitSet, DynBits, FixedBits};
    use super::combat::battle_loss_enemy;
    use super::model::{
        ChunkSumTable, Difficulty, EnemyData, MagicKind, ShopCountArray, ShopCurrency, ShopData,
        ShopOptionData, ShopPricing,
    };
    use super::search::TraceNode;

    #[test]
    fn test_bitset_tiers_cross_boundaries() {
        for &bit in &[0usize, 63, 64, 65, 255, 256, 511, 512, 1023, 1024, 2047] {
            let mut f = FixedBits::<32>::zero(32);
            f.set(bit);
            assert!(f.test(bit));
            assert_eq!(f.count_ones(), 1);
            let bytes = f.to_le_bytes(256);
            let f2 = FixedBits::<32>::from_le_bytes(&bytes, 32);
            assert_eq!(f, f2);
            let mut copy = f2;
            assert_eq!(copy.pop_lsb(), Some(bit));
            assert!(copy.is_zero());
        }

        let words = 2500usize.div_ceil(64);
        let mut d = DynBits::zero(words);
        d.set(2499);
        d.set(64);
        assert_eq!(d.count_ones(), 2);
        assert_eq!(d.pop_lsb(), Some(64));
        assert_eq!(d.pop_lsb(), Some(2499));
        assert!(d.is_zero());
    }

    #[test]
    fn test_battle_loss_python_div_euclid_semantics() {
        let e0 = EnemyData {
            hp: 0,
            attack: 100,
            defense: 0,
            xp: 0,
            first: 0,
            magic: MagicKind::None,
            hits: 1,
            solid_gap: 0,
            gold: 0,
            has_extra: false,
            break_armor: 0.0,
            counter_ratio: 0.0,
            counter_mode: 0,
            purge_ratio: 0.0,
            fixed_dmg: 0,
            vampire_ratio: 0.0,
            vampire_add: false,
        };
        assert_eq!(
            battle_loss_enemy(&e0, 10, 0, 0, true, Difficulty::Hard, 0),
            Some(0)
        );

        let e_big = EnemyData {
            hp: 1_000_000_000_000,
            attack: 1_000_000_000,
            defense: 0,
            xp: 0,
            first: 1,
            magic: MagicKind::None,
            hits: 10,
            solid_gap: 0,
            gold: 0,
            has_extra: false,
            break_armor: 0.0,
            counter_ratio: 0.0,
            counter_mode: 0,
            purge_ratio: 0.0,
            fixed_dmg: 0,
            vampire_ratio: 0.0,
            vampire_add: false,
        };
        let loss = battle_loss_enemy(&e_big, 1_000_000_000, 100, 50, true, Difficulty::Hard, 0);
        assert!(loss.is_some());
    }

    #[test]
    fn test_quadratic_shop_pricing() {
        let sh = ShopData {
            currency: ShopCurrency::Gold,
            pricing: ShopPricing::Quadratic(20, 20),
            counter_id: 0,
            remote: false,
            options: Box::new([ShopOptionData {
                cost: None,
                hp: 100,
                attack: 0,
                defense: 0,
                ward: 0,
                keys: Box::new([]),
            }]),
        };
        let mut sc = ShopCountArray::from_slice(&[0], 1);
        assert_eq!(sh.price(0, &sc), 20);
        sc.inc(0, 1);
        assert_eq!(sh.price(0, &sc), 40);
        sc.inc(0, 1);
        assert_eq!(sh.price(0, &sc), 80);

        // H8-3: Square shop pricing overflow must clamp to i64::MAX instead of wrapping negative.
        let sh_big = ShopData {
            currency: ShopCurrency::Gold,
            pricing: ShopPricing::Square(3_000_000_000_000_000_000),
            counter_id: 0,
            remote: false,
            options: Box::new([ShopOptionData {
                cost: None,
                hp: 100,
                attack: 0,
                defense: 0,
                ward: 0,
                keys: Box::new([]),
            }]),
        };
        let mut sc_big = ShopCountArray::from_slice(&[0], 1);
        assert_eq!(sh_big.price_i128(0, &sc_big), 3_000_000_000_000_000_000i128);
        sc_big.inc(0, 1);
        assert_eq!(sh_big.price_i128(0, &sc_big), 12_000_000_000_000_000_000i128);
        assert_eq!(sh_big.price(0, &sc_big), i64::MAX);
    }

    #[test]
    fn test_chunk_sum_table_and_trace_node() {
        let vals = vec![10, 20, 0, 5, 0, 0, 0, 0, 100, 300];
        let tbl = ChunkSumTable::from_values(&vals);
        assert_eq!(tbl.total, 435);
        let mut done = FixedBits::<4>::zero(4);
        assert_eq!(tbl.remaining(&done), 435);
        done.set(0);
        done.set(9);
        assert_eq!(tbl.remaining(&done), 125);
        let mut extra = FixedBits::<4>::zero(4);
        extra.set(1);
        assert_eq!(tbl.remaining_or(&done, &extra), 105);

        let mut traces = vec![TraceNode::root()];
        traces.push(TraceNode::event(0, 12));
        traces.push(TraceNode::shop(1, 2, 3));
        traces.push(TraceNode::event(2, 44));
        let path = TraceNode::decode_path(&traces, 3);
        assert_eq!(path, vec![(0, 12, 0), (1, 2, 3), (0, 44, 0)]);
    }
}

pub mod bitset;
pub mod collect;
pub mod combat;
pub mod model;
pub mod reach;

#[cfg(feature = "python")]
mod py_bridge {
    use crate::bitset::{BitSet, DynBits, FixedBits};
    use crate::combat;
    use crate::model::{
        Difficulty, EnemyData, EventKindData, KeyArray, MagicKind, ShopCountArray, ShopCurrency,
        ShopData, ShopOptionData, ShopPricing, StateCore, TowerCore, TowerEngine,
    };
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
    );
    type PyStateTuple<'py> = (PyStateCoreTuple<'py>, PyStateExtTuple);

    type PyEnemyBase = (i64, i64, i64, i64, i64, u8, f64, i64, i64, i64);
    type PyEnemyExtra = (bool, f64, f64, u8, f64, i64);
    type PyEnemyTuple = (PyEnemyBase, PyEnemyExtra);

    // (kind_code, enemy, da, dd, dw, val, slot, key_pairs)
    type PyEventTuple = (
        u8,
        Option<PyEnemyTuple>,
        i64,
        i64,
        i64,
        i64,
        u16,
        Vec<(u16, i32)>,
    );

    // (cost, hp, attack, defense, ward, keys)
    type PyShopOptTuple = (Option<i64>, i64, i64, i64, i64, Vec<(u16, i32)>);
    // (currency, pricing_kind, p1, p2, counter_id, remote, options)
    type PyShopTuple = (u8, u8, i64, i64, i32, bool, Vec<PyShopOptTuple>);

    fn enemy_from_tuple(t: PyEnemyTuple) -> EnemyData {
        let (
            (hp, attack, defense, xp, first, magic_kind, magic_ratio, hits, solid_gap, gold),
            (has_extra, break_armor, counter_ratio, counter_mode, purge_ratio, fixed_dmg),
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
        }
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
    ) -> TowerCore<B> {
        let words = num_events.max(num_groups).max(1).div_ceil(64);
        let mut event_prereqs = vec![None; num_events].into_boxed_slice();
        for (idx, bs) in prereq_pairs {
            event_prereqs[*idx] = Some(B::from_le_bytes(bs, words));
        }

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

        TowerCore {
            num_events,
            num_groups,
            words,
            num_keys,
            num_counters,
            num_equip_slots,
            event_bytes,
            group_bytes,
            difficulty,
            use_ward,
            zero_keys_on_exit,
            is_symmetric,
            has_complex_blocked,
            boss_index,
            exit_cell,
            events,
            event_prereqs,
            growth,
            shops,
            required: B::from_le_bytes(required_bytes, words),
            sentries: B::from_le_bytes(sentries_bytes, words),
            edges,
            group_contact_mask,
            event_group,
            event_block_bit,
            single_blockers,
            extra_blocked,
            gate_grp,
            cell_to_group,
            adj_origins,
            asym_src_mask: B::from_le_bytes(asym_src_bytes, words),
            perm_src_mask: B::from_le_bytes(perm_src_bytes, words),
            asym_reqs,
            collect_skip_mask: B::from_le_bytes(collect_skip_bytes, words),
            free_item_mask: B::from_le_bytes(free_item_bytes, words),
            other_free_mask: B::from_le_bytes(other_free_bytes, words),
            monster_groups,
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
        ) -> PyResult<Self> {
            let events: Box<[EventKindData]> = event_specs
                .into_iter()
                .map(|(kind_code, enemy_opt, da, dd, dw, val, slot, key_pairs)| {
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
                        _ => EventKindData::Other,
                    }
                })
                .collect::<Vec<_>>()
                .into_boxed_slice();

            let shops: Box<[ShopData]> = shop_specs
                .into_iter()
                .map(
                    |(currency, pricing_kind, p1, p2, counter_id, remote, opts)| {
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
                    },
                )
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
                TowerEngine::BDyn(_) => "BDyn",
            }
        }

        fn state_size_bytes(&self) -> usize {
            match &self.engine {
                TowerEngine::B256(_) => std::mem::size_of::<StateCore<FixedBits<4>>>(),
                TowerEngine::B512(_) => std::mem::size_of::<StateCore<FixedBits<8>>>(),
                TowerEngine::B1024(_) => std::mem::size_of::<StateCore<FixedBits<16>>>(),
                TowerEngine::B2048(_) => std::mem::size_of::<StateCore<FixedBits<32>>>(),
                TowerEngine::BDyn(_) => std::mem::size_of::<StateCore<DynBits>>(),
            }
        }

        fn battle_loss(
            &self,
            event_idx: usize,
            attack: i64,
            defense: i64,
            ward: i64,
        ) -> Option<i64> {
            dispatch_engine!(self, core => core.battle_loss(event_idx, attack, defense, ward))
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
            index: usize,
            origin_cell: u32,
        ) -> Option<PyStateTuple<'py>> {
            dispatch_engine!(self, core => {
                let st = make_state(core, at_cell, hp, attack, defense, ward, xp, rank, &keys, done, gold, &shop_counts, lp, &equips);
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
            shop_idx: usize,
            option_idx: usize,
            origin_cell: u32,
        ) -> Option<PyStateTuple<'py>> {
            dispatch_engine!(self, core => {
                let st = make_state(core, at_cell, hp, attack, defense, ward, xp, rank, &keys, done, gold, &shop_counts, lp, &equips);
                core.resolve_shop(&st, shop_idx, option_idx, origin_cell).map(|ns| state_to_py(py, core, &ns))
            })
        }

        #[allow(clippy::too_many_arguments)]
        #[pyo3(signature = (
            at_cell, hp, attack, defense, ward, xp, rank, keys, done, gold, shop_counts, lp, equips,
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
                let st = make_state(core, at_cell, hp, attack, defense, ward, xp, rank, &keys, done, gold, &shop_counts, lp, &equips);
                let v = BitSet::from_le_bytes(vis, core.words);
                let rc = BitSet::from_le_bytes(raw_contacts, core.words);
                let blk = BitSet::from_le_bytes(blocked, core.words);
                let allowed_b = allowed_mask.map(|b| BitSet::from_le_bytes(b, core.words));
                let (ns, nv, nrc, nblk, taken) = core.collect_free(st, v, rc, blk, allowed_b.as_ref());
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
            actions: Vec<(u8, u32, u32, u32)>,
            iterations: u32,
        ) -> PyResult<(f64, u64, u64)> {
            if iterations == 0 {
                return Err(PyValueError::new_err("iterations must be positive"));
            }
            Ok(match &self.engine {
                TowerEngine::B256(core) => {
                    let st = make_state(core, at_cell, hp, attack, defense, ward, xp, rank, &keys, done, gold, &shop_counts, lp, &equips);
                    py.detach(|| {
                        let t0 = Instant::now();
                        let (ops, csum) = core.bench_trajectory(&st, &actions, iterations);
                        (t0.elapsed().as_secs_f64(), ops, csum)
                    })
                }
                TowerEngine::B512(core) => {
                    let st = make_state(core, at_cell, hp, attack, defense, ward, xp, rank, &keys, done, gold, &shop_counts, lp, &equips);
                    py.detach(|| {
                        let t0 = Instant::now();
                        let (ops, csum) = core.bench_trajectory(&st, &actions, iterations);
                        (t0.elapsed().as_secs_f64(), ops, csum)
                    })
                }
                TowerEngine::B1024(core) => {
                    let st = make_state(core, at_cell, hp, attack, defense, ward, xp, rank, &keys, done, gold, &shop_counts, lp, &equips);
                    py.detach(|| {
                        let t0 = Instant::now();
                        let (ops, csum) = core.bench_trajectory(&st, &actions, iterations);
                        (t0.elapsed().as_secs_f64(), ops, csum)
                    })
                }
                TowerEngine::B2048(core) => {
                    let st = make_state(core, at_cell, hp, attack, defense, ward, xp, rank, &keys, done, gold, &shop_counts, lp, &equips);
                    py.detach(|| {
                        let t0 = Instant::now();
                        let (ops, csum) = core.bench_trajectory(&st, &actions, iterations);
                        (t0.elapsed().as_secs_f64(), ops, csum)
                    })
                }
                TowerEngine::BDyn(core) => {
                    let st = make_state(core, at_cell, hp, attack, defense, ward, xp, rank, &keys, done, gold, &shop_counts, lp, &equips);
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
    fn battle_loss_direct(
        enemy: PyEnemyTuple,
        attack: i64,
        defense: i64,
        ward: i64,
        use_ward: bool,
        difficulty_code: u8,
    ) -> Option<i64> {
        let ed = enemy_from_tuple(enemy);
        combat::battle_loss_enemy(
            &ed,
            attack,
            defense,
            ward,
            use_ward,
            Difficulty::from_u8(difficulty_code),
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
        Difficulty, EnemyData, MagicKind, ShopCountArray, ShopCurrency, ShopData, ShopOptionData,
        ShopPricing,
    };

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
        };
        assert_eq!(
            battle_loss_enemy(&e0, 10, 0, 0, true, Difficulty::Hard),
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
        };
        let loss = battle_loss_enemy(&e_big, 1_000_000_000, 100, 50, true, Difficulty::Hard);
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
    }
}

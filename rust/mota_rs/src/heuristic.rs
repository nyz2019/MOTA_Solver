use crate::bitset::BitSet;
use crate::model::{
    EnemyData, KeyArray, MagicKind, ShopCountArray, ShopCurrency, ShopPricing, StateCore, TowerCore,
};
use rustc_hash::FxHashMap;

#[derive(Clone, Debug)]
pub enum HeuristicSpec {
    Dynamic {
        gamma: f64,
        key_scale: f64,
        dyn_sort: bool,
        opt_door_penalty: Option<Vec<f64>>,
        gold_discount: f64,
        atk_pref: f64,
    },
    ShopExchange {
        atk_mult: f64,
        def_mult: f64,
        key_cost_scale: f64,
        gold_mult: f64,
    },
    ShopExchangeHorizon {
        atk_mult: f64,
        def_mult: f64,
        key_cost_scale: f64,
        gold_mult: f64,
    },
    ShopExchangeConcave {
        atk_mult: f64,
        def_mult: f64,
        key_cost_scale: f64,
        gold_mult: f64,
        horizon_decay: bool,
        concave_beta: f64,
        concave_ratio: f64,
    },
    ShopExchangeMarginal {
        atk_mult: f64,
        def_mult: f64,
        key_cost_scale: f64,
        gold_mult: f64,
        horizon_decay: bool,
        concave_beta: f64,
        concave_ratio: f64,
    },
    SmoothStat {
        atk_mult: f64,
        def_mult: f64,
        ward_mult: f64,
        key_weight: f64,
    },
    MaxAdExchange {
        atk_bias: f64,
        key_val_scale: f64,
        hp_frac: f64,
        cash_discount: f64,
    },
    StageLocalShop {
        atk_w: f64,
        def_w: f64,
        gold_rate: f64,
        xp_rate: f64,
        def_overflow_damp: bool,
        params: Vec<f64>,
    },
    HpOnly,
}

#[inline]
pub fn eval_blend_loss(
    enemy: &EnemyData,
    ea: f64,
    ed: f64,
    ew: f64,
    use_ward: bool,
    easy: bool,
    diff_scale: f64,
) -> f64 {
    let eval_int = |a: i64, d: i64, w: i64| -> i128 {
        let eff_w = if use_ward { w } else { 0 };
        let w_eval: i128 = if easy {
            (eff_w as i128) + (eff_w as i128).div_euclid(2)
        } else {
            eff_w as i128
        };
        let mut strike = a - enemy.defense;
        let breakable = strike > 0;
        let hero_turns: i128;
        let hits_taken: i128;
        if breakable {
            if enemy.solid_gap > 0 && strike > enemy.solid_gap {
                strike = enemy.solid_gap;
            }
            if easy {
                strike = ((strike as f64) * 1.12) as i64;
            }
            hero_turns = (enemy.hp as i128 - 1).div_euclid(strike as i128) + 1;
            hits_taken = hero_turns - 1 + enemy.first as i128;
        } else {
            hero_turns = enemy.hp as i128;
            hits_taken = enemy.hp as i128 - 1 + enemy.first as i128;
        }
        let def_eff: i128 = match enemy.magic {
            MagicKind::Full => 0,
            MagicKind::None => d as i128,
            MagicKind::Ratio(r) => (d as i128) - (((d as f64) * r) as i128),
        };
        let mut counter_atk: i128 = 0;
        let mut extra_dmg: i128 = 0;
        if enemy.has_extra {
            if enemy.counter_ratio != 0.0 && enemy.counter_mode == 2 {
                counter_atk = ((a as f64) * enemy.counter_ratio) as i128;
            }
            let counter_flat: i128 =
                if enemy.counter_ratio != 0.0 && (enemy.counter_mode == 1 || enemy.counter_mode == 3)
                {
                    ((a as f64) * enemy.counter_ratio) as i128
                } else {
                    0
                };
            let counter_turns = if enemy.counter_mode == 3 {
                hero_turns
            } else {
                hits_taken + 1
            };
            let break_dmg = if enemy.break_armor != 0.0 {
                ((d as f64) * enemy.break_armor) as i128
            } else {
                0
            };
            let purge_dmg = if enemy.purge_ratio != 0.0 && w_eval > 0 {
                ((w_eval as f64) * enemy.purge_ratio) as i128
            } else {
                0
            };
            extra_dmg = break_dmg + purge_dmg + counter_flat * counter_turns;
        }
        let ret = (enemy.attack as i128 + counter_atk - def_eff).max(0);
        let mut loss = (hits_taken * (enemy.hits as i128) * ret + extra_dmg - w_eval).max(0);
        if diff_scale != 1.0 {
            loss = ((loss as f64) * diff_scale) as i128;
        }
        if breakable {
            loss
        } else {
            loss + 40 * (1 - strike as i128)
        }
    };

    let ia = ea as i64;
    let id_ = ed as i64;
    let iw = ew as i64;
    let l0 = eval_int(ia, id_, iw);
    let ca = if ea > ia as f64 { ia + 1 } else { ia };
    let cd = if ed > id_ as f64 { id_ + 1 } else { id_ };
    let cw = if ew > iw as f64 { iw + 1 } else { iw };
    if ca == ia && cd == id_ && cw == iw {
        return l0 as f64;
    }
    let l1 = eval_int(ca, cd, cw);
    if l1 == l0 {
        return l0 as f64;
    }
    let mut parts = 0i32;
    let mut fsum = 0.0f64;
    if ca != ia {
        parts += 1;
        fsum += ea - ia as f64;
    }
    if cd != id_ {
        parts += 1;
        fsum += ed - id_ as f64;
    }
    if cw != iw {
        parts += 1;
        fsum += ew - iw as f64;
    }
    l0 as f64 + (fsum / parts as f64) * ((l1 - l0) as f64)
}

#[derive(Clone, Debug)]
pub struct SmoothStatRuntime {
    pub aw: f64,
    pub dw: f64,
    pub ww: f64,
    pub avg_ad: f64,
    pub key_weight: f64,
    pub use_ward: bool,
}

impl SmoothStatRuntime {
    pub fn new<B: BitSet>(
        core: &TowerCore<B>,
        atk_mult: f64,
        def_mult: f64,
        ward_mult: f64,
        key_weight: f64,
    ) -> Self {
        let (fa, fd, fw) = core.final_stats;
        let ia = core.init_attack;
        let id_ = core.init_defense;
        let use_ward = core.use_ward;
        let iw = if use_ward { core.init_ward } else { 0 };
        let easy = core.difficulty as u8 == 2;
        let diff_scale = match core.difficulty as u8 {
            1 => 0.96,
            2 => 0.90,
            _ => 1.0,
        };

        let mut aw = 0.0f64;
        let mut dw = 0.0f64;
        let mut ww = 0.0f64;

        for mt in core.monster_types.iter() {
            let cnt = mt.total_count as f64;
            let m_def = mt.enemy.defense as f64;
            let ea = ((ia as f64) + 0.55 * ((fa - ia) as f64))
                .max(m_def + (3.0f64).max(0.45 * ((fa - mt.enemy.defense).max(1) as f64)));
            let ed = (id_ as f64) + 0.55 * ((fd - id_) as f64);
            let ew = if use_ward {
                (iw as f64) + 0.55 * ((fw - iw) as f64)
            } else {
                0.0
            };
            let l0 = eval_blend_loss(&mt.enemy, ea, ed, ew, use_ward, easy, diff_scale);
            if l0 <= 0.0 {
                continue;
            }
            let mut da = (l0 - eval_blend_loss(&mt.enemy, ea + 1.0, ed, ew, use_ward, easy, diff_scale)).max(0.0);
            let dd = (l0 - eval_blend_loss(&mt.enemy, ea, ed + 1.0, ew, use_ward, easy, diff_scale)).max(0.0);
            if dd > 0.0 {
                da = da.min(2.5 * dd);
            }
            aw += cnt * da;
            dw += cnt * dd;
            if use_ward {
                ww += cnt * (l0 - eval_blend_loss(&mt.enemy, ea, ed, ew + 1.0, use_ward, easy, diff_scale)).max(0.0);
            }
        }

        if let Some(bval) = core.boss_eval_enemy() {
            let ea = (fa as f64).max(bval.defense as f64 + 2.0);
            let bw = if use_ward { fw as f64 } else { 0.0 };
            let l0 = eval_blend_loss(bval, ea, fd as f64, bw, use_ward, easy, diff_scale);
            let mut da = (l0 - eval_blend_loss(bval, ea + 1.0, fd as f64, bw, use_ward, easy, diff_scale)).max(0.0);
            let dd = (l0 - eval_blend_loss(bval, ea, fd as f64 + 1.0, bw, use_ward, easy, diff_scale)).max(0.0);
            if dd > 0.0 {
                da = da.min(2.5 * dd);
            }
            aw += da;
            dw += dd;
            if use_ward {
                ww += l0 - eval_blend_loss(bval, ea, fd as f64, bw + 1.0, use_ward, easy, diff_scale);
            }
        }

        aw = aw * 0.30 * atk_mult;
        dw = dw * 0.30 * def_mult;
        ww = if ww < 0.0 {
            ww * ward_mult
        } else {
            ww * 0.30 * ward_mult
        };
        let avg_ad = 0.5 * (aw + dw);
        if avg_ad > 0.0 {
            aw = 0.5 * aw + 0.5 * avg_ad * atk_mult;
            dw = 0.5 * dw + 0.5 * avg_ad * def_mult;
        }
        Self {
            aw,
            dw,
            ww,
            avg_ad,
            key_weight,
            use_ward,
        }
    }

    #[inline]
    pub fn score<B: BitSet>(&self, core: &TowerCore<B>, state: &StateCore<B>) -> f64 {
        let mut rem_p = core.rem_potions(&state.done);
        if let Some(ref ever_c) = core.group_ever_contacts {
            let g = core.cell_to_group[state.at_cell as usize];
            if g >= 0 && (g as usize) < ever_c.len() {
                rem_p -= core.hp_sum.remaining_or(&state.done, &ever_c[g as usize]);
            }
        }
        let mut val = state.hp as f64
            + rem_p as f64
            + self.aw * state.attack as f64
            + self.dw * state.defense as f64;
        if self.use_ward {
            val += self.ww * state.ward as f64;
        }
        if self.key_weight > 0.0 && self.avg_ad > 0.0 {
            for c in 0..core.num_keys {
                let cnt = state.keys.get(c);
                if cnt > 0 {
                    let rem_doors = core.doors_by_color[c].count_and_not(&state.done) as i32;
                    if rem_doors > 0 {
                        val += self.key_weight * self.avg_ad * (cnt.min(rem_doors) as f64);
                    }
                }
            }
        }
        val
    }
}

#[derive(Clone, Debug)]
struct EscGroup {
    currency: ShopCurrency,
    base_rate: f64,
    opts: Vec<(usize, usize, i64)>, // (shop_idx, opt_idx, hp_gain)
}

#[derive(Clone, Debug)]
pub struct ShopExchangeRuntime {
    attack_weight: f64,
    defense_weight: f64,
    ward_weight: f64,
    gold_rate: f64,
    xp_rate: f64,
    lp_rate: f64,
    kw: Box<[f64]>,
    key_cost_scale: f64,
    esc_items: Vec<EscGroup>,
    horizon_decay: bool,
    concave_beta: f64,
    concave_ratio: f64,
    guard_boss_idx: Option<usize>,
    marginal_brake: bool,
    atk_unit: f64,
    def_unit: f64,
    mb_scales: Vec<(usize, f64)>,
}

impl ShopExchangeRuntime {
    pub fn new<B: BitSet>(
        core: &TowerCore<B>,
        atk_mult: f64,
        def_mult: f64,
        key_cost_scale: f64,
        gold_mult: f64,
    ) -> Self {
        Self::new_with_options(core, atk_mult, def_mult, key_cost_scale, gold_mult, false, 0.0, 0.0)
    }

    pub fn new_with_horizon<B: BitSet>(
        core: &TowerCore<B>,
        atk_mult: f64,
        def_mult: f64,
        key_cost_scale: f64,
        gold_mult: f64,
        horizon_decay: bool,
    ) -> Self {
        Self::new_with_options(
            core,
            atk_mult,
            def_mult,
            key_cost_scale,
            gold_mult,
            horizon_decay,
            0.0,
            0.0,
        )
    }

    #[allow(clippy::too_many_arguments)]
    pub fn new_with_options<B: BitSet>(
        core: &TowerCore<B>,
        atk_mult: f64,
        def_mult: f64,
        key_cost_scale: f64,
        gold_mult: f64,
        horizon_decay: bool,
        concave_beta: f64,
        concave_ratio: f64,
    ) -> Self {
        Self::new_full(
            core,
            atk_mult,
            def_mult,
            key_cost_scale,
            gold_mult,
            horizon_decay,
            concave_beta,
            concave_ratio,
            false,
        )
    }

    #[allow(clippy::too_many_arguments)]
    pub fn new_full<B: BitSet>(
        core: &TowerCore<B>,
        atk_mult: f64,
        def_mult: f64,
        key_cost_scale: f64,
        gold_mult: f64,
        horizon_decay: bool,
        concave_beta: f64,
        concave_ratio: f64,
        marginal_brake: bool,
    ) -> Self {
        let mut hp_rates = [core.best_hp_per_gold, core.best_hp_per_xp, core.best_hp_per_lp];
        let counts = ShopCountArray::from_slice(&core.init_shop_counts, core.num_counters);
        let mut atk_rates = Vec::new();
        let mut def_rates = Vec::new();
        let mut ward_rates = Vec::new();
        let mut kw = vec![50.0f64; core.num_keys];

        for sh in core.shops.iter() {
            let hp_rate = hp_rates[sh.currency as usize];
            if hp_rate <= 0.0 {
                continue;
            }
            for (oi, opt) in sh.options.iter().enumerate() {
                let price = sh.price(oi, &counts);
                if price <= 0 {
                    continue;
                }
                let net_hp_cost = (hp_rate * price as f64 - opt.hp as f64).max(1.0);
                if opt.attack > 0 {
                    atk_rates.push(net_hp_cost / opt.attack as f64);
                }
                if opt.defense > 0 {
                    def_rates.push(net_hp_cost / opt.defense as f64);
                }
                if opt.ward > 0 {
                    ward_rates.push(net_hp_cost / opt.ward as f64);
                }
                if key_cost_scale > 0.0 {
                    for &(kc, kg) in opt.keys.iter() {
                        let kcu = kc as usize;
                        if kcu < core.num_keys && kg > 0 {
                            let cand = key_cost_scale * hp_rate * price as f64 / kg as f64;
                            if cand > kw[kcu] {
                                kw[kcu] = cand;
                            }
                        }
                    }
                }
            }
        }

        let mut atk_unit = atk_rates.iter().copied().fold(f64::INFINITY, f64::min);
        if !atk_unit.is_finite() {
            atk_unit = 10.0;
        }
        let mut def_unit = def_rates.iter().copied().fold(f64::INFINITY, f64::min);
        if !def_unit.is_finite() {
            def_unit = 10.0;
        }
        let mut ward_unit = ward_rates.iter().copied().fold(f64::INFINITY, f64::min);
        if !ward_unit.is_finite() {
            ward_unit = 10.0;
        }

        if hp_rates.iter().any(|&r| r > 0.0) {
            for c_idx in 0..3 {
                let has_pure_hp_opt = core.shops.iter().any(|sh| {
                    sh.currency as usize == c_idx
                        && sh.options.iter().any(|opt| {
                            opt.hp > 0
                                && opt.attack == 0
                                && opt.defense == 0
                                && opt.ward == 0
                                && opt.keys.is_empty()
                        })
                });
                if hp_rates[c_idx] > 0.0 && has_pure_hp_opt {
                    continue;
                }
                let mut best_implied = 0.0f64;
                for sh in core.shops.iter() {
                    if sh.currency as usize != c_idx {
                        continue;
                    }
                    for (oi, opt) in sh.options.iter().enumerate() {
                        if !opt.keys.is_empty() {
                            continue;
                        }
                        let price = sh.price(oi, &counts);
                        if price <= 0 {
                            continue;
                        }
                        let val = opt.hp as f64
                            + opt.attack as f64 * (atk_mult * atk_unit)
                            + opt.defense as f64 * (def_mult * def_unit)
                            + opt.ward as f64 * (0.5 * ward_unit);
                        best_implied = best_implied.max(val / price as f64);
                    }
                }
                if best_implied > 0.0 {
                    hp_rates[c_idx] = hp_rates[c_idx].max(best_implied * 0.95);
                }
            }
        } else if key_cost_scale > 0.0 {
            let mut min_key_price = [None::<f64>; 3];
            let mut min_color_price = vec![None::<(f64, usize)>; core.num_keys];
            for sh in core.shops.iter() {
                let ci = sh.currency as usize;
                for (oi, opt) in sh.options.iter().enumerate() {
                    if opt.keys.is_empty() {
                        continue;
                    }
                    let price = sh.price(oi, &counts);
                    if price <= 0 {
                        continue;
                    }
                    for &(kc, kg) in opt.keys.iter() {
                        let kcu = kc as usize;
                        if kcu < core.num_keys && kg > 0 {
                            let unit = price as f64 / kg as f64;
                            if min_key_price[ci].map_or(true, |cur| unit < cur) {
                                min_key_price[ci] = Some(unit);
                            }
                            if min_color_price[kcu].map_or(true, |(cur, _)| unit < cur) {
                                min_color_price[kcu] = Some((unit, ci));
                            }
                        }
                    }
                }
            }
            if min_key_price.iter().any(|x| x.is_some()) {
                for ci in 0..3 {
                    if let Some(mp) = min_key_price[ci] {
                        hp_rates[ci] = 30.0 / mp;
                    }
                }
                for kcu in 0..core.num_keys {
                    if let Some((unit, ci)) = min_color_price[kcu] {
                        kw[kcu] = key_cost_scale * hp_rates[ci] * unit;
                    }
                }
                if atk_rates.is_empty() {
                    atk_unit = 15.0;
                }
                if def_rates.is_empty() {
                    def_unit = 15.0;
                }
            }
        }

        if key_cost_scale > 1.0 && hp_rates.iter().any(|&r| r > 0.0) {
            if !core.unbuyable_scarce_keys.is_empty() {
                let stat_anchor = atk_unit.max(def_unit);
                for &c in core.unbuyable_scarce_keys.iter() {
                    if c < core.num_keys {
                        let dc = core.doors_by_color[c].count_ones() as f64;
                        let ac = (core.init_keys[c] as i64 + core.key_sums[c].total).max(1) as f64;
                        let scarcity = (dc / ac).min(3.0);
                        kw[c] = kw[c].max(key_cost_scale * stat_anchor * scarcity);
                    }
                }
            }
        }

        let mut esc_by_cur: [Vec<(usize, usize, i64)>; 3] = [Vec::new(), Vec::new(), Vec::new()];
        for (si, sh) in core.shops.iter().enumerate() {
            let ci = sh.currency as usize;
            if hp_rates[ci] <= 0.0 || sh.counter_id < 0 {
                continue;
            }
            let step = match sh.pricing {
                ShopPricing::Linear(_, s) | ShopPricing::Quadratic(_, s) | ShopPricing::Square(s) => s,
                ShopPricing::Fixed => 0,
            };
            if step <= 0 {
                continue;
            }
            for (oi, opt) in sh.options.iter().enumerate() {
                if opt.cost.is_none()
                    && opt.hp > 0
                    && opt.attack == 0
                    && opt.defense == 0
                    && opt.ward == 0
                    && opt.keys.is_empty()
                {
                    esc_by_cur[ci].push((si, oi, opt.hp));
                }
            }
        }
        let mut esc_items = Vec::new();
        for ci in 0..3 {
            if !esc_by_cur[ci].is_empty() {
                esc_items.push(EscGroup {
                    currency: ShopCurrency::from_u8(ci as u8),
                    base_rate: hp_rates[ci],
                    opts: std::mem::take(&mut esc_by_cur[ci]),
                });
            }
        }

        let guard_boss_idx = if core.boss_is_monster {
            core.boss_index
        } else if horizon_decay && concave_beta > 0.0 && concave_ratio > 0.0 {
            let mut best_guard: Option<(i64, i64, i64, usize)> = None;
            let mut mm = core.mandatory_monsters.clone();
            while let Some(idx) = mm.pop_lsb() {
                if let crate::model::EventKindData::Monster(ref e) = core.events[idx] {
                    let key = (e.defense, e.attack, e.hp, idx);
                    if best_guard.map_or(true, |cur| key > cur) {
                        best_guard = Some(key);
                    }
                }
            }
            best_guard.map(|(_, _, _, idx)| idx)
        } else {
            None
        };

        let mut mb_scales = Vec::new();
        if marginal_brake {
            for (ei, ev) in core.events.iter().enumerate() {
                if let crate::model::EventKindData::Scale { hp_n, hp_d, .. } = ev {
                    if *hp_d > 0 && *hp_n > *hp_d {
                        mb_scales.push((ei, *hp_n as f64 / *hp_d as f64));
                    }
                }
            }
        }

        Self {
            attack_weight: atk_mult * atk_unit,
            defense_weight: def_mult * def_unit,
            ward_weight: 0.5 * ward_unit,
            gold_rate: hp_rates[0] * gold_mult,
            xp_rate: hp_rates[1],
            lp_rate: hp_rates[2],
            kw: kw.into_boxed_slice(),
            key_cost_scale,
            esc_items,
            horizon_decay,
            concave_beta: concave_beta.clamp(0.0, 1.0),
            concave_ratio: concave_ratio.max(0.0),
            guard_boss_idx,
            marginal_brake,
            atk_unit,
            def_unit,
            mb_scales,
        }
    }

    #[inline]
    pub fn score<B: BitSet>(&self, core: &TowerCore<B>, state: &StateCore<B>) -> f64 {
        let mut key_score = 0.0f64;
        if self.key_cost_scale > 0.0 {
            for c in 0..core.num_keys {
                key_score += state.keys.get(c) as f64 * self.kw[c];
            }
        } else {
            let sum_k: i64 = (0..core.num_keys).map(|c| state.keys.get(c) as i64).sum();
            key_score = 50.0 * sum_k as f64;
        }
        let (mut eff_atk_w, mut eff_def_w, boss_pen) = if self.horizon_decay && core.total_work > 0 {
            let tw = core.total_work as f64;
            let dw = (core.work_mask.count_and(&state.done) as usize).min(core.total_work) as f64;
            let rem_frac = (tw - dw) / tw;
            if rem_frac < 0.35 {
                let t = (0.35 - rem_frac) / 0.35;
                let decay = 1.0 - 0.85 * t;
                let mut bpen = 0.0f64;
                if let Some(b_idx) = self.guard_boss_idx {
                    if !state.done.test(b_idx) {
                        let raw_pen = match core.battle_loss(
                            b_idx,
                            state.attack,
                            state.defense,
                            state.ward,
                            state.hp,
                            Some(&state.done),
                        ) {
                            Some(bl) => (bl.min(150_000).max(0)) as f64,
                            None => {
                                let b_def = core
                                    .effective_enemy(b_idx, &state.done)
                                    .map_or(0, |e| e.defense);
                                150_000.0 + ((b_def + 1 - state.attack).max(0) as f64) * 500.0
                            }
                        };
                        bpen = (t * t) * raw_pen;
                    }
                }
                (self.attack_weight * decay, self.defense_weight * decay, bpen)
            } else {
                (self.attack_weight, self.defense_weight, 0.0)
            }
        } else {
            (self.attack_weight, self.defense_weight, 0.0)
        };
        if self.marginal_brake {
            let mut rem_hp_mult = 1.0f64;
            for &(si, sm) in &self.mb_scales {
                if !state.done.test(si) {
                    rem_hp_mult *= sm;
                }
            }
            if rem_hp_mult > 8.0 {
                rem_hp_mult = 8.0;
            }
            let ref_hp = state.hp.max(1000);
            let mut marg_atk = 0.0f64;
            let mut marg_def = 0.0f64;
            let mut rem_weight = 0.0f64;
            let mut unbreak_cnt: u32 = 0;
            for mt in core.monster_types.iter() {
                let done_c = mt.mask.count_and(&state.done);
                let rem_c = mt.total_count.saturating_sub(done_c);
                if rem_c == 0 {
                    continue;
                }
                let w = if mt.has_mandatory { 1.0 } else { 0.35 };
                let eff_w = w * rem_c as f64;
                rem_weight += eff_w;
                let bl0 = crate::combat::battle_loss_enemy(
                    &mt.enemy,
                    state.attack,
                    state.defense,
                    state.ward,
                    core.use_ward,
                    core.difficulty,
                    ref_hp,
                );
                match bl0 {
                    None => {
                        unbreak_cnt += rem_c;
                        marg_atk += eff_w * (self.atk_unit * rem_hp_mult * 1.5);
                    }
                    Some(l0) if l0 > 0 => {
                        if let Some(la) = crate::combat::battle_loss_enemy(
                            &mt.enemy,
                            state.attack + 1,
                            state.defense,
                            state.ward,
                            core.use_ward,
                            core.difficulty,
                            ref_hp,
                        ) {
                            if la < l0 {
                                marg_atk += eff_w * (l0 - la) as f64;
                            }
                        }
                        if let Some(ld) = crate::combat::battle_loss_enemy(
                            &mt.enemy,
                            state.attack,
                            state.defense + 1,
                            state.ward,
                            core.use_ward,
                            core.difficulty,
                            ref_hp,
                        ) {
                            if ld < l0 {
                                marg_def += eff_w * (l0 - ld) as f64;
                            }
                        }
                    }
                    _ => {}
                }
            }
            if rem_weight == 0.0 {
                eff_atk_w = 0.0;
                eff_def_w = 0.0;
            } else {
                let atk_thresh = (self.atk_unit * rem_hp_mult).max(1.0);
                let def_thresh = (self.def_unit * rem_hp_mult).max(1.0);
                let mut atk_dyn = (marg_atk / atk_thresh).clamp(0.12, 1.35);
                if unbreak_cnt > 0 && atk_dyn < 1.0 {
                    atk_dyn = 1.0;
                }
                let def_dyn = (marg_def / def_thresh).clamp(0.08, 1.35);
                eff_atk_w *= atk_dyn;
                eff_def_w *= def_dyn;
            }
        }
        let stat_score = if self.concave_beta > 0.0 && self.concave_ratio > 0.0 {
            let a = (state.attack as f64).max(1.0);
            let d = (state.defense as f64).max(1.0);
            let r = self.concave_ratio;
            let one_p_r = 1.0 + r;
            let g_ad = (one_p_r * one_p_r * a * d) / (a + r * r * d);
            let lin_ad = state.attack as f64 * eff_atk_w + state.defense as f64 * eff_def_w;
            let avg_w = 0.5 * (eff_atk_w + eff_def_w);
            (1.0 - self.concave_beta) * lin_ad + self.concave_beta * avg_w * g_ad
        } else {
            state.attack as f64 * eff_atk_w + state.defense as f64 * eff_def_w
        };
        let mut score = state.hp as f64
            + state.gold as f64 * self.gold_rate
            + state.lp as f64 * self.lp_rate
            + state.xp as f64 * self.xp_rate
            + stat_score
            + state.ward as f64 * self.ward_weight
            + key_score;
        if boss_pen > 0.0 {
            score -= boss_pen;
        }

        if !self.esc_items.is_empty() {
            for grp in &self.esc_items {
                let bal = core.shop_balance(state, grp.currency);
                if bal <= 0 {
                    continue;
                }
                let mut live_rate = 0.0f64;
                for &(si, oi, hp_gain) in &grp.opts {
                    let sh = &core.shops[si];
                    if (sh.counter_id as usize) < core.num_counters {
                        let p = sh.price(oi, &state.shop_counts);
                        if p > 0 {
                            let r = hp_gain as f64 / p as f64;
                            if r > live_rate {
                                live_rate = r;
                            }
                        }
                    }
                }
                if live_rate > 0.0 && live_rate < grp.base_rate {
                    score += bal as f64 * (live_rate - grp.base_rate);
                }
            }
        }
        score
    }
}

#[derive(Clone, Debug)]
pub struct DynamicHeuristicRuntime {
    pub gamma: f64,
    pub key_scale: f64,
    pub dyn_sort: bool,
    pub opt_door_penalty: Option<Vec<f64>>,
    pub gold_discount: f64,
    pub atk_pref: f64,
    pub use_ward: bool,
    pub easy: bool,
    pub diff_scale: f64,
    pub inv_sqrt: [f64; 256],
    pub shop_mt_eff: Vec<f64>,
    pub shop_boss_eff: f64,
    pub mand_mts: Vec<usize>,
    pub req_m_total: u32,
    shop_reach_cache: FxHashMap<(i64, i64, i64), (Vec<(f64, f64, f64, f64)>, Option<(f64, f64, f64, f64)>)>,
    reach_stat_cache: FxHashMap<(i64, i64, i64), (Vec<f64>, f64, f64)>,
}

impl DynamicHeuristicRuntime {
    pub fn new<B: BitSet>(
        core: &TowerCore<B>,
        gamma: f64,
        key_scale: f64,
        dyn_sort: bool,
        opt_door_penalty: Option<Vec<f64>>,
        gold_discount: f64,
        atk_pref: f64,
    ) -> Self {
        let mut inv_sqrt = [0.0f64; 256];
        for k in 1..256 {
            inv_sqrt[k] = 1.0 / (k as f64).sqrt();
        }
        let diff_code = core.difficulty as u8;
        let diff_scale = match diff_code {
            1 => 0.96,
            2 => 0.90,
            _ => 1.0,
        };
        let easy = diff_code == 2;

        let mut shop_mt_eff = Vec::new();
        let mut shop_boss_eff = 0.0;
        let mut mand_mts = Vec::new();
        let req_m_total = core.req_monster_total.max(1);

        if core.has_shops {
            let total_m: u32 = core.monster_types.iter().map(|mt| mt.total_count).sum::<u32>().max(1);
            let mut seen = 0u32;
            for mt in core.monster_types.iter() {
                let cnt = mt.total_count;
                let avg_pos = (seen as f64 + 0.5 * (cnt + 1) as f64) / (total_m + 1) as f64;
                seen += cnt;
                shop_mt_eff.push(if gamma == 1.0 { avg_pos } else { avg_pos.powf(gamma) });
            }
            shop_boss_eff = if gamma == 1.0 { 0.90 } else { 0.90f64.powf(gamma) };
        } else {
            for (idx, mt) in core.monster_types.iter().enumerate() {
                if mt.has_mandatory {
                    mand_mts.push(idx);
                }
            }
        }

        Self {
            gamma,
            key_scale,
            dyn_sort,
            opt_door_penalty,
            gold_discount,
            atk_pref,
            use_ward: core.use_ward,
            easy,
            diff_scale,
            inv_sqrt,
            shop_mt_eff,
            shop_boss_eff,
            mand_mts,
            req_m_total,
            shop_reach_cache: FxHashMap::default(),
            reach_stat_cache: FxHashMap::default(),
        }
    }

    pub fn clone_empty_cache(&self) -> Self {
        Self {
            gamma: self.gamma,
            key_scale: self.key_scale,
            dyn_sort: self.dyn_sort,
            opt_door_penalty: self.opt_door_penalty.clone(),
            gold_discount: self.gold_discount,
            atk_pref: self.atk_pref,
            use_ward: self.use_ward,
            easy: self.easy,
            diff_scale: self.diff_scale,
            inv_sqrt: self.inv_sqrt,
            shop_mt_eff: self.shop_mt_eff.clone(),
            shop_boss_eff: self.shop_boss_eff,
            mand_mts: self.mand_mts.clone(),
            req_m_total: self.req_m_total,
            shop_reach_cache: FxHashMap::default(),
            reach_stat_cache: FxHashMap::default(),
        }
    }

    #[inline]
    fn fast_blend_loss(&self, enemy: &EnemyData, ea: f64, ed: f64, ew: f64) -> f64 {
        eval_blend_loss(enemy, ea, ed, ew, self.use_ward, self.easy, self.diff_scale)
    }

    fn get_shop_reach_table<B: BitSet>(
        &mut self,
        core: &TowerCore<B>,
        sa: i64,
        sd: i64,
        sw: i64,
    ) -> &(Vec<(f64, f64, f64, f64)>, Option<(f64, f64, f64, f64)>) {
        let key = (sa, sd, sw);
        if !self.shop_reach_cache.contains_key(&key) {
            if self.shop_reach_cache.len() > 16384 {
                self.shop_reach_cache.clear();
            }
            let (fa, fd, fw) = core.final_stats;
            let use_ward = self.use_ward;
            let eval_at = |enemy: &EnemyData, eff: f64, a0: i64, d0: i64, w0: i64| -> f64 {
                let ea = if fa > a0 {
                    a0 as f64 + eff * (fa - a0) as f64
                } else {
                    a0 as f64
                };
                let ed = if fd > d0 {
                    d0 as f64 + eff * (fd - d0) as f64
                } else {
                    d0 as f64
                };
                let ew = if use_ward {
                    if fw > w0 {
                        w0 as f64 + eff * (fw - w0) as f64
                    } else {
                        w0 as f64
                    }
                } else {
                    0.0
                };
                eval_blend_loss(enemy, ea, ed, ew, use_ward, self.easy, self.diff_scale)
            };

            let mut mt_rows = Vec::with_capacity(core.monster_types.len());
            for (mt, &eff) in core.monster_types.iter().zip(self.shop_mt_eff.iter()) {
                let l0 = eval_at(&mt.enemy, eff, sa, sd, sw);
                let d_atk = ((l0 - eval_at(&mt.enemy, eff, sa + 2, sd, sw)) * 0.5).max(0.0);
                let d_def = ((l0 - eval_at(&mt.enemy, eff, sa, sd + 2, sw)) * 0.5).max(0.0);
                let d_ward = if use_ward {
                    ((l0 - eval_at(&mt.enemy, eff, sa, sd, sw + 4)) * 0.25).max(0.0)
                } else {
                    0.0
                };
                mt_rows.push((l0, d_atk, d_def, d_ward));
            }
            let mut boss_row = None;
            if let Some(bval) = core.boss_eval_enemy() {
                let beff = self.shop_boss_eff;
                let l0 = eval_at(bval, beff, sa, sd, sw);
                let d_atk = ((l0 - eval_at(bval, beff, sa + 2, sd, sw)) * 0.5).max(0.0);
                let d_def = ((l0 - eval_at(bval, beff, sa, sd + 2, sw)) * 0.5).max(0.0);
                let d_ward = if use_ward {
                    ((l0 - eval_at(bval, beff, sa, sd, sw + 4)) * 0.25).max(0.0)
                } else {
                    0.0
                };
                boss_row = Some((l0, d_atk, d_def, d_ward));
            }
            self.shop_reach_cache.insert(key, (mt_rows, boss_row));
        }
        self.shop_reach_cache.get(&key).unwrap()
    }

    fn currency_shadow<B: BitSet>(
        &self,
        core: &TowerCore<B>,
        s: &StateCore<B>,
        base_loss: f64,
        atk_save: f64,
        def_save: f64,
        ward_save: f64,
    ) -> f64 {
        let mut bonus = 0.0f64;
        let specs = [
            (ShopCurrency::Gold, core.has_gold_shops, core.best_hp_per_gold),
            (ShopCurrency::Xp, core.has_xp_shops, core.best_hp_per_xp),
            (ShopCurrency::Lp, core.has_lp_shops, core.best_hp_per_lp),
        ];
        for &(currency, enabled, mut hp_rate) in &specs {
            if !enabled {
                continue;
            }
            let funds = core.shop_balance(s, currency);
            if funds <= 0 {
                continue;
            }
            if currency == ShopCurrency::Lp
                && core.req_monster_mask.count_and_not(&s.done) * 4 > core.req_monster_total
            {
                hp_rate = 0.0;
            }
            let mut best_rate = 0.0f64;
            for sh in core.shops.iter() {
                if sh.currency != currency {
                    continue;
                }
                for (oi, opt) in sh.options.iter().enumerate() {
                    if !opt.keys.is_empty() {
                        continue;
                    }
                    let cost = sh.price(oi, &s.shop_counts).max(1) as f64;
                    let hp_value = if currency == ShopCurrency::Lp && hp_rate == 0.0 {
                        0.0
                    } else {
                        opt.hp as f64
                    };
                    let mut value = hp_value
                        + opt.attack as f64 * atk_save
                        + opt.defense as f64 * def_save;
                    if core.use_ward {
                        value += opt.ward as f64 * ward_save;
                    }
                    best_rate = best_rate.max(value / cost);
                }
            }
            let ffunds = funds as f64;
            let opt1 = ffunds * hp_rate * 0.98;
            let opt2 = self.gold_discount * (ffunds * best_rate).min(base_loss + ffunds * hp_rate);
            bonus += opt1.max(opt2);
        }
        bonus
    }

    fn shop_shadow_bonus<B: BitSet>(&self, core: &TowerCore<B>, s: &StateCore<B>) -> f64 {
        let sa = s.attack;
        let sd = s.defense;
        let sw = if core.use_ward { s.ward } else { 0 };
        let mut base_loss = 0.0f64;
        let mut atk_save = 0.0f64;
        let mut def_save = 0.0f64;
        let mut ward_save = 0.0f64;

        for mt in core.monster_types.iter() {
            let rcnt = core.req_monster_mask.count_and_not2(&mt.mask, &s.done);
            if rcnt == 0 {
                continue;
            }
            let w = rcnt as f64;
            let l0 = self.fast_blend_loss(&mt.enemy, sa as f64, sd as f64, sw as f64);
            base_loss += w * l0;
            let la = self.fast_blend_loss(&mt.enemy, (sa + 2) as f64, sd as f64, sw as f64);
            if l0 > la {
                atk_save += w * (l0 - la) * 0.5;
            }
            let ld = self.fast_blend_loss(&mt.enemy, sa as f64, (sd + 2) as f64, sw as f64);
            if l0 > ld {
                def_save += w * (l0 - ld) * 0.5;
            }
            if core.use_ward {
                let lw = self.fast_blend_loss(&mt.enemy, sa as f64, sd as f64, (sw + 4) as f64);
                if l0 > lw {
                    ward_save += w * (l0 - lw) * 0.25;
                }
            }
        }
        if !s.done.intersects(&core.boss_mask) {
            if let Some(bval) = core.boss_eval_enemy() {
                let l0 = self.fast_blend_loss(bval, sa as f64, sd as f64, sw as f64);
                base_loss += l0;
                let la = self.fast_blend_loss(bval, (sa + 2) as f64, sd as f64, sw as f64);
                if l0 > la {
                    atk_save += (l0 - la) * 0.5;
                }
                let ld = self.fast_blend_loss(bval, sa as f64, (sd + 2) as f64, sw as f64);
                if l0 > ld {
                    def_save += (l0 - ld) * 0.5;
                }
                if core.use_ward {
                    let lw = self.fast_blend_loss(bval, sa as f64, sd as f64, (sw + 4) as f64);
                    if l0 > lw {
                        ward_save += (l0 - lw) * 0.25;
                    }
                }
            }
        }
        let rem_cnt = core.req_monster_mask.count_and_not(&s.done);
        if rem_cnt * 2 >= core.req_monster_total.max(1) {
            atk_save *= 1.05;
        }
        self.currency_shadow(core, s, base_loss, atk_save, def_save, ward_save)
    }

    fn score_reach_goal<B: BitSet>(&mut self, core: &TowerCore<B>, s: &StateCore<B>) -> f64 {
        let sa = s.attack;
        let sd = s.defense;
        let sw = if core.use_ward { s.ward } else { 0 };

        if core.has_shops {
            let total_rem = core.req_monster_mask.count_and_not(&s.done);
            let mand_rem_cnt_non_mand = core
                .req_monster_mask
                .count_and_not2(&core.req_monster_mask, &or_masks(&core.mandatory_monsters, &s.done));
            // Compute non_mand_total accurately: (rem_m & ~mand_rem).bit_count() == ((req_monster_mask & ~mandatory_monsters) & ~done).bit_count().
            let non_mand_total = core
                .req_monster_mask
                .words()
                .iter()
                .zip(core.mandatory_monsters.words().iter())
                .zip(s.done.words().iter())
                .map(|((&rm, &mm), &dw)| (rm & !mm & !dw).count_ones())
                .sum::<u32>();
            let _ = mand_rem_cnt_non_mand;
            let non_mand_w =
                (0.25 * non_mand_total as f64).min(6.0) / (non_mand_total.max(1) as f64);

            // Populate cache and borrow safely.
            self.get_shop_reach_table(core, sa, sd, sw);
            let (mt_rows, boss_row) = self.shop_reach_cache.get(&(sa, sd, sw)).unwrap();

            let mut est_loss = 0.0f64;
            let mut atk_save = 0.0f64;
            let mut def_save = 0.0f64;
            let mut ward_save = 0.0f64;

            for (mt, &(l0, d_atk, d_def, d_ward)) in core.monster_types.iter().zip(mt_rows.iter()) {
                let rcnt = core.req_monster_mask.count_and_not2(&mt.mask, &s.done);
                if rcnt == 0 {
                    continue;
                }
                let mcnt = if mt.has_mandatory {
                    core.mandatory_monsters.count_and_not2(&mt.mask, &s.done)
                } else {
                    0
                };
                let w = mcnt as f64 + non_mand_w * ((rcnt - mcnt) as f64);
                est_loss += w * l0;
                atk_save += w * d_atk;
                def_save += w * d_def;
                if self.use_ward {
                    ward_save += w * d_ward;
                }
            }
            if !s.done.intersects(&core.boss_mask) {
                if let Some((l0, d_atk, d_def, d_ward)) = *boss_row {
                    est_loss += l0;
                    atk_save += d_atk;
                    def_save += d_def;
                    if self.use_ward {
                        ward_save += d_ward;
                    }
                }
            }

            let mut key_bonus = 0.0f64;
            if self.key_scale > 0.0 {
                let min_loss = core.min_rem_loss_state(s) as f64;
                let scale = (est_loss - min_loss).max(40.0)
                    / (core.door_mask.count_ones().max(1) as f64);
                for c in 0..core.num_keys {
                    let cnt = s.keys.get(c);
                    if cnt <= 0 {
                        continue;
                    }
                    let rem_doors = core.doors_by_color[c].count_and_not(&s.done) as i32;
                    if rem_doors == 0 {
                        continue;
                    }
                    let useful = cnt.min(rem_doors) as f64;
                    let avail = cnt as i64 + core.rem_keys(&s.done, c);
                    let scarcity = 1.0 + 0.5 * ((rem_doors as f64) / (avail.max(1) as f64)).min(2.0);
                    key_bonus += 0.5 * self.key_scale * scale * useful * scarcity;
                }
            }
            if total_rem * 2 >= core.req_monster_total.max(1) {
                atk_save *= 1.05;
            }
            let spend_bonus = self.currency_shadow(core, s, est_loss, atk_save, def_save, ward_save);
            let mut score = s.hp as f64 - est_loss + key_bonus + spend_bonus;
            if self.atk_pref != 1.0 {
                score += (self.atk_pref - 1.0)
                    * ((sa - core.init_attack) - (sd - core.init_defense)) as f64
                    * 8.0;
            }
            if let Some(pens) = &self.opt_door_penalty {
                for (c, &pen) in pens.iter().enumerate() {
                    if pen != 0.0 && c < core.opt_door_masks.len() {
                        score -= pen * core.opt_door_masks[c].count_and(&s.done) as f64;
                    }
                }
            }
            return score;
        }

        let stat_key = (sa, sd, sw);
        if !self.reach_stat_cache.contains_key(&stat_key) {
            if self.reach_stat_cache.len() >= 16384 {
                self.reach_stat_cache.clear();
            }
            let (fa, fd, fw) = core.final_stats;
            let pa = sa as f64 + 0.35 * (fa - sa) as f64;
            let pd = sd as f64 + 0.35 * (fd - sd) as f64;
            let pw = if core.use_ward {
                sw as f64 + 0.35 * (fw - sw) as f64
            } else {
                0.0
            };
            let mut mt_ests = Vec::with_capacity(core.monster_types.len());
            let mut weighted_all = 0.0f64;
            for mt in core.monster_types.iter() {
                let est_mt = 0.5 * self.fast_blend_loss(&mt.enemy, sa as f64, sd as f64, sw as f64)
                    + 0.5 * self.fast_blend_loss(&mt.enemy, pa, pd, pw);
                weighted_all += mt.total_count as f64 * est_mt;
                mt_ests.push(est_mt);
            }
            let mut boss_est = 0.0f64;
            if core.boss_is_monster {
                if let Some(bval) = core.boss_eval_enemy() {
                    boss_est = 0.5 * self.fast_blend_loss(bval, sa as f64, sd as f64, sw as f64)
                        + 0.5 * self.fast_blend_loss(bval, pa, pd, pw);
                }
            }
            let frontier_pot = 0.25 * (weighted_all / self.req_m_total as f64);
            self.reach_stat_cache
                .insert(stat_key, (mt_ests, frontier_pot, boss_est));
        }

        let (mt_ests, frontier_pot, boss_est) = self.reach_stat_cache.get(&stat_key).unwrap();
        let mut mand_loss = 0.0f64;
        if core.mandatory_monsters.intersects_not(&s.done) {
            for &mt_idx in &self.mand_mts {
                let mcnt = core
                    .mandatory_monsters
                    .count_and_not2(&core.monster_types[mt_idx].mask, &s.done);
                if mcnt > 0 {
                    mand_loss += mcnt as f64 * mt_ests[mt_idx];
                }
            }
        }
        if !s.done.intersects(&core.boss_mask) {
            mand_loss += *boss_est;
        }
        let frontier_pot = *frontier_pot;

        let mut key_bonus = 0.0f64;
        if self.key_scale > 0.0 {
            let min_loss = core.min_rem_loss_state(s) as f64;
            let scale = (mand_loss + frontier_pot - min_loss).max(40.0)
                / (core.door_mask.count_ones().max(1) as f64);
            for c in 0..core.num_keys {
                let cnt = s.keys.get(c);
                if cnt <= 0 {
                    continue;
                }
                let rem_doors = core.doors_by_color[c].count_and_not(&s.done) as i32;
                if rem_doors == 0 {
                    continue;
                }
                let useful = cnt.min(rem_doors) as f64;
                let avail = cnt as i64 + core.rem_keys(&s.done, c);
                let scarcity = 1.0 + 0.5 * ((rem_doors as f64) / (avail.max(1) as f64)).min(2.0);
                key_bonus += 0.5 * self.key_scale * scale * useful * scarcity;
            }
        }

        let mut score = s.hp as f64 - mand_loss - frontier_pot + key_bonus;
        if let Some(pens) = &self.opt_door_penalty {
            for (c, &pen) in pens.iter().enumerate() {
                if pen != 0.0 && c < core.opt_door_masks.len() {
                    score -= pen * core.opt_door_masks[c].count_and(&s.done) as f64;
                }
            }
        }
        score
    }

    pub fn score<B: BitSet>(
        &mut self,
        core: &TowerCore<B>,
        s: &StateCore<B>,
        spares_opt: Option<&KeyArray>,
    ) -> f64 {
        if s.at_cell == core.exit_cell {
            return (s.hp + 10_000_000) as f64;
        }
        let computed_spares;
        let spares = match spares_opt {
            Some(sp) => sp,
            None => match core.keys_spare(s) {
                Some(sp) => {
                    computed_spares = sp;
                    &computed_spares
                }
                None => return -1e12,
            },
        };
        if !core.is_full_clear {
            return self.score_reach_goal(core, s);
        }

        let total_rem = core.req_monster_mask.count_and_not(&s.done);
        let rem_xp = core.rem_xp(&s.done);
        let (fa, fd, fw) = core.final_stats;
        let sa = s.attack;
        let sd = s.defense;
        let sw = s.ward;
        let use_rank = core.monotone_growth && !core.growth.is_empty();
        let next_growth = core.growth.get(s.rank as usize).copied();

        let mut active: Vec<(f64, i64, usize, u32)> = Vec::with_capacity(core.monster_types.len());
        for (mt_idx, mt) in core.monster_types.iter().enumerate() {
            let cnt = core.req_monster_mask.count_and_not2(&mt.mask, &s.done);
            if cnt > 0 {
                let cur_l = if self.dyn_sort {
                    self.fast_blend_loss(&mt.enemy, sa as f64, sd as f64, sw as f64)
                } else {
                    0.0
                };
                active.push((cur_l, mt.final_loss, mt_idx, cnt));
            }
        }
        if self.dyn_sort && active.len() > 1 {
            active.sort_by(|a, b| {
                a.0.total_cmp(&b.0)
                    .then_with(|| a.1.cmp(&b.1))
                    .then_with(|| a.2.cmp(&b.2))
            });
        }

        let mut est_rem_loss = 0.0f64;
        let mut rank_up_gain = 0.0f64;
        let mut seen = 0u32;
        let denom = (total_rem + 1) as f64;
        let gamma = self.gamma;
        let mut tmp_groups = Vec::with_capacity(core.growth.len() + 1);

        for &(_, _, mt_idx, cnt) in &active {
            let mt = &core.monster_types[mt_idx];
            let avg_pos = (seen as f64 + 0.5 * (cnt + 1) as f64) / denom;
            seen += cnt;
            let eff_f = if gamma == 1.0 {
                avg_pos
            } else {
                avg_pos.powf(gamma)
            };

            if use_rank {
                core.max_rank_copies(s, rem_xp, mt.enemy.xp, cnt, &mut tmp_groups);
                for &(c_num, mr) in &tmp_groups {
                    let cap_idx = mr.saturating_sub(core.base_rank as usize);
                    let (ca, cd, cw) = core.rank_caps.get(cap_idx).copied().unwrap_or(core.final_stats);
                    let ea = (ca as f64).min(sa as f64 + eff_f * (ca - sa) as f64);
                    let ed = (cd as f64).min(sd as f64 + eff_f * (cd - sd) as f64);
                    let ew = (cw as f64).min(sw as f64 + eff_f * (cw - sw) as f64);
                    let loss_tier = self.fast_blend_loss(&mt.enemy, ea, ed, ew);
                    est_rem_loss += (c_num as f64) * loss_tier;

                    if let Some((_, ga, gd, gw)) = next_growth {
                        if mr > s.rank as usize {
                            let shift = 1.0 - eff_f;
                            let pa = (ca as f64).min(ea + shift * ga as f64);
                            let pd = (cd as f64).min(ed + shift * gd as f64);
                            let pw = (cw as f64).min(ew + shift * gw as f64);
                            let loss_rank = self.fast_blend_loss(&mt.enemy, pa, pd, pw);
                            if loss_tier > loss_rank {
                                rank_up_gain += (c_num as f64) * (loss_tier - loss_rank);
                            }
                        }
                    }
                }
            } else {
                let ea = sa as f64 + eff_f * (fa - sa) as f64;
                let ed = sd as f64 + eff_f * (fd - sd) as f64;
                let ew = sw as f64 + eff_f * (fw - sw) as f64;
                let loss_tier = self.fast_blend_loss(&mt.enemy, ea, ed, ew);
                est_rem_loss += (cnt as f64) * loss_tier;

                if let Some((_, ga, gd, gw)) = next_growth {
                    let shift = 1.0 - eff_f;
                    let pa = (fa as f64).min(ea + shift * ga as f64);
                    let pd = (fd as f64).min(ed + shift * gd as f64);
                    let pw = (fw as f64).min(ew + shift * gw as f64);
                    let loss_rank = self.fast_blend_loss(&mt.enemy, pa, pd, pw);
                    if loss_tier > loss_rank {
                        rank_up_gain += (cnt as f64) * (loss_tier - loss_rank);
                    }
                }
            }
        }

        if !s.done.intersects(&core.boss_mask) {
            est_rem_loss += core.boss_final_loss as f64;
        }

        let mut xp_bonus = 0.0f64;
        if let Some((thresh, _, _, _)) = next_growth {
            if rank_up_gain > 0.0 && thresh > 0 {
                let xp_frac = (s.xp as f64 / thresh as f64).min(1.0);
                xp_bonus = 0.7 * xp_frac * rank_up_gain;
            }
        }

        let mut key_bonus = 0.0f64;
        if self.key_scale > 0.0 {
            let min_loss = core.min_rem_loss_state(s) as f64;
            let excess = (est_rem_loss - min_loss).max(0.0);
            let avg_excess = excess / (total_rem.max(1) as f64);
            if avg_excess > 0.0 {
                for c in 0..core.num_keys {
                    let sp = spares.get(c);
                    let rem_opt = core.opt_door_masks[c].count_and_not(&s.done) as i32;
                    if rem_opt == 0 || sp <= 0 {
                        continue;
                    }
                    let eff_sp = sp.min(rem_opt);
                    let inv_r = 1.0 / rem_opt as f64;
                    let mut u_sum = 0.0f64;
                    for k in 1..=eff_sp {
                        let ku = k as usize;
                        let w = if ku < self.inv_sqrt.len() {
                            self.inv_sqrt[ku]
                        } else {
                            1.0 / (k as f64).sqrt()
                        };
                        u_sum += (0.5 + (rem_opt - k) as f64 * inv_r) * w;
                    }
                    key_bonus += self.key_scale * avg_excess * u_sum;
                }

                for c in 0..core.num_keys {
                    let cnt = s.keys.get(c);
                    if cnt <= 0 {
                        continue;
                    }
                    let rem_doors = core.doors_by_color[c].count_and_not(&s.done) as i32;
                    if rem_doors == 0 {
                        continue;
                    }
                    let rem_pickups = core.rem_keys(&s.done, c);
                    let need_left = (rem_doors as i64 - rem_pickups).max(0);
                    let useful_hand = (cnt as i64).min(need_left);
                    if useful_hand > 0 {
                        key_bonus += 0.2 * self.key_scale * avg_excess * (useful_hand.min(3) as f64);
                    }
                }
            }
        }

        let mut score = s.hp as f64 + core.rem_potions(&s.done) as f64 - est_rem_loss + xp_bonus + key_bonus;
        if core.has_shops && core.has_shop_funds(s) {
            score += self.shop_shadow_bonus(core, s);
        }
        if let Some(pens) = &self.opt_door_penalty {
            for (c, &pen) in pens.iter().enumerate() {
                if pen != 0.0 && c < core.opt_door_masks.len() {
                    score -= pen * core.opt_door_masks[c].count_and(&s.done) as f64;
                }
            }
        }
        score
    }
}

#[inline]
fn or_masks<B: BitSet>(a: &B, b: &B) -> B {
    let mut out = a.clone();
    out.or_assign(b);
    out
}

#[derive(Clone, Debug)]
pub struct MaxAdExchangeRuntime {
    pub atk_bias: f64,
    pub hp_weight: f64,
    pub eff_ad_rate: [f64; 3],
    pub key_ad_val: Vec<f64>,
    pub key_buy_ad_val: Vec<f64>,
    pub boss_atk_target: i64,
    pub boss_def_target: i64,
}

impl MaxAdExchangeRuntime {
    pub fn new<B: BitSet>(
        core: &TowerCore<B>,
        atk_bias: f64,
        key_val_scale: f64,
        hp_frac: f64,
        cash_discount: f64,
    ) -> Self {
        let init_counts = ShopCountArray::from_slice(&core.init_shop_counts, core.num_counters);
        let mut best_ad_rate = [0.0f64; 3];
        for sh in core.shops.iter() {
            let ci = sh.currency as usize;
            for (oi, opt) in sh.options.iter().enumerate() {
                if !opt.keys.is_empty() {
                    continue;
                }
                let cost = sh.price(oi, &init_counts);
                let ad = opt.attack + opt.defense;
                if cost > 0 && ad > 0 {
                    let rate = ad as f64 / cost as f64;
                    if rate > best_ad_rate[ci] {
                        best_ad_rate[ci] = rate;
                    }
                }
            }
        }
        let best_hp_rate = [core.best_hp_per_gold, core.best_hp_per_xp, core.best_hp_per_lp];
        let mut hp_to_ad = (0..3)
            .filter(|&ci| best_hp_rate[ci] > 0.0 && best_ad_rate[ci] > 0.0)
            .map(|ci| best_ad_rate[ci] / best_hp_rate[ci])
            .fold(0.0f64, f64::max);
        if hp_to_ad <= 0.0 {
            hp_to_ad = 0.001;
        }
        let hp_weight = hp_frac * hp_to_ad;
        let disc = if cash_discount > 0.0 { cash_discount } else { 1.0 };

        let mut key_ad_val = vec![1.0f64; core.num_keys];
        let mut key_buy_ad_val = vec![0.0f64; core.num_keys];
        for (c, (val_slot, buy_slot)) in key_ad_val
            .iter_mut()
            .zip(key_buy_ad_val.iter_mut())
            .enumerate()
        {
            let mut best_sell = 0.0f64;
            let mut best_buy = f64::INFINITY;
            for sh in core.shops.iter() {
                let ci = sh.currency as usize;
                let rate = best_ad_rate[ci];
                for (oi, opt) in sh.options.iter().enumerate() {
                    if opt.keys.len() != 1 || opt.keys[0].0 as usize != c {
                        continue;
                    }
                    let q = opt.keys[0].1;
                    let cost = sh.price(oi, &init_counts);
                    if cost < 0 && q < 0 {
                        let v = ((-cost) as f64 / (-q) as f64) * rate;
                        if v > best_sell {
                            best_sell = v;
                        }
                    } else if cost > 0 && q > 0 {
                        let v = (cost as f64 / q as f64) * rate;
                        if v < best_buy {
                            best_buy = v;
                        }
                    }
                }
            }
            let base = if best_sell > 0.0 {
                best_sell
            } else if best_buy.is_finite() {
                best_buy
            } else {
                1.0
            };
            *val_slot = base * key_val_scale;
            if best_buy.is_finite() {
                *buy_slot = best_buy * 1.04;
            }
        }
        let eff_ad_rate = [
            best_ad_rate[0] * disc,
            best_ad_rate[1] * disc,
            best_ad_rate[2] * disc,
        ];
        let (boss_atk_target, boss_def_target) = if core.boss_final_loss > 0 {
            if let Some(bval) = core.boss_eval_enemy() {
                let dt = match bval.magic {
                    MagicKind::None => bval.attack,
                    MagicKind::Full | MagicKind::Ratio(_) => 0,
                };
                (bval.defense + 1, dt)
            } else {
                (0, 0)
            }
        } else {
            (0, 0)
        };
        Self {
            atk_bias,
            hp_weight,
            eff_ad_rate,
            key_ad_val,
            key_buy_ad_val,
            boss_atk_target,
            boss_def_target,
        }
    }

    #[inline]
    pub fn score<B: BitSet>(&self, core: &TowerCore<B>, state: &StateCore<B>) -> f64 {
        let leaf_hp = if !core.leaf_hp_mask.is_zero() {
            core.rem_leaf_potions(&state.done) as f64 * self.hp_weight
        } else {
            0.0
        };
        let mut s = state.attack as f64 * (1.0 + self.atk_bias)
            + state.defense as f64 * (1.0 - self.atk_bias)
            + state.gold as f64 * self.eff_ad_rate[0]
            + state.xp as f64 * self.eff_ad_rate[1]
            + state.lp as f64 * self.eff_ad_rate[2]
            + state.hp as f64 * self.hp_weight
            + leaf_hp;
        if self.boss_atk_target > 0
            && self.boss_def_target > 0
            && state.attack > self.boss_atk_target
            && state.defense < self.boss_def_target
        {
            let excess = (state.attack - self.boss_atk_target)
                .min(self.boss_def_target - state.defense);
            s -= 0.05 * excess as f64;
        }
        for (c, (&kv, &kv_buy)) in self
            .key_ad_val
            .iter()
            .zip(self.key_buy_ad_val.iter())
            .enumerate()
        {
            let have = state.keys.get(c) as i64;
            if have <= 0 {
                continue;
            }
            if !core.relaxed_keys && kv_buy > kv {
                let mut rem_mand = core.mandatory_by_color[c].count_and_not(&state.done) as i64;
                for cut_mask in core.disjoint_cuts[c].iter() {
                    if !state.done.intersects(cut_mask) {
                        rem_mand += 1;
                    }
                }
                let deficit = (rem_mand - core.rem_keys(&state.done, c)).max(0);
                let mand_held = have.min(deficit);
                let spare_held = have - mand_held;
                s += mand_held as f64 * kv_buy + spare_held as f64 * kv;
            } else {
                s += have as f64 * kv;
            }
        }
        s
    }
}

#[derive(Clone, Debug)]
pub struct StageMaskBonus {
    pub weight: f64,
    pub cap_cnt: i32,
    pub min_atk_gate: i64,
    pub early_return: bool,
    pub mask: Box<[u64]>,
}

#[derive(Clone, Debug)]
pub struct StageSubgoalRuntime {
    pub need_atk: i64,
    pub need_atk_cap_add: i64,
    pub need_atk_w: f64,
    pub need_atk_hit_bonus: f64,
    pub atk_shop_gold_need: i64,
    pub need_hp: i64,
    pub hp_shop_gold_need: i64,
    pub h1_hp_mask: Box<[u64]>,
    pub need_gold: i64,
    pub yk_shop_need_gold: i64,
    pub h1_ydoors_need: i32,
    pub anchor_yk: i32,
    pub key_trade_mask: Box<[u64]>,
    pub h1_ydoor_mask: Box<[u64]>,
    pub key_trade_color_mask: u32,
    pub forbid_shop_when_saving: bool,
    pub base_sc: Box<[u32]>,
    pub need_extra_yk: bool,
    pub min_keys: i32,
    pub req_key_doors: Box<[(usize, i32, Box<[u64]>)]>,
}

#[derive(Clone, Debug)]
pub struct StageLocalShopRuntime {
    pub atk_w: f64,
    pub def_w: f64,
    pub ward_w: f64,
    pub gold_rate: f64,
    pub xp_rate: f64,
    pub def_overflow_damp: bool,
    pub floor_w: f64,
    pub max_floor_cap: i32,
    pub tool_w: f64,
    pub inflation_penalty_w: f64,
    pub soft_buy_cap: i32,
    pub abs_buy_cap: i32,
    pub kw_scaled: Box<[f64]>,
    pub hp_mult_slots: Box<[(usize, f64)]>,
    pub infl_items: Box<[(usize, f64, f64, u32)]>,
    pub desc_floor_masks: Box<[(i32, Box<[u64]>)]>,
    pub mask_bonuses: Box<[StageMaskBonus]>,
    pub subgoal: Option<StageSubgoalRuntime>,
}

#[inline]
fn words_intersects(done_w: &[u64], mask_w: &[u64]) -> bool {
    done_w
        .iter()
        .zip(mask_w.iter())
        .any(|(&a, &b)| (a & b) != 0)
}

#[inline]
fn words_popcnt_and(done_w: &[u64], mask_w: &[u64]) -> i32 {
    done_w
        .iter()
        .zip(mask_w.iter())
        .map(|(&a, &b)| (a & b).count_ones() as i32)
        .sum()
}

fn read_u32_packed_mask(buf: &[f64], cur: &mut usize) -> Box<[u64]> {
    if *cur >= buf.len() {
        return Box::new([]);
    }
    let n_u32 = (buf[*cur] as usize).min(buf.len().saturating_sub(*cur + 1));
    *cur += 1;
    if n_u32 == 0 {
        return Box::new([]);
    }
    let n_u64 = n_u32.div_ceil(2);
    let mut out = vec![0u64; n_u64];
    for i in 0..n_u32 {
        let limb = buf[*cur + i] as u64;
        if (i & 1) == 0 {
            out[i >> 1] |= limb;
        } else {
            out[i >> 1] |= limb << 32;
        }
    }
    *cur += n_u32;
    out.into_boxed_slice()
}

impl StageLocalShopRuntime {
    pub fn new(
        atk_w: f64,
        def_w: f64,
        gold_rate: f64,
        xp_rate: f64,
        def_overflow_damp: bool,
        params: &[f64],
    ) -> Self {
        let mut cur = 0usize;
        let next_f = |buf: &[f64], c: &mut usize| -> f64 {
            if *c < buf.len() {
                let v = buf[*c];
                *c += 1;
                v
            } else {
                0.0
            }
        };
        let ward_w = next_f(params, &mut cur);
        let floor_w = next_f(params, &mut cur);
        let max_floor_cap = next_f(params, &mut cur) as i32;
        let tool_w = next_f(params, &mut cur);
        let inflation_penalty_w = next_f(params, &mut cur);
        let soft_buy_cap = next_f(params, &mut cur) as i32;
        let abs_buy_cap = next_f(params, &mut cur) as i32;

        let n_kw = next_f(params, &mut cur) as usize;
        let mut kw_scaled = Vec::with_capacity(n_kw);
        for _ in 0..n_kw {
            kw_scaled.push(next_f(params, &mut cur));
        }

        let n_hm = next_f(params, &mut cur) as usize;
        let mut hp_mult_slots = Vec::with_capacity(n_hm);
        for _ in 0..n_hm {
            let sl = next_f(params, &mut cur) as usize;
            let mr = next_f(params, &mut cur);
            hp_mult_slots.push((sl, mr));
        }

        let n_infl = next_f(params, &mut cur) as usize;
        let mut infl_items = Vec::with_capacity(n_infl);
        for _ in 0..n_infl {
            let cid = next_f(params, &mut cur) as usize;
            let ratio = next_f(params, &mut cur);
            let ref_u = next_f(params, &mut cur);
            let base_k = next_f(params, &mut cur).max(0.0) as u32;
            infl_items.push((cid, ratio, ref_u, base_k));
        }

        let n_fl = next_f(params, &mut cur) as usize;
        let mut desc_floor_masks = Vec::with_capacity(n_fl);
        for _ in 0..n_fl {
            let fl_v = next_f(params, &mut cur) as i32;
            let m = read_u32_packed_mask(params, &mut cur);
            desc_floor_masks.push((fl_v, m));
        }

        let n_mb = next_f(params, &mut cur) as usize;
        let mut mask_bonuses = Vec::with_capacity(n_mb);
        for _ in 0..n_mb {
            let weight = next_f(params, &mut cur);
            let cap_cnt = next_f(params, &mut cur) as i32;
            let min_atk_gate = next_f(params, &mut cur) as i64;
            let early_return = next_f(params, &mut cur) != 0.0;
            let mask = read_u32_packed_mask(params, &mut cur);
            mask_bonuses.push(StageMaskBonus {
                weight,
                cap_cnt,
                min_atk_gate,
                early_return,
                mask,
            });
        }

        let has_sub = next_f(params, &mut cur) as usize;
        let subgoal = if has_sub > 0 {
            let need_atk = next_f(params, &mut cur) as i64;
            let need_atk_cap_add = next_f(params, &mut cur) as i64;
            let need_atk_w = next_f(params, &mut cur);
            let need_atk_hit_bonus = next_f(params, &mut cur);
            let atk_shop_gold_need = next_f(params, &mut cur) as i64;
            let need_hp = next_f(params, &mut cur) as i64;
            let hp_shop_gold_need = next_f(params, &mut cur) as i64;
            let h1_hp_mask = read_u32_packed_mask(params, &mut cur);
            let need_gold = next_f(params, &mut cur) as i64;
            let yk_shop_need_gold = next_f(params, &mut cur) as i64;
            let h1_ydoors_need = next_f(params, &mut cur) as i32;
            let anchor_yk = next_f(params, &mut cur) as i32;
            let key_trade_mask = read_u32_packed_mask(params, &mut cur);
            let h1_ydoor_mask = read_u32_packed_mask(params, &mut cur);
            let key_trade_color_mask = next_f(params, &mut cur) as u32;
            let forbid_shop_when_saving = next_f(params, &mut cur) != 0.0;
            let n_bsc = next_f(params, &mut cur) as usize;
            let mut base_sc = Vec::with_capacity(n_bsc);
            for _ in 0..n_bsc {
                base_sc.push(next_f(params, &mut cur).max(0.0) as u32);
            }
            let need_extra_yk = next_f(params, &mut cur) != 0.0;
            let min_keys = next_f(params, &mut cur) as i32;
            let n_rkd = next_f(params, &mut cur) as usize;
            let mut req_key_doors = Vec::with_capacity(n_rkd);
            for _ in 0..n_rkd {
                let k_col = next_f(params, &mut cur) as usize;
                let d_need_cnt = next_f(params, &mut cur) as i32;
                let d_mask = read_u32_packed_mask(params, &mut cur);
                req_key_doors.push((k_col, d_need_cnt, d_mask));
            }
            Some(StageSubgoalRuntime {
                need_atk,
                need_atk_cap_add,
                need_atk_w,
                need_atk_hit_bonus,
                atk_shop_gold_need,
                need_hp,
                hp_shop_gold_need,
                h1_hp_mask,
                need_gold,
                yk_shop_need_gold,
                h1_ydoors_need,
                anchor_yk,
                key_trade_mask,
                h1_ydoor_mask,
                key_trade_color_mask,
                forbid_shop_when_saving,
                base_sc: base_sc.into_boxed_slice(),
                need_extra_yk,
                min_keys,
                req_key_doors: req_key_doors.into_boxed_slice(),
            })
        } else {
            None
        };

        Self {
            atk_w,
            def_w,
            ward_w,
            gold_rate,
            xp_rate,
            def_overflow_damp,
            floor_w,
            max_floor_cap,
            tool_w,
            inflation_penalty_w,
            soft_buy_cap,
            abs_buy_cap,
            kw_scaled: kw_scaled.into_boxed_slice(),
            hp_mult_slots: hp_mult_slots.into_boxed_slice(),
            infl_items: infl_items.into_boxed_slice(),
            desc_floor_masks: desc_floor_masks.into_boxed_slice(),
            mask_bonuses: mask_bonuses.into_boxed_slice(),
            subgoal,
        }
    }

    #[inline]
    pub fn score<B: BitSet>(&self, core: &TowerCore<B>, s: &StateCore<B>) -> f64 {
        let mut val = s.hp as f64;
        if self.abs_buy_cap == 0 && self.floor_w >= 50.0 {
            val += 0.85 * (core.hp_sum.remaining(&s.done) as f64);
        }
        let eff_def = if self.def_overflow_damp {
            let cap = s.attack + 18;
            (s.defense.min(cap) as f64) + 0.45 * ((s.defense - cap).max(0) as f64)
        } else {
            s.defense as f64
        };
        val += self.atk_w * (s.attack as f64) + self.def_w * eff_def;
        if self.ward_w != 0.0 {
            val += self.ward_w * (s.ward as f64);
        }
        if self.gold_rate > 0.0 {
            val += self.gold_rate * (s.gold as f64);
        }
        if self.xp_rate > 0.0 {
            val += self.xp_rate * (s.xp as f64);
        }
        for (k_i, &kw) in self.kw_scaled.iter().enumerate() {
            if k_i < core.num_keys {
                val += kw * (s.keys.get(k_i) as f64);
            }
        }
        let dw = s.done.words();
        if self.floor_w != 0.0 {
            let mut eff_fl = core
                .cell_floors
                .get(s.at_cell as usize)
                .copied()
                .unwrap_or(0);
            for (fl_v, fl_m) in self.desc_floor_masks.iter() {
                if *fl_v <= eff_fl {
                    break;
                }
                if words_intersects(dw, fl_m) {
                    eff_fl = *fl_v;
                    break;
                }
            }
            val += self.floor_w * (eff_fl.min(self.max_floor_cap) as f64);
        }
        if self.tool_w != 0.0 && core.num_tool_slots > 0 {
            val += self.tool_w * (s.tools.sum_positive(core.num_tool_slots) as f64);
        }
        for &(ti_m, mr_m) in self.hp_mult_slots.iter() {
            let cnt = s.tools.get(ti_m);
            if cnt > 0 {
                val += (cnt as f64) * (1.05 * (s.hp as f64) * mr_m);
            }
        }
        if !self.infl_items.is_empty()
            && (self.inflation_penalty_w > 0.0 || self.soft_buy_cap >= 0 || self.abs_buy_cap >= 0)
        {
            for &(cid, ratio, ref_unit, base_k) in self.infl_items.iter() {
                if cid < core.num_counters {
                    let k = s.shop_counts.get(cid) as i32;
                    let dk = (k - base_k as i32).max(0);
                    if dk > 0 {
                        if self.inflation_penalty_w > 0.0 {
                            let qe = (k - 3).max(0) as f64;
                            val -= self.inflation_penalty_w
                                * (ratio - 1.0)
                                * ref_unit
                                * (0.15 * (dk as f64) + 0.55 * qe * qe);
                        }
                        if self.soft_buy_cap >= 0 && dk > self.soft_buy_cap {
                            val -= 50000.0 * ((dk - self.soft_buy_cap) as f64);
                        }
                    }
                    if self.abs_buy_cap >= 0 && k > self.abs_buy_cap {
                        val -= 50000.0 * ((k - self.abs_buy_cap) as f64);
                    }
                }
            }
        }

        for mb in self.mask_bonuses.iter() {
            if mb.min_atk_gate > 0 && s.attack < mb.min_atk_gate {
                continue;
            }
            let cnt = words_popcnt_and(dw, &mb.mask);
            if cnt > 0 {
                if mb.early_return {
                    return val + mb.weight;
                }
                let eff_cnt = if mb.cap_cnt > 0 {
                    cnt.min(mb.cap_cnt)
                } else {
                    cnt
                };
                val += mb.weight * (eff_cnt as f64);
            }
        }

        if let Some(ref sg) = self.subgoal {
            if sg.need_atk > 0 {
                val += sg.need_atk_w * (s.attack.min(sg.need_atk + sg.need_atk_cap_add) as f64);
                if s.attack >= sg.need_atk {
                    val += sg.need_atk_hit_bonus
                        + if sg.atk_shop_gold_need > 0 {
                            5.0 * (sg.atk_shop_gold_need as f64)
                        } else {
                            0.0
                        };
                } else if sg.atk_shop_gold_need > 0 {
                    val += 5.0 * (s.gold.min(sg.atk_shop_gold_need) as f64);
                }
            }
            if sg.need_hp > 0 {
                if !sg.h1_hp_mask.is_empty() && words_intersects(dw, &sg.h1_hp_mask) {
                    val += 5.5 * ((sg.need_hp + 200) as f64) + 5000.0;
                } else {
                    val += 5.5 * (s.hp.min(sg.need_hp + 200) as f64);
                    if s.hp >= sg.need_hp {
                        val += 1500.0
                            + if sg.hp_shop_gold_need > 0 {
                                6.0 * (sg.hp_shop_gold_need as f64)
                            } else {
                                0.0
                            };
                    } else if sg.hp_shop_gold_need > 0 {
                        val += 6.0 * (s.gold.min(sg.hp_shop_gold_need) as f64);
                    }
                }
            }
            if sg.need_gold > 0 {
                let yk0 = if core.num_keys > 0 { s.keys.get(0) } else { 0 };
                let sat_gold = (!sg.key_trade_mask.is_empty()
                    && words_intersects(dw, &sg.key_trade_mask))
                    || (sg.yk_shop_need_gold > 0
                        && sg.h1_ydoors_need > 0
                        && (words_popcnt_and(dw, &sg.h1_ydoor_mask) + yk0)
                            >= sg.h1_ydoors_need.min(sg.anchor_yk + 1))
                    || (sg.key_trade_color_mask != 0
                        && sg.req_key_doors.iter().any(|(kc, _, dm)| {
                            ((sg.key_trade_color_mask >> (*kc as u32)) & 1) != 0
                                && ((*kc < core.num_keys && s.keys.get(*kc) > 0)
                                    || words_intersects(dw, dm))
                        }));
                if sat_gold {
                    val += 6.0 * (sg.need_gold as f64) + 2500.0;
                } else {
                    val += 6.0 * (s.gold.min(sg.need_gold) as f64);
                    if s.gold >= sg.need_gold {
                        val += 1500.0;
                    }
                    if sg.forbid_shop_when_saving && !(sg.need_atk > s.attack) {
                        let bought = sg.base_sc.iter().enumerate().any(|(i, &bk)| {
                            i < core.num_counters && s.shop_counts.get(i) > bk
                        });
                        if bought {
                            val -= 50000.0;
                        }
                    }
                }
            }
            if sg.need_extra_yk {
                let yk0 = if core.num_keys > 0 { s.keys.get(0) } else { 0 };
                let yk_prog = words_popcnt_and(dw, &sg.h1_ydoor_mask) + yk0;
                val += 2500.0 * (yk_prog.min(sg.h1_ydoors_need) as f64);
            }
            if sg.min_keys > 0 {
                let yk0 = if core.num_keys > 0 { s.keys.get(0) } else { 0 };
                val += 1800.0 * (yk0.min(sg.min_keys + 1) as f64);
            }
            for (k_col, d_need_cnt, d_mask) in sg.req_key_doors.iter() {
                let held = if *k_col < core.num_keys {
                    s.keys.get(*k_col).min(*d_need_cnt)
                } else {
                    0
                };
                let k_prog = words_popcnt_and(dw, d_mask) + held;
                if k_prog > 0 {
                    val += 1600.0 * (k_prog.min(*d_need_cnt) as f64);
                }
            }
        }
        val
    }
}

pub enum HeuristicRuntime {
    Dynamic(DynamicHeuristicRuntime),
    ShopExchange(ShopExchangeRuntime),
    SmoothStat(SmoothStatRuntime),
    MaxAdExchange(MaxAdExchangeRuntime),
    StageLocalShop(StageLocalShopRuntime),
    HpOnly,
}

impl HeuristicRuntime {
    pub fn from_spec<B: BitSet>(core: &TowerCore<B>, spec: &HeuristicSpec) -> Self {
        match spec {
            HeuristicSpec::Dynamic {
                gamma,
                key_scale,
                dyn_sort,
                opt_door_penalty,
                gold_discount,
                atk_pref,
            } => HeuristicRuntime::Dynamic(DynamicHeuristicRuntime::new(
                core,
                *gamma,
                *key_scale,
                *dyn_sort,
                opt_door_penalty.clone(),
                *gold_discount,
                *atk_pref,
            )),
            HeuristicSpec::ShopExchange {
                atk_mult,
                def_mult,
                key_cost_scale,
                gold_mult,
            } => HeuristicRuntime::ShopExchange(ShopExchangeRuntime::new(
                core,
                *atk_mult,
                *def_mult,
                *key_cost_scale,
                *gold_mult,
            )),
            HeuristicSpec::ShopExchangeHorizon {
                atk_mult,
                def_mult,
                key_cost_scale,
                gold_mult,
            } => HeuristicRuntime::ShopExchange(ShopExchangeRuntime::new_with_horizon(
                core,
                *atk_mult,
                *def_mult,
                *key_cost_scale,
                *gold_mult,
                true,
            )),
            HeuristicSpec::ShopExchangeConcave {
                atk_mult,
                def_mult,
                key_cost_scale,
                gold_mult,
                horizon_decay,
                concave_beta,
                concave_ratio,
            } => HeuristicRuntime::ShopExchange(ShopExchangeRuntime::new_with_options(
                core,
                *atk_mult,
                *def_mult,
                *key_cost_scale,
                *gold_mult,
                *horizon_decay,
                *concave_beta,
                *concave_ratio,
            )),
            HeuristicSpec::ShopExchangeMarginal {
                atk_mult,
                def_mult,
                key_cost_scale,
                gold_mult,
                horizon_decay,
                concave_beta,
                concave_ratio,
            } => HeuristicRuntime::ShopExchange(ShopExchangeRuntime::new_full(
                core,
                *atk_mult,
                *def_mult,
                *key_cost_scale,
                *gold_mult,
                *horizon_decay,
                *concave_beta,
                *concave_ratio,
                true,
            )),
            HeuristicSpec::SmoothStat {
                atk_mult,
                def_mult,
                ward_mult,
                key_weight,
            } => HeuristicRuntime::SmoothStat(SmoothStatRuntime::new(
                core,
                *atk_mult,
                *def_mult,
                *ward_mult,
                *key_weight,
            )),
            HeuristicSpec::MaxAdExchange {
                atk_bias,
                key_val_scale,
                hp_frac,
                cash_discount,
            } => HeuristicRuntime::MaxAdExchange(MaxAdExchangeRuntime::new(
                core,
                *atk_bias,
                *key_val_scale,
                *hp_frac,
                *cash_discount,
            )),
            HeuristicSpec::StageLocalShop {
                atk_w,
                def_w,
                gold_rate,
                xp_rate,
                def_overflow_damp,
                params,
            } => HeuristicRuntime::StageLocalShop(StageLocalShopRuntime::new(
                *atk_w,
                *def_w,
                *gold_rate,
                *xp_rate,
                *def_overflow_damp,
                params,
            )),
            HeuristicSpec::HpOnly => HeuristicRuntime::HpOnly,
        }
    }

    #[inline]
    pub fn clone_empty_cache(&self) -> Self {
        match self {
            HeuristicRuntime::Dynamic(r) => HeuristicRuntime::Dynamic(r.clone_empty_cache()),
            HeuristicRuntime::ShopExchange(r) => HeuristicRuntime::ShopExchange(r.clone()),
            HeuristicRuntime::SmoothStat(r) => HeuristicRuntime::SmoothStat(r.clone()),
            HeuristicRuntime::MaxAdExchange(r) => HeuristicRuntime::MaxAdExchange(r.clone()),
            HeuristicRuntime::StageLocalShop(r) => HeuristicRuntime::StageLocalShop(r.clone()),
            HeuristicRuntime::HpOnly => HeuristicRuntime::HpOnly,
        }
    }

    #[inline]
    pub fn escalating_abs_buy_cap(&self) -> Option<u32> {
        match self {
            HeuristicRuntime::StageLocalShop(r) if r.abs_buy_cap >= 0 => {
                Some(r.abs_buy_cap as u32)
            }
            _ => None,
        }
    }

    #[inline]
    pub fn score<B: BitSet>(
        &mut self,
        core: &TowerCore<B>,
        state: &StateCore<B>,
        spares_opt: Option<&KeyArray>,
    ) -> f64 {
        match self {
            HeuristicRuntime::Dynamic(r) => r.score(core, state, spares_opt),
            HeuristicRuntime::ShopExchange(r) => r.score(core, state),
            HeuristicRuntime::SmoothStat(r) => r.score(core, state),
            HeuristicRuntime::MaxAdExchange(r) => r.score(core, state),
            HeuristicRuntime::StageLocalShop(r) => r.score(core, state),
            HeuristicRuntime::HpOnly => state.hp as f64,
        }
    }
}

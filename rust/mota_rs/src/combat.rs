use crate::bitset::BitSet;
use crate::model::{
    Difficulty, EnemyData, EventKindData, MagicKind, ShopCountArray, ShopCurrency, ShopData,
    ShopPricing, StateCore, TowerCore,
};

/// Compute exact battle HP loss in `i128` matching `mota/ir.py:StaticTowerIR.battle_loss`.
#[inline]
pub fn battle_loss_enemy_i128(
    enemy: &EnemyData,
    attack: i64,
    defense: i64,
    ward: i64,
    use_ward: bool,
    difficulty: Difficulty,
    hero_hp: i64,
) -> Option<i128> {
    let mut eff_ward: i128 = if use_ward { ward as i128 } else { 0 };
    let mut strike = attack as i128 - enemy.defense as i128;
    if strike <= 0 {
        return None;
    }
    if enemy.solid_gap > 0 && strike > enemy.solid_gap as i128 {
        strike = enemy.solid_gap as i128;
    }
    if difficulty == Difficulty::Easy {
        strike = ((strike as f64) * 1.12) as i128;
        eff_ward += eff_ward.div_euclid(2);
    }

    let def_eff: i128 = match enemy.magic {
        MagicKind::None => defense as i128,
        MagicKind::Full => 0,
        MagicKind::Ratio(r) => defense as i128 - ((defense as f64) * r) as i128,
    };

    let mut break_dmg: i128 = 0;
    let mut counter_flat: i128 = 0;
    let mut counter_atk: i128 = 0;
    let mut purge_dmg: i128 = 0;
    let mut fixed_dmg: i128 = 0;
    let mut vamp_dmg: i128 = 0;
    if enemy.has_extra {
        if enemy.break_armor != 0.0 {
            break_dmg = ((defense as f64) * enemy.break_armor) as i128;
        }
        if enemy.counter_ratio != 0.0 && enemy.counter_mode == 2 {
            counter_atk = ((attack as f64) * enemy.counter_ratio) as i128;
        } else if enemy.counter_ratio != 0.0 && (enemy.counter_mode == 1 || enemy.counter_mode == 3)
        {
            counter_flat = ((attack as f64) * enemy.counter_ratio) as i128;
        }
        if enemy.purge_ratio != 0.0 && eff_ward > 0 {
            purge_dmg = ((eff_ward as f64) * enemy.purge_ratio) as i128;
        }
        if enemy.vampire_ratio != 0.0 && hero_hp > 0 {
            vamp_dmg = ((hero_hp as f64) * enemy.vampire_ratio) as i128;
        }
        fixed_dmg = enemy.fixed_dmg as i128;
    }

    let retaliation = (enemy.attack as i128 + counter_atk - def_eff).max(0);
    let eff_hp = if enemy.vampire_add {
        (enemy.hp as i128).saturating_add(vamp_dmg)
    } else {
        enemy.hp as i128
    };
    // Use div_euclid to match Python `(eff_hp - 1) // strike + 1` when eff_hp == 0.
    let hero_turns = (eff_hp - 1).div_euclid(strike) + 1;
    let hits_taken = hero_turns - 1 + enemy.first as i128;
    let counter_turns = if enemy.counter_mode == 3 {
        hero_turns
    } else {
        hits_taken + 1
    };
    let extra_dmg = break_dmg
        .saturating_add(purge_dmg)
        .saturating_add(vamp_dmg)
        .saturating_add(if counter_flat != 0 {
            counter_flat.saturating_mul(counter_turns)
        } else {
            0
        });
    let combat_dmg = hits_taken
        .saturating_mul(enemy.hits as i128)
        .saturating_mul(retaliation)
        .saturating_add(extra_dmg)
        .saturating_sub(eff_ward)
        .max(0);
    let mut loss = combat_dmg.saturating_add(fixed_dmg);

    if difficulty == Difficulty::Normal {
        loss = ((loss as f64) * 0.96) as i128;
    } else if difficulty == Difficulty::Easy {
        loss = ((loss as f64) * 0.90) as i128;
    }

    Some(loss)
}

/// Compute battle HP loss clamped to `i64` for internal Rust search/heuristics.
#[inline]
pub fn battle_loss_enemy(
    enemy: &EnemyData,
    attack: i64,
    defense: i64,
    ward: i64,
    use_ward: bool,
    difficulty: Difficulty,
    hero_hp: i64,
) -> Option<i64> {
    battle_loss_enemy_i128(enemy, attack, defense, ward, use_ward, difficulty, hero_hp)
        .map(|loss| loss.clamp(i64::MIN as i128, i64::MAX as i128) as i64)
}

impl ShopData {
    #[inline]
    pub fn price_i128(&self, option_idx: usize, shop_counts: &ShopCountArray) -> i128 {
        let opt = &self.options[option_idx];
        if let Some(c) = opt.cost {
            return c as i128;
        }
        let k: i128 = if self.counter_id >= 0 {
            shop_counts.get(self.counter_id as usize) as i128
        } else {
            0
        };
        match self.pricing {
            ShopPricing::Fixed => 0,
            ShopPricing::Linear(base, step) => {
                (base as i128).saturating_add((step as i128).saturating_mul(k))
            }
            ShopPricing::Quadratic(base, step) => {
                let tri = (step as i128)
                    .saturating_mul(k)
                    .saturating_mul(k.saturating_add(1))
                    .div_euclid(2);
                (base as i128).saturating_add(tri)
            }
            ShopPricing::Square(base) => {
                let kp1 = k.saturating_add(1);
                (base as i128).saturating_mul(kp1).saturating_mul(kp1)
            }
        }
    }

    #[inline]
    pub fn price(&self, option_idx: usize, shop_counts: &ShopCountArray) -> i64 {
        self.price_i128(option_idx, shop_counts)
            .clamp(i64::MIN as i128, i64::MAX as i128) as i64
    }
}

impl<B: BitSet> TowerCore<B> {
    #[inline]
    pub fn battle_loss(
        &self,
        event_idx: usize,
        attack: i64,
        defense: i64,
        ward: i64,
        hero_hp: i64,
        done: Option<&B>,
    ) -> Option<i64> {
        let (enemy, eff_attack) = match done {
            Some(d) => (
                self.effective_enemy(event_idx, d)?,
                self.effective_attack_vs(event_idx, attack, d),
            ),
            None => match &self.events[event_idx] {
                EventKindData::Monster(e) => (e, attack),
                _ => return None,
            },
        };
        battle_loss_enemy(enemy, eff_attack, defense, ward, self.use_ward, self.difficulty, hero_hp)
    }

    /// Apply single event transition matching `mota/ir.py:StaticTowerIR.resolve`.
    pub fn resolve(&self, state: &StateCore<B>, index: usize, origin_cell: u32) -> Option<StateCore<B>> {
        if let Some(req) = &self.event_prereqs[index] {
            if !state.done.contains_all(req) {
                return None;
            }
        }
        if let Some(fmask) = &self.event_forbid_prereqs[index] {
            if state.done.intersects(fmask) {
                return None;
            }
        }

        let is_boss = self.boss_index == Some(index);
        let mut at_cell = if self.step_into_trigger_mask.test(index) {
            self.step_into_cells[index]
        } else {
            origin_cell
        };
        let mut hp = state.hp;
        let mut attack = state.attack;
        let mut defense = state.defense;
        let mut ward = state.ward;
        let mut xp = state.xp;
        let mut rank = state.rank;
        let mut gold = state.gold;
        let mut lp = state.lp;
        let mut keys = state.keys.clone();
        let mut tools = state.tools.clone();
        let mut equips = state.equips.clone();

        match &self.events[index] {
            EventKindData::Goal => {
                if is_boss {
                    if !state.done.contains_all(&self.required) {
                        return None;
                    }
                    at_cell = self.exit_cell;
                    if self.zero_keys_on_exit {
                        keys.zero_first_three();
                    }
                }
            }
            EventKindData::Monster(_) => {
                if is_boss && !state.done.contains_all(&self.required) {
                    return None;
                }
                let enemy = self.effective_enemy(index, &state.done)?;
                let eff_attack = self.effective_attack_vs(index, attack, &state.done);
                let loss = battle_loss_enemy_i128(
                    enemy,
                    eff_attack,
                    defense,
                    ward,
                    self.use_ward,
                    self.difficulty,
                    hp,
                )?;
                if loss >= hp as i128 {
                    return None;
                }
                hp = (hp as i128 - loss).clamp(i64::MIN as i128, i64::MAX as i128) as i64;
                xp = xp.saturating_add(enemy.xp);
                gold = gold.saturating_add(enemy.gold);

                if !self.growth.is_empty() {
                    let n_growth = self.growth.len() as u32;
                    while rank < n_growth {
                        let (threshold, a, d, m) = self.growth[rank as usize];
                        if xp < threshold {
                            break;
                        }
                        xp = xp.saturating_sub(threshold);
                        rank += 1;
                        attack = attack.saturating_add(a);
                        defense = defense.saturating_add(d);
                        ward = ward.saturating_add(m);
                    }
                }

                if is_boss {
                    at_cell = self.exit_cell;
                    if self.zero_keys_on_exit {
                        keys.zero_first_three();
                    }
                }
            }
            EventKindData::Stat { da, dd, dw } => {
                attack = attack.saturating_add(*da);
                defense = defense.saturating_add(*dd);
                ward = ward.saturating_add(*dw);
            }
            EventKindData::Hp(delta) => {
                hp = hp.saturating_add(*delta);
            }
            EventKindData::Gold(delta) => {
                gold = gold.saturating_add(*delta);
            }
            EventKindData::Lp(delta) => {
                if state.done.test(index) {
                    return None;
                }
                lp = lp.saturating_add(*delta);
            }
            EventKindData::Toll(cost) => {
                if state.done.test(index) || gold < *cost {
                    return None;
                }
                gold = gold.saturating_sub(*cost);
            }
            EventKindData::Key(pairs) => {
                for &(c_idx, qty) in pairs.iter() {
                    keys.add_at(c_idx as usize, qty);
                }
            }
            EventKindData::Door(color_idx) => {
                let ci = *color_idx as usize;
                if keys.get(ci) <= 0 {
                    return None;
                }
                keys.add_at(ci, -1);
            }
            EventKindData::Equip { slot, ea, ed, ew } => {
                let sidx = *slot as usize;
                let eff_ew = if self.use_ward { *ew } else { 0 };
                let eq_slice = equips.get_or_insert_with(|| {
                    vec![(0, 0, 0); self.num_equip_slots.max(sidx + 1)].into_boxed_slice()
                });
                let (ca, cd, cw) = eq_slice[sidx];
                let eff_cw = if self.use_ward { cw } else { 0 };
                if *ea >= ca
                    && *ed >= cd
                    && eff_ew >= eff_cw
                    && (*ea > ca || *ed > cd || eff_ew > eff_cw)
                {
                    attack = attack.saturating_add(ea.saturating_sub(ca));
                    defense = defense.saturating_add(ed.saturating_sub(cd));
                    ward = ward.saturating_add(eff_ew.saturating_sub(eff_cw));
                    eq_slice[sidx] = (*ea, *ed, eff_ew);
                }
            }
            EventKindData::Scale {
                hp_n,
                hp_d,
                atk_n,
                atk_d,
                def_n,
                def_d,
                ward_n,
                ward_d,
            } => {
                let hp_scaled = ((hp as i128).saturating_mul(*hp_n as i128)).div_euclid(*hp_d as i128);
                if hp_scaled <= 0 {
                    return None;
                }
                hp = hp_scaled.clamp(i64::MIN as i128, i64::MAX as i128) as i64;
                attack = ((attack as i128).saturating_mul(*atk_n as i128))
                    .div_euclid(*atk_d as i128)
                    .clamp(i64::MIN as i128, i64::MAX as i128) as i64;
                defense = ((defense as i128).saturating_mul(*def_n as i128))
                    .div_euclid(*def_d as i128)
                    .clamp(i64::MIN as i128, i64::MAX as i128) as i64;
                if self.use_ward {
                    ward = ((ward as i128).saturating_mul(*ward_n as i128))
                        .div_euclid(*ward_d as i128)
                        .clamp(i64::MIN as i128, i64::MAX as i128) as i64;
                }
            }
            EventKindData::Trade {
                currency,
                cost,
                dh,
                da,
                dd,
                dw,
                keys: kdeltas,
                tools: tdeltas,
            } => {
                match currency {
                    ShopCurrency::Gold => {
                        if gold < *cost {
                            return None;
                        }
                        gold = gold.saturating_sub(*cost);
                    }
                    ShopCurrency::Xp => {
                        if xp < *cost {
                            return None;
                        }
                        xp = xp.saturating_sub(*cost);
                    }
                    ShopCurrency::Lp => {
                        if lp < *cost {
                            return None;
                        }
                        lp = lp.saturating_sub(*cost);
                    }
                }
                hp = hp.saturating_add(*dh);
                if hp <= 0 {
                    return None;
                }
                attack = attack.saturating_add(*da);
                defense = defense.saturating_add(*dd);
                if self.use_ward {
                    ward = ward.saturating_add(*dw);
                }
                for &(c_idx, qty) in kdeltas.iter() {
                    let ci = c_idx as usize;
                    if (keys.get(ci) as i64) + (qty as i64) < 0 {
                        return None;
                    }
                    keys.add_at(ci, qty);
                }
                for &(t_slot, t_qty) in tdeltas.iter() {
                    let ti = t_slot as usize;
                    if (tools.get(ti) as i64) + (t_qty as i64) < 0 {
                        return None;
                    }
                    tools.add_at(ti, t_qty, self.num_tool_slots);
                }
            }
            EventKindData::Tool { slot, qty } => {
                if state.done.test(index) {
                    return None;
                }
                tools.add_at(*slot as usize, *qty, self.num_tool_slots);
            }
            EventKindData::StatReset {
                hp: nhp,
                attack: natk,
                defense: ndef,
                ward: nward,
            } => {
                if let Some(v) = nhp {
                    hp = *v;
                }
                if let Some(v) = natk {
                    attack = *v;
                }
                if let Some(v) = ndef {
                    defense = *v;
                }
                if let Some(v) = nward {
                    if self.use_ward {
                        ward = *v;
                    }
                }
                if hp <= 0 {
                    return None;
                }
            }
            EventKindData::PctStat {
                atk_n,
                atk_d,
                def_n,
                def_d,
            } => {
                if *atk_n != 0 && *atk_d != 0 {
                    let gain = (((attack as f64) * (*atk_n as f64)) / (*atk_d as f64) + 0.5).floor() as i64;
                    attack = attack.saturating_add(gain);
                }
                if *def_n != 0 && *def_d != 0 {
                    let gain = (((defense as f64) * (*def_n as f64)) / (*def_d as f64) + 0.5).floor() as i64;
                    defense = defense.saturating_add(gain);
                }
            }
            EventKindData::Breakable => {
                return None;
            }
            EventKindData::Gauntlet(enemies) => {
                let mut cur_hp = hp;
                for g_en in enemies.iter() {
                    let g_loss = battle_loss_enemy_i128(
                        g_en,
                        attack,
                        defense,
                        ward,
                        self.use_ward,
                        self.difficulty,
                        cur_hp,
                    )?;
                    if g_loss >= cur_hp as i128 {
                        return None;
                    }
                    cur_hp = (cur_hp as i128 - g_loss).clamp(i64::MIN as i128, i64::MAX as i128) as i64;
                    xp = xp.saturating_add(g_en.xp);
                    gold = gold.saturating_add(g_en.gold);
                }
                hp = cur_hp;
            }
            EventKindData::Item | EventKindData::Other => {}
        }

        if !is_boss {
            if self.step_into_item_mask.test(index) {
                at_cell = self.step_into_cells[index];
            }
            if let Some(Some(dest_c)) = self.event_dests.get(index) {
                at_cell = *dest_c;
            }
        }

        let mut done_next = state.done.clone();
        done_next.set(index);

        Some(StateCore {
            hp,
            attack,
            defense,
            ward,
            xp,
            gold,
            lp,
            at_cell,
            rank,
            keys,
            shop_counts: state.shop_counts.clone(),
            tools,
            equips,
            done: done_next,
        })
    }

    /// Apply single shop purchase matching `mota/ir.py:StaticTowerIR.resolve_shop`.
    pub fn resolve_shop(
        &self,
        state: &StateCore<B>,
        shop_idx: usize,
        option_idx: usize,
        origin_cell: u32,
    ) -> Option<StateCore<B>> {
        let shop = &self.shops[shop_idx];
        if let Some(ref req) = self.shop_unlock_mask[shop_idx] {
            if req.intersects_not(&state.done) {
                return None;
            }
        }
        let opt = &shop.options[option_idx];
        let cost = shop.price_i128(option_idx, &state.shop_counts);

        let mut gold = state.gold;
        let mut xp = state.xp;
        let mut lp = state.lp;

        match shop.currency {
            ShopCurrency::Gold => {
                if (gold as i128) < cost {
                    return None;
                }
                gold = ((gold as i128) - cost).clamp(i64::MIN as i128, i64::MAX as i128) as i64;
            }
            ShopCurrency::Xp => {
                if (xp as i128) < cost {
                    return None;
                }
                xp = ((xp as i128) - cost).clamp(i64::MIN as i128, i64::MAX as i128) as i64;
            }
            ShopCurrency::Lp => {
                if (lp as i128) < cost {
                    return None;
                }
                lp = ((lp as i128) - cost).clamp(i64::MIN as i128, i64::MAX as i128) as i64;
            }
        }

        let new_hp = state.hp.saturating_add(opt.hp);
        if new_hp <= 0 {
            return None;
        }

        let mut keys = state.keys.clone();
        if !opt.keys.is_empty() {
            for &(c_idx, qty) in opt.keys.iter() {
                let ci = c_idx as usize;
                if (keys.get(ci) as i64) + (qty as i64) < 0 {
                    return None;
                }
                keys.add_at(ci, qty);
            }
        }

        let mut shop_counts = state.shop_counts.clone();
        if shop.counter_id >= 0 {
            shop_counts.inc(shop.counter_id as usize, self.num_counters);
        }

        let new_ward = state.ward.saturating_add(if self.use_ward { opt.ward } else { 0 });

        Some(StateCore {
            hp: new_hp,
            attack: state.attack.saturating_add(opt.attack),
            defense: state.defense.saturating_add(opt.defense),
            ward: new_ward,
            xp,
            gold,
            lp,
            at_cell: origin_cell,
            rank: state.rank,
            keys,
            shop_counts,
            tools: state.tools.clone(),
            equips: state.equips.clone(),
            done: state.done.clone(),
        })
    }
}

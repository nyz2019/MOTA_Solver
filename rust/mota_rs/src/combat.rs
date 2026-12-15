use crate::bitset::BitSet;
use crate::model::{
    Difficulty, EnemyData, EventKindData, MagicKind, ShopCountArray, ShopCurrency, ShopData,
    ShopPricing, StateCore, TowerCore,
};

/// Compute battle HP loss matching `mota/ir.py:StaticTowerIR.battle_loss` bit-for-bit.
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
        enemy.hp as i128 + vamp_dmg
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
    let extra_dmg =
        break_dmg + purge_dmg + vamp_dmg + if counter_flat != 0 { counter_flat * counter_turns } else { 0 };
    let mut loss = (hits_taken * (enemy.hits as i128) * retaliation + extra_dmg - eff_ward).max(0) + fixed_dmg;

    if difficulty == Difficulty::Normal {
        loss = ((loss as f64) * 0.96) as i128;
    } else if difficulty == Difficulty::Easy {
        loss = ((loss as f64) * 0.90) as i128;
    }

    Some(loss.clamp(i64::MIN as i128, i64::MAX as i128) as i64)
}

impl ShopData {
    #[inline]
    pub fn price(&self, option_idx: usize, shop_counts: &ShopCountArray) -> i64 {
        let opt = &self.options[option_idx];
        if let Some(c) = opt.cost {
            return c;
        }
        let k: i128 = if self.counter_id >= 0 {
            shop_counts.get(self.counter_id as usize) as i128
        } else {
            0
        };
        match self.pricing {
            ShopPricing::Fixed => 0,
            ShopPricing::Linear(base, step) => {
                (base as i128 + (step as i128) * k) as i64
            }
            ShopPricing::Quadratic(base, step) => {
                (base as i128 + ((step as i128) * k * (k + 1)).div_euclid(2)) as i64
            }
            ShopPricing::Square(base) => {
                ((base as i128) * (k + 1) * (k + 1)) as i64
            }
        }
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
        let enemy = match done {
            Some(d) => self.effective_enemy(event_idx, d)?,
            None => match &self.events[event_idx] {
                EventKindData::Monster(e) => e,
                _ => return None,
            },
        };
        battle_loss_enemy(enemy, attack, defense, ward, self.use_ward, self.difficulty, hero_hp)
    }

    /// Apply single event transition matching `mota/ir.py:StaticTowerIR.resolve`.
    pub fn resolve(&self, state: &StateCore<B>, index: usize, origin_cell: u32) -> Option<StateCore<B>> {
        if let Some(req) = &self.event_prereqs[index] {
            if !state.done.contains_all(req) {
                return None;
            }
        }

        let is_boss = self.boss_index == Some(index);
        let mut at_cell = origin_cell;
        let mut hp = state.hp;
        let mut attack = state.attack;
        let mut defense = state.defense;
        let mut ward = state.ward;
        let mut xp = state.xp;
        let mut rank = state.rank;
        let mut gold = state.gold;
        let mut lp = state.lp;
        let mut keys = state.keys.clone();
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
                let loss = battle_loss_enemy(
                    enemy,
                    attack,
                    defense,
                    ward,
                    self.use_ward,
                    self.difficulty,
                    hp,
                )?;
                if loss >= hp {
                    return None;
                }
                hp -= loss;
                xp += enemy.xp;
                gold += enemy.gold;

                if !self.growth.is_empty() {
                    let n_growth = self.growth.len() as u32;
                    while rank < n_growth {
                        let (threshold, a, d, m) = self.growth[rank as usize];
                        if xp < threshold {
                            break;
                        }
                        xp -= threshold;
                        rank += 1;
                        attack += a;
                        defense += d;
                        ward += m;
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
                attack += *da;
                defense += *dd;
                ward += *dw;
            }
            EventKindData::Hp(delta) => {
                hp += *delta;
            }
            EventKindData::Gold(delta) => {
                gold += *delta;
            }
            EventKindData::Lp(delta) => {
                if state.done.test(index) {
                    return None;
                }
                lp += *delta;
            }
            EventKindData::Toll(cost) => {
                if state.done.test(index) || gold < *cost {
                    return None;
                }
                gold -= *cost;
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
                    attack += *ea - ca;
                    defense += *ed - cd;
                    ward += eff_ew - eff_cw;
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
                hp = ((hp as i128) * (*hp_n as i128)).div_euclid(*hp_d as i128) as i64;
                if hp <= 0 {
                    return None;
                }
                attack = ((attack as i128) * (*atk_n as i128)).div_euclid(*atk_d as i128) as i64;
                defense = ((defense as i128) * (*def_n as i128)).div_euclid(*def_d as i128) as i64;
                if self.use_ward {
                    ward = ((ward as i128) * (*ward_n as i128)).div_euclid(*ward_d as i128) as i64;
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
            } => {
                match currency {
                    ShopCurrency::Gold => {
                        if gold < *cost {
                            return None;
                        }
                        gold -= *cost;
                    }
                    ShopCurrency::Xp => {
                        if xp < *cost {
                            return None;
                        }
                        xp -= *cost;
                    }
                    ShopCurrency::Lp => {
                        if lp < *cost {
                            return None;
                        }
                        lp -= *cost;
                    }
                }
                hp += *dh;
                if hp <= 0 {
                    return None;
                }
                attack += *da;
                defense += *dd;
                if self.use_ward {
                    ward += *dw;
                }
                for &(c_idx, qty) in kdeltas.iter() {
                    let ci = c_idx as usize;
                    if keys.get(ci) + qty < 0 {
                        return None;
                    }
                    keys.add_at(ci, qty);
                }
            }
            EventKindData::Item | EventKindData::Other => {}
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
        let cost = shop.price(option_idx, &state.shop_counts);

        let mut gold = state.gold;
        let mut xp = state.xp;
        let mut lp = state.lp;

        match shop.currency {
            ShopCurrency::Gold => {
                if gold < cost {
                    return None;
                }
                gold -= cost;
            }
            ShopCurrency::Xp => {
                if xp < cost {
                    return None;
                }
                xp -= cost;
            }
            ShopCurrency::Lp => {
                if lp < cost {
                    return None;
                }
                lp -= cost;
            }
        }

        let new_hp = state.hp + opt.hp;
        if new_hp <= 0 {
            return None;
        }

        let mut keys = state.keys.clone();
        if !opt.keys.is_empty() {
            for &(c_idx, qty) in opt.keys.iter() {
                let ci = c_idx as usize;
                if keys.get(ci) + qty < 0 {
                    return None;
                }
                keys.add_at(ci, qty);
            }
        }

        let mut shop_counts = state.shop_counts.clone();
        if shop.counter_id >= 0 {
            shop_counts.inc(shop.counter_id as usize, self.num_counters);
        }

        let new_ward = state.ward + if self.use_ward { opt.ward } else { 0 };

        Some(StateCore {
            hp: new_hp,
            attack: state.attack + opt.attack,
            defense: state.defense + opt.defense,
            ward: new_ward,
            xp,
            gold,
            lp,
            at_cell: origin_cell,
            rank: state.rank,
            keys,
            shop_counts,
            equips: state.equips.clone(),
            done: state.done.clone(),
        })
    }
}

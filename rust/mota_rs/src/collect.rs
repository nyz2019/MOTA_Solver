use crate::bitset::BitSet;
use crate::combat::battle_loss_enemy;
use crate::model::{StateCore, TowerCore};

impl<B: BitSet> TowerCore<B> {
    #[inline]
    pub fn zero_loss_mask(&self, attack: i64, defense: i64, ward: i64, done: &B) -> B {
        let mut zmask = B::zero(self.words);
        for (enemy, mask) in self.monster_groups.iter() {
            if enemy.vampire_ratio != 0.0 {
                continue;
            }
            if battle_loss_enemy(enemy, attack, defense, ward, self.use_ward, self.difficulty, 0)
                == Some(0)
            {
                zmask.or_assign(mask);
            }
        }
        if !self.atk_double_rules.is_empty() {
            let mut double_targets = B::zero(self.words);
            for (imask, tmask) in self.atk_double_rules.iter() {
                if done.intersects(imask) {
                    double_targets.or_assign(tmask);
                }
            }
            if !double_targets.is_zero() {
                let atk2 = attack.saturating_mul(2);
                for (enemy, mask) in self.monster_groups.iter() {
                    if enemy.vampire_ratio != 0.0 || !mask.intersects(&double_targets) {
                        continue;
                    }
                    if battle_loss_enemy(enemy, atk2, defense, ward, self.use_ward, self.difficulty, 0)
                        == Some(0)
                    {
                        let mut sub_m = B::zero(self.words);
                        sub_m.assign_and(mask, &double_targets);
                        zmask.or_assign(&sub_m);
                    }
                }
            }
        }
        zmask.and_not_assign(&self.mutated_monster_mask);
        zmask
    }

    /// Take reachable free items and zero-loss monsters matching `mota/static_solver.py:collect_free`.
    pub fn collect_free(
        &self,
        mut state: StateCore<B>,
        mut vis: B,
        mut raw_contacts: B,
        mut blocked: B,
        allowed_mask: Option<&B>,
        defer_leaf_hp_enabled: bool,
    ) -> (StateCore<B>, B, B, B, Vec<u32>) {
        let mut taken_indices = Vec::new();
        let mut rem = B::zero(self.words);
        let mut oneway_skip = B::zero(self.words);
        let zero = B::zero(self.words);
        let defer_leaf_hp = defer_leaf_hp_enabled
            && !self.vampire_mask.is_zero()
            && !self.leaf_hp_mask.is_zero()
            && !state.done.contains_all(&self.vampire_mask);
        let skip_mask = if defer_leaf_hp {
            let mut sm = self.collect_skip_mask.clone();
            sm.or_assign(&self.leaf_hp_mask);
            sm
        } else {
            self.collect_skip_mask.clone()
        };

        rem.assign_collect_rem(&raw_contacts, &state.done, &skip_mask, &zero, allowed_mask);
        if rem.is_zero() {
            return (state, vis, raw_contacts, blocked, taken_indices);
        }

        let mut last_stats: Option<(i64, i64, i64, u32)> = None;
        let mut zmask = B::zero(self.words);
        let mut sub = B::zero(self.words);
        let check_vis_shrink = !self.is_symmetric || self.has_dynamic_reach || !self.dest_event_mask.is_zero();

        loop {
            let still_defer = defer_leaf_hp && !state.done.contains_all(&self.vampire_mask);
            let cur_skip = if still_defer {
                &skip_mask
            } else {
                &self.collect_skip_mask
            };
            rem.assign_collect_rem(
                &raw_contacts,
                &state.done,
                cur_skip,
                &oneway_skip,
                allowed_mask,
            );

            let mut taken = false;
            sub.assign_and(&rem, &self.free_item_mask);
            while let Some(index) = sub.pop_lsb() {
                let origin = match self.pick_origin(&vis, index) {
                    Some(c) => c,
                    None => continue,
                };
                if let Some(successor) = self.resolve(&state, index, origin) {
                    if successor.hp >= state.hp {
                        let (nv, nc, nb) = self.step_reach_inc(
                            &successor.done,
                            successor.at_cell,
                            &vis,
                            &raw_contacts,
                            &blocked,
                            index,
                        );
                        if check_vis_shrink && vis.intersects_not(&nv) {
                            oneway_skip.set(index);
                            continue;
                        }
                        taken_indices.push(index as u32);
                        state = successor;
                        vis = nv;
                        raw_contacts = nc;
                        blocked = nb;
                        oneway_skip = B::zero(self.words);
                        taken = true;
                        break;
                    }
                }
            }
            if taken {
                continue;
            }

            let mut cross_active = 0u32;
            for (ri, (imask, _)) in self.atk_double_rules.iter().enumerate() {
                if ri < 32 && state.done.intersects(imask) {
                    cross_active |= 1u32 << ri;
                }
            }
            let cur_stats = (state.attack, state.defense, state.ward, cross_active);
            if last_stats != Some(cur_stats) {
                last_stats = Some(cur_stats);
                zmask = self.zero_loss_mask(state.attack, state.defense, state.ward, &state.done);
            }

            sub.assign_and_or2(&rem, &zmask, &self.other_free_mask);
            while let Some(index) = sub.pop_lsb() {
                let origin = match self.pick_origin(&vis, index) {
                    Some(c) => c,
                    None => continue,
                };
                if let Some(successor) = self.resolve(&state, index, origin) {
                    if successor.hp >= state.hp {
                        let (nv, nc, nb) = self.step_reach_inc(
                            &successor.done,
                            successor.at_cell,
                            &vis,
                            &raw_contacts,
                            &blocked,
                            index,
                        );
                        if check_vis_shrink && vis.intersects_not(&nv) {
                            oneway_skip.set(index);
                            continue;
                        }
                        taken_indices.push(index as u32);
                        state = successor;
                        vis = nv;
                        raw_contacts = nc;
                        blocked = nb;
                        oneway_skip = B::zero(self.words);
                        taken = true;
                        break;
                    }
                }
            }

            if !taken {
                return (state, vis, raw_contacts, blocked, taken_indices);
            }
        }
    }

    /// Execute pure-Rust tight micro-benchmark over a legal action trajectory (zero GIL).
    /// Action format: `(kind, idx, sub_idx, origin_cell)`, where `kind == 0` is event and `1` is shop.
    pub fn bench_trajectory(
        &self,
        init: &StateCore<B>,
        actions: &[(u8, u32, u32, u32)],
        iterations: u32,
    ) -> (u64, u64) {
        let mut total_ops: u64 = 0;
        let mut checksum: u64 = 0;
        let monster_indices: Vec<usize> = self
            .events
            .iter()
            .enumerate()
            .filter_map(|(i, e)| match e {
                crate::model::EventKindData::Monster(_) => Some(i),
                _ => None,
            })
            .collect();

        for _ in 0..iterations {
            let mut st = init.clone();
            let (mut vis, mut rc, mut blk) = self.init_reach(&st.done, st.at_cell);
            for &(kind, a, b, origin_hint) in actions {
                if kind == 0 {
                    let idx = a as usize;
                    let origin = self.pick_origin(&vis, idx).unwrap_or(origin_hint);
                    if let Some(next_st) = self.resolve(&st, idx, origin) {
                        let (nv, nc, nb) =
                            self.step_reach_inc(&next_st.done, next_st.at_cell, &vis, &rc, &blk, idx);
                        let (cs, cv, crc, cblk, taken) = self.collect_free(next_st, nv, nc, nb, None, false);
                        st = cs;
                        vis = cv;
                        rc = crc;
                        blk = cblk;
                        total_ops += 1 + taken.len() as u64;
                    }
                } else {
                    let sidx = a as usize;
                    let oidx = b as usize;
                    if let Some(next_st) = self.resolve_shop(&st, sidx, oidx, origin_hint) {
                        st = next_st;
                        total_ops += 1;
                    }
                }
            }
            let mut sweep: u64 = 0;
            for &mi in &monster_indices {
                if let Some(loss) = self.battle_loss(mi, st.attack, st.defense, st.ward, st.hp, Some(&st.done)) {
                    sweep = sweep.wrapping_add(loss as u64);
                }
            }
            checksum = checksum
                .wrapping_mul(1315423911)
                .wrapping_add(st.hp as u64)
                .wrapping_add(st.gold as u64)
                .wrapping_add(vis.count_ones() as u64)
                .wrapping_add(sweep);
        }
        (total_ops, checksum)
    }
}

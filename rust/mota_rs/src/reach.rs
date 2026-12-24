use crate::bitset::BitSet;
use crate::model::TowerCore;

impl<B: BitSet> TowerCore<B> {
    #[inline]
    pub fn fill_from_blocked(&self, blocked: &B, start_grp: usize) -> (B, B) {
        let mut visited = B::zero(self.words);
        let mut frontier = B::zero(self.words);
        let mut raw_contacts = B::zero(self.words);
        frontier.set(start_grp);

        while let Some(grp) = frontier.pop_lsb() {
            visited.set(grp);
            frontier.or_and_not2(&self.edges[grp], blocked, &visited);
            raw_contacts.or_assign(&self.group_contact_mask[grp]);
        }
        (visited, raw_contacts)
    }

    pub fn init_reach(&self, done: &B, start_cell: u32) -> (B, B, B) {
        let mut blocked = B::zero(self.words);
        if self.forbid_list.is_empty() {
            for (idx, block_mask) in self.single_blockers.iter() {
                if !done.test(*idx) {
                    blocked.or_assign(block_mask);
                }
            }
        } else {
            let mut eff_done = done.clone();
            for (idx, fmask) in self.forbid_list.iter() {
                if done.intersects(fmask) {
                    eff_done.set(*idx);
                }
            }
            for (idx, block_mask) in self.single_blockers.iter() {
                if !eff_done.test(*idx) {
                    blocked.or_assign(block_mask);
                }
            }
        }
        for (grp, req) in self.extra_blocked.iter() {
            if !done.contains_all(req) {
                blocked.set(*grp);
            }
        }
        for (grp, tmask, rmask) in self.temp_lock_group_rules.iter() {
            if done.contains_all(tmask) && (rmask.is_zero() || !done.contains_all(rmask)) {
                blocked.set(*grp);
            }
        }
        for (grp, any_mask) in self.blocked_any.iter() {
            if !done.intersects(any_mask) {
                blocked.set(*grp);
            }
        }
        let s_idx = start_cell as usize;
        let grp = if s_idx < self.cell_to_group.len() {
            self.cell_to_group[s_idx]
        } else {
            -1
        };
        if grp < 0 {
            return (B::zero(self.words), B::zero(self.words), blocked);
        }
        let (visited, raw_contacts) = self.fill_from_blocked(&blocked, grp as usize);
        (visited, raw_contacts, blocked)
    }

    /// Incremental flood-fill matching `mota/static_solver.py:TowerAnalysis._step_reach_inc`.
    pub fn step_reach_inc(
        &self,
        done_next: &B,
        start_next_cell: u32,
        vis: &B,
        raw_contacts: &B,
        blocked: &B,
        idx: usize,
    ) -> (B, B, B) {
        if self.has_dynamic_reach
            || self.dest_event_mask.test(idx)
            || (!self.is_symmetric && self.has_complex_blocked)
        {
            return self.init_reach(done_next, start_next_cell);
        }

        let mut vis_cur = vis.clone();
        let mut rc_cur = raw_contacts.clone();
        let mut blocked_next = blocked.clone();
        let mut unblocked = blocked.clone();
        unblocked.and_assign(&self.event_block_bit[idx]);
        blocked_next.and_not_assign(&self.event_block_bit[idx]);

        let g = self.event_group[idx];
        let mut frontier = B::zero(self.words);
        if g >= 0 {
            let gu = g as usize;
            if !vis_cur.test(gu) && !blocked_next.test(gu) {
                frontier.set(gu);
            }
        }
        while let Some(ug) = unblocked.pop_lsb() {
            if !vis_cur.test(ug) && self.edges[ug].intersects(&vis_cur) {
                frontier.set(ug);
            }
        }
        while let Some(grp) = frontier.pop_lsb() {
            vis_cur.set(grp);
            frontier.or_and_not2(&self.edges[grp], &blocked_next, &vis_cur);
            rc_cur.or_assign(&self.group_contact_mask[grp]);
        }

        for (eg, req) in self.extra_blocked.iter() {
            let extra_grp = *eg;
            if blocked_next.test(extra_grp) && done_next.contains_all(req) {
                blocked_next.clear(extra_grp);
                if !vis_cur.test(extra_grp) && self.edges[extra_grp].intersects(&vis_cur) {
                    let mut frontier = B::zero(self.words);
                    frontier.set(extra_grp);
                    while let Some(grp) = frontier.pop_lsb() {
                        vis_cur.set(grp);
                        frontier.or_and_not2(&self.edges[grp], &blocked_next, &vis_cur);
                        rc_cur.or_assign(&self.group_contact_mask[grp]);
                    }
                }
            }
        }

        if !self.is_symmetric && vis_cur.intersects(&self.asym_src_mask) {
            for (u_grp, opt_req) in self.asym_reqs.iter() {
                if vis_cur.test(*u_grp) {
                    let triggered = match opt_req {
                        None => true,
                        Some(req) => blocked_next.intersects(req),
                    };
                    if triggered {
                        let s_idx = start_next_cell as usize;
                        let start_grp = if s_idx < self.cell_to_group.len() {
                            self.cell_to_group[s_idx]
                        } else {
                            -1
                        };
                        if start_grp < 0 {
                            return (B::zero(self.words), B::zero(self.words), blocked_next);
                        }
                        let (vf, rf) = self.fill_from_blocked(&blocked_next, start_grp as usize);
                        return (vf, rf, blocked_next);
                    }
                }
            }
        }

        (vis_cur, rc_cur, blocked_next)
    }

    #[inline]
    pub fn pick_origin(&self, vis: &B, idx: usize) -> Option<u32> {
        for &(grp, cell_id) in self.adj_origins[idx].iter() {
            if vis.test(grp) {
                return Some(cell_id);
            }
        }
        None
    }
}

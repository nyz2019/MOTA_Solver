use crate::bitset::{BitSet, DynBits, FixedBits};
use crate::combat::battle_loss_enemy;

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Difficulty {
    Hard = 0,
    Normal = 1,
    Easy = 2,
}

impl Difficulty {
    pub fn from_u8(code: u8) -> Self {
        match code {
            1 => Difficulty::Normal,
            2 => Difficulty::Easy,
            _ => Difficulty::Hard,
        }
    }
}

#[derive(Clone, Copy, PartialEq, Debug)]
pub enum MagicKind {
    None,
    Full,
    Ratio(f64),
}

#[derive(Clone, Copy, PartialEq, Debug)]
pub struct EnemyData {
    pub hp: i64,
    pub attack: i64,
    pub defense: i64,
    pub xp: i64,
    pub first: i64,
    pub magic: MagicKind,
    pub hits: i64,
    pub solid_gap: i64,
    pub gold: i64,
    pub has_extra: bool,
    pub break_armor: f64,
    pub counter_ratio: f64,
    pub counter_mode: u8,
    pub purge_ratio: f64,
    pub fixed_dmg: i64,
    pub vampire_ratio: f64,
    pub vampire_add: bool,
}

#[derive(Clone, PartialEq, Debug)]
pub enum EventKindData {
    Monster(EnemyData),
    Stat { da: i64, dd: i64, dw: i64 },
    Hp(i64),
    Gold(i64),
    Lp(i64),
    Toll(i64),
    Key(Box<[(u16, i32)]>),
    Door(u16),
    Equip { slot: u16, ea: i64, ed: i64, ew: i64 },
    Scale { hp_n: i64, hp_d: i64, atk_n: i64, atk_d: i64, def_n: i64, def_d: i64, ward_n: i64, ward_d: i64 },
    Trade {
        currency: ShopCurrency,
        cost: i64,
        dh: i64,
        da: i64,
        dd: i64,
        dw: i64,
        keys: Box<[(u16, i32)]>,
        tools: Box<[(u16, i32)]>,
    },
    Tool { slot: u16, qty: i32 },
    StatReset {
        hp: Option<i64>,
        attack: Option<i64>,
        defense: Option<i64>,
        ward: Option<i64>,
    },
    PctStat { atk_n: i64, atk_d: i64, def_n: i64, def_d: i64 },
    Breakable,
    Gauntlet(Box<[EnemyData]>),
    Goal,
    Item,
    Other,
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum ShopCurrency {
    Gold = 0,
    Xp = 1,
    Lp = 2,
}

impl ShopCurrency {
    pub fn from_u8(code: u8) -> Self {
        match code {
            1 => ShopCurrency::Xp,
            2 => ShopCurrency::Lp,
            _ => ShopCurrency::Gold,
        }
    }
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum ShopPricing {
    Fixed,
    Linear(i64, i64),
    Quadratic(i64, i64),
    Square(i64),
}

#[derive(Clone, PartialEq, Eq, Debug)]
pub struct ShopOptionData {
    pub cost: Option<i64>,
    pub hp: i64,
    pub attack: i64,
    pub defense: i64,
    pub ward: i64,
    pub keys: Box<[(u16, i32)]>,
}

#[derive(Clone, PartialEq, Eq, Debug)]
pub struct ShopData {
    pub currency: ShopCurrency,
    pub pricing: ShopPricing,
    pub counter_id: i32,
    pub remote: bool,
    pub options: Box<[ShopOptionData]>,
}

/// Compact inline storage for up to 4 key colors (zero heap allocation in standard towers).
#[derive(Clone, PartialEq, Eq, Hash, Debug)]
pub enum KeyArray {
    Inline([i32; 4]),
    Heap(Box<[i32]>),
}

impl KeyArray {
    pub fn from_slice(src: &[i32], num_keys: usize) -> Self {
        if num_keys <= 4 {
            let mut arr = [0i32; 4];
            let n = src.len().min(num_keys);
            arr[..n].copy_from_slice(&src[..n]);
            KeyArray::Inline(arr)
        } else {
            let mut v = vec![0i32; num_keys];
            let n = src.len().min(num_keys);
            v[..n].copy_from_slice(&src[..n]);
            KeyArray::Heap(v.into_boxed_slice())
        }
    }

    #[inline]
    pub fn get(&self, idx: usize) -> i32 {
        match self {
            KeyArray::Inline(arr) => arr[idx],
            KeyArray::Heap(slice) => slice[idx],
        }
    }

    #[inline]
    pub fn add_at(&mut self, idx: usize, delta: i32) {
        match self {
            KeyArray::Inline(arr) => arr[idx] = arr[idx].saturating_add(delta),
            KeyArray::Heap(slice) => slice[idx] = slice[idx].saturating_add(delta),
        }
    }

    #[inline]
    pub fn zero_first_three(&mut self) {
        match self {
            KeyArray::Inline(arr) => {
                arr[0] = 0;
                arr[1] = 0;
                arr[2] = 0;
            }
            KeyArray::Heap(slice) => {
                for x in slice.iter_mut().take(3) {
                    *x = 0;
                }
            }
        }
    }

    #[inline]
    pub fn set(&mut self, idx: usize, val: i32) {
        match self {
            KeyArray::Inline(arr) => arr[idx] = val,
            KeyArray::Heap(slice) => slice[idx] = val,
        }
    }

    pub fn to_vec(&self, num_keys: usize) -> Vec<i32> {
        match self {
            KeyArray::Inline(arr) => arr[..num_keys].to_vec(),
            KeyArray::Heap(slice) => slice[..num_keys].to_vec(),
        }
    }
}

/// Compact inline storage for up to 8 shop counters.
#[derive(Clone, PartialEq, Eq, Hash, Debug)]
pub enum ShopCountArray {
    Inline([u16; 8]),
    Heap(Box<[u32]>),
}

impl ShopCountArray {
    pub fn from_slice(src: &[u32], num_counters: usize) -> Self {
        if num_counters <= 8 && src.iter().take(num_counters).all(|&x| x <= u16::MAX as u32) {
            let mut arr = [0u16; 8];
            let n = src.len().min(num_counters);
            for i in 0..n {
                arr[i] = src[i] as u16;
            }
            ShopCountArray::Inline(arr)
        } else {
            let mut v = vec![0u32; num_counters];
            let n = src.len().min(num_counters);
            v[..n].copy_from_slice(&src[..n]);
            ShopCountArray::Heap(v.into_boxed_slice())
        }
    }

    #[inline]
    pub fn get(&self, idx: usize) -> u32 {
        match self {
            ShopCountArray::Inline(arr) => arr[idx] as u32,
            ShopCountArray::Heap(slice) => slice[idx],
        }
    }

    #[inline]
    pub fn inc(&mut self, idx: usize, num_counters: usize) {
        match self {
            ShopCountArray::Inline(arr) => {
                if arr[idx] < u16::MAX {
                    arr[idx] += 1;
                    return;
                }
                let mut v = vec![0u32; num_counters];
                for i in 0..num_counters {
                    v[i] = arr[i] as u32;
                }
                v[idx] += 1;
                *self = ShopCountArray::Heap(v.into_boxed_slice());
            }
            ShopCountArray::Heap(slice) => {
                slice[idx] += 1;
            }
        }
    }

    pub fn to_vec(&self, num_counters: usize) -> Vec<u32> {
        match self {
            ShopCountArray::Inline(arr) => arr[..num_counters].iter().map(|&x| x as u32).collect(),
            ShopCountArray::Heap(slice) => slice[..num_counters].to_vec(),
        }
    }
}

/// Compact inline storage for up to 8 tool slots (zero heap allocation in standard towers).
#[derive(Clone, PartialEq, Eq, Hash, Debug)]
pub enum ToolArray {
    Inline([i16; 8]),
    Heap(Box<[i32]>),
}

impl ToolArray {
    #[inline]
    pub fn empty() -> Self {
        ToolArray::Inline([0i16; 8])
    }

    pub fn from_slice(src: &[i32], num_tools: usize) -> Self {
        if num_tools <= 8
            && src
                .iter()
                .take(num_tools)
                .all(|&x| (i16::MIN as i32..=i16::MAX as i32).contains(&x))
        {
            let mut arr = [0i16; 8];
            let n = src.len().min(num_tools);
            for i in 0..n {
                arr[i] = src[i] as i16;
            }
            ToolArray::Inline(arr)
        } else {
            let mut v = vec![0i32; num_tools];
            let n = src.len().min(num_tools);
            v[..n].copy_from_slice(&src[..n]);
            ToolArray::Heap(v.into_boxed_slice())
        }
    }

    #[inline]
    pub fn get(&self, idx: usize) -> i32 {
        match self {
            ToolArray::Inline(arr) => arr.get(idx).copied().unwrap_or(0) as i32,
            ToolArray::Heap(slice) => slice.get(idx).copied().unwrap_or(0),
        }
    }

    #[inline]
    pub fn add_at(&mut self, idx: usize, delta: i32, num_tools: usize) {
        let eff_len = num_tools.max(idx + 1);
        match self {
            ToolArray::Inline(arr) if eff_len <= 8 => {
                let nv = (arr[idx] as i32).saturating_add(delta);
                if (i16::MIN as i32..=i16::MAX as i32).contains(&nv) {
                    arr[idx] = nv as i16;
                    return;
                }
                let mut v = vec![0i32; eff_len];
                for i in 0..eff_len {
                    v[i] = arr[i] as i32;
                }
                v[idx] = nv;
                *self = ToolArray::Heap(v.into_boxed_slice());
            }
            ToolArray::Inline(arr) => {
                let mut v = vec![0i32; eff_len];
                for (i, &val) in arr.iter().enumerate() {
                    v[i] = val as i32;
                }
                v[idx] = v[idx].saturating_add(delta);
                *self = ToolArray::Heap(v.into_boxed_slice());
            }
            ToolArray::Heap(slice) => {
                if idx >= slice.len() {
                    let mut v = vec![0i32; eff_len];
                    v[..slice.len()].copy_from_slice(slice);
                    v[idx] = v[idx].saturating_add(delta);
                    *self = ToolArray::Heap(v.into_boxed_slice());
                } else {
                    slice[idx] = slice[idx].saturating_add(delta);
                }
            }
        }
    }

    #[inline]
    pub fn sum_positive(&self, num_tools: usize) -> i64 {
        match self {
            ToolArray::Inline(arr) => arr[..num_tools.min(8)]
                .iter()
                .map(|&x| (x as i64).max(0))
                .sum(),
            ToolArray::Heap(slice) => slice[..num_tools.min(slice.len())]
                .iter()
                .map(|&x| (x as i64).max(0))
                .sum(),
        }
    }

    pub fn to_vec(&self, num_tools: usize) -> Vec<i32> {
        match self {
            ToolArray::Inline(arr) => arr[..num_tools.min(8)].iter().map(|&x| x as i32).collect(),
            ToolArray::Heap(slice) => slice[..num_tools.min(slice.len())].to_vec(),
        }
    }
}

/// Fast 8-bit chunked lookup table for remaining sum over `done` masks.
#[derive(Clone, Debug)]
pub struct ChunkSumTable {
    pub total: i64,
    pub tables: Box<[[i64; 256]]>,
}

impl ChunkSumTable {
    pub fn from_values(vals: &[i64]) -> Self {
        let mut total = 0i64;
        for &v in vals {
            total += v;
        }
        if total == 0 || vals.is_empty() {
            return Self {
                total: 0,
                tables: Box::new([]),
            };
        }
        let mut tables = Vec::with_capacity(vals.len().div_ceil(8));
        for chunk in vals.chunks(8) {
            let mut tbl = [0i64; 256];
            for mask in 1usize..256 {
                let lsb = mask.trailing_zeros() as usize;
                let v = if lsb < chunk.len() { chunk[lsb] } else { 0 };
                tbl[mask] = tbl[mask ^ (1 << lsb)] + v;
            }
            tables.push(tbl);
        }
        Self {
            total,
            tables: tables.into_boxed_slice(),
        }
    }

    #[inline]
    pub fn remaining<B: BitSet>(&self, done: &B) -> i64 {
        if self.total == 0 {
            return 0;
        }
        let mut rem = self.total;
        let words = done.words();
        for (ti, tbl) in self.tables.iter().enumerate() {
            let wi = ti >> 3;
            if wi >= words.len() {
                break;
            }
            let b = ((words[wi] >> ((ti & 7) << 3)) & 0xff) as usize;
            if b != 0 {
                rem -= tbl[b];
            }
        }
        rem
    }

    #[inline]
    pub fn remaining_or<B: BitSet>(&self, done: &B, extra: &B) -> i64 {
        if self.total == 0 {
            return 0;
        }
        let mut rem = self.total;
        let dw = done.words();
        let ew = extra.words();
        for (ti, tbl) in self.tables.iter().enumerate() {
            let wi = ti >> 3;
            if wi >= dw.len() {
                break;
            }
            let combined = dw[wi] | ew[wi];
            let b = ((combined >> ((ti & 7) << 3)) & 0xff) as usize;
            if b != 0 {
                rem -= tbl[b];
            }
        }
        rem
    }
}

#[derive(Clone, Debug)]
pub struct MonsterTypeData<B: BitSet> {
    pub enemy: EnemyData,
    pub mask: B,
    pub total_count: u32,
    pub final_loss: i64,
    pub rank_losses: Box<[i64]>,
    pub has_mandatory: bool,
}

/// Pure-Rust Send+Sync search state.
#[derive(Clone, PartialEq, Eq, Debug)]
pub struct StateCore<B: BitSet> {
    pub hp: i64,
    pub attack: i64,
    pub defense: i64,
    pub ward: i64,
    pub xp: i64,
    pub gold: i64,
    pub lp: i64,
    pub at_cell: u32,
    pub rank: u32,
    pub keys: KeyArray,
    pub shop_counts: ShopCountArray,
    pub tools: ToolArray,
    pub equips: Option<Box<[(i64, i64, i64)]>>,
    pub done: B,
}

/// Precompiled flat static-tower tables, strictly Send + Sync with zero Python references.
pub struct TowerCore<B: BitSet> {
    pub num_events: usize,
    pub num_groups: usize,
    pub words: usize,
    pub num_keys: usize,
    pub num_counters: usize,
    pub num_equip_slots: usize,
    pub num_tool_slots: usize,
    pub event_bytes: usize,
    pub group_bytes: usize,

    pub difficulty: Difficulty,
    pub use_ward: bool,
    pub zero_keys_on_exit: bool,
    pub is_symmetric: bool,
    pub has_complex_blocked: bool,
    pub boss_index: Option<usize>,
    pub exit_cell: u32,

    pub is_full_clear: bool,
    pub relaxed_keys: bool,
    pub has_shops: bool,
    pub has_tolls: bool,
    pub has_xp_shops: bool,
    pub has_gold_shops: bool,
    pub has_lp_shops: bool,
    pub has_key_sell_shops: bool,
    pub has_nonmonotone_traits: bool,
    pub total_work: usize,
    pub init_attack: i64,
    pub init_defense: i64,
    pub init_ward: i64,
    pub init_keys: Box<[i32]>,
    pub init_shop_counts: Box<[u32]>,
    pub final_stats: (i64, i64, i64),
    pub boss_final_loss: i64,
    pub monotone_growth: bool,
    pub rank_caps: Box<[(i64, i64, i64)]>,
    pub base_rank: u32,
    pub best_hp_per_gold: f64,
    pub best_hp_per_xp: f64,
    pub best_hp_per_lp: f64,
    pub max_toll: i64,
    pub def_scale: f64,
    pub min_shop_cost: [i64; 3],
    pub max_pure_hp_buy: i64,

    pub events: Box<[EventKindData]>,
    pub event_prereqs: Box<[Option<B>]>,
    pub enemy_mutations: Box<[Box<[(usize, EnemyData)]>]>,
    pub growth: Box<[(i64, i64, i64, i64)]>,
    pub shops: Box<[ShopData]>,

    pub required: B,
    pub sentries: B,
    pub edges: Box<[B]>,
    pub group_contact_mask: Box<[B]>,
    pub group_contacts_list: Box<[Box<[u32]>]>,
    pub event_group: Box<[i32]>,
    pub event_block_bit: Box<[B]>,
    pub single_blockers: Box<[(usize, B)]>,
    pub extra_blocked: Box<[(usize, B)]>,
    pub gate_grp: Option<usize>,
    pub cell_to_group: Box<[i32]>,
    pub adj_origins: Box<[Box<[(usize, u32)]>]>,
    pub shop_vis_mask: Box<[B]>,
    pub shop_unlock_mask: Box<[Option<B>]>,
    pub all_shop_vis_mask: B,
    pub shop_adj_origins: Box<[Box<[(usize, u32)]>]>,
    pub group_shops: Box<[Box<[u16]>]>,
    pub group_ever_contacts: Option<Box<[B]>>,

    pub asym_src_mask: B,
    pub perm_src_mask: B,
    pub asym_reqs: Box<[(usize, Option<B>)]>,

    pub monster_mask: B,
    pub req_monster_mask: B,
    pub gem_mask: B,
    pub hp_mask: B,
    pub key_mask: B,
    pub door_mask: B,
    pub toll_mask: B,
    pub item_mask: B,
    pub work_mask: B,
    pub prereq_sources: B,
    pub mandatory_monsters: B,
    pub goal_guard_mask: B,
    pub boss_mask: B,
    pub mutated_monster_mask: B,
    pub scale_mask: B,
    pub paid_trade_mask: B,
    pub vampire_mask: B,
    pub leaf_hp_mask: B,
    pub collect_skip_mask: B,
    pub free_item_mask: B,
    pub other_free_mask: B,

    pub doors_by_color: Box<[B]>,
    pub mandatory_by_color: Box<[B]>,
    pub opt_door_masks: Box<[B]>,
    pub disjoint_cuts: Box<[Box<[B]>]>,
    pub buyable_key_colors: Box<[bool]>,
    pub check_key_colors: Box<[usize]>,
    pub unbuyable_scarce_keys: Box<[usize]>,

    pub hp_sum: ChunkSumTable,
    pub leaf_hp_sum: ChunkSumTable,
    pub xp_sum: ChunkSumTable,
    pub gold_sum: ChunkSumTable,
    pub loss_sum: ChunkSumTable,
    pub key_sums: Box<[ChunkSumTable]>,
    pub min_gold_key_price: Box<[i64]>,
    pub buyable_gold_key_colors: Box<[usize]>,

    pub monster_groups: Box<[(EnemyData, B)]>,
    pub monster_types: Box<[MonsterTypeData<B>]>,
    pub req_monster_total: u32,
    pub boss_is_monster: bool,

    pub goal_dist_tiers: Box<[(i32, B)]>,
    pub goal_d0: i32,
    pub goal_fallback_d: i32,

    pub dead_end_opt_mask: B,
    pub dead_end_pocket_hp: Box<[i64]>,
    pub dead_end_pocket_gold: Box<[i64]>,
    pub dead_end_pocket_xp: Box<[i64]>,
    pub npv_hp_per_gold: f64,
    pub npv_hp_per_xp: f64,
    pub npv_hp_per_stat: f64,
    pub bucket_mask: B,

    pub cell_floors: Box<[i32]>,
    pub floor_vis_masks: Box<[(i32, B)]>,
    pub step_into_trigger_mask: B,
    pub step_into_item_mask: B,
    pub step_into_cells: Box<[u32]>,
    pub event_dests: Box<[Option<u32>]>,
    pub dest_event_mask: B,
    pub event_forbid_prereqs: Box<[Option<B>]>,
    pub forbid_list: Box<[(usize, B)]>,
    pub temp_lock_group_rules: Box<[(usize, B, B)]>,
    pub blocked_any: Box<[(usize, B)]>,
    pub atk_double_rules: Box<[(B, B)]>,
    pub has_dynamic_reach: bool,
    pub has_stat_reset_or_pct: bool,
    pub escalating_cids: Box<[usize]>,
}

impl<B: BitSet> TowerCore<B> {
    #[inline]
    pub fn effective_attack_vs(&self, index: usize, attack: i64, done: &B) -> i64 {
        let mut eff = attack;
        for (imask, tmask) in self.atk_double_rules.iter() {
            if tmask.test(index) && done.intersects(imask) {
                eff = eff.saturating_mul(2);
            }
        }
        eff
    }

    #[inline]
    pub fn escalating_buy_sum(&self, sc: &ShopCountArray) -> u32 {
        let mut s = 0u32;
        for &cid in self.escalating_cids.iter() {
            s = s.saturating_add(sc.get(cid));
        }
        s
    }

    #[inline]
    pub fn total_keys(&self, keys: &KeyArray) -> i32 {
        let mut s = 0i32;
        for c in 0..self.num_keys {
            s = s.saturating_add(keys.get(c));
        }
        s
    }
    #[inline]
    pub fn rem_potions(&self, done: &B) -> i64 {
        self.hp_sum.remaining(done)
    }

    #[inline]
    pub fn rem_leaf_potions(&self, done: &B) -> i64 {
        self.leaf_hp_sum.remaining(done)
    }

    #[inline]
    pub fn rem_xp(&self, done: &B) -> i64 {
        self.xp_sum.remaining(done)
    }

    #[inline]
    pub fn rem_gold(&self, done: &B) -> i64 {
        self.gold_sum.remaining(done)
    }

    #[inline]
    pub fn min_buyable_key_gold(&self, state: &StateCore<B>) -> i64 {
        if self.relaxed_keys || self.buyable_gold_key_colors.is_empty() {
            return 0;
        }
        let mut need_gold: i64 = 0;
        for &c in self.buyable_gold_key_colors.iter() {
            let mut need = self.mandatory_by_color[c].count_and_not(&state.done) as i64;
            for cut_mask in self.disjoint_cuts[c].iter() {
                if !state.done.intersects(cut_mask) {
                    need += 1;
                }
            }
            if need <= 0 {
                continue;
            }
            let avail = state.keys.get(c) as i64 + self.key_sums[c].remaining(&state.done);
            if avail < need {
                need_gold = need_gold
                    .saturating_add((need - avail).saturating_mul(self.min_gold_key_price[c]));
            }
        }
        need_gold
    }

    #[inline]
    pub fn gold_feasible_for_keys(&self, state: &StateCore<B>) -> bool {
        let need_gold = self.min_buyable_key_gold(state);
        if need_gold <= 0 {
            return true;
        }
        state.gold.saturating_add(self.rem_gold(&state.done)) >= need_gold
    }

    #[inline]
    pub fn rem_keys(&self, done: &B, color: usize) -> i64 {
        if color < self.key_sums.len() {
            self.key_sums[color].remaining(done)
        } else {
            0
        }
    }

    #[inline]
    pub fn keys_feasible(&self, state: &StateCore<B>) -> bool {
        if self.relaxed_keys
            || (self.check_key_colors.is_empty() && self.buyable_gold_key_colors.is_empty())
        {
            return true;
        }
        for &c in self.check_key_colors.iter() {
            let mut need = self.mandatory_by_color[c].count_and_not(&state.done) as i64;
            for cut_mask in self.disjoint_cuts[c].iter() {
                if !state.done.intersects(cut_mask) {
                    need += 1;
                }
            }
            let have = state.keys.get(c) as i64;
            if have >= need {
                continue;
            }
            let avail = have + self.key_sums[c].remaining(&state.done);
            if avail < need {
                return false;
            }
        }
        self.gold_feasible_for_keys(state)
    }

    #[inline]
    pub fn keys_spare(&self, state: &StateCore<B>) -> Option<KeyArray> {
        if self.relaxed_keys {
            return Some(state.keys.clone());
        }
        let mut spares = KeyArray::from_slice(&[], self.num_keys);
        for c in 0..self.num_keys {
            let avail = state.keys.get(c) as i64 + self.key_sums[c].remaining(&state.done);
            let mut need = self.mandatory_by_color[c].count_and_not(&state.done) as i64;
            for cut_mask in self.disjoint_cuts[c].iter() {
                if !state.done.intersects(cut_mask) {
                    need += 1;
                }
            }
            let mut spare = avail - need;
            if spare < 0 {
                if c < self.buyable_key_colors.len() && self.buyable_key_colors[c] {
                    spare = 0;
                } else {
                    return None;
                }
            }
            spares.set(c, spare as i32);
        }
        if !self.gold_feasible_for_keys(state) {
            return None;
        }
        Some(spares)
    }

    #[inline]
    pub fn is_unlocking(&self, done: &B, vis: &B, contact_mask: &B, idx: usize) -> bool {
        if self.sentries.test(idx) || self.toll_mask.test(idx) || self.prereq_sources.test(idx) {
            return true;
        }
        let g = self.event_group[idx];
        if g < 0 {
            return false;
        }
        let gu = g as usize;
        if self.edges[gu].intersects_not(vis) {
            return true;
        }
        if self.has_shops {
            for &si in self.group_shops[gu].iter() {
                if !self.is_shop_avail(vis, done, si as usize) {
                    return true;
                }
            }
        }
        let gcm = self.group_contact_mask[gu].words();
        let dw = done.words();
        let cw = contact_mask.words();
        for i in 0..gcm.len() {
            if (gcm[i] & !(dw[i] | cw[i])) != 0 {
                return true;
            }
        }
        false
    }

    #[inline]
    pub fn is_shop_avail(&self, vis: &B, done: &B, shop_idx: usize) -> bool {
        if let Some(ref req) = self.shop_unlock_mask[shop_idx] {
            if req.intersects_not(done) {
                return false;
            }
        }
        vis.intersects(&self.shop_vis_mask[shop_idx])
    }

    #[inline]
    pub fn pick_shop_origin(&self, vis: &B, shop_idx: usize, cur_cell: u32) -> Option<u32> {
        if self.shops[shop_idx].remote {
            return Some(cur_cell);
        }
        for &(grp, cell_id) in self.shop_adj_origins[shop_idx].iter() {
            if vis.test(grp) {
                return Some(cell_id);
            }
        }
        None
    }

    pub fn max_rank_copies(
        &self,
        state: &StateCore<B>,
        rem_xp: i64,
        mt_xp: i64,
        cnt: u32,
        out: &mut Vec<(u32, usize)>,
    ) {
        out.clear();
        let max_r = self.growth.len();
        let sr = state.rank as usize;
        if !self.monotone_growth || sr >= max_r {
            out.push((cnt, max_r));
            return;
        }
        if mt_xp <= 0 {
            let mut need = 0i64;
            let mut best_r = sr;
            for r in (sr + 1)..=max_r {
                need += self.growth[r - 1].0;
                if rem_xp < need - state.xp {
                    break;
                }
                best_r = r;
            }
            out.push((cnt, best_r));
            return;
        }
        let mut need = 0i64;
        let mut prev_after = cnt as i64;
        for r in (sr + 1)..=max_r {
            need += self.growth[r - 1].0;
            let slack = rem_xp - (need - state.xp);
            let after_r = if slack < 0 {
                0
            } else {
                (cnt as i64).min(slack.div_euclid(mt_xp))
            };
            let must = prev_after - after_r;
            if must > 0 {
                out.push((must as u32, r - 1));
            }
            prev_after = after_r;
            if prev_after == 0 {
                break;
            }
        }
        if prev_after > 0 {
            out.push((prev_after as u32, max_r));
        }
    }

    pub fn min_rem_loss_state(&self, state: &StateCore<B>) -> i64 {
        if !self.monotone_growth || self.growth.is_empty() {
            return self.loss_sum.remaining(&state.done);
        }
        let rem_xp = self.rem_xp(&state.done);
        let mut loss = 0i64;
        let mut tmp_groups = Vec::with_capacity(self.growth.len() + 1);
        for mt in self.monster_types.iter() {
            if !mt.has_mandatory {
                continue;
            }
            let cnt = self.mandatory_monsters.count_and_not2(&mt.mask, &state.done);
            if cnt == 0 {
                continue;
            }
            self.max_rank_copies(state, rem_xp, mt.enemy.xp, cnt, &mut tmp_groups);
            for &(c_num, mr) in &tmp_groups {
                let cap_idx = mr.saturating_sub(self.base_rank as usize);
                let rl = mt.rank_losses.get(cap_idx).copied().unwrap_or(1_000_000_000);
                loss += (c_num as i64) * rl;
            }
        }
        if !state.done.intersects(&self.boss_mask) {
            loss += self.boss_final_loss;
        }
        loss
    }

    #[inline]
    pub fn exit_hp_bound(&self, state: &StateCore<B>, unreachable_hp: &B) -> i64 {
        if state.at_cell == self.exit_cell {
            return state.hp;
        }
        state.hp + self.hp_sum.remaining_or(&state.done, unreachable_hp) - self.min_rem_loss_state(state)
    }

    #[inline]
    pub fn min_goal_dist(&self, vis: &B) -> i32 {
        for (d, mask) in self.goal_dist_tiers.iter() {
            if vis.intersects(mask) {
                return *d;
            }
        }
        self.goal_fallback_d
    }

    #[inline]
    pub fn max_vis_floor(&self, vis: &B) -> i32 {
        for (fl, mask) in self.floor_vis_masks.iter() {
            if vis.intersects(mask) {
                return *fl;
            }
        }
        0
    }

    #[inline]
    pub fn has_shop_funds(&self, state: &StateCore<B>) -> bool {
        (self.has_gold_shops && state.gold > 0)
            || (self.has_xp_shops && state.xp > 0)
            || (self.has_lp_shops && state.lp > 0)
    }

    #[inline]
    pub fn shop_balance(&self, state: &StateCore<B>, currency: ShopCurrency) -> i64 {
        match currency {
            ShopCurrency::Gold => state.gold,
            ShopCurrency::Xp => state.xp,
            ShopCurrency::Lp => state.lp,
        }
    }

    #[inline]
    pub fn effective_enemy<'a>(&'a self, index: usize, done: &B) -> Option<&'a EnemyData> {
        let mut cur = match &self.events[index] {
            EventKindData::Monster(e) => e,
            _ => return None,
        };
        if let Some(muts) = self.enemy_mutations.get(index) {
            for (trig_idx, mutated) in muts.iter() {
                if done.test(*trig_idx) {
                    cur = mutated;
                }
            }
        }
        Some(cur)
    }

    #[inline]
    pub fn boss_eval_enemy<'a>(&'a self) -> Option<&'a EnemyData> {
        let bi = self.boss_index?;
        let base = match &self.events[bi] {
            EventKindData::Monster(e) => e,
            _ => return None,
        };
        let mut eff = base;
        if let Some(muts) = self.enemy_mutations.get(bi) {
            for (_, mutated) in muts.iter() {
                if is_weakening_enemy_mutation(base, mutated) {
                    eff = mutated;
                }
            }
        }
        Some(eff)
    }

    #[inline]
    pub fn boss_loss_at_stats(&self, atk: i64, def: i64, ward: i64) -> Option<i64> {
        if let Some(enemy) = self.boss_eval_enemy() {
            return battle_loss_enemy(enemy, atk, def, ward, self.use_ward, self.difficulty, 0);
        }
        None
    }
}

fn is_weakening_enemy_mutation(old_e: &EnemyData, new_e: &EnemyData) -> bool {
    let magic_rank = |m: MagicKind| -> f64 {
        match m {
            MagicKind::None => 0.0,
            MagicKind::Ratio(r) => r,
            MagicKind::Full => 1.0,
        }
    };
    if (new_e.has_extra || old_e.has_extra)
        && (new_e.break_armor > old_e.break_armor
            || new_e.counter_ratio > old_e.counter_ratio
            || new_e.counter_mode > old_e.counter_mode
            || new_e.purge_ratio > old_e.purge_ratio
            || new_e.fixed_dmg > old_e.fixed_dmg)
    {
        return false;
    }
    if new_e.hp > old_e.hp
        || new_e.attack > old_e.attack
        || new_e.defense > old_e.defense
        || new_e.xp < old_e.xp
        || new_e.gold < old_e.gold
        || new_e.first > old_e.first
        || magic_rank(new_e.magic) > magic_rank(old_e.magic)
        || new_e.hits > old_e.hits
        || new_e.solid_gap > old_e.solid_gap
        || new_e.vampire_ratio > old_e.vampire_ratio
        || (new_e.vampire_add && !old_e.vampire_add)
    {
        return false;
    }
    new_e.hp < old_e.hp || new_e.attack < old_e.attack || new_e.defense < old_e.defense
}

pub enum TowerEngine {
    B256(TowerCore<FixedBits<4>>),
    B512(TowerCore<FixedBits<8>>),
    B1024(TowerCore<FixedBits<16>>),
    B2048(TowerCore<FixedBits<32>>),
    B4096(TowerCore<FixedBits<64>>),
    BDyn(TowerCore<DynBits>),
}

// Compile-time enforcement that all pure-Rust kernels remain Send + Sync for Phase R3 rayon.
const _: fn() = || {
    fn assert_send_sync<T: Send + Sync>() {}
    assert_send_sync::<TowerEngine>();
    assert_send_sync::<StateCore<FixedBits<4>>>();
    assert_send_sync::<StateCore<FixedBits<32>>>();
    assert_send_sync::<StateCore<FixedBits<64>>>();
    assert_send_sync::<StateCore<DynBits>>();
};

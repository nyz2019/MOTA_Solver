use crate::bitset::{BitSet, DynBits, FixedBits};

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
            KeyArray::Inline(arr) => arr[idx] += delta,
            KeyArray::Heap(slice) => slice[idx] += delta,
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
    pub event_bytes: usize,
    pub group_bytes: usize,

    pub difficulty: Difficulty,
    pub use_ward: bool,
    pub zero_keys_on_exit: bool,
    pub is_symmetric: bool,
    pub has_complex_blocked: bool,
    pub boss_index: Option<usize>,
    pub exit_cell: u32,

    pub events: Box<[EventKindData]>,
    pub event_prereqs: Box<[Option<B>]>,
    pub growth: Box<[(i64, i64, i64, i64)]>,
    pub shops: Box<[ShopData]>,

    pub required: B,
    pub sentries: B,
    pub edges: Box<[B]>,
    pub group_contact_mask: Box<[B]>,
    pub event_group: Box<[i32]>,
    pub event_block_bit: Box<[B]>,
    pub single_blockers: Box<[(usize, B)]>,
    pub extra_blocked: Box<[(usize, B)]>,
    pub gate_grp: Option<usize>,
    pub cell_to_group: Box<[i32]>,
    pub adj_origins: Box<[Box<[(usize, u32)]>]>,

    pub asym_src_mask: B,
    pub perm_src_mask: B,
    pub asym_reqs: Box<[(usize, Option<B>)]>,

    pub collect_skip_mask: B,
    pub free_item_mask: B,
    pub other_free_mask: B,
    pub monster_groups: Box<[(EnemyData, B)]>,
}

pub enum TowerEngine {
    B256(TowerCore<FixedBits<4>>),
    B512(TowerCore<FixedBits<8>>),
    B1024(TowerCore<FixedBits<16>>),
    B2048(TowerCore<FixedBits<32>>),
    BDyn(TowerCore<DynBits>),
}

// Compile-time enforcement that all pure-Rust kernels remain Send + Sync for Phase R3 rayon.
const _: fn() = || {
    fn assert_send_sync<T: Send + Sync>() {}
    assert_send_sync::<TowerEngine>();
    assert_send_sync::<StateCore<FixedBits<4>>>();
    assert_send_sync::<StateCore<FixedBits<32>>>();
    assert_send_sync::<StateCore<DynBits>>();
};

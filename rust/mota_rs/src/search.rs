use crate::bitset::BitSet;
use crate::heuristic::{HeuristicRuntime, HeuristicSpec};
use crate::model::{
    EventKindData, KeyArray, MagicKind, ShopCountArray, ShopCurrency, StateCore, ToolArray,
    TowerCore,
};
use rayon::prelude::*;
use rustc_hash::{FxHashMap, FxHashSet};
use std::cmp::Ordering;
use std::collections::BinaryHeap;
use std::time::{Duration, Instant};

const PAR_EXPAND_THRESHOLD: usize = 32;
const PAR_EXPAND_CHUNK: usize = 1024;
const PAR_MAX_TASKS: usize = 16;
const PAR_SHOP_THRESHOLD: usize = 32;
const PAR_SCORE_THRESHOLD: usize = 64;
const LOCAL_TRACE_BIT: u32 = 1u32 << 31;

const _: () = {
    // Compile-time check that TraceNode stays 8 bytes.
    assert!(std::mem::size_of::<TraceNode>() == 8);
};

#[derive(Clone, Copy, Debug)]
pub struct TraceNode {
    pub parent: u32,
    pub action_packed: u32, // u32::MAX = root; bit31=0 => event idx; bit31=1 => shop (si<<16)|oi
}

trait TraceSink {
    fn push_trace(&mut self, node: TraceNode) -> u32;
}

impl TraceSink for Vec<TraceNode> {
    #[inline]
    fn push_trace(&mut self, node: TraceNode) -> u32 {
        let id = self.len() as u32;
        self.push(node);
        id
    }
}

#[derive(Default)]
struct LocalTraceBuf {
    nodes: Vec<TraceNode>,
}

impl TraceSink for LocalTraceBuf {
    #[inline]
    fn push_trace(&mut self, node: TraceNode) -> u32 {
        let id = self.nodes.len() as u32;
        self.nodes.push(node);
        LOCAL_TRACE_BIT | id
    }
}

impl LocalTraceBuf {
    #[inline]
    fn flush_into(self, global: &mut Vec<TraceNode>) -> u32 {
        let base = global.len() as u32;
        global.reserve(self.nodes.len());
        for mut tn in self.nodes {
            if tn.parent != u32::MAX && (tn.parent & LOCAL_TRACE_BIT) != 0 {
                tn.parent = base + (tn.parent & !LOCAL_TRACE_BIT);
            }
            global.push(tn);
        }
        base
    }
}

#[inline]
fn remap_tid(tid: u32, base: u32) -> u32 {
    if tid != u32::MAX && (tid & LOCAL_TRACE_BIT) != 0 {
        base + (tid & !LOCAL_TRACE_BIT)
    } else {
        tid
    }
}

impl TraceNode {
    #[inline]
    pub fn root() -> Self {
        Self::root_idx(0)
    }

    #[inline]
    pub fn root_idx(seed_idx: u32) -> Self {
        Self {
            parent: u32::MAX,
            action_packed: u32::MAX - seed_idx,
        }
    }

    #[inline]
    pub fn event(parent: u32, idx: usize) -> Self {
        Self {
            parent,
            action_packed: idx as u32,
        }
    }

    #[inline]
    pub fn shop(parent: u32, shop_idx: usize, opt_idx: usize) -> Self {
        Self {
            parent,
            action_packed: (1u32 << 31) | (((shop_idx as u32) & 0x7fff) << 16) | ((opt_idx as u32) & 0xffff),
        }
    }

    #[inline]
    pub fn decode_path_with_root(nodes: &[TraceNode], mut id: u32) -> (u32, Vec<(u8, u32, u32)>) {
        let mut out = Vec::new();
        let mut seed_idx = 0u32;
        while id != u32::MAX {
            let n = nodes[id as usize];
            if n.parent == u32::MAX {
                seed_idx = u32::MAX - n.action_packed;
                break;
            }
            if (n.action_packed >> 31) == 0 {
                out.push((0, n.action_packed, 0));
            } else {
                let si = (n.action_packed >> 16) & 0x7fff;
                let oi = n.action_packed & 0xffff;
                out.push((1, si, oi));
            }
            id = n.parent;
        }
        out.reverse();
        (seed_idx, out)
    }

    #[inline]
    pub fn decode_path(nodes: &[TraceNode], id: u32) -> Vec<(u8, u32, u32)> {
        Self::decode_path_with_root(nodes, id).1
    }
}

#[derive(Clone, Debug, Default)]
pub struct SearchDiag {
    pub bucket_nodes_expanded: Vec<u64>,
    pub bucket_beam_dropped: Vec<u64>,
    pub pareto_group_sizes: [u64; 6],
    pub max_bucket_progress: usize,
    pub buckets_visited: u64,
    pub nodes_expanded: u64,
    pub beam_truncated_count: u64,
    pub beam_dropped: u64,
    pub shop_expansions: u64,
    pub shop_gold_expansions: u64,
    pub shop_xp_expansions: u64,
    pub shop_lp_expansions: u64,
    pub shop_candidates_generated: u64,
    pub shop_candidates_pruned: u64,
    pub shop_options_pruned: u64,
    pub shop_beam_ns: u64,
    pub shop_buys: u64,
    pub shop_rescue_calls: u64,
    pub shop_cashout_calls: u64,
    pub shop_cashout_pops: u64,
    pub currency_pareto_dropped: u64,
    pub dominated_pruned: u64,
    pub key_feasibility_pruned: u64,
    pub hp_bound_pruned: u64,
    pub dead_end_pruned: u64,
    pub no_unlocking: u64,
    pub unbreakable: u64,
    pub lethal_loss: u64,
    pub boss_blocked: u64,
    pub deadline_hit: u64,
}

impl SearchDiag {
    fn ensure_bucket(&mut self, b: usize) {
        if b >= self.bucket_nodes_expanded.len() {
            let nl = b + 1;
            self.bucket_nodes_expanded.resize(nl, 0);
            self.bucket_beam_dropped.resize(nl, 0);
        }
    }

    fn merge_from(&mut self, other: &SearchDiag) {
        self.shop_expansions += other.shop_expansions;
        self.shop_gold_expansions += other.shop_gold_expansions;
        self.shop_xp_expansions += other.shop_xp_expansions;
        self.shop_lp_expansions += other.shop_lp_expansions;
        self.shop_candidates_generated += other.shop_candidates_generated;
        self.shop_candidates_pruned += other.shop_candidates_pruned;
        self.shop_options_pruned += other.shop_options_pruned;
        self.shop_beam_ns += other.shop_beam_ns;
        self.shop_buys += other.shop_buys;
        self.shop_rescue_calls += other.shop_rescue_calls;
        self.shop_cashout_calls += other.shop_cashout_calls;
        self.shop_cashout_pops += other.shop_cashout_pops;
        self.currency_pareto_dropped += other.currency_pareto_dropped;
        self.dominated_pruned += other.dominated_pruned;
        self.key_feasibility_pruned += other.key_feasibility_pruned;
        self.hp_bound_pruned += other.hp_bound_pruned;
        self.dead_end_pruned += other.dead_end_pruned;
        self.no_unlocking += other.no_unlocking;
        self.unbreakable += other.unbreakable;
        self.lethal_loss += other.lethal_loss;
        self.boss_blocked += other.boss_blocked;
    }
}

pub struct SearchConfig<B: BitSet> {
    pub width: usize,
    pub allowed_door_mask: B,
    pub extra_door_mask: B,
    pub extra_doors: u32,
    pub allowed_event_mask: Option<B>,
    pub target_done: Option<B>,
    pub target_comp: Option<B>,
    pub enable_macros: bool,
    pub stop_on_first: bool,
    pub lazy_hp: bool,
    pub allow_hp_buys: bool,
    pub goal_progress_bonus: f64,
    pub hp_bound_gt: Option<i64>,
    pub deadline_secs: Option<f64>,
    pub macro_cap_frac_override: Option<f64>,
    pub diversity_mode: u8,
    pub score_mode: u8,
    pub defer_hp_buys: bool,
    pub target_req_mask: Option<B>,
    pub target_any_mask: Option<B>,
    pub require_vis_mask: Option<B>,
    pub min_total_keys: i32,
    pub shop_bucketing: bool,
    pub want_anchors: bool,
    pub heur_spec: HeuristicSpec,
}

#[inline]
fn exit_rank<B: BitSet>(core: &TowerCore<B>, st: &StateCore<B>, score_mode: u8) -> (i64, i64) {
    target_rank(core, st, score_mode, false)
}

#[inline]
fn target_rank<B: BitSet>(
    core: &TowerCore<B>,
    st: &StateCore<B>,
    score_mode: u8,
    is_milestone: bool,
) -> (i64, i64) {
    if score_mode == 1 {
        (st.attack + st.defense, st.hp)
    } else if is_milestone {
        let wealth_hp = st.hp
            + (st.gold as f64 * core.best_hp_per_gold) as i64
            + (st.xp as f64 * core.best_hp_per_xp) as i64
            + (st.lp as f64 * core.best_hp_per_lp) as i64;
        (wealth_hp, st.attack + st.defense)
    } else {
        (st.hp, 0)
    }
}

#[inline]
fn better_near<B: BitSet>(
    score_mode: u8,
    req_cnt: u32,
    st: &StateCore<B>,
    best_req: u32,
    best_st: &StateCore<B>,
) -> bool {
    if score_mode == 1 {
        (req_cnt, st.attack + st.defense, st.hp)
            > (best_req, best_st.attack + best_st.defense, best_st.hp)
    } else {
        (req_cnt, st.hp) > (best_req, best_st.hp)
    }
}

pub struct SearchOutcome<B: BitSet> {
    pub sol_seed_idx: u32,
    pub sol_actions: Option<Vec<(u8, u32, u32)>>,
    pub sol_hp: Option<i64>,
    pub near_seed_idx: u32,
    pub near_actions: Option<Vec<(u8, u32, u32)>>,
    pub near_hp: Option<i64>,
    pub near_state: Option<StateCore<B>>,
    pub extra_solutions: Vec<(u32, Vec<(u8, u32, u32)>, i64)>,
    pub anchors: Vec<(f64, u32, Vec<(u8, u32, u32)>)>,
    pub expanded: u64,
    pub diag: SearchDiag,
}

#[derive(Clone)]
struct BeamEntry<B: BitSet> {
    trace_id: u32,
    seq_id: u64,
    state: StateCore<B>,
    vis: B,
    rc: B,
    blk: B,
    spares: KeyArray,
}

#[derive(Clone, PartialEq, Eq, Hash)]
struct ParetoKey<B: BitSet> {
    done: B,
    vis: B,
    attack: i64,
    defense: i64,
    ward: i64,
    keys: KeyArray,
    shop_counts: ShopCountArray,
    tools: ToolArray,
    rank_key: u32,
}

#[derive(Clone, PartialEq, Eq, Hash)]
enum PlainKey<B: BitSet> {
    Simple(B, B),
    Rich {
        done: B,
        vis: B,
        attack: i64,
        defense: i64,
        ward: i64,
        rank: u32,
        xp: i64,
        keys: KeyArray,
        tools: ToolArray,
    },
}

#[inline]
fn make_pareto_key<B: BitSet>(core: &TowerCore<B>, st: &StateCore<B>, vis: &B) -> ParetoKey<B> {
    ParetoKey {
        done: st.done.clone(),
        vis: vis.clone(),
        attack: st.attack,
        defense: st.defense,
        ward: st.ward,
        keys: st.keys.clone(),
        shop_counts: st.shop_counts.clone(),
        tools: st.tools.clone(),
        rank_key: if core.has_xp_shops { st.rank } else { 0 },
    }
}

#[inline]
fn make_plain_key<B: BitSet>(core: &TowerCore<B>, st: &StateCore<B>, vis: &B) -> PlainKey<B> {
    if core.num_tool_slots > 0 || core.has_stat_reset_or_pct {
        PlainKey::Rich {
            done: st.done.clone(),
            vis: vis.clone(),
            attack: st.attack,
            defense: st.defense,
            ward: st.ward,
            rank: st.rank,
            xp: st.xp,
            keys: st.keys.clone(),
            tools: st.tools.clone(),
        }
    } else {
        PlainKey::Simple(st.done.clone(), vis.clone())
    }
}

#[derive(Clone, PartialEq, Eq, Hash)]
enum BeamSig<B: BitSet> {
    Plain(i32, B),
    Shop(i32, B, i8, bool, u8, u16),
}

struct CashoutNode<B: BitSet> {
    score: f64,
    uid: u64,
    last_pair_idx: isize,
    state: StateCore<B>,
    trace_id: u32,
}

impl<B: BitSet> PartialEq for CashoutNode<B> {
    fn eq(&self, other: &Self) -> bool {
        self.uid == other.uid && self.score.total_cmp(&other.score) == Ordering::Equal
    }
}
impl<B: BitSet> Eq for CashoutNode<B> {}
impl<B: BitSet> PartialOrd for CashoutNode<B> {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}
impl<B: BitSet> Ord for CashoutNode<B> {
    fn cmp(&self, other: &Self) -> Ordering {
        // Max score pops first; tie-break by smallest uid (matching Python min-heap (-score, uid)).
        self.score
            .total_cmp(&other.score)
            .then_with(|| other.uid.cmp(&self.uid))
    }
}

#[inline]
fn push_trace_chain<B: BitSet, T: TraceSink>(
    traces: &mut T,
    mut parent: u32,
    core: &TowerCore<B>,
    state: StateCore<B>,
    vis: B,
    rc: B,
    blk: B,
    allowed_mask: Option<&B>,
    defer_leaf_hp_enabled: bool,
) -> (u32, StateCore<B>, B, B, B) {
    let (ns, nv, nrc, nblk, taken) =
        core.collect_free(state, vis, rc, blk, allowed_mask, defer_leaf_hp_enabled);
    for idx in taken {
        parent = traces.push_trace(TraceNode::event(parent, idx as usize));
    }
    (parent, ns, nv, nrc, nblk)
}

fn retain_currency_pareto<B: BitSet>(
    entries: &mut Vec<BeamEntry<B>>,
    candidate: BeamEntry<B>,
    use_xp: bool,
    use_lp: bool,
) -> isize {
    let before = entries.len();
    if entries.is_empty() {
        entries.push(candidate);
        return 0;
    }

    let dominates = |left: &StateCore<B>, right: &StateCore<B>| -> bool {
        left.hp >= right.hp
            && left.gold >= right.gold
            && (!use_xp || left.xp >= right.xp)
            && (!use_lp || left.lp >= right.lp)
    };

    for e in entries.iter() {
        if dominates(&e.state, &candidate.state) {
            return 1; // candidate dropped cleanly
        }
    }

    let mut kept: Vec<BeamEntry<B>> = Vec::with_capacity(entries.len() + 1);
    for e in entries.drain(..) {
        if !dominates(&candidate.state, &e.state) {
            kept.push(e);
        }
    }
    kept.push(candidate);

    let dimensions = 2 + usize::from(use_xp) + usize::from(use_lp);
    let max_len = dimensions + usize::from(dimensions > 2);
    if kept.len() <= max_len {
        *entries = kept;
        return 1 + before as isize - entries.len() as isize;
    }

    let balance_tuple = |st: &StateCore<B>| -> [i64; 4] {
        let mut arr = [st.hp, st.gold, 0, 0];
        let mut k = 2;
        if use_xp {
            arr[k] = st.xp;
            k += 1;
        }
        if use_lp {
            arr[k] = st.lp;
        }
        arr
    };

    let mut extrema_indices: Vec<usize> = Vec::with_capacity(max_len);
    for axis in 0..dimensions {
        let mut best_i = 0usize;
        let mut best_bal = balance_tuple(&kept[0].state);
        for (i, item) in kept.iter().enumerate().skip(1) {
            let bal = balance_tuple(&item.state);
            let ord = bal[axis]
                .cmp(&best_bal[axis])
                .then_with(|| bal.cmp(&best_bal));
            if ord == Ordering::Greater {
                best_i = i;
                best_bal = bal;
            }
        }
        if !extrema_indices.contains(&best_i) {
            extrema_indices.push(best_i);
        }
    }
    if dimensions > 2 {
        let mut best_i = 0usize;
        let mut best_sum = {
            let b = balance_tuple(&kept[0].state);
            b[0] + b[1] + b[2] + b[3]
        };
        for (i, item) in kept.iter().enumerate().skip(1) {
            let b = balance_tuple(&item.state);
            let s = b[0] + b[1] + b[2] + b[3];
            if s > best_sum {
                best_sum = s;
                best_i = i;
            }
        }
        if !extrema_indices.contains(&best_i) {
            extrema_indices.push(best_i);
        }
    }

    let mut out = Vec::with_capacity(extrema_indices.len());
    let mut kept_opts: Vec<Option<BeamEntry<B>>> = kept.into_iter().map(Some).collect();
    for idx in extrema_indices {
        if let Some(e) = kept_opts[idx].take() {
            out.push(e);
        }
    }
    *entries = out;
    1 + before as isize - entries.len() as isize
}

#[allow(clippy::too_many_arguments)]
fn select_diverse_beam<B: BitSet>(
    core: &TowerCore<B>,
    heur: &mut HeuristicRuntime,
    mut entries: Vec<BeamEntry<B>>,
    width: usize,
    sig_mask: &B,
    use_shop_sig: bool,
    use_shop_macro: bool,
    macro_cap_frac: f64,
    goal_progress_bonus: f64,
    diversity_mode: u8,
    shop_bucketing: bool,
) -> Vec<BeamEntry<B>> {
    if entries.len() <= width {
        entries.sort_by_key(|e| e.seq_id);
        return entries;
    }

    let use_goal_bonus =
        goal_progress_bonus > 0.0 && !core.is_full_clear && !core.goal_dist_tiers.is_empty();
    let use_perm_macro = !core.has_shops && !core.perm_src_mask.is_zero();

    let mut scored: Vec<(f64, u64, usize)> = if entries.len() >= PAR_SCORE_THRESHOLD {
        entries
            .par_iter()
            .enumerate()
            .map_init(
                || heur.clone_empty_cache(),
                |local_h, (idx, item)| {
                    let mut sc = local_h.score(core, &item.state, Some(&item.spares));
                    if use_goal_bonus {
                        let d = core.min_goal_dist(&item.vis);
                        sc += goal_progress_bonus * ((core.goal_d0 - d) as f64);
                    }
                    (sc, item.seq_id, idx)
                },
            )
            .collect()
    } else {
        let mut s = Vec::with_capacity(entries.len());
        for (idx, item) in entries.iter().enumerate() {
            let mut sc = heur.score(core, &item.state, Some(&item.spares));
            if use_goal_bonus {
                let d = core.min_goal_dist(&item.vis);
                sc += goal_progress_bonus * ((core.goal_d0 - d) as f64);
            }
            s.push((sc, item.seq_id, idx));
        }
        s
    };
    scored.sort_by(|a, b| b.0.total_cmp(&a.0).then_with(|| a.1.cmp(&b.1)));

    let quota = (width / 12).max(1);
    let mut macro_keys: Vec<u64> = Vec::new();
    let mut use_macro = false;
    let use_multi_macro = diversity_mode != 0;
    if use_multi_macro || use_shop_macro || use_perm_macro {
        macro_keys.reserve(scored.len());
        let mut distinct = FxHashSet::default();
        for &(_, _, idx) in &scored {
            let item = &entries[idx];
            let mk = if use_multi_macro {
                let mut key: u64 = if core.has_shops {
                    let da = (item.state.attack - core.init_attack) as f64;
                    let dd = (item.state.defense - core.init_defense) as f64 * core.def_scale;
                    let tot = (da.abs() + dd.abs()).max(1.0);
                    let ratio = (da - dd) / tot;
                    let tilt: i8 = if ratio > 0.45 {
                        2
                    } else if ratio > 0.12 {
                        1
                    } else if ratio < -0.45 {
                        -2
                    } else if ratio < -0.12 {
                        -1
                    } else {
                        0
                    };
                    let hoard = (0..3).any(|ci| {
                        core.min_shop_cost[ci] > 0
                            && core.shop_balance(&item.state, ShopCurrency::from_u8(ci as u8))
                                >= 2 * core.min_shop_cost[ci]
                    });
                    let mut k = (((tilt as i32 + 10) as u64) << 1) | u64::from(hoard);
                    if diversity_mode == 2 && core.shops.len() > 1 {
                        let mut smask: u64 = 0;
                        for si in 0..core.shops.len().min(8) {
                            if core.is_shop_avail(&item.vis, &item.state.done, si) {
                                smask |= 1u64 << si;
                            }
                        }
                        k = (k << 8) | smask;
                    }
                    k
                } else {
                    let da = (item.state.attack - core.init_attack) as f64;
                    let dd = (item.state.defense - core.init_defense) as f64;
                    let tot = (da.abs() + dd.abs()).max(1.0);
                    let ratio = (da - dd) / tot;
                    let tilt: i8 = if ratio > 0.45 {
                        2
                    } else if ratio > 0.12 {
                        1
                    } else if ratio < -0.45 {
                        -2
                    } else if ratio < -0.12 {
                        -1
                    } else {
                        0
                    };
                    (tilt as i32 + 10) as u64
                };
                if !core.perm_src_mask.is_zero() {
                    let pd = item.vis.count_and(&core.perm_src_mask) as u64;
                    key = (key << 8) | (pd & 0xff);
                }
                if !core.unbuyable_scarce_keys.is_empty() {
                    let ksum: i32 = core
                        .unbuyable_scarce_keys
                        .iter()
                        .map(|&c| item.state.keys.get(c).min(4))
                        .sum();
                    key = (key << 4) | (ksum.clamp(0, 7) as u64);
                }
                key
            } else if use_shop_macro {
                let da = (item.state.attack - core.init_attack) as f64;
                let dd = (item.state.defense - core.init_defense) as f64 * core.def_scale;
                let tot = (da.abs() + dd.abs()).max(1.0);
                let ratio = (da - dd) / tot;
                let tilt: i8 = if ratio > 0.45 {
                    2
                } else if ratio > 0.12 {
                    1
                } else if ratio < -0.45 {
                    -2
                } else if ratio < -0.12 {
                    -1
                } else {
                    0
                };
                let hoard = (0..3).any(|ci| {
                    core.min_shop_cost[ci] > 0
                        && core.shop_balance(&item.state, ShopCurrency::from_u8(ci as u8))
                            >= 2 * core.min_shop_cost[ci]
                });
                (((tilt as i32 + 10) as u64) << 1) | u64::from(hoard)
            } else {
                item.vis.count_and(&core.perm_src_mask) as u64
            };
            distinct.insert(mk);
            macro_keys.push(mk);
        }
        use_macro = distinct.len() >= 2;
    }

    let macro_cap = if use_macro {
        ((width as f64 * macro_cap_frac) as usize).max(1)
    } else {
        width
    };
    let mut macro_counts: FxHashMap<u64, usize> = FxHashMap::default();
    let mut group_counts: FxHashMap<BeamSig<B>, usize> = FxHashMap::default();

    let mut selected_indices = Vec::with_capacity(width);
    let mut skipped_indices = Vec::new();
    let mut picked = vec![false; scored.len()];

    let make_beam_sig = |item: &BeamEntry<B>| -> BeamSig<B> {
        let gdist = if use_goal_bonus {
            core.min_goal_dist(&item.vis)
        } else {
            0
        };
        let mut sig_done = B::zero(core.words);
        sig_done.assign_and(&item.state.done, sig_mask);
        if use_shop_sig {
            let st = &item.state;
            let diff_ad = (st.attack - core.init_attack) - (st.defense - core.init_defense);
            let bias: i8 = if diff_ad > 3 {
                1
            } else if diff_ad < -3 {
                -1
            } else {
                0
            };
            let hoard = (0..3).any(|ci| {
                core.min_shop_cost[ci] > 0
                    && core.shop_balance(st, ShopCurrency::from_u8(ci as u8))
                        >= 2 * core.min_shop_cost[ci]
            });
            let toll_tier: u8 = if core.max_toll > 0 && !st.done.contains_all(&core.toll_mask) {
                if st.gold >= core.max_toll {
                    2
                } else if st.gold * 2 >= core.max_toll {
                    1
                } else {
                    0
                }
            } else {
                0
            };
            let n_tag: u16 = if shop_bucketing && !core.escalating_cids.is_empty() {
                core.escalating_buy_sum(&st.shop_counts).min(256) as u16
            } else {
                0
            };
            BeamSig::Shop(gdist, sig_done, bias, hoard, toll_tier, n_tag)
        } else {
            BeamSig::Plain(gdist, sig_done)
        }
    };

    // Hard cumulative shop-count `n` bucketing: reserve protected floor seats for the lowest
    // escalating purchase counts (especially n = 0) with rich key/gold/door diversity inside
    // each bucket, while capping distinct reserved buckets at 3 to avoid mid-zone beam dilution.
    if shop_bucketing && !core.escalating_cids.is_empty() && scored.len() > width {
        let mut by_n: FxHashMap<u32, Vec<usize>> = FxHashMap::default();
        for (rank_pos, &(_, _, idx)) in scored.iter().enumerate() {
            let nb = core.escalating_buy_sum(&entries[idx].state.shop_counts);
            by_n.entry(nb).or_default().push(rank_pos);
        }
        if by_n.len() >= 2 || by_n.contains_key(&0) {
            let mut n_keys: Vec<u32> = by_n.keys().copied().collect();
            n_keys.sort_unstable();
            let single_zero_only = by_n.len() == 1 && by_n.contains_key(&0);
            let max_reserve_total = if single_zero_only {
                width
            } else {
                ((width * 3) / 5).max(4)
            };
            let zero_n_quota = if single_zero_only {
                width
            } else {
                (width / 3).clamp(4, 14)
            };
            let min_n_quota = (width / 8).clamp(2, 6);
            let other_n_quota = (width / 16).clamp(1, 3);
            let mut reserved_used = 0usize;
            for (ni, &nb) in n_keys.iter().take(3).enumerate() {
                if reserved_used >= max_reserve_total || selected_indices.len() >= width {
                    break;
                }
                let bucket_cap = if nb == 0 {
                    zero_n_quota
                } else if ni == 0 {
                    min_n_quota
                } else {
                    other_n_quota
                }
                .min(max_reserve_total - reserved_used);
                let mut taken_in_n = 0usize;
                if let Some(rlist) = by_n.get(&nb) {
                    // For nb == 0 (zero escalating shop purchases), stratify protected seats across
                    // three generic sub-lanes without coarse (attack, defense) merging:
                    //   Lane A: Key-reserve hoarders (primary key-tier x low cumulative damage) so
                    //           high-key branches accumulating keys for bypass corridors are never
                    //           evicted by low-key gem-eating branches.
                    //   Lane B: Low-loss floor & major-equipment rush (monotonic max_vis_floor +
                    //           hp + rem_hp + defense gain) so bypass-corridor equipment rushes beat
                    //           high-damage monster-bashing branches.
                    //   Lane C: Top priority_fn sweepers stratified by (floor, key_tier, def_tier).
                    if nb == 0 && rlist.len() > bucket_cap && bucket_cap >= 4 {
                        let lane_key_cap = ((bucket_cap * 7) / 20).max(1);
                        let lane_rush_cap = ((bucket_cap * 7) / 20).max(1);
                        let mut kh_ranked: Vec<(i32, f64, usize)> = rlist
                            .iter()
                            .map(|&rp| {
                                let idx = scored[rp].2;
                                let item = &entries[idx];
                                let st = &item.state;
                                let gprog = core.max_vis_floor(&item.vis);
                                let yk = if core.num_keys > 0 { st.keys.get(0) } else { 0 };
                                let ksum: i32 = (0..core.num_keys)
                                    .map(|c| st.keys.get(c))
                                    .sum();
                                let stat_gain = (st.attack - core.init_attack)
                                    + (st.defense - core.init_defense);
                                let yk_tier = yk.clamp(0, 12) / 3;
                                let rsc = (st.hp as f64)
                                    + (core.hp_sum.remaining(&st.done) as f64)
                                    + 150.0 * (gprog as f64)
                                    + 35.0 * (ksum as f64)
                                    + 25.0 * (stat_gain as f64);
                                (yk_tier, rsc, rp)
                            })
                            .collect();
                        kh_ranked.sort_by(|a, b| {
                            b.0.cmp(&a.0)
                                .then_with(|| b.1.total_cmp(&a.1))
                                .then_with(|| a.2.cmp(&b.2))
                        });
                        let mut seen_kh: FxHashSet<(i32, i32, i64)> = FxHashSet::default();
                        let mut taken_k = 0usize;
                        for &(yk_tier, _, rank_pos) in &kh_ranked {
                            if taken_k >= lane_key_cap
                                || taken_in_n >= bucket_cap
                                || reserved_used >= max_reserve_total
                                || selected_indices.len() == width
                            {
                                break;
                            }
                            if picked[rank_pos] {
                                continue;
                            }
                            let idx = scored[rank_pos].2;
                            let item = &entries[idx];
                            let st = &item.state;
                            let gprog = core.max_vis_floor(&item.vis);
                            let khkey = (
                                yk_tier,
                                gprog / 2,
                                (st.defense - core.init_defense).div_euclid(5),
                            );
                            if !seen_kh.insert(khkey) {
                                continue;
                            }
                            let sig = make_beam_sig(item);
                            picked[rank_pos] = true;
                            *group_counts.entry(sig).or_insert(0) += 1;
                            if use_macro {
                                let mk = macro_keys[rank_pos];
                                *macro_counts.entry(mk).or_insert(0) += 1;
                            }
                            selected_indices.push(idx);
                            taken_k += 1;
                            taken_in_n += 1;
                            reserved_used += 1;
                        }

                        let mut rush_ranked: Vec<(f64, usize)> = rlist
                            .iter()
                            .filter(|&&rp| !picked[rp])
                            .map(|&rp| {
                                let idx = scored[rp].2;
                                let item = &entries[idx];
                                let st = &item.state;
                                let gprog = core.max_vis_floor(&item.vis);
                                let ksum: i32 = (0..core.num_keys)
                                    .map(|c| st.keys.get(c))
                                    .sum();
                                let def_gain = (st.defense - core.init_defense).max(0);
                                let atk_gain = (st.attack - core.init_attack).max(0);
                                let rsc = (st.hp as f64)
                                    + (core.hp_sum.remaining(&st.done) as f64)
                                    + 220.0 * (gprog as f64)
                                    + 50.0 * (def_gain as f64)
                                    + 20.0 * (atk_gain as f64)
                                    + 35.0 * (ksum as f64);
                                (rsc, rp)
                            })
                            .collect();
                        rush_ranked.sort_by(|a, b| b.0.total_cmp(&a.0).then_with(|| a.1.cmp(&b.1)));
                        let mut seen_rush: FxHashSet<(i32, i64, i32, i32)> = FxHashSet::default();
                        let mut taken_r = 0usize;
                        for &(_, rank_pos) in &rush_ranked {
                            if taken_r >= lane_rush_cap
                                || taken_in_n >= bucket_cap
                                || reserved_used >= max_reserve_total
                                || selected_indices.len() == width
                            {
                                break;
                            }
                            if picked[rank_pos] {
                                continue;
                            }
                            let idx = scored[rank_pos].2;
                            let item = &entries[idx];
                            let st = &item.state;
                            let gprog = core.max_vis_floor(&item.vis);
                            let yk = if core.num_keys > 0 { st.keys.get(0) } else { 0 };
                            let bk = if core.num_keys > 1 { st.keys.get(1) } else { 0 };
                            let rkey = (
                                gprog,
                                (st.defense - core.init_defense).div_euclid(5),
                                yk.clamp(0, 12) / 3,
                                bk.clamp(0, 4),
                            );
                            if !seen_rush.insert(rkey) {
                                continue;
                            }
                            let sig = make_beam_sig(item);
                            picked[rank_pos] = true;
                            *group_counts.entry(sig).or_insert(0) += 1;
                            if use_macro {
                                let mk = macro_keys[rank_pos];
                                *macro_counts.entry(mk).or_insert(0) += 1;
                            }
                            selected_indices.push(idx);
                            taken_r += 1;
                            taken_in_n += 1;
                            reserved_used += 1;
                        }
                    }

                    let mut seen_sub_in_n: FxHashSet<(i32, i32, i64, i32)> = FxHashSet::default();
                    for pass in 0..2 {
                        if taken_in_n >= bucket_cap
                            || reserved_used >= max_reserve_total
                            || selected_indices.len() == width
                        {
                            break;
                        }
                        for &rank_pos in rlist {
                            if picked[rank_pos] {
                                continue;
                            }
                            let idx = scored[rank_pos].2;
                            let item = &entries[idx];
                            let sig = make_beam_sig(item);
                            if pass == 0 && rlist.len() > bucket_cap {
                                let gprog = core.max_vis_floor(&item.vis);
                                let yk = if core.num_keys > 0 { item.state.keys.get(0) } else { 0 };
                                let bk = if core.num_keys > 1 { item.state.keys.get(1) } else { 0 };
                                let sub_key = (
                                    gprog,
                                    yk.clamp(0, 12) / 3,
                                    (item.state.defense - core.init_defense).div_euclid(4),
                                    bk.clamp(0, 4),
                                );
                                if !seen_sub_in_n.insert(sub_key) {
                                    continue;
                                }
                            }
                            picked[rank_pos] = true;
                            *group_counts.entry(sig).or_insert(0) += 1;
                            if use_macro {
                                let mk = macro_keys[rank_pos];
                                *macro_counts.entry(mk).or_insert(0) += 1;
                            }
                            selected_indices.push(idx);
                            taken_in_n += 1;
                            reserved_used += 1;
                            if taken_in_n >= bucket_cap
                                || reserved_used >= max_reserve_total
                                || selected_indices.len() == width
                            {
                                break;
                            }
                        }
                        if taken_in_n >= bucket_cap
                            || reserved_used >= max_reserve_total
                            || selected_indices.len() == width
                        {
                            break;
                        }
                    }
                }
            }
        }
    }

    // Wave 2: 2D (attack, defense) Pareto-frontier seed preservation for non-shop conversion towers.
    if diversity_mode >= 2 && !core.has_shops && scored.len() > width {
        let mut best_by_ad: FxHashMap<(i64, i64), usize> = FxHashMap::default();
        for (rank_pos, &(_, _, idx)) in scored.iter().enumerate() {
            let st = &entries[idx].state;
            best_by_ad.entry((st.attack, st.defense)).or_insert(rank_pos);
        }
        let mut ad_pts: Vec<(i64, i64, usize)> = best_by_ad
            .into_iter()
            .map(|((a, d), rp)| (a, d, rp))
            .collect();
        ad_pts.sort_by(|x, y| y.0.cmp(&x.0).then_with(|| y.1.cmp(&x.1)));
        let mut pareto_ranks: Vec<usize> = Vec::new();
        let mut best_def = i64::MIN;
        for (_, d, rp) in ad_pts {
            if d > best_def {
                pareto_ranks.push(rp);
                best_def = d;
            }
        }
        if pareto_ranks.len() >= 2 {
            let pareto_cap = (width / 5).max(1).min(pareto_ranks.len());
            let pn = pareto_ranks.len();
            for k in 0..pareto_cap {
                let p_i = if pareto_cap > 1 {
                    (k * (pn - 1)) / (pareto_cap - 1)
                } else {
                    0
                };
                let rank_pos = pareto_ranks[p_i];
                if picked[rank_pos] {
                    continue;
                }
                let idx = scored[rank_pos].2;
                let item = &entries[idx];
                let sig = make_beam_sig(item);
                picked[rank_pos] = true;
                *group_counts.entry(sig).or_insert(0) += 1;
                if use_macro {
                    let mk = macro_keys[rank_pos];
                    *macro_counts.entry(mk).or_insert(0) += 1;
                }
                selected_indices.push(idx);
                if selected_indices.len() == width {
                    break;
                }
            }
        }
    }

    for (rank_pos, &(_, _, idx)) in scored.iter().enumerate() {
        if picked[rank_pos] {
            continue;
        }
        if selected_indices.len() == width {
            break;
        }
        let item = &entries[idx];
        let sig = make_beam_sig(item);

        let cnt = *group_counts.get(&sig).unwrap_or(&0);
        if use_macro {
            let mk = macro_keys[rank_pos];
            let mcnt = *macro_counts.get(&mk).unwrap_or(&0);
            if mcnt >= macro_cap || cnt >= quota {
                skipped_indices.push(idx);
                continue;
            }
            macro_counts.insert(mk, mcnt + 1);
        } else if cnt >= quota {
            skipped_indices.push(idx);
            continue;
        }
        group_counts.insert(sig, cnt + 1);
        selected_indices.push(idx);
        if selected_indices.len() == width {
            break;
        }
    }

    if selected_indices.len() < width {
        let need = width - selected_indices.len();
        selected_indices.extend(skipped_indices.into_iter().take(need));
    }

    let mut opts: Vec<Option<BeamEntry<B>>> = entries.into_iter().map(Some).collect();
    let mut out = Vec::with_capacity(selected_indices.len());
    for idx in selected_indices {
        if let Some(e) = opts[idx].take() {
            out.push(e);
        }
    }
    out
}

fn liquidate_surplus_keys<B: BitSet, T: TraceSink>(
    core: &TowerCore<B>,
    traces: &mut T,
    start_tid: u32,
    s0: &StateCore<B>,
    vis: &B,
    max_future_doors: &[i32],
    diag: &mut SearchDiag,
) -> (u32, StateCore<B>) {
    let mut cur_st = s0.clone();
    let mut cur_tid = start_tid;
    if !core.has_key_sell_shops {
        return (cur_tid, cur_st);
    }
    for c in 0..core.num_keys {
        let keep = max_future_doors.get(c).copied().unwrap_or(0).max(0);
        while cur_st.keys.get(c) > keep {
            let mut best_opt: Option<(usize, usize, u32, f64)> = None;
            for si in 0..core.shops.len() {
                if !core.is_shop_avail(vis, &cur_st.done, si) {
                    continue;
                }
                let sh = &core.shops[si];
                let orig = match core.pick_shop_origin(vis, si, cur_st.at_cell) {
                    Some(v) => v,
                    None => continue,
                };
                for (oi, opt) in sh.options.iter().enumerate() {
                    if opt.keys.len() != 1 || opt.keys[0].0 as usize != c || opt.keys[0].1 >= 0 {
                        continue;
                    }
                    let req_q = -opt.keys[0].1;
                    if cur_st.keys.get(c) - req_q < keep {
                        continue;
                    }
                    let cost = sh.price(oi, &cur_st.shop_counts);
                    if cost >= 0 {
                        continue;
                    }
                    let rate = (-cost) as f64 / req_q as f64;
                    if best_opt.map_or(true, |(_, _, _, br)| rate > br) {
                        best_opt = Some((si, oi, orig, rate));
                    }
                }
            }
            let (si, oi, orig, _) = match best_opt {
                Some(v) => v,
                None => break,
            };
            let ocell = if core.shops[si].remote { cur_st.at_cell } else { orig };
            match core.resolve_shop(&cur_st, si, oi, ocell) {
                Some(ns) => {
                    cur_tid = traces.push_trace(TraceNode::shop(cur_tid, si, oi));
                    cur_st = ns;
                    diag.shop_buys += 1;
                }
                None => break,
            }
        }
    }
    (cur_tid, cur_st)
}

#[inline]
fn is_pure_hp_opt(opt: &crate::model::ShopOptionData) -> bool {
    opt.keys.is_empty() && opt.hp > 0 && opt.attack == 0 && opt.defense == 0 && opt.ward == 0
}

fn best_pure_fixed_rates<B: BitSet>(
    core: &TowerCore<B>,
    vis: &B,
    done: &B,
    counts: &ShopCountArray,
) -> ([f64; 3], [f64; 3]) {
    let mut best_atk = [0.0f64; 3];
    let mut best_def = [0.0f64; 3];
    for si in 0..core.shops.len() {
        if !core.is_shop_avail(vis, done, si) {
            continue;
        }
        let sh = &core.shops[si];
        let ci = sh.currency as usize;
        let sh_fixed = matches!(sh.pricing, crate::model::ShopPricing::Fixed);
        for (oi, opt) in sh.options.iter().enumerate() {
            if !opt.keys.is_empty()
                || !(opt.cost.is_some() || sh_fixed)
                || opt.hp != 0
                || opt.ward != 0
            {
                continue;
            }
            let cost = sh.price(oi, counts);
            if cost <= 0 {
                continue;
            }
            if opt.attack > 0 && opt.defense == 0 {
                let r = opt.attack as f64 / cost as f64;
                if r > best_atk[ci] {
                    best_atk[ci] = r;
                }
            } else if opt.defense > 0 && opt.attack == 0 {
                let r = opt.defense as f64 / cost as f64;
                if r > best_def[ci] {
                    best_def[ci] = r;
                }
            }
        }
    }
    (best_atk, best_def)
}

#[inline]
fn is_disguised_hp_opt_with_rates(
    sh: &crate::model::ShopData,
    oi: usize,
    counts: &ShopCountArray,
    best_atk: &[f64; 3],
    best_def: &[f64; 3],
) -> bool {
    let opt = &sh.options[oi];
    if !opt.keys.is_empty()
        || opt.hp <= 0
        || opt.ward != 0
        || (opt.attack == 0 && opt.defense == 0)
    {
        return false;
    }
    let is_fixed = opt.cost.is_some() || matches!(sh.pricing, crate::model::ShopPricing::Fixed);
    if !is_fixed {
        return false;
    }
    let cost = sh.price(oi, counts);
    if cost <= 0 {
        return false;
    }
    let ci = sh.currency as usize;
    let mut equiv = 0.0f64;
    if opt.attack > 0 {
        if best_atk[ci] <= 0.0 {
            return false;
        }
        equiv += opt.attack as f64 / best_atk[ci];
    }
    if opt.defense > 0 {
        if best_def[ci] <= 0.0 {
            return false;
        }
        equiv += opt.defense as f64 / best_def[ci];
    }
    equiv < (cost as f64) * 0.999
}

#[inline]
fn is_blocked_hp_opt_with_rates(
    sh: &crate::model::ShopData,
    oi: usize,
    counts: &ShopCountArray,
    best_atk: &[f64; 3],
    best_def: &[f64; 3],
) -> bool {
    is_pure_hp_opt(&sh.options[oi])
        || is_disguised_hp_opt_with_rates(sh, oi, counts, best_atk, best_def)
}

#[allow(clippy::too_many_arguments)]
fn greedy_ad_drain<B: BitSet, T: TraceSink>(
    core: &TowerCore<B>,
    traces: &mut T,
    start_tid: u32,
    s0: &StateCore<B>,
    vis: &B,
    allowed_shops: Option<&[usize]>,
    atk_bias: f64,
    strict_no_hp: bool,
    diag: &mut SearchDiag,
) -> (u32, StateCore<B>) {
    let mut cur_st = s0.clone();
    let mut cur_tid = start_tid;
    let boss_eval = if core.boss_final_loss > 0 {
        core.boss_eval_enemy()
    } else {
        None
    };
    let bal_tie = atk_bias.abs() <= 1e-12;
    for _ in 0..160 {
        let (best_atk, best_def) = if strict_no_hp {
            best_pure_fixed_rates(core, vis, &cur_st.done, &cur_st.shop_counts)
        } else {
            ([0.0; 3], [0.0; 3])
        };
        let pref_mode: i8 = if !bal_tie {
            -1
        } else if let Some(bv) = boss_eval {
            if matches!(bv.magic, MagicKind::None)
                && cur_st.attack > bv.defense
                && cur_st.defense < bv.attack
            {
                1
            } else if cur_st.attack <= bv.defense
                && (!matches!(bv.magic, MagicKind::None) || cur_st.defense >= bv.attack)
            {
                0
            } else if cur_st.defense < cur_st.attack {
                1
            } else {
                0
            }
        } else if cur_st.defense < cur_st.attack {
            1
        } else {
            0
        };
        let mut best_pick: Option<(usize, usize, u32, f64, (i64, i64))> = None;
        for si in 0..core.shops.len() {
            if let Some(allowed) = allowed_shops {
                if !allowed.contains(&si) {
                    continue;
                }
            } else if !core.is_shop_avail(vis, &cur_st.done, si) {
                continue;
            }
            let sh = &core.shops[si];
            let funds = core.shop_balance(&cur_st, sh.currency);
            if funds <= 0 {
                continue;
            }
            let orig = match core.pick_shop_origin(vis, si, cur_st.at_cell) {
                Some(v) => v,
                None => continue,
            };
            for (oi, opt) in sh.options.iter().enumerate() {
                if !opt.keys.is_empty() || opt.attack + opt.defense <= 0 {
                    continue;
                }
                if strict_no_hp
                    && is_blocked_hp_opt_with_rates(sh, oi, &cur_st.shop_counts, &best_atk, &best_def)
                {
                    continue;
                }
                let cost = sh.price(oi, &cur_st.shop_counts);
                if cost <= 0 || cost > funds {
                    continue;
                }
                let val =
                    opt.attack as f64 * (1.0 + atk_bias) + opt.defense as f64 * (1.0 - atk_bias);
                let rate = val / cost as f64;
                let pref_v = if pref_mode < 0 {
                    0
                } else if pref_mode == 0 {
                    opt.attack
                } else {
                    opt.defense
                };
                let tie = (pref_v, opt.hp);
                if best_pick.map_or(true, |(_, _, _, br, bt)| {
                    rate > br + 1e-12 || ((rate - br).abs() <= 1e-12 && tie > bt)
                }) {
                    best_pick = Some((si, oi, orig, rate, tie));
                }
            }
        }
        let (si, oi, orig, _, _) = match best_pick {
            Some(v) => v,
            None => break,
        };
        let ocell = if core.shops[si].remote { cur_st.at_cell } else { orig };
        match core.resolve_shop(&cur_st, si, oi, ocell) {
            Some(ns) => {
                cur_tid = traces.push_trace(TraceNode::shop(cur_tid, si, oi));
                cur_st = ns;
                diag.shop_buys += 1;
            }
            None => break,
        }
    }
    (cur_tid, cur_st)
}

#[allow(clippy::too_many_arguments)]
fn cashout_before_boss<B: BitSet, T: TraceSink>(
    core: &TowerCore<B>,
    traces: &mut T,
    parent_trace: u32,
    s0: &StateCore<B>,
    vis: &B,
    boss_idx: usize,
    boss_origin: u32,
    score_mode: u8,
    allow_hp_buys: bool,
    is_final_boss: bool,
    diag: &mut SearchDiag,
) -> Option<(u32, StateCore<B>)> {
    let strict_no_hp = score_mode == 1 && !allow_hp_buys;
    let mut best_exit = core
        .resolve(s0, boss_idx, boss_origin)
        .map(|ns| {
            let tid = traces.push_trace(TraceNode::event(parent_trace, boss_idx));
            (tid, ns)
        });

    let update_exit = |best_exit: &mut Option<(u32, StateCore<B>)>, tid: u32, cand_st: StateCore<B>| {
        let rk = exit_rank(core, &cand_st, score_mode);
        if best_exit.as_ref().map_or(true, |(_, bs)| rk > exit_rank(core, bs, score_mode)) {
            *best_exit = Some((tid, cand_st));
        }
    };

    let has_keys = core.has_key_sell_shops && (0..core.num_keys).any(|c| s0.keys.get(c) > 0);
    let (start_tid, start_st) = if has_keys {
        let future_doors: Vec<i32> = if is_final_boss {
            vec![0; core.num_keys]
        } else {
            (0..core.num_keys)
                .map(|c| core.doors_by_color[c].count_and_not(&s0.done) as i32)
                .collect()
        };
        let (ltid, lst) = liquidate_surplus_keys(core, traces, parent_trace, s0, vis, &future_doors, diag);
        if ltid != parent_trace {
            if let Some(b_liq) = core.resolve(&lst, boss_idx, boss_origin) {
                let tid = traces.push_trace(TraceNode::event(ltid, boss_idx));
                update_exit(&mut best_exit, tid, b_liq);
            }
        }
        (ltid, lst)
    } else {
        (parent_trace, s0.clone())
    };

    if !core.has_shop_funds(&start_st) {
        return best_exit;
    }

    let (best_pure_atk, best_pure_def) = if strict_no_hp {
        best_pure_fixed_rates(core, vis, &start_st.done, &start_st.shop_counts)
    } else {
        ([0.0; 3], [0.0; 3])
    };
    let mut shop_opts: Vec<(usize, usize, u32)> = Vec::new();
    let mut best_hp_opts: [Option<(f64, usize, usize, u32)>; 3] = [None, None, None];
    let mut best_ad_rate = [0.0f64; 3];
    for si in 0..core.shops.len() {
        if !core.is_shop_avail(vis, &start_st.done, si) {
            continue;
        }
        let sh = &core.shops[si];
        let funds = core.shop_balance(&start_st, sh.currency);
        if funds <= 0 {
            continue;
        }
        let orig = match core.pick_shop_origin(vis, si, start_st.at_cell) {
            Some(c) => c,
            None => continue,
        };
        let ci = sh.currency as usize;
        for (oi, opt) in sh.options.iter().enumerate() {
            if !opt.keys.is_empty() {
                continue;
            }
            if strict_no_hp
                && is_blocked_hp_opt_with_rates(sh, oi, &start_st.shop_counts, &best_pure_atk, &best_pure_def)
            {
                continue;
            }
            shop_opts.push((si, oi, orig));
            let cost = sh.price(oi, &start_st.shop_counts);
            if cost > 0 && cost <= funds {
                if opt.hp > 0 && opt.attack == 0 && opt.defense == 0 && opt.ward == 0 {
                    let rate = opt.hp as f64 / cost as f64;
                    if best_hp_opts[ci].map_or(true, |(r, _, _, _)| rate > r) {
                        best_hp_opts[ci] = Some((rate, si, oi, orig));
                    }
                }
                if opt.attack + opt.defense > 0 {
                    let rate = (opt.attack + opt.defense) as f64 / cost as f64;
                    if rate > best_ad_rate[ci] {
                        best_ad_rate[ci] = rate;
                    }
                }
            }
        }
    }

    if shop_opts.is_empty() {
        return best_exit;
    }

    diag.shop_cashout_calls += 1;
    let boss_is_monster = matches!(core.events[boss_idx], EventKindData::Monster(_));

    let est_score = |st: &StateCore<B>| -> f64 {
        if score_mode == 1 {
            let mut ad = (st.attack + st.defense) as f64
                + st.gold as f64 * best_ad_rate[0]
                + st.xp as f64 * best_ad_rate[1];
            if core.has_lp_shops {
                ad += st.lp as f64 * best_ad_rate[2];
            }
            ad += st.hp as f64 * 0.0001;
            if boss_is_monster {
                if core.battle_loss(boss_idx, st.attack, st.defense, st.ward, st.hp, Some(&st.done)).is_none() {
                    return ad - 1_000_000.0 + st.attack as f64;
                }
            }
            return ad;
        }
        let mut hp = st.hp as f64
            + st.gold as f64 * core.best_hp_per_gold
            + st.xp as f64 * core.best_hp_per_xp;
        if core.has_lp_shops {
            hp += st.lp as f64 * core.best_hp_per_lp;
        }
        if boss_is_monster {
            if let Some(bl) = core.battle_loss(boss_idx, st.attack, st.defense, st.ward, st.hp, Some(&st.done)) {
                return hp - bl as f64;
            }
            return hp - 1_000_000.0 + (st.attack * 20) as f64;
        }
        hp
    };

    let mut pq = BinaryHeap::new();
    let mut uid = 0u64;
    pq.push(CashoutNode {
        score: est_score(&start_st),
        uid,
        last_pair_idx: -1,
        state: start_st,
        trace_id: start_tid,
    });
    let mut visited: FxHashMap<(i64, i64, i64, ShopCountArray, i64, i64, usize), (i64, i64)> =
        FxHashMap::default();
    let mut pops = 0u64;
    let pop_limit = if score_mode == 1 { 400 } else { 200 };

    while pops < pop_limit {
        let cur = match pq.pop() {
            Some(c) => c,
            None => break,
        };
        pops += 1;

        let cur_survives = if let Some(b_try) = core.resolve(&cur.state, boss_idx, boss_origin) {
            let tid = traces.push_trace(TraceNode::event(cur.trace_id, boss_idx));
            update_exit(&mut best_exit, tid, b_try);
            true
        } else {
            false
        };

        if score_mode == 1 {
            for &bias in &[0.0f64, -0.05, 0.05] {
                let (dtid, dst) = greedy_ad_drain(
                    core, traces, cur.trace_id, &cur.state, vis, None, bias, strict_no_hp, diag,
                );
                if dtid != cur.trace_id {
                    if let Some(b_ad) = core.resolve(&dst, boss_idx, boss_origin) {
                        let tid = traces.push_trace(TraceNode::event(dtid, boss_idx));
                        update_exit(&mut best_exit, tid, b_ad);
                    }
                }
            }
        } else {
            let mut hp_state = cur.state.clone();
            let mut hp_trace = cur.trace_id;
            for entry_opt in best_hp_opts.iter().flatten() {
                let (_, h_si, h_oi, h_orig) = *entry_opt;
                for _ in 0..200 {
                    let orig = if core.shops[h_si].remote {
                        hp_state.at_cell
                    } else {
                        h_orig
                    };
                    if let Some(nxt_hp) = core.resolve_shop(&hp_state, h_si, h_oi, orig) {
                        hp_trace = traces.push_trace(TraceNode::shop(hp_trace, h_si, h_oi));
                        hp_state = nxt_hp;
                        diag.shop_buys += 1;
                    } else {
                        break;
                    }
                }
            }
            if hp_trace != cur.trace_id {
                if let Some(b_hp) = core.resolve(&hp_state, boss_idx, boss_origin) {
                    let tid = traces.push_trace(TraceNode::event(hp_trace, boss_idx));
                    update_exit(&mut best_exit, tid, b_hp);
                }
            }
        }

        let start_p = cur.last_pair_idx.max(0) as usize;
        for p_idx in start_p..shop_opts.len() {
            let (si, oi, orig_base) = shop_opts[p_idx];
            let opt = &core.shops[si].options[oi];
            if score_mode == 0 && !boss_is_monster && opt.hp <= 0 {
                continue;
            }
            if opt.hp > 0 && opt.attack == 0 && opt.defense == 0 && opt.ward == 0 {
                if score_mode == 1 {
                    if strict_no_hp || cur_survives {
                        continue;
                    }
                } else if best_exit.is_some() || !boss_is_monster {
                    continue;
                }
            }
            let orig = if core.shops[si].remote {
                cur.state.at_cell
            } else {
                orig_base
            };
            let nxt = match core.resolve_shop(&cur.state, si, oi, orig) {
                Some(ns) => ns,
                None => continue,
            };
            diag.shop_buys += 1;
            let k_xp = if core.has_xp_shops { nxt.xp } else { 0 };
            let k_lp = if core.has_lp_shops { nxt.lp } else { 0 };
            let k_p = if core.has_xp_shops || core.has_lp_shops {
                p_idx
            } else {
                0
            };
            let key = (
                nxt.attack,
                nxt.defense,
                nxt.ward,
                nxt.shop_counts.clone(),
                k_xp,
                k_lp,
                k_p,
            );
            if let Some(&(ph, pg)) = visited.get(&key) {
                if ph >= nxt.hp && pg >= nxt.gold {
                    continue;
                }
            }
            visited.insert(key, (nxt.hp, nxt.gold));
            uid += 1;
            let tid = traces.push_trace(TraceNode::shop(cur.trace_id, si, oi));
            pq.push(CashoutNode {
                score: est_score(&nxt),
                uid,
                last_pair_idx: p_idx as isize,
                state: nxt,
                trace_id: tid,
            });
        }
    }

    diag.shop_cashout_pops += pops;
    best_exit
}

#[allow(clippy::too_many_arguments)]
fn cashout_before_oneway<B: BitSet, T: TraceSink>(
    core: &TowerCore<B>,
    traces: &mut T,
    parent_trace: u32,
    s0: &StateCore<B>,
    vis: &B,
    lost_shops: &[usize],
    max_future_doors: &[i32],
    score_mode: u8,
    strict_no_hp: bool,
    diag: &mut SearchDiag,
) -> Vec<(u32, StateCore<B>)> {
    let mut results = Vec::new();
    let mut seen: FxHashSet<(i64, i64, i64, i64, i64, i64, i64)> = FxHashSet::default();
    let (liq_tid, liq_st) =
        liquidate_surplus_keys(core, traces, parent_trace, s0, vis, max_future_doors, diag);

    let push_unique = |tid: u32,
                       st: StateCore<B>,
                       seen: &mut FxHashSet<(i64, i64, i64, i64, i64, i64, i64)>,
                       results: &mut Vec<(u32, StateCore<B>)>| {
        if tid != parent_trace {
            let sig = (st.attack, st.defense, st.ward, st.hp, st.gold, st.xp, st.lp);
            if seen.insert(sig) {
                results.push((tid, st));
            }
        }
    };

    if score_mode == 1 {
        for &bias in &[0.0f64, -0.08, 0.08] {
            let (dtid, dst) = greedy_ad_drain(
                core,
                traces,
                liq_tid,
                &liq_st,
                vis,
                Some(lost_shops),
                bias,
                strict_no_hp,
                diag,
            );
            push_unique(dtid, dst, &mut seen, &mut results);
        }
    }

    if let Some(bval) = core.boss_eval_enemy() {
        let mut cur_state = liq_st.clone();
        let mut cur_trace = liq_tid;
        let mut hit_zero_loss = false;
        for _ in 0..160 {
            let cur_loss = crate::combat::battle_loss_enemy(
                bval,
                cur_state.attack,
                cur_state.defense,
                cur_state.ward,
                core.use_ward,
                core.difficulty,
                cur_state.hp,
            );
            if cur_loss == Some(0) {
                hit_zero_loss = true;
                break;
            }
            let (best_atk, best_def) = if strict_no_hp {
                best_pure_fixed_rates(core, vis, &cur_state.done, &cur_state.shop_counts)
            } else {
                ([0.0; 3], [0.0; 3])
            };
            let mut best_opt: Option<(usize, usize, u32)> = None;
            let mut best_score = -1.0f64;
            for &si in lost_shops {
                let sh = &core.shops[si];
                let funds = core.shop_balance(&cur_state, sh.currency);
                if funds <= 0 {
                    continue;
                }
                let orig = match core.pick_shop_origin(vis, si, cur_state.at_cell) {
                    Some(c) => c,
                    None => continue,
                };
                for (oi, opt) in sh.options.iter().enumerate() {
                    if !opt.keys.is_empty() {
                        continue;
                    }
                    if strict_no_hp
                        && is_blocked_hp_opt_with_rates(
                            sh,
                            oi,
                            &cur_state.shop_counts,
                            &best_atk,
                            &best_def,
                        )
                    {
                        continue;
                    }
                    let cost = sh.price(oi, &cur_state.shop_counts);
                    if cost <= 0 || cost > funds {
                        continue;
                    }
                    let gain = match cur_loss {
                        None => {
                            if opt.attack <= 0 {
                                continue;
                            }
                            opt.attack as f64
                        }
                        Some(cl) => {
                            let nw = cur_state.ward + if core.use_ward { opt.ward } else { 0 };
                            let new_loss = crate::combat::battle_loss_enemy(
                                bval,
                                cur_state.attack + opt.attack,
                                cur_state.defense + opt.defense,
                                nw,
                                core.use_ward,
                                core.difficulty,
                                cur_state.hp + opt.hp,
                            );
                            let red = new_loss.map_or(0, |nl| (cl - nl).max(0));
                            let hp_add = if strict_no_hp { 0 } else { opt.hp.max(0) };
                            let g = (red + hp_add) as f64;
                            if g <= 0.0 {
                                continue;
                            }
                            g
                        }
                    };
                    let sc = gain / cost as f64;
                    if sc > best_score {
                        best_score = sc;
                        best_opt = Some((si, oi, orig));
                    }
                }
            }
            let (si, oi, orig) = match best_opt {
                Some(v) => v,
                None => break,
            };
            let ocell = if core.shops[si].remote { cur_state.at_cell } else { orig };
            let nxt = match core.resolve_shop(&cur_state, si, oi, ocell) {
                Some(ns) => ns,
                None => break,
            };
            cur_trace = traces.push_trace(TraceNode::shop(cur_trace, si, oi));
            cur_state = nxt;
            diag.shop_buys += 1;
        }
        if hit_zero_loss {
            if score_mode == 1 {
                let (dtid, dst) = greedy_ad_drain(
                    core,
                    traces,
                    cur_trace,
                    &cur_state,
                    vis,
                    Some(lost_shops),
                    0.0,
                    strict_no_hp,
                    diag,
                );
                cur_trace = dtid;
                cur_state = dst;
            } else {
                for _ in 0..160 {
                    let (best_atk, best_def) = if strict_no_hp {
                        best_pure_fixed_rates(core, vis, &cur_state.done, &cur_state.shop_counts)
                    } else {
                        ([0.0; 3], [0.0; 3])
                    };
                    let mut best_opt: Option<(usize, usize, u32)> = None;
                    let mut best_score = -1.0f64;
                    for &si in lost_shops {
                        let sh = &core.shops[si];
                        let funds = core.shop_balance(&cur_state, sh.currency);
                        if funds <= 0 {
                            continue;
                        }
                        let orig = match core.pick_shop_origin(vis, si, cur_state.at_cell) {
                            Some(c) => c,
                            None => continue,
                        };
                        for (oi, opt) in sh.options.iter().enumerate() {
                            if !opt.keys.is_empty() {
                                continue;
                            }
                            if strict_no_hp
                                && is_blocked_hp_opt_with_rates(
                                    sh,
                                    oi,
                                    &cur_state.shop_counts,
                                    &best_atk,
                                    &best_def,
                                )
                            {
                                continue;
                            }
                            let cost = sh.price(oi, &cur_state.shop_counts);
                            if cost <= 0 || cost > funds {
                                continue;
                            }
                            let w_val = if core.use_ward { opt.ward as f64 } else { 0.0 };
                            let sc = (opt.hp as f64
                                + (opt.attack as f64 + opt.defense as f64 + w_val) * 0.01)
                                / cost as f64;
                            if sc > best_score {
                                best_score = sc;
                                best_opt = Some((si, oi, orig));
                            }
                        }
                    }
                    let (si, oi, orig) = match best_opt {
                        Some(v) => v,
                        None => break,
                    };
                    let ocell = if core.shops[si].remote { cur_state.at_cell } else { orig };
                    let nxt = match core.resolve_shop(&cur_state, si, oi, ocell) {
                        Some(ns) => ns,
                        None => break,
                    };
                    cur_trace = traces.push_trace(TraceNode::shop(cur_trace, si, oi));
                    cur_state = nxt;
                    diag.shop_buys += 1;
                }
            }
        }
        push_unique(cur_trace, cur_state, &mut seen, &mut results);
    }

    let prof_starts: &[(u32, &StateCore<B>)] = if liq_tid != parent_trace {
        &[(liq_tid, &liq_st), (parent_trace, s0)]
    } else {
        &[(parent_trace, s0)]
    };

    for &(base_tid, base_st) in prof_starts {
        for prof in 0..4 {
            if strict_no_hp && prof == 2 {
                continue;
            }
            let mut cur_state = base_st.clone();
            let mut cur_trace = base_tid;
            for _ in 0..120 {
                let (best_atk, best_def) = if strict_no_hp {
                    best_pure_fixed_rates(core, vis, &cur_state.done, &cur_state.shop_counts)
                } else {
                    ([0.0; 3], [0.0; 3])
                };
                let mut best_opt: Option<(usize, usize, u32)> = None;
                let mut best_score = -1.0f64;
                for &si in lost_shops {
                    let sh = &core.shops[si];
                    let funds = core.shop_balance(&cur_state, sh.currency);
                    if funds <= 0 {
                        continue;
                    }
                    let orig = match core.pick_shop_origin(vis, si, cur_state.at_cell) {
                        Some(c) => c,
                        None => continue,
                    };
                    for (oi, opt) in sh.options.iter().enumerate() {
                        if !opt.keys.is_empty() {
                            continue;
                        }
                        if strict_no_hp
                            && is_blocked_hp_opt_with_rates(
                                sh,
                                oi,
                                &cur_state.shop_counts,
                                &best_atk,
                                &best_def,
                            )
                        {
                            continue;
                        }
                        let cost = sh.price(oi, &cur_state.shop_counts);
                        if cost <= 0 || cost > funds {
                            continue;
                        }
                        let w_val = if core.use_ward { opt.ward as f64 } else { 0.0 };
                        let val = match prof {
                            0 => {
                                opt.attack as f64 * 1000.0
                                    + w_val * 200.0
                                    + opt.defense as f64 * 10.0
                                    + opt.hp as f64 * 0.1
                            }
                            3 => {
                                opt.defense as f64 * 1000.0
                                    + w_val * 200.0
                                    + opt.attack as f64 * 10.0
                                    + opt.hp as f64 * 0.1
                            }
                            1 => {
                                (opt.attack as f64 + opt.defense as f64 + w_val * 0.5) * 500.0
                                    + opt.hp as f64 * 0.1
                            }
                            _ => {
                                opt.hp as f64
                                    + (opt.attack as f64 + opt.defense as f64 + w_val) * 0.01
                            }
                        };
                        let sc = val / cost as f64;
                        if sc > best_score {
                            best_score = sc;
                            best_opt = Some((si, oi, orig));
                        }
                    }
                }
                let (si, oi, orig) = match best_opt {
                    Some(v) => v,
                    None => break,
                };
                let ocell = if core.shops[si].remote { cur_state.at_cell } else { orig };
                let nxt = match core.resolve_shop(&cur_state, si, oi, ocell) {
                    Some(ns) => ns,
                    None => break,
                };
                cur_trace = traces.push_trace(TraceNode::shop(cur_trace, si, oi));
                cur_state = nxt;
                diag.shop_buys += 1;
            }
            push_unique(cur_trace, cur_state, &mut seen, &mut results);
        }
    }
    results
}

fn expand_shop_stat_key_for_entry<B: BitSet, T: TraceSink>(
    core: &TowerCore<B>,
    traces: &mut T,
    entry: &BeamEntry<B>,
    score_mode: u8,
    allow_hp_buys: bool,
    esc_abs_cap: Option<u32>,
    diag: &mut SearchDiag,
    out_cands: &mut Vec<BeamEntry<B>>,
) {
    let strict_no_hp = score_mode == 1 && !allow_hp_buys;
    let s = &entry.state;
    let has_keys_to_sell =
        core.has_key_sell_shops && (0..core.num_keys).any(|c| s.keys.get(c) > 0);
    if !core.has_shop_funds(s) && !has_keys_to_sell {
        return;
    }

    let (best_pure_atk, best_pure_def) = if strict_no_hp {
        best_pure_fixed_rates(core, &entry.vis, &s.done, &s.shop_counts)
    } else {
        ([0.0; 3], [0.0; 3])
    };
    let mut stat_cands: Vec<(usize, usize, i64, u32, (u8, i32, u8, i64, i64), (i64, i64, i64, i64))> =
        Vec::new();
    let mut key_cands: Vec<(usize, usize, u32)> = Vec::new();
    let mut sell_cands: Vec<(usize, usize, u32)> = Vec::new();
    let mut any_reachable = false;

    for si in 0..core.shops.len() {
        if !core.is_shop_avail(&entry.vis, &s.done, si) {
            continue;
        }
        any_reachable = true;
        let sh = &core.shops[si];
        if let Some(cap) = esc_abs_cap {
            if sh.counter_id >= 0
                && core.escalating_cids.contains(&(sh.counter_id as usize))
                && s.shop_counts.get(sh.counter_id as usize) >= cap
            {
                continue;
            }
        }
        let funds = core.shop_balance(s, sh.currency);
        let origin = match core.pick_shop_origin(&entry.vis, si, s.at_cell) {
            Some(c) => c,
            None => continue,
        };
        if funds > 0 {
            diag.shop_expansions += 1;
            match sh.currency {
                ShopCurrency::Gold => diag.shop_gold_expansions += 1,
                ShopCurrency::Xp => diag.shop_xp_expansions += 1,
                ShopCurrency::Lp => diag.shop_lp_expansions += 1,
            }
        }
        for (oi, opt) in sh.options.iter().enumerate() {
            let cost = sh.price(oi, &s.shop_counts);
            if !opt.keys.is_empty() {
                if cost < 0 && opt.keys.iter().any(|&(_, q)| q < 0) {
                    if opt.keys.iter().all(|&(c_i, q)| s.keys.get(c_i as usize) + q >= 0) {
                        sell_cands.push((si, oi, origin));
                    }
                } else if cost > 0 && cost <= funds && opt.keys.iter().all(|&(_, q)| q >= 0) {
                    key_cands.push((si, oi, origin));
                }
                continue;
            }
            if cost <= 0 || cost > funds {
                continue;
            }
            if opt.attack > 0 || opt.defense > 0 || opt.ward > 0 {
                if strict_no_hp
                    && is_disguised_hp_opt_with_rates(
                        sh,
                        oi,
                        &s.shop_counts,
                        &best_pure_atk,
                        &best_pure_def,
                    )
                {
                    diag.shop_options_pruned += 1;
                    continue;
                }
                let pgrp = if opt.cost.is_some() {
                    (sh.currency as u8, sh.counter_id, 255, 0, 0)
                } else {
                    match sh.pricing {
                        crate::model::ShopPricing::Fixed => (sh.currency as u8, sh.counter_id, 0, 0, 0),
                        crate::model::ShopPricing::Linear(a, b) => (sh.currency as u8, sh.counter_id, 1, a, b),
                        crate::model::ShopPricing::Quadratic(a, b) => (sh.currency as u8, sh.counter_id, 2, a, b),
                        crate::model::ShopPricing::Square(a) => (sh.currency as u8, sh.counter_id, 3, a, 0),
                    }
                };
                stat_cands.push((
                    si,
                    oi,
                    cost,
                    origin,
                    pgrp,
                    (opt.hp, opt.attack, opt.defense, opt.ward),
                ));
            }
        }
    }
    if !any_reachable {
        return;
    }

    let mut contact_mask = entry.rc.clone();
    contact_mask.and_not_assign(&s.done);
    let mut contact_monsters: Option<Vec<(i64, i64, i64, bool, i64)>> = None;

    for (si, oi, cost, origin, price_group, rewards) in stat_cands.iter().copied() {
        let is_fixed_opt = price_group.2 == 255 || price_group.2 == 0;
        if core.is_symmetric
            && stat_cands.iter().any(|&(si2, oi2, cost2, _, g2, r2)| {
                g2 == price_group
                    && cost2 <= cost
                    && r2.0 >= rewards.0
                    && r2.1 >= rewards.1
                    && r2.2 >= rewards.2
                    && r2.3 >= rewards.3
                    && (cost2 < cost || r2 != rewards || (si2, oi2) < (si, oi))
            })
        {
            diag.shop_options_pruned += 1;
            continue;
        }
        if score_mode == 1
            && is_fixed_opt
            && rewards.1 + rewards.2 > 0
            && stat_cands.iter().any(|&(si2, _, cost2, _, g2, r2)| {
                (si2 != si || g2 != price_group)
                    && g2.0 == price_group.0
                    && (g2.2 == 255 || g2.2 == 0)
                    && cost2 > 0
                    && (r2.1 > 0) == (rewards.1 > 0)
                    && (r2.2 > 0) == (rewards.2 > 0)
                    && ((r2.1 + r2.2) as i128 * cost as i128)
                        > ((rewards.1 + rewards.2) as i128 * cost2 as i128)
            })
        {
            diag.shop_options_pruned += 1;
            continue;
        }

        let is_nondec = |pg: (u8, i32, u8, i64, i64)| -> bool {
            match pg.2 {
                0 | 255 => true,
                1 | 2 => pg.4 >= 0,
                3 => pg.3 >= 0,
                _ => false,
            }
        };
        let mut max_steps: usize = 24;
        if core.is_symmetric && is_fixed_opt && price_group.1 < 0 && cost > 0 {
            for &(si2, oi2, cost2, _, g2, r2) in &stat_cands {
                if (si2, oi2) != (si, oi)
                    && g2.0 == price_group.0
                    && g2.1 < 0
                    && (g2.2 == 255 || g2.2 == 0)
                    && cost2 > cost
                {
                    for k in 2..=max_steps {
                        let ki = k as i128;
                        let q = (ki * cost as i128) / (cost2 as i128);
                        if q > 0
                            && q * (r2.0 as i128) >= ki * (rewards.0 as i128)
                            && q * (r2.1 as i128) >= ki * (rewards.1 as i128)
                            && q * (r2.2 as i128) >= ki * (rewards.2 as i128)
                            && q * (r2.3 as i128) >= ki * (rewards.3 as i128)
                            && (q * (cost2 as i128) < ki * (cost as i128)
                                || q * (r2.0 as i128) > ki * (rewards.0 as i128)
                                || q * (r2.1 as i128) > ki * (rewards.1 as i128)
                                || q * (r2.2 as i128) > ki * (rewards.2 as i128)
                                || q * (r2.3 as i128) > ki * (rewards.3 as i128))
                        {
                            max_steps = k - 1;
                            break;
                        }
                    }
                }
            }
        } else if core.is_symmetric && price_group.1 >= 0 && cost > 0 && is_nondec(price_group) {
            let sh_cur = &core.shops[si];
            let base_cnt = s.shop_counts.get(price_group.1 as usize) as i64;
            let mut cum_costs: [i128; 25] = [0; 25];
            let mut acc: i128 = 0;
            for k in 1..=max_steps {
                let n = base_cnt + (k as i64 - 1);
                let step_c = if is_fixed_opt {
                    cost
                } else {
                    match sh_cur.pricing {
                        crate::model::ShopPricing::Fixed => cost,
                        crate::model::ShopPricing::Linear(a, b) => a + b * n,
                        crate::model::ShopPricing::Quadratic(a, b) => a + b * n * (n + 1) / 2,
                        crate::model::ShopPricing::Square(a) => a * (n + 1) * (n + 1),
                    }
                };
                if step_c <= 0 {
                    acc = i128::MAX / 4;
                } else {
                    acc = acc.saturating_add(step_c as i128);
                }
                cum_costs[k] = acc;
            }
            for &(si2, oi2, cost2, _, g2, r2) in &stat_cands {
                if (si2, oi2) != (si, oi)
                    && g2.0 == price_group.0
                    && g2.1 != price_group.1
                    && is_nondec(g2)
                    && cost2 > 0
                {
                    let c2 = cost2 as i128;
                    if c2 <= cost as i128
                        && r2.0 >= rewards.0
                        && r2.1 >= rewards.1
                        && r2.2 >= rewards.2
                        && r2.3 >= rewards.3
                        && (c2 < cost as i128 || r2 != rewards)
                    {
                        max_steps = 1;
                        break;
                    }
                    if c2 > cost as i128 {
                        for k in 2..=max_steps {
                            let ki = k as i128;
                            let cc = cum_costs[k];
                            if c2 <= cc
                                && (r2.0 as i128) >= ki * (rewards.0 as i128)
                                && (r2.1 as i128) >= ki * (rewards.1 as i128)
                                && (r2.2 as i128) >= ki * (rewards.2 as i128)
                                && (r2.3 as i128) >= ki * (rewards.3 as i128)
                                && (c2 < cc
                                    || (r2.0 as i128) > ki * (rewards.0 as i128)
                                    || (r2.1 as i128) > ki * (rewards.1 as i128)
                                    || (r2.2 as i128) > ki * (rewards.2 as i128)
                                    || (r2.3 as i128) > ki * (rewards.3 as i128))
                            {
                                max_steps = k - 1;
                                break;
                            }
                        }
                    }
                }
            }
        }
        let mut steps: Vec<(u32, StateCore<B>)> = Vec::with_capacity(max_steps);
        let mut cur_st = s.clone();
        let mut cur_tid = entry.trace_id;
        let is_gold_shop = core.shops[si].currency == ShopCurrency::Gold;
        let sh_cid = core.shops[si].counter_id;
        let is_esc_shop = sh_cid >= 0 && core.escalating_cids.contains(&(sh_cid as usize));
        for _ in 0..max_steps {
            if is_esc_shop {
                if let Some(cap) = esc_abs_cap {
                    if cur_st.shop_counts.get(sh_cid as usize) >= cap {
                        break;
                    }
                }
            }
            if let Some(nxt) = core.resolve_shop(&cur_st, si, oi, origin) {
                if is_gold_shop && !core.gold_feasible_for_keys(&nxt) {
                    break;
                }
                cur_tid = traces.push_trace(TraceNode::shop(cur_tid, si, oi));
                cur_st = nxt;
                steps.push((cur_tid, cur_st.clone()));
            } else {
                break;
            }
        }
        if steps.is_empty() {
            continue;
        }
        let n_steps = steps.len();
        diag.shop_buys += n_steps as u64;

        let mut ks: Vec<usize> = (1..=n_steps.min(4)).collect();
        let mut extra_ks: Vec<usize> = Vec::new();
        if n_steps > 4 {
            if n_steps >= 10 && !ks.contains(&(n_steps / 2)) {
                ks.push(n_steps / 2);
            }
            if !ks.contains(&n_steps) {
                ks.push(n_steps);
            }
            if contact_monsters.is_none() {
                let mut cm_vec = Vec::new();
                let mut rem_c = B::zero(core.words);
                rem_c.assign_and(&contact_mask, &core.monster_mask);
                while let Some(idx) = rem_c.pop_lsb() {
                    if let Some(en) = core.effective_enemy(idx, &s.done) {
                        let magic_bool = match en.magic {
                            crate::model::MagicKind::None => false,
                            crate::model::MagicKind::Full => true,
                            crate::model::MagicKind::Ratio(r) => r != 0.0,
                        };
                        let val = (en.hp, en.attack, en.defense, magic_bool, en.solid_gap);
                        if !cm_vec.contains(&val) {
                            cm_vec.push(val);
                            if cm_vec.len() >= 12 {
                                break;
                            }
                        }
                    }
                }
                contact_monsters = Some(cm_vec);
            }
            if let Some(cms) = contact_monsters.as_ref() {
                if !cms.is_empty() {
                    let opt = &core.shops[si].options[oi];
                    if opt.attack > 0 {
                        for &(e_hp, _, e_def, _, solid_gap) in cms {
                            if s.attack <= e_def {
                                let kb = ((e_def - s.attack).div_euclid(opt.attack) + 1) as usize;
                                if (1..=n_steps).contains(&kb) && !ks.contains(&kb) && !extra_ks.contains(&kb) {
                                    extra_ks.push(kb);
                                }
                            } else if solid_gap == 0 {
                                let cur_turns = (e_hp - 1).div_euclid(s.attack - e_def);
                                if cur_turns > 0 {
                                    let need_atk = e_def + (e_hp - 1).div_euclid(cur_turns) + 1;
                                    if need_atk > s.attack {
                                        let kt = ((need_atk - s.attack + opt.attack - 1).div_euclid(opt.attack)) as usize;
                                        if (1..=n_steps).contains(&kt) && !ks.contains(&kt) && !extra_ks.contains(&kt) {
                                            extra_ks.push(kt);
                                        }
                                    }
                                    if cur_turns >= 2 {
                                        let half_t = cur_turns.div_euclid(2) + 1;
                                        let need_atk2 = e_def + (e_hp - 1).div_euclid(half_t) + 1;
                                        if need_atk2 > s.attack {
                                            let kh = ((need_atk2 - s.attack + opt.attack - 1).div_euclid(opt.attack)) as usize;
                                            if (1..=n_steps).contains(&kh) && !ks.contains(&kh) && !extra_ks.contains(&kh) {
                                                extra_ks.push(kh);
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                    if opt.defense > 0 {
                        for pass_solid in [true, false] {
                            for &(_, e_atk, _, magic, solid_gap) in cms {
                                if (solid_gap > 0) != pass_solid || magic || s.defense >= e_atk {
                                    continue;
                                }
                                let kz = ((e_atk - s.defense + opt.defense - 1).div_euclid(opt.defense)) as usize;
                                if (1..=n_steps).contains(&kz) && !ks.contains(&kz) && !extra_ks.contains(&kz) {
                                    extra_ks.push(kz);
                                }
                            }
                        }
                    }
                }
            }
        }
        for ek in extra_ks.into_iter().take(2) {
            if !ks.contains(&ek) {
                ks.push(ek);
            }
        }
        ks.sort_unstable();
        for k in ks {
            diag.shop_candidates_generated += 1;
            let (tid, st) = &steps[k - 1];
            out_cands.push(BeamEntry {
                trace_id: *tid,
                seq_id: 0,
                state: st.clone(),
                vis: entry.vis.clone(),
                rc: entry.rc.clone(),
                blk: entry.blk.clone(),
                spares: entry.spares.clone(),
            });
        }
    }

    for (si, oi, origin) in key_cands {
        let opt = &core.shops[si].options[oi];
        let mut needed = false;
        for &(c_i, _) in opt.keys.iter() {
            let ci = c_i as usize;
            let rem_doors = core.doors_by_color[ci].count_and_not(&s.done) as i32;
            if rem_doors == 0 || s.keys.get(ci) >= rem_doors {
                continue;
            }
            if s.keys.get(ci) == 0 && core.doors_by_color[ci].intersects(&contact_mask) {
                needed = true;
                break;
            }
        }
        if !needed {
            diag.shop_options_pruned += 1;
            continue;
        }
        let nxt = match core.resolve_shop(s, si, oi, origin) {
            Some(ns) => ns,
            None => continue,
        };
        diag.shop_buys += 1;
        diag.shop_candidates_generated += 1;
        if let Some(nsp) = core.keys_spare(&nxt) {
            let tid = traces.push_trace(TraceNode::shop(entry.trace_id, si, oi));
            out_cands.push(BeamEntry {
                trace_id: tid,
                seq_id: 0,
                state: nxt,
                vis: entry.vis.clone(),
                rc: entry.rc.clone(),
                blk: entry.blk.clone(),
                spares: nsp,
            });
        } else {
            diag.key_feasibility_pruned += 1;
            diag.shop_candidates_pruned += 1;
        }
    }

    for (si, oi, origin) in sell_cands {
        let mut cur_st = s.clone();
        let mut cur_tid = entry.trace_id;
        let mut first_cand: Option<BeamEntry<B>> = None;
        let mut last_cand: Option<BeamEntry<B>> = None;
        for step_i in 0..16 {
            let ocell = if core.shops[si].remote { cur_st.at_cell } else { origin };
            let nxt = match core.resolve_shop(&cur_st, si, oi, ocell) {
                Some(ns) => ns,
                None => break,
            };
            let nsp = match core.keys_spare(&nxt) {
                Some(sp) => sp,
                None => break,
            };
            cur_tid = traces.push_trace(TraceNode::shop(cur_tid, si, oi));
            cur_st = nxt;
            let cand = BeamEntry {
                trace_id: cur_tid,
                seq_id: 0,
                state: cur_st.clone(),
                vis: entry.vis.clone(),
                rc: entry.rc.clone(),
                blk: entry.blk.clone(),
                spares: nsp,
            };
            if step_i == 0 {
                first_cand = Some(cand.clone());
            }
            last_cand = Some(cand);
        }
        if let Some(fc) = first_cand {
            let has_last = last_cand.as_ref().map_or(false, |lc| lc.trace_id != fc.trace_id);
            diag.shop_buys += 1;
            diag.shop_candidates_generated += 1;
            out_cands.push(fc);
            if has_last {
                if let Some(lc) = last_cand {
                    diag.shop_buys += 1;
                    diag.shop_candidates_generated += 1;
                    out_cands.push(lc);
                }
            }
        } else {
            diag.key_feasibility_pruned += 1;
            diag.shop_candidates_pruned += 1;
        }
    }
}

fn expand_shop_hp_for_entry<B: BitSet, T: TraceSink>(
    core: &TowerCore<B>,
    traces: &mut T,
    entry: &BeamEntry<B>,
    hp_cap: i64,
    defer_hp_buys: bool,
    esc_abs_cap: Option<u32>,
    diag: &mut SearchDiag,
    hp_extra: &mut Vec<BeamEntry<B>>,
) {
    let s = &entry.state;
    if !core.has_shop_funds(s) {
        return;
    }
    let mut cm = B::zero(core.words);
    cm.assign_and_not(&entry.rc, &s.done);
    cm.and_assign(&core.monster_mask);
    if cm.is_zero() {
        return;
    }
    let mut has_near_lethal = false;
    let mut has_affordable = false;
    while let Some(idx) = cm.pop_lsb() {
        if let Some(loss) = core.battle_loss(idx, s.attack, s.defense, s.ward, s.hp, Some(&s.done)) {
            if loss < s.hp {
                has_affordable = true;
                if defer_hp_buys {
                    return;
                }
            } else if loss < s.hp + hp_cap {
                has_near_lethal = true;
                if !defer_hp_buys {
                    break;
                }
            }
        }
    }
    if !has_near_lethal || (defer_hp_buys && has_affordable) {
        return;
    }
    let max_hp_steps = if defer_hp_buys { 2 } else { 4 };
    for si in 0..core.shops.len() {
        if !core.is_shop_avail(&entry.vis, &s.done, si) {
            continue;
        }
        let sh = &core.shops[si];
        if let Some(cap) = esc_abs_cap {
            if sh.counter_id >= 0
                && core.escalating_cids.contains(&(sh.counter_id as usize))
                && s.shop_counts.get(sh.counter_id as usize) >= cap
            {
                continue;
            }
        }
        if core.shop_balance(s, sh.currency) <= 0 {
            continue;
        }
        let origin = match core.pick_shop_origin(&entry.vis, si, s.at_cell) {
            Some(c) => c,
            None => continue,
        };
        for (oi, opt) in sh.options.iter().enumerate() {
            if opt.hp <= 0 || !opt.keys.is_empty() || opt.attack > 0 || opt.defense > 0 || opt.ward > 0 {
                continue;
            }
            let mut cur_st = s.clone();
            let mut cur_tid = entry.trace_id;
            let sh_cid = sh.counter_id;
            let is_esc_shop = sh_cid >= 0 && core.escalating_cids.contains(&(sh_cid as usize));
            for _ in 0..max_hp_steps {
                if is_esc_shop {
                    if let Some(cap) = esc_abs_cap {
                        if cur_st.shop_counts.get(sh_cid as usize) >= cap {
                            break;
                        }
                    }
                }
                let ocell = if sh.remote { cur_st.at_cell } else { origin };
                if let Some(nxt) = core.resolve_shop(&cur_st, si, oi, ocell) {
                    if sh.currency == ShopCurrency::Gold && !core.gold_feasible_for_keys(&nxt) {
                        break;
                    }
                    cur_tid = traces.push_trace(TraceNode::shop(cur_tid, si, oi));
                    cur_st = nxt;
                    hp_extra.push(BeamEntry {
                        trace_id: cur_tid,
                        seq_id: 0,
                        state: cur_st.clone(),
                        vis: entry.vis.clone(),
                        rc: entry.rc.clone(),
                        blk: entry.blk.clone(),
                        spares: entry.spares.clone(),
                    });
                    diag.shop_buys += 1;
                    diag.shop_candidates_generated += 1;
                } else {
                    break;
                }
            }
        }
    }
}

#[allow(clippy::too_many_arguments)]
fn expand_shop_beam<B: BitSet>(
    core: &TowerCore<B>,
    heur: &mut HeuristicRuntime,
    traces: &mut Vec<TraceNode>,
    next_seq: &mut u64,
    beam: Vec<BeamEntry<B>>,
    width: usize,
    sig_mask: &B,
    allow_hp_buys: bool,
    macro_cap_frac: f64,
    goal_progress_bonus: f64,
    diversity_mode: u8,
    score_mode: u8,
    defer_hp_buys: bool,
    shop_bucketing: bool,
    diag: &mut SearchDiag,
) -> Vec<BeamEntry<B>> {
    let mut dedup: FxHashMap<ParetoKey<B>, Vec<BeamEntry<B>>> = FxHashMap::default();
    let keep_fn = |dedup: &mut FxHashMap<ParetoKey<B>, Vec<BeamEntry<B>>>,
                   diag: &mut SearchDiag,
                   entry: BeamEntry<B>| {
        let k = make_pareto_key(core, &entry.state, &entry.vis);
        let vec_ref = dedup.entry(k).or_default();
        let dropped = retain_currency_pareto(vec_ref, entry, core.has_xp_shops, core.has_lp_shops);
        if dropped > 0 {
            let d = dropped as u64;
            diag.currency_pareto_dropped += d;
            diag.shop_candidates_pruned += d;
        }
    };

    let esc_abs_cap = heur.escalating_abs_buy_cap();
    if beam.len() >= PAR_SHOP_THRESHOLD {
        let sub_len = ((beam.len() + PAR_MAX_TASKS - 1) / PAR_MAX_TASKS).max(16);
        let par_results: Vec<(LocalTraceBuf, SearchDiag, Vec<(bool, BeamEntry<B>)>)> = beam
            .par_chunks(sub_len)
            .map(|sub| {
                let mut lt = LocalTraceBuf::default();
                let mut ld = SearchDiag::default();
                let mut cands = Vec::with_capacity(sub.len() * 6);
                let mut scratch = Vec::with_capacity(32);
                for entry in sub {
                    cands.push((true, entry.clone()));
                    scratch.clear();
                    expand_shop_stat_key_for_entry(
                        core,
                        &mut lt,
                        entry,
                        score_mode,
                        allow_hp_buys,
                        esc_abs_cap,
                        &mut ld,
                        &mut scratch,
                    );
                    for c in scratch.drain(..) {
                        cands.push((false, c));
                    }
                }
                (lt, ld, cands)
            })
            .collect();
        for (lt, ld, cands) in par_results {
            let base = lt.flush_into(traces);
            diag.merge_from(&ld);
            for (is_orig, mut c) in cands {
                if !is_orig {
                    c.trace_id = remap_tid(c.trace_id, base);
                    *next_seq += 1;
                    c.seq_id = *next_seq;
                }
                keep_fn(&mut dedup, diag, c);
            }
        }
    } else {
        let mut local_cands = Vec::new();
        for entry in beam.iter() {
            keep_fn(&mut dedup, diag, entry.clone());
            local_cands.clear();
            expand_shop_stat_key_for_entry(
                core,
                traces,
                entry,
                score_mode,
                allow_hp_buys,
                esc_abs_cap,
                diag,
                &mut local_cands,
            );
            for mut c in local_cands.drain(..) {
                *next_seq += 1;
                c.seq_id = *next_seq;
                keep_fn(&mut dedup, diag, c);
            }
        }
    }

    let mut out: Vec<BeamEntry<B>> = dedup.into_values().flatten().collect();
    out.sort_by_key(|e| e.seq_id);

    let cap = (width * 2).max(width);
    if out.len() > cap {
        let before_cap = out.len();
        out = select_diverse_beam(
            core,
            heur,
            out,
            cap,
            sig_mask,
            true,
            allow_hp_buys,
            macro_cap_frac,
            goal_progress_bonus,
            diversity_mode,
            shop_bucketing,
        );
        let dropped = (before_cap - out.len()) as u64;
        diag.beam_truncated_count += 1;
        diag.beam_dropped += dropped;
        diag.shop_candidates_pruned += dropped;
    }

    if allow_hp_buys && core.max_pure_hp_buy > 0 {
        let mut hp_extra: Vec<BeamEntry<B>> = Vec::new();
        let hp_cap = (if defer_hp_buys { 2 } else { 4 }) * core.max_pure_hp_buy;
        if beam.len() >= PAR_SHOP_THRESHOLD {
            let sub_len = ((beam.len() + PAR_MAX_TASKS - 1) / PAR_MAX_TASKS).max(16);
            let par_hp: Vec<(LocalTraceBuf, SearchDiag, Vec<BeamEntry<B>>)> = beam
                .par_chunks(sub_len)
                .map(|sub| {
                    let mut lt = LocalTraceBuf::default();
                    let mut ld = SearchDiag::default();
                    let mut cands = Vec::with_capacity(sub.len());
                    for entry in sub {
                        expand_shop_hp_for_entry(core, &mut lt, entry, hp_cap, defer_hp_buys, esc_abs_cap, &mut ld, &mut cands);
                    }
                    (lt, ld, cands)
                })
                .collect();
            for (lt, ld, cands) in par_hp {
                let base = lt.flush_into(traces);
                diag.merge_from(&ld);
                for mut c in cands {
                    c.trace_id = remap_tid(c.trace_id, base);
                    *next_seq += 1;
                    c.seq_id = *next_seq;
                    hp_extra.push(c);
                }
            }
        } else {
            let mut local_hp = Vec::new();
            for entry in beam.iter() {
                local_hp.clear();
                expand_shop_hp_for_entry(core, traces, entry, hp_cap, defer_hp_buys, esc_abs_cap, diag, &mut local_hp);
                for mut c in local_hp.drain(..) {
                    *next_seq += 1;
                    c.seq_id = *next_seq;
                    hp_extra.push(c);
                }
            }
        }
        if !hp_extra.is_empty() {
            out.extend(hp_extra.into_iter().take(width));
        }
    }

    out
}

fn find_breakthrough_macros<B: BitSet>(
    core: &TowerCore<B>,
    state: &StateCore<B>,
    contact_mask: &B,
    visited: &B,
    allowed_door_mask: &B,
) -> Vec<Vec<usize>> {
    if !core.gem_mask.intersects_not(&state.done)
        && !core.key_mask.intersects_not(&state.done)
        && !core.hp_mask.intersects_not(&state.done)
    {
        return Vec::new();
    }

    let mut base_blocked = B::zero(core.words);
    for (idx, bmask) in core.single_blockers.iter() {
        if !state.done.test(*idx) {
            base_blocked.or_assign(bmask);
        }
    }
    for (grp, req) in core.extra_blocked.iter() {
        if !state.done.contains_all(req) {
            base_blocked.set(*grp);
        }
    }

    struct MacroQ<B: BitSet> {
        vis: B,
        added: B,
        keys: KeyArray,
        loss: i64,
        seq: Vec<usize>,
        extra: Vec<usize>,
    }

    let mut q: std::collections::VecDeque<MacroQ<B>> = std::collections::VecDeque::new();
    let mut rem_c = contact_mask.clone();
    while let Some(idx) = rem_c.pop_lsb() {
        if core.boss_index == Some(idx) {
            continue;
        }
        let step_loss: i64;
        let mut keys_next = state.keys.clone();
        match &core.events[idx] {
            EventKindData::Door(col) => {
                if !allowed_door_mask.test(idx) || state.keys.get(*col as usize) <= 0 {
                    continue;
                }
                step_loss = 0;
                keys_next.add_at(*col as usize, -1);
            }
            EventKindData::Monster(_) => {
                match core.battle_loss(idx, state.attack, state.defense, state.ward, state.hp, Some(&state.done)) {
                    Some(l) if l < state.hp => step_loss = l,
                    _ => continue,
                }
            }
            _ => continue,
        }

        let g = core.event_group[idx];
        if g < 0 {
            continue;
        }
        let gu = g as usize;
        let mut done_next = state.done.clone();
        done_next.set(idx);
        let mut blocked_next = base_blocked.clone();
        if let Some(gg) = core.gate_grp {
            if done_next.contains_all(&core.sentries) {
                blocked_next.clear(gg);
            }
        }
        let mut vis_next = visited.clone();
        let mut frontier = B::zero(core.words);
        frontier.or_and_not2(&core.edges[gu], &blocked_next, &vis_next);
        let mut new_contacts = Vec::new();
        let mut found_reward = false;
        while let Some(grp) = frontier.pop_lsb() {
            vis_next.set(grp);
            frontier.or_and_not2(&core.edges[grp], &blocked_next, &vis_next);
            for &ciu in core.group_contacts_list[grp].iter() {
                let ci = ciu as usize;
                if !done_next.test(ci) && !contact_mask.test(ci) {
                    let is_reward = match &core.events[ci] {
                        EventKindData::Stat { .. } | EventKindData::Key(_) => true,
                        EventKindData::Hp(v) => *v >= 150 || *v > step_loss,
                        _ => false,
                    };
                    if is_reward {
                        found_reward = true;
                        break;
                    }
                    new_contacts.push(ci);
                }
            }
            if found_reward {
                break;
            }
        }
        if found_reward || vis_next == *visited || new_contacts.is_empty() {
            continue;
        }
        let mut added = B::zero(core.words);
        added.set(idx);
        q.push_back(MacroQ {
            vis: vis_next,
            added,
            keys: keys_next,
            loss: step_loss,
            seq: vec![idx],
            extra: new_contacts,
        });
    }

    let mut best_by_reward: Vec<(B, i64, Vec<usize>)> = Vec::new();
    let mut popped = 0;
    while popped < 12 {
        let cur = match q.pop_front() {
            Some(c) => c,
            None => break,
        };
        popped += 1;
        let mut done_cur = state.done.clone();
        done_cur.or_assign(&cur.added);

        for &idx in &cur.extra {
            if done_cur.test(idx) || core.boss_index == Some(idx) {
                continue;
            }
            let step_loss: i64;
            let mut keys_next = cur.keys.clone();
            match &core.events[idx] {
                EventKindData::Door(col) => {
                    if !allowed_door_mask.test(idx) || cur.keys.get(*col as usize) <= 0 {
                        continue;
                    }
                    step_loss = 0;
                    keys_next.add_at(*col as usize, -1);
                }
                EventKindData::Monster(_) => {
                    match core.battle_loss(idx, state.attack, state.defense, state.ward, state.hp - cur.loss, Some(&done_cur)) {
                        Some(l) if cur.loss + l < state.hp => step_loss = l,
                        _ => continue,
                    }
                }
                _ => continue,
            }
            let g = core.event_group[idx];
            if g < 0 {
                continue;
            }
            let gu = g as usize;
            let loss_next = cur.loss + step_loss;
            let mut added_next = cur.added.clone();
            added_next.set(idx);
            let mut done_next = state.done.clone();
            done_next.or_assign(&added_next);

            let mut blocked_next = base_blocked.clone();
            if let Some(gg) = core.gate_grp {
                if done_next.contains_all(&core.sentries) {
                    blocked_next.clear(gg);
                }
            }
            let mut vis_next = cur.vis.clone();
            let mut frontier = B::zero(core.words);
            frontier.or_and_not2(&core.edges[gu], &blocked_next, &vis_next);
            let mut rewards_hit = B::zero(core.words);
            let mut next_extra = Vec::new();
            while let Some(grp) = frontier.pop_lsb() {
                vis_next.set(grp);
                frontier.or_and_not2(&core.edges[grp], &blocked_next, &vis_next);
                for &ciu in core.group_contacts_list[grp].iter() {
                    let ci = ciu as usize;
                    if done_next.test(ci) {
                        continue;
                    }
                    match &core.events[ci] {
                        EventKindData::Stat { .. } | EventKindData::Key(_) => rewards_hit.set(ci),
                        EventKindData::Hp(v) if *v >= 150 || *v > loss_next => rewards_hit.set(ci),
                        EventKindData::Door(_) | EventKindData::Monster(_) => next_extra.push(ci),
                        _ => {}
                    }
                }
            }

            let mut next_seq = cur.seq.clone();
            next_seq.push(idx);
            if !rewards_hit.is_zero() {
                if let Some(entry) = best_by_reward.iter_mut().find(|(rm, _, _)| *rm == rewards_hit) {
                    if loss_next < entry.1 {
                        entry.1 = loss_next;
                        entry.2 = next_seq;
                    }
                } else {
                    best_by_reward.push((rewards_hit, loss_next, next_seq));
                }
            } else if next_seq.len() < 2 && !next_extra.is_empty() {
                q.push_back(MacroQ {
                    vis: vis_next,
                    added: added_next,
                    keys: keys_next,
                    loss: loss_next,
                    seq: next_seq,
                    extra: next_extra,
                });
            }
        }
    }

    best_by_reward.sort_by(|a, b| a.1.cmp(&b.1).then_with(|| a.2.len().cmp(&b.2.len())));
    best_by_reward.into_iter().take(3).map(|(_, _, s)| s).collect()
}

fn find_rank_up_macro<B: BitSet>(
    core: &TowerCore<B>,
    state: &StateCore<B>,
    contact_mask: &B,
    allowed_mask: Option<&B>,
) -> Option<Vec<usize>> {
    if (state.rank as usize) >= core.growth.len() {
        return None;
    }
    let need_xp = core.growth[state.rank as usize].0 - state.xp;
    if need_xp <= 0 {
        return None;
    }

    let mut rem = contact_mask.clone();
    if let Some(am) = allowed_mask {
        rem.and_assign(am);
    }
    let mut options: Vec<(i64, i64, usize)> = Vec::new();
    let mut xp_sum = 0i64;
    while let Some(idx) = rem.pop_lsb() {
        if core.boss_index == Some(idx) {
            continue;
        }
        if let EventKindData::Monster(en) = &core.events[idx] {
            if en.xp <= 0 || en.xp >= need_xp {
                continue;
            }
            if let Some(loss) = core.battle_loss(idx, state.attack, state.defense, state.ward, state.hp, Some(&state.done)) {
                if loss < state.hp {
                    options.push((loss, en.xp, idx));
                    xp_sum += en.xp;
                }
            }
        }
    }
    if xp_sum < need_xp {
        return None;
    }
    options.sort_by(|a, b| {
        (a.0 as f64 / a.1 as f64)
            .total_cmp(&(b.0 as f64 / b.1 as f64))
            .then_with(|| a.0.cmp(&b.0))
            .then_with(|| a.2.cmp(&b.2))
    });
    options.truncate(16);

    let mut dp: FxHashMap<i64, (i64, Vec<usize>)> = FxHashMap::default();
    dp.insert(0, (0, Vec::new()));
    for (loss, xp, idx) in options {
        let keys_vals: Vec<(i64, i64, Vec<usize>)> =
            dp.iter().map(|(&cx, (cl, seq))| (cx, *cl, seq.clone())).collect();
        for (cur_xp, cur_loss, seq) in keys_vals {
            let nl = cur_loss + loss;
            if nl >= state.hp {
                continue;
            }
            let nx = need_xp.min(cur_xp + xp);
            let mut nseq = seq;
            nseq.push(idx);
            match dp.get_mut(&nx) {
                Some(old) if nl >= old.0 => {}
                Some(old) => *old = (nl, nseq),
                None => {
                    dp.insert(nx, (nl, nseq));
                }
            }
        }
    }
    dp.get(&need_xp).and_then(|(_, seq)| {
        if seq.len() >= 2 {
            Some(seq.clone())
        } else {
            None
        }
    })
}

fn execute_chain<B: BitSet, T: TraceSink>(
    core: &TowerCore<B>,
    traces: &mut T,
    mut cur_trace: u32,
    mut cur_st: StateCore<B>,
    mut vis: B,
    mut rc: B,
    mut blk: B,
    seq: &[usize],
    allowed_mask: Option<&B>,
    defer_leaf_hp_enabled: bool,
) -> Option<(u32, StateCore<B>, B, B, B)> {
    for &idx in seq {
        if cur_st.done.test(idx) {
            continue;
        }
        if !rc.test(idx) {
            return None;
        }
        let origin = core.pick_origin(&vis, idx)?;
        let nxt = core.resolve(&cur_st, idx, origin)?;
        if core.keys_spare(&nxt).is_none() {
            return None;
        }
        let (nv, nc, nb) = core.step_reach_inc(&nxt.done, nxt.at_cell, &vis, &rc, &blk, idx);
        let tid = traces.push_trace(TraceNode::event(cur_trace, idx));
        let (ctid, cst, cv, crc, cblk) =
            push_trace_chain(traces, tid, core, nxt, nv, nc, nb, allowed_mask, defer_leaf_hp_enabled);
        cur_trace = ctid;
        cur_st = cst;
        vis = cv;
        rc = crc;
        blk = cblk;
    }
    Some((cur_trace, cur_st, vis, rc, blk))
}

#[allow(clippy::too_many_arguments)]
fn buy_frontier_mand_keys<B: BitSet, T: TraceSink>(
    core: &TowerCore<B>,
    traces: &mut T,
    parent_trace: u32,
    s0: &StateCore<B>,
    vis: &B,
    contact_mask: &B,
    diag: &mut SearchDiag,
) -> (u32, StateCore<B>) {
    if contact_mask.is_zero() {
        return (parent_trace, s0.clone());
    }
    let mut cur_tid = parent_trace;
    let mut cur_st = s0.clone();
    for c in 0..core.num_keys {
        if !core.mandatory_by_color[c].intersects(contact_mask) {
            continue;
        }
        if cur_st.keys.get(c) != 0 {
            continue;
        }
        let mut best: Option<(f64, usize, usize, u32)> = None;
        for si in 0..core.shops.len() {
            if !core.is_shop_avail(vis, &cur_st.done, si) {
                continue;
            }
            let sh = &core.shops[si];
            let funds = core.shop_balance(&cur_st, sh.currency);
            if funds <= 0 {
                continue;
            }
            let orig = match core.pick_shop_origin(vis, si, cur_st.at_cell) {
                Some(v) => v,
                None => continue,
            };
            for (oi, opt) in sh.options.iter().enumerate() {
                if opt.keys.len() != 1 || opt.keys[0].0 as usize != c {
                    continue;
                }
                let q = opt.keys[0].1;
                if q <= 0 {
                    continue;
                }
                let cost = sh.price(oi, &cur_st.shop_counts);
                if cost <= 0 || cost > funds {
                    continue;
                }
                let ratio = cost as f64 / q as f64;
                if best.as_ref().is_none_or(|b| ratio < b.0) {
                    best = Some((ratio, si, oi, orig));
                }
            }
        }
        if let Some((_, si, oi, orig)) = best {
            let ocell = if core.shops[si].remote { cur_st.at_cell } else { orig };
            if let Some(nxt) = core.resolve_shop(&cur_st, si, oi, ocell) {
                cur_tid = traces.push_trace(TraceNode::shop(cur_tid, si, oi));
                cur_st = nxt;
                diag.shop_buys += 1;
            }
        }
    }
    (cur_tid, cur_st)
}

#[allow(clippy::too_many_arguments)]
fn cashout_before_scale<B: BitSet, T: TraceSink>(
    core: &TowerCore<B>,
    traces: &mut T,
    parent_trace: u32,
    s0: &StateCore<B>,
    vis: &B,
    contact_mask: &B,
    strict_no_hp: bool,
    diag: &mut SearchDiag,
) -> Vec<(u32, StateCore<B>)> {
    let mut results = Vec::new();
    let mut seen: FxHashSet<(i64, i64, i64, i64, i64, i64)> = FxHashSet::default();
    let keep_all: Vec<i32> = (0..core.num_keys)
        .map(|c| core.doors_by_color[c].count_and_not(&s0.done) as i32)
        .collect();
    let keep_mand: Vec<i32> = (0..core.num_keys)
        .map(|c| {
            let mand = core.mandatory_by_color[c].count_and_not(&s0.done) as i32;
            let cuts = core.disjoint_cuts[c]
                .iter()
                .filter(|cm| !s0.done.intersects(cm))
                .count() as i32;
            mand + cuts
        })
        .collect();
    let mut starts: Vec<(u32, StateCore<B>)> = Vec::new();
    if keep_mand != keep_all {
        let (mtid, mst) =
            liquidate_surplus_keys(core, traces, parent_trace, s0, vis, &keep_mand, diag);
        if mtid != parent_trace {
            starts.push((mtid, mst));
        }
    }
    let (atid, ast) =
        liquidate_surplus_keys(core, traces, parent_trace, s0, vis, &keep_all, diag);
    if atid != parent_trace {
        starts.push((atid, ast));
    }
    starts.push((parent_trace, s0.clone()));
    for (btid, bst) in &starts {
        if *btid != parent_trace {
            let sig = (bst.attack, bst.defense, bst.hp, bst.gold, bst.xp, bst.lp);
            if seen.insert(sig) {
                results.push((*btid, bst.clone()));
            }
        }
        let (prot_tid, prot_st) =
            buy_frontier_mand_keys(core, traces, *btid, bst, vis, contact_mask, diag);
        for &bias in &[0.0f64, -0.08, 0.08] {
            let (dtid, dst) = greedy_ad_drain(
                core,
                traces,
                prot_tid,
                &prot_st,
                vis,
                None,
                bias,
                strict_no_hp,
                diag,
            );
            if dtid != parent_trace {
                let sig = (dst.attack, dst.defense, dst.hp, dst.gold, dst.xp, dst.lp);
                if seen.insert(sig) {
                    results.push((dtid, dst));
                }
            }
        }
    }
    results
}

#[allow(clippy::too_many_arguments)]
fn drink_leaf_potions<B: BitSet, T: TraceSink>(
    core: &TowerCore<B>,
    traces: &mut T,
    parent_trace: u32,
    s0: &StateCore<B>,
    vis0: &B,
    rc0: &B,
    blk0: &B,
    avail_potions: &B,
    target_opt: Option<(i64, usize, u32)>,
) -> (u32, StateCore<B>, B, B, B, B) {
    let mut cur_tid = parent_trace;
    let mut cur_st = s0.clone();
    let mut cur_vis = vis0.clone();
    let mut cur_rc = rc0.clone();
    let mut cur_blk = blk0.clone();
    let mut drunk_mask = B::zero(core.words);

    let mut opts: Vec<(i64, usize)> = Vec::new();
    let mut rem = avail_potions.clone();
    while let Some(pi) = rem.pop_lsb() {
        if !cur_st.done.test(pi) {
            let hv = match core.events[pi] {
                EventKindData::Hp(v) => v,
                _ => 0,
            };
            if hv > 0 {
                opts.push((hv, pi));
            }
        }
    }
    if opts.is_empty() {
        return (cur_tid, cur_st, cur_vis, cur_rc, cur_blk, drunk_mask);
    }

    match target_opt {
        None => {
            opts.sort_by_key(|&(_, pi)| pi);
            for (_, pi) in opts {
                if let Some(orig) = core.pick_origin(&cur_vis, pi) {
                    if let Some(ns) = core.resolve(&cur_st, pi, orig) {
                        let (nv, nc, nb) = core.step_reach_inc(
                            &ns.done, ns.at_cell, &cur_vis, &cur_rc, &cur_blk, pi,
                        );
                        if !core.is_symmetric && cur_vis.intersects_not(&nv) {
                            continue;
                        }
                        cur_tid = traces.push_trace(TraceNode::event(cur_tid, pi));
                        cur_st = ns;
                        cur_vis = nv;
                        cur_rc = nc;
                        cur_blk = nb;
                        drunk_mask.set(pi);
                    }
                }
            }
        }
        Some((base_loss, m_idx, _m_origin)) => {
            let is_vamp = core.vampire_mask.test(m_idx);
            while !opts.is_empty() {
                if core
                    .pick_origin(&cur_vis, m_idx)
                    .and_then(|mo| core.resolve(&cur_st, m_idx, mo))
                    .is_some()
                {
                    break;
                }
                let pick_pos = if is_vamp {
                    opts.iter()
                        .enumerate()
                        .min_by_key(|&(_, &(hv, pi))| (hv, pi))
                        .map(|(k, _)| k)
                        .unwrap()
                } else {
                    let need = (base_loss + 1 - cur_st.hp).max(1);
                    opts.iter()
                        .enumerate()
                        .filter(|&(_, &(hv, _))| hv <= need)
                        .max_by_key(|&(_, &(hv, pi))| (hv, std::cmp::Reverse(pi)))
                        .map(|(k, _)| k)
                        .unwrap_or_else(|| {
                            opts.iter()
                                .enumerate()
                                .min_by_key(|&(_, &(hv, pi))| (hv, pi))
                                .map(|(k, _)| k)
                                .unwrap()
                        })
                };
                let (_, pi) = opts.swap_remove(pick_pos);
                if let Some(orig) = core.pick_origin(&cur_vis, pi) {
                    if let Some(ns) = core.resolve(&cur_st, pi, orig) {
                        let (nv, nc, nb) = core.step_reach_inc(
                            &ns.done, ns.at_cell, &cur_vis, &cur_rc, &cur_blk, pi,
                        );
                        if !core.is_symmetric && cur_vis.intersects_not(&nv) {
                            continue;
                        }
                        cur_tid = traces.push_trace(TraceNode::event(cur_tid, pi));
                        cur_st = ns;
                        cur_vis = nv;
                        cur_rc = nc;
                        cur_blk = nb;
                        drunk_mask.set(pi);
                    }
                }
            }
        }
    }
    (cur_tid, cur_st, cur_vis, cur_rc, cur_blk, drunk_mask)
}

#[allow(clippy::too_many_arguments)]
fn classify_reach<B: BitSet, T: TraceSink>(
    core: &TowerCore<B>,
    traces: &mut T,
    entry_trace_id: u32,
    s: &StateCore<B>,
    vis: &B,
    raw_contacts: &B,
    blocked: &B,
    contact_mask: &B,
    use_lazy: bool,
    score_mode: u8,
    allow_hp_buys: bool,
    defer_leaf_hp: bool,
    avail_leaf_hp: &B,
    allowed_ref: Option<&B>,
    idx: usize,
    nxt: StateCore<B>,
    loss: i64,
    xp_val: i64,
    origin: Option<u32>,
    max_unlocking_loss: &mut i64,
    unlocking_out: &mut Vec<(u32, StateCore<B>, B, B, B)>,
    non_unlocking_monsters: &mut Vec<(f64, i64, usize)>,
    hp_pocket_doors: &mut Vec<(u32, StateCore<B>, B, B, B)>,
    hp_pocket_monsters: &mut Vec<(f64, i64, i64, i64, u32, StateCore<B>, B, B, B)>,
    diag: &mut SearchDiag,
) {
    let strict_no_hp = score_mode == 1 && !allow_hp_buys;
    let (nv, nc, nb) =
        core.step_reach_inc(&nxt.done, nxt.at_cell, vis, raw_contacts, blocked, idx);
    let has_keys_to_sell =
        core.has_key_sell_shops && (0..core.num_keys).any(|c| s.keys.get(c) > 0);
    if !core.is_symmetric && origin.is_some() && vis.intersects_not(&nv) {
        let mut lost_leaf_hp = B::zero(core.words);
        if defer_leaf_hp && !avail_leaf_hp.is_zero() {
            let mut rem_lp = avail_leaf_hp.clone();
            while let Some(pi) = rem_lp.pop_lsb() {
                if core.pick_origin(&nv, pi).is_none() {
                    lost_leaf_hp.set(pi);
                }
            }
        }
        let has_cashout_assets =
            core.has_shops && (core.has_shop_funds(s) || has_keys_to_sell);
        let lost_shops: Vec<usize> = if has_cashout_assets {
            (0..core.shops.len())
                .filter(|&si| {
                    core.is_shop_avail(vis, &s.done, si)
                        && !core.is_shop_avail(&nv, &nxt.done, si)
                })
                .collect()
        } else {
            Vec::new()
        };
        let orig_u = origin.unwrap();
        let mut base_tid = entry_trace_id;
        let mut base_st_owned: Option<StateCore<B>> = None;
        let mut base_vis_owned: Option<B> = None;
        let mut base_rc_owned: Option<B> = None;
        let mut base_blk_owned: Option<B> = None;
        let mut drunk_resolved = false;
        if !lost_leaf_hp.is_zero() {
            let (dtid, dst, dvis, drc, dblk, dm) = drink_leaf_potions(
                core, traces, entry_trace_id, s, vis, raw_contacts, blocked, &lost_leaf_hp, None,
            );
            if !dm.is_zero() {
                base_tid = dtid;
                if let Some(dnxt) = core.resolve(&dst, idx, orig_u) {
                    drunk_resolved = true;
                    let (dnv, dnc, dnb) = core.step_reach_inc(
                        &dnxt.done, dnxt.at_cell, &dvis, &drc, &dblk, idx,
                    );
                    let mtid = traces.push_trace(TraceNode::event(dtid, idx));
                    unlocking_out.push(push_trace_chain(
                        traces, mtid, core, dnxt, dnv, dnc, dnb, allowed_ref, score_mode == 1,
                    ));
                }
                base_st_owned = Some(dst);
                base_vis_owned = Some(dvis);
                base_rc_owned = Some(drc);
                base_blk_owned = Some(dblk);
            }
        }
        let base_s = base_st_owned.as_ref().unwrap_or(s);
        let base_vis = base_vis_owned.as_ref().unwrap_or(vis);
        let base_rc = base_rc_owned.as_ref().unwrap_or(raw_contacts);
        let base_blk = base_blk_owned.as_ref().unwrap_or(blocked);

        if !lost_shops.is_empty() {
            let (fut_vis, fut_contacts) = {
                let s_idx = nxt.at_cell as usize;
                let grp = if s_idx < core.cell_to_group.len() {
                    core.cell_to_group[s_idx]
                } else {
                    -1
                };
                if grp >= 0 {
                    let zero_blk = B::zero(core.words);
                    core.fill_from_blocked(&zero_blk, grp as usize)
                } else {
                    (nv.clone(), nc.clone())
                }
            };
            let no_future_shops = !fut_vis.intersects(&core.all_shop_vis_mask);
            let mut fut_rem = fut_contacts.clone();
            fut_rem.and_not_assign(&nxt.done);
            let has_future_spend =
                fut_rem.intersects(&core.toll_mask) || fut_rem.intersects(&core.paid_trade_mask);
            let future_doors: Vec<i32> = (0..core.num_keys)
                .map(|c| {
                    let mut dm = core.doors_by_color[c].clone();
                    dm.and_not_assign(&nxt.done);
                    dm.and_assign(&fut_contacts);
                    dm.count_ones() as i32
                })
                .collect();
            let mut cashed_resolved = false;
            for (cn_tid, cn_st) in cashout_before_oneway(
                core,
                traces,
                base_tid,
                base_s,
                base_vis,
                &lost_shops,
                &future_doors,
                score_mode,
                strict_no_hp,
                diag,
            ) {
                if let Some(cnxt) = core.resolve(&cn_st, idx, orig_u) {
                    cashed_resolved = true;
                    let (cnv, cnc, cnb) = core.step_reach_inc(
                        &cnxt.done,
                        cnxt.at_cell,
                        base_vis,
                        base_rc,
                        base_blk,
                        idx,
                    );
                    let tid = traces.push_trace(TraceNode::event(cn_tid, idx));
                    unlocking_out.push(push_trace_chain(
                        traces,
                        tid,
                        core,
                        cnxt,
                        cnv,
                        cnc,
                        cnb,
                        allowed_ref,
                        score_mode == 1,
                    ));
                }
            }
            if cashed_resolved && no_future_shops && !has_future_spend {
                return;
            }
        } else if drunk_resolved {
            return;
        }
    }

    if !use_lazy
        || core.sentries.test(idx)
        || core.toll_mask.test(idx)
        || core.prereq_sources.test(idx)
        || core.scale_mask.test(idx)
        || core.paid_trade_mask.test(idx)
    {
        if loss > *max_unlocking_loss {
            *max_unlocking_loss = loss;
        }
        let tid = traces.push_trace(TraceNode::event(entry_trace_id, idx));
        unlocking_out.push(push_trace_chain(
            traces,
            tid,
            core,
            nxt,
            nv,
            nc,
            nb,
            allowed_ref,
            score_mode == 1,
        ));
        return;
    }

    let imm_new_non_hp = nc
        .words()
        .iter()
        .zip(nxt.done.words())
        .zip(contact_mask.words())
        .zip(core.hp_mask.words())
        .any(|(((&a, &b), &c), &hm)| (a & !b & !c & !hm) != 0);
    let imm_new_any = nc
        .words()
        .iter()
        .zip(nxt.done.words())
        .zip(contact_mask.words())
        .any(|((&a, &b), &c)| (a & !b & !c) != 0);
    let opened_gate = core
        .gate_grp
        .map_or(false, |gg| nv.test(gg) && !vis.test(gg));
    let opened_shop = core.has_shops
        && (0..core.shops.len())
            .any(|si| core.is_shop_avail(&nv, &nxt.done, si) && !core.is_shop_avail(vis, &s.done, si));

    let opened_new_grp = if xp_val < 0 {
        let eg = core.event_group[idx];
        nv.words()
            .iter()
            .zip(vis.words())
            .enumerate()
            .any(|(wi, (&a, &b))| {
                let mut diff = a & !b;
                if eg >= 0 && ((eg as usize) >> 6) == wi {
                    diff &= !(1u64 << ((eg as usize) & 63));
                }
                diff != 0
            })
    } else {
        false
    };

    if !imm_new_any && !opened_gate && !opened_shop && !opened_new_grp {
        if xp_val >= 0 {
            non_unlocking_monsters.push((loss as f64 / xp_val.max(1) as f64, loss, idx));
        }
        return;
    }

    let init_tid = traces.push_trace(TraceNode::event(entry_trace_id, idx));
    let (ctid, cst, cv, crc, cblk) =
        push_trace_chain(traces, init_tid, core, nxt, nv, nc, nb, allowed_ref, score_mode == 1);

    if !imm_new_non_hp && !opened_gate && !opened_shop {
        let gained_non_hp = cst
            .done
            .words()
            .iter()
            .zip(s.done.words())
            .zip(core.hp_mask.words())
            .enumerate()
            .any(|(wi, ((&cd, &sd), &hm))| {
                let mut diff = cd & !sd & !hm;
                if (idx >> 6) == wi {
                    diff &= !(1u64 << (idx & 63));
                }
                diff != 0
            });
        let gained_any = cst
            .done
            .words()
            .iter()
            .zip(s.done.words())
            .enumerate()
            .any(|(wi, (&cd, &sd))| {
                let mut diff = cd & !sd;
                if (idx >> 6) == wi {
                    diff &= !(1u64 << (idx & 63));
                }
                diff != 0
            });
        let after_new_any = crc
            .words()
            .iter()
            .zip(cst.done.words())
            .zip(contact_mask.words())
            .any(|((&a, &b), &c)| (a & !b & !c) != 0);
        let after_gate = core
            .gate_grp
            .map_or(false, |gg| cv.test(gg) && !vis.test(gg));
        let after_shop = core.has_shops
            && (0..core.shops.len())
                .any(|si| core.is_shop_avail(&cv, &cst.done, si) && !core.is_shop_avail(vis, &s.done, si));

        if !gained_non_hp && !after_new_any && !after_gate && !after_shop {
            if !gained_any {
                if xp_val >= 0 {
                    non_unlocking_monsters.push((loss as f64 / xp_val.max(1) as f64, loss, idx));
                }
                return;
            }
            if xp_val < 0 {
                hp_pocket_doors.push((ctid, cst, cv, crc, cblk));
            } else {
                let gold_val = core.effective_enemy(idx, &s.done).map_or(0, |en| en.gold);
                let net_hp = cst.hp - s.hp;
                hp_pocket_monsters.push((
                    loss as f64 / xp_val.max(1) as f64,
                    loss,
                    net_hp,
                    gold_val,
                    ctid,
                    cst,
                    cv,
                    crc,
                    cblk,
                ));
            }
            return;
        }
    } else if !core.is_full_clear
        && core.has_shops
        && core.npv_hp_per_stat > 0.0
        && xp_val >= 0
        && loss > 0
        && !opened_gate
        && !opened_shop
    {
        let after_new_any = crc
            .words()
            .iter()
            .zip(cst.done.words())
            .zip(contact_mask.words())
            .any(|((&a, &b), &c)| (a & !b & !c) != 0);
        if !after_new_any {
            let after_gate = core
                .gate_grp
                .map_or(false, |gg| cv.test(gg) && !vis.test(gg));
            let after_shop = (0..core.shops.len())
                .any(|si| core.is_shop_avail(&cv, &cst.done, si) && !core.is_shop_avail(vis, &s.done, si));
            let gained_key = (0..core.num_keys).any(|k| cst.keys.get(k) > s.keys.get(k));
            if !after_gate && !after_shop && !gained_key && cst.hp < s.hp {
                let d_hp = ((cst.hp - s.hp) + loss).max(0) as f64;
                let d_stat = ((cst.attack - s.attack).max(0)
                    + (cst.defense - s.defense).max(0)
                    + (cst.ward - s.ward).max(0)) as f64;
                let d_gold = (cst.gold - s.gold).max(0) as f64;
                let d_xp = (cst.xp - s.xp).max(0) as f64;
                let imm_val = d_hp
                    + d_stat * core.npv_hp_per_stat
                    + if core.npv_hp_per_gold > 0.0 { d_gold * core.npv_hp_per_gold } else { 0.0 }
                    + if core.npv_hp_per_xp > 0.0 { d_xp * core.npv_hp_per_xp } else { 0.0 };
                if (loss as f64) > 3.0 * imm_val {
                    hp_pocket_doors.push((ctid, cst, cv, crc, cblk));
                    return;
                }
            }
        }
    }

    if loss > *max_unlocking_loss {
        *max_unlocking_loss = loss;
    }
    unlocking_out.push((ctid, cst, cv, crc, cblk));
}

#[inline]
fn npv_exceeds_bound(
    loss: i64,
    direct_hp: i64,
    gain_gold: i64,
    gain_xp: i64,
    has_gold_sink: bool,
    has_xp_shops: bool,
    npv_g: f64,
    npv_x: f64,
) -> bool {
    if loss <= 0 {
        return false;
    }
    let mut eq = direct_hp as f64;
    if has_gold_sink && gain_gold > 0 {
        if npv_g < 0.0 {
            return false;
        }
        eq += gain_gold as f64 * npv_g;
    }
    if has_xp_shops && gain_xp > 0 {
        if npv_x < 0.0 {
            return false;
        }
        eq += gain_xp as f64 * npv_x;
    }
    (loss as f64) > eq
}

#[allow(clippy::too_many_arguments)]
fn expand_node<B: BitSet, T: TraceSink>(
    core: &TowerCore<B>,
    traces: &mut T,
    entry: &BeamEntry<B>,
    cfg: &SearchConfig<B>,
    rem_gems_mask: &B,
    use_keys_feasible: bool,
    esc_abs_cap: Option<u32>,
    diag: &mut SearchDiag,
    out: &mut Vec<(u32, StateCore<B>, B, B, B)>,
) {
    out.clear();
    let s = &entry.state;
    let vis = &entry.vis;
    let raw_contacts = &entry.rc;
    let blocked = &entry.blk;

    let mut contact_mask = B::zero(core.words);
    contact_mask.assign_and_not(raw_contacts, &s.done);
    let mut rem = match &cfg.allowed_event_mask {
        Some(am) => {
            let mut r = B::zero(core.words);
            r.assign_and(&contact_mask, am);
            r
        }
        None => contact_mask.clone(),
    };

    let extra_used = cfg.extra_door_mask.count_and(&s.done);
    let extra_avail = extra_used < cfg.extra_doors;
    let can_rank = (s.rank as usize) < core.growth.len();
    let mut rem_gems_cur = B::zero(core.words);
    rem_gems_cur.assign_and_not(rem_gems_mask, &s.done);

    let has_active_paid_trade = !core.paid_trade_mask.is_zero()
        && match &cfg.allowed_event_mask {
            Some(am) => {
                let mut active_pt = B::zero(core.words);
                active_pt.assign_and(&core.paid_trade_mask, am);
                active_pt.intersects_not(&s.done)
            }
            None => core.paid_trade_mask.intersects_not(&s.done),
        };
    let has_gold_sink = core.has_gold_shops || core.has_tolls || has_active_paid_trade;
    let can_spend_gold = has_gold_sink || core.has_xp_shops;
    let npv_active = !core.is_full_clear && !can_rank && cfg.allowed_event_mask.is_none();
    let use_lazy = cfg.lazy_hp
        && core.is_symmetric
        && !core.has_dynamic_reach
        && core.dest_event_mask.is_zero()
        && (!rem_gems_cur.is_zero() || core.has_shops)
        && cfg.allowed_event_mask.is_none();
    let strict_no_hp = cfg.score_mode == 1 && !cfg.allow_hp_buys;
    let allowed_ref = cfg.allowed_event_mask.as_ref();
    let defer_leaf_hp = cfg.score_mode == 1
        && !core.vampire_mask.is_zero()
        && !core.leaf_hp_mask.is_zero()
        && !s.done.contains_all(&core.vampire_mask);
    let mut avail_leaf_hp = B::zero(core.words);
    if defer_leaf_hp {
        avail_leaf_hp.assign_and(&contact_mask, &core.leaf_hp_mask);
        if let Some(am) = allowed_ref {
            avail_leaf_hp.and_assign(am);
        }
    }

    let mut non_unlocking_monsters: Vec<(f64, i64, usize)> = Vec::new();
    let mut unlocking_out: Vec<(u32, StateCore<B>, B, B, B)> = Vec::new();
    let mut hp_pocket_doors: Vec<(u32, StateCore<B>, B, B, B)> = Vec::new();
    let mut hp_pocket_monsters: Vec<(f64, i64, i64, i64, u32, StateCore<B>, B, B, B)> = Vec::new();
    let mut has_unaffordable_unlocking = false;
    let mut reached_goal = false;
    let mut unaffordable_unlock_monsters: Vec<(i64, usize)> = Vec::new();
    let mut unbreakable_unlock_monsters: Vec<(i64, usize)> = Vec::new();
    let mut max_unlocking_loss = 0i64;

    while let Some(idx) = rem.pop_lsb() {
        if defer_leaf_hp && avail_leaf_hp.test(idx) {
            let g_raw = core.event_group[idx];
            let unlocks_non_hp = if g_raw < 0 {
                false
            } else {
                let gu = g_raw as usize;
                let gcm = core.group_contact_mask[gu].words();
                let dw = s.done.words();
                let cw = contact_mask.words();
                let hmw = core.hp_mask.words();
                let has_hidden = (0..gcm.len()).any(|wi| (gcm[wi] & !(dw[wi] | cw[wi] | hmw[wi])) != 0);
                has_hidden
                    || (core.has_shops
                        && core.group_shops[gu]
                            .iter()
                            .any(|&si| !core.is_shop_avail(vis, &s.done, si as usize)))
            };
            if !unlocks_non_hp {
                continue;
            }
        }
        if core.boss_index == Some(idx) {
            if s.done.contains_all(&core.required) {
                let mut b_tid = entry.trace_id;
                let mut b_s_owned: Option<StateCore<B>> = None;
                let mut b_vis_owned: Option<B> = None;
                if defer_leaf_hp && !avail_leaf_hp.is_zero() {
                    let (dtid, dst, dvis, _, _, dm) = drink_leaf_potions(
                        core, traces, entry.trace_id, s, vis, raw_contacts, blocked, &avail_leaf_hp, None,
                    );
                    if !dm.is_zero() {
                        b_tid = dtid;
                        b_s_owned = Some(dst);
                        b_vis_owned = Some(dvis);
                    }
                }
                let bs = b_s_owned.as_ref().unwrap_or(s);
                let bvis = b_vis_owned.as_ref().unwrap_or(vis);
                if let Some(origin) = core.pick_origin(bvis, idx) {
                    let has_keys_to_sell =
                        core.has_key_sell_shops && (0..core.num_keys).any(|c| bs.keys.get(c) > 0);
                    if core.has_shops && (core.has_shop_funds(bs) || has_keys_to_sell) {
                        if let Some((btid, bst)) = cashout_before_boss(
                            core,
                            traces,
                            b_tid,
                            bs,
                            bvis,
                            idx,
                            origin,
                            cfg.score_mode,
                            cfg.allow_hp_buys || cfg.defer_hp_buys,
                            true,
                            diag,
                        ) {
                            reached_goal = true;
                            out.push((
                                btid,
                                bst,
                                B::zero(core.words),
                                B::zero(core.words),
                                B::zero(core.words),
                            ));
                        }
                    } else if let Some(nxt) = core.resolve(bs, idx, origin) {
                        reached_goal = true;
                        let tid = traces.push_trace(TraceNode::event(b_tid, idx));
                        out.push((
                            tid,
                            nxt,
                            B::zero(core.words),
                            B::zero(core.words),
                            B::zero(core.words),
                        ));
                    }
                    if !reached_goal {
                        diag.boss_blocked += 1;
                        if let Some(loss) = core.battle_loss(
                            idx,
                            bs.attack,
                            bs.defense,
                            bs.ward,
                            bs.hp,
                            Some(&bs.done),
                        ) {
                            if loss > max_unlocking_loss {
                                max_unlocking_loss = loss;
                            }
                        }
                    }
                }
            }
            continue;
        }

        match &core.events[idx] {
            EventKindData::Door(_) => {
                if !cfg.allowed_door_mask.test(idx)
                    && !(extra_avail && cfg.extra_door_mask.test(idx))
                {
                    continue;
                }
                if !core.is_unlocking(&s.done, vis, &contact_mask, idx) {
                    continue;
                }
                let origin = match core.pick_origin(vis, idx) {
                    Some(c) => c,
                    None => continue,
                };
                let nxt = match core.resolve(s, idx, origin) {
                    Some(ns) => ns,
                    None => continue,
                };
                let ok_k = if use_keys_feasible {
                    core.keys_feasible(&nxt)
                } else {
                    core.keys_spare(&nxt).is_some()
                };
                if !ok_k {
                    diag.key_feasibility_pruned += 1;
                    continue;
                }
                classify_reach(
                    core, traces, entry.trace_id, s, vis, raw_contacts, blocked, &contact_mask,
                    use_lazy, cfg.score_mode, cfg.allow_hp_buys, defer_leaf_hp, &avail_leaf_hp,
                    allowed_ref, idx, nxt, 0, -1, Some(origin),
                    &mut max_unlocking_loss, &mut unlocking_out, &mut non_unlocking_monsters,
                    &mut hp_pocket_doors, &mut hp_pocket_monsters, diag,
                );
            }
            EventKindData::Toll(val) => {
                if s.gold >= *val {
                    if let Some(origin) = core.pick_origin(vis, idx) {
                        if let Some(nxt) = core.resolve(s, idx, origin) {
                            classify_reach(
                                core, traces, entry.trace_id, s, vis, raw_contacts, blocked, &contact_mask,
                                use_lazy, cfg.score_mode, cfg.allow_hp_buys, defer_leaf_hp, &avail_leaf_hp,
                                allowed_ref, idx, nxt, 0, -1, Some(origin),
                                &mut max_unlocking_loss, &mut unlocking_out, &mut non_unlocking_monsters,
                                &mut hp_pocket_doors, &mut hp_pocket_monsters, diag,
                            );
                        }
                    }
                }
            }
            EventKindData::Scale { hp_n, hp_d, atk_n, atk_d, def_n, def_d, .. } => {
                if defer_leaf_hp && *hp_n > *hp_d && !avail_leaf_hp.is_zero() {
                    let (dtid, dst, dvis, drc, dblk, dm) = drink_leaf_potions(
                        core, traces, entry.trace_id, s, vis, raw_contacts, blocked, &avail_leaf_hp, None,
                    );
                    if !dm.is_zero() {
                        if let Some(d_orig) = core.pick_origin(&dvis, idx) {
                            let mut dcm = drc.clone();
                            dcm.and_not_assign(&dst.done);
                            let zero_leaf = B::zero(core.words);
                            if core.has_shops && (*atk_n > *atk_d || *def_n > *def_d) {
                                let dkeys =
                                    core.has_key_sell_shops && (0..core.num_keys).any(|c| dst.keys.get(c) > 0);
                                if core.has_shop_funds(&dst) || dkeys {
                                    for (ctid, cst) in cashout_before_scale(
                                        core, traces, dtid, &dst, &dvis, &dcm, strict_no_hp, diag,
                                    ) {
                                        if let Some(cnxt) = core.resolve(&cst, idx, d_orig) {
                                            classify_reach(
                                                core, traces, ctid, &cst, &dvis, &drc, &dblk, &dcm,
                                                use_lazy, cfg.score_mode, cfg.allow_hp_buys, false, &zero_leaf,
                                                allowed_ref, idx, cnxt, 0, -1, Some(d_orig),
                                                &mut max_unlocking_loss, &mut unlocking_out, &mut non_unlocking_monsters,
                                                &mut hp_pocket_doors, &mut hp_pocket_monsters, diag,
                                            );
                                        }
                                    }
                                }
                            }
                            if let Some(dnxt) = core.resolve(&dst, idx, d_orig) {
                                classify_reach(
                                    core, traces, dtid, &dst, &dvis, &drc, &dblk, &dcm,
                                    use_lazy, cfg.score_mode, cfg.allow_hp_buys, false, &zero_leaf,
                                    allowed_ref, idx, dnxt, 0, -1, Some(d_orig),
                                    &mut max_unlocking_loss, &mut unlocking_out, &mut non_unlocking_monsters,
                                    &mut hp_pocket_doors, &mut hp_pocket_monsters, diag,
                                );
                            }
                        }
                    }
                }
                if let Some(origin) = core.pick_origin(vis, idx) {
                    if core.has_shops && (*atk_n > *atk_d || *def_n > *def_d) {
                        let has_keys_to_sell =
                            core.has_key_sell_shops && (0..core.num_keys).any(|c| s.keys.get(c) > 0);
                        if core.has_shop_funds(s) || has_keys_to_sell {
                            for (ctid, cst) in cashout_before_scale(
                                core, traces, entry.trace_id, s, vis, &contact_mask, strict_no_hp, diag,
                            ) {
                                if let Some(cnxt) = core.resolve(&cst, idx, origin) {
                                    classify_reach(
                                        core, traces, ctid, &cst, vis, raw_contacts, blocked, &contact_mask,
                                        use_lazy, cfg.score_mode, cfg.allow_hp_buys, defer_leaf_hp, &avail_leaf_hp,
                                        allowed_ref, idx, cnxt, 0, -1, Some(origin),
                                        &mut max_unlocking_loss, &mut unlocking_out, &mut non_unlocking_monsters,
                                        &mut hp_pocket_doors, &mut hp_pocket_monsters, diag,
                                    );
                                }
                            }
                        }
                    }
                    if let Some(nxt) = core.resolve(s, idx, origin) {
                        classify_reach(
                            core, traces, entry.trace_id, s, vis, raw_contacts, blocked, &contact_mask,
                            use_lazy, cfg.score_mode, cfg.allow_hp_buys, defer_leaf_hp, &avail_leaf_hp,
                            allowed_ref, idx, nxt, 0, -1, Some(origin),
                            &mut max_unlocking_loss, &mut unlocking_out, &mut non_unlocking_monsters,
                            &mut hp_pocket_doors, &mut hp_pocket_monsters, diag,
                        );
                    }
                }
            }
            EventKindData::Trade { .. } => {
                if let Some(origin) = core.pick_origin(vis, idx) {
                    if let Some(nxt) = core.resolve(s, idx, origin) {
                        classify_reach(
                            core, traces, entry.trace_id, s, vis, raw_contacts, blocked, &contact_mask,
                            use_lazy, cfg.score_mode, cfg.allow_hp_buys, defer_leaf_hp, &avail_leaf_hp,
                            allowed_ref, idx, nxt, 0, -1, Some(origin),
                            &mut max_unlocking_loss, &mut unlocking_out, &mut non_unlocking_monsters,
                            &mut hp_pocket_doors, &mut hp_pocket_monsters, diag,
                        );
                    }
                }
            }
            EventKindData::Monster(_) => {
                let en = core.effective_enemy(idx, &s.done).unwrap();
                if core.has_shops && core.goal_guard_mask.test(idx) {
                    if let Some(boss_idx) = core.boss_index {
                        if s.done.contains_all(&core.required) {
                            let mut g_tid = entry.trace_id;
                            let mut g_s_owned: Option<StateCore<B>> = None;
                            let mut g_vis_owned: Option<B> = None;
                            let mut g_rc_owned: Option<B> = None;
                            let mut g_blk_owned: Option<B> = None;
                            if defer_leaf_hp && !avail_leaf_hp.is_zero() {
                                let (dtid, dst, dvis, drc, dblk, dm) = drink_leaf_potions(
                                    core, traces, entry.trace_id, s, vis, raw_contacts, blocked, &avail_leaf_hp, None,
                                );
                                if !dm.is_zero() {
                                    g_tid = dtid;
                                    g_s_owned = Some(dst);
                                    g_vis_owned = Some(dvis);
                                    g_rc_owned = Some(drc);
                                    g_blk_owned = Some(dblk);
                                }
                            }
                            let gs = g_s_owned.as_ref().unwrap_or(s);
                            let gvis = g_vis_owned.as_ref().unwrap_or(vis);
                            let grc = g_rc_owned.as_ref().unwrap_or(raw_contacts);
                            let gblk = g_blk_owned.as_ref().unwrap_or(blocked);
                            let has_keys_to_sell =
                                core.has_key_sell_shops && (0..core.num_keys).any(|c| gs.keys.get(c) > 0);
                            if core.has_shop_funds(gs) || has_keys_to_sell {
                                if let Some(origin) = core.pick_origin(gvis, idx) {
                                    if let Some((gtid, gst)) = cashout_before_boss(
                                        core,
                                        traces,
                                        g_tid,
                                        gs,
                                        gvis,
                                        idx,
                                        origin,
                                        cfg.score_mode,
                                        cfg.allow_hp_buys || cfg.defer_hp_buys,
                                        false,
                                        diag,
                                    ) {
                                        let (nv, nc, nb) = core.step_reach_inc(
                                            &gst.done,
                                            gst.at_cell,
                                            gvis,
                                            grc,
                                            gblk,
                                            idx,
                                        );
                                        let (ctid, cst, cv, crc, _) = push_trace_chain(
                                            traces,
                                            gtid,
                                            core,
                                            gst,
                                            nv,
                                            nc,
                                            nb,
                                            allowed_ref,
                                            cfg.score_mode == 1,
                                        );
                                        if crc.test(boss_idx)
                                            && !cst.done.test(boss_idx)
                                            && cst.done.contains_all(&core.required)
                                        {
                                            if let Some(g_orig) = core.pick_origin(&cv, boss_idx) {
                                                if let Some(g_nxt) = core.resolve(&cst, boss_idx, g_orig) {
                                                    reached_goal = true;
                                                    let bt = traces.push_trace(TraceNode::event(ctid, boss_idx));
                                                    out.push((
                                                        bt,
                                                        g_nxt,
                                                        B::zero(core.words),
                                                        B::zero(core.words),
                                                        B::zero(core.words),
                                                    ));
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                }

                let loss = match core.battle_loss(idx, s.attack, s.defense, s.ward, s.hp, Some(&s.done)) {
                    Some(l) => l,
                    None => {
                        diag.unbreakable += 1;
                        if core.has_shops && core.is_unlocking(&s.done, vis, &contact_mask, idx) {
                            unbreakable_unlock_monsters.push((en.defense, idx));
                        }
                        continue;
                    }
                };
                if loss >= s.hp {
                    if defer_leaf_hp
                        && !avail_leaf_hp.is_zero()
                        && core.is_unlocking(&s.done, vis, &contact_mask, idx)
                    {
                        if let Some(m_origin) = core.pick_origin(vis, idx) {
                            let (dtid, dst, dvis, drc, dblk, dm) = drink_leaf_potions(
                                core,
                                traces,
                                entry.trace_id,
                                s,
                                vis,
                                raw_contacts,
                                blocked,
                                &avail_leaf_hp,
                                Some((loss, idx, m_origin)),
                            );
                            if !dm.is_zero() {
                                if let Some(m_orig2) = core.pick_origin(&dvis, idx) {
                                    if let Some(nxt_m) = core.resolve(&dst, idx, m_orig2) {
                                        let (nv, nc, nb) = core.step_reach_inc(
                                            &nxt_m.done, nxt_m.at_cell, &dvis, &drc, &dblk, idx,
                                        );
                                        let mtid = traces.push_trace(TraceNode::event(dtid, idx));
                                        unlocking_out.push(push_trace_chain(
                                            traces, mtid, core, nxt_m, nv, nc, nb, allowed_ref,
                                            cfg.score_mode == 1,
                                        ));
                                        continue;
                                    }
                                }
                            }
                        }
                    }
                    diag.lethal_loss += 1;
                    if core.is_unlocking(&s.done, vis, &contact_mask, idx) {
                        if use_lazy {
                            has_unaffordable_unlocking = true;
                        }
                        if core.has_shops {
                            unaffordable_unlock_monsters.push((loss, idx));
                        }
                    }
                    continue;
                }
                if npv_active && core.dead_end_opt_mask.test(idx) && loss > 0 {
                    let de_hp = core.dead_end_pocket_hp[idx];
                    let de_g = core.dead_end_pocket_gold[idx];
                    let de_x = core.dead_end_pocket_xp[idx];
                    if npv_exceeds_bound(
                        loss,
                        de_hp,
                        de_g,
                        de_x,
                        has_gold_sink,
                        core.has_xp_shops,
                        core.npv_hp_per_gold,
                        core.npv_hp_per_xp,
                    ) {
                        diag.dead_end_pruned += 1;
                        if (has_gold_sink && de_g > 0) || (core.has_xp_shops && de_x > 0) {
                            non_unlocking_monsters.push((loss as f64 / en.xp.max(1) as f64, loss, idx));
                        }
                        continue;
                    }
                }
                if core.is_unlocking(&s.done, vis, &contact_mask, idx) {
                    if let Some(origin) = core.pick_origin(vis, idx) {
                        if let Some(nxt) = core.resolve(s, idx, origin) {
                            classify_reach(
                                core, traces, entry.trace_id, s, vis, raw_contacts, blocked, &contact_mask,
                                use_lazy, cfg.score_mode, cfg.allow_hp_buys, defer_leaf_hp, &avail_leaf_hp,
                                allowed_ref, idx, nxt, loss, en.xp, Some(origin),
                                &mut max_unlocking_loss, &mut unlocking_out, &mut non_unlocking_monsters,
                                &mut hp_pocket_doors, &mut hp_pocket_monsters, diag,
                            );
                        }
                    }
                } else {
                    non_unlocking_monsters.push((loss as f64 / en.xp.max(1) as f64, loss, idx));
                }
            }
            EventKindData::Goal | EventKindData::Breakable => {}
            _ => {
                if !core.is_symmetric
                    || core.has_dynamic_reach
                    || core.collect_skip_mask.test(idx)
                    || (defer_leaf_hp && avail_leaf_hp.test(idx))
                    || core.work_mask.test(idx)
                {
                    if let Some(origin) = core.pick_origin(vis, idx) {
                        if let Some(nxt) = core.resolve(s, idx, origin) {
                            classify_reach(
                                core, traces, entry.trace_id, s, vis, raw_contacts, blocked, &contact_mask,
                                use_lazy, cfg.score_mode, cfg.allow_hp_buys, defer_leaf_hp, &avail_leaf_hp,
                                allowed_ref, idx, nxt, 0, -1, Some(origin),
                                &mut max_unlocking_loss, &mut unlocking_out, &mut non_unlocking_monsters,
                                &mut hp_pocket_doors, &mut hp_pocket_monsters, diag,
                            );
                        }
                    }
                }
            }
        }
    }

    let mut has_unlocking = !unlocking_out.is_empty();
    out.extend(unlocking_out);

    for try_hp_rescue in if cfg.defer_hp_buys { [false, true] } else { [true, false] } {
    if has_unlocking || !core.has_shops || !core.has_shop_funds(s) {
        break;
    }
    // Shop Rescue 1: buy HP to pass minimum-loss unaffordable unlocking monster.
    if try_hp_rescue && !strict_no_hp && (!cfg.defer_hp_buys || cfg.allow_hp_buys) && !unaffordable_unlock_monsters.is_empty() {
        let &(_, m_idx) = unaffordable_unlock_monsters
            .iter()
            .min_by_key(|&&(l, _)| l)
            .unwrap();
        if let Some(m_origin) = core.pick_origin(vis, m_idx) {
            diag.shop_rescue_calls += 1;
            'r1_shops: for si in 0..core.shops.len() {
                if !core.is_shop_avail(vis, &s.done, si) {
                    continue;
                }
                let sh = &core.shops[si];
                if let Some(cap) = esc_abs_cap {
                    if sh.counter_id >= 0
                        && core.escalating_cids.contains(&(sh.counter_id as usize))
                        && s.shop_counts.get(sh.counter_id as usize) >= cap
                    {
                        continue;
                    }
                }
                if core.shop_balance(s, sh.currency) <= 0 {
                    continue;
                }
                let sh_orig = match core.pick_shop_origin(vis, si, s.at_cell) {
                    Some(c) => c,
                    None => continue,
                };
                for (oi, opt) in sh.options.iter().enumerate() {
                    if opt.hp <= 0 || !opt.keys.is_empty() {
                        continue;
                    }
                    let mut cur_st = s.clone();
                    let mut cur_tid = entry.trace_id;
                    let max_r1 = if matches!(sh.pricing, crate::model::ShopPricing::Fixed) { 48 } else { 16 };
                    let sh_cid = sh.counter_id;
                    let is_esc_shop = sh_cid >= 0 && core.escalating_cids.contains(&(sh_cid as usize));
                    for _ in 0..max_r1 {
                        if is_esc_shop {
                            if let Some(cap) = esc_abs_cap {
                                if cur_st.shop_counts.get(sh_cid as usize) >= cap {
                                    break;
                                }
                            }
                        }
                        let ocell = if sh.remote { cur_st.at_cell } else { sh_orig };
                        let nxt_sh = match core.resolve_shop(&cur_st, si, oi, ocell) {
                            Some(ns) if sh.currency != ShopCurrency::Gold || core.gold_feasible_for_keys(&ns) => ns,
                            _ => break,
                        };
                        cur_tid = traces.push_trace(TraceNode::shop(cur_tid, si, oi));
                        cur_st = nxt_sh;
                        diag.shop_buys += 1;
                        if let Some(nxt_m) = core.resolve(&cur_st, m_idx, m_origin) {
                            let (nv, nc, nb) = core.step_reach_inc(
                                &nxt_m.done,
                                nxt_m.at_cell,
                                vis,
                                raw_contacts,
                                blocked,
                                m_idx,
                            );
                            let mtid = traces.push_trace(TraceNode::event(cur_tid, m_idx));
                            out.push(push_trace_chain(
                                traces,
                                mtid,
                                core,
                                nxt_m,
                                nv,
                                nc,
                                nb,
                                allowed_ref,
                                cfg.score_mode == 1,
                            ));
                            has_unlocking = true;
                            break 'r1_shops;
                        }
                    }
                }
            }
        }
    }

    // Shop Rescue 2a & 2b: buy stat upgrades to reduce loss or break armor.
    if !try_hp_rescue
        && (!unaffordable_unlock_monsters.is_empty() || !unbreakable_unlock_monsters.is_empty())
    {
        let (r_best_atk, r_best_def) = if strict_no_hp {
            best_pure_fixed_rates(core, vis, &s.done, &s.shop_counts)
        } else {
            ([0.0; 3], [0.0; 3])
        };
        if !unaffordable_unlock_monsters.is_empty() {
            let &(prev_loss0, m_idx) = unaffordable_unlock_monsters
                .iter()
                .min_by_key(|&&(l, _)| l)
                .unwrap();
            if let Some(m_origin) = core.pick_origin(vis, m_idx) {
                diag.shop_rescue_calls += 1;
                let (magic_nz, solid_gap) = match core.effective_enemy(m_idx, &s.done) {
                    Some(en) => {
                        let m = match en.magic {
                            crate::model::MagicKind::None => false,
                            crate::model::MagicKind::Full => true,
                            crate::model::MagicKind::Ratio(r) => r != 0.0,
                        };
                        (m, en.solid_gap)
                    }
                    _ => (false, 0),
                };
                'r2a_shops: for si in 0..core.shops.len() {
                    if !core.is_shop_avail(vis, &s.done, si) {
                        continue;
                    }
                    let sh = &core.shops[si];
                    if let Some(cap) = esc_abs_cap {
                        if sh.counter_id >= 0
                            && core.escalating_cids.contains(&(sh.counter_id as usize))
                            && s.shop_counts.get(sh.counter_id as usize) >= cap
                        {
                            continue;
                        }
                    }
                    if core.shop_balance(s, sh.currency) <= 0 {
                        continue;
                    }
                    let sh_orig = match core.pick_shop_origin(vis, si, s.at_cell) {
                        Some(c) => c,
                        None => continue,
                    };
                    for (oi, opt) in sh.options.iter().enumerate() {
                        if !opt.keys.is_empty()
                            || (strict_no_hp
                                && is_blocked_hp_opt_with_rates(
                                    sh,
                                    oi,
                                    &s.shop_counts,
                                    &r_best_atk,
                                    &r_best_def,
                                ))
                            || !((opt.defense > 0 && !magic_nz)
                                || (opt.attack > 0 && solid_gap == 0)
                                || (core.use_ward && opt.ward > 0))
                        {
                            continue;
                        }
                        let mut cur_st = s.clone();
                        let mut cur_tid = entry.trace_id;
                        let mut prev_loss = prev_loss0;
                        let sh_cid = sh.counter_id;
                        let is_esc_shop = sh_cid >= 0 && core.escalating_cids.contains(&(sh_cid as usize));
                        for _ in 0..16 {
                            if is_esc_shop {
                                if let Some(cap) = esc_abs_cap {
                                    if cur_st.shop_counts.get(sh_cid as usize) >= cap {
                                        break;
                                    }
                                }
                            }
                            let ocell = if sh.remote { cur_st.at_cell } else { sh_orig };
                            let nxt_sh = match core.resolve_shop(&cur_st, si, oi, ocell) {
                                Some(ns) if sh.currency != ShopCurrency::Gold || core.gold_feasible_for_keys(&ns) => ns,
                                _ => break,
                            };
                            cur_tid = traces.push_trace(TraceNode::shop(cur_tid, si, oi));
                            cur_st = nxt_sh;
                            diag.shop_buys += 1;
                            if let Some(nxt_m) = core.resolve(&cur_st, m_idx, m_origin) {
                                let (nv, nc, nb) = core.step_reach_inc(
                                    &nxt_m.done,
                                    nxt_m.at_cell,
                                    vis,
                                    raw_contacts,
                                    blocked,
                                    m_idx,
                                );
                                let mtid = traces.push_trace(TraceNode::event(cur_tid, m_idx));
                                out.push(push_trace_chain(
                                    traces,
                                    mtid,
                                    core,
                                    nxt_m,
                                    nv,
                                    nc,
                                    nb,
                                    allowed_ref,
                                    cfg.score_mode == 1,
                                ));
                                has_unlocking = true;
                                break 'r2a_shops;
                            }
                            match core.battle_loss(m_idx, cur_st.attack, cur_st.defense, cur_st.ward, cur_st.hp, Some(&cur_st.done)) {
                                Some(nl) if nl < prev_loss => prev_loss = nl,
                                _ => break,
                            }
                        }
                    }
                }
            }
        } else if !unbreakable_unlock_monsters.is_empty() {
            let &(e_def, m_idx) = unbreakable_unlock_monsters
                .iter()
                .min_by_key(|&&(ed, _)| ed)
                .unwrap();
            if let Some(m_origin) = core.pick_origin(vis, m_idx) {
                diag.shop_rescue_calls += 1;
                'r2b_shops: for si in 0..core.shops.len() {
                    if !core.is_shop_avail(vis, &s.done, si) {
                        continue;
                    }
                    let sh = &core.shops[si];
                    if let Some(cap) = esc_abs_cap {
                        if sh.counter_id >= 0
                            && core.escalating_cids.contains(&(sh.counter_id as usize))
                            && (s.shop_counts.get(sh.counter_id as usize) as i64) >= (cap as i64)
                        {
                            continue;
                        }
                    }
                    if core.shop_balance(s, sh.currency) <= 0 {
                        continue;
                    }
                    let sh_orig = match core.pick_shop_origin(vis, si, s.at_cell) {
                        Some(c) => c,
                        None => continue,
                    };
                    for (oi, opt) in sh.options.iter().enumerate() {
                        if !opt.keys.is_empty()
                            || opt.attack <= 0
                            || (strict_no_hp
                                && is_blocked_hp_opt_with_rates(
                                    sh,
                                    oi,
                                    &s.shop_counts,
                                    &r_best_atk,
                                    &r_best_def,
                                ))
                        {
                            continue;
                        }
                        let k_break = (e_def - s.attack).div_euclid(opt.attack) + 1;
                        if !(1..=16).contains(&k_break) {
                            continue;
                        }
                        if let Some(cap) = esc_abs_cap {
                            if sh.counter_id >= 0
                                && core.escalating_cids.contains(&(sh.counter_id as usize))
                                && (s.shop_counts.get(sh.counter_id as usize) as i64) + k_break > (cap as i64)
                            {
                                continue;
                            }
                        }
                        let mut cur_st = s.clone();
                        let mut cur_tid = entry.trace_id;
                        let mut ok = true;
                        for _ in 0..k_break {
                            let ocell = if sh.remote { cur_st.at_cell } else { sh_orig };
                            if let Some(nxt_sh) = core.resolve_shop(&cur_st, si, oi, ocell) {
                                if sh.currency == ShopCurrency::Gold && !core.gold_feasible_for_keys(&nxt_sh) {
                                    ok = false;
                                    break;
                                }
                                cur_tid = traces.push_trace(TraceNode::shop(cur_tid, si, oi));
                                cur_st = nxt_sh;
                                diag.shop_buys += 1;
                            } else {
                                ok = false;
                                break;
                            }
                        }
                        if !ok {
                            continue;
                        }
                        if let Some(nxt_m) = core.resolve(&cur_st, m_idx, m_origin) {
                            let (nv, nc, nb) = core.step_reach_inc(
                                &nxt_m.done,
                                nxt_m.at_cell,
                                vis,
                                raw_contacts,
                                blocked,
                                m_idx,
                            );
                            let mtid = traces.push_trace(TraceNode::event(cur_tid, m_idx));
                            out.push(push_trace_chain(
                                traces,
                                mtid,
                                core,
                                nxt_m,
                                nv,
                                nc,
                                nb,
                                allowed_ref,
                                cfg.score_mode == 1,
                            ));
                            has_unlocking = true;
                            break 'r2b_shops;
                        }
                        let mut prev_loss =
                            core.battle_loss(m_idx, cur_st.attack, cur_st.defense, cur_st.ward, cur_st.hp, Some(&cur_st.done));
                        let sh_cid_r2b = sh.counter_id;
                        let is_esc_r2b = sh_cid_r2b >= 0 && core.escalating_cids.contains(&(sh_cid_r2b as usize));
                        for _ in 0..2 {
                            if is_esc_r2b {
                                if let Some(cap) = esc_abs_cap {
                                    if cur_st.shop_counts.get(sh_cid_r2b as usize) >= cap {
                                        break;
                                    }
                                }
                            }
                            let ocell = if sh.remote { cur_st.at_cell } else { sh_orig };
                            let nxt_sh = match core.resolve_shop(&cur_st, si, oi, ocell) {
                                Some(ns) if sh.currency != ShopCurrency::Gold || core.gold_feasible_for_keys(&ns) => ns,
                                _ => break,
                            };
                            cur_tid = traces.push_trace(TraceNode::shop(cur_tid, si, oi));
                            cur_st = nxt_sh;
                            diag.shop_buys += 1;
                            if let Some(nxt_m) = core.resolve(&cur_st, m_idx, m_origin) {
                                let (nv, nc, nb) = core.step_reach_inc(
                                    &nxt_m.done,
                                    nxt_m.at_cell,
                                    vis,
                                    raw_contacts,
                                    blocked,
                                    m_idx,
                                );
                                let mtid = traces.push_trace(TraceNode::event(cur_tid, m_idx));
                                out.push(push_trace_chain(
                                    traces,
                                    mtid,
                                    core,
                                    nxt_m,
                                    nv,
                                    nc,
                                    nb,
                                    allowed_ref,
                                    cfg.score_mode == 1,
                                ));
                                has_unlocking = true;
                                break 'r2b_shops;
                            }
                            let nl =
                                core.battle_loss(m_idx, cur_st.attack, cur_st.defense, cur_st.ward, cur_st.hp, Some(&cur_st.done));
                            match (nl, prev_loss) {
                                (Some(a), Some(b)) if a < b => prev_loss = Some(a),
                                (Some(a), None) => prev_loss = Some(a),
                                _ => break,
                            }
                        }
                    }
                }
            }
        }
    }

    } // end rescue_order

    if cfg.enable_macros
        && (!rem_gems_cur.is_zero() || core.key_mask.intersects_not(&s.done))
    {
        let seqs = find_breakthrough_macros(
            core,
            s,
            &contact_mask,
            vis,
            &cfg.allowed_door_mask,
        );
        for seq in seqs {
            if let Some(am) = allowed_ref {
                if seq.iter().any(|&i| !am.test(i)) {
                    continue;
                }
            }
            if let Some(res) = execute_chain(
                core,
                traces,
                entry.trace_id,
                s.clone(),
                vis.clone(),
                raw_contacts.clone(),
                blocked.clone(),
                &seq,
                allowed_ref,
                cfg.score_mode == 1,
            ) {
                has_unlocking = true;
                out.push(res);
            }
        }
    }

    if cfg.enable_macros && can_rank {
        if let Some(rseq) = find_rank_up_macro(core, s, &contact_mask, allowed_ref) {
            if let Some(res) = execute_chain(
                core,
                traces,
                entry.trace_id,
                s.clone(),
                vis.clone(),
                raw_contacts.clone(),
                blocked.clone(),
                &rseq,
                allowed_ref,
                cfg.score_mode == 1,
            ) {
                out.push(res);
            }
        }
    }

    if !(has_unlocking || reached_goal) {
        diag.no_unlocking += 1;
    }

    if !hp_pocket_doors.is_empty()
        && (!has_unlocking || has_unaffordable_unlocking || s.hp <= max_unlocking_loss)
    {
        out.extend(hp_pocket_doors);
    }

    let mut extra_non_unlock: Vec<(f64, i64, i64, u32, StateCore<B>, B, B, B)> = Vec::new();
    if !hp_pocket_monsters.is_empty() {
        let need_hp = !has_unlocking || has_unaffordable_unlocking;
        for (ratio, loss, net_hp, gold_val, ctid, cst, cv, crc, cblk) in hp_pocket_monsters {
            let earns_currency =
                (has_gold_sink && gold_val > 0) || (core.has_xp_shops && cst.xp > s.xp);
            if !core.is_full_clear && net_hp <= 0 && !can_rank && !earns_currency {
                continue;
            }
            if npv_active
                && net_hp <= 0
                && npv_exceeds_bound(
                    loss,
                    (net_hp + loss).max(0),
                    gold_val,
                    (cst.xp - s.xp).max(0),
                    has_gold_sink,
                    core.has_xp_shops,
                    core.npv_hp_per_gold,
                    core.npv_hp_per_xp,
                )
            {
                diag.dead_end_pruned += 1;
                if earns_currency {
                    extra_non_unlock.push((ratio, loss, gold_val, ctid, cst, cv, crc, cblk));
                }
                continue;
            }
            if need_hp || (net_hp > 0 && s.hp <= max_unlocking_loss + loss) {
                out.push((ctid, cst, cv, crc, cblk));
            } else {
                extra_non_unlock.push((ratio, loss, gold_val, ctid, cst, cv, crc, cblk));
            }
        }
    }

    if !non_unlocking_monsters.is_empty() || !extra_non_unlock.is_empty() {
        if core.is_full_clear && (rem_gems_cur.is_zero() || !has_unlocking) {
            for (_, _, idx) in non_unlocking_monsters {
                if let Some(origin) = core.pick_origin(vis, idx) {
                    if let Some(nxt) = core.resolve(s, idx, origin) {
                        let (nv, nc, nb) = core.step_reach_inc(
                            &nxt.done,
                            nxt.at_cell,
                            vis,
                            raw_contacts,
                            blocked,
                            idx,
                        );
                        let tid = traces.push_trace(TraceNode::event(entry.trace_id, idx));
                        out.push(push_trace_chain(
                            traces,
                            tid,
                            core,
                            nxt,
                            nv,
                            nc,
                            nb,
                            allowed_ref,
                            cfg.score_mode == 1,
                        ));
                    }
                }
            }
            for (_, _, _, ctid, cst, cv, crc, cblk) in extra_non_unlock {
                out.push((ctid, cst, cv, crc, cblk));
            }
        } else if can_rank {
            enum CombItem<B: BitSet> {
                Idx(usize),
                Cached((u32, StateCore<B>, B, B, B)),
            }
            let mut comb: Vec<(f64, i64, usize, CombItem<B>)> =
                Vec::with_capacity(non_unlocking_monsters.len() + extra_non_unlock.len());
            for (ord, (r, l, idx)) in non_unlocking_monsters.into_iter().enumerate() {
                comb.push((r, l, ord, CombItem::Idx(idx)));
            }
            let off = comb.len();
            for (ord, (r, l, _, ctid, cst, cv, crc, cblk)) in extra_non_unlock.into_iter().enumerate() {
                comb.push((r, l, off + ord, CombItem::Cached((ctid, cst, cv, crc, cblk))));
            }
            comb.sort_by(|a, b| {
                a.0.total_cmp(&b.0)
                    .then_with(|| a.1.cmp(&b.1))
                    .then_with(|| a.2.cmp(&b.2))
            });
            for (_, _, _, item) in comb.into_iter().take(2) {
                match item {
                    CombItem::Cached(cached) => out.push(cached),
                    CombItem::Idx(idx) => {
                        if let Some(origin) = core.pick_origin(vis, idx) {
                            if let Some(nxt) = core.resolve(s, idx, origin) {
                                let (nv, nc, nb) = core.step_reach_inc(
                                    &nxt.done,
                                    nxt.at_cell,
                                    vis,
                                    raw_contacts,
                                    blocked,
                                    idx,
                                );
                                let tid = traces.push_trace(TraceNode::event(entry.trace_id, idx));
                                out.push(push_trace_chain(
                                    traces,
                                    tid,
                                    core,
                                    nxt,
                                    nv,
                                    nc,
                                    nb,
                                    allowed_ref,
                                    cfg.score_mode == 1,
                                ));
                            }
                        }
                    }
                }
            }
        } else if can_spend_gold {
            enum CurItem<B: BitSet> {
                Idx(usize),
                Cached((u32, StateCore<B>, B, B, B)),
            }
            let mut currency_cands: Vec<(f64, i64, usize, CurItem<B>)> = Vec::new();
            let mut seen_farm_clones: Vec<(i64, i64, i64)> = Vec::new();
            let low_hp_cap = s.hp.div_euclid(4);
            let stuck_mode = !has_unlocking || !unaffordable_unlock_monsters.is_empty();
            for (ord, (_, loss, idx)) in non_unlocking_monsters.into_iter().enumerate() {
                let (mut g_drop, mut xp_drop) = match core.effective_enemy(idx, &s.done) {
                    Some(en) => (en.gold, en.xp),
                    None => (0, 0),
                };
                if core.dead_end_opt_mask.test(idx) {
                    if core.dead_end_pocket_gold[idx] > g_drop {
                        g_drop = core.dead_end_pocket_gold[idx];
                    }
                    if core.dead_end_pocket_xp[idx] > xp_drop {
                        xp_drop = core.dead_end_pocket_xp[idx];
                    }
                }
                let reward = (if has_gold_sink { g_drop } else { 0 })
                    .max(if core.has_xp_shops { xp_drop } else { 0 });
                if reward <= 0 {
                    continue;
                }
                if stuck_mode || loss == 0 || loss <= low_hp_cap {
                    let clone_sig = (loss, g_drop, xp_drop);
                    if seen_farm_clones.contains(&clone_sig) {
                        continue;
                    }
                    seen_farm_clones.push(clone_sig);
                    currency_cands.push((loss as f64 / reward as f64, loss, ord, CurItem::Idx(idx)));
                }
            }
            let off = currency_cands.len();
            for (ord, (_, loss, g_drop, ctid, cst, cv, crc, cblk)) in
                extra_non_unlock.into_iter().enumerate()
            {
                let reward = (if has_gold_sink { g_drop } else { 0 })
                    .max(if core.has_xp_shops { cst.xp - s.xp } else { 0 });
                if reward <= 0 {
                    continue;
                }
                if stuck_mode || loss == 0 || loss <= low_hp_cap {
                    currency_cands.push((
                        loss as f64 / reward as f64,
                        loss,
                        off + ord,
                        CurItem::Cached((ctid, cst, cv, crc, cblk)),
                    ));
                }
            }
            currency_cands.sort_by(|a, b| {
                a.0.total_cmp(&b.0)
                    .then_with(|| a.1.cmp(&b.1))
                    .then_with(|| a.2.cmp(&b.2))
            });
            let limit = if stuck_mode { 3 } else { 2 };
            for (_, _, _, item) in currency_cands.into_iter().take(limit) {
                match item {
                    CurItem::Cached(cached) => out.push(cached),
                    CurItem::Idx(idx) => {
                        if let Some(origin) = core.pick_origin(vis, idx) {
                            if let Some(nxt) = core.resolve(s, idx, origin) {
                                let (nv, nc, nb) = core.step_reach_inc(
                                    &nxt.done,
                                    nxt.at_cell,
                                    vis,
                                    raw_contacts,
                                    blocked,
                                    idx,
                                );
                                let tid = traces.push_trace(TraceNode::event(entry.trace_id, idx));
                                out.push(push_trace_chain(
                                    traces,
                                    tid,
                                    core,
                                    nxt,
                                    nv,
                                    nc,
                                    nb,
                                    allowed_ref,
                                    cfg.score_mode == 1,
                                ));
                            }
                        }
                    }
                }
            }
        }
    }
    if out.is_empty() && defer_leaf_hp && !avail_leaf_hp.is_zero() {
        let (dtid, dst, dvis, drc, dblk, dm) = drink_leaf_potions(
            core,
            traces,
            entry.trace_id,
            s,
            vis,
            raw_contacts,
            blocked,
            &avail_leaf_hp,
            None,
        );
        if !dm.is_zero() {
            out.push(push_trace_chain(
                traces,
                dtid,
                core,
                dst,
                dvis,
                drc,
                dblk,
                allowed_ref,
                cfg.score_mode == 1,
            ));
        }
    }
}

static RAYON_DEFAULT_INIT: std::sync::Once = std::sync::Once::new();

fn ensure_default_rayon_pool() {
    RAYON_DEFAULT_INIT.call_once(|| {
        if std::env::var_os("RAYON_NUM_THREADS").is_none() {
            let avail = std::thread::available_parallelism()
                .map(|n| n.get())
                .unwrap_or(1);
            let target = avail.min(16);
            let _ = rayon::ThreadPoolBuilder::new()
                .num_threads(target)
                .build_global();
        }
    });
}

#[inline]
fn check_is_target<B: BitSet>(
    core: &TowerCore<B>,
    cfg: &SearchConfig<B>,
    target_allows_exit: bool,
    st: &StateCore<B>,
    visited: &B,
) -> bool {
    if let Some(td) = &cfg.target_done {
        if st.done != *td || !cfg.target_comp.as_ref().map_or(false, |tc| visited == tc) {
            return false;
        }
    } else if let Some(tc) = &cfg.target_comp {
        if target_allows_exit {
            if st.at_cell != core.exit_cell && !visited.intersects(tc) {
                return false;
            }
        } else if st.at_cell == core.exit_cell || !visited.intersects(tc) {
            return false;
        }
        if let Some(ref req) = cfg.target_req_mask {
            if !st.done.contains_all(req) {
                return false;
            }
        }
    } else if st.at_cell != core.exit_cell {
        return false;
    }

    if let Some(ref anym) = cfg.target_any_mask {
        if !st.done.intersects(anym) {
            return false;
        }
    }
    if let Some(ref rvis) = cfg.require_vis_mask {
        if !visited.contains_all(rvis) {
            return false;
        }
    }
    if cfg.min_total_keys > 0 && core.total_keys(&st.keys) < cfg.min_total_keys {
        return false;
    }
    true
}

pub fn bucketed_beam_search<B: BitSet>(
    core: &TowerCore<B>,
    start_state: StateCore<B>,
    unreachable_hp: &B,
    cfg: &SearchConfig<B>,
) -> SearchOutcome<B> {
    bucketed_beam_search_multi(core, start_state, &[], unreachable_hp, cfg)
}

pub fn bucketed_beam_search_multi<B: BitSet>(
    core: &TowerCore<B>,
    start_state: StateCore<B>,
    extra_starts: &[StateCore<B>],
    unreachable_hp: &B,
    cfg: &SearchConfig<B>,
) -> SearchOutcome<B> {
    ensure_default_rayon_pool();
    let mut diag = SearchDiag::default();
    diag.ensure_bucket(core.total_work);

    let deadline = cfg.deadline_secs.map(|s| {
        if s <= 0.0 {
            Instant::now()
        } else {
            Instant::now() + Duration::from_secs_f64(s)
        }
    });
    if let Some(dl) = deadline {
        if Instant::now() >= dl {
            diag.deadline_hit += 1;
            return SearchOutcome {
                sol_seed_idx: 0,
                sol_actions: None,
                sol_hp: None,
                near_seed_idx: 0,
                near_actions: None,
                near_hp: None,
                near_state: None,
                extra_solutions: Vec::new(),
                anchors: Vec::new(),
                expanded: 0,
                diag,
            };
        }
    }

    let mut traces: Vec<TraceNode> = Vec::with_capacity(4096);
    let root0_raw = traces.push_trace(TraceNode::root_idx(0));
    let allowed_ref = cfg.allowed_event_mask.as_ref();

    let (vis0_raw, rc0_raw, blk0_raw) = core.init_reach(&start_state.done, start_state.at_cell);
    let (root_tid, root_st, vis0, rc0, blk0) = push_trace_chain(
        &mut traces,
        root0_raw,
        core,
        start_state,
        vis0_raw,
        rc0_raw,
        blk0_raw,
        allowed_ref,
        cfg.score_mode == 1,
    );

    let mut sig_mask = B::zero(core.words);
    sig_mask.assign_or(&cfg.allowed_door_mask, &core.item_mask);
    if cfg.extra_doors > 0 {
        sig_mask.or_assign(&cfg.extra_door_mask);
    }

    let has_stage_paid_trades = !core.paid_trade_mask.is_zero()
        && match allowed_ref {
            Some(am) => core.paid_trade_mask.intersects(am),
            None => true,
        };
    let use_currency_pareto = core.has_shops || core.has_tolls || has_stage_paid_trades;
    let exit_grp = core
        .cell_to_group
        .get(core.exit_cell as usize)
        .copied()
        .unwrap_or(-1);
    let target_allows_exit = cfg.target_comp.as_ref().map_or(false, |tc| {
        exit_grp >= 0 && tc.test(exit_grp as usize)
    });
    let is_milestone_comp =
        cfg.target_done.is_none() && cfg.target_comp.is_some() && !target_allows_exit;
    let effective_hp_bound_gt: Option<i64> = if cfg.hp_bound_gt.is_some() {
        cfg.hp_bound_gt
    } else if cfg.target_done.is_none()
        && cfg.target_comp.is_none()
        && !core.relaxed_keys
        && !use_currency_pareto
        && !core.has_nonmonotone_traits
        && (core.is_full_clear
            || (core.boss_final_loss < 1_000_000_000
                && core.exit_hp_bound(&root_st, unreachable_hp) >= 1))
    {
        Some(0)
    } else {
        None
    };

    let use_keys_feasible = !core.is_full_clear;
    let mut seed_roots: Vec<(u32, StateCore<B>, B, B, B, KeyArray)> =
        Vec::with_capacity(1 + extra_starts.len());
    {
        let sp0_opt = if use_keys_feasible {
            if core.keys_feasible(&root_st) {
                Some(KeyArray::from_slice(&[], core.num_keys))
            } else {
                None
            }
        } else {
            core.keys_spare(&root_st)
        };
        if let Some(sp0) = sp0_opt {
            seed_roots.push((root_tid, root_st.clone(), vis0.clone(), rc0, blk0, sp0));
        } else if extra_starts.is_empty() {
            diag.key_feasibility_pruned += 1;
            return SearchOutcome {
                sol_seed_idx: 0,
                sol_actions: None,
                sol_hp: None,
                near_seed_idx: 0,
                near_actions: None,
                near_hp: None,
                near_state: None,
                extra_solutions: Vec::new(),
                anchors: Vec::new(),
                expanded: 0,
                diag,
            };
        } else {
            diag.key_feasibility_pruned += 1;
        }
    }
    for (ei, est) in extra_starts.iter().enumerate() {
        let seed_idx = (ei + 1) as u32;
        let eraw_tid = traces.push_trace(TraceNode::root_idx(seed_idx));
        let (ev0_raw, erc0_raw, eblk0_raw) = core.init_reach(&est.done, est.at_cell);
        let (etid, eroot, ev0, erc0, eblk0) = push_trace_chain(
            &mut traces,
            eraw_tid,
            core,
            est.clone(),
            ev0_raw,
            erc0_raw,
            eblk0_raw,
            allowed_ref,
            cfg.score_mode == 1,
        );
        let esp_opt = if use_keys_feasible {
            if core.keys_feasible(&eroot) {
                Some(KeyArray::from_slice(&[], core.num_keys))
            } else {
                None
            }
        } else {
            core.keys_spare(&eroot)
        };
        if let Some(esp) = esp_opt {
            seed_roots.push((etid, eroot, ev0, erc0, eblk0, esp));
        } else {
            diag.key_feasibility_pruned += 1;
        }
    }

    if seed_roots.is_empty() {
        return SearchOutcome {
            sol_seed_idx: 0,
            sol_actions: None,
            sol_hp: None,
            near_seed_idx: 0,
            near_actions: None,
            near_hp: None,
            near_state: None,
            extra_solutions: Vec::new(),
            anchors: Vec::new(),
            expanded: 0,
            diag,
        };
    }

    if extra_starts.is_empty()
        && check_is_target(core, cfg, target_allows_exit, &seed_roots[0].1, &seed_roots[0].2)
    {
        let (sidx, actions) = TraceNode::decode_path_with_root(&traces, seed_roots[0].0);
        let rhp = seed_roots[0].1.hp;
        return SearchOutcome {
            sol_seed_idx: sidx,
            sol_actions: Some(actions.clone()),
            sol_hp: Some(rhp),
            near_seed_idx: sidx,
            near_actions: Some(actions),
            near_hp: Some(rhp),
            near_state: Some(seed_roots.into_iter().next().unwrap().1),
            extra_solutions: Vec::new(),
            anchors: Vec::new(),
            expanded: 0,
            diag,
        };
    }

    let mut heur = HeuristicRuntime::from_spec(core, &cfg.heur_spec);
    let esc_abs_cap = heur.escalating_abs_buy_cap();
    let mut prog_mask = B::zero(core.words);
    if core.is_full_clear {
        prog_mask = core.required.clone();
    } else {
        prog_mask.assign_or(&core.work_mask, &core.gem_mask);
    }

    let mut best: Option<(u32, i64, (i64, i64))> = None;
    let mut sol_by_n: FxHashMap<u32, (u32, i64, (i64, i64))> = FxHashMap::default();
    let mut anchor_map: FxHashMap<(i64, i64, u32), (f64, u32)> = FxHashMap::default();
    let mut best_near_tid = seed_roots[0].0;
    let mut best_near_state = seed_roots[0].1.clone();
    let mut best_near_req = prog_mask.count_and(&best_near_state.done);
    let mut expanded = 0u64;
    let mut next_seq = 0u64;

    let mut pareto_buckets: FxHashMap<usize, FxHashMap<ParetoKey<B>, Vec<BeamEntry<B>>>> =
        FxHashMap::default();
    let mut plain_buckets: FxHashMap<usize, FxHashMap<PlainKey<B>, BeamEntry<B>>> =
        FxHashMap::default();
    let mut b0 = usize::MAX;
    let mut max_b = core.total_work;
    let mut init_min_n: u32 = u32::MAX;

    for (stid, sst, svis, src, sblk, ssp) in seed_roots {
        init_min_n = init_min_n.min(core.escalating_buy_sum(&sst.shop_counts));
        let req_cnt = prog_mask.count_and(&sst.done);
        if better_near(cfg.score_mode, req_cnt, &sst, best_near_req, &best_near_state) {
            best_near_tid = stid;
            best_near_req = req_cnt;
            best_near_state = sst.clone();
        }
        if check_is_target(core, cfg, target_allows_exit, &sst, &svis) {
            let rk = target_rank(core, &sst, cfg.score_mode, is_milestone_comp);
            if best.map_or(true, |(_, _, crk)| rk > crk) {
                best = Some((stid, sst.hp, rk));
            }
            if cfg.shop_bucketing {
                let nb = core.escalating_buy_sum(&sst.shop_counts);
                if sol_by_n.get(&nb).map_or(true, |&(_, _, crk)| rk > crk) {
                    sol_by_n.insert(nb, (stid, sst.hp, rk));
                }
            }
        }
        let sb = core.bucket_mask.count_and(&sst.done) as usize;
        if sb < b0 {
            b0 = sb;
        }
        if sb > max_b {
            max_b = sb;
            diag.ensure_bucket(max_b);
        }
        next_seq += 1;
        let sentry = BeamEntry {
            trace_id: stid,
            seq_id: next_seq,
            state: sst,
            vis: svis,
            rc: src,
            blk: sblk,
            spares: ssp,
        };
        if use_currency_pareto {
            let rk = make_pareto_key(core, &sentry.state, &sentry.vis);
            let vec_ref = pareto_buckets.entry(sb).or_default().entry(rk).or_default();
            retain_currency_pareto(vec_ref, sentry, core.has_xp_shops, core.has_lp_shops);
        } else {
            let pk = make_plain_key(core, &sentry.state, &sentry.vis);
            let db = plain_buckets.entry(sb).or_default();
            match db.get_mut(&pk) {
                Some(old) => {
                    if old.state.hp < sentry.state.hp {
                        *old = sentry;
                    }
                }
                None => {
                    db.insert(pk, sentry);
                }
            }
        }
    }
    if b0 == usize::MAX {
        b0 = 0;
    }
    if init_min_n == u32::MAX {
        init_min_n = 0;
    }

    let default_macro_cap_frac = if core.has_shops {
        0.70
    } else if !core.perm_src_mask.is_zero() {
        0.25
    } else {
        0.70
    };
    let eff_macro_cap_frac = cfg.macro_cap_frac_override.unwrap_or(if cfg.diversity_mode != 0 {
        0.35
    } else {
        default_macro_cap_frac
    });

    let mut b_iter: isize = b0 as isize - 1;
    let mut expand_buf: Vec<(u32, StateCore<B>, B, B, B)> = Vec::with_capacity(64);

    let finish_outcome = |traces: &[TraceNode],
                          best: Option<(u32, i64, (i64, i64))>,
                          sol_by_n: FxHashMap<u32, (u32, i64, (i64, i64))>,
                          anchor_map: FxHashMap<(i64, i64, u32), (f64, u32)>,
                          best_near_tid: u32,
                          best_near_state: StateCore<B>,
                          expanded: u64,
                          diag: SearchDiag|
     -> SearchOutcome<B> {
        let (sol_seed_idx, sol_actions, sol_hp) = match best {
            Some((tid, hp, _)) => {
                let (sidx, acts) = TraceNode::decode_path_with_root(traces, tid);
                (sidx, Some(acts), Some(hp))
            }
            None => (0, None, None),
        };
        let (near_seed_idx, near_actions) = TraceNode::decode_path_with_root(traces, best_near_tid);
        let mut extra_solutions = Vec::new();
        if !sol_by_n.is_empty() {
            let best_tid = best.map(|(t, _, _)| t);
            let mut n_list: Vec<(u32, u32, i64)> = sol_by_n
                .into_iter()
                .map(|(n, (tid, hp, _))| (n, tid, hp))
                .collect();
            n_list.sort_unstable_by_key(|x| x.0);
            for (_, tid, hp) in n_list {
                if Some(tid) == best_tid {
                    continue;
                }
                let (sidx, acts) = TraceNode::decode_path_with_root(traces, tid);
                extra_solutions.push((sidx, acts, hp));
            }
        }
        let mut anchors = Vec::new();
        if !anchor_map.is_empty() {
            let mut alist: Vec<(f64, u32)> = anchor_map.into_values().collect();
            alist.sort_by(|a, b| b.0.total_cmp(&a.0));
            for (sc, tid) in alist.into_iter().take(16) {
                let (sidx, acts) = TraceNode::decode_path_with_root(traces, tid);
                anchors.push((sc, sidx, acts));
            }
        }
        SearchOutcome {
            sol_seed_idx,
            sol_actions,
            sol_hp,
            near_seed_idx,
            near_actions: Some(near_actions),
            near_hp: Some(best_near_state.hp),
            near_state: Some(best_near_state),
            extra_solutions,
            anchors,
            expanded,
            diag,
        }
    };

    #[allow(clippy::too_many_arguments)]
    fn ingest_cands<B: BitSet>(
        core: &TowerCore<B>,
        cfg: &SearchConfig<B>,
        target_allows_exit: bool,
        is_milestone: bool,
        prog_mask: &B,
        unreachable_hp: &B,
        effective_hp_bound_gt: Option<i64>,
        use_keys_feasible: bool,
        use_currency_pareto: bool,
        b: usize,
        trace_base: Option<u32>,
        cands: &mut Vec<(u32, StateCore<B>, B, B, B)>,
        max_b: &mut usize,
        expanded: &mut u64,
        next_seq: &mut u64,
        best: &mut Option<(u32, i64, (i64, i64))>,
        sol_by_n: &mut FxHashMap<u32, (u32, i64, (i64, i64))>,
        best_near_tid: &mut u32,
        best_near_req: &mut u32,
        best_near_state: &mut StateCore<B>,
        pareto_buckets: &mut FxHashMap<usize, FxHashMap<ParetoKey<B>, Vec<BeamEntry<B>>>>,
        plain_buckets: &mut FxHashMap<usize, FxHashMap<PlainKey<B>, BeamEntry<B>>>,
        diag: &mut SearchDiag,
    ) -> bool {
        for (raw_tid, new_st, cand_vis, cand_rc, cand_blk) in cands.drain(..) {
            let cand_tid = match trace_base {
                Some(base) => remap_tid(raw_tid, base),
                None => raw_tid,
            };
            *expanded += 1;
            if new_st.at_cell == core.exit_cell
                && cfg.target_done.is_none()
                && !is_milestone
                && check_is_target(core, cfg, target_allows_exit, &new_st, &cand_vis)
            {
                let rk = target_rank(core, &new_st, cfg.score_mode, false);
                if best.map_or(true, |(_, _, crk)| rk > crk) {
                    *best = Some((cand_tid, new_st.hp, rk));
                }
                if cfg.shop_bucketing {
                    let nb = core.escalating_buy_sum(&new_st.shop_counts);
                    if sol_by_n.get(&nb).map_or(true, |&(_, _, crk)| rk > crk) {
                        sol_by_n.insert(nb, (cand_tid, new_st.hp, rk));
                    }
                }
                if cfg.stop_on_first && !cfg.shop_bucketing {
                    return true;
                }
                continue;
            }

            let req_cnt = prog_mask.count_and(&new_st.done);
            if better_near(cfg.score_mode, req_cnt, &new_st, *best_near_req, best_near_state) {
                *best_near_tid = cand_tid;
                *best_near_req = req_cnt;
                *best_near_state = new_st.clone();
            }

            if check_is_target(core, cfg, target_allows_exit, &new_st, &cand_vis) {
                let rk = target_rank(core, &new_st, cfg.score_mode, is_milestone);
                if best.map_or(true, |(_, _, crk)| rk > crk) {
                    *best = Some((cand_tid, new_st.hp, rk));
                }
                if cfg.shop_bucketing {
                    let nb = core.escalating_buy_sum(&new_st.shop_counts);
                    if sol_by_n.get(&nb).map_or(true, |&(_, _, crk)| rk > crk) {
                        sol_by_n.insert(nb, (cand_tid, new_st.hp, rk));
                    }
                }
                if cfg.stop_on_first && !cfg.shop_bucketing {
                    return true;
                }
                continue;
            }
            if is_milestone && new_st.at_cell == core.exit_cell {
                continue;
            }

            if let Some(gt) = effective_hp_bound_gt {
                if core.exit_hp_bound(&new_st, unreachable_hp) <= gt {
                    diag.hp_bound_pruned += 1;
                    continue;
                }
            }

            let spares = if use_keys_feasible {
                if !core.keys_feasible(&new_st) {
                    diag.key_feasibility_pruned += 1;
                    continue;
                }
                KeyArray::from_slice(&[], core.num_keys)
            } else {
                match core.keys_spare(&new_st) {
                    Some(sp) => sp,
                    None => {
                        diag.key_feasibility_pruned += 1;
                        continue;
                    }
                }
            };

            let mut dest_b = core.bucket_mask.count_and(&new_st.done) as usize;
            if dest_b <= b {
                dest_b = b + 1;
            }
            if dest_b > *max_b {
                *max_b = dest_b;
                diag.ensure_bucket(*max_b);
            }
            *next_seq += 1;
            let cand_entry = BeamEntry {
                trace_id: cand_tid,
                seq_id: *next_seq,
                state: new_st,
                vis: cand_vis,
                rc: cand_rc,
                blk: cand_blk,
                spares,
            };

            if use_currency_pareto {
                let k = make_pareto_key(core, &cand_entry.state, &cand_entry.vis);
                let vec_ref = pareto_buckets.entry(dest_b).or_default().entry(k).or_default();
                let dropped = retain_currency_pareto(
                    vec_ref,
                    cand_entry,
                    core.has_xp_shops,
                    core.has_lp_shops,
                );
                if dropped > 0 {
                    diag.currency_pareto_dropped += dropped as u64;
                }
            } else {
                let k = make_plain_key(core, &cand_entry.state, &cand_entry.vis);
                let db = plain_buckets.entry(dest_b).or_default();
                match db.get_mut(&k) {
                    Some(old) => {
                        diag.dominated_pruned += 1;
                        if old.state.hp < cand_entry.state.hp {
                            *old = cand_entry;
                        }
                    }
                    None => {
                        db.insert(k, cand_entry);
                    }
                }
            }
        }
        false
    }

    let mut first_sol_bucket: Option<usize> = None;
    let mut zero_grace_only = false;

    while b_iter < max_b as isize {
        b_iter += 1;
        let b = b_iter as usize;
        diag.ensure_bucket(b);

        let beam: Vec<BeamEntry<B>>;
        let drops_before = diag.beam_dropped;
        if use_currency_pareto {
            let bucket = match pareto_buckets.remove(&b) {
                Some(bk) if !bk.is_empty() => bk,
                _ => continue,
            };
            diag.buckets_visited += 1;
            diag.max_bucket_progress = diag.max_bucket_progress.max(b);
            let mut raw_entries: Vec<BeamEntry<B>> = Vec::new();
            for plist in bucket.into_values() {
                let sz = plist.len().min(5);
                diag.pareto_group_sizes[sz] += 1;
                raw_entries.extend(plist);
            }
            if zero_grace_only {
                raw_entries.retain(|e| core.escalating_buy_sum(&e.state.shop_counts) == 0);
                if raw_entries.is_empty() {
                    continue;
                }
            }
            raw_entries.sort_by_key(|e| e.seq_id);
            let raw_len = raw_entries.len();
            let mut selected = select_diverse_beam(
                core,
                &mut heur,
                raw_entries,
                cfg.width,
                &sig_mask,
                core.has_shops,
                core.has_shops && cfg.allow_hp_buys,
                eff_macro_cap_frac,
                cfg.goal_progress_bonus,
                cfg.diversity_mode,
                cfg.shop_bucketing,
            );
            let dropped = raw_len - selected.len();
            if dropped > 0 {
                diag.beam_truncated_count += 1;
                diag.beam_dropped += dropped as u64;
            }
            if core.has_shops && !zero_grace_only {
                let t_sh = Instant::now();
                selected = expand_shop_beam(
                    core,
                    &mut heur,
                    &mut traces,
                    &mut next_seq,
                    selected,
                    cfg.width,
                    &sig_mask,
                    cfg.allow_hp_buys,
                    eff_macro_cap_frac,
                    cfg.goal_progress_bonus,
                    cfg.diversity_mode,
                    cfg.score_mode,
                    cfg.defer_hp_buys,
                    cfg.shop_bucketing,
                    &mut diag,
                );
                diag.shop_beam_ns += t_sh.elapsed().as_nanos() as u64;
            }
            beam = selected;
        } else {
            let bucket = match plain_buckets.remove(&b) {
                Some(bk) if !bk.is_empty() => bk,
                _ => continue,
            };
            diag.buckets_visited += 1;
            diag.max_bucket_progress = diag.max_bucket_progress.max(b);
            let mut raw_entries: Vec<BeamEntry<B>> = bucket.into_values().collect();
            raw_entries.sort_by_key(|e| e.seq_id);
            let raw_len = raw_entries.len();
            let selected = select_diverse_beam(
                core,
                &mut heur,
                raw_entries,
                cfg.width,
                &sig_mask,
                false,
                false,
                eff_macro_cap_frac,
                cfg.goal_progress_bonus,
                cfg.diversity_mode,
                cfg.shop_bucketing,
            );
            let dropped = raw_len - selected.len();
            if dropped > 0 {
                diag.beam_truncated_count += 1;
                diag.beam_dropped += dropped as u64;
            }
            beam = selected;
        }
        diag.bucket_beam_dropped[b] += diag.beam_dropped - drops_before;

        if cfg.want_anchors {
            for e in &beam {
                let sc = heur.score(core, &e.state, Some(&e.spares));
                let ak = (
                    e.state.attack.div_euclid(3),
                    e.state.defense.div_euclid(3),
                    core.escalating_buy_sum(&e.state.shop_counts),
                );
                if anchor_map.get(&ak).map_or(true, |&(psc, _)| sc > psc) {
                    anchor_map.insert(ak, (sc, e.trace_id));
                }
            }
        }

        if (cfg.shop_bucketing || !cfg.stop_on_first) && beam.len() >= PAR_EXPAND_THRESHOLD {
            enum CandBucketKey<B: BitSet> {
                Pareto(ParetoKey<B>),
                Plain(PlainKey<B>),
            }
            struct FilteredCand<B: BitSet> {
                dest_b: usize,
                trace_id: u32,
                state: StateCore<B>,
                vis: B,
                rc: B,
                blk: B,
                spares: KeyArray,
                key: CandBucketKey<B>,
            }
            struct SubChunkOut<B: BitSet> {
                lt: LocalTraceBuf,
                ld: SearchDiag,
                local_expanded: u64,
                local_best: Option<(u32, i64, (i64, i64))>,
                local_sol_by_n: Vec<(u32, u32, i64, (i64, i64))>,
                local_best_near: Option<(u32, u32, StateCore<B>)>,
                filtered: Vec<FilteredCand<B>>,
            }

            let mut processed_in_beam = 0usize;
            for chunk in beam.chunks(PAR_EXPAND_CHUNK) {
                if let Some(dl) = deadline {
                    if Instant::now() >= dl {
                        diag.deadline_hit += 1;
                        diag.nodes_expanded += processed_in_beam as u64;
                        diag.bucket_nodes_expanded[b] += processed_in_beam as u64;
                        return finish_outcome(
                            &traces,
                            best,
                            sol_by_n,
                            anchor_map,
                            best_near_tid,
                            best_near_state,
                            expanded,
                            diag,
                        );
                    }
                }

                let sub_len = ((chunk.len() + PAR_MAX_TASKS - 1) / PAR_MAX_TASKS).max(16);
                let par_subs: Vec<SubChunkOut<B>> = chunk
                    .par_chunks(sub_len)
                    .map(|sub| {
                        let mut lt = LocalTraceBuf::default();
                        let mut ld = SearchDiag::default();
                        let mut local_expand_buf: Vec<(u32, StateCore<B>, B, B, B)> =
                            Vec::with_capacity(64);
                        let mut filtered: Vec<FilteredCand<B>> =
                            Vec::with_capacity(sub.len() * 4);
                        let mut local_expanded = 0u64;
                        let mut local_best: Option<(u32, i64, (i64, i64))> = None;
                        let mut local_sol_by_n: Vec<(u32, u32, i64, (i64, i64))> = Vec::new();
                        let mut local_best_near: Option<(u32, u32, StateCore<B>)> = None;

                        for entry in sub {
                            let before_node = local_expanded;
                            expand_node(
                                core,
                                &mut lt,
                                entry,
                                cfg,
                                &core.gem_mask,
                                use_keys_feasible,
                                esc_abs_cap,
                                &mut ld,
                                &mut local_expand_buf,
                            );
                            for (cand_tid, new_st, cand_vis, cand_rc, cand_blk) in
                                local_expand_buf.drain(..)
                            {
                                local_expanded += 1;
                                if new_st.at_cell == core.exit_cell
                                    && cfg.target_done.is_none()
                                    && !is_milestone_comp
                                    && check_is_target(core, cfg, target_allows_exit, &new_st, &cand_vis)
                                {
                                    let rk = target_rank(core, &new_st, cfg.score_mode, false);
                                    if local_best.map_or(true, |(_, _, crk)| rk > crk) {
                                        local_best = Some((cand_tid, new_st.hp, rk));
                                    }
                                    if cfg.shop_bucketing {
                                        let nb = core.escalating_buy_sum(&new_st.shop_counts);
                                        local_sol_by_n.push((nb, cand_tid, new_st.hp, rk));
                                    }
                                    continue;
                                }

                                let req_cnt = prog_mask.count_and(&new_st.done);
                                if local_best_near.as_ref().map_or(true, |(_, nr, nst)| {
                                    better_near(cfg.score_mode, req_cnt, &new_st, *nr, nst)
                                }) {
                                    local_best_near = Some((cand_tid, req_cnt, new_st.clone()));
                                }

                                if check_is_target(core, cfg, target_allows_exit, &new_st, &cand_vis) {
                                    let rk = target_rank(
                                        core,
                                        &new_st,
                                        cfg.score_mode,
                                        is_milestone_comp,
                                    );
                                    if local_best.map_or(true, |(_, _, crk)| rk > crk) {
                                        local_best = Some((cand_tid, new_st.hp, rk));
                                    }
                                    if cfg.shop_bucketing {
                                        let nb = core.escalating_buy_sum(&new_st.shop_counts);
                                        local_sol_by_n.push((nb, cand_tid, new_st.hp, rk));
                                    }
                                    continue;
                                }
                                if is_milestone_comp && new_st.at_cell == core.exit_cell {
                                    continue;
                                }

                                if let Some(gt) = effective_hp_bound_gt {
                                    if core.exit_hp_bound(&new_st, unreachable_hp) <= gt {
                                        ld.hp_bound_pruned += 1;
                                        continue;
                                    }
                                }

                                let spares = if use_keys_feasible {
                                    if !core.keys_feasible(&new_st) {
                                        ld.key_feasibility_pruned += 1;
                                        continue;
                                    }
                                    KeyArray::from_slice(&[], core.num_keys)
                                } else {
                                    match core.keys_spare(&new_st) {
                                        Some(sp) => sp,
                                        None => {
                                            ld.key_feasibility_pruned += 1;
                                            continue;
                                        }
                                    }
                                };

                                let mut dest_b = core.bucket_mask.count_and(&new_st.done) as usize;
                                if dest_b <= b {
                                    dest_b = b + 1;
                                }
                                let key = if use_currency_pareto {
                                    CandBucketKey::Pareto(make_pareto_key(core, &new_st, &cand_vis))
                                } else {
                                    CandBucketKey::Plain(make_plain_key(core, &new_st, &cand_vis))
                                };
                                filtered.push(FilteredCand {
                                    dest_b,
                                    trace_id: cand_tid,
                                    state: new_st,
                                    vis: cand_vis,
                                    rc: cand_rc,
                                    blk: cand_blk,
                                    spares,
                                    key,
                                });
                            }
                            if before_node == local_expanded {
                                ld.dead_end_pruned += 1;
                            }
                        }

                        SubChunkOut {
                            lt,
                            ld,
                            local_expanded,
                            local_best,
                            local_sol_by_n,
                            local_best_near,
                            filtered,
                        }
                    })
                    .collect();

                for sub in par_subs {
                    let base = sub.lt.flush_into(&mut traces);
                    diag.merge_from(&sub.ld);
                    expanded += sub.local_expanded;
                    if let Some((btid, bhp, brk)) = sub.local_best {
                        if best.map_or(true, |(_, _, crk)| brk > crk) {
                            best = Some((remap_tid(btid, base), bhp, brk));
                        }
                    }
                    for (nb, ntid, nhp, nrk) in sub.local_sol_by_n {
                        if sol_by_n.get(&nb).map_or(true, |&(_, _, crk)| nrk > crk) {
                            sol_by_n.insert(nb, (remap_tid(ntid, base), nhp, nrk));
                        }
                    }
                    if let Some((ntid, nr, nst)) = sub.local_best_near {
                        if better_near(cfg.score_mode, nr, &nst, best_near_req, &best_near_state) {
                            best_near_tid = remap_tid(ntid, base);
                            best_near_req = nr;
                            best_near_state = nst;
                        }
                    }
                    for fc in sub.filtered {
                        let dest_b = fc.dest_b;
                        if dest_b > max_b {
                            max_b = dest_b;
                            diag.ensure_bucket(max_b);
                        }
                        next_seq += 1;
                        let cand_entry = BeamEntry {
                            trace_id: remap_tid(fc.trace_id, base),
                            seq_id: next_seq,
                            state: fc.state,
                            vis: fc.vis,
                            rc: fc.rc,
                            blk: fc.blk,
                            spares: fc.spares,
                        };
                        match fc.key {
                            CandBucketKey::Pareto(k) => {
                                let vec_ref =
                                    pareto_buckets.entry(dest_b).or_default().entry(k).or_default();
                                let dropped = retain_currency_pareto(
                                    vec_ref,
                                    cand_entry,
                                    core.has_xp_shops,
                                    core.has_lp_shops,
                                );
                                if dropped > 0 {
                                    diag.currency_pareto_dropped += dropped as u64;
                                }
                            }
                            CandBucketKey::Plain(k) => {
                                let db = plain_buckets.entry(dest_b).or_default();
                                match db.get_mut(&k) {
                                    Some(old) => {
                                        diag.dominated_pruned += 1;
                                        if old.state.hp < cand_entry.state.hp {
                                            *old = cand_entry;
                                        }
                                    }
                                    None => {
                                        db.insert(k, cand_entry);
                                    }
                                }
                            }
                        }
                    }
                }
                processed_in_beam += chunk.len();
            }
        } else {
            for (idx_in_beam, entry) in beam.iter().enumerate() {
                if let Some(dl) = deadline {
                    if (idx_in_beam & 7) == 0 && Instant::now() >= dl {
                        diag.deadline_hit += 1;
                        diag.nodes_expanded += idx_in_beam as u64;
                        diag.bucket_nodes_expanded[b] += idx_in_beam as u64;
                        return finish_outcome(
                            &traces,
                            best,
                            sol_by_n,
                            anchor_map,
                            best_near_tid,
                            best_near_state,
                            expanded,
                            diag,
                        );
                    }
                }

                let before_node = expanded;
                expand_node(
                    core,
                    &mut traces,
                    entry,
                    cfg,
                    &core.gem_mask,
                    use_keys_feasible,
                    esc_abs_cap,
                    &mut diag,
                    &mut expand_buf,
                );
                let early_stop = ingest_cands(
                    core,
                    cfg,
                    target_allows_exit,
                    is_milestone_comp,
                    &prog_mask,
                    unreachable_hp,
                    effective_hp_bound_gt,
                    use_keys_feasible,
                    use_currency_pareto,
                    b,
                    None,
                    &mut expand_buf,
                    &mut max_b,
                    &mut expanded,
                    &mut next_seq,
                    &mut best,
                    &mut sol_by_n,
                    &mut best_near_tid,
                    &mut best_near_req,
                    &mut best_near_state,
                    &mut pareto_buckets,
                    &mut plain_buckets,
                    &mut diag,
                );
                if early_stop {
                    diag.nodes_expanded += idx_in_beam as u64 + 1;
                    diag.bucket_nodes_expanded[b] += idx_in_beam as u64 + 1;
                    return finish_outcome(
                        &traces,
                        best,
                        sol_by_n,
                        anchor_map,
                        best_near_tid,
                        best_near_state,
                        expanded,
                        diag,
                    );
                }
                if before_node == expanded {
                    diag.dead_end_pruned += 1;
                }
            }
        }
        diag.nodes_expanded += beam.len() as u64;
        diag.bucket_nodes_expanded[b] += beam.len() as u64;

        if cfg.stop_on_first && cfg.shop_bucketing && best.is_some() {
            if core.escalating_cids.is_empty()
                || init_min_n > 0
                || sol_by_n.contains_key(&0)
            {
                break;
            }
            let fb = *first_sol_bucket.get_or_insert(b);
            zero_grace_only = true;
            if b >= fb + 45 {
                break;
            }
        }
    }

    finish_outcome(
        &traces,
        best,
        sol_by_n,
        anchor_map,
        best_near_tid,
        best_near_state,
        expanded,
        diag,
    )
}

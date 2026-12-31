//! Exact Pareto-pruned Dijkstra solver & deterministic Rayon parallel beam search
//! for Chronicle of Scarlet (`scarlet_rs`).
//!
//! Soundness guarantees:
//! - Any `UNKNOWN` transition increments `unknown_branch_count` and prevents
//!   claiming `OPTIMAL` (matches `scarlet/solver.py` contract).
//! - Exact Pareto dominance pruning preserves 【威压】 (`2 * hp > hp_max`) in the
//!   dominance bucket key so non-monotonic threshold crossings are never pruned.
//! - Parent pointers reconstruct the exact action sequence and an independent
//!   replay check verifies `replay_valid` before returning.

use std::cmp::Reverse;
use std::collections::BinaryHeap;

use rayon::prelude::*;
use rustc_hash::FxHashMap;

use crate::combat::{compute_blood_slash_q, compute_blood_slash_q_v4, evaluate_battle, CombatOutcome};
use crate::model::{
    ActionCore, EnemyTraitProfile, EventKindCore, ObjectiveCore, StateCore, WorldCore,
};

#[derive(Clone, Debug)]
pub enum StepStatus {
    Legal {
        next_state: StateCore,
        hp_loss: i32,
        steps: i32,
    },
    Blocked,
    Unknown,
}

#[derive(Clone, Debug)]
pub struct SearchResultCore {
    pub status: &'static str, // "OPTIMAL" | "NO_PATH" | "INCOMPLETE" | "HEURISTIC"
    pub optimal_proven: bool,
    pub actions: Vec<ActionCore>,
    pub path: Vec<u16>,
    pub hp_loss: i32,
    pub steps: i32,
    pub final_state: Option<StateCore>,
    pub expanded_count: usize,
    pub unknown_branch_count: usize,
    pub cutoff_reason: Option<String>,
    pub replay_valid: bool,
}

#[inline]
fn active_battle_event_at(world: &WorldCore, state: &StateCore, vertex: u16) -> Option<u16> {
    for &ev_id in &world.events_at[vertex as usize] {
        let spec = &world.events[ev_id as usize];
        if matches!(spec.kind, EventKindCore::Battle(_)) && !state.is_consumed(ev_id) {
            return Some(ev_id);
        }
    }
    None
}

/// Enumerate candidate actions in identical deterministic order to `CradleRuleSet.enumerate_actions`.
pub fn enumerate_actions_core(world: &WorldCore, state: &StateCore, out: &mut Vec<ActionCore>) {
    out.clear();
    let nbrs = &world.adj[state.vertex as usize];
    for &dst in nbrs {
        out.push(ActionCore::Move(dst));
    }
    if world.allow_skill_q && state.mp >= 2 {
        for &dst in nbrs {
            if active_battle_event_at(world, state, dst).is_some() {
                out.push(ActionCore::CastSkillQ(dst));
            }
        }
    }
    if world.allow_blood_point && state.flower > 0 && state.hp < state.hp_max {
        out.push(ActionCore::UseBloodPoint);
    }
}

/// Execute a single deterministic transition matching `CradleRuleSet.step`.
pub fn step_core(world: &WorldCore, state: &StateCore, action: ActionCore) -> StepStatus {
    match action {
        ActionCore::CastSkillQ(target) => {
            if !world.has_edge(state.vertex, target) || state.mp < 2 {
                return StepStatus::Blocked;
            }
            let Some(ev_id) = active_battle_event_at(world, state, target) else {
                return StepStatus::Blocked;
            };
            let spec = &world.events[ev_id as usize];
            let EventKindCore::Battle(ref bspec) = spec.kind else {
                return StepStatus::Blocked;
            };
            if bspec.skill_q_unverified {
                return StepStatus::Unknown;
            }
            let cur_enemy_hp = state.enemy_hp(ev_id, bspec.hp);
            let (dmg, heal) = match bspec.melee_profile {
                EnemyTraitProfile::CradleV4(ref traits) => compute_blood_slash_q_v4(
                    state.atk,
                    state.hp,
                    state.hp_max,
                    bspec.defense,
                    bspec.phys_res,
                    traits,
                ),
                _ => compute_blood_slash_q(state.atk, state.hp, state.hp_max, bspec.has_kuxiu),
            };
            let new_enemy_hp = (cur_enemy_hp - dmg).max(0);
            let mut nxt = state.clone();
            nxt.hp = (nxt.hp + heal).min(nxt.hp_max);
            nxt.mp -= 2;
            if new_enemy_hp == 0 {
                nxt.mark_consumed(ev_id);
            } else {
                nxt.set_enemy_hp(ev_id, new_enemy_hp);
            }
            StepStatus::Legal {
                next_state: nxt,
                hp_loss: 0,
                steps: 1,
            }
        }
        ActionCore::UseBloodPoint => {
            if state.flower <= 0 || state.hp >= state.hp_max {
                return StepStatus::Blocked;
            }
            let heal = ((state.hp_max as f64) * 0.20).floor() as i32;
            let mut nxt = state.clone();
            nxt.hp = (nxt.hp + heal).min(nxt.hp_max);
            nxt.flower -= 1;
            StepStatus::Legal {
                next_state: nxt,
                hp_loss: 0,
                steps: 1,
            }
        }
        ActionCore::Move(target) => {
            if !world.has_edge(state.vertex, target) {
                return StepStatus::Blocked;
            }
            let mut cur = state.clone();
            let mut total_hp_loss = 0i32;

            for &ev_id in &world.events_at[target as usize] {
                if cur.is_consumed(ev_id) {
                    continue;
                }
                let spec = &world.events[ev_id as usize];
                match &spec.kind {
                    EventKindCore::Door { key_slot } => match key_slot {
                        0 => {
                            if cur.key_a < 1 {
                                return StepStatus::Blocked;
                            }
                            cur.key_a -= 1;
                        }
                        1 => {
                            if cur.key_b < 1 {
                                return StepStatus::Blocked;
                            }
                            cur.key_b -= 1;
                        }
                        2 => {
                            if cur.key_c < 1 {
                                return StepStatus::Blocked;
                            }
                            cur.key_c -= 1;
                        }
                        _ => return StepStatus::Unknown,
                    },
                    EventKindCore::Battle(bspec) => {
                        let cur_enemy_hp = cur.enemy_hp(ev_id, bspec.hp);
                        match evaluate_battle(&cur, bspec, cur_enemy_hp, world.preemptive_hits) {
                            CombatOutcome::Legal { hp_loss, mp_delta } => {
                                if cur.hp <= hp_loss {
                                    return StepStatus::Blocked;
                                }
                                cur.hp -= hp_loss;
                                cur.mp = (cur.mp + mp_delta).min(cur.mp_max);
                                total_hp_loss += hp_loss;
                            }
                            CombatOutcome::Blocked => return StepStatus::Blocked,
                            CombatOutcome::Unknown => return StepStatus::Unknown,
                        }
                    }
                    EventKindCore::Pickup(pspec) => {
                        cur.key_a += pspec.key_a;
                        cur.key_b += pspec.key_b;
                        cur.key_c += pspec.key_c;
                        cur.atk += pspec.atk;
                        cur.def += pspec.def;
                        cur.shield += pspec.shield;
                        cur.speed += pspec.speed;
                        if pspec.hp_max != 0 || pspec.hp_cur != 0 {
                            cur.hp_max += pspec.hp_max;
                            cur.hp = (cur.hp + pspec.hp_cur).min(cur.hp_max);
                        }
                        if pspec.mp != 0 {
                            cur.mp = (cur.mp + pspec.mp).min(cur.mp_max);
                        }
                    }
                    EventKindCore::Unknown => return StepStatus::Unknown,
                }
                if spec.once {
                    cur.mark_consumed(ev_id);
                }
            }
            cur.vertex = target;
            StepStatus::Legal {
                next_state: cur,
                hp_loss: total_hp_loss,
                steps: 1,
            }
        }
    }
}

/// Independent deterministic replay verifier.
pub fn replay_actions_core(
    world: &WorldCore,
    initial: &StateCore,
    actions: &[ActionCore],
) -> Option<(StateCore, i32, i32, Vec<u16>)> {
    let mut cur = initial.clone();
    let mut total_hp = 0i32;
    let mut total_steps = 0i32;
    let mut path = Vec::with_capacity(actions.len() + 1);
    path.push(cur.vertex);
    for &act in actions {
        match step_core(world, &cur, act) {
            StepStatus::Legal {
                next_state,
                hp_loss,
                steps,
            } => {
                cur = next_state;
                total_hp += hp_loss;
                total_steps += steps;
                path.push(cur.vertex);
            }
            _ => return None,
        }
    }
    Some((cur, total_hp, total_steps, path))
}

#[derive(Clone, Debug, PartialEq, Eq, Hash)]
struct ParetoBucketKey {
    vertex: u16,
    consumed_mask: u128,
    damaged_enemies: Vec<(u16, i32)>,
    weiya: bool,
}

type ResourceVec = [i32; 11];

#[inline]
fn pareto_key_and_vec(state: &StateCore) -> (ParetoBucketKey, ResourceVec) {
    let key = ParetoBucketKey {
        vertex: state.vertex,
        consumed_mask: state.consumed_mask,
        damaged_enemies: state.damaged_enemies.clone(),
        weiya: state.is_weiya(),
    };
    let vec = [
        state.hp,
        state.hp_max,
        state.mp,
        state.atk,
        state.def,
        state.shield,
        state.speed,
        state.key_a,
        state.key_b,
        state.key_c,
        state.flower,
    ];
    (key, vec)
}

#[inline]
fn is_dominated(vec: &ResourceVec, existing: &[ResourceVec]) -> bool {
    'outer: for prev in existing {
        for i in 0..11 {
            if prev[i] < vec[i] {
                continue 'outer;
            }
        }
        return true;
    }
    false
}

/// Exact Dijkstra solver with optional lossless Pareto dominance pruning.
///
/// Uses an arena of `(parent_idx, action)` so path reconstruction allocates zero
/// intermediate path vectors during search (huge memory & speed win over Python).
pub fn solve_exact_core(
    world: &WorldCore,
    initial: &StateCore,
    objective: ObjectiveCore,
    max_expansions: usize,
    use_pareto: bool,
) -> SearchResultCore {
    // Arena stores each settled/queued node's parent pointer and incoming action.
    let mut parents: Vec<(u32, Option<ActionCore>)> = Vec::with_capacity(4096);
    parents.push((u32::MAX, None));

    let mut states: Vec<StateCore> = Vec::with_capacity(4096);
    states.push(initial.clone());

    let mut best_cost: FxHashMap<StateCore, (i32, i32)> = FxHashMap::default();
    best_cost.insert(initial.clone(), (0, 0));

    let mut settled_pareto: FxHashMap<ParetoBucketKey, Vec<ResourceVec>> = FxHashMap::default();

    // Min-heap via Reverse: ((rank0, rank1), tie_seq, node_id)
    let mut frontier: BinaryHeap<Reverse<((i32, i32), u64, u32)>> = BinaryHeap::new();
    let mut tie_seq: u64 = 0;
    frontier.push(Reverse((objective.rank((0, 0)), tie_seq, 0)));

    let mut expanded: usize = 0;
    let mut unknown_branches: usize = 0;
    let mut actions_buf: Vec<ActionCore> = Vec::with_capacity(16);

    while let Some(Reverse((priority, _, node_id))) = frontier.pop() {
        if expanded >= max_expansions {
            return SearchResultCore {
                status: "INCOMPLETE",
                optimal_proven: false,
                actions: Vec::new(),
                path: Vec::new(),
                hp_loss: 0,
                steps: 0,
                final_state: None,
                expanded_count: expanded,
                unknown_branch_count: unknown_branches,
                cutoff_reason: Some(format!("max_expansions_reached:{max_expansions}")),
                replay_valid: false,
            };
        }

        let state = states[node_id as usize].clone();
        let Some(&cur_cost) = best_cost.get(&state) else {
            continue;
        };
        if objective.rank(cur_cost) != priority {
            continue;
        }

        if use_pareto {
            let (bucket, vec) = pareto_key_and_vec(&state);
            let prev_vecs = settled_pareto.entry(bucket).or_default();
            if is_dominated(&vec, prev_vecs) {
                continue;
            }
            prev_vecs.push(vec);
        }

        if state.vertex == world.goal_vertex {
            // Reconstruct action sequence from arena
            let mut rev_actions = Vec::new();
            let mut cur_id = node_id;
            while cur_id != 0 {
                let (pid, act) = parents[cur_id as usize];
                if let Some(a) = act {
                    rev_actions.push(a);
                }
                cur_id = pid;
            }
            rev_actions.reverse();

            let (replay_valid, path) = match replay_actions_core(world, initial, &rev_actions) {
                Some((r_state, r_hp, r_steps, r_path))
                    if r_state == state && r_hp == cur_cost.0 && r_steps == cur_cost.1 =>
                {
                    (true, r_path)
                }
                _ => (false, Vec::new()),
            };
            let optimal_proven = unknown_branches == 0 && replay_valid;
            return SearchResultCore {
                status: if optimal_proven { "OPTIMAL" } else { "INCOMPLETE" },
                optimal_proven,
                actions: rev_actions,
                path,
                hp_loss: cur_cost.0,
                steps: cur_cost.1,
                final_state: Some(state),
                expanded_count: expanded,
                unknown_branch_count: unknown_branches,
                cutoff_reason: if optimal_proven {
                    None
                } else {
                    Some("unknown_branches_encountered".to_string())
                },
                replay_valid,
            };
        }

        expanded += 1;
        enumerate_actions_core(world, &state, &mut actions_buf);
        for &act in &actions_buf {
            match step_core(world, &state, act) {
                StepStatus::Unknown => {
                    unknown_branches += 1;
                }
                StepStatus::Blocked => {}
                StepStatus::Legal {
                    next_state,
                    hp_loss,
                    steps,
                } => {
                    let nxt_cost = (cur_cost.0 + hp_loss, cur_cost.1 + steps);
                    let better = match best_cost.get(&next_state) {
                        None => true,
                        Some(&old) => objective.rank(nxt_cost) < objective.rank(old),
                    };
                    if better {
                        let new_id = states.len() as u32;
                        best_cost.insert(next_state.clone(), nxt_cost);
                        states.push(next_state);
                        parents.push((node_id, Some(act)));
                        tie_seq += 1;
                        frontier.push(Reverse((objective.rank(nxt_cost), tie_seq, new_id)));
                    }
                }
            }
        }
    }

    if unknown_branches > 0 {
        return SearchResultCore {
            status: "INCOMPLETE",
            optimal_proven: false,
            actions: Vec::new(),
            path: Vec::new(),
            hp_loss: 0,
            steps: 0,
            final_state: None,
            expanded_count: expanded,
            unknown_branch_count: unknown_branches,
            cutoff_reason: Some("unexplored_unknown_branches".to_string()),
            replay_valid: false,
        };
    }

    SearchResultCore {
        status: "NO_PATH",
        optimal_proven: true,
        actions: Vec::new(),
        path: Vec::new(),
        hp_loss: 0,
        steps: 0,
        final_state: None,
        expanded_count: expanded,
        unknown_branch_count: 0,
        cutoff_reason: None,
        replay_valid: false,
    }
}

/// Deterministic Rayon-parallel bounded beam search for large multi-floor Scarlet stages.
///
/// Explicitly returns `status = "HEURISTIC"` and `optimal_proven = false` unless
/// proven complete; guarantees identical results across thread counts by sorting
/// expanded frontier layers deterministically by `(score, seq_id)`.
pub fn solve_beam_core(
    world: &WorldCore,
    initial: &StateCore,
    beam_width: usize,
    max_depth: usize,
) -> SearchResultCore {
    #[derive(Clone)]
    struct BeamNode {
        state: StateCore,
        hp_loss: i32,
        steps: i32,
        actions: Vec<ActionCore>,
        seq_id: u64,
    }

    let score_state = |n: &BeamNode| -> f64 {
        let s = &n.state;
        let cleared = s.consumed_mask.count_ones() as f64;
        (s.hp as f64)
            + 25.0 * (s.mp as f64)
            + 80.0 * (s.atk as f64)
            + 60.0 * (s.def as f64)
            + 12.0 * (s.shield as f64)
            + 120.0 * ((s.key_a + s.key_b + s.key_c) as f64)
            + 180.0 * (s.flower as f64)
            + 15.0 * cleared
            - 0.5 * (n.hp_loss as f64)
    };

    let mut layer: Vec<BeamNode> = vec![BeamNode {
        state: initial.clone(),
        hp_loss: 0,
        steps: 0,
        actions: Vec::new(),
        seq_id: 0,
    }];
    let mut best_goal: Option<BeamNode> = None;
    let mut expanded: usize = 0;
    let mut unknown_branches: usize = 0;
    let mut visited_best: FxHashMap<StateCore, (i32, i32)> = FxHashMap::default();
    visited_best.insert(initial.clone(), (0, 0));

    for _depth in 0..max_depth {
        if layer.is_empty() {
            break;
        }
        expanded += layer.len();

        // Parallel expansion across current beam layer; each parent returns its own deterministic children list.
        let per_parent: Vec<(Vec<BeamNode>, usize)> = layer
            .par_iter()
            .map(|parent| {
                let mut local_actions = Vec::with_capacity(16);
                enumerate_actions_core(world, &parent.state, &mut local_actions);
                let mut children = Vec::with_capacity(local_actions.len());
                let mut local_unk = 0usize;
                for (a_idx, &act) in local_actions.iter().enumerate() {
                    match step_core(world, &parent.state, act) {
                        StepStatus::Unknown => local_unk += 1,
                        StepStatus::Blocked => {}
                        StepStatus::Legal {
                            next_state,
                            hp_loss,
                            steps,
                        } => {
                            let mut acts = parent.actions.clone();
                            acts.push(act);
                            children.push(BeamNode {
                                state: next_state,
                                hp_loss: parent.hp_loss + hp_loss,
                                steps: parent.steps + steps,
                                actions: acts,
                                seq_id: parent.seq_id.wrapping_mul(31).wrapping_add(a_idx as u64 + 1),
                            });
                        }
                    }
                }
                (children, local_unk)
            })
            .collect();

        let mut next_candidates: Vec<BeamNode> = Vec::new();
        for (children, unk) in per_parent {
            unknown_branches += unk;
            for child in children {
                if child.state.vertex == world.goal_vertex {
                    let take = match &best_goal {
                        None => true,
                        Some(prev) => (child.hp_loss, child.steps) < (prev.hp_loss, prev.steps),
                    };
                    if take {
                        best_goal = Some(child);
                    }
                    continue;
                }
                let cost = (child.hp_loss, child.steps);
                let better = match visited_best.get(&child.state) {
                    None => true,
                    Some(&old) => cost < old,
                };
                if better {
                    visited_best.insert(child.state.clone(), cost);
                    next_candidates.push(child);
                }
            }
        }

        // Deterministic sort by (descending heuristic score, ascending seq_id)
        next_candidates.sort_by(|a, b| {
            score_state(b)
                .total_cmp(&score_state(a))
                .then_with(|| a.seq_id.cmp(&b.seq_id))
        });
        if next_candidates.len() > beam_width {
            next_candidates.truncate(beam_width);
        }
        layer = next_candidates;
    }

    if let Some(goal) = best_goal {
        let (replay_valid, path) = match replay_actions_core(world, initial, &goal.actions) {
            Some((r_state, r_hp, r_steps, r_path))
                if r_state == goal.state && r_hp == goal.hp_loss && r_steps == goal.steps =>
            {
                (true, r_path)
            }
            _ => (false, Vec::new()),
        };
        return SearchResultCore {
            status: "HEURISTIC",
            optimal_proven: false,
            actions: goal.actions,
            path,
            hp_loss: goal.hp_loss,
            steps: goal.steps,
            final_state: Some(goal.state),
            expanded_count: expanded,
            unknown_branch_count: unknown_branches,
            cutoff_reason: Some(format!("beam_search:width={beam_width},max_depth={max_depth}")),
            replay_valid,
        };
    }

    SearchResultCore {
        status: "INCOMPLETE",
        optimal_proven: false,
        actions: Vec::new(),
        path: Vec::new(),
        hp_loss: 0,
        steps: 0,
        final_state: None,
        expanded_count: expanded,
        unknown_branch_count: unknown_branches,
        cutoff_reason: Some(format!("beam_no_goal:width={beam_width},max_depth={max_depth}")),
        replay_valid: false,
    }
}

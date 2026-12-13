//! Empirically verified combat & map-skill formulas for Chronicle of Scarlet.
//!
//! Matches `scarlet/cradle_rules.py` and `scarlet/scarlet_rules.py` bit-for-bit,
//! including Python `round()` banker's rounding (`f64::round_ties_even`) and
//! ATB simultaneous-tick speed tie-breaking.

use crate::model::{BattleSpec, EnemyTraitProfile, StateCore};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum CombatOutcome {
    Legal { hp_loss: i32, mp_delta: i32 },
    Blocked,
    Unknown,
}

/// Exact ATB enemy attack count with speed-ordered tie-breaking:
/// - `enemy_speed > hero_speed`: enemy acts first on simultaneous tick -> `(hits * e_spd) / h_spd`
/// - `enemy_speed <= hero_speed`: hero lands lethal hit first -> `max(0, ceil(hits * e_spd / h_spd) - 1)`
#[inline]
pub fn compute_atb_enemy_attacks(hits_needed: i32, hero_speed: i32, enemy_speed: i32) -> i32 {
    if hits_needed <= 0 {
        return 0;
    }
    if enemy_speed <= 0 || hero_speed <= 0 {
        return (hits_needed - 1).max(0);
    }
    let num = (hits_needed as i64) * (enemy_speed as i64);
    let den = hero_speed as i64;
    if enemy_speed > hero_speed {
        (num / den) as i32
    } else {
        let ceil_div = (num + den - 1) / den;
        ((ceil_div - 1).max(0)) as i32
    }
}

/// Verified vanilla ATB combat loss (`floor` hero damage, flat one-time shield).
#[inline]
pub fn compute_vanilla_battle_loss(
    hero_atk: i32,
    hero_def: i32,
    hero_shield: i32,
    hero_speed: i32,
    enemy_hp: i32,
    enemy_atk: i32,
    enemy_def: i32,
    enemy_speed: i32,
    enemy_phys_res: f64,
    preemptive_hits: i32,
) -> Option<i32> {
    let raw_hit = ((hero_atk - enemy_def).max(0) as f64) * (1.0 - enemy_phys_res);
    let hero_hit = raw_hit.floor() as i32;
    if hero_hit <= 0 {
        return None;
    }
    let rem_hp = enemy_hp - preemptive_hits.max(0) * hero_hit;
    if rem_hp <= 0 {
        return Some(0);
    }
    let hits_needed = (rem_hp + hero_hit - 1) / hero_hit;
    let enemy_attacks = compute_atb_enemy_attacks(hits_needed, hero_speed, enemy_speed);
    let enemy_hit = (enemy_atk - hero_def).max(0);
    if enemy_hit <= 0 {
        return Some(0);
    }
    Some((enemy_attacks * enemy_hit - hero_shield).max(0))
}

/// Verified 【迅翼追击】 (`extra_ratio_bps` e.g. 2000 == 20%).
/// Uses `round_ties_even` to match Python `round()` identically on `.5` ties.
#[inline]
pub fn compute_swift_wing_battle_loss(
    hero_atk: i32,
    hero_def: i32,
    hero_shield: i32,
    hero_speed: i32,
    enemy_hp: i32,
    enemy_atk: i32,
    enemy_def: i32,
    enemy_speed: i32,
    extra_ratio_bps: i32,
) -> Option<i32> {
    let hero_hit = (hero_atk - enemy_def).max(0);
    if hero_hit <= 0 {
        return None;
    }
    let hits_needed = (enemy_hp + hero_hit - 1) / hero_hit;
    let enemy_attacks = compute_atb_enemy_attacks(hits_needed, hero_speed, enemy_speed);
    let enemy_hit = (enemy_atk - hero_def).max(0);
    if enemy_hit <= 0 {
        return Some(0);
    }
    let extra_ratio = (extra_ratio_bps as f64) / 10_000.0;
    let total_raw = ((enemy_attacks * enemy_hit) as f64) * (1.0 + extra_ratio);
    Some((total_raw.round_ties_even() as i32 - hero_shield).max(0))
}

/// Evaluate battle outcome against a `BattleSpec` at current enemy HP.
#[inline]
pub fn evaluate_battle(
    state: &StateCore,
    spec: &BattleSpec,
    cur_enemy_hp: i32,
    preemptive_hits: i32,
) -> CombatOutcome {
    match spec.melee_profile {
        EnemyTraitProfile::Vanilla => {
            match compute_vanilla_battle_loss(
                state.atk,
                state.def,
                state.shield,
                state.speed,
                cur_enemy_hp,
                spec.attack,
                spec.defense,
                spec.speed,
                spec.phys_res,
                preemptive_hits,
            ) {
                Some(hp_loss) => CombatOutcome::Legal {
                    hp_loss,
                    mp_delta: spec.mp_delta,
                },
                None => CombatOutcome::Blocked,
            }
        }
        EnemyTraitProfile::SwiftWing { extra_ratio_bps } => {
            match compute_swift_wing_battle_loss(
                state.atk,
                state.def,
                state.shield,
                state.speed,
                cur_enemy_hp,
                spec.attack,
                spec.defense,
                spec.speed,
                extra_ratio_bps,
            ) {
                Some(hp_loss) => CombatOutcome::Legal {
                    hp_loss,
                    mp_delta: spec.mp_delta,
                },
                None => CombatOutcome::Blocked,
            }
        }
        EnemyTraitProfile::Unverified => CombatOutcome::Unknown,
    }
}

/// Verified Q 【血嗜斩】 (`+威压` vs `-威压`, plus `+25%` damage on 【枯朽腐骨】).
#[inline]
pub fn compute_blood_slash_q(atk: i32, hp_cur: i32, hp_max: i32, kuxiu: bool) -> (i32, i32) {
    let (mut dmg, heal) = if hp_cur * 2 > hp_max {
        let d = (1.65 * (atk as f64) + 0.005 * (hp_max as f64)).floor() as i32;
        let h = (0.75 * (atk as f64)).floor() as i32;
        (d, h)
    } else {
        let d = (1.25 * (atk as f64)).floor() as i32;
        let h = (1.50 * (atk as f64) + 0.0125 * (hp_max as f64)).floor() as i32;
        (d, h)
    };
    if kuxiu {
        dmg = ((dmg as f64) * 1.25).floor() as i32;
    }
    (dmg, heal)
}

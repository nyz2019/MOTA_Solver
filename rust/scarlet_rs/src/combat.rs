//! Source-verified combat & map-skill formulas for Chronicle of Scarlet.
//!
//! Matches `scarlet/cradle_rules.py` v4 and `scarlet/scarlet_rules.py` bit-for-bit,
//! including Godot 4 `snappedi(x, 1)` half-away-from-zero rounding and exact
//! ATB simultaneous-tick speed tie-breaking across all 19 C1-Relic traits.

use crate::model::{BattleSpec, CradleV4Traits, EnemyTraitProfile, StateCore};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum CombatOutcome {
    Legal { hp_loss: i32, mp_delta: i32 },
    Blocked,
    Unknown,
}

/// Replicate Godot 4 `snappedi(value, 1)` (round half away from zero).
#[inline]
pub fn godot_snappedi(value: f64) -> i32 {
    if value >= 0.0 {
        (value + 0.5).floor() as i32
    } else {
        -((-value + 0.5).floor() as i32)
    }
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
    Some((godot_snappedi(total_raw) - hero_shield).max(0))
}

/// Exact tick-by-tick ATB battle simulator matching `scarlet/cradle_rules.py:simulate_cradle_battle` v4.
pub fn simulate_cradle_v4_battle(
    hero_atk: i32,
    hero_def: i32,
    hero_shield: i32,
    hero_speed: i32,
    enemy_cur_hp: i32,
    enemy_max_hp: i32,
    enemy_atk: i32,
    enemy_def: i32,
    enemy_speed: i32,
    enemy_phys_res: f64,
    t: &CradleV4Traits,
) -> Option<i32> {
    if t.unbeatable_melee {
        return None;
    }
    let aura_bonus = (t.aura_max_hp_bps as f64) / 10_000.0;
    let eff_max_hp = (enemy_max_hp as f64) * (1.0 + aura_bonus);
    let mut cur_enemy_hp = enemy_cur_hp as f64;
    if cur_enemy_hp <= 0.0 {
        return Some(0);
    }

    let e_spd = enemy_speed.max(1);
    let h_spd = hero_speed.max(1);

    let mut atk_rate = 1.0_f64;
    if t.swagger_bps > 0 && cur_enemy_hp >= eff_max_hp - 1e-9 {
        atk_rate += (t.swagger_bps as f64) / 10_000.0;
    }
    if t.bone_harvest_bps > 0 && t.remnant_kills > 0 {
        atk_rate += (t.remnant_kills as f64) * ((t.bone_harvest_bps as f64) / 10_000.0);
    }
    let e_atk = ((enemy_atk as f64) * atk_rate + 1e-9).floor() as i32;

    let mut raw_hero = (hero_atk - enemy_def).max(0) as f64;
    if raw_hero <= 1e-11 {
        return None;
    }
    if t.shield_block_flat > 0 || t.shield_block_def_bps > 0 {
        let sb_reduce = (t.shield_block_flat as f64)
            + (enemy_def as f64) * ((t.shield_block_def_bps as f64) / 10_000.0);
        raw_hero = (raw_hero - sb_reduce).max(0.0);
    }
    let hero_hit = raw_hero * (1.0 - enemy_phys_res);
    if hero_hit <= 1e-11 {
        return None;
    }

    let has_ether = t.ether_blade_bps > 0;
    let ether_ratio = (t.ether_blade_bps as f64) / 10_000.0;
    let has_quench = t.quench_bonus > 0;
    let quench_bonus = t.quench_bonus as f64;
    let has_swift = t.swift_wing_bps > 0;
    let swift_ratio = (t.swift_wing_bps as f64) / 10_000.0;
    let has_bite = t.bite_bps > 0;
    let bite_ratio = (t.bite_bps as f64) / 10_000.0;
    let has_thorns = t.thorns_bps > 0;
    let thorns_ratio = (t.thorns_bps as f64) / 10_000.0;

    // Fast closed-form path when no active skills / stun / thorns are present
    if t.burst_uses == 0 && t.firestar_uses == 0 && !has_thorns {
        let hits_needed = (cur_enemy_hp / hero_hit).ceil() as i32;
        let enemy_attacks = compute_atb_enemy_attacks(hits_needed, h_spd, e_spd);
        if enemy_attacks <= 0 {
            return Some(0);
        }
        let per_hit = if has_ether {
            (e_atk as f64) * ether_ratio
        } else {
            let base_phys = (e_atk - hero_def).max(0) as f64;
            if base_phys <= 0.0 {
                return Some(0);
            }
            let mult = 1.0 + if has_bite { bite_ratio } else { 0.0 };
            let mut ph = base_phys * mult;
            if has_quench {
                ph += quench_bonus * mult;
            }
            if has_swift {
                ph += base_phys * swift_ratio * mult;
            }
            ph
        };
        let net = ((enemy_attacks as f64) * per_hit - (hero_shield as f64)).max(0.0);
        return Some(godot_snappedi(net));
    }

    // Exact tick-by-tick ATB simulation
    let mut e_mp = t.enemy_mp;
    let mut burst_uses = t.burst_uses;
    let burst_mult = (t.burst_mult_bps as f64) / 10_000.0;
    let burst_stun = t.burst_stun;
    let mut firestar_uses = t.firestar_uses;
    let firestar_charge = t.firestar_charge.max(1);
    let firestar_mult = (t.firestar_mult_bps as f64) / 10_000.0;
    let mut cast_remaining = 0i32;

    let mut hero_dmg_taken_mult = 1.0_f64;
    let mut bite_applied = false;
    let mut hero_stun = 0i32;
    let mut hero_damage_taken = 0.0_f64;

    let hero_rate = 1.0_f64;
    let enemy_rate = (h_spd as f64) / (e_spd as f64);
    let mut hero_q = hero_rate;
    let mut enemy_q = enemy_rate;

    for _ in 0..50_000 {
        let hero_acts = if (hero_q - enemy_q).abs() <= 1e-9 {
            !(e_spd > h_spd)
        } else {
            hero_q < enemy_q
        };

        if hero_acts {
            hero_q += hero_rate;
            if hero_stun > 0 {
                hero_stun -= 1;
                continue;
            }
            let dealt = hero_hit.min(cur_enemy_hp);
            if has_thorns && dealt > 0.0 {
                hero_damage_taken += dealt * thorns_ratio * hero_dmg_taken_mult;
            }
            cur_enemy_hp -= hero_hit;
            if cur_enemy_hp <= 1e-9 {
                let net = (hero_damage_taken - (hero_shield as f64)).max(0.0);
                return Some(godot_snappedi(net));
            }
        } else {
            enemy_q += enemy_rate;
            if cast_remaining > 0 {
                cast_remaining -= 1;
                if cast_remaining == 0 {
                    hero_damage_taken += ((e_atk as f64) * firestar_mult) * hero_dmg_taken_mult;
                }
                continue;
            }
            if burst_uses > 0 && e_mp >= 1 {
                e_mp -= 1;
                burst_uses -= 1;
                hero_damage_taken += ((e_atk as f64) * burst_mult) * hero_dmg_taken_mult;
                hero_stun += burst_stun;
                continue;
            }
            if firestar_uses > 0 && e_mp >= 2 {
                e_mp -= 2;
                firestar_uses -= 1;
                cast_remaining = firestar_charge;
                continue;
            }
            if has_ether {
                hero_damage_taken += ((e_atk as f64) * ether_ratio) * hero_dmg_taken_mult;
            } else {
                let base_phys = (e_atk - hero_def).max(0) as f64;
                if base_phys > 0.0 {
                    if has_bite && !bite_applied {
                        hero_dmg_taken_mult += bite_ratio;
                        bite_applied = true;
                    }
                    let mut hit_total = base_phys * hero_dmg_taken_mult;
                    if has_quench {
                        hit_total += quench_bonus * hero_dmg_taken_mult;
                    }
                    if has_swift {
                        hit_total += base_phys * swift_ratio * hero_dmg_taken_mult;
                    }
                    hero_damage_taken += hit_total;
                }
            }
        }
    }
    None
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
        EnemyTraitProfile::CradleV4(ref traits) => {
            match simulate_cradle_v4_battle(
                state.atk,
                state.def,
                state.shield,
                state.speed,
                cur_enemy_hp,
                spec.hp,
                spec.attack,
                spec.defense,
                spec.speed,
                spec.phys_res,
                traits,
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
    let mut traits = CradleV4Traits::default();
    if kuxiu {
        traits.kuxiu_bps = 2500;
    }
    compute_blood_slash_q_v4(atk, hp_cur, hp_max, 0, 0.0, &traits)
}

/// Full v4 Q 【血嗜斩】 matching `cradle_rules.py:compute_blood_slash` (盾牌格挡, phys_res, 枯朽腐骨, 命落终影).
#[inline]
pub fn compute_blood_slash_q_v4(
    atk: i32,
    hp_cur: i32,
    hp_max: i32,
    enemy_def: i32,
    enemy_phys_res: f64,
    t: &CradleV4Traits,
) -> (i32, i32) {
    let (mut raw_dmg, heal) = if hp_cur * 2 > hp_max {
        let d = 1.65 * (atk as f64) + 0.005 * (hp_max as f64);
        let h = (0.75 * (atk as f64)).floor() as i32;
        (d, h)
    } else {
        let d = 1.25 * (atk as f64);
        let h = (1.50 * (atk as f64) + 0.0125 * (hp_max as f64)).floor() as i32;
        (d, h)
    };
    if t.immune_map_damage {
        return (0, heal);
    }
    if t.shield_block_flat > 0 || t.shield_block_def_bps > 0 {
        let sb = (t.shield_block_flat as f64)
            + (enemy_def as f64) * ((t.shield_block_def_bps as f64) / 10_000.0);
        raw_dmg = (raw_dmg - sb).max(0.0);
    }
    raw_dmg = (raw_dmg * (1.0 - enemy_phys_res)).max(0.0);
    if t.kuxiu_bps > 0 {
        raw_dmg *= 1.0 + (t.kuxiu_bps as f64) / 10_000.0;
    }
    ((raw_dmg.floor() as i32).max(0), heal)
}

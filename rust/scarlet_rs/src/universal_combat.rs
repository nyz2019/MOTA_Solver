//! Pure-Rust universal combat, Q-skill, blood-pool, and soul-water rules engine.
//!
//! Ported 1:1 from `scarlet/universal_rules.py` and `scarlet/cradle_rules.py`
//! using exact IEEE-754 `f64` arithmetic (zero basis-point quantization) to guarantee
//! 100.0% HP-loss and `Option<i64>` outcome parity across all C1–C6 campaigns
//! and synthetic edge cases.

use std::collections::HashMap;

/// Replicate Godot 4 `snappedi(value, 1)` (round half away from zero) widened to `i64`.
#[inline]
pub fn godot_snappedi_i64(value: f64) -> i64 {
    if value.is_nan() {
        return i64::MAX;
    }
    if value >= (i64::MAX as f64) {
        return i64::MAX;
    }
    if value <= (i64::MIN as f64) {
        return i64::MIN;
    }
    if value >= 0.0 {
        (value + 0.5).floor() as i64
    } else {
        let mag = (-value + 0.5).floor();
        if mag >= (i64::MAX as f64) {
            i64::MIN
        } else {
            -(mag as i64)
        }
    }
}

/// Exact ATB enemy attack count widened to `i64` (using `i128` numerator to avoid overflow).
#[inline]
pub fn compute_atb_enemy_attacks_i64(hits_needed: i64, hero_speed: i32, enemy_speed: i32) -> i64 {
    if hits_needed <= 0 {
        return 0;
    }
    if enemy_speed <= 0 || hero_speed <= 0 {
        return (hits_needed - 1).max(0);
    }
    let num = (hits_needed as i128) * (enemy_speed as i128);
    let den = hero_speed as i128;
    if enemy_speed > hero_speed {
        (num / den).min(i64::MAX as i128) as i64
    } else {
        let ceil_div = (num + den - 1) / den;
        (ceil_div - 1).clamp(0, i64::MAX as i128) as i64
    }
}

/// Exact allied-unit skill markers (`scarlet/universal_rules.py:ALLIED_UNIT_SKILLS`).
pub const ALLIED_UNIT_SKILLS: &[&str] = &["自卫反击", "无畏冲锋", "军团协同", "火之祝福"];

/// Exact 19 verified Cradle traits (`scarlet/cradle_rules.py:VERIFIED_CRADLE_TRAITS`).
pub const VERIFIED_CRADLE_TRAITS: &[&str] = &[
    "虚张声势",
    "淬火之刃",
    "迅翼追击",
    "枯朽腐骨",
    "不屈号令",
    "荆棘环身",
    "撕咬",
    "以太秘剑",
    "爆裂化合物",
    "焰火飞星",
    "盾牌格挡",
    "敲骨吸髓",
    "命落终影",
    "终局计时",
    "神落残影·余烬",
    "神落残影·烬灭",
    "长河虚像",
    "暗刃",
    "风暴连箭",
];

/// Pure overworld tags (zero melee effect; allowed inside `uses_only_cradle`).
pub const PURE_OVERWORLD_TAGS: &[&str] = &["人工制品", "绝望祷言", "适应装甲", "飞行姿态"];

/// Overworld hazard skills (matches `scarlet/universal_rules.py:OVERWORLD_HAZARD_SKILLS` verbatim).
pub const OVERWORLD_HAZARD_SKILLS: &[&str] = &[
    "暗刃",
    "风暴连箭",
    "阻击",
    "伏击",
    "追猎",
    "忌禁封印",
    "光铸机动",
    "幻影守护",
    "电荷涌动",
    "奇点炸裂",
    "列阵之军",
    "真实视域",
];

#[inline]
pub fn is_allied_skill(name: &str) -> bool {
    ALLIED_UNIT_SKILLS.contains(&name)
}

#[inline]
pub fn is_cradle_compatible_trait(name: &str) -> bool {
    VERIFIED_CRADLE_TRAITS.contains(&name)
        || PURE_OVERWORLD_TAGS.contains(&name)
        || OVERWORLD_HAZARD_SKILLS.contains(&name)
}

/// Mirror Python `_parse_skill_float(param, default)`.
pub fn parse_skill_float(param: Option<&str>, default: f64) -> f64 {
    let Some(raw) = param else {
        return default;
    };
    let s = raw.trim().trim_end_matches('%');
    if s.is_empty() {
        return default;
    }
    match s.parse::<f64>() {
        Ok(v) => {
            if raw.contains('%') {
                v / 100.0
            } else {
                v
            }
        }
        Err(_) => default,
    }
}

/// Mirror Python `_parse_percent_ratio(param, default_pct)`.
pub fn parse_percent_ratio(param: Option<&str>, default_pct: f64) -> f64 {
    let Some(raw) = param else {
        return default_pct / 100.0;
    };
    let s = raw.trim();
    if s.is_empty() {
        return default_pct / 100.0;
    }
    let has_pct = s.contains('%');
    let num_str = s.trim_end_matches('%').trim();
    if num_str.is_empty() {
        return default_pct / 100.0;
    }
    let Ok(v) = num_str.parse::<f64>() else {
        return default_pct / 100.0;
    };
    if has_pct {
        return v / 100.0;
    }
    if v.abs() > 0.0 && v.abs() < 1.0 {
        v
    } else {
        v / 100.0
    }
}

/// Mirror Python `_split_raw_skill_parts(param)`.
pub fn split_raw_skill_parts(param: Option<&str>) -> Vec<&str> {
    let Some(raw) = param else {
        return Vec::new();
    };
    raw.split('/')
        .map(|p| p.trim())
        .filter(|p| !p.is_empty())
        .collect()
}

#[inline]
pub fn skill_part_float(parts: &[&str], idx: usize, default: f64) -> f64 {
    parts
        .get(idx)
        .map(|s| parse_skill_float(Some(s), default))
        .unwrap_or(default)
}

#[inline]
pub fn skill_part_percent(parts: &[&str], idx: usize, default_pct: f64) -> f64 {
    parts
        .get(idx)
        .map(|s| parse_percent_ratio(Some(s), default_pct))
        .unwrap_or(default_pct / 100.0)
}

/// Mirror Python `_parse_skill_parts(param, defaults)` for 2-element tuples.
pub fn parse_skill_parts_2(param: Option<&str>, defaults: (f64, f64)) -> (f64, f64) {
    let parts = split_raw_skill_parts(param);
    let a = skill_part_float(&parts, 0, defaults.0);
    let b = skill_part_float(&parts, 1, defaults.1);
    (a, b)
}

/// Soul water (`玲珑魂水` Lv0..8) parameters: `(max_bp, heal_pct, heal_mp)`.
/// Exact match to `scarlet/universal_rules.py:_SOUL_WATER_BY_LEVEL` (`codex/items.json:90-97`).
pub fn soul_water_params(level: i32) -> (i32, f64, i32) {
    match level.clamp(0, 8) {
        0 => (0, 0.0, 0),
        1 => (3, 0.20, 0),
        2 => (5, 0.20, 0),
        3 => (6, 0.20, 2),
        4 => (8, 0.20, 2),
        5 => (9, 0.25, 2),
        6 => (11, 0.25, 2),
        7 => (13, 0.25, 2),
        _ => (15, 0.30, 3),
    }
}

/// Mirror Python `can_open_door_with_bp(items, key_item_id, door_count, blood_point)`.
///
/// - Lv0..4: NEVER legal (0 BP doors across C1–C6!).
/// - Lv5..6: Yellow (1) = 1 BP per key; Blue/Red/Green never.
/// - Lv7..8: Yellow (1) = 1 BP per key; Blue (2) = 3 BP per key; Red/Green never.
pub fn can_open_door_with_bp(
    soul_water_level: i32,
    key_item_id: i32,
    door_count: i32,
    blood_point: i32,
) -> (bool, i32) {
    if door_count <= 0 || blood_point <= 0 {
        return (false, 0);
    }
    let per_key: Option<i32> = match key_item_id {
        1 if soul_water_level >= 5 => Some(1),
        2 if soul_water_level >= 7 => Some(3),
        _ => None,
    };
    let Some(unit_cost) = per_key else {
        return (false, 0);
    };
    let Some(total_cost) = unit_cost.checked_mul(door_count) else {
        return (false, 0);
    };
    if blood_point >= total_cost {
        (true, total_cost)
    } else {
        (false, 0)
    }
}

/// Mirror Python `apply_heal_with_blood_pool(...)` verbatim.
///
/// Preserves overheal (`if hp > max_hp`), fills up to `max(hp, int(max_hp * clamp(fill_ratio, 0, 1)))`,
/// and banks any remaining positive heal 1:1 into `hp_pool` when `has_blood_pool == true`.
pub fn apply_heal_with_blood_pool(
    hp: i32,
    max_hp: i32,
    hp_pool: i32,
    heal_amount: i32,
    has_blood_pool: bool,
    fill_ratio: f64,
) -> (i32, i32) {
    let cur_hp = hp;
    let cur_pool = hp_pool.max(0);
    if heal_amount <= 0 {
        return (cur_hp, cur_pool);
    }
    let ratio = if !fill_ratio.is_finite() {
        1.0
    } else {
        fill_ratio.clamp(0.0, 1.0)
    };
    let fill_target = (((max_hp.max(0) as f64) * ratio) as i32).max(0);
    let effective_cap = cur_hp.max(fill_target);
    let headroom = effective_cap.saturating_sub(cur_hp).max(0);
    let to_hp = heal_amount.min(headroom);
    let new_hp = cur_hp.saturating_add(to_hp);
    let overflow = heal_amount.saturating_sub(to_hp);
    let new_pool = if has_blood_pool && overflow > 0 {
        cur_pool.saturating_add(overflow)
    } else {
        cur_pool
    };
    (new_hp, new_pool)
}

/// Mirror Python `withdraw_blood_pool(...)` verbatim.
/// Returns `(new_hp, new_hp_pool, withdrawn)`.
pub fn withdraw_blood_pool(
    hp: i32,
    max_hp: i32,
    hp_pool: i32,
    fill_ratio: f64,
) -> (i32, i32, i32) {
    let cur_hp = hp;
    let cur_pool = hp_pool.max(0);
    if cur_pool <= 0 {
        return (cur_hp, cur_pool, 0);
    }
    let ratio = if !fill_ratio.is_finite() {
        1.0
    } else {
        fill_ratio.clamp(0.0, 1.0)
    };
    let fill_target = (((max_hp.max(0) as f64) * ratio) as i32).max(0);
    let needed = fill_target.saturating_sub(cur_hp).max(0);
    if needed <= 0 {
        return (cur_hp, cur_pool, 0);
    }
    let withdrawn = cur_pool.min(needed);
    (
        cur_hp.saturating_add(withdrawn),
        cur_pool.saturating_sub(withdrawn),
        withdrawn,
    )
}

#[derive(Clone, Debug)]
pub struct UniversalHeroSpec {
    pub atk: i32,
    pub def: i32,
    pub shield: i32,
    pub speed: i32,
    pub phys_res: f64,
    pub mag_res: f64,
    pub phys_dmg_mult: f64,
    pub mag_dmg_mult: f64,
    pub shield_effect_mult: f64,
    pub lifesteal: f64,
    pub preemptive_hits: i32,
    pub immune_normal_hits: i32,
    pub reflect_def_true_ratio: f64,
    pub atk_mag_bonus_ratio: f64,
    pub extra_attack_dmg_mult: f64,
    pub phys_pen: f64,
    pub mag_pen: f64,
    pub def_ignore_ratio: f64,
    pub poison_stacks: i32,
    pub allied_atk_bonus: f64,
    pub has_mastered_awakening: bool,
    pub skill_dmg_mult: f64,
    pub skill_heal_mult: f64,
    pub weiya_hp_threshold: f64,
}

impl Default for UniversalHeroSpec {
    fn default() -> Self {
        Self {
            atk: 0,
            def: 0,
            shield: 0,
            speed: 5,
            phys_res: 0.0,
            mag_res: 0.0,
            phys_dmg_mult: 1.0,
            mag_dmg_mult: 1.0,
            shield_effect_mult: 1.0,
            lifesteal: 0.0,
            preemptive_hits: 0,
            immune_normal_hits: 0,
            reflect_def_true_ratio: 0.0,
            atk_mag_bonus_ratio: 0.0,
            extra_attack_dmg_mult: 1.0,
            phys_pen: 0.0,
            mag_pen: 0.0,
            def_ignore_ratio: 0.0,
            poison_stacks: 0,
            allied_atk_bonus: 0.0,
            has_mastered_awakening: true,
            skill_dmg_mult: 1.0,
            skill_heal_mult: 1.0,
            weiya_hp_threshold: 0.50,
        }
    }
}

#[derive(Clone, Debug)]
pub struct UniversalEnemySpec {
    pub hp: i32,
    pub attack: i32,
    pub defense: i32,
    pub speed: i32,
    pub mp: i32,
    pub phys_res: f64,
    pub mag_res: f64,

    // Special & classification flags
    pub is_allied: bool,
    pub is_unbeatable_melee: bool, // 长河虚像
    pub has_mediocrity_evil: bool, // 凡庸之恶
    pub has_non_cradle_trait: bool,
    pub has_undying: bool,         // 不灭之躯
    pub has_no_heal: bool,         // 无心无血
    pub has_ether_drain: bool,     // 以太涸绝阵
    pub has_corrupt_heart: bool,   // 残躯腐心
    pub has_immune_map_dmg: bool,  // 命落终影

    // Cradle traits
    pub has_swagger: bool,
    pub swagger_ratio: f64,
    pub has_bone_harvest: bool,
    pub bone_harvest_ratio: f64,
    pub has_shield_block: bool,
    pub sb_flat: f64,
    pub sb_def_ratio: f64,
    pub has_thorns: bool,
    pub thorns_ratio: f64,
    pub has_ether_blade: bool,
    pub ether_ratio: f64,
    pub has_quench: bool,
    pub quench_bonus: f64,
    pub has_swift: bool,
    pub swift_ratio: f64,
    pub has_bite: bool,
    pub bite_ratio: f64,
    pub has_kuxiu: bool,
    pub kuxiu_ratio: f64,
    pub has_burst: bool,
    pub burst_mult: f64,
    pub burst_stun: i32,
    pub has_firestar: bool,
    pub firestar_charge: i32,
    pub firestar_mult: f64,

    // Universal traits
    pub has_co_death: bool,
    pub co_death_atk_per: f64,
    pub co_death_hp_ratio: f64,
    pub has_alchemy: bool,
    pub alchemy_atk_per: f64,
    pub alchemy_hp_ratio: f64,
    pub has_water_unity: bool,
    pub water_atk_per: f64,
    pub water_hp_ratio: f64,
    pub has_snow_cloak: bool,
    pub snow_atk_per: f64,
    pub has_crystal_res: bool,
    pub crystal_ratios: [f64; 5],
    pub has_suihui: bool,
    pub suihui_ratio: f64,
    pub has_suiyou: bool,
    pub suiyou_ratio: f64,
    pub has_swift_guard: bool,
    pub swift_guard_ratio: f64,
    pub has_rage: bool,
    pub rage_atk_ratio: f64,
    pub rage_spd_flat: i32,
    pub rage_def_ratio: f64,
    pub has_courage_fist: bool,
    pub courage_ratio: f64,
    pub has_light_heart: bool,
    pub light_heart_ratio: f64,
    pub has_arcane_purge: bool,
    pub arcane_purge_ratio: f64,
    pub has_intimidate: bool,
    pub intimidate_ratio: f64,
    pub has_signature: bool,
    pub sig_mult: f64,
    pub sig_stun: i32,
    pub has_crimson_curse: bool,
    pub curse_turns: i32,
    pub curse_mult: f64,
    pub has_vanguard: bool,
    pub vanguard_red: f64,
    pub has_holy_block: bool,
    pub hb_flat: f64,
    pub hb_def_ratio: f64,
    pub has_scale_armor: bool,
    pub sa_flat: f64,
    pub sa_def_ratio: f64,
    pub has_emerg_block: bool,
    pub emerg_ratio: f64,
    pub has_pride: bool,
    pub pride_ratio: f64,
    pub has_counter: bool,
    pub counter_ratio: f64,
    pub has_magic_weapon: bool,
    pub magic_weapon_dmg: f64,
    pub has_shred: bool,
    pub shred_flat: f64,
    pub shred_ratio: f64,
    pub has_fire_strike: bool,
    pub fs_mult: f64,
    pub fs_res_drop: f64,
    pub has_steel_crit: bool,
    pub sc_every_int: i32,
    pub sc_mult: f64,
    pub enemy_lifesteal: f64,
    pub has_frenzy: bool,
    pub frenzy_turns: i32,
    pub frenzy_ls: f64,
    pub has_hellfire: bool,
    pub hf_self: f64,
    pub hf_hero: f64,
    pub has_magma: bool,
    pub magma_chg: i32,
    pub magma_mult: f64,
    pub magma_pr_drop: f64,
    pub magma_mr_drop: f64,
    pub has_avalanche: bool,
    pub ava_chg: i32,
    pub ava_mult: f64,
    pub ava_spd: f64,
    pub has_freeze: bool,
    pub frz_turns: i32,
    pub frz_dmg: f64,
    pub has_poison_skill: bool,
    pub poi_dmg: f64,
    pub poi_pr_drop: f64,
    pub has_quick_shield: bool,
    pub qs_ratio: f64,
    pub has_mana_burst: bool,
    pub mburst_base_mult: f64,
    pub mburst_need_int: i32,
    pub mburst_extra_mult: f64,
    pub has_mana_bolt: bool,
    pub mb_mult: f64,
    pub has_sat_charge: bool,
    pub sat_mult: f64,
}

impl Default for UniversalEnemySpec {
    fn default() -> Self {
        Self {
            hp: 1,
            attack: 0,
            defense: 0,
            speed: 5,
            mp: 0,
            phys_res: 0.0,
            mag_res: 0.0,
            is_allied: false,
            is_unbeatable_melee: false,
            has_mediocrity_evil: false,
            has_non_cradle_trait: false,
            has_undying: false,
            has_no_heal: false,
            has_ether_drain: false,
            has_corrupt_heart: false,
            has_immune_map_dmg: false,
            has_swagger: false,
            swagger_ratio: 0.30,
            has_bone_harvest: false,
            bone_harvest_ratio: 0.10,
            has_shield_block: false,
            sb_flat: 3.0,
            sb_def_ratio: 0.25,
            has_thorns: false,
            thorns_ratio: 0.25,
            has_ether_blade: false,
            ether_ratio: 0.50,
            has_quench: false,
            quench_bonus: 5.0,
            has_swift: false,
            swift_ratio: 0.20,
            has_bite: false,
            bite_ratio: 0.20,
            has_kuxiu: false,
            kuxiu_ratio: 0.25,
            has_burst: false,
            burst_mult: 1.0,
            burst_stun: 2,
            has_firestar: false,
            firestar_charge: 4,
            firestar_mult: 6.0,
            has_co_death: false,
            co_death_atk_per: 2.0,
            co_death_hp_ratio: 0.20,
            has_alchemy: false,
            alchemy_atk_per: 5.0,
            alchemy_hp_ratio: 0.10,
            has_water_unity: false,
            water_atk_per: 4.0,
            water_hp_ratio: 0.0,
            has_snow_cloak: false,
            snow_atk_per: 5.0,
            has_crystal_res: false,
            crystal_ratios: [0.25, 0.25, 0.25, 0.25, 0.50],
            has_suihui: false,
            suihui_ratio: 0.10,
            has_suiyou: false,
            suiyou_ratio: 0.25,
            has_swift_guard: false,
            swift_guard_ratio: 0.15,
            has_rage: false,
            rage_atk_ratio: 0.10,
            rage_spd_flat: 25,
            rage_def_ratio: 0.10,
            has_courage_fist: false,
            courage_ratio: 0.25,
            has_light_heart: false,
            light_heart_ratio: 0.15,
            has_arcane_purge: false,
            arcane_purge_ratio: 0.50,
            has_intimidate: false,
            intimidate_ratio: 0.20,
            has_signature: false,
            sig_mult: 4.0,
            sig_stun: 1,
            has_crimson_curse: false,
            curse_turns: 1,
            curse_mult: 1.0,
            has_vanguard: false,
            vanguard_red: 0.25,
            has_holy_block: false,
            hb_flat: 20.0,
            hb_def_ratio: 0.10,
            has_scale_armor: false,
            sa_flat: 15.0,
            sa_def_ratio: 0.01,
            has_emerg_block: false,
            emerg_ratio: 0.50,
            has_pride: false,
            pride_ratio: 0.25,
            has_counter: false,
            counter_ratio: 0.15,
            has_magic_weapon: false,
            magic_weapon_dmg: 50.0,
            has_shred: false,
            shred_flat: 2.0,
            shred_ratio: 0.05,
            has_fire_strike: false,
            fs_mult: 2.0,
            fs_res_drop: 0.05,
            has_steel_crit: false,
            sc_every_int: 3,
            sc_mult: 3.0,
            enemy_lifesteal: 0.0,
            has_frenzy: false,
            frenzy_turns: 10,
            frenzy_ls: 0.30,
            has_hellfire: false,
            hf_self: 50.0,
            hf_hero: 100.0,
            has_magma: false,
            magma_chg: 3,
            magma_mult: 3.0,
            magma_pr_drop: 0.05,
            magma_mr_drop: 0.05,
            has_avalanche: false,
            ava_chg: 3,
            ava_mult: 4.0,
            ava_spd: 10.0,
            has_freeze: false,
            frz_turns: 3,
            frz_dmg: 250.0,
            has_poison_skill: false,
            poi_dmg: 1000.0,
            poi_pr_drop: 0.10,
            has_quick_shield: false,
            qs_ratio: 0.30,
            has_mana_burst: false,
            mburst_base_mult: 1.5,
            mburst_need_int: 2,
            mburst_extra_mult: 3.0,
            has_mana_bolt: false,
            mb_mult: 1.5,
            has_sat_charge: false,
            sat_mult: 2.0,
        }
    }
}

impl UniversalEnemySpec {
    /// Parse a raw `(stats, traits, skills)` enemy definition identically to
    /// `scarlet/universal_rules.py:_monster_to_enemy_dict` + `simulate_universal_battle`.
    pub fn from_raw(
        hp: i32,
        attack: i32,
        defense: i32,
        speed: i32,
        mp: i32,
        phys_res: f64,
        mag_res: f64,
        traits: &[String],
        skills: &HashMap<String, String>,
    ) -> Self {
        let mut e = Self {
            hp,
            attack,
            defense,
            speed,
            mp,
            phys_res,
            mag_res,
            ..Self::default()
        };

        // Union of explicit traits and skills keys
        let mut all_traits: Vec<&str> = Vec::with_capacity(traits.len() + skills.len());
        for t in traits {
            if !all_traits.contains(&t.as_str()) {
                all_traits.push(t.as_str());
            }
        }
        for k in skills.keys() {
            if !all_traits.contains(&k.as_str()) {
                all_traits.push(k.as_str());
            }
        }

        let has = |name: &str| all_traits.contains(&name);
        let sk = |name: &str| skills.get(name).map(|s| s.as_str());

        for &t in &all_traits {
            if is_allied_skill(t) {
                e.is_allied = true;
            }
            if !is_cradle_compatible_trait(t) {
                e.has_non_cradle_trait = true;
            }
        }

        e.is_unbeatable_melee = has("长河虚像");
        e.has_mediocrity_evil = has("凡庸之恶");
        e.has_undying = has("不灭之躯");
        e.has_no_heal = has("无心无血");
        e.has_ether_drain = has("以太涸绝阵");
        e.has_corrupt_heart = has("残躯腐心");
        e.has_immune_map_dmg = has("命落终影");

        // Cradle traits
        if has("虚张声势") {
            e.has_swagger = true;
            e.swagger_ratio = parse_percent_ratio(sk("虚张声势"), 30.0);
        }
        if has("敲骨吸髓") {
            e.has_bone_harvest = true;
            e.bone_harvest_ratio = parse_percent_ratio(sk("敲骨吸髓"), 10.0);
        }
        if has("盾牌格挡") {
            e.has_shield_block = true;
            let parts = split_raw_skill_parts(sk("盾牌格挡"));
            e.sb_flat = skill_part_float(&parts, 0, 3.0);
            e.sb_def_ratio = skill_part_percent(&parts, 1, 25.0);
        }
        if has("荆棘环身") {
            e.has_thorns = true;
            e.thorns_ratio = parse_percent_ratio(sk("荆棘环身"), 25.0);
        }
        if has("以太秘剑") {
            e.has_ether_blade = true;
            e.ether_ratio = parse_percent_ratio(sk("以太秘剑"), 50.0);
        }
        if has("淬火之刃") {
            e.has_quench = true;
            // Match universal_rules.py:1214 (`int(_parse_skill_float(..., 5.0))`)
            e.quench_bonus = (parse_skill_float(sk("淬火之刃"), 5.0) as i32) as f64;
        }
        if has("迅翼追击") {
            e.has_swift = true;
            e.swift_ratio = parse_percent_ratio(sk("迅翼追击"), 20.0);
        }
        if has("撕咬") {
            e.has_bite = true;
            e.bite_ratio = parse_percent_ratio(sk("撕咬"), 20.0);
        }
        if has("枯朽腐骨") {
            e.has_kuxiu = true;
            e.kuxiu_ratio = parse_percent_ratio(sk("枯朽腐骨"), 25.0);
        }
        if has("爆裂化合物") {
            e.has_burst = true;
            let parts = split_raw_skill_parts(sk("爆裂化合物"));
            e.burst_mult = skill_part_percent(&parts, 0, 100.0);
            e.burst_stun = skill_part_float(&parts, 1, 2.0) as i32;
        }
        if has("焰火飞星") {
            e.has_firestar = true;
            let parts = split_raw_skill_parts(sk("焰火飞星"));
            e.firestar_charge = (skill_part_float(&parts, 0, 4.0) as i32).max(1);
            e.firestar_mult = skill_part_percent(&parts, 1, 600.0);
        }

        // Universal traits
        if has("共亡协志") {
            e.has_co_death = true;
            let parts = split_raw_skill_parts(sk("共亡协志"));
            e.co_death_atk_per = skill_part_float(&parts, 0, 2.0);
            e.co_death_hp_ratio = skill_part_percent(&parts, 1, 20.0);
        }
        if has("炼金矩阵") {
            e.has_alchemy = true;
            let parts = split_raw_skill_parts(sk("炼金矩阵"));
            e.alchemy_atk_per = skill_part_float(&parts, 0, 5.0);
            e.alchemy_hp_ratio = skill_part_percent(&parts, 1, 10.0);
        }
        if has("水天一色") {
            e.has_water_unity = true;
            let parts = split_raw_skill_parts(sk("水天一色"));
            e.water_atk_per = skill_part_float(&parts, 0, 4.0);
            e.water_hp_ratio = skill_part_percent(&parts, 1, 0.0);
        }
        if has("坍雪寒裘") {
            e.has_snow_cloak = true;
            e.snow_atk_per = parse_skill_float(sk("坍雪寒裘"), 5.0);
        }
        if has("晶体共鸣") {
            e.has_crystal_res = true;
            let parts = split_raw_skill_parts(sk("晶体共鸣"));
            e.crystal_ratios = [
                skill_part_percent(&parts, 0, 25.0),
                skill_part_percent(&parts, 1, 25.0),
                skill_part_percent(&parts, 2, 25.0),
                skill_part_percent(&parts, 3, 25.0),
                skill_part_percent(&parts, 4, 50.0),
            ];
        }
        if has("溯洄") {
            e.has_suihui = true;
            e.suihui_ratio = parse_percent_ratio(sk("溯洄"), 10.0);
        }
        if has("溯游") {
            e.has_suiyou = true;
            e.suiyou_ratio = parse_percent_ratio(sk("溯游"), 25.0);
        }
        if has("速战固守") {
            e.has_swift_guard = true;
            e.swift_guard_ratio = parse_percent_ratio(sk("速战固守"), 15.0);
        }
        if has("暴怒") {
            e.has_rage = true;
            let parts = split_raw_skill_parts(sk("暴怒"));
            e.rage_atk_ratio = skill_part_percent(&parts, 0, 10.0);
            e.rage_spd_flat = skill_part_float(&parts, 1, 25.0) as i32;
            e.rage_def_ratio = skill_part_percent(&parts, 2, 10.0);
        }
        if has("勇气之拳") {
            e.has_courage_fist = true;
            e.courage_ratio = parse_percent_ratio(sk("勇气之拳"), 25.0);
        }
        if has("光之心") {
            e.has_light_heart = true;
            e.light_heart_ratio = parse_percent_ratio(sk("光之心"), 15.0);
        }
        if has("奥能净化") {
            e.has_arcane_purge = true;
            e.arcane_purge_ratio = parse_percent_ratio(sk("奥能净化"), 50.0);
        }
        if has("威吓") {
            e.has_intimidate = true;
            e.intimidate_ratio = parse_percent_ratio(sk("威吓"), 20.0);
        }
        if has("招牌技") {
            e.has_signature = true;
            let parts = split_raw_skill_parts(sk("招牌技"));
            e.sig_mult = skill_part_percent(&parts, 0, 400.0);
            e.sig_stun = skill_part_float(&parts, 1, 1.0) as i32;
        }
        if has("猩红诅咒") {
            e.has_crimson_curse = true;
            let parts = split_raw_skill_parts(sk("猩红诅咒"));
            e.curse_turns = skill_part_float(&parts, 0, 1.0) as i32;
            e.curse_mult = skill_part_percent(&parts, 1, 100.0);
        }
        if has("陷阵之志") {
            e.has_vanguard = true;
            e.vanguard_red = parse_percent_ratio(sk("陷阵之志"), 25.0);
        }
        if has("圣盾格挡") {
            e.has_holy_block = true;
            let parts = split_raw_skill_parts(sk("圣盾格挡"));
            e.hb_flat = skill_part_float(&parts, 0, 20.0);
            e.hb_def_ratio = skill_part_percent(&parts, 1, 10.0);
        }
        if has("护身鳞甲") {
            e.has_scale_armor = true;
            let parts = split_raw_skill_parts(sk("护身鳞甲"));
            e.sa_flat = skill_part_float(&parts, 0, 15.0);
            e.sa_def_ratio = skill_part_percent(&parts, 1, 1.0);
        }
        if has("紧急格挡") {
            e.has_emerg_block = true;
            e.emerg_ratio = parse_percent_ratio(sk("紧急格挡"), 50.0);
        }
        if has("勇者骄傲") {
            e.has_pride = true;
            e.pride_ratio = parse_percent_ratio(sk("勇者骄傲"), 25.0);
        }
        if has("反击风暴") {
            e.has_counter = true;
            e.counter_ratio = parse_percent_ratio(sk("反击风暴"), 15.0);
        }
        if has("魔化武器") {
            e.has_magic_weapon = true;
            e.magic_weapon_dmg = parse_skill_float(sk("魔化武器"), 50.0);
        }
        if has("裂甲打击") {
            e.has_shred = true;
            let parts = split_raw_skill_parts(sk("裂甲打击"));
            e.shred_flat = skill_part_float(&parts, 0, 2.0);
            e.shred_ratio = skill_part_percent(&parts, 1, 5.0);
        }
        if has("烈火强袭") {
            e.has_fire_strike = true;
            let parts = split_raw_skill_parts(sk("烈火强袭"));
            e.fs_mult = skill_part_float(&parts, 0, 2.0);
            e.fs_res_drop = skill_part_percent(&parts, 1, 5.0);
        }
        if has("钢刃流火") {
            e.has_steel_crit = true;
            let parts = split_raw_skill_parts(sk("钢刃流火"));
            let sc_every = skill_part_float(&parts, 0, 3.0);
            e.sc_every_int = (sc_every as i32).max(1);
            e.sc_mult = skill_part_percent(&parts, 1, 300.0);
        }
        if has("嗜血") {
            e.enemy_lifesteal = parse_percent_ratio(sk("嗜血"), 20.0);
        }
        if has("不洁狂热") {
            e.has_frenzy = true;
            let parts = split_raw_skill_parts(sk("不洁狂热"));
            e.frenzy_turns = skill_part_float(&parts, 0, 10.0) as i32;
            e.frenzy_ls = skill_part_percent(&parts, 1, 30.0);
        }
        if has("业火焚躯") {
            e.has_hellfire = true;
            let (s, h) = parse_skill_parts_2(sk("业火焚躯"), (50.0, 100.0));
            e.hf_self = s;
            e.hf_hero = h;
        }
        if has("岩浆迸发") {
            e.has_magma = true;
            let parts = split_raw_skill_parts(sk("岩浆迸发"));
            e.magma_chg = (skill_part_float(&parts, 0, 3.0) as i32).max(1);
            e.magma_mult = skill_part_percent(&parts, 1, 300.0);
            e.magma_pr_drop = skill_part_percent(&parts, 2, 5.0);
            e.magma_mr_drop = skill_part_percent(&parts, 3, 5.0);
        }
        if has("雪崩") {
            e.has_avalanche = true;
            let parts = split_raw_skill_parts(sk("雪崩"));
            e.ava_chg = (skill_part_float(&parts, 0, 3.0) as i32).max(1);
            e.ava_mult = skill_part_percent(&parts, 1, 400.0);
            e.ava_spd = skill_part_float(&parts, 2, 10.0);
        }
        if has("冰封禁制") {
            e.has_freeze = true;
            let (t, d) = parse_skill_parts_2(sk("冰封禁制"), (3.0, 250.0));
            e.frz_turns = t as i32;
            e.frz_dmg = d;
        }
        if has("腐蚀之毒") {
            e.has_poison_skill = true;
            let parts = split_raw_skill_parts(sk("腐蚀之毒"));
            e.poi_dmg = skill_part_float(&parts, 0, 1000.0);
            e.poi_pr_drop = skill_part_percent(&parts, 1, 10.0);
        }
        if has("速效坚盾") {
            e.has_quick_shield = true;
            e.qs_ratio = parse_percent_ratio(sk("速效坚盾"), 30.0);
        }
        if has("魔能迸射") {
            e.has_mana_burst = true;
            let parts = split_raw_skill_parts(sk("魔能迸射"));
            e.mburst_base_mult = skill_part_percent(&parts, 0, 150.0);
            let need = skill_part_float(&parts, 1, 2.0);
            e.mburst_need_int = (need as i32).max(1);
            e.mburst_extra_mult = skill_part_percent(&parts, 2, 300.0);
        }
        if has("法力飞弹") {
            e.has_mana_bolt = true;
            e.mb_mult = parse_percent_ratio(sk("法力飞弹"), 150.0);
        }
        if has("饱和充能") {
            e.has_sat_charge = true;
            e.sat_mult = parse_percent_ratio(sk("饱和充能"), 200.0);
        }

        e
    }
}

#[derive(Clone, Debug)]
pub struct UniversalBattleContext {
    pub enemy_hp: Option<i32>,
    pub enemy_max_hp: Option<i32>,
    pub aura_max_hp_bonus: f64,
    pub aura_atk_bonus: f64,
    pub remnant_kills_on_map: i32,
    pub alive_remnants_on_map: i32,
    pub alive_ice_on_map: i32,
    pub alive_constructs_on_map: i32,
    pub alive_water_on_map: i32,
    pub near_commander: bool,
    pub ether_core_stacks: i32,
    pub uncollected_gem_totals: [i32; 5],
    pub suihui_bank: f64,
    pub suiyou_bank: f64,
    pub enemy_atk_mult: f64,
    pub map_has_mediocrity_evil: bool,
    pub max_turns: i32,
}

impl Default for UniversalBattleContext {
    fn default() -> Self {
        Self {
            enemy_hp: None,
            enemy_max_hp: None,
            aura_max_hp_bonus: 0.0,
            aura_atk_bonus: 0.0,
            remnant_kills_on_map: 0,
            alive_remnants_on_map: 0,
            alive_ice_on_map: 0,
            alive_constructs_on_map: 0,
            alive_water_on_map: 0,
            near_commander: false,
            ether_core_stacks: 0,
            uncollected_gem_totals: [0; 5],
            suihui_bank: 0.0,
            suiyou_bank: 0.0,
            enemy_atk_mult: 1.0,
            map_has_mediocrity_evil: false,
            max_turns: 50_000,
        }
    }
}

#[inline]
fn gcd_i64(mut a: i64, mut b: i64) -> i64 {
    a = a.abs();
    b = b.abs();
    while b != 0 {
        let t = a % b;
        a = b;
        b = t;
    }
    a.max(1)
}

#[inline]
fn lcm_i64(a: i64, b: i64) -> i64 {
    if a == 0 || b == 0 {
        return 0;
    }
    (a / gcd_i64(a, b)).saturating_mul(b)
}

/// Exact `f64` Cradle simulator matching `scarlet/cradle_rules.py:simulate_cradle_battle` (L337–505).
pub(crate) fn simulate_cradle_f64(
    hero: &UniversalHeroSpec,
    enemy: &UniversalEnemySpec,
    ctx: &UniversalBattleContext,
) -> Option<i64> {
    if enemy.is_unbeatable_melee {
        return None;
    }
    let base_max_hp = ctx.enemy_max_hp.unwrap_or(enemy.hp);
    let eff_max_hp = (base_max_hp as f64) * (1.0 + ctx.aura_max_hp_bonus);
    let mut cur_enemy_hp = match ctx.enemy_hp {
        None => eff_max_hp,
        Some(h) => h as f64,
    };
    if !eff_max_hp.is_finite() || !cur_enemy_hp.is_finite() {
        return None;
    }
    if cur_enemy_hp <= 0.0 {
        return Some(0);
    }

    let e_base_atk = enemy.attack;
    let e_def = enemy.defense;
    let e_spd = enemy.speed.max(1);
    let h_spd = hero.speed.max(1);

    let mut atk_rate = 1.0;
    if enemy.has_swagger && cur_enemy_hp >= eff_max_hp - 1e-9 {
        atk_rate += enemy.swagger_ratio;
    }
    if enemy.has_bone_harvest && ctx.remnant_kills_on_map > 0 {
        atk_rate += (ctx.remnant_kills_on_map as f64) * enemy.bone_harvest_ratio;
    }
    let e_atk = ((e_base_atk as f64) * atk_rate + 1e-9).floor() as i32;

    let mut raw_hero = ((hero.atk - e_def).max(0)) as f64;
    if raw_hero <= 1e-11 {
        return None;
    }
    if enemy.has_shield_block {
        raw_hero = (raw_hero - (enemy.sb_flat + (e_def as f64) * enemy.sb_def_ratio)).max(0.0);
    }
    let hero_hit = raw_hero * (1.0 - enemy.phys_res);
    if !hero_hit.is_finite() || hero_hit <= 1e-11 {
        return None;
    }

    let mut e_mp = enemy.mp;
    let mut burst_uses = if enemy.has_burst { 1 } else { 0 };
    let mut firestar_uses = if enemy.has_firestar { 5 } else { 0 };
    let mut cast_remaining = 0;

    let mut hero_dmg_taken_mult = 1.0;
    let mut bite_applied = false;
    let mut hero_stun = 0;
    let mut hero_damage_taken = 0.0;

    if burst_uses == 0 && firestar_uses == 0 && !enemy.has_thorns {
        let hits_f = (cur_enemy_hp / hero_hit).ceil();
        if hits_f.is_nan() {
            return None;
        }
        let hits_needed = if !hits_f.is_finite() || hits_f >= (i64::MAX as f64) {
            i64::MAX
        } else {
            hits_f as i64
        };
        let enemy_attacks = compute_atb_enemy_attacks_i64(hits_needed, h_spd, e_spd);
        if enemy_attacks <= 0 {
            return Some(0);
        }
        let per_hit = if enemy.has_ether_blade {
            (e_atk as f64) * enemy.ether_ratio
        } else {
            let base_phys = ((e_atk - hero.def).max(0)) as f64;
            if base_phys <= 0.0 {
                return Some(0);
            }
            let mult = 1.0 + if enemy.has_bite { enemy.bite_ratio } else { 0.0 };
            let mut ph = base_phys * mult;
            if enemy.has_quench {
                ph += enemy.quench_bonus * mult;
            }
            if enemy.has_swift {
                ph += base_phys * enemy.swift_ratio * mult;
            }
            ph
        };
        let net = ((enemy_attacks as f64) * per_hit - (hero.shield as f64)).max(0.0);
        return Some(godot_snappedi_i64(net));
    }

    let hero_rate = 1.0;
    let enemy_rate = (h_spd as f64) / (e_spd as f64);
    let mut hero_q = hero_rate;
    let mut enemy_q = enemy_rate;

    for _ in 0..ctx.max_turns {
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
            if enemy.has_thorns && dealt > 0.0 {
                hero_damage_taken += dealt * enemy.thorns_ratio * hero_dmg_taken_mult;
            }
            cur_enemy_hp -= hero_hit;
            if cur_enemy_hp <= 1e-9 {
                let net = (hero_damage_taken - (hero.shield as f64)).max(0.0);
                return Some(godot_snappedi_i64(net));
            }
        } else {
            enemy_q += enemy_rate;
            if cast_remaining > 0 {
                cast_remaining -= 1;
                if cast_remaining == 0 {
                    hero_damage_taken +=
                        ((e_atk as f64) * enemy.firestar_mult) * hero_dmg_taken_mult;
                }
                continue;
            }
            if burst_uses > 0 && e_mp >= 1 {
                e_mp -= 1;
                burst_uses -= 1;
                hero_damage_taken += ((e_atk as f64) * enemy.burst_mult) * hero_dmg_taken_mult;
                hero_stun += enemy.burst_stun;
                continue;
            }
            if firestar_uses > 0 && e_mp >= 2 {
                e_mp -= 2;
                firestar_uses -= 1;
                cast_remaining = enemy.firestar_charge;
                continue;
            }
            if enemy.has_ether_blade {
                hero_damage_taken += ((e_atk as f64) * enemy.ether_ratio) * hero_dmg_taken_mult;
            } else {
                let base_phys = ((e_atk - hero.def).max(0)) as f64;
                if base_phys > 0.0 {
                    if enemy.has_bite && !bite_applied {
                        hero_dmg_taken_mult += enemy.bite_ratio;
                        bite_applied = true;
                    }
                    let mut hit_total = base_phys * hero_dmg_taken_mult;
                    if enemy.has_quench {
                        hit_total += enemy.quench_bonus * hero_dmg_taken_mult;
                    }
                    if enemy.has_swift {
                        hit_total += base_phys * enemy.swift_ratio * hero_dmg_taken_mult;
                    }
                    hero_damage_taken += hit_total;
                }
            }
        }
    }

    None
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum CastKind {
    None,
    Firestar,
    Magma,
    Avalanche,
}

/// Exact Rust port of `scarlet/universal_rules.py:simulate_universal_battle` (L1242–2087).
/// Compute flat HP bonus from `晶体共鸣` given uncollected map stat gems.
#[inline]
pub fn compute_crystal_res_hp(enemy: &UniversalEnemySpec, uncollected_gem_totals: [i32; 5]) -> i32 {
    if enemy.has_crystal_res && uncollected_gem_totals.iter().any(|&g| g != 0) {
        let gh = uncollected_gem_totals[4];
        let ph = enemy.crystal_ratios[4];
        ((gh as f64) * ph + 1e-9).floor() as i32
    } else {
        0
    }
}

/// Authoritative effective max HP matching `simulate_universal_battle` and Python
/// `compute_effective_enemy_max_hp` exactly.
#[inline]
pub fn compute_effective_enemy_max_hp(
    enemy: &UniversalEnemySpec,
    enemy_max_hp: Option<i32>,
    aura_max_hp_bonus: f64,
    alive_remnants_on_map: i32,
    alive_constructs_on_map: i32,
    alive_water_on_map: i32,
    uncollected_gem_totals: [i32; 5],
) -> i32 {
    let base_max_hp = enemy_max_hp.unwrap_or(enemy.hp);
    let co_death_hp_bonus = if enemy.has_co_death && alive_remnants_on_map > 0 {
        enemy.co_death_hp_ratio * (alive_remnants_on_map as f64)
    } else {
        0.0
    };
    let alchemy_hp_bonus = if enemy.has_alchemy && alive_constructs_on_map > 0 {
        enemy.alchemy_hp_ratio * (alive_constructs_on_map as f64)
    } else {
        0.0
    };
    let water_hp_bonus = if enemy.has_water_unity && alive_water_on_map > 0 {
        enemy.water_hp_ratio * (alive_water_on_map as f64)
    } else {
        0.0
    };
    let res_hp = compute_crystal_res_hp(enemy, uncollected_gem_totals);
    (((base_max_hp + res_hp) as f64)
        * (1.0 + aura_max_hp_bonus + co_death_hp_bonus + alchemy_hp_bonus + water_hp_bonus))
        .floor() as i32
}

pub fn simulate_universal_battle(
    hero: &UniversalHeroSpec,
    enemy: &UniversalEnemySpec,
    ctx: &UniversalBattleContext,
) -> Option<i64> {
    if enemy.is_unbeatable_melee || enemy.is_allied {
        return None;
    }
    if (enemy.has_mediocrity_evil || ctx.map_has_mediocrity_evil) && !hero.has_mastered_awakening {
        return None;
    }

    let uses_only_cradle = !enemy.has_non_cradle_trait
        && ctx.aura_atk_bonus == 0.0
        && hero.phys_res == 0.0
        && hero.mag_res == 0.0
        && hero.phys_dmg_mult == 1.0
        && hero.mag_dmg_mult == 1.0
        && hero.shield_effect_mult == 1.0
        && hero.lifesteal == 0.0
        && hero.preemptive_hits == 0
        && hero.immune_normal_hits == 0
        && hero.reflect_def_true_ratio == 0.0
        && hero.atk_mag_bonus_ratio == 0.0
        && hero.extra_attack_dmg_mult == 1.0
        && hero.phys_pen == 0.0
        && hero.mag_pen == 0.0
        && hero.def_ignore_ratio == 0.0
        && hero.poison_stacks == 0
        && hero.allied_atk_bonus == 0.0
        && ctx.enemy_atk_mult == 1.0;

    if uses_only_cradle {
        return simulate_cradle_f64(hero, enemy, ctx);
    }

    let base_max_hp = ctx.enemy_max_hp.unwrap_or(enemy.hp);
    let eff_hero_atk =
        ((hero.atk as f64) * (1.0 + hero.allied_atk_bonus).max(0.05) + 1e-9).floor() as i32;

    // Tribe scaling
    let mut co_death_atk = 0;
    let mut co_death_hp_bonus = 0.0;
    if enemy.has_co_death && ctx.alive_remnants_on_map > 0 {
        co_death_atk = (enemy.co_death_atk_per * (ctx.alive_remnants_on_map as f64)).trunc() as i32;
        co_death_hp_bonus = enemy.co_death_hp_ratio * (ctx.alive_remnants_on_map as f64);
    }

    let mut alchemy_atk = 0;
    let mut alchemy_hp_bonus = 0.0;
    if enemy.has_alchemy && ctx.alive_constructs_on_map > 0 {
        alchemy_atk =
            (enemy.alchemy_atk_per * (ctx.alive_constructs_on_map as f64)).trunc() as i32;
        alchemy_hp_bonus = enemy.alchemy_hp_ratio * (ctx.alive_constructs_on_map as f64);
    }

    let mut water_atk = 0;
    let mut water_hp_bonus = 0.0;
    if enemy.has_water_unity && ctx.alive_water_on_map > 0 {
        water_atk = (enemy.water_atk_per * (ctx.alive_water_on_map as f64)).trunc() as i32;
        water_hp_bonus = enemy.water_hp_ratio * (ctx.alive_water_on_map as f64);
    }

    let mut snow_atk = 0;
    if enemy.has_snow_cloak && ctx.alive_ice_on_map > 0 {
        snow_atk = (enemy.snow_atk_per * (ctx.alive_ice_on_map as f64)).trunc() as i32;
    }

    // 晶体共鸣
    let mut res_atk = 0;
    let mut res_def = 0;
    let mut res_shield = 0.0;
    let mut res_spd = 0;
    let mut res_hp = 0;
    if enemy.has_crystal_res && ctx.uncollected_gem_totals.iter().any(|&g| g != 0) {
        let [ga, gd, gm, gs, gh] = ctx.uncollected_gem_totals;
        let [pa, pd, pm, ps, ph] = enemy.crystal_ratios;
        res_atk = ((ga as f64) * pa + 1e-9).floor() as i32;
        res_def = ((gd as f64) * pd + 1e-9).floor() as i32;
        res_shield = (gm as f64) * pm;
        res_spd = ((gs as f64) * ps + 1e-9).floor() as i32;
        res_hp = ((gh as f64) * ph + 1e-9).floor() as i32;
    }

    let eff_max_hp = ((base_max_hp + res_hp) as f64)
        * (1.0 + ctx.aura_max_hp_bonus + co_death_hp_bonus + alchemy_hp_bonus + water_hp_bonus);
    let mut cur_enemy_hp = match ctx.enemy_hp {
        None => eff_max_hp,
        Some(h) => (h + res_hp) as f64,
    };
    if !eff_max_hp.is_finite() || !cur_enemy_hp.is_finite() {
        return None;
    }
    if cur_enemy_hp <= 0.0 {
        return Some(0);
    }

    // 溯洄
    if enemy.has_suihui && ctx.suihui_bank > 0.0 {
        cur_enemy_hp = eff_max_hp.min(cur_enemy_hp + ctx.suihui_bank * enemy.suihui_ratio);
    }

    let e_base_atk = enemy.attack + co_death_atk + alchemy_atk + water_atk + snow_atk + res_atk;
    let e_base_def = enemy.defense + res_def;
    let e_base_spd = (enemy.speed + res_spd).max(1);
    let h_spd = hero.speed.max(1);

    let mut atk_rate = (1.0 + ctx.aura_atk_bonus) * ctx.enemy_atk_mult.max(0.05);
    let mut def_rate = 1.0;
    let mut spd_rate = 1.0;
    let mut spd_flat_bonus = 0;

    if enemy.has_swagger && cur_enemy_hp >= eff_max_hp - 1e-9 {
        atk_rate += enemy.swagger_ratio;
    }
    if enemy.has_bone_harvest && ctx.remnant_kills_on_map > 0 {
        atk_rate += (ctx.remnant_kills_on_map as f64) * enemy.bone_harvest_ratio;
    }
    if enemy.has_swift_guard {
        atk_rate += enemy.swift_guard_ratio;
        spd_rate += enemy.swift_guard_ratio;
    }
    if enemy.has_rage && cur_enemy_hp < eff_max_hp - 1e-9 {
        atk_rate += enemy.rage_atk_ratio;
        spd_flat_bonus += enemy.rage_spd_flat;
        def_rate = (def_rate - enemy.rage_def_ratio).max(0.0);
    }

    let mut e_mp = enemy.mp;

    // Pre-battle MP consumption order: 勇气之拳 -> 光之心 -> 招牌技 -> 不洁狂热
    if enemy.has_courage_fist && e_mp >= 1 {
        e_mp -= 1;
        atk_rate += enemy.courage_ratio;
    }
    if enemy.has_light_heart && e_mp >= 1 {
        e_mp -= 1;
        def_rate += enemy.light_heart_ratio;
    }

    let mut eff_hero_shield = (hero.shield as f64) * hero.shield_effect_mult;
    if enemy.has_arcane_purge {
        eff_hero_shield *= (1.0 - enemy.arcane_purge_ratio).max(0.0);
    }

    let mut cur_hero_def = hero.def as f64;
    let mut cur_hero_phys_res = hero.phys_res;
    let mut cur_hero_mag_res = hero.mag_res;
    let mut cur_hero_spd = h_spd as f64;
    let mut cur_e_atk = (((e_base_atk as f64) * atk_rate + 1e-9).floor() as i32).max(0);
    let cur_e_def = (((e_base_def as f64) * def_rate + 1e-9).floor() as i32).max(0);
    let cur_e_spd =
        ((((e_base_spd as f64) * spd_rate + 1e-9).floor() as i32) + spd_flat_bonus).max(1);

    let mut hero_dmg_taken_mult = 1.0;
    let hero_phys_poison_mult = 1.0 + 0.10 * (hero.poison_stacks.max(0) as f64);
    let mut hero_stun = 0;
    let mut hero_disarm = 0;
    let mut hero_disarm_dmg = 0.0;
    let mut hero_damage_taken = 0.0;
    let hero_no_heal = enemy.has_no_heal;
    let mut immune_normal_left = hero.immune_normal_hits.max(0);

    // 溯游 (BEFORE 威吓)
    if enemy.has_suiyou && ctx.suiyou_bank > 0.0 {
        hero_damage_taken += ctx.suiyou_bank * enemy.suiyou_ratio;
    }

    // 威吓 -> 招牌技
    if enemy.has_intimidate {
        hero_dmg_taken_mult += enemy.intimidate_ratio;
    }
    if enemy.has_signature && e_mp >= 4 {
        e_mp -= 4;
        hero_damage_taken += ((cur_e_atk as f64) * enemy.sig_mult)
            * (1.0 - cur_hero_mag_res).max(0.0)
            * hero_dmg_taken_mult;
        hero_stun += enemy.sig_stun;
    }

    let mut curse_left = if enemy.has_crimson_curse {
        enemy.curse_turns
    } else {
        0
    };
    let curse_mult = if enemy.has_crimson_curse {
        enemy.curse_mult
    } else {
        0.0
    };

    let has_undying = enemy.has_undying;
    let mut enemy_dmg_taken_mult = 1.0;
    if enemy.has_vanguard && ctx.near_commander {
        enemy_dmg_taken_mult *= (1.0 - enemy.vanguard_red).max(0.0);
    }

    let mut emerg_triggered = false;
    let mut enemy_shield = res_shield;
    let mut pride_triggered = false;
    let mut bite_applied = false;
    let mut fs_used = false;
    let mut sc_counter = 0;

    let mut frenzy_turns = 0;
    let mut frenzy_ls = 0.0;
    if enemy.has_frenzy && e_mp >= 1 {
        e_mp -= 1;
        frenzy_turns = enemy.frenzy_turns;
        frenzy_ls = enemy.frenzy_ls;
    }

    let mut burst_uses = if enemy.has_burst { 1 } else { 0 };
    let mut firestar_uses = if enemy.has_firestar { 5 } else { 0 };
    let mut freeze_uses = if enemy.has_freeze { 3 } else { 0 };
    let mut poison_uses = if enemy.has_poison_skill { 3 } else { 0 };
    let mut qs_uses = if enemy.has_quick_shield { 2 } else { 0 };
    let mut cur_ether_core_stacks = ctx.ether_core_stacks.max(0);

    let mut cast_kind = CastKind::None;
    let mut cast_remaining = 0;

    let hero_hit_damage = || -> f64 {
        let eff_e_def = (cur_e_def as f64) * (1.0 - hero.def_ignore_ratio).max(0.0);
        let mut raw = (eff_hero_atk as f64) - eff_e_def;
        let mut phys_dmg = 0.0;
        if raw > 1e-11 {
            if enemy.has_shield_block {
                raw = (raw - (enemy.sb_flat + eff_e_def * enemy.sb_def_ratio)).max(0.0);
            }
            if enemy.has_holy_block {
                raw = (raw - (enemy.hb_flat + eff_e_def * enemy.hb_def_ratio)).max(0.0);
            }
            let eff_e_phys_res = enemy.phys_res.min((enemy.phys_res - hero.phys_pen).max(0.0));
            phys_dmg = raw * hero.phys_dmg_mult * (1.0 - eff_e_phys_res).max(0.0);
            if enemy.has_scale_armor {
                phys_dmg = (phys_dmg - (enemy.sa_flat + eff_e_def * enemy.sa_def_ratio)).max(0.0);
            }
            phys_dmg = phys_dmg.max(0.0) * enemy_dmg_taken_mult;
        }
        if has_undying {
            return if phys_dmg > 1e-11 {
                phys_dmg.min(1.0)
            } else {
                0.0
            };
        }
        let mut bonus_mag = 0.0;
        if hero.atk_mag_bonus_ratio > 0.0 {
            let eff_e_mag_res = enemy.mag_res.min((enemy.mag_res - hero.mag_pen).max(0.0));
            bonus_mag = (eff_hero_atk as f64)
                * hero.atk_mag_bonus_ratio
                * hero.mag_dmg_mult
                * (1.0 - eff_e_mag_res).max(0.0)
                * enemy_dmg_taken_mult;
        }
        (phys_dmg + bonus_mag).max(0.0)
    };

    let can_reflect_now = |chd: f64| -> bool {
        hero.reflect_def_true_ratio > 0.0 && chd > 1e-11 && !has_undying
    };

    if hero_hit_damage() <= 1e-11 && !enemy.has_hellfire && !can_reflect_now(cur_hero_def) {
        return None;
    }

    // Preemptive hits phase
    for _ in 0..hero.preemptive_hits.max(0) {
        let hit = hero_hit_damage();
        if hit <= 1e-11 {
            break;
        }
        let absorbed = enemy_shield.min(hit);
        enemy_shield -= absorbed;
        let hp_dmg = cur_enemy_hp.min(hit - absorbed);
        cur_enemy_hp -= hp_dmg;
        if enemy.has_emerg_block
            && !emerg_triggered
            && (absorbed + hp_dmg) > 0.0
            && cur_enemy_hp > 1e-9
        {
            emerg_triggered = true;
            enemy_shield += eff_max_hp * enemy.emerg_ratio;
        }
        if enemy.has_thorns && hp_dmg > 0.0 {
            hero_damage_taken += hp_dmg
                * enemy.thorns_ratio
                * (1.0 - cur_hero_mag_res).max(0.0)
                * hero_dmg_taken_mult;
        }
        if enemy.has_counter {
            hero_damage_taken += ((cur_e_atk as f64) * enemy.counter_ratio) * hero_dmg_taken_mult;
        }
        if hero.lifesteal > 0.0 && !hero_no_heal && hp_dmg > 0.0 {
            hero_damage_taken = (hero_damage_taken - hp_dmg * hero.lifesteal).max(0.0);
        }
        if cur_enemy_hp <= 1e-9 {
            let net = (hero_damage_taken - eff_hero_shield).max(0.0);
            return Some(godot_snappedi_i64(net));
        }
    }

    let mut hero_q = 1.0;
    let mut enemy_q = cur_hero_spd / (cur_e_spd as f64);

    // Steady-state stalemate & O(1) max_turns exit trackers
    let mut min_ehp_steady = f64::INFINITY;
    let mut steady_hero_turns_stale: i32 = 0;
    let mut steady_enemy_turns_stale: i32 = 0;
    let mut period_active = false;
    let mut period_start_hp = 0.0;
    let mut period_start_shield = 0.0;
    let mut period_h_done: i64 = 0;
    let mut period_e_done: i64 = 0;
    let mut max_turns_checked = false;

    macro_rules! reset_steady {
        () => {
            min_ehp_steady = f64::INFINITY;
            steady_hero_turns_stale = 0;
            steady_enemy_turns_stale = 0;
            period_active = false;
            period_h_done = 0;
            period_e_done = 0;
            max_turns_checked = false;
        };
    }

    macro_rules! check_steady_exit {
        ($turns:expr, $acted_is_hero:expr) => {{
            let steady = !(cast_remaining > 0
                || frenzy_turns > 0
                || curse_left > 0
                || hero_stun > 0
                || hero_disarm > 0
                || immune_normal_left > 0
                || enemy.has_hellfire
                || (enemy.has_fire_strike && !fs_used)
                || (enemy.has_bite
                    && !bite_applied
                    && !enemy.has_ether_blade
                    && (cur_e_atk as f64) > cur_hero_def)
                || (enemy.has_shred
                    && cur_hero_def > 1e-11
                    && !enemy.has_ether_blade
                    && (cur_e_atk as f64) > cur_hero_def)
                || (e_mp > 0
                    && ((burst_uses > 0 && e_mp >= 1)
                        || (freeze_uses > 0 && e_mp >= 3)
                        || (poison_uses > 0 && e_mp >= 3)
                        || (qs_uses > 0 && e_mp >= 10)
                        || (firestar_uses > 0 && e_mp >= 2)
                        || (enemy.has_magma && e_mp >= 3)
                        || (enemy.has_avalanche && e_mp >= 5)
                        || (enemy.has_mana_burst && e_mp >= 1)
                        || (enemy.has_mana_bolt && e_mp >= 1)
                        || (enemy.has_sat_charge && e_mp >= 1))));

            let mut should_exit = false;
            if steady {
                let cur_hit = hero_hit_damage();
                let ref_dmg = if can_reflect_now(cur_hero_def) {
                    cur_hero_def * hero.reflect_def_true_ratio * enemy_dmg_taken_mult
                } else {
                    0.0
                };
                let dmg_rate = cur_hero_spd * cur_hit + (cur_e_spd as f64) * ref_dmg;

                if enemy.enemy_lifesteal <= 1e-11
                    && (!enemy.has_emerg_block || emerg_triggered)
                    && (!enemy.has_pride || pride_triggered)
                {
                    if dmg_rate <= 1e-11 {
                        should_exit = true;
                    } else if !max_turns_checked {
                        max_turns_checked = true;
                        let rem_turns = (ctx.max_turns - 1 - $turns).max(0) as f64;
                        let q_gap = (enemy_q - hero_q).max(0.0);
                        let q_neg = (hero_q - enemy_q).max(0.0);
                        let spd_sum = cur_hero_spd + (cur_e_spd as f64);
                        let max_h_turns = rem_turns.min(
                            (rem_turns * cur_hero_spd + (1.0 + q_gap) * (cur_e_spd as f64))
                                / spd_sum
                                + 1.0,
                        );
                        let max_e_turns = rem_turns.min(
                            (rem_turns * (cur_e_spd as f64)
                                + cur_hero_spd
                                + q_neg * (cur_e_spd as f64))
                                / spd_sum
                                + 1.0,
                        );
                        let max_achievable_dmg = max_h_turns * cur_hit + max_e_turns * ref_dmg;
                        if cur_enemy_hp + enemy_shield > max_achievable_dmg * (1.0 + 1e-9) + 1e-6 {
                            should_exit = true;
                        }
                    }
                } else if enemy.enemy_lifesteal > 0.0 {
                    let (avg_e_hit, normal_e_hit) = {
                        let eff_atk_this = cur_e_atk as f64;
                        if enemy.has_ether_blade {
                            let dmg = (eff_atk_this * enemy.ether_ratio)
                                * (1.0 - cur_hero_mag_res).max(0.0)
                                * hero_dmg_taken_mult;
                            (dmg, dmg)
                        } else {
                            let base_phys = (eff_atk_this - cur_hero_def).max(0.0);
                            if base_phys <= 0.0 {
                                (0.0, 0.0)
                            } else {
                                let phys_scale = (1.0 - cur_hero_phys_res).max(0.0)
                                    * hero_dmg_taken_mult
                                    * hero_phys_poison_mult;
                                let mut extra = 0.0;
                                if enemy.has_quench {
                                    extra += enemy.quench_bonus * phys_scale;
                                }
                                if enemy.has_swift {
                                    extra += base_phys * enemy.swift_ratio * phys_scale;
                                }
                                if enemy.has_magic_weapon {
                                    extra += enemy.magic_weapon_dmg
                                        * (1.0 - cur_hero_mag_res).max(0.0)
                                        * hero_dmg_taken_mult;
                                }
                                let normal_hit = base_phys * phys_scale + extra;
                                if enemy.has_steel_crit {
                                    let crit_hit = base_phys * enemy.sc_mult * phys_scale + extra;
                                    let avg_hit = ((enemy.sc_every_int as f64) * normal_hit
                                        + crit_hit)
                                        / ((enemy.sc_every_int + 1) as f64);
                                    (avg_hit, normal_hit)
                                } else {
                                    (normal_hit, normal_hit)
                                }
                            }
                        }
                    };
                    let avg_heal = avg_e_hit * enemy.enemy_lifesteal;
                    let normal_heal = normal_e_hit * enemy.enemy_lifesteal;
                    let heal_rate = (cur_e_spd as f64) * avg_heal;

                    if dmg_rate <= heal_rate + 1e-11 {
                        let cur_ehp = cur_enemy_hp + enemy_shield;
                        if cur_ehp < min_ehp_steady - 1e-9 {
                            min_ehp_steady = cur_ehp;
                            steady_hero_turns_stale = 0;
                            steady_enemy_turns_stale = 0;
                        } else if $acted_is_hero {
                            steady_hero_turns_stale += 1;
                        } else {
                            steady_enemy_turns_stale += 1;
                        }

                        let min_e_stale = if enemy.has_steel_crit {
                            (enemy.sc_every_int + 1).max(2)
                        } else {
                            2
                        };
                        let min_h_stale =
                            (((cur_hero_spd / (cur_e_spd as f64)).ceil() as i32) + 1).max(2);
                        if steady_enemy_turns_stale >= min_e_stale
                            && (cur_hit <= 1e-11 || steady_hero_turns_stale >= min_h_stale)
                        {
                            let sc_deficit = if enemy.has_steel_crit {
                                (enemy.sc_every_int as f64) * (avg_heal - normal_heal).abs()
                            } else {
                                0.0
                            };
                            let max_drop = (cur_hero_spd / (cur_e_spd as f64) + 1.0) * cur_hit
                                + ref_dmg
                                + sc_deficit;
                            if cur_enemy_hp > max_drop + 1e-6 {
                                should_exit = true;
                            }
                        }

                        if !should_exit && cur_hero_spd == ((cur_hero_spd as i64) as f64) {
                            let h_i = cur_hero_spd as i64;
                            let e_i = cur_e_spd as i64;
                            let g = gcd_i64(h_i, e_i);
                            let p = h_i / g;
                            let q = e_i / g;
                            let c = if enemy.has_steel_crit {
                                (enemy.sc_every_int + 1) as i64
                            } else {
                                1
                            };
                            let l_e = lcm_i64(q, c);
                            let l_h = p * (l_e / q);
                            if !period_active {
                                period_active = true;
                                period_start_hp = cur_enemy_hp;
                                period_start_shield = enemy_shield;
                                period_h_done = 0;
                                period_e_done = 0;
                            } else {
                                if $acted_is_hero {
                                    period_h_done += 1;
                                } else {
                                    period_e_done += 1;
                                }
                                if period_h_done == l_h && period_e_done == l_e {
                                    if cur_enemy_hp >= period_start_hp - 1e-9
                                        && enemy_shield >= period_start_shield - 1e-9
                                    {
                                        should_exit = true;
                                    }
                                    period_start_hp = cur_enemy_hp;
                                    period_start_shield = enemy_shield;
                                    period_h_done = 0;
                                    period_e_done = 0;
                                } else if period_h_done > l_h || period_e_done > l_e {
                                    period_start_hp = cur_enemy_hp;
                                    period_start_shield = enemy_shield;
                                    period_h_done = 0;
                                    period_e_done = 0;
                                }
                            }
                        }
                    }
                }
            }
            should_exit
        }};
    }

    for turns in 0..ctx.max_turns {
        let hero_acts = if (hero_q - enemy_q).abs() <= 1e-9 {
            !((cur_e_spd as f64) > cur_hero_spd)
        } else {
            hero_q < enemy_q
        };

        if hero_acts {
            hero_q += 1.0;
            if hero_stun > 0 {
                hero_stun -= 1;
                reset_steady!();
                continue;
            }
            if hero_disarm > 0 {
                hero_disarm -= 1;
                hero_damage_taken +=
                    hero_disarm_dmg * (1.0 - cur_hero_mag_res).max(0.0) * hero_dmg_taken_mult;
                reset_steady!();
                continue;
            }
            if curse_left > 0 {
                curse_left -= 1;
                let self_hit = ((eff_hero_atk as f64) * curse_mult - cur_hero_def).max(0.0)
                    * (1.0 - cur_hero_phys_res).max(0.0);
                hero_damage_taken += self_hit;
                reset_steady!();
                continue;
            }

            let hit = hero_hit_damage();
            if hit <= 1e-11 {
                if !enemy.has_hellfire && !can_reflect_now(cur_hero_def) {
                    return None;
                }
                if !max_turns_checked && check_steady_exit!(turns, true) {
                    return None;
                }
                continue;
            }

            let absorbed = enemy_shield.min(hit);
            enemy_shield -= absorbed;
            let hp_dmg = cur_enemy_hp.min(hit - absorbed);
            cur_enemy_hp -= hp_dmg;

            if enemy.has_emerg_block
                && !emerg_triggered
                && (absorbed + hp_dmg) > 0.0
                && cur_enemy_hp > 1e-9
            {
                emerg_triggered = true;
                enemy_shield += eff_max_hp * enemy.emerg_ratio;
                reset_steady!();
            }

            if enemy.has_thorns && hp_dmg > 0.0 {
                hero_damage_taken += hp_dmg
                    * enemy.thorns_ratio
                    * (1.0 - cur_hero_mag_res).max(0.0)
                    * hero_dmg_taken_mult;
            }
            if enemy.has_counter {
                hero_damage_taken +=
                    ((cur_e_atk as f64) * enemy.counter_ratio) * hero_dmg_taken_mult;
            }
            if hero.lifesteal > 0.0 && !hero_no_heal && hp_dmg > 0.0 {
                hero_damage_taken = (hero_damage_taken - hp_dmg * hero.lifesteal).max(0.0);
            }

            if cur_enemy_hp <= 1e-9 {
                let net = (hero_damage_taken - eff_hero_shield).max(0.0);
                return Some(godot_snappedi_i64(net));
            }

            if !max_turns_checked && check_steady_exit!(turns, true) {
                return None;
            }
        } else {
            enemy_q += cur_hero_spd / (cur_e_spd as f64);

            if enemy.has_pride && !pride_triggered && cur_enemy_hp * 2.0 < eff_max_hp {
                pride_triggered = true;
                atk_rate += enemy.pride_ratio;
                cur_e_atk = (((e_base_atk as f64) * atk_rate + 1e-9).floor() as i32).max(0);
                reset_steady!();
            }

            if enemy.has_hellfire {
                cur_enemy_hp -= enemy.hf_self;
                hero_damage_taken += enemy.hf_hero * hero_dmg_taken_mult;
                if cur_enemy_hp <= 1e-9 {
                    let net = (hero_damage_taken - eff_hero_shield).max(0.0);
                    return Some(godot_snappedi_i64(net));
                }
            }

            let cur_ls = enemy.enemy_lifesteal + if frenzy_turns > 0 { frenzy_ls } else { 0.0 };
            if frenzy_turns > 0 {
                frenzy_turns -= 1;
            }

            let mut enemy_attacked = false;

            if cast_remaining > 0 {
                cast_remaining -= 1;
                if cast_remaining == 0 {
                    match cast_kind {
                        CastKind::Firestar => {
                            let dmg = ((cur_e_atk as f64) * enemy.firestar_mult)
                                * (1.0 - cur_hero_mag_res).max(0.0)
                                * hero_dmg_taken_mult;
                            hero_damage_taken += dmg;
                            enemy_attacked = true;
                        }
                        CastKind::Magma => {
                            let dmg = ((cur_e_atk as f64) * enemy.magma_mult)
                                * (1.0 - cur_hero_mag_res).max(0.0)
                                * hero_dmg_taken_mult;
                            hero_damage_taken += dmg;
                            cur_hero_phys_res -= enemy.magma_pr_drop;
                            cur_hero_mag_res -= enemy.magma_mr_drop;
                            enemy_attacked = true;
                        }
                        CastKind::Avalanche => {
                            let dmg = ((cur_e_atk as f64) * enemy.ava_mult)
                                * (1.0 - cur_hero_mag_res).max(0.0)
                                * hero_dmg_taken_mult;
                            hero_damage_taken += dmg;
                            cur_hero_spd = (cur_hero_spd - enemy.ava_spd).max(1.0);
                            enemy_attacked = true;
                        }
                        CastKind::None => {}
                    }
                    cast_kind = CastKind::None;
                }
            } else if burst_uses > 0 && e_mp >= 1 {
                e_mp -= 1;
                burst_uses -= 1;
                let dmg = ((cur_e_atk as f64) * enemy.burst_mult)
                    * (1.0 - cur_hero_mag_res).max(0.0)
                    * hero_dmg_taken_mult;
                hero_damage_taken += dmg;
                hero_stun += enemy.burst_stun;
                enemy_attacked = true;
            } else if freeze_uses > 0 && e_mp >= 3 {
                e_mp -= 3;
                freeze_uses -= 1;
                hero_disarm += enemy.frz_turns;
                hero_disarm_dmg = enemy.frz_dmg;
            } else if poison_uses > 0 && e_mp >= 3 {
                e_mp -= 3;
                poison_uses -= 1;
                hero_damage_taken +=
                    enemy.poi_dmg * (1.0 - cur_hero_mag_res).max(0.0) * hero_dmg_taken_mult;
                cur_hero_phys_res -= enemy.poi_pr_drop;
                enemy_attacked = true;
            } else if qs_uses > 0 && e_mp >= 10 {
                e_mp -= 10;
                qs_uses -= 1;
                enemy_shield += cur_enemy_hp * enemy.qs_ratio;
            } else if firestar_uses > 0 && e_mp >= 2 {
                e_mp -= 2;
                firestar_uses -= 1;
                cast_kind = CastKind::Firestar;
                cast_remaining = enemy.firestar_charge;
            } else if enemy.has_magma && e_mp >= 3 {
                e_mp -= 3;
                cast_kind = CastKind::Magma;
                cast_remaining = enemy.magma_chg.max(1);
            } else if enemy.has_avalanche && e_mp >= 5 {
                e_mp -= 5;
                cast_kind = CastKind::Avalanche;
                cast_remaining = enemy.ava_chg.max(1);
            } else if enemy.has_mana_burst && e_mp >= 1 {
                e_mp -= 1;
                let mut burst_total_mult = enemy.mburst_base_mult;
                if cur_ether_core_stacks >= enemy.mburst_need_int {
                    cur_ether_core_stacks -= enemy.mburst_need_int;
                    burst_total_mult += enemy.mburst_extra_mult;
                }
                let dmg = ((cur_e_atk as f64) * burst_total_mult)
                    * (1.0 - cur_hero_mag_res).max(0.0)
                    * hero_dmg_taken_mult;
                hero_damage_taken += dmg;
                if cur_ls > 0.0 {
                    cur_enemy_hp = eff_max_hp.min(cur_enemy_hp + dmg * cur_ls);
                }
                enemy_attacked = true;
            } else if enemy.has_mana_bolt && e_mp >= 1 {
                e_mp -= 1;
                let dmg = ((cur_e_atk as f64) * enemy.mb_mult)
                    * (1.0 - cur_hero_mag_res).max(0.0)
                    * hero_dmg_taken_mult;
                hero_damage_taken += dmg;
                if cur_ls > 0.0 {
                    cur_enemy_hp = eff_max_hp.min(cur_enemy_hp + dmg * cur_ls);
                }
                enemy_attacked = true;
            } else if enemy.has_sat_charge && e_mp >= 1 {
                e_mp -= 1;
                let dmg = ((cur_e_atk as f64) * enemy.sat_mult)
                    * (1.0 - cur_hero_mag_res).max(0.0)
                    * hero_dmg_taken_mult;
                hero_damage_taken += dmg;
                if cur_ls > 0.0 {
                    cur_enemy_hp = eff_max_hp.min(cur_enemy_hp + dmg * cur_ls);
                }
                enemy_attacked = true;
            } else {
                // Normal attack: sets enemy_attacked BEFORE checking immune_normal_left!
                enemy_attacked = true;
                if immune_normal_left > 0 {
                    immune_normal_left -= 1;
                } else {
                    let mut eff_atk_this = cur_e_atk as f64;
                    if enemy.has_fire_strike && !fs_used {
                        fs_used = true;
                        eff_atk_this *= enemy.fs_mult;
                        cur_hero_phys_res -= enemy.fs_res_drop;
                    }

                    if enemy.has_ether_blade {
                        let dmg = (eff_atk_this * enemy.ether_ratio)
                            * (1.0 - cur_hero_mag_res).max(0.0)
                            * hero_dmg_taken_mult;
                        hero_damage_taken += dmg;
                        if cur_ls > 0.0 {
                            cur_enemy_hp = eff_max_hp.min(cur_enemy_hp + dmg * cur_ls);
                        }
                    } else {
                        let base_phys = (eff_atk_this - cur_hero_def).max(0.0);
                        if base_phys > 0.0 {
                            if enemy.has_bite && !bite_applied {
                                hero_dmg_taken_mult += enemy.bite_ratio;
                                bite_applied = true;
                                reset_steady!();
                            }
                            let mut crit_mult = 1.0;
                            if enemy.has_steel_crit {
                                if sc_counter >= enemy.sc_every_int {
                                    crit_mult = enemy.sc_mult;
                                    sc_counter = 0;
                                } else {
                                    sc_counter += 1;
                                }
                            }
                            let phys_scale = (1.0 - cur_hero_phys_res).max(0.0)
                                * hero_dmg_taken_mult
                                * hero_phys_poison_mult;
                            let mut hit_total = base_phys * crit_mult * phys_scale;
                            if enemy.has_quench {
                                hit_total += enemy.quench_bonus * phys_scale;
                            }
                            if enemy.has_swift {
                                hit_total += base_phys * enemy.swift_ratio * phys_scale;
                            }
                            if enemy.has_magic_weapon {
                                hit_total += enemy.magic_weapon_dmg
                                    * (1.0 - cur_hero_mag_res).max(0.0)
                                    * hero_dmg_taken_mult;
                            }
                            if enemy.has_shred {
                                cur_hero_def = (cur_hero_def * (1.0 - enemy.shred_ratio)
                                    - enemy.shred_flat)
                                    .max(0.0);
                                if cur_hero_def <= 1e-11
                                    && hero_hit_damage() <= 1e-11
                                    && !enemy.has_hellfire
                                {
                                    return None;
                                }
                            }
                            hero_damage_taken += hit_total;
                            if cur_ls > 0.0 {
                                cur_enemy_hp = eff_max_hp.min(cur_enemy_hp + hit_total * cur_ls);
                            }
                        }
                    }
                }
            }

            if enemy_attacked && can_reflect_now(cur_hero_def) {
                let ref_dmg = cur_hero_def * hero.reflect_def_true_ratio * enemy_dmg_taken_mult;
                let absorbed = enemy_shield.min(ref_dmg);
                enemy_shield -= absorbed;
                cur_enemy_hp -= ref_dmg - absorbed;
                if cur_enemy_hp <= 1e-9 {
                    let net = (hero_damage_taken - eff_hero_shield).max(0.0);
                    return Some(godot_snappedi_i64(net));
                }
            }

            if !max_turns_checked && check_steady_exit!(turns, false) {
                return None;
            }
        }
    }

    None
}

/// Mirror Python `compute_q_blood_slash_values(hero, enemy, enemy_phys_res=...)` verbatim.
pub fn compute_q_blood_slash_values(
    hero: &UniversalHeroSpec,
    hero_hp: i32,
    hero_max_hp: i32,
    enemy: &UniversalEnemySpec,
) -> (i32, i32) {
    let weiya = if hero.weiya_hp_threshold == 0.50 {
        (hero_hp as i64) * 2 > (hero_max_hp as i64)
    } else {
        (hero_hp as f64) > (hero_max_hp as f64) * hero.weiya_hp_threshold
    };

    let (mut raw_dmg, heal) = if weiya {
        (
            1.65 * (hero.atk as f64) + 0.005 * (hero_max_hp as f64),
            (0.75 * (hero.atk as f64) * hero.skill_heal_mult).floor() as i32,
        )
    } else {
        (
            1.25 * (hero.atk as f64),
            ((1.50 * (hero.atk as f64) + 0.0125 * (hero_max_hp as f64)) * hero.skill_heal_mult)
                .floor() as i32,
        )
    };

    if enemy.has_immune_map_dmg || enemy.has_undying {
        return (0, heal);
    }

    if enemy.has_shield_block {
        raw_dmg = (raw_dmg - (enemy.sb_flat + (enemy.defense as f64) * enemy.sb_def_ratio)).max(0.0);
    }

    if enemy.has_holy_block {
        raw_dmg = (raw_dmg - (enemy.hb_flat + (enemy.defense as f64) * enemy.hb_def_ratio)).max(0.0);
    }

    let eff_e_phys_res = enemy.phys_res.min((enemy.phys_res - hero.phys_pen).max(0.0));
    raw_dmg = (raw_dmg
        * hero.phys_dmg_mult
        * hero.skill_dmg_mult
        * (1.0 - eff_e_phys_res).max(0.0))
    .max(0.0);

    if enemy.has_kuxiu {
        raw_dmg *= 1.0 + enemy.kuxiu_ratio;
    }

    ((raw_dmg.floor() as i32).max(0), heal)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_cradle_delegation_and_allied_filtering() {
        let hero = UniversalHeroSpec {
            atk: 25,
            def: 18,
            shield: 25,
            speed: 10,
            ..UniversalHeroSpec::default()
        };
        let mut skills = HashMap::new();
        skills.insert("迅翼追击".to_string(), "20%".to_string());
        let enemy = UniversalEnemySpec::from_raw(
            100,
            30,
            10,
            12,
            0,
            0.0,
            0.0,
            &["迅翼追击".to_string()],
            &skills,
        );
        let loss = simulate_universal_battle(&hero, &enemy, &UniversalBattleContext::default());
        assert!(loss.is_some());

        // Allied unit -> None
        let mut ally_skills = HashMap::new();
        ally_skills.insert("军团协同".to_string(), "10%".to_string());
        let ally = UniversalEnemySpec::from_raw(
            500,
            100,
            50,
            10,
            0,
            0.0,
            0.0,
            &["军团协同".to_string()],
            &ally_skills,
        );
        assert!(ally.is_allied);
        assert_eq!(
            simulate_universal_battle(&hero, &ally, &UniversalBattleContext::default()),
            None
        );
    }

    #[test]
    fn test_negative_resistance_undying_and_mirror_shield() {
        // Negative phys_res (-25%) amplifies hero damage
        let hero = UniversalHeroSpec {
            atk: 20,
            def: 10,
            shield: 0,
            speed: 10,
            phys_pen: 0.10,
            ..UniversalHeroSpec::default()
        };
        let e_neg = UniversalEnemySpec::from_raw(
            100,
            15,
            10,
            10,
            0,
            -0.25,
            0.0,
            &[],
            &HashMap::new(),
        );
        // Hero deals (20-10)*(1 - (-0.25)) = 12.5 -> 8 hits -> 7 enemy attacks * 5 = 35
        assert_eq!(
            simulate_universal_battle(&hero, &e_neg, &UniversalBattleContext::default()),
            Some(35)
        );

        // 不灭之躯 clamps hero damage to 1 and disables 神月镜盾 reflect
        let mut undying_skills = HashMap::new();
        undying_skills.insert("不灭之躯".to_string(), "".to_string());
        let e_undying = UniversalEnemySpec::from_raw(
            3,
            20,
            5,
            10,
            0,
            0.0,
            0.0,
            &["不灭之躯".to_string()],
            &undying_skills,
        );
        let hero_ref = UniversalHeroSpec {
            atk: 500,
            def: 10,
            shield: 0,
            speed: 10,
            reflect_def_true_ratio: 0.50,
            immune_normal_hits: 1,
            ..UniversalHeroSpec::default()
        };
        // 3 hits needed; 2 enemy attacks; 1st immune (0 dmg, no reflect due to undying), 2nd deals 10
        assert_eq!(
            simulate_universal_battle(&hero_ref, &e_undying, &UniversalBattleContext::default()),
            Some(10)
        );

        // 神月镜盾 reflects on immune normal attack when NOT 不灭之躯
        let e_normal =
            UniversalEnemySpec::from_raw(10, 20, 1000, 10, 0, 0.0, 0.0, &[], &HashMap::new());
        let hero_mirror = UniversalHeroSpec {
            atk: 10,
            def: 100,
            shield: 0,
            speed: 10,
            reflect_def_true_ratio: 0.10, // reflects 10 true dmg!
            immune_normal_hits: 1,
            ..UniversalHeroSpec::default()
        };
        // Hero deals 0 melee dmg, enemy's 1st attack is immune but triggers 10 reflect -> kills enemy with 0 HP loss!
        assert_eq!(
            simulate_universal_battle(&hero_mirror, &e_normal, &UniversalBattleContext::default()),
            Some(0)
        );
    }

    #[test]
    fn test_lifesteal_stalemate_and_blood_pool() {
        let mut ls_skills = HashMap::new();
        ls_skills.insert("嗜血".to_string(), "100%".to_string());
        let e_ls = UniversalEnemySpec::from_raw(
            500,
            100,
            10,
            10,
            0,
            0.0,
            0.0,
            &["嗜血".to_string()],
            &ls_skills,
        );
        let hero = UniversalHeroSpec {
            atk: 20,
            def: 0,
            shield: 0,
            speed: 10,
            ..UniversalHeroSpec::default()
        };
        // Hero deals 10/turn, enemy heals 100/turn -> O(1) stalemate -> None
        assert_eq!(
            simulate_universal_battle(&hero, &e_ls, &UniversalBattleContext::default()),
            None
        );

        // Blood pool overflow & C2 fill_ratio=0.49 & overheal preservation
        let (hp1, pool1) = apply_heal_with_blood_pool(1, 3000, 0, 2000, true, 0.49);
        assert_eq!(hp1, 1470); // int(3000 * 0.49)
        assert_eq!(pool1, 531);

        let (hp2, pool2) = apply_heal_with_blood_pool(11742, 11400, 100, 500, true, 1.0);
        assert_eq!(hp2, 11742); // overheal preserved!
        assert_eq!(pool2, 600);

        let (hp3, pool3, wd) = withdraw_blood_pool(1000, 3000, 800, 0.49);
        assert_eq!(hp3, 1470);
        assert_eq!(wd, 470);
        assert_eq!(pool3, 330);

        // BP door legality: Lv1-4 never, Lv5-6 Yellow=1BP, Lv7-8 Blue=3BP
        assert_eq!(can_open_door_with_bp(1, 1, 1, 3), (false, 0));
        assert_eq!(can_open_door_with_bp(4, 1, 1, 5), (false, 0));
        assert_eq!(can_open_door_with_bp(5, 1, 2, 3), (true, 2));
        assert_eq!(can_open_door_with_bp(6, 2, 1, 6), (false, 0));
        assert_eq!(can_open_door_with_bp(7, 2, 1, 3), (true, 3));
        assert_eq!(can_open_door_with_bp(8, 3, 1, 7), (false, 0));
    }

    #[test]
    fn test_mediocrity_evil_and_q_blood_slash() {
        let mut med_skills = HashMap::new();
        med_skills.insert("凡庸之恶".to_string(), "".to_string());
        let e_med = UniversalEnemySpec::from_raw(
            100,
            20,
            5,
            10,
            0,
            0.0,
            0.0,
            &["凡庸之恶".to_string()],
            &med_skills,
        );
        let hero_no_awake = UniversalHeroSpec {
            atk: 50,
            def: 10,
            shield: 0,
            speed: 10,
            has_mastered_awakening: false,
            ..UniversalHeroSpec::default()
        };
        assert_eq!(
            simulate_universal_battle(&hero_no_awake, &e_med, &UniversalBattleContext::default()),
            None
        );
        let hero_awake = UniversalHeroSpec {
            has_mastered_awakening: true,
            ..hero_no_awake
        };
        assert!(simulate_universal_battle(
            &hero_awake,
            &e_med,
            &UniversalBattleContext::default()
        )
        .is_some());

        // Q blood slash: weiya vs non-weiya & kuxiu
        let mut kx = HashMap::new();
        kx.insert("枯朽腐骨".to_string(), "25%".to_string());
        let e_kx = UniversalEnemySpec::from_raw(
            200,
            20,
            10,
            5,
            0,
            0.0,
            0.0,
            &["枯朽腐骨".to_string()],
            &kx,
        );
        let hero_q = UniversalHeroSpec {
            atk: 20,
            ..UniversalHeroSpec::default()
        };
        let (dmg_w, heal_w) = compute_q_blood_slash_values(&hero_q, 600, 1000, &e_kx);
        // weiya: raw = 1.65*20 + 0.005*1000 = 38.0 -> *1.25 = 47.5 -> 47; heal = floor(0.75*20)=15
        assert_eq!((dmg_w, heal_w), (47, 15));
        let (dmg_nw, heal_nw) = compute_q_blood_slash_values(&hero_q, 400, 1000, &e_kx);
        // non-weiya: raw = 1.25*20 = 25.0 -> *1.25 = 31.25 -> 31; heal = floor(30+12.5)=42
        assert_eq!((dmg_nw, heal_nw), (31, 42));
    }

    #[test]
    fn test_soul_water_all_tiers_and_bp_boundaries() {
        // Exact codex/items.json:90-97 & universal_rules.py:_SOUL_WATER_BY_LEVEL parity
        assert_eq!(soul_water_params(0), (0, 0.0, 0));
        assert_eq!(soul_water_params(1), (3, 0.20, 0));
        assert_eq!(soul_water_params(2), (5, 0.20, 0));
        assert_eq!(soul_water_params(3), (6, 0.20, 2));
        assert_eq!(soul_water_params(4), (8, 0.20, 2));
        assert_eq!(soul_water_params(5), (9, 0.25, 2));
        assert_eq!(soul_water_params(6), (11, 0.25, 2));
        assert_eq!(soul_water_params(7), (13, 0.25, 2));
        assert_eq!(soul_water_params(8), (15, 0.30, 3));

        // Boundary cases: door_count <= 0, blood_point <= 0, insufficient BP -> (false, 0)
        assert_eq!(can_open_door_with_bp(8, 1, 0, 10), (false, 0));
        assert_eq!(can_open_door_with_bp(8, 1, -2, 10), (false, 0));
        assert_eq!(can_open_door_with_bp(8, 1, 1, 0), (false, 0));
        assert_eq!(can_open_door_with_bp(8, 2, 2, 5), (false, 0));
        assert_eq!(can_open_door_with_bp(8, 2, 2, 6), (true, 6));

        // OVERWORLD_HAZARD_SKILLS exact match (no 元素禁锢 or 魔能潮汐)
        assert!(!is_cradle_compatible_trait("元素禁锢"));
        assert!(!is_cradle_compatible_trait("魔能潮汐"));
        assert!(is_cradle_compatible_trait("奇点炸裂"));
    }

    #[test]
    fn test_i64_large_loss_no_i32_saturation() {
        // High-res synthetic fight where loss exceeds i32::MAX (9_999_999_999_710)
        let hero = UniversalHeroSpec {
            atk: 11,
            def: 0,
            shield: 0,
            speed: 10,
            ..UniversalHeroSpec::default()
        };
        let enemy = UniversalEnemySpec::from_raw(
            1_000_000,
            10,
            10,
            10,
            0,
            0.999999,
            0.0,
            &[],
            &HashMap::new(),
        );
        let loss = simulate_universal_battle(&hero, &enemy, &UniversalBattleContext::default())
            .expect("should finish via Cradle ATB closed form");
        assert!(loss > i32::MAX as i64);
        assert_eq!(loss, 9_999_999_999_710);
    }

    #[test]
    fn test_atb_extreme_overflow_saturates_to_i64_max() {
        let hero = UniversalHeroSpec {
            atk: 11,
            def: 0,
            shield: 0,
            speed: 1,
            ..UniversalHeroSpec::default()
        };
        // Repro 1: negative i128->i64 wraparound previously yielded 0
        let e1 = UniversalEnemySpec::from_raw(
            1_000_000_000,
            100,
            10,
            10,
            0,
            1.0 - 1e-9,
            0.0,
            &[],
            &HashMap::new(),
        );
        assert_eq!(
            simulate_universal_battle(&hero, &e1, &UniversalBattleContext::default()),
            Some(i64::MAX)
        );

        // Repro 2: hits_needed >= i64::MAX * 2 previously wrapped to -2 -> 0
        let e2 = UniversalEnemySpec::from_raw(
            2_000_000_000,
            100,
            10,
            2,
            0,
            1.0 - 1e-10,
            0.0,
            &[],
            &HashMap::new(),
        );
        assert_eq!(
            simulate_universal_battle(&hero, &e2, &UniversalBattleContext::default()),
            Some(i64::MAX)
        );

        // Repro 4: positive wraparound previously under-reported as 553256463647161856
        let e4 = UniversalEnemySpec::from_raw(
            1_000_000_000,
            1,
            10,
            19,
            0,
            1.0 - 1e-9,
            0.0,
            &[],
            &HashMap::new(),
        );
        assert_eq!(
            simulate_universal_battle(&hero, &e4, &UniversalBattleContext::default()),
            Some(i64::MAX)
        );

        // Direct clamp check on both branches of compute_atb_enemy_attacks_i64
        assert_eq!(compute_atb_enemy_attacks_i64(i64::MAX, 1, 2), i64::MAX);
        assert_eq!(compute_atb_enemy_attacks_i64(1_000_000_000_000_000_000, 1, 19), i64::MAX);
        assert_eq!(godot_snappedi_i64(1e30), i64::MAX);
        assert_eq!(godot_snappedi_i64(f64::INFINITY), i64::MAX);
    }

    #[test]
    fn test_weiya_large_hp_no_i32_overflow_and_bp_checked_mul() {
        // Challenger 1 MEDIUM-2 repro: hero_hp=1.5e9, max_hp=2.0e9 (75% > 50% -> weiya active!)
        let hero = UniversalHeroSpec {
            atk: 100,
            def: 0,
            shield: 0,
            speed: 10,
            weiya_hp_threshold: 0.50,
            ..UniversalHeroSpec::default()
        };
        let enemy = UniversalEnemySpec::from_raw(1000, 10, 0, 10, 0, 0.0, 0.0, &[], &HashMap::new());
        let (qdmg, qheal) = compute_q_blood_slash_values(&hero, 1_500_000_000, 2_000_000_000, &enemy);
        assert_eq!((qdmg, qheal), (10_000_165, 75));

        // Defense-in-depth: checked_mul rejects i32 overflow on door_count * unit_cost
        assert_eq!(can_open_door_with_bp(8, 2, i32::MAX, i32::MAX), (false, 0));
    }
}

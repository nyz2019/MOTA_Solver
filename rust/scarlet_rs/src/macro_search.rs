//! Pure-Rust multi-word BitSet + Rayon parallel beam & Pareto macro solver
//! for Chronicle of Scarlet Challenge Mode (C1–C6, 700–2,139+ events).
//!
//! Strictly additive and non-overwriting: does NOT modify legacy C1 v4 `model.rs`,
//! `combat.rs`, or `search.rs`. All combat transitions delegate directly to
//! `crate::universal_combat` for 100.0% parity with `scarlet/universal_rules.py`.

use std::cmp::Ordering;
use std::sync::atomic::{AtomicU64, Ordering as AtomicOrdering};
use std::time::Instant;

use rayon::prelude::*;
use rustc_hash::{FxHashMap, FxHashSet};

use crate::universal_combat::{
    apply_heal_with_blood_pool, can_open_door_with_bp, compute_crystal_res_hp,
    compute_effective_enemy_max_hp, compute_q_blood_slash_values, simulate_universal_battle,
    soul_water_params, withdraw_blood_pool, UniversalBattleContext, UniversalEnemySpec,
    UniversalHeroSpec,
};

/// 20 * 64 = 1,280 blocker bits (max observed in C1–C6 is 1,144 in C6_Juggernaut).
pub const BLOCKER_WORDS: usize = 20;
/// 40 * 64 = 2,560 event bits (max observed in C1–C6 is 2,139 in C6_Juggernaut).
pub const EVENT_WORDS: usize = 40;
/// 4 * 64 = 256 pure ability-door bits (max observed in C1–C6 is 9 on C1_Relic).
pub const ABILITY_WORDS: usize = 4;

pub const MAX_BLOCKERS: usize = BLOCKER_WORDS * 64;
pub const MAX_EVENTS: usize = EVENT_WORDS * 64;
pub const MAX_ABILITY_DOORS: usize = ABILITY_WORDS * 64;

/// Stack-allocated, `Copy`, zero-heap multi-word bitset for >128-event campaigns.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub struct FixedBitSet<const N: usize> {
    pub words: [u64; N],
}

impl<const N: usize> Default for FixedBitSet<N> {
    fn default() -> Self {
        Self { words: [0u64; N] }
    }
}

impl<const N: usize> FixedBitSet<N> {
    #[inline]
    pub const fn new() -> Self {
        Self { words: [0u64; N] }
    }

    #[inline]
    pub fn get(&self, idx: usize) -> bool {
        let w = idx >> 6;
        if w >= N {
            return false;
        }
        (self.words[w] & (1u64 << (idx & 63))) != 0
    }

    #[inline]
    pub fn set(&mut self, idx: usize) {
        let w = idx >> 6;
        if w < N {
            self.words[w] |= 1u64 << (idx & 63);
        }
    }

    #[inline]
    pub fn clear(&mut self, idx: usize) {
        let w = idx >> 6;
        if w < N {
            self.words[w] &= !(1u64 << (idx & 63));
        }
    }

    #[inline]
    pub fn count_ones(&self) -> u32 {
        let mut s = 0u32;
        for &w in &self.words {
            s += w.count_ones();
        }
        s
    }

    #[inline]
    pub fn is_empty(&self) -> bool {
        self.words.iter().all(|&w| w == 0)
    }

    #[inline]
    pub fn union_with(&mut self, other: &Self) {
        for i in 0..N {
            self.words[i] |= other.words[i];
        }
    }

    #[inline]
    pub fn intersects(&self, other: &Self) -> bool {
        for i in 0..N {
            if (self.words[i] & other.words[i]) != 0 {
                return true;
            }
        }
        false
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ConsumableType {
    Hp,
    Mp,
    HpMax,
    MpMax,
    Atk,
    Def,
    Mdef,
    Spd,
    All,
    Gold,
    Other,
}

impl ConsumableType {
    pub fn from_str_code(s: &str) -> Self {
        match s {
            "HP" => Self::Hp,
            "MP" => Self::Mp,
            "HPMAX" => Self::HpMax,
            "MPMAX" => Self::MpMax,
            "ATK" => Self::Atk,
            "DEF" => Self::Def,
            "MDEF" => Self::Mdef,
            "SPD" => Self::Spd,
            "ALL" => Self::All,
            "GOLD" => Self::Gold,
            _ => Self::Other,
        }
    }
}

#[derive(Clone, Debug)]
pub struct MacroConfig {
    pub beam_width: usize,
    pub max_steps: usize,
    pub time_budget_ms: u64,
    pub use_pareto: bool,
    pub blood_pool_fill_ratio: f64,
    pub enable_q_skill: bool,
    pub enable_ability_door_pruning: bool,
    pub max_branch_battles: usize,
    pub max_branch_doors: usize,
}

impl Default for MacroConfig {
    fn default() -> Self {
        Self {
            beam_width: 256,
            max_steps: 1200,
            time_budget_ms: 10_000,
            use_pareto: true,
            blood_pool_fill_ratio: 1.0,
            enable_q_skill: true,
            enable_ability_door_pruning: true,
            max_branch_battles: 10,
            max_branch_doors: 8,
        }
    }
}

#[derive(Clone, Copy, Debug, Default)]
pub struct MacroLevelCaps {
    pub atk_max: i32,
    pub def_max: i32,
    pub mdef_max: i32,
    pub spd_max: i32,
    pub max_hp_max: i32,
    /// `[atk, def, mdef, spd, max_hp]` equip flat bonuses (for `apply_ability_seed` parity)
    pub equip_flat: [i32; 5],
    /// `[atk_pct, def_pct, mdef_pct, spd_pct, max_hp_pct]` equip pcts
    pub equip_pct: [f64; 5],
}

#[derive(Clone, Debug)]
pub struct MacroInitialHero {
    pub level: i32,
    pub hp: i32,
    pub max_hp: i32,
    pub hp_pool: i32,
    pub has_blood_pool: bool,
    pub mp: i32,
    pub max_mp: i32,
    pub blood_point: i32,
    pub soul_water_level: i32,
    pub soul_solvent_count: i32,
    pub mana_core_refills: i32,
    pub hp_get_mult: f64,
    pub atk: i32,
    pub def: i32,
    pub mdef: i32,
    pub spd: i32,
    pub base_atk: i32,
    pub base_def: i32,
    pub base_mdef: i32,
    pub base_spd: i32,
    pub base_max_hp: i32,
    pub keys: [i32; 4],
    pub gold: i32,
    pub exp: i32,
    pub has_blood_slash: bool,
    pub enemy_atk_debuff_ratio: f64,
    pub is_fuchou_branch: bool,
    pub level_caps: MacroLevelCaps,
    pub combat_spec: UniversalHeroSpec,
}

#[derive(Clone, Debug)]
pub struct MacroKeyExchangeRule {
    pub give_key_id: i32,
    pub give_count: i32,
    pub recv_key_id: i32,
    pub recv_count: i32,
    pub recv_gold: i32,
    pub repeatable: bool,
}

#[derive(Clone, Debug, Default)]
pub struct MacroKeyExchangePolicy {
    pub allows_arbitrary_exchange: bool,
    pub npc_nodes: Vec<u32>,
    pub rules: Vec<MacroKeyExchangeRule>,
}

#[derive(Clone, Debug)]
pub struct MacroCompNode {
    pub room_idx: u16,
    pub adj_blockers: Vec<u16>,
    pub free_events: Vec<u16>,
    pub static_teleports: Vec<u32>,
    pub dynamic_teleports: Vec<(u16, u32)>,
    pub heuristic_value: f64,
}

#[derive(Clone, Debug)]
pub struct MacroBlockerTopo {
    pub room_idx: u16,
    pub adj_comps: Vec<u32>,
    pub adj_blockers: Vec<u16>,
    pub free_events: Vec<u16>,
    pub static_teleports: Vec<u32>,
    pub dynamic_teleports: Vec<(u16, u32)>,
}

#[derive(Clone, Debug)]
pub struct MacroMonster {
    pub eid: u16,
    pub room_idx: u16,
    pub pos: (i32, i32),
    pub name: String,
    pub exp: i32,
    pub gold: i32,
    pub is_exp_monster: bool,
    pub is_boss: bool,
    pub is_remnant: bool,
    pub is_ice: bool,
    pub is_construct: bool,
    pub is_water: bool,
    pub is_commander: bool,
    pub aura_key_id: u16,
    pub aura_max_hp_bonus: f64,
    pub aura_atk_bonus: f64,
    pub enemy: UniversalEnemySpec,
}

#[derive(Clone, Debug)]
pub struct MacroDoor {
    pub eid: u16,
    pub room_idx: u16,
    pub pos: (i32, i32),
    pub door_id: String,
    pub key_item_id: i32,
    pub key_cost: i32,
    pub cost_item: bool,
    pub is_pure_ability_door: bool,
    pub ability_door_bit: i16,
    pub is_progression_door: bool,
    pub is_key_pocket_door: bool,
    pub is_symmetric_entry: bool,
}

#[derive(Clone, Debug)]
pub struct MacroItem {
    pub eid: u16,
    pub room_idx: u16,
    pub pos: (i32, i32),
    pub item_id: i32,
    pub count: i32,
    pub is_ability_seed: bool,
}

#[derive(Clone, Debug)]
pub struct MacroConsumable {
    pub eid: u16,
    pub room_idx: u16,
    pub pos: (i32, i32),
    pub ctype: ConsumableType,
    pub value: i32,
}

#[derive(Clone, Debug)]
pub struct MacroRoomInfo {
    pub room_idx: u16,
    pub room_id: String,
    pub monster_eids: Vec<u16>,
    pub gem_cons_eids: Vec<u16>,
    pub allied_atk_bonus: f64,
    pub initial_remnant_kills: i32,
    pub has_crystal_res_monster: bool,
}

#[derive(Clone, Debug)]
pub struct Phase3BossRule {
    pub boss_eid: u16,
    pub mob_eids: Vec<u16>,
}

#[derive(Clone, Debug)]
pub struct MacroWorld {
    pub map_id: String,
    pub start_node: u32,
    pub num_comps: usize,
    pub num_monsters: usize,
    pub num_doors: usize,
    pub num_events: usize,
    pub exp_monsters_total: usize,
    pub seeds_total: usize,
    pub required_boss_eids: Vec<u16>,
    pub phase3_boss_rules: Vec<Phase3BossRule>,
    pub comps: Vec<MacroCompNode>,
    pub blocker_topo: Vec<MacroBlockerTopo>,
    pub rooms: Vec<MacroRoomInfo>,
    /// Monsters occupy eids `0..num_monsters`
    pub monsters: Vec<MacroMonster>,
    /// Doors occupy eids `num_monsters..num_monsters+num_doors`
    pub doors: Vec<MacroDoor>,
    /// Non-blockers (`num_blockers..num_events`) mapped by `eid - num_blockers`
    pub non_blockers: Vec<NonBlockerEvent>,
    pub initial_hero: MacroInitialHero,
    pub key_exchange: MacroKeyExchangePolicy,
    pub config: MacroConfig,
}

#[derive(Clone, Debug)]
pub enum NonBlockerEvent {
    Item(MacroItem),
    Consumable(MacroConsumable),
}

impl MacroWorld {
    #[inline]
    pub fn num_blockers(&self) -> usize {
        self.num_monsters + self.num_doors
    }

    pub fn validate(&self) -> Result<(), String> {
        if !self.config.blood_pool_fill_ratio.is_finite() {
            return Err(format!(
                "config.blood_pool_fill_ratio must be finite, got {}",
                self.config.blood_pool_fill_ratio
            ));
        }
        if self.initial_hero.hp <= 0 {
            return Err(format!(
                "initial_hero.hp must be > 0, got {}",
                self.initial_hero.hp
            ));
        }
        if self.initial_hero.max_hp <= 0 {
            return Err(format!(
                "initial_hero.max_hp must be > 0, got {}",
                self.initial_hero.max_hp
            ));
        }
        if self.initial_hero.hp_pool < 0 {
            return Err(format!(
                "initial_hero.hp_pool cannot be negative ({})",
                self.initial_hero.hp_pool
            ));
        }
        if self.initial_hero.mp < 0 {
            return Err(format!(
                "initial_hero.mp cannot be negative ({})",
                self.initial_hero.mp
            ));
        }
        if self.initial_hero.max_mp < 0 {
            return Err(format!(
                "initial_hero.max_mp cannot be negative ({})",
                self.initial_hero.max_mp
            ));
        }
        if self.initial_hero.blood_point < 0 {
            return Err(format!(
                "initial_hero.blood_point cannot be negative ({})",
                self.initial_hero.blood_point
            ));
        }
        if self.initial_hero.soul_solvent_count < 0 {
            return Err(format!(
                "initial_hero.soul_solvent_count cannot be negative ({})",
                self.initial_hero.soul_solvent_count
            ));
        }
        if self.initial_hero.mana_core_refills < 0 {
            return Err(format!(
                "initial_hero.mana_core_refills cannot be negative ({})",
                self.initial_hero.mana_core_refills
            ));
        }
        if !self.initial_hero.hp_get_mult.is_finite() || self.initial_hero.hp_get_mult < 0.0 {
            return Err(format!(
                "initial_hero.hp_get_mult must be finite and >= 0, got {}",
                self.initial_hero.hp_get_mult
            ));
        }
        if !self.initial_hero.enemy_atk_debuff_ratio.is_finite() {
            return Err(format!(
                "initial_hero.enemy_atk_debuff_ratio must be finite, got {}",
                self.initial_hero.enemy_atk_debuff_ratio
            ));
        }
        if let Some((slot, &cnt)) = self
            .initial_hero
            .keys
            .iter()
            .enumerate()
            .find(|(_, &k)| k < 0)
        {
            return Err(format!(
                "initial_hero.keys[{slot}] cannot be negative ({cnt})"
            ));
        }
        let nc = self.num_comps;
        let nb = self.num_blockers();
        let total_nodes = nc + nb;
        if nb > MAX_BLOCKERS {
            return Err(format!(
                "MacroWorld blocker count {} exceeds MAX_BLOCKERS {}",
                nb, MAX_BLOCKERS
            ));
        }
        if self.num_events > MAX_EVENTS {
            return Err(format!(
                "MacroWorld event count {} exceeds MAX_EVENTS {}",
                self.num_events, MAX_EVENTS
            ));
        }
        if self.comps.len() != nc {
            return Err("comps length mismatch".to_string());
        }
        if self.monsters.len() != self.num_monsters {
            return Err("monsters length mismatch".to_string());
        }
        if self.doors.len() != self.num_doors {
            return Err("doors length mismatch".to_string());
        }
        if self.blocker_topo.len() != nb {
            return Err("blocker_topo length mismatch".to_string());
        }
        if self.non_blockers.len() + nb != self.num_events {
            return Err("non_blockers length mismatch".to_string());
        }
        if total_nodes > 0 && (self.start_node as usize) >= total_nodes {
            return Err(format!(
                "start_node {} out of bounds (total_nodes={})",
                self.start_node, total_nodes
            ));
        }
        if self.rooms.is_empty() && (nc > 0 || nb > 0 || !self.non_blockers.is_empty()) {
            return Err("rooms cannot be empty when graph nodes exist".to_string());
        }
        let nrooms = self.rooms.len();

        for (di, d) in self.doors.iter().enumerate() {
            if (d.eid as usize) != self.num_monsters + di {
                return Err(format!(
                    "door[{di}].eid {} does not match expected {}",
                    d.eid,
                    self.num_monsters + di
                ));
            }
            if (d.room_idx as usize) >= nrooms {
                return Err(format!("door[{di}].room_idx {} out of bounds ({nrooms})", d.room_idx));
            }
            if d.key_cost < 0 {
                return Err(format!("door[{di}].key_cost {} cannot be negative", d.key_cost));
            }
            if !(0..=4).contains(&d.key_item_id) {
                return Err(format!(
                    "door[{di}].key_item_id {} out of range (0..=4)",
                    d.key_item_id
                ));
            }
            if d.ability_door_bit < -1 || d.ability_door_bit >= MAX_ABILITY_DOORS as i16 {
                return Err(format!(
                    "door[{di}].ability_door_bit {} out of bounds (MAX_ABILITY_DOORS={})",
                    d.ability_door_bit, MAX_ABILITY_DOORS
                ));
            }
        }
        for (mi, m) in self.monsters.iter().enumerate() {
            if (m.room_idx as usize) >= nrooms {
                return Err(format!("monster[{mi}].room_idx {} out of bounds ({nrooms})", m.room_idx));
            }
            if (m.eid as usize) != mi {
                return Err(format!("monster[{mi}].eid {} does not match index", m.eid));
            }
        }
        for (ni, ev) in self.non_blockers.iter().enumerate() {
            let (eid, r) = match ev {
                NonBlockerEvent::Item(it) => {
                    if it.count < 0 {
                        return Err(format!(
                            "non_blocker[{ni}] item count {} cannot be negative",
                            it.count
                        ));
                    }
                    (it.eid as usize, it.room_idx as usize)
                }
                NonBlockerEvent::Consumable(c) => {
                    if c.value < 0 {
                        return Err(format!(
                            "non_blocker[{ni}] consumable value {} cannot be negative",
                            c.value
                        ));
                    }
                    (c.eid as usize, c.room_idx as usize)
                }
            };
            if eid != nb + ni {
                return Err(format!(
                    "non_blocker[{ni}].eid {eid} does not match expected {}",
                    nb + ni
                ));
            }
            if r >= nrooms {
                return Err(format!("non_blocker[{ni}].room_idx {r} out of bounds ({nrooms})"));
            }
        }
        for (ci, c) in self.comps.iter().enumerate() {
            if (c.room_idx as usize) >= nrooms {
                return Err(format!("comps[{ci}].room_idx {} out of bounds ({nrooms})", c.room_idx));
            }
            for &beid in &c.adj_blockers {
                if (beid as usize) >= nb {
                    return Err(format!("comps[{ci}].adj_blockers {beid} out of bounds ({nb})"));
                }
            }
            for &fe in &c.free_events {
                if (fe as usize) < nb || (fe as usize) >= self.num_events {
                    return Err(format!(
                        "comps[{ci}].free_events {fe} out of bounds ({nb}..{})",
                        self.num_events
                    ));
                }
            }
            for &dst in &c.static_teleports {
                if (dst as usize) >= total_nodes {
                    return Err(format!(
                        "comps[{ci}].static_teleports {dst} out of bounds ({total_nodes})"
                    ));
                }
            }
            for &(req, dst) in &c.dynamic_teleports {
                if (req as usize) >= nb || (dst as usize) >= total_nodes {
                    return Err(format!(
                        "comps[{ci}].dynamic_teleports ({req}, {dst}) out of bounds (nb={nb}, total_nodes={total_nodes})"
                    ));
                }
            }
        }
        for (bi, bt) in self.blocker_topo.iter().enumerate() {
            if (bt.room_idx as usize) >= nrooms {
                return Err(format!(
                    "blocker_topo[{bi}].room_idx {} out of bounds ({nrooms})",
                    bt.room_idx
                ));
            }
            for &cid in &bt.adj_comps {
                if (cid as usize) >= nc {
                    return Err(format!("blocker_topo[{bi}].adj_comps {cid} out of bounds ({nc})"));
                }
            }
            for &nb_id in &bt.adj_blockers {
                if (nb_id as usize) >= nb {
                    return Err(format!(
                        "blocker_topo[{bi}].adj_blockers {nb_id} out of bounds ({nb})"
                    ));
                }
            }
            for &fe in &bt.free_events {
                if (fe as usize) < nb || (fe as usize) >= self.num_events {
                    return Err(format!(
                        "blocker_topo[{bi}].free_events {fe} out of bounds ({nb}..{})",
                        self.num_events
                    ));
                }
            }
            for &dst in &bt.static_teleports {
                if (dst as usize) >= total_nodes {
                    return Err(format!(
                        "blocker_topo[{bi}].static_teleports {dst} out of bounds ({total_nodes})"
                    ));
                }
            }
            for &(req, dst) in &bt.dynamic_teleports {
                if (req as usize) >= nb || (dst as usize) >= total_nodes {
                    return Err(format!(
                        "blocker_topo[{bi}].dynamic_teleports ({req}, {dst}) out of bounds (nb={nb}, total_nodes={total_nodes})"
                    ));
                }
            }
        }
        for (ri, r) in self.rooms.iter().enumerate() {
            for &meid in &r.monster_eids {
                if (meid as usize) >= self.num_monsters {
                    return Err(format!(
                        "rooms[{ri}].monster_eids {meid} out of bounds ({})",
                        self.num_monsters
                    ));
                }
            }
            for &ceid in &r.gem_cons_eids {
                if (ceid as usize) < nb || (ceid as usize) >= self.num_events {
                    return Err(format!(
                        "rooms[{ri}].gem_cons_eids {ceid} out of bounds ({nb}..{})",
                        self.num_events
                    ));
                }
            }
        }
        for &beid in &self.required_boss_eids {
            if (beid as usize) >= self.num_monsters {
                return Err(format!(
                    "required_boss_eids {beid} out of bounds ({})",
                    self.num_monsters
                ));
            }
        }
        for (pi, rule) in self.phase3_boss_rules.iter().enumerate() {
            if (rule.boss_eid as usize) >= self.num_monsters {
                return Err(format!(
                    "phase3_boss_rules[{pi}].boss_eid {} out of bounds ({})",
                    rule.boss_eid, self.num_monsters
                ));
            }
            for &mid in &rule.mob_eids {
                if (mid as usize) >= self.num_monsters {
                    return Err(format!(
                        "phase3_boss_rules[{pi}].mob_eids {mid} out of bounds ({})",
                        self.num_monsters
                    ));
                }
            }
        }
        for &nid in &self.key_exchange.npc_nodes {
            if (nid as usize) >= total_nodes {
                return Err(format!(
                    "key_exchange.npc_nodes {nid} out of bounds ({total_nodes})"
                ));
            }
        }
        for (ri, rule) in self.key_exchange.rules.iter().enumerate() {
            if rule.give_key_id < 1 || rule.give_key_id > 4 || rule.give_count <= 0 {
                return Err(format!(
                    "key_exchange.rules[{ri}] invalid give ({} x {})",
                    rule.give_key_id, rule.give_count
                ));
            }
            if rule.recv_key_id < 0 || rule.recv_key_id > 4 || rule.recv_count < 0 {
                return Err(format!(
                    "key_exchange.rules[{ri}] invalid recv ({} x {})",
                    rule.recv_key_id, rule.recv_count
                ));
            }
        }
        Ok(())
    }

    #[inline]
    pub fn door_by_eid(&self, eid: u16) -> &MacroDoor {
        &self.doors[eid as usize - self.num_monsters]
    }

    #[inline]
    pub fn non_blocker_by_eid(&self, eid: u16) -> &NonBlockerEvent {
        &self.non_blockers[eid as usize - self.num_blockers()]
    }

    /// Score uncollected free events in a slice; returns `(value, has_non_hp_progression)`.
    #[inline]
    fn score_uncollected_events(
        &self,
        eids: &[u16],
        done: &FixedBitSet<EVENT_WORDS>,
    ) -> (f64, bool) {
        let mut hval = 0.0;
        let mut has_non_hp = false;
        for &feid in eids {
            if done.get(feid as usize) {
                continue;
            }
            match self.non_blocker_by_eid(feid) {
                NonBlockerEvent::Item(it) => {
                    has_non_hp = true;
                    if it.is_ability_seed {
                        hval += 65.0 * (it.count as f64);
                    } else {
                        match it.item_id {
                            1 => hval += 14.0 * (it.count as f64),
                            2 => hval += 30.0 * (it.count as f64),
                            3 => hval += 48.0 * (it.count as f64),
                            4 => hval += 40.0 * (it.count as f64),
                            98 => hval += 55.0 * (it.count as f64),
                            _ => {}
                        }
                    }
                }
                NonBlockerEvent::Consumable(c) => match c.ctype {
                    ConsumableType::Atk => {
                        has_non_hp = true;
                        hval += 12.0 * (c.value as f64);
                    }
                    ConsumableType::Def => {
                        has_non_hp = true;
                        hval += 10.0 * (c.value as f64);
                    }
                    ConsumableType::Mdef => {
                        has_non_hp = true;
                        hval += 3.5 * (c.value as f64);
                    }
                    ConsumableType::Spd => {
                        has_non_hp = true;
                        hval += 6.0 * (c.value as f64);
                    }
                    ConsumableType::All => {
                        has_non_hp = true;
                        hval += 30.0 * (c.value as f64);
                    }
                    ConsumableType::HpMax => {
                        has_non_hp = true;
                        hval += 0.02 * (c.value as f64);
                    }
                    ConsumableType::Hp => {
                        hval += 0.008 * (c.value as f64);
                    }
                    ConsumableType::Mp => {
                        has_non_hp = true;
                        hval += 5.0 * (c.value as f64);
                    }
                    ConsumableType::MpMax => {
                        has_non_hp = true;
                        hval += 12.0 * (c.value as f64);
                    }
                    _ => {}
                },
            }
        }
        (hval, has_non_hp)
    }

    /// Visited-aware 2-hop unlock value of clearing a frontier blocker:
    /// ONLY scores unvisited components, uncollected events, unvisited teleports, and unreached blockers!
    #[inline]
    pub fn blocker_unlock_value_live(
        &self,
        beid: u16,
        cleared: &FixedBitSet<BLOCKER_WORDS>,
        done: &FixedBitSet<EVENT_WORDS>,
        visited: &[bool],
    ) -> f64 {
        let nc = self.num_comps;
        let topo = &self.blocker_topo[beid as usize];
        let (mut val, _) = self.score_uncollected_events(&topo.free_events, done);

        for &cid in &topo.adj_comps {
            if visited[cid as usize] {
                continue;
            }
            let c = &self.comps[cid as usize];
            let (cv, _) = self.score_uncollected_events(&c.free_events, done);
            val += cv;
            let has_unvis_tp = c
                .static_teleports
                .iter()
                .any(|&dst| !visited[dst as usize])
                || c.dynamic_teleports
                    .iter()
                    .any(|&(req, dst)| (req == beid || cleared.get(req as usize)) && !visited[dst as usize]);
            if has_unvis_tp {
                val += 90.0;
            }
            for &nb in &c.adj_blockers {
                if nb != beid && !cleared.get(nb as usize) {
                    let nb_topo = &self.blocker_topo[nb as usize];
                    for &cid2 in &nb_topo.adj_comps {
                        if cid2 != cid && !visited[cid2 as usize] {
                            let (cv2, _) =
                                self.score_uncollected_events(&self.comps[cid2 as usize].free_events, done);
                            val += cv2 * 0.28;
                            if self.comps[cid2 as usize]
                                .static_teleports
                                .iter()
                                .any(|&d| !visited[d as usize])
                            {
                                val += 35.0;
                            }
                        }
                    }
                }
            }
        }
        for &dst in &topo.static_teleports {
            if !visited[dst as usize] {
                if (dst as usize) < nc {
                    let (cv, _) =
                        self.score_uncollected_events(&self.comps[dst as usize].free_events, done);
                    val += cv + 110.0;
                } else {
                    val += 110.0;
                }
            }
        }
        for &(req, dst) in &topo.dynamic_teleports {
            if (req == beid || cleared.get(req as usize)) && !visited[dst as usize] {
                val += 120.0;
            }
        }
        for &nb in &topo.adj_blockers {
            if !cleared.get(nb as usize) && !visited[nc + nb as usize] {
                val += 6.0;
                let nb_topo = &self.blocker_topo[nb as usize];
                for &cid2 in &nb_topo.adj_comps {
                    if !visited[cid2 as usize] {
                        let (cv2, _) =
                            self.score_uncollected_events(&self.comps[cid2 as usize].free_events, done);
                        val += cv2 * 0.35;
                        if self.comps[cid2 as usize]
                            .static_teleports
                            .iter()
                            .any(|&d| !visited[d as usize])
                        {
                            val += 60.0;
                        }
                    }
                }
            }
        }
        val
    }

    /// True iff clearing `beid` unlocks any unvisited non-HP resource, teleport, unreached blocker,
    /// or is a phase-3 boss arena mob (used to preserve dead-end 0-loss mobs as MP batteries!).
    #[inline]
    pub fn blocker_unlocks_progress(
        &self,
        beid: u16,
        cleared: &FixedBitSet<BLOCKER_WORDS>,
        done: &FixedBitSet<EVENT_WORDS>,
        frontier: &FrontierData,
    ) -> bool {
        if self
            .phase3_boss_rules
            .iter()
            .any(|r| r.mob_eids.contains(&beid))
        {
            return true;
        }
        let topo = &self.blocker_topo[beid as usize];
        let (_, self_non_hp) = self.score_uncollected_events(&topo.free_events, done);
        if self_non_hp {
            return true;
        }
        if topo
            .static_teleports
            .iter()
            .any(|&dst| !frontier.visited[dst as usize])
        {
            return true;
        }
        if topo
            .dynamic_teleports
            .iter()
            .any(|&(req, dst)| (req == beid || cleared.get(req as usize)) && !frontier.visited[dst as usize])
        {
            return true;
        }
        for &cid in &topo.adj_comps {
            if frontier.visited[cid as usize] {
                continue;
            }
            let c = &self.comps[cid as usize];
            let (_, non_hp) = self.score_uncollected_events(&c.free_events, done);
            if non_hp {
                return true;
            }
            if c.static_teleports
                .iter()
                .any(|&dst| !frontier.visited[dst as usize])
            {
                return true;
            }
            if c.dynamic_teleports
                .iter()
                .any(|&(req, dst)| (req == beid || cleared.get(req as usize)) && !frontier.visited[dst as usize])
            {
                return true;
            }
            for &nb in &c.adj_blockers {
                if nb != beid
                    && !cleared.get(nb as usize)
                    && !frontier.front_monsters.contains(&nb)
                    && !frontier.front_doors.contains(&nb)
                {
                    return true;
                }
            }
        }
        for &nb in &topo.adj_blockers {
            if nb != beid
                && !cleared.get(nb as usize)
                && !frontier.front_monsters.contains(&nb)
                && !frontier.front_doors.contains(&nb)
            {
                return true;
            }
        }
        false
    }

    /// True iff a frontier key door (`key_item_id in 1..=4`) opens ZERO unvisited components,
    /// ZERO unvisited teleports, ZERO uncollected events, and ZERO new frontier blockers!
    #[inline]
    pub fn is_redundant_loop_door(
        &self,
        deid: u16,
        state: &MacroState,
        frontier: &FrontierData,
    ) -> bool {
        let d = self.door_by_eid(deid);
        if d.key_item_id < 1 || d.key_item_id > 4 {
            return false;
        }
        let topo = &self.blocker_topo[deid as usize];
        if topo.adj_comps.iter().any(|&cid| !frontier.visited[cid as usize]) {
            return false;
        }
        if topo
            .free_events
            .iter()
            .any(|&fe| !state.done_events.get(fe as usize))
        {
            return false;
        }
        if topo
            .static_teleports
            .iter()
            .any(|&dst| !frontier.visited[dst as usize])
        {
            return false;
        }
        if topo.dynamic_teleports.iter().any(|&(req, dst)| {
            (req == deid || state.cleared_blockers.get(req as usize))
                && !frontier.visited[dst as usize]
        }) {
            return false;
        }
        for &nb in &topo.adj_blockers {
            if nb != deid
                && !state.cleared_blockers.get(nb as usize)
                && !frontier.front_monsters.contains(&nb)
                && !frontier.front_doors.contains(&nb)
            {
                return false;
            }
        }
        true
    }

    /// O(1) symmetric-entry guard: for a frontier door `d` (`key_item_id in 2..=4`), returns
    /// `(has_cheaper_frontier_entry, cheaper_openable_now)` when EVERY unvisited component
    /// behind `d` is ALREADY adjacent to another closed frontier door with strictly cheaper key tier!
    #[inline]
    pub fn has_cheaper_symmetric_entry(
        &self,
        deid: u16,
        state: &MacroState,
        frontier: &FrontierData,
    ) -> (bool, bool) {
        let d = self.door_by_eid(deid);
        if d.key_item_id < 2 || d.key_item_id > 4 {
            return (false, false);
        }
        let topo = &self.blocker_topo[deid as usize];
        if topo
            .static_teleports
            .iter()
            .any(|&dst| !frontier.visited[dst as usize])
            || topo.dynamic_teleports.iter().any(|&(req, dst)| {
                (req == deid || state.cleared_blockers.get(req as usize))
                    && !frontier.visited[dst as usize]
            })
        {
            return (false, false);
        }
        for &nb in &topo.adj_blockers {
            if nb != deid
                && !state.cleared_blockers.get(nb as usize)
                && !frontier.front_monsters.contains(&nb)
                && !frontier.front_doors.contains(&nb)
            {
                return (false, false);
            }
        }
        let mut unvis_count = 0usize;
        let mut all_openable = true;
        for &cid in &topo.adj_comps {
            if frontier.visited[cid as usize] {
                continue;
            }
            unvis_count += 1;
            let c = &self.comps[cid as usize];
            let mut found_cheaper = false;
            let mut found_openable = false;
            for &nb in &c.adj_blockers {
                if nb == deid || (nb as usize) < self.num_monsters {
                    continue;
                }
                if !frontier.front_doors.contains(&nb) {
                    continue;
                }
                let d2 = self.door_by_eid(nb);
                if self.config.enable_ability_door_pruning
                    && d2.is_pure_ability_door
                    && d2.ability_door_bit >= 0
                    && state.declined_ability_doors.get(d2.ability_door_bit as usize)
                {
                    continue;
                }
                let strictly_cheaper = d2.key_item_id < d.key_item_id
                    || (d2.key_item_id == d.key_item_id && d2.key_cost < d.key_cost);
                if strictly_cheaper {
                    found_cheaper = true;
                    if can_open_door_now(state, d2) {
                        found_openable = true;
                        break;
                    }
                }
            }
            if !found_cheaper {
                return (false, false);
            }
            if !found_openable {
                all_openable = false;
            }
        }
        if unvis_count == 0 {
            (false, false)
        } else {
            (true, all_openable)
        }
    }
}

#[derive(Clone, Debug)]
pub struct FrontierData {
    pub free_eids: Vec<u16>,
    pub front_monsters: Vec<u16>,
    pub front_doors: Vec<u16>,
    pub rooms_reached: u16,
    pub npc_reachable: bool,
    pub visited: Vec<bool>,
    pub rooms_mask: Vec<u64>,
}

/// Compute reachable frontier from `world.start_node` given `cleared_blockers`.
pub fn compute_frontier(
    world: &MacroWorld,
    cleared_blockers: &FixedBitSet<BLOCKER_WORDS>,
) -> FrontierData {
    let total_nodes = world.num_comps + world.num_blockers();
    let n_room_words = (world.rooms.len() + 63) / 64;
    if total_nodes == 0 || (world.start_node as usize) >= total_nodes {
        return FrontierData {
            free_eids: Vec::new(),
            front_monsters: Vec::new(),
            front_doors: Vec::new(),
            rooms_reached: 0,
            npc_reachable: false,
            visited: vec![false; total_nodes],
            rooms_mask: vec![0u64; n_room_words],
        };
    }

    let mut visited = vec![false; total_nodes];
    let mut queue: Vec<u32> = Vec::with_capacity(64);
    let mut head = 0usize;

    visited[world.start_node as usize] = true;
    queue.push(world.start_node);

    let mut free_seen = FixedBitSet::<EVENT_WORDS>::new();
    let mut free_eids: Vec<u16> = Vec::new();
    let mut front_m_seen = FixedBitSet::<BLOCKER_WORDS>::new();
    let mut front_monsters: Vec<u16> = Vec::new();
    let mut front_d_seen = FixedBitSet::<BLOCKER_WORDS>::new();
    let mut front_doors: Vec<u16> = Vec::new();
    let mut rooms_mask = vec![0u64; n_room_words];

    let nc = world.num_comps as u32;
    let nm = world.num_monsters;

    while head < queue.len() {
        let node = queue[head];
        head += 1;

        if node < nc {
            let c = &world.comps[node as usize];
            let r = c.room_idx as usize;
            if (r >> 6) < rooms_mask.len() {
                rooms_mask[r >> 6] |= 1u64 << (r & 63);
            }
            for &fe in &c.free_events {
                if !free_seen.get(fe as usize) {
                    free_seen.set(fe as usize);
                    free_eids.push(fe);
                }
            }
            for &beid in &c.adj_blockers {
                if cleared_blockers.get(beid as usize) {
                    let bnode = nc + (beid as u32);
                    if !visited[bnode as usize] {
                        visited[bnode as usize] = true;
                        queue.push(bnode);
                    }
                } else if (beid as usize) < nm {
                    if !front_m_seen.get(beid as usize) {
                        front_m_seen.set(beid as usize);
                        front_monsters.push(beid);
                    }
                } else if !front_d_seen.get(beid as usize) {
                    front_d_seen.set(beid as usize);
                    front_doors.push(beid);
                }
            }
            for &dst in &c.static_teleports {
                if (dst as usize) < total_nodes && !visited[dst as usize] {
                    visited[dst as usize] = true;
                    queue.push(dst);
                }
            }
            for &(req_beid, dst) in &c.dynamic_teleports {
                if cleared_blockers.get(req_beid as usize)
                    && (dst as usize) < total_nodes
                    && !visited[dst as usize]
                {
                    visited[dst as usize] = true;
                    queue.push(dst);
                }
            }
        } else {
            let beid = (node - nc) as usize;
            let bt = &world.blocker_topo[beid];
            let r = bt.room_idx as usize;
            if (r >> 6) < rooms_mask.len() {
                rooms_mask[r >> 6] |= 1u64 << (r & 63);
            }
            for &fe in &bt.free_events {
                if !free_seen.get(fe as usize) {
                    free_seen.set(fe as usize);
                    free_eids.push(fe);
                }
            }
            for &cid in &bt.adj_comps {
                if !visited[cid as usize] {
                    visited[cid as usize] = true;
                    queue.push(cid);
                }
            }
            for &nb in &bt.adj_blockers {
                if cleared_blockers.get(nb as usize) {
                    let bnode = nc + (nb as u32);
                    if !visited[bnode as usize] {
                        visited[bnode as usize] = true;
                        queue.push(bnode);
                    }
                } else if (nb as usize) < nm {
                    if !front_m_seen.get(nb as usize) {
                        front_m_seen.set(nb as usize);
                        front_monsters.push(nb);
                    }
                } else if !front_d_seen.get(nb as usize) {
                    front_d_seen.set(nb as usize);
                    front_doors.push(nb);
                }
            }
            for &dst in &bt.static_teleports {
                if (dst as usize) < total_nodes && !visited[dst as usize] {
                    visited[dst as usize] = true;
                    queue.push(dst);
                }
            }
            for &(req_beid, dst) in &bt.dynamic_teleports {
                if cleared_blockers.get(req_beid as usize)
                    && (dst as usize) < total_nodes
                    && !visited[dst as usize]
                {
                    visited[dst as usize] = true;
                    queue.push(dst);
                }
            }
        }
    }

    front_monsters.sort_unstable();
    front_doors.sort_unstable();

    let npc_reachable = world.key_exchange.allows_arbitrary_exchange
        && world
            .key_exchange
            .npc_nodes
            .iter()
            .any(|&n| (n as usize) < total_nodes && visited[n as usize]);

    let rooms_reached = rooms_mask.iter().map(|w| w.count_ones()).sum::<u32>() as u16;

    FrontierData {
        free_eids,
        front_monsters,
        front_doors,
        rooms_reached,
        npc_reachable,
        visited,
        rooms_mask,
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum MacroAction {
    CollectFree,
    Battle {
        eid: u16,
        q_casts: u8,
        hp_loss: i32,
    },
    ChipQ {
        eid: u16,
        damage: i32,
        heal: i32,
    },
    OpenDoor {
        eid: u16,
        use_bp: bool,
    },
    PickupHp {
        eid: u16,
    },
    BloodHeal,
    BloodPoolHeal,
    UseSoulSolvent,
    KeyExchange {
        rule_idx: u8,
    },
}

#[derive(Clone, Debug)]
pub struct MacroState {
    pub hp: i32,
    pub max_hp: i32,
    pub hp_pool: i32,
    pub mp: i32,
    pub max_mp: i32,
    pub blood_point: i32,
    pub soul_water_level: i32,
    pub soul_solvent_count: i32,
    pub mana_core_refills: i32,
    pub atk: i32,
    pub def: i32,
    pub mdef: i32,
    pub spd: i32,
    pub base_atk: i32,
    pub base_def: i32,
    pub base_mdef: i32,
    pub base_spd: i32,
    pub base_max_hp: i32,
    pub keys: [i32; 4],
    pub gold: i32,
    pub exp: i32,
    pub exp_monsters_killed: u16,
    pub seeds_collected: u16,
    pub bosses_defeated_count: u16,
    pub rooms_reached: u16,
    pub cleared_blockers: FixedBitSet<BLOCKER_WORDS>,
    pub done_events: FixedBitSet<EVENT_WORDS>,
    pub declined_ability_doors: FixedBitSet<ABILITY_WORDS>,
    /// Sparse map of chipped frontier monsters `(eid, remaining_hp)`.
    pub damaged_monsters: Vec<(u16, i32)>,
    /// Anti-ping-pong key exchange bitmask: bit `(give*4 + recv)` used since last progress.
    pub exchange_dirs_mask: u32,
    pub consecutive_exchanges: u8,
    pub actions: Vec<MacroAction>,
}

impl MacroState {
    pub fn from_world(world: &MacroWorld) -> Self {
        let h = &world.initial_hero;
        Self {
            hp: h.hp,
            max_hp: h.max_hp,
            hp_pool: h.hp_pool,
            mp: h.mp,
            max_mp: h.max_mp,
            blood_point: h.blood_point,
            soul_water_level: h.soul_water_level,
            soul_solvent_count: h.soul_solvent_count,
            mana_core_refills: h.mana_core_refills,
            atk: h.atk,
            def: h.def,
            mdef: h.mdef,
            spd: h.spd,
            base_atk: h.base_atk,
            base_def: h.base_def,
            base_mdef: h.base_mdef,
            base_spd: h.base_spd,
            base_max_hp: h.base_max_hp,
            keys: h.keys,
            gold: h.gold,
            exp: h.exp,
            exp_monsters_killed: 0,
            seeds_collected: 0,
            bosses_defeated_count: 0,
            rooms_reached: 1,
            cleared_blockers: FixedBitSet::new(),
            done_events: FixedBitSet::new(),
            declined_ability_doors: FixedBitSet::new(),
            damaged_monsters: Vec::new(),
            exchange_dirs_mask: 0,
            consecutive_exchanges: 0,
            actions: Vec::new(),
        }
    }

    /// Cumulative Q damage dealt (`>= 1`) to a surviving chipped monster `eid`.
    #[inline]
    pub fn get_damage_dealt(&self, eid: u16) -> Option<i32> {
        self.damaged_monsters
            .iter()
            .find(|&&(id, _)| id == eid)
            .map(|&(_, dmg)| dmg)
    }

    #[inline]
    pub fn set_damage_dealt(&mut self, eid: u16, dmg_dealt: i32) {
        if let Some(slot) = self.damaged_monsters.iter_mut().find(|(id, _)| *id == eid) {
            slot.1 = dmg_dealt;
        } else {
            self.damaged_monsters.push((eid, dmg_dealt));
            self.damaged_monsters.sort_unstable_by_key(|&(id, _)| id);
        }
    }

    #[inline]
    pub fn remove_damage_dealt(&mut self, eid: u16) {
        self.damaged_monsters.retain(|&(id, _)| id != eid);
    }

    #[inline]
    pub fn total_keys(&self) -> i64 {
        (self.keys[0] as i64)
            + (self.keys[1] as i64)
            + (self.keys[2] as i64)
            + (self.keys[3] as i64)
    }

    #[inline]
    pub fn is_victory(&self, world: &MacroWorld) -> bool {
        (self.exp_monsters_killed as usize) >= world.exp_monsters_total
            && (self.seeds_collected as usize) >= world.seeds_total
            && world
                .required_boss_eids
                .iter()
                .all(|&beid| self.cleared_blockers.get(beid as usize))
    }

    #[inline]
    fn hero_combat_spec(&self, world: &MacroWorld, allied_atk_bonus: f64) -> UniversalHeroSpec {
        let mut spec = world.initial_hero.combat_spec.clone();
        spec.atk = self.atk;
        spec.def = self.def;
        spec.shield = self.mdef;
        spec.speed = self.spd;
        spec.allied_atk_bonus = allied_atk_bonus;
        spec
    }

    /// Pure value helper matching `apply_mp_delta` for sequential Q-cast + kill MP ordering.
    #[inline]
    fn apply_mp_delta_vals(
        mut mp: i32,
        max_mp: i32,
        mut mana_core_refills: i32,
        delta: i32,
        allow_mana_core: bool,
    ) -> (i32, i32) {
        if delta > 0 {
            mp = mp.max((mp.saturating_add(delta)).min(max_mp));
        } else if delta < 0 {
            mp = mp.saturating_add(delta).max(0);
        }
        if allow_mana_core && mp == 0 && mana_core_refills > 0 {
            mana_core_refills -= 1;
            mp = mp.saturating_add(8);
        }
        (mp, mana_core_refills)
    }

    /// Apply MP delta while preserving initial over-MP (`C3: 13/10`, `C5: 14/10`, `C6: 22/16`),
    /// and trigger `魔核之心` (`item 96`) automatic +8 MP refill when MP drops to 0.
    #[inline]
    fn apply_mp_delta(&mut self, delta: i32, allow_mana_core: bool) {
        let (nmp, nmc) =
            Self::apply_mp_delta_vals(self.mp, self.max_mp, self.mana_core_refills, delta, allow_mana_core);
        self.mp = nmp;
        self.mana_core_refills = nmc;
    }

    /// Apply one ability seed (`74..83`), mirroring `universal_rules.py:apply_ability_seed` 100%.
    /// Returns `true` if a base stat increased, `false` if already at cap / unknown seed.
    fn apply_ability_seed_id(&mut self, seed_item_id: i32, caps: &MacroLevelCaps) -> bool {
        // Exact match to `scarlet/universal_rules.py:ABILITY_SEED_SPEC`:
        // stat_idx: 0=atk, 1=def, 2=mdef, 3=spd, 4=max_hp
        let (stat_idx, raw_delta) = match seed_item_id {
            74 => (0, 2),
            75 => (1, 2),
            76 => (3, 1),
            77 => (2, 6),
            78 => (4, 200),
            79 => (0, 10),
            80 => (1, 10),
            81 => (3, 5),
            82 => (2, 30),
            83 => (4, 1000),
            _ => return false,
        };
        let (cur_base, cap, cur_eff) = match stat_idx {
            0 => (self.base_atk, caps.atk_max, self.atk),
            1 => (self.base_def, caps.def_max, self.def),
            2 => (self.base_mdef, caps.mdef_max, self.mdef),
            3 => (self.base_spd, caps.spd_max, self.spd),
            _ => {
                let base_hp = if self.base_max_hp > 0 {
                    self.base_max_hp
                } else {
                    (self.max_hp.saturating_sub(caps.equip_flat[4])).max(0)
                };
                (base_hp, caps.max_hp_max, self.max_hp)
            }
        };
        let added = cur_base.saturating_add(raw_delta);
        let new_base = if cap > 0 {
            cur_base.max(cap.min(added))
        } else {
            added
        };
        let base_delta = new_base.saturating_sub(cur_base);
        if base_delta <= 0 {
            return false;
        }
        let eq_pct = caps.equip_pct[stat_idx];
        let eff_delta = if eq_pct.abs() > 1e-12 {
            let eq_flat = caps.equip_flat[stat_idx];
            let scale = (1.0 + eq_pct).max(0.05);
            let old_scaled = (((cur_base as f64) + (eq_flat as f64)) * scale + 1e-9).floor() as i32;
            let new_scaled = (((new_base as f64) + (eq_flat as f64)) * scale + 1e-9).floor() as i32;
            (new_scaled.saturating_sub(old_scaled)).max(0)
        } else {
            base_delta
        };
        let new_eff = cur_eff.saturating_add(eff_delta);
        match stat_idx {
            0 => {
                self.base_atk = new_base;
                self.atk = new_eff;
            }
            1 => {
                self.base_def = new_base;
                self.def = new_eff;
            }
            2 => {
                self.base_mdef = new_base;
                self.mdef = new_eff;
            }
            3 => {
                self.base_spd = new_base;
                self.spd = new_eff;
            }
            _ => {
                self.base_max_hp = new_base;
                self.max_hp = new_eff;
            }
        }
        true
    }
}

/// Live room combat context matching `universal_rules.py:compute_room_combat_context`.
pub struct LiveRoomCtx {
    pub aura_max_hp_bonus: f64,
    pub aura_atk_bonus: f64,
    pub remnant_kills_on_map: i32,
    pub alive_remnants: i32,
    pub alive_ice: i32,
    pub alive_constructs: i32,
    pub alive_water: i32,
    pub ether_drain_active: bool,
    pub allied_atk_bonus: f64,
    pub map_has_mediocrity_evil: bool,
    pub commander_positions: Vec<(i32, i32)>,
    pub uncollected_gem_totals: [i32; 5],
    pub bone_harvest_boss_alive: bool,
}

pub fn compute_live_room_ctx(
    world: &MacroWorld,
    state: &MacroState,
    room_idx: u16,
) -> LiveRoomCtx {
    let rinfo = &world.rooms[room_idx as usize];
    let mut hp_auras: Vec<(u16, f64)> = Vec::new();
    let mut atk_auras: Vec<(u16, f64)> = Vec::new();
    let mut alive_remnants = 0;
    let mut remnant_kills = rinfo.initial_remnant_kills;
    let mut alive_ice = 0;
    let mut alive_constructs = 0;
    let mut alive_water = 0;
    let mut ether_drain_active = false;
    let mut map_has_mediocrity_evil = false;
    let mut bone_harvest_boss_alive = false;
    let mut commander_positions: Vec<(i32, i32)> = Vec::new();

    for &meid in &rinfo.monster_eids {
        let m = &world.monsters[meid as usize];
        if state.cleared_blockers.get(meid as usize) {
            if m.is_remnant {
                remnant_kills += 1;
            }
            continue;
        }
        if m.aura_max_hp_bonus > 0.0 {
            if let Some(slot) = hp_auras.iter_mut().find(|(k, _)| *k == m.aura_key_id) {
                if m.aura_max_hp_bonus > slot.1 {
                    slot.1 = m.aura_max_hp_bonus;
                }
            } else {
                hp_auras.push((m.aura_key_id, m.aura_max_hp_bonus));
            }
        }
        if m.aura_atk_bonus > 0.0 {
            if let Some(slot) = atk_auras.iter_mut().find(|(k, _)| *k == m.aura_key_id) {
                if m.aura_atk_bonus > slot.1 {
                    slot.1 = m.aura_atk_bonus;
                }
            } else {
                atk_auras.push((m.aura_key_id, m.aura_atk_bonus));
            }
        }
        if m.enemy.has_ether_drain {
            ether_drain_active = true;
        }
        if m.enemy.has_mediocrity_evil {
            map_has_mediocrity_evil = true;
        }
        if m.enemy.has_bone_harvest {
            bone_harvest_boss_alive = true;
        }
        if m.is_remnant {
            alive_remnants += 1;
        }
        if m.is_ice {
            alive_ice += 1;
        }
        if m.is_construct {
            alive_constructs += 1;
        }
        if m.is_water {
            alive_water += 1;
        }
        if m.is_commander {
            commander_positions.push(m.pos);
        }
    }

    let mut gem_totals = [0i32; 5];
    if rinfo.has_crystal_res_monster {
        for &ceid in &rinfo.gem_cons_eids {
            if state.done_events.get(ceid as usize) {
                continue;
            }
            if let NonBlockerEvent::Consumable(c) = world.non_blocker_by_eid(ceid) {
                match c.ctype {
                    ConsumableType::Atk => gem_totals[0] += c.value,
                    ConsumableType::Def => gem_totals[1] += c.value,
                    ConsumableType::Mdef => gem_totals[2] += c.value,
                    ConsumableType::Spd => gem_totals[3] += c.value,
                    ConsumableType::HpMax => gem_totals[4] += c.value,
                    ConsumableType::All => {
                        gem_totals[0] += c.value;
                        gem_totals[1] += c.value;
                        gem_totals[2] += c.value;
                        gem_totals[3] += c.value;
                    }
                    _ => {}
                }
            }
        }
    }

    LiveRoomCtx {
        aura_max_hp_bonus: hp_auras.iter().map(|&(_, v)| v).sum(),
        aura_atk_bonus: atk_auras.iter().map(|&(_, v)| v).sum(),
        remnant_kills_on_map: remnant_kills,
        alive_remnants,
        alive_ice,
        alive_constructs,
        alive_water,
        ether_drain_active,
        allied_atk_bonus: rinfo.allied_atk_bonus,
        map_has_mediocrity_evil,
        commander_positions,
        uncollected_gem_totals: gem_totals,
        bone_harvest_boss_alive,
    }
}

/// Evaluate melee or `q_casts` + melee against monster `eid`.
/// Returns `Some((net_hp_loss_for_action, new_hp, new_hp_pool, new_mp, new_mana_core_refills))`
/// if winnable & hero survives (`new_hp > 0`).
pub fn evaluate_monster_battle(
    world: &MacroWorld,
    state: &MacroState,
    rctx: &LiveRoomCtx,
    eid: u16,
    q_casts: u8,
) -> Option<(i32, i32, i32, i32, i32)> {
    let m = &world.monsters[eid as usize];
    if m.enemy.is_allied || m.enemy.is_unbeatable_melee {
        return None;
    }
    let hero_spec = state.hero_combat_spec(world, rctx.allied_atk_bonus);
    let near_commander = rctx
        .commander_positions
        .iter()
        .any(|&(cx, cy)| (m.pos.0 - cx).abs().max((m.pos.1 - cy).abs()) <= 3);

    let dmg_dealt = state.get_damage_dealt(eid);
    let res_hp = compute_crystal_res_hp(&m.enemy, rctx.uncollected_gem_totals);
    let enemy_atk_mult = (1.0 - world.initial_hero.enemy_atk_debuff_ratio).max(0.1);

    let post_mp = (if m.enemy.has_corrupt_heart { 0 } else { 1 })
        - (if rctx.ether_drain_active || m.enemy.has_ether_drain {
            1
        } else {
            0
        });

    if q_casts == 0 {
        let enemy_hp_arg = dmg_dealt.map(|d| {
            let eff_max_hp = compute_effective_enemy_max_hp(
                &m.enemy,
                Some(m.enemy.hp),
                rctx.aura_max_hp_bonus,
                rctx.alive_remnants,
                rctx.alive_constructs,
                rctx.alive_water,
                rctx.uncollected_gem_totals,
            );
            eff_max_hp.saturating_sub(d).max(1) - res_hp
        });
        let bctx = UniversalBattleContext {
            enemy_hp: enemy_hp_arg,
            enemy_max_hp: Some(m.enemy.hp),
            aura_max_hp_bonus: rctx.aura_max_hp_bonus,
            aura_atk_bonus: rctx.aura_atk_bonus,
            remnant_kills_on_map: rctx.remnant_kills_on_map,
            alive_remnants_on_map: rctx.alive_remnants,
            alive_ice_on_map: rctx.alive_ice,
            alive_constructs_on_map: rctx.alive_constructs,
            alive_water_on_map: rctx.alive_water,
            near_commander,
            uncollected_gem_totals: rctx.uncollected_gem_totals,
            enemy_atk_mult,
            map_has_mediocrity_evil: rctx.map_has_mediocrity_evil,
            ..UniversalBattleContext::default()
        };
        let loss64 = simulate_universal_battle(&hero_spec, &m.enemy, &bctx)?;
        if loss64 >= state.hp as i64 {
            return None;
        }
        let loss = loss64 as i32;
        let new_hp = state.hp - loss;
        if new_hp <= 0 {
            return None;
        }
        let (new_mp, new_mc) =
            MacroState::apply_mp_delta_vals(state.mp, state.max_mp, state.mana_core_refills, post_mp, true);
        return Some((loss, new_hp, state.hp_pool, new_mp, new_mc));
    }

    // Q + melee path (check MP per cast so 魔核之心 mid-sequence +8 MP refill is honored)
    if !world.initial_hero.has_blood_slash
        || state.mp < 2
        || m.enemy.has_immune_map_dmg
        || m.enemy.has_undying
        || ((m.enemy.has_mediocrity_evil || rctx.map_has_mediocrity_evil)
            && !hero_spec.has_mastered_awakening)
    {
        return None;
    }

    let eff_max_hp = compute_effective_enemy_max_hp(
        &m.enemy,
        Some(m.enemy.hp),
        rctx.aura_max_hp_bonus,
        rctx.alive_remnants,
        rctx.alive_constructs,
        rctx.alive_water,
        rctx.uncollected_gem_totals,
    );
    let mut sim_hp = state.hp;
    let mut sim_pool = state.hp_pool;
    let mut sim_ehp = match dmg_dealt {
        None => eff_max_hp,
        Some(d) => eff_max_hp.saturating_sub(d).max(1),
    };
    let mut sim_mp = state.mp;
    let mut sim_mc = state.mana_core_refills;
    let mut total_healed = 0i32;

    for cast_idx in 0..q_casts {
        if sim_mp < 2 {
            return None;
        }
        let (qdmg, qheal) = compute_q_blood_slash_values(&hero_spec, sim_hp, state.max_hp, &m.enemy);
        if qdmg <= 0 {
            return None;
        }
        sim_ehp = (sim_ehp - qdmg).max(0);
        let (nhp, npool) = apply_heal_with_blood_pool(
            sim_hp,
            state.max_hp,
            sim_pool,
            qheal,
            world.initial_hero.has_blood_pool,
            world.config.blood_pool_fill_ratio,
        );
        total_healed = total_healed.saturating_add(nhp.saturating_sub(sim_hp));
        sim_hp = nhp;
        sim_pool = npool;
        let (nmp, nmc) = MacroState::apply_mp_delta_vals(sim_mp, state.max_mp, sim_mc, -2, true);
        sim_mp = nmp;
        sim_mc = nmc;
        if sim_ehp == 0 {
            if cast_idx + 1 < q_casts {
                return None;
            }
            let (fmp, fmc) = MacroState::apply_mp_delta_vals(sim_mp, state.max_mp, sim_mc, post_mp, true);
            return Some((-total_healed, sim_hp, sim_pool, fmp, fmc));
        }
    }

    let bctx = UniversalBattleContext {
        enemy_hp: Some(sim_ehp - res_hp),
        enemy_max_hp: Some(m.enemy.hp),
        aura_max_hp_bonus: rctx.aura_max_hp_bonus,
        aura_atk_bonus: rctx.aura_atk_bonus,
        remnant_kills_on_map: rctx.remnant_kills_on_map,
        alive_remnants_on_map: rctx.alive_remnants,
        alive_ice_on_map: rctx.alive_ice,
        alive_constructs_on_map: rctx.alive_constructs,
        alive_water_on_map: rctx.alive_water,
        near_commander,
        uncollected_gem_totals: rctx.uncollected_gem_totals,
        enemy_atk_mult,
        map_has_mediocrity_evil: rctx.map_has_mediocrity_evil,
        ..UniversalBattleContext::default()
    };
    let rem_loss64 = simulate_universal_battle(&hero_spec, &m.enemy, &bctx)?;
    if rem_loss64 >= sim_hp as i64 {
        return None;
    }
    let rem_loss = rem_loss64 as i32;
    let final_hp = sim_hp - rem_loss;
    if final_hp <= 0 {
        return None;
    }
    let (fmp, fmc) = MacroState::apply_mp_delta_vals(sim_mp, state.max_mp, sim_mc, post_mp, true);
    Some((rem_loss - total_healed, final_hp, sim_pool, fmp, fmc))
}

/// Check if any currently reachable free pickups or free (`key_item_id == 0`) doors exist.
fn has_collectible_free(world: &MacroWorld, state: &MacroState, frontier: &FrontierData) -> bool {
    for &deid in &frontier.front_doors {
        let d = world.door_by_eid(deid);
        if d.key_item_id == 0 {
            return true;
        }
    }
    for &feid in &frontier.free_eids {
        if state.done_events.get(feid as usize) {
            continue;
        }
        match world.non_blocker_by_eid(feid) {
            NonBlockerEvent::Item(_) => return true,
            NonBlockerEvent::Consumable(c) => match c.ctype {
                ConsumableType::Hp => {
                    if world.initial_hero.has_blood_pool {
                        return true;
                    }
                }
                ConsumableType::Mp => {
                    if state.mp < state.max_mp {
                        return true;
                    }
                }
                _ => return true,
            },
        }
    }
    false
}

/// Apply `CollectFree` to fixed point (opening free `key_item_id==0` doors and taking zero-loss pickups).
fn apply_collect_free(world: &MacroWorld, state: &MacroState) -> Option<MacroState> {
    let mut nxt = state.clone();
    let mut any_changed = false;

    loop {
        let fr = compute_frontier(world, &nxt.cleared_blockers);
        nxt.rooms_reached = fr.rooms_reached;
        let mut iter_changed = false;

        // Open all reachable free roadblocks / region barriers (`key_item_id == 0`)
        for &deid in &fr.front_doors {
            let d = world.door_by_eid(deid);
            if d.key_item_id == 0 && !nxt.cleared_blockers.get(deid as usize) {
                nxt.cleared_blockers.set(deid as usize);
                nxt.done_events.set(deid as usize);
                iter_changed = true;
            }
        }

        // Collect all zero-loss free events
        for &feid in &fr.free_eids {
            if nxt.done_events.get(feid as usize) {
                continue;
            }
            match world.non_blocker_by_eid(feid) {
                NonBlockerEvent::Item(it) => {
                    nxt.done_events.set(feid as usize);
                    iter_changed = true;
                    match it.item_id {
                        1 => nxt.keys[0] = nxt.keys[0].saturating_add(it.count),
                        2 => nxt.keys[1] = nxt.keys[1].saturating_add(it.count),
                        3 => nxt.keys[2] = nxt.keys[2].saturating_add(it.count),
                        4 => nxt.keys[3] = nxt.keys[3].saturating_add(it.count),
                        74..=83 => {
                            let seed_cnt = it.count.max(1);
                            for _ in 0..seed_cnt {
                                if !nxt.apply_ability_seed_id(it.item_id, &world.initial_hero.level_caps) {
                                    break;
                                }
                            }
                            nxt.seeds_collected = nxt
                                .seeds_collected
                                .saturating_add(seed_cnt.min(u16::MAX as i32) as u16);
                        }
                        98 => {
                            nxt.soul_solvent_count = nxt.soul_solvent_count.saturating_add(it.count.max(1));
                        }
                        _ => {}
                    }
                }
                NonBlockerEvent::Consumable(c) => match c.ctype {
                    ConsumableType::Hp => {
                        if world.initial_hero.has_blood_pool {
                            nxt.done_events.set(feid as usize);
                            iter_changed = true;
                            let eff_heal = ((c.value as f64) * world.initial_hero.hp_get_mult
                                + 1e-9)
                                .floor() as i32;
                            let (nhp, npool) = apply_heal_with_blood_pool(
                                nxt.hp,
                                nxt.max_hp,
                                nxt.hp_pool,
                                eff_heal,
                                true,
                                world.config.blood_pool_fill_ratio,
                            );
                            nxt.hp = nhp;
                            nxt.hp_pool = npool;
                        }
                    }
                    ConsumableType::Mp => {
                        if nxt.mp < nxt.max_mp {
                            nxt.done_events.set(feid as usize);
                            iter_changed = true;
                            nxt.apply_mp_delta(c.value, false);
                        }
                    }
                    ConsumableType::HpMax => {
                        nxt.done_events.set(feid as usize);
                        iter_changed = true;
                        nxt.max_hp = nxt.max_hp.saturating_add(c.value);
                        let (nhp, npool) = apply_heal_with_blood_pool(
                            nxt.hp,
                            nxt.max_hp,
                            nxt.hp_pool,
                            c.value / 2,
                            world.initial_hero.has_blood_pool,
                            world.config.blood_pool_fill_ratio,
                        );
                        nxt.hp = nhp;
                        nxt.hp_pool = npool;
                    }
                    ConsumableType::MpMax => {
                        nxt.done_events.set(feid as usize);
                        iter_changed = true;
                        nxt.max_mp = nxt.max_mp.saturating_add(c.value);
                        nxt.apply_mp_delta(c.value, false);
                    }
                    ConsumableType::Atk => {
                        nxt.done_events.set(feid as usize);
                        iter_changed = true;
                        nxt.atk = nxt.atk.saturating_add(c.value);
                    }
                    ConsumableType::Def => {
                        nxt.done_events.set(feid as usize);
                        iter_changed = true;
                        nxt.def = nxt.def.saturating_add(c.value);
                    }
                    ConsumableType::Mdef => {
                        nxt.done_events.set(feid as usize);
                        iter_changed = true;
                        nxt.mdef = nxt.mdef.saturating_add(c.value);
                    }
                    ConsumableType::Spd => {
                        nxt.done_events.set(feid as usize);
                        iter_changed = true;
                        nxt.spd = nxt.spd.saturating_add(c.value);
                    }
                    ConsumableType::All => {
                        nxt.done_events.set(feid as usize);
                        iter_changed = true;
                        nxt.atk = nxt.atk.saturating_add(c.value);
                        nxt.def = nxt.def.saturating_add(c.value);
                        nxt.mdef = nxt.mdef.saturating_add(c.value);
                        nxt.spd = nxt.spd.saturating_add(c.value);
                    }
                    ConsumableType::Gold => {
                        nxt.done_events.set(feid as usize);
                        iter_changed = true;
                        nxt.gold = nxt.gold.saturating_add(c.value);
                    }
                    ConsumableType::Other => {
                        nxt.done_events.set(feid as usize);
                        iter_changed = true;
                    }
                },
            }
        }

        if iter_changed {
            any_changed = true;
        } else {
            break;
        }
    }

    if !any_changed {
        return None;
    }
    nxt.exchange_dirs_mask = 0;
    nxt.consecutive_exchanges = 0;
    nxt.actions.push(MacroAction::CollectFree);
    Some(nxt)
}

/// Mark currently openable pure-stat ability doors on the frontier as permanently declined upon combat.
fn decline_openable_ability_doors(
    world: &MacroWorld,
    state: &mut MacroState,
    frontier: &FrontierData,
) {
    if !world.config.enable_ability_door_pruning {
        return;
    }
    for &deid in &frontier.front_doors {
        let d = world.door_by_eid(deid);
        if !d.is_pure_ability_door || d.ability_door_bit < 0 {
            continue;
        }
        if state.declined_ability_doors.get(d.ability_door_bit as usize) {
            continue;
        }
        if can_open_door_now(state, d) {
            state.declined_ability_doors.set(d.ability_door_bit as usize);
        }
    }
}

#[inline]
fn can_open_door_now(state: &MacroState, d: &MacroDoor) -> bool {
    if d.key_item_id == 0 {
        return true;
    }
    let slot = (d.key_item_id - 1) as usize;
    if slot < 4 && state.keys[slot] >= d.key_cost {
        return true;
    }
    let (bp_ok, _) = can_open_door_with_bp(
        state.soul_water_level,
        d.key_item_id,
        d.key_cost,
        state.blood_point,
    );
    bp_ok
}

/// Check & execute Phase-3 true-damage boss rules (e.g., 20 arena mobs execute `苏尔特之影` Phase 3).
fn check_phase3_boss_executions(world: &MacroWorld, state: &mut MacroState) {
    for rule in &world.phase3_boss_rules {
        if state.cleared_blockers.get(rule.boss_eid as usize) {
            continue;
        }
        if !rule.mob_eids.is_empty()
            && rule
                .mob_eids
                .iter()
                .all(|&mid| state.cleared_blockers.get(mid as usize))
        {
            state.cleared_blockers.set(rule.boss_eid as usize);
            state.done_events.set(rule.boss_eid as usize);
            let bm = &world.monsters[rule.boss_eid as usize];
            state.exp = state.exp.saturating_add(bm.exp);
            state.gold = state.gold.saturating_add(bm.gold);
            if bm.is_exp_monster {
                state.exp_monsters_killed += 1;
            }
            if bm.is_boss {
                state.bosses_defeated_count += 1;
            }
        }
    }
}

/// Apply one macro action cleanly, returning the successor state if legal.
pub fn apply_macro_action(
    world: &MacroWorld,
    state: &MacroState,
    frontier: &FrontierData,
    action: &MacroAction,
) -> Option<MacroState> {
    match *action {
        MacroAction::CollectFree => apply_collect_free(world, state),
        MacroAction::Battle { eid, q_casts, .. } => {
            if !frontier.front_monsters.contains(&eid) || state.cleared_blockers.get(eid as usize) {
                return None;
            }
            let m = &world.monsters[eid as usize];
            let rctx = compute_live_room_ctx(world, state, m.room_idx);
            let (recorded_loss, new_hp, new_pool, new_mp, new_mc) =
                evaluate_monster_battle(world, state, &rctx, eid, q_casts)?;

            let mut nxt = state.clone();
            decline_openable_ability_doors(world, &mut nxt, frontier);
            nxt.hp = new_hp;
            nxt.hp_pool = new_pool;
            nxt.mp = new_mp;
            nxt.mana_core_refills = new_mc;
            nxt.cleared_blockers.set(eid as usize);
            nxt.done_events.set(eid as usize);
            nxt.remove_damage_dealt(eid);
            // Zero mid-stage level-up: EXP accumulates for reporting/victory ONLY!
            nxt.exp = nxt.exp.saturating_add(m.exp);
            nxt.gold = nxt.gold.saturating_add(m.gold);
            if m.is_exp_monster {
                nxt.exp_monsters_killed += 1;
            }
            if m.is_boss {
                nxt.bosses_defeated_count += 1;
            }
            check_phase3_boss_executions(world, &mut nxt);
            nxt.exchange_dirs_mask = 0;
            nxt.consecutive_exchanges = 0;
            nxt.actions.push(MacroAction::Battle {
                eid,
                q_casts,
                hp_loss: recorded_loss,
            });
            Some(nxt)
        }
        MacroAction::ChipQ { eid, .. } => {
            if !world.initial_hero.has_blood_slash
                || state.mp < 2
                || !frontier.front_monsters.contains(&eid)
                || state.cleared_blockers.get(eid as usize)
            {
                return None;
            }
            let m = &world.monsters[eid as usize];
            let rctx = compute_live_room_ctx(world, state, m.room_idx);
            if m.enemy.is_allied
                || m.enemy.has_immune_map_dmg
                || m.enemy.has_undying
                || ((m.enemy.has_mediocrity_evil || rctx.map_has_mediocrity_evil)
                    && !world.initial_hero.combat_spec.has_mastered_awakening)
            {
                return None;
            }
            let hero_spec = state.hero_combat_spec(world, rctx.allied_atk_bonus);
            let (qdmg, qheal) =
                compute_q_blood_slash_values(&hero_spec, state.hp, state.max_hp, &m.enemy);
            if qdmg <= 0 {
                return None;
            }
            let eff_max_hp = compute_effective_enemy_max_hp(
                &m.enemy,
                Some(m.enemy.hp),
                rctx.aura_max_hp_bonus,
                rctx.alive_remnants,
                rctx.alive_constructs,
                rctx.alive_water,
                rctx.uncollected_gem_totals,
            );
            let dmg_dealt = state.get_damage_dealt(eid);
            let cur_ehp = match dmg_dealt {
                None => eff_max_hp,
                Some(d) => eff_max_hp.saturating_sub(d).max(1),
            };
            let rem_ehp = (cur_ehp - qdmg).max(0);

            let mut nxt = state.clone();
            decline_openable_ability_doors(world, &mut nxt, frontier);
            let (nhp, npool) = apply_heal_with_blood_pool(
                nxt.hp,
                nxt.max_hp,
                nxt.hp_pool,
                qheal,
                world.initial_hero.has_blood_pool,
                world.config.blood_pool_fill_ratio,
            );
            nxt.hp = nhp;
            nxt.hp_pool = npool;
            nxt.apply_mp_delta(-2, true);
            if rem_ehp == 0 {
                let post_mp = (if m.enemy.has_corrupt_heart { 0 } else { 1 })
                    - (if rctx.ether_drain_active || m.enemy.has_ether_drain {
                        1
                    } else {
                        0
                    });
                nxt.apply_mp_delta(post_mp, true);
                nxt.cleared_blockers.set(eid as usize);
                nxt.done_events.set(eid as usize);
                nxt.remove_damage_dealt(eid);
                nxt.exp = nxt.exp.saturating_add(m.exp);
                nxt.gold = nxt.gold.saturating_add(m.gold);
                if m.is_exp_monster {
                    nxt.exp_monsters_killed += 1;
                }
                if m.is_boss {
                    nxt.bosses_defeated_count += 1;
                }
                check_phase3_boss_executions(world, &mut nxt);
            } else {
                nxt.set_damage_dealt(eid, dmg_dealt.unwrap_or(0).saturating_add(qdmg));
            }
            nxt.exchange_dirs_mask = 0;
            nxt.consecutive_exchanges = 0;
            nxt.actions.push(MacroAction::ChipQ {
                eid,
                damage: qdmg,
                heal: qheal,
            });
            Some(nxt)
        }
        MacroAction::OpenDoor { eid, use_bp } => {
            if !frontier.front_doors.contains(&eid) || state.cleared_blockers.get(eid as usize) {
                return None;
            }
            let d = world.door_by_eid(eid);
            if world.config.enable_ability_door_pruning
                && d.is_pure_ability_door
                && d.ability_door_bit >= 0
                && state.declined_ability_doors.get(d.ability_door_bit as usize)
            {
                return None;
            }
            let mut nxt = state.clone();
            if d.key_item_id == 0 {
                // Free door
            } else if use_bp {
                let (ok, bp_cost) = can_open_door_with_bp(
                    nxt.soul_water_level,
                    d.key_item_id,
                    d.key_cost,
                    nxt.blood_point,
                );
                if !ok {
                    return None;
                }
                nxt.blood_point -= bp_cost;
            } else {
                let slot = (d.key_item_id - 1) as usize;
                if slot >= 4 || nxt.keys[slot] < d.key_cost {
                    return None;
                }
                if d.cost_item {
                    nxt.keys[slot] -= d.key_cost;
                }
            }
            nxt.cleared_blockers.set(eid as usize);
            nxt.done_events.set(eid as usize);
            nxt.exchange_dirs_mask = 0;
            nxt.consecutive_exchanges = 0;
            nxt.actions.push(MacroAction::OpenDoor { eid, use_bp });
            Some(nxt)
        }
        MacroAction::PickupHp { eid } => {
            if state.done_events.get(eid as usize) || !frontier.free_eids.contains(&eid) {
                return None;
            }
            let NonBlockerEvent::Consumable(c) = world.non_blocker_by_eid(eid) else {
                return None;
            };
            if c.ctype != ConsumableType::Hp {
                return None;
            }
            let mut nxt = state.clone();
            nxt.done_events.set(eid as usize);
            let eff_heal =
                ((c.value as f64) * world.initial_hero.hp_get_mult + 1e-9).floor() as i32;
            let (nhp, npool) = apply_heal_with_blood_pool(
                nxt.hp,
                nxt.max_hp,
                nxt.hp_pool,
                eff_heal,
                world.initial_hero.has_blood_pool,
                world.config.blood_pool_fill_ratio,
            );
            nxt.hp = nhp;
            nxt.hp_pool = npool;
            nxt.actions.push(MacroAction::PickupHp { eid });
            Some(nxt)
        }
        MacroAction::BloodHeal => {
            if state.blood_point <= 0 {
                return None;
            }
            let (_, heal_pct, heal_mp) = soul_water_params(state.soul_water_level);
            let heal_amt = ((state.max_hp as f64) * heal_pct).floor() as i32;
            if heal_amt <= 0 && heal_mp <= 0 {
                return None;
            }
            let mut nxt = state.clone();
            nxt.blood_point -= 1;
            let (nhp, npool) = apply_heal_with_blood_pool(
                nxt.hp,
                nxt.max_hp,
                nxt.hp_pool,
                heal_amt,
                world.initial_hero.has_blood_pool,
                world.config.blood_pool_fill_ratio,
            );
            nxt.hp = nhp;
            nxt.hp_pool = npool;
            if heal_mp > 0 {
                nxt.apply_mp_delta(heal_mp, false);
            }
            nxt.actions.push(MacroAction::BloodHeal);
            Some(nxt)
        }
        MacroAction::BloodPoolHeal => {
            if state.hp_pool <= 0 {
                return None;
            }
            let (nhp, npool, withdrawn) = withdraw_blood_pool(
                state.hp,
                state.max_hp,
                state.hp_pool,
                world.config.blood_pool_fill_ratio,
            );
            if withdrawn <= 0 {
                return None;
            }
            let mut nxt = state.clone();
            nxt.hp = nhp;
            nxt.hp_pool = npool;
            nxt.actions.push(MacroAction::BloodPoolHeal);
            Some(nxt)
        }
        MacroAction::UseSoulSolvent => {
            let (max_bp, _, _) = soul_water_params(state.soul_water_level);
            if state.soul_solvent_count <= 0 || state.blood_point >= max_bp {
                return None;
            }
            let mut nxt = state.clone();
            nxt.soul_solvent_count -= 1;
            nxt.blood_point = max_bp;
            nxt.actions.push(MacroAction::UseSoulSolvent);
            Some(nxt)
        }
        MacroAction::KeyExchange { rule_idx } => {
            if !world.key_exchange.allows_arbitrary_exchange || !frontier.npc_reachable {
                return None;
            }
            let rule = world.key_exchange.rules.get(rule_idx as usize)?;
            let give_slot = (rule.give_key_id - 1) as usize;
            if give_slot >= 4 || state.keys[give_slot] < rule.give_count {
                return None;
            }
            let mut nxt = state.clone();
            nxt.keys[give_slot] -= rule.give_count;
            if rule.recv_key_id >= 1 && rule.recv_key_id <= 4 {
                let rslot = (rule.recv_key_id - 1) as usize;
                nxt.keys[rslot] = nxt.keys[rslot].saturating_add(rule.recv_count);
                let dir_bit = ((rule.give_key_id - 1) * 4 + (rule.recv_key_id - 1)) as u32;
                nxt.exchange_dirs_mask |= 1u32 << dir_bit;
            }
            nxt.gold = nxt.gold.saturating_add(rule.recv_gold);
            nxt.consecutive_exchanges = nxt.consecutive_exchanges.saturating_add(1);
            nxt.actions.push(MacroAction::KeyExchange { rule_idx });
            Some(nxt)
        }
    }
}

/// Primary campaign progress & efficiency score (ZERO EXP/level-up bias!).
fn score_primary(world: &MacroWorld, s: &MacroState) -> f64 {
    let vic = if s.is_victory(world) { 1.0e12 } else { 0.0 };
    let (max_bp, heal_pct, _) = soul_water_params(s.soul_water_level);
    let bp_hp_equiv = ((s.blood_point + s.soul_solvent_count * max_bp) as f64)
        * (s.max_hp as f64)
        * heal_pct;
    let eff_hp = (s.hp as f64) + (s.hp_pool as f64) + bp_hp_equiv;
    let hp_unit = (world.initial_hero.max_hp.max(1000) as f64) / 1000.0;
    let key_val = (s.keys[0] as f64) * 1.0
        + (s.keys[1] as f64) * 2.4
        + (s.keys[2] as f64) * 4.0
        + (s.keys[3] as f64) * 3.5;
    let stat_power = (s.atk as f64) * 55.0
        + (s.def as f64) * 50.0
        + (s.mdef as f64) * 14.0
        + (s.spd as f64) * 24.0
        + (s.max_hp as f64) * 0.18;
    let progress = (s.exp_monsters_killed as f64) * 95.0
        + (s.seeds_collected as f64) * 550.0
        + (s.bosses_defeated_count as f64) * 2500.0
        + (s.rooms_reached as f64) * 600.0;
    let hp_score = (eff_hp / hp_unit) * 0.45 + ((s.hp as f64) / hp_unit) * 0.15;
    let bp_bonus = ((s.blood_point + s.soul_solvent_count * max_bp) as f64) * 60.0;
    vic + progress + stat_power + hp_score + key_val * 110.0 + bp_bonus
}

/// Room-frontier explorer score (keeps trajectories that unlock new rooms & deeper regions alive!).
fn score_room_explorer(world: &MacroWorld, s: &MacroState) -> f64 {
    score_primary(world, s)
        + (s.rooms_reached as f64) * 1400.0
        + (s.seeds_collected as f64) * 800.0
        + (s.bosses_defeated_count as f64) * 3000.0
}

/// Key-conserving diversity score (preserves trajectories that avoid burning keys early).
fn score_key_conserving(world: &MacroWorld, s: &MacroState) -> f64 {
    let key_val = (s.keys[0] as f64) * 1.0
        + (s.keys[1] as f64) * 3.0
        + (s.keys[2] as f64) * 5.5
        + (s.keys[3] as f64) * 5.0;
    score_primary(world, s) + key_val * 580.0
}

/// HP-conserving & Q-chip diversity score (preserves high-HP/blood-pool/BP & boss-chipping trajectories).
fn score_hp_conserving(world: &MacroWorld, s: &MacroState) -> f64 {
    let (max_bp, heal_pct, _) = soul_water_params(s.soul_water_level);
    let bp_hp_equiv = ((s.blood_point + s.soul_solvent_count * max_bp) as f64)
        * (s.max_hp as f64)
        * heal_pct;
    let eff_hp = (s.hp as f64) + (s.hp_pool as f64) + bp_hp_equiv;
    let hp_unit = (world.initial_hero.max_hp.max(1000) as f64) / 1000.0;
    let hp_bonus = (eff_hp / hp_unit) * 2.2
        + (s.mp as f64) * 28.0
        + (s.damaged_monsters.len() as f64) * 260.0;
    score_primary(world, s) + hp_bonus
}

/// Fast hash of ONLY the opened-door bits (`num_monsters .. num_blockers`) for door-set diversity.
#[inline]
fn door_set_hash(world: &MacroWorld, cleared: &FixedBitSet<BLOCKER_WORDS>) -> u64 {
    let start_w = world.num_monsters >> 6;
    let start_b = world.num_monsters & 63;
    let end_w = (world.num_blockers() + 63) >> 6;
    let mut h: u64 = 0xcbf29ce484222325;
    for w in start_w..end_w.min(BLOCKER_WORDS) {
        let mut word = cleared.words[w];
        if w == start_w && start_b > 0 {
            word &= !((1u64 << start_b) - 1);
        }
        h ^= word;
        h = h.wrapping_mul(0x100000001b3);
    }
    h
}

/// Deterministic comparison for best-ever solution tracking:
/// Victory > (bosses, EXP killed, seeds, rooms) > effective HP (hp + hp_pool) > total keys > fewer steps.
fn is_better_solution(world: &MacroWorld, cand: &MacroState, best: &MacroState) -> bool {
    let c_vic = cand.is_victory(world);
    let b_vic = best.is_victory(world);
    if c_vic != b_vic {
        return c_vic;
    }
    if c_vic {
        let c_res = (cand.hp as i64)
            .saturating_add(cand.hp_pool as i64)
            .saturating_add(cand.total_keys().saturating_mul(150));
        let b_res = (best.hp as i64)
            .saturating_add(best.hp_pool as i64)
            .saturating_add(best.total_keys().saturating_mul(150));
        if c_res != b_res {
            return c_res > b_res;
        }
        return cand.actions.len() < best.actions.len();
    }
    let c_prog = (
        cand.bosses_defeated_count,
        cand.exp_monsters_killed,
        cand.seeds_collected,
        cand.rooms_reached,
    );
    let b_prog = (
        best.bosses_defeated_count,
        best.exp_monsters_killed,
        best.seeds_collected,
        best.rooms_reached,
    );
    if c_prog != b_prog {
        return c_prog > b_prog;
    }
    let c_eff = (cand.hp as i64) + (cand.hp_pool as i64);
    let b_eff = (best.hp as i64) + (best.hp_pool as i64);
    if c_eff != b_eff {
        return c_eff > b_eff;
    }
    cand.total_keys() > best.total_keys()
}

/// Pareto dominance check within the same `(cleared_blockers, done_events, declined_ability_doors, regime_flag)` bucket.
#[inline]
fn pareto_dominates(a: &MacroState, b: &MacroState) -> bool {
    ((a.hp as i64) + (a.hp_pool as i64)) >= ((b.hp as i64) + (b.hp_pool as i64))
        && a.hp >= b.hp
        && a.max_hp >= b.max_hp
        && a.mp >= b.mp
        && a.atk >= b.atk
        && a.def >= b.def
        && a.mdef >= b.mdef
        && a.spd >= b.spd
        && a.keys[0] >= b.keys[0]
        && a.keys[1] >= b.keys[1]
        && a.keys[2] >= b.keys[2]
        && a.keys[3] >= b.keys[3]
        && a.blood_point >= b.blood_point
        && a.soul_solvent_count >= b.soul_solvent_count
        && a.mana_core_refills >= b.mana_core_refills
}

#[derive(Clone, Copy, PartialEq, Eq, Hash)]
struct ParetoBucketKey {
    cleared_blockers: FixedBitSet<BLOCKER_WORDS>,
    declined_ability_doors: FixedBitSet<ABILITY_WORDS>,
    /// Bit 0: weiya (`hp > max_hp * weiya_hp_threshold`), Bit 1: fuchou (`hp*2 < max_hp`)
    regime_flag: u8,
    /// Distinguish chipped monsters so states mid-chip aren't conflated
    damaged_count: u8,
}

#[inline]
fn is_weiya_active(world: &MacroWorld, hp: i32, max_hp: i32) -> bool {
    let thresh = world.initial_hero.combat_spec.weiya_hp_threshold;
    if (thresh - 0.50).abs() <= 1e-9 {
        (hp as i64) * 2 > (max_hp as i64)
    } else {
        (hp as f64) > (max_hp as f64) * thresh
    }
}

#[inline]
fn weiya_target_hp(world: &MacroWorld, max_hp: i32) -> i32 {
    let thresh = world.initial_hero.combat_spec.weiya_hp_threshold;
    if (thresh - 0.50).abs() <= 1e-9 {
        (max_hp / 2) + 1
    } else {
        (((max_hp as f64) * thresh).floor() as i32) + 1
    }
}

#[inline]
fn state_regime_flag(world: &MacroWorld, s: &MacroState) -> u8 {
    let mut f = 0u8;
    if is_weiya_active(world, s.hp, s.max_hp) {
        f |= 1;
    }
    if (s.hp as i64) * 2 < (s.max_hp as i64) {
        f |= 2;
    }
    f
}

/// Compute `(pot_sum, cap_hp_no_bp, cap_hp_full)` from reachable uncollected floor HP potions,
/// `hp_pool`, and optional BP / `魂水溶剂`.
#[inline]
fn compute_healable_hp_caps(
    world: &MacroWorld,
    state: &MacroState,
    frontier: &FrontierData,
) -> (i32, i32, i32) {
    let mut pot_sum = 0i32;
    if !world.initial_hero.has_blood_pool {
        for &feid in &frontier.free_eids {
            if state.done_events.get(feid as usize) {
                continue;
            }
            if let NonBlockerEvent::Consumable(c) = world.non_blocker_by_eid(feid) {
                if c.ctype == ConsumableType::Hp {
                    let eff = ((c.value as f64) * world.initial_hero.hp_get_mult + 1e-9).floor()
                        as i32;
                    if eff > 0 {
                        pot_sum = pot_sum.saturating_add(eff);
                    }
                }
            }
        }
    }
    let fill_target =
        (((state.max_hp.max(0) as f64) * world.config.blood_pool_fill_ratio.clamp(0.0, 1.0))
            as i32)
            .max(0);
    let upper_cap = if world.initial_hero.has_blood_pool {
        fill_target
    } else {
        state.max_hp
    };
    let cap_no_bp = state
        .hp
        .max(state.hp.saturating_add(state.hp_pool).saturating_add(pot_sum).min(upper_cap));

    let (max_bp, heal_pct, _) = soul_water_params(state.soul_water_level);
    let bp_total = state
        .blood_point
        .saturating_add(state.soul_solvent_count.saturating_mul(max_bp));
    let bp_heal_each = ((state.max_hp as f64) * heal_pct).floor() as i32;
    let bp_add = bp_total.saturating_mul(bp_heal_each.max(0));
    let cap_full = cap_no_bp.max(
        state
            .hp
            .saturating_add(state.hp_pool)
            .saturating_add(pot_sum)
            .saturating_add(bp_add)
            .min(upper_cap),
    );
    (pot_sum, cap_no_bp, cap_full)
}

/// Emit exact legal healing actions (`BloodPoolHeal` -> `PickupHp` -> optional `BloodHeal`/`UseSoulSolvent`)
/// until `state.hp >= target_hp` or no legal heal remains.
fn heal_state_to_target(
    world: &MacroWorld,
    mut state: MacroState,
    target_hp: i32,
    allow_bp: bool,
) -> MacroState {
    let max_total = world.config.max_steps;
    let mut guard = 0usize;
    while state.hp < target_hp && state.actions.len() < max_total && guard < 24 {
        guard += 1;
        let fr = compute_frontier(world, &state.cleared_blockers);
        let fill_target =
            (((state.max_hp.max(0) as f64) * world.config.blood_pool_fill_ratio.clamp(0.0, 1.0))
                as i32)
                .max(0);
        if state.hp_pool > 0 && state.hp < fill_target {
            if let Some(nxt) = apply_macro_action(world, &state, &fr, &MacroAction::BloodPoolHeal) {
                state = nxt;
                continue;
            }
        }
        if !world.initial_hero.has_blood_pool && state.hp < state.max_hp {
            let need = (target_hp - state.hp).max(1);
            let missing = (state.max_hp - state.hp).max(1);
            let mut best_fit: Option<(i32, i32, i32, u16)> = None;
            for &feid in &fr.free_eids {
                if state.done_events.get(feid as usize) {
                    continue;
                }
                if let NonBlockerEvent::Consumable(c) = world.non_blocker_by_eid(feid) {
                    if c.ctype == ConsumableType::Hp {
                        let eff = ((c.value as f64) * world.initial_hero.hp_get_mult + 1e-9).floor()
                            as i32;
                        if eff <= 0 {
                            continue;
                        }
                        let gain = eff.min(missing);
                        let overflow = (eff - missing).max(0);
                        // Priority: (0) reaches need with 0 overflow, (1) largest 0-overflow step, (2) reaches need w/ min overflow, (3) largest gain
                        let key = if gain >= need && overflow == 0 {
                            (0, gain - need, overflow, feid)
                        } else if overflow == 0 {
                            (1, -gain, 0, feid)
                        } else if gain >= need {
                            (2, overflow, gain - need, feid)
                        } else {
                            (3, overflow, -gain, feid)
                        };
                        if best_fit.map_or(true, |b| key < b) {
                            best_fit = Some(key);
                        }
                    }
                }
            }
            if let Some((_, _, _, eid)) = best_fit {
                if let Some(nxt) =
                    apply_macro_action(world, &state, &fr, &MacroAction::PickupHp { eid })
                {
                    state = nxt;
                    continue;
                }
            }
        }
        if allow_bp && state.hp < fill_target {
            if state.blood_point > 0 {
                if let Some(nxt) = apply_macro_action(world, &state, &fr, &MacroAction::BloodHeal) {
                    state = nxt;
                    continue;
                }
            } else if state.soul_solvent_count > 0 {
                if let Some(nxt) =
                    apply_macro_action(world, &state, &fr, &MacroAction::UseSoulSolvent)
                {
                    state = nxt;
                    continue;
                }
            }
        }
        break;
    }
    state
}

/// Apply an already-evaluated battle outcome without re-running `simulate_universal_battle`.
fn apply_battle_precomputed(
    world: &MacroWorld,
    state: &MacroState,
    frontier: &FrontierData,
    eid: u16,
    q_casts: u8,
    recorded_loss: i32,
    new_hp: i32,
    new_pool: i32,
    new_mp: i32,
    new_mc: i32,
) -> MacroState {
    let m = &world.monsters[eid as usize];
    let mut nxt = state.clone();
    decline_openable_ability_doors(world, &mut nxt, frontier);
    nxt.hp = new_hp;
    nxt.hp_pool = new_pool;
    nxt.mp = new_mp;
    nxt.mana_core_refills = new_mc;
    nxt.cleared_blockers.set(eid as usize);
    nxt.done_events.set(eid as usize);
    nxt.remove_damage_dealt(eid);
    nxt.exp = nxt.exp.saturating_add(m.exp);
    nxt.gold = nxt.gold.saturating_add(m.gold);
    if m.is_exp_monster {
        nxt.exp_monsters_killed += 1;
    }
    if m.is_boss {
        nxt.bosses_defeated_count += 1;
    }
    check_phase3_boss_executions(world, &mut nxt);
    nxt.exchange_dirs_mask = 0;
    nxt.consecutive_exchanges = 0;
    nxt.actions.push(MacroAction::Battle {
        eid,
        q_casts,
        hp_loss: recorded_loss,
    });
    nxt
}

/// Ultra-fast ZERO-COMBAT deterministic closure run on every generated child before scoring:
/// 1) `CollectFree` (free keys/gems/seeds/solvents/MP + HP with blood pool + free 0-key doors)
/// 2) `BloodPoolHeal` (0-cost R-key withdrawal up to `blood_pool_fill_ratio`)
/// 3) Zero-overflow `PickupHp` when `!has_blood_pool` (C1) and `hp <= 70% max_hp` (keeps 【威压】 & survival without wasting potion HP!)
fn close_free_only(world: &MacroWorld, mut state: MacroState) -> MacroState {
    let max_total = world.config.max_steps;
    let mut local_steps = 0usize;
    while state.actions.len() < max_total && local_steps < 64 {
        local_steps += 1;
        let fr = compute_frontier(world, &state.cleared_blockers);
        state.rooms_reached = fr.rooms_reached;

        if has_collectible_free(world, &state, &fr) {
            if let Some(nxt) = apply_collect_free(world, &state) {
                state = nxt;
                continue;
            }
        }

        let fill_target =
            (((state.max_hp.max(0) as f64) * world.config.blood_pool_fill_ratio.clamp(0.0, 1.0))
                as i32)
                .max(0);
        if state.hp_pool > 0 && state.hp < fill_target {
            if let Some(nxt) =
                apply_macro_action(world, &state, &fr, &MacroAction::BloodPoolHeal)
            {
                state = nxt;
                continue;
            }
        }

        if !world.initial_hero.has_blood_pool && (state.hp as i64) * 2 <= (state.max_hp as i64) {
            let missing = state.max_hp - state.hp;
            let mut best_zero_ovf: Option<(i32, u16)> = None; // (largest gain with 0 overflow)
            for &feid in &fr.free_eids {
                if state.done_events.get(feid as usize) {
                    continue;
                }
                if let NonBlockerEvent::Consumable(c) = world.non_blocker_by_eid(feid) {
                    if c.ctype == ConsumableType::Hp {
                        let eff_val =
                            ((c.value as f64) * world.initial_hero.hp_get_mult + 1e-9).floor()
                                as i32;
                        if eff_val > 0 && eff_val <= missing {
                            if best_zero_ovf.map_or(true, |(bv, be)| {
                                eff_val > bv || (eff_val == bv && feid < be)
                            }) {
                                best_zero_ovf = Some((eff_val, feid));
                            }
                        }
                    }
                }
            }
            if let Some((_, eid)) = best_zero_ovf {
                if let Some(nxt) =
                    apply_macro_action(world, &state, &fr, &MacroAction::PickupHp { eid })
                {
                    state = nxt;
                    continue;
                }
            }
        }

        break;
    }
    state
}

/// Full deterministic closure run on surviving beam states: `close_free_only` + safe 0-loss battle sweep
/// while preserving dead-end 0-loss mobs as `+1 MP` batteries when `has_blood_slash` & `mp == max_mp`!
fn close_deterministic(world: &MacroWorld, mut state: MacroState) -> MacroState {
    let max_total = world.config.max_steps;
    let mut local_steps = 0usize;
    while state.actions.len() < max_total && local_steps < 128 {
        local_steps += 1;
        state = close_free_only(world, state);
        if state.actions.len() >= max_total {
            break;
        }
        let fr = compute_frontier(world, &state.cleared_blockers);
        state.rooms_reached = fr.rooms_reached;

        // Only auto-sweep safe 0-loss kills when no openable pure-ability door is pending!
        let mut has_openable_abil = false;
        for &deid in &fr.front_doors {
            let d = world.door_by_eid(deid);
            if d.is_pure_ability_door
                && d.ability_door_bit >= 0
                && !state.declined_ability_doors.get(d.ability_door_bit as usize)
                && can_open_door_now(&state, d)
            {
                has_openable_abil = true;
                break;
            }
        }
        if has_openable_abil {
            break;
        }

        let has_q_priority_frontier = world.initial_hero.has_blood_slash
            && fr.front_monsters.iter().any(|&id| {
                let mm = &world.monsters[id as usize];
                !mm.enemy.is_allied
                    && !mm.enemy.is_unbeatable_melee
                    && !mm.enemy.has_immune_map_dmg
                    && !mm.enemy.has_undying
                    && (mm.aura_max_hp_bonus > 0.0
                        || mm.aura_atk_bonus > 0.0
                        || mm.is_boss
                        || mm.enemy.has_bone_harvest)
            });

        let mut room_ctxs: FxHashMap<u16, LiveRoomCtx> = FxHashMap::default();
        let mut best_zero: Option<(f64, u16, i32, i32, i32, i32)> = None;
        for &meid in &fr.front_monsters {
            let m = &world.monsters[meid as usize];
            if m.enemy.is_allied || m.enemy.is_unbeatable_melee {
                continue;
            }
            let rctx = room_ctxs
                .entry(m.room_idx)
                .or_insert_with(|| compute_live_room_ctx(world, &state, m.room_idx));
            if m.is_remnant && !m.enemy.has_bone_harvest && rctx.bone_harvest_boss_alive {
                continue;
            }
            let post_mp_nonneg = !(m.enemy.has_corrupt_heart
                && (rctx.ether_drain_active || m.enemy.has_ether_drain));
            if let Some((loss, nhp, npool, nmp, nmc)) =
                evaluate_monster_battle(world, &state, rctx, meid, 0)
            {
                if loss == 0 && post_mp_nonneg {
                    let is_aura_or_boss =
                        m.aura_max_hp_bonus > 0.0 || m.aura_atk_bonus > 0.0 || m.is_boss;
                    let unlocks = is_aura_or_boss
                        || world.blocker_unlocks_progress(
                            meid,
                            &state.cleared_blockers,
                            &state.done_events,
                            &fr,
                        );
                    // Preserve dead-end 0-loss mobs as +1 MP batteries when hero has Q and MP is full (or no Q target needs recharge)
                    let allow_dead_end = !world.initial_hero.has_blood_slash
                        || (has_q_priority_frontier && state.mp < state.max_mp);
                    if !unlocks && !allow_dead_end {
                        continue;
                    }
                    let uval = world.blocker_unlock_value_live(
                        meid,
                        &state.cleared_blockers,
                        &state.done_events,
                        &fr.visited,
                    );
                    let prio = uval * 3.0
                        + if unlocks { 120.0 } else { 0.0 }
                        + if m.aura_max_hp_bonus > 0.0 || m.aura_atk_bonus > 0.0 {
                            160.0
                        } else {
                            0.0
                        }
                        + if m.is_boss { 700.0 } else { 0.0 }
                        + if m.is_exp_monster { 35.0 } else { 0.0 };
                    if best_zero.map_or(true, |(bp, be, _, _, _, _)| {
                        prio > bp || (prio == bp && meid < be)
                    }) {
                        best_zero = Some((prio, meid, nhp, npool, nmp, nmc));
                    }
                }
            }
        }

        if let Some((_, meid, nhp, npool, nmp, nmc)) = best_zero {
            state = apply_battle_precomputed(world, &state, &fr, meid, 0, 0, nhp, npool, nmp, nmc);
            continue;
        }

        break;
    }
    state
}

/// Expand a single beam state into candidate successor states.
fn expand_state(
    world: &MacroWorld,
    state: &MacroState,
    frontier: &FrontierData,
    pruned_counter: &AtomicU64,
) -> Vec<MacroState> {
    let mut out = Vec::new();
    if state.actions.len() >= world.config.max_steps {
        return out;
    }

    // 1. Evaluate frontier battles ONCE per monster (zero duplicate combat sims!)
    let mut room_ctxs: FxHashMap<u16, LiveRoomCtx> = FxHashMap::default();
    let mut battle_cands: Vec<(f64, u16, u8, i32, i32, i32, i32, i32)> = Vec::new();
    let mut has_lethal_frontier = false;
    let mut has_priority_q_target = false;
    let mut q_chip_cands: Vec<(f64, u16)> = Vec::new();
    let hp_unit = (world.initial_hero.max_hp.max(1000) as f64) / 1000.0;

    for &meid in &frontier.front_monsters {
        let m = &world.monsters[meid as usize];
        if m.enemy.is_allied || m.enemy.is_unbeatable_melee {
            continue;
        }
        let rctx = room_ctxs
            .entry(m.room_idx)
            .or_insert_with(|| compute_live_room_ctx(world, state, m.room_idx));

        let unlock_val = world.blocker_unlock_value_live(
            meid,
            &state.cleared_blockers,
            &state.done_events,
            &frontier.visited,
        );
        let is_aura = m.aura_max_hp_bonus > 0.0 || m.aura_atk_bonus > 0.0;
        let aura_bonus = if is_aura { 240.0 } else { 0.0 };
        let boss_bonus = if m.is_boss { 750.0 } else { 0.0 };
        let exp_bonus = if m.is_exp_monster { 35.0 } else { 0.0 };
        let remnant_pen =
            if m.is_remnant && !m.enemy.has_bone_harvest && rctx.bone_harvest_boss_alive {
                -500.0
            } else {
                0.0
            };
        let is_priority_q = is_aura || m.is_boss || m.enemy.has_bone_harvest;
        if is_priority_q && !m.enemy.has_immune_map_dmg && !m.enemy.has_undying {
            has_priority_q_target = true;
        }

        let melee_res = evaluate_monster_battle(world, state, rctx, meid, 0);
        if let Some((loss, nhp, npool, nmp, nmc)) = melee_res {
            let norm_loss = (loss as f64) / hp_unit;
            let mut prio =
                unlock_val * 3.5 + aura_bonus + boss_bonus + exp_bonus + remnant_pen - norm_loss * 1.6;
            let unlocks = is_aura
                || m.is_boss
                || world.blocker_unlocks_progress(
                    meid,
                    &state.cleared_blockers,
                    &state.done_events,
                    frontier,
                );
            if loss == 0 && unlocks {
                prio += 260.0;
            } else if !unlocks && world.initial_hero.has_blood_slash {
                if has_priority_q_target && state.mp < state.max_mp - 1 && (loss as f64) <= 250.0 * hp_unit {
                    prio += 320.0;
                } else {
                    prio -= 320.0;
                }
            }
            battle_cands.push((prio, meid, 0, loss, nhp, npool, nmp, nmc));
        } else {
            has_lethal_frontier = true;
        }

        if world.config.enable_q_skill
            && world.initial_hero.has_blood_slash
            && state.mp >= 2
            && !m.enemy.has_immune_map_dmg
            && !m.enemy.has_undying
        {
            let eff_mp = state
                .mp
                .saturating_add(state.mana_core_refills.max(0).saturating_mul(8));
            let max_q = ((eff_mp / 2).min(5)) as u8;
            let melee_loss = melee_res.map(|x| x.0).unwrap_or(i32::MAX / 2);
            // Dynamic marginal MP valuation: cheap near cap (prevent overflow), precious when scarce!
            let mp_save_per_cast = if state.mp >= state.max_mp - 1 {
                (60.0 * hp_unit) as i32
            } else if state.mp * 10 >= state.max_mp * 6 {
                (170.0 * hp_unit) as i32
            } else {
                (340.0 * hp_unit) as i32
            };
            let mp_pen_per_cast = (mp_save_per_cast as f64) / hp_unit * 0.85;
            let mut best_q: Option<(u8, i32, i32, i32, i32, i32)> = None;
            for qc in 1..=max_q {
                if let Some((qnet, nhp, npool, nmp, nmc)) =
                    evaluate_monster_battle(world, state, rctx, meid, qc)
                {
                    let saved = melee_loss.saturating_sub(qnet);
                    if (melee_res.is_none() || saved >= mp_save_per_cast * (qc as i32))
                        && best_q.map_or(true, |(_, bl, _, _, _, _)| qnet < bl)
                    {
                        best_q = Some((qc, qnet, nhp, npool, nmp, nmc));
                    }
                }
            }
            if let Some((qc, qnet, nhp, npool, nmp, nmc)) = best_q {
                let norm_q = (qnet as f64) / hp_unit;
                let prio = unlock_val * 3.5 + aura_bonus + boss_bonus + exp_bonus + remnant_pen
                    - norm_q * 1.6
                    - (qc as f64) * mp_pen_per_cast;
                battle_cands.push((prio, meid, qc, qnet, nhp, npool, nmp, nmc));
            }
            // Allow ChipQ on lethal targets OR survivable high-loss aura holders/bosses/bone-harvest elites!
            let high_loss_survivable = melee_res.map_or(false, |(l, _, _, _, _)| {
                (l as f64) > (250.0 * hp_unit).min((state.max_hp as f64) * 0.15)
            });
            if (melee_res.is_none() && (is_priority_q || unlock_val > 5.0))
                || (high_loss_survivable && is_priority_q)
            {
                let ch_bon = if state.get_damage_dealt(meid).is_some() {
                    300.0
                } else {
                    0.0
                };
                q_chip_cands.push((unlock_val * 2.0 + aura_bonus * 2.0 + boss_bonus + ch_bon, meid));
            }
        }
    }

    battle_cands.sort_by(|a, b| {
        b.0.partial_cmp(&a.0)
            .unwrap_or(Ordering::Equal)
            .then(a.1.cmp(&b.1))
            .then(a.2.cmp(&b.2))
    });

    let mut battles_taken = 0usize;
    let mut seen_battle_eids: FxHashSet<(u16, u8)> = FxHashSet::default();
    for &(_, eid, q_casts, loss, nhp, npool, nmp, nmc) in &battle_cands {
        if battles_taken >= world.config.max_branch_battles {
            break;
        }
        if !seen_battle_eids.insert((eid, q_casts)) {
            continue;
        }
        let nxt =
            apply_battle_precomputed(world, state, frontier, eid, q_casts, loss, nhp, npool, nmp, nmc);
        out.push(nxt);
        battles_taken += 1;
    }

    // Standalone Q-chip targets on tough aura holders/bosses/progression blockers
    if !q_chip_cands.is_empty() {
        q_chip_cands.sort_by(|a, b| {
            b.0.partial_cmp(&a.0)
                .unwrap_or(Ordering::Equal)
                .then(a.1.cmp(&b.1))
        });
        for &(_, meid) in q_chip_cands.iter().take(2) {
            if let Some(nxt) = apply_macro_action(
                world,
                state,
                frontier,
                &MacroAction::ChipQ {
                    eid: meid,
                    damage: 0,
                    heal: 0,
                },
            ) {
                out.push(nxt);
            }
        }
    }

    // 2. Evaluate frontier doors (visited-aware + redundant loop-door pruning + symmetric cheaper-entry guard!)
    let mut door_cands: Vec<(f64, u16, bool)> = Vec::new();
    let mut key_deficit = [0i32; 4];

    for &deid in &frontier.front_doors {
        let d = world.door_by_eid(deid);
        if world.config.enable_ability_door_pruning
            && d.is_pure_ability_door
            && d.ability_door_bit >= 0
            && state.declined_ability_doors.get(d.ability_door_bit as usize)
        {
            pruned_counter.fetch_add(1, AtomicOrdering::Relaxed);
            continue;
        }
        // Strictly prune redundant loop-closing key doors whose entire neighborhood is already visited!
        if world.is_redundant_loop_door(deid, state, frontier) {
            continue;
        }
        let (has_cheaper_sym, cheaper_openable_now) =
            world.has_cheaper_symmetric_entry(deid, state, frontier);
        if has_cheaper_sym && (cheaper_openable_now || !battle_cands.is_empty()) {
            continue;
        }
        let sym_pen = if has_cheaper_sym {
            -8000.0
        } else if d.is_symmetric_entry && d.key_item_id >= 2 {
            -900.0
        } else {
            0.0
        };

        let unlock_val = world.blocker_unlock_value_live(
            deid,
            &state.cleared_blockers,
            &state.done_events,
            &frontier.visited,
        );
        let prog_bonus = if d.is_progression_door { 320.0 } else { 0.0 }
            + if d.is_key_pocket_door { 150.0 } else { 0.0 };
        let slot = if d.key_item_id >= 1 && d.key_item_id <= 4 {
            Some((d.key_item_id - 1) as usize)
        } else {
            None
        };
        if let Some(s) = slot {
            if state.keys[s] >= d.key_cost {
                let key_pen = (d.key_cost as f64)
                    * match d.key_item_id {
                        1 => 14.0,
                        2 => 32.0,
                        3 => 10.0,
                        _ => 16.0,
                    };
                let abil_bonus = if d.is_pure_ability_door { 25.0 } else { 0.0 };
                door_cands.push((
                    unlock_val * 2.5 + prog_bonus + abil_bonus - key_pen + sym_pen,
                    deid,
                    false,
                ));
            } else {
                key_deficit[s] = key_deficit[s].max(d.key_cost - state.keys[s]);
                let (bp_ok, _) = can_open_door_with_bp(
                    state.soul_water_level,
                    d.key_item_id,
                    d.key_cost,
                    state.blood_point,
                );
                if bp_ok {
                    door_cands.push((unlock_val * 2.0 + prog_bonus - 50.0 + sym_pen, deid, true));
                }
            }
        }
    }

    door_cands.sort_by(|a, b| {
        b.0.partial_cmp(&a.0)
            .unwrap_or(Ordering::Equal)
            .then(a.1.cmp(&b.1))
    });
    for &(_, deid, use_bp) in door_cands.iter().take(world.config.max_branch_doors) {
        if let Some(nxt) =
            apply_macro_action(world, state, frontier, &MacroAction::OpenDoor { eid: deid, use_bp })
        {
            out.push(nxt);
        }
    }

    // 3. HP potion pickup when `!has_blood_pool` (C1_Relic) — include 【威压】 lift option!
    let (pot_sum, _, _) = compute_healable_hp_caps(world, state, frontier);
    let weiya_need = if world.initial_hero.has_blood_slash
        && !is_weiya_active(world, state.hp, state.max_hp)
        && (has_priority_q_target || state.mp >= 2)
    {
        (weiya_target_hp(world, state.max_hp) - state.hp).max(0)
    } else {
        0
    };
    if !world.initial_hero.has_blood_pool && state.hp < state.max_hp {
        let missing = state.max_hp - state.hp;
        let mut best_fit: Option<(i32, i32, u16)> = None;
        let mut biggest: Option<(i32, u16)> = None;
        let mut weiya_fit: Option<(i32, i32, u16)> = None;
        for &feid in &frontier.free_eids {
            if state.done_events.get(feid as usize) {
                continue;
            }
            if let NonBlockerEvent::Consumable(c) = world.non_blocker_by_eid(feid) {
                if c.ctype == ConsumableType::Hp {
                    let eff_val = ((c.value as f64) * world.initial_hero.hp_get_mult + 1e-9).floor()
                        as i32;
                    let gain = eff_val.min(missing);
                    let overflow = (eff_val - missing).max(0);
                    let key = (overflow, -gain, feid);
                    if best_fit.map_or(true, |b| key < b) {
                        best_fit = Some(key);
                    }
                    if biggest.map_or(true, |b| eff_val > b.0) {
                        biggest = Some((eff_val, feid));
                    }
                    if weiya_need > 0 && gain >= weiya_need {
                        let wkey = (overflow, gain - weiya_need, feid);
                        if weiya_fit.map_or(true, |b| wkey < b) {
                            weiya_fit = Some(wkey);
                        }
                    }
                }
            }
        }
        let mut picked_hp = Vec::new();
        if let Some((_, _, eid)) = best_fit {
            picked_hp.push(eid);
        }
        if let Some((_, _, eid)) = weiya_fit {
            if !picked_hp.contains(&eid) {
                picked_hp.push(eid);
            }
        }
        if let Some((_, eid)) = biggest {
            if !picked_hp.contains(&eid) {
                picked_hp.push(eid);
            }
        }
        for eid in picked_hp {
            if let Some(nxt) =
                apply_macro_action(world, state, frontier, &MacroAction::PickupHp { eid })
            {
                out.push(nxt);
            }
        }
    }

    // 4. Blood heal (`F` key) & `魂水溶剂` refill — allow whenever free floor potions alone
    // cannot reach `fill_target` and survival / urgent combat / 【威压】 needs HP!
    let fill_target =
        (((state.max_hp.max(0) as f64) * world.config.blood_pool_fill_ratio.clamp(0.0, 1.0))
            as i32)
            .max(0);
    let pots_insufficient = world.initial_hero.has_blood_pool
        || state.hp.saturating_add(pot_sum) < fill_target;
    let need_bp_heal = pots_insufficient
        && state.hp < fill_target
        && (out.is_empty()
            || (battles_taken == 0 && has_lethal_frontier)
            || state.hp * 100 <= fill_target * 45
            || (has_priority_q_target && weiya_need > pot_sum));
    if need_bp_heal && state.blood_point > 0 {
        if let Some(nxt) = apply_macro_action(world, state, frontier, &MacroAction::BloodHeal) {
            out.push(nxt);
        }
    }
    if need_bp_heal && state.soul_solvent_count > 0 && state.blood_point == 0 {
        if let Some(nxt) = apply_macro_action(world, state, frontier, &MacroAction::UseSoulSolvent) {
            out.push(nxt);
        }
    }

    // 5. Per-map key exchange (`C4`/`C6` ONLY when NPC reachable + unmet frontier deficit + anti-ping-pong)
    if world.key_exchange.allows_arbitrary_exchange
        && frontier.npc_reachable
        && state.consecutive_exchanges < 4
    {
        for (ridx, rule) in world.key_exchange.rules.iter().enumerate() {
            let give_slot = (rule.give_key_id - 1) as usize;
            let recv_slot = (rule.recv_key_id - 1) as usize;
            if give_slot >= 4 || recv_slot >= 4 {
                continue;
            }
            if state.keys[give_slot] < rule.give_count {
                continue;
            }
            if key_deficit[recv_slot] <= 0 {
                continue;
            }
            let rev_bit = ((rule.recv_key_id - 1) * 4 + (rule.give_key_id - 1)) as u32;
            if (state.exchange_dirs_mask & (1u32 << rev_bit)) != 0 {
                continue;
            }
            if let Some(nxt) = apply_macro_action(
                world,
                state,
                frontier,
                &MacroAction::KeyExchange {
                    rule_idx: ridx as u8,
                },
            ) {
                out.push(nxt);
            }
        }
    }

    // Apply fast zero-combat free/blood-pool closure to every generated child so OpenDoor
    // immediately gets credit for gems/keys/rooms behind the door before beam scoring!
    out.into_iter()
        .map(|child| close_free_only(world, child))
        .collect()
}

#[derive(Clone, Debug)]
pub struct MacroSearchResult {
    pub map_id: String,
    pub status: String,
    pub victory: bool,
    pub exp_monsters_killed: usize,
    pub exp_monsters_total: usize,
    pub seeds_collected: usize,
    pub seeds_total: usize,
    pub bosses_defeated: Vec<String>,
    pub remaining_hp: i32,
    pub max_hp: i32,
    pub hp_pool: i32,
    pub remaining_keys: [i32; 4],
    pub total_remaining_keys: i64,
    pub steps: usize,
    pub states_expanded: usize,
    pub max_depth: usize,
    pub elapsed_ms: f64,
    pub pruned_late_ability_doors: usize,
    pub rust_replay_valid: bool,
    pub actions: Vec<MacroAction>,
}

/// Internal deterministic replay check in Rust.
pub fn verify_rust_replay(world: &MacroWorld, actions: &[MacroAction], expected: &MacroState) -> bool {
    let mut cur = MacroState::from_world(world);
    let state_valid = |s: &MacroState| -> bool {
        s.hp > 0
            && s.max_hp > 0
            && s.hp_pool >= 0
            && s.mp >= 0
            && s.blood_point >= 0
            && s.keys.iter().all(|&k| k >= 0)
    };
    if !state_valid(&cur) {
        return false;
    }
    for act in actions {
        let fr = compute_frontier(world, &cur.cleared_blockers);
        let Some(nxt) = apply_macro_action(world, &cur, &fr, act) else {
            return false;
        };
        if !state_valid(&nxt) {
            return false;
        }
        cur = nxt;
    }
    state_valid(&cur)
        && cur.hp == expected.hp
        && cur.max_hp == expected.max_hp
        && cur.hp_pool == expected.hp_pool
        && cur.keys == expected.keys
        && cur.exp_monsters_killed == expected.exp_monsters_killed
        && cur.seeds_collected == expected.seeds_collected
}

#[derive(Clone, Copy)]
struct RolloutPolicy {
    loss_weight: f64,
    key_cost_weight: f64,
    prog_door_bonus: f64,
    q_save_min: i32,
    chip_aura_first: bool,
    open_ability_early: bool,
    allow_bp_lookahead: bool,
    preserve_batteries: bool,
    exact_door_lookahead: bool,
}

const ROLLOUT_POLICIES: &[RolloutPolicy] = &[
    // Balanced + MP-battery + aura Q-chip + healable-HP lookahead
    RolloutPolicy { loss_weight: 2.0, key_cost_weight: 1.0, prog_door_bonus: 260.0, q_save_min: 35, chip_aura_first: true, open_ability_early: false, allow_bp_lookahead: true, preserve_batteries: true, exact_door_lookahead: false },
    // MP-conserving exact-door-lookahead policies (high q_save_min threshold — preserve MP for aura holders / bosses / elites; mirrors _PY_ROLLOUT_POLICIES)
    RolloutPolicy { loss_weight: 2.0, key_cost_weight: 1.0, prog_door_bonus: 300.0, q_save_min: 300, chip_aura_first: true, open_ability_early: true, allow_bp_lookahead: true, preserve_batteries: true, exact_door_lookahead: true },
    RolloutPolicy { loss_weight: 2.0, key_cost_weight: 1.5, prog_door_bonus: 320.0, q_save_min: 250, chip_aura_first: true, open_ability_early: false, allow_bp_lookahead: true, preserve_batteries: true, exact_door_lookahead: true },
    RolloutPolicy { loss_weight: 2.0, key_cost_weight: 2.5, prog_door_bonus: 420.0, q_save_min: 350, chip_aura_first: true, open_ability_early: false, allow_bp_lookahead: true, preserve_batteries: true, exact_door_lookahead: true },
    RolloutPolicy { loss_weight: 3.5, key_cost_weight: 1.5, prog_door_bonus: 320.0, q_save_min: 25, chip_aura_first: true, open_ability_early: false, allow_bp_lookahead: true, preserve_batteries: true, exact_door_lookahead: false },
    RolloutPolicy { loss_weight: 1.2, key_cost_weight: 2.2, prog_door_bonus: 400.0, q_save_min: 45, chip_aura_first: true, open_ability_early: false, allow_bp_lookahead: true, preserve_batteries: true, exact_door_lookahead: false },
    RolloutPolicy { loss_weight: 5.0, key_cost_weight: 1.2, prog_door_bonus: 280.0, q_save_min: 15, chip_aura_first: true, open_ability_early: false, allow_bp_lookahead: true, preserve_batteries: true, exact_door_lookahead: false },
    // Early ability-door skim + Q-chip + BP conserve/use variants
    RolloutPolicy { loss_weight: 2.0, key_cost_weight: 0.8, prog_door_bonus: 260.0, q_save_min: 30, chip_aura_first: true, open_ability_early: true, allow_bp_lookahead: true, preserve_batteries: true, exact_door_lookahead: false },
    RolloutPolicy { loss_weight: 3.5, key_cost_weight: 1.2, prog_door_bonus: 350.0, q_save_min: 20, chip_aura_first: true, open_ability_early: true, allow_bp_lookahead: false, preserve_batteries: true, exact_door_lookahead: false },
    // Progression rusher (high room/door priority)
    RolloutPolicy { loss_weight: 1.5, key_cost_weight: 0.6, prog_door_bonus: 550.0, q_save_min: 30, chip_aura_first: true, open_ability_early: false, allow_bp_lookahead: true, preserve_batteries: true, exact_door_lookahead: false },
    RolloutPolicy { loss_weight: 2.5, key_cost_weight: 0.7, prog_door_bonus: 600.0, q_save_min: 20, chip_aura_first: true, open_ability_early: true, allow_bp_lookahead: true, preserve_batteries: false, exact_door_lookahead: false },
    // Ultra key-conserving (only open key-positive / mandatory progression doors first)
    RolloutPolicy { loss_weight: 2.0, key_cost_weight: 3.5, prog_door_bonus: 450.0, q_save_min: 25, chip_aura_first: true, open_ability_early: false, allow_bp_lookahead: true, preserve_batteries: true, exact_door_lookahead: false },
    RolloutPolicy { loss_weight: 4.0, key_cost_weight: 3.0, prog_door_bonus: 500.0, q_save_min: 15, chip_aura_first: true, open_ability_early: false, allow_bp_lookahead: false, preserve_batteries: true, exact_door_lookahead: false },
    // Low-loss farming before opening doors
    RolloutPolicy { loss_weight: 6.0, key_cost_weight: 2.0, prog_door_bonus: 200.0, q_save_min: 10, chip_aura_first: true, open_ability_early: false, allow_bp_lookahead: true, preserve_batteries: true, exact_door_lookahead: false },
    RolloutPolicy { loss_weight: 1.0, key_cost_weight: 1.0, prog_door_bonus: 180.0, q_save_min: 50, chip_aura_first: false, open_ability_early: false, allow_bp_lookahead: true, preserve_batteries: false, exact_door_lookahead: false },
    // High-Q burst & deep aura-chipping policies
    RolloutPolicy { loss_weight: 2.8, key_cost_weight: 1.8, prog_door_bonus: 340.0, q_save_min: 10, chip_aura_first: true, open_ability_early: false, allow_bp_lookahead: true, preserve_batteries: true, exact_door_lookahead: false },
    RolloutPolicy { loss_weight: 1.8, key_cost_weight: 2.6, prog_door_bonus: 380.0, q_save_min: 10, chip_aura_first: true, open_ability_early: true, allow_bp_lookahead: true, preserve_batteries: true, exact_door_lookahead: false },
    RolloutPolicy { loss_weight: 4.5, key_cost_weight: 0.9, prog_door_bonus: 420.0, q_save_min: 20, chip_aura_first: true, open_ability_early: false, allow_bp_lookahead: false, preserve_batteries: true, exact_door_lookahead: false },
    RolloutPolicy { loss_weight: 3.0, key_cost_weight: 2.5, prog_door_bonus: 650.0, q_save_min: 20, chip_aura_first: true, open_ability_early: false, allow_bp_lookahead: true, preserve_batteries: true, exact_door_lookahead: false },
    // Conservative BP (save all BP until late max_hp growth)
    RolloutPolicy { loss_weight: 2.2, key_cost_weight: 1.6, prog_door_bonus: 360.0, q_save_min: 20, chip_aura_first: true, open_ability_early: false, allow_bp_lookahead: false, preserve_batteries: true, exact_door_lookahead: false },
    RolloutPolicy { loss_weight: 1.4, key_cost_weight: 2.8, prog_door_bonus: 520.0, q_save_min: 15, chip_aura_first: true, open_ability_early: true, allow_bp_lookahead: false, preserve_batteries: true, exact_door_lookahead: false },
    RolloutPolicy { loss_weight: 3.2, key_cost_weight: 0.5, prog_door_bonus: 480.0, q_save_min: 25, chip_aura_first: true, open_ability_early: true, allow_bp_lookahead: true, preserve_batteries: true, exact_door_lookahead: false },
    RolloutPolicy { loss_weight: 0.8, key_cost_weight: 1.8, prog_door_bonus: 420.0, q_save_min: 30, chip_aura_first: true, open_ability_early: false, allow_bp_lookahead: true, preserve_batteries: true, exact_door_lookahead: false },
];

/// Evaluate a fight under healable-HP budget `cap_hp` (and optional 【威压】 pre-heal for `q_casts > 0`).
/// Returns `Some((eff_net_loss, raw_hp_need, used_weiya))` where `raw_hp_need < cap_hp` means
/// the fight is survivable after legal pre-healing up to `raw_hp_need + 1`.
fn evaluate_monster_battle_with_cap(
    world: &MacroWorld,
    state: &MacroState,
    rctx: &LiveRoomCtx,
    eid: u16,
    q_casts: u8,
    cap_hp: i32,
    use_weiya_preheal: bool,
) -> Option<(i32, i32, bool)> {
    let m = &world.monsters[eid as usize];
    if m.enemy.is_allied || m.enemy.is_unbeatable_melee {
        return None;
    }
    let hero_spec = state.hero_combat_spec(world, rctx.allied_atk_bonus);
    let near_commander = rctx
        .commander_positions
        .iter()
        .any(|&(cx, cy)| (m.pos.0 - cx).abs().max((m.pos.1 - cy).abs()) <= 3);
    let dmg_dealt = state.get_damage_dealt(eid);
    let res_hp = compute_crystal_res_hp(&m.enemy, rctx.uncollected_gem_totals);
    let enemy_atk_mult = (1.0 - world.initial_hero.enemy_atk_debuff_ratio).max(0.1);

    if q_casts == 0 {
        let enemy_hp_arg = dmg_dealt.map(|d| {
            let eff_max_hp = compute_effective_enemy_max_hp(
                &m.enemy,
                Some(m.enemy.hp),
                rctx.aura_max_hp_bonus,
                rctx.alive_remnants,
                rctx.alive_constructs,
                rctx.alive_water,
                rctx.uncollected_gem_totals,
            );
            eff_max_hp.saturating_sub(d).max(1) - res_hp
        });
        let bctx = UniversalBattleContext {
            enemy_hp: enemy_hp_arg,
            enemy_max_hp: Some(m.enemy.hp),
            aura_max_hp_bonus: rctx.aura_max_hp_bonus,
            aura_atk_bonus: rctx.aura_atk_bonus,
            remnant_kills_on_map: rctx.remnant_kills_on_map,
            alive_remnants_on_map: rctx.alive_remnants,
            alive_ice_on_map: rctx.alive_ice,
            alive_constructs_on_map: rctx.alive_constructs,
            alive_water_on_map: rctx.alive_water,
            near_commander,
            uncollected_gem_totals: rctx.uncollected_gem_totals,
            enemy_atk_mult,
            map_has_mediocrity_evil: rctx.map_has_mediocrity_evil,
            ..UniversalBattleContext::default()
        };
        let loss64 = simulate_universal_battle(&hero_spec, &m.enemy, &bctx)?;
        if loss64 >= cap_hp as i64 {
            return None;
        }
        let loss = loss64 as i32;
        return Some((loss, loss, false));
    }

    if !world.initial_hero.has_blood_slash
        || state.mp < 2
        || m.enemy.has_immune_map_dmg
        || m.enemy.has_undying
        || ((m.enemy.has_mediocrity_evil || rctx.map_has_mediocrity_evil)
            && !hero_spec.has_mastered_awakening)
    {
        return None;
    }

    let eff_max_hp = compute_effective_enemy_max_hp(
        &m.enemy,
        Some(m.enemy.hp),
        rctx.aura_max_hp_bonus,
        rctx.alive_remnants,
        rctx.alive_constructs,
        rctx.alive_water,
        rctx.uncollected_gem_totals,
    );
    let w_target = weiya_target_hp(world, state.max_hp);
    let mut sim_hp = if use_weiya_preheal && !is_weiya_active(world, state.hp, state.max_hp) {
        if cap_hp < w_target {
            return None;
        }
        w_target
    } else {
        state.hp
    };
    let start_hp = sim_hp;
    let mut sim_pool = state.hp_pool;
    let mut sim_ehp = match dmg_dealt {
        None => eff_max_hp,
        Some(d) => eff_max_hp.saturating_sub(d).max(1),
    };
    let mut sim_mp = state.mp;
    let mut sim_mc = state.mana_core_refills;
    let mut total_healed = 0i32;

    for cast_idx in 0..q_casts {
        if sim_mp < 2 {
            return None;
        }
        let (qdmg, qheal) = compute_q_blood_slash_values(&hero_spec, sim_hp, state.max_hp, &m.enemy);
        if qdmg <= 0 {
            return None;
        }
        sim_ehp = (sim_ehp - qdmg).max(0);
        let (nhp, npool) = apply_heal_with_blood_pool(
            sim_hp,
            state.max_hp,
            sim_pool,
            qheal,
            world.initial_hero.has_blood_pool,
            world.config.blood_pool_fill_ratio,
        );
        total_healed = total_healed.saturating_add(nhp.saturating_sub(sim_hp));
        sim_hp = nhp;
        sim_pool = npool;
        let (nmp, nmc) = MacroState::apply_mp_delta_vals(sim_mp, state.max_mp, sim_mc, -2, true);
        sim_mp = nmp;
        sim_mc = nmc;
        if sim_ehp == 0 {
            if cast_idx + 1 < q_casts {
                return None;
            }
            let need = if use_weiya_preheal && !is_weiya_active(world, state.hp, state.max_hp) {
                w_target
            } else {
                0
            };
            return Some((-total_healed, need, use_weiya_preheal));
        }
    }

    let bctx = UniversalBattleContext {
        enemy_hp: Some(sim_ehp - res_hp),
        enemy_max_hp: Some(m.enemy.hp),
        aura_max_hp_bonus: rctx.aura_max_hp_bonus,
        aura_atk_bonus: rctx.aura_atk_bonus,
        remnant_kills_on_map: rctx.remnant_kills_on_map,
        alive_remnants_on_map: rctx.alive_remnants,
        alive_ice_on_map: rctx.alive_ice,
        alive_constructs_on_map: rctx.alive_constructs,
        alive_water_on_map: rctx.alive_water,
        near_commander,
        uncollected_gem_totals: rctx.uncollected_gem_totals,
        enemy_atk_mult,
        map_has_mediocrity_evil: rctx.map_has_mediocrity_evil,
        ..UniversalBattleContext::default()
    };
    let rem_loss64 = simulate_universal_battle(&hero_spec, &m.enemy, &bctx)?;
    let max_post_q_hp = (cap_hp as i64).min(state.max_hp.max(start_hp) as i64) + (total_healed as i64);
    let eff_cap_after_q = max_post_q_hp.min(state.max_hp.max(cap_hp) as i64);
    if rem_loss64 >= eff_cap_after_q {
        return None;
    }
    let rem_loss = rem_loss64 as i32;
    let pre_hp_need = (rem_loss - total_healed).max(0);
    let raw_need = if use_weiya_preheal && !is_weiya_active(world, state.hp, state.max_hp) {
        pre_hp_need.max(w_target)
    } else {
        pre_hp_need
    };
    if raw_need >= cap_hp {
        return None;
    }
    Some((rem_loss - total_healed, raw_need, use_weiya_preheal))
}

/// Depth-2 incremental component BFS preview from clearing frontier blocker `beid`.
/// Returns `(unlock_score, immediate_net_keys_delta, new_rooms_count)`.
fn preview_blocker_unlock_d2(
    world: &MacroWorld,
    state: &MacroState,
    base_visited: &[bool],
    base_rooms: &[u64],
    beid: u16,
) -> (f64, i32, u32) {
    let nc = world.num_comps as u32;
    let total_nodes = world.num_comps + world.num_blockers();
    let start_node = nc + (beid as u32);
    if (start_node as usize) >= total_nodes {
        return (0.0, 0, 0);
    }

    let mut seen_depth: FxHashMap<u32, u8> = FxHashMap::default();
    let mut queue: std::collections::VecDeque<(u32, u8)> = std::collections::VecDeque::with_capacity(32);
    seen_depth.insert(start_node, 0);
    queue.push_back((start_node, 0));

    let mut seen_events: FxHashSet<u16> = FxHashSet::default();
    let mut new_rooms: Vec<u64> = vec![0u64; base_rooms.len()];
    let mut score = 0.0;
    let mut imm_key_gain = 0i32;

    let depth_w = |d: u8| -> f64 {
        match d {
            0 => 1.0,
            1 => 0.52,
            _ => 0.18,
        }
    };

    let mut score_free = |feid: u16, d: u8, score: &mut f64, imm_key_gain: &mut i32| {
        if state.done_events.get(feid as usize) || !seen_events.insert(feid) {
            return;
        }
        let w = depth_w(d);
        match world.non_blocker_by_eid(feid) {
            NonBlockerEvent::Item(it) => {
                if it.is_ability_seed {
                    *score += 1800.0 * (it.count as f64) * w;
                } else {
                    match it.item_id {
                        1 => {
                            *score += 130.0 * (it.count as f64) * w;
                            if d == 0 {
                                *imm_key_gain += it.count;
                            }
                        }
                        2 => {
                            *score += 310.0 * (it.count as f64) * w;
                            if d == 0 {
                                *imm_key_gain += it.count * 2;
                            }
                        }
                        3 => {
                            *score += 460.0 * (it.count as f64) * w;
                            if d == 0 {
                                *imm_key_gain += it.count * 3;
                            }
                        }
                        4 => {
                            *score += 380.0 * (it.count as f64) * w;
                            if d == 0 {
                                *imm_key_gain += it.count * 3;
                            }
                        }
                        98 => *score += 500.0 * (it.count as f64) * w,
                        _ => {}
                    }
                }
            }
            NonBlockerEvent::Consumable(c) => match c.ctype {
                ConsumableType::Atk => *score += (c.value as f64) * 70.0 * w,
                ConsumableType::Def => *score += (c.value as f64) * 65.0 * w,
                ConsumableType::Mdef => *score += (c.value as f64) * 16.0 * w,
                ConsumableType::Spd => *score += (c.value as f64) * 28.0 * w,
                ConsumableType::All => *score += (c.value as f64) * 175.0 * w,
                ConsumableType::HpMax => *score += (c.value as f64) * 0.25 * w,
                ConsumableType::Hp => *score += (c.value as f64) * 0.08 * w,
                ConsumableType::Mp => *score += (c.value as f64) * 18.0 * w,
                _ => {}
            },
        }
    };

    let mut pops = 0usize;
    while let Some((node, d)) = queue.pop_front() {
        pops += 1;
        if pops > 64 {
            break;
        }
        let w = depth_w(d);
        if node < nc {
            let c = &world.comps[node as usize];
            let r = c.room_idx as usize;
            let w_idx = r >> 6;
            if w_idx < base_rooms.len() && (base_rooms[w_idx] & (1u64 << (r & 63))) == 0 {
                let bit = 1u64 << (r & 63);
                if (new_rooms[w_idx] & bit) == 0 {
                    new_rooms[w_idx] |= bit;
                    score += 620.0 * w;
                }
            }
            for &fe in &c.free_events {
                score_free(fe, d, &mut score, &mut imm_key_gain);
            }
            for &dst in &c.static_teleports {
                if (dst as usize) < total_nodes
                    && !base_visited[dst as usize]
                    && seen_depth.get(&dst).map_or(true, |&pd| d < pd)
                {
                    seen_depth.insert(dst, d);
                    queue.push_front((dst, d));
                }
            }
            for &(req, dst) in &c.dynamic_teleports {
                if (req == beid || state.cleared_blockers.get(req as usize))
                    && (dst as usize) < total_nodes
                    && !base_visited[dst as usize]
                    && seen_depth.get(&dst).map_or(true, |&pd| d < pd)
                {
                    seen_depth.insert(dst, d);
                    queue.push_front((dst, d));
                }
            }
            for &nb in &c.adj_blockers {
                if nb == beid {
                    continue;
                }
                let bn = nc + (nb as u32);
                if base_visited[bn as usize] {
                    continue;
                }
                let step_cost = if state.cleared_blockers.get(nb as usize) {
                    0
                } else if (nb as usize) >= world.num_monsters {
                    let dd = world.door_by_eid(nb);
                    if dd.key_item_id == 0 {
                        0
                    } else {
                        1
                    }
                } else {
                    let m = &world.monsters[nb as usize];
                    if m.is_boss {
                        score += 1500.0 * w;
                    } else if m.aura_max_hp_bonus > 0.0 || m.aura_atk_bonus > 0.0 {
                        score += 1400.0 * w;
                    } else if m.enemy.has_bone_harvest {
                        score += 600.0 * w;
                    } else if m.is_exp_monster {
                        score += 18.0 * w;
                    }
                    1
                };
                let nd = d + step_cost;
                if nd <= 2 && seen_depth.get(&bn).map_or(true, |&pd| nd < pd) {
                    seen_depth.insert(bn, nd);
                    if step_cost == 0 {
                        queue.push_front((bn, nd));
                    } else {
                        queue.push_back((bn, nd));
                    }
                }
            }
        } else {
            let cur_beid = (node - nc) as usize;
            let bt = &world.blocker_topo[cur_beid];
            let r = bt.room_idx as usize;
            let w_idx = r >> 6;
            if w_idx < base_rooms.len() && (base_rooms[w_idx] & (1u64 << (r & 63))) == 0 {
                let bit = 1u64 << (r & 63);
                if (new_rooms[w_idx] & bit) == 0 {
                    new_rooms[w_idx] |= bit;
                    score += 620.0 * w;
                }
            }
            for &fe in &bt.free_events {
                score_free(fe, d, &mut score, &mut imm_key_gain);
            }
            for &cid in &bt.adj_comps {
                if !base_visited[cid as usize] && seen_depth.get(&cid).map_or(true, |&pd| d < pd) {
                    seen_depth.insert(cid, d);
                    queue.push_front((cid, d));
                }
            }
            for &dst in &bt.static_teleports {
                if (dst as usize) < total_nodes
                    && !base_visited[dst as usize]
                    && seen_depth.get(&dst).map_or(true, |&pd| d < pd)
                {
                    seen_depth.insert(dst, d);
                    queue.push_front((dst, d));
                }
            }
            for &(req, dst) in &bt.dynamic_teleports {
                if (req == beid || state.cleared_blockers.get(req as usize))
                    && (dst as usize) < total_nodes
                    && !base_visited[dst as usize]
                    && seen_depth.get(&dst).map_or(true, |&pd| d < pd)
                {
                    seen_depth.insert(dst, d);
                    queue.push_front((dst, d));
                }
            }
            for &nb in &bt.adj_blockers {
                if nb == beid {
                    continue;
                }
                let bn = nc + (nb as u32);
                if base_visited[bn as usize] {
                    continue;
                }
                let step_cost = if state.cleared_blockers.get(nb as usize) {
                    0
                } else if (nb as usize) >= world.num_monsters {
                    let dd = world.door_by_eid(nb);
                    if dd.key_item_id == 0 { 0 } else { 1 }
                } else {
                    let m = &world.monsters[nb as usize];
                    if m.is_boss {
                        score += 1500.0 * w;
                    } else if m.aura_max_hp_bonus > 0.0 || m.aura_atk_bonus > 0.0 {
                        score += 1400.0 * w;
                    } else if m.enemy.has_bone_harvest {
                        score += 600.0 * w;
                    } else if m.is_exp_monster {
                        score += 18.0 * w;
                    }
                    1
                };
                let nd = d + step_cost;
                if nd <= 2 && seen_depth.get(&bn).map_or(true, |&pd| nd < pd) {
                    seen_depth.insert(bn, nd);
                    if step_cost == 0 {
                        queue.push_front((bn, nd));
                    } else {
                        queue.push_back((bn, nd));
                    }
                }
            }
        }
    }

    let new_rooms_cnt: u32 = new_rooms.iter().map(|w| w.count_ones()).sum();
    (score, imm_key_gain, new_rooms_cnt)
}

/// Deep, horizon-unbiased rollout under a single strategic policy with bounded depth-2 unlock preview,
/// healable-HP lookahead, 【威压】 pre-heal, symmetric/redundant door guards, and aura/boss Q-chip + MP-battery loops.
fn run_policy_rollout(
    world: &MacroWorld,
    start_state: &MacroState,
    policy: RolloutPolicy,
    deadline: Option<Instant>,
    pruned_counter: &AtomicU64,
) -> (MacroState, usize) {
    let mut cur = close_deterministic(world, start_state.clone());
    let mut best = cur.clone();
    let mut expanded = 0usize;
    let max_steps = world.config.max_steps;
    let hp_unit = (world.initial_hero.max_hp.max(1000) as f64) / 1000.0;

    enum RolloutChoice {
        Door { eid: u16, use_bp: bool },
        Battle { eid: u16, q_casts: u8, need_hp: i32, use_weiya: bool, allow_bp: bool },
        ChipQ { eid: u16, allow_bp_weiya: bool },
        Direct(MacroAction),
    }

    while cur.actions.len() < max_steps && !cur.is_victory(world) {
        if let Some(dl) = deadline {
            if Instant::now() >= dl {
                break;
            }
        }
        expanded += 1;
        let fr = compute_frontier(world, &cur.cleared_blockers);
        cur.rooms_reached = fr.rooms_reached;

        let (_, cap_hp_no_bp, cap_hp_full) = compute_healable_hp_caps(world, &cur, &fr);
        let max_hp_grown = (cur.max_hp as f64) >= (world.initial_hero.max_hp as f64) * 2.2;
        let use_bp_now = policy.allow_bp_lookahead && max_hp_grown;
        let cap_hp = if use_bp_now { cap_hp_full } else { cap_hp_no_bp };
        let w_target = weiya_target_hp(world, cur.max_hp);
        let can_weiya_no_bp = cap_hp_no_bp >= w_target;
        // Dynamic marginal value of 2 MP (in HP units): cheap near MP cap, precious when MP is scarce!
        let mp_pair_val_hp = if cur.mp >= cur.max_mp - 1 {
            (65.0 * hp_unit) as i32
        } else if cur.mp * 10 >= cur.max_mp * 6 {
            (200.0 * hp_unit) as i32
        } else {
            (420.0 * hp_unit) as i32
        };

        let mut room_ctxs: FxHashMap<u16, LiveRoomCtx> = FxHashMap::default();
        let mut best_choice: Option<(f64, RolloutChoice)> = None;
        let mut best_chip: Option<(f64, u16, bool)> = None;
        let mut cheapest_lethal_loss: Option<i64> = None;
        let mut key_deficit = [0i32; 4];

        // Detect priority Q-chippable aura/boss/bone-harvest targets & cheap MP batteries on the frontier
        let has_aura_or_boss_frontier = world.initial_hero.has_blood_slash
            && fr.front_monsters.iter().any(|&id| {
                let mm = &world.monsters[id as usize];
                !mm.enemy.is_allied
                    && !mm.enemy.is_unbeatable_melee
                    && !mm.enemy.has_immune_map_dmg
                    && !mm.enemy.has_undying
                    && (mm.aura_max_hp_bonus > 0.0
                        || mm.aura_atk_bonus > 0.0
                        || mm.is_boss
                        || mm.enemy.has_bone_harvest)
            });

        // 1. Filter & score affordable, non-redundant frontier doors (bounded d2 preview for wide frontiers like C6!)
        let mut door_pre: Vec<(f64, u16, bool, bool)> = Vec::new();
        for &deid in &fr.front_doors {
            let d = world.door_by_eid(deid);
            if world.config.enable_ability_door_pruning
                && d.is_pure_ability_door
                && d.ability_door_bit >= 0
                && cur.declined_ability_doors.get(d.ability_door_bit as usize)
            {
                pruned_counter.fetch_add(1, AtomicOrdering::Relaxed);
                continue;
            }
            if world.is_redundant_loop_door(deid, &cur, &fr) {
                continue;
            }
            let slot = if d.key_item_id >= 1 && d.key_item_id <= 4 {
                Some((d.key_item_id - 1) as usize)
            } else {
                None
            };
            if let Some(s) = slot {
                let use_bp = if cur.keys[s] >= d.key_cost {
                    false
                } else {
                    key_deficit[s] = key_deficit[s].max(d.key_cost - cur.keys[s]);
                    let (bp_ok, _) = can_open_door_with_bp(
                        cur.soul_water_level,
                        d.key_item_id,
                        d.key_cost,
                        cur.blood_point,
                    );
                    if !bp_ok {
                        continue;
                    }
                    true
                };
                let (has_cheaper_sym, cheaper_open_now) =
                    world.has_cheaper_symmetric_entry(deid, &cur, &fr);
                if has_cheaper_sym && cheaper_open_now {
                    continue;
                }
                let quick_u = world.blocker_unlock_value_live(
                    deid,
                    &cur.cleared_blockers,
                    &cur.done_events,
                    &fr.visited,
                );
                let pre_sc = quick_u
                    + if d.is_progression_door { 200.0 } else { 0.0 }
                    + if d.is_key_pocket_door { 150.0 } else { 0.0 }
                    + if has_cheaper_sym { -15000.0 } else { 0.0 };
                door_pre.push((pre_sc, deid, use_bp, has_cheaper_sym));
            }
        }
        if door_pre.len() > 16 {
            door_pre.sort_by(|a, b| b.0.partial_cmp(&a.0).unwrap_or(Ordering::Equal).then(a.1.cmp(&b.1)));
            door_pre.truncate(16);
        }
        for &(_, deid, use_bp, has_cheaper_sym) in &door_pre {
            let d = world.door_by_eid(deid);
            let score = if policy.exact_door_lookahead {
                let Some(opened) = apply_macro_action(
                    world,
                    &cur,
                    &fr,
                    &MacroAction::OpenDoor { eid: deid, use_bp },
                ) else {
                    continue;
                };
                let after = close_free_only(world, opened);
                let delta_rooms = after.rooms_reached.saturating_sub(cur.rooms_reached) as f64;
                let delta_seeds = after.seeds_collected.saturating_sub(cur.seeds_collected) as f64;
                let delta_stats = ((after.atk - cur.atk) as f64) * 55.0
                    + ((after.def - cur.def) as f64) * 50.0
                    + ((after.mdef - cur.mdef) as f64) * 14.0
                    + ((after.spd - cur.spd) as f64) * 24.0
                    + ((after.max_hp - cur.max_hp) as f64) * 0.16;
                let net_key_val = ((after.keys[0] - cur.keys[0]) as f64) * 65.0
                    + ((after.keys[1] - cur.keys[1]) as f64) * 165.0
                    + ((after.keys[2] - cur.keys[2]) as f64) * 60.0
                    + ((after.keys[3] - cur.keys[3]) as f64) * 80.0;
                let delta_solv = (after.soul_solvent_count - cur.soul_solvent_count) as f64;
                let af_fr = compute_frontier(world, &after.cleared_blockers);
                let mut new_mobs = 0usize;
                let mut aura_unlock_bon = 0.0f64;
                for &mid in &af_fr.front_monsters {
                    if fr.front_monsters.binary_search(&mid).is_err() {
                        new_mobs += 1;
                        let mm = &world.monsters[mid as usize];
                        if mm.is_boss || mm.aura_max_hp_bonus > 0.0 || mm.aura_atk_bonus > 0.0 {
                            aura_unlock_bon += 900.0;
                        } else if mm.enemy.has_bone_harvest {
                            aura_unlock_bon += 350.0;
                        }
                    }
                }
                let new_doors = af_fr.front_doors.len().saturating_sub(fr.front_doors.len());
                let is_net_key_pos = after.total_keys() >= cur.total_keys();
                let is_useful_prog = delta_rooms > 0.0
                    || d.is_progression_door
                    || d.is_key_pocket_door
                    || is_net_key_pos
                    || delta_seeds > 0.0
                    || delta_solv > 0.0
                    || aura_unlock_bon > 0.0;
                let pbon = if delta_rooms > 0.0 {
                    policy.prog_door_bonus * delta_rooms
                } else if is_net_key_pos {
                    280.0
                } else if d.is_key_pocket_door {
                    240.0
                } else if d.is_progression_door && (new_mobs > 0 || new_doors > 0) {
                    policy.prog_door_bonus * 0.65
                } else {
                    0.0
                } + if d.is_pure_ability_door && policy.open_ability_early {
                    180.0
                } else {
                    0.0
                };
                let kpen = if net_key_val < 0.0 {
                    let extra_de = if !is_useful_prog && !policy.open_ability_early {
                        -260.0 * (d.key_cost as f64)
                    } else {
                        0.0
                    };
                    net_key_val * policy.key_cost_weight + extra_de
                } else {
                    net_key_val * 2.2
                };
                let sym_pen = if has_cheaper_sym {
                    -15000.0
                } else if d.is_symmetric_entry && d.key_item_id >= 2 {
                    -1200.0
                } else {
                    0.0
                };
                delta_stats
                    + delta_seeds * 750.0
                    + delta_solv * 350.0
                    + aura_unlock_bon
                    + pbon
                    + kpen
                    + (new_mobs as f64) * 22.0
                    + (new_doors as f64) * 14.0
                    + if use_bp { -220.0 } else { 0.0 }
                    + sym_pen
            } else {
                let (d2_val, imm_k_gain, new_rooms) =
                    preview_blocker_unlock_d2(world, &cur, &fr.visited, &fr.rooms_mask, deid);
                let k_cost_wt = match d.key_item_id {
                    1 => 1.0,
                    2 => 2.4,
                    3 => 0.65,
                    _ => 0.85,
                } * (d.key_cost as f64);
                let mut key_pen = k_cost_wt * 115.0 * policy.key_cost_weight;
                if d.key_item_id == 1 && cur.keys[0] <= 2 {
                    key_pen *= 1.35;
                } else if d.key_item_id == 2 && cur.keys[1] <= 1 {
                    key_pen *= 1.45;
                }
                let sym_pen = if has_cheaper_sym {
                    -15000.0
                } else if d.is_symmetric_entry && d.key_item_id >= 2 {
                    -1200.0
                } else {
                    0.0
                };
                let net_k_bonus = if imm_k_gain >= d.key_cost { 240.0 } else { 0.0 };
                let prog_d_bonus = if d.is_progression_door { 300.0 } else { 0.0 };
                let room_bonus = (new_rooms as f64) * (policy.prog_door_bonus + 350.0);
                let abil_bonus = if d.is_pure_ability_door && policy.open_ability_early {
                    180.0
                } else {
                    0.0
                };
                let bp_pen = if use_bp { -220.0 } else { 0.0 };
                let d2_term = if new_rooms > 0 || d.key_item_id == 3 {
                    d2_val * 0.55
                } else {
                    d2_val * 0.45 / k_cost_wt.max(1.0)
                };
                d2_term
                    + room_bonus
                    + prog_d_bonus
                    + net_k_bonus
                    + abil_bonus
                    - key_pen
                    + bp_pen
                    + sym_pen
            };
            if best_choice.as_ref().map_or(true, |(bs, _)| score > *bs) {
                best_choice = Some((score, RolloutChoice::Door { eid: deid, use_bp }));
            }
        }

        // 2. First pass on frontier monsters: evaluate combat against healable `cap_hp` BEFORE depth-2 preview!
        // Skips expensive BFS on lethal/unbeatable mobs & caps wide frontiers (like C6's 102 monsters).
        struct MonEval {
            quick_sc: f64,
            eid: u16,
            is_priority_q: bool,
            melee_opt: Option<(i32, i32, bool)>,
            q_opt: Option<(u8, i32, i32, bool)>,
            melee_loss64: Option<i64>,
        }
        let mut mon_evals: Vec<MonEval> = Vec::with_capacity(fr.front_monsters.len().min(32));
        let mut has_cheap_mp_battery = false;

        for &meid in &fr.front_monsters {
            let m = &world.monsters[meid as usize];
            if m.enemy.is_allied || m.enemy.is_unbeatable_melee {
                continue;
            }
            let rctx = room_ctxs
                .entry(m.room_idx)
                .or_insert_with(|| compute_live_room_ctx(world, &cur, m.room_idx));
            let is_aura = m.aura_max_hp_bonus > 0.0 || m.aura_atk_bonus > 0.0;
            let is_priority_q = (is_aura || m.is_boss || m.enemy.has_bone_harvest)
                && !m.enemy.has_immune_map_dmg
                && !m.enemy.has_undying;

            let melee_opt =
                evaluate_monster_battle_with_cap(world, &cur, rctx, meid, 0, cap_hp, false);
            let mut melee_loss64: Option<i64> = melee_opt.map(|x| x.0 as i64);
            if melee_opt.is_none() {
                let hero_spec = cur.hero_combat_spec(world, rctx.allied_atk_bonus);
                let near_cmd = rctx
                    .commander_positions
                    .iter()
                    .any(|&(cx, cy)| (m.pos.0 - cx).abs().max((m.pos.1 - cy).abs()) <= 3);
                let eff_max_hp = compute_effective_enemy_max_hp(
                    &m.enemy,
                    Some(m.enemy.hp),
                    rctx.aura_max_hp_bonus,
                    rctx.alive_remnants,
                    rctx.alive_constructs,
                    rctx.alive_water,
                    rctx.uncollected_gem_totals,
                );
                let res_hp = compute_crystal_res_hp(&m.enemy, rctx.uncollected_gem_totals);
                let enemy_hp_arg = cur
                    .get_damage_dealt(meid)
                    .map(|d| eff_max_hp.saturating_sub(d).max(1) - res_hp);
                let bctx = UniversalBattleContext {
                    enemy_hp: enemy_hp_arg,
                    enemy_max_hp: Some(m.enemy.hp),
                    aura_max_hp_bonus: rctx.aura_max_hp_bonus,
                    aura_atk_bonus: rctx.aura_atk_bonus,
                    remnant_kills_on_map: rctx.remnant_kills_on_map,
                    alive_remnants_on_map: rctx.alive_remnants,
                    alive_ice_on_map: rctx.alive_ice,
                    alive_constructs_on_map: rctx.alive_constructs,
                    alive_water_on_map: rctx.alive_water,
                    near_commander: near_cmd,
                    uncollected_gem_totals: rctx.uncollected_gem_totals,
                    enemy_atk_mult: (1.0 - world.initial_hero.enemy_atk_debuff_ratio).max(0.1),
                    map_has_mediocrity_evil: rctx.map_has_mediocrity_evil,
                    ..UniversalBattleContext::default()
                };
                if let Some(raw_l) = simulate_universal_battle(&hero_spec, &m.enemy, &bctx) {
                    melee_loss64 = Some(raw_l);
                    cheapest_lethal_loss =
                        Some(cheapest_lethal_loss.map_or(raw_l, |b| b.min(raw_l)));
                }
            } else if let Some((l, _, _)) = melee_opt {
                if !is_aura
                    && !m.is_boss
                    && !(m.is_remnant && !m.enemy.has_bone_harvest && rctx.bone_harvest_boss_alive)
                    && (l as f64) <= 180.0 * hp_unit
                {
                    has_cheap_mp_battery = true;
                }
            }

            let mut q_opt: Option<(u8, i32, i32, bool)> = None;
            if world.config.enable_q_skill
                && world.initial_hero.has_blood_slash
                && cur.mp >= 2
                && !m.enemy.has_immune_map_dmg
                && !m.enemy.has_undying
            {
                let eff_mp = cur
                    .mp
                    .saturating_add(cur.mana_core_refills.max(0).saturating_mul(8));
                let max_q = ((eff_mp / 2).min(5)) as u8;
                let melee_loss = melee_opt.map(|x| x.0).unwrap_or(i32::MAX / 2);
                let try_weiya = can_weiya_no_bp && !is_weiya_active(world, cur.hp, cur.max_hp);
                let eff_q_min = mp_pair_val_hp.max((policy.q_save_min as f64 * hp_unit) as i32);
                for qc in 1..=max_q {
                    let modes: &[bool] = if try_weiya { &[false, true] } else { &[false] };
                    for &uw in modes {
                        if let Some((qnet, need_hp, used_w)) = evaluate_monster_battle_with_cap(
                            world, &cur, rctx, meid, qc, cap_hp, uw,
                        ) {
                            let saved = melee_loss.saturating_sub(qnet);
                            if (melee_opt.is_none() || saved >= eff_q_min * (qc as i32))
                                && q_opt.map_or(true, |(_, bl, _, _)| qnet < bl)
                            {
                                q_opt = Some((qc, qnet, need_hp, used_w));
                            }
                        }
                    }
                }
            }

            // Skip unwinnable non-Q-chippable monsters before any depth-2 BFS!
            let can_q_chip_this = world.config.enable_q_skill
                && world.initial_hero.has_blood_slash
                && cur.mp >= 2
                && !m.enemy.has_immune_map_dmg
                && !m.enemy.has_undying
                && (melee_opt.is_none()
                    || (is_priority_q
                        && melee_opt.map_or(false, |(l, _, _)| (l as f64) > 250.0 * hp_unit)));
            if melee_opt.is_none() && q_opt.is_none() && !can_q_chip_this {
                continue;
            }

            let quick_u = world.blocker_unlock_value_live(
                meid,
                &cur.cleared_blockers,
                &cur.done_events,
                &fr.visited,
            );
            let best_l = melee_opt
                .map(|x| x.0)
                .into_iter()
                .chain(q_opt.map(|x| x.1))
                .min()
                .unwrap_or((10_000.0 * hp_unit) as i32);
            let quick_sc = quick_u * 3.0
                + if is_priority_q { 2000.0 } else { 0.0 }
                + if cur.get_damage_dealt(meid).is_some() { 1500.0 } else { 0.0 }
                - ((best_l as f64) / hp_unit) * policy.loss_weight;

            mon_evals.push(MonEval {
                quick_sc,
                eid: meid,
                is_priority_q,
                melee_opt,
                q_opt,
                melee_loss64,
            });
        }

        if mon_evals.len() > 24 {
            mon_evals.sort_by(|a, b| {
                b.is_priority_q
                    .cmp(&a.is_priority_q)
                    .then_with(|| b.quick_sc.partial_cmp(&a.quick_sc).unwrap_or(Ordering::Equal))
                    .then(a.eid.cmp(&b.eid))
            });
            mon_evals.truncate(24);
        }

        // 3. Detailed unlock scoring on selected promising monsters
        for ev in &mon_evals {
            let meid = ev.eid;
            let m = &world.monsters[meid as usize];
            let rctx = &room_ctxs[&m.room_idx];
            let (base_unlock_term, chip_unlock_term, room_bonus, aura_room_gate, is_dead_end_val) =
                if policy.exact_door_lookahead {
                    let uv = world.blocker_unlock_value_live(
                        meid,
                        &cur.cleared_blockers,
                        &cur.done_events,
                        &fr.visited,
                    );
                    (uv * 3.0, uv * 2.0, 0.0, uv < 120.0, uv < 20.0)
                } else {
                    let (d2_val, _, new_rooms) =
                        preview_blocker_unlock_d2(world, &cur, &fr.visited, &fr.rooms_mask, meid);
                    (
                        d2_val * 0.45,
                        d2_val,
                        (new_rooms as f64) * policy.prog_door_bonus,
                        d2_val < 900.0,
                        d2_val < 25.0 && new_rooms == 0,
                    )
                };
            let is_aura = m.aura_max_hp_bonus > 0.0 || m.aura_atk_bonus > 0.0;
            let aura_bonus = if is_aura { 550.0 } else { 0.0 };
            let boss_bonus = if m.is_boss { 1200.0 } else { 0.0 };
            let exp_bonus = if m.is_exp_monster { 55.0 } else { 0.0 };
            let is_protected_remnant =
                m.is_remnant && !m.enemy.has_bone_harvest && rctx.bone_harvest_boss_alive;
            let remnant_pen = if is_protected_remnant { -5000.0 } else { 0.0 };

            let unlocks = is_aura
                || m.is_boss
                || world.blocker_unlocks_progress(
                    meid,
                    &cur.cleared_blockers,
                    &cur.done_events,
                    &fr,
                );
            let is_dead_end = !unlocks && is_dead_end_val;

            if let Some((loss, need_hp, _)) = ev.melee_opt {
                let norm_loss = (loss as f64) / hp_unit;
                let aura_room_pen = if !is_aura
                    && rctx.aura_max_hp_bonus > 0.0
                    && norm_loss > 300.0
                    && aura_room_gate
                {
                    -1200.0
                } else {
                    0.0
                };
                let mut sc = base_unlock_term
                    + room_bonus
                    + aura_bonus
                    + boss_bonus
                    + exp_bonus
                    + remnant_pen
                    + aura_room_pen
                    - norm_loss * policy.loss_weight;
                if loss == 0 && unlocks {
                    sc += 450.0;
                }
                // Don't face-tank an aura holder / boss when cheap MP batteries exist to Q-chip it!
                if ev.is_priority_q && has_cheap_mp_battery && (loss as f64) > 550.0 * hp_unit {
                    sc -= 2500.0;
                }
                if is_dead_end && world.initial_hero.has_blood_slash && policy.preserve_batteries {
                    if has_aura_or_boss_frontier
                        && cur.mp < cur.max_mp - 1
                        && (loss as f64) <= 300.0 * hp_unit
                        && !is_protected_remnant
                    {
                        sc += 1800.0; // Active MP battery recharge for frontier aura/boss!
                    } else {
                        sc -= 8000.0; // Preserve battery until aura/boss appears (or all progression ends)!
                    }
                }
                if best_choice.as_ref().map_or(true, |(bs, _)| sc > *bs) {
                    best_choice = Some((
                        sc,
                        RolloutChoice::Battle {
                            eid: meid,
                            q_casts: 0,
                            need_hp,
                            use_weiya: false,
                            allow_bp: use_bp_now || is_aura || m.is_boss,
                        },
                    ));
                }
            }

            if let Some((qc, qnet, need_hp, used_w)) = ev.q_opt {
                let norm_q = (qnet as f64) / hp_unit;
                let aura_room_pen_q = if !is_aura
                    && rctx.aura_max_hp_bonus > 0.0
                    && norm_q > 300.0
                    && aura_room_gate
                {
                    -1200.0
                } else {
                    0.0
                };
                let mp_pen = ((mp_pair_val_hp as f64) / hp_unit) * 0.65 * policy.loss_weight.min(2.5);
                let mut sc = base_unlock_term
                    + room_bonus
                    + aura_bonus
                    + boss_bonus
                    + exp_bonus
                    + remnant_pen
                    + aura_room_pen_q
                    - norm_q * policy.loss_weight
                    - (qc as f64) * mp_pen;
                if ev.is_priority_q && has_cheap_mp_battery && (qnet as f64) > 550.0 * hp_unit {
                    sc -= 2500.0;
                }
                if best_choice.as_ref().map_or(true, |(bs, _)| sc > *bs) {
                    best_choice = Some((
                        sc,
                        RolloutChoice::Battle {
                            eid: meid,
                            q_casts: qc,
                            need_hp,
                            use_weiya: used_w,
                            allow_bp: use_bp_now || is_aura || m.is_boss,
                        },
                    ));
                }
            }

            // Priority ChipQ eligibility: lethal targets OR survivable high-loss aura/boss/bone-harvest!
            if world.config.enable_q_skill
                && world.initial_hero.has_blood_slash
                && cur.mp >= 2
                && !m.enemy.has_immune_map_dmg
                && !m.enemy.has_undying
            {
                let high_loss = ev
                    .melee_loss64
                    .map_or(true, |l| (l as f64) > 250.0 * hp_unit);
                if (ev.melee_opt.is_none() && ev.q_opt.is_none()) || (ev.is_priority_q && high_loss)
                {
                    let already_chipped = if cur.get_damage_dealt(meid).is_some() {
                        600.0
                    } else {
                        0.0
                    };
                    let chip_prio = chip_unlock_term
                        + room_bonus
                        + aura_bonus * 3.5
                        + boss_bonus * 1.5
                        + if m.enemy.has_bone_harvest { 900.0 } else { 0.0 }
                        + already_chipped;
                    let allow_bp_w = is_aura || m.is_boss;
                    if best_chip.map_or(true, |(bp, _, _)| chip_prio > bp) {
                        best_chip = Some((chip_prio, meid, allow_bp_w));
                    }
                }
            }
        }

        // Decide action: prioritize Q-chipping genuine aura holders, bosses, and bone-harvest elites ONLY!
        let mut chosen: Option<RolloutChoice> = None;
        if policy.chip_aura_first && cur.mp >= 2 {
            if let Some((_, ceid, allow_bp_w)) = best_chip {
                let m = &world.monsters[ceid as usize];
                let is_aura = m.aura_max_hp_bonus > 0.0 || m.aura_atk_bonus > 0.0;
                let is_prio = is_aura || m.is_boss || m.enemy.has_bone_harvest;
                if is_prio && (is_aura || cur.mp >= cur.max_mp - 1 || best_choice.is_none()) {
                    chosen = Some(RolloutChoice::ChipQ {
                        eid: ceid,
                        allow_bp_weiya: allow_bp_w,
                    });
                }
            }
        }

        if chosen.is_none() {
            if let Some((_, ch)) = best_choice {
                chosen = Some(ch);
            }
        }

        // Fallbacks when no direct move was chosen:
        if chosen.is_none() {
            if let Some((_, ceid, allow_bp_w)) = best_chip {
                chosen = Some(RolloutChoice::ChipQ {
                    eid: ceid,
                    allow_bp_weiya: allow_bp_w,
                });
            }
        }

        // (b) Free HP potion pickup
        if chosen.is_none() && !world.initial_hero.has_blood_pool && cur.hp < cur.max_hp {
            let mut best_hp_eid: Option<(i32, u16)> = None;
            let missing = cur.max_hp - cur.hp;
            let need_extra = cheapest_lethal_loss
                .map(|l| ((l - cur.hp as i64 + 1).clamp(1, i32::MAX as i64)) as i32)
                .unwrap_or(missing);
            for &feid in &fr.free_eids {
                if cur.done_events.get(feid as usize) {
                    continue;
                }
                if let NonBlockerEvent::Consumable(c) = world.non_blocker_by_eid(feid) {
                    if c.ctype == ConsumableType::Hp {
                        let eff = ((c.value as f64) * world.initial_hero.hp_get_mult + 1e-9).floor()
                            as i32;
                        let score = if eff >= need_extra && eff <= missing {
                            1_000_000 - (eff - need_extra)
                        } else {
                            eff.min(missing)
                        };
                        if best_hp_eid.map_or(true, |(bs, _)| score > bs) {
                            best_hp_eid = Some((score, feid));
                        }
                    }
                }
            }
            if let Some((_, eid)) = best_hp_eid {
                chosen = Some(RolloutChoice::Direct(MacroAction::PickupHp { eid }));
            }
        }

        // (c) Key exchange (C4/C6 ONLY when NPC reachable and key deficit exists)
        if chosen.is_none()
            && world.key_exchange.allows_arbitrary_exchange
            && fr.npc_reachable
            && cur.consecutive_exchanges < 4
        {
            for (ridx, rule) in world.key_exchange.rules.iter().enumerate() {
                let gs = (rule.give_key_id - 1) as usize;
                let rs = (rule.recv_key_id - 1) as usize;
                if gs < 4 && rs < 4 && cur.keys[gs] >= rule.give_count && key_deficit[rs] > 0 {
                    let rev_bit = ((rule.recv_key_id - 1) * 4 + (rule.give_key_id - 1)) as u32;
                    if (cur.exchange_dirs_mask & (1u32 << rev_bit)) == 0 {
                        chosen = Some(RolloutChoice::Direct(MacroAction::KeyExchange {
                            rule_idx: ridx as u8,
                        }));
                        break;
                    }
                }
            }
        }

        // (d) BloodHeal / UseSoulSolvent (last resort when stuck!)
        let fill_target =
            (((cur.max_hp.max(0) as f64) * world.config.blood_pool_fill_ratio.clamp(0.0, 1.0))
                as i32)
                .max(0);
        if chosen.is_none() && cur.hp < fill_target {
            if cur.blood_point > 0 {
                chosen = Some(RolloutChoice::Direct(MacroAction::BloodHeal));
            } else if cur.soul_solvent_count > 0 {
                chosen = Some(RolloutChoice::Direct(MacroAction::UseSoulSolvent));
            }
        }

        let Some(choice) = chosen else {
            break;
        };

        let next_state = match choice {
            RolloutChoice::Door { eid, use_bp } => apply_macro_action(
                world,
                &cur,
                &fr,
                &MacroAction::OpenDoor { eid, use_bp },
            ),
            RolloutChoice::Battle {
                eid,
                q_casts,
                need_hp,
                use_weiya,
                allow_bp,
            } => {
                let mut prep = cur.clone();
                if use_weiya && !is_weiya_active(world, prep.hp, prep.max_hp) {
                    let wt = weiya_target_hp(world, prep.max_hp);
                    prep = heal_state_to_target(world, prep, wt, false);
                }
                if prep.hp <= need_hp {
                    prep = heal_state_to_target(world, prep, need_hp + 1, allow_bp);
                }
                let fr2 = compute_frontier(world, &prep.cleared_blockers);
                apply_macro_action(
                    world,
                    &prep,
                    &fr2,
                    &MacroAction::Battle {
                        eid,
                        q_casts,
                        hp_loss: 0,
                    },
                )
            }
            RolloutChoice::ChipQ {
                eid,
                allow_bp_weiya,
            } => {
                let mut prep = cur.clone();
                if !is_weiya_active(world, prep.hp, prep.max_hp) {
                    let wt = weiya_target_hp(world, prep.max_hp);
                    prep = heal_state_to_target(world, prep, wt, allow_bp_weiya);
                }
                let fr2 = compute_frontier(world, &prep.cleared_blockers);
                apply_macro_action(
                    world,
                    &prep,
                    &fr2,
                    &MacroAction::ChipQ {
                        eid,
                        damage: 0,
                        heal: 0,
                    },
                )
            }
            RolloutChoice::Direct(act) => apply_macro_action(world, &cur, &fr, &act),
        };

        let Some(nxt) = next_state else {
            break;
        };
        cur = close_deterministic(world, nxt);
        if is_better_solution(world, &cur, &best) {
            best = cur.clone();
        }
    }

    (best, expanded)
}

/// Select up to 4 diverse anchor states (1 per bucket: primary, key-conserving, room-explorer, HP-conserving)
/// and run fast parallel rollout completions from them to combine globally optimal beam prefixes with deep horizons!
fn run_beam_rollout_completions(
    world: &MacroWorld,
    beam: &[MacroState],
    deadline: Option<Instant>,
    pruned_counter: &AtomicU64,
) -> (Option<MacroState>, usize, usize) {
    if beam.is_empty() {
        return (None, 0, 0);
    }
    let mut picked: Vec<usize> = Vec::with_capacity(4);
    let pick_best = |score_fn: fn(&MacroWorld, &MacroState) -> f64, already: &[usize]| -> Option<usize> {
        beam.iter()
            .enumerate()
            .filter(|(i, _)| !already.contains(i))
            .max_by(|(ia, a), (ib, b)| {
                score_fn(world, a)
                    .partial_cmp(&score_fn(world, b))
                    .unwrap_or(Ordering::Equal)
                    .then(ib.cmp(ia))
            })
            .map(|(i, _)| i)
    };
    for sfn in [
        score_primary as fn(&MacroWorld, &MacroState) -> f64,
        score_room_explorer as fn(&MacroWorld, &MacroState) -> f64,
        score_key_conserving as fn(&MacroWorld, &MacroState) -> f64,
        score_hp_conserving as fn(&MacroWorld, &MacroState) -> f64,
    ] {
        if let Some(idx) = pick_best(sfn, &picked) {
            picked.push(idx);
        }
    }
    // Pair each anchor state with complementary rollout policies (balanced, MP-conserving exact-lookahead, ultra key-conserving)
    let jobs: Vec<(&MacroState, RolloutPolicy)> = picked
        .iter()
        .flat_map(|&idx| {
            [
                (&beam[idx], ROLLOUT_POLICIES[0]),
                (&beam[idx], ROLLOUT_POLICIES[1]),
                (&beam[idx], ROLLOUT_POLICIES[11]),
            ]
        })
        .collect();

    let results: Vec<(MacroState, usize)> = jobs
        .par_iter()
        .map(|&(st, pol)| run_policy_rollout(world, st, pol, deadline, pruned_counter))
        .collect();

    let mut best_local: Option<MacroState> = None;
    let mut total_exp = 0usize;
    let mut max_d = 0usize;
    for (st, exp_c) in results {
        total_exp += exp_c;
        max_d = max_d.max(st.actions.len());
        if best_local
            .as_ref()
            .map_or(true, |b| is_better_solution(world, &st, b))
        {
            best_local = Some(st);
        }
    }
    (best_local, total_exp, max_d)
}

/// Execute Hybrid Parallel Multi-Policy Deep Rollouts + 4-Bucket Pareto Beam Search via Rayon.
pub fn solve_macro_beam(world: &MacroWorld) -> Result<MacroSearchResult, String> {
    world.validate()?;
    let t0 = Instant::now();
    let budget_ms = world.config.time_budget_ms;
    let beam_width = world.config.beam_width.max(1);
    let max_steps = world.config.max_steps.max(1);

    let init = close_deterministic(world, MacroState::from_world(world));
    let init_fr = compute_frontier(world, &init.cleared_blockers);

    let mut best = init.clone();
    let mut states_expanded: usize = 0;
    let mut max_depth: usize = 0;
    let pruned_counter = AtomicU64::new(0);

    // Phase 1: Parallel Multi-Policy Deep Rollouts (uses up to 28% of budget, max 2200ms)
    if !init.is_victory(world) {
        let p1_deadline = if budget_ms > 0 {
            let p1_ms = if budget_ms < 536 {
                ((budget_ms * 28) / 100).max(1).min(budget_ms)
            } else {
                ((budget_ms * 28) / 100).clamp(150, 2200)
            };
            Some(t0 + std::time::Duration::from_millis(p1_ms))
        } else {
            None
        };
        let rollout_results: Vec<(MacroState, usize)> = ROLLOUT_POLICIES
            .par_iter()
            .map(|&pol| run_policy_rollout(world, &init, pol, p1_deadline, &pruned_counter))
            .collect();
        for (st, exp_cnt) in rollout_results {
            states_expanded += exp_cnt;
            max_depth = max_depth.max(st.actions.len());
            if is_better_solution(world, &st, &best) {
                best = st;
            }
        }
    }

    // Phase 2: 4-Bucket Door-Diversified Pareto Beam Search (with Beam-Rollout Completion checkpoints!)
    let mut beam: Vec<MacroState> = if init.is_victory(world) {
        Vec::new()
    } else {
        vec![init]
    };

    // Cross-layer frontier cache keyed by cleared_blockers
    let mut frontier_cache: FxHashMap<FixedBitSet<BLOCKER_WORDS>, FrontierData> =
        FxHashMap::default();
    frontier_cache.insert(beam.first().map_or(best.cleared_blockers, |s| s.cleared_blockers), init_fr);

    let total_deadline = if budget_ms > 0 {
        Some(t0 + std::time::Duration::from_millis(budget_ms))
    } else {
        None
    };

    for depth in 1..=max_steps {
        if budget_ms > 0 && t0.elapsed().as_millis() as u64 >= budget_ms {
            break;
        }
        if beam.is_empty() {
            break;
        }

        // Precompute missing frontiers for current beam in parallel via Rayon!
        let missing_masks: Vec<FixedBitSet<BLOCKER_WORDS>> = {
            let mut uniq: FxHashSet<FixedBitSet<BLOCKER_WORDS>> = FxHashSet::default();
            for st in &beam {
                if !frontier_cache.contains_key(&st.cleared_blockers) {
                    uniq.insert(st.cleared_blockers);
                }
            }
            uniq.into_iter().collect()
        };
        if !missing_masks.is_empty() {
            let computed: Vec<(FixedBitSet<BLOCKER_WORDS>, FrontierData)> = missing_masks
                .par_iter()
                .map(|&mask| (mask, compute_frontier(world, &mask)))
                .collect();
            for (mask, fr) in computed {
                frontier_cache.insert(mask, fr);
            }
            // Cap cache memory smoothly
            if frontier_cache.len() > 20_000 {
                let keep: FxHashSet<FixedBitSet<BLOCKER_WORDS>> =
                    beam.iter().map(|s| s.cleared_blockers).collect();
                frontier_cache.retain(|k, _| keep.contains(k));
            }
        }

        states_expanded += beam.len();
        max_depth = max_depth.max(depth);

        // Expand all beam states in parallel with deterministic index order
        let per_parent: Vec<Vec<MacroState>> = beam
            .par_iter()
            .map(|st| {
                let fr = &frontier_cache[&st.cleared_blockers];
                expand_state(world, st, fr, &pruned_counter)
            })
            .collect();

        let mut next_raw: Vec<MacroState> = Vec::new();
        for mut children in per_parent {
            next_raw.append(&mut children);
        }

        if next_raw.is_empty() {
            break;
        }

        // Update best-ever solution
        for st in &next_raw {
            if is_better_solution(world, st, &best) {
                best = st.clone();
            }
        }

        // Pareto dominance pruning & exact transposition deduplication
        let mut survivors: Vec<MacroState> = if world.config.use_pareto {
            let mut buckets: FxHashMap<ParetoBucketKey, Vec<MacroState>> = FxHashMap::default();
            for st in next_raw {
                let key = ParetoBucketKey {
                    cleared_blockers: st.cleared_blockers,
                    declined_ability_doors: st.declined_ability_doors,
                    regime_flag: state_regime_flag(world, &st),
                    damaged_count: st.damaged_monsters.len().min(255) as u8,
                };
                let bucket = buckets.entry(key).or_default();
                let dominated = bucket.iter().any(|ex| {
                    ex.done_events == st.done_events
                        && ex.damaged_monsters == st.damaged_monsters
                        && pareto_dominates(ex, &st)
                });
                if dominated {
                    continue;
                }
                bucket.retain(|ex| {
                    !(ex.done_events == st.done_events
                        && ex.damaged_monsters == st.damaged_monsters
                        && pareto_dominates(&st, ex))
                });
                bucket.push(st);
            }
            buckets.into_values().flatten().collect()
        } else {
            next_raw
        };

        // 4-bucket stratified beam (primary 30%, key-conserving 25%, room-explorer 25%, HP/Q-chip 20%)
        // with per-door-set diversity cap so no single early key-spend can hijack the entire beam!
        if survivors.len() > beam_width {
            let scored: Vec<(usize, u64, [f64; 4])> = survivors
                .iter()
                .enumerate()
                .map(|(i, s)| {
                    (
                        i,
                        door_set_hash(world, &s.cleared_blockers),
                        [
                            score_primary(world, s),
                            score_key_conserving(world, s),
                            score_room_explorer(world, s),
                            score_hp_conserving(world, s),
                        ],
                    )
                })
                .collect();

            let mut chosen_flags = vec![false; survivors.len()];
            let mut door_counts: FxHashMap<u64, usize> = FxHashMap::default();
            let door_cap = (beam_width / 12).max(2);
            let mut chosen_total = 0usize;

            let q0 = ((beam_width * 30) / 100).max(1);
            let q1 = (beam_width * 25) / 100;
            let q2 = (beam_width * 25) / 100;
            let q3 = beam_width.saturating_sub(q0 + q1 + q2);
            let quotas = [q0, q1, q2, q3];

            for (b_idx, &quota) in quotas.iter().enumerate() {
                if quota == 0 || chosen_total >= beam_width {
                    continue;
                }
                let mut order: Vec<(usize, u64, f64)> = scored
                    .iter()
                    .map(|&(i, dh, sc)| (i, dh, sc[b_idx]))
                    .collect();
                order.sort_by(|a, b| {
                    b.2.partial_cmp(&a.2)
                        .unwrap_or(Ordering::Equal)
                        .then(a.0.cmp(&b.0))
                });
                let mut added = 0usize;
                for &(idx, dh, _) in &order {
                    if added >= quota || chosen_total >= beam_width {
                        break;
                    }
                    if chosen_flags[idx] {
                        continue;
                    }
                    let cnt = door_counts.entry(dh).or_insert(0);
                    if *cnt >= door_cap {
                        continue;
                    }
                    *cnt += 1;
                    chosen_flags[idx] = true;
                    added += 1;
                    chosen_total += 1;
                }
            }

            // Fill any remaining slots unconditionally by primary score if fewer than beam_width distinct door-sets
            if chosen_total < beam_width {
                let mut order: Vec<(usize, f64)> =
                    scored.iter().map(|&(i, _, sc)| (i, sc[0])).collect();
                order.sort_by(|a, b| {
                    b.1.partial_cmp(&a.1)
                        .unwrap_or(Ordering::Equal)
                        .then(a.0.cmp(&b.0))
                });
                for &(idx, _) in &order {
                    if chosen_total >= beam_width {
                        break;
                    }
                    if !chosen_flags[idx] {
                        chosen_flags[idx] = true;
                        chosen_total += 1;
                    }
                }
            }

            let mut next_beam: Vec<MacroState> = Vec::with_capacity(chosen_total);
            for (idx, st) in survivors.into_iter().enumerate() {
                if chosen_flags[idx] {
                    next_beam.push(st);
                }
            }
            survivors = next_beam;
        }

        // Run deterministic closure ONLY on surviving beam states (parallel via Rayon!)
        survivors = survivors
            .into_par_iter()
            .map(|s| close_deterministic(world, s))
            .collect();
        for st in &survivors {
            if is_better_solution(world, st, &best) {
                best = st.clone();
            }
        }
        // Remove already-victorious states from further expansion (already recorded in `best`)
        survivors.retain(|s| !s.is_victory(world));
        beam = survivors;

        // Beam-Rollout Completion checkpoints: combine globally optimal beam prefixes with deep policy horizons!
        if !beam.is_empty() && (depth == 25 || depth == 55 || depth == 95 || depth == 145) {
            let rem_ok = total_deadline.map_or(true, |dl| {
                dl.saturating_duration_since(Instant::now()).as_millis() >= 400
            });
            if rem_ok {
                let ck_dl = total_deadline.map(|dl| {
                    let cap = Instant::now() + std::time::Duration::from_millis(450);
                    if cap < dl { cap } else { dl }
                });
                let (cand, exp_c, md) =
                    run_beam_rollout_completions(world, &beam, ck_dl, &pruned_counter);
                states_expanded += exp_c;
                max_depth = max_depth.max(md);
                if let Some(st) = cand {
                    if is_better_solution(world, &st, &best) {
                        best = st;
                    }
                }
            }
        }
    }

    let elapsed_ms = t0.elapsed().as_secs_f64() * 1000.0;
    let rust_replay_valid = verify_rust_replay(world, &best.actions, &best);
    let victory = best.is_victory(world) && rust_replay_valid;
    let status = if victory {
        "CLEARED".to_string()
    } else if rust_replay_valid && !best.actions.is_empty() {
        "PARTIAL".to_string()
    } else {
        "INFEASIBLE".to_string()
    };

    let bosses_defeated: Vec<String> = world
        .monsters
        .iter()
        .filter(|m| m.is_boss && best.cleared_blockers.get(m.eid as usize))
        .map(|m| m.name.clone())
        .collect();

    Ok(MacroSearchResult {
        map_id: world.map_id.clone(),
        status,
        victory,
        exp_monsters_killed: best.exp_monsters_killed as usize,
        exp_monsters_total: world.exp_monsters_total,
        seeds_collected: best.seeds_collected as usize,
        seeds_total: world.seeds_total,
        bosses_defeated,
        remaining_hp: best.hp,
        max_hp: best.max_hp,
        hp_pool: best.hp_pool,
        remaining_keys: best.keys,
        total_remaining_keys: best.total_keys(),
        steps: best.actions.len(),
        states_expanded,
        max_depth,
        elapsed_ms,
        pruned_late_ability_doors: pruned_counter.load(AtomicOrdering::Relaxed) as usize,
        rust_replay_valid,
        actions: best.actions,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashMap;

    fn make_basic_hero(hp: i32, max_hp: i32, has_blood_pool: bool) -> MacroInitialHero {
        MacroInitialHero {
            level: 2,
            hp,
            max_hp,
            hp_pool: 0,
            has_blood_pool,
            mp: 6,
            max_mp: 10,
            blood_point: 3,
            soul_water_level: 1,
            soul_solvent_count: 0,
            mana_core_refills: 0,
            hp_get_mult: 1.0,
            atk: 20,
            def: 10,
            mdef: 10,
            spd: 10,
            base_atk: 20,
            base_def: 10,
            base_mdef: 10,
            base_spd: 10,
            base_max_hp: max_hp,
            keys: [1, 0, 0, 0],
            gold: 0,
            exp: 0,
            has_blood_slash: true,
            enemy_atk_debuff_ratio: 0.0,
            is_fuchou_branch: false,
            level_caps: MacroLevelCaps {
                atk_max: 200,
                def_max: 200,
                mdef_max: 200,
                spd_max: 200,
                max_hp_max: 20000,
                equip_flat: [0; 5],
                equip_pct: [0.0; 5],
            },
            combat_spec: UniversalHeroSpec {
                atk: 20,
                def: 10,
                shield: 10,
                speed: 10,
                ..UniversalHeroSpec::default()
            },
        }
    }

    #[test]
    fn test_fixed_bitset_gt_128_events() {
        // Build a synthetic >200-event campaign (150 monsters + 60 pickups = 210 events!)
        let num_m = 150usize;
        let num_items = 60usize;
        let mut monsters = Vec::new();
        let mut blocker_topo = Vec::new();
        let mut non_blockers = Vec::new();
        let mut monster_eids = Vec::new();

        for i in 0..num_m {
            let eid = i as u16;
            monster_eids.push(eid);
            monsters.push(MacroMonster {
                eid,
                room_idx: 0,
                pos: (i as i32, 0),
                name: format!("mob_{i}"),
                exp: 1,
                gold: 1,
                is_exp_monster: true,
                is_boss: i == num_m - 1,
                is_remnant: false,
                is_ice: false,
                is_construct: false,
                is_water: false,
                is_commander: false,
                aura_key_id: 0,
                aura_max_hp_bonus: 0.0,
                aura_atk_bonus: 0.0,
                enemy: UniversalEnemySpec::from_raw(10, 11, 5, 5, 0, 0.0, 0.0, &[], &HashMap::new()),
            });
            blocker_topo.push(MacroBlockerTopo {
                room_idx: 0,
                adj_comps: vec![0],
                adj_blockers: vec![],
                free_events: vec![],
                static_teleports: vec![],
                dynamic_teleports: vec![],
            });
        }
        let mut comp_free = Vec::new();
        for j in 0..num_items {
            let eid = (num_m + j) as u16;
            comp_free.push(eid);
            non_blockers.push(NonBlockerEvent::Consumable(MacroConsumable {
                eid,
                room_idx: 0,
                pos: (j as i32, 1),
                ctype: ConsumableType::Atk,
                value: 1,
            }));
        }

        let world = MacroWorld {
            map_id: "SYNTH_210".to_string(),
            start_node: 0,
            num_comps: 1,
            num_monsters: num_m,
            num_doors: 0,
            num_events: num_m + num_items,
            exp_monsters_total: num_m,
            seeds_total: 0,
            required_boss_eids: vec![(num_m - 1) as u16],
            phase3_boss_rules: vec![],
            comps: vec![MacroCompNode {
                room_idx: 0,
                adj_blockers: monster_eids.clone(),
                free_events: comp_free,
                static_teleports: vec![],
                dynamic_teleports: vec![],
                heuristic_value: 60.0,
            }],
            blocker_topo,
            rooms: vec![MacroRoomInfo {
                room_idx: 0,
                room_id: "R0".to_string(),
                monster_eids,
                gem_cons_eids: vec![],
                allied_atk_bonus: 0.0,
                initial_remnant_kills: 0,
                has_crystal_res_monster: false,
            }],
            monsters,
            doors: vec![],
            non_blockers,
            initial_hero: make_basic_hero(1000, 1000, false),
            key_exchange: MacroKeyExchangePolicy::default(),
            config: MacroConfig {
                beam_width: 8,
                max_steps: 200,
                time_budget_ms: 3000,
                ..MacroConfig::default()
            },
        };

        let res = solve_macro_beam(&world).expect("should solve 210-event world cleanly");
        assert!(res.victory);
        assert!(res.rust_replay_valid);
        assert_eq!(res.exp_monsters_killed, 150);
    }

    #[test]
    fn test_ability_door_late_skim_pruned() {
        // 1 monster (eid=0) + 1 pure ability door (eid=1, bit=0) openable at start with 1Y key
        let world = MacroWorld {
            map_id: "SYNTH_ABIL".to_string(),
            start_node: 0,
            num_comps: 2,
            num_monsters: 1,
            num_doors: 1,
            num_events: 3,
            exp_monsters_total: 1,
            seeds_total: 0,
            required_boss_eids: vec![],
            phase3_boss_rules: vec![],
            comps: vec![
                MacroCompNode {
                    room_idx: 0,
                    adj_blockers: vec![0, 1],
                    free_events: vec![],
                    static_teleports: vec![],
                    dynamic_teleports: vec![],
                    heuristic_value: 0.0,
                },
                MacroCompNode {
                    room_idx: 0,
                    adj_blockers: vec![1],
                    free_events: vec![2],
                    static_teleports: vec![],
                    dynamic_teleports: vec![],
                    heuristic_value: 10.0,
                },
            ],
            blocker_topo: vec![
                MacroBlockerTopo {
                    room_idx: 0,
                    adj_comps: vec![0],
                    adj_blockers: vec![],
                    free_events: vec![],
                    static_teleports: vec![],
                    dynamic_teleports: vec![],
                },
                MacroBlockerTopo {
                    room_idx: 0,
                    adj_comps: vec![0, 1],
                    adj_blockers: vec![],
                    free_events: vec![],
                    static_teleports: vec![],
                    dynamic_teleports: vec![],
                },
            ],
            rooms: vec![MacroRoomInfo {
                room_idx: 0,
                room_id: "R0".to_string(),
                monster_eids: vec![0],
                gem_cons_eids: vec![],
                allied_atk_bonus: 0.0,
                initial_remnant_kills: 0,
                has_crystal_res_monster: false,
            }],
            monsters: vec![MacroMonster {
                eid: 0,
                room_idx: 0,
                pos: (1, 1),
                name: "slime".to_string(),
                exp: 5,
                gold: 1,
                is_exp_monster: true,
                is_boss: false,
                is_remnant: false,
                is_ice: false,
                is_construct: false,
                is_water: false,
                is_commander: false,
                aura_key_id: 0,
                aura_max_hp_bonus: 0.0,
                aura_atk_bonus: 0.0,
                enemy: UniversalEnemySpec::from_raw(30, 15, 5, 5, 0, 0.0, 0.0, &[], &HashMap::new()),
            }],
            doors: vec![MacroDoor {
                eid: 1,
                room_idx: 0,
                pos: (2, 1),
                door_id: "R0:d1".to_string(),
                key_item_id: 1,
                key_cost: 1,
                cost_item: true,
                is_pure_ability_door: true,
                ability_door_bit: 0,
                is_progression_door: false,
                is_key_pocket_door: false,
                is_symmetric_entry: false,
            }],
            non_blockers: vec![NonBlockerEvent::Consumable(MacroConsumable {
                eid: 2,
                room_idx: 0,
                pos: (3, 1),
                ctype: ConsumableType::Atk,
                value: 2,
            })],
            initial_hero: make_basic_hero(1000, 1000, false),
            key_exchange: MacroKeyExchangePolicy::default(),
            config: MacroConfig::default(),
        };

        let s0 = MacroState::from_world(&world);
        let fr0 = compute_frontier(&world, &s0.cleared_blockers);
        // Fight monster FIRST -> door 1 becomes permanently declined!
        let s1 = apply_macro_action(
            &world,
            &s0,
            &fr0,
            &MacroAction::Battle {
                eid: 0,
                q_casts: 0,
                hp_loss: 0,
            },
        )
        .expect("battle succeeds");
        assert!(s1.declined_ability_doors.get(0));
        let fr1 = compute_frontier(&world, &s1.cleared_blockers);
        // Attempting to open declined ability door late MUST be rejected!
        assert!(apply_macro_action(
            &world,
            &s1,
            &fr1,
            &MacroAction::OpenDoor {
                eid: 1,
                use_bp: false
            }
        )
        .is_none());
    }

    #[test]
    fn test_key_exchange_policy_and_blood_pool_ratio() {
        // Test C2 blood_pool_fill_ratio = 0.49 via CollectFree with has_blood_pool=true
        let mut world = MacroWorld {
            map_id: "SYNTH_C2".to_string(),
            start_node: 0,
            num_comps: 1,
            num_monsters: 0,
            num_doors: 0,
            num_events: 1,
            exp_monsters_total: 0,
            seeds_total: 0,
            required_boss_eids: vec![],
            phase3_boss_rules: vec![],
            comps: vec![MacroCompNode {
                room_idx: 0,
                adj_blockers: vec![],
                free_events: vec![0],
                static_teleports: vec![],
                dynamic_teleports: vec![],
                heuristic_value: 0.0,
            }],
            blocker_topo: vec![],
            rooms: vec![MacroRoomInfo {
                room_idx: 0,
                room_id: "R0".to_string(),
                monster_eids: vec![],
                gem_cons_eids: vec![],
                allied_atk_bonus: 0.0,
                initial_remnant_kills: 0,
                has_crystal_res_monster: false,
            }],
            monsters: vec![],
            doors: vec![],
            non_blockers: vec![NonBlockerEvent::Consumable(MacroConsumable {
                eid: 0,
                room_idx: 0,
                pos: (1, 1),
                ctype: ConsumableType::Hp,
                value: 2000,
            })],
            initial_hero: make_basic_hero(1, 3000, true),
            key_exchange: MacroKeyExchangePolicy {
                allows_arbitrary_exchange: false,
                npc_nodes: vec![0],
                rules: vec![MacroKeyExchangeRule {
                    give_key_id: 1,
                    give_count: 3,
                    recv_key_id: 2,
                    recv_count: 1,
                    recv_gold: 0,
                    repeatable: true,
                }],
            },
            config: MacroConfig {
                blood_pool_fill_ratio: 0.49,
                ..MacroConfig::default()
            },
        };
        world.initial_hero.keys = [3, 0, 0, 0];

        let s0 = MacroState::from_world(&world);
        let fr0 = compute_frontier(&world, &s0.cleared_blockers);

        // Forbidden exchange must return None
        assert!(apply_macro_action(
            &world,
            &s0,
            &fr0,
            &MacroAction::KeyExchange { rule_idx: 0 }
        )
        .is_none());

        // CollectFree with blood pool + fill_ratio=0.49 banks overflow into hp_pool!
        let s1 = apply_macro_action(&world, &s0, &fr0, &MacroAction::CollectFree)
            .expect("collect free");
        assert_eq!(s1.hp, 1470);
        assert_eq!(s1.hp_pool, 531);

        // Enable exchange + NPC reachable -> legal!
        world.key_exchange.allows_arbitrary_exchange = true;
        let fr1 = compute_frontier(&world, &s1.cleared_blockers);
        let s2 = apply_macro_action(
            &world,
            &s1,
            &fr1,
            &MacroAction::KeyExchange { rule_idx: 0 },
        )
        .expect("exchange allowed when policy & NPC reachable");
        assert_eq!(s2.keys, [0, 1, 0, 0]);
    }

    #[test]
    fn test_validate_rejects_oob_indices_without_panic() {
        let mut world = MacroWorld {
            map_id: "OOB_TEST".to_string(),
            start_node: 0,
            num_comps: 1,
            num_monsters: 0,
            num_doors: 0,
            num_events: 0,
            exp_monsters_total: 0,
            seeds_total: 0,
            required_boss_eids: vec![],
            phase3_boss_rules: vec![],
            comps: vec![MacroCompNode {
                room_idx: 0,
                adj_blockers: vec![99], // OOB!
                free_events: vec![],
                static_teleports: vec![],
                dynamic_teleports: vec![],
                heuristic_value: 0.0,
            }],
            blocker_topo: vec![],
            rooms: vec![MacroRoomInfo {
                room_idx: 0,
                room_id: "R0".to_string(),
                monster_eids: vec![],
                gem_cons_eids: vec![],
                allied_atk_bonus: 0.0,
                initial_remnant_kills: 0,
                has_crystal_res_monster: false,
            }],
            monsters: vec![],
            doors: vec![],
            non_blockers: vec![],
            initial_hero: make_basic_hero(1000, 1000, false),
            key_exchange: MacroKeyExchangePolicy::default(),
            config: MacroConfig::default(),
        };
        assert!(world.validate().is_err());
        world.comps[0].adj_blockers.clear();
        world.comps[0].room_idx = 5; // OOB room!
        assert!(world.validate().is_err());
        world.comps[0].room_idx = 0;
        world.comps[0].free_events.push(999); // OOB free event!
        assert!(world.validate().is_err());
        world.comps[0].free_events.clear();
        assert!(world.validate().is_ok());
    }

    #[test]
    fn test_base_max_hp_zero_seed_cap_and_mana_core_pareto() {
        let mut hero = make_basic_hero(1450, 1450, false);
        hero.base_max_hp = 0;
        hero.level_caps.max_hp_max = 1500;
        hero.level_caps.equip_flat = [0, 0, 0, 0, 100];
        let world = MacroWorld {
            map_id: "SEED_CAP".to_string(),
            start_node: 0,
            num_comps: 1,
            num_monsters: 0,
            num_doors: 0,
            num_events: 0,
            exp_monsters_total: 0,
            seeds_total: 0,
            required_boss_eids: vec![],
            phase3_boss_rules: vec![],
            comps: vec![MacroCompNode {
                room_idx: 0,
                adj_blockers: vec![],
                free_events: vec![],
                static_teleports: vec![],
                dynamic_teleports: vec![],
                heuristic_value: 0.0,
            }],
            blocker_topo: vec![],
            rooms: vec![MacroRoomInfo {
                room_idx: 0,
                room_id: "R0".to_string(),
                monster_eids: vec![],
                gem_cons_eids: vec![],
                allied_atk_bonus: 0.0,
                initial_remnant_kills: 0,
                has_crystal_res_monster: false,
            }],
            monsters: vec![],
            doors: vec![],
            non_blockers: vec![],
            initial_hero: hero,
            key_exchange: MacroKeyExchangePolicy::default(),
            config: MacroConfig::default(),
        };
        let mut st = MacroState::from_world(&world);
        st.apply_ability_seed_id(78, &world.initial_hero.level_caps);
        // cur_base = max(0, 1450 - 100) = 1350 -> clamped to 1500 (+150) -> max_hp = 1600!
        assert_eq!(st.max_hp, 1600);
        assert_eq!(st.base_max_hp, 1500);

        // Pareto dominance MUST NOT prune higher mana_core_refills
        let mut a = st.clone();
        let mut b = st.clone();
        a.mana_core_refills = 0;
        b.mana_core_refills = 3;
        assert!(!pareto_dominates(&a, &b));
        assert!(pareto_dominates(&b, &a));
    }

    #[test]
    fn test_validate_door_nonblocker_eid_key_cost_and_chip_q_allied_and_large_hp() {
        let mut hero = make_basic_hero(1_500_000_000, 2_000_000_000, false);
        hero.has_blood_slash = true;
        hero.mp = 10;
        let mut ally_skills = HashMap::new();
        ally_skills.insert("自卫反击".to_string(), "".to_string());
        let ally = UniversalEnemySpec::from_raw(
            500,
            10,
            0,
            10,
            0,
            0.0,
            0.0,
            &["自卫反击".to_string()],
            &ally_skills,
        );
        let mut world = MacroWorld {
            map_id: "GUARD_TEST".to_string(),
            start_node: 0,
            num_comps: 1,
            num_monsters: 1,
            num_doors: 1,
            num_events: 3,
            exp_monsters_total: 0,
            seeds_total: 0,
            required_boss_eids: vec![],
            phase3_boss_rules: vec![],
            comps: vec![MacroCompNode {
                room_idx: 0,
                adj_blockers: vec![0, 1],
                free_events: vec![2],
                static_teleports: vec![],
                dynamic_teleports: vec![],
                heuristic_value: 0.0,
            }],
            blocker_topo: vec![
                MacroBlockerTopo {
                    room_idx: 0,
                    adj_comps: vec![0],
                    adj_blockers: vec![],
                    free_events: vec![],
                    static_teleports: vec![],
                    dynamic_teleports: vec![],
                },
                MacroBlockerTopo {
                    room_idx: 0,
                    adj_comps: vec![0],
                    adj_blockers: vec![],
                    free_events: vec![],
                    static_teleports: vec![],
                    dynamic_teleports: vec![],
                },
            ],
            rooms: vec![MacroRoomInfo {
                room_idx: 0,
                room_id: "R0".to_string(),
                monster_eids: vec![0],
                gem_cons_eids: vec![],
                allied_atk_bonus: 0.0,
                initial_remnant_kills: 0,
                has_crystal_res_monster: false,
            }],
            monsters: vec![MacroMonster {
                eid: 0,
                room_idx: 0,
                pos: (1, 0),
                name: "Ally".to_string(),
                exp: 0,
                gold: 0,
                is_exp_monster: false,
                is_boss: false,
                is_remnant: false,
                is_ice: false,
                is_construct: false,
                is_water: false,
                is_commander: false,
                aura_key_id: 0,
                aura_max_hp_bonus: 0.0,
                aura_atk_bonus: 0.0,
                enemy: ally,
            }],
            doors: vec![MacroDoor {
                eid: 1,
                room_idx: 0,
                pos: (2, 0),
                door_id: "R0:d0".to_string(),
                key_item_id: 1,
                key_cost: 1,
                cost_item: true,
                is_pure_ability_door: false,
                ability_door_bit: -1,
                is_progression_door: false,
                is_key_pocket_door: false,
                is_symmetric_entry: false,
            }],
            non_blockers: vec![NonBlockerEvent::Item(MacroItem {
                eid: 2,
                room_idx: 0,
                pos: (0, 1),
                item_id: 1,
                count: 1,
                is_ability_seed: false,
            })],
            initial_hero: hero,
            key_exchange: MacroKeyExchangePolicy::default(),
            config: MacroConfig::default(),
        };
        assert!(world.validate().is_ok());

        // Large HP regime check must not overflow i32
        let st = MacroState::from_world(&world);
        assert!(is_weiya_active(&world, st.hp, st.max_hp));
        assert_eq!(state_regime_flag(&world, &st), 1);

        // Defense-in-depth: ChipQ directly rejects allied unit
        let fr = compute_frontier(&world, &st.cleared_blockers);
        assert!(apply_macro_action(
            &world,
            &st,
            &fr,
            &MacroAction::ChipQ {
                eid: 0,
                damage: 10,
                heal: 10,
            }
        )
        .is_none());

        // Negative key_cost rejected
        world.doors[0].key_cost = -5;
        assert!(world.validate().is_err());
        world.doors[0].key_cost = 1;

        // Invalid key_item_id rejected
        world.doors[0].key_item_id = 5;
        assert!(world.validate().is_err());
        world.doors[0].key_item_id = 1;

        // Mismatched door eid rejected
        world.doors[0].eid = 99;
        assert!(world.validate().is_err());
        world.doors[0].eid = 1;

        // Mismatched non_blocker eid rejected
        world.non_blockers[0] = NonBlockerEvent::Item(MacroItem {
            eid: 99,
            room_idx: 0,
            pos: (0, 1),
            item_id: 1,
            count: 1,
            is_ability_seed: false,
        });
        assert!(world.validate().is_err());
    }

    #[test]
    fn test_chip_q_damage_dealt_preserved_after_eff_max_hp_shrink_and_mana_core_max_q() {
        // (a) Direct deterministic test: ChipQ on boss -> kill aura holder (shrinks eff_max_hp 900 -> 450)
        //     -> evaluate_monster_battle must yield chipped_loss < unchipped_loss.
        let mut hero = make_basic_hero(1200, 2000, false);
        hero.atk = 100;
        hero.base_atk = 100;
        hero.def = 0;
        hero.base_def = 0;
        hero.mdef = 0;
        hero.base_mdef = 0;
        hero.combat_spec.shield = 0;
        hero.spd = 10;
        hero.base_spd = 10;
        hero.mp = 2;
        hero.max_mp = 10;
        hero.has_blood_slash = true;

        let mut boss_skills = HashMap::new();
        boss_skills.insert("虚张声势".to_string(), "30".to_string());
        let boss_spec = UniversalEnemySpec::from_raw(
            450,
            400,
            0,
            10,
            0,
            0.0,
            0.0,
            &["虚张声势".to_string()],
            &boss_skills,
        );
        let aura_spec =
            UniversalEnemySpec::from_raw(100, 250, 0, 10, 0, 0.0, 0.0, &[], &HashMap::new());

        let world = MacroWorld {
            map_id: "CHIP_SHRINK_UNIT".to_string(),
            start_node: 0,
            num_comps: 1,
            num_monsters: 2,
            num_doors: 0,
            num_events: 2,
            exp_monsters_total: 1,
            seeds_total: 0,
            required_boss_eids: vec![0],
            phase3_boss_rules: vec![],
            comps: vec![MacroCompNode {
                room_idx: 0,
                adj_blockers: vec![0, 1],
                free_events: vec![],
                static_teleports: vec![],
                dynamic_teleports: vec![],
                heuristic_value: 0.0,
            }],
            blocker_topo: vec![
                MacroBlockerTopo {
                    room_idx: 0,
                    adj_comps: vec![0],
                    adj_blockers: vec![],
                    free_events: vec![],
                    static_teleports: vec![],
                    dynamic_teleports: vec![],
                },
                MacroBlockerTopo {
                    room_idx: 0,
                    adj_comps: vec![0],
                    adj_blockers: vec![],
                    free_events: vec![],
                    static_teleports: vec![],
                    dynamic_teleports: vec![],
                },
            ],
            rooms: vec![MacroRoomInfo {
                room_idx: 0,
                room_id: "R0".to_string(),
                monster_eids: vec![0, 1],
                gem_cons_eids: vec![],
                allied_atk_bonus: 0.0,
                initial_remnant_kills: 0,
                has_crystal_res_monster: false,
            }],
            monsters: vec![
                MacroMonster {
                    eid: 0,
                    room_idx: 0,
                    pos: (1, 0),
                    name: "T5ShrinkBoss".to_string(),
                    exp: 10,
                    gold: 0,
                    is_exp_monster: true,
                    is_boss: true,
                    is_remnant: false,
                    is_ice: false,
                    is_construct: false,
                    is_water: false,
                    is_commander: false,
                    aura_key_id: 0,
                    aura_max_hp_bonus: 0.0,
                    aura_atk_bonus: 0.0,
                    enemy: boss_spec,
                },
                MacroMonster {
                    eid: 1,
                    room_idx: 0,
                    pos: (2, 0),
                    name: "T5AuraMinion".to_string(),
                    exp: 0,
                    gold: 0,
                    is_exp_monster: false,
                    is_boss: false,
                    is_remnant: false,
                    is_ice: false,
                    is_construct: false,
                    is_water: false,
                    is_commander: false,
                    aura_key_id: 1,
                    aura_max_hp_bonus: 1.0,
                    aura_atk_bonus: 0.0,
                    enemy: aura_spec,
                },
            ],
            doors: vec![],
            non_blockers: vec![],
            initial_hero: hero,
            key_exchange: MacroKeyExchangePolicy::default(),
            config: MacroConfig::default(),
        };
        assert!(world.validate().is_ok());

        let st0 = MacroState::from_world(&world);
        let fr0 = compute_frontier(&world, &st0.cleared_blockers);
        let rctx_before = compute_live_room_ctx(&world, &st0, 0);
        let eff_before = compute_effective_enemy_max_hp(
            &world.monsters[0].enemy,
            Some(world.monsters[0].enemy.hp),
            rctx_before.aura_max_hp_bonus,
            rctx_before.alive_remnants,
            rctx_before.alive_constructs,
            rctx_before.alive_water,
            rctx_before.uncollected_gem_totals,
        );
        assert_eq!(eff_before, 900);

        // Step 1: ChipQ on boss eid=0 (weiya active: 1200 > 1000 -> qdmg=175, qheal=75)
        let st_chipped = apply_macro_action(
            &world,
            &st0,
            &fr0,
            &MacroAction::ChipQ {
                eid: 0,
                damage: 0,
                heal: 0,
            },
        )
        .expect("ChipQ on boss must succeed");
        assert_eq!(st_chipped.get_damage_dealt(0), Some(175));
        assert_eq!(st_chipped.hp, 1275);

        // Step 2: Kill aura holder eid=1 in both chipped and unchipped branches (shrinks boss eff_max_hp 900 -> 450)
        let fr_chip = compute_frontier(&world, &st_chipped.cleared_blockers);
        let st_chipped_shrunk = apply_macro_action(
            &world,
            &st_chipped,
            &fr_chip,
            &MacroAction::Battle {
                eid: 1,
                q_casts: 0,
                hp_loss: 0,
            },
        )
        .expect("Killing aura minion after chip_q must succeed");

        let mut st_unchipped_shrunk = apply_macro_action(
            &world,
            &st0,
            &fr0,
            &MacroAction::Battle {
                eid: 1,
                q_casts: 0,
                hp_loss: 0,
            },
        )
        .expect("Killing aura minion unchipped must succeed");
        // Give both states ample HP so we compare exact battle HP losses directly
        let mut st_chipped_eval = st_chipped_shrunk.clone();
        st_chipped_eval.hp = 5000;
        st_chipped_eval.max_hp = 5000;
        st_unchipped_shrunk.hp = 5000;
        st_unchipped_shrunk.max_hp = 5000;

        let rctx_after = compute_live_room_ctx(&world, &st_chipped_eval, 0);
        let eff_after = compute_effective_enemy_max_hp(
            &world.monsters[0].enemy,
            Some(world.monsters[0].enemy.hp),
            rctx_after.aura_max_hp_bonus,
            rctx_after.alive_remnants,
            rctx_after.alive_constructs,
            rctx_after.alive_water,
            rctx_after.uncollected_gem_totals,
        );
        assert_eq!(eff_after, 450);
        assert!(eff_after < eff_before);

        let (chipped_loss, _, _, _, _) =
            evaluate_monster_battle(&world, &st_chipped_eval, &rctx_after, 0, 0)
                .expect("Chipped battle after shrink must be winnable");
        let (unchipped_loss, _, _, _, _) =
            evaluate_monster_battle(&world, &st_unchipped_shrunk, &rctx_after, 0, 0)
                .expect("Unchipped battle after shrink must be winnable");
        assert_eq!(chipped_loss, 800);
        assert_eq!(unchipped_loss, 2080);
        assert!(chipped_loss < unchipped_loss);

        // (b) Beam/rollout expansion with mp=2, mana_core_refills=1, max_steps=1 must expand battle_q(q_casts=2)
        let mut h_mc = make_basic_hero(500, 500, false);
        h_mc.atk = 40;
        h_mc.base_atk = 40;
        h_mc.def = 0;
        h_mc.base_def = 0;
        h_mc.spd = 10;
        h_mc.base_spd = 10;
        h_mc.mp = 2;
        h_mc.max_mp = 10;
        h_mc.mana_core_refills = 1;
        h_mc.has_blood_slash = true;

        let mut cfg = MacroConfig::default();
        cfg.beam_width = 8;
        cfg.max_steps = 1;
        cfg.time_budget_ms = 1000;
        cfg.enable_q_skill = true;

        let mc_world = MacroWorld {
            map_id: "MANA_CORE_Q2_UNIT".to_string(),
            start_node: 0,
            num_comps: 1,
            num_monsters: 1,
            num_doors: 0,
            num_events: 1,
            exp_monsters_total: 1,
            seeds_total: 0,
            required_boss_eids: vec![0],
            phase3_boss_rules: vec![],
            comps: vec![MacroCompNode {
                room_idx: 0,
                adj_blockers: vec![0],
                free_events: vec![],
                static_teleports: vec![],
                dynamic_teleports: vec![],
                heuristic_value: 0.0,
            }],
            blocker_topo: vec![MacroBlockerTopo {
                room_idx: 0,
                adj_comps: vec![0],
                adj_blockers: vec![],
                free_events: vec![],
                static_teleports: vec![],
                dynamic_teleports: vec![],
            }],
            rooms: vec![MacroRoomInfo {
                room_idx: 0,
                room_id: "R0".to_string(),
                monster_eids: vec![0],
                gem_cons_eids: vec![],
                allied_atk_bonus: 0.0,
                initial_remnant_kills: 0,
                has_crystal_res_monster: false,
            }],
            monsters: vec![MacroMonster {
                eid: 0,
                room_idx: 0,
                pos: (1, 1),
                name: "HighDefTarget".to_string(),
                exp: 10,
                gold: 0,
                is_exp_monster: true,
                is_boss: true,
                is_remnant: false,
                is_ice: false,
                is_construct: false,
                is_water: false,
                is_commander: false,
                aura_key_id: 0,
                aura_max_hp_bonus: 0.0,
                aura_atk_bonus: 0.0,
                enemy: UniversalEnemySpec::from_raw(
                    100,
                    10,
                    100,
                    5,
                    0,
                    0.0,
                    0.0,
                    &[],
                    &HashMap::new(),
                ),
            }],
            doors: vec![],
            non_blockers: vec![],
            initial_hero: h_mc,
            key_exchange: MacroKeyExchangePolicy::default(),
            config: cfg,
        };
        let res = solve_macro_beam(&mc_world).expect("solve_macro_beam must succeed");
        assert!(res.victory);
        assert!(res.rust_replay_valid);
        assert_eq!(res.remaining_hp, 500);
        assert!(res.actions.iter().any(|a| matches!(
            a,
            MacroAction::Battle {
                eid: 0,
                q_casts: 2,
                ..
            }
        )));
    }
}

//! Compact, allocation-minimal state and world representations for `scarlet_rs`.
//!
//! Designed to match `scarlet/domain.py` + `scarlet/cradle_rules.py` v4 bit-for-bit
//! while packing consumed events into a `u128` bitmask and tracking damaged enemy
//! HPs in a sorted compact vector (`Vec<(u16, i32)>`).

/// Full C1-Relic v4 source-verified enemy trait parameters (ratios in basis points: 10_000 == 1.0).
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct CradleV4Traits {
    pub enemy_mp: i32,
    pub swagger_bps: i32,          // 虚张声势 (e.g. 3000 = +30%)
    pub quench_bonus: i32,         // 淬火之刃 (+flat physical dmg)
    pub swift_wing_bps: i32,       // 迅翼追击 (e.g. 2000 = +20%)
    pub ether_blade_bps: i32,      // 以太秘剑 (e.g. 5000 = 50% ATK magic, 0 = disabled)
    pub shield_block_flat: i32,    // 盾牌格挡 flat reduction
    pub shield_block_def_bps: i32, // 盾牌格挡 DEF ratio (e.g. 2500 = 25% DEF)
    pub bite_bps: i32,             // 撕咬 (+20% damage taken after first DEF-break)
    pub burst_uses: i32,           // 爆裂化合物 uses (1)
    pub burst_mult_bps: i32,       // 爆裂化合物 ATK mult (e.g. 10000 = 100%)
    pub burst_stun: i32,           // 爆裂化合物 stun actions (2)
    pub firestar_uses: i32,        // 焰火飞星 uses (5)
    pub firestar_charge: i32,      // 焰火飞星 charge ticks (4 or 5)
    pub firestar_mult_bps: i32,    // 焰火飞星 ATK mult (e.g. 60000 = 600%)
    pub thorns_bps: i32,           // 荆棘环身 reflect ratio (e.g. 2500 = 25%)
    pub kuxiu_bps: i32,            // 枯朽腐骨 map skill amp (e.g. 2500 = +25%, 5000 = +50%)
    pub immune_map_damage: bool,   // 命落终影
    pub unbeatable_melee: bool,    // 长河虚像
    pub bone_harvest_bps: i32,     // 敲骨吸髓 per remnant kill (e.g. 1000 = +10%)
    pub aura_max_hp_bps: i32,      // 不屈号令 map-wide HP aura (e.g. 5000 = +50%)
    pub remnant_kills: i32,        // Remnants killed on map
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum EnemyTraitProfile {
    /// Verified vanilla ATB combat (optional physical resistance).
    Vanilla,
    /// Verified 【迅翼追击】 (`extra_ratio`, e.g. 0.20 on 暗影魔蝠).
    SwiftWing { extra_ratio_bps: i32 }, // basis points: 2000 == 0.20
    /// Full C1-Relic v4 source-verified multi-trait simulation.
    CradleV4(CradleV4Traits),
    /// Unverified melee trait -> must return UNKNOWN on melee.
    Unverified,
}

#[derive(Clone, Debug)]
pub struct BattleSpec {
    pub hp: i32,
    pub attack: i32,
    pub defense: i32,
    pub speed: i32,
    pub phys_res: f64,
    pub melee_profile: EnemyTraitProfile,
    pub has_kuxiu: bool,
    pub skill_q_unverified: bool,
    pub mp_delta: i32,
}

#[derive(Clone, Debug)]
pub struct PickupSpec {
    pub key_a: i32,
    pub key_b: i32,
    pub key_c: i32,
    pub atk: i32,
    pub def: i32,
    pub shield: i32,
    pub speed: i32,
    pub hp_max: i32,
    pub hp_cur: i32,
    pub mp: i32,
}

#[derive(Clone, Debug)]
pub enum EventKindCore {
    Door { key_slot: u8 }, // 0=key_a, 1=key_b, 2=key_c
    Battle(BattleSpec),
    Pickup(PickupSpec),
    Unknown,
}

#[derive(Clone, Debug)]
pub struct EventSpecCore {
    pub id: u16,
    pub vertex: u16,
    pub priority: i32,
    pub once: bool,
    pub kind: EventKindCore,
}

#[derive(Clone, Debug)]
pub struct WorldCore {
    pub num_vertices: u16,
    pub goal_vertex: u16,
    /// Sorted outgoing neighbors per vertex (for deterministic action ordering).
    pub adj: Vec<Vec<u16>>,
    /// Events sorted by `(priority, id)` per vertex.
    pub events_at: Vec<Vec<u16>>,
    /// All event specifications indexed by `EventSpecCore::id`.
    pub events: Vec<EventSpecCore>,
    pub allow_blood_point: bool,
    pub allow_skill_q: bool,
    pub preemptive_hits: i32,
}

impl WorldCore {
    #[inline]
    pub fn has_edge(&self, src: u16, dst: u16) -> bool {
        self.adj
            .get(src as usize)
            .map(|nbrs| nbrs.binary_search(&dst).is_ok())
            .unwrap_or(false)
    }
}

/// Compact hashable logical state for exact Dijkstra & Pareto dominance pruning.
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct StateCore {
    pub vertex: u16,
    pub hp: i32,
    pub hp_max: i32,
    pub mp: i32,
    pub mp_max: i32,
    pub atk: i32,
    pub def: i32,
    pub shield: i32,
    pub speed: i32,
    pub key_a: i32,
    pub key_b: i32,
    pub key_c: i32,
    pub flower: i32,
    /// Bitmask of consumed/inactive events (supports up to 128 events with zero heap alloc).
    pub consumed_mask: u128,
    /// Sorted `(event_id, remaining_hp)` for active enemies damaged by map skills.
    pub damaged_enemies: Vec<(u16, i32)>,
}

impl StateCore {
    #[inline]
    pub fn is_consumed(&self, event_id: u16) -> bool {
        (self.consumed_mask & (1u128 << event_id)) != 0
    }

    #[inline]
    pub fn mark_consumed(&mut self, event_id: u16) {
        self.consumed_mask |= 1u128 << event_id;
        if let Ok(pos) = self.damaged_enemies.binary_search_by_key(&event_id, |&(id, _)| id) {
            self.damaged_enemies.remove(pos);
        }
    }

    #[inline]
    pub fn enemy_hp(&self, event_id: u16, base_hp: i32) -> i32 {
        match self.damaged_enemies.binary_search_by_key(&event_id, |&(id, _)| id) {
            Ok(pos) => self.damaged_enemies[pos].1,
            Err(_) => base_hp,
        }
    }

    #[inline]
    pub fn set_enemy_hp(&mut self, event_id: u16, new_hp: i32) {
        match self.damaged_enemies.binary_search_by_key(&event_id, |&(id, _)| id) {
            Ok(pos) => self.damaged_enemies[pos].1 = new_hp,
            Err(pos) => self.damaged_enemies.insert(pos, (event_id, new_hp)),
        }
    }

    #[inline]
    pub fn is_weiya(&self) -> bool {
        self.hp * 2 > self.hp_max
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ActionCore {
    Move(u16),
    CastSkillQ(u16),
    UseBloodPoint,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ObjectiveCore {
    MinHpThenSteps,
    MinStepsThenHp,
}

impl ObjectiveCore {
    #[inline]
    pub fn rank(self, cost: (i32, i32)) -> (i32, i32) {
        match self {
            ObjectiveCore::MinHpThenSteps => (cost.0, cost.1),
            ObjectiveCore::MinStepsThenHp => (cost.1, cost.0),
        }
    }
}

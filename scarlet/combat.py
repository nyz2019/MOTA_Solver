"""Composable combat engine for Chronicle of Scarlet: monster skills, speed initiative & weapon auto-selection."""
from dataclasses import dataclass, replace


@dataclass(frozen=True)
class MonsterTraits:
    """Rich monster skill/trait configuration for Chronicle of Scarlet enemies."""
    first_strike: int = 0
    magic_pierce: float = 0.0      # 0.0 = physical, 1.0 = ignores hero defense
    multi_hit: int = 1
    solid_cap: int = 0             # >0 caps hero per-hit damage
    break_armor_pct: float = 0.0   # extra pre-battle damage = int(hero_def * pct)
    counter_pct: float = 0.0       # per-hero-hit counter damage = int(hero_atk * pct)
    purify_pct: float = 0.0        # extra damage = int(hero_shield * pct)
    thorns_flat: int = 0           # flat damage taken each time hero strikes
    vampiric_pct: float = 0.0      # enemy heals int(dmg_dealt * pct) on each enemy strike
    shield_hp: int = 0             # enemy pre-HP shield absorbed before HP drops
    enrage_below_pct: float = 0.0  # when enemy HP <= hp * pct, enemy ATK multiplies
    enrage_atk_mult: float = 1.0
    speed: int = 0                 # if enemy.speed > hero.speed, enemy gains +1 initiative strike


def compute_battle_loss(
    enemy_hp: int,
    enemy_atk: int,
    enemy_def: int,
    traits: MonsterTraits,
    hero_atk: int,
    hero_def: int,
    hero_shield: int,
    hero_speed: int = 0,
    *,
    armor_pierce_pct: float = 0.0,
    damage_reduction_pct: float = 0.0,
    nuke_damage: int = 0,
    max_turns: int = 5000,
) -> int | None:
    """Compute exact HP loss for a Scarlet battle, using closed-form when static or turn simulation when stateful."""
    eff_enemy_def = int(enemy_def * (1.0 - min(1.0, armor_pierce_pct)))
    strike = hero_atk - eff_enemy_def
    if strike <= 0:
        return None
    if traits.solid_cap > 0 and strike > traits.solid_cap:
        strike = traits.solid_cap

    eff_hero_def = int(hero_def * (1.0 - min(1.0, traits.magic_pierce)))
    initiative_extra = traits.first_strike + (1 if traits.speed > hero_speed else 0)

    # Pre-battle / static extra damage components
    break_dmg = int(hero_def * traits.break_armor_pct) if traits.break_armor_pct > 0 else 0
    purge_dmg = int(hero_shield * traits.purify_pct) if (traits.purify_pct > 0 and hero_shield > 0) else 0
    counter_per_hit = int(hero_atk * traits.counter_pct) if traits.counter_pct > 0 else 0
    thorns_per_hit = traits.thorns_flat

    # Fast closed-form path when enemy has no stateful per-turn HP/ATK mutations
    if traits.vampiric_pct <= 0.0 and traits.enrage_below_pct <= 0.0:
        total_ehp = max(1, enemy_hp + traits.shield_hp - nuke_damage)
        hero_turns = (total_ehp - 1) // strike + 1
        hits_taken = hero_turns - 1 + initiative_extra
        retal = max(0, enemy_atk - eff_hero_def)
        combat_dmg = hits_taken * traits.multi_hit * retal
        reactive_dmg = hero_turns * (counter_per_hit + thorns_per_hit)
        raw_total = combat_dmg + reactive_dmg + break_dmg + purge_dmg
        reduced = int(raw_total * (1.0 - min(0.9, damage_reduction_pct)))
        return max(0, reduced - hero_shield)

    # Exact turn-by-turn simulation for vampiric / enrage / shield enemies
    cur_shield = traits.shield_hp
    cur_hp = enemy_hp
    if nuke_damage > 0:
        absorbed = min(cur_shield, nuke_damage)
        cur_shield -= absorbed
        cur_hp = max(1, cur_hp - (nuke_damage - absorbed))

    enrage_threshold = int(enemy_hp * traits.enrage_below_pct) if traits.enrage_below_pct > 0 else -1
    raw_total = break_dmg + purge_dmg

    # Enemy first-strike / speed-advantage hits before hero acts
    if initiative_extra > 0:
        cur_atk = int(enemy_atk * traits.enrage_atk_mult) if cur_hp <= enrage_threshold else enemy_atk
        per_hit = max(0, cur_atk - eff_hero_def)
        dealt = initiative_extra * traits.multi_hit * per_hit
        raw_total += dealt
        if traits.vampiric_pct > 0 and dealt > 0:
            cur_hp = min(enemy_hp, cur_hp + int(dealt * traits.vampiric_pct))

    turns = 0
    while cur_hp > 0:
        turns += 1
        if turns > max_turns:
            return None  # Infinite vampiric stall -> unwinnable

        # Hero attacks
        rem = strike
        if cur_shield > 0:
            ab = min(cur_shield, rem)
            cur_shield -= ab
            rem -= ab
        cur_hp -= rem
        raw_total += counter_per_hit + thorns_per_hit
        if cur_hp <= 0:
            break

        # Enemy retaliates
        cur_atk = int(enemy_atk * traits.enrage_atk_mult) if cur_hp <= enrage_threshold else enemy_atk
        per_hit = max(0, cur_atk - eff_hero_def)
        dealt = traits.multi_hit * per_hit
        raw_total += dealt
        if traits.vampiric_pct > 0 and dealt > 0:
            cur_hp = min(enemy_hp, cur_hp + int(dealt * traits.vampiric_pct))

    reduced = int(raw_total * (1.0 - min(0.9, damage_reduction_pct)))
    return max(0, reduced - hero_shield)


def select_best_weapon(region, enemy, state):
    """Analytically select the best weapon from inventory for a specific fight (O(|W|), zero search branching)."""
    weapons = region.weapons
    if not weapons:
        loss = region.battle_loss(enemy, state)
        return None, loss

    best_weapon = None
    best_loss = None
    for w_idx, weapon in enumerate(weapons):
        loss = region.battle_loss(enemy, state, weapon_override=weapon)
        if loss is None:
            continue
        if best_loss is None or loss < best_loss:
            best_loss = loss
            best_weapon = w_idx
    return best_weapon, best_loss

"""CE1, CE2, CE23 and Enemy_property.cal_enemy, ordinary M1 branch."""
from .model import Unsupported

SUPPORTED = frozenset({5,7,8,9,17,24,43})


def fight(world, state, enemy):
    if enemy.traits - SUPPORTED or enemy.drops:
        raise Unsupported(f"{enemy.name}: unimplemented traits/drop {sorted(enemy.traits-SUPPORTED)}")
    h = state.hero
    atk, defense, ward = world.stats(h)
    strike = atk - enemy.defense
    hits = enemy.hits if 8 in enemy.traits else 1
    retaliation = enemy.attack if 7 in enemy.traits else max(0,enemy.attack-defense)
    first = int(5 in enemy.traits)
    purge = ward*enemy.purge if 17 in enemy.traits and not h.count(60) else 0
    before = h.hp
    report = dict(event="battle", hero=dict(hp=h.hp, attack=atk, defense=defense,
                   ward=ward, equipped=h.equipped),
                  enemy=dict(id=enemy.id,name=enemy.name,hp=enemy.hp,attack=enemy.attack,
                             defense=enemy.defense),traits=sorted(enemy.traits))
    if strike > 0:
        turns = (enemy.hp + strike - 1)//strike
        raw = (turns-1+first)*hits*retaliation + purge
        absorbed = min(ward,raw)
        damage = raw-absorbed
        # Lossless hit sequence, including the last blow. No per-turn HP settlement.
        enemy_volley = ("enemy",retaliation,hits)
        sequence = []
        if first:
            sequence.append((1,[enemy_volley]))
        if turns>1:
            sequence.append((turns-1,[("hero",strike,1),enemy_volley]))
        sequence.append((1,[("hero",strike,1)]))
    else:
        damage = int("9"*64)  # S105 L320, cannot penetrate
        raw, absorbed, sequence = None, 0, []
    xp = enemy.xp
    gold = enemy.gold * (2 if h.count(20) else 1)
    h.xp += xp
    h.gold += gold
    state.hate += 2
    h.hp = max(0,h.hp-damage)
    state.dead = h.hp == 0
    report.update(sequence=sequence,raw=raw,ward_used=absorbed,purge=purge,loss=before-h.hp,
                  hp_after=h.hp,gold=gold,xp=xp,monster_dead=not state.dead)
    log = [report]
    if not state.dead:
        if h.level not in world.growth:
            raise Unsupported(f"growth check for level {h.level}")
        threshold, gains = world.growth[h.level]
        if h.xp >= threshold:   # one call, not a while-loop (CE1 #413)
            h.xp -= threshold
            h.level += 1
            a,d,m = gains
            h.attack += a
            h.defense += d
            h.ward += m
            log.append(dict(event="advance",level=h.level,xp=h.xp,gains=gains))
    return log


// Read-only observations around the hash-pinned upstream replay dispatcher.
import {DIRS} from '../src/game/star/engine.js'
import {MONSTERS} from '../src/game/star/data.js'

// Capture map inputs before an ordinary move, independent of the engine's
// resulting HP and aura events. The Python checks apply the numerical rules.
function moveTarget(state, action) {
  const [dx, dy] = DIRS[action.dir]
  const x = state.hero.x + dx
  const y = state.hero.y + dy
  const entities = state.world[state.floor].ents
  const target = entities[`${x},${y}`]
  const auras = []
  for (const [nx, ny] of Object.values(DIRS)) {
    const neighbour = entities[`${x + nx},${y + ny}`]
    const aura = MONSTERS[neighbour?.id]?.traits?.find(trait => trait.type === 'aura')
    if (aura) auras.push(aura.damage)
  }
  return {pickup: target?.kind === 'item' ? target.id : null, auras}
}

export function createProbe(selected, initialState, defs) {
  const checkpoints = []
  const counts = {aura_hits: 0, aura_damage: 0, compass_uses: 0, mirror_uses: 0}
  let minimumHp = initialState.hero.hp

  function snapshot(state, fields, action) {
    const values = {}
    for (const field of fields) {
      if (field === 'position') {
        values[field] = [state.floor, state.hero.x, state.hero.y]
      } else if (field === 'target_entry') {
        const entry = defs[action.to]?.entry
        values[field] = entry ? [entry.x, entry.y] : null
      } else if (field === 'mirror_target') {
        const world = state.world[state.floor]
        const size = world.terr.length
        const x = size - 1 - state.hero.x
        const y = size - 1 - state.hero.y
        values[field] = {size, terrain: world.terr[y][x], occupied: Boolean(world.ents[`${x},${y}`])}
      } else if (field === 'move_target') {
        values[field] = moveTarget(state, action)
      } else {
        values[field] = structuredClone(field.split('.').reduce((value, key) => value?.[key], state) ?? null)
      }
    }
    return values
  }

  return {
    before(step, action, state) {
      if (selected[step]) return snapshot(state, selected[step].before, action)
    },
    after(step, action, state, before, result) {
      const events = Array.isArray(result) ? result : result.events ?? []
      for (const event of events) {
        if (event.type === 'aura') {
          counts.aura_hits++
          counts.aura_damage += event.damage
        }
      }
      if (action.step === 'compass') counts.compass_uses++
      if (action.step === 'mirror') counts.mirror_uses++
      minimumHp = Math.min(minimumHp, state.hero.hp)
      if (before) {
        const after = snapshot(state, selected[step].after, action)
        checkpoints.push({step, action, before, after, events})
      }
    },
    report(actions, state) {
      const {hp, atk, def, gold} = state.hero
      return {
        summary: {actions, minimum_hp: minimumHp, ...counts, floor: state.floor, won: state.ended,
          hp, atk, def, gold},
        checkpoints,
      }
    },
  }
}

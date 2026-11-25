// Run solver-selected directions through the pinned ordinary-game engine.
import {readFileSync} from 'node:fs'
import {CONSUMABLES, KEYS} from '../src/game/star/data.js'
import {buyAltar, createGame, DIRS, moveHero} from '../src/game/star/engine.js'
import {consumableEffect} from '../src/game/star/rules.js'
import first from '../src/game/star/maps/floors-01-04.js'
import next from '../src/game/star/maps/floors-05-15.js'

const defs = Object.fromEntries([...first, ...next].filter(f => f.index <= 5).map(f => [f.index, f]))
const position = s => [s.floor, s.hero.x, s.hero.y]
function stats(s) {
  const {hp, atk, def, keys, gold} = s.hero
  return {hp, atk, def, gold, keys: [keys.yellowKey, keys.blueKey, keys.redKey], purchases: s.altarBuys}
}

function move(s, direction) {
  const [dx, dy] = DIRS[direction]
  const target = [s.floor, s.hero.x + dx, s.hero.y + dy]
  const events = moveHero(s, defs, direction)
  const pickup = events.find(e => e.type === 'pickup')?.id ?? null
  const gain = CONSUMABLES[pickup] ? consumableEffect(pickup, target[0]) : null
  return {target, landing: position(s), type: events[0].type,
    pickup, pickupKind: KEYS[pickup] ? 'key' : gain?.hp ? 'hp' : gain ? 'stat' : null, npc: events[0].npc,
    enemy: events[0].id, key: events[0].key}
}

function replay(actions) {
  const s = createGame(defs)
  return actions.map(({walk, contact, choice}) => {
    const walks = walk.map(direction => ({...move(s, direction), ...stats(s)}))
    const origin = position(s)
    const interaction = move(s, contact)
    let cost = null
    if (choice !== undefined) {
      if (interaction.npc !== 'altar' || s.floor !== 4) throw Error('Expected contact with 4F altar')
      const before = s.hero.gold
      const purchase = buyAltar(s, defs, choice)
      if (!purchase.ok) throw Error(purchase.text)
      cost = before - s.hero.gold
    }
    return {walks, origin, interaction, cost, ...stats(s)}
  })
}

const inputs = JSON.parse(readFileSync(process.argv[2], 'utf8'))
console.log(JSON.stringify(inputs.map(replay)))

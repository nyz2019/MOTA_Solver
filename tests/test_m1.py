import unittest

from mota.demo import replay
from mota.maps import DEFAULT_DATA, opening, read_world
from mota.model import Action, Enemy, Event, Floor, Hero, Shop, State, World
from mota.simulator import Simulator


def room(events=(), enemies=()):
    width,height = 7,5
    f = Floor(1,0,width,height,((1,0,0),)*(width*height),
              (0,0)+(0,)*387+(15,15,15), (5,0)+(0,)*390,
              {e.id:e for e in events},(3,2))
    s = State(1,(1,2),Hero(100,10,3,4),{0})
    w = World({1:f},{m.id:m for m in enemies},{1:(100,100,100),2:(110,110,110)},
              {1:(10,(0,1,0)),2:(20,(0,0,5)),3:(30,(1,0,0))})
    return Simulator(w),s


class Actions(unittest.TestCase):
    def run_action(self,sim,s,kind,arg=None,status="ok"):
        r = sim.step(s,Action(kind,arg))
        self.assertEqual(r.status,status,r.log)
        return r

    def test_wall_and_pickaxe(self):
        sim,s = room()
        f = sim.world.floors[1]
        cells = list(f.layers)
        cells[16] = (1,390,0)  # (2,2)
        f.layers = tuple(cells)
        s.hero.give(9,1)
        r = self.run_action(sim,s,"walk","right","illegal")
        self.assertEqual((r.state.pos,r.state.facing),((1,2),"right"))
        r = self.run_action(sim,r.state,"pickaxe","right")
        self.assertEqual((r.state.pos,r.state.hero.count(9),r.state.broken),
                         ((1,2),0,{(1,(2,2))}))
        self.assertEqual(self.run_action(sim,r.state,"walk","right").state.pos,(2,2))
        self.assertEqual(s.broken,set())

    def test_front_or_contact_pickup(self):
        sim,s = room([Event(5,"黄钥匙",(2,2),"item",1)])
        for kind in ("walk","interact"):
            with self.subTest(kind=kind):
                r = self.run_action(sim,s,kind,"right").state
                self.assertEqual((r.pos,r.hero.count(1)),((1,2),1))
                self.assertEqual(self.run_action(sim,r,"walk","right").state.pos,(2,2))
        self.assertEqual(s.hero.count(1),0)

    def test_green_and_cap(self):
        sim,s = room([Event(1,"绿钥匙",(2,2),"item",41)])
        self.run_action(sim,s,"walk","right","illegal")
        s.no_green = False
        s.hero.give(41,999)
        r = self.run_action(sim,s,"interact","right").state
        self.assertEqual(r.hero.count(41),999)
        self.assertEqual(r.done,{(1,1)})

    def test_door_stays_and_pays(self):
        sim,s = room([Event(1,"黄门",(2,2),"door",1)])
        self.run_action(sim,s,"walk","right","illegal")
        s.hero.give(1,1)
        r = self.run_action(sim,s,"walk","right").state
        self.assertEqual((r.pos,r.hero.count(1),r.done),((1,2),0,{(1,1)}))

    def battle(self,traits=(),hp=100,ward=4):
        m = Enemy(7,"test",20,9,3,6,2,frozenset(traits),3,3)
        sim,s = room([Event(7,"怪物007",(2,2),"monster",7)],[m])
        s.hero.hp,s.hero.ward = hp,ward
        return sim,s

    def test_battle_breakdown(self):
        sim,s = self.battle()
        r = self.run_action(sim,s,"walk","right")
        b = r.log[0]
        self.assertEqual((b["raw"],b["ward_used"],b["loss"]),(12,4,8))
        self.assertEqual(b["sequence"],[(2,[("hero",7,1),("enemy",6,1)]),(1,[("hero",7,1)])])
        self.assertEqual((r.state.pos,r.state.hero.hp,r.state.hero.xp,r.state.hero.gold,
                          r.state.killed,r.state.hate),((1,2),92,2,6,{(1,7)},2))

    def test_first_strike_combo_magic(self):
        sim,s = self.battle([5,7,8])
        r = self.run_action(sim,s,"interact","right")
        b = r.log[0]
        self.assertEqual((b["raw"],b["ward_used"],r.state.hero.hp),(81,4,23))
        self.assertEqual(b["sequence"][0],(1,[("enemy",9,3)]))

    def test_exactly_lethal(self):
        sim,s = self.battle(hp=8)
        r = self.run_action(sim,s,"walk","right","dead")
        self.assertEqual((r.state.hero.hp,r.state.hero.gold,r.state.killed),(0,6,set()))
        self.assertFalse(r.log[0]["monster_dead"])
        self.run_action(sim,r.state,"walk","right","illegal")

    def test_purification(self):
        sim,s = self.battle([17])
        r = self.run_action(sim,s,"walk","right")
        self.assertEqual((r.log[0]["purge"],r.log[0]["loss"]),(12,20))
        s.hero.ward = 5
        self.assertEqual(self.run_action(sim,s,"walk","right").log[0]["loss"],22)

    def test_xp_overflow_two_checks(self):
        m = Enemy(1,"test",1,0,0,xp=35)
        sim,s = room([Event(1,"怪物001",(2,2),"monster",1),
                      Event(2,"怪物001",(1,3),"monster",1)],[m])
        r = self.run_action(sim,s,"walk","right").state
        self.assertEqual((r.hero.level,r.hero.xp,r.hero.defense,r.hero.ward),(2,25,4,4))
        r = self.run_action(sim,r,"walk","down").state
        self.assertEqual((r.hero.level,r.hero.xp,r.hero.defense,r.hero.ward),(3,40,4,9))

    def test_equip_rounding_and_switch_back(self):
        sim,s = room()
        s.hero.insights.add(2)
        r = self.run_action(sim,s,"equip",2).state
        self.assertEqual(sim.world.stats(r.hero),(11,3,4))
        r = self.run_action(sim,r,"equip",1).state
        self.assertEqual(sim.world.stats(r.hero),(10,3,4))
        self.assertEqual((r.hero.hp,r.hero.gold),(100,0))
        self.run_action(sim,r,"equip",4,"illegal")

    def test_shop_then_upgrade_then_hp(self):
        sim,s = room([Event(2,"upgrade",(2,2),"upgrade",5)])
        s.shop = Shop(price=10,gain=2,remote=True)
        s.hero.gold = 50
        r = self.run_action(sim,s,"buy","attack").state
        self.assertEqual((r.hero.attack,r.hero.gold,r.shop.price),(12,40,13))
        r = self.run_action(sim,r,"turn","right").state
        r = self.run_action(sim,r,"upgrade").state
        self.assertEqual((r.shop.gain,r.shop.price),(5,13))
        r = self.run_action(sim,r,"buy","defense").state
        r = self.run_action(sim,r,"buy","hp").state
        self.assertEqual((r.hero.defense,r.hero.hp,r.hero.gold,r.shop.price,r.shop.bought),
                         (8,1350,11,19,3))
        self.run_action(sim,r,"buy","hp","illegal")

    def test_consume_and_single_use_exchange(self):
        sim,s = room([Event(1,"exchange",(1,3),"exchange",({1:2},{2:1},10))])
        s.hero.give(1,1)
        self.run_action(sim,s,"exchange",status="illegal")
        self.assertEqual(s.hero.count(1),1)
        s.hero.give(1,1)
        r = self.run_action(sim,s,"exchange").state
        self.assertEqual((r.hero.count(1),r.hero.count(2),r.hero.hp),(0,1,110))
        self.run_action(sim,r,"exchange",status="illegal")
        r.hero.give(32,1)
        r = self.run_action(sim,r,"potion").state
        self.assertEqual((r.hero.hp,r.hero.count(32)),(185,0))

    def test_real_ce41_shop_upgrade_offer(self):
        sim,s = room()
        s.shop = Shop(price=697,gain=3_000_000_000_000,remote=True)
        s.hero.gold = 3000
        r = self.run_action(sim,s,"buy","attack").state
        self.assertEqual((r.shop.price,r.shop.offer),(700,1))
        self.run_action(sim,r,"walk","left","illegal")
        declined = self.run_action(sim,r,"shop_offer","decline").state
        self.assertEqual((declined.shop.price,declined.shop.offer),(700,0))
        r = self.run_action(sim,r,"shop_offer","accept").state
        self.assertEqual((r.shop.gain,r.shop.price,r.shop.increment,r.shop.offer),
                         (15_000_000_000_000,1400,6,0))
        r = self.run_action(sim,r,"buy","defense").state
        self.assertEqual((r.shop.price,r.hero.gold,r.shop.bought),(1406,903,2))

    def test_flight_skips_field_and_chase(self):
        m = Enemy(9,"field:<7<",1,1,0,traits=frozenset({9}),radius=1,field_damage=7)
        c = Enemy(43,"chaser",1,1,0,traits=frozenset({43}))
        sim,s = room([Event(4,"怪物009",(5,1),"monster",9),
                      Event(5,"怪物043",(3,2),"monster",43)],[m,c])
        s.hero.give(13,2)
        r = self.run_action(sim,s,"fly").state
        self.assertEqual((r.pos,r.hero.hp,r.positions,r.hero.count(13)),((5,2),100,{},1))
        f = sim.world.floors[1]
        f.events[10] = Event(10,"宝石",(1,2),"stat",("attack",1))
        self.run_action(sim,r,"fly",status="illegal")

    def test_fields_each_step_and_stack(self):
        m = Enemy(9,"field:<7<",1,1,0,traits=frozenset({9}),radius=2,field_damage=7)
        sim,s = room([Event(1,"怪物009",(3,1),"monster",9),
                      Event(2,"怪物009",(3,3),"monster",9)],[m])
        r = self.run_action(sim,s,"walk","right").state
        self.assertEqual(r.hero.hp,86)
        r = self.run_action(sim,r,"walk","right").state
        self.assertEqual(r.hero.hp,72)
        r.hero.give(44,1)
        self.assertEqual(self.run_action(sim,r,"walk","right").state.hero.hp,72)

    def test_chase_over_gem(self):
        m = Enemy(43,"chaser",1,1,0,traits=frozenset({43}))
        sim,s = room([Event(1,"怪物043",(0,2),"monster",43),
                      Event(2,"蓝宝石:1",(1,2),"stat",("defense",1))],[m])
        s.pos = (4,1)
        r = self.run_action(sim,s,"walk","down").state
        self.assertEqual(r.positions[(1,1)],(1,2))
        self.assertEqual([e.id for e in sim.world.floors[1].at(r,(1,2))],[1,2])
        self.assertEqual(r.hero.defense,3)

    def test_unverified_map_effect_rolls_back(self):
        m = Enemy(42,"thrower",1,1,0,traits=frozenset({42}))
        sim,s = room([Event(1,"怪物042",(5,2),"monster",42)],[m])
        r = self.run_action(sim,s,"walk","right","unsupported")
        self.assertIs(r.state,s)
        self.assertEqual(s.pos,(1,2))
        s.auto_loot = True
        self.run_action(sim,s,"interact","right","unsupported")


@unittest.skipUnless((DEFAULT_DATA / "Tilesets.rxdata").is_file(), "optional 炒鸡蛋魔塔 data unavailable")
class RealGame(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.world = read_world()
        cls.sim = Simulator(cls.world)

    def test_map_and_initialization(self):
        f = self.world.floors[9]
        self.assertEqual((f.number,f.width,f.height,len(f.events)),(1,20,15,55))
        self.assertEqual((f.events[15].kind,f.events[15].arg),("monster",1))
        self.assertEqual(f.events[24].arg,9)
        self.assertEqual(self.world.enemies[11].traits,frozenset({7}))
        s = opening()
        self.assertEqual((s.floor,s.pos,s.hero.hp,s.hero.attack,s.hero.gold,s.hero.xp,
                          s.hero.inventory,s.dead),(1,(12,1),0,0,0,0,{},False))

    def test_real_replay(self):
        rows = list(replay())
        battle = next(e for a,s,log in rows for e in log if e["event"]=="battle")
        self.assertEqual((battle["raw"],battle["hp_after"],battle["xp"]),(38,62,1))
        s = rows[-1][1]
        self.assertEqual((s.floor,s.pos,s.hero.hp,s.hero.attack,s.hero.count(1)),
                         (9,(9,12),62,1,0))
        self.assertIn((9,26),s.done)
        self.assertEqual(s.killed,{(9,15)})
        self.assertEqual(s.visited,{0,1})

    def test_real_teleport_direction_and_same_floor(self):
        s = opening()
        s.floor,s.pos = 9,(12,9)
        s.visited = {0,1,2,5}
        self.assertEqual(self.sim.teleport_targets(s),{})
        s.hero.give(12,1)
        self.assertEqual(self.sim.teleport_targets(s),{0:2,1:1,2:1,5:1})
        r = self.sim.step(s,Action("teleport",2))
        self.assertEqual((r.status,r.state.floor,r.state.pos,r.state.hero.count(12)),
                         ("ok",10,(17,2),1))
        r = self.sim.step(r.state,Action("teleport",1))
        self.assertEqual((r.state.floor,r.state.pos),(9,(17,2)))
        r = self.sim.step(r.state,Action("teleport",1))
        self.assertEqual(r.state.pos,(7,12))
        self.assertEqual(self.sim.step(s,Action("teleport",4)).status,"illegal")
        self.assertEqual(self.sim.step(s,Action("teleport",5)).status,"unsupported")

    def test_real_flight_center(self):
        s = opening()
        s.floor,s.pos = 9,(7,12)
        s.hero.give(13,1)
        # Reflection (17,2) is the up staircase, not an empty landing.
        self.assertEqual(self.sim.step(s,Action("fly")).status,"illegal")
        s.pos = (7,9)  # -> (17,5), an empty corridor
        r = self.sim.step(s,Action("fly"))
        self.assertEqual((r.status,r.state.pos,r.state.hero.count(13)),("ok",(17,5),0))

    def test_unknown_event_not_floor(self):
        s = opening()
        s.floor,s.pos = 9,(16,6)
        r = self.sim.step(s,Action("walk","up"))
        self.assertEqual(r.status,"unsupported")
        self.assertIn("机关门",r.log[0])


if __name__=="__main__":
    unittest.main()


"""Discrete RGSS actions at input boundaries, with presentation frames omitted."""
from copy import deepcopy
from .combat import SUPPORTED, fight
from .model import Action, BACK, BIT, DIR, Illegal, Result, Unsupported


class Simulator:
    def __init__(self, world):
        self.world = world

    def step(self, state, action):
        if state.dead:
            return Result("illegal",state,["death event already reached"])
        new = deepcopy(state)
        log = []
        try:
            floor = self.world.floors.get(state.floor)
            if floor is None:
                raise Unsupported(f"current map {state.floor} is not loaded")
            if floor.unsupported:
                raise Unsupported(floor.unsupported)
            if state.auto_loot or state.auto_zero_damage:
                raise Unsupported("frame-driven pickup/battle queue (switch 199/198)")
            if state.eternal_river:
                if action.kind=="fly":
                    raise Illegal("flight disabled in eternal river")
                raise Unsupported("eternal river rules")
            self._apply(new,floor,action,log)
        except Unsupported as exc:
            return Result("unsupported",state,[str(exc)])
        except Illegal as exc:
            # A direction input turns the hero even when its destination is blocked.
            stopped = deepcopy(state)
            if not state.shop.offer and action.kind in {"walk","interact","pickaxe"} and action.arg in DIR:
                stopped.facing = action.arg
            return Result("illegal",stopped,[str(exc)])
        return Result("dead" if new.dead else "ok",new,log)

    @staticmethod
    def _side(s,f,p,d):
        if not f.inside(p):
            return False
        tiles = f.tiles(p,s)
        if tiles[2] in (616,617,618,619,606,614,620,621,622,598):
            raise Unsupported("directional terrain")
        stack = [e.tile for e in f.at(s,p) if e.tile] + list(reversed(tiles))
        for tile in stack:
            if f.passages[tile] & BIT[d]:
                return False
            if f.priorities[tile] == 0:
                return True
        return True

    def _can_walk(self,s,f,p,q,d):
        return self._side(s,f,p,d) and self._side(s,f,q,BACK[d])

    def _land(self,s,number,eid,log):
        f = self.world.floor_number(number)
        if f.unsupported or eid not in f.events:
            raise Unsupported(f"unverified arrival on floor {number}, event {eid}")
        s.floor,s.pos,s.facing = f.id,f.events[eid].pos,"down"
        s.visited.add(number)
        log.append(dict(event="transfer",floor=f.id,landing=eid,pos=s.pos))

    def teleport_targets(self,s):
        f = self.world.floors[s.floor]
        if not s.hero.count(12) or f.number is None or s.no_teleport:
            return {}
        return {n: 2 if n<f.number or (n==f.number and n<s.threshold97) else 1
                for n in s.visited}

    def _apply(self,s,f,a,log):
        h = s.hero
        shop = s.shop
        if shop.offer:
            if a.kind!="shop_offer" or a.arg not in ("accept","decline"):
                raise Illegal("finish the CE41 shop upgrade choice")
            stage = shop.offer
            if a.arg=="accept":
                shop.price *= 2
                shop.gain *= 5
                shop.increment *= 2
            shop.offer = 2 if stage==1 and shop.gain==15_000_000_000_000 and shop.price>=4800 else 0
            log.append(dict(event="shop_offer",choice=a.arg,price=shop.price,
                            gain=shop.gain,increment=shop.increment,next_offer=shop.offer))
            return
        if a.kind == "teleport":
            targets = self.teleport_targets(s)
            if a.arg not in targets:
                raise Illegal("unvisited floor or no transporter")
            self._land(s,a.arg,targets[a.arg],log)
            return
        if a.kind == "fly":
            self._require_item(h,13)
            q = (2*f.center[0]-s.pos[0],2*f.center[1]-s.pos[1])
            if not f.inside(q) or any(f.passages[t] != 0 for t in f.tiles(q,s)):
                raise Illegal("flight landing fails three-layer passage check")
            objects = f.at(s,q)
            records = [e for e in f.events.values() if s.positions.get((f.id,e.id),e.pos)==q]
            if len(records)>1:
                raise Unsupported("flight landing with overlapping event records")
            if objects and objects[0].name != "trap":
                raise Illegal("occupied flight landing")
            h.give(13,-1)
            s.pos = q
            log.append(dict(event="fly",pos=q))
            return
        if a.kind == "equip":
            if a.arg not in h.insights and a.arg!=0:
                raise Illegal("unowned insight")
            if a.arg not in self.world.rates:
                raise Unsupported(f"insight {a.arg}")
            h.equipped = a.arg
            log.append(dict(event="equip",id=a.arg,stats=self.world.stats(h)))
            return
        if a.kind == "potion":
            self._require_item(h,32)
            h.give(32,-1)
            h.hp += 75  # CE9 / CE21 V61 opening value
            log.append(dict(event="potion",item=32,hp=h.hp))
            return
        if a.kind == "buy":
            dx,dy = DIR[s.facing]
            front = f.at(s,(s.pos[0]+dx,s.pos[1]+dy))
            if not s.shop.remote and not any(e.kind=="shop" for e in front):
                raise Illegal("shop unavailable")
            self._buy(s,a.arg,log)
            return
        if a.kind in {"upgrade","exchange","beta"}:
            target_kind = {"exchange":"exchange","upgrade":"upgrade","beta":"beta"}[a.kind]
            dx,dy = DIR[s.facing]
            targets = [e for e in f.at(s,(s.pos[0]+dx,s.pos[1]+dy)) if e.kind==target_kind]
            if len(targets)!=1:
                raise Illegal("face an unused matching event")
            e = targets[0]
            if a.kind=="upgrade":
                s.shop.gain = e.arg
            elif a.kind=="exchange":
                costs,items,hp = e.arg
                for item,count in costs.items():
                    self._require_item(h,item,count)
                if s.no_green and 41 in items:
                    raise Illegal("green key excluded")
                for item,count in costs.items():
                    h.give(item,-count)
                for item,count in items.items():
                    h.give(item,count)
                h.hp += hp
            else:
                if a.arg not in ("accept","decline") or (s.no_green and a.arg=="accept"):
                    raise Illegal("select a permitted response")
                h.attack += 1
                if a.arg=="accept":
                    h.attack += 3
                    h.give(41,1)
            s.done.add((f.id,e.id))
            log.append(dict(event=a.kind,id=e.id,choice=a.arg))
            return
        if a.kind not in {"turn","walk","interact","pickaxe"} or a.arg not in DIR:
            raise Illegal("unknown action or direction")
        s.facing = a.arg
        if a.kind=="turn":
            log.append(dict(event="turn",direction=a.arg))
            return
        dx,dy = DIR[a.arg]
        q = s.pos[0]+dx,s.pos[1]+dy
        if not f.inside(q):
            raise Illegal("map boundary")
        events = f.at(s,q)
        if a.kind=="pickaxe":
            self._require_item(h,9)
            if any(e.name in ("暗墙","怪物613") for e in events):
                raise Unsupported("event-specific pickaxe target")
            if f.tiles(q,s)[1] not in (389,390,391):
                raise Illegal("no breakable middle-layer wall")
            h.give(9,-1)
            s.broken.add((f.id,q))
            log.append(dict(event="break",pos=q))
            return
        active = [e for e in events if e.kind not in ("inert","parallel17")]
        if len(active)>1:
            raise Unsupported("multiple active events require frame-order resolution")
        e = active[0] if active else None
        if e and e.kind!="stair":
            self._touch(s,f,e,log)
            return
        if a.kind=="interact":
            raise Illegal("no front-touch event")
        if not self._can_walk(s,f,s.pos,q,a.arg):
            raise Illegal("blocked terrain")
        s.pos = q
        log.append(dict(event="move",pos=q))
        self._on_step(s,f,log)
        if e and not s.dead:
            self._land(s,f.number+e.arg,1 if e.arg==1 else 2,log)

    @staticmethod
    def _require_item(h,item,count=1):
        if h.count(item)<count:
            raise Illegal(f"need {count} of item {item}")

    @staticmethod
    def _buy(s,stat,log):
        shop,h = s.shop,s.hero
        if stat not in ("attack","defense","hp"):
            raise Illegal("unknown CE14 purchase")
        if h.gold<shop.price:
            raise Illegal("insufficient gold")
        if shop.gain<=0:
            raise Unsupported("shop offer not initialized")
        cost = shop.price
        amount = shop.gain * (250*(1+shop.hp_tier) if stat=="hp" else 1)
        h.gold -= cost
        setattr(h,stat,getattr(h,stat)+amount)
        shop.increment = shop.increment or 3
        shop.price += shop.increment
        shop.bought += 1
        if shop.gain==3_000_000_000_000 and shop.price>=700:
            shop.offer = 1
        elif shop.gain==15_000_000_000_000 and shop.price>=4800:
            shop.offer = 2
        if shop.offer and not shop.remote:
            raise Unsupported("CE41 upgrade also changes the local caller's self switch")
        log.append(dict(event="buy",stat=stat,gain=amount,cost=cost,next_price=shop.price))
        if shop.offer:
            log.append(dict(event="upgrade_offered",stage=shop.offer))

    def _touch(self,s,f,e,log):
        h = s.hero
        key = f.id,e.id
        if e.kind=="monster":
            self._check_passives(s,f,walking=False)
            log.extend(fight(self.world,s,self.world.enemies[e.arg]))
            if s.dead:
                return
            s.killed.add(key)
        elif e.kind=="door":
            if e.arg:
                self._require_item(h,e.arg)
                h.give(e.arg,-1)
        elif e.kind=="item":
            if e.arg==41 and s.no_green:
                raise Illegal("green key excluded")
            h.give(e.arg,1)
        elif e.kind=="stat":
            stat,amount = e.arg
            setattr(h,stat,getattr(h,stat)+amount)
        elif e.kind=="intro_npc":
            pass  # text, wait, CE13
        elif e.kind in ("beta","exchange","upgrade","shop"):
            raise Illegal(f"use the {e.kind} choice action facing this event")
        else:
            raise Unsupported(f"Map{f.id:03} event {e.id} {e.name}")
        s.done.add(key)
        log.append(dict(event="resolved",kind=e.kind,id=e.id,value=e.arg,pos=s.pos))

    def _check_passives(self,s,f,walking):
        pincers = 0
        for e in f.events.values():
            if e.kind!="monster" or (f.id,e.id) in s.done:
                continue
            traits = self.world.enemies[e.arg].traits
            pincers += int(24 in traits)
            other = traits - SUPPORTED
            if other:
                raise Unsupported(f"active map ability {sorted(other)} on event {e.id}")
        if walking and pincers>=2:
            raise Unsupported("paired pincer movement response")

    def _on_step(self,s,f,log):
        self._check_passives(s,f,walking=True)
        monsters = [e for e in f.events.values() if e.kind=="monster" and (f.id,e.id) not in s.done]
        for e in monsters:
            m = self.world.enemies[e.arg]
            if 9 not in m.traits or s.hero.count(44):
                continue
            p = s.positions.get((f.id,e.id),e.pos)
            dx,dy = abs(s.pos[0]-p[0]),abs(s.pos[1]-p[1])
            if (dx+dy==1 if m.radius==0 else max(dx,dy)<=m.radius):
                s.hero.hp = max(0,s.hero.hp-m.field_damage)
                log.append(dict(event="field",source=e.id,damage=m.field_damage,hp=s.hero.hp))
                if s.hero.hp==0:
                    s.dead = True
                    return
        for e in monsters:
            if 43 in self.world.enemies[e.arg].traits:
                self._straight_chase(s,f,e,log)

    def _straight_chase(self,s,f,e,log):
        # A clear axial route has a unique shortest path. Refuse other path/timing cases.
        key = f.id,e.id
        p = s.positions.get(key,e.pos)
        dx,dy = s.pos[0]-p[0],s.pos[1]-p[1]
        if (dx and dy) or abs(dx)+abs(dy)<=2:
            raise Unsupported("chase path tie, obstruction or immediate battle")
        d = ("right" if dx>0 else "left") if dx else ("down" if dy>0 else "up")
        ax,ay = DIR[d]
        for i in range(1,abs(dx)+abs(dy)):
            q = p[0]+i*ax,p[1]+i*ay
            prev = q[0]-ax,q[1]-ay
            if (not self._can_walk(s,f,prev,q,d) or
                    any(any(t in o.name for t in ("门","怪物","箱子")) for o in f.at(s,q))):
                raise Unsupported("chase detour")
        s.positions[key] = p[0]+ax,p[1]+ay
        s.headings[key] = {"down":2,"left":4,"right":6,"up":8}[d]
        log.append(dict(event="chase",id=e.id,pos=s.positions[key]))


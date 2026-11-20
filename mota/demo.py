"""Replay the ordinary opening with optional automatic collection disabled."""
from .maps import DEFAULT_DATA, opening, read_world
from .model import Action
from .simulator import Simulator


def replay(data=DEFAULT_DATA):
    sim = Simulator(read_world(data,(1,9)))
    s = opening(data)
    yield None,s,[]
    actions = ([Action("walk","down")]*15 + [Action("walk","left")]*5
               + [Action("walk","right"),Action("walk","up"),Action("walk","up"),
                  Action("turn","right"),Action("beta","decline"),Action("walk","up"),
                  Action("walk","down"),Action("interact","right"),
                  Action("walk","right"),Action("walk","right")])
    for action in actions:
        r = sim.step(s,action)
        if r.status != "ok":
            raise RuntimeError((action,r.status,r.log))
        s = r.state
        yield action,s,r.log


if __name__ == "__main__":
    import json
    for i,(a,s,events) in enumerate(replay()):
        print(f"{i:02d} {a.kind+' '+a.arg if a else 'opening':18} Map{s.floor:03} "
              f"{s.pos} HP={s.hero.hp} ATK={s.hero.attack} DEF={s.hero.defense} "
              f"WARD={s.hero.ward} GOLD={s.hero.gold} XP={s.hero.xp} items={s.hero.inventory}")
        for event in events:
            print("   ",json.dumps(event,ensure_ascii=False))


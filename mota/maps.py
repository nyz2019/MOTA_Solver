"""Read exactly the named RMXP map; recognize audited RPG event programs."""
from pathlib import Path
import re

from .rgss import load, script_source, string
from .model import Enemy, Event, Floor, Hero, State, Unsupported, World

DEFAULT_DATA = Path(__file__).resolve().parents[1] / "炒鸡蛋魔塔" / "Data"
PLAYABLE_SAMPLE = {1, 9, 10}
KEYS = {"黄门": 1, "蓝门": 2, "红门": 3, "铁门": 0, "绿门": 41}


def program(page):
    return [(c.code, c.parameters) for c in page.list if c.code]


def classify(mid, event):
    name = string(event.name)
    page = event.pages[0]
    ops = program(page)
    if mid == 1 and event.id == 1 and not ops:
        return "inert", None  # alternate landing, inactive in opening
    if event.id == 3 and page.trigger == 4 and ops == [(117, [17])]:
        return "parallel17", None
    if name in ("上楼", "下楼"):
        up = name == "上楼"
        if ops == [(121, [2, 2, int(up)]), (117, [7])]:
            return "stair", 1 if up else -1
    if ops == [(117, [1])] and re.fullmatch(r"怪物\d+", name):
        return "monster", int(name[2:])
    if ops == [(117, [4])] and name in KEYS:
        return "door", KEYS[name]
    if len(ops) == 3 and ops[0][0] == 122 and ops[0][1][:4] == [20,20,0,0] and ops[1:] == [(122,[78,78,0,0,1]), (117,[11])]:
        item = ops[0][1][4]
        if item in (1,2,3,4,9,12,13,41):
            return "item", item
    if len(ops) == 2 and ":" in name:
        amt = name.split(":")[-1]
        if amt.isdecimal():
            for stat, var, value, ce in (("hp",9,1,2), ("attack",11,1,3),
                                        ("defense",11,51,3), ("ward",11,151,3)):
                if ops == [(122,[var,var,0,0,value]), (117,[ce])]:
                    return "stat", (stat, int(amt))
    if (mid,event.id) == (1,5):
        return "intro_npc", None
    if (mid,event.id) == (9,46):
        return "beta", None
    return "unsupported", name


def read_floor(data, mid, tilesets=None, index=None):
    data = Path(data)
    raw = load(data / f"Map{mid:03}.rxdata")
    if tilesets is None:
        tilesets = load(data / "Tilesets.rxdata")
    if index is None:
        index = load(data / "MapInfos.rxdata")
    floor_name = re.fullmatch(r"1:(\d+)",string(index[mid].name))
    number = int(floor_name[1]) if floor_name else (0 if mid==1 else None)
    ts = tilesets[raw.tileset_id]
    events = {}
    for eid, e in raw.events.items():
        kind, arg = classify(mid, e)
        p = e.pages[0]
        events[eid] = Event(eid,string(e.name),(e.x,e.y),kind,arg,
                            p.graphic.tile_id,p.graphic.direction,tuple(e.pages))
    layers = tuple(tuple(raw.data.at(x,y,z) for z in range(3))
                   for y in range(raw.height) for x in range(raw.width))
    return Floor(mid,number,raw.width,raw.height,layers,
                 ts.passages.values,ts.priorities.values,events,
                 unsupported="" if mid in PLAYABLE_SAMPLE else "map event pages not audited")


def read_world(data=DEFAULT_DATA, maps=(1,9,10)):
    data = Path(data)
    tilesets = load(data / "Tilesets.rxdata")
    index = load(data / "MapInfos.rxdata")
    floors = {i:read_floor(data,i,tilesets,index) for i in maps}
    ids = {e.arg for f in floors.values() for e in f.events.values() if e.kind=="monster"}
    enemies = {}
    db = load(data / "Enemies.rxdata")
    for eid in ids:
        if eid > 30 or eid == 21:
            raise Unsupported(f"check Monster.Load overrides before using enemy {eid}")
        e = db[eid]
        traits = frozenset(i for i,r in enumerate(e.element_ranks.values) if r==1)
        name = string(e.name)
        damage = int(name.split("<")[1]) if 9 in traits else 0
        enemies[eid] = Enemy(eid,name,e.maxhp,e.atk,e.pdef,e.gold,e.exp,traits,
                             e.eva if 8 in traits else 1,e.int,e.mdef,damage,
                             bool(e.item_id or e.armor_id or e.weapon_id))
    armors = load(data / "Armors.rxdata")
    states = load(data / "States.rxdata")
    rates = {0:(100,100,100),1:(100,100,100)}
    for aid in (2,4,5):  # states 2..4 have no Monster.Load rate override
        s = states[armors[aid].auto_state_id]
        rates[aid] = (s.str_rate,s.dex_rate,s.int_rate)
    return World(floors,enemies,rates,read_growth(data))


def read_growth(data):
    source = script_source(load(data / "Scripts.rxdata")[1])
    block = source.split("$expmax=[",1)[1].split("]",1)[0]
    thresholds = [int(n) for n in re.findall(r"\d+",re.sub(r"#.*","",block))]
    ce = load(data / "CommonEvents.rxdata")[23]
    growth = {}
    level = None
    for command in ce.list:
        p = command.parameters
        if command.indent==0:
            level = None
            if command.code==111 and len(p)==5 and p[:3]==[1,12,0] and p[4]==0 and 2<=p[3]<=10:
                level = p[3]-1
                gains = [0,0,0]
                growth[level] = thresholds[level],gains
        elif level is not None and command.code==317:
            if p[0]!=1 or p[1] not in (2,3,5) or p[2:4]!=[0,0]:
                raise Unsupported(f"nonconstant CE23 growth at level {level}")
            gains[(2,3,5).index(p[1])] += p[4]
        elif level is not None and command.code not in (0,101,401):
            raise Unsupported(f"CE23 opcode {command.code} at level {level}")
    return {level:(xp,tuple(gains)) for level,(xp,gains) in growth.items()}


def opening(data=DEFAULT_DATA):
    """First controllable tile after Map002's two autorun pages."""
    data = Path(data)
    system = load(data / "System.rxdata")
    scene = load(data / f"Map{system.start_map_id:03}.rxdata")
    actor = load(data / "Actors.rxdata")[system.party_members[0]]
    ops = program(scene.events[1].pages[1])
    transfer = next(args for code,args in ops if code==201)
    if transfer[:2] != [0,1]:
        raise Unsupported("unrecognized prologue transfer")
    initial = {}
    for code, args in ops:
        if code in (355,655):
            match = re.fullmatch(r"\$game_actors\[\$game_variables\[1\]\+1\]\.(hp|str|dex|int)=(\d+)",string(args[0]))
            if match:
                initial[match[1]] = int(match[2])
    return State(transfer[1],tuple(transfer[2:4]),Hero(
        *(initial[key] for key in ("hp","str","dex","int")),
        level=actor.initial_level,equipped=actor.armor1_id,
        insights={actor.armor1_id}),{0})


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("map_id",type=int)
    parser.add_argument("--data",type=Path,default=DEFAULT_DATA)
    args = parser.parse_args()
    f = read_floor(args.data,args.map_id)
    print(f"Map{f.id:03}: {f.width} x {f.height}, {len(f.events)} events")
    for e in sorted(f.events.values(),key=lambda e:e.id):
        print(e.id,e.pos,e.name,e.kind,e.arg)


"""Fixed-start Challenge Mode (挑战模式) adapter, JSON loader & verified benchmark runner for Chronicle of Scarlet."""
import argparse
import json
from pathlib import Path
from time import perf_counter

from .combat import MonsterTraits
from .mechanics import (
    BuildModifiers,
    EquipmentItem,
    MapSkillSpec,
    ScarletEnemy,
    ScarletEvent,
    ScarletRegion,
    ScarletSkill,
    ScarletState,
    TalentNode,
)
from .planner import solve_scarlet_region, verify_scarlet_actions


def load_challenge_from_dict(doc: dict) -> ScarletRegion:
    """Load a fixed-start Challenge Mode stage from a declarative JSON/dict specification."""
    cells = {tuple(int(v) for v in p) for p in doc["cells"]}
    breakable_walls = tuple(tuple(int(v) for v in p) for p in doc.get("breakable_walls", ()))
    hazards = {tuple(int(v) for v in item["at"]): int(item["damage"]) for item in doc.get("hazards", ())}
    portals = {tuple(int(v) for v in item["from"]): tuple(int(v) for v in item["to"]) for item in doc.get("portals", ())}

    weapons = tuple(EquipmentItem(**w) for w in doc.get("weapons", ()))
    equipments = tuple(EquipmentItem(**e) for e in doc.get("equipments", ()))
    talents = tuple(TalentNode(**t) for t in doc.get("talents", ()))
    mods = BuildModifiers.aggregate(equipments, talents)

    skills = tuple(ScarletSkill(**s) for s in doc.get("skills", ()))
    map_skills = tuple(MapSkillSpec(**ms) for ms in doc.get("map_skills", ()))

    events = []
    for raw in doc["events"]:
        pos = tuple(int(v) for v in raw["at"])
        kind = raw["kind"]
        val = raw.get("value")
        if kind == "monster":
            traits_doc = val.get("traits")
            traits = MonsterTraits(**traits_doc) if traits_doc else None
            val = ScarletEnemy(
                name=val["name"],
                hp=int(val["hp"]),
                attack=int(val["attack"]),
                defense=int(val["defense"]),
                gold=int(val.get("gold", 0)),
                xp=int(val.get("xp", 0)),
                boss=bool(val.get("boss", False)),
                traits=traits,
            )
        elif kind == "stat":
            val = (val[0], int(val[1]))
        events.append(ScarletEvent(int(raw["id"]), pos, kind, val, raw["name"]))

    init_doc = doc["initial"]
    initial = ScarletState(
        at=tuple(int(v) for v in init_doc["at"]),
        hp=int(init_doc["hp"]),
        max_hp=int(init_doc["max_hp"]),
        base_attack=int(init_doc["base_attack"]),
        base_defense=int(init_doc["base_defense"]),
        base_shield=int(init_doc.get("base_shield", 0)),
        speed=int(init_doc.get("speed", 0)),
        mp=int(init_doc.get("mp", 0)),
        max_mp=int(init_doc.get("max_mp", 12)),
        keys=tuple(int(k) for k in init_doc.get("keys", (0, 0, 0, 0))),
        blood_pool=int(init_doc.get("blood_pool", 0)),
        blood_points=int(init_doc.get("blood_points", 0)),
        cooldowns=tuple(int(c) for c in init_doc.get("cooldowns", (0, 0, 0))),
    )

    return ScarletRegion(
        name=doc["name"],
        cells=cells,
        events=events,
        initial=initial,
        goal_at=tuple(int(v) for v in doc["goal_at"]),
        character=doc.get("character", "芙兰朵露"),
        skills=skills,
        map_skills=map_skills,
        weapons=weapons,
        mods=mods,
        breakable_walls=breakable_walls,
        hazards=hazards,
        portals=portals,
        objective=doc.get("objective", "reach_goal"),
        snipe_damage=int(doc.get("snipe_damage", 0)),
    )


def load_challenge_from_json(path) -> ScarletRegion:
    return load_challenge_from_dict(json.loads(Path(path).read_text(encoding="utf-8")))


def build_builtin_challenges() -> tuple[ScarletRegion, ...]:
    """Two fixed-start Challenge Mode suites testing weapon swaps, monster skills & map skills."""
    # Challenge 1: Multi-Weapon + Vampiric/Enrage/Speed-Initiative Boss
    # Hero carries 3 swappable weapons:
    # - 破甲魔剑 (high armor_pierce for high-DEF Iron Golem)
    # - 疾风短刃 (high speed_flat to outspeed Swift Bat and avoid extra initiative strike)
    # - 莱瓦汀 (high ATK + nuke bonus for Vampiric/Enrage Boss)
    c1_cells = {(1, x, 0) for x in range(5)}
    c1_weapons = (
        EquipmentItem("pierce_blade", "weapon", "破甲魔剑", atk_flat=6, armor_pierce_pct=0.50),
        EquipmentItem("wind_dagger", "weapon", "疾风短刃", atk_flat=5, speed_flat=10),
        EquipmentItem("laevateinn", "weapon", "莱瓦汀", atk_flat=12, nuke_bonus=40, lifesteal_on_kill=15),
    )
    c1_skills = (
        ScarletSkill("Q", "四重存在", "atk_buff", value=10, cooldown=2, mp_cost=2),
        ScarletSkill("W", "绯红护盾", "shield", value=90, cooldown=2, mp_cost=1),
        ScarletSkill("E", "毁灭穿刺", "pierce_buff", value=0, cooldown=3, mp_cost=2, pct_value=0.35),
    )
    c1_events = [
        ScarletEvent(
            1, (1, 1, 0), "monster",
            ScarletEnemy("疾风血蝠", hp=70, attack=28, defense=8, traits=MonsterTraits(speed=14, multi_hit=2)),
            "疾风血蝠",
        ),
        ScarletEvent(
            2, (1, 2, 0), "monster",
            ScarletEnemy("重甲魔像", hp=90, attack=30, defense=28, traits=MonsterTraits(break_armor_pct=0.5, thorns_flat=4)),
            "重甲魔像",
        ),
        ScarletEvent(
            3, (1, 3, 0), "monster",
            ScarletEnemy(
                "真红试炼者", hp=210, attack=34, defense=18, boss=True,
                traits=MonsterTraits(vampiric_pct=0.25, enrage_below_pct=0.4, enrage_atk_mult=1.35, shield_hp=30),
            ),
            "真红试炼者(BOSS)",
        ),
        ScarletEvent(4, (1, 4, 0), "goal", None, "挑战终点"),
    ]
    challenge_1 = ScarletRegion(
        name="challenge_01_weapon_mastery",
        character="芙兰朵露",
        cells=c1_cells,
        events=c1_events,
        initial=ScarletState(
            at=(1, 0, 0), hp=300, max_hp=400, base_attack=14, base_defense=12,
            base_shield=20, speed=8, mp=6, max_mp=12, blood_pool=120, blood_points=1,
        ),
        goal_at=(1, 4, 0),
        skills=c1_skills,
        weapons=c1_weapons,
        mods=BuildModifiers(mp_on_kill=1),
    )

    # Challenge 2: Character Map Skills (Wall Break + Hazard Disarm + Map Snipe) + MP Economy
    # Direct path is blocked by a 1500-damage purple pentagram hazard (like motaSave31.png!).
    # Hero must manage MP between disarming the hazard (2 MP) or breaking the secret wall (2 MP)
    # to grab a +5 ATK gem & MP crystal before sniping/fighting the Boss!
    c2_cells = {
        (1, 0, 1), (1, 1, 1), (1, 2, 1), (1, 3, 1), (1, 4, 1),
        (1, 1, 0), (1, 2, 0),
    }
    c2_map_skills = (
        MapSkillSpec("flandre_destroy", "芙兰朵露", "毁灭破墙", "wall_break", mp_cost=2),
        MapSkillSpec("patchouli_dispel", "帕秋莉", "法阵驱散", "disarm_hazard", mp_cost=2),
        MapSkillSpec("sakuya_knife", "咲夜", "飞刀先制", "snipe", mp_cost=1, value=45),
    )
    c2_events = [
        ScarletEvent(1, (1, 2, 0), "stat", ("atk", 6), "隐藏红宝石(+6攻)"),
        ScarletEvent(2, (1, 1, 0), "mp", 3, "魔力结晶(+3MP)"),
        ScarletEvent(
            3, (1, 3, 1), "monster",
            ScarletEnemy("法阵守护者", hp=120, attack=36, defense=12, boss=True, traits=MonsterTraits(magic_pierce=0.5)),
            "法阵守护者(BOSS)",
        ),
        ScarletEvent(4, (1, 4, 1), "goal", None, "挑战终点"),
    ]
    challenge_2 = ScarletRegion(
        name="challenge_02_map_skills_hazard",
        character="芙兰朵露+帕秋莉",
        cells=c2_cells,
        events=c2_events,
        initial=ScarletState(
            at=(1, 0, 1), hp=260, max_hp=320, base_attack=16, base_defense=10,
            base_shield=15, speed=10, mp=4, max_mp=12, blood_pool=80, blood_points=0,
        ),
        goal_at=(1, 4, 1),
        map_skills=c2_map_skills,
        breakable_walls=((1, 1, 0),),  # Breakable wall hiding MP crystal + +6 ATK gem
        hazards={(1, 2, 1): 1500},     # Fatal purple pentagram blocking direct corridor
        snipe_damage=45,
    )
    return (challenge_1, challenge_2)


def run_challenge_suite(challenges=None, *, seconds=3.0, width=180, score_mode="max_hp"):
    """Solve and Replay-Oracle verify a suite of fixed-start Challenge Mode stages."""
    stages = tuple(challenges) if challenges is not None else build_builtin_challenges()
    results = []
    for stage in stages:
        t0 = perf_counter()
        sol, trace = solve_scarlet_region(stage, seconds=seconds, width=width, score_mode=score_mode)
        elapsed = round(perf_counter() - t0, 3)
        if sol is None:
            results.append({
                "challenge": stage.name,
                "character": stage.character,
                "status": "unsolved",
                "verified": False,
                "elapsed_s": elapsed,
            })
            continue
        actions = [act for act, _ in trace]
        final, lowest = verify_scarlet_actions(stage, actions)
        results.append({
            "challenge": stage.name,
            "character": stage.character,
            "status": "verified",
            "verified": True,
            "final_hp": final.hp,
            "final_blood_pool": final.blood_pool,
            "final_mp": final.mp,
            "minimum_hp": lowest,
            "steps": len(actions),
            "elapsed_s": elapsed,
            "actions": [list(a) for a in actions],
        })
    return {
        "schema_version": 1,
        "summary": {
            "cases": len(results),
            "verified": sum(1 for r in results if r["verified"]),
            "score_mode": score_mode,
        },
        "results": results,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", type=Path, help="Load a custom Challenge Mode JSON stage")
    parser.add_argument("--score-mode", default="max_hp", choices=("max_hp", "min_steps"))
    parser.add_argument("--seconds", type=float, default=3.0)
    parser.add_argument("--width", type=int, default=180)
    args = parser.parse_args(argv)

    stages = (load_challenge_from_json(args.json),) if args.json else build_builtin_challenges()
    report = run_challenge_suite(stages, seconds=args.seconds, width=args.width, score_mode=args.score_mode)
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

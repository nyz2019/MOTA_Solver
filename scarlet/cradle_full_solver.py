"""Full-map simulator and solver for 《绯红编年史》 Challenge Mode 《王女摇篮》 (C1-Relic).

Built directly on:
- Unpacked level database: `datasets/scarlet/levels/challenge/C1_Relic.json`
- Level growth table: `datasets/scarlet/codex/levels.json`
- Source-verified v4 combat & skill rules: `scarlet/cradle_rules.py`

Covers all 33 playable rooms (Relic_00..Relic_21, sub-rooms, tp1/tp2, and
Relic_Boss_01..03), cross-room teleport connectivity, key/region/blood-point
doors, consumables & level-up growth, Q【血嗜斩】 map skill, F blood-point heal,
room-wide【不屈号令】 HP auras, 【敲骨吸髓】 remnant-kill scaling, all 214
exp-bearing monsters, all 3 ability seeds (力量/护盾/灵巧之种), and the 3-phase
final boss【苏尔特之影】(including Phase 3【长河虚像】+【神落残影·烬灭】
20-mob kill true-damage execution).
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import heapq
import json
import math
from pathlib import Path
from typing import Any, Optional

from scarlet.cradle_rules import (
    CRADLE_ENEMY_TRAIT_DEFAULTS,
    compute_blood_slash,
    simulate_cradle_battle,
)
from scarlet.domain import Location, ResourceBar, ScarletState, StatTriple
from scarlet.universal_rules import (
    apply_heal_with_blood_pool,
    soul_water_spec_for_level,
    withdraw_blood_pool,
)

DEFAULT_C1_PATH = (
    Path(__file__).resolve().parent.parent
    / "datasets"
    / "scarlet"
    / "levels"
    / "challenge"
    / "C1_Relic.json"
)
DEFAULT_LEVELS_PATH = (
    Path(__file__).resolve().parent.parent
    / "datasets"
    / "scarlet"
    / "codex"
    / "levels.json"
)

PLAYABLE_EXCLUDED_PREFIXES = ("Relic_End", "Relic_island", "Tutorial-")
PLAYABLE_EXCLUDED_ROOMS = frozenset({"Relic_Boss_00"})

# All 10 Ability Seed item IDs (`codex/items.json:74-83`)
ABILITY_SEED_STAT_BONUS: dict[int, tuple[str, int]] = {
    74: ("atk", 2),
    75: ("defense", 2),
    76: ("speed", 1),
    77: ("shield", 6),
    78: ("max_hp", 200),
    79: ("atk", 10),
    80: ("defense", 10),
    81: ("speed", 5),
    82: ("shield", 30),
    83: ("max_hp", 1000),
}
_ABILITY_SEED_BASE_CAP: dict[str, tuple[str, str]] = {
    "atk": ("base_atk", "atkmax"),
    "defense": ("base_def", "defmax"),
    "shield": ("base_mdef", "mdefmax"),
    "speed": ("base_spd", "spdmax"),
    "max_hp": ("base_max_hp", "maxhpmax"),
}


@dataclass(frozen=True)
class MonsterEntity:
    idx: int
    room_id: str
    pos: tuple[int, int]
    enemy_id: int
    name: str
    hp: int
    atk: int
    defense: int
    speed: int
    mp: int
    exp: int
    phys_res: float
    skills: tuple[tuple[str, str], ...]
    raw_skills: tuple[tuple[str, str], ...]
    is_boss: bool = False
    boss_phase: int = 0  # 1, 2, 3 for 苏尔特之影; 0 otherwise
    is_remnant: bool = False

    def trait_names(self) -> tuple[str, ...]:
        return tuple(k for k, _ in self.skills)

    def to_enemy_dict(self) -> dict[str, Any]:
        sk = dict(self.skills)
        d: dict[str, Any] = {
            "name": self.name,
            "hp": self.hp,
            "attack": self.atk,
            "defense": self.defense,
            "speed": self.speed,
            "mp": self.mp,
            "traits": list(sk.keys()),
            "resistances": {"physical": self.phys_res},
        }
        # Parse exact skill parameters from C1_Relic.json so every variant is exact
        if "虚张声势" in sk:
            d["swagger_ratio"] = float(sk["虚张声势"]) / 100.0
        if "淬火之刃" in sk:
            d["quench_bonus"] = float(sk["淬火之刃"])
        if "迅翼追击" in sk:
            d["swift_wing_ratio"] = float(sk["迅翼追击"]) / 100.0
        if "以太秘剑" in sk:
            d["ether_blade_ratio"] = float(sk["以太秘剑"]) / 100.0
        if "撕咬" in sk:
            d["bite_ratio"] = float(sk["撕咬"]) / 100.0
        if "荆棘环身" in sk:
            d["thorns_ratio"] = float(sk["荆棘环身"]) / 100.0
        if "枯朽腐骨" in sk:
            d["kuxiu_ratio"] = float(sk["枯朽腐骨"]) / 100.0
        if "敲骨吸髓" in sk:
            d["bone_harvest_ratio"] = float(sk["敲骨吸髓"]) / 100.0
        if "盾牌格挡" in sk:
            parts = str(sk["盾牌格挡"]).split("/")
            if len(parts) == 2:
                d["shield_block_flat"] = float(parts[0])
                d["shield_block_def_ratio"] = float(parts[1]) / 100.0
        if "爆裂化合物" in sk:
            parts = str(sk["爆裂化合物"]).split("/")
            if len(parts) == 2:
                d["burst_mult"] = float(parts[0]) / 100.0
                d["burst_stun"] = int(float(parts[1]))
        if "焰火飞星" in sk:
            parts = str(sk["焰火飞星"]).split("/")
            if len(parts) == 2:
                d["firestar_charge"] = int(float(parts[0]))
                d["firestar_mult"] = float(parts[1]) / 100.0
        return d


@dataclass(frozen=True)
class DoorEntity:
    idx: int
    room_id: str
    pos: tuple[int, int]
    script: str
    check_item_id: int  # 0=free/region, 1=yellow, 2=blue, 3=red, 4=green
    check_item_name: str
    check_item_value: int
    cost_item: bool


@dataclass(frozen=True)
class ItemEntity:
    idx: int
    room_id: str
    pos: tuple[int, int]
    item_id: int
    name: str
    value: int
    is_ability_seed: bool


@dataclass(frozen=True)
class ConsumableEntity:
    idx: int
    room_id: str
    pos: tuple[int, int]
    ctype: str  # HP, MP, HPMAX, MPMAX, ATK, DEF, MDEF, SPD, ALL, GOLD
    value: int


@dataclass(frozen=True)
class TeleportEdge:
    src_room: str
    src_pos: tuple[int, int]
    dst_room: str
    dst_pos: tuple[int, int]


@dataclass(frozen=True)
class RoomData:
    room_id: str
    map_name: str
    width: int
    height: int
    blocked: frozenset[tuple[int, int]]
    traps: dict[tuple[int, int], int]
    teleports: tuple[TeleportEdge, ...]


@dataclass
class CradleFullMap:
    rooms: dict[str, RoomData]
    monsters: list[MonsterEntity]
    doors: list[DoorEntity]
    items: list[ItemEntity]
    consumables: list[ConsumableEntity]
    initial_raw: dict[str, Any]
    levels_table: dict[int, dict[str, Any]]
    start_room: str
    start_pos: tuple[int, int]
    # Fast coordinate indices: (room_id, x, y) -> entity idx
    monster_at: dict[tuple[str, int, int], int] = field(default_factory=dict)
    door_at: dict[tuple[str, int, int], list[int]] = field(default_factory=dict)
    item_at: dict[tuple[str, int, int], list[int]] = field(default_factory=dict)
    consumable_at: dict[tuple[str, int, int], list[int]] = field(default_factory=dict)
    monsters_by_room: dict[str, list[int]] = field(default_factory=dict)
    # Key special monster indices
    sentinel_boss_idx: Optional[int] = None  # Relic_21 神落戍卫
    boss_phase_idx: dict[int, int] = field(default_factory=dict)  # {1: idx, 2: idx, 3: idx}
    exp_monster_indices: frozenset[int] = frozenset()
    ability_seed_indices: frozenset[int] = frozenset()


def load_c1_relic_map(
    c1_path: str | Path = DEFAULT_C1_PATH,
    levels_path: str | Path = DEFAULT_LEVELS_PATH,
) -> CradleFullMap:
    """Load the complete 33-room playable C1_Relic map and level table."""
    raw = json.loads(Path(c1_path).read_text(encoding="utf-8"))
    levels_raw = json.loads(Path(levels_path).read_text(encoding="utf-8"))["entries"]
    levels_table = {int(k): v for k, v in levels_raw.items()}

    rooms: dict[str, RoomData] = {}
    monsters: list[MonsterEntity] = []
    doors: list[DoorEntity] = []
    items: list[ItemEntity] = []
    consumables: list[ConsumableEntity] = []

    monster_at: dict[tuple[str, int, int], int] = {}
    door_at: dict[tuple[str, int, int], list[int]] = {}
    item_at: dict[tuple[str, int, int], list[int]] = {}
    consumable_at: dict[tuple[str, int, int], list[int]] = {}
    monsters_by_room: dict[str, list[int]] = {}

    sentinel_idx: Optional[int] = None
    boss_phase_idx: dict[int, int] = {}

    for rid, rdata in sorted(raw["rooms"].items()):
        if rid in PLAYABLE_EXCLUDED_ROOMS or rid.startswith(PLAYABLE_EXCLUDED_PREFIXES):
            continue
        w, h = int(rdata["width"]), int(rdata["height"])
        blocked = frozenset(
            (int(c[0]), int(c[1]))
            for c in (rdata.get("wall_cells", []) + rdata.get("water_cells", []))
            if 0 <= int(c[0]) < w and 0 <= int(c[1]) < h
        )
        traps: dict[tuple[int, int], int] = {}
        for tr in rdata.get("traps_gears", []):
            if tr.get("script") == "TrapEvent.gd":
                pos = (int(tr["pos"][0]), int(tr["pos"][1]))
                traps[pos] = int(tr.get("props", {}).get("value", 200))

        tp_tiles: set[tuple[int, int]] = set()
        tps: list[TeleportEdge] = []
        for tp in rdata.get("teleports", []):
            if tp.get("easy_only") or not tp.get("target_map") or not tp.get("target_pos"):
                continue
            dst_room = str(tp["target_map"])
            if dst_room in PLAYABLE_EXCLUDED_ROOMS or dst_room.startswith(PLAYABLE_EXCLUDED_PREFIXES):
                continue
            src_p = (int(tp["pos"][0]), int(tp["pos"][1]))
            tp_tiles.add(src_p)
            tps.append(
                TeleportEdge(
                    src_room=rid,
                    src_pos=src_p,
                    dst_room=dst_room,
                    dst_pos=(int(tp["target_pos"][0]), int(tp["target_pos"][1])),
                )
            )
        # Wall-mounted door/stair teleports are triggered by bumping into them
        blocked = frozenset(p for p in blocked if p not in tp_tiles)
        rooms[rid] = RoomData(
            room_id=rid,
            map_name=str(rdata.get("map_name", rid)),
            width=w,
            height=h,
            blocked=blocked,
            traps=traps,
            teleports=tuple(tps),
        )
        monsters_by_room[rid] = []

        for m in rdata.get("monsters", []):
            if m.get("easy_only"):
                continue
            pos = (int(m["pos"][0]), int(m["pos"][1]))
            sk = tuple(sorted((str(k), str(v)) for k, v in (m.get("skills") or {}).items()))
            rsk = tuple(sorted((str(k), str(v)) for k, v in (m.get("raw_skills") or {}).items()))
            name = str(m["name"])
            boss_phase = 0
            if name == "苏尔特之影":
                if rid == "Relic_Boss_01":
                    boss_phase = 1
                elif rid == "Relic_Boss_02":
                    boss_phase = 2
                elif rid == "Relic_Boss_03":
                    boss_phase = 3
            is_remnant = "遗骸" in name and name != "遗骸统领"
            midx = len(monsters)
            ent = MonsterEntity(
                idx=midx,
                room_id=rid,
                pos=pos,
                enemy_id=int(m["enemy_id"]),
                name=name,
                hp=int(m["hp"]),
                atk=int(m["atk"]),
                defense=int(m["def"]),
                speed=int(m["spd"]),
                mp=int(m.get("mp") or 0),
                exp=int(m.get("exp") or 0),
                phys_res=float(m.get("phys_res") or 0.0) / 100.0
                if float(m.get("phys_res") or 0.0) > 1.0
                else float(m.get("phys_res") or 0.0),
                skills=sk,
                raw_skills=rsk,
                is_boss=(boss_phase > 0 or name == "神落戍卫"),
                boss_phase=boss_phase,
                is_remnant=is_remnant,
            )
            monsters.append(ent)
            monster_at[(rid, pos[0], pos[1])] = midx
            monsters_by_room[rid].append(midx)
            if name == "神落戍卫" and rid == "Relic_21":
                sentinel_idx = midx
            if boss_phase > 0:
                boss_phase_idx[boss_phase] = midx

        for d in rdata.get("doors", []):
            if d.get("easy_only"):
                continue
            pos = (int(d["pos"][0]), int(d["pos"][1]))
            didx = len(doors)
            doors.append(
                DoorEntity(
                    idx=didx,
                    room_id=rid,
                    pos=pos,
                    script=str(d.get("script", "BarrierEvent.gd")),
                    check_item_id=int(d.get("check_item_id") or 0),
                    check_item_name=str(d.get("check_item_name") or ""),
                    check_item_value=int(d.get("check_item_value") or 0),
                    cost_item=bool(d.get("cost_item", False)),
                )
            )
            door_at.setdefault((rid, pos[0], pos[1]), []).append(didx)

        for it in rdata.get("items", []):
            if it.get("easy_only"):
                continue
            pos = (int(it["pos"][0]), int(it["pos"][1]))
            iidx = len(items)
            items.append(
                ItemEntity(
                    idx=iidx,
                    room_id=rid,
                    pos=pos,
                    item_id=int(it["item_id"]),
                    name=str(it["name"]),
                    value=int(it.get("value") or 1),
                    is_ability_seed=bool(it.get("is_ability_seed", False)),
                )
            )
            item_at.setdefault((rid, pos[0], pos[1]), []).append(iidx)

        for c in rdata.get("consumables", []):
            if c.get("easy_only"):
                continue
            pos = (int(c["pos"][0]), int(c["pos"][1]))
            cidx = len(consumables)
            consumables.append(
                ConsumableEntity(
                    idx=cidx,
                    room_id=rid,
                    pos=pos,
                    ctype=str(c["type"]),
                    value=int(c["value"]),
                )
            )
            consumable_at.setdefault((rid, pos[0], pos[1]), []).append(cidx)

    init_raw = raw["initial_state"]
    exp_indices = frozenset(m.idx for m in monsters if m.exp > 0)
    seed_indices = frozenset(it.idx for it in items if it.is_ability_seed)

    return CradleFullMap(
        rooms=rooms,
        monsters=monsters,
        doors=doors,
        items=items,
        consumables=consumables,
        initial_raw=init_raw,
        levels_table=levels_table,
        start_room=str(init_raw["start_map"]),
        start_pos=(int(init_raw["start_pos"][0]), int(init_raw["start_pos"][1])),
        monster_at=monster_at,
        door_at=door_at,
        item_at=item_at,
        consumable_at=consumable_at,
        monsters_by_room=monsters_by_room,
        sentinel_boss_idx=sentinel_idx,
        boss_phase_idx=boss_phase_idx,
        exp_monster_indices=exp_indices,
        ability_seed_indices=seed_indices,
    )


@dataclass
class CradleFullState:
    room_id: str
    pos: tuple[int, int]
    hp: int
    max_hp: int
    mp: int
    max_mp: int
    atk: int
    defense: int
    shield: int
    speed: int
    level: int
    exp: int
    temp_exp: int
    keys: dict[int, int]  # {1: yellow, 2: blue, 3: red, 4: green}
    blood_points: int
    blood_point_max: int
    blood_point_level: int
    has_soul_solvent: bool
    alive_monsters: set[int]
    monster_hp: dict[int, int]
    closed_doors: set[int]
    uncollected_items: set[int]
    uncollected_consumables: set[int]
    ability_seeds: set[int]
    exp_monsters_killed: int
    boss_phases_cleared: set[int]
    boss3_mob_kills: int
    remnant_kills_by_room: dict[str, int]
    lava_traps: dict[tuple[str, int, int], int]
    lava_kill_count: dict[str, int]
    lava_trap_bonus: dict[str, int]
    total_hp_loss: int = 0
    steps: int = 0
    hp_pool: int = 0
    has_blood_pool: bool = False
    base_atk: int = 0
    base_def: int = 0
    base_mdef: int = 0
    base_spd: int = 0
    base_max_hp: int = 0

    def clone(self) -> "CradleFullState":
        return CradleFullState(
            room_id=self.room_id,
            pos=self.pos,
            hp=self.hp,
            max_hp=self.max_hp,
            mp=self.mp,
            max_mp=self.max_mp,
            atk=self.atk,
            defense=self.defense,
            shield=self.shield,
            speed=self.speed,
            level=self.level,
            exp=self.exp,
            temp_exp=self.temp_exp,
            keys=dict(self.keys),
            blood_points=self.blood_points,
            blood_point_max=self.blood_point_max,
            blood_point_level=self.blood_point_level,
            has_soul_solvent=self.has_soul_solvent,
            alive_monsters=set(self.alive_monsters),
            monster_hp=dict(self.monster_hp),
            closed_doors=set(self.closed_doors),
            uncollected_items=set(self.uncollected_items),
            uncollected_consumables=set(self.uncollected_consumables),
            ability_seeds=set(self.ability_seeds),
            exp_monsters_killed=self.exp_monsters_killed,
            boss_phases_cleared=set(self.boss_phases_cleared),
            boss3_mob_kills=self.boss3_mob_kills,
            remnant_kills_by_room=dict(self.remnant_kills_by_room),
            lava_traps=dict(self.lava_traps),
            lava_kill_count=dict(self.lava_kill_count),
            lava_trap_bonus=dict(self.lava_trap_bonus),
            total_hp_loss=self.total_hp_loss,
            steps=self.steps,
            hp_pool=self.hp_pool,
            has_blood_pool=self.has_blood_pool,
            base_atk=self.base_atk,
            base_def=self.base_def,
            base_mdef=self.base_mdef,
            base_spd=self.base_spd,
            base_max_hp=self.base_max_hp,
        )


@dataclass(frozen=True)
class CradleFullAction:
    kind: str  # collect_item, collect_consumable, open_door, cast_q, fight, use_blood_point, use_blood_pool, use_soul_solvent
    target_idx: Optional[int] = None
    use_blood_point_for_door: bool = False
    note: str = ""


class CradleFullSimulator:
    """Exact deterministic simulator & replay verifier for 《王女摇篮》 (C1-Relic)."""

    def __init__(
        self,
        cmap: CradleFullMap,
        *,
        immediate_level_up: bool = False,
        apply_seed_stats: bool = True,
        blood_point_level_override: Optional[int] = None,
    ) -> None:
        self.cmap = cmap
        self.immediate_level_up = immediate_level_up
        self.apply_seed_stats = apply_seed_stats
        self.blood_point_level_override = blood_point_level_override

    def make_initial_state(self) -> CradleFullState:
        init = self.cmap.initial_raw
        # Equip weapon bonus: 腐朽树枝 (+1 ATK)
        weapon_atk = 1 if (init.get("equip") or {}).get("weapon") else 0
        bp_level = (
            self.blood_point_level_override
            if self.blood_point_level_override is not None
            else 1
        )
        bp_spec = soul_water_spec_for_level(bp_level)
        bp_max = bp_spec.max_bp if bp_spec.max_bp > 0 else 3
        init_items = init.get("items") or {}
        has_blood_pool = bool(init_items.get("10") or init_items.get(10))
        base_atk = int(init["atk"])
        base_def = int(init["def"])
        base_mdef = int(init["mdef"])
        base_spd = int(init["spd"])
        base_max_hp = int(init["max_hp"])
        return CradleFullState(
            room_id=self.cmap.start_room,
            pos=self.cmap.start_pos,
            hp=int(init["hp"]),
            max_hp=base_max_hp,
            mp=int(init["mp"]),
            max_mp=int(init["max_mp"]),
            atk=base_atk + weapon_atk,
            defense=base_def,
            shield=base_mdef,
            speed=base_spd,
            level=int(init["level"]),
            exp=int(init["exp"]),
            temp_exp=0,
            keys={1: 0, 2: 0, 3: 0, 4: 0},
            blood_points=int(init["blood_point"]),
            blood_point_max=bp_max,
            blood_point_level=bp_level,
            has_soul_solvent=False,
            alive_monsters=set(range(len(self.cmap.monsters))),
            monster_hp={m.idx: m.hp for m in self.cmap.monsters},
            closed_doors=set(range(len(self.cmap.doors))),
            uncollected_items=set(range(len(self.cmap.items))),
            uncollected_consumables=set(range(len(self.cmap.consumables))),
            ability_seeds=set(),
            exp_monsters_killed=0,
            boss_phases_cleared=set(),
            boss3_mob_kills=0,
            remnant_kills_by_room={},
            lava_traps={},
            lava_kill_count={},
            lava_trap_bonus={},
            total_hp_loss=0,
            steps=0,
            hp_pool=int(init.get("hp_pool") or 0),
            has_blood_pool=has_blood_pool,
            base_atk=base_atk,
            base_def=base_def,
            base_mdef=base_mdef,
            base_spd=base_spd,
            base_max_hp=base_max_hp,
        )

    def room_aura_hp_bonus(self, state: CradleFullState, room_id: str) -> float:
        """Compute active 【不屈号令】 (`20004`) max-HP bonus ratio in `room_id`.

        Matches unpacked engine: distinct aura magnitudes (+50%, +100%) stack linearly
        while alive in the same room.
        """
        bonus = 0.0
        for midx in self.cmap.monsters_by_room.get(room_id, ()):
            if midx not in state.alive_monsters:
                continue
            m = self.cmap.monsters[midx]
            for sk_name, sk_val in m.skills:
                if sk_name == "不屈号令":
                    bonus += float(sk_val) / 100.0
        return bonus

    def effective_monster_hp(self, state: CradleFullState, midx: int) -> int:
        if midx not in state.alive_monsters:
            return 0
        m = self.cmap.monsters[midx]
        aura = self.room_aura_hp_bonus(state, m.room_id)
        base_cur = state.monster_hp.get(midx, m.hp)
        if aura <= 0.0:
            return max(1, base_cur)
        # Scale current HP with aura (full max_hp * (1 + aura) if undamaged)
        if base_cur == m.hp:
            return int(round(m.hp * (1.0 + aura)))
        return max(1, int(round(base_cur + m.hp * aura)))

    def _dynamic_teleports(self, state: CradleFullState) -> list[TeleportEdge]:
        edges: list[TeleportEdge] = []
        # After defeating 神落戍卫 in Relic_21, player can enter Relic_Boss_01 (via Relic_Boss_00 cutscene)
        if self.cmap.sentinel_boss_idx is not None and self.cmap.sentinel_boss_idx not in state.alive_monsters:
            edges.append(
                TeleportEdge(
                    src_room="Relic_21",
                    src_pos=(12, 10),
                    dst_room="Relic_Boss_01",
                    dst_pos=(12, 13),
                )
            )
            # Allow returning to Relic_21 before Phase 1 Boss is beaten if needed
            edges.append(
                TeleportEdge(
                    src_room="Relic_Boss_01",
                    src_pos=(12, 13),
                    dst_room="Relic_21",
                    dst_pos=(12, 10),
                )
            )
        return edges

    def _can_pass_teleport(self, state: CradleFullState, tp: TeleportEdge) -> bool:
        if tp.src_room == "Relic_Boss_01" and tp.dst_room == "Relic_Boss_02":
            return 1 in state.boss_phases_cleared
        if tp.src_room == "Relic_Boss_02" and tp.dst_room == "Relic_Boss_03":
            return 2 in state.boss_phases_cleared
        return True

    def _tile_trap_damage(self, state: CradleFullState, room_id: str, pos: tuple[int, int]) -> int:
        dmg = self.cmap.rooms[room_id].traps.get(pos, 0)
        if (room_id, pos[0], pos[1]) in state.lava_traps:
            dmg += state.lava_traps[(room_id, pos[0], pos[1])] + state.lava_trap_bonus.get(room_id, 0)
        return dmg

    def compute_reachability(
        self,
        state: CradleFullState,
        *,
        allow_traps: bool = False,
    ) -> dict[str, Any]:
        """Dijkstra/BFS over all walkable tiles + teleports reachable from `state.pos`.

        Returns:
        - `walkable_cost`: dict[(room_id, x, y), trap_hp_cost]
        - `free_items`: list[(item_idx, trap_cost)]
        - `free_consumables`: list[(cons_idx, trap_cost)]
        - `frontier_monsters`: dict[monster_idx, min_trap_cost]
        - `frontier_doors`: dict[door_idx, min_trap_cost]
        """
        start_key = (state.room_id, state.pos[0], state.pos[1])
        dist: dict[tuple[str, int, int], int] = {start_key: 0}

        # Index teleports by source tile
        tp_by_src: dict[tuple[str, int, int], list[TeleportEdge]] = {}
        for rid, room in self.cmap.rooms.items():
            for tp in room.teleports:
                if self._can_pass_teleport(state, tp):
                    tp_by_src.setdefault((rid, tp.src_pos[0], tp.src_pos[1]), []).append(tp)
        for tp in self._dynamic_teleports(state):
            tp_by_src.setdefault((tp.src_room, tp.src_pos[0], tp.src_pos[1]), []).append(tp)

        frontier_monsters: dict[int, int] = {}
        frontier_doors: dict[int, int] = {}
        rooms = self.cmap.rooms
        monster_at = self.cmap.monster_at
        door_at = self.cmap.door_at
        alive_monsters = state.alive_monsters
        closed_doors = state.closed_doors
        lava_traps = state.lava_traps

        if not allow_traps:
            # Fast unweighted BFS (all costs == 0)
            q: deque[tuple[str, int, int]] = deque([start_key])
            while q:
                rid, x, y = q.popleft()
                room = rooms[rid]
                k = (rid, x, y)
                if k in tp_by_src:
                    for tp in tp_by_src[k]:
                        dk = (tp.dst_room, tp.dst_pos[0], tp.dst_pos[1])
                        if dk not in dist:
                            dist[dk] = 0
                            q.append(dk)
                blocked = room.blocked
                traps = room.traps
                rw, rh = room.width, room.height
                for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    nx, ny = x + dx, y + dy
                    if not (0 <= nx < rw and 0 <= ny < rh) or (nx, ny) in blocked:
                        continue
                    nk = (rid, nx, ny)
                    if nk in dist:
                        continue
                    midx = monster_at.get(nk)
                    if midx is not None and midx in alive_monsters:
                        frontier_monsters[midx] = 0
                        continue
                    d_list = door_at.get(nk)
                    if d_list:
                        has_closed = False
                        for didx in d_list:
                            if didx in closed_doors:
                                frontier_doors[didx] = 0
                                has_closed = True
                        if has_closed:
                            continue
                    if (nx, ny) in traps or nk in lava_traps:
                        continue
                    dist[nk] = 0
                    q.append(nk)
        else:
            pq: list[tuple[int, str, int, int]] = [(0, state.room_id, state.pos[0], state.pos[1])]
            while pq:
                cost, rid, x, y = heapq.heappop(pq)
                if cost > dist[(rid, x, y)]:
                    continue
                room = rooms[rid]

                # Follow teleports from this tile
                for tp in tp_by_src.get((rid, x, y), ()):
                    dk = (tp.dst_room, tp.dst_pos[0], tp.dst_pos[1])
                    if dk not in dist or cost < dist[dk]:
                        dist[dk] = cost
                        heapq.heappush(pq, (cost, tp.dst_room, tp.dst_pos[0], tp.dst_pos[1]))

                # Explore 4 neighbors
                for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    nx, ny = x + dx, y + dy
                    if not (0 <= nx < room.width and 0 <= ny < room.height):
                        continue
                    if (nx, ny) in room.blocked:
                        continue
                    nk = (rid, nx, ny)

                    # Alive monster blocks walking into the tile, but is interactable from (x, y)
                    midx = monster_at.get(nk)
                    if midx is not None and midx in alive_monsters:
                        prev = frontier_monsters.get(midx)
                        if prev is None or cost < prev:
                            frontier_monsters[midx] = cost
                        continue

                    # Closed door blocks walking into the tile, but is interactable from (x, y)
                    d_list = door_at.get(nk)
                    if d_list:
                        open_blocked = [didx for didx in d_list if didx in closed_doors]
                        if open_blocked:
                            for didx in open_blocked:
                                prev = frontier_doors.get(didx)
                                if prev is None or cost < prev:
                                    frontier_doors[didx] = cost
                            continue

                    # Trap cost if stepping on a trap tile
                    step_trap = self._tile_trap_damage(state, rid, (nx, ny))
                    ncost = cost + step_trap
                    if ncost >= state.hp:
                        continue
                    if nk not in dist or ncost < dist[nk]:
                        dist[nk] = ncost
                        heapq.heappush(pq, (ncost, rid, nx, ny))

        free_items: list[tuple[int, int]] = []
        free_consumables: list[tuple[int, int]] = []
        for k, c in dist.items():
            for iidx in self.cmap.item_at.get(k, ()):
                if iidx in state.uncollected_items:
                    free_items.append((iidx, c))
            for cidx in self.cmap.consumable_at.get(k, ()):
                if cidx in state.uncollected_consumables:
                    free_consumables.append((cidx, c))

        return {
            "walkable_cost": dist,
            "free_items": free_items,
            "free_consumables": free_consumables,
            "frontier_monsters": frontier_monsters,
            "frontier_doors": frontier_doors,
        }

    def can_open_door(
        self, state: CradleFullState, didx: int, *, use_blood_point: bool = False
    ) -> tuple[bool, int, int]:
        """Return `(can_open, key_cost, bp_cost)` for door `didx`."""
        d = self.cmap.doors[didx]
        if didx not in state.closed_doors:
            return False, 0, 0
        if d.check_item_id == 0:
            # Free iron gate or RegionBarrierEvent (opens when guarding monsters cleared;
            # in C1_Relic all check_item_id==0 RegionBarriers are behind cleared room zones)
            return True, 0, 0
        need = d.check_item_value if d.cost_item else 0
        if not use_blood_point:
            if state.keys.get(d.check_item_id, 0) >= max(1, d.check_item_value):
                return True, need, 0
            return False, 0, 0
        # Blood-point fallback (`BarrierEvent.gd:75-106`, `items.json:90-97`)
        if not d.cost_item or d.check_item_value <= 0:
            return False, 0, 0
        spec = soul_water_spec_for_level(state.blood_point_level)
        if d.check_item_id == 1 and spec.yellow_door_bp_cost is not None:
            bp_cost = d.check_item_value * spec.yellow_door_bp_cost
            return (True, 0, bp_cost) if state.blood_points >= bp_cost else (False, 0, 0)
        if d.check_item_id == 2 and spec.blue_door_bp_cost is not None:
            bp_cost = d.check_item_value * spec.blue_door_bp_cost
            return (True, 0, bp_cost) if state.blood_points >= bp_cost else (False, 0, 0)
        return False, 0, 0

    def preview_battle_loss(self, state: CradleFullState, midx: int) -> Optional[int]:
        """Compute exact v4 battle HP loss for monster `midx` under `state`."""
        m = self.cmap.monsters[midx]
        if midx not in state.alive_monsters:
            return 0
        enemy_dict = m.to_enemy_dict()
        aura = self.room_aura_hp_bonus(state, m.room_id)
        cur_hp = state.monster_hp.get(midx, m.hp)
        eff_hp = self.effective_monster_hp(state, midx)
        rem_kills = state.remnant_kills_by_room.get(m.room_id, 0)
        return simulate_cradle_battle(
            hero_atk=state.atk,
            hero_def=state.defense,
            hero_shield=state.shield,
            hero_speed=state.speed,
            enemy=enemy_dict,
            enemy_hp=eff_hp if cur_hp < m.hp else None,
            enemy_max_hp=m.hp,
            enemy_phys_res=m.phys_res,
            aura_max_hp_bonus=aura,
            remnant_kills_on_map=rem_kills,
        )

    def preview_q_skill(self, state: CradleFullState, midx: int) -> tuple[int, int]:
        """Compute exact `(damage, heal)` of Q【血嗜斩】 against monster `midx`."""
        m = self.cmap.monsters[midx]
        sk = dict(m.skills)
        sc_state = ScarletState(
            ruleset_id="scarlet-cradle-v4-source-verified",
            location=Location(m.room_id, "v"),
            hp=ResourceBar(state.hp, state.max_hp, "health"),
            second_bar=ResourceBar(state.mp, state.max_mp, "mp"),
            attack=StatTriple(state.atk),
            defense=StatTriple(state.defense),
            shield=StatTriple(state.shield),
            speed=StatTriple(state.speed),
        )
        sb_flat, sb_ratio = 0.0, 0.0
        if "盾牌格挡" in sk:
            parts = str(sk["盾牌格挡"]).split("/")
            if len(parts) == 2:
                sb_flat, sb_ratio = float(parts[0]), float(parts[1]) / 100.0
        kuxiu_ratio = float(sk["枯朽腐骨"]) / 100.0 if "枯朽腐骨" in sk else None
        return compute_blood_slash(
            sc_state,
            kuxiu=("枯朽腐骨" in sk),
            kuxiu_ratio=kuxiu_ratio,
            shield_block_flat=sb_flat,
            shield_block_def_ratio=sb_ratio,
            enemy_def=m.defense,
            enemy_phys_res=m.phys_res,
            immune_map_damage=("命落终影" in sk),
        )

    def _grant_exp(self, state: CradleFullState, amount: int) -> None:
        if amount <= 0:
            return
        state.temp_exp += amount
        if not self.immediate_level_up:
            return
        state.exp += amount
        while state.level in self.cmap.levels_table:
            row = self.cmap.levels_table[state.level]
            need = int(row["expmax"])
            if need <= 0 or state.exp < need or (state.level + 1) not in self.cmap.levels_table:
                break
            state.exp -= need
            # D12 verified: row[L] stores the exact stat gains for advancing L -> L+1
            atk_up = int(row["atkup"])
            def_up = int(row["defup"])
            mdef_up = int(row["mdefup"])
            spd_up = int(row["spdup"])
            hp_up = int(row["maxhpup"])
            state.level += 1
            state.atk += atk_up
            state.defense += def_up
            state.shield += mdef_up
            state.speed += spd_up
            state.base_atk += atk_up
            state.base_def += def_up
            state.base_mdef += mdef_up
            state.base_spd += spd_up
            state.max_hp += hp_up
            state.base_max_hp += hp_up
            state.hp = max(state.hp, min(state.max_hp, state.hp + hp_up))

    def _on_monster_killed(self, state: CradleFullState, midx: int) -> None:
        m = self.cmap.monsters[midx]
        state.alive_monsters.discard(midx)
        state.monster_hp[midx] = 0
        if m.exp > 0:
            state.exp_monsters_killed += 1
            self._grant_exp(state, m.exp)
        if m.is_remnant:
            state.remnant_kills_by_room[m.room_id] = (
                state.remnant_kills_by_room.get(m.room_id, 0) + 1
            )
        if m.boss_phase > 0:
            state.boss_phases_cleared.add(m.boss_phase)
            return

        # Boss room 【神落残影·余烬】 (20026) & 【神落残影·烬灭】 (20027)
        if m.room_id in ("Relic_Boss_01", "Relic_Boss_02", "Relic_Boss_03"):
            phase = int(m.room_id[-1])
            b_idx = self.cmap.boss_phase_idx.get(phase)
            if b_idx is not None and b_idx in state.alive_monsters:
                kcnt = state.lava_kill_count.get(m.room_id, 0) + 1
                state.lava_kill_count[m.room_id] = kcnt
                if kcnt % 2 == 1:
                    state.lava_traps[(m.room_id, m.pos[0], m.pos[1])] = 200
                else:
                    state.lava_trap_bonus[m.room_id] = state.lava_trap_bonus.get(m.room_id, 0) + 50
                # Phase 3: 【神落残影·烬灭】 deals 5% max HP (=50) true damage to Boss on EVERY mob kill
                if phase == 3:
                    state.boss3_mob_kills += 1
                    boss_m = self.cmap.monsters[b_idx]
                    true_dmg = int(round(boss_m.hp * 0.05))
                    new_bhp = max(0, state.monster_hp[b_idx] - true_dmg)
                    state.monster_hp[b_idx] = new_bhp
                    if new_bhp == 0:
                        state.alive_monsters.discard(b_idx)
                        state.boss_phases_cleared.add(3)
                        if boss_m.exp > 0:
                            state.exp_monsters_killed += 1
                            self._grant_exp(state, boss_m.exp)

    def apply_action(
        self,
        state: CradleFullState,
        action: CradleFullAction,
        *,
        trap_cost: int = 0,
    ) -> Optional[CradleFullState]:
        """Apply a single macro-action and return the next state (or None if illegal)."""
        nxt = state.clone()
        if trap_cost > 0:
            if nxt.hp <= trap_cost:
                return None
            nxt.hp -= trap_cost
            nxt.total_hp_loss += trap_cost

        if action.kind == "collect_item":
            assert action.target_idx is not None
            iidx = action.target_idx
            if iidx not in nxt.uncollected_items:
                return None
            it = self.cmap.items[iidx]
            nxt.uncollected_items.discard(iidx)
            nxt.room_id = it.room_id
            nxt.pos = it.pos
            if it.item_id in (1, 2, 3, 4):
                nxt.keys[it.item_id] = nxt.keys.get(it.item_id, 0) + it.value
            elif it.is_ability_seed or it.item_id in ABILITY_SEED_STAT_BONUS:
                nxt.ability_seeds.add(iidx)
                if self.apply_seed_stats and it.item_id in ABILITY_SEED_STAT_BONUS:
                    stat_name, delta = ABILITY_SEED_STAT_BONUS[it.item_id]
                    raw_gain = delta * max(1, it.value)
                    base_attr, cap_key = _ABILITY_SEED_BASE_CAP[stat_name]
                    cur_base = int(getattr(nxt, base_attr))
                    lvl_row = self.cmap.levels_table.get(nxt.level)
                    if lvl_row is not None and cap_key in lvl_row:
                        cap = int(lvl_row[cap_key])
                        new_base = max(cur_base, min(cap, cur_base + raw_gain))
                        actual_gain = new_base - cur_base
                    else:
                        new_base = cur_base + raw_gain
                        actual_gain = raw_gain
                    setattr(nxt, base_attr, new_base)
                    if actual_gain > 0:
                        setattr(nxt, stat_name, getattr(nxt, stat_name) + actual_gain)
            elif it.item_id == 10:
                nxt.has_blood_pool = True
            elif it.item_id == 98:
                nxt.has_soul_solvent = True
            nxt.steps += 1
            return nxt

        if action.kind == "collect_consumable":
            assert action.target_idx is not None
            cidx = action.target_idx
            if cidx not in nxt.uncollected_consumables:
                return None
            c = self.cmap.consumables[cidx]
            nxt.uncollected_consumables.discard(cidx)
            nxt.room_id = c.room_id
            nxt.pos = c.pos
            if c.ctype == "HP":
                nxt.hp, nxt.hp_pool = apply_heal_with_blood_pool(
                    nxt.hp, nxt.max_hp, nxt.hp_pool, c.value, nxt.has_blood_pool
                )
            elif c.ctype == "MP":
                nxt.mp = min(nxt.max_mp, nxt.mp + c.value)
            elif c.ctype == "HPMAX":
                nxt.max_hp += c.value
                nxt.hp, nxt.hp_pool = apply_heal_with_blood_pool(
                    nxt.hp, nxt.max_hp, nxt.hp_pool, c.value // 2, nxt.has_blood_pool
                )
            elif c.ctype == "MPMAX":
                nxt.max_mp += c.value
                nxt.mp = min(nxt.max_mp, nxt.mp + c.value)
            elif c.ctype == "ATK":
                nxt.atk += c.value
            elif c.ctype == "DEF":
                nxt.defense += c.value
            elif c.ctype == "MDEF":
                nxt.shield += c.value
            elif c.ctype == "SPD":
                nxt.speed += c.value
            elif c.ctype == "ALL":
                nxt.atk += c.value
                nxt.defense += c.value
                nxt.shield += c.value * 3
            nxt.steps += 1
            return nxt

        if action.kind == "open_door":
            assert action.target_idx is not None
            didx = action.target_idx
            ok, kcost, bpcost = self.can_open_door(
                nxt, didx, use_blood_point=action.use_blood_point_for_door
            )
            if not ok:
                return None
            d = self.cmap.doors[didx]
            if kcost > 0:
                nxt.keys[d.check_item_id] -= kcost
            if bpcost > 0:
                nxt.blood_points -= bpcost
            # Open all stacked doors on the same tile
            for sd in self.cmap.door_at.get((d.room_id, d.pos[0], d.pos[1]), (didx,)):
                nxt.closed_doors.discard(sd)
            nxt.room_id = d.room_id
            nxt.pos = d.pos
            nxt.steps += 1
            return nxt

        if action.kind == "cast_q":
            assert action.target_idx is not None
            midx = action.target_idx
            if midx not in nxt.alive_monsters or nxt.mp < 2:
                return None
            dmg, heal = self.preview_q_skill(nxt, midx)
            nxt.mp -= 2
            nxt.hp, nxt.hp_pool = apply_heal_with_blood_pool(
                nxt.hp, nxt.max_hp, nxt.hp_pool, heal, nxt.has_blood_pool
            )
            m = self.cmap.monsters[midx]
            eff_hp = self.effective_monster_hp(nxt, midx)
            new_eff_hp = max(0, eff_hp - dmg)
            aura = self.room_aura_hp_bonus(nxt, m.room_id)
            if new_eff_hp == 0:
                nxt.monster_hp[midx] = 0
                self._on_monster_killed(nxt, midx)
            else:
                # Store base-equivalent HP (may be <= 0 while aura is active) so
                # effective_monster_hp(nxt, midx) == new_eff_hp down to 1 HP.
                nxt.monster_hp[midx] = new_eff_hp - int(round(m.hp * aura))
            nxt.steps += 1
            return nxt

        if action.kind == "fight":
            assert action.target_idx is not None
            midx = action.target_idx
            if midx not in nxt.alive_monsters:
                return None
            loss = self.preview_battle_loss(nxt, midx)
            if loss is None or nxt.hp <= loss:
                return None
            nxt.hp -= loss
            nxt.total_hp_loss += loss
            nxt.mp = min(nxt.max_mp, nxt.mp + 1)
            m = self.cmap.monsters[midx]
            nxt.room_id = m.room_id
            nxt.pos = m.pos
            self._on_monster_killed(nxt, midx)
            nxt.steps += 1
            return nxt

        if action.kind == "use_blood_point":
            if nxt.blood_points <= 0:
                return None
            spec = soul_water_spec_for_level(nxt.blood_point_level)
            heal_pct = spec.heal_pct if spec.level > 0 else 0.20
            raw_heal = math.floor(heal_pct * nxt.max_hp)
            new_hp, new_pool = apply_heal_with_blood_pool(
                nxt.hp, nxt.max_hp, nxt.hp_pool, raw_heal, nxt.has_blood_pool
            )
            new_mp = min(nxt.max_mp, nxt.mp + spec.heal_mp) if spec.heal_mp > 0 else nxt.mp
            if new_hp == nxt.hp and new_pool == nxt.hp_pool and new_mp == nxt.mp:
                return None
            nxt.blood_points -= 1
            nxt.hp = new_hp
            nxt.hp_pool = new_pool
            nxt.mp = new_mp
            nxt.steps += 1
            return nxt

        if action.kind == "use_blood_pool":
            if not nxt.has_blood_pool or nxt.hp_pool <= 0:
                return None
            new_hp, new_pool, withdrawn = withdraw_blood_pool(nxt.hp, nxt.max_hp, nxt.hp_pool)
            if withdrawn <= 0:
                return None
            nxt.hp = new_hp
            nxt.hp_pool = new_pool
            nxt.steps += 1
            return nxt

        if action.kind == "use_soul_solvent":
            if not nxt.has_soul_solvent:
                return None
            nxt.has_soul_solvent = False
            nxt.blood_points = nxt.blood_point_max
            nxt.steps += 1
            return nxt

        return None

    def is_victory(self, state: CradleFullState) -> bool:
        return (
            state.exp_monsters_killed == len(self.cmap.exp_monster_indices)
            and len(state.ability_seeds) == len(self.cmap.ability_seed_indices)
            and {1, 2, 3}.issubset(state.boss_phases_cleared)
        )

    def replay(
        self,
        actions: list[CradleFullAction],
        *,
        initial_state: Optional[CradleFullState] = None,
    ) -> dict[str, Any]:
        """Independently verify an action sequence from `initial_state` on the tile grid."""
        cur = initial_state.clone() if initial_state is not None else self.make_initial_state()
        for step_i, act in enumerate(actions):
            if act.kind in ("use_blood_point", "use_blood_pool", "use_soul_solvent"):
                nxt = self.apply_action(cur, act)
                if nxt is None:
                    return {"valid": False, "failed_step": step_i, "action": act, "state": cur}
                cur = nxt
                continue

            reach = self.compute_reachability(cur, allow_traps=True)
            trap_cost = 0
            if act.kind == "collect_item":
                found = dict(reach["free_items"]).get(act.target_idx)
                if found is None:
                    return {"valid": False, "failed_step": step_i, "reason": "item_unreachable", "action": act, "state": cur}
                trap_cost = found
            elif act.kind == "collect_consumable":
                found = dict(reach["free_consumables"]).get(act.target_idx)
                if found is None:
                    return {"valid": False, "failed_step": step_i, "reason": "consumable_unreachable", "action": act, "state": cur}
                trap_cost = found
            elif act.kind == "open_door":
                found = reach["frontier_doors"].get(act.target_idx)
                if found is None:
                    return {"valid": False, "failed_step": step_i, "reason": "door_unreachable", "action": act, "state": cur}
                trap_cost = found
            elif act.kind in ("fight", "cast_q"):
                found = reach["frontier_monsters"].get(act.target_idx)
                if found is None:
                    return {"valid": False, "failed_step": step_i, "reason": "monster_unreachable", "action": act, "state": cur}
                trap_cost = found
            nxt = self.apply_action(cur, act, trap_cost=trap_cost)
            if nxt is None:
                return {"valid": False, "failed_step": step_i, "reason": "illegal_transition", "action": act, "state": cur}
            cur = nxt

        return {
            "valid": True,
            "victory": self.is_victory(cur),
            "final_state": cur,
            "exp_monsters_killed": cur.exp_monsters_killed,
            "exp_monsters_total": len(self.cmap.exp_monster_indices),
            "ability_seeds": len(cur.ability_seeds),
            "ability_seeds_total": len(self.cmap.ability_seed_indices),
            "boss_phases_cleared": sorted(cur.boss_phases_cleared),
            "boss3_mob_kills": cur.boss3_mob_kills,
        }


@dataclass
class CradleFullPlanResult:
    status: str  # SOLVED or INCOMPLETE
    victory: bool
    replay_valid: bool
    actions: list[CradleFullAction]
    final_state: CradleFullState
    exp_monsters_killed: int
    exp_monsters_total: int
    ability_seeds_collected: int
    ability_seeds_total: int
    boss_phases_cleared: list[int]
    boss3_mob_kills: int
    rooms_visited: int


def _collect_free_non_hp(
    sim: CradleFullSimulator,
    state: CradleFullState,
    actions: list[CradleFullAction],
) -> CradleFullState:
    """Greedily collect all zero-trap-cost keys, ability seeds, and stat gems."""
    cur = state
    while True:
        reach = sim.compute_reachability(cur, allow_traps=False)
        opened_door = False
        # 1. Batch-collect all free items (keys, seeds, soul solvent) in one pass
        for iidx, tcost in reach["free_items"]:
            if tcost == 0 and iidx in cur.uncollected_items:
                act = CradleFullAction("collect_item", iidx, note=sim.cmap.items[iidx].name)
                nxt = sim.apply_action(cur, act, trap_cost=0)
                if nxt is not None:
                    cur = nxt
                    actions.append(act)
        # 2. Batch-collect all free non-HP/MP stat consumables in one pass
        for cidx, tcost in reach["free_consumables"]:
            if tcost == 0 and cidx in cur.uncollected_consumables:
                c = sim.cmap.consumables[cidx]
                if c.ctype != "HP" and c.ctype != "MP":
                    act = CradleFullAction("collect_consumable", cidx, note=f"{c.ctype}+{c.value}")
                    nxt = sim.apply_action(cur, act, trap_cost=0)
                    if nxt is not None:
                        cur = nxt
                        actions.append(act)
        # 3. Free zero-key doors (check_item_id == 0) — opening may reveal new areas
        for didx, tcost in reach["frontier_doors"].items():
            if tcost == 0 and didx in cur.closed_doors and sim.cmap.doors[didx].check_item_id == 0:
                act = CradleFullAction("open_door", didx, note="free_door")
                nxt = sim.apply_action(cur, act, trap_cost=0)
                if nxt is not None:
                    cur = nxt
                    actions.append(act)
                    opened_door = True
        if not opened_door:
            break
    return cur


def _heal_to_need(
    sim: CradleFullSimulator,
    state: CradleFullState,
    actions: list[CradleFullAction],
    needed_hp: int,
    *,
    allow_blood_point: bool = True,
) -> CradleFullState:
    """Pick up minimal-overflow reachable HP potions (and blood points if needed) until hp >= needed_hp."""
    cur = state
    while cur.hp < needed_hp and cur.hp < cur.max_hp:
        reach = sim.compute_reachability(cur, allow_traps=False)
        missing = cur.max_hp - cur.hp
        hp_pots = [
            (cidx, sim.cmap.consumables[cidx].value)
            for cidx, tcost in reach["free_consumables"]
            if tcost == 0 and sim.cmap.consumables[cidx].ctype == "HP"
        ]
        if hp_pots:
            # Prefer largest potion that doesn't overflow; otherwise smallest potion
            non_over = [(cidx, v) for cidx, v in hp_pots if v <= missing]
            if non_over:
                best_cidx, best_v = max(non_over, key=lambda x: x[1])
            else:
                best_cidx, best_v = min(hp_pots, key=lambda x: x[1])
            act = CradleFullAction("collect_consumable", best_cidx, note=f"HP+{best_v}")
            nxt = sim.apply_action(cur, act, trap_cost=0)
            if nxt is not None:
                cur = nxt
                actions.append(act)
                continue
        if cur.has_blood_pool and cur.hp_pool > 0 and cur.hp < cur.max_hp:
            act = CradleFullAction("use_blood_pool", note="R_pool")
            nxt = sim.apply_action(cur, act)
            if nxt is not None:
                cur = nxt
                actions.append(act)
                continue
        if allow_blood_point and cur.blood_points > 0 and cur.hp < cur.max_hp:
            act = CradleFullAction("use_blood_point", note="F_heal")
            nxt = sim.apply_action(cur, act)
            if nxt is not None:
                cur = nxt
                actions.append(act)
                continue
        if allow_blood_point and cur.has_soul_solvent and cur.blood_points == 0:
            act = CradleFullAction("use_soul_solvent", note="refill_bp")
            nxt = sim.apply_action(cur, act)
            if nxt is not None:
                cur = nxt
                actions.append(act)
                continue
        break
    return cur


def _door_roi_score(sim: CradleFullSimulator, state: CradleFullState, didx: int) -> tuple[float, int]:
    """Estimate ROI of opening door `didx` by simulating opening it and inspecting newly unlocked nodes."""
    d = sim.cmap.doors[didx]
    before = sim.compute_reachability(state, allow_traps=False)
    before_items = {i for i, _ in before["free_items"]}
    before_cons = {c for c, _ in before["free_consumables"]}
    before_mons = set(before["frontier_monsters"].keys())

    test_state = state.clone()
    for sd in sim.cmap.door_at.get((d.room_id, d.pos[0], d.pos[1]), (didx,)):
        test_state.closed_doors.discard(sd)
    after = sim.compute_reachability(test_state, allow_traps=False)
    new_items = {i for i, _ in after["free_items"]} - before_items
    new_cons = {c for c, _ in after["free_consumables"]} - before_cons
    new_mons = set(after["frontier_monsters"].keys()) - before_mons

    score = 0.0
    for iidx in new_items:
        it = sim.cmap.items[iidx]
        if it.is_ability_seed:
            score += 10000.0
        elif it.item_id == 3:  # Red key
            score += 800.0
        elif it.item_id == 2:  # Blue key
            score += 400.0
        elif it.item_id == 1:  # Yellow key
            score += 220.0
    for cidx in new_cons:
        c = sim.cmap.consumables[cidx]
        if c.ctype == "ATK":
            score += c.value * 160.0
        elif c.ctype == "DEF":
            score += c.value * 140.0
        elif c.ctype == "MDEF":
            score += c.value * 30.0
        elif c.ctype == "HPMAX":
            score += c.value * 0.6
        elif c.ctype == "HP":
            score += c.value * 0.15
    for midx in new_mons:
        m = sim.cmap.monsters[midx]
        if m.exp > 0:
            score += 120.0
        if m.is_boss:
            score += 5000.0
    # Penalize blue/red keys slightly unless high value
    key_weight = {1: 1.0, 2: 2.2, 3: 0.5}.get(d.check_item_id, 1.0)
    return score / key_weight, len(new_items) + len(new_cons) + len(new_mons)


def _incremental_unlock_preview(
    sim: CradleFullSimulator,
    state: CradleFullState,
    base_visited: set[tuple[str, int, int]],
    visited_rooms: set[str],
    start_room: str,
    start_pos: tuple[int, int],
    tp_by_src: dict[tuple[str, int, int], list[TeleportEdge]],
    cap_hp: int,
    mp_val: float,
    max_depth: int = 2,
) -> tuple[list[tuple[int, int, int]], list[tuple[int, int, int]], dict[str, tuple[int, int]], list[tuple[int, int, int]]]:
    """Multi-layer incremental BFS from `(start_room, start_pos)` skipping `base_visited`."""
    cmap = sim.cmap
    start_key = (start_room, start_pos[0], start_pos[1])
    seen: dict[tuple[str, int, int], tuple[int, int]] = {start_key: (0, 0)}
    q: deque[tuple[tuple[str, int, int], int, int]] = deque([(start_key, 0, 0)])
    items_by_d: list[tuple[int, int, int]] = []
    cons_by_d: list[tuple[int, int, int]] = []
    bosses_by_d: list[tuple[int, int, int]] = []
    new_rooms: dict[str, tuple[int, int]] = {}
    if start_room not in visited_rooms:
        new_rooms[start_room] = (0, 0)

    while q:
        (rid, x, y), d, ecost = q.popleft()
        k = (rid, x, y)
        for iidx in cmap.item_at.get(k, ()):
            if iidx in state.uncollected_items:
                items_by_d.append((iidx, d, ecost))
        for cidx in cmap.consumable_at.get(k, ()):
            if cidx in state.uncollected_consumables:
                cons_by_d.append((cidx, d, ecost))
        for tp in tp_by_src.get(k, ()):
            dk = (tp.dst_room, tp.dst_pos[0], tp.dst_pos[1])
            if tp.dst_room not in visited_rooms:
                if tp.dst_room not in new_rooms or (d, ecost) < new_rooms[tp.dst_room]:
                    new_rooms[tp.dst_room] = (d, ecost)
            if dk not in base_visited and (dk not in seen or (d, ecost) < seen[dk]):
                seen[dk] = (d, ecost)
                q.appendleft((dk, d, ecost))
        room = cmap.rooms[rid]
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            nx, ny = x + dx, y + dy
            if not (0 <= nx < room.width and 0 <= ny < room.height):
                continue
            if (nx, ny) in room.blocked:
                continue
            nk = (rid, nx, ny)
            if nk in base_visited:
                continue
            nd, necost = d, ecost
            midx = cmap.monster_at.get(nk)
            if midx is not None and midx in state.alive_monsters:
                m = cmap.monsters[midx]
                if m.is_boss:
                    bosses_by_d.append((midx, d, ecost))
                mloss = sim.preview_battle_loss(state, midx)
                if mloss is None or mloss >= cap_hp:
                    if "命落终影" in m.trait_names() or "长河虚像" in m.trait_names():
                        continue
                    qdmg, _ = sim.preview_q_skill(state, midx)
                    if qdmg <= 0:
                        continue
                    eff_hp = sim.effective_monster_hp(state, midx)
                    mloss = int((eff_hp / max(1, qdmg)) * 160)
                nd = d + 1
                necost = ecost + mloss
                if nd > max_depth:
                    continue
            else:
                d_list = cmap.door_at.get(nk)
                if d_list:
                    open_blocked = [didx for didx in d_list if didx in state.closed_doors]
                    if open_blocked:
                        if any(cmap.doors[didx].check_item_id > 0 for didx in open_blocked):
                            if all(sim.can_open_door(state, didx)[0] for didx in open_blocked):
                                nd = d + 1
                            else:
                                continue
                        else:
                            nd = d + 1
                        if nd > max_depth:
                            continue
            if nk not in seen or (nd, necost) < seen[nk]:
                seen[nk] = (nd, necost)
                if nd == d:
                    q.appendleft((nk, nd, necost))
                else:
                    q.append((nk, nd, necost))
    return items_by_d, cons_by_d, new_rooms, bosses_by_d


def _score_unlock_info(
    cmap: CradleFullMap,
    items_by_d: list[tuple[int, int, int]],
    cons_by_d: list[tuple[int, int, int]],
    new_rooms: dict[str, tuple[int, int]],
    bosses_by_d: list[tuple[int, int, int]],
    prog: float,
    max_hp: int,
) -> float:
    stat_scale = max(0.35, 1.45 - prog)
    val = 0.0

    def weight(d: int, ecost: int) -> float:
        dw = {0: 1.0, 1: 0.65, 2: 0.25}.get(d, 0.08)
        cw = 1.0 / (1.0 + ecost / max(500.0, max_hp * 0.55))
        return dw * cw

    for iidx, d, ec in items_by_d:
        w = weight(d, ec)
        it = cmap.items[iidx]
        if it.is_ability_seed:
            val += 18000.0 * w
        elif it.item_id == 3:
            val += 9000.0 * w
        elif it.item_id == 2:
            val += 2400.0 * stat_scale * w
        elif it.item_id == 1:
            val += 800.0 * stat_scale * w
        elif it.item_id == 98:
            val += 2500.0 * w
    for cidx, d, ec in cons_by_d:
        w = weight(d, ec)
        c = cmap.consumables[cidx]
        if c.ctype == "ATK":
            val += c.value * 2400.0 * stat_scale * w
        elif c.ctype == "DEF":
            val += c.value * 1450.0 * stat_scale * w
        elif c.ctype == "MDEF":
            val += c.value * 130.0 * stat_scale * w
        elif c.ctype == "HPMAX":
            val += c.value * 2.2 * w
        elif c.ctype == "HP":
            val += c.value * 0.85 * w
    for _, (d, ec) in new_rooms.items():
        val += 5500.0 * weight(d, ec)
    for _, d, ec in bosses_by_d:
        val += 1600.0 * weight(d, ec)
    return val


def solve_cradle_full_map(
    c1_path: str | Path = DEFAULT_C1_PATH,
    levels_path: str | Path = DEFAULT_LEVELS_PATH,
    *,
    max_iterations: int = 5000,
    immediate_level_up: bool = False,
) -> CradleFullPlanResult:
    """Solve 《王女摇篮》 (C1-Relic) end-to-end across all 33 playable rooms.

    Uses incremental multi-layer ROI lookahead, MP-battery preservation for
    multi-trip Q【血嗜斩】 boss chipping (with 威压 >50% HP bonus), 敲骨吸髓
    remnant deferral, and Phase 3 【神落残影·烬灭】 20-mob execution.
    """
    cmap = load_c1_relic_map(c1_path, levels_path)
    sim = CradleFullSimulator(cmap, immediate_level_up=immediate_level_up)
    cur = sim.make_initial_state()
    actions: list[CradleFullAction] = []
    rooms_visited: set[str] = {cur.room_id}

    remnant_boss_in_room: dict[str, int] = {}
    for m in cmap.monsters:
        if any(sk == "敲骨吸髓" for sk, _ in m.skills):
            remnant_boss_in_room[m.room_id] = m.idx

    def max_healable_hp(
        state: CradleFullState, r_info: dict[str, Any], *, include_bp: bool = True
    ) -> int:
        pot_sum = sum(
            cmap.consumables[cidx].value
            for cidx, tcost in r_info["free_consumables"]
            if tcost == 0 and cmap.consumables[cidx].ctype == "HP"
        )
        pool_add = state.hp_pool if state.has_blood_pool else 0
        if not include_bp:
            return max(state.hp, min(state.max_hp, state.hp + pool_add + pot_sum))
        bp_total = state.blood_points + (state.blood_point_max if state.has_soul_solvent else 0)
        spec = soul_water_spec_for_level(state.blood_point_level)
        heal_pct = spec.heal_pct if spec.level > 0 else 0.20
        return max(state.hp, min(state.max_hp, state.hp + pool_add + pot_sum + bp_total * int(heal_pct * state.max_hp)))

    def best_q_fight(
        state: CradleFullState, midx: int, tcost: int, cap_hp: int, mp_val: float, *, can_weiya: bool = False
    ) -> Optional[tuple[float, int, int, int, bool]]:
        m = cmap.monsters[midx]
        max_q = 0 if "命落终影" in m.trait_names() else min(state.mp // 2, 5)
        best_opt = None
        for q_cnt in range(max_q + 1):
            # Test both current HP and (if q_cnt > 0 and below 50% HP and potions allow) pre-healing to >50% for 威压
            weiya_modes = [False]
            if q_cnt > 0 and can_weiya and state.hp * 2 <= state.max_hp and cap_hp > state.max_hp // 2:
                weiya_modes.append(True)
            for use_weiya in weiya_modes:
                st_q = state.clone()
                if use_weiya:
                    st_q.hp = (st_q.max_hp // 2) + 1
                ok_q = True
                q_heal = 0
                for _ in range(q_cnt):
                    if midx not in st_q.alive_monsters:
                        break
                    dmg, heal = sim.preview_q_skill(st_q, midx)
                    if dmg <= 0:
                        ok_q = False
                        break
                    nxt_q = sim.apply_action(st_q, CradleFullAction("cast_q", midx))
                    if nxt_q is None:
                        ok_q = False
                        break
                    q_heal += heal
                    st_q = nxt_q
                if not ok_q:
                    continue
                if midx not in st_q.alive_monsters:
                    loss = 0
                else:
                    loss = sim.preview_battle_loss(st_q, midx)
                    if loss is None:
                        continue
                raw_hp_need = loss + tcost
                if use_weiya:
                    raw_hp_need = max(raw_hp_need, (state.max_hp // 2) + 1)
                if raw_hp_need >= cap_hp + q_heal:
                    continue
                eff_cost = (loss + tcost - q_heal) + q_cnt * 2 * mp_val
                if best_opt is None or eff_cost < best_opt[0]:
                    best_opt = (eff_cost, raw_hp_need, q_cnt, q_heal, use_weiya)
        return best_opt

    for _ in range(max_iterations):
        cur = _collect_free_non_hp(sim, cur, actions)
        rooms_visited.add(cur.room_id)
        if sim.is_victory(cur):
            break

        prog = cur.exp_monsters_killed / max(1, len(cmap.exp_monster_indices))
        reach = sim.compute_reachability(cur, allow_traps=False)
        base_visited = set(reach["walkable_cost"].keys())
        for rid, _, _ in base_visited:
            rooms_visited.add(rid)

        tp_by_src: dict[tuple[str, int, int], list[TeleportEdge]] = {}
        for rid, room in cmap.rooms.items():
            for tp in room.teleports:
                if sim._can_pass_teleport(cur, tp):
                    tp_by_src.setdefault((rid, tp.src_pos[0], tp.src_pos[1]), []).append(tp)
        for tp in sim._dynamic_teleports(cur):
            tp_by_src.setdefault((tp.src_room, tp.src_pos[0], tp.src_pos[1]), []).append(tp)

        mp_val = 160.0 * (0.20 if cur.mp >= cur.max_mp - 1 else (0.65 if cur.mp >= 6 else 1.4))
        cap_hp_no_bp = max_healable_hp(cur, reach, include_bp=False)
        cap_hp_full = max_healable_hp(cur, reach, include_bp=True)
        # Conserve blood points & soul solvent until max_hp is grown or no non-BP move exists
        cap_hp = cap_hp_full if cur.max_hp >= 2400 else cap_hp_no_bp

        # 1. Zero-loss kills (preserve dead-end 0-loss mobs as MP batteries)
        has_aura_or_boss_frontier = any(
            any(sk == "不屈号令" for sk, _ in cmap.monsters[midx].skills)
            or cmap.monsters[midx].is_boss
            for midx in reach["frontier_monsters"]
        )
        has_cheap_mp_battery = any(
            (
                (sim.preview_battle_loss(cur, midx) is not None)
                and (sim.preview_battle_loss(cur, midx) + tcost <= 180)
                and not any(sk == "不屈号令" for sk, _ in cmap.monsters[midx].skills)
                and not cmap.monsters[midx].is_boss
                and "长河虚像" not in cmap.monsters[midx].trait_names()
            )
            for midx, tcost in reach["frontier_monsters"].items()
        )
        zero_kills: list[tuple[int, int, int]] = []
        for midx, tcost in reach["frontier_monsters"].items():
            m = cmap.monsters[midx]
            if "长河虚像" in m.trait_names():
                continue
            rb = remnant_boss_in_room.get(m.room_id)
            if m.is_remnant and rb is not None and rb in cur.alive_monsters:
                continue
            loss = sim.preview_battle_loss(cur, midx)
            if loss is not None and loss + tcost == 0:
                info = _incremental_unlock_preview(
                    sim, cur, base_visited, rooms_visited, m.room_id, m.pos, tp_by_src, cap_hp, mp_val
                )
                has_real_unlock = (
                    bool(info[0])
                    or bool(info[2])
                    or bool(info[3])
                    or any(cmap.consumables[cidx].ctype != "HP" for cidx, _, _ in info[1])
                )
                if has_real_unlock or m.room_id == "Relic_Boss_03":
                    zero_kills.append((0, midx, tcost))
                elif has_aura_or_boss_frontier and cur.mp < cur.max_mp - 1:
                    zero_kills.append((1, midx, tcost))
        if zero_kills:
            zero_kills.sort()
            _, midx, tcost = zero_kills[0]
            act_f = CradleFullAction("fight", midx, note=cmap.monsters[midx].name)
            nxt = sim.apply_action(cur, act_f, trap_cost=tcost)
            if nxt is not None:
                cur = nxt
                actions.append(act_f)
                rooms_visited.add(cur.room_id)
                continue

        # 1.5. Prevent MP overflow or chip priority aura-holder/boss once MP is ready
        if cur.mp >= 2:
            chip_targets: list[tuple[int, int]] = []
            for midx in reach["frontier_monsters"]:
                m = cmap.monsters[midx]
                if "命落终影" in m.trait_names() or "长河虚像" in m.trait_names():
                    continue
                dmg, _ = sim.preview_q_skill(cur, midx)
                if dmg <= 0:
                    continue
                mloss = sim.preview_battle_loss(cur, midx)
                if mloss is not None and mloss <= 250:
                    continue
                if "盾牌格挡" in m.trait_names():
                    continue
                is_aura = any(sk == "不屈号令" for sk, _ in m.skills)
                is_priority_boss = is_aura or m.is_boss or m.name == "遗骸统领"
                # Fire on aura/boss whenever MP >= 2 once it's on the frontier
                if (is_aura and cur.mp >= 2) or (
                    cur.mp >= cur.max_mp - 1 and is_priority_boss
                ):
                    prio = (
                        (20000 if is_aura else 0)
                        + (15000 if m.is_boss else 0)
                        + (8000 if m.name == "遗骸统领" else 0)
                        + (3000 if mloss is None else min(2500, mloss))
                        + dmg * 10
                    )
                    chip_targets.append((prio, midx))
            if chip_targets:
                chip_targets.sort(reverse=True)
                t_midx = chip_targets[0][1]
                if cur.hp * 2 <= cur.max_hp:
                    t_m = cmap.monsters[t_midx]
                    allow_bp_q = any(sk == "不屈号令" for sk, _ in t_m.skills) or t_m.is_boss
                    cur = _heal_to_need(sim, cur, actions, (cur.max_hp // 2) + 1, allow_blood_point=allow_bp_q)
                act_q = CradleFullAction("cast_q", t_midx, note=f"Q_chip->{cmap.monsters[t_midx].name}")
                nxt = sim.apply_action(cur, act_q)
                if nxt is not None:
                    cur = nxt
                    actions.append(act_q)
                    continue

        # 2. Unified ROI ranking for frontier monsters & doors
        candidates: list[tuple[float, str, tuple[Any, ...]]] = []
        for midx, tcost in reach["frontier_monsters"].items():
            m = cmap.monsters[midx]
            if "长河虚像" in m.trait_names():
                continue
            opt = best_q_fight(cur, midx, tcost, cap_hp, mp_val, can_weiya=(cap_hp_no_bp > cur.max_hp // 2))
            if opt is None:
                continue
            eff_cost, raw_hp_need, q_cnt, _, use_weiya = opt
            info = _incremental_unlock_preview(
                sim, cur, base_visited, rooms_visited, m.room_id, m.pos, tp_by_src, cap_hp, mp_val
            )
            unlock_val = _score_unlock_info(cmap, *info, prog, cur.max_hp)
            bonus = 0.0
            is_this_aura = any(sk == "不屈号令" for sk, _ in m.skills)
            if is_this_aura:
                bonus += 3000.0
                # Don't eat huge melee loss on an aura-holder while cheap MP-battery mobs remain to Q-chip it
                if raw_hp_need > 600 and has_cheap_mp_battery:
                    bonus -= 6000.0
            elif sim.room_aura_hp_bonus(cur, m.room_id) > 0.0 and eff_cost > 300:
                # Defer high-loss fights against aura-buffed mobs until the aura holder dies
                bonus -= 1800.0
            if m.room_id == "Relic_Boss_03" and m.boss_phase == 0:
                bonus += 3500.0
            if m.exp > 0:
                bonus += 100.0
            if m.is_boss and m.boss_phase in (1, 2):
                bonus += 2500.0
                if "命落终影" not in m.trait_names() and raw_hp_need > 700 and has_cheap_mp_battery:
                    bonus -= 6000.0
            if m.name == "神落戍卫":
                bonus += 3000.0
            rb = remnant_boss_in_room.get(m.room_id)
            is_protected_remnant = m.is_remnant and rb is not None and rb in cur.alive_monsters
            if is_protected_remnant:
                bonus -= 7000.0
            # Preserve dead-end mobs as MP batteries until an aura-holder/boss needs Q-chipping
            is_dead_end_mob = (
                not info[0]
                and not info[2]
                and not info[3]
                and not any(cmap.consumables[cidx].ctype != "HP" for cidx, _, _ in info[1])
                and not m.is_boss
                and not is_this_aura
                and m.room_id != "Relic_Boss_03"
                and m.name != "神落戍卫"
            )
            if is_dead_end_mob:
                hp_behind = sum(
                    cmap.consumables[cidx].value
                    for cidx, dd, _ in info[1]
                    if dd == 0 and cmap.consumables[cidx].ctype == "HP"
                )
                if hp_behind > eff_cost + 80 and not is_protected_remnant:
                    # Net-positive HP potion guard: worth taking when needed
                    pass
                elif (
                    has_aura_or_boss_frontier
                    and cur.mp < cur.max_mp - 1
                    and eff_cost <= 300
                    and not is_protected_remnant
                ):
                    bonus += 1500.0
                else:
                    bonus -= 8000.0
            net_score = unlock_val + bonus - eff_cost
            if unlock_val > 0 and eff_cost > 0:
                net_score += min(2800.0, (unlock_val / max(40.0, eff_cost)) * 200.0)
            candidates.append((net_score, "monster", (midx, q_cnt, raw_hp_need, tcost, use_weiya)))

        for didx, tcost in reach["frontier_doors"].items():
            ok_k, _, _ = sim.can_open_door(cur, didx, use_blood_point=False)
            if not ok_k:
                continue
            d = cmap.doors[didx]
            info = _incremental_unlock_preview(
                sim, cur, base_visited, rooms_visited, d.room_id, d.pos, tp_by_src, cap_hp, mp_val
            )
            unlock_val = _score_unlock_info(cmap, *info, prog, cur.max_hp)
            has_d0 = (
                any(dd == 0 for _, dd, _ in info[0])
                or any(dd == 0 for _, dd, _ in info[1])
                or any(dd == 0 for dd, _ in info[2].values())
            )
            if d.check_item_id in (2, 3) and not has_d0 and unlock_val < 500.0:
                continue
            kcost = {1: 1600.0, 2: 2600.0, 3: 800.0}.get(d.check_item_id, 0.0)
            if d.check_item_id == 1:
                yk = cur.keys.get(1, 0)
                if yk <= 2:
                    kcost *= 1.5
                elif yk >= 7:
                    kcost *= 0.6
            elif d.check_item_id == 2:
                if cur.keys.get(2, 0) <= 1:
                    kcost *= 1.4
                # Avoid spending a Blue Key when a Yellow/Free door opens the same d=0 pocket
                # (e.g., symmetric yellow/blue entryways like Relic_04 (10,4) vs (14,4))
                room = cmap.rooms[d.room_id]
                p_seen = {d.pos}
                p_q = deque([d.pos])
                has_cheaper_entry = False
                while p_q:
                    px, py = p_q.popleft()
                    for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                        nx, ny = px + dx, py + dy
                        if (nx, ny) in p_seen or not (0 <= nx < room.width and 0 <= ny < room.height):
                            continue
                        if (nx, ny) in room.blocked:
                            continue
                        nk = (d.room_id, nx, ny)
                        if nk in base_visited:
                            continue
                        d_other = cmap.door_at.get(nk)
                        if d_other:
                            if any(
                                od in cur.closed_doors and cmap.doors[od].check_item_id < d.check_item_id
                                for od in d_other
                            ):
                                has_cheaper_entry = True
                                break
                            continue
                        midx_o = cmap.monster_at.get(nk)
                        if midx_o is not None and midx_o in cur.alive_monsters:
                            continue
                        p_seen.add((nx, ny))
                        p_q.append((nx, ny))
                    if has_cheaper_entry:
                        break
                if has_cheaper_entry:
                    kcost += 15000.0
            candidates.append((unlock_val - kcost - tcost, "door", (didx, tcost)))

        candidates.sort(key=lambda x: x[0], reverse=True)
        acted = False
        for _, kind, payload in candidates:
            if kind == "door":
                didx, tcost = payload
                if tcost > 0 and cur.hp <= tcost:
                    cur = _heal_to_need(sim, cur, actions, tcost + 1)
                act_d = CradleFullAction("open_door", didx, note=cmap.doors[didx].check_item_name or "door")
                nxt = sim.apply_action(cur, act_d, trap_cost=tcost)
                if nxt is not None:
                    cur = nxt
                    actions.append(act_d)
                    rooms_visited.add(cur.room_id)
                    acted = True
                    break
            else:
                midx, q_cnt, raw_hp_need, tcost, use_weiya = payload
                if use_weiya and cur.hp * 2 <= cur.max_hp:
                    cur = _heal_to_need(sim, cur, actions, (cur.max_hp // 2) + 1, allow_blood_point=False)
                if cur.hp <= raw_hp_need:
                    allow_bp_here = cur.max_hp >= 2400 or any(
                        sk == "不屈号令" for sk, _ in cmap.monsters[midx].skills
                    ) or cmap.monsters[midx].is_boss
                    cur = _heal_to_need(sim, cur, actions, raw_hp_need + 1, allow_blood_point=allow_bp_here)
                st_try = cur.clone()
                q_acts: list[CradleFullAction] = []
                for _ in range(q_cnt):
                    if midx in st_try.alive_monsters and st_try.mp >= 2:
                        act_q = CradleFullAction("cast_q", midx, note=f"Q->{cmap.monsters[midx].name}")
                        nxt_q = sim.apply_action(st_try, act_q)
                        if nxt_q is not None:
                            st_try = nxt_q
                            q_acts.append(act_q)
                if midx not in st_try.alive_monsters:
                    cur = st_try
                    actions.extend(q_acts)
                    rooms_visited.add(cur.room_id)
                    acted = True
                    break
                loss_after = sim.preview_battle_loss(st_try, midx)
                if loss_after is not None and st_try.hp > loss_after + tcost:
                    cur = st_try
                    actions.extend(q_acts)
                    act_f = CradleFullAction("fight", midx, note=cmap.monsters[midx].name)
                    nxt_f = sim.apply_action(cur, act_f, trap_cost=tcost)
                    if nxt_f is not None:
                        cur = nxt_f
                        actions.append(act_f)
                        rooms_visited.add(cur.room_id)
                        acted = True
                        break
        if acted:
            continue

        # 3. Stalemate Q-chip fallback (heal above 50% HP for 威压 1.65x ATK scaling when possible)
        if cur.mp >= 2:
            chip_targets2 = []
            for midx in reach["frontier_monsters"]:
                m = cmap.monsters[midx]
                if "命落终影" in m.trait_names() or "长河虚像" in m.trait_names():
                    continue
                dmg, _ = sim.preview_q_skill(cur, midx)
                if dmg > 0:
                    prio = (
                        (20000 if any(sk == "不屈号令" for sk, _ in m.skills) else 0)
                        + (15000 if m.is_boss else 0)
                        + (8000 if m.name == "遗骸统领" else 0)
                        + (3000 if m.exp > 0 else 0)
                        + dmg * 5
                    )
                    chip_targets2.append((prio, midx))
            if chip_targets2:
                chip_targets2.sort(reverse=True)
                t_midx = chip_targets2[0][1]
                if cur.hp * 2 <= cur.max_hp:
                    t_m = cmap.monsters[t_midx]
                    allow_bp_q = any(sk == "不屈号令" for sk, _ in t_m.skills) or t_m.is_boss
                    cur = _heal_to_need(sim, cur, actions, (cur.max_hp // 2) + 1, allow_blood_point=allow_bp_q)
                act_q = CradleFullAction("cast_q", t_midx, note=f"Q_chip->{cmap.monsters[t_midx].name}")
                nxt = sim.apply_action(cur, act_q)
                if nxt is not None:
                    cur = nxt
                    actions.append(act_q)
                    continue

        # 3.5. If no move succeeded with cap_hp_no_bp, retry frontier monsters with blood points allowed
        if cap_hp < cap_hp_full:
            bp_cands = []
            for midx, tcost in reach["frontier_monsters"].items():
                m = cmap.monsters[midx]
                if "长河虚像" in m.trait_names():
                    continue
                opt = best_q_fight(cur, midx, tcost, cap_hp_full, mp_val)
                if opt is not None:
                    bp_cands.append((opt[0], midx, opt[2], opt[1], tcost))
            if bp_cands:
                bp_cands.sort(key=lambda x: x[0])
                _, midx, q_cnt, raw_need, tcost = bp_cands[0]
                if cur.hp <= raw_need:
                    cur = _heal_to_need(sim, cur, actions, raw_need + 1, allow_blood_point=True)
                st_try = cur.clone()
                q_acts = []
                for _ in range(q_cnt):
                    if midx in st_try.alive_monsters and st_try.mp >= 2:
                        act_q = CradleFullAction("cast_q", midx, note=f"Q->{cmap.monsters[midx].name}")
                        nxt_q = sim.apply_action(st_try, act_q)
                        if nxt_q is not None:
                            st_try = nxt_q
                            q_acts.append(act_q)
                if midx not in st_try.alive_monsters:
                    cur = st_try
                    actions.extend(q_acts)
                    rooms_visited.add(cur.room_id)
                    continue
                loss_after = sim.preview_battle_loss(st_try, midx)
                if loss_after is not None and st_try.hp > loss_after + tcost:
                    cur = st_try
                    actions.extend(q_acts)
                    act_f = CradleFullAction("fight", midx, note=cmap.monsters[midx].name)
                    nxt_f = sim.apply_action(cur, act_f, trap_cost=tcost)
                    if nxt_f is not None:
                        cur = nxt_f
                        actions.append(act_f)
                        rooms_visited.add(cur.room_id)
                        continue

        # 4. Trap-crossing fallback (require 2 * tcost HP to ensure we can walk back out!)
        reach_trap = sim.compute_reachability(cur, allow_traps=True)
        trap_acted = False
        for iidx, tcost in sorted(reach_trap["free_items"], key=lambda x: x[1]):
            need_hp = 2 * tcost + 1 if tcost > 0 else 1
            if cur.hp < need_hp:
                cur = _heal_to_need(sim, cur, actions, need_hp)
            if cur.hp >= need_hp:
                act = CradleFullAction("collect_item", iidx, note=cmap.items[iidx].name)
                nxt = sim.apply_action(cur, act, trap_cost=tcost)
                if nxt is not None:
                    cur = nxt
                    actions.append(act)
                    trap_acted = True
                    break
        if trap_acted:
            continue
        for cidx, tcost in sorted(reach_trap["free_consumables"], key=lambda x: x[1]):
            c = cmap.consumables[cidx]
            if c.ctype == "HP" and c.value <= 2 * tcost:
                continue
            need_hp = 2 * tcost + 1 if tcost > 0 else 1
            if cur.hp < need_hp:
                cur = _heal_to_need(sim, cur, actions, need_hp)
            if cur.hp >= need_hp:
                act = CradleFullAction("collect_consumable", cidx, note=f"{c.ctype}+{c.value}")
                nxt = sim.apply_action(cur, act, trap_cost=tcost)
                if nxt is not None:
                    cur = nxt
                    actions.append(act)
                    trap_acted = True
                    break
        if trap_acted:
            continue
        for didx, tcost in sorted(reach_trap["frontier_doors"].items(), key=lambda x: x[1]):
            if not sim.can_open_door(cur, didx)[0]:
                continue
            if cur.hp <= tcost:
                cur = _heal_to_need(sim, cur, actions, tcost + 1)
            if cur.hp > tcost:
                act_d = CradleFullAction("open_door", didx, note=cmap.doors[didx].check_item_name or "door")
                nxt = sim.apply_action(cur, act_d, trap_cost=tcost)
                if nxt is not None:
                    cur = nxt
                    actions.append(act_d)
                    trap_acted = True
                    break
        if trap_acted:
            continue
        best_tm = None
        for midx, tcost in reach_trap["frontier_monsters"].items():
            m = cmap.monsters[midx]
            if "长河虚像" in m.trait_names():
                continue
            opt = best_q_fight(cur, midx, tcost, cap_hp, mp_val)
            if opt is not None and (best_tm is None or opt[0] < best_tm[0]):
                best_tm = (opt[0], midx, opt[2], opt[1], tcost)
        if best_tm is not None:
            _, midx, q_cnt, raw_need, tcost = best_tm
            if cur.hp <= raw_need:
                cur = _heal_to_need(sim, cur, actions, raw_need + 1)
            st_try = cur.clone()
            q_acts = []
            for _ in range(q_cnt):
                if midx in st_try.alive_monsters and st_try.mp >= 2:
                    act_q = CradleFullAction("cast_q", midx, note=f"Q->{cmap.monsters[midx].name}")
                    nxt_q = sim.apply_action(st_try, act_q)
                    if nxt_q is not None:
                        st_try = nxt_q
                        q_acts.append(act_q)
            if midx not in st_try.alive_monsters:
                cur = st_try
                actions.extend(q_acts)
                continue
            loss_after = sim.preview_battle_loss(st_try, midx)
            if loss_after is not None and st_try.hp > loss_after + tcost:
                cur = st_try
                actions.extend(q_acts)
                act_f = CradleFullAction("fight", midx, note=cmap.monsters[midx].name)
                nxt_f = sim.apply_action(cur, act_f, trap_cost=tcost)
                if nxt_f is not None:
                    cur = nxt_f
                    actions.append(act_f)
                    continue
        break

    rep = sim.replay(actions)
    victory = sim.is_victory(cur)
    return CradleFullPlanResult(
        status="SOLVED" if (victory and rep["valid"]) else "INCOMPLETE",
        victory=victory,
        replay_valid=bool(rep["valid"]),
        actions=actions,
        final_state=cur,
        exp_monsters_killed=cur.exp_monsters_killed,
        exp_monsters_total=len(cmap.exp_monster_indices),
        ability_seeds_collected=len(cur.ability_seeds),
        ability_seeds_total=len(cmap.ability_seed_indices),
        boss_phases_cleared=sorted(cur.boss_phases_cleared),
        boss3_mob_kills=cur.boss3_mob_kills,
        rooms_visited=len(rooms_visited),
    )

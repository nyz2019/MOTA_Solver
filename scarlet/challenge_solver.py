"""Challenge Mode Deep Macro Solver & Deterministic Replay Verifier (C1–C6).

Non-overwriting, strictly isolated (`scarlet/` only) solver implementing Interface
Contract #4 (`PROJECT.md`):
- Compiles any Challenge Mode campaign (`C1_Relic` .. `C6_Juggernaut`) into a
  unified component-compressed `ChallengeMacroWorld` shared identically by both
  the pure-Python beam/Pareto solver (`solve_challenge_python`) and the additive
  Rust multi-word BitSet + Rayon solver (`solve_challenge_rust`).
- Enforces ALL verified Chronicle of Scarlet rules:
  1. Zero mid-stage level-ups (post-campaign EXP settlement only).
  2. `玲珑魂水` Lv1–8 exact BP door legality (0 BP doors across C1–C6 Lv1).
  3. `血精石` (`hp_pool`) overflow banking, `R`-key withdrawal, configurable fill
     threshold (`0.49` default for C2 【复仇】, `1.0` otherwise), overheal HP &
     over-MP preservation, `魔核之心` MP refills, `魂水溶剂` BP refills, and
     `以太魔药` potion scaling.
  4. All 10 Ability Seeds (`74..83`) clamped by `codex/levels.json` `*_max`.
  5. `AbilityDoorDominanceTracker` no-late-skim pruning (`pruned_late_ability_doors`).
  6. Per-map `get_map_key_exchange_policy` (`C4`/`C6` repeatable Y↔B ONLY when
     NPC room is reachable; strictly forbidden on `C1`/`C2`/`C3`/`C5`).
  7. Exact multi-key door costs (`check_item_id`, `check_item_value`, `cost_item`)
     plus `check_item_id == 0` free roadblocks / region barriers.
  8. Allied-unit exclusion (`is_allied_unit`, 83 C6 allies filtered while
     accumulating `军团协同` room ATK bonus).
  9. 10-check authoritative deterministic Python replay verifier (`verify_challenge_solution`)
     validating EVERY solution returned by Python OR Rust.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field, replace
import json
import math
from pathlib import Path
import time
from typing import Any, Literal, Mapping, Optional, Sequence

from .key_planner import (
    AbilityDoorDominanceTracker,
    DoorClassification,
    DoorRoomContext,
    MapKeyExchangePolicy,
    canonical_door_id,
    classify_door,
    get_map_key_exchange_policy,
)
from .live_save import LiveSaveSnapshot, ScarletDatabase
from .rust_bridge import (
    is_universal_rust_available,
    solve_challenge_macro_with_rust,
)
from .universal_rules import (
    ABILITY_SEED_SPEC,
    HeroEffectiveStats,
    OVERWORLD_HAZARD_SKILLS,
    PURE_OVERWORLD_TAGS,
    SoulWaterSpec,
    VERIFIED_UNIVERSAL_SKILLS,
    _enemy_param,
    _monster_to_enemy_dict,
    _parse_percent_ratio,
    _skill_part_float,
    _skill_part_percent,
    _split_raw_skill_parts,
    apply_ability_seed,
    apply_heal_with_blood_pool,
    can_open_door_with_bp,
    compute_crystal_res_hp,
    compute_effective_enemy_max_hp,
    compute_hero_effective_stats,
    compute_q_blood_slash_values,
    get_level_entry,
    is_allied_unit,
    is_commander_enemy,
    is_construct_enemy,
    is_ice_element_enemy,
    is_remnant_enemy,
    is_water_element_enemy,
    simulate_universal_battle,
    soul_water_capabilities,
    withdraw_blood_pool,
)

CHALLENGE_MAP_IDS: tuple[str, ...] = (
    "C1_Relic",
    "C2_Temple",
    "C3_AlchemistTower",
    "C4_Clocktower",
    "C5_Trials5",
    "C6_Juggernaut",
)

_MAP_ALIASES: dict[str, str] = {
    "c1": "C1_Relic",
    "c1_relic": "C1_Relic",
    "relic": "C1_Relic",
    "c2": "C2_Temple",
    "c2_temple": "C2_Temple",
    "temple": "C2_Temple",
    "c3": "C3_AlchemistTower",
    "c3_alchemisttower": "C3_AlchemistTower",
    "alchemisttower": "C3_AlchemistTower",
    "c4": "C4_Clocktower",
    "c4_clocktower": "C4_Clocktower",
    "clocktower": "C4_Clocktower",
    "c5": "C5_Trials5",
    "c5_trials5": "C5_Trials5",
    "trials5": "C5_Trials5",
    "c6": "C6_Juggernaut",
    "c6_juggernaut": "C6_Juggernaut",
    "juggernaut": "C6_Juggernaut",
}

_EXCLUDED_ROOMS_BY_MAP: dict[str, set[str]] = {
    "C1_Relic": {
        "Relic_End_01",
        "Relic_End_02",
        "Relic_island",
        "Relic_islandb",
        "Relic_islandc",
        "Relic_Boss_00",
    },
    "C2_Temple": {"Temple_End", "Temple_Boss_00"},
    "C3_AlchemistTower": {"AlchemistTower-C00", "AlchemistTower-C01"},
    "C4_Clocktower": {"Clocktower-b0"},
    "C5_Trials5": {"Trials5-15-1"},
    "C6_Juggernaut": {"Juggernaut-39"},
}

_EXCLUDED_ROOM_PREFIXES: tuple[str, ...] = ("Tutorial-",)

_BOSS_KEYWORDS: tuple[str, ...] = (
    "苏尔特之影",
    "凡性之焰",
    "欲狂炼生者",
    "奥尔弗斯之心",
    "悖德",
    "神锋节点",
    "登天勇士",
)

_WORLD_CACHE: dict[tuple[str, float], "ChallengeMacroWorld"] = {}


def canonical_challenge_map_id(map_id: str) -> str:
    """Resolve short aliases (`'C1'`..`'C6'`) to canonical Challenge map IDs."""
    key = str(map_id or "").strip().lower()
    if key in _MAP_ALIASES:
        return _MAP_ALIASES[key]
    for cid in CHALLENGE_MAP_IDS:
        if cid.lower() == key:
            return cid
    raise ValueError(
        f"Unknown Challenge Mode map_id {map_id!r}; expected one of {CHALLENGE_MAP_IDS} or C1..C6"
    )


def _default_datasets_root() -> Path:
    return Path(__file__).resolve().parent.parent / "datasets" / "scarlet"


def _ev_pos(raw: Mapping[str, Any]) -> Optional[tuple[int, int]]:
    p = raw.get("live_pos") or raw.get("pos")
    if isinstance(p, (list, tuple)) and len(p) >= 2:
        return (int(p[0]), int(p[1]))
    return None


def _normalize_initial_state(raw_init: Mapping[str, Any]) -> LiveSaveSnapshot:
    """Normalize nested dicts in `C*.json` `initial_state` into a `LiveSaveSnapshot`."""
    items_norm: dict[str, int] = {}
    for k, v in (raw_init.get("items") or {}).items():
        if isinstance(v, Mapping):
            cnt = int(v.get("count", 0) or 0)
        else:
            cnt = int(v or 0)
        if cnt > 0:
            items_norm[str(k)] = cnt

    equip_norm: dict[str, Optional[str]] = {}
    for slot, v in (raw_init.get("equip") or {}).items():
        if v is None:
            equip_norm[str(slot)] = None
        elif isinstance(v, Mapping):
            eid = v.get("id")
            equip_norm[str(slot)] = str(eid) if eid is not None else None
        else:
            equip_norm[str(slot)] = str(v)

    talents_norm: dict[str, int] = {}
    for k, v in (raw_init.get("talents") or {}).items():
        if isinstance(v, Mapping):
            lv = int(v.get("level", 0) or 0)
        else:
            lv = int(v or 0)
        if lv > 0:
            talents_norm[str(k)] = lv

    skills_norm: list[str] = []
    for sk in raw_init.get("skills") or ():
        if isinstance(sk, Mapping):
            sid = sk.get("id")
            if sid is not None:
                skills_norm.append(str(int(sid)))
        elif sk is not None:
            skills_norm.append(str(int(sk)))

    start_pos_raw = raw_init.get("start_pos") or [0, 0]
    start_pos = (int(start_pos_raw[0]), int(start_pos_raw[1]))
    keys_dict = {
        "yellow": int(items_norm.get("1", 0)),
        "blue": int(items_norm.get("2", 0)),
        "red": int(items_norm.get("3", 0)),
        "green": int(items_norm.get("4", 0)),
    }
    stats_dict = {
        "hp": int(raw_init.get("hp", 1000)),
        "max_hp": int(raw_init.get("max_hp", 1000)),
        "mp": int(raw_init.get("mp", 10)),
        "max_mp": int(raw_init.get("max_mp", 10)),
        "atk": int(raw_init.get("atk", 1)),
        "def": int(raw_init.get("def", 0)),
        "mdef": int(raw_init.get("mdef", 0)),
        "spd": int(raw_init.get("spd", 5)),
        "level": int(raw_init.get("level", 1)),
        "exp": int(raw_init.get("exp", 0)),
        "gold": int(raw_init.get("gold", 0)),
        "blood_point": int(raw_init.get("blood_point", 3)),
        "hp_pool": int(raw_init.get("hp_pool", 0) or 0),
    }
    start_room = str(raw_init.get("start_map") or "")

    return LiveSaveSnapshot(
        source_path=str(raw_init.get("save_file") or ""),
        source_kind="challenge_initial_state",
        slot_index=0,
        mtime_ns=0,
        save_time="",
        mode="challenge",
        difficulty=int(raw_init.get("difficulty", 1) or 1),
        mission_id=0,
        room_id=start_room,
        map_name=start_room,
        pos=start_pos,
        direction="",
        stats=stats_dict,
        keys=keys_dict,
        items=items_norm,
        equip=equip_norm,
        talents=talents_norm,
        skills=skills_norm,
        skills_ready=list(skills_norm),
        formulas=[],
        game_variables={},
        map_data={},
        cleared_events_by_room={},
        total_cleared_events=0,
        content_hash="",
        hp_pool=int(raw_init.get("hp_pool", 0) or 0),
    )


# ---------------------------------------------------------------------------
# Interface Contract #4 Output Dataclass
# ---------------------------------------------------------------------------


@dataclass
class ChallengeSolveResult:
    map_id: str
    backend: Literal["python", "rust"]
    status: str  # "CLEARED" | "PARTIAL" | "INFEASIBLE"
    victory: bool
    replay_valid: bool
    exp_monsters_killed: int
    exp_monsters_total: int
    seeds_collected: int
    seeds_total: int
    bosses_defeated: list[str]
    remaining_hp: int
    max_hp: int
    hp_pool: int
    remaining_keys: dict[int, int]
    total_remaining_keys: int
    steps: int
    states_expanded: int
    max_depth: int
    elapsed_ms: float
    actions: list[dict[str, Any]]
    pruned_late_ability_doors: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "map_id": self.map_id,
            "backend": self.backend,
            "status": self.status,
            "victory": bool(self.victory),
            "replay_valid": bool(self.replay_valid),
            "exp_monsters_killed": int(self.exp_monsters_killed),
            "exp_monsters_total": int(self.exp_monsters_total),
            "seeds_collected": int(self.seeds_collected),
            "seeds_total": int(self.seeds_total),
            "bosses_defeated": list(self.bosses_defeated),
            "remaining_hp": int(self.remaining_hp),
            "max_hp": int(self.max_hp),
            "hp_pool": int(self.hp_pool),
            "remaining_keys": {int(k): int(v) for k, v in self.remaining_keys.items()},
            "total_remaining_keys": int(self.total_remaining_keys),
            "steps": int(self.steps),
            "states_expanded": int(self.states_expanded),
            "max_depth": int(self.max_depth),
            "elapsed_ms": round(float(self.elapsed_ms), 3),
            "actions": list(self.actions),
            "pruned_late_ability_doors": int(self.pruned_late_ability_doors),
        }


# ---------------------------------------------------------------------------
# Unified Component-Compressed Challenge Macro World
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CompiledMonster:
    eid: int
    room_idx: int
    room_id: str
    pos: tuple[int, int]
    event: str
    name: str
    raw: dict[str, Any]
    enemy_dict: dict[str, Any]
    phys_res: float
    mag_res: float
    exp: int
    gold: int
    is_exp_monster: bool
    is_boss: bool
    is_remnant: bool
    is_ice: bool
    is_construct: bool
    is_water: bool
    is_commander: bool
    aura_key: str
    aura_key_id: int
    aura_max_hp_bonus: float
    aura_atk_bonus: float
    has_ether_drain: bool
    has_mediocrity_evil: bool
    has_corrupt_heart: bool
    has_immune_map_dmg: bool
    has_undying: bool
    has_crystal_res: bool
    is_unbeatable_melee: bool
    has_bone_harvest: bool = False
    is_allied: bool = False
    base_max_hp: int = 0
    q_immune: bool = False
    q_shield_block_sub: float = 0.0
    q_holy_shield_sub: float = 0.0
    q_kuxiu_mult: float = 1.0


@dataclass(frozen=True)
class CompiledDoor:
    eid: int
    room_idx: int
    room_id: str
    pos: tuple[int, int]
    event: str
    door_id: str
    key_item_id: int
    key_cost: int
    cost_item: bool
    classification: Optional[DoorClassification]
    is_pure_ability_door: bool
    ability_door_bit: int
    is_progression_door: bool = False
    is_key_pocket_door: bool = False
    is_symmetric_entry: bool = False


@dataclass(frozen=True)
class CompiledItem:
    eid: int
    room_idx: int
    room_id: str
    pos: tuple[int, int]
    event: str
    item_id: int
    count: int
    is_ability_seed: bool


@dataclass(frozen=True)
class CompiledConsumable:
    eid: int
    room_idx: int
    room_id: str
    pos: tuple[int, int]
    event: str
    ctype: str
    value: int


@dataclass
class CompiledCompNode:
    comp_idx: int
    room_idx: int
    adj_blockers: tuple[int, ...]
    free_events: tuple[int, ...]
    static_teleports: list[int] = field(default_factory=list)
    dynamic_teleports: list[tuple[int, int]] = field(default_factory=list)
    heuristic_value: float = 0.0


@dataclass
class CompiledBlockerTopo:
    beid: int
    room_idx: int
    adj_comps: tuple[int, ...]
    adj_blockers: tuple[int, ...]
    free_events: tuple[int, ...]
    static_teleports: list[int] = field(default_factory=list)
    dynamic_teleports: list[tuple[int, int]] = field(default_factory=list)


@dataclass(frozen=True)
class CompiledRoomInfo:
    room_idx: int
    room_id: str
    monster_eids: tuple[int, ...]
    gem_cons_eids: tuple[int, ...]
    allied_atk_bonus: float
    initial_remnant_kills: int
    has_crystal_res_monster: bool
    mob_mask: int = 0
    gem_mask: int = 0


@dataclass(frozen=True)
class Phase3BossRule:
    boss_eid: int
    mob_eids: tuple[int, ...]


class ChallengeMacroWorld:
    """Unified component-compressed Challenge Mode macro graph for Python & Rust."""

    def __init__(
        self,
        *,
        map_id: str,
        db: ScarletDatabase,
        raw_campaign: dict[str, Any],
        snapshot: LiveSaveSnapshot,
        initial_hero: HeroEffectiveStats,
        blood_pool_fill_ratio: float,
        start_room: str,
        start_pos: tuple[int, int],
        start_node: int,
        comps: list[CompiledCompNode],
        blocker_topo: list[CompiledBlockerTopo],
        rooms: list[CompiledRoomInfo],
        monsters: list[CompiledMonster],
        doors: list[CompiledDoor],
        non_blockers: list[CompiledItem | CompiledConsumable],
        required_boss_eids: tuple[int, ...],
        phase3_boss_rules: tuple[Phase3BossRule, ...],
        key_exchange_policy: MapKeyExchangePolicy,
        npc_nodes: tuple[int, ...],
        initial_soul_solvent: int,
        level_caps_dict: dict[str, Any],
    ) -> None:
        self.map_id = map_id
        self.db = db
        self.raw_campaign = raw_campaign
        self.snapshot = snapshot
        self.initial_hero = initial_hero
        self.has_blood_pool = int(snapshot.items.get("10", 0) or 0) > 0
        self.blood_pool_fill_ratio = blood_pool_fill_ratio
        self.start_room = start_room
        self.start_pos = start_pos
        self.start_node = start_node
        self.comps = comps
        self.blocker_topo = blocker_topo
        self.rooms = rooms
        self.monsters = monsters
        self.doors = doors
        self.non_blockers = non_blockers
        self.num_comps = len(comps)
        self.num_monsters = len(monsters)
        self.num_doors = len(doors)
        self.num_blockers = self.num_monsters + self.num_doors
        self.num_events = self.num_blockers + len(non_blockers)
        self.exp_monsters_total = sum(1 for m in monsters if m.is_exp_monster)
        self.seeds_total = sum(
            it.count for it in non_blockers if isinstance(it, CompiledItem) and it.is_ability_seed
        )
        self.required_boss_eids = required_boss_eids
        self.phase3_boss_rules = phase3_boss_rules
        self.key_exchange_policy = key_exchange_policy
        self.npc_nodes = npc_nodes
        self.npc_node_set = frozenset(npc_nodes)
        self.initial_soul_solvent = initial_soul_solvent
        self.level_caps_dict = level_caps_dict

        self.soul_water_spec: SoulWaterSpec = soul_water_capabilities(snapshot.items)
        self.door_by_id: dict[str, CompiledDoor] = {d.door_id: d for d in doors}
        self.pure_ability_doors: tuple[CompiledDoor, ...] = tuple(
            d for d in doors if d.is_pure_ability_door
        )
        self._phase3_mob_set: frozenset[int] = frozenset(
            mid for r in phase3_boss_rules for mid in r.mob_eids
        )

        non_hp_mp_free_mask = 0
        hp_free_mask = 0
        mp_free_mask = 0
        for nb in non_blockers:
            bit = 1 << nb.eid
            if isinstance(nb, CompiledItem):
                non_hp_mp_free_mask |= bit
            elif nb.ctype == "HP":
                hp_free_mask |= bit
            elif nb.ctype == "MP":
                mp_free_mask |= bit
            else:
                non_hp_mp_free_mask |= bit
        zero_door_mask = 0
        for d in doors:
            if d.key_item_id == 0:
                zero_door_mask |= 1 << d.eid
        self.non_hp_mp_free_mask: int = non_hp_mp_free_mask
        self.hp_free_mask: int = hp_free_mask
        self.mp_free_mask: int = mp_free_mask
        self.zero_door_mask: int = zero_door_mask

        self._frontier_cache: dict[
            int, tuple[tuple[int, ...], tuple[int, ...], tuple[int, ...], int, bool, bytes]
        ] = {}
        self._fmask_cache: dict[int, tuple[int, int]] = {}
        self._battle_cache: dict[tuple[Any, ...], Optional[int]] = {}
        self._rctx_cache: dict[tuple[int, int, int], "_PyRoomCtx"] = {}

    def can_open_door_with_bp_fast(
        self, key_item_id: int, door_count: int, blood_point: int
    ) -> tuple[bool, int]:
        if door_count <= 0 or blood_point <= 0:
            return False, 0
        sw = self.soul_water_spec
        if key_item_id == 1:
            unit_cost = sw.yellow_door_bp_cost
        elif key_item_id == 2:
            unit_cost = sw.blue_door_bp_cost
        else:
            return False, 0
        if unit_cost is None:
            return False, 0
        total_cost = unit_cost * int(door_count)
        if blood_point < total_cost:
            return False, 0
        return True, total_cost

    def frontier_masks(
        self,
        cleared_blockers: int,
        free_eids: tuple[int, ...],
        front_doors: tuple[int, ...],
    ) -> tuple[int, int]:
        cached = self._fmask_cache.get(cleared_blockers)
        if cached is not None:
            return cached
        fmask = 0
        for feid in free_eids:
            fmask |= 1 << feid
        dmask = 0
        for deid in front_doors:
            dmask |= 1 << deid
        if len(self._fmask_cache) > 15_000:
            self._fmask_cache.clear()
        res = (fmask, dmask)
        self._fmask_cache[cleared_blockers] = res
        return res

    def door_by_eid(self, eid: int) -> CompiledDoor:
        return self.doors[eid - self.num_monsters]

    def non_blocker_by_eid(self, eid: int) -> CompiledItem | CompiledConsumable:
        return self.non_blockers[eid - self.num_blockers]

    def _score_uncollected_events(
        self, eids: Sequence[int], done_mask: int
    ) -> tuple[float, bool]:
        hval = 0.0
        has_non_hp = False
        nb_arr = self.non_blockers
        nb_off = self.num_blockers
        for feid in eids:
            if done_mask & (1 << feid):
                continue
            nb = nb_arr[feid - nb_off]
            if isinstance(nb, CompiledItem):
                has_non_hp = True
                if nb.is_ability_seed:
                    hval += 65.0 * nb.count
                elif nb.item_id == 1:
                    hval += 14.0 * nb.count
                elif nb.item_id == 2:
                    hval += 30.0 * nb.count
                elif nb.item_id == 3:
                    hval += 48.0 * nb.count
                elif nb.item_id == 4:
                    hval += 40.0 * nb.count
                elif nb.item_id == 98:
                    hval += 55.0 * nb.count
            else:
                ct = nb.ctype
                if ct == "ATK":
                    has_non_hp = True
                    hval += 12.0 * nb.value
                elif ct == "DEF":
                    has_non_hp = True
                    hval += 10.0 * nb.value
                elif ct == "MDEF":
                    has_non_hp = True
                    hval += 3.5 * nb.value
                elif ct == "SPD":
                    has_non_hp = True
                    hval += 6.0 * nb.value
                elif ct == "ALL":
                    has_non_hp = True
                    hval += 30.0 * nb.value
                elif ct == "HPMAX":
                    has_non_hp = True
                    hval += 0.02 * nb.value
                elif ct == "HP":
                    hval += 0.008 * nb.value
                elif ct == "MP":
                    has_non_hp = True
                    hval += 5.0 * nb.value
                elif ct == "MPMAX":
                    has_non_hp = True
                    hval += 12.0 * nb.value
        return hval, has_non_hp

    def blocker_unlock_value(
        self,
        beid: int,
        cleared_mask: int,
        done_mask: int = 0,
        visited: Optional[bytes] = None,
    ) -> float:
        """Visited-aware 2-hop unlock value (ignores already-visited comps & collected events)."""
        if visited is None:
            _, _, _, _, _, visited = self.reachable_frontier_full(cleared_mask)
        bt = self.blocker_topo[beid]
        nc = self.num_comps
        val, _ = self._score_uncollected_events(bt.free_events, done_mask)
        for cid in bt.adj_comps:
            if visited[cid]:
                continue
            c = self.comps[cid]
            cv, _ = self._score_uncollected_events(c.free_events, done_mask)
            val += cv
            if any(not visited[d] for d in c.static_teleports) or any(
                (req == beid or (cleared_mask & (1 << req))) and not visited[d]
                for req, d in c.dynamic_teleports
            ):
                val += 90.0
            for nb in c.adj_blockers:
                if nb != beid and not (cleared_mask & (1 << nb)):
                    for cid2 in self.blocker_topo[nb].adj_comps:
                        if cid2 != cid and not visited[cid2]:
                            cv2, _ = self._score_uncollected_events(self.comps[cid2].free_events, done_mask)
                            val += cv2 * 0.28
                            if any(not visited[d] for d in self.comps[cid2].static_teleports):
                                val += 35.0
        for dst in bt.static_teleports:
            if not visited[dst]:
                if dst < nc:
                    cv, _ = self._score_uncollected_events(self.comps[dst].free_events, done_mask)
                    val += cv + 110.0
                else:
                    val += 110.0
        for req, dst in bt.dynamic_teleports:
            if (req == beid or (cleared_mask & (1 << req))) and not visited[dst]:
                val += 120.0
        for nb in bt.adj_blockers:
            if not (cleared_mask & (1 << nb)) and not visited[nc + nb]:
                val += 6.0
                for cid2 in self.blocker_topo[nb].adj_comps:
                    if not visited[cid2]:
                        cv2, _ = self._score_uncollected_events(self.comps[cid2].free_events, done_mask)
                        val += cv2 * 0.35
                        if any(not visited[d] for d in self.comps[cid2].static_teleports):
                            val += 60.0
        return val

    def blocker_unlocks_progress(
        self,
        beid: int,
        cleared_mask: int,
        done_mask: int,
        visited: bytes,
        front_monsters_set: frozenset[int],
        front_doors_set: frozenset[int],
    ) -> bool:
        if beid in self._phase3_mob_set:
            return True
        bt = self.blocker_topo[beid]
        _, self_non_hp = self._score_uncollected_events(bt.free_events, done_mask)
        if self_non_hp:
            return True
        if any(not visited[d] for d in bt.static_teleports):
            return True
        if any(
            (req == beid or (cleared_mask & (1 << req))) and not visited[d]
            for req, d in bt.dynamic_teleports
        ):
            return True
        for cid in bt.adj_comps:
            if visited[cid]:
                continue
            c = self.comps[cid]
            _, non_hp = self._score_uncollected_events(c.free_events, done_mask)
            if non_hp:
                return True
            if any(not visited[d] for d in c.static_teleports):
                return True
            if any(
                (req == beid or (cleared_mask & (1 << req))) and not visited[d]
                for req, d in c.dynamic_teleports
            ):
                return True
            for nb in c.adj_blockers:
                if (
                    nb != beid
                    and not (cleared_mask & (1 << nb))
                    and nb not in front_monsters_set
                    and nb not in front_doors_set
                ):
                    return True
        for nb in bt.adj_blockers:
            if (
                nb != beid
                and not (cleared_mask & (1 << nb))
                and nb not in front_monsters_set
                and nb not in front_doors_set
            ):
                return True
        return False

    def is_redundant_loop_door(
        self,
        deid: int,
        cleared_mask: int,
        done_mask: int,
        visited: bytes,
        front_monsters_set: frozenset[int],
        front_doors_set: frozenset[int],
    ) -> bool:
        d = self.door_by_eid(deid)
        if d.key_item_id not in (1, 2, 3, 4):
            return False
        bt = self.blocker_topo[deid]
        if any(not visited[cid] for cid in bt.adj_comps):
            return False
        if any(not (done_mask & (1 << fe)) for fe in bt.free_events):
            return False
        if any(not visited[dst] for dst in bt.static_teleports):
            return False
        if any(
            (req == deid or (cleared_mask & (1 << req))) and not visited[dst]
            for req, dst in bt.dynamic_teleports
        ):
            return False
        for nb in bt.adj_blockers:
            if (
                nb != deid
                and not (cleared_mask & (1 << nb))
                and nb not in front_monsters_set
                and nb not in front_doors_set
            ):
                return False
        return True

    def has_cheaper_symmetric_entry(
        self,
        deid: int,
        state: "_PyMacroState",
        visited: bytes,
        front_monsters_set: frozenset[int],
        front_doors_set: frozenset[int],
        *,
        enable_ability_door_pruning: bool = True,
    ) -> tuple[bool, bool]:
        d = self.door_by_eid(deid)
        if d.key_item_id not in (2, 3, 4):
            return False, False
        bt = self.blocker_topo[deid]
        if any(not visited[dst] for dst in bt.static_teleports):
            return False, False
        if any(
            (req == deid or (state.cleared_blockers & (1 << req))) and not visited[dst]
            for req, dst in bt.dynamic_teleports
        ):
            return False, False
        for nb in bt.adj_blockers:
            if (
                nb != deid
                and not (state.cleared_blockers & (1 << nb))
                and nb not in front_monsters_set
                and nb not in front_doors_set
            ):
                return False, False
        unvis_cnt = 0
        all_openable = True
        for cid in bt.adj_comps:
            if visited[cid]:
                continue
            unvis_cnt += 1
            c = self.comps[cid]
            found_cheaper = False
            found_openable = False
            for nb in c.adj_blockers:
                if nb == deid or nb < self.num_monsters or nb not in front_doors_set:
                    continue
                d2 = self.door_by_eid(nb)
                if (
                    enable_ability_door_pruning
                    and d2.is_pure_ability_door
                    and state.ability_tracker.is_pruned(d2.door_id)
                ):
                    continue
                if d2.key_item_id < d.key_item_id or (
                    d2.key_item_id == d.key_item_id and d2.key_cost < d.key_cost
                ):
                    found_cheaper = True
                    slot2 = d2.key_item_id - 1
                    open_now = (
                        d2.key_item_id == 0
                        or (0 <= slot2 < 4 and state.keys[slot2] >= d2.key_cost)
                        or self.can_open_door_with_bp_fast(
                            d2.key_item_id, d2.key_cost, state.hero.blood_point
                        )[0]
                    )
                    if open_now:
                        found_openable = True
                        break
            if not found_cheaper:
                return False, False
            if not found_openable:
                all_openable = False
        if unvis_cnt == 0:
            return False, False
        return True, all_openable

    def reachable_frontier(
        self, cleared_blockers: int
    ) -> tuple[tuple[int, ...], tuple[int, ...], tuple[int, ...], int, bool]:
        """Return `(free_eids, front_monsters, front_doors, rooms_reached, npc_reachable)`."""
        fe, fm, fd, rr, npc, _ = self.reachable_frontier_full(cleared_blockers)
        return fe, fm, fd, rr, npc

    def reachable_frontier_full(
        self, cleared_blockers: int
    ) -> tuple[tuple[int, ...], tuple[int, ...], tuple[int, ...], int, bool, bytes]:
        """Return `(free_eids, front_monsters, front_doors, rooms_reached, npc_reachable, visited_bytes)`."""
        cached = self._frontier_cache.get(cleared_blockers)
        if cached is not None:
            return cached

        total_nodes = self.num_comps + self.num_blockers
        if total_nodes == 0 or self.start_node >= total_nodes:
            res = ((), (), (), 0, False, bytes(total_nodes))
            self._frontier_cache[cleared_blockers] = res
            return res

        visited = bytearray(total_nodes)
        visited[self.start_node] = 1
        q: deque[int] = deque([self.start_node])

        free_seen: set[int] = set()
        free_list: list[int] = []
        front_m: set[int] = set()
        front_d: set[int] = set()
        rooms_seen: set[int] = set()
        nc = self.num_comps
        nm = self.num_monsters
        comps = self.comps
        btopo = self.blocker_topo

        while q:
            node = q.popleft()
            if node < nc:
                c = comps[node]
                rooms_seen.add(c.room_idx)
                for fe in c.free_events:
                    if fe not in free_seen:
                        free_seen.add(fe)
                        free_list.append(fe)
                for beid in c.adj_blockers:
                    if cleared_blockers & (1 << beid):
                        bnode = nc + beid
                        if not visited[bnode]:
                            visited[bnode] = 1
                            q.append(bnode)
                    elif beid < nm:
                        front_m.add(beid)
                    else:
                        front_d.add(beid)
                for dst in c.static_teleports:
                    if dst < total_nodes and not visited[dst]:
                        visited[dst] = 1
                        q.append(dst)
                for req_beid, dst in c.dynamic_teleports:
                    if (cleared_blockers & (1 << req_beid)) and dst < total_nodes and not visited[dst]:
                        visited[dst] = 1
                        q.append(dst)
            else:
                beid = node - nc
                bt = btopo[beid]
                rooms_seen.add(bt.room_idx)
                for fe in bt.free_events:
                    if fe not in free_seen:
                        free_seen.add(fe)
                        free_list.append(fe)
                for cid in bt.adj_comps:
                    if not visited[cid]:
                        visited[cid] = 1
                        q.append(cid)
                for nb in bt.adj_blockers:
                    if cleared_blockers & (1 << nb):
                        bnode = nc + nb
                        if not visited[bnode]:
                            visited[bnode] = 1
                            q.append(bnode)
                    elif nb < nm:
                        front_m.add(nb)
                    else:
                        front_d.add(nb)
                for dst in bt.static_teleports:
                    if dst < total_nodes and not visited[dst]:
                        visited[dst] = 1
                        q.append(dst)
                for req_beid, dst in bt.dynamic_teleports:
                    if (cleared_blockers & (1 << req_beid)) and dst < total_nodes and not visited[dst]:
                        visited[dst] = 1
                        q.append(dst)

        npc_ok = (
            self.key_exchange_policy.allows_arbitrary_exchange
            and any(n < total_nodes and visited[n] for n in self.npc_nodes)
        )
        res = (
            tuple(free_list),
            tuple(sorted(front_m)),
            tuple(sorted(front_d)),
            len(rooms_seen),
            npc_ok,
            bytes(visited),
        )
        if len(self._frontier_cache) > 15_000:
            self._frontier_cache.clear()
            self._fmask_cache.clear()
        self._frontier_cache[cleared_blockers] = res
        return res

    def to_rust_problem_dict(
        self,
        *,
        beam_width: int = 256,
        max_steps: int = 1200,
        time_budget_s: float = 10.0,
        use_pareto: bool = True,
        enable_q_skill: bool = True,
        enable_ability_door_pruning: bool = True,
        blood_pool_fill_ratio: Optional[float] = None,
    ) -> dict[str, Any]:
        """Serialize this exact compiled world for `rust_solve_challenge_macro`."""
        h = self.initial_hero
        sw = soul_water_capabilities(self.snapshot.items)
        ratio = _validate_blood_pool_fill_ratio(
            blood_pool_fill_ratio, self.blood_pool_fill_ratio
        )
        _, budget_ms = _normalize_time_budget_s(time_budget_s)
        return {
            "map_id": self.map_id,
            "start_node": self.start_node,
            "exp_monsters_total": self.exp_monsters_total,
            "seeds_total": self.seeds_total,
            "required_boss_eids": list(self.required_boss_eids),
            "config": {
                "beam_width": int(beam_width),
                "max_steps": int(max_steps),
                "time_budget_ms": budget_ms,
                "use_pareto": bool(use_pareto),
                "blood_pool_fill_ratio": ratio,
                "enable_q_skill": bool(enable_q_skill),
                "enable_ability_door_pruning": bool(enable_ability_door_pruning),
                "max_branch_battles": 10,
                "max_branch_doors": 12,
            },
            "initial_hero": {
                "level": h.level,
                "hp": h.hp,
                "max_hp": h.max_hp,
                "hp_pool": h.hp_pool,
                "has_blood_pool": self.has_blood_pool,
                "mp": h.mp,
                "max_mp": h.max_mp,
                "blood_point": h.blood_point,
                "soul_water_level": sw.level,
                "soul_solvent_count": self.initial_soul_solvent,
                "mana_core_refills": h.mana_core_refills,
                "hp_get_mult": h.hp_get_mult,
                "atk": h.atk,
                "def": h.defense,
                "mdef": h.mdef,
                "spd": h.spd,
                "base_atk": h.base_atk,
                "base_def": h.base_def,
                "base_mdef": h.base_mdef,
                "base_spd": h.base_spd,
                "base_max_hp": h.base_max_hp,
                "keys": [
                    int(self.snapshot.keys.get("yellow", 0)),
                    int(self.snapshot.keys.get("blue", 0)),
                    int(self.snapshot.keys.get("red", 0)),
                    int(self.snapshot.keys.get("green", 0)),
                ],
                "gold": h.gold,
                "exp": h.exp,
                "has_blood_slash": h.has_blood_slash,
                "enemy_atk_debuff_ratio": h.enemy_atk_debuff_ratio,
                "is_fuchou_branch": "复仇" in h.active_branches or self.map_id == "C2_Temple",
                "level_caps": self.level_caps_dict,
                "combat_mods": {
                    "atk": h.atk,
                    "def": h.defense,
                    "mdef": h.mdef,
                    "spd": h.spd,
                    "phys_res": h.phys_res,
                    "mag_res": h.mag_res,
                    "phys_dmg_mult": h.phys_dmg_mult,
                    "mag_dmg_mult": h.mag_dmg_mult,
                    "shield_effect_mult": h.shield_effect_mult,
                    "lifesteal": h.lifesteal,
                    "preemptive_hits": h.preemptive_hits,
                    "immune_normal_hits": h.immune_normal_hits,
                    "reflect_def_true_ratio": h.reflect_def_true_ratio,
                    "atk_mag_bonus_ratio": h.atk_mag_bonus_ratio,
                    "extra_attack_dmg_mult": h.extra_attack_dmg_mult,
                    "phys_pen": h.phys_pen,
                    "mag_pen": h.mag_pen,
                    "def_ignore_ratio": h.def_ignore_ratio,
                    "poison_stacks": h.poison_stacks,
                    "allied_atk_bonus": 0.0,
                    "has_mastered_awakening": h.has_mastered_awakening,
                    "skill_dmg_mult": h.skill_dmg_mult,
                    "skill_heal_mult": h.skill_heal_mult,
                    "weiya_hp_threshold": h.weiya_hp_threshold,
                },
            },
            "key_exchange_policy": {
                "allows_arbitrary_exchange": self.key_exchange_policy.allows_arbitrary_exchange,
                "npc_nodes": list(self.npc_nodes),
                "rules": [
                    {
                        "give_key_id": r.give_key_id,
                        "give_count": r.give_count,
                        "recv_key_id": r.recv_key_id or 0,
                        "recv_count": r.recv_count,
                        "recv_gold": r.recv_gold,
                        "repeatable": r.repeatable,
                    }
                    for r in self.key_exchange_policy.rules
                ],
            },
            "comps": [
                {
                    "room_idx": c.room_idx,
                    "adj_blockers": list(c.adj_blockers),
                    "free_events": list(c.free_events),
                    "static_teleports": list(c.static_teleports),
                    "dynamic_teleports": [[req, dst] for req, dst in c.dynamic_teleports],
                    "heuristic_value": c.heuristic_value,
                }
                for c in self.comps
            ],
            "blocker_topo": [
                {
                    "room_idx": bt.room_idx,
                    "adj_comps": list(bt.adj_comps),
                    "adj_blockers": list(bt.adj_blockers),
                    "free_events": list(bt.free_events),
                    "static_teleports": list(bt.static_teleports),
                    "dynamic_teleports": [[req, dst] for req, dst in bt.dynamic_teleports],
                }
                for bt in self.blocker_topo
            ],
            "rooms": [
                {
                    "room_idx": r.room_idx,
                    "room_id": r.room_id,
                    "monster_eids": list(r.monster_eids),
                    "gem_cons_eids": list(r.gem_cons_eids),
                    "allied_atk_bonus": r.allied_atk_bonus,
                    "initial_remnant_kills": r.initial_remnant_kills,
                    "has_crystal_res_monster": r.has_crystal_res_monster,
                }
                for r in self.rooms
            ],
            "monsters": [
                {
                    "eid": m.eid,
                    "room_idx": m.room_idx,
                    "pos": [m.pos[0], m.pos[1]],
                    "name": m.name,
                    "hp": int(m.enemy_dict["hp"]),
                    "atk": int(m.enemy_dict["attack"]),
                    "def": int(m.enemy_dict["defense"]),
                    "spd": int(m.enemy_dict["speed"]),
                    "mp": int(m.enemy_dict.get("mp", 0)),
                    "phys_res": m.phys_res,
                    "mag_res": m.mag_res,
                    "exp": m.exp,
                    "gold": m.gold,
                    "is_exp_monster": m.is_exp_monster,
                    "is_boss": m.is_boss,
                    "is_remnant": m.is_remnant,
                    "is_ice": m.is_ice,
                    "is_construct": m.is_construct,
                    "is_water": m.is_water,
                    "is_commander": m.is_commander,
                    "aura_key_id": m.aura_key_id,
                    "aura_max_hp_bonus": m.aura_max_hp_bonus,
                    "aura_atk_bonus": m.aura_atk_bonus,
                    "traits": list(m.enemy_dict.get("traits") or ()),
                    "skills": {str(k): str(v) for k, v in (m.enemy_dict.get("skills") or {}).items()},
                }
                for m in self.monsters
            ],
            "doors": [
                {
                    "eid": d.eid,
                    "room_idx": d.room_idx,
                    "pos": [d.pos[0], d.pos[1]],
                    "door_id": d.door_id,
                    "key_item_id": d.key_item_id,
                    "key_cost": d.key_cost,
                    "cost_item": d.cost_item,
                    "is_pure_ability_door": d.is_pure_ability_door,
                    "ability_door_bit": d.ability_door_bit,
                    "is_progression_door": d.is_progression_door,
                    "is_key_pocket_door": d.is_key_pocket_door,
                    "is_symmetric_entry": d.is_symmetric_entry,
                }
                for d in self.doors
            ],
            "non_blockers": [
                (
                    {
                        "kind": "item",
                        "eid": nb.eid,
                        "room_idx": nb.room_idx,
                        "pos": [nb.pos[0], nb.pos[1]],
                        "item_id": nb.item_id,
                        "count": nb.count,
                        "is_ability_seed": nb.is_ability_seed,
                    }
                    if isinstance(nb, CompiledItem)
                    else {
                        "kind": "consumable",
                        "eid": nb.eid,
                        "room_idx": nb.room_idx,
                        "pos": [nb.pos[0], nb.pos[1]],
                        "ctype": nb.ctype,
                        "value": nb.value,
                    }
                )
                for nb in self.non_blockers
            ],
            "phase3_boss_rules": [
                {"boss_eid": r.boss_eid, "mob_eids": list(r.mob_eids)}
                for r in self.phase3_boss_rules
            ],
        }


def _nearest_walkable_cell(
    pos: tuple[int, int],
    w: int,
    h: int,
    blocked_static: set[tuple[int, int]],
    occupied: set[tuple[int, int]],
) -> tuple[int, int]:
    tx = max(0, min(w - 1, pos[0]))
    ty = max(0, min(h - 1, pos[1]))
    if (tx, ty) not in blocked_static and (tx, ty) not in occupied:
        return (tx, ty)
    best: Optional[tuple[int, tuple[int, int]]] = None
    for y in range(h):
        for x in range(w):
            p = (x, y)
            if p in blocked_static or p in occupied:
                continue
            d = abs(x - tx) + abs(y - ty)
            if best is None or d < best[0]:
                best = (d, p)
    return best[1] if best is not None else (tx, ty)


def _validate_blood_pool_fill_ratio(
    blood_pool_fill_ratio: Optional[float], default: float
) -> float:
    """Validate optional `blood_pool_fill_ratio`, rejecting booleans and non-finite floats."""
    if blood_pool_fill_ratio is None:
        return default
    if isinstance(blood_pool_fill_ratio, bool) or not isinstance(
        blood_pool_fill_ratio, (int, float)
    ):
        raise ValueError(
            f"blood_pool_fill_ratio must be a finite float, got {blood_pool_fill_ratio!r}"
        )
    val = float(blood_pool_fill_ratio)
    if not math.isfinite(val):
        raise ValueError(
            f"blood_pool_fill_ratio must be finite (not NaN/Inf), got {blood_pool_fill_ratio!r}"
        )
    return val


def _normalize_time_budget_s(time_budget_s: float) -> tuple[float, int]:
    """Validate `time_budget_s` and return `(python_seconds, rust_budget_ms)`.

    - Rejects `bool` and `NaN` with `ValueError`.
    - Maps `+inf` and `<= 0` to unlimited (`rust_budget_ms = 0`).
    - Rounds any finite positive budget UP to `[1, 2_147_483_647]` ms so sub-ms budgets
      never silently become `0` (infinite) in Rust.
    """
    if isinstance(time_budget_s, bool) or not isinstance(time_budget_s, (int, float)):
        raise ValueError(f"time_budget_s must be a number, got {time_budget_s!r}")
    tb = float(time_budget_s)
    if math.isnan(tb):
        raise ValueError("time_budget_s must not be NaN")
    if math.isinf(tb):
        return (float("inf") if tb > 0 else 0.0, 0)
    if tb <= 0.0:
        return (0.0, 0)
    if tb >= 2_147_483.647:
        return (tb, 2_147_483_647)
    budget_ms = max(1, min(2_147_483_647, int(math.ceil(tb * 1000.0))))
    return (tb, budget_ms)


def compile_challenge_world(
    map_id: str,
    *,
    db: Optional[ScarletDatabase] = None,
    blood_pool_fill_ratio: Optional[float] = None,
    use_cache: bool = True,
) -> ChallengeMacroWorld:
    """Compile a Challenge Mode campaign (`C1_Relic`..`C6_Juggernaut`) into a unified macro world."""
    canon_id = canonical_challenge_map_id(map_id)
    default_ratio = 0.49 if canon_id == "C2_Temple" else 1.0
    eff_ratio = _validate_blood_pool_fill_ratio(blood_pool_fill_ratio, default_ratio)

    cache_key = (canon_id, round(eff_ratio, 4))
    if use_cache and db is None and cache_key in _WORLD_CACHE:
        return _WORLD_CACHE[cache_key]

    database = db if db is not None else ScarletDatabase(_default_datasets_root())
    camp_path = _default_datasets_root() / "levels" / "challenge" / f"{canon_id}.json"
    raw = json.loads(camp_path.read_text(encoding="utf-8"))

    raw_init = raw.get("initial_state") or {}
    snapshot = _normalize_initial_state(raw_init)
    initial_hero = compute_hero_effective_stats(snapshot, database)
    start_room = snapshot.room_id
    start_pos = snapshot.pos
    initial_soul_solvent = int(snapshot.items.get("98", 0))

    # Build level caps dict (including equip_flat / equip_pct for exact Rust seed parity)
    lv_entry = get_level_entry(initial_hero.level, database) or {}
    level_caps_dict = {
        "atkmax": int(lv_entry.get("atkmax", 0) or 0),
        "defmax": int(lv_entry.get("defmax", 0) or 0),
        "mdefmax": int(lv_entry.get("mdefmax", 0) or 0),
        "spdmax": int(lv_entry.get("spdmax", 0) or 0),
        "maxhpmax": int(lv_entry.get("maxhpmax", 0) or 0),
        "equip_flat": [
            int(initial_hero.equip_bonus.get("atk", 0)),
            int(initial_hero.equip_bonus.get("def", 0)),
            int(initial_hero.equip_bonus.get("mdef", 0)),
            int(initial_hero.equip_bonus.get("spd", 0)),
            int(initial_hero.equip_bonus.get("max_hp", 0)),
        ],
        "equip_pct": [
            float(initial_hero.equip_pct.get("atk_pct", 0.0)),
            float(initial_hero.equip_pct.get("def_pct", 0.0)),
            float(initial_hero.equip_pct.get("mdef_pct", 0.0)),
            float(initial_hero.equip_pct.get("spd_pct", 0.0)),
            float(initial_hero.equip_pct.get("max_hp_pct", 0.0)),
        ],
    }

    enemies_codex = database.get_codex("enemies").get("entries", {})
    items_codex = database.get_codex("items").get("entries", {})
    excluded = _EXCLUDED_ROOMS_BY_MAP.get(canon_id, set())

    raw_rooms: dict[str, dict[str, Any]] = {}
    for rid, rd in sorted((raw.get("rooms") or {}).items()):
        if rid in excluded or rid.startswith(_EXCLUDED_ROOM_PREFIXES):
            continue
        raw_rooms[rid] = rd

    room_ids = sorted(raw_rooms.keys())
    room_idx_by_id = {rid: idx for idx, rid in enumerate(room_ids)}

    # Collect static teleports + verified scripted/dynamic room transitions
    incoming_tp_pos: dict[str, list[tuple[int, int]]] = {}
    static_tp_edges: dict[str, list[tuple[tuple[int, int], str, tuple[int, int]]]] = {
        rid: [] for rid in room_ids
    }
    for rid, rd in raw_rooms.items():
        for tp in rd.get("teleports") or ():
            if tp.get("easy_only"):
                continue
            sp = _ev_pos(tp)
            tmap = str(tp.get("target_map") or "")
            tpos = tp.get("target_pos")
            if sp is None or tmap not in raw_rooms or not isinstance(tpos, (list, tuple)) or len(tpos) < 2:
                continue
            dp = (int(tpos[0]), int(tpos[1]))
            # Gate boss phase stairs dynamically rather than unconditionally
            if canon_id == "C1_Relic" and (rid, tmap) in (
                ("Relic_Boss_01", "Relic_Boss_02"),
                ("Relic_Boss_02", "Relic_Boss_03"),
            ):
                incoming_tp_pos.setdefault(tmap, []).append(dp)
                continue
            if canon_id == "C2_Temple" and (rid, tmap) in (
                ("Temple_Boss_01", "Temple_Boss_02"),
                ("Temple_Boss_02", "Temple_Boss_03"),
            ):
                incoming_tp_pos.setdefault(tmap, []).append(dp)
                continue
            if canon_id == "C3_AlchemistTower" and (rid, tmap) in (
                ("AlchemistTower-C02", "AlchemistTower-C03"),
                ("AlchemistTower-C03", "AlchemistTower-C04"),
            ):
                incoming_tp_pos.setdefault(tmap, []).append(dp)
                continue
            if canon_id == "C4_Clocktower" and (rid, tmap) == ("Clocktower-b1", "Clocktower-b2"):
                incoming_tp_pos.setdefault(tmap, []).append(dp)
                continue
            static_tp_edges[rid].append((sp, tmap, dp))
            incoming_tp_pos.setdefault(tmap, []).append(dp)

    # Inject verified missing static scripted warps
    extra_static_warps: list[tuple[str, tuple[int, int], str, tuple[int, int], bool]] = []
    if canon_id == "C2_Temple":
        extra_static_warps.append(("Temple_outside", (17, 19), "Temple_outside", (17, 7), True))
        extra_static_warps.append(("Temple_outside", (17, 7), "Temple_00", (12, 14), True))
        extra_static_warps.append(("Temple_outside", (17, 7), "Temple_outside", (16, 9), True))
        extra_static_warps.append(("Temple_07", (12, 0), "Temple_sacrifice", (12, 14), True))
    elif canon_id == "C3_AlchemistTower":
        extra_static_warps.append(("AlchemistTower-B01-1", (12, 7), "AlchemistTower-C02", (12, 13), True))
    elif canon_id == "C4_Clocktower":
        extra_static_warps.append(("Clocktower-00", (12, 7), "Clocktower-01", (12, 14), True))
        extra_static_warps.append(("Clocktower-23", (12, 8), "Clocktower-b1", (12, 14), True))
    elif canon_id == "C6_Juggernaut":
        extra_static_warps.append(("Juggernaut-00", (20, 13), "Juggernaut-00", (8, 30), True))
        extra_static_warps.append(("Juggernaut-00", (20, 13), "Juggernaut-00", (32, 30), True))

    for sr, sp, dr, dp, bidir in extra_static_warps:
        if sr in raw_rooms and dr in raw_rooms:
            static_tp_edges[sr].append((sp, dr, dp))
            incoming_tp_pos.setdefault(dr, []).append(dp)
            if bidir:
                static_tp_edges[dr].append((dp, sr, sp))
                incoming_tp_pos.setdefault(sr, []).append(sp)

    # Prepare dynamic warp targets so their arrival tiles are carved out as walkable
    dynamic_warp_specs: list[tuple[str, tuple[int, int], str, tuple[int, int], str, str]] = []
    # Tuple: (src_room, src_pos, dst_room, dst_pos, gate_room, gate_name_substr)
    if canon_id == "C1_Relic":
        dynamic_warp_specs.extend([
            ("Relic_21", (12, 10), "Relic_Boss_01", (12, 13), "Relic_21", "神落戍卫"),
            ("Relic_Boss_01", (12, 0), "Relic_Boss_02", (17, 25), "Relic_Boss_01", "苏尔特之影"),
            ("Relic_Boss_02", (17, 0), "Relic_Boss_03", (15, 20), "Relic_Boss_02", "苏尔特之影"),
        ])
    elif canon_id == "C2_Temple":
        dynamic_warp_specs.extend([
            ("Temple_16", (12, 8), "Temple_Boss_01", (12, 14), "Temple_16", "觉醒者"),
            ("Temple_Boss_01", (12, 0), "Temple_Boss_02", (17, 24), "Temple_Boss_01", "凡性之焰"),
            ("Temple_Boss_02", (17, 0), "Temple_Boss_03", (12, 14), "Temple_Boss_02", "凡性之焰"),
        ])
    elif canon_id == "C3_AlchemistTower":
        dynamic_warp_specs.extend([
            ("AlchemistTower-C02", (12, 0), "AlchemistTower-C03", (17, 26), "AlchemistTower-C02", "欲狂炼生者"),
            ("AlchemistTower-C03", (17, 0), "AlchemistTower-C04", (12, 14), "AlchemistTower-C03", "欲狂炼生者"),
        ])
    elif canon_id == "C4_Clocktower":
        dynamic_warp_specs.extend([
            ("Clocktower-b1", (12, 0), "Clocktower-b2", (17, 24), "Clocktower-b1", "奥尔弗斯之心"),
        ])

    for sr, sp, dr, dp, _, _ in dynamic_warp_specs:
        if sr in raw_rooms and dr in raw_rooms:
            incoming_tp_pos.setdefault(sr, []).append(sp)
            incoming_tp_pos.setdefault(dr, []).append(dp)

    # Pass 1: Extract all hostile monsters (packed eids 0..num_monsters-1) and doors (deduplicated)
    aura_key_map: dict[str, int] = {}
    monsters_list: list[CompiledMonster] = []
    doors_raw_records: list[tuple[int, str, tuple[int, int], dict[str, Any]]] = []
    room_allied_bonus: dict[str, float] = {}
    room_blocked_static: dict[str, set[tuple[int, int]]] = {}
    room_monster_pos_eid: dict[str, dict[tuple[int, int], int]] = {}
    room_monster_eids: dict[str, list[int]] = {rid: [] for rid in room_ids}

    for rid in room_ids:
        ridx = room_idx_by_id[rid]
        rd = raw_rooms[rid]
        w = int(rd.get("width", 25))
        h = int(rd.get("height", 15))
        blocked_static: set[tuple[int, int]] = set()
        for layer in ("wall_cells", "water_cells"):
            for cell in rd.get(layer, ()):
                blocked_static.add((int(cell[0]), int(cell[1])))
        # Block damaging TrapEvent.gd lava/spike tiles by default (matching cradle_full_solver.py:257-262)
        for tr in rd.get("traps_gears") or ():
            if tr.get("easy_only"):
                continue
            if tr.get("script") == "TrapEvent.gd":
                t_val = int((tr.get("props") or {}).get("value", 0) or 0)
                if t_val > 0:
                    tp = _ev_pos(tr)
                    if tp is not None:
                        blocked_static.add(tp)
        for sp, _, _ in static_tp_edges.get(rid, ()):
            blocked_static.discard(sp)
        for dp in incoming_tp_pos.get(rid, ()):
            blocked_static.discard(dp)
        if rid == start_room:
            blocked_static.discard(start_pos)
        room_blocked_static[rid] = blocked_static

        allied_bonus = 0.0
        seen_m_keys: set[tuple[str, tuple[int, int]]] = set()
        m_pos_map: dict[tuple[int, int], int] = {}

        for m in rd.get("monsters") or ():
            if m.get("easy_only"):
                continue
            pos = _ev_pos(m)
            if pos is None:
                continue
            skills = m.get("skills") or {}
            if is_allied_unit(skills):
                if isinstance(skills, Mapping) and "军团协同" in skills:
                    allied_bonus += _parse_percent_ratio(skills["军团协同"], 10.0)
                if not (rid == start_room and pos == start_pos):
                    blocked_static.add(pos)
                continue

            ev_name = str(m.get("event") or "")
            # Clamp OOB staging monsters (C2 Temple_06/13, C5 Trials5-18) into walkable cells
            if not (0 <= pos[0] < w and 0 <= pos[1] < h):
                pos = _nearest_walkable_cell(pos, w, h, blocked_static, set(m_pos_map.keys()))

            dedup_key = (ev_name, pos)
            if dedup_key in seen_m_keys or pos in m_pos_map:
                continue
            seen_m_keys.add(dedup_key)

            enemy_dict, _, _ = _monster_to_enemy_dict(m)
            traits_set = set(enemy_dict["traits"])
            name = str(m.get("name") or "")
            aura_key = str(name or m.get("enemy_id") or "")
            if aura_key not in aura_key_map:
                aura_key_map[aura_key] = len(aura_key_map) + 1
            aura_hp = _parse_percent_ratio(skills["不屈号令"], 50.0) if isinstance(skills, Mapping) and "不屈号令" in skills else 0.0
            aura_atk = _parse_percent_ratio(skills["愤怒之火"], 15.0) if isinstance(skills, Mapping) and "愤怒之火" in skills else 0.0
            exp_val = int(m.get("exp", 0) or 0)
            is_boss = bool(m.get("is_boss")) or any(kw in name for kw in _BOSS_KEYWORDS)

            eid = len(monsters_list)
            base_max_hp = int(enemy_dict["hp"])
            e_def_q = int(enemy_dict.get("def", 0))
            q_shield_block_sub = 0.0
            if "盾牌格挡" in traits_set:
                sb_flat = float(_enemy_param(enemy_dict, "shield_block_flat", 3.0))
                sb_def_ratio = float(_enemy_param(enemy_dict, "shield_block_def_ratio", 0.25))
                q_shield_block_sub = sb_flat + e_def_q * sb_def_ratio
            q_holy_shield_sub = 0.0
            if "圣盾格挡" in traits_set:
                ed_skills = enemy_dict.get("skills") or {}
                hb_parts = _split_raw_skill_parts(ed_skills.get("圣盾格挡"))
                hb_flat = _skill_part_float(hb_parts, 0, 20.0)
                hb_def_ratio = _skill_part_percent(hb_parts, 1, 10.0)
                q_holy_shield_sub = hb_flat + e_def_q * hb_def_ratio
            q_kuxiu_mult = (
                1.0 + float(_enemy_param(enemy_dict, "kuxiu_ratio", 0.25))
                if "枯朽腐骨" in traits_set
                else 1.0
            )
            monsters_list.append(
                CompiledMonster(
                    eid=eid,
                    room_idx=ridx,
                    room_id=rid,
                    pos=pos,
                    event=ev_name,
                    name=name,
                    raw=m,
                    enemy_dict=enemy_dict,
                    phys_res=_parse_percent_ratio(m.get("phys_res", 0.0), 0.0),
                    mag_res=_parse_percent_ratio(m.get("mag_res", 0.0), 0.0),
                    exp=exp_val,
                    gold=int(m.get("gold", 0) or 0),
                    is_exp_monster=exp_val > 0,
                    is_boss=is_boss,
                    is_remnant=is_remnant_enemy(m, enemies_codex),
                    is_ice=is_ice_element_enemy(m, enemies_codex),
                    is_construct=is_construct_enemy(m, enemies_codex),
                    is_water=is_water_element_enemy(m, enemies_codex),
                    is_commander=is_commander_enemy(m, enemies_codex),
                    aura_key=aura_key,
                    aura_key_id=aura_key_map[aura_key],
                    aura_max_hp_bonus=aura_hp,
                    aura_atk_bonus=aura_atk,
                    has_ether_drain="以太涸绝阵" in traits_set,
                    has_mediocrity_evil="凡庸之恶" in traits_set,
                    has_corrupt_heart="残躯腐心" in traits_set,
                    has_immune_map_dmg="命落终影" in traits_set,
                    has_undying="不灭之躯" in traits_set,
                    has_crystal_res="晶体共鸣" in traits_set,
                    is_unbeatable_melee="长河虚像" in traits_set,
                    has_bone_harvest="敲骨吸髓" in traits_set,
                    is_allied=False,
                    base_max_hp=base_max_hp,
                    q_immune=("命落终影" in traits_set or "不灭之躯" in traits_set),
                    q_shield_block_sub=q_shield_block_sub,
                    q_holy_shield_sub=q_holy_shield_sub,
                    q_kuxiu_mult=q_kuxiu_mult,
                )
            )
            m_pos_map[pos] = eid
            room_monster_eids[rid].append(eid)

        room_allied_bonus[rid] = allied_bonus
        room_monster_pos_eid[rid] = m_pos_map

        # Deduplicate doors per room by position (and skip cells occupied by monsters)
        seen_d_pos: set[tuple[int, int]] = set()
        for d in rd.get("doors") or ():
            if d.get("easy_only"):
                continue
            pos = _ev_pos(d)
            if pos is None or pos in m_pos_map or pos in seen_d_pos:
                continue
            seen_d_pos.add(pos)
            doors_raw_records.append((ridx, rid, pos, d))

    # Pass 2: Compile doors (`eids = num_monsters .. num_blockers-1`) with `classify_door`
    num_monsters = len(monsters_list)
    doors_list: list[CompiledDoor] = []
    room_door_pos_eid: dict[str, dict[tuple[int, int], int]] = {rid: {} for rid in room_ids}
    room_dctx_cache: dict[str, DoorRoomContext] = {}
    next_ability_bit = 0

    for ridx, rid, pos, d in doors_raw_records:
        eid = num_monsters + len(doors_list)
        key_item_id = int(d.get("check_item_id", 0) or 0)
        key_cost = int(d.get("check_item_value", 0) or 0) if key_item_id > 0 else 0
        cost_item = bool(d.get("cost_item", True)) if key_item_id > 0 else False
        did = canonical_door_id(rid, d)

        cls: Optional[DoorClassification] = None
        is_pure_abil = False
        abil_bit = -1
        is_prog = False
        is_kp = False
        is_sym = False
        if key_item_id in (1, 2, 3, 4):
            dctx = room_dctx_cache.get(rid)
            if dctx is None:
                entries: list[tuple[int, int]] = []
                if rid == start_room:
                    entries.append(start_pos)
                entries.extend(incoming_tp_pos.get(rid, ()))
                dctx = DoorRoomContext(
                    room_id=rid,
                    static_room=raw_rooms[rid],
                    entry_positions=tuple(dict.fromkeys(entries)),
                    enemies_codex=enemies_codex,
                    items_codex=items_codex,
                    difficulty=1,
                )
                room_dctx_cache[rid] = dctx
            cls = classify_door(did, dctx)
            is_prog = bool(
                cls.guards_progression
                or cls.guards_portal
                or cls.guards_seed
                or cls.guards_boss
                or cls.kind == "mandatory_progression"
            )
            is_kp = cls.kind == "key_exchange_pocket"
            is_sym = cls.kind == "symmetric_entry"
            if AbilityDoorDominanceTracker.is_prunable_classification(cls):
                is_pure_abil = True
                abil_bit = next_ability_bit
                next_ability_bit += 1

        doors_list.append(
            CompiledDoor(
                eid=eid,
                room_idx=ridx,
                room_id=rid,
                pos=pos,
                event=str(d.get("event") or ""),
                door_id=did,
                key_item_id=key_item_id,
                key_cost=key_cost,
                cost_item=cost_item,
                classification=cls,
                is_pure_ability_door=is_pure_abil,
                ability_door_bit=abil_bit,
                is_progression_door=is_prog,
                is_key_pocket_door=is_kp,
                is_symmetric_entry=is_sym,
            )
        )
        room_door_pos_eid[rid][pos] = eid

    num_doors = len(doors_list)
    num_blockers = num_monsters + num_doors

    # Pass 3: Partition each room into connected walkable floor components & compile non-blockers
    comps: list[CompiledCompNode] = []
    blocker_adj_comps: list[set[int]] = [set() for _ in range(num_blockers)]
    blocker_adj_blockers: list[set[int]] = [set() for _ in range(num_blockers)]
    blocker_free_events: list[list[int]] = [[] for _ in range(num_blockers)]
    blocker_room_idx: list[int] = [0] * num_blockers
    for m in monsters_list:
        blocker_room_idx[m.eid] = m.room_idx
    for d in doors_list:
        blocker_room_idx[d.eid] = d.room_idx

    room_cell_node: dict[str, dict[tuple[int, int], tuple[str, int]]] = {}
    non_blockers: list[CompiledItem | CompiledConsumable] = []
    room_gem_cons_eids: dict[str, list[int]] = {rid: [] for rid in room_ids}

    for rid in room_ids:
        ridx = room_idx_by_id[rid]
        rd = raw_rooms[rid]
        w = int(rd.get("width", 25))
        h = int(rd.get("height", 15))
        blocked_static = room_blocked_static[rid]

        blocker_at_pos: dict[tuple[int, int], int] = {}
        blocker_at_pos.update(room_monster_pos_eid[rid])
        blocker_at_pos.update(room_door_pos_eid[rid])

        cell_node: dict[tuple[int, int], tuple[str, int]] = {
            pos: ("blocker", beid) for pos, beid in blocker_at_pos.items()
        }

        all_pts: list[tuple[int, int]] = list(blocked_static) + list(blocker_at_pos.keys())
        for ev_list in (rd.get("consumables") or (), rd.get("items") or (), rd.get("teleports") or ()):
            for raw_ev in ev_list:
                if raw_ev.get("easy_only"):
                    continue
                p = _ev_pos(raw_ev)
                if p is not None and 0 <= p[0] < w and 0 <= p[1] < h:
                    all_pts.append(p)
        for sp, _, _ in static_tp_edges.get(rid, ()):
            all_pts.append(sp)
        for dp in incoming_tp_pos.get(rid, ()):
            all_pts.append(dp)
        if rid == start_room:
            all_pts.append(start_pos)

        if all_pts:
            min_x = max(0, min(p[0] for p in all_pts))
            max_x = min(w - 1, max(p[0] for p in all_pts))
            min_y = max(0, min(p[1] for p in all_pts))
            max_y = min(h - 1, max(p[1] for p in all_pts))
        else:
            min_x, max_x, min_y, max_y = 0, w - 1, 0, h - 1

        comp_to_blockers_local: dict[int, set[int]] = {}
        comp_free_local: dict[int, list[int]] = {}

        for y in range(min_y, max_y + 1):
            for x in range(min_x, max_x + 1):
                p = (x, y)
                if p in blocked_static or p in cell_node:
                    continue
                cid = len(comps)
                comps.append(
                    CompiledCompNode(
                        comp_idx=cid,
                        room_idx=ridx,
                        adj_blockers=(),
                        free_events=(),
                    )
                )
                comp_to_blockers_local[cid] = set()
                comp_free_local[cid] = []
                cell_node[p] = ("comp", cid)
                q = deque([p])
                while q:
                    cx, cy = q.popleft()
                    for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                        nx, ny = cx + dx, cy + dy
                        if not (min_x <= nx <= max_x and min_y <= ny <= max_y):
                            continue
                        np = (nx, ny)
                        if np in blocked_static or np in cell_node:
                            continue
                        cell_node[np] = ("comp", cid)
                        q.append(np)

        # Build blocker <-> comp / blocker adjacency
        for pos, beid in blocker_at_pos.items():
            bx, by = pos
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                nb = cell_node.get((bx + dx, by + dy))
                if nb is None:
                    continue
                if nb[0] == "comp":
                    comp_to_blockers_local[nb[1]].add(beid)
                    blocker_adj_comps[beid].add(nb[1])
                elif nb[0] == "blocker" and nb[1] != beid:
                    blocker_adj_blockers[beid].add(nb[1])

        # Attach items & consumables (`num_blockers .. num_events-1`)
        for raw_it in rd.get("items") or ():
            if raw_it.get("easy_only"):
                continue
            pos = _ev_pos(raw_it)
            if pos is None:
                continue
            host = cell_node.get(pos)
            if host is None:
                continue
            iid = int(raw_it.get("item_id", 0) or 0)
            cnt = int(raw_it.get("value", raw_it.get("count", 1)) or 1)
            eid = num_blockers + len(non_blockers)
            item_obj = CompiledItem(
                eid=eid,
                room_idx=ridx,
                room_id=rid,
                pos=pos,
                event=str(raw_it.get("event") or ""),
                item_id=iid,
                count=cnt,
                is_ability_seed=iid in ABILITY_SEED_SPEC,
            )
            non_blockers.append(item_obj)
            if host[0] == "comp":
                comp_free_local[host[1]].append(eid)
            else:
                blocker_free_events[host[1]].append(eid)

        for raw_c in rd.get("consumables") or ():
            if raw_c.get("easy_only"):
                continue
            pos = _ev_pos(raw_c)
            if pos is None:
                continue
            host = cell_node.get(pos)
            if host is None:
                continue
            ctype = str(raw_c.get("type") or raw_c.get("ctype") or "OTHER").upper()
            val = int(raw_c.get("value", 0) or 0)
            eid = num_blockers + len(non_blockers)
            cons_obj = CompiledConsumable(
                eid=eid,
                room_idx=ridx,
                room_id=rid,
                pos=pos,
                event=str(raw_c.get("event") or ""),
                ctype=ctype,
                value=val,
            )
            non_blockers.append(cons_obj)
            if ctype in ("ATK", "DEF", "MDEF", "SPD", "HPMAX", "ALL"):
                room_gem_cons_eids[rid].append(eid)
            if host[0] == "comp":
                comp_free_local[host[1]].append(eid)
            else:
                blocker_free_events[host[1]].append(eid)

        # Finalize local components & compute O(1) static heuristic values
        for cid, blk_set in comp_to_blockers_local.items():
            fe_list = comp_free_local[cid]
            hval = 0.0
            for feid in fe_list:
                nb = non_blockers[feid - num_blockers]
                if isinstance(nb, CompiledItem):
                    if nb.item_id == 1:
                        hval += 14.0 * nb.count
                    elif nb.item_id == 2:
                        hval += 30.0 * nb.count
                    elif nb.item_id == 3:
                        hval += 48.0 * nb.count
                    elif nb.item_id == 4:
                        hval += 40.0 * nb.count
                    elif nb.is_ability_seed:
                        hval += 65.0 * nb.count
                    elif nb.item_id == 98:
                        hval += 55.0 * nb.count
                else:
                    if nb.ctype == "ATK":
                        hval += 12.0 * nb.value
                    elif nb.ctype == "DEF":
                        hval += 10.0 * nb.value
                    elif nb.ctype == "MDEF":
                        hval += 3.5 * nb.value
                    elif nb.ctype == "SPD":
                        hval += 6.0 * nb.value
                    elif nb.ctype == "ALL":
                        hval += 30.0 * nb.value
                    elif nb.ctype == "HPMAX":
                        hval += 0.02 * nb.value
                    elif nb.ctype == "HP":
                        hval += 0.008 * nb.value
                    elif nb.ctype == "MP":
                        hval += 5.0 * nb.value
            comps[cid].adj_blockers = tuple(sorted(blk_set))
            comps[cid].free_events = tuple(fe_list)
            comps[cid].heuristic_value = hval

        room_cell_node[rid] = cell_node

    num_comps = len(comps)
    blocker_topo: list[CompiledBlockerTopo] = [
        CompiledBlockerTopo(
            beid=beid,
            room_idx=blocker_room_idx[beid],
            adj_comps=tuple(sorted(blocker_adj_comps[beid])),
            adj_blockers=tuple(sorted(blocker_adj_blockers[beid])),
            free_events=tuple(blocker_free_events[beid]),
        )
        for beid in range(num_blockers)
    ]

    def _resolve_node(rid: str, pos: tuple[int, int]) -> Optional[int]:
        cn = room_cell_node.get(rid)
        if not cn:
            return None
        entry = cn.get(pos)
        if entry is None:
            # Fallback to nearest walkable cell in room
            nearest = min(
                cn.items(),
                key=lambda kv: abs(kv[0][0] - pos[0]) + abs(kv[0][1] - pos[1]),
            )
            entry = nearest[1]
        return entry[1] if entry[0] == "comp" else num_comps + entry[1]

    # Wire static teleports
    for sr, edges in static_tp_edges.items():
        for sp, dr, dp in edges:
            sn = _resolve_node(sr, sp)
            dn = _resolve_node(dr, dp)
            if sn is None or dn is None:
                continue
            if sn < num_comps:
                if dn not in comps[sn].static_teleports:
                    comps[sn].static_teleports.append(dn)
            else:
                bt = blocker_topo[sn - num_comps]
                if dn not in bt.static_teleports:
                    bt.static_teleports.append(dn)

    # Wire dynamic warps gated on killing specific boss/sentinel monsters
    for sr, sp, dr, dp, gate_room, gate_name in dynamic_warp_specs:
        if sr not in raw_rooms or dr not in raw_rooms:
            continue
        gate_eids = [
            m.eid
            for m in monsters_list
            if m.room_id == gate_room and gate_name in m.name
        ]
        if not gate_eids:
            continue
        req_beid = gate_eids[0]
        sn = _resolve_node(sr, sp)
        dn = _resolve_node(dr, dp)
        if sn is None or dn is None:
            continue
        if sn < num_comps:
            comps[sn].dynamic_teleports.append((req_beid, dn))
        else:
            blocker_topo[sn - num_comps].dynamic_teleports.append((req_beid, dn))

    # Build Phase-3 true-damage boss rules (`长河虚像` arena bosses executed by clearing room mobs)
    phase3_rules: list[Phase3BossRule] = []
    for m in monsters_list:
        if m.is_unbeatable_melee and m.is_boss:
            arena_mobs = tuple(
                other.eid
                for other in monsters_list
                if other.room_id == m.room_id and other.eid != m.eid and not other.is_unbeatable_melee
            )
            if arena_mobs:
                phase3_rules.append(Phase3BossRule(boss_eid=m.eid, mob_eids=arena_mobs))

    # Required bosses for victory
    req_bosses = tuple(m.eid for m in monsters_list if m.is_boss)

    # Key exchange policy & NPC node resolution
    ke_policy = get_map_key_exchange_policy(canon_id, database)
    npc_nodes_list: list[int] = []
    if ke_policy.allows_arbitrary_exchange and ke_policy.npc_room in room_cell_node:
        cn = room_cell_node[ke_policy.npc_room]
        if ke_policy.npc_pos is not None:
            nx, ny = ke_policy.npc_pos
            for dx, dy in ((0, 0), (1, 0), (-1, 0), (0, 1), (0, -1)):
                entry = cn.get((nx + dx, ny + dy))
                if entry is not None:
                    nid = entry[1] if entry[0] == "comp" else num_comps + entry[1]
                    if nid not in npc_nodes_list:
                        npc_nodes_list.append(nid)
        if not npc_nodes_list:
            # Fallback to any component in the NPC room
            for entry in cn.values():
                if entry[0] == "comp":
                    npc_nodes_list.append(entry[1])
                    break

    rooms_info: list[CompiledRoomInfo] = []
    for rid in room_ids:
        m_eids = tuple(room_monster_eids[rid])
        g_eids = tuple(room_gem_cons_eids[rid])
        mob_mask = 0
        for meid in m_eids:
            mob_mask |= 1 << meid
        gem_mask = 0
        for ceid in g_eids:
            gem_mask |= 1 << ceid
        rooms_info.append(
            CompiledRoomInfo(
                room_idx=room_idx_by_id[rid],
                room_id=rid,
                monster_eids=m_eids,
                gem_cons_eids=g_eids,
                allied_atk_bonus=room_allied_bonus[rid],
                initial_remnant_kills=0,
                has_crystal_res_monster=any(
                    monsters_list[meid].has_crystal_res for meid in m_eids
                ),
                mob_mask=mob_mask,
                gem_mask=gem_mask,
            )
        )

    start_node = _resolve_node(start_room, start_pos)
    if start_node is None:
        start_node = 0

    world = ChallengeMacroWorld(
        map_id=canon_id,
        db=database,
        raw_campaign=raw,
        snapshot=snapshot,
        initial_hero=initial_hero,
        blood_pool_fill_ratio=eff_ratio,
        start_room=start_room,
        start_pos=start_pos,
        start_node=start_node,
        comps=comps,
        blocker_topo=blocker_topo,
        rooms=rooms_info,
        monsters=monsters_list,
        doors=doors_list,
        non_blockers=non_blockers,
        required_boss_eids=req_bosses,
        phase3_boss_rules=tuple(phase3_rules),
        key_exchange_policy=ke_policy,
        npc_nodes=tuple(sorted(npc_nodes_list)),
        initial_soul_solvent=initial_soul_solvent,
        level_caps_dict=level_caps_dict,
    )

    if use_cache and db is None:
        _WORLD_CACHE[cache_key] = world
    return world


# ---------------------------------------------------------------------------
# Authoritative Python State Transition & 10-Check Deterministic Replay Verifier
# ---------------------------------------------------------------------------


@dataclass
class _PyRoomCtx:
    aura_max_hp_bonus: float
    aura_atk_bonus: float
    remnant_kills_on_map: int
    alive_remnants: int
    alive_ice: int
    alive_constructs: int
    alive_water: int
    ether_drain_active: bool
    allied_atk_bonus: float
    map_has_mediocrity_evil: bool
    commander_positions: tuple[tuple[int, int], ...]
    uncollected_gem_totals: tuple[int, int, int, int, int]
    bone_harvest_boss_alive: bool = False


@dataclass
class _PyMacroState:
    hero: HeroEffectiveStats
    keys: tuple[int, int, int, int]
    soul_solvent_count: int
    mana_core_refills: int
    cleared_blockers: int
    done_events: int
    ability_tracker: AbilityDoorDominanceTracker
    damaged_monsters: tuple[tuple[int, int], ...]
    exp_monsters_killed: int
    seeds_collected: int
    bosses_defeated_count: int
    rooms_reached: int
    exchange_dirs_mask: int
    consecutive_exchanges: int
    actions: list[dict[str, Any]]

    def total_keys(self) -> int:
        return self.keys[0] + self.keys[1] + self.keys[2] + self.keys[3]

    def get_damage_dealt(self, eid: int) -> Optional[int]:
        """Return cumulative Q damage dealt (`>= 1`) to a surviving chipped monster `eid`."""
        for mid, dmg in self.damaged_monsters:
            if mid == eid:
                return dmg
        return None

    def with_damage_dealt(self, eid: int, dmg_dealt: Optional[int]) -> tuple[tuple[int, int], ...]:
        d = {mid: val for mid, val in self.damaged_monsters}
        if dmg_dealt is None:
            d.pop(eid, None)
        else:
            d[eid] = dmg_dealt
        return tuple(sorted(d.items()))

    def is_victory(self, world: ChallengeMacroWorld) -> bool:
        return (
            self.exp_monsters_killed >= world.exp_monsters_total
            and self.seeds_collected >= world.seeds_total
            and all((self.cleared_blockers & (1 << beid)) != 0 for beid in world.required_boss_eids)
        )


def _clone_hero_fast(hero: HeroEffectiveStats, **updates: Any) -> HeroEffectiveStats:
    """Fast copy for frozen `HeroEffectiveStats` avoiding `dataclasses.replace` introspection overhead."""
    obj = HeroEffectiveStats.__new__(HeroEffectiveStats)
    d = object.__getattribute__(obj, "__dict__")
    d.update(hero.__dict__)
    d.update(updates)
    return obj


def _clone_state_fast(state: _PyMacroState, **updates: Any) -> _PyMacroState:
    """Fast shallow copy for `_PyMacroState` avoiding `dataclasses.replace` overhead."""
    obj = _PyMacroState.__new__(_PyMacroState)
    d = obj.__dict__
    d.update(state.__dict__)
    d.update(updates)
    return obj


def _apply_mp_delta_vals(
    mp: int, max_mp: int, mana_core_refills: int, delta: int, allow_mana_core: bool
) -> tuple[int, int]:
    if delta > 0:
        mp = max(mp, min(max_mp, mp + delta))
    elif delta < 0:
        mp = max(0, mp + delta)
    if allow_mana_core and mp == 0 and mana_core_refills > 0:
        mana_core_refills -= 1
        mp += 8
    return mp, mana_core_refills


def _apply_mp_delta_py(
    hero: HeroEffectiveStats, mana_core_refills: int, delta: int, allow_mana_core: bool
) -> tuple[HeroEffectiveStats, int]:
    mp, mana_core_refills = _apply_mp_delta_vals(
        hero.mp, hero.max_mp, mana_core_refills, delta, allow_mana_core
    )
    return _clone_hero_fast(hero, mp=mp), mana_core_refills


def _compute_q_values_fast(
    hero: HeroEffectiveStats, sim_hp: int, m: CompiledMonster
) -> tuple[int, int]:
    """Exact parity fast path for `compute_q_blood_slash_values` avoiding `dataclasses.replace`."""
    if hero.weiya_hp_threshold == 0.50:
        weiya = sim_hp * 2 > hero.max_hp
    else:
        weiya = sim_hp > hero.max_hp * hero.weiya_hp_threshold
    if weiya:
        raw_dmg = 1.65 * hero.atk + 0.005 * hero.max_hp
        heal = math.floor(0.75 * hero.atk * hero.skill_heal_mult)
    else:
        raw_dmg = 1.25 * hero.atk
        heal = math.floor((1.50 * hero.atk + 0.0125 * hero.max_hp) * hero.skill_heal_mult)
    if m.q_immune:
        return 0, heal
    if m.q_shield_block_sub > 0.0:
        raw_dmg = max(0.0, raw_dmg - m.q_shield_block_sub)
    if m.q_holy_shield_sub > 0.0:
        raw_dmg = max(0.0, raw_dmg - m.q_holy_shield_sub)
    eff_e_phys_res = min(m.phys_res, max(0.0, m.phys_res - hero.phys_pen))
    raw_dmg = max(
        0.0,
        raw_dmg * hero.phys_dmg_mult * hero.skill_dmg_mult * max(0.0, 1.0 - eff_e_phys_res),
    )
    if m.q_kuxiu_mult != 1.0:
        raw_dmg *= m.q_kuxiu_mult
    return max(0, math.floor(raw_dmg)), heal


def _sim_battle_cached_py(
    world: ChallengeMacroWorld,
    h: HeroEffectiveStats,
    rctx: _PyRoomCtx,
    m: CompiledMonster,
    cur_ehp: Optional[int],
    *,
    use_cache: bool = True,
) -> Optional[int]:
    """Run `simulate_universal_battle` with optional bounded search-only memoization."""
    near_cmd = any(
        max(abs(m.pos[0] - cx), abs(m.pos[1] - cy)) <= 3
        for cx, cy in rctx.commander_positions
    )
    if use_cache:
        ckey = (
            m.eid,
            cur_ehp,
            h.atk,
            h.defense,
            h.mdef,
            h.spd,
            h.has_mastered_awakening,
            rctx.aura_max_hp_bonus,
            rctx.aura_atk_bonus,
            rctx.remnant_kills_on_map,
            rctx.alive_remnants,
            rctx.alive_ice,
            rctx.alive_constructs,
            rctx.alive_water,
            near_cmd,
            rctx.uncollected_gem_totals,
            rctx.map_has_mediocrity_evil,
            rctx.allied_atk_bonus,
            h.phys_res,
            h.mag_res,
            h.phys_dmg_mult,
            h.mag_dmg_mult,
            h.shield_effect_mult,
            h.lifesteal,
            h.preemptive_hits,
            h.immune_normal_hits,
            h.reflect_def_true_ratio,
            h.atk_mag_bonus_ratio,
            h.extra_attack_dmg_mult,
            h.phys_pen,
            h.mag_pen,
            h.def_ignore_ratio,
            h.poison_stacks,
            h.enemy_atk_debuff_ratio,
        )
        bcache = world._battle_cache
        if ckey in bcache:
            return bcache[ckey]
    else:
        ckey = None
        bcache = None

    loss = simulate_universal_battle(
        hero_atk=h.atk,
        hero_def=h.defense,
        hero_shield=h.mdef,
        hero_speed=h.spd,
        enemy=m.enemy_dict,
        enemy_hp=cur_ehp,
        enemy_max_hp=m.base_max_hp,
        enemy_phys_res=m.phys_res,
        enemy_mag_res=m.mag_res,
        aura_max_hp_bonus=rctx.aura_max_hp_bonus,
        aura_atk_bonus=rctx.aura_atk_bonus,
        remnant_kills_on_map=rctx.remnant_kills_on_map,
        alive_remnants_on_map=rctx.alive_remnants,
        alive_ice_on_map=rctx.alive_ice,
        hero_phys_res=h.phys_res,
        hero_mag_res=h.mag_res,
        hero_phys_dmg_mult=h.phys_dmg_mult,
        hero_mag_dmg_mult=h.mag_dmg_mult,
        hero_shield_effect_mult=h.shield_effect_mult,
        hero_lifesteal=h.lifesteal,
        hero_preemptive_hits=h.preemptive_hits,
        hero_immune_normal_hits=h.immune_normal_hits,
        hero_reflect_def_true_ratio=h.reflect_def_true_ratio,
        hero_atk_mag_bonus_ratio=h.atk_mag_bonus_ratio,
        hero_extra_attack_dmg_mult=h.extra_attack_dmg_mult,
        hero_phys_pen=h.phys_pen,
        hero_mag_pen=h.mag_pen,
        hero_def_ignore_ratio=h.def_ignore_ratio,
        hero_poison_stacks=h.poison_stacks,
        hero_allied_atk_bonus=rctx.allied_atk_bonus,
        hero_has_mastered_awakening=h.has_mastered_awakening,
        alive_constructs_on_map=rctx.alive_constructs,
        alive_water_on_map=rctx.alive_water,
        near_commander=near_cmd,
        uncollected_gem_totals=rctx.uncollected_gem_totals,
        enemy_atk_mult=max(0.1, 1.0 - h.enemy_atk_debuff_ratio),
        map_has_mediocrity_evil=rctx.map_has_mediocrity_evil,
    )
    if bcache is not None and ckey is not None:
        if len(bcache) >= 100_000:
            bcache.clear()
        bcache[ckey] = loss
    return loss


def _compute_py_room_ctx(
    world: ChallengeMacroWorld,
    state: _PyMacroState,
    room_idx: int,
    *,
    use_cache: bool = True,
) -> _PyRoomCtx:
    rinfo = world.rooms[room_idx]
    cb = state.cleared_blockers
    if use_cache:
        rkey = (room_idx, cb & rinfo.mob_mask, state.done_events & rinfo.gem_mask)
        cached = world._rctx_cache.get(rkey)
        if cached is not None:
            return cached
    else:
        rkey = None

    hp_auras: dict[str, float] = {}
    atk_auras: dict[str, float] = {}
    alive_remnants = 0
    remnant_kills = rinfo.initial_remnant_kills
    alive_ice = 0
    alive_constructs = 0
    alive_water = 0
    ether_drain = False
    mediocrity = False
    bone_harvest_alive = False
    cmd_pos: list[tuple[int, int]] = []

    for meid in rinfo.monster_eids:
        m = world.monsters[meid]
        if cb & (1 << meid):
            if m.is_remnant:
                remnant_kills += 1
            continue
        if m.aura_max_hp_bonus > 0.0:
            prev = hp_auras.get(m.aura_key, 0.0)
            if m.aura_max_hp_bonus > prev:
                hp_auras[m.aura_key] = m.aura_max_hp_bonus
        if m.aura_atk_bonus > 0.0:
            prev = atk_auras.get(m.aura_key, 0.0)
            if m.aura_atk_bonus > prev:
                atk_auras[m.aura_key] = m.aura_atk_bonus
        if m.has_ether_drain:
            ether_drain = True
        if m.has_mediocrity_evil:
            mediocrity = True
        if m.has_bone_harvest:
            bone_harvest_alive = True
        if m.is_remnant:
            alive_remnants += 1
        if m.is_ice:
            alive_ice += 1
        if m.is_construct:
            alive_constructs += 1
        if m.is_water:
            alive_water += 1
        if m.is_commander:
            cmd_pos.append(m.pos)

    ga = gd = gm = gs = gh = 0
    if rinfo.has_crystal_res_monster:
        de = state.done_events
        for ceid in rinfo.gem_cons_eids:
            if de & (1 << ceid):
                continue
            nb = world.non_blocker_by_eid(ceid)
            if isinstance(nb, CompiledConsumable):
                if nb.ctype == "ATK":
                    ga += nb.value
                elif nb.ctype == "DEF":
                    gd += nb.value
                elif nb.ctype == "MDEF":
                    gm += nb.value
                elif nb.ctype == "SPD":
                    gs += nb.value
                elif nb.ctype == "HPMAX":
                    gh += nb.value
                elif nb.ctype == "ALL":
                    ga += nb.value
                    gd += nb.value
                    gm += nb.value
                    gs += nb.value

    ctx = _PyRoomCtx(
        aura_max_hp_bonus=sum(hp_auras.values()),
        aura_atk_bonus=sum(atk_auras.values()),
        remnant_kills_on_map=remnant_kills,
        alive_remnants=alive_remnants,
        alive_ice=alive_ice,
        alive_constructs=alive_constructs,
        alive_water=alive_water,
        ether_drain_active=ether_drain,
        allied_atk_bonus=rinfo.allied_atk_bonus,
        map_has_mediocrity_evil=mediocrity,
        commander_positions=tuple(cmd_pos),
        uncollected_gem_totals=(ga, gd, gm, gs, gh),
        bone_harvest_boss_alive=bone_harvest_alive,
    )
    if use_cache and rkey is not None:
        if len(world._rctx_cache) >= 50_000:
            world._rctx_cache.clear()
        world._rctx_cache[rkey] = ctx
    return ctx


def _eval_py_battle(
    world: ChallengeMacroWorld,
    state: _PyMacroState,
    rctx: _PyRoomCtx,
    eid: int,
    q_casts: int,
    *,
    fill_ratio: float,
    use_cache: bool = True,
    strict_verify: bool = False,
) -> Optional[tuple[int, int, int, int, int]]:
    """Evaluate melee or Q+melee using authoritative `scarlet/universal_rules.py`.

    Returns `(loss, new_hp, new_hp_pool, new_mp, new_mana_core_refills)`.
    """
    m = world.monsters[eid]
    if m.is_unbeatable_melee or (m.is_allied if use_cache else is_allied_unit(m.raw.get("skills") or ())):
        return None
    if q_casts < 0:
        return None
    h = state.hero
    dmg_dealt = state.get_damage_dealt(eid)
    res_hp = compute_crystal_res_hp(m.enemy_dict, rctx.uncollected_gem_totals)
    post_mp = (0 if m.has_corrupt_heart else 1) - (
        1 if (rctx.ether_drain_active or m.has_ether_drain) else 0
    )

    if q_casts == 0:
        if dmg_dealt is None:
            enemy_hp_arg: Optional[int] = None
        else:
            eff_max_hp = compute_effective_enemy_max_hp(
                m.enemy_dict,
                enemy_max_hp=m.base_max_hp,
                aura_max_hp_bonus=rctx.aura_max_hp_bonus,
                alive_remnants_on_map=rctx.alive_remnants,
                alive_constructs_on_map=rctx.alive_constructs,
                alive_water_on_map=rctx.alive_water,
                uncollected_gem_totals=rctx.uncollected_gem_totals,
            )
            cur_ehp = max(1, eff_max_hp - dmg_dealt)
            enemy_hp_arg = cur_ehp - res_hp
        loss = _sim_battle_cached_py(world, h, rctx, m, enemy_hp_arg, use_cache=use_cache)
        if loss is None:
            return None
        new_hp = h.hp - loss
        if new_hp <= 0:
            return None
        new_mp, new_mc = _apply_mp_delta_vals(
            h.mp, h.max_mp, state.mana_core_refills, post_mp, True
        )
        return (loss, new_hp, h.hp_pool, new_mp, new_mc)

    if (
        not h.has_blood_slash
        or h.mp < 2
        or m.has_immune_map_dmg
        or m.has_undying
        or ((m.has_mediocrity_evil or rctx.map_has_mediocrity_evil) and not h.has_mastered_awakening)
    ):
        return None

    eff_max_hp = compute_effective_enemy_max_hp(
        m.enemy_dict,
        enemy_max_hp=m.base_max_hp,
        aura_max_hp_bonus=rctx.aura_max_hp_bonus,
        alive_remnants_on_map=rctx.alive_remnants,
        alive_constructs_on_map=rctx.alive_constructs,
        alive_water_on_map=rctx.alive_water,
        uncollected_gem_totals=rctx.uncollected_gem_totals,
    )
    sim_hp = h.hp
    sim_pool = h.hp_pool
    sim_ehp = eff_max_hp if dmg_dealt is None else max(1, eff_max_hp - dmg_dealt)
    sim_mp = h.mp
    sim_mc = state.mana_core_refills
    total_healed = 0
    has_bp = world.has_blood_pool
    ratio_clamped = max(0.0, min(1.0, float(fill_ratio)))
    fill_target = max(0, int(h.max_hp * ratio_clamped))

    for _cast_idx in range(q_casts):
        if sim_mp < 2:
            return None
        if use_cache:
            qdmg, qheal = _compute_q_values_fast(h, sim_hp, m)
        else:
            tmp_hero = replace(h, hp=sim_hp)
            qdmg, qheal = compute_q_blood_slash_values(tmp_hero, m.enemy_dict, enemy_phys_res=m.phys_res)
        if qdmg <= 0:
            return None
        sim_ehp = max(0, sim_ehp - qdmg)
        if use_cache:
            if qheal > 0:
                eff_cap = sim_hp if sim_hp > fill_target else fill_target
                to_hp = eff_cap - sim_hp
                if qheal < to_hp:
                    to_hp = qheal
                elif to_hp < 0:
                    to_hp = 0
                nhp = sim_hp + to_hp
                npool = (sim_pool + (qheal - to_hp)) if has_bp else sim_pool
            else:
                nhp, npool = sim_hp, sim_pool
        else:
            nhp, npool = apply_heal_with_blood_pool(
                sim_hp, h.max_hp, sim_pool, qheal, has_bp, fill_ratio=fill_ratio
            )
        total_healed += nhp - sim_hp
        sim_hp = nhp
        sim_pool = npool
        sim_mp, sim_mc = _apply_mp_delta_vals(sim_mp, h.max_mp, sim_mc, -2, True)
        if sim_ehp == 0:
            if strict_verify and _cast_idx + 1 < q_casts:
                return None
            sim_mp, sim_mc = _apply_mp_delta_vals(sim_mp, h.max_mp, sim_mc, post_mp, True)
            return (-total_healed, sim_hp, sim_pool, sim_mp, sim_mc)

    rem_loss = _sim_battle_cached_py(world, h, rctx, m, sim_ehp - res_hp, use_cache=use_cache)
    if rem_loss is None:
        return None
    final_hp = sim_hp - rem_loss
    if final_hp <= 0:
        return None
    sim_mp, sim_mc = _apply_mp_delta_vals(sim_mp, h.max_mp, sim_mc, post_mp, True)
    return (rem_loss - total_healed, final_hp, sim_pool, sim_mp, sim_mc)


def _openable_pure_ability_door_ids(
    world: ChallengeMacroWorld,
    state: _PyMacroState,
    front_doors: tuple[int, ...],
    *,
    strict_verify: bool = False,
) -> list[str]:
    out: list[str] = []
    for deid in front_doors:
        d = world.door_by_eid(deid)
        if not d.is_pure_ability_door:
            continue
        if state.ability_tracker.is_pruned(d.door_id):
            continue
        slot = d.key_item_id - 1
        if 0 <= slot < 4 and state.keys[slot] >= d.key_cost:
            out.append(d.door_id)
            continue
        if strict_verify:
            bp_ok, _ = can_open_door_with_bp(
                world.snapshot.items, d.key_item_id, d.key_cost, state.hero.blood_point
            )
        else:
            bp_ok, _ = world.can_open_door_with_bp_fast(
                d.key_item_id, d.key_cost, state.hero.blood_point
            )
        if bp_ok:
            out.append(d.door_id)
    return out


def _check_phase3_py(world: ChallengeMacroWorld, state: _PyMacroState) -> None:
    for rule in world.phase3_boss_rules:
        if state.cleared_blockers & (1 << rule.boss_eid):
            continue
        if rule.mob_eids and all((state.cleared_blockers & (1 << mid)) != 0 for mid in rule.mob_eids):
            state.cleared_blockers |= 1 << rule.boss_eid
            state.done_events |= 1 << rule.boss_eid
            bm = world.monsters[rule.boss_eid]
            state.hero = _clone_hero_fast(
                state.hero,
                exp=state.hero.exp + bm.exp,
                gold=state.hero.gold + bm.gold,
            )
            if bm.is_exp_monster:
                state.exp_monsters_killed += 1
            if bm.is_boss:
                state.bosses_defeated_count += 1


def _initial_py_state(world: ChallengeMacroWorld) -> _PyMacroState:
    ks = world.snapshot.keys
    s0 = _PyMacroState(
        hero=world.initial_hero,
        keys=(
            int(ks.get("yellow", 0)),
            int(ks.get("blue", 0)),
            int(ks.get("red", 0)),
            int(ks.get("green", 0)),
        ),
        soul_solvent_count=world.initial_soul_solvent,
        mana_core_refills=world.initial_hero.mana_core_refills,
        cleared_blockers=0,
        done_events=0,
        ability_tracker=AbilityDoorDominanceTracker(),
        damaged_monsters=(),
        exp_monsters_killed=0,
        seeds_collected=0,
        bosses_defeated_count=0,
        rooms_reached=1,
        exchange_dirs_mask=0,
        consecutive_exchanges=0,
        actions=[],
    )
    _, _, fd, rooms_cnt, _ = world.reachable_frontier(0)
    s0.rooms_reached = rooms_cnt
    init_openable = _openable_pure_ability_door_ids(world, s0, fd)
    s0.ability_tracker = AbilityDoorDominanceTracker(initially_openable=frozenset(init_openable))
    return s0


def _has_collectible_free_py(
    world: ChallengeMacroWorld,
    state: _PyMacroState,
    free_eids: tuple[int, ...],
    front_doors: tuple[int, ...],
) -> bool:
    fmask, dmask = world.frontier_masks(state.cleared_blockers, free_eids, front_doors)
    if dmask & world.zero_door_mask:
        return True
    avail = fmask & ~state.done_events
    if not avail:
        return False
    if avail & world.non_hp_mp_free_mask:
        return True
    if world.has_blood_pool and (avail & world.hp_free_mask):
        return True
    if state.hero.mp < state.hero.max_mp and (avail & world.mp_free_mask):
        return True
    return False


def _apply_collect_free_py(
    world: ChallengeMacroWorld,
    state: _PyMacroState,
    *,
    fill_ratio: float,
    record_action: bool = True,
) -> Optional[_PyMacroState]:
    hero = state.hero
    hp = hero.hp
    max_hp = hero.max_hp
    hp_pool = hero.hp_pool
    mp = hero.mp
    max_mp = hero.max_mp
    atk = hero.atk
    defense = hero.defense
    mdef = hero.mdef
    spd = hero.spd
    gold = hero.gold
    hp_get_mult = hero.hp_get_mult
    hero_dirty = False

    keys = list(state.keys)
    solvent = state.soul_solvent_count
    mana_core = state.mana_core_refills
    cb = state.cleared_blockers
    de = state.done_events
    seeds_collected = state.seeds_collected
    any_changed = False
    rooms_reached = state.rooms_reached
    has_bp = world.has_blood_pool

    while True:
        free_eids, _, front_doors, rooms_reached, _ = world.reachable_frontier(cb)
        iter_changed = False

        for deid in front_doors:
            d = world.door_by_eid(deid)
            if d.key_item_id == 0 and not (cb & (1 << deid)):
                cb |= 1 << deid
                de |= 1 << deid
                iter_changed = True

        for feid in free_eids:
            if de & (1 << feid):
                continue
            nb = world.non_blocker_by_eid(feid)
            if isinstance(nb, CompiledItem):
                de |= 1 << feid
                iter_changed = True
                if nb.item_id in (1, 2, 3, 4):
                    keys[nb.item_id - 1] += nb.count
                elif nb.item_id in ABILITY_SEED_SPEC:
                    if hero_dirty:
                        hero = _clone_hero_fast(
                            hero,
                            hp=hp,
                            max_hp=max_hp,
                            hp_pool=hp_pool,
                            mp=mp,
                            max_mp=max_mp,
                            atk=atk,
                            defense=defense,
                            mdef=mdef,
                            spd=spd,
                            gold=gold,
                        )
                        hero_dirty = False
                    for _ in range(max(1, nb.count)):
                        hero, _ = apply_ability_seed(hero, nb.item_id, world.db)
                    hp = hero.hp
                    max_hp = hero.max_hp
                    hp_pool = hero.hp_pool
                    mp = hero.mp
                    max_mp = hero.max_mp
                    atk = hero.atk
                    defense = hero.defense
                    mdef = hero.mdef
                    spd = hero.spd
                    gold = hero.gold
                    seeds_collected += max(1, nb.count)
                elif nb.item_id == 98:
                    solvent += max(1, nb.count)
            else:
                ct = nb.ctype
                val = nb.value
                if ct == "HP":
                    if has_bp:
                        de |= 1 << feid
                        iter_changed = True
                        eff_heal = int(math.floor(val * hp_get_mult + 1e-9))
                        hp, hp_pool = apply_heal_with_blood_pool(
                            hp, max_hp, hp_pool, eff_heal, True, fill_ratio=fill_ratio
                        )
                        hero_dirty = True
                elif ct == "MP":
                    if mp < max_mp:
                        de |= 1 << feid
                        iter_changed = True
                        mp, mana_core = _apply_mp_delta_vals(mp, max_mp, mana_core, val, False)
                        hero_dirty = True
                elif ct == "HPMAX":
                    de |= 1 << feid
                    iter_changed = True
                    max_hp += val
                    hp, hp_pool = apply_heal_with_blood_pool(
                        hp, max_hp, hp_pool, val // 2, has_bp, fill_ratio=fill_ratio
                    )
                    hero_dirty = True
                elif ct == "MPMAX":
                    de |= 1 << feid
                    iter_changed = True
                    max_mp += val
                    mp, mana_core = _apply_mp_delta_vals(mp, max_mp, mana_core, val, False)
                    hero_dirty = True
                elif ct == "ATK":
                    de |= 1 << feid
                    iter_changed = True
                    atk += val
                    hero_dirty = True
                elif ct == "DEF":
                    de |= 1 << feid
                    iter_changed = True
                    defense += val
                    hero_dirty = True
                elif ct == "MDEF":
                    de |= 1 << feid
                    iter_changed = True
                    mdef += val
                    hero_dirty = True
                elif ct == "SPD":
                    de |= 1 << feid
                    iter_changed = True
                    spd += val
                    hero_dirty = True
                elif ct == "ALL":
                    de |= 1 << feid
                    iter_changed = True
                    atk += val
                    defense += val
                    mdef += val
                    spd += val
                    hero_dirty = True
                elif ct == "GOLD":
                    de |= 1 << feid
                    iter_changed = True
                    gold += val
                    hero_dirty = True
                else:
                    de |= 1 << feid
                    iter_changed = True

        if iter_changed:
            any_changed = True
        else:
            break

    if not any_changed:
        return None

    if hero_dirty:
        hero = _clone_hero_fast(
            hero,
            hp=hp,
            max_hp=max_hp,
            hp_pool=hp_pool,
            mp=mp,
            max_mp=max_mp,
            atk=atk,
            defense=defense,
            mdef=mdef,
            spd=spd,
            gold=gold,
        )

    acts = list(state.actions)
    if record_action:
        acts.append({"kind": "collect_free"})
    return _PyMacroState(
        hero=hero,
        keys=(keys[0], keys[1], keys[2], keys[3]),
        soul_solvent_count=solvent,
        mana_core_refills=mana_core,
        cleared_blockers=cb,
        done_events=de,
        ability_tracker=state.ability_tracker,
        damaged_monsters=state.damaged_monsters,
        exp_monsters_killed=state.exp_monsters_killed,
        seeds_collected=seeds_collected,
        bosses_defeated_count=state.bosses_defeated_count,
        rooms_reached=rooms_reached,
        exchange_dirs_mask=0,
        consecutive_exchanges=0,
        actions=acts,
    )


def _safe_parse_int(val: Any, field_name: str) -> tuple[Optional[int], Optional[str]]:
    """Safely parse a strict integer field without accepting bools or truncating floats."""
    if isinstance(val, bool) or not isinstance(val, int):
        return (
            None,
            f"malformed integer field {field_name!r}: expected int, got {type(val).__name__} ({val!r})",
        )
    return val, None


def _apply_py_action(
    world: ChallengeMacroWorld,
    state: _PyMacroState,
    action: Any,
    *,
    fill_ratio: float,
    enable_ability_door_pruning: bool = True,
    strict_verify: bool = False,
) -> tuple[Optional[_PyMacroState], Optional[str]]:
    """Apply a single canonical action dict; returns `(next_state, error_reason)`."""
    if not isinstance(action, Mapping):
        return None, f"malformed action (expected mapping, got {type(action).__name__})"
    kind = str(action.get("kind") or "")
    free_eids, front_monsters, front_doors, rooms_cnt, npc_ok = world.reachable_frontier(
        state.cleared_blockers
    )
    use_cache = not strict_verify

    if kind == "collect_free":
        nxt = _apply_collect_free_py(world, state, fill_ratio=fill_ratio, record_action=True)
        if nxt is None:
            return None, "collect_free had no collectible free events"
        return nxt, None

    if kind in ("battle", "battle_q"):
        eid, err = _safe_parse_int(action.get("eid", -1), "eid")
        if err is not None or eid is None:
            return None, err or "invalid monster eid"
        if kind == "battle_q":
            q_casts, qerr = _safe_parse_int(action.get("q_casts", 0), "q_casts")
            if qerr is not None or q_casts is None:
                return None, qerr or "invalid q_casts"
            if q_casts <= 0:
                return None, f"battle_q requires q_casts >= 1, got {q_casts}"
        else:
            q_casts = 0
        if eid < 0 or eid >= world.num_monsters:
            return None, f"invalid monster eid {eid}"
        if (state.cleared_blockers & (1 << eid)) or eid not in front_monsters:
            return None, f"monster eid {eid} not on reachable frontier"
        m = world.monsters[eid]
        if m.is_allied if use_cache else is_allied_unit(m.raw.get("skills") or ()):
            return None, f"attempted to attack allied unit {m.name}"
        rctx = _compute_py_room_ctx(world, state, m.room_idx, use_cache=use_cache)
        res = _eval_py_battle(
            world,
            state,
            rctx,
            eid,
            q_casts,
            fill_ratio=fill_ratio,
            use_cache=use_cache,
            strict_verify=strict_verify,
        )
        if res is None:
            return None, f"battle against {m.name} (eid={eid}, q={q_casts}) is unwinnable or lethal"
        loss, new_hp, new_pool, new_mp, mana_core = res
        if strict_verify:
            claimed_key = "net_hp_loss" if kind == "battle_q" else "hp_loss"
            if claimed_key in action and action[claimed_key] is not None:
                claimed_val, cerr = _safe_parse_int(action[claimed_key], claimed_key)
                if cerr is not None or claimed_val is None:
                    return None, cerr or f"malformed {claimed_key}"
                if claimed_val != int(loss):
                    return (
                        None,
                        f"combat HP-loss drift on {m.name} (eid={eid}, q={q_casts}): claimed={claimed_val}, replayed={loss}",
                    )
        if new_hp <= 0:
            return None, f"hero died in battle against {m.name}"

        tracker = state.ability_tracker
        if enable_ability_door_pruning:
            openable = _openable_pure_ability_door_ids(
                world, state, front_doors, strict_verify=strict_verify
            )
            if openable:
                tracker = tracker.mark_skipped_after_combat(openable)

        hero = _clone_hero_fast(
            state.hero,
            hp=new_hp,
            hp_pool=new_pool,
            mp=new_mp,
            exp=state.hero.exp + m.exp,
            gold=state.hero.gold + m.gold,
        )
        acts = list(state.actions)
        act_rec: dict[str, Any] = {
            "kind": kind,
            "eid": eid,
            "room_id": m.room_id,
            "pos": [m.pos[0], m.pos[1]],
            "enemy_name": m.name,
        }
        if kind == "battle_q":
            act_rec["q_casts"] = q_casts
            act_rec["net_hp_loss"] = loss
        else:
            act_rec["hp_loss"] = loss
        acts.append(act_rec)

        nxt = _PyMacroState(
            hero=hero,
            keys=state.keys,
            soul_solvent_count=state.soul_solvent_count,
            mana_core_refills=mana_core,
            cleared_blockers=state.cleared_blockers | (1 << eid),
            done_events=state.done_events | (1 << eid),
            ability_tracker=tracker,
            damaged_monsters=state.with_damage_dealt(eid, None),
            exp_monsters_killed=state.exp_monsters_killed + (1 if m.is_exp_monster else 0),
            seeds_collected=state.seeds_collected,
            bosses_defeated_count=state.bosses_defeated_count + (1 if m.is_boss else 0),
            rooms_reached=rooms_cnt,
            exchange_dirs_mask=0,
            consecutive_exchanges=0,
            actions=acts,
        )
        _check_phase3_py(world, nxt)
        return nxt, None

    if kind == "chip_q":
        eid, err = _safe_parse_int(action.get("eid", -1), "eid")
        if err is not None or eid is None:
            return None, err or "invalid monster eid"
        if eid < 0 or eid >= world.num_monsters:
            return None, f"invalid monster eid {eid}"
        if (state.cleared_blockers & (1 << eid)) or eid not in front_monsters:
            return None, f"monster eid {eid} not on frontier for chip_q"
        m = world.monsters[eid]
        if m.is_allied if use_cache else is_allied_unit(m.raw.get("skills") or ()):
            return None, f"attempted chip_q on allied unit {m.name}"
        h = state.hero
        rctx = _compute_py_room_ctx(world, state, m.room_idx, use_cache=use_cache)
        if (
            not h.has_blood_slash
            or h.mp < 2
            or m.has_immune_map_dmg
            or m.has_undying
            or ((m.has_mediocrity_evil or rctx.map_has_mediocrity_evil) and not h.has_mastered_awakening)
        ):
            return None, f"chip_q illegal on {m.name}"
        if use_cache:
            qdmg, qheal = _compute_q_values_fast(h, h.hp, m)
        else:
            qdmg, qheal = compute_q_blood_slash_values(h, m.enemy_dict, enemy_phys_res=m.phys_res)
        if qdmg <= 0:
            return None, f"chip_q deals 0 damage on {m.name}"
        if strict_verify:
            if "q_damage" in action and action["q_damage"] is not None:
                c_dmg, derr = _safe_parse_int(action["q_damage"], "q_damage")
                if derr is not None or c_dmg is None:
                    return None, derr or "malformed q_damage"
                if c_dmg != int(qdmg):
                    return (
                        None,
                        f"chip_q q_damage drift on {m.name} (eid={eid}): claimed={c_dmg}, replayed={qdmg}",
                    )
            if "q_heal" in action and action["q_heal"] is not None:
                c_heal, herr = _safe_parse_int(action["q_heal"], "q_heal")
                if herr is not None or c_heal is None:
                    return None, herr or "malformed q_heal"
                if c_heal != int(qheal):
                    return (
                        None,
                        f"chip_q q_heal drift on {m.name} (eid={eid}): claimed={c_heal}, replayed={qheal}",
                    )
        eff_max_hp = compute_effective_enemy_max_hp(
            m.enemy_dict,
            enemy_max_hp=m.base_max_hp,
            aura_max_hp_bonus=rctx.aura_max_hp_bonus,
            alive_remnants_on_map=rctx.alive_remnants,
            alive_constructs_on_map=rctx.alive_constructs,
            alive_water_on_map=rctx.alive_water,
            uncollected_gem_totals=rctx.uncollected_gem_totals,
        )
        dmg_dealt = state.get_damage_dealt(eid)
        cur_ehp = eff_max_hp if dmg_dealt is None else max(1, eff_max_hp - dmg_dealt)
        rem_ehp = max(0, cur_ehp - qdmg)

        tracker = state.ability_tracker
        if enable_ability_door_pruning:
            openable = _openable_pure_ability_door_ids(
                world, state, front_doors, strict_verify=strict_verify
            )
            if openable:
                tracker = tracker.mark_skipped_after_combat(openable)

        nhp, npool = apply_heal_with_blood_pool(
            h.hp, h.max_hp, h.hp_pool, qheal, world.has_blood_pool, fill_ratio=fill_ratio
        )
        new_mp, mana_core = _apply_mp_delta_vals(h.mp, h.max_mp, state.mana_core_refills, -2, True)
        new_exp = h.exp
        new_gold = h.gold
        cb = state.cleared_blockers
        de = state.done_events
        dm = state.damaged_monsters
        exp_k = state.exp_monsters_killed
        boss_k = state.bosses_defeated_count
        if rem_ehp == 0:
            post_mp = (0 if m.has_corrupt_heart else 1) - (
                1 if (rctx.ether_drain_active or m.has_ether_drain) else 0
            )
            new_mp, mana_core = _apply_mp_delta_vals(new_mp, h.max_mp, mana_core, post_mp, True)
            new_exp += m.exp
            new_gold += m.gold
            cb |= 1 << eid
            de |= 1 << eid
            dm = state.with_damage_dealt(eid, None)
            if m.is_exp_monster:
                exp_k += 1
            if m.is_boss:
                boss_k += 1
        else:
            dm = state.with_damage_dealt(eid, (dmg_dealt or 0) + qdmg)

        hero = _clone_hero_fast(
            h, hp=nhp, hp_pool=npool, mp=new_mp, exp=new_exp, gold=new_gold
        )
        acts = list(state.actions)
        acts.append(
            {
                "kind": "chip_q",
                "eid": eid,
                "room_id": m.room_id,
                "pos": [m.pos[0], m.pos[1]],
                "enemy_name": m.name,
                "q_damage": qdmg,
                "q_heal": qheal,
            }
        )
        nxt = _PyMacroState(
            hero=hero,
            keys=state.keys,
            soul_solvent_count=state.soul_solvent_count,
            mana_core_refills=mana_core,
            cleared_blockers=cb,
            done_events=de,
            ability_tracker=tracker,
            damaged_monsters=dm,
            exp_monsters_killed=exp_k,
            seeds_collected=state.seeds_collected,
            bosses_defeated_count=boss_k,
            rooms_reached=rooms_cnt,
            exchange_dirs_mask=0,
            consecutive_exchanges=0,
            actions=acts,
        )
        _check_phase3_py(world, nxt)
        return nxt, None

    if kind == "open_door":
        eid, err = _safe_parse_int(action.get("eid", -1), "eid")
        if err is not None or eid is None:
            return None, err or "invalid door eid"
        raw_use_bp = action.get("use_bp", False)
        if strict_verify and not isinstance(raw_use_bp, bool):
            return None, f"open_door use_bp must be bool, got {raw_use_bp!r}"
        use_bp = bool(raw_use_bp)
        if eid < world.num_monsters or eid >= world.num_blockers:
            return None, f"invalid door eid {eid}"
        if (state.cleared_blockers & (1 << eid)) or eid not in front_doors:
            return None, f"door eid {eid} not on reachable frontier"
        d = world.door_by_eid(eid)
        if strict_verify:
            if "key_item_id" in action and action["key_item_id"] is not None:
                c_kid, kerr = _safe_parse_int(action["key_item_id"], "key_item_id")
                if kerr is not None or c_kid is None:
                    return None, kerr or "malformed key_item_id"
                if c_kid != int(d.key_item_id):
                    return (
                        None,
                        f"open_door key_item_id drift on {d.door_id}: claimed={c_kid}, replayed={d.key_item_id}",
                    )
            if "key_cost" in action and action["key_cost"] is not None:
                c_kcost, cerr = _safe_parse_int(action["key_cost"], "key_cost")
                if cerr is not None or c_kcost is None:
                    return None, cerr or "malformed key_cost"
                if c_kcost != int(d.key_cost):
                    return (
                        None,
                        f"open_door key_cost drift on {d.door_id}: claimed={c_kcost}, replayed={d.key_cost}",
                    )
        if enable_ability_door_pruning and d.is_pure_ability_door and state.ability_tracker.is_pruned(d.door_id):
            return None, f"late-skim violation: pure ability door {d.door_id} was already declined"
        hero = state.hero
        keys = list(state.keys)
        if d.key_item_id == 0:
            pass
        elif use_bp:
            if strict_verify:
                bp_ok, bp_cost = can_open_door_with_bp(
                    world.snapshot.items, d.key_item_id, d.key_cost, hero.blood_point
                )
            else:
                bp_ok, bp_cost = world.can_open_door_with_bp_fast(
                    d.key_item_id, d.key_cost, hero.blood_point
                )
            if not bp_ok:
                return None, f"illegal BP door open on {d.door_id} (key_item_id={d.key_item_id})"
            hero = _clone_hero_fast(hero, blood_point=hero.blood_point - bp_cost)
        else:
            slot = d.key_item_id - 1
            if not (0 <= slot < 4) or keys[slot] < d.key_cost:
                return None, f"insufficient keys for door {d.door_id} (need {d.key_cost} of key {d.key_item_id})"
            if d.cost_item:
                keys[slot] -= d.key_cost

        acts = list(state.actions)
        acts.append(
            {
                "kind": "open_door",
                "eid": eid,
                "door_id": d.door_id,
                "room_id": d.room_id,
                "pos": [d.pos[0], d.pos[1]],
                "key_item_id": d.key_item_id,
                "key_cost": d.key_cost,
                "use_bp": use_bp,
            }
        )
        return (
            _PyMacroState(
                hero=hero,
                keys=(keys[0], keys[1], keys[2], keys[3]),
                soul_solvent_count=state.soul_solvent_count,
                mana_core_refills=state.mana_core_refills,
                cleared_blockers=state.cleared_blockers | (1 << eid),
                done_events=state.done_events | (1 << eid),
                ability_tracker=state.ability_tracker,
                damaged_monsters=state.damaged_monsters,
                exp_monsters_killed=state.exp_monsters_killed,
                seeds_collected=state.seeds_collected,
                bosses_defeated_count=state.bosses_defeated_count,
                rooms_reached=rooms_cnt,
                exchange_dirs_mask=0,
                consecutive_exchanges=0,
                actions=acts,
            ),
            None,
        )

    if kind == "pickup_hp":
        eid, err = _safe_parse_int(action.get("eid", -1), "eid")
        if err is not None or eid is None:
            return None, err or "invalid hp consumable eid"
        if eid < world.num_blockers or eid >= world.num_events:
            return None, f"invalid hp consumable eid {eid}"
        if (state.done_events & (1 << eid)) or eid not in free_eids:
            return None, f"hp consumable eid {eid} not reachable or already taken"
        nb = world.non_blocker_by_eid(eid)
        if not isinstance(nb, CompiledConsumable) or nb.ctype != "HP":
            return None, f"event eid {eid} is not an HP consumable"
        eff_heal = int(math.floor(nb.value * state.hero.hp_get_mult + 1e-9))
        nhp, npool = apply_heal_with_blood_pool(
            state.hero.hp,
            state.hero.max_hp,
            state.hero.hp_pool,
            eff_heal,
            world.has_blood_pool,
            fill_ratio=fill_ratio,
        )
        acts = list(state.actions)
        acts.append(
            {
                "kind": "pickup_hp",
                "eid": eid,
                "room_id": nb.room_id,
                "pos": [nb.pos[0], nb.pos[1]],
            }
        )
        return (
            _clone_state_fast(
                state,
                hero=_clone_hero_fast(state.hero, hp=nhp, hp_pool=npool),
                done_events=state.done_events | (1 << eid),
                actions=acts,
            ),
            None,
        )

    if kind == "blood_heal":
        if state.hero.blood_point <= 0:
            return None, "blood_heal requires blood_point > 0"
        sw = soul_water_capabilities(world.snapshot.items) if strict_verify else world.soul_water_spec
        heal_amt = int(math.floor(state.hero.max_hp * sw.heal_pct))
        if heal_amt <= 0 and sw.heal_mp <= 0:
            return None, "blood_heal has 0 effect"
        nhp, npool = apply_heal_with_blood_pool(
            state.hero.hp,
            state.hero.max_hp,
            state.hero.hp_pool,
            heal_amt,
            world.has_blood_pool,
            fill_ratio=fill_ratio,
        )
        new_mp = state.hero.mp
        mana_core = state.mana_core_refills
        if sw.heal_mp > 0:
            new_mp, mana_core = _apply_mp_delta_vals(
                new_mp, state.hero.max_mp, mana_core, sw.heal_mp, False
            )
        hero = _clone_hero_fast(
            state.hero,
            hp=nhp,
            hp_pool=npool,
            mp=new_mp,
            blood_point=state.hero.blood_point - 1,
        )
        acts = list(state.actions)
        acts.append({"kind": "blood_heal"})
        return _clone_state_fast(state, hero=hero, mana_core_refills=mana_core, actions=acts), None

    if kind == "blood_pool_heal":
        if state.hero.hp_pool <= 0:
            return None, "blood_pool_heal requires hp_pool > 0"
        nhp, npool, withdrawn = withdraw_blood_pool(
            state.hero.hp, state.hero.max_hp, state.hero.hp_pool, fill_ratio=fill_ratio
        )
        if withdrawn <= 0:
            return None, "blood_pool_heal withdrew 0 HP"
        acts = list(state.actions)
        acts.append({"kind": "blood_pool_heal"})
        return (
            _clone_state_fast(
                state,
                hero=_clone_hero_fast(state.hero, hp=nhp, hp_pool=npool),
                actions=acts,
            ),
            None,
        )

    if kind == "use_soul_solvent":
        sw = soul_water_capabilities(world.snapshot.items) if strict_verify else world.soul_water_spec
        if state.soul_solvent_count <= 0 or state.hero.blood_point >= sw.max_bp:
            return None, "use_soul_solvent illegal (no solvent or BP already full)"
        acts = list(state.actions)
        acts.append({"kind": "use_soul_solvent"})
        return (
            _clone_state_fast(
                state,
                hero=_clone_hero_fast(state.hero, blood_point=sw.max_bp),
                soul_solvent_count=state.soul_solvent_count - 1,
                actions=acts,
            ),
            None,
        )

    if kind == "key_exchange":
        if not world.key_exchange_policy.allows_arbitrary_exchange:
            return None, f"key_exchange forbidden on {world.map_id}"
        if not npc_ok:
            return None, f"key_exchange NPC unreachable on {world.map_id}"
        ridx, rerr = _safe_parse_int(action.get("rule_idx", -1), "rule_idx")
        if rerr is not None or ridx is None:
            return None, rerr or "invalid key_exchange rule_idx"
        if ridx < 0 or ridx >= len(world.key_exchange_policy.rules):
            return None, f"invalid key_exchange rule_idx {ridx}"
        rule = world.key_exchange_policy.rules[ridx]
        if strict_verify:
            for field_name, expected_val in (
                ("give_key_id", rule.give_key_id),
                ("give_count", rule.give_count),
                ("recv_count", rule.recv_count),
            ):
                if field_name in action and action[field_name] is not None:
                    c_val, ferr = _safe_parse_int(action[field_name], field_name)
                    if ferr is not None or c_val is None:
                        return None, ferr or f"malformed key_exchange {field_name}"
                    if c_val != int(expected_val):
                        return (
                            None,
                            f"key_exchange {field_name} drift on rule {ridx}: claimed={c_val}, replayed={expected_val}",
                        )
            if "recv_key_id" in action:
                raw_rkid = action["recv_key_id"]
                if rule.recv_key_id is None:
                    if raw_rkid is not None:
                        c_rkid, rkerr = _safe_parse_int(raw_rkid, "recv_key_id")
                        if rkerr is not None or c_rkid != 0:
                            return (
                                None,
                                f"key_exchange recv_key_id drift on rule {ridx}: claimed={raw_rkid!r}, replayed=None",
                            )
                else:
                    if raw_rkid is None:
                        return (
                            None,
                            f"key_exchange recv_key_id drift on rule {ridx}: claimed=None, replayed={rule.recv_key_id}",
                        )
                    c_rkid, rkerr = _safe_parse_int(raw_rkid, "recv_key_id")
                    if rkerr is not None or c_rkid is None:
                        return None, rkerr or "malformed key_exchange recv_key_id"
                    if c_rkid != int(rule.recv_key_id):
                        return (
                            None,
                            f"key_exchange recv_key_id drift on rule {ridx}: claimed={c_rkid}, replayed={rule.recv_key_id}",
                        )
        gslot = rule.give_key_id - 1
        keys = list(state.keys)
        if not (0 <= gslot < 4) or keys[gslot] < rule.give_count:
            return None, f"insufficient keys for key_exchange rule {ridx}"
        keys[gslot] -= rule.give_count
        ex_mask = state.exchange_dirs_mask
        if rule.recv_key_id is not None and 1 <= rule.recv_key_id <= 4:
            keys[rule.recv_key_id - 1] += rule.recv_count
            ex_mask |= 1 << ((rule.give_key_id - 1) * 4 + (rule.recv_key_id - 1))
        hero = _clone_hero_fast(state.hero, gold=state.hero.gold + rule.recv_gold)
        acts = list(state.actions)
        acts.append(
            {
                "kind": "key_exchange",
                "rule_idx": ridx,
                "give_key_id": rule.give_key_id,
                "give_count": rule.give_count,
                "recv_key_id": rule.recv_key_id,
                "recv_count": rule.recv_count,
            }
        )
        return (
            _clone_state_fast(
                state,
                hero=hero,
                keys=(keys[0], keys[1], keys[2], keys[3]),
                exchange_dirs_mask=ex_mask,
                consecutive_exchanges=state.consecutive_exchanges + 1,
                actions=acts,
            ),
            None,
        )

    return None, f"unknown action kind {kind!r}"


@dataclass(frozen=True)
class ReplayVerification:
    replay_valid: bool
    errors: tuple[str, ...]
    final_hp: int
    max_hp: int
    hp_pool: int
    remaining_keys: dict[int, int]
    total_remaining_keys: int
    exp_monsters_killed: int
    seeds_collected: int
    bosses_defeated: list[str]
    victory: bool
    steps: int


def verify_challenge_solution(
    world: ChallengeMacroWorld,
    actions: Sequence[Any],
    *,
    claimed_metrics: Optional[Mapping[str, Any]] = None,
    blood_pool_fill_ratio: Optional[float] = None,
    enable_ability_door_pruning: bool = True,
) -> ReplayVerification:
    """Authoritative 10-check deterministic Python replay verifier (universal_rules + key_planner)."""
    ratio = _validate_blood_pool_fill_ratio(
        blood_pool_fill_ratio, world.blood_pool_fill_ratio
    )
    cur = _initial_py_state(world)
    init_level = cur.hero.level
    errors: list[str] = []

    for idx, act in enumerate(actions):
        if not isinstance(act, Mapping):
            errors.append(
                f"step {idx}: malformed action (expected mapping, got {type(act).__name__})"
            )
            break
        if act.get("kind") == "level_up":
            errors.append(f"step {idx}: mid-stage level_up is strictly forbidden")
            break
        nxt, err = _apply_py_action(
            world,
            cur,
            act,
            fill_ratio=ratio,
            enable_ability_door_pruning=enable_ability_door_pruning,
            strict_verify=True,
        )
        if err is not None or nxt is None:
            errors.append(f"step {idx} ({act.get('kind')}): {err}")
            break
        if nxt.hero.level != init_level:
            errors.append(
                f"step {idx}: mid-stage level-up violation ({init_level} -> {nxt.hero.level})"
            )
            break
        if nxt.hero.hp <= 0 or nxt.hero.hp_pool < 0 or nxt.hero.mp < 0 or nxt.hero.blood_point < 0:
            errors.append(
                f"step {idx}: invalid hero resources hp={nxt.hero.hp} pool={nxt.hero.hp_pool} mp={nxt.hero.mp} bp={nxt.hero.blood_point}"
            )
            break
        if any(k < 0 for k in nxt.keys):
            errors.append(f"step {idx}: negative keys {nxt.keys}")
            break
        cur = nxt

    rem_keys = {1: cur.keys[0], 2: cur.keys[1], 3: cur.keys[2], 4: cur.keys[3]}
    bosses_defeated = [
        m.name for m in world.monsters if m.is_boss and (cur.cleared_blockers & (1 << m.eid))
    ]

    if not errors and claimed_metrics is not None:
        total_rem_keys = sum(rem_keys.values())
        replayed_victory = cur.is_victory(world)
        checks = [
            ("remaining_hp", cur.hero.hp),
            ("max_hp", cur.hero.max_hp),
            ("hp_pool", cur.hero.hp_pool),
            ("exp_monsters_killed", cur.exp_monsters_killed),
            ("seeds_collected", cur.seeds_collected),
            ("total_remaining_keys", total_rem_keys),
        ]
        for field_name, replayed_val in checks:
            if field_name in claimed_metrics and claimed_metrics[field_name] is not None:
                cval, cerr = _safe_parse_int(claimed_metrics[field_name], field_name)
                if cerr is not None or cval is None:
                    errors.append(f"final metric malformed on {field_name}: {cerr}")
                elif cval != int(replayed_val):
                    errors.append(
                        f"final metric mismatch on {field_name}: claimed={cval}, replayed={replayed_val}"
                    )
        if "victory" in claimed_metrics and claimed_metrics["victory"] is not None:
            cvic = claimed_metrics["victory"]
            if not isinstance(cvic, bool):
                errors.append(f"final metric malformed on victory: expected bool, got {cvic!r}")
            elif cvic != replayed_victory:
                errors.append(
                    f"final metric mismatch on victory: claimed={cvic}, replayed={replayed_victory}"
                )
        if "bosses_defeated" in claimed_metrics and claimed_metrics["bosses_defeated"] is not None:
            cboss = claimed_metrics["bosses_defeated"]
            if not isinstance(cboss, (list, tuple)) or any(not isinstance(x, str) for x in cboss):
                errors.append(
                    f"final metric malformed on bosses_defeated: expected list[str], got {cboss!r}"
                )
            elif list(cboss) != bosses_defeated:
                errors.append(
                    f"final metric mismatch on bosses_defeated: claimed={list(cboss)}, replayed={bosses_defeated}"
                )
        if "remaining_keys" in claimed_metrics and claimed_metrics["remaining_keys"] is not None:
            rk_raw = claimed_metrics["remaining_keys"]
            if not isinstance(rk_raw, Mapping):
                errors.append(
                    f"final remaining_keys malformed: expected mapping, got {type(rk_raw).__name__}"
                )
            else:
                ck: dict[int, int] = {}
                rk_err: Optional[str] = None
                for k_raw, v_raw in rk_raw.items():
                    if isinstance(k_raw, bool):
                        rk_err = f"malformed remaining_keys key: bool not allowed ({k_raw!r})"
                        break
                    if isinstance(k_raw, int):
                        k_int = k_raw
                    elif isinstance(k_raw, str) and k_raw.isdigit():
                        k_int = int(k_raw)
                    else:
                        rk_err = f"malformed remaining_keys key: {k_raw!r}"
                        break
                    v_int, verr = _safe_parse_int(v_raw, f"remaining_keys[{k_raw!r}]")
                    if verr is not None or v_int is None:
                        rk_err = verr or f"malformed remaining_keys value for {k_raw!r}"
                        break
                    if k_int in ck:
                        rk_err = f"duplicate remaining_keys key {k_int}"
                        break
                    ck[k_int] = v_int
                if rk_err is not None:
                    errors.append(f"final remaining_keys malformed: {rk_err}")
                elif ck != rem_keys:
                    errors.append(
                        f"final remaining_keys mismatch: claimed={ck}, replayed={rem_keys}"
                    )

    valid = len(errors) == 0
    victory = valid and cur.is_victory(world)
    return ReplayVerification(
        replay_valid=valid,
        errors=tuple(errors),
        final_hp=cur.hero.hp,
        max_hp=cur.hero.max_hp,
        hp_pool=cur.hero.hp_pool,
        remaining_keys=rem_keys,
        total_remaining_keys=sum(rem_keys.values()),
        exp_monsters_killed=cur.exp_monsters_killed,
        seeds_collected=cur.seeds_collected,
        bosses_defeated=bosses_defeated,
        victory=victory,
        steps=len(cur.actions),
    )


# ---------------------------------------------------------------------------
# Pure-Python Parallel-Logic Beam & Pareto Solver (`solve_challenge_python`)
# ---------------------------------------------------------------------------


def _score_primary_py(world: ChallengeMacroWorld, s: _PyMacroState) -> float:
    vic = 1.0e12 if s.is_victory(world) else 0.0
    h = s.hero
    sw = world.soul_water_spec
    bp_hp_equiv = (h.blood_point + s.soul_solvent_count * sw.max_bp) * h.max_hp * sw.heal_pct
    eff_hp = float(h.hp + h.hp_pool) + bp_hp_equiv
    hp_unit = max(1000, world.initial_hero.max_hp) / 1000.0
    key_val = s.keys[0] * 1.0 + s.keys[1] * 2.4 + s.keys[2] * 4.0 + s.keys[3] * 3.5
    stat_power = h.atk * 55.0 + h.defense * 50.0 + h.mdef * 14.0 + h.spd * 24.0 + h.max_hp * 0.18
    progress = (
        s.exp_monsters_killed * 95.0
        + s.seeds_collected * 550.0
        + s.bosses_defeated_count * 2500.0
        + s.rooms_reached * 600.0
    )
    hp_score = (eff_hp / hp_unit) * 0.45 + (h.hp / hp_unit) * 0.15
    bp_bonus = (h.blood_point + s.soul_solvent_count * sw.max_bp) * 60.0
    return vic + progress + stat_power + hp_score + key_val * 110.0 + bp_bonus


def _score_room_explorer_py(world: ChallengeMacroWorld, s: _PyMacroState) -> float:
    return (
        _score_primary_py(world, s)
        + s.rooms_reached * 1400.0
        + s.seeds_collected * 800.0
        + s.bosses_defeated_count * 3000.0
    )


def _score_key_conserving_py(world: ChallengeMacroWorld, s: _PyMacroState) -> float:
    key_val = s.keys[0] * 1.0 + s.keys[1] * 3.0 + s.keys[2] * 5.5 + s.keys[3] * 5.0
    return _score_primary_py(world, s) + key_val * 580.0


def _score_hp_conserving_py(world: ChallengeMacroWorld, s: _PyMacroState) -> float:
    h = s.hero
    sw = world.soul_water_spec
    bp_hp_equiv = (h.blood_point + s.soul_solvent_count * sw.max_bp) * h.max_hp * sw.heal_pct
    eff_hp = float(h.hp + h.hp_pool) + bp_hp_equiv
    hp_unit = max(1000, world.initial_hero.max_hp) / 1000.0
    hp_bonus = (
        (eff_hp / hp_unit) * 2.2
        + h.mp * 28.0
        + len(s.damaged_monsters) * 260.0
    )
    return _score_primary_py(world, s) + hp_bonus


def _is_better_py(world: ChallengeMacroWorld, cand: _PyMacroState, best: _PyMacroState) -> bool:
    c_vic = cand.is_victory(world)
    b_vic = best.is_victory(world)
    if c_vic != b_vic:
        return c_vic
    if c_vic:
        c_res = (cand.hero.hp + cand.hero.hp_pool) + cand.total_keys() * 150
        b_res = (best.hero.hp + best.hero.hp_pool) + best.total_keys() * 150
        if c_res != b_res:
            return c_res > b_res
        return len(cand.actions) < len(best.actions)
    c_prog = (
        cand.bosses_defeated_count,
        cand.exp_monsters_killed,
        cand.seeds_collected,
        cand.rooms_reached,
    )
    b_prog = (
        best.bosses_defeated_count,
        best.exp_monsters_killed,
        best.seeds_collected,
        best.rooms_reached,
    )
    if c_prog != b_prog:
        return c_prog > b_prog
    c_eff = cand.hero.hp + cand.hero.hp_pool
    b_eff = best.hero.hp + best.hero.hp_pool
    if c_eff != b_eff:
        return c_eff > b_eff
    return cand.total_keys() > best.total_keys()


def _pareto_dominates_py(a: _PyMacroState, b: _PyMacroState) -> bool:
    ha, hb = a.hero, b.hero
    return (
        (ha.hp + ha.hp_pool) >= (hb.hp + hb.hp_pool)
        and ha.hp >= hb.hp
        and ha.max_hp >= hb.max_hp
        and ha.mp >= hb.mp
        and ha.atk >= hb.atk
        and ha.defense >= hb.defense
        and ha.mdef >= hb.mdef
        and ha.spd >= hb.spd
        and a.keys[0] >= b.keys[0]
        and a.keys[1] >= b.keys[1]
        and a.keys[2] >= b.keys[2]
        and a.keys[3] >= b.keys[3]
        and ha.blood_point >= hb.blood_point
        and a.soul_solvent_count >= b.soul_solvent_count
        and a.mana_core_refills >= b.mana_core_refills
    )


def _is_weiya_py(hero: HeroEffectiveStats, hp: int, max_hp: int) -> bool:
    thresh = hero.weiya_hp_threshold
    if abs(thresh - 0.50) <= 1e-9:
        return hp * 2 > max_hp
    return float(hp) > float(max_hp) * thresh


def _weiya_target_hp_py(hero: HeroEffectiveStats, max_hp: int) -> int:
    thresh = hero.weiya_hp_threshold
    if abs(thresh - 0.50) <= 1e-9:
        return (max_hp // 2) + 1
    return int(math.floor(max_hp * thresh)) + 1


def _compute_py_healable_hp_caps(
    world: ChallengeMacroWorld,
    state: _PyMacroState,
    free_eids: tuple[int, ...],
    fill_ratio: float,
) -> tuple[int, int, int]:
    h = state.hero
    pot_sum = 0
    if not world.has_blood_pool:
        de = state.done_events
        for feid in free_eids:
            if de & (1 << feid):
                continue
            nb = world.non_blocker_by_eid(feid)
            if isinstance(nb, CompiledConsumable) and nb.ctype == "HP":
                eff = int(math.floor(nb.value * h.hp_get_mult + 1e-9))
                if eff > 0:
                    pot_sum += eff
    fill_target = max(0, int(h.max_hp * max(0.0, min(1.0, fill_ratio))))
    upper_cap = fill_target if world.has_blood_pool else h.max_hp
    cap_no_bp = max(h.hp, min(upper_cap, h.hp + h.hp_pool + pot_sum))
    sw = world.soul_water_spec
    bp_total = h.blood_point + state.soul_solvent_count * sw.max_bp
    bp_add = bp_total * int(math.floor(h.max_hp * sw.heal_pct))
    cap_full = max(cap_no_bp, min(upper_cap, h.hp + h.hp_pool + pot_sum + bp_add))
    return pot_sum, cap_no_bp, cap_full


def _heal_py_to_target(
    world: ChallengeMacroWorld,
    state: _PyMacroState,
    target_hp: int,
    *,
    allow_bp: bool,
    fill_ratio: float,
    max_steps: int,
    enable_ability_door_pruning: bool,
) -> _PyMacroState:
    cur = state
    for _ in range(24):
        if cur.hero.hp >= target_hp or len(cur.actions) >= max_steps:
            break
        free_eids, _, _, _, _ = world.reachable_frontier(cur.cleared_blockers)
        h = cur.hero
        fill_target = max(0, int(h.max_hp * max(0.0, min(1.0, fill_ratio))))
        if h.hp_pool > 0 and h.hp < fill_target:
            nxt, _ = _apply_py_action(
                world, cur, {"kind": "blood_pool_heal"}, fill_ratio=fill_ratio, enable_ability_door_pruning=enable_ability_door_pruning
            )
            if nxt is not None:
                cur = nxt
                continue
        if not world.has_blood_pool and h.hp < h.max_hp:
            need = max(1, target_hp - h.hp)
            missing = max(1, h.max_hp - h.hp)
            best_fit: Optional[tuple[int, int, int, int]] = None
            de = cur.done_events
            for feid in free_eids:
                if de & (1 << feid):
                    continue
                nb = world.non_blocker_by_eid(feid)
                if isinstance(nb, CompiledConsumable) and nb.ctype == "HP":
                    eff = int(math.floor(nb.value * h.hp_get_mult + 1e-9))
                    if eff <= 0:
                        continue
                    gain = min(eff, missing)
                    ovf = max(0, eff - missing)
                    if gain >= need and ovf == 0:
                        key = (0, gain - need, 0, feid)
                    elif ovf == 0:
                        key = (1, -gain, 0, feid)
                    elif gain >= need:
                        key = (2, ovf, gain - need, feid)
                    else:
                        key = (3, ovf, -gain, feid)
                    if best_fit is None or key < best_fit:
                        best_fit = key
            if best_fit is not None:
                nxt, _ = _apply_py_action(
                    world, cur, {"kind": "pickup_hp", "eid": best_fit[3]}, fill_ratio=fill_ratio, enable_ability_door_pruning=enable_ability_door_pruning
                )
                if nxt is not None:
                    cur = nxt
                    continue
        if allow_bp and h.hp < fill_target:
            if h.blood_point > 0:
                nxt, _ = _apply_py_action(
                    world, cur, {"kind": "blood_heal"}, fill_ratio=fill_ratio, enable_ability_door_pruning=enable_ability_door_pruning
                )
                if nxt is not None:
                    cur = nxt
                    continue
            elif cur.soul_solvent_count > 0:
                nxt, _ = _apply_py_action(
                    world, cur, {"kind": "use_soul_solvent"}, fill_ratio=fill_ratio, enable_ability_door_pruning=enable_ability_door_pruning
                )
                if nxt is not None:
                    cur = nxt
                    continue
        break
    return cur


def _eval_py_battle_with_cap(
    world: ChallengeMacroWorld,
    state: _PyMacroState,
    rctx: _PyRoomCtx,
    eid: int,
    q_casts: int,
    cap_hp: int,
    use_weiya_preheal: bool,
    *,
    fill_ratio: float,
) -> Optional[tuple[int, int, bool]]:
    """Evaluate fight under healable-HP budget `cap_hp` (and optional 【威压】 pre-heal)."""
    m = world.monsters[eid]
    if m.is_unbeatable_melee or m.is_allied:
        return None
    h = state.hero
    dmg_dealt = state.get_damage_dealt(eid)
    res_hp = compute_crystal_res_hp(m.enemy_dict, rctx.uncollected_gem_totals)
    if q_casts == 0:
        if dmg_dealt is None:
            enemy_hp_arg: Optional[int] = None
        else:
            eff_max_hp = compute_effective_enemy_max_hp(
                m.enemy_dict,
                enemy_max_hp=m.base_max_hp,
                aura_max_hp_bonus=rctx.aura_max_hp_bonus,
                alive_remnants_on_map=rctx.alive_remnants,
                alive_constructs_on_map=rctx.alive_constructs,
                alive_water_on_map=rctx.alive_water,
                uncollected_gem_totals=rctx.uncollected_gem_totals,
            )
            cur_ehp = max(1, eff_max_hp - dmg_dealt)
            enemy_hp_arg = cur_ehp - res_hp
        loss = _sim_battle_cached_py(world, h, rctx, m, enemy_hp_arg, use_cache=True)
        if loss is None or cap_hp - loss <= 0:
            return None
        return (loss, loss, False)
    if (
        not h.has_blood_slash
        or h.mp < 2
        or m.has_immune_map_dmg
        or m.has_undying
        or ((m.has_mediocrity_evil or rctx.map_has_mediocrity_evil) and not h.has_mastered_awakening)
    ):
        return None
    eff_max_hp = compute_effective_enemy_max_hp(
        m.enemy_dict,
        enemy_max_hp=m.base_max_hp,
        aura_max_hp_bonus=rctx.aura_max_hp_bonus,
        alive_remnants_on_map=rctx.alive_remnants,
        alive_constructs_on_map=rctx.alive_constructs,
        alive_water_on_map=rctx.alive_water,
        uncollected_gem_totals=rctx.uncollected_gem_totals,
    )
    sim_ehp = eff_max_hp if dmg_dealt is None else max(1, eff_max_hp - dmg_dealt)
    w_target = _weiya_target_hp_py(h, h.max_hp)
    start_hp = h.hp
    weiya_needed_pre = use_weiya_preheal and not _is_weiya_py(h, h.hp, h.max_hp)
    if weiya_needed_pre:
        if cap_hp < w_target:
            return None
        start_hp = w_target
    sim_hp = start_hp
    sim_mp = h.mp
    sim_mc = state.mana_core_refills
    total_healed = 0
    ratio_clamped = max(0.0, min(1.0, float(fill_ratio)))
    fill_target = max(0, int(h.max_hp * ratio_clamped))
    for _cast_idx in range(q_casts):
        if sim_mp < 2:
            return None
        qdmg, qheal = _compute_q_values_fast(h, sim_hp, m)
        if qdmg <= 0:
            return None
        sim_ehp = max(0, sim_ehp - qdmg)
        if qheal > 0:
            eff_cap = sim_hp if sim_hp > fill_target else fill_target
            to_hp = eff_cap - sim_hp
            if qheal < to_hp:
                to_hp = qheal
            elif to_hp < 0:
                to_hp = 0
            total_healed += to_hp
            sim_hp += to_hp
        sim_mp, sim_mc = _apply_mp_delta_vals(sim_mp, h.max_mp, sim_mc, -2, True)
        if sim_ehp == 0:
            if _cast_idx + 1 < q_casts:
                return None
            need = w_target if weiya_needed_pre else 0
            return (-total_healed, need, use_weiya_preheal)
    rem_loss = _sim_battle_cached_py(world, h, rctx, m, sim_ehp - res_hp, use_cache=True)
    if rem_loss is None or max(cap_hp, sim_hp) - rem_loss <= 0:
        return None
    pre_hp_need = max(0, rem_loss - total_healed)
    raw_need = max(pre_hp_need, w_target) if weiya_needed_pre else pre_hp_need
    if raw_need >= cap_hp:
        return None
    return (rem_loss - total_healed, raw_need, use_weiya_preheal)


def _apply_battle_precomputed_py(
    world: ChallengeMacroWorld,
    state: _PyMacroState,
    front_doors: tuple[int, ...],
    rooms_cnt: int,
    eid: int,
    q_casts: int,
    loss: int,
    new_hp: int,
    new_pool: int,
    new_mp: int,
    mana_core: int,
    *,
    enable_ability_door_pruning: bool,
) -> _PyMacroState:
    m = world.monsters[eid]
    tracker = state.ability_tracker
    if enable_ability_door_pruning:
        openable = _openable_pure_ability_door_ids(world, state, front_doors)
        if openable:
            tracker = tracker.mark_skipped_after_combat(openable)
    hero = _clone_hero_fast(
        state.hero,
        hp=new_hp,
        hp_pool=new_pool,
        mp=new_mp,
        exp=state.hero.exp + m.exp,
        gold=state.hero.gold + m.gold,
    )
    acts = list(state.actions)
    kind = "battle_q" if q_casts > 0 else "battle"
    act_rec: dict[str, Any] = {
        "kind": kind,
        "eid": eid,
        "room_id": m.room_id,
        "pos": [m.pos[0], m.pos[1]],
        "enemy_name": m.name,
    }
    if q_casts > 0:
        act_rec["q_casts"] = q_casts
        act_rec["net_hp_loss"] = loss
    else:
        act_rec["hp_loss"] = loss
    acts.append(act_rec)
    nxt = _PyMacroState(
        hero=hero,
        keys=state.keys,
        soul_solvent_count=state.soul_solvent_count,
        mana_core_refills=mana_core,
        cleared_blockers=state.cleared_blockers | (1 << eid),
        done_events=state.done_events | (1 << eid),
        ability_tracker=tracker,
        damaged_monsters=state.with_damage_dealt(eid, None),
        exp_monsters_killed=state.exp_monsters_killed + (1 if m.is_exp_monster else 0),
        seeds_collected=state.seeds_collected,
        bosses_defeated_count=state.bosses_defeated_count + (1 if m.is_boss else 0),
        rooms_reached=rooms_cnt,
        exchange_dirs_mask=0,
        consecutive_exchanges=0,
        actions=acts,
    )
    _check_phase3_py(world, nxt)
    return nxt


def _close_free_only_py(
    world: ChallengeMacroWorld,
    state: _PyMacroState,
    *,
    fill_ratio: float,
    max_steps: int,
    enable_ability_door_pruning: bool,
) -> _PyMacroState:
    """Fast zero-combat closure: CollectFree + BloodPoolHeal + zero-overflow HP potion (C1 <= 70%)."""
    cur = state
    local_steps = 0
    while len(cur.actions) < max_steps and local_steps < 64:
        local_steps += 1
        free_eids, _, front_doors, rooms_cnt, _ = world.reachable_frontier(cur.cleared_blockers)
        cur.rooms_reached = rooms_cnt

        if _has_collectible_free_py(world, cur, free_eids, front_doors):
            nxt = _apply_collect_free_py(world, cur, fill_ratio=fill_ratio, record_action=True)
            if nxt is not None:
                cur = nxt
                continue

        fill_target = max(0, int(cur.hero.max_hp * max(0.0, min(1.0, fill_ratio))))
        if cur.hero.hp_pool > 0 and cur.hero.hp < fill_target:
            nxt, _ = _apply_py_action(
                world,
                cur,
                {"kind": "blood_pool_heal"},
                fill_ratio=fill_ratio,
                enable_ability_door_pruning=enable_ability_door_pruning,
            )
            if nxt is not None:
                cur = nxt
                continue

        if not world.has_blood_pool and cur.hero.hp * 2 <= cur.hero.max_hp:
            missing = cur.hero.max_hp - cur.hero.hp
            best_ovf0: Optional[tuple[int, int]] = None
            de = cur.done_events
            for feid in free_eids:
                if de & (1 << feid):
                    continue
                nb = world.non_blocker_by_eid(feid)
                if isinstance(nb, CompiledConsumable) and nb.ctype == "HP":
                    eff_val = int(math.floor(nb.value * cur.hero.hp_get_mult + 1e-9))
                    if 0 < eff_val <= missing:
                        if best_ovf0 is None or eff_val > best_ovf0[0] or (eff_val == best_ovf0[0] and feid < best_ovf0[1]):
                            best_ovf0 = (eff_val, feid)
            if best_ovf0 is not None:
                nxt, _ = _apply_py_action(
                    world,
                    cur,
                    {"kind": "pickup_hp", "eid": best_ovf0[1]},
                    fill_ratio=fill_ratio,
                    enable_ability_door_pruning=enable_ability_door_pruning,
                )
                if nxt is not None:
                    cur = nxt
                    continue

        break
    return cur


def _close_deterministic_py(
    world: ChallengeMacroWorld,
    state: _PyMacroState,
    *,
    fill_ratio: float,
    max_steps: int,
    enable_ability_door_pruning: bool,
) -> _PyMacroState:
    """Fast deterministic closure preserving dead-end 0-loss MP batteries and deferring protected remnants."""
    cur = state
    local_steps = 0
    while len(cur.actions) < max_steps and local_steps < 128:
        local_steps += 1
        cur = _close_free_only_py(
            world,
            cur,
            fill_ratio=fill_ratio,
            max_steps=max_steps,
            enable_ability_door_pruning=enable_ability_door_pruning,
        )
        if len(cur.actions) >= max_steps:
            break
        _, front_monsters, front_doors, rooms_cnt, _, visited = world.reachable_frontier_full(
            cur.cleared_blockers
        )
        cur.rooms_reached = rooms_cnt

        if _openable_pure_ability_door_ids(world, cur, front_doors):
            break

        fm_set = frozenset(front_monsters)
        fd_set = frozenset(front_doors)
        has_q_priority_frontier = cur.hero.has_blood_slash and any(
            not world.monsters[mid].is_unbeatable_melee
            and not world.monsters[mid].has_immune_map_dmg
            and not world.monsters[mid].has_undying
            and (
                world.monsters[mid].aura_max_hp_bonus > 0.0
                or world.monsters[mid].aura_atk_bonus > 0.0
                or world.monsters[mid].is_boss
                or world.monsters[mid].has_bone_harvest
            )
            for mid in front_monsters
        )

        room_ctxs: dict[int, _PyRoomCtx] = {}
        best_zero: Optional[tuple[float, int, int, int, int]] = None
        for meid in front_monsters:
            m = world.monsters[meid]
            if m.is_unbeatable_melee:
                continue
            rctx = room_ctxs.get(m.room_idx)
            if rctx is None:
                rctx = _compute_py_room_ctx(world, cur, m.room_idx)
                room_ctxs[m.room_idx] = rctx
            if m.is_remnant and not m.has_bone_harvest and rctx.bone_harvest_boss_alive:
                continue
            res = _eval_py_battle(world, cur, rctx, meid, 0, fill_ratio=fill_ratio)
            post_mp_nonneg = not (
                m.has_corrupt_heart and (rctx.ether_drain_active or m.has_ether_drain)
            )
            if res is not None and res[0] == 0 and post_mp_nonneg:
                is_aura_or_boss = (
                    m.aura_max_hp_bonus > 0.0 or m.aura_atk_bonus > 0.0 or m.is_boss
                )
                unlocks = is_aura_or_boss or world.blocker_unlocks_progress(
                    meid, cur.cleared_blockers, cur.done_events, visited, fm_set, fd_set
                )
                allow_dead_end = (not cur.hero.has_blood_slash) or (
                    has_q_priority_frontier and cur.hero.mp < cur.hero.max_mp
                )
                if not unlocks and not allow_dead_end:
                    continue
                uval = world.blocker_unlock_value(
                    meid, cur.cleared_blockers, cur.done_events, visited
                )
                prio = (
                    uval * 3.0
                    + (120.0 if unlocks else 0.0)
                    + (160.0 if (m.aura_max_hp_bonus > 0.0 or m.aura_atk_bonus > 0.0) else 0.0)
                    + (700.0 if m.is_boss else 0.0)
                    + (35.0 if m.is_exp_monster else 0.0)
                )
                if best_zero is None or prio > best_zero[0] or (prio == best_zero[0] and meid < best_zero[1]):
                    best_zero = (prio, meid, res[1], res[2], res[3], res[4])

        if best_zero is not None:
            _, meid, nhp, npool, nmp, nmc = best_zero
            cur = _apply_battle_precomputed_py(
                world,
                cur,
                front_doors,
                rooms_cnt,
                meid,
                0,
                0,
                nhp,
                npool,
                nmp,
                nmc,
                enable_ability_door_pruning=enable_ability_door_pruning,
            )
            continue

        break
    return cur


def _expand_py_state(
    world: ChallengeMacroWorld,
    state: _PyMacroState,
    *,
    fill_ratio: float,
    max_steps: int,
    enable_q_skill: bool,
    enable_ability_door_pruning: bool,
    max_branch_battles: int = 10,
    max_branch_doors: int = 12,
) -> tuple[list[_PyMacroState], int]:
    if len(state.actions) >= max_steps:
        return [], 0
    free_eids, front_monsters, front_doors, rooms_cnt, npc_ok, visited = (
        world.reachable_frontier_full(state.cleared_blockers)
    )
    fm_set = frozenset(front_monsters)
    fd_set = frozenset(front_doors)
    pruned = 0
    out: list[_PyMacroState] = []
    h = state.hero
    fill_target = max(0, int(h.max_hp * max(0.0, min(1.0, fill_ratio))))

    # 1. Frontier battles (single evaluation per candidate!)
    room_ctxs: dict[int, _PyRoomCtx] = {}
    battle_cands: list[tuple[float, int, int, int, int, int, int, int]] = []
    q_chip_cands: list[tuple[float, int]] = []
    has_lethal_frontier = False
    has_priority_q_target = False
    hp_unit = max(1000, world.initial_hero.max_hp) / 1000.0

    for meid in front_monsters:
        m = world.monsters[meid]
        if m.is_unbeatable_melee:
            continue
        rctx = room_ctxs.get(m.room_idx)
        if rctx is None:
            rctx = _compute_py_room_ctx(world, state, m.room_idx)
            room_ctxs[m.room_idx] = rctx

        unlock_val = world.blocker_unlock_value(
            meid, state.cleared_blockers, state.done_events, visited
        )
        is_aura = m.aura_max_hp_bonus > 0.0 or m.aura_atk_bonus > 0.0
        aura_bonus = 240.0 if is_aura else 0.0
        boss_bonus = 750.0 if m.is_boss else 0.0
        exp_bonus = 35.0 if m.is_exp_monster else 0.0
        remnant_pen = (
            -500.0 if (m.is_remnant and not m.has_bone_harvest and rctx.bone_harvest_boss_alive) else 0.0
        )
        is_priority_q = is_aura or m.is_boss or m.has_bone_harvest
        if is_priority_q and not m.has_immune_map_dmg and not m.has_undying:
            has_priority_q_target = True

        melee_res = _eval_py_battle(world, state, rctx, meid, 0, fill_ratio=fill_ratio)
        if melee_res is not None:
            loss, nhp, npool, nmp, nmc = melee_res
            prio = unlock_val * 3.5 + aura_bonus + boss_bonus + exp_bonus + remnant_pen - (loss / hp_unit) * 1.6
            unlocks = is_aura or m.is_boss or world.blocker_unlocks_progress(
                meid, state.cleared_blockers, state.done_events, visited, fm_set, fd_set
            )
            if loss == 0 and unlocks:
                prio += 260.0
            elif not unlocks and h.has_blood_slash:
                if has_priority_q_target and h.mp < h.max_mp - 1 and loss <= 250.0 * hp_unit:
                    prio += 320.0
                else:
                    prio -= 320.0
            battle_cands.append((prio, meid, 0, loss, nhp, npool, nmp, nmc))
        else:
            has_lethal_frontier = True

        if (
            enable_q_skill
            and h.has_blood_slash
            and h.mp >= 2
            and not m.has_immune_map_dmg
            and not m.has_undying
        ):
            max_q = min((h.mp + max(0, state.mana_core_refills) * 8) // 2, 5)
            melee_loss = melee_res[0] if melee_res is not None else 10**9
            mp_save_per_cast = int(
                (60.0 if h.mp >= h.max_mp - 1 else (170.0 if h.mp * 10 >= h.max_mp * 6 else 340.0))
                * hp_unit
            )
            mp_pen_per_cast = (mp_save_per_cast / hp_unit) * 0.85
            best_q: Optional[tuple[int, int, int, int, int, int]] = None
            for qc in range(1, max_q + 1):
                qres = _eval_py_battle(world, state, rctx, meid, qc, fill_ratio=fill_ratio)
                if qres is not None:
                    qnet, nhp, npool, nmp, nmc = qres
                    if (melee_res is None or (melee_loss - qnet) >= mp_save_per_cast * qc) and (
                        best_q is None or qnet < best_q[1]
                    ):
                        best_q = (qc, qnet, nhp, npool, nmp, nmc)
            if best_q is not None:
                qc, qnet, nhp, npool, nmp, nmc = best_q
                prio = (
                    unlock_val * 3.5
                    + aura_bonus
                    + boss_bonus
                    + exp_bonus
                    + remnant_pen
                    - (qnet / hp_unit) * 1.6
                    - qc * mp_pen_per_cast
                )
                battle_cands.append((prio, meid, qc, qnet, nhp, npool, nmp, nmc))
            high_loss_surv = melee_res is not None and melee_res[0] > min(250.0 * hp_unit, h.max_hp * 0.15)
            if (melee_res is None and (is_priority_q or unlock_val > 5.0)) or (high_loss_surv and is_priority_q):
                ch_bon = 300.0 if state.get_damage_dealt(meid) is not None else 0.0
                q_chip_cands.append((unlock_val * 2.0 + aura_bonus * 2.0 + boss_bonus + ch_bon, meid))

    battle_cands.sort(key=lambda x: (-x[0], x[1], x[2]))
    battles_taken = 0
    for _, eid, qc, loss, nhp, npool, nmp, nmc in battle_cands[:max_branch_battles]:
        nxt = _apply_battle_precomputed_py(
            world,
            state,
            front_doors,
            rooms_cnt,
            eid,
            qc,
            loss,
            nhp,
            npool,
            nmp,
            nmc,
            enable_ability_door_pruning=enable_ability_door_pruning,
        )
        out.append(nxt)
        battles_taken += 1

    if q_chip_cands:
        q_chip_cands.sort(key=lambda x: (-x[0], x[1]))
        for _, meid in q_chip_cands[:2]:
            nxt, _ = _apply_py_action(
                world,
                state,
                {"kind": "chip_q", "eid": meid},
                fill_ratio=fill_ratio,
                enable_ability_door_pruning=enable_ability_door_pruning,
            )
            if nxt is not None:
                out.append(nxt)

    # 2. Frontier doors (visited-aware + redundant loop-door pruning + symmetric cheaper-entry guard)
    door_cands: list[tuple[float, int, bool]] = []
    key_deficit = [0, 0, 0, 0]
    for deid in front_doors:
        d = world.door_by_eid(deid)
        if enable_ability_door_pruning and d.is_pure_ability_door and state.ability_tracker.is_pruned(d.door_id):
            pruned += 1
            continue
        if world.is_redundant_loop_door(deid, state.cleared_blockers, state.done_events, visited, fm_set, fd_set):
            continue
        has_cheaper_sym, cheaper_open_now = world.has_cheaper_symmetric_entry(
            deid, state, visited, fm_set, fd_set, enable_ability_door_pruning=enable_ability_door_pruning
        )
        if has_cheaper_sym and (cheaper_open_now or bool(battle_cands)):
            continue
        sym_pen = -8000.0 if has_cheaper_sym else (-900.0 if (d.is_symmetric_entry and d.key_item_id >= 2) else 0.0)
        unlock_val = world.blocker_unlock_value(deid, state.cleared_blockers, state.done_events, visited)
        prog_bonus = (320.0 if d.is_progression_door else 0.0) + (150.0 if d.is_key_pocket_door else 0.0)
        slot = d.key_item_id - 1
        if 0 <= slot < 4:
            if state.keys[slot] >= d.key_cost:
                key_pen = d.key_cost * (14.0 if d.key_item_id == 1 else 32.0 if d.key_item_id == 2 else 10.0 if d.key_item_id == 3 else 16.0)
                abil_bonus = 25.0 if d.is_pure_ability_door else 0.0
                door_cands.append((unlock_val * 2.5 + prog_bonus + abil_bonus - key_pen + sym_pen, deid, False))
            else:
                key_deficit[slot] = max(key_deficit[slot], d.key_cost - state.keys[slot])
                bp_ok, _ = world.can_open_door_with_bp_fast(
                    d.key_item_id, d.key_cost, h.blood_point
                )
                if bp_ok:
                    door_cands.append((unlock_val * 2.0 + prog_bonus - 50.0 + sym_pen, deid, True))

    door_cands.sort(key=lambda x: (-x[0], x[1]))
    for _, deid, use_bp in door_cands[:max_branch_doors]:
        nxt, _ = _apply_py_action(
            world,
            state,
            {"kind": "open_door", "eid": deid, "use_bp": use_bp},
            fill_ratio=fill_ratio,
            enable_ability_door_pruning=enable_ability_door_pruning,
        )
        if nxt is not None:
            out.append(nxt)

    # 3. HP potion pickup when !has_blood_pool (C1) — include 【威压】 lift option!
    pot_sum, _, _ = _compute_py_healable_hp_caps(world, state, free_eids, fill_ratio)
    weiya_need = (
        max(0, _weiya_target_hp_py(h, h.max_hp) - h.hp)
        if (h.has_blood_slash and not _is_weiya_py(h, h.hp, h.max_hp) and (has_priority_q_target or h.mp >= 2))
        else 0
    )
    if not world.has_blood_pool and h.hp < h.max_hp:
        missing = h.max_hp - h.hp
        best_fit: Optional[tuple[int, int, int]] = None
        biggest: Optional[tuple[int, int]] = None
        weiya_fit: Optional[tuple[int, int, int]] = None
        de = state.done_events
        for feid in free_eids:
            if de & (1 << feid):
                continue
            nb = world.non_blocker_by_eid(feid)
            if isinstance(nb, CompiledConsumable) and nb.ctype == "HP":
                eff_val = int(math.floor(nb.value * h.hp_get_mult + 1e-9))
                gain = min(eff_val, missing)
                overflow = max(0, eff_val - missing)
                key = (overflow, -gain, feid)
                if best_fit is None or key < best_fit:
                    best_fit = key
                if biggest is None or eff_val > biggest[0]:
                    biggest = (eff_val, feid)
                if weiya_need > 0 and gain >= weiya_need:
                    wkey = (overflow, gain - weiya_need, feid)
                    if weiya_fit is None or wkey < weiya_fit:
                        weiya_fit = wkey
        picked: list[int] = []
        if best_fit is not None:
            picked.append(best_fit[2])
        if weiya_fit is not None and weiya_fit[2] not in picked:
            picked.append(weiya_fit[2])
        if biggest is not None and biggest[1] not in picked:
            picked.append(biggest[1])
        for feid in picked:
            nxt, _ = _apply_py_action(
                world,
                state,
                {"kind": "pickup_hp", "eid": feid},
                fill_ratio=fill_ratio,
                enable_ability_door_pruning=enable_ability_door_pruning,
            )
            if nxt is not None:
                out.append(nxt)

    # 4. Blood heal & soul solvent — allow whenever free floor potions alone cannot reach fill_target!
    pots_insufficient = world.has_blood_pool or (h.hp + pot_sum < fill_target)
    need_bp_heal = (
        pots_insufficient
        and h.hp < fill_target
        and (
            not out
            or (battles_taken == 0 and has_lethal_frontier)
            or h.hp * 100 <= fill_target * 45
            or (has_priority_q_target and weiya_need > pot_sum)
        )
    )
    if need_bp_heal and h.blood_point > 0:
        nxt, _ = _apply_py_action(
            world,
            state,
            {"kind": "blood_heal"},
            fill_ratio=fill_ratio,
            enable_ability_door_pruning=enable_ability_door_pruning,
        )
        if nxt is not None:
            out.append(nxt)
    if need_bp_heal and state.soul_solvent_count > 0 and h.blood_point == 0:
        nxt, _ = _apply_py_action(
            world,
            state,
            {"kind": "use_soul_solvent"},
            fill_ratio=fill_ratio,
            enable_ability_door_pruning=enable_ability_door_pruning,
        )
        if nxt is not None:
            out.append(nxt)

    # 5. Per-map key exchange (C4/C6 ONLY when NPC reachable)
    if (
        world.key_exchange_policy.allows_arbitrary_exchange
        and npc_ok
        and state.consecutive_exchanges < 4
    ):
        for ridx, rule in enumerate(world.key_exchange_policy.rules):
            gslot = rule.give_key_id - 1
            rslot = (rule.recv_key_id - 1) if rule.recv_key_id is not None else -1
            if not (0 <= gslot < 4 and 0 <= rslot < 4):
                continue
            if state.keys[gslot] < rule.give_count or key_deficit[rslot] <= 0:
                continue
            rev_bit = rslot * 4 + gslot
            if state.exchange_dirs_mask & (1 << rev_bit):
                continue
            nxt, _ = _apply_py_action(
                world,
                state,
                {"kind": "key_exchange", "rule_idx": ridx},
                fill_ratio=fill_ratio,
                enable_ability_door_pruning=enable_ability_door_pruning,
            )
            if nxt is not None:
                out.append(nxt)

    closed_out = [
        _close_free_only_py(
            world,
            child,
            fill_ratio=fill_ratio,
            max_steps=max_steps,
            enable_ability_door_pruning=enable_ability_door_pruning,
        )
        for child in out
    ]
    return closed_out, pruned


_PY_ROLLOUT_POLICIES: tuple[tuple[float, float, float, int, bool, bool, bool, bool], ...] = (
    (2.0, 1.0, 300.0, 300, True, True, True, True),   # MP-conserving + early ability door
    (2.0, 1.0, 260.0, 35, True, False, True, True),   # balanced default
    (2.0, 1.5, 320.0, 250, True, False, True, True),  # MP-conserving balanced
    (3.5, 1.5, 320.0, 25, True, False, True, True),   # low-loss conservative
    (2.0, 2.5, 420.0, 350, True, False, True, True),  # MP-conserving + key-conserving
    (2.0, 3.5, 450.0, 25, True, False, True, True),   # ultra key-conserving
)


def _run_policy_rollout_py(
    world: ChallengeMacroWorld,
    start_state: _PyMacroState,
    policy: tuple[float, float, float, int, bool, bool, bool, bool],
    *,
    fill_ratio: float,
    max_steps: int,
    deadline: float,
    enable_q_skill: bool,
    enable_ability_door_pruning: bool,
) -> tuple[_PyMacroState, int, int]:
    loss_w, key_w, prog_bonus_w, q_save_min, chip_aura_first, open_abil_early, allow_bp_la, preserve_batt = policy
    cur = _close_deterministic_py(
        world,
        start_state,
        fill_ratio=fill_ratio,
        max_steps=max_steps,
        enable_ability_door_pruning=enable_ability_door_pruning,
    )
    best = cur
    expanded = 0
    pruned = 0
    hp_unit = max(1000, world.initial_hero.max_hp) / 1000.0

    while len(cur.actions) < max_steps and not cur.is_victory(world):
        if time.perf_counter() >= deadline:
            break
        expanded += 1
        free_eids, front_monsters, front_doors, rooms_cnt, npc_ok, visited = (
            world.reachable_frontier_full(cur.cleared_blockers)
        )
        cur.rooms_reached = rooms_cnt
        fm_set = frozenset(front_monsters)
        fd_set = frozenset(front_doors)
        h = cur.hero

        _, cap_hp_no_bp, cap_hp_full = _compute_py_healable_hp_caps(world, cur, free_eids, fill_ratio)
        use_bp_now = allow_bp_la and (h.max_hp >= world.initial_hero.max_hp * 2.2)
        cap_hp = cap_hp_full if use_bp_now else cap_hp_no_bp
        w_target = _weiya_target_hp_py(h, h.max_hp)
        can_weiya_no_bp = cap_hp_no_bp >= w_target
        mp_pair_val_hp = int(
            (65.0 if h.mp >= h.max_mp - 1 else (200.0 if h.mp * 10 >= h.max_mp * 6 else 420.0))
            * hp_unit
        )

        has_aura_or_boss_frontier = h.has_blood_slash and any(
            not world.monsters[mid].is_unbeatable_melee
            and not world.monsters[mid].has_immune_map_dmg
            and not world.monsters[mid].has_undying
            and (
                world.monsters[mid].aura_max_hp_bonus > 0.0
                or world.monsters[mid].aura_atk_bonus > 0.0
                or world.monsters[mid].is_boss
                or world.monsters[mid].has_bone_harvest
            )
            for mid in front_monsters
        )

        room_ctxs: dict[int, _PyRoomCtx] = {}
        best_choice: Optional[tuple[float, str, tuple[Any, ...]]] = None
        best_chip: Optional[tuple[float, int, bool]] = None
        key_deficit = [0, 0, 0, 0]

        # 1. Non-redundant affordable frontier doors (capped to top 14 on wide frontiers)
        door_pre: list[tuple[float, int, bool, bool]] = []
        for deid in front_doors:
            d = world.door_by_eid(deid)
            if enable_ability_door_pruning and d.is_pure_ability_door and cur.ability_tracker.is_pruned(d.door_id):
                pruned += 1
                continue
            if world.is_redundant_loop_door(deid, cur.cleared_blockers, cur.done_events, visited, fm_set, fd_set):
                continue
            slot = d.key_item_id - 1
            if 0 <= slot < 4:
                if cur.keys[slot] >= d.key_cost:
                    use_bp = False
                else:
                    key_deficit[slot] = max(key_deficit[slot], d.key_cost - cur.keys[slot])
                    bp_ok, _ = world.can_open_door_with_bp_fast(d.key_item_id, d.key_cost, h.blood_point)
                    if not bp_ok:
                        continue
                    use_bp = True
                has_cheaper_sym, cheaper_open_now = world.has_cheaper_symmetric_entry(
                    deid, cur, visited, fm_set, fd_set, enable_ability_door_pruning=enable_ability_door_pruning
                )
                if has_cheaper_sym and cheaper_open_now:
                    continue
                qu = world.blocker_unlock_value(deid, cur.cleared_blockers, cur.done_events, visited)
                psc = qu + (200.0 if d.is_progression_door else 0.0) + (-15000.0 if has_cheaper_sym else 0.0)
                door_pre.append((psc, deid, use_bp, has_cheaper_sym))
        if len(door_pre) > 14:
            door_pre.sort(key=lambda x: (-x[0], x[1]))
            door_pre = door_pre[:14]

        for _, deid, use_bp, has_cheaper_sym in door_pre:
            d = world.door_by_eid(deid)
            opened, _ = _apply_py_action(
                world,
                cur,
                {"kind": "open_door", "eid": deid, "use_bp": use_bp},
                fill_ratio=fill_ratio,
                enable_ability_door_pruning=enable_ability_door_pruning,
            )
            if opened is not None:
                after = _close_free_only_py(
                    world,
                    opened,
                    fill_ratio=fill_ratio,
                    max_steps=max_steps,
                    enable_ability_door_pruning=enable_ability_door_pruning,
                )
                delta_rooms = max(0, after.rooms_reached - cur.rooms_reached)
                delta_seeds = max(0, after.seeds_collected - cur.seeds_collected)
                delta_stats = (
                    (after.hero.atk - h.atk) * 55.0
                    + (after.hero.defense - h.defense) * 50.0
                    + (after.hero.mdef - h.mdef) * 14.0
                    + (after.hero.spd - h.spd) * 24.0
                    + (after.hero.max_hp - h.max_hp) * 0.16
                )
                net_key_val = (
                    (after.keys[0] - cur.keys[0]) * 65.0
                    + (after.keys[1] - cur.keys[1]) * 165.0
                    + (after.keys[2] - cur.keys[2]) * 60.0
                    + (after.keys[3] - cur.keys[3]) * 80.0
                )
                delta_solv = after.soul_solvent_count - cur.soul_solvent_count
                _, af_m, af_d, _, _ = world.reachable_frontier(after.cleared_blockers)
                new_m_eids = [mid for mid in af_m if mid not in fm_set]
                new_mobs = len(new_m_eids)
                new_doors = max(0, len(af_d) - len(front_doors))
                aura_unlock_bon = sum(
                    900.0
                    if (world.monsters[mid].is_boss or world.monsters[mid].aura_max_hp_bonus > 0.0 or world.monsters[mid].aura_atk_bonus > 0.0)
                    else (350.0 if world.monsters[mid].has_bone_harvest else 0.0)
                    for mid in new_m_eids
                )
                is_net_key_pos = (after.total_keys() - cur.total_keys()) >= 0
                is_useful_prog = (
                    delta_rooms > 0
                    or d.is_progression_door
                    or d.is_key_pocket_door
                    or is_net_key_pos
                    or delta_seeds > 0
                    or delta_solv > 0
                    or aura_unlock_bon > 0.0
                )
                pbon = (
                    prog_bonus_w * delta_rooms
                    if delta_rooms > 0
                    else (
                        280.0
                        if is_net_key_pos
                        else (
                            240.0
                            if d.is_key_pocket_door
                            else (prog_bonus_w * 0.65 if (d.is_progression_door and (new_mobs > 0 or new_doors > 0)) else 0.0)
                        )
                    )
                ) + (180.0 if (d.is_pure_ability_door and open_abil_early) else 0.0)
                if net_key_val < 0.0:
                    extra_de = (-260.0 * d.key_cost) if (not is_useful_prog and not open_abil_early) else 0.0
                    kpen = net_key_val * key_w + extra_de
                else:
                    kpen = net_key_val * 2.2
                sym_pen = -15000.0 if has_cheaper_sym else (-1200.0 if (d.is_symmetric_entry and d.key_item_id >= 2) else 0.0)
                sc = delta_stats + delta_seeds * 750.0 + delta_solv * 350.0 + aura_unlock_bon + pbon + kpen + new_mobs * 22.0 + new_doors * 14.0 + (-220.0 if use_bp else 0.0) + sym_pen
                if best_choice is None or sc > best_choice[0]:
                    best_choice = (sc, "door", (deid, use_bp))

        # 2. Frontier monsters under healable-HP lookahead + 【威压】 pre-heal + MP battery loop
        has_cheap_mp_battery = False
        mon_records: list[tuple[int, bool, Optional[tuple[int, int, bool]], Optional[tuple[int, int, int, bool]]]] = []
        for meid in front_monsters:
            m = world.monsters[meid]
            if m.is_unbeatable_melee:
                continue
            rctx = room_ctxs.get(m.room_idx)
            if rctx is None:
                rctx = _compute_py_room_ctx(world, cur, m.room_idx)
                room_ctxs[m.room_idx] = rctx
            is_aura = m.aura_max_hp_bonus > 0.0 or m.aura_atk_bonus > 0.0
            is_priority_q = (is_aura or m.is_boss or m.has_bone_harvest) and not m.has_immune_map_dmg and not m.has_undying
            melee_opt = _eval_py_battle_with_cap(world, cur, rctx, meid, 0, cap_hp, False, fill_ratio=fill_ratio)
            if melee_opt is not None:
                if (
                    not is_aura
                    and not m.is_boss
                    and not (m.is_remnant and not m.has_bone_harvest and rctx.bone_harvest_boss_alive)
                    and melee_opt[0] <= 180.0 * hp_unit
                ):
                    has_cheap_mp_battery = True

            q_opt: Optional[tuple[int, int, int, bool]] = None
            if enable_q_skill and h.has_blood_slash and h.mp >= 2 and not m.has_immune_map_dmg and not m.has_undying:
                max_q = min((h.mp + max(0, cur.mana_core_refills) * 8) // 2, 5)
                melee_loss = melee_opt[0] if melee_opt is not None else 10**9
                try_weiya = can_weiya_no_bp and not _is_weiya_py(h, h.hp, h.max_hp)
                eff_q_min = max(mp_pair_val_hp, int(q_save_min * hp_unit))
                for qc in range(1, max_q + 1):
                    for uw in ((False, True) if try_weiya else (False,)):
                        qres = _eval_py_battle_with_cap(world, cur, rctx, meid, qc, cap_hp, uw, fill_ratio=fill_ratio)
                        if qres is not None:
                            qnet, need_hp, used_w = qres
                            if (melee_opt is None or (melee_loss - qnet) >= eff_q_min * qc) and (
                                q_opt is None or qnet < q_opt[1]
                            ):
                                q_opt = (qc, qnet, need_hp, used_w)
            mon_records.append((meid, is_priority_q, melee_opt, q_opt))

        for meid, is_priority_q, melee_opt, q_opt in mon_records:
            m = world.monsters[meid]
            rctx = room_ctxs[m.room_idx]
            unlock_val = world.blocker_unlock_value(meid, cur.cleared_blockers, cur.done_events, visited)
            is_aura = m.aura_max_hp_bonus > 0.0 or m.aura_atk_bonus > 0.0
            aura_bonus = 550.0 if is_aura else 0.0
            boss_bonus = 1200.0 if m.is_boss else 0.0
            exp_bonus = 55.0 if m.is_exp_monster else 0.0
            is_protected_remnant = m.is_remnant and not m.has_bone_harvest and rctx.bone_harvest_boss_alive
            remnant_pen = -5000.0 if is_protected_remnant else 0.0
            unlocks = is_aura or m.is_boss or world.blocker_unlocks_progress(
                meid, cur.cleared_blockers, cur.done_events, visited, fm_set, fd_set
            )
            is_dead_end = (not unlocks) and unlock_val < 20.0

            if melee_opt is not None:
                loss, need_hp, _ = melee_opt
                aura_room_pen = -1200.0 if (not is_aura and rctx.aura_max_hp_bonus > 0.0 and (loss / hp_unit) > 300.0 and unlock_val < 120.0) else 0.0
                sc = unlock_val * 3.0 + aura_bonus + boss_bonus + exp_bonus + remnant_pen + aura_room_pen - (loss / hp_unit) * loss_w
                if loss == 0 and unlocks:
                    sc += 450.0
                if is_priority_q and has_cheap_mp_battery and loss > 550.0 * hp_unit:
                    sc -= 2500.0
                if is_dead_end and h.has_blood_slash and preserve_batt:
                    if has_aura_or_boss_frontier and h.mp < h.max_mp - 1 and loss <= 300.0 * hp_unit and not is_protected_remnant:
                        sc += 1800.0
                    else:
                        sc -= 8000.0
                if best_choice is None or sc > best_choice[0]:
                    best_choice = (sc, "battle", (meid, 0, need_hp, False, use_bp_now or is_aura or m.is_boss))

            if q_opt is not None:
                qc, qnet, need_hp, used_w = q_opt
                aura_room_pen_q = -1200.0 if (not is_aura and rctx.aura_max_hp_bonus > 0.0 and (qnet / hp_unit) > 300.0 and unlock_val < 120.0) else 0.0
                mp_pen = (mp_pair_val_hp / hp_unit) * 0.65 * min(loss_w, 2.5)
                sc = unlock_val * 3.0 + aura_bonus + boss_bonus + exp_bonus + remnant_pen + aura_room_pen_q - (qnet / hp_unit) * loss_w - qc * mp_pen
                if is_priority_q and has_cheap_mp_battery and qnet > 550.0 * hp_unit:
                    sc -= 2500.0
                if best_choice is None or sc > best_choice[0]:
                    best_choice = (sc, "battle", (meid, qc, need_hp, used_w, use_bp_now or is_aura or m.is_boss))

            if enable_q_skill and h.has_blood_slash and h.mp >= 2 and not m.has_immune_map_dmg and not m.has_undying:
                high_loss = melee_opt is None or melee_opt[0] > 250.0 * hp_unit
                if (melee_opt is None and q_opt is None) or (is_priority_q and high_loss):
                    already_ch = 600.0 if cur.get_damage_dealt(meid) is not None else 0.0
                    cprio = unlock_val * 2.0 + aura_bonus * 3.5 + boss_bonus * 1.5 + (900.0 if m.has_bone_harvest else 0.0) + already_ch
                    if best_chip is None or cprio > best_chip[0]:
                        best_chip = (cprio, meid, is_aura or m.is_boss)

        chosen_kind: Optional[str] = None
        chosen_payload: Any = None
        if chip_aura_first and h.mp >= 2 and best_chip is not None:
            _, ceid, allow_bp_w = best_chip
            cm = world.monsters[ceid]
            is_cm_aura = cm.aura_max_hp_bonus > 0.0 or cm.aura_atk_bonus > 0.0
            if (is_cm_aura or cm.is_boss or cm.has_bone_harvest) and (
                is_cm_aura or h.mp >= h.max_mp - 1 or best_choice is None
            ):
                chosen_kind, chosen_payload = "chip_q", (ceid, allow_bp_w)

        if chosen_kind is None and best_choice is not None:
            chosen_kind, chosen_payload = best_choice[1], best_choice[2]
        if chosen_kind is None and best_chip is not None:
            chosen_kind, chosen_payload = "chip_q", (best_chip[1], best_chip[2])
        if chosen_kind is None and not world.has_blood_pool and h.hp < h.max_hp:
            missing = h.max_hp - h.hp
            best_hp: Optional[tuple[int, int]] = None
            de = cur.done_events
            for feid in free_eids:
                if de & (1 << feid):
                    continue
                nb = world.non_blocker_by_eid(feid)
                if isinstance(nb, CompiledConsumable) and nb.ctype == "HP":
                    eff = int(math.floor(nb.value * h.hp_get_mult + 1e-9))
                    sc_hp = min(eff, missing)
                    if best_hp is None or sc_hp > best_hp[0]:
                        best_hp = (sc_hp, feid)
            if best_hp is not None:
                chosen_kind, chosen_payload = "direct", {"kind": "pickup_hp", "eid": best_hp[1]}
        if chosen_kind is None and world.key_exchange_policy.allows_arbitrary_exchange and npc_ok and cur.consecutive_exchanges < 4:
            for ridx, rule in enumerate(world.key_exchange_policy.rules):
                gs = rule.give_key_id - 1
                rs = (rule.recv_key_id - 1) if rule.recv_key_id is not None else -1
                if 0 <= gs < 4 and 0 <= rs < 4 and cur.keys[gs] >= rule.give_count and key_deficit[rs] > 0:
                    if not (cur.exchange_dirs_mask & (1 << (rs * 4 + gs))):
                        chosen_kind, chosen_payload = "direct", {"kind": "key_exchange", "rule_idx": ridx}
                        break
        fill_target = max(0, int(h.max_hp * max(0.0, min(1.0, fill_ratio))))
        if chosen_kind is None and h.hp < fill_target:
            if h.blood_point > 0:
                chosen_kind, chosen_payload = "direct", {"kind": "blood_heal"}
            elif cur.soul_solvent_count > 0:
                chosen_kind, chosen_payload = "direct", {"kind": "use_soul_solvent"}

        if chosen_kind is None:
            break

        if chosen_kind == "door":
            deid, use_bp = chosen_payload
            nxt, _ = _apply_py_action(
                world, cur, {"kind": "open_door", "eid": deid, "use_bp": use_bp}, fill_ratio=fill_ratio, enable_ability_door_pruning=enable_ability_door_pruning
            )
        elif chosen_kind == "battle":
            meid, qc, need_hp, use_w, allow_bp_b = chosen_payload
            prep = cur
            if use_w and not _is_weiya_py(prep.hero, prep.hero.hp, prep.hero.max_hp):
                prep = _heal_py_to_target(
                    world, prep, _weiya_target_hp_py(prep.hero, prep.hero.max_hp), allow_bp=False, fill_ratio=fill_ratio, max_steps=max_steps, enable_ability_door_pruning=enable_ability_door_pruning
                )
            if prep.hero.hp <= need_hp:
                prep = _heal_py_to_target(
                    world, prep, need_hp + 1, allow_bp=allow_bp_b, fill_ratio=fill_ratio, max_steps=max_steps, enable_ability_door_pruning=enable_ability_door_pruning
                )
            act = {"kind": "battle_q", "eid": meid, "q_casts": qc} if qc > 0 else {"kind": "battle", "eid": meid}
            nxt, _ = _apply_py_action(
                world, prep, act, fill_ratio=fill_ratio, enable_ability_door_pruning=enable_ability_door_pruning
            )
        elif chosen_kind == "chip_q":
            ceid, allow_bp_w = chosen_payload
            prep = cur
            if not _is_weiya_py(prep.hero, prep.hero.hp, prep.hero.max_hp):
                prep = _heal_py_to_target(
                    world, prep, _weiya_target_hp_py(prep.hero, prep.hero.max_hp), allow_bp=allow_bp_w, fill_ratio=fill_ratio, max_steps=max_steps, enable_ability_door_pruning=enable_ability_door_pruning
                )
            nxt, _ = _apply_py_action(
                world, prep, {"kind": "chip_q", "eid": ceid}, fill_ratio=fill_ratio, enable_ability_door_pruning=enable_ability_door_pruning
            )
        else:
            nxt, _ = _apply_py_action(
                world, cur, chosen_payload, fill_ratio=fill_ratio, enable_ability_door_pruning=enable_ability_door_pruning
            )

        if nxt is None:
            break
        cur = _close_deterministic_py(
            world,
            nxt,
            fill_ratio=fill_ratio,
            max_steps=max_steps,
            enable_ability_door_pruning=enable_ability_door_pruning,
        )
        if _is_better_py(world, cur, best):
            best = cur

    return best, expanded, pruned


def solve_challenge_python(
    map_id: str,
    *,
    beam_width: int = 48,
    max_steps: int = 1200,
    time_budget_s: float = 10.0,
    blood_pool_fill_ratio: Optional[float] = None,
    use_pareto: bool = True,
    enable_q_skill: bool = True,
    enable_ability_door_pruning: bool = True,
    db: Optional[ScarletDatabase] = None,
    **kwargs: Any,
) -> ChallengeSolveResult:
    """Solve a Challenge Mode campaign (`C1_Relic`..`C6_Juggernaut`) using pure-Python hybrid rollout + beam/Pareto search."""
    tb_py, _ = _normalize_time_budget_s(time_budget_s)
    world = compile_challenge_world(
        map_id, db=db, blood_pool_fill_ratio=blood_pool_fill_ratio
    )
    # Start search budget timer after world compilation (matching solve_challenge_rust)
    # so cold-start compilation never eats into Phase-1 rollouts or Phase-2 beam search.
    t0 = time.perf_counter()
    ratio = _validate_blood_pool_fill_ratio(
        blood_pool_fill_ratio, world.blood_pool_fill_ratio
    )
    beam_w = max(1, int(beam_width))
    steps_limit = max(1, int(max_steps))
    has_finite_budget = math.isfinite(tb_py) and tb_py > 0.0
    deadline = (t0 + tb_py) if has_finite_budget else float("inf")

    init = _close_deterministic_py(
        world,
        _initial_py_state(world),
        fill_ratio=ratio,
        max_steps=steps_limit,
        enable_ability_door_pruning=enable_ability_door_pruning,
    )
    best = init
    states_expanded = 0
    max_depth = 0
    pruned_late_ability_doors = 0

    # Phase 1: Multi-Policy Deep Rollouts (up to 45% of post-compile time budget,
    # leaving >=55% for Phase-2 beam search, with fair per-policy capping so no
    # single rollout can starve complementary policies under CPU contention).
    if not init.is_victory(world):
        p1_deadline = (
            min(deadline, t0 + tb_py * 0.45)
            if has_finite_budget
            else float("inf")
        )
        n_pols = len(_PY_ROLLOUT_POLICIES)
        for p_idx, pol in enumerate(_PY_ROLLOUT_POLICIES):
            now = time.perf_counter()
            if now >= p1_deadline:
                break
            if has_finite_budget and p_idx < n_pols - 1:
                pol_deadline = min(p1_deadline, now + (p1_deadline - now) * 0.55)
            else:
                pol_deadline = p1_deadline
            st, exp_c, pr_c = _run_policy_rollout_py(
                world,
                init,
                pol,
                fill_ratio=ratio,
                max_steps=steps_limit,
                deadline=pol_deadline,
                enable_q_skill=enable_q_skill,
                enable_ability_door_pruning=enable_ability_door_pruning,
            )
            states_expanded += exp_c
            pruned_late_ability_doors += pr_c
            max_depth = max(max_depth, len(st.actions))
            if _is_better_py(world, st, best):
                best = st

    # Phase 2: 4-Bucket Door-Diversified Pareto Beam Search
    beam: list[_PyMacroState] = [] if init.is_victory(world) else [init]

    for depth in range(1, steps_limit + 1):
        if time.perf_counter() >= deadline or not beam:
            break
        states_expanded += len(beam)
        max_depth = max(max_depth, depth)

        next_raw: list[_PyMacroState] = []
        for st in beam:
            if time.perf_counter() >= deadline:
                break
            children, pr = _expand_py_state(
                world,
                st,
                fill_ratio=ratio,
                max_steps=steps_limit,
                enable_q_skill=enable_q_skill,
                enable_ability_door_pruning=enable_ability_door_pruning,
            )
            pruned_late_ability_doors += pr
            next_raw.extend(children)

        if not next_raw:
            break

        for st in next_raw:
            if _is_better_py(world, st, best):
                best = st

        if use_pareto:
            buckets: dict[tuple[int, frozenset[str], int, int], list[_PyMacroState]] = {}
            for st in next_raw:
                rf = (1 if _is_weiya_py(st.hero, st.hero.hp, st.hero.max_hp) else 0) | (
                    2 if st.hero.hp * 2 < st.hero.max_hp else 0
                )
                bkey = (
                    st.cleared_blockers,
                    st.ability_tracker.declined_ability_doors,
                    rf,
                    len(st.damaged_monsters),
                )
                bkt = buckets.setdefault(bkey, [])
                if any(
                    ex.done_events == st.done_events
                    and ex.damaged_monsters == st.damaged_monsters
                    and _pareto_dominates_py(ex, st)
                    for ex in bkt
                ):
                    continue
                bkt[:] = [
                    ex
                    for ex in bkt
                    if not (
                        ex.done_events == st.done_events
                        and ex.damaged_monsters == st.damaged_monsters
                        and _pareto_dominates_py(st, ex)
                    )
                ]
                bkt.append(st)
            survivors = [s for bkt in buckets.values() for s in bkt]
        else:
            survivors = next_raw

        if len(survivors) > beam_w:
            door_shift = world.num_monsters
            scored = [
                (
                    i,
                    s.cleared_blockers >> door_shift,
                    (
                        _score_primary_py(world, s),
                        _score_key_conserving_py(world, s),
                        _score_room_explorer_py(world, s),
                        _score_hp_conserving_py(world, s),
                    ),
                )
                for i, s in enumerate(survivors)
            ]
            chosen: set[int] = set()
            door_counts: dict[int, int] = {}
            door_cap = max(2, beam_w // 12)
            q0 = max(1, (beam_w * 30) // 100)
            q1 = (beam_w * 25) // 100
            q2 = (beam_w * 25) // 100
            q3 = max(0, beam_w - q0 - q1 - q2)
            for b_idx, quota in enumerate((q0, q1, q2, q3)):
                if quota <= 0 or len(chosen) >= beam_w:
                    continue
                added = 0
                for idx, dmask, sc in sorted(scored, key=lambda x: (-x[2][b_idx], x[0])):
                    if added >= quota or len(chosen) >= beam_w:
                        break
                    if idx in chosen or door_counts.get(dmask, 0) >= door_cap:
                        continue
                    chosen.add(idx)
                    door_counts[dmask] = door_counts.get(dmask, 0) + 1
                    added += 1
            if len(chosen) < beam_w:
                for idx, _, _ in sorted(scored, key=lambda x: (-x[2][0], x[0])):
                    if len(chosen) >= beam_w:
                        break
                    chosen.add(idx)

            survivors = [survivors[i] for i in sorted(chosen)]

        survivors = [
            _close_deterministic_py(
                world,
                s,
                fill_ratio=ratio,
                max_steps=steps_limit,
                enable_ability_door_pruning=enable_ability_door_pruning,
            )
            for s in survivors
        ]
        for st in survivors:
            if _is_better_py(world, st, best):
                best = st
        beam = [s for s in survivors if not s.is_victory(world)]

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    claimed = {
        "remaining_hp": best.hero.hp,
        "max_hp": best.hero.max_hp,
        "hp_pool": best.hero.hp_pool,
        "remaining_keys": {1: best.keys[0], 2: best.keys[1], 3: best.keys[2], 4: best.keys[3]},
        "exp_monsters_killed": best.exp_monsters_killed,
        "seeds_collected": best.seeds_collected,
    }
    ver = verify_challenge_solution(
        world,
        best.actions,
        claimed_metrics=claimed,
        blood_pool_fill_ratio=ratio,
        enable_ability_door_pruning=enable_ability_door_pruning,
    )
    status = "CLEARED" if ver.victory else ("PARTIAL" if ver.replay_valid and ver.steps > 0 else "INFEASIBLE")

    return ChallengeSolveResult(
        map_id=world.map_id,
        backend="python",
        status=status,
        victory=ver.victory,
        replay_valid=ver.replay_valid,
        exp_monsters_killed=ver.exp_monsters_killed,
        exp_monsters_total=world.exp_monsters_total,
        seeds_collected=ver.seeds_collected,
        seeds_total=world.seeds_total,
        bosses_defeated=ver.bosses_defeated,
        remaining_hp=ver.final_hp,
        max_hp=ver.max_hp,
        hp_pool=ver.hp_pool,
        remaining_keys=ver.remaining_keys,
        total_remaining_keys=ver.total_remaining_keys,
        steps=ver.steps,
        states_expanded=states_expanded,
        max_depth=max_depth,
        elapsed_ms=elapsed_ms,
        actions=list(best.actions),
        pruned_late_ability_doors=pruned_late_ability_doors,
    )


def solve_challenge_rust(
    map_id: str,
    *,
    beam_width: int = 256,
    max_steps: int = 1200,
    time_budget_s: float = 10.0,
    blood_pool_fill_ratio: Optional[float] = None,
    use_pareto: bool = True,
    enable_q_skill: bool = True,
    enable_ability_door_pruning: bool = True,
    db: Optional[ScarletDatabase] = None,
    **kwargs: Any,
) -> ChallengeSolveResult:
    """Solve a Challenge Mode campaign (`C1_Relic`..`C6_Juggernaut`) using the Rust Rayon solver.

    Raises `RuntimeError` cleanly if `SCARLET_DISABLE_RUST=1` or `_rust_core` is unavailable.
    Every returned action sequence is independently verified by the authoritative Python replay verifier.
    """
    if not is_universal_rust_available():
        raise RuntimeError(
            "Rust universal Challenge solver unavailable (SCARLET_DISABLE_RUST=1 or _rust_core not built). "
            "Use solve_challenge(..., backend='auto') or solve_challenge_python(...) instead."
        )

    _normalize_time_budget_s(time_budget_s)
    t0 = time.perf_counter()
    world = compile_challenge_world(
        map_id, db=db, blood_pool_fill_ratio=blood_pool_fill_ratio
    )
    ratio = _validate_blood_pool_fill_ratio(
        blood_pool_fill_ratio, world.blood_pool_fill_ratio
    )
    problem = world.to_rust_problem_dict(
        beam_width=beam_width,
        max_steps=max_steps,
        time_budget_s=time_budget_s,
        use_pareto=use_pareto,
        enable_q_skill=enable_q_skill,
        enable_ability_door_pruning=enable_ability_door_pruning,
        blood_pool_fill_ratio=ratio,
    )
    raw_res = solve_challenge_macro_with_rust(problem)
    elapsed_ms = float(raw_res.get("elapsed_ms", (time.perf_counter() - t0) * 1000.0))

    actions = list(raw_res.get("actions") or ())
    claimed = {
        "remaining_hp": raw_res.get("remaining_hp"),
        "max_hp": raw_res.get("max_hp"),
        "hp_pool": raw_res.get("hp_pool"),
        "remaining_keys": raw_res.get("remaining_keys"),
        "total_remaining_keys": raw_res.get("total_remaining_keys"),
        "exp_monsters_killed": raw_res.get("exp_monsters_killed"),
        "seeds_collected": raw_res.get("seeds_collected"),
        "victory": raw_res.get("victory"),
        "bosses_defeated": raw_res.get("bosses_defeated"),
    }
    ver = verify_challenge_solution(
        world,
        actions,
        claimed_metrics=claimed,
        blood_pool_fill_ratio=ratio,
        enable_ability_door_pruning=enable_ability_door_pruning,
    )
    replay_ok = bool(ver.replay_valid and raw_res.get("rust_replay_valid", True))
    victory = bool(replay_ok and ver.victory)
    status = "CLEARED" if victory else ("PARTIAL" if replay_ok and ver.steps > 0 else "INFEASIBLE")

    return ChallengeSolveResult(
        map_id=world.map_id,
        backend="rust",
        status=status,
        victory=victory,
        replay_valid=replay_ok,
        exp_monsters_killed=ver.exp_monsters_killed,
        exp_monsters_total=world.exp_monsters_total,
        seeds_collected=ver.seeds_collected,
        seeds_total=world.seeds_total,
        bosses_defeated=ver.bosses_defeated,
        remaining_hp=ver.final_hp,
        max_hp=ver.max_hp,
        hp_pool=ver.hp_pool,
        remaining_keys=ver.remaining_keys,
        total_remaining_keys=ver.total_remaining_keys,
        steps=ver.steps,
        states_expanded=int(raw_res.get("states_expanded", 0)),
        max_depth=int(raw_res.get("max_depth", 0)),
        elapsed_ms=elapsed_ms,
        actions=actions,
        pruned_late_ability_doors=int(raw_res.get("pruned_late_ability_doors", 0)),
    )


def solve_challenge(
    map_id: str,
    *,
    backend: Literal["auto", "python", "rust"] = "auto",
    **kwargs: Any,
) -> ChallengeSolveResult:
    """Unified Challenge Mode solver dispatcher (`backend='auto'` picks Rust when available, else Python)."""
    if backend == "python":
        return solve_challenge_python(map_id, **kwargs)
    if backend == "rust":
        return solve_challenge_rust(map_id, **kwargs)
    if backend == "auto":
        if is_universal_rust_available():
            return solve_challenge_rust(map_id, **kwargs)
        return solve_challenge_python(map_id, **kwargs)
    raise ValueError(f"Unsupported backend {backend!r}; expected 'auto', 'python', or 'rust'")


def compare_python_vs_rust(
    map_ids: Sequence[str],
    *,
    beam_width: Optional[int] = None,
    python_beam_width: Optional[int] = None,
    rust_beam_width: Optional[int] = None,
    max_steps: int = 1200,
    time_budget_s: float = 10.0,
    **kwargs: Any,
) -> list[dict[str, Any]]:
    """Run Python and Rust solvers independently on the same Challenge maps and compare metrics."""
    py_beam = (
        int(python_beam_width)
        if python_beam_width is not None
        else (int(beam_width) if beam_width is not None else 48)
    )
    rs_beam = (
        int(rust_beam_width)
        if rust_beam_width is not None
        else (int(beam_width) if beam_width is not None else 256)
    )
    rows: list[dict[str, Any]] = []
    for mid in map_ids:
        canon = canonical_challenge_map_id(mid)
        py_res = solve_challenge_python(
            canon,
            beam_width=py_beam,
            max_steps=max_steps,
            time_budget_s=time_budget_s,
            **kwargs,
        )
        rs_res: Optional[ChallengeSolveResult] = None
        rs_error: Optional[str] = None
        if is_universal_rust_available():
            rs_res = solve_challenge_rust(
                canon,
                beam_width=rs_beam,
                max_steps=max_steps,
                time_budget_s=time_budget_s,
                **kwargs,
            )
        else:
            rs_error = "Rust backend unavailable (SCARLET_DISABLE_RUST=1 or _rust_core missing)"

        py_sps = (
            py_res.states_expanded / max(1e-6, py_res.elapsed_ms / 1000.0)
            if py_res.states_expanded > 0
            else 0.0
        )
        rs_sps = (
            rs_res.states_expanded / max(1e-6, rs_res.elapsed_ms / 1000.0)
            if rs_res is not None and rs_res.states_expanded > 0
            else 0.0
        )
        speedup = (rs_sps / py_sps) if (py_sps > 0.0 and rs_sps > 0.0) else None

        rows.append(
            {
                "map_id": canon,
                "python": {
                    **{k: v for k, v in py_res.to_dict().items() if k != "actions"},
                    "states_per_sec": round(py_sps, 1),
                },
                "rust": (
                    {
                        **{k: v for k, v in rs_res.to_dict().items() if k != "actions"},
                        "states_per_sec": round(rs_sps, 1),
                    }
                    if rs_res is not None
                    else None
                ),
                "rust_error": rs_error,
                "states_per_sec_speedup": round(speedup, 2) if speedup is not None else None,
                "both_replay_valid": bool(
                    py_res.replay_valid and (rs_res.replay_valid if rs_res is not None else False)
                ),
                "delta_exp_killed": (
                    rs_res.exp_monsters_killed - py_res.exp_monsters_killed
                    if rs_res is not None
                    else None
                ),
                "delta_effective_hp": (
                    (rs_res.remaining_hp + rs_res.hp_pool)
                    - (py_res.remaining_hp + py_res.hp_pool)
                    if rs_res is not None
                    else None
                ),
                "delta_total_keys": (
                    rs_res.total_remaining_keys - py_res.total_remaining_keys
                    if rs_res is not None
                    else None
                ),
            }
        )
    return rows


def format_comparison_markdown(rows: Sequence[dict[str, Any]]) -> str:
    """Format `compare_python_vs_rust` rows into a GitHub-flavored Markdown table."""
    lines = [
        "| Map | Backend | Status | EXP Killed | Seeds | Bosses | Remaining HP (+Pool) | Keys | Steps | States Expanded | States/s | Speedup | Pruned Abil Doors | Replay Valid |",
        "|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|:---:|",
    ]
    for row in rows:
        mid = row["map_id"]
        py = row["python"]
        rs = row.get("rust")
        lines.append(
            f"| `{mid}` | Python | `{py['status']}` | {py['exp_monsters_killed']}/{py['exp_monsters_total']} "
            f"| {py['seeds_collected']}/{py['seeds_total']} | {len(py['bosses_defeated'])} "
            f"| {py['remaining_hp']:,} (+{py['hp_pool']:,}) | {py['total_remaining_keys']} "
            f"| {py['steps']} | {py['states_expanded']:,} | {py['states_per_sec']:,.1f} | 1.00x "
            f"| {py['pruned_late_ability_doors']:,} | {'PASS' if py['replay_valid'] else 'FAIL'} |"
        )
        if rs is not None:
            sp = f"{row['states_per_sec_speedup']:.2f}x" if row.get("states_per_sec_speedup") else "N/A"
            lines.append(
                f"| `{mid}` | Rust | `{rs['status']}` | {rs['exp_monsters_killed']}/{rs['exp_monsters_total']} "
                f"| {rs['seeds_collected']}/{rs['seeds_total']} | {len(rs['bosses_defeated'])} "
                f"| {rs['remaining_hp']:,} (+{rs['hp_pool']:,}) | {rs['total_remaining_keys']} "
                f"| {rs['steps']} | {rs['states_expanded']:,} | {rs['states_per_sec']:,.1f} | **{sp}** "
                f"| {rs['pruned_late_ability_doors']:,} | {'PASS' if rs['replay_valid'] else 'FAIL'} |"
            )
    return "\n".join(lines) + "\n"


def run_challenge_cli(argv: Optional[Sequence[str]] = None) -> int:
    """CLI entrypoint for `python -m scarlet.challenge_solver`."""
    import argparse

    parser = argparse.ArgumentParser(
        description="Chronicle of Scarlet Challenge Mode (C1–C6) Python vs Rust Macro Solver"
    )
    parser.add_argument("--maps", nargs="+", default=["all"])
    parser.add_argument(
        "--backend", choices=("compare", "auto", "python", "rust"), default="compare"
    )
    parser.add_argument("--python-beam", type=int, default=32)
    parser.add_argument("--rust-beam", type=int, default=256)
    parser.add_argument("--max-steps", type=int, default=1200)
    parser.add_argument("--time-budget", type=float, default=10.0)
    parser.add_argument("--output-json", type=str, default="")
    parser.add_argument("--output-md", type=str, default="")
    args = parser.parse_args(argv)

    if len(args.maps) == 1 and args.maps[0].lower() == "all":
        map_ids = list(CHALLENGE_MAP_IDS)
    else:
        map_ids = [canonical_challenge_map_id(m) for m in args.maps]

    if args.backend == "compare":
        rows = compare_python_vs_rust(
            map_ids,
            python_beam_width=args.python_beam,
            rust_beam_width=args.rust_beam,
            max_steps=args.max_steps,
            time_budget_s=args.time_budget,
        )
        md = format_comparison_markdown(rows)
        print(md)
        payload: Any = {"mode": "compare", "results": rows}
    else:
        single_rows = []
        for mid in map_ids:
            bw = args.python_beam if args.backend == "python" else args.rust_beam
            res = solve_challenge(
                mid,
                backend=args.backend,
                beam_width=bw,
                max_steps=args.max_steps,
                time_budget_s=args.time_budget,
            )
            d = res.to_dict()
            d.pop("actions", None)
            single_rows.append(d)
            print(
                f"{mid:18s} [{res.backend:6s}] {res.status:8s} "
                f"EXP={res.exp_monsters_killed}/{res.exp_monsters_total} "
                f"Seeds={res.seeds_collected}/{res.seeds_total} "
                f"HP={res.remaining_hp}+{res.hp_pool} Keys={res.total_remaining_keys} "
                f"Steps={res.steps} Expanded={res.states_expanded} "
                f"Time={res.elapsed_ms:.1f}ms Replay={res.replay_valid}"
            )
        payload = {"mode": args.backend, "results": single_rows}
        md = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"

    if args.output_json:
        p = Path(args.output_json)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if args.output_md:
        p = Path(args.output_md)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(md, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(run_challenge_cli())


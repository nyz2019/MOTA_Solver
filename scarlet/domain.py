"""Evidence-aligned domain model for Chronicle of Scarlet solver & companion.

Design principles (aligned with verified HUD observations & solver contracts):
- Three-tier stats (`effective`, `base`, `base_cap`) without assuming `effective <= base_cap`
  or `effective >= base`.
- Fixed pre-campaign / Challenge Mode loadout (`FixedLoadout`): weapons, equipment,
  and talent choices are fixed before a run starts and parameterize overworld map skills
  (`Q`, `W`, `E`). No mid-run weapon swapping is assumed.
- Multi-event tiles/vertices (`0..n` events per location) with explicit activation,
  consumption, and priority ordering.
- First-class `UNKNOWN` status for any unverified rule or missing observation; missing
  HUD counters remain `None` rather than defaulting to `0`.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from typing import Any, Literal, Optional


TransitionStatus = Literal["LEGAL", "BLOCKED", "UNKNOWN"]
PlanStatus = Literal["OPTIMAL", "NO_PATH", "INCOMPLETE", "BLOCKED_BY_CONTEXT"]


def _freeze_mapping(mapping: Optional[dict[str, Any]]) -> tuple[tuple[str, Any], ...]:
    if not mapping:
        return ()
    return tuple(sorted((str(k), _freeze_value(v)) for k, v in mapping.items()))


def _freeze_value(value: Any) -> Any:
    if isinstance(value, dict):
        return _freeze_mapping(value)
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_value(v) for v in value)
    if isinstance(value, (set, frozenset)):
        return tuple(sorted(_freeze_value(v) for v in value))
    return value


@dataclass(frozen=True)
class StatTriple:
    """Three-tier attribute observed in Chronicle of Scarlet HUD panels.

    Real save screenshots confirm `effective` can exceed `base_cap` (e.g. ATK 640 > 450)
    or fall below `base` (e.g. DEF 147 < 173), so no inequality constraint is enforced.
    """

    effective: Optional[int] = None
    base: Optional[int] = None
    base_cap: Optional[int] = None

    def to_dict(self) -> dict[str, Optional[int]]:
        return {
            "effective": self.effective,
            "base": self.base,
            "base_cap": self.base_cap,
        }


@dataclass(frozen=True)
class ResourceBar:
    current: Optional[int] = None
    maximum: Optional[int] = None
    semantic: str = "unknown"

    def to_dict(self) -> dict[str, Any]:
        return {"current": self.current, "max": self.maximum, "semantic": self.semantic}


@dataclass(frozen=True)
class AuxGauge:
    """Third crimson gauge observed on late exploration HUDs (percent = 100 * value / hp_max)."""

    value: Optional[int] = None
    observed_percent: Optional[float] = None
    semantics: str = "unknown"

    def derived_percent(self, hp_max: Optional[int]) -> Optional[float]:
        if self.value is None or not hp_max:
            return None
        return round(100.0 * self.value / hp_max, 4)

    def to_dict(self) -> dict[str, Any]:
        return {
            "value": self.value,
            "observed_percent": self.observed_percent,
            "semantics": self.semantics,
        }


@dataclass(frozen=True)
class MapSkillSpec:
    """Specification of an overworld map skill (`Q`, `W`, or `E`) under a fixed loadout."""

    slot: Literal["Q", "W", "E"]
    name: str
    effect_kind: str  # e.g., "single_target_damage", "aoe_damage", "line_push", "unknown"
    mp_cost: Optional[int] = None
    icon_category: Optional[str] = None
    params: tuple[tuple[str, Any], ...] = ()

    @staticmethod
    def from_dict(data: dict[str, Any]) -> MapSkillSpec:
        return MapSkillSpec(
            slot=data["slot"],
            name=data.get("name", data["slot"]),
            effect_kind=data.get("effect_kind", "unknown"),
            mp_cost=data.get("mp_cost"),
            icon_category=data.get("icon_category"),
            params=_freeze_mapping(data.get("params")),
        )


@dataclass(frozen=True)
class FixedLoadout:
    """Pre-campaign / Challenge Mode immutable character, equipment, and talent loadout.

    Equipment and talents are chosen before entering a campaign or fixed by a
    Challenge Mode stage; they cannot be swapped mid-battle. Talents may alter
    the behavior of overworld map skills (`Q/W/E`).
    """

    character_id: str = "unknown"
    weapon_id: Optional[str] = None
    equipment_ids: tuple[str, ...] = ()
    talent_ids: tuple[str, ...] = ()
    map_skills: tuple[MapSkillSpec, ...] = ()
    fixed_for_run: bool = True

    def skill_for_slot(self, slot: str) -> Optional[MapSkillSpec]:
        for skill in self.map_skills:
            if skill.slot == slot:
                return skill
        return None


@dataclass(frozen=True)
class Location:
    region_id: str
    vertex_id: str
    x: Optional[int] = None
    y: Optional[int] = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"region_id": self.region_id, "vertex_id": self.vertex_id}
        if self.x is not None and self.y is not None:
            out["x"] = self.x
            out["y"] = self.y
        return out


@dataclass(frozen=True)
class EventSpec:
    """Static definition of an event attached to a tile/vertex (0..n events per location)."""

    id: str
    region_id: str
    vertex_id: str
    kind: str
    priority: int = 0
    once: bool = True
    requires: tuple[tuple[str, Any], ...] = ()
    effect: tuple[tuple[str, Any], ...] = ()
    evidence_ref: str = "unspecified"

    def requires_dict(self) -> dict[str, Any]:
        return dict(self.requires)

    def effect_dict(self) -> dict[str, Any]:
        return dict(self.effect)


@dataclass(frozen=True)
class EventState:
    """Mutable-via-copy runtime status of a single event."""

    id: str
    active: bool = True
    consumed: bool = False
    status: str = "available"
    vertex_id: Optional[str] = None
    values: tuple[tuple[str, Any], ...] = ()


@dataclass(frozen=True)
class ScarletAction:
    """Explicit action in the deterministic simulator."""

    kind: str  # move | transition_region | interact | pickup | open | battle | cast_map_skill | wait
    target: str
    skill_slot: Optional[str] = None
    direction: Optional[str] = None
    payload: tuple[tuple[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"kind": self.kind, "target": self.target}
        if self.skill_slot is not None:
            out["skill_slot"] = self.skill_slot
        if self.direction is not None:
            out["direction"] = self.direction
        if self.payload:
            out["payload"] = dict(self.payload)
        return out


@dataclass(frozen=True)
class ScarletState:
    """Normalized, immutable, hashable full logical state for planning & replay."""

    ruleset_id: str
    location: Location
    hp: ResourceBar
    second_bar: ResourceBar = field(default_factory=lambda: ResourceBar(None, None, "mp_candidate"))
    aux_gauge: Optional[AuxGauge] = None
    attack: StatTriple = field(default_factory=StatTriple)
    defense: StatTriple = field(default_factory=StatTriple)
    shield: StatTriple = field(default_factory=StatTriple)
    speed: StatTriple = field(default_factory=StatTriple)
    hp_max_stat: StatTriple = field(default_factory=StatTriple)
    key_a: Optional[int] = None
    key_b: Optional[int] = None
    key_c: Optional[int] = None
    flower_icon: Optional[int] = None
    inventory: tuple[tuple[str, int], ...] = ()
    loadout: FixedLoadout = field(default_factory=FixedLoadout)
    events: tuple[EventState, ...] = ()
    flags: tuple[tuple[str, Any], ...] = ()
    counters: tuple[tuple[str, int], ...] = ()
    timers: tuple[tuple[str, int], ...] = ()
    mode: str = "unknown"
    rng_state: Optional[str] = None
    completeness: str = "partial"

    def event_map(self) -> dict[str, EventState]:
        return {e.id: e for e in self.events}

    def consumed_event_ids(self) -> list[str]:
        return sorted(e.id for e in self.events if e.consumed)

    def with_events(self, updated: dict[str, EventState]) -> ScarletState:
        ordered = tuple(updated[k] for k in sorted(updated))
        return ScarletState(
            ruleset_id=self.ruleset_id,
            location=self.location,
            hp=self.hp,
            second_bar=self.second_bar,
            aux_gauge=self.aux_gauge,
            attack=self.attack,
            defense=self.defense,
            shield=self.shield,
            speed=self.speed,
            hp_max_stat=self.hp_max_stat,
            key_a=self.key_a,
            key_b=self.key_b,
            key_c=self.key_c,
            flower_icon=self.flower_icon,
            inventory=self.inventory,
            loadout=self.loadout,
            events=ordered,
            flags=self.flags,
            counters=self.counters,
            timers=self.timers,
            mode=self.mode,
            rng_state=self.rng_state,
            completeness=self.completeness,
        )

    def canonical_key(self) -> tuple[Any, ...]:
        """Full canonical logical key; distinguishes None (unknown) from 0."""
        return (
            self.ruleset_id,
            self.location,
            self.hp,
            self.second_bar,
            self.aux_gauge,
            self.attack,
            self.defense,
            self.shield,
            self.speed,
            self.hp_max_stat,
            self.key_a,
            self.key_b,
            self.key_c,
            self.flower_icon,
            tuple(sorted(self.inventory)),
            self.loadout,
            tuple(sorted(self.events, key=lambda e: e.id)),
            tuple(sorted(self.flags)),
            tuple(sorted(self.counters)),
            tuple(sorted(self.timers)),
            self.mode,
            self.rng_state,
        )

    def fingerprint(self) -> str:
        raw = json.dumps(repr(self.canonical_key()), ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:16]


@dataclass(frozen=True)
class WorldSpec:
    """Static world topology & event specification separated from dynamic state."""

    world_id: str
    ruleset_id: str
    region_id: str
    vertices: tuple[str, ...]
    edges: tuple[tuple[str, str], ...]
    goal_vertex: str
    event_specs: tuple[EventSpec, ...]
    initial_state: ScarletState
    description: str = ""
    evidence_level: str = "design"

    def outgoing(self, vertex_id: str) -> list[str]:
        return sorted(dst for src, dst in self.edges if src == vertex_id)

    def has_edge(self, src: str, dst: str) -> bool:
        return (src, dst) in self.edges

    def events_at(self, vertex_id: str) -> list[EventSpec]:
        return sorted(
            (e for e in self.event_specs if e.vertex_id == vertex_id),
            key=lambda e: (e.priority, e.id),
        )

    @staticmethod
    def from_toy_json(data: dict[str, Any]) -> WorldSpec:
        """Load a WorldSpec from the original toy_world.json contract."""
        region_id = data["region_id"]
        ruleset_id = data["ruleset_id"]
        init_raw = data["initial_state"]
        attrs = init_raw.get("attributes", {})

        def _stat(name: str) -> StatTriple:
            item = attrs.get(name, {})
            return StatTriple(
                effective=item.get("effective"),
                base=item.get("base"),
                base_cap=item.get("base_cap"),
            )

        event_specs = tuple(
            EventSpec(
                id=e["id"],
                region_id=region_id,
                vertex_id=e["vertex"],
                kind=next(
                    (ie["kind"] for ie in init_raw.get("events", []) if ie["id"] == e["id"]),
                    "event",
                ),
                priority=int(e.get("priority", 0)),
                once=bool(e.get("once", True)),
                requires=_freeze_mapping(e.get("requires")),
                effect=_freeze_mapping(e.get("effect")),
                evidence_ref=ruleset_id,
            )
            for e in data.get("event_specs", [])
        )
        event_states = tuple(
            sorted(
                (
                    EventState(
                        id=ie["id"],
                        active=bool(ie.get("active", True)),
                        consumed=bool(ie.get("consumed", False)),
                        status=str(ie.get("status", "available")),
                        vertex_id=ie.get("location", {}).get("vertex_id"),
                        values=_freeze_mapping(ie.get("values")),
                    )
                    for ie in init_raw.get("events", [])
                ),
                key=lambda ev: ev.id,
            )
        )
        hp_raw = init_raw["hp"]
        sb_raw = init_raw.get("second_bar", {})
        res_raw = init_raw.get("resources", {})
        loc_raw = init_raw["location"]

        initial = ScarletState(
            ruleset_id=ruleset_id,
            location=Location(region_id=loc_raw["region_id"], vertex_id=loc_raw["vertex_id"]),
            hp=ResourceBar(hp_raw.get("current"), hp_raw.get("max"), hp_raw.get("semantic", "health")),
            second_bar=ResourceBar(
                sb_raw.get("current"), sb_raw.get("max"), sb_raw.get("semantic", "unused_in_toy")
            ),
            aux_gauge=None,
            attack=_stat("attack"),
            defense=_stat("defense"),
            shield=_stat("shield"),
            speed=_stat("speed"),
            hp_max_stat=_stat("hp_max"),
            key_a=res_raw.get("key_a"),
            key_b=res_raw.get("key_b"),
            key_c=res_raw.get("key_c"),
            flower_icon=init_raw.get("other_counters", {}).get("flower_icon"),
            events=event_states,
            mode=init_raw.get("mode", "toy"),
            completeness=init_raw.get("completeness", "fully_known_for_ruleset"),
        )
        return WorldSpec(
            world_id=data.get("world_id", region_id),
            ruleset_id=ruleset_id,
            region_id=region_id,
            vertices=tuple(data["vertices"]),
            edges=tuple((e["from"], e["to"]) for e in data["edges"]),
            goal_vertex=data["goal_vertex"],
            event_specs=event_specs,
            initial_state=initial,
            description=data.get("description", ""),
            evidence_level=data.get("evidence_level", "design"),
        )


@dataclass(frozen=True)
class TransitionResult:
    """Output of `RuleSet.step(world, state, action)`."""

    status: TransitionStatus
    next_state: ScarletState
    cost: tuple[int, int] = (0, 0)  # (hp_loss, steps)
    effects: tuple[str, ...] = ()
    evidence_ids: tuple[str, ...] = ()
    uncertainty: Optional[str] = None


@dataclass(frozen=True)
class PlanResult:
    """Normalized planner output contract (never overclaims optimality)."""

    status: PlanStatus
    optimal_proven: bool
    model_scope: str
    ruleset_id: str
    initial_state_fingerprint: str
    objective: str
    path: tuple[str, ...]
    actions: tuple[ScarletAction, ...]
    cumulative_cost: tuple[int, int]
    final_state: Optional[ScarletState]
    expanded_count: int
    unknown_branch_count: int
    cutoff_reason: Optional[str]
    proof_assumptions: tuple[str, ...]
    replay_valid: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "optimal_proven": self.optimal_proven,
            "model_scope": self.model_scope,
            "ruleset_id": self.ruleset_id,
            "initial_state_fingerprint": self.initial_state_fingerprint,
            "objective": self.objective,
            "path": list(self.path),
            "actions": [a.to_dict() for a in self.actions],
            "hp_loss": self.cumulative_cost[0],
            "steps": self.cumulative_cost[1],
            "final_hp": self.final_state.hp.current if self.final_state else None,
            "final_key_a": self.final_state.key_a if self.final_state else None,
            "consumed_events": self.final_state.consumed_event_ids() if self.final_state else [],
            "expanded_count": self.expanded_count,
            "unknown_branch_count": self.unknown_branch_count,
            "cutoff_reason": self.cutoff_reason,
            "proof_assumptions": list(self.proof_assumptions),
            "replay_valid": self.replay_valid,
        }

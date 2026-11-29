"""Pluggable deterministic RuleSet interfaces for Chronicle of Scarlet.

Rules are strictly versioned and separated from the solver engine:
- `UnverifiedScarletRuleSet` returns `UNKNOWN` for unverified real-game battles,
  overworld map skills (`Q/W/E`), and overlapping events instead of guessing
  classic Magic Tower formulas.
- `ToyReferenceRuleSet` implements the complete, synthetic `toy-v1` contract for
  deterministic simulator, replay, and exact-planner verification.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import replace
from typing import Any, Optional

from .domain import (
    EventState,
    Location,
    ResourceBar,
    ScarletAction,
    ScarletState,
    TransitionResult,
    WorldSpec,
)


class RuleSet(ABC):
    """Pluggable rule engine contract consumed by the simulator & exact planner."""

    ruleset_id: str = "unspecified"
    verified: bool = False
    model_scope: str = "unspecified"
    proof_assumptions: tuple[str, ...] = ()

    @abstractmethod
    def enumerate_actions(self, world: WorldSpec, state: ScarletState) -> list[ScarletAction]:
        """Return candidate actions from `state` in deterministic order."""

    @abstractmethod
    def step(self, world: WorldSpec, state: ScarletState, action: ScarletAction) -> TransitionResult:
        """Apply `action` to `state` without mutating inputs; return LEGAL, BLOCKED, or UNKNOWN."""

    def preview_battle(self, state: ScarletState, enemy: dict[str, Any], options: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """Preview battle outcome; returns UNKNOWN unless overridden by a verified rule plugin."""
        return {
            "status": "UNKNOWN",
            "ruleset_id": self.ruleset_id,
            "reason": "battle formula not yet verified for this ruleset",
        }

    def resolve_map_skill(
        self,
        world: WorldSpec,
        state: ScarletState,
        slot: str,
        target: str,
        direction: Optional[str] = None,
    ) -> TransitionResult:
        """Resolve an overworld map skill (`Q`/`W`/`E`); defaults to UNKNOWN."""
        return TransitionResult(
            status="UNKNOWN",
            next_state=state,
            cost=(0, 0),
            uncertainty=f"overworld map skill {slot} rule not verified for ruleset {self.ruleset_id}",
        )


class UnverifiedScarletRuleSet(RuleSet):
    """Honest placeholder ruleset for Chronicle of Scarlet before P0 experiments are confirmed.

    Never substitutes classic Magic Tower damage formulas or mid-run weapon swapping.
    Any combat, map skill, or unverified event trigger yields `UNKNOWN` so the planner
    refuses to fabricate an optimal path.
    """

    ruleset_id = "scarlet-unverified-v0"
    verified = False
    model_scope = "unverified Chronicle of Scarlet placeholder (no guessed formulas)"
    proof_assumptions = ("real combat, map-skill, and event-ordering formulas unverified",)

    def enumerate_actions(self, world: WorldSpec, state: ScarletState) -> list[ScarletAction]:
        actions = [ScarletAction(kind="move", target=dst) for dst in world.outgoing(state.location.vertex_id)]
        for skill in state.loadout.map_skills:
            actions.append(ScarletAction(kind="cast_map_skill", target=state.location.vertex_id, skill_slot=skill.slot))
        return actions

    def step(self, world: WorldSpec, state: ScarletState, action: ScarletAction) -> TransitionResult:
        if action.kind == "cast_map_skill":
            return self.resolve_map_skill(
                world,
                state,
                action.skill_slot or "?",
                action.target,
                action.direction,
            )
        if action.kind != "move":
            return TransitionResult(
                status="UNKNOWN",
                next_state=state,
                cost=(0, 0),
                uncertainty=f"unverified action kind: {action.kind}",
            )
        if not world.has_edge(state.location.vertex_id, action.target):
            return TransitionResult(
                status="BLOCKED",
                next_state=state,
                cost=(0, 0),
                uncertainty=f"no edge from {state.location.vertex_id} to {action.target}",
            )
        active_events = [
            ev
            for ev in world.events_at(action.target)
            if (ev.id not in state.event_map()) or (state.event_map()[ev.id].active and not state.event_map()[ev.id].consumed)
        ]
        if active_events:
            return TransitionResult(
                status="UNKNOWN",
                next_state=state,
                cost=(0, 0),
                uncertainty=(
                    f"unverified event resolution at {action.target}: "
                    + ", ".join(ev.id for ev in active_events)
                ),
            )
        next_state = replace(
            state,
            location=Location(region_id=state.location.region_id, vertex_id=action.target),
        )
        return TransitionResult(
            status="LEGAL",
            next_state=next_state,
            cost=(0, 1),
            effects=(f"move:{state.location.vertex_id}->{action.target}",),
            evidence_ids=(self.ruleset_id,),
        )


class ToyReferenceRuleSet(RuleSet):
    """Complete deterministic synthetic ruleset matching `toy-v1` (toy_world.json).

    Contract:
    - Action: `move` from current vertex to an explicitly listed outgoing neighbor.
    - On arrival, active unconsumed events at the target vertex run in ascending priority.
    - Atomicity: evaluated on tentative state; if any requirement fails or HP <= 0 or key < 0,
      the entire action rolls back and returns `BLOCKED` with zero cost.
    - Consumed once-events become `consumed=True, active=False` (`status='open'` for doors,
      `'consumed'` otherwise) and are skipped on future visits.
    - Nonnegative cost: `(hp_loss, 1)` for every legal move.
    """

    ruleset_id = "toy-v1"
    verified = True
    model_scope = "complete toy-v1 synthetic rules only"
    proof_assumptions = (
        "finite state space",
        "complete deterministic toy-v1 transitions",
        "nonnegative additive edge costs (hp_loss >= 0, steps == 1)",
    )

    def enumerate_actions(self, world: WorldSpec, state: ScarletState) -> list[ScarletAction]:
        return [ScarletAction(kind="move", target=dst) for dst in world.outgoing(state.location.vertex_id)]

    def step(self, world: WorldSpec, state: ScarletState, action: ScarletAction) -> TransitionResult:
        if action.kind != "move":
            return TransitionResult(
                status="BLOCKED",
                next_state=state,
                cost=(0, 0),
                uncertainty=f"unsupported action kind in toy-v1: {action.kind}",
            )
        src = state.location.vertex_id
        dst = action.target
        if not world.has_edge(src, dst):
            return TransitionResult(status="BLOCKED", next_state=state, cost=(0, 0))
        if state.hp.current is None or state.key_a is None:
            return TransitionResult(
                status="UNKNOWN",
                next_state=state,
                cost=(0, 0),
                uncertainty="missing hp or key_a in state",
            )

        hp = state.hp.current
        key_a = state.key_a
        event_map = state.event_map()
        effects: list[str] = []

        for spec in world.events_at(dst):
            ev_state = event_map.get(spec.id)
            if ev_state is not None and (ev_state.consumed or not ev_state.active):
                continue

            req = spec.requires_dict()
            eff = spec.effect_dict()
            if key_a < int(req.get("key_a_at_least", 0)):
                return TransitionResult(status="BLOCKED", next_state=state, cost=(0, 0))
            if hp <= int(req.get("hp_strictly_greater_than", 0)):
                return TransitionResult(status="BLOCKED", next_state=state, cost=(0, 0))

            hp += int(eff.get("hp_delta", 0))
            key_a += int(eff.get("key_a_delta", 0))
            if hp <= 0 or key_a < 0:
                return TransitionResult(status="BLOCKED", next_state=state, cost=(0, 0))

            if spec.once:
                new_status = "open" if spec.kind == "door" else "consumed"
                event_map[spec.id] = EventState(
                    id=spec.id,
                    active=False,
                    consumed=True,
                    status=new_status,
                    vertex_id=dst,
                    values=ev_state.values if ev_state is not None else (),
                )
            effects.append(f"trigger:{spec.id}")

        hp_loss = state.hp.current - hp
        if hp_loss < 0:
            return TransitionResult(
                status="UNKNOWN",
                next_state=state,
                cost=(0, 0),
                uncertainty="negative hp_loss violates toy-v1 nonnegativity contract",
            )

        next_state = replace(
            state.with_events(event_map),
            location=Location(region_id=state.location.region_id, vertex_id=dst),
            hp=ResourceBar(current=hp, maximum=state.hp.maximum, semantic=state.hp.semantic),
            key_a=key_a,
        )
        return TransitionResult(
            status="LEGAL",
            next_state=next_state,
            cost=(hp_loss, 1),
            effects=tuple(effects),
            evidence_ids=(self.ruleset_id,),
        )

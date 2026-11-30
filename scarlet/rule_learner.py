"""Automated symbolic rule learner & holdout validator for Chronicle of Scarlet.

Consumes structured `transition_observations.json` collected by a local Windows
agent (or passive telemetry) and automatically fits/validates candidate formulas
for:
- Combat HP loss (ATK, DEF, Shield, Speed, turn order, floor/min-damage rules)
- Post-battle MP recovery (`mp_delta`)
- Overworld map skill (`Q/W/E`) MP cost and damage/effect patterns

Strict soundness contract:
- Uses train/holdout split; a candidate formula is promoted to `verified=True`
  ONLY when both training and holdout residuals are identically zero and minimum
  sample counts are met.
- Any unmatched or under-sampled rule remains `UNKNOWN` with an explicit residual
  report listing the failing observation IDs.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
from pathlib import Path
from typing import Any, Callable, Optional

from .domain import ScarletAction, ScarletState, TransitionResult, WorldSpec
from .rules import RuleSet


@dataclass(frozen=True)
class CombatCandidate:
    """Parameterized symbolic combat damage candidate."""

    model_id: str
    description: str
    shield_mode: str  # "none" | "per_enemy_hit" | "flat_once"
    speed_mode: str  # "hero_first" | "speed_initiative" | "speed_ratio_extra_hits"
    min_damage: int  # 0 or 1

    def predict_hp_loss(self, hero: dict[str, int], enemy: dict[str, int]) -> Optional[int]:
        """Predict HP lost by hero against enemy; returns None if hero cannot deal damage."""
        h_atk = int(hero["attack"])
        h_def = int(hero["defense"])
        h_shd = int(hero.get("shield", 0))
        h_spd = int(hero.get("speed", 1))

        e_hp = int(enemy["hp"])
        e_atk = int(enemy["attack"])
        e_def = int(enemy["defense"])
        e_spd = int(enemy.get("speed", 0))

        hero_hit = max(self.min_damage, h_atk - e_def) if h_atk > e_def else self.min_damage
        if hero_hit <= 0:
            return None

        if self.speed_mode == "speed_ratio_extra_hits" and e_spd > 0:
            hits_per_turn = max(1, h_spd // max(1, e_spd))
        else:
            hits_per_turn = 1

        hero_dmg_per_turn = hero_hit * hits_per_turn
        turns_to_kill = math.ceil(e_hp / hero_dmg_per_turn)

        if self.speed_mode == "speed_initiative" and e_spd > h_spd:
            enemy_attacks = turns_to_kill
        else:
            enemy_attacks = max(0, turns_to_kill - 1)

        raw_enemy_hit = max(0, e_atk - h_def)
        if self.shield_mode == "per_enemy_hit":
            net_enemy_hit = max(0, raw_enemy_hit - h_shd)
            return enemy_attacks * net_enemy_hit
        if self.shield_mode == "flat_once":
            return max(0, enemy_attacks * raw_enemy_hit - h_shd)
        return enemy_attacks * raw_enemy_hit


def default_combat_candidates() -> list[CombatCandidate]:
    """Generate the standard grid of interpretable symbolic combat hypotheses."""
    candidates: list[CombatCandidate] = []
    for shield_mode in ("none", "per_enemy_hit", "flat_once"):
        for speed_mode in ("hero_first", "speed_initiative", "speed_ratio_extra_hits"):
            for min_damage in (0, 1):
                cid = f"combat_shd-{shield_mode}_spd-{speed_mode}_min-{min_damage}"
                desc = (
                    f"shield={shield_mode}, speed={speed_mode}, min_hero_hit={min_damage}"
                )
                candidates.append(CombatCandidate(cid, desc, shield_mode, speed_mode, min_damage))
    return candidates


def _extract_battle_sample(obs: dict[str, Any]) -> Optional[dict[str, Any]]:
    action = obs.get("action", {})
    if action.get("kind") != "battle":
        return None
    before = obs.get("before", {})
    after = obs.get("after", {})
    enemy = obs.get("enemy") or action.get("enemy")
    if not isinstance(enemy, dict):
        return None
    try:
        hp_before = int(before["hp"]["current"])
        hp_after = int(after["hp"]["current"])
        attrs = before.get("attributes", {})
        hero = {
            "attack": int(attrs["attack"]["effective"]),
            "defense": int(attrs["defense"]["effective"]),
            "shield": int(attrs.get("shield", {}).get("effective", 0) or 0),
            "speed": int(attrs.get("speed", {}).get("effective", 1) or 1),
        }
        mp_before = before.get("second_bar", {}).get("current")
        mp_after = after.get("second_bar", {}).get("current")
        mp_delta = (int(mp_after) - int(mp_before)) if (mp_before is not None and mp_after is not None) else None
    except (KeyError, TypeError, ValueError):
        return None

    return {
        "observation_id": obs.get("observation_id", "unknown"),
        "hero": hero,
        "enemy": enemy,
        "actual_hp_loss": hp_before - hp_after,
        "mp_delta": mp_delta,
    }


def _eval_candidate(candidate: CombatCandidate, samples: list[dict[str, Any]]) -> dict[str, Any]:
    exact = 0
    abs_errors: list[int] = []
    mismatches: list[dict[str, Any]] = []
    for s in samples:
        pred = candidate.predict_hp_loss(s["hero"], s["enemy"])
        actual = s["actual_hp_loss"]
        if pred == actual:
            exact += 1
            abs_errors.append(0)
        else:
            err = abs(pred - actual) if pred is not None else 10**9
            abs_errors.append(err)
            mismatches.append({
                "observation_id": s["observation_id"],
                "predicted": pred,
                "actual": actual,
            })
    n = len(samples)
    return {
        "count": n,
        "exact_matches": exact,
        "exact_rate": round(exact / n, 4) if n else 0.0,
        "mae": round(sum(abs_errors) / n, 4) if n else None,
        "max_abs_error": max(abs_errors) if abs_errors else None,
        "mismatches": mismatches[:10],
    }


def fit_combat_rules(
    observations: list[dict[str, Any]],
    *,
    holdout_ratio: float = 0.25,
    min_total_samples: int = 4,
    candidates: Optional[list[CombatCandidate]] = None,
) -> dict[str, Any]:
    """Fit symbolic combat formulas on battle observations with strict holdout validation."""
    samples = [s for obs in observations if (s := _extract_battle_sample(obs)) is not None]
    if len(samples) < min_total_samples:
        return {
            "status": "INSUFFICIENT_SAMPLES",
            "verified": False,
            "sample_count": len(samples),
            "min_required": min_total_samples,
            "best_candidate": None,
            "leaderboard": [],
            "missing_experiments": ["E01", "E02", "E03"],
        }

    holdout_n = max(1, int(round(len(samples) * holdout_ratio)))
    train_samples = samples[:-holdout_n]
    holdout_samples = samples[-holdout_n:]

    pool = candidates or default_combat_candidates()
    scored = []
    for cand in pool:
        tr = _eval_candidate(cand, train_samples)
        ho = _eval_candidate(cand, holdout_samples)
        verified = (
            tr["exact_matches"] == tr["count"]
            and ho["exact_matches"] == ho["count"]
            and ho["count"] >= 1
        )
        scored.append({
            "model_id": cand.model_id,
            "description": cand.description,
            "candidate": cand,
            "verified": verified,
            "train": tr,
            "holdout": ho,
        })

    scored.sort(
        key=lambda r: (
            not r["verified"],
            -r["holdout"]["exact_rate"],
            -r["train"]["exact_rate"],
            r["holdout"]["max_abs_error"] if r["holdout"]["max_abs_error"] is not None else 10**9,
            r["model_id"],
        )
    )
    best = scored[0]
    verified_models = [r["model_id"] for r in scored if r["verified"]]
    return {
        "status": "VERIFIED" if best["verified"] else "UNVERIFIED_RESIDUALS",
        "verified": bool(best["verified"]),
        "sample_count": len(samples),
        "train_count": len(train_samples),
        "holdout_count": len(holdout_samples),
        "verified_model_ids": verified_models,
        "best_candidate": {k: v for k, v in best.items() if k != "candidate"},
        "best_candidate_obj": best["candidate"] if best["verified"] else None,
        "leaderboard": [{k: v for k, v in r.items() if k != "candidate"} for r in scored[:5]],
    }


def fit_mp_and_skill_rules(observations: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarize post-battle MP recovery and overworld Q/W/E map skill deltas from observations."""
    battle_mp_deltas: list[int] = []
    skill_summary: dict[str, list[dict[str, Any]]] = {}

    for obs in observations:
        action = obs.get("action", {})
        before = obs.get("before", {})
        after = obs.get("after", {})
        mp_b = before.get("second_bar", {}).get("current")
        mp_a = after.get("second_bar", {}).get("current")
        mp_delta = (int(mp_a) - int(mp_b)) if (mp_b is not None and mp_a is not None) else None

        if action.get("kind") == "battle" and mp_delta is not None:
            battle_mp_deltas.append(mp_delta)
        elif action.get("kind") == "cast_map_skill":
            slot = str(action.get("skill_slot", "UNKNOWN"))
            skill_summary.setdefault(slot, []).append({
                "observation_id": obs.get("observation_id"),
                "mp_delta": mp_delta,
                "effect_notes": obs.get("effect_notes"),
                "target_hp_delta": obs.get("target_hp_delta"),
                "pushed_tiles": obs.get("pushed_tiles"),
            })

    mp_consistent = len(battle_mp_deltas) >= 2 and len(set(battle_mp_deltas)) == 1
    return {
        "post_battle_mp_recovery": {
            "sample_count": len(battle_mp_deltas),
            "observed_deltas": sorted(set(battle_mp_deltas)),
            "constant_verified": mp_consistent,
            "value": battle_mp_deltas[0] if mp_consistent else None,
        },
        "map_skills": {
            slot: {
                "sample_count": len(rows),
                "observed_mp_costs": sorted({-r["mp_delta"] for r in rows if r["mp_delta"] is not None}),
                "samples": rows,
            }
            for slot, rows in sorted(skill_summary.items())
        },
    }


def analyze_observation_file(path: str | Path) -> dict[str, Any]:
    """Load a `transition_observations.json` bundle and run full automated rule fitting."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    observations = raw.get("observations", raw) if isinstance(raw, dict) else raw
    combat = fit_combat_rules(observations)
    mp_and_skills = fit_mp_and_skill_rules(observations)
    combat_serializable = {k: v for k, v in combat.items() if k != "best_candidate_obj"}
    return {
        "total_observations": len(observations),
        "combat_fit": combat_serializable,
        "mp_and_skills": mp_and_skills,
    }


class FittedCombatRuleSet(RuleSet):
    """Pluggable RuleSet wrapping a holdout-verified CombatCandidate."""

    def __init__(self, candidate: CombatCandidate, *, verified: bool = True):
        self.candidate = candidate
        self.ruleset_id = f"fitted:{candidate.model_id}"
        self.verified = verified
        self.model_scope = f"holdout-verified combat formula ({candidate.description})"
        self.proof_assumptions = (
            "combat formula matched 100% of train and holdout observations",
            "unobserved map/skill mechanics still return UNKNOWN",
        )

    def enumerate_actions(self, world: WorldSpec, state: ScarletState) -> list[ScarletAction]:
        return [ScarletAction(kind="move", target=dst) for dst in world.outgoing(state.location.vertex_id)]

    def preview_battle(
        self,
        state: ScarletState,
        enemy: dict[str, Any],
        options: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        if state.attack.effective is None or state.defense.effective is None:
            return {"status": "UNKNOWN", "reason": "missing hero effective attack/defense"}
        hero = {
            "attack": state.attack.effective,
            "defense": state.defense.effective,
            "shield": state.shield.effective or 0,
            "speed": state.speed.effective or 1,
        }
        loss = self.candidate.predict_hp_loss(hero, enemy)
        if loss is None:
            return {"status": "BLOCKED", "hp_loss": None, "reason": "cannot damage enemy"}
        return {
            "status": "LEGAL",
            "hp_loss": loss,
            "ruleset_id": self.ruleset_id,
            "verified": self.verified,
        }

    def step(self, world: WorldSpec, state: ScarletState, action: ScarletAction) -> TransitionResult:
        # Non-combat/map transitions remain UNKNOWN until map-level rules are also fitted.
        return TransitionResult(
            status="UNKNOWN",
            next_state=state,
            cost=(0, 0),
            uncertainty="FittedCombatRuleSet verifies battle preview only; map transitions require map rules.",
        )

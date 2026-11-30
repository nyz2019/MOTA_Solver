"""Context-gated local HTTP/JSON companion sidecar and CLI for Chronicle of Scarlet.

Integrates `ContextTracker` as a strict pre-gate before any route search:
- Never starts tower solving during story, dialogue, combat UI, menus, transitions,
  stale frames, mismatched windows, or unverified rulesets.
- Provides read-only userdata summary (`Config.cfg`, `PlayerHandBook.cfg`, `PlayerMerit.cfg`)
  and a synthetic `toy-v1` reference mode for offline verification.
"""
from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import time
from typing import Optional

from .context import ContextTracker, FrameCues, ProcessObservation, probe_windows_process
from .domain import (
    EventSpec,
    EventState,
    Location,
    ResourceBar,
    ScarletState,
    StatTriple,
    WorldSpec,
)
from .rules import RuleSet, ToyReferenceRuleSet, UnverifiedScarletRuleSet
from .solver import solve_exact
from .userdata import load_scarlet_userdata_summary

OVERLAY_HTML = Path(__file__).with_name("overlay.html")


def build_toy_reference_world() -> WorldSpec:
    """Build the original six-vertex `toy-v1` synthetic world for offline verification."""
    region_id = "original_labyrinth"
    ruleset_id = "toy-v1"
    event_specs = (
        EventSpec("key_cache", region_id, "K", "pickup", priority=10, once=True, requires=(), effect=(("hp_delta", 0), ("key_a_delta", 1)), evidence_ref=ruleset_id),
        EventSpec("door_a", region_id, "G", "door", priority=10, once=True, requires=(("key_a_at_least", 1),), effect=(("hp_delta", 0), ("key_a_delta", -1)), evidence_ref=ruleset_id),
        EventSpec("guard_small", region_id, "G", "battle", priority=20, once=True, requires=(("hp_strictly_greater_than", 2),), effect=(("hp_delta", -2), ("key_a_delta", 0)), evidence_ref=ruleset_id),
        EventSpec("guard_large", region_id, "H", "battle", priority=10, once=True, requires=(("hp_strictly_greater_than", 7),), effect=(("hp_delta", -7), ("key_a_delta", 0)), evidence_ref=ruleset_id),
    )
    event_states = tuple(
        sorted(
            (
                EventState("key_cache", active=True, consumed=False, status="available", vertex_id="K"),
                EventState("door_a", active=True, consumed=False, status="closed", vertex_id="G"),
                EventState("guard_small", active=True, consumed=False, status="available", vertex_id="G"),
                EventState("guard_large", active=True, consumed=False, status="available", vertex_id="H"),
            ),
            key=lambda e: e.id,
        )
    )
    initial = ScarletState(
        ruleset_id=ruleset_id,
        location=Location(region_id=region_id, vertex_id="S"),
        hp=ResourceBar(10, 10, "health"),
        second_bar=ResourceBar(0, 0, "unused_in_toy"),
        attack=StatTriple(1, 1, 1),
        defense=StatTriple(1, 1, 1),
        shield=StatTriple(0, 0, 0),
        speed=StatTriple(1, 1, 1),
        hp_max_stat=StatTriple(10, 10, 10),
        key_a=0,
        key_b=0,
        key_c=0,
        events=event_states,
        mode="toy",
        completeness="fully_known_for_ruleset",
    )
    return WorldSpec(
        world_id="original_labyrinth",
        ruleset_id=ruleset_id,
        region_id=region_id,
        vertices=("S", "J", "K", "G", "H", "X"),
        edges=(("S", "J"), ("J", "K"), ("K", "J"), ("J", "G"), ("G", "X"), ("J", "H"), ("H", "X")),
        goal_vertex="X",
        event_specs=event_specs,
        initial_state=initial,
        description="Completely original six-vertex directed graph for simulator/planner verification.",
        evidence_level="design",
    )


def plan_with_context_gate(
    tracker: ContextTracker,
    world: WorldSpec,
    ruleset: RuleSet,
    *,
    now_ms: int,
    world_state_complete: bool,
    objective: str = "min_hp_then_steps",
) -> dict:
    """Run exact planning ONLY when `ContextTracker.snapshot` allows solving."""
    snap = tracker.snapshot(
        now_ms,
        world_state_complete=world_state_complete,
        rule_model_verified=ruleset.verified,
    )
    if not snap["solver_allowed"]:
        return {
            "status": "BLOCKED_BY_CONTEXT",
            "optimal_proven": False,
            "context": snap,
            "plan": None,
        }
    plan = solve_exact(world, ruleset, objective=objective)
    return {
        "status": plan.status,
        "optimal_proven": plan.optimal_proven,
        "context": snap,
        "plan": plan.to_dict(),
    }


def make_scarlet_server(
    world: Optional[WorldSpec] = None,
    ruleset: Optional[RuleSet] = None,
    *,
    host: str = "127.0.0.1",
    port: int = 8766,
    frame_ttl_ms: int = 1500,
) -> ThreadingHTTPServer:
    """Create a context-gated local HTTP/JSON companion server."""
    active_world = world or build_toy_reference_world()
    active_ruleset: RuleSet = ruleset or UnverifiedScarletRuleSet()
    tracker = ContextTracker(frame_ttl_ms=frame_ttl_ms)

    def _now_ms() -> int:
        return int(time.monotonic() * 1000)

    class ScarletHandler(BaseHTTPRequestHandler):
        def _send_bytes(self, code: int, content_type: str, body: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, code: int, payload: dict) -> None:
            self._send_bytes(
                code,
                "application/json; charset=utf-8",
                json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            )

        def _read_json(self) -> Optional[dict]:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                data = json.loads(raw.decode("utf-8")) if raw.strip() else {}
            except json.JSONDecodeError as exc:
                self._send_json(400, {"error": str(exc)})
                return None
            if not isinstance(data, dict):
                self._send_json(400, {"error": "JSON body must be an object"})
                return None
            return data

        def do_OPTIONS(self) -> None:
            self._send_json(204, {})

        def do_GET(self) -> None:
            now_ms = _now_ms()
            if self.path in ("/", "/overlay.html"):
                if OVERLAY_HTML.is_file():
                    self._send_bytes(200, "text/html; charset=utf-8", OVERLAY_HTML.read_bytes())
                else:
                    self._send_json(404, {"error": "overlay_missing"})
                return
            if self.path == "/health":
                snap = tracker.snapshot(
                    now_ms,
                    world_state_complete=(active_world.initial_state.completeness == "fully_known_for_ruleset"),
                    rule_model_verified=active_ruleset.verified,
                )
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "world_id": active_world.world_id,
                        "ruleset_id": active_ruleset.ruleset_id,
                        "ruleset_verified": active_ruleset.verified,
                        "epoch": snap["epoch"],
                        "process_status": snap["process_status"],
                        "solver_allowed": snap["solver_allowed"],
                    },
                )
                return
            if self.path == "/api/scarlet/context":
                snap = tracker.snapshot(
                    now_ms,
                    world_state_complete=(active_world.initial_state.completeness == "fully_known_for_ruleset"),
                    rule_model_verified=active_ruleset.verified,
                )
                self._send_json(200, snap)
                return
            if self.path == "/api/scarlet/plan":
                result = plan_with_context_gate(
                    tracker,
                    active_world,
                    active_ruleset,
                    now_ms=now_ms,
                    world_state_complete=(active_world.initial_state.completeness == "fully_known_for_ruleset"),
                )
                self._send_json(200, result)
                return
            self._send_json(404, {"error": "not_found"})

        def do_POST(self) -> None:
            body = self._read_json()
            if body is None:
                return
            now_ms = int(body.get("observed_at_ms", _now_ms()))

            if self.path == "/api/scarlet/context/process":
                obs = ProcessObservation(
                    running=bool(body.get("running", False)),
                    image_name=body.get("image_name"),
                    pid=body.get("pid"),
                    session_token=body.get("session_token"),
                    window_matched=bool(body.get("window_matched", False)),
                    foreground=body.get("foreground"),
                )
                tracker.observe_process(obs)
                self._send_json(200, {"epoch": tracker.epoch, "process_status": tracker.snapshot(now_ms)["process_status"]})
                return

            if self.path == "/api/scarlet/context/log":
                line = str(body.get("line", ""))
                hint = tracker.ingest_log(line, now_ms)
                self._send_json(200, {"epoch": tracker.epoch, "accepted": hint is not None, "hint": hint})
                return

            if self.path == "/api/scarlet/context/frame":
                cues = FrameCues(
                    observed_at_ms=now_ms,
                    source_ref=str(body.get("source_ref", "frame")),
                    base_cap_panel=body.get("base_cap_panel"),
                    exploration_hud=body.get("exploration_hud"),
                    puzzle_map_cues=body.get("puzzle_map_cues"),
                    story_gate=body.get("story_gate"),
                    dialogue_ui=body.get("dialogue_ui"),
                    combat_ui=body.get("combat_ui"),
                    main_menu_ui=body.get("main_menu_ui"),
                    transition_ui=body.get("transition_ui"),
                    blocking_menu_ui=body.get("blocking_menu_ui"),
                    verification_source=body.get("verification_source"),
                    verified_activity=body.get("verified_activity"),
                    verified_chapter=body.get("verified_chapter"),
                    verified_story_checkpoint=body.get("verified_story_checkpoint"),
                    verified_mission_id=body.get("verified_mission_id"),
                    verified_region_id=body.get("verified_region_id"),
                )
                accepted = tracker.observe_frame(cues)
                self._send_json(
                    200,
                    {
                        "accepted": accepted,
                        "snapshot": tracker.snapshot(
                            now_ms,
                            world_state_complete=(active_world.initial_state.completeness == "fully_known_for_ruleset"),
                            rule_model_verified=active_ruleset.verified,
                        ),
                    },
                )
                return

            if self.path == "/api/scarlet/auto_step":
                from .vision import classify_hud_surface

                image_path = body.get("image_path")
                hud_info = None
                exploration_hud = body.get("exploration_hud")
                base_cap_panel = body.get("base_cap_panel")
                if image_path:
                    hud_info = classify_hud_surface(image_path)
                    exploration_hud = hud_info["exploration_hud"]
                    base_cap_panel = hud_info["base_cap_panel"]

                cues = FrameCues(
                    observed_at_ms=now_ms,
                    source_ref=str(body.get("source_ref", image_path or "auto_step")),
                    base_cap_panel=base_cap_panel,
                    exploration_hud=exploration_hud,
                    verification_source=body.get("verification_source"),
                    verified_activity=body.get("verified_activity"),
                    verified_region_id=body.get("verified_region_id"),
                )
                tracker.observe_frame(cues)
                result = plan_with_context_gate(
                    tracker,
                    active_world,
                    active_ruleset,
                    now_ms=now_ms,
                    world_state_complete=(active_world.initial_state.completeness == "fully_known_for_ruleset"),
                    objective=str(body.get("objective", "min_hp_then_steps")),
                )
                if hud_info is not None:
                    result["hud_surface"] = hud_info
                self._send_json(200, result)
                return

            self._send_json(404, {"error": "not_found"})

        def log_message(self, format, *args) -> None:
            return

    return ThreadingHTTPServer((host, port), ScarletHandler)


def main(argv: Optional[list[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="Chronicle of Scarlet context-gated companion & verifier CLI")
    parser.add_argument("--serve", action="store_true", help="Run local HTTP/JSON companion server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--userdata", help="Optional path to plaintext Godot userdata folder")
    parser.add_argument("--probe", action="store_true", help="Run read-only Windows process metadata probe")
    parser.add_argument("--toy-check", action="store_true", help="Run synthetic toy-v1 exact solver check")
    args = parser.parse_args(argv)

    if args.probe:
        print(json.dumps(probe_windows_process(), ensure_ascii=False, indent=2))
        return

    if args.userdata:
        print(json.dumps(load_scarlet_userdata_summary(args.userdata), ensure_ascii=False, indent=2))
        return

    if args.serve:
        server = make_scarlet_server(host=args.host, port=args.port)
        print(f"Scarlet context-gated companion listening on http://{args.host}:{args.port}")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
        return

    world = build_toy_reference_world()
    plan = solve_exact(world, ToyReferenceRuleSet(), objective="min_hp_then_steps")
    print(json.dumps(plan.to_dict(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

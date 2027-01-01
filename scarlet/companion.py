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
import os
from pathlib import Path
import time
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse

from .advisor import generate_tactical_advice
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
from .live_save import (
    DEFAULT_SCARLET_DB_DIR,
    KEY_ITEM_IDS,
    LiveSaveSnapshot,
    SaveCorruptOrIncompleteError,
    SaveError,
    SavePassphraseMissingError,
    ScarletDatabase,
    ScarletSaveWatcher,
    align_snapshot_to_database,
    default_user_config_path,
    load_scarlet_save_file,
    load_user_config,
    save_user_config,
)
from .rules import RuleSet, ToyReferenceRuleSet, UnverifiedScarletRuleSet
from .solver import solve_exact
from .userdata import load_scarlet_userdata_summary

OVERLAY_HTML = Path(__file__).with_name("overlay.html")
DEFAULT_SCARLET_PORT = 18766

_MAP_CONSUMABLE_LABELS = {
    "HP": "血瓶",
    "MP": "蓝瓶",
    "HPMAX": "最大生命",
    "MPMAX": "最大魔力",
    "ATK": "攻击宝石",
    "DEF": "防御宝石",
    "MDEF": "护盾宝石",
    "SPD": "速度宝石",
    "ALL": "全属性宝石",
    "GOLD": "金币",
}


def _event_pos(ev: dict[str, Any]) -> Optional[list[int]]:
    p = ev.get("live_pos") or ev.get("pos")
    if isinstance(p, (list, tuple)) and len(p) == 2:
        return [int(p[0]), int(p[1])]
    return None


def build_room_map_payload(residual: Any, db: ScarletDatabase) -> Optional[dict[str, Any]]:
    """Build a compact JSON-serializable room minimap payload from a residual state."""
    room = getattr(residual, "current_room", None)
    if room is None or not getattr(residual, "level_file", None):
        return None
    try:
        lvl = db.load_level(residual.level_file)
    except OSError:
        return None
    static_room = (lvl.get("rooms") or {}).get(room.room_id) or {}
    monsters: list[dict[str, Any]] = []
    for m in room.monsters:
        pos = _event_pos(m)
        if pos is not None:
            monsters.append(
                {
                    "pos": pos,
                    "name": str(m.get("name") or m.get("enemy_id") or m.get("event") or "怪物"),
                    "id": m.get("enemy_id"),
                }
            )
    pickups: list[dict[str, Any]] = []
    for c in room.consumables:
        pos = _event_pos(c)
        if pos is not None:
            ctype = str(c.get("type") or "")
            clabel = _MAP_CONSUMABLE_LABELS.get(ctype, ctype or "补给")
            cval = c.get("value")
            cname = f"{clabel}+{cval}" if cval not in (None, "") else clabel
            pickups.append({"pos": pos, "name": cname, "kind": "consumable"})
    for it in room.items:
        pos = _event_pos(it)
        if pos is not None:
            pickups.append(
                {
                    "pos": pos,
                    "name": str(it.get("name") or it.get("event") or "道具"),
                    "kind": "item",
                    "is_seed": bool(it.get("is_ability_seed")),
                }
            )
    doors: list[dict[str, Any]] = []
    for d in room.doors:
        pos = _event_pos(d)
        if pos is not None:
            cid = str(d.get("check_item_id") or "")
            dcolor = KEY_ITEM_IDS.get(cid) or str(d.get("color") or d.get("door_type") or "generic")
            doors.append(
                {
                    "pos": pos,
                    "name": str(d.get("check_item_name") or d.get("name") or d.get("event") or "门"),
                    "color": dcolor,
                }
            )
    teleports: list[dict[str, Any]] = []
    for t in room.teleports:
        pos = _event_pos(t)
        if pos is not None:
            teleports.append(
                {
                    "pos": pos,
                    "target_room": str(t.get("target_map") or t.get("to_map") or ""),
                }
            )
    return {
        "room_id": room.room_id,
        "map_name": room.map_name,
        "width": int(room.width or static_room.get("width", 25)),
        "height": int(room.height or static_room.get("height", 15)),
        "hero_pos": [int(residual.snapshot.pos[0]), int(residual.snapshot.pos[1])],
        "walls": [[int(c[0]), int(c[1])] for c in static_room.get("wall_cells", ()) if len(c) == 2],
        "water": [[int(c[0]), int(c[1])] for c in static_room.get("water_cells", ()) if len(c) == 2],
        "monsters": monsters,
        "pickups": pickups,
        "doors": doors,
        "teleports": teleports,
    }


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


def bind_scarlet_server(
    host: str = "127.0.0.1",
    port: int = DEFAULT_SCARLET_PORT,
    *,
    fallback_ports: Optional[list[int]] = None,
    **kwargs: Any,
) -> tuple[ThreadingHTTPServer, int, bool]:
    """Bind the Scarlet HTTP server with automatic fallback on blocked/busy ports."""
    raw_candidates = [int(port)] + list(
        fallback_ports if fallback_ports is not None else [*range(18766, 18786), 0]
    )
    candidates: list[int] = []
    seen: set[int] = set()
    for cand in raw_candidates:
        if cand not in seen:
            seen.add(cand)
            candidates.append(cand)

    last_exc: Optional[OSError] = None
    for cand in candidates:
        try:
            server = make_scarlet_server(host=host, port=cand, **kwargs)
            actual_port = int(server.server_address[1])
            return server, actual_port, (actual_port != int(port))
        except (PermissionError, OSError) as exc:
            last_exc = exc
    assert last_exc is not None
    raise last_exc


def make_scarlet_server(
    world: Optional[WorldSpec] = None,
    ruleset: Optional[RuleSet] = None,
    *,
    host: str = "127.0.0.1",
    port: int = 8766,
    frame_ttl_ms: int = 1500,
    userdata_dir: Optional[str | Path] = None,
    save_passphrase: Optional[str] = None,
    db_dir: Optional[str | Path] = None,
    default_top_k: int = 5,
    config_path: Optional[str | Path] = None,
    use_user_config: bool = False,
    window_controller: Optional[Any] = None,
    discovered_userdata_dirs: Optional[list[str]] = None,
) -> ThreadingHTTPServer:
    """Create a context-gated local HTTP/JSON companion server with live save advisor."""
    active_world = world or build_toy_reference_world()
    active_ruleset: RuleSet = ruleset or UnverifiedScarletRuleSet()
    tracker = ContextTracker(frame_ttl_ms=frame_ttl_ms)

    persist_enabled = bool(use_user_config or config_path is not None)
    resolved_config_path = Path(config_path) if config_path is not None else default_user_config_path()
    user_cfg = load_user_config(resolved_config_path) if persist_enabled else {}

    cfg_userdata = user_cfg.get("userdata_dir") if isinstance(user_cfg.get("userdata_dir"), str) else None
    resolved_userdata: Optional[str] = (
        str(userdata_dir)
        if userdata_dir
        else (os.environ.get("MOTA_SCARLET_USERDATA_DIR") or (cfg_userdata if cfg_userdata and Path(cfg_userdata).is_dir() else None))
    )
    resolved_db_dir = Path(db_dir) if db_dir else DEFAULT_SCARLET_DB_DIR

    def _resolve_initial_passphrase() -> tuple[Optional[str], str]:
        if save_passphrase:
            return save_passphrase, "arg"
        for env_key in ("MOTA_SCARLET_SAVE_PASS", "SCARLET_SAVE_PASS"):
            val = os.environ.get(env_key)
            if val:
                return val, "env"
        env_cfg = os.environ.get("MOTA_SCARLET_CONFIG")
        if env_cfg and Path(env_cfg).is_file():
            ecfg = load_user_config(env_cfg)
            val = ecfg.get("save_passphrase") or ecfg.get("save_pass")
            if isinstance(val, str) and val:
                return val, "env_config"
        val = user_cfg.get("save_passphrase") or user_cfg.get("save_pass")
        if isinstance(val, str) and val:
            return val, "user_config"
        return None, "none"

    init_pass, init_source = _resolve_initial_passphrase()
    discovered_list = list(discovered_userdata_dirs or ())

    live_state: dict[str, Any] = {
        "db": None,
        "userdata_dir": resolved_userdata,
        "passphrase": init_pass,
        "passphrase_source": init_source,
        "watcher": (
            ScarletSaveWatcher(resolved_userdata, passphrase=init_pass)
            if resolved_userdata
            else None
        ),
        "cache_key": None,
        "cached_advice": None,
        "cached_room_map": None,
        "last_event_meta": {},
    }

    def _get_db() -> ScarletDatabase:
        if live_state["db"] is None:
            live_state["db"] = ScarletDatabase(resolved_db_dir)
        return live_state["db"]

    def _evaluate_snapshot(
        snap: LiveSaveSnapshot,
        *,
        top_k: int,
        max_room_hops: int = 3,
        top_routes: int = 4,
        route_horizon: int = 7,
    ) -> tuple[dict[str, Any], Optional[dict[str, Any]]]:
        cache_key = (snap.content_hash, top_k, max_room_hops, top_routes, route_horizon)
        if live_state["cache_key"] == cache_key and live_state["cached_advice"] is not None:
            return live_state["cached_advice"], live_state["cached_room_map"]
        db = _get_db()
        residual = align_snapshot_to_database(snap, db)
        report = generate_tactical_advice(
            residual,
            db,
            top_k=top_k,
            max_room_hops=max_room_hops,
            include_routes=True,
            top_routes=top_routes,
            route_horizon=route_horizon,
        )
        advice_dict = report.to_dict()
        room_map = build_room_map_payload(residual, db)
        live_state["cache_key"] = cache_key
        live_state["cached_advice"] = advice_dict
        live_state["cached_room_map"] = room_map
        return advice_dict, room_map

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
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            if path in ("/", "/overlay.html"):
                if OVERLAY_HTML.is_file():
                    self._send_bytes(200, "text/html; charset=utf-8", OVERLAY_HTML.read_bytes())
                else:
                    self._send_json(404, {"error": "overlay_missing"})
                return
            if path == "/health":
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
                        "live_save_enabled": live_state["watcher"] is not None,
                    },
                )
                return
            if path == "/api/scarlet/context":
                snap = tracker.snapshot(
                    now_ms,
                    world_state_complete=(active_world.initial_state.completeness == "fully_known_for_ruleset"),
                    rule_model_verified=active_ruleset.verified,
                )
                self._send_json(200, snap)
                return
            if path == "/api/scarlet/plan":
                result = plan_with_context_gate(
                    tracker,
                    active_world,
                    active_ruleset,
                    now_ms=now_ms,
                    world_state_complete=(active_world.initial_state.completeness == "fully_known_for_ruleset"),
                )
                self._send_json(200, result)
                return
            if path == "/api/scarlet/settings":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "userdata_dir": live_state["userdata_dir"],
                        "discovered_userdata_dirs": discovered_list,
                        "has_passphrase": bool(live_state["passphrase"]),
                        "passphrase_source": live_state["passphrase_source"],
                        "config_path": str(resolved_config_path),
                        "persist_enabled": persist_enabled,
                        "window_controls_available": window_controller is not None,
                        "window_state": (window_controller.get_state() if window_controller is not None else None),
                    },
                )
                return
            if path in ("/api/scarlet/live_advice", "/api/scarlet/advise", "/api/scarlet/routes"):
                t0 = time.perf_counter()
                watcher: Optional[ScarletSaveWatcher] = live_state["watcher"]
                if watcher is None:
                    self._send_json(
                        200,
                        {
                            "status": "NO_USERDATA_CONFIGURED",
                            "event": "unconfigured",
                            "needs_passphrase": not bool(live_state["passphrase"]),
                            "hint": "请在设置中选择或填写《绯红编年史》的 Godot 存档目录（含 autoSave*.save）",
                            "elapsed_ms": 0.0,
                            "advice": None,
                            "route_plans": None,
                            "room_map": None,
                        },
                    )
                    return
                try:
                    top_k = int((qs.get("top_k") or [default_top_k])[0])
                    max_hops = int((qs.get("max_room_hops") or [3])[0])
                    top_routes = int((qs.get("top_routes") or [4])[0])
                    route_horizon = int((qs.get("route_horizon") or [7])[0])
                except ValueError:
                    top_k, max_hops, top_routes, route_horizon = default_top_k, 3, 4, 7
                try:
                    ev = watcher.poll()
                except SavePassphraseMissingError as exc:
                    self._send_json(
                        200,
                        {
                            "status": "PASSPHRASE_REQUIRED",
                            "event": "auth_required",
                            "needs_passphrase": True,
                            "error": str(exc),
                            "hint": "需要输入存档加密口令（输入一次即可自动记住在本机配置中）",
                            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                            "advice": None,
                            "route_plans": None,
                            "room_map": None,
                        },
                    )
                    return
                except SaveCorruptOrIncompleteError as exc:
                    msg = str(exc)
                    is_auth = ("MD5" in msg) or ("passphrase" in msg.lower())
                    self._send_json(
                        200,
                        {
                            "status": "PASSPHRASE_INVALID" if is_auth else "ERROR",
                            "event": "auth_invalid" if is_auth else "error",
                            "needs_passphrase": is_auth,
                            "error": msg,
                            "hint": "存档口令验证失败，请重新输入正确的存档口令" if is_auth else msg,
                            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                            "advice": None,
                            "route_plans": None,
                            "room_map": None,
                        },
                    )
                    return
                except SaveError as exc:
                    self._send_json(
                        200,
                        {
                            "status": "ERROR",
                            "event": "error",
                            "error": str(exc),
                            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                            "advice": None,
                            "route_plans": None,
                            "room_map": None,
                        },
                    )
                    return
                if ev.snapshot is None:
                    self._send_json(
                        200,
                        {
                            "status": "EMPTY",
                            "event": ev.kind,
                            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                            "advice": None,
                            "route_plans": None,
                            "room_map": None,
                        },
                    )
                    return
                advice_dict, room_map = _evaluate_snapshot(
                    ev.snapshot,
                    top_k=top_k,
                    max_room_hops=max_hops,
                    top_routes=top_routes,
                    route_horizon=route_horizon,
                )
                if ev.kind != "unchanged":
                    live_state["last_event_meta"] = {
                        "delta_stats": ev.delta_stats,
                        "newly_cleared_in_room": list(ev.newly_cleared_in_room),
                        "reverted_in_room": list(ev.reverted_in_room),
                    }
                meta = live_state["last_event_meta"]
                payload = {
                    "status": "OK",
                    "event": ev.kind,
                    "source_kind": ev.snapshot.source_kind,
                    "slot_index": ev.snapshot.slot_index,
                    "delta_stats": meta.get("delta_stats", {}),
                    "newly_cleared_in_room": meta.get("newly_cleared_in_room", []),
                    "reverted_in_room": meta.get("reverted_in_room", []),
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                    "advice": advice_dict,
                    "route_plans": advice_dict.get("route_plans"),
                    "room_map": room_map,
                }
                self._send_json(200, payload)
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

            if self.path == "/api/scarlet/settings":
                new_userdata = live_state["userdata_dir"]
                if "userdata_dir" in body and body.get("userdata_dir") is not None:
                    cand_dir = str(body["userdata_dir"]).strip()
                    if cand_dir:
                        if not Path(cand_dir).is_dir():
                            self._send_json(
                                400,
                                {"ok": False, "status": "INVALID_USERDATA", "error": f"存档目录不存在: {cand_dir}"},
                            )
                            return
                        new_userdata = cand_dir

                clear_pass = bool(body.get("clear_passphrase", False))
                has_new_pass = ("save_passphrase" in body) and (body.get("save_passphrase") is not None) and (str(body.get("save_passphrase")) != "")
                if clear_pass:
                    new_pass: Optional[str] = None
                    new_source = "none"
                elif has_new_pass:
                    new_pass = str(body["save_passphrase"])
                    new_source = "ui"
                else:
                    new_pass = live_state["passphrase"]
                    new_source = live_state["passphrase_source"]

                verified_save: Optional[str] = None
                if new_pass and new_userdata and Path(new_userdata).is_dir():
                    probe_watcher = ScarletSaveWatcher(new_userdata, passphrase=new_pass)
                    latest_file = probe_watcher.scan_latest_file()
                    if latest_file is not None:
                        try:
                            load_scarlet_save_file(latest_file, passphrase=new_pass)
                            verified_save = latest_file.name
                        except SaveCorruptOrIncompleteError as exc:
                            self._send_json(
                                400,
                                {
                                    "ok": False,
                                    "status": "PASSPHRASE_INVALID",
                                    "error": "密钥校验失败（存档解密 MD5 不匹配），请确认输入的是游戏存档加密口令",
                                    "detail": str(exc),
                                },
                            )
                            return
                        except OSError:
                            pass

                live_state["userdata_dir"] = new_userdata
                live_state["passphrase"] = new_pass
                live_state["passphrase_source"] = new_source
                live_state["watcher"] = (
                    ScarletSaveWatcher(new_userdata, passphrase=new_pass)
                    if new_userdata
                    else None
                )
                live_state["cache_key"] = None
                live_state["cached_advice"] = None
                live_state["cached_room_map"] = None
                live_state["last_event_meta"] = {}

                remembered = False
                if bool(body.get("remember", True)) and persist_enabled:
                    updates: dict[str, Any] = {}
                    remove_keys: tuple[str, ...] = ()
                    if new_userdata:
                        updates["userdata_dir"] = new_userdata
                    if clear_pass:
                        remove_keys = ("save_passphrase", "save_pass")
                    elif has_new_pass and new_pass:
                        updates["save_passphrase"] = new_pass
                        live_state["passphrase_source"] = "user_config"
                    if updates or remove_keys:
                        save_user_config(updates, remove_keys=remove_keys, config_path=resolved_config_path)
                        remembered = True

                self._send_json(
                    200,
                    {
                        "ok": True,
                        "status": "OK",
                        "has_passphrase": bool(live_state["passphrase"]),
                        "passphrase_source": live_state["passphrase_source"],
                        "userdata_dir": live_state["userdata_dir"],
                        "remembered": remembered,
                        "verified_save": verified_save,
                        "config_path": str(resolved_config_path),
                    },
                )
                return

            if self.path == "/api/scarlet/window":
                if window_controller is None:
                    self._send_json(200, {"ok": False, "available": False})
                    return
                state = window_controller.update(
                    topmost=body.get("topmost"),
                    dock_side=body.get("dock_side"),
                    dock_now=bool(body.get("dock_now", False)),
                )
                self._send_json(200, {"ok": True, "available": True, "window_state": state})
                return

            if self.path == "/api/scarlet/live_advice":
                t0 = time.perf_counter()
                top_k = int(body.get("top_k", default_top_k))
                max_hops = int(body.get("max_room_hops", 3))
                if isinstance(body.get("save_dict"), dict):
                    snap = LiveSaveSnapshot.from_save_dict(
                        body["save_dict"],
                        source_path=str(body.get("source_path", "inline.save")),
                    )
                    advice_dict, room_map = _evaluate_snapshot(snap, top_k=top_k, max_room_hops=max_hops)
                    self._send_json(
                        200,
                        {
                            "status": "OK",
                            "event": "inline",
                            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                            "advice": advice_dict,
                            "room_map": room_map,
                        },
                    )
                    return
                if body.get("save_file"):
                    try:
                        fpath = Path(str(body["save_file"]))
                        data = load_scarlet_save_file(fpath, passphrase=body.get("passphrase") or live_state["passphrase"])
                        snap = LiveSaveSnapshot.from_save_dict(
                            data, source_path=str(fpath), mtime_ns=fpath.stat().st_mtime_ns
                        )
                        advice_dict, room_map = _evaluate_snapshot(snap, top_k=top_k, max_room_hops=max_hops)
                        self._send_json(
                            200,
                            {
                                "status": "OK",
                                "event": "file",
                                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                                "advice": advice_dict,
                                "room_map": room_map,
                            },
                        )
                    except (OSError, SaveError) as exc:
                        self._send_json(400, {"status": "ERROR", "error": str(exc)})
                    return
                self._send_json(400, {"error": "Provide `save_dict` or `save_file`"})
                return

            self._send_json(404, {"error": "not_found"})

        def log_message(self, format, *args) -> None:
            return

    return ThreadingHTTPServer((host, port), ScarletHandler)


def main(argv: Optional[list[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="Chronicle of Scarlet context-gated companion & live tactical advisor")
    parser.add_argument("--serve", action="store_true", help="Run local HTTP/JSON companion server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=DEFAULT_SCARLET_PORT)
    parser.add_argument("--userdata", help="Path to Godot userdata folder (for live save watching or summary)")
    parser.add_argument("--passphrase", default=None, help="Optional save passphrase (or set MOTA_SCARLET_SAVE_PASS)")
    parser.add_argument("--db-dir", default=str(DEFAULT_SCARLET_DB_DIR), help="Path to datasets/scarlet")
    parser.add_argument("--top-k", type=int, default=5, help="Default number of top tactical recommendations")
    parser.add_argument("--probe", action="store_true", help="Run read-only Windows process metadata probe")
    parser.add_argument("--toy-check", action="store_true", help="Run synthetic toy-v1 exact solver check")
    args = parser.parse_args(argv)

    if args.probe:
        print(json.dumps(probe_windows_process(), ensure_ascii=False, indent=2))
        return

    if args.serve:
        server, actual_port, used_fallback = bind_scarlet_server(
            host=args.host,
            port=args.port,
            userdata_dir=args.userdata,
            save_passphrase=args.passphrase,
            db_dir=args.db_dir,
            default_top_k=args.top_k,
            use_user_config=True,
        )
        if used_fallback:
            print(f"Port {args.port} unavailable, automatically switched to {actual_port}")
        mode_note = f" (live save dir: {args.userdata})" if args.userdata else ""
        print(f"Scarlet companion & tactical advisor listening on http://{args.host}:{actual_port}{mode_note}")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
        return

    if args.userdata:
        print(json.dumps(load_scarlet_userdata_summary(args.userdata), ensure_ascii=False, indent=2))
        return

    world = build_toy_reference_world()
    plan = solve_exact(world, ToyReferenceRuleSet(), objective="min_hp_then_steps")
    print(json.dumps(plan.to_dict(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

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
import math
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
from .route_advisor import plan_live_routes, resolve_route_backend
from .rules import RuleSet, ToyReferenceRuleSet, UnverifiedScarletRuleSet
from .solver import solve_exact
from .story_planner import plan_story_loadout_and_points
from .universal_rules import is_allied_unit
from .userdata import load_scarlet_userdata_summary

OVERLAY_HTML = Path(__file__).with_name("overlay.html")
DEFAULT_SCARLET_PORT = 18766
MAX_JSON_BODY_BYTES = 16 * 1024 * 1024  # 16 MiB cap for JSON request bodies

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


def _validate_save_dict_shape(raw_save: Any, label: str = "save_dict") -> dict[str, Any]:
    """Validate top-level and nested mapping fields before LiveSaveSnapshot parsing."""
    if not isinstance(raw_save, dict) or not isinstance(raw_save.get("gameData"), dict):
        raise ValueError(f"{label} must be a JSON object containing a 'gameData' dict")
    gd = raw_save["gameData"]
    for key in ("gameVariables", "item", "equip", "talent"):
        val = gd.get(key)
        if val is not None and not isinstance(val, dict):
            raise ValueError(f"{label}.gameData.{key} must be a JSON object")
    pd = raw_save.get("playerData")
    if pd is not None:
        if not isinstance(pd, dict):
            raise ValueError(f"{label}.playerData must be a JSON object")
        player = pd.get("Player")
        if player is not None and not isinstance(player, dict):
            raise ValueError(f"{label}.playerData.Player must be a JSON object")
    md = raw_save.get("mapData")
    if md is not None and not isinstance(md, dict):
        raise ValueError(f"{label}.mapData must be a JSON object")
    return raw_save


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
    allies: list[dict[str, Any]] = []
    for m in room.monsters:
        pos = _event_pos(m)
        if pos is not None:
            entry = {
                "pos": pos,
                "name": str(m.get("name") or m.get("enemy_id") or m.get("event") or "怪物"),
                "id": m.get("enemy_id"),
            }
            if is_allied_unit(m.get("skills") or ()):
                allies.append(entry)
            else:
                monsters.append(entry)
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
        "allies": allies,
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
        route_backend: str = "auto",
        beam_width: int = 32,
        time_budget_ms: float = 400.0,
        blood_pool_fill_ratio: Optional[float] = None,
        include_story_plan: Optional[bool] = None,
        story_target_map_id: Optional[str] = None,
        sell_refund_ratio: float = 0.50,
    ) -> tuple[dict[str, Any], Optional[dict[str, Any]], str]:
        resolved_backend = resolve_route_backend(route_backend)
        cache_key = (
            snap.content_hash,
            top_k,
            max_room_hops,
            top_routes,
            route_horizon,
            resolved_backend,
            beam_width,
            time_budget_ms,
            blood_pool_fill_ratio,
            include_story_plan,
            story_target_map_id,
            sell_refund_ratio,
        )
        if live_state["cache_key"] == cache_key and live_state["cached_advice"] is not None:
            return live_state["cached_advice"], live_state["cached_room_map"], resolved_backend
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
            include_story_plan=include_story_plan,
            story_target_map_id=story_target_map_id,
            story_sell_refund_ratio=sell_refund_ratio,
            route_backend=resolved_backend,
            route_beam_width=beam_width,
            route_time_budget_ms=time_budget_ms,
            route_blood_pool_fill_ratio=blood_pool_fill_ratio,
        )
        advice_dict = report.to_dict()
        room_map = build_room_map_payload(residual, db)
        live_state["cache_key"] = cache_key
        live_state["cached_advice"] = advice_dict
        live_state["cached_room_map"] = room_map
        return advice_dict, room_map, resolved_backend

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
            raw_len = self.headers.get("Content-Length", "0")
            try:
                length = int(raw_len)
            except (TypeError, ValueError):
                self._send_json(400, {"error": f"Invalid Content-Length: {raw_len!r}"})
                return None
            if length < 0:
                self._send_json(400, {"error": f"Invalid Content-Length: {length}"})
                return None
            if length > MAX_JSON_BODY_BYTES:
                self.close_connection = True
                self._send_json(
                    400,
                    {"error": f"Content-Length {length} exceeds maximum allowed {MAX_JSON_BODY_BYTES} bytes"},
                )
                return None
            try:
                raw = self.rfile.read(length) if length > 0 else b"{}"
            except (OverflowError, MemoryError, OSError) as exc:
                self.close_connection = True
                self._send_json(400, {"error": f"Invalid Content-Length or body read error: {exc}"})
                return None

            def _reject_const(c: str) -> Any:
                raise ValueError(f"Invalid JSON constant: {c}")

            try:
                text = raw.decode("utf-8")
                data = json.loads(text, parse_constant=_reject_const) if text.strip() else {}
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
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
            qs = parse_qs(parsed.query, keep_blank_values=True)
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
                try:
                    raw_backend = (qs.get("backend") or ["auto"])[0]
                    resolved_backend = resolve_route_backend(raw_backend)
                    top_k = self._parse_qs_strict_int(qs, ("top_k",), default_top_k, min_value=1)
                    max_hops = self._parse_qs_strict_int(qs, ("max_room_hops",), 3, min_value=0)
                    top_routes = self._parse_qs_strict_int(qs, ("top_routes",), 4, min_value=1)
                    route_horizon = self._parse_qs_strict_int(
                        qs, ("horizon_steps", "route_horizon", "horizon"), 7, min_value=1
                    )
                    beam_width = self._parse_qs_strict_int(qs, ("beam_width",), 32, min_value=1)
                    time_budget_ms = self._parse_qs_strict_float(
                        qs,
                        ("time_budget_ms",),
                        400.0,
                        min_value=0.0,
                        exclusive_min=True,
                    )
                    assert time_budget_ms is not None
                    blood_pool_fill_ratio = self._parse_qs_strict_float(
                        qs,
                        ("blood_pool_fill_ratio",),
                        None,
                        min_value=0.0,
                        max_value=1.0,
                    )
                    include_story_plan = self._parse_optional_bool_query(qs, "include_story_plan")
                    raw_story_target = (qs.get("story_target_map_id") or [None])[0]
                    story_target_map_id = (
                        raw_story_target.strip()
                        if isinstance(raw_story_target, str) and raw_story_target.strip()
                        else None
                    )
                    raw_ratio = (qs.get("sell_refund_ratio") or [None])[0]
                    sell_refund_ratio = self._parse_ratio_param(raw_ratio, default=0.50)
                    if not math.isfinite(sell_refund_ratio) or not (0.0 <= sell_refund_ratio < 1.0):
                        raise ValueError(
                            f"sell_refund_ratio must be a finite float in [0.0, 1.0), got {sell_refund_ratio!r}"
                        )
                except (ValueError, RuntimeError, OverflowError) as exc:
                    self._send_json(400, {"status": "ERROR", "error": str(exc)})
                    return

                watcher: Optional[ScarletSaveWatcher] = live_state["watcher"]
                if watcher is None:
                    self._send_json(
                        200,
                        {
                            "status": "NO_USERDATA_CONFIGURED",
                            "event": "unconfigured",
                            "backend": resolved_backend,
                            "needs_passphrase": not bool(live_state["passphrase"]),
                            "hint": "请在设置中选择或填写《绯红编年史》的 Godot 存档目录（含 autoSave*.save）",
                            "elapsed_ms": 0.0,
                            "advice": None,
                            "route_plans": None,
                            "story_plan": None,
                            "room_map": None,
                        },
                    )
                    return
                try:
                    ev = watcher.poll()
                except SavePassphraseMissingError as exc:
                    self._send_json(
                        200,
                        {
                            "status": "PASSPHRASE_REQUIRED",
                            "event": "auth_required",
                            "backend": resolved_backend,
                            "needs_passphrase": True,
                            "error": str(exc),
                            "hint": "需要输入存档加密口令（输入一次即可自动记住在本机配置中）",
                            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                            "advice": None,
                            "route_plans": None,
                            "story_plan": None,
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
                            "backend": resolved_backend,
                            "needs_passphrase": is_auth,
                            "error": msg,
                            "hint": "存档口令验证失败，请重新输入正确的存档口令" if is_auth else msg,
                            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                            "advice": None,
                            "route_plans": None,
                            "story_plan": None,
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
                            "backend": resolved_backend,
                            "error": str(exc),
                            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                            "advice": None,
                            "route_plans": None,
                            "story_plan": None,
                            "room_map": None,
                        },
                    )
                    return
                except (ValueError, RuntimeError, KeyError, TypeError, AttributeError, OverflowError, OSError) as exc:
                    self._send_json(400, {"status": "ERROR", "error": str(exc)})
                    return
                if ev.snapshot is None:
                    self._send_json(
                        200,
                        {
                            "status": "EMPTY",
                            "event": ev.kind,
                            "backend": resolved_backend,
                            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                            "advice": None,
                            "route_plans": None,
                            "story_plan": None,
                            "room_map": None,
                        },
                    )
                    return
                try:
                    advice_dict, room_map, resolved_backend = _evaluate_snapshot(
                        ev.snapshot,
                        top_k=top_k,
                        max_room_hops=max_hops,
                        top_routes=top_routes,
                        route_horizon=route_horizon,
                        route_backend=resolved_backend,
                        beam_width=beam_width,
                        time_budget_ms=time_budget_ms,
                        blood_pool_fill_ratio=blood_pool_fill_ratio,
                        include_story_plan=include_story_plan,
                        story_target_map_id=story_target_map_id,
                        sell_refund_ratio=sell_refund_ratio,
                    )
                except (ValueError, RuntimeError, KeyError, TypeError, AttributeError, OverflowError, OSError, SaveError) as exc:
                    self._send_json(400, {"status": "ERROR", "error": str(exc)})
                    return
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
                    "backend": resolved_backend,
                    "source_kind": ev.snapshot.source_kind,
                    "slot_index": ev.snapshot.slot_index,
                    "delta_stats": meta.get("delta_stats", {}),
                    "newly_cleared_in_room": meta.get("newly_cleared_in_room", []),
                    "reverted_in_room": meta.get("reverted_in_room", []),
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                    "advice": advice_dict,
                    "route_plans": advice_dict.get("route_plans"),
                    "story_plan": advice_dict.get("story_plan"),
                    "room_map": room_map,
                }
                self._send_json(200, payload)
                return
            if path == "/api/scarlet/story_plan":
                self._handle_story_plan_get(qs)
                return
            self._send_json(404, {"error": "not_found"})

        def _parse_qs_strict_int(
            self,
            qs: dict[str, list[str]],
            keys: tuple[str, ...],
            default: int,
            *,
            min_value: Optional[int] = None,
        ) -> int:
            chosen: Optional[int] = None
            for k in keys:
                if k in qs:
                    vals = qs[k] or [""]
                    for raw_val in vals:
                        val = self._parse_strict_int(raw_val, k, default, min_value=min_value)
                        if chosen is None:
                            chosen = val
            return default if chosen is None else chosen

        def _parse_qs_strict_float(
            self,
            qs: dict[str, list[str]],
            keys: tuple[str, ...],
            default: Optional[float],
            *,
            min_value: Optional[float] = None,
            max_value: Optional[float] = None,
            exclusive_min: bool = False,
        ) -> Optional[float]:
            chosen: Optional[float] = None
            found = False
            for k in keys:
                if k in qs:
                    vals = qs[k] or [""]
                    for raw_val in vals:
                        val = self._parse_strict_float(
                            raw_val,
                            k,
                            default,
                            min_value=min_value,
                            max_value=max_value,
                            exclusive_min=exclusive_min,
                        )
                        if not found:
                            chosen = val
                            found = True
            return chosen if found else default

        def _parse_optional_observed_at_ms(self, body: dict[str, Any]) -> int:
            if "observed_at_ms" not in body:
                return _now_ms()
            raw = body["observed_at_ms"]
            if raw is None or isinstance(raw, bool):
                raise ValueError(f"observed_at_ms must be an integer, got {raw!r}")
            return self._parse_strict_int(raw, "observed_at_ms", _now_ms())

        def _parse_strict_int_aliases(
            self,
            body: dict[str, Any],
            keys: tuple[str, ...],
            *,
            default: int,
            min_value: Optional[int] = None,
        ) -> int:
            chosen: Optional[int] = None
            for k in keys:
                if k in body and body[k] is not None:
                    val = self._parse_strict_int(body[k], k, default, min_value=min_value)
                    if chosen is None:
                        chosen = val
            return default if chosen is None else chosen

        def _parse_optional_bool_query(self, qs: dict[str, list[str]], key: str) -> Optional[bool]:
            if key not in qs or not qs[key]:
                return None
            raw = qs[key][0].strip().lower()
            if not raw:
                return None
            if raw in ("true", "1", "yes"):
                return True
            if raw in ("false", "0", "no"):
                return False
            raise ValueError(f"Invalid boolean parameter {key}: {qs[key][0]!r}")

        def _parse_strict_int(
            self,
            raw: Any,
            name: str,
            default: int,
            *,
            min_value: Optional[int] = None,
        ) -> int:
            if raw is None:
                return default
            if isinstance(raw, bool):
                raise ValueError(f"{name} must be an integer, got bool")
            if isinstance(raw, int):
                val = raw
            elif isinstance(raw, str) and raw.strip():
                val = int(raw.strip())
            else:
                raise ValueError(f"Invalid integer for {name}: {raw!r}")
            if min_value is not None and val < min_value:
                raise ValueError(f"{name} must be >= {min_value}, got {val}")
            return val

        def _parse_strict_float(
            self,
            raw: Any,
            name: str,
            default: Optional[float],
            *,
            min_value: Optional[float] = None,
            max_value: Optional[float] = None,
            exclusive_min: bool = False,
        ) -> Optional[float]:
            if raw is None:
                return default
            if isinstance(raw, bool):
                raise ValueError(f"{name} must be a finite number, got bool")
            if isinstance(raw, (int, float)):
                val = float(raw)
            elif isinstance(raw, str) and raw.strip():
                val = float(raw.strip())
            else:
                raise ValueError(f"Invalid number for {name}: {raw!r}")
            if not math.isfinite(val):
                raise ValueError(f"{name} must be finite, got {raw!r}")
            if min_value is not None:
                if exclusive_min and val <= min_value:
                    raise ValueError(f"{name} must be > {min_value}, got {val}")
                if not exclusive_min and val < min_value:
                    raise ValueError(f"{name} must be >= {min_value}, got {val}")
            if max_value is not None and val > max_value:
                raise ValueError(f"{name} must be <= {max_value}, got {val}")
            return val

        def _parse_ratio_param(self, raw: Any, default: float = 0.50) -> float:
            if raw is None:
                return default
            if isinstance(raw, bool):
                raise ValueError("sell_refund_ratio must be a real number in [0.0, 1.0)")
            if isinstance(raw, (int, float)):
                return float(raw)
            if isinstance(raw, str):
                s = raw.strip()
                if not s:
                    return default
                return float(s)
            raise ValueError(f"Invalid sell_refund_ratio: {raw!r}")

        def _parse_budget_param(self, raw: Any) -> Optional[int]:
            if raw is None:
                return None
            if isinstance(raw, bool):
                raise ValueError("budget_gold must be a non-negative integer")
            if isinstance(raw, int):
                return raw
            if isinstance(raw, str):
                s = raw.strip()
                if not s:
                    return None
                return int(s)
            raise ValueError(f"Invalid budget_gold: {raw!r}")

        def _handle_story_plan_get(self, qs: dict[str, list[str]]) -> None:
            try:
                raw_ratio = (qs.get("sell_refund_ratio") or [None])[0]
                ratio = self._parse_ratio_param(raw_ratio, default=0.50)
                raw_budget = (qs.get("budget_gold") or [None])[0]
                budget = self._parse_budget_param(raw_budget)
                target_map_id = (qs.get("target_map_id") or qs.get("map_id") or [""])[0].strip()

                quick_overrides: dict[str, Any] = {}
                for qk in ("level", "gold", "talent_point"):
                    if qk in qs and qs[qk] and qs[qk][0].strip():
                        quick_overrides[qk] = int(qs[qk][0].strip())

                db = _get_db()
                state_input: Any = None
                live_snap: Optional[LiveSaveSnapshot] = None
                watcher: Optional[ScarletSaveWatcher] = live_state["watcher"]
                if watcher is not None:
                    try:
                        ev = watcher.poll()
                        live_snap = ev.snapshot
                    except (OSError, SaveError):
                        live_snap = None

                if live_snap is not None and not quick_overrides:
                    state_input = live_snap
                elif live_snap is not None and quick_overrides:
                    st_dict = live_snap.to_summary_dict()
                    st_dict["stats"] = dict(live_snap.stats)
                    st_dict["equip"] = dict(live_snap.equip)
                    st_dict["equip_pool"] = list(live_snap.equip_pool)
                    st_dict["talents"] = dict(live_snap.talents)
                    st_dict["items"] = dict(live_snap.items)
                    st_dict["formulas"] = list(live_snap.formulas)
                    st_dict.update(quick_overrides)
                    state_input = st_dict
                elif quick_overrides:
                    state_input = quick_overrides

                if not target_map_id and live_snap is not None:
                    resolved = db.resolve_level_for_snapshot(live_snap)
                    if resolved is not None:
                        target_map_id = str(resolved[1].get("id") or "")

                if not target_map_id:
                    self._send_json(400, {"error": "Missing required parameter: target_map_id"})
                    return

                plan = plan_story_loadout_and_points(
                    state_input,
                    target_map_id,
                    db,
                    sell_refund_ratio=ratio,
                    budget_gold=budget,
                )
                self._send_json(200, plan.to_dict())
            except (ValueError, KeyError, TypeError, OverflowError, AttributeError, OSError, SaveError) as exc:
                self._send_json(400, {"error": str(exc)})

        def _handle_story_plan_post(self, body: dict[str, Any], qs: dict[str, list[str]]) -> None:
            try:
                if "sell_refund_ratio" in body:
                    body_ratio = body["sell_refund_ratio"]
                    if body_ratio is None or (isinstance(body_ratio, str) and not body_ratio.strip()):
                        self._send_json(400, {"error": "invalid_sell_refund_ratio"})
                        return
                raw_ratio = body["sell_refund_ratio"] if "sell_refund_ratio" in body else (qs.get("sell_refund_ratio") or [None])[0]
                ratio = self._parse_ratio_param(raw_ratio, default=0.50)
                raw_budget = body["budget_gold"] if "budget_gold" in body else (qs.get("budget_gold") or [None])[0]
                budget = self._parse_budget_param(raw_budget)

                raw_target = body.get("target_map_id") if "target_map_id" in body else body.get("map_id")
                if raw_target is None:
                    raw_target = (qs.get("target_map_id") or qs.get("map_id") or [None])[0]
                if raw_target is not None and not isinstance(raw_target, str):
                    raise ValueError(f"target_map_id must be a string, got {type(raw_target).__name__}")
                target_map_id = raw_target.strip() if isinstance(raw_target, str) else ""

                db = _get_db()
                state_input: Any = None
                resolved_snap: Optional[LiveSaveSnapshot] = None

                if "save_dict" in body:
                    raw_save = _validate_save_dict_shape(body["save_dict"], "save_dict")
                    raw_sp = body.get("source_path")
                    if raw_sp is not None and not isinstance(raw_sp, str):
                        raise ValueError("source_path must be a string or null")
                    resolved_snap = LiveSaveSnapshot.from_save_dict(
                        raw_save,
                        source_path=raw_sp if raw_sp is not None else "story_plan_inline.save",
                    )
                    state_input = resolved_snap
                elif "save_file" in body and body["save_file"] is not None:
                    raw_sf = body["save_file"]
                    if not isinstance(raw_sf, str) or not raw_sf.strip():
                        raise ValueError("save_file must be a non-empty string")
                    raw_pp = body.get("passphrase")
                    if raw_pp is not None and not isinstance(raw_pp, str):
                        raise ValueError("passphrase must be a string or null")
                    fpath = Path(raw_sf)
                    data = load_scarlet_save_file(
                        fpath,
                        passphrase=raw_pp or live_state["passphrase"],
                    )
                    _validate_save_dict_shape(data, "save_file")
                    resolved_snap = LiveSaveSnapshot.from_save_dict(
                        data,
                        source_path=str(fpath),
                        mtime_ns=fpath.stat().st_mtime_ns,
                    )
                    state_input = resolved_snap
                elif "state" in body and body["state"] is not None:
                    if not isinstance(body["state"], dict):
                        raise ValueError("state must be a JSON object")
                    state_input = body["state"]
                elif "snapshot" in body and body["snapshot"] is not None:
                    if not isinstance(body["snapshot"], dict):
                        raise ValueError("snapshot must be a JSON object")
                    state_input = body["snapshot"]
                else:
                    hero_keys = {
                        "level", "hp", "max_hp", "mp", "max_mp", "atk", "def", "defense",
                        "mdef", "spd", "gold", "equip", "equip_pool", "equipPool",
                        "formulas", "formula", "talents", "talent", "talent_point",
                        "max_talent_point", "hp_pool", "items", "item", "skills", "stats",
                    }
                    if any(k in body for k in hero_keys):
                        state_input = body
                    elif live_state["watcher"] is not None:
                        try:
                            ev = live_state["watcher"].poll()
                            resolved_snap = ev.snapshot
                            state_input = resolved_snap
                        except (OSError, SaveError):
                            state_input = None

                if not target_map_id and resolved_snap is not None:
                    resolved = db.resolve_level_for_snapshot(resolved_snap)
                    if resolved is not None:
                        target_map_id = str(resolved[1].get("id") or "")

                if not target_map_id:
                    self._send_json(400, {"error": "Missing required parameter: target_map_id"})
                    return

                plan = plan_story_loadout_and_points(
                    state_input,
                    target_map_id,
                    db,
                    sell_refund_ratio=ratio,
                    budget_gold=budget,
                )
                self._send_json(200, plan.to_dict())
            except (ValueError, KeyError, TypeError, OverflowError, AttributeError, OSError, SaveError) as exc:
                self._send_json(400, {"error": str(exc)})

        def _handle_routes_post(self, body: dict[str, Any], qs: dict[str, list[str]]) -> None:
            t0 = time.perf_counter()
            try:
                raw_backend = body["backend"] if "backend" in body else (qs.get("backend") or ["auto"])[0]
                resolved_backend = resolve_route_backend(raw_backend)

                top_routes = self._parse_strict_int(body.get("top_routes"), "top_routes", 4, min_value=1)
                horizon_steps = self._parse_strict_int_aliases(
                    body,
                    ("horizon_steps", "route_horizon", "horizon"),
                    default=7,
                    min_value=1,
                )
                beam_width = self._parse_strict_int(body.get("beam_width"), "beam_width", 32, min_value=1)
                max_room_hops = self._parse_strict_int(body.get("max_room_hops"), "max_room_hops", 3, min_value=0)
                time_budget_ms = self._parse_strict_float(
                    body.get("time_budget_ms"),
                    "time_budget_ms",
                    400.0,
                    min_value=0.0,
                    exclusive_min=True,
                )
                assert time_budget_ms is not None
                blood_pool_fill_ratio = self._parse_strict_float(
                    body.get("blood_pool_fill_ratio"),
                    "blood_pool_fill_ratio",
                    None,
                    min_value=0.0,
                    max_value=1.0,
                )

                snap: Optional[LiveSaveSnapshot] = None
                source_event = "inline"
                if "save_dict" in body:
                    raw_save = _validate_save_dict_shape(body["save_dict"], "save_dict")
                    raw_sp = body.get("source_path")
                    if raw_sp is not None and not isinstance(raw_sp, str):
                        raise ValueError("source_path must be a string or null")
                    snap = LiveSaveSnapshot.from_save_dict(
                        raw_save,
                        source_path=raw_sp if raw_sp is not None else "routes_inline.save",
                    )
                    source_event = "inline"
                elif "save_file" in body and body["save_file"] is not None:
                    raw_sf = body["save_file"]
                    if not isinstance(raw_sf, str) or not raw_sf.strip():
                        raise ValueError("save_file must be a non-empty string")
                    raw_pp = body.get("passphrase")
                    if raw_pp is not None and not isinstance(raw_pp, str):
                        raise ValueError("passphrase must be a string or null")
                    fpath = Path(raw_sf)
                    data = load_scarlet_save_file(
                        fpath,
                        passphrase=raw_pp or live_state["passphrase"],
                    )
                    _validate_save_dict_shape(data, "save_file")
                    snap = LiveSaveSnapshot.from_save_dict(
                        data,
                        source_path=str(fpath),
                        mtime_ns=fpath.stat().st_mtime_ns,
                    )
                    source_event = "file"
                elif live_state["watcher"] is not None:
                    ev = live_state["watcher"].poll()
                    snap = ev.snapshot
                    source_event = ev.kind
                if snap is None:
                    raise ValueError("Provide `save_dict`, `save_file`, or configure a live userdata save directory")

                db = _get_db()
                residual = align_snapshot_to_database(snap, db)
                bundle = plan_live_routes(
                    residual,
                    db,
                    top_routes=top_routes,
                    horizon_steps=horizon_steps,
                    beam_width=beam_width,
                    max_room_hops=max_room_hops,
                    time_budget_ms=time_budget_ms,
                    blood_pool_fill_ratio=blood_pool_fill_ratio,
                    backend=resolved_backend,
                )
                bundle_dict = bundle.to_dict()
                self._send_json(
                    200,
                    {
                        "status": "OK",
                        "event": source_event,
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                        **bundle_dict,
                        "route_plans": bundle_dict,
                    },
                )
            except (ValueError, RuntimeError, KeyError, TypeError, AttributeError, OverflowError, OSError, SaveError) as exc:
                self._send_json(400, {"status": "ERROR", "error": str(exc)})

        def _handle_live_advice_post(self, body: dict[str, Any], qs: dict[str, list[str]]) -> None:
            t0 = time.perf_counter()
            try:
                raw_backend = body["backend"] if "backend" in body else (qs.get("backend") or ["auto"])[0]
                resolved_backend = resolve_route_backend(raw_backend)
                if "top_k" in body:
                    top_k = self._parse_strict_int(body.get("top_k"), "top_k", default_top_k, min_value=1)
                else:
                    top_k = self._parse_qs_strict_int(qs, ("top_k",), default_top_k, min_value=1)
                if "max_room_hops" in body:
                    max_hops = self._parse_strict_int(body.get("max_room_hops"), "max_room_hops", 3, min_value=0)
                else:
                    max_hops = self._parse_qs_strict_int(qs, ("max_room_hops",), 3, min_value=0)
                if "top_routes" in body:
                    top_routes = self._parse_strict_int(body.get("top_routes"), "top_routes", 4, min_value=1)
                else:
                    top_routes = self._parse_qs_strict_int(qs, ("top_routes",), 4, min_value=1)
                if "route_horizon" in body or "horizon" in body or "horizon_steps" in body:
                    route_horizon = self._parse_strict_int_aliases(
                        body,
                        ("horizon_steps", "route_horizon", "horizon"),
                        default=7,
                        min_value=1,
                    )
                else:
                    route_horizon = self._parse_qs_strict_int(
                        qs, ("horizon_steps", "route_horizon", "horizon"), 7, min_value=1
                    )
                if "beam_width" in body:
                    beam_width = self._parse_strict_int(body.get("beam_width"), "beam_width", 32, min_value=1)
                else:
                    beam_width = self._parse_qs_strict_int(qs, ("beam_width",), 32, min_value=1)
                if "time_budget_ms" in body:
                    time_budget_ms = self._parse_strict_float(
                        body.get("time_budget_ms"),
                        "time_budget_ms",
                        400.0,
                        min_value=0.0,
                        exclusive_min=True,
                    )
                else:
                    time_budget_ms = self._parse_qs_strict_float(
                        qs,
                        ("time_budget_ms",),
                        400.0,
                        min_value=0.0,
                        exclusive_min=True,
                    )
                assert time_budget_ms is not None
                if "blood_pool_fill_ratio" in body:
                    blood_pool_fill_ratio = self._parse_strict_float(
                        body.get("blood_pool_fill_ratio"),
                        "blood_pool_fill_ratio",
                        None,
                        min_value=0.0,
                        max_value=1.0,
                    )
                else:
                    blood_pool_fill_ratio = self._parse_qs_strict_float(
                        qs,
                        ("blood_pool_fill_ratio",),
                        None,
                        min_value=0.0,
                        max_value=1.0,
                    )

                if "include_story_plan" in body:
                    raw_isp = body["include_story_plan"]
                    if raw_isp is not None and not isinstance(raw_isp, bool):
                        raise ValueError(f"include_story_plan must be bool or None, got {raw_isp!r}")
                    include_story_plan = raw_isp
                else:
                    include_story_plan = self._parse_optional_bool_query(qs, "include_story_plan")

                if "story_target_map_id" in body:
                    raw_story_target = body["story_target_map_id"]
                    if raw_story_target is None:
                        story_target_map_id = None
                    elif not isinstance(raw_story_target, str) or not raw_story_target.strip():
                        raise ValueError(
                            f"story_target_map_id must be a non-empty string or None, got {raw_story_target!r}"
                        )
                    else:
                        story_target_map_id = raw_story_target.strip()
                else:
                    raw_qs_target = (qs.get("story_target_map_id") or [None])[0]
                    story_target_map_id = (
                        raw_qs_target.strip()
                        if isinstance(raw_qs_target, str) and raw_qs_target.strip()
                        else None
                    )

                if "sell_refund_ratio" in body:
                    body_ratio = body["sell_refund_ratio"]
                    if body_ratio is None or (isinstance(body_ratio, str) and not body_ratio.strip()):
                        raise ValueError(
                            f"sell_refund_ratio must be a finite float in [0.0, 1.0), got {body_ratio!r}"
                        )
                    raw_ratio = body_ratio
                else:
                    raw_ratio = (qs.get("sell_refund_ratio") or [None])[0]
                sell_refund_ratio = self._parse_ratio_param(raw_ratio, default=0.50)
                if not math.isfinite(sell_refund_ratio) or not (0.0 <= sell_refund_ratio < 1.0):
                    raise ValueError(
                        f"sell_refund_ratio must be a finite float in [0.0, 1.0), got {sell_refund_ratio!r}"
                    )
            except (ValueError, RuntimeError, OverflowError) as exc:
                self._send_json(400, {"status": "ERROR", "error": str(exc)})
                return

            if "save_dict" in body:
                try:
                    raw_save = _validate_save_dict_shape(body["save_dict"], "save_dict")
                    raw_sp = body.get("source_path")
                    if raw_sp is not None and not isinstance(raw_sp, str):
                        raise ValueError("source_path must be a string or null")
                    snap = LiveSaveSnapshot.from_save_dict(
                        raw_save,
                        source_path=raw_sp if raw_sp is not None else "inline.save",
                    )
                    advice_dict, room_map, resolved_backend = _evaluate_snapshot(
                        snap,
                        top_k=top_k,
                        max_room_hops=max_hops,
                        top_routes=top_routes,
                        route_horizon=route_horizon,
                        route_backend=resolved_backend,
                        beam_width=beam_width,
                        time_budget_ms=time_budget_ms,
                        blood_pool_fill_ratio=blood_pool_fill_ratio,
                        include_story_plan=include_story_plan,
                        story_target_map_id=story_target_map_id,
                        sell_refund_ratio=sell_refund_ratio,
                    )
                    self._send_json(
                        200,
                        {
                            "status": "OK",
                            "event": "inline",
                            "backend": resolved_backend,
                            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                            "advice": advice_dict,
                            "route_plans": advice_dict.get("route_plans"),
                            "story_plan": advice_dict.get("story_plan"),
                            "room_map": room_map,
                        },
                    )
                except (ValueError, RuntimeError, KeyError, TypeError, AttributeError, OverflowError, OSError, SaveError) as exc:
                    self._send_json(400, {"status": "ERROR", "error": str(exc)})
                return
            if "save_file" in body and body["save_file"] is not None:
                try:
                    raw_sf = body["save_file"]
                    if not isinstance(raw_sf, str) or not raw_sf.strip():
                        raise ValueError("save_file must be a non-empty string")
                    raw_pp = body.get("passphrase")
                    if raw_pp is not None and not isinstance(raw_pp, str):
                        raise ValueError("passphrase must be a string or null")
                    fpath = Path(raw_sf)
                    data = load_scarlet_save_file(fpath, passphrase=raw_pp or live_state["passphrase"])
                    _validate_save_dict_shape(data, "save_file")
                    snap = LiveSaveSnapshot.from_save_dict(
                        data, source_path=str(fpath), mtime_ns=fpath.stat().st_mtime_ns
                    )
                    advice_dict, room_map, resolved_backend = _evaluate_snapshot(
                        snap,
                        top_k=top_k,
                        max_room_hops=max_hops,
                        top_routes=top_routes,
                        route_horizon=route_horizon,
                        route_backend=resolved_backend,
                        beam_width=beam_width,
                        time_budget_ms=time_budget_ms,
                        blood_pool_fill_ratio=blood_pool_fill_ratio,
                        include_story_plan=include_story_plan,
                        story_target_map_id=story_target_map_id,
                        sell_refund_ratio=sell_refund_ratio,
                    )
                    self._send_json(
                        200,
                        {
                            "status": "OK",
                            "event": "file",
                            "backend": resolved_backend,
                            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                            "advice": advice_dict,
                            "route_plans": advice_dict.get("route_plans"),
                            "story_plan": advice_dict.get("story_plan"),
                            "room_map": room_map,
                        },
                    )
                except (ValueError, RuntimeError, KeyError, TypeError, AttributeError, OverflowError, OSError, SaveError) as exc:
                    self._send_json(400, {"status": "ERROR", "error": str(exc)})
                return
            self._send_json(400, {"status": "ERROR", "error": "Provide `save_dict` or `save_file`"})

        def do_POST(self) -> None:
            body = self._read_json()
            if body is None:
                return
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query, keep_blank_values=True)
            if path == "/api/scarlet/story_plan":
                self._handle_story_plan_post(body, qs)
                return
            if path == "/api/scarlet/routes":
                self._handle_routes_post(body, qs)
                return
            if path == "/api/scarlet/live_advice":
                self._handle_live_advice_post(body, qs)
                return

            try:
                now_ms = self._parse_optional_observed_at_ms(body)
            except (ValueError, TypeError, OverflowError) as exc:
                self._send_json(400, {"error": str(exc)})
                return

            def _opt_str(key: str) -> Optional[str]:
                val = body.get(key)
                if val is None:
                    return None
                if not isinstance(val, str):
                    raise ValueError(f"{key} must be a string or null")
                return val

            def _req_str(key: str, default: str) -> str:
                if key not in body or body[key] is None:
                    return default
                val = body[key]
                if not isinstance(val, str):
                    raise ValueError(f"{key} must be a string")
                return val

            def _opt_bool(key: str) -> Optional[bool]:
                val = body.get(key)
                if val is None:
                    return None
                if not isinstance(val, bool):
                    raise ValueError(f"{key} must be a boolean or null")
                return val

            def _req_bool(key: str, default: bool) -> bool:
                if key not in body or body[key] is None:
                    return default
                val = body[key]
                if not isinstance(val, bool):
                    raise ValueError(f"{key} must be a boolean")
                return val

            def _opt_int(key: str) -> Optional[int]:
                val = body.get(key)
                if val is None:
                    return None
                if isinstance(val, bool) or not isinstance(val, int):
                    raise ValueError(f"{key} must be an integer or null")
                return val

            if path == "/api/scarlet/context/process":
                try:
                    obs = ProcessObservation(
                        running=_req_bool("running", False),
                        image_name=_opt_str("image_name"),
                        pid=_opt_int("pid"),
                        session_token=_opt_str("session_token"),
                        window_matched=_req_bool("window_matched", False),
                        foreground=_opt_bool("foreground"),
                    )
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                tracker.observe_process(obs)
                self._send_json(200, {"epoch": tracker.epoch, "process_status": tracker.snapshot(now_ms)["process_status"]})
                return

            if path == "/api/scarlet/context/log":
                try:
                    line = _req_str("line", "")
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                hint = tracker.ingest_log(line, now_ms)
                self._send_json(200, {"epoch": tracker.epoch, "accepted": hint is not None, "hint": hint})
                return

            if path == "/api/scarlet/context/frame":
                try:
                    cues = FrameCues(
                        observed_at_ms=now_ms,
                        source_ref=_req_str("source_ref", "frame"),
                        base_cap_panel=_opt_bool("base_cap_panel"),
                        exploration_hud=_opt_bool("exploration_hud"),
                        puzzle_map_cues=_opt_bool("puzzle_map_cues"),
                        story_gate=_opt_bool("story_gate"),
                        dialogue_ui=_opt_bool("dialogue_ui"),
                        combat_ui=_opt_bool("combat_ui"),
                        main_menu_ui=_opt_bool("main_menu_ui"),
                        transition_ui=_opt_bool("transition_ui"),
                        blocking_menu_ui=_opt_bool("blocking_menu_ui"),
                        verification_source=_opt_str("verification_source"),
                        verified_activity=_opt_str("verified_activity"),
                        verified_chapter=_opt_str("verified_chapter"),
                        verified_story_checkpoint=_opt_str("verified_story_checkpoint"),
                        verified_mission_id=_opt_int("verified_mission_id"),
                        verified_region_id=_opt_str("verified_region_id"),
                    )
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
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

            if path == "/api/scarlet/auto_step":
                from .vision import classify_hud_surface

                try:
                    image_path = _opt_str("image_path")
                    hud_info = None
                    exploration_hud = _opt_bool("exploration_hud")
                    base_cap_panel = _opt_bool("base_cap_panel")
                    source_ref = _req_str("source_ref", image_path or "auto_step")
                    verification_source = _opt_str("verification_source")
                    verified_activity = _opt_str("verified_activity")
                    verified_region_id = _opt_str("verified_region_id")
                    objective = _req_str("objective", "min_hp_then_steps")
                    if objective not in ("min_hp_then_steps", "min_steps_then_hp"):
                        raise ValueError(f"Unsupported objective: {objective}")
                    if image_path:
                        hud_info = classify_hud_surface(image_path)
                        exploration_hud = hud_info["exploration_hud"]
                        base_cap_panel = hud_info["base_cap_panel"]

                    cues = FrameCues(
                        observed_at_ms=now_ms,
                        source_ref=source_ref,
                        base_cap_panel=base_cap_panel,
                        exploration_hud=exploration_hud,
                        verification_source=verification_source,
                        verified_activity=verified_activity,
                        verified_region_id=verified_region_id,
                    )
                    tracker.observe_frame(cues)
                    result = plan_with_context_gate(
                        tracker,
                        active_world,
                        active_ruleset,
                        now_ms=now_ms,
                        world_state_complete=(active_world.initial_state.completeness == "fully_known_for_ruleset"),
                        objective=objective,
                    )
                    if hud_info is not None:
                        result["hud_surface"] = hud_info
                    self._send_json(200, result)
                except (ValueError, OSError, KeyError, TypeError, ImportError, RuntimeError) as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            if path == "/api/scarlet/settings":
                try:
                    raw_userdata = _opt_str("userdata_dir")
                    clear_pass = _req_bool("clear_passphrase", False)
                    raw_pass = _opt_str("save_passphrase")
                    remember = _req_bool("remember", True)
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                    return

                new_userdata = live_state["userdata_dir"]
                if raw_userdata is not None:
                    cand_dir = raw_userdata.strip()
                    if cand_dir:
                        if not Path(cand_dir).is_dir():
                            self._send_json(
                                400,
                                {"ok": False, "status": "INVALID_USERDATA", "error": f"存档目录不存在: {cand_dir}"},
                            )
                            return
                        new_userdata = cand_dir

                has_new_pass = (raw_pass is not None) and (raw_pass != "")
                if clear_pass:
                    new_pass: Optional[str] = None
                    new_source = "none"
                elif has_new_pass:
                    new_pass = raw_pass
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
                if remember and persist_enabled:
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

            if path == "/api/scarlet/window":
                try:
                    topmost = _opt_bool("topmost")
                    dock_side = _opt_str("dock_side")
                    dock_now = _req_bool("dock_now", False)
                    if dock_side is not None and dock_side not in ("right", "left", "free"):
                        raise ValueError(f"dock_side must be one of 'right', 'left', 'free', got {dock_side!r}")
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                    return
                if window_controller is None:
                    self._send_json(200, {"ok": False, "available": False})
                    return
                state = window_controller.update(
                    topmost=topmost,
                    dock_side=dock_side,
                    dock_now=dock_now,
                )
                self._send_json(200, {"ok": True, "available": True, "window_state": state})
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

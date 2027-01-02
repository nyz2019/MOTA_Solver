"""Read-only game process/window/log/frame context tracker for Chronicle of Scarlet.

Implements the 4-axis context model (process session, visual presentation,
activity, and progress anchor) with strict solver gating:
- Never inspects game memory, decrypts PCK/GDEC files, or injects into the game.
- Never guesses chapter/mission/activity from weak cues; UNKNOWN is first-class.
- Resets epoch and invalidates cached frames/anchors on process restart,
  session change, or save load (`Load at n`, `Load BackUp Save`).
"""
from __future__ import annotations

from collections import deque
import csv
from dataclasses import dataclass
import io
import json
import platform
import re
import subprocess
from typing import Optional

TARGET_EXECUTABLE = "ChronicleOfScarlet.exe"
VERIFIED_SOURCES = frozenset({"visible_game_ui", "user_verified"})
EXACT_ACTIVITIES = frozenset({
    "TOWER_SOLVING",
    "INTER_BATTLE_EXPLORATION",
    "STORY",
    "COMBAT",
    "FREE_EXPLORATION",
    "HUB_PREPARATION",
})

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_REGION_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{1,96}\Z")


def parse_log_line(raw: str) -> Optional[dict]:
    """Parse a single plaintext Godot log line using a strict whitelist.

    Returns structured hint fields or None for unrecognized lines; never retains
    unrelated raw user log content.
    """
    cleaned = _ANSI_RE.sub("", raw).strip()
    match = re.fullmatch(r"(Load|Save) at (\d+)", cleaned)
    if match:
        return {"kind": match.group(1).lower() + "_slot", "slot": int(match.group(2))}
    if cleaned == "Load BackUp Save":
        return {"kind": "load_backup"}
    if cleaned == "enter mainmenu procedure":
        return {"kind": "main_menu_hint"}
    if cleaned in ("enter maingame procedure", "GameManager Initialize"):
        return {"kind": "game_init_hint"}

    match = re.fullmatch(r"参数对象:(\{.*\})", cleaned)
    if match:
        try:
            data = json.loads(match.group(1))
        except (ValueError, TypeError):
            return None
        if isinstance(data, dict) and type(data.get("mission_id")) is int:
            first_mission = data.get("firstmission")
            return {
                "kind": "mission_parameter",
                "mission_id": data["mission_id"],
                "firstmission": first_mission if type(first_mission) is bool else None,
            }
        return None

    for kind, pattern in (
        ("region_unload", r"^卸载地图(.+)$"),
        ("region_reload_hint", r"^(.+?)已被卸载，正在重新加载"),
        ("region_overlap_warning", r"^(.+?)地图中出现了同类型事件"),
    ):
        match = re.match(pattern, cleaned)
        if match and _REGION_TOKEN_RE.fullmatch(match.group(1)):
            return {"kind": kind, "region_token": match.group(1)}
    return None


def parse_tasklist(text: str) -> list[dict]:
    """Parse Windows `tasklist /FO CSV /NH` output for target executable candidates."""
    matches: list[dict] = []
    for row in csv.reader(io.StringIO(text)):
        if len(row) >= 2 and row[0].strip().casefold() == TARGET_EXECUTABLE.casefold():
            try:
                pid = int(row[1].strip())
            except ValueError:
                continue
            matches.append({
                "image_name": row[0].strip(),
                "pid": pid,
                "window_verified": False,
            })
    return matches


def probe_windows_process() -> dict:
    """Read-only Windows process metadata probe (returns unsupported_os on Linux/macOS)."""
    if platform.system() != "Windows":
        return {"status": "unsupported_os", "candidates": []}
    result = subprocess.run(
        ["tasklist", "/FO", "CSV", "/NH", "/FI", f"IMAGENAME eq {TARGET_EXECUTABLE}"],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=5,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return {
        "status": "metadata_only" if result.returncode == 0 else "probe_failed",
        "candidates": parse_tasklist(result.stdout),
    }


@dataclass(frozen=True)
class ProcessObservation:
    """Read-only OS process & window binding observation."""

    running: bool
    image_name: Optional[str] = None
    pid: Optional[int] = None
    session_token: Optional[str] = None
    window_matched: bool = False
    foreground: Optional[bool] = None


@dataclass(frozen=True)
class FrameCues:
    """Externally observed visual & annotation cues for a single matched window frame.

    Missing cues must stay None (unknown) rather than defaulting to False/0.
    """

    observed_at_ms: int
    source_ref: str = "frame"
    base_cap_panel: Optional[bool] = None
    exploration_hud: Optional[bool] = None
    puzzle_map_cues: Optional[bool] = None
    story_gate: Optional[bool] = None
    dialogue_ui: Optional[bool] = None
    combat_ui: Optional[bool] = None
    main_menu_ui: Optional[bool] = None
    transition_ui: Optional[bool] = None
    blocking_menu_ui: Optional[bool] = None
    verification_source: Optional[str] = None
    verified_activity: Optional[str] = None
    verified_chapter: Optional[str] = None
    verified_story_checkpoint: Optional[str] = None
    verified_mission_id: Optional[int] = None
    verified_region_id: Optional[str] = None


class ContextTracker:
    """Four-axis context fusion & solver gatekeeper for live companion sessions."""

    def __init__(self, frame_ttl_ms: int = 1500):
        self.process: ProcessObservation = ProcessObservation(False)
        self.epoch: int = 0
        self.frame: Optional[FrameCues] = None
        self.frame_ttl_ms: int = frame_ttl_ms
        self.last_anchor: Optional[dict] = None
        self.last_load: Optional[dict] = None
        self.last_mission_parameter: Optional[dict] = None
        self.region_hints: deque[dict] = deque(maxlen=8)
        self.last_log_hint: Optional[dict] = None

    def _reset_epoch(self) -> None:
        self.epoch += 1
        self.frame = None
        self.last_anchor = None
        self.last_load = None
        self.last_mission_parameter = None
        self.region_hints.clear()
        self.last_log_hint = None

    def target_process(self) -> bool:
        p = self.process
        return bool(
            p.running
            and isinstance(p.pid, int)
            and not isinstance(p.pid, bool)
            and p.pid != 0
            and isinstance(p.image_name, str)
            and p.image_name.casefold() == TARGET_EXECUTABLE.casefold()
        )

    def observe_process(self, process: ProcessObservation) -> None:
        old_key = (self.process.running, self.process.image_name, self.process.pid, self.process.session_token)
        new_key = (process.running, process.image_name, process.pid, process.session_token)
        if old_key != new_key:
            self._reset_epoch()
        if not process.running or not process.window_matched:
            self.frame = None
        self.process = process

    def ingest_log(self, line: str, observed_at_ms: int) -> Optional[dict]:
        if not self.target_process():
            return None
        hint = parse_log_line(line)
        if hint is None:
            return None
        if hint["kind"] in ("load_slot", "load_backup"):
            self._reset_epoch()
            self.last_load = {**hint, "observed_at_ms": observed_at_ms, "epoch": self.epoch}
        stamped = {**hint, "observed_at_ms": observed_at_ms, "epoch": self.epoch}
        self.last_log_hint = stamped
        if hint["kind"] == "mission_parameter":
            self.last_mission_parameter = stamped
        if hint["kind"].startswith("region_"):
            self.region_hints.append(stamped)
        return stamped

    def observe_frame(self, cues: FrameCues) -> bool:
        if not self.target_process() or not self.process.window_matched:
            return False
        if self.frame is not None and cues.observed_at_ms < self.frame.observed_at_ms:
            return False
        self.frame = cues
        if isinstance(cues.verification_source, str) and cues.verification_source in VERIFIED_SOURCES and any(
            x is not None
            for x in (
                cues.verified_chapter,
                cues.verified_story_checkpoint,
                cues.verified_mission_id,
                cues.verified_region_id,
            )
        ):
            self.last_anchor = {
                "chapter": cues.verified_chapter,
                "story_checkpoint": cues.verified_story_checkpoint,
                "mission_id": cues.verified_mission_id,
                "region_id": cues.verified_region_id,
                "source_ref": cues.source_ref,
                "observed_at_ms": cues.observed_at_ms,
                "epoch": self.epoch,
            }
        return True

    def snapshot(
        self,
        now_ms: int,
        *,
        world_state_complete: bool = False,
        rule_model_verified: bool = False,
    ) -> dict:
        p = self.process
        out = {
            "schema_version": "1.1",
            "epoch": self.epoch,
            "process_status": "NOT_MATCHED",
            "pid": p.pid,
            "presentation": "UNKNOWN",
            "activity": "UNKNOWN",
            "activity_candidates": [],
            "confidence": "unknown",
            "chapter_id": None,
            "story_checkpoint_id": None,
            "mission_id": None,
            "current_region_id": None,
            "last_verified_anchor": self.last_anchor,
            "last_load_hint": self.last_load,
            "last_mission_parameter_hint": self.last_mission_parameter,
            "region_log_hints": list(self.region_hints),
            "fresh_frame": False,
            "frame_source_ref": None,
            "solver_allowed": False,
            "reasons": [],
        }

        if not self.target_process():
            out["process_status"] = "NOT_RUNNING" if not p.running else "NOT_MATCHED"
            out["reasons"].append("target executable not running or not matched")
            return out
        if not p.window_matched:
            out["process_status"] = "RUNNING_WINDOW_UNMATCHED"
            out["reasons"].append("no verified target window")
            return out
        out["process_status"] = "RUNNING_WINDOW_MATCHED"

        f = self.frame
        if f is None or not (0 <= now_ms - f.observed_at_ms <= self.frame_ttl_ms):
            out["reasons"].append("no fresh matched visual observation")
            return out

        out["fresh_frame"] = True
        out["frame_source_ref"] = f.source_ref
        trusted = isinstance(f.verification_source, str) and f.verification_source in VERIFIED_SOURCES
        if trusted:
            out["chapter_id"] = f.verified_chapter
            out["story_checkpoint_id"] = f.verified_story_checkpoint
            out["mission_id"] = f.verified_mission_id
            out["current_region_id"] = f.verified_region_id

        blocking = [
            name
            for name, val in (
                ("MAIN_MENU", f.main_menu_ui),
                ("TRANSITION", f.transition_ui),
                ("STORY_GATE", f.story_gate),
                ("DIALOGUE", f.dialogue_ui),
                ("COMBAT_UI", f.combat_ui),
                ("BLOCKING_MENU", f.blocking_menu_ui),
            )
            if val is True
        ]
        if set(blocking) == {"DIALOGUE", "STORY_GATE"}:
            blocking = ["STORY_GATE"]
        if len(blocking) > 1:
            out["presentation"] = "CONFLICT_UNKNOWN"
            out["reasons"].append("conflicting visual modal cues")
            return out
        if blocking:
            modal = blocking[0]
            out["presentation"] = modal
            out["activity"] = {
                "STORY_GATE": "STORY",
                "DIALOGUE": "STORY",
                "COMBAT_UI": "COMBAT",
                "MAIN_MENU": "MENU",
                "TRANSITION": "TRANSITION",
                "BLOCKING_MENU": "MENU",
            }[modal]
            out["confidence"] = "observed_surface"
            out["reasons"].append("visible blocking surface; never start tower solver")
            return out

        if f.base_cap_panel is True and f.exploration_hud is True:
            out["presentation"] = "CONFLICT_UNKNOWN"
            out["reasons"].append("both HUD variants simultaneously marked true")
            return out

        if f.base_cap_panel is True:
            out["presentation"] = "BASE_CAP_PANEL"
            out["activity_candidates"] = ["HUB_PREPARATION", "INTER_BATTLE_EXPLORATION", "STORY"]
        elif f.exploration_hud is True:
            out["presentation"] = "EXPLORATION_HUD"
            out["activity_candidates"] = ["TOWER_SOLVING", "INTER_BATTLE_EXPLORATION", "FREE_EXPLORATION"]
            if f.puzzle_map_cues is True:
                out["reasons"].append("tower-like map cues present; exact activity not established")

        if trusted and isinstance(f.verified_activity, str) and f.verified_activity in EXACT_ACTIVITIES:
            out["activity"] = f.verified_activity
            out["confidence"] = "verified_annotation"
        elif out["activity_candidates"]:
            out["confidence"] = "candidate_only"

        out["solver_allowed"] = bool(
            out["activity"] == "TOWER_SOLVING"
            and trusted
            and world_state_complete
            and rule_model_verified
            and p.foreground is True
            and p.session_token is not None
            and out["presentation"] == "EXPLORATION_HUD"
        )
        if not out["solver_allowed"]:
            out["reasons"].append(
                "exact tower context, foreground, complete state and verified rules all required"
            )
        return out

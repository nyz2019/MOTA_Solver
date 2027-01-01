"""Nord-themed Slay-the-Spire-2 AI-style native Qt 6 Advisor for Chronicle of Scarlet.

Highlights recommended monsters, doors, and pickups directly on an auto-zoomed room map
with floating recommendation percentage badges (`84%`, `62%`, ...), plain-Chinese
direction hints, instant Challenge Mode step-0 detection, and DPI-aware non-overlapping docking.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import os
from pathlib import Path
import sys
import time
from typing import Any, Optional

from PySide6.QtCore import QObject, QPointF, QRectF, QThread, QTimer, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QGuiApplication, QPainter, QPen
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from .advisor import generate_tactical_advice
from .companion import build_room_map_payload
from .desktop_overlay import (
    WindowRect,
    compute_non_overlapping_dock_geometry,
    discover_scarlet_userdata_dirs,
    find_windows_game_rect,
)
from .live_save import (
    DEFAULT_SCARLET_DB_DIR,
    LiveSaveSnapshot,
    SaveCorruptOrIncompleteError,
    SaveError,
    SavePassphraseMissingError,
    ScarletDatabase,
    ScarletSaveWatcher,
    align_snapshot_to_database,
    build_challenge_initial_snapshot,
    default_user_config_path,
    detect_godot_log_session_hint,
    load_scarlet_save_file,
    load_user_config,
    save_user_config,
)

APP_TITLE = "绯红编年史 · 战术顾问"

# Official Nord Color Palette (https://www.nordtheme.com/)
NORD = {
    "bg": "#2E3440",          # nord0 Polar Night
    "surface": "#3B4252",     # nord1
    "elevated": "#434C5E",    # nord2
    "border": "#4C566A",      # nord3
    "muted": "#A7B1C2",       # readable cool gray-snow
    "secondary": "#D8DEE9",   # nord4 Snow Storm
    "text": "#ECEFF4",        # nord6
    "teal": "#8FBCBB",        # nord7 Frost
    "frost": "#88C0D0",       # nord8 Frost (primary highlight / hero)
    "blue": "#81A1C1",        # nord9 Frost
    "deep_blue": "#5E81AC",   # nord10 Frost (primary button)
    "red": "#BF616A",         # nord11 Aurora
    "orange": "#D08770",      # nord12 Aurora
    "yellow": "#EBCB8B",      # nord13 Aurora
    "green": "#A3BE8C",       # nord14 Aurora (#1 pick)
    "purple": "#B48EAD",      # nord15 Aurora (teleports)
}

EVENT_LABELS = {
    "initial": "已同步",
    "unchanged": "实时",
    "step": "新步骤",
    "room_change": "切房",
    "undo_or_load": "撤回/读档",
    "mission_change": "切换关卡",
    "challenge_preview": "挑战开局",
    "auth_required": "待解锁",
    "auth_invalid": "口令错误",
    "unconfigured": "待配置",
}

SOURCE_LABELS = {
    "user_config": "已记住（本机配置）",
    "env": "来自环境变量",
    "env_config": "来自 MOTA_SCARLET_CONFIG",
    "arg": "来自启动参数",
    "ui": "当前会话已输入",
    "none": "未配置",
}

DELTA_LABELS = {
    "hp": "HP",
    "max_hp": "上限",
    "mp": "MP",
    "atk": "攻",
    "def": "防",
    "mdef": "盾",
    "spd": "速",
    "gold": "金",
    "blood_point": "血点",
}

CHALLENGE_OPTIONS: list[tuple[str, str]] = [
    ("auto", "实时存档"),
    ("C1_Relic", "C1 王女摇篮"),
    ("C2_Temple", "C2 我心破碎"),
    ("C3_AlchemistTower", "C3 绯染灾变"),
    ("C4_Clocktower", "C4 铭刻过去之钟"),
    ("C5_Trials5", "C5 禁忌的游戏"),
    ("C6_Juggernaut", "C6 赤红潜行者"),
]

DOCK_LABELS = {"free": "不遮挡", "right": "右侧贴靠", "left": "左侧贴靠"}
DOCK_ORDER = ("free", "right", "left")

APP_QSS = f"""
QWidget {{
    background-color: {NORD["bg"]};
    color: {NORD["text"]};
    font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
    font-size: 12.5px;
}}
QMainWindow, QDialog {{
    background-color: {NORD["bg"]};
}}
QFrame#HeaderBar {{
    background-color: {NORD["surface"]};
    border-bottom: 1px solid {NORD["border"]};
}}
QFrame#Card, QFrame#HeroCard, QFrame#UnlockCard {{
    background-color: {NORD["surface"]};
    border: 1px solid {NORD["border"]};
    border-radius: 8px;
}}
QFrame#ActionCard {{
    background-color: {NORD["surface"]};
    border: 1px solid {NORD["border"]};
    border-radius: 8px;
}}
QFrame#ActionCard:hover {{
    background-color: {NORD["elevated"]};
    border-color: {NORD["frost"]};
}}
QFrame#Divider {{
    background-color: {NORD["elevated"]};
    max-height: 1px;
    min-height: 1px;
}}
QLabel {{
    background: transparent;
    border: none;
}}
QLabel#Muted {{
    color: {NORD["muted"]};
    font-size: 11.5px;
}}
QLabel#SectionTitle {{
    color: {NORD["frost"]};
    font-size: 11px;
    font-weight: 600;
}}
QLabel#Pill {{
    background-color: {NORD["elevated"]};
    border: 1px solid {NORD["border"]};
    border-radius: 10px;
    padding: 2px 8px;
    color: {NORD["secondary"]};
    font-size: 11px;
}}
QLabel#DirPill {{
    background-color: rgba(136, 192, 208, 0.14);
    border: 1px solid rgba(136, 192, 208, 0.40);
    border-radius: 4px;
    padding: 1px 6px;
    color: {NORD["frost"]};
    font-size: 11px;
    font-weight: 600;
}}
QLabel#WarnBar {{
    background-color: rgba(235, 203, 139, 0.12);
    border: 1px solid rgba(235, 203, 139, 0.40);
    border-radius: 6px;
    color: {NORD["yellow"]};
    padding: 5px 8px;
    font-size: 11px;
}}
QLabel#ErrorBanner {{
    background-color: rgba(191, 97, 106, 0.18);
    border: 1px solid rgba(191, 97, 106, 0.50);
    border-radius: 6px;
    color: {NORD["text"]};
    padding: 6px 9px;
    font-size: 11.5px;
}}
QLabel#SuccessBanner {{
    background-color: rgba(163, 190, 140, 0.16);
    border: 1px solid rgba(163, 190, 140, 0.45);
    border-radius: 6px;
    color: {NORD["green"]};
    padding: 6px 9px;
    font-size: 11.5px;
}}
QPushButton {{
    background-color: {NORD["elevated"]};
    border: 1px solid {NORD["border"]};
    border-radius: 6px;
    padding: 4px 8px;
    color: {NORD["text"]};
    font-size: 11.5px;
    font-weight: 500;
}}
QPushButton:hover {{
    background-color: {NORD["border"]};
}}
QPushButton:checked {{
    border-color: {NORD["frost"]};
    color: {NORD["frost"]};
    background-color: rgba(136, 192, 208, 0.14);
}}
QPushButton#PrimaryBtn {{
    background-color: {NORD["deep_blue"]};
    border: 1px solid {NORD["blue"]};
    color: {NORD["text"]};
    padding: 7px 14px;
    font-weight: 600;
}}
QPushButton#PrimaryBtn:hover {{
    background-color: {NORD["blue"]};
}}
QPushButton#DangerBtn {{
    background-color: transparent;
    border: 1px solid rgba(191, 97, 106, 0.55);
    color: {NORD["red"]};
    padding: 5px 10px;
}}
QPushButton#DangerBtn:hover {{
    background-color: rgba(191, 97, 106, 0.18);
}}
QPushButton#SegTab {{
    background-color: transparent;
    border: 1px solid transparent;
    border-radius: 6px;
    padding: 5px 12px;
    color: {NORD["muted"]};
    font-weight: 600;
    font-size: 12px;
}}
QPushButton#SegTab:hover {{
    color: {NORD["text"]};
    background-color: {NORD["elevated"]};
}}
QPushButton#SegTab:checked {{
    color: {NORD["text"]};
    background-color: {NORD["surface"]};
    border: 1px solid {NORD["frost"]};
}}
QPushButton#RoutePill {{
    background-color: {NORD["surface"]};
    border: 1px solid {NORD["border"]};
    border-radius: 6px;
    padding: 6px 10px;
    text-align: left;
    color: {NORD["secondary"]};
    font-size: 11.5px;
}}
QPushButton#RoutePill:checked {{
    background-color: rgba(136, 192, 208, 0.12);
    border: 1px solid {NORD["frost"]};
    color: {NORD["text"]};
}}
QLineEdit, QComboBox {{
    background-color: {NORD["bg"]};
    border: 1px solid {NORD["border"]};
    border-radius: 6px;
    padding: 4px 8px;
    color: {NORD["text"]};
    font-size: 11.5px;
}}
QLineEdit:focus, QComboBox:focus {{
    border-color: {NORD["frost"]};
}}
QComboBox::drop-down {{
    border: none;
    width: 18px;
}}
QComboBox QAbstractItemView {{
    background-color: {NORD["surface"]};
    border: 1px solid {NORD["border"]};
    selection-background-color: {NORD["elevated"]};
    color: {NORD["text"]};
}}
QCheckBox {{
    background: transparent;
    color: {NORD["secondary"]};
    spacing: 7px;
    font-size: 12px;
}}
QCheckBox::indicator {{
    width: 15px;
    height: 15px;
    border: 1px solid {NORD["border"]};
    border-radius: 4px;
    background-color: {NORD["bg"]};
}}
QCheckBox::indicator:checked {{
    background-color: {NORD["frost"]};
    border-color: {NORD["frost"]};
}}
QProgressBar {{
    background-color: {NORD["bg"]};
    border: none;
    border-radius: 3px;
    min-height: 5px;
    max-height: 5px;
}}
QProgressBar#HpBar::chunk {{ background-color: {NORD["red"]}; border-radius: 3px; }}
QProgressBar#MpBar::chunk {{ background-color: {NORD["frost"]}; border-radius: 3px; }}
QProgressBar#PctBar1::chunk {{ background-color: {NORD["green"]}; border-radius: 2px; }}
QProgressBar#PctBar2::chunk {{ background-color: {NORD["frost"]}; border-radius: 2px; }}
QProgressBar#PctBar3::chunk {{ background-color: {NORD["blue"]}; border-radius: 2px; }}
QProgressBar#RadarBar::chunk {{ background-color: {NORD["green"]}; border-radius: 2px; }}
QScrollArea {{ border: none; background: transparent; }}
QScrollBar:vertical {{ background: transparent; width: 7px; }}
QScrollBar::handle:vertical {{ background: {NORD["border"]}; border-radius: 3px; min-height: 24px; }}
QScrollBar::handle:vertical:hover {{ background: {NORD["blue"]}; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
QToolTip {{
    background-color: {NORD["surface"]};
    color: {NORD["text"]};
    border: 1px solid {NORD["frost"]};
    padding: 4px 8px;
    font-size: 11.5px;
}}
"""


def resolve_default_db_dir() -> Path:
    if getattr(sys, "frozen", False):
        exe_side = Path(sys.executable).resolve().parent / "datasets" / "scarlet"
        if (exe_side / "index.json").is_file():
            return exe_side
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            bundled = Path(meipass) / "datasets" / "scarlet"
            if (bundled / "index.json").is_file():
                return bundled
    return DEFAULT_SCARLET_DB_DIR


def _clear_layout(layout: QVBoxLayout | QHBoxLayout) -> None:
    while layout.count():
        item = layout.takeAt(0)
        w = item.widget()
        if w is not None:
            w.deleteLater()
        else:
            sub = item.layout()
            if sub is not None:
                _clear_layout(sub)  # type: ignore[arg-type]


def _make_divider() -> QFrame:
    d = QFrame()
    d.setObjectName("Divider")
    d.setFrameShape(QFrame.HLine)
    return d


def _dot_style(color: str) -> str:
    return (
        f"background-color: {color}; border-radius: 4px; "
        f"min-width: 8px; max-width: 8px; min-height: 8px; max-height: 8px;"
    )


def _rank_color(rank: int, action_type: str = "") -> str:
    if rank == 1:
        return NORD["green"]
    if rank == 2:
        return NORD["frost"]
    if action_type == "open_door":
        return NORD["yellow"]
    return NORD["blue"]


@dataclass
class AdvisorPollResult:
    status: str  # "OK" | "EMPTY" | "PASSPHRASE_REQUIRED" | "PASSPHRASE_INVALID" | "NO_USERDATA_CONFIGURED" | "ERROR"
    event: str
    elapsed_ms: float = 0.0
    hint: str = ""
    error: str = ""
    delta_stats: dict[str, int] | None = None
    advice: dict[str, Any] | None = None
    room_map: dict[str, Any] | None = None
    source_mode: str = "auto"  # "auto" | challenge id like "C1_Relic"


class AdvisorWorker(QObject):
    """Background watcher supporting live saves, fresh Challenge Mode log detection, and step-0 preview."""

    poll_finished = Signal(object)  # AdvisorPollResult
    settings_applied = Signal(object)  # dict

    def __init__(
        self,
        *,
        db_dir: Path,
        userdata_dir: Optional[str],
        passphrase: Optional[str],
        passphrase_source: str,
        config_path: Path,
        persist_enabled: bool = True,
        top_k: int = 5,
        top_routes: int = 4,
    ) -> None:
        super().__init__()
        self.db_dir = Path(db_dir)
        self.userdata_dir = userdata_dir
        self.passphrase = passphrase
        self.passphrase_source = passphrase_source
        self.config_path = Path(config_path)
        self.persist_enabled = bool(persist_enabled)
        self.top_k = int(top_k)
        self.top_routes = int(top_routes)

        self._db: Optional[ScarletDatabase] = None
        self._watcher: Optional[ScarletSaveWatcher] = (
            ScarletSaveWatcher(userdata_dir, passphrase=passphrase) if userdata_dir else None
        )
        self._forced_challenge: Optional[str] = None
        self._baseline_save_mtime_ns: int = 0
        self._last_log_mtime_ns: int = 0
        self._cache_key: Optional[tuple[Any, ...]] = None
        self._cached_advice: Optional[dict[str, Any]] = None
        self._cached_room_map: Optional[dict[str, Any]] = None
        self._last_delta: dict[str, int] = {}

    def _get_db(self) -> ScarletDatabase:
        if self._db is None:
            self._db = ScarletDatabase(self.db_dir)
        return self._db

    def _latest_save_mtime_ns(self) -> int:
        if self._watcher is None:
            return 0
        latest = self._watcher.scan_latest_file()
        if latest is None:
            return 0
        try:
            return latest.stat().st_mtime_ns
        except OSError:
            return 0

    def _evaluate_snapshot(self, snap: LiveSaveSnapshot) -> tuple[dict[str, Any], Optional[dict[str, Any]]]:
        key = (snap.content_hash, self.top_k, 3, self.top_routes, 7)
        if self._cache_key == key and self._cached_advice is not None:
            return self._cached_advice, self._cached_room_map
        db = self._get_db()
        residual = align_snapshot_to_database(snap, db)
        report = generate_tactical_advice(
            residual,
            db,
            top_k=self.top_k,
            max_room_hops=3,
            include_routes=True,
            top_routes=self.top_routes,
            route_horizon=7,
        )
        advice = report.to_dict()
        room_map = build_room_map_payload(residual, db)
        self._cache_key = key
        self._cached_advice = advice
        self._cached_room_map = room_map
        return advice, room_map

    def set_challenge_preview(self, challenge_key: str) -> None:
        if not challenge_key or challenge_key == "auto":
            self._forced_challenge = None
            self.poll_once()
            return
        self._forced_challenge = challenge_key
        self._baseline_save_mtime_ns = self._latest_save_mtime_ns()
        self.poll_once()

    def _match_challenge_from_log(self, hint: dict[str, Any]) -> Optional[str]:
        db = self._get_db()
        mid = hint.get("mission_id")
        if mid is not None:
            for meta in db.index.get("levels", {}).get("challenge", []):
                if meta.get("mission_id") == mid:
                    return str(meta["id"])
        room_hints = hint.get("room_hints") or []
        if room_hints:
            for meta in db.index.get("levels", {}).get("challenge", []):
                key = str(meta.get("mission_key") or "")
                if key and any(r.startswith(key) for r in room_hints):
                    return str(meta["id"])
        return None

    def _emit_challenge_preview(self, challenge_id: str, t0: float) -> bool:
        db = self._get_db()
        snap = build_challenge_initial_snapshot(db, challenge_id)
        if snap is None:
            return False
        advice, room_map = self._evaluate_snapshot(snap)
        self.poll_finished.emit(
            AdvisorPollResult(
                status="OK",
                event="challenge_preview",
                elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 1),
                delta_stats={},
                advice=advice,
                room_map=room_map,
                source_mode=challenge_id,
            )
        )
        return True

    def poll_once(self) -> None:
        t0 = time.perf_counter()
        # Manual Challenge Mode preview until a newer live autosave lands
        if self._forced_challenge:
            cur_mtime = self._latest_save_mtime_ns()
            if cur_mtime > self._baseline_save_mtime_ns and cur_mtime > 0:
                self._forced_challenge = None
            else:
                try:
                    if self._emit_challenge_preview(self._forced_challenge, t0):
                        return
                except Exception as exc:
                    self.poll_finished.emit(
                        AdvisorPollResult(status="ERROR", event="error", error=f"挑战开局加载失败：{exc}")
                    )
                    return

        if self._watcher is None:
            self.poll_finished.emit(
                AdvisorPollResult(
                    status="NO_USERDATA_CONFIGURED",
                    event="unconfigured",
                    hint="请选择或填写《绯红编年史》的 Godot 存档目录（含 autoSave*.save）",
                )
            )
            return

        # Auto-detect fresh Challenge Mode launch from godot.log before first autosave exists
        latest_save_mtime = self._latest_save_mtime_ns()
        log_hint = detect_godot_log_session_hint(
            self._watcher.userdata_dir, after_mtime_ns=max(latest_save_mtime, self._last_log_mtime_ns)
        )
        if log_hint is not None:
            self._last_log_mtime_ns = int(log_hint.get("log_mtime_ns") or 0)
            if log_hint.get("fresh_game_init"):
                matched_cid = self._match_challenge_from_log(log_hint)
                if matched_cid:
                    self._forced_challenge = matched_cid
                    self._baseline_save_mtime_ns = latest_save_mtime
                    if self._emit_challenge_preview(matched_cid, t0):
                        return

        try:
            ev = self._watcher.poll()
        except SavePassphraseMissingError as exc:
            self.poll_finished.emit(
                AdvisorPollResult(
                    status="PASSPHRASE_REQUIRED",
                    event="auth_required",
                    elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 1),
                    hint="请输入游戏存档加密口令（验证一次后自动记住）",
                    error=str(exc),
                )
            )
            return
        except SaveCorruptOrIncompleteError as exc:
            msg = str(exc)
            is_auth = ("MD5" in msg) or ("passphrase" in msg.lower())
            self.poll_finished.emit(
                AdvisorPollResult(
                    status="PASSPHRASE_INVALID" if is_auth else "ERROR",
                    event="auth_invalid" if is_auth else "error",
                    elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 1),
                    hint="存档口令验证失败，请确认后重新输入" if is_auth else msg,
                    error=msg,
                )
            )
            return
        except SaveError as exc:
            self.poll_finished.emit(
                AdvisorPollResult(
                    status="ERROR",
                    event="error",
                    elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 1),
                    error=str(exc),
                )
            )
            return

        if ev.snapshot is None:
            self.poll_finished.emit(
                AdvisorPollResult(
                    status="EMPTY",
                    event=ev.kind,
                    elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 1),
                )
            )
            return

        try:
            advice, room_map = self._evaluate_snapshot(ev.snapshot)
        except Exception as exc:
            self.poll_finished.emit(
                AdvisorPollResult(
                    status="ERROR",
                    event="error",
                    elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 1),
                    error=f"求解异常: {exc}",
                )
            )
            return

        if ev.kind != "unchanged":
            self._last_delta = dict(ev.delta_stats)
        self.poll_finished.emit(
            AdvisorPollResult(
                status="OK",
                event=ev.kind,
                elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 1),
                delta_stats=dict(self._last_delta),
                advice=advice,
                room_map=room_map,
                source_mode="auto",
            )
        )

    def apply_settings(self, req: dict[str, Any]) -> None:
        new_userdata = self.userdata_dir
        cand_dir = str(req.get("userdata_dir") or "").strip()
        if cand_dir:
            if not Path(cand_dir).is_dir():
                self.settings_applied.emit({"ok": False, "error": f"存档目录不存在：{cand_dir}"})
                return
            new_userdata = cand_dir

        clear_pass = bool(req.get("clear_passphrase", False))
        raw_pass = req.get("save_passphrase")
        has_new_pass = isinstance(raw_pass, str) and raw_pass != ""
        if clear_pass:
            new_pass: Optional[str] = None
            new_source = "none"
        elif has_new_pass:
            new_pass = raw_pass
            new_source = "ui"
        else:
            new_pass = self.passphrase
            new_source = self.passphrase_source

        verified_save: Optional[str] = None
        if new_pass and new_userdata and Path(new_userdata).is_dir():
            probe = ScarletSaveWatcher(new_userdata, passphrase=new_pass)
            latest = probe.scan_latest_file()
            if latest is not None:
                try:
                    load_scarlet_save_file(latest, passphrase=new_pass)
                    verified_save = latest.name
                except SaveCorruptOrIncompleteError:
                    self.settings_applied.emit(
                        {
                            "ok": False,
                            "status": "PASSPHRASE_INVALID",
                            "error": "口令校验失败（存档解密 MD5 不匹配），请确认输入的是游戏存档加密口令。",
                        }
                    )
                    return
                except OSError:
                    pass

        self.userdata_dir = new_userdata
        self.passphrase = new_pass
        self.passphrase_source = new_source
        self._watcher = ScarletSaveWatcher(new_userdata, passphrase=new_pass) if new_userdata else None
        self._cache_key = None
        self._cached_advice = None
        self._cached_room_map = None
        self._last_delta = {}

        remembered = False
        if bool(req.get("remember", True)) and self.persist_enabled:
            updates: dict[str, Any] = {}
            remove_keys: tuple[str, ...] = ()
            if new_userdata:
                updates["userdata_dir"] = new_userdata
            if clear_pass:
                remove_keys = ("save_passphrase", "save_pass")
            elif has_new_pass and new_pass:
                updates["save_passphrase"] = new_pass
                self.passphrase_source = "user_config"
            if updates or remove_keys:
                save_user_config(updates, remove_keys=remove_keys, config_path=self.config_path)
                remembered = True

        self.settings_applied.emit(
            {
                "ok": True,
                "has_passphrase": bool(self.passphrase),
                "passphrase_source": self.passphrase_source,
                "userdata_dir": self.userdata_dir,
                "remembered": remembered,
                "verified_save": verified_save,
                "cleared": clear_pass,
            }
        )
        self.poll_once()


class RoomMinimapWidget(QWidget):
    """Slay-the-Spire-2 AI-style zoomed Nord room map with highlighted targets & floating % badges."""

    DOOR_COLORS = {
        "yellow": NORD["yellow"],
        "blue": NORD["frost"],
        "red": NORD["red"],
        "green": NORD["green"],
        "generic": NORD["muted"],
    }

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._room_map: Optional[dict[str, Any]] = None
        self._recs: list[dict[str, Any]] = []
        self._route: Optional[dict[str, Any]] = None
        self._show_route: bool = False
        self._focused_pos: Optional[tuple[int, int]] = None
        self._hitboxes: list[tuple[QRectF, str]] = []
        self.setMinimumHeight(290)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setMouseTracking(True)

    def set_data(
        self,
        room_map: Optional[dict[str, Any]],
        recs: Optional[list[dict[str, Any]]] = None,
        route: Optional[dict[str, Any]] = None,
        *,
        show_route: bool = False,
    ) -> None:
        self._room_map = room_map
        self._recs = list(recs or ())
        self._route = route
        self._show_route = bool(show_route)
        self.update()

    def set_focused_pos(self, pos: Optional[tuple[int, int]]) -> None:
        if pos != self._focused_pos:
            self._focused_pos = pos
            self.update()

    def _compute_viewport(self, rm: dict[str, Any]) -> tuple[int, int, int, int]:
        W = max(1, int(rm.get("width", 25)))
        H = max(1, int(rm.get("height", 15)))
        hero_pos = rm.get("hero_pos") or [W // 2, H // 2]
        room_id = rm.get("room_id")

        focus_pts: list[tuple[int, int]] = [(int(hero_pos[0]), int(hero_pos[1]))]
        for r in self._recs:
            if r.get("room_id") == room_id and isinstance(r.get("pos"), list):
                focus_pts.append((int(r["pos"][0]), int(r["pos"][1])))

        xs = [pt[0] for pt in focus_pts]
        ys = [pt[1] for pt in focus_pts]
        margin_x, margin_y = 4, 3
        x0 = max(0, min(xs) - margin_x)
        x1 = min(W - 1, max(xs) + margin_x)
        y0 = max(0, min(ys) - margin_y)
        y1 = min(H - 1, max(ys) + margin_y)

        # Keep a comfortable minimum window so context around hero stays legible
        min_w = min(W, 15)
        min_h = min(H, 11)
        while (x1 - x0 + 1) < min_w:
            if x0 > 0:
                x0 -= 1
            if (x1 - x0 + 1) < min_w and x1 < W - 1:
                x1 += 1
        while (y1 - y0 + 1) < min_h:
            if y0 > 0:
                y0 -= 1
            if (y1 - y0 + 1) < min_h and y1 < H - 1:
                y1 += 1
        return x0, y0, x1, y1

    def paintEvent(self, _event) -> None:  # type: ignore[override]
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.fillRect(self.rect(), QColor(NORD["bg"]))
        self._hitboxes = []

        rm = self._room_map
        if not rm:
            p.setPen(QColor(NORD["muted"]))
            p.drawText(self.rect(), Qt.AlignCenter, "当前房间暂无地图数据")
            return

        room_id = rm.get("room_id")
        x0, y0, x1, y1 = self._compute_viewport(rm)
        vw = max(1, x1 - x0 + 1)
        vh = max(1, y1 - y0 + 1)
        pad = 12.0
        cell = max(16.0, min((self.width() - 2 * pad) / vw, (self.height() - 2 * pad) / vh))
        ox = (self.width() - cell * vw) / 2.0
        oy = (self.height() - cell * vh) / 2.0

        def _tile_rect(tx: int, ty: int) -> QRectF:
            return QRectF(ox + (tx - x0) * cell, oy + (ty - y0) * cell, cell, cell)

        def _in_view(tx: int, ty: int) -> bool:
            return x0 <= tx <= x1 and y0 <= ty <= y1

        # Floor plate
        p.setPen(QPen(QColor(NORD["border"]), 1))
        p.setBrush(QColor("#272C36"))
        p.drawRoundedRect(QRectF(ox, oy, vw * cell, vh * cell), 6, 6)

        # Subtle tile gridlines
        p.setPen(QPen(QColor("#323946"), 0.6))
        for gx in range(vw + 1):
            px = ox + gx * cell
            p.drawLine(QPointF(px, oy), QPointF(px, oy + vh * cell))
        for gy in range(vh + 1):
            py = oy + gy * cell
            p.drawLine(QPointF(ox, py), QPointF(ox + vw * cell, py))

        # Walls & water
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(NORD["elevated"]))
        for wx, wy in rm.get("walls") or ():
            if _in_view(wx, wy):
                tr = _tile_rect(wx, wy).adjusted(0.8, 0.8, -0.8, -0.8)
                p.drawRoundedRect(tr, 2.5, 2.5)
        p.setBrush(QColor("#3D4B5E"))
        for wx, wy in rm.get("water") or ():
            if _in_view(wx, wy):
                p.drawRect(_tile_rect(wx, wy))

        rec_by_pos: dict[tuple[int, int], dict[str, Any]] = {}
        for r in self._recs:
            if r.get("room_id") == room_id and isinstance(r.get("pos"), list):
                pos_t = (int(r["pos"][0]), int(r["pos"][1]))
                if pos_t not in rec_by_pos:
                    rec_by_pos[pos_t] = r

        small_font = QFont("Microsoft YaHei UI", max(7, int(cell * 0.34)), QFont.Bold)
        p.setFont(small_font)

        # Quiet background teleports
        for t in rm.get("teleports") or ():
            tx, ty = int(t["pos"][0]), int(t["pos"][1])
            if not _in_view(tx, ty):
                continue
            tr = _tile_rect(tx, ty).adjusted(cell * 0.14, cell * 0.14, -cell * 0.14, -cell * 0.14)
            p.setPen(QPen(QColor(NORD["purple"]), 1.2))
            p.setBrush(QColor(180, 142, 173, 70))
            p.drawRoundedRect(tr, 4, 4)
            p.setPen(QColor(NORD["purple"]))
            p.drawText(tr, Qt.AlignCenter, "传")
            self._hitboxes.append((tr, f"传送 → {t.get('target_room', '')} ({tx},{ty})"))

        # Doors
        for d in rm.get("doors") or ():
            dx, dy = int(d["pos"][0]), int(d["pos"][1])
            if not _in_view(dx, dy):
                continue
            rec = rec_by_pos.get((dx, dy))
            tr = _tile_rect(dx, dy).adjusted(cell * 0.10, cell * 0.10, -cell * 0.10, -cell * 0.10)
            c = QColor(self.DOOR_COLORS.get(d.get("color", "generic"), NORD["muted"]))
            if rec:
                p.setBrush(QColor(c.red(), c.green(), c.blue(), 190))
                p.setPen(QPen(QColor(NORD["bg"]), 1.0))
            else:
                p.setBrush(QColor(c.red(), c.green(), c.blue(), 80))
                p.setPen(QPen(c, 1.0))
            p.drawRoundedRect(tr, 3.5, 3.5)
            p.setPen(QColor(NORD["bg"] if rec else c.name()))
            p.drawText(tr, Qt.AlignCenter, "门")
            tip = f"{d.get('name', '门')} ({dx},{dy})"
            if rec:
                tip += f" · 建议 {rec.get('recommend_pct', 0)}% ({rec.get('short_tag', '')})"
            self._hitboxes.append((tr, tip))

        # Pickups
        for pk in rm.get("pickups") or ():
            px, py = int(pk["pos"][0]), int(pk["pos"][1])
            if not _in_view(px, py):
                continue
            rec = rec_by_pos.get((px, py))
            tr = _tile_rect(px, py)
            c = QColor(NORD["yellow"] if pk.get("is_seed") else NORD["green"])
            rad = cell * (0.31 if rec else 0.22)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(c.red(), c.green(), c.blue(), 220 if rec else 120))
            p.drawEllipse(tr.center(), rad, rad)
            if rec and cell >= 20:
                p.setPen(QColor(NORD["bg"]))
                p.drawText(tr, Qt.AlignCenter, "种" if pk.get("is_seed") else "拿")
            tip = f"{pk.get('name', '道具')} ({px},{py})"
            if rec:
                tip += f" · 建议 {rec.get('recommend_pct', 0)}% ({rec.get('short_tag', '')})"
            self._hitboxes.append((tr, tip))

        # Monsters
        for m in rm.get("monsters") or ():
            mx, my = int(m["pos"][0]), int(m["pos"][1])
            if not _in_view(mx, my):
                continue
            rec = rec_by_pos.get((mx, my))
            tr = _tile_rect(mx, my)
            c = QColor(NORD["red"])
            rad = cell * (0.35 if rec else 0.24)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(c.red(), c.green(), c.blue(), 215 if rec else 110))
            p.drawEllipse(tr.center(), rad, rad)
            if cell >= 20:
                p.setPen(QColor(NORD["text"] if rec else "#F0C8CC"))
                p.drawText(tr, Qt.AlignCenter, "怪")
            tip = f"{m.get('name', '怪物')} ({mx},{my})"
            if rec:
                tip += f" · 建议 {rec.get('recommend_pct', 0)}% ({rec.get('short_tag', '')})"
            self._hitboxes.append((tr, tip))

        # Optional route polyline (when in 路线 tab)
        hero_pos = rm.get("hero_pos")
        if self._show_route and self._route and self._route.get("steps"):
            in_room = [
                st for st in self._route["steps"] if st.get("room_id") == room_id and isinstance(st.get("pos"), list)
            ]
            if in_room and hero_pos:
                p.setPen(QPen(QColor(NORD["yellow"]), 2.0, Qt.DashLine))
                prev = _tile_rect(int(hero_pos[0]), int(hero_pos[1])).center()
                for st in in_room:
                    nxt = _tile_rect(int(st["pos"][0]), int(st["pos"][1])).center()
                    p.drawLine(prev, nxt)
                    prev = nxt
            for st in in_room:
                sx, sy = int(st["pos"][0]), int(st["pos"][1])
                if not _in_view(sx, sy):
                    continue
                center = _tile_rect(sx, sy).center()
                rad = max(8.0, cell * 0.42)
                p.setPen(QPen(QColor(NORD["yellow"]), 1.8))
                p.setBrush(QColor(NORD["bg"]))
                p.drawEllipse(center, rad, rad)
                p.setFont(QFont("Segoe UI", max(8, int(cell * 0.42)), QFont.Bold))
                p.drawText(QRectF(center.x() - rad, center.y() - rad, 2 * rad, 2 * rad), Qt.AlignCenter, str(st["step_index"]))

        # Hero marker (bold Nord Frost circle with 我)
        if hero_pos and _in_view(int(hero_pos[0]), int(hero_pos[1])):
            hx, hy = int(hero_pos[0]), int(hero_pos[1])
            tr = _tile_rect(hx, hy)
            p.setPen(QPen(QColor(NORD["frost"]), 2.0))
            p.setBrush(QColor(136, 192, 208, 42))
            p.drawEllipse(tr.center(), cell * 0.48, cell * 0.48)
            p.setPen(QPen(QColor(NORD["bg"]), 1.2))
            p.setBrush(QColor(NORD["frost"]))
            p.drawEllipse(tr.center(), cell * 0.36, cell * 0.36)
            p.setPen(QColor(NORD["bg"]))
            p.setFont(QFont("Microsoft YaHei UI", max(8, int(cell * 0.36)), QFont.Bold))
            p.drawText(tr, Qt.AlignCenter, "我")
            self._hitboxes.append((tr, f"我方位置 ({hx},{hy})"))

        # Slay-the-Spire-2 AI Highlight Frames + Floating % Badges
        badge_font = QFont("Microsoft YaHei UI", 9, QFont.Bold)
        p.setFont(badge_font)
        fm = QFontMetricsF(badge_font)
        placed_badges: list[QRectF] = []

        for r in self._recs:
            if r.get("room_id") != room_id or not isinstance(r.get("pos"), list):
                continue
            tx, ty = int(r["pos"][0]), int(r["pos"][1])
            if not _in_view(tx, ty):
                continue
            rank = int(r.get("rank", 1))
            color = QColor(_rank_color(rank, str(r.get("action_type", ""))))
            is_focused = (self._focused_pos == (tx, ty))
            tr = _tile_rect(tx, ty).adjusted(1.0, 1.0, -1.0, -1.0)

            # Soft glow fill + thick crisp border
            p.setBrush(QColor(color.red(), color.green(), color.blue(), 75 if is_focused else 34))
            p.setPen(QPen(QColor(NORD["text"]) if is_focused else color, 3.0 if is_focused else 2.4))
            p.drawRoundedRect(tr, 5, 5)

            pct = int(r.get("recommend_pct", 0))
            tag = str(r.get("short_tag") or "")
            label_text = f"{pct}% {tag}".strip() if (rank <= 2 and tag) else f"{pct}%"
            bw = fm.horizontalAdvance(label_text) + 12.0
            bh = fm.height() + 4.0

            candidates = [
                QRectF(tr.right() + 4, tr.top() - 2, bw, bh),
                QRectF(tr.left() - bw - 4, tr.top() - 2, bw, bh),
                QRectF(tr.center().x() - bw / 2, tr.top() - bh - 3, bw, bh),
                QRectF(tr.center().x() - bw / 2, tr.bottom() + 3, bw, bh),
            ]
            chosen: Optional[QRectF] = None
            bounds = QRectF(4, 4, self.width() - 8, self.height() - 8)
            for cand in candidates:
                clamped = QRectF(
                    max(bounds.left(), min(cand.left(), bounds.right() - cand.width())),
                    max(bounds.top(), min(cand.top(), bounds.bottom() - cand.height())),
                    cand.width(),
                    cand.height(),
                )
                if not any(clamped.intersects(prev) for prev in placed_badges):
                    chosen = clamped
                    break
            if chosen is None:
                chosen = candidates[0]
            placed_badges.append(chosen)

            p.setBrush(QColor(NORD["surface"]))
            p.setPen(QPen(QColor(NORD["text"]) if is_focused else color, 1.8 if is_focused else 1.5))
            p.drawRoundedRect(chosen, bh / 2.0, bh / 2.0)
            p.setPen(QColor(NORD["text"]) if is_focused else color)
            p.drawText(chosen, Qt.AlignCenter, label_text)

            tip = f"#{rank} {r.get('title', '')} · 建议 {pct}% · {r.get('direction_hint', '')}"
            if r.get("reasons"):
                tip += f"\n{r['reasons'][0]}"
            self._hitboxes.append((chosen, tip))

    def mouseMoveEvent(self, event) -> None:  # type: ignore[override]
        pos = event.position()
        for rect, tip in reversed(self._hitboxes):
            if rect.contains(pos):
                QToolTip.showText(event.globalPosition().toPoint(), tip, self)
                return
        QToolTip.hideText()


class ActionCard(QFrame):
    """Clickable/hoverable StS2-style recommendation card linked to the room map."""

    hovered = Signal(object)  # Optional[tuple[int, int]]

    def __init__(self, rec: dict[str, Any], parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("ActionCard")
        self._target_pos: Optional[tuple[int, int]] = (
            (int(rec["pos"][0]), int(rec["pos"][1]))
            if isinstance(rec.get("pos"), list) and len(rec["pos"]) == 2
            else None
        )
        rank = int(rec.get("rank", 1))
        pct = int(rec.get("recommend_pct", 0))
        color = _rank_color(rank, str(rec.get("action_type", "")))
        self.setStyleSheet(
            f"QFrame#ActionCard {{ background-color: {NORD['surface']}; border: 1px solid {NORD['border']};"
            f"border-left: 3px solid {color}; border-radius: 7px; }}"
            f"QFrame#ActionCard:hover {{ background-color: {NORD['elevated']}; border-color: {color}; }}"
        )

        outer = QHBoxLayout(self)
        outer.setContentsMargins(10, 8, 10, 8)
        outer.setSpacing(10)

        # Left: bold StS2 recommendation %
        pct_col = QVBoxLayout()
        pct_col.setSpacing(3)
        pct_lbl = QLabel(f"{pct}%")
        pct_lbl.setFixedWidth(48)
        pct_lbl.setAlignment(Qt.AlignCenter)
        pct_lbl.setStyleSheet(f"color: {color}; font-size: 16px; font-weight: 700;")
        bar = QProgressBar()
        bar.setObjectName("PctBar1" if rank == 1 else ("PctBar2" if rank == 2 else "PctBar3"))
        bar.setTextVisible(False)
        bar.setFixedWidth(48)
        bar.setMaximum(100)
        bar.setValue(pct)
        pct_col.addWidget(pct_lbl)
        pct_col.addWidget(bar)
        outer.addLayout(pct_col)

        # Center: human-readable title + direction + 1-line reason
        mid = QVBoxLayout()
        mid.setSpacing(2)
        top_row = QHBoxLayout()
        top_row.setSpacing(6)
        approx = " [近似]" if not rec.get("exact", True) else ""
        title_lbl = QLabel(f"{rec.get('title', '')}{approx}")
        title_lbl.setStyleSheet("font-weight: 600; font-size: 12.5px;")
        top_row.addWidget(title_lbl, 1)

        dir_hint = str(rec.get("direction_hint") or "")
        if dir_hint:
            dp = QLabel(dir_hint)
            dp.setObjectName("DirPill")
            top_row.addWidget(dp)

        short_tag = str(rec.get("short_tag") or "")
        if short_tag:
            tp = QLabel(short_tag)
            tp.setObjectName("Pill")
            tp.setStyleSheet(f"color: {color}; border-color: {color}; background-color: {NORD['bg']};")
            top_row.addWidget(tp)

        mid.addLayout(top_row)
        reasons = rec.get("reasons") or []
        if reasons:
            r_lbl = QLabel(str(reasons[0]))
            r_lbl.setObjectName("Muted")
            r_lbl.setWordWrap(True)
            mid.addWidget(r_lbl)
        outer.addLayout(mid, 1)

    def enterEvent(self, event) -> None:  # type: ignore[override]
        self.hovered.emit(self._target_pos)
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # type: ignore[override]
        self.hovered.emit(None)
        super().leaveEvent(event)


class SettingsDialog(QDialog):
    """Nord modal dialog for configuring userdata directory and remembered passphrase."""

    def __init__(
        self,
        parent: "ScarletAdvisorWindow",
        *,
        discovered_dirs: list[str],
        current_dir: Optional[str],
        has_passphrase: bool,
        passphrase_source: str,
        config_path: Path,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("设置 · 存档与口令")
        self.setModal(True)
        self.setMinimumWidth(420)
        self._parent = parent

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)

        status_row = QHBoxLayout()
        lbl = QLabel("口令状态")
        lbl.setObjectName("Muted")
        state_pill = QLabel(SOURCE_LABELS.get(passphrase_source, passphrase_source))
        state_pill.setObjectName("Pill")
        sc = NORD["green"] if has_passphrase else NORD["yellow"]
        state_pill.setStyleSheet(f"color: {sc}; border-color: {sc};")
        status_row.addWidget(lbl)
        status_row.addWidget(state_pill)
        status_row.addStretch(1)
        root.addLayout(status_row)

        dir_lbl = QLabel("Godot 存档目录")
        dir_lbl.setObjectName("Muted")
        root.addWidget(dir_lbl)
        dir_row = QHBoxLayout()
        self.dir_combo = QComboBox()
        self.dir_combo.setEditable(True)
        for d in discovered_dirs:
            self.dir_combo.addItem(d)
        if current_dir:
            self.dir_combo.setCurrentText(current_dir)
        browse_btn = QPushButton("浏览...")
        browse_btn.clicked.connect(self._browse)
        dir_row.addWidget(self.dir_combo, 1)
        dir_row.addWidget(browse_btn)
        root.addLayout(dir_row)

        pass_lbl = QLabel("存档加密口令（留空表示保持当前口令）")
        pass_lbl.setObjectName("Muted")
        root.addWidget(pass_lbl)
        pass_row = QHBoxLayout()
        self.pass_edit = QLineEdit()
        self.pass_edit.setEchoMode(QLineEdit.Password)
        self.pass_edit.setPlaceholderText("输入游戏存档加密口令")
        self.eye_btn = QPushButton("显示")
        self.eye_btn.setCheckable(True)
        self.eye_btn.toggled.connect(self._toggle_eye)
        pass_row.addWidget(self.pass_edit, 1)
        pass_row.addWidget(self.eye_btn)
        root.addLayout(pass_row)

        self.remember_cb = QCheckBox("记住密钥（仅保存至本机，只需输入一次）")
        self.remember_cb.setChecked(True)
        root.addWidget(self.remember_cb)

        self.msg_label = QLabel("")
        self.msg_label.setWordWrap(True)
        self.msg_label.hide()
        root.addWidget(self.msg_label)

        cfg_note = QLabel(f"配置文件：{config_path}")
        cfg_note.setObjectName("Muted")
        cfg_note.setWordWrap(True)
        root.addWidget(cfg_note)

        btn_row = QHBoxLayout()
        self.clear_btn = QPushButton("清除已记住密钥")
        self.clear_btn.setObjectName("DangerBtn")
        self.clear_btn.clicked.connect(self._on_clear)
        cancel_btn = QPushButton("取消")
        cancel_btn.clicked.connect(self.reject)
        self.save_btn = QPushButton("验证并保存")
        self.save_btn.setObjectName("PrimaryBtn")
        self.save_btn.clicked.connect(self._on_save)
        btn_row.addWidget(self.clear_btn)
        btn_row.addStretch(1)
        btn_row.addWidget(cancel_btn)
        btn_row.addWidget(self.save_btn)
        root.addLayout(btn_row)
        self.pass_edit.returnPressed.connect(self._on_save)

    def _toggle_eye(self, checked: bool) -> None:
        self.pass_edit.setEchoMode(QLineEdit.Normal if checked else QLineEdit.Password)
        self.eye_btn.setText("隐藏" if checked else "显示")

    def _browse(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "选择 Godot 存档目录", self.dir_combo.currentText())
        if chosen:
            self.dir_combo.setCurrentText(chosen)

    def _on_save(self) -> None:
        self.save_btn.setEnabled(False)
        self.msg_label.setObjectName("Muted")
        self.msg_label.setText("正在校验...")
        self.msg_label.style().polish(self.msg_label)
        self.msg_label.show()
        self._parent.submit_settings(
            {
                "userdata_dir": self.dir_combo.currentText().strip(),
                "save_passphrase": self.pass_edit.text(),
                "remember": self.remember_cb.isChecked(),
            },
            callback=self._on_result,
        )

    def _on_clear(self) -> None:
        self._parent.submit_settings(
            {"clear_passphrase": True, "remember": True},
            callback=self._on_result,
        )

    def _on_result(self, res: dict[str, Any]) -> None:
        self.save_btn.setEnabled(True)
        if not res.get("ok"):
            self.msg_label.setObjectName("ErrorBanner")
            self.msg_label.setText(str(res.get("error") or "保存失败"))
            self.msg_label.style().polish(self.msg_label)
            self.msg_label.show()
            return
        if res.get("cleared"):
            self.msg_label.setObjectName("SuccessBanner")
            self.msg_label.setText("已清除已记住的口令")
            self.msg_label.style().polish(self.msg_label)
            self.msg_label.show()
            return
        self.accept()


class ScarletAdvisorWindow(QMainWindow):
    """Nord-themed StS2-style Advisor window with DPI-aware non-blocking docking."""

    _request_poll = Signal()
    _request_apply_settings = Signal(object)
    _request_challenge = Signal(str)

    def __init__(
        self,
        *,
        db_dir: Optional[Path] = None,
        userdata_dir: Optional[str] = None,
        passphrase: Optional[str] = None,
        config_path: Optional[Path] = None,
        persist_enabled: bool = True,
        dock_side: str = "free",
        width: int = 500,
        height: int = 820,
        auto_start_polling: bool = True,
    ) -> None:
        super().__init__()
        self.setWindowTitle(APP_TITLE)
        self.resize(width, height)
        self.setMinimumSize(380, 44)

        self._topmost = False
        self._collapsed = False
        self._saved_height = height
        self._dock_side = dock_side if dock_side in DOCK_ORDER else "free"
        self._panel_width = max(380, int(width))
        self._last_game_rect: Optional[WindowRect] = None
        self._persist_enabled = bool(persist_enabled)
        self._config_path = Path(config_path) if config_path is not None else default_user_config_path()
        self._discovered_dirs = [str(p) for p in discover_scarlet_userdata_dirs()]

        cfg = load_user_config(self._config_path) if self._persist_enabled else {}
        cfg_dir = cfg.get("userdata_dir") if isinstance(cfg.get("userdata_dir"), str) else None
        resolved_dir: Optional[str] = (
            userdata_dir
            or os.environ.get("MOTA_SCARLET_USERDATA_DIR")
            or (cfg_dir if cfg_dir and Path(cfg_dir).is_dir() else None)
            or (self._discovered_dirs[0] if self._discovered_dirs else None)
        )
        init_pass, init_source = self._resolve_passphrase(passphrase, cfg)

        self._current_userdata = resolved_dir
        self._has_passphrase = bool(init_pass)
        self._passphrase_source = init_source
        self._settings_callback = None
        self._last_routes: list[dict[str, Any]] = []
        self._selected_route_id: Optional[str] = None
        self._last_room_map: Optional[dict[str, Any]] = None
        self._last_recs: list[dict[str, Any]] = []
        self._syncing_challenge_combo = False

        self._build_ui()

        self._worker_thread = QThread(self)
        self._worker = AdvisorWorker(
            db_dir=(Path(db_dir) if db_dir else resolve_default_db_dir()),
            userdata_dir=resolved_dir,
            passphrase=init_pass,
            passphrase_source=init_source,
            config_path=self._config_path,
            persist_enabled=self._persist_enabled,
        )
        self._worker.moveToThread(self._worker_thread)
        self._request_poll.connect(self._worker.poll_once)
        self._request_apply_settings.connect(self._worker.apply_settings)
        self._request_challenge.connect(self._worker.set_challenge_preview)
        self._worker.poll_finished.connect(self.apply_poll_result)
        self._worker.settings_applied.connect(self._on_settings_applied)
        self._worker_thread.start()

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(1200)
        self._poll_timer.timeout.connect(self._trigger_poll)

        self._dock_timer = QTimer(self)
        self._dock_timer.setInterval(1200)
        self._dock_timer.timeout.connect(self._maybe_dock)

        if auto_start_polling:
            self._dock_timer.start()
            self._poll_timer.start()
            QTimer.singleShot(80, self._trigger_poll)

    @staticmethod
    def _resolve_passphrase(explicit: Optional[str], cfg: dict[str, Any]) -> tuple[Optional[str], str]:
        if explicit:
            return explicit, "arg"
        for key in ("MOTA_SCARLET_SAVE_PASS", "SCARLET_SAVE_PASS"):
            val = os.environ.get(key)
            if val:
                return val, "env"
        env_cfg = os.environ.get("MOTA_SCARLET_CONFIG")
        if env_cfg and Path(env_cfg).is_file():
            ecfg = load_user_config(env_cfg)
            val = ecfg.get("save_passphrase") or ecfg.get("save_pass")
            if isinstance(val, str) and val:
                return val, "env_config"
        val = cfg.get("save_passphrase") or cfg.get("save_pass")
        if isinstance(val, str) and val:
            return val, "user_config"
        return None, "none"

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        header = QFrame()
        header.setObjectName("HeaderBar")
        header.setFixedHeight(44)
        hl = QHBoxLayout(header)
        hl.setContentsMargins(10, 0, 8, 0)
        hl.setSpacing(6)

        self.status_dot = QLabel()
        self.status_dot.setStyleSheet(_dot_style(NORD["muted"]))
        self.title_label = QLabel("绯红顾问")
        self.title_label.setStyleSheet("font-weight: 600; font-size: 12.5px;")
        self.status_pill = QLabel("初始化")
        self.status_pill.setObjectName("Pill")

        self.challenge_combo = QComboBox()
        self.challenge_combo.setMinimumWidth(116)
        self.challenge_combo.setMaximumWidth(140)
        self.challenge_combo.setToolTip("直接进入挑战模式尚未生成存档时，可一键预览开局建议，行动后自动切回实时存档")
        for cid, label in CHALLENGE_OPTIONS:
            self.challenge_combo.addItem(label, cid)
        self.challenge_combo.currentIndexChanged.connect(self._on_challenge_combo_changed)

        self.collapse_btn = QPushButton("收起")
        self.collapse_btn.setToolTip("折叠为顶部窄条，完全不遮挡游戏")
        self.collapse_btn.clicked.connect(self._toggle_collapse)

        self.dock_btn = QPushButton(DOCK_LABELS[self._dock_side])
        self.dock_btn.setToolTip("仅在游戏窗口外有足够空位时贴靠，绝不覆盖游戏画面")
        self.dock_btn.clicked.connect(self._cycle_dock)

        self.pin_btn = QPushButton("置顶")
        self.pin_btn.setCheckable(True)
        self.pin_btn.setChecked(self._topmost)
        self.pin_btn.clicked.connect(self._toggle_topmost)

        self.settings_btn = QPushButton("设置")
        self.settings_btn.clicked.connect(self._open_settings)

        hl.addWidget(self.status_dot)
        hl.addWidget(self.title_label, 1)
        hl.addWidget(self.status_pill)
        hl.addWidget(self.challenge_combo)
        hl.addWidget(self.collapse_btn)
        hl.addWidget(self.dock_btn)
        hl.addWidget(self.pin_btn)
        hl.addWidget(self.settings_btn)
        root.addWidget(header)

        self.page_stack = QStackedWidget()
        root.addWidget(self.page_stack, 1)
        self.page_stack.addWidget(self._build_unlock_page())
        self.page_stack.addWidget(self._build_waiting_page())
        self.page_stack.addWidget(self._build_dashboard_page())
        self.page_stack.setCurrentIndex(0)

    def _build_unlock_page(self) -> QWidget:
        page = QWidget()
        outer = QVBoxLayout(page)
        outer.setContentsMargins(20, 28, 20, 20)
        outer.addStretch(1)
        card = QFrame()
        card.setObjectName("UnlockCard")
        cl = QVBoxLayout(card)
        cl.setContentsMargins(20, 20, 20, 20)
        cl.setSpacing(10)

        title = QLabel("连接本地存档")
        title.setStyleSheet("font-size: 16px; font-weight: 600;")
        self.unlock_desc = QLabel(
            "输入《绯红编年史》Godot 存档加密口令（验证一次自动记住在本机配置，不写入 git）。"
        )
        self.unlock_desc.setObjectName("Muted")
        self.unlock_desc.setWordWrap(True)
        cl.addWidget(title)
        cl.addWidget(self.unlock_desc)

        dir_lbl = QLabel("存档目录")
        dir_lbl.setObjectName("Muted")
        cl.addWidget(dir_lbl)
        dir_row = QHBoxLayout()
        self.unlock_dir_combo = QComboBox()
        self.unlock_dir_combo.setEditable(True)
        for d in self._discovered_dirs:
            self.unlock_dir_combo.addItem(d)
        if self._current_userdata:
            self.unlock_dir_combo.setCurrentText(self._current_userdata)
        browse_btn = QPushButton("浏览...")
        browse_btn.clicked.connect(self._browse_unlock_dir)
        dir_row.addWidget(self.unlock_dir_combo, 1)
        dir_row.addWidget(browse_btn)
        cl.addLayout(dir_row)

        pass_lbl = QLabel("存档加密口令")
        pass_lbl.setObjectName("Muted")
        cl.addWidget(pass_lbl)
        pass_row = QHBoxLayout()
        self.unlock_pass_edit = QLineEdit()
        self.unlock_pass_edit.setEchoMode(QLineEdit.Password)
        self.unlock_pass_edit.setPlaceholderText("输入一次即可记住")
        self.unlock_eye_btn = QPushButton("显示")
        self.unlock_eye_btn.setCheckable(True)
        self.unlock_eye_btn.toggled.connect(self._toggle_unlock_eye)
        pass_row.addWidget(self.unlock_pass_edit, 1)
        pass_row.addWidget(self.unlock_eye_btn)
        cl.addLayout(pass_row)

        self.unlock_remember_cb = QCheckBox("记住密钥（仅保存至本机）")
        self.unlock_remember_cb.setChecked(True)
        cl.addWidget(self.unlock_remember_cb)

        self.unlock_submit_btn = QPushButton("验证并开始")
        self.unlock_submit_btn.setObjectName("PrimaryBtn")
        self.unlock_submit_btn.clicked.connect(self._submit_unlock)
        self.unlock_pass_edit.returnPressed.connect(self._submit_unlock)
        cl.addWidget(self.unlock_submit_btn)

        self.unlock_msg = QLabel("")
        self.unlock_msg.setWordWrap(True)
        self.unlock_msg.hide()
        cl.addWidget(self.unlock_msg)

        outer.addWidget(card)
        outer.addStretch(2)
        return page

    def _build_waiting_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(20, 40, 20, 20)
        layout.addStretch(1)
        card = QFrame()
        card.setObjectName("Card")
        cl = QVBoxLayout(card)
        cl.setContentsMargins(20, 20, 20, 20)
        cl.setSpacing(8)
        t = QLabel("等待游戏存档更新")
        t.setAlignment(Qt.AlignCenter)
        t.setStyleSheet("font-size: 15px; font-weight: 600;")
        sub = QLabel("如果刚进入挑战模式尚未生成存档，可在上方下拉框直接选择 C1–C6 查看开局建议。")
        sub.setObjectName("Muted")
        sub.setWordWrap(True)
        sub.setAlignment(Qt.AlignCenter)
        btn = QPushButton("检查存档设置")
        btn.clicked.connect(self._open_settings)
        cl.addWidget(t)
        cl.addWidget(sub)
        cl.addWidget(btn, 0, Qt.AlignCenter)
        layout.addWidget(card)
        layout.addStretch(2)
        return page

    def _build_dashboard_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(10, 8, 10, 10)
        layout.setSpacing(8)

        # Compact Nord Hero Status Card (NO level-up bar!)
        hero = QFrame()
        hero.setObjectName("HeroCard")
        hc = QVBoxLayout(hero)
        hc.setContentsMargins(11, 8, 11, 8)
        hc.setSpacing(6)

        bars = QHBoxLayout()
        bars.setSpacing(12)
        hp_col = QVBoxLayout()
        hp_col.setSpacing(2)
        self.hp_label = QLabel("HP -")
        self.hp_label.setStyleSheet("font-size: 11.5px; font-weight: 600;")
        self.hp_bar = QProgressBar()
        self.hp_bar.setObjectName("HpBar")
        self.hp_bar.setTextVisible(False)
        hp_col.addWidget(self.hp_label)
        hp_col.addWidget(self.hp_bar)

        mp_col = QVBoxLayout()
        mp_col.setSpacing(2)
        self.mp_label = QLabel("MP -")
        self.mp_label.setStyleSheet("font-size: 11.5px; font-weight: 600;")
        self.mp_bar = QProgressBar()
        self.mp_bar.setObjectName("MpBar")
        self.mp_bar.setTextVisible(False)
        mp_col.addWidget(self.mp_label)
        mp_col.addWidget(self.mp_bar)

        bars.addLayout(hp_col, 3)
        bars.addLayout(mp_col, 2)
        hc.addLayout(bars)

        row2 = QHBoxLayout()
        self.stats_inline = QLabel("-")
        self.stats_inline.setStyleSheet(f"font-size: 11.5px; color: {NORD['secondary']};")
        self.keys_inline = QLabel("")
        self.keys_inline.setStyleSheet("font-size: 11.5px;")
        row2.addWidget(self.stats_inline, 1)
        row2.addWidget(self.keys_inline)
        hc.addLayout(row2)

        self.delta_label = QLabel("")
        self.delta_label.setStyleSheet(f"font-size: 11px; color: {NORD['frost']};")
        self.delta_label.hide()
        hc.addWidget(self.delta_label)

        self.warn_label = QLabel("")
        self.warn_label.setObjectName("WarnBar")
        self.warn_label.setWordWrap(True)
        self.warn_label.hide()
        hc.addWidget(self.warn_label)
        layout.addWidget(hero)

        # Clean 3-tab segmented switcher (建议 = StS2 main view)
        seg_row = QHBoxLayout()
        seg_row.setSpacing(4)
        self._tab_btns: list[QPushButton] = []
        for idx, name in enumerate(("建议", "路线", "细节")):
            btn = QPushButton(name)
            btn.setObjectName("SegTab")
            btn.setCheckable(True)
            btn.setChecked(idx == 0)
            btn.clicked.connect(lambda _c, i=idx: self._switch_tab(i))
            self._tab_btns.append(btn)
            seg_row.addWidget(btn)
        seg_row.addStretch(1)
        self.refresh_btn = QPushButton("刷新")
        self.refresh_btn.clicked.connect(self._trigger_poll)
        seg_row.addWidget(self.refresh_btn)
        layout.addLayout(seg_row)

        self.tab_stack = QStackedWidget()
        layout.addWidget(self.tab_stack, 1)
        self.tab_stack.addWidget(self._build_advisor_tab())
        self.tab_stack.addWidget(self._build_routes_tab())
        self.tab_stack.addWidget(self._build_insights_tab())
        return page

    def _make_scroll_panel(self) -> tuple[QScrollArea, QVBoxLayout]:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        inner = QWidget()
        lay = QVBoxLayout(inner)
        lay.setContentsMargins(1, 2, 3, 4)
        lay.setSpacing(7)
        scroll.setWidget(inner)
        return scroll, lay

    def _build_advisor_tab(self) -> QWidget:
        """Main StS2 AI view: big zoomed highlighted room map + hover-linked % action cards."""
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)

        map_card = QFrame()
        map_card.setObjectName("Card")
        ml = QVBoxLayout(map_card)
        ml.setContentsMargins(8, 7, 8, 7)
        ml.setSpacing(5)
        self.map_meta_label = QLabel("-")
        self.map_meta_label.setObjectName("Muted")
        self.minimap = RoomMinimapWidget()
        legend = QLabel(
            f"<span style='color:{NORD['frost']}'>●</span> 我方 &nbsp;"
            f"<span style='color:{NORD['green']}'>■</span> 首选 &nbsp;"
            f"<span style='color:{NORD['yellow']}'>门</span> 钥匙门 &nbsp;"
            f"<span style='color:{NORD['red']}'>怪</span> 怪物 &nbsp;"
            f"<span style='color:{NORD['purple']}'>传</span> 传送"
        )
        legend.setObjectName("Muted")
        ml.addWidget(self.map_meta_label)
        ml.addWidget(self.minimap, 1)
        ml.addWidget(legend)
        lay.addWidget(map_card, 3)

        scroll, self.recs_layout = self._make_scroll_panel()
        lay.addWidget(scroll, 2)
        return w

    def _build_routes_tab(self) -> QWidget:
        scroll, lay = self._make_scroll_panel()
        self.route_meta_label = QLabel("")
        self.route_meta_label.setObjectName("Muted")
        lay.addWidget(self.route_meta_label)

        self.route_pills_layout = QVBoxLayout()
        self.route_pills_layout.setSpacing(5)
        lay.addLayout(self.route_pills_layout)

        self.route_detail_card = QFrame()
        self.route_detail_card.setObjectName("Card")
        self.route_detail_layout = QVBoxLayout(self.route_detail_card)
        self.route_detail_layout.setContentsMargins(12, 10, 12, 10)
        self.route_detail_layout.setSpacing(6)
        lay.addWidget(self.route_detail_card)
        lay.addStretch(1)
        return scroll

    def _build_insights_tab(self) -> QWidget:
        scroll, lay = self._make_scroll_panel()
        self.insights_layout = QVBoxLayout()
        self.insights_layout.setSpacing(8)
        lay.addLayout(self.insights_layout)
        lay.addStretch(1)
        return scroll

    def _switch_tab(self, index: int) -> None:
        self.tab_stack.setCurrentIndex(index)
        for i, btn in enumerate(self._tab_btns):
            btn.setChecked(i == index)
        self._refresh_minimap()

    def _refresh_minimap(self) -> None:
        active_route = None
        if self._last_routes:
            active_route = next(
                (r for r in self._last_routes if r["route_id"] == self._selected_route_id),
                self._last_routes[0],
            )
        self.minimap.set_data(
            self._last_room_map,
            self._last_recs,
            active_route,
            show_route=(self.tab_stack.currentIndex() == 1),
        )

    def _trigger_poll(self) -> None:
        self._request_poll.emit()

    def _on_challenge_combo_changed(self, _index: int) -> None:
        if self._syncing_challenge_combo:
            return
        cid = str(self.challenge_combo.currentData() or "auto")
        self._request_challenge.emit(cid)

    def _toggle_collapse(self) -> None:
        if not self._collapsed:
            self._saved_height = max(560, self.height())
            self._collapsed = True
            self.page_stack.hide()
            self.setMinimumHeight(44)
            self.resize(self.width(), 44)
            self.collapse_btn.setText("展开")
        else:
            self._collapsed = False
            self.page_stack.show()
            self.setMinimumHeight(540)
            self.resize(self.width(), self._saved_height)
            self.collapse_btn.setText("收起")

    def _toggle_topmost(self, checked: bool) -> None:
        self._topmost = bool(checked)
        self.setWindowFlag(Qt.WindowStaysOnTopHint, self._topmost)
        self.show()

    def _cycle_dock(self) -> None:
        idx = DOCK_ORDER.index(self._dock_side)
        self._dock_side = DOCK_ORDER[(idx + 1) % len(DOCK_ORDER)]
        self.dock_btn.setText(DOCK_LABELS[self._dock_side])
        self._last_game_rect = None
        if self._dock_side in ("right", "left"):
            self._maybe_dock(force=True)

    def _maybe_dock(self, *, force: bool = False) -> None:
        if self._dock_side not in ("right", "left") or self._collapsed:
            return
        phys_rect = find_windows_game_rect()
        if phys_rect is None:
            return
        if not force and phys_rect == self._last_game_rect:
            return

        screen = QGuiApplication.primaryScreen()
        dpr = float(screen.devicePixelRatio()) if screen else 1.0
        dpr = dpr if dpr > 0 else 1.0
        avail = screen.availableGeometry() if screen else None
        sr = (
            WindowRect(avail.left(), avail.top(), avail.right() + 1, avail.bottom() + 1)
            if avail
            else WindowRect(0, 0, 1707, 1019)
        )
        # Convert physical Win32 DWM pixels to Qt logical pixels (fixes 1.5x laptop DPI bug!)
        logical_game = WindowRect(
            int(round(phys_rect.left / dpr)),
            int(round(phys_rect.top / dpr)),
            int(round(phys_rect.right / dpr)),
            int(round(phys_rect.bottom / dpr)),
        )
        geo = compute_non_overlapping_dock_geometry(
            logical_game,
            panel_width=self._panel_width,
            screen_rect=sr,
            side=self._dock_side,
            gap=8,
            min_width=360,
        )
        if geo is None:
            # Never overlap the game window when there is no margin!
            self._last_game_rect = phys_rect
            if force:
                QToolTip.showText(self.mapToGlobal(self.dock_btn.pos()), "游戏窗口较宽，两侧无空位，已保持不遮挡", self)
            return
        x, y, w, h = geo
        self.setGeometry(x, y, w, h)
        self._last_game_rect = phys_rect

    def _browse_unlock_dir(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "选择 Godot 存档目录", self.unlock_dir_combo.currentText())
        if chosen:
            self.unlock_dir_combo.setCurrentText(chosen)

    def _toggle_unlock_eye(self, checked: bool) -> None:
        self.unlock_pass_edit.setEchoMode(QLineEdit.Normal if checked else QLineEdit.Password)
        self.unlock_eye_btn.setText("隐藏" if checked else "显示")

    def _submit_unlock(self) -> None:
        self.unlock_submit_btn.setEnabled(False)
        self.unlock_msg.setObjectName("Muted")
        self.unlock_msg.setText("正在验证...")
        self.unlock_msg.style().polish(self.unlock_msg)
        self.unlock_msg.show()
        self.submit_settings(
            {
                "userdata_dir": self.unlock_dir_combo.currentText().strip(),
                "save_passphrase": self.unlock_pass_edit.text(),
                "remember": self.unlock_remember_cb.isChecked(),
            },
            callback=self._on_unlock_result,
        )

    def _on_unlock_result(self, res: dict[str, Any]) -> None:
        self.unlock_submit_btn.setEnabled(True)
        if not res.get("ok"):
            self.unlock_msg.setObjectName("ErrorBanner")
            self.unlock_msg.setText(str(res.get("error") or "验证失败"))
            self.unlock_msg.style().polish(self.unlock_msg)
            self.unlock_msg.show()
            return
        self.unlock_pass_edit.clear()
        self.unlock_msg.hide()

    def submit_settings(self, req: dict[str, Any], *, callback=None) -> None:
        self._settings_callback = callback
        self._request_apply_settings.emit(req)

    def _on_settings_applied(self, res: dict[str, Any]) -> None:
        if res.get("ok"):
            self._current_userdata = res.get("userdata_dir")
            self._has_passphrase = bool(res.get("has_passphrase"))
            self._passphrase_source = str(res.get("passphrase_source") or "none")
        cb = self._settings_callback
        self._settings_callback = None
        if cb is not None:
            cb(res)

    def _open_settings(self) -> None:
        dlg = SettingsDialog(
            self,
            discovered_dirs=self._discovered_dirs,
            current_dir=self._current_userdata,
            has_passphrase=self._has_passphrase,
            passphrase_source=self._passphrase_source,
            config_path=self._config_path,
        )
        dlg.exec()

    def apply_poll_result(self, res: AdvisorPollResult) -> None:
        st = res.status
        if st in ("PASSPHRASE_REQUIRED", "PASSPHRASE_INVALID", "NO_USERDATA_CONFIGURED"):
            self.status_dot.setStyleSheet(_dot_style(NORD["yellow"]))
            self.status_pill.setText(EVENT_LABELS.get(res.event, "待配置"))
            self.title_label.setText("绯红顾问")
            if res.hint:
                self.unlock_desc.setText(res.hint)
            if st == "PASSPHRASE_INVALID":
                self.unlock_msg.setObjectName("ErrorBanner")
                self.unlock_msg.setText("口令验证失败，请重新输入。")
                self.unlock_msg.style().polish(self.unlock_msg)
                self.unlock_msg.show()
            self.page_stack.setCurrentIndex(0)
            return

        if st == "EMPTY":
            self.status_dot.setStyleSheet(_dot_style(NORD["green"]))
            self.status_pill.setText("等待存档")
            self.page_stack.setCurrentIndex(1)
            return

        if st != "OK" or not res.advice:
            self.status_dot.setStyleSheet(_dot_style(NORD["red"]))
            self.status_pill.setText("异常")
            self.title_label.setText(res.error or "读取异常")
            return

        # Sync challenge dropdown cleanly without looping signals
        idx = self.challenge_combo.findData(res.source_mode or "auto")
        if idx >= 0 and self.challenge_combo.currentIndex() != idx:
            self._syncing_challenge_combo = True
            self.challenge_combo.setCurrentIndex(idx)
            self._syncing_challenge_combo = False

        self.page_stack.setCurrentIndex(2)
        adv = res.advice
        lv = adv["level"]
        h = adv["hero"]
        self._last_room_map = res.room_map
        self._last_recs = list(adv.get("recommendations") or [])

        ev_lbl = EVENT_LABELS.get(res.event, res.event)
        dot_color = NORD["yellow"] if res.event == "challenge_preview" else NORD["green"]
        self.status_dot.setStyleSheet(_dot_style(dot_color))
        self.status_pill.setText(ev_lbl)
        self.title_label.setText(f"{lv['name']} · {lv['map_name']}")

        self.hp_label.setText(f"HP  {h['hp']} / {h['max_hp']}")
        self.hp_bar.setMaximum(max(1, int(h["max_hp"])))
        self.hp_bar.setValue(max(0, min(int(h["max_hp"]), int(h["hp"]))))

        self.mp_label.setText(f"MP  {h['mp']} / {h['max_mp']}")
        self.mp_bar.setMaximum(max(1, int(h["max_mp"])))
        self.mp_bar.setValue(max(0, min(int(h["max_mp"]), int(h["mp"]))))

        self.stats_inline.setText(
            f"攻 {h['atk']}  ·  防 {h['def']}  ·  盾 {h['mdef']}  ·  速 {h['spd']}  ·  血点 {h['blood_point']}"
        )
        ks = h["keys"]
        self.keys_inline.setText(
            f"<span style='color:{NORD['yellow']}'>黄 {ks['yellow']}</span>  "
            f"<span style='color:{NORD['frost']}'>蓝 {ks['blue']}</span>  "
            f"<span style='color:{NORD['red']}'>红 {ks['red']}</span>  "
            f"<span style='color:{NORD['green']}'>绿 {ks['green']}</span>"
        )

        deltas = [
            f"{DELTA_LABELS[k]} {'+' if v > 0 else ''}{v}"
            for k, v in (res.delta_stats or {}).items()
            if v and k in DELTA_LABELS
        ]
        if deltas:
            self.delta_label.setText("刚变化：" + " · ".join(deltas))
            self.delta_label.show()
        else:
            self.delta_label.hide()

        warns = adv.get("warnings") or []
        if warns:
            self.warn_label.setText(warns[0])
            self.warn_label.show()
        else:
            self.warn_label.hide()

        rm = res.room_map
        self.map_meta_label.setText(
            f"{rm['map_name']} · 我方 ({rm['hero_pos'][0]},{rm['hero_pos'][1]}) · 悬停高亮格查看详情" if rm else "-"
        )

        self._render_recs(self._last_recs)
        self._render_routes(adv.get("route_plans"))
        self._render_insights(adv.get("breakpoint_radar") or [], adv.get("what_if") or {})
        self._refresh_minimap()

    def _render_recs(self, recs: list[dict[str, Any]]) -> None:
        _clear_layout(self.recs_layout)
        if not recs:
            lbl = QLabel("当前可达范围没有推荐目标，请检查开门或传送。")
            lbl.setObjectName("Muted")
            self.recs_layout.addWidget(lbl)
            self.recs_layout.addStretch(1)
            return
        for r in recs:
            card = ActionCard(r)
            card.hovered.connect(self.minimap.set_focused_pos)
            self.recs_layout.addWidget(card)
        self.recs_layout.addStretch(1)

    def _render_routes(self, rp: Optional[dict[str, Any]]) -> None:
        _clear_layout(self.route_pills_layout)
        if not rp or not rp.get("routes"):
            self._last_routes = []
            self.route_meta_label.setText("无可规划多步路线")
            self._render_selected_route()
            return
        self._last_routes = list(rp["routes"])
        if not any(r.get("route_id") == self._selected_route_id for r in self._last_routes):
            self._selected_route_id = rp.get("best_route_id") or self._last_routes[0]["route_id"]
        self.route_meta_label.setText(f"共 {len(self._last_routes)} 条可行路线 · 点击切换")
        for rt in self._last_routes:
            tag = " [最优]" if rt.get("is_best") else ""
            approx = "" if rt.get("exact", True) else " [近似]"
            btn = QPushButton(f"{rt['strategy_label']}{tag}{approx}\n{rt['summary']}")
            btn.setObjectName("RoutePill")
            btn.setCheckable(True)
            btn.setChecked(rt["route_id"] == self._selected_route_id)
            rid = rt["route_id"]
            btn.clicked.connect(lambda _c, r_id=rid: self._select_route(r_id))
            self.route_pills_layout.addWidget(btn)
        self._render_selected_route()

    def _select_route(self, route_id: str) -> None:
        self._selected_route_id = route_id
        for i in range(self.route_pills_layout.count()):
            w = self.route_pills_layout.itemAt(i).widget()
            if isinstance(w, QPushButton) and i < len(self._last_routes):
                w.setChecked(self._last_routes[i]["route_id"] == route_id)
        self._render_selected_route()
        self._refresh_minimap()

    def _render_selected_route(self) -> None:
        _clear_layout(self.route_detail_layout)
        if not self._last_routes:
            lbl = QLabel("暂无多步路线。")
            lbl.setObjectName("Muted")
            self.route_detail_layout.addWidget(lbl)
            return
        rt = next((r for r in self._last_routes if r["route_id"] == self._selected_route_id), self._last_routes[0])
        fs = rt.get("final_state") or {}
        head = QLabel(
            f"{rt['strategy_label']} · 走完后 HP {fs.get('hp')}/{fs.get('max_hp')} · "
            f"攻{fs.get('atk')} 防{fs.get('defense')} 盾{fs.get('mdef')}"
        )
        head.setWordWrap(True)
        head.setStyleSheet("font-weight: 600; font-size: 12px;")
        self.route_detail_layout.addWidget(head)

        for st in rt.get("steps") or ():
            self.route_detail_layout.addWidget(_make_divider())
            row = QHBoxLayout()
            idx_lbl = QLabel(f"#{st['step_index']}")
            idx_lbl.setFixedWidth(24)
            idx_lbl.setStyleSheet(f"color: {NORD['frost']}; font-weight: 700;")
            col = QVBoxLayout()
            col.setSpacing(1)
            t = QLabel(f"{st['title']}  <span style='color:{NORD['muted']}'>{st['room_name']} ({st['pos'][0]},{st['pos'][1]})</span>")
            t.setWordWrap(True)
            d = QLabel(f"<span style='color:{NORD['yellow']}'>{st['cost_summary']}</span> → <span style='color:{NORD['green']}'>{st['gain_summary']}</span>")
            d.setWordWrap(True)
            d.setStyleSheet("font-size: 11px;")
            col.addWidget(t)
            col.addWidget(d)
            row.addWidget(idx_lbl, 0, Qt.AlignTop)
            row.addLayout(col, 1)
            self.route_detail_layout.addLayout(row)

    def _render_insights(self, radar: list[dict[str, Any]], what_if: dict[str, Any]) -> None:
        _clear_layout(self.insights_layout)

        def _section(title: str) -> QVBoxLayout:
            card = QFrame()
            card.setObjectName("Card")
            cl = QVBoxLayout(card)
            cl.setContentsMargins(11, 9, 11, 9)
            cl.setSpacing(6)
            hdr = QLabel(title)
            hdr.setObjectName("SectionTitle")
            cl.addWidget(hdr)
            self.insights_layout.addWidget(card)
            return cl

        rc = _section("加点减损雷达")
        if radar:
            max_saved = max(1, *(int(b.get("total_hp_saved") or 0) for b in radar))
            for i, b in enumerate(radar):
                if i > 0:
                    rc.addWidget(_make_divider())
                top = QHBoxLayout()
                top.addWidget(QLabel(str(b["upgrade_label"])), 1)
                sv = QLabel(f"省 {b['total_hp_saved']} 血")
                sv.setStyleSheet(f"color: {NORD['green']}; font-weight: 600;")
                top.addWidget(sv)
                rc.addLayout(top)
                bar = QProgressBar()
                bar.setObjectName("RadarBar")
                bar.setTextVisible(False)
                bar.setMaximum(max_saved)
                bar.setValue(int(b.get("total_hp_saved") or 0))
                rc.addWidget(bar)
        else:
            lbl = QLabel("当前前沿无明显减损阈值。")
            lbl.setObjectName("Muted")
            rc.addWidget(lbl)

        qc = _section("Q 血嗜斩高收益目标")
        q_list = what_if.get("q_skill") or []
        if q_list:
            for i, q in enumerate(q_list):
                if i > 0:
                    qc.addWidget(_make_divider())
                row = QHBoxLayout()
                left = QVBoxLayout()
                left.addWidget(QLabel(f"{q['name']}"))
                sub = QLabel(f"Q×{q['q_casts']} (-{q['mp_cost']}MP) · 硬打 {q['melee_loss'] if q['melee_loss'] is not None else '不破防'} → 损 {q['q_net_loss']}")
                sub.setObjectName("Muted")
                left.addWidget(sub)
                sv = QLabel(f"省 {q['hp_saved']}")
                sv.setStyleSheet(f"color: {NORD['green']}; font-weight: 600;")
                row.addLayout(left, 1)
                row.addWidget(sv)
                qc.addLayout(row)
        else:
            lbl = QLabel("当前无高收益 Q 削血目标。")
            lbl.setObjectName("Muted")
            qc.addWidget(lbl)

        dc = _section("门 / 钥匙取舍")
        d_list = what_if.get("doors") or []
        if d_list:
            for i, d in enumerate(d_list):
                if i > 0:
                    dc.addWidget(_make_divider())
                row = QHBoxLayout()
                left = QVBoxLayout()
                left.addWidget(QLabel(f"{d['door_name']} ({d['pos'][0]},{d['pos'][1]})"))
                loot = f" · 门后：{'、'.join(d['behind_loot'])}" if d.get("behind_loot") else ""
                sub = QLabel(f"{d['cost_desc']}{loot}")
                sub.setObjectName("Muted")
                sub.setWordWrap(True)
                left.addWidget(sub)
                v = QLabel(str(d.get("verdict", "")))
                v.setStyleSheet(f"color: {NORD['green'] if d.get('verdict') == '推荐开启' else NORD['yellow']}; font-weight: 600;")
                row.addLayout(left, 1)
                row.addWidget(v)
                dc.addLayout(row)
        else:
            lbl = QLabel("当前前沿无待开之门。")
            lbl.setObjectName("Muted")
            dc.addWidget(lbl)

    def closeEvent(self, event) -> None:  # type: ignore[override]
        self._poll_timer.stop()
        self._dock_timer.stop()
        self._worker_thread.quit()
        self._worker_thread.wait(2000)
        super().closeEvent(event)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Chronicle of Scarlet Nord StS2-style Advisor.")
    parser.add_argument("--userdata", default=None)
    parser.add_argument("--passphrase", default=None)
    parser.add_argument("--db-dir", default=None)
    parser.add_argument("--side", choices=("free", "right", "left"), default="free")
    parser.add_argument("--width", type=int, default=500)
    parser.add_argument("--height", type=int, default=820)
    parser.add_argument("--smoke-test", action="store_true")
    args = parser.parse_args(argv)

    app = QApplication.instance() or QApplication([sys.argv[0]])
    app.setApplicationName(APP_TITLE)
    app.setStyleSheet(APP_QSS)

    db_dir = Path(args.db_dir) if args.db_dir else resolve_default_db_dir()
    if args.smoke_test:
        ScarletDatabase(db_dir)

    win = ScarletAdvisorWindow(
        db_dir=db_dir,
        userdata_dir=args.userdata,
        passphrase=args.passphrase,
        dock_side=args.side,
        width=args.width,
        height=args.height,
        auto_start_polling=not args.smoke_test,
    )
    win.show()
    if args.smoke_test:
        QTimer.singleShot(150, app.quit)
    return int(app.exec())


if __name__ == "__main__":
    raise SystemExit(main())

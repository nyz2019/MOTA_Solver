"""Read-only always-on-top desktop overlay launcher for Chronicle of Scarlet.

Non-invasive design:
- Never reads game memory, injects DLLs, or sends synthetic input to the game.
- Starts `scarlet.companion` HTTP server locally (read-only Godot save watcher)
  and opens a slim always-on-top side panel docked beside `ChronicleOfScarlet.exe`.
- Auto-discovers standard Godot 4 `app_userdata` directories when `--userdata` is omitted.
- On Windows, uses standard `ctypes.windll.user32` window-rect metadata polling
  to dock beside the matched game window (`right` or `left` edge).
- Uses stdlib `tkinter` by default (zero extra dependencies) or opens `/overlay.html`
  in `--mode web`.
"""
from __future__ import annotations

import argparse
import ctypes
from dataclasses import dataclass
import json
import os
from pathlib import Path
import platform
import threading
import time
from typing import Optional
import urllib.request
import webbrowser

from .companion import make_scarlet_server
from .context import TARGET_EXECUTABLE, probe_windows_process
from .live_save import DEFAULT_SCARLET_DB_DIR


@dataclass(frozen=True)
class WindowRect:
    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return max(0, self.right - self.left)

    @property
    def height(self) -> int:
        return max(0, self.bottom - self.top)


def discover_scarlet_userdata_dirs(search_roots: Optional[list[Path]] = None) -> list[Path]:
    """Auto-discover candidate Godot userdata directories containing `.save` files."""
    roots: list[Path] = []
    if search_roots is not None:
        roots.extend(search_roots)
    else:
        appdata = os.environ.get("APPDATA")
        if appdata:
            roots.append(Path(appdata) / "Godot" / "app_userdata")
        home = Path.home()
        roots.append(home / "AppData" / "Roaming" / "Godot" / "app_userdata")
        roots.append(home / ".local" / "share" / "godot" / "app_userdata")

    scored: list[tuple[int, float, Path]] = []
    seen: set[Path] = set()
    for root in roots:
        if not root.is_dir():
            continue
        try:
            subdirs = [p for p in root.iterdir() if p.is_dir()]
        except OSError:
            continue
        for sub in subdirs:
            resolved = sub.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            saves = list(sub.glob("*.save"))
            if not saves:
                continue
            name_cf = sub.name.casefold()
            priority = 0
            if any(tok in name_cf for tok in ("scarlet", "绯红", "chronicle")):
                priority += 10
            if any(s.name.casefold().startswith("autosave") for s in saves):
                priority += 5
            latest_mtime = max((s.stat().st_mtime for s in saves), default=0.0)
            scored.append((priority, latest_mtime, sub))

    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [item[2] for item in scored]


def compute_docked_geometry(
    game_rect: WindowRect,
    *,
    panel_width: int = 440,
    screen_width: int = 1920,
    screen_height: int = 1080,
    side: str = "right",
    gap: int = 6,
) -> tuple[int, int, int, int]:
    """Compute `(x, y, width, height)` for an always-on-top overlay docked beside `game_rect`."""
    height = max(480, min(game_rect.height, screen_height - 40))
    y = max(0, min(game_rect.top, screen_height - height))

    if side == "left":
        x = game_rect.left - panel_width - gap
        if x < 0:
            x = min(game_rect.right + gap, max(0, screen_width - panel_width))
    else:
        x = game_rect.right + gap
        if x + panel_width > screen_width:
            alt_left = game_rect.left - panel_width - gap
            x = alt_left if alt_left >= 0 else max(0, screen_width - panel_width)
    return int(x), int(y), int(panel_width), int(height)


def find_windows_game_rect(executable_name: str = TARGET_EXECUTABLE) -> Optional[WindowRect]:
    """Read-only Windows HWND rect lookup by PID; returns None on non-Windows or if minimized."""
    if platform.system() != "Windows":
        return None
    probe = probe_windows_process()
    pids = {int(c["pid"]) for c in probe.get("candidates", []) if c.get("image_name", "").casefold() == executable_name.casefold()}
    if not pids:
        return None

    user32 = ctypes.windll.user32  # type: ignore[attr-defined]

    class _RECT(ctypes.Structure):
        _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

    found: list[WindowRect] = []
    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def _cb(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
            return True
        pid = ctypes.c_ulong(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value not in pids:
            return True
        rect = _RECT()
        if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            wr = WindowRect(rect.left, rect.top, rect.right, rect.bottom)
            if wr.width >= 320 and wr.height >= 240:
                found.append(wr)
                return False
        return True

    user32.EnumWindows(WNDENUMPROC(_cb), 0)
    return found[0] if found else None


def format_overlay_summary(payload: dict) -> str:
    """Format a compact plain-text briefing for the lightweight tkinter HUD panel."""
    if payload.get("status") != "OK" or not payload.get("advice"):
        return f"[{payload.get('status', 'WAITING')}]\n{payload.get('hint') or payload.get('error') or '等待存档更新...'}"
    adv = payload["advice"]
    lv = adv["level"]
    h = adv["hero"]
    lines = [
        f"《{lv['name']}》 · {lv['map_name']} ({lv['pos'][0]},{lv['pos'][1]})",
        f"Lv.{h['level']} | HP {h['hp']}/{h['max_hp']} | MP {h['mp']}/{h['max_mp']} | 血点 {h['blood_point']}",
        f"攻 {h['atk']}  防 {h['def']}  盾 {h['mdef']}  速 {h['spd']} | 钥 {h['keys']['yellow']}/{h['keys']['blue']}/{h['keys']['red']}/{h['keys']['green']}",
        "-" * 46,
    ]
    warns = adv.get("warnings") or []
    for w in warns[:2]:
        lines.append(f"⚠ {w}")
    if warns:
        lines.append("-" * 46)
    rp = adv.get("route_plans") or payload.get("route_plans") or {}
    routes = rp.get("routes") or []
    if routes:
        lines.append(f"【可行多步路线与最优结果 (Top-{len(routes)})】")
        for hl in rp.get("comparison_highlights") or ():
            lines.append(f"✦ {hl}")
        for rt in routes[:3]:
            tag = "★最优" if rt.get("is_best") else "备选"
            approx = "" if rt.get("exact", True) else " [近似]"
            lines.append(f"[{tag}] {rt['strategy_label']}{approx}: {rt['summary']}")
            for st in (rt.get("steps") or ())[:5]:
                lines.append(f"  {st['step_index']}. {st['title']} @{st['room_name']}({st['pos'][0]},{st['pos'][1]}) | {st['cost_summary']}")
        lines.append("-" * 46)
    recs = adv.get("recommendations") or []
    if recs:
        lines.append("【当前单步首选】")
        for r in recs[:3]:
            lines.append(f"#{r['rank']} {r['title']} @{r['room_name']}({r['pos'][0]},{r['pos'][1]})")
    return "\n".join(lines)


def launch_tk_overlay(
    *,
    api_url: str,
    web_url: str = "",
    dock_side: str = "right",
    panel_width: int = 440,
    poll_ms: int = 1200,
) -> None:
    """Launch a zero-dependency always-on-top tkinter overlay docked beside the game window."""
    import tkinter as tk

    state = {"side": dock_side, "topmost": True}

    root = tk.Tk()
    root.title("绯红编年史 · 实时路线助手")
    root.configure(bg="#110c10")
    root.attributes("-topmost", True)
    root.geometry(f"{panel_width}x720+40+40")

    toolbar = tk.Frame(root, bg="#1b1319", padx=6, pady=4)
    toolbar.pack(fill="x")

    text_box = tk.Text(
        root,
        bg="#1b1319",
        fg="#f5eaf0",
        insertbackground="#ff4d6d",
        font=("Consolas", 10),
        relief="flat",
        wrap="word",
        padx=10,
        pady=10,
    )
    text_box.pack(fill="both", expand=True)

    def _refresh_once() -> None:
        rect = find_windows_game_rect()
        if rect is not None:
            sw = root.winfo_screenwidth()
            sh = root.winfo_screenheight()
            x, y, w, h = compute_docked_geometry(
                rect, panel_width=panel_width, screen_width=sw, screen_height=sh, side=state["side"]
            )
            root.geometry(f"{w}x{h}+{x}+{y}")
        try:
            with urllib.request.urlopen(api_url, timeout=2.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            summary = format_overlay_summary(data)
        except Exception as exc:
            summary = f"[连接失败]\n{exc}"
        text_box.configure(state="normal")
        text_box.delete("1.0", "end")
        text_box.insert("1.0", summary)
        text_box.configure(state="disabled")

    def _toggle_side() -> None:
        state["side"] = "left" if state["side"] == "right" else "right"
        side_btn.configure(text=f"吸附:{'右' if state['side'] == 'right' else '左'}")
        _refresh_once()

    def _toggle_top() -> None:
        state["topmost"] = not state["topmost"]
        root.attributes("-topmost", state["topmost"])
        top_btn.configure(text="置顶:开" if state["topmost"] else "置顶:关")

    btn_style = dict(bg="#241821", fg="#f5eaf0", activebackground="#3c2332", activeforeground="#ffffff", relief="flat", padx=8, pady=2, font=("Segoe UI", 9))
    tk.Button(toolbar, text="刷新", command=_refresh_once, **btn_style).pack(side="left", padx=2)
    side_btn = tk.Button(toolbar, text=f"吸附:{'右' if state['side'] == 'right' else '左'}", command=_toggle_side, **btn_style)
    side_btn.pack(side="left", padx=2)
    top_btn = tk.Button(toolbar, text="置顶:开", command=_toggle_top, **btn_style)
    top_btn.pack(side="left", padx=2)
    if web_url:
        tk.Button(toolbar, text="网页HUD", command=lambda: webbrowser.open(web_url), **btn_style).pack(side="right", padx=2)

    def _poll() -> None:
        _refresh_once()
        root.after(poll_ms, _poll)

    root.after(200, _poll)
    root.mainloop()


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Chronicle of Scarlet always-on-top docked desktop overlay launcher.")
    parser.add_argument("--userdata", default=None, help="Godot userdata directory containing autoSave*.save (auto-detected if omitted)")
    parser.add_argument("--passphrase", default=None, help="Optional save passphrase (or MOTA_SCARLET_SAVE_PASS)")
    parser.add_argument("--db-dir", default=str(DEFAULT_SCARLET_DB_DIR))
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--side", choices=("right", "left"), default="right")
    parser.add_argument("--width", type=int, default=440)
    parser.add_argument("--mode", choices=("tk", "web"), default="tk", help="tk = docked tkinter side panel; web = open browser /overlay.html")
    args = parser.parse_args(argv)

    userdata_dir = args.userdata
    if not userdata_dir:
        found = discover_scarlet_userdata_dirs()
        if not found:
            raise SystemExit("未自动发现 Godot 存档目录，请通过 --userdata 指定包含 autoSave*.save 的路径。")
        userdata_dir = str(found[0])
        print(f"[scarlet.desktop_overlay] 自动识别存档目录: {userdata_dir}")

    server = make_scarlet_server(
        host="127.0.0.1",
        port=args.port,
        userdata_dir=userdata_dir,
        save_passphrase=args.passphrase,
        db_dir=args.db_dir,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    web_url = f"http://127.0.0.1:{args.port}/overlay.html"
    try:
        if args.mode == "web":
            print(f"[scarlet.desktop_overlay] Web HUD 运行中: {web_url} (按 Ctrl+C 退出)")
            webbrowser.open(web_url)
            while True:
                time.sleep(1.0)
        else:
            launch_tk_overlay(
                api_url=f"http://127.0.0.1:{args.port}/api/scarlet/live_advice?top_k=5&top_routes=4",
                web_url=web_url,
                dock_side=args.side,
                panel_width=args.width,
            )
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

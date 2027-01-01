"""Zero-console Windows double-click entrypoint for Chronicle of Scarlet Advisor (Native Qt 6)."""
from __future__ import annotations

import ctypes
import os
from pathlib import Path
import platform
import sys
import traceback


def _show_error(message: str) -> None:
    try:
        base = Path(os.environ.get("APPDATA") or Path.home()) / "ScarletAdvisor"
        base.mkdir(parents=True, exist_ok=True)
        (base / "last_error.log").write_text(message, encoding="utf-8")
    except Exception:
        pass
    if "--smoke-test" in sys.argv:
        return
    if platform.system() == "Windows":
        try:
            ctypes.windll.user32.MessageBoxW(0, message, "绯红编年史 · 实时战术顾问 启动失败", 0x10)
            return
        except Exception:
            pass
    if sys.stderr is not None:
        sys.stderr.write(message + "\n")


def _launch() -> int:
    if not getattr(sys, "frozen", False):
        repo_root = str(Path(__file__).resolve().parent)
        if repo_root not in sys.path:
            sys.path.insert(0, repo_root)
    from scarlet.qt_app import main

    return main(sys.argv[1:])


if __name__ == "__main__":
    try:
        raise SystemExit(_launch())
    except SystemExit:
        raise
    except Exception:
        _show_error(traceback.format_exc(limit=12))
        raise SystemExit(1)

"""Build standalone zero-console Windows executable `dist/ScarletAdvisor.exe` via PyInstaller."""
from __future__ import annotations

from pathlib import Path
import subprocess
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    entry = REPO_ROOT / "ScarletAdvisor.pyw"
    db_dir = REPO_ROOT / "datasets" / "scarlet"
    if not entry.is_file():
        raise SystemExit(f"Missing entrypoint: {entry}")
    if not (db_dir / "index.json").is_file():
        raise SystemExit(f"Missing dataset: {db_dir / 'index.json'}")

    sep = ";" if sys.platform == "win32" else ":"
    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--onefile",
        "--windowed",
        "--noconfirm",
        "--clean",
        "--name",
        "ScarletAdvisor",
        "--paths",
        str(REPO_ROOT),
        "--add-data",
        f"{db_dir}{sep}datasets/scarlet",
        "--exclude-module",
        "tkinter",
        "--exclude-module",
        "PySide6.QtNetwork",
        "--exclude-module",
        "PySide6.QtQml",
        "--exclude-module",
        "PySide6.QtQuick",
        "--exclude-module",
        "PySide6.QtQuickWidgets",
        "--exclude-module",
        "PySide6.QtSvg",
        "--exclude-module",
        "PySide6.QtSql",
        "--exclude-module",
        "PySide6.QtXml",
        "--exclude-module",
        "PySide6.QtTest",
        "--exclude-module",
        "matplotlib",
        "--exclude-module",
        "numpy",
        "--exclude-module",
        "PIL",
        "--exclude-module",
        "pytest",
        str(entry),
    ]
    print("Running:", " ".join(cmd))
    return int(subprocess.call(cmd, cwd=str(REPO_ROOT)))


if __name__ == "__main__":
    raise SystemExit(main())

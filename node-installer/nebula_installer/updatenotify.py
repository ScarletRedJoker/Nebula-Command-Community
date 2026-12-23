"""The small window that asks before an update (nebula-node-update.exe, run at logon and daily for signed-in users).

It reads the notice the daily check left (a version number only) and asks. It changes nothing by itself: "Update now" starts
`nebula-node.exe update apply --yes` with an administrator prompt, which checks the release, its checksum and its signature again before
anything is replaced. The "install future updates without asking" box sets the silent mode the same way."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Callable

from . import __version__, platformx, updater


def elevated_args(state_dir: Path, update_now: bool, silent: bool) -> list[str]:
    if update_now:
        return ["--state-dir", str(state_dir), "update", "apply", "--yes", *(["--mode", "silent"] if silent else [])]
    return ["--state-dir", str(state_dir), "update", "settings", "--mode", "silent"]


def run_elevated(argv: list[str]) -> bool:
    """Windows: ShellExecute with 'runas' (the UAC prompt). Elsewhere: not offered (use `sudo nebula-node update apply`)."""
    exe, args = platformx.self_command()[0], subprocess.list2cmdline(argv)
    if not platformx.is_windows():
        return False
    import ctypes
    return int(ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, args, None, 0)) > 32  # type: ignore[attr-defined]


def prompt(state_dir: Path, pending_dir: Path | None = None, ask: Callable[[str, str], tuple[bool, bool]] | None = None,
           launch: Callable[[list[str]], bool] = run_elevated) -> int:
    version = updater.read_pending(pending_dir)
    if not version:
        return 0
    if updater.load_settings(state_dir).mode == "off":
        return 0
    update_now, silent = (ask or ask_window)(__version__, version)
    if not update_now and not silent:
        return 0
    return 0 if launch(elevated_args(state_dir, update_now, silent)) else 1


def ask_window(current: str, new: str) -> tuple[bool, bool]:  # pragma: no cover - needs a display
    import tkinter as tk
    from tkinter import ttk
    answer = {"now": False}
    win = tk.Tk()
    win.title("Nebula Command node update")
    win.resizable(False, False)
    ttk.Label(win, text=f"Nebula Command node {new} is ready (this PC has {current}).", wraplength=380).pack(anchor="w", padx=14, pady=(14, 4))
    ttk.Label(win, text="Sharing pauses for a minute while it installs. If the update fails, the current version is put back.",
              wraplength=380).pack(anchor="w", padx=14, pady=4)
    silent = tk.BooleanVar(value=False)
    ttk.Checkbutton(win, text="Install future updates without asking", variable=silent).pack(anchor="w", padx=14, pady=8)
    row = ttk.Frame(win)
    row.pack(fill="x", padx=14, pady=(4, 14))

    def now() -> None:
        answer["now"] = True
        win.destroy()

    ttk.Button(row, text="Later", command=win.destroy).pack(side="right")
    ttk.Button(row, text="Update now", command=now).pack(side="right", padx=8)
    win.attributes("-topmost", True)
    win.mainloop()
    return answer["now"], bool(silent.get())


if __name__ == "__main__":  # pragma: no cover
    sys.exit(prompt(platformx.default_state_dir()))

"""Install hub window (tkinter): the shared catalog as a list, with one Install / Update / Remove button per row.

A thin face over hub.run_hub, which does the planning, the fit check, the risk gate, the audit log and the rollback. Work runs on a
background thread so the window stays responsive; output lines go to the log box."""
from __future__ import annotations

import contextlib
import io
import queue
import threading
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Any, Callable

from . import models, platformx


def run_hub_window(args: Any, hub: Any, comps: dict, state: Any, items: list, facts: dict, ctx_factory: Callable[[bool], Any]) -> int:
    win = tk.Tk()
    win.title("Nebula Command install hub")
    win.geometry("860x560")
    out: queue.Queue[str | None] = queue.Queue()

    hw = ttk.Label(win, text="This machine: " + ", ".join(f"{k.replace('_mb', '')} {v // 1024 if isinstance(v, int) else v}{' GB' if isinstance(v, int) else ''}"
                                                          for k, v in facts.items()))
    hw.pack(anchor="w", padx=12, pady=(10, 4))
    cols = ("kind", "status", "fit", "size")
    tree = ttk.Treeview(win, columns=cols, show="tree headings", height=14)
    tree.heading("#0", text="Item")
    for c, w in zip(cols, (80, 120, 330, 70)):
        tree.heading(c, text=c.title())
        tree.column(c, width=w, anchor="w")
    tree.column("#0", width=230)
    tree.pack(fill="both", expand=True, padx=12)
    log = tk.Text(win, height=8, state="disabled")
    log.pack(fill="x", padx=12, pady=6)
    buttons = ttk.Frame(win)
    buttons.pack(fill="x", padx=12, pady=(0, 10))

    def refresh() -> None:
        tree.delete(*tree.get_children())
        for row in hub.listing(items, facts, state, comps, models.installed_tags()):
            if not row["local"]:
                continue
            fitness = "fits" if row["fit"]["fits"] else row["fit"]["reason"]
            if row["fit"]["unknown"]:
                fitness += " (couldn't check " + ", ".join(row["fit"]["unknown"]) + ")"
            size = f"{row['download_mb'] / 1024:.1f} GB" if row["download_mb"] >= 1024 else (f"{row['download_mb']} MB" if row["download_mb"] else "")
            tree.insert("", "end", iid=row["id"], text=row["title"], values=(row["kind"], row["status"].replace("_", " "), fitness, size))

    def say(line: str | None) -> None:
        out.put(line)

    def pump() -> None:
        while True:
            try:
                line = out.get_nowait()
            except queue.Empty:
                break
            if line is None:
                refresh()
                for b in buttons.winfo_children():
                    b.configure(state="normal")
                continue
            log.configure(state="normal")
            log.insert("end", line + "\n")
            log.see("end")
            log.configure(state="disabled")
        win.after(200, pump)

    def act(action: str) -> None:
        sel = list(tree.selection())
        if not sel:
            messagebox.showinfo("Install hub", "Pick an item first.")
            return
        if action == "remove" and not messagebox.askyesno("Install hub", "Remove " + ", ".join(sel) + " from this machine?"):
            return
        for b in buttons.winfo_children():
            b.configure(state="disabled")

        def work() -> None:
            buf = io.StringIO()
            try:
                with contextlib.redirect_stdout(buf):
                    res = hub.run_hub(action, sel, items, comps, state, ctx_factory(False), facts, platformx.system())
                for line in res.lines:
                    say(line)
                say(("Done: " if res.ok else "Didn't finish: ") + ", ".join(sel))
            except Exception as exc:  # shown to the person; the CLI path raises instead
                say(f"{action} stopped: {exc}")
            say(None)

        threading.Thread(target=work, daemon=True).start()

    for label, action in (("Install", "install"), ("Update", "update"), ("Remove", "remove")):
        ttk.Button(buttons, text=label, command=lambda a=action: act(a)).pack(side="left", padx=(0, 8))
    ttk.Button(buttons, text="Refresh", command=refresh).pack(side="right")
    refresh()
    win.after(200, pump)
    win.mainloop()
    return 0

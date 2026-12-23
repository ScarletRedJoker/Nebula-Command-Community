"""Setup wizard (tkinter, ships with Python): the same steps as `nebula-install setup`, for people who'd rather click.

Pages: this machine -> what to install -> connection -> sharing limits -> review -> install. Nothing changes until Install is pressed
on the review page. Secrets typed here go straight to their private files and are never shown again or logged."""
from __future__ import annotations

import contextlib
import io
import queue
import threading
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk
from typing import Callable

from . import features as featmod, hwscan, linkworker, portal
from .executor import Context
from .nodeconfig import ConfigError, suggested_limits, validate_share
from .setup import Answers, enrolled_portal, execute, plan_lines, prepare, pull_recommended, scan_and_choices

PAD = {"padx": 12, "pady": 4}


class Wizard:
    def __init__(self, root_dir: Path, state_dir: Path, components_dir: Path, ctx_factory: Callable[[str], Context],
                 enroll: Callable[[Answers], int], node_id: str = ""):
        self.root_dir, self.state_dir, self.components_dir = root_dir, state_dir, components_dir
        self.ctx_factory, self.enroll = ctx_factory, enroll
        self.win = tk.Tk()
        self.win.title("Nebula Command node setup")
        self.win.geometry("760x600")
        self.win.minsize(640, 520)
        self.report, self.choices = scan_and_choices(root_dir)
        self.limits = suggested_limits(self.report)
        self.pages: list[Callable[[], None]] = [self.page_machine, self.page_features, self.page_connection, self.page_share, self.page_review]
        self.index = 0
        self.vars: dict[str, tk.Variable] = {}
        self.feature_vars: dict[str, tk.BooleanVar] = {}
        self.prep = None
        self.log_queue: queue.Queue[str | None] = queue.Queue()
        self.body = ttk.Frame(self.win)
        self.body.pack(fill="both", expand=True)
        nav = ttk.Frame(self.win)
        nav.pack(fill="x", side="bottom", pady=8)
        self.back = ttk.Button(nav, text="Back", command=self.go_back)
        self.back.pack(side="left", padx=12)
        self.next = ttk.Button(nav, text="Next", command=self.go_next)
        self.next.pack(side="right", padx=12)
        self._init_vars(node_id)
        self.show()

    # -- state -------------------------------------------------------------------------------------------------------------
    def _init_vars(self, node_id: str) -> None:
        v = self.vars
        v["portal"] = tk.StringVar()
        v["relay"] = tk.StringVar()
        v["node_id"] = tk.StringVar(value=node_id or self.report.get("os", {}).get("hostname", "").lower())
        for secret in ("enroll_code", "share_token", "tailscale_auth_key"):
            v[secret] = tk.StringVar()
        lim = self.limits
        v["max_vram_gb"] = tk.IntVar(value=lim.max_vram_mb // 1024)
        v["max_parallel_jobs"] = tk.IntVar(value=lim.max_parallel_jobs)
        v["max_ctx"] = tk.IntVar(value=lim.max_ctx)
        v["pause_when_busy"] = tk.BooleanVar(value=lim.pause_when_busy)
        v["busy_processes"] = tk.StringVar(value=", ".join(lim.busy_processes))
        v["any_time"] = tk.BooleanVar(value=True)
        v["days"] = tk.StringVar(value="mon-sun")
        v["start"] = tk.StringVar(value="22:00")
        v["end"] = tk.StringVar(value="08:00")
        v["accept_terms"] = tk.BooleanVar(value=False)
        from . import updater
        v["silent_updates"] = tk.BooleanVar(value=updater.load_settings(self.state_dir).mode == "silent")
        for c in self.choices:
            self.feature_vars[c.feature.id] = tk.BooleanVar(value=c.default or c.feature.id == "join")

    def selected(self) -> list[str]:
        return [fid for fid, var in self.feature_vars.items() if var.get()]

    def answers(self) -> Answers:
        v = self.vars
        share = {"max_vram_mb": int(v["max_vram_gb"].get()) * 1024, "max_parallel_jobs": int(v["max_parallel_jobs"].get()),
                 "max_ctx": int(v["max_ctx"].get()), "pause_when_busy": bool(v["pause_when_busy"].get()),
                 "busy_processes": [p.strip() for p in v["busy_processes"].get().split(",") if p.strip()]}
        if not v["any_time"].get():
            share["schedule"] = [{"days": v["days"].get().strip() or "mon-sun", "start": v["start"].get().strip(), "end": v["end"].get().strip()}]
        return Answers(features=self.selected(), limits=validate_share(share, self.limits), portal=v["portal"].get().strip(),
                       relay=v["relay"].get().strip(), node_id=v["node_id"].get().strip(), enroll_code=v["enroll_code"].get().strip(), share_token=v["share_token"].get().strip(),
                       tailscale_auth_key=v["tailscale_auth_key"].get().strip(), accept_all_terms=bool(v["accept_terms"].get()),
                       update_mode="silent" if v["silent_updates"].get() else "prompt")

    # -- navigation --------------------------------------------------------------------------------------------------------
    def show(self) -> None:
        self.win.unbind_all("<MouseWheel>")
        for child in self.body.winfo_children():
            child.destroy()
        self.pages[self.index]()
        self.back.state(["!disabled"] if self.index > 0 else ["disabled"])
        self.next.config(text="Install" if self.index == len(self.pages) - 1 else "Next")

    def go_back(self) -> None:
        self.index = max(0, self.index - 1)
        self.show()

    def go_next(self) -> None:
        if self.index == len(self.pages) - 1:
            return self.install()
        if self.pages[self.index] == self.page_share or self.pages[self.index] == self.page_connection:
            try:
                self.answers()
            except (ConfigError, ValueError, tk.TclError) as exc:
                return messagebox.showerror("Check this page", str(exc))
        self.index += 1
        self.show()

    def heading(self, text: str, sub: str = "") -> None:
        ttk.Label(self.body, text=text, font=("Segoe UI", 14, "bold")).pack(anchor="w", padx=12, pady=(12, 2))
        if sub:
            ttk.Label(self.body, text=sub, wraplength=700, justify="left").pack(anchor="w", **PAD)

    # -- pages -------------------------------------------------------------------------------------------------------------
    def page_machine(self) -> None:
        self.heading("This machine", "Setup looked at this PC (read-only) to see what it can do. Nothing has been changed.")
        for line in hwscan.summary_lines(self.report):
            ttk.Label(self.body, text=line).pack(anchor="w", padx=24, pady=1)

    def page_features(self) -> None:
        self.heading("What to install", "Pick what this PC should do. Greyed-out items can't run here yet; the reason is next to them. "
                                        "The homelab can only ever install what you tick here.")
        canvas = tk.Canvas(self.body, highlightthickness=0)
        frame = ttk.Frame(canvas)
        scroll = ttk.Scrollbar(self.body, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        canvas.pack(fill="both", expand=True, padx=12)
        canvas.create_window((0, 0), window=frame, anchor="nw")
        frame.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind_all("<MouseWheel>", lambda e: canvas.yview_scroll(int(-e.delta / 120) or (-1 if e.delta > 0 else 1), "units"))
        for c in self.choices:
            box = ttk.Frame(frame)
            box.pack(fill="x", pady=4)
            cb = ttk.Checkbutton(box, text=c.feature.title, variable=self.feature_vars[c.feature.id])
            cb.pack(anchor="w")
            if c.feature.id == "join" or not c.can_install:
                cb.state(["disabled"])
            if not c.can_install and not c.already_present:
                self.feature_vars[c.feature.id].set(False)
            text = c.feature.description + (f"\nUses: {c.feature.impact}" if c.feature.impact else "")
            if c.reason:
                text += f"\n{c.reason}"
            ttk.Label(box, text=text, wraplength=640, justify="left", foreground="#555").pack(anchor="w", padx=24)

    def page_connection(self) -> None:
        self.heading("Connect to the homelab", "Pressing Install sends a join request to the Nebula dashboard, and the network's owner approves it there. "
                                               "Keys are made and stored privately on this PC.")
        form = ttk.Frame(self.body)
        form.pack(fill="x", padx=12)
        rows = [("Name for this PC", "node_id", False)]
        if not portal.DEFAULT_PORTAL and not enrolled_portal(self.state_dir):  # no address built into this copy: ask for it
            rows.append(("Dashboard address (https://...)", "portal", False))
        if not linkworker.DEFAULT_RELAY and "link" in self.selected():
            rows.append(("Link relay address (https://...)", "relay", False))
        if "tailnet" in self.selected() and not self.report.get("network", {}).get("tailscale_ip"):
            rows.append(("Tailscale auth key", "tailscale_auth_key", True))
        for i, (label, key, secret) in enumerate(rows):
            ttk.Label(form, text=label).grid(row=i, column=0, sticky="w", pady=4)
            ttk.Entry(form, textvariable=self.vars[key], width=56, show="*" if secret else "").grid(row=i, column=1, sticky="we", pady=4, padx=8)
        if self.report.get("network", {}).get("tailscale_ip"):
            ttk.Label(self.body, text=f"Tailscale is already connected here ({self.report['network']['tailscale_ip']}); setup leaves it as it is.",
                      wraplength=700).pack(anchor="w", **PAD)

    def page_share(self) -> None:
        if "share" not in self.selected():
            self.heading("Sharing", "You didn't choose to share compute, so there's nothing to set here.")
            return
        gpu = hwscan.best_gpu(self.report)
        total_gb = max(1, int(gpu["vram_total_mb"]) // 1024) if gpu and gpu.get("vram_total_mb") else 24
        self.heading("Sharing limits", "The homelab only gets what you allow here. You can change these later by running setup again.")
        form = ttk.Frame(self.body)
        form.pack(fill="x", padx=12)
        ttk.Label(form, text=f"Largest model it may load (GB of {total_gb} GB GPU memory)").grid(row=0, column=0, sticky="w", pady=4)
        ttk.Spinbox(form, from_=1, to=total_gb, textvariable=self.vars["max_vram_gb"], width=6).grid(row=0, column=1, sticky="w")
        ttk.Label(form, text="Requests at once").grid(row=1, column=0, sticky="w", pady=4)
        ttk.Spinbox(form, from_=1, to=4, textvariable=self.vars["max_parallel_jobs"], width=6).grid(row=1, column=1, sticky="w")
        ttk.Label(form, text="Longest context (tokens)").grid(row=2, column=0, sticky="w", pady=4)
        ttk.Combobox(form, values=[4096, 8192, 16384, 32768], textvariable=self.vars["max_ctx"], width=8, state="readonly").grid(row=2, column=1, sticky="w")
        ttk.Checkbutton(form, text="Step aside while I'm using the PC (GPU busy or one of these programs open)",
                        variable=self.vars["pause_when_busy"]).grid(row=3, column=0, columnspan=2, sticky="w", pady=(10, 2))
        ttk.Entry(form, textvariable=self.vars["busy_processes"], width=70).grid(row=4, column=0, columnspan=2, sticky="we")
        ttk.Checkbutton(form, text="Share at any time", variable=self.vars["any_time"]).grid(row=5, column=0, sticky="w", pady=(10, 2))
        hours = ttk.Frame(form)
        hours.grid(row=6, column=0, columnspan=2, sticky="w")
        ttk.Label(hours, text="otherwise days").pack(side="left")
        ttk.Entry(hours, textvariable=self.vars["days"], width=10).pack(side="left", padx=4)
        ttk.Label(hours, text="from").pack(side="left")
        ttk.Entry(hours, textvariable=self.vars["start"], width=6).pack(side="left", padx=4)
        ttk.Label(hours, text="to").pack(side="left")
        ttk.Entry(hours, textvariable=self.vars["end"], width=6).pack(side="left", padx=4)

    def page_review(self) -> None:
        self.heading("Review", "Nothing has been installed yet. Press Install to go ahead.")
        try:
            self.prep = prepare(self.report, self.choices, self.answers(), self.state_dir)
        except (ConfigError, ValueError, portal.PortalError) as exc:
            ttk.Label(self.body, text=f"Can't continue: {exc}", foreground="#b00020", wraplength=700).pack(anchor="w", **PAD)
            self.next.state(["disabled"])
            return
        text = tk.Text(self.body, height=14, wrap="word")
        text.insert("end", "\n".join(plan_lines(self.prep)))
        text.configure(state="disabled")
        text.pack(fill="both", expand=True, **PAD)
        terms = sorted({c.feature.accepts_terms for c in self.choices if c.feature.id in self.prep.answers.features
                        and c.feature.accepts_terms and not c.already_present})
        if terms:
            ttk.Checkbutton(self.body, text="I accept the terms of: " + ", ".join(terms), variable=self.vars["accept_terms"],
                            command=self.show).pack(anchor="w", **PAD)
        ttk.Checkbutton(self.body, text="Install Nebula node updates without asking (otherwise you're asked first)",
                        variable=self.vars["silent_updates"]).pack(anchor="w", **PAD)
        still = [m for m in self.prep.missing if not m.startswith("accept_terms:")]
        if still:
            ttk.Label(self.body, text="Still needed on the Connect page: " + ", ".join(m.replace("_", " ") for m in still),
                      foreground="#b00020").pack(anchor="w", **PAD)
        self.next.state(["disabled"] if self.prep.missing else ["!disabled"])

    # -- install -----------------------------------------------------------------------------------------------------------
    def install(self) -> None:
        if not self.prep or self.prep.missing:
            return
        for child in self.body.winfo_children():
            child.destroy()
        self.heading("Installing", "This can take a while if Tailscale or Ollama need downloading.")
        log = tk.Text(self.body, height=20, wrap="word")
        log.pack(fill="both", expand=True, **PAD)
        self.back.state(["disabled"])
        self.next.state(["disabled"])
        prep = self.prep
        prep.answers.update_mode = "silent" if self.vars["silent_updates"].get() else "prompt"  # the box may change after the review drew

        def work() -> None:
            buf = io.StringIO()

            def say(line: str) -> None:
                self.log_queue.put(line)

            with contextlib.redirect_stdout(buf):
                rc = execute(prep, self.state_dir, self.components_dir, self.ctx_factory(prep.answers.node_id),
                             lambda a: self.enroll(a), log=say, pull_models=pull_recommended(self.root_dir))
            for line in buf.getvalue().splitlines():
                self.log_queue.put(line)
            self.log_queue.put("" if rc == 0 else "Setup stopped. Fix the problem above and run setup again; finished steps are kept.")
            self.log_queue.put(None)

        def pump() -> None:
            try:
                while True:
                    line = self.log_queue.get_nowait()
                    if line is None:
                        self.next.config(text="Close", command=self.win.destroy)
                        self.next.state(["!disabled"])
                        return
                    log.insert("end", line + "\n")
                    log.see("end")
            except queue.Empty:
                self.win.after(200, pump)

        threading.Thread(target=work, daemon=True).start()
        self.win.after(200, pump)

    def run(self) -> int:
        self.win.mainloop()
        return 0


def run_wizard(root_dir: Path, state_dir: Path, components_dir: Path, ctx_factory, enroll, node_id: str = "") -> int:
    return Wizard(root_dir, state_dir, components_dir, ctx_factory, enroll, node_id).run()

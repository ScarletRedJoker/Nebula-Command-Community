"""Applies a plan. Stops at the first failure, saving state after every success so a rerun resumes where it stopped."""
from __future__ import annotations

import time
from pathlib import Path

from .executor import Context, StepError, run_steps
from .governance import Action, audit, held
from .manifest import Component
from .state import State


class Held(RuntimeError):
    def __init__(self, actions: list[Action]):
        super().__init__("high-risk actions need --allow-high: " + ", ".join(f"{a.kind} {a.component}" for a in actions))
        self.actions = actions


def apply(components: dict[str, Component], state: State, actions: list[Action], ctx: Context, allow_high: bool = False) -> list[dict]:
    blocked = held(actions, allow_high)
    if blocked:
        for a in blocked:
            audit(state.dir, "held", component=a.component, kind=a.kind, risk=a.risk)
        raise Held(blocked)
    results: list[dict] = []
    for action in actions:
        if action.kind == "noop":
            results.append({"component": action.component, "kind": "noop", "ok": True})
            continue
        comp = components[action.component]
        try:
            if action.kind == "remove":
                run_steps(comp, comp.uninstall, ctx)
                outcome: dict = {}
            else:
                outcome = run_steps(comp, comp.steps, ctx)
        except StepError as exc:
            audit(state.dir, "failed", component=action.component, kind=action.kind, error=str(exc), dry_run=ctx.dry_run)
            results.append({"component": action.component, "kind": action.kind, "ok": False, "error": str(exc)})
            return results
        if not ctx.dry_run:
            if action.kind == "remove":
                for f in state.components.get(action.component, {}).get("files", []):
                    Path(f).unlink(missing_ok=True)
                state.components.pop(action.component, None)
            else:
                state.components[action.component] = {"version": comp.version, "digest": comp.digest, "files": outcome["files"], "env": outcome["env"], "installed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
            state.record(action.kind, component=action.component)
            state.save()
            audit(state.dir, "applied", component=action.component, kind=action.kind, risk=action.risk)
        results.append({"component": action.component, "kind": action.kind, "ok": True})
    return results

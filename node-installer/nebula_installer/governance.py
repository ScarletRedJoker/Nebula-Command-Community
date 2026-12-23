"""Risk gate. Installs are low, updates medium, removals high. High-risk actions never run without an explicit flag, and every
decision is appended to an audit log so the portal (or the owner) can see what was allowed or held."""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path

ORDER = {"low": 1, "medium": 2, "high": 3}


@dataclass(frozen=True)
class Action:
    kind: str  # install | update | remove | noop
    component: str
    reason: str
    risk: str


def risk_for(kind: str, component_risk: str) -> str:
    if kind == "remove":
        return "high"
    if kind == "update":
        return max(("medium", component_risk), key=ORDER.__getitem__)
    if kind == "install":
        return component_risk
    return "low"


def held(actions: list[Action], allow_high: bool) -> list[Action]:
    """Actions that may not run under the current approval."""
    return [a for a in actions if a.kind != "noop" and a.risk == "high" and not allow_high]


def audit(state_dir: Path, event: str, **fields: object) -> None:
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    line = json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "event": event, **fields}, sort_keys=True)
    path = state_dir / "audit.jsonl"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fh.write(line + "\n")

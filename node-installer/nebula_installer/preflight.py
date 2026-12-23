"""Checks that run before anything is changed. Reports names and booleans only, never values."""
from __future__ import annotations

import shutil
import socket
from dataclasses import dataclass
from pathlib import Path

from .manifest import Component


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str = ""


def port_free(port: int, host: str = "0.0.0.0") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind((host, port))
        except OSError:
            return False
    return True


def run_preflight(comps: list[Component], installed: set[str], state_dir: Path, min_free_mb: int = 2048) -> list[Check]:
    checks: list[Check] = []
    for comp in comps:
        for binary in comp.requires:
            checks.append(Check(f"{comp.id}: program {binary}", shutil.which(binary) is not None, "" if shutil.which(binary) else "not on PATH"))
        for port in comp.ports:
            if comp.id in installed:
                checks.append(Check(f"{comp.id}: port {port}", True, "owned by the installed component"))
            else:
                free = port_free(port)
                checks.append(Check(f"{comp.id}: port {port}", free, "" if free else "already in use by another process"))
    probe = state_dir if state_dir.exists() else state_dir.parent
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    free_mb = shutil.disk_usage(probe).free // (1024 * 1024)
    checks.append(Check(f"disk space at {probe}", free_mb >= min_free_mb, f"{free_mb} MB free, need {min_free_mb}"))
    return checks

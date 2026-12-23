"""Env files for components. Existing values are preserved on every run (an update must never rotate a secret); only missing
keys are generated. Values are never returned or logged: callers get fingerprints."""
from __future__ import annotations

import hashlib
import os
import secrets
from pathlib import Path

from .platformx import restrict_to_owner


def fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:12]


def _read(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            if line and not line.startswith("#") and "=" in line:
                key, _, val = line.partition("=")
                values[key.strip()] = val
    return values


def write_private_file(path: Path, content: str) -> None:
    """Create with 0600 from the first byte (no window where it is readable), then replace atomically."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(content)
    restrict_to_owner(tmp)  # Windows ignores the 0600 mode: lock the ACL down before the file takes its real name
    os.replace(tmp, path)


def ensure_env(path: Path, generate: list[str], fixed: dict[str, str] | None = None) -> dict[str, str]:
    """Return {key: fingerprint} for every key now in the file. Generates only keys that are absent."""
    values = _read(path)
    changed = False
    for key in generate:
        if not values.get(key):
            values[key] = secrets.token_urlsafe(32)
            changed = True
    for key, val in (fixed or {}).items():
        if key not in values:
            values[key] = val
            changed = True
    if changed or not path.exists():
        write_private_file(path, "".join(f"{k}={v}\n" for k, v in sorted(values.items())))
    return {k: fingerprint(v) for k, v in values.items()}

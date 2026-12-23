"""Node state: what is installed, at which version and digest. Written atomically; guarded by a lock file."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

MAX_HISTORY = 200


class StateLocked(RuntimeError):
    pass


class State:
    def __init__(self, directory: Path):
        self.dir = Path(directory)
        self.path = self.dir / "state.json"
        self.lock_path = self.dir / "state.lock"
        self.data: dict[str, Any] = {"schema": 1, "components": {}, "models": {}, "last_revision": 0, "history": []}
        if self.path.exists():
            self.data.update(json.loads(self.path.read_text(encoding="utf-8-sig")))

    @property
    def components(self) -> dict[str, dict[str, Any]]:
        return self.data["components"]

    def __enter__(self) -> "State":
        self.dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            fd = os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            raise StateLocked(f"another installer run holds {self.lock_path} (delete it only if no run is active)") from None
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        return self

    def __exit__(self, *exc: object) -> None:
        self.lock_path.unlink(missing_ok=True)

    def record(self, event: str, **fields: Any) -> None:
        self.data["history"].append({"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "event": event, **fields})
        del self.data["history"][:-MAX_HISTORY]

    def save(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(self.data, fh, indent=2, sort_keys=True)
        os.replace(tmp, self.path)

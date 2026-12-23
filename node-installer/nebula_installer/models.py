"""AI model setup. A models manifest lists what a node of a given size should run; the plan is the difference from what Ollama already has.
The installer only ever adds models. It has no removal path, because aliases such as gpt-5 / gpt-4o-mini / text-embedding-3-small
are load-bearing for the AI gateway."""
from __future__ import annotations

import json
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class Model:
    tag: str
    role: str  # resident | on_demand | embedding
    min_vram_mb: int
    context: int = 8192
    note: str = ""


def load_models(path: Path) -> list[Model]:
    data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    return [Model(tag=m["tag"], role=m["role"], min_vram_mb=int(m["min_vram_mb"]), context=int(m.get("context", 8192)), note=m.get("note", "")) for m in data["models"]]


def select(models: list[Model], vram_mb: int) -> list[Model]:
    """Everything that fits this node's largest GPU. No GPU (vram 0) selects only models declared with min_vram_mb 0."""
    return [m for m in models if m.min_vram_mb <= vram_mb]


def installed_tags(host: str = "http://127.0.0.1:11434", timeout: int = 10) -> set[str] | None:
    """None means Ollama could not be reached (do not assume nothing is installed)."""
    try:
        with urllib.request.urlopen(f"{host}/api/tags", timeout=timeout) as resp:  # noqa: S310
            return {m["name"] for m in json.load(resp).get("models", [])}
    except (OSError, ValueError):
        return None


def plan_models(wanted: list[Model], have: set[str] | None) -> list[dict[str, Any]]:
    out = []
    for m in wanted:
        if have is None:
            out.append({"tag": m.tag, "action": "unknown", "reason": "Ollama unreachable"})
        elif m.tag in have:
            out.append({"tag": m.tag, "action": "noop", "reason": "already present"})
        else:
            out.append({"tag": m.tag, "action": "pull", "argv": ["ollama", "pull", m.tag], "role": m.role})
    return out

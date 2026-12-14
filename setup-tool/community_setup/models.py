"""Which Ollama models fit this computer, and which of those are missing. The tool only ever adds models; it never removes one."""
from __future__ import annotations

import json
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

OLLAMA_URL = "http://127.0.0.1:11434"


@dataclass(frozen=True)
class Model:
    tag: str
    min_vram_mb: int
    note: str = ""


def load_models(path: Path) -> list[Model]:
    data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    return [Model(tag=m["tag"], min_vram_mb=int(m["min_vram_mb"]), note=m.get("note", "")) for m in data["models"]]


def select(models: list[Model], vram_mb: int) -> list[Model]:
    """Every model that fits the largest GPU. With no usable GPU (0 MB) only models marked min_vram_mb 0 are chosen."""
    return [m for m in models if m.min_vram_mb <= vram_mb]


def installed_tags(host: str = OLLAMA_URL, timeout: int = 10) -> set[str] | None:
    """None means Ollama did not answer (do not assume nothing is installed)."""
    try:
        with urllib.request.urlopen(f"{host}/api/tags", timeout=timeout) as resp:  # noqa: S310 - loopback only
            return {m["name"] for m in json.load(resp).get("models", [])}
    except (OSError, ValueError):
        return None


def plan(wanted: list[Model], have: set[str] | None) -> list[dict[str, Any]]:
    out = []
    for m in wanted:
        if have is None:
            out.append({"tag": m.tag, "action": "unknown", "reason": "Ollama did not answer"})
        elif m.tag in have or f"{m.tag}:latest" in have:
            out.append({"tag": m.tag, "action": "keep", "reason": "already downloaded"})
        else:
            out.append({"tag": m.tag, "action": "pull", "argv": ["ollama", "pull", m.tag]})
    return out

"""Hardware profile (nvidia-smi and /proc, no torch needed) and an optional Ollama throughput benchmark."""
from __future__ import annotations

import json
import shutil
import subprocess
import urllib.request
from pathlib import Path
from typing import Any


def gpu_profile(run=subprocess.run) -> list[dict[str, Any]]:
    if shutil.which("nvidia-smi") is None:
        return []
    proc = run(["nvidia-smi", "--query-gpu=index,name,memory.total,memory.used", "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=20, check=False)
    gpus = []
    for line in proc.stdout.strip().splitlines() if proc.returncode == 0 else []:
        parts = [p.strip() for p in line.split(",")]
        if len(parts) == 4 and parts[2].isdigit() and parts[3].isdigit():
            gpus.append({"index": int(parts[0]), "name": parts[1], "vram_total_mb": int(parts[2]), "vram_used_mb": int(parts[3])})
    return gpus


def memory_mb(meminfo: Path = Path("/proc/meminfo")) -> int:
    try:
        for line in meminfo.read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError):
        pass
    return 0


def profile(path_for_disk: Path = Path("/")) -> dict[str, Any]:
    ram = memory_mb()
    if not ram:  # no /proc/meminfo (Windows, macOS): ask the OS the way the hardware scan does
        from . import hwscan
        ram = hwscan.memory_mb()
    return {"gpus": gpu_profile(), "ram_mb": ram, "disk_free_mb": shutil.disk_usage(path_for_disk).free // (1024 * 1024)}


def bench_ollama(model: str, host: str = "http://127.0.0.1:11434", timeout: int = 180) -> dict[str, Any]:
    """One short non-streamed generation. Ollama reports its own timings in nanoseconds."""
    body = json.dumps({"model": model, "prompt": "Reply with the single word: ready", "stream": False, "options": {"num_predict": 32}}).encode()
    req = urllib.request.Request(f"{host}/api/generate", data=body, headers={"content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - host comes from the operator
        data = json.load(resp)
    evals, eval_ns = data.get("eval_count", 0), data.get("eval_duration", 0)
    return {"model": model, "tokens_per_s": round(evals / (eval_ns / 1e9), 1) if eval_ns else 0.0,
            "prefill_ms": round(data.get("prompt_eval_duration", 0) / 1e6), "load_ms": round(data.get("load_duration", 0) / 1e6)}

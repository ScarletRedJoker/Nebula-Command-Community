"""Contributor-node configuration: the answers the setup wizard collects, or the file an unattended install reads.

The file holds no secrets. The enrollment code, the share token and the Tailscale auth key come from environment variables or from
files named here, and are never written into node-config.json, the audit log or the console.

    {
      "portal": "https://dashboard.example.com",
      "relay": "https://link.example.com",
      "node_id": "my-desktop",
      "features": ["join", "tailnet", "ollama", "share", "models"],
      "accept_package_agreements": true,
      "secrets": {"enroll_code_file": "C:/setup/enroll-code.txt", "share_token_file": "C:/setup/share-token.txt",
                  "tailscale_auth_key_file": "C:/setup/ts-key.txt"},
      "share": {"max_vram_mb": 8000, "max_parallel_jobs": 1, "max_ctx": 8192, "allowed_models": [],
                "pause_when_busy": true, "busy_gpu_util_pct": 40, "busy_processes": ["UnrealEditor.exe"],
                "schedule": [{"days": "mon-sun", "start": "00:00", "end": "24:00"}]}
    }
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .hwscan import best_gpu

SECRET_ENV = {"enroll_code": "NEBULA_ENROLL_CODE", "share_token": "NEBULA_SHARE_TOKEN", "tailscale_auth_key": "NEBULA_TS_AUTHKEY"}
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
_TIME = re.compile(r"^([01]\d|2[0-4]):([0-5]\d)$")
DEFAULT_BUSY_PROCESSES = ["UnrealEditor.exe", "Unity.exe", "blender.exe", "obs64.exe"]


class ConfigError(ValueError):
    pass


@dataclass
class ShareLimits:
    max_vram_mb: int = 0  # largest model (by size on disk, a stand-in for its VRAM need) the network may load here
    max_ram_mb: int = 0  # reserved for CPU-only models; 0 = no CPU-only sharing
    max_cpu_threads: int = 0  # num_thread cap sent to Ollama; 0 = Ollama's choice
    max_parallel_jobs: int = 1
    max_ctx: int = 8192
    max_predict: int = 2048
    keep_alive: str = "2m"  # how long a model loaded for the network stays loaded after its last request
    allowed_models: list[str] = field(default_factory=list)  # empty = any model that fits max_vram_mb
    pause_when_busy: bool = True
    busy_gpu_util_pct: int = 40  # GPU busier than this (from other work) pauses sharing
    busy_processes: list[str] = field(default_factory=lambda: list(DEFAULT_BUSY_PROCESSES))
    resume_after_idle_minutes: int = 5
    schedule: list[dict[str, str]] = field(default_factory=list)  # empty = any time
    port: int = 11535
    upstream: str = "http://127.0.0.1:11434"


def suggested_limits(report: dict[str, Any]) -> ShareLimits:
    """Defaults: the GPU memory less 2 GB kept for the owner's own screen and apps (never below half, rounded down to a GB), one
    request at a time, a quarter of the CPU threads. Half the card hid common 7B models on 8 GB cards (qwen2.5-coder:7b is ~4.4 GB);
    the gate still pauses when the owner's own work keeps the GPU busy."""
    gpu = best_gpu(report)
    vram = int(gpu.get("vram_total_mb", 0)) if gpu else 0
    threads = int(report.get("cpu", {}).get("logical_cores") or 0)
    cap = max(vram // 2, vram - 2048) if vram else 0
    return ShareLimits(max_vram_mb=cap // 1024 * 1024, max_cpu_threads=max(1, threads // 4) if threads else 0)


def _int(value: Any, name: str, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise ConfigError(f"share.{name} must be a whole number from {lo} to {hi}")
    return value


def _days(spec: str) -> list[str]:
    spec = spec.strip().lower()
    out: list[str] = []
    for part in spec.split(","):
        part = part.strip()
        if "-" in part:
            a, b = part.split("-", 1)
            if a not in DAYS or b not in DAYS:
                raise ConfigError(f"schedule days '{spec}': use mon..sun")
            i, j = DAYS.index(a), DAYS.index(b)
            out += DAYS[i:j + 1] if i <= j else DAYS[i:] + DAYS[:j + 1]
        elif part in DAYS:
            out.append(part)
        else:
            raise ConfigError(f"schedule days '{spec}': use mon..sun")
    return out


def validate_share(raw: dict[str, Any], base: ShareLimits | None = None) -> ShareLimits:
    limits = ShareLimits(**asdict(base)) if base else ShareLimits()
    known = set(asdict(limits))
    unknown = set(raw) - known
    if unknown:
        raise ConfigError(f"unknown share settings: {', '.join(sorted(unknown))}")
    ranges = {"max_vram_mb": (0, 1 << 20), "max_ram_mb": (0, 1 << 22), "max_cpu_threads": (0, 1024), "max_parallel_jobs": (1, 16),
              "max_ctx": (512, 262144), "max_predict": (16, 65536), "busy_gpu_util_pct": (1, 100), "resume_after_idle_minutes": (0, 240),
              "port": (1024, 65535)}
    for key, value in raw.items():
        if key in ranges:
            setattr(limits, key, _int(value, key, *ranges[key]))
        elif key == "pause_when_busy":
            if not isinstance(value, bool):
                raise ConfigError("share.pause_when_busy must be true or false")
            limits.pause_when_busy = value
        elif key in ("allowed_models", "busy_processes"):
            if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() and len(v) < 200 for v in value):
                raise ConfigError(f"share.{key} must be a list of names")
            setattr(limits, key, [v.strip() for v in value])
        elif key == "keep_alive":
            if not isinstance(value, str) or not re.match(r"^(0|\d+[smh])$", value):
                raise ConfigError("share.keep_alive must look like 0, 90s, 2m or 1h")
            limits.keep_alive = value
        elif key == "upstream":
            if value not in ("http://127.0.0.1:11434", "http://localhost:11434") and not re.match(r"^http://127\.0\.0\.1:\d{2,5}$", str(value)):
                raise ConfigError("share.upstream must be this machine's Ollama (http://127.0.0.1:PORT)")
            limits.upstream = value
        elif key == "schedule":
            if not isinstance(value, list):
                raise ConfigError("share.schedule must be a list of {days, start, end}")
            for slot in value:
                if not isinstance(slot, dict) or not _TIME.match(str(slot.get("start", ""))) or not _TIME.match(str(slot.get("end", ""))):
                    raise ConfigError("each share.schedule entry needs start and end as HH:MM (24:00 allowed)")
                _days(str(slot.get("days", "mon-sun")))
            limits.schedule = [{"days": str(s.get("days", "mon-sun")), "start": s["start"], "end": s["end"]} for s in value]
    return limits


def in_schedule(schedule: list[dict[str, str]], weekday: int, minute_of_day: int) -> bool:
    """weekday 0 = Monday. Empty schedule = always. A slot whose end is before its start runs past midnight."""
    if not schedule:
        return True
    today, yesterday = DAYS[weekday], DAYS[(weekday - 1) % 7]
    for slot in schedule:
        days = _days(slot["days"])
        start = int(slot["start"][:2]) * 60 + int(slot["start"][3:])
        end = int(slot["end"][:2]) * 60 + int(slot["end"][3:])
        if start <= end:
            if today in days and start <= minute_of_day < end:
                return True
        else:
            if (today in days and minute_of_day >= start) or (yesterday in days and minute_of_day < end):
                return True
    return False


@dataclass
class NodeConfig:
    portal: str = ""
    relay: str = ""
    node_id: str = ""
    features: list[str] | None = None  # None = the defaults for this machine
    accept_package_agreements: bool = False
    share: dict[str, Any] = field(default_factory=dict)
    secrets: dict[str, str] = field(default_factory=dict)
    updates: str = ""  # "prompt" (ask first), "silent" or "off"; empty keeps what the machine has


def load_config(path: Path) -> NodeConfig:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ConfigError(f"cannot read config {path}: {exc.__class__.__name__}") from exc
    if not isinstance(raw, dict):
        raise ConfigError("config must be a JSON object")
    for secret in SECRET_ENV:
        if secret in raw or secret in (raw.get("share") or {}):
            raise ConfigError(f"put {secret} in a file named by secrets.{secret}_file or in {SECRET_ENV[secret]}, not in the config")
    known = {"portal", "relay", "node_id", "features", "accept_package_agreements", "share", "secrets", "updates", "_note", "$schema"}
    unknown = set(raw) - known
    if unknown:
        raise ConfigError(f"unknown config keys: {', '.join(sorted(unknown))}")
    secrets = raw.get("secrets", {}) or {}
    allowed_secret_keys = {f"{k}_file" for k in SECRET_ENV}
    if not isinstance(secrets, dict) or set(secrets) - allowed_secret_keys:
        raise ConfigError(f"secrets may only name files: {', '.join(sorted(allowed_secret_keys))}")
    features = raw.get("features")
    if features is not None and not (isinstance(features, list) and all(isinstance(f, str) for f in features)):
        raise ConfigError("features must be a list of feature ids")
    if not isinstance(raw.get("accept_package_agreements", False), bool):
        raise ConfigError("accept_package_agreements must be true or false")
    if raw.get("updates", "") not in ("", "prompt", "silent", "off"):
        raise ConfigError("updates must be \"prompt\", \"silent\" or \"off\"")
    return NodeConfig(updates=str(raw.get("updates", "")), portal=str(raw.get("portal", "")), relay=str(raw.get("relay", "")), node_id=str(raw.get("node_id", "")), features=features,
                      accept_package_agreements=bool(raw.get("accept_package_agreements", False)), share=dict(raw.get("share", {}) or {}),
                      secrets={k: str(v) for k, v in secrets.items()})


def read_secret(name: str, cfg: NodeConfig | None = None, env: dict[str, str] | None = None, file_arg: str | None = None) -> str:
    """Environment variable first, then a file given on the command line, then the file the config names. Whitespace trimmed."""
    env = os.environ if env is None else env
    value = env.get(SECRET_ENV[name], "").strip()
    if value:
        return value
    path = file_arg or (cfg.secrets.get(f"{name}_file") if cfg else None)
    if path:
        try:
            return Path(path).read_text(encoding="utf-8-sig").strip()
        except OSError as exc:
            raise ConfigError(f"cannot read the {name.replace('_', ' ')} file ({exc.__class__.__name__})") from exc
    return ""

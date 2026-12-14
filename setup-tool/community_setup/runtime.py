"""Local AI runtime (Ollama) and the Community Edition settings file.

Programs are always called with an argv list, never through a shell. Ollama is installed only on Windows, with winget, and only
after the person running the tool agrees to Ollama's terms. On Linux and macOS the tool says where to get Ollama and changes nothing."""
from __future__ import annotations

import os
import secrets
import shutil
import subprocess
from pathlib import Path
from typing import Callable

Runner = Callable[..., subprocess.CompletedProcess]
OLLAMA_WINGET_ID = "Ollama.Ollama"
OLLAMA_SITE = "https://ollama.com"
WINGET_ALREADY_INSTALLED = (-1978335189, 2316632107)  # 0x8A15002B: already installed or no newer version


class StepFailed(RuntimeError):
    pass


def _run(run: Runner, argv: list[str], what: str, timeout: int = 900, ok_codes: tuple[int, ...] = (0,)) -> None:
    try:
        proc = run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise StepFailed(f"{what}: could not run {Path(argv[0]).name} ({exc.__class__.__name__})") from exc
    if proc.returncode not in ok_codes:
        tail = " | ".join(((proc.stderr or "") + (proc.stdout or "")).strip().splitlines()[-2:])
        raise StepFailed(f"{what}: {Path(argv[0]).name} exited {proc.returncode}{': ' + tail if tail else ''}")


def ollama_exe(which: Callable[[str], str | None] = shutil.which, env: dict[str, str] | None = None) -> str | None:
    env = os.environ if env is None else env
    found = which("ollama")
    if found:
        return found
    local = Path(env.get("LOCALAPPDATA", "")) / "Programs" / "Ollama" / "ollama.exe"
    return str(local) if env.get("LOCALAPPDATA") and local.is_file() else None


def install_ollama(accepted_terms: bool, osname: str, run: Runner = subprocess.run,
                   which: Callable[[str], str | None] = shutil.which) -> str:
    if ollama_exe(which):
        return "Ollama is already installed; left as it is."
    if osname != "windows":
        return f"Ollama is not installed. Install it from {OLLAMA_SITE} (see its Linux and macOS instructions), then run this tool again."
    if not accepted_terms:
        raise StepFailed("Ollama is not installed and its terms were not accepted, so nothing was installed.")
    if not which("winget"):
        raise StepFailed(f"winget is not available. Install Ollama from {OLLAMA_SITE}, then run this tool again.")
    _run(run, ["winget", "install", "--id", OLLAMA_WINGET_ID, "--exact", "--silent", "--disable-interactivity",
               "--accept-package-agreements", "--accept-source-agreements"],
         "installing Ollama", timeout=1800, ok_codes=(0, *WINGET_ALREADY_INSTALLED))
    return "Installed Ollama. It starts in the system tray when you sign in."


def pull(tag: str, run: Runner = subprocess.run, which: Callable[[str], str | None] = shutil.which) -> None:
    exe = ollama_exe(which)
    if not exe:
        raise StepFailed("Ollama is not installed")
    _run(run, [exe, "pull", tag], f"downloading {tag}", timeout=7200)


def write_community_env(checkout: Path) -> str:
    """Create .env for a Community Edition checkout from its .env.community.example, with a fresh database password.
    An existing .env is never changed."""
    checkout = Path(checkout)
    template, target = checkout / ".env.community.example", checkout / ".env"
    if target.exists():
        return f"{target} already exists; left as it is."
    if not template.is_file():
        raise StepFailed(f"{template} not found. Point --dir at a Nebula Command Community Edition checkout.")
    lines = []
    for line in template.read_text(encoding="utf-8").splitlines():
        if line.startswith("POSTGRES_PASSWORD=") and line.strip() == "POSTGRES_PASSWORD=":
            line = "POSTGRES_PASSWORD=" + secrets.token_urlsafe(24)
        lines.append(line)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    return f"Wrote {target} with a new database password (the password is not shown)."

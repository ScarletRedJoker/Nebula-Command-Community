"""Platform differences in one place: where state lives, how files are made private, and where the bundled data is when the installer
runs as a frozen executable (PyInstaller) instead of from a checkout."""
from __future__ import annotations

import os
import platform
import subprocess
import sys
from pathlib import Path

WINDOWS_SERVICE_ACCOUNT = "NT AUTHORITY\\LOCAL SERVICE"


def system() -> str:
    """'windows', 'linux' or 'darwin' (lowercase platform.system())."""
    return platform.system().lower()


def is_windows() -> bool:
    return system() == "windows"


def frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def bundle_root() -> Path | None:
    """Root of the unpacked bundle when frozen. The spec puts deploy/installer/... under it, so it plays the part of the repo root."""
    base = getattr(sys, "_MEIPASS", None)
    return Path(base) if frozen() and base else None


def default_state_dir(env: dict[str, str] | None = None) -> Path:
    env = os.environ if env is None else env
    if env.get("NEBULA_STATE_DIR"):
        return Path(env["NEBULA_STATE_DIR"])
    if is_windows():
        return Path(env.get("ProgramData", r"C:\ProgramData")) / "Nebula"
    if system() == "darwin":
        return Path("/Library/Application Support/Nebula")
    return Path("/var/lib/nebula")


def self_command() -> tuple[str, ...]:
    """argv prefix that starts this installer's CLI again: the frozen console exe, or python plus the nebula-install script."""
    if frozen():
        exe = Path(sys.executable)
        console = exe.with_name("nebula-node.exe")  # the wizard exe is windowed; steps run the console twin next to it
        return (str(console if console.exists() else exe),)
    return (sys.executable, str(Path(__file__).resolve().parent.parent / "nebula-install"))


def restrict_to_owner(path: Path, readers: tuple[str, ...] = (), writers: tuple[str, ...] = (), run=subprocess.run) -> bool:
    """Windows: drop inherited ACEs and grant only SYSTEM and Administrators (plus the given accounts) on `path`. POSIX already got
    0600/0700 from os.open/mkdir, so this is a no-op there. Returns True when an ACL was applied; raises OSError if Windows refused."""
    if not is_windows():
        return False
    # Well-known SIDs so a localized Windows (e.g. "Administratoren") still matches.
    argv = ["icacls", str(path), "/inheritance:r", "/grant:r", "*S-1-5-18:(OI)(CI)F", "/grant:r", "*S-1-5-32-544:(OI)(CI)F"]
    for who in readers:
        argv += ["/grant:r", f"{who}:(OI)(CI)RX"]
    for who in writers:
        argv += ["/grant:r", f"{who}:(OI)(CI)M"]
    if Path(path).is_file():
        argv = [a.replace("(OI)(CI)", "") for a in argv]
    proc = run(argv, capture_output=True, text=True, check=False)
    if proc.returncode != 0:  # a secret left readable by every user is worse than a failed install: stop
        raise OSError(f"icacls could not restrict {path} (exit {proc.returncode})")
    return True


def grant(path: Path, who: str, perms: str, inherit: bool = True, run=subprocess.run) -> bool:
    """Windows: add one ACE (e.g. who='NT AUTHORITY\\LOCAL SERVICE', perms='RX'). inherit=False grants on the folder itself only."""
    if not is_windows():
        return False
    ace = f"{who}:{'(OI)(CI)' if inherit else ''}{perms}"
    return run(["icacls", str(path), "/grant", ace], capture_output=True, text=True, check=False).returncode == 0


def is_admin() -> bool:
    """Windows: running elevated. POSIX: running as root."""
    if is_windows():
        try:
            import ctypes
            return bool(ctypes.windll.shell32.IsUserAnAdmin())  # type: ignore[attr-defined]
        except (AttributeError, OSError):
            return False
    return hasattr(os, "geteuid") and os.geteuid() == 0

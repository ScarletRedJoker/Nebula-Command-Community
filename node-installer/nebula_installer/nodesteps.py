"""Install steps for contributor-node components, run as `nebula-install --state-dir DIR step NAME`.

Component manifests call these through "@nebula" so the same steps work from a checkout and from the packaged nebula-node.exe.
Every external program is called with an argv list (no shell). Installing third-party software (Tailscale, Ollama) only happens when
consent.json records that the machine's owner accepted that package's terms."""
from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Callable
from xml.sax.saxutils import escape

from . import consent, platformx
from .hwscan import parse_tailscale_ip
from .shareproxy import share_dir

TASK_NAME = "\\Nebula\\ShareGate"
FIREWALL_RULE = "Nebula share gate (tailnet only)"
TAILNET_RANGE = "100.64.0.0/10"
LINUX_UNIT = Path("/etc/systemd/system/nebula-share-gate.service")
Runner = Callable[..., subprocess.CompletedProcess]


class StepFailed(RuntimeError):
    pass


def _run(run: Runner, argv: list[str], what: str, timeout: int = 900, ok_codes: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess:
    try:
        proc = run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise StepFailed(f"{what}: could not run {Path(argv[0]).name} ({exc.__class__.__name__})") from exc
    if proc.returncode not in ok_codes:
        tail = " | ".join(((proc.stderr or "") + (proc.stdout or "")).strip().splitlines()[-2:])
        raise StepFailed(f"{what}: {Path(argv[0]).name} exited {proc.returncode}{': ' + tail if tail else ''}")
    return proc


def _accepted(state_dir: Path, feature: str) -> bool:
    data = consent.load(state_dir) or {}
    return feature in (data.get("accepted_terms") or [])


def _which(name: str, extra: list[Path]) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    for path in extra:
        if path.is_file():
            return str(path)
    return None


def tailscale_exe() -> str | None:
    return _which("tailscale", [Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Tailscale" / "tailscale.exe"])


def ollama_exe() -> str | None:
    return _which("ollama", [Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Ollama" / "ollama.exe"])


def winget_present() -> bool:
    return shutil.which("winget") is not None


def winget_install(package: str, run: Runner) -> list[str]:
    if not winget_present():
        raise StepFailed(f"installing {package} needs winget, which this PC doesn't have: install \"App Installer\" from the Microsoft Store "
                         "(or the program itself from its own website), then run Nebula node setup again")
    argv = ["winget", "install", "--id", package, "--exact", "--silent", "--disable-interactivity",
            "--accept-package-agreements", "--accept-source-agreements"]
    # -1978335189 (0x8A15002B): already installed / no newer version; not a failure for us.
    _run(run, argv, f"installing {package}", timeout=1800, ok_codes=(0, -1978335189, 2316632107))
    return argv


# ---- tailnet ------------------------------------------------------------------------------------------------------------------

def authkey_path(state_dir: Path) -> Path:
    return Path(state_dir) / "setup" / "tailscale-authkey"


def tailnet_join(state_dir: Path, node_id: str, run: Runner = subprocess.run, windows: bool | None = None) -> str:
    windows = platformx.is_windows() if windows is None else windows
    exe = tailscale_exe()
    if exe is None:
        if not windows:
            raise StepFailed("Tailscale is not installed: install it from your distribution, then run setup again")
        if not _accepted(state_dir, "tailnet"):
            raise StepFailed("Tailscale is not installed and its terms were not accepted in setup")
        winget_install("Tailscale.Tailscale", run)
        exe = tailscale_exe()
        if exe is None:
            raise StepFailed("Tailscale was installed but tailscale.exe was not found; restart and run setup again")
    current = parse_tailscale_ip(_run(run, [exe, "ip", "-4"], "reading the tailnet address", ok_codes=(0, 1)).stdout)
    key = authkey_path(state_dir)
    if current:
        key.unlink(missing_ok=True)
        return f"already on a tailnet as {current}; if it is not the homelab's, sign out of Tailscale and run setup again"
    if not key.is_file():
        raise StepFailed("no Tailscale auth key: paste the key from the network's owner, or sign in to Tailscale yourself, then run setup again")
    argv = [exe, "up", f"--auth-key=file:{key}", f"--hostname={node_id.lower()}"]
    if windows:
        argv.append("--unattended")  # keep the tailnet up when the user signs out, so sharing hours can include the night
    try:
        _run(run, argv, "joining the tailnet", timeout=300)
    finally:
        key.unlink(missing_ok=True)  # one-time key: never leave it on disk
    address = parse_tailscale_ip(_run(run, [exe, "ip", "-4"], "reading the tailnet address").stdout)
    return f"joined the tailnet as {address or 'an address not reported yet'}"


# ---- ollama -------------------------------------------------------------------------------------------------------------------

def ollama_install(state_dir: Path, run: Runner = subprocess.run, ensure: Callable[[], str] | None = None) -> str:
    """Install Ollama when the owner accepted its terms, then make sure it is running, so models can be pulled and shared now."""
    if ollama_exe():
        done = "Ollama is already installed; left as it is"
    else:
        if not _accepted(state_dir, "ollama"):
            raise StepFailed("Ollama is not installed and its terms were not accepted in setup")
        winget_install("Ollama.Ollama", run)
        done = "installed Ollama"
    return f"{done}; {(ensure or ensure_ollama_running)()}"


OLLAMA_URL = "http://127.0.0.1:11434"


def ollama_answers(timeout: int = 3) -> bool:
    import urllib.request
    try:
        with urllib.request.urlopen(f"{OLLAMA_URL}/api/version", timeout=timeout):  # noqa: S310 - fixed loopback address
            return True
    except OSError:
        return False


def ensure_ollama_running(probe: Callable[[], bool] = ollama_answers, popen: Callable[..., object] = subprocess.Popen,
                          sleep: Callable[[float], None] = time.sleep, wait_seconds: int = 90, windows: bool | None = None) -> str:
    """Start Ollama when it is installed but not answering, and wait for it. On Windows the tray app is started through
    explorer.exe, so it runs as the signed-in user (with that user's models folder) even when setup runs as administrator."""
    if probe():
        return "Ollama is running"
    exe = ollama_exe()
    if not exe:
        return "Ollama is not installed"
    windows = platformx.is_windows() if windows is None else windows
    try:
        if windows:
            app = Path(exe).with_name("ollama app.exe")
            if app.is_file():
                popen([os.path.join(os.environ.get("SystemRoot", "C:\\Windows"), "explorer.exe"), str(app)])
            else:
                popen([exe, "serve"], creationflags=getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0),
                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            return "Ollama is installed but not answering: start it (for example `systemctl start ollama`), then run setup again"
    except OSError as exc:
        return f"Ollama is installed but could not be started ({exc.__class__.__name__}): open Ollama from the Start menu"
    waited = 0.0
    while waited < wait_seconds:
        sleep(3)
        waited += 3
        if probe():
            return "started Ollama"
    return "Ollama did not answer after starting it: open Ollama from the Start menu, then run `nebula-node models --apply`"


# ---- share gate service -------------------------------------------------------------------------------------------------------

def task_xml(command: list[str], description: str = "Nebula Command share gate: serves the homelab from this machine's Ollama within the owner's limits.") -> str:
    """Scheduled task that runs the share gate as LOCAL SERVICE from boot, below-normal priority, restarted if it stops."""
    exe, args = command[0], subprocess.list2cmdline(command[1:])
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>{escape(description)}</Description></RegistrationInfo>
  <Triggers><BootTrigger><Enabled>true</Enabled><Delay>PT1M</Delay></BootTrigger></Triggers>
  <Principals><Principal id="Author"><UserId>S-1-5-19</UserId><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings><StopOnIdleEnd>false</StopOnIdleEnd><RestartOnIdle>false</RestartOnIdle></IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>7</Priority>
    <RestartOnFailure><Interval>PT1M</Interval><Count>999</Count></RestartOnFailure>
  </Settings>
  <Actions Context="Author"><Exec><Command>{escape(exe)}</Command><Arguments>{escape(args)}</Arguments></Exec></Actions>
</Task>
"""


def share_gate_install_windows(state_dir: Path, self_cmd: tuple[str, ...], port: int, run: Runner = subprocess.run, loopback: bool = False) -> str:
    sdir = share_dir(state_dir)
    if not (sdir / "share.env").is_file():
        raise StepFailed("no share token on this machine: setup writes it from the token the network's owner gave you")
    sdir.mkdir(parents=True, exist_ok=True)
    svc = platformx.WINDOWS_SERVICE_ACCOUNT
    # State folder: SYSTEM and Administrators only, plus "list this folder" for the service account so it can reach share\.
    platformx.restrict_to_owner(Path(state_dir), run=run)
    platformx.grant(Path(state_dir), svc, "RX", inherit=False, run=run)
    platformx.restrict_to_owner(sdir, writers=(svc,), run=run)  # it writes requests.log and reads limits.json
    platformx.restrict_to_owner(sdir / "share.env", readers=(svc,), run=run)
    xml_path = sdir / "share-gate-task.xml"
    command = [*self_cmd, "--state-dir", str(state_dir), "share-proxy", "run"]
    if loopback:  # no Tailscale here: the gate listens on this PC only and the Link worker is its only client. No firewall change.
        command += ["--bind", "127.0.0.1"]
    xml_path.write_text(task_xml(command), encoding="utf-16")
    _run(run, ["schtasks", "/Create", "/TN", TASK_NAME, "/XML", str(xml_path), "/F"], "registering the share gate task")
    _run(run, ["netsh", "advfirewall", "firewall", "delete", "rule", f"name={FIREWALL_RULE}"], "clearing the old firewall rule", ok_codes=(0, 1))
    if not loopback:
        _run(run, ["netsh", "advfirewall", "firewall", "add", "rule", f"name={FIREWALL_RULE}", "dir=in", "action=allow", "protocol=TCP",
                   f"localport={port}", f"remoteip={TAILNET_RANGE}", "profile=any"], "opening the share port to the tailnet only")
    _run(run, ["schtasks", "/Run", "/TN", TASK_NAME], "starting the share gate")
    if loopback:
        return f"share gate registered as {TASK_NAME} (LOCAL SERVICE), listening on this PC only (127.0.0.1:{port}); nothing is opened to the network"
    return f"share gate registered as {TASK_NAME} (LOCAL SERVICE), port {port} open to {TAILNET_RANGE} only"


def share_gate_remove_windows(run: Runner = subprocess.run) -> str:
    _run(run, ["schtasks", "/End", "/TN", TASK_NAME], "stopping the share gate", ok_codes=(0, 1))
    _run(run, ["schtasks", "/Delete", "/TN", TASK_NAME, "/F"], "removing the share gate task", ok_codes=(0, 1))
    _run(run, ["netsh", "advfirewall", "firewall", "delete", "rule", f"name={FIREWALL_RULE}"], "removing the firewall rule", ok_codes=(0, 1))
    return "share gate removed"


# ---- Nebula Link worker (outbound connection to the pool relay) ----------------------------------------------------------------

LINK_TASK_NAME = "\\Nebula\\LinkWorker"


def link_install_windows(state_dir: Path, self_cmd: tuple[str, ...], run: Runner = subprocess.run, relay: str = "") -> str:
    """Scheduled task (LOCAL SERVICE, from boot, restarted if it stops) running `nebula-install link`. Outbound connections only:
    no port is opened. It reads node.env (token) and the local share token, so the service account gets read access to those two files.
    A relay address chosen in setup is passed on the command line, because the service account cannot read node.json."""
    sdir = share_dir(state_dir)
    if not (state_dir / "node.env").is_file():
        raise StepFailed("this PC has no node identity yet (the join step must run first)")
    svc = platformx.WINDOWS_SERVICE_ACCOUNT
    platformx.restrict_to_owner(Path(state_dir), run=run)
    platformx.grant(Path(state_dir), svc, "RX", inherit=False, run=run)
    platformx.restrict_to_owner(state_dir / "node.env", readers=(svc,), run=run)
    if (sdir / "share.env").is_file():
        platformx.restrict_to_owner(sdir, writers=(svc,), run=run)
        platformx.restrict_to_owner(sdir / "share.env", readers=(svc,), run=run)
    sdir.mkdir(parents=True, exist_ok=True)
    xml_path = sdir / "link-task.xml"
    command = [*self_cmd, "--state-dir", str(state_dir), "link"] + (["--relay", relay] if relay else [])
    xml_path.write_text(task_xml(command,
                                 "Nebula Command link: serves the pool from this machine's AI runtime over an outbound connection, within the owner's limits."), encoding="utf-16")
    _run(run, ["schtasks", "/Create", "/TN", LINK_TASK_NAME, "/XML", str(xml_path), "/F"], "registering the link task")
    _run(run, ["schtasks", "/Run", "/TN", LINK_TASK_NAME], "starting the link")
    return f"link registered as {LINK_TASK_NAME} (LOCAL SERVICE, starts at boot); outbound connections only, no port opened"


def link_remove_windows(run: Runner = subprocess.run) -> str:
    _run(run, ["schtasks", "/End", "/TN", LINK_TASK_NAME], "stopping the link", ok_codes=(0, 1))
    _run(run, ["schtasks", "/Delete", "/TN", LINK_TASK_NAME, "/F"], "removing the link task", ok_codes=(0, 1))
    return "link removed"


def tailscale_present() -> bool:
    return shutil.which("tailscale") is not None or (Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Tailscale" / "tailscale.exe").is_file()


def linux_unit(self_cmd: tuple[str, ...], state_dir: Path) -> str:
    sdir = share_dir(state_dir)
    exec_start = subprocess.list2cmdline([*self_cmd, "--state-dir", str(state_dir), "share-proxy", "run",
                                          "--token-file", "${CREDENTIALS_DIRECTORY}/share.env",
                                          "--limits-file", "${CREDENTIALS_DIRECTORY}/limits.json", "--log-dir", "/var/lib/nebula-share"])
    return f"""[Unit]
Description=Nebula Command share gate (serves the homelab from the local Ollama within the owner's limits)
After=network-online.target tailscaled.service ollama.service
Wants=network-online.target

[Service]
DynamicUser=yes
StateDirectory=nebula-share
LoadCredential=share.env:{sdir}/share.env
LoadCredential=limits.json:{sdir}/limits.json
ExecStart={exec_start}
Restart=on-failure
RestartSec=30
Nice=10
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=read-only
PrivateTmp=yes
CapabilityBoundingSet=
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX

[Install]
WantedBy=multi-user.target
"""


def share_gate_install_linux(state_dir: Path, self_cmd: tuple[str, ...], run: Runner = subprocess.run, unit_path: Path = LINUX_UNIT) -> str:
    if not (share_dir(state_dir) / "share.env").is_file():
        raise StepFailed("no share token on this machine: setup writes it from the token the network's owner gave you")
    unit_path.write_text(linux_unit(self_cmd, state_dir), encoding="utf-8")
    _run(run, ["systemctl", "daemon-reload"], "reloading systemd")
    _run(run, ["systemctl", "enable", "--now", unit_path.name], "starting the share gate")
    return f"share gate running as {unit_path.name} (limits change: systemctl restart {unit_path.name})"


def share_gate_remove_linux(run: Runner = subprocess.run, unit_path: Path = LINUX_UNIT) -> str:
    _run(run, ["systemctl", "disable", "--now", unit_path.name], "stopping the share gate", ok_codes=(0, 1, 5))
    unit_path.unlink(missing_ok=True)
    _run(run, ["systemctl", "daemon-reload"], "reloading systemd")
    return "share gate removed"


# ---- update checks (run by the Windows installer on install/uninstall; on Linux by hand as root) ----------------------------------

def update_tasks_install_windows(state_dir: Path, self_cmd: tuple[str, ...], run: Runner = subprocess.run) -> str:
    from . import updater
    work = updater.updates_dir(state_dir)
    work.mkdir(parents=True, exist_ok=True)
    pub = updater.public_dir()
    pub.mkdir(parents=True, exist_ok=True)
    platformx.restrict_to_owner(pub, readers=("*S-1-5-32-545",), run=run)  # users read the notice; only SYSTEM/admins write it
    check_xml, notify_xml = work / "update-check-task.xml", work / "update-notify-task.xml"
    check_xml.write_text(updater.checker_xml([*self_cmd, "--state-dir", str(state_dir), "update", "auto"]), encoding="utf-16")
    notifier = Path(self_cmd[0]).with_name("nebula-node-update.exe")
    notify_xml.write_text(updater.notifier_xml([str(notifier), "--state-dir", str(state_dir), "update", "prompt"]), encoding="utf-16")
    _run(run, ["schtasks", "/Create", "/TN", updater.CHECK_TASK, "/XML", str(check_xml), "/F"], "registering the update check")
    _run(run, ["schtasks", "/Create", "/TN", updater.NOTIFY_TASK, "/XML", str(notify_xml), "/F"], "registering the update notice")
    return f"update check registered as {updater.CHECK_TASK} (daily) and {updater.NOTIFY_TASK} (asks signed-in users)"


def update_tasks_remove_windows(run: Runner = subprocess.run) -> str:
    from . import updater
    for task in (updater.CHECK_TASK, updater.NOTIFY_TASK):
        _run(run, ["schtasks", "/Delete", "/TN", task, "/F"], "removing an update task", ok_codes=(0, 1))
    return "update tasks removed"


def update_timer_install_linux(state_dir: Path, self_cmd: tuple[str, ...], run: Runner = subprocess.run, timer_path: Path | None = None) -> str:
    from . import updater
    timer_path = timer_path or updater.LINUX_TIMER
    service, timer = updater.linux_units(self_cmd, state_dir)
    timer_path.with_suffix(".service").write_text(service, encoding="utf-8")
    timer_path.write_text(timer, encoding="utf-8")
    _run(run, ["systemctl", "daemon-reload"], "reloading systemd")
    _run(run, ["systemctl", "enable", "--now", timer_path.name], "starting the update timer")
    return f"daily update check runs from {timer_path.name}"


def update_timer_remove_linux(run: Runner = subprocess.run, timer_path: Path | None = None) -> str:
    from . import updater
    timer_path = timer_path or updater.LINUX_TIMER
    _run(run, ["systemctl", "disable", "--now", timer_path.name], "stopping the update timer", ok_codes=(0, 1, 5))
    timer_path.unlink(missing_ok=True)
    timer_path.with_suffix(".service").unlink(missing_ok=True)
    _run(run, ["systemctl", "daemon-reload"], "reloading systemd")
    return "update timer removed"


# Python tools the install hub may put in their own virtual environment, by PyPI name. Nothing outside this list is ever pip-installed.
PIP_TOOLS = ("yt-dlp",)


def _tool_paths(state_dir: Path, package: str, windows: bool) -> tuple[Path, Path, Path]:
    """(venv, the tool's executable inside it, the link on PATH)."""
    venv = Path(state_dir) / "tools" / package
    exe = venv / ("Scripts" if windows else "bin") / (package + (".exe" if windows else ""))
    root = hasattr(os, "geteuid") and os.geteuid() == 0
    link_dir = Path("/usr/local/bin") if root else Path.home() / ".local" / "bin"
    return venv, exe, link_dir / package


def pip_tool_install(state_dir: Path, package: str, run: Runner = subprocess.run, python: str | None = None,
                     windows: bool | None = None, link: Path | None = None) -> str:
    """Install (or, run again, update) one allow-listed tool from PyPI into state_dir/tools/<package> and link it onto PATH.
    An existing file at the link path that is not our own link is left alone."""
    if package not in PIP_TOOLS:
        raise StepFailed(f"'{package}' is not an allowed hub tool (allowed: {', '.join(PIP_TOOLS)})")
    windows = platformx.is_windows() if windows is None else windows
    python = python or shutil.which("python3") or shutil.which("python")
    if not python:
        raise StepFailed(f"{package}: Python 3 is needed and was not found on PATH")
    venv, exe, default_link = _tool_paths(state_dir, package, windows)
    link = link or default_link
    _run(run, [python, "-m", "venv", str(venv)], f"creating the {package} environment", timeout=300)
    pip = venv / ("Scripts" if windows else "bin") / ("pip.exe" if windows else "pip")
    _run(run, [str(pip), "install", "--upgrade", "--disable-pip-version-check", "--no-input", package], f"installing {package} from PyPI", timeout=900)
    if windows:
        return f"{package} installed at {exe}"
    try:
        if link.is_symlink() and Path(os.readlink(link)) == exe:
            return f"{package} updated ({link})"
        if link.exists() or link.is_symlink():
            return f"{package} installed at {exe}; {link} already exists and was left alone"
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(exe)
    except OSError as exc:
        return f"{package} installed at {exe}; could not link {link} ({exc.__class__.__name__})"
    return f"{package} installed and linked at {link}"


def pip_tool_remove(state_dir: Path, package: str, windows: bool | None = None, link: Path | None = None) -> str:
    if package not in PIP_TOOLS:
        raise StepFailed(f"'{package}' is not an allowed hub tool")
    windows = platformx.is_windows() if windows is None else windows
    venv, exe, default_link = _tool_paths(state_dir, package, windows)
    link = link or default_link
    if link.is_symlink() and Path(os.readlink(link)) == exe:
        link.unlink()
    if venv.is_dir():
        shutil.rmtree(venv)
        return f"{package} removed"
    return f"{package} was not installed"


STEPS = ("tailnet-join", "ollama-install", "share-gate-install", "share-gate-remove", "link-install", "link-remove",
         "update-tasks-install", "update-tasks-remove", "yt-dlp-install", "yt-dlp-remove")


def run_step(name: str, state_dir: Path, node_id: str, self_cmd: tuple[str, ...], port: int = 11535, relay: str = "") -> str:
    windows = platformx.is_windows()
    if name == "tailnet-join":
        return tailnet_join(state_dir, node_id)
    if name == "ollama-install":
        if not windows:
            raise StepFailed("the Ollama step is for Windows; on Linux install Ollama with your package manager")
        return ollama_install(state_dir)
    if name == "share-gate-install":
        return share_gate_install_windows(state_dir, self_cmd, port, loopback=not tailscale_present()) if windows else share_gate_install_linux(state_dir, self_cmd)
    if name == "link-install":
        if not windows:
            raise StepFailed("the link worker auto-start is for Windows; on Linux run `nebula-install link` from a systemd unit")
        return link_install_windows(state_dir, self_cmd, relay=relay)
    if name == "link-remove":
        return link_remove_windows() if windows else "nothing to remove"
    if name == "update-tasks-install":
        return update_tasks_install_windows(state_dir, self_cmd) if windows else update_timer_install_linux(state_dir, self_cmd)
    if name == "update-tasks-remove":
        return update_tasks_remove_windows() if windows else update_timer_remove_linux()
    if name == "share-gate-remove":
        return share_gate_remove_windows() if windows else share_gate_remove_linux()
    if name == "yt-dlp-install":
        return pip_tool_install(state_dir, "yt-dlp")
    if name == "yt-dlp-remove":
        return pip_tool_remove(state_dir, "yt-dlp")
    raise StepFailed(f"unknown step '{name}' (known: {', '.join(STEPS)})")

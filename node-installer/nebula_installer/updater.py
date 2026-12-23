"""Self-update for the packaged node program (nebula-node.exe on Windows, the nebula-node folder on Linux and macOS).

Where updates come from: published (not draft) GitHub releases tagged node-vX.Y.Z, the ones .github/workflows/node-installer.yml drafts
and the owner publishes. Each release carries the installer for every platform and a SHA256SUMS-<platform>.txt. A source can also be an
https URL to a JSON feed of the same shape (see feed_release), for a mirror the nodes can reach without a GitHub token.

Modes, stored in node.json under "updates" (the owner of the machine sets it in the setup window or with `update settings`):
  prompt  (default) check daily; tell the person an update is ready and install it only when they say yes
  silent  check daily and install without asking
  off     never check by itself; `update check` / `update apply` still work by hand

An update is only taken when it is newer than what runs now, its file matches the release's SHA256SUMS, and on Windows, when the
running program is signed, the new installer is signed by the same publisher. Before files are replaced the current program folder is
copied aside; if the installer fails or the new program does not report the expected version, the copy is put back."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import __version__, platformx, site

# This edition's release repository comes from site.json; without one (the Community copy) the public Community repository,
# which needs no token.
DEFAULT_SOURCE = site.load()["updates"] or "github:ScarletRedJoker/Nebula-Command-Community"
MODES = ("prompt", "silent", "off")
CHANNELS = ("stable", "beta")
TAG_RE = re.compile(r"^node-v(\d+)\.(\d+)\.(\d+)$")
GITHUB_HOSTS = {"api.github.com", "github.com"}
MAX_DOWNLOAD = 512 * 1024 * 1024
PUBLIC_DIR_NAME = "NebulaUpdates"  # %ProgramData%\NebulaUpdates: readable by signed-in users so the notifier can see a pending update

Fetch = Callable[[str, dict[str, str]], bytes]
Runner = Callable[..., subprocess.CompletedProcess]


class UpdateError(RuntimeError):
    pass


# ---- settings ------------------------------------------------------------------------------------------------------------------

@dataclass
class Settings:
    mode: str = "prompt"
    source: str = DEFAULT_SOURCE
    channel: str = "stable"


def load_settings(state_dir: Path) -> Settings:
    try:
        raw = json.loads((Path(state_dir) / "node.json").read_text(encoding="utf-8-sig")).get("updates") or {}
    except (OSError, ValueError, AttributeError):
        raw = {}
    s = Settings()
    if raw.get("mode") in MODES:
        s.mode = raw["mode"]
    if raw.get("channel") in CHANNELS:
        s.channel = raw["channel"]
    if isinstance(raw.get("source"), str) and valid_source(raw["source"]):
        s.source = raw["source"]
    return s


def save_settings(state_dir: Path, mode: str | None = None, source: str | None = None, channel: str | None = None) -> Settings:
    from .secretsgen import write_private_file
    if mode is not None and mode not in MODES:
        raise UpdateError(f"mode must be one of {', '.join(MODES)}")
    if channel is not None and channel not in CHANNELS:
        raise UpdateError(f"channel must be one of {', '.join(CHANNELS)}")
    if source is not None and not valid_source(source):
        raise UpdateError("source must be github:OWNER/REPO or an https URL to a release feed")
    path = Path(state_dir) / "node.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        data = {}
    current = load_settings(state_dir)
    data["updates"] = {"mode": mode or current.mode, "source": source or current.source, "channel": channel or current.channel}
    write_private_file(path, json.dumps(data, indent=2, sort_keys=True) + "\n")
    return load_settings(state_dir)


def valid_source(source: str) -> bool:
    if source.startswith("github:"):
        return bool(re.fullmatch(r"github:[A-Za-z0-9-]+/[A-Za-z0-9._-]+", source))
    parts = urllib.parse.urlsplit(source)
    return parts.scheme == "https" and bool(parts.hostname)


# ---- versions and releases -----------------------------------------------------------------------------------------------------

def parse_version(text: str) -> tuple[int, int, int] | None:
    m = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", text.strip()) or TAG_RE.fullmatch(text.strip())
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def current_version() -> tuple[int, int, int]:
    v = parse_version(__version__)
    if v is None:
        raise UpdateError(f"this program's version '{__version__}' is not X.Y.Z")
    return v


@dataclass
class Asset:
    name: str
    url: str           # what to download (the API url for GitHub, so a token works on a private repository)
    size: int = 0


@dataclass
class Release:
    version: tuple[int, int, int]
    tag: str
    page: str = ""
    assets: dict[str, Asset] = field(default_factory=dict)

    @property
    def version_text(self) -> str:
        return ".".join(map(str, self.version))


def github_releases(data: Any, channel: str = "stable") -> list[Release]:
    out = []
    for rel in data if isinstance(data, list) else []:
        if not isinstance(rel, dict) or rel.get("draft") or (rel.get("prerelease") and channel != "beta"):
            continue
        ver = parse_version(str(rel.get("tag_name", ""))) if TAG_RE.match(str(rel.get("tag_name", ""))) else None
        if ver is None:
            continue
        assets = {a["name"]: Asset(a["name"], str(a.get("url") or a.get("browser_download_url")), int(a.get("size") or 0))
                  for a in rel.get("assets") or [] if isinstance(a, dict) and a.get("name")}
        out.append(Release(ver, rel["tag_name"], str(rel.get("html_url", "")), assets))
    return sorted(out, key=lambda r: r.version, reverse=True)


def feed_release(data: Any) -> list[Release]:
    """{"version": "0.3.0", "page": "...", "assets": [{"name": "...", "url": "https://...", "size": 123}]}"""
    if not isinstance(data, dict):
        return []
    ver = parse_version(str(data.get("version", "")))
    if ver is None:
        return []
    assets = {}
    for a in data.get("assets") or []:
        if isinstance(a, dict) and a.get("name") and urllib.parse.urlsplit(str(a.get("url", ""))).scheme == "https":
            assets[str(a["name"])] = Asset(str(a["name"]), str(a["url"]), int(a.get("size") or 0))
    return [Release(ver, f"node-v{'.'.join(map(str, ver))}", str(data.get("page", "")), assets)]


def platform_key(system: str | None = None) -> str:
    system = system or platformx.system()
    return {"windows": "windows", "linux": "linux", "darwin": "macos"}.get(system, system)


def pick_assets(release: Release, system: str | None = None, allow_unsigned: bool = True) -> tuple[Asset, Asset]:
    """(installer, SHA256SUMS) for this platform. Raises when the release has nothing for it."""
    key = platform_key(system)
    sums = release.assets.get(f"SHA256SUMS-{key}.txt")
    v = release.version_text
    if key == "windows":
        names = [f"NebulaNodeSetup-{v}.exe"] + ([f"NebulaNodeSetup-{v}-unsigned.exe"] if allow_unsigned else [])
    elif key == "linux":
        names = [n for n in release.assets if n.startswith(f"nebula-node-{v}") and n.endswith("-linux-x86_64.tar.gz")]
    else:
        names = [n for n in release.assets if n.startswith(f"nebula-node-{v}") and "-macos-" in n and n.endswith(".zip")]
    installer = next((release.assets[n] for n in names if n in release.assets), None)
    if installer is None or sums is None:
        raise UpdateError(f"release {release.tag} has no {key} installer with a checksum file")
    return installer, sums


# ---- network ------------------------------------------------------------------------------------------------------------------

class _NoAuthAcrossHosts(urllib.request.HTTPRedirectHandler):
    """GitHub answers asset downloads with a redirect to a storage host: never carry the token there."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and urllib.parse.urlsplit(newurl).hostname != urllib.parse.urlsplit(req.full_url).hostname:
            for h in ("Authorization", "authorization"):
                new.headers.pop(h, None)
                new.unredirected_hdrs.pop(h, None)
        return new


def default_fetch(url: str, headers: dict[str, str]) -> bytes:
    if urllib.parse.urlsplit(url).scheme != "https":
        raise UpdateError("updates are only fetched over https")
    opener = urllib.request.build_opener(_NoAuthAcrossHosts())
    req = urllib.request.Request(url, headers={"User-Agent": f"nebula-node/{__version__}", **headers})
    try:
        with opener.open(req, timeout=60) as resp:
            data = resp.read(MAX_DOWNLOAD + 1)
    except urllib.error.HTTPError as exc:
        raise UpdateError(f"{urllib.parse.urlsplit(url).hostname} answered {exc.code}") from None
    except (urllib.error.URLError, OSError) as exc:
        raise UpdateError(f"could not reach {urllib.parse.urlsplit(url).hostname}: {exc.__class__.__name__}") from None
    if len(data) > MAX_DOWNLOAD:
        raise UpdateError("download is larger than expected")
    return data


def read_token(state_dir: Path, env: dict[str, str] | None = None) -> str:
    """Optional read-only GitHub token, for a private release repository: NEBULA_UPDATE_TOKEN or {state_dir}/update-token."""
    env = os.environ if env is None else env
    if env.get("NEBULA_UPDATE_TOKEN", "").strip():
        return env["NEBULA_UPDATE_TOKEN"].strip()
    try:
        return (Path(state_dir) / "update-token").read_text(encoding="utf-8-sig").strip()
    except OSError:
        return ""


def _headers(url: str, token: str, accept: str) -> dict[str, str]:
    h = {"Accept": accept}
    if token and urllib.parse.urlsplit(url).hostname in GITHUB_HOSTS:
        h["Authorization"] = f"Bearer {token}"
    return h


def latest(settings: Settings, state_dir: Path, fetch: Fetch = default_fetch) -> Release | None:
    auth_token = read_token(state_dir)
    if settings.source.startswith("github:"):
        repo = settings.source.split(":", 1)[1]
        url = f"https://api.github.com/repos/{repo}/releases?per_page=30"
        try:
            raw = fetch(url, _headers(url, auth_token, "application/vnd.github+json"))
        except UpdateError as exc:
            if "404" in str(exc) and not auth_token:
                raise UpdateError(f"{exc}: a private release repository needs a read-only token in NEBULA_UPDATE_TOKEN or "
                                  f"{Path(state_dir) / 'update-token'}, or point `update settings --source` at a public feed") from None
            raise
        releases = github_releases(json.loads(raw), settings.channel)
    else:
        releases = feed_release(json.loads(fetch(settings.source, {"Accept": "application/json"})))
    return releases[0] if releases else None


def check(settings: Settings, state_dir: Path, fetch: Fetch = default_fetch) -> Release | None:
    """The newest release when it is newer than this program, else None."""
    rel = latest(settings, state_dir, fetch)
    return rel if rel and rel.version > current_version() else None


def download(asset: Asset, sums: Asset, dest_dir: Path, state_dir: Path, fetch: Fetch = default_fetch) -> Path:
    auth_token = read_token(state_dir)
    expected = None
    for line in fetch(sums.url, _headers(sums.url, auth_token, "application/octet-stream")).decode("utf-8", "replace").splitlines():
        parts = line.strip().split()
        if len(parts) == 2 and parts[1].lstrip("*") == asset.name and re.fullmatch(r"[0-9a-fA-F]{64}", parts[0]):
            expected = parts[0].lower()
    if expected is None:
        raise UpdateError(f"the checksum file does not list {asset.name}")
    data = fetch(asset.url, _headers(asset.url, auth_token, "application/octet-stream"))
    actual = hashlib.sha256(data).hexdigest()
    if actual != expected:
        raise UpdateError(f"{asset.name} does not match its checksum (got {actual[:12]}, expected {expected[:12]}): not installed")
    if Path(asset.name).name != asset.name:
        raise UpdateError("asset name holds a path")
    dest_dir.mkdir(parents=True, exist_ok=True)
    out = dest_dir / asset.name
    out.write_bytes(data)
    return out


# ---- signatures (Windows) ------------------------------------------------------------------------------------------------------

def signer(path: Path, run: Runner = subprocess.run) -> str:
    """Subject of a valid Authenticode signature, or "" when unsigned or invalid."""
    script = ("$s = Get-AuthenticodeSignature -LiteralPath $env:NEBULA_SIG_PATH; "
              "if ($s.Status -eq 'Valid') { $s.SignerCertificate.Subject }")
    proc = run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], capture_output=True, text=True, check=False,
               env={**os.environ, "NEBULA_SIG_PATH": str(path)})
    return proc.stdout.strip() if proc.returncode == 0 else ""


def check_signature(new: Path, current: Path, run: Runner = subprocess.run) -> str:
    """Raises if the running program is signed and the new installer is not signed by the same publisher. Returns a note."""
    mine = signer(current, run) if current.exists() else ""
    if not mine:
        return "this build is unsigned, so the update's checksum is the only check"
    theirs = signer(new, run)
    if theirs != mine:
        raise UpdateError("the new installer is not signed by the same publisher as this program: not installed")
    return f"signed by {mine}"


# ---- applying ------------------------------------------------------------------------------------------------------------------

def install_dir() -> Path | None:
    """Folder of the packaged program, or None when running from a checkout (update with git there)."""
    return Path(sys.executable).resolve().parent if platformx.frozen() else None


def updates_dir(state_dir: Path) -> Path:
    return Path(state_dir) / "updates"


def public_dir(env: dict[str, str] | None = None) -> Path:
    env = os.environ if env is None else env
    if platformx.is_windows():
        return Path(env.get("ProgramData", r"C:\ProgramData")) / PUBLIC_DIR_NAME
    return Path(env.get("NEBULA_UPDATES_PUBLIC", "/var/lib/nebula-updates"))


def write_pending(rel: Release | None, directory: Path | None = None) -> None:
    """What the notifier shows. Holds a version and a page only; the elevated apply checks the release again itself."""
    d = directory or public_dir()
    path = d / "pending.json"
    try:
        if rel is None:
            path.unlink(missing_ok=True)
            return
        d.mkdir(parents=True, exist_ok=True)
        _write_notice(path, rel)
    except OSError:  # a notice that can't be written must not fail an update or a check
        pass


def _write_notice(path: Path, rel: Release) -> None:
    path.write_text(json.dumps({"version": rel.version_text, "page": rel.page, "found": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}) + "\n",
                    encoding="utf-8")


def read_pending(directory: Path | None = None) -> str:
    try:
        v = json.loads(((directory or public_dir()) / "pending.json").read_text(encoding="utf-8")).get("version", "")
    except (OSError, ValueError, AttributeError):
        return ""
    ver = parse_version(str(v))
    return ".".join(map(str, ver)) if ver and ver > current_version() else ""


WINDOWS_TASKS = ("\\Nebula\\ShareGate", "\\Nebula\\LinkWorker")

APPLY_PS1 = r"""# Written by nebula-node update apply. Waits for it to exit, copies the program folder aside, runs the new installer silently,
# checks that the new program reports the expected version, and puts the old folder back if anything failed.
param([int]$ParentPid, [string]$Setup, [string]$InstallDir, [string]$Expected, [string]$ResultFile)
$ErrorActionPreference = 'Stop'
function Done($ok, $msg) {
  @{ ok = $ok; version = $Expected; message = $msg; finished = (Get-Date).ToUniversalTime().ToString('o') } | ConvertTo-Json | Set-Content -Encoding UTF8 $ResultFile
}
try { Wait-Process -Id $ParentPid -Timeout 120 -ErrorAction SilentlyContinue } catch {}
$tasks = @(__TASKS__)
$running = @()
foreach ($t in $tasks) {
  & schtasks.exe /Query /TN $t *> $null
  if ($LASTEXITCODE -eq 0) { $running += $t; & schtasks.exe /End /TN $t *> $null }
}
Start-Sleep -Seconds 3
$key = 'HKLM:\Software\Microsoft\Windows\CurrentVersion\Uninstall\NebulaNode'
$oldVersion = (Get-ItemProperty -Path $key -Name DisplayVersion -ErrorAction SilentlyContinue).DisplayVersion
$backup = "$InstallDir.rollback"
try {
  if (Test-Path $backup) { Remove-Item -Recurse -Force $backup }
  Copy-Item -Recurse -Force $InstallDir $backup
} catch { foreach ($t in $running) { & schtasks.exe /Run /TN $t *> $null }; Done $false "could not copy the program aside, nothing changed: $_"; exit 1 }
$ok = $false; $why = ''
try {
  $p = Start-Process -FilePath $Setup -ArgumentList "/S /D=$InstallDir" -Wait -PassThru
  if ($p.ExitCode -ne 0) { $why = "installer exit code $($p.ExitCode)" }
  else {
    $v = (& "$InstallDir\nebula-node.exe" --version 2>&1 | Out-String).Trim()
    if ($LASTEXITCODE -eq 0 -and $v -eq "nebula-install $Expected") { $ok = $true } else { $why = "new program reported '$v'" }
  }
} catch { $why = "$_" }
if (-not $ok) {
  try {
    Remove-Item -Recurse -Force $InstallDir -ErrorAction SilentlyContinue
    Copy-Item -Recurse -Force $backup $InstallDir
    if ($oldVersion) { Set-ItemProperty -Path $key -Name DisplayVersion -Value $oldVersion }
    $why = "$why; rolled back to $oldVersion"
  } catch { $why = "$why; ROLLBACK FAILED, the copy is in $backup : $_" }
}
foreach ($t in $running) { & schtasks.exe /Run /TN $t *> $null }
if ($ok) { Done $true "updated to $Expected" } else { Done $false $why }
"""


def windows_apply_script() -> str:
    return APPLY_PS1.replace("__TASKS__", ", ".join(f"'{t}'" for t in WINDOWS_TASKS))


def apply_windows(setup_exe: Path, inst: Path, expected: str, work: Path, run: Runner = subprocess.Popen) -> Path:
    """Start the swap in a separate PowerShell that outlives this process (the running exe holds its own files). Returns the result
    file it will write."""
    script = work / "apply-update.ps1"
    script.write_text(windows_apply_script(), encoding="utf-8-sig")
    result = work / "last-result.json"
    result.unlink(missing_ok=True)
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script), "-ParentPid", str(os.getpid()),
         "-Setup", str(setup_exe), "-InstallDir", str(inst), "-Expected", expected, "-ResultFile", str(result)],
        creationflags=flags, close_fds=True)
    return result


def _safe_extract(archive: Path, dest: Path) -> None:
    dest.mkdir(parents=True)
    root = dest.resolve()
    if archive.name.endswith(".zip"):
        with zipfile.ZipFile(archive) as z:
            for name in z.namelist():
                if not (root / name).resolve().is_relative_to(root):
                    raise UpdateError("archive holds a path outside its folder")
            z.extractall(dest)
            for info in z.infolist():  # zipfile drops the execute bits; put back what the archive recorded
                mode = (info.external_attr >> 16) & 0o777
                if mode and not info.is_dir():
                    os.chmod(dest / info.filename, mode)
        return
    with tarfile.open(archive, "r:gz") as t:
        for m in t.getmembers():
            if not (root / m.name).resolve().is_relative_to(root) or m.islnk() or (m.issym() and not (root / m.name).parent.joinpath(m.linkname).resolve().is_relative_to(root)):
                raise UpdateError("archive holds a path outside its folder")
            if m.isdev():
                raise UpdateError("archive holds a device file")
        if hasattr(tarfile, "data_filter"):
            t.extractall(dest, filter="data")
        else:  # pragma: no cover - Python before 3.12
            t.extractall(dest)


def apply_folder(archive: Path, inst: Path, expected: str, run: Runner = subprocess.run, exe_name: str = "nebula-node") -> str:
    """Linux and macOS: unpack next to the program, check the new one runs, then swap folders by rename (the old one is kept as
    <folder>.rollback until the next update)."""
    staging = inst.with_name(inst.name + ".new")
    backup = inst.with_name(inst.name + ".rollback")
    shutil.rmtree(staging, ignore_errors=True)
    _safe_extract(archive, staging)
    inner = staging / inst.name if (staging / inst.name / exe_name).exists() else staging / "nebula-node"
    if not (inner / exe_name).exists():
        shutil.rmtree(staging, ignore_errors=True)
        raise UpdateError("the archive has no nebula-node program in it: not installed")
    proc = run([str(inner / exe_name), "--version"], capture_output=True, text=True, check=False, timeout=60)
    if proc.returncode != 0 or proc.stdout.strip() != f"nebula-install {expected}":
        shutil.rmtree(staging, ignore_errors=True)
        raise UpdateError(f"the new program did not start cleanly (reported '{proc.stdout.strip()}'): not installed")
    shutil.rmtree(backup, ignore_errors=True)
    os.replace(inst, backup)
    try:
        os.replace(inner, inst)
    except OSError as exc:
        os.replace(backup, inst)
        raise UpdateError(f"could not move the new program into place ({exc.__class__.__name__}); the old one is back") from None
    shutil.rmtree(staging, ignore_errors=True)
    return f"updated to {expected} (the previous version is kept in {backup})"


def rollback_folder(inst: Path) -> str:
    backup = inst.with_name(inst.name + ".rollback")
    if not backup.is_dir():
        raise UpdateError("no previous version is kept here")
    failed = inst.with_name(inst.name + ".failed")
    shutil.rmtree(failed, ignore_errors=True)
    os.replace(inst, failed)
    os.replace(backup, inst)
    return f"went back to the previous version (the one it replaced is in {failed})"


def apply(rel: Release, state_dir: Path, fetch: Fetch = default_fetch, run: Runner = subprocess.run, popen: Runner = subprocess.Popen,
          inst: Path | None = None) -> str:
    inst = inst or install_dir()
    if inst is None:
        raise UpdateError("this is a source checkout, not the packaged program: update it with git")
    work = updates_dir(state_dir) / rel.version_text
    shutil.rmtree(work, ignore_errors=True)
    if platformx.is_windows():
        installer, sums = pick_assets(rel, "windows")
        setup_exe = download(installer, sums, work, state_dir, fetch)
        note = check_signature(setup_exe, inst / "nebula-node.exe", run)
        result = apply_windows(setup_exe, inst, rel.version_text, updates_dir(state_dir), popen)
        return f"installing {rel.version_text} ({note}); the result goes to {result}"
    installer, sums = pick_assets(rel)
    archive = download(installer, sums, work, state_dir, fetch)
    msg = apply_folder(archive, inst, rel.version_text, run)
    shutil.rmtree(work, ignore_errors=True)
    return msg


# ---- scheduled checks ----------------------------------------------------------------------------------------------------------

def auto(state_dir: Path, fetch: Fetch = default_fetch, apply_fn: Callable[[Release, Path], str] | None = None,
         pending_dir: Path | None = None, log: Callable[[str], None] = print) -> int:
    """What the daily task runs. off: nothing. silent: install. prompt: leave a notice for the person and install nothing."""
    s = load_settings(state_dir)
    if s.mode == "off":
        log("automatic update checks are off on this machine")
        return 0
    try:
        rel = check(s, state_dir, fetch)
    except (UpdateError, ValueError) as exc:
        log(f"update check failed: {exc}")
        return 1
    if rel is None:
        write_pending(None, pending_dir)
        log(f"up to date ({__version__})")
        return 0
    if s.mode == "silent":
        try:
            log((apply_fn or apply)(rel, state_dir))
        except UpdateError as exc:
            log(f"update to {rel.version_text} not installed: {exc}")
            return 1
        write_pending(None, pending_dir)
        return 0
    write_pending(rel, pending_dir)
    log(f"update {rel.version_text} is ready; it installs when the person on this machine says yes (`nebula-node update apply`)")
    return 0


def notifier_xml(command: list[str]) -> str:
    """Task for signed-in users: at logon and once a day, the windowed notifier asks about a pending update (it changes nothing
    itself; saying yes starts the install with an administrator prompt)."""
    from xml.sax.saxutils import escape
    exe, args = command[0], subprocess.list2cmdline(command[1:])
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>Nebula Command node: asks before installing an update.</Description></RegistrationInfo>
  <Triggers>
    <LogonTrigger><Enabled>true</Enabled><Delay>PT2M</Delay></LogonTrigger>
    <CalendarTrigger><StartBoundary>2026-01-01T12:00:00</StartBoundary><Enabled>true</Enabled><ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay></CalendarTrigger>
  </Triggers>
  <Principals><Principal id="Author"><GroupId>S-1-5-32-545</GroupId><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <ExecutionTimeLimit>PT1H</ExecutionTimeLimit>
  </Settings>
  <Actions Context="Author"><Exec><Command>{escape(exe)}</Command><Arguments>{escape(args)}</Arguments></Exec></Actions>
</Task>
"""


def checker_xml(command: list[str]) -> str:
    """Task as SYSTEM: 10 minutes after boot and daily, `update auto`."""
    from xml.sax.saxutils import escape
    exe, args = command[0], subprocess.list2cmdline(command[1:])
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>Nebula Command node: checks for updates (asks first unless the owner chose silent updates).</Description></RegistrationInfo>
  <Triggers>
    <BootTrigger><Enabled>true</Enabled><Delay>PT10M</Delay></BootTrigger>
    <CalendarTrigger><StartBoundary>2026-01-01T03:30:00</StartBoundary><Enabled>true</Enabled><RandomDelay>PT2H</RandomDelay><ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay></CalendarTrigger>
  </Triggers>
  <Principals><Principal id="Author"><UserId>S-1-5-18</UserId><RunLevel>HighestAvailable</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>true</RunOnlyIfNetworkAvailable>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <ExecutionTimeLimit>PT1H</ExecutionTimeLimit>
  </Settings>
  <Actions Context="Author"><Exec><Command>{escape(exe)}</Command><Arguments>{escape(args)}</Arguments></Exec></Actions>
</Task>
"""


CHECK_TASK = "\\Nebula\\UpdateCheck"
NOTIFY_TASK = "\\Nebula\\UpdateNotify"
LINUX_TIMER = Path("/etc/systemd/system/nebula-node-update.timer")


def linux_units(self_cmd: tuple[str, ...], state_dir: Path) -> tuple[str, str]:
    exec_start = subprocess.list2cmdline([*self_cmd, "--state-dir", str(state_dir), "update", "auto"])
    service = f"""[Unit]
Description=Nebula Command node update check (asks first unless the owner chose silent updates)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart={exec_start}
"""
    timer = """[Unit]
Description=Daily Nebula Command node update check

[Timer]
OnBootSec=10min
OnCalendar=daily
RandomizedDelaySec=2h
Persistent=true

[Install]
WantedBy=timers.target
"""
    return service, timer

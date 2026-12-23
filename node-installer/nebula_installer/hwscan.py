"""Hardware and software scan for a contributor node (Windows, Linux, macOS). Read-only: it runs a few query programs and changes nothing.

Every program call goes through `run` so tests can feed recorded output; every parser is a pure function. A missing program or an
unparseable answer leaves that part of the report empty instead of failing the scan."""
from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable

Runner = Callable[..., subprocess.CompletedProcess]

SOFTWARE = {  # program on PATH -> argv that prints its version
    "ollama": ["ollama", "--version"],
    "tailscale": ["tailscale", "version"],
    "git": ["git", "--version"],
    "docker": ["docker", "--version"],
    "node": ["node", "--version"],
    "winget": ["winget", "--version"],
    "nvidia-smi": ["nvidia-smi", "--version"],
}


def _call(run: Runner, argv: list[str], timeout: int = 20) -> str:
    try:
        proc = run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return proc.stdout if proc.returncode == 0 else ""


def _powershell(run: Runner, script: str) -> Any:
    out = _call(run, ["powershell", "-NoProfile", "-NonInteractive", "-Command", script + " | ConvertTo-Json -Depth 3 -Compress"], timeout=40)
    try:
        return json.loads(out) if out.strip() else None
    except ValueError:
        return None


def _as_list(value: Any) -> list:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


# ---- parsers (pure) ---------------------------------------------------------------------------------------------------------------

def parse_nvidia_smi(text: str) -> list[dict[str, Any]]:
    """Output of nvidia-smi --query-gpu=index,name,memory.total,memory.used,driver_version,compute_cap,utilization.gpu
    --format=csv,noheader,nounits."""
    gpus = []
    for line in text.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 4 or not (parts[2].isdigit() and parts[3].isdigit()):
            continue
        gpu = {"vendor": "nvidia", "index": int(parts[0]) if parts[0].isdigit() else len(gpus), "name": parts[1],
               "vram_total_mb": int(parts[2]), "vram_used_mb": int(parts[3]), "vram_exact": True}
        if len(parts) > 4 and parts[4]:
            gpu["driver"] = parts[4]
        if len(parts) > 5 and re.match(r"^\d+\.\d+$", parts[5]):
            gpu["compute_capability"] = parts[5]
        if len(parts) > 6 and parts[6].isdigit():
            gpu["utilization_pct"] = int(parts[6])
        gpus.append(gpu)
    return gpus


def _vendor(name: str) -> str:
    low = name.lower()
    if "nvidia" in low or "geforce" in low or "quadro" in low or "rtx" in low:
        return "nvidia"
    if "amd" in low or "radeon" in low or "ati " in low:
        return "amd"
    if "intel" in low or "arc" in low:
        return "intel"
    if "apple" in low:
        return "apple"
    return "other"


# Display adapters that are not a GPU anyone can compute on (VMs, remote desktop, screen-sharing drivers).
VIRTUAL_ADAPTERS = ("basic display", "remote display", "hyper-v video", "vmware svga", "virtualbox graphics",
                    "parsec virtual display", "virtual display")


def parse_win_video_controllers(items: Any) -> list[dict[str, Any]]:
    """Win32_VideoController objects. AdapterRAM is a 32-bit field and caps at 4 GB, so it is marked inexact."""
    gpus = []
    for i, item in enumerate(_as_list(items)):
        if not isinstance(item, dict) or not item.get("Name"):
            continue
        name = str(item["Name"])
        if any(v in name.lower() for v in VIRTUAL_ADAPTERS):
            continue
        ram = item.get("AdapterRAM") or 0
        gpus.append({"vendor": _vendor(name), "index": i, "name": name, "vram_total_mb": int(ram) // (1024 * 1024) if isinstance(ram, int) else 0,
                     "vram_exact": False, "driver": str(item.get("DriverVersion") or "")})
    return gpus


def parse_lspci_vga(text: str) -> list[dict[str, Any]]:
    gpus = []
    for line in text.splitlines():
        if re.search(r"VGA compatible controller|3D controller|Display controller", line):
            name = line.split(": ", 1)[-1].strip()
            gpus.append({"vendor": _vendor(name), "index": len(gpus), "name": name, "vram_total_mb": 0, "vram_exact": False})
    return gpus


def merge_gpus(exact: list[dict[str, Any]], listed: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """nvidia-smi is authoritative for NVIDIA cards; keep the other vendors' cards from the OS listing."""
    if not exact:
        return listed
    others = [g for g in listed if g["vendor"] != "nvidia"]
    return exact + [{**g, "index": len(exact) + i} for i, g in enumerate(others)]


def parse_meminfo(text: str) -> int:
    for line in text.splitlines():
        if line.startswith("MemTotal:"):
            try:
                return int(line.split()[1]) // 1024
            except (IndexError, ValueError):
                return 0
    return 0


def parse_version(text: str) -> str:
    m = re.search(r"(\d+\.\d+(?:\.\d+)?)", text or "")
    return m.group(1) if m else ""


def parse_tailscale_ip(text: str) -> str:
    for line in (text or "").splitlines():
        line = line.strip()
        if re.match(r"^100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}$", line):
            return line
    return ""


# ---- collectors -------------------------------------------------------------------------------------------------------------------

def _gpus(run: Runner, which: Callable[[str], str | None], osname: str) -> list[dict[str, Any]]:
    exact = []
    if which("nvidia-smi"):
        exact = parse_nvidia_smi(_call(run, ["nvidia-smi", "--query-gpu=index,name,memory.total,memory.used,driver_version,compute_cap,utilization.gpu",
                                             "--format=csv,noheader,nounits"]))
    listed: list[dict[str, Any]] = []
    if osname == "windows":
        listed = parse_win_video_controllers(_powershell(run, "Get-CimInstance Win32_VideoController | Select-Object Name,AdapterRAM,DriverVersion"))
    elif osname == "linux" and which("lspci"):
        listed = parse_lspci_vga(_call(run, ["lspci"]))
    elif osname == "darwin":
        data = _call(run, ["system_profiler", "-json", "SPDisplaysDataType"])
        try:
            for i, d in enumerate(json.loads(data).get("SPDisplaysDataType", [])) if data else []:
                listed.append({"vendor": _vendor(d.get("sppci_model", "")), "index": i, "name": d.get("sppci_model", ""), "vram_total_mb": 0, "vram_exact": False})
        except (ValueError, AttributeError):
            pass
    return merge_gpus(exact, listed)


def _memory_mb(run: Runner, osname: str) -> int:
    if osname == "linux":
        try:
            return parse_meminfo(Path("/proc/meminfo").read_text(encoding="utf-8"))
        except OSError:
            return 0
    if osname == "windows":
        data = _powershell(run, "Get-CimInstance Win32_ComputerSystem | Select-Object TotalPhysicalMemory")
        if isinstance(data, dict) and isinstance(data.get("TotalPhysicalMemory"), int):
            return data["TotalPhysicalMemory"] // (1024 * 1024)
        return 0
    out = _call(run, ["sysctl", "-n", "hw.memsize"])
    return int(out.strip()) // (1024 * 1024) if out.strip().isdigit() else 0


def memory_mb(run: Runner = subprocess.run, osname: str | None = None) -> int:
    """Total physical memory in MB, or 0 when it cannot be read."""
    return _memory_mb(run, osname or platform.system().lower())


# python3 first (Linux/macOS), then python, then the Windows launcher. A command that cannot print its version is not
# counted: on Windows, python.exe on PATH is often the Microsoft Store placeholder, which only prints "Python was not found".
PYTHON_CANDIDATES = (["python3", "--version"], ["python", "--version"], ["py", "-3", "--version"])


def _python_version(run: Runner, which: Callable[[str], str | None]) -> str:
    for argv in PYTHON_CANDIDATES:
        if which(argv[0]):
            version = parse_version(_call(run, argv))
            if version:
                return version
    return ""


def _cpu(run: Runner, osname: str) -> dict[str, Any]:
    name = platform.processor() or ""
    if osname == "windows":
        data = _powershell(run, "Get-CimInstance Win32_Processor | Select-Object Name,NumberOfCores,NumberOfLogicalProcessors")
        first = _as_list(data)[0] if _as_list(data) else {}
        if isinstance(first, dict) and first.get("Name"):
            name = str(first["Name"]).strip()
        cores = sum(int(d.get("NumberOfCores") or 0) for d in _as_list(data) if isinstance(d, dict))
        return {"name": name, "physical_cores": cores or None, "logical_cores": os.cpu_count() or 0}
    if osname == "linux":
        try:
            for line in Path("/proc/cpuinfo").read_text(encoding="utf-8").splitlines():
                if line.startswith("model name"):
                    name = line.split(":", 1)[1].strip()
                    break
        except OSError:
            pass
    return {"name": name, "physical_cores": None, "logical_cores": os.cpu_count() or 0}


def _windows_build(run: Runner) -> dict[str, Any]:
    data = _powershell(run, "Get-CimInstance Win32_OperatingSystem | Select-Object Caption,BuildNumber,Version")
    if isinstance(data, dict):
        return {"caption": str(data.get("Caption") or ""), "build": int(data["BuildNumber"]) if str(data.get("BuildNumber", "")).isdigit() else 0}
    return {}


def scan(run: Runner = subprocess.run, which: Callable[[str], str | None] = shutil.which, disk_path: Path | None = None,
         osname: str | None = None) -> dict[str, Any]:
    """The full report. Same shape on every OS; values that could not be read are 0, '' or empty lists."""
    osname = osname or platform.system().lower()
    report: dict[str, Any] = {
        "schema": 1,
        "os": {"system": osname, "release": platform.release(), "version": platform.version(), "machine": platform.machine(),
               "hostname": platform.node()},
        "cpu": _cpu(run, osname),
        "ram_mb": _memory_mb(run, osname),
        "gpus": _gpus(run, which, osname),
        "software": {},
        "network": {"tailscale_ip": ""},
    }
    if osname == "windows":
        report["os"].update(_windows_build(run))
    path = disk_path or Path(os.environ.get("SystemDrive", "C:") + "\\" if osname == "windows" else "/")
    try:
        report["disk_free_mb"] = shutil.disk_usage(path).free // (1024 * 1024)
    except OSError:
        report["disk_free_mb"] = 0
    for prog, argv in SOFTWARE.items():
        if which(prog):
            report["software"][prog] = parse_version(_call(run, argv)) or "present"
    python = _python_version(run, which)
    if python:
        report["software"]["python"] = python
    if "tailscale" in report["software"]:
        report["network"]["tailscale_ip"] = parse_tailscale_ip(_call(run, ["tailscale", "ip", "-4"]))
    return report


def best_gpu(report: dict[str, Any]) -> dict[str, Any] | None:
    gpus = sorted(report.get("gpus") or [], key=lambda g: (g.get("vendor") == "nvidia", g.get("vram_total_mb", 0)), reverse=True)
    return gpus[0] if gpus else None


def summary_lines(report: dict[str, Any]) -> list[str]:
    os_ = report.get("os", {})
    lines = [f"System: {os_.get('caption') or os_.get('system', '?').title()} (build {os_.get('build') or os_.get('release', '?')}), {os_.get('machine', '')}",
             f"CPU: {report['cpu'].get('name') or 'unknown'}, {report['cpu'].get('logical_cores', 0)} threads",
             f"Memory: {report.get('ram_mb', 0) // 1024} GB, free disk: {report.get('disk_free_mb', 0) // 1024} GB"]
    for g in report.get("gpus") or []:
        vram = f"{g['vram_total_mb'] // 1024} GB" if g.get("vram_total_mb") else "VRAM unknown"
        lines.append(f"GPU {g['index']}: {g['name']} ({vram}{'' if g.get('vram_exact') else ', approximate'})")
    if not report.get("gpus"):
        lines.append("GPU: none found")
    sw = report.get("software") or {}
    lines.append("Installed: " + (", ".join(f"{k} {v}" for k, v in sorted(sw.items())) or "none of the tools we look for"))
    if report.get("network", {}).get("tailscale_ip"):
        lines.append(f"Tailnet address: {report['network']['tailscale_ip']}")
    return lines

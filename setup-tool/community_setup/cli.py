"""nebula-community-setup: check this computer, install Ollama (Windows), download models that fit, and prepare the Community
Edition settings file. Run with no arguments for a guided setup.

Exit codes: 0 done, 1 a step failed, 2 bad arguments, 3 an answer was needed but --yes was not given (nothing was changed)."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Callable

from . import __version__, hwscan, models, runtime

MODELS_FILE = "models.json"


def _data_dir() -> Path:
    base = getattr(sys, "_MEIPASS", None)  # set when running as a packaged executable
    return Path(base) / "community_setup" if base else Path(__file__).resolve().parent


def _vram(report: dict) -> int:
    gpu = hwscan.best_gpu(report)
    return int(gpu.get("vram_total_mb") or 0) if gpu else 0


def _recommended(report: dict) -> list[models.Model]:
    return models.select(models.load_models(_data_dir() / MODELS_FILE), _vram(report))


def cmd_scan(args: argparse.Namespace) -> int:
    report = hwscan.scan()
    print(json.dumps(report, indent=2) if args.json else "\n".join(hwscan.summary_lines(report)))
    return 0


def cmd_recommend(args: argparse.Namespace) -> int:
    report = hwscan.scan()
    for item in models.plan(_recommended(report), models.installed_tags()):
        print(f"{item['action']:8} {item['tag']}" + (f"  ({item['reason']})" if item.get("reason") else ""))
    return 0


def cmd_install_ollama(args: argparse.Namespace) -> int:
    import platform
    try:
        print(runtime.install_ollama(args.accept_package_agreements, platform.system().lower()))
    except runtime.StepFailed as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


def cmd_pull(args: argparse.Namespace) -> int:
    todo = [p for p in models.plan(_recommended(hwscan.scan()), models.installed_tags()) if p["action"] == "pull"]
    if not todo:
        print("Nothing to download (or Ollama did not answer; start it and try again).")
        return 0
    if not args.yes:
        print("Would download: " + ", ".join(p["tag"] for p in todo) + ". Add --yes to download them.")
        return 3
    try:
        for p in todo:
            print(f"Downloading {p['tag']} ...", flush=True)
            runtime.pull(p["tag"])
    except runtime.StepFailed as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


def cmd_env(args: argparse.Namespace) -> int:
    try:
        print(runtime.write_community_env(Path(args.dir)))
    except runtime.StepFailed as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


def _ask(question: str, ask: Callable[[str], str]) -> bool:
    try:
        return ask(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def wizard(ask: Callable[[str], str] = input) -> int:
    import platform
    osname = platform.system().lower()
    print(f"Nebula Command Community setup {__version__}\n")
    report = hwscan.scan()
    print("\n".join(hwscan.summary_lines(report)) + "\n")
    try:
        if not runtime.ollama_exe():
            if osname == "windows" and _ask("Ollama is not installed. Install it with winget and accept Ollama's terms?", ask):
                print(runtime.install_ollama(True, osname))
            elif osname != "windows":
                print(runtime.install_ollama(False, osname))
        todo = [p for p in models.plan(_recommended(report), models.installed_tags()) if p["action"] == "pull"]
        if todo and _ask("Download " + ", ".join(p["tag"] for p in todo) + "?", ask):
            for p in todo:
                print(f"Downloading {p['tag']} ...", flush=True)
                runtime.pull(p["tag"])
    except runtime.StepFailed as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print("\nDone. Next: get the Community Edition and run `nebula-community-setup env --dir <its folder>`, then `docker compose up`.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="nebula-community-setup", description=__doc__.split("\n\n")[0])
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="command")
    s = sub.add_parser("scan", help="show this computer's CPU, memory, GPUs and tools (read-only)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_scan)
    sub.add_parser("recommend", help="list the models that fit and whether they are downloaded").set_defaults(func=cmd_recommend)
    s = sub.add_parser("install-ollama", help="install Ollama with winget (Windows); elsewhere, say where to get it")
    s.add_argument("--accept-package-agreements", action="store_true", help="agree to Ollama's terms so it can be installed")
    s.set_defaults(func=cmd_install_ollama)
    s = sub.add_parser("pull", help="download the recommended models that are missing (adds only)")
    s.add_argument("--yes", action="store_true")
    s.set_defaults(func=cmd_pull)
    s = sub.add_parser("env", help="create .env in a Community Edition folder with a fresh database password")
    s.add_argument("--dir", required=True)
    s.set_defaults(func=cmd_env)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not getattr(args, "func", None):
        return wizard()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())

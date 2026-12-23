"""Runs a component's steps. No shell is ever used: `run` steps are argv lists. Dry-run reports what would happen and touches nothing."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .manifest import Component
from .secretsgen import ensure_env, write_private_file

_VAR = re.compile(r"\{\{\s*([a-z_][a-z0-9_.]*)\s*\}\}")


class StepError(RuntimeError):
    pass


@dataclass
class Context:
    vars: dict[str, str]
    dry_run: bool = True
    log: list[str] = field(default_factory=list)
    timeout: int = 900
    self_cmd: tuple[str, ...] = ()  # how to run this installer again: replaces a leading "@nebula" in a run step's argv

    def render(self, text: str) -> str:
        def sub(m: re.Match[str]) -> str:
            if m.group(1) not in self.vars:
                raise StepError(f"unknown template variable '{m.group(1)}'")
            return self.vars[m.group(1)]
        return _VAR.sub(sub, text)


def run_steps(comp: Component, steps: tuple[dict[str, Any], ...], ctx: Context) -> dict[str, Any]:
    """Execute steps in order. Returns {'files': [...], 'env': {file: {key: fingerprint}}} for state."""
    result: dict[str, Any] = {"files": [], "env": {}}
    for binary in comp.requires:
        if shutil.which(binary) is None:
            raise StepError(f"{comp.id}: required program '{binary}' is not on PATH")
    for step in steps:
        kind = step["type"]
        if kind == "ensure_dir":
            path = Path(ctx.render(step["path"]))
            ctx.log.append(f"{comp.id}: ensure_dir {path}")
            if not ctx.dry_run:
                path.mkdir(parents=True, exist_ok=True)
                os.chmod(path, int(str(step.get("mode", "0755")), 8))
        elif kind == "write_file":
            path = Path(ctx.render(step["path"]))
            content = ctx.render(step["content"])
            mode = int(str(step.get("mode", "0644")), 8)
            ctx.log.append(f"{comp.id}: write_file {path} ({len(content)} bytes, mode {mode:o})")
            if not ctx.dry_run:
                if mode & 0o077 == 0:
                    write_private_file(path, content)
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(content, encoding="utf-8")
                    os.chmod(path, mode)
            result["files"].append(str(path))
        elif kind == "env_file":
            path = Path(ctx.render(step["path"]))
            fixed = {k: ctx.render(v) for k, v in step.get("fixed", {}).items()}
            ctx.log.append(f"{comp.id}: env_file {path} (generates {', '.join(step.get('generate', [])) or 'nothing'}; existing values kept)")
            if not ctx.dry_run:
                result["env"][str(path)] = ensure_env(path, list(step.get("generate", [])), fixed)
            result["files"].append(str(path))
        elif kind == "run":
            argv = [ctx.render(a) for a in step["argv"]]
            if argv[0] == "@nebula":
                if not ctx.self_cmd:
                    raise StepError(f"{comp.id}: step needs the installer's own command, which this context does not have")
                argv = list(ctx.self_cmd) + argv[1:]
            ctx.log.append(f"{comp.id}: run {' '.join(argv)}")
            if not ctx.dry_run:
                try:
                    proc = subprocess.run(argv, capture_output=True, text=True, timeout=int(step.get("timeout", ctx.timeout)), check=False)
                except (OSError, subprocess.TimeoutExpired) as exc:
                    raise StepError(f"{comp.id}: {argv[0]} failed to run ({exc.__class__.__name__})") from exc
                if proc.returncode != 0:
                    tail = (proc.stderr or proc.stdout).strip().splitlines()[-3:]
                    raise StepError(f"{comp.id}: '{argv[0]}' exited {proc.returncode}: {' | '.join(tail)}")
    return result

"""Component manifests: what a unit of the platform needs, declared as data so new projects need no installer code."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

STEP_TYPES = {"ensure_dir", "write_file", "env_file", "run"}
RISKS = {"low", "medium", "high"}
PLATFORMS = {"windows", "linux", "darwin"}
_ID = re.compile(r"^[a-z][a-z0-9-]{1,40}$")


class ManifestError(ValueError):
    pass


@dataclass(frozen=True)
class Component:
    id: str
    version: str
    description: str = ""
    depends_on: tuple[str, ...] = ()
    roles: tuple[str, ...] = ()
    ports: tuple[int, ...] = ()
    risk: str = "low"  # risk of a plain install; updates are at least medium, removal is always high
    requires: tuple[str, ...] = ()  # binaries that must exist on PATH
    steps: tuple[dict[str, Any], ...] = ()
    uninstall: tuple[dict[str, Any], ...] = ()
    health: dict[str, Any] = field(default_factory=dict)
    platforms: tuple[str, ...] = ()  # empty = any operating system
    raw: dict[str, Any] = field(default_factory=dict, compare=False)

    @property
    def digest(self) -> str:
        """Changes whenever the manifest's effect changes, so an edit to a step is an update even if the version string was not bumped."""
        body = {k: self.raw.get(k) for k in ("version", "ports", "requires", "steps", "uninstall", "health", "depends_on")}
        return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]


def parse_component(data: dict[str, Any], source: str = "<manifest>") -> Component:
    def need(key: str) -> Any:
        if key not in data:
            raise ManifestError(f"{source}: missing '{key}'")
        return data[key]

    cid = need("id")
    if not isinstance(cid, str) or not _ID.match(cid):
        raise ManifestError(f"{source}: id must be lowercase letters, digits and dashes")
    risk = data.get("risk", "low")
    if risk not in RISKS:
        raise ManifestError(f"{source}: risk must be one of {sorted(RISKS)}")
    for key in ("steps", "uninstall"):
        for step in data.get(key, []):
            if step.get("type") not in STEP_TYPES:
                raise ManifestError(f"{source}: {key} step type must be one of {sorted(STEP_TYPES)}")
            if step["type"] == "run" and not (isinstance(step.get("argv"), list) and step["argv"] and all(isinstance(a, str) for a in step["argv"])):
                raise ManifestError(f"{source}: 'run' needs argv as a non-empty list of strings (no shell strings)")
    platforms = tuple(data.get("platforms", []))
    if any(p not in PLATFORMS for p in platforms):
        raise ManifestError(f"{source}: platforms must be from {sorted(PLATFORMS)}")
    ports = tuple(int(p) for p in data.get("ports", []))
    if any(not 1 <= p <= 65535 for p in ports):
        raise ManifestError(f"{source}: port out of range")
    return Component(
        id=cid, version=str(need("version")), description=data.get("description", ""),
        depends_on=tuple(data.get("depends_on", [])), roles=tuple(data.get("roles", [])), ports=ports, risk=risk,
        requires=tuple(data.get("requires", [])), steps=tuple(data.get("steps", [])), uninstall=tuple(data.get("uninstall", [])),
        health=dict(data.get("health", {})), platforms=platforms, raw=data,
    )


def load_components(directory: Path) -> dict[str, Component]:
    found: dict[str, Component] = {}
    for path in sorted(Path(directory).glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ManifestError(f"{path.name}: invalid JSON ({exc})") from exc
        comp = parse_component(data, path.name)
        if comp.id in found:
            raise ManifestError(f"{path.name}: duplicate component id '{comp.id}'")
        found[comp.id] = comp
    for comp in found.values():
        for dep in comp.depends_on:
            if dep not in found:
                raise ManifestError(f"{comp.id}: depends on unknown component '{dep}'")
    order(found, list(found))  # raises on a cycle
    return found


def order(components: dict[str, Component], wanted: list[str]) -> list[str]:
    """Dependency order (dependencies first) for `wanted` plus everything it needs."""
    result: list[str] = []
    state: dict[str, int] = {}

    def visit(cid: str, trail: tuple[str, ...]) -> None:
        if cid not in components:
            raise ManifestError(f"unknown component '{cid}'")
        if state.get(cid) == 2:
            return
        if state.get(cid) == 1:
            raise ManifestError("dependency cycle: " + " -> ".join(trail + (cid,)))
        state[cid] = 1
        for dep in components[cid].depends_on:
            visit(dep, trail + (cid,))
        state[cid] = 2
        result.append(cid)

    for cid in wanted:
        visit(cid, ())
    return result


def supports(comp: Component, system: str) -> bool:
    return not comp.platforms or system in comp.platforms

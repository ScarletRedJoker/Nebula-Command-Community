"""Contributor-node features: what the person can choose to install, checked against the hardware scan.

A feature maps to installer components per operating system. Evaluation never installs anything; it says for each feature whether it
can be chosen here, why not, whether it is ticked by default, and what is already present."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .hwscan import best_gpu

CATEGORIES = ("required", "connection", "compute", "tasks", "extras")


class FeatureError(ValueError):
    pass


@dataclass(frozen=True)
class Feature:
    id: str
    title: str
    category: str
    description: str
    impact: str = ""
    components: dict[str, tuple[str, ...]] = field(default_factory=dict)
    needs: tuple[str, ...] = ()
    requires: dict[str, Any] = field(default_factory=dict)
    default: bool = False
    available: bool = True
    unavailable_reason: str = ""
    accepts_terms: str = ""
    provides_program: str = ""
    action: str = ""


@dataclass
class Choice:
    """One feature as evaluated on this machine."""
    feature: Feature
    can_install: bool
    reason: str = ""  # why it cannot be chosen, or a note (e.g. already present)
    default: bool = False
    already_present: bool = False
    components: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        f = self.feature
        return {"id": f.id, "title": f.title, "category": f.category, "description": f.description, "impact": f.impact,
                "can_install": self.can_install, "reason": self.reason, "default": self.default, "already_present": self.already_present,
                "components": list(self.components), "accepts_terms": f.accepts_terms, "needs": list(f.needs)}


def load_features(path: Path) -> dict[str, Feature]:
    data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    out: dict[str, Feature] = {}
    for raw in data["features"]:
        if raw.get("category") not in CATEGORIES:
            raise FeatureError(f"{raw.get('id')}: category must be one of {CATEGORIES}")
        feat = Feature(id=raw["id"], title=raw["title"], category=raw["category"], description=raw["description"], impact=raw.get("impact", ""),
                       components={k: tuple(v) for k, v in raw.get("components", {}).items()}, needs=tuple(raw.get("needs_features", [])),
                       requires=dict(raw.get("requires", {})), default=bool(raw.get("default", False)), available=raw.get("available", True),
                       unavailable_reason=raw.get("unavailable_reason", ""), accepts_terms=raw.get("accepts_terms", ""),
                       provides_program=raw.get("provides_program", ""), action=raw.get("action", ""))
        if feat.id in out:
            raise FeatureError(f"duplicate feature id {feat.id}")
        out[feat.id] = feat
    for feat in out.values():
        for need in feat.needs:
            if need not in out:
                raise FeatureError(f"{feat.id}: needs unknown feature {need}")
    return out


def _requirement_gap(req: dict[str, Any], report: dict[str, Any]) -> str:
    gpu = best_gpu(report)
    vram = int(gpu.get("vram_total_mb", 0)) if gpu else 0
    if "min_ram_mb" in req and report.get("ram_mb", 0) < req["min_ram_mb"]:
        return f"needs {req['min_ram_mb'] // 1000} GB of memory (this machine has {report.get('ram_mb', 0) // 1024} GB)"
    if "gpu_vendors" in req and (not gpu or gpu.get("vendor") not in req["gpu_vendors"]):
        return "needs an " + " or ".join(v.upper() if v == "amd" else v.title() for v in req["gpu_vendors"]) + " graphics card"
    if "min_vram_mb" in req and vram < req["min_vram_mb"]:
        if gpu and not gpu.get("vram_exact") and vram == 0:
            return ""  # memory unknown (Windows without nvidia-smi): let the person decide
        return f"needs a GPU with {req['min_vram_mb'] // 1000} GB of memory"
    if "min_disk_free_mb" in req and report.get("disk_free_mb", 0) < req["min_disk_free_mb"]:
        return f"needs {req['min_disk_free_mb'] // 1000} GB of free disk"
    return ""


def evaluate(features: dict[str, Feature], report: dict[str, Any], system: str | None = None) -> list[Choice]:
    """Choices in file order. A feature whose needed feature cannot be installed cannot be installed either."""
    system = system or report.get("os", {}).get("system", "")
    software = report.get("software") or {}
    choices: dict[str, Choice] = {}
    for feat in features.values():
        comps = feat.components.get(system, ())
        present = bool(feat.provides_program and feat.provides_program in software)
        if not feat.available:
            choices[feat.id] = Choice(feat, False, feat.unavailable_reason or "not available yet")
            continue
        if not comps and not feat.action:
            if present:
                choices[feat.id] = Choice(feat, False, f"{feat.provides_program} is already installed", default=True, already_present=True)
            else:
                choices[feat.id] = Choice(feat, False, f"not offered on {system or 'this system'} yet")
            continue
        gap = _requirement_gap(feat.requires, report)
        if gap:
            choices[feat.id] = Choice(feat, False, gap)
            continue
        note = f"{feat.provides_program} is already installed; setup only checks it" if present else ""
        choices[feat.id] = Choice(feat, True, note, default=feat.default, already_present=present, components=comps)
    for choice in choices.values():  # second pass: dependencies
        for need in choice.feature.needs:
            dep = choices[need]
            if choice.can_install and not dep.can_install and not dep.already_present:
                choice.can_install, choice.default = False, False
                choice.reason = f"needs '{dep.feature.title}', which can't be installed here: {dep.reason}"
    return [choices[f] for f in features]


# Features that talk to Nebula Command or another machine. Local-only setup (issue #470, slice 1) installs none of them.
NETWORK_FEATURES = ("join", "tailnet", "share", "link", "split-worker", "tasks")


def local_defaults(choices: list[Choice]) -> list[str]:
    """What suits this machine for local use only: the defaults without anything that joins, shares or connects out."""
    return [fid for fid in defaults(choices) if fid not in NETWORK_FEATURES]


def resolve(choices: list[Choice], selected: list[str], local_only: bool = False) -> tuple[list[str], list[str]]:
    """Expand a selection with the features it needs. Returns (feature ids in file order, errors).
    `join` is always included, unless `local_only`: then nothing that joins, shares or connects out is allowed."""
    by_id = {c.feature.id: c for c in choices}
    errors: list[str] = []
    wanted: set[str] = set()

    def add(fid: str, why: str) -> None:
        if fid in wanted:
            return
        choice = by_id.get(fid)
        if choice is None:
            errors.append(f"unknown feature '{fid}'")
            return
        if choice.already_present and not choice.can_install:
            return
        if not choice.can_install:
            errors.append(f"'{choice.feature.title}' can't be installed here{why}: {choice.reason}")
            return
        wanted.add(fid)
        for need in choice.feature.needs:
            add(need, f" (needed by '{choice.feature.title}')")

    if local_only:
        for fid in selected:
            if fid in NETWORK_FEATURES:
                errors.append(f"'{fid}' connects this PC to the network; leave out --local-only to use it")
        for fid in selected:
            if fid not in NETWORK_FEATURES:
                add(fid, "")
        for fid in sorted(wanted):
            if fid in NETWORK_FEATURES:  # pulled in as something else's need
                errors.append(f"'{fid}' connects this PC to the network and is needed by your choice; leave out --local-only to use it")
        return [c.feature.id for c in choices if c.feature.id in wanted], errors
    for fid in ["join", *selected]:
        add(fid, "")
    return [c.feature.id for c in choices if c.feature.id in wanted], errors


def components_for(choices: list[Choice], feature_ids: list[str]) -> list[str]:
    by_id = {c.feature.id: c for c in choices}
    out: list[str] = []
    for fid in feature_ids:
        for comp in by_id[fid].components:
            if comp not in out:
                out.append(comp)
    return out


def defaults(choices: list[Choice]) -> list[str]:
    return [c.feature.id for c in choices if c.can_install and c.default]

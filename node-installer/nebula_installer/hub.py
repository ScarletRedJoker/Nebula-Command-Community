"""The install hub: one catalog of models, voices, tools and services, shared with the dashboard's Hub page.

Every item points at an install path that already exists (its driver):
  ollama      -> `ollama pull` / `ollama rm` here, or the node's desired-state model list from the dashboard
  component   -> an installer component (planned, risk-gated, audited, removable like any other)
  piper-voice -> the dashboard's voice service only (not installable from this program)

Nothing here runs without `apply=True`. An install that fails part-way removes the components it added in that run (rollback), so the
machine is left as it was. Models are pulled from the Ollama library only, and the gateway aliases (gpt-5, gpt-4o-mini,
text-embedding-3-small) can never be pulled or removed through the hub."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import consent, models
from .engine import Held, apply as apply_actions
from .executor import Context
from .governance import Action, audit, risk_for
from .manifest import Component, ManifestError, order, supports
from .planner import plan as make_plan
from .state import State

KINDS = ("model", "voice", "tool", "service")
DRIVERS = ("ollama", "component", "piper-voice")
PLATFORMS = ("linux", "windows", "darwin")
REQUIREMENT_KEYS = ("min_vram_mb", "min_ram_mb", "min_disk_free_mb")
# Official sources only. A catalog item whose source points anywhere else fails validation.
SOURCE_HOSTS = ("ollama.com", "huggingface.co", "pypi.org", "github.com")
PROTECTED_MODELS = ("gpt-5", "gpt-4o-mini", "text-embedding-3-small")
_ID = re.compile(r"^[a-z0-9][a-z0-9.-]{1,48}$")
_OLLAMA_TAG = re.compile(r"^[a-z0-9][a-z0-9._-]*(/[a-z0-9][a-z0-9._-]*)?(:[A-Za-z0-9._-]+)?$")
_VOICE = re.compile(r"^[a-z]{2}_[A-Z]{2}-[a-z0-9_]+-(x_low|low|medium|high)$")
_SECRETISH = re.compile(r"(secret|token|password|passwd|api[_-]?key|credential)", re.I)
Runner = Callable[..., subprocess.CompletedProcess]


class CatalogError(ValueError):
    pass


@dataclass(frozen=True)
class Item:
    id: str
    kind: str
    title: str
    description: str
    driver: str
    ref: str
    platforms: tuple[str, ...] = ()
    requires: dict[str, int] = field(default_factory=dict)
    download_mb: int = 0
    source: dict[str, str] = field(default_factory=dict)
    license: str = ""
    local: bool = True
    tags: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "kind": self.kind, "title": self.title, "description": self.description, "driver": self.driver, "ref": self.ref,
                "platforms": list(self.platforms), "requires": dict(self.requires), "download_mb": self.download_mb, "source": dict(self.source),
                "license": self.license, "local": self.local, "tags": list(self.tags)}


def model_base(tag: str) -> str:
    return tag.split(":", 1)[0]


def is_protected_model(tag: str) -> bool:
    return model_base(tag) in PROTECTED_MODELS


def _walk_keys(value: Any) -> list[str]:
    if isinstance(value, dict):
        return [k for k in value] + [k2 for v in value.values() for k2 in _walk_keys(v)]
    if isinstance(value, list):
        return [k for v in value for k in _walk_keys(v)]
    return []


def parse_catalog(data: dict[str, Any], components: dict[str, Component] | None = None) -> list[Item]:
    """Validate and load. With `components`, every component item must name a real installer component."""
    if data.get("schema") != 1:
        raise CatalogError("catalog schema must be 1")
    bad_keys = [k for k in _walk_keys(data.get("items", [])) if _SECRETISH.search(k)]
    if bad_keys:
        raise CatalogError(f"the catalog holds no secrets; remove field(s) {', '.join(sorted(set(bad_keys)))}")
    out: list[Item] = []
    seen: set[str] = set()
    for raw in data.get("items", []):
        iid = raw.get("id", "")
        where = iid or "<item>"
        if not isinstance(iid, str) or not _ID.match(iid):
            raise CatalogError(f"{where}: id must be lowercase letters, digits, dots and dashes")
        if iid in seen:
            raise CatalogError(f"duplicate item id {iid}")
        seen.add(iid)
        for key in ("kind", "title", "description", "driver", "ref"):
            if not isinstance(raw.get(key), str) or not raw[key]:
                raise CatalogError(f"{where}: missing '{key}'")
        if raw["kind"] not in KINDS:
            raise CatalogError(f"{where}: kind must be one of {KINDS}")
        if raw["driver"] not in DRIVERS:
            raise CatalogError(f"{where}: driver must be one of {DRIVERS}")
        ref = raw["ref"]
        if raw["driver"] == "ollama":
            if not _OLLAMA_TAG.match(ref):
                raise CatalogError(f"{where}: '{ref}' is not an Ollama tag")
            if is_protected_model(ref):
                raise CatalogError(f"{where}: '{ref}' is a protected gateway alias and can't be in the hub")
        if raw["driver"] == "piper-voice" and not _VOICE.match(ref):
            raise CatalogError(f"{where}: '{ref}' is not a Piper voice id")
        if raw["driver"] == "component" and components is not None and ref not in components:
            raise CatalogError(f"{where}: unknown installer component '{ref}'")
        platforms = tuple(raw.get("platforms", []))
        if any(p not in PLATFORMS for p in platforms):
            raise CatalogError(f"{where}: platforms must be from {PLATFORMS}")
        if raw["driver"] == "component" and components is not None and ref in components:
            declared = components[ref].platforms
            if declared and platforms and not set(platforms) <= set(declared):
                raise CatalogError(f"{where}: platforms {platforms} go beyond component {ref}'s {declared}")
        req = raw.get("requires", {})
        if not isinstance(req, dict) or any(k not in REQUIREMENT_KEYS or not isinstance(v, int) or v < 0 for k, v in req.items()):
            raise CatalogError(f"{where}: requires may only hold {REQUIREMENT_KEYS} as whole numbers")
        source = raw.get("source", {})
        url = source.get("url", "") if isinstance(source, dict) else ""
        host = re.sub(r"^https://([^/:]+).*$", r"\1", url) if url.startswith("https://") else ""
        if not host or not any(host == h or host.endswith("." + h) for h in SOURCE_HOSTS):
            raise CatalogError(f"{where}: source.url must be https on an official host ({', '.join(SOURCE_HOSTS)})")
        local = bool(raw.get("local", raw["driver"] != "piper-voice"))
        if raw["driver"] == "piper-voice" and local:
            raise CatalogError(f"{where}: Piper voices install through the dashboard's voice service only (set local to false)")
        out.append(Item(id=iid, kind=raw["kind"], title=raw["title"], description=raw["description"], driver=raw["driver"], ref=ref,
                        platforms=platforms, requires=dict(req), download_mb=int(raw.get("download_mb", 0)), source=dict(source),
                        license=raw.get("license", ""), local=local, tags=tuple(raw.get("tags", []))))
    return out


def load_catalog(path: Path, components: dict[str, Component] | None = None) -> list[Item]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise CatalogError(f"{path}: {exc}") from exc
    return parse_catalog(data, components)


# ── hardware fit (same rules as the dashboard's hub; both are tested against hub/fit-cases.json) ──

def facts_from_report(report: dict[str, Any]) -> dict[str, Any]:
    """The few numbers the fit check needs, from a hardware scan or `doctor.profile()`. Unknown values are left out."""
    facts: dict[str, Any] = {}
    gpus = report.get("gpus") or []
    if gpus:
        known = [int(g.get("vram_total_mb", 0)) for g in gpus if g.get("vram_exact", True) and g.get("vram_total_mb")]
        if known:
            facts["vram_mb"] = max(known)
    else:
        facts["vram_mb"] = 0
    for key in ("ram_mb", "disk_free_mb"):
        if report.get(key):
            facts[key] = int(report[key])
    system = (report.get("os") or {}).get("system") if isinstance(report.get("os"), dict) else report.get("os")
    if system:
        facts["os"] = str(system).lower()
    return facts


def _gb(mb: int) -> int:
    return int(mb / 1024 + 0.5)  # half rounds up, as Math.round does in the dashboard


def fit(requires: dict[str, int], platforms: tuple[str, ...] | list[str], facts: dict[str, Any]) -> dict[str, Any]:
    """{'fits': bool, 'reason': str, 'unknown': [fact names]}. A value the machine couldn't report never blocks: the person decides."""
    unknown: list[str] = []
    if platforms:
        if "os" not in facts:
            unknown.append("os")
        elif facts["os"] not in platforms:
            return {"fits": False, "reason": "only for " + " and ".join(platforms), "unknown": []}
    checks = (("min_vram_mb", "vram_mb", lambda need, have: f"needs a GPU with {_gb(need)} GB of memory (this one has {_gb(have)} GB)"),
              ("min_ram_mb", "ram_mb", lambda need, have: f"needs {_gb(need)} GB of memory (this machine has {_gb(have)} GB)"),
              ("min_disk_free_mb", "disk_free_mb", lambda need, have: f"needs {_gb(need)} GB of free disk ({_gb(have)} GB free)"))
    for req_key, fact_key, message in checks:
        need = requires.get(req_key)
        if not need:
            continue
        if fact_key not in facts:
            unknown.append(fact_key)
            continue
        if facts[fact_key] < need:
            return {"fits": False, "reason": message(need, facts[fact_key]), "unknown": []}
    return {"fits": True, "reason": "", "unknown": unknown}


# ── status and plans on this machine ────────────────────────────────────────

def item_status(item: Item, state: State, components: dict[str, Component], have_tags: set[str] | None) -> str:
    """installed | not_installed | update_available | unknown | not_here"""
    if not item.local:
        return "not_here"
    if item.driver == "ollama":
        if have_tags is None:
            return "unknown"
        return "installed" if item.ref in have_tags or f"{item.ref}:latest" in have_tags else "not_installed"
    have = state.components.get(item.ref)
    if have is None:
        return "not_installed"
    comp = components.get(item.ref)
    if comp and (have.get("version") != comp.version or have.get("digest") != comp.digest):
        return "update_available"
    return "installed"


def listing(items: list[Item], facts: dict[str, Any], state: State, components: dict[str, Component], have_tags: set[str] | None) -> list[dict[str, Any]]:
    return [{**i.as_dict(), "fit": fit(i.requires, i.platforms, facts), "status": item_status(i, state, components, have_tags)} for i in items]


def _resolve(items: list[Item], ids: list[str]) -> list[Item]:
    by_id = {i.id: i for i in items}
    unknown = [x for x in ids if x not in by_id]
    if unknown:
        raise CatalogError(f"not in the hub catalog: {', '.join(unknown)}")
    return [by_id[x] for x in ids]


@dataclass
class HubResult:
    ok: bool
    lines: list[str] = field(default_factory=list)
    rolled_back: list[str] = field(default_factory=list)


def _ollama(run: Runner, argv: list[str], timeout: int = 7200) -> tuple[bool, str]:
    exe = shutil.which("ollama") or "ollama"
    try:
        proc = run([exe, *argv], capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"could not run ollama ({exc.__class__.__name__})"
    tail = " | ".join(((proc.stderr or "") + (proc.stdout or "")).strip().splitlines()[-1:])
    return proc.returncode == 0, tail


def run_hub(action: str, ids: list[str], items: list[Item], components: dict[str, Component], state: State, ctx: Context,
            facts: dict[str, Any], system: str, run: Runner = subprocess.run, force: bool = False) -> HubResult:
    """action: install | update | remove. Dry-run (ctx.dry_run) plans and prints only.

    install/update: refuses items that don't fit this machine unless `force` (an unknown fact never blocks). Components are planned
    with their dependencies and applied; if one fails, every component this run newly installed is removed again.
    remove: models with `ollama rm`, components through the installer's own removal (high risk, allowed here because the person asked
    for it by name). Anything other components still need is refused by the planner."""
    if action not in ("install", "update", "remove"):
        raise CatalogError(f"unknown hub action '{action}'")
    chosen = _resolve(items, ids)
    result = HubResult(ok=True)
    for item in chosen:
        if not item.local:
            raise CatalogError(f"{item.id}: installs from the dashboard (The Hub, Models & tools), not from this program")
    if action != "remove" and not force:
        for item in chosen:
            f = fit(item.requires, item.platforms, facts)
            if not f["fits"]:
                raise CatalogError(f"{item.id} doesn't fit this machine: {f['reason']} (add --force to install anyway)")

    comp_ids = [i.ref for i in chosen if i.driver == "component"]
    tags = [i.ref for i in chosen if i.driver == "ollama"]
    for t in tags:
        if is_protected_model(t):  # parse_catalog already refuses these; checked again because this is the destructive edge
            raise CatalogError(f"'{t}' is a protected gateway alias")

    if action == "remove":
        if comp_ids:
            actions = make_plan(components, state, [], comp_ids, system=system)
            result.lines += [f"  {a.kind:<7} {a.component:<22} {a.reason}" for a in actions]
            with state:
                try:
                    res = apply_actions(components, state, actions, ctx, allow_high=True)
                except Held as exc:  # not reached with allow_high; kept for safety
                    return HubResult(False, result.lines + [f"HELD: {exc}"])
            result.ok = all(r["ok"] for r in res)
            result.lines += [f"FAILED {r['component']}: {r['error']}" for r in res if not r["ok"]]
        for t in tags:
            result.lines.append(f"  remove  {t:<22} ollama rm")
            if not ctx.dry_run:
                ok, msg = _ollama(run, ["rm", t], timeout=120)
                audit(state.dir, "hub_model_remove", tag=t, ok=ok)
                if not ok:
                    result.ok = False
                    result.lines.append(f"FAILED {t}: {msg}")
        return _summarise(result, chosen, "removed", ctx.dry_run)

    newly: list[str] = []
    if comp_ids:
        actions = make_plan(components, state, comp_ids, [], system=system)
        if action == "update":
            # Run the chosen components' steps again even when nothing changed (e.g. yt-dlp's newest release).
            actions = [Action("update", a.component, "requested from the hub", risk_for("update", components[a.component].risk))
                       if a.kind == "noop" and a.component in comp_ids else a for a in actions]
        result.lines += [f"  {a.kind:<7} {a.component:<22} risk={a.risk:<6} {a.reason}" for a in actions]
        newly = [a.component for a in actions if a.kind == "install"]
        if not ctx.dry_run:
            allow = consent.load(state.dir)
            if allow is not None:
                consent.allow(state.dir, order(components, comp_ids))
        with state:
            try:
                res = apply_actions(components, state, actions, ctx, allow_high=False)
            except Held as exc:
                return HubResult(False, result.lines + [f"HELD: {exc}"])
            failed = [r for r in res if not r["ok"]]
            if failed and not ctx.dry_run:
                result.ok = False
                result.lines += [f"FAILED {r['component']}: {r['error']}" for r in failed]
                done = [r["component"] for r in res if r["ok"] and r["component"] in newly]
                if done:
                    undo = make_plan(components, state, [], list(reversed(done)), system=system)
                    undo_res = apply_actions(components, state, undo, ctx, allow_high=True)
                    result.rolled_back = [r["component"] for r in undo_res if r["ok"] and r["kind"] == "remove"]
                    audit(state.dir, "hub_rollback", components=result.rolled_back)
                    result.lines.append("rolled back: " + ", ".join(result.rolled_back))
                return result
    for t in tags:
        result.lines.append(f"  pull    {t:<22} ollama pull")
        if not ctx.dry_run:
            ok, msg = _ollama(run, ["pull", t])
            audit(state.dir, "hub_model_pull", tag=t, ok=ok)
            if not ok:
                result.ok = False
                result.lines.append(f"FAILED {t}: {msg}")
                return result
    if not ctx.dry_run and tags:
        allow = consent.load(state.dir)
        if allow is not None:
            consent.allow(state.dir, [], features=["models"])
    return _summarise(result, chosen, "updated" if action == "update" else "installed", ctx.dry_run)


def _summarise(result: HubResult, chosen: list[Item], verb: str, dry_run: bool) -> HubResult:
    """One closing line per item, so a run never ends on its plan line alone."""
    if dry_run:
        result.lines.append("nothing changed (dry run)")
    elif result.ok:
        result.lines += [f"done    {i.id}: {verb}" for i in chosen]
    return result


def desired_models_plan(desired_tags: list[str], have: set[str] | None) -> list[dict[str, Any]]:
    """For `sync`: the dashboard's desired model list minus what Ollama has. Protected aliases are dropped, never pulled."""
    wanted = [models.Model(tag=t, role="desired", min_vram_mb=0) for t in desired_tags if not is_protected_model(t)]
    return models.plan_models(wanted, have)


__all__ = ["CatalogError", "Item", "HubResult", "parse_catalog", "load_catalog", "facts_from_report", "fit", "item_status", "listing",
           "run_hub", "desired_models_plan", "supports", "ManifestError"]

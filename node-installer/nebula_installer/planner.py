"""Desired state minus installed state = a list of actions, in dependency order."""
from __future__ import annotations

from .governance import Action, risk_for
from .manifest import Component, ManifestError, order, supports
from .state import State


def plan(components: dict[str, Component], state: State, wanted: list[str], remove: list[str] | None = None,
         system: str | None = None) -> list[Action]:
    """With `system` set, a component (or dependency) declared for other operating systems is refused before anything runs."""
    remove = remove or []
    needed = order(components, wanted)
    if system:
        wrong = [cid for cid in needed if not supports(components[cid], system)]
        if wrong:
            raise ManifestError(f"not for {system}: {', '.join(wrong)} (declared for {', '.join(sorted({p for c in wrong for p in components[c].platforms}))})")
    clash = [r for r in remove if r in needed]
    if clash:
        raise ManifestError(f"cannot both install and remove: {', '.join(clash)}")
    seen_ports: dict[int, str] = {}
    for cid in needed:
        for port in components[cid].ports:
            if port in seen_ports:
                raise ManifestError(f"port {port} is claimed by both {seen_ports[port]} and {cid}")
            seen_ports[port] = cid
    actions: list[Action] = []
    for cid in needed:
        comp, have = components[cid], state.components.get(cid)
        if have is None:
            actions.append(Action("install", cid, f"not installed (wants {comp.version})", risk_for("install", comp.risk)))
        elif have.get("version") != comp.version or have.get("digest") != comp.digest:
            actions.append(Action("update", cid, f"installed {have.get('version')}/{have.get('digest')} -> {comp.version}/{comp.digest}", risk_for("update", comp.risk)))
        else:
            actions.append(Action("noop", cid, f"already at {comp.version}", "low"))
    installed_dependents = {c for c in state.components if c not in remove}
    global_order = order(components, list(components))
    for cid in sorted(remove, key=lambda c: -global_order.index(c) if c in global_order else 0):
        if cid not in components:
            raise ManifestError(f"unknown component '{cid}'")
        if cid not in state.components:
            actions.append(Action("noop", cid, "not installed", "low"))
            continue
        blockers = [o for o in installed_dependents if cid in components.get(o, Component(o, "0")).depends_on]
        if blockers:
            raise ManifestError(f"cannot remove {cid}: still needed by {', '.join(sorted(blockers))}")
        actions.append(Action("remove", cid, "requested", "high"))
    return actions

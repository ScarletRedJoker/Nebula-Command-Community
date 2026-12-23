"""What the owner of this machine agreed to install. The portal's desired state can only ask for components inside this list.

A machine without consent.json (the homelab's own nodes) behaves as before: the signed desired state decides. A contributor machine set
up with `nebula-install setup` always has one, so the network can't add software the person did not choose; anything else the portal
asks for is held and reported back as "not allowed by this machine's owner"."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .manifest import Component, order
from .secretsgen import write_private_file

FILE = "consent.json"


def path(state_dir: Path) -> Path:
    return Path(state_dir) / FILE


def load(state_dir: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path(state_dir).read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        # A damaged consent file must not widen what may be installed: treat it as "nothing allowed".
        return {"allowed_components": [], "features": [], "damaged": True}
    return data if isinstance(data, dict) else {"allowed_components": [], "features": [], "damaged": True}


def save(state_dir: Path, features: list[str], components: list[str], share: dict[str, Any], accepted_terms: list[str] | None = None,
         local_only: bool = False) -> None:
    """`local_only` records that the machine's owner chose local use only: no enrollment, sharing or link (issue #470)."""
    body = {"features": features, "allowed_components": components, "share": share, "accepted_terms": sorted(accepted_terms or []),
            "mode": "local-only" if local_only else "network",
            "updated": datetime.now(timezone.utc).replace(microsecond=0).isoformat()}
    write_private_file(path(state_dir), json.dumps(body, indent=2, sort_keys=True) + "\n")


def filter_desired(components: dict[str, Component], wanted: list[str], consent: dict[str, Any] | None) -> tuple[list[str], list[str]]:
    """(allowed, held). A component is allowed only if it and everything it depends on is in the consent list."""
    if consent is None:
        return list(wanted), []
    allowed_set = set(consent.get("allowed_components") or [])
    allowed, held = [], []
    for cid in wanted:
        if cid not in components:
            allowed.append(cid)  # let the planner report the unknown id as before
            continue
        chain = order(components, [cid])
        (allowed if all(c in allowed_set for c in chain) else held).append(cid)
    return allowed, held


def allow(state_dir: Path, components: list[str], features: list[str] | None = None) -> None:
    """Add to what this machine's owner agreed to, keeping everything else. Called only for choices the person made at this machine
    (the install hub); the portal can never widen consent. Does nothing on a machine without consent.json or with a damaged one."""
    data = load(state_dir)
    if data is None or data.get("damaged"):
        return
    allowed = list(data.get("allowed_components") or [])
    feats = list(data.get("features") or [])
    changed = False
    for cid in components:
        if cid not in allowed:
            allowed.append(cid)
            changed = True
    for f in features or []:
        if f not in feats:
            feats.append(f)
            changed = True
    if not changed:
        return
    data.update({"allowed_components": allowed, "features": feats,
                 "updated": datetime.now(timezone.utc).replace(microsecond=0).isoformat()})
    write_private_file(path(state_dir), json.dumps(data, indent=2, sort_keys=True) + "\n")

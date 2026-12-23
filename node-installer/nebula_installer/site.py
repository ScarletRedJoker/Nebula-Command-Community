"""Addresses built into this copy of the installer, read from site.json next to the components folder.

A build without site.json has no built-in addresses: setup then asks for the dashboard and relay address, or takes them from
--portal / --relay, the config file or NEBULA_PORTAL / NEBULA_LINK_RELAY. Nothing here is a secret."""
from __future__ import annotations

import json
from pathlib import Path

from . import platformx

KEYS = ("portal", "relay", "updates")  # updates: where this edition's releases are published (github:OWNER/REPO or a feed URL)


def data_root() -> Path:
    """Folder holding components/, features/, models/ and (optionally) site.json, in a checkout and in a packaged build."""
    if platformx.frozen():
        return platformx.bundle_root() / "deploy" / "installer"
    return Path(__file__).resolve().parent.parent


def load(root: Path | None = None) -> dict[str, str]:
    try:
        raw = json.loads(((root or data_root()) / "site.json").read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        raw = {}
    return {key: str(raw.get(key, "")).strip().rstrip("/") for key in KEYS}

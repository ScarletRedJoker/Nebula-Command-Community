"""Client side of the web-portal contract. The portal publishes a signed desired state per node; the node verifies it, plans, applies,
and reports back. The signing key is shared out of band and never travels in the payload.

  GET  {portal}/api/nodes/{node_id}/desired-state   (Authorization: Bearer <node token>)
       -> {"node_id": str, "revision": int, "issued_at": "YYYY-MM-DDTHH:MM:SSZ", "components": [id], "remove": [id], "models": [tag],
           "signature": hex}
       signature = lowercase hex HMAC-SHA256 keyed with the UTF-8 signing key, over the canonical JSON of the payload without
       "signature": json.dumps(sort_keys=True, separators=(",", ":"), ensure_ascii=True), integers only (no floats).
       node_id is signed so a document for one node cannot be replayed to another that shares a key.
  POST {portal}/api/nodes/{node_id}/report          (same auth) -> the apply result
  POST {portal}/api/nodes/enroll                     (no auth; a one-time code from "Add node" is the credential, or none: then it is a join request the owner approves)
       {"code", "node_id", "token", "signing_key", "installer_version", "hostname", "facts"} -> {"status": "pending", "fingerprints": {...}}
       The node stays pending (desired-state answers 403) until the owner approves it in the dashboard.
  POST {portal}/api/nodes/{node_id}/jobs/claim       (same auth) -> {"job": null} or {"job": {"node_id", "job_id", "kind", "params",
       "issued_at", "lease_expires_at", "signature"}}, signed like the desired state (see jobs.py)
  POST {portal}/api/nodes/{node_id}/jobs/{job_id}/result  (same auth) {"status": succeeded|failed|held, "exit_code", "result",
       "log_tail", "detail"}
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import calendar
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from . import __version__, site

MAX_AGE_SECONDS = 3600


class PortalError(RuntimeError):
    pass


def canonical(payload: dict[str, Any]) -> bytes:
    return json.dumps({k: v for k, v in payload.items() if k != "signature"}, sort_keys=True, separators=(",", ":")).encode()


def sign(payload: dict[str, Any], key: str) -> str:
    return hmac.new(key.encode(), canonical(payload), hashlib.sha256).hexdigest()


def _epoch(stamp: str) -> float:
    # The stamp is UTC. calendar.timegm reads the struct as UTC; time.mktime would read it as local time and be an hour off
    # whenever daylight saving applies, rejecting fresh documents as stale.
    return float(calendar.timegm(time.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")))


def verify(payload: dict[str, Any], key: str, last_revision: int, now: float | None = None, node_id: str | None = None) -> None:
    """Raises PortalError unless the payload is authentic, for this node (when node_id is given), fresh and newer than anything
    already applied."""
    if not isinstance(key, str) or not key.strip():
        raise PortalError("no signing key configured: refusing to trust any desired state")
    sig = payload.get("signature")
    if not isinstance(sig, str) or not hmac.compare_digest(sig, sign(payload, key)):
        raise PortalError("signature does not match: refusing this desired state")
    try:
        age = (now if now is not None else time.time()) - _epoch(payload["issued_at"])
    except (KeyError, ValueError) as exc:
        raise PortalError("issued_at missing or malformed") from exc
    if age > MAX_AGE_SECONDS or age < -300:
        raise PortalError("desired state is stale or from the future")
    if node_id is not None and payload.get("node_id") != node_id:
        raise PortalError("desired state is for a different node: refusing it")
    if int(payload.get("revision", 0)) <= last_revision:
        raise PortalError("revision is not newer than the last applied one (replay)")


DEFAULT_PORTAL = site.load()["portal"]  # from site.json, so nobody types the dashboard address (NEBULA_PORTAL or --portal override it); "" = ask


def check_portal_url(url: str, what: str = "portal URL") -> None:
    """HTTPS, or plain HTTP only on loopback / the tailnet (100.64.0.0/10)."""
    parts = urllib.parse.urlparse(url)
    if parts.scheme == "https":
        return
    host = parts.hostname or ""
    try:
        addr = ipaddress.ip_address(host)
        if parts.scheme == "http" and (addr.is_loopback or addr in ipaddress.ip_network("100.64.0.0/10")):
            return
    except ValueError:
        if parts.scheme == "http" and host == "localhost":
            return
    raise PortalError(f"{what} must be https, or http on loopback or the tailnet")


def _error_message(exc: urllib.error.HTTPError) -> str:
    """The portal answers refusals as {"error": "..."}; show that (printable ASCII, bounded) rather than a bare status code."""
    try:
        detail = json.loads(exc.read(4096).decode("utf-8", "replace")).get("error", "")
    except (OSError, ValueError, AttributeError):
        detail = ""
    detail = "".join(c for c in str(detail) if " " <= c <= "~")[:300]
    return f"portal answered HTTP {exc.code}" + (f": {detail}" if detail else "")


def _call(url: str, token: str | None, body: dict[str, Any] | None = None, timeout: int = 20) -> dict[str, Any]:
    check_portal_url(url)
    # Web firewalls (Cloudflare, Caddy bot rules) commonly answer 403 to the default "Python-urllib" agent.
    headers = {"content-type": "application/json", "user-agent": f"nebula-node/{__version__}", "accept": "application/json"}
    if token is not None:
        headers["authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None, headers=headers, method="POST" if body is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - scheme checked above
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        raise PortalError(_error_message(exc)) from exc
    except (OSError, ValueError) as exc:
        raise PortalError(f"portal request failed ({exc.__class__.__name__})") from exc


def fetch_desired(portal: str, node_id: str, token: str) -> dict[str, Any]:
    return _call(f"{portal.rstrip('/')}/api/nodes/{urllib.parse.quote(node_id)}/desired-state", token)


def report(portal: str, node_id: str, token: str, body: dict[str, Any]) -> dict[str, Any]:
    return _call(f"{portal.rstrip('/')}/api/nodes/{urllib.parse.quote(node_id)}/report", token, body)


def enroll(portal: str, body: dict[str, Any]) -> dict[str, Any]:
    return _call(f"{portal.rstrip('/')}/api/nodes/enroll", None, body)


def claim_job(portal: str, node_id: str, token: str) -> dict[str, Any]:
    return _call(f"{portal.rstrip('/')}/api/nodes/{urllib.parse.quote(node_id)}/jobs/claim", token, {})


def job_result(portal: str, node_id: str, token: str, job_id: str, body: dict[str, Any]) -> dict[str, Any]:
    return _call(f"{portal.rstrip('/')}/api/nodes/{urllib.parse.quote(node_id)}/jobs/{urllib.parse.quote(job_id)}/result", token, body)

"""Run jobs the dashboard queued for this node: pull, verify, run locally, report.

The node polls; it opens no port and the dashboard gets no shell. Each job is a fixed, named kind with checked parameters:

  1. POST {portal}/api/nodes/{node_id}/jobs/claim with the node token. The answer is {"job": null} or a signed job document
     {node_id, job_id, kind, params, issued_at, lease_expires_at, signature}, signed exactly like the desired state
     (portal.sign: HMAC-SHA256 over canonical JSON, keyed with the node's signing key).
  2. verify_job checks the signature, that the document is for this node, that it is fresh, and that its job id was not seen before.
  3. The job runs only if this node knows the kind (KINDS) AND this machine's owner allowed it here
     (`nebula-install jobs allow KIND`, kept in {state_dir}/jobs.json). Otherwise it is reported "held" and nothing runs.
  4. The outcome goes back to POST .../jobs/{job_id}/result: status, exit code, a small result object and the end of the log.

The dashboard keeps its own list of kinds it will queue. A kind must be on both
lists, and allowed by this machine's owner, before anything runs.
"""
from __future__ import annotations

import hmac
import json
import os
import platform
import re
import shutil
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from . import __version__, portal
from .governance import audit
from .secretsgen import write_private_file

POLICY_FILE = "jobs.json"
SEEN_FILE = "jobs-seen.json"
SEEN_LIMIT = 500
MAX_LOG_TAIL = 16 * 1024
JOB_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
WORKSPACE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
CODEX_SANDBOXES = ("read-only", "workspace-write")  # never danger-full-access
CODEX_TIMEOUT = 30 * 60


class JobRefused(Exception):
    """The job document cannot be trusted or run. `report` says whether to tell the dashboard (False for a replay)."""

    def __init__(self, message: str, report: bool = True):
        super().__init__(message)
        self.report = report


# ── local policy: what this machine's owner allowed ─────────────────────────


def policy_path(state_dir: Path) -> Path:
    return Path(state_dir) / POLICY_FILE


def load_policy(state_dir: Path) -> dict[str, Any]:
    """{"allowed_kinds": [...], "codex": {"workspaces": {name: absolute dir}, "binary": "codex"}}. Missing = nothing allowed.
    A damaged file allows nothing, so a bad edit can never widen what runs."""
    try:
        data = json.loads(policy_path(state_dir).read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {"allowed_kinds": []}
    except (OSError, ValueError):
        return {"allowed_kinds": [], "damaged": True}
    if not isinstance(data, dict) or not isinstance(data.get("allowed_kinds", []), list):
        return {"allowed_kinds": [], "damaged": True}
    return data


def save_policy(state_dir: Path, data: dict[str, Any]) -> None:
    data = {k: v for k, v in data.items() if k != "damaged"}
    data["updated"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    write_private_file(policy_path(state_dir), json.dumps(data, indent=2, sort_keys=True) + "\n")


def allow_kind(state_dir: Path, kind: str) -> None:
    if kind not in KINDS:
        raise ValueError(f"unknown job kind {kind!r}; this node knows: {', '.join(sorted(KINDS))}")
    data = load_policy(state_dir)
    data["allowed_kinds"] = sorted(set(data.get("allowed_kinds", [])) | {kind})
    save_policy(state_dir, data)
    audit(Path(state_dir), "jobs_allow", kind=kind)


def deny_kind(state_dir: Path, kind: str) -> None:
    data = load_policy(state_dir)
    data["allowed_kinds"] = sorted(set(data.get("allowed_kinds", [])) - {kind})
    save_policy(state_dir, data)
    audit(Path(state_dir), "jobs_deny", kind=kind)


def set_workspace(state_dir: Path, name: str, directory: str | None) -> None:
    """Name a folder Codex may work in. The dashboard only ever sends the name; the path stays on this machine."""
    if not WORKSPACE_RE.match(name):
        raise ValueError("workspace names are letters, digits, dot, dash and underscore (64 at most)")
    data = load_policy(state_dir)
    codex = dict(data.get("codex") or {})
    spaces = dict(codex.get("workspaces") or {})
    if directory is None:
        spaces.pop(name, None)
    else:
        path = Path(directory).expanduser().resolve()
        if not path.is_dir():
            raise ValueError(f"{path} is not a folder")
        spaces[name] = str(path)
    codex["workspaces"] = spaces
    data["codex"] = codex
    save_policy(state_dir, data)
    audit(Path(state_dir), "jobs_workspace", name=name, removed=directory is None)


# ── verification ────────────────────────────────────────────────────────────


def _load_seen(state_dir: Path) -> list[str]:
    try:
        data = json.loads((Path(state_dir) / SEEN_FILE).read_text(encoding="utf-8"))
        return [s for s in data if isinstance(s, str)] if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _remember(state_dir: Path, job_id: str) -> None:
    seen = [s for s in _load_seen(state_dir) if s != job_id] + [job_id]
    write_private_file(Path(state_dir) / SEEN_FILE, json.dumps(seen[-SEEN_LIMIT:]) + "\n")


def verify_job(doc: Any, key: str, node_id: str, seen: list[str], now: float | None = None) -> dict[str, Any]:
    """Return the job if it is authentic, for this node, fresh and new; raise JobRefused otherwise."""
    if not isinstance(key, str) or not key.strip():
        raise JobRefused("no signing key configured: refusing to trust any job", report=False)
    if not isinstance(doc, dict):
        raise JobRefused("job document is not an object", report=False)
    job_id = doc.get("job_id")
    if not isinstance(job_id, str) or not JOB_ID_RE.match(job_id):
        raise JobRefused("job document has no valid job_id", report=False)
    sig = doc.get("signature")
    if not isinstance(sig, str) or not hmac.compare_digest(sig, portal.sign(doc, key)):
        raise JobRefused("signature does not match: refusing this job")
    if doc.get("node_id") != node_id:
        raise JobRefused("job is for a different node: refusing it")
    try:
        age = (now if now is not None else time.time()) - portal._epoch(doc["issued_at"])
    except (KeyError, ValueError, TypeError) as exc:
        raise JobRefused("issued_at missing or malformed") from exc
    if age > portal.MAX_AGE_SECONDS or age < -300:
        raise JobRefused("job is stale or from the future")
    if job_id in seen:
        raise JobRefused("job id was already handled here (replay)", report=False)
    if not isinstance(doc.get("kind"), str) or not isinstance(doc.get("params"), dict):
        raise JobRefused("job document has no kind or params")
    return doc


# ── kinds ───────────────────────────────────────────────────────────────────

Outcome = dict[str, Any]  # {"status", "exit_code", "result", "log_tail", "detail"}


def _selftest(params: dict[str, Any], ctx: dict[str, Any]) -> Outcome:
    message = params.get("message", "")
    if not isinstance(message, str) or len(message) > 200:
        return {"status": "failed", "exit_code": 2, "detail": "message must be text of 200 characters or fewer"}
    result = {
        "ok": True,
        "platform": platform.system(),
        "release": platform.release(),
        "machine": platform.machine(),
        "python": platform.python_version(),
        "installer_version": __version__,
        "cpu_count": os.cpu_count() or 0,
        "clock_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "echo": message,
    }
    log = f"nebula self-test on {result['platform']} {result['release']} ({result['machine']}), python {result['python']}\n"
    return {"status": "succeeded", "exit_code": 0, "result": result, "log_tail": log}


def codex_exec_command(params: dict[str, Any], policy: dict[str, Any], out_file: str) -> list[str]:
    """argv for `codex exec`, or ValueError. The workspace is a name the owner mapped to a folder; the sandbox is never full access."""
    codex = policy.get("codex") or {}
    spaces = codex.get("workspaces") or {}
    prompt, workspace, sandbox = params.get("prompt"), params.get("workspace"), params.get("sandbox", "read-only")
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 8000:
        raise ValueError("prompt must be 1-8000 characters")
    if not isinstance(workspace, str) or not WORKSPACE_RE.match(workspace) or workspace not in spaces:
        raise ValueError("workspace is not one this machine's owner listed (nebula-install jobs workspace NAME PATH)")
    if sandbox not in CODEX_SANDBOXES:
        raise ValueError(f"sandbox must be one of {', '.join(CODEX_SANDBOXES)}")
    folder = Path(spaces[workspace])
    if not folder.is_dir():
        raise ValueError(f"workspace {workspace} points at a folder that no longer exists")
    binary = codex.get("binary") or "codex"
    resolved = shutil.which(binary)
    if not resolved:
        raise ValueError(f"{binary} is not installed or not on PATH")
    # `--` ends the options, so a prompt that starts with "-" is still read as the prompt.
    return [resolved, "exec", "--json", "--sandbox", sandbox, "--cd", str(folder), "--skip-git-repo-check",
            "--output-last-message", out_file, "--", prompt]


def _tail(text: str) -> str:
    return text[-MAX_LOG_TAIL:]


def _codex(params: dict[str, Any], ctx: dict[str, Any]) -> Outcome:
    with tempfile.TemporaryDirectory(prefix="nebula-codex-") as tmp:
        out_file = str(Path(tmp) / "last-message.txt")
        try:
            argv = codex_exec_command(params, ctx["policy"], out_file)
        except ValueError as exc:
            return {"status": "held", "exit_code": None, "detail": str(exc)}
        timeout = max(30, min(CODEX_TIMEOUT, int(ctx.get("seconds_left", CODEX_TIMEOUT)) - 15))
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired as exc:
            out = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
            return {"status": "failed", "exit_code": None, "detail": f"codex did not finish within {timeout} s", "log_tail": _tail(out)}
        except OSError as exc:
            return {"status": "failed", "exit_code": None, "detail": f"could not start codex ({exc.__class__.__name__})"}
        events = [line for line in proc.stdout.splitlines() if line.strip().startswith("{")]
        try:
            last = Path(out_file).read_text(encoding="utf-8", errors="replace")[-8000:]
        except OSError:
            last = ""
        status = "succeeded" if proc.returncode == 0 else "failed"
        return {"status": status, "exit_code": proc.returncode, "result": {"last_message": last, "events": len(events)},
                "log_tail": _tail(proc.stdout + ("\n" + proc.stderr if proc.stderr else ""))}


KINDS: dict[str, Callable[[dict[str, Any], dict[str, Any]], Outcome]] = {
    "nebula.selftest": _selftest,
    "codex.exec": _codex,
}


# ── one round ───────────────────────────────────────────────────────────────


def execute(doc: dict[str, Any], policy: dict[str, Any], now: float | None = None) -> Outcome:
    kind = doc["kind"]
    if policy.get("damaged"):
        return {"status": "held", "detail": f"{POLICY_FILE} on this machine is damaged, so no job kind is allowed"}
    if kind not in KINDS:
        return {"status": "held", "detail": f"this node does not know the job kind {kind!r}"}
    if kind not in (policy.get("allowed_kinds") or []):
        return {"status": "held", "detail": f"not allowed by this machine's owner (nebula-install jobs allow {kind})"}
    try:
        seconds_left = portal._epoch(doc["lease_expires_at"]) - (now if now is not None else time.time())
    except (KeyError, ValueError, TypeError):
        seconds_left = 120
    try:
        out = KINDS[kind](doc["params"], {"policy": policy, "seconds_left": seconds_left})
    except Exception as exc:  # a handler bug must still produce a report, never a silent stuck job
        return {"status": "failed", "detail": f"the {kind} handler crashed ({exc.__class__.__name__})"}
    return out


def _report(portal_url: str, node_id: str, token: str, job_id: str, outcome: Outcome) -> None:
    body = {"status": outcome.get("status", "failed"), "exit_code": outcome.get("exit_code"), "result": outcome.get("result"),
            "log_tail": outcome.get("log_tail"), "detail": outcome.get("detail")}
    last: Exception | None = None
    for attempt in range(3):
        try:
            portal.job_result(portal_url, node_id, token, job_id, body)
            return
        except portal.PortalError as exc:
            last = exc
            if "HTTP 4" in str(exc):  # refused (cancelled, expired, bad token): retrying will not help
                break
            time.sleep(2 * (attempt + 1))
    raise portal.PortalError(f"could not report job {job_id}: {last}")


def run_once(state_dir: Path, portal_url: str, node_id: str, token: str, key: str, now: float | None = None) -> dict[str, Any] | None:
    """Claim at most one job and run it. Returns None when there was nothing to do, else {"job_id", "kind", "status", "detail"}."""
    state_dir = Path(state_dir)
    answer = portal.claim_job(portal_url, node_id, token)
    doc = answer.get("job") if isinstance(answer, dict) else None
    if doc is None:
        return None
    try:
        job = verify_job(doc, key, node_id, _load_seen(state_dir), now=now)
    except JobRefused as exc:
        job_id = doc.get("job_id") if isinstance(doc, dict) else None
        audit(state_dir, "job_refused", job_id=job_id if isinstance(job_id, str) else None, reason=str(exc))
        if exc.report and isinstance(job_id, str) and JOB_ID_RE.match(job_id):
            _report(portal_url, node_id, token, job_id, {"status": "held", "detail": f"refused by the node: {exc}"})
        return {"job_id": job_id, "kind": doc.get("kind") if isinstance(doc, dict) else None, "status": "refused", "detail": str(exc)}
    _remember(state_dir, job["job_id"])  # before running: a crash mid-job must not lead to running it twice
    audit(state_dir, "job_start", job_id=job["job_id"], kind=job["kind"])
    outcome = execute(job, load_policy(state_dir), now=now)
    audit(state_dir, "job_end", job_id=job["job_id"], kind=job["kind"], status=outcome.get("status"))
    _report(portal_url, node_id, token, job["job_id"], outcome)
    return {"job_id": job["job_id"], "kind": job["kind"], "status": outcome.get("status"), "detail": outcome.get("detail")}


def poll(state_dir: Path, portal_url: str, node_id: str, token: str, key: str, interval: float = 15.0,
         max_rounds: int | None = None, log: Callable[[str], None] = print, sleep: Callable[[float], None] = time.sleep) -> int:
    """Keep claiming jobs. Backs off (up to 5 minutes) while the portal is unreachable or refusing; stops on Ctrl+C."""
    rounds, delay = 0, interval
    while max_rounds is None or rounds < max_rounds:
        rounds += 1
        try:
            done = run_once(state_dir, portal_url, node_id, token, key)
            delay = interval
            if done is not None:
                log(f"job {done['job_id']} {done['kind']}: {done['status']}" + (f" ({done['detail']})" if done.get("detail") else ""))
                continue  # there may be more queued: ask again straight away
        except portal.PortalError as exc:
            log(f"portal: {exc}; retrying in {int(delay)} s")
            delay = min(delay * 2, 300.0)
        except KeyboardInterrupt:
            return 0
        try:
            sleep(delay)
        except KeyboardInterrupt:
            return 0
    return 0

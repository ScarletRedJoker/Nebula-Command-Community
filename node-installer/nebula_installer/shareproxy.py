"""Share gate: a small HTTP proxy in front of this machine's own Ollama that serves the homelab within the owner's limits.

Why a proxy instead of exposing Ollama: Ollama has no authentication and its API can pull, delete and create models. The gate
  - listens only on the tailnet address (100.64.0.0/10) and on 127.0.0.1 for the Link worker, unless told otherwise, and needs a
    bearer token on every request but /nebula/health;
  - passes through only inference and listing endpoints; pull, push, delete, create and copy are refused;
  - serves only models already on this machine that the owner allowed (or that fit the GPU memory cap), and never downloads one;
  - clamps context, output length, CPU threads and keep-alive, and limits how many requests run at once (429 when full);
  - steps aside (503 + Retry-After) outside the sharing hours, while a listed program runs, while the GPU is busy with other work,
    or while the owner paused sharing, and unloads models it loaded so the owner gets the GPU back;
  - logs each request (time, client, endpoint, model, status, duration) but never prompt or response content.

Run: nebula-install --state-dir DIR share-proxy run [--bind ADDR]. Limits are re-read from {state}/share/limits.json when it changes."""
from __future__ import annotations

import hmac
import os
import http.client
import json
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
from dataclasses import asdict
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from .hwscan import parse_tailscale_ip
from .nodeconfig import ShareLimits, in_schedule, validate_share
from .secretsgen import write_private_file

INFERENCE = {"/api/generate", "/api/chat", "/api/embed", "/api/embeddings", "/v1/chat/completions", "/v1/completions", "/v1/embeddings"}
LISTING = {"/api/tags", "/api/ps", "/v1/models", "/api/version"}  # /api/ps lets the router prefer a node with the model loaded
SHOW = {"/api/show"}
MAX_BODY = 16 * 1024 * 1024
TOKEN_KEY = "NEBULA_SHARE_TOKEN"
LOG_LIMIT = 5 * 1024 * 1024


def share_dir(state_dir: Path) -> Path:
    return Path(state_dir) / "share"


def write_limits(state_dir: Path, limits: ShareLimits) -> Path:
    path = share_dir(state_dir) / "limits.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(asdict(limits), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def write_token(state_dir: Path, token: str) -> None:
    write_private_file(share_dir(state_dir) / "share.env", f"{TOKEN_KEY}={token}\n")


def read_token(state_dir: Path, token_file: Path | None = None) -> str:
    try:
        for line in (token_file or share_dir(state_dir) / "share.env").read_text(encoding="utf-8-sig").splitlines():
            if line.startswith(TOKEN_KEY + "="):
                return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return ""


def _model_mb(entry: dict[str, Any]) -> int:
    return int(entry.get("size", 0)) // (1024 * 1024)


def _clamp_positive(value: Any, cap: int) -> int:
    return min(int(value), cap) if isinstance(value, int) and not isinstance(value, bool) and value > 0 else cap


class Gate:
    """Policy, separate from the HTTP plumbing so it can be tested without sockets."""

    def __init__(self, limits: ShareLimits, token: str, state_dir: Path | None = None, clock: Callable[[], float] = time.time,
                 now: Callable[[], datetime] = datetime.now):
        if len(token) < 24:
            raise ValueError("share token missing or too short (needs 24+ characters)")
        self.limits = limits
        self._token = token.encode()
        self.state_dir = Path(state_dir) if state_dir else None
        self.clock, self.now = clock, now
        self.slots = threading.BoundedSemaphore(limits.max_parallel_jobs)
        self.busy_until = 0.0
        self.busy_reason = ""
        self.loaded_by_us: set[str] = set()
        self._tags: tuple[float, list[dict[str, Any]]] = (0.0, [])
        self.lock = threading.Lock()

    # -- who and what --------------------------------------------------------------------------------------------------------
    def authorized(self, header: str | None) -> bool:
        if not header or not header.startswith("Bearer "):
            return False
        return hmac.compare_digest(header[7:].strip().encode(), self._token)

    @staticmethod
    def route(method: str, path: str) -> str:
        """'inference', 'listing', 'show', 'health' or '' (refused)."""
        if path == "/nebula/health" and method == "GET":
            return "health"
        if method == "POST" and path in INFERENCE:
            return "inference"
        if method == "POST" and path in SHOW:
            return "show"
        if method == "GET" and path in LISTING:
            return "listing"
        return ""

    def shared_models(self, tags: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out = []
        allowed = set(self.limits.allowed_models)
        for entry in tags:
            name = entry.get("name") or entry.get("model") or ""
            fits = self.limits.max_vram_mb <= 0 or _model_mb(entry) <= self.limits.max_vram_mb
            if fits and (not allowed or name in allowed or name.split(":")[0] in allowed):
                out.append(entry)
        return out

    def model_allowed(self, model: str, tags: list[dict[str, Any]]) -> tuple[bool, str]:
        if not model:
            return False, "request names no model"
        names = {e.get("name") for e in self.shared_models(tags)}
        if model in names or f"{model}:latest" in names:
            return True, ""
        if any(e.get("name") in (model, f"{model}:latest") for e in tags):
            return False, "this model is not shared by the machine's owner"
        return False, "model not available on this machine (models are never downloaded on request)"

    # -- when ----------------------------------------------------------------------------------------------------------------
    def pause_reason(self) -> str:
        if self.state_dir and (share_dir(self.state_dir) / "paused").exists():
            return "sharing paused by the machine's owner"
        now = self.now()
        if not in_schedule(self.limits.schedule, now.weekday(), now.hour * 60 + now.minute):
            return "outside the sharing hours"
        if self.limits.pause_when_busy and self.clock() < self.busy_until:
            return self.busy_reason or "the machine is busy"
        return ""

    def note_busy(self, reason: str) -> None:
        self.busy_until = self.clock() + max(60, self.limits.resume_after_idle_minutes * 60)
        self.busy_reason = reason

    # -- body rewriting ------------------------------------------------------------------------------------------------------
    def rewrite(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        """Clamp what a request may ask of this machine. Unknown fields pass through untouched."""
        body = dict(body)
        lim = self.limits
        if path.startswith("/api/"):
            opts = dict(body.get("options") or {})
            if path in ("/api/generate", "/api/chat"):
                opts["num_ctx"] = _clamp_positive(opts.get("num_ctx"), lim.max_ctx)
                opts["num_predict"] = _clamp_positive(opts.get("num_predict"), lim.max_predict)
            if lim.max_cpu_threads > 0:
                opts["num_thread"] = _clamp_positive(opts.get("num_thread"), lim.max_cpu_threads)
            body["options"] = opts
            body["keep_alive"] = lim.keep_alive
        elif path in ("/v1/chat/completions", "/v1/completions"):
            body["max_tokens"] = _clamp_positive(body.get("max_tokens"), lim.max_predict)
            if "max_completion_tokens" in body:
                body["max_completion_tokens"] = _clamp_positive(body.get("max_completion_tokens"), lim.max_predict)
        return body


# ---- busy watcher -------------------------------------------------------------------------------------------------------------

def running_processes(run=subprocess.run, windows: bool | None = None) -> set[str]:
    windows = (shutil.which("tasklist") is not None) if windows is None else windows
    try:
        if windows:
            out = run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True, timeout=20, check=False).stdout
            return {line.split('","')[0].strip('"').lower() for line in out.splitlines() if line.startswith('"')}
        out = run(["ps", "-eo", "comm="], capture_output=True, text=True, timeout=20, check=False).stdout
        return {line.strip().lower() for line in out.splitlines() if line.strip()}
    except (OSError, subprocess.SubprocessError):
        return set()


def gpu_utilization(run=subprocess.run) -> int | None:
    if shutil.which("nvidia-smi") is None:
        return None
    try:
        out = run(["nvidia-smi", "--query-gpu=utilization.gpu", "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=20, check=False).stdout
        vals = [int(v.strip()) for v in out.splitlines() if v.strip().isdigit()]
        return max(vals) if vals else None
    except (OSError, subprocess.SubprocessError):
        return None


def check_busy(gate: Gate, inflight: int, processes: Callable[[], set[str]] = running_processes,
               util: Callable[[], int | None] = gpu_utilization) -> str:
    """One watcher tick. GPU load is only judged while no shared request runs, so the network's own work doesn't count as busy."""
    if not gate.limits.pause_when_busy:
        return ""
    wanted = {p.lower() for p in gate.limits.busy_processes}
    found = sorted(wanted & processes()) if wanted else []
    if found:
        reason = f"the machine's owner is using {found[0]}"
        gate.note_busy(reason)
        return reason
    if inflight == 0:
        pct = util()
        if pct is not None and pct >= gate.limits.busy_gpu_util_pct:
            reason = f"the GPU is busy with other work ({pct}%)"
            gate.note_busy(reason)
            return reason
    return ""


# ---- HTTP plumbing ------------------------------------------------------------------------------------------------------------

class Upstream:
    def __init__(self, base: str, timeout: int = 600):
        u = urllib.parse.urlsplit(base)
        if u.hostname not in ("127.0.0.1", "localhost"):
            raise ValueError("the share gate only forwards to this machine's own Ollama")
        self.host, self.port, self.timeout = u.hostname, u.port or 80, timeout

    def conn(self) -> http.client.HTTPConnection:
        return http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)

    def get_json(self, path: str) -> Any:
        c = self.conn()
        try:
            c.request("GET", path)
            resp = c.getresponse()
            return json.loads(resp.read() or b"{}") if resp.status == 200 else None
        finally:
            c.close()

    def unload(self, model: str) -> None:
        c = self.conn()
        try:
            c.request("POST", "/api/generate", body=json.dumps({"model": model, "keep_alive": 0}), headers={"content-type": "application/json"})
            c.getresponse().read()
        except OSError:
            pass
        finally:
            c.close()


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, addr, gate: Gate, upstream: Upstream, log_path: Path | None):
        super().__init__(addr, Handler)
        self.gate, self.upstream, self.log_path = gate, upstream, log_path
        self.inflight = 0
        self.count_lock = threading.Lock()
        self.log_lock = threading.Lock()

    def tags(self) -> list[dict[str, Any]]:
        stamp, cached = self.gate._tags
        if time.time() - stamp < 30:
            return cached
        try:
            data = self.upstream.get_json("/api/tags") or {}
        except OSError:
            return []
        models = list(data.get("models") or [])
        self.gate._tags = (time.time(), models)
        return models

    def audit(self, **entry: Any) -> None:
        if not self.log_path:
            return
        entry = {"ts": datetime.now().astimezone().isoformat(timespec="seconds"), **entry}
        with self.log_lock:
            try:
                if self.log_path.exists() and self.log_path.stat().st_size > LOG_LIMIT:
                    self.log_path.replace(self.log_path.with_suffix(".1.log"))
                with self.log_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry, sort_keys=True) + "\n")
            except OSError:
                pass


class Handler(BaseHTTPRequestHandler):
    server: Server
    server_version = "nebula-share/1"
    sys_version = ""

    def log_message(self, fmt: str, *args: Any) -> None:  # stdlib logging would print request lines; the audit log covers it
        return

    def _send(self, status: int, payload: dict[str, Any], headers: dict[str, str] | None = None) -> None:
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802
        self._handle("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._handle("POST")

    def do_DELETE(self) -> None:  # noqa: N802
        self._handle("DELETE")

    def do_PUT(self) -> None:  # noqa: N802
        self._handle("PUT")

    def _handle(self, method: str) -> None:
        gate, srv = self.server.gate, self.server
        path = urllib.parse.urlsplit(self.path).path
        started = time.time()
        kind = gate.route(method, path)
        client = self.client_address[0]
        if kind == "health":
            reason = gate.pause_reason()
            return self._send(200, {"ok": True, "sharing": not reason, "paused_reason": reason, "max_parallel_jobs": gate.limits.max_parallel_jobs})
        if not gate.authorized(self.headers.get("authorization")):
            srv.audit(client=client, path=path, status=401)
            return self._send(401, {"error": "a valid share token is required"})
        if not kind:
            srv.audit(client=client, path=path, status=403)
            return self._send(403, {"error": "this endpoint is not shared"})
        if kind == "listing":
            return self._listing(path, client)
        reason = gate.pause_reason()
        if reason:
            srv.audit(client=client, path=path, status=503, reason=reason)
            return self._send(503, {"error": f"sharing is paused: {reason}"}, {"retry-after": "120"})
        length = int(self.headers.get("content-length") or 0)
        if length <= 0 or length > MAX_BODY:
            return self._send(413 if length > MAX_BODY else 400, {"error": "request body missing or too large"})
        try:
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self._send(400, {"error": "body must be a JSON object"})
        model = str(body.get("model") or body.get("name") or "")
        ok, why = gate.model_allowed(model, srv.tags())
        if not ok:
            srv.audit(client=client, path=path, model=model, status=403, reason=why)
            return self._send(403 if "not shared" in why else 404, {"error": why})
        if kind == "show":
            return self._forward("POST", path, {"model": model}, client, model, started)
        slots = gate.slots  # keep the same semaphore for acquire and release even if the limits change meanwhile
        if not slots.acquire(blocking=False):
            srv.audit(client=client, path=path, model=model, status=429)
            return self._send(429, {"error": f"this machine runs {gate.limits.max_parallel_jobs} shared request(s) at a time"}, {"retry-after": "10"})
        with srv.count_lock:
            srv.inflight += 1
        try:
            with gate.lock:
                gate.loaded_by_us.add(model)
            self._forward("POST", path, gate.rewrite(path, body), client, model, started)
        finally:
            with srv.count_lock:
                srv.inflight -= 1
            slots.release()

    def _listing(self, path: str, client: str) -> None:
        srv, gate = self.server, self.server.gate
        if path == "/api/version":
            return self._forward("GET", path, None, client, "", time.time())
        shared = gate.shared_models(srv.tags())
        srv.audit(client=client, path=path, status=200)
        if path == "/api/ps":  # loaded models, limited to the ones this machine shares (names and sizes only)
            names = {m.get("name") for m in shared}
            try:
                loaded = srv.upstream.get_json("/api/ps").get("models") or []
            except Exception:  # noqa: BLE001 - an unreadable answer just means "nothing loaded"
                loaded = []
            return self._send(200, {"models": [m for m in loaded if isinstance(m, dict) and (m.get("name") or m.get("model")) in names]})
        if path == "/api/tags":
            return self._send(200, {"models": shared})
        return self._send(200, {"object": "list", "data": [{"id": m.get("name"), "object": "model", "owned_by": "nebula-share"} for m in shared]})

    def _forward(self, method: str, path: str, body: dict[str, Any] | None, client: str, model: str, started: float) -> None:
        srv = self.server
        conn = srv.upstream.conn()
        status = 502
        try:
            data = json.dumps(body).encode() if body is not None else None
            conn.request(method, path, body=data, headers={"content-type": "application/json"} if data else {})
            resp = conn.getresponse()
            status = resp.status
            self.send_response(resp.status)
            self.send_header("content-type", resp.getheader("content-type", "application/json"))
            self.send_header("connection", "close")
            self.end_headers()
            while True:
                chunk = resp.read1(65536) if hasattr(resp, "read1") else resp.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except (OSError, http.client.HTTPException):
            if status == 502:
                try:
                    self._send(502, {"error": "Ollama on this machine is not answering (it runs while its owner is signed in)"})
                except OSError:
                    pass
        finally:
            conn.close()
            self.close_connection = True
            srv.audit(client=client, path=path, model=model, status=status, ms=int((time.time() - started) * 1000))


# ---- running ------------------------------------------------------------------------------------------------------------------

def load_limits(state_dir: Path, path: Path | None = None) -> ShareLimits:
    path = path or share_dir(state_dir) / "limits.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return ShareLimits()
    return validate_share(raw)


def _tailscale_cli() -> str:
    """The Tailscale CLI, also when it isn't on PATH (the share gate's service account often has a bare PATH on Windows)."""
    found = shutil.which("tailscale")
    if found:
        return found
    for base in (os.environ.get("ProgramFiles", "C:\\Program Files"), "C:\\Program Files"):
        exe = Path(base) / "Tailscale" / "tailscale.exe"
        if exe.is_file():
            return str(exe)
    return ""


def route_address(probe: str = "100.100.100.100") -> str:
    """This PC's own tailnet address, read from the route to Tailscale's service address. Sends nothing (a UDP connect only picks
    the outgoing interface) and needs no Tailscale CLI, so it also works for the gate's LOCAL SERVICE account."""
    import ipaddress
    import socket
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((probe, 53))
            addr = s.getsockname()[0]
    except OSError:
        return ""
    try:
        return addr if ipaddress.ip_address(addr) in ipaddress.ip_network("100.64.0.0/10") else ""
    except ValueError:
        return ""


def tailnet_address(run=subprocess.run, route: Callable[[], str] = route_address) -> str:
    exe = _tailscale_cli()
    if exe:
        try:
            found = parse_tailscale_ip(run([exe, "ip", "-4"], capture_output=True, text=True, timeout=20, check=False).stdout)
            if found:
                return found
        except (OSError, subprocess.SubprocessError):
            pass
    return route()


def serve(state_dir: Path, bind: str | None = None, stop: threading.Event | None = None, watch_seconds: int = 15,
          token_file: Path | None = None, limits_file: Path | None = None, log_dir: Path | None = None,
          find_tailnet: Callable[[], str] | None = None, tailnet_retry_seconds: float = 30) -> int:
    """Blocking. Always listens on 127.0.0.1 (for the Nebula Link worker) straight away, and also on the tailnet address: the one
    given with --bind, or the one Tailscale reports, looked for again every 30 s until it appears. Never on all interfaces."""
    stop = stop or threading.Event()
    find_tailnet = find_tailnet or tailnet_address
    shared = read_token(state_dir, token_file)
    if len(shared) < 24:
        print("no share token found: run setup with the token from the network's owner")
        return 2
    limits_path = limits_file or share_dir(state_dir) / "limits.json"
    limits = load_limits(state_dir, limits_path)
    gate = Gate(limits, shared, state_dir)
    log_path = (log_dir or share_dir(state_dir)) / "requests.log"
    servers: list[Server] = []
    servers_lock = threading.Lock()

    def start(addr: str) -> bool:
        try:
            srv = Server((addr, limits.port), gate, Upstream(limits.upstream), log_path)
        except OSError as exc:
            print(f"share gate: could not listen on {addr}:{limits.port} ({exc.__class__.__name__})")
            return False
        with servers_lock:
            if servers:
                srv.log_lock = servers[0].log_lock
            servers.append(srv)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        print(f"share gate on {addr}:{limits.port} -> {limits.upstream} (token required)")
        return True

    if not start("127.0.0.1"):
        return 1
    if bind and bind != "127.0.0.1":
        start(bind)
    elif not bind:
        def look_for_tailnet() -> None:
            while not stop.is_set():
                addr = find_tailnet()
                if addr and start(addr):
                    return
                stop.wait(tailnet_retry_seconds)
        threading.Thread(target=look_for_tailnet, daemon=True).start()
    mtime = limits_path.stat().st_mtime if limits_path.exists() else 0.0

    def watcher() -> None:
        nonlocal mtime
        was_paused = False
        while not stop.wait(watch_seconds):
            try:
                cur = limits_path.stat().st_mtime if limits_path.exists() else 0.0
                if cur != mtime:
                    old = gate.limits.max_parallel_jobs
                    mtime, gate.limits = cur, load_limits(state_dir, limits_path)
                    if gate.limits.max_parallel_jobs != old:
                        gate.slots = threading.BoundedSemaphore(gate.limits.max_parallel_jobs)
                with servers_lock:
                    current = list(servers)
                inflight = sum(s.inflight for s in current)
                check_busy(gate, inflight)
                paused = bool(gate.pause_reason())
                if paused and not was_paused and inflight == 0:
                    with gate.lock:
                        for model in sorted(gate.loaded_by_us):
                            current[0].upstream.unload(model)
                        gate.loaded_by_us.clear()
                was_paused = paused
            except Exception:  # noqa: BLE001 - the watcher must keep running; a failed tick changes nothing
                continue

    threading.Thread(target=watcher, daemon=True).start()
    stop.wait()
    with servers_lock:
        for s in servers:
            s.shutdown()
            s.server_close()
    return 0


def valid_bind(addr: str) -> bool:
    return bool(re.match(r"^(\d{1,3}\.){3}\d{1,3}$", addr)) and all(0 <= int(p) <= 255 for p in addr.split("."))

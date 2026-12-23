"""Nebula Link worker: serves this PC's local Ollama to the pool over an OUTBOUND connection only.

No VPN, no open port, no firewall rule. The worker long-polls the relay for a request, runs it against Ollama on 127.0.0.1,
and streams the answer back. Only the same few Ollama routes as the share gate are ever forwarded, and only after the owner
approved this node in the dashboard (the relay checks the node token against the dashboard)."""
from __future__ import annotations

import base64
import http.client
import json
import sys
import time
import urllib.parse
from typing import Callable

from . import site

ALLOWED = {("GET", "/api/tags"), ("GET", "/api/ps"), ("GET", "/api/version"), ("POST", "/api/chat"), ("POST", "/api/generate"),
           ("POST", "/api/embed"), ("POST", "/api/embeddings")}
DEFAULT_RELAY = site.load()["relay"]  # from site.json; "" = setup asks for it


def _conn(url: str, timeout: float) -> tuple[http.client.HTTPConnection, str]:
    u = urllib.parse.urlparse(url)
    cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
    return cls(u.hostname, u.port or (443 if u.scheme == "https" else 80), timeout=timeout), (u.path.rstrip("/"))


def handle_job(relay: str, node_id: str, token: str, job: dict, ollama: str = "http://127.0.0.1:11434",
               local_token: str = "") -> None:
    """Run one job against local Ollama and stream the result to the relay."""
    headers = {"Authorization": f"Bearer {token}", "X-Node-Id": node_id}
    rc, base = _conn(relay, 600)
    path = f"{base}/link/resp/{job['id']}"
    if (job.get("method"), job.get("path")) not in ALLOWED:
        rc.request("POST", path, body=b'{"error":"not allowed"}', headers={**headers, "X-Link-Status": "403"})
        rc.getresponse().read()
        return
    status, ctype, chunks = 502, "application/json", [b'{"error":"local Ollama did not answer"}']
    oc = None
    try:
        oc, obase = _conn(ollama, 600)
        body = base64.b64decode(job.get("body") or "") if job["method"] == "POST" else None
        lh = {"Content-Type": job.get("type") or "application/json"}
        if local_token:  # the local share gate applies the owner's limits, pause rules and model allowlist
            lh["Authorization"] = f"Bearer {local_token}"
        oc.request(job["method"], obase + job["path"], body=body, headers=lh)
        r = oc.getresponse()
        status, ctype = r.status, r.getheader("Content-Type") or "application/json"

        def gen():
            while True:
                c = r.read(8192)
                if not c:
                    return
                yield c
        chunks = gen()
    except OSError:
        pass
    try:
        rc.request("POST", path, body=chunks, headers={**headers, "X-Link-Status": str(status), "X-Link-Content-Type": ctype}, encode_chunked=True)
        rc.getresponse().read()
    finally:
        rc.close()
        if oc:
            oc.close()


def run(relay: str, node_id: str, token: str, ollama: str = "http://127.0.0.1:11434", stop: Callable[[], bool] = lambda: False,
        local_token: str = "", log: Callable[[str], None] = lambda m: print(m, file=sys.stderr)) -> None:
    """Poll forever (until stop()). A dropped connection or an unapproved node just waits and tries again."""
    import threading
    headers = {"Authorization": f"Bearer {token}", "X-Node-Id": node_id}
    delay = 2.0
    while not stop():
        try:
            c, base = _conn(relay, 40)
            c.request("GET", f"{base}/link/poll", headers=headers)
            r = c.getresponse()
            data = r.read()
            c.close()
            if r.status == 200:
                delay = 2.0
                threading.Thread(target=handle_job, args=(relay, node_id, token, json.loads(data), ollama, local_token), daemon=True).start()
                continue
            if r.status == 204:
                delay = 2.0
                continue
            if r.status == 401:
                log("link: not approved yet (waiting for the owner to approve this PC in the dashboard)")
        except (OSError, ValueError) as exc:
            log(f"link: relay unreachable ({exc.__class__.__name__})")
        time.sleep(delay)
        delay = min(delay * 2, 60.0)

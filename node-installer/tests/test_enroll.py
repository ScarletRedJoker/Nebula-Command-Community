"""`nebula-install enroll` and the saved-portal `sync` path. No network: urllib.request.urlopen is replaced."""
import io
import json
import stat
import sys
import urllib.error
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from nebula_installer import cli, doctor, portal  # noqa: E402
from nebula_installer.secretsgen import fingerprint  # noqa: E402

PORTAL = "https://dash.example.com"
CODE = "7K3Q-9XMD-2HRP-A8TW-0FNC"


class FakePortal:
    """Records every request; answers enroll by echoing the fingerprints of what was sent (as the dashboard does)."""

    def __init__(self, answer=None, error=None):
        self.requests = []
        self.answer = answer
        self.error = error

    def __call__(self, req, timeout=None):
        body = json.loads(req.data) if req.data else None
        self.requests.append(SimpleNamespace(url=req.full_url, method=req.get_method(), headers={k.lower(): v for k, v in req.header_items()}, body=body))
        if self.error:
            code, payload = self.error
            raise urllib.error.HTTPError(req.full_url, code, "refused", {}, io.BytesIO(json.dumps(payload).encode()))
        answer = self.answer
        if answer is None and body is not None:
            answer = {"status": "pending", "fingerprints": {"token": fingerprint(body["token"]), "signing_key": fingerprint(body["signing_key"])}}
        return io.BytesIO(json.dumps(answer).encode())


@pytest.fixture(autouse=True)
def fixed_doctor(monkeypatch):
    monkeypatch.setattr(doctor, "profile", lambda: {"gpus": [{"index": 0, "name": "NVIDIA GeForce RTX 3060", "vram_total_mb": 12288, "vram_used_mb": 0}], "ram_mb": 32000, "disk_free_mb": 500000})


def node_env(sd: Path) -> dict:
    return dict(line.split("=", 1) for line in (sd / "node.env").read_text().splitlines())


def test_enroll_creates_identity_posts_once_and_prints_only_fingerprints(tmp_path, monkeypatch, capsys):
    fake = FakePortal()
    monkeypatch.setattr(portal.urllib.request, "urlopen", fake)
    sd = tmp_path / "state"
    assert cli.main(["--state-dir", str(sd), "--node-id", "node-a", "enroll", "--portal", PORTAL + "/", "--code", CODE]) == 0
    out = capsys.readouterr().out
    env = node_env(sd)
    assert stat.S_IMODE((sd / "node.env").stat().st_mode) == 0o600
    assert env["NEBULA_NODE_ID"] == "node-a"
    for secret in (env["NEBULA_NODE_TOKEN"], env["NEBULA_NODE_SIGNING_KEY"]):
        assert secret not in out
        assert fingerprint(secret) in out
    assert "waiting for owner approval" in out and "node-a" in out
    [req] = fake.requests
    assert req.url == f"{PORTAL}/api/nodes/enroll" and req.method == "POST"
    assert "authorization" not in req.headers  # the code is the credential, not a bearer token
    assert req.body["code"] == CODE and req.body["node_id"] == "node-a"
    assert req.body["token"] == env["NEBULA_NODE_TOKEN"] and req.body["signing_key"] == env["NEBULA_NODE_SIGNING_KEY"]
    assert req.body["facts"] == {"gpu": "NVIDIA GeForce RTX 3060", "vram_mb": 12288, "ram_mb": 32000, "disk_free_mb": 500000, "os": cli.platformx.system()}
    assert req.body["installer_version"] == cli.__version__
    saved = json.loads((sd / "node.json").read_text())
    assert saved == {"portal": PORTAL}
    assert stat.S_IMODE((sd / "node.json").stat().st_mode) == 0o600


def test_enroll_reuses_an_existing_identity_without_rotating(tmp_path, monkeypatch, capsys):
    sd = tmp_path / "state"
    assert cli.main(["--state-dir", str(sd), "--node-id", "node-b", "init"]) == 0
    before = node_env(sd)
    monkeypatch.setattr(portal.urllib.request, "urlopen", FakePortal())
    assert cli.main(["--state-dir", str(sd), "enroll", "--portal", PORTAL, "--code", CODE]) == 0
    assert node_env(sd) == before
    assert "node-b" in capsys.readouterr().out


def test_enroll_refuses_a_node_id_that_contradicts_node_env(tmp_path, monkeypatch, capsys):
    sd = tmp_path / "state"
    cli.main(["--state-dir", str(sd), "--node-id", "node-b", "init"])
    fake = FakePortal()
    monkeypatch.setattr(portal.urllib.request, "urlopen", fake)
    assert cli.main(["--state-dir", str(sd), "--node-id", "other", "enroll", "--portal", PORTAL, "--code", CODE]) == 2
    assert "already names this node" in capsys.readouterr().err and fake.requests == []


@pytest.mark.parametrize("url", ["http://example.com", "http://8.8.8.8:5000", "ftp://dash.example.com"])
def test_enroll_refuses_insecure_transport_before_creating_or_sending_anything(tmp_path, monkeypatch, url):
    fake = FakePortal()
    monkeypatch.setattr(portal.urllib.request, "urlopen", fake)
    sd = tmp_path / "state"
    assert cli.main(["--state-dir", str(sd), "--node-id", "n1", "enroll", "--portal", url, "--code", CODE]) == 2
    assert fake.requests == [] and not (sd / "node.env").exists()


def test_enroll_over_the_tailnet_is_allowed(tmp_path, monkeypatch):
    fake = FakePortal()
    monkeypatch.setattr(portal.urllib.request, "urlopen", fake)
    assert cli.main(["--state-dir", str(tmp_path), "--node-id", "n1", "enroll", "--portal", "http://100.64.0.9:5000", "--code", CODE]) == 0
    assert fake.requests[0].url == "http://100.64.0.9:5000/api/nodes/enroll"


@pytest.mark.parametrize("node_id", ["bad id", "-x", "enroll", "installer", "a" * 64])
def test_enroll_refuses_unusable_node_ids(tmp_path, monkeypatch, capsys, node_id):
    fake = FakePortal()
    monkeypatch.setattr(portal.urllib.request, "urlopen", fake)
    assert cli.main(["--state-dir", str(tmp_path), f"--node-id={node_id}", "enroll", "--portal", PORTAL, "--code", CODE]) == 2
    assert fake.requests == [] and "--node-id" in capsys.readouterr().err


def test_enroll_prints_the_portal_refusal_and_saves_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(portal.urllib.request, "urlopen", FakePortal(error=(401, {"error": "enrollment code is invalid, already used or expired"})))
    assert cli.main(["--state-dir", str(tmp_path), "--node-id", "n1", "enroll", "--portal", PORTAL, "--code", CODE]) == 2
    err = capsys.readouterr().err
    assert "HTTP 401" in err and "already used or expired" in err
    assert not (tmp_path / "node.json").exists()


def test_enroll_distrusts_mismatched_fingerprints(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(portal.urllib.request, "urlopen", FakePortal(answer={"status": "pending", "fingerprints": {"token": "000000000000", "signing_key": "000000000000"}}))
    assert cli.main(["--state-dir", str(tmp_path), "--node-id", "n1", "enroll", "--portal", PORTAL, "--code", CODE]) == 2
    assert "do not match" in capsys.readouterr().err
    assert not (tmp_path / "node.json").exists()


def test_sync_uses_the_saved_portal_and_prints_the_pending_message(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(portal.urllib.request, "urlopen", FakePortal())
    assert cli.main(["--state-dir", str(tmp_path), "--node-id", "node-a", "enroll", "--portal", PORTAL, "--code", CODE]) == 0
    capsys.readouterr()
    pending = FakePortal(error=(403, {"error": "this node is enrolled but waiting for owner approval in the dashboard"}))
    monkeypatch.setattr(portal.urllib.request, "urlopen", pending)
    assert cli.main(["--state-dir", str(tmp_path), "sync"]) == 2
    err = capsys.readouterr().err
    assert "HTTP 403" in err and "waiting for owner approval" in err
    [req] = pending.requests
    assert req.url == f"{PORTAL}/api/nodes/node-a/desired-state" and req.method == "GET"
    assert req.headers["authorization"] == "Bearer " + node_env(tmp_path)["NEBULA_NODE_TOKEN"]


def test_sync_without_a_portal_explains_how_to_get_one(tmp_path, capsys):
    (tmp_path / "node.env").write_text("NEBULA_NODE_TOKEN=t\nNEBULA_NODE_SIGNING_KEY=k\n")
    args = SimpleNamespace(state_dir=str(tmp_path), node_id="n1", portal=None, apply=False, allow_high=False, components_dir=str(cli.ROOT / "components"))
    assert cli.cmd_sync(args) == 2
    assert "enroll" in capsys.readouterr().err


def test_sync_applies_a_signed_document_from_the_saved_portal(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(portal.urllib.request, "urlopen", FakePortal())
    cli.main(["--state-dir", str(tmp_path), "--node-id", "n1", "enroll", "--portal", PORTAL, "--code", CODE])
    key = node_env(tmp_path)["NEBULA_NODE_SIGNING_KEY"]
    import time
    doc = {"node_id": "n1", "revision": 1, "issued_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "components": ["node-identity"], "remove": [], "models": []}
    doc["signature"] = portal.sign(doc, key)
    monkeypatch.setattr(portal.urllib.request, "urlopen", FakePortal(answer=doc))
    capsys.readouterr()
    assert cli.main(["--state-dir", str(tmp_path), "sync"]) == 0
    assert "node-identity" in capsys.readouterr().out


def test_portal_calls_send_an_identifying_user_agent(monkeypatch):
    seen = {}

    class Resp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self, *a): return b"{}"

    def fake(req, timeout=0):
        seen["ua"] = req.get_header("User-agent")
        return Resp()

    monkeypatch.setattr(portal.urllib.request, "urlopen", fake)
    portal._call("https://dash.example.com/api/nodes/enroll", None, {"x": 1})
    assert seen["ua"].startswith("nebula-node/")


def test_enroll_with_no_code_and_no_portal_sends_a_join_request_to_the_default_dashboard(tmp_path, monkeypatch, capsys):
    fake = FakePortal()
    monkeypatch.setattr(portal.urllib.request, "urlopen", fake)
    monkeypatch.setattr(portal, "DEFAULT_PORTAL", PORTAL)
    sd = tmp_path / "state"
    assert cli.main(["--state-dir", str(sd), "--node-id", "node-c", "enroll"]) == 0
    [req] = fake.requests
    assert req.url == f"{PORTAL}/api/nodes/enroll"
    assert req.body["code"] is None and req.body["node_id"] == "node-c"
    assert "waiting for owner approval" in capsys.readouterr().out


def test_enroll_without_any_dashboard_address_says_so_and_changes_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(portal, "DEFAULT_PORTAL", "")
    sd = tmp_path / "state"
    assert cli.main(["--state-dir", str(sd), "--node-id", "node-c", "enroll"]) == 2
    assert "--portal" in capsys.readouterr().err and not sd.exists()


def test_pool_facts_reports_tailnet_ip_and_share_token_only(tmp_path, monkeypatch):
    from nebula_installer import hwscan, shareproxy
    monkeypatch.setattr(hwscan, "_call", lambda run, argv, timeout=20: "100.99.1.2\n")
    shareproxy.write_token(tmp_path, "T" * 40)
    assert cli._pool_facts(tmp_path) == {"tailnet_ip": "100.99.1.2", "share_token": "T" * 40}
    monkeypatch.setattr(hwscan, "_call", lambda run, argv, timeout=20: "")
    assert cli._pool_facts(tmp_path / "empty") == {}


def test_plan_only_sync_shows_the_dashboards_models(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(portal.urllib.request, "urlopen", FakePortal())
    cli.main(["--state-dir", str(tmp_path), "--node-id", "n1", "enroll", "--portal", PORTAL, "--code", CODE])
    key = node_env(tmp_path)["NEBULA_NODE_SIGNING_KEY"]
    import time
    doc = {"node_id": "n1", "revision": 2, "issued_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "components": [], "remove": [],
           "models": ["nomic-embed-text", "qwen2.5-coder:7b", "gpt-5"]}
    doc["signature"] = portal.sign(doc, key)
    monkeypatch.setattr(portal.urllib.request, "urlopen", FakePortal(answer=doc))
    monkeypatch.setattr(cli.models, "installed_tags", lambda *a, **k: {"nomic-embed-text"})
    capsys.readouterr()
    assert cli.main(["--state-dir", str(tmp_path), "sync"]) == 0
    out = capsys.readouterr().out
    assert "ok      model nomic-embed-text" in out and "already here" in out
    assert "pull    model qwen2.5-coder:7b" in out
    assert "skip    model gpt-5" in out and "never pulled" in out
    assert "plan only" in out

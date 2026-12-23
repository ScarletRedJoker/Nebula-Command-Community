"""Node side of dashboard jobs (nebula_installer/jobs.py). No network: portal.claim_job / job_result are replaced."""
import json
import os
import stat
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from nebula_installer import cli, jobs, portal  # noqa: E402

KEY = "k" * 20 + "-signing-key-0123456789abcdef"
TOKEN = "t" * 20 + "-token-value-0123456789abcdef"
NODE = "win-dev"
JOB_ID = "0b7c3f1e-2d4a-4c8b-9e10-5a6b7c8d9e0f"
PORTAL = "https://dash.example.com"


def stamp(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def signed(**over) -> dict:
    now = time.time()
    doc = {"node_id": NODE, "job_id": JOB_ID, "kind": "nebula.selftest", "params": {"message": "hello"}, "issued_at": stamp(now),
           "lease_expires_at": stamp(now + 120)}
    doc.update(over)
    doc["signature"] = portal.sign(doc, KEY)
    return doc


class FakePortal:
    def __init__(self, queue):
        self.queue = list(queue)
        self.results = []

    def claim(self, url, node_id, token):
        assert token == TOKEN
        return {"job": self.queue.pop(0) if self.queue else None}

    def result(self, url, node_id, token, job_id, body):
        assert token == TOKEN
        self.results.append((job_id, body))
        return {"recorded": True}


@pytest.fixture
def fake(monkeypatch):
    def install(*queue):
        fp = FakePortal(queue)
        monkeypatch.setattr(portal, "claim_job", fp.claim)
        monkeypatch.setattr(portal, "job_result", fp.result)
        return fp
    return install


# ── verification ────────────────────────────────────────────────────────────


def test_verify_accepts_a_fresh_signed_job_for_this_node():
    doc = signed()
    assert jobs.verify_job(doc, KEY, NODE, []) is doc


@pytest.mark.parametrize("mutate,reason", [
    (lambda d: d.update(params={"message": "tampered"}), "signature"),
    (lambda d: d.update(signature="0" * 64), "signature"),
])
def test_verify_refuses_tampering(mutate, reason):
    doc = signed()
    mutate(doc)
    with pytest.raises(jobs.JobRefused, match=reason):
        jobs.verify_job(doc, KEY, NODE, [])


def test_verify_refuses_another_nodes_job_stale_and_replayed():
    with pytest.raises(jobs.JobRefused, match="different node"):
        jobs.verify_job(signed(node_id="other"), KEY, NODE, [])
    with pytest.raises(jobs.JobRefused, match="stale"):
        jobs.verify_job(signed(issued_at=stamp(time.time() - 7200)), KEY, NODE, [])
    with pytest.raises(jobs.JobRefused, match="future"):
        jobs.verify_job(signed(issued_at=stamp(time.time() + 900)), KEY, NODE, [])
    with pytest.raises(jobs.JobRefused, match="replay") as exc:
        jobs.verify_job(signed(), KEY, NODE, [JOB_ID])
    assert exc.value.report is False


def test_verify_refuses_without_a_key_or_job_id():
    with pytest.raises(jobs.JobRefused, match="no signing key"):
        jobs.verify_job(signed(), "", NODE, [])
    with pytest.raises(jobs.JobRefused, match="job_id"):
        jobs.verify_job(signed(job_id="../../x"), KEY, NODE, [])


def test_signature_matches_the_dashboard_canonical_form():
    # Same canonical bytes as the dashboard's encoder: sorted keys, no spaces, ASCII escapes.
    doc = {"node_id": NODE, "job_id": JOB_ID, "kind": "nebula.selftest", "params": {"message": "café"}, "issued_at": "2026-12-15T15:00:10Z",
           "lease_expires_at": "2026-12-15T15:02:10Z"}
    assert portal.canonical(doc) == (
        b'{"issued_at":"2026-12-15T15:00:10Z","job_id":"' + JOB_ID.encode() + b'","kind":"nebula.selftest",'
        b'"lease_expires_at":"2026-12-15T15:02:10Z","node_id":"win-dev","params":{"message":"caf\\u00e9"}}'
    )


# ── policy ──────────────────────────────────────────────────────────────────


def test_nothing_is_allowed_until_the_owner_allows_it(tmp_path):
    assert jobs.load_policy(tmp_path)["allowed_kinds"] == []
    jobs.allow_kind(tmp_path, "nebula.selftest")
    assert jobs.load_policy(tmp_path)["allowed_kinds"] == ["nebula.selftest"]
    if os.name == "posix":
        assert stat.S_IMODE(jobs.policy_path(tmp_path).stat().st_mode) == 0o600
    jobs.deny_kind(tmp_path, "nebula.selftest")
    assert jobs.load_policy(tmp_path)["allowed_kinds"] == []
    with pytest.raises(ValueError):
        jobs.allow_kind(tmp_path, "shell.run")


def test_a_damaged_policy_allows_nothing(tmp_path):
    jobs.policy_path(tmp_path).write_text("{not json")
    policy = jobs.load_policy(tmp_path)
    assert policy["allowed_kinds"] == [] and policy["damaged"]
    out = jobs.execute(signed(), policy)
    assert out["status"] == "held" and "damaged" in out["detail"]


def test_execute_holds_unknown_and_unallowed_kinds():
    assert jobs.execute(signed(kind="shell.run"), {"allowed_kinds": ["shell.run"]})["status"] == "held"
    held = jobs.execute(signed(), {"allowed_kinds": []})
    assert held["status"] == "held" and "nebula-install jobs allow nebula.selftest" in held["detail"]


def test_selftest_reports_facts_and_echo():
    out = jobs.execute(signed(), {"allowed_kinds": ["nebula.selftest"]})
    assert out["status"] == "succeeded" and out["exit_code"] == 0
    assert out["result"]["echo"] == "hello" and out["result"]["installer_version"]
    assert set(out["result"]) == {"ok", "platform", "release", "machine", "python", "installer_version", "cpu_count", "clock_utc", "echo"}


# ── one round against a fake portal ─────────────────────────────────────────


def test_run_once_runs_an_allowed_job_and_reports_it(tmp_path, fake):
    jobs.allow_kind(tmp_path, "nebula.selftest")
    fp = fake(signed())
    done = jobs.run_once(tmp_path, PORTAL, NODE, TOKEN, KEY)
    assert done == {"job_id": JOB_ID, "kind": "nebula.selftest", "status": "succeeded", "detail": None}
    (job_id, body), = fp.results
    assert job_id == JOB_ID and body["status"] == "succeeded" and body["result"]["echo"] == "hello"
    events = [json.loads(line)["event"] for line in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert events[-2:] == ["job_start", "job_end"]
    assert "hello" not in (tmp_path / "audit.jsonl").read_text()  # params stay out of the audit log


def test_run_once_never_runs_the_same_job_twice(tmp_path, fake):
    jobs.allow_kind(tmp_path, "nebula.selftest")
    fp = fake(signed(), signed())
    jobs.run_once(tmp_path, PORTAL, NODE, TOKEN, KEY)
    again = jobs.run_once(tmp_path, PORTAL, NODE, TOKEN, KEY)
    assert again["status"] == "refused" and "replay" in again["detail"]
    assert len(fp.results) == 1


def test_run_once_reports_a_bad_signature_as_held_and_runs_nothing(tmp_path, fake):
    jobs.allow_kind(tmp_path, "nebula.selftest")
    doc = signed()
    doc["params"] = {"message": "swapped"}
    fp = fake(doc)
    done = jobs.run_once(tmp_path, PORTAL, NODE, TOKEN, KEY)
    assert done["status"] == "refused"
    (job_id, body), = fp.results
    assert body["status"] == "held" and "signature" in body["detail"]


def test_run_once_holds_a_job_the_owner_did_not_allow(tmp_path, fake):
    fp = fake(signed())
    done = jobs.run_once(tmp_path, PORTAL, NODE, TOKEN, KEY)
    assert done["status"] == "held"
    assert fp.results[0][1]["status"] == "held"


def test_run_once_with_nothing_queued(tmp_path, fake):
    fake()
    assert jobs.run_once(tmp_path, PORTAL, NODE, TOKEN, KEY) is None


def test_poll_backs_off_while_the_portal_is_down(tmp_path, monkeypatch):
    def down(*a):
        raise portal.PortalError("portal request failed (URLError)")
    monkeypatch.setattr(portal, "claim_job", down)
    slept = []
    jobs.poll(tmp_path, PORTAL, NODE, TOKEN, KEY, interval=10, max_rounds=4, log=lambda m: None, sleep=slept.append)
    assert slept == [20, 40, 80, 160]


# ── codex.exec (phase 2: the dashboard does not queue it yet) ────────────────


def test_codex_command_needs_a_listed_workspace_and_a_safe_sandbox(tmp_path, monkeypatch):
    monkeypatch.setattr(jobs.shutil, "which", lambda b: "/usr/local/bin/codex")
    policy = {"codex": {"workspaces": {"wolfborn": str(tmp_path)}}}
    argv = jobs.codex_exec_command({"prompt": "-list the build steps", "workspace": "wolfborn"}, policy, "/tmp/out.txt")
    assert argv == ["/usr/local/bin/codex", "exec", "--json", "--sandbox", "read-only", "--cd", str(tmp_path), "--skip-git-repo-check",
                    "--output-last-message", "/tmp/out.txt", "--", "-list the build steps"]
    for bad in ({"prompt": "x", "workspace": "other"}, {"prompt": "x", "workspace": "wolfborn", "sandbox": "danger-full-access"},
                {"prompt": "", "workspace": "wolfborn"}, {"prompt": "x", "workspace": "../wolfborn"}):
        with pytest.raises(ValueError):
            jobs.codex_exec_command(bad, policy, "/tmp/out.txt")


def test_codex_job_runs_the_cli_in_the_workspace(tmp_path, monkeypatch):
    if os.name != "posix":
        pytest.skip("fake codex is a POSIX script")
    work = tmp_path / "work"
    work.mkdir()
    fake_codex = tmp_path / "codex"
    fake_codex.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "a = sys.argv\n"
        "open(a[a.index('--output-last-message') + 1], 'w').write('done in ' + a[a.index('--cd') + 1])\n"
        "print('{\"type\":\"thread.started\"}')\n"
        "print('{\"type\":\"turn.completed\"}')\n"
    )
    fake_codex.chmod(0o755)
    state = tmp_path / "state"
    jobs.allow_kind(state, "codex.exec")
    jobs.set_workspace(state, "wolfborn", str(work))
    policy = jobs.load_policy(state)
    policy["codex"]["binary"] = str(fake_codex)
    out = jobs.execute(signed(kind="codex.exec", params={"prompt": "hi", "workspace": "wolfborn"}), policy)
    assert out["status"] == "succeeded", out
    assert out["result"] == {"last_message": f"done in {work.resolve()}", "events": 2}


def test_codex_job_is_held_when_codex_is_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(jobs.shutil, "which", lambda b: None)
    policy = {"allowed_kinds": ["codex.exec"], "codex": {"workspaces": {"w": str(tmp_path)}}}
    out = jobs.execute(signed(kind="codex.exec", params={"prompt": "hi", "workspace": "w"}), policy)
    assert out["status"] == "held" and "not installed" in out["detail"]


# ── CLI ─────────────────────────────────────────────────────────────────────


def test_cli_allow_list_and_run_once(tmp_path, fake, capsys):
    (tmp_path / "node.env").write_text(f"NEBULA_NODE_ID={NODE}\nNEBULA_NODE_TOKEN={TOKEN}\nNEBULA_NODE_SIGNING_KEY={KEY}\n")
    (tmp_path / "node.json").write_text(json.dumps({"portal": PORTAL}))
    assert cli.main(["--state-dir", str(tmp_path), "jobs", "allow", "nebula.selftest"]) == 0
    assert cli.main(["--state-dir", str(tmp_path), "jobs", "allow", "shell.run"]) == 2
    cli.main(["--state-dir", str(tmp_path), "jobs", "list"])
    assert "allowed  nebula.selftest" in capsys.readouterr().out
    fp = fake(signed())
    assert cli.main(["--state-dir", str(tmp_path), "jobs", "run-once"]) == 0
    assert fp.results[0][1]["status"] == "succeeded"
    assert cli.main(["--state-dir", str(tmp_path), "jobs", "run-once"]) == 0
    assert "no job waiting" in capsys.readouterr().out


def test_cli_run_once_needs_an_enrolled_node(tmp_path, capsys):
    assert cli.main(["--state-dir", str(tmp_path), "jobs", "run-once"]) == 2
    assert "enroll" in capsys.readouterr().err

import json
import os
import stat
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from nebula_installer import cli, doctor, models, portal  # noqa: E402
from nebula_installer.engine import Held, apply  # noqa: E402
from nebula_installer.executor import Context  # noqa: E402
from nebula_installer.manifest import ManifestError, load_components, parse_component  # noqa: E402
from nebula_installer.planner import plan  # noqa: E402
from nebula_installer.secretsgen import ensure_env  # noqa: E402
from nebula_installer.state import State, StateLocked  # noqa: E402


def comp(cid, **kw):
    return {"id": cid, "version": "1", **kw}


def write_manifests(d: Path, *items):
    d.mkdir(parents=True, exist_ok=True)
    for it in items:
        (d / f"{it['id']}.json").write_text(json.dumps(it))
    return load_components(d)


# ---- manifests -------------------------------------------------------------
def test_manifest_rejects_shell_string_and_bad_id():
    with pytest.raises(ManifestError):
        parse_component(comp("ok", steps=[{"type": "run", "argv": "rm -rf /"}]))
    with pytest.raises(ManifestError):
        parse_component(comp("Bad Id"))
    with pytest.raises(ManifestError):
        parse_component(comp("ok", steps=[{"type": "shell", "cmd": "x"}]))


def test_unknown_dependency_and_cycle(tmp_path):
    with pytest.raises(ManifestError, match="unknown component"):
        write_manifests(tmp_path / "a", comp("aa", depends_on=["zz"]))
    with pytest.raises(ManifestError, match="cycle"):
        write_manifests(tmp_path / "b", comp("aa", depends_on=["bb"]), comp("bb", depends_on=["aa"]))


def test_shipped_manifests_load():
    assert {"node-identity", "share-proxy-windows", "link-windows"} <= set(load_components(Path(cli.ROOT / "components")))


# ---- planner ---------------------------------------------------------------
def test_install_then_noop_then_update_on_digest_change(tmp_path):
    comps = write_manifests(tmp_path / "c", comp("base"), comp("app", depends_on=["base"], steps=[{"type": "ensure_dir", "path": str(tmp_path / "x")}]))
    state = State(tmp_path / "s")
    acts = plan(comps, state, ["app"])
    assert [(a.kind, a.component) for a in acts] == [("install", "base"), ("install", "app")]
    with state:
        apply(comps, state, acts, Context(vars={}, dry_run=False))
    assert all(a.kind == "noop" for a in plan(comps, State(tmp_path / "s"), ["app"]))
    changed = write_manifests(tmp_path / "c2", comp("base"), comp("app", depends_on=["base"], steps=[{"type": "ensure_dir", "path": str(tmp_path / "y")}]))
    kinds = {a.component: a for a in plan(changed, State(tmp_path / "s"), ["app"])}
    assert kinds["app"].kind == "update" and kinds["app"].risk == "medium" and kinds["base"].kind == "noop"


def test_port_clash_is_refused(tmp_path):
    comps = write_manifests(tmp_path / "c", comp("one", ports=[9000]), comp("two", ports=[9000]))
    with pytest.raises(ManifestError, match="port 9000"):
        plan(comps, State(tmp_path / "s"), ["one", "two"])


def test_remove_is_high_risk_held_and_blocked_by_dependents(tmp_path):
    comps = write_manifests(tmp_path / "c", comp("base"), comp("app", depends_on=["base"]))
    state = State(tmp_path / "s")
    with state:
        apply(comps, state, plan(comps, state, ["app"]), Context(vars={}, dry_run=False))
    with pytest.raises(ManifestError, match="still needed by app"):
        plan(comps, state, [], ["base"])
    acts = plan(comps, state, [], ["app"])  # removing app must NOT pull base into the removal
    assert [(a.kind, a.component, a.risk) for a in acts] == [("remove", "app", "high")]
    with state, pytest.raises(Held):
        apply(comps, state, acts, Context(vars={}, dry_run=False), allow_high=False)
    assert "app" in State(tmp_path / "s").components
    with state:
        apply(comps, state, acts, Context(vars={}, dry_run=False), allow_high=True)
    assert "app" not in State(tmp_path / "s").components


# ---- engine ----------------------------------------------------------------
def test_dry_run_touches_nothing(tmp_path):
    target = tmp_path / "out" / "f.txt"
    comps = write_manifests(tmp_path / "c", comp("wr", steps=[{"type": "write_file", "path": str(target), "content": "x"}]))
    state = State(tmp_path / "s")
    with state:
        apply(comps, state, plan(comps, state, ["wr"]), Context(vars={}, dry_run=True))
    assert not target.exists() and not (tmp_path / "s" / "state.json").exists()


def test_failed_step_stops_the_run_and_records_nothing_for_it(tmp_path):
    comps = write_manifests(tmp_path / "c", comp("good"), comp("bad", steps=[{"type": "run", "argv": [sys.executable, "-c", "import sys; sys.exit(3)"]}]), comp("after", depends_on=["bad"]))
    state = State(tmp_path / "s")
    with state:
        results = apply(comps, state, plan(comps, state, ["good", "after"]), Context(vars={}, dry_run=False))
    assert [(r["component"], r["ok"]) for r in results] == [("good", True), ("bad", False)]  # stops at the failure; 'after' never runs
    assert "good" in State(tmp_path / "s").components  # progress before the failure is kept, so a rerun resumes
    saved = State(tmp_path / "s").components
    assert "bad" not in saved and "after" not in saved


def test_missing_required_program_fails_cleanly(tmp_path):
    comps = write_manifests(tmp_path / "c", comp("needs", requires=["definitely-not-a-real-binary"]))
    state = State(tmp_path / "s")
    with state:
        res = apply(comps, state, plan(comps, state, ["needs"]), Context(vars={}, dry_run=False))
    assert not res[0]["ok"] and "not on PATH" in res[0]["error"]


def test_unknown_template_variable_fails(tmp_path):
    comps = write_manifests(tmp_path / "c", comp("tp", steps=[{"type": "ensure_dir", "path": "{{nope}}"}]))
    state = State(tmp_path / "s")
    with state:
        res = apply(comps, state, plan(comps, state, ["tp"]), Context(vars={}, dry_run=False))
    assert not res[0]["ok"]


def test_lock_prevents_concurrent_runs(tmp_path):
    with State(tmp_path / "s"):
        with pytest.raises(StateLocked):
            State(tmp_path / "s").__enter__()


# ---- secrets ---------------------------------------------------------------
def test_env_file_is_0600_preserves_secrets_and_never_returns_values(tmp_path):
    path = tmp_path / "e" / "node.env"
    first = ensure_env(path, ["TOKEN"], {"NODE": "n1"})
    mode = stat.S_IMODE(path.stat().st_mode)
    assert mode == 0o600
    value = dict(line.split("=", 1) for line in path.read_text().splitlines())["TOKEN"]
    assert len(value) >= 32 and value not in json.dumps(first)
    second = ensure_env(path, ["TOKEN", "EXTRA"], {"NODE": "changed"})
    assert dict(line.split("=", 1) for line in path.read_text().splitlines())["TOKEN"] == value  # not rotated
    assert second["TOKEN"] == first["TOKEN"] and "NODE" in second
    assert dict(line.split("=", 1) for line in path.read_text().splitlines())["NODE"] == "n1"  # fixed values only fill gaps


# ---- portal ----------------------------------------------------------------
def signed(rev=2, age=0, key="k"):
    p = {"revision": rev, "issued_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - age)), "components": ["node-identity"], "remove": []}
    p["signature"] = portal.sign(p, key)
    return p


def test_portal_accepts_good_and_rejects_tamper_stale_replay():
    portal.verify(signed(), "k", last_revision=1)
    with pytest.raises(portal.PortalError, match="signature"):
        portal.verify(signed(key="other"), "k", 1)
    tampered = signed()
    tampered["components"] = ["something-else"]
    with pytest.raises(portal.PortalError, match="signature"):
        portal.verify(tampered, "k", 1)
    with pytest.raises(portal.PortalError, match="stale"):
        portal.verify(signed(age=7200), "k", 1)
    with pytest.raises(portal.PortalError, match="replay"):
        portal.verify(signed(rev=1), "k", 1)


@pytest.mark.parametrize("url,ok", [("https://dash.example.com", True), ("http://127.0.0.1:3000", True), ("http://100.64.0.9:3000", True), ("http://localhost:5000", True), ("http://example.com", False), ("http://8.8.8.8", False), ("ftp://x", False)])
def test_portal_url_policy(url, ok):
    if ok:
        portal.check_portal_url(url)
    else:
        with pytest.raises(portal.PortalError):
            portal.check_portal_url(url)


# ---- models and hardware ---------------------------------------------------
def test_model_selection_by_vram_and_plan(tmp_path):
    ms = models.load_models(cli.ROOT / "models" / "models.json")
    assert [m.tag for m in models.select(ms, 12288)] == ["llama3.2:3b", "gemma4:12b"]
    assert [m.tag for m in models.select(ms, 6000)] == ["llama3.2:3b"]
    assert models.select(ms, 0) == []
    steps = models.plan_models(models.select(ms, 12288), {"llama3.2:3b"})
    assert [(s["tag"], s["action"]) for s in steps] == [("llama3.2:3b", "noop"), ("gemma4:12b", "pull")]
    assert models.plan_models(models.select(ms, 12288), None)[0]["action"] == "unknown"  # unreachable Ollama is not "nothing installed"


def test_gpu_profile_parses_nvidia_smi(monkeypatch):
    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/usr/bin/nvidia-smi")
    fake = lambda *a, **k: SimpleNamespace(returncode=0, stdout="0, NVIDIA GeForce RTX 3060, 12288, 1024\n")
    assert doctor.gpu_profile(run=fake) == [{"index": 0, "name": "NVIDIA GeForce RTX 3060", "vram_total_mb": 12288, "vram_used_mb": 1024}]
    monkeypatch.setattr(doctor.shutil, "which", lambda _: None)
    assert doctor.gpu_profile() == []


# ---- cli end to end --------------------------------------------------------
def test_cli_init_apply_twice_status(tmp_path, capsys):
    sd = str(tmp_path / "state")
    assert cli.main(["--state-dir", sd, "--node-id", "test-node", "init"]) == 0
    out = capsys.readouterr().out
    node_env = Path(sd) / "node.env"
    secret = [l.split("=", 1)[1] for l in node_env.read_text().splitlines() if l.startswith("NEBULA_NODE_TOKEN")][0]
    assert secret not in out and stat.S_IMODE(node_env.stat().st_mode) == 0o600
    assert cli.main(["--state-dir", sd, "--node-id", "test-node", "apply", "--components", "node-identity"]) == 0
    capsys.readouterr()
    assert cli.main(["--state-dir", sd, "plan", "--components", "node-identity"]) == 0
    assert "noop" in capsys.readouterr().out  # second run changes nothing
    assert [l for l in node_env.read_text().splitlines() if l.startswith("NEBULA_NODE_TOKEN")][0].split("=", 1)[1] == secret  # apply kept the init-time secret
    assert cli.main(["--state-dir", sd, "apply", "--remove", "node-identity"]) == 3  # held without --allow-high
    assert (Path(sd) / "audit.jsonl").exists()


def test_issued_at_is_read_as_utc_even_under_daylight_saving(monkeypatch):
    stamp = "2026-07-15T12:00:00Z"
    expected = 1784116800.0  # 2026-07-15T12:00:00Z
    for tz in ("UTC", "America/Chicago", "Europe/Berlin"):
        monkeypatch.setenv("TZ", tz)
        time.tzset()
        assert portal._epoch(stamp) == expected, tz
    monkeypatch.delenv("TZ")
    time.tzset()


def test_fresh_document_is_accepted_under_daylight_saving(monkeypatch):
    monkeypatch.setenv("TZ", "America/Chicago")
    time.tzset()
    try:
        now = 1784116800.0
        p = {"revision": 2, "issued_at": "2026-07-15T12:00:00Z", "components": [], "remove": []}
        p["signature"] = portal.sign(p, "k")
        portal.verify(p, "k", 1, now=now + 60)
    finally:
        monkeypatch.delenv("TZ")
        time.tzset()


def test_empty_key_is_refused():
    with pytest.raises(portal.PortalError, match="no signing key"):
        portal.verify(signed(key=""), "", 1)
    with pytest.raises(portal.PortalError, match="no signing key"):
        portal.verify(signed(), "   ", 1)


def test_document_for_another_node_is_refused():
    p = {"node_id": "node-a", "revision": 2, "issued_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "components": [], "remove": []}
    p["signature"] = portal.sign(p, "k")
    portal.verify(p, "k", 1, node_id="node-a")
    with pytest.raises(portal.PortalError, match="different node"):
        portal.verify(p, "k", 1, node_id="node-b")


def test_sync_without_identity_or_keys_exits_cleanly(tmp_path, capsys):
    args = SimpleNamespace(state_dir=str(tmp_path), node_id="n1", portal="https://dash.example.com", apply=False, allow_high=False)
    assert cli.cmd_sync(args) == 2
    assert "nebula-install init" in capsys.readouterr().err
    (tmp_path / "node.env").write_text("NEBULA_NODE_TOKEN=t\nNEBULA_NODE_SIGNING_KEY=\n")
    assert cli.cmd_sync(args) == 2
    assert "NEBULA_NODE_SIGNING_KEY" in capsys.readouterr().err

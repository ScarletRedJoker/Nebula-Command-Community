"""Contributor-node setup: hardware scan, feature choice, owner consent, share gate, Windows steps and unattended setup."""
import json
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from nebula_installer import cli, consent, features, hwscan, nodesteps, platformx, setup, shareproxy  # noqa: E402
from nebula_installer.executor import Context, StepError, run_steps  # noqa: E402
from nebula_installer.manifest import ManifestError, load_components, parse_component  # noqa: E402
from nebula_installer.nodeconfig import ConfigError, ShareLimits, in_schedule, load_config, read_secret, suggested_limits, validate_share  # noqa: E402
from nebula_installer.planner import plan  # noqa: E402
from nebula_installer.state import State  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "s" * 40


def proc(stdout="", rc=0, stderr=""):
    return subprocess.CompletedProcess([], rc, stdout, stderr)


def windows_report(vram=8192, ram=32768, tailscale_ip="", software=None):
    gpus = [{"vendor": "nvidia", "index": 0, "name": "NVIDIA GeForce RTX 3070", "vram_total_mb": vram, "vram_used_mb": 900, "vram_exact": True}] if vram else []
    return {"schema": 1, "os": {"system": "windows", "caption": "Microsoft Windows 11 Pro", "build": 22631, "release": "11", "machine": "AMD64", "hostname": "MY-PC"},
            "cpu": {"name": "AMD Example CPU", "physical_cores": 8, "logical_cores": 16}, "ram_mb": ram, "disk_free_mb": 400000,
            "gpus": gpus, "software": software if software is not None else {"winget": "1.9"}, "network": {"tailscale_ip": tailscale_ip}}


# ---- hardware scan --------------------------------------------------------------------------------------------------------------
def test_parse_nvidia_smi_reads_vram_driver_and_compute_capability():
    [gpu] = hwscan.parse_nvidia_smi("0, NVIDIA GeForce RTX 3070, 8192, 512, 560.94, 8.6, 3\n")
    assert gpu == {"vendor": "nvidia", "index": 0, "name": "NVIDIA GeForce RTX 3070", "vram_total_mb": 8192, "vram_used_mb": 512,
                   "vram_exact": True, "driver": "560.94", "compute_capability": "8.6", "utilization_pct": 3}
    assert hwscan.parse_nvidia_smi("garbage\n") == []


def test_windows_video_controller_list_marks_vram_inexact_and_skips_basic_display():
    items = [{"Name": "NVIDIA GeForce RTX 3070", "AdapterRAM": 4293918720, "DriverVersion": "32.0.15.6094"},
             {"Name": "Microsoft Basic Display Adapter", "AdapterRAM": 0},
             {"Name": "Microsoft Hyper-V Video", "AdapterRAM": 0}]
    [gpu] = hwscan.parse_win_video_controllers(items)
    assert gpu["vendor"] == "nvidia" and gpu["vram_exact"] is False and gpu["vram_total_mb"] == 4095
    merged = hwscan.merge_gpus(hwscan.parse_nvidia_smi("0, NVIDIA GeForce RTX 3070, 8192, 0, 560.94, 8.6, 0"),
                               hwscan.parse_win_video_controllers(items + [{"Name": "AMD Radeon(TM) Graphics", "AdapterRAM": 536870912}]))
    assert [g["name"] for g in merged] == ["NVIDIA GeForce RTX 3070", "AMD Radeon(TM) Graphics"] and merged[0]["vram_exact"]


def test_tailscale_ip_parser_only_accepts_the_tailnet_range():
    assert hwscan.parse_tailscale_ip("100.101.7.9\n") == "100.101.7.9"
    assert hwscan.parse_tailscale_ip("203.0.113.4\n100.200.1.1\n") == ""


def test_scan_on_windows_uses_cim_and_nvidia_smi(tmp_path):
    answers = {
        "nvidia-smi --query-gpu": "0, NVIDIA GeForce RTX 3070, 8192, 512, 560.94, 8.6, 3\n",
        "Win32_VideoController": json.dumps({"Name": "NVIDIA GeForce RTX 3070", "AdapterRAM": 4293918720, "DriverVersion": "x"}),
        "Win32_ComputerSystem": json.dumps({"TotalPhysicalMemory": 34359738368}),
        "Win32_Processor": json.dumps({"Name": "AMD Example CPU ", "NumberOfCores": 8, "NumberOfLogicalProcessors": 16}),
        "Win32_OperatingSystem": json.dumps({"Caption": "Microsoft Windows 11 Pro", "BuildNumber": "22631"}),
        "tailscale ip": "100.88.1.2\n", "tailscale version": "1.76.6\n", "ollama --version": "ollama version is 0.12.3\n",
    }

    def run(argv, **kw):
        text = " ".join(argv)
        return proc(next((v for k, v in answers.items() if k in text), ""))

    present = {"nvidia-smi", "tailscale", "ollama", "powershell"}
    report = hwscan.scan(run=run, which=lambda p: p if p in present else None, disk_path=tmp_path, osname="windows")
    assert report["ram_mb"] == 32768 and report["cpu"]["name"] == "AMD Example CPU" and report["cpu"]["physical_cores"] == 8
    assert report["os"]["build"] == 22631 and report["gpus"][0]["vram_total_mb"] == 8192 and len(report["gpus"]) == 1
    assert report["software"]["ollama"] == "0.12.3" and report["network"]["tailscale_ip"] == "100.88.1.2"
    assert any("RTX 3070" in line for line in hwscan.summary_lines(report))


def test_scan_survives_missing_programs(tmp_path):
    def run(argv, **kw):
        raise FileNotFoundError(argv[0])
    report = hwscan.scan(run=run, which=lambda p: None, disk_path=tmp_path, osname="windows")
    assert report["gpus"] == [] and report["ram_mb"] == 0 and report["software"] == {}


def test_scan_ignores_the_store_python_placeholder_and_finds_py(tmp_path):
    def run(argv, **kw):
        if argv[0] == "python":  # the WindowsApps alias: prints a hint and exits 9009
            return SimpleNamespace(returncode=9009, stdout="", stderr="Python was not found")
        return proc("Python 3.13.1\n" if argv[:2] == ["py", "-3"] else "")

    present = {"python", "py"}
    report = hwscan.scan(run=run, which=lambda p: p if p in present else None, disk_path=tmp_path, osname="windows")
    assert report["software"]["python"] == "3.13.1"
    only_stub = hwscan.scan(run=run, which=lambda p: p if p == "python" else None, disk_path=tmp_path, osname="windows")
    assert "python" not in only_stub["software"]


def test_doctor_reads_memory_without_proc_meminfo(monkeypatch):
    from nebula_installer import doctor
    monkeypatch.setattr(doctor, "memory_mb", lambda *a, **k: 0)
    monkeypatch.setattr(doctor, "gpu_profile", lambda *a, **k: [])
    monkeypatch.setattr(hwscan, "memory_mb", lambda *a, **k: 32677)
    assert doctor.profile()["ram_mb"] == 32677


# ---- features -------------------------------------------------------------------------------------------------------------------
FEATS = features.load_features(ROOT / "features" / "node-features.json")


def test_every_feature_component_exists_and_is_for_that_platform():
    comps = load_components(ROOT / "components")
    for feat in FEATS.values():
        for system, ids in feat.components.items():
            for cid in ids:
                assert cid in comps, f"{feat.id} -> {cid}"
                assert not comps[cid].platforms or system in comps[cid].platforms


def test_gaming_desktop_gets_everything_available_by_default():
    choices = features.evaluate(FEATS, windows_report())
    by_id = {c.feature.id: c for c in choices}
    assert features.defaults(choices) == ["join", "ollama", "share", "link", "models"]  # Tailscale is optional now: the link connects out
    assert not by_id["split-worker"].can_install and "Linux only" in by_id["split-worker"].reason
    assert not by_id["tasks"].can_install
    ids, errors = features.resolve(choices, ["link"])  # picking the link pulls in what it needs: no Tailscale
    assert errors == [] and ids == ["join", "ollama", "share", "link"]
    assert features.components_for(choices, ids) == ["node-identity", "ollama-windows", "share-proxy-windows", "link-windows"]


def test_no_gpu_means_no_sharing_and_a_clear_reason():
    choices = features.evaluate(FEATS, windows_report(vram=0))
    by_id = {c.feature.id: c for c in choices}
    assert not by_id["share"].can_install and "graphics card" in by_id["share"].reason
    _, errors = features.resolve(choices, ["share"])
    assert errors and "Share AI compute" in errors[0]


def test_already_installed_programs_are_noted_not_reinstalled():
    choices = features.evaluate(FEATS, windows_report(software={"ollama": "0.12.3", "tailscale": "1.76"}))
    by_id = {c.feature.id: c for c in choices}
    assert by_id["ollama"].already_present and by_id["ollama"].can_install and "already installed" in by_id["ollama"].reason


# ---- config ---------------------------------------------------------------------------------------------------------------------
def test_config_refuses_secrets_and_unknown_keys(tmp_path):
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"portal": "https://x", "share_token": "abc"}), encoding="utf-8")
    with pytest.raises(ConfigError, match="share_token_file"):
        load_config(cfg)
    cfg.write_text(json.dumps({"portal": "https://x", "secrets": {"share_token": "abc"}}), encoding="utf-8")
    with pytest.raises(ConfigError, match="only name files"):
        load_config(cfg)
    cfg.write_text(json.dumps({"portal": "https://x", "colour": "red"}), encoding="utf-8")
    with pytest.raises(ConfigError, match="colour"):
        load_config(cfg)


def test_secrets_come_from_env_first_then_files(tmp_path):
    f = tmp_path / "code.txt"
    f.write_text("\ufeffCODE-FROM-FILE\r\n", encoding="utf-8")
    cfg = SimpleNamespace(secrets={"enroll_code_file": str(f)})
    assert read_secret("enroll_code", cfg, env={}) == "CODE-FROM-FILE"
    assert read_secret("enroll_code", cfg, env={"NEBULA_ENROLL_CODE": " ENV "}) == "ENV"


def test_share_limits_validation_and_schedule():
    lim = validate_share({"max_vram_mb": 6144, "schedule": [{"days": "fri-sun", "start": "22:00", "end": "08:00"}]})
    assert lim.max_vram_mb == 6144
    assert in_schedule(lim.schedule, 4, 23 * 60)  # Friday 23:00
    assert in_schedule(lim.schedule, 0, 7 * 60)  # Monday 07:00, carried over from Sunday night
    assert not in_schedule(lim.schedule, 2, 23 * 60)  # Wednesday
    for bad in ({"max_parallel_jobs": 0}, {"upstream": "http://203.0.113.5:11434"}, {"keep_alive": "-1"}, {"nonsense": 1}, {"pause_when_busy": "yes"}):
        with pytest.raises(ConfigError):
            validate_share(bad)
    assert suggested_limits(windows_report()).max_vram_mb == 6144  # 8 GB card: room for a 7B model, 2 GB left for the owner
    assert suggested_limits(windows_report(vram=12288)).max_vram_mb == 10240
    assert suggested_limits(windows_report(vram=6144)).max_vram_mb == 4096


# ---- owner consent and sync ---------------------------------------------------------------------------------------------------
def test_consent_filters_desired_components_including_dependencies(tmp_path):
    comps = {c.id: c for c in [parse_component({"id": "base", "version": "1"}), parse_component({"id": "extra", "version": "1", "depends_on": ["base"]}),
                               parse_component({"id": "share", "version": "1", "depends_on": ["base"]})]}
    allowed, held = consent.filter_desired(comps, ["share", "extra"], {"allowed_components": ["base", "share"]})
    assert allowed == ["share"] and held == ["extra"]
    assert consent.filter_desired(comps, ["extra"], None) == (["extra"], [])
    (tmp_path / "consent.json").write_text("{not json", encoding="utf-8")
    assert consent.load(tmp_path)["allowed_components"] == []


def test_sync_holds_components_the_owner_did_not_choose(tmp_path, monkeypatch, capsys):
    sd = tmp_path / "state"
    sd.mkdir()
    (sd / "node.env").write_text("NEBULA_NODE_ID=my-pc\nNEBULA_NODE_TOKEN=t\nNEBULA_NODE_SIGNING_KEY=k\n", encoding="utf-8")
    (sd / "node.json").write_text(json.dumps({"portal": "https://p.example"}), encoding="utf-8")
    consent.save(sd, ["join"], ["node-identity"], {})
    reports = []
    monkeypatch.setattr(cli.portal, "fetch_desired", lambda *a: {"revision": 5, "components": ["node-identity", "share-proxy-linux"], "remove": []})
    monkeypatch.setattr(cli.portal, "verify", lambda *a, **k: None)
    monkeypatch.setattr(cli.portal, "report", lambda portal, node, token, body: reports.append(body))
    monkeypatch.setattr(cli.platformx, "system", lambda: "linux")
    assert cli.main(["--state-dir", str(sd), "sync", "--apply"]) == 0
    out = capsys.readouterr().out
    assert "held    share-proxy-linux" in out and "not allowed by this machine's owner" in out
    assert reports[-1]["not_allowed"] == ["share-proxy-linux"] and reports[-1]["status"] == "ok"
    assert "share-proxy-linux" not in State(sd).components


def test_planner_refuses_components_for_another_platform(tmp_path):
    comps = load_components(ROOT / "components")
    with pytest.raises(ManifestError, match="not for windows: share-proxy-linux"):
        plan(comps, State(tmp_path), ["share-proxy-linux"], system="windows")
    assert plan(comps, State(tmp_path), ["share-proxy-windows"], system="windows")


def test_run_step_expands_the_installer_command(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: calls.append(argv) or proc())
    comp = parse_component({"id": "xx", "version": "1", "steps": [{"type": "run", "argv": ["@nebula", "--state-dir", "{{state_dir}}", "step", "y"]}]})
    run_steps(comp, comp.steps, Context(vars={"state_dir": "/s"}, dry_run=False, self_cmd=("C:/Program Files/NebulaNode/nebula-node.exe",)))
    assert calls == [["C:/Program Files/NebulaNode/nebula-node.exe", "--state-dir", "/s", "step", "y"]]
    with pytest.raises(StepError):
        run_steps(comp, comp.steps, Context(vars={"state_dir": "/s"}, dry_run=False))


# ---- share gate policy ----------------------------------------------------------------------------------------------------------
TAGS = [{"name": "llama3.2:3b", "size": 2 * 1024 ** 3}, {"name": "gemma4:12b", "size": 8 * 1024 ** 3}, {"name": "private-model:latest", "size": 1024 ** 3}]


def gate(**limits):
    return shareproxy.Gate(ShareLimits(**{"max_vram_mb": 6144, **limits}), TOKEN)


def test_gate_needs_a_long_token_and_compares_it_exactly():
    with pytest.raises(ValueError):
        shareproxy.Gate(ShareLimits(), "short")
    g = gate()
    assert g.authorized("Bearer " + TOKEN) and not g.authorized("Bearer " + TOKEN[:-1] + "x") and not g.authorized(None)


def test_gate_routes_only_inference_and_listing():
    assert shareproxy.Gate.route("POST", "/api/chat") == "inference"
    assert shareproxy.Gate.route("GET", "/api/tags") == "listing"
    assert shareproxy.Gate.route("GET", "/api/ps") == "listing"
    for method, path in (("POST", "/api/pull"), ("DELETE", "/api/delete"), ("POST", "/api/create"), ("POST", "/api/copy"), ("POST", "/api/push"), ("POST", "/api/ps")):
        assert shareproxy.Gate.route(method, path) == ""


def test_gate_shares_only_allowed_models_that_fit():
    g = gate()
    assert [m["name"] for m in g.shared_models(TAGS)] == ["llama3.2:3b", "private-model:latest"]
    assert g.model_allowed("gemma4:12b", TAGS) == (False, "this model is not shared by the machine's owner")
    assert g.model_allowed("missing:7b", TAGS)[0] is False
    g2 = gate(allowed_models=["llama3.2"])
    assert [m["name"] for m in g2.shared_models(TAGS)] == ["llama3.2:3b"]
    assert g2.model_allowed("private-model", TAGS)[0] is False


def test_gate_clamps_context_output_threads_and_keep_alive():
    g = gate(max_ctx=8192, max_predict=1024, max_cpu_threads=4, keep_alive="2m")
    body = g.rewrite("/api/chat", {"model": "m", "options": {"num_ctx": 131072, "num_predict": -1, "num_thread": 32, "temperature": 0.2}, "keep_alive": -1})
    assert body["options"] == {"num_ctx": 8192, "num_predict": 1024, "num_thread": 4, "temperature": 0.2} and body["keep_alive"] == "2m"
    assert g.rewrite("/api/generate", {"model": "m", "options": {"num_ctx": 2048}})["options"]["num_ctx"] == 2048
    v1 = g.rewrite("/v1/chat/completions", {"model": "m", "max_tokens": 99999, "max_completion_tokens": 5})
    assert v1["max_tokens"] == 1024 and v1["max_completion_tokens"] == 5
    assert g.rewrite("/v1/chat/completions", {"model": "m"})["max_tokens"] == 1024


def test_gate_pauses_for_owner_schedule_and_busy_machine(tmp_path):
    clock = [1000.0]
    g = shareproxy.Gate(ShareLimits(schedule=[{"days": "mon-fri", "start": "09:00", "end": "17:00"}], busy_processes=["UnrealEditor.exe"]),
                        TOKEN, tmp_path, clock=lambda: clock[0], now=lambda: datetime(2026, 12, 14, 10, 0))  # a Monday
    assert g.pause_reason() == ""
    assert shareproxy.check_busy(g, 0, processes=lambda: {"unrealeditor.exe"}, util=lambda: 0).startswith("the machine's owner is using")
    assert "unrealeditor.exe" in g.pause_reason()
    clock[0] += 5 * 60 + 1
    assert g.pause_reason() == ""
    assert shareproxy.check_busy(g, 1, processes=set, util=lambda: 95) == ""  # our own request is running: not "busy"
    assert "GPU is busy" in shareproxy.check_busy(g, 0, processes=set, util=lambda: 95)
    clock[0] += 3600
    (tmp_path / "share").mkdir()
    (tmp_path / "share" / "paused").write_text("x", encoding="utf-8")
    assert "paused by the machine's owner" in g.pause_reason()
    g.now = lambda: datetime(2026, 12, 19, 10, 0)  # Saturday
    (tmp_path / "share" / "paused").unlink()
    assert g.pause_reason() == "outside the sharing hours"


# ---- share gate over HTTP -------------------------------------------------------------------------------------------------------
class FakeOllama(BaseHTTPRequestHandler):
    seen: list = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/api/ps":
            body = json.dumps({"models": [{"name": "llama3.2:3b", "size_vram": 1}, {"name": "gemma4:12b", "size_vram": 1}]}).encode()
        else:
            body = json.dumps({"models": TAGS} if self.path == "/api/tags" else {"version": "0.12.3"}).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["content-length"])))
        FakeOllama.seen.append((self.path, data))
        if data.get("options", {}).get("temperature") == 9:
            time.sleep(0.6)
        self.send_response(200)
        self.send_header("content-type", "application/x-ndjson")
        self.end_headers()
        for word in ("hel", "lo"):
            self.wfile.write(json.dumps({"response": word, "done": word == "lo"}).encode() + b"\n")
            self.wfile.flush()


@pytest.fixture
def live_gate(tmp_path):
    up = ThreadingHTTPServer(("127.0.0.1", 0), FakeOllama)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    g = shareproxy.Gate(ShareLimits(max_vram_mb=6144, max_parallel_jobs=1, upstream=f"http://127.0.0.1:{up.server_port}"), TOKEN, tmp_path)
    srv = shareproxy.Server(("127.0.0.1", 0), g, shareproxy.Upstream(g.limits.upstream), tmp_path / "requests.log")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    FakeOllama.seen = []
    yield SimpleNamespace(url=f"http://127.0.0.1:{srv.server_port}", gate=g, log=tmp_path / "requests.log", dir=tmp_path)
    srv.shutdown()
    up.shutdown()


def call(base, method, path, body=None, token=TOKEN):
    req = urllib.request.Request(base + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"content-type": "application/json", **({"authorization": f"Bearer {token}"} if token else {})})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


def test_live_gate_end_to_end(live_gate):
    base = live_gate.url
    assert call(base, "GET", "/nebula/health", token=None)[0] == 200
    assert call(base, "GET", "/api/tags", token=None)[0] == 401
    assert call(base, "POST", "/api/pull", {"model": "llama3.2:3b"})[0] == 403
    status, body = call(base, "GET", "/api/tags")
    assert status == 200 and [m["name"] for m in json.loads(body)["models"]] == ["llama3.2:3b", "private-model:latest"]
    assert call(base, "POST", "/api/generate", {"model": "gemma4:12b", "prompt": "x"})[0] == 403
    assert call(base, "POST", "/api/generate", {"model": "nope:1b", "prompt": "x"})[0] == 404
    status, body = call(base, "POST", "/api/generate", {"model": "llama3.2:3b", "prompt": "secret prompt", "options": {"num_ctx": 999999}})
    assert status == 200 and [json.loads(l)["response"] for l in body.splitlines()] == ["hel", "lo"]
    path, sent = FakeOllama.seen[-1]
    assert path == "/api/generate" and sent["options"]["num_ctx"] == 8192 and sent["keep_alive"] == "2m"
    log = live_gate.log.read_text(encoding="utf-8")
    assert "secret prompt" not in log and '"status": 200' in log and "llama3.2:3b" in log


def test_live_gate_lists_only_shared_loaded_models(live_gate):
    status, body = call(live_gate.url, "GET", "/api/ps")
    assert status == 200 and [m["name"] for m in json.loads(body)["models"]] == ["llama3.2:3b"]  # gemma4:12b is loaded but not shared
    assert call(live_gate.url, "GET", "/api/ps", token=None)[0] == 401


def test_gate_on_a_tailnet_address_also_listens_on_loopback_for_the_link_worker(tmp_path):
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    try:
        with socket.socket() as s:
            s.bind(("127.0.0.2", port))
    except OSError:
        pytest.skip("this system cannot bind 127.0.0.2")
    shareproxy.write_token(tmp_path, TOKEN)
    shareproxy.write_limits(tmp_path, ShareLimits(max_vram_mb=6144, port=port))
    stop = threading.Event()
    t = threading.Thread(target=shareproxy.serve, args=(tmp_path,), kwargs={"bind": "127.0.0.2", "stop": stop}, daemon=True)
    t.start()
    try:
        for host in ("127.0.0.2", "127.0.0.1"):
            for _ in range(50):
                try:
                    status = call(f"http://{host}:{port}", "GET", "/nebula/health", token=None)[0]
                    break
                except OSError:
                    time.sleep(0.1)
            assert status == 200, host
    finally:
        stop.set()
        t.join(5)


def test_gate_serves_loopback_at_once_and_adds_the_tailnet_address_when_it_appears(tmp_path):
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    try:
        with socket.socket() as s:
            s.bind(("127.0.0.2", port))
    except OSError:
        pytest.skip("this system cannot bind 127.0.0.2")
    shareproxy.write_token(tmp_path, TOKEN)
    shareproxy.write_limits(tmp_path, ShareLimits(max_vram_mb=6144, port=port))
    answers = iter(["", "127.0.0.2"])
    stop = threading.Event()
    t = threading.Thread(target=shareproxy.serve, args=(tmp_path,),
                         kwargs={"stop": stop, "find_tailnet": lambda: next(answers, "127.0.0.2"), "tailnet_retry_seconds": 0.2}, daemon=True)
    t.start()
    try:
        for host in ("127.0.0.1", "127.0.0.2"):
            status = None
            for _ in range(50):
                try:
                    status = call(f"http://{host}:{port}", "GET", "/nebula/health", token=None)[0]
                    break
                except OSError:
                    time.sleep(0.1)
            assert status == 200, host
    finally:
        stop.set()
        t.join(5)


def test_live_gate_limits_parallel_requests_and_pauses(live_gate):
    base = live_gate.url
    slow = threading.Thread(target=call, args=(base, "POST", "/api/chat", {"model": "llama3.2:3b", "messages": [], "options": {"temperature": 9}}))
    slow.start()
    time.sleep(0.2)
    assert call(base, "POST", "/api/chat", {"model": "llama3.2:3b", "messages": []})[0] == 429
    slow.join()
    (live_gate.dir / "share").mkdir()
    (live_gate.dir / "share" / "paused").write_text("x", encoding="utf-8")
    status, body = call(base, "POST", "/api/chat", {"model": "llama3.2:3b", "messages": []})
    assert status == 503 and "paused" in body


# ---- Windows steps --------------------------------------------------------------------------------------------------------------
def test_tailnet_join_uses_the_key_file_once_and_deletes_it(tmp_path, monkeypatch):
    calls = []
    ips = iter(["", "100.70.0.9\n"])

    def run(argv, **kw):
        calls.append(argv)
        return proc(next(ips) if argv[1] == "ip" else "")

    monkeypatch.setattr(nodesteps, "tailscale_exe", lambda: "C:/Program Files/Tailscale/tailscale.exe")
    key = nodesteps.authkey_path(tmp_path)
    key.parent.mkdir()
    key.write_text("tskey-auth-ONE-TIME\n", encoding="utf-8")
    msg = nodesteps.tailnet_join(tmp_path, "My-PC", run=run, windows=True)
    up = [c for c in calls if c[1] == "up"][0]
    assert up == ["C:/Program Files/Tailscale/tailscale.exe", "up", f"--auth-key=file:{key}", "--hostname=my-pc", "--unattended"]
    assert not key.exists() and "100.70.0.9" in msg and all("tskey" not in " ".join(c) for c in calls)


def test_tailnet_join_needs_accepted_terms_to_install(tmp_path, monkeypatch):
    monkeypatch.setattr(nodesteps, "tailscale_exe", lambda: None)
    with pytest.raises(nodesteps.StepFailed, match="terms were not accepted"):
        nodesteps.tailnet_join(tmp_path, "my-pc", run=lambda *a, **k: proc(), windows=True)
    consent.save(tmp_path, ["join", "tailnet"], [], {}, ["tailnet"])
    calls = []
    monkeypatch.setattr(nodesteps, "winget_present", lambda: True)
    monkeypatch.setattr(nodesteps, "tailscale_exe", lambda: None if not calls else "ts.exe")
    with pytest.raises(nodesteps.StepFailed, match="no Tailscale auth key"):
        nodesteps.tailnet_join(tmp_path, "my-pc", run=lambda argv, **k: calls.append(argv) or proc(), windows=True)
    assert calls[0][:4] == ["winget", "install", "--id", "Tailscale.Tailscale"] and "--accept-package-agreements" in calls[0]


def test_ollama_left_alone_when_present(tmp_path, monkeypatch):
    monkeypatch.setattr(nodesteps, "ollama_exe", lambda: "ollama.exe")
    assert "left as it is" in nodesteps.ollama_install(tmp_path, run=lambda *a, **k: pytest.fail("must not run"), ensure=lambda: "Ollama is running")


def test_share_gate_task_runs_as_local_service_with_tailnet_only_firewall(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(platformx, "is_windows", lambda: True)
    (tmp_path / "share").mkdir()
    (tmp_path / "share" / "share.env").write_text("NEBULA_SHARE_TOKEN=" + TOKEN + "\n", encoding="utf-8")
    msg = nodesteps.share_gate_install_windows(tmp_path, ("C:\\Program Files\\NebulaNode\\nebula-node.exe",), 11535,
                                               run=lambda argv, **k: calls.append(argv) or proc())
    xml = (tmp_path / "share" / "share-gate-task.xml").read_text(encoding="utf-16")
    assert "<UserId>S-1-5-19</UserId>" in xml and "LeastPrivilege" in xml and "<Priority>7</Priority>" in xml
    assert "nebula-node.exe</Command>" in xml and "share-proxy run" in xml
    fw = [c for c in calls if c[:5] == ["netsh", "advfirewall", "firewall", "add", "rule"]][0]
    assert "remoteip=100.64.0.0/10" in fw and "localport=11535" in fw
    icacls = [c for c in calls if c[0] == "icacls"]
    assert any(str(tmp_path / "share" / "share.env") == c[1] and any("LOCAL SERVICE:RX" in a for a in c) for c in icacls)
    assert ["schtasks", "/Run", "/TN", nodesteps.TASK_NAME] in calls and "LOCAL SERVICE" in msg


def test_linux_unit_is_hardened_and_reads_secrets_as_credentials(tmp_path):
    unit = nodesteps.linux_unit(("/usr/bin/python3", "/repo/installer/nebula-install"), tmp_path)
    assert "DynamicUser=yes" in unit and "LoadCredential=share.env:" in unit and "CapabilityBoundingSet=\n" in unit


# ---- setup ----------------------------------------------------------------------------------------------------------------------
def setup_args(tmp_path, *extra):
    parser = cli.build_parser()
    return parser.parse_args(["--state-dir", str(tmp_path / "state"), "--node-id", "my-pc", "setup", *extra])


@pytest.fixture
def windows_box(monkeypatch):
    monkeypatch.setattr(setup.hwscan, "scan", lambda run=None: windows_report())
    monkeypatch.setattr(platformx, "system", lambda: "windows")
    monkeypatch.setattr(platformx, "restrict_to_owner", lambda *a, **k: False)
    monkeypatch.setattr(setup.platformx, "restrict_to_owner", lambda *a, **k: False)
    monkeypatch.setattr(setup.portal, "DEFAULT_PORTAL", "https://dash.example.com")
    monkeypatch.setattr(setup.linkworker, "DEFAULT_RELAY", "https://link.example.com")
    import nebula_installer.secretsgen as secretsgen
    monkeypatch.setattr(secretsgen, "restrict_to_owner", lambda *a, **k: False)
    for var in ("NEBULA_ENROLL_CODE", "NEBULA_SHARE_TOKEN", "NEBULA_TS_AUTHKEY", "NEBULA_PORTAL", "NEBULA_LINK_RELAY"):
        monkeypatch.delenv(var, raising=False)


def test_unattended_setup_with_missing_answers_changes_nothing(tmp_path, windows_box, capsys):
    args = setup_args(tmp_path, "--unattended", "--portal", "https://dash.example.com")
    rc = setup.run_cli(args, ROOT, lambda n: Context(vars={}), lambda a: pytest.fail("must not enroll"))
    err = capsys.readouterr().err
    assert rc == setup.EXIT_NEEDS_INPUT and not (tmp_path / "state").exists()
    assert "NEBULA_ENROLL_CODE" not in err and "NEBULA_SHARE_TOKEN" not in err and "--accept-package-agreements" in err  # code and share token are no longer asked for


def test_unattended_setup_installs_the_choice_and_never_prints_secrets(tmp_path, windows_box, monkeypatch, capsys):
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir()
    (secrets_dir / "code").write_text("ENROLL-CODE-123", encoding="utf-8")
    (secrets_dir / "share").write_text(TOKEN, encoding="utf-8")
    monkeypatch.setenv("NEBULA_TS_AUTHKEY", "tskey-auth-SECRET")
    cfg = tmp_path / "node-config.json"
    cfg.write_text(json.dumps({"portal": "https://dash.example.com", "features": ["share"], "accept_package_agreements": True,
                               "secrets": {"enroll_code_file": str(secrets_dir / "code"), "share_token_file": str(secrets_dir / "share")},
                               "share": {"max_vram_mb": 6144, "busy_processes": ["UnrealEditor.exe", "FortniteClient-Win64-Shipping.exe"]}}), encoding="utf-8")
    enrolled = []

    def enroll(answers):
        enrolled.append((answers.portal, answers.enroll_code))
        (tmp_path / "state" / "node.json").write_text(json.dumps({"portal": answers.portal}), encoding="utf-8")
        return 0

    args = setup_args(tmp_path, "--unattended", "--config", str(cfg))
    rc = setup.run_cli(args, ROOT, lambda n: Context(vars={"state_dir": str(tmp_path / "state"), "node_id": "my-pc"}, dry_run=True, self_cmd=("nebula-node.exe",)), enroll)
    out, err = capsys.readouterr()
    sd = tmp_path / "state"
    assert rc == 0, err
    assert enrolled == [("https://dash.example.com", "ENROLL-CODE-123")]
    saved = json.loads((sd / "consent.json").read_text(encoding="utf-8"))
    assert saved["features"] == ["join", "ollama", "share"]
    assert saved["allowed_components"] == ["node-identity", "ollama-windows", "share-proxy-windows"]
    assert saved["accepted_terms"] == ["ollama"]
    assert json.loads((sd / "share" / "limits.json").read_text(encoding="utf-8"))["busy_processes"][-1] == "FortniteClient-Win64-Shipping.exe"
    assert shareproxy.read_token(sd) == TOKEN
    assert not nodesteps.authkey_path(sd).exists()  # the one-time key is removed when setup ends
    for secret in ("ENROLL-CODE-123", TOKEN, "tskey-auth-SECRET"):
        assert secret not in out + err
        assert secret not in (sd / "consent.json").read_text(encoding="utf-8")
    assert json.loads((sd / "setup-result.json").read_text(encoding="utf-8"))["ok"] is True


def test_interactive_setup_asks_for_terms_and_stops_on_no(tmp_path, windows_box, capsys):
    prompts = []

    def ask(prompt):
        prompts.append(prompt)
        if prompt.startswith("Dashboard address"):
            return "https://dash.example.com"
        return "n"  # decline Ollama's terms, then decline "Go ahead?"

    args = setup_args(tmp_path)
    rc = setup.run_cli(args, ROOT, lambda n: Context(vars={}), lambda a: pytest.fail("must not enroll"),
                       ask=ask, ask_secret=lambda prompt: "CODE" if "enrollment" in prompt else TOKEN)
    out = capsys.readouterr().out
    assert rc == setup.EXIT_DECLINED and not (tmp_path / "state").exists()
    assert any("Ollama" in p and "Accept?" in p for p in prompts)
    assert "Leaving out:" in out and "Share AI compute" in out.split("Leaving out:")[1].splitlines()[0]
    assert "Go ahead?" in prompts[-1]


def test_dry_run_lists_the_plan_only(tmp_path, windows_box, capsys, monkeypatch):
    monkeypatch.setenv("NEBULA_ENROLL_CODE", "C")
    monkeypatch.setenv("NEBULA_SHARE_TOKEN", TOKEN)
    monkeypatch.setenv("NEBULA_TS_AUTHKEY", "k")
    args = setup_args(tmp_path, "--dry-run", "--portal", "https://dash.example.com", "--accept-package-agreements", "--without", "models")
    assert setup.run_cli(args, ROOT, lambda n: Context(vars={}), lambda a: pytest.fail("no")) == 0
    out = capsys.readouterr().out
    assert "Share AI compute with the network" in out and "Not installing:" in out and "dry run" in out
    assert not (tmp_path / "state").exists()


def test_cli_parser_knows_the_new_commands():
    p = cli.build_parser()
    assert p.parse_args(["setup", "--unattended", "--config", "x.json"]).unattended
    assert p.parse_args(["share-proxy", "pause"]).action == "pause"
    assert p.parse_args(["step", "tailnet-join"]).name == "tailnet-join"


def test_setup_needs_no_portal_code_or_share_token_and_makes_the_token_itself(tmp_path, windows_box, monkeypatch):
    monkeypatch.setenv("NEBULA_TS_AUTHKEY", "tskey-auth-SECRET")
    limits = setup.ShareLimits(max_vram_mb=6144)
    prep = setup.prepare(*setup.scan_and_choices(ROOT), setup.Answers(features=["share"], limits=limits, accept_all_terms=True), tmp_path / "state")
    assert prep.missing == [] and "enroll_code" not in prep.missing and "share_token" not in prep.missing
    assert prep.answers.portal == "https://dash.example.com"
    assert len(prep.answers.share_token) >= 24


def test_a_build_without_addresses_asks_for_them_and_uses_what_was_given(tmp_path, windows_box, monkeypatch, capsys):
    monkeypatch.setattr(setup.portal, "DEFAULT_PORTAL", "")
    monkeypatch.setattr(setup.linkworker, "DEFAULT_RELAY", "")
    base = ("--unattended", "--accept-package-agreements", "--features", "share,link", "--max-vram-mb", "6144")
    rc = setup.run_cli(setup_args(tmp_path, *base), ROOT, lambda n: Context(vars={}), lambda a: pytest.fail("must not enroll"))
    err = capsys.readouterr().err
    assert rc == setup.EXIT_NEEDS_INPUT and "--portal" in err and "--relay" in err and not (tmp_path / "state").exists()

    def enroll(answers):
        return 0 if answers.portal == "https://dash.example.com" else 1

    sd = tmp_path / "state"
    rc = setup.run_cli(setup_args(tmp_path, *base, "--portal", "https://dash.example.com", "--relay", "https://link.example.com/"), ROOT,
                       lambda n: Context(vars={"state_dir": str(sd), "node_id": "my-pc"}, dry_run=True, self_cmd=("nebula-node.exe",)), enroll)
    assert rc == 0 and json.loads((sd / "node.json").read_text(encoding="utf-8")) == {"relay": "https://link.example.com"}


def test_a_relay_chosen_in_setup_reaches_the_link_task(tmp_path, monkeypatch):
    monkeypatch.setattr(platformx, "is_windows", lambda: True)
    (tmp_path / "node.env").write_text("NEBULA_NODE_ID=g\n", encoding="utf-8")
    nodesteps.link_install_windows(tmp_path, ("nebula-node.exe",), run=lambda argv, **k: proc(), relay="https://link.example.com")
    assert "link --relay https://link.example.com<" in (tmp_path / "share" / "link-task.xml").read_text(encoding="utf-16")


def test_link_task_runs_outbound_only_as_local_service_and_share_gate_goes_loopback(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(platformx, "is_windows", lambda: True)
    (tmp_path / "share").mkdir()
    (tmp_path / "node.env").write_text("NEBULA_NODE_ID=g\n", encoding="utf-8")
    (tmp_path / "share" / "share.env").write_text("NEBULA_SHARE_TOKEN=" + TOKEN + "\n", encoding="utf-8")
    run = lambda argv, **k: calls.append(argv) or proc()
    msg = nodesteps.link_install_windows(tmp_path, ("C:\\NebulaNode\\nebula-node.exe",), run=run)
    xml = (tmp_path / "share" / "link-task.xml").read_text(encoding="utf-16")
    assert "<UserId>S-1-5-19</UserId>" in xml and "<BootTrigger>" in xml and " link<" in xml.replace("</Arguments>", "<")
    assert not any(c[:2] == ["netsh", "advfirewall"] for c in calls), "the link never opens a port"
    assert ["schtasks", "/Run", "/TN", nodesteps.LINK_TASK_NAME] in calls and "outbound" in msg
    calls.clear()
    msg = nodesteps.share_gate_install_windows(tmp_path, ("C:\\NebulaNode\\nebula-node.exe",), 11535, run=run, loopback=True)
    assert "--bind 127.0.0.1" in (tmp_path / "share" / "share-gate-task.xml").read_text(encoding="utf-16")
    assert not any(c[:5] == ["netsh", "advfirewall", "firewall", "add", "rule"] for c in calls) and "nothing is opened" in msg


# ---- local-only setup (issue #470, slice 1) ---------------------------------------------------------------------------------------
def test_local_only_setup_installs_local_features_and_never_enrolls_or_contacts_a_dashboard(tmp_path, windows_box, monkeypatch, capsys):
    monkeypatch.setattr(setup.portal, "DEFAULT_PORTAL", "")
    monkeypatch.setattr(setup.linkworker, "DEFAULT_RELAY", "")
    sd = tmp_path / "state"
    args = setup_args(tmp_path, "--unattended", "--local-only", "--accept-package-agreements")
    rc = setup.run_cli(args, ROOT, lambda n: Context(vars={"state_dir": str(sd), "node_id": "my-pc"}, dry_run=True, self_cmd=("nebula-node.exe",)),
                       lambda a: pytest.fail("local-only setup must not enroll"), ask=lambda p: pytest.fail(f"asked: {p}"))
    out, err = capsys.readouterr()
    assert rc == 0, err
    saved = json.loads((sd / "consent.json").read_text(encoding="utf-8"))
    assert saved["mode"] == "local-only"
    assert not set(saved["features"]) & set(features.NETWORK_FEATURES)
    assert "ollama" in saved["features"] and "node-identity" not in saved["allowed_components"]
    assert not (sd / "node.json").exists() and not (sd / "node.env").exists()  # no portal, relay or identity written
    assert not (sd / "share").exists()
    assert "local only" in out


def test_local_only_refuses_network_features_and_an_already_enrolled_pc(tmp_path, windows_box):
    choices = setup.scan_and_choices(ROOT)
    for fid in ("join", "share", "link", "tailnet"):
        with pytest.raises(setup.ConfigError, match="connects this PC to the network"):
            setup.prepare(*choices, setup.Answers(features=["ollama", fid], limits=setup.ShareLimits(max_vram_mb=6144), local_only=True), tmp_path / "s1")
    enrolled = tmp_path / "s2"
    enrolled.mkdir()
    (enrolled / "node.json").write_text(json.dumps({"portal": "https://dash.example.com"}), encoding="utf-8")
    with pytest.raises(setup.ConfigError, match="already enrolled"):
        setup.prepare(*choices, setup.Answers(features=["ollama"], limits=setup.ShareLimits(max_vram_mb=6144), local_only=True), enrolled)


def test_local_defaults_drop_only_network_features_and_normal_setup_still_joins(windows_box):
    _, choices = setup.scan_and_choices(ROOT)
    local = features.local_defaults(choices)
    assert set(local) == set(features.defaults(choices)) - set(features.NETWORK_FEATURES)
    ids, errors = features.resolve(choices, local, local_only=True)
    assert errors == [] and "join" not in ids
    ids, errors = features.resolve(choices, ["ollama"])
    assert errors == [] and ids[0] == "join"


def test_local_only_is_an_accepted_flag_and_consent_defaults_to_network(tmp_path):
    assert cli.build_parser().parse_args(["setup", "--local-only"]).local_only is True
    consent.save(tmp_path, ["join"], ["node-identity"], {})
    assert json.loads(consent.path(tmp_path).read_text(encoding="utf-8"))["mode"] == "network"


# ---- Ollama started when installed but not running ---------------------------------------------------------------------------
def test_ensure_ollama_running_starts_the_tray_app_as_the_user_and_waits(tmp_path, monkeypatch):
    exe = tmp_path / "ollama.exe"
    exe.write_text("x")
    (tmp_path / "ollama app.exe").write_text("x")
    monkeypatch.setattr(nodesteps, "ollama_exe", lambda: str(exe))
    answers = iter([False, False, True])
    started = []
    msg = nodesteps.ensure_ollama_running(probe=lambda: next(answers), popen=lambda argv, **kw: started.append(argv), sleep=lambda s: None,
                                          windows=True)
    assert msg == "started Ollama"
    assert started[0][0].lower().endswith("explorer.exe") and started[0][1].endswith("ollama app.exe")


def test_ensure_ollama_running_leaves_a_running_ollama_alone_and_reports_a_missing_one(tmp_path, monkeypatch):
    monkeypatch.setattr(nodesteps, "ollama_exe", lambda: None)
    fail = lambda *a, **k: pytest.fail("must not start anything")  # noqa: E731
    assert nodesteps.ensure_ollama_running(probe=lambda: True, popen=fail) == "Ollama is running"
    assert nodesteps.ensure_ollama_running(probe=lambda: False, popen=fail) == "Ollama is not installed"


def test_ensure_ollama_running_gives_up_with_a_next_step(tmp_path, monkeypatch):
    exe = tmp_path / "ollama.exe"
    exe.write_text("x")
    monkeypatch.setattr(nodesteps, "ollama_exe", lambda: str(exe))
    started = []
    msg = nodesteps.ensure_ollama_running(probe=lambda: False, popen=lambda argv, **kw: started.append(argv), sleep=lambda s: None,
                                          wait_seconds=9, windows=True)
    assert started and started[0][1] == "serve" and "did not answer" in msg


def test_winget_missing_says_what_to_install(monkeypatch):
    monkeypatch.setattr(nodesteps, "winget_present", lambda: False)
    with pytest.raises(nodesteps.StepFailed, match="App Installer"):
        nodesteps.winget_install("Ollama.Ollama", run=lambda *a, **k: pytest.fail("must not run"))


def test_installer_stops_everything_it_runs_before_replacing_files():
    nsi = (Path(__file__).resolve().parent.parent / "packaging" / "nebula-node.nsi").read_text(encoding="utf-8")
    copy_at = nsi.index('File /r "${SRC}')
    for needle in ('/End /TN "\\Nebula\\ShareGate"', '/End /TN "\\Nebula\\LinkWorker"', "/IM nebula-node.exe", "/IM nebula-node-update.exe"):
        assert -1 < nsi.index(needle) < copy_at, needle
    assert nsi.index('/Run /TN "\\Nebula\\LinkWorker"') > copy_at


def test_tailnet_address_falls_back_to_the_route_when_the_cli_gives_nothing(monkeypatch):
    monkeypatch.setattr(shareproxy, "_tailscale_cli", lambda: "")
    assert shareproxy.tailnet_address(route=lambda: "100.70.0.9") == "100.70.0.9"
    monkeypatch.setattr(shareproxy, "_tailscale_cli", lambda: "tailscale.exe")
    failing = lambda *a, **k: subprocess.CompletedProcess(a, 1, stdout="", stderr="access denied")  # noqa: E731
    assert shareproxy.tailnet_address(run=failing, route=lambda: "100.70.0.9") == "100.70.0.9"
    assert shareproxy.tailnet_address(run=failing, route=lambda: "") == ""


def test_route_address_only_answers_with_a_tailnet_address():
    assert shareproxy.route_address("127.0.0.1") == ""  # loopback route: not a tailnet address

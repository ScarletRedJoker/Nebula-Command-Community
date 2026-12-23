"""Self-update: release choice, checksums, signatures, folder swap and rollback, modes, the notice, tasks and settings."""
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from nebula_installer import cli, nodeconfig, nodesteps, setup, updatenotify, updater  # noqa: E402

GH = "https://api.github.com/repos/o/r/releases/assets/"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def gh_release(tag, assets=(), draft=False, prerelease=False):
    return {"tag_name": tag, "draft": draft, "prerelease": prerelease, "html_url": f"https://github.com/o/r/releases/{tag}",
            "assets": [{"name": n, "url": GH + n, "browser_download_url": "https://github.com/dl/" + n, "size": 1} for n in assets]}


class FakeNet:
    def __init__(self, files: dict[str, bytes]):
        self.files, self.calls = files, []

    def __call__(self, url, headers):
        self.calls.append((url, dict(headers)))
        if url not in self.files:
            raise updater.UpdateError("api.github.com answered 404")
        return self.files[url]


@pytest.fixture(autouse=True)
def version(monkeypatch):
    monkeypatch.setattr(updater, "__version__", "0.2.0")
    monkeypatch.delenv("NEBULA_UPDATE_TOKEN", raising=False)


# ---- settings -------------------------------------------------------------------------------------------------------------------

def test_settings_default_to_prompt_and_keep_other_node_json_keys(tmp_path):
    (tmp_path / "node.json").write_text(json.dumps({"portal": "https://dash.example"}))
    assert updater.load_settings(tmp_path).mode == "prompt"
    updater.save_settings(tmp_path, mode="silent")
    data = json.loads((tmp_path / "node.json").read_text())
    assert data["portal"] == "https://dash.example" and data["updates"]["mode"] == "silent"
    assert updater.save_settings(tmp_path, channel="beta").mode == "silent"  # changing one setting keeps the others


@pytest.mark.parametrize("kwargs", [{"mode": "always"}, {"channel": "nightly"}, {"source": "http://plain.example/feed.json"},
                                    {"source": "github:../../etc"}])
def test_bad_settings_are_refused(tmp_path, kwargs):
    with pytest.raises(updater.UpdateError):
        updater.save_settings(tmp_path, **kwargs)


def test_damaged_settings_fall_back_to_asking_first(tmp_path):
    (tmp_path / "node.json").write_text(json.dumps({"updates": {"mode": "yolo", "source": "ftp://x"}}))
    s = updater.load_settings(tmp_path)
    assert (s.mode, s.source) == ("prompt", updater.DEFAULT_SOURCE)


# ---- releases -------------------------------------------------------------------------------------------------------------------

def test_only_published_node_releases_count_and_newest_wins():
    data = [gh_release("node-v0.3.0", draft=True), gh_release("node-v0.2.5"), gh_release("v1.0.0"), gh_release("node-v0.2.9", prerelease=True),
            gh_release("node-v0.2.7")]
    assert [r.tag for r in updater.github_releases(data)] == ["node-v0.2.7", "node-v0.2.5"]
    assert updater.github_releases(data, "beta")[0].tag == "node-v0.2.9"


def test_check_takes_only_a_newer_version(tmp_path):
    url = "https://api.github.com/repos/o/r/releases?per_page=30"
    s = updater.Settings(source="github:o/r")
    assert updater.check(s, tmp_path, FakeNet({url: json.dumps([gh_release("node-v0.2.0")]).encode()})) is None
    assert updater.check(s, tmp_path, FakeNet({url: json.dumps([gh_release("node-v0.1.9")]).encode()})) is None  # never a downgrade
    assert updater.check(s, tmp_path, FakeNet({url: json.dumps([gh_release("node-v0.2.1")]).encode()})).version == (0, 2, 1)


def test_private_repo_404_explains_the_token(tmp_path):
    with pytest.raises(updater.UpdateError, match="read-only token"):
        updater.check(updater.Settings(source="github:o/r"), tmp_path, FakeNet({}))


def test_feed_source_takes_https_assets_only():
    rel = updater.feed_release({"version": "0.3.0", "assets": [{"name": "a.exe", "url": "https://m.example/a.exe"},
                                                               {"name": "b.exe", "url": "http://m.example/b.exe"}]})[0]
    assert rel.version == (0, 3, 0) and list(rel.assets) == ["a.exe"]


def test_pick_assets_per_platform():
    names = ["NebulaNodeSetup-0.3.0-unsigned.exe", "SHA256SUMS-windows.txt", "nebula-node-0.3.0.12-linux-x86_64.tar.gz", "SHA256SUMS-linux.txt",
             "nebula-node-0.3.0.12-macos-arm64.zip", "SHA256SUMS-macos.txt"]
    rel = updater.github_releases([gh_release("node-v0.3.0", names)])[0]
    assert updater.pick_assets(rel, "windows")[0].name == "NebulaNodeSetup-0.3.0-unsigned.exe"
    assert updater.pick_assets(rel, "linux")[0].name.endswith("linux-x86_64.tar.gz")
    assert updater.pick_assets(rel, "darwin")[0].name.endswith(".zip")
    with pytest.raises(updater.UpdateError):
        updater.pick_assets(rel, "windows", allow_unsigned=False)


# ---- download ------------------------------------------------------------------------------------------------------------------

def test_download_checks_the_checksum_and_sends_the_token_to_github_only(tmp_path):
    payload = b"new installer"
    asset, sums = updater.Asset("NebulaNodeSetup-0.3.0.exe", GH + "1"), updater.Asset("SHA256SUMS-windows.txt", GH + "2")
    (tmp_path / "update-token").write_text("tok\n")
    net = FakeNet({GH + "1": payload, GH + "2": f"{sha(payload)}  NebulaNodeSetup-0.3.0.exe\n".encode()})
    out = updater.download(asset, sums, tmp_path / "dl", tmp_path, net)
    assert out.read_bytes() == payload
    assert all(h.get("Authorization") == "Bearer tok" for _, h in net.calls)
    mirror = updater.Asset("NebulaNodeSetup-0.3.0.exe", "https://mirror.example/1")
    net2 = FakeNet({"https://mirror.example/1": payload, GH + "2": net.files[GH + "2"]})
    updater.download(mirror, sums, tmp_path / "dl2", tmp_path, net2)
    assert "Authorization" not in dict(net2.calls)["https://mirror.example/1"]


def test_download_refuses_a_file_that_does_not_match(tmp_path):
    asset, sums = updater.Asset("x.exe", GH + "1"), updater.Asset("SHA256SUMS-windows.txt", GH + "2")
    with pytest.raises(updater.UpdateError, match="does not match"):
        updater.download(asset, sums, tmp_path / "dl", tmp_path, FakeNet({GH + "1": b"evil", GH + "2": f"{sha(b'good')}  x.exe".encode()}))
    assert not (tmp_path / "dl" / "x.exe").exists()
    with pytest.raises(updater.UpdateError, match="does not list"):
        updater.download(asset, sums, tmp_path / "dl", tmp_path, FakeNet({GH + "1": b"good", GH + "2": b""}))


def test_redirect_to_storage_drops_the_token():
    req = urllib.request.Request("https://api.github.com/repos/o/r/releases/assets/1", headers={"Authorization": "Bearer tok"})
    new = updater._NoAuthAcrossHosts().redirect_request(req, None, 302, "Found", {}, "https://objects.githubusercontent.com/x")
    assert "Authorization" not in new.headers and "authorization" not in {k.lower() for k in new.header_items()}


# ---- signatures ------------------------------------------------------------------------------------------------------------------

def test_signed_program_takes_only_the_same_publisher(tmp_path):
    cur, new = tmp_path / "nebula-node.exe", tmp_path / "setup.exe"
    cur.write_bytes(b"a")
    new.write_bytes(b"b")
    subjects = {str(cur): "CN=Nebula Command", str(new): "CN=Someone Else"}

    def run(argv, **kw):
        return subprocess.CompletedProcess(argv, 0, subjects[kw["env"]["NEBULA_SIG_PATH"]] + "\n", "")

    with pytest.raises(updater.UpdateError, match="same publisher"):
        updater.check_signature(new, cur, run)
    subjects[str(new)] = "CN=Nebula Command"
    assert "signed by" in updater.check_signature(new, cur, run)
    subjects[str(cur)] = ""
    assert "unsigned" in updater.check_signature(new, cur, run)


# ---- folder installs (Linux/macOS) ---------------------------------------------------------------------------------------------

def make_bundle(tmp_path: Path, version: str, ok: bool = True) -> Path:
    src = tmp_path / f"src-{version}" / "nebula-node"
    src.mkdir(parents=True)
    exe = src / "nebula-node"
    exe.write_text(f"#!/bin/sh\necho 'nebula-install {version}'\nexit {0 if ok else 1}\n")
    exe.chmod(0o755)
    archive = tmp_path / f"nebula-node-{version}.tar.gz"
    with tarfile.open(archive, "w:gz") as t:
        t.add(src, arcname="nebula-node")
    return archive


def installed(tmp_path: Path) -> Path:
    inst = tmp_path / "opt" / "nebula-node"
    inst.mkdir(parents=True)
    (inst / "nebula-node").write_text("old")
    return inst


@pytest.mark.skipif(os.name == "nt", reason="runs a shell script")
def test_folder_update_swaps_and_keeps_the_old_version(tmp_path):
    inst = installed(tmp_path)
    msg = updater.apply_folder(make_bundle(tmp_path, "0.3.0"), inst, "0.3.0")
    assert "updated to 0.3.0" in msg and "0.3.0" in (inst / "nebula-node").read_text()
    assert (inst.with_name("nebula-node.rollback") / "nebula-node").read_text() == "old"
    assert "previous version" in updater.rollback_folder(inst) and (inst / "nebula-node").read_text() == "old"


@pytest.mark.skipif(os.name == "nt", reason="runs a shell script")
@pytest.mark.parametrize("version,ok", [("0.3.0", False), ("0.2.9", True)])
def test_folder_update_that_does_not_start_changes_nothing(tmp_path, version, ok):
    inst = installed(tmp_path)
    with pytest.raises(updater.UpdateError, match="not installed"):
        updater.apply_folder(make_bundle(tmp_path, version, ok), inst, "0.3.0")
    assert (inst / "nebula-node").read_text() == "old" and not inst.with_name("nebula-node.new").exists()


def test_archive_with_a_path_outside_is_refused(tmp_path):
    archive = tmp_path / "bad.tar.gz"
    with tarfile.open(archive, "w:gz") as t:
        info = tarfile.TarInfo("../escape")
        info.size = 1
        t.addfile(info, io.BytesIO(b"x"))
    with pytest.raises((updater.UpdateError, tarfile.TarError)):
        updater._safe_extract(archive, tmp_path / "out")
    assert not (tmp_path / "escape").exists()


def test_source_checkout_is_not_self_updated(tmp_path):
    rel = updater.Release((0, 3, 0), "node-v0.3.0")
    with pytest.raises(updater.UpdateError, match="git"):
        updater.apply(rel, tmp_path)


# ---- Windows apply ---------------------------------------------------------------------------------------------------------------

def test_windows_apply_runs_detached_script_with_rollback(tmp_path):
    calls = []
    result = updater.apply_windows(tmp_path / "setup.exe", Path("C:/Program Files/NebulaNode"), "0.3.0", tmp_path,
                                   run=lambda argv, **kw: calls.append(argv))
    script = (tmp_path / "apply-update.ps1").read_text(encoding="utf-8-sig")
    assert "rollback" in script and "/S /D=$InstallDir" in script and "'\\Nebula\\ShareGate', '\\Nebula\\LinkWorker'" in script
    assert "nebula-install $Expected" in script  # the new program must report the expected version
    argv = calls[0]
    assert argv[argv.index("-Expected") + 1] == "0.3.0" and argv[argv.index("-ResultFile") + 1] == str(result)


# ---- modes -----------------------------------------------------------------------------------------------------------------------

def feed(version="0.3.0"):
    return FakeNet({"https://m.example/feed.json": json.dumps({"version": version, "assets": []}).encode()})


@pytest.mark.parametrize("mode", ["prompt", "silent", "off"])
def test_auto_follows_the_mode(tmp_path, mode):
    updater.save_settings(tmp_path, mode=mode, source="https://m.example/feed.json")
    applied, pub = [], tmp_path / "public"
    rc = updater.auto(tmp_path, feed(), apply_fn=lambda rel, sd: applied.append(rel.version_text) or "done", pending_dir=pub, log=lambda m: None)
    assert rc == 0
    assert applied == (["0.3.0"] if mode == "silent" else [])
    assert updater.read_pending(pub) == ("0.3.0" if mode == "prompt" else "")


def test_auto_clears_the_notice_once_up_to_date(tmp_path):
    updater.save_settings(tmp_path, source="https://m.example/feed.json")
    pub = tmp_path / "public"
    updater.auto(tmp_path, feed("0.3.0"), pending_dir=pub, log=lambda m: None)
    updater.auto(tmp_path, feed("0.2.0"), pending_dir=pub, log=lambda m: None)
    assert not (pub / "pending.json").exists()


def test_auto_reports_a_failed_check(tmp_path):
    updater.save_settings(tmp_path, source="https://m.example/feed.json")
    assert updater.auto(tmp_path, FakeNet({}), log=lambda m: None) == 1


def test_pending_notice_for_an_older_version_is_ignored(tmp_path):
    (tmp_path / "pending.json").write_text(json.dumps({"version": "0.1.0"}))
    assert updater.read_pending(tmp_path) == ""


# ---- the notice window ----------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("answer,expected", [((True, False), ["update", "apply", "--yes"]),
                                             ((True, True), ["update", "apply", "--yes", "--mode", "silent"]),
                                             ((False, True), ["update", "settings", "--mode", "silent"]),
                                             ((False, False), None)])
def test_notice_starts_the_elevated_command_the_person_chose(tmp_path, answer, expected):
    (tmp_path / "pending.json").write_text(json.dumps({"version": "0.3.0"}))
    launched = []
    updatenotify.prompt(tmp_path, pending_dir=tmp_path, ask=lambda cur, new: answer, launch=lambda argv: launched.append(argv) or True)
    assert (launched[0][2:] if launched else None) == expected


def test_notice_stays_quiet_when_updates_are_off(tmp_path):
    (tmp_path / "pending.json").write_text(json.dumps({"version": "0.3.0"}))
    updater.save_settings(tmp_path, mode="off")
    updatenotify.prompt(tmp_path, pending_dir=tmp_path, ask=lambda *a: pytest.fail("must not ask"), launch=lambda a: True)


# ---- tasks, config, CLI ----------------------------------------------------------------------------------------------------------

def test_windows_update_tasks(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(updater, "public_dir", lambda env=None: tmp_path / "pub")
    monkeypatch.setattr(nodesteps.platformx, "restrict_to_owner", lambda *a, **k: True)
    msg = nodesteps.update_tasks_install_windows(tmp_path, ("C:\\Program Files\\NebulaNode\\nebula-node.exe",),
                                                 run=lambda argv, **kw: calls.append(argv) or subprocess.CompletedProcess(argv, 0, "", ""))
    assert ["schtasks", "/Create", "/TN", updater.CHECK_TASK] == calls[0][:4] and updater.NOTIFY_TASK in calls[1]
    notify = (tmp_path / "updates" / "update-notify-task.xml").read_text(encoding="utf-16")
    check = (tmp_path / "updates" / "update-check-task.xml").read_text(encoding="utf-16")
    assert "nebula-node-update.exe" in notify and "S-1-5-32-545" in notify and "LeastPrivilege" in notify
    assert "S-1-5-18" in check and "update auto" in check
    assert "UpdateCheck" in msg


def test_linux_update_timer(tmp_path):
    calls = []
    timer = tmp_path / "nebula-node-update.timer"
    nodesteps.update_timer_install_linux(tmp_path, ("/opt/nebula-node/nebula-node",), run=lambda argv, **kw: calls.append(argv) or
                                         subprocess.CompletedProcess(argv, 0, "", ""), timer_path=timer)
    assert "update auto" in timer.with_suffix(".service").read_text() and "OnCalendar=daily" in timer.read_text()
    assert ["systemctl", "enable", "--now", timer.name] in calls


def test_config_updates_key(tmp_path):
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"updates": "silent"}))
    assert nodeconfig.load_config(cfg).updates == "silent"
    cfg.write_text(json.dumps({"updates": "sometimes"}))
    with pytest.raises(nodeconfig.ConfigError):
        nodeconfig.load_config(cfg)


def test_setup_has_an_update_mode_flag():
    p = cli.build_parser()
    assert p.parse_args(["setup", "--update-mode", "silent"]).update_mode == "silent"


def test_version_flag(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--version"])
    assert exc.value.code == 0 and capsys.readouterr().out.strip() == f"nebula-install {cli.__version__}"


def test_cli_settings_and_noninteractive_apply(tmp_path, monkeypatch, capsys):
    assert cli.main(["--state-dir", str(tmp_path), "update", "settings", "--mode", "silent"]) == 0
    assert json.loads(capsys.readouterr().out)["mode"] == "silent"
    monkeypatch.setattr(updater, "check", lambda s, sd: updater.Release((0, 3, 0), "node-v0.3.0"))
    monkeypatch.setattr(updater.platformx, "is_windows", lambda: False)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(updater, "apply", lambda *a, **k: pytest.fail("must not install without --yes"))
    assert cli.main(["--state-dir", str(tmp_path), "update", "apply"]) == 3

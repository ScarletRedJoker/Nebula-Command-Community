"""Standard-library tests: python -m unittest discover -s tests (from setup-tool)."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from community_setup import cli, hwscan, models, runtime  # noqa: E402


def fake_run(outputs):
    def run(argv, **kwargs):
        for prefix, out in outputs.items():
            if argv[0] == prefix:
                return subprocess.CompletedProcess(argv, 0, out, "")
        return subprocess.CompletedProcess(argv, 1, "", "")
    return run


class ScanTests(unittest.TestCase):
    def test_nvidia_parse(self):
        gpus = hwscan.parse_nvidia_smi("0, NVIDIA GeForce RTX 3060, 12288, 512, 560.94\n")
        self.assertEqual(gpus[0]["vram_total_mb"], 12288)
        self.assertTrue(gpus[0]["vram_exact"])

    def test_virtual_adapters_skipped(self):
        items = [{"Name": "Microsoft Basic Display Adapter", "AdapterRAM": 0}, {"Name": "AMD Radeon RX 6600", "AdapterRAM": 4293918720}]
        gpus = hwscan.parse_win_video_controllers(items)
        self.assertEqual([g["vendor"] for g in gpus], ["amd"])

    def test_report_has_no_identifying_fields(self):
        report = hwscan.scan(run=fake_run({}), which=lambda name: None, disk_path=Path(tempfile.gettempdir()), osname="linux")
        flat = repr(report).lower()
        for field in ("hostname", "user", "serial", "mac_address", "ip"):
            self.assertNotIn(f"'{field}'", flat)


class ModelTests(unittest.TestCase):
    def test_bundled_models_load_and_select(self):
        catalog = models.load_models(cli._data_dir() / cli.MODELS_FILE)
        self.assertTrue(all(m.min_vram_mb >= 0 for m in catalog))
        self.assertEqual([m.tag for m in models.select(catalog, 0)], ["llama3.2:1b"])
        self.assertIn("llama3.2:3b", [m.tag for m in models.select(catalog, 8192)])

    def test_plan_is_add_only(self):
        wanted = [models.Model("a:1", 0), models.Model("b:2", 0)]
        plan = models.plan(wanted, {"a:1"})
        self.assertEqual([p["action"] for p in plan], ["keep", "pull"])
        self.assertEqual([p["action"] for p in models.plan(wanted, None)], ["unknown", "unknown"])


class RuntimeTests(unittest.TestCase):
    def test_no_install_without_terms(self):
        with self.assertRaises(runtime.StepFailed):
            runtime.install_ollama(False, "windows", run=fake_run({}), which=lambda n: "winget" if n == "winget" else None)

    def test_non_windows_changes_nothing(self):
        calls = []
        msg = runtime.install_ollama(True, "linux", run=lambda argv, **k: calls.append(argv), which=lambda n: None)
        self.assertEqual(calls, [])
        self.assertIn("ollama.com", msg)

    def test_windows_install_uses_winget_argv(self):
        calls = []

        def run(argv, **kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")
        runtime.install_ollama(True, "windows", run=run, which=lambda n: "winget" if n == "winget" else None)
        self.assertEqual(calls[0][:4], ["winget", "install", "--id", "Ollama.Ollama"])

    def test_env_file_created_once(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, ".env.community.example").write_text("PORT=3000\nPOSTGRES_PASSWORD=\n", encoding="utf-8")
            runtime.write_community_env(Path(d))
            text = Path(d, ".env").read_text(encoding="utf-8")
            self.assertRegex(text, r"POSTGRES_PASSWORD=\S{20,}")
            if os.name != "nt":
                self.assertEqual(Path(d, ".env").stat().st_mode & 0o777, 0o600)
            self.assertIn("left as it is", runtime.write_community_env(Path(d)))
            self.assertEqual(Path(d, ".env").read_text(encoding="utf-8"), text)


class CliTests(unittest.TestCase):
    def test_pull_without_yes_changes_nothing(self):
        orig = (models.installed_tags, hwscan.scan, runtime.pull)
        pulled = []
        try:
            models.installed_tags = lambda *a, **k: set()
            hwscan.scan = lambda *a, **k: {"gpus": []}
            runtime.pull = lambda tag, **k: pulled.append(tag)
            self.assertEqual(cli.main(["pull"]), 3)
            self.assertEqual(pulled, [])
        finally:
            models.installed_tags, hwscan.scan, runtime.pull = orig


if __name__ == "__main__":
    unittest.main()

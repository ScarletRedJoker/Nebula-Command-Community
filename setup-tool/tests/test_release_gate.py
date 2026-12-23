import hashlib
import importlib.util
import io
import json
import tarfile
import tempfile
import unittest
import sys
import shutil
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / 'packaging'))
import debian_package

spec = importlib.util.spec_from_file_location('release_gate', Path(__file__).parents[1] / 'packaging' / 'release_gate.py')
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)


def run(**changes):
    return dict(id=123, head_sha='a'*40, head_branch='main', event='push', run_number=1, run_attempt=1,
                status='completed', conclusion='success') | changes


class GateTests(unittest.TestCase):
    def test_exact_commit(self):
        self.assertEqual(gate.select_ci_run({'workflow_runs': [run(), run(head_sha='b'*40, id=456)]}, 'a'*40), 123)

    def test_wrong_branch_and_event(self):
        for candidate in (run(head_sha='b'*40), run(head_branch='other'), run(event='pull_request')):
            with self.subTest(candidate=candidate), self.assertRaises(ValueError):
                gate.select_ci_run({'workflow_runs': [candidate]}, 'a'*40)

    def test_latest_failure_does_not_reuse_old_success(self):
        with self.assertRaises(ValueError):
            gate.select_ci_run({'workflow_runs': [run(), run(run_attempt=2, conclusion='failure')]}, 'a'*40)

    def test_required_jobs(self):
        jobs = [dict(name=name, status='completed', conclusion='success') for name in
                ('Build, test, and audit', 'Fresh migration smoke', 'Setup tool tests')]
        gate.check_jobs({'jobs': jobs})
        with self.assertRaises(ValueError):
            gate.check_jobs({'jobs': jobs[:-1]})
        with self.assertRaises(ValueError):
            gate.check_jobs({'jobs': jobs + [jobs[-1]]})


class AssetTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.win = self.root / 'NebulaCommunitySetup-0.1.0-unsigned.exe'
        self.linux = self.root / 'nebula-community-setup-0.1.0-linux-x86_64.tar.gz'
        self.deb = self.root / 'nebula-community-setup_0.1.0_amd64.deb'
        self.win.write_bytes(b'windows fixture')
        self.write_linux(b'linux fixture')
        self.report('windows', b'windows fixture')
        self.report('linux', b'linux fixture')
        self.checksum('windows', self.win)
        self.checksum('linux', self.linux)
        self.write_deb(b'linux fixture')

    def write_deb(self, binary, extra_control=None, extra_data=None):
        def tar_payload(files):
            buffer = io.BytesIO()
            with tarfile.open(fileobj=buffer, mode='w:gz') as archive:
                for name, data, mode in files:
                    item = tarfile.TarInfo(name)
                    item.size = len(data)
                    item.mode = mode
                    archive.addfile(item, io.BytesIO(data))
            return buffer.getvalue()
        control = [('control', debian_package.control('0.1.0'), 0o644)] + (extra_control or [])
        data = [(debian_package.BINARY, binary, 0o755), (debian_package.COPYRIGHT, debian_package.LICENSE.read_bytes(), 0o644)] + (extra_data or [])
        result = bytearray(b'!<arch>\n')
        for name, payload in [('debian-binary', b'2.0\n'), ('control.tar.gz', tar_payload(control)), ('data.tar.gz', tar_payload(data))]:
            header = f'{name + "/":16}{0:12}{0:6}{0:6}{0:8}{len(payload):<10}`\n'.encode('ascii')
            result.extend(header + payload + (b'\n' if len(payload) % 2 else b''))
        self.deb.write_bytes(result)
        self.checksum('debian', self.deb)

    def write_linux(self, data, name='nebula-community-setup'):
        with tarfile.open(self.linux, 'w:gz') as archive:
            item = tarfile.TarInfo(name)
            item.size = len(data)
            archive.addfile(item, io.BytesIO(data))

    def report(self, platform, data):
        (self.root / f'payload-scan-{platform}.json').write_text(json.dumps({
            'gate': 'candidate-payload-scan-v1', 'inspected_entries': 5,
            'sha256': hashlib.sha256(data).hexdigest()}))

    def checksum(self, platform, file):
        (self.root / f'SHA256SUMS-{platform}.txt').write_text(f'{hashlib.sha256(file.read_bytes()).hexdigest()}  {file.name}\n')

    def verify(self):
        gate.verify_assets(self.root, 'setup-v0.1.0')

    def test_valid(self):
        self.verify()

    def test_bad_checksum(self):
        self.win.write_bytes(b'modified')
        with self.assertRaisesRegex(ValueError, 'checksum'):
            self.verify()

    def test_rehashed_but_not_scanned(self):
        self.win.write_bytes(b'modified')
        self.checksum('windows', self.win)
        with self.assertRaisesRegex(ValueError, 'scan evidence'):
            self.verify()

    def test_debian_rehashed_binary_mismatch(self):
        self.write_deb(b'different binary')
        with self.assertRaisesRegex(ValueError, 'differs'):
            self.verify()

    def test_debian_maintainer_script_rejected(self):
        self.write_deb(b'linux fixture', extra_control=[('postinst', b'echo synthetic', 0o755)])
        with self.assertRaisesRegex(ValueError, 'Unexpected Debian payload'):
            self.verify()

    def test_debian_extra_file_rejected(self):
        self.write_deb(b'linux fixture', extra_data=[('usr/bin/unexpected', b'x', 0o755)])
        with self.assertRaisesRegex(ValueError, 'Unexpected Debian payload'):
            self.verify()

    @unittest.skipUnless(shutil.which('dpkg-deb'), 'native Debian packaging tool required')
    def test_native_dpkg_build(self):
        executable = self.root / 'fixture'
        executable.write_bytes(b'linux fixture')
        self.deb.unlink()
        debian_package.build(executable, self.deb, '0.1.0')
        executable.unlink()
        self.checksum('debian', self.deb)
        self.verify()

    def test_unexpected_file(self):
        (self.root / 'extra.txt').touch()
        with self.assertRaisesRegex(ValueError, 'inventory'):
            self.verify()

    def test_unexpected_archive_path(self):
        self.write_linux(b'linux fixture', '../nebula-community-setup')
        self.checksum('linux', self.linux)
        with self.assertRaisesRegex(ValueError, 'bundle contents'):
            self.verify()


if __name__ == '__main__':
    unittest.main()

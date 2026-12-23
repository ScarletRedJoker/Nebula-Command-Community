import importlib.util
import io
import unittest
import zipfile
from pathlib import Path

spec = importlib.util.spec_from_file_location("release_scan", Path(__file__).parents[1] / "packaging" / "release_scan.py")
scan = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scan)


class Embedded:
    toc = {"community_setup": 0}

    def __init__(self, data):
        self.data = data

    def extract(self, name, raw=False):
        assert raw
        return self.data


class Frozen:
    toc = {"PYZ.pyz": (0, 4, 4, 0, "z"), "community_setup/models.json": (0, 2, 2, 0, "x")}

    def __init__(self, data=b"clean code"):
        self.data = data

    def extract(self, name):
        return b"{}" if name.endswith(".json") else b"PYZ"

    def open_embedded_archive(self, name):
        return Embedded(self.data)


def fixture_credential():
    # Deliberately synthetic and assembled only during this test.
    return b"gh" + b"p_" + b"A" * 36


class ReleaseScanTests(unittest.TestCase):
    def test_valid_payload(self):
        scanner = scan.Scanner()
        scanner.frozen(Frozen())
        self.assertEqual(scanner.entries, 3)

    def test_credential_in_compressed_module(self):
        with self.assertRaisesRegex(scan.ScanError, "GitHub credential") as error:
            scan.Scanner().frozen(Frozen(fixture_credential()))
        self.assertNotIn(fixture_credential().decode(), str(error.exception))

    def test_embedded_zip(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("data.txt", fixture_credential())
        with self.assertRaises(scan.ScanError):
            scan.Scanner().inspect("nested.zip", buffer.getvalue())

    def test_forbidden_configuration_and_paths(self):
        for path in (".env", "cfg/node.env", "../payload", "/root/file", "a\\..\\b", "key.pfx"):
            with self.subTest(path=path), self.assertRaises(scan.ScanError):
                scan.check_name(path)

    def test_missing_models(self):
        archive = Frozen()
        archive.toc = {"PYZ.pyz": (0, 4, 4, 0, "z")}
        with self.assertRaisesRegex(scan.ScanError, "missing"):
            scan.Scanner().frozen(archive)

    def test_malformed_zip_fails(self):
        with self.assertRaises(zipfile.BadZipFile):
            scan.Scanner().inspect("bad.zip", b"not ZIP")

    def test_entry_budget(self):
        scanner = scan.Scanner()
        scanner.entries = scan.MAX_ENTRIES
        with self.assertRaisesRegex(scan.ScanError, "limit"):
            scanner.inspect("data", b"a")


if __name__ == "__main__":
    unittest.main()

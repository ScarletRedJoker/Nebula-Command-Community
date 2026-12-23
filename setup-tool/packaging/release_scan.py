"""Candidate-only scan of the frozen executable, including its compressed payload.

This is a supplementary leak gate, not proof that a binary is vulnerability-free.
The build must also come from the independently validated Community source tree.
"""
import argparse
import hashlib
import io
import json
import re
import zipfile
from pathlib import Path, PurePosixPath


class ScanError(ValueError):
    pass


# High-confidence credential signatures. Do not print matching bytes.
SIGNATURES = {
    "key material": rb"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----\s+[A-Za-z0-9+/=\r\n]{32,}",
    "GitHub credential": rb"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{50,})\b",
    "payment credential": rb"\b(?:sk|rk)_live_[A-Za-z0-9]{20,}\b",
    "AWS access identifier": rb"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b",
    "provider credential": rb"\bsk-(?:proj-)?[A-Za-z0-9_-]{32,}\b",
}
SIGNATURES = {name: re.compile(pattern) for name, pattern in SIGNATURES.items()}
FORBIDDEN = {".git", ".env", "node.env", "credentials.json", "id_rsa", "id_ed25519"}
MAX_ENTRY = 128 * 1024 * 1024
MAX_TOTAL = 512 * 1024 * 1024
MAX_ENTRIES = 20000


def check_name(name):
    normal = name.replace("\\", "/")
    parts = PurePosixPath(normal).parts
    if not parts or normal.startswith("/") or ":" in normal or ".." in parts:
        raise ScanError("unexpected archive path")
    if any(part.lower() in FORBIDDEN or part.lower().endswith((".p12", ".pfx", ".key")) for part in parts):
        raise ScanError("unexpected credential or configuration entry")


class Scanner:
    def __init__(self):
        self.entries = 0
        self.bytes = 0

    def inspect(self, name, data, depth=0):
        check_name(name)
        self.entries += 1
        self.bytes += len(data)
        if len(data) > MAX_ENTRY or self.entries > MAX_ENTRIES or self.bytes > MAX_TOTAL or depth > 4:
            raise ScanError("archive inspection limit exceeded")
        for kind, pattern in SIGNATURES.items():
            if pattern.search(data):
                raise ScanError(f"candidate contains {kind}")
        # The standard-library ZIP is embedded inside the frozen executable.
        if name.lower().endswith(".zip") or data.startswith(b"PK\x03\x04"):
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                for member in archive.infolist():
                    check_name(member.filename)
                    if member.file_size > MAX_ENTRY or self.bytes + member.file_size > MAX_TOTAL:
                        raise ScanError("archive inspection limit exceeded")
                    if not member.is_dir():
                        self.inspect(member.filename, archive.read(member), depth + 1)

    def frozen(self, archive):
        found_module = False
        found_models = False
        for name, entry in archive.toc.items():
            check_name(name)
            # PyInstaller 6.16 CArchive: offset, size, uncompressed size, flag, type.
            if entry[2] > MAX_ENTRY:
                raise ScanError("archive inspection limit exceeded")
            self.inspect(name, archive.extract(name))
            if name.replace("\\", "/") == "community_setup/models.json":
                found_models = True
            if entry[-1] == "z":
                embedded = archive.open_embedded_archive(name)
                for module in embedded.toc:
                    check_name(module)
                    if module == "community_setup" or module.startswith("community_setup."):
                        found_module = True
                    data = embedded.extract(module, raw=True)
                    if data is not None:
                        self.inspect(module, data)
        if not (found_module and found_models):
            raise ScanError("expected Community setup payload is missing")


def inspect_executable(path):
    from PyInstaller.archive.readers import CArchiveReader

    if path.stat().st_size > MAX_ENTRY:
        raise ScanError("executable inspection limit exceeded")
    contents = path.read_bytes()
    scanner = Scanner()
    scanner.inspect(path.name, contents)
    scanner.frozen(CArchiveReader(str(path)))
    return {"sha256": hashlib.sha256(contents).hexdigest(), "inspected_entries": scanner.entries,
            "inspected_bytes": scanner.bytes, "gate": "candidate-payload-scan-v1"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("executable", type=Path)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    try:
        record = inspect_executable(args.executable)
    except Exception as error:
        # Archive parser exceptions can include arbitrary content. Keep logs redacted.
        message = str(error) if isinstance(error, ScanError) else "archive inspection failed"
        parser.exit(1, f"Release candidate blocked: {message}\n")
    args.report.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    print(f"Candidate payload scan passed: {record['inspected_entries']} entries")


if __name__ == "__main__":
    main()

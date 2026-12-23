"""Build and inspect the Debian package of the existing Community setup executable.

No install, maintainer scripts, service activation, network calls or privilege escalation.
"""
import argparse
import hashlib
import io
import re
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

PACKAGE = "nebula-community-setup"
BINARY = "usr/bin/" + PACKAGE
COPYRIGHT = "usr/share/doc/" + PACKAGE + "/copyright"
LIMIT = 128 * 1024 * 1024
LICENSE = Path(__file__).resolve().parents[2] / "LICENSE"


def control(version):
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("Invalid Debian package version")
    return (
        f"Package: {PACKAGE}\nVersion: {version}\nArchitecture: amd64\n"
        "Section: utils\nPriority: optional\n"
        "Maintainer: Nebula Command Community\nDepends: libc6 (>= 2.35)\n"
        "Description: Local AI hardware scan and guided Community Edition setup\n"
    ).encode("ascii")


def build(binary, output, version, license_path=LICENSE):
    metadata = control(version)
    if not binary.is_file() or binary.is_symlink() or binary.stat().st_size > LIMIT:
        raise ValueError("Invalid setup binary")
    if output.exists():
        raise ValueError("Output already exists")
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp) / "package"
        (root / "DEBIAN").mkdir(parents=True)
        (root / "DEBIAN/control").write_bytes(metadata)
        for name, source, mode in ((BINARY, binary, 0o755), (COPYRIGHT, license_path, 0o644)):
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, path)
            path.chmod(mode)
        subprocess.run(["dpkg-deb", "--root-owner-group", "-Zgzip", "--build", str(root), str(output)],
                       check=True, timeout=90)


def ar_members(data):
    if not data.startswith(b"!<arch>\n") or len(data) > LIMIT + 1024 * 1024:
        raise ValueError("Invalid Debian archive")
    pos = 8
    entries = {}
    while pos < len(data):
        header = data[pos:pos+60]
        if len(header) != 60 or header[58:60] != b"`\n":
            raise ValueError("Invalid Debian member header")
        name = header[:16].decode("ascii").strip().rstrip("/")
        size = int(header[48:58].decode("ascii").strip())
        pos += 60
        if name in entries or not 0 <= size <= LIMIT or pos + size > len(data):
            raise ValueError("Invalid Debian member")
        entries[name] = data[pos:pos+size]
        pos += size
        if size % 2:
            if data[pos:pos+1] != b"\n":
                raise ValueError("Invalid Debian member padding")
            pos += 1
    if list(entries) != ["debian-binary", "control.tar.gz", "data.tar.gz"] or entries["debian-binary"] != b"2.0\n":
        raise ValueError("Unexpected Debian member inventory")
    return entries


def inspect_tar(data, expected, allowed_dirs):
    found = {}
    seen = set()
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        for item in archive:
            name = item.name.removeprefix("./").rstrip("/")
            if name in seen or item.uid != 0 or item.gid != 0:
                raise ValueError("Unexpected Debian tar metadata")
            seen.add(name)
            if item.isdir() and name in allowed_dirs:
                continue
            if not item.isfile() or name not in expected or item.size > LIMIT or item.mode != expected[name]:
                raise ValueError("Unexpected Debian payload file")
            stream = archive.extractfile(item)
            if stream is None:
                raise ValueError("Missing Debian payload")
            found[name] = stream.read()
    if set(found) != set(expected):
        raise ValueError("Incomplete Debian payload")
    return found


def verify(data, version, binary, license_data):
    entries = ar_members(data)
    metadata = inspect_tar(entries["control.tar.gz"], {"control": 0o644}, {".", ""})
    if metadata["control"] != control(version):
        raise ValueError("Unexpected Debian control metadata")
    contents = inspect_tar(entries["data.tar.gz"], {BINARY: 0o755, COPYRIGHT: 0o644},
                           {".", "", "usr", "usr/bin", "usr/share", "usr/share/doc", "usr/share/doc/" + PACKAGE})
    if hashlib.sha256(contents[BINARY]).digest() != hashlib.sha256(binary).digest() or contents[COPYRIGHT] != license_data:
        raise ValueError("Debian payload differs from inspected Linux binary or license")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--version", required=True)
    args = parser.parse_args()
    build(args.binary, args.output, args.version)
    verify(args.output.read_bytes(), args.version, args.binary.read_bytes(), LICENSE.read_bytes())
    print("Verified Debian package inventory, metadata, license and binary digest")

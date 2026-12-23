"""Fail-closed checks for an unsigned Community setup release candidate."""
import argparse
import hashlib
import json
import re
import sys
import tarfile
from pathlib import Path
import debian_package


def select_ci_run(response, sha):
    matching = [run for run in response['workflow_runs'] if run.get('head_sha') == sha
                and run.get('head_branch') == 'main' and run.get('event') == 'push']
    if not matching:
        raise ValueError('No Community CI run for the exact main commit')
    latest = max(matching, key=lambda run: (run['run_number'], run['run_attempt']))
    if latest.get('status') != 'completed' or latest.get('conclusion') != 'success':
        raise ValueError('Latest exact-commit Community CI run did not pass')
    return int(latest['id'])


def check_jobs(response):
    for name in ('Build, test, and audit', 'Fresh migration smoke', 'Setup tool tests'):
        matches = [job for job in response['jobs'] if job.get('name') == name]
        if len(matches) != 1 or matches[0].get('status') != 'completed' or matches[0].get('conclusion') != 'success':
            raise ValueError(f'Required Community CI job did not pass: {name}')


def verify_assets(root, tag):
    match = re.fullmatch(r'setup-v([0-9]+\.[0-9]+\.[0-9]+)', tag)
    if not match:
        raise ValueError('Invalid setup release tag')
    version = match.group(1)
    win = f'NebulaCommunitySetup-{version}-unsigned.exe'
    linux = f'nebula-community-setup-{version}-linux-x86_64.tar.gz'
    deb = f'nebula-community-setup_{version}_amd64.deb'
    expected = {win, linux, deb, 'SHA256SUMS-windows.txt', 'SHA256SUMS-linux.txt', 'SHA256SUMS-debian.txt',
                'payload-scan-windows.json', 'payload-scan-linux.json'}
    if {p.name for p in root.iterdir()} != expected or any(p.is_symlink() or not p.is_file() for p in root.iterdir()):
        raise ValueError('Unexpected candidate artifact inventory')

    def check_package(platform, filename):
        data = (root / filename).read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        expected_line = f'{digest}  {filename}'
        if (root / f'SHA256SUMS-{platform}.txt').read_text(encoding='ascii').splitlines() != [expected_line]:
            raise ValueError('Candidate package checksum mismatch')
        return data

    def check_payload(platform, content):
        evidence = json.loads((root / f'payload-scan-{platform}.json').read_text(encoding='utf-8'))
        if (evidence.get('gate') != 'candidate-payload-scan-v1'
                or evidence.get('inspected_entries', 0) < 3
                or evidence.get('sha256') != hashlib.sha256(content).hexdigest()):
            raise ValueError('Candidate does not match payload scan evidence')

    check_payload('windows', check_package('windows', win))
    check_package('linux', linux)
    with tarfile.open(root / linux, 'r:gz') as archive:
        members = archive.getmembers()
        if (len(members) != 1 or members[0].name != 'nebula-community-setup'
                or not members[0].isfile() or members[0].size > 128 * 1024 * 1024):
            raise ValueError('Unexpected Linux bundle contents')
        with archive.extractfile(members[0]) as binary:
            linux_binary = binary.read()
            check_payload('linux', linux_binary)
    debian_package.verify(check_package('debian', deb), version, linux_binary, debian_package.LICENSE.read_bytes())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    ci = sub.add_parser('ci-run')
    ci.add_argument('--sha', required=True)
    sub.add_parser('ci-jobs')
    assets = sub.add_parser('assets')
    assets.add_argument('--directory', required=True, type=Path)
    assets.add_argument('--tag', required=True)
    args = parser.parse_args()
    try:
        if args.command == 'ci-run':
            print(select_ci_run(json.load(sys.stdin), args.sha))
        elif args.command == 'ci-jobs':
            check_jobs(json.load(sys.stdin))
        else:
            verify_assets(args.directory, args.tag)
            print('Verified package inventory and scanned binary digests')
    except (ValueError, KeyError, TypeError, OSError, tarfile.TarError):
        # Keep untrusted metadata and binary contents out of build logs.
        parser.exit(1, 'Release candidate blocked by verification gate\n')


if __name__ == '__main__':
    main()

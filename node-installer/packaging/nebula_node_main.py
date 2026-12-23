"""Entry point for the packaged Windows build. One program, two executables (see nebula-node.spec):

  nebula-node-setup.exe  windowed, asks for administrator rights, opens the setup window (or runs the CLI when given arguments)
  nebula-node-update.exe windowed, no administrator rights: asks before installing an update (started at logon and daily)
  nebula-node.exe        console: the full nebula-install CLI (setup --unattended, scan, status, sync, share-proxy, ...)
"""
import sys
from pathlib import Path

from nebula_installer.cli import main


def entry() -> int:
    stem = Path(sys.executable).stem.lower()
    if stem == "nebula-node-setup" and len(sys.argv) == 1:
        return main(["wizard"])
    if stem == "nebula-node-update" and len(sys.argv) == 1:
        return main(["update", "prompt"])
    return main(sys.argv[1:])


if __name__ == "__main__":
    sys.exit(entry())

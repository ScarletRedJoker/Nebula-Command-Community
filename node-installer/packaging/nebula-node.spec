# PyInstaller spec for the Windows contributor-node build (also builds on Linux/macOS for smoke tests).
# Run from the installer folder:  pyinstaller --noconfirm --clean packaging/nebula-node.spec
# Output: dist/nebula-node/{nebula-node.exe, nebula-node-setup.exe, nebula-node-update.exe, _internal/...}. Data files keep their repo-relative paths so the
# CLI finds them under sys._MEIPASS exactly where it finds them in a checkout.
import os
import sys

HERE = os.path.abspath(os.path.join(SPECPATH, ".."))  # the installer folder
DATA = [(os.path.join(HERE, d), os.path.join("deploy", "installer", d)) for d in ("components", "features", "models", "hub")]
if os.path.exists(os.path.join(HERE, "site.json")):  # optional built-in dashboard and relay addresses
    DATA.append((os.path.join(HERE, "site.json"), os.path.join("deploy", "installer")))
ICON = os.path.join(SPECPATH, "nebula-node.ico")
ICON = ICON if os.path.exists(ICON) else None
VERSION_FILE = os.path.join(SPECPATH, "build", "version-info.txt")
VERSION_FILE = VERSION_FILE if os.path.exists(VERSION_FILE) else None

a = Analysis(
    [os.path.join(SPECPATH, "nebula_node_main.py")],
    pathex=[HERE],
    datas=DATA,
    hiddenimports=["nebula_installer.gui", "nebula_installer.setup", "nebula_installer.shareproxy", "nebula_installer.nodesteps", "nebula_installer.updater", "nebula_installer.updatenotify"],
    excludes=["pytest", "unittest", "pydoc", "doctest"],
    noarchive=False,
)
pyz = PYZ(a.pure)

common = dict(exclude_binaries=True, debug=False, strip=False, upx=False, icon=ICON, version=VERSION_FILE)
cli_exe = EXE(pyz, a.scripts, [], name="nebula-node", console=True, **common)
setup_exe = EXE(pyz, a.scripts, [], name="nebula-node-setup", console=False, uac_admin=sys.platform == "win32", **common)
update_exe = EXE(pyz, a.scripts, [], name="nebula-node-update", console=False, **common)  # update notice: runs as the signed-in user
COLLECT(cli_exe, setup_exe, update_exe, a.binaries, a.datas, strip=False, upx=False, name="nebula-node")

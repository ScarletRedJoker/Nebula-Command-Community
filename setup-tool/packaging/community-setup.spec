# PyInstaller spec for the Community setup tool: one self-contained console executable.
# Run from setup-tool:  pyinstaller --noconfirm --clean packaging/community-setup.spec
import os

HERE = os.path.abspath(os.path.join(SPECPATH, ".."))

a = Analysis(
    [os.path.join(HERE, "community_setup", "__main__.py")],
    pathex=[HERE],
    datas=[(os.path.join(HERE, "community_setup", "models.json"), "community_setup")],
    excludes=["pytest", "unittest", "pydoc", "doctest", "tkinter"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, a.binaries, a.datas, [], name="nebula-community-setup", console=True,
          debug=False, strip=False, upx=False)

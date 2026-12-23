"""Writes packaging/build/version-info.txt (Windows file version resource) from nebula_installer.__version__."""
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from nebula_installer import __version__  # noqa: E402

parts = [int(p) for p in re.findall(r"\d+", __version__)[:3]] + [int(sys.argv[1]) if len(sys.argv) > 1 else 0]
while len(parts) < 4:
    parts.insert(-1, 0)
ver = tuple(parts[:4])
text = f"""VSVersionInfo(
  ffi=FixedFileInfo(filevers={ver}, prodvers={ver}, mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0)),
  kids=[
    StringFileInfo([StringTable('040904B0', [
      StringStruct('CompanyName', 'Nebula Command'),
      StringStruct('FileDescription', 'Nebula Command node setup'),
      StringStruct('FileVersion', '{".".join(map(str, ver))}'),
      StringStruct('InternalName', 'nebula-node'),
      StringStruct('ProductName', 'Nebula Command node'),
      StringStruct('ProductVersion', '{__version__}')])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
"""
out = HERE / "build" / "version-info.txt"
out.parent.mkdir(exist_ok=True)
out.write_text(text)
print(".".join(map(str, ver)))

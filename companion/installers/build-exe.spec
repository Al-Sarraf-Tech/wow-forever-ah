# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec for a standalone Forever AH Companion binary.
# Build from the package root (the folder that contains companion/):
#   pip install pyinstaller
#   pyinstaller companion/installers/build-exe.spec
# Output: dist/forever-ah-companion(.exe)   (build machine only; not needed by users who have Python)
import os
from PyInstaller.utils.hooks import collect_submodules

ROOT = os.path.abspath(os.path.join(SPECPATH, "..", ".."))

a = Analysis(
    [os.path.join(ROOT, "companion", "uploader.py")],
    pathex=[ROOT],
    binaries=[],
    datas=[],
    hiddenimports=collect_submodules("companion"),
    hookspath=[],
    runtime_hooks=[],
    excludes=["tkinter", "unittest", "pytest"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="forever-ah-companion",
    debug=False,
    strip=False,
    upx=False,
    console=True,
)


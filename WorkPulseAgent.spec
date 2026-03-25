# -*- mode: python ; coding: utf-8 -*-
# Certifi path resolved at build time — works on Windows, Linux, macOS
import certifi
import sys

# Exclude pystray/GTK on Linux — often causes segfault in PyInstaller builds
_excludes = []
if sys.platform == "linux":
    _excludes = ["pystray", "PIL", "PIL.Image", "gi", "gi.repository"]

a = Analysis(
    ['main.py', 'storage.py'],
    pathex=[],
    binaries=[],
    datas=[(certifi.where(), 'certifi')],
    hiddenimports=['storage'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=_excludes,
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='WorkPulseAgent',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,  # UPX can cause segfaults with some libs
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,  # Set to False for production; True helps debug segfaults
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

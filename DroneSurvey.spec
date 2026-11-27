# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller recipe for the packaged Windows app.

Build it with:   build_exe.bat
Result:          dist\\DroneSurvey\\DroneSurvey.exe   (ship the whole folder)

The `webui/` page and `.env.example` travel inside the program; `.env`,
`captured_photos/` and `sample_photos/` are created next to the .exe on first
run so the user can edit and keep them.
"""

from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules, copy_metadata

project = Path(SPECPATH).resolve()

datas = [
    (str(project / "webui"), "webui"),
    (str(project / ".env.example"), "."),
    # The update check compares its own version against UPDATE_URL.
    (str(project / "VERSION"), "."),
    (str(project / "sample_photos" / "README.txt"), "sample_photos"),
]

# Packages that look up their own version via importlib.metadata.
for distribution in (
    "supabase",
    "postgrest",
    "storage3",
    "realtime",
    "google-genai",
    "mavsdk",
    "flask",
):
    try:
        datas += copy_metadata(distribution)
    except Exception:  # noqa: BLE001 - a missing optional package is not fatal
        pass

# These libraries import modules dynamically, which static analysis misses.
# `certificate` is imported inside a function (so a run without --https does not
# need the cryptography package), which means the analysis cannot see it.
hiddenimports = ["certificate"]
for package in (
    "google.genai",
    "google.auth",
    "mavsdk",
    "supabase",
    "postgrest",
    "storage3",
    "realtime",
    "grpc",
):
    try:
        hiddenimports += collect_submodules(package)
    except Exception:  # noqa: BLE001
        pass

a = Analysis(
    ["webapp.py"],
    pathex=[str(project)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "PIL", "pytest", "IPython", "matplotlib", "numpy", "pandas"],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="DroneSurvey",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(project / "assets" / "drone.ico"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="DroneSurvey",
)

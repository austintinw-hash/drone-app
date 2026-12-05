"""
paths.py
========
Where things live, both when running from source and when running from the
packaged `.exe`.

Two different folders matter:

    APP_DIR     the folder the program was started from. Next to the .exe this
                is where `.env`, `captured_photos/` and `sample_photos/` live,
                because those must survive and be editable.

    BUNDLE_DIR  read-only files that travel inside the executable (the `webui/`
                page, `.env.example`). PyInstaller unpacks them to a temporary
                folder and points `sys._MEIPASS` there.
"""

from __future__ import annotations

import sys
from pathlib import Path


def _app_dir() -> Path:
    if getattr(sys, "frozen", False):
        # The .exe itself, not the temporary extraction folder.
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


APP_DIR = _app_dir()
BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", APP_DIR))

# Handy shortcuts
ENV_FILE = APP_DIR / ".env"
ENV_EXAMPLE = BUNDLE_DIR / ".env.example"
WEBUI_DIR = BUNDLE_DIR / "webui"
SAMPLE_PHOTOS = APP_DIR / "sample_photos"

# The lens serves the Teachable Machine files itself, so a phone needs no
# internet. The first use of a link copies them here.
LENS_MODELS = APP_DIR / "lens_models"

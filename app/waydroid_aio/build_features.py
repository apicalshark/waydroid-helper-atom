"""Repository-mode fallback for build_features (overwritten by Meson on install)."""

import os
from pathlib import Path

_APP_ROOT = Path(__file__).resolve().parent.parent

APP_ID = "io.github.waydroid_aio.Desktop"
VERSION = "0.1.0"
EMBEDDED_WINDOW = True
GAMEPAD = True
PKGDATADIR = str(_APP_ROOT)
LIBDIR = "/usr/lib"
LOCALEDIR = os.environ.get("WAYDROID_AIO_LOCALEDIR", str(_APP_ROOT / "po"))

"""Tests for Vertical Slice 6: Pure-Libadwaita chrome, deprecated API elimination, GPS validation."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
APP_DIR = REPO / "app"
UI_DIR = APP_DIR / "waydroid_aio" / "ui"

if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))


def test_no_deprecated_dim_label_or_decoration_layout_in_ui():
    for path in sorted(UI_DIR.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        assert "dim-label" not in text, f"Deprecated .dim-label found in {path}"
        assert "decoration_layout=" not in text, f"Hardcoded decoration_layout found in {path}"
        assert "launch_default_for_uri" not in text, f"Deprecated launch_default_for_uri in {path}"


def test_entrypoint_uses_handles_open_not_flags_none():
    text = (APP_DIR / "waydroid_aio" / "entrypoint.py").read_text(encoding="utf-8")
    assert "Gio.ApplicationFlags.HANDLES_OPEN" in text
    assert "Gio.ApplicationFlags.FLAGS_NONE" not in text


def test_engine_styles_has_cleanup_and_no_notification_css():
    text = (APP_DIR / "waydroid_aio" / "engine" / "ui" / "styles.py").read_text(encoding="utf-8")
    assert "mode-notification-box" not in text
    assert "def cleanup(" in text
    assert "remove_provider_for_display" in text


def test_location_dialog_is_adw_dialog_and_validates_bounds():
    text = (UI_DIR / "emulator" / "location_dialog.py").read_text(encoding="utf-8")
    assert "class VirtualLocationWindow(Adw.Dialog):" in text
    assert "def validate_coordinates(" in text

    # Directly verify coordinate bounds logic without requiring GTK/gi
    tree = ast.parse(text)
    fn_node = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "validate_coordinates"
    )
    ns: dict[str, object] = {"_": lambda s: s}
    exec(compile(ast.Module(body=[fn_node], type_ignores=[]), "<location_dialog>", "exec"), ns)
    validate_coordinates = ns["validate_coordinates"]
    assert callable(validate_coordinates)

    assert validate_coordinates(37.7749, -122.4194) == (37.7749, -122.4194)
    for bad_lat, bad_lon in ((91.0, 0.0), (-90.1, 0.0), (0.0, 181.0), (0.0, -180.5)):
        with pytest.raises(ValueError):
            validate_coordinates(bad_lat, bad_lon)


def test_shared_ui_dialogs_module_exists():
    text = (UI_DIR / "dialogs.py").read_text(encoding="utf-8")
    assert "def confirm_destructive(" in text
    assert "def show_error_dialog(" in text
    assert "def escape_markup(" in text
    assert "Adw.ResponseAppearance.DESTRUCTIVE" in text

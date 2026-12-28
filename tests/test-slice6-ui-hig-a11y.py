"""Regression tests for Vertical Slice 6: Pure Libadwaita HIG, Shortcuts, A11y, ToastOverlay & Manager UX."""

from __future__ import annotations

import ast
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
UI_DIR = REPO / "app" / "waydroid_aio" / "ui"
MGR_DIR = UI_DIR / "manager"
EMU_DIR = UI_DIR / "emulator"
ENGINE_DIR = REPO / "app" / "waydroid_aio" / "engine"


def test_manager_window_busy_tokens_concurrent_batch_and_search_filter() -> None:
    text = (MGR_DIR / "instance_manager_window.py").read_text(encoding="utf-8")
    assert "_busy_tokens" in text
    assert "_set_instance_busy" in text
    assert "def _apply_search_filter" in text
    assert "notify=False" in text
    assert "SetupWizardDialog" in text
    assert "priority_banner" in text
    assert "Adw.WindowTitle" in text
    assert "*.tar.gz" in text
    assert "issue_url=" in text
    assert "website=" in text
    # Verify concurrent batch stop & delete
    assert "asyncio.gather(" in text
    # Verify delete aborts whenever stop_instance returns False
    assert "if not stopped:" in text


def test_instance_row_and_dialogs_ergonomics() -> None:
    row_text = (MGR_DIR / "instance_row.py").read_text(encoding="utf-8")
    assert "notify: bool = True" in row_text
    assert "handler_block" in row_text
    assert "Gio.Menu" in row_text

    new_dlg = (MGR_DIR / "new_instance_dialog.py").read_text(encoding="utf-8")
    assert "progress_cb=" in new_dlg
    assert "cancel_event=" in new_dlg
    assert "is_running_fn" in new_dlg
    assert "set_default_widget" in new_dlg
    assert "Adw.ToastOverlay" in new_dlg

    base_dlg = (MGR_DIR / "base_image_dialog.py").read_text(encoding="utf-8")
    assert "close-attempt" in base_dlg
    assert "set_can_close" in base_dlg
    assert "set_default_widget" in base_dlg


def test_emulator_window_toast_overlay_compact_bar_shortcuts_and_cleanup() -> None:
    emu_text = (EMU_DIR / "emulator_window.py").read_text(encoding="utf-8")
    assert "Adw.ToastOverlay" in emu_text
    assert "compact_nav_bar" in emu_text
    assert "Exit Mini Mode" in emu_text
    assert "self.unmaximize()" in emu_text
    assert "register_window_accelerators" in emu_text
    assert "present_shortcuts_dialog" in emu_text
    assert "select_next_tab" in emu_text
    assert "has_open_popover" in emu_text
    assert "style_manager.cleanup()" in emu_text
    assert "menu_manager.cleanup()" in emu_text
    assert "set_margin_top(46)" in emu_text

    tb_text = (EMU_DIR / "emulator_toolbar.py").read_text(encoding="utf-8")
    assert "Gio.Menu" in tb_text
    assert "set_menu_model" in tb_text
    assert "emulator.shortcuts" in tb_text

    drop_text = (EMU_DIR / "drop_zone_overlay.py").read_text(encoding="utf-8")
    assert "Queued {n} App Packages" in drop_text
    assert "Sending {n} files" in drop_text

    tabs_text = (EMU_DIR / "emulator_tabs.py").read_text(encoding="utf-8")
    assert "def select_next_tab" in tabs_text
    assert "def select_previous_tab" in tabs_text


def test_context_menu_cleanup_and_file_launcher_window_guard() -> None:
    menus_text = (ENGINE_DIR / "ui" / "menus.py").read_text(encoding="utf-8")
    assert "def cleanup(self)" in menus_text
    assert "unparent()" in menus_text

    prof_text = (ENGINE_DIR / "mapping_profiles_dialog.py").read_text(encoding="utf-8")
    assert "isinstance(self.parent_window, Gtk.Window)" in prof_text

    media_text = (EMU_DIR / "media_manager_dialog.py").read_text(encoding="utf-8")
    assert "isinstance(self._parent, Gtk.Window)" in media_text


def test_shared_shortcuts_registry_structure() -> None:
    src = (UI_DIR / "shortcuts.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    names = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
    assert "register_window_accelerators" in names
    assert "present_shortcuts_dialog" in names
    assert "MANAGER_SHORTCUTS" in src
    assert "EMULATOR_SHORTCUTS" in src

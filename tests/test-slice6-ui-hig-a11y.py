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


def test_slice6_clipboard_guard_stop_order_and_transfer_dismiss() -> None:
    emu_text = (EMU_DIR / "emulator_window.py").read_text(encoding="utf-8")
    assert "map_boot_error(" in emu_text
    assert "self.transfer_coordinator.clear_finished()" in emu_text
    assert "is_eco_active=lambda: self._eco_mode" in emu_text
    assert "Stop Android Instance?" in emu_text
    assert "Stopping Android Instance {name}…" in emu_text
    assert "def set_always_on_top(self, enabled: bool) -> bool:" in emu_text
    assert "present_toast(" in emu_text

    # Clipboard sync enabled must be checked in _sync_host_clipboard_to_android and _on_host_clipboard_text_ready
    assert emu_text.count("if not self._clipboard_sync_enabled:") >= 3

    # stop_container_and_unmount must call bridge.stop_instance before session.close
    stop_idx = emu_text.index("async def stop_container_and_unmount")
    next_def = emu_text.index("def open_diagnostics", stop_idx)
    stop_block = emu_text[stop_idx:next_def]
    assert stop_block.index("await self.bridge.stop_instance(cfg)") < stop_block.index(
        "await self.session.close()"
    )


def test_slice6_media_manager_and_device_settings_polish() -> None:
    media_text = (EMU_DIR / "media_manager_dialog.py").read_text(encoding="utf-8")
    assert "self._mkdir_btn.set_sensitive(is_remote)" in media_text
    assert "self._search_entry.set_sensitive(is_remote)" in media_text
    assert "self._row_checks" in media_text
    assert "chk.set_active(False)" in media_text
    assert "present_toast(self.toast_overlay, msg)" in media_text
    assert media_text.count("set_accessible_label(") >= 10

    settings_text = (EMU_DIR / "device_settings_dialog.py").read_text(encoding="utf-8")
    assert "is_eco_active: bool | Callable[[], bool] = False" in settings_text
    assert "eco=eco," in settings_text
    assert "Regenerate Device Identity?" in settings_text
    assert "Device identity regenerated" in settings_text
    assert "if not ok:" in settings_text
    assert "if not ok and fps_val:" not in settings_text
    assert "present_toast(self.toast_overlay, message, assertive=True)" in settings_text
    assert settings_text.count("set_accessible_label(") >= 2


def test_slice6_a11y_wiring_and_present_toast_announcements() -> None:
    dialogs_text = (UI_DIR / "dialogs.py").read_text(encoding="utf-8")
    assert "def present_toast(" in dialogs_text
    assert "a11y.announce(" in dialogs_text

    config_text = (ENGINE_DIR / "widgets" / "config.py").read_text(encoding="utf-8")
    assert "set_labelled_by(" in config_text
    assert "set_accessible_description(" in config_text

    mgr_text = (MGR_DIR / "instance_manager_window.py").read_text(encoding="utf-8")
    assert "set_accessible_label(self._stagger_spin," in mgr_text
    assert "present_toast(self.toast_overlay, message)" in mgr_text

    diag_text = (UI_DIR / "diagnostics_dialog.py").read_text(encoding="utf-8")
    assert "set_accessible_label(refresh_btn," in diag_text
    assert "set_accessible_label(copy_btn," in diag_text
    assert "present_toast(self._toast_overlay," in diag_text

    ext_text = (MGR_DIR / "extension_view.py").read_text(encoding="utf-8")
    assert "set_accessible_label(self.clear_cache_btn," in ext_text
    assert "set_accessible_label(self.refresh_btn," in ext_text


def test_slice6_ast_guard_no_direct_adw_toast_new_outside_dialogs() -> None:
    """Every toast must route through `present_toast` in `ui/dialogs.py` so markup is escaped."""
    app_root = REPO / "app" / "waydroid_aio"
    allowed = (UI_DIR / "dialogs.py").resolve()
    violations: list[str] = []
    for py_file in sorted(app_root.rglob("*.py")):
        if py_file.resolve() == allowed:
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "new"
                and isinstance(node.func.value, ast.Attribute)
                and node.func.value.attr == "Toast"
                and isinstance(node.func.value.value, ast.Name)
                and node.func.value.value.id == "Adw"
            ):
                rel = py_file.relative_to(REPO)
                violations.append(f"{rel}:{node.lineno}")
    assert not violations, f"Direct Adw.Toast.new() calls found outside ui/dialogs.py: {violations}"


def test_slice6_ast_guard_icon_only_buttons_have_accessible_labels() -> None:
    """Every icon-only Gtk.Button / ToggleButton / MenuButton must set an accessible label."""
    button_types = {"Button", "ToggleButton", "MenuButton"}
    violations: list[str] = []

    for root_dir in (UI_DIR, ENGINE_DIR):
        for py_file in sorted(root_dir.rglob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for fn in (
                n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
            ):
                labeled_targets: set[str] = set()
                has_any_a11y_call = False
                for sub in ast.walk(fn):
                    if isinstance(sub, ast.Call):
                        func = sub.func
                        if (isinstance(func, ast.Name) and func.id == "set_accessible_label") or (
                            isinstance(func, ast.Attribute) and func.attr == "set_accessible_label"
                        ):
                            has_any_a11y_call = True
                            if sub.args:
                                labeled_targets.add(ast.unparse(sub.args[0]))

                for stmt in ast.walk(fn):
                    if not isinstance(stmt, ast.Assign) or len(stmt.targets) != 1:
                        continue
                    call = stmt.value
                    if not (
                        isinstance(call, ast.Call)
                        and isinstance(call.func, ast.Attribute)
                        and isinstance(call.func.value, ast.Name)
                        and call.func.value.id == "Gtk"
                        and call.func.attr in button_types
                    ):
                        continue
                    kw_names = {kw.arg for kw in call.keywords if kw.arg}
                    if "icon_name" not in kw_names:
                        continue
                    if "label" in kw_names or "child" in kw_names:
                        continue
                    target_expr = ast.unparse(stmt.targets[0])
                    if target_expr not in labeled_targets:
                        rel = py_file.relative_to(REPO)
                        violations.append(
                            f"{rel}:{stmt.lineno} ({target_expr}, a11y_in_fn={has_any_a11y_call})"
                        )
    assert not violations, f"Unlabeled icon-only buttons found: {violations}"


def test_selinux_dialog_wraps_textview_and_body_in_scrolled_window() -> None:
    """Prevent 4070px AdwFloatingSheet overflow in open_selinux_binder_dialog."""
    mgr_src = (MGR_DIR / "instance_manager_window.py").read_text(encoding="utf-8")
    tree = ast.parse(mgr_src, filename="instance_manager_window.py")
    target_fn = next(
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "open_selinux_binder_dialog"
    )
    fn_src = ast.get_source_segment(mgr_src, target_fn) or ""
    assert "cmd_scroll = Gtk.ScrolledWindow(" in fn_src
    assert "cmd_scroll.set_child(cmd_view)" in fn_src
    assert "cmd_frame.set_child(cmd_scroll)" in fn_src
    assert "body_scroll = Gtk.ScrolledWindow(" in fn_src
    assert "body_scroll.set_child(body)" in fn_src
    assert "tv.set_content(body_scroll)" in fn_src


def test_ast_guard_no_unescaped_ampersands_in_adw_markup_widgets() -> None:
    """Adw.PreferencesGroup and markup-enabled Adw.*Row widgets must escape '&'."""
    row_types = {"ActionRow", "ExpanderRow", "SwitchRow", "ComboRow", "SpinRow"}
    violations: list[str] = []

    for py_file in sorted(UI_DIR.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            attr = func.attr if isinstance(func, ast.Attribute) else ""
            if attr == "PreferencesGroup":
                for kw in node.keywords:
                    if kw.arg in ("title", "description"):
                        expr = ast.unparse(kw.value)
                        if (
                            "&" in expr
                            and "&amp;" not in expr
                            and "escape_markup" not in expr
                            and "markup_escape_text" not in expr
                        ):
                            rel = py_file.relative_to(REPO)
                            violations.append(
                                f"{rel}:{node.lineno}: PreferencesGroup({kw.arg}={expr})"
                            )
            elif attr in row_types:
                use_markup_false = any(
                    kw.arg == "use_markup"
                    and isinstance(kw.value, ast.Constant)
                    and kw.value.value is False
                    for kw in node.keywords
                )
                if use_markup_false:
                    continue
                for kw in node.keywords:
                    if kw.arg in ("title", "subtitle"):
                        expr = ast.unparse(kw.value)
                        if (
                            "&" in expr
                            and "&amp;" not in expr
                            and "escape_markup" not in expr
                            and "markup_escape_text" not in expr
                        ):
                            rel = py_file.relative_to(REPO)
                            violations.append(f"{rel}:{node.lineno}: {attr}({kw.arg}={expr})")

    assert not violations, f"Unescaped '&' in Pango-markup Libadwaita widgets: {violations}"

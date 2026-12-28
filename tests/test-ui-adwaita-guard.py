"""Guard tests for pure-Libadwaita `waydroid_aio.ui.*` and `entrypoint.py` modules."""

from __future__ import annotations

import ast
import py_compile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
APP_DIR = REPO / "app"
PKG_DIR = APP_DIR / "waydroid_aio"
UI_DIR = PKG_DIR / "ui"
MANAGER_DIR = UI_DIR / "manager"
EMULATOR_DIR = UI_DIR / "emulator"
ENTRYPOINT_FILE = PKG_DIR / "entrypoint.py"

EXPECTED_MANAGER_FILES = (
    "__init__.py",
    "instance_manager_window.py",
    "instance_row.py",
    "new_instance_dialog.py",
    "base_image_dialog.py",
    "extension_view.py",
    "gsf_dialog.py",
    "setup_wizard_dialog.py",
)

EXPECTED_ROOT_UI_FILES = (
    "__init__.py",
    "a11y.py",
    "dialogs.py",
    "diagnostics_dialog.py",
    "shortcuts.py",
)

EXPECTED_EMULATOR_FILES = (
    "__init__.py",
    "emulator_window.py",
    "emulator_toolbar.py",
    "emulator_tabs.py",
    "device_settings_dialog.py",
    "location_dialog.py",
    "media_manager_dialog.py",
    "sync_popover.py",
    "drop_zone_overlay.py",
    "perf_hud_overlay.py",
)

FORBIDDEN_TOKENS = (
    "ThemeController",
    "theme-bluestacks",
    "bluestacks.css",
    "adwaita.css",
    "BlueStacksSidebar",
    "bs-sidebar",
    "instance-row-card",
    "waydroid_helper",
    "compat_widget",
    "Gtk.CssProvider",
    "com.jaoushingan.WaydroidHelper",
)

FORBIDDEN_DEPRECATED_APIS = (
    "Gtk.Spinner",
    "load_from_data",
    "get_style_context",
    "lookup_color",
    "Adw.PreferencesWindow",
)

EXPECTED_EXPORTS = (
    "InstanceManagerWindow",
    "InstanceRow",
    "NewInstanceDialog",
    "BaseImageDialog",
    "ExtensionView",
    "GsfDialog",
)


def _module_exists(dotted: str) -> bool:
    """Return True if dotted module name under `waydroid_aio` resolves to a real module or package."""
    parts = dotted.split(".")
    if not parts or parts[0] != "waydroid_aio":
        return False
    base = APP_DIR.joinpath(*parts)
    if base.with_suffix(".py").is_file():
        return True
    if base.is_dir() and (base / "__init__.py").is_file():
        return True
    return False


def _resolve_relative_module(file_path: Path, level: int, module: str | None) -> str:
    rel_parts = file_path.relative_to(APP_DIR).with_suffix("").parts
    pkg_parts = rel_parts[:-1]  # directory package parts
    if level > len(pkg_parts):
        return ""
    base_parts = pkg_parts[: len(pkg_parts) - (level - 1)]
    if module:
        return ".".join((*base_parts, *module.split(".")))
    return ".".join(base_parts)


def test_manager_files_exist_and_compile():
    """All 6 ui/manager modules and package __init__.py files must exist and compile cleanly."""
    assert (UI_DIR / "__init__.py").is_file(), f"Missing {UI_DIR / '__init__.py'}"
    py_compile.compile(str(UI_DIR / "__init__.py"), doraise=True)

    assert MANAGER_DIR.is_dir(), f"Missing manager UI directory: {MANAGER_DIR}"
    for name in EXPECTED_MANAGER_FILES:
        path = MANAGER_DIR / name
        assert path.is_file(), f"Missing expected manager module: {path}"
        py_compile.compile(str(path), doraise=True)


def test_manager_has_zero_forbidden_tokens():
    """Zero custom CSS theme, ThemeController, or legacy waydroid_helper/compat_widget tokens."""
    assert MANAGER_DIR.is_dir(), f"Missing manager UI directory: {MANAGER_DIR}"
    py_files = sorted(MANAGER_DIR.rglob("*.py"))
    assert py_files, "No Python files found in ui/manager"

    for path in py_files:
        text = path.read_text(encoding="utf-8")
        for token in FORBIDDEN_TOKENS:
            assert token not in text, f"Forbidden token {token!r} found in {path}"


def test_manager_imports_resolve_to_real_waydroid_aio_modules():
    """AST check: every waydroid_aio.* (and relative) import in ui/manager/** resolves on disk."""
    assert MANAGER_DIR.is_dir(), f"Missing manager UI directory: {MANAGER_DIR}"
    py_files = sorted(MANAGER_DIR.rglob("*.py"))
    assert py_files, "No Python files found in ui/manager"

    for path in py_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "waydroid_aio" or alias.name.startswith("waydroid_aio."):
                        assert _module_exists(alias.name), (
                            f"Unresolved import {alias.name!r} in {path}"
                        )
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    resolved = _resolve_relative_module(path, node.level, node.module)
                    if not resolved:
                        raise AssertionError(
                            f"Invalid relative import (level={node.level}, module={node.module!r}) in {path}"
                        )
                    if node.module:
                        assert _module_exists(resolved), (
                            f"Unresolved relative import {resolved!r} in {path}"
                        )
                    else:
                        for alias in node.names:
                            candidate = f"{resolved}.{alias.name}"
                            assert _module_exists(candidate) or _module_exists(resolved), (
                                f"Unresolved relative import {candidate!r} in {path}"
                            )
                elif node.module and (
                    node.module == "waydroid_aio" or node.module.startswith("waydroid_aio.")
                ):
                    assert _module_exists(node.module), (
                        f"Unresolved from-import {node.module!r} in {path}"
                    )


def test_manager_pure_adwaita_class_hierarchy_and_exports():
    """Verify native Libadwaita base classes and package exports via AST."""
    init_path = MANAGER_DIR / "__init__.py"
    assert init_path.is_file(), f"Missing {init_path}"
    init_text = init_path.read_text(encoding="utf-8")
    for symbol in EXPECTED_EXPORTS:
        assert symbol in init_text, f"Expected export {symbol!r} in {init_path}"

    expected_bases = {
        "instance_manager_window.py": ("InstanceManagerWindow", "Adw.ApplicationWindow"),
        "instance_row.py": ("InstanceRow", "Adw.ActionRow"),
        "new_instance_dialog.py": ("NewInstanceDialog", "Adw.Dialog"),
        "base_image_dialog.py": ("BaseImageDialog", "Adw.Dialog"),
        "extension_view.py": ("ExtensionView", "Adw.PreferencesPage"),
        "gsf_dialog.py": ("GsfDialog", "Adw.Dialog"),
    }

    for filename, (cls_name, expected_base) in expected_bases.items():
        path = MANAGER_DIR / filename
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        found = False
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and node.name == cls_name:
                bases = [ast.unparse(b) for b in node.bases]
                assert expected_base in bases, (
                    f"{cls_name} in {filename} must inherit {expected_base}, got {bases}"
                )
                found = True
                break
        assert found, f"Class {cls_name} not found in {path}"


def test_emulator_ui_pure_adwaita_and_compiles():
    """All 10 ui/emulator modules and entrypoint.py compile, resolve imports, and are pure Adwaita."""
    assert EMULATOR_DIR.is_dir(), f"Missing emulator UI directory: {EMULATOR_DIR}"
    assert ENTRYPOINT_FILE.is_file(), f"Missing entrypoint module: {ENTRYPOINT_FILE}"

    target_files: list[Path] = []
    for name in EXPECTED_EMULATOR_FILES:
        path = EMULATOR_DIR / name
        assert path.is_file(), f"Missing expected emulator module: {path}"
        target_files.append(path)
    target_files.append(ENTRYPOINT_FILE)

    for path in target_files:
        py_compile.compile(str(path), doraise=True)
        text = path.read_text(encoding="utf-8")
        for token in FORBIDDEN_TOKENS:
            assert token not in text, f"Forbidden token {token!r} found in {path}"
        assert ".bs-" not in text, f"Forbidden '.bs-' CSS token found in {path}"

        tree = ast.parse(text, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "waydroid_aio" or alias.name.startswith("waydroid_aio."):
                        assert _module_exists(alias.name), (
                            f"Unresolved import {alias.name!r} in {path}"
                        )
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    resolved = _resolve_relative_module(path, node.level, node.module)
                    assert resolved, (
                        f"Invalid relative import (level={node.level}, module={node.module!r}) in {path}"
                    )
                    if node.module:
                        assert _module_exists(resolved), (
                            f"Unresolved relative import {resolved!r} in {path}"
                        )
                    else:
                        for alias in node.names:
                            candidate = f"{resolved}.{alias.name}"
                            assert _module_exists(candidate) or _module_exists(resolved), (
                                f"Unresolved relative import {candidate!r} in {path}"
                            )
                elif node.module and (
                    node.module == "waydroid_aio" or node.module.startswith("waydroid_aio.")
                ):
                    assert _module_exists(node.module), (
                        f"Unresolved from-import {node.module!r} in {path}"
                    )

    init_text = (EMULATOR_DIR / "__init__.py").read_text(encoding="utf-8")
    assert "EmulatorWindow" in init_text, (
        "EmulatorWindow must be exported by ui/emulator/__init__.py"
    )

    win_tree = ast.parse(
        (EMULATOR_DIR / "emulator_window.py").read_text(encoding="utf-8"),
        filename=str(EMULATOR_DIR / "emulator_window.py"),
    )
    found_window = False
    for node in win_tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "EmulatorWindow":
            bases = [ast.unparse(b) for b in node.bases]
            assert "Adw.ApplicationWindow" in bases, (
                f"EmulatorWindow must inherit Adw.ApplicationWindow, got {bases}"
            )
            assert "MappingWindowBase" in bases, (
                f"EmulatorWindow must inherit MappingWindowBase, got {bases}"
            )
            found_window = True
            break
    assert found_window, "Class EmulatorWindow not found in emulator_window.py"


def test_all_ui_modules_recursive_pure_adwaita_and_no_deprecated_apis():
    """Recursively verify every Python file under ui/ has zero forbidden tokens or deprecated APIs."""
    ui_files = sorted(UI_DIR.rglob("*.py"))
    assert ui_files, f"No Python files found under {UI_DIR}"
    for path in ui_files:
        py_compile.compile(str(path), doraise=True)
        text = path.read_text(encoding="utf-8")
        for token in FORBIDDEN_TOKENS:
            assert token not in text, f"Forbidden token {token!r} found in {path}"
        for api in FORBIDDEN_DEPRECATED_APIS:
            assert api not in text, f"Deprecated GTK4/Adw API {api!r} found in {path}"

    engine_dir = PKG_DIR / "engine"
    for path in sorted(engine_dir.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        for api in FORBIDDEN_DEPRECATED_APIS:
            assert api not in text, f"Deprecated GTK4/Adw API {api!r} found in {path}"


def test_accessibility_helper_and_ast_hig_guards():
    """Verify shared a11y/shortcuts modules, PerfHudOverlay status role, and native Gio.Menu chrome."""
    a11y_path = UI_DIR / "a11y.py"
    shortcuts_path = UI_DIR / "shortcuts.py"
    assert a11y_path.is_file(), "Missing shared ui/a11y.py helper"
    assert shortcuts_path.is_file(), "Missing shared ui/shortcuts.py registry"

    a11y_text = a11y_path.read_text(encoding="utf-8")
    assert "AccessibleProperty.LABEL" in a11y_text
    assert "AccessibleRelation.LABELLED_BY" in a11y_text
    assert "announce" in a11y_text

    perf_text = (EMULATOR_DIR / "perf_hud_overlay.py").read_text(encoding="utf-8")
    assert "AccessibleRole.STATUS" in perf_text
    assert 'Gtk.Label(label="|")' not in perf_text

    gamepad_text = (PKG_DIR / "engine" / "gamepad_settings.py").read_text(encoding="utf-8")
    assert "present_subpage" not in gamepad_text
    assert "close_subpage" not in gamepad_text

    # AST check: InstanceManagerWindow and EmulatorToolbar must not define manual menubar builders
    mgr_tree = ast.parse((MANAGER_DIR / "instance_manager_window.py").read_text(encoding="utf-8"))
    mgr_funcs = {n.name for n in ast.walk(mgr_tree) if isinstance(n, ast.FunctionDef)}
    assert "_build_icon_menu_button" not in mgr_funcs

    tb_tree = ast.parse((EMULATOR_DIR / "emulator_toolbar.py").read_text(encoding="utf-8"))
    tb_funcs = {n.name for n in ast.walk(tb_tree) if isinstance(n, ast.FunctionDef)}
    assert "_text_menu" not in tb_funcs

    # Verify application metadata is set in entrypoint.py
    ep_text = ENTRYPOINT_FILE.read_text(encoding="utf-8")
    assert "GLib.set_application_name" in ep_text
    assert "GLib.set_prgname" in ep_text


def test_root_ui_modules_markup_helpers_and_shortcut_contracts():
    """Verify root UI modules, plain-text/lifecycle helpers in dialogs.py, and shortcut action contracts."""
    for name in EXPECTED_ROOT_UI_FILES:
        path = UI_DIR / name
        assert path.is_file(), f"Missing expected root UI module: {path}"
        py_compile.compile(str(path), doraise=True)

    dialogs_tree = ast.parse((UI_DIR / "dialogs.py").read_text(encoding="utf-8"))
    dialog_defs = {
        n.name for n in dialogs_tree.body if isinstance(n, (ast.FunctionDef, ast.ClassDef))
    }
    for required in (
        "escape_markup",
        "show_plain_toast",
        "set_banner_title",
        "create_action_row",
        "prompt_text",
        "DialogTaskTracker",
    ):
        assert required in dialog_defs, f"Missing Slice 6 helper {required!r} in ui/dialogs.py"

    # AST shortcut contract: every manager.<action> in MANAGER_SHORTCUTS must be registered in InstanceManagerWindow
    shortcuts_text = (UI_DIR / "shortcuts.py").read_text(encoding="utf-8")
    shortcuts_tree = ast.parse(shortcuts_text)
    mgr_shortcut_actions: set[str] = set()
    for node in ast.walk(shortcuts_tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value.startswith("manager."):
                mgr_shortcut_actions.add(node.value.split(".", 1)[1])
    mgr_text = (MANAGER_DIR / "instance_manager_window.py").read_text(encoding="utf-8")
    for action_name in sorted(mgr_shortcut_actions):
        assert f'"{action_name}"' in mgr_text, (
            f"Manager shortcut action {action_name!r} in ui/shortcuts.py is not registered in InstanceManagerWindow"
        )

    # Core package must remain strictly headless (zero gi/GTK/GLib imports)
    core_dir = PKG_DIR / "core"
    for path in sorted(core_dir.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name != "gi" and not alias.name.startswith("gi."), (
                        f"Headless core module {path} must not import {alias.name!r}"
                    )
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert mod != "gi" and not mod.startswith("gi."), (
                    f"Headless core module {path} must not import from {mod!r}"
                )

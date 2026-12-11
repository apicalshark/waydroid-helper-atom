"""Tests for the vendored `waydroid_aio.engine` layer."""

from __future__ import annotations

import ast
import py_compile
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
APP_DIR = REPO / "app"
PKG_DIR = APP_DIR / "waydroid_aio"
ENGINE_DIR = PKG_DIR / "engine"
CORE_DIR = PKG_DIR / "core"

if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

FORBIDDEN_STRINGS = (
    "waydroid_helper",
    "compat_widget",
    "cage_command",
    "com.jaoushingan.WaydroidHelper",
)

FORBIDDEN_FILES = (
    "cage_command.py",
    "emulator_window.py",
    "emulator_toolbar.py",
    "emulator_tabs.py",
    "emulator_device_settings.py",
    "emulator_location_dialog.py",
)

REQUIRED_ENGINE_MODULES = (
    "__init__.py",
    "embedded_session.py",
    "viewport.py",
    "host_ime.py",
    "desktop_ime_setup.py",
    "emulator_display.py",
    "emulator_location.py",
    "emulator_gamepad.py",
    "emulator_tasks.py",
    "emulator_preferences.py",
    "emulator_tools.py",
    "input_recording.py",
    "mapping_profiles.py",
    "mapping_panel.py",
    "mapping_profiles_dialog.py",
    "gamepad_preview.py",
    "gamepad_settings.py",
    "scrcpy_lifecycle.py",
    "window_input_router.py",
    "workspace_manager.py",
    "mode_controller.py",
    "input_event_factory.py",
    "widget_capabilities.py",
    "widget_layout_key_codec.py",
    "widget_layout_service.py",
    "widget_mapping_registrar.py",
    "widget_settings_popover.py",
    "widget_transparency_controller.py",
    "mapping_window_base.py",
)


def _module_exists(dotted: str) -> bool:
    parts = dotted.split(".")
    base = APP_DIR.joinpath(*parts)
    if base.with_suffix(".py").is_file():
        return True
    if base.is_dir() and (base / "__init__.py").is_file():
        return True
    return False


def test_engine_files_compile_and_drop_legacy_imports():
    """All >=50 engine .py files must compile cleanly with zero legacy references."""
    assert ENGINE_DIR.is_dir(), f"Missing engine directory: {ENGINE_DIR}"
    py_files = sorted(ENGINE_DIR.rglob("*.py"))
    assert len(py_files) >= 50, f"Expected >= 50 engine .py files, found {len(py_files)}"

    top_level = {p.name for p in py_files if p.parent == ENGINE_DIR}
    for required in REQUIRED_ENGINE_MODULES:
        assert required in top_level, f"Missing required engine module: {required}"

    for forbidden_name in FORBIDDEN_FILES:
        matches = list(ENGINE_DIR.rglob(forbidden_name))
        assert not matches, f"Forbidden UI/legacy file vendored: {matches}"

    assert not (ENGINE_DIR / "platform" / "x11").exists(), "Must not vendor platform/x11"
    assert not (ENGINE_DIR / "platform" / "wayland").exists(), "Must not vendor platform/wayland"

    for path in py_files:
        py_compile.compile(str(path), doraise=True)
        text = path.read_text(encoding="utf-8")
        for forbidden in FORBIDDEN_STRINGS:
            assert forbidden not in text, (
                f"Forbidden reference {forbidden!r} found in {path.relative_to(REPO)}"
            )


def test_engine_assets_present():
    """Vendored scrcpy-server and task-monitor.dex assets must be present."""
    scrcpy_server = ENGINE_DIR / "third_party" / "scrcpy-server"
    scrcpy_license = ENGINE_DIR / "third_party" / "LICENSE"
    task_monitor = ENGINE_DIR / "android" / "task-monitor.dex"

    assert scrcpy_server.is_file(), f"Missing {scrcpy_server}"
    assert scrcpy_license.is_file(), f"Missing {scrcpy_license}"
    assert task_monitor.is_file(), f"Missing {task_monitor}"


def test_engine_embedded_session_signature():
    """EmbeddedSession.__init__ must accept instance_id and slot and import InstanceService."""
    session_path = ENGINE_DIR / "embedded_session.py"
    assert session_path.is_file(), f"Missing {session_path}"

    tree = ast.parse(session_path.read_text(encoding="utf-8"), filename=str(session_path))

    imported_instance_service = False
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "waydroid_aio.core.instance_service":
            if any(alias.name == "InstanceService" for alias in node.names):
                imported_instance_service = True

    assert imported_instance_service, (
        "embedded_session.py must import InstanceService from waydroid_aio.core.instance_service"
    )

    session_cls = None
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "EmbeddedSession":
            session_cls = node
            break
    assert session_cls is not None, "EmbeddedSession class not found in embedded_session.py"

    init_fn = None
    for node in session_cls.body:
        if isinstance(node, ast.FunctionDef) and node.name == "__init__":
            init_fn = node
            break
    assert init_fn is not None, "EmbeddedSession.__init__ not found"

    arg_names = [a.arg for a in init_fn.args.args] + [a.arg for a in init_fn.args.kwonlyargs]
    assert "instance_id" in arg_names, f"EmbeddedSession.__init__ missing instance_id: {arg_names}"
    assert "slot" in arg_names, f"EmbeddedSession.__init__ missing slot: {arg_names}"


def test_engine_internal_imports_resolve():
    """Every internal waydroid_aio.* and relative import in engine/** must resolve to a real module."""
    assert ENGINE_DIR.is_dir(), f"Missing engine directory: {ENGINE_DIR}"
    unresolved: list[str] = []

    for path in sorted(ENGINE_DIR.rglob("*.py")):
        rel_parts = path.relative_to(APP_DIR).with_suffix("").parts
        if rel_parts[-1] == "__init__":
            pkg_parts = rel_parts[:-1]
        else:
            pkg_parts = rel_parts[:-1]

        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "waydroid_aio" or alias.name.startswith("waydroid_aio."):
                        if not _module_exists(alias.name):
                            unresolved.append(f"{path.relative_to(REPO)}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                if node.level and node.level > 0:
                    up = node.level - 1
                    base_parts = pkg_parts[: len(pkg_parts) - up] if up > 0 else pkg_parts
                    target_parts = list(base_parts)
                    if node.module:
                        target_parts.extend(node.module.split("."))
                    dotted = ".".join(target_parts)
                    if node.module:
                        if not _module_exists(dotted):
                            unresolved.append(
                                f"{path.relative_to(REPO)}: from {'.' * node.level}{node.module}"
                            )
                    else:
                        for alias in node.names:
                            if alias.name == "*":
                                continue
                            candidate = f"{dotted}.{alias.name}" if dotted else alias.name
                            if not _module_exists(candidate) and not _module_exists(dotted):
                                unresolved.append(
                                    f"{path.relative_to(REPO)}: from {'.' * node.level} import {alias.name}"
                                )
                elif node.module and (
                    node.module == "waydroid_aio" or node.module.startswith("waydroid_aio.")
                ):
                    if not _module_exists(node.module):
                        unresolved.append(f"{path.relative_to(REPO)}: from {node.module}")

    assert not unresolved, "Unresolved internal imports:\n" + "\n".join(unresolved)


def test_core_still_has_zero_gi_imports():
    """Core layer must remain 100% zero-gi after engine vendoring."""
    for path in sorted(CORE_DIR.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] != "gi", f"gi import in {path}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] != "gi", f"gi import in {path}"


def test_engine_config_dir_scoped_to_instance(tmp_path, monkeypatch):
    """ConfigManager must persist under <InstanceRoot>/helper-config when WAYDROID_AIO_INSTANCE_DIR is set."""
    from waydroid_aio.engine.config.file_manager import ConfigManager, resolve_config_dir

    inst_root = tmp_path / "instances" / "slot1"
    monkeypatch.setenv("WAYDROID_AIO_INSTANCE_DIR", str(inst_root))

    assert resolve_config_dir() == inst_root / "helper-config"
    mgr = ConfigManager()
    assert mgr.set_value("default_handler.mouse_hover", True)
    assert (inst_root / "helper-config" / "config.json").is_file()
    assert mgr.get_value("default_handler.mouse_hover") is True


def test_engine_pure_python_runtime_imports():
    """Core engine event bus, control_msg, scrcpy path, and ProfileLibrary work cleanly."""
    from waydroid_aio.engine.core.control_msg import InjectKeycodeMsg
    from waydroid_aio.engine.core.event_bus import Event, EventBus, EventType
    from waydroid_aio.engine.mapping_profiles import ProfileLibrary
    from waydroid_aio.engine.scrcpy_lifecycle import ScrcpyLifecycle, get_scrcpy_server_path

    assert Path(get_scrcpy_server_path()).is_file()
    assert ScrcpyLifecycle is not None
    assert InjectKeycodeMsg is not None
    assert ProfileLibrary is not None

    bus = EventBus()
    seen: list[str] = []
    bus.subscribe(EventType.CONTROL_MSG, lambda ev: seen.append(ev.data))
    bus.emit(Event(EventType.CONTROL_MSG, None, "ok"))
    assert seen == ["ok"]


def test_emulator_tools_forwards_instance_id_and_slot_to_virtual_location():
    """EmulatorTools.__init__ must accept instance_id/slot and forward them to VirtualLocation."""
    tools_path = ENGINE_DIR / "emulator_tools.py"
    tree = ast.parse(tools_path.read_text(encoding="utf-8"), filename=str(tools_path))

    tools_cls = next(
        (n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "EmulatorTools"),
        None,
    )
    assert tools_cls is not None, "EmulatorTools class not found"

    init_fn = next(
        (n for n in tools_cls.body if isinstance(n, ast.FunctionDef) and n.name == "__init__"),
        None,
    )
    assert init_fn is not None, "EmulatorTools.__init__ not found"

    arg_names = [a.arg for a in init_fn.args.args] + [a.arg for a in init_fn.args.kwonlyargs]
    assert "instance_id" in arg_names, f"EmulatorTools.__init__ missing instance_id: {arg_names}"
    assert "slot" in arg_names, f"EmulatorTools.__init__ missing slot: {arg_names}"

    vloc_calls = [
        node
        for node in ast.walk(init_fn)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "VirtualLocation"
    ]
    assert vloc_calls, "EmulatorTools.__init__ must instantiate VirtualLocation"
    kw_names = {kw.arg for kw in vloc_calls[0].keywords if kw.arg}
    assert {"instance_id", "slot"}.issubset(kw_names), (
        f"VirtualLocation call must forward instance_id and slot, got {kw_names}"
    )



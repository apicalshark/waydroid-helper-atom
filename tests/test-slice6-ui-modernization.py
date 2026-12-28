"""Regression tests for Vertical Slice 6: Pure Libadwaita HIG, A11y, Adaptive Chrome & Modern APIs."""

from __future__ import annotations

import ast
import asyncio
import subprocess
from pathlib import Path
from typing import Any

from waydroid_aio.core.boot_state import (
    BootPhase,
    BootStateMachine,
    RecoveryAction,
    map_boot_error,
)
from waydroid_aio.core.bridge_client import BridgeError
from waydroid_aio.core.transfer_coordinator import TransferCoordinator

REPO = Path(__file__).resolve().parents[1]
UI_DIR = REPO / "app" / "waydroid_aio" / "ui"
ENGINE_DIR = REPO / "app" / "waydroid_aio" / "engine"


def test_boot_state_machine_starting_bridge_and_failure_recovery() -> None:
    seen: list[BootPhase] = []
    sm = BootStateMachine()
    sm.on_change(lambda st: seen.append(st.phase))

    s1 = sm.transition(BootPhase.STARTING_BRIDGE)
    assert s1.busy is True
    assert "Bridge" in s1.title
    assert "Android Instance" in s1.description

    s2 = sm.fail("Custom desc", title="Custom Title", error_detail="Restart failed")
    assert s2.phase == BootPhase.ERROR
    assert s2.title == "Custom Title"
    assert s2.description == "Custom desc"
    assert s2.error_detail == "Restart failed"
    assert RecoveryAction.RETRY in s2.recovery_actions
    assert RecoveryAction.OPEN_DIAGNOSTICS in s2.recovery_actions
    assert seen == [BootPhase.STARTING_BRIDGE, BootPhase.ERROR]


def test_map_boot_error_classifies_common_failures() -> None:
    title, desc, detail = map_boot_error(
        TimeoutError("timed out waiting for adb"), operation="start"
    )
    assert "Timed Out" in title
    assert "timed out" in desc
    assert "timed out" in detail

    title2, desc2, _ = map_boot_error(
        BridgeError(126, "Cancelled by user", cancelled=True), operation="stop"
    )
    assert "Authorization Cancelled" in title2
    assert "Cancelled" in desc2

    title3, desc3, detail3 = map_boot_error(
        subprocess.CalledProcessError(1, ["waydroid"], stderr="boom"), operation="restart"
    )
    assert "Restart" in title3
    assert "exit code 1" in desc3
    assert "boom" in detail3


def test_transfer_coordinator_retry_prunes_superseded_failed_task() -> None:
    async def _exercise() -> None:
        coord = TransferCoordinator(get_serial=lambda: "127.0.0.1:5555")
        task = coord.enqueue_push(Path("/tmp/nonexistent-slice6.bin"), "/sdcard/Download")
        coord.cancel_task(task.id)
        task.status = "failed"
        task.error = "simulated error"
        assert len(coord.failed_tasks) == 1

        retried = coord.retry_task(task.id)
        assert retried is not None
        assert retried.id != task.id
        assert all(t.id != task.id for t in coord.tasks)
        assert len(coord.failed_tasks) == 0
        coord.cancel_task(retried.id)
        await asyncio.sleep(0)

    asyncio.run(_exercise())


def test_media_manager_banner_dismisses_non_retryable_failed_task() -> None:
    src = (UI_DIR / "emulator" / "media_manager_dialog.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    methods: dict[str, ast.FunctionDef] = {}
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "MediaManagerDialog":
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name in {
                    "_sync_transfer_banner",
                    "_on_banner_action",
                }:
                    methods[item.name] = item
    assert set(methods) == {"_sync_transfer_banner", "_on_banner_action"}

    ns: dict[str, Any] = {"_": lambda s: s}
    for fn_node in methods.values():
        mod = ast.Module(body=[fn_node], type_ignores=[])
        ast.fix_missing_locations(mod)
        exec(compile(mod, str(UI_DIR / "emulator" / "media_manager_dialog.py"), "exec"), ns)

    class _FakeBanner:
        def __init__(self) -> None:
            self.title = ""
            self.button_label = ""
            self.revealed = False

        def set_title(self, title: str) -> None:
            self.title = title

        def set_button_label(self, label: str) -> None:
            self.button_label = label

        def set_revealed(self, revealed: bool) -> None:
            self.revealed = revealed

    class _FakeDialog:
        _sync_transfer_banner = ns["_sync_transfer_banner"]
        _on_banner_action = ns["_on_banner_action"]

        def __init__(self, coordinator: TransferCoordinator) -> None:
            self.coordinator = coordinator
            self.transfer_banner = _FakeBanner()
            self._banner_task_id: str | None = None
            self._banner_mode: str = "none"
            self.coordinator.on("changed", self._sync_transfer_banner)

    async def _exercise() -> None:
        coord = TransferCoordinator(get_serial=lambda: "127.0.0.1:5555")
        dialog = _FakeDialog(coord)

        # Non-retryable failed task must offer Dismiss and clear finished tasks on click
        non_retryable = coord.enqueue_push(
            Path("/tmp/nonexistent-nonretry.bin"), "/sdcard/Download"
        )
        coord.cancel_task(non_retryable.id)
        non_retryable.status = "failed"
        non_retryable.error = "unsupported source"
        non_retryable.retryable = False

        dialog._sync_transfer_banner()
        assert dialog._banner_mode == "dismiss"
        assert dialog.transfer_banner.button_label == "Dismiss"
        assert dialog.transfer_banner.revealed is True

        dialog._on_banner_action()
        assert len(coord.failed_tasks) == 0
        assert dialog.transfer_banner.revealed is False
        assert dialog._banner_mode == "none"
        assert dialog._banner_task_id is None

        # Retryable failed task still offers Retry and retries on click
        retryable = coord.enqueue_push(Path("/tmp/nonexistent-retry.bin"), "/sdcard/Download")
        coord.cancel_task(retryable.id)
        retryable.status = "failed"
        retryable.error = "transient adb disconnect"
        retryable.retryable = True

        dialog._sync_transfer_banner()
        assert dialog._banner_mode == "retry"
        assert dialog.transfer_banner.button_label == "Retry"
        assert dialog.transfer_banner.revealed is True

        dialog._on_banner_action()
        assert len(coord.failed_tasks) == 0
        assert len(coord.active_tasks) == 1
        coord.cancel_all()
        await asyncio.sleep(0)

    asyncio.run(_exercise())


def test_emulator_toolbar_single_mute_and_sync_popover_pin_revert() -> None:
    tb_text = (UI_DIR / "emulator" / "emulator_toolbar.py").read_text(encoding="utf-8")
    assert "self.mute_button" not in tb_text
    assert "set_audio_muted(not currently_muted)" in tb_text
    assert "set_audio_muted(False)" in tb_text
    assert "Stop Android Instance" in tb_text

    sync_text = (UI_DIR / "emulator" / "sync_popover.py").read_text(encoding="utf-8")
    assert "self._update_buttons()" in sync_text
    assert "handler_block(self._pin_handler)" in sync_text
    assert "if applied is False:" in sync_text


def test_emulator_tabs_uses_pinned_home_and_safe_shortcuts() -> None:
    text = (UI_DIR / "emulator" / "emulator_tabs.py").read_text(encoding="utf-8")
    assert "append_pinned(" in text
    assert "Adw.TabViewShortcuts.CONTROL_TAB" in text
    assert "Adw.TabViewShortcuts(0)" not in text


def test_instance_manager_has_adaptive_breakpoint_batch_bar_and_shortcuts() -> None:
    text = (UI_DIR / "manager" / "instance_manager_window.py").read_text(encoding="utf-8")
    assert "Adw.ViewSwitcherBar" in text
    assert "Adw.Breakpoint" in text
    assert "Gtk.ActionBar" in text
    assert "open_shortcuts_dialog" in text
    assert "_save_window_geometry" in text
    assert "_restore_window_geometry" in text
    assert "binder_banner" in text


def test_instance_row_has_accessible_labels_on_icon_buttons() -> None:
    text = (UI_DIR / "manager" / "instance_row.py").read_text(encoding="utf-8")
    assert text.count("set_accessible_label(") >= 5
    assert "Gio.Menu" in text


def test_modern_gtk4_adwaita_apis_used_in_engine_and_ui() -> None:
    styles = (ENGINE_DIR / "ui" / "styles.py").read_text(encoding="utf-8")
    assert "load_from_string(" in styles
    assert "load_from_data(" not in styles

    gamepad_settings = (ENGINE_DIR / "gamepad_settings.py").read_text(encoding="utf-8")
    assert "Adw.PreferencesDialog" in gamepad_settings
    assert "Adw.PreferencesWindow" not in gamepad_settings

    diagram = (ENGINE_DIR / "gamepad" / "gamepad_diagram.py").read_text(encoding="utf-8")
    assert "self.get_color()" in diagram
    assert "get_style_context" not in diagram
    assert "lookup_color" not in diagram

    loc = (UI_DIR / "emulator" / "location_dialog.py").read_text(encoding="utf-8")
    assert "Adw.Spinner" in loc
    assert "Gtk.Spinner" not in loc


def test_emulator_window_has_no_blocking_screen_overlay() -> None:
    src = (UI_DIR / "emulator" / "emulator_window.py").read_text(encoding="utf-8")
    assert "status_box" not in src
    assert "Adw.StatusPage" not in src
    assert "blocks_display" not in src
    assert "toolbar_view.add_top_bar(self.status_banner)" in src

    sm = BootStateMachine()
    assert not hasattr(sm.state, "blocks_display")
    auth_state = sm.transition(BootPhase.AWAITING_ADB_AUTH)
    assert "Allow" in auth_state.description

    tree = ast.parse(src)
    methods: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "EmulatorWindow":
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name in {
                    "_on_boot_state_changed",
                    "_on_status_banner_action",
                    "_wait_for_adb_authorization",
                }:
                    methods[item.name] = item
    assert set(methods) == {
        "_on_boot_state_changed",
        "_on_status_banner_action",
        "_wait_for_adb_authorization",
    }

    ns: dict[str, Any] = {
        "_": lambda s: s,
        "BootPhase": BootPhase,
        "BootState": Any,
    }
    for fn_node in methods.values():
        mod = ast.Module(body=[fn_node], type_ignores=[])
        ast.fix_missing_locations(mod)
        exec(compile(mod, str(UI_DIR / "emulator" / "emulator_window.py"), "exec"), ns)

    class _FakeBanner:
        def __init__(self) -> None:
            self.title = ""
            self.button_label = ""
            self.revealed = False

        def set_title(self, title: str) -> None:
            self.title = title

        def set_button_label(self, label: str) -> None:
            self.button_label = label

        def set_revealed(self, revealed: bool) -> None:
            self.revealed = revealed

    class _FakeViewport:
        def __init__(self) -> None:
            self.mapping_input_calls: list[bool] = []

        def set_mapping_input(self, enabled: bool) -> None:
            self.mapping_input_calls.append(enabled)

    class _FakeWindow:
        _on_boot_state_changed = ns["_on_boot_state_changed"]
        _on_status_banner_action = ns["_on_status_banner_action"]
        _wait_for_adb_authorization = ns["_wait_for_adb_authorization"]

        def __init__(self) -> None:
            self.boot_state = BootStateMachine()
            self.status_banner = _FakeBanner()
            self.viewport = _FakeViewport()
            self.notifications: list[tuple[str, str | None]] = []
            self.dismissed: list[str] = []
            self.start_android_calls = 0
            self.diagnostics_calls = 0
            self.boot_state.on_change(self._on_boot_state_changed)

        def show_notification(
            self,
            text: str,
            *,
            duration_ms: int = 2500,
            action_label: str | None = None,
            on_action=None,
        ) -> None:
            del duration_ms, on_action
            self.notifications.append((text, action_label))

        def dismiss_notification(self, text: str) -> None:
            self.dismissed.append(text)

        def start_android(self) -> None:
            self.start_android_calls += 1

        def open_diagnostics(self) -> None:
            self.diagnostics_calls += 1

    async def _exercise() -> None:
        win = _FakeWindow()
        win.boot_state.transition(BootPhase.CONNECTING_DISPLAY)
        assert win.status_banner.revealed is True
        assert win.status_banner.button_label == ""

        allow_clicked = asyncio.Event()
        received_check_alive: list[object] = []

        class _FakeSession:
            async def check_running(self) -> None:
                return None

        win.session = _FakeSession()

        class _FakeAdb:
            async def wait_for_authorization(
                self, *, on_unauthorized=None, check_alive=None
            ) -> None:
                received_check_alive.append(check_alive)
                if on_unauthorized is not None:
                    on_unauthorized()
                await allow_clicked.wait()

        wait_task = asyncio.create_task(win._wait_for_adb_authorization(_FakeAdb()))
        await asyncio.sleep(0)

        assert received_check_alive == [win.session.check_running]
        assert win.boot_state.state.phase == BootPhase.AWAITING_ADB_AUTH
        assert win.status_banner.revealed is True
        assert "Allow" in win.status_banner.title
        assert win.viewport.mapping_input_calls == [False]
        assert len(win.notifications) == 1

        allow_clicked.set()
        await wait_task
        assert win.status_banner.revealed is False
        assert len(win.dismissed) == 1

        win.boot_state.transition(BootPhase.READY)
        assert win.status_banner.revealed is False

        # ERROR uses non-blocking top banner with Retry action + Diagnostics toast, never a blocker.
        win.boot_state.fail("ADB timed out", title="Timed Out")
        assert win.status_banner.revealed is True
        assert "ADB timed out" in win.status_banner.title
        assert win.status_banner.button_label == "Retry"
        assert win.notifications[-1][1] == "Diagnostics…"

        win._on_status_banner_action()
        assert win.start_android_calls == 1

    asyncio.run(_exercise())

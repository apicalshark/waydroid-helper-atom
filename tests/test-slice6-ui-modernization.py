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


def test_boot_state_awaiting_adb_auth_does_not_block_display() -> None:
    sm = BootStateMachine()
    for blocking_phase in (
        BootPhase.IDLE,
        BootPhase.STARTING_BRIDGE,
        BootPhase.WAITING_ANDROID,
        BootPhase.CONNECTING_DISPLAY,
        BootPhase.ERROR,
    ):
        assert sm.transition(blocking_phase).blocks_display is True

    auth_state = sm.transition(BootPhase.AWAITING_ADB_AUTH)
    assert auth_state.blocks_display is False
    assert "Allow" in auth_state.description

    ready_state = sm.transition(BootPhase.READY)
    assert ready_state.blocks_display is False


def test_emulator_window_unblocks_overlay_during_unauthorized_adb() -> None:
    src = (UI_DIR / "emulator" / "emulator_window.py").read_text(encoding="utf-8")
    assert "toolbar_view.add_top_bar(self.adb_auth_banner)" in src
    tree = ast.parse(src)
    methods: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "EmulatorWindow":
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name in {
                    "_on_boot_state_changed",
                    "_wait_for_adb_authorization",
                }:
                    methods[item.name] = item
    assert set(methods) == {"_on_boot_state_changed", "_wait_for_adb_authorization"}

    ns: dict[str, Any] = {
        "_": lambda s: s,
        "BootPhase": BootPhase,
        "BootState": Any,
        "RecoveryAction": RecoveryAction,
    }
    for fn_node in methods.values():
        mod = ast.Module(body=[fn_node], type_ignores=[])
        ast.fix_missing_locations(mod)
        exec(compile(mod, str(UI_DIR / "emulator" / "emulator_window.py"), "exec"), ns)

    class _FakeWidget:
        def __init__(self) -> None:
            self.visible = False
            self.can_target = True
            self.title = ""
            self.description = ""
            self.icon_name = ""
            self.label = ""

        def set_visible(self, visible: bool) -> None:
            self.visible = visible

        def set_can_target(self, can_target: bool) -> None:
            self.can_target = can_target

        def set_title(self, title: str) -> None:
            self.title = title

        def set_description(self, desc: str) -> None:
            self.description = desc

        def set_icon_name(self, icon: str) -> None:
            self.icon_name = icon

        def set_label(self, label: str) -> None:
            self.label = label

    class _FakeBanner:
        def __init__(self) -> None:
            self.title = ""
            self.revealed = False

        def set_title(self, title: str) -> None:
            self.title = title

        def set_revealed(self, revealed: bool) -> None:
            self.revealed = revealed

    class _FakeViewport:
        def __init__(self) -> None:
            self.mapping_input_calls: list[bool] = []

        def set_mapping_input(self, enabled: bool) -> None:
            self.mapping_input_calls.append(enabled)

    class _FakeWindow:
        _on_boot_state_changed = ns["_on_boot_state_changed"]
        _wait_for_adb_authorization = ns["_wait_for_adb_authorization"]

        def __init__(self) -> None:
            self.boot_state = BootStateMachine()
            self.status_box = _FakeWidget()
            self._boot_spinner = _FakeWidget()
            self.status = _FakeWidget()
            self._boot_actions_box = _FakeWidget()
            self.retry = _FakeWidget()
            self._restart_btn = _FakeWidget()
            self._diag_btn = _FakeWidget()
            self.adb_auth_banner = _FakeBanner()
            self.viewport = _FakeViewport()
            self.notifications: list[str] = []
            self.dismissed: list[str] = []
            self.boot_state.on_change(self._on_boot_state_changed)

        def show_notification(self, text: str, *, duration_ms: int = 2500) -> None:
            del duration_ms
            self.notifications.append(text)

        def dismiss_notification(self, text: str) -> None:
            self.dismissed.append(text)

    async def _exercise() -> None:
        win = _FakeWindow()
        win.boot_state.transition(BootPhase.CONNECTING_DISPLAY)
        assert win.status_box.visible is True
        assert win.status_box.can_target is True
        assert win.adb_auth_banner.revealed is False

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

        # While waiting for user to click "Allow" on Android's USB debugging prompt,
        # the blocking overlay MUST be hidden and non-targetable while the banner is shown.
        assert win.boot_state.state.phase == BootPhase.AWAITING_ADB_AUTH
        assert win.status_box.visible is False
        assert win.status_box.can_target is False
        assert win.adb_auth_banner.revealed is True
        assert "Allow" in win.adb_auth_banner.title
        assert win.viewport.mapping_input_calls == [False]
        assert len(win.notifications) == 1

        # User clicks "Allow" -> authorization completes in the background without re-blocking.
        allow_clicked.set()
        await wait_task
        assert win.adb_auth_banner.revealed is False
        assert win.status_box.visible is False
        assert win.status_box.can_target is False
        assert len(win.dismissed) == 1

        # Final transition to READY keeps overlay hidden; ERROR re-shows overlay with actions.
        win.boot_state.transition(BootPhase.READY)
        assert win.status_box.visible is False
        assert win.adb_auth_banner.revealed is False

        win.boot_state.fail("ADB timed out", title="Timed Out")
        assert win.status_box.visible is True
        assert win.status_box.can_target is True
        assert win.adb_auth_banner.revealed is False

    asyncio.run(_exercise())

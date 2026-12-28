"""Regression tests for Vertical Slice 6: Pure Libadwaita HIG, A11y, Adaptive Chrome & Modern APIs."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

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

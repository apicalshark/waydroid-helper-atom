"""Regression tests for Vertical Slice 6: Pure Libadwaita HIG, A11y, Adaptive Chrome & Modern APIs."""

from __future__ import annotations

from pathlib import Path

from waydroid_aio.core.boot_state import BootPhase, BootStateMachine, RecoveryAction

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

    s2 = sm.fail("Restart failed")
    assert s2.phase == BootPhase.ERROR
    assert RecoveryAction.RETRY in s2.recovery_actions
    assert RecoveryAction.OPEN_DIAGNOSTICS in s2.recovery_actions
    assert seen == [BootPhase.STARTING_BRIDGE, BootPhase.ERROR]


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

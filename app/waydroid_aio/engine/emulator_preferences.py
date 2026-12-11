"""Adaptive libadwaita preference sheets used by the emulator's local tools."""

from __future__ import annotations

from gi.repository import Adw, Gio, Gtk

from waydroid_aio.build_features import APP_ID

PREFERENCES_SCHEMA_ID = APP_ID


def create_preferences_settings() -> Gio.Settings:
    """Return the application GSettings instance (`io.github.waydroid_aio.Desktop`)."""
    return Gio.Settings.new(PREFERENCES_SCHEMA_ID)


class EmulatorPreferences(Adw.PreferencesDialog):
    """Native Libadwaita preferences dialog for emulator tools."""

    def __init__(self, parent, title, height=440):
        super().__init__(title=title, content_width=520, content_height=height)
        self.parent_window = parent
        self.set_search_enabled(False)
        self.page = Adw.PreferencesPage()
        self.add(self.page)

    def present(self, parent=None):
        super().present(parent or self.parent_window)

    def on_dismissed(self, callback):
        self.connect("closed", callback)

    def set_busy(self, busy):
        self.page.set_sensitive(not busy)
        self.set_can_close(not busy)


def open_emulator_preferences(parent, title: str, height: int = 440) -> EmulatorPreferences:
    """Create and present an `EmulatorPreferences` dialog."""
    dialog = EmulatorPreferences(parent, title, height=height)
    dialog.present()
    return dialog


def add_spin(group, title, value, low, high, step=1, digits=0):
    row = Adw.SpinRow.new_with_range(low, high, step)
    row.set_title(title)
    row.set_digits(digits)
    row.set_value(value)
    group.add(row)
    return row


def add_switch_row(group, title):
    row = Adw.SwitchRow(title=title)
    group.add(row)
    return row


def add_switch(group, title, settings, key):
    control = add_switch_row(group, title)
    settings.bind(key, control, "active", 0)


def add_hint_opacity(group, title, settings):
    scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 1, 0.01)
    scale.set_draw_value(False)
    scale.set_valign(Gtk.Align.CENTER)
    scale.set_size_request(140, -1)
    scale.set_tooltip_text(title)
    settings.bind("emulator-hint-opacity", scale.get_adjustment(), "value", 0)
    row = Adw.ActionRow(title=title, activatable_widget=scale)
    row.add_suffix(scale)
    group.add(row)
    return row

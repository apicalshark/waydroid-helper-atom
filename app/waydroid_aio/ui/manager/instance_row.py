"""Pure-Libadwaita ActionRow for a single Android Instance."""

from __future__ import annotations

from collections.abc import Callable
from gettext import gettext as _

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gtk

from waydroid_aio.core.instance_store import InstanceConfig


class InstanceRow(Adw.ActionRow):
    """Native boxed-list row displaying an Android Instance and its lifecycle actions."""

    def __init__(
        self,
        config: InstanceConfig,
        *,
        running: bool = False,
        ip_address: str | None = None,
        on_start: Callable[[InstanceConfig], None],
        on_stop: Callable[[InstanceConfig], None],
        on_open_window: Callable[[InstanceConfig], None],
        on_settings: Callable[[InstanceConfig], None],
        on_clone: Callable[[InstanceConfig], None],
        on_delete: Callable[[InstanceConfig], None],
        on_backup: Callable[[InstanceConfig], None] | None = None,
        on_select_changed: Callable[[InstanceConfig, bool], None] | None = None,
    ) -> None:
        super().__init__(use_markup=False)
        self.config = config
        self._running = running
        self._ip_address = ip_address
        self._busy = False
        self._busy_label: str | None = None
        self._on_select_changed = on_select_changed

        self.set_title(config.name)
        if not config.uses_shared_pool and config.images_path:
            self.set_tooltip_text(config.images_path)

        # Prefix: batch selection check button
        self.check = Gtk.CheckButton(valign=Gtk.Align.CENTER)
        self.check.set_tooltip_text(_("Select for batch actions"))
        self.check.update_property(
            [Gtk.AccessibleProperty.LABEL],
            [_("Select {name}").format(name=config.name)],
        )
        self.check.connect("toggled", self._handle_toggled)
        self.add_prefix(self.check)

        # Suffix: compact horizontal box with spinner and native flat icon buttons
        actions = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=4,
            valign=Gtk.Align.CENTER,
        )

        self.busy_spinner = Adw.Spinner(visible=False)
        actions.append(self.busy_spinner)

        self.start_btn = Gtk.Button(
            icon_name="media-playback-start-symbolic",
            tooltip_text=_("Launch Android Instance"),
        )
        self.start_btn.add_css_class("flat")
        self.start_btn.update_property(
            [Gtk.AccessibleProperty.LABEL],
            [_("Launch {name}").format(name=config.name)],
        )
        self.start_btn.connect("clicked", lambda *_: on_start(self.config))
        actions.append(self.start_btn)

        self.window_btn = Gtk.Button(
            icon_name="window-new-symbolic",
            tooltip_text=_("Open Emulator Window"),
        )
        self.window_btn.add_css_class("flat")
        self.window_btn.update_property(
            [Gtk.AccessibleProperty.LABEL],
            [_("Open Emulator Window for {name}").format(name=config.name)],
        )
        self.window_btn.connect("clicked", lambda *_: on_open_window(self.config))
        actions.append(self.window_btn)

        self.stop_btn = Gtk.Button(
            icon_name="media-playback-stop-symbolic",
            tooltip_text=_("Stop Android Instance"),
        )
        self.stop_btn.add_css_class("flat")
        self.stop_btn.update_property(
            [Gtk.AccessibleProperty.LABEL],
            [_("Stop {name}").format(name=config.name)],
        )
        self.stop_btn.connect("clicked", lambda *_: on_stop(self.config))
        actions.append(self.stop_btn)

        self.clone_btn = Gtk.Button(
            icon_name="edit-copy-symbolic",
            tooltip_text=_("Clone Android Instance"),
        )
        self.clone_btn.add_css_class("flat")
        self.clone_btn.update_property(
            [Gtk.AccessibleProperty.LABEL],
            [_("Clone {name}").format(name=config.name)],
        )
        self.clone_btn.connect("clicked", lambda *_: on_clone(self.config))
        actions.append(self.clone_btn)

        self.backup_btn: Gtk.Button | None = None
        if on_backup is not None:
            self.backup_btn = Gtk.Button(
                icon_name="document-save-symbolic",
                tooltip_text=_("Back Up Android Instance…"),
            )
            self.backup_btn.add_css_class("flat")
            self.backup_btn.update_property(
                [Gtk.AccessibleProperty.LABEL],
                [_("Back Up {name}").format(name=config.name)],
            )
            self.backup_btn.connect("clicked", lambda *_: on_backup(self.config))
            actions.append(self.backup_btn)

        self.settings_btn = Gtk.Button(
            icon_name="emblem-system-symbolic",
            tooltip_text=_("Instance Settings"),
        )
        self.settings_btn.add_css_class("flat")
        self.settings_btn.update_property(
            [Gtk.AccessibleProperty.LABEL],
            [_("Settings for {name}").format(name=config.name)],
        )
        self.settings_btn.connect("clicked", lambda *_: on_settings(self.config))
        actions.append(self.settings_btn)

        self.delete_btn = Gtk.Button(
            icon_name="user-trash-symbolic",
            tooltip_text=_("Delete Android Instance"),
        )
        self.delete_btn.add_css_class("flat")
        self.delete_btn.update_property(
            [Gtk.AccessibleProperty.LABEL],
            [_("Delete {name}").format(name=config.name)],
        )
        self.delete_btn.set_visible(config.id != "default")
        self.delete_btn.connect("clicked", lambda *_: on_delete(self.config))
        actions.append(self.delete_btn)

        self.add_suffix(actions)
        self.set_runtime_state(running=running, ip_address=ip_address)

    def _handle_toggled(self, check: Gtk.CheckButton) -> None:
        if self._on_select_changed:
            self._on_select_changed(self.config, check.get_active())

    @property
    def selected(self) -> bool:
        return bool(self.check.get_active())

    def set_selected(self, value: bool) -> None:
        self.check.set_active(bool(value))

    def set_busy(self, busy: bool, label: str | None = None) -> None:
        """Toggle per-row spinner and disable lifecycle buttons while an operation runs."""
        self._busy = busy
        self._busy_label = label if busy else None
        self.busy_spinner.set_visible(busy)
        self._refresh_controls()

    def set_runtime_state(self, *, running: bool, ip_address: str | None = None) -> None:
        self._running = running
        self._ip_address = ip_address
        self._refresh_controls()

    def _refresh_controls(self) -> None:
        pool_label = _("Shared Pool") if self.config.uses_shared_pool else _("Custom Images")
        if self._busy and self._busy_label:
            state_label = self._busy_label
        elif self._running:
            state_label = (
                _("Running ({ip})").format(ip=self._ip_address)
                if self._ip_address
                else _("Running")
            )
        else:
            state_label = _("Stopped")

        subtitle = (
            f"{self.config.id} · slot {self.config.slot} · "
            f"{self.config.width}×{self.config.height} · {self.config.dpi} dpi · "
            f"{pool_label} · {state_label}"
        )
        self.set_subtitle(subtitle)

        self.start_btn.set_visible(not self._running)
        self.window_btn.set_visible(self._running)
        self.stop_btn.set_visible(self._running)
        self.delete_btn.set_visible(self.config.id != "default")

        interactive = not self._busy
        self.check.set_sensitive(interactive)
        self.start_btn.set_sensitive(interactive and not self._running)
        self.window_btn.set_sensitive(interactive and self._running)
        self.stop_btn.set_sensitive(interactive and self._running)
        self.clone_btn.set_sensitive(interactive and not self._running)
        if self.backup_btn is not None:
            self.backup_btn.set_sensitive(interactive and not self._running)
        self.settings_btn.set_sensitive(interactive)
        self.delete_btn.set_sensitive(
            interactive and (not self._running) and self.config.id != "default"
        )

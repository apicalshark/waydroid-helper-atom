"""Pure-Libadwaita ActionRow for a single Android Instance."""

from __future__ import annotations

from collections.abc import Callable
from gettext import gettext as _

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gio, Gtk

from waydroid_aio.core.instance_store import InstanceConfig
from waydroid_aio.ui.a11y import set_accessible_label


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
        on_reset: Callable[[InstanceConfig], None] | None = None,
        on_export_shortcut: Callable[[InstanceConfig], None] | None = None,
        on_select_changed: Callable[[InstanceConfig, bool], None] | None = None,
    ) -> None:
        super().__init__(use_markup=False)
        self.config = config
        self._running = running
        self._ip_address = ip_address
        self._busy = False
        self._busy_label: str | None = None
        self._disk_usage_label: str = ""
        self._last_render_key: tuple[object, ...] | None = None
        self._on_select_changed = on_select_changed

        self.set_title(config.name)
        if not config.uses_shared_pool and config.images_path:
            self.set_tooltip_text(config.images_path)

        # Prefix: batch selection check button
        self.check = Gtk.CheckButton(valign=Gtk.Align.CENTER)
        self.check.set_tooltip_text(_("Select for batch actions"))
        set_accessible_label(self.check, _("Select {name}").format(name=config.name))
        self._toggle_handler_id = self.check.connect("toggled", self._handle_toggled)
        self.add_prefix(self.check)

        # Suffix: compact horizontal box with spinner, primary lifecycle actions, and Gio.Menu overflow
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
        set_accessible_label(self.start_btn, _("Launch {name}").format(name=config.name))
        self.start_btn.connect("clicked", lambda *_: on_start(self.config))
        actions.append(self.start_btn)

        self.window_btn = Gtk.Button(
            icon_name="window-new-symbolic",
            tooltip_text=_("Open Emulator Window"),
        )
        self.window_btn.add_css_class("flat")
        set_accessible_label(
            self.window_btn, _("Open Emulator Window for {name}").format(name=config.name)
        )
        self.window_btn.connect("clicked", lambda *_: on_open_window(self.config))
        actions.append(self.window_btn)

        self.stop_btn = Gtk.Button(
            icon_name="media-playback-stop-symbolic",
            tooltip_text=_("Stop Android Instance"),
        )
        self.stop_btn.add_css_class("flat")
        set_accessible_label(self.stop_btn, _("Stop {name}").format(name=config.name))
        self.stop_btn.connect("clicked", lambda *_: on_stop(self.config))
        actions.append(self.stop_btn)

        # Secondary actions in native Gio.Menu overflow popover
        row_group = Gio.SimpleActionGroup()
        self._settings_action = Gio.SimpleAction.new("settings", None)
        self._settings_action.connect("activate", lambda *_: on_settings(self.config))
        row_group.add_action(self._settings_action)

        self._clone_action = Gio.SimpleAction.new("clone", None)
        self._clone_action.connect("activate", lambda *_: on_clone(self.config))
        row_group.add_action(self._clone_action)

        self._backup_action: Gio.SimpleAction | None = None
        if on_backup is not None:
            self._backup_action = Gio.SimpleAction.new("backup", None)
            self._backup_action.connect("activate", lambda *_: on_backup(self.config))
            row_group.add_action(self._backup_action)

        self._shortcut_action: Gio.SimpleAction | None = None
        if on_export_shortcut is not None:
            self._shortcut_action = Gio.SimpleAction.new("export-shortcut", None)
            self._shortcut_action.connect("activate", lambda *_: on_export_shortcut(self.config))
            row_group.add_action(self._shortcut_action)

        self._reset_action: Gio.SimpleAction | None = None
        if on_reset is not None:
            self._reset_action = Gio.SimpleAction.new("reset", None)
            self._reset_action.connect("activate", lambda *_: on_reset(self.config))
            row_group.add_action(self._reset_action)

        self._delete_action = Gio.SimpleAction.new("delete", None)
        self._delete_action.connect("activate", lambda *_: on_delete(self.config))
        row_group.add_action(self._delete_action)
        self.insert_action_group("row", row_group)

        menu = Gio.Menu()
        manage_section = Gio.Menu()
        manage_section.append(_("Instance Settings…"), "row.settings")
        manage_section.append(_("Clone Android Instance…"), "row.clone")
        if on_backup is not None:
            manage_section.append(_("Back Up Android Instance…"), "row.backup")
        if on_export_shortcut is not None:
            manage_section.append(_("Export Desktop Shortcut"), "row.export-shortcut")
        menu.append_section(None, manage_section)
        danger_section = Gio.Menu()
        if on_reset is not None:
            danger_section.append(_("Reset Instance Data…"), "row.reset")
        if config.id != "default":
            danger_section.append(_("Delete Android Instance…"), "row.delete")
        if danger_section.get_n_items() > 0:
            menu.append_section(None, danger_section)

        self.more_btn = Gtk.MenuButton(
            icon_name="view-more-symbolic",
            tooltip_text=_("More Actions"),
            menu_model=menu,
        )
        self.more_btn.add_css_class("flat")
        set_accessible_label(self.more_btn, _("More actions for {name}").format(name=config.name))
        actions.append(self.more_btn)

        self.add_suffix(actions)
        self.set_runtime_state(running=running, ip_address=ip_address)

    def _handle_toggled(self, check: Gtk.CheckButton) -> None:
        if self._on_select_changed:
            self._on_select_changed(self.config, check.get_active())

    @property
    def selected(self) -> bool:
        return bool(self.check.get_active())

    def set_selected(self, value: bool, *, notify: bool = True) -> None:
        target = bool(value)
        if bool(self.check.get_active()) == target:
            return
        if not notify:
            self.check.handler_block(self._toggle_handler_id)
            try:
                self.check.set_active(target)
            finally:
                self.check.handler_unblock(self._toggle_handler_id)
        else:
            self.check.set_active(target)

    def set_busy(self, busy: bool, label: str | None = None) -> None:
        """Toggle per-row spinner and disable lifecycle buttons while an operation runs."""
        new_label = label if busy else None
        if self._busy == busy and self._busy_label == new_label:
            return
        self._busy = busy
        self._busy_label = new_label
        self.busy_spinner.set_visible(busy)
        self._refresh_controls()

    def set_disk_usage_label(self, label: str) -> None:
        if self._disk_usage_label == label:
            return
        self._disk_usage_label = label
        self._refresh_controls()

    def set_runtime_state(self, *, running: bool, ip_address: str | None = None) -> None:
        if (
            self._last_render_key is not None
            and self._running == running
            and self._ip_address == ip_address
        ):
            return
        self._running = running
        self._ip_address = ip_address
        self._refresh_controls()

    def _refresh_controls(self) -> None:
        render_key = (
            self._running,
            self._ip_address,
            self._busy,
            self._busy_label,
            self._disk_usage_label,
        )
        if render_key == self._last_render_key:
            return
        self._last_render_key = render_key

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

        parts = [
            self.config.id,
            f"slot {self.config.slot}",
            f"{self.config.width}×{self.config.height}",
            f"{self.config.dpi} dpi",
            pool_label,
        ]
        if self._disk_usage_label:
            parts.append(self._disk_usage_label)
        parts.append(state_label)
        self.set_subtitle(" · ".join(parts))

        self.start_btn.set_visible(not self._running)
        self.window_btn.set_visible(self._running)
        self.stop_btn.set_visible(self._running)

        interactive = not self._busy
        self.check.set_sensitive(interactive)
        self.start_btn.set_sensitive(interactive and not self._running)
        self.window_btn.set_sensitive(interactive and self._running)
        self.stop_btn.set_sensitive(interactive and self._running)
        self.more_btn.set_sensitive(interactive)
        self._settings_action.set_enabled(interactive)
        self._clone_action.set_enabled(interactive and not self._running)
        if self._backup_action is not None:
            self._backup_action.set_enabled(interactive and not self._running)
        if self._reset_action is not None:
            self._reset_action.set_enabled(interactive and not self._running)
        self._delete_action.set_enabled(
            interactive and (not self._running) and self.config.id != "default"
        )

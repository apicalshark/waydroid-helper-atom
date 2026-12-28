"""Pure-Libadwaita Adw.HeaderBar + native Gio.Menu toolbar for the embedded EmulatorWindow."""

from __future__ import annotations

import asyncio
import re
from gettext import gettext as _

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gio, GLib, GObject, Gtk

from waydroid_aio.core.sync_bus import SyncConnectionState, SyncRoleState, SyncStatus
from waydroid_aio.engine.android.keycodes import AKeyCode
from waydroid_aio.engine.emulator_display import device_command
from waydroid_aio.engine.mapping_panel import MappingEditorBar, MappingPanel
from waydroid_aio.ui.a11y import set_accessible_label

from .emulator_tabs import EmulatorTabs
from .sync_popover import SyncPopover


def _icon_button(icon: str, label: str, action) -> Gtk.Button:
    button = Gtk.Button(icon_name=icon, tooltip_text=label, focus_on_click=False)
    set_accessible_label(button, label)
    button.connect("clicked", lambda *_: action())
    return button


class EmulatorToolbar:
    """Native Libadwaita header chrome with task tabs, keymap/sync/volume popovers, and Gio.Menu."""

    def __init__(self, window) -> None:
        self.window = window
        self.header = Adw.HeaderBar(show_start_title_buttons=False)
        self.header.add_css_class("flat")
        if hasattr(self.header, "set_show_title"):
            self.header.set_show_title(False)
        else:
            self.header.set_title_widget(Gtk.Box())

        self.widget = Gtk.WindowHandle()
        row = Gtk.Box(spacing=4)

        start_controls = Gtk.WindowControls(side=Gtk.PackType.START)
        start_controls.bind_property(
            "empty",
            start_controls,
            "visible",
            GObject.BindingFlags.INVERT_BOOLEAN | GObject.BindingFlags.SYNC_CREATE,
        )
        row.append(start_controls)

        self.tabs = EmulatorTabs(
            lambda: window.send_key(AKeyCode.AKEYCODE_HOME),
            window.task_action,
        )
        row.append(self.tabs.bar)

        controls = Adw.Clamp(child=self.header, maximum_size=0, tightening_threshold=0)
        controls.set_halign(Gtk.Align.END)
        row.append(controls)

        # Right-side header controls (packed from end to start)
        self.fullscreen_button = _icon_button(
            "view-fullscreen-symbolic", _("Fullscreen (F11)"), window.toggle_fullscreen
        )
        self.header.pack_end(self.fullscreen_button)

        self.more = Gtk.MenuButton(
            icon_name="open-menu-symbolic",
            tooltip_text=_("Emulator Menu"),
            primary=True,
        )
        set_accessible_label(self.more, _("Emulator Menu"))
        self.header.pack_end(self.more)

        self.eco_button = Gtk.ToggleButton(
            icon_name="power-profile-power-saver-symbolic",
            tooltip_text=_("Eco Mode — Throttle CPU & Mute Audio"),
            focus_on_click=False,
        )
        set_accessible_label(self.eco_button, _("Eco Mode"))
        self._eco_handler = self.eco_button.connect(
            "toggled", lambda btn: asyncio.create_task(window.set_eco_mode(btn.get_active()))
        )
        self.header.pack_end(self.eco_button)

        self.record_box = Gtk.Box(spacing=4, visible=False, valign=Gtk.Align.CENTER)
        self.record_pause_btn = Gtk.Button(
            icon_name="media-playback-pause-symbolic",
            tooltip_text=_("Pause / Resume Recording"),
            visible=False,
            focus_on_click=False,
        )
        set_accessible_label(self.record_pause_btn, _("Pause or Resume Recording"))
        self.record_pause_btn.connect("clicked", lambda *_: window.toggle_pause_recording())
        self.record_box.append(self.record_pause_btn)

        self.record_pill = Gtk.Button(
            label=_("Stop Recording"),
            visible=False,
            focus_on_click=False,
        )
        self.record_pill.add_css_class("destructive-action")
        self.record_pill.add_css_class("pill")
        self.record_pill.connect("clicked", lambda *_: window.stop_active_capture())
        self.record_box.append(self.record_pill)
        self.header.pack_end(self.record_box)

        # Grouped Android navigation buttons (Back, Home, Multi-Window / Recents)
        self.nav_box = Gtk.Box(spacing=0, valign=Gtk.Align.CENTER)
        self.nav_box.add_css_class("linked")
        self.back = _icon_button(
            "android-back-symbolic",
            _("Android Back"),
            lambda: window.send_key(AKeyCode.AKEYCODE_BACK),
        )
        self.home_button = _icon_button(
            "android-home-symbolic",
            _("Android Home"),
            lambda: window.send_key(AKeyCode.AKEYCODE_HOME),
        )
        self.recent_button = _icon_button(
            "android-recent-symbolic",
            _("Recent Apps (Multi-Window)"),
            lambda: window.send_key(AKeyCode.AKEYCODE_APP_SWITCH),
        )
        for nav_btn in (self.back, self.home_button, self.recent_button):
            self.nav_box.append(nav_btn)
        self.header.pack_end(self.nav_box)

        # Volume popover (contains interactive Gtk.Scale slider + quick buttons)
        self.volume = self._popover_button("audio-volume-high-symbolic", _("Volume"))
        self.header.pack_end(self.volume)
        self.volume_slider = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 15, 1)
        self.volume_slider.set_draw_value(True)
        self.volume_slider.set_digits(0)
        self.volume_slider.set_sensitive(False)
        set_accessible_label(self.volume_slider, _("Android Media Volume"))
        self.volume.items.append(self.volume_slider)
        self.volume_handler = self.volume_slider.connect("value-changed", self._set_volume)
        self.volume_timeout = 0
        self.volume.get_popover().connect(
            "show", lambda *_: window.run_device_action(self._read_volume)
        )
        for icon, label, code in (
            ("audio-volume-high-symbolic", _("Volume Up"), AKeyCode.AKEYCODE_VOLUME_UP),
            ("audio-volume-low-symbolic", _("Volume Down"), AKeyCode.AKEYCODE_VOLUME_DOWN),
        ):
            btn = Gtk.Button(focus_on_click=False)
            btn.add_css_class("flat")
            content = Gtk.Box(spacing=10)
            content.append(Gtk.Image(icon_name=icon))
            content.append(Gtk.Label(label=label, xalign=0, hexpand=True))
            btn.set_child(content)
            btn.connect(
                "clicked",
                lambda *_a, k=code: (self.volume.popdown(), window.send_key(k)),
            )
            self.volume.items.append(btn)

        self.volume_mute_btn = Gtk.Button(focus_on_click=False)
        self.volume_mute_btn.add_css_class("flat")
        mute_content = Gtk.Box(spacing=10)
        self.volume_mute_icon = Gtk.Image(icon_name="audio-volume-muted-symbolic")
        self.volume_mute_label = Gtk.Label(label=_("Mute"), xalign=0, hexpand=True)
        mute_content.append(self.volume_mute_icon)
        mute_content.append(self.volume_mute_label)
        self.volume_mute_btn.set_child(mute_content)
        self.volume_mute_btn.connect("clicked", self._on_popover_mute_clicked)
        self.volume.items.append(self.volume_mute_btn)

        # Top-level Multi-Instance Sync Group button with live master/follower/paused badges
        self.sync_popover = SyncPopover(window.sync_bridge)
        self.sync_popover.connect("closed", lambda *_: self.window.canvas.grab_focus())
        self._sync_btn_box = Gtk.Box(spacing=4, valign=Gtk.Align.CENTER)
        self._sync_icon = Gtk.Image(icon_name="network-workgroup-symbolic")
        self._sync_badge = Gtk.Label(visible=False)
        self._sync_badge.add_css_class("caption")
        self._sync_badge.add_css_class("numeric")
        self._sync_btn_box.append(self._sync_icon)
        self._sync_btn_box.append(self._sync_badge)
        self.sync_button = Gtk.MenuButton(
            tooltip_text=_("Multi-Instance Sync Group"),
            popover=self.sync_popover,
            focus_on_click=False,
        )
        self.sync_button.set_child(self._sync_btn_box)
        set_accessible_label(self.sync_button, _("Multi-Instance Sync Group"))
        self.header.pack_end(self.sync_button)

        # Key mapping popover
        self.mapping = self._popover_button("mapping-keyboard-symbolic", _("Key Mapping (F1)"))
        self.header.pack_end(self.mapping)
        self.mapping_panel = MappingPanel(window, self.mapping)
        self.editor = MappingEditorBar(window)

        # One-click quick utility buttons (collapsed in compact mode)
        self.quick_tools_box = Gtk.Box(spacing=0, valign=Gtk.Align.CENTER)
        self.quick_tools_box.add_css_class("linked")
        self.screenshot_button = _icon_button(
            "camera-photo-symbolic",
            _("Screenshot (F9)"),
            window.tools.screenshot,
        )
        self.rotate_button = _icon_button(
            "object-rotate-right-symbolic",
            _("Rotate Display (Ctrl+R)"),
            lambda: window.run_device_action(window.tools.rotate),
        )
        self.media_button = _icon_button(
            "folder-pictures-symbolic",
            _("Media & App Manager"),
            window.open_media_manager,
        )
        self.install_button = _icon_button(
            "system-software-install-symbolic",
            _("Install App Package…"),
            window.tools.install_apk,
        )
        for quick_btn in (
            self.screenshot_button,
            self.rotate_button,
            self.media_button,
            self.install_button,
        ):
            self.quick_tools_box.append(quick_btn)
        self.header.pack_end(self.quick_tools_box)

        self.chrome = Gtk.Stack(vhomogeneous=False, hhomogeneous=False)
        self.chrome.add_named(row, "normal")
        self.chrome.add_named(self.editor.widget, "edit")
        self.widget.set_child(self.chrome)

        self._build_more_menu()
        self.sync_mode()

    def has_open_popover(self) -> bool:
        for popover in (
            self.more.get_popover(),
            self.volume.get_popover(),
            self.mapping.get_popover(),
            self.sync_popover,
            self.tabs.popover,
        ):
            if popover is not None and popover.get_visible():
                return True
        return False

    def open_sync_popover(self) -> None:
        GLib.idle_add(lambda: (self.sync_button.popup(), GLib.SOURCE_REMOVE)[1])

    def set_eco_state(self, enabled: bool) -> None:
        with self.eco_button.handler_block(self._eco_handler):
            self.eco_button.set_active(bool(enabled))

    def _on_popover_mute_clicked(self, _btn: Gtk.Button) -> None:
        self.volume.popdown()
        currently_muted = bool(getattr(self.window.eco_controller, "muted", False))
        asyncio.create_task(self.window.set_audio_muted(not currently_muted))

    def set_mute_state(self, muted: bool) -> None:
        is_muted = bool(muted)
        self.volume.set_icon_name(
            "audio-volume-muted-symbolic" if is_muted else "audio-volume-high-symbolic"
        )
        self.volume.set_tooltip_text(_("Volume (Muted)") if is_muted else _("Volume"))
        self.volume_mute_icon.set_from_icon_name(
            "audio-volume-high-symbolic" if is_muted else "audio-volume-muted-symbolic"
        )
        self.volume_mute_label.set_label(_("Unmute") if is_muted else _("Mute"))

    def set_sync_indicator(self, active: bool, count: int) -> None:
        if active:
            self.sync_button.add_css_class("accent")
            self.sync_button.remove_css_class("warning")
            self._sync_badge.set_label(str(count))
            self._sync_badge.set_visible(count > 0)
            self.sync_button.set_tooltip_text(
                _("Sync Group — Master ({n} follower(s))").format(n=count)
            )
        else:
            self.sync_button.remove_css_class("accent")
            self.sync_button.remove_css_class("warning")
            self._sync_badge.set_visible(False)
            self.sync_button.set_tooltip_text(_("Multi-Instance Sync Group"))

    def set_sync_status(self, status: SyncStatus) -> None:
        self.sync_button.remove_css_class("accent")
        self.sync_button.remove_css_class("warning")
        if status.connection == SyncConnectionState.RECONNECTING:
            self.sync_button.add_css_class("warning")
            self._sync_badge.set_label(_("Reconnecting…"))
            self._sync_badge.set_visible(True)
            self.sync_button.set_tooltip_text(_("Sync Group — Reconnecting…"))
        elif status.role == SyncRoleState.MASTER:
            self.sync_button.add_css_class("accent")
            self._sync_badge.set_label(_("Sync ({n})").format(n=status.follower_count))
            self._sync_badge.set_visible(True)
            self.sync_button.set_tooltip_text(
                _("Sync Group — Master ({n} follower(s), Ctrl+Shift+S to pause)").format(
                    n=status.follower_count
                )
            )
        elif status.role == SyncRoleState.PAUSED:
            self.sync_button.add_css_class("warning")
            self._sync_badge.set_label(_("Paused"))
            self._sync_badge.set_visible(True)
            self.sync_button.set_tooltip_text(_("Sync Group — Paused (Ctrl+Shift+S to resume)"))
        elif status.role == SyncRoleState.FOLLOWER:
            self.sync_button.add_css_class("accent")
            self._sync_badge.set_label(_("Synced"))
            self._sync_badge.set_visible(True)
            self.sync_button.set_tooltip_text(_("Sync Group — Receiving synced input (Follower)"))
        else:
            self._sync_badge.set_visible(False)
            self.sync_button.set_tooltip_text(_("Multi-Instance Sync Group"))

    def set_compact(self, compact: bool) -> None:
        self.editor.compact(compact)
        if self.tabs.compact == compact:
            return
        self.nav_box.set_visible(not compact)
        self.quick_tools_box.set_visible(not compact)
        self.fullscreen_button.set_visible(not compact)
        self.tabs.set_compact(compact)

    def fit_menubar(self, _available_width: int) -> None:
        """Kept for compatibility; primary chrome now uses native Gio.Menu."""

    async def _read_volume(self) -> None:
        data = await device_command(
            self.window.scrcpy_lifecycle.adb_helper.serial,
            "shell",
            "cmd",
            "media_session",
            "volume",
            "--stream",
            "3",
            "--get",
        )
        match = re.search(rb"volume is (\d+) in range \[(\d+)\.\.(\d+)\]", data)
        self.volume_slider.set_sensitive(bool(match))
        if match:
            current, lower, upper = map(int, match.groups())
            with self.volume_slider.handler_block(self.volume_handler):
                self.volume_slider.set_range(lower, upper)
                self.volume_slider.set_value(current)

    def _set_volume(self, slider: Gtk.Scale) -> None:
        if self.volume_timeout:
            GLib.source_remove(self.volume_timeout)

        def change() -> bool:
            self.volume_timeout = 0
            level = round(slider.get_value())
            if level > 0 and getattr(self.window.eco_controller, "muted", False):
                asyncio.create_task(self.window.set_audio_muted(False))
            self.window.run_device_action(
                lambda: device_command(
                    self.window.scrcpy_lifecycle.adb_helper.serial,
                    "shell",
                    "cmd",
                    "media_session",
                    "volume",
                    "--stream",
                    "3",
                    "--set",
                    str(level),
                )
            )
            return GLib.SOURCE_REMOVE

        self.volume_timeout = GLib.timeout_add(100, change)

    def _build_more_menu(self) -> None:
        window = self.window
        tools = window.tools
        actions = Gio.SimpleActionGroup()
        window.insert_action_group("emulator", actions)

        def register_action(name: str, callback) -> None:
            entry = Gio.SimpleAction.new(name, None)
            entry.connect(
                "activate",
                lambda *_: (window.canvas.grab_focus(), callback()),
            )
            actions.add_action(entry)

        # Register every emulator action once on the native Gio.SimpleActionGroup
        action_table = (
            ("install", tools.install_apk),
            ("media-manager", window.open_media_manager),
            ("screenshot", tools.screenshot),
            ("record", tools.toggle_record),
            ("recording-settings", window.open_recording_settings),
            ("mapping", self.mapping.popup),
            ("profiles", window.open_profiles),
            ("desktop-ime", window.ime_setup.configure),
            ("macro-library", window.open_macro_library),
            ("capture-input", window.recorder.toggle),
            ("play-input", lambda: window.run_device_action(window.recorder.play)),
            ("save-macro-library", window.save_recording_to_library),
            ("import-input", window.recorder.load),
            ("export-input", window.recorder.export),
            ("sync-group", self.open_sync_popover),
            ("fullscreen", window.toggle_fullscreen),
            ("maximize", window.toggle_maximize),
            ("mini", window.toggle_mini),
            ("rotate", lambda: window.run_device_action(tools.rotate)),
            ("restore", window.restore_size),
            ("perf-hud", window.toggle_perf_hud),
            ("volume", self.volume.popup),
            ("location", lambda: asyncio.create_task(tools.virtual_location())),
            ("settings", window.open_device_settings),
            ("gsf-id", window.open_gsf_dialog),
            ("diagnostics", window.open_diagnostics),
            ("shortcuts", window.open_shortcuts_dialog),
            ("instance-manager", window.open_instance_manager),
            ("restart", window.request_restart),
            ("stop-container", lambda: asyncio.create_task(window.stop_container_and_unmount())),
            ("back", lambda: window.send_key(AKeyCode.AKEYCODE_BACK)),
            ("home", lambda: window.send_key(AKeyCode.AKEYCODE_HOME)),
            ("recent", lambda: window.send_key(AKeyCode.AKEYCODE_APP_SWITCH)),
            ("system-menu", self._system_window_menu),
        )
        for name, cb in action_table:
            register_action(name, cb)

        # Native Gio.Menu model organized without duplicating always-visible header popovers
        root_menu = Gio.Menu()

        quick_sec = Gio.Menu()
        quick_sec.append(_("Install App Package…"), "emulator.install")
        quick_sec.append(_("Media & App Manager…"), "emulator.media-manager")
        quick_sec.append(_("Screenshot"), "emulator.screenshot")
        quick_sec.append(_("Start / Stop Screen Recording"), "emulator.record")
        quick_sec.append(_("Recording Settings…"), "emulator.recording-settings")
        quick_sec.append(_("Virtual Location…"), "emulator.location")
        root_menu.append_section(None, quick_sec)

        input_submenu = Gio.Menu()
        input_submenu.append(_("Manage Input Profiles…"), "emulator.profiles")
        input_submenu.append(_("Desktop Input Method…"), "emulator.desktop-ime")
        macro_sec = Gio.Menu()
        macro_sec.append(_("Macro Library…"), "emulator.macro-library")
        macro_sec.append(_("Start / Stop Macro Recording"), "emulator.capture-input")
        macro_sec.append(_("Play / Stop Macro"), "emulator.play-input")
        macro_sec.append(_("Save Macro to Library…"), "emulator.save-macro-library")
        macro_sec.append(_("Import Macro…"), "emulator.import-input")
        macro_sec.append(_("Export Macro…"), "emulator.export-input")
        input_submenu.append_section(None, macro_sec)

        view_submenu = Gio.Menu()
        view_submenu.append(_("Fullscreen"), "emulator.fullscreen")
        view_submenu.append(_("Maximize / Restore"), "emulator.maximize")
        view_submenu.append(_("Mini Mode"), "emulator.mini")
        view_submenu.append(_("Rotate Display"), "emulator.rotate")
        view_submenu.append(_("Restore Window Size"), "emulator.restore")
        view_submenu.append(_("Toggle Performance HUD"), "emulator.perf-hud")

        submenus_sec = Gio.Menu()
        submenus_sec.append_submenu(_("Input & Macros"), input_submenu)
        submenus_sec.append_submenu(_("Display & Window"), view_submenu)
        root_menu.append_section(None, submenus_sec)

        tools_sec = Gio.Menu()
        tools_sec.append(_("Device Settings…"), "emulator.settings")
        tools_sec.append(_("Retrieve GSF ID…"), "emulator.gsf-id")
        tools_sec.append(_("Diagnostics…"), "emulator.diagnostics")
        tools_sec.append(_("Keyboard Shortcuts"), "emulator.shortcuts")
        tools_sec.append(_("Open Instance Manager"), "emulator.instance-manager")
        root_menu.append_section(None, tools_sec)

        power_sec = Gio.Menu()
        power_sec.append(_("Restart Android"), "emulator.restart")
        power_sec.append(_("Stop Android Instance"), "emulator.stop-container")
        root_menu.append_section(None, power_sec)

        self.more.set_menu_model(root_menu)
        self.menu_event = None
        popover = self.more.get_popover()
        if popover is not None:
            popover.connect("closed", lambda *_: self._restore_focus(self.more))
            click = Gtk.GestureClick()
            click.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
            click.connect(
                "pressed",
                lambda gesture, *_: setattr(self, "menu_event", gesture.get_current_event()),
            )
            popover.add_controller(click)

    def _system_window_menu(self) -> None:
        if not self.menu_event or not self.window.get_surface().show_window_menu(self.menu_event):
            self.window.show_notification(
                _("Open the title bar's system menu to change window stacking.")
            )
        self.menu_event = None

    def sync_mode(self) -> None:
        icon = f"mapping-{self.window.profiles.kind}-symbolic"
        if self.mapping.get_icon_name() != icon:
            self.mapping.set_icon_name(icon)
        editing = self.window.profiles.edit is not None
        self.widget.set_visible(editing or not self.window.is_fullscreen())
        self.chrome.set_visible_child_name("edit" if editing else "normal")
        self.window.edit_shade.set_visible(editing)
        empty_hint = getattr(self.window, "edit_empty_hint", None)
        if empty_hint is not None:
            has_widgets = any(self.window.workspace_manager.iter_widgets())
            empty_hint.set_visible(editing and not has_widgets)
        if editing:
            self.editor.sync()
        elif self.mapping.get_popover().get_visible():
            self.mapping_panel.refresh()

    def _restore_focus(self, button: Gtk.MenuButton) -> None:
        popover = button.get_popover()

        def restore_canvas_focus() -> bool:
            focus = self.window.get_focus()
            if (
                popover is not None
                and not popover.get_mapped()
                and focus is not None
                and (focus is button or focus.is_ancestor(button))
            ):
                self.window.canvas.grab_focus()
            return GLib.SOURCE_REMOVE

        GLib.idle_add(restore_canvas_focus)

    def _popover_button(self, icon: str, label: str) -> Gtk.MenuButton:
        button = Gtk.MenuButton(icon_name=icon, tooltip_text=label)
        set_accessible_label(button, label)
        popover = Gtk.Popover()
        popover.add_css_class("menu")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        box.set_size_request(220, -1)
        popover.connect("closed", lambda *_: self._restore_focus(button))
        popover.set_child(box)
        button.set_popover(popover)
        button.items = box
        return button

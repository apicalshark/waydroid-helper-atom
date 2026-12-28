"""Pure-Libadwaita Adw.HeaderBar + Gio.Menu toolbar for the embedded EmulatorWindow."""

from __future__ import annotations

import asyncio
import re
from gettext import gettext as _

from gi.repository import Adw, Gio, GLib, GObject, Gtk, Pango

from waydroid_aio.engine.android.keycodes import AKeyCode
from waydroid_aio.engine.emulator_display import device_command
from waydroid_aio.engine.mapping_panel import MappingEditorBar, MappingPanel

from .emulator_tabs import EmulatorTabs
from .sync_popover import SyncPopover


def _icon_button(icon: str, label: str, action) -> Gtk.Button:
    button = Gtk.Button(icon_name=icon, tooltip_text=label, focus_on_click=False)
    button.connect("clicked", lambda *_: action())
    return button


def _normal_label(text: str, *, xalign: float | None = None, hexpand: bool = False) -> Gtk.Label:
    lbl = Gtk.Label(label=text, hexpand=hexpand)
    if xalign is not None:
        lbl.set_xalign(xalign)
    attrs = Pango.AttrList()
    attrs.insert(Pango.attr_weight_new(Pango.Weight.NORMAL))
    lbl.set_attributes(attrs)
    return lbl


class MenuRow(Gtk.Button):
    """Flat popover menu row with icon, caption, and optional shortcut hint."""

    def __init__(self, icon: str, label: str, action, shortcut: str | None = None) -> None:
        super().__init__()
        self.add_css_class("flat")
        content = Gtk.Box(spacing=10)
        content.append(Gtk.Image(icon_name=icon))
        self.caption = _normal_label(label, xalign=0, hexpand=True)
        content.append(self.caption)
        if shortcut:
            hint = _normal_label(shortcut)
            hint.add_css_class("dimmed")
            content.append(hint)
        self.set_child(content)
        self.connect("clicked", lambda *_: action())


class EmulatorToolbar:
    """Native Libadwaita header chrome with task tabs, keymap/sync/volume popovers, and Gio.Menu."""

    def __init__(self, window) -> None:
        self.window = window
        self.header = Adw.HeaderBar(
            show_start_title_buttons=False,
        )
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

        # Classic File / Edit / View / Tools menu buttons in the window bar
        self.menubar_box = Gtk.Box(spacing=2, valign=Gtk.Align.CENTER)
        self.menubar_box.set_margin_start(4)
        self.file_menu_btn = self._text_menu(_("File"))
        self.edit_menu_btn = self._text_menu(_("Edit"))
        self.view_menu_btn = self._text_menu(_("View"))
        self.tools_menu_btn = self._text_menu(_("Tools"))
        for menu_btn in (
            self.file_menu_btn,
            self.edit_menu_btn,
            self.view_menu_btn,
            self.tools_menu_btn,
        ):
            self.menubar_box.append(menu_btn)
        row.append(self.menubar_box)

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

        self.more = self._menu("open-menu-symbolic", _("Emulator Menu"))
        self.more.set_primary(True)
        self.header.pack_end(self.more)

        self.eco_button = Gtk.ToggleButton(
            icon_name="power-profile-power-saver-symbolic",
            tooltip_text=_("Eco Mode — Throttle CPU & Mute Audio"),
            focus_on_click=False,
        )
        self._eco_handler = self.eco_button.connect(
            "toggled", lambda btn: asyncio.create_task(window.set_eco_mode(btn.get_active()))
        )
        self.header.pack_end(self.eco_button)

        self.mute_button = Gtk.ToggleButton(
            icon_name="audio-volume-high-symbolic",
            tooltip_text=_("Mute / Unmute Audio"),
            focus_on_click=False,
        )
        self._mute_handler = self.mute_button.connect(
            "toggled", lambda btn: asyncio.create_task(window.set_audio_muted(btn.get_active()))
        )
        self.header.pack_end(self.mute_button)

        self.record_pill = Gtk.Button(
            label=_("Stop Recording"),
            visible=False,
            focus_on_click=False,
        )
        self.record_pill.add_css_class("destructive-action")
        self.record_pill.add_css_class("pill")
        self.record_pill.connect("clicked", lambda *_: window.stop_active_capture())
        self.header.pack_end(self.record_pill)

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

        # Volume popover
        self.volume = self._menu("audio-volume-high-symbolic", _("Volume"))
        self.header.pack_end(self.volume)
        self.volume_slider = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 15, 1)
        self.volume_slider.set_draw_value(True)
        self.volume_slider.set_digits(0)
        self.volume_slider.set_sensitive(False)
        self.volume.items.append(self.volume_slider)
        self.volume_handler = self.volume_slider.connect("value-changed", self._set_volume)
        self.volume_timeout = 0
        self.volume.get_popover().connect(
            "show", lambda *_: window.run_device_action(self._read_volume)
        )
        for icon, label, code in (
            ("audio-volume-high-symbolic", _("Volume Up"), AKeyCode.AKEYCODE_VOLUME_UP),
            ("audio-volume-low-symbolic", _("Volume Down"), AKeyCode.AKEYCODE_VOLUME_DOWN),
            ("audio-volume-muted-symbolic", _("Mute"), AKeyCode.AKEYCODE_VOLUME_MUTE),
        ):
            self._row(self.volume, icon, label, lambda key=code: window.send_key(key))

        # Sync Group popover (opened from 3-dot / Edit menu, anchored to 3-dot button)
        self.sync_popover = SyncPopover(window.sync_bridge)
        self.sync_popover.set_parent(self.more)
        self.sync_popover.connect("closed", lambda *_: self.window.canvas.grab_focus())

        # Key mapping popover
        self.mapping = self._menu("mapping-keyboard-symbolic", _("Key Mapping (F1)"))
        self.header.pack_end(self.mapping)
        self.mapping_panel = MappingPanel(window, self.mapping)
        self.editor = MappingEditorBar(window)

        self.chrome = Gtk.Stack(vhomogeneous=False, hhomogeneous=False)
        self.chrome.add_named(row, "normal")
        self.chrome.add_named(self.editor.widget, "edit")
        self.widget.set_child(self.chrome)

        self._build_more_menu()
        self.sync_mode()

    def open_sync_popover(self) -> None:
        GLib.idle_add(lambda: (self.sync_popover.popup(), GLib.SOURCE_REMOVE)[1])

    def set_eco_state(self, enabled: bool) -> None:
        with self.eco_button.handler_block(self._eco_handler):
            self.eco_button.set_active(bool(enabled))

    def set_mute_state(self, muted: bool) -> None:
        is_muted = bool(muted)
        with self.mute_button.handler_block(self._mute_handler):
            self.mute_button.set_active(is_muted)
        self.mute_button.set_icon_name(
            "audio-volume-muted-symbolic" if is_muted else "audio-volume-high-symbolic"
        )
        self.mute_button.set_tooltip_text(_("Unmute Audio") if is_muted else _("Mute Audio"))

    def set_sync_indicator(self, active: bool, count: int) -> None:
        if active:
            self.more.add_css_class("accent")
            self.more.set_tooltip_text(
                _("Emulator Menu — Sync Active ({n} follower(s))").format(n=count)
            )
            if hasattr(self, "_sync_more_row"):
                self._sync_more_row.caption.set_label(_("Sync Group ({n} active)").format(n=count))
        else:
            self.more.remove_css_class("accent")
            self.more.set_tooltip_text(_("Emulator Menu"))
            if hasattr(self, "_sync_more_row"):
                self._sync_more_row.caption.set_label(_("Sync Group"))

    def set_compact(self, compact: bool) -> None:
        self.editor.compact(compact)
        if self.tabs.compact == compact:
            return
        # Compact mode drops secondary chrome first; the File / Edit / View / Tools
        # menubar is kept and only hidden by `fit_menubar` when it truly can't fit.
        self.nav_box.set_visible(not compact)
        self.fullscreen_button.set_visible(not compact)
        self.tabs.set_compact(compact)

    def fit_menubar(self, available_width: int) -> None:
        """Show the menubar unless the toolbar would exceed `available_width`.

        Every menubar action stays reachable from the Emulator Menu when hidden.
        """
        self.menubar_box.set_visible(True)
        needed = self.widget.measure(Gtk.Orientation.HORIZONTAL, -1)[0]
        if needed > available_width:
            self.menubar_box.set_visible(False)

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
                    str(round(slider.get_value())),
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
            entry.connect("activate", lambda *_: callback())
            actions.add_action(entry)

        def add_item(
            menu_btn: Gtk.MenuButton,
            name: str,
            icon: str,
            label: str,
            callback,
            shortcut: str | None = None,
        ) -> MenuRow:
            if actions.lookup_action(name) is None:
                register_action(name, callback)
            return self._row(menu_btn, icon, label, callback, shortcut)

        def add_sep(menu_btn: Gtk.MenuButton) -> None:
            menu_btn.items.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))

        # --- File menu ---
        add_item(
            self.file_menu_btn,
            "install",
            "package-x-generic-symbolic",
            _("Install App Package…"),
            tools.install_apk,
        )
        add_item(
            self.file_menu_btn,
            "media-manager",
            "folder-pictures-symbolic",
            _("Media Manager…"),
            window.open_media_manager,
        )
        add_item(
            self.file_menu_btn,
            "screenshot",
            "camera-photo-symbolic",
            _("Screenshot"),
            tools.screenshot,
            "F9",
        )
        self._record_row = add_item(
            self.file_menu_btn,
            "record",
            "camera-video-symbolic",
            _("Start Screen Recording"),
            tools.toggle_record,
            "Shift+F9",
        )
        add_sep(self.file_menu_btn)
        add_item(
            self.file_menu_btn,
            "instance-manager",
            "view-grid-symbolic",
            _("Open Instance Manager"),
            window.open_instance_manager,
        )
        add_item(
            self.file_menu_btn,
            "restart",
            "view-refresh-symbolic",
            _("Restart Android"),
            window.request_restart,
        )
        add_item(
            self.file_menu_btn,
            "stop-container",
            "system-shutdown-symbolic",
            _("Stop Container & Unmount"),
            lambda: asyncio.create_task(window.stop_container_and_unmount()),
        )

        # --- Edit menu ---
        add_item(
            self.edit_menu_btn,
            "mapping",
            "input-keyboard-symbolic",
            _("Key Mapping"),
            self.mapping.popup,
            "F1",
        )
        add_item(
            self.edit_menu_btn,
            "profiles",
            "document-properties-symbolic",
            _("Manage Input Profiles…"),
            window.open_profiles,
        )
        self._ime_row = add_item(
            self.edit_menu_btn,
            "desktop-ime",
            "preferences-desktop-keyboard-symbolic",
            _("Set Up Desktop Input Method…"),
            window.ime_setup.configure,
        )
        add_sep(self.edit_menu_btn)
        add_item(
            self.edit_menu_btn,
            "macro-library",
            "view-list-symbolic",
            _("Macro Library…"),
            window.open_macro_library,
        )
        self._capture_input_row = add_item(
            self.edit_menu_btn,
            "capture-input",
            "media-record-symbolic",
            _("Start Macro Recording"),
            window.recorder.toggle,
        )
        self._play_input_row = add_item(
            self.edit_menu_btn,
            "play-input",
            "media-playback-start-symbolic",
            _("Play Macro"),
            lambda: window.run_device_action(window.recorder.play),
        )
        add_item(
            self.edit_menu_btn,
            "save-macro-library",
            "bookmark-new-symbolic",
            _("Save Recording to Library…"),
            window.save_recording_to_library,
        )
        add_item(
            self.edit_menu_btn,
            "import-input",
            "document-open-symbolic",
            _("Import Macro…"),
            window.recorder.load,
        )
        add_item(
            self.edit_menu_btn,
            "export-input",
            "document-save-symbolic",
            _("Export Macro…"),
            window.recorder.export,
        )
        add_sep(self.edit_menu_btn)
        add_item(
            self.edit_menu_btn,
            "sync-group",
            "network-transmit-receive-symbolic",
            _("Multi-Instance Sync Group"),
            self.open_sync_popover,
        )

        # --- View menu ---
        add_item(
            self.view_menu_btn,
            "fullscreen",
            "view-fullscreen-symbolic",
            _("Fullscreen"),
            window.toggle_fullscreen,
            "F11",
        )
        add_item(
            self.view_menu_btn,
            "maximize",
            "window-maximize-symbolic",
            _("Maximize / Restore"),
            window.toggle_maximize,
        )
        add_item(
            self.view_menu_btn,
            "mini",
            "view-restore-symbolic",
            _("Mini Mode"),
            window.toggle_mini,
            "Alt+G",
        )
        add_item(
            self.view_menu_btn,
            "rotate",
            "object-rotate-right-symbolic",
            _("Rotate Screen"),
            lambda: window.run_device_action(tools.rotate),
        )
        add_item(
            self.view_menu_btn,
            "restore",
            "zoom-original-symbolic",
            _("Restore Window Size"),
            window.restore_size,
        )
        add_sep(self.view_menu_btn)
        add_item(
            self.view_menu_btn,
            "perf-hud",
            "utilities-system-monitor-symbolic",
            _("Toggle Performance HUD"),
            window.toggle_perf_hud,
        )
        add_item(
            self.view_menu_btn,
            "volume",
            "audio-volume-high-symbolic",
            _("Volume"),
            self.volume.popup,
            "Ctrl+0",
        )

        # --- Tools menu ---
        add_item(
            self.tools_menu_btn,
            "location",
            "mark-location-symbolic",
            _("Virtual Location…"),
            lambda: asyncio.create_task(tools.virtual_location()),
        )
        add_item(
            self.tools_menu_btn,
            "settings",
            "preferences-system-symbolic",
            _("Device Settings…"),
            window.open_device_settings,
        )
        add_item(
            self.tools_menu_btn,
            "gsf-id",
            "dialog-password-symbolic",
            _("Retrieve GSF ID…"),
            window.open_gsf_dialog,
        )
        add_item(
            self.tools_menu_btn,
            "diagnostics",
            "utilities-terminal-symbolic",
            _("Diagnostics…"),
            window.open_diagnostics,
        )
        add_sep(self.tools_menu_btn)
        for name, icon, title, key in (
            ("back", "android-back-symbolic", _("Back"), AKeyCode.AKEYCODE_BACK),
            ("home", "android-home-symbolic", _("Android Home"), AKeyCode.AKEYCODE_HOME),
            ("recent", "android-recent-symbolic", _("Recent Apps"), AKeyCode.AKEYCODE_APP_SWITCH),
        ):
            add_item(self.tools_menu_btn, name, icon, title, lambda k=key: window.send_key(k))

        # --- Compact 3-dot menu (every item has a clear icon) ---
        self._sync_more_row = add_item(
            self.more,
            "sync-group",
            "network-transmit-receive-symbolic",
            _("Multi-Instance Sync Group"),
            self.open_sync_popover,
        )
        add_item(
            self.more,
            "install",
            "package-x-generic-symbolic",
            _("Install App Package…"),
            tools.install_apk,
        )
        add_item(
            self.more,
            "media-manager",
            "folder-pictures-symbolic",
            _("Media Manager…"),
            window.open_media_manager,
        )
        add_item(
            self.more,
            "screenshot",
            "camera-photo-symbolic",
            _("Screenshot"),
            tools.screenshot,
            "F9",
        )
        add_item(
            self.more,
            "location",
            "mark-location-symbolic",
            _("Virtual Location…"),
            lambda: asyncio.create_task(tools.virtual_location()),
        )
        add_item(
            self.more,
            "perf-hud",
            "utilities-system-monitor-symbolic",
            _("Toggle Performance HUD"),
            window.toggle_perf_hud,
        )
        add_sep(self.more)
        add_item(
            self.more,
            "settings",
            "preferences-system-symbolic",
            _("Device Settings…"),
            window.open_device_settings,
        )
        add_item(
            self.more,
            "gsf-id",
            "dialog-password-symbolic",
            _("Retrieve GSF ID…"),
            window.open_gsf_dialog,
        )
        add_item(
            self.more,
            "instance-manager",
            "view-grid-symbolic",
            _("Open Instance Manager"),
            window.open_instance_manager,
        )
        add_sep(self.more)
        add_item(
            self.more,
            "restart",
            "view-refresh-symbolic",
            _("Restart Android"),
            window.request_restart,
        )
        add_item(
            self.more,
            "stop-container",
            "system-shutdown-symbolic",
            _("Stop Container & Unmount"),
            lambda: asyncio.create_task(window.stop_container_and_unmount()),
        )
        register_action("system-menu", self._system_window_menu)

        def update_ime_label(_popover) -> None:
            self._ime_row.caption.set_label(
                _("Turn Off Desktop Input Method")
                if window.ime_setup.enabled
                else _("Set Up Desktop Input Method…")
            )
            self._capture_input_row.caption.set_label(
                _("Stop Macro Recording")
                if window.recorder.is_recording
                else _("Start Macro Recording")
            )
            self._play_input_row.caption.set_label(
                _("Stop Macro Playback") if window.recorder.is_playing else _("Play Macro")
            )

        def update_file_labels(_popover) -> None:
            self._record_row.caption.set_label(
                _("Stop Screen Recording")
                if window.tools.is_recording
                else _("Start Screen Recording")
            )

        self.edit_menu_btn.get_popover().connect("show", update_ime_label)
        self.file_menu_btn.get_popover().connect("show", update_file_labels)
        popover = self.more.get_popover()
        self.menu_event = None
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

    def _text_menu(self, label: str) -> Gtk.MenuButton:
        button = Gtk.MenuButton(focus_on_click=False)
        button.set_child(_normal_label(label))
        button.add_css_class("flat")
        popover = Gtk.Popover()
        popover.add_css_class("menu")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        box.set_size_request(230, -1)
        popover.connect("closed", lambda *_: self._restore_focus(button))
        popover.set_child(box)
        button.set_popover(popover)
        button.items = box
        return button

    def _menu(self, icon: str, label: str) -> Gtk.MenuButton:
        button = Gtk.MenuButton(icon_name=icon, tooltip_text=label)
        popover = Gtk.Popover()
        popover.add_css_class("menu")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        box.set_size_request(220, -1)
        popover.connect("closed", lambda *_: self._restore_focus(button))
        popover.set_child(box)
        button.set_popover(popover)
        button.items = box
        return button

    def _row(self, menu: Gtk.MenuButton, icon: str, label: str, callback, shortcut=None):
        def activate() -> None:
            menu.popdown()
            self.window.canvas.grab_focus()
            callback()

        item = MenuRow(icon, label, activate, shortcut)
        menu.items.append(item)
        return item

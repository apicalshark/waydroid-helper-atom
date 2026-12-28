"""Pure-Libadwaita EmulatorWindow inheriting MappingWindowBase (zero custom CSS/sidebar)."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import Callable
from gettext import gettext as _
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")

from gi.repository import Adw, Gdk, Gio, GLib, Gtk

from waydroid_aio.build_features import GAMEPAD
from waydroid_aio.core.atomic_fs import atomic_write_json
from waydroid_aio.core.boot_state import (
    BootPhase,
    BootState,
    BootStateMachine,
    RecoveryAction,
    map_boot_error,
)
from waydroid_aio.core.bridge_client import BridgeClient
from waydroid_aio.core.eco_mode import EcoModeController, apply_fps_limit
from waydroid_aio.core.extensions.repository import ExtensionRepository
from waydroid_aio.core.host import (
    bundled_tool_path,
    host_command,
    host_environment,
    supports_x11_window_control,
)
from waydroid_aio.core.instance_service import SessionState
from waydroid_aio.core.instance_store import InstanceConfig, InstanceStore
from waydroid_aio.core.log import logger
from waydroid_aio.core.macro_store import MacroEntry, MacroStore
from waydroid_aio.engine.android.input import AKeyEventAction
from waydroid_aio.engine.android.keycodes import AKeyCode
from waydroid_aio.engine.core.control_msg import InjectKeycodeMsg, SetClipboardMsg
from waydroid_aio.engine.core.event_bus import Event, EventType
from waydroid_aio.engine.core.handler.mapping.key_mapping_event_handler import (
    TextInputMappingHandler,
)
from waydroid_aio.engine.desktop_ime_setup import DesktopImeSetup
from waydroid_aio.engine.embedded_session import EmbeddedSession, compositor_type
from waydroid_aio.engine.emulator_display import (
    apply_android_mode,
    clear_conflicting_native_size,
    load_display_mode,
    read_native_size,
    startup_display_mode,
    store_display_mode,
)
from waydroid_aio.engine.emulator_preferences import create_preferences_settings
from waydroid_aio.engine.emulator_tasks import AndroidTasks
from waydroid_aio.engine.emulator_tools import EmulatorTools
from waydroid_aio.engine.host_ime import HostIme
from waydroid_aio.engine.input_recording import InputRecording
from waydroid_aio.engine.mapping_profiles import ProfileWorkspace
from waydroid_aio.engine.mapping_profiles_dialog import MappingProfilesDialog
from waydroid_aio.engine.mapping_window_base import MappingWindowBase
from waydroid_aio.engine.viewport import EmulatorViewport
from waydroid_aio.ui.a11y import set_accessible_label
from waydroid_aio.ui.diagnostics_dialog import DiagnosticsDialog
from waydroid_aio.ui.dialogs import present_toast, show_error_dialog
from waydroid_aio.ui.manager.gsf_dialog import GsfDialog
from waydroid_aio.ui.shortcuts import (
    EMULATOR_SHORTCUTS,
    present_shortcuts_dialog,
    register_window_accelerators,
)

from .device_settings_dialog import DeviceSettingsDialog
from .drop_zone_overlay import DropZoneOverlay
from .emulator_toolbar import EmulatorToolbar
from .location_dialog import VirtualLocationWindow
from .macro_dialog import MacroLibraryDialog, MacroSaveDialog, format_key_event_hotkey
from .media_manager_dialog import MediaManagerDialog
from .perf_hud_overlay import HudMode, PerfHudOverlay
from .sync_popover import SyncBridge


class EmulatorWindow(MappingWindowBase, Adw.ApplicationWindow):
    """Pure-Libadwaita embedded Android emulator window with Casilda + scrcpy + keymapping."""

    embedded = True

    def __init__(
        self,
        application: Adw.Application,
        instance_id: str | None = None,
        slot: int | None = None,
    ) -> None:
        self.store = InstanceStore()
        self.bridge = BridgeClient(aio_home=self.store.aio_home)
        resolved_id = instance_id or os.environ.get("WAYDROID_AIO_INSTANCE") or "default"
        cfg: InstanceConfig | None = self.store.get(resolved_id)
        if cfg is None:
            instances = self.store.list_instances()
            cfg = instances[0] if instances else None

        self.instance_config: InstanceConfig | None = cfg
        self.instance_id: str = cfg.id if cfg is not None else resolved_id
        self.instance_name: str = cfg.name if cfg is not None else self.instance_id
        if slot is not None:
            self.slot: int = int(slot)
        elif cfg is not None:
            self.slot = cfg.slot
        else:
            try:
                self.slot = int(os.environ.get("WAYDROID_AIO_SLOT", "0"))
            except ValueError:
                self.slot = 0

        super().__init__(application)

    def create_key_mapping_handler(self):
        return TextInputMappingHandler(
            self.key_mapping_manager, lambda: self.send_key(AKeyCode.AKEYCODE_BACK)
        )

    def build_canvas(self, overlay: Gtk.Overlay) -> None:
        self.session = EmbeddedSession(instance_id=self.instance_id, slot=self.slot)
        self.edit_shade = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            can_target=False,
            visible=False,
            valign=Gtk.Align.FILL,
            halign=Gtk.Align.FILL,
        )
        self.edit_shade.add_css_class("osd")
        self.edit_empty_hint = Gtk.Label(
            label=_("Right-click anywhere or click Add Control to place your first control."),
            halign=Gtk.Align.CENTER,
            valign=Gtk.Align.CENTER,
            hexpand=True,
            vexpand=True,
            wrap=True,
            visible=False,
        )
        self.edit_empty_hint.add_css_class("title-3")
        self.edit_shade.append(self.edit_empty_hint)
        overlay.add_overlay(self.edit_shade)
        self.fixed.set_visible(False)
        overlay.add_overlay(self.fixed)
        overlay.set_focusable(True)

    def setup_window(self) -> None:
        theme = Gtk.IconTheme.get_for_display(self.get_display())
        existing_paths = set(theme.get_resource_path() or ())
        for icon_path in (
            "/io/github/waydroid_aio/Desktop/mapping-icons",
            "/io/github/waydroid_aio/Desktop/icons",
        ):
            if icon_path not in existing_paths:
                theme.add_resource_path(icon_path)

        self.set_title(self._window_title())
        self.viewport = EmulatorViewport(compositor_type()(socket=self.session.socket), self.canvas)
        self.viewport.set_mapping_input(False)
        self.screen_geometry.set_host_resolution(*self.viewport.mapping_size)
        self.notification_box.set_margin_top(12)

        self.preferences = create_preferences_settings()
        self.viewport.set_offload_enabled(self.preferences.get_boolean("emulator-graphics-offload"))
        self.preferences.connect(
            "changed::emulator-graphics-offload",
            self._on_offload_setting_changed,
        )
        self.restarting = False
        self.restart_dialog = None
        self.close_dialog = None
        self.device_settings: DeviceSettingsDialog | None = None
        self.location_window: VirtualLocationWindow | None = None
        self.active_display_mode = None
        self._display_connected = False
        self.last_display_mode = load_display_mode(self.preferences, "emulator-last-display-mode")
        inst_dir = (
            self.instance_config.instance_dir(self.store.aio_home)
            if self.instance_config is not None
            else self.store.aio_home / "instances" / self.instance_id
        )
        self.extension_repository = ExtensionRepository(
            storage_dir=inst_dir / "helper-config" / "extensions"
        )
        self.tools = EmulatorTools(self, instance_id=self.instance_id, slot=self.slot)
        self.recorder = InputRecording(self, on_state_changed=self._on_capture_state_changed)
        self.gamepad = None
        if GAMEPAD:
            try:
                from waydroid_aio.engine.emulator_gamepad import GamepadInput

                self.gamepad = GamepadInput(self, self._redraw_gamepad_keycaps)
            except (ValueError, ImportError) as exc:
                logger.warning("Gamepad support unavailable (%s); continuing without gamepad", exc)
                self.gamepad = None

        profiles_dir = inst_dir / "helper-config" / "profiles"
        self.profiles = ProfileWorkspace(self, profiles_dir)
        self.macro_store = MacroStore(inst_dir / "helper-config" / "macros.json")
        self._macro_hotkey_map: dict[str, MacroEntry] = {}
        self._refresh_macro_hotkeys()
        self.boot_state = BootStateMachine()
        self.foreground_package = "home"
        self.profile_dialog: MappingProfilesDialog | None = None
        self.connect("notify::is-active", self._on_input_focus_changed)
        if self.find_property("visible-dialog"):
            self.connect("notify::visible-dialog", self._on_input_focus_changed)
        self.preferences.connect("changed::emulator-hint-opacity", self._sync_hint_opacity)
        self._sync_hint_opacity(self.preferences, "emulator-hint-opacity")
        self.profiles.load_initial()

        self.mini_width: int | None = None
        self._pending_resize = 0
        self.android_tasks: AndroidTasks | None = None
        self.host_ime = HostIme(self)
        self.ime_setup = DesktopImeSetup(self, self.host_ime)

        self._instance_dir = inst_dir
        self._geometry_path = inst_dir / "helper-config" / "window-geometry.json"
        self._boss_hidden: bool = False
        self._boss_saved_width: int | None = None
        self.sync_bridge = SyncBridge(
            self,
            instance_id=self.instance_id,
            instance_name=self.instance_name,
            slot=self.slot,
            on_status_changed=self._on_sync_status_changed,
        )
        self.toolbar = EmulatorToolbar(self)

        # Native Adw.StatusPage boot/connection overlay driven by BootStateMachine
        self.status_box = Adw.StatusPage(
            title=_("Connecting to Android Instance"),
            description=_("Starting emulator session…"),
            visible=False,
        )
        self.status_box.add_css_class("osd")
        self._boot_spinner = Adw.Spinner()
        self._boot_spinner.set_size_request(36, 36)
        self._boot_spinner.set_halign(Gtk.Align.CENTER)
        self.status = Gtk.Label(
            wrap=True,
            max_width_chars=48,
            justify=Gtk.Justification.CENTER,
            visible=False,
        )
        self.retry = Gtk.Button(label=_("Retry"), halign=Gtk.Align.CENTER)
        self.retry.add_css_class("suggested-action")
        self.retry.add_css_class("pill")
        self.retry.connect("clicked", lambda *_: self.start_android())

        self._restart_btn = Gtk.Button(label=_("Restart Instance"), halign=Gtk.Align.CENTER)
        self._restart_btn.connect("clicked", lambda *_: self.restart_now())

        self._diag_btn = Gtk.Button(label=_("Diagnostics…"), halign=Gtk.Align.CENTER)
        self._diag_btn.connect("clicked", lambda *_: self.open_diagnostics())

        self._boot_actions_box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=8,
            halign=Gtk.Align.CENTER,
        )
        self._boot_actions_box.append(self.retry)
        self._boot_actions_box.append(self._restart_btn)
        self._boot_actions_box.append(self._diag_btn)

        status_inner = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=12,
            halign=Gtk.Align.CENTER,
        )
        status_inner.append(self._boot_spinner)
        status_inner.append(self.status)
        status_inner.append(self._boot_actions_box)
        self.status_box.set_child(status_inner)
        self.boot_state.on_change(self._on_boot_state_changed)

        # Main viewport overlay: Perf HUD + Drop Zone + Status + Exit Fullscreen
        frame = Gtk.Overlay()
        frame.set_child(self.viewport)
        frame.add_overlay(self.status_box)

        self.perf_hud = PerfHudOverlay(
            self.viewport,
            instance_slot=self.slot,
            initial_mode=HudMode.HIDDEN,
            get_adb_client=lambda: self.scrcpy_lifecycle.adb_client,
        )
        frame.add_overlay(self.perf_hud)

        self._eco_mode = False
        self.eco_controller = EcoModeController(
            bridge=self.bridge,
            slot=self.slot,
            get_limits=lambda: (
                self.instance_config.cpu_cores if self.instance_config is not None else None,
                self.instance_config.ram_limit_mb if self.instance_config is not None else None,
            ),
            get_serial=lambda: getattr(self.scrcpy_lifecycle.adb_helper, "serial", None),
            get_eco_settings=lambda: (
                self.instance_config.fps_limit if self.instance_config is not None else None,
                self.instance_config.eco_fps_limit if self.instance_config is not None else 15,
                self.instance_config.eco_cpu_quota if self.instance_config is not None else 25,
            ),
        )
        self._clipboard_sync_enabled = bool(
            self.instance_config.clipboard_sync if self.instance_config is not None else True
        )
        self._last_synced_clipboard: str = ""
        self._host_clipboard_handler: int = 0
        self.event_bus.subscribe(
            EventType.DEVICE_CLIPBOARD, self._on_device_clipboard, subscriber=self
        )
        self._attach_host_clipboard()
        self.tools.on_recording_changed = self._on_capture_state_changed

        from waydroid_aio.core.transfer_coordinator import TransferCoordinator

        self._pending_open_packages: list[Path] = []
        self._pending_launch_packages: list[str] = []
        self._record_timer_id: int = 0
        self._transfer_banner_task_id: str | None = None
        self._transfer_banner_mode: str = "none"
        self.transfer_coordinator = TransferCoordinator(
            get_serial=lambda: getattr(self.scrcpy_lifecycle.adb_helper, "serial", None)
        )
        self.transfer_coordinator.on("changed", self._sync_transfer_banner)
        self.transfer_coordinator.on("completed", self._on_transfer_completed)
        self.transfer_coordinator.on("failed", self._on_transfer_failed)
        self.drop_zone = DropZoneOverlay(
            get_serial=lambda: getattr(self.scrcpy_lifecycle.adb_helper, "serial", None),
            notify=self.show_notification,
            coordinator=self.transfer_coordinator,
            owns_toasts=False,
        )
        self.drop_zone.attach_to(frame)
        frame.add_overlay(self.drop_zone)

        self.exit_fullscreen = Gtk.Button(
            icon_name="view-restore-symbolic",
            tooltip_text=_("Exit Fullscreen (F11)"),
            halign=Gtk.Align.END,
            valign=Gtk.Align.START,
            margin_top=8,
            margin_end=8,
            visible=False,
        )
        self.exit_fullscreen.add_css_class("osd")
        self.exit_fullscreen.add_css_class("circular")
        set_accessible_label(self.exit_fullscreen, _("Exit Fullscreen"))
        self.exit_fullscreen.connect("clicked", lambda *_: self.toggle_fullscreen())
        frame.add_overlay(self.exit_fullscreen)

        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._reveal_fullscreen_control)
        frame.add_controller(motion)

        self.adb_auth_banner = Adw.Banner(
            title=_("Tap 'Allow' on the Android screen to authorize USB debugging."),
            revealed=False,
        )
        self.transfer_banner = Adw.Banner(revealed=False)
        self.transfer_banner.connect("button-clicked", self._on_transfer_banner_action)

        # Native Adw.ToastOverlay wrapping the emulator viewport
        self.toast_overlay = Adw.ToastOverlay()
        self.toast_overlay.set_child(frame)

        # Compact bottom ActionBar for <560px Android navigation and Mini Mode exit
        self.compact_nav_bar = Gtk.ActionBar(revealed=False)
        compact_nav_box = Gtk.Box(spacing=4, valign=Gtk.Align.CENTER)
        compact_nav_box.add_css_class("linked")
        for icon, tip, keycode in (
            ("android-back-symbolic", _("Android Back"), AKeyCode.AKEYCODE_BACK),
            ("android-home-symbolic", _("Android Home"), AKeyCode.AKEYCODE_HOME),
            ("android-recent-symbolic", _("Recent Apps"), AKeyCode.AKEYCODE_APP_SWITCH),
        ):
            nav_btn = Gtk.Button(icon_name=icon, tooltip_text=tip, focus_on_click=False)
            set_accessible_label(nav_btn, tip)
            nav_btn.connect("clicked", lambda *_a, k=keycode: self.send_key(k))
            compact_nav_box.append(nav_btn)
        self.compact_nav_bar.pack_start(compact_nav_box)

        self._exit_mini_btn = Gtk.Button(
            label=_("Exit Mini Mode"),
            visible=False,
            focus_on_click=False,
        )
        self._exit_mini_btn.add_css_class("suggested-action")
        self._exit_mini_btn.connect("clicked", lambda *_: self.toggle_mini())
        self.compact_nav_bar.pack_end(self._exit_mini_btn)

        toolbar_view = Adw.ToolbarView()
        toolbar_view.add_top_bar(self.toolbar.widget)
        toolbar_view.add_top_bar(self.adb_auth_banner)
        toolbar_view.add_top_bar(self.transfer_banner)
        toolbar_view.set_content(self.toast_overlay)
        toolbar_view.add_bottom_bar(self.compact_nav_bar)

        decoration = Gtk.Overlay()
        decoration.set_child(toolbar_view)
        self.resize_handles = self._add_resize_handles(decoration)
        self.set_content(decoration)

        register_window_accelerators(self.get_application(), EMULATOR_SHORTCUTS)

        self.set_resizable(True)
        saved_geom = self._load_window_geometry()
        saved_width = saved_geom.get("width") if saved_geom else None
        remembered = self.preferences.get_int("emulator-window-width")
        initial_width = (
            saved_width
            if isinstance(saved_width, int) and saved_width >= 360
            else (
                remembered
                if self.preferences.get_boolean("emulator-remember-size") and remembered > 0
                else self.viewport.DEFAULT_WINDOW_SIZE[0]
            )
        )
        self._set_width(initial_width)
        if saved_geom and saved_geom.get("maximized"):
            self.maximize()
        self._update_resize_handles()
        self.preferences.connect("changed::emulator-lock-size", self._update_resize_handles)
        self.connect("notify::maximized", self._maximized_changed)
        self.connect("notify::fullscreened", self._fullscreen_changed)

        keys = Gtk.EventControllerKey()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._on_shortcut)
        self.add_controller(keys)

        click = Gtk.GestureClick(button=Gdk.BUTTON_PRIMARY)
        click.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        click.connect("pressed", self._on_canvas_press)
        self.canvas.add_controller(click)

        releases = Gtk.EventControllerLegacy()
        releases.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)

        def released(controller, _event) -> bool:
            if self.profiles.edit is None:
                return False
            event = controller.get_current_event()
            if event is not None and event.get_event_type() in (
                Gdk.EventType.BUTTON_RELEASE,
                Gdk.EventType.KEY_RELEASE,
                Gdk.EventType.TOUCH_END,
            ):
                self.queue_editor_refresh()
            return False

        releases.connect("event", released)
        self.canvas.add_controller(releases)

        self._placed_controls = self.fixed.observe_children()
        self._placed_controls.connect("items-changed", lambda *_: self.queue_editor_refresh())
        self.resolution_refresh: asyncio.Task[None] | None = None
        self.viewport.connect("output-resized", self._queue_resolution_refresh)
        self.startup: asyncio.Task[None] | None = None
        self.connect("map", self._on_map)
        self.switch_mode(self.MAPPING_MODE)

    def show_notification(
        self,
        text: str,
        *,
        duration_ms: int = 2500,
        action_label: str | None = None,
        on_action: Callable[[], None] | None = None,
    ) -> None:
        """Display a native Libadwaita Adw.Toast over the emulator viewport."""
        if not hasattr(self, "toast_overlay") or self.toast_overlay is None:
            super().show_notification(text, duration_ms=duration_ms)
            return
        present_toast(
            self.toast_overlay,
            text,
            timeout=max(1, round(duration_ms / 1000)),
            button_label=action_label,
            on_button=on_action,
        )

    def open_shortcuts_dialog(self) -> None:
        present_shortcuts_dialog(self, on_fallback_toast=self.show_notification)

    def _window_title(self) -> str:
        return _("Waydroid AIO — {name}").format(name=self.instance_name)

    def _on_sync_state_changed(self, active: bool, count: int) -> None:
        if hasattr(self, "toolbar"):
            self.toolbar.set_sync_indicator(active, count)

    def _on_sync_status_changed(self, status) -> None:
        if hasattr(self, "toolbar"):
            self.toolbar.set_sync_status(status)

    def _load_window_geometry(self) -> dict[str, object]:
        try:
            if not self._geometry_path.is_file():
                return {}
            data = json.loads(self._geometry_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError, json.JSONDecodeError):
            return {}

    def _save_window_geometry(self) -> None:
        try:
            raw_w = self.mini_width or getattr(self, "windowed_width", 0) or 0
            width = int(raw_w)
            if width < 360:
                return
            map_w, map_h = self.viewport.mapping_size
            height = round(width * map_h / map_w) if map_w > 0 else 0
            atomic_write_json(
                self._geometry_path,
                {
                    "width": width,
                    "height": height,
                    "maximized": bool(self.is_maximized()),
                },
            )
        except OSError as exc:
            logger.debug("Could not persist window geometry to %s: %s", self._geometry_path, exc)

    def _sync_hint_opacity(self, settings, key: str) -> None:
        controller = self.widget_transparency_controller
        controller.hint_opacity = settings.get_double(key)
        controller.apply_to_all()

    def _on_map(self, _window) -> None:
        self.disconnect_by_func(self._on_map)
        surface = self.get_surface()
        if surface is not None:
            surface.connect("notify::scale", self._queue_resolution_refresh)
        asyncio.create_task(self._start_sync_bus())
        self.start_android()

    async def _start_sync_bus(self) -> None:
        try:
            await self.sync_bridge.start()
        except Exception as exc:
            logger.debug("SyncBridge could not start: %s", exc)

    def _sync_mapping_geometry(self) -> None:
        size = self.viewport.mapping_size
        if self.screen_geometry.get_host_resolution() == size:
            return
        self._release_mapping_input()
        edit = self.profiles.edit
        working = self.profiles.capture() if edit else None
        self.screen_geometry.set_host_resolution(*size)
        if edit:
            self.profiles.restore(edit.initial)
            edit.initial = self.profiles.capture()
            self.profiles.restore(working)
        else:
            self.profiles.load_initial()

    def _queue_resolution_refresh(self, *_) -> None:
        if self.server is None or not self.server.connected_event.is_set() or self._is_closing:
            return
        if self.resolution_refresh:
            self.resolution_refresh.cancel()
        self.resolution_refresh = asyncio.create_task(self._refresh_device_resolution())

    async def _refresh_device_resolution(self) -> None:
        surface = self.get_surface()
        scale = surface.get_scale() if surface is not None else 1
        expected = tuple(int(n * scale) for n in self.viewport.output_size)
        for delay in (0.12, 0.3, 0.7):
            await asyncio.sleep(delay)
            resolution = await self.scrcpy_lifecycle.adb_helper.get_screen_resolution()
            if resolution:
                self.screen_geometry.set_resolution(*resolution)
                if resolution == expected:
                    break

    def _use_waydroid_geometry(self, native_size) -> None:
        configured = [int(value) if value.isdecimal() else 0 for value in native_size]
        guest_w, guest_h = self.viewport.output_size
        size = (configured[0] or guest_w, configured[1] or guest_h) if any(configured) else None
        self._configure_output(size)

    def _configure_output(self, size) -> None:
        if size == self.viewport.configured_output:
            return
        self.viewport.set_configured_output(size)
        self._sync_mapping_geometry()
        self._set_width(self.windowed_width)

    def start_android(self) -> None:
        if self.startup is None or self.startup.done():
            self.status_box.set_visible(False)
            self.status_box.set_can_target(False)
            if hasattr(self, "adb_auth_banner"):
                self.adb_auth_banner.set_revealed(False)
            self.retry.set_label(_("Retry"))
            self.viewport.set_mapping_input(False)
            self.startup = asyncio.create_task(self._start())

    async def _start_with_display_mode(self, mode):
        surface = self.get_surface()
        scale = surface.get_scale() if surface is not None else 1
        logical_size = mode.logical_size(scale)
        self._configure_output(logical_size)
        if self.viewport.output_size != logical_size:
            allocated = asyncio.Event()

            def output_resized(viewport) -> None:
                if viewport.output_size == logical_size:
                    allocated.set()

            handler = self.viewport.connect("output-resized", output_resized)
            try:
                await asyncio.wait_for(allocated.wait(), 5)
            finally:
                self.viewport.disconnect(handler)

        address = await self.session.start(dpi=mode.dpi)
        native_size = await read_native_size(self.session.properties)
        if await clear_conflicting_native_size(self.session.properties, native_size, logical_size):
            logger.info("Reopening embedded Waydroid after clearing fixed output %s", native_size)
            await self.session.close()
            address = await self.session.start(dpi=mode.dpi)
            native_size = await read_native_size(self.session.properties)
            if any(native_size):
                logger.warning("Waydroid restored fixed display dimensions %s", native_size)
                self._use_waydroid_geometry(native_size)
        return address

    async def _confirm_session_switch(self, previous) -> bool:
        decision = asyncio.get_running_loop().create_future()
        dialog = Adw.AlertDialog(
            heading=_("Session Will Be Stopped"),
            body=_(
                "Opening the emulator will restart the current Waydroid session. "
                "Open Android apps will close."
            ),
        )
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("continue", _("Continue"))
        dialog.set_response_appearance("continue", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def respond(_dialog, response: str) -> None:
            if not decision.done():
                decision.set_result(response == "continue")

        dialog.connect("response", respond)
        dialog.present(self)
        if not await decision:
            return False
        await self.session.stop_confirmed_session(previous.wayland_display)
        return True

    async def _wait_for_adb_authorization(self, adb) -> None:
        message = _("Tap 'Allow' in Android's USB debugging prompt.")

        def _on_unauthorized() -> None:
            self.boot_state.transition(BootPhase.AWAITING_ADB_AUTH)
            self.show_notification(message, duration_ms=8000)

        session = getattr(self, "session", None)
        check_alive = getattr(session, "check_running", None)
        try:
            if callable(check_alive):
                await adb.wait_for_authorization(
                    on_unauthorized=_on_unauthorized,
                    check_alive=check_alive,
                )
            else:
                await adb.wait_for_authorization(on_unauthorized=_on_unauthorized)
        finally:
            if hasattr(self, "adb_auth_banner"):
                self.adb_auth_banner.set_revealed(False)
            self.dismiss_notification(message)

    def _on_boot_state_changed(self, state: BootState) -> None:
        show_adb_banner = state.phase == BootPhase.AWAITING_ADB_AUTH
        if hasattr(self, "adb_auth_banner"):
            if show_adb_banner:
                self.adb_auth_banner.set_title(state.description)
            self.adb_auth_banner.set_revealed(show_adb_banner)
        if not state.blocks_display:
            self.status_box.set_visible(False)
            self.status_box.set_can_target(False)
            if show_adb_banner and hasattr(self, "viewport") and self.viewport is not None:
                self.viewport.set_mapping_input(False)
            return
        self.status_box.set_title(state.title)
        self.status_box.set_description(state.description)
        self.status_box.set_icon_name(
            "dialog-error-symbolic" if state.phase == BootPhase.ERROR else ""
        )
        self._boot_spinner.set_visible(state.busy)
        self.status.set_label(state.error_detail)
        self.status.set_visible(bool(state.error_detail))
        has_actions = bool(state.recovery_actions)
        self._boot_actions_box.set_visible(has_actions)
        if has_actions:
            self.retry.set_visible(RecoveryAction.RETRY in state.recovery_actions)
            self._restart_btn.set_visible(RecoveryAction.RESTART_INSTANCE in state.recovery_actions)
            self._diag_btn.set_visible(RecoveryAction.OPEN_DIAGNOSTICS in state.recovery_actions)
        self.status_box.set_can_target(True)
        self.status_box.set_visible(True)

    async def _start(self) -> None:
        observer = None
        gps_task: asyncio.Task[None] | None = None
        try:
            self.boot_state.transition(BootPhase.STARTING_BRIDGE)
            await self.bridge.register_lease()
            status = await self.session.status()
            if status.state != SessionState.RUNNING:
                cfg = self.instance_config or InstanceConfig(
                    id=self.instance_id, name=self.instance_name, slot=self.slot
                )
                await self.bridge.ensure_instance(cfg)
                await self.bridge.register_lease()
                status = await self.session.status()
            self.boot_state.transition(BootPhase.WAITING_ANDROID)
            if (
                status.state == SessionState.RUNNING
                and status.wayland_display != self.session.socket
            ):
                if not await self._confirm_session_switch(status):
                    self.request_shutdown()
                    return
            mode = self.selected_display_mode()
            self.boot_state.transition(BootPhase.CONNECTING_DISPLAY)
            address = await self._start_with_display_mode(mode)
            service = self.scrcpy_lifecycle
            service.adb_helper.serial = f"{address}:5555"
            await self._wait_for_adb_authorization(service.adb_helper)
            await apply_android_mode(service.adb_helper.serial, mode)
            if not await service.setup():
                raise RuntimeError(_("Could not connect the Android input controls over ADB."))
            if self.server is None:
                raise RuntimeError(_("Android input control server is unavailable."))
            await asyncio.wait_for(self.server.connected_event.wait(), 20)
            self.boot_state.transition(BootPhase.READY)
            asyncio.create_task(self._reapply_saved_instance_limits(service.adb_helper.serial))
            self._start_auto_macros()
            self._sync_host_clipboard_to_android()
            if self._pending_open_packages:
                queued = list(self._pending_open_packages)
                self._pending_open_packages.clear()
                asyncio.create_task(self.drop_zone.install_packages(queued))
            if self._pending_launch_packages:
                queued_pkgs = list(self._pending_launch_packages)
                self._pending_launch_packages.clear()
                for pkg in queued_pkgs:
                    asyncio.create_task(
                        self._launch_android_package(pkg, service.adb_helper.serial)
                    )
            self.fixed.set_visible(self.server.connected_event.is_set())
            self.viewport.set_mapping_input(self.server.connected_event.is_set())
            self._set_active_display_mode(mode)
            self.android_tasks = AndroidTasks(
                service.adb_helper.serial,
                self._tasks_changed,
                self.show_notification,
                unavailable=lambda: self.toolbar.tabs.update_tasks([], 0),
            )
            observer = asyncio.create_task(self.android_tasks.observe())

            async def _restore_gps_bg(serial: str) -> None:
                try:
                    await self.tools.location.attach(serial)
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    logger.exception("Could not restore virtual GPS on %s", self.session.socket)
                    self.show_notification(str(error))

            gps_task = asyncio.create_task(_restore_gps_bg(service.adb_helper.serial))
            self.ime_setup.attach(service.adb_helper.serial)
            self._queue_resolution_refresh()
            self.canvas.grab_focus()
            logger.info(
                "Emulator ready on %s with Android output %s",
                self.session.socket,
                self.screen_geometry.get_resolution(),
            )
            await self.server.disconnected_event.wait()
            raise ConnectionError(_("Android input disconnected."))
        except Exception as error:
            logger.exception("Embedded display on %s: %s", self.session.socket, error)
            title, description, detail = map_boot_error(error, operation="start")
            self.boot_state.fail(description, title=title, error_detail=detail)
        finally:
            self.fixed.set_visible(False)
            self.viewport.set_mapping_input(False)
            self._set_active_display_mode(None, connected=False)
            self._release_mapping_input()
            self.key_mapping_handler.forget_presses()
            if gps_task is not None and not gps_task.done():
                gps_task.cancel()
                await asyncio.gather(gps_task, return_exceptions=True)
            await self.tools.location.detach()
            await self.ime_setup.detach()
            if observer:
                observer.cancel()
                await asyncio.gather(observer, return_exceptions=True)
                self.android_tasks = None
                self.toolbar.tabs.update_tasks([], 0)

    def _sync_perf_hud_pause(self) -> None:
        hud = getattr(self, "perf_hud", None)
        if hud is None:
            return
        minimized = False
        surface = self.get_surface()
        if surface is not None and hasattr(surface, "get_state"):
            state = surface.get_state()
            minimized = bool(
                state
                & (
                    getattr(Gdk.ToplevelState, "MINIMIZED", 0)
                    | getattr(Gdk.ToplevelState, "SUSPENDED", 0)
                )
            )
        should_pause = self._boss_hidden or minimized or not self.is_active()
        hud.set_paused(should_pause)

    def _sync_host_clipboard_to_android(self) -> None:
        if not self._clipboard_sync_enabled:
            return
        if self.server is None or not self.server.connected_event.is_set():
            return
        try:
            display = self.get_display() or Gdk.Display.get_default()
            if display is None:
                return
            clipboard = display.get_clipboard()

            def _on_read(cb, result) -> None:
                if not self._clipboard_sync_enabled:
                    return
                try:
                    text = cb.read_text_finish(result)
                except GLib.Error:
                    return
                if not text or text == self._last_synced_clipboard:
                    return
                if self.server is None or not self.server.connected_event.is_set():
                    return
                from waydroid_aio.engine.core.control_msg import SetClipboardMsg

                self._last_synced_clipboard = text
                try:
                    self.server.send(SetClipboardMsg(text=text, paste=False).pack())
                except Exception as exc:
                    logger.debug("Could not sync clipboard to Android: %s", exc)

            clipboard.read_text_async(None, _on_read)
        except Exception as exc:
            logger.debug("Clipboard read unavailable: %s", exc)

    def _on_input_focus_changed(self, *_) -> None:
        self._sync_perf_hud_pause()
        if not self.is_active() or (
            hasattr(self, "get_visible_dialog") and self.get_visible_dialog()
        ):
            self.key_mapping_handler.forget_presses()
            self._release_mapping_input()
        elif self.is_active():
            self._sync_host_clipboard_to_android()

    def _ime_changed(self, visible: bool) -> None:
        if visible == self.key_mapping_handler.ime_visible:
            return
        self.key_mapping_handler.set_ime_visible(visible)
        logger.debug("Embedded Android IME visible=%s", visible)
        if visible and self.current_mode == self.MAPPING_MODE:
            self._release_mapping_input()

    def _release_mapping_input(self) -> None:
        self.default_handler.mouse_handler.finish_zoom(cancel=True)
        if self.gamepad:
            self.gamepad.reset()
        self.key_mapping_manager.release_pressed()
        if self.recorder.player:
            self.recorder.stop()
        for control in self.workspace_manager.iter_widgets():
            if hasattr(control, "stop_gesture"):
                control.stop_gesture()
        self.event_bus.emit(Event(EventType.EXIT_STARING, self, None))

    def _tasks_changed(self, apps: list[dict], active: int) -> None:
        self.toolbar.tabs.update_tasks(apps, active)
        package = next((app["package"] for app in apps if app["id"] == active), "home")
        self.foreground_package = package
        if package != self.profiles.package and not self.profiles.edit:
            if self.profile_dialog:
                self.profile_dialog.close()
            self.select_input()

    def select_input(self, kind=None) -> None:
        if self.profiles.edit:
            return
        if self.foreground_package != self.profiles.package or (
            kind and kind != self.profiles.kind
        ):
            self._release_mapping_input()
            try:
                self.profiles.switch(self.foreground_package, kind)
            except (ValueError, OSError) as error:
                self.show_notification(str(error))
        self.toolbar.sync_mode()

    def open_profiles(self) -> None:
        if self.profiles.edit:
            return
        if self.profile_dialog is None:
            self.profile_dialog = MappingProfilesDialog(self, self.profiles.kind)
            self.profile_dialog.on_dismissed(lambda *_: setattr(self, "profile_dialog", None))
        self.profile_dialog.present()

    def attach_widget_at_position(self, widget, x, y) -> None:
        widget.profile_kind = self.profiles.kind
        widget.enable_hint_settings()
        if (
            self.gamepad
            and widget.profile_kind == "gamepad"
            and hasattr(widget, "enable_trigger_repeat")
        ):
            widget.enable_trigger_repeat(self.gamepad.available_triggers)
        super().attach_widget_at_position(widget, x, y)
        widget.get_config_manager().connect(
            "config-changed", lambda *_: self.queue_editor_refresh()
        )
        self.queue_editor_refresh()

    def _on_widget_settings_requested(self, event) -> None:
        widget = event.source
        if (
            self.gamepad
            and widget.profile_kind == "gamepad"
            and hasattr(widget, "enable_trigger_repeat")
        ):
            widget.enable_trigger_repeat(self.gamepad.available_triggers)
        super()._on_widget_settings_requested(event)

    def _redraw_gamepad_keycaps(self) -> None:
        for widget in self.workspace_manager.iter_widgets():
            widget.queue_draw()

    def queue_editor_refresh(self) -> None:
        if self.profiles.edit and not getattr(self, "_editor_refresh", 0):

            def update() -> bool:
                self._editor_refresh = 0
                self.toolbar.sync_mode()
                return GLib.SOURCE_REMOVE

            self._editor_refresh = GLib.idle_add(update)

    def edit_profile(self, new: bool = False, ident=None) -> None:
        if self.profiles.edit:
            return
        self._release_mapping_input()
        try:
            self.profiles.begin_edit(new, ident)
        except (ValueError, OSError) as error:
            self.show_notification(str(error))
            return
        self.switch_mode(self.EDIT_MODE)
        self.toolbar.sync_mode()

    def finish_profile(self, save: bool) -> bool:
        try:
            if save:
                self.clear_all_selections()
            self.profiles.finish(save)
        except (OSError, ValueError) as error:
            logger.exception("Failed to finish mapping profile")
            self.show_notification(str(error))
            return False
        super().switch_mode(self.MAPPING_MODE)
        self.select_input()
        return True

    def cycle_profile(self, offset: int) -> None:
        if self.profiles.edit:
            return
        lib = self.profiles.library()
        entries = lib.entries()
        if not entries:
            return
        ids = [ident for ident, _, _ in entries]
        active = lib.active()
        index = ids.index(active) if active in ids else (-1 if offset > 0 else 0)
        ident, entry_name, _ = entries[(index + offset) % len(entries)]
        applied_name = self.profiles.apply(ident)
        self.show_notification(applied_name or entry_name)

    def task_action(self, action: str, task_id: int) -> None:
        if self.android_tasks and not self.profiles.edit:
            self.android_tasks.command(action, task_id)
        self.canvas.grab_focus()

    def send_key(self, keycode) -> None:
        if self.profiles.edit:
            return
        if self.server is None or not self.server.connected_event.is_set():
            self.show_notification(_("Android input is not connected."))
            return
        for action in (AKeyEventAction.DOWN, AKeyEventAction.UP):
            message = InjectKeycodeMsg(action, keycode, 0, 0)
            self.event_bus.emit(Event(EventType.CONTROL_MSG, self, message))

    def switch_mode(self, new_mode):
        if new_mode == self.MAPPING_MODE and self.profiles.edit:
            self.request_cancel_profile()
            return False
        return super().switch_mode(new_mode)

    def _on_canvas_press(self, _gesture, _count, x, y) -> None:
        if self.current_mode == self.MAPPING_MODE:
            self.canvas.grab_focus()
            self.host_ime.clicked(x, y)

    def _on_mode_changed(self, widget, pspec) -> None:
        self._release_mapping_input()
        self.key_mapping_handler.forget_presses()
        if self.current_mode == self.EDIT_MODE:
            self.recorder.stop()
            self.profiles.begin_edit()
        super()._on_mode_changed(widget, pspec)
        self.widget_transparency_controller.apply_to_all()
        self.set_title(self._window_title())
        self.toolbar.sync_mode()

    def _on_shortcut(self, _controller, keyval, _keycode, state) -> bool:
        if hasattr(self, "get_visible_dialog") and self.get_visible_dialog():
            return False
        mods = state & Gtk.accelerator_get_default_mod_mask()
        if keyval == Gdk.KEY_F1 and mods == Gdk.ModifierType.SHIFT_MASK:
            if self.profiles.edit:
                self.request_cancel_profile()
            else:
                self.edit_profile()
            return True
        if self.profiles.edit:
            if keyval == Gdk.KEY_Menu or (
                keyval == Gdk.KEY_F10 and mods & Gdk.ModifierType.SHIFT_MASK
            ):
                width, height = self.screen_geometry.get_host_resolution()
                self._show_widget_creation_menu(width // 2, height // 2)
                return True
            if keyval in (Gdk.KEY_z, Gdk.KEY_Z) and mods & Gdk.ModifierType.CONTROL_MASK:
                if mods & Gdk.ModifierType.SHIFT_MASK:
                    self.redo_profile_edit()
                else:
                    self.undo_profile_edit()
                return True
            self.queue_editor_refresh()
            if keyval == Gdk.KEY_Escape:
                self.clear_all_selections()
                return True
            return False
        if keyval == Gdk.KEY_F1 and mods == Gdk.ModifierType(0):
            if hasattr(self.toolbar, "mapping"):
                self.toolbar.mapping.popup()
            return True
        if keyval == Gdk.KEY_F3 and mods == Gdk.ModifierType(0):
            self.toggle_perf_hud()
            return True
        if keyval in (Gdk.KEY_r, Gdk.KEY_R) and mods == Gdk.ModifierType.CONTROL_MASK:
            self.run_device_action(self.tools.rotate)
            return True
        if keyval == Gdk.KEY_question and (mods & ~Gdk.ModifierType.SHIFT_MASK) == (
            Gdk.ModifierType.CONTROL_MASK
        ):
            self.open_shortcuts_dialog()
            return True
        if (
            not self.key_mapping_handler.ime_visible
            and mods & Gdk.ModifierType.CONTROL_MASK
            and keyval in (Gdk.KEY_bracketleft, Gdk.KEY_bracketright)
        ):
            self.cycle_profile(1 if keyval == Gdk.KEY_bracketright else -1)
            return True
        if mods & Gdk.ModifierType.CONTROL_MASK and keyval in (Gdk.KEY_Tab, Gdk.KEY_ISO_Left_Tab):
            if mods & Gdk.ModifierType.SHIFT_MASK or keyval == Gdk.KEY_ISO_Left_Tab:
                self.toolbar.tabs.select_previous_tab()
            else:
                self.toolbar.tabs.select_next_tab()
            return True
        if keyval == Gdk.KEY_F9:
            if mods & Gdk.ModifierType.SHIFT_MASK:
                self.tools.toggle_record()
            else:
                self.tools.screenshot()
            return True
        if keyval == Gdk.KEY_0 and mods & Gdk.ModifierType.CONTROL_MASK:
            self.toolbar.volume.popup()
            return True
        if keyval in (Gdk.KEY_s, Gdk.KEY_S) and mods == (
            Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK
        ):
            paused = self.sync_bridge.toggle_pause()
            if paused is None:
                self.toolbar.open_sync_popover()
            elif paused:
                self.show_notification(_("Sync Group paused (Ctrl+Shift+S to resume)"))
            else:
                self.show_notification(_("Sync Group resumed"))
            return True
        if keyval in (Gdk.KEY_h, Gdk.KEY_H) and mods == (
            Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK
        ):
            self.trigger_boss_key()
            return True
        if keyval in (Gdk.KEY_g, Gdk.KEY_G) and mods == Gdk.ModifierType.ALT_MASK:
            self.toggle_mini()
            return True
        if keyval == Gdk.KEY_F11:
            self.toggle_fullscreen()
            return True
        if keyval == Gdk.KEY_Escape and self.is_fullscreen():
            if self.toolbar.has_open_popover():
                return False
            self.toggle_fullscreen()
            return True
        if not self.key_mapping_handler.ime_visible and self._macro_hotkey_map:
            hk = format_key_event_hotkey(keyval, state)
            entry = self._macro_hotkey_map.get(hk) if hk else None
            if entry is not None:
                self._play_macro_entry(entry)
                return True
        return False

    def _reveal_fullscreen_control(self, _motion, _x, y) -> None:
        self.exit_fullscreen.set_visible(self.is_fullscreen() and y < 54)

    def toggle_maximize(self) -> None:
        self._cancel_pending_resize()
        if self.is_maximized():
            self.unmaximize()
        else:
            self.viewport.set_size_request(-1, -1)
            self.maximize()

    def _maximized_changed(self, *_) -> None:
        maximized = self.is_maximized()
        if maximized:
            self.viewport.set_size_request(-1, -1)
        elif not self.is_fullscreen():
            self._set_width(self.windowed_width)
        self._update_resize_handles()

    def toggle_fullscreen(self) -> None:
        self._cancel_pending_resize()
        if self.is_fullscreen():
            self.unfullscreen()
        else:
            self.viewport.set_size_request(-1, -1)
            self.fullscreen()

    def _fullscreen_changed(self, *_) -> None:
        fullscreen = self.is_fullscreen()
        self.toolbar.widget.set_visible(not fullscreen or bool(self.profiles.edit))
        self.exit_fullscreen.set_visible(fullscreen)
        if not fullscreen and not self.is_maximized():
            self._set_width(self.windowed_width)
        self._update_resize_handles()

    def toggle_mini(self) -> None:
        if self.is_fullscreen():
            self.unfullscreen()
        if self.is_maximized():
            self.unmaximize()
        if self.mini_width is None:
            self.mini_width = self.windowed_width
            self._set_width(360)
        else:
            width, self.mini_width = self.mini_width, None
            self._set_width(width)
        self._sync_compact_bar()

    def _sync_compact_bar(self) -> None:
        if not hasattr(self, "compact_nav_bar"):
            return
        in_mini = self.mini_width is not None
        is_compact = self.toolbar.tabs.compact or in_mini
        self._exit_mini_btn.set_visible(in_mini)
        self.compact_nav_bar.set_revealed(is_compact and not self.is_fullscreen())

    def _on_offload_setting_changed(self, settings: Gio.Settings, key: str) -> None:
        self.viewport.set_offload_enabled(settings.get_boolean(key))
        if hasattr(self, "perf_hud") and self.perf_hud is not None:
            self.perf_hud.refresh_graphics_state()

    def toggle_perf_hud(self) -> None:
        next_mode = self.perf_hud.cycle_mode()
        self.show_notification(
            _("Performance HUD: {mode}").format(mode=next_mode.value.capitalize())
        )

    def _add_resize_handles(self, decoration: Gtk.Overlay) -> list[Gtk.Box]:
        start, end, fill = Gtk.Align.START, Gtk.Align.END, Gtk.Align.FILL
        handles: list[Gtk.Box] = []
        for cursor, horizontal, vertical, anchor in (
            ("n", fill, start, "BOTTOM"),
            ("s", fill, end, "TOP"),
            ("w", start, fill, "RIGHT"),
            ("e", end, fill, "LEFT"),
            ("nw", start, start, "BOTTOM_RIGHT"),
            ("ne", end, start, "BOTTOM_LEFT"),
            ("sw", start, end, "TOP_RIGHT"),
            ("se", end, end, "TOP_LEFT"),
        ):
            is_top = vertical == start
            is_corner = horizontal != fill and vertical != fill
            thickness = 4 if is_top else (14 if is_corner else 7)
            handle = Gtk.Box(halign=horizontal, valign=vertical)
            if cursor in ("w", "e"):
                # Keep side resize handles clear of header bar buttons
                handle.set_margin_top(46)
            handle.set_size_request(
                -1 if horizontal == fill else thickness,
                -1 if vertical == fill else thickness,
            )
            handle.set_cursor_from_name(cursor + "-resize")
            drag = Gtk.GestureDrag(button=Gdk.BUTTON_PRIMARY)
            drag.connect("drag-begin", self._begin_resize, cursor, anchor)
            drag.connect("drag-update", self._resize, cursor)
            handle.add_controller(drag)
            decoration.add_overlay(handle)
            handles.append(handle)
        return handles

    def _begin_resize(self, gesture, _x, _y, edge, anchor) -> None:
        self._cancel_pending_resize()
        self._drag_width = self.viewport.get_width()
        self._drag_height = self.viewport.get_height()
        self._drag_origin = gesture.get_current_event().get_position()[1:]
        self._resize_frame = None
        if hasattr(self, "set_gravity"):
            self.set_gravity(getattr(Gtk.WindowGravity, anchor))
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)
        logger.debug("Emulator resize from %s at width %d", edge, self._drag_width)

    def _resize(self, gesture, _offset_x, _offset_y, edge) -> None:
        event = gesture.get_current_event()
        if event is None or event.get_time() == Gdk.CURRENT_TIME:
            return
        ok, x, y = event.get_position()
        if ok:
            map_w, map_h = self.viewport.mapping_size

            def width_at(origin):
                dx, dy = x - self._drag_origin[0], y - self._drag_origin[1]
                if hasattr(self, "set_gravity"):
                    if "w" in edge:
                        dx -= origin[0] - self._drag_width
                    if "n" in edge:
                        dy -= origin[1] - self._drag_height
                return self.viewport.drag_width(self._drag_width, map_h / map_w, edge, dx, dy)

            self._cancel_pending_resize()
            width = width_at((self.viewport.get_width(), self.viewport.get_height()))
            clock = self.get_frame_clock()
            if self._resize_frame is not None:
                timings = clock.get_timings(self._resize_frame)
                if timings is None or not timings.get_complete():
                    previous = width_at(self._previous_drag_size)
                    self._pending_resize = GLib.timeout_add(
                        30, self._finish_drag_sample, event.get_time(), previous, width
                    )
                    return
            self._apply_drag_width(width)

    def _finish_drag_sample(self, timestamp, previous, current) -> bool:
        self._pending_resize = 0
        timings = self.get_frame_clock().get_timings(self._resize_frame)
        presented = timings.get_presentation_time() if timings else 0
        after_present = presented and (timestamp - presented // 1000) % 2**32 < 2**31
        self._apply_drag_width(current if after_present else previous)
        return GLib.SOURCE_REMOVE

    def _apply_drag_width(self, width) -> None:
        if round(width) != self.windowed_width:
            self._previous_drag_size = (
                self.viewport.get_width(),
                self.viewport.get_height(),
            )
            self._set_width(width, dragging=True)
            self._resize_frame = self.get_frame_clock().get_frame_counter() + 1

    def _cancel_pending_resize(self) -> None:
        if self._pending_resize:
            GLib.source_remove(self._pending_resize)
            self._pending_resize = 0

    def _update_resize_handles(self, *_) -> None:
        enabled = not self.preferences.get_boolean("emulator-lock-size")
        for handle in self.resize_handles:
            handle.set_visible(enabled and not self.is_fullscreen() and not self.is_maximized())

    # --- Dialogs & Cross-Window Actions ---

    def open_device_settings(self, page: str | None = None) -> None:
        if self.device_settings is None:
            dialog = DeviceSettingsDialog(
                self,
                self.preferences,
                restart=self.restart_now,
                instance_cfg=self.instance_config,
                store=self.store,
                bridge=self.bridge,
                is_running=True,
                get_serial=lambda: getattr(self.scrcpy_lifecycle.adb_helper, "serial", None),
                is_eco_active=lambda: self._eco_mode,
                on_display_mode_saved=self._persist_display_mode_to_store,
                on_clipboard_sync_changed=self._set_clipboard_sync_enabled,
                on_instance_updated=self._on_instance_config_updated,
            )
            self.device_settings = dialog
            dialog.connect("closed", lambda *_: setattr(self, "device_settings", None))
            self._sync_display_settings()
        if page:
            self.device_settings.stack.set_visible_child_name(page)
        self.device_settings.present(self)

    def _on_instance_config_updated(self, updated: InstanceConfig) -> None:
        self.instance_config = updated
        self.instance_name = updated.name
        self.set_title(self._window_title())

    async def _reapply_saved_instance_limits(self, serial: str) -> None:
        cfg = self.store.get(self.instance_id) or self.instance_config
        if cfg is None:
            return
        self.instance_config = cfg
        if cfg.cpu_cores or cfg.ram_limit_mb or self._eco_mode:
            try:
                await self.bridge.apply_limits(
                    self.slot,
                    cpu_cores=cfg.cpu_cores,
                    ram_mb=cfg.ram_limit_mb,
                    eco=self._eco_mode,
                    eco_cpu_quota=cfg.eco_cpu_quota if self._eco_mode else None,
                )
            except Exception as exc:
                logger.warning("Could not reapply saved CPU/RAM limits on boot: %s", exc)
        effective_fps = (
            cfg.eco_fps_limit
            if (self._eco_mode and cfg.eco_fps_limit and cfg.eco_fps_limit > 0)
            else cfg.fps_limit
        )
        if effective_fps and effective_fps > 0:
            ok, msg = await apply_fps_limit(serial, effective_fps)
            if not ok:
                logger.debug("Saved FPS limit %s not applied: %s", effective_fps, msg)

    def _sync_transfer_banner(self) -> None:
        active = self.transfer_coordinator.active_tasks
        if active:
            task = active[0]
            self._transfer_banner_task_id = task.id
            self._transfer_banner_mode = "cancel"
            suffix = f" (+{len(active) - 1} queued)" if len(active) > 1 else ""
            self.transfer_banner.set_title(f"{task.label}{suffix}")
            self.transfer_banner.set_button_label(_("Cancel"))
            self.transfer_banner.set_revealed(True)
            return
        failed = self.transfer_coordinator.failed_tasks
        if failed:
            task = failed[-1]
            self._transfer_banner_task_id = task.id
            if task.retryable:
                self._transfer_banner_mode = "retry"
                self.transfer_banner.set_button_label(_("Retry"))
            else:
                self._transfer_banner_mode = "dismiss"
                self.transfer_banner.set_button_label(_("Dismiss"))
            self.transfer_banner.set_title(
                _("Transfer failed: {label} — {err}").format(label=task.label, err=task.error)
            )
            self.transfer_banner.set_revealed(True)
            return
        self._transfer_banner_task_id = None
        self._transfer_banner_mode = "none"
        self.transfer_banner.set_revealed(False)

    def _on_transfer_banner_action(self, *_args) -> None:
        if self._transfer_banner_mode == "cancel" and self._transfer_banner_task_id:
            self.transfer_coordinator.cancel_task(self._transfer_banner_task_id)
        elif self._transfer_banner_mode == "retry" and self._transfer_banner_task_id:
            retried = self.transfer_coordinator.retry_task(self._transfer_banner_task_id)
            if retried is None:
                self.transfer_coordinator.clear_finished()
                self.transfer_banner.set_revealed(False)
        elif self._transfer_banner_mode == "dismiss":
            self.transfer_coordinator.clear_finished()
            self.transfer_banner.set_revealed(False)

    def _on_transfer_completed(self, task) -> None:
        if task.kind == "install_pkg":
            self.show_notification(_("Installed {name}").format(name=Path(task.source).name))
        elif task.kind == "push":
            self.show_notification(
                _("Sent {name} to {dst}").format(name=Path(task.source).name, dst=task.destination)
            )
        elif task.kind == "pull":
            self.show_notification(_("Exported to {path}").format(path=task.destination))

    def _on_transfer_failed(self, task) -> None:
        detail = getattr(task, "error_detail", "") or ""
        if detail:

            def _show_details() -> None:
                show_error_dialog(
                    self,
                    heading=_("{label} Failed").format(label=task.label),
                    body=task.error,
                    detail=detail,
                )

            self.show_notification(
                _("{label} failed: {err}").format(label=task.label, err=task.error),
                duration_ms=5000,
                action_label=_("Details"),
                on_action=_show_details,
            )

    def _persist_display_mode_to_store(self, mode) -> None:
        if self.instance_config is not None:
            try:
                self.instance_config = self.store.update_instance(
                    self.instance_id,
                    width=mode.width,
                    height=mode.height,
                    dpi=mode.dpi,
                )
            except Exception as exc:
                logger.warning("Could not persist display mode to InstanceStore: %s", exc)

    def _set_clipboard_sync_enabled(self, enabled: bool) -> None:
        self._clipboard_sync_enabled = bool(enabled)

    def _attach_host_clipboard(self) -> None:
        display = self.get_display()
        if display is None:
            return
        clipboard = display.get_clipboard()
        self._host_clipboard_handler = clipboard.connect("changed", self._on_host_clipboard_changed)

    def _on_host_clipboard_changed(self, clipboard: Gdk.Clipboard) -> None:
        if (
            not self._clipboard_sync_enabled
            or self.server is None
            or not self.server.connected_event.is_set()
        ):
            return
        clipboard.read_text_async(None, self._on_host_clipboard_text_ready)

    def _on_host_clipboard_text_ready(self, clipboard: Gdk.Clipboard, result) -> None:
        if not self._clipboard_sync_enabled:
            return
        try:
            text = clipboard.read_text_finish(result)
        except Exception:
            return
        if not text or text == self._last_synced_clipboard:
            return
        self._last_synced_clipboard = text
        self.event_bus.emit(Event(EventType.CONTROL_MSG, self, SetClipboardMsg(text)))

    def _on_device_clipboard(self, event: Event) -> None:
        if not self._clipboard_sync_enabled:
            return
        text = str(event.data or "")
        if not text or text == self._last_synced_clipboard:
            return
        self._last_synced_clipboard = text
        display = self.get_display()
        if display is not None:
            display.get_clipboard().set(text)

    async def set_eco_mode(self, enabled: bool) -> None:
        result = await self.eco_controller.set_eco_mode(bool(enabled))
        self._eco_mode = result.enabled
        self.toolbar.set_eco_state(result.enabled)
        self.toolbar.set_mute_state(self.eco_controller.muted)
        if not result.limits_ok:
            self.show_notification(
                _("Eco Mode failed: {err}").format(
                    err=result.error or _("Could not apply resource limits")
                ),
                duration_ms=5000,
            )
            return
        if result.partial:
            self.show_notification(result.error, duration_ms=5000)
            return
        self.show_notification(
            _("Eco Mode enabled (CPU throttled & audio muted)")
            if result.enabled
            else _("Eco Mode disabled")
        )

    async def set_audio_muted(self, muted: bool) -> None:
        result = await self.eco_controller.set_muted(bool(muted))
        self.toolbar.set_mute_state(result.muted)
        if result.error:
            self.show_notification(result.error)
        else:
            self.show_notification(_("Audio muted") if result.muted else _("Audio unmuted"))

    def _on_capture_state_changed(self, *_args) -> None:
        if not hasattr(self, "toolbar"):
            return
        recording_video = self.tools.is_recording
        active = recording_video or self.recorder.is_recording or self.recorder.is_playing
        if recording_video:
            self._update_recording_pill_label()
            can_pause = self.tools._host_recorder is not None
            self.toolbar.record_pause_btn.set_visible(can_pause)
            if can_pause:
                paused = self.tools.is_recording_paused
                self.toolbar.record_pause_btn.set_icon_name(
                    "media-playback-start-symbolic" if paused else "media-playback-pause-symbolic"
                )
                self.toolbar.record_pause_btn.set_tooltip_text(
                    _("Resume Recording") if paused else _("Pause Recording")
                )
            if not self._record_timer_id:
                self._record_timer_id = GLib.timeout_add(500, self._tick_recording_timer)
        else:
            if self._record_timer_id:
                GLib.source_remove(self._record_timer_id)
                self._record_timer_id = 0
            self.toolbar.record_pause_btn.set_visible(False)
            if self.recorder.is_recording:
                self.toolbar.record_pill.set_label(_("Stop Macro Recording"))
            elif self.recorder.is_playing:
                self.toolbar.record_pill.set_label(_("Stop Macro"))
        self.toolbar.record_pill.set_visible(active)
        self.toolbar.record_box.set_visible(active)

    def _update_recording_pill_label(self) -> None:
        secs = int(self.tools.recording_elapsed_seconds)
        mins, rem = divmod(secs, 60)
        suffix = _(" (Paused)") if self.tools.is_recording_paused else ""
        self.toolbar.record_pill.set_label(
            _("Stop {m:02d}:{s:02d}{suf}").format(m=mins, s=rem, suf=suffix)
        )

    def _tick_recording_timer(self) -> bool:
        if not self.tools.is_recording:
            self._record_timer_id = 0
            return GLib.SOURCE_REMOVE
        self._update_recording_pill_label()
        return GLib.SOURCE_CONTINUE

    def toggle_pause_recording(self) -> None:
        paused = self.tools.toggle_pause_recording()
        if paused is None:
            return
        self.show_notification(_("Recording paused") if paused else _("Recording resumed"))

    def open_recording_settings(self) -> None:
        from waydroid_aio.core.screen_recorder import (
            AUDIO_MODES,
            RecordingConfig,
            is_ffmpeg_available,
        )

        cfg = self.tools.read_recording_config()
        ffmpeg_ok = is_ffmpeg_available()
        dialog = Adw.Dialog(
            title=_("Screen Recording Settings"),
            content_width=440,
            content_height=360 if not ffmpeg_ok else 340,
        )
        toolbar_view = Adw.ToolbarView()
        toolbar_view.add_top_bar(Adw.HeaderBar())
        if not ffmpeg_ok:
            banner = Adw.Banner(
                title=_(
                    "ffmpeg is not installed — host audio and unlimited recording are unavailable "
                    "(using legacy 3-minute mode)."
                ),
                revealed=True,
            )
            toolbar_view.add_top_bar(banner)
        page = Adw.PreferencesPage()
        group = Adw.PreferencesGroup(
            title=_("Host Recording (ffmpeg + PipeWire)"),
            description=_("Captures unlimited-duration MP4 video with optional host audio mixing."),
        )

        audio_labels = [
            _("None (Video Only)"),
            _("Game Audio"),
            _("Microphone"),
            _("Game + Microphone"),
        ]
        audio_row = Adw.ComboRow(
            title=_("Audio Source"),
            model=Gtk.StringList.new(audio_labels),
            selected=AUDIO_MODES.index(cfg.audio_mode) if cfg.audio_mode in AUDIO_MODES else 1,
        )
        audio_row.set_sensitive(ffmpeg_ok)
        group.add(audio_row)

        fps_row = Adw.SpinRow.new_with_range(15, 60, 5)
        fps_row.set_title(_("Frame Rate (FPS)"))
        fps_row.set_value(cfg.fps)
        fps_row.set_sensitive(ffmpeg_ok)
        group.add(fps_row)

        bitrate_row = Adw.SpinRow.new_with_range(1000, 50000, 1000)
        bitrate_row.set_title(_("Video Bitrate (kbps)"))
        bitrate_row.set_value(cfg.bitrate_kbps)
        bitrate_row.set_sensitive(ffmpeg_ok)
        group.add(bitrate_row)

        page.add(group)
        toolbar_view.set_content(page)
        dialog.set_child(toolbar_view)

        def _on_closed(_d) -> None:
            idx = audio_row.get_selected()
            mode = AUDIO_MODES[idx] if 0 <= idx < len(AUDIO_MODES) else "game"
            self.tools.save_recording_config(
                RecordingConfig(
                    audio_mode=mode,
                    fps=int(fps_row.get_value()),
                    bitrate_kbps=int(bitrate_row.get_value()),
                    mic_device=cfg.mic_device,
                )
            )

        dialog.connect("closed", _on_closed)
        dialog.present(self)

    def stop_active_capture(self) -> None:
        if self.tools.is_recording:
            self.tools.toggle_record()
        if self.recorder.is_recording or self.recorder.is_playing:
            self.recorder.stop()

    def undo_profile_edit(self) -> None:
        if self.profiles.undo():
            self.toolbar.sync_mode()

    def redo_profile_edit(self) -> None:
        if self.profiles.redo():
            self.toolbar.sync_mode()

    def request_cancel_profile(self, *, on_resolved: Callable[[], None] | None = None) -> None:
        if not self.profiles.edit:
            if callable(on_resolved):
                on_resolved()
            return
        if not self.profiles.dirty():
            self.finish_profile(False)
            if callable(on_resolved):
                on_resolved()
            return
        dialog = Adw.AlertDialog(
            heading=_("Discard Unsaved Profile Changes?"),
            body=_("Your edits to this Input Profile have not been saved."),
        )
        dialog.add_response("keep", _("Keep Editing"))
        dialog.add_response("discard", _("Discard"))
        dialog.add_response("save", _("Save"))
        dialog.set_response_appearance("discard", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_response_appearance("save", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("keep")
        dialog.set_close_response("keep")

        def _respond(_dlg, response: str) -> None:
            if response == "discard":
                self.finish_profile(False)
                if callable(on_resolved):
                    on_resolved()
            elif response == "save":
                self.toolbar.editor.request_save(on_saved=on_resolved)

        dialog.connect("response", _respond)
        dialog.present(self)

    def open_virtual_location(self, location_service) -> None:
        if self.location_window is None or self.location_window.closed:
            win = VirtualLocationWindow(self, location_service)
            self.location_window = win
            win.connect("closed", lambda *_: setattr(self, "location_window", None))
        self.location_window.present(self)

    def open_media_manager(self) -> None:
        serial = getattr(self.scrcpy_lifecycle.adb_helper, "serial", None)
        if not serial:
            self.show_notification(_("Android Instance is not connected over ADB."))
            return
        dialog = MediaManagerDialog(
            self,
            serial=serial,
            instance_id=self.instance_id,
            instance_name=(
                self.instance_config.name if self.instance_config is not None else self.instance_id
            ),
            notify=self.show_notification,
            coordinator=self.transfer_coordinator,
        )
        dialog.present(self)

    def handle_open_files(self, paths: list[Path]) -> None:
        """Install opened App Packages immediately when READY or queue until BootPhase.READY."""
        from waydroid_aio.core.xapk_service import is_supported_package

        packages = [p for p in paths if is_supported_package(p) and p.is_file()]
        if not packages:
            self.show_notification(
                _("Unsupported file type. Open .apk, .apks, .apkm, or .xapk files.")
            )
            return
        serial = getattr(self.scrcpy_lifecycle.adb_helper, "serial", None)
        if self.boot_state.state.phase == BootPhase.READY and serial:
            asyncio.create_task(self.drop_zone.install_packages(packages))
            return
        self._pending_open_packages.extend(packages)
        names = ", ".join(p.name for p in packages)
        self.show_notification(
            _("Queued {names} — will install once Android Instance is ready.").format(names=names)
        )

    def handle_launch_package(self, package: str) -> None:
        """Launch an Android package immediately when READY or queue until BootPhase.READY."""
        from waydroid_aio.core.app_manager_service import validate_package_name

        try:
            pkg = validate_package_name(package)
        except ValueError as exc:
            self.show_notification(str(exc))
            return
        serial = getattr(self.scrcpy_lifecycle.adb_helper, "serial", None)
        if self.boot_state.state.phase == BootPhase.READY and serial:
            asyncio.create_task(self._launch_android_package(pkg, serial))
            return
        if pkg not in self._pending_launch_packages:
            self._pending_launch_packages.append(pkg)
        self.show_notification(
            _("Queued {pkg} — will launch once Android Instance is ready.").format(pkg=pkg)
        )

    async def _launch_android_package(self, package: str, serial: str) -> None:
        from waydroid_aio.core.app_manager_service import AppManagerService

        try:
            await AppManagerService(serial).launch_app(package)
        except Exception as exc:
            logger.warning("Failed to launch package %s: %s", package, exc)
            self.show_notification(_("Could not launch {pkg}: {err}").format(pkg=package, err=exc))

    def open_gsf_dialog(self) -> None:
        dialog = GsfDialog(
            self,
            self.session.service,
            instance_name=self.instance_name,
            instance_cfg=self.instance_config,
            bridge=self.bridge,
            on_open_diagnostics=self.open_diagnostics,
            on_open_extensions=lambda: self.open_instance_manager(tab="extensions"),
        )
        dialog.present(self)

    def open_instance_manager(self, *, tab: str | None = None) -> None:
        from waydroid_aio.entrypoint import clean_owned_graphics_env

        launcher_bin = bundled_tool_path("waydroid-aio")
        argv = [launcher_bin] if launcher_bin else [sys.executable, sys.argv[0]]
        if tab:
            argv.extend(["--tab", tab])
        try:
            launcher = Gio.SubprocessLauncher.new(Gio.SubprocessFlags.NONE)
            clean_env = clean_owned_graphics_env()
            for key in (
                "GSK_RENDERER",
                "MESA_VK_WSI_PRESENT_MODE",
                "vblank_mode",
                "WAYDROID_AIO_OWNED_GRAPHICS_ENV",
                "WAYDROID_AIO_ACTIVE_RENDERER",
                "WAYDROID_AIO_ACTIVE_PRESENT_MODE",
            ):
                if key not in clean_env:
                    launcher.unsetenv(key)
            launcher.spawnv(argv)
        except Exception as exc:
            logger.exception("Failed launching Instance Manager")
            self.show_notification(str(exc))

    async def stop_container_and_unmount(self) -> None:
        if self.profiles.edit and self.profiles.dirty():

            def _resume_stop() -> None:
                asyncio.create_task(self.stop_container_and_unmount())

            self.request_cancel_profile(on_resolved=_resume_stop)
            return
        cfg = self.instance_config or InstanceConfig(
            id=self.instance_id, name=self.instance_name, slot=self.slot
        )
        decision: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        dialog = Adw.AlertDialog(
            heading=_("Stop Android Instance?"),
            body=_(
                "Stopping '{name}' will close all open Android apps and shut down this Android Instance."
            ).format(name=cfg.name),
        )
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("stop", _("Stop Instance"))
        dialog.set_response_appearance("stop", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def _respond(_dlg, response: str) -> None:
            if not decision.done():
                decision.set_result(response == "stop")

        dialog.connect("response", _respond)
        dialog.present(self)
        if not await decision:
            return

        self.show_notification(_("Stopping Android Instance {name}…").format(name=cfg.name))
        try:
            await self.bridge.stop_instance(cfg)
        except Exception as exc:
            logger.error("Host Bridge stop-instance failed: %s", exc)
            _title, description, detail = map_boot_error(exc, operation="stop")
            self.show_notification(description or detail, duration_ms=5000)
            return
        try:
            await self.session.close()
        except Exception:
            pass
        self.request_shutdown()

    def open_diagnostics(self) -> None:
        serial = getattr(self.scrcpy_lifecycle.adb_helper, "serial", None)
        dialog = DiagnosticsDialog(self, aio_home=self.store.aio_home, serial=serial)
        dialog.present(self)

    def _refresh_macro_hotkeys(self) -> None:
        from waydroid_aio.core.macro_store import normalize_hotkey

        mapping: dict[str, MacroEntry] = {}
        for entry in self.macro_store.list_macros():
            hk = normalize_hotkey(entry.hotkey)
            if hk:
                mapping[hk] = entry
        self._macro_hotkey_map = mapping

    def _start_auto_macros(self) -> None:
        for entry in self.macro_store.list_macros():
            if entry.auto_start and entry.recording:
                self._play_macro_entry(entry)
                break

    def _play_macro_entry(self, entry: MacroEntry) -> None:
        if entry.recording:
            try:
                decoded = self.recorder.decode_document(entry.recording)
            except ValueError as exc:
                self.show_notification(
                    _("Could not play macro '{name}': {err}").format(name=entry.name, err=exc)
                )
                return
            self.run_device_action(
                lambda: self.recorder.play(
                    decoded,
                    repeat_count=entry.repeat_count,
                    infinite=entry.infinite_loop,
                    interval_ms=entry.interval_ms,
                    speed=entry.speed,
                    max_duration_sec=entry.max_duration_sec,
                )
            )
        elif entry.commands:
            self.show_notification(
                _(
                    "'{name}' is a legacy command-only macro and cannot be replayed with the input recorder."
                ).format(name=entry.name)
            )
        else:
            self.show_notification(
                _("Macro '{name}' has no recorded events.").format(name=entry.name)
            )

    def open_macro_library(self) -> None:
        dialog = MacroLibraryDialog(
            self,
            self.macro_store,
            on_play=self._play_macro_entry,
            on_record_toggle=self.recorder.toggle,
            on_changed=self._refresh_macro_hotkeys,
        )
        dialog.present(self)

    def save_recording_to_library(self) -> None:
        if not self.recorder.events:
            self.show_notification(_("Record or import a macro first."))
            return
        from datetime import datetime

        snapshot = self.recorder.snapshot()
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        default_name = _("Macro {ts}").format(ts=datetime.now().strftime("%H:%M:%S"))

        def _commit(name: str) -> None:
            entry = MacroEntry(
                id=f"macro-{stamp}",
                name=name,
                commands=(),
                recording=snapshot,
            )
            self.macro_store.save_macro(entry)
            self._refresh_macro_hotkeys()
            self.show_notification(_("Saved '{name}' to Macro Library").format(name=name))

        dialog = MacroSaveDialog(self, default_name, on_save=_commit)
        dialog.present(self)

    def arrange_synced_windows(self, mode: str = "grid") -> None:
        sw, sh = 1920, 1080
        display = self.get_display()
        if display is not None:
            monitors = display.get_monitors()
            if monitors.get_n_items() > 0:
                geom = monitors.get_item(0).get_geometry()
                sw, sh = max(640, geom.width), max(480, geom.height)
        if not self.sync_bridge.request_arrange(mode, sw, sh):
            self.apply_window_arrangement(
                {"mode": mode, "x": 24, "y": 24, "width": sw // 2, "height": sh // 2}
            )

    def apply_window_arrangement(self, payload: dict) -> None:
        w = max(360, int(payload.get("width", 640)))
        h = max(240, int(payload.get("height", 480)))
        if self.is_fullscreen():
            self.unfullscreen()
        if self.is_maximized():
            self.unmaximize()
        self._cancel_pending_resize()
        self.mini_width = None
        map_w, map_h = self.viewport.mapping_size
        # Compute largest aspect-preserving viewport that fits within the tiled cell (w x h)
        chrome_h = 48
        avail_h = max(200, h - chrome_h)
        target_w = min(w, max(360, round(avail_h * map_w / map_h))) if map_h > 0 else w
        self._set_width(target_w)
        if supports_x11_window_control():
            x = int(payload.get("x", 0))
            y = int(payload.get("y", 0))
            self._x11_move_resize(x, y, w, h)
        else:
            self.show_notification(
                _(
                    "Resized window for {mode} layout (Wayland places windows automatically)."
                ).format(mode=payload.get("mode", "grid"))
            )

    def _x11_move_resize(self, x: int, y: int, w: int, h: int) -> None:
        import shutil
        import subprocess

        env = host_environment(system_path=True)
        wmctrl = shutil.which("wmctrl", path=env.get("PATH"))
        if wmctrl and self.get_title():
            try:
                subprocess.Popen(
                    host_command(wmctrl, "-r", self.get_title(), "-e", f"0,{x},{y},{w},{h}"),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=env,
                )
            except OSError:
                pass

    def set_always_on_top(self, enabled: bool) -> bool:
        if supports_x11_window_control():
            import shutil
            import subprocess

            env = host_environment(system_path=True)
            wmctrl = shutil.which("wmctrl", path=env.get("PATH"))
            if wmctrl and self.get_title():
                flag = "add,above" if enabled else "remove,above"
                try:
                    subprocess.Popen(
                        host_command(wmctrl, "-r", self.get_title(), "-b", flag),
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        env=env,
                    )
                    return True
                except OSError:
                    pass
        self.show_notification(
            _("Always on Top requires X11 or your compositor's window menu on Wayland.")
        )
        return False

    def trigger_boss_key(self) -> None:
        target_hidden = not self._boss_hidden
        if not self.sync_bridge.request_boss_key(target_hidden):
            self.apply_boss_key(target_hidden)

    def apply_boss_key(self, hidden: bool) -> None:
        target = bool(hidden)
        if target == self._boss_hidden:
            if not target:
                self.present()
            return
        self._boss_hidden = target
        self._sync_perf_hud_pause()
        if target:
            self._boss_saved_width = getattr(self, "windowed_width", None)
            self._save_window_geometry()
            self.minimize()
        else:
            self.unminimize()
            self.present()
            if (
                self._boss_saved_width is not None
                and not self.is_maximized()
                and not self.is_fullscreen()
            ):
                self._set_width(self._boss_saved_width)

    def selected_display_mode(self):
        mode = startup_display_mode(self.preferences)
        cfg = self.store.get(self.instance_id) or self.instance_config
        if cfg is not None and cfg.width > 0 and cfg.height > 0:
            from dataclasses import replace

            try:
                return replace(mode, width=cfg.width, height=cfg.height, dpi=cfg.dpi or mode.dpi)
            except TypeError:
                return mode
        return mode

    def _sync_display_settings(self) -> None:
        if self.device_settings and self.device_settings.display is not None:
            connected = (
                self._display_connected
                and self.server is not None
                and self.server.connected_event.is_set()
                and not self.restarting
            )
            self.device_settings.display.set_runtime_mode(self.active_display_mode, connected)

    def _set_active_display_mode(self, mode, *, connected: bool = True) -> None:
        self.active_display_mode = mode
        self._display_connected = connected
        if mode and mode != self.last_display_mode:
            self.last_display_mode = mode
            store_display_mode(self.preferences, "emulator-last-display-mode", mode)
        self._sync_display_settings()

    async def require_extension(self, extension_id: str) -> bool:
        if await self.extension_repository.is_installed(extension_id):
            return True
        self.show_notification(
            _("Install extension '{ext}' from Instance Manager → Extensions first.").format(
                ext=extension_id
            )
        )
        self.open_instance_manager()
        return False

    def run_local_action(self, callback) -> None:
        """Run an async local file action without requiring an active Android connection."""

        async def execute() -> None:
            try:
                await callback()
            except Exception as error:
                logger.exception("Local emulator action failed")
                self.show_notification(str(error))

        asyncio.create_task(execute())

    def run_device_action(self, callback) -> None:
        if self.server is None or not self.server.connected_event.is_set() or self.restarting:
            self.show_notification(_("Android input is not connected."))
            return

        async def execute() -> None:
            try:
                await callback()
            except Exception as error:
                logger.exception("Emulator device action failed")
                self.show_notification(str(error))

        asyncio.create_task(execute())

    def request_restart(self) -> None:
        if self.restarting or self._is_closing or self.restart_dialog:
            return
        dialog = self.restart_dialog = Adw.AlertDialog(
            heading=_("Restart Android?"),
            body=_("Open Android apps will close."),
        )
        dialog.add_response("cancel", _("Later"))
        dialog.add_response("restart", _("Restart"))
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def respond(_dialog, response: str) -> None:
            self.restart_dialog = None
            if response == "restart":
                self.restart_now()

        dialog.connect("response", respond)
        dialog.present(self)

    def restart_now(self) -> bool:
        if self.restarting or self._is_closing or self.restart_dialog:
            return False
        self.restarting = True
        self.start_restart = asyncio.create_task(self._restart())
        return True

    async def _restart(self) -> None:
        try:
            if self.startup:
                self.startup.cancel()
                await asyncio.gather(self.startup, return_exceptions=True)
            self.recorder.stop()
            await self.tools.finish()
            await self.cleanup_scrcpy()
            await self.session.close()
            if self.server is not None and self.server.connected_event.is_set():
                await asyncio.wait_for(self.server.disconnected_event.wait(), 10)
            if not self._is_closing:
                self.startup = None
                self.start_android()
        except Exception as error:
            logger.exception("Could not restart embedded Waydroid")
            title, description, detail = map_boot_error(error, operation="restart")
            self.boot_state.fail(description, title=title, error_detail=detail)
        finally:
            self.restarting = False

    def restore_size(self) -> None:
        self.mini_width = None
        if self.is_fullscreen():
            self.unfullscreen()
        if self.is_maximized():
            self.unmaximize()
        self._set_width(self.viewport.DEFAULT_WINDOW_SIZE[0])

    def _set_width(self, width, *, dragging: bool = False) -> None:
        if not dragging:
            self._cancel_pending_resize()
            if hasattr(self, "set_gravity"):
                self.set_gravity(Gtk.WindowGravity.TOP_LEFT)
        monitor = (
            self.get_display().get_monitor_at_surface(self.get_surface())
            if self.get_surface()
            else None
        )
        map_w, map_h = self.viewport.mapping_size
        max_width = self.viewport.DEFAULT_WINDOW_SIZE[0] * 4
        if monitor:
            geometry = monitor.get_geometry()
            max_width = min(geometry.width - 24, (geometry.height - 100) * map_w // map_h)
        self.toolbar.set_compact(min(width, max_width) < 560)
        self._sync_compact_bar()
        min_width = max(360, self.toolbar.widget.measure(Gtk.Orientation.HORIZONTAL, -1)[0])
        self.windowed_width = max(min_width, min(round(width), max_width))
        height = round(self.windowed_width * map_h / map_w)
        self.viewport.set_size_request(self.windowed_width, height)
        self.set_default_size(1, 1)

    def _on_close_request(self, _window) -> bool:
        if self._is_closing:
            return True
        if self.profiles.edit and self.profiles.dirty():
            self.request_cancel_profile(on_resolved=self.close)
            return True
        if not self.preferences.get_boolean("emulator-confirm-close"):
            self.request_shutdown()
            return True
        if self.close_dialog is not None:
            return True
        dialog = self.close_dialog = Adw.AlertDialog(
            heading=_("Close Emulator Window?"),
            body=_("Open Android apps in this instance will close."),
        )
        skip = Gtk.CheckButton(label=_("Do not ask again"))
        dialog.set_extra_child(skip)
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("close", _("Close"))
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.set_response_appearance("close", Adw.ResponseAppearance.DESTRUCTIVE)

        def respond(_dialog, response: str) -> None:
            self.close_dialog = None
            if response == "close":
                if skip.get_active():
                    self.preferences.set_boolean("emulator-confirm-close", False)
                self.request_shutdown()

        dialog.connect("response", respond)
        dialog.present(self)
        return True

    async def _shutdown(self) -> None:
        self._cancel_pending_resize()
        self.perf_hud.stop()
        if self.gamepad:
            self.gamepad.close()
        self._save_window_geometry()
        if self.preferences.get_boolean("emulator-remember-size"):
            self.preferences.set_int(
                "emulator-window-width", self.mini_width or self.windowed_width
            )
        if self.restarting:
            self.start_restart.cancel()
            await asyncio.gather(self.start_restart, return_exceptions=True)
        if self.resolution_refresh:
            self.resolution_refresh.cancel()
        if self.startup:
            self.startup.cancel()
            await asyncio.gather(self.startup, return_exceptions=True)
        self.transfer_coordinator.off("changed", self._sync_transfer_banner)
        self.transfer_coordinator.off("completed", self._on_transfer_completed)
        self.transfer_coordinator.off("failed", self._on_transfer_failed)
        if getattr(self, "_host_clipboard_handler", 0):
            display = self.get_display()
            if display is not None:
                try:
                    display.get_clipboard().disconnect(self._host_clipboard_handler)
                except Exception:
                    pass
            self._host_clipboard_handler = 0
        if hasattr(self, "menu_manager") and self.menu_manager is not None:
            self.menu_manager.cleanup()
        if hasattr(self, "style_manager") and self.style_manager is not None:
            self.style_manager.cleanup()
        self.on_clear_widgets(None)
        try:
            self.recorder.stop()
            await self.sync_bridge.stop()
            await self.tools.finish()
            await self.cleanup_scrcpy()
            await self.close_server()
        finally:
            try:
                await self.session.close()
            except Exception:
                logger.exception("Failed to close session on %s", self.session.socket)
            finally:
                self.bridge.release_lease_sync()
                self.viewport.detach()
                self.session.release_display()
                self.destroy()

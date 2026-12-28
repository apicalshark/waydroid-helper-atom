#!/usr/bin/env python3
"""Embedded-only mapping window base class (no standalone X11/Wayland overlay or cage)."""

from __future__ import annotations

import asyncio
import math
from gettext import gettext as _
from typing import TYPE_CHECKING, Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")

from gi.repository import Adw, Gdk, GLib, GObject, Gtk

from waydroid_aio.core.adb_client import AdbClient
from waydroid_aio.engine.config.models import RootConfig
from waydroid_aio.engine.core import (
    ControllerRuntimeContext,
    DefaultHandlerRuntimeConfig,
    Event,
    EventBus,
    EventType,
    KeyCombination,
    KeyRegistry,
    PointerInputOwnership,
    ScreenGeometry,
    Server,
)
from waydroid_aio.engine.core.constants import APP_TITLE
from waydroid_aio.engine.core.handler import (
    DefaultEventHandler,
    InputEventHandlerChain,
    KeyMappingEventHandler,
    KeyMappingManager,
)
from waydroid_aio.engine.core.utils import PointerIdManager
from waydroid_aio.engine.input_event_factory import (
    GdkKeySymbolResolver,
    GtkInputEventFactory,
)
from waydroid_aio.engine.mode_controller import ModeController
from waydroid_aio.engine.scrcpy_lifecycle import ScrcpyAdbTransport, ScrcpyLifecycle
from waydroid_aio.engine.ui.layout_file_actions import LayoutFileActions
from waydroid_aio.engine.ui.menus import ContextMenuManager
from waydroid_aio.engine.ui.styles import StyleManager
from waydroid_aio.engine.widget_layout_service import WidgetLayoutService
from waydroid_aio.engine.widget_mapping_registrar import WidgetMappingRegistrar
from waydroid_aio.engine.widget_settings_popover import WidgetSettingsPopoverPresenter
from waydroid_aio.engine.widget_transparency_controller import (
    WidgetTransparencyController,
)
from waydroid_aio.engine.widgets.factory import WidgetFactory
from waydroid_aio.engine.window_input_router import (
    WindowInputRouter,
    WindowInputRouterDependencies,
)
from waydroid_aio.engine.workspace_manager import WorkspaceManager

if TYPE_CHECKING:
    from waydroid_aio.engine.widgets.base import BaseWidget


class CircleOverlay(Gtk.DrawingArea):
    """Circular overlay for drawing skill release range indicators."""

    def __init__(self):
        super().__init__()
        self.circle_data: dict | None = None
        self.set_draw_func(self._draw_circle, None)

    def set_circle_data(self, data):
        self.circle_data = data
        self.queue_draw()

    def _draw_circle(self, widget, cr, width, height, user_data):
        if not self.circle_data:
            return

        radius_world = float(self.circle_data.get("circle_radius", 5.0) or 5.0)
        tilt_deg = float(self.circle_data.get("tilt_angle", 45.0) or 45.0)
        fov_deg = float(self.circle_data.get("camera_fov", 36.0) or 36.0)
        origin_x_ratio = float(self.circle_data.get("origin_x", 50.0) or 50.0) / 100.0
        origin_y_ratio = float(self.circle_data.get("origin_y", 50.0) or 50.0) / 100.0

        if width <= 0 or height <= 0 or radius_world <= 0:
            return

        origin_sx = origin_x_ratio * width
        origin_sy = origin_y_ratio * height
        if fov_deg <= 0 or fov_deg >= 180:
            fov_deg = 36.0
        focal = (height / 2.0) / math.tan(math.radians(fov_deg) / 2.0)
        tilt_rad = math.radians(tilt_deg)
        cam_dist = 13.66

        def world_to_screen(wx: float, wz: float) -> tuple[float, float] | None:
            depth = cam_dist + wz * math.cos(tilt_rad)
            if depth <= 1e-3:
                return None
            sx = origin_sx + wx * focal / depth
            sy = origin_sy - wz * math.sin(tilt_rad) * focal / depth
            return sx, sy

        points: list[tuple[float, float]] = []
        for i in range(241):
            t = 2.0 * math.pi * i / 240
            projected = world_to_screen(
                radius_world * math.cos(t),
                radius_world * math.sin(t),
            )
            if projected is not None:
                points.append(projected)

        if len(points) < 3:
            return

        cr.set_source_rgba(0.6, 0.6, 0.6, 0.8)
        cr.set_line_width(3)
        first_x, first_y = points[0]
        cr.move_to(first_x, first_y)
        for x, y in points[1:]:
            cr.line_to(x, y)
        cr.close_path()
        cr.stroke()

        center_sp = world_to_screen(0.0, 0.0)
        if center_sp is not None:
            cx, cy = center_sp
            cr.set_source_rgba(0.5, 0.5, 0.5, 0.9)
            cr.arc(cx, cy, 4, 0, 2 * math.pi)
            cr.fill()


class MappingWindowBase(Adw.ApplicationWindow):
    """Embedded-only mapping workspace, input router, and scrcpy control transport."""

    embedded = True
    EDIT_MODE = ModeController.EDIT_MODE
    MAPPING_MODE = ModeController.MAPPING_MODE

    current_mode = GObject.Property(
        type=str,
        default=EDIT_MODE,
        nick="Current Mode",
        blurb="The current operating mode (edit or mapping)",
    )

    def __init__(self, app, display_name: str | None = None, *, adb_serial: str | None = None):
        super().__init__(application=app)
        try:
            self._build_workspace(display_name, adb_serial=adb_serial)
        except Exception:
            self.destroy()
            raise

    def _build_workspace(self, display_name: str | None, *, adb_serial: str | None = None):
        self._is_closing = False

        if display_name and self.get_display().get_name() != display_name:
            display = Gdk.Display.open(display_name)
            if display:
                self.set_display(display)
            else:
                raise ValueError("Failed to open display")

        self.connect("close-request", self._on_close_request)
        self.set_title(APP_TITLE)

        overlay = Gtk.Overlay.new()
        self.swipe_placement = None
        self.canvas = overlay
        self.input_surface = overlay

        self.fixed = Gtk.Fixed.new()
        self.fixed.set_name("mapping-widget")
        self.build_canvas(overlay)

        self.event_bus = EventBus()
        self.screen_geometry = ScreenGeometry()
        self.pointer_id_manager = PointerIdManager()
        self.pointer_input_ownership = PointerInputOwnership()
        self.key_registry = KeyRegistry(GdkKeySymbolResolver())
        self.input_event_factory = GtkInputEventFactory(
            self.input_surface, self.key_registry, surface_to_widget=True
        )
        self.key_mapping_manager = KeyMappingManager(self.event_bus)
        self.config = RootConfig()
        default_handler_config = DefaultHandlerRuntimeConfig(
            keyboard_inject_mode=self.config.default_handler.keyboard_inject_mode,
            mouse_natural_scroll=self.config.default_handler.mouse_natural_scroll,
            mouse_hover=self.config.default_handler.mouse_hover,
        )
        self.server: Server | None = None
        self.runtime_context = ControllerRuntimeContext(
            event_bus=self.event_bus,
            screen_geometry=self.screen_geometry,
            pointer_id_manager=self.pointer_id_manager,
            key_registry=self.key_registry,
            input_event_factory=self.input_event_factory,
            key_mapping_service=self.key_mapping_manager,
            is_edit_mode=lambda: self.current_mode == self.EDIT_MODE,
            pointer_input_ownership=self.pointer_input_ownership,
            default_handler_config=default_handler_config,
            schedule_after_control_flush=self._schedule_after_control_flush,
        )

        self._setup_notification_overlay(overlay)

        self.widget_factory = WidgetFactory(self.runtime_context)
        self.style_manager = StyleManager(self.get_display())
        self.workspace_manager = WorkspaceManager(
            self, self.fixed, self.event_bus, click_to_bind=True
        )
        self.widget_transparency_controller = WidgetTransparencyController(
            self.workspace_manager.iter_widgets
        )
        self.layout_service = WidgetLayoutService(self.runtime_context)
        self.layout_file_actions = LayoutFileActions(self)
        self.menu_manager = ContextMenuManager(
            self,
            self.layout_service,
            self.layout_file_actions,
            self.canvas,
        )

        self.circle_overlay = CircleOverlay()
        self.circle_overlay.set_can_target(False)
        overlay.add_overlay(self.circle_overlay)

        self.settings_popover_presenter = WidgetSettingsPopoverPresenter(
            self,
            self.event_bus,
            self.canvas,
            self.input_surface,
        )
        self.event_bus.subscribe(
            EventType.SETTINGS_WIDGET,
            self._on_widget_settings_requested,
            subscriber=self,
        )
        self.event_bus.subscribe(
            EventType.WIDGET_SELECTION_OVERLAY,
            self._on_widget_selection_overlay,
            subscriber=self,
        )

        self.widget_mapping_registrar = WidgetMappingRegistrar(self.register_widget_key_mapping)
        self.event_handler_chain = InputEventHandlerChain()
        self.key_mapping_handler = self.create_key_mapping_handler()
        adb_transport = ScrcpyAdbTransport(AdbClient(serial=adb_serial))
        self.default_handler = DefaultEventHandler(
            self.runtime_context, read_input_windows=adb_transport.read_input_windows
        )
        self.event_handler_chain.add_handler(self.key_mapping_handler)
        self.event_handler_chain.add_handler(self.default_handler)

        self.server = Server(event_bus=self.event_bus)
        self.scrcpy_lifecycle = ScrcpyLifecycle(
            self.server,
            adb_transport,
            self.screen_geometry,
            autostart=False,
        )

        self.mode_controller = ModeController(
            window=self,
            event_bus=self.event_bus,
            iter_widgets=self.workspace_manager.iter_widgets,
            clear_selections=self.clear_all_selections,
            restore_widget_opacity=self.restore_all_widgets_opacity,
            notify=self.show_notification,
        )
        self.connect("notify::current-mode", self._on_mode_changed)

        self.setup_window()
        self.input_router = WindowInputRouter(
            WindowInputRouterDependencies(
                host=self.input_surface,
                get_current_mode=lambda: self.current_mode,
                switch_mode=self.switch_mode,
                toggle_widget_transparency=self.toggle_all_widgets_transparency,
                clear_selections=self.clear_all_selections,
                show_widget_creation_menu=self._show_widget_creation_menu,
                mode_controller=self.mode_controller,
                input_event_factory=self.input_event_factory,
                event_handler_chain=self.event_handler_chain,
                event_bus=self.event_bus,
                workspace_manager=self.workspace_manager,
                finish_wheel_zoom=self.default_handler.mouse_handler.finish_wheel_zoom,
                cancel_zoom=lambda: self.default_handler.mouse_handler.finish_zoom(cancel=True),
                delete_selected_widgets=self.delete_selected_widgets,
            )
        )
        self.input_router.install()

    def build_canvas(self, overlay: Gtk.Overlay) -> None:
        raise NotImplementedError

    def create_key_mapping_handler(self):
        return KeyMappingEventHandler(self.key_mapping_manager)

    def setup_window(self) -> None:
        raise NotImplementedError

    def _show_widget_creation_menu(self, x: float, y: float) -> None:
        self.menu_manager.show_widget_creation_menu(x, y, self.widget_factory)

    def _setup_notification_overlay(self, overlay: Gtk.Overlay) -> None:
        self._notification_fade_out_timer = 0
        self._notification_animation: Any = None
        self.notification_label = Gtk.Label.new("")
        self.notification_label.set_name("mode-notification-label")
        self.notification_label.set_wrap(True)
        self.notification_label.set_max_width_chars(54)
        self.notification_label.set_justify(Gtk.Justification.CENTER)

        self.notification_box = Gtk.Box()
        self.notification_box.set_name("mode-notification-box")
        self.notification_box.set_halign(Gtk.Align.CENTER)
        self.notification_box.set_valign(Gtk.Align.START)
        self.notification_box.set_margin_top(60)
        self.notification_box.append(self.notification_label)
        self.notification_box.set_opacity(0.0)
        self.notification_box.set_can_target(False)
        overlay.add_overlay(self.notification_box)

    def _on_widget_selection_overlay(self, event):
        overlay_data = event.data
        if overlay_data["action"] == "show":
            self.circle_overlay.set_circle_data(overlay_data)
        elif overlay_data["action"] == "hide":
            self.circle_overlay.set_circle_data(None)

    def _on_widget_settings_requested(self, event: "Event[bool]") -> None:
        self.settings_popover_presenter.show(event.source, event.data)

    def _on_close_request(self, window):
        self.request_shutdown()
        return True

    def request_shutdown(self):
        if not self._is_closing:
            self._is_closing = True
            asyncio.create_task(self._shutdown())

    async def _shutdown(self):
        try:
            self.on_clear_widgets(None)
            await self.cleanup_scrcpy()
            await self.close_server()
        finally:
            self.destroy()

    async def close_server(self) -> None:
        await self.scrcpy_lifecycle.close_server()

    async def cleanup_scrcpy(self) -> None:
        await self.scrcpy_lifecycle.cleanup()

    def _schedule_after_control_flush(self, callback) -> bool:
        if self.server is None:
            return False
        return self.server.schedule_after_flush(callback)

    def fixed_put(self, widget, x, y) -> None:
        self.fixed.put(widget, x, y)
        widget.x = x
        widget.y = y

    def fixed_move(self, widget, x, y) -> None:
        self.fixed.move(widget, x, y)
        widget.x = x
        widget.y = y

    def begin_swipe_placement(self, widget):
        from waydroid_aio.engine.ui.swipe_placement import SwipePlacement

        self.clear_all_selections()

        def completed(points, duration):
            width, height = self.screen_geometry.get_host_resolution()
            x, y = widget.set_recorded_path(points, duration, width, height)
            self.cancel_swipe_placement(completed=True)
            self.create_widget_at_position(widget, x, y)
            widget.set_selected(True)
            widget.capture_key_at_endpoint()

        self.swipe_placement = SwipePlacement(
            completed, widget.on_delete, getattr(widget, "ENDPOINTS_ONLY", False)
        )
        self.canvas.add_overlay(self.swipe_placement)
        self.swipe_placement.grab_focus()
        self.show_notification(widget.PLACEMENT_HINT, duration_ms=4000)

    def cancel_swipe_placement(self, completed=False):
        if self.swipe_placement is not None:
            if not completed:
                self.swipe_placement.cancelled()
            self.canvas.remove_overlay(self.swipe_placement)
            self.swipe_placement = None

    def clear_all_selections(self) -> None:
        self.cancel_swipe_placement()
        self.workspace_manager.clear_all_selections()

    def set_all_widgets_mapping_mode(self, mapping_mode: bool) -> None:
        for child in self.workspace_manager.iter_widgets():
            child.set_mapping_mode(mapping_mode)

    def toggle_all_widgets_transparency(self) -> bool:
        is_transparent = self.widget_transparency_controller.toggle()
        if is_transparent:
            self.show_notification(_("Widgets Transparent (F12: Toggle Widgets)"))
        else:
            self.show_notification(_("Widgets Normal (F12: Toggle Widgets)"))
        return is_transparent

    def restore_all_widgets_opacity(self) -> bool:
        return self.widget_transparency_controller.restore_normal()

    def _record_undo_checkpoint(self) -> None:
        profiles = getattr(self, "profiles", None)
        if profiles is not None and getattr(profiles, "edit", None) is not None:
            profiles.push_undo_snapshot()

    def begin_undo_transaction(self) -> None:
        profiles = getattr(self, "profiles", None)
        if profiles is not None and getattr(profiles, "edit", None) is not None:
            profiles.begin_transaction()

    def commit_undo_transaction(self) -> None:
        profiles = getattr(self, "profiles", None)
        if profiles is not None and getattr(profiles, "edit", None) is not None:
            if profiles.commit_transaction():
                refresh = getattr(self, "queue_editor_refresh", None)
                if callable(refresh):
                    refresh()

    def cancel_undo_transaction(self) -> None:
        profiles = getattr(self, "profiles", None)
        if profiles is not None and getattr(profiles, "edit", None) is not None:
            profiles.cancel_transaction()

    def create_widget_at_position(self, widget: "BaseWidget", x: float, y: float) -> None:
        self._record_undo_checkpoint()
        self.attach_widget_at_position(widget, x, y)
        self.show_notification(widget.PLACED_HINT or widget.WIDGET_DESCRIPTION, duration_ms=4000)

    def attach_widget_at_position(self, widget: "BaseWidget", x: float, y: float) -> None:
        """Attach and register a control for either manual placement or layout restoration."""
        if widget.text:
            for combo in widget.final_keys:
                if combo.matches_saved_label(widget.text):
                    widget.text = combo.display_text
                    break
        self.fixed_put(widget, x, y)
        self.widget_mapping_registrar.register_widget(widget)
        if self.current_mode == self.MAPPING_MODE:
            widget.set_mapping_mode(True)
        self.widget_transparency_controller.apply_to_widget(widget)

    def on_clear_widgets(self, button: Gtk.Button | None) -> None:
        widgets_to_delete = list(self.workspace_manager.iter_widgets())
        for widget in widgets_to_delete:
            self.workspace_manager.delete_specific_widget(widget)
        self.workspace_manager.clear_interaction_state()

    def delete_selected_widgets(self) -> None:
        from waydroid_aio.engine import widget_capabilities as capabilities

        if any(capabilities.is_selected(c) for c in self.workspace_manager.iter_widgets()):
            self._record_undo_checkpoint()
        self.workspace_manager.delete_selected_widgets()

    def show_notification(self, text: str, *, duration_ms: int = 1500) -> None:
        self.notification_label.set_label(text)

        if self._notification_fade_out_timer:
            GLib.source_remove(self._notification_fade_out_timer)
        if self._notification_animation is not None:
            self._notification_animation.reset()

        self.notification_box.set_opacity(0)
        animation_target = Adw.PropertyAnimationTarget.new(self.notification_box, "opacity")
        self._notification_animation = Adw.TimedAnimation.new(
            self.notification_box,
            0.0,
            1.0,
            300,
            animation_target,
        )
        self._notification_animation.set_easing(Adw.Easing.LINEAR)
        self._notification_animation.play()
        self._notification_fade_out_timer = GLib.timeout_add(
            duration_ms,
            self._fade_out_notification,
        )

    def dismiss_notification(self, text: str) -> None:
        if self._notification_fade_out_timer and self.notification_label.get_text() == text:
            GLib.source_remove(self._notification_fade_out_timer)
            self._fade_out_notification()

    def _fade_out_notification(self):
        opacity = self.notification_box.get_opacity()
        self._notification_animation.reset()
        animation_target = Adw.PropertyAnimationTarget.new(self.notification_box, "opacity")
        self._notification_animation = Adw.TimedAnimation.new(
            self.notification_box,
            opacity,
            0.0,
            500,
            animation_target,
        )
        self._notification_animation.set_easing(Adw.Easing.LINEAR)
        self._notification_animation.play()
        self._notification_fade_out_timer = 0
        return GLib.SOURCE_REMOVE

    def _on_mode_changed(self, widget, pspec) -> None:
        if self.current_mode != self.MAPPING_MODE:
            self.default_handler.mouse_handler.finish_zoom(cancel=True)
        self.mode_controller.apply_mode(self.current_mode)

    def switch_mode(self, new_mode: str) -> bool:
        if new_mode not in [self.EDIT_MODE, self.MAPPING_MODE]:
            return False
        if self.current_mode == new_mode:
            return True
        self.set_property("current-mode", new_mode)
        return True

    def register_widget_key_mapping(
        self,
        widget,
        key_combination: KeyCombination,
    ) -> bool:
        return self.key_mapping_manager.subscribe(widget, key_combination)

    def unregister_widget_key_mapping(self, widget) -> bool:
        return self.key_mapping_manager.unsubscribe(widget)

    def unregister_single_widget_key_mapping(
        self,
        widget,
        key_combination: KeyCombination,
    ) -> bool:
        return self.key_mapping_manager.unsubscribe_key(widget, key_combination)

    def get_widget_key_mapping(self, widget) -> list[KeyCombination]:
        return self.key_mapping_manager.get_subscriptions(widget)

    def print_key_mappings(self) -> None:
        self.key_mapping_manager.print_mappings()

    def clear_all_key_mappings(self):
        return self.key_mapping_manager.clear()

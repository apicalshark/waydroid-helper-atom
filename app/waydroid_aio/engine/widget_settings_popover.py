#!/usr/bin/env python3
"""Widget settings popover presentation."""

from __future__ import annotations

import asyncio
from gettext import gettext as _
from gettext import pgettext

from gi.repository import Adw, Gdk, GLib, Gtk

from waydroid_aio.engine.core.event_bus import Event, EventBus, EventType
from waydroid_aio.engine.widgets.components.gamepad_skill_casting import GamepadSkillCasting


class WidgetSettingsPopoverPresenter:
    """Builds and tears down widget settings popovers."""

    def __init__(self, window, event_bus: EventBus, canvas, input_surface) -> None:
        self.window = window
        self.canvas = canvas
        self.input_surface = input_surface
        self.event_bus = event_bus

    def show(self, widget, autohide: bool) -> None:
        popover = Gtk.Popover()
        popover.set_autohide(autohide)

        if not autohide:
            self._install_modal_mask(popover, widget)
        else:
            self._install_autohide_workaround(popover, widget)

        popover.set_parent(self.canvas)
        self._populate_content(popover, widget)
        self._point_to_settings_button(popover, widget)
        popover.popup()

    def _install_modal_mask(self, popover: Gtk.Popover, widget) -> None:
        overlay = self.canvas
        if not isinstance(overlay, Gtk.Overlay):
            return

        mask_layer = Gtk.Box()
        mask_layer.set_hexpand(True)
        mask_layer.set_vexpand(True)
        mask_layer.set_name("mask-layer")
        mask_layer.set_visible(False)
        mask_layer.set_cursor_from_name("default")
        mask_layer.set_can_target(True)
        mask_layer.set_focusable(True)

        click_controller = Gtk.GestureClick()
        click_controller.set_button(0)

        def on_mask_clicked(controller, n_press, x, y):
            self.event_bus.emit(
                Event(EventType.MASK_CLICKED, self.window, {"x": int(x), "y": int(y)})
            )
            controller.set_state(Gtk.EventSequenceState.CLAIMED)
            return True

        click_controller.connect("pressed", on_mask_clicked)
        click_controller.connect("released", lambda c, n, x, y: True)
        mask_layer.add_controller(click_controller)

        disabled_controllers = self._disable_window_controllers()
        overlay.add_overlay(mask_layer)
        mask_layer.set_visible(True)
        mask_layer.grab_focus()

        async def on_popover_closed_with_mask(p):
            self._restore_window_controllers(disabled_controllers)
            if mask_layer.get_parent():
                overlay.remove_overlay(mask_layer)

            widget.get_config_manager().clear_ui_references()
            p.unparent()

        popover.connect(
            "closed",
            lambda p: asyncio.create_task(on_popover_closed_with_mask(p)),
        )

    def _disable_window_controllers(self):
        disabled_controllers = []
        for controller in self.input_surface.observe_controllers():
            if isinstance(
                controller,
                (
                    Gtk.EventControllerKey,
                    Gtk.GestureClick,
                    Gtk.EventControllerMotion,
                    Gtk.EventControllerScroll,
                ),
            ):
                original_state = controller.get_propagation_phase()
                controller.set_propagation_phase(Gtk.PropagationPhase.NONE)
                disabled_controllers.append((controller, original_state))
        return disabled_controllers

    def _restore_window_controllers(self, disabled_controllers) -> None:
        for controller, original_state in disabled_controllers:
            controller.set_propagation_phase(original_state)

    def _install_autohide_workaround(self, popover: Gtk.Popover, widget) -> None:
        def workaround_popover_auto_hide(controller, n_press, x, y):
            if popover.get_visible() and popover.get_autohide():
                if x < 0 or y < 0 or x > popover.get_width() or y > popover.get_height():
                    popover.popdown()

        click_controller = Gtk.GestureClick()
        click_controller.connect("pressed", workaround_popover_auto_hide)
        popover.add_controller(click_controller)

        def on_popover_closed(p):
            widget.get_config_manager().clear_ui_references()
            p.unparent()
            self.window.queue_draw()

        popover.connect("closed", on_popover_closed)

    def _populate_content(self, popover: Gtk.Popover, widget) -> None:
        from waydroid_aio.engine.widgets.config import TextAreaConfig

        config_manager = widget.get_config_manager()
        has_textarea = any(isinstance(c, TextAreaConfig) for c in config_manager.configs.values())
        main_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        main_box.set_size_request(440 if has_textarea else 260, -1)
        popover.set_child(main_box)

        title_label = Gtk.Label()
        title_text = GLib.markup_escape_text(f"{widget.WIDGET_NAME} {_('Settings')}")
        title_label.set_markup(f"<b>{title_text}</b>")
        title_label.set_halign(Gtk.Align.CENTER)
        main_box.append(title_label)

        gamepad_cancel_apply = None
        if isinstance(widget, GamepadSkillCasting):
            group, gamepad_cancel_apply = self._gamepad_skill_settings(widget)
            main_box.append(group)

        if not config_manager.configs and gamepad_cancel_apply is None:
            main_box.append(Gtk.Label(label=_("This widget has no settings.")))
            return

        initial_snapshot = config_manager.snapshot_values()
        confirmed_state = {"confirmed": False}
        begin_tx = getattr(self.window, "begin_undo_transaction", None)
        if callable(begin_tx):
            begin_tx()

        if config_manager.configs:
            main_box.append(config_manager.create_ui_panel())

        btn_row = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=8,
            halign=Gtk.Align.END,
        )
        cancel_button = Gtk.Button(label=_("Cancel"))
        confirm_button = Gtk.Button(label=_("OK"))
        confirm_button.add_css_class("suggested-action")
        confirm_button.set_sensitive(not config_manager.has_validation_errors())

        def _on_validated(_mgr, _key, _valid):
            confirm_button.set_sensitive(not config_manager.has_validation_errors())

        val_handler = config_manager.connect("config-validated", _on_validated)

        def on_cancel_clicked(_btn):
            config_manager.restore_values(initial_snapshot)
            popover.popdown()

        def on_confirm_clicked(_btn):
            if config_manager.has_validation_errors():
                return
            confirmed_state["confirmed"] = True
            if callable(gamepad_cancel_apply):
                gamepad_cancel_apply()
            apply_cancel = getattr(widget, "apply_cancel_button_config", None)
            if callable(apply_cancel):
                apply_cancel()
            config_manager.emit("confirmed")
            commit_tx = getattr(self.window, "commit_undo_transaction", None)
            if callable(commit_tx):
                commit_tx()
            popover.popdown()

        def on_closed_rollback(_p):
            try:
                config_manager.disconnect(val_handler)
            except Exception:
                pass
            if not confirmed_state["confirmed"]:
                config_manager.restore_values(initial_snapshot)
                cancel_tx = getattr(self.window, "cancel_undo_transaction", None)
                if callable(cancel_tx):
                    cancel_tx()

        cancel_button.connect("clicked", on_cancel_clicked)
        confirm_button.connect("clicked", on_confirm_clicked)
        popover.connect("closed", on_closed_rollback)
        btn_row.append(cancel_button)
        btn_row.append(confirm_button)
        main_box.append(btn_row)

    def _gamepad_skill_settings(self, widget):
        from waydroid_aio.engine.emulator_preferences import add_switch_row
        from waydroid_aio.engine.widgets.components.cancel_casting import GamepadCancelCasting

        group = Adw.PreferencesGroup()

        # The cancel button is shared by the skills in this profile. Its
        # presence in the layout is deferred until the user confirms OK.
        def target():
            return next(
                (
                    w
                    for w in self.window.workspace_manager.iter_widgets()
                    if isinstance(w, GamepadCancelCasting)
                ),
                None,
            )

        toggle = add_switch_row(group, pgettext("Controller Widgets", "Enable Cancel Button"))
        initial_enabled = target() is not None
        toggle.set_active(initial_enabled)

        def apply_cancel() -> None:
            desired = toggle.get_active()
            current = target()
            if desired and current is None:
                button = self.window.widget_factory.create_widget("gamepadcancelcasting")
                if button is not None:
                    width, height = widget.screen_geometry.get_host_resolution()
                    self.window.create_widget_at_position(
                        button,
                        max(0, min(width - button.width, 0.8 * width - button.width / 2)),
                        max(0, min(height - button.height, (height - button.height) / 2)),
                    )
            elif not desired and current is not None:
                self.window.workspace_manager.delete_specific_widget(current)

        return group, apply_cancel

    def _point_to_settings_button(self, popover: Gtk.Popover, widget) -> None:
        settings_button_rect = Gdk.Rectangle()
        bounds = widget.get_settings_button_bounds()
        settings_button_rect.x = bounds[0] + widget.x
        settings_button_rect.y = bounds[1] + widget.y
        settings_button_rect.width = bounds[2]
        settings_button_rect.height = bounds[3]
        popover.set_pointing_to(settings_button_rect)
        popover.set_position(Gtk.PositionType.BOTTOM)

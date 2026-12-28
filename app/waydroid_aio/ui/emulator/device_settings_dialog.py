"""Unified Pure-Libadwaita Instance Settings dialog for both Manager (pre-boot) and Emulator."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from gettext import gettext as _
from pathlib import Path
from typing import Any

from gi.repository import Adw, GLib, Gtk

from waydroid_aio.core.device_profiles import (
    DeviceProfile,
    apply_device_profile_to_cfg,
    load_device_profiles,
    regenerate_device_identity_in_cfg,
)
from waydroid_aio.core.display_presets import (
    DISPLAY_DPI_BOUNDS,
    DISPLAY_HEIGHT_BOUNDS,
    DISPLAY_PRESETS,
    DISPLAY_WIDTH_BOUNDS,
    match_display_preset,
)
from waydroid_aio.core.eco_mode import apply_fps_limit
from waydroid_aio.core.log import logger
from waydroid_aio.engine.emulator_display import DisplayMode
from waydroid_aio.engine.emulator_preferences import add_switch
from waydroid_aio.ui.a11y import set_accessible_label
from waydroid_aio.ui.dialogs import escape_markup, present_toast

_LIMIT_DEBOUNCE_MS = 300


class _InstanceDisplayPage(Adw.Bin):
    """Single InstanceStore-backed Display settings page for pre-boot, creation, and live flows."""

    def __init__(
        self,
        *,
        instance_cfg,
        store,
        preferences=None,
        restart: Callable[[], None] | None = None,
        is_running: bool = False,
        on_mode_saved: Callable[[DisplayMode], None] | None = None,
        on_instance_updated: Callable[[object], None] | None = None,
        register_flush: Callable[[Callable[[], None]], None] | None = None,
        on_error: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__()
        self._instance_cfg = instance_cfg
        self._store = store
        self._restart = restart
        self._is_running = is_running
        self._on_mode_saved = on_mode_saved
        self._on_instance_updated = on_instance_updated
        self._on_error = on_error
        self._updating = False
        self._dirty = False
        self._debounce_id = 0
        self._active_mode: DisplayMode | None = None
        self._connected = is_running
        self._saved_mode = DisplayMode(
            int(instance_cfg.width), int(instance_cfg.height), int(instance_cfg.dpi)
        )

        self.banner = Adw.Banner(
            title=_("Restart this Android Instance to apply the new resolution and DPI."),
            button_label=_("Restart Now") if (is_running and callable(restart)) else "",
            revealed=False,
        )
        if is_running and callable(restart):
            self.banner.connect("button-clicked", lambda *_: restart())

        page = Adw.PreferencesPage()
        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(self.banner)
        toolbar.set_content(page)
        self.set_child(toolbar)

        group = Adw.PreferencesGroup(
            title=escape_markup(_("Display & Resolution")),
            description=_(
                "Configure screen resolution and density stored for this Android Instance."
            ),
        )

        self.name_row = Adw.EntryRow(title=_("Display Name"))
        self.name_row.set_text(instance_cfg.name)
        group.add(self.name_row)

        preset_labels = [_("Custom"), *(label for label, _, _, _ in DISPLAY_PRESETS)]
        self.preset_row = Adw.ComboRow(
            title=_("Display Preset"),
            model=Gtk.StringList.new(preset_labels),
        )
        matched = match_display_preset(instance_cfg.width, instance_cfg.height, instance_cfg.dpi)
        self.preset_row.set_selected((matched + 1) if matched is not None else 0)
        group.add(self.preset_row)

        self.width_row = Adw.SpinRow.new_with_range(
            DISPLAY_WIDTH_BOUNDS[0], DISPLAY_WIDTH_BOUNDS[1], 10
        )
        self.width_row.set_title(_("Width (px)"))
        self.width_row.set_value(int(instance_cfg.width))
        group.add(self.width_row)

        self.height_row = Adw.SpinRow.new_with_range(
            DISPLAY_HEIGHT_BOUNDS[0], DISPLAY_HEIGHT_BOUNDS[1], 10
        )
        self.height_row.set_title(_("Height (px)"))
        self.height_row.set_value(int(instance_cfg.height))
        group.add(self.height_row)

        self.dpi_row = Adw.SpinRow.new_with_range(DISPLAY_DPI_BOUNDS[0], DISPLAY_DPI_BOUNDS[1], 20)
        self.dpi_row.set_title(_("Screen Density (DPI)"))
        self.dpi_row.set_value(int(instance_cfg.dpi))
        group.add(self.dpi_row)
        page.add(group)

        if preferences is not None:
            window_group = Adw.PreferencesGroup(title=_("Window Management"))
            add_switch(window_group, _("Fix window size"), preferences, "emulator-lock-size")
            add_switch(
                window_group,
                _("Remember window size"),
                preferences,
                "emulator-remember-size",
            )
            page.add(window_group)

        self.preset_row.connect("notify::selected", self._on_preset_changed)
        self.name_row.connect("apply", lambda *_: self.flush())
        self.name_row.connect("notify::text", self._schedule_save)
        self.width_row.connect("notify::value", self._on_dimension_changed)
        self.height_row.connect("notify::value", self._on_dimension_changed)
        self.dpi_row.connect("notify::value", self._on_dimension_changed)
        if callable(register_flush):
            register_flush(self.flush)

    def set_runtime_mode(self, mode: DisplayMode | None, connected: bool) -> None:
        self._active_mode = mode
        self._connected = connected
        self._update_banner()

    def _update_banner(self) -> None:
        needs_restart = (
            self._connected
            and self._active_mode is not None
            and self._saved_mode != self._active_mode
        )
        self.banner.set_revealed(needs_restart)

    def _on_preset_changed(self, row: Adw.ComboRow, _pspec) -> None:
        if self._updating:
            return
        idx = int(row.get_selected())
        if idx > 0 and idx - 1 < len(DISPLAY_PRESETS):
            _lbl, pw, ph, pdpi = DISPLAY_PRESETS[idx - 1]
            self._updating = True
            try:
                self.width_row.set_value(pw)
                self.height_row.set_value(ph)
                self.dpi_row.set_value(pdpi)
            finally:
                self._updating = False
            self._schedule_save()

    def _on_dimension_changed(self, *_args) -> None:
        if self._updating:
            return
        w = int(self.width_row.get_value())
        h = int(self.height_row.get_value())
        d = int(self.dpi_row.get_value())
        matched = match_display_preset(w, h, d)
        self._updating = True
        try:
            self.preset_row.set_selected((matched + 1) if matched is not None else 0)
        finally:
            self._updating = False
        self._schedule_save()

    def _schedule_save(self, *_args) -> None:
        if self._updating:
            return
        self._dirty = True
        if self._debounce_id:
            GLib.source_remove(self._debounce_id)
        self._debounce_id = GLib.timeout_add(_LIMIT_DEBOUNCE_MS, self._on_debounce_timeout)

    def _on_debounce_timeout(self) -> bool:
        self._debounce_id = 0
        self.flush()
        return bool(GLib.SOURCE_REMOVE)

    def flush(self) -> None:
        if self._debounce_id:
            GLib.source_remove(self._debounce_id)
            self._debounce_id = 0
        if not self._dirty:
            return
        self._dirty = False
        w = int(self.width_row.get_value())
        h = int(self.height_row.get_value())
        d = int(self.dpi_row.get_value())
        name = self.name_row.get_text().strip() or self._instance_cfg.name
        try:
            updated = self._store.update_instance(
                self._instance_cfg.id,
                name=name,
                width=w,
                height=h,
                dpi=d,
            )
            self._saved_mode = DisplayMode(w, h, d)
            if callable(self._on_mode_saved):
                self._on_mode_saved(self._saved_mode)
            if callable(self._on_instance_updated):
                self._on_instance_updated(updated)
            self._update_banner()
        except Exception as exc:
            logger.warning("Could not save display settings: %s", exc)
            if callable(self._on_error):
                self._on_error(_("Could not save display settings: {err}").format(err=exc))


def performance_page(
    settings,
    *,
    instance_cfg=None,
    store=None,
    bridge=None,
    is_running: bool = True,
    get_serial: Callable[[], str | None] | None = None,
    is_eco_active: bool | Callable[[], bool] = False,
    on_clipboard_sync_changed=None,
    on_instance_updated: Callable[[object], None] | None = None,
    register_flush: Callable[[Callable[[], None]], None] | None = None,
) -> Gtk.Widget:
    banner = Adw.Banner(
        title=_(
            "Close and reopen the Emulator Window to apply graphics backend or frame pacing changes."
        ),
        revealed=False,
    )
    status_banner = Adw.Banner(revealed=False)
    page = Adw.PreferencesPage()
    toolbar = Adw.ToolbarView()
    toolbar.add_top_bar(banner)
    toolbar.add_top_bar(status_banner)
    toolbar.set_content(page)

    active_renderer = (
        (os.environ.get("WAYDROID_AIO_ACTIVE_RENDERER") or os.environ.get("GSK_RENDERER") or "auto")
        .strip()
        .lower()
    )
    active_present = (
        (
            os.environ.get("WAYDROID_AIO_ACTIVE_PRESENT_MODE")
            or os.environ.get("MESA_VK_WSI_PRESENT_MODE")
            or "auto"
        )
        .strip()
        .lower()
    )

    def _update_restart_banner() -> None:
        if not is_running or settings is None:
            banner.set_revealed(False)
            return
        pending_renderer = (
            (settings.get_string("emulator-window-renderer") or "auto").strip().lower()
        )
        pending_present = (settings.get_string("emulator-present-mode") or "auto").strip().lower()
        banner.set_revealed(
            pending_renderer != active_renderer or pending_present != active_present
        )

    if settings is not None:
        group = Adw.PreferencesGroup(
            title=escape_markup(_("Graphics & Smoothness")),
            description=_(
                "Adjust how Android frames are drawn in the Emulator Window. "
                "Direct Video Offload applies immediately; backend and frame pacing changes "
                "apply the next time you open the Emulator Window."
            ),
        )
        page.add(group)

        renderer_values = ("auto", "gl", "vulkan")
        renderer_row = Adw.ComboRow(
            title=_("Graphics Backend"),
            subtitle=_("Choose OpenGL or Vulkan rendering for the Emulator Window."),
            model=Gtk.StringList.new([_("Automatic"), "OpenGL", "Vulkan"]),
        )
        current_renderer = settings.get_string("emulator-window-renderer")
        renderer_row.set_selected(
            renderer_values.index(current_renderer) if current_renderer in renderer_values else 0
        )

        def _on_renderer_selected(combo, _pspec) -> None:
            settings.set_string("emulator-window-renderer", renderer_values[combo.get_selected()])
            _update_restart_banner()

        renderer_row.connect("notify::selected", _on_renderer_selected)
        group.add(renderer_row)

        present_values = ("auto", "mailbox", "fifo", "immediate")
        present_row = Adw.ComboRow(
            title=_("Frame Pacing (VSync)"),
            subtitle=_(
                "Controls frame synchronization. Low-Latency reduces stutter without screen tearing."
            ),
            model=Gtk.StringList.new(
                [
                    _("Automatic"),
                    _("Low-Latency, Tear-Free"),
                    _("Standard VSync"),
                    _("Uncapped (No VSync)"),
                ]
            ),
        )
        current_present = settings.get_string("emulator-present-mode")
        present_row.set_selected(
            present_values.index(current_present) if current_present in present_values else 0
        )

        def _on_present_selected(combo, _pspec) -> None:
            settings.set_string("emulator-present-mode", present_values[combo.get_selected()])
            _update_restart_banner()

        present_row.connect("notify::selected", _on_present_selected)
        group.add(present_row)

        offload_row = Adw.SwitchRow(
            title=_("Direct Video Offload"),
            subtitle=_(
                "Send Android frames directly to the display compositor for lower latency. "
                "Turn off if overlays cause stutter."
            ),
            active=settings.get_boolean("emulator-graphics-offload"),
        )
        offload_row.connect(
            "notify::active",
            lambda sw, _: settings.set_boolean("emulator-graphics-offload", sw.get_active()),
        )
        group.add(offload_row)

    if instance_cfg is not None and store is not None:
        limits_group = Adw.PreferencesGroup(
            title=escape_markup(_("CPU, Memory, FPS & Clipboard")),
            description=(
                _(
                    "Limit how much CPU, memory, and frame rate this Android Instance can use (0 = unlimited)."
                )
                if is_running
                else _(
                    "Limits are saved now and applied automatically the next time this Android Instance starts."
                )
            ),
        )
        max_cpus = max(1, os.cpu_count() or 8)
        cpu_row = Adw.SpinRow.new_with_range(0, max_cpus, 1)
        cpu_row.set_title(_("CPU Cores Limit"))
        cpu_row.set_subtitle(_("0 = unlimited host CPU cores"))
        cpu_row.set_value(int(instance_cfg.cpu_cores or 0))

        ram_row = Adw.SpinRow.new_with_range(0, 65536, 512)
        ram_row.set_title(_("Memory Limit (MB)"))
        ram_row.set_subtitle(_("0 = unlimited host memory"))
        ram_row.set_value(int(instance_cfg.ram_limit_mb or 0))

        fps_row = Adw.SpinRow.new_with_range(0, 240, 15)
        fps_row.set_title(_("FPS Cap"))
        fps_row.set_subtitle(_("0 = uncapped (uses Android display refresh-rate settings)"))
        fps_row.set_value(int(instance_cfg.fps_limit or 0))

        eco_fps_row = Adw.SpinRow.new_with_range(0, 60, 5)
        eco_fps_row.set_title(_("Eco Mode FPS Cap"))
        eco_fps_row.set_subtitle(_("Target frame rate when Eco Mode is active (0 = keep default)"))
        eco_fps_row.set_value(int(getattr(instance_cfg, "eco_fps_limit", 15)))

        eco_cpu_row = Adw.SpinRow.new_with_range(5, 100, 5)
        eco_cpu_row.set_title(_("Eco Mode CPU Quota (%)"))
        eco_cpu_row.set_subtitle(_("Maximum CPU share allowed while Eco Mode is active"))
        eco_cpu_row.set_value(int(getattr(instance_cfg, "eco_cpu_quota", 25)))

        state: dict[str, object] = {
            "timer_id": 0,
            "last_limits": (
                int(instance_cfg.cpu_cores or 0) or None,
                int(instance_cfg.ram_limit_mb or 0) or None,
            ),
            "last_fps": int(instance_cfg.fps_limit or 0) or None,
            "last_eco_fps": int(getattr(instance_cfg, "eco_fps_limit", 15)),
            "last_eco_cpu": int(getattr(instance_cfg, "eco_cpu_quota", 25)),
            "limits_task": None,
            "fps_task": None,
            "dirty": False,
        }

        async def _apply_bridge_limits(
            cpu_val: int | None,
            ram_val: int | None,
            eco_cpu_val: int,
        ) -> None:
            try:
                import inspect

                eco = bool(is_eco_active()) if callable(is_eco_active) else bool(is_eco_active)
                sig = inspect.signature(bridge.apply_limits)
                extra_kwargs: dict[str, object] = {}
                if "eco_cpu_quota" in sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                ):
                    extra_kwargs["eco_cpu_quota"] = eco_cpu_val if eco else None
                await bridge.apply_limits(
                    instance_cfg.slot,
                    cpu_cores=cpu_val,
                    ram_mb=ram_val,
                    eco=eco,
                    **extra_kwargs,
                )
                status_banner.set_revealed(False)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Could not apply CPU/RAM limits: %s", exc)
                status_banner.set_title(
                    _("Could not apply CPU/memory limits: {err}").format(err=exc)
                )
                status_banner.set_revealed(True)

        async def _apply_fps(fps_val: int | None) -> None:
            serial = get_serial() if callable(get_serial) else None
            ok, msg = await apply_fps_limit(serial, fps_val)
            if not ok:
                status_banner.set_title(msg)
                status_banner.set_revealed(True)
            else:
                status_banner.set_revealed(False)

        def _flush_limits() -> None:
            raw_timer = state["timer_id"]
            timer_id = raw_timer if isinstance(raw_timer, int) else 0
            if timer_id:
                GLib.source_remove(timer_id)
                state["timer_id"] = 0
            if not state["dirty"]:
                return
            state["dirty"] = False
            cpu_val = int(cpu_row.get_value()) or None
            ram_val = int(ram_row.get_value()) or None
            fps_val = int(fps_row.get_value()) or None
            eco_fps_val = int(eco_fps_row.get_value())
            eco_cpu_val = int(eco_cpu_row.get_value())
            updated = store.update_instance(
                instance_cfg.id,
                cpu_cores=cpu_val,
                ram_limit_mb=ram_val,
                fps_limit=fps_val,
                eco_fps_limit=eco_fps_val,
                eco_cpu_quota=eco_cpu_val,
            )
            if callable(on_instance_updated):
                on_instance_updated(updated)

            eco = bool(is_eco_active()) if callable(is_eco_active) else bool(is_eco_active)
            limits_changed = (cpu_val, ram_val) != state["last_limits"] or (
                eco and eco_cpu_val != state["last_eco_cpu"]
            )
            fps_changed = (
                eco_fps_val != state["last_eco_fps"] if eco else fps_val != state["last_fps"]
            )
            state["last_limits"] = (cpu_val, ram_val)
            state["last_fps"] = fps_val
            state["last_eco_fps"] = eco_fps_val
            state["last_eco_cpu"] = eco_cpu_val

            if is_running and bridge is not None and limits_changed:
                prev_task = state["limits_task"]
                if isinstance(prev_task, asyncio.Task) and not prev_task.done():
                    prev_task.cancel()
                state["limits_task"] = asyncio.create_task(
                    _apply_bridge_limits(cpu_val, ram_val, eco_cpu_val)
                )

            if is_running and fps_changed and callable(get_serial):
                prev_fps = state["fps_task"]
                if isinstance(prev_fps, asyncio.Task) and not prev_fps.done():
                    prev_fps.cancel()
                effective_fps = (eco_fps_val or None) if eco else fps_val
                state["fps_task"] = asyncio.create_task(_apply_fps(effective_fps))

        def _on_limits_timeout() -> bool:
            _flush_limits()
            return bool(GLib.SOURCE_REMOVE)

        def _schedule_limits(*_args) -> None:
            state["dirty"] = True
            raw_timer = state["timer_id"]
            timer_id = raw_timer if isinstance(raw_timer, int) else 0
            if timer_id:
                GLib.source_remove(timer_id)
            state["timer_id"] = GLib.timeout_add(
                _LIMIT_DEBOUNCE_MS,
                _on_limits_timeout,
            )

        if callable(register_flush):
            register_flush(_flush_limits)

        cpu_row.connect("notify::value", _schedule_limits)
        ram_row.connect("notify::value", _schedule_limits)
        fps_row.connect("notify::value", _schedule_limits)
        eco_fps_row.connect("notify::value", _schedule_limits)
        eco_cpu_row.connect("notify::value", _schedule_limits)
        limits_group.add(cpu_row)
        limits_group.add(ram_row)
        limits_group.add(fps_row)
        limits_group.add(eco_fps_row)
        limits_group.add(eco_cpu_row)

        clip_row = Adw.SwitchRow(
            title=_("Clipboard Sync"),
            subtitle=_("Automatically share copied text between Linux and this Android Instance."),
            active=bool(instance_cfg.clipboard_sync),
        )

        def _on_clip_toggled(sw, _pspec) -> None:
            enabled = sw.get_active()
            updated = store.update_instance(instance_cfg.id, clipboard_sync=enabled)
            if callable(on_instance_updated):
                on_instance_updated(updated)
            if callable(on_clipboard_sync_changed):
                on_clipboard_sync_changed(enabled)

        clip_row.connect("notify::active", _on_clip_toggled)
        limits_group.add(clip_row)
        page.add(limits_group)

    _update_restart_banner()
    return toolbar


def device_profile_page(
    *,
    parent: Gtk.Window | None = None,
    instance_cfg=None,
    store=None,
    restart=None,
    is_running: bool = True,
    on_instance_updated: Callable[[object], None] | None = None,
) -> Gtk.Widget:
    profile_saved_msg = (
        _("Restart this Android Instance to apply the new device profile.")
        if is_running
        else _("Device profile saved — it will apply the next time this instance starts.")
    )
    identity_regen_msg = (
        _("Device identity regenerated — restart this Android Instance to apply.")
        if is_running
        else _("Device identity regenerated — it will apply the next time this instance starts.")
    )
    banner = Adw.Banner(
        title=profile_saved_msg,
        button_label=_("Restart Now") if (is_running and callable(restart)) else "",
        revealed=False,
    )
    if is_running and callable(restart):
        banner.connect("button-clicked", lambda *_: restart())
    error_banner = Adw.Banner(revealed=False)
    page = Adw.PreferencesPage()
    toolbar = Adw.ToolbarView()
    toolbar.add_top_bar(banner)
    toolbar.add_top_bar(error_banner)
    toolbar.set_content(page)

    profiles: list[DeviceProfile] = load_device_profiles()
    group = Adw.PreferencesGroup(
        title=escape_markup(_("Device Profile & Identity")),
        description=_(
            "Choose a phone or tablet identity for app compatibility. Changes are saved to this "
            "Android Instance's configuration."
        ),
    )
    names = [p.name for p in profiles] or ["Waydroid"]
    profile_row = Adw.ComboRow(
        title=_("Device Preset"),
        model=Gtk.StringList.new(names),
    )
    current_name = instance_cfg.device_profile if instance_cfg is not None else "Waydroid"
    if current_name in names:
        profile_row.set_selected(names.index(current_name))
    group.add(profile_row)

    brand_row = Adw.EntryRow(title=_("Custom Brand (Optional)"))
    model_row = Adw.EntryRow(title=_("Custom Model (Optional)"))
    if instance_cfg is not None:
        brand_row.set_text(instance_cfg.custom_brand or "")
        model_row.set_text(instance_cfg.custom_model or "")
    group.add(brand_row)
    group.add(model_row)

    apply_row = Adw.ActionRow(
        title=_("Apply Device Profile"),
        subtitle=_("Saves device identity properties for this Android Instance."),
    )
    apply_btn = Gtk.Button(label=_("Apply"), valign=Gtk.Align.CENTER)
    apply_btn.add_css_class("suggested-action")

    def _on_apply(_btn) -> None:
        idx = profile_row.get_selected()
        selected = (
            profiles[idx]
            if 0 <= idx < len(profiles)
            else DeviceProfile(name="Waydroid", properties={})
        )
        custom_brand = brand_row.get_text().strip()
        custom_model = model_row.get_text().strip()
        if instance_cfg is not None and store is not None:
            cfg_path: Path = instance_cfg.instance_dir(store.aio_home) / "waydroid.cfg"
            try:
                apply_device_profile_to_cfg(
                    cfg_path,
                    selected.properties,
                    brand_override=custom_brand,
                    model_override=custom_model,
                )
                updated = store.update_instance(
                    instance_cfg.id,
                    device_profile=selected.name,
                    custom_brand=custom_brand,
                    custom_model=custom_model,
                )
                if callable(on_instance_updated):
                    on_instance_updated(updated)
            except (OSError, ValueError) as exc:
                logger.warning("Failed to save device profile to %s: %s", cfg_path, exc)
                error_banner.set_title(_("Could not save device profile: {err}").format(err=exc))
                error_banner.set_revealed(True)
                return
        error_banner.set_revealed(False)
        banner.set_title(profile_saved_msg)
        banner.set_revealed(True)

    apply_btn.connect("clicked", _on_apply)
    apply_row.add_suffix(apply_btn)
    apply_row.set_activatable_widget(apply_btn)
    group.add(apply_row)

    regen_row = Adw.ActionRow(
        title=_("Regenerate Identity"),
        subtitle=_("Generate a new Android serial number and device ID for this Android Instance."),
    )
    regen_btn = Gtk.Button(label=_("Regenerate Identity"), valign=Gtk.Align.CENTER)

    def _do_regenerate() -> None:
        if instance_cfg is None or store is None:
            return
        cfg_path: Path = instance_cfg.instance_dir(store.aio_home) / "waydroid.cfg"
        try:
            regenerate_device_identity_in_cfg(cfg_path)
        except (OSError, ValueError) as exc:
            logger.warning("Failed to regenerate device identity for %s: %s", cfg_path, exc)
            error_banner.set_title(_("Could not regenerate identity: {err}").format(err=exc))
            error_banner.set_revealed(True)
            return
        error_banner.set_revealed(False)
        banner.set_title(identity_regen_msg)
        banner.set_revealed(True)

    def _on_regenerate(_btn) -> None:
        if instance_cfg is None or store is None:
            return
        alert = Adw.AlertDialog(
            heading=_("Regenerate Device Identity?"),
            body=_(
                "This generates a new Android serial number and device ID for this Android Instance. "
                "Apps tied to the current device identity may require signing in again."
            ),
        )
        alert.add_response("cancel", _("Cancel"))
        alert.add_response("regenerate", _("Regenerate Identity"))
        alert.set_response_appearance("regenerate", Adw.ResponseAppearance.DESTRUCTIVE)
        alert.set_default_response("cancel")
        alert.set_close_response("cancel")
        alert.connect("response", lambda _d, r: _do_regenerate() if r == "regenerate" else None)
        alert.present(parent or toolbar.get_root())

    regen_btn.connect("clicked", _on_regenerate)
    regen_row.add_suffix(regen_btn)
    regen_row.set_activatable_widget(regen_btn)
    group.add(regen_row)
    page.add(group)
    return toolbar


def storage_captures_page(
    parent: Gtk.Window,
    *,
    instance_cfg=None,
    store=None,
    is_running: bool = False,
    on_instance_updated: Callable[[object], None] | None = None,
    register_flush: Callable[[Callable[[], None]], None] | None = None,
    on_error: Callable[[str], None] | None = None,
) -> Gtk.Widget:
    page = Adw.PreferencesPage()
    group = Adw.PreferencesGroup(
        title=escape_markup(_("Capture Folder & Images")),
        description=_(
            "Choose where screenshots and recordings are saved and optional custom images."
        ),
    )
    if instance_cfg is None or store is None:
        page.add(group)
        return page

    storage_state: dict[str, Any] = {"timer_id": 0, "dirty": False, "updating": False}

    capture_row = Adw.EntryRow(title=_("Capture Folder (blank = default Shared/Captures)"))
    capture_row.set_text(instance_cfg.capture_dir or "")
    browse_cap = Gtk.Button(
        icon_name="folder-open-symbolic",
        tooltip_text=_("Browse Capture Folder"),
        valign=Gtk.Align.CENTER,
    )
    set_accessible_label(browse_cap, _("Browse Capture Folder"))
    browse_cap.add_css_class("flat")

    img_row = Adw.EntryRow(title=_("Custom Base Images Folder (blank = Base Image Pool)"))
    img_row.set_text(instance_cfg.images_path or "")

    def _flush_storage() -> None:
        timer_id = int(storage_state["timer_id"])
        if timer_id:
            GLib.source_remove(timer_id)
            storage_state["timer_id"] = 0
        if not storage_state["dirty"]:
            return
        storage_state["dirty"] = False
        try:
            updated = store.update_instance(
                instance_cfg.id,
                capture_dir=capture_row.get_text().strip(),
                images_path=img_row.get_text().strip() or None,
            )
            if callable(on_instance_updated):
                on_instance_updated(updated)
        except Exception as exc:
            logger.warning("Could not save storage settings: %s", exc)
            if callable(on_error):
                on_error(_("Could not save storage settings: {err}").format(err=exc))

    def _on_storage_timeout() -> bool:
        storage_state["timer_id"] = 0
        _flush_storage()
        return bool(GLib.SOURCE_REMOVE)

    def _schedule_storage(*_args) -> None:
        if storage_state["updating"]:
            return
        storage_state["dirty"] = True
        timer_id = int(storage_state["timer_id"])
        if timer_id:
            GLib.source_remove(timer_id)
        storage_state["timer_id"] = GLib.timeout_add(_LIMIT_DEBOUNCE_MS, _on_storage_timeout)

    if callable(register_flush):
        register_flush(_flush_storage)

    def _pick_folder(title: str, entry: Adw.EntryRow) -> None:
        fdlg = Gtk.FileDialog(title=title)

        def _on_picked(d: Gtk.FileDialog, res) -> None:
            try:
                gf = d.select_folder_finish(res)
                if gf and gf.get_path():
                    storage_state["updating"] = True
                    try:
                        entry.set_text(gf.get_path())
                    finally:
                        storage_state["updating"] = False
                    storage_state["dirty"] = True
                    _flush_storage()
            except GLib.Error:
                return

        fdlg.select_folder(parent, None, _on_picked)

    browse_cap.connect("clicked", lambda *_: _pick_folder(_("Select Capture Folder"), capture_row))
    capture_row.add_suffix(browse_cap)
    capture_row.connect("notify::text", _schedule_storage)
    group.add(capture_row)

    browse_img = Gtk.Button(
        icon_name="folder-open-symbolic",
        tooltip_text=_("Browse Base Images Folder"),
        valign=Gtk.Align.CENTER,
    )
    set_accessible_label(browse_img, _("Browse Base Images Folder"))
    browse_img.add_css_class("flat")
    browse_img.connect("clicked", lambda *_: _pick_folder(_("Select Base Images Folder"), img_row))
    img_row.add_suffix(browse_img)
    img_row.connect("notify::text", _schedule_storage)
    group.add(img_row)
    page.add(group)

    # Instance disk usage & confirmed atomic reset
    maint_group = Adw.PreferencesGroup(title=escape_markup(_("Instance Storage & Maintenance")))
    usage_row = Adw.ActionRow(
        title=_("Disk Usage"),
        subtitle=_("Calculating…"),
        use_markup=False,
    )
    maint_group.add(usage_row)

    async def _load_disk_usage() -> None:
        try:
            used = await store.get_instance_disk_usage_async(instance_cfg.id)
            if used >= 1024**3:
                lbl = f"{used / (1024**3):.2f} GB"
            elif used >= 1024**2:
                lbl = f"{used / (1024**2):.1f} MB"
            else:
                lbl = f"{max(1, used // 1024)} KB"
            usage_row.set_subtitle(lbl)
        except Exception:
            usage_row.set_subtitle(_("Unavailable"))

    try:
        asyncio.create_task(_load_disk_usage())
    except RuntimeError:
        pass

    reset_row = Adw.ActionRow(
        title=_("Reset Android User Data"),
        subtitle=_(
            "Wipes installed apps and Android user data while keeping this instance's "
            "configuration and Input Profiles."
        ),
    )
    reset_btn = Gtk.Button(
        label=_("Reset Data…"),
        valign=Gtk.Align.CENTER,
        sensitive=not is_running,
    )
    reset_btn.add_css_class("destructive-action")
    if is_running:
        reset_btn.set_tooltip_text(_("Stop this Android Instance before resetting its data."))

    def _on_reset_clicked(_btn: Gtk.Button) -> None:
        alert = Adw.AlertDialog(
            heading=_("Reset Data for {name}?").format(name=instance_cfg.name),
            body=_(
                "This permanently wipes Android apps and user data for '{name}'. "
                "Configuration and Input Profiles are preserved."
            ).format(name=instance_cfg.name),
        )
        alert.add_response("cancel", _("Cancel"))
        alert.add_response("reset", _("Reset Data"))
        alert.set_response_appearance("reset", Adw.ResponseAppearance.DESTRUCTIVE)
        alert.set_default_response("cancel")
        alert.set_close_response("cancel")

        async def _do_reset() -> None:
            reset_btn.set_sensitive(False)
            try:
                await asyncio.to_thread(store.reset_instance, instance_cfg.id)
                await _load_disk_usage()
                if callable(on_instance_updated):
                    on_instance_updated(instance_cfg)
            except Exception as exc:
                logger.warning("Atomic reset failed for %s: %s", instance_cfg.id, exc)
                if callable(on_error):
                    on_error(_("Could not reset instance data: {err}").format(err=exc))
            finally:
                reset_btn.set_sensitive(not is_running)

        alert.connect(
            "response",
            lambda _d, r: asyncio.create_task(_do_reset()) if r == "reset" else None,
        )
        alert.present(parent)

    reset_btn.connect("clicked", _on_reset_clicked)
    reset_row.add_suffix(reset_btn)
    maint_group.add(reset_row)
    page.add(maint_group)
    return page


class DeviceSettingsDialog(Adw.Dialog):
    """Unified multi-page Instance Settings dialog for pre-boot Manager and live Emulator."""

    def __init__(
        self,
        parent: Gtk.Window,
        preferences=None,
        *,
        restart=None,
        instance_cfg=None,
        store=None,
        bridge=None,
        is_running: bool = True,
        get_serial: Callable[[], str | None] | None = None,
        is_eco_active: bool | Callable[[], bool] = False,
        on_display_mode_saved=None,
        on_clipboard_sync_changed=None,
        on_instance_updated: Callable[[Any], None] | None = None,
    ) -> None:
        title = (
            _("Instance Settings — {name}").format(name=instance_cfg.name)
            if instance_cfg is not None
            else _("Instance Settings")
        )
        super().__init__(
            title=title,
            content_width=780,
            content_height=560,
        )
        self._parent = parent
        self.preferences = preferences
        self.restart = restart
        self._flush_callbacks: list[Callable[[], None]] = []
        self._handler = None
        self.toast_overlay = Adw.ToastOverlay()
        self.connect("closed", self._on_closed)

        self.display: _InstanceDisplayPage | None = None
        self.stack = Adw.ViewStack()
        if instance_cfg is not None and store is not None:
            self.display = _InstanceDisplayPage(
                instance_cfg=instance_cfg,
                store=store,
                preferences=preferences,
                restart=self._restart if is_running else None,
                is_running=is_running,
                on_mode_saved=on_display_mode_saved,
                on_instance_updated=on_instance_updated,
                register_flush=self._flush_callbacks.append,
                on_error=self._notify_error,
            )
            display_widget: Gtk.Widget = self.display
        else:
            display_widget = Adw.PreferencesPage()

        perf_widget = performance_page(
            preferences,
            instance_cfg=instance_cfg,
            store=store,
            bridge=bridge,
            is_running=is_running,
            get_serial=get_serial,
            is_eco_active=is_eco_active,
            on_clipboard_sync_changed=on_clipboard_sync_changed,
            on_instance_updated=on_instance_updated,
            register_flush=self._flush_callbacks.append,
        )
        profile_widget = device_profile_page(
            parent=parent,
            instance_cfg=instance_cfg,
            store=store,
            restart=self._restart,
            is_running=is_running,
            on_instance_updated=on_instance_updated,
        )
        storage_widget = storage_captures_page(
            parent,
            instance_cfg=instance_cfg,
            store=store,
            is_running=is_running,
            on_instance_updated=on_instance_updated,
            register_flush=self._flush_callbacks.append,
            on_error=self._notify_error,
        )

        theme = Gtk.IconTheme.get_for_display(parent.get_display())
        for child, name, page_title, symbolic, fallback in (
            (
                perf_widget,
                "performance",
                _("Performance"),
                "power-profile-performance-symbolic",
                "utilities-system-monitor-symbolic",
            ),
            (
                display_widget,
                "display",
                _("Display"),
                "video-display-symbolic",
                "video-display",
            ),
            (
                profile_widget,
                "device",
                _("Device Profile"),
                "phone-symbolic",
                "computer-symbolic",
            ),
            (
                storage_widget,
                "storage",
                _("Capture & Storage"),
                "folder-symbolic",
                "folder",
            ),
        ):
            page = self.stack.add_titled(child, name, page_title)
            page.set_icon_name(symbolic if theme.has_icon(symbolic) else fallback)

        if hasattr(Adw, "ViewSwitcherSidebar"):
            self.toast_overlay.set_child(self._build_split_view())
        else:
            toolbar = Adw.ToolbarView()
            header = Adw.HeaderBar()
            header.set_title_widget(Adw.ViewSwitcher(stack=self.stack))
            toolbar.add_top_bar(header)
            toolbar.set_content(self.stack)
            self.toast_overlay.set_child(toolbar)
        self.set_child(self.toast_overlay)

    def _notify_error(self, message: str) -> None:
        present_toast(self.toast_overlay, message, assertive=True)

    def _build_split_view(self) -> Adw.NavigationSplitView:
        def pane(widget: Gtk.Widget, title: str) -> Adw.NavigationPage:
            toolbar = Adw.ToolbarView()
            toolbar.add_top_bar(Adw.HeaderBar())
            toolbar.set_content(widget)
            return Adw.NavigationPage.new(toolbar, title)

        sidebar = Adw.ViewSwitcherSidebar(stack=self.stack)
        content = pane(self.stack, _("Performance"))
        split = Adw.NavigationSplitView(
            sidebar=pane(sidebar, self.get_title()),
            content=content,
            min_sidebar_width=170,
            max_sidebar_width=230,
        )

        def update_title(stack, _pspec) -> None:
            visible = stack.get_visible_child()
            if visible is not None:
                content.set_title(stack.get_page(visible).get_title())

        self.stack.connect("notify::visible-child", update_title)
        sidebar.connect("activated", lambda *_: split.set_show_content(True))
        compact = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 600sp"))
        compact.add_setter(split, "collapsed", True)
        if hasattr(Adw, "SidebarMode"):
            compact.add_setter(sidebar, "mode", Adw.SidebarMode.PAGE)
        self.set_size_request(320, 200)
        self.add_breakpoint(compact)
        return split

    def present(self, parent: Gtk.Widget | None = None) -> None:
        super().present(parent or self._parent)

    def _restart(self) -> None:
        self._flush_all()
        if self.restart and self.restart():
            self.close()

    def _flush_all(self) -> None:
        for cb in list(self._flush_callbacks):
            try:
                cb()
            except Exception:
                logger.debug("Settings flush callback failed", exc_info=True)

    def _on_closed(self, *_args) -> None:
        self._flush_all()
        if self._handler and self.preferences is not None:
            self.preferences.disconnect(self._handler)
            self._handler = None

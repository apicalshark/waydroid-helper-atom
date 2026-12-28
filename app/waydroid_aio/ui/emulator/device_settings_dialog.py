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
)
from waydroid_aio.core.eco_mode import apply_fps_limit
from waydroid_aio.core.log import logger
from waydroid_aio.engine.emulator_display import DisplaySettingsPage
from waydroid_aio.ui.manager.new_instance_dialog import DISPLAY_PRESETS

_LIMIT_DEBOUNCE_MS = 300


def _build_preboot_display_page(
    *,
    instance_cfg,
    store,
    on_instance_updated: Callable[[object], None] | None = None,
) -> Gtk.Widget:
    page = Adw.PreferencesPage()
    group = Adw.PreferencesGroup(
        title=_("Display & Resolution"),
        description=_("Configure screen resolution and density applied when this instance starts."),
    )

    name_row = Adw.EntryRow(title=_("Display Name"))
    name_row.set_text(instance_cfg.name)
    group.add(name_row)

    preset_labels = [_("Custom"), *(label for label, _, _, _ in DISPLAY_PRESETS)]
    preset_row = Adw.ComboRow(
        title=_("Display Preset"),
        model=Gtk.StringList.new(preset_labels),
    )
    group.add(preset_row)

    width_row = Adw.SpinRow.new_with_range(360, 3840, 10)
    width_row.set_title(_("Width (px)"))
    width_row.set_value(int(instance_cfg.width))
    group.add(width_row)

    height_row = Adw.SpinRow.new_with_range(360, 3840, 10)
    height_row.set_title(_("Height (px)"))
    height_row.set_value(int(instance_cfg.height))
    group.add(height_row)

    dpi_row = Adw.SpinRow.new_with_range(120, 640, 20)
    dpi_row.set_title(_("Screen Density (DPI)"))
    dpi_row.set_value(int(instance_cfg.dpi))
    group.add(dpi_row)

    def _save_display(*_args) -> None:
        try:
            updated = store.update_instance(
                instance_cfg.id,
                name=name_row.get_text().strip() or instance_cfg.name,
                width=int(width_row.get_value()),
                height=int(height_row.get_value()),
                dpi=int(dpi_row.get_value()),
            )
            if callable(on_instance_updated):
                on_instance_updated(updated)
        except Exception as exc:
            logger.warning("Could not save display settings: %s", exc)

    def _on_preset_changed(row: Adw.ComboRow, _pspec) -> None:
        idx = int(row.get_selected())
        if idx > 0 and idx - 1 < len(DISPLAY_PRESETS):
            _lbl, pw, ph, pdpi = DISPLAY_PRESETS[idx - 1]
            width_row.set_value(pw)
            height_row.set_value(ph)
            dpi_row.set_value(pdpi)
            _save_display()

    preset_row.connect("notify::selected", _on_preset_changed)
    name_row.connect("apply", _save_display)
    name_row.connect("notify::text", _save_display)
    width_row.connect("notify::value", _save_display)
    height_row.connect("notify::value", _save_display)
    dpi_row.connect("notify::value", _save_display)

    page.add(group)
    return page


def performance_page(
    settings,
    *,
    instance_cfg=None,
    store=None,
    bridge=None,
    is_running: bool = True,
    get_serial: Callable[[], str | None] | None = None,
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
            title=_("Graphics & Smoothness"),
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
            title=_("CPU, Memory, FPS & Clipboard"),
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

        state: dict[str, object] = {
            "timer_id": 0,
            "last_limits": (
                int(instance_cfg.cpu_cores or 0) or None,
                int(instance_cfg.ram_limit_mb or 0) or None,
            ),
            "last_fps": int(instance_cfg.fps_limit or 0) or None,
            "limits_task": None,
            "fps_task": None,
            "dirty": False,
        }

        async def _apply_bridge_limits(cpu_val: int | None, ram_val: int | None) -> None:
            try:
                await bridge.apply_limits(
                    instance_cfg.slot,
                    cpu_cores=cpu_val,
                    ram_mb=ram_val,
                )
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
            if not ok and fps_val:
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
            updated = store.update_instance(
                instance_cfg.id,
                cpu_cores=cpu_val,
                ram_limit_mb=ram_val,
                fps_limit=fps_val,
            )
            if callable(on_instance_updated):
                on_instance_updated(updated)

            limits_changed = (cpu_val, ram_val) != state["last_limits"]
            fps_changed = fps_val != state["last_fps"]
            state["last_limits"] = (cpu_val, ram_val)
            state["last_fps"] = fps_val

            if is_running and bridge is not None and limits_changed:
                prev_task = state["limits_task"]
                if isinstance(prev_task, asyncio.Task) and not prev_task.done():
                    prev_task.cancel()
                state["limits_task"] = asyncio.create_task(_apply_bridge_limits(cpu_val, ram_val))

            if is_running and fps_changed and callable(get_serial):
                prev_fps = state["fps_task"]
                if isinstance(prev_fps, asyncio.Task) and not prev_fps.done():
                    prev_fps.cancel()
                state["fps_task"] = asyncio.create_task(_apply_fps(fps_val))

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
        limits_group.add(cpu_row)
        limits_group.add(ram_row)
        limits_group.add(fps_row)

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
    instance_cfg=None,
    store=None,
    restart=None,
    is_running: bool = True,
    on_instance_updated: Callable[[object], None] | None = None,
) -> Gtk.Widget:
    banner = Adw.Banner(
        title=(
            _("Restart this Android Instance to apply the new device profile.")
            if is_running
            else _("Device profile saved — it will apply the next time this instance starts.")
        ),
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
        title=_("Device Profile & Identity"),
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
        banner.set_revealed(True)

    apply_btn.connect("clicked", _on_apply)
    apply_row.add_suffix(apply_btn)
    apply_row.set_activatable_widget(apply_btn)
    group.add(apply_row)
    page.add(group)
    return toolbar


def storage_captures_page(
    parent: Gtk.Window,
    *,
    instance_cfg=None,
    store=None,
    on_instance_updated: Callable[[object], None] | None = None,
) -> Gtk.Widget:
    page = Adw.PreferencesPage()
    group = Adw.PreferencesGroup(
        title=_("Capture Folder & Images"),
        description=_(
            "Choose where screenshots and recordings are saved and optional custom images."
        ),
    )
    if instance_cfg is None or store is None:
        page.add(group)
        return page

    capture_row = Adw.EntryRow(title=_("Capture Folder (blank = default Shared/Captures)"))
    capture_row.set_text(instance_cfg.capture_dir or "")
    browse_cap = Gtk.Button(
        icon_name="folder-open-symbolic",
        tooltip_text=_("Browse Capture Folder"),
        valign=Gtk.Align.CENTER,
    )
    browse_cap.add_css_class("flat")

    def _save_storage(*_args) -> None:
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

    def _pick_folder(title: str, entry: Adw.EntryRow) -> None:
        fdlg = Gtk.FileDialog(title=title)

        def _on_picked(d: Gtk.FileDialog, res) -> None:
            try:
                gf = d.select_folder_finish(res)
                if gf and gf.get_path():
                    entry.set_text(gf.get_path())
                    _save_storage()
            except GLib.Error:
                return

        fdlg.select_folder(parent, None, _on_picked)

    browse_cap.connect("clicked", lambda *_: _pick_folder(_("Select Capture Folder"), capture_row))
    capture_row.add_suffix(browse_cap)
    capture_row.connect("notify::text", _save_storage)
    group.add(capture_row)

    img_row = Adw.EntryRow(title=_("Custom Base Images Folder (blank = Base Image Pool)"))
    img_row.set_text(instance_cfg.images_path or "")
    browse_img = Gtk.Button(
        icon_name="folder-open-symbolic",
        tooltip_text=_("Browse Base Images Folder"),
        valign=Gtk.Align.CENTER,
    )
    browse_img.add_css_class("flat")
    browse_img.connect("clicked", lambda *_: _pick_folder(_("Select Base Images Folder"), img_row))
    img_row.add_suffix(browse_img)
    img_row.connect("notify::text", _save_storage)
    group.add(img_row)

    page.add(group)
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
        self.connect("closed", self._on_closed)

        self.display: DisplaySettingsPage | None = None
        self.stack = Adw.ViewStack()
        if preferences is not None and is_running:
            self.display = DisplaySettingsPage(
                preferences, self._restart, on_mode_saved=on_display_mode_saved
            )
            self._handler = preferences.connect(
                "changed::emulator-display-mode", self.display.settings_changed
            )
            display_widget: Gtk.Widget = self.display
        elif instance_cfg is not None and store is not None:
            display_widget = _build_preboot_display_page(
                instance_cfg=instance_cfg,
                store=store,
                on_instance_updated=on_instance_updated,
            )
        else:
            display_widget = Adw.PreferencesPage()

        perf_widget = performance_page(
            preferences,
            instance_cfg=instance_cfg,
            store=store,
            bridge=bridge,
            is_running=is_running,
            get_serial=get_serial,
            on_clipboard_sync_changed=on_clipboard_sync_changed,
            on_instance_updated=on_instance_updated,
            register_flush=self._flush_callbacks.append,
        )
        profile_widget = device_profile_page(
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
            on_instance_updated=on_instance_updated,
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
            self.set_child(self._build_split_view())
        else:
            toolbar = Adw.ToolbarView()
            header = Adw.HeaderBar()
            header.set_title_widget(Adw.ViewSwitcher(stack=self.stack))
            toolbar.add_top_bar(header)
            toolbar.set_content(self.stack)
            self.set_child(toolbar)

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

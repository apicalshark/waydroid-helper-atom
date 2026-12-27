"""Pure-Libadwaita Device Settings dialog for the embedded emulator."""

from __future__ import annotations

import asyncio
import os
from gettext import gettext as _
from pathlib import Path

from gi.repository import Adw, Gtk

from waydroid_aio.core.device_profiles import (
    DeviceProfile,
    apply_device_profile_to_cfg,
    load_device_profiles,
)
from waydroid_aio.engine.emulator_display import DisplaySettingsPage


def performance_page(
    settings,
    *,
    instance_cfg=None,
    store=None,
    bridge=None,
    on_clipboard_sync_changed=None,
) -> Gtk.Widget:
    banner = Adw.Banner(
        title=_(
            "Close and reopen the Emulator Window to apply renderer or presentation mode changes."
        ),
        revealed=False,
    )
    page = Adw.PreferencesPage()
    toolbar = Adw.ToolbarView()
    toolbar.add_top_bar(banner)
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
        pending_renderer = (
            (settings.get_string("emulator-window-renderer") or "auto").strip().lower()
        )
        pending_present = (settings.get_string("emulator-present-mode") or "auto").strip().lower()
        banner.set_revealed(
            pending_renderer != active_renderer or pending_present != active_present
        )

    group = Adw.PreferencesGroup(
        title=_("Graphics & Compositor"),
        description=_(
            "Casilda embeds Android inside GTK4 and hands DMA-BUF frames to your Wayland compositor. "
            "Direct DMA-BUF Offload applies immediately; renderer and presentation mode take effect "
            "the next time you open the Emulator Window."
        ),
    )
    page.add(group)

    renderer_values = ("auto", "gl", "vulkan")
    renderer_row = Adw.ComboRow(
        title=_("Window Renderer (GSK)"),
        subtitle=_("OpenGL (ngl) or Vulkan for the GTK4 host window."),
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
        title=_("Presentation Mode (VSync)"),
        subtitle=_(
            "Controls Mesa Vulkan WSI present mode (Mailbox reduces FIFO stutter on AMD/Intel)."
        ),
        model=Gtk.StringList.new(
            [
                _("Automatic"),
                _("Mailbox (Low-Latency, Tear-Free)"),
                _("VSync (FIFO)"),
                _("Immediate (Uncapped / No VSync)"),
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
        title=_("Direct DMA-BUF Offload"),
        subtitle=_(
            "Bypass GTK4 compositing via Gtk.GraphicsOffload. Turn off if overlays cause stutter."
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
            title=_("Instance Resource Limits & Sync"),
            description=_(
                "Apply per-instance cgroup CPU/RAM ceilings (0 = unlimited) and clipboard sync."
            ),
        )
        max_cpus = max(1, os.cpu_count() or 8)
        cpu_row = Adw.SpinRow.new_with_range(0, max_cpus, 1)
        cpu_row.set_title(_("CPU Cores Limit"))
        cpu_row.set_subtitle(_("0 = unlimited host CPU cores"))
        cpu_row.set_value(int(instance_cfg.cpu_cores or 0))

        ram_row = Adw.SpinRow.new_with_range(0, 65536, 512)
        ram_row.set_title(_("RAM Limit (MB)"))
        ram_row.set_subtitle(_("0 = unlimited host memory"))
        ram_row.set_value(int(instance_cfg.ram_limit_mb or 0))

        fps_row = Adw.SpinRow.new_with_range(0, 240, 15)
        fps_row.set_title(_("FPS Cap"))
        fps_row.set_subtitle(_("0 = uncapped"))
        fps_row.set_value(int(instance_cfg.fps_limit or 0))

        def _persist_limits(*_args) -> None:
            cpu_val = int(cpu_row.get_value()) or None
            ram_val = int(ram_row.get_value()) or None
            fps_val = int(fps_row.get_value()) or None
            store.update_instance(
                instance_cfg.id,
                cpu_cores=cpu_val,
                ram_limit_mb=ram_val,
                fps_limit=fps_val,
            )
            if bridge is not None:
                asyncio.create_task(
                    bridge.apply_limits(
                        instance_cfg.slot,
                        cpu_cores=cpu_val,
                        ram_mb=ram_val,
                    )
                )

        cpu_row.connect("notify::value", _persist_limits)
        ram_row.connect("notify::value", _persist_limits)
        fps_row.connect("notify::value", _persist_limits)
        limits_group.add(cpu_row)
        limits_group.add(ram_row)
        limits_group.add(fps_row)

        clip_row = Adw.SwitchRow(
            title=_("Bidirectional Clipboard Sync"),
            subtitle=_("Automatically synchronize text between host and Android Instance."),
            active=bool(instance_cfg.clipboard_sync),
        )

        def _on_clip_toggled(sw, _pspec) -> None:
            enabled = sw.get_active()
            store.update_instance(instance_cfg.id, clipboard_sync=enabled)
            if callable(on_clipboard_sync_changed):
                on_clipboard_sync_changed(enabled)

        clip_row.connect("notify::active", _on_clip_toggled)
        limits_group.add(clip_row)
        page.add(limits_group)

    _update_restart_banner()
    return toolbar


def device_profile_page(*, instance_cfg=None, store=None, restart=None) -> Gtk.Widget:
    banner = Adw.Banner(
        title=_("Restart Android to apply the new device profile."),
        button_label=_("Restart Now"),
        revealed=False,
    )
    if callable(restart):
        banner.connect("button-clicked", lambda *_: restart())
    page = Adw.PreferencesPage()
    toolbar = Adw.ToolbarView()
    toolbar.add_top_bar(banner)
    toolbar.set_content(page)

    profiles: list[DeviceProfile] = load_device_profiles()
    group = Adw.PreferencesGroup(
        title=_("Device Profile & Identity"),
        description=_(
            "Spoof device brand and model properties in waydroid.cfg for app compatibility."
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
        subtitle=_("Writes properties to this Android Instance's waydroid.cfg."),
    )
    apply_btn = Gtk.Button(label=_("Apply"), valign=Gtk.Align.CENTER)
    apply_btn.add_css_class("suggested-action")

    def _on_apply(_btn) -> None:
        idx = profile_row.get_selected()
        selected = profiles[idx] if 0 <= idx < len(profiles) else DeviceProfile(name="Waydroid")
        custom_brand = brand_row.get_text().strip()
        custom_model = model_row.get_text().strip()
        if instance_cfg is not None and store is not None:
            cfg_path: Path = instance_cfg.instance_dir(store.aio_home) / "waydroid.cfg"
            apply_device_profile_to_cfg(
                cfg_path,
                selected.properties,
                brand_override=custom_brand,
                model_override=custom_model,
            )
            store.update_instance(
                instance_cfg.id,
                device_profile=selected.name,
                custom_brand=custom_brand,
                custom_model=custom_model,
            )
        banner.set_revealed(True)

    apply_btn.connect("clicked", _on_apply)
    apply_row.add_suffix(apply_btn)
    apply_row.set_activatable_widget(apply_btn)
    group.add(apply_row)
    page.add(group)
    return toolbar


class DeviceSettingsDialog(Adw.Dialog):
    """Native Libadwaita Device Settings dialog (Performance + Display + Device Profile)."""

    def __init__(
        self,
        parent: Gtk.Window,
        preferences,
        *,
        restart=None,
        instance_cfg=None,
        store=None,
        bridge=None,
        on_display_mode_saved=None,
        on_clipboard_sync_changed=None,
    ) -> None:
        super().__init__(
            title=_("Device Settings"),
            content_width=780,
            content_height=540,
        )
        self._parent = parent
        self.preferences = preferences
        self.restart = restart
        self.connect("closed", self._on_closed)

        self.stack = Adw.ViewStack()
        self.display = DisplaySettingsPage(
            preferences, self._restart, on_mode_saved=on_display_mode_saved
        )
        self._handler = preferences.connect(
            "changed::emulator-display-mode", self.display.settings_changed
        )

        theme = Gtk.IconTheme.get_for_display(parent.get_display())
        for child, name, title, symbolic, fallback in (
            (
                performance_page(
                    preferences,
                    instance_cfg=instance_cfg,
                    store=store,
                    bridge=bridge,
                    on_clipboard_sync_changed=on_clipboard_sync_changed,
                ),
                "performance",
                _("Performance"),
                "power-profile-performance-symbolic",
                "utilities-system-monitor-symbolic",
            ),
            (
                self.display,
                "display",
                _("Display"),
                "video-display-symbolic",
                "video-display",
            ),
            (
                device_profile_page(
                    instance_cfg=instance_cfg,
                    store=store,
                    restart=self._restart,
                ),
                "device",
                _("Device Profile"),
                "phone-symbolic",
                "computer-symbolic",
            ),
        ):
            page = self.stack.add_titled(child, name, title)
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
            min_sidebar_width=160,
            max_sidebar_width=220,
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
        if self.restart and self.restart():
            self.close()

    def _on_closed(self, *_args) -> None:
        if self._handler:
            self.preferences.disconnect(self._handler)
            self._handler = None

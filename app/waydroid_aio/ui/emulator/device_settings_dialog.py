"""Pure-Libadwaita Device Settings dialog for the embedded emulator."""

from __future__ import annotations

import os
from gettext import gettext as _

from gi.repository import Adw, Gtk

from waydroid_aio.engine.emulator_display import DisplaySettingsPage


def performance_page(settings) -> Gtk.Widget:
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
    _update_restart_banner()
    return toolbar


class DeviceSettingsDialog(Adw.Dialog):
    """Native Libadwaita Device Settings dialog (Performance + Display)."""

    def __init__(self, parent: Gtk.Window, preferences, *, restart=None) -> None:
        super().__init__(
            title=_("Device Settings"),
            content_width=780,
            content_height=520,
        )
        self._parent = parent
        self.preferences = preferences
        self.restart = restart
        self.connect("closed", self._on_closed)

        self.stack = Adw.ViewStack()
        self.display = DisplaySettingsPage(preferences, self._restart)
        self._handler = preferences.connect(
            "changed::emulator-display-mode", self.display.settings_changed
        )

        theme = Gtk.IconTheme.get_for_display(parent.get_display())
        for child, name, title, symbolic, fallback in (
            (
                performance_page(preferences),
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

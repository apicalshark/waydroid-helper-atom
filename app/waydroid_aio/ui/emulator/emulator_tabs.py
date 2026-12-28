"""Pure-Libadwaita title-bar tabs sharing one Android compositor and mapping canvas."""

from __future__ import annotations

from gettext import gettext as _

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gio, GLib, Gtk

from waydroid_aio.build_features import APP_ID
from waydroid_aio.core.host import FLATPAK, host_data_dir
from waydroid_aio.ui.a11y import set_accessible_label

try:
    from gi.repository.GioUnix import DesktopAppInfo
except ImportError:  # GLib before 2.80 exposes this type in Gio.
    from gi.repository.Gio import DesktopAppInfo


def _app_metadata(package: str):
    desktop_id = f"waydroid.{package}.desktop"
    if FLATPAK:
        data = host_data_dir()
        entry = GLib.KeyFile()
        title = package
        try:
            entry.load_from_file(str(data / "applications" / desktop_id), GLib.KeyFileFlags.NONE)
            title = entry.get_locale_string("Desktop Entry", "Name", None)
            icon = entry.get_string("Desktop Entry", "Icon")
            if icon:
                gicon = Gio.Icon.new_for_string(icon)
                if not isinstance(gicon, Gio.FileIcon) or gicon.get_file().query_exists(None):
                    return title, gicon
        except GLib.Error:
            pass
        icon_path = data / "waydroid/data/icons" / f"{package}.png"
        if icon_path.is_file():
            return title, Gio.FileIcon.new(Gio.File.new_for_path(str(icon_path)))
        return title, None
    try:
        entry = DesktopAppInfo.new(desktop_id)
    except TypeError:
        entry = None
    return (entry.get_display_name(), entry.get_icon()) if entry else (package, None)


class EmulatorTabs:
    """Native Adw.TabBar + Adw.TabView representing Android foreground/recent tasks."""

    def __init__(self, home, task_action) -> None:
        self.home = home
        self.task_action = task_action
        self.pages: dict[int, Adw.TabPage] = {}
        self.compact = False

        self.view = Adw.TabView(visible=False)
        if hasattr(self.view, "set_shortcuts"):
            self.view.set_shortcuts(
                Adw.TabViewShortcuts.CONTROL_TAB
                | Adw.TabViewShortcuts.CONTROL_SHIFT_TAB
                | Adw.TabViewShortcuts.CONTROL_PAGE_UP
                | Adw.TabViewShortcuts.CONTROL_PAGE_DOWN
            )

        self.home_page = self.view.append_pinned(Gtk.Box())
        self.home_page.set_title("Waydroid")
        self.home_page.set_tooltip(_("Android Home"))
        self.home_page.set_icon(Gio.ThemedIcon.new_from_names(["waydroid", APP_ID]))

        self.tab_bar = Adw.TabBar(view=self.view, autohide=False, expand_tabs=False, hexpand=True)
        self.tab_bar.add_css_class("inline")

        self.bar = Gtk.Box(spacing=2, hexpand=True)
        self.bar.append(self.view)
        self.bar.append(self.tab_bar)

        self.menu = Gtk.Box(visible=False)
        self.popover = Gtk.Popover()
        self.popover.connect("show", lambda *_: self._populate_menu())
        if hasattr(Adw, "TabButton"):
            self.picker = Adw.TabButton(view=self.view)
            self.picker.connect("clicked", lambda *_: self.popover.popup())
            self.menu.append(self.picker)
            self.menu.append(self.popover)
        else:
            self.picker = Gtk.MenuButton(icon_name="pan-down-symbolic")
            self.picker.set_popover(self.popover)
            self.menu.append(self.picker)
        self.picker.set_tooltip_text(_("Open Applications"))
        set_accessible_label(self.picker, _("Open Applications"))
        self.bar.append(self.menu)

        self.selected_handler = self.view.connect("notify::selected-page", self._selected)
        self.view.connect("close-page", self._close_requested)
        self.view.connect("page-reordered", self._keep_home_first)
        self.tab_bar.connect("notify::is-overflowing", lambda *_: self._update_picker())

        click = Gtk.GestureClick(button=1)
        click.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        click.connect("pressed", self._press_selected_home)
        self.tab_bar.add_controller(click)

    def _hide_home_close_button(self, widget: Gtk.Widget) -> bool:
        if widget.has_css_class("tab-close-button"):
            widget.set_visible(False)
            widget.connect("notify::visible", lambda button, _: button.set_visible(False))
            return True
        child = widget.get_first_child()
        while child:
            if self._hide_home_close_button(child):
                return True
            child = child.get_next_sibling()
        return False

    def _keep_home_first(self, view, _page, _position) -> None:
        if view.get_nth_page(0) != self.home_page:
            view.reorder_page(self.home_page, 0)

    def _press_selected_home(self, _gesture, count, x, y) -> None:
        if count != 1 or self.view.get_selected_page() != self.home_page:
            return
        target = self.tab_bar.pick(x, y, Gtk.PickFlags.DEFAULT)
        while target and target != self.tab_bar:
            if target.get_accessible_role() == Gtk.AccessibleRole.TAB:
                if target.get_state_flags() & Gtk.StateFlags.SELECTED:
                    self.home()
                break
            target = target.get_parent()

    def _selected(self, view, _pspec) -> None:
        page = view.get_selected_page()
        if page == self.home_page:
            self.home()
        elif page:
            self.task_action("focus", page.task_id)

    def _close_requested(self, view, page) -> bool:
        if page == self.home_page:
            view.close_page_finish(page, False)
            return True
        if page.task_id not in self.pages:
            return False
        view.close_page_finish(page, False)
        self.task_action("close", page.task_id)
        return True

    def select_next_tab(self) -> bool:
        """Cycle forward through open tabs (works even when Adw.TabView is hidden)."""
        count = self.view.get_n_pages()
        if count <= 1:
            return False
        if not self.view.select_next_page():
            self.view.set_selected_page(self.view.get_nth_page(0))
        return True

    def select_previous_tab(self) -> bool:
        """Cycle backward through open tabs (works even when Adw.TabView is hidden)."""
        count = self.view.get_n_pages()
        if count <= 1:
            return False
        if not self.view.select_previous_page():
            self.view.set_selected_page(self.view.get_nth_page(count - 1))
        return True

    def set_compact(self, compact: bool) -> None:
        if self.compact == compact:
            return
        self.compact = compact
        self._update_picker()

    def _update_picker(self) -> None:
        self.menu.set_visible(self.compact or self.tab_bar.get_is_overflowing())
        self.menu.set_sensitive(bool(self.pages))

    def _populate_menu(self) -> None:
        rows = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        rows.add_css_class("boxed-list")
        rows.set_size_request(256, -1)
        for index in range(self.view.get_n_pages()):
            page = self.view.get_nth_page(index)
            row = Adw.ActionRow(title=GLib.markup_escape_text(page.get_title()), activatable=True)
            row.set_title_lines(1)
            row.add_prefix(Gtk.Image(gicon=page.get_icon(), pixel_size=20))
            if page == self.view.get_selected_page():
                row.add_suffix(Gtk.Image(icon_name="object-select-symbolic"))
            if page != self.home_page:
                close = Gtk.Button(
                    icon_name="window-close-symbolic",
                    tooltip_text=_("Close %s") % page.get_title(),
                    valign=Gtk.Align.CENTER,
                    focus_on_click=False,
                )
                set_accessible_label(close, _("Close %s") % page.get_title())
                close.add_css_class("flat")
                close.add_css_class("circular")
                close.connect("clicked", lambda _button, p=page: self._menu_action(p, True))
                row.add_suffix(close)
            row.connect("activated", lambda _row, p=page: self._menu_action(p, False))
            rows.append(row)
        scroll = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            max_content_height=320,
            propagate_natural_height=True,
        )
        scroll.set_child(rows)
        self.popover.set_child(scroll)

    def _menu_action(self, page, close: bool) -> None:
        self.popover.popdown()
        if close:
            self.view.close_page(page)
        elif page == self.home_page and page == self.view.get_selected_page():
            self.home()
        else:
            self.view.set_selected_page(page)

    def update_tasks(self, apps: list[dict], active: int) -> None:
        with self.view.handler_block(self.selected_handler):
            ids = {app["id"] for app in apps}
            for task_id in self.pages.keys() - ids:
                self.view.close_page(self.pages.pop(task_id))
            for app in reversed(apps):
                task_id, package = app["id"], app["package"]
                if task_id in self.pages:
                    continue
                title, icon = _app_metadata(package)
                page = self.view.append(Gtk.Box())
                page.task_id = task_id
                page.set_title(title)
                page.set_icon(icon or self.view.get_default_icon())
                self.pages[task_id] = page
            self.view.set_selected_page(self.pages.get(active, self.home_page))
        self._update_picker()
        if self.popover.get_visible():
            self._populate_menu()

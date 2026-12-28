"""Pure-Libadwaita InstanceManagerWindow (zero pkexec on startup, zero custom CSS)."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from gettext import gettext as _
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk, Pango

from waydroid_aio.build_features import APP_ID, VERSION
from waydroid_aio.core.atomic_fs import atomic_write_json, backup_corrupt_file
from waydroid_aio.core.bridge_client import BridgeClient, BridgeError
from waydroid_aio.core.host import bundled_tool_path
from waydroid_aio.core.instance_service import InstanceService, SessionState
from waydroid_aio.core.instance_store import InstanceConfig, InstanceStore
from waydroid_aio.core.log import logger
from waydroid_aio.ui.diagnostics_dialog import DiagnosticsDialog

from .base_image_dialog import BaseImageDialog
from .extension_view import ExtensionView
from .gsf_dialog import GsfDialog
from .instance_row import InstanceRow
from .new_instance_dialog import DISPLAY_PRESETS, NewInstanceDialog


class InstanceManagerWindow(Adw.ApplicationWindow):
    """Primary Instance Manager window listing Android Instances, Extensions, and Base Image Pool.

    Never invokes `pkexec` on startup; privilege elevation happens only when the user
    explicitly starts/stops/initializes instances or installs extensions via `BridgeClient`.
    """

    def __init__(
        self,
        application: Adw.Application | None = None,
        store: InstanceStore | None = None,
    ) -> None:
        super().__init__(
            application=application,
            title=_("Waydroid AIO — Instance Manager"),
            default_width=920,
            default_height=640,
        )
        self.store = store or InstanceStore()
        os.environ.setdefault("WAYDROID_AIO_HOME", str(self.store.aio_home))
        self.bridge = BridgeClient(aio_home=self.store.aio_home)
        self._prefs_path = self.store.aio_home / "manager-prefs.json"
        self._rows: dict[str, InstanceRow] = {}
        self._running_map: dict[str, tuple[bool, str | None]] = {}
        self._selected_ids: set[str] = set()
        self._search_text: str = ""
        self._probing_status: bool = False
        self._probe_gen: int = 0
        self._status_poll_id: int = 0

        self._install_actions()
        self._build_ui()
        self._restore_window_geometry()
        self.refresh_instances()
        GLib.idle_add(self._schedule_startup_tasks)
        self._status_poll_id = GLib.timeout_add_seconds(3, self._on_status_poll_tick)
        self.connect("notify::is-active", self._on_window_active_changed)
        self.connect("close-request", self._on_close_request)

    def _restore_window_geometry(self) -> None:
        prefs = self._read_prefs()
        width = prefs.get("window_width")
        height = prefs.get("window_height")
        if isinstance(width, int) and isinstance(height, int) and width >= 480 and height >= 360:
            self.set_default_size(width, height)
        if bool(prefs.get("window_maximized", False)):
            self.maximize()

    def _save_window_geometry(self) -> None:
        w, h = self.get_default_size()
        if w >= 480 and h >= 360:
            self._write_pref("window_width", int(w))
            self._write_pref("window_height", int(h))
        self._write_pref("window_maximized", bool(self.is_maximized()))

    # --- Lightweight local preferences (SELinux banner dismissal) ---

    def _read_prefs(self) -> dict[str, object]:
        if not self._prefs_path.is_file():
            return {}
        try:
            data = json.loads(self._prefs_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("Manager preferences root must be a JSON object")
            return data
        except (ValueError, json.JSONDecodeError) as exc:
            backup = backup_corrupt_file(self._prefs_path)
            logger.warning(
                "Corrupt manager preferences %s (%s); backup=%s",
                self._prefs_path,
                exc,
                backup,
            )
            return {}
        except OSError:
            return {}

    def _write_pref(self, key: str, value: object) -> None:
        prefs = self._read_prefs()
        prefs[key] = value
        try:
            atomic_write_json(self._prefs_path, prefs)
        except OSError as exc:
            logger.warning("Could not persist manager preference %s: %s", key, exc)

    # --- Actions ---

    def _install_actions(self) -> None:
        group = Gio.SimpleActionGroup()
        for name, cb in (
            ("new-instance", lambda *_: self.open_new_instance_dialog()),
            ("restore-backup", lambda *_: self.open_restore_backup_dialog()),
            ("batch-start", lambda *_: asyncio.create_task(self.batch_start_selected())),
            ("batch-stop", lambda *_: asyncio.create_task(self.batch_stop_selected())),
            ("batch-delete", lambda *_: self.confirm_batch_delete_selected()),
            ("stop-all", lambda *_: asyncio.create_task(self.stop_all_running())),
            ("download-images", lambda *_: self.open_base_image_dialog()),
            ("refresh", lambda *_: asyncio.create_task(self.probe_all_status())),
            ("retrieve-gsf", lambda *_: self.open_gsf_dialog()),
            ("diagnostics", lambda *_: self.open_diagnostics()),
            ("shortcuts", lambda *_: self.open_shortcuts_dialog()),
            ("about", lambda *_: self.open_about_dialog()),
        ):
            act = Gio.SimpleAction.new(name, None)
            act.connect("activate", cb)
            group.add_action(act)
        self.insert_action_group("manager", group)

        app = self.get_application()
        if app is not None:
            app.set_accels_for_action("manager.new-instance", ["<Control>n"])
            app.set_accels_for_action("manager.refresh", ["F5", "<Control>r"])
            app.set_accels_for_action("manager.diagnostics", ["<Control><Shift>d"])
            app.set_accels_for_action("manager.shortcuts", ["<Control>question"])

    # --- UI construction ---

    def _build_ui(self) -> None:
        self.toast_overlay = Adw.ToastOverlay()
        toolbar_view = Adw.ToolbarView()

        # Header bar (respect user desktop window button layout)
        header = Adw.HeaderBar()
        self.view_stack = Adw.ViewStack()

        switcher = Adw.ViewSwitcher(
            stack=self.view_stack,
            policy=Adw.ViewSwitcherPolicy.WIDE,
        )
        header.set_title_widget(switcher)

        # Classic File / Edit / View menu buttons in the window bar
        file_btn = self._build_icon_menu_button(
            label=_("File"),
            items=[
                ("list-add-symbolic", _("New Android Instance…"), self.open_new_instance_dialog),
                ("document-open-symbolic", _("Restore Backup…"), self.open_restore_backup_dialog),
                ("folder-download-symbolic", _("Base Image Pool…"), self.open_base_image_dialog),
                None,
                (
                    "media-playback-start-symbolic",
                    _("Batch Start Selected"),
                    lambda: asyncio.create_task(self.batch_start_selected()),
                ),
                (
                    "media-playback-stop-symbolic",
                    _("Stop All Running"),
                    lambda: asyncio.create_task(self.stop_all_running()),
                ),
            ],
        )
        edit_btn = self._build_icon_menu_button(
            label=_("Edit"),
            items=[
                ("edit-select-all-symbolic", _("Select All Instances"), self._select_all_instances),
                ("edit-clear-symbolic", _("Clear Selection"), self._clear_selection),
                None,
                ("dialog-password-symbolic", _("Retrieve GSF ID…"), self.open_gsf_dialog),
            ],
        )
        view_btn = self._build_icon_menu_button(
            label=_("View"),
            items=[
                (
                    "computer-symbolic",
                    _("Instances"),
                    lambda: self.view_stack.set_visible_child_name("instances"),
                ),
                (
                    "application-x-addon-symbolic",
                    _("Extensions"),
                    lambda: self.view_stack.set_visible_child_name("extensions"),
                ),
                (
                    "drive-harddisk-symbolic",
                    _("Base Image Pool"),
                    lambda: self.view_stack.set_visible_child_name("pool"),
                ),
                None,
                (
                    "system-search-symbolic",
                    _("Toggle Search"),
                    lambda: self.search_toggle.set_active(not self.search_toggle.get_active()),
                ),
                (
                    "view-refresh-symbolic",
                    _("Refresh Status"),
                    lambda: asyncio.create_task(self.probe_all_status()),
                ),
            ],
        )
        for btn in (file_btn, edit_btn, view_btn):
            header.pack_start(btn)

        self.search_toggle = Gtk.ToggleButton(
            icon_name="system-search-symbolic",
            tooltip_text=_("Search Android Instances"),
        )
        header.pack_start(self.search_toggle)

        menu_btn = self._build_icon_menu_button(
            icon_name="open-menu-symbolic",
            tooltip_text=_("Main Menu"),
            primary=True,
            items=[
                (
                    "media-playback-start-symbolic",
                    _("Batch Start Selected"),
                    lambda: asyncio.create_task(self.batch_start_selected()),
                ),
                (
                    "media-playback-stop-symbolic",
                    _("Stop All Running"),
                    lambda: asyncio.create_task(self.stop_all_running()),
                ),
                (
                    "view-refresh-symbolic",
                    _("Refresh Status"),
                    lambda: asyncio.create_task(self.probe_all_status()),
                ),
                None,
                ("dialog-password-symbolic", _("Retrieve GSF ID…"), self.open_gsf_dialog),
                ("utilities-system-monitor-symbolic", _("Diagnostics…"), self.open_diagnostics),
                (
                    "preferences-desktop-keyboard-shortcuts-symbolic",
                    _("Keyboard Shortcuts"),
                    self.open_shortcuts_dialog,
                ),
                ("help-about-symbolic", _("About Waydroid AIO"), self.open_about_dialog),
            ],
        )
        header.pack_end(menu_btn)

        new_btn = Gtk.Button(
            icon_name="list-add-symbolic",
            tooltip_text=_("New Android Instance"),
        )
        new_btn.add_css_class("suggested-action")
        new_btn.set_action_name("manager.new-instance")
        header.pack_end(new_btn)

        toolbar_view.add_top_bar(header)

        # Search bar below header
        self.search_entry = Gtk.SearchEntry(
            placeholder_text=_("Search Android Instances…"),
            hexpand=True,
        )
        self.search_entry.connect("search-changed", self._on_search_changed)

        self.search_bar = Gtk.SearchBar(child=self.search_entry)
        self.search_bar.connect_entry(self.search_entry)
        self.search_bar.set_key_capture_widget(self)
        self.search_toggle.bind_property(
            "active",
            self.search_bar,
            "search-mode-enabled",
            GObject.BindingFlags.BIDIRECTIONAL | GObject.BindingFlags.SYNC_CREATE,
        )
        self.view_stack.connect("notify::visible-child-name", self._on_tab_changed)
        toolbar_view.add_top_bar(self.search_bar)

        # Missing Base Image Pool banner
        self.missing_image_banner = Adw.Banner(
            title=_("Base Image Pool is empty — download or import Android images to start."),
            button_label=_("Download Images"),
            revealed=not self.store.has_base_images(),
        )
        self.missing_image_banner.connect(
            "button-clicked", lambda *_: self.open_base_image_dialog()
        )
        toolbar_view.add_top_bar(self.missing_image_banner)

        # Non-intrusive SELinux Enforcing binder notice
        self.selinux_banner = Adw.Banner(
            title=_(
                "SELinux is Enforcing — allow binder permissions to prevent Android boot hangs."
            ),
            button_label=_("View Fix"),
            revealed=self._should_show_selinux_banner(),
        )
        self.selinux_banner.connect("button-clicked", lambda *_: self.open_selinux_binder_dialog())
        toolbar_view.add_top_bar(self.selinux_banner)

        # Startup binder preflight banner
        binder_present = Path("/dev/binderfs").exists() or Path("/dev/binder").exists()
        self.binder_banner = Adw.Banner(
            title=_(
                "Linux binder kernel support was not detected — Android Instances require binder_linux."
            ),
            button_label=_("Diagnostics"),
            revealed=not binder_present,
        )
        self.binder_banner.connect("button-clicked", lambda *_: self.open_diagnostics())
        toolbar_view.add_top_bar(self.binder_banner)

        # Page 1: Instances
        instances_page = self._build_instances_page()
        page_inst = self.view_stack.add_titled(instances_page, "instances", _("Instances"))
        page_inst.set_icon_name("computer-symbolic")

        # Page 2: Extensions
        self.extension_view = ExtensionView(
            self.store,
            self.bridge,
            on_toast=self.show_toast,
        )
        page_ext = self.view_stack.add_titled(self.extension_view, "extensions", _("Extensions"))
        page_ext.set_icon_name("application-x-addon-symbolic")

        # Page 3: Base Image Pool
        pool_page = self._build_image_pool_page()
        page_pool = self.view_stack.add_titled(pool_page, "pool", _("Base Image Pool"))
        page_pool.set_icon_name("drive-harddisk-symbolic")

        # Contextual bottom batch selection bar
        self.batch_bar = Gtk.ActionBar(revealed=False)
        self._batch_count_label = Gtk.Label(xalign=0)
        self.batch_bar.pack_start(self._batch_count_label)
        batch_start_bottom = Gtk.Button(label=_("Start Selected"))
        batch_start_bottom.add_css_class("suggested-action")
        batch_start_bottom.set_action_name("manager.batch-start")
        batch_stop_bottom = Gtk.Button(label=_("Stop Selected"))
        batch_stop_bottom.set_action_name("manager.batch-stop")
        batch_delete_bottom = Gtk.Button(label=_("Delete Selected"))
        batch_delete_bottom.add_css_class("destructive-action")
        batch_delete_bottom.set_action_name("manager.batch-delete")
        self.batch_bar.pack_end(batch_delete_bottom)
        self.batch_bar.pack_end(batch_stop_bottom)
        self.batch_bar.pack_end(batch_start_bottom)
        toolbar_view.add_bottom_bar(self.batch_bar)

        # Adaptive bottom view switcher bar for narrow widths
        self.switcher_bar = Adw.ViewSwitcherBar(stack=self.view_stack, reveal=False)
        toolbar_view.add_bottom_bar(self.switcher_bar)
        narrow = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 680sp"))
        narrow.add_setter(self.switcher_bar, "reveal", True)
        narrow.add_setter(switcher, "visible", False)
        self.add_breakpoint(narrow)

        toolbar_view.set_content(self.view_stack)
        self.toast_overlay.set_child(toolbar_view)
        self.set_content(self.toast_overlay)
        self._refresh_image_pool_ui()

    @staticmethod
    def _normal_label(
        text: str, *, xalign: float | None = None, hexpand: bool = False
    ) -> Gtk.Label:
        lbl = Gtk.Label(label=text, hexpand=hexpand)
        if xalign is not None:
            lbl.set_xalign(xalign)
        attrs = Pango.AttrList()
        attrs.insert(Pango.attr_weight_new(Pango.Weight.NORMAL))
        lbl.set_attributes(attrs)
        return lbl

    def _build_icon_menu_button(
        self,
        *,
        label: str | None = None,
        icon_name: str | None = None,
        tooltip_text: str | None = None,
        primary: bool = False,
        items: list[tuple[str, str, object] | None],
    ) -> Gtk.MenuButton:
        if icon_name:
            btn = Gtk.MenuButton(icon_name=icon_name, primary=primary)
        else:
            btn = Gtk.MenuButton(primary=primary)
            btn.set_child(self._normal_label(label or ""))
            btn.add_css_class("flat")
        if tooltip_text:
            btn.set_tooltip_text(tooltip_text)

        popover = Gtk.Popover()
        popover.add_css_class("menu")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        box.set_size_request(210, -1)
        for entry in items:
            if entry is None:
                box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
                continue
            item_icon, item_label, callback = entry
            row_btn = Gtk.Button()
            row_btn.add_css_class("flat")
            content = Gtk.Box(spacing=10)
            content.append(Gtk.Image(icon_name=item_icon))
            content.append(self._normal_label(item_label, xalign=0, hexpand=True))
            row_btn.set_child(content)

            def _on_click(_b, cb=callback, pop=popover) -> None:
                pop.popdown()
                cb()

            row_btn.connect("clicked", _on_click)
            box.append(row_btn)
        popover.set_child(box)
        btn.set_popover(popover)
        return btn

    def _select_all_instances(self) -> None:
        self._selected_ids = {cfg.id for cfg in self.store.list_instances()}
        self.refresh_instances(refresh_extensions=False)

    def _clear_selection(self) -> None:
        self._selected_ids.clear()
        self.refresh_instances(refresh_extensions=False)

    def _build_instances_page(self) -> Gtk.Widget:
        scrolled = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
        clamp = Adw.Clamp(
            maximum_size=860,
            tightening_threshold=560,
            margin_top=16,
            margin_bottom=16,
            margin_start=16,
            margin_end=16,
        )
        content_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)

        # Compact action bar
        action_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)

        self.batch_start_btn = Gtk.Button(label=_("Batch Start"))
        self.batch_start_btn.add_css_class("suggested-action")
        self.batch_start_btn.set_sensitive(False)
        self.batch_start_btn.set_action_name("manager.batch-start")
        action_bar.append(self.batch_start_btn)

        self.stop_all_btn = Gtk.Button(label=_("Stop All"))
        self.stop_all_btn.set_action_name("manager.stop-all")
        action_bar.append(self.stop_all_btn)

        spacer = Gtk.Box(hexpand=True)
        action_bar.append(spacer)

        self.pool_summary = Gtk.Label(valign=Gtk.Align.CENTER)
        self.pool_summary.add_css_class("dimmed")
        self.pool_summary.add_css_class("caption")
        action_bar.append(self.pool_summary)

        content_box.append(action_bar)

        # Instances boxed list
        self.instances_group = Adw.PreferencesGroup(title=_("Android Instances"))
        content_box.append(self.instances_group)

        # Empty search state
        self.empty_status = Adw.StatusPage(
            icon_name="system-search-symbolic",
            title=_("No Matching Android Instances"),
            description=_("Try a different search query or create a new Android Instance."),
            visible=False,
        )
        content_box.append(self.empty_status)

        clamp.set_child(content_box)
        scrolled.set_child(clamp)
        return scrolled

    def _build_image_pool_page(self) -> Gtk.Widget:
        page = Adw.PreferencesPage()
        group = Adw.PreferencesGroup(
            title=_("Shared Base Image Pool"),
            description=_(
                "Read-only Android system.img and vendor.img pool shared by all Android "
                "Instances unless overridden per instance."
            ),
        )
        self.pool_path_row = Adw.ActionRow(
            title=_("Pool Directory"),
            subtitle=str(self.store.image_pool_dir),
            use_markup=False,
        )
        group.add(self.pool_path_row)

        self.pool_detail_row = Adw.ActionRow(title=_("Readiness"), use_markup=False)
        group.add(self.pool_detail_row)

        self.pool_variant_row = Adw.ActionRow(title=_("Variant & Size"), use_markup=False)
        group.add(self.pool_variant_row)

        actions_row = Adw.ActionRow(
            title=_("Image Management"),
            subtitle=_("Download official GAPPS/VANILLA images or import local image files."),
        )
        btn_box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=8,
            valign=Gtk.Align.CENTER,
        )

        download_btn = Gtk.Button(label=_("Download / Update"))
        download_btn.add_css_class("suggested-action")
        download_btn.connect("clicked", lambda *_: self.open_base_image_dialog())
        btn_box.append(download_btn)

        import_btn = Gtk.Button(label=_("Import Local Images"))
        import_btn.connect("clicked", lambda *_: self.open_base_image_dialog(auto_import=True))
        btn_box.append(import_btn)

        actions_row.add_suffix(btn_box)
        group.add(actions_row)
        page.add(group)
        return page

    # --- Base Image Pool UI ---

    def _refresh_image_pool_ui(self) -> None:
        info = self.store.get_image_pool_info()
        ready = bool(info["ready"])
        total_mb = int(info["total_size"]) / (1024 * 1024)
        size_str = f"{total_mb / 1024:.2f} GB" if total_mb >= 1024 else f"{total_mb:.0f} MB"
        variant = str(info["variant"])

        self.missing_image_banner.set_revealed(not ready)
        if ready:
            self.pool_summary.set_label(
                _("Base Image Pool: {variant} ({size})").format(variant=variant, size=size_str)
            )
            self.pool_detail_row.set_subtitle(_("Ready (system.img + vendor.img)"))
            self.pool_variant_row.set_subtitle(f"{variant} · {size_str}")
        else:
            self.pool_summary.set_label(_("Base Image Pool: Not downloaded"))
            self.pool_detail_row.set_subtitle(
                _("Missing system.img / vendor.img — download or import images to begin.")
            )
            self.pool_variant_row.set_subtitle(_("Empty (0 MB)"))

    def open_base_image_dialog(
        self,
        *,
        target_instance: InstanceConfig | None = None,
        reason: str | None = None,
        auto_import: bool = False,
    ) -> None:
        dialog = BaseImageDialog(
            self,
            self.store,
            bridge=self.bridge,
            target_instance=target_instance,
            reason=reason,
            on_complete=self._on_base_images_updated,
        )
        dialog.present(self)
        if auto_import:
            dialog.pick_local_images()

    def _on_base_images_updated(self) -> None:
        self._refresh_image_pool_ui()
        self.show_toast(_("Base Image Pool updated"))

    # --- SELinux Enforcing notice ---

    @staticmethod
    def _is_selinux_enforcing() -> bool:
        try:
            enforce_path = Path("/sys/fs/selinux/enforce")
            return (
                enforce_path.is_file() and enforce_path.read_text(encoding="utf-8").strip() == "1"
            )
        except Exception:
            return False

    def _should_show_selinux_banner(self) -> bool:
        if not self._is_selinux_enforcing():
            return False
        return not bool(self._read_prefs().get("selinux_binder_dismissed", False))

    def open_selinux_binder_dialog(self) -> None:
        fix_cmd = (
            "cil_dir=$(mktemp -d) && "
            "printf '(allow unconfined_t unconfined_t (binder (call impersonate set_context_mgr transfer)))\\n'"
            ' > "$cil_dir/waydroid-aio-binder.cil" && '
            'sudo semodule -i "$cil_dir/waydroid-aio-binder.cil"; '
            'rm -rf "$cil_dir"'
        )
        dialog = Adw.Dialog(
            title=_("SELinux Enforcing — Binder Policy"),
            content_width=600,
            content_height=340,
        )
        tv = Adw.ToolbarView()
        tv.add_top_bar(Adw.HeaderBar())

        body = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=12,
            margin_top=16,
            margin_bottom=16,
            margin_start=16,
            margin_end=16,
        )
        intro = Gtk.Label(
            label=_(
                "Systems with SELinux Enforcing (such as Fedora) block binder "
                "set_context_mgr for unconfined_t, which can cause Android Instances to hang "
                "during boot. Run these commands once in a terminal to allow binder:"
            ),
            wrap=True,
            xalign=0,
        )
        body.append(intro)

        cmd_frame = Gtk.Frame()
        cmd_buf = Gtk.TextBuffer()
        cmd_buf.set_text(fix_cmd)
        cmd_view = Gtk.TextView(
            buffer=cmd_buf,
            editable=False,
            monospace=True,
            wrap_mode=Gtk.WrapMode.CHAR,
            margin_top=8,
            margin_bottom=8,
            margin_start=10,
            margin_end=10,
        )
        cmd_frame.set_child(cmd_view)
        body.append(cmd_frame)

        remove_note = Gtk.Label(
            label=_("To remove this policy later: sudo semodule -r waydroid-aio-binder"),
            wrap=True,
            xalign=0,
            selectable=True,
        )
        remove_note.add_css_class("dimmed")
        remove_note.add_css_class("caption")
        body.append(remove_note)

        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, halign=Gtk.Align.END)

        copy_btn = Gtk.Button(label=_("Copy Commands"))
        copy_btn.add_css_class("suggested-action")

        def on_copy(_btn: Gtk.Button) -> None:
            display = Gdk.Display.get_default()
            if display is not None:
                display.get_clipboard().set(fix_cmd)
                self.show_toast(_("Copied SELinux binder fix commands"))

        copy_btn.connect("clicked", on_copy)
        btn_row.append(copy_btn)

        dismiss_btn = Gtk.Button(label=_("Dismiss Notice"))

        def on_dismiss(_btn: Gtk.Button) -> None:
            self._write_pref("selinux_binder_dismissed", True)
            self.selinux_banner.set_revealed(False)
            dialog.close()

        dismiss_btn.connect("clicked", on_dismiss)
        btn_row.append(dismiss_btn)

        body.append(btn_row)
        tv.set_content(body)
        dialog.set_child(tv)
        dialog.present(self)

    # --- Toast & search ---

    def show_toast(self, message: str) -> None:
        self.toast_overlay.add_toast(Adw.Toast.new(message))

    def _on_search_changed(self, entry: Gtk.SearchEntry) -> None:
        query = entry.get_text()
        if self.view_stack.get_visible_child_name() == "extensions":
            self.extension_view.set_search_query(query)
            return
        self._search_text = query.strip().casefold()
        self.refresh_instances(refresh_extensions=False)

    # --- Instance list ---

    def refresh_instances(self, *, refresh_extensions: bool = True) -> None:
        for old_row in list(self._rows.values()):
            self.instances_group.remove(old_row)
        self._rows.clear()

        instances = self.store.list_instances()
        visible_count = 0
        for cfg in instances:
            if self._search_text and (
                self._search_text not in cfg.name.casefold()
                and self._search_text not in cfg.id.casefold()
            ):
                continue
            running, ip = self._running_map.get(cfg.id, (False, None))
            row = InstanceRow(
                cfg,
                running=running,
                ip_address=ip,
                on_start=lambda c: asyncio.create_task(self.start_instances([c])),
                on_stop=lambda c: asyncio.create_task(self.stop_instance(c)),
                on_open_window=self.launch_emulator_window,
                on_settings=self.open_instance_settings,
                on_clone=lambda c: self.open_new_instance_dialog(clone_source=c),
                on_delete=self.confirm_delete_instance,
                on_backup=self.open_backup_instance_dialog,
                on_select_changed=self._on_row_select_changed,
            )
            row.set_selected(cfg.id in self._selected_ids)
            self._rows[cfg.id] = row
            self.instances_group.add(row)
            visible_count += 1

        self.instances_group.set_visible(visible_count > 0)
        self.empty_status.set_visible(visible_count == 0)
        self._update_batch_button()
        if refresh_extensions:
            self.extension_view.refresh_instances()

    def _on_row_select_changed(self, cfg: InstanceConfig, selected: bool) -> None:
        if selected:
            self._selected_ids.add(cfg.id)
        else:
            self._selected_ids.discard(cfg.id)
        self._update_batch_button()

    def _update_batch_button(self) -> None:
        count = len(self._selected_ids)
        self.batch_start_btn.set_sensitive(count > 0)
        self.batch_start_btn.set_label(
            _("Batch Start ({n})").format(n=count) if count > 0 else _("Batch Start")
        )
        if hasattr(self, "batch_bar"):
            self._batch_count_label.set_label(_("{n} selected").format(n=count))
            self.batch_bar.set_revealed(count > 0)

    # --- Status probing (unprivileged, zero pkexec) ---

    def _schedule_startup_tasks(self) -> bool:
        """Schedule unprivileged startup status probe (never elevates via pkexec on launch)."""
        if self.store.last_recovery_warning:
            self.show_toast(self.store.last_recovery_warning)
        self._schedule_status_probe()
        return GLib.SOURCE_REMOVE

    def _on_close_request(self, *_args) -> bool:
        self._save_window_geometry()
        if self._status_poll_id:
            GLib.source_remove(self._status_poll_id)
            self._status_poll_id = 0
        self.bridge.stop_session_sync()
        return False

    def _on_window_active_changed(self, *_args) -> None:
        if self.is_active():
            self._schedule_status_probe()

    def _on_status_poll_tick(self) -> bool:
        if self.get_mapped() and not self._probing_status:
            self._schedule_status_probe()
        return GLib.SOURCE_CONTINUE

    def _schedule_status_probe(self) -> bool:
        if self._probing_status:
            return GLib.SOURCE_REMOVE
        try:
            asyncio.create_task(self.probe_all_status())
        except RuntimeError:
            pass
        return GLib.SOURCE_REMOVE

    async def probe_all_status(self) -> None:
        """Non-privileged concurrent status check for every Android Instance via InstanceService."""
        if self._probing_status:
            return
        self._probing_status = True
        self._probe_gen += 1
        gen = self._probe_gen
        try:
            instances = self.store.list_instances()
            results = await asyncio.gather(
                *(self._probe_single_instance(cfg) for cfg in instances),
                return_exceptions=True,
            )
            if gen != self._probe_gen:
                return
            for cfg, res in zip(instances, results, strict=False):
                if isinstance(res, tuple):
                    running, ip = res
                else:
                    running, ip = False, None
                self._running_map[cfg.id] = (running, ip)
                row = self._rows.get(cfg.id)
                if row is not None:
                    row.set_runtime_state(running=running, ip_address=ip)
            self._initial_probe_done = True
            pending = getattr(self, "_pending_open_packages", None)
            if pending:
                queued = list(pending)
                pending.clear()
                self._dispatch_open_packages(queued)
        finally:
            self._probing_status = False

    async def _probe_single_instance(self, cfg: InstanceConfig) -> tuple[bool, str | None]:
        service = InstanceService(instance_id=cfg.id, slot=cfg.slot)
        try:
            info = await service.get_session_info()
            return info.state == SessionState.RUNNING, info.ip_address
        except Exception:
            return False, None

    def _show_bridge_error(self, title: str, exc: Exception) -> None:
        """Surface Host Bridge failures with structured feedback instead of raw toasts."""
        if isinstance(exc, BridgeError) and exc.cancelled:
            self.show_toast(exc.summary)
            return
        body = exc.summary if isinstance(exc, BridgeError) else str(exc)
        details = exc.details if isinstance(exc, BridgeError) else ""
        dialog = Adw.AlertDialog.new(title, body)
        if details and details != body:
            expander = Gtk.Expander(label=_("Technical Details"))
            scroll = Gtk.ScrolledWindow(
                min_content_height=100,
                max_content_height=220,
                hscrollbar_policy=Gtk.PolicyType.AUTOMATIC,
                vscrollbar_policy=Gtk.PolicyType.AUTOMATIC,
            )
            buf = Gtk.TextBuffer()
            buf.set_text(details)
            view = Gtk.TextView(
                buffer=buf,
                editable=False,
                monospace=True,
                wrap_mode=Gtk.WrapMode.WORD_CHAR,
            )
            scroll.set_child(view)
            expander.set_child(scroll)
            dialog.set_extra_child(expander)
        dialog.add_response("close", _("Close"))
        dialog.set_default_response("close")
        dialog.set_close_response("close")
        dialog.present(self)

    # --- Lifecycle actions (BridgeClient + InstanceService) ---

    async def batch_start_selected(self) -> None:
        selected = [cfg for cfg in self.store.list_instances() if cfg.id in self._selected_ids]
        if not selected:
            self.show_toast(_("Select one or more Android Instances first"))
            return
        await self.start_instances(selected)

    async def batch_stop_selected(self) -> None:
        selected = [
            cfg
            for cfg in self.store.list_instances()
            if cfg.id in self._selected_ids and self._running_map.get(cfg.id, (False, None))[0]
        ]
        if not selected:
            self.show_toast(_("No running Android Instances selected"))
            return
        for cfg in selected:
            await self.stop_instance(cfg)

    def confirm_batch_delete_selected(self) -> None:
        targets = [
            cfg
            for cfg in self.store.list_instances()
            if cfg.id in self._selected_ids and cfg.id != "default"
        ]
        if not targets:
            self.show_toast(_("Select one or more non-default Android Instances to delete"))
            return
        names = ", ".join(cfg.name for cfg in targets)
        dialog = Adw.AlertDialog(
            heading=_("Delete {n} Android Instances?").format(n=len(targets)),
            body=_(
                "This permanently removes user data, overlays, and Input Profiles for: {names}. "
                "The shared Base Image Pool is unaffected."
            ).format(names=names),
        )
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("delete", _("Delete All"))
        dialog.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def on_response(_dlg: Adw.AlertDialog, response: str) -> None:
            if response == "delete":
                asyncio.create_task(self._batch_delete_async(targets))

        dialog.connect("response", on_response)
        dialog.present(self)

    async def _batch_delete_async(self, targets: list[InstanceConfig]) -> None:
        for cfg in targets:
            await self._delete_instance_async(cfg)

    async def start_instances(self, instances: list[InstanceConfig]) -> None:
        """Start one or more Android Instances with a single Host Bridge elevation."""
        if not instances:
            return
        missing = [cfg for cfg in instances if not self.store.has_images_for(cfg.id)]
        if missing:
            first = missing[0]
            missing_dir = first.effective_images_path(self.store.aio_home)
            names = ", ".join(cfg.name for cfg in missing)
            reason = _("Cannot start {names}: system.img / vendor.img not found in {path}.").format(
                names=names, path=missing_dir
            )
            self.open_base_image_dialog(
                target_instance=first if first.images_path else None,
                reason=reason,
            )
            return

        ids_csv = ", ".join(cfg.name for cfg in instances)
        self.show_toast(_("Starting {names}…").format(names=ids_csv))
        for cfg in instances:
            if row := self._rows.get(cfg.id):
                row.set_busy(True, _("Starting…"))
        try:
            await self.bridge.ensure_instances(instances)
        except Exception as exc:
            for cfg in instances:
                if row := self._rows.get(cfg.id):
                    row.set_busy(False)
            self._show_bridge_error(_("Could Not Start Android Instance"), exc)
            logger.error("Host Bridge ensure-instances failed: %s", exc)
            return

        for cfg in instances:
            if row := self._rows.get(cfg.id):
                row.set_busy(False)
        await self.probe_all_status()
        for cfg in instances:
            self.launch_emulator_window(cfg)

    async def stop_instance(self, cfg: InstanceConfig) -> bool:
        """Stop Android session and tear down container/network/binderfs via Host Bridge."""
        if row := self._rows.get(cfg.id):
            row.set_busy(True, _("Stopping…"))
        service = InstanceService(instance_id=cfg.id, slot=cfg.slot)
        try:
            await service.stop_session(wait=True)
        except Exception:
            pass

        try:
            await self.bridge.stop_instance(cfg)
            self.show_toast(_("Stopped {name}").format(name=cfg.name))
            return True
        except Exception as exc:
            self._show_bridge_error(_("Could Not Stop Android Instance"), exc)
            logger.error("Host Bridge stop-instance failed: %s", exc)
            return False
        finally:
            if row := self._rows.get(cfg.id):
                row.set_busy(False)
            await self.probe_all_status()

    async def stop_all_running(self) -> None:
        """Stop all running Android Instances concurrently, then tear down via Host Bridge."""
        running_cfgs = [
            cfg
            for cfg in self.store.list_instances()
            if self._running_map.get(cfg.id, (False, None))[0]
        ]
        for cfg in running_cfgs:
            if row := self._rows.get(cfg.id):
                row.set_busy(True, _("Stopping…"))

        async def _stop_session_quiet(cfg: InstanceConfig) -> None:
            service = InstanceService(instance_id=cfg.id, slot=cfg.slot)
            try:
                await service.stop_session(wait=True)
            except Exception:
                pass

        if running_cfgs:
            await asyncio.gather(*(_stop_session_quiet(cfg) for cfg in running_cfgs))

        try:
            await self.bridge.stop_all()
            self.show_toast(_("Stopped all Android Instances"))
        except Exception as exc:
            self._show_bridge_error(_("Could Not Stop All Android Instances"), exc)
            logger.error("Host Bridge stop-all failed: %s", exc)
        finally:
            for cfg in running_cfgs:
                if row := self._rows.get(cfg.id):
                    row.set_busy(False)
        await self.probe_all_status()

    def launch_emulator_window(self, cfg: InstanceConfig) -> None:
        """Spawn an independent Emulator Window process scoped to `cfg`."""
        env = self.store.build_instance_env(cfg.id)
        launcher_bin = bundled_tool_path("waydroid-aio")
        argv = (
            [launcher_bin, "--emulator", "--instance", cfg.id]
            if launcher_bin
            else [sys.executable, sys.argv[0], "--emulator", "--instance", cfg.id]
        )
        try:
            launcher = Gio.SubprocessLauncher.new(Gio.SubprocessFlags.NONE)
            for key, value in env.items():
                launcher.setenv(key, value, True)
            proc = launcher.spawnv(argv)

            def _on_emulator_exit(subproc, res) -> None:
                try:
                    subproc.wait_finish(res)
                except Exception:
                    pass
                self._schedule_status_probe()

            proc.wait_async(None, _on_emulator_exit)
            self.show_toast(_("Opened Emulator Window for {name}").format(name=cfg.name))
        except Exception as exc:
            logger.exception("Failed launching Emulator Window for %s", cfg.id)
            self.show_toast(str(exc))

    # --- Dialogs ---

    def open_new_instance_dialog(self, clone_source: InstanceConfig | None = None) -> None:
        dialog = NewInstanceDialog(
            self.store,
            clone_source=clone_source,
            on_created=self._on_instance_created,
        )
        dialog.present(self)

    def _on_instance_created(self, cfg: InstanceConfig) -> None:
        self.refresh_instances()
        self.show_toast(
            _("Created Android Instance '{name}' (slot {slot})").format(
                name=cfg.name, slot=cfg.slot
            )
        )

    def open_instance_settings(self, cfg: InstanceConfig) -> None:
        dialog = Adw.Dialog(
            title=_("Settings — {name}").format(name=cfg.name),
            content_width=460,
            content_height=420,
        )
        tv = Adw.ToolbarView()
        hb = Adw.HeaderBar(show_end_title_buttons=False, show_start_title_buttons=False)

        cancel_btn = Gtk.Button(label=_("Cancel"))
        cancel_btn.connect("clicked", lambda *_: dialog.close())
        hb.pack_start(cancel_btn)

        save_btn = Gtk.Button(label=_("Save"))
        save_btn.add_css_class("suggested-action")
        hb.pack_end(save_btn)
        tv.add_top_bar(hb)

        page = Adw.PreferencesPage()
        group = Adw.PreferencesGroup(title=_("Android Instance Configuration"))

        name_row = Adw.EntryRow(title=_("Display Name"))
        name_row.set_text(cfg.name)
        group.add(name_row)

        preset_labels = [_("Custom"), *(label for label, _, _, _ in DISPLAY_PRESETS)]
        preset_row = Adw.ComboRow(
            title=_("Display Preset"), model=Gtk.StringList.new(preset_labels)
        )
        group.add(preset_row)

        width_row = Adw.SpinRow.new_with_range(360, 3840, 10)
        width_row.set_title(_("Width (px)"))
        width_row.set_value(cfg.width)
        group.add(width_row)

        height_row = Adw.SpinRow.new_with_range(360, 3840, 10)
        height_row.set_title(_("Height (px)"))
        height_row.set_value(cfg.height)
        group.add(height_row)

        dpi_row = Adw.SpinRow.new_with_range(120, 640, 20)
        dpi_row.set_title(_("Density (DPI)"))
        dpi_row.set_value(cfg.dpi)
        group.add(dpi_row)

        def on_preset_changed(row: Adw.ComboRow, _pspec) -> None:
            idx = int(row.get_selected())
            if idx > 0 and idx - 1 < len(DISPLAY_PRESETS):
                _lbl, pw, ph, pdpi = DISPLAY_PRESETS[idx - 1]
                width_row.set_value(pw)
                height_row.set_value(ph)
                dpi_row.set_value(pdpi)

        preset_row.connect("notify::selected", on_preset_changed)

        img_row = Adw.EntryRow(title=_("Custom Images Path (blank = Base Image Pool)"))
        img_row.set_text(cfg.images_path or "")
        browse_img_btn = Gtk.Button(
            icon_name="folder-open-symbolic",
            tooltip_text=_("Browse for Images Directory"),
            valign=Gtk.Align.CENTER,
        )
        browse_img_btn.add_css_class("flat")

        def on_browse_img(_b: Gtk.Button) -> None:
            fdlg = Gtk.FileDialog(title=_("Select Custom Images Directory"))

            def on_picked(d: Gtk.FileDialog, res) -> None:
                try:
                    gf = d.select_folder_finish(res)
                    if gf and gf.get_path():
                        img_row.set_text(gf.get_path())
                except GLib.Error:
                    return

            fdlg.select_folder(self, None, on_picked)

        browse_img_btn.connect("clicked", on_browse_img)
        img_row.add_suffix(browse_img_btn)
        group.add(img_row)
        page.add(group)

        def on_save(_btn: Gtk.Button) -> None:
            try:
                updated = self.store.update_instance(
                    cfg.id,
                    name=name_row.get_text(),
                    width=int(width_row.get_value()),
                    height=int(height_row.get_value()),
                    dpi=int(dpi_row.get_value()),
                    images_path=img_row.get_text().strip() or None,
                )
            except Exception as exc:
                self.show_toast(str(exc))
                return
            self.refresh_instances()
            self.show_toast(_("Saved settings for {name}").format(name=updated.name))
            dialog.close()

        save_btn.connect("clicked", on_save)
        tv.set_content(page)
        dialog.set_child(tv)
        dialog.present(self)

    def confirm_delete_instance(self, cfg: InstanceConfig) -> None:
        if cfg.id == "default":
            self.show_toast(_("The default Android Instance cannot be deleted."))
            return
        dialog = Adw.AlertDialog(
            heading=_("Delete '{name}'?").format(name=cfg.name),
            body=_(
                "This permanently removes this Android Instance's user data, overlays, "
                "and Input Profiles. The shared Base Image Pool is unaffected."
            ),
        )
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("delete", _("Delete"))
        dialog.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def on_response(_dlg: Adw.AlertDialog, response: str) -> None:
            if response == "delete":
                asyncio.create_task(self._delete_instance_async(cfg))

        dialog.connect("response", on_response)
        dialog.present(self)

    async def _delete_instance_async(self, cfg: InstanceConfig) -> None:
        if row := self._rows.get(cfg.id):
            row.set_busy(True, _("Deleting…"))
        is_running = self._running_map.get(cfg.id, (False, None))[0]
        if is_running or self.store.has_active_mounts(cfg.id):
            stopped = await self.stop_instance(cfg)
            if not stopped and self.store.has_active_mounts(cfg.id):
                if row := self._rows.get(cfg.id):
                    row.set_busy(False)
                self.show_toast(
                    _("Cannot delete '{name}': runtime mountpoints are still active.").format(
                        name=cfg.name
                    )
                )
                return
        try:
            try:
                await asyncio.to_thread(self.store.delete_instance, cfg.id)
            except PermissionError:
                # Root-owned overlay/container remnants require privileged Host Bridge deletion.
                await self.bridge.delete_instance(cfg)
                self.store.remove_instance_metadata(cfg.id)
            self._selected_ids.discard(cfg.id)
            self.refresh_instances()
            self.show_toast(_("Deleted Android Instance '{name}'").format(name=cfg.name))
        except Exception as exc:
            if row := self._rows.get(cfg.id):
                row.set_busy(False)
            self._show_bridge_error(_("Could Not Delete Android Instance"), exc)

    def open_backup_instance_dialog(self, cfg: InstanceConfig) -> None:
        if self._running_map.get(cfg.id, (False, None))[0] or self.store.has_active_mounts(cfg.id):
            self.show_toast(_("Stop '{name}' before creating a backup.").format(name=cfg.name))
            return
        dialog = Gtk.FileDialog(
            title=_("Back Up '{name}'").format(name=cfg.name),
            initial_name=f"{cfg.id}-backup.tar.gz",
        )

        def on_saved(dlg: Gtk.FileDialog, res) -> None:
            try:
                gfile = dlg.save_finish(res)
                if not gfile or not gfile.get_path():
                    return
                dest = Path(gfile.get_path())
            except GLib.Error:
                return
            asyncio.create_task(self._backup_instance_async(cfg, dest))

        dialog.save(self, None, on_saved)

    async def _backup_instance_async(self, cfg: InstanceConfig, dest: Path) -> None:
        if row := self._rows.get(cfg.id):
            row.set_busy(True, _("Backing up…"))
        self.show_toast(_("Backing up '{name}'…").format(name=cfg.name))
        try:
            out = await asyncio.to_thread(self.store.export_instance_backup, cfg.id, dest)
            self.show_toast(_("Saved backup to {name}").format(name=out.name))
        except Exception as exc:
            self.show_toast(_("Backup failed: {err}").format(err=exc))
        finally:
            if row := self._rows.get(cfg.id):
                row.set_busy(False)

    def open_restore_backup_dialog(self) -> None:
        dialog = Gtk.FileDialog(title=_("Restore Android Instance Backup"))

        def on_opened(dlg: Gtk.FileDialog, res) -> None:
            try:
                gfile = dlg.open_finish(res)
                if not gfile or not gfile.get_path():
                    return
                archive = Path(gfile.get_path())
            except GLib.Error:
                return
            asyncio.create_task(self._restore_backup_async(archive))

        dialog.open(self, None, on_opened)

    async def _restore_backup_async(self, archive: Path) -> None:
        self.show_toast(_("Restoring backup {name}…").format(name=archive.name))
        try:
            restored = await asyncio.to_thread(self.store.import_instance_backup, archive)
            self.refresh_instances()
            self.show_toast(
                _("Restored Android Instance '{name}' (slot {slot})").format(
                    name=restored.name, slot=restored.slot
                )
            )
        except Exception as exc:
            self.show_toast(_("Restore failed: {err}").format(err=exc))

    def open_gsf_dialog(self, cfg: InstanceConfig | None = None) -> None:
        target = cfg
        if target is None:
            instances = self.store.list_instances()
            for inst in instances:
                if inst.id in self._selected_ids:
                    target = inst
                    break
            if target is None and instances:
                target = instances[0]
        if target is None:
            self.show_toast(_("No Android Instance available"))
            return
        service = InstanceService(instance_id=target.id, slot=target.slot)
        all_instances = [
            (f"{cfg.name} (slot {cfg.slot})", InstanceService(instance_id=cfg.id, slot=cfg.slot))
            for cfg in self.store.list_instances()
        ]
        dialog = GsfDialog(self, service, instances=all_instances)
        dialog.present(self)

    def handle_open_files(self, paths: list[Path]) -> None:
        """Handle App Package files opened via CLI or desktop file association."""
        from waydroid_aio.core.xapk_service import is_supported_package

        packages = [p for p in paths if is_supported_package(p) and p.is_file()]
        if not packages:
            self.show_toast(_("Unsupported file type. Open .apk, .apks, .apkm, or .xapk files."))
            return

        if not getattr(self, "_initial_probe_done", False):
            pending = getattr(self, "_pending_open_packages", None)
            if pending is None:
                self._pending_open_packages = []
                pending = self._pending_open_packages
            pending.extend(packages)
            self.show_toast(_("Checking running Android Instances before installing…"))
            self._schedule_status_probe()
            return

        self._dispatch_open_packages(packages)

    def _dispatch_open_packages(self, packages: list[Path]) -> None:
        from waydroid_aio.core.xapk_service import install_app_package

        running = [
            (cfg, ip)
            for cfg in self.store.list_instances()
            for is_run, ip in [self._running_map.get(cfg.id, (False, None))]
            if is_run and ip
        ]
        if not running:
            instances = self.store.list_instances()
            names = ", ".join(p.name for p in packages)
            if not instances:
                self.show_toast(
                    _("Create and start an Android Instance first, then install: {names}").format(
                        names=names
                    )
                )
                return
            target_cfg = instances[0]
            dialog = Adw.AlertDialog(
                heading=_("No Running Android Instance"),
                body=_("Start '{name}' to install {pkgs}?").format(
                    name=target_cfg.name, pkgs=names
                ),
            )
            dialog.add_response("cancel", _("Cancel"))
            dialog.add_response("start", _("Start & Install"))
            dialog.set_response_appearance("start", Adw.ResponseAppearance.SUGGESTED)
            dialog.set_default_response("start")
            dialog.set_close_response("cancel")

            def on_start_response(_dlg: Adw.AlertDialog, response: str) -> None:
                if response == "start":
                    self._launch_emulator_with_packages(target_cfg, packages)

            dialog.connect("response", on_start_response)
            dialog.present(self)
            return

        async def _install_all(serial: str, inst_name: str) -> None:
            for pkg in packages:
                self.show_toast(
                    _("Installing {pkg} onto {inst}…").format(pkg=pkg.name, inst=inst_name)
                )
                try:
                    await install_app_package(serial, pkg)
                    self.show_toast(
                        _("Installed {pkg} onto {inst}").format(pkg=pkg.name, inst=inst_name)
                    )
                except Exception as exc:
                    self.show_toast(
                        _("Install failed ({pkg}): {err}").format(pkg=pkg.name, err=exc)
                    )

        if len(running) == 1:
            cfg, ip = running[0]
            asyncio.create_task(_install_all(f"{ip}:5555", cfg.name))
            return

        # Multiple running instances: let user choose target via Adw.AlertDialog
        names = ", ".join(p.name for p in packages)
        dialog = Adw.AlertDialog(
            heading=_("Install App Package"),
            body=_("Choose which running Android Instance should receive: {names}").format(
                names=names
            ),
        )
        dialog.add_response("cancel", _("Cancel"))
        for cfg, _ip in running:
            dialog.add_response(cfg.id, cfg.name)
        dialog.set_close_response("cancel")

        def on_response(_dlg: Adw.AlertDialog, response: str) -> None:
            for cfg, ip in running:
                if cfg.id == response:
                    asyncio.create_task(_install_all(f"{ip}:5555", cfg.name))
                    break

        dialog.connect("response", on_response)
        dialog.present(self)

    def _launch_emulator_with_packages(self, cfg: InstanceConfig, packages: list[Path]) -> None:
        """Start a stopped Android Instance and pass queued App Packages to its Emulator Window."""
        from waydroid_aio.entrypoint import clean_owned_graphics_env

        launcher_bin = bundled_tool_path("waydroid-aio")
        base_argv = [launcher_bin] if launcher_bin else [sys.executable, sys.argv[0]]
        argv = [*base_argv, "--instance", cfg.id, *(str(p) for p in packages)]
        try:
            launcher = Gio.SubprocessLauncher.new(Gio.SubprocessFlags.NONE)
            clean_env = clean_owned_graphics_env()
            launcher.set_environ([f"{k}={v}" for k, v in clean_env.items()])
            launcher.spawnv(argv)
            self.show_toast(_("Starting '{name}' to install App Packages…").format(name=cfg.name))
        except Exception as exc:
            self.show_toast(_("Could not launch '{name}': {err}").format(name=cfg.name, err=exc))

    def _on_tab_changed(self, stack: Adw.ViewStack, _pspec) -> None:
        visible = stack.get_visible_child_name()
        searchable = visible in ("instances", "extensions")
        self.search_bar.set_key_capture_widget(self if searchable else None)
        if visible == "extensions":
            self.search_entry.set_placeholder_text(_("Search Extensions…"))
            self.extension_view.set_search_query(self.search_entry.get_text())
        elif visible == "instances":
            self.search_entry.set_placeholder_text(_("Search Android Instances…"))
            self._search_text = self.search_entry.get_text().strip().casefold()
            self.refresh_instances(refresh_extensions=False)
        elif self.search_toggle.get_active():
            self.search_toggle.set_active(False)

    def open_diagnostics(self) -> None:
        dialog = DiagnosticsDialog(self, aio_home=self.store.aio_home)
        dialog.present(self)

    def open_shortcuts_dialog(self) -> None:
        if hasattr(Adw, "ShortcutsDialog"):
            dialog = Adw.ShortcutsDialog()
            sec_mgr = Adw.ShortcutsSection(title=_("Instance Manager"))
            for title, accel in (
                (_("New Android Instance"), "<Control>n"),
                (_("Refresh Status"), "F5"),
                (_("Open Diagnostics"), "<Control><Shift>d"),
                (_("Keyboard Shortcuts"), "<Control>question"),
            ):
                sec_mgr.add(Adw.ShortcutsItem(title=title, accelerator=accel))
            dialog.add(sec_mgr)
            sec_emu = Adw.ShortcutsSection(title=_("Emulator Window"))
            for title, accel in (
                (_("Key Mapping"), "F1"),
                (_("Screenshot"), "F9"),
                (_("Start / Stop Screen Recording"), "<Shift>F9"),
                (_("Toggle Fullscreen"), "F11"),
                (_("Toggle Control Hints"), "F12"),
                (_("Toggle Mini Mode"), "<Alt>g"),
                (_("Volume"), "<Control>0"),
            ):
                sec_emu.add(Adw.ShortcutsItem(title=title, accelerator=accel))
            dialog.add(sec_emu)
            dialog.present(self)
        else:
            self.show_toast(
                _(
                    "Shortcuts: Ctrl+N New, F5 Refresh, F11 Fullscreen, F9 Screenshot, Shift+F9 Record"
                )
            )

    def open_about_dialog(self) -> None:
        about = Adw.AboutDialog(
            application_name=_("Waydroid AIO"),
            application_icon=APP_ID,
            version=VERSION,
            comments=_(
                "Pure-Libadwaita multi-instance Android gaming and app environment for Linux."
            ),
            license_type=Gtk.License.GPL_3_0,
        )
        about.present(self)

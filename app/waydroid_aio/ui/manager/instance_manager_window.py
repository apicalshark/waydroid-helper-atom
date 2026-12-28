"""Pure-Libadwaita InstanceManagerWindow (zero pkexec on startup, zero custom CSS)."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
from gettext import gettext as _
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk

from waydroid_aio.build_features import APP_ID, VERSION
from waydroid_aio.core.atomic_fs import atomic_write_json, backup_corrupt_file, locked_update
from waydroid_aio.core.bridge_client import BridgeClient, BridgeError
from waydroid_aio.core.diagnostics_service import detect_binder_support
from waydroid_aio.core.gsf_service import GsfTarget
from waydroid_aio.core.host import bundled_tool_path, host_data_dir
from waydroid_aio.core.instance_service import InstanceService, SessionState
from waydroid_aio.core.instance_store import (
    InstanceConfig,
    InstanceOperationCancelled,
    InstanceStore,
)
from waydroid_aio.core.log import logger
from waydroid_aio.core.sync_bus import SyncBus
from waydroid_aio.core.transfer_controller import SingleFlightTransferController
from waydroid_aio.ui.a11y import set_accessible_label
from waydroid_aio.ui.diagnostics_dialog import DiagnosticsDialog
from waydroid_aio.ui.dialogs import present_toast
from waydroid_aio.ui.shortcuts import (
    MANAGER_SHORTCUTS,
    present_shortcuts_dialog,
    register_window_accelerators,
)

from .base_image_dialog import BaseImageDialog
from .extension_view import ExtensionView
from .gsf_dialog import GsfDialog
from .instance_row import InstanceRow
from .new_instance_dialog import NewInstanceDialog
from .setup_wizard_dialog import SetupWizardDialog, SetupWizardOutcome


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
        self._busy_tokens: dict[str, str] = {}
        self._selected_ids: set[str] = set()
        self._search_text: str = ""
        self._tab_search_queries: dict[str, str] = {"instances": "", "extensions": ""}
        self._syncing_search_entry: bool = False
        self._active_tab_name: str = "instances"
        self._probing_status: bool = False
        self._probe_gen: int = 0
        self._status_poll_id: int = 0
        self._banner_states: dict[str, tuple[int, str, str, object]] = {}
        self._active_banner_key: str | None = None
        self._archive_cancel_event: threading.Event | None = None
        self._transfer_controller = SingleFlightTransferController()
        self._actions: dict[str, Gio.SimpleAction] = {}
        self._sync_bus = SyncBus(
            instance_id="manager",
            slot=-1,
            instance_name="Instance Manager",
            role="manager",
        )
        self._boss_hidden: bool = False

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
        updates: dict[str, object] = {"window_maximized": bool(self.is_maximized())}
        if w >= 480 and h >= 360:
            updates["window_width"] = int(w)
            updates["window_height"] = int(h)
        self._write_prefs(updates)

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

    def _write_prefs(self, updates: dict[str, object]) -> None:
        try:
            with locked_update(self._prefs_path):
                prefs = self._read_prefs()
                prefs.update(updates)
                atomic_write_json(self._prefs_path, prefs)
        except OSError as exc:
            logger.warning("Could not persist manager preferences %s: %s", list(updates), exc)

    def _write_pref(self, key: str, value: object) -> None:
        self._write_prefs({key: value})

    # --- Actions ---

    def _install_actions(self) -> None:
        group = Gio.SimpleActionGroup()
        for name, cb in (
            ("new-instance", lambda *_: self.open_new_instance_dialog()),
            ("restore-backup", lambda *_: self.open_restore_backup_dialog()),
            ("select-all", lambda *_: self._select_all_instances()),
            ("clear-selection", lambda *_: self._clear_selection()),
            ("batch-start", lambda *_: asyncio.create_task(self.batch_start_selected())),
            ("batch-stop", lambda *_: asyncio.create_task(self.batch_stop_selected())),
            ("batch-delete", lambda *_: self.confirm_batch_delete_selected()),
            ("stop-all", lambda *_: asyncio.create_task(self.stop_all_running())),
            ("arrange-windows", lambda *_: self.open_arrange_windows_dialog()),
            ("boss-key", lambda *_: self.toggle_boss_key()),
            ("restore-synced-windows", lambda *_: self.restore_synced_windows()),
            ("download-images", lambda *_: self.open_base_image_dialog()),
            ("refresh", lambda *_: asyncio.create_task(self.probe_all_status())),
            ("search", lambda *_: self._toggle_search()),
            ("toggle-search", lambda *_: self._toggle_search()),
            ("retrieve-gsf", lambda *_: self.open_gsf_dialog()),
            ("setup-wizard", lambda *_: self.open_setup_wizard()),
            ("diagnostics", lambda *_: self.open_diagnostics()),
            ("shortcuts", lambda *_: self.open_shortcuts_dialog()),
            ("about", lambda *_: self.open_about_dialog()),
        ):
            act = Gio.SimpleAction.new(name, None)
            act.connect("activate", cb)
            group.add_action(act)
            self._actions[name] = act
        self.insert_action_group("manager", group)

        register_window_accelerators(self.get_application(), MANAGER_SHORTCUTS)

    def _toggle_search(self) -> None:
        if hasattr(self, "search_toggle") and self.search_toggle.get_visible():
            next_state = not self.search_toggle.get_active()
            self.search_toggle.set_active(next_state)
            if next_state and hasattr(self, "search_entry"):
                self.search_entry.grab_focus()

    # --- Authoritative per-instance busy state ---

    def _set_instance_busy(self, instance_id: str, label: str | None) -> None:
        if label:
            self._busy_tokens[instance_id] = label
        else:
            self._busy_tokens.pop(instance_id, None)
        row = self._rows.get(instance_id)
        if row is not None:
            row.set_busy(bool(label), label)
        self._update_batch_button()

    def _is_instance_busy(self, instance_id: str) -> bool:
        return instance_id in self._busy_tokens

    # --- UI construction ---

    def _build_ui(self) -> None:
        self.toast_overlay = Adw.ToastOverlay()
        toolbar_view = Adw.ToolbarView()

        # Standard GNOME HIG Adw.HeaderBar with wide ViewSwitcher and narrow WindowTitle fallback
        header = Adw.HeaderBar()
        self.view_stack = Adw.ViewStack()

        self._header_title_stack = Gtk.Stack()
        self._view_switcher = Adw.ViewSwitcher(
            stack=self.view_stack,
            policy=Adw.ViewSwitcherPolicy.WIDE,
        )
        self._narrow_title = Adw.WindowTitle(
            title=_("Waydroid AIO"),
            subtitle=_("Instance Manager"),
        )
        self._header_title_stack.add_named(self._view_switcher, "wide")
        self._header_title_stack.add_named(self._narrow_title, "narrow")
        self._header_title_stack.set_visible_child_name("wide")
        header.set_title_widget(self._header_title_stack)

        new_btn = Gtk.Button(
            icon_name="list-add-symbolic",
            tooltip_text=_("New Android Instance (Ctrl+N)"),
        )
        new_btn.add_css_class("suggested-action")
        new_btn.set_action_name("manager.new-instance")
        set_accessible_label(new_btn, _("New Android Instance"))
        header.pack_start(new_btn)

        self.search_toggle = Gtk.ToggleButton(
            icon_name="system-search-symbolic",
            tooltip_text=_("Search (Ctrl+F)"),
        )
        set_accessible_label(self.search_toggle, _("Search Android Instances"))
        header.pack_start(self.search_toggle)

        # Native Gio.Menu primary menu (no classic desktop menubars or manual Gtk.Popover)
        primary_menu = Gio.Menu()
        inst_section = Gio.Menu()
        inst_section.append(_("New Android Instance…"), "manager.new-instance")
        inst_section.append(_("Restore Backup…"), "manager.restore-backup")
        inst_section.append(_("Base Image Pool…"), "manager.download-images")
        primary_menu.append_section(None, inst_section)

        sel_section = Gio.Menu()
        sel_section.append(_("Select All Instances"), "manager.select-all")
        sel_section.append(_("Clear Selection"), "manager.clear-selection")
        sel_section.append(_("Stop All Running"), "manager.stop-all")
        sel_section.append(_("Arrange Emulator Windows…"), "manager.arrange-windows")
        sel_section.append(_("Boss Key (Hide / Restore Windows)"), "manager.boss-key")
        sel_section.append(_("Restore Synced Windows"), "manager.restore-synced-windows")
        sel_section.append(_("Refresh Status"), "manager.refresh")
        primary_menu.append_section(None, sel_section)

        tools_section = Gio.Menu()
        tools_section.append(_("Retrieve GSF ID…"), "manager.retrieve-gsf")
        tools_section.append(_("Setup Wizard…"), "manager.setup-wizard")
        tools_section.append(_("Diagnostics…"), "manager.diagnostics")
        primary_menu.append_section(None, tools_section)

        app_section = Gio.Menu()
        app_section.append(_("Keyboard Shortcuts"), "manager.shortcuts")
        app_section.append(_("About Waydroid AIO"), "manager.about")
        primary_menu.append_section(None, app_section)

        menu_btn = Gtk.MenuButton(
            icon_name="open-menu-symbolic",
            tooltip_text=_("Main Menu"),
            primary=True,
            menu_model=primary_menu,
        )
        set_accessible_label(menu_btn, _("Main Menu"))
        header.pack_end(menu_btn)

        toolbar_view.add_top_bar(header)

        # Search bar below header
        self.search_entry = Gtk.SearchEntry(
            placeholder_text=_("Search Android Instances…"),
            hexpand=True,
        )
        set_accessible_label(self.search_entry, _("Search Android Instances"))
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

        # Single prioritized Adw.Banner queue (priority: binder_banner > missing_image > selinux)
        self.priority_banner = Adw.Banner(revealed=False)
        self.priority_banner.connect("button-clicked", self._on_priority_banner_clicked)
        toolbar_view.add_top_bar(self.priority_banner)

        self._refresh_binder_banner()
        if not self.store.has_base_images():
            self._set_banner(
                "missing_image",
                priority=60,
                title=_("Base Image Pool is empty — download or import Android images to start."),
                button_label=_("Download Images"),
                callback=self.open_base_image_dialog,
            )
        if self._should_show_selinux_banner():
            self._set_banner(
                "selinux",
                priority=30,
                title=_(
                    "SELinux is Enforcing — allow binder permissions to prevent Android boot hangs."
                ),
                button_label=_("View Fix"),
                callback=self.open_selinux_binder_dialog,
            )

        # Inline backup / restore progress revealer with Cancel
        self._archive_revealer = Gtk.Revealer(reveal_child=False)
        archive_box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=8,
            margin_top=6,
            margin_bottom=6,
            margin_start=12,
            margin_end=12,
        )
        self._archive_progress = Gtk.ProgressBar(
            show_text=True,
            hexpand=True,
            valign=Gtk.Align.CENTER,
        )
        set_accessible_label(self._archive_progress, _("Backup or Restore Progress"))
        self._archive_cancel_btn = Gtk.Button(label=_("Cancel"), valign=Gtk.Align.CENTER)
        self._archive_cancel_btn.connect("clicked", self._on_cancel_archive)
        archive_box.append(self._archive_progress)
        archive_box.append(self._archive_cancel_btn)
        self._archive_revealer.set_child(archive_box)
        toolbar_view.add_top_bar(self._archive_revealer)

        # Page 1: Instances
        instances_page = self._build_instances_page()
        page_inst = self.view_stack.add_titled(instances_page, "instances", _("Instances"))
        page_inst.set_icon_name("computer-symbolic")

        # Page 2: Extensions
        self.extension_view = ExtensionView(
            self.store,
            self.bridge,
            on_toast=self.show_toast,
            on_bwrap_status=self._on_bwrap_status_changed,
        )
        page_ext = self.view_stack.add_titled(self.extension_view, "extensions", _("Extensions"))
        page_ext.set_icon_name("application-x-addon-symbolic")

        # Page 3: Base Image Pool
        pool_page = self._build_image_pool_page()
        page_pool = self.view_stack.add_titled(pool_page, "pool", _("Base Image Pool"))
        page_pool.set_icon_name("drive-harddisk-symbolic")

        # Contextual bottom batch selection bar (action-driven, tab-scoped to "instances")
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

        # Adaptive bottom view switcher bar for narrow widths + WindowTitle fallback
        self.switcher_bar = Adw.ViewSwitcherBar(stack=self.view_stack, reveal=False)
        toolbar_view.add_bottom_bar(self.switcher_bar)
        narrow = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 680sp"))
        narrow.add_setter(self.switcher_bar, "reveal", True)
        narrow.add_setter(self._header_title_stack, "visible-child-name", "narrow")
        self.add_breakpoint(narrow)

        toolbar_view.set_content(self.view_stack)
        self.toast_overlay.set_child(toolbar_view)
        self.set_content(self.toast_overlay)
        self._refresh_image_pool_ui()

    def _set_banner(
        self,
        key: str,
        *,
        priority: int,
        title: str,
        button_label: str,
        callback: object,
    ) -> None:
        self._banner_states[key] = (priority, title, button_label, callback)
        self._sync_priority_banner()

    def _clear_banner(self, key: str) -> None:
        if key in self._banner_states:
            del self._banner_states[key]
            self._sync_priority_banner()

    def _sync_priority_banner(self) -> None:
        if not self._banner_states:
            self._active_banner_key = None
            self.priority_banner.set_revealed(False)
            return
        best_key, (_prio, title, btn_label, _cb) = max(
            self._banner_states.items(), key=lambda kv: kv[1][0]
        )
        self._active_banner_key = best_key
        self.priority_banner.set_title(title)
        self.priority_banner.set_button_label(btn_label)
        self.priority_banner.set_revealed(True)

    def _refresh_binder_banner(self) -> None:
        binder_present, _detail = detect_binder_support()
        if binder_present:
            self._clear_banner("binder_banner")
        else:
            self._set_banner(
                "binder_banner",
                priority=100,
                title=_(
                    "Linux binder kernel support was not detected — Android Instances require binder_linux."
                ),
                button_label=_("Diagnostics"),
                callback=self.open_diagnostics,
            )

    def _on_priority_banner_clicked(self, _banner: Adw.Banner) -> None:
        if self._active_banner_key and self._active_banner_key in self._banner_states:
            cb = self._banner_states[self._active_banner_key][3]
            if callable(cb):
                cb()

    def _on_bwrap_status_changed(self, available: bool, detail: str) -> None:
        if available:
            self._clear_banner("bwrap")
            return
        self._set_banner(
            "bwrap",
            priority=45,
            title=_(
                "Bubblewrap (bwrap) sandbox unavailable ({detail}) — extension builds are disabled."
            ).format(detail=detail or _("not found")),
            button_label=_("Re-check"),
            callback=lambda: asyncio.create_task(self.extension_view._recheck_bwrap_async()),
        )

    def handle_select_tab(self, tab_name: str) -> None:
        """Select a top-level Instance Manager tab (`instances`, `extensions`, or `pool`)."""
        normalized = (tab_name or "").strip().lower()
        if normalized in ("instances", "extensions", "pool") and hasattr(self, "view_stack"):
            self.view_stack.set_visible_child_name(normalized)

    def _on_cancel_archive(self, _btn: Gtk.Button) -> None:
        if self._archive_cancel_event is not None:
            self._archive_cancel_event.set()
        self._transfer_controller.cancel()
        self._archive_progress.set_text(_("Cancelling…"))

    def _select_all_instances(self) -> None:
        visible_ids = {iid for iid, row in self._rows.items() if row.get_visible()}
        self._selected_ids = visible_ids
        for iid, row in self._rows.items():
            row.set_selected(iid in visible_ids, notify=False)
        self._update_batch_button()

    def _clear_selection(self) -> None:
        self._selected_ids.clear()
        for row in self._rows.values():
            row.set_selected(False, notify=False)
        self._update_batch_button()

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

        # Compact action bar (single batch bar lives at the bottom; keep top bar clean)
        action_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)

        self.stop_all_btn = Gtk.Button(label=_("Stop All"))
        self.stop_all_btn.set_action_name("manager.stop-all")
        action_bar.append(self.stop_all_btn)

        self._status_filter = "all"
        self._status_filter_dd = Gtk.DropDown(
            model=Gtk.StringList.new([_("All"), _("Running"), _("Stopped")]),
            tooltip_text=_("Filter by status"),
        )
        self._status_filter_dd.connect("notify::selected", self._on_filter_or_sort_changed)
        action_bar.append(self._status_filter_dd)

        self._sort_mode = "slot"
        self._sort_dd = Gtk.DropDown(
            model=Gtk.StringList.new([_("Sort: Slot"), _("Sort: Name"), _("Sort: Status")]),
            tooltip_text=_("Sort Android Instances"),
        )
        self._sort_dd.connect("notify::selected", self._on_filter_or_sort_changed)
        action_bar.append(self._sort_dd)

        self._stagger_spin = Gtk.SpinButton.new_with_range(0.0, 10.0, 0.5)
        self._stagger_spin.set_digits(1)
        raw_stagger = self._read_prefs().get("batch_stagger_sec", 0.0)
        self._stagger_spin.set_value(
            float(raw_stagger) if isinstance(raw_stagger, (int, float, str)) else 0.0
        )
        self._stagger_spin.set_tooltip_text(_("Batch launch stagger delay (seconds)"))
        set_accessible_label(self._stagger_spin, _("Batch launch stagger delay in seconds"))
        self._stagger_spin.connect(
            "value-changed",
            lambda sb: self._write_pref("batch_stagger_sec", round(sb.get_value(), 1)),
        )
        action_bar.append(self._stagger_spin)

        spacer = Gtk.Box(hexpand=True)
        action_bar.append(spacer)

        self.disk_free_label = Gtk.Label(valign=Gtk.Align.CENTER)
        self.disk_free_label.add_css_class("dimmed")
        self.disk_free_label.add_css_class("caption")
        action_bar.append(self.disk_free_label)

        self.pool_summary = Gtk.Label(valign=Gtk.Align.CENTER)
        self.pool_summary.add_css_class("dimmed")
        self.pool_summary.add_css_class("caption")
        action_bar.append(self.pool_summary)

        content_box.append(action_bar)

        # Instances boxed list
        self.instances_group = Adw.PreferencesGroup(title=_("Android Instances"))
        content_box.append(self.instances_group)

        # Empty search/filter state with Reset Filters recovery action
        self.empty_status = Adw.StatusPage(
            icon_name="system-search-symbolic",
            title=_("No Matching Android Instances"),
            description=_("Try a different search query or reset active filters."),
            visible=False,
        )
        self._reset_filters_btn = Gtk.Button(
            label=_("Reset Filters"),
            halign=Gtk.Align.CENTER,
            visible=False,
        )
        self._reset_filters_btn.add_css_class("pill")
        self._reset_filters_btn.connect("clicked", lambda *_: self._reset_instance_filters())
        self.empty_status.set_child(self._reset_filters_btn)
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
        raw_size = info["total_size"]
        total_mb = (int(raw_size) if isinstance(raw_size, (int, float, str)) else 0) / (1024 * 1024)
        size_str = f"{total_mb / 1024:.2f} GB" if total_mb >= 1024 else f"{total_mb:.0f} MB"
        variant = str(info["variant"])

        if ready:
            self._clear_banner("missing_image")
            self.pool_summary.set_label(
                _("Base Image Pool: {variant} ({size})").format(variant=variant, size=size_str)
            )
            self.pool_detail_row.set_subtitle(_("Ready (system.img + vendor.img)"))
            self.pool_variant_row.set_subtitle(f"{variant} · {size_str}")
        else:
            self._set_banner(
                "missing_image",
                priority=60,
                title=_("Base Image Pool is empty — download or import Android images to start."),
                button_label=_("Download Images"),
                callback=self.open_base_image_dialog,
            )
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
        on_complete_extra: object | None = None,
    ) -> None:
        def _on_done() -> None:
            self._on_base_images_updated()
            if callable(on_complete_extra):
                on_complete_extra()

        dialog = BaseImageDialog(
            self,
            self.store,
            bridge=self.bridge,
            target_instance=target_instance,
            reason=reason,
            on_complete=_on_done,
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
        cmd_scroll = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            vscrollbar_policy=Gtk.PolicyType.AUTOMATIC,
            min_content_height=96,
            max_content_height=180,
            propagate_natural_height=True,
            hexpand=True,
        )
        cmd_buf = Gtk.TextBuffer()
        cmd_buf.set_text(fix_cmd)
        cmd_view = Gtk.TextView(
            buffer=cmd_buf,
            editable=False,
            cursor_visible=False,
            monospace=True,
            wrap_mode=Gtk.WrapMode.WORD_CHAR,
            accepts_tab=False,
            margin_top=8,
            margin_bottom=8,
            margin_start=10,
            margin_end=10,
        )
        cmd_scroll.set_child(cmd_view)
        cmd_frame.set_child(cmd_scroll)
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
            self._clear_banner("selinux")
            dialog.close()

        dismiss_btn.connect("clicked", on_dismiss)
        btn_row.append(dismiss_btn)

        body.append(btn_row)
        body_scroll = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            vscrollbar_policy=Gtk.PolicyType.AUTOMATIC,
            propagate_natural_height=True,
        )
        body_scroll.set_child(body)
        tv.set_content(body_scroll)
        dialog.set_child(tv)
        dialog.present(self)

    # --- Toast & search ---

    def show_toast(self, message: str) -> None:
        present_toast(self.toast_overlay, message)

    def _on_search_changed(self, entry: Gtk.SearchEntry) -> None:
        if self._syncing_search_entry:
            return
        query = entry.get_text()
        active_tab = (
            self.view_stack.get_visible_child_name() if hasattr(self, "view_stack") else "instances"
        )
        if active_tab == "extensions":
            self._tab_search_queries["extensions"] = query
            self.extension_view.set_search_query(query)
            return
        self._tab_search_queries["instances"] = query
        self._search_text = query.strip().casefold()
        self._apply_search_filter()

    def _reset_instance_filters(self) -> None:
        self._search_text = ""
        self._tab_search_queries["instances"] = ""
        self._status_filter = "all"
        if hasattr(self, "_status_filter_dd"):
            self._status_filter_dd.set_selected(0)
        if hasattr(self, "search_entry") and (
            not hasattr(self, "view_stack")
            or self.view_stack.get_visible_child_name() == "instances"
        ):
            self._syncing_search_entry = True
            try:
                self.search_entry.set_text("")
            finally:
                self._syncing_search_entry = False
        self._apply_search_filter()

    def _on_filter_or_sort_changed(self, *_args) -> None:
        filter_modes = ("all", "running", "stopped")
        sort_modes = ("slot", "name", "status")
        f_idx = self._status_filter_dd.get_selected()
        s_idx = self._sort_dd.get_selected()
        self._status_filter = filter_modes[f_idx] if 0 <= f_idx < len(filter_modes) else "all"
        new_sort = sort_modes[s_idx] if 0 <= s_idx < len(sort_modes) else "slot"
        if new_sort != self._sort_mode:
            self._sort_mode = new_sort
            self.refresh_instances(refresh_extensions=False)
        else:
            self._apply_search_filter()

    def _apply_search_filter(self) -> None:
        """Filter mounted InstanceRow widgets in place without rebuilding them."""
        visible_count = 0
        status_filter = getattr(self, "_status_filter", "all")
        for row in self._rows.values():
            cfg = row.config
            is_running = self._running_map.get(cfg.id, (False, None))[0]
            status_ok = (
                status_filter == "all"
                or (status_filter == "running" and is_running)
                or (status_filter == "stopped" and not is_running)
            )
            matches = status_ok and (
                not self._search_text
                or self._search_text in cfg.name.casefold()
                or self._search_text in cfg.id.casefold()
            )
            row.set_visible(matches)
            if matches:
                visible_count += 1
            elif cfg.id in self._selected_ids:
                self._selected_ids.discard(cfg.id)
                row.set_selected(False, notify=False)
        self.instances_group.set_visible(visible_count > 0)
        self.empty_status.set_visible(visible_count == 0)
        filters_active = bool(self._search_text) or status_filter != "all"
        if hasattr(self, "_reset_filters_btn"):
            self._reset_filters_btn.set_visible(filters_active and visible_count == 0)
        if visible_count == 0:
            if filters_active:
                self.empty_status.set_title(_("No Matching Android Instances"))
                self.empty_status.set_description(
                    _("No Android Instances match the active search or status filter.")
                )
            else:
                self.empty_status.set_title(_("No Android Instances"))
                self.empty_status.set_description(
                    _("Create a new Android Instance to get started.")
                )
        self._update_batch_button()

    # --- Instance list ---

    def _sorted_instances(self, instances: list[InstanceConfig]) -> list[InstanceConfig]:
        mode = getattr(self, "_sort_mode", "slot")
        if mode == "name":
            return sorted(instances, key=lambda c: (c.name.casefold(), c.slot))
        if mode == "status":
            return sorted(
                instances,
                key=lambda c: (not self._running_map.get(c.id, (False, None))[0], c.slot),
            )
        return sorted(instances, key=lambda c: c.slot)

    def refresh_instances(self, *, refresh_extensions: bool = True) -> None:
        for old_row in list(self._rows.values()):
            self.instances_group.remove(old_row)
        self._rows.clear()

        instances = self._sorted_instances(self.store.list_instances())
        valid_ids = {cfg.id for cfg in instances}
        self._selected_ids.intersection_update(valid_ids)

        for cfg in instances:
            running, ip = self._running_map.get(cfg.id, (False, None))

            def _start_one(c: InstanceConfig) -> None:
                asyncio.create_task(self.start_instances([c]))

            def _stop_one(c: InstanceConfig) -> None:
                asyncio.create_task(self.stop_instance(c))

            row = InstanceRow(
                cfg,
                running=running,
                ip_address=ip,
                on_start=_start_one,
                on_stop=_stop_one,
                on_open_window=self.launch_emulator_window,
                on_settings=self.open_instance_settings,
                on_clone=lambda c: self.open_new_instance_dialog(clone_source=c),
                on_delete=self.confirm_delete_instance,
                on_backup=self.open_backup_instance_dialog,
                on_reset=self.confirm_reset_instance,
                on_export_shortcut=self.export_instance_shortcut,
                on_select_changed=self._on_row_select_changed,
            )
            row.set_selected(cfg.id in self._selected_ids, notify=False)
            if busy_label := self._busy_tokens.get(cfg.id):
                row.set_busy(True, busy_label)
            self._rows[cfg.id] = row
            self.instances_group.add(row)

        self._apply_search_filter()
        self._update_batch_button()
        try:
            asyncio.create_task(self._refresh_storage_usage_async(instances))
        except RuntimeError:
            pass
        if refresh_extensions:
            self.extension_view.refresh_instances()

    async def _refresh_storage_usage_async(self, instances: list[InstanceConfig]) -> None:
        import shutil

        try:
            usage = await asyncio.to_thread(shutil.disk_usage, self.store.aio_home)
            free_gb = usage.free / (1024**3)
            if hasattr(self, "disk_free_label"):
                self.disk_free_label.set_label(_("{gb:.1f} GB free").format(gb=free_gb))
        except OSError:
            pass

        for cfg in instances:
            if cfg.id not in self._rows:
                continue
            try:
                bytes_used = await self.store.get_instance_disk_usage_async(cfg.id)
                if bytes_used >= 1024**3:
                    lbl = f"{bytes_used / (1024**3):.1f} GB"
                elif bytes_used >= 1024**2:
                    lbl = f"{bytes_used / (1024**2):.0f} MB"
                else:
                    lbl = f"{max(1, bytes_used // 1024)} KB"
                if row := self._rows.get(cfg.id):
                    row.set_disk_usage_label(lbl)
            except Exception:
                pass

    def export_instance_shortcut(self, cfg: InstanceConfig) -> None:
        import re
        import shlex
        import sys

        from waydroid_aio.core.atomic_fs import atomic_write_text
        from waydroid_aio.core.host import bundled_tool_path

        try:
            target_dir = host_data_dir() / "applications"
            target_dir.mkdir(parents=True, exist_ok=True)
            safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", cfg.id.strip() or "default")
            appimage_bin = os.environ.get("APPIMAGE", "").strip()
            launcher_bin = appimage_bin or bundled_tool_path("waydroid-aio")
            if launcher_bin:
                exec_cmd = (
                    f"{shlex.quote(launcher_bin)} --emulator --instance {shlex.quote(cfg.id)}"
                )
            else:
                exec_cmd = (
                    f"{shlex.quote(sys.executable)} -m waydroid_aio.entrypoint "
                    f"--emulator --instance {shlex.quote(cfg.id)}"
                )
            desktop_file = target_dir / f"waydroid-aio-instance-{safe_id}.desktop"
            content = (
                "[Desktop Entry]\n"
                "Type=Application\n"
                f"Name={cfg.name} (Waydroid AIO)\n"
                f"Comment=Launch Android Instance {cfg.name}\n"
                f"Exec={exec_cmd}\n"
                "Icon=io.github.waydroid_aio.Desktop\n"
                "Terminal=false\n"
                "Categories=Game;Emulator;\n"
                f"X-Waydroid-AIO-Instance={cfg.id}\n"
            )
            atomic_write_text(desktop_file, content, mode=0o755)
            self.show_toast(_("Saved desktop shortcut: {name}").format(name=desktop_file.name))
        except Exception as exc:
            self.show_toast(_("Could not export shortcut: {err}").format(err=exc))

    def confirm_reset_instance(self, cfg: InstanceConfig) -> None:
        if self._is_instance_busy(cfg.id):
            self.show_toast(_("{name} is currently busy.").format(name=cfg.name))
            return
        if self._running_map.get(cfg.id, (False, None))[0]:
            self.show_toast(_("Stop {name} before resetting its data.").format(name=cfg.name))
            return
        dialog = Adw.AlertDialog(
            heading=_("Reset Data for {name}?").format(name=cfg.name),
            body=_(
                "This wipes installed apps and Android user data for {name} while keeping "
                "its configuration and Input Profiles."
            ).format(name=cfg.name),
        )
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("reset", _("Reset Data"))
        dialog.set_response_appearance("reset", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect(
            "response",
            lambda _d, r: (
                asyncio.create_task(self._reset_instance_async(cfg)) if r == "reset" else None
            ),
        )
        dialog.present(self)

    async def _reset_instance_async(self, cfg: InstanceConfig) -> None:
        self._set_instance_busy(cfg.id, _("Resetting…"))
        try:
            await asyncio.to_thread(self.store.reset_instance, cfg.id)
            self.show_toast(_("Reset Android user data for {name}").format(name=cfg.name))
            self.refresh_instances(refresh_extensions=False)
        except Exception as exc:
            self.show_toast(_("Reset failed: {err}").format(err=exc))
        finally:
            self._set_instance_busy(cfg.id, None)

    def _on_row_select_changed(self, cfg: InstanceConfig, selected: bool) -> None:
        if selected:
            self._selected_ids.add(cfg.id)
        else:
            self._selected_ids.discard(cfg.id)
        self._update_batch_button()

    def _update_batch_button(self) -> None:
        count = len(self._selected_ids)
        has_stopped_sel = any(
            not self._running_map.get(iid, (False, None))[0] and not self._is_instance_busy(iid)
            for iid in self._selected_ids
        )
        has_running_sel = any(
            self._running_map.get(iid, (False, None))[0] and not self._is_instance_busy(iid)
            for iid in self._selected_ids
        )
        has_deletable_sel = any(
            iid != "default" and not self._is_instance_busy(iid) for iid in self._selected_ids
        )
        on_instances_tab = (
            not hasattr(self, "view_stack")
            or self.view_stack.get_visible_child_name() == "instances"
        )

        if act := self._actions.get("batch-start"):
            act.set_enabled(has_stopped_sel)
        if act := self._actions.get("batch-stop"):
            act.set_enabled(has_running_sel)
        if act := self._actions.get("batch-delete"):
            act.set_enabled(has_deletable_sel)

        if hasattr(self, "batch_bar"):
            self._batch_count_label.set_label(_("{n} selected").format(n=count))
            self.batch_bar.set_revealed(count > 0 and on_instances_tab)

    # --- Status probing (unprivileged, zero pkexec) ---

    def _schedule_startup_tasks(self) -> bool:
        """Schedule unprivileged startup status probe (never elevates via pkexec on launch)."""
        if self.store.last_recovery_warning:
            self.show_toast(self.store.last_recovery_warning)
        self._schedule_status_probe()
        try:
            asyncio.create_task(self._start_sync_bus())
        except RuntimeError:
            pass
        prefs = self._read_prefs()
        if not bool(prefs.get("setup_wizard_done", False)) and not self.store.has_base_images():
            self.open_setup_wizard()
        return GLib.SOURCE_REMOVE

    def open_setup_wizard(self) -> None:
        dialog = SetupWizardDialog(
            self,
            self.store,
            on_open_images=self.open_base_image_dialog,
            on_open_diagnostics=self.open_diagnostics,
            on_finished=self._on_setup_wizard_finished,
        )
        dialog.present(self)

    def _on_setup_wizard_finished(
        self, outcome: SetupWizardOutcome | InstanceConfig | None
    ) -> None:
        self._write_pref("setup_wizard_done", True)
        self._refresh_image_pool_ui()
        if isinstance(outcome, SetupWizardOutcome):
            if outcome.instance is not None:
                self.refresh_instances()
                if outcome.created:
                    self.show_toast(
                        _("Created Android Instance '{name}' (slot {slot})").format(
                            name=outcome.instance.name, slot=outcome.instance.slot
                        )
                    )
                elif outcome.modified:
                    self.show_toast(
                        _("Updated Android Instance '{name}'").format(name=outcome.instance.name)
                    )
        elif outcome is not None:
            self._on_instance_created(outcome)

    def _on_close_request(self, *_args) -> bool:
        self._save_window_geometry()
        if self._archive_cancel_event is not None:
            self._archive_cancel_event.set()
        self._transfer_controller.cancel()
        if self._status_poll_id:
            GLib.source_remove(self._status_poll_id)
            self._status_poll_id = 0
        try:
            asyncio.create_task(self._sync_bus.stop())
        except RuntimeError:
            pass
        self.bridge.stop_session_sync()
        return False

    async def _start_sync_bus(self) -> None:
        try:
            await self._sync_bus.start()
        except Exception as exc:
            logger.debug("Manager SyncBus could not start: %s", exc)

    def _primary_monitor_geometry(self) -> tuple[int, int]:
        sw, sh = 1920, 1080
        display = self.get_display()
        if display is not None:
            monitors = display.get_monitors()
            if monitors.get_n_items() > 0:
                geom = monitors.get_item(0).get_geometry()
                sw, sh = max(640, geom.width), max(480, geom.height)
        return sw, sh

    def open_arrange_windows_dialog(self) -> None:
        dialog = Adw.Dialog(
            title=_("Arrange Emulator Windows"),
            content_width=400,
            content_height=320,
        )
        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(Adw.HeaderBar())
        page = Adw.PreferencesPage()
        group = Adw.PreferencesGroup(
            title=_("Layout Options"),
            description=_("Tile or cascade all running Emulator Windows via Sync Group."),
        )

        modes = ("grid", "diagonal")
        mode_row = Adw.ComboRow(
            title=_("Layout Mode"),
            model=Gtk.StringList.new([_("Grid"), _("Diagonal Cascade")]),
        )
        mode_row.set_selected(0)

        cols_row = Adw.SpinRow.new_with_range(0, 6, 1)
        cols_row.set_title(_("Grid Columns"))
        cols_row.set_subtitle(_("0 = automatic based on window count"))
        cols_row.set_value(0)

        spacing_row = Adw.SpinRow.new_with_range(0, 48, 4)
        spacing_row.set_title(_("Window Spacing (px)"))
        spacing_row.set_value(12)

        group.add(mode_row)
        group.add(cols_row)
        group.add(spacing_row)
        page.add(group)

        btn_box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=8,
            halign=Gtk.Align.END,
            margin_top=12,
            margin_bottom=12,
            margin_start=16,
            margin_end=16,
        )
        cancel_btn = Gtk.Button(label=_("Cancel"))
        cancel_btn.connect("clicked", lambda *_: dialog.close())
        apply_btn = Gtk.Button(label=_("Arrange"))
        apply_btn.add_css_class("suggested-action")

        def _on_apply(*_args) -> None:
            mode = modes[int(mode_row.get_selected())]
            cols = int(cols_row.get_value())
            spacing = int(spacing_row.get_value())
            sw, sh = self._primary_monitor_geometry()
            sent = self._sync_bus.send_window_command(
                "arrange",
                mode=mode,
                screen_width=sw,
                screen_height=sh,
                cols=cols,
                spacing=spacing,
            )
            if sent:
                self.show_toast(
                    _("Sent {mode} arrangement to running Emulator Windows").format(mode=mode)
                )
            else:
                self.show_toast(_("No running Emulator Windows are connected to Sync Group."))
            dialog.close()

        apply_btn.connect("clicked", _on_apply)
        btn_box.append(cancel_btn)
        btn_box.append(apply_btn)

        toolbar.set_content(page)
        toolbar.add_bottom_bar(btn_box)
        dialog.set_child(toolbar)
        dialog.present(self)

    def toggle_boss_key(self) -> None:
        self._boss_hidden = not self._boss_hidden
        sent = self._sync_bus.send_window_command("boss_key", hidden=self._boss_hidden)
        if not sent:
            self._boss_hidden = not self._boss_hidden
            self.show_toast(_("No running Emulator Windows are connected to Sync Group."))
            return
        self.show_toast(
            _("Boss Key: minimized Emulator Windows (press Ctrl+Alt+H here to restore)")
            if self._boss_hidden
            else _("Boss Key: restored Emulator Windows")
        )

    def restore_synced_windows(self) -> None:
        """Explicit recovery action to restore all Boss-Key-hidden Emulator Windows."""
        self._boss_hidden = False
        sent = self._sync_bus.send_window_command("boss_key", hidden=False)
        if not sent:
            self.show_toast(_("No running Emulator Windows are connected to Sync Group."))
            return
        self.show_toast(_("Restored synced Emulator Windows"))

    def _should_poll_status(self) -> bool:
        if not self.get_mapped() or not self.is_active():
            return False
        if hasattr(self, "view_stack") and self.view_stack.get_visible_child_name() != "instances":
            return False
        return True

    def _on_window_active_changed(self, *_args) -> None:
        if self._should_poll_status():
            self._schedule_status_probe()

    def _on_status_poll_tick(self) -> bool:
        if self._should_poll_status() and not self._probing_status:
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
            self._refresh_binder_banner()
            if getattr(self, "_sort_mode", "slot") == "status":
                self.refresh_instances(refresh_extensions=False)
            else:
                self._apply_search_filter()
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
        dialog.add_response("diagnostics", _("Open Diagnostics"))
        dialog.add_response("close", _("Close"))
        dialog.set_default_response("close")
        dialog.set_close_response("close")

        def _on_response(_dlg: Adw.AlertDialog, response: str) -> None:
            if response == "diagnostics":
                self.open_diagnostics()

        dialog.connect("response", _on_response)
        dialog.present(self)

    def _show_error_dialog(self, title: str, message: str) -> None:
        """Show a persistent Adw.AlertDialog for archive/operation failures."""
        dialog = Adw.AlertDialog.new(title, message)
        dialog.add_response("diagnostics", _("Open Diagnostics"))
        dialog.add_response("close", _("Close"))
        dialog.set_default_response("close")
        dialog.set_close_response("close")

        def _on_response(_dlg: Adw.AlertDialog, response: str) -> None:
            if response == "diagnostics":
                self.open_diagnostics()

        dialog.connect("response", _on_response)
        dialog.present(self)

    # --- Lifecycle actions (BridgeClient + InstanceService) ---

    async def batch_start_selected(self) -> None:
        selected = [
            cfg
            for cfg in self.store.list_instances()
            if cfg.id in self._selected_ids
            and not self._running_map.get(cfg.id, (False, None))[0]
            and not self._is_instance_busy(cfg.id)
        ]
        if not selected:
            self.show_toast(_("No stopped Android Instances selected"))
            return
        await self.start_instances(selected)

    async def batch_stop_selected(self) -> None:
        selected = [
            cfg
            for cfg in self.store.list_instances()
            if cfg.id in self._selected_ids
            and self._running_map.get(cfg.id, (False, None))[0]
            and not self._is_instance_busy(cfg.id)
        ]
        if not selected:
            self.show_toast(_("No running Android Instances selected"))
            return
        await asyncio.gather(
            *(self.stop_instance(cfg, probe=False) for cfg in selected),
            return_exceptions=True,
        )
        await self.probe_all_status()
        self.refresh_instances(refresh_extensions=False)

    def confirm_batch_delete_selected(self) -> None:
        targets = [
            cfg
            for cfg in self.store.list_instances()
            if cfg.id in self._selected_ids
            and cfg.id != "default"
            and not self._is_instance_busy(cfg.id)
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
        await asyncio.gather(
            *(self._delete_instance_async(cfg, refresh=False) for cfg in targets),
            return_exceptions=True,
        )
        await self.probe_all_status()
        self.refresh_instances()

    async def start_instances(
        self,
        instances: list[InstanceConfig],
        *,
        open_packages: list[Path] | None = None,
    ) -> None:
        """Start one or more Android Instances with a single Host Bridge elevation."""
        if not instances:
            return
        instances = [cfg for cfg in instances if not self._is_instance_busy(cfg.id)]
        if not instances:
            self.show_toast(_("Selected Android Instances are currently busy."))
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
            self._set_instance_busy(cfg.id, _("Starting…"))
        try:
            await self.bridge.ensure_instances(instances)
            for cfg in instances:
                if cfg.cpu_cores or cfg.ram_limit_mb:
                    try:
                        await self.bridge.apply_limits(
                            cfg.slot,
                            cpu_cores=cfg.cpu_cores,
                            ram_mb=cfg.ram_limit_mb,
                        )
                    except Exception as lim_exc:
                        logger.warning("Could not apply limits for %s: %s", cfg.id, lim_exc)
        except Exception as exc:
            for cfg in instances:
                self._set_instance_busy(cfg.id, None)
            self._show_bridge_error(_("Could Not Start Android Instance"), exc)
            logger.error("Host Bridge ensure-instances failed: %s", exc)
            return

        for cfg in instances:
            self._set_instance_busy(cfg.id, None)
        await self.probe_all_status()
        stagger_sec = (
            float(self._stagger_spin.get_value()) if hasattr(self, "_stagger_spin") else 0.0
        )
        for idx, cfg in enumerate(instances):
            if idx > 0 and stagger_sec > 0.0:
                await asyncio.sleep(stagger_sec)
            self.launch_emulator_window(cfg, open_packages=open_packages if idx == 0 else None)

    async def stop_instance(
        self,
        cfg: InstanceConfig,
        *,
        probe: bool = True,
        keep_busy: bool = False,
    ) -> bool:
        """Stop Android session and tear down container/network/binderfs via Host Bridge."""
        prior_busy = self._busy_tokens.get(cfg.id)
        self._set_instance_busy(cfg.id, prior_busy or _("Stopping…"))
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
            if not keep_busy:
                self._set_instance_busy(cfg.id, None)
            if probe:
                await self.probe_all_status()

    async def stop_all_running(self) -> None:
        """Stop all running Android Instances concurrently, then tear down via Host Bridge."""
        running_cfgs = [
            cfg
            for cfg in self.store.list_instances()
            if self._running_map.get(cfg.id, (False, None))[0]
        ]
        for cfg in running_cfgs:
            self._set_instance_busy(cfg.id, _("Stopping…"))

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
                self._set_instance_busy(cfg.id, None)
        await self.probe_all_status()

    def launch_emulator_window(
        self,
        cfg: InstanceConfig,
        *,
        open_packages: list[Path] | None = None,
    ) -> None:
        """Spawn an independent Emulator Window process scoped to `cfg`."""
        env = self.store.build_instance_env(cfg.id)
        launcher_bin = bundled_tool_path("waydroid-aio")
        pkg_args = ["--", *(str(p) for p in open_packages)] if open_packages else []
        argv = (
            [launcher_bin, "--emulator", "--instance", cfg.id, *pkg_args]
            if launcher_bin
            else [sys.executable, sys.argv[0], "--emulator", "--instance", cfg.id, *pkg_args]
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
            is_running_fn=lambda iid: self._running_map.get(iid, (False, None))[0],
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
        from waydroid_aio.engine.emulator_display import DisplayMode
        from waydroid_aio.ui.emulator.device_settings_dialog import DeviceSettingsDialog

        running, _ip = self._running_map.get(cfg.id, (False, None))

        def _get_serial(target_id: str = cfg.id) -> str | None:
            is_run, inst_ip = self._running_map.get(target_id, (False, None))
            return f"{inst_ip}:5555" if (is_run and inst_ip) else None

        dialog = DeviceSettingsDialog(
            self,
            preferences=None,
            instance_cfg=cfg,
            store=self.store,
            bridge=self.bridge,
            is_running=running,
            get_serial=_get_serial,
            on_instance_updated=lambda _updated: self.refresh_instances(refresh_extensions=True),
        )
        if dialog.display is not None:
            mode = DisplayMode(int(cfg.width), int(cfg.height), int(cfg.dpi)) if running else None
            dialog.display.set_runtime_mode(mode, running)
        dialog.present(self)

    def confirm_delete_instance(self, cfg: InstanceConfig) -> None:
        if cfg.id == "default":
            self.show_toast(_("The default Android Instance cannot be deleted."))
            return
        if self._is_instance_busy(cfg.id):
            self.show_toast(_("{name} is currently busy.").format(name=cfg.name))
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

    async def _delete_instance_async(self, cfg: InstanceConfig, *, refresh: bool = True) -> None:
        self._set_instance_busy(cfg.id, _("Deleting…"))
        is_running = self._running_map.get(cfg.id, (False, None))[0]
        has_mounts = await asyncio.to_thread(self.store.has_active_mounts, cfg.id)
        if is_running or has_mounts:
            stopped = await self.stop_instance(cfg, probe=False, keep_busy=True)
            if not stopped:
                self._set_instance_busy(cfg.id, None)
                self.show_toast(
                    _("Cannot delete '{name}': failed to stop the Android Instance.").format(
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
            self._set_instance_busy(cfg.id, None)
            if refresh:
                self.refresh_instances()
            self.show_toast(_("Deleted Android Instance '{name}'").format(name=cfg.name))
        except Exception as exc:
            self._set_instance_busy(cfg.id, None)
            self._show_bridge_error(_("Could Not Delete Android Instance"), exc)

    def open_backup_instance_dialog(self, cfg: InstanceConfig) -> None:
        if self._transfer_controller.is_busy:
            self.show_toast(_("Another backup or restore transfer is already in progress."))
            return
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
            self._start_backup_transfer(cfg, dest)

        dialog.save(self, None, on_saved)

    def _start_backup_transfer(self, cfg: InstanceConfig, dest: Path) -> None:
        cancel_event = threading.Event()

        async def _preflight() -> None:
            if self._running_map.get(cfg.id, (False, None))[0] or await asyncio.to_thread(
                self.store.has_active_mounts, cfg.id
            ):
                raise RuntimeError(
                    _("Stop '{name}' before creating a backup.").format(name=cfg.name)
                )

        async def _run(gen: int, _ctrl_cancel: asyncio.Event) -> Path:
            self._archive_cancel_event = cancel_event
            self._set_instance_busy(cfg.id, _("Backing up…"))
            self._archive_progress.set_fraction(0.0)
            self._archive_progress.set_text(_("Backing up '{name}'…").format(name=cfg.name))
            self._archive_revealer.set_reveal_child(True)

            def _on_progress(fraction: float, message: str) -> None:
                def _apply() -> bool:
                    if self._transfer_controller.generation != gen:
                        return GLib.SOURCE_REMOVE
                    self._archive_progress.set_fraction(max(0.0, min(1.0, fraction)))
                    self._archive_progress.set_text(message)
                    return GLib.SOURCE_REMOVE

                GLib.idle_add(_apply)

            try:
                return await asyncio.to_thread(
                    self.store.export_instance_backup,
                    cfg.id,
                    dest,
                    progress_cb=_on_progress,
                    cancel_event=cancel_event,
                )
            except InstanceOperationCancelled:
                raise asyncio.CancelledError() from None
            finally:
                if self._transfer_controller.generation == gen:
                    self._archive_cancel_event = None
                    self._archive_revealer.set_reveal_child(False)
                    self._set_instance_busy(cfg.id, None)

        gen = self._transfer_controller.start(
            "export",
            cfg.name,
            _run,
            preflight=_preflight,
            on_success=lambda out: self.show_toast(
                _("Saved backup to {name}").format(name=out.name)
            ),
            on_cancelled=lambda: self.show_toast(
                _("Backup of '{name}' cancelled.").format(name=cfg.name)
            ),
            on_error=lambda exc: self._show_error_dialog(_("Backup Failed"), str(exc)),
        )
        if gen is None:
            self.show_toast(_("Another backup or restore transfer is already in progress."))

    @staticmethod
    def _build_backup_filters() -> Gio.ListStore:
        filters = Gio.ListStore.new(Gtk.FileFilter)
        tar_filter = Gtk.FileFilter()
        tar_filter.set_name(_("Backup Archives (*.tar.gz)"))
        tar_filter.add_pattern("*.tar.gz")
        filters.append(tar_filter)
        all_filter = Gtk.FileFilter()
        all_filter.set_name(_("All Files"))
        all_filter.add_pattern("*")
        filters.append(all_filter)
        return filters

    def open_restore_backup_dialog(self) -> None:
        if self._transfer_controller.is_busy:
            self.show_toast(_("Another backup or restore transfer is already in progress."))
            return
        dialog = Gtk.FileDialog(
            title=_("Restore Android Instance Backup"),
            filters=self._build_backup_filters(),
        )

        def on_opened(dlg: Gtk.FileDialog, res) -> None:
            try:
                gfile = dlg.open_finish(res)
                if not gfile or not gfile.get_path():
                    return
                archive = Path(gfile.get_path())
            except GLib.Error:
                return
            self._start_restore_transfer(archive)

        dialog.open(self, None, on_opened)

    def _start_restore_transfer(self, archive: Path) -> None:
        cancel_event = threading.Event()

        async def _run(gen: int, _ctrl_cancel: asyncio.Event) -> InstanceConfig:
            self._archive_cancel_event = cancel_event
            self._archive_progress.set_fraction(0.0)
            self._archive_progress.set_text(_("Restoring {name}…").format(name=archive.name))
            self._archive_revealer.set_reveal_child(True)

            def _on_progress(fraction: float, message: str) -> None:
                def _apply() -> bool:
                    if self._transfer_controller.generation != gen:
                        return GLib.SOURCE_REMOVE
                    self._archive_progress.set_fraction(max(0.0, min(1.0, fraction)))
                    self._archive_progress.set_text(message)
                    return GLib.SOURCE_REMOVE

                GLib.idle_add(_apply)

            try:
                return await asyncio.to_thread(
                    self.store.import_instance_backup,
                    archive,
                    progress_cb=_on_progress,
                    cancel_event=cancel_event,
                )
            except InstanceOperationCancelled:
                raise asyncio.CancelledError() from None
            finally:
                if self._transfer_controller.generation == gen:
                    self._archive_cancel_event = None
                    self._archive_revealer.set_reveal_child(False)

        def _on_restored(restored: InstanceConfig) -> None:
            self.refresh_instances()
            self.show_toast(
                _("Restored Android Instance '{name}' (slot {slot})").format(
                    name=restored.name, slot=restored.slot
                )
            )

        gen = self._transfer_controller.start(
            "import",
            archive.name,
            _run,
            on_success=_on_restored,
            on_cancelled=lambda: self.show_toast(_("Backup restore cancelled.")),
            on_error=lambda exc: self._show_error_dialog(_("Restore Failed"), str(exc)),
        )
        if gen is None:
            self.show_toast(_("Another backup or restore transfer is already in progress."))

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
        targets = [
            GsfTarget(
                config=inst,
                service=InstanceService(instance_id=inst.id, slot=inst.slot),
                label=f"{inst.name} (slot {inst.slot})",
            )
            for inst in self.store.list_instances()
        ]
        dialog = GsfDialog(
            self,
            service,
            instance_name=target.name,
            instance_cfg=target,
            bridge=self.bridge,
            targets=targets,
            on_start_instance=lambda selected_cfg=target: (
                asyncio.create_task(self.start_instances([selected_cfg]))
                if selected_cfg is not None
                else None
            ),
            on_open_emulator=lambda selected_cfg=target: (
                self.launch_emulator_window(selected_cfg) if selected_cfg is not None else None
            ),
            on_open_extensions=lambda: self.view_stack.set_visible_child_name("extensions"),
            on_open_diagnostics=self.open_diagnostics,
        )
        dialog.present(self)

    def handle_open_files(self, paths: list[Path]) -> None:
        """Handle App Package files opened via CLI or desktop file association."""
        from waydroid_aio.core.xapk_service import is_supported_package

        packages = [p for p in paths if is_supported_package(p) and p.is_file()]
        if not packages:
            self.show_toast(_("Unsupported file type. Open .apk, .apks, .apkm, or .xapk files."))
            return

        if not getattr(self, "_initial_probe_done", False):
            pending: list[Path] | None = getattr(self, "_pending_open_packages", None)
            if pending is None:
                self._pending_open_packages: list[Path] = []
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
            if len(instances) == 1:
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
                        asyncio.create_task(
                            self.start_instances([target_cfg], open_packages=packages)
                        )

                dialog.connect("response", on_start_response)
                dialog.present(self)
                return

            dialog = Adw.AlertDialog(
                heading=_("No Running Android Instance"),
                body=_("Choose which Android Instance to start and install {pkgs}:").format(
                    pkgs=names
                ),
            )
            dialog.add_response("cancel", _("Cancel"))
            for inst in instances:
                dialog.add_response(f"inst:{inst.id}", _("Start {name}").format(name=inst.name))
            dialog.set_close_response("cancel")

            def on_pick_start(_dlg: Adw.AlertDialog, response: str) -> None:
                if not response.startswith("inst:"):
                    return
                picked_id = response[len("inst:") :]
                for inst in instances:
                    if inst.id == picked_id:
                        asyncio.create_task(self.start_instances([inst], open_packages=packages))
                        break

            dialog.connect("response", on_pick_start)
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
            dialog.add_response(f"inst:{cfg.id}", cfg.name)
        dialog.set_close_response("cancel")

        def on_response(_dlg: Adw.AlertDialog, response: str) -> None:
            if not response.startswith("inst:"):
                return
            picked_id = response[len("inst:") :]
            for cfg, ip in running:
                if cfg.id == picked_id:
                    asyncio.create_task(_install_all(f"{ip}:5555", cfg.name))
                    break

        dialog.connect("response", on_response)
        dialog.present(self)

    def _launch_emulator_with_packages(self, cfg: InstanceConfig, packages: list[Path]) -> None:
        """Start a stopped Android Instance via `start_instances` and queue App Packages."""
        asyncio.create_task(self.start_instances([cfg], open_packages=packages))

    def _on_tab_changed(self, stack: Adw.ViewStack, _pspec) -> None:
        prev_tab = self._active_tab_name
        visible = stack.get_visible_child_name() or "instances"
        if prev_tab in ("instances", "extensions"):
            self._tab_search_queries[prev_tab] = self.search_entry.get_text()
        self._active_tab_name = visible
        searchable = visible in ("instances", "extensions")
        self.search_toggle.set_visible(searchable)
        self.search_bar.set_key_capture_widget(self if searchable else None)
        if visible == "extensions":
            restored = self._tab_search_queries.get("extensions", "")
            self.search_entry.set_placeholder_text(_("Search Extensions…"))
            self._syncing_search_entry = True
            try:
                self.search_entry.set_text(restored)
            finally:
                self._syncing_search_entry = False
            self.extension_view.set_search_query(restored)
        elif visible == "instances":
            restored = self._tab_search_queries.get("instances", "")
            self.search_entry.set_placeholder_text(_("Search Android Instances…"))
            self._syncing_search_entry = True
            try:
                self.search_entry.set_text(restored)
            finally:
                self._syncing_search_entry = False
            self._search_text = restored.strip().casefold()
            self._apply_search_filter()
            self._schedule_status_probe()
        elif self.search_toggle.get_active():
            self.search_toggle.set_active(False)
        self._update_batch_button()

    def open_diagnostics(self) -> None:
        dialog = DiagnosticsDialog(
            self,
            aio_home=self.store.aio_home,
            on_open_images=self.open_base_image_dialog,
        )
        dialog.present(self)

    def open_shortcuts_dialog(self) -> None:
        present_shortcuts_dialog(self, on_fallback_toast=self.show_toast)

    def open_about_dialog(self) -> None:
        about = Adw.AboutDialog(
            application_name=_("Waydroid AIO"),
            application_icon=APP_ID,
            version=VERSION,
            comments=_(
                "Pure-Libadwaita multi-instance Android gaming and app environment for Linux."
            ),
            website="https://github.com/apicalshark/waydroid-helper-atom",
            issue_url="https://github.com/apicalshark/waydroid-helper-atom/issues",
            license_type=Gtk.License.GPL_3_0,
        )
        about.present(self)

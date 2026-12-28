"""Pure-Libadwaita ADB-backed two-way Media & App Manager dialog."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from gettext import gettext as _
from pathlib import Path

from gi.repository import Adw, Gio, GLib, Gtk

from waydroid_aio.core.app_manager_service import AppManagerService, InstalledApp
from waydroid_aio.core.host import aio_shared_dir
from waydroid_aio.core.media_service import MediaService
from waydroid_aio.core.transfer_coordinator import (
    TransferCoordinator,
    TransferTask,
    build_breadcrumbs,
)
from waydroid_aio.core.xapk_service import SUPPORTED_EXTENSIONS
from waydroid_aio.ui.a11y import set_accessible_label
from waydroid_aio.ui.dialogs import present_toast

ANDROID_LOCATIONS: list[tuple[str, str, str]] = [
    ("sdcard", _("Android Storage (/sdcard)"), "/sdcard"),
    ("pictures", _("Android Pictures"), "/sdcard/Pictures"),
    ("movies", _("Android Movies"), "/sdcard/Movies"),
    ("downloads", _("Android Downloads"), "/sdcard/Download"),
]


class MediaManagerDialog(Adw.Dialog):
    """Two-way `/sdcard` file manager + Installed Apps manager via `MediaService` & `AppManagerService`."""

    def __init__(
        self,
        parent: Gtk.Window,
        *,
        serial: str,
        instance_id: str | None = None,
        instance_name: str | None = None,
        local_media_dir: Path | None = None,
        notify: Callable[[str], None] | None = None,
        coordinator: TransferCoordinator | None = None,
    ) -> None:
        display_target = instance_name or serial
        super().__init__(
            title=_("Media & App Manager — {target}").format(target=display_target),
            content_width=820,
            content_height=560,
        )
        self._parent = parent
        self.serial = serial
        self.instance_id = instance_id or "default"
        self.instance_name = display_target
        self.service = MediaService(serial)
        self.app_service = AppManagerService(serial)
        self._notify = notify
        self._owns_toasts = coordinator is None
        self.coordinator = coordinator or TransferCoordinator(lambda: self.serial)
        self.local_media_dir = local_media_dir or aio_shared_dir()
        self.local_media_dir.mkdir(parents=True, exist_ok=True)
        self._current_key: str = "sdcard"
        self._current_root: str | None = "/sdcard"
        self._current_remote: str | None = "/sdcard"
        self._search_query: str = ""
        self._selected_remote_paths: set[str] = set()
        self._row_checks: list[Gtk.CheckButton] = []
        self._refresh_gen: int = 0
        self._apps_gen: int = 0
        self._include_system_apps: bool = False
        self._banner_task_id: str | None = None
        self._banner_mode: str = "none"

        self.toast_overlay = Adw.ToastOverlay()
        self._top_stack = Adw.ViewStack()

        # Tab 1: Files
        files_split = self._build_files_tab()
        files_page = self._top_stack.add_titled(files_split, "files", _("Files"))
        files_page.set_icon_name("folder-symbolic")

        # Tab 2: Installed Apps
        apps_tab = self._build_apps_tab()
        apps_page = self._top_stack.add_titled(apps_tab, "apps", _("Installed Apps"))
        apps_page.set_icon_name("application-x-executable-symbolic")

        outer_tv = Adw.ToolbarView()
        top_header = Adw.HeaderBar()
        top_header.set_title_widget(Adw.ViewSwitcher(stack=self._top_stack))
        outer_tv.add_top_bar(top_header)

        # Persistent Libadwaita transfer progress / retry banner
        self.transfer_banner = Adw.Banner()
        self.transfer_banner.set_revealed(False)
        self.transfer_banner.connect("button-clicked", self._on_banner_action)
        outer_tv.add_top_bar(self.transfer_banner)

        outer_tv.set_content(self._top_stack)
        self.toast_overlay.set_child(outer_tv)
        self.set_child(self.toast_overlay)

        self._top_stack.connect("notify::visible-child-name", self._on_top_tab_changed)
        self.coordinator.on("changed", self._sync_transfer_banner)
        self.coordinator.on("completed", self._on_transfer_completed)
        self.coordinator.on("failed", self._on_transfer_failed)
        self.connect("closed", self._on_closed)

        self._nav_list.select_row(self._nav_list.get_row_at_index(1))
        self._sync_transfer_banner()

    def _build_files_tab(self) -> Gtk.Widget:
        split = Adw.NavigationSplitView(min_sidebar_width=190, max_sidebar_width=250)

        # Sidebar page
        sidebar_tv = Adw.ToolbarView()
        nav_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        nav_list.add_css_class("navigation-sidebar")
        self._nav_list = nav_list
        self._nav_entries: list[tuple[str, str | None]] = [
            ("local", None),
            *[(k, remote) for k, _title, remote in ANDROID_LOCATIONS],
        ]
        nav_labels = [
            _("Host Shared Folder"),
            *[title for _k, title, _remote in ANDROID_LOCATIONS],
        ]
        for label in nav_labels:
            row = Gtk.ListBoxRow()
            row.set_child(
                Gtk.Label(
                    label=label,
                    xalign=0,
                    margin_top=8,
                    margin_bottom=8,
                    margin_start=12,
                    margin_end=12,
                )
            )
            nav_list.append(row)
        nav_list.connect("row-selected", self._on_location_selected)
        sidebar_scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        sidebar_scroll.set_child(nav_list)
        sidebar_tv.set_content(sidebar_scroll)
        split.set_sidebar(Adw.NavigationPage.new(sidebar_tv, _("Locations")))

        # Content page
        tv = Adw.ToolbarView()

        action_row = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=6,
            margin_top=8,
            margin_bottom=4,
            margin_start=12,
            margin_end=12,
        )
        import_btn = Gtk.Button(label=_("Import Files…"))
        import_btn.add_css_class("suggested-action")
        import_btn.connect("clicked", lambda *_: self._pick_import_files())
        action_row.append(import_btn)

        mkdir_btn = Gtk.Button(
            icon_name="folder-new-symbolic",
            tooltip_text=_("New Folder"),
        )
        set_accessible_label(mkdir_btn, _("New Folder"))
        mkdir_btn.connect("clicked", lambda *_: self._prompt_mkdir())
        self._mkdir_btn = mkdir_btn
        action_row.append(mkdir_btn)

        self._search_entry = Gtk.SearchEntry(
            placeholder_text=_("Search /sdcard…"),
            hexpand=True,
        )
        set_accessible_label(self._search_entry, _("Search /sdcard"))
        self._search_entry.connect("activate", self._on_search_submitted)
        self._search_entry.connect("search-changed", self._on_search_cleared)
        action_row.append(self._search_entry)

        open_host_btn = Gtk.Button(
            icon_name="folder-open-symbolic",
            tooltip_text=_("Open Host Shared Folder"),
        )
        set_accessible_label(open_host_btn, _("Open Host Shared Folder"))
        open_host_btn.connect("clicked", lambda *_: self._open_host_shared_folder())
        action_row.append(open_host_btn)

        refresh_btn = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text=_("Refresh"))
        set_accessible_label(refresh_btn, _("Refresh"))
        refresh_btn.connect("clicked", lambda *_: asyncio.create_task(self.refresh()))
        action_row.append(refresh_btn)

        content_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0, hexpand=True)
        content_box.append(action_row)

        # Breadcrumb bar for Android subfolder navigation
        self.breadcrumb_box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=4,
            margin_top=4,
            margin_bottom=2,
            margin_start=12,
            margin_end=12,
            visible=False,
        )
        content_box.append(self.breadcrumb_box)

        self._content_stack = Gtk.Stack(hexpand=True, vexpand=True)

        loading_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=12,
            halign=Gtk.Align.CENTER,
            valign=Gtk.Align.CENTER,
        )
        loading_box.append(Adw.Spinner())
        loading_lbl = Gtk.Label(label=_("Loading folder…"))
        loading_lbl.add_css_class("dimmed")
        loading_box.append(loading_lbl)
        self._content_stack.add_named(loading_box, "loading")

        scrolled = Gtk.ScrolledWindow(hexpand=True, vexpand=True)
        self.file_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.file_list.add_css_class("boxed-list")
        self.file_list.set_margin_top(12)
        self.file_list.set_margin_bottom(12)
        self.file_list.set_margin_start(12)
        self.file_list.set_margin_end(12)
        scrolled.set_child(self.file_list)
        self._content_stack.add_named(scrolled, "list")

        self._files_status = Adw.StatusPage(
            icon_name="folder-symbolic",
            title=_("Empty Folder"),
            description="",
        )
        self._files_status_btn = Gtk.Button(
            label=_("Retry"),
            halign=Gtk.Align.CENTER,
            visible=False,
        )
        self._files_status_btn.add_css_class("pill")
        self._files_status_btn.connect("clicked", self._on_files_status_action)
        self._files_status.set_child(self._files_status_btn)
        self._content_stack.add_named(self._files_status, "status")

        content_box.append(self._content_stack)
        tv.set_content(content_box)

        # Multi-select batch action bar
        self._batch_bar = Gtk.ActionBar(revealed=False)
        self._batch_label = Gtk.Label(xalign=0)
        self._batch_bar.pack_start(self._batch_label)
        batch_export = Gtk.Button(label=_("Export Selected"))
        batch_export.add_css_class("suggested-action")
        batch_export.connect("clicked", lambda *_: self._pick_batch_export_folder())
        batch_delete = Gtk.Button(label=_("Delete Selected"))
        batch_delete.add_css_class("destructive-action")
        batch_delete.connect("clicked", lambda *_: self._confirm_batch_delete())
        self._batch_bar.pack_end(batch_delete)
        self._batch_bar.pack_end(batch_export)
        tv.add_bottom_bar(self._batch_bar)

        split.set_content(Adw.NavigationPage.new(tv, self.instance_name))
        return split

    def _build_apps_tab(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0, hexpand=True, vexpand=True)
        self._cached_apps: list[InstalledApp] = []
        self._app_search_query = ""

        bar = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=8,
            margin_top=10,
            margin_bottom=6,
            margin_start=12,
            margin_end=12,
        )
        install_btn = Gtk.Button(label=_("Install App Packages…"))
        install_btn.add_css_class("suggested-action")
        install_btn.connect("clicked", lambda *_: self._pick_install_packages())
        bar.append(install_btn)

        self._app_search_entry = Gtk.SearchEntry(
            placeholder_text=_("Search installed apps…"),
            hexpand=True,
        )
        set_accessible_label(self._app_search_entry, _("Search installed apps"))
        self._app_search_entry.connect("search-changed", self._on_app_search_changed)
        bar.append(self._app_search_entry)

        sys_check = Gtk.CheckButton(label=_("Show System Apps"))
        sys_check.connect("toggled", self._on_system_apps_toggled)
        bar.append(sys_check)

        refresh_apps = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text=_("Refresh Apps"))
        set_accessible_label(refresh_apps, _("Refresh Apps"))
        refresh_apps.connect("clicked", lambda *_: asyncio.create_task(self.refresh_apps()))
        bar.append(refresh_apps)
        box.append(bar)

        self._apps_stack = Gtk.Stack(hexpand=True, vexpand=True)
        loading = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=12,
            halign=Gtk.Align.CENTER,
            valign=Gtk.Align.CENTER,
        )
        loading.append(Adw.Spinner())
        loading.append(Gtk.Label(label=_("Loading installed apps…")))
        self._apps_stack.add_named(loading, "loading")

        scroll = Gtk.ScrolledWindow(hexpand=True, vexpand=True)
        self.apps_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.apps_list.add_css_class("boxed-list")
        self.apps_list.set_margin_top(12)
        self.apps_list.set_margin_bottom(12)
        self.apps_list.set_margin_start(12)
        self.apps_list.set_margin_end(12)
        scroll.set_child(self.apps_list)
        self._apps_stack.add_named(scroll, "list")

        self._apps_status = Adw.StatusPage(
            icon_name="system-software-install-symbolic",
            title=_("No Apps Found"),
            description="",
        )
        self._apps_status_btn = Gtk.Button(
            label=_("Retry"),
            halign=Gtk.Align.CENTER,
            visible=False,
        )
        self._apps_status_btn.add_css_class("pill")
        self._apps_status_btn.connect("clicked", self._on_apps_status_action)
        self._apps_status.set_child(self._apps_status_btn)
        self._apps_stack.add_named(self._apps_status, "status")

        box.append(self._apps_stack)
        return box

    def _on_app_search_changed(self, entry: Gtk.SearchEntry) -> None:
        self._app_search_query = entry.get_text().strip().lower()
        self._render_apps_list()

    def _on_files_status_action(self, *_args) -> None:
        if self._search_query:
            self._search_query = ""
            self._search_entry.set_text("")
        asyncio.create_task(self.refresh())

    def _on_apps_status_action(self, *_args) -> None:
        if self._app_search_query:
            self._app_search_query = ""
            self._app_search_entry.set_text("")
            self._render_apps_list()
            return
        asyncio.create_task(self.refresh_apps())

    def _show_files_status(
        self, title: str, description: str = "", *, icon: str = "folder-symbolic", button: str = ""
    ) -> None:
        self._files_status.set_icon_name(icon)
        self._files_status.set_title(title)
        self._files_status.set_description(description)
        if button:
            self._files_status_btn.set_label(button)
            self._files_status_btn.set_visible(True)
        else:
            self._files_status_btn.set_visible(False)
        self._content_stack.set_visible_child_name("status")

    def _show_apps_status(
        self,
        title: str,
        description: str = "",
        *,
        icon: str = "system-software-install-symbolic",
        button: str = "",
    ) -> None:
        self._apps_status.set_icon_name(icon)
        self._apps_status.set_title(title)
        self._apps_status.set_description(description)
        if button:
            self._apps_status_btn.set_label(button)
            self._apps_status_btn.set_visible(True)
        else:
            self._apps_status_btn.set_visible(False)
        self._apps_stack.set_visible_child_name("status")

    def _on_top_tab_changed(self, stack: Adw.ViewStack, _pspec) -> None:
        if stack.get_visible_child_name() == "apps":
            asyncio.create_task(self.refresh_apps())

    def _on_system_apps_toggled(self, check: Gtk.CheckButton) -> None:
        self._include_system_apps = check.get_active()
        asyncio.create_task(self.refresh_apps())

    def _on_closed(self, *_args) -> None:
        self.coordinator.off("changed", self._sync_transfer_banner)
        self.coordinator.off("completed", self._on_transfer_completed)
        self.coordinator.off("failed", self._on_transfer_failed)

    def _sync_transfer_banner(self) -> None:
        active = self.coordinator.active_tasks
        if active:
            task = active[0]
            self._banner_task_id = task.id
            self._banner_mode = "cancel"
            suffix = f" (+{len(active) - 1} queued)" if len(active) > 1 else ""
            self.transfer_banner.set_title(f"{task.label}{suffix}")
            self.transfer_banner.set_button_label(_("Cancel"))
            self.transfer_banner.set_revealed(True)
            return
        failed = self.coordinator.failed_tasks
        if failed:
            task = failed[-1]
            self._banner_task_id = task.id
            self.transfer_banner.set_title(
                _("Failed: {label} — {err}").format(label=task.label, err=task.error)
            )
            if task.retryable:
                self._banner_mode = "retry"
                self.transfer_banner.set_button_label(_("Retry"))
            else:
                self._banner_mode = "dismiss"
                self.transfer_banner.set_button_label(_("Dismiss"))
            self.transfer_banner.set_revealed(True)
            return
        self._banner_task_id = None
        self._banner_mode = "none"
        self.transfer_banner.set_revealed(False)

    def _on_banner_action(self, *_args) -> None:
        if self._banner_mode == "cancel" and self._banner_task_id:
            self.coordinator.cancel_task(self._banner_task_id)
        elif self._banner_mode == "retry" and self._banner_task_id:
            self.coordinator.retry_task(self._banner_task_id)
        elif self._banner_mode == "dismiss":
            self.coordinator.clear_finished()

    def _on_transfer_completed(self, task: TransferTask) -> None:
        if task.kind == "push":
            if self._owns_toasts:
                self._toast(
                    _("Imported {src} to {dst}").format(
                        src=Path(task.source).name, dst=task.destination
                    )
                )
            asyncio.create_task(self.refresh())
        elif task.kind == "pull":
            if self._owns_toasts:
                self._toast(_("Exported to {path}").format(path=task.destination))
        elif task.kind == "install_pkg":
            if self._top_stack.get_visible_child_name() == "apps":
                asyncio.create_task(self.refresh_apps())

    def _on_transfer_failed(self, task: TransferTask) -> None:
        if self._owns_toasts:
            self._toast(_("{label} failed: {err}").format(label=task.label, err=task.error))

    def _update_batch_bar(self) -> None:
        count = len(self._selected_remote_paths)
        self._batch_label.set_label(_("{n} selected").format(n=count))
        self._batch_bar.set_revealed(count > 0)

    def _rebuild_breadcrumbs(self) -> None:
        while child := self.breadcrumb_box.get_first_child():
            self.breadcrumb_box.remove(child)
        if not self._current_root or not self._current_remote or self._search_query:
            self.breadcrumb_box.set_visible(False)
            return
        crumbs = build_breadcrumbs(self._current_root, self._current_remote)
        self.breadcrumb_box.set_visible(len(crumbs) > 1)
        for idx, (label, path) in enumerate(crumbs):
            if idx > 0:
                sep = Gtk.Label(label="/")
                sep.add_css_class("dimmed")
                self.breadcrumb_box.append(sep)
            btn = Gtk.Button(label=label)
            btn.add_css_class("flat")
            if idx == len(crumbs) - 1:
                btn.set_sensitive(False)
            else:
                btn.connect("clicked", lambda _b, p=path: self._navigate_remote(p))
            self.breadcrumb_box.append(btn)

    def _navigate_remote(self, remote_path: str) -> None:
        self._search_query = ""
        self._search_entry.set_text("")
        self._current_remote = remote_path
        self._selected_remote_paths.clear()
        self._update_batch_bar()
        asyncio.create_task(self.refresh())

    def _on_search_submitted(self, entry: Gtk.SearchEntry) -> None:
        self._search_query = entry.get_text().strip()
        asyncio.create_task(self.refresh())

    def _on_search_cleared(self, entry: Gtk.SearchEntry) -> None:
        if not entry.get_text().strip() and self._search_query:
            self._search_query = ""
            asyncio.create_task(self.refresh())

    def _toast(self, msg: str) -> None:
        present_toast(self.toast_overlay, msg)

    def _open_host_shared_folder(self) -> None:
        self.local_media_dir.mkdir(parents=True, exist_ok=True)
        gfile = Gio.File.new_for_path(str(self.local_media_dir))
        launcher = Gtk.FileLauncher.new(gfile)
        root = self.get_root()
        parent = (
            self._parent
            if isinstance(self._parent, Gtk.Window)
            else (root if isinstance(root, Gtk.Window) else None)
        )
        launcher.launch(parent, None, None, None)

    def _on_location_selected(self, _listbox: Gtk.ListBox, row: Gtk.ListBoxRow | None) -> None:
        if row is None:
            return
        idx = row.get_index()
        if 0 <= idx < len(self._nav_entries):
            self._current_key, self._current_root = self._nav_entries[idx]
            self._current_remote = self._current_root
            is_remote = self._current_remote is not None
            self._search_query = ""
            self._search_entry.set_text("")
            self._mkdir_btn.set_sensitive(is_remote)
            self._search_entry.set_sensitive(is_remote)
            self._selected_remote_paths.clear()
            self._update_batch_bar()
            asyncio.create_task(self.refresh())

    async def refresh(self) -> None:
        self._refresh_gen += 1
        gen = self._refresh_gen
        self._rebuild_breadcrumbs()
        self._content_stack.set_visible_child_name("loading")

        if self._current_remote is None:
            try:
                entries = await asyncio.to_thread(
                    lambda: sorted(
                        (p for p in self.local_media_dir.iterdir() if p.is_file()),
                        key=lambda p: p.stat().st_mtime,
                        reverse=True,
                    )
                )
            except OSError as exc:
                if gen != self._refresh_gen:
                    return
                self._clear_list()
                self._show_files_status(
                    _("Could not read host folder"),
                    str(exc),
                    icon="dialog-error-symbolic",
                    button=_("Retry"),
                )
                return

            if gen != self._refresh_gen:
                return
            self._clear_list()
            if not entries:
                self._show_files_status(
                    _("Host Shared Folder is Empty"),
                    _("Files placed in the host shared folder will appear here."),
                )
                return
            for local_path in entries:
                try:
                    size_kb = local_path.stat().st_size // 1024
                except OSError:
                    size_kb = 0
                row = Adw.ActionRow(
                    title=GLib.markup_escape_text(local_path.name),
                    subtitle=f"{size_kb} KB",
                )
                push_btn = Gtk.Button(label=_("Send to Android"), valign=Gtk.Align.CENTER)
                push_btn.connect(
                    "clicked",
                    lambda _b, p=local_path: asyncio.create_task(
                        self.import_file(p, "/sdcard/Download")
                    ),
                )
                row.add_suffix(push_btn)
                self.file_list.append(row)
            self._content_stack.set_visible_child_name("list")
            return

        remote_dir = self._current_remote
        try:
            if self._search_query:
                all_entries = await self.service.search(self._search_query, root=remote_dir)
            else:
                all_entries = await self.service.list_dir(remote_dir)
        except Exception as exc:
            if gen != self._refresh_gen:
                return
            self._clear_list()
            self._show_files_status(
                _("Could not read Android folder"),
                f"{remote_dir}: {exc}",
                icon="dialog-error-symbolic",
                button=_("Retry"),
            )
            return

        if gen != self._refresh_gen:
            return
        self._clear_list()
        if not all_entries:
            if self._search_query:
                self._show_files_status(
                    _("No Matching Files"),
                    _("No matches for '{q}' in {dir}").format(q=self._search_query, dir=remote_dir),
                    icon="edit-find-symbolic",
                    button=_("Clear Search"),
                )
            else:
                self._show_files_status(
                    _("Folder is Empty"),
                    remote_dir,
                )
            return

        sorted_entries = sorted(all_entries, key=lambda e: (not e.is_dir, e.name.lower()))
        for entry in sorted_entries:
            check = Gtk.CheckButton(
                active=entry.path in self._selected_remote_paths,
                valign=Gtk.Align.CENTER,
            )

            def _on_select(btn: Gtk.CheckButton, p: str = entry.path) -> None:
                if btn.get_active():
                    self._selected_remote_paths.add(p)
                else:
                    self._selected_remote_paths.discard(p)
                self._update_batch_bar()

            check.connect("toggled", _on_select)
            self._row_checks.append(check)

            if entry.is_dir:
                row = Adw.ActionRow(
                    title=GLib.markup_escape_text(entry.name),
                    subtitle=GLib.markup_escape_text(entry.path),
                    activatable=True,
                )
                row.add_prefix(check)
                row.add_prefix(Gtk.Image(icon_name="folder-symbolic"))
                open_btn = Gtk.Button(
                    icon_name="go-next-symbolic",
                    tooltip_text=_("Open Folder"),
                    valign=Gtk.Align.CENTER,
                )
                set_accessible_label(open_btn, _("Open Folder"))
                open_btn.add_css_class("flat")
                open_btn.connect("clicked", lambda _b, p=entry.path: self._navigate_remote(p))
                row.connect("activated", lambda _r, p=entry.path: self._navigate_remote(p))
                row.add_suffix(open_btn)
            else:
                size_kb = entry.size // 1024
                row = Adw.ActionRow(
                    title=GLib.markup_escape_text(entry.name),
                    subtitle=GLib.markup_escape_text(f"{entry.path} · {size_kb} KB"),
                )
                row.add_prefix(check)
                pull_btn = Gtk.Button(label=_("Export"), valign=Gtk.Align.CENTER)
                pull_btn.connect(
                    "clicked",
                    lambda _b, rf=entry.path: self._pick_export_folder(rf),
                )
                row.add_suffix(pull_btn)

            ren_btn = Gtk.Button(
                icon_name="document-edit-symbolic",
                tooltip_text=_("Rename"),
                valign=Gtk.Align.CENTER,
            )
            set_accessible_label(ren_btn, _("Rename"))
            ren_btn.add_css_class("flat")
            ren_btn.connect(
                "clicked", lambda _b, p=entry.path, n=entry.name: self._prompt_rename(p, n)
            )
            row.add_suffix(ren_btn)

            del_btn = Gtk.Button(
                icon_name="user-trash-symbolic",
                tooltip_text=_("Delete"),
                valign=Gtk.Align.CENTER,
            )
            set_accessible_label(del_btn, _("Delete"))
            del_btn.add_css_class("flat")
            del_btn.connect(
                "clicked", lambda _b, p=entry.path, n=entry.name: self._confirm_delete(p, n)
            )
            row.add_suffix(del_btn)

            self.file_list.append(row)
        self._content_stack.set_visible_child_name("list")

    async def refresh_apps(self) -> None:
        self._apps_gen += 1
        gen = self._apps_gen
        self._apps_stack.set_visible_child_name("loading")
        try:
            apps: list[InstalledApp] = await self.app_service.list_apps(
                include_system=self._include_system_apps
            )
        except Exception as exc:
            if gen != self._apps_gen:
                return
            self._cached_apps = []
            self._clear_apps_list()
            self._show_apps_status(
                _("Could not load apps"),
                str(exc),
                icon="dialog-error-symbolic",
                button=_("Retry"),
            )
            return

        if gen != self._apps_gen:
            return
        self._cached_apps = apps
        self._render_apps_list()

    def _render_apps_list(self) -> None:
        self._clear_apps_list()
        query = self._app_search_query
        if query:
            apps = [
                a
                for a in self._cached_apps
                if query in a.display_name.lower() or query in a.package.lower()
            ]
        else:
            apps = list(self._cached_apps)

        if not apps:
            if query:
                self._show_apps_status(
                    _("No Matching Apps"),
                    _("No installed apps match '{q}'.").format(q=query),
                    icon="edit-find-symbolic",
                    button=_("Clear Search"),
                )
            else:
                self._show_apps_status(
                    _("No Installed Apps Found"),
                    _("Install an App Package or toggle Show System Apps."),
                )
            return

        for app in apps:
            row = Adw.ActionRow(
                title=GLib.markup_escape_text(app.display_name),
                subtitle=GLib.markup_escape_text(app.package),
            )

            launch_btn = Gtk.Button(
                icon_name="media-playback-start-symbolic",
                tooltip_text=_("Launch App"),
                valign=Gtk.Align.CENTER,
            )
            set_accessible_label(launch_btn, _("Launch App"))
            launch_btn.add_css_class("flat")
            launch_btn.connect(
                "clicked", lambda _b, a=app: asyncio.create_task(self._launch_app(a))
            )
            row.add_suffix(launch_btn)

            more_btn = Gtk.MenuButton(
                icon_name="view-more-symbolic",
                tooltip_text=_("App Actions"),
                valign=Gtk.Align.CENTER,
            )
            set_accessible_label(more_btn, _("App Actions"))
            more_btn.add_css_class("flat")
            more_btn.set_popover(self._build_app_actions_popover(app))
            row.add_suffix(more_btn)

            self.apps_list.append(row)
        self._apps_stack.set_visible_child_name("list")

    def _build_app_actions_popover(self, app: InstalledApp) -> Gtk.Popover:
        popover = Gtk.Popover()
        menu_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=2,
            margin_top=4,
            margin_bottom=4,
            margin_start=4,
            margin_end=4,
        )

        def _add_item(
            label: str, callback: Callable[[], None], *, destructive: bool = False
        ) -> None:
            btn = Gtk.Button(label=label, halign=Gtk.Align.FILL)
            btn.add_css_class("flat")
            if destructive:
                btn.add_css_class("destructive-action")
            lbl = btn.get_child()
            if isinstance(lbl, Gtk.Label):
                lbl.set_xalign(0)

            def _on_click(_b: Gtk.Button) -> None:
                popover.popdown()
                callback()

            btn.connect("clicked", _on_click)
            menu_box.append(btn)

        _add_item(_("Force Stop"), lambda a=app: asyncio.create_task(self._force_stop_app(a)))
        _add_item(
            _("Clear Cache"),
            lambda a=app: asyncio.create_task(self._clear_app_cache(a)),
        )
        _add_item(_("Export Desktop Shortcut"), lambda a=app: self._export_shortcut(a))
        menu_box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        _add_item(
            _("Clear Data…"),
            lambda a=app: self._confirm_clear_app_data(a),
            destructive=True,
        )
        if not app.is_system:
            _add_item(
                _("Uninstall…"),
                lambda a=app: self._confirm_uninstall_app(a),
                destructive=True,
            )

        popover.set_child(menu_box)
        return popover

    async def _launch_app(self, app: InstalledApp) -> None:
        try:
            await self.app_service.launch_app(app.package)
            self._toast(_("Launched {name}").format(name=app.display_name))
        except Exception as exc:
            self._toast(_("Could not launch {name}: {err}").format(name=app.display_name, err=exc))

    async def _force_stop_app(self, app: InstalledApp) -> None:
        try:
            await self.app_service.force_stop(app.package)
            self._toast(_("Force stopped {name}").format(name=app.display_name))
        except Exception as exc:
            self._toast(_("Force stop failed: {err}").format(err=exc))

    async def _clear_app_cache(self, app: InstalledApp) -> None:
        try:
            await self.app_service.clear_cache(app.package)
            self._toast(_("Cleared cache for {name}").format(name=app.display_name))
        except Exception as exc:
            self._toast(_("Clear cache failed: {err}").format(err=exc))

    def _clear_list(self) -> None:
        self._row_checks.clear()
        while child := self.file_list.get_first_child():
            self.file_list.remove(child)

    def _clear_apps_list(self) -> None:
        while child := self.apps_list.get_first_child():
            self.apps_list.remove(child)

    def _add_placeholder(self, text: str) -> None:
        row = Adw.ActionRow(title=GLib.markup_escape_text(text))
        row.set_sensitive(False)
        self.file_list.append(row)

    def _prompt_mkdir(self) -> None:
        if not self._current_remote:
            self._toast(_("Select an Android folder first."))
            return
        parent_dir = self._current_remote
        dialog = Adw.AlertDialog(
            heading=_("New Folder"),
            body=_("Create a new folder inside {dir}").format(dir=parent_dir),
        )
        entry = Gtk.Entry(placeholder_text=_("Folder name"))
        dialog.set_extra_child(entry)
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("create", _("Create"))
        dialog.set_response_appearance("create", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("create")
        dialog.set_close_response("cancel")

        def _respond(_d, resp: str) -> None:
            if resp == "create":
                name = entry.get_text().strip()
                if name:
                    asyncio.create_task(self._do_mkdir(parent_dir, name))

        dialog.connect("response", _respond)
        dialog.present(self)

    async def _do_mkdir(self, parent_dir: str, name: str) -> None:
        try:
            await self.service.mkdir(parent_dir, name)
            self._toast(_("Created folder '{name}'").format(name=name))
            await self.refresh()
        except Exception as exc:
            self._toast(_("Could not create folder: {err}").format(err=exc))

    def _prompt_rename(self, remote_path: str, current_name: str) -> None:
        dialog = Adw.AlertDialog(
            heading=_("Rename '{name}'").format(name=current_name),
            body=_("Enter a new name:"),
        )
        entry = Gtk.Entry(text=current_name)
        dialog.set_extra_child(entry)
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("rename", _("Rename"))
        dialog.set_response_appearance("rename", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("rename")
        dialog.set_close_response("cancel")

        def _respond(_d, resp: str) -> None:
            if resp == "rename":
                new_name = entry.get_text().strip()
                if new_name and new_name != current_name:
                    asyncio.create_task(self._do_rename(remote_path, new_name))

        dialog.connect("response", _respond)
        dialog.present(self)

    async def _do_rename(self, remote_path: str, new_name: str) -> None:
        try:
            await self.service.rename(remote_path, new_name)
            self._toast(_("Renamed to '{name}'").format(name=new_name))
            await self.refresh()
        except Exception as exc:
            self._toast(_("Rename failed: {err}").format(err=exc))

    def _confirm_delete(self, remote_path: str, name: str) -> None:
        dialog = Adw.AlertDialog(
            heading=_("Delete '{name}'?").format(name=name),
            body=_("This permanently deletes {path} inside the Android Instance.").format(
                path=remote_path
            ),
        )
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("delete", _("Delete"))
        dialog.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect(
            "response",
            lambda _d, r: (
                asyncio.create_task(self._do_delete([remote_path])) if r == "delete" else None
            ),
        )
        dialog.present(self)

    def _confirm_batch_delete(self) -> None:
        targets = sorted(self._selected_remote_paths)
        if not targets:
            return
        dialog = Adw.AlertDialog(
            heading=_("Delete {n} Selected Items?").format(n=len(targets)),
            body=_("This permanently deletes the selected items inside the Android Instance."),
        )
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("delete", _("Delete All"))
        dialog.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect(
            "response",
            lambda _d, r: asyncio.create_task(self._do_delete(targets)) if r == "delete" else None,
        )
        dialog.present(self)

    async def _do_delete(self, paths: list[str]) -> None:
        errors: list[str] = []
        for path in paths:
            try:
                await self.service.delete(path)
                self._selected_remote_paths.discard(path)
            except Exception as exc:
                errors.append(f"{Path(path).name}: {exc}")
        self._update_batch_bar()
        if errors:
            self._toast(_("Some deletions failed: {err}").format(err="; ".join(errors[:2])))
        else:
            self._toast(_("Deleted {n} item(s)").format(n=len(paths)))
        await self.refresh()

    def _export_shortcut(self, app: InstalledApp) -> None:
        try:
            out = self.app_service.export_desktop_shortcut(
                app.package,
                instance_id=self.instance_id,
                instance_name=self.instance_name,
                app_label=app.display_name,
            )
            self._toast(_("Saved desktop shortcut: {name}").format(name=out.name))
        except Exception as exc:
            self._toast(_("Could not export shortcut: {err}").format(err=exc))

    def _confirm_clear_app_data(self, app: InstalledApp) -> None:
        dialog = Adw.AlertDialog(
            heading=_("Clear Data for {name}?").format(name=app.display_name),
            body=_("This resets {pkg} and removes its local cache and login state.").format(
                pkg=app.package
            ),
        )
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("clear", _("Clear Data"))
        dialog.set_response_appearance("clear", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        async def _run() -> None:
            try:
                await self.app_service.clear_data(app.package)
                self._toast(_("Cleared data for {name}").format(name=app.display_name))
            except Exception as exc:
                self._toast(_("Clear data failed: {err}").format(err=exc))

        dialog.connect(
            "response", lambda _d, r: asyncio.create_task(_run()) if r == "clear" else None
        )
        dialog.present(self)

    def _confirm_uninstall_app(self, app: InstalledApp) -> None:
        dialog = Adw.AlertDialog(
            heading=_("Uninstall {name}?").format(name=app.display_name),
            body=_("Uninstall {pkg} from this Android Instance?").format(pkg=app.package),
        )
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("uninstall", _("Uninstall"))
        dialog.set_response_appearance("uninstall", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        async def _run() -> None:
            try:
                await self.app_service.uninstall(app.package)
                self._toast(_("Uninstalled {name}").format(name=app.display_name))
                await self.refresh_apps()
            except Exception as exc:
                self._toast(_("Uninstall failed: {err}").format(err=exc))

        dialog.connect(
            "response", lambda _d, r: asyncio.create_task(_run()) if r == "uninstall" else None
        )
        dialog.present(self)

    def _pick_import_files(self) -> None:
        dialog = Gtk.FileDialog(title=_("Import Files to Android"))
        target_dir = self._current_remote or "/sdcard/Download"

        def on_open(dlg: Gtk.FileDialog, result) -> None:
            try:
                files = dlg.open_multiple_finish(result)
                for idx in range(files.get_n_items()):
                    gf = files.get_item(idx)
                    if gf and gf.get_path():
                        asyncio.create_task(self.import_file(Path(gf.get_path()), target_dir))
            except GLib.Error:
                pass

        dialog.open_multiple(self._parent, None, on_open)

    def _pick_install_packages(self) -> None:
        dialog = Gtk.FileDialog(title=_("Install App Packages"))
        filt = Gtk.FileFilter()
        patterns = [f"*{ext}" for ext in SUPPORTED_EXTENSIONS]
        filt.set_name(_("Android Packages ({pats})").format(pats=", ".join(patterns)))
        for pat in patterns:
            filt.add_pattern(pat)
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(filt)
        dialog.set_filters(filters)
        dialog.set_default_filter(filt)

        def on_open(dlg: Gtk.FileDialog, result) -> None:
            try:
                files = dlg.open_multiple_finish(result)
                for idx in range(files.get_n_items()):
                    gf = files.get_item(idx)
                    if gf and gf.get_path():
                        self.coordinator.enqueue_install(Path(gf.get_path()))
            except GLib.Error:
                pass

        dialog.open_multiple(self._parent, None, on_open)

    def _pick_export_folder(self, remote_file: str) -> None:
        dialog = Gtk.FileDialog(title=_("Select Export Folder"))
        dialog.set_initial_folder(Gio.File.new_for_path(str(self.local_media_dir)))

        def on_folder(dlg: Gtk.FileDialog, result) -> None:
            try:
                gfile = dlg.select_folder_finish(result)
                if gfile and gfile.get_path():
                    asyncio.create_task(self.export_file(remote_file, Path(gfile.get_path())))
            except GLib.Error:
                pass

        dialog.select_folder(self._parent, None, on_folder)

    def _pick_batch_export_folder(self) -> None:
        targets = sorted(self._selected_remote_paths)
        if not targets:
            return
        dialog = Gtk.FileDialog(
            title=_("Select Export Folder for {n} Items").format(n=len(targets))
        )
        dialog.set_initial_folder(Gio.File.new_for_path(str(self.local_media_dir)))

        def on_folder(dlg: Gtk.FileDialog, result) -> None:
            try:
                gfile = dlg.select_folder_finish(result)
                if gfile and gfile.get_path():
                    dest = Path(gfile.get_path())
                    for rf in targets:
                        self.coordinator.enqueue_pull(rf, dest)
                    self._selected_remote_paths.clear()
                    for chk in list(self._row_checks):
                        chk.set_active(False)
                    self._update_batch_bar()
            except GLib.Error:
                pass

        dialog.select_folder(self._parent, None, on_folder)

    async def import_file(self, local_path: Path, remote_dir: str) -> None:
        self.coordinator.enqueue_push(local_path, remote_dir)

    async def export_file(self, remote_file: str, local_dir: Path) -> None:
        self.coordinator.enqueue_pull(remote_file, local_dir)

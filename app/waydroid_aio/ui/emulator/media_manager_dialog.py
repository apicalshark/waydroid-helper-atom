"""Pure-Libadwaita ADB-backed two-way Media Manager dialog."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from gettext import gettext as _
from pathlib import Path

from gi.repository import Adw, Gio, GLib, Gtk

from waydroid_aio.core.host import aio_shared_dir
from waydroid_aio.core.media_service import MediaService
from waydroid_aio.core.transfer_coordinator import (
    TransferCoordinator,
    TransferTask,
    build_breadcrumbs,
)

ANDROID_LOCATIONS: list[tuple[str, str, str]] = [
    ("pictures", _("Android Pictures"), "/sdcard/Pictures"),
    ("movies", _("Android Movies"), "/sdcard/Movies"),
    ("downloads", _("Android Downloads"), "/sdcard/Download"),
]


class MediaManagerDialog(Adw.Dialog):
    """Two-way media browser between Linux host and Android `/sdcard/*` via `MediaService`."""

    def __init__(
        self,
        parent: Gtk.Window,
        *,
        serial: str,
        instance_name: str | None = None,
        local_media_dir: Path | None = None,
        notify: Callable[[str], None] | None = None,
        coordinator: TransferCoordinator | None = None,
    ) -> None:
        display_target = instance_name or serial
        super().__init__(
            title=_("Media Manager — {target}").format(target=display_target),
            content_width=760,
            content_height=520,
        )
        self._parent = parent
        self.serial = serial
        self.instance_name = display_target
        self.service = MediaService(serial)
        self._notify = notify
        self.coordinator = coordinator or TransferCoordinator(lambda: self.serial)
        self.local_media_dir = local_media_dir or aio_shared_dir()
        self.local_media_dir.mkdir(parents=True, exist_ok=True)
        self._current_key: str = "pictures"
        self._current_root: str | None = "/sdcard/Pictures"
        self._current_remote: str | None = "/sdcard/Pictures"
        self._refresh_gen: int = 0
        self._banner_task_id: str | None = None
        self._banner_mode: str = "none"

        self.toast_overlay = Adw.ToastOverlay()
        split = Adw.NavigationSplitView(min_sidebar_width=190, max_sidebar_width=260)

        # Sidebar page
        sidebar_tv = Adw.ToolbarView()
        sidebar_tv.add_top_bar(Adw.HeaderBar(show_end_title_buttons=False))

        nav_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        nav_list.add_css_class("navigation-sidebar")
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

        header = Adw.HeaderBar()
        import_btn = Gtk.Button(label=_("Import to Android"))
        import_btn.add_css_class("suggested-action")
        import_btn.connect("clicked", lambda *_: self._pick_import_file())
        header.pack_start(import_btn)

        open_host_btn = Gtk.Button(
            icon_name="folder-open-symbolic",
            tooltip_text=_("Open Host Shared Folder"),
        )
        open_host_btn.connect("clicked", lambda *_: self._open_host_shared_folder())
        header.pack_end(open_host_btn)

        refresh_btn = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text=_("Refresh"))
        refresh_btn.connect("clicked", lambda *_: asyncio.create_task(self.refresh()))
        header.pack_end(refresh_btn)
        tv.add_top_bar(header)

        # Persistent Libadwaita transfer progress / retry banner
        self.transfer_banner = Adw.Banner()
        self.transfer_banner.set_revealed(False)
        self.transfer_banner.connect("button-clicked", self._on_banner_action)
        tv.add_top_bar(self.transfer_banner)

        content_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0, hexpand=True)

        # Breadcrumb bar for Android subfolder navigation
        self.breadcrumb_box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=4,
            margin_top=6,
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

        content_box.append(self._content_stack)
        tv.set_content(content_box)
        split.set_content(Adw.NavigationPage.new(tv, self.instance_name))

        self.toast_overlay.set_child(split)
        self.set_child(self.toast_overlay)

        self.coordinator.on("changed", self._sync_transfer_banner)
        self.coordinator.on("completed", self._on_transfer_completed)
        self.coordinator.on("failed", self._on_transfer_failed)
        self.connect("closed", self._on_closed)

        nav_list.select_row(nav_list.get_row_at_index(1))
        self._sync_transfer_banner()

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
            self._banner_mode = "retry"
            self.transfer_banner.set_title(
                _("Failed: {label} — {err}").format(label=task.label, err=task.error)
            )
            self.transfer_banner.set_button_label(_("Retry"))
            self.transfer_banner.set_revealed(True)
            return
        self._banner_task_id = None
        self._banner_mode = "none"
        self.transfer_banner.set_revealed(False)

    def _on_banner_action(self, *_args) -> None:
        if not self._banner_task_id:
            return
        if self._banner_mode == "cancel":
            self.coordinator.cancel_task(self._banner_task_id)
        elif self._banner_mode == "retry":
            self.coordinator.retry_task(self._banner_task_id)

    def _on_transfer_completed(self, task: TransferTask) -> None:
        if task.kind == "push":
            self._toast(
                _("Imported {src} to {dst}").format(
                    src=Path(task.source).name, dst=task.destination
                )
            )
            asyncio.create_task(self.refresh())
        elif task.kind == "pull":
            self._toast(_("Exported to {path}").format(path=task.destination))

    def _on_transfer_failed(self, task: TransferTask) -> None:
        self._toast(_("{label} failed: {err}").format(label=task.label, err=task.error))

    def _rebuild_breadcrumbs(self) -> None:
        while child := self.breadcrumb_box.get_first_child():
            self.breadcrumb_box.remove(child)
        if not self._current_root or not self._current_remote:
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
        self._current_remote = remote_path
        asyncio.create_task(self.refresh())

    def _toast(self, msg: str) -> None:
        self.toast_overlay.add_toast(Adw.Toast.new(msg))

    def _open_host_shared_folder(self) -> None:
        self.local_media_dir.mkdir(parents=True, exist_ok=True)
        gfile = Gio.File.new_for_path(str(self.local_media_dir))
        launcher = Gtk.FileLauncher.new(gfile)
        launcher.launch(self._parent, None, None, None)

    def _on_location_selected(self, _listbox: Gtk.ListBox, row: Gtk.ListBoxRow | None) -> None:
        if row is None:
            return
        idx = row.get_index()
        if 0 <= idx < len(self._nav_entries):
            self._current_key, self._current_root = self._nav_entries[idx]
            self._current_remote = self._current_root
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
                self._add_placeholder(_("Could not read host folder: {err}").format(err=exc))
                self._content_stack.set_visible_child_name("list")
                return

            if gen != self._refresh_gen:
                return
            self._clear_list()
            if not entries:
                self._add_placeholder(_("No files in the host shared folder yet."))
                self._content_stack.set_visible_child_name("list")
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
            all_entries = await self.service.list_dir(remote_dir)
        except Exception as exc:
            if gen != self._refresh_gen:
                return
            self._clear_list()
            self._add_placeholder(_("Could not read {dir}: {err}").format(dir=remote_dir, err=exc))
            self._content_stack.set_visible_child_name("list")
            return

        if gen != self._refresh_gen:
            return
        self._clear_list()
        if not all_entries:
            self._add_placeholder(_("Folder is empty: {dir}").format(dir=remote_dir))
            self._content_stack.set_visible_child_name("list")
            return

        # Directories first, then files alphabetically
        sorted_entries = sorted(all_entries, key=lambda e: (not e.is_dir, e.name.lower()))
        for entry in sorted_entries:
            if entry.is_dir:
                row = Adw.ActionRow(
                    title=GLib.markup_escape_text(entry.name),
                    subtitle=GLib.markup_escape_text(entry.path),
                    activatable=True,
                )
                row.add_prefix(Gtk.Image(icon_name="folder-symbolic"))
                open_btn = Gtk.Button(
                    icon_name="go-next-symbolic",
                    tooltip_text=_("Open Folder"),
                    valign=Gtk.Align.CENTER,
                )
                open_btn.add_css_class("flat")
                open_btn.connect("clicked", lambda _b, p=entry.path: self._navigate_remote(p))
                row.connect("activated", lambda _r, p=entry.path: self._navigate_remote(p))
                row.add_suffix(open_btn)
                self.file_list.append(row)
            else:
                size_kb = entry.size // 1024
                row = Adw.ActionRow(
                    title=GLib.markup_escape_text(entry.name),
                    subtitle=GLib.markup_escape_text(f"{entry.path} · {size_kb} KB"),
                )
                pull_btn = Gtk.Button(label=_("Export to Linux"), valign=Gtk.Align.CENTER)
                pull_btn.connect(
                    "clicked",
                    lambda _b, rf=entry.path: self._pick_export_folder(rf),
                )
                row.add_suffix(pull_btn)
                self.file_list.append(row)
        self._content_stack.set_visible_child_name("list")

    def _clear_list(self) -> None:
        while child := self.file_list.get_first_child():
            self.file_list.remove(child)

    def _add_placeholder(self, text: str) -> None:
        row = Adw.ActionRow(title=GLib.markup_escape_text(text))
        row.set_sensitive(False)
        self.file_list.append(row)

    def _pick_import_file(self) -> None:
        dialog = Gtk.FileDialog(title=_("Import File to Android"))
        target_dir = self._current_remote or "/sdcard/Download"

        def on_open(dlg: Gtk.FileDialog, result) -> None:
            try:
                gfile = dlg.open_finish(result)
                if gfile and gfile.get_path():
                    asyncio.create_task(self.import_file(Path(gfile.get_path()), target_dir))
            except GLib.Error:
                pass

        dialog.open(self._parent, None, on_open)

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

    async def import_file(self, local_path: Path, remote_dir: str) -> None:
        self.coordinator.enqueue_push(local_path, remote_dir)

    async def export_file(self, remote_file: str, local_dir: Path) -> None:
        self.coordinator.enqueue_pull(remote_file, local_dir)

"""Pure-Libadwaita dialog for downloading or importing Android images into the Base Image Pool."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from gettext import gettext as _
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gio, GLib, Gtk

from waydroid_aio.core.base_image_service import (
    BaseImageCancelledError,
    BaseImageService,
    ImageProgress,
    detect_images_in_folder,
)
from waydroid_aio.core.bridge_client import BridgeClient
from waydroid_aio.core.instance_store import InstanceConfig, InstanceStore
from waydroid_aio.core.log import logger
from waydroid_aio.core.transfer_controller import SingleFlightTransferController
from waydroid_aio.ui.a11y import set_accessible_label


class BaseImageDialog(Adw.Dialog):
    """Download GAPPS/VANILLA images unprivileged via BaseImageService or import local images."""

    def __init__(
        self,
        parent: Gtk.Window | None,
        store: InstanceStore,
        *,
        bridge: BridgeClient | None = None,
        target_instance: InstanceConfig | None = None,
        reason: str | None = None,
        on_complete: Callable[[], None] | None = None,
        image_service: BaseImageService | None = None,
    ) -> None:
        super().__init__(
            title=_("Base Image Pool"),
            content_width=560,
            content_height=540,
        )
        self._parent = parent
        self.store = store
        self.bridge = bridge
        self.target_instance = target_instance
        self._on_complete = on_complete
        self._image_service = image_service or BaseImageService()
        self._cancel_events: dict[int, threading.Event] = {}
        self._closed: bool = False
        self._transfer_controller = SingleFlightTransferController()
        self._version_fetch_gen: int = 0
        self._pulse_id: int = 0
        self._downloading: bool = False
        self._system_type: str = "GAPPS"
        self._ui_lock = threading.Lock()
        self._pending_progress: tuple[int | None, ImageProgress] | None = None
        self._progress_idle_scheduled: bool = False
        self._pending_logs: list[tuple[int | None, str]] = []
        self._log_idle_scheduled: bool = False

        toolbar_view = Adw.ToolbarView()
        header = Adw.HeaderBar(show_end_title_buttons=False, show_start_title_buttons=False)

        self.close_btn = Gtk.Button(label=_("_Close"), use_underline=True)
        self.close_btn.connect("clicked", self._on_close_clicked)
        header.pack_start(self.close_btn)

        self.download_btn = Gtk.Button(label=_("_Download Images"), use_underline=True)
        self.download_btn.add_css_class("suggested-action")
        self.download_btn.connect("clicked", lambda *_: asyncio.create_task(self._start_download()))
        header.pack_end(self.download_btn)
        toolbar_view.add_top_bar(header)

        if reason:
            reason_banner = Adw.Banner(title=reason, revealed=True)
            toolbar_view.add_top_bar(reason_banner)

        page = Adw.PreferencesPage()

        target_dir = self._target_images_dir()
        variant_group = Adw.PreferencesGroup(
            title=_("Android Image Variant"),
            description=_(
                "Images are downloaded without administrator privileges into {path} and "
                "shared read-only across Android Instances."
            ).format(path=target_dir),
        )

        self.gapps_radio = Gtk.CheckButton(active=True, valign=Gtk.Align.CENTER)
        gapps_row = Adw.ActionRow(
            title=_("GAPPS (Google Play Included)"),
            subtitle=_("Recommended for apps and games requiring Google Play Services."),
        )
        gapps_row.add_prefix(self.gapps_radio)
        gapps_row.set_activatable_widget(self.gapps_radio)
        self.gapps_radio.connect("toggled", self._on_variant_toggled)
        variant_group.add(gapps_row)

        self.vanilla_radio = Gtk.CheckButton(group=self.gapps_radio, valign=Gtk.Align.CENTER)
        vanilla_row = Adw.ActionRow(
            title=_("VANILLA (AOSP / LineageOS)"),
            subtitle=_("Lightweight build without Google apps; pair with MicroG via Extensions."),
        )
        vanilla_row.add_prefix(self.vanilla_radio)
        vanilla_row.set_activatable_widget(self.vanilla_radio)
        variant_group.add(vanilla_row)

        self._sys_versions: list[str] = ["Latest"]
        self._vnd_versions: list[str] = ["Latest"]

        ota_expander = Adw.ExpanderRow(
            title=_("Custom OTA & Version"),
            subtitle=_("Optional HTTPS manifest overrides and build version selection."),
            use_markup=False,
        )
        self.sys_ota_entry = Adw.EntryRow(title=_("System OTA URL (HTTPS)"))
        self.vnd_ota_entry = Adw.EntryRow(title=_("Vendor OTA URL (HTTPS)"))
        ota_expander.add_row(self.sys_ota_entry)
        ota_expander.add_row(self.vnd_ota_entry)

        fetch_row = Adw.ActionRow(
            title=_("Manifest Versions"),
            subtitle=_("Query available builds from the selected OTA manifests."),
        )
        self.fetch_versions_btn = Gtk.Button(label=_("Fetch Versions"), valign=Gtk.Align.CENTER)
        self.fetch_versions_btn.connect(
            "clicked", lambda *_: asyncio.create_task(self._fetch_versions())
        )
        fetch_row.add_suffix(self.fetch_versions_btn)
        ota_expander.add_row(fetch_row)

        self.sys_version_model = Gtk.StringList.new(self._sys_versions)
        self.sys_version_combo = Adw.ComboRow(
            title=_("System Version"),
            model=self.sys_version_model,
        )
        ota_expander.add_row(self.sys_version_combo)

        self.vnd_version_model = Gtk.StringList.new(self._vnd_versions)
        self.vnd_version_combo = Adw.ComboRow(
            title=_("Vendor Version"),
            model=self.vnd_version_model,
        )
        ota_expander.add_row(self.vnd_version_combo)
        variant_group.add(ota_expander)
        page.add(variant_group)

        # Local import group
        local_group = Adw.PreferencesGroup(title=_("Local Import"))

        folder_row = Adw.ActionRow(
            title=_("Import From Folder"),
            subtitle=_("Auto-detect system.img and vendor.img inside a local folder."),
        )
        self.import_folder_btn = Gtk.Button(label=_("Choose Folder…"), valign=Gtk.Align.CENTER)
        self.import_folder_btn.connect("clicked", lambda *_: self.pick_local_folder())
        folder_row.add_suffix(self.import_folder_btn)
        folder_row.set_activatable_widget(self.import_folder_btn)
        local_group.add(folder_row)

        import_row = Adw.ActionRow(
            title=_("Import Individual Files"),
            subtitle=_("Pick system.img and vendor.img separately."),
        )
        self.import_btn = Gtk.Button(label=_("Choose Files…"), valign=Gtk.Align.CENTER)
        self.import_btn.connect("clicked", lambda *_: self.pick_local_images())
        import_row.add_suffix(self.import_btn)
        import_row.set_activatable_widget(self.import_btn)
        local_group.add(import_row)
        page.add(local_group)

        # Progress and expandable log group
        progress_group = Adw.PreferencesGroup(title=_("Progress"))
        progress_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)

        self.status_label = Gtk.Label(
            label=_("Ready. Select a variant and click Download Images, or import local files."),
            wrap=True,
            xalign=0,
        )
        self.status_label.add_css_class("dimmed")
        progress_box.append(self.status_label)

        self.progress = Gtk.ProgressBar(show_text=True, text=_("Idle"))
        set_accessible_label(self.progress, _("Base Image Pool Download Progress"))
        progress_box.append(self.progress)

        self.log_expander = Gtk.Expander(label=_("Details"), expanded=False)
        log_frame = Gtk.Frame()
        log_scroll = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
        log_scroll.set_min_content_height(140)
        self.log_buffer = Gtk.TextBuffer()
        self.log_view = Gtk.TextView(
            buffer=self.log_buffer,
            editable=False,
            cursor_visible=False,
            monospace=True,
            wrap_mode=Gtk.WrapMode.WORD_CHAR,
            margin_top=6,
            margin_bottom=6,
            margin_start=8,
            margin_end=8,
        )
        log_scroll.set_child(self.log_view)
        log_frame.set_child(log_scroll)
        self.log_expander.set_child(log_frame)
        progress_box.append(self.log_expander)

        progress_group.add(progress_box)
        page.add(progress_group)

        toolbar_view.set_content(page)
        self.set_child(toolbar_view)
        self.set_default_widget(self.download_btn)
        self.connect("close-attempt", self._on_close_attempt)
        self.connect("closed", self._on_closed)

    def _target_images_dir(self) -> Path:
        if self.target_instance is not None:
            return self.target_instance.effective_images_path(self.store.aio_home)
        return self.store.image_pool_dir

    def _on_variant_toggled(self, _btn: Gtk.CheckButton) -> None:
        new_type = "GAPPS" if self.gapps_radio.get_active() else "VANILLA"
        if new_type == self._system_type:
            return
        self._system_type = new_type
        self._version_fetch_gen += 1
        self._sys_versions = ["Latest"]
        self._vnd_versions = ["Latest"]
        self.sys_version_model = Gtk.StringList.new(self._sys_versions)
        self.sys_version_combo.set_model(self.sys_version_model)
        self.sys_version_combo.set_selected(0)
        self.vnd_version_model = Gtk.StringList.new(self._vnd_versions)
        self.vnd_version_combo.set_model(self.vnd_version_model)
        self.vnd_version_combo.set_selected(0)

    def _append_log(self, line: str) -> None:
        end_iter = self.log_buffer.get_end_iter()
        self.log_buffer.insert(end_iter, line)
        mark = self.log_buffer.create_mark(None, self.log_buffer.get_end_iter(), False)
        self.log_view.scroll_to_mark(mark, 0.0, False, 0.0, 0.0)

    def _start_pulse(self) -> None:
        if self._pulse_id:
            return

        def pulse() -> bool:
            if not self._downloading:
                self._pulse_id = 0
                return GLib.SOURCE_REMOVE
            self.progress.pulse()
            return GLib.SOURCE_CONTINUE

        self._pulse_id = GLib.timeout_add(140, pulse)

    def _stop_pulse(self) -> None:
        if self._pulse_id:
            GLib.source_remove(self._pulse_id)
            self._pulse_id = 0

    def _set_busy(self, busy: bool) -> None:
        self._downloading = busy
        self.set_can_close(not busy)
        self.download_btn.set_sensitive(not busy)
        self.import_btn.set_sensitive(not busy)
        self.import_folder_btn.set_sensitive(not busy)
        self.gapps_radio.set_sensitive(not busy)
        self.vanilla_radio.set_sensitive(not busy)
        self.sys_ota_entry.set_sensitive(not busy)
        self.vnd_ota_entry.set_sensitive(not busy)
        self.fetch_versions_btn.set_sensitive(not busy)
        self.sys_version_combo.set_sensitive(not busy)
        self.vnd_version_combo.set_sensitive(not busy)
        self.close_btn.set_label(_("_Cancel") if busy else _("_Close"))

    def _on_progress_from_thread(
        self, prog: ImageProgress, transfer_gen: int | None = None
    ) -> None:
        with self._ui_lock:
            self._pending_progress = (transfer_gen, prog)
            if self._progress_idle_scheduled:
                return
            self._progress_idle_scheduled = True

        def _apply() -> bool:
            with self._ui_lock:
                entry = self._pending_progress
                self._pending_progress = None
                self._progress_idle_scheduled = False
            if entry is None or self._closed:
                return GLib.SOURCE_REMOVE
            gen, latest = entry
            if gen is not None and gen != self._transfer_controller.generation:
                return GLib.SOURCE_REMOVE
            self._stop_pulse()
            self.progress.set_fraction(max(0.0, min(1.0, latest.fraction)))
            self.progress.set_text(f"{latest.fraction * 100:.0f}%")
            self.status_label.set_label(latest.message)
            return GLib.SOURCE_REMOVE

        GLib.idle_add(_apply)

    def _on_log_from_thread(self, line: str, transfer_gen: int | None = None) -> None:
        with self._ui_lock:
            self._pending_logs.append((transfer_gen, line))
            if self._log_idle_scheduled:
                return
            self._log_idle_scheduled = True

        def _apply() -> bool:
            with self._ui_lock:
                entries = list(self._pending_logs)
                self._pending_logs.clear()
                self._log_idle_scheduled = False
            if self._closed:
                return GLib.SOURCE_REMOVE
            active_gen = self._transfer_controller.generation
            batch = "".join(msg for gen, msg in entries if gen is None or gen == active_gen)
            if batch:
                self._append_log(batch)
            return GLib.SOURCE_REMOVE

        GLib.idle_add(_apply)

    def _selected_ota_options(self) -> tuple[str | None, str | None, str | None, str | None]:
        sys_url = self.sys_ota_entry.get_text().strip() or None
        vnd_url = self.vnd_ota_entry.get_text().strip() or None
        sys_idx = int(self.sys_version_combo.get_selected())
        vnd_idx = int(self.vnd_version_combo.get_selected())
        sys_ver = self._sys_versions[sys_idx] if 0 < sys_idx < len(self._sys_versions) else None
        vnd_ver = self._vnd_versions[vnd_idx] if 0 < vnd_idx < len(self._vnd_versions) else None
        return sys_url, vnd_url, sys_ver, vnd_ver

    async def _fetch_versions(self) -> None:
        if self._downloading or self._transfer_controller.is_busy:
            return
        self._version_fetch_gen += 1
        fetch_gen = self._version_fetch_gen
        variant = self._system_type
        sys_url = self.sys_ota_entry.get_text().strip() or None
        vnd_url = self.vnd_ota_entry.get_text().strip() or None
        self.fetch_versions_btn.set_sensitive(False)
        self.status_label.set_label(_("Fetching available OTA manifest versions…"))
        try:
            sys_entries, vnd_entries = await asyncio.to_thread(
                self._image_service.fetch_manifest_versions,
                variant,
                system_ota_url=sys_url,
                vendor_ota_url=vnd_url,
            )
            if fetch_gen != self._version_fetch_gen or variant != self._system_type:
                return
            self._sys_versions = ["Latest"] + [e.version or e.filename for e in sys_entries]
            self._vnd_versions = ["Latest"] + [e.version or e.filename for e in vnd_entries]
            self.sys_version_model = Gtk.StringList.new(self._sys_versions)
            self.sys_version_combo.set_model(self.sys_version_model)
            self.sys_version_combo.set_selected(0)
            self.vnd_version_model = Gtk.StringList.new(self._vnd_versions)
            self.vnd_version_combo.set_model(self.vnd_version_model)
            self.vnd_version_combo.set_selected(0)
            self.status_label.set_label(
                _("Found {sys_n} system and {vnd_n} vendor builds.").format(
                    sys_n=len(sys_entries), vnd_n=len(vnd_entries)
                )
            )
        except Exception as exc:
            if fetch_gen != self._version_fetch_gen:
                return
            self.status_label.set_label(
                _("Failed to fetch manifest versions: {err}").format(err=exc)
            )
            self._append_log(f"[ERROR] {exc}\n")
        finally:
            self.fetch_versions_btn.set_sensitive(not self._downloading)

    async def _start_download(self) -> None:
        if self._downloading or self._transfer_controller.is_busy:
            return
        variant = self._system_type
        target_images_dir = self._target_images_dir()
        sys_url, vnd_url, sys_ver, vnd_ver = self._selected_ota_options()
        cancel_event = threading.Event()

        async def _run(gen: int, _ctrl_cancel: asyncio.Event) -> None:
            self._set_busy(True)
            self._cancel_events[gen] = cancel_event
            self.log_buffer.set_text("")
            self.progress.set_fraction(0.0)
            self.progress.set_text(_("Downloading {variant}…").format(variant=variant))
            self.status_label.set_label(
                _(
                    "Downloading and verifying {variant} Android images (approx. 700 MB – 1.2 GB)…"
                ).format(variant=variant)
            )
            self._start_pulse()

            def _dl_progress(prog: ImageProgress) -> None:
                self._on_progress_from_thread(prog, gen)

            def _dl_log(line: str) -> None:
                self._on_log_from_thread(line, gen)

            try:
                await asyncio.to_thread(
                    self._image_service.download_images,
                    variant,
                    target_images_dir,
                    progress_cb=_dl_progress,
                    log_cb=_dl_log,
                    cancel_event=cancel_event,
                    system_ota_url=sys_url,
                    vendor_ota_url=vnd_url,
                    system_version=sys_ver,
                    vendor_version=vnd_ver,
                )
            except BaseImageCancelledError:
                raise asyncio.CancelledError() from None
            finally:
                self._cancel_events.pop(gen, None)
                if self._transfer_controller.generation == gen:
                    self._set_busy(False)

        def _on_success(_res: object) -> None:
            self._stop_pulse()
            self.progress.set_fraction(1.0)
            self.progress.set_text(_("Completed (100%)"))
            self.status_label.set_label(
                _("Android {variant} images are ready in {path}.").format(
                    variant=variant, path=target_images_dir
                )
            )
            if self._on_complete:
                self._on_complete()

        def _on_cancelled() -> None:
            self._stop_pulse()
            self.progress.set_text(_("Cancelled"))
            self.status_label.set_label(_("Image download was cancelled."))

        def _on_error(exc: Exception) -> None:
            self._stop_pulse()
            logger.exception("Base image download failed: %s", exc)
            self._append_log(f"\n[ERROR] {exc}\n")
            self.log_expander.set_expanded(True)
            self.progress.set_text(_("Failed"))
            self.status_label.set_label(
                _("Image download failed: {err}. Check the details below.").format(err=exc)
            )

        self._transfer_controller.start(
            "ota",
            variant,
            _run,
            on_success=_on_success,
            on_cancelled=_on_cancelled,
            on_error=_on_error,
        )

    def _resolve_parent_window(self) -> Gtk.Window | None:
        if self._parent is not None:
            return self._parent
        root = self.get_root()
        return root if isinstance(root, Gtk.Window) else None

    @staticmethod
    def _build_img_filters() -> Gio.ListStore:
        filters = Gio.ListStore.new(Gtk.FileFilter)
        img_filter = Gtk.FileFilter()
        img_filter.set_name(_("Android Disk Images (*.img)"))
        img_filter.add_pattern("*.img")
        filters.append(img_filter)
        all_filter = Gtk.FileFilter()
        all_filter.set_name(_("All Files"))
        all_filter.add_pattern("*")
        filters.append(all_filter)
        return filters

    def _can_start_transfer(self) -> bool:
        return not self._closed and not self._downloading and not self._transfer_controller.is_busy

    def pick_local_folder(self) -> None:
        """Select a folder containing both system.img and vendor.img."""
        if not self._can_start_transfer():
            return
        parent_win = self._resolve_parent_window()
        folder_dialog = Gtk.FileDialog(
            title=_("Select Folder Containing system.img and vendor.img")
        )

        def on_picked(dlg: Gtk.FileDialog, res) -> None:
            try:
                gfile = dlg.select_folder_finish(res)
                if not gfile or not gfile.get_path():
                    return
                folder = Path(gfile.get_path())
            except GLib.Error:
                return
            if not self._can_start_transfer():
                return
            detected = detect_images_in_folder(folder)
            if detected is None:
                self.status_label.set_label(
                    _("Both system.img and vendor.img must exist in {folder}.").format(
                        folder=folder
                    )
                )
                return
            sys_path, vnd_path = detected
            self._start_local_import(sys_path, vnd_path)

        folder_dialog.select_folder(parent_win, None, on_picked)

    def pick_local_images(self) -> None:
        """Two-step Gtk.FileDialog with .img filter to import local system.img and vendor.img."""
        if not self._can_start_transfer():
            return
        parent_win = self._resolve_parent_window()
        sys_dialog = Gtk.FileDialog(
            title=_("Step 1 of 2: Select system.img"),
            filters=self._build_img_filters(),
        )

        def on_sys_picked(dlg: Gtk.FileDialog, res) -> None:
            try:
                gfile = dlg.open_finish(res)
                if not gfile or not gfile.get_path():
                    return
                system_path = Path(gfile.get_path())
            except GLib.Error:
                return
            if not self._can_start_transfer():
                return

            vnd_dialog = Gtk.FileDialog(
                title=_("Step 2 of 2: Select vendor.img"),
                filters=self._build_img_filters(),
            )

            def on_vnd_picked(vdlg: Gtk.FileDialog, vres) -> None:
                try:
                    vgfile = vdlg.open_finish(vres)
                    if not vgfile or not vgfile.get_path():
                        return
                    vendor_path = Path(vgfile.get_path())
                except GLib.Error:
                    return
                if not self._can_start_transfer():
                    return
                self._start_local_import(system_path, vendor_path)

            vnd_dialog.open(parent_win, None, on_vnd_picked)

        sys_dialog.open(parent_win, None, on_sys_picked)

    def _start_local_import(self, system_path: Path, vendor_path: Path) -> None:
        if not self._can_start_transfer():
            return
        target_dir = self._target_images_dir()
        cancel_event = threading.Event()

        async def _run(gen: int, _ctrl_cancel: asyncio.Event) -> None:
            self._set_busy(True)
            self._cancel_events[gen] = cancel_event
            self.status_label.set_label(
                _("Copying local system.img and vendor.img into {path}…").format(path=target_dir)
            )
            self.progress.set_text(_("Importing…"))
            self._start_pulse()

            def _imp_progress(prog: ImageProgress) -> None:
                self._on_progress_from_thread(prog, gen)

            try:
                await asyncio.to_thread(
                    self._image_service.import_local_images,
                    system_path,
                    vendor_path,
                    target_dir,
                    progress_cb=_imp_progress,
                    cancel_event=cancel_event,
                )
            except BaseImageCancelledError:
                raise asyncio.CancelledError() from None
            finally:
                self._cancel_events.pop(gen, None)
                if self._transfer_controller.generation == gen:
                    self._set_busy(False)

        def _on_success(_res: object) -> None:
            if self._closed:
                return
            self._stop_pulse()
            self.progress.set_fraction(1.0)
            self.progress.set_text(_("Import complete"))
            self.status_label.set_label(
                _("Local images imported into {path}.").format(path=target_dir)
            )
            self._append_log(f"Imported:\n  {system_path}\n  {vendor_path}\n-> {target_dir}\n")
            if self._on_complete:
                self._on_complete()

        def _on_cancelled() -> None:
            if self._closed:
                return
            self._stop_pulse()
            self.progress.set_text(_("Cancelled"))
            self.status_label.set_label(_("Local image import was cancelled."))

        def _on_error(exc: Exception) -> None:
            if self._closed:
                return
            self._stop_pulse()
            self.log_expander.set_expanded(True)
            self.progress.set_text(_("Import failed"))
            self.status_label.set_label(
                _("Import failed: {err}. Check the details below.").format(err=exc)
            )
            self._append_log(f"[ERROR] {exc}\n")

        self._transfer_controller.start(
            "import",
            f"{system_path.name}+{vendor_path.name}",
            _run,
            on_success=_on_success,
            on_cancelled=_on_cancelled,
            on_error=_on_error,
        )

    def _cancel_active(self) -> None:
        for evt in list(self._cancel_events.values()):
            evt.set()
        self._transfer_controller.cancel()

    def _confirm_cancel_and_close(self) -> None:
        alert = Adw.AlertDialog(
            heading=_("Cancel Active Transfer?"),
            body=_(
                "A Base Image Pool download or import is currently in progress. "
                "Closing now will cancel it."
            ),
        )
        alert.add_response("keep", _("Continue Transfer"))
        alert.add_response("cancel", _("Cancel & Close"))
        alert.set_response_appearance("cancel", Adw.ResponseAppearance.DESTRUCTIVE)
        alert.set_default_response("keep")
        alert.set_close_response("keep")

        def _on_response(_dlg: Adw.AlertDialog, response: str) -> None:
            if response == "cancel":
                self._cancel_active()
                self.force_close()

        alert.connect("response", _on_response)
        alert.present(self)

    def _on_close_attempt(self, _dialog: Adw.Dialog) -> None:
        if self._downloading:
            self._confirm_cancel_and_close()

    def _on_close_clicked(self, _btn: Gtk.Button) -> None:
        if self._downloading:
            self._confirm_cancel_and_close()
            return
        self.close()

    def _on_closed(self, _dialog: Adw.Dialog) -> None:
        self._closed = True
        self._cancel_active()
        self._stop_pulse()

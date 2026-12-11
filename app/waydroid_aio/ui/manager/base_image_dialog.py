"""Pure-Libadwaita dialog for downloading or importing Android images into the Base Image Pool."""

from __future__ import annotations

import asyncio
import os
import re
from collections.abc import Callable
from gettext import gettext as _
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, GLib, Gtk

from waydroid_aio.core.bridge_client import BridgeClient
from waydroid_aio.core.host import host_environment
from waydroid_aio.core.instance_store import InstanceConfig, InstanceStore
from waydroid_aio.core.log import logger

_PERCENT_RE = re.compile(r"(\d{1,3}(?:\.\d+)?)\s*%")


class BaseImageDialog(Adw.Dialog):
    """Download GAPPS/VANILLA images via BridgeClient or import local system/vendor images."""

    def __init__(
        self,
        parent: Gtk.Window | None,
        store: InstanceStore,
        *,
        bridge: BridgeClient | None = None,
        target_instance: InstanceConfig | None = None,
        reason: str | None = None,
        on_complete: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(
            title=_("Base Image Pool"),
            content_width=560,
            content_height=560,
        )
        self._parent = parent
        self.store = store
        self.bridge = bridge or BridgeClient(aio_home=store.aio_home)
        self.target_instance = target_instance
        self._on_complete = on_complete
        self._proc: asyncio.subprocess.Process | None = None
        self._pulse_id: int = 0
        self._downloading: bool = False
        self._system_type: str = "GAPPS"

        toolbar_view = Adw.ToolbarView()
        header = Adw.HeaderBar(show_end_title_buttons=False, show_start_title_buttons=False)

        self.close_btn = Gtk.Button(label=_("Close"))
        self.close_btn.connect("clicked", self._on_close_clicked)
        header.pack_start(self.close_btn)

        self.download_btn = Gtk.Button(label=_("Download Images"))
        self.download_btn.add_css_class("suggested-action")
        self.download_btn.connect("clicked", lambda *_: asyncio.create_task(self._start_download()))
        header.pack_end(self.download_btn)
        toolbar_view.add_top_bar(header)

        if reason:
            reason_banner = Adw.Banner(title=reason, revealed=True)
            toolbar_view.add_top_bar(reason_banner)

        page = Adw.PreferencesPage()

        # Variant picker group
        target_dir = (
            target_instance.effective_images_path(store.aio_home)
            if target_instance
            else store.image_pool_dir
        )
        variant_group = Adw.PreferencesGroup(
            title=_("Android Image Variant"),
            description=_(
                "Images are stored in {path} and shared read-only across Android Instances."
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
        page.add(variant_group)

        # Local import group
        local_group = Adw.PreferencesGroup(title=_("Local Import"))
        import_row = Adw.ActionRow(
            title=_("Import Local Images"),
            subtitle=_("Copy existing system.img and vendor.img files into the Base Image Pool."),
        )
        self.import_btn = Gtk.Button(label=_("Choose Files…"), valign=Gtk.Align.CENTER)
        self.import_btn.connect("clicked", lambda *_: self.pick_local_images())
        import_row.add_suffix(self.import_btn)
        import_row.set_activatable_widget(self.import_btn)
        local_group.add(import_row)
        page.add(local_group)

        # Progress and live log group
        progress_group = Adw.PreferencesGroup(title=_("Progress"))
        progress_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)

        self.status_label = Gtk.Label(
            label=_("Ready. Select a variant and click Download Images, or import local files."),
            wrap=True,
            xalign=0,
        )
        self.status_label.add_css_class("dim-label")
        progress_box.append(self.status_label)

        self.progress = Gtk.ProgressBar(show_text=True, text=_("Idle"))
        progress_box.append(self.progress)

        log_frame = Gtk.Frame()
        log_scroll = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
        log_scroll.set_min_content_height(150)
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
        progress_box.append(log_frame)

        progress_group.add(progress_box)
        page.add(progress_group)

        toolbar_view.set_content(page)
        self.set_child(toolbar_view)
        self.connect("closed", self._on_closed)

    def _on_variant_toggled(self, _btn: Gtk.CheckButton) -> None:
        self._system_type = "GAPPS" if self.gapps_radio.get_active() else "VANILLA"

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
        self.download_btn.set_sensitive(not busy)
        self.import_btn.set_sensitive(not busy)
        self.gapps_radio.set_sensitive(not busy)
        self.vanilla_radio.set_sensitive(not busy)
        self.close_btn.set_label(_("Cancel") if busy else _("Close"))

    async def _start_download(self) -> None:
        if self._downloading:
            return
        self._set_busy(True)
        self.log_buffer.set_text("")
        self.progress.set_fraction(0.0)
        self.progress.set_text(_("Downloading {variant}…").format(variant=self._system_type))
        self.status_label.set_label(
            _("Downloading {variant} images via Host Bridge (approx. 700 MB – 1.2 GB)…").format(
                variant=self._system_type
            )
        )
        self._start_pulse()

        inst_id = self.target_instance.id if self.target_instance else "default"
        inst_slot = self.target_instance.slot if self.target_instance else 0
        target_images_dir = (
            self.target_instance.effective_images_path(self.store.aio_home)
            if self.target_instance
            else self.store.image_pool_dir
        )
        custom_images_arg = (
            target_images_dir
            if (self.target_instance and self.target_instance.images_path)
            else None
        )

        argv = self.bridge.build_argv(
            "init-images",
            instance=inst_id,
            slot=inst_slot,
            system_type=self._system_type,
            uid=os.getuid(),
            gid=os.getgid(),
            images_path=custom_images_arg,
        )
        self._append_log(f"$ {' '.join(argv)}\n")

        try:
            env = host_environment({"PYTHONUNBUFFERED": "1"}, system_path=True)
            self._proc = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=env,
            )
            assert self._proc.stdout is not None
            while raw_line := await self._proc.stdout.readline():
                text = raw_line.decode(errors="replace")
                self._append_log(text)
                match = _PERCENT_RE.search(text)
                if match:
                    pct = max(0.0, min(100.0, float(match.group(1))))
                    self._stop_pulse()
                    self.progress.set_fraction(pct / 100.0)
                    self.progress.set_text(f"{pct:.0f}%")

            rc = await self._proc.wait()
            self._proc = None
            self._stop_pulse()

            if rc == 0 and self.store.has_images_in_dir(target_images_dir):
                if target_images_dir == self.store.image_pool_dir:
                    self.store.record_image_variant(self._system_type)
                self.progress.set_fraction(1.0)
                self.progress.set_text(_("Completed (100%)"))
                self.status_label.set_label(
                    _("Android {variant} images are ready in the Base Image Pool.").format(
                        variant=self._system_type
                    )
                )
                if self._on_complete:
                    self._on_complete()
            else:
                self.progress.set_text(_("Failed"))
                self.status_label.set_label(
                    _("Image download failed (exit code {rc}). Check the log above.").format(rc=rc)
                )
        except asyncio.CancelledError:
            self._stop_pulse()
            raise
        except Exception as exc:
            self._stop_pulse()
            logger.exception("Base image download failed")
            self._append_log(f"\n[ERROR] {exc}\n")
            self.progress.set_text(_("Error"))
            self.status_label.set_label(str(exc))
        finally:
            self._set_busy(False)

    def _resolve_parent_window(self) -> Gtk.Window | None:
        if self._parent is not None:
            return self._parent
        root = self.get_root()
        return root if isinstance(root, Gtk.Window) else None

    def pick_local_images(self) -> None:
        """Two-step Gtk.FileDialog to import local system.img and vendor.img."""
        parent_win = self._resolve_parent_window()
        sys_dialog = Gtk.FileDialog(title=_("Step 1 of 2: Select system.img"))

        def on_sys_picked(dlg: Gtk.FileDialog, res) -> None:
            try:
                gfile = dlg.open_finish(res)
                if not gfile or not gfile.get_path():
                    return
                system_path = Path(gfile.get_path())
            except GLib.Error:
                return

            vnd_dialog = Gtk.FileDialog(title=_("Step 2 of 2: Select vendor.img"))

            def on_vnd_picked(vdlg: Gtk.FileDialog, vres) -> None:
                try:
                    vgfile = vdlg.open_finish(vres)
                    if not vgfile or not vgfile.get_path():
                        return
                    vendor_path = Path(vgfile.get_path())
                except GLib.Error:
                    return
                asyncio.create_task(self._do_local_import(system_path, vendor_path))

            vnd_dialog.open(parent_win, None, on_vnd_picked)

        sys_dialog.open(parent_win, None, on_sys_picked)

    async def _do_local_import(self, system_path: Path, vendor_path: Path) -> None:
        self._set_busy(True)
        self.status_label.set_label(
            _("Copying local system.img and vendor.img into the Base Image Pool…")
        )
        self.progress.set_text(_("Importing…"))
        self._start_pulse()
        try:
            await asyncio.to_thread(self.store.import_local_images, system_path, vendor_path)
            self._stop_pulse()
            self.progress.set_fraction(1.0)
            self.progress.set_text(_("Import complete"))
            self.status_label.set_label(_("Local images imported into the Base Image Pool."))
            self._append_log(f"Imported:\n  {system_path}\n  {vendor_path}\n")
            if self._on_complete:
                self._on_complete()
        except Exception as exc:
            self._stop_pulse()
            self.progress.set_text(_("Import failed"))
            self.status_label.set_label(str(exc))
            self._append_log(f"[ERROR] {exc}\n")
        finally:
            self._set_busy(False)

    def _cancel_proc(self) -> None:
        if self._proc is not None and self._proc.returncode is None:
            try:
                self._proc.terminate()
            except Exception:
                pass

    def _on_close_clicked(self, _btn: Gtk.Button) -> None:
        self._cancel_proc()
        self.close()

    def _on_closed(self, _dialog: Adw.Dialog) -> None:
        self._cancel_proc()
        self._stop_pulse()

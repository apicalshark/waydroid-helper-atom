"""Pure-Libadwaita Diagnostics & Support Bundle dialog."""

from __future__ import annotations

import asyncio
from datetime import datetime
from gettext import gettext as _
from pathlib import Path

from gi.repository import Adw, Gdk, GLib, Gtk

from waydroid_aio.core.diagnostics_service import (
    collect_diagnostics_summary,
    export_diagnostics_bundle,
    run_single_check,
)


class DiagnosticsDialog(Adw.Dialog):
    """Displays host/instance health checks, recent logs, and one-click bundle export."""

    def __init__(
        self,
        parent: Gtk.Window,
        *,
        aio_home: Path | None = None,
        serial: str | None = None,
    ) -> None:
        super().__init__(
            title=_("Diagnostics"),
            content_width=640,
            content_height=520,
        )
        self._parent = parent
        self._aio_home = aio_home
        self._serial = serial

        self._toast_overlay = Adw.ToastOverlay()
        tv = Adw.ToolbarView()

        header = Adw.HeaderBar()
        export_btn = Gtk.Button(label=_("Export Bundle…"))
        export_btn.add_css_class("suggested-action")
        export_btn.connect("clicked", lambda *_: self._pick_export_path())
        header.pack_end(export_btn)

        copy_btn = Gtk.Button(
            icon_name="edit-copy-symbolic",
            tooltip_text=_("Copy Logs"),
        )
        copy_btn.connect("clicked", lambda *_: self._copy_logs())
        header.pack_end(copy_btn)

        refresh_btn = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text=_("Refresh"))
        refresh_btn.connect("clicked", lambda *_: asyncio.create_task(self.refresh()))
        header.pack_start(refresh_btn)
        tv.add_top_bar(header)

        page = Adw.PreferencesPage()

        self._checks_group = Adw.PreferencesGroup(title=_("System Checks"))
        self._check_rows: list[Gtk.Widget] = []
        page.add(self._checks_group)

        logs_group = Adw.PreferencesGroup(title=_("Recent Logs"))
        scrolled = Gtk.ScrolledWindow(hexpand=True, vexpand=True)
        scrolled.set_min_content_height(180)
        self._log_view = Gtk.TextView(
            editable=False,
            cursor_visible=False,
            monospace=True,
            wrap_mode=Gtk.WrapMode.WORD_CHAR,
            accepts_tab=False,
        )
        scrolled.set_child(self._log_view)
        logs_group.add(scrolled)
        page.add(logs_group)

        tv.set_content(page)
        self._toast_overlay.set_child(tv)
        self.set_child(self._toast_overlay)

        asyncio.create_task(self.refresh())

    async def refresh(self) -> None:
        summary = await asyncio.to_thread(
            collect_diagnostics_summary,
            self._aio_home,
            include_system_logs=True,
            serial=self._serial,
        )
        for row in self._check_rows:
            self._checks_group.remove(row)
        self._check_rows.clear()

        for check in summary.get("checks", []):
            row = self._build_check_row(check)
            self._checks_group.add(row)
            self._check_rows.append(row)

        sections: list[str] = []
        logs = summary.get("recent_logs", [])
        if logs:
            sections.append("\n".join(logs))
        for heading, key in (
            ("waydroid status", "waydroid_status"),
            ("waydroid.log", "waydroid_log"),
            ("logcat", "android_logcat"),
        ):
            content = str(summary.get(key) or "").strip()
            if content:
                sections.append(f"=== {heading} ===\n{content}")
        self._log_view.get_buffer().set_text("\n\n".join(sections) or _("No recent log entries."))

    def _build_check_row(self, check: dict) -> Adw.ActionRow:
        icon_map = {
            "ok": "emblem-ok-symbolic",
            "warn": "dialog-warning-symbolic",
            "error": "dialog-error-symbolic",
        }
        status = str(check.get("status", ""))
        detail = str(check.get("detail", ""))
        remediation = str(check.get("remediation", ""))
        subtitle_text = f"{detail} — {remediation}" if remediation else detail
        row = Adw.ActionRow(
            title=GLib.markup_escape_text(str(check.get("name", ""))),
            subtitle=GLib.markup_escape_text(subtitle_text),
        )
        icon_name = icon_map.get(status, "dialog-information-symbolic")
        row.add_prefix(Gtk.Image.new_from_icon_name(icon_name))
        check_id = str(check.get("id") or check.get("check_id") or "")
        if status != "ok" and check_id:
            retry_btn = Gtk.Button(
                label=_("Retry"),
                valign=Gtk.Align.CENTER,
            )
            retry_btn.add_css_class("flat")
            retry_btn.connect(
                "clicked",
                lambda _btn, cid=check_id: asyncio.create_task(self._retry_check(cid)),
            )
            row.add_suffix(retry_btn)
        return row

    async def _retry_check(self, check_id: str) -> None:
        result = await asyncio.to_thread(run_single_check, check_id, self._aio_home)
        if result is not None:
            self._toast_overlay.add_toast(Adw.Toast.new(f"{result.name}: {result.status.upper()}"))
        await self.refresh()

    def _copy_logs(self) -> None:
        buf = self._log_view.get_buffer()
        text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
        display = Gdk.Display.get_default()
        if display is not None and text:
            display.get_clipboard().set(text)
            self._toast_overlay.add_toast(Adw.Toast.new(_("Diagnostics logs copied to clipboard")))

    def _pick_export_path(self) -> None:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        dialog = Gtk.FileDialog(
            title=_("Export Diagnostics Bundle"),
            initial_name=f"waydroid-aio-diagnostics-{stamp}.tar.gz",
        )

        def on_save(dlg: Gtk.FileDialog, result) -> None:
            try:
                gfile = dlg.save_finish(result)
                if gfile and gfile.get_path():
                    asyncio.create_task(self._export_async(Path(gfile.get_path())))
            except GLib.Error:
                pass

        dialog.save(self._parent, None, on_save)

    async def _export_async(self, dest: Path) -> None:
        try:
            saved = await asyncio.to_thread(
                export_diagnostics_bundle,
                dest,
                self._aio_home,
                serial=self._serial,
            )
            self._toast_overlay.add_toast(
                Adw.Toast.new(_("Saved diagnostics to {name}").format(name=saved.name))
            )
        except Exception as exc:
            self._toast_overlay.add_toast(
                Adw.Toast.new(_("Diagnostics export failed: {err}").format(err=exc))
            )

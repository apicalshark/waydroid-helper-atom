"""Pure-Libadwaita progressive two-stage Diagnostics & Support Log Workbench."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime
from gettext import gettext as _
from pathlib import Path

from gi.repository import Adw, Gdk, GLib, Gtk

from waydroid_aio.core.diagnostics_service import (
    DiagnosticCheck,
    collect_fast_checks,
    collect_instance_logs_async,
    export_diagnostics_bundle,
    filter_log_lines,
    run_single_check,
)
from waydroid_aio.ui.a11y import set_accessible_label
from waydroid_aio.ui.dialogs import DialogTaskTracker, escape_markup, present_toast

_SUPPORTED_INLINE_FIXES: frozenset[str] = frozenset({"open_images", "copy_binder_cmd"})


class DiagnosticsDialog(Adw.Dialog):
    """Two-stage Support & Log Workbench: fast host checks + async tabbed log viewer."""

    def __init__(
        self,
        parent: Gtk.Window,
        *,
        aio_home: Path | None = None,
        serial: str | None = None,
        on_open_images: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(
            title=_("Diagnostics & Logs"),
            content_width=720,
            content_height=560,
        )
        self._parent = parent
        self._aio_home = aio_home
        self._serial = serial
        self._on_open_images = on_open_images
        self._refresh_gen: int = 0
        self._closed: bool = False
        self._tasks = DialogTaskTracker()
        self._tasks.attach(self)
        self.connect("closed", self._on_closed)
        self._raw_logs: dict[str, str] = {"app": "", "waydroid": "", "android": ""}
        self._check_rows: list[Gtk.Widget] = []
        self._log_views: dict[str, Gtk.TextView] = {}
        self._log_stacks: dict[str, Gtk.Stack] = {}

        self._toast_overlay = Adw.ToastOverlay()
        tv = Adw.ToolbarView()

        header = Adw.HeaderBar()
        refresh_btn = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text=_("Refresh All"))
        set_accessible_label(refresh_btn, _("Refresh All"))
        refresh_btn.connect("clicked", lambda *_: self._tasks.track(self.refresh()))
        header.pack_start(refresh_btn)

        self._view_stack = Adw.ViewStack()
        self._view_switcher = Adw.ViewSwitcher(
            stack=self._view_stack,
            policy=Adw.ViewSwitcherPolicy.WIDE,
        )
        header.set_title_widget(self._view_switcher)

        export_btn = Gtk.Button(label=_("Export Bundle…"))
        export_btn.add_css_class("suggested-action")
        export_btn.connect("clicked", lambda *_: self._pick_export_path())
        header.pack_end(export_btn)

        copy_btn = Gtk.Button(
            icon_name="edit-copy-symbolic",
            tooltip_text=_("Copy Active Log"),
        )
        set_accessible_label(copy_btn, _("Copy Active Log"))
        copy_btn.connect("clicked", lambda *_: self._copy_logs())
        header.pack_end(copy_btn)
        tv.add_top_bar(header)

        # Tab 1: Fast Health Checks
        checks_page = Adw.PreferencesPage()
        self._checks_group = Adw.PreferencesGroup(
            title=escape_markup(_("System & Host Checks")),
            description=_("Fast checks render immediately with inline fix and retry actions."),
        )
        checks_page.add(self._checks_group)
        p_checks = self._view_stack.add_titled(checks_page, "checks", _("Checks"))
        p_checks.set_icon_name("emblem-ok-symbolic")

        # Tabs 2-4: Async Log Tabs with shared search & severity filter bar
        logs_outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        filter_bar = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=8,
            margin_top=8,
            margin_bottom=8,
            margin_start=12,
            margin_end=12,
        )
        self._log_search = Gtk.SearchEntry(
            placeholder_text=_("Filter logs…"),
            hexpand=True,
        )
        self._log_search.connect("search-changed", lambda *_: self._apply_log_filters())
        filter_bar.append(self._log_search)

        self._severity_dd = Gtk.DropDown.new_from_strings(
            [_("All Levels"), _("Info+"), _("Warnings+"), _("Errors")]
        )
        self._severity_dd.connect("notify::selected", lambda *_: self._apply_log_filters())
        filter_bar.append(self._severity_dd)

        logs_outer.append(filter_bar)

        self._log_tabs = Adw.ViewStack()
        log_switcher = (
            Adw.InlineViewSwitcher(stack=self._log_tabs)
            if hasattr(Adw, "InlineViewSwitcher")
            else Adw.ViewSwitcher(stack=self._log_tabs)
        )
        log_switcher.set_halign(Gtk.Align.CENTER)
        log_switcher.set_margin_bottom(6)
        logs_outer.append(log_switcher)

        for key, label in (
            ("app", _("App Logs")),
            ("waydroid", _("Waydroid")),
            ("android", _("Android Logcat")),
        ):
            tab_stack = Gtk.Stack()
            loading = Adw.StatusPage(
                icon_name="content-loading-symbolic",
                title=_("Loading {name}…").format(name=label),
            )
            tab_stack.add_named(loading, "loading")

            scrolled = Gtk.ScrolledWindow(hexpand=True, vexpand=True)
            tv_log = Gtk.TextView(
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
            scrolled.set_child(tv_log)
            tab_stack.add_named(scrolled, "content")

            empty = Adw.StatusPage(
                icon_name="document-open-recent-symbolic",
                title=_("No {name} Available").format(name=label),
                description=_("No entries matched the current filter or source."),
            )
            tab_stack.add_named(empty, "empty")
            tab_stack.set_visible_child_name("loading")

            self._log_views[key] = tv_log
            self._log_stacks[key] = tab_stack
            self._log_tabs.add_titled(tab_stack, key, label)

        logs_outer.append(self._log_tabs)
        p_logs = self._view_stack.add_titled(logs_outer, "logs", _("Logs"))
        p_logs.set_icon_name("utilities-terminal-symbolic")

        tv.set_content(self._view_stack)
        self._toast_overlay.set_child(tv)
        self.set_child(self._toast_overlay)

        # Stage 1: render fast checks immediately, then start Stage 2 async log collection
        self._tasks.track(self.refresh())

    def _on_closed(self, *_args) -> None:
        self._closed = True
        self._refresh_gen += 1
        self._tasks.cancel_all()

    async def refresh(self) -> None:
        self._refresh_gen += 1
        gen = self._refresh_gen

        # Stage 1: fast checks
        checks = await asyncio.to_thread(collect_fast_checks, self._aio_home)
        if self._closed or gen != self._refresh_gen:
            return
        self._render_checks(checks)

        # Stage 2: async parallel log collection
        for stack in self._log_stacks.values():
            stack.set_visible_child_name("loading")
        logs_map = await collect_instance_logs_async(self._aio_home, serial=self._serial)
        if self._closed or gen != self._refresh_gen:
            return
        self._raw_logs = logs_map
        self._apply_log_filters()

    def _render_checks(self, checks: list[DiagnosticCheck]) -> None:
        for row in self._check_rows:
            self._checks_group.remove(row)
        self._check_rows.clear()
        for check in checks:
            row = self._build_check_row(check)
            self._checks_group.add(row)
            self._check_rows.append(row)

    def _build_check_row(self, check: DiagnosticCheck) -> Adw.ActionRow:
        icon_map = {
            "ok": "emblem-ok-symbolic",
            "warn": "dialog-warning-symbolic",
            "error": "dialog-error-symbolic",
        }
        subtitle_text = (
            f"{check.detail} — {check.remediation}" if check.remediation else check.detail
        )
        row = Adw.ActionRow(
            title=check.name,
            subtitle=subtitle_text,
            use_markup=False,
        )
        icon_name = icon_map.get(check.status, "dialog-information-symbolic")
        row.add_prefix(Gtk.Image.new_from_icon_name(icon_name))

        suffix_box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL, spacing=4, valign=Gtk.Align.CENTER
        )
        if check.status != "ok" and check.fix_action in _SUPPORTED_INLINE_FIXES:
            if check.fix_action == "open_images" and not callable(self._on_open_images):
                fix_btn = None
            else:
                fix_label = _("Open Images") if check.fix_action == "open_images" else _("Copy Fix")
                fix_btn = Gtk.Button(label=fix_label, valign=Gtk.Align.CENTER)
                fix_btn.add_css_class("suggested-action")
                fix_btn.connect(
                    "clicked",
                    lambda _btn, action=check.fix_action: self._run_inline_fix(action),
                )
            if fix_btn is not None:
                suffix_box.append(fix_btn)

        if check.status != "ok" and check.check_id:
            retry_btn = Gtk.Button(label=_("Retry"), valign=Gtk.Align.CENTER)
            retry_btn.add_css_class("flat")
            retry_btn.connect(
                "clicked",
                lambda _btn, cid=check.check_id: self._tasks.track(self._retry_check(cid)),
            )
            suffix_box.append(retry_btn)

        if suffix_box.get_first_child() is not None:
            row.add_suffix(suffix_box)
        return row

    def _run_inline_fix(self, action: str) -> None:
        if action == "open_images" and callable(self._on_open_images):
            self.close()
            self._on_open_images()
            return
        if action == "copy_binder_cmd":
            cmd = "sudo modprobe binder_linux devices=binder,hwbinder,vndbinder"
            display = Gdk.Display.get_default()
            if display is not None:
                display.get_clipboard().set(cmd)
                present_toast(self._toast_overlay, _("Copied binder modprobe command"))

    async def _retry_check(self, check_id: str) -> None:
        self._refresh_gen += 1
        gen = self._refresh_gen
        result = await asyncio.to_thread(run_single_check, check_id, self._aio_home)
        if self._closed or gen != self._refresh_gen:
            return
        if result is not None:
            present_toast(self._toast_overlay, f"{result.name}: {result.status.upper()}")
        checks = await asyncio.to_thread(collect_fast_checks, self._aio_home)
        if self._closed or gen != self._refresh_gen:
            return
        self._render_checks(checks)

    def _apply_log_filters(self) -> None:
        query = self._log_search.get_text()
        sev_modes = ("all", "info", "warn", "error")
        idx = int(self._severity_dd.get_selected())
        severity = sev_modes[idx] if 0 <= idx < len(sev_modes) else "all"

        for key, tv in self._log_views.items():
            raw = self._raw_logs.get(key, "")
            filtered = filter_log_lines(raw, query=query, severity=severity)
            tv.get_buffer().set_text(filtered)
            self._log_stacks[key].set_visible_child_name("content" if filtered.strip() else "empty")

    def _copy_logs(self) -> None:
        active_tab = self._log_tabs.get_visible_child_name() or "app"
        tv = self._log_views.get(active_tab)
        if tv is None:
            return
        buf = tv.get_buffer()
        text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
        if not text.strip():
            present_toast(self._toast_overlay, _("No logs available to copy"))
            return
        display = Gdk.Display.get_default()
        if display is not None:
            display.get_clipboard().set(text)
            present_toast(self._toast_overlay, _("Diagnostics logs copied to clipboard"))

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
                    self._tasks.track(self._export_async(Path(gfile.get_path())))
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
            present_toast(
                self._toast_overlay,
                _("Saved diagnostics to {name}").format(name=saved.name),
            )
        except Exception as exc:
            present_toast(
                self._toast_overlay,
                _("Diagnostics export failed: {err}").format(err=exc),
                assertive=True,
            )

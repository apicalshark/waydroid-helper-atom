"""Pure-Libadwaita Adw.Dialog for retrieving Google Services Framework (GSF) Android ID."""

from __future__ import annotations

import asyncio
import webbrowser
from gettext import gettext as _

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gdk, Gtk

from waydroid_aio.core.gsf_service import (
    GsfError,
    GsfErrorKind,
    GsfRecoveryAction,
    GsfTarget,
    clear_google_services,
    prepare_gsf_instance,
    retrieve_gsf_id,
)
from waydroid_aio.core.instance_service import InstanceService
from waydroid_aio.core.log import logger
from waydroid_aio.ui.a11y import set_accessible_label
from waydroid_aio.ui.dialogs import present_toast

UNCERTIFIED_REGISTRATION_URL = "https://www.google.com/android/uncertified/"


class GsfDialog(Adw.Dialog):
    """Native Adw.Dialog for GSF ID retrieval, clipboard copy, registration, and GMS cache clear."""

    def __init__(
        self,
        parent: Gtk.Window,
        service: InstanceService,
        *,
        instance_name: str | None = None,
        instance_cfg=None,
        bridge=None,
        instances: list[tuple[str, InstanceService]] | None = None,
        targets: list[GsfTarget] | None = None,
        on_start_instance=None,
        on_open_emulator=None,
        on_open_extensions=None,
        on_open_diagnostics=None,
    ) -> None:
        super().__init__(
            title=_("Retrieve GSF ID"),
            content_width=460,
            content_height=420,
        )
        self._parent = parent
        self.service = service
        self._instance_name = instance_name or service.instance_id
        self._instance_cfg = instance_cfg
        self._bridge = bridge
        self._targets: list[GsfTarget] = list(targets or [])
        self._active_target: GsfTarget | None = next(
            (t for t in self._targets if t.service.instance_id == service.instance_id),
            self._targets[0] if self._targets else None,
        )
        if self._active_target is not None:
            self.service = self._active_target.service
            self._instance_cfg = self._active_target.config
            self._instance_name = self._active_target.label
        self._instances = instances or []
        self._on_start_instance = on_start_instance
        self._on_open_emulator = on_open_emulator
        self._on_open_extensions = on_open_extensions
        self._on_open_diagnostics = on_open_diagnostics
        self.gsf_id: str | None = None
        self._current_task: asyncio.Task[None] | None = None

        self._toast_overlay = Adw.ToastOverlay()
        toolbar_view = Adw.ToolbarView()
        header = Adw.HeaderBar()
        toolbar_view.add_top_bar(header)

        self.stack = Gtk.Stack(
            transition_type=Gtk.StackTransitionType.SLIDE_LEFT_RIGHT,
            transition_duration=250,
            vexpand=True,
        )
        self.stack.add_named(self._build_start_page(), "start")
        self.stack.add_named(self._build_progress_page(), "progress")
        self.stack.add_named(self._build_complete_page(), "complete")
        self.stack.add_named(self._build_error_page(), "error")
        self.stack.set_visible_child_name("start")

        toolbar_view.set_content(self.stack)
        self._toast_overlay.set_child(toolbar_view)
        self.set_child(self._toast_overlay)
        self.connect("closed", self._on_closed)

    def _build_start_page(self) -> Gtk.Widget:
        self._start_page = Adw.StatusPage(
            icon_name="security-high-symbolic",
            title=_("Google Play Certification"),
            description=_(
                "Retrieve the Google Services Framework (GSF) Android ID for Android Instance "
                "'{instance}' so you can register it with Google."
            ).format(instance=self._instance_name),
        )
        outer = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=12,
            halign=Gtk.Align.CENTER,
        )
        if len(self._targets) > 1:
            picker_group = Adw.PreferencesGroup()
            labels = [t.label for t in self._targets]
            picker = Adw.ComboRow(
                title=_("Android Instance"),
                model=Gtk.StringList.new(labels),
            )
            current_idx = next(
                (
                    i
                    for i, t in enumerate(self._targets)
                    if t.service.instance_id == self.service.instance_id
                ),
                0,
            )
            picker.set_selected(current_idx)

            def _on_pick_target(row: Adw.ComboRow, _pspec) -> None:
                idx = row.get_selected()
                if 0 <= idx < len(self._targets):
                    chosen = self._targets[idx]
                    self._active_target = chosen
                    self.service = chosen.service
                    self._instance_cfg = chosen.config
                    self._instance_name = chosen.label
                    self._start_page.set_description(
                        _(
                            "Retrieve the Google Services Framework (GSF) Android ID for Android Instance "
                            "'{instance}' so you can register it with Google."
                        ).format(instance=self._instance_name)
                    )

            picker.connect("notify::selected", _on_pick_target)
            picker_group.add(picker)
            outer.append(picker_group)
        elif len(self._instances) > 1:
            picker_group = Adw.PreferencesGroup()
            labels = [label for label, _svc in self._instances]
            picker = Adw.ComboRow(
                title=_("Android Instance"),
                model=Gtk.StringList.new(labels),
            )
            current_idx = next(
                (
                    i
                    for i, (_lbl, svc) in enumerate(self._instances)
                    if svc.instance_id == self.service.instance_id
                ),
                0,
            )
            picker.set_selected(current_idx)

            def _on_pick(row: Adw.ComboRow, _pspec) -> None:
                idx = row.get_selected()
                if 0 <= idx < len(self._instances):
                    label, svc = self._instances[idx]
                    self.service = svc
                    self._instance_name = label
                    self._start_page.set_description(
                        _(
                            "Retrieve the Google Services Framework (GSF) Android ID for Android Instance "
                            "'{instance}' so you can register it with Google."
                        ).format(instance=self._instance_name)
                    )

            picker.connect("notify::selected", _on_pick)
            picker_group.add(picker)
            outer.append(picker_group)

        btn_box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=8,
            halign=Gtk.Align.CENTER,
        )
        cancel_btn = Gtk.Button(label=_("Cancel"))
        cancel_btn.connect("clicked", lambda *_: self.close())
        btn_box.append(cancel_btn)

        start_btn = Gtk.Button(label=_("Retrieve GSF ID"))
        start_btn.add_css_class("suggested-action")
        start_btn.add_css_class("pill")
        start_btn.connect("clicked", self._on_start_clicked)
        btn_box.append(start_btn)

        outer.append(btn_box)
        self._start_page.set_child(outer)
        return self._start_page

    def _build_progress_page(self) -> Gtk.Widget:
        box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=16,
            halign=Gtk.Align.CENTER,
            valign=Gtk.Align.CENTER,
            margin_top=24,
            margin_bottom=24,
            margin_start=24,
            margin_end=24,
        )
        spinner = Adw.Spinner()
        spinner.set_size_request(36, 36)
        spinner.set_halign(Gtk.Align.CENTER)
        box.append(spinner)

        self.progress_label = Gtk.Label(
            label=_("Retrieving GSF Android ID…"),
            wrap=True,
            justify=Gtk.Justification.CENTER,
        )
        box.append(self.progress_label)

        cancel_btn = Gtk.Button(label=_("Cancel"), halign=Gtk.Align.CENTER)
        cancel_btn.connect("clicked", self._on_cancel_clicked)
        box.append(cancel_btn)
        return box

    def _build_complete_page(self) -> Gtk.Widget:
        page = Adw.PreferencesPage()

        id_group = Adw.PreferencesGroup(
            title=_("GSF Android ID"),
            description=_(
                "Copy this ID and register it on Google's uncertified device page. "
                "After registering, clear Google Play Services data and wait a few minutes."
            ),
        )
        id_row = Adw.ActionRow(title=_("Android ID"))
        self.id_display = Gtk.Label(selectable=True, valign=Gtk.Align.CENTER)
        self.id_display.add_css_class("monospace")
        id_row.add_suffix(self.id_display)

        copy_btn = Gtk.Button(
            icon_name="edit-copy-symbolic",
            tooltip_text=_("Copy GSF ID"),
            valign=Gtk.Align.CENTER,
        )
        set_accessible_label(copy_btn, _("Copy GSF ID"))
        copy_btn.add_css_class("flat")
        copy_btn.connect("clicked", self._on_copy_clicked)
        id_row.add_suffix(copy_btn)
        id_group.add(id_row)
        page.add(id_group)

        actions_group = Adw.PreferencesGroup(title=_("Next Steps"))

        reg_row = Adw.ActionRow(
            title=_("Open Registration Page"),
            subtitle=UNCERTIFIED_REGISTRATION_URL,
            activatable=True,
        )
        reg_row.add_suffix(Gtk.Image.new_from_icon_name("adw-external-link-symbolic"))
        reg_row.connect("activated", lambda *_: self._open_registration_page())
        actions_group.add(reg_row)

        clear_row = Adw.ActionRow(
            title=_("Clear Google Services Data"),
            subtitle=_("Resets Google Play Services and Google Play Store cache."),
        )
        clear_box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL, spacing=6, valign=Gtk.Align.CENTER
        )
        self._clear_spinner = Adw.Spinner()
        self._clear_spinner.set_visible(False)
        clear_box.append(self._clear_spinner)
        self.clear_btn = Gtk.Button(label=_("Clear Data"), valign=Gtk.Align.CENTER)
        self.clear_btn.connect("clicked", self._on_clear_clicked)
        clear_box.append(self.clear_btn)
        clear_row.add_suffix(clear_box)
        clear_row.set_activatable_widget(self.clear_btn)
        actions_group.add(clear_row)
        page.add(actions_group)

        done_box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=8,
            halign=Gtk.Align.CENTER,
            margin_top=8,
        )
        done_btn = Gtk.Button(label=_("Done"))
        done_btn.add_css_class("suggested-action")
        done_btn.connect("clicked", lambda *_: self.close())
        done_box.append(done_btn)

        footer_group = Adw.PreferencesGroup()
        footer_group.add(done_box)
        page.add(footer_group)

        return page

    def _build_error_page(self) -> Gtk.Widget:
        self.error_page = Adw.StatusPage(
            icon_name="dialog-error-symbolic",
            title=_("Could Not Retrieve GSF ID"),
        )
        self._error_actions_box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=8,
            halign=Gtk.Align.CENTER,
        )
        self._rebuild_error_actions((GsfRecoveryAction.RETRY,))
        self.error_page.set_child(self._error_actions_box)
        return self.error_page

    def _rebuild_error_actions(self, actions: tuple[GsfRecoveryAction, ...]) -> None:
        while child := self._error_actions_box.get_first_child():
            self._error_actions_box.remove(child)

        primary_added = False
        for action in actions:
            btn: Gtk.Button | None = None
            if action == GsfRecoveryAction.RETRY:
                btn = Gtk.Button(label=_("Retry"))
                btn.connect("clicked", self._on_start_clicked)
            elif action == GsfRecoveryAction.START_INSTANCE and callable(self._on_start_instance):
                btn = Gtk.Button(label=_("Start Instance"))
                btn.connect(
                    "clicked", lambda *_: self._invoke_target_callback(self._on_start_instance)
                )
            elif action == GsfRecoveryAction.OPEN_EMULATOR and callable(self._on_open_emulator):
                btn = Gtk.Button(label=_("Open Emulator Window"))
                btn.connect(
                    "clicked", lambda *_: self._invoke_target_callback(self._on_open_emulator)
                )
            elif action == GsfRecoveryAction.OPEN_EXTENSIONS and callable(self._on_open_extensions):
                btn = Gtk.Button(label=_("Open Extensions"))
                btn.connect("clicked", lambda *_: (self.close(), self._on_open_extensions()))
            elif action == GsfRecoveryAction.OPEN_DIAGNOSTICS and callable(
                self._on_open_diagnostics
            ):
                btn = Gtk.Button(label=_("Diagnostics…"))
                btn.connect("clicked", lambda *_: (self.close(), self._on_open_diagnostics()))
            if btn is not None:
                if not primary_added:
                    btn.add_css_class("suggested-action")
                    primary_added = True
                self._error_actions_box.append(btn)

        close_btn = Gtk.Button(label=_("Close"))
        close_btn.connect("clicked", lambda *_: self.close())
        self._error_actions_box.append(close_btn)

    def _invoke_target_callback(self, cb) -> None:
        target_cfg = (
            self._active_target.config if self._active_target is not None else self._instance_cfg
        )
        self.close()
        if not callable(cb):
            return
        try:
            cb(target_cfg)
        except TypeError:
            cb()

    def _show_toast(self, message: str) -> None:
        present_toast(self._toast_overlay, message)

    def _on_start_clicked(self, _button: Gtk.Button) -> None:
        if self._current_task is None or self._current_task.done():
            self._current_task = asyncio.create_task(self._async_retrieve())

    async def _async_retrieve(self) -> None:
        self.stack.set_visible_child_name("progress")
        try:
            self.progress_label.set_label(_("Checking Android Instance session…"))
            await prepare_gsf_instance(
                self.service,
                bridge=self._bridge,
                instance_cfg=self._instance_cfg,
                on_status=lambda msg: self.progress_label.set_label(msg),
            )
            self.progress_label.set_label(_("Querying Google Services Framework database…"))
            self.gsf_id = await retrieve_gsf_id(self.service, timeout=30)
            self.id_display.set_label(self.gsf_id)
            self.stack.set_visible_child_name("complete")
        except asyncio.CancelledError:
            return
        except GsfError as exc:
            logger.error("Failed to retrieve GSF ID (%s): %s", exc.kind.value, exc)
            icon_map = {
                GsfErrorKind.BRIDGE_UNAVAILABLE: "network-offline-symbolic",
                GsfErrorKind.SESSION_START_FAILED: "network-offline-symbolic",
                GsfErrorKind.BOOT_TIMEOUT: "network-offline-symbolic",
                GsfErrorKind.NO_GAPPS: "dialog-warning-symbolic",
                GsfErrorKind.GSF_ID_EMPTY: "dialog-warning-symbolic",
                GsfErrorKind.UNKNOWN: "dialog-error-symbolic",
            }
            self.error_page.set_icon_name(icon_map.get(exc.kind, "dialog-error-symbolic"))
            desc = f"{exc}\n\n{exc.remediation}" if exc.remediation else str(exc)
            self.error_page.set_description(desc)
            self._rebuild_error_actions(exc.recovery_actions)
            self.stack.set_visible_child_name("error")
        except Exception as exc:
            logger.error("Failed to retrieve GSF ID: %s", exc)
            self.error_page.set_icon_name("dialog-error-symbolic")
            self.error_page.set_description(str(exc))
            self._rebuild_error_actions(
                (GsfRecoveryAction.RETRY, GsfRecoveryAction.OPEN_DIAGNOSTICS)
            )
            self.stack.set_visible_child_name("error")
        finally:
            self._current_task = None

    def _on_cancel_clicked(self, _button: Gtk.Button) -> None:
        if self._current_task and not self._current_task.done():
            self._current_task.cancel()
        self.close()

    def _on_copy_clicked(self, _button: Gtk.Button) -> None:
        if not self.gsf_id:
            return
        display = Gdk.Display.get_default()
        if display is not None:
            display.get_clipboard().set(self.gsf_id)
            self._show_toast(_("GSF ID copied to clipboard"))

    def _open_registration_page(self) -> None:
        try:
            launcher = Gtk.UriLauncher.new(UNCERTIFIED_REGISTRATION_URL)
            launcher.launch(self._parent, None, None, None)
        except Exception:
            webbrowser.open(UNCERTIFIED_REGISTRATION_URL)

    def _on_clear_clicked(self, _button: Gtk.Button) -> None:
        if self._current_task is None or self._current_task.done():
            self._current_task = asyncio.create_task(self._async_clear_data())

    async def _async_clear_data(self) -> None:
        self.clear_btn.set_sensitive(False)
        self.clear_btn.set_label(_("Clearing…"))
        self._clear_spinner.set_visible(True)
        try:
            await clear_google_services(self.service)
            self._show_toast(_("Cleared Google Play Services and Play Store data"))
        except Exception as exc:
            logger.error("Failed to clear Google Services data: %s", exc)
            self._show_toast(_("Failed to clear data: {error}").format(error=exc))
        finally:
            self._clear_spinner.set_visible(False)
            self.clear_btn.set_sensitive(True)
            self.clear_btn.set_label(_("Clear Data"))
            self._current_task = None

    def _on_closed(self, _dialog: Adw.Dialog) -> None:
        if self._current_task and not self._current_task.done():
            self._current_task.cancel()

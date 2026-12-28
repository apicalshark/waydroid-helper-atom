"""Guided 3-step Pure-Libadwaita First-Run Setup Wizard."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from gettext import gettext as _
from typing import Literal

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, GLib, Gtk

from waydroid_aio.core.diagnostics_service import detect_binder_support
from waydroid_aio.core.display_presets import DISPLAY_PRESETS
from waydroid_aio.core.extensions.manager import probe_bwrap_binary_async
from waydroid_aio.core.instance_store import InstanceConfig, InstanceStore
from waydroid_aio.ui.dialogs import DialogTaskTracker, present_toast


@dataclass(frozen=True)
class SetupWizardOutcome:
    """Typed completion outcome emitted by `SetupWizardDialog`."""

    action: Literal["completed", "skipped", "dismissed"]
    instance: InstanceConfig | None = None
    created: bool = False
    modified: bool = False


def _detect_binder_status() -> tuple[bool, str]:
    """Check kernel binder availability consistently with DiagnosticsService."""
    detected, detail = detect_binder_support()
    if detected:
        return True, detail
    return False, _("Not detected — load binder_linux before starting Android Instances.")


class SetupWizardDialog(Adw.Dialog):
    """3-step Libadwaita onboarding wizard: Host Checks -> Base Image Pool -> First Instance."""

    def __init__(
        self,
        parent: Gtk.Window,
        store: InstanceStore,
        *,
        on_open_images: Callable[..., None],
        on_open_diagnostics: Callable[[], None],
        on_finished: Callable[[SetupWizardOutcome], None] | None = None,
    ) -> None:
        super().__init__(
            title=_("Welcome to Waydroid AIO"),
            content_width=560,
            content_height=500,
        )
        self._parent = parent
        self.store = store
        self._on_open_images = on_open_images
        self._on_open_diagnostics = on_open_diagnostics
        self._on_finished = on_finished
        self._step = 0
        self._preset_modified = False
        self._finished_emitted = False
        self._tasks = DialogTaskTracker()
        self._tasks.attach(self)
        self.connect("closed", self._on_dialog_closed)

        self.toast_overlay = Adw.ToastOverlay()
        tv = Adw.ToolbarView()

        header = Adw.HeaderBar(show_end_title_buttons=False, show_start_title_buttons=False)
        self.back_btn = Gtk.Button(label=_("Back"), visible=False)
        self.back_btn.connect("clicked", lambda *_: self._go(self._step - 1))
        header.pack_start(self.back_btn)

        self.skip_btn = Gtk.Button(label=_("Skip"))
        self.skip_btn.connect(
            "clicked", lambda *_: self._finish(SetupWizardOutcome(action="skipped"))
        )
        header.pack_start(self.skip_btn)

        self.title_widget = Adw.WindowTitle(
            title=_("First-Run Setup"),
            subtitle=_("Step 1 of 3 — Host Checks"),
        )
        header.set_title_widget(self.title_widget)

        self.next_btn = Gtk.Button(label=_("Next"))
        self.next_btn.add_css_class("suggested-action")
        self.next_btn.connect("clicked", self._on_next_clicked)
        header.pack_end(self.next_btn)
        tv.add_top_bar(header)

        self.stack = Gtk.Stack(
            transition_type=Gtk.StackTransitionType.SLIDE_LEFT_RIGHT,
            transition_duration=220,
            vexpand=True,
        )
        self.stack.add_named(self._build_step1_host_checks(), "step0")
        self.stack.add_named(self._build_step2_base_images(), "step1")
        self.stack.add_named(self._build_step3_first_instance(), "step2")

        tv.set_content(self.stack)
        self.toast_overlay.set_child(tv)
        self.set_child(self.toast_overlay)
        self._sync_nav()
        GLib.idle_add(self._schedule_step1_checks)

    def _schedule_step1_checks(self) -> bool:
        try:
            self._tasks.track(self._refresh_host_checks_async(force_refresh=False))
        except RuntimeError:
            pass
        return GLib.SOURCE_REMOVE

    def _build_step1_host_checks(self) -> Gtk.Widget:
        page = Adw.PreferencesPage()
        group = Adw.PreferencesGroup(
            title=_("Step 1: Host Readiness"),
            description=_("Verify your Linux host has the kernel and sandbox support needed."),
        )

        self._binder_icon = Gtk.Image(icon_name="content-loading-symbolic")
        self._binder_row = Adw.ActionRow(
            title=_("Linux Binder Kernel Support"),
            subtitle=_("Checking kernel binder support…"),
            use_markup=False,
        )
        self._binder_row.add_suffix(self._binder_icon)
        group.add(self._binder_row)

        self._bwrap_icon = Gtk.Image(icon_name="content-loading-symbolic")
        self._bwrap_row = Adw.ActionRow(
            title=_("Bubblewrap Sandbox (Extensions)"),
            subtitle=_("Checking Bubblewrap sandbox…"),
            use_markup=False,
        )
        self._bwrap_row.add_suffix(self._bwrap_icon)
        group.add(self._bwrap_row)

        recheck_row = Adw.ActionRow(
            title=_("Re-check Host Readiness"),
            subtitle=_("Re-run kernel binder and Bubblewrap checks after installing packages."),
        )
        self._recheck_btn = Gtk.Button(label=_("Re-check"), valign=Gtk.Align.CENTER)
        self._recheck_btn.connect(
            "clicked",
            lambda *_: self._tasks.track(self._refresh_host_checks_async(force_refresh=True)),
        )
        recheck_row.add_suffix(self._recheck_btn)
        group.add(recheck_row)

        diag_row = Adw.ActionRow(
            title=_("Detailed Host Diagnostics"),
            subtitle=_("Inspect kernel, GPU, Wayland, and Host Bridge status."),
        )
        diag_btn = Gtk.Button(label=_("Open Diagnostics…"), valign=Gtk.Align.CENTER)
        diag_btn.connect("clicked", lambda *_: self._on_open_diagnostics())
        diag_row.add_suffix(diag_btn)
        group.add(diag_row)

        page.add(group)
        return page

    async def _refresh_host_checks_async(self, *, force_refresh: bool = False) -> None:
        self._recheck_btn.set_sensitive(False)
        try:
            binder_ok, binder_msg = await asyncio.to_thread(_detect_binder_status)
            self._binder_row.set_subtitle(binder_msg)
            self._binder_icon.set_from_icon_name(
                "emblem-ok-symbolic" if binder_ok else "dialog-warning-symbolic"
            )

            bwrap_path, bwrap_detail = await probe_bwrap_binary_async(force_refresh=force_refresh)
            bwrap_usable = bwrap_path is not None
            self._bwrap_row.set_subtitle(
                _("Ready ({path})").format(path=bwrap_path)
                if bwrap_usable
                else (bwrap_detail or _("Not available — Extensions require bubblewrap."))
            )
            self._bwrap_icon.set_from_icon_name(
                "emblem-ok-symbolic" if bwrap_usable else "dialog-warning-symbolic"
            )
        finally:
            self._recheck_btn.set_sensitive(True)

    def _build_step2_base_images(self) -> Gtk.Widget:
        page = Adw.PreferencesPage()
        group = Adw.PreferencesGroup(
            title=_("Step 2: Base Image Pool"),
            description=_(
                "Download official Android images once into the shared Base Image Pool, or import "
                "local system.img and vendor.img files."
            ),
        )
        self.pool_status_row = Adw.ActionRow(
            title=_("Pool Status"),
            use_markup=False,
        )
        dl_btn = Gtk.Button(label=_("Download / Import Images…"), valign=Gtk.Align.CENTER)
        dl_btn.add_css_class("suggested-action")
        dl_btn.connect("clicked", lambda *_: self._open_images_with_callback())
        self.pool_status_row.add_suffix(dl_btn)
        group.add(self.pool_status_row)
        self.refresh_pool_status()
        page.add(group)
        return page

    def _open_images_with_callback(self) -> None:
        try:
            self._on_open_images(on_complete_extra=self.refresh_pool_status)
        except TypeError:
            self._on_open_images()

    def refresh_pool_status(self) -> None:
        ready = self.store.has_base_images()
        self.pool_status_row.set_subtitle(
            _("Ready — Android base images are installed.")
            if ready
            else _("Not installed yet — click Download / Import Images.")
        )

    def _build_step3_first_instance(self) -> Gtk.Widget:
        page = Adw.PreferencesPage()
        group = Adw.PreferencesGroup(
            title=_("Step 3: First Android Instance"),
            description=_("Choose a name and display preset for your Android Instance."),
        )
        self.inst_name_row = Adw.EntryRow(title=_("Instance Name"))
        existing = self.store.list_instances()
        self.inst_name_row.set_text(existing[0].name if existing else "Default")
        group.add(self.inst_name_row)

        preset_labels = [label for label, _, _, _ in DISPLAY_PRESETS]
        if existing:
            cur = existing[0]
            preset_labels = [
                _("Keep Existing ({w}×{h} · {dpi} dpi)").format(
                    w=cur.width, h=cur.height, dpi=cur.dpi
                ),
                *preset_labels,
            ]
        self._has_existing_keep_option = bool(existing)
        self.preset_row = Adw.ComboRow(
            title=_("Display Preset"),
            model=Gtk.StringList.new(preset_labels),
        )
        self.preset_row.connect(
            "notify::selected", lambda *_: setattr(self, "_preset_modified", True)
        )
        group.add(self.preset_row)
        page.add(group)
        return page

    def _go(self, step: int) -> None:
        self._step = max(0, min(2, step))
        self.stack.set_visible_child_name(f"step{self._step}")
        if self._step == 1:
            self.refresh_pool_status()
        self._sync_nav()

    def _sync_nav(self) -> None:
        subtitles = (
            _("Step 1 of 3 — Host Checks"),
            _("Step 2 of 3 — Base Image Pool"),
            _("Step 3 of 3 — First Instance"),
        )
        self.title_widget.set_subtitle(subtitles[self._step])
        self.back_btn.set_visible(self._step > 0)
        # Keep exit control visible on all steps so users can always leave onboarding cleanly.
        self.skip_btn.set_visible(True)
        self.skip_btn.set_label(_("Skip") if self._step == 0 else _("Close"))
        self.next_btn.set_label(_("Finish") if self._step == 2 else _("Next"))

    def _on_next_clicked(self, _btn: Gtk.Button) -> None:
        if self._step < 2:
            self._go(self._step + 1)
            return
        name = self.inst_name_row.get_text().strip() or "Default"
        raw_idx = int(self.preset_row.get_selected())
        created_new = False
        modified = False
        try:
            existing = self.store.list_instances()
            if existing:
                cur = existing[0]
                if self._has_existing_keep_option and raw_idx == 0:
                    if name != cur.name:
                        cfg = self.store.update_instance(cur.id, name=name)
                        modified = True
                    else:
                        cfg = cur
                else:
                    preset_idx = max(
                        0,
                        min(
                            raw_idx - (1 if self._has_existing_keep_option else 0),
                            len(DISPLAY_PRESETS) - 1,
                        ),
                    )
                    _lbl, width, height, dpi = DISPLAY_PRESETS[preset_idx]
                    cfg = self.store.update_instance(
                        cur.id, name=name, width=width, height=height, dpi=dpi
                    )
                    modified = True
            else:
                preset_idx = max(0, min(raw_idx, len(DISPLAY_PRESETS) - 1))
                _lbl, width, height, dpi = DISPLAY_PRESETS[preset_idx]
                cfg = self.store.create_instance(name, width=width, height=height, dpi=dpi)
                created_new = True
                modified = True
        except Exception as exc:
            present_toast(self.toast_overlay, str(exc), assertive=True)
            return
        self._finish(
            SetupWizardOutcome(
                action="completed",
                instance=cfg,
                created=created_new,
                modified=modified,
            )
        )

    def _on_dialog_closed(self, *_args) -> None:
        if not self._finished_emitted:
            self._finished_emitted = True
            if callable(self._on_finished):
                self._on_finished(SetupWizardOutcome(action="dismissed"))

    def _finish(self, outcome: SetupWizardOutcome) -> None:
        if not self._finished_emitted:
            self._finished_emitted = True
            if callable(self._on_finished):
                self._on_finished(outcome)
        self.close()

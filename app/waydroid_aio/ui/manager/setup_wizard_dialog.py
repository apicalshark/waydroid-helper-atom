"""Guided 3-step Pure-Libadwaita First-Run Setup Wizard."""

from __future__ import annotations

from collections.abc import Callable
from gettext import gettext as _
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gtk

from waydroid_aio.core.extensions.manager import probe_bwrap_binary
from waydroid_aio.core.instance_store import InstanceConfig, InstanceStore
from waydroid_aio.ui.manager.new_instance_dialog import DISPLAY_PRESETS


class SetupWizardDialog(Adw.Dialog):
    """3-step Libadwaita onboarding wizard: Host Checks -> Base Image Pool -> First Instance."""

    def __init__(
        self,
        parent: Gtk.Window,
        store: InstanceStore,
        *,
        on_open_images: Callable[[], None],
        on_open_diagnostics: Callable[[], None],
        on_finished: Callable[[InstanceConfig | None], None] | None = None,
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

        self.toast_overlay = Adw.ToastOverlay()
        tv = Adw.ToolbarView()

        header = Adw.HeaderBar(show_end_title_buttons=False, show_start_title_buttons=False)
        self.back_btn = Gtk.Button(label=_("Back"), visible=False)
        self.back_btn.connect("clicked", lambda *_: self._go(self._step - 1))
        header.pack_start(self.back_btn)

        self.skip_btn = Gtk.Button(label=_("Skip"))
        self.skip_btn.connect("clicked", lambda *_: self._finish(None))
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

    def _build_step1_host_checks(self) -> Gtk.Widget:
        page = Adw.PreferencesPage()
        group = Adw.PreferencesGroup(
            title=_("Step 1: Host Readiness"),
            description=_("Verify your Linux host has the kernel and sandbox support needed."),
        )

        binder_ok = Path("/dev/binderfs").exists() or Path("/dev/binder").exists()
        binder_row = Adw.ActionRow(
            title=_("Linux Binder Kernel Support"),
            subtitle=(
                _("Detected (/dev/binderfs or /dev/binder)")
                if binder_ok
                else _("Not detected — load binder_linux before starting Android Instances.")
            ),
            use_markup=False,
        )
        binder_row.add_suffix(
            Gtk.Image(icon_name="emblem-ok-symbolic" if binder_ok else "dialog-warning-symbolic")
        )
        group.add(binder_row)

        bwrap_path, bwrap_detail = probe_bwrap_binary()
        bwrap_usable = bwrap_path is not None
        bwrap_row = Adw.ActionRow(
            title=_("Bubblewrap Sandbox (Extensions)"),
            subtitle=(
                _("Ready ({path})").format(path=bwrap_path)
                if bwrap_usable
                else (bwrap_detail or _("Not available — Extensions require bubblewrap."))
            ),
            use_markup=False,
        )
        bwrap_row.add_suffix(
            Gtk.Image(icon_name="emblem-ok-symbolic" if bwrap_usable else "dialog-warning-symbolic")
        )
        group.add(bwrap_row)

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
        dl_btn.connect("clicked", lambda *_: self._on_open_images())
        self.pool_status_row.add_suffix(dl_btn)
        group.add(self.pool_status_row)
        self.refresh_pool_status()
        page.add(group)
        return page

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
        self.preset_row = Adw.ComboRow(
            title=_("Display Preset"),
            model=Gtk.StringList.new(preset_labels),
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
        self.skip_btn.set_visible(self._step == 0)
        self.next_btn.set_label(_("Finish") if self._step == 2 else _("Next"))

    def _on_next_clicked(self, _btn: Gtk.Button) -> None:
        if self._step < 2:
            self._go(self._step + 1)
            return
        name = self.inst_name_row.get_text().strip() or "Default"
        idx = min(int(self.preset_row.get_selected()), len(DISPLAY_PRESETS) - 1)
        _lbl, width, height, dpi = DISPLAY_PRESETS[idx]
        try:
            existing = self.store.list_instances()
            if existing:
                cfg = self.store.update_instance(
                    existing[0].id, name=name, width=width, height=height, dpi=dpi
                )
            else:
                cfg = self.store.create_instance(name, width=width, height=height, dpi=dpi)
        except Exception as exc:
            self.toast_overlay.add_toast(Adw.Toast.new(str(exc)))
            return
        self._finish(cfg)

    def _finish(self, cfg: InstanceConfig | None) -> None:
        if callable(self._on_finished):
            self._on_finished(cfg)
        self.close()

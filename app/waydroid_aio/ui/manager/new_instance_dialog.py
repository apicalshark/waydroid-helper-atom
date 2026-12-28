"""Pure-Libadwaita dialog for creating fresh or cloned Android Instances."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from gettext import gettext as _

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, GLib, Gtk

from waydroid_aio.core.display_presets import (
    DISPLAY_DPI_BOUNDS,
    DISPLAY_HEIGHT_BOUNDS,
    DISPLAY_PRESETS,
    DISPLAY_WIDTH_BOUNDS,
)
from waydroid_aio.core.instance_store import (
    InstanceConfig,
    InstanceOperationCancelled,
    InstanceStore,
)
from waydroid_aio.ui.a11y import set_accessible_label
from waydroid_aio.ui.dialogs import present_toast


class NewInstanceDialog(Adw.Dialog):
    """Native Adw.Dialog to create a fresh or cloned Android Instance."""

    def __init__(
        self,
        store: InstanceStore,
        *,
        clone_source: InstanceConfig | None = None,
        on_created: Callable[[InstanceConfig], None] | None = None,
        is_running_fn: Callable[[str], bool] | None = None,
    ) -> None:
        super().__init__(
            title=_("Clone Android Instance") if clone_source else _("New Android Instance"),
            content_width=480,
            content_height=560,
        )
        self.store = store
        self.clone_source = clone_source
        self._on_created = on_created
        self._is_running_fn = is_running_fn
        self._instances = store.list_instances()
        self._busy = False
        self._cancel_event: threading.Event | None = None

        self.toast_overlay = Adw.ToastOverlay()
        toolbar_view = Adw.ToolbarView()
        header = Adw.HeaderBar(show_end_title_buttons=False, show_start_title_buttons=False)

        self.cancel_btn = Gtk.Button(label=_("_Cancel"), use_underline=True)
        self.cancel_btn.connect("clicked", self._on_cancel_clicked)
        header.pack_start(self.cancel_btn)

        self.busy_spinner = Adw.Spinner(visible=False)
        header.pack_end(self.busy_spinner)

        self.create_btn = Gtk.Button(
            label=_("_Clone") if clone_source else _("C_reate"),
            use_underline=True,
        )
        self.create_btn.add_css_class("suggested-action")
        self.create_btn.connect("clicked", self._on_submit)
        header.pack_end(self.create_btn)
        toolbar_view.add_top_bar(header)

        page = Adw.PreferencesPage()

        # Instance Details group
        basic_group = Adw.PreferencesGroup(title=_("Android Instance Details"))
        self.name_row = Adw.EntryRow(title=_("Instance Name"))
        self.name_row.connect("entry-activated", lambda *_: self._on_submit(self.create_btn))
        try:
            next_slot = store.allocate_slot()
        except ValueError:
            next_slot = len(self._instances)
        default_name = f"{clone_source.name} Copy" if clone_source else f"Instance {next_slot}"
        self.name_row.set_text(default_name)
        basic_group.add(self.name_row)

        mode_model = Gtk.StringList.new([_("Fresh Android Instance"), _("Clone Existing Instance")])
        self.mode_row = Adw.ComboRow(title=_("Creation Mode"), model=mode_model)
        self.mode_row.set_selected(1 if clone_source else 0)
        self.mode_row.connect("notify::selected", self._on_mode_changed)
        basic_group.add(self.mode_row)

        source_names = [f"{inst.name} ({inst.id})" for inst in self._instances]
        self.source_row = Adw.ComboRow(
            title=_("Source Instance"),
            model=Gtk.StringList.new(source_names),
        )
        if clone_source:
            for idx, inst in enumerate(self._instances):
                if inst.id == clone_source.id:
                    self.source_row.set_selected(idx)
                    break
        self.source_row.connect("notify::selected", self._on_source_changed)
        self.source_row.set_visible(bool(clone_source))
        basic_group.add(self.source_row)
        page.add(basic_group)

        # Display geometry group
        display_group = Adw.PreferencesGroup(title=_("Display"))
        preset_labels = [label for label, _, _, _ in DISPLAY_PRESETS]
        self.preset_row = Adw.ComboRow(
            title=_("Preset"),
            model=Gtk.StringList.new(preset_labels),
        )
        self.preset_row.connect("notify::selected", self._on_preset_changed)
        display_group.add(self.preset_row)

        init_w = clone_source.width if clone_source else DISPLAY_PRESETS[0][1]
        init_h = clone_source.height if clone_source else DISPLAY_PRESETS[0][2]
        init_dpi = clone_source.dpi if clone_source else DISPLAY_PRESETS[0][3]

        self.width_row = Adw.SpinRow.new_with_range(
            DISPLAY_WIDTH_BOUNDS[0], DISPLAY_WIDTH_BOUNDS[1], 10
        )
        self.width_row.set_title(_("Width (px)"))
        self.width_row.set_value(init_w)
        display_group.add(self.width_row)

        self.height_row = Adw.SpinRow.new_with_range(
            DISPLAY_HEIGHT_BOUNDS[0], DISPLAY_HEIGHT_BOUNDS[1], 10
        )
        self.height_row.set_title(_("Height (px)"))
        self.height_row.set_value(init_h)
        display_group.add(self.height_row)

        self.dpi_row = Adw.SpinRow.new_with_range(DISPLAY_DPI_BOUNDS[0], DISPLAY_DPI_BOUNDS[1], 20)
        self.dpi_row.set_title(_("Density (DPI)"))
        self.dpi_row.set_value(init_dpi)
        display_group.add(self.dpi_row)
        page.add(display_group)

        # Base Image Pool override group
        image_group = Adw.PreferencesGroup(
            title=_("Base Image Pool Override"),
            description=_(
                "Android Instances share the Base Image Pool by default. "
                "Enable an override only when this instance needs a different Android build."
            ),
        )
        has_custom = bool(clone_source and clone_source.images_path)
        self.override_switch = Adw.SwitchRow(
            title=_("Use Custom Images Directory"),
            subtitle=str(store.image_pool_dir),
            active=has_custom,
        )
        self.override_switch.connect("notify::active", self._on_override_toggled)
        image_group.add(self.override_switch)

        self.images_path_row = Adw.EntryRow(title=_("Custom Images Directory"))
        self.images_path_row.set_text(
            clone_source.images_path if (clone_source and clone_source.images_path) else ""
        )
        browse_btn = Gtk.Button(
            icon_name="folder-open-symbolic",
            tooltip_text=_("Browse for Images Directory"),
            valign=Gtk.Align.CENTER,
        )
        browse_btn.add_css_class("flat")
        set_accessible_label(browse_btn, _("Browse for Custom Images Directory"))
        browse_btn.connect("clicked", self._on_browse_images_dir)
        self._browse_btn = browse_btn
        self.images_path_row.add_suffix(browse_btn)
        self.images_path_row.set_visible(has_custom)
        image_group.add(self.images_path_row)
        page.add(image_group)

        # Inline clone progress group
        self.progress_group = Adw.PreferencesGroup(visible=False)
        progress_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.progress_bar = Gtk.ProgressBar(show_text=True, text=_("Cloning…"))
        progress_box.append(self.progress_bar)
        self.progress_group.add(progress_box)
        page.add(self.progress_group)

        self.error_label = Gtk.Label(visible=False, wrap=True, xalign=0)
        self.error_label.add_css_class("error")
        error_group = Adw.PreferencesGroup()
        error_group.add(self.error_label)
        page.add(error_group)

        toolbar_view.set_content(page)
        self.toast_overlay.set_child(toolbar_view)
        self.set_child(self.toast_overlay)
        self.set_default_widget(self.create_btn)
        self.connect("closed", self._on_closed)

    def _selected_source_instance(self) -> InstanceConfig | None:
        if not self._instances:
            return None
        idx = min(int(self.source_row.get_selected()), len(self._instances) - 1)
        return self._instances[idx]

    def _sync_from_source(self, source: InstanceConfig) -> None:
        self.width_row.set_value(source.width)
        self.height_row.set_value(source.height)
        self.dpi_row.set_value(source.dpi)
        has_custom = bool(source.images_path)
        self.override_switch.set_active(has_custom)
        self.images_path_row.set_text(source.images_path or "")
        self.images_path_row.set_visible(has_custom)

    def _on_mode_changed(self, row: Adw.ComboRow, _pspec) -> None:
        is_clone = row.get_selected() == 1
        self.source_row.set_visible(is_clone)
        self.create_btn.set_label(_("_Clone") if is_clone else _("C_reate"))
        self.set_title(_("Clone Android Instance") if is_clone else _("New Android Instance"))
        self.error_label.set_visible(False)
        if is_clone:
            src = self._selected_source_instance()
            if src is not None:
                self._sync_from_source(src)
        else:
            self.override_switch.set_active(False)
            self.images_path_row.set_text("")
            self.images_path_row.set_visible(False)
            self._on_preset_changed(self.preset_row, None)

    def _on_source_changed(self, _row: Adw.ComboRow, _pspec) -> None:
        if self.mode_row.get_selected() != 1:
            return
        src = self._selected_source_instance()
        if src is not None:
            self._sync_from_source(src)

    def _on_preset_changed(self, row: Adw.ComboRow, _pspec) -> None:
        idx = min(int(row.get_selected()), len(DISPLAY_PRESETS) - 1)
        _label, width, height, dpi = DISPLAY_PRESETS[idx]
        self.width_row.set_value(width)
        self.height_row.set_value(height)
        self.dpi_row.set_value(dpi)

    def _on_override_toggled(self, row: Adw.SwitchRow, _pspec) -> None:
        self.images_path_row.set_visible(row.get_active())
        self.error_label.set_visible(False)

    def _on_browse_images_dir(self, _button: Gtk.Button) -> None:
        root = self.get_root()
        parent = root if isinstance(root, Gtk.Window) else None
        dialog = Gtk.FileDialog(title=_("Select Custom Images Directory"))

        def on_picked(dlg: Gtk.FileDialog, res) -> None:
            try:
                gfile = dlg.select_folder_finish(res)
                if gfile and gfile.get_path():
                    self.images_path_row.set_text(gfile.get_path())
            except GLib.Error:
                return

        dialog.select_folder(parent, None, on_picked)

    def _show_validation_error(self, message: str) -> None:
        self.error_label.set_label(message)
        self.error_label.set_visible(True)
        present_toast(self.toast_overlay, message, assertive=True)

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        for widget in (
            self.create_btn,
            self.name_row,
            self.mode_row,
            self.source_row,
            self.preset_row,
            self.width_row,
            self.height_row,
            self.dpi_row,
            self.override_switch,
            self.images_path_row,
            self._browse_btn,
        ):
            widget.set_sensitive(not busy)
        self.busy_spinner.set_visible(busy)
        self.progress_group.set_visible(busy)
        self.set_can_close(not busy)
        self.cancel_btn.set_label(_("Cancel Clone") if busy else _("_Cancel"))

    def _on_cancel_clicked(self, _button: Gtk.Button) -> None:
        if self._busy and self._cancel_event is not None:
            self._cancel_event.set()
            self.progress_bar.set_text(_("Cancelling…"))
            return
        self.close()

    def _on_closed(self, _dialog: Adw.Dialog) -> None:
        if self._cancel_event is not None:
            self._cancel_event.set()

    def _on_submit(self, _button: Gtk.Button) -> None:
        if self._busy:
            return
        name = self.name_row.get_text().strip()
        if not name:
            self._show_validation_error(_("Please enter a name for the Android Instance."))
            return

        self.error_label.set_visible(False)
        width = int(self.width_row.get_value())
        height = int(self.height_row.get_value())
        dpi = int(self.dpi_row.get_value())

        custom_images: str | None = None
        if self.override_switch.get_active():
            raw_images = self.images_path_row.get_text().strip()
            if not raw_images:
                self._show_validation_error(_("Please enter or select a custom images directory."))
                return
            custom_images = raw_images

        if self.mode_row.get_selected() == 1 and self._instances:
            src_idx = min(int(self.source_row.get_selected()), len(self._instances) - 1)
            source = self._instances[src_idx]
            if (self._is_running_fn and self._is_running_fn(source.id)) or (
                self.store.has_active_mounts(source.id)
            ):
                self._show_validation_error(
                    _("Stop '{name}' before cloning it.").format(name=source.name)
                )
                return
            asyncio.create_task(self._do_clone(source.id, name, custom_images, width, height, dpi))
            return

        try:
            created = self.store.create_instance(
                name,
                width=width,
                height=height,
                dpi=dpi,
                images_path=custom_images,
            )
        except Exception as exc:
            self._show_validation_error(str(exc))
            return

        if self._on_created:
            self._on_created(created)
        self.close()

    async def _do_clone(
        self,
        source_id: str,
        name: str,
        custom_images: str | None,
        width: int,
        height: int,
        dpi: int,
    ) -> None:
        self._cancel_event = threading.Event()
        self.progress_bar.set_fraction(0.0)
        self.progress_bar.set_text(_("Cloning…"))
        self._set_busy(True)

        def _on_progress(fraction: float, message: str) -> None:
            def _apply() -> bool:
                self.progress_bar.set_fraction(max(0.0, min(1.0, fraction)))
                self.progress_bar.set_text(message)
                return GLib.SOURCE_REMOVE

            GLib.idle_add(_apply)

        try:
            created = await asyncio.to_thread(
                self.store.clone_instance,
                source_id,
                name,
                images_path=custom_images,
                inherit_images_path=False,
                width=width,
                height=height,
                dpi=dpi,
                progress_cb=_on_progress,
                cancel_event=self._cancel_event,
            )
        except InstanceOperationCancelled:
            self._cancel_event = None
            self._set_busy(False)
            present_toast(self.toast_overlay, _("Android Instance clone cancelled."))
            return
        except Exception as exc:
            self._cancel_event = None
            self._set_busy(False)
            self._show_validation_error(str(exc))
            return
        self._cancel_event = None
        self._set_busy(False)
        if self._on_created:
            self._on_created(created)
        self.close()

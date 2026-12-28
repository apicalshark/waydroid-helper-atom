"""Pure-Libadwaita Macro Library dialog for managing saved per-instance macros."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import replace
from gettext import gettext as _
from pathlib import Path

from gi.repository import Adw, Gdk, Gio, GLib, Gtk

from waydroid_aio.core.macro_store import (
    MacroEntry,
    MacroStore,
    merge_macro_recordings,
    normalize_hotkey,
)
from waydroid_aio.ui.a11y import set_accessible_label
from waydroid_aio.ui.dialogs import escape_markup, present_toast
from waydroid_aio.ui.shortcuts import reserved_macro_hotkeys

_RESERVED_EMULATOR_HOTKEYS = reserved_macro_hotkeys()

_MODIFIER_KEYVALS = frozenset(
    {
        Gdk.KEY_Shift_L,
        Gdk.KEY_Shift_R,
        Gdk.KEY_Control_L,
        Gdk.KEY_Control_R,
        Gdk.KEY_Alt_L,
        Gdk.KEY_Alt_R,
        Gdk.KEY_Super_L,
        Gdk.KEY_Super_R,
        Gdk.KEY_Meta_L,
        Gdk.KEY_Meta_R,
    }
)


def format_key_event_hotkey(keyval: int, state: Gdk.ModifierType) -> str:
    """Format a GDK key-pressed event into a canonical normalized hotkey string."""
    if keyval in _MODIFIER_KEYVALS:
        return ""
    name = Gdk.keyval_name(keyval) or ""
    if not name:
        return ""
    mods = state & Gtk.accelerator_get_default_mod_mask()
    parts: list[str] = []
    if mods & Gdk.ModifierType.CONTROL_MASK:
        parts.append("Ctrl")
    if mods & Gdk.ModifierType.ALT_MASK:
        parts.append("Alt")
    if mods & Gdk.ModifierType.SHIFT_MASK:
        parts.append("Shift")
    if mods & Gdk.ModifierType.SUPER_MASK:
        parts.append("Super")
    parts.append(name)
    return normalize_hotkey("+".join(parts))


class MacroSaveDialog(Adw.Dialog):
    """Pure-Libadwaita naming dialog for saving a recorded macro."""

    def __init__(
        self,
        parent: Gtk.Window,
        default_name: str,
        *,
        on_save: Callable[[str], None],
    ) -> None:
        super().__init__(
            title=_("Save Macro to Library"),
            content_width=400,
            content_height=220,
        )
        self._parent = parent
        self._on_save = on_save

        tv = Adw.ToolbarView()
        tv.add_top_bar(Adw.HeaderBar())
        page = Adw.PreferencesPage()
        group = Adw.PreferencesGroup(
            description=_("Give this recorded input sequence a memorable name."),
        )
        self.name_row = Adw.EntryRow(title=_("Macro Name"))
        self.name_row.set_text(default_name)
        self.name_row.connect("entry-activated", self._submit)
        group.add(self.name_row)

        btn_box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=8,
            halign=Gtk.Align.END,
            margin_top=12,
        )
        cancel_btn = Gtk.Button(label=_("Cancel"))
        cancel_btn.connect("clicked", lambda *_: self.close())
        btn_box.append(cancel_btn)

        save_btn = Gtk.Button(label=_("Save"))
        save_btn.add_css_class("suggested-action")
        save_btn.set_sensitive(bool(default_name.strip()))
        save_btn.connect("clicked", self._submit)
        self.name_row.connect(
            "changed", lambda row: save_btn.set_sensitive(bool(row.get_text().strip()))
        )
        btn_box.append(save_btn)
        group.add(btn_box)

        page.add(group)
        tv.set_content(page)
        self.set_child(tv)

    def _submit(self, *_args) -> None:
        name = self.name_row.get_text().strip()
        if not name:
            return
        self._on_save(name)
        self.close()


class MacroSettingsDialog(Adw.Dialog):
    """Pure-Libadwaita editor for macro playback settings, scheduling, and press-to-bind hotkey."""

    def __init__(
        self,
        macro: MacroEntry,
        *,
        on_save: Callable[[MacroEntry], None],
        existing_macros: list[MacroEntry] | None = None,
    ) -> None:
        super().__init__(
            title=_("Edit Macro Settings"),
            content_width=460,
            content_height=560,
        )
        self._macro = macro
        self._on_save = on_save
        self._existing_hotkeys: dict[str, str] = {
            normalize_hotkey(m.hotkey): m.name
            for m in (existing_macros or [])
            if m.id != macro.id and normalize_hotkey(m.hotkey)
        }
        self._captured_hotkey: str = normalize_hotkey(macro.hotkey)
        self._capturing: bool = False

        tv = Adw.ToolbarView()
        hb = Adw.HeaderBar()
        self._save_btn = Gtk.Button(label=_("Save"))
        self._save_btn.add_css_class("suggested-action")
        self._save_btn.connect("clicked", self._submit)
        hb.pack_end(self._save_btn)
        tv.add_top_bar(hb)

        page = Adw.PreferencesPage()
        general = Adw.PreferencesGroup(title=_("General"))
        self.name_row = Adw.EntryRow(title=_("Name"))
        self.name_row.set_text(macro.name)
        self.name_row.connect("entry-activated", self._submit)
        general.add(self.name_row)

        # Press-to-bind live key-capture row
        self.hotkey_row = Adw.ActionRow(
            title=_("Window Hotkey"),
            subtitle=self._hotkey_subtitle(),
        )
        self._capture_btn = Gtk.ToggleButton(
            label=self._captured_hotkey or _("Press to Bind…"),
            valign=Gtk.Align.CENTER,
        )
        self._capture_btn.connect("toggled", self._on_capture_toggled)
        self._clear_hotkey_btn = Gtk.Button(
            icon_name="edit-clear-symbolic",
            tooltip_text=_("Clear Hotkey"),
            valign=Gtk.Align.CENTER,
            visible=bool(self._captured_hotkey),
        )
        set_accessible_label(self._clear_hotkey_btn, _("Clear Hotkey"))
        self._clear_hotkey_btn.add_css_class("flat")
        self._clear_hotkey_btn.connect("clicked", self._on_clear_hotkey)
        self.hotkey_row.add_suffix(self._capture_btn)
        self.hotkey_row.add_suffix(self._clear_hotkey_btn)
        general.add(self.hotkey_row)

        self._hotkey_conflict_lbl = Gtk.Label(xalign=0, wrap=True, visible=False)
        self._hotkey_conflict_lbl.add_css_class("error")
        self._hotkey_conflict_lbl.add_css_class("caption")
        general.add(self._hotkey_conflict_lbl)
        page.add(general)

        key_ctrl = Gtk.EventControllerKey()
        key_ctrl.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        key_ctrl.connect("key-pressed", self._on_key_pressed)
        self.add_controller(key_ctrl)

        playback = Adw.PreferencesGroup(title=escape_markup(_("Playback & Scheduling")))
        self.loop_row = Adw.SwitchRow(
            title=_("Infinite Loop"),
            subtitle=_("Repeat until manually stopped or duration limit is reached"),
        )
        self.loop_row.set_active(bool(macro.infinite_loop))
        playback.add(self.loop_row)

        self.repeat_row = Adw.SpinRow.new_with_range(1, 999, 1)
        self.repeat_row.set_title(_("Repeat Count"))
        self.repeat_row.set_value(max(1, int(macro.repeat_count)))
        self.repeat_row.set_sensitive(not macro.infinite_loop)
        self.loop_row.connect(
            "notify::active",
            lambda sw, _p: self.repeat_row.set_sensitive(not sw.get_active()),
        )
        playback.add(self.repeat_row)

        self.speed_row = Adw.SpinRow.new_with_range(0.25, 4.0, 0.25)
        self.speed_row.set_digits(2)
        self.speed_row.set_title(_("Playback Speed (x)"))
        self.speed_row.set_value(max(0.25, min(4.0, float(macro.speed))))
        playback.add(self.speed_row)

        self.interval_row = Adw.SpinRow.new_with_range(0, 60000, 100)
        self.interval_row.set_title(_("Delay Between Repeats (ms)"))
        self.interval_row.set_value(max(0, int(macro.interval_ms)))
        playback.add(self.interval_row)

        self.duration_row = Adw.SpinRow.new_with_range(0, 86400, 10)
        self.duration_row.set_title(_("Max Duration Limit (seconds)"))
        self.duration_row.set_subtitle(_("0 = unlimited; stops loop cleanly after this duration"))
        self.duration_row.set_value(max(0, int(macro.max_duration_sec)))
        playback.add(self.duration_row)

        self.auto_start_row = Adw.SwitchRow(
            title=_("Auto-Start on Boot"),
            subtitle=_("Automatically run this macro once the Android Instance is ready"),
        )
        self.auto_start_row.set_active(bool(macro.auto_start))
        playback.add(self.auto_start_row)
        page.add(playback)

        tv.set_content(page)
        self.set_child(tv)
        self._validate_hotkey()

    def _hotkey_subtitle(self) -> str:
        if self._capturing:
            return _("Press any key combination now (Escape to cancel)…")
        if self._captured_hotkey:
            return _("Bound to {hk}").format(hk=self._captured_hotkey)
        return _("Click 'Press to Bind…' then press a key or modifier combo")

    def _on_capture_toggled(self, btn: Gtk.ToggleButton) -> None:
        self._capturing = btn.get_active()
        if self._capturing:
            btn.set_label(_("Press a key…"))
            btn.add_css_class("suggested-action")
        else:
            btn.set_label(self._captured_hotkey or _("Press to Bind…"))
            btn.remove_css_class("suggested-action")
        self.hotkey_row.set_subtitle(self._hotkey_subtitle())

    def _on_clear_hotkey(self, _btn: Gtk.Button) -> None:
        self._captured_hotkey = ""
        self._capturing = False
        self._capture_btn.set_active(False)
        self._capture_btn.set_label(_("Press to Bind…"))
        self._clear_hotkey_btn.set_visible(False)
        self.hotkey_row.set_subtitle(self._hotkey_subtitle())
        self._validate_hotkey()

    def _on_key_pressed(self, _ctrl, keyval: int, _keycode: int, state: Gdk.ModifierType) -> bool:
        if not self._capturing:
            return False
        if keyval == Gdk.KEY_Escape:
            self._capturing = False
            self._capture_btn.set_active(False)
            return True
        formatted = format_key_event_hotkey(keyval, state)
        if not formatted:
            return True
        self._captured_hotkey = formatted
        self._capturing = False
        self._capture_btn.set_active(False)
        self._capture_btn.set_label(formatted)
        self._clear_hotkey_btn.set_visible(True)
        self.hotkey_row.set_subtitle(self._hotkey_subtitle())
        self._validate_hotkey()
        return True

    def _validate_hotkey(self) -> bool:
        hk = self._captured_hotkey
        conflict = ""
        if hk in _RESERVED_EMULATOR_HOTKEYS:
            conflict = _("'{hk}' is reserved by an Emulator Window shortcut.").format(hk=hk)
        elif hk and hk in self._existing_hotkeys:
            conflict = _("'{hk}' is already assigned to macro '{name}'.").format(
                hk=hk, name=self._existing_hotkeys[hk]
            )
        self._hotkey_conflict_lbl.set_label(conflict)
        self._hotkey_conflict_lbl.set_visible(bool(conflict))
        self._save_btn.set_sensitive(not conflict)
        return not conflict

    def _submit(self, *_args) -> None:
        if not self._validate_hotkey():
            return
        name = self.name_row.get_text().strip() or self._macro.name
        updated = replace(
            self._macro,
            name=name,
            repeat_count=int(self.repeat_row.get_value()),
            speed=round(float(self.speed_row.get_value()), 2),
            interval_ms=int(self.interval_row.get_value()),
            max_duration_sec=int(self.duration_row.get_value()),
            auto_start=bool(self.auto_start_row.get_active()),
            infinite_loop=bool(self.loop_row.get_active()),
            hotkey=self._captured_hotkey,
        )
        self._on_save(updated)
        self.close()


class MacroLibraryDialog(Adw.Dialog):
    """Lists, records, imports, exports, duplicates, merges, edits, and plays saved macros."""

    def __init__(
        self,
        parent: Gtk.Window,
        store: MacroStore,
        *,
        on_play: Callable[[MacroEntry], None] | None = None,
        on_record_toggle: Callable[[], None] | None = None,
        on_changed: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(
            title=_("Macro Library"),
            content_width=560,
            content_height=480,
        )
        self._parent = parent
        self.store = store
        self._on_play = on_play
        self._on_record_toggle = on_record_toggle
        self._on_changed = on_changed
        self._rows: list[Gtk.Widget] = []
        self._macros: list[MacroEntry] = []

        self._toast_overlay = Adw.ToastOverlay()
        tv = Adw.ToolbarView()

        hb = Adw.HeaderBar()
        if on_record_toggle is not None:
            rec_btn = Gtk.Button(
                icon_name="media-record-symbolic",
                tooltip_text=_("Record New Macro"),
            )
            set_accessible_label(rec_btn, _("Record New Macro"))
            rec_btn.connect("clicked", self._on_record_clicked)
            hb.pack_start(rec_btn)

        import_btn = Gtk.Button(
            icon_name="document-open-symbolic",
            tooltip_text=_("Import Macro JSON…"),
        )
        set_accessible_label(import_btn, _("Import Macro JSON"))
        import_btn.connect("clicked", self._on_import_clicked)
        hb.pack_start(import_btn)

        self._merge_btn = Gtk.Button(
            icon_name="view-list-symbolic",
            tooltip_text=_("Merge Macros…"),
            sensitive=False,
        )
        set_accessible_label(self._merge_btn, _("Merge Macros"))
        self._merge_btn.connect("clicked", self._on_merge_clicked)
        hb.pack_end(self._merge_btn)
        tv.add_top_bar(hb)

        self._recovery_banner = Adw.Banner(revealed=False)
        self._recovery_banner.set_button_label(_("Dismiss"))
        self._recovery_banner.connect(
            "button-clicked", lambda *_: self._recovery_banner.set_revealed(False)
        )
        tv.add_top_bar(self._recovery_banner)

        page = Adw.PreferencesPage()
        self._group = Adw.PreferencesGroup(
            title=_("Saved Macros"),
            description=_("Recorded input sequences saved for this Android Instance."),
        )
        page.add(self._group)

        tv.set_content(page)
        self._toast_overlay.set_child(tv)
        self.set_child(self._toast_overlay)
        self.refresh()

    def _notify_changed(self) -> None:
        if callable(self._on_changed):
            self._on_changed()

    def _on_record_clicked(self, _btn: Gtk.Button) -> None:
        if callable(self._on_record_toggle):
            self.close()
            self._on_record_toggle()

    def refresh(self) -> None:
        for row in self._rows:
            self._group.remove(row)
        self._rows.clear()

        macros = self.store.list_macros()
        self._macros = macros
        if self.store.last_recovery_warning:
            self._recovery_banner.set_title(self.store.last_recovery_warning)
            self._recovery_banner.set_revealed(True)

        recorded_count = sum(1 for m in macros if isinstance(m.recording, dict))
        self._merge_btn.set_sensitive(recorded_count >= 2)

        if not macros:
            empty = Adw.ActionRow(
                title=_("No saved macros yet"),
                subtitle=_(
                    "Click the Record button above or Import a JSON macro file to get started."
                ),
            )
            empty.set_sensitive(False)
            self._group.add(empty)
            self._rows.append(empty)
            return

        for macro in macros:
            loop_label = _("∞ loop") if macro.infinite_loop else f"{macro.repeat_count}x"
            speed_str = f"{macro.speed:.2f}".rstrip("0").rstrip(".")
            interval_part = f" · {macro.interval_ms}ms" if macro.interval_ms > 0 else ""
            dur_part = f" · max {macro.max_duration_sec}s" if macro.max_duration_sec > 0 else ""
            boot_part = _(" · auto-start") if macro.auto_start else ""
            hotkey_part = f" · [{macro.hotkey}]" if macro.hotkey else ""
            row = Adw.ActionRow(
                title=GLib.markup_escape_text(macro.name),
                subtitle=_("{n} events · {loop} · {s}x{interval}{dur}{boot}{hotkey}").format(
                    n=macro.step_count,
                    loop=loop_label,
                    s=speed_str,
                    interval=interval_part,
                    dur=dur_part,
                    boot=boot_part,
                    hotkey=hotkey_part,
                ),
            )
            if self._on_play is not None:
                play_btn = Gtk.Button(
                    icon_name="media-playback-start-symbolic",
                    tooltip_text=_("Play Macro"),
                    valign=Gtk.Align.CENTER,
                )
                set_accessible_label(play_btn, _("Play Macro"))
                play_btn.add_css_class("flat")
                play_btn.connect("clicked", lambda _b, m=macro: self._play(m))
                row.add_suffix(play_btn)

            edit_btn = Gtk.Button(
                icon_name="document-edit-symbolic",
                tooltip_text=_("Edit Macro Settings"),
                valign=Gtk.Align.CENTER,
            )
            set_accessible_label(edit_btn, _("Edit Macro Settings"))
            edit_btn.add_css_class("flat")
            edit_btn.connect("clicked", lambda _b, m=macro: self._edit_macro(m))
            row.add_suffix(edit_btn)

            dup_btn = Gtk.Button(
                icon_name="edit-copy-symbolic",
                tooltip_text=_("Duplicate Macro"),
                valign=Gtk.Align.CENTER,
            )
            set_accessible_label(dup_btn, _("Duplicate Macro"))
            dup_btn.add_css_class("flat")
            dup_btn.connect("clicked", lambda _b, m=macro: self._duplicate_macro(m))
            row.add_suffix(dup_btn)

            export_btn = Gtk.Button(
                icon_name="document-save-symbolic",
                tooltip_text=_("Export Macro JSON…"),
                valign=Gtk.Align.CENTER,
            )
            set_accessible_label(export_btn, _("Export Macro JSON"))
            export_btn.add_css_class("flat")
            export_btn.connect("clicked", lambda _b, m=macro: self._export_macro(m))
            row.add_suffix(export_btn)

            del_btn = Gtk.Button(
                icon_name="user-trash-symbolic",
                tooltip_text=_("Delete Macro"),
                valign=Gtk.Align.CENTER,
            )
            set_accessible_label(del_btn, _("Delete Macro"))
            del_btn.add_css_class("flat")
            del_btn.connect(
                "clicked", lambda _b, mid=macro.id, nm=macro.name: self._confirm_delete(mid, nm)
            )
            row.add_suffix(del_btn)
            self._group.add(row)
            self._rows.append(row)

    def _duplicate_macro(self, macro: MacroEntry) -> None:
        new_id = f"macro-{int(time.time() * 1000)}"
        copy_entry = replace(
            macro,
            id=new_id,
            name=_("{name} (Copy)").format(name=macro.name),
            hotkey="",
            auto_start=False,
        )
        self.store.save_macro(copy_entry)
        self.refresh()
        self._notify_changed()
        present_toast(
            self._toast_overlay,
            _("Duplicated macro '{name}'").format(name=macro.name),
        )

    def _on_import_clicked(self, _btn: Gtk.Button) -> None:
        dialog = Gtk.FileDialog(title=_("Import Macro JSON"))
        flt = Gtk.FileFilter()
        flt.add_pattern("*.json")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(flt)
        dialog.set_filters(filters)

        def _done(dlg: Gtk.FileDialog, res) -> None:
            try:
                gfile = dlg.open_finish(res)
            except GLib.Error:
                return
            if gfile is None or not gfile.get_path():
                return
            path = Path(gfile.get_path())
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if (
                    isinstance(raw, dict)
                    and raw.get("version") == 1
                    and isinstance(raw.get("events"), list)
                ):
                    entry = MacroEntry(
                        id=f"macro-{int(time.time() * 1000)}",
                        name=path.stem,
                        recording=raw,
                    )
                elif isinstance(raw, dict) and "id" in raw:
                    entry = MacroEntry.from_dict(
                        {**raw, "id": f"macro-{int(time.time() * 1000)}", "hotkey": ""}
                    )
                else:
                    raise ValueError(_("Unrecognized macro JSON format"))
                self.store.save_macro(entry)
                self.refresh()
                self._notify_changed()
                present_toast(
                    self._toast_overlay,
                    _("Imported macro '{name}'").format(name=entry.name),
                )
            except Exception as exc:
                present_toast(
                    self._toast_overlay,
                    _("Import failed: {err}").format(err=exc),
                    assertive=True,
                )

        dialog.open(self._parent, None, _done)

    def _export_macro(self, macro: MacroEntry) -> None:
        dialog = Gtk.FileDialog(
            title=_("Export Macro JSON"),
            initial_name=f"{macro.id}.json",
        )

        def _done(dlg: Gtk.FileDialog, res) -> None:
            try:
                gfile = dlg.save_finish(res)
            except GLib.Error:
                return
            if gfile is None or not gfile.get_path():
                return
            try:
                payload = macro.to_dict()
                Path(gfile.get_path()).write_text(
                    json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
                present_toast(
                    self._toast_overlay,
                    _("Exported '{name}'").format(name=macro.name),
                )
            except OSError as exc:
                present_toast(
                    self._toast_overlay,
                    _("Export failed: {err}").format(err=exc),
                    assertive=True,
                )

        dialog.save(self._parent, None, _done)

    def _on_merge_clicked(self, _btn: Gtk.Button) -> None:
        recorded = [m for m in self._macros if isinstance(m.recording, dict)]
        if len(recorded) < 2:
            return
        dlg = Adw.Dialog(title=_("Merge Macros"), content_width=400, content_height=380)
        merge_toasts = Adw.ToastOverlay()
        tv = Adw.ToolbarView()
        hb = Adw.HeaderBar()
        tv.add_top_bar(hb)
        page = Adw.PreferencesPage()
        group = Adw.PreferencesGroup(
            title=_("Select Macros to Flat-Merge"),
            description=_(
                "Selected recorded macros will be chained sequentially into a new macro."
            ),
        )
        name_row = Adw.EntryRow(title=_("Merged Macro Name"))
        name_row.set_text(_("Merged Macro"))
        group.add(name_row)

        merge_btn = Gtk.Button(label=_("Merge"), sensitive=False)
        merge_btn.add_css_class("suggested-action")

        checks: list[tuple[Gtk.CheckButton, MacroEntry]] = []

        def _sync_merge_btn(*_args) -> None:
            selected_count = sum(1 for chk, _entry in checks if chk.get_active())
            merge_btn.set_sensitive(selected_count >= 2)

        for entry in recorded:
            chk = Gtk.CheckButton(label=f"{entry.name} ({entry.step_count} events)")
            chk.connect("toggled", _sync_merge_btn)
            checks.append((chk, entry))
            group.add(chk)
        page.add(group)

        btn_box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=8,
            halign=Gtk.Align.END,
            margin_top=8,
            margin_bottom=12,
            margin_start=16,
            margin_end=16,
        )
        cancel_btn = Gtk.Button(label=_("Cancel"))
        cancel_btn.connect("clicked", lambda *_: dlg.close())

        def _do_merge(*_args) -> None:
            selected = [entry for chk, entry in checks if chk.get_active()]
            if len(selected) < 2:
                return
            merged_name = name_row.get_text().strip() or _("Merged Macro")
            try:
                merged = merge_macro_recordings(
                    selected,
                    macro_id=f"macro-{int(time.time() * 1000)}",
                    name=merged_name,
                )
                self.store.save_macro(merged)
                self.refresh()
                self._notify_changed()
                present_toast(
                    self._toast_overlay,
                    _("Created merged macro '{name}'").format(name=merged.name),
                )
                dlg.close()
            except ValueError as exc:
                present_toast(merge_toasts, str(exc), assertive=True)

        merge_btn.connect("clicked", _do_merge)
        btn_box.append(cancel_btn)
        btn_box.append(merge_btn)
        tv.set_content(page)
        tv.add_bottom_bar(btn_box)
        merge_toasts.set_child(tv)
        dlg.set_child(merge_toasts)
        dlg.present(self)

    def _edit_macro(self, macro: MacroEntry) -> None:
        def _save(updated: MacroEntry) -> None:
            self.store.save_macro(updated)
            self.refresh()
            self._notify_changed()
            present_toast(
                self._toast_overlay,
                _("Updated macro '{name}'").format(name=updated.name),
            )

        dlg = MacroSettingsDialog(macro, on_save=_save, existing_macros=self._macros)
        dlg.present(self)

    def _play(self, macro: MacroEntry) -> None:
        if self._on_play is not None:
            self._on_play(macro)
            self.close()

    def _confirm_delete(self, macro_id: str, name: str) -> None:
        dlg = Adw.AlertDialog(
            heading=_("Delete Macro '{name}'?").format(name=name),
            body=_("This macro will be permanently removed from this Android Instance."),
        )
        dlg.add_response("cancel", _("Cancel"))
        dlg.add_response("delete", _("Delete"))
        dlg.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dlg.set_default_response("cancel")
        dlg.set_close_response("cancel")

        def on_resp(_d: Adw.AlertDialog, resp: str) -> None:
            if resp == "delete":
                self.store.delete_macro(macro_id)
                self.refresh()
                self._notify_changed()
                present_toast(
                    self._toast_overlay,
                    _("Deleted macro '{name}'").format(name=name),
                )

        dlg.connect("response", on_resp)
        dlg.present(self)

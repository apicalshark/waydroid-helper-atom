"""Pure-Libadwaita Macro Library dialog for managing saved per-instance macros."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from gettext import gettext as _

from gi.repository import Adw, GLib, Gtk

from waydroid_aio.core.macro_store import MacroEntry, MacroStore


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
        save_btn.connect("clicked", self._submit)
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
    """Pure-Libadwaita editor for macro playback settings and hotkey."""

    def __init__(
        self,
        macro: MacroEntry,
        *,
        on_save: Callable[[MacroEntry], None],
    ) -> None:
        super().__init__(
            title=_("Edit Macro Settings"),
            content_width=440,
            content_height=460,
        )
        self._macro = macro
        self._on_save = on_save

        tv = Adw.ToolbarView()
        hb = Adw.HeaderBar()
        save_btn = Gtk.Button(label=_("Save"))
        save_btn.add_css_class("suggested-action")
        save_btn.connect("clicked", self._submit)
        hb.pack_end(save_btn)
        tv.add_top_bar(hb)

        page = Adw.PreferencesPage()
        general = Adw.PreferencesGroup(title=_("General"))
        self.name_row = Adw.EntryRow(title=_("Name"))
        self.name_row.set_text(macro.name)
        self.name_row.connect("entry-activated", self._submit)
        general.add(self.name_row)

        self.hotkey_row = Adw.EntryRow(title=_("Window Hotkey (e.g. F6)"))
        self.hotkey_row.set_text(macro.hotkey or "")
        general.add(self.hotkey_row)
        page.add(general)

        playback = Adw.PreferencesGroup(title=_("Playback"))
        self.loop_row = Adw.SwitchRow(
            title=_("Infinite Loop"),
            subtitle=_("Repeat until manually stopped"),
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
        page.add(playback)

        tv.set_content(page)
        self.set_child(tv)

    def _submit(self, *_args) -> None:
        name = self.name_row.get_text().strip() or self._macro.name
        updated = replace(
            self._macro,
            name=name,
            repeat_count=int(self.repeat_row.get_value()),
            speed=round(float(self.speed_row.get_value()), 2),
            interval_ms=int(self.interval_row.get_value()),
            infinite_loop=bool(self.loop_row.get_active()),
            hotkey=self.hotkey_row.get_text().strip(),
        )
        self._on_save(updated)
        self.close()


class MacroLibraryDialog(Adw.Dialog):
    """Lists, plays, edits, and deletes saved macros stored in `MacroStore`."""

    def __init__(
        self,
        parent: Gtk.Window,
        store: MacroStore,
        *,
        on_play: Callable[[MacroEntry], None] | None = None,
    ) -> None:
        super().__init__(
            title=_("Macro Library"),
            content_width=520,
            content_height=420,
        )
        self._parent = parent
        self.store = store
        self._on_play = on_play
        self._rows: list[Gtk.Widget] = []

        self._toast_overlay = Adw.ToastOverlay()
        tv = Adw.ToolbarView()
        tv.add_top_bar(Adw.HeaderBar())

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

    def refresh(self) -> None:
        for row in self._rows:
            self._group.remove(row)
        self._rows.clear()

        macros = self.store.list_macros()
        if not macros:
            empty = Adw.ActionRow(
                title=_("No saved macros yet"),
                subtitle=_(
                    "Open the Emulator Menu → Macros → Record Input, then choose Save Recording to Library."
                ),
            )
            empty.set_sensitive(False)
            self._group.add(empty)
            self._rows.append(empty)
            return

        for macro in macros:
            loop_label = _("∞ loop") if macro.infinite_loop else f"{macro.repeat_count}x"
            interval_part = f" · {macro.interval_ms}ms" if macro.interval_ms > 0 else ""
            hotkey_part = f" · [{macro.hotkey}]" if macro.hotkey else ""
            row = Adw.ActionRow(
                title=GLib.markup_escape_text(macro.name),
                subtitle=_("{n} events · {loop} · {s:.1f}x speed{interval}{hotkey}").format(
                    n=macro.step_count,
                    loop=loop_label,
                    s=macro.speed,
                    interval=interval_part,
                    hotkey=hotkey_part,
                ),
            )
            if self._on_play is not None:
                play_btn = Gtk.Button(
                    icon_name="media-playback-start-symbolic",
                    tooltip_text=_("Play Macro"),
                    valign=Gtk.Align.CENTER,
                )
                play_btn.add_css_class("flat")
                play_btn.connect("clicked", lambda _b, m=macro: self._play(m))
                row.add_suffix(play_btn)

            edit_btn = Gtk.Button(
                icon_name="document-edit-symbolic",
                tooltip_text=_("Edit Macro Settings"),
                valign=Gtk.Align.CENTER,
            )
            edit_btn.add_css_class("flat")
            edit_btn.connect("clicked", lambda _b, m=macro: self._edit_macro(m))
            row.add_suffix(edit_btn)

            del_btn = Gtk.Button(
                icon_name="user-trash-symbolic",
                tooltip_text=_("Delete Macro"),
                valign=Gtk.Align.CENTER,
            )
            del_btn.add_css_class("flat")
            del_btn.connect(
                "clicked", lambda _b, mid=macro.id, nm=macro.name: self._confirm_delete(mid, nm)
            )
            row.add_suffix(del_btn)
            self._group.add(row)
            self._rows.append(row)

    def _edit_macro(self, macro: MacroEntry) -> None:
        def _save(updated: MacroEntry) -> None:
            self.store.save_macro(updated)
            self.refresh()
            self._toast_overlay.add_toast(
                Adw.Toast.new(_("Updated macro '{name}'").format(name=updated.name))
            )

        dlg = MacroSettingsDialog(macro, on_save=_save)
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
                self._toast_overlay.add_toast(
                    Adw.Toast.new(_("Deleted macro '{name}'").format(name=name))
                )

        dlg.connect("response", on_resp)
        dlg.present(self)

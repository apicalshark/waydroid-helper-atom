"""Pure-Libadwaita Macro Library dialog for managing saved per-instance macros."""

from __future__ import annotations

from collections.abc import Callable
from gettext import gettext as _

from gi.repository import Adw, GLib, Gtk

from waydroid_aio.core.macro_store import MacroEntry, MacroStore


class MacroLibraryDialog(Adw.Dialog):
    """Lists, plays, and deletes saved macros stored in `MacroStore`."""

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
                    "Use Tools → Record Input in the Emulator Window, then Save Recording to Library."
                ),
            )
            empty.set_sensitive(False)
            self._group.add(empty)
            self._rows.append(empty)
            return

        for macro in macros:
            loop_label = _("∞ loop") if macro.infinite_loop else f"{macro.repeat_count}x"
            interval_part = f" · {macro.interval_ms}ms" if macro.interval_ms > 0 else ""
            row = Adw.ActionRow(
                title=GLib.markup_escape_text(macro.name),
                subtitle=_("{n} events · {loop} · {s:.1f}x speed{interval}").format(
                    n=macro.step_count,
                    loop=loop_label,
                    s=macro.speed,
                    interval=interval_part,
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

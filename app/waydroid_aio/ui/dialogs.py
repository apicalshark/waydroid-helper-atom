"""Shared Pure-Libadwaita dialog helpers (destructive confirmations, structured errors, Pango safety)."""

from __future__ import annotations

from collections.abc import Callable
from gettext import gettext as _

from gi.repository import Adw, GLib, Gtk


def escape_markup(text: str) -> str:
    """Escape dynamic text for safe use in Pango-markup-enabled Libadwaita rows/labels."""
    return GLib.markup_escape_text(str(text))


def confirm_destructive(
    parent: Gtk.Widget,
    *,
    heading: str,
    body: str,
    confirm_label: str,
    on_confirm: Callable[[], None],
    cancel_label: str | None = None,
) -> Adw.AlertDialog:
    """Present a native Adw.AlertDialog with DESTRUCTIVE appearance for irreversible actions."""
    dialog = Adw.AlertDialog(heading=heading, body=body)
    dialog.add_response("cancel", cancel_label or _("Cancel"))
    dialog.add_response("confirm", confirm_label)
    dialog.set_response_appearance("confirm", Adw.ResponseAppearance.DESTRUCTIVE)
    dialog.set_default_response("cancel")
    dialog.set_close_response("cancel")

    def _on_response(_dlg: Adw.AlertDialog, response: str) -> None:
        if response == "confirm":
            on_confirm()

    dialog.connect("response", _on_response)
    dialog.present(parent)
    return dialog


def show_error_dialog(
    parent: Gtk.Widget,
    *,
    heading: str,
    body: str,
    detail: str = "",
) -> Adw.AlertDialog:
    """Present a native Adw.AlertDialog with optional expandable technical details."""
    dialog = Adw.AlertDialog(heading=heading, body=body)
    if detail:
        expander = Gtk.Expander(label=_("Technical Details"))
        lbl = Gtk.Label(
            label=detail,
            wrap=True,
            selectable=True,
            xalign=0,
            max_width_chars=60,
            margin_top=6,
        )
        lbl.add_css_class("monospace")
        lbl.add_css_class("caption")
        expander.set_child(lbl)
        dialog.set_extra_child(expander)
    dialog.add_response("close", _("Close"))
    dialog.set_default_response("close")
    dialog.set_close_response("close")
    dialog.present(parent)
    return dialog

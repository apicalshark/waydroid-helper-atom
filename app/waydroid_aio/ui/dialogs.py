"""Shared Pure-Libadwaita dialog, plain-text markup, prompt, and async lifecycle helpers."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from gettext import gettext as _
from typing import Any

from gi.repository import Adw, GLib, Gtk

from waydroid_aio.ui import a11y


def escape_markup(text: str) -> str:
    """Escape dynamic text for safe use in Pango-markup-enabled Libadwaita rows/labels."""
    return GLib.markup_escape_text(str(text))


def show_plain_toast(
    overlay: Adw.ToastOverlay,
    message: str,
    *,
    timeout: int = 5,
    button_label: str | None = None,
    on_button: Callable[[], None] | None = None,
    previous_toast: Adw.Toast | None = None,
) -> Adw.Toast:
    """Display a plain-text-by-default Adw.Toast with unified dismissal of any previous toast."""
    if previous_toast is not None:
        try:
            previous_toast.dismiss()
        except Exception:
            pass
    toast = Adw.Toast.new(escape_markup(message))
    toast.set_timeout(timeout)
    if button_label:
        toast.set_button_label(button_label)
        if callable(on_button):
            toast.connect("button-clicked", lambda *_args: on_button())
    overlay.add_toast(toast)
    return toast


def present_toast(
    overlay: Adw.ToastOverlay,
    message: str,
    *,
    timeout: int = 5,
    button_label: str | None = None,
    on_button: Callable[[], None] | None = None,
    previous_toast: Adw.Toast | None = None,
    assertive: bool = False,
) -> Adw.Toast:
    """Present a plain-text Adw.Toast and announce it to assistive technologies."""
    toast = show_plain_toast(
        overlay,
        message,
        timeout=timeout,
        button_label=button_label,
        on_button=on_button,
        previous_toast=previous_toast,
    )
    a11y.announce(overlay, str(message), assertive=assertive)
    return toast


def set_banner_title(banner: Adw.Banner, text: str) -> None:
    """Set an Adw.Banner title safely as plain text."""
    banner.set_title(str(text))


def create_action_row(
    title: str,
    subtitle: str = "",
    *,
    use_markup: bool = False,
) -> Adw.ActionRow:
    """Create an Adw.ActionRow with plain-text-by-default markup safety."""
    return Adw.ActionRow(
        title=title if use_markup else str(title),
        subtitle=subtitle if use_markup else str(subtitle),
        use_markup=use_markup,
    )


def prompt_text(
    parent: Gtk.Widget,
    *,
    heading: str,
    body: str = "",
    initial: str = "",
    placeholder: str = "",
    confirm_label: str | None = None,
    cancel_label: str | None = None,
    on_confirm: Callable[[str], None],
) -> Adw.AlertDialog:
    """Present a keyboard-friendly plain-text prompt dialog (Enter submits, Escape cancels)."""
    dialog = Adw.AlertDialog(heading=heading, body=body)
    entry = Gtk.Entry(text=initial, placeholder_text=placeholder)
    entry.set_activates_default(True)
    dialog.set_extra_child(entry)
    dialog.add_response("cancel", cancel_label or _("Cancel"))
    dialog.add_response("confirm", confirm_label or _("Save"))
    dialog.set_response_appearance("confirm", Adw.ResponseAppearance.SUGGESTED)
    dialog.set_default_response("confirm")
    dialog.set_close_response("cancel")

    def _on_response(_dlg: Adw.AlertDialog, response: str) -> None:
        if response == "confirm":
            on_confirm(entry.get_text())

    dialog.connect("response", _on_response)
    dialog.present(parent)
    entry.grab_focus()
    return dialog


class DialogTaskTracker:
    """Reusable per-dialog async task and GLib timer lifecycle tracker."""

    def __init__(self) -> None:
        self._tasks: set[asyncio.Task[Any]] = set()
        self._timers: set[int] = set()

    def track(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        """Schedule a coroutine and automatically untrack it upon completion."""
        task: asyncio.Task[Any] = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def add_timeout(self, interval_ms: int, callback: Callable[[], bool]) -> int:
        """Register a GLib timeout source tracked for automatic cleanup."""
        source_id = int(GLib.timeout_add(interval_ms, callback))
        self._timers.add(source_id)
        return source_id

    def remove_timer(self, source_id: int) -> None:
        if source_id in self._timers:
            self._timers.discard(source_id)
            GLib.source_remove(source_id)

    def cancel_all(self) -> None:
        """Cancel all tracked asyncio tasks and remove all tracked GLib timers."""
        for source_id in list(self._timers):
            self._timers.discard(source_id)
            try:
                GLib.source_remove(source_id)
            except Exception:
                pass
        for task in list(self._tasks):
            self._tasks.discard(task)
            if not task.done():
                task.cancel()

    def attach(self, widget: Gtk.Widget) -> None:
        """Automatically clean up all tasks and timers when `widget` closes or destroys."""
        signal_name = "closed" if isinstance(widget, Adw.Dialog) else "destroy"
        widget.connect(signal_name, lambda *_args: self.cancel_all())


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

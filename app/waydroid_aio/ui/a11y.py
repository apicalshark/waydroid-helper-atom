"""Shared GTK4 / Libadwaita accessibility helpers."""

from __future__ import annotations

import gi

gi.require_version("Gtk", "4.0")

from gi.repository import Gtk


def set_accessible_label(widget: Gtk.Widget, label: str) -> None:
    """Set `Gtk.AccessibleProperty.LABEL` on `widget`."""
    if not label:
        return
    try:
        widget.update_property([Gtk.AccessibleProperty.LABEL], [label])
    except Exception:
        pass


def set_accessible_description(widget: Gtk.Widget, description: str) -> None:
    """Set `Gtk.AccessibleProperty.DESCRIPTION` on `widget`."""
    if not description:
        return
    try:
        widget.update_property([Gtk.AccessibleProperty.DESCRIPTION], [description])
    except Exception:
        pass


def set_labelled_by(widget: Gtk.Widget, label_widget: Gtk.Widget) -> None:
    """Relate `widget` to its visible `label_widget` via `Gtk.AccessibleRelation.LABELLED_BY`."""
    try:
        widget.update_relation([Gtk.AccessibleRelation.LABELLED_BY], [label_widget])
    except Exception:
        pass


def announce(widget: Gtk.Widget, message: str, *, assertive: bool = False) -> None:
    """Announce a status change to assistive technologies when GTK 4.14+ `announce()` exists."""
    if not message or not hasattr(widget, "announce"):
        return
    try:
        priority_enum = getattr(Gtk, "AccessibleAnnouncementPriority", None)
        if priority_enum is None:
            return
        priority = priority_enum.HIGH if assertive else priority_enum.MEDIUM
        widget.announce(message, priority)
    except Exception:
        pass

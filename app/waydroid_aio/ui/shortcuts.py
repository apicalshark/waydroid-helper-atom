"""Shared GTK action accelerator registry and Keyboard Shortcuts dialog."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from gettext import gettext as _

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gtk


@dataclass(frozen=True)
class ShortcutSpec:
    """Single keyboard shortcut bound to a GTK action (or window key controller)."""

    section: str
    title: str
    accels: tuple[str, ...]
    action: str | None = None


MANAGER_SHORTCUTS: tuple[ShortcutSpec, ...] = (
    ShortcutSpec("manager", _("New Android Instance"), ("<Control>n",), "manager.new-instance"),
    ShortcutSpec("manager", _("Search Instances / Extensions"), ("<Control>f",), "manager.search"),
    ShortcutSpec("manager", _("Refresh Status"), ("F5", "<Control>r"), "manager.refresh"),
    ShortcutSpec("manager", _("Open Diagnostics"), ("<Control><Shift>d",), "manager.diagnostics"),
    ShortcutSpec("manager", _("Keyboard Shortcuts"), ("<Control>question",), "manager.shortcuts"),
)

EMULATOR_SHORTCUTS: tuple[ShortcutSpec, ...] = (
    ShortcutSpec("emulator", _("Key Mapping"), ("F1",), None),
    ShortcutSpec("emulator", _("Toggle Performance HUD"), ("F3",), "emulator.perf-hud"),
    ShortcutSpec(
        "emulator",
        _("Cycle Input Profile"),
        ("<Control>bracketleft", "<Control>bracketright"),
        None,
    ),
    ShortcutSpec("emulator", _("Screenshot"), ("F9",), "emulator.screenshot"),
    ShortcutSpec("emulator", _("Start / Stop Screen Recording"), ("<Shift>F9",), "emulator.record"),
    ShortcutSpec("emulator", _("Rotate Display"), ("<Control>r",), "emulator.rotate"),
    ShortcutSpec("emulator", _("Toggle Fullscreen"), ("F11",), "emulator.fullscreen"),
    ShortcutSpec("emulator", _("Toggle Control Hints"), ("F12",), None),
    ShortcutSpec("emulator", _("Toggle Mini Mode"), ("<Alt>g",), "emulator.mini"),
    ShortcutSpec("emulator", _("Volume"), ("<Control>0",), "emulator.volume"),
    ShortcutSpec("emulator", _("Pause / Resume Sync Group"), ("<Control><Shift>s",), None),
    ShortcutSpec("emulator", _("Boss Key (Hide / Restore)"), ("<Control><Alt>h",), None),
    ShortcutSpec("emulator", _("Switch App Tab"), ("<Control>Tab", "<Control><Shift>Tab"), None),
    ShortcutSpec("emulator", _("Keyboard Shortcuts"), ("<Control>question",), "emulator.shortcuts"),
)


def register_window_accelerators(
    app: Adw.Application | None, specs: tuple[ShortcutSpec, ...]
) -> None:
    """Register all action-backed accelerators from `specs` on `app`."""
    if app is None:
        return
    for spec in specs:
        if spec.action and spec.accels:
            app.set_accels_for_action(spec.action, list(spec.accels))


def present_shortcuts_dialog(
    parent: Gtk.Window,
    *,
    on_fallback_toast: Callable[[str], None] | None = None,
) -> bool:
    """Present the unified Libadwaita Keyboard Shortcuts dialog; returns True if shown."""
    if not hasattr(Adw, "ShortcutsDialog"):
        if callable(on_fallback_toast):
            on_fallback_toast(_("Keyboard Shortcuts dialog requires Libadwaita 1.8+."))
        return False
    dialog = Adw.ShortcutsDialog()
    sections = (
        (_("Instance Manager"), MANAGER_SHORTCUTS),
        (_("Emulator Window"), EMULATOR_SHORTCUTS),
    )
    for title, specs in sections:
        sec = Adw.ShortcutsSection(title=title)
        for spec in specs:
            sec.add(Adw.ShortcutsItem(title=spec.title, accelerator=" ".join(spec.accels)))
        dialog.add(sec)
    dialog.present(parent)
    return True

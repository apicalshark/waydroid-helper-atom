"""Shared GTK action accelerator registry and Keyboard Shortcuts dialog."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from gettext import gettext as _

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gdk, Gtk


@dataclass(frozen=True)
class ShortcutSpec:
    """Single keyboard shortcut bound to a GTK action (or window key controller)."""

    section: str
    title: str
    accels: tuple[str, ...]
    action: str | None = None
    allow_in_edit_mode: bool = False
    allow_in_ime: bool = True


MANAGER_SHORTCUTS: tuple[ShortcutSpec, ...] = (
    ShortcutSpec("manager", _("New Android Instance"), ("<Control>n",), "manager.new-instance"),
    ShortcutSpec("manager", _("Search Instances / Extensions"), ("<Control>f",), "manager.search"),
    ShortcutSpec("manager", _("Refresh Status"), ("F5", "<Control>r"), "manager.refresh"),
    ShortcutSpec("manager", _("Open Diagnostics"), ("<Control><Shift>d",), "manager.diagnostics"),
    ShortcutSpec(
        "manager",
        _("Boss Key (Hide / Restore Windows)"),
        ("<Control><Alt>h",),
        "manager.boss-key",
    ),
    ShortcutSpec("manager", _("Keyboard Shortcuts"), ("<Control>question",), "manager.shortcuts"),
)

EMULATOR_SHORTCUTS: tuple[ShortcutSpec, ...] = (
    ShortcutSpec("emulator", _("Key Mapping"), ("F1",), None),
    ShortcutSpec(
        "emulator",
        _("Toggle Input Profile Edit Mode"),
        ("<Shift>F1",),
        None,
        allow_in_edit_mode=True,
    ),
    ShortcutSpec("emulator", _("Toggle Performance HUD"), ("F3",), "emulator.perf-hud"),
    ShortcutSpec(
        "emulator",
        _("Cycle Input Profile"),
        ("<Control>bracketleft", "<Control>bracketright"),
        None,
        allow_in_ime=False,
    ),
    ShortcutSpec("emulator", _("Screenshot"), ("F9",), "emulator.screenshot"),
    ShortcutSpec("emulator", _("Start / Stop Screen Recording"), ("<Shift>F9",), "emulator.record"),
    ShortcutSpec("emulator", _("Rotate Display"), ("<Control>r",), "emulator.rotate"),
    ShortcutSpec("emulator", _("Toggle Fullscreen"), ("F11",), "emulator.fullscreen"),
    ShortcutSpec("emulator", _("Toggle Control Hints"), ("F12",), None),
    ShortcutSpec("emulator", _("Toggle Mini Mode"), ("<Alt>g",), "emulator.mini"),
    ShortcutSpec("emulator", _("Volume"), ("<Control>0",), "emulator.volume"),
    ShortcutSpec("emulator", _("Pause / Resume Sync Group"), ("<Control><Shift>s",), None),
    ShortcutSpec(
        "emulator",
        _("Boss Key (Minimize; Restore via Instance Manager)"),
        ("<Control><Alt>h",),
        None,
    ),
    ShortcutSpec("emulator", _("Switch App Tab"), ("<Control>Tab", "<Control><Shift>Tab"), None),
    ShortcutSpec("emulator", _("Keyboard Shortcuts"), ("<Control>question",), "emulator.shortcuts"),
)


def _accel_matches(accel: str, keyval: int, mods: Gdk.ModifierType) -> bool:
    ok, acc_key, acc_mods = Gtk.accelerator_parse(accel)
    if not ok or acc_key == 0:
        return False
    norm_key = Gdk.keyval_to_lower(keyval)
    norm_acc = Gdk.keyval_to_lower(acc_key)
    if norm_key != norm_acc:
        # Handle Shift+Tab producing ISO_Left_Tab and Ctrl+? with/without Shift mask
        if not (
            acc_key == Gdk.KEY_Tab
            and keyval == Gdk.KEY_ISO_Left_Tab
            and bool(acc_mods & Gdk.ModifierType.SHIFT_MASK)
        ):
            return False
    # For shifted punctuation like '?', GDK includes SHIFT_MASK even if accel omits <Shift>
    if acc_key == Gdk.KEY_question:
        eff_mods = mods & ~Gdk.ModifierType.SHIFT_MASK
        eff_acc = acc_mods & ~Gdk.ModifierType.SHIFT_MASK
        return eff_mods == eff_acc
    return mods == acc_mods


def match_emulator_shortcut(keyval: int, state: Gdk.ModifierType) -> ShortcutSpec | None:
    """Return the matching `ShortcutSpec` from `EMULATOR_SHORTCUTS` for a key event, if any."""
    mods = state & Gtk.accelerator_get_default_mod_mask()
    for spec in EMULATOR_SHORTCUTS:
        for accel in spec.accels:
            if _accel_matches(accel, keyval, mods):
                return spec
    return None


def reserved_macro_hotkeys() -> frozenset[str]:
    """Derive canonical reserved macro hotkey strings directly from `EMULATOR_SHORTCUTS`."""
    from waydroid_aio.core.macro_store import normalize_hotkey

    mod_map = {
        "<control>": "Ctrl",
        "<ctrl>": "Ctrl",
        "<primary>": "Ctrl",
        "<alt>": "Alt",
        "<shift>": "Shift",
        "<super>": "Super",
    }
    reserved: set[str] = set()
    for spec in EMULATOR_SHORTCUTS:
        for accel in spec.accels:
            raw = accel.strip()
            if not raw:
                continue
            parts: list[str] = []
            while raw.startswith("<"):
                end = raw.find(">")
                if end < 0:
                    break
                token = raw[: end + 1].lower()
                raw = raw[end + 1 :]
                mapped = mod_map.get(token)
                if mapped:
                    parts.append(mapped)
            if raw:
                parts.append(raw)
                norm = normalize_hotkey("+".join(parts))
                if norm:
                    reserved.add(norm)
    return frozenset(reserved)


def is_registered_emulator_accel(keyval: int, state: Gdk.ModifierType) -> bool:
    """Return True if `(keyval, state)` matches a registered Emulator Window shortcut."""
    return match_emulator_shortcut(keyval, state) is not None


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

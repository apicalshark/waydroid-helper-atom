"""Android display settings exposed by the embedded emulator."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from gettext import gettext as _

import gi

gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk

from waydroid_aio.core.adb_client import AdbClient
from waydroid_aio.core.instance_service import PropertyManager
from waydroid_aio.core.log import logger
from waydroid_aio.engine.emulator_preferences import add_spin, add_switch


@dataclass(frozen=True)
class DisplayMode:
    width: int
    height: int
    dpi: int

    def logical_size(self, scale):
        return max(1, round(self.width / scale)), max(1, round(self.height / scale))

    def label(self):
        return f"{self.width} × {self.height}, {self.dpi} DPI"


def load_display_mode(settings, key):
    values = settings.get_value(key).unpack()
    return DisplayMode(*values) if all(value > 0 for value in values) else None


def store_display_mode(settings, key, mode):
    return settings.set_value(key, GLib.Variant("(iii)", (mode.width, mode.height, mode.dpi)))


def startup_display_mode(settings):
    key = "emulator-display-mode"
    if settings.get_user_value(key) is not None:
        saved = load_display_mode(settings, key)
        if saved:
            return saved
    return load_display_mode(settings, "emulator-last-display-mode") or DisplayMode(
        *settings.get_default_value(key).unpack()
    )


PRESETS = (
    (
        _("Tablet"),
        ((3840, 2160, 540), (2560, 1440, 360), (1920, 1080, 280), (1600, 900, 240)),
    ),
    (
        _("Phone"),
        ((2160, 3840, 960), (1440, 2560, 640), (1080, 1920, 480), (900, 1600, 320)),
    ),
    (
        _("Ultrawide"),
        ((3440, 1440, 480), (2560, 1080, 360), (1920, 864, 240), (1680, 720, 240)),
    ),
)


async def device_command(serial: str, *args: str, timeout: float = 30) -> bytes:
    """Run an ADB command against `serial` via `waydroid_aio.core.adb_client.AdbClient`."""
    return await AdbClient(serial=serial).device_command(*args, timeout=timeout)


def _parse_wm_output(raw: bytes) -> DisplayMode:
    sizes = re.findall(rb"(?:Physical|Override) size:\s*(\d+)x(\d+)", raw)
    densities = re.findall(rb"(?:Physical|Override) density:\s*(\d+)", raw)
    if not sizes or not densities:
        raise RuntimeError(_("Android display information is unavailable."))
    return DisplayMode(int(sizes[-1][0]), int(sizes[-1][1]), int(densities[-1]))


async def read_mode(serial: str) -> DisplayMode:
    raw = await device_command(serial, "shell", "wm size; wm density")
    return _parse_wm_output(raw)


NATIVE_SIZE_PROPERTIES = ("persist.waydroid.width", "persist.waydroid.height")


async def read_native_size(properties: PropertyManager):
    return tuple(await asyncio.gather(*(properties.get(name) for name in NATIVE_SIZE_PROPERTIES)))


async def clear_conflicting_native_size(properties: PropertyManager, previous, desired):
    """Remove fixed dimensions that prevent HWC from using the Wayland output."""
    if all(not old or old == str(size) for old, size in zip(previous, desired, strict=False)):
        return False
    to_clear = [
        (name, old) for name, old in zip(NATIVE_SIZE_PROPERTIES, previous, strict=False) if old
    ]
    try:
        if to_clear:
            await asyncio.gather(*(properties.set(name, "") for name, _old in to_clear))
        if any(await read_native_size(properties)):
            raise RuntimeError(_("Could not clear the old Waydroid display size."))
    except BaseException:
        for name, old in reversed(to_clear):
            try:
                await properties.set(name, old)
            except Exception:
                logger.exception("Could not restore Waydroid display property %s", name)
        raise
    return True


async def apply_android_mode(serial: str, mode: DisplayMode):
    """Apply pixel-exact overrides after Android has booted on the new output in one shell call."""
    desired_size = f"{mode.width}x{mode.height}"
    desired_dpi = str(mode.dpi)
    script = (
        f"s_out=$(wm size); "
        f's_phys=$(printf "%s\\n" "$s_out" | awk -F": " \'/^Physical size:/{{print $2; exit}}\'); '
        f's_cur=$(printf "%s\\n" "$s_out" | awk -F": " \'/^(Physical|Override) size:/{{v=$2}} END{{print v}}\'); '
        f'[ -n "$s_cur" ] || exit 11; '
        f'if [ "$s_cur" != "{desired_size}" ]; then '
        f'  if [ "$s_phys" = "{desired_size}" ]; then wm size reset; else wm size {desired_size}; fi; '
        f"fi; "
        f"d_out=$(wm density); "
        f'd_phys=$(printf "%s\\n" "$d_out" | awk -F": " \'/^Physical density:/{{print $2; exit}}\'); '
        f'd_cur=$(printf "%s\\n" "$d_out" | awk -F": " \'/^(Physical|Override) density:/{{v=$2}} END{{print v}}\'); '
        f'[ -n "$d_cur" ] || exit 12; '
        f'if [ "$d_cur" != "{desired_dpi}" ]; then '
        f'  if [ "$d_phys" = "{desired_dpi}" ]; then wm density reset; else wm density {desired_dpi}; fi; '
        f"fi; "
        f"wm size; wm density"
    )
    raw = await device_command(serial, "shell", script)
    actual = _parse_wm_output(raw)
    if actual != mode:
        raise RuntimeError(_("Android did not accept the selected display mode."))


class DisplaySettingsPage(Adw.Bin):
    """Native Libadwaita display settings page for the embedded emulator."""

    def __init__(self, preferences, restart, *, on_mode_saved=None):
        super().__init__()
        self.preferences = preferences
        self.restart = restart
        self._on_mode_saved = on_mode_saved
        self.saved_mode = startup_display_mode(preferences)
        self._updating = False
        self._save_failed = False
        self.active_mode = None
        self.connected = False

        self.banner = Adw.Banner()
        self.banner.connect("button-clicked", self._banner_clicked)
        page = Adw.PreferencesPage()
        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(self.banner)
        toolbar.set_content(page)
        self.set_child(toolbar)

        display = Adw.PreferencesGroup()
        page.add(display)
        self.modes = [DisplayMode(*values) for _, group in PRESETS for values in group]
        labels = [
            f"{DisplayMode(w, h, dpi).label()} ({name})"
            for name, group in PRESETS
            for w, h, dpi in group
        ]
        self.custom_index = len(labels)
        labels.append(_("Custom"))
        self.combo = Adw.ComboRow(
            title=_("Resolution"),
            use_subtitle=True,
            model=Gtk.StringList.new(labels),
        )
        display.add(self.combo)
        initial = self.saved_mode
        self.fields = [
            add_spin(display, title, value, low, high)
            for title, value, low, high in (
                (_("Width"), initial.width, 200, 8192),
                (_("Height"), initial.height, 200, 8192),
                ("DPI", initial.dpi, 72, 1200),
            )
        ]
        self.reload()
        self.combo.connect("notify::selected", self._selection_changed)
        for field in self.fields:
            field.connect("notify::value", self._custom_value_changed)

        window = Adw.PreferencesGroup(title=_("Window management"))
        page.add(window)
        add_switch(window, _("Fix window size"), preferences, "emulator-lock-size")
        add_switch(
            window,
            _("Remember window size"),
            preferences,
            "emulator-remember-size",
        )

    def set_runtime_mode(self, mode, connected):
        self.active_mode = mode
        self.connected = connected
        self._update_banner()

    def settings_changed(self, settings, _key):
        if self._chosen_mode() != startup_display_mode(settings):
            self.reload()

    def reload(self):
        mode = self.saved_mode = startup_display_mode(self.preferences)
        self._updating = True
        try:
            self.combo.set_selected(
                self.modes.index(mode) if mode in self.modes else self.custom_index
            )
            self._sync_fields(mode)
        finally:
            self._updating = False
        self._update_banner()

    def _sync_fields(self, mode):
        custom = self.combo.get_selected() == self.custom_index
        for field, value in zip(self.fields, (mode.width, mode.height, mode.dpi), strict=False):
            row = (
                field
                if isinstance(field, Adw.PreferencesRow)
                else field.get_ancestor(Adw.PreferencesRow)
            )
            row.set_visible(custom)
            field.set_value(value)

    def _selection_changed(self, *_args):
        if self._updating:
            return
        mode = self._chosen_mode()
        self._sync_fields(mode)
        if self.combo.get_selected() < self.custom_index:
            self._save()

    def _custom_value_changed(self, *_args):
        if not self._updating and self.combo.get_selected() == self.custom_index:
            self._save()

    def _chosen_mode(self):
        index = self.combo.get_selected()
        if index < self.custom_index:
            return self.modes[index]
        return DisplayMode(*(round(field.get_value()) for field in self.fields))

    def _save(self):
        mode = self._chosen_mode()
        saved = mode == self.saved_mode or store_display_mode(
            self.preferences, "emulator-display-mode", mode
        )
        self._save_failed = not saved
        if saved:
            self.saved_mode = mode
            if callable(self._on_mode_saved):
                self._on_mode_saved(mode)
        else:
            logger.warning(
                "Could not save startup resolution %s at %s",
                mode,
                self.preferences.props.path,
            )
        self._update_banner()

    def _needs_restart(self):
        return (
            self.connected and self.saved_mode is not None and self.saved_mode != self.active_mode
        )

    def _update_banner(self):
        needs_restart = self._needs_restart()
        if self._save_failed:
            self.banner.set_title(_("Could not save display settings."))
            self.banner.set_button_label(_("Retry"))
        elif needs_restart:
            self.banner.set_title(_("Restart Android to apply the new resolution and DPI."))
            self.banner.set_button_label(_("Restart Now"))
        self.banner.set_revealed(self._save_failed or needs_restart)

    def _banner_clicked(self, *_):
        if self._save_failed:
            self._save()
        elif self._needs_restart():
            self.restart()


EmulatorDisplay = DisplaySettingsPage

#!/usr/bin/env python3
"""Native GTK4 FileDialog actions for layout import/export."""

from __future__ import annotations

import os
from gettext import gettext as _
from pathlib import Path
from typing import Callable

from gi.repository import Gio, GLib, Gtk

from waydroid_aio.core.log import logger
from waydroid_aio.engine.config.file_manager import resolve_config_dir


class LayoutFileActions:
    """Owns native `Gtk.FileDialog` plumbing for layout files."""

    def __init__(self, parent_window) -> None:
        self.parent_window = parent_window

    def save_layout(self, callback: Callable[[str], None]) -> None:
        dialog = Gtk.FileDialog(title=_("Save Layout"), modal=True)
        dialog.set_initial_name("layout.json")
        self._apply_filters_and_folder(dialog)

        def on_save(src, result):
            try:
                gfile = src.save_finish(result)
            except GLib.Error as err:
                if err.matches(Gtk.DialogError.quark(), Gtk.DialogError.DISMISSED):
                    return
                logger.warning("Save layout dialog failed: %s", err)
                return
            if gfile is not None and (path := gfile.get_path()):
                callback(path)

        dialog.save(self.parent_window, None, on_save)

    def load_layout(self, callback: Callable[[str], None]) -> None:
        dialog = Gtk.FileDialog(title=_("Load Layout"), modal=True)
        self._apply_filters_and_folder(dialog)

        def on_open(src, result):
            try:
                gfile = src.open_finish(result)
            except GLib.Error as err:
                if err.matches(Gtk.DialogError.quark(), Gtk.DialogError.DISMISSED):
                    return
                logger.warning("Load layout dialog failed: %s", err)
                return
            if gfile is not None and (path := gfile.get_path()):
                callback(path)

        dialog.open(self.parent_window, None, on_open)

    def _apply_filters_and_folder(self, dialog: Gtk.FileDialog) -> None:
        json_filter = self._json_filter()
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(json_filter)
        dialog.set_filters(filters)
        dialog.set_default_filter(json_filter)
        folder = Gio.File.new_for_path(self._default_layouts_dir())
        dialog.set_initial_folder(folder)

    def saved_layouts(self) -> list[Path]:
        try:
            folder = Path(self._default_layouts_dir())
            return sorted(
                (p for p in folder.glob("*.json") if p.is_file()),
                key=lambda path: path.stem.casefold(),
            )
        except OSError as error:
            logger.warning("Cannot list saved layouts: %s", error)
            return []

    def _json_filter(self) -> Gtk.FileFilter:
        json_filter = Gtk.FileFilter()
        json_filter.set_name(_("JSON files"))
        json_filter.add_pattern("*.json")
        return json_filter

    def _default_layouts_dir(self) -> str:
        layouts_dir = os.path.join(str(resolve_config_dir()), "layouts")
        os.makedirs(layouts_dir, exist_ok=True)
        return layouts_dir

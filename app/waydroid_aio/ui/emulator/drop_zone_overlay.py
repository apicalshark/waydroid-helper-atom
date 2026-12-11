"""Pure-Libadwaita drag-and-drop App Package (.apk/.apks/.apkm/.xapk) overlay."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from gettext import gettext as _
from pathlib import Path

from gi.repository import Gdk, Gtk

from waydroid_aio.core.log import logger
from waydroid_aio.core.xapk_service import install_app_package, is_supported_package


class DropZoneOverlay(Gtk.Box):
    """Translucent native `.osd` drop-feedback overlay + Gtk.DropTarget for App Packages."""

    def __init__(
        self,
        *,
        get_serial: Callable[[], str | None],
        notify: Callable[[str], None],
    ) -> None:
        super().__init__(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=8,
            halign=Gtk.Align.FILL,
            valign=Gtk.Align.FILL,
            can_target=False,
            visible=False,
        )
        self._get_serial = get_serial
        self._notify = notify

        card = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=8,
            halign=Gtk.Align.CENTER,
            valign=Gtk.Align.CENTER,
            vexpand=True,
            hexpand=True,
            margin_top=24,
            margin_bottom=24,
            margin_start=24,
            margin_end=24,
        )

        pill = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=8,
            halign=Gtk.Align.CENTER,
            valign=Gtk.Align.CENTER,
            margin_top=20,
            margin_bottom=20,
            margin_start=28,
            margin_end=28,
        )
        pill.add_css_class("osd")

        icon = Gtk.Image(icon_name="package-x-generic-symbolic", pixel_size=48)
        pill.append(icon)

        title = Gtk.Label(label=_("Drop App Package to Install"))
        title.add_css_class("title-3")
        pill.append(title)

        subtitle = Gtk.Label(label=_("Supports .apk, .apks, .apkm, and .xapk (with OBB)"))
        subtitle.add_css_class("dim-label")
        subtitle.add_css_class("caption")
        pill.append(subtitle)

        card.append(pill)
        self.append(card)

    def attach_to(self, target_widget: Gtk.Widget) -> Gtk.DropTarget:
        drop_target = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        drop_target.connect("enter", self._on_enter)
        drop_target.connect("leave", self._on_leave)
        drop_target.connect("drop", self._on_drop)
        target_widget.add_controller(drop_target)
        return drop_target

    def _on_enter(self, _target: Gtk.DropTarget, _x: float, _y: float) -> Gdk.DragAction:
        self.set_visible(True)
        return Gdk.DragAction.COPY

    def _on_leave(self, _target: Gtk.DropTarget) -> None:
        self.set_visible(False)

    def _on_drop(self, _target: Gtk.DropTarget, value, _x: float, _y: float) -> bool:
        self.set_visible(False)
        if not isinstance(value, Gdk.FileList):
            return False
        files = [
            Path(gfile.get_path())
            for gfile in value.get_files()
            if gfile.get_path()
        ]
        packages = [p for p in files if is_supported_package(p)]
        if not packages:
            self._notify(_("Unsupported file type. Drop .apk, .apks, .apkm, or .xapk files."))
            return False

        asyncio.create_task(self.install_packages(packages))
        return True

    async def install_packages(self, packages: list[Path]) -> None:
        serial = self._get_serial()
        if not serial:
            self._notify(_("Android Instance is not connected over ADB."))
            return
        for pkg in packages:
            self._notify(_("Installing {name}…").format(name=pkg.name))
            try:
                await install_app_package(serial, pkg)
                self._notify(_("Installed {name}").format(name=pkg.name))
            except Exception as exc:
                logger.exception("Failed installing App Package %s", pkg)
                self._notify(_("Install failed ({name}): {err}").format(name=pkg.name, err=exc))

"""Pure-Libadwaita drag-and-drop App Package & media file overlay."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from gettext import gettext as _
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")

from gi.repository import Gdk, Gtk

from waydroid_aio.core.transfer_coordinator import TransferCoordinator, TransferTask
from waydroid_aio.core.xapk_service import is_supported_package


class DropZoneOverlay(Gtk.Box):
    """Translucent native `.osd` drop-feedback overlay for App Packages and shared files."""

    def __init__(
        self,
        *,
        get_serial: Callable[[], str | None],
        notify: Callable[[str], None],
        coordinator: TransferCoordinator | None = None,
        owns_toasts: bool | None = None,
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
        self._owns_toasts = (coordinator is None) if owns_toasts is None else bool(owns_toasts)
        self.coordinator = coordinator or TransferCoordinator(get_serial)
        if self._owns_toasts:
            self.coordinator.on("completed", self._on_transfer_completed)
            self.coordinator.on("failed", self._on_transfer_failed)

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

        title = Gtk.Label(label=_("Drop App Packages or Files"))
        title.add_css_class("title-3")
        pill.append(title)

        subtitle = Gtk.Label(
            label=_("Installs .apk/.apks/.apkm/.xapk · Sends other files to /sdcard/Download")
        )
        subtitle.add_css_class("dimmed")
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
        files = [Path(gfile.get_path()) for gfile in value.get_files() if gfile.get_path()]
        if not files:
            return False

        folders = [p for p in files if p.is_dir()]
        packages = [p for p in files if p.is_file() and is_supported_package(p)]
        media_files = [p for p in files if p.is_file() and not is_supported_package(p)]
        if folders:
            self._notify(
                _("Folders cannot be dropped directly — open Media Manager to transfer folders.")
            )
        if packages:
            asyncio.create_task(self.install_packages(packages))
        if media_files:
            asyncio.create_task(self.push_media_files(media_files))
        return bool(packages or media_files or folders)

    def _on_transfer_completed(self, task: TransferTask) -> None:
        if task.kind == "install_pkg":
            self._notify(_("Installed {name}").format(name=Path(task.source).name))
        elif task.kind == "push":
            self._notify(
                _("Sent {name} to {dst}").format(name=Path(task.source).name, dst=task.destination)
            )

    def _on_transfer_failed(self, task: TransferTask) -> None:
        self._notify(_("{label} failed: {err}").format(label=task.label, err=task.error))

    async def install_packages(self, packages: list[Path]) -> None:
        serial = self._get_serial()
        if not serial:
            self._notify(_("Android Instance is not connected over ADB."))
            return
        if len(packages) == 1:
            self._notify(_("Installing {name}…").format(name=packages[0].name))
        elif len(packages) > 1:
            self._notify(_("Queued {n} App Packages for installation…").format(n=len(packages)))
        for pkg in packages:
            self.coordinator.enqueue_install(pkg)

    async def push_media_files(self, files: list[Path]) -> None:
        serial = self._get_serial()
        if not serial:
            self._notify(_("Android Instance is not connected over ADB."))
            return
        if len(files) == 1:
            self._notify(_("Sending {name} to /sdcard/Download…").format(name=files[0].name))
        elif len(files) > 1:
            self._notify(_("Sending {n} files to /sdcard/Download…").format(n=len(files)))
        for path in files:
            self.coordinator.enqueue_push(path, "/sdcard/Download")

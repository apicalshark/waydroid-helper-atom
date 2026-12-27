"""Pure-Libadwaita PreferencesPage for instance-scoped Android extensions."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from gettext import gettext as _

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, GLib, Gtk

from waydroid_aio.core.bridge_client import BridgeClient
from waydroid_aio.core.extensions.manager import ExtensionManager
from waydroid_aio.core.extensions.models import Extension, ExtensionManagerState
from waydroid_aio.core.instance_service import InstanceService
from waydroid_aio.core.instance_store import InstanceConfig, InstanceStore
from waydroid_aio.core.log import logger

FEATURED_EXTENSION_IDS: tuple[str, ...] = ("magisk", "libndk", "microg", "gapps")

FEATURED_FALLBACK: list[tuple[str, str, str]] = [
    (
        "magisk",
        _("Magisk"),
        _("Root management and Zygisk module support for this Android Instance."),
    ),
    (
        "libndk",
        _("libndk ARM Translation"),
        _("ARM/ARM64 binary translation layer for x86_64 hosts."),
    ),
    ("microg", _("MicroG"), _("Open-source re-implementation of Google Play Services.")),
    ("gapps", _("Google Apps (GApps)"), _("Google Play Store and core Google services overlay.")),
]


class ExtensionView(Adw.PreferencesPage):
    """Instance-scoped extension catalog and installer backed by ExtensionManager."""

    def __init__(
        self,
        store: InstanceStore,
        bridge: BridgeClient,
        *,
        on_toast: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__()
        self.store = store
        self.bridge = bridge
        self._on_toast = on_toast
        self._instances: list[InstanceConfig] = []
        self._selected_instance: InstanceConfig | None = None
        self._managers: dict[str, ExtensionManager] = {}
        self._active_manager: ExtensionManager | None = None
        self._ext_rows: list[Gtk.Widget] = []

        # Target Android Instance selector group
        selector_group = Adw.PreferencesGroup(
            title=_("Target Android Instance"),
            description=_(
                "Extensions install into the selected Android Instance's isolated overlay/ "
                "directory without affecting other instances."
            ),
        )
        self.instance_combo = Adw.ComboRow(title=_("Active Android Instance"))
        self.instance_combo.connect("notify::selected", self._on_instance_selected)
        selector_group.add(self.instance_combo)

        self.overlay_path_row = Adw.ActionRow(title=_("Instance Overlay Directory"))
        selector_group.add(self.overlay_path_row)

        self.catalog_row = Adw.ActionRow(
            title=_("Extension Catalog"),
            subtitle=_("Not loaded"),
        )
        self.refresh_btn = Gtk.Button(
            icon_name="view-refresh-symbolic",
            tooltip_text=_("Refresh Extension Catalog"),
            valign=Gtk.Align.CENTER,
        )
        self.refresh_btn.add_css_class("flat")
        self.refresh_btn.connect("clicked", self._on_refresh_clicked)
        self.catalog_row.add_suffix(self.refresh_btn)
        selector_group.add(self.catalog_row)
        self.add(selector_group)

        # Extensions list group
        self.ext_group = Adw.PreferencesGroup(
            title=_("Extensions"),
            description=_("Manage root, ARM translation layers, and Google services overlays."),
        )
        self.add(self.ext_group)

        self.refresh_instances()

    def _emit_toast(self, message: str) -> None:
        if self._on_toast:
            self._on_toast(message)

    @property
    def selected_instance(self) -> InstanceConfig | None:
        return self._selected_instance

    @property
    def active_manager(self) -> ExtensionManager | None:
        return self._active_manager

    def refresh_instances(self) -> None:
        previous_id = self._selected_instance.id if self._selected_instance else None
        self._instances = self.store.list_instances()
        labels = [f"{inst.name} ({inst.id} · slot {inst.slot})" for inst in self._instances]
        self.instance_combo.set_model(Gtk.StringList.new(labels))
        if not self._instances:
            self._selected_instance = None
            self._active_manager = None
            self.overlay_path_row.set_subtitle("")
            self._rebuild_extension_rows()
            return

        selected_idx = 0
        if previous_id:
            for idx, inst in enumerate(self._instances):
                if inst.id == previous_id:
                    selected_idx = idx
                    break
        self.instance_combo.set_selected(selected_idx)
        self._select_instance(self._instances[selected_idx])

    def _on_instance_selected(self, combo: Adw.ComboRow, _pspec) -> None:
        idx = int(combo.get_selected())
        if 0 <= idx < len(self._instances):
            self._select_instance(self._instances[idx])

    def _get_or_create_manager(self, instance: InstanceConfig) -> ExtensionManager:
        mgr = self._managers.get(instance.id)
        if mgr is None:
            service = InstanceService(instance_id=instance.id, slot=instance.slot)
            mgr = ExtensionManager(
                instance,
                self.store.aio_home,
                self.bridge,
                instance_service=service,
            )
            mgr.on("catalog-updated", lambda m=mgr: self._on_manager_updated(m))
            mgr.on("installed-changed", lambda m=mgr: self._on_manager_updated(m))
            mgr.on(
                "operation-started",
                lambda _ext_id, _rel, _kind, m=mgr: self._on_manager_updated(m),
            )
            mgr.on(
                "operation-progress",
                lambda ext_id, _rel, _stage, msg, _frac, m=mgr: self._on_op_progress(
                    m, ext_id, msg
                ),
            )
            mgr.on(
                "operation-completed",
                lambda ext_id, _rel, kind, _notices, m=mgr: self._on_op_completed(m, ext_id, kind),
            )
            mgr.on(
                "operation-failed",
                lambda ext_id, _rel, err, m=mgr: self._on_op_failed(m, ext_id, err),
            )
            self._managers[instance.id] = mgr
        return mgr

    def _select_instance(self, instance: InstanceConfig) -> None:
        self._selected_instance = instance
        overlay_dir = instance.instance_dir(self.store.aio_home) / "overlay"
        self.overlay_path_row.set_subtitle(str(overlay_dir))

        mgr = self._get_or_create_manager(instance)
        self._active_manager = mgr
        self._rebuild_extension_rows()

        if mgr.state == ExtensionManagerState.UNINITIALIZED:
            GLib.idle_add(self._schedule_init, mgr)

    def _schedule_init(self, mgr: ExtensionManager) -> bool:
        try:
            asyncio.create_task(self._initialize_manager(mgr))
        except RuntimeError:
            pass
        return GLib.SOURCE_REMOVE

    async def _initialize_manager(self, mgr: ExtensionManager) -> None:
        if mgr is self._active_manager:
            self.catalog_row.set_subtitle(_("Loading extension catalog…"))
        await mgr.initialize()
        if mgr is self._active_manager:
            self._rebuild_extension_rows()

    def _on_refresh_clicked(self, _button: Gtk.Button) -> None:
        mgr = self._active_manager
        if mgr is None:
            return
        asyncio.create_task(self._refresh_catalog(mgr))

    async def _refresh_catalog(self, mgr: ExtensionManager) -> None:
        self.refresh_btn.set_sensitive(False)
        self.catalog_row.set_subtitle(_("Refreshing extension catalog…"))
        try:
            ok = await mgr.refresh_catalog()
            if ok:
                self._emit_toast(_("Extension catalog refreshed"))
            else:
                self._emit_toast(
                    _("Could not refresh extension catalog: {error}").format(
                        error=mgr.error_message or _("unknown error")
                    )
                )
        finally:
            self.refresh_btn.set_sensitive(True)
            if mgr is self._active_manager:
                self._rebuild_extension_rows()

    def _on_manager_updated(self, mgr: ExtensionManager) -> None:
        if mgr is self._active_manager:
            self._rebuild_extension_rows()

    def _on_op_progress(self, mgr: ExtensionManager, ext_id: str, message: str) -> None:
        if mgr is self._active_manager:
            self.catalog_row.set_subtitle(f"{ext_id}: {message}")

    def _on_op_completed(self, mgr: ExtensionManager, ext_id: str, kind: str) -> None:
        if mgr is self._active_manager:
            self._rebuild_extension_rows()
        self._emit_toast(_("Extension '{ext}' {kind} completed").format(ext=ext_id, kind=kind))

    def _on_op_failed(self, mgr: ExtensionManager, ext_id: str, error: str) -> None:
        if mgr is self._active_manager:
            self._rebuild_extension_rows()
        self._emit_toast(_("Extension '{ext}' failed: {error}").format(ext=ext_id, error=error))

    def _clear_ext_rows(self) -> None:
        for row in self._ext_rows:
            self.ext_group.remove(row)
        self._ext_rows.clear()

    def _rebuild_extension_rows(self) -> None:
        self._clear_ext_rows()
        mgr = self._active_manager
        if mgr is None:
            self.catalog_row.set_subtitle(_("No Android Instance selected"))
            return

        extensions = mgr.get_extensions()
        if mgr.state == ExtensionManagerState.READY and extensions:
            installed_count = len(mgr.list_installed())
            self.catalog_row.set_subtitle(
                _("{total} extensions available · {installed} installed").format(
                    total=len(extensions),
                    installed=installed_count,
                )
            )
            ordered = self._sort_featured_first(extensions)
            for ext in ordered:
                row = self._build_catalog_row(mgr, ext)
                self.ext_group.add(row)
                self._ext_rows.append(row)
            return

        if mgr.state == ExtensionManagerState.LOADING:
            self.catalog_row.set_subtitle(_("Loading extension catalog…"))
        elif mgr.state == ExtensionManagerState.ERROR:
            self.catalog_row.set_subtitle(
                _("Offline or catalog error: {error}").format(
                    error=mgr.error_message or _("unavailable")
                )
            )
        else:
            self.catalog_row.set_subtitle(_("Catalog not loaded yet"))

        # Show featured extensions as placeholders until catalog loads
        for ext_id, title, subtitle in FEATURED_FALLBACK:
            installed = mgr.get_installed(ext_id)
            row = Adw.ActionRow(
                title=title,
                subtitle=(
                    _("{desc} · Installed ({ver})").format(desc=subtitle, ver=installed.version)
                    if installed
                    else subtitle
                ),
                use_markup=False,
            )
            btn = Gtk.Button(
                label=_("Uninstall") if installed else _("Refresh to Install"),
                valign=Gtk.Align.CENTER,
                sensitive=not mgr.is_busy(),
            )
            if installed:
                btn.add_css_class("destructive-action")
                btn.connect("clicked", lambda _b, eid=ext_id: self._trigger_uninstall(eid))
            else:
                btn.connect("clicked", self._on_refresh_clicked)
            row.add_suffix(btn)
            self.ext_group.add(row)
            self._ext_rows.append(row)

    @staticmethod
    def _sort_featured_first(extensions: list[Extension]) -> list[Extension]:
        featured_rank = {eid: idx for idx, eid in enumerate(FEATURED_EXTENSION_IDS)}
        return sorted(
            extensions,
            key=lambda e: (featured_rank.get(e.id, len(FEATURED_EXTENSION_IDS)), e.name.casefold()),
        )

    def _build_catalog_row(self, mgr: ExtensionManager, ext: Extension) -> Adw.ActionRow:
        installed = mgr.get_installed(ext.id)
        update_rel = mgr.find_update(ext.id) if installed else None
        recommended = mgr.recommend_release(ext)

        subtitle_parts: list[str] = []
        if ext.summary:
            subtitle_parts.append(ext.summary)
        if installed:
            subtitle_parts.append(_("Installed v{ver}").format(ver=installed.version))
        elif recommended:
            subtitle_parts.append(f"v{recommended.version}")

        row = Adw.ActionRow(
            title=ext.name,
            subtitle=" · ".join(subtitle_parts),
            use_markup=False,
        )

        btn_box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=6,
            valign=Gtk.Align.CENTER,
        )
        busy = mgr.is_busy()

        if installed:
            if update_rel is not None:
                upd_btn = Gtk.Button(label=_("Update"), sensitive=not busy)
                upd_btn.add_css_class("suggested-action")
                upd_btn.connect(
                    "clicked",
                    lambda _b, eid=ext.id, rid=update_rel.id: self._trigger_install(eid, rid),
                )
                btn_box.append(upd_btn)

            rm_btn = Gtk.Button(label=_("Uninstall"), sensitive=not busy)
            rm_btn.add_css_class("destructive-action")
            rm_btn.connect("clicked", lambda _b, eid=ext.id: self._trigger_uninstall(eid))
            btn_box.append(rm_btn)
        else:
            target_rel = recommended or (ext.releases[0] if ext.releases else None)
            inst_btn = Gtk.Button(
                label=_("Install"),
                sensitive=(target_rel is not None and not busy),
            )
            inst_btn.add_css_class("suggested-action")
            if target_rel is not None:
                inst_btn.connect(
                    "clicked",
                    lambda _b, eid=ext.id, rid=target_rel.id: self._trigger_install(eid, rid),
                )
            btn_box.append(inst_btn)

        row.add_suffix(btn_box)
        return row

    def _trigger_install(self, extension_id: str, release_id: str) -> None:
        mgr = self._active_manager
        if mgr is None or mgr.is_busy():
            return
        self._emit_toast(_("Installing extension '{ext}'…").format(ext=extension_id))
        asyncio.create_task(self._run_install(mgr, extension_id, release_id))

    async def _run_install(self, mgr: ExtensionManager, extension_id: str, release_id: str) -> None:
        try:
            await mgr.install_release(extension_id, release_id)
        except Exception as exc:
            logger.error("Extension install failed for %s@%s: %s", extension_id, release_id, exc)
            last = mgr.get_last_progress(extension_id)
            if not last or last[0] != "failed":
                self._emit_toast(
                    _("Extension '{ext}' failed: {error}").format(ext=extension_id, error=exc)
                )

    def _trigger_uninstall(self, extension_id: str) -> None:
        mgr = self._active_manager
        if mgr is None or mgr.is_busy():
            return
        self._emit_toast(_("Uninstalling extension '{ext}'…").format(ext=extension_id))
        asyncio.create_task(self._run_uninstall(mgr, extension_id))

    async def _run_uninstall(self, mgr: ExtensionManager, extension_id: str) -> None:
        try:
            await mgr.uninstall_extension(extension_id)
        except Exception as exc:
            logger.error("Extension uninstall failed for %s: %s", extension_id, exc)
            last = mgr.get_last_progress(extension_id)
            if not last or last[0] != "failed":
                self._emit_toast(
                    _("Extension '{ext}' failed: {error}").format(ext=extension_id, error=exc)
                )

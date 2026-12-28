"""Pure-Libadwaita PreferencesPage for instance-scoped Android extensions."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from gettext import gettext as _

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, GLib, Gtk

from waydroid_aio.core.bridge_client import BridgeClient
from waydroid_aio.core.extensions.manager import ExtensionManager, probe_bwrap_binary_async
from waydroid_aio.core.extensions.models import (
    Extension,
    ExtensionCancelledError,
    ExtensionManagerState,
)
from waydroid_aio.core.instance_service import InstanceService
from waydroid_aio.core.instance_store import InstanceConfig, InstanceStore
from waydroid_aio.core.log import logger
from waydroid_aio.ui.a11y import set_accessible_label

FEATURED_EXTENSION_IDS: tuple[str, ...] = ("magisk", "libndk", "microg", "gapps")

_OPERATION_LABELS: dict[str, str] = {
    "install": _("install"),
    "upgrade": _("update"),
    "downgrade": _("downgrade"),
    "reinstall": _("reinstall"),
    "switch_variant": _("variant switch"),
    "uninstall": _("uninstall"),
}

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


@dataclass
class _InstanceOpSnapshot:
    visible: bool = False
    status: str = ""
    fraction: float = 0.0
    progress_text: str = ""
    logs: list[str] = field(default_factory=list)
    expanded: bool = False


class ExtensionView(Adw.PreferencesPage):
    """Instance-scoped extension catalog and installer backed by ExtensionManager."""

    def __init__(
        self,
        store: InstanceStore,
        bridge: BridgeClient,
        *,
        on_toast: Callable[[str], None] | None = None,
        on_bwrap_status: Callable[[bool, str], None] | None = None,
    ) -> None:
        super().__init__()
        self.store = store
        self.bridge = bridge
        self._on_toast = on_toast
        self._on_bwrap_status = on_bwrap_status
        self._instances: list[InstanceConfig] = []
        self._selected_instance: InstanceConfig | None = None
        self._managers: dict[str, ExtensionManager] = {}
        self._op_snapshots: dict[str, _InstanceOpSnapshot] = {}
        self._active_manager: ExtensionManager | None = None
        self._ext_rows: list[Gtk.Widget] = []
        self._row_action_buttons: list[Gtk.Button] = []
        self._rebuild_idle_id: int = 0
        self._suppress_instance_signal: bool = False
        self._suppress_filter_signal: bool = False
        self._search_query: str = ""
        self._selected_category: str = ""
        self._category_ids: list[str] = [""]
        self._compatible_only: bool = False
        self._bwrap_available: bool = True
        self._bwrap_error: str = ""

        # Fail-fast bwrap preflight banner
        self.bwrap_banner = Adw.Banner(
            title=_("Bubblewrap (bwrap) sandbox unavailable — extension builds are disabled."),
            button_label=_("Re-check"),
            revealed=False,
        )
        self.bwrap_banner.connect("button-clicked", self._on_recheck_bwrap)
        banner_group = Adw.PreferencesGroup()
        banner_group.add(self.bwrap_banner)
        self.add(banner_group)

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
        self.clear_cache_btn = Gtk.Button(
            icon_name="user-trash-symbolic",
            tooltip_text=_("Clear Extension Download Cache"),
            valign=Gtk.Align.CENTER,
        )
        set_accessible_label(self.clear_cache_btn, _("Clear Extension Download Cache"))
        self.clear_cache_btn.add_css_class("flat")
        self.clear_cache_btn.connect("clicked", self._on_clear_cache_clicked)
        self.catalog_row.add_suffix(self.clear_cache_btn)

        self.refresh_btn = Gtk.Button(
            icon_name="view-refresh-symbolic",
            tooltip_text=_("Refresh Extension Catalog"),
            valign=Gtk.Align.CENTER,
        )
        set_accessible_label(self.refresh_btn, _("Refresh Extension Catalog"))
        self.refresh_btn.add_css_class("flat")
        self.refresh_btn.connect("clicked", self._on_refresh_clicked)
        self.catalog_row.add_suffix(self.refresh_btn)
        selector_group.add(self.catalog_row)
        self.add(selector_group)

        # Inline category & compatibility filters
        filter_group = Adw.PreferencesGroup(title=_("Filter Catalog"))
        self.category_combo = Adw.ComboRow(title=_("Category"))
        self.category_combo.set_model(Gtk.StringList.new([_("All Categories")]))
        self.category_combo.connect("notify::selected", self._on_category_filter_changed)
        filter_group.add(self.category_combo)

        self.compat_switch = Adw.SwitchRow(
            title=_("Compatible Only"),
            subtitle=_("Hide extensions without a compatible release for this Android Instance"),
        )
        self.compat_switch.connect("notify::active", self._on_compat_filter_changed)
        filter_group.add(self.compat_switch)
        self.add(filter_group)

        # Inline operation progress and expandable log group
        self.progress_group = Adw.PreferencesGroup(title=_("Operation Progress"), visible=False)
        progress_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)

        status_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.op_status_label = Gtk.Label(label="", wrap=True, xalign=0, hexpand=True)
        self.op_status_label.add_css_class("dimmed")
        status_row.append(self.op_status_label)

        self.op_cancel_btn = Gtk.Button(
            label=_("Cancel"),
            valign=Gtk.Align.CENTER,
            visible=False,
        )
        self.op_cancel_btn.connect("clicked", self._on_cancel_op_clicked)
        status_row.append(self.op_cancel_btn)
        progress_box.append(status_row)

        self.op_progress = Gtk.ProgressBar(show_text=True, text="")
        progress_box.append(self.op_progress)

        self.op_log_expander = Gtk.Expander(label=_("Operation Log"), expanded=False)
        log_frame = Gtk.Frame()
        log_scroll = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
        log_scroll.set_min_content_height(130)
        self.op_log_buffer = Gtk.TextBuffer()
        self.op_log_view = Gtk.TextView(
            buffer=self.op_log_buffer,
            editable=False,
            cursor_visible=False,
            monospace=True,
            wrap_mode=Gtk.WrapMode.WORD_CHAR,
            margin_top=6,
            margin_bottom=6,
            margin_start=8,
            margin_end=8,
        )
        log_scroll.set_child(self.op_log_view)
        log_frame.set_child(log_scroll)
        self.op_log_expander.set_child(log_frame)
        progress_box.append(self.op_log_expander)

        self.progress_group.add(progress_box)
        self.add(self.progress_group)

        # Extensions list group
        self.ext_group = Adw.PreferencesGroup(
            title=_("Extensions"),
            description=_("Manage root, ARM translation layers, and Google services overlays."),
        )
        self.add(self.ext_group)

        self.refresh_instances()
        GLib.idle_add(self._schedule_bwrap_preflight)

    def _schedule_bwrap_preflight(self) -> bool:
        try:
            asyncio.create_task(self._refresh_bwrap_preflight_async())
        except RuntimeError:
            pass
        return GLib.SOURCE_REMOVE

    async def _refresh_bwrap_preflight_async(self, *, force_refresh: bool = False) -> bool:
        path, detail = await probe_bwrap_binary_async(force_refresh=force_refresh)
        self._bwrap_available = path is not None
        self._bwrap_error = detail or ""
        if self._bwrap_available:
            self.bwrap_banner.set_revealed(False)
        else:
            msg = _(
                "Bubblewrap (bwrap) sandbox is unavailable ({detail}). "
                "Install bubblewrap on the host to install extensions."
            ).format(detail=self._bwrap_error or _("not found"))
            self.bwrap_banner.set_title(msg)
            self.bwrap_banner.set_revealed(True)
        if callable(self._on_bwrap_status):
            self._on_bwrap_status(self._bwrap_available, self._bwrap_error)
        self._schedule_rebuild()
        return self._bwrap_available

    def _on_recheck_bwrap(self, _banner: Adw.Banner) -> None:
        asyncio.create_task(self._recheck_bwrap_async())

    async def _recheck_bwrap_async(self) -> None:
        if await self._refresh_bwrap_preflight_async(force_refresh=True):
            self._emit_toast(_("Bubblewrap sandbox is ready."))
        else:
            self._emit_toast(
                _("Bubblewrap sandbox is still unavailable: {detail}").format(
                    detail=self._bwrap_error or _("not found")
                )
            )

    def set_search_query(self, query: str) -> None:
        normalized = query.strip().casefold()
        if normalized == self._search_query:
            return
        self._search_query = normalized
        self._schedule_rebuild()

    def _on_category_filter_changed(self, combo: Adw.ComboRow, _pspec) -> None:
        if self._suppress_filter_signal:
            return
        idx = int(combo.get_selected())
        if 0 <= idx < len(self._category_ids):
            self._selected_category = self._category_ids[idx]
            self._schedule_rebuild()

    def _on_compat_filter_changed(self, switch: Adw.SwitchRow, _pspec) -> None:
        if self._suppress_filter_signal:
            return
        self._compatible_only = bool(switch.get_active())
        self._schedule_rebuild()

    def _sync_category_options(self, mgr: ExtensionManager) -> None:
        categories = mgr.get_categories()
        new_ids = [""] + [cat.id for cat in categories]
        if new_ids == self._category_ids:
            return
        labels = [_("All Categories")] + [cat.name for cat in categories]
        self._category_ids = new_ids
        self._suppress_filter_signal = True
        try:
            self.category_combo.set_model(Gtk.StringList.new(labels))
            if self._selected_category in self._category_ids:
                self.category_combo.set_selected(self._category_ids.index(self._selected_category))
            else:
                self._selected_category = ""
                self.category_combo.set_selected(0)
        finally:
            self._suppress_filter_signal = False

    def _on_clear_cache_clicked(self, _button: Gtk.Button) -> None:
        mgr = self._active_manager
        if mgr is None or mgr.is_busy():
            return
        asyncio.create_task(self._run_clear_cache(mgr))

    async def _run_clear_cache(self, mgr: ExtensionManager) -> None:
        self.clear_cache_btn.set_sensitive(False)
        try:
            reclaimed = await mgr.clear_cache()
            if reclaimed == 0:
                self._emit_toast(_("Extension download cache is already empty."))
            else:
                mb = reclaimed / (1024 * 1024)
                self._emit_toast(
                    _("Cleared extension download cache ({mb:.1f} MiB reclaimed).").format(mb=mb)
                )
        except Exception as exc:
            logger.error("Failed clearing extension cache: %s", exc)
            self._emit_toast(_("Could not clear extension cache: {error}").format(error=exc))
        finally:
            self.clear_cache_btn.set_sensitive(True)

    def _emit_toast(self, message: str) -> None:
        if self._on_toast:
            self._on_toast(message)

    def _present_parent(self) -> Gtk.Widget:
        root = self.get_root()
        return root if isinstance(root, Gtk.Widget) else self

    @property
    def selected_instance(self) -> InstanceConfig | None:
        return self._selected_instance

    @property
    def active_manager(self) -> ExtensionManager | None:
        return self._active_manager

    def _display_name(self, mgr: ExtensionManager | None, ext_id: str) -> str:
        if mgr is not None:
            ext = mgr.get_extension(ext_id)
            if ext is not None and ext.name:
                return ext.name
            inst = mgr.get_installed(ext_id)
            if inst is not None and inst.package_name:
                return inst.package_name
        return ext_id

    def _schedule_rebuild(self) -> None:
        if self._rebuild_idle_id:
            return

        def _run() -> bool:
            self._rebuild_idle_id = 0
            self._rebuild_extension_rows()
            return GLib.SOURCE_REMOVE

        self._rebuild_idle_id = GLib.idle_add(_run)

    def _set_row_buttons_sensitive(self, sensitive: bool) -> None:
        for btn in self._row_action_buttons:
            if getattr(btn, "_ext_always_disabled", False):
                btn.set_sensitive(False)
            elif getattr(btn, "_ext_requires_bwrap", False) and not self._bwrap_available:
                btn.set_sensitive(False)
            else:
                btn.set_sensitive(sensitive)

    def _snapshot_for(self, instance_id: str) -> _InstanceOpSnapshot:
        snap = self._op_snapshots.get(instance_id)
        if snap is None:
            snap = _InstanceOpSnapshot()
            self._op_snapshots[instance_id] = snap
        return snap

    def _replay_op_snapshot(self, mgr: ExtensionManager) -> None:
        snap = self._op_snapshots.get(mgr.instance_cfg.id)
        if snap is None or not snap.visible:
            self.progress_group.set_visible(False)
            self.op_status_label.set_label("")
            self.op_progress.set_fraction(0.0)
            self.op_progress.set_text("")
            self.op_log_buffer.set_text("")
            self.op_log_expander.set_expanded(False)
            self.op_cancel_btn.set_visible(False)
        else:
            self.progress_group.set_visible(True)
            self.op_status_label.set_label(snap.status)
            self.op_progress.set_fraction(max(0.0, min(1.0, snap.fraction)))
            self.op_progress.set_text(snap.progress_text)
            self.op_log_buffer.set_text("\n".join(snap.logs) + ("\n" if snap.logs else ""))
            self.op_log_expander.set_expanded(snap.expanded)
        self._sync_op_panel(mgr)

    def _sync_op_panel(self, mgr: ExtensionManager) -> None:
        op_state = mgr.operation_state
        if op_state is not None:
            self.progress_group.set_visible(True)
            self.op_status_label.set_label(f"{op_state.extension_name}: {op_state.message}")
            clamped = max(0.0, min(1.0, float(op_state.fraction)))
            self.op_progress.set_fraction(clamped)
            self.op_progress.set_text(f"{clamped * 100:.0f}%")
            self.op_cancel_btn.set_visible(op_state.cancellable)
            self.op_cancel_btn.set_sensitive(op_state.cancellable and not op_state.cancel_requested)
        else:
            self.op_cancel_btn.set_visible(False)

    def _on_cancel_op_clicked(self, _button: Gtk.Button) -> None:
        mgr = self._active_manager
        if mgr is not None and mgr.request_cancel():
            self.op_cancel_btn.set_sensitive(False)
            self.op_status_label.set_label(_("Cancelling extension operation…"))

    def refresh_instances(self) -> None:
        previous_id = self._selected_instance.id if self._selected_instance else None
        self._instances = self.store.list_instances()
        valid_ids = {inst.id for inst in self._instances}
        for stale_id in [iid for iid in self._managers if iid not in valid_ids]:
            self._managers.pop(stale_id, None)
            self._op_snapshots.pop(stale_id, None)
        for inst in self._instances:
            if inst.id in self._managers:
                self._managers[inst.id].instance_cfg = inst
        labels = [f"{inst.name} ({inst.id} · slot {inst.slot})" for inst in self._instances]
        self._suppress_instance_signal = True
        try:
            self.instance_combo.set_model(Gtk.StringList.new(labels))
            if not self._instances:
                self._selected_instance = None
                self._active_manager = None
                self.overlay_path_row.set_subtitle("")
                self._schedule_rebuild()
                return

            selected_idx = 0
            if previous_id:
                for idx, inst in enumerate(self._instances):
                    if inst.id == previous_id:
                        selected_idx = idx
                        break
            self.instance_combo.set_selected(selected_idx)
        finally:
            self._suppress_instance_signal = False
        self._select_instance(self._instances[selected_idx])

    def _on_instance_selected(self, combo: Adw.ComboRow, _pspec) -> None:
        if self._suppress_instance_signal:
            return
        idx = int(combo.get_selected())
        if 0 <= idx < len(self._instances):
            chosen = self._instances[idx]
            if self._selected_instance is not None and chosen.id == self._selected_instance.id:
                return
            self._select_instance(chosen)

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
                lambda ext_id, _rel, kind, m=mgr: self._on_op_started(m, ext_id, kind),
            )
            mgr.on(
                "operation-progress",
                lambda ext_id, _rel, _stage, msg, frac, m=mgr: self._on_op_progress(
                    m, ext_id, msg, frac
                ),
            )
            mgr.on(
                "operation-log",
                lambda _ext_id, line, m=mgr: self._on_op_log(m, line),
            )
            mgr.on(
                "operation-completed",
                lambda ext_id, _rel, kind, notices, m=mgr: self._on_op_completed(
                    m, ext_id, kind, notices
                ),
            )
            mgr.on(
                "operation-cancelled",
                lambda ext_id, _rel, msg, m=mgr: self._on_op_cancelled(m, ext_id, msg),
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
        self._replay_op_snapshot(mgr)
        self._schedule_rebuild()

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
            self._schedule_rebuild()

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
                self._schedule_rebuild()

    def _on_manager_updated(self, mgr: ExtensionManager) -> None:
        if mgr is self._active_manager:
            self._schedule_rebuild()

    @staticmethod
    def _localized_op_label(kind: str) -> str:
        return _OPERATION_LABELS.get(str(kind).lower(), str(kind).replace("_", " "))

    def _on_op_started(self, mgr: ExtensionManager, ext_id: str, kind: str) -> None:
        ext_name = self._display_name(mgr, ext_id)
        op_label = self._localized_op_label(kind)
        snap = self._snapshot_for(mgr.instance_cfg.id)
        snap.visible = True
        snap.logs.clear()
        snap.fraction = 0.0
        snap.progress_text = _("{op} {ext}…").format(op=op_label.capitalize(), ext=ext_name)
        snap.status = _("Running {kind} for '{ext}'…").format(kind=op_label, ext=ext_name)
        snap.expanded = False
        if mgr is self._active_manager:
            self.progress_group.set_visible(True)
            self.op_log_buffer.set_text("")
            self.op_progress.set_fraction(0.0)
            self.op_progress.set_text(snap.progress_text)
            self.op_status_label.set_label(snap.status)
            self._sync_op_panel(mgr)
            self._set_row_buttons_sensitive(False)

    def _on_op_progress(
        self, mgr: ExtensionManager, ext_id: str, message: str, fraction: float
    ) -> None:
        ext_name = self._display_name(mgr, ext_id)
        clamped = max(0.0, min(1.0, float(fraction)))
        snap = self._snapshot_for(mgr.instance_cfg.id)
        snap.visible = True
        snap.status = f"{ext_name}: {message}"
        snap.fraction = clamped
        snap.progress_text = f"{clamped * 100:.0f}%"
        if mgr is self._active_manager:
            self.progress_group.set_visible(True)
            self.catalog_row.set_subtitle(snap.status)
            self.op_status_label.set_label(snap.status)
            self.op_progress.set_fraction(clamped)
            self.op_progress.set_text(snap.progress_text)
            self._sync_op_panel(mgr)

    def _on_op_log(self, mgr: ExtensionManager, line: str) -> None:
        snap = self._snapshot_for(mgr.instance_cfg.id)
        snap.logs.append(line)
        if len(snap.logs) > 2000:
            del snap.logs[:-2000]
        if mgr is self._active_manager:
            end_iter = self.op_log_buffer.get_end_iter()
            self.op_log_buffer.insert(end_iter, line + "\n")
            mark = self.op_log_buffer.create_mark(None, self.op_log_buffer.get_end_iter(), False)
            self.op_log_view.scroll_to_mark(mark, 0.0, False, 0.0, 0.0)

    def _on_op_completed(
        self, mgr: ExtensionManager, ext_id: str, kind: str, notices: object = None
    ) -> None:
        ext_name = self._display_name(mgr, ext_id)
        op_label = self._localized_op_label(kind)
        snap = self._snapshot_for(mgr.instance_cfg.id)
        snap.visible = True
        snap.fraction = 1.0
        snap.progress_text = _("Completed")
        snap.status = _("Extension '{ext}' {kind} completed.").format(ext=ext_name, kind=op_label)
        if mgr is self._active_manager:
            self.op_cancel_btn.set_visible(False)
            self.op_progress.set_fraction(1.0)
            self.op_progress.set_text(snap.progress_text)
            self.op_status_label.set_label(snap.status)
            self._schedule_rebuild()
        self._emit_toast(
            _("Extension '{ext}' {kind} completed").format(ext=ext_name, kind=op_label)
        )
        if notices:
            notice_list = (
                [str(n).strip() for n in notices if str(n).strip()]
                if isinstance(notices, (list, tuple))
                else [str(notices).strip()]
            )
            if notice_list:
                dialog = Adw.AlertDialog.new(
                    _("Extension Notice — {ext}").format(ext=ext_name),
                    "\n\n".join(notice_list),
                )
                dialog.add_response("ok", _("OK"))
                dialog.set_default_response("ok")
                dialog.set_close_response("ok")
                dialog.present(self._present_parent())

    def _on_op_cancelled(self, mgr: ExtensionManager, ext_id: str, _message: str) -> None:
        ext_name = self._display_name(mgr, ext_id)
        snap = self._snapshot_for(mgr.instance_cfg.id)
        snap.visible = True
        snap.progress_text = _("Cancelled")
        snap.status = _("Extension '{ext}' cancelled.").format(ext=ext_name)
        snap.expanded = False
        if mgr is self._active_manager:
            self.op_cancel_btn.set_visible(False)
            self.progress_group.set_visible(True)
            self.op_progress.set_text(snap.progress_text)
            self.op_status_label.set_label(snap.status)
            self.op_log_expander.set_expanded(False)
            self._set_row_buttons_sensitive(True)
            self._schedule_rebuild()
        self._emit_toast(_("Extension '{ext}' cancelled").format(ext=ext_name))

    def _on_op_failed(self, mgr: ExtensionManager, ext_id: str, error: str) -> None:
        ext_name = self._display_name(mgr, ext_id)
        snap = self._snapshot_for(mgr.instance_cfg.id)
        snap.visible = True
        snap.progress_text = _("Failed")
        snap.status = _("Extension '{ext}' failed: {error}").format(ext=ext_name, error=error)
        snap.expanded = True
        if mgr is self._active_manager:
            self.op_cancel_btn.set_visible(False)
            self.progress_group.set_visible(True)
            self.op_progress.set_text(snap.progress_text)
            self.op_status_label.set_label(snap.status)
            self.op_log_expander.set_expanded(True)
            self._set_row_buttons_sensitive(True)
            self._schedule_rebuild()
        self._emit_toast(_("Extension '{ext}' failed: {error}").format(ext=ext_name, error=error))

    def _clear_ext_rows(self) -> None:
        for row in self._ext_rows:
            self.ext_group.remove(row)
        self._ext_rows.clear()
        self._row_action_buttons.clear()

    def _rebuild_extension_rows(self) -> None:
        self._clear_ext_rows()
        mgr = self._active_manager
        if mgr is None:
            self.catalog_row.set_subtitle(_("No Android Instance selected"))
            return

        extensions = mgr.get_extensions()
        if mgr.state == ExtensionManagerState.READY:
            if not extensions:
                self.catalog_row.set_subtitle(_("Catalog loaded (0 extensions)"))
                empty_row = Adw.ActionRow(
                    title=_("No extensions in catalog"),
                    subtitle=_("Refresh the catalog to check for available extensions."),
                    use_markup=False,
                )
                self.ext_group.add(empty_row)
                self._ext_rows.append(empty_row)
                return
            self._sync_category_options(mgr)
            installed_count = len(mgr.list_installed())
            ordered = self._sort_featured_first(extensions)
            filtered: list[Extension] = []
            for ext in ordered:
                if self._selected_category and ext.category != self._selected_category:
                    continue
                if self._search_query:
                    haystack = f"{ext.name} {ext.id} {ext.summary}".casefold()
                    if self._search_query not in haystack:
                        continue
                if self._compatible_only:
                    rec = mgr.recommend_release(ext)
                    if rec is None:
                        continue
                filtered.append(ext)

            self.catalog_row.set_subtitle(
                _("{shown} of {total} extensions · {installed} installed").format(
                    shown=len(filtered),
                    total=len(extensions),
                    installed=installed_count,
                )
            )
            if not filtered:
                empty_row = Adw.ActionRow(
                    title=_("No matching extensions"),
                    subtitle=_("Adjust the search query or catalog filters."),
                    use_markup=False,
                )
                self.ext_group.add(empty_row)
                self._ext_rows.append(empty_row)
                return

            for ext in filtered:
                try:
                    row = self._build_catalog_row(mgr, ext)
                except Exception as exc:
                    logger.warning("Failed to render extension row '%s': %s", ext.id, exc)
                    row = Adw.ActionRow(
                        title=ext.name or ext.id,
                        subtitle=_("Unable to display release details: {error}").format(error=exc),
                        use_markup=False,
                    )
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

        # Keep ALL installed extensions visible and uninstallable even offline,
        # alongside featured placeholders.
        is_loading = mgr.state == ExtensionManagerState.LOADING
        shown_ids: set[str] = set()
        for inst_pkg in mgr.list_installed():
            shown_ids.add(inst_pkg.extension_id)
            inst_sub = (
                _("Installed ({ver}) · Loading catalog…").format(ver=inst_pkg.version)
                if is_loading
                else _("Installed ({ver}) · Offline mode").format(ver=inst_pkg.version)
            )
            row = Adw.ActionRow(
                title=inst_pkg.package_name or inst_pkg.extension_id,
                subtitle=inst_sub,
                use_markup=False,
            )
            rm_btn = Gtk.Button(
                label=_("Uninstall"),
                valign=Gtk.Align.CENTER,
                sensitive=not mgr.is_busy(),
            )
            rm_btn.add_css_class("destructive-action")
            rm_btn.connect(
                "clicked",
                lambda _b, eid=inst_pkg.extension_id: self._confirm_uninstall(eid),
            )
            row.add_suffix(rm_btn)
            self._row_action_buttons.append(rm_btn)
            self.ext_group.add(row)
            self._ext_rows.append(row)

        for ext_id, title, subtitle in FEATURED_FALLBACK:
            if ext_id in shown_ids:
                continue
            row = Adw.ActionRow(
                title=title,
                subtitle=subtitle,
                use_markup=False,
            )
            btn = Gtk.Button(
                label=_("Refresh to Install"),
                valign=Gtk.Align.CENTER,
                sensitive=not mgr.is_busy(),
            )
            btn.connect("clicked", self._on_refresh_clicked)
            row.add_suffix(btn)
            self._row_action_buttons.append(btn)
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
        fallback_rel = recommended or (ext.releases[0] if ext.releases else None)
        compat = mgr.check_compatibility(fallback_rel) if fallback_rel is not None else None

        subtitle_parts: list[str] = []
        if ext.summary:
            subtitle_parts.append(ext.summary)
        if installed:
            subtitle_parts.append(_("Installed v{ver}").format(ver=installed.version))
        elif recommended:
            subtitle_parts.append(f"v{recommended.version}")
        elif compat is not None and not compat.is_compatible and compat.messages:
            subtitle_parts.append(
                _("Incompatible: {reason}").format(reason="; ".join(compat.messages))
            )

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
                upd_btn = Gtk.Button(
                    label=_("Update"),
                    sensitive=(not busy and self._bwrap_available),
                )
                upd_btn._ext_requires_bwrap = True  # type: ignore[attr-defined]
                if not self._bwrap_available:
                    upd_btn.set_tooltip_text(
                        _("Bubblewrap (bwrap) sandbox is required to update extensions.")
                    )
                upd_btn.add_css_class("suggested-action")
                upd_btn.connect(
                    "clicked",
                    lambda _b, eid=ext.id, rid=update_rel.id: self._trigger_install(eid, rid),
                )
                btn_box.append(upd_btn)
                self._row_action_buttons.append(upd_btn)

            rm_btn = Gtk.Button(label=_("Uninstall"), sensitive=not busy)
            rm_btn.add_css_class("destructive-action")
            rm_btn.connect("clicked", lambda _b, eid=ext.id: self._confirm_uninstall(eid))
            btn_box.append(rm_btn)
            self._row_action_buttons.append(rm_btn)
        else:
            target_rel = recommended
            can_install = target_rel is not None and (compat is None or compat.is_compatible)
            inst_btn = Gtk.Button(
                label=_("Install"),
                sensitive=(can_install and not busy and self._bwrap_available),
            )
            inst_btn._ext_requires_bwrap = True  # type: ignore[attr-defined]
            inst_btn.add_css_class("suggested-action")
            if not can_install:
                inst_btn._ext_always_disabled = True  # type: ignore[attr-defined]
                if compat is not None and compat.messages:
                    inst_btn.set_tooltip_text("; ".join(compat.messages))
                else:
                    inst_btn.set_tooltip_text(_("No compatible release available."))
            elif not self._bwrap_available:
                inst_btn.set_tooltip_text(
                    _("Bubblewrap (bwrap) sandbox is required to install extensions.")
                )
            if target_rel is not None and can_install:
                inst_btn.connect(
                    "clicked",
                    lambda _b, eid=ext.id, rid=target_rel.id: self._trigger_install(eid, rid),
                )
            btn_box.append(inst_btn)
            self._row_action_buttons.append(inst_btn)

        row.add_suffix(btn_box)
        return row

    def _trigger_install(self, extension_id: str, release_id: str) -> None:
        mgr = self._active_manager
        if mgr is None or mgr.is_busy():
            return
        asyncio.create_task(self._prepare_and_trigger_install(mgr, extension_id, release_id))

    async def _prepare_and_trigger_install(
        self, mgr: ExtensionManager, extension_id: str, release_id: str
    ) -> None:
        if mgr.is_busy():
            return
        if not await self._refresh_bwrap_preflight_async():
            self._emit_toast(
                _(
                    "Cannot install extensions: bubblewrap (bwrap) sandbox is unavailable ({detail})."
                ).format(detail=self._bwrap_error or _("not found"))
            )
            return
        ext = mgr.get_extension(extension_id)
        ext_name = self._display_name(mgr, extension_id)
        conflicts = mgr.detect_conflicts(ext) if ext is not None else []
        if conflicts:
            names = ", ".join(c.display_name for c in conflicts)
            dialog = Adw.AlertDialog.new(
                _("Replace Conflicting Extensions?"),
                _(
                    "Installing '{ext}' conflicts with currently installed extension(s): {names}. "
                    "Continue and replace them?"
                ).format(ext=ext_name, names=names),
            )
            dialog.add_response("cancel", _("Cancel"))
            dialog.add_response("replace", _("Replace"))
            dialog.set_response_appearance("replace", Adw.ResponseAppearance.DESTRUCTIVE)
            dialog.set_default_response("cancel")
            dialog.set_close_response("cancel")

            def _on_resp(
                _d: Adw.AlertDialog,
                resp: str,
                target_mgr: ExtensionManager = mgr,
                target_ext: str = extension_id,
                target_rel: str = release_id,
            ) -> None:
                if resp == "replace" and not target_mgr.is_busy():
                    self._emit_toast(_("Installing extension '{ext}'…").format(ext=ext_name))
                    asyncio.create_task(self._run_install(target_mgr, target_ext, target_rel))

            dialog.connect("response", _on_resp)
            dialog.present(self._present_parent())
            return

        self._emit_toast(_("Installing extension '{ext}'…").format(ext=ext_name))
        asyncio.create_task(self._run_install(mgr, extension_id, release_id))

    async def _run_install(self, mgr: ExtensionManager, extension_id: str, release_id: str) -> None:
        ext_name = self._display_name(mgr, extension_id)
        try:
            await mgr.install_release(extension_id, release_id)
        except ExtensionCancelledError:
            return
        except Exception as exc:
            logger.error("Extension install failed for %s@%s: %s", extension_id, release_id, exc)
            last = mgr.get_last_progress(extension_id)
            if not last or last[0] != "failed":
                self._emit_toast(
                    _("Extension '{ext}' failed: {error}").format(ext=ext_name, error=exc)
                )

    def _confirm_uninstall(self, extension_id: str) -> None:
        mgr = self._active_manager
        if mgr is None or mgr.is_busy():
            return
        ext_name = self._display_name(mgr, extension_id)
        dialog = Adw.AlertDialog.new(
            _("Uninstall '{ext}'?").format(ext=ext_name),
            _(
                "This removes the extension's overlay files and properties from the selected "
                "Android Instance."
            ),
        )
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("uninstall", _("Uninstall"))
        dialog.set_response_appearance("uninstall", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def _on_resp(
            _d: Adw.AlertDialog,
            resp: str,
            target_mgr: ExtensionManager = mgr,
            target_ext: str = extension_id,
        ) -> None:
            if resp == "uninstall":
                self._trigger_uninstall(target_ext, target_mgr=target_mgr)

        dialog.connect("response", _on_resp)
        dialog.present(self._present_parent())

    def _trigger_uninstall(
        self, extension_id: str, *, target_mgr: ExtensionManager | None = None
    ) -> None:
        mgr = target_mgr or self._active_manager
        if mgr is None or mgr.is_busy():
            return
        ext_name = self._display_name(mgr, extension_id)
        self._emit_toast(_("Uninstalling extension '{ext}'…").format(ext=ext_name))
        asyncio.create_task(self._run_uninstall(mgr, extension_id))

    async def _run_uninstall(self, mgr: ExtensionManager, extension_id: str) -> None:
        ext_name = self._display_name(mgr, extension_id)
        try:
            await mgr.uninstall_extension(extension_id)
        except Exception as exc:
            logger.error("Extension uninstall failed for %s: %s", extension_id, exc)
            last = mgr.get_last_progress(extension_id)
            if not last or last[0] != "failed":
                self._emit_toast(
                    _("Extension '{ext}' failed: {error}").format(ext=ext_name, error=exc)
                )

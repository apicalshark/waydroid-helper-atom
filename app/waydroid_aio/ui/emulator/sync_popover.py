"""Multi-Instance Sync Bridge (`waydroid_aio.core.sync_bus`) + Pure-Libadwaita SyncPopover."""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from gettext import gettext as _
from pathlib import Path
from typing import Any

from gi.repository import GLib, Gtk

from waydroid_aio.core.host import supports_x11_window_control
from waydroid_aio.core.sync_bus import (
    SyncBus,
    SyncConnectionState,
    SyncEvent,
    SyncPeer,
    SyncRoleState,
    SyncStatus,
    denormalize_point,
    normalize_point,
)
from waydroid_aio.engine.core.control_msg import (
    InjectKeycodeMsg,
    InjectScrollEventMsg,
    InjectTouchEventMsg,
)
from waydroid_aio.engine.core.event_bus import Event, EventType


class SyncBridge:
    """Connects an EmulatorWindow's EventBus to the headless `SyncBus`."""

    FAILOVER_GRACE_S: float = 5.0
    FOLLOWER_ACTIVITY_WINDOW_S: float = 10.0

    def __init__(
        self,
        window,
        *,
        instance_id: str | None = None,
        instance_name: str | None = None,
        slot: int | None = None,
        socket_path: Path | None = None,
        on_state_changed: Callable[[bool, int], None] | None = None,
        on_status_changed: Callable[[SyncStatus], None] | None = None,
    ) -> None:
        self.window = window
        resolved_id = instance_id or os.environ.get("WAYDROID_AIO_INSTANCE", "default")
        resolved_name = instance_name or resolved_id
        if slot is None:
            try:
                slot = int(os.environ.get("WAYDROID_AIO_SLOT", "0"))
            except ValueError:
                slot = 0

        self.bus = SyncBus(
            instance_id=resolved_id,
            slot=slot,
            socket_path=socket_path,
            instance_name=resolved_name,
        )
        self._on_state_changed = on_state_changed
        self._on_status_changed = on_status_changed
        self.active: bool = False
        self.paused: bool = False
        self.jitter_ms: int = 0
        self.selected_followers: set[str] = set()
        self.peers: list[SyncPeer] = []
        self._peer_listeners: list[Callable[[list[SyncPeer]], None]] = []
        self._status_listeners: list[Callable[[SyncStatus], None]] = []
        self._started: bool = False
        self._connection_state: SyncConnectionState = SyncConnectionState.DISCONNECTED
        self._failover_grace_deadline: float = 0.0
        self._failover_grace_source: int = 0
        self._last_remote_input_ts: float = 0.0
        self._follower_decay_source: int = 0

        self.bus.on_peers_changed(self._handle_peers_changed)
        self.bus.on_event(self._handle_remote_event)
        self.bus.on_error(self._handle_bus_error)
        self.bus.on_connection_state_changed(self._handle_connection_state_changed)
        self._error_listeners: list[Callable[[str], None]] = []

    def on_error(self, callback: Callable[[str], None]) -> None:
        self._error_listeners.append(callback)

    def on_status_changed(self, callback: Callable[[SyncStatus], None]) -> None:
        self._status_listeners.append(callback)

    def _handle_bus_error(self, message: str) -> None:
        for cb in list(self._error_listeners):
            cb(message)

    def on_peers_changed(self, callback: Callable[[list[SyncPeer]], None]) -> None:
        self._peer_listeners.append(callback)

    @property
    def status(self) -> SyncStatus:
        now = time.monotonic()
        if self.active and self.paused:
            role = SyncRoleState.PAUSED
        elif self.active and self.selected_followers:
            role = SyncRoleState.MASTER
        elif (
            self._last_remote_input_ts > 0.0
            and (now - self._last_remote_input_ts) < self.FOLLOWER_ACTIVITY_WINDOW_S
        ):
            role = SyncRoleState.FOLLOWER
        else:
            role = SyncRoleState.IDLE
        return SyncStatus(
            connection=self._connection_state,
            role=role,
            follower_count=len(self.selected_followers),
            peer_count=len(self.peers),
        )

    def _cancel_failover_grace(self) -> None:
        self._failover_grace_deadline = 0.0
        if self._failover_grace_source:
            try:
                GLib.source_remove(self._failover_grace_source)
            except Exception:
                pass
            self._failover_grace_source = 0

    def _start_failover_grace(self) -> None:
        if not self.selected_followers and not self.active:
            return
        self._cancel_failover_grace()
        self._failover_grace_deadline = time.monotonic() + self.FAILOVER_GRACE_S

        def _on_grace_expired() -> bool:
            self._failover_grace_source = 0
            self._failover_grace_deadline = 0.0
            valid_ids = {p.instance_id for p in self.peers}
            self.selected_followers.intersection_update(valid_ids)
            if not self.selected_followers and self.active:
                self.active = False
                self.paused = False
            self.bus.set_targets(self.selected_followers)
            self._emit_state()
            return GLib.SOURCE_REMOVE

        self._failover_grace_source = GLib.timeout_add(
            int(self.FAILOVER_GRACE_S * 1000),
            _on_grace_expired,
        )

    def _in_failover_grace(self) -> bool:
        return (
            self._failover_grace_deadline > 0.0 and time.monotonic() < self._failover_grace_deadline
        )

    def _handle_connection_state_changed(self, state: SyncConnectionState) -> None:
        self._connection_state = state
        if state in (SyncConnectionState.RECONNECTING, SyncConnectionState.CONNECTING):
            if self.selected_followers or self.active:
                self._start_failover_grace()
        elif state == SyncConnectionState.CONNECTED:
            self.bus.set_targets(self.selected_followers)
        self._emit_state()

    async def start(self) -> None:
        if self._started:
            return
        await self.bus.start()
        self.window.event_bus.subscribe(
            EventType.CONTROL_MSG, self._on_local_control_msg, subscriber=self
        )
        self._started = True

    async def stop(self) -> None:
        self._cancel_failover_grace()
        if self._follower_decay_source:
            try:
                GLib.source_remove(self._follower_decay_source)
            except Exception:
                pass
            self._follower_decay_source = 0
        self.active = False
        self.paused = False
        if self._started:
            try:
                self.window.event_bus.unsubscribe(EventType.CONTROL_MSG, self._on_local_control_msg)
            except Exception:
                pass
            self._started = False
        await self.bus.stop()
        self._connection_state = SyncConnectionState.DISCONNECTED
        self._emit_state()

    def set_sync_enabled(self, enabled: bool) -> None:
        self.active = bool(enabled)
        if not self.active:
            self.paused = False
        self._emit_state()

    def set_paused(self, paused: bool) -> None:
        self.paused = bool(paused)
        self._emit_state()

    def toggle_pause(self) -> bool | None:
        """Toggle pause state when sync is active; returns new paused state or None if inactive."""
        if not self.active:
            return None
        self.set_paused(not self.paused)
        return self.paused

    def set_jitter_ms(self, jitter_ms: int) -> None:
        self.jitter_ms = max(0, min(50, int(jitter_ms)))
        self.bus.set_jitter_ms(self.jitter_ms)

    def set_follower_selected(self, peer_id: str, selected: bool) -> None:
        if selected:
            self.selected_followers.add(peer_id)
        else:
            self.selected_followers.discard(peer_id)
        self.bus.set_targets(self.selected_followers)
        self._emit_state()

    def select_all_followers(self) -> None:
        self.selected_followers = {p.instance_id for p in self.peers}
        self.bus.set_targets(self.selected_followers)
        self._emit_state()

    def clear_followers(self) -> None:
        self.selected_followers.clear()
        self.bus.set_targets(self.selected_followers)
        self._emit_state()

    def request_arrange(
        self,
        mode: str,
        screen_width: int = 1920,
        screen_height: int = 1080,
        *,
        cols: int = 0,
        spacing: int = 12,
    ) -> bool:
        return self.bus.send_window_command(
            "arrange",
            mode=mode,
            screen_width=int(screen_width),
            screen_height=int(screen_height),
            cols=int(cols),
            spacing=int(spacing),
        )

    def request_boss_key(self, hidden: bool) -> bool:
        return self.bus.send_window_command("boss_key", hidden=bool(hidden))

    def _emit_state(self) -> None:
        current = self.status
        if self._on_state_changed:
            effective = self.active and not self.paused and bool(self.selected_followers)
            self._on_state_changed(effective, len(self.selected_followers))
        if self._on_status_changed:
            self._on_status_changed(current)
        for cb in list(self._status_listeners):
            cb(current)

    def _handle_peers_changed(self, peers: list[SyncPeer]) -> None:
        self.peers = list(peers)
        valid_ids = {p.instance_id for p in self.peers}
        if self._in_failover_grace():
            if valid_ids:
                # Re-elected hub reported surviving peers; preserve any matching followers
                if self.selected_followers.issubset(valid_ids):
                    self._cancel_failover_grace()
                self.bus.set_targets(self.selected_followers & valid_ids)
        else:
            self.selected_followers.intersection_update(valid_ids)
            self.bus.set_targets(self.selected_followers)
        for cb in list(self._peer_listeners):
            cb(self.peers)
        self._emit_state()

    def _on_local_control_msg(self, event: Event) -> None:
        if event.source is self:
            return
        if not self.active or self.paused or not self.selected_followers or not self._started:
            return
        sync_event = self._serialize_control_msg(event.data)
        if sync_event is None:
            return
        self.bus.enqueue(sync_event)

    def _serialize_control_msg(self, msg) -> SyncEvent | None:
        if isinstance(msg, InjectTouchEventMsg):
            x, y, w, h = msg.position
            nx, ny = normalize_point(x, y, w, h)
            return SyncEvent(
                kind="touch",
                payload={
                    "action": int(msg.action),
                    "pointer_id": int(msg.pointer_id),
                    "nx": nx,
                    "ny": ny,
                    "pressure": float(msg.pressure),
                    "action_button": int(msg.action_button),
                    "buttons": int(msg.buttons),
                },
            )
        if isinstance(msg, InjectKeycodeMsg):
            return SyncEvent(
                kind="key",
                payload={
                    "action": int(msg.action),
                    "keycode": int(msg.keycode),
                    "repeat": int(msg.repeat),
                    "metastate": int(msg.metastate),
                },
            )
        if isinstance(msg, InjectScrollEventMsg):
            x, y, w, h = msg.position
            nx, ny = normalize_point(x, y, w, h)
            return SyncEvent(
                kind="scroll",
                payload={
                    "nx": nx,
                    "ny": ny,
                    "hscroll": float(msg.hscroll),
                    "vscroll": float(msg.vscroll),
                    "buttons": int(msg.buttons),
                },
            )
        return None

    def _note_follower_activity(self) -> None:
        was_follower = self.status.role == SyncRoleState.FOLLOWER
        self._last_remote_input_ts = time.monotonic()
        if self._follower_decay_source:
            try:
                GLib.source_remove(self._follower_decay_source)
            except Exception:
                pass

        def _decay() -> bool:
            self._follower_decay_source = 0
            self._emit_state()
            return GLib.SOURCE_REMOVE

        self._follower_decay_source = GLib.timeout_add(
            int(self.FOLLOWER_ACTIVITY_WINDOW_S * 1000) + 250,
            _decay,
        )
        if not was_follower:
            self._emit_state()

    def _handle_remote_event(self, event: SyncEvent) -> None:
        if event.kind == "window_arrange":
            handler = getattr(self.window, "apply_window_arrangement", None)
            if callable(handler):
                handler(event.payload)
            return
        if event.kind == "window_boss_key":
            handler = getattr(self.window, "apply_boss_key", None)
            if callable(handler):
                handler(bool(event.payload.get("hidden", True)))
            return
        server = getattr(self.window, "server", None)
        if server is None or not server.connected_event.is_set():
            return
        self._note_follower_activity()
        host_w, host_h = self.window.screen_geometry.get_host_resolution()
        dev_res = self.window.screen_geometry.get_resolution()
        payload = event.payload

        ctrl_msg: Any
        if event.kind == "touch":
            x, y = denormalize_point(payload["nx"], payload["ny"], host_w, host_h)
            ctrl_msg = InjectTouchEventMsg(
                action=payload["action"],
                pointer_id=payload["pointer_id"],
                position=(x, y, host_w, host_h),
                device_resolution=dev_res,
                pressure=payload.get("pressure", 1.0),
                action_button=payload.get("action_button", 0),
                buttons=payload.get("buttons", 0),
            )
        elif event.kind == "key":
            ctrl_msg = InjectKeycodeMsg(
                action=payload["action"],
                keycode=payload["keycode"],
                repeat=payload.get("repeat", 0),
                metastate=payload.get("metastate", 0),
            )
        elif event.kind == "scroll":
            x, y = denormalize_point(payload["nx"], payload["ny"], host_w, host_h)
            ctrl_msg = InjectScrollEventMsg(
                position=(x, y, host_w, host_h),
                device_resolution=dev_res,
                hscroll=payload.get("hscroll", 0.0),
                vscroll=payload.get("vscroll", 0.0),
                buttons=payload.get("buttons", 0),
            )
        else:
            return

        self.window.event_bus.emit(Event(EventType.CONTROL_MSG, self, ctrl_msg))


class SyncPopover(Gtk.Popover):
    """Pure-Libadwaita popover attached to the HeaderBar Sync button."""

    def __init__(self, controller: SyncBridge) -> None:
        super().__init__()
        self.controller = controller
        self.add_css_class("menu")

        box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=8,
            margin_top=10,
            margin_bottom=10,
            margin_start=12,
            margin_end=12,
        )
        box.set_size_request(260, -1)

        title = Gtk.Label(label=_("Sync Group"), xalign=0)
        title.add_css_class("heading")
        box.append(title)

        self.status_lbl = Gtk.Label(xalign=0, wrap=True, visible=False)
        self.status_lbl.add_css_class("dimmed")
        self.status_lbl.add_css_class("caption")
        box.append(self.status_lbl)

        self.error_lbl = Gtk.Label(xalign=0, wrap=True, visible=False)
        self.error_lbl.add_css_class("error")
        self.error_lbl.add_css_class("caption")
        box.append(self.error_lbl)

        self.peers_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        box.append(self.peers_box)

        self._bulk_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.select_all_btn = Gtk.Button(label=_("Select All"), hexpand=True)
        self.select_all_btn.add_css_class("flat")
        self.select_all_btn.connect("clicked", self._on_select_all)
        self._bulk_row.append(self.select_all_btn)

        self.select_none_btn = Gtk.Button(label=_("Clear"), hexpand=True)
        self.select_none_btn.add_css_class("flat")
        self.select_none_btn.connect("clicked", self._on_select_none)
        self._bulk_row.append(self.select_none_btn)
        box.append(self._bulk_row)

        self._jitter_header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._jitter_header.append(Gtk.Label(label=_("Random Micro-Delay"), xalign=0, hexpand=True))
        self.jitter_value_lbl = Gtk.Label(label="0 ms")
        self.jitter_value_lbl.add_css_class("dimmed")
        self.jitter_value_lbl.add_css_class("numeric")
        self._jitter_header.append(self.jitter_value_lbl)
        box.append(self._jitter_header)

        self.jitter_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 50, 5)
        self.jitter_scale.set_draw_value(False)
        self.jitter_scale.connect("value-changed", self._on_jitter_changed)
        box.append(self.jitter_scale)

        self._btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.toggle_btn = Gtk.Button(label=_("Start Sync"), hexpand=True, sensitive=False)
        self.toggle_btn.add_css_class("suggested-action")
        self.toggle_btn.connect("clicked", self._on_toggle_sync)
        self._btn_row.append(self.toggle_btn)

        self.pause_btn = Gtk.Button(label=_("Pause"), sensitive=False)
        self.pause_btn.connect("clicked", self._on_toggle_pause)
        self._btn_row.append(self.pause_btn)
        box.append(self._btn_row)

        x11_controls = supports_x11_window_control()
        box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        win_lbl = Gtk.Label(
            label=_("Window Arrangement") if x11_controls else _("Window Controls"),
            xalign=0,
        )
        win_lbl.add_css_class("caption-heading")
        box.append(win_lbl)

        self._arrange_row = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=6,
            visible=x11_controls,
        )
        grid_btn = Gtk.Button(
            label=_("Grid"), hexpand=True, tooltip_text=_("Tile synced windows in a grid")
        )
        grid_btn.connect("clicked", lambda *_: self._arrange("grid"))
        self._arrange_row.append(grid_btn)

        diag_btn = Gtk.Button(
            label=_("Diagonal"), hexpand=True, tooltip_text=_("Cascade synced windows diagonally")
        )
        diag_btn.connect("clicked", lambda *_: self._arrange("diagonal"))
        self._arrange_row.append(diag_btn)
        box.append(self._arrange_row)

        extra_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.pin_btn = Gtk.ToggleButton(
            label=_("Always on Top"),
            hexpand=True,
            visible=x11_controls,
            tooltip_text=_("Pin this Emulator Window above others (X11)"),
        )
        self._pin_handler = self.pin_btn.connect("toggled", self._on_pin_toggled)
        extra_row.append(self.pin_btn)

        boss_btn = Gtk.Button(
            label=_("Boss Key"),
            hexpand=not x11_controls,
            tooltip_text=_(
                "Minimize all synced Emulator Windows (Ctrl+Alt+H; restore via Instance Manager)"
            ),
        )
        boss_btn.connect("clicked", lambda *_: self._trigger_boss_key())
        extra_row.append(boss_btn)
        box.append(extra_row)

        self.set_child(box)
        self.controller.on_peers_changed(self._rebuild_peers)
        self.controller.on_error(self._on_bus_error)
        self.controller.on_status_changed(self._on_status_changed)
        self._rebuild_peers(self.controller.peers)
        self._on_status_changed(self.controller.status)

    def _on_status_changed(self, status: SyncStatus) -> None:
        if status.connection == SyncConnectionState.RECONNECTING:
            self.status_lbl.set_label(_("Reconnecting Sync Group…"))
            self.status_lbl.set_visible(True)
        elif status.connection == SyncConnectionState.CONNECTING:
            self.status_lbl.set_label(_("Connecting to Sync Group…"))
            self.status_lbl.set_visible(True)
        elif status.role == SyncRoleState.MASTER:
            self.status_lbl.set_label(
                _("Master — syncing to {n} follower(s)").format(n=status.follower_count)
            )
            self.status_lbl.set_visible(True)
        elif status.role == SyncRoleState.PAUSED:
            self.status_lbl.set_label(_("Sync paused (Ctrl+Shift+S to resume)"))
            self.status_lbl.set_visible(True)
        elif status.role == SyncRoleState.FOLLOWER:
            self.status_lbl.set_label(_("Follower — receiving synced input"))
            self.status_lbl.set_visible(True)
        else:
            self.status_lbl.set_visible(False)
        self.pause_btn.set_label(_("Resume") if self.controller.paused else _("Pause"))
        self._update_buttons()

    def _on_select_all(self, _btn: Gtk.Button) -> None:
        self.controller.select_all_followers()
        self._rebuild_peers(self.controller.peers)

    def _on_select_none(self, _btn: Gtk.Button) -> None:
        self.controller.clear_followers()
        self._rebuild_peers(self.controller.peers)

    def _arrange(self, mode: str) -> None:
        arrange_fn = getattr(self.controller.window, "arrange_synced_windows", None)
        if callable(arrange_fn):
            arrange_fn(mode)
        else:
            self.controller.request_arrange(mode)
        self.popdown()

    def _on_pin_toggled(self, btn: Gtk.ToggleButton) -> None:
        pin_fn = getattr(self.controller.window, "set_always_on_top", None)
        if callable(pin_fn):
            applied = pin_fn(btn.get_active())
            if applied is False:
                with btn.handler_block(self._pin_handler):
                    btn.set_active(not btn.get_active())

    def _trigger_boss_key(self) -> None:
        boss_fn = getattr(self.controller.window, "trigger_boss_key", None)
        if callable(boss_fn):
            boss_fn()
        else:
            self.controller.request_boss_key(True)
        self.popdown()

    def _on_bus_error(self, message: str) -> None:
        self.error_lbl.set_label(message)
        self.error_lbl.set_visible(bool(message))

    def _update_buttons(self) -> None:
        has_followers = bool(self.controller.selected_followers)
        if self.controller.active and not has_followers:
            self.controller.set_sync_enabled(False)
        self.toggle_btn.set_sensitive(has_followers or self.controller.active)
        self.toggle_btn.set_label(_("Stop Sync") if self.controller.active else _("Start Sync"))
        self.pause_btn.set_sensitive(self.controller.active and has_followers)
        if not self.controller.active:
            self.pause_btn.set_label(_("Pause"))

    def _rebuild_peers(self, peers: list[SyncPeer]) -> None:
        self.error_lbl.set_visible(False)
        while child := self.peers_box.get_first_child():
            self.peers_box.remove(child)
        has_peers = bool(peers)
        self._bulk_row.set_visible(has_peers)
        self._jitter_header.set_visible(has_peers)
        self.jitter_scale.set_visible(has_peers)
        self._btn_row.set_visible(has_peers)
        if not has_peers:
            empty = Gtk.Label(
                label=_(
                    "No other running Android Instances detected. Launch another instance to sync input."
                ),
                xalign=0,
                wrap=True,
            )
            empty.add_css_class("dimmed")
            empty.add_css_class("caption")
            self.peers_box.append(empty)
            self._update_buttons()
            return
        for peer in peers:
            check = Gtk.CheckButton(label=f"{peer.name} (slot {peer.slot})")
            check.set_active(peer.instance_id in self.controller.selected_followers)

            def _on_toggled(btn: Gtk.CheckButton, pid: str = peer.instance_id) -> None:
                self.controller.set_follower_selected(pid, btn.get_active())
                self._update_buttons()

            check.connect("toggled", _on_toggled)
            self.peers_box.append(check)
        self._update_buttons()

    def _on_jitter_changed(self, scale: Gtk.Scale) -> None:
        ms = int(round(scale.get_value()))
        self.controller.set_jitter_ms(ms)
        self.jitter_value_lbl.set_label(f"{ms} ms")

    def _on_toggle_sync(self, _btn: Gtk.Button) -> None:
        if not self.controller.active and not self.controller.selected_followers:
            return
        enabling = not self.controller.active
        self.controller.set_sync_enabled(enabling)
        self._update_buttons()

    def _on_toggle_pause(self, _btn: Gtk.Button) -> None:
        pausing = not self.controller.paused
        self.controller.set_paused(pausing)
        self.pause_btn.set_label(_("Resume") if pausing else _("Pause"))

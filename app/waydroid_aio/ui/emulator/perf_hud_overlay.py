"""Pure-Libadwaita Performance HUD overlay using native `.osd` styling."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from enum import Enum
from typing import Any

from gi.repository import GLib, Gtk

from waydroid_aio.core.log import logger
from waydroid_aio.core.perf_metrics import (
    GuestFpsTracker,
    PerfMetricsCollector,
    format_graphics_label,
    format_present_mode,
    format_renderer_name,
    parse_surfaceflinger_page_flips,
)
from waydroid_aio.ui.a11y import set_accessible_label


class HudMode(str, Enum):
    DETAILED = "detailed"
    COMPACT = "compact"
    HIDDEN = "hidden"


class PerfHudOverlay(Gtk.Box):
    """Click-through floating `.osd` pill displaying guest SurfaceFlinger FPS, CPU%, RAM, and GPU."""

    POLL_INTERVAL_MS = 1000

    def __init__(
        self,
        viewport: Gtk.Widget | None = None,
        *,
        instance_slot: int | None = None,
        initial_mode: HudMode = HudMode.HIDDEN,
        get_adb_client: Callable[[], Any] | None = None,
    ) -> None:
        super().__init__(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=8,
            can_target=False,
            can_focus=False,
            halign=Gtk.Align.START,
            valign=Gtk.Align.START,
            margin_top=10,
            margin_start=10,
            accessible_role=Gtk.AccessibleRole.STATUS,
        )
        self.add_css_class("osd")
        set_accessible_label(self, "Performance HUD")

        slot = instance_slot
        if slot is None:
            try:
                slot = int(os.environ.get("WAYDROID_AIO_SLOT", "0"))
            except ValueError:
                slot = 0

        self._viewport = viewport
        self._get_adb_client = get_adb_client
        self._collector = PerfMetricsCollector(slot=slot)
        self._fps_tracker = GuestFpsTracker()
        self._gpu_text = self._format_graphics_label()

        self._fps: float = 0.0
        self._poll_id: int = 0
        self._sample_task: asyncio.Task[None] | None = None
        self._paused: bool = False
        self._mapped: bool = False

        inner = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=8,
            margin_top=4,
            margin_bottom=4,
            margin_start=10,
            margin_end=10,
        )

        self._fps_label = Gtk.Label(label="-- FPS")
        self._fps_label.add_css_class("caption")
        self._fps_label.add_css_class("numeric")
        inner.append(self._fps_label)

        self._sep1 = Gtk.Separator(orientation=Gtk.Orientation.VERTICAL)
        inner.append(self._sep1)

        self._res_label = Gtk.Label(label="CPU --% · RAM --")
        self._res_label.add_css_class("caption")
        self._res_label.add_css_class("numeric")
        inner.append(self._res_label)

        self._sep2 = Gtk.Separator(orientation=Gtk.Orientation.VERTICAL)
        inner.append(self._sep2)

        self._gpu_label = Gtk.Label(label=self._gpu_text)
        self._gpu_label.add_css_class("caption")
        inner.append(self._gpu_label)

        self.append(inner)

        self._mode: HudMode = initial_mode
        self.set_mode(initial_mode)
        self.connect("map", self._on_map)
        self.connect("unmap", self._on_unmap)

    def _on_map(self, *_args) -> None:
        self._mapped = True
        self.refresh_graphics_state()
        self._sync_timers_to_mode()

    def _on_unmap(self, *_args) -> None:
        self._mapped = False
        self._stop_poll()

    @property
    def paused(self) -> bool:
        return self._paused

    def set_paused(self, paused: bool) -> None:
        """Pause or resume HUD polling (e.g. on focus loss, minimize, or Boss Key)."""
        target = bool(paused)
        if self._paused == target:
            return
        self._paused = target
        self._sync_timers_to_mode()

    @staticmethod
    def _format_renderer_name(widget: Gtk.Widget | None) -> str | None:
        return format_renderer_name(widget)

    @staticmethod
    def _format_present_mode() -> str:
        return format_present_mode()

    def _format_graphics_label(self) -> str:
        return format_graphics_label(
            self._collector.detect_gpu_driver(),
            viewport=self._viewport,
            widget=self,
        )

    def refresh_graphics_state(self) -> None:
        self._gpu_text = self._format_graphics_label()
        self._gpu_label.set_label(self._gpu_text)

    def start(self) -> None:
        """Start only the timers needed for the active HudMode (zero timers when HIDDEN)."""
        self._sync_timers_to_mode()

    def stop(self) -> None:
        self._stop_poll()

    def _start_poll(self) -> None:
        if not self._poll_id:
            self._fps_tracker.reset()
            self._collector.reset()
            self._poll_id = GLib.timeout_add(self.POLL_INTERVAL_MS, self._on_poll)

    def _stop_poll(self) -> None:
        if self._poll_id:
            GLib.source_remove(self._poll_id)
            self._poll_id = 0
        if self._sample_task is not None and not self._sample_task.done():
            self._sample_task.cancel()
        self._sample_task = None
        self._fps_tracker.reset()
        self._collector.reset()

    def _sync_timers_to_mode(self) -> None:
        if (
            self._mode == HudMode.HIDDEN
            or self._paused
            or (self.get_root() is not None and not self._mapped)
        ):
            self._stop_poll()
        else:
            self._start_poll()

    def _on_poll(self) -> bool:
        if self._mode == HudMode.HIDDEN or self._paused:
            self._poll_id = 0
            return GLib.SOURCE_REMOVE
        if self._sample_task is None or self._sample_task.done():
            self._sample_task = asyncio.create_task(self._sample_async())
        return GLib.SOURCE_CONTINUE

    async def _poll_guest_fps(self) -> float | None:
        if self._get_adb_client is None:
            return None
        adb = self._get_adb_client()
        if adb is None:
            return None
        # Defensively unwrap ScrcpyAdbTransport or similar wrappers exposing .client
        if not hasattr(adb, "device_command") and hasattr(adb, "client"):
            adb = adb.client
        if adb is None or not getattr(adb, "serial", None) or not hasattr(adb, "device_command"):
            return None
        try:
            raw = await adb.device_command(
                "shell", "service", "call", "SurfaceFlinger", "1013", timeout=2
            )
            flips = parse_surfaceflinger_page_flips(
                raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
            )
            if flips is not None:
                return self._fps_tracker.update(flips)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("Guest FPS poll failed: %s", exc)
            return None
        return None

    async def _sample_async(self) -> None:
        if self._mode == HudMode.HIDDEN:
            return
        fps = await self._poll_guest_fps()
        if fps is not None and self._mode != HudMode.HIDDEN:
            self._fps = fps
            self._fps_label.set_label(f"{self._fps:.0f} FPS")

        if self._mode != HudMode.DETAILED:
            return
        try:
            snap = await asyncio.to_thread(self._collector.sample)
        except Exception:
            return
        if self._mode != HudMode.DETAILED:
            return
        cpu_str = f"{snap.cpu_percent:.0f}%"
        if snap.ram_mb >= 1024.0:
            ram_str = f"{snap.ram_mb / 1024.0:.2f}G"
        elif snap.ram_mb > 0.0:
            ram_str = f"{snap.ram_mb:.0f}M"
        else:
            ram_str = "--"
        self._res_label.set_label(f"CPU {cpu_str} · {ram_str}")

    @property
    def mode(self) -> HudMode:
        return self._mode

    def set_mode(self, mode: HudMode) -> None:
        self._mode = mode
        if mode == HudMode.HIDDEN:
            self.set_visible(False)
            self._sync_timers_to_mode()
            return
        self.set_visible(True)
        detailed = mode == HudMode.DETAILED
        self._sep1.set_visible(detailed)
        self._res_label.set_visible(detailed)
        self._sep2.set_visible(detailed)
        self._gpu_label.set_visible(detailed)
        self._sync_timers_to_mode()

    def cycle_mode(self) -> HudMode:
        order = (HudMode.DETAILED, HudMode.COMPACT, HudMode.HIDDEN)
        next_mode = order[(order.index(self._mode) + 1) % len(order)]
        self.set_mode(next_mode)
        return next_mode

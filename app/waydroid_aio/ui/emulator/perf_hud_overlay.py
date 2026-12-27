"""Pure-Libadwaita Performance HUD overlay using native `.osd` styling."""

from __future__ import annotations

import asyncio
import os
import time
from enum import Enum

from gi.repository import GLib, Gtk

from waydroid_aio.core.perf_metrics import (
    PerfMetricsCollector,
    format_graphics_label,
    format_present_mode,
    format_renderer_name,
)


class HudMode(str, Enum):
    DETAILED = "detailed"
    COMPACT = "compact"
    HIDDEN = "hidden"


class PerfHudOverlay(Gtk.Box):
    """Click-through floating `.osd` pill displaying FPS, CPU%, RAM, and GPU/Offload status."""

    POLL_INTERVAL_MS = 1500

    def __init__(
        self,
        viewport: Gtk.Widget | None = None,
        *,
        instance_slot: int | None = None,
        initial_mode: HudMode = HudMode.HIDDEN,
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
        )
        self.add_css_class("osd")

        slot = instance_slot
        if slot is None:
            try:
                slot = int(os.environ.get("WAYDROID_AIO_SLOT", "0"))
            except ValueError:
                slot = 0

        self._viewport = viewport
        self._collector = PerfMetricsCollector(slot=slot)
        self._gpu_text = self._format_graphics_label()

        self._frame_count: int = 0
        self._fps_window_start: float = time.monotonic()
        self._fps: float = 0.0
        self._tick_id: int = 0
        self._poll_id: int = 0
        self._sample_task: asyncio.Task[None] | None = None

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

        self._sep1 = Gtk.Label(label="|")
        self._sep1.add_css_class("dimmed")
        inner.append(self._sep1)

        self._res_label = Gtk.Label(label="CPU --% · RAM --")
        self._res_label.add_css_class("caption")
        self._res_label.add_css_class("numeric")
        inner.append(self._res_label)

        self._sep2 = Gtk.Label(label="|")
        self._sep2.add_css_class("dimmed")
        inner.append(self._sep2)

        self._gpu_label = Gtk.Label(label=self._gpu_text)
        self._gpu_label.add_css_class("caption")
        inner.append(self._gpu_label)

        self.append(inner)

        self._mode: HudMode = initial_mode
        self.set_mode(initial_mode)
        self.connect("map", lambda *_: self.refresh_graphics_state())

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
        """Start only the callbacks/timers needed for the active HudMode."""
        self._sync_timers_to_mode()

    def stop(self) -> None:
        self._stop_tick()
        self._stop_poll()

    def _start_tick(self) -> None:
        if self._viewport is not None and not self._tick_id:
            self._frame_count = 0
            self._fps_window_start = time.monotonic()
            self._tick_id = self._viewport.add_tick_callback(self._on_frame_tick)

    def _stop_tick(self) -> None:
        if self._viewport is not None and self._tick_id:
            self._viewport.remove_tick_callback(self._tick_id)
            self._tick_id = 0

    def _start_poll(self) -> None:
        if not self._poll_id:
            self._poll_id = GLib.timeout_add(self.POLL_INTERVAL_MS, self._on_poll)

    def _stop_poll(self) -> None:
        if self._poll_id:
            GLib.source_remove(self._poll_id)
            self._poll_id = 0
        if self._sample_task is not None and not self._sample_task.done():
            self._sample_task.cancel()
        self._sample_task = None

    def _sync_timers_to_mode(self) -> None:
        if self._mode == HudMode.HIDDEN:
            self._stop_tick()
            self._stop_poll()
        elif self._mode == HudMode.COMPACT:
            self._start_tick()
            self._stop_poll()
        else:
            self._start_tick()
            self._start_poll()

    def _on_frame_tick(self, _widget, _frame_clock) -> bool:
        self._frame_count += 1
        now = time.monotonic()
        elapsed = now - self._fps_window_start
        if elapsed >= 1.0:
            self._fps = self._frame_count / elapsed
            self._frame_count = 0
            self._fps_window_start = now
            self._fps_label.set_label(f"{self._fps:.0f} FPS")
        return GLib.SOURCE_CONTINUE

    def _on_poll(self) -> bool:
        if self._mode != HudMode.DETAILED:
            return GLib.SOURCE_REMOVE
        if self._sample_task is None or self._sample_task.done():
            self._sample_task = asyncio.create_task(self._sample_async())
        return GLib.SOURCE_CONTINUE

    async def _sample_async(self) -> None:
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

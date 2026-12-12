"""Pure-Libadwaita Performance HUD overlay using native `.osd` styling."""

from __future__ import annotations

import os
import time
from enum import Enum

from gi.repository import GLib, Gtk

from waydroid_aio.core.perf_metrics import PerfMetricsCollector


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
        self._sep1.add_css_class("dim-label")
        inner.append(self._sep1)

        self._res_label = Gtk.Label(label="CPU --% · RAM --")
        self._res_label.add_css_class("caption")
        self._res_label.add_css_class("numeric")
        inner.append(self._res_label)

        self._sep2 = Gtk.Label(label="|")
        self._sep2.add_css_class("dim-label")
        inner.append(self._sep2)

        self._gpu_label = Gtk.Label(label=self._gpu_text)
        self._gpu_label.add_css_class("caption")
        inner.append(self._gpu_label)

        self.append(inner)

        self._mode: HudMode = initial_mode
        self.set_mode(initial_mode)
        self.connect("map", lambda *_: self.refresh_graphics_state())
        self.start()

    @staticmethod
    def _format_renderer_name(widget: Gtk.Widget | None) -> str | None:
        if widget is not None and hasattr(widget, "get_root"):
            root = widget.get_root()
            if root is not None and hasattr(root, "get_renderer"):
                renderer = root.get_renderer()
                if renderer is not None:
                    gtype_name = renderer.__gtype__.name.lower()
                    if "vulkan" in gtype_name:
                        return "Vulkan"
                    if "gl" in gtype_name:
                        return "OpenGL"
                    if "cairo" in gtype_name:
                        return "Cairo"
        env_renderer = (
            os.environ.get("GSK_RENDERER")
            or os.environ.get("WAYDROID_AIO_ACTIVE_RENDERER")
            or ""
        ).strip().lower()
        if env_renderer == "vulkan":
            return "Vulkan"
        if env_renderer in ("gl", "ngl", "opengl"):
            return "OpenGL"
        if env_renderer == "cairo":
            return "Cairo"
        return None

    @staticmethod
    def _format_present_mode() -> str:
        present = (
            os.environ.get("MESA_VK_WSI_PRESENT_MODE")
            or os.environ.get("WAYDROID_AIO_ACTIVE_PRESENT_MODE")
            or "auto"
        ).strip().lower()
        labels = {
            "mailbox": "Mailbox",
            "fifo": "VSync",
            "immediate": "No VSync",
            "auto": "Auto",
        }
        return labels.get(present, present.capitalize())

    def _format_graphics_label(self) -> str:
        parts = [self._collector.detect_gpu_driver()]
        renderer = self._format_renderer_name(self._viewport or self)
        if renderer:
            parts.append(renderer)
        parts.append(self._format_present_mode())
        if self._viewport is not None and hasattr(self._viewport, "offload_enabled"):
            offload_active = bool(self._viewport.offload_enabled)
        else:
            offload_active = bool(getattr(self._viewport, "can_offload", False))
        parts.append("Offload" if offload_active else "Composited")
        return " · ".join(parts)

    def refresh_graphics_state(self) -> None:
        self._gpu_text = self._format_graphics_label()
        self._gpu_label.set_label(self._gpu_text)

    def start(self) -> None:
        if self._viewport is not None and not self._tick_id:
            self._tick_id = self._viewport.add_tick_callback(self._on_frame_tick)
        if not self._poll_id:
            self._poll_id = GLib.timeout_add(self.POLL_INTERVAL_MS, self._on_poll)

    def stop(self) -> None:
        if self._viewport is not None and self._tick_id:
            self._viewport.remove_tick_callback(self._tick_id)
            self._tick_id = 0
        if self._poll_id:
            GLib.source_remove(self._poll_id)
            self._poll_id = 0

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
        if self._mode == HudMode.HIDDEN:
            return GLib.SOURCE_CONTINUE
        snap = self._collector.sample()
        cpu_str = f"{snap.cpu_percent:.0f}%"
        if snap.ram_mb >= 1024.0:
            ram_str = f"{snap.ram_mb / 1024.0:.2f}G"
        elif snap.ram_mb > 0.0:
            ram_str = f"{snap.ram_mb:.0f}M"
        else:
            ram_str = "--"
        self._res_label.set_label(f"CPU {cpu_str} · {ram_str}")
        return GLib.SOURCE_CONTINUE

    @property
    def mode(self) -> HudMode:
        return self._mode

    def set_mode(self, mode: HudMode) -> None:
        self._mode = mode
        if mode == HudMode.HIDDEN:
            self.set_visible(False)
            return
        self.set_visible(True)
        detailed = mode == HudMode.DETAILED
        self._sep1.set_visible(detailed)
        self._res_label.set_visible(detailed)
        self._sep2.set_visible(detailed)
        self._gpu_label.set_visible(detailed)

    def cycle_mode(self) -> HudMode:
        order = (HudMode.DETAILED, HudMode.COMPACT, HudMode.HIDDEN)
        next_mode = order[(order.index(self._mode) + 1) % len(order)]
        self.set_mode(next_mode)
        return next_mode

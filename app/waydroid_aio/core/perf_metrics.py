"""Headless per-instance cgroup v2 CPU/RAM and GPU driver collector (zero GTK)."""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_PARCEL_HEX_RE = re.compile(r"Parcel\(\s*([0-9a-fA-F]{8})")


def parse_surfaceflinger_page_flips(raw_output: str) -> int | None:
    """Parse Android `service call SurfaceFlinger 1013` parcel output into an integer flip count."""
    if not raw_output:
        return None
    match = _PARCEL_HEX_RE.search(raw_output)
    if not match:
        return None
    try:
        return int(match.group(1), 16)
    except ValueError:
        return None


class GuestFpsTracker:
    """Computes guest Android FPS from consecutive SurfaceFlinger page-flip samples."""

    def __init__(self) -> None:
        self._last_flips: int | None = None
        self._last_ts: float | None = None

    def reset(self) -> None:
        self._last_flips = None
        self._last_ts = None

    def update(self, page_flips: int, now: float | None = None) -> float | None:
        ts = time.monotonic() if now is None else float(now)
        if self._last_flips is None or self._last_ts is None:
            self._last_flips = page_flips
            self._last_ts = ts
            return None
        dt = ts - self._last_ts
        delta = page_flips - self._last_flips
        self._last_flips = page_flips
        self._last_ts = ts
        if dt <= 0.05 or delta < 0:
            return None
        return float(delta) / dt


def format_renderer_name(widget: Any = None) -> str | None:
    """Resolve the active GSK renderer label from a widget or environment."""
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
        (os.environ.get("GSK_RENDERER") or os.environ.get("WAYDROID_AIO_ACTIVE_RENDERER") or "")
        .strip()
        .lower()
    )
    if env_renderer == "vulkan":
        return "Vulkan"
    if env_renderer in ("gl", "ngl", "opengl"):
        return "OpenGL"
    if env_renderer == "cairo":
        return "Cairo"
    return None


def format_present_mode() -> str:
    """Resolve the active Vulkan/WSI present mode label from environment."""
    present = (
        (
            os.environ.get("MESA_VK_WSI_PRESENT_MODE")
            or os.environ.get("WAYDROID_AIO_ACTIVE_PRESENT_MODE")
            or "auto"
        )
        .strip()
        .lower()
    )
    labels = {
        "mailbox": "Mailbox",
        "fifo": "VSync",
        "immediate": "No VSync",
        "auto": "Auto",
    }
    return labels.get(present, present.capitalize())


def format_graphics_label(
    gpu_driver: str,
    *,
    viewport: Any = None,
    widget: Any = None,
) -> str:
    """Build the Performance HUD graphics status summary string."""
    parts = [gpu_driver]
    renderer = format_renderer_name(viewport or widget)
    if renderer:
        parts.append(renderer)
    parts.append(format_present_mode())
    if viewport is not None and hasattr(viewport, "offload_enabled"):
        offload_active = bool(viewport.offload_enabled)
    else:
        offload_active = bool(getattr(viewport, "can_offload", False))
    parts.append("Offload" if offload_active else "Composited")
    return " · ".join(parts)


@dataclass(frozen=True)
class PerfSnapshot:
    """Point-in-time performance sample for a single Android Instance."""

    cpu_percent: float
    ram_mb: float
    gpu_driver: str


class PerfMetricsCollector:
    """Reads CPU%, RAM (MB), and DRM render node driver without root privileges."""

    def __init__(self, slot: int = 0):
        self.slot = int(slot)
        self._last_usage_usec: int | None = None
        self._last_ts: float | None = None
        self._cgroup_dir: Path | None = None
        self._gpu_driver: str | None = None

    def reset(self) -> None:
        """Reset CPU delta tracking so resuming after pause produces no spike."""
        self._last_usage_usec = None
        self._last_ts = None

    def _find_cgroup_dir(self) -> Path | None:
        if self._cgroup_dir is not None and self._cgroup_dir.is_dir():
            return self._cgroup_dir
        root = Path("/sys/fs/cgroup")
        if not root.is_dir():
            return None
        lxc_name = f"waydroid-slot{self.slot}"
        candidates: list[Path] = [
            root / f"lxc.payload.{lxc_name}",
            root / "lxc" / lxc_name,
        ]
        if self.slot == 0:
            candidates.extend(
                (
                    root / "lxc.payload.waydroid",
                    root / "lxc" / "waydroid",
                )
            )
        for path in candidates:
            if path.is_dir() and (path / "memory.current").is_file():
                self._cgroup_dir = path
                return path
        return None

    def detect_gpu_driver(self) -> str:
        """Detect the host DRM render node vendor/driver without root."""
        if self._gpu_driver is not None:
            return self._gpu_driver
        gpu_label = "Software / Unknown"
        try:
            render_nodes = sorted(Path("/dev/dri").glob("renderD*"))
            for node in render_nodes:
                vendor_file = Path("/sys/class/drm") / node.name / "device" / "vendor"
                vendor = (
                    vendor_file.read_text(encoding="utf-8").strip().lower()
                    if vendor_file.is_file()
                    else ""
                )
                if vendor == "0x1002":
                    gpu_label = f"AMD RADV ({node.name})"
                    break
                if vendor == "0x8086":
                    gpu_label = f"Intel ({node.name})"
                elif vendor == "0x10de":
                    gpu_label = f"NVIDIA ({node.name})"
                else:
                    gpu_label = node.name
        except Exception:
            pass
        self._gpu_driver = gpu_label
        return gpu_label

    def sample(self) -> PerfSnapshot:
        """Sample current cgroup v2 CPU/RAM usage and GPU driver."""
        cpu_pct = 0.0
        ram_mb = 0.0
        cg = self._find_cgroup_dir()
        if cg is not None:
            try:
                mem_bytes = int((cg / "memory.current").read_text(encoding="utf-8").strip())
                ram_mb = max(0.0, mem_bytes / (1024.0 * 1024.0))
            except Exception:
                ram_mb = 0.0

            try:
                stat_text = (cg / "cpu.stat").read_text(encoding="utf-8")
                usage_usec: int | None = None
                for line in stat_text.splitlines():
                    if line.startswith("usage_usec "):
                        usage_usec = int(line.split()[1])
                        break
                now = time.monotonic()
                if usage_usec is not None:
                    if self._last_usage_usec is not None and self._last_ts is not None:
                        dt = now - self._last_ts
                        if dt > 0.05:
                            delta_usec = max(0, usage_usec - self._last_usage_usec)
                            cpu_pct = (delta_usec / (dt * 1_000_000.0)) * 100.0
                    self._last_usage_usec = usage_usec
                    self._last_ts = now
            except Exception:
                cpu_pct = 0.0

        return PerfSnapshot(
            cpu_percent=float(cpu_pct),
            ram_mb=float(ram_mb),
            gpu_driver=self.detect_gpu_driver(),
        )

"""Headless display resolution presets and validation bounds (zero GTK/GLib)."""

from __future__ import annotations

from dataclasses import dataclass

DISPLAY_WIDTH_BOUNDS: tuple[int, int] = (360, 3840)
DISPLAY_HEIGHT_BOUNDS: tuple[int, int] = (360, 3840)
DISPLAY_DPI_BOUNDS: tuple[int, int] = (120, 640)


@dataclass(frozen=True, slots=True)
class DisplayPreset:
    """One named display resolution and density preset."""

    label: str
    width: int
    height: int
    dpi: int
    category: str = "Standard"


DISPLAY_PRESET_SPECS: tuple[DisplayPreset, ...] = (
    DisplayPreset("Landscape 1080p (1920×1080 · 240 dpi)", 1920, 1080, 240, "Landscape"),
    DisplayPreset("Landscape 720p (1280×720 · 160 dpi)", 1280, 720, 160, "Landscape"),
    DisplayPreset("Landscape 1440p (2560×1440 · 320 dpi)", 2560, 1440, 320, "Landscape"),
    DisplayPreset("Portrait Phone (1080×1920 · 320 dpi)", 1080, 1920, 320, "Portrait"),
    DisplayPreset("Tablet 16:10 (1600×1000 · 240 dpi)", 1600, 1000, 240, "Tablet"),
    DisplayPreset("Ultrawide 21:9 (2560×1080 · 280 dpi)", 2560, 1080, 280, "Ultrawide"),
)

# Backwards-compatible tuple list: (label, width, height, dpi)
DISPLAY_PRESETS: list[tuple[str, int, int, int]] = [
    (p.label, p.width, p.height, p.dpi) for p in DISPLAY_PRESET_SPECS
]


def clamp_display_mode(width: int, height: int, dpi: int) -> tuple[int, int, int]:
    """Clamp `(width, height, dpi)` to supported Android Instance display bounds."""
    w = max(DISPLAY_WIDTH_BOUNDS[0], min(DISPLAY_WIDTH_BOUNDS[1], int(width)))
    h = max(DISPLAY_HEIGHT_BOUNDS[0], min(DISPLAY_HEIGHT_BOUNDS[1], int(height)))
    d = max(DISPLAY_DPI_BOUNDS[0], min(DISPLAY_DPI_BOUNDS[1], int(dpi)))
    return w, h, d


def match_display_preset(width: int, height: int, dpi: int) -> int | None:
    """Return index into `DISPLAY_PRESET_SPECS` matching `(width, height, dpi)`, or None."""
    for idx, preset in enumerate(DISPLAY_PRESET_SPECS):
        if (preset.width, preset.height, preset.dpi) == (int(width), int(height), int(dpi)):
            return idx
    return None

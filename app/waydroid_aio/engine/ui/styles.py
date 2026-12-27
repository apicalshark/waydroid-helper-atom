#!/usr/bin/env python3
"""Minimal transparent overlay CSS manager with explicit provider cleanup."""

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")

from gi.repository import Gdk, Gtk

# Transparent window/canvas styling only (notifications use native Libadwaita Adw.Toast / .osd)
CSS_TRANSPARENT = """
#transparent-window {
    background-color: rgba(0, 0, 0, 0);
}
#mapping-widget {
    background-color: rgba(0, 0, 0, 0);
}
"""


class StyleManager:
    """Scoped CSS provider for transparent mapping overlays with explicit cleanup."""

    def __init__(self, display: Gdk.Display):
        self.display = display
        self.provider: Gtk.CssProvider | None = None
        self.setup_styles()

    def setup_styles(self):
        self.provider = Gtk.CssProvider.new()
        self.provider.load_from_data(CSS_TRANSPARENT.encode())

        if self.display:
            Gtk.StyleContext.add_provider_for_display(
                self.display, self.provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
            )
        else:
            raise ValueError("Failed to get display")

    def add_custom_style(self, css_content: str):
        if self.provider:
            current_css = CSS_TRANSPARENT + "\n" + css_content
            self.provider.load_from_data(current_css.encode())

    def cleanup(self) -> None:
        if self.provider is not None and self.display is not None:
            Gtk.StyleContext.remove_provider_for_display(self.display, self.provider)
            self.provider = None

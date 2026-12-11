# 0006. GTK4 Dual-Chrome BlueStacks Frontend with Launcher-First Entrypoint

We will build the BlueStacks-replica frontend directly on **GTK4 + Libadwaita** inside our bundled `waydroid-helper`, using a **Launcher-first `Instance Manager`** entrypoint and a **dual-theme chrome** (BlueStacks 5 dark vertical-sidebar layout by default, switchable to native GNOME Adwaita compact layout) driven by a shared `Gio.Action` layer.

## Considered Options

- **Web/Electron/Tauri or Qt shell**: Rejected because `EmulatorViewport` relies on `Casilda.Compositor` wrapped in `Gtk.GraphicsOffload` for zero-copy Wayland DMA-BUF rendering on GNOME/AMD; replacing GTK4 would break zero-copy compositing and bloat the AppImage.
- **Direct-to-EmulatorWindow entrypoint**: Rejected because a Launcher-first `Instance Manager` lets users inspect/configure instances, manage extensions, or batch-start multiple instances with zero `pkexec` prompt until an instance is actually booted.
- **Single hardcoded BlueStacks theme**: Rejected in favor of a CSS + layout toggle so users can fall back to native GNOME Adwaita appearance without duplicating controller logic.

## Consequences

- All toolbar and sidebar controls must bind to a unified `Gio.SimpleActionGroup` (`emulator.*`) rather than directly wiring UI widgets to callbacks.
- Direct-launch desktop shortcuts remain supported via `--instance <id>` CLI bypass.

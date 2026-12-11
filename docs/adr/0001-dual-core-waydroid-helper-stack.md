# 0001. Adopt Dual-Core Stack (Waydroid-AppImage + Waydroid Helper)

We adopt **Waydroid-AppImage** (runtime/container) plus **Waydroid Helper** (GUI, embedded Casilda window, keymapper, and input recorder) as our core stack, dropping **Phantom (Rust)**, external nested compositors (`cage`/`weston`), and host input tools (`ydotool`/`dotool`).

## Considered Options

- **Three-core stack (`Waydroid-AppImage` + `Waydroid Helper` + `Phantom` + `cage`/`weston`)**: Rejected because `Waydroid Helper` already provides an embedded Wayland compositor (`Casilda`) with a co-located GTK4 overlay and ADB/scrcpy touch injection + input recording, whereas `Phantom` targets fullscreen Waydroid, cannot render its cursor overlay on GNOME, and cannot start its privileged daemon from an AppImage or via `pkexec`.
- **Dual-core stack (`Waydroid-AppImage` + `Waydroid Helper`)**: Selected because both projects share the `quick-sharun` + `uruntime` packaging model, natively support GNOME Wayland without overlay drift, and avoid extra `uinput`/`evdev` root daemons.

## Consequences

- GNOME Wayland single-window rendering, key mapping, gamepad support, and macro recording are available without maintaining a separate Rust input daemon.
- Remaining feature gaps to build or patch are narrowed to host-bridge orchestration, XAPK / drag-and-drop installation, and (if desired) portable data paths or multi-instance isolation.

# Waydroid AIO Desktop

A desktop-integrated Android gaming and app environment for Linux Wayland hosts, designed to deliver a single-window, portable experience without full system-level Waydroid installation.

## Language

**Host Bridge**:
The minimal, explicit set of privileged operations required on the Linux host to boot and network an **Android Instance** (kernel binder access, container lifecycle, and system D-Bus policy).
_Avoid_: Root daemon, system install, polkit hack

**Android Instance**:
An isolated Android runtime environment with its own system image, user data, and configuration, stored inside an **Instance Root**.
_Avoid_: VM, emulator, container (when referring to the user-facing Android environment)

**Instance Root**:
The self-contained directory on a POSIX-compliant Linux filesystem that holds an **Android Instance**'s overlays, user data, LXC configuration, and **Input Profile**s, defaulting to an isolated user directory with an optional portable override.
_Avoid_: Data dir, var dir, work dir

**Base Image Pool**:
The shared read-only collection of Android system and vendor images referenced by default across **Android Instance**s, overridable per instance when a different Android build is needed.
_Avoid_: Shared ROM, global images

**Emulator Window**:
The single desktop window that hosts an **Android Instance** display together with its toolbar, input mapping overlay, and file drop targets.
_Avoid_: Kiosk window, nested compositor, game window

**Input Profile**:
A per-app mapping of desktop keyboard, mouse, and gamepad inputs—plus recorded input sequences—onto Android touch and key events inside the **Emulator Window**.
_Avoid_: Keybind, config, macro script

**App Package**:
An installable Android application archive (standard APK, split APK bundle, or XAPK with OBB data) installed into an **Android Instance**.
_Avoid_: APK (when referring broadly to both APK and XAPK)

**Instance Manager**:
The primary launcher window that lists all **Android Instance**s, manages their lifecycle, **Base Image Pool** overrides, and extensions, and spawns **Emulator Window**s.
_Avoid_: Home dashboard, main menu, control panel

**Sync Group**:
A user-selected set of running **Emulator Window**s where input events performed in the primary window are mirrored in real time to follower windows.
_Avoid_: Input broadcast, macro sync

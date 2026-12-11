# 0005. Include XAPK Drag-and-Drop and Concurrent Multi-Instance in Phase 1 Blueprint

Phase 1 architecture will plan for the full BlueStacks feature set: unified `AIO.AppImage`, native XAPK/split-APK drag-and-drop inside `EmulatorWindow`, and concurrent multi-instance isolation (per-instance LXC container name, private `binderfs` mount, dedicated bridge/subnet `waydroid<N>`, and namespaced D-Bus service `id.waydro.Container.<id>`).

## Considered Options

- **Profile-switching only (one active instance at a time)**: Rejected because the user requires true concurrent dual/multi-instance gameplay.
- **Full concurrent multi-instance from Phase 1**: Selected, accepting a higher upstream patch surface in `waydroid` (`tools/config`, `lxc.py`, `waydroid-net.sh`, D-Bus container service) and `waydroid-helper` (`sdk.py`, `EmulatorWindow`).

## Consequences

- The single host D-Bus policy file (`/etc/dbus-1/system.d/id.waydro.Container.conf`) must authorize wildcard/prefix ownership for `id.waydro.Container.*` so each instance can run its own container service without adding extra host files.
- Implementation milestones in `PLAN.md` must still sequence single-instance bring-up before enabling concurrent instance #2 so debugging stays tractable.

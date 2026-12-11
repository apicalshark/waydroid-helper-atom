# 0003. Isolated User Instance Root with Optional Portable Override

All runtime state (Android images, LXC config, overlays, Android `/data`, and `waydroid-helper` profiles) will default to an isolated user directory (`~/.local/share/waydroid-aio/`) instead of `/var/lib/waydroid`, with an optional override to a sibling `.portable` directory or `WAYDROID_AIO_HOME` after verifying a POSIX-compliant, exec-capable Linux filesystem (`ext4`/`btrfs`/`xfs`).

## Considered Options

- **Upstream default paths (`/var/lib/waydroid` + `~/.local/share/waydroid`)**: Rejected because it collides with any package-manager-installed Waydroid on the host.
- **Forced sibling portable directory**: Rejected because LXC and overlayfs fail on non-POSIX filesystems (NTFS/exFAT) or `noexec` mounts, and users often run AppImages from `~/Downloads`.
- **Isolated user default + optional portable override**: Selected to prevent host conflicts while keeping full portability opt-in and validated at startup.

## Consequences

- Requires targeted path-relocation patches in bundled `waydroid` (`tools/config`, `lxc.py`) and `waydroid-helper` (`sdk.py`, `waydroid-cli`) so all components read from the resolved `Instance Root`.
- Startup must pre-check that the resolved `Instance Root` resides on a supported POSIX filesystem and is not on a user-only FUSE mount inaccessible to root.

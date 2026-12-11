# 0004. Single-Elevation Host Bridge Without Persistent Host Services

We will coordinate all startup privileged actions (kernel binder verification, one-time `/etc/dbus-1/system.d/id.waydro.Container.conf` sync, and `waydroid container start`) through a single `pkexec` invocation in a bundled `waydroid-aio-bridge` script, without installing persistent host `systemd` units or passwordless `polkit` rules.

## Considered Options

- **Install host systemd + polkit rules (passwordless launch)**: Rejected to keep host footprint strictly minimal (only the single D-Bus policy file required by system D-Bus).
- **Keep upstream separate elevation prompts**: Rejected because it triggers multiple consecutive `pkexec` dialogs on first run and assumes host-installed helper services.
- **Single-elevation `waydroid-aio-bridge`**: Selected to balance BlueStacks-like one-prompt startup UX with near-zero host modification.

## Consequences

- Users enter their password at most once per container boot, plus on-demand when installing privileged extensions (Magisk, MicroG, `libndk`).
- Host-side `waydroid-mount.service` for dynamic shared folders is omitted in MVP; file transfer relies on `adb push`/drag-and-drop or static bind mounts configured at container start.

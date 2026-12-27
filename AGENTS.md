# AGENTS.md

Engineering guide for AI coding agents and contributors working in **Waydroid AIO Desktop**.

## Canonical Terminology & ADRs

Read [GLOSSARY.md](./GLOSSARY.md) before naming new modules, classes, UI copy, or docs. Use the canonical domain terms (`Host Bridge`, `Android Instance`, `Instance Root`, `Base Image Pool`, `Emulator Window`, `Input Profile`, `App Package`, `Instance Manager`, `Sync Group`).

Key architectural decisions are recorded in [docs/adr/](./docs/adr/) (`0001`–`0007`). **ADR-0007** supersedes ADR-0006 and defines the current first-party `app/` (`waydroid_aio`) architecture and cached base-`AppDir` build pipeline.

## Repository Layout

- `app/` — First-party Meson project (`waydroid_aio`, App ID `io.github.waydroid_aio.Desktop`)
  - `app/waydroid_aio/core/` — Headless domain & service layer (`host`, `instance_store`, `instance_service`, `bridge_client`, `adb_client`, `xapk_service`, `media_service`, `gsf_service`, `perf_metrics`, `sync_bus`, `extensions/`)
  - `app/waydroid_aio/engine/` — Embedded `Casilda` Wayland viewport, `scrcpy` control client, keyboard/mouse mapping, macro recorder, and `libmanette` gamepad support
  - `app/waydroid_aio/ui/` — Pure Libadwaita UI (`manager/` for `InstanceManagerWindow`, `emulator/` for `EmulatorWindow`)
  - `app/data/` — GSettings schema, GResource XML, icons, gamepad SVGs, `devices.json`
  - `app/subprojects/` — Meson wraps for `casilda` and `libmanette`
- `runtime/` — `AppRun` (env/FS guard & CLI router), `waydroid-aio-bridge` (privileged `Host Bridge`), `waydroid-aio-xapk` (APK/APKS/APKM/XAPK installer), `dbus/id.waydro.Container.conf`
- `patches/waydroid/` — `01`–`07` patches applied to `/usr/lib/waydroid` during packaging
- `packaging/` — `make-aio-appimage.sh` (cached base-`AppDir` + incremental repack), `fakeroot-wrap.c`, `waydroid-aio.desktop`
- `docker/` — `Dockerfile.arch-builder` and `build-in-docker.sh`
- `tests/` — Pytest suite + `test-fs-guard.sh`

## Non-Negotiable Architectural Invariants

1. **Zero GTK/GLib in `core/`**: Every module under `app/waydroid_aio/core/` must remain strictly headless (no `gi`, `Gtk`, `Adw`, `GLib`, or `waydroid_helper` imports). Enforced by `tests/test-core-layer.py`.
2. **Pure Libadwaita / GNOME HIG in `ui/`**: Use standard Libadwaita widgets (`Adw.ApplicationWindow`, `Adw.HeaderBar`, `Adw.ViewStack`, `Adw.PreferencesGroup`, `Adw.Dialog`, `Adw.ToastOverlay`). Do **not** add custom CSS color/chrome overrides or `vte4` dependencies. Enforced by `tests/test-ui-adwaita-guard.py`.
3. **No Legacy Upstream Coupling**: Packaging and runtime must have zero dependency on `research/` clones, `waydroid-helper`, `phantom`, `cage`, `weston`, or `ydotool`.
4. **Minimal Host Boundary**: Keep all privileged operations inside `runtime/waydroid-aio-bridge` invoked via a single `pkexec` elevation. Never install host systemd units or passwordless polkit rules.
5. **Multi-Instance Isolation**: Each `Android Instance` slot `N` maps to:
   - D-Bus: `id.waydro.Container` (slot 0) / `id.waydro.Container.slotN`
   - LXC: `waydroid-slotN` under `<InstanceRoot>/lxc`
   - Binder: dedicated `<InstanceRoot>/binderfs`
   - Network: bridge `waydroidN`, subnet `192.168.<240+N>.0/24`, isolated `dnsmasq` and `nftables` table `waydroid_slotN`
   - Display: dedicated private `Casilda` Wayland socket
6. **POSIX Filesystem Guard**: `runtime/AppRun` must reject non-POSIX filesystems (`fuseblk`, `ntfs`, `vfat`, `exfat`) and `noexec`/`nodev` mounts for `WAYDROID_AIO_HOME`.
7. **Repository-Mode Fallback**: Keep `app/waydroid_aio/build_features.py` intact so tests and local imports work without a Meson install step (Meson overwrites it from `build_features.py.in` at build time).

## Verification & Build Commands

Run tests, linting, type checks, and syntax checks before completing changes (matching `.github/workflows/ci.yml`):

```sh
# Install pinned test and lint tools (matching CI)
pip install -r requirements-test.txt -r requirements-lint.txt

# Unit, integration, and static guard tests
pytest tests/
bash tests/test-fs-guard.sh

# Python lint, formatting, and headless core type checks
ruff check
ruff format --check
mypy app/waydroid_aio/core

# Shell lint, syntax checks, and C launcher syntax check
shellcheck docker/build-in-docker.sh packaging/make-aio-appimage.sh tests/test-fs-guard.sh runtime/AppRun runtime/waydroid-aio-bridge
sh -n runtime/AppRun docker/build-in-docker.sh packaging/make-aio-appimage.sh
bash -n runtime/waydroid-aio-bridge tests/test-fs-guard.sh
gcc -Wall -Wextra -fsyntax-only packaging/fakeroot-wrap.c

# Or run all configured pre-commit hooks locally
pre-commit run --all-files
```

Build the AppImage (Docker or Podman). Container builds run the headless `quick-sharun --simple-test` smoke test by default (using `xvfb-run -a` when `DISPLAY` is unset) and write SHA-256 checksums (`dist/<name>.AppImage.sha256` and `dist/SHA256SUMS`):

```sh
# Fast incremental repack (overlays Python/data/patches/runtime onto cached base AppDir)
FAST_COMPRESS=1 ./docker/build-in-docker.sh --fast

# Fast local iteration skipping the post-build AppImage smoke test
SKIP_APPIMAGE_TEST=1 FAST_COMPRESS=1 ./docker/build-in-docker.sh --fast

# Release compression incremental build (runs smoke test by default)
./docker/build-in-docker.sh

# Rebuild base Docker image when changing Dockerfile.arch-builder, app/meson.build, or C subprojects
REBUILD_IMAGE=1 ./docker/build-in-docker.sh
```

### Cutting a Release

`.github/workflows/release.yml` builds, smoke-tests, generates SHA-256 checksums and SLSA build provenance, and publishes a GitHub Release automatically when a version tag `vX.Y.Z` is pushed (the tag must match `version:` in `app/meson.build`).

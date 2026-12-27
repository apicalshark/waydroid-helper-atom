# Waydroid AIO Setup (WIP)

A desktop-integrated Android gaming and app environment for Linux Wayland hosts, packaged as a single portable `AppImage` with a native GNOME / Libadwaita UI


## Requirements

- **Linux x86_64** with a **Wayland** desktop session (GNOME + AMD/Intel GPU recommended)
- **Kernel Binder support**: `rust_binder` or `binder_linux` available on the host kernel
- **Polkit (`pkexec`)** for the single-elevation `Host Bridge`
- **POSIX-compliant filesystem** (e.g. `ext4`, `btrfs`, `xfs`) mounted without `noexec`/`nodev` for the `Instance Root` (FAT/NTFS/exFAT are rejected at startup)

## Usage

Make the AppImage executable and launch the `Instance Manager`:

```sh
chmod +x Waydroid-AIO-*.AppImage
./Waydroid-AIO-*.AppImage
```

### CLI Entrypoints

```sh
# Open the Instance Manager (unprivileged)
./Waydroid-AIO-*.AppImage

# Boot a specific Android Instance directly into an Emulator Window
./Waydroid-AIO-*.AppImage --instance default

# Run isolated waydroid CLI commands
./Waydroid-AIO-*.AppImage waydroid status

# Install an APK / APKS / APKM / XAPK package
./Waydroid-AIO-*.AppImage xapk install path/to/game.xapk
```

### Data Directory & Portable Mode

By default, all `Android Instance`s and the shared `Base Image Pool` live under:

```text
${XDG_DATA_HOME:-$HOME/.local/share}/waydroid-aio/
```

To run in **portable mode**, either set `WAYDROID_AIO_HOME=/path/to/dir` or create a sibling `waydroid-aio.portable/` directory next to the `.AppImage` file (must be on a POSIX filesystem).

## Building from Source

The AppImage is built reproducibly inside an Arch Linux container (Docker or Podman) that pre-bakes a cached base `AppDir` (`/opt/waydroid-aio-base-appdir`) containing compiled `casilda` and `libmanette` C subprojects and debloated runtime libraries.

```sh
# Standard incremental build (auto-builds the builder image on first run)
./docker/build-in-docker.sh

# Fast compression for rapid local iteration
FAST_COMPRESS=1 ./docker/build-in-docker.sh --fast

# Fast local iteration skipping the post-build AppImage smoke test
SKIP_APPIMAGE_TEST=1 FAST_COMPRESS=1 ./docker/build-in-docker.sh --fast

# Force a full non-cached AppDir rebuild
FULL_REBUILD=1 ./docker/build-in-docker.sh --full

# Rebuild the Docker base image (after changing C subprojects or Dockerfile packages)
REBUILD_IMAGE=1 ./docker/build-in-docker.sh
```

Output is written to `dist/Waydroid-AIO-<version>-x86_64.AppImage` along with `dist/Waydroid-AIO-<version>-x86_64.AppImage.sha256` and `dist/SHA256SUMS`. Container builds run the headless AppImage smoke test by default (`SKIP_APPIMAGE_TEST=0`).

## Testing & Verification

```sh
# Python unit & static guard tests (headless core, extensions, engine imports, Adwaita guard, entrypoint, XAPK)
pytest tests/

# Shell tests for POSIX filesystem guard and AppRun routing
bash tests/test-fs-guard.sh

# Lint, format, type-check, and shellcheck
ruff check
ruff format --check
mypy app/waydroid_aio/core
shellcheck docker/build-in-docker.sh packaging/make-aio-appimage.sh tests/test-fs-guard.sh runtime/AppRun runtime/waydroid-aio-bridge
```

## Releases

Pushing a version tag `vX.Y.Z` matching `version` in `app/meson.build` triggers `.github/workflows/release.yml`, which runs the full test/lint suite, builds and smoke-tests the release AppImage, generates `SHA256SUMS` and SLSA build provenance, and publishes the GitHub Release.

## Architecture & Documentation

- [GLOSSARY.md](./GLOSSARY.md) — Canonical domain terminology
- [docs/adr/](./docs/adr/) — Architecture Decision Records (`0001`–`0007`)
- [AGENTS.md](./AGENTS.md) — Contributor & AI agent engineering guidelines

### Repository Layout

```text
app/                First-party Meson application (waydroid_aio: core/, engine/, ui/, data/)
docker/             Reproducible Arch Linux builder Dockerfile & wrapper script
docs/adr/           Architecture Decision Records
packaging/          AppImage build script (make-aio-appimage.sh), fakeroot wrapper, .desktop
patches/waydroid/   Waydroid patches (isolated Instance Root, multi-instance D-Bus/LXC/binderfs/net, GPU)
runtime/            AppRun, waydroid-aio-bridge, waydroid-aio-xapk, D-Bus policy
tests/              Automated unit, integration, and static guard test suite
```

## License

Licensed under the [GNU General Public License v3.0](./LICENSE).

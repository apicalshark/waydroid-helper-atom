# 0007. First-Party Pure Libadwaita `waydroid_aio` App & Fast Cached Base-`AppDir` Pipeline

**Status:** Accepted (supersedes [ADR-0006](./0006-gtk4-bluestacks-dual-chrome-frontend.md); updates [ADR-0002](./0002-single-merged-aio-appimage.md))

We will replace the patch-on-upstream `waydroid-helper` + BlueStacks CSS dual-chrome frontend (`patches/waydroid-helper/` and `frontend/`) with a first-party Meson application in `app/` (`waydroid_aio`, application ID `io.github.waydroid_aio.Desktop`) built exclusively on **pure GNOME HIG / Libadwaita** widgets, and accelerate Docker `AIO.AppImage` builds by baking a reusable base `AppDir` (`/opt/waydroid-aio-base-appdir`) inside `docker/Dockerfile.arch-builder`.

## Considered Options

- **Keep patching `research/waydroid-helper` + `frontend/` overlay (ADR-0006)**: Rejected because maintaining 6 fragile upstream patches, a custom BlueStacks dark CSS theme (`bluestacks.css`), and `vte4` terminal dependencies created high maintenance overhead and forced full Meson + `quick-sharun` + `get-debloated-pkgs` rebuilds on every Python/UI edit.
- **First-party `app/` (`waydroid_aio`) with pure Libadwaita UI + cached base `AppDir`**: Selected because it cleanly separates headless domain logic (`core/`), vendored Casilda/scrcpy/libmanette input engine (`engine/`), and native Libadwaita UI (`ui/manager/` + `ui/emulator/`), eliminates `vte4` and custom CSS chrome, and turns incremental `AIO.AppImage` packaging into a fast `cp -al` overlay + repack.

## Architecture & Packaging Changes

1. **First-party `app/` (`waydroid_aio`)**:
   - `core/`: Headless Python layer (zero GTK/GLib imports) owning `InstanceStore`, `InstanceService`, `BridgeClient`, `AdbClient`, `XapkService`, `MediaService`, `GsfService`, `PerfMetrics`, `SyncBus`, and `core/extensions/` (delegating privileged extension transactions to `waydroid-aio-bridge run-ext-tx`).
   - `engine/`: Vendored Casilda `EmulatorViewport` (`Gtk.GraphicsOffload`), scrcpy control client, key/mouse mapping engine, and `libmanette` gamepad support.
   - `ui/`: Pure Libadwaita `InstanceManagerWindow` (`Adw.ApplicationWindow`, `Adw.ViewStack`, `Adw.PreferencesGroup`, `Adw.Dialog`) and `EmulatorWindow` (native `Adw.HeaderBar`, `Adw.ToastOverlay`, `Gtk.Overlay` for mapping/HUD/drop target, collapsible `Adw.OverlaySplitView` / popover tools, zero custom CSS color overrides).
   - Installed binary is `/usr/bin/waydroid-aio` (`runtime/AppRun` exports `WAYDROID_AIO_APPDIR` and launches `$APPDIR/bin/waydroid-aio`).

2. **Fast Cached Base-`AppDir` Docker Pipeline (updates ADR-0002)**:
   - `docker/Dockerfile.arch-builder` drops `vte4` and runs `packaging/make-aio-appimage.sh --prepare-base` once during image build to bake `/opt/waydroid-aio-base-appdir` (debloated runtime libraries, compiled `casilda` + `libmanette` C subprojects, `quick-sharun` bundle, and isolated `fakeroot-tools` using `packaging/fakeroot-wrap.c`).
   - `packaging/make-aio-appimage.sh` defaults to fast incremental mode when `BASE_APPDIR` exists: hard-link clones via `cp -al`, overlays `app/waydroid_aio/` + `app/data/` (recompiling GSettings schemas and GResource bundle) + patched `/usr/lib/waydroid` (`patches/waydroid/01..07`) + `runtime/`, and repacks via `quick-sharun --make-appimage` (`uruntime`, `APPIMAGE_EXTRACT_AND_RUN=1`).
   - Supports `--fast` (`FAST_COMPRESS=1`, requires cached `BASE_APPDIR`) and `--full` (`FULL_REBUILD=1`, or automatic fallback when `BASE_APPDIR` is absent).

## Consequences

- Packaging has zero runtime or build dependency on `research/waydroid-helper/`, `patches/waydroid-helper/`, `frontend/`, `waydroid-cli`, or `vte4`.
- `patches/waydroid/01..07` remain intact for isolated `Instance Root`, multi-instance D-Bus/LXC/binderfs/networking, and AMD/Intel GPU selection.
- UI follows GNOME system light/dark themes and Libadwaita spacing out of the box, guarded by automated AST/static checks (`tests/test-ui-adwaita-guard.py`).
- Day-to-day Python/UI/runtime changes rebuild `AIO.AppImage` without re-downloading packages or recompiling `casilda`/`libmanette`.

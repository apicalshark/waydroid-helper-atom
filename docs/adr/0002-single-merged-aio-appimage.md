# 0002. Build a Single Merged AIO.AppImage via Arch Docker and quick-sharun

We will build a single merged `AIO.AppImage` from the start using an Arch Linux Docker build environment (`ghcr.io/pkgforge-dev/archlinux:latest`) with `quick-sharun` and `uruntime` (`APPIMAGE_EXTRACT_AND_RUN=1`), bundling both `waydroid` (container runtime, LXC, nftables, dnsmasq) and a patched `waydroid-helper` (Casilda embedded window, keymapper, extension manager) in one `AppDir`.

## Considered Options

- **Two-AppImage orchestrator script**: Rejected because it cannot directly patch `waydroid-helper` internals (such as native XAPK drag-and-drop in `EmulatorWindow` or custom data paths) and requires managing two separate runtime extractions.
- **Single merged `AIO.AppImage`**: Selected because both upstream projects already use `quick-sharun` + `uruntime` on Arch Linux, enabling clean source-level patching and true single-binary distribution.

## Consequences

- We own a reproducible Docker build pipeline and must keep `waydroid` and `waydroid-helper` Python/GTK/LXC dependencies compatible inside one `AppDir`.
- Native UX extensions (XAPK drag-and-drop, unified startup hook, custom path handling) can be integrated directly into the bundled `AppRun` and `waydroid-helper` source.

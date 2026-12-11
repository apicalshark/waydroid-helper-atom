"""Unified launcher-first entrypoint for Waydroid AIO Desktop."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

from waydroid_aio.build_features import APP_ID, LIBDIR, PKGDATADIR, VERSION
from waydroid_aio.core.instance_store import InstanceStore
from waydroid_aio.core.log import logger


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for Instance Manager (default) or Emulator Window mode."""
    parser = argparse.ArgumentParser(
        prog="waydroid-aio",
        description="Waydroid AIO Desktop — Multi-instance Android environment",
    )
    parser.add_argument(
        "--instance",
        default=None,
        help="Launch the Emulator Window directly for the given Android Instance ID.",
    )
    parser.add_argument(
        "--slot",
        type=int,
        default=0,
        help="Instance slot index used to scope the Emulator Window application ID.",
    )
    parser.add_argument(
        "--emulator",
        action="store_true",
        default=False,
        help="Launch in Emulator Window mode (defaults to 'default' instance if --instance is omitted).",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"waydroid-aio {VERSION}",
    )
    return parser.parse_args(argv)


def resolve_application_id(instance: str | None, slot: int = 0) -> str:
    """Return the D-Bus / GTK Application ID for Instance Manager or Emulator Window."""
    if instance is None:
        return APP_ID
    return f"{APP_ID}.Emulator.slot{int(slot)}"


def configure_gi_typelib_path(libdir: str | None = None) -> str:
    """Prepend bundled GI typelib and library directories for Casilda and Manette."""
    base = Path(libdir or LIBDIR)
    candidates = [
        base / "girepository-1.0",
        base / "waydroid-aio" / "gamepad",
    ]
    existing = [
        p for p in os.environ.get("GI_TYPELIB_PATH", "").split(os.pathsep) if p
    ]
    merged: list[str] = []
    present_dirs: list[str] = []
    for path in candidates:
        if path.is_dir():
            s = str(path)
            present_dirs.append(s)
            if s not in merged:
                merged.append(s)
    for item in existing:
        if item not in merged:
            merged.append(item)
    result = os.pathsep.join(merged)
    if result:
        os.environ["GI_TYPELIB_PATH"] = result
    try:
        import gi

        repo = gi.Repository.get_default()
        if base.is_dir():
            repo.prepend_library_path(str(base))
        for directory in present_dirs:
            repo.prepend_search_path(directory)
            repo.prepend_library_path(directory)
    except Exception:
        pass
    return result


def load_gresource(pkgdatadir: str | None = None) -> bool:
    """Load and register the desktop GResource bundle if present."""
    base = Path(pkgdatadir or PKGDATADIR)
    candidates = (
        base / f"{APP_ID}.gresource",
        base / "data" / f"{APP_ID}.gresource",
        base / "waydroid-aio.gresource",
        base / "data" / "waydroid-aio.gresource",
    )
    for res_path in candidates:
        if res_path.is_file():
            from gi.repository import Gio

            resource = Gio.Resource.load(str(res_path))
            Gio.resources_register(resource)
            logger.debug("Registered GResource: %s", res_path)
            return True
    return False


def _resolve_instance_and_slot(
    instance_arg: str | None, slot_arg: int, *, emulator_flag: bool
) -> tuple[str | None, int]:
    if instance_arg is None and not emulator_flag:
        return None, 0
    target_id = instance_arg or os.environ.get("WAYDROID_AIO_INSTANCE") or "default"
    slot = slot_arg
    if slot == 0:
        store = InstanceStore()
        cfg = store.get(target_id)
        if cfg is not None:
            slot = cfg.slot
        elif "WAYDROID_AIO_SLOT" in os.environ:
            try:
                slot = int(os.environ["WAYDROID_AIO_SLOT"])
            except ValueError:
                slot = 0
    return target_id, slot


def apply_emulator_graphics_env() -> None:
    """Apply saved GSK renderer and Mesa WSI present mode before GTK initializes."""
    try:
        from gi.repository import Gio

        source = Gio.SettingsSchemaSource.get_default()
        if source is None or source.lookup(APP_ID, True) is None:
            return
        settings = Gio.Settings.new(APP_ID)
        renderer = settings.get_string("emulator-window-renderer")
        if renderer and renderer != "auto":
            os.environ.setdefault("GSK_RENDERER", renderer)
        present = settings.get_string("emulator-present-mode")
        if present in ("mailbox", "fifo", "immediate"):
            os.environ.setdefault("MESA_VK_WSI_PRESENT_MODE", present)
        if present == "immediate":
            os.environ.setdefault("vblank_mode", "0")
    except Exception as exc:
        logger.debug("Could not apply graphics preferences: %s", exc)


def main(argv: list[str] | None = None) -> int:
    """Run Waydroid AIO Desktop in Instance Manager or Emulator Window mode."""
    args = parse_args(argv)
    configure_gi_typelib_path()

    instance_id, slot = _resolve_instance_and_slot(
        args.instance, args.slot, emulator_flag=args.emulator
    )
    app_id = resolve_application_id(instance_id, slot)

    import gi

    if instance_id is not None:
        apply_emulator_graphics_env()

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, Gio

    load_gresource()

    if instance_id is not None:
        from waydroid_aio.ui.emulator.emulator_window import EmulatorWindow
    else:
        from waydroid_aio.ui.manager.instance_manager_window import InstanceManagerWindow

    app = Adw.Application(
        application_id=app_id,
        flags=Gio.ApplicationFlags.FLAGS_NONE,
    )

    def on_startup(_app: Adw.Application) -> None:
        Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.DEFAULT)

    def on_activate(application: Adw.Application) -> None:
        win = application.get_active_window()
        if win is None:
            if instance_id is not None:
                win = EmulatorWindow(application, instance_id=instance_id, slot=slot)
            else:
                win = InstanceManagerWindow(application=application)
        win.present()

    app.connect("startup", on_startup)
    app.connect("activate", on_activate)

    try:
        from gi.events import GLibEventLoopPolicy

        asyncio.set_event_loop_policy(GLibEventLoopPolicy())
    except Exception:
        pass

    return int(app.run([sys.argv[0]]))


if __name__ == "__main__":
    raise SystemExit(main())

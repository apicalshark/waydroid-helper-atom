"""Unified launcher-first entrypoint for Waydroid AIO Desktop."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

from waydroid_aio.build_features import APP_ID, LIBDIR, PKGDATADIR, VERSION
from waydroid_aio.core.i18n import init_i18n
from waydroid_aio.core.instance_store import InstanceStore
from waydroid_aio.core.log import logger


class _NonExitingArgumentParser(argparse.ArgumentParser):
    """ArgumentParser variant that raises ArgumentError instead of exiting the process."""

    def error(self, message: str) -> None:  # type: ignore[override]
        raise argparse.ArgumentError(None, message)


def parse_args(
    argv: list[str] | None = None,
    *,
    exit_on_error: bool = True,
) -> argparse.Namespace:
    """Parse CLI arguments for Instance Manager (default) or Emulator Window mode."""
    parser_cls = argparse.ArgumentParser if exit_on_error else _NonExitingArgumentParser
    parser = parser_cls(
        prog="waydroid-aio",
        description="Waydroid AIO Desktop — Multi-instance Android environment",
        exit_on_error=exit_on_error,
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
        "--package",
        default=None,
        help="Android package name to launch inside the Emulator Window once ready.",
    )
    parser.add_argument(
        "--tab",
        default=None,
        help="Initial Instance Manager tab to select (e.g. instances, extensions, pool).",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"waydroid-aio {VERSION}",
    )
    parser.add_argument(
        "files",
        nargs="*",
        help="Optional App Package file(s) (.apk/.apks/.apkm/.xapk) to open.",
    )
    return parser.parse_args(argv)


def resolve_application_id(instance: str | None, slot: int = 0) -> str:
    """Return the D-Bus / GTK Application ID for Instance Manager or Emulator Window."""
    if instance is None:
        return APP_ID
    return f"{APP_ID}.Emulator.slot{int(slot)}"


def configure_portable_env() -> bool:
    """Isolate XDG, GSettings keyfile, and ANDROID_USER_HOME when running in portable mode."""
    portable_flag = os.environ.get("WAYDROID_AIO_PORTABLE", "").strip()
    if portable_flag == "0":
        return False
    aio_home_env = os.environ.get("WAYDROID_AIO_HOME", "").strip()
    is_portable = portable_flag == "1" or bool(aio_home_env)
    aio_home: Path | None = Path(aio_home_env).expanduser().resolve() if aio_home_env else None
    if not is_portable:
        appimage = os.environ.get("APPIMAGE", "").strip()
        if appimage:
            sibling = Path(appimage).expanduser().resolve().parent / "waydroid-aio.portable"
            if sibling.is_dir():
                is_portable = True
                aio_home = sibling
    if not is_portable:
        return False
    if aio_home is None:
        from waydroid_aio.core.instance_store import resolve_aio_home

        aio_home = resolve_aio_home()

    xdg_root = aio_home / "xdg"
    mapping = {
        "XDG_CONFIG_HOME": xdg_root / "config",
        "XDG_CACHE_HOME": xdg_root / "cache",
        "XDG_STATE_HOME": xdg_root / "state",
        "XDG_DATA_HOME": xdg_root / "data",
        "ANDROID_USER_HOME": xdg_root / "android",
    }
    for key, target in mapping.items():
        os.environ[key] = str(target)
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
    try:
        (mapping["XDG_CONFIG_HOME"] / "glib-2.0" / "settings").mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    os.environ["GSETTINGS_BACKEND"] = "keyfile"
    return True


def configure_gi_typelib_path(libdir: str | None = None) -> str:
    """Prepend bundled GI typelib and library directories for Casilda and Manette."""
    base = Path(libdir or LIBDIR)
    candidates = [
        base / "girepository-1.0",
        base / "waydroid-aio" / "gamepad",
    ]
    existing = [p for p in os.environ.get("GI_TYPELIB_PATH", "").split(os.pathsep) if p]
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


def resolve_command_line_paths(files: list[str], cwd: str | None) -> list[Path]:
    """Resolve forwarded CLI file paths against the remote caller's working directory."""
    resolved: list[Path] = []
    for raw in files:
        if not raw:
            continue
        path = Path(raw)
        if not path.is_absolute() and cwd:
            path = Path(cwd) / path
        resolved.append(path)
    return resolved


def build_forwarded_argv(
    prog: str,
    package: str | None,
    files: list[str],
    *,
    tab: str | None = None,
) -> list[str]:
    """Build argv forwarded to Gio.Application.run with `--` before positional file paths."""
    run_argv = [prog]
    if package:
        run_argv.extend(["--package", package])
    if tab:
        run_argv.extend(["--tab", tab])
    if files:
        run_argv.append("--")
        run_argv.extend(files)
    return run_argv


def dispatch_command_line(
    raw_argv: list[str],
    *,
    cwd: str | None,
    ensure_window,
    printerr=None,
) -> int:
    """Parse and dispatch a remote/local Gio.ApplicationCommandLine without exiting the primary."""
    try:
        cli_args = parse_args(raw_argv[1:] if len(raw_argv) > 1 else [], exit_on_error=False)
    except argparse.ArgumentError as exc:
        if callable(printerr):
            printerr(f"{exc}\n")
        return 2
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 0

    win = ensure_window()
    if cli_args.files:
        paths = resolve_command_line_paths(cli_args.files, cwd)
        open_handler = getattr(win, "handle_open_files", None)
        if paths and callable(open_handler):
            open_handler(paths)
    if cli_args.package:
        pkg_handler = getattr(win, "handle_launch_package", None)
        if callable(pkg_handler):
            pkg_handler(cli_args.package)
    if cli_args.tab:
        tab_handler = getattr(win, "handle_select_tab", None)
        if callable(tab_handler):
            tab_handler(cli_args.tab)
    return 0


def _resolve_instance_and_slot(
    instance_arg: str | None,
    slot_arg: int,
    *,
    emulator_flag: bool,
    package_arg: str | None = None,
) -> tuple[str | None, int]:
    if instance_arg is None and not emulator_flag and not package_arg:
        return None, 0
    target_id = instance_arg or os.environ.get("WAYDROID_AIO_INSTANCE") or "default"
    slot = slot_arg
    store = InstanceStore()
    cfg = store.get(target_id)
    if slot == 0:
        if cfg is not None:
            slot = cfg.slot
        elif "WAYDROID_AIO_SLOT" in os.environ:
            try:
                slot = int(os.environ["WAYDROID_AIO_SLOT"])
            except ValueError:
                slot = 0
    os.environ.setdefault("WAYDROID_AIO_HOME", str(store.aio_home))
    os.environ.setdefault("WAYDROID_AIO_IMAGE_POOL", str(store.image_pool_dir))
    os.environ["WAYDROID_AIO_INSTANCE"] = target_id
    os.environ["WAYDROID_AIO_SLOT"] = str(slot)
    os.environ["WAYDROID_AIO_RUNTIME_DIR"] = f"/run/waydroid-aio/slot-{slot}"
    inst_dir = (
        cfg.instance_dir(store.aio_home) if cfg is not None else (store.instances_root / target_id)
    )
    os.environ["WAYDROID_AIO_INSTANCE_DIR"] = str(inst_dir)
    return target_id, slot


def apply_emulator_graphics_env() -> None:
    """Apply saved GSK renderer and Mesa WSI present mode before GTK initializes."""
    try:
        from gi.repository import Gio

        source = Gio.SettingsSchemaSource.get_default()
        if source is None or source.lookup(APP_ID, True) is None:
            return
        settings = Gio.Settings.new(APP_ID)
        renderer = settings.get_string("emulator-window-renderer") or "auto"
        present = settings.get_string("emulator-present-mode") or "auto"

        owned: list[str] = []
        if renderer != "auto" and "GSK_RENDERER" not in os.environ:
            os.environ["GSK_RENDERER"] = renderer
            owned.append("GSK_RENDERER")
        if (
            present in ("mailbox", "fifo", "immediate")
            and "MESA_VK_WSI_PRESENT_MODE" not in os.environ
        ):
            os.environ["MESA_VK_WSI_PRESENT_MODE"] = present
            owned.append("MESA_VK_WSI_PRESENT_MODE")
        if present == "immediate" and "vblank_mode" not in os.environ:
            os.environ["vblank_mode"] = "0"
            owned.append("vblank_mode")

        os.environ["WAYDROID_AIO_ACTIVE_RENDERER"] = os.environ.get("GSK_RENDERER") or renderer
        os.environ["WAYDROID_AIO_ACTIVE_PRESENT_MODE"] = (
            os.environ.get("MESA_VK_WSI_PRESENT_MODE") or present
        )
        if owned:
            os.environ["WAYDROID_AIO_OWNED_GRAPHICS_ENV"] = ",".join(owned)
    except Exception as exc:
        logger.debug("Could not apply graphics preferences: %s", exc)


def clean_owned_graphics_env(env: dict[str, str] | None = None) -> dict[str, str]:
    """Return a copy of `env` stripped of emulator-scoped graphics overrides we set."""
    cleaned = dict(os.environ if env is None else env)
    owned_raw = cleaned.pop("WAYDROID_AIO_OWNED_GRAPHICS_ENV", "")
    for key in (k.strip() for k in owned_raw.split(",") if k.strip()):
        cleaned.pop(key, None)
    cleaned.pop("WAYDROID_AIO_ACTIVE_RENDERER", None)
    cleaned.pop("WAYDROID_AIO_ACTIVE_PRESENT_MODE", None)
    return cleaned


def main(argv: list[str] | None = None) -> int:
    """Run Waydroid AIO Desktop in Instance Manager or Emulator Window mode."""
    init_i18n()
    args = parse_args(argv)
    configure_portable_env()
    configure_gi_typelib_path()

    instance_id, slot = _resolve_instance_and_slot(
        args.instance, args.slot, emulator_flag=args.emulator, package_arg=args.package
    )
    app_id = resolve_application_id(instance_id, slot)

    import gi

    if instance_id is not None:
        apply_emulator_graphics_env()

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, Gio, GLib

    GLib.set_application_name("Waydroid AIO")
    GLib.set_prgname(APP_ID)

    load_gresource()

    if instance_id is not None:
        from waydroid_aio.ui.emulator.emulator_window import EmulatorWindow
    else:
        from waydroid_aio.ui.manager.instance_manager_window import InstanceManagerWindow

    app = Adw.Application(
        application_id=app_id,
        flags=Gio.ApplicationFlags.HANDLES_OPEN | Gio.ApplicationFlags.HANDLES_COMMAND_LINE,
    )

    def on_startup(_app: Adw.Application) -> None:
        Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.DEFAULT)

    def _ensure_window(application: Adw.Application):
        win = application.get_active_window()
        if win is None:
            if instance_id is not None:
                win = EmulatorWindow(application, instance_id=instance_id, slot=slot)
            else:
                win = InstanceManagerWindow(application=application)
        win.present()
        return win

    def on_activate(application: Adw.Application) -> None:
        _ensure_window(application)

    def on_open(application: Adw.Application, files: list, _n_files: int, _hint: str) -> None:
        win = _ensure_window(application)
        paths = [Path(f.get_path()) for f in files if f.get_path()]
        handler = getattr(win, "handle_open_files", None)
        if paths and callable(handler):
            handler(paths)

    def on_command_line(
        application: Adw.Application, command_line: Gio.ApplicationCommandLine
    ) -> int:
        return dispatch_command_line(
            command_line.get_arguments(),
            cwd=command_line.get_cwd(),
            ensure_window=lambda: _ensure_window(application),
            printerr=command_line.printerr_literal,
        )

    app.connect("startup", on_startup)
    app.connect("activate", on_activate)
    app.connect("open", on_open)
    app.connect("command-line", on_command_line)

    try:
        from gi.events import GLibEventLoopPolicy

        asyncio.set_event_loop_policy(GLibEventLoopPolicy())
    except Exception:
        pass

    run_argv = build_forwarded_argv(sys.argv[0], args.package, list(args.files), tab=args.tab)
    return int(app.run(run_argv))


if __name__ == "__main__":
    raise SystemExit(main())

"""Tests for `waydroid_aio.entrypoint` CLI argument parsing, App ID resolution, and GI setup."""

from __future__ import annotations

import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
APP_DIR = REPO / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))


def test_parse_args_defaults():
    from waydroid_aio.entrypoint import parse_args

    ns = parse_args([])
    assert ns.instance is None
    assert ns.slot == 0
    assert ns.emulator is False


def test_parse_args_instance_and_slot():
    from waydroid_aio.entrypoint import parse_args

    ns = parse_args(["--instance", "game-1", "--slot", "2"])
    assert ns.instance == "game-1"
    assert ns.slot == 2


def test_parse_args_emulator_flag():
    from waydroid_aio.entrypoint import parse_args

    ns = parse_args(["--emulator", "--instance", "game-1"])
    assert ns.emulator is True
    assert ns.instance == "game-1"
    assert ns.slot == 0


def test_resolve_application_id_manager_and_emulator():
    from waydroid_aio.entrypoint import resolve_application_id

    assert resolve_application_id(None, 0) == "io.github.waydroid_aio.Desktop"
    assert resolve_application_id("inst-1", 1) == "io.github.waydroid_aio.Desktop.Emulator.slot1"
    assert resolve_application_id("default", 0) == "io.github.waydroid_aio.Desktop.Emulator.slot0"


def test_configure_gi_typelib_path_prepends_existing_dirs(tmp_path: Path, monkeypatch):
    from waydroid_aio.entrypoint import configure_gi_typelib_path

    gi_dir = tmp_path / "girepository-1.0"
    gp_dir = tmp_path / "waydroid-aio" / "gamepad"
    gi_dir.mkdir(parents=True)
    gp_dir.mkdir(parents=True)

    monkeypatch.setenv("GI_TYPELIB_PATH", "/existing/path")
    result = configure_gi_typelib_path(libdir=str(tmp_path))

    parts = result.split(os.pathsep)
    assert str(gi_dir) in parts
    assert str(gp_dir) in parts
    assert "/existing/path" in parts
    assert parts.index(str(gi_dir)) < parts.index("/existing/path")
    assert parts.index(str(gp_dir)) < parts.index("/existing/path")
    assert os.environ["GI_TYPELIB_PATH"] == result


def test_load_gresource_returns_false_when_missing(tmp_path: Path):
    from waydroid_aio.entrypoint import load_gresource

    assert load_gresource(pkgdatadir=str(tmp_path)) is False


def test_resolve_instance_and_slot_uses_instance_store(tmp_path: Path, monkeypatch):
    from waydroid_aio.core.instance_store import InstanceStore
    from waydroid_aio.entrypoint import _resolve_instance_and_slot

    monkeypatch.setenv("WAYDROID_AIO_HOME", str(tmp_path))
    monkeypatch.delenv("WAYDROID_AIO_INSTANCE", raising=False)
    monkeypatch.delenv("WAYDROID_AIO_SLOT", raising=False)

    store = InstanceStore(aio_home=tmp_path)
    farm = store.create_instance("Farm", width=1280, height=720, dpi=160)
    assert farm.slot == 1

    # Manager mode when neither --instance nor --emulator is given
    assert _resolve_instance_and_slot(None, 0, emulator_flag=False) == (None, 0)

    # Looks up slot from InstanceStore via store.get()
    assert _resolve_instance_and_slot(farm.id, 0, emulator_flag=True) == (farm.id, 1)

    # Explicit non-zero --slot takes precedence
    assert _resolve_instance_and_slot(farm.id, 3, emulator_flag=True) == (farm.id, 3)

    # Unknown instance falls back to WAYDROID_AIO_SLOT env when set
    monkeypatch.setenv("WAYDROID_AIO_SLOT", "2")
    assert _resolve_instance_and_slot("unregistered", 0, emulator_flag=True) == (
        "unregistered",
        2,
    )


def test_packaging_bundles_manette_typelib_and_hidapi():
    script = (REPO / "packaging" / "make-aio-appimage.sh").read_text(encoding="utf-8")
    assert "Manette-0.2.typelib" in script
    assert "libhidapi-hidraw.so*" in script


def test_clean_owned_graphics_env_strips_only_owned_keys():
    from waydroid_aio.entrypoint import clean_owned_graphics_env

    env = {
        "GSK_RENDERER": "vulkan",
        "MESA_VK_WSI_PRESENT_MODE": "immediate",
        "vblank_mode": "0",
        "WAYDROID_AIO_ACTIVE_RENDERER": "vulkan",
        "WAYDROID_AIO_ACTIVE_PRESENT_MODE": "immediate",
        "WAYDROID_AIO_OWNED_GRAPHICS_ENV": "MESA_VK_WSI_PRESENT_MODE,vblank_mode",
        "USER_CUSTOM": "keep",
    }
    cleaned = clean_owned_graphics_env(env)
    # GSK_RENDERER was not in owned list (user-provided), so it is preserved.
    assert cleaned["GSK_RENDERER"] == "vulkan"
    assert cleaned["USER_CUSTOM"] == "keep"
    assert "MESA_VK_WSI_PRESENT_MODE" not in cleaned
    assert "vblank_mode" not in cleaned
    assert "WAYDROID_AIO_OWNED_GRAPHICS_ENV" not in cleaned
    assert "WAYDROID_AIO_ACTIVE_RENDERER" not in cleaned
    assert "WAYDROID_AIO_ACTIVE_PRESENT_MODE" not in cleaned


def test_perf_hud_graphics_label_reflects_live_offload_and_present_mode(monkeypatch):
    from types import SimpleNamespace

    from waydroid_aio.core.perf_metrics import format_graphics_label

    monkeypatch.setenv("GSK_RENDERER", "vulkan")
    monkeypatch.setenv("MESA_VK_WSI_PRESENT_MODE", "immediate")

    fake_viewport = SimpleNamespace(can_offload=True, offload_enabled=True)
    gpu_driver = "AMD RADV (renderD128)"

    label_on = format_graphics_label(gpu_driver, viewport=fake_viewport)
    assert label_on == "AMD RADV (renderD128) · Vulkan · No VSync · Offload"

    fake_viewport.offload_enabled = False
    label_off = format_graphics_label(gpu_driver, viewport=fake_viewport)
    assert label_off == "AMD RADV (renderD128) · Vulkan · No VSync · Composited"

    monkeypatch.setenv("MESA_VK_WSI_PRESENT_MODE", "fifo")
    monkeypatch.setenv("GSK_RENDERER", "gl")
    label_fifo = format_graphics_label(gpu_driver, viewport=fake_viewport)
    assert label_fifo == "AMD RADV (renderD128) · OpenGL · VSync · Composited"


def test_configure_portable_env_overwrites_preset_host_xdg_vars(tmp_path, monkeypatch):
    import os

    from waydroid_aio.entrypoint import configure_portable_env

    host_cfg = tmp_path / "host-config"
    host_cache = tmp_path / "host-cache"
    host_state = tmp_path / "host-state"
    host_data = tmp_path / "host-data"
    host_android = tmp_path / "host-android"
    portable_home = tmp_path / "portable-aio"

    monkeypatch.setenv("WAYDROID_AIO_HOME", str(portable_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(host_cfg))
    monkeypatch.setenv("XDG_CACHE_HOME", str(host_cache))
    monkeypatch.setenv("XDG_STATE_HOME", str(host_state))
    monkeypatch.setenv("XDG_DATA_HOME", str(host_data))
    monkeypatch.setenv("ANDROID_USER_HOME", str(host_android))
    monkeypatch.setenv("GSETTINGS_BACKEND", "dconf")

    assert configure_portable_env() is True
    assert os.environ["XDG_CONFIG_HOME"] == str(portable_home / "xdg" / "config")
    assert os.environ["XDG_CACHE_HOME"] == str(portable_home / "xdg" / "cache")
    assert os.environ["XDG_STATE_HOME"] == str(portable_home / "xdg" / "state")
    assert os.environ["XDG_DATA_HOME"] == str(portable_home / "xdg" / "data")
    assert os.environ["ANDROID_USER_HOME"] == str(portable_home / "xdg" / "android")
    assert os.environ["GSETTINGS_BACKEND"] == "keyfile"
    assert (portable_home / "xdg" / "config" / "glib-2.0" / "settings").is_dir()
    assert not (host_cfg / "glib-2.0" / "settings").exists()


def test_standalone_package_routes_to_emulator(tmp_path: Path, monkeypatch):
    from waydroid_aio.entrypoint import _resolve_instance_and_slot

    monkeypatch.setenv("WAYDROID_AIO_HOME", str(tmp_path))
    monkeypatch.delenv("WAYDROID_AIO_INSTANCE", raising=False)
    monkeypatch.delenv("WAYDROID_AIO_SLOT", raising=False)

    inst, slot = _resolve_instance_and_slot(
        None, 0, emulator_flag=False, package_arg="com.example.game"
    )
    assert inst == "default"
    assert slot == 0


def test_forwarded_argv_inserts_double_dash_for_leading_dash_files():
    from waydroid_aio.entrypoint import build_forwarded_argv, parse_args

    argv = build_forwarded_argv("waydroid-aio", "com.example.app", ["-weird.apk", "normal.apk"])
    assert argv == [
        "waydroid-aio",
        "--package",
        "com.example.app",
        "--",
        "-weird.apk",
        "normal.apk",
    ]
    ns = parse_args(argv[1:], exit_on_error=False)
    assert ns.package == "com.example.app"
    assert ns.files == ["-weird.apk", "normal.apk"]


def test_dispatch_command_line_resolves_remote_cwd_and_survives_invalid_args(tmp_path: Path):
    from waydroid_aio.entrypoint import dispatch_command_line

    opened: list[list[Path]] = []
    launched: list[str] = []
    errors: list[str] = []

    class _FakeWin:
        def handle_open_files(self, paths: list[Path]) -> None:
            opened.append(paths)

        def handle_launch_package(self, pkg: str) -> None:
            launched.append(pkg)

    rc_ok = dispatch_command_line(
        ["waydroid-aio", "--package", "com.test.app", "--", "-dash.apk", "/abs/game.xapk"],
        cwd=str(tmp_path),
        ensure_window=lambda: _FakeWin(),
        printerr=errors.append,
    )
    assert rc_ok == 0
    assert opened == [[tmp_path / "-dash.apk", Path("/abs/game.xapk")]]
    assert launched == ["com.test.app"]
    assert errors == []

    # Invalid arguments must NOT raise SystemExit / kill primary instance.
    rc_err = dispatch_command_line(
        ["waydroid-aio", "--unknown-flag-xyz"],
        cwd=str(tmp_path),
        ensure_window=lambda: _FakeWin(),
        printerr=errors.append,
    )
    assert rc_err == 2
    assert errors and "unrecognized" in errors[0].lower()


def test_core_i18n_and_potfiles_pipeline(tmp_path: Path):
    from waydroid_aio.core.i18n import DOMAIN, init_i18n

    bound = init_i18n(localedir=tmp_path)
    assert bound == str(tmp_path)
    assert DOMAIN == "waydroid-aio"
    potfiles = (REPO / "app" / "po" / "POTFILES.in").read_text(encoding="utf-8")
    assert "waydroid_aio/ui/emulator/emulator_window.py" in potfiles
    assert "waydroid_aio/ui/manager/instance_manager_window.py" in potfiles
    assert (REPO / "app" / "po" / "meson.build").is_file()
    assert (REPO / "app" / "po" / "LINGUAS").is_file()

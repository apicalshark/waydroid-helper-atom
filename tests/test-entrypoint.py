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
    assert (
        resolve_application_id("inst-1", 1)
        == "io.github.waydroid_aio.Desktop.Emulator.slot1"
    )
    assert (
        resolve_application_id("default", 0)
        == "io.github.waydroid_aio.Desktop.Emulator.slot0"
    )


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

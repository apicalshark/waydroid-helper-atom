from pathlib import Path
import importlib.util
import xml.etree.ElementTree as ET

REPO = Path(__file__).resolve().parents[1]
APP = REPO / "app"


def test_meson_and_subproject_wraps_exist():
    assert (APP / "meson.build").is_file()
    assert (APP / "meson_options.txt").is_file()
    assert (APP / "data" / "meson.build").is_file()
    assert (APP / "subprojects" / "casilda.wrap").is_file()
    assert (APP / "subprojects" / "libmanette.wrap").is_file()
    assert (APP / "waydroid_aio" / "__init__.py").is_file()
    assert (APP / "waydroid_aio" / "build_features.py.in").is_file()
    assert (APP / "waydroid_aio" / "build_features.py").is_file()
    assert (APP / "waydroid_aio" / "waydroid-aio.in").is_file()


def test_gschema_valid_and_no_bluestacks_keys():
    schema_file = APP / "data" / "io.github.waydroid_aio.Desktop.gschema.xml"
    assert schema_file.is_file()
    tree = ET.parse(schema_file)
    schema = tree.find("schema")
    assert schema is not None
    assert schema.attrib["id"] == "io.github.waydroid_aio.Desktop"
    assert schema.attrib.get("path") == "/io/github/waydroid_aio/Desktop/"
    keys = {el.attrib["name"] for el in schema.findall("key")}
    assert "ui-chrome-mode" not in keys
    assert "sidebar-collapsed" not in keys
    assert "emulator-confirm-close" in keys


def test_assets_copied():
    assert (APP / "data" / "devices.json").is_file()
    assert (APP / "data" / "gamepads" / "generic.svg").is_file()
    assert (APP / "data" / "icons" / "mapping" / "tap-symbolic.svg").is_file()
    assert (
        APP
        / "data"
        / "icons"
        / "hicolor"
        / "scalable"
        / "apps"
        / "io.github.waydroid_aio.Desktop.svg"
    ).is_file()
    assert (
        APP
        / "data"
        / "icons"
        / "hicolor"
        / "symbolic"
        / "apps"
        / "io.github.waydroid_aio.Desktop-symbolic.svg"
    ).is_file()


def test_build_features_fallback_constants():
    bf_path = APP / "waydroid_aio" / "build_features.py"
    spec = importlib.util.spec_from_file_location("waydroid_aio.build_features", bf_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.APP_ID == "io.github.waydroid_aio.Desktop"
    assert isinstance(mod.VERSION, str) and mod.VERSION
    assert isinstance(mod.EMBEDDED_WINDOW, bool)
    assert isinstance(mod.GAMEPAD, bool)
    assert isinstance(mod.PKGDATADIR, str) and mod.PKGDATADIR
    assert isinstance(mod.LIBDIR, str) and mod.LIBDIR

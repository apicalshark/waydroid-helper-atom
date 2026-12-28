import importlib.util
import xml.etree.ElementTree as ET
from pathlib import Path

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


def test_ci_packaging_path_filter_parity():
    ci_text = (REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "persist-credentials: false" in ci_text
    assert "timeout-minutes:" in ci_text
    assert "requirements-test.txt" in ci_text
    assert "requirements-lint.txt" in ci_text
    assert "WORKSPACE_RO=1" in ci_text
    for expected_glob in (
        ".dockerignore",
        ".github/workflows/ci.yml",
        "app/meson_options.txt",
        "app/data/**",
        "app/waydroid_aio/build_features.py.in",
        "app/waydroid_aio/waydroid-aio.in",
    ):
        assert expected_glob in ci_text, f"Missing packaging filter glob: {expected_glob}"


def test_release_workflow_isolation_and_hardening():
    rel_text = (REPO / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    assert "persist-credentials: false" in rel_text
    assert "timeout-minutes:" in rel_text
    assert "WORKSPACE_RO=1" in rel_text
    assert "overwrite_files: false" in rel_text
    assert "attest-build-provenance" in rel_text
    assert "\n  build:\n" in rel_text
    assert "\n  publish:\n" in rel_text

    docker_sh = (REPO / "docker" / "build-in-docker.sh").read_text(encoding="utf-8")
    assert "WORKSPACE_RO" in docker_sh
    pkg_sh = (REPO / "packaging" / "make-aio-appimage.sh").read_text(encoding="utf-8")
    assert "run_with_timeout" in pkg_sh


def test_ci_cancellation_and_full_app_mypy_ratchet():
    ci_text = (REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "!cancelled() &&" in ci_text
    assert "always() &&" not in ci_text
    assert "mypy app/waydroid_aio/core" not in ci_text
    assert "run: mypy" in ci_text

    agents_text = (REPO / "AGENTS.md").read_text(encoding="utf-8")
    assert "mypy app/waydroid_aio/core" not in agents_text


def test_release_workflow_rerun_artifact_scoping_and_preflight():
    rel_text = (REPO / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    assert "mypy app/waydroid_aio/core" not in rel_text
    assert "github.run_id" in rel_text
    assert "github.run_attempt" in rel_text
    assert "needs.build.outputs.artifact_name" in rel_text
    assert "target_commitish:" in rel_text
    assert "releases?per_page=100" in rel_text
    assert "git/ref/tags/" in rel_text

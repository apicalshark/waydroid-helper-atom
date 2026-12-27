"""Tests for Vertical Slice 4: XAPK hardening/rollback, MediaService, file associations, AppRun."""

from __future__ import annotations

import asyncio
import importlib.machinery
import importlib.util
import json
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
APP_DIR = REPO / "app"
XAPK_SCRIPT = REPO / "runtime" / "waydroid-aio-xapk"
APPRUN_SCRIPT = REPO / "runtime" / "AppRun"

if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))


def _load_xapk_module():
    loader = importlib.machinery.SourceFileLoader("waydroid_aio_xapk_s4", str(XAPK_SCRIPT))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[loader.name] = mod
    loader.exec_module(mod)
    return mod


def test_xapk_rejects_obb_escape_and_quotes_shell_chars(tmp_path):
    mod = _load_xapk_module()

    # Remote OBB paths escaping /sdcard/ must be rejected
    for bad in ("/etc/passwd", "/sdcard/../data/evil.obb", "/sdcard", "/sdcard/a\nb.obb"):
        with pytest.raises(ValueError):
            mod._validate_remote_obb_path(bad)

    assert (
        mod._validate_remote_obb_path("/sdcard/Android/obb/com.example/main.obb")
        == "/sdcard/Android/obb/com.example/main.obb"
    )

    # Shell metacharacters in OBB directory must be shlex.quoted
    obb_file = tmp_path / "main.obb"
    obb_file.write_bytes(b"obb")
    cmds = mod._build_obb_commands(
        "adb",
        "192.168.240.112:5555",
        [(obb_file, "/sdcard/Android/obb/com.example;id/main.obb")],
    )
    assert cmds[0][:5] == ["adb", "-s", "192.168.240.112:5555", "shell", "mkdir"]
    assert cmds[0][6] == "'/sdcard/Android/obb/com.example;id'"


def test_xapk_rejects_manifest_path_traversal(tmp_path):
    mod = _load_xapk_module()
    outside = tmp_path / "outside.apk"
    outside.write_bytes(b"PK")

    xapk = tmp_path / "evil.xapk"
    with zipfile.ZipFile(xapk, "w") as zf:
        zf.writestr(
            "manifest.json",
            json.dumps(
                {
                    "package_name": "com.evil.app",
                    "split_apks": [{"file": "../outside.apk", "id": "base"}],
                }
            ),
        )
        zf.writestr("base.apk", b"PK")

    with pytest.raises(ValueError, match="escapes extract directory"):
        mod.plan_install(xapk, "192.168.240.112:5555", extract_dir=tmp_path / "extract")


def test_xapk_rolls_back_on_obb_push_failure(tmp_path):
    mod = _load_xapk_module()
    xapk = tmp_path / "game.xapk"
    with zipfile.ZipFile(xapk, "w") as zf:
        zf.writestr(
            "manifest.json",
            json.dumps(
                {
                    "package_name": "com.example.game",
                    "expansions": [
                        {
                            "file": "Android/obb/com.example.game/main.1.obb",
                            "install_path": "Android/obb/com.example.game/main.1.obb",
                        },
                        {
                            "file": "Android/obb/com.example.game/patch.1.obb",
                            "install_path": "Android/obb/com.example.game/patch.1.obb",
                        },
                    ],
                }
            ),
        )
        zf.writestr("base.apk", b"PK")
        zf.writestr("Android/obb/com.example.game/main.1.obb", b"OBB1")
        zf.writestr("Android/obb/com.example.game/patch.1.obb", b"OBB2")

    executed: list[list[str]] = []

    def fake_runner(cmd, **kwargs):
        executed.append(list(cmd))
        # Fail on second OBB push
        if "push" in cmd and any("patch.1.obb" in part for part in cmd):
            return subprocess.CompletedProcess(cmd, 1, "", "No space left on device")
        return subprocess.CompletedProcess(cmd, 0, "Success\n", "")

    with pytest.raises(RuntimeError, match="No space left on device"):
        mod.install_package(xapk, "192.168.240.112:5555", abi="x86_64", runner=fake_runner)

    # Verify rollback cleaned up first pushed OBB and uninstalled APK
    assert any("rm" in cmd and any("main.1.obb" in p for p in cmd) for cmd in executed), (
        f"Expected OBB cleanup in {executed}"
    )
    assert any(cmd[-2:] == ["uninstall", "com.example.game"] for cmd in executed), (
        f"Expected APK uninstall rollback in {executed}"
    )


def test_xapk_service_plain_language_error_mapping():
    from waydroid_aio.core.xapk_service import format_adb_install_error

    assert "CPU architecture" in format_adb_install_error(
        "Failure [INSTALL_FAILED_NO_MATCHING_ABIS]"
    )
    assert "free storage" in format_adb_install_error("INSTALL_FAILED_INSUFFICIENT_STORAGE")
    assert "different key" in format_adb_install_error("INSTALL_FAILED_UPDATE_INCOMPATIBLE")
    assert "newer version" in format_adb_install_error("INSTALL_FAILED_VERSION_DOWNGRADE")
    assert "not connected" in format_adb_install_error("error: device offline")


def test_media_service_handles_spaces_and_isolates_scanner_error(monkeypatch, tmp_path):
    from waydroid_aio.core.media_service import MediaService

    svc = MediaService("192.168.240.112:5555")

    async def fake_list(*args, **kwargs):
        return b"f\t2048\tMy Vacation Photo (1).png\nd\t0\tSub Folder\n"

    monkeypatch.setattr(svc._adb, "device_command", fake_list)
    entries = asyncio.run(svc.list_dir("/sdcard/Pictures"))
    assert len(entries) == 2
    assert entries[0].name == "My Vacation Photo (1).png"
    assert entries[0].size == 2048
    assert not entries[0].is_dir
    assert entries[1].name == "Sub Folder"
    assert entries[1].is_dir

    # Push succeeds even if MediaScanner broadcast raises
    local_file = tmp_path / "photo 1.png"
    local_file.write_bytes(b"PNG")
    calls: list[tuple[str, ...]] = []

    async def fake_push(*args, **kwargs):
        calls.append(tuple(str(a) for a in args))
        if args[0] == "shell":
            raise RuntimeError("MediaScanner unavailable")
        return b""

    monkeypatch.setattr(svc._adb, "device_command", fake_push)
    asyncio.run(svc.push(local_file, "/sdcard/Pictures"))
    assert calls[0][0] == "push"
    assert calls[1][0] == "shell"


def test_entrypoint_accepts_positional_package_files():
    from waydroid_aio.entrypoint import parse_args

    args = parse_args(["/tmp/game.xapk", "/tmp/other.apk"])
    assert args.files == ["/tmp/game.xapk", "/tmp/other.apk"]
    assert args.instance is None


def test_apprun_has_dialog_fallbacks_pre_mkdir_fs_check_and_pkexec_cancel():
    text = APPRUN_SCRIPT.read_text(encoding="utf-8")
    for tool in ("zenity", "kdialog", "yad", "notify-send"):
        assert tool in text
    assert "_nearest_existing_dir" in text
    assert text.index('check_posix_fs "$FS_CHECK_TARGET"') < text.index(
        'mkdir -p "$AIO_HOME/images"'
    )
    assert '"$rc" -eq 126' in text
    assert '"$rc" -eq 127' in text
    assert 'cmp -s "$dbus_src" "$dbus_dst"' not in text
    assert "_dbus_policy_matches" in text


def test_apprun_dbus_policy_matches_rendered_username(tmp_path: Path):
    text = APPRUN_SCRIPT.read_text(encoding="utf-8")
    start = text.index("_dbus_policy_matches() {")
    end = text.index("\n}\n", start) + 3
    func_def = text[start:end]

    template_src = REPO / "runtime" / "dbus" / "id.waydro.Container.conf"
    template_text = template_src.read_text(encoding="utf-8")
    assert "@WAYDROID_AIO_USER@" in template_text

    installed_ok = tmp_path / "installed_ok.conf"
    installed_ok.write_text(
        template_text.replace("@WAYDROID_AIO_USER@", "alice"),
        encoding="utf-8",
    )
    installed_other = tmp_path / "installed_other.conf"
    installed_other.write_text(
        template_text.replace("@WAYDROID_AIO_USER@", "bob"),
        encoding="utf-8",
    )
    installed_raw = tmp_path / "installed_raw.conf"
    installed_raw.write_text(template_text, encoding="utf-8")

    def _run_match(dst: Path, user: str) -> int:
        proc = subprocess.run(
            [
                "sh",
                "-c",
                f'{func_def}\n_dbus_policy_matches "$1" "$2" "$3"',
                "sh",
                str(template_src),
                str(dst),
                user,
            ],
            check=False,
        )
        return proc.returncode

    assert _run_match(installed_ok, "alice") == 0
    assert _run_match(installed_other, "alice") != 0
    assert _run_match(installed_raw, "alice") != 0
    assert _run_match(tmp_path / "missing.conf", "alice") != 0

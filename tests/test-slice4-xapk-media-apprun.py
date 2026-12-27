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


def test_xapk_prefilter_extracts_only_selected_members_and_stages_in_aio_home(
    tmp_path, monkeypatch
):
    mod = _load_xapk_module()
    aio_home = tmp_path / "aio"
    monkeypatch.setenv("WAYDROID_AIO_HOME", str(aio_home))

    xapk = tmp_path / "prefilter.xapk"
    manifest = {
        "package_name": "com.example.prefilter",
        "split_apks": [
            {"file": "base.apk", "id": "base"},
            {"file": "config.x86_64.apk", "id": "x86_64"},
            {"file": "config.armeabi_v7a.apk", "id": "armv7"},
        ],
    }
    with zipfile.ZipFile(xapk, "w") as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
        zf.writestr("base.apk", b"BASE")
        zf.writestr("config.x86_64.apk", b"X86_64")
        zf.writestr("config.armeabi_v7a.apk", b"ARMV7_SHOULD_NOT_EXTRACT")
        zf.writestr("unused_extra.bin", b"EXTRA")

    extract_dir = tmp_path / "extract"
    plan = mod.plan_install(
        xapk, "192.168.240.112:5555", extract_dir=extract_dir, target_abis=["x86_64"]
    )
    assert [p.name for p in plan.apk_files] == ["base.apk", "config.x86_64.apk"]
    assert (extract_dir / "base.apk").is_file()
    assert (extract_dir / "config.x86_64.apk").is_file()
    # Unselected split, unused files, and manifest.json must NOT be extracted
    assert not (extract_dir / "config.armeabi_v7a.apk").exists()
    assert not (extract_dir / "unused_extra.bin").exists()
    assert not (extract_dir / "manifest.json").exists()

    # Staging cache dir resolves under WAYDROID_AIO_HOME/cache
    assert mod._staging_cache_dir() == aio_home / "cache"


def test_media_service_uses_single_batched_find_stat_command(monkeypatch):
    from waydroid_aio.core.media_service import MediaService

    svc = MediaService("192.168.240.112:5555")
    captured_scripts: list[str] = []

    async def fake_cmd(*args, **kwargs):
        captured_scripts.append(str(args[1]))
        return (
            b"directory\t4096\t/sdcard/Pictures/Screenshots\n"
            b"regular file\t102400\t/sdcard/Pictures/photo 1.jpg\n"
        )

    monkeypatch.setattr(svc._adb, "device_command", fake_cmd)
    entries = asyncio.run(svc.list_dir("/sdcard/Pictures"))
    assert len(captured_scripts) == 1
    assert "find" in captured_scripts[0]
    assert "stat -L" in captured_scripts[0]
    assert "wc -c" not in captured_scripts[0]
    assert len(entries) == 2
    assert entries[0].name == "Screenshots" and entries[0].is_dir and entries[0].size == 0
    assert entries[1].name == "photo 1.jpg" and not entries[1].is_dir and entries[1].size == 102400


def test_transfer_coordinator_lifecycle_retry_and_breadcrumbs(tmp_path):
    from waydroid_aio.core.transfer_coordinator import TransferCoordinator, build_breadcrumbs

    assert build_breadcrumbs("/sdcard/Pictures", "/sdcard/Pictures/2026/Vacation") == [
        ("Pictures", "/sdcard/Pictures"),
        ("2026", "/sdcard/Pictures/2026"),
        ("Vacation", "/sdcard/Pictures/2026/Vacation"),
    ]

    attempts = {"count": 0}

    class FakeMedia:
        def __init__(self, serial: str):
            self.serial = serial

        async def push(self, local_path: Path, remote_dir: str) -> None:
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise RuntimeError("transient adb error")

        async def pull(self, remote_path: str, local_dir: Path) -> Path:
            return local_dir / Path(remote_path).name

    async def _run():
        coord = TransferCoordinator(
            lambda: "192.168.240.112:5555",
            media_service_factory=FakeMedia,
        )
        sample = tmp_path / "pic.png"
        sample.write_bytes(b"PNG")
        t1 = coord.enqueue_push(sample, "/sdcard/Pictures")
        await asyncio.sleep(0.05)
        assert t1.status == "failed"
        assert "transient" in t1.error

        t2 = coord.retry_task(t1.id)
        assert t2 is not None
        await asyncio.sleep(0.05)
        assert t2.status == "completed"

    asyncio.run(_run())


def test_cold_launch_open_files_hooks_present():
    mgr_text = (
        APP_DIR / "waydroid_aio" / "ui" / "manager" / "instance_manager_window.py"
    ).read_text(encoding="utf-8")
    emu_text = (APP_DIR / "waydroid_aio" / "ui" / "emulator" / "emulator_window.py").read_text(
        encoding="utf-8"
    )
    assert "_initial_probe_done" in mgr_text
    assert "_pending_open_packages" in mgr_text
    assert "_launch_emulator_with_packages" in mgr_text
    assert "def handle_open_files(" in emu_text
    assert "_pending_open_packages" in emu_text

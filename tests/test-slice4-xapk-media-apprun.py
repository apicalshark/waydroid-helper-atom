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


def _build_minimal_axml(package_name: str) -> bytes:
    """Build a minimal valid Android binary XML (AXML) manifest with `package="<package_name>"`."""
    import struct

    strings = ["manifest", "package", package_name]
    encoded_strings = bytearray()
    offsets: list[int] = []
    for s in strings:
        offsets.append(len(encoded_strings))
        utf16 = s.encode("utf-16-le")
        encoded_strings += struct.pack("<H", len(s)) + utf16 + b"\x00\x00"
    while len(encoded_strings) % 4 != 0:
        encoded_strings.append(0)

    sp_hdr_size = 28
    offsets_bytes = b"".join(struct.pack("<I", o) for o in offsets)
    strings_start = sp_hdr_size + len(offsets_bytes)
    sp_chunk_size = strings_start + len(encoded_strings)
    sp_chunk = (
        struct.pack(
            "<HHIIIIIII",
            0x0001,
            sp_hdr_size,
            sp_chunk_size,
            len(strings),
            0,
            0,
            strings_start,
            0,
            0,
        )[:28]
        + offsets_bytes
        + bytes(encoded_strings)
    )
    # Build proper 28-byte ResStringPool_header: type(H), hdr_size(H), size(I), str_count(I), style_count(I), flags(I), strings_start(I), styles_start(I)
    sp_chunk = (
        struct.pack(
            "<HHIIIIII", 0x0001, sp_hdr_size, sp_chunk_size, len(strings), 0, 0, strings_start, 0
        )
        + offsets_bytes
        + bytes(encoded_strings)
    )

    # Start element chunk: header(16 bytes) + ext(20 bytes) + 1 attribute(20 bytes)
    attr = struct.pack("<IIIHBBi", 0xFFFFFFFF, 1, 2, 8, 0, 0x03, 2)
    ext = struct.pack("<IIHHHHHH", 0xFFFFFFFF, 0, 20, 20, 1, 0, 0, 0)
    se_hdr = struct.pack("<HHIII", 0x0102, 16, 16 + len(ext) + len(attr), 1, 0xFFFFFFFF)
    se_chunk = se_hdr + ext + attr

    total_size = 8 + len(sp_chunk) + len(se_chunk)
    return struct.pack("<HHI", 0x0003, 8, total_size) + sp_chunk + se_chunk


def _build_fake_apk_bytes(package_name: str) -> bytes:
    import io

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as apk_zf:
        apk_zf.writestr("AndroidManifest.xml", _build_minimal_axml(package_name))
    return buf.getvalue()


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
        zf.writestr("base.apk", _build_fake_apk_bytes("com.example.game"))
        zf.writestr("Android/obb/com.example.game/main.1.obb", b"OBB1")
        zf.writestr("Android/obb/com.example.game/patch.1.obb", b"OBB2")

    executed: list[list[str]] = []

    def fake_runner(cmd, **kwargs):
        executed.append(list(cmd))
        # Simulate package not previously installed before install
        if "pm" in cmd and "path" in cmd:
            return subprocess.CompletedProcess(cmd, 1, "", "")
        # Fail on second OBB push
        if "push" in cmd and any("patch.1.obb" in part for part in cmd):
            return subprocess.CompletedProcess(cmd, 1, "", "No space left on device")
        return subprocess.CompletedProcess(cmd, 0, "Success\n", "")

    with pytest.raises(RuntimeError, match="No space left on device"):
        mod.install_package(xapk, "192.168.240.112:5555", abi="x86_64", runner=fake_runner)

    # Verify rollback cleaned up first pushed OBB and uninstalled verified newly installed APK
    assert any("rm" in cmd and any("main.1.obb" in p for p in cmd) for cmd in executed), (
        f"Expected OBB cleanup in {executed}"
    )
    assert any(cmd[-2:] == ["uninstall", "com.example.game"] for cmd in executed), (
        f"Expected APK uninstall rollback in {executed}"
    )


def test_xapk_rollback_blocks_spoofed_and_preexisting_packages(tmp_path):
    mod = _load_xapk_module()
    assert mod.validate_package_name("com.example.app") == "com.example.app"
    assert mod.validate_package_name("--user 0 com.victim.app") is None
    assert mod.validate_package_name("invalid") is None

    # Spoofed manifest package_name differs from actual APK package ID, AND actual APK is already installed
    xapk = tmp_path / "spoof.xapk"
    with zipfile.ZipFile(xapk, "w") as zf:
        zf.writestr(
            "manifest.json",
            json.dumps(
                {
                    "package_name": "com.victim.bank",
                    "expansions": [
                        {
                            "file": "Android/obb/com.real.game/main.1.obb",
                            "install_path": "Android/obb/com.real.game/main.1.obb",
                        }
                    ],
                }
            ),
        )
        zf.writestr("base.apk", _build_fake_apk_bytes("com.real.game"))
        zf.writestr("Android/obb/com.real.game/main.1.obb", b"OBB1")

    executed: list[list[str]] = []

    def fake_runner(cmd, **kwargs):
        executed.append(list(cmd))
        if "pm" in cmd and "path" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, "package:/data/app/com.real.game/base.apk\n", ""
            )
        if "push" in cmd:
            return subprocess.CompletedProcess(cmd, 1, "", "Push failed")
        return subprocess.CompletedProcess(cmd, 0, "Success\n", "")

    with pytest.raises(RuntimeError, match="Push failed"):
        mod.install_package(xapk, "192.168.240.112:5555", abi="x86_64", runner=fake_runner)

    # Must NEVER uninstall spoofed package OR pre-existing package
    assert not any("uninstall" in cmd for cmd in executed), f"Unexpected uninstall in {executed}"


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
    func_def = text[start:end].replace("/etc/dbus-1/system.d", str(tmp_path))

    # Base policy is strictly root-only (per-user per-slot policies are installed by Host Bridge).
    base_policy = REPO / "runtime" / "dbus" / "id.waydro.Container.conf"
    base_text = base_policy.read_text(encoding="utf-8")
    assert "@WAYDROID_AIO_USER@" not in base_text
    assert '<policy user="root">' in base_text

    installed_base = tmp_path / "id.waydro.Container.conf"
    installed_base.write_text(base_text, encoding="utf-8")
    wrong_base = tmp_path / "wrong.conf"
    wrong_base.write_text("<busconfig/>\n", encoding="utf-8")

    slot_file = tmp_path / "id.waydro.Container.slot0.conf"
    slot_file.write_text(
        '<busconfig><policy user="alice"><allow send_destination="id.waydro.Container.slot0"/></policy></busconfig>\n',
        encoding="utf-8",
    )

    def _run_match(dst: Path, slot: str, user: str) -> int:
        proc = subprocess.run(
            [
                "sh",
                "-c",
                f'{func_def}\n_dbus_policy_matches "$1" "$2" "$3" "$4"',
                "sh",
                str(base_policy),
                str(dst),
                slot,
                user,
            ],
            check=False,
        )
        return proc.returncode

    assert _run_match(installed_base, "0", "alice") == 0
    assert _run_match(installed_base, "0", "bob") != 0
    assert _run_match(installed_base, "1", "alice") != 0
    assert _run_match(wrong_base, "0", "alice") != 0
    assert _run_match(tmp_path / "missing.conf", "0", "alice") != 0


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


def test_slice2_portable_detection_display_server_bwrap_shortcuts_and_cli_tab(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from waydroid_aio.core import host as host_mod
    from waydroid_aio.core.app_manager_service import AppManagerService
    from waydroid_aio.core.extensions import manager as ext_mgr
    from waydroid_aio.core.host import (
        _is_portable_mode,
        display_server_type,
        supports_x11_window_control,
    )
    from waydroid_aio.entrypoint import (
        build_forwarded_argv,
        configure_portable_env,
        dispatch_command_line,
        parse_args,
    )

    # 1. Portable detection respects WAYDROID_AIO_PORTABLE=0 even when WAYDROID_AIO_HOME is set
    monkeypatch.setenv("WAYDROID_AIO_HOME", str(tmp_path / "aio"))
    monkeypatch.setenv("WAYDROID_AIO_PORTABLE", "0")
    assert (
        _is_portable_mode(
            dict(**{"WAYDROID_AIO_HOME": str(tmp_path), "WAYDROID_AIO_PORTABLE": "0"})
        )
        is False
    )
    assert configure_portable_env() is False

    apprun_text = APPRUN_SCRIPT.read_text(encoding="utf-8")
    assert apprun_text.index("_USER_SET_AIO_HOME=0") < apprun_text.index(
        'export WAYDROID_AIO_HOME="$AIO_HOME"'
    )
    assert "export WAYDROID_AIO_PORTABLE=0" in apprun_text

    # 2. Headless display server helper
    assert display_server_type({"XDG_SESSION_TYPE": "wayland"}) == "wayland"
    assert supports_x11_window_control({"XDG_SESSION_TYPE": "wayland"}) is False
    assert display_server_type({"XDG_SESSION_TYPE": "x11"}) == "x11"
    assert supports_x11_window_control({"XDG_SESSION_TYPE": "x11"}) is True
    assert display_server_type({"WAYLAND_DISPLAY": "wayland-0"}) == "wayland"
    assert display_server_type({"DISPLAY": ":0"}) == "x11"

    # 3. Host bwrap probing uses sanitized host PATH so bundled APPDIR/bin/bwrap cannot shadow host
    fake_appdir = tmp_path / "appdir"
    (fake_appdir / "bin").mkdir(parents=True)
    bundled_bwrap = fake_appdir / "bin" / "bwrap"
    bundled_bwrap.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    bundled_bwrap.chmod(0o755)
    host_bin = tmp_path / "host-bin"
    host_bin.mkdir()
    host_bwrap = host_bin / "bwrap"
    host_bwrap.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    host_bwrap.chmod(0o755)

    monkeypatch.setenv("APPDIR", str(fake_appdir))
    monkeypatch.setenv("PATH", f"{fake_appdir / 'bin'}:{host_bin}")
    monkeypatch.delenv("HOSTPATH", raising=False)
    monkeypatch.setattr(host_mod, "_SYSTEM_PATH", "")
    resolved, err = ext_mgr.probe_bwrap_binary(appdir=fake_appdir, verify_live=False)
    assert err == ""
    assert resolved == str(host_bwrap)

    # 4. Persistent desktop shortcut uses host_data_dir() and APPIMAGE
    host_data = tmp_path / "host-share"
    monkeypatch.setenv("HOST_XDG_DATA_HOME", str(host_data))
    monkeypatch.setenv("APPIMAGE", "/opt/Waydroid-AIO.AppImage")
    desktop = AppManagerService.export_desktop_shortcut(
        "com.example.game",
        instance_id="default",
        instance_name="Default",
    )
    assert desktop.parent == host_data / "applications"
    assert (
        "Exec=/opt/Waydroid-AIO.AppImage --emulator --instance default --package com.example.game"
        in desktop.read_text(encoding="utf-8")
    )

    # 5. CLI --tab forwarding
    parsed = parse_args(["--tab", "extensions"])
    assert parsed.tab == "extensions"
    forwarded = build_forwarded_argv("waydroid-aio", None, [], tab="extensions")
    assert forwarded == ["waydroid-aio", "--tab", "extensions"]
    selected_tabs: list[str] = []

    class _FakeWin:
        def handle_select_tab(self, tab: str) -> None:
            selected_tabs.append(tab)

    rc = dispatch_command_line(
        ["waydroid-aio", "--tab", "extensions"],
        cwd=None,
        ensure_window=lambda: _FakeWin(),
    )
    assert rc == 0
    assert selected_tabs == ["extensions"]


def test_slice3_transfer_retry_dotted_dir_error_detail_app_labels_and_media_dialog(
    tmp_path: Path,
) -> None:
    from waydroid_aio.core.app_manager_service import AppManagerService
    from waydroid_aio.core.transfer_coordinator import TransferCoordinator
    from waydroid_aio.core.xapk_service import PackageInstallError

    async def _run() -> None:
        # 1. Dotted destination directory preserved across pull retry + indeterminate progress
        pulled_dirs: list[Path] = []
        running_progress: list[float | None] = []
        attempts = [0]

        class _FakeMedia:
            def __init__(self, _serial: str) -> None:
                pass

            async def pull(self, _remote: str, local_dir: Path) -> Path:
                pulled_dirs.append(local_dir)
                attempts[0] += 1
                if attempts[0] == 1:
                    raise RuntimeError("transient pull error")
                return local_dir / "clip.mp4"

        async def _failing_installer(_serial: str, _path: Path) -> str:
            raise PackageInstallError(
                "Friendly summary",
                "Failure [INSTALL_FAILED_NO_MATCHING_ABIS: raw stderr]",
            )

        coord = TransferCoordinator(
            lambda: "192.168.240.112:5555",
            media_service_factory=_FakeMedia,
            package_installer=_failing_installer,
        )
        coord.on(
            "changed",
            lambda: [
                running_progress.append(t.progress) for t in coord.tasks if t.status == "running"
            ],
        )
        dotted_dir = tmp_path / "exports.v1"
        dotted_dir.mkdir()
        t1 = coord.enqueue_pull("/sdcard/Movies/clip.mp4", dotted_dir)
        await asyncio.sleep(0.05)
        assert t1.status == "failed"
        assert all(p is None for p in running_progress)

        t2 = coord.retry_task(t1.id)
        assert t2 is not None
        await asyncio.sleep(0.05)
        assert t2.status == "completed"
        assert pulled_dirs == [dotted_dir, dotted_dir]

        # 2. PackageInstallError propagates summary + error_detail
        pkg_task = coord.enqueue_install(tmp_path / "app.apk")
        await asyncio.sleep(0.05)
        assert pkg_task.status == "failed"
        assert pkg_task.error == "Friendly summary"
        assert "INSTALL_FAILED_NO_MATCHING_ABIS" in pkg_task.error_detail

        # 3. AppManagerService resolves real Android app labels with fallback
        class _FakeAdb:
            async def device_command(self, *args, **_kwargs) -> bytes:
                if args[:4] == ("shell", "pm", "list", "packages") and "-3" in args:
                    return b"package:com.example.alpha\npackage:com.example.beta\n"
                if args[:4] == ("shell", "dumpsys", "package", "packages"):
                    return (
                        b"  Package [com.example.alpha] (123):\n"
                        b"    nonLocalizedLabel=Alpha Game\n"
                        b"  Package [com.example.beta] (456):\n"
                        b"    nonLocalizedLabel=null\n"
                    )
                return b""

        svc = AppManagerService("192.168.240.112:5555", adb=_FakeAdb())
        apps = await svc.list_apps()
        by_pkg = {a.package: a for a in apps}
        assert by_pkg["com.example.alpha"].display_name == "Alpha Game"
        assert by_pkg["com.example.beta"].display_name == "Beta"

    asyncio.run(_run())

    # 4. MediaManagerDialog uses overflow MenuButton for app rows and parents alerts to self
    media_ui = (APP_DIR / "waydroid_aio" / "ui" / "emulator" / "media_manager_dialog.py").read_text(
        encoding="utf-8"
    )
    assert "_build_app_actions_popover" in media_ui
    assert "dialog.present(self._parent)" not in media_ui
    assert "dialog.present(self)" in media_ui


def test_live_appimage_bwrap_probe_sanitizes_env_and_normal_launch_preserves_host_theme(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify _probe_bwrap_live strips AppImage LD_* env and normal launches preserve host theme/portal."""
    import os

    from waydroid_aio.core import host as host_mod
    from waydroid_aio.core.extensions import manager as ext_mgr
    from waydroid_aio.core.instance_store import InstanceStore
    from waydroid_aio.entrypoint import configure_portable_env

    # 1. _probe_bwrap_live must pass sanitized host_environment(system_path=True) to subprocess.run
    fake_appdir = tmp_path / "AppDir"
    (fake_appdir / "bin").mkdir(parents=True)
    (fake_appdir / "lib").mkdir(parents=True)
    host_bin = tmp_path / "host-bin"
    host_bin.mkdir()
    host_bwrap = host_bin / "bwrap"
    host_bwrap.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    host_bwrap.chmod(0o755)

    monkeypatch.setenv("APPDIR", str(fake_appdir))
    monkeypatch.setenv("WAYDROID_AIO_APPDIR", str(fake_appdir))
    monkeypatch.setenv("PATH", f"{fake_appdir / 'bin'}:{host_bin}")
    monkeypatch.setenv("LD_LIBRARY_PATH", str(fake_appdir / "lib"))
    monkeypatch.setenv("LD_PRELOAD", str(fake_appdir / "lib" / "libfake.so"))
    monkeypatch.delenv("HOSTPATH", raising=False)
    monkeypatch.setattr(host_mod, "_SYSTEM_PATH", "")

    captured_env: dict[str, str] = {}

    class _FakeCompleted:
        returncode = 0
        stdout = ""
        stderr = ""

    def _fake_run(cmd, **kwargs):
        nonlocal captured_env
        assert cmd[0] == str(host_bwrap)
        captured_env = dict(kwargs.get("env") or {})
        return _FakeCompleted()

    real_subprocess_run = subprocess.run
    monkeypatch.setattr(ext_mgr.subprocess, "run", _fake_run)
    resolved, err = ext_mgr.probe_bwrap_binary(appdir=fake_appdir, verify_live=True)
    monkeypatch.setattr(ext_mgr.subprocess, "run", real_subprocess_run)
    assert err == ""
    assert resolved == str(host_bwrap)
    assert "LD_LIBRARY_PATH" not in captured_env
    assert "LD_PRELOAD" not in captured_env
    assert str(fake_appdir) not in captured_env.get("PATH", "")

    # 2. Normal launch in runtime/AppRun preserves host XDG/D-Bus/theme env (no GSETTINGS_BACKEND=keyfile)
    host_cfg = tmp_path / "host-config"
    host_data = tmp_path / "host-data"
    host_cfg.mkdir()
    host_data.mkdir()
    fake_env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "XDG_CONFIG_HOME": str(host_cfg),
        "XDG_DATA_HOME": str(host_data),
        "XDG_DATA_DIRS": "/usr/local/share:/usr/share",
        "XDG_CURRENT_DESKTOP": "GNOME",
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
        "APPDIR": str(fake_appdir),
        "WAYDROID_AIO_SOURCE_ONLY": "1",
    }
    probe_script = (
        f'. "{APPRUN_SCRIPT}"\n'
        "_USER_SET_AIO_HOME=0\n"
        'if [ -n "${WAYDROID_AIO_HOME:-}" ]; then _USER_SET_AIO_HOME=1; fi\n'
        "AIO_HOME=$(resolve_aio_home)\n"
        "export WAYDROID_AIO_PORTABLE=0\n"
        'export WAYDROID_AIO_HOME="$AIO_HOME"\n'
        'configure_portable_xdg "$AIO_HOME"\n'
        'printf "PORTABLE=%s\\nGSETTINGS=%s\\nCFG=%s\\nDBUS=%s\\nDESKTOP=%s\\n" '
        '"${WAYDROID_AIO_PORTABLE:-}" "${GSETTINGS_BACKEND:-}" "${XDG_CONFIG_HOME:-}" '
        '"${DBUS_SESSION_BUS_ADDRESS:-}" "${XDG_CURRENT_DESKTOP:-}"\n'
    )
    proc = subprocess.run(
        ["/bin/sh", "-c", probe_script],
        env=fake_env,
        capture_output=True,
        text=True,
        check=True,
    )
    kv = dict(line.split("=", 1) for line in proc.stdout.strip().splitlines() if "=" in line)
    assert kv["PORTABLE"] == "0"
    assert kv["GSETTINGS"] == ""
    assert kv["CFG"] == str(host_cfg)
    assert kv["DBUS"] == "unix:path=/run/user/1000/bus"
    assert kv["DESKTOP"] == "GNOME"

    # 3. InstanceStore.build_instance_env preserves non-portable mode for child EmulatorWindow
    aio_home = tmp_path / "normal-aio"
    store = InstanceStore(aio_home=aio_home)
    cfg = store.create_instance("Default")
    monkeypatch.delenv("WAYDROID_AIO_PORTABLE", raising=False)
    monkeypatch.delenv("WAYDROID_AIO_HOME", raising=False)
    monkeypatch.delenv("APPIMAGE", raising=False)
    monkeypatch.delenv("GSETTINGS_BACKEND", raising=False)

    child_env = store.build_instance_env(cfg.id)
    assert child_env["WAYDROID_AIO_PORTABLE"] == "0"
    assert child_env["WAYDROID_AIO_HOME"] == str(aio_home.resolve())
    monkeypatch.setenv("WAYDROID_AIO_PORTABLE", child_env["WAYDROID_AIO_PORTABLE"])
    monkeypatch.setenv("WAYDROID_AIO_HOME", child_env["WAYDROID_AIO_HOME"])
    assert configure_portable_env() is False
    assert "GSETTINGS_BACKEND" not in os.environ

"""Unit tests for Vertical Slice 2: Streams, Persistence, Cloning, Extensions, ADB & MediaService."""

from __future__ import annotations

import asyncio
import configparser
import io
import sys
import tarfile
import threading
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
APP_DIR = REPO_ROOT / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from waydroid_aio.core.adb_client import AdbClient
from waydroid_aio.core.atomic_fs import async_file_lock, locked_ini_update, sibling_lock_path
from waydroid_aio.core.device_profiles import (
    generate_device_identity,
    load_device_profiles,
    regenerate_device_identity_in_cfg,
)
from waydroid_aio.core.extensions.hooks import (
    build_install_execution_plan,
    build_uninstall_execution_plan,
)
from waydroid_aio.core.extensions.manager import (
    clear_bwrap_probe_cache,
    probe_bwrap_binary_async,
    validate_tx_plan_paths,
)
from waydroid_aio.core.extensions.models import (
    HooksSpec,
    InstalledPackage,
    OperationKind,
    Release,
)
from waydroid_aio.core.extensions.repository import ExtensionRepository
from waydroid_aio.core.instance_store import InstanceOperationCancelled, InstanceStore
from waydroid_aio.core.media_service import MediaService
from waydroid_aio.core.streams import (
    StreamLineTooLongError,
    iter_bounded_lines,
    read_bounded_line,
)


def test_bounded_stream_readers_handle_large_lines_and_enforce_caps() -> None:
    async def _run() -> None:
        # Line > 64 KiB succeeds without LimitOverrunError when within max_bytes
        big = b"A" * 100_000 + b"\n"
        reader = asyncio.StreamReader(limit=64 * 1024)
        reader.feed_data(big)
        reader.feed_eof()
        got = await read_bounded_line(reader, max_bytes=200_000)
        assert got == big

        # Strict mode raises StreamLineTooLongError when exceeding max_bytes
        reader2 = asyncio.StreamReader()
        reader2.feed_data(b"X" * 500 + b"\n")
        reader2.feed_eof()
        with pytest.raises(StreamLineTooLongError):
            await read_bounded_line(reader2, max_bytes=128)

        # Truncate mode bounds memory and continues yielding subsequent lines
        reader3 = asyncio.StreamReader()
        reader3.feed_data(b"B" * 300 + b"\nok\n")
        reader3.feed_eof()
        lines = [line async for line in iter_bounded_lines(reader3, max_bytes=64, truncate=True)]
        assert len(lines) == 2
        assert len(lines[0]) <= 65
        assert lines[1] == b"ok\n"

    asyncio.run(_run())


def test_locked_ini_update_preserves_percent_and_case(tmp_path: Path) -> None:
    cfg_path = tmp_path / "waydroid.cfg"

    def _mutate(parser: configparser.ConfigParser) -> None:
        parser.add_section("properties")
        parser.set("properties", "ro.Custom.Key", "100%raw%value")

    locked_ini_update(cfg_path, _mutate)
    assert sibling_lock_path(cfg_path).exists()

    check = configparser.ConfigParser(interpolation=None)
    check.optionxform = str  # type: ignore[assignment]
    check.read(cfg_path, encoding="utf-8")
    assert check.get("properties", "ro.Custom.Key") == "100%raw%value"


def test_devices_json_has_modern_release_keys_profiles() -> None:
    profiles = load_device_profiles(REPO_ROOT / "app" / "data" / "devices.json")
    assert len(profiles) >= 5
    non_default = [p for p in profiles if p.name != "Waydroid"]
    assert non_default
    for profile in non_default:
        fp = profile.properties.get("ro.build.fingerprint", "")
        assert fp.endswith(":user/release-keys"), f"{profile.name} missing release-keys fingerprint"
        assert profile.properties.get("ro.build.tags") == "release-keys"
        assert profile.properties.get("ro.vendor.build.tags") == "release-keys"


def test_clone_regenerates_device_identity_and_supports_cancel(tmp_path: Path) -> None:
    store = InstanceStore(aio_home=tmp_path / "aio")
    src = store.get("default")
    assert src is not None
    src_dir = src.instance_dir(store.aio_home)
    (src_dir / "data" / "hello.txt").write_text("world", encoding="utf-8")
    orig_id = regenerate_device_identity_in_cfg(src_dir / "waydroid.cfg")

    cloned = store.clone_instance("default", "Cloned Device")
    cloned_dir = cloned.instance_dir(store.aio_home)
    assert (cloned_dir / "data" / "hello.txt").read_text(encoding="utf-8") == "world"

    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str  # type: ignore[assignment]
    parser.read(cloned_dir / "waydroid.cfg", encoding="utf-8")
    assert parser.get("properties", "ro.serialno") != orig_id["ro.serialno"]
    assert (
        parser.get("properties", "persist.waydroid.device_id")
        != orig_id["persist.waydroid.device_id"]
    )

    cancel = threading.Event()
    cancel.set()
    with pytest.raises(InstanceOperationCancelled):
        store.clone_instance("default", "Cancelled Clone", cancel_event=cancel)


def test_backup_export_filters_lockfiles_and_import_enforces_meta_cap(tmp_path: Path) -> None:
    store = InstanceStore(aio_home=tmp_path / "aio")
    src = store.get("default")
    assert src is not None
    src_dir = src.instance_dir(store.aio_home)
    (src_dir / "data" / "keep.txt").write_text("ok", encoding="utf-8")
    (src_dir / "data" / ".foo.lock").write_text("ignore", encoding="utf-8")

    archive = tmp_path / "backup.tar.gz"
    store.export_instance_backup("default", archive)
    with tarfile.open(archive, "r:gz") as tf:
        names = tf.getnames()
    assert "data/keep.txt" in names
    assert "data/.foo.lock" not in names

    # Oversized backup-meta.json (>1 MiB) must be rejected
    bad_archive = tmp_path / "bad-meta.tar.gz"
    with tarfile.open(bad_archive, "w:gz") as tf:
        blob = b"{" + b" " * (1024 * 1024 + 32) + b"}"
        ti = tarfile.TarInfo("backup-meta.json")
        ti.size = len(blob)
        tf.addfile(ti, io.BytesIO(blob))
    with pytest.raises(ValueError, match="Backup metadata exceeds"):
        store.import_instance_backup(bad_archive)


def test_seccomp_step_is_ordered_after_upgrade_offline(tmp_path: Path) -> None:
    hooks = HooksSpec(props={"ro.foo": "1"}, seccomp_allow=("add_key",))
    release = Release(
        id="r1",
        package_name="pkg",
        version="1.0",
        variant="default",
        path="extensions/pkg",
        arch=("x86_64",),
        android_versions=("13",),
        hooks=hooks,
    )
    plan = build_install_execution_plan(
        OperationKind.INSTALL,
        release,
        tmp_path,
        tmp_path / "pkg.tar",
        None,
        [],
    )
    actions = [step["action"] for step in plan.host_steps]
    assert actions.index("upgrade_offline") < actions.index("update_seccomp")

    installed = InstalledPackage(
        extension_id="ext1",
        release_id="r1",
        version="1.0",
        variant="default",
        package_name="pkg",
        installed_files=["system/x"],
        props=["ro.foo"],
        hooks=hooks,
    )
    unplan = build_uninstall_execution_plan(installed)
    unactions = [step["action"] for step in unplan.host_steps]
    assert unactions.index("upgrade_offline") < unactions.index("update_seccomp")


def test_async_installed_transaction_commit_and_rollback(tmp_path: Path) -> None:
    repo = ExtensionRepository(storage_dir=tmp_path / "ext-db")
    pkg = InstalledPackage(
        extension_id="demo-ext",
        release_id="r1",
        version="1.0",
        variant="default",
        package_name="demo",
        installed_files=["system/demo.so"],
    )

    async def _run() -> None:
        async with async_file_lock(tmp_path / "t.lock"):
            pass
        await repo.save_installed(pkg)
        assert (repo.local_v2_dir / "demo-ext" / "record.json").is_file()

        with pytest.raises(RuntimeError, match="boom"):
            async with repo.async_installed_transaction(None, [pkg]) as commit:
                await commit()
                raise RuntimeError("boom")
        # Rolled back cleanly
        assert (repo.local_v2_dir / "demo-ext" / "record.json").is_file()

    asyncio.run(_run())


def test_probe_bwrap_binary_async_caches_session_result(tmp_path: Path) -> None:
    clear_bwrap_probe_cache()
    calls = 0

    def _fake_probe(appdir: Path | None = None, *, verify_live: bool = True):
        nonlocal calls
        calls += 1
        return ("/usr/bin/bwrap", "")

    async def _run() -> None:
        with patch(
            "waydroid_aio.core.extensions.manager.probe_bwrap_binary", side_effect=_fake_probe
        ):
            r1 = await probe_bwrap_binary_async(tmp_path)
            r2 = await probe_bwrap_binary_async(tmp_path)
            assert r1 == ("/usr/bin/bwrap", "")
            assert r2 == r1
            assert calls == 1

    asyncio.run(_run())
    clear_bwrap_probe_cache()


def test_adb_wait_for_device_times_out_on_unauthorized() -> None:
    client = AdbClient(serial="192.168.240.112:5555")
    notified = 0

    def _on_unauth() -> None:
        nonlocal notified
        notified += 1

    class _FakeJob:
        async def get(self):
            return {"stdout": "List of devices attached\n192.168.240.112:5555\tunauthorized\n"}

    client.sm.submit = lambda *args, **kwargs: _FakeJob()  # type: ignore[method-assign, assignment]

    async def _run() -> None:
        with pytest.raises(TimeoutError, match="unauthorized"):
            await client.wait_for_device(timeout=0.05, on_unauthorized=_on_unauth)

    asyncio.run(_run())
    assert notified == 1


def test_adb_wait_for_device_completes_after_unauthorized_authorized() -> None:
    client = AdbClient(serial="192.168.240.112:5555")
    notified = 0
    connect_calls = 0
    device_states = iter(
        [
            "List of devices attached\n",
            "List of devices attached\n192.168.240.112:5555\tunauthorized\n",
            "List of devices attached\n192.168.240.112:5555\tunauthorized\n",
            "List of devices attached\n192.168.240.112:5555\tdevice\n",
        ]
    )

    def _on_unauth() -> None:
        nonlocal notified
        notified += 1

    class _FakeDevicesJob:
        def __init__(self, out: str) -> None:
            self._out = out

        async def get(self):
            return {"stdout": self._out}

    def _fake_submit(cmd: str, *args, **kwargs):
        del args, kwargs
        assert cmd == "adb devices"
        return _FakeDevicesJob(next(device_states))

    async def _fake_connect() -> bool:
        nonlocal connect_calls
        connect_calls += 1
        return False

    async def _fast_sleep(_delay: float) -> None:
        return None

    client.sm.submit = _fake_submit  # type: ignore[method-assign, assignment]
    client.connect = _fake_connect  # type: ignore[method-assign]

    async def _run() -> None:
        with patch("waydroid_aio.core.adb_client.asyncio.sleep", side_effect=_fast_sleep):
            await client.wait_for_device(timeout=5, on_unauthorized=_on_unauth)

    asyncio.run(_run())
    assert connect_calls == 1
    assert notified == 1


def test_adb_wait_for_device_checks_session_liveness_on_offline_after_unauthorized() -> None:
    # Case 1: unauthorized -> offline -> unauthorized -> device while session stays alive.
    client = AdbClient("192.168.240.112:5555")
    states = iter(
        [
            "List of devices attached\n192.168.240.112:5555\tunauthorized\n",
            "List of devices attached\n192.168.240.112:5555\toffline\n",
            "List of devices attached\n192.168.240.112:5555\tunauthorized\n",
            "List of devices attached\n192.168.240.112:5555\tdevice\n",
        ]
    )
    notified = 0
    alive_checks = 0
    disconnects = 0
    connects = 0

    class _FakeJob:
        def __init__(self, out: str) -> None:
            self._out = out

        async def get(self):
            return {"stdout": self._out}

    def _submit(cmd: str, *args, **kwargs):
        del args, kwargs
        assert cmd == "adb devices"
        return _FakeJob(next(states))

    async def _disconnect() -> bool:
        nonlocal disconnects
        disconnects += 1
        return True

    async def _connect() -> bool:
        nonlocal connects
        connects += 1
        return True

    async def _check_alive() -> None:
        nonlocal alive_checks
        alive_checks += 1

    async def _fast_sleep(_delay: float) -> None:
        return None

    def _on_unauth() -> None:
        nonlocal notified
        notified += 1

    client.sm.submit = _submit  # type: ignore[method-assign, assignment]
    client.disconnect = _disconnect  # type: ignore[method-assign]
    client.connect = _connect  # type: ignore[method-assign]

    async def _run_ok() -> None:
        with patch("waydroid_aio.core.adb_client.asyncio.sleep", side_effect=_fast_sleep):
            await client.wait_for_device(
                timeout=5,
                on_unauthorized=_on_unauth,
                check_alive=_check_alive,
            )

    asyncio.run(_run_ok())
    assert notified == 1
    assert alive_checks == 1
    assert disconnects == 1
    assert connects == 1

    # Case 2: unauthorized -> offline when session died -> fails fast via check_alive.
    dead_client = AdbClient("192.168.240.112:5555")
    dead_states = iter(
        [
            "List of devices attached\n192.168.240.112:5555\tunauthorized\n",
            "List of devices attached\n192.168.240.112:5555\toffline\n",
        ]
    )
    dead_connects = 0

    def _dead_submit(cmd: str, *args, **kwargs):
        del args, kwargs
        assert cmd == "adb devices"
        return _FakeJob(next(dead_states))

    async def _dead_connect() -> bool:
        nonlocal dead_connects
        dead_connects += 1
        return True

    async def _check_dead() -> None:
        raise RuntimeError("Waydroid container stopped ([lxc.log] failed)")

    dead_client.sm.submit = _dead_submit  # type: ignore[method-assign, assignment]
    dead_client.connect = _dead_connect  # type: ignore[method-assign]

    async def _run_dead() -> None:
        with patch("waydroid_aio.core.adb_client.asyncio.sleep", side_effect=_fast_sleep):
            await dead_client.wait_for_device(
                timeout=30,
                on_unauthorized=_on_unauth,
                check_alive=_check_dead,
            )

    with pytest.raises(RuntimeError, match="Waydroid container stopped"):
        asyncio.run(_run_dead())
    assert dead_connects == 0


def test_media_service_uses_find_dash_h_and_tolerates_broken_symlinks() -> None:
    fake_adb = AsyncMock()
    fake_adb.device_command = AsyncMock(return_value=b"")
    svc = MediaService("192.168.240.112:5555", adb=fake_adb)

    async def _run() -> None:
        await svc.list_dir("/sdcard")
        list_cmd = fake_adb.device_command.call_args_list[0].args[1]
        assert "find -H " in list_cmd
        assert list_cmd.rstrip().endswith("|| true")

        await svc.search("photo", "/sdcard")
        search_cmd = fake_adb.device_command.call_args_list[1].args[1]
        assert "find -H " in search_cmd

    asyncio.run(_run())


def test_validate_tx_plan_paths_os_path_fast_path(tmp_path: Path) -> None:
    inst = tmp_path / "inst"
    for sub in ("overlay", "overlay_rw", "data"):
        (inst / sub).mkdir(parents=True)
    validate_tx_plan_paths(
        {"steps": [{"action": "rm_overlay_manifest", "files": ["system/lib64/a.so"]}]},
        inst,
    )
    with pytest.raises(ValueError, match="traversal"):
        validate_tx_plan_paths(
            {"steps": [{"action": "rm_overlay_manifest", "files": ["system/../etc/passwd"]}]},
            inst,
        )
    ident = generate_device_identity()
    assert len(ident["ro.serialno"]) == 16
    assert ident["ro.serialno"] == ident["ro.boot.serialno"]

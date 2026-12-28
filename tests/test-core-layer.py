"""Tests for the headless zero-GTK `waydroid_aio.core` layer."""

from __future__ import annotations

import ast
import asyncio
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
APP_DIR = REPO / "app"
CORE_DIR = APP_DIR / "waydroid_aio" / "core"

if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))


EXPECTED_MODULES = (
    "__init__.py",
    "log.py",
    "host.py",
    "subprocess_manager.py",
    "instance_store.py",
    "instance_service.py",
    "bridge_client.py",
    "adb_client.py",
    "xapk_service.py",
    "sync_bus.py",
    "gsf_service.py",
    "perf_metrics.py",
    "media_service.py",
)


def test_core_has_zero_gi_imports():
    """AST scan: every file in app/waydroid_aio/core/** must have zero gi/waydroid_helper imports."""
    assert CORE_DIR.is_dir(), f"Missing core directory: {CORE_DIR}"
    py_files = sorted(CORE_DIR.rglob("*.py"))
    found_names = {p.name for p in py_files if p.parent == CORE_DIR}
    for expected in EXPECTED_MODULES:
        assert expected in found_names, f"Missing core module: {expected}"

    forbidden_roots = {"gi", "waydroid_helper", "compat_widget"}
    for path in py_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    assert root not in forbidden_roots, f"Forbidden import {alias.name!r} in {path}"
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    root = node.module.split(".")[0]
                    assert root not in forbidden_roots, (
                        f"Forbidden from-import {node.module!r} in {path}"
                    )


def test_instance_store_corrupted_json_fallback(tmp_path):
    """Corrupted instances.json must fall back cleanly to default slot 0 and preserve schema v1."""
    from waydroid_aio.core.instance_store import InstanceStore, sanitize_instance_id

    assert sanitize_instance_id("  My Game #1! ") == "my-game-1"

    manifest = tmp_path / "instances.json"
    manifest.write_text("{not valid json!!!", encoding="utf-8")

    store = InstanceStore(aio_home=tmp_path)
    instances = store.list_instances()
    assert len(instances) == 1
    default = instances[0]
    assert default.id == "default"
    assert default.slot == 0
    assert default.dbus_name == "id.waydro.Container"
    assert default.subnet_prefix == "192.168.240"

    saved = json.loads(manifest.read_text(encoding="utf-8"))
    assert saved["version"] == 1
    assert len(saved["instances"]) == 1
    assert saved["instances"][0]["id"] == "default"

    second = store.create_instance("Farm Bot", width=1280, height=720, dpi=160)
    assert second.slot == 1
    assert second.dbus_name == "id.waydro.Container.slot1"
    assert second.subnet_prefix == "192.168.241"
    assert (tmp_path / "instances" / second.id / "helper-config").is_dir()


def test_instance_service_dbus_and_env(tmp_path, monkeypatch):
    """InstanceService must compute slot-scoped D-Bus names, subnets, env, and parse status."""
    from waydroid_aio.core.instance_service import (
        ConfigManager,
        InstanceService,
        SessionInfo,
        SessionState,
    )

    monkeypatch.setenv("WAYDROID_AIO_HOME", str(tmp_path))
    monkeypatch.setenv("WAYDROID_AIO_INSTANCE_DIR", str(tmp_path / "instances" / "alt"))

    svc0 = InstanceService(instance_id="default", slot=0)
    assert svc0.dbus_name == "id.waydro.Container"
    assert svc0.subnet_prefix == "192.168.240"
    assert svc0.adb_serial_for_ip("192.168.240.112") == "192.168.240.112:5555"
    assert svc0.adb_serial_for_ip("192.168.240.112:5555") == "192.168.240.112:5555"
    assert svc0.adb_serial_for_ip(None) is None

    svc2 = InstanceService(instance_id="alt", slot=2)
    assert svc2.dbus_name == "id.waydro.Container.slot2"
    assert svc2.subnet_prefix == "192.168.242"
    env = svc2.instance_env(extra={"CUSTOM": "1"})
    assert env["WAYDROID_AIO_INSTANCE"] == "alt"
    assert env["WAYDROID_AIO_SLOT"] == "2"
    assert env["WAYDROID_AIO_DBUS_NAME"] == "id.waydro.Container.slot2"
    assert env["WAYDROID_AIO_HOME"] == str(tmp_path)
    assert env["LC_ALL"] == "C"
    assert env["CUSTOM"] == "1"

    info = SessionInfo.from_output(
        "Container service:\tRUNNING\nSession:\tRUNNING\nContainer:\tRUNNING\nWayland display:\twayland-0\nIP address:\t192.168.242.112\n"
    )
    assert info.state == SessionState.RUNNING
    assert info.wayland_display == "wayland-0"
    assert info.ip_address == "192.168.242.112"
    assert info.container_state == "RUNNING"
    assert info.container_service_state == "RUNNING"

    stopped_container = SessionInfo.from_output(
        "Container service:\tRUNNING\nSession:\tRUNNING\nContainer:\tSTOPPED\nWayland display:\taio-1/wayland-0\nIP address:\tUNKNOWN\n"
    )
    assert stopped_container.state == SessionState.RUNNING
    assert stopped_container.container_state == "STOPPED"
    assert stopped_container.container_service_state == "RUNNING"
    assert stopped_container.ip_address is None

    stopped_service = SessionInfo.from_output(
        "Container service:\tSTOPPED\nSession:\tSTOPPED\nVendor type:\tMAINLINE\n"
    )
    assert stopped_service.state == SessionState.STOPPED
    assert stopped_service.container_service_state == "STOPPED"
    assert stopped_service.container_state is None

    uninit = SessionInfo.from_output('WayDroid is not initialized, run "waydroid init"')
    assert uninit.state == SessionState.UNINITIALIZED

    cfg_mgr = ConfigManager(instance_id="alt", slot=2)
    assert cfg_mgr.load_config() is True
    cfg_mgr.set("properties", "persist.waydroid.multi_windows", "true")
    assert cfg_mgr.get("properties", "persist.waydroid.multi_windows") == "true"
    assert cfg_mgr.save_config() is True
    assert (tmp_path / "instances" / "alt" / "waydroid.cfg").is_file()


def test_bridge_client_builds_expected_argv(tmp_path):
    """BridgeClient.build_argv must produce exact pkexec waydroid-aio-bridge invocations."""
    from waydroid_aio.core.bridge_client import BridgeClient
    from waydroid_aio.core.instance_store import InstanceConfig

    appdir = tmp_path / "AppDir"
    (appdir / "bin").mkdir(parents=True)
    bridge_bin = appdir / "bin" / "waydroid-aio-bridge"
    bridge_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    aio_home = tmp_path / "aio-home"

    client = BridgeClient(appdir=appdir, aio_home=aio_home)

    argv_single = client.build_argv(
        "ensure-instance",
        instance="default",
        slot=0,
        uid=1000,
        gid=1000,
    )
    assert argv_single == [
        "pkexec",
        str(bridge_bin),
        "ensure-instance",
        "--appdir",
        str(appdir),
        "--aio-home",
        str(aio_home),
        "--instance",
        "default",
        "--slot",
        "0",
        "--uid",
        "1000",
        "--gid",
        "1000",
    ]

    cfgs = [
        InstanceConfig(id="default", name="Default", slot=0),
        InstanceConfig(id="farm", name="Farm", slot=1),
    ]
    argv_multi = client.build_argv(
        "ensure-instances",
        instances=cfgs,
        uid=1000,
        gid=1000,
    )
    assert argv_multi == [
        "pkexec",
        str(bridge_bin),
        "ensure-instances",
        "--appdir",
        str(appdir),
        "--aio-home",
        str(aio_home),
        "--instances",
        "default:0,farm:1",
        "--uid",
        "1000",
        "--gid",
        "1000",
    ]

    plan_path = tmp_path / "plan.json"
    argv_tx = client.build_argv(
        "run-ext-tx",
        instance="farm",
        slot=1,
        plan=plan_path,
    )
    assert argv_tx == [
        "pkexec",
        str(bridge_bin),
        "run-ext-tx",
        "--appdir",
        str(appdir),
        "--aio-home",
        str(aio_home),
        "--instance",
        "farm",
        "--slot",
        "1",
        "--plan",
        str(plan_path),
    ]

    argv_init = client.build_argv(
        "init-images",
        instance="default",
        slot=0,
        system_type="GAPPS",
        uid=1000,
        gid=1000,
        images_path=tmp_path / "custom-imgs",
    )
    assert "--system-type" in argv_init and "GAPPS" in argv_init
    assert "--images-path" in argv_init and str(tmp_path / "custom-imgs") in argv_init


def test_xapk_service_supported_extensions():
    """xapk_service must recognize all supported package extensions case-insensitively."""
    from waydroid_aio.core.xapk_service import (
        SUPPORTED_EXTENSIONS,
        is_supported_package,
        resolve_xapk_installer,
    )

    assert SUPPORTED_EXTENSIONS == (".apk", ".apks", ".apkm", ".xapk")
    for ext in (".apk", ".APK", ".apks", ".apkm", ".xapk", ".XAPK"):
        assert is_supported_package(Path(f"/tmp/game{ext}")) is True
    for bad in (".zip", ".tar.gz", ".txt", ""):
        assert is_supported_package(Path(f"/tmp/file{bad}")) is False
    assert isinstance(resolve_xapk_installer(), str) and resolve_xapk_installer()


def test_sync_bus_roundtrip(tmp_path):
    """SyncBus Hub + Client must discover peers and deliver SyncEvents over Unix socket."""
    from waydroid_aio.core.sync_bus import SyncBus, SyncEvent

    sock = tmp_path / "sync.sock"

    async def scenario():
        hub_bus = SyncBus("inst-a", slot=0, socket_path=sock)
        peer_bus = SyncBus("inst-b", slot=1, socket_path=sock)

        received: list[SyncEvent] = []
        got_event = asyncio.Event()

        def handle(ev: SyncEvent) -> None:
            received.append(ev)
            got_event.set()

        peer_bus.on_event(handle)
        await hub_bus.start()
        await peer_bus.start()

        # Wait briefly for peer list broadcast
        for _ in range(40):
            if "inst-b" in hub_bus.list_peers() and "inst-a" in peer_bus.list_peers():
                break
            await asyncio.sleep(0.025)

        assert "inst-b" in hub_bus.list_peers()
        assert "inst-a" in peer_bus.list_peers()

        hub_bus.set_targets({"inst-b"})
        hub_bus.set_jitter_ms(0)
        await hub_bus.broadcast(SyncEvent(kind="touch", payload={"nx": 0.5, "ny": 0.5}))

        await asyncio.wait_for(got_event.wait(), timeout=2.0)
        assert len(received) == 1
        assert received[0].kind == "touch"
        assert received[0].payload == {"nx": 0.5, "ny": 0.5}

        await peer_bus.stop()
        await hub_bus.stop()

    asyncio.run(scenario())


def test_perf_metrics_sample():
    """PerfMetricsCollector.sample() must return a valid PerfSnapshot without root."""
    from waydroid_aio.core.perf_metrics import PerfMetricsCollector, PerfSnapshot

    collector = PerfMetricsCollector(slot=0)
    snap = collector.sample()
    assert isinstance(snap, PerfSnapshot)
    assert isinstance(snap.cpu_percent, float)
    assert isinstance(snap.ram_mb, float)
    assert isinstance(snap.gpu_driver, str) and len(snap.gpu_driver) > 0
    assert snap.cpu_percent >= 0.0
    assert snap.ram_mb >= 0.0


def test_host_and_logger_and_gsf_and_media_imports(tmp_path, monkeypatch):
    """Verify host.py, log.py, gsf_service.py, adb_client.py, media_service.py interfaces."""
    import logging

    from waydroid_aio.core.adb_client import AdbClient
    from waydroid_aio.core.gsf_service import clear_google_services, retrieve_gsf_id
    from waydroid_aio.core.host import (
        APP_ID,
        adb_environment,
        bundled_environment,
        bundled_tool_path,
        host_environment,
        is_bundled_aio_tool,
        system_command,
    )
    from waydroid_aio.core.log import logger
    from waydroid_aio.core.media_service import MediaEntry, MediaService
    from waydroid_aio.core.subprocess_manager import SubprocessError, SubprocessManager

    assert APP_ID == "io.github.waydroid_aio.Desktop"
    assert isinstance(logger, logging.Logger)
    assert logger.name == "waydroid_aio"
    assert issubclass(SubprocessError, RuntimeError)

    fake_appdir = tmp_path / "AppDir"
    (fake_appdir / "bin").mkdir(parents=True)
    fake_wd = fake_appdir / "bin" / "waydroid"
    fake_wd.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setenv("APPDIR", str(fake_appdir))

    assert bundled_tool_path("waydroid") == str(fake_wd)
    assert is_bundled_aio_tool("waydroid") is True
    assert system_command(["waydroid", "status"])[0] == str(fake_wd)
    benv = bundled_environment({"FOO": "bar"})
    assert benv["FOO"] == "bar"
    assert str(fake_appdir / "bin") in benv["PATH"].split(":")
    assert isinstance(host_environment(), dict)
    assert isinstance(adb_environment(), dict)

    # Verify SubprocessManager executes a simple echo command
    async def run_echo():
        sm = SubprocessManager()
        res = await sm.submit("echo hello-core").get()
        assert res["stdout"].strip() == "hello-core"

    asyncio.run(run_echo())

    # Verify GSF service delegates cleanly to InstanceService
    class FakeInstanceService:
        def __init__(self):
            self.cleared: list[str] = []

        async def get_android_id(self, timeout: int = 30) -> str:
            return f"1234567890-{timeout}"

        async def clear_package_data(self, packages: list[str]) -> None:
            self.cleared.extend(packages)

    async def check_gsf():
        fake = FakeInstanceService()
        assert await retrieve_gsf_id(fake, timeout=15) == "1234567890-15"
        await clear_google_services(fake)
        assert fake.cleared == ["com.google.android.gms", "com.android.vending"]

    asyncio.run(check_gsf())

    # Verify AdbClient & MediaService instantiate cleanly
    adb = AdbClient("192.168.240.112:5555")
    assert adb.serial == "192.168.240.112:5555"
    media = MediaService("192.168.240.112:5555")
    assert media.serial == "192.168.240.112:5555"
    entry = MediaEntry(name="pic.png", path="/sdcard/Pictures/pic.png", is_dir=False, size=1024)
    assert entry.name == "pic.png"


def test_instance_service_env_isolates_instance_dir(tmp_path, monkeypatch):
    """Multi-instance InstanceService/ConfigManager must not leak another instance's dir."""
    from waydroid_aio.core.instance_service import ConfigManager, InstanceService

    default_dir = tmp_path / "instances" / "default"
    farm_dir = tmp_path / "instances" / "farm"
    monkeypatch.setenv("WAYDROID_AIO_HOME", str(tmp_path))
    monkeypatch.setenv("WAYDROID_AIO_INSTANCE", "default")
    monkeypatch.setenv("WAYDROID_AIO_INSTANCE_DIR", str(default_dir))

    svc_default = InstanceService(instance_id="default", slot=0)
    assert svc_default.instance_env()["WAYDROID_AIO_INSTANCE_DIR"] == str(default_dir)

    svc_farm = InstanceService(instance_id="farm", slot=1)
    assert svc_farm.instance_env()["WAYDROID_AIO_INSTANCE_DIR"] == str(farm_dir)
    assert ConfigManager(instance_id="farm", slot=1)._aio_instance_dir() == str(farm_dir)

    # Without WAYDROID_AIO_HOME, a mismatched WAYDROID_AIO_INSTANCE_DIR must not leak
    monkeypatch.delenv("WAYDROID_AIO_HOME")
    assert "WAYDROID_AIO_INSTANCE_DIR" not in svc_farm.instance_env()
    assert ConfigManager(instance_id="farm", slot=1)._aio_instance_dir() is None


def test_bridge_client_run_uses_host_env_and_cleans_up_on_cancel(tmp_path, monkeypatch):
    """BridgeClient._run must pass sanitized host_environment and kill/wait on cancel."""
    from waydroid_aio.core.bridge_client import BridgeClient

    fake_appdir = tmp_path / "AppDir"
    fake_appdir.mkdir()
    monkeypatch.setenv("APPDIR", str(fake_appdir))
    monkeypatch.setenv("LD_LIBRARY_PATH", f"{fake_appdir}/lib")

    captured_env: dict[str, str] = {}
    killed = False
    waited = False

    class FakeProc:
        def __init__(self, *, block: bool):
            self.returncode = None if block else 0
            self._block = block

        async def communicate(self):
            if self._block:
                await asyncio.sleep(60)
            return b"ok", b""

        def kill(self):
            nonlocal killed
            killed = True
            self.returncode = -9

        async def wait(self):
            nonlocal waited
            waited = True
            return self.returncode

    async def scenario():
        client = BridgeClient(
            appdir=fake_appdir,
            aio_home=tmp_path / "aio",
            socket_path=tmp_path / "no-session.sock",
        )

        async def no_session() -> bool:
            return False

        client._ensure_session = no_session  # type: ignore[method-assign]

        async def fake_exec_ok(*_argv, **kwargs):
            captured_env.update(kwargs.get("env") or {})
            return FakeProc(block=False)

        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec_ok)
        out = await client._run(["pkexec", "waydroid-aio-bridge", "stop-all"])
        assert out == "ok"
        assert "LD_LIBRARY_PATH" not in captured_env
        assert "APPDIR" not in captured_env

        async def fake_exec_block(*_argv, **_kwargs):
            return FakeProc(block=True)

        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec_block)
        task = asyncio.create_task(client._run(["pkexec", "waydroid-aio-bridge", "stop-all"]))
        await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert killed is True
        assert waited is True

    asyncio.run(scenario())


def test_bridge_client_restarts_session_instead_of_one_shot_pkexec(tmp_path, monkeypatch):
    """A missing session bridge is (re)started once and reused, not replaced by per-call pkexec."""
    from waydroid_aio.core.bridge_client import BridgeClient

    client = BridgeClient(
        appdir=tmp_path, aio_home=tmp_path / "aio", socket_path=tmp_path / "b.sock"
    )
    state = {"alive": False, "starts": 0, "rpcs": []}

    async def fake_ping() -> bool:
        return state["alive"]

    async def fake_start(parent_pid=None) -> bool:
        state["starts"] += 1
        state["alive"] = True
        return True

    async def fake_rpc(subcmd, args=None, *, timeout=300.0):
        state["rpcs"].append(subcmd)
        return {"rc": 0, "stdout": "ok", "stderr": ""}

    async def forbidden_exec(*_a, **_k):
        raise AssertionError("one-shot pkexec must not be used while a session can be started")

    monkeypatch.setattr(client, "ping_session", fake_ping)
    monkeypatch.setattr(client, "start_session", fake_start)
    monkeypatch.setattr(client, "_rpc", fake_rpc)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden_exec)

    async def scenario():
        assert await client._run(["pkexec", "bridge", "stop-all"]) == "ok"
        assert await client._run(["pkexec", "bridge", "stop-all"]) == "ok"

    asyncio.run(scenario())
    assert state["starts"] == 1
    assert state["rpcs"] == ["stop-all", "stop-all"]


def test_bridge_client_dismissed_prompt_does_not_reprompt(tmp_path, monkeypatch):
    """If the session polkit prompt is dismissed (rc 126), fail instead of prompting again."""
    from waydroid_aio.core.bridge_client import BridgeClient
    from waydroid_aio.core.subprocess_manager import SubprocessError

    client = BridgeClient(
        appdir=tmp_path, aio_home=tmp_path / "aio", socket_path=tmp_path / "b.sock"
    )

    class DeadProc:
        returncode = 126

    async def fake_ping() -> bool:
        return False

    async def fake_start(parent_pid=None) -> bool:
        client._session_proc = DeadProc()  # type: ignore[assignment]
        return False

    async def forbidden_exec(*_a, **_k):
        raise AssertionError("must not re-prompt with one-shot pkexec after dismissal")

    monkeypatch.setattr(client, "ping_session", fake_ping)
    monkeypatch.setattr(client, "start_session", fake_start)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden_exec)

    with pytest.raises(SubprocessError):
        asyncio.run(client._run(["pkexec", "bridge", "stop-all"]))


def test_media_service_push_quotes_special_chars(tmp_path):
    """MediaService.push must shell-quote the MediaScanner URI for paths with spaces/parens."""
    from waydroid_aio.core.media_service import MediaService

    calls: list[tuple[str, ...]] = []

    async def fake_device_command(*args: str, timeout: float = 30) -> bytes:
        calls.append(args)
        return b""

    async def scenario():
        media = MediaService("192.168.240.112:5555")
        media._adb.device_command = fake_device_command  # type: ignore[method-assign]
        local_file = tmp_path / "My Photo (1).jpg"
        local_file.write_bytes(b"img")
        await media.push(local_file, "/sdcard/Pictures")

    asyncio.run(scenario())
    assert len(calls) == 2
    assert calls[0][:2] == ("push", str(tmp_path / "My Photo (1).jpg"))
    assert calls[0][2] == "/sdcard/Pictures/My Photo (1).jpg"
    assert calls[1][:6] == (
        "shell",
        "am",
        "broadcast",
        "-a",
        "android.intent.action.MEDIA_SCANNER_SCAN_FILE",
        "-d",
    )
    assert calls[1][6] == "'file:///sdcard/Pictures/My Photo (1).jpg'"


def test_config_manager_falls_back_to_resolve_aio_home(tmp_path, monkeypatch):
    """ConfigManager defaults must resolve under resolve_aio_home(), never /var/lib/waydroid."""
    from waydroid_aio.core.instance_service import ConfigManager
    from waydroid_aio.core.instance_store import resolve_aio_home

    for var in (
        "WAYDROID_AIO_HOME",
        "WAYDROID_AIO_INSTANCE",
        "WAYDROID_AIO_INSTANCE_DIR",
        "WAYDROID_AIO_IMAGES_PATH",
        "WAYDROID_AIO_IMAGE_POOL",
        "APPIMAGE",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))

    expected_home = resolve_aio_home()
    assert expected_home == (tmp_path / "xdg-data" / "waydroid-aio").resolve()

    cfg_mgr = ConfigManager(instance_id="farm", slot=1)
    assert cfg_mgr._default_config_path() == str(
        expected_home / "instances" / "farm" / "waydroid.cfg"
    )
    assert cfg_mgr._default_images_path() == str(expected_home / "images")
    assert "/var/lib/waydroid" not in cfg_mgr._default_config_path()
    assert "/var/lib/waydroid" not in cfg_mgr._default_images_path()


def test_bridge_client_uses_session_socket_when_available(tmp_path: Path):
    import json

    from waydroid_aio.core.bridge_client import BridgeClient

    sock_path = tmp_path / "bridge.sock"
    received: list[dict] = []

    async def _run_test():
        async def handle(reader, writer):
            line = await reader.readline()
            req = json.loads(line.decode("utf-8"))
            received.append(req)
            writer.write(b'{"rc": 0, "stdout": "ok-from-session", "stderr": ""}\n')
            await writer.drain()
            writer.close()

        server = await asyncio.start_unix_server(handle, path=str(sock_path))
        try:
            client = BridgeClient(
                appdir=tmp_path,
                aio_home=tmp_path / "home",
                socket_path=sock_path,
            )
            assert await client.ping_session() is True
            out = await client.stop_all()
            assert out == "ok-from-session"
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(_run_test())
    assert [r["subcmd"] for r in received] == ["ping", "stop-all"]

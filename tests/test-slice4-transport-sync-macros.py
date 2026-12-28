"""Regression tests for Vertical Slice 4: Transport IPC, Scrcpy, SyncBus, Perf HUD, Macros & Profiles."""

from __future__ import annotations

import asyncio
import json
import stat
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP_DIR = ROOT / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))


def test_server_unix_socket_mode_0600_batched_writer_and_unknown_frame_close(tmp_path):
    from waydroid_aio.engine.core.event_bus import EventBus
    from waydroid_aio.engine.core.server import DEFAULT_MESSAGE_QUEUE_MAXSIZE, Server

    async def _run():
        sock_path = tmp_path / "ctrl.sock"
        bus = EventBus()
        srv = Server(event_bus=bus, socket_path=sock_path)
        try:
            await srv.wait_started()
            assert srv.message_queue.maxsize == DEFAULT_MESSAGE_QUEUE_MAXSIZE
            assert sock_path.exists()
            assert stat.S_IMODE(sock_path.stat().st_mode) == 0o600

            reader, writer = await asyncio.open_unix_connection(str(sock_path))
            # Send 64-byte scrcpy device info header
            writer.write(b"waydroid-test".ljust(64, b"\x00"))
            await writer.drain()
            await asyncio.wait_for(srv.connected_event.wait(), timeout=2.0)

            flushed = []
            srv.send(b"AA")
            srv.send(b"BB")
            assert srv.schedule_after_flush(lambda: flushed.append("cb1"))
            srv.send(b"CC")

            data = await asyncio.wait_for(reader.readexactly(6), timeout=2.0)
            assert data == b"AABBCC"
            await asyncio.sleep(0.05)
            assert flushed == ["cb1"]

            # Sending an unknown device message type closes the control stream immediately
            writer.write(bytes([0xFE]))
            await writer.drain()
            await asyncio.wait_for(srv.disconnected_event.wait(), timeout=2.0)
            writer.close()
            await writer.wait_closed()
        finally:
            await srv.close()
            assert not sock_path.exists()

    asyncio.run(_run())


def test_scrcpy_transport_localfilesystem_and_skip_push(tmp_path, monkeypatch):
    from waydroid_aio.engine import scrcpy_lifecycle as sl

    fake_jar = tmp_path / "scrcpy-server"
    fake_jar.write_bytes(b"1234567890")
    monkeypatch.setattr(sl, "get_scrcpy_server_path", lambda: str(fake_jar))

    calls: list[tuple[str, ...]] = []

    class _FakeClient:
        serial = "127.0.0.1:5555"

        async def device_command(self, *args, **_kw):
            calls.append(tuple(str(a) for a in args))
            if args and args[0] == "shell" and "stat -c %s" in str(args[1]):
                return b"10\n"
            return b""

    transport = sl.ScrcpyAdbTransport(_FakeClient())  # type: ignore[arg-type]
    pushed = asyncio.run(transport.push_scrcpy_server())
    assert pushed is True
    assert not any(c[0] == "push" for c in calls)

    sock_path = tmp_path / "ctrl.sock"
    ok = asyncio.run(transport.reverse_tunnel("scrcpy_1234", sock_path))
    assert ok is True
    assert ("reverse", "localabstract:scrcpy_1234", f"localfilesystem:{sock_path}") in calls


def test_scrcpy_start_succeeds_when_connected_event_fires_and_logs_real_exit(caplog):
    import logging
    import shlex
    import sys

    from waydroid_aio.core.subprocess_manager import SubprocessManager
    from waydroid_aio.engine import scrcpy_lifecycle as sl

    async def _run() -> None:
        sm = SubprocessManager()

        class _FakeClient:
            serial = "127.0.0.1:5555"

            def __init__(self, script: str) -> None:
                self._script = script
                self.sm = self

            async def start(self, _command: str, *, shell: bool = False):
                del shell
                cmd = shlex.join([sys.executable, "-c", self._script])
                return await sm.start(cmd, shell=False)

        # 1. Long-running scrcpy-server that stays alive when connected_event fires.
        # Previously, cancelling exit_waiter cancelled job._result_task and made job.done() True!
        alive_client = _FakeClient("import time; time.sleep(5)")
        transport = sl.ScrcpyAdbTransport(alive_client)  # type: ignore[arg-type]
        connected = asyncio.Event()

        async def _trigger_connect() -> None:
            await asyncio.sleep(0.05)
            connected.set()

        trigger = asyncio.create_task(_trigger_connect())
        try:
            started = await transport.start_scrcpy_server(
                "135237c1", connected_event=connected, connect_timeout=2.0
            )
            assert started is True
            assert transport._server_job is not None
            assert transport._server_job.done() is False
        finally:
            await trigger
            await transport.stop_scrcpy_server()

        # 2. Real startup failure logs exit_code, stdout, and stderr (never blank).
        fail_client = _FakeClient(
            "import sys; print('remote stdout boom'); "
            "print('remote stderr boom', file=sys.stderr); sys.exit(42)"
        )
        fail_transport = sl.ScrcpyAdbTransport(fail_client)  # type: ignore[arg-type]
        never_connected = asyncio.Event()
        with caplog.at_level(logging.ERROR, logger="waydroid_aio"):
            started = await fail_transport.start_scrcpy_server(
                "deadbeef", connected_event=never_connected, connect_timeout=2.0
            )
        assert started is False
        assert any(
            "exit_code=42" in rec.message
            and "remote stdout boom" in rec.message
            and "remote stderr boom" in rec.message
            for rec in caplog.records
        )

        # 3. Timeout kills the spawned job so retries do not leak processes.
        timeout_client = _FakeClient("import time; time.sleep(5)")
        timeout_transport = sl.ScrcpyAdbTransport(timeout_client)  # type: ignore[arg-type]
        started = await timeout_transport.start_scrcpy_server(
            "cafebabe", connected_event=asyncio.Event(), connect_timeout=0.1
        )
        assert started is False
        assert timeout_transport._server_job is None

    asyncio.run(_run())


def test_scrcpy_lifecycle_removes_tunnel_before_retry(monkeypatch):
    from waydroid_aio.engine import scrcpy_lifecycle as sl

    monkeypatch.setattr(sl, "RETRY_DELAY_SECONDS", 0)
    monkeypatch.setattr(sl, "MAX_RETRY_ATTEMPTS", 2)

    events: list[str] = []

    class _FakeServer:
        server = object()
        socket_path = Path("/tmp/fake-ctrl.sock")
        port = 0
        connected_event = asyncio.Event()

        async def wait_started(self) -> None:
            return None

    class _FakeScreenGeometry:
        def set_resolution(self, _w: int, _h: int) -> None:
            return None

    class _FakeTransport(sl.ScrcpyAdbTransport):
        def __init__(self) -> None:
            self.client = object()  # type: ignore[assignment]
            self.tunnel = None
            self._server_job = None
            self._attempt = 0

        async def connect(self) -> bool:
            return True

        def generate_scid(self) -> tuple[str, str]:
            self._attempt += 1
            return f"0000000{self._attempt}", f"scrcpy_0000000{self._attempt}"

        async def get_screen_resolution(self):
            return (1920, 1080)

        async def push_scrcpy_server(self) -> bool:
            return True

        async def reverse_tunnel(self, socket_name: str, _target) -> bool:
            events.append(f"setup:{socket_name}")
            return True

        async def remove_reverse_tunnel(self) -> bool:
            events.append("remove")
            return True

        async def start_scrcpy_server(self, scid: str, *, connected_event=None) -> bool:
            del connected_event
            events.append(f"start:{scid}")
            return self._attempt == 2

        async def stop_scrcpy_server(self) -> None:
            events.append("stop")

    lifecycle = sl.ScrcpyLifecycle(
        _FakeServer(),  # type: ignore[arg-type]
        _FakeTransport(),  # type: ignore[arg-type]
        _FakeScreenGeometry(),  # type: ignore[arg-type]
    )
    ok = asyncio.run(lifecycle.setup())
    assert ok is True
    assert events == [
        "setup:scrcpy_00000001",
        "start:00000001",
        "remove",
        "setup:scrcpy_00000002",
        "start:00000002",
    ]


def test_sync_bus_window_commands_and_source_enforcement(tmp_path):
    from waydroid_aio.core.sync_bus import SyncBus, SyncEvent, compute_window_layout

    rects_grid = compute_window_layout("grid", 4, 1920, 1080)
    assert len(rects_grid) == 4
    rects_diag = compute_window_layout("diagonal", 3, 1920, 1080)
    assert len(rects_diag) == 3
    assert rects_diag[1][0] > rects_diag[0][0]
    assert rects_diag[1][1] > rects_diag[0][1]

    async def _run():
        sock = tmp_path / "sync.sock"
        b1 = SyncBus("inst-1", 0, socket_path=sock, instance_name="One")
        b2 = SyncBus("inst-2", 1, socket_path=sock, instance_name="Two")
        got1: list[SyncEvent] = []
        got2: list[SyncEvent] = []
        b1.on_event(got1.append)
        b2.on_event(got2.append)
        await b1.start()
        await b2.start()
        try:
            await asyncio.sleep(0.1)
            # Trigger coordinated grid arrangement
            assert b1.send_window_command(
                "arrange", mode="grid", screen_width=1920, screen_height=1080
            )
            assert b1.send_window_command("boss_key", hidden=True)
            await asyncio.sleep(0.15)
            assert any(e.kind == "window_arrange" for e in got1)
            assert any(e.kind == "window_arrange" for e in got2)
            assert any(
                e.kind == "window_boss_key" and e.payload.get("hidden") is True for e in got2
            )

            # Spoofed source ID must be rejected by the hub
            spoof = (
                json.dumps(
                    {
                        "type": "event",
                        "source": "impostor",
                        "targets": [],
                        "kind": "key",
                        "payload": {},
                    }
                ).encode("utf-8")
                + b"\n"
            )
            assert b1._writer is not None
            b1._writer.write(spoof)
            await b1._writer.drain()
            await asyncio.sleep(0.1)
            assert not any(e.kind == "key" for e in got2)
        finally:
            await b2.stop()
            await b1.stop()

    asyncio.run(_run())


def test_profile_library_caches_by_mtime_and_size(tmp_path, monkeypatch):
    from waydroid_aio.engine.mapping_profiles import ProfileLibrary

    ProfileLibrary.clear_cache()
    lib = ProfileLibrary(tmp_path, "com.example.game", "keyboard")
    layout = {"widgets": [], "screen_resolution": {"width": 1920, "height": 1080}}
    ident = lib.save("Default", layout)

    reads = 0
    orig_read_text = Path.read_text

    def _counting_read_text(self, *args, **kwargs):
        nonlocal reads
        if self.suffix == ".json":
            reads += 1
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _counting_read_text)
    assert lib.read_metadata(ident) == ("Default", False)
    assert lib.read(ident)["profile"]["name"] == "Default"
    assert reads == 0  # warm cache from save()

    lib.select(ident, async_write=False)
    assert lib.active() == ident


def test_slice4_ui_contracts():
    emu_win = (APP_DIR / "waydroid_aio" / "ui" / "emulator" / "emulator_window.py").read_text(
        encoding="utf-8"
    )
    assert "get_adb_client=lambda: self.scrcpy_lifecycle.adb_client" in emu_win
    assert "InputRecording(self, on_state_changed=self._on_capture_state_changed)" in emu_win
    assert "self.recorder.snapshot()" in emu_win
    assert "self.recorder.decode_document(entry.recording)" in emu_win
    assert "MacroSaveDialog" in emu_win

    macro_dlg = (APP_DIR / "waydroid_aio" / "ui" / "emulator" / "macro_dialog.py").read_text(
        encoding="utf-8"
    )
    assert "class MacroSaveDialog" in macro_dlg
    assert "class MacroSettingsDialog" in macro_dlg
    assert "Tools → Record Input" not in macro_dlg

    preview = (APP_DIR / "waydroid_aio" / "engine" / "gamepad_preview.py").read_text(
        encoding="utf-8"
    )
    assert 'f"{round(frac * 100)}%"' in preview
    assert "X {x_pct:+d}%, Y {y_pct:+d}%" in preview

    panel = (APP_DIR / "waydroid_aio" / "engine" / "mapping_panel.py").read_text(encoding="utf-8")
    assert "Clear All Controls?" in panel
    assert "push_undo_snapshot" in panel
    assert "Import layout…" in panel

    mpd = (APP_DIR / "waydroid_aio" / "engine" / "mapping_profiles_dialog.py").read_text(
        encoding="utf-8"
    )
    assert "window.gamepad is not None" in mpd
    assert "isinstance(self.parent_window, Gtk.Window)" in mpd

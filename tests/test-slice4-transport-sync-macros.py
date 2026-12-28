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

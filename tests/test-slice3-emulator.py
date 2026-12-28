"""Tests for Slice 3: Sync, Eco Mode, Macros, Location Routes, App Shortcuts & Screen Recording."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from waydroid_aio.core.app_manager_service import AppManagerService
from waydroid_aio.core.bridge_client import BridgeClient
from waydroid_aio.core.eco_mode import EcoModeController
from waydroid_aio.core.instance_store import InstanceConfig
from waydroid_aio.core.location_store import RoutePlaybackController, RouteWaypoint, StoredPlace
from waydroid_aio.core.macro_store import (
    MacroEntry,
    MacroStore,
    merge_macro_recordings,
    normalize_hotkey,
)
from waydroid_aio.core.screen_recorder import (
    RecordingConfig,
    build_ffmpeg_command,
)
from waydroid_aio.core.sync_bus import compute_window_layout
from waydroid_aio.entrypoint import parse_args


def test_eco_mode_config_and_bridge_argv(tmp_path: Path) -> None:
    cfg = InstanceConfig(id="inst-1", name="Test", slot=1, eco_fps_limit=12, eco_cpu_quota=20)
    assert cfg.eco_fps_limit == 12
    assert cfg.eco_cpu_quota == 20
    data = cfg.to_dict()
    reloaded = InstanceConfig.from_dict(data)
    assert reloaded.eco_fps_limit == 12
    assert reloaded.eco_cpu_quota == 20

    bridge_bin = tmp_path / "runtime" / "waydroid-aio-bridge"
    bridge_bin.parent.mkdir(parents=True, exist_ok=True)
    bridge_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    client = BridgeClient(appdir=tmp_path, aio_home=tmp_path)
    argv = client.build_argv(
        "apply-limits",
        slot=1,
        eco=True,
        eco_cpu_quota=20,
    )
    assert "--eco" in argv
    assert "1" in argv
    assert "--eco-cpu-quota" in argv
    assert "20" in argv


def test_eco_mode_controller_applies_fps_and_cpu_quota() -> None:
    async def _run() -> None:
        bridge = MagicMock()
        bridge.apply_limits = AsyncMock(return_value=MagicMock(ok=True, stdout="", stderr=""))
        adb = MagicMock()
        adb.device_command = AsyncMock(return_value=b"volume is 8 in range [0..15]\n")
        fps_calls: list[tuple[str, int]] = []

        async def fake_apply_fps(serial: str, fps: int, *, adb=None) -> tuple[bool, str]:
            fps_calls.append((serial, fps))
            return True, ""

        import waydroid_aio.core.eco_mode as eco_mod

        orig_apply_fps = eco_mod.apply_fps_limit
        eco_mod.apply_fps_limit = fake_apply_fps  # type: ignore[assignment]
        try:
            ctrl = EcoModeController(
                bridge=bridge,
                slot=1,
                get_limits=lambda: (4, 4096),
                get_serial=lambda: "192.168.240.112:5555",
                adb_factory=lambda _s: adb,
                get_eco_settings=lambda: (60, 15, 20),
            )
            res = await ctrl.set_eco_mode(True)
            assert res.enabled is True
            assert res.limits_ok is True
            assert res.fps_ok is True
            assert fps_calls == [("192.168.240.112:5555", 15)]
            bridge.apply_limits.assert_awaited_once_with(
                1, cpu_cores=4, ram_mb=4096, eco=True, eco_cpu_quota=20
            )

            res_off = await ctrl.set_eco_mode(False)
            assert res_off.enabled is False
            assert fps_calls[-1] == ("192.168.240.112:5555", 60)
        finally:
            eco_mod.apply_fps_limit = orig_apply_fps  # type: ignore[assignment]

    asyncio.run(_run())


def test_sync_layout_cols_and_spacing() -> None:
    rects = compute_window_layout(
        "grid",
        4,
        1920,
        1080,
        margin=20,
        cols=2,
    )
    assert len(rects) == 4
    assert rects[0][0] == 20
    assert rects[0][1] == 20
    assert rects[1][0] > rects[0][0] + rects[0][2]


def test_macro_hotkey_normalization_and_merge(tmp_path: Path) -> None:
    assert normalize_hotkey("ctrl + shift + f5") == "Ctrl+Shift+F5"
    assert normalize_hotkey("  alt+1 ") == "Alt+1"
    assert normalize_hotkey("") == ""

    e1 = MacroEntry(
        id="m1",
        name="Part 1",
        recording={"events": [[0.0, "key", "a"], [1.0, "key", "b"]]},
    )
    e2 = MacroEntry(
        id="m2",
        name="Part 2",
        recording={"events": [[0.0, "key", "c"], [0.5, "key", "d"]]},
    )
    merged = merge_macro_recordings([e1, e2], macro_id="merged-1", name="Merged", gap_sec=0.25)
    assert merged.recording is not None
    assert len(merged.recording["events"]) == 4

    store = MacroStore(tmp_path / "macros.json")
    entry = MacroEntry(
        id="m1",
        name="Auto Farm",
        commands=("press 100 200",),
        hotkey="ctrl+alt+1",
        max_duration_sec=120,
        auto_start=True,
    )
    store.save_macro(entry)
    macros = store.list_macros()
    assert len(macros) == 1
    reloaded = macros[0]
    assert reloaded.hotkey == "Ctrl+Alt+1"
    assert reloaded.max_duration_sec == 120
    assert reloaded.auto_start is True


def test_route_playback_session_start_and_error_callbacks() -> None:
    async def _run() -> None:
        applied: list[StoredPlace] = []
        errors: list[Exception] = []
        session_starts: list[int] = []

        async def on_point(place: StoredPlace) -> None:
            applied.append(place)
            if len(applied) == 2:
                raise RuntimeError("mockgps write failed")

        async def on_session_start() -> None:
            session_starts.append(1)

        ctrl = RoutePlaybackController(
            on_point=on_point,
            on_error=errors.append,
            on_session_start=on_session_start,
        )
        pts = [
            RouteWaypoint(latitude=37.0, longitude=-122.0),
            RouteWaypoint(latitude=37.001, longitude=-122.001),
        ]
        ctrl.waypoints = pts
        ctrl.route_name = "Test Route"
        ctrl.start(speed_mps=500.0, loop=False)
        assert ctrl.route_name == "Test Route"
        await asyncio.sleep(0.4)
        ctrl.stop()
        assert session_starts == [1]
        assert len(applied) == 2
        assert any("mockgps write failed" in str(e) for e in errors)

    asyncio.run(_run())


def test_app_shortcut_includes_package_and_cli_parses_package(tmp_path: Path) -> None:
    desktop = AppManagerService.export_desktop_shortcut(
        "com.example.game",
        instance_id="inst-1",
        instance_name="Gaming",
        desktop_dir=tmp_path,
        app_label="Example Game",
    )
    content = desktop.read_text(encoding="utf-8")
    assert "--package com.example.game" in content
    assert "--instance inst-1" in content

    parsed = parse_args(["--emulator", "--instance", "inst-1", "--package", "com.example.game"])
    assert parsed.emulator is True
    assert parsed.instance == "inst-1"
    assert parsed.package == "com.example.game"


def test_app_manager_force_stop_and_non_destructive_cache_clear() -> None:
    async def _run() -> None:
        adb = MagicMock()
        adb.device_command = AsyncMock(return_value=b"")
        svc = AppManagerService("192.168.240.112:5555", adb=adb)

        await svc.force_stop("com.example.app")
        adb.device_command.assert_awaited_with(
            "shell", "am", "force-stop", "com.example.app", timeout=15
        )

        await svc.clear_cache("com.example.app")
        call_args = adb.device_command.await_args.args
        assert call_args[:3] == ("shell", "sh", "-c")
        assert "/cache/*" in call_args[3]
        assert "pm clear" not in call_args[3]

    asyncio.run(_run())


def test_screen_recorder_ffmpeg_command_modes(tmp_path: Path) -> None:
    out = tmp_path / "rec.mp4"
    cmd_none = build_ffmpeg_command(out, RecordingConfig(audio_mode="none", fps=60))
    assert "-an" in cmd_none
    assert "60" in cmd_none

    cmd_game = build_ffmpeg_command(
        out,
        RecordingConfig(audio_mode="game", fps=30),
        monitor_source="sink.monitor",
    )
    assert "sink.monitor" in cmd_game
    assert "-c:a" in cmd_game

    cmd_both = build_ffmpeg_command(
        out,
        RecordingConfig(audio_mode="both", fps=30),
        monitor_source="sink.monitor",
        mic_source="mic.input",
    )
    assert "sink.monitor" in cmd_both
    assert "mic.input" in cmd_both
    assert any("amix=inputs=2" in arg for arg in cmd_both)


def test_host_screen_recorder_drains_stderr_guards_stopping_and_notifies_early_exit(
    tmp_path: Path, monkeypatch
) -> None:
    import shutil

    from waydroid_aio.core.screen_recorder import HostScreenRecorder

    async def _run() -> None:
        monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")

        ended_reasons: list[str | None] = []
        recorder = HostScreenRecorder("127.0.0.1:5555", on_ended=ended_reasons.append)

        # Strict idle guard: start() must be a no-op while stopping.
        recorder._state = "stopping"
        await recorder.start(tmp_path / "ignored.mp4", RecordingConfig(audio_mode="none"))
        assert recorder.state == "stopping"
        recorder._state = "idle"

        # Fake ffmpeg (writes stderr lines, waits on stdin close) and fake adb (exits immediately w/o bytes)
        class _FakeStream:
            def __init__(self, chunks: list[bytes]) -> None:
                self._chunks = list(chunks)

            async def read(self, _n: int = 65536) -> bytes:
                return self._chunks.pop(0) if self._chunks else b""

            async def readline(self) -> bytes:
                return self._chunks.pop(0) if self._chunks else b""

        class _FakeStdin:
            def __init__(self) -> None:
                self._closed = False

            def write(self, _data: bytes) -> None:
                pass

            async def drain(self) -> None:
                pass

            def is_closing(self) -> bool:
                return self._closed

            def close(self) -> None:
                self._closed = True

        class _FakeProc:
            def __init__(self, *, is_ffmpeg: bool) -> None:
                self.pid = 99999 if is_ffmpeg else 99998
                self.returncode: int | None = None if is_ffmpeg else 1
                self.stdin = _FakeStdin() if is_ffmpeg else None
                self.stdout = None if is_ffmpeg else _FakeStream([])
                self.stderr = (
                    _FakeStream([b"warn line 1\n", b"fatal muxer err\n"]) if is_ffmpeg else None
                )

            def terminate(self) -> None:
                self.returncode = 0

            def kill(self) -> None:
                self.returncode = -9

            def send_signal(self, _sig: int) -> None:
                self.returncode = 0

            async def wait(self) -> int:
                if self.returncode is None:
                    self.returncode = 0
                return self.returncode

        adb_spawns = [0]

        async def _fake_exec(*args, **_kwargs):
            if "ffmpeg" in str(args[0]):
                return _FakeProc(is_ffmpeg=True)
            adb_spawns[0] += 1
            return _FakeProc(is_ffmpeg=False)

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
        orig_sleep = asyncio.sleep
        monkeypatch.setattr(asyncio, "sleep", lambda _s: orig_sleep(0))

        await recorder.start(tmp_path / "cap.mp4", RecordingConfig(audio_mode="none"))
        # Wait until pump hits consecutive failure cap and fires on_ended
        for _ in range(50):
            if ended_reasons:
                break
            await orig_sleep(0.01)

        assert adb_spawns[0] == 5
        assert ended_reasons and "failed 5 times" in (ended_reasons[0] or "")
        assert "fatal muxer err" in recorder.stderr_tail
        await recorder.stop()
        assert recorder.state == "idle"

    asyncio.run(_run())


def test_route_playback_typed_state_preserves_error_and_guards_restart(tmp_path: Path) -> None:
    from waydroid_aio.core.location_store import (
        RoutePlaybackController,
        RoutePlaybackState,
        RoutePlaybackStatus,
        RouteWaypoint,
    )

    async def _run() -> None:
        states: list[RoutePlaybackState] = []

        async def _fail_on_second(place) -> None:
            if place.name == "Route #2":
                raise RuntimeError("boom")

        ctrl = RoutePlaybackController(_fail_on_second, on_state_changed=states.append)
        ctrl.waypoints = [
            RouteWaypoint(35.0, 139.0),
            RouteWaypoint(35.0001, 139.0),
        ]
        ctrl.start(speed_mps=500.0, loop=False)
        await asyncio.sleep(0.25)
        # Error state must be preserved in finally (not overwritten with IDLE)
        assert ctrl.state.status == RoutePlaybackStatus.ERROR
        assert ctrl.state.error == "boom"
        assert states[-1].status == RoutePlaybackStatus.ERROR

        # Restarting while playing must not emit stale IDLE from the cancelled task
        applied: list[str] = []

        async def _slow_apply(place) -> None:
            applied.append(place.name)
            await asyncio.sleep(0.05)

        states.clear()
        ctrl2 = RoutePlaybackController(_slow_apply, on_state_changed=states.append)
        ctrl2.waypoints = [RouteWaypoint(35.0, 139.0), RouteWaypoint(35.0001, 139.0)]
        ctrl2.start(speed_mps=500.0, loop=True)
        await asyncio.sleep(0.02)
        ctrl2.start(speed_mps=500.0, loop=False)
        # load_file must stop active playback cleanly
        gpx = tmp_path / "route.gpx"
        gpx.write_text(
            '<gpx><trk><trkseg><trkpt lat="1.0" lon="2.0"/></trkseg></trk></gpx>',
            encoding="utf-8",
        )
        pts = ctrl2.load_file(gpx)
        assert len(pts) == 1
        assert not ctrl2.is_playing
        assert ctrl2.state.status == RoutePlaybackStatus.IDLE

    asyncio.run(_run())


def test_slice3_host_screen_recorder_starting_guard_cancel_cleanup_and_audio_warning(
    tmp_path: Path, monkeypatch
) -> None:
    import shutil

    from waydroid_aio.core import screen_recorder as sr

    async def _run() -> None:
        monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")

        # 1. Cancel during detect_pulse_sources (starting state) prevents spawn & resets to idle
        detect_started = asyncio.Event()
        release_detect = asyncio.Event()

        async def _slow_detect():
            detect_started.set()
            await release_detect.wait()
            return (None, None)

        monkeypatch.setattr(sr, "detect_pulse_sources", _slow_detect)
        rec = sr.HostScreenRecorder("127.0.0.1:5555")
        start_task = asyncio.create_task(
            rec.start(tmp_path / "cancel.mp4", RecordingConfig(audio_mode="game"))
        )
        await detect_started.wait()
        assert rec.state == "starting"
        # Concurrent start while starting is rejected
        dup = await rec.start(tmp_path / "dup.mp4", RecordingConfig(audio_mode="none"))
        assert dup.started is False
        # Stop during starting
        stop_res = await rec.stop()
        assert stop_res is None
        release_detect.set()
        res = await start_task
        assert res.started is False
        assert res.cancelled is True
        assert rec.state == "idle"

        # 2. Audio fallback warning when PulseAudio sources are missing
        async def _no_sources():
            return (None, None)

        monkeypatch.setattr(sr, "detect_pulse_sources", _no_sources)

        class _FakeStdin:
            def is_closing(self) -> bool:
                return False

            def close(self) -> None:
                pass

        class _FakeStderr:
            async def readline(self) -> bytes:
                return b""

        class _FakeProc:
            def __init__(self) -> None:
                self.pid = 77777
                self.returncode: int | None = None
                self.stdin = _FakeStdin()
                self.stderr = _FakeStderr()
                self.stdout = None
                self.killed = False

            def kill(self) -> None:
                self.killed = True
                self.returncode = -9

            def send_signal(self, _sig: int) -> None:
                self.returncode = 0

            async def wait(self) -> int:
                if self.returncode is None:
                    self.returncode = 0
                return self.returncode

        fake_ffmpeg = _FakeProc()

        async def _fake_exec(*args, **_kwargs):
            if "ffmpeg" in str(args[0]):
                return fake_ffmpeg
            raise OSError("no adb")

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
        orig_sleep = asyncio.sleep
        monkeypatch.setattr(asyncio, "sleep", lambda _s: orig_sleep(0))

        rec2 = sr.HostScreenRecorder("127.0.0.1:5555")
        res2 = await rec2.start(tmp_path / "warn.mp4", RecordingConfig(audio_mode="both"))
        assert res2.started is True
        assert res2.audio_warning is not None
        assert "video only" in res2.audio_warning
        await rec2.stop()
        assert rec2.state == "idle"

    asyncio.run(_run())

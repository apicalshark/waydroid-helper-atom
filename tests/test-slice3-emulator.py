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

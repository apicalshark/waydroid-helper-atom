"""Headless regression tests for Vertical Slice 5: Eco Mode, FPS, Media/App Manager, GPS, GSF & Cold Launch."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from waydroid_aio.core.app_manager_service import AppManagerService, validate_package_name
from waydroid_aio.core.eco_mode import EcoModeController, apply_fps_limit
from waydroid_aio.core.gsf_service import (
    GsfErrorKind,
    GsfRecoveryAction,
    classify_gsf_error,
    prepare_gsf_instance,
)
from waydroid_aio.core.instance_service import SessionInfo, SessionState
from waydroid_aio.core.location_store import (
    InstanceLocationStore,
    LocationFavoritesStore,
    RoutePlaybackController,
    StoredPlace,
    parse_gpx_kml,
)
from waydroid_aio.core.media_service import MediaService
from waydroid_aio.entrypoint import _resolve_instance_and_slot


class _FakeAdb:
    def __init__(self, responses: dict[str, bytes] | None = None, *, fail_on: str | None = None):
        self.calls: list[tuple[str, ...]] = []
        self._responses = responses or {}
        self._fail_on = fail_on

    async def device_command(self, *args: str, **_kwargs) -> bytes:
        self.calls.append(tuple(str(a) for a in args))
        joined = " ".join(str(a) for a in args)
        if self._fail_on and self._fail_on in joined:
            raise RuntimeError(f"Simulated failure on {self._fail_on}")
        for key, val in self._responses.items():
            if key in joined:
                return val
        return b""


class _FakeBridge:
    def __init__(self, *, fail_limits: bool = False):
        self.calls: list[tuple[str, dict]] = []
        self.fail_limits = fail_limits

    async def apply_limits(self, slot: int, *, cpu_cores=None, ram_mb=None, eco: bool = False):
        self.calls.append(
            ("apply_limits", {"slot": slot, "cpu_cores": cpu_cores, "ram_mb": ram_mb, "eco": eco})
        )
        if self.fail_limits:
            raise RuntimeError("cgroup v2 write failed")
        return "ok"

    async def ensure_instance(self, cfg):
        self.calls.append(("ensure_instance", {"id": cfg.id, "slot": cfg.slot}))
        return "ok"


def test_eco_mode_transactional_save_restore_and_failure_rollback():
    adb = _FakeAdb({"--get": b"volume is 11 in range [0..15]\n"})
    bridge = _FakeBridge()
    ctrl = EcoModeController(
        bridge=bridge,
        slot=2,
        get_limits=lambda: (4, 4096),
        get_serial=lambda: "192.168.242.112:5555",
        adb_factory=lambda _s: adb,
    )

    res_on = asyncio.run(ctrl.set_eco_mode(True))
    assert res_on.enabled is True
    assert res_on.limits_ok is True
    assert res_on.audio_ok is True
    assert ctrl.muted is True
    assert any("--set 0" in " ".join(c) for c in adb.calls)

    res_off = asyncio.run(ctrl.set_eco_mode(False))
    assert res_off.enabled is False
    assert res_off.limits_ok is True
    assert res_off.audio_ok is True
    assert ctrl.muted is False
    assert any("--set 11" in " ".join(c) for c in adb.calls)

    # Bridge failure must NOT flip eco state
    failing_bridge = _FakeBridge(fail_limits=True)
    ctrl_fail = EcoModeController(
        bridge=failing_bridge,
        slot=2,
        get_limits=lambda: (4, 4096),
        get_serial=lambda: "192.168.242.112:5555",
        adb_factory=lambda _s: adb,
    )
    res_fail = asyncio.run(ctrl_fail.set_eco_mode(True))
    assert res_fail.enabled is False
    assert res_fail.limits_ok is False
    assert "cgroup v2" in res_fail.error


def test_deterministic_mute_toggle_and_fps_enforcement():
    adb = _FakeAdb({"--get": b"volume is 9 in range [0..15]\n"})
    ctrl = EcoModeController(
        bridge=_FakeBridge(),
        slot=0,
        get_limits=lambda: (None, None),
        get_serial=lambda: "192.168.240.112:5555",
        adb_factory=lambda _s: adb,
    )
    m1 = asyncio.run(ctrl.toggle_mute())
    assert m1.muted is True
    assert m1.volume == 0
    m2 = asyncio.run(ctrl.toggle_mute())
    assert m2.muted is False
    assert m2.volume == 9

    ok, msg = asyncio.run(apply_fps_limit("192.168.240.112:5555", 60, adb=adb))
    assert ok is True
    assert "60" in msg
    assert any("peak_refresh_rate 60" in " ".join(c) for c in adb.calls)

    ok_clear, _ = asyncio.run(apply_fps_limit("192.168.240.112:5555", 0, adb=adb))
    assert ok_clear is True
    assert any("settings delete system peak_refresh_rate" in " ".join(c) for c in adb.calls)


def test_media_service_sdcard_ops_and_path_confinement():
    adb = _FakeAdb(
        {
            "-iname": b"regular file\t2048\t/sdcard/Download/photo.png\n",
        }
    )
    svc = MediaService("192.168.240.112:5555", adb=adb)

    matches = asyncio.run(svc.search("photo", root="/sdcard"))
    assert len(matches) == 1
    assert matches[0].path == "/sdcard/Download/photo.png"

    created = asyncio.run(svc.mkdir("/sdcard/Download", "Screenshots"))
    assert created == "/sdcard/Download/Screenshots"

    renamed = asyncio.run(svc.rename("/sdcard/Download/a.txt", "b.txt"))
    assert renamed == "/sdcard/Download/b.txt"

    asyncio.run(svc.delete("/sdcard/Download/b.txt"))

    with pytest.raises(ValueError):
        asyncio.run(svc.delete("/sdcard"))
    with pytest.raises(ValueError):
        asyncio.run(svc.delete("/sdcard/../etc/passwd"))
    with pytest.raises(ValueError):
        asyncio.run(svc.mkdir("/sdcard", "../escape"))


def test_app_manager_service_and_desktop_shortcut(tmp_path: Path):
    adb = _FakeAdb(
        {
            "pm list packages -3": b"package:com.example.game\npackage:org.demo.app\n",
            "pm uninstall": b"Success\n",
            "pm clear": b"Success\n",
        }
    )
    svc = AppManagerService("192.168.240.112:5555", adb=adb)
    apps = asyncio.run(svc.list_apps())
    assert [a.package for a in apps] == ["com.example.game", "org.demo.app"]

    asyncio.run(svc.clear_data("com.example.game"))
    asyncio.run(svc.uninstall("com.example.game"))

    desktop_file = svc.export_desktop_shortcut(
        "com.example.game",
        instance_id="gaming",
        instance_name="Gaming Instance",
        desktop_dir=tmp_path,
    )
    assert desktop_file.is_file()
    text = desktop_file.read_text(encoding="utf-8")
    assert "Name=Game (Gaming Instance)" in text
    assert "--instance gaming" in text
    assert "X-Waydroid-AIO-Package=com.example.game" in text

    with pytest.raises(ValueError):
        validate_package_name("bad;rm -rf /")


def test_per_instance_location_store_favorites_and_gpx_kml(tmp_path: Path):
    store_a = InstanceLocationStore(tmp_path / "inst-a" / "location.json")
    store_b = InstanceLocationStore(tmp_path / "inst-b" / "location.json")
    place = StoredPlace("Tokyo", 35.6762, 139.6503)
    store_a.save(True, [place])

    assert store_a.load() == (True, [place])
    assert store_b.load() == (False, [])

    favs = LocationFavoritesStore(tmp_path / "favorites.json")
    favs.add_favorite(place)
    assert [f.name for f in favs.list_favorites()] == ["Tokyo"]
    favs.remove_favorite("tokyo")
    assert favs.list_favorites() == []

    gpx = tmp_path / "route.gpx"
    gpx.write_text(
        '<gpx><trk><trkseg><trkpt lat="35.0" lon="139.0"><ele>10</ele></trkpt>'
        '<trkpt lat="35.0001" lon="139.0001"><ele>12</ele></trkpt></trkseg></trk></gpx>',
        encoding="utf-8",
    )
    pts = parse_gpx_kml(gpx)
    assert len(pts) == 2
    assert pts[0].latitude == pytest.approx(35.0)
    assert pts[1].altitude == pytest.approx(12.0)

    kml = tmp_path / "route.kml"
    kml.write_text(
        "<kml><Placemark><LineString><coordinates>139.0,35.0,5 139.1,35.1,8</coordinates>"
        "</LineString></Placemark></kml>",
        encoding="utf-8",
    )
    kpts = parse_gpx_kml(kml)
    assert len(kpts) == 2
    assert kpts[0].longitude == pytest.approx(139.0)

    received: list[StoredPlace] = []

    async def _run_playback():
        async def _on_pt(p: StoredPlace) -> None:
            received.append(p)

        player = RoutePlaybackController(_on_pt)
        player.load_file(gpx)
        player.start(speed_mps=100.0, loop=False)
        await asyncio.sleep(0.3)
        player.stop()

    asyncio.run(_run_playback())
    assert len(received) == 2


def test_gsf_error_classification_and_conditional_prepare():
    err = classify_gsf_error(RuntimeError("No valid GSF Android ID found in database"))
    assert err.kind == GsfErrorKind.GSF_ID_EMPTY
    assert GsfRecoveryAction.OPEN_EMULATOR in err.recovery_actions
    assert GsfRecoveryAction.RETRY in err.recovery_actions

    bridge = _FakeBridge()
    running_svc = SimpleNamespace(
        instance_id="default",
        slot=0,
        get_session_info=lambda: _async_val(SessionInfo(state=SessionState.RUNNING)),
        start_session=lambda: _async_val(True),
        wait_for_boot=lambda timeout=60: _async_val(None),
    )
    asyncio.run(prepare_gsf_instance(running_svc, bridge=bridge))  # type: ignore[arg-type]
    assert bridge.calls == []

    stopped_svc = SimpleNamespace(
        instance_id="gaming",
        slot=1,
        get_session_info=lambda: _async_val(SessionInfo(state=SessionState.STOPPED)),
        start_session=lambda: _async_val(True),
        wait_for_boot=lambda timeout=60: _async_val(None),
    )
    asyncio.run(prepare_gsf_instance(stopped_svc, bridge=bridge))  # type: ignore[arg-type]
    assert bridge.calls == [("ensure_instance", {"id": "gaming", "slot": 1})]


async def _async_val(val):
    return val


def test_entrypoint_overwrites_runtime_and_instance_dir(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("WAYDROID_AIO_HOME", str(tmp_path))
    monkeypatch.setenv("WAYDROID_AIO_RUNTIME_DIR", "/run/waydroid-aio/slot-99")
    monkeypatch.setenv("WAYDROID_AIO_INSTANCE_DIR", "/tmp/stale-instance-dir")

    target_id, slot = _resolve_instance_and_slot("default", 0, emulator_flag=True)
    assert target_id == "default"
    assert slot == 0
    assert os.environ["WAYDROID_AIO_RUNTIME_DIR"] == "/run/waydroid-aio/slot-0"
    assert os.environ["WAYDROID_AIO_INSTANCE_DIR"] != "/tmp/stale-instance-dir"


def test_eco_mode_resync_active_limits_updates_cpu_quota_and_fps() -> None:
    calls: list[dict[str, object]] = []

    class _QuotaBridge:
        async def apply_limits(
            self,
            slot: int,
            *,
            cpu_cores: int | None = None,
            ram_mb: int | None = None,
            eco: bool = False,
            eco_cpu_quota: int | None = None,
        ) -> None:
            calls.append(
                {
                    "slot": slot,
                    "cpu_cores": cpu_cores,
                    "ram_mb": ram_mb,
                    "eco": eco,
                    "eco_cpu_quota": eco_cpu_quota,
                }
            )

    bridge = _QuotaBridge()
    adb_cmds: list[tuple[str, ...]] = []

    class _FakeAdb:
        async def device_command(self, *args: str, timeout: int = 10) -> bytes:
            adb_cmds.append(args)
            if "--get" in args:
                return b"volume is 10 in range [0..15]"
            return b""

    eco_settings = [60, 15, 25]
    ctrl = EcoModeController(
        bridge=bridge,
        slot=0,
        get_limits=lambda: (4, 4096),
        get_serial=lambda: "127.0.0.1:5555",
        get_eco_settings=lambda: tuple(eco_settings),
        adb_factory=lambda _serial: _FakeAdb(),
    )

    async def _run() -> None:
        # While inactive, resync is a no-op
        assert await ctrl.resync_active_limits() is None
        res = await ctrl.set_eco_mode(True)
        assert res.enabled and res.limits_ok and res.fps_ok

        # Simulate user changing Eco CPU quota and Eco FPS cap while Eco Mode is active
        eco_settings[1] = 20
        eco_settings[2] = 40
        resync = await ctrl.resync_active_limits()
        assert resync is not None
        assert resync.enabled and resync.limits_ok and resync.fps_ok

    asyncio.run(_run())
    assert len(calls) == 2
    assert calls[-1]["eco"] is True
    assert calls[-1]["eco_cpu_quota"] == 40
    assert any("peak_refresh_rate 20" in " ".join(c) for c in adb_cmds)

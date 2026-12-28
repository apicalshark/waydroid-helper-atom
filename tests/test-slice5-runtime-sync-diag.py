"""Regression tests for Vertical Slice 5: Runtime, Sync, Macros, Device Profiles & Diagnostics."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from waydroid_aio.core.device_profiles import (
    DeviceProfile,
    apply_device_profile_to_cfg,
    load_device_profiles,
)
from waydroid_aio.core.diagnostics_service import (
    collect_diagnostics_summary,
    run_single_check,
)
from waydroid_aio.core.gsf_service import (
    GsfError,
    GsfErrorKind,
    classify_gsf_error,
    prepare_gsf_instance,
)
from waydroid_aio.core.instance_service import SessionInfo, SessionState
from waydroid_aio.core.instance_store import InstanceConfig, InstanceStore
from waydroid_aio.core.macro_store import MacroEntry, MacroStore
from waydroid_aio.core.perf_metrics import GuestFpsTracker, parse_surfaceflinger_page_flips
from waydroid_aio.core.sync_bus import SyncBus, SyncEvent
from waydroid_aio.engine.core.control_msg import GetClipboardMsg, SetClipboardMsg
from waydroid_aio.engine.core.event_bus import EventBus
from waydroid_aio.engine.core.handler.mapping.key_mapping_manager import (
    RESERVED_SHORTCUTS,
    KeyMappingManager,
    is_reserved_shortcut,
)


def test_sync_bus_bounded_queue_drops_oldest() -> None:
    bus = SyncBus(instance_id="leader", slot=0)
    bus._tx_queue = asyncio.Queue(maxsize=3)
    bus._enabled = True
    bus._writer = object()  # type: ignore[assignment]
    for idx in range(5):
        bus.enqueue(
            SyncEvent(
                kind="key",
                payload={"code": idx},
            )
        )
    assert bus._tx_queue.qsize() == 3
    codes = [json.loads(bus._tx_queue.get_nowait())["payload"]["code"] for _ in range(3)]
    assert codes == [2, 3, 4]


def test_surfaceflinger_fps_parser_and_tracker() -> None:
    assert parse_surfaceflinger_page_flips("Result: Parcel(00000010    '....')") == 16
    assert parse_surfaceflinger_page_flips("Result: Parcel(00000020    '....')") == 32
    assert parse_surfaceflinger_page_flips("garbage") is None

    tracker = GuestFpsTracker()
    assert tracker.update(100, now=1.0) is None
    fps = tracker.update(160, now=2.0)
    assert fps is not None and abs(fps - 60.0) < 0.01


def test_macro_store_round_trip_recording_and_loop_fields(tmp_path: Path) -> None:
    store = MacroStore(tmp_path / "macros.json")
    rec = {"version": 1, "events": [{"t": 0.0, "type": "key", "code": 4}]}
    entry = store.save_macro(
        MacroEntry(
            id="farm-loop",
            name="Farm Loop",
            commands=(),
            repeat_count=3,
            speed=1.5,
            recording=rec,
            infinite_loop=True,
            interval_ms=250,
        )
    )
    assert entry.step_count == 1
    assert entry.infinite_loop is True
    assert entry.interval_ms == 250

    reloaded = MacroStore(tmp_path / "macros.json")
    items = reloaded.list_macros()
    assert len(items) == 1
    assert isinstance(items[0], MacroEntry)
    assert items[0].recording == rec
    assert items[0].infinite_loop is True
    assert items[0].interval_ms == 250


def test_clipboard_control_messages_pack() -> None:
    get_msg = GetClipboardMsg(copy_key=1)
    assert get_msg.pack() == b"\x08\x01"
    set_msg = SetClipboardMsg("hello", paste=True)
    raw = set_msg.pack()
    assert raw[0] == 9
    assert raw.endswith(b"hello")


def test_device_profiles_load_and_apply_to_cfg(tmp_path: Path) -> None:
    profiles = load_device_profiles()
    assert len(profiles) >= 1
    cfg_path = tmp_path / "waydroid.cfg"
    cfg_path.write_text("[waydroid]\narch = x86_64\n", encoding="utf-8")
    profile = DeviceProfile(
        name="Pixel 5",
        properties={"ro.product.brand": "google", "ro.product.model": "Pixel 5"},
    )
    apply_device_profile_to_cfg(
        cfg_path,
        profile.properties,
        brand_override="CustomBrand",
        model_override="CustomModel",
    )
    text = cfg_path.read_text(encoding="utf-8")
    assert "ro.product.brand = CustomBrand" in text
    assert "ro.product.model = CustomModel" in text


def test_instance_store_update_and_reload_new_fields(tmp_path: Path) -> None:
    store = InstanceStore(aio_home=tmp_path)
    cfg = store.update_instance(
        "default",
        width=1600,
        height=900,
        dpi=240,
        cpu_cores=4,
        ram_limit_mb=4096,
        fps_limit=60,
        device_profile="Pixel 5",
        custom_brand="Google",
        custom_model="Pixel",
        clipboard_sync=False,
        capture_dir="/tmp/captures",
    )
    assert cfg.cpu_cores == 4
    reloaded = InstanceStore(aio_home=tmp_path).get("default")
    assert isinstance(reloaded, InstanceConfig)
    assert reloaded.width == 1600
    assert reloaded.cpu_cores == 4
    assert reloaded.ram_limit_mb == 4096
    assert reloaded.fps_limit == 60
    assert reloaded.device_profile == "Pixel 5"
    assert reloaded.clipboard_sync is False
    assert reloaded.capture_dir == "/tmp/captures"


def test_gsf_error_classification_and_prepare() -> None:
    err = classify_gsf_error(RuntimeError("sqlite3: unable to open database file gservices.db"))
    assert isinstance(err, GsfError)
    assert err.kind == GsfErrorKind.NO_GAPPS
    assert err.remediation

    class _FakeService:
        def __init__(self) -> None:
            self.started = False
            self.waited = False

        async def get_session_info(self) -> SessionInfo:
            return SessionInfo(state=SessionState.STOPPED)

        async def start_session(self) -> bool:
            self.started = True
            return True

        async def wait_for_boot(self, timeout: int = 60) -> bool:
            self.waited = True
            return True

    svc = _FakeService()
    asyncio.run(prepare_gsf_instance(svc))  # type: ignore[arg-type]
    assert svc.started and svc.waited


def test_diagnostics_remediation_and_single_check(tmp_path: Path) -> None:
    summary = collect_diagnostics_summary(tmp_path, include_system_logs=False)
    checks = summary["checks"]
    assert checks
    assert all("id" in c and "remediation" in c for c in checks)
    single = run_single_check("binder", tmp_path)
    assert single is not None
    assert single.check_id == "binder"


def test_reserved_shortcuts_and_duplicate_detection() -> None:
    assert "F11" in RESERVED_SHORTCUTS
    assert is_reserved_shortcut("F11") is not None
    assert is_reserved_shortcut("Space") is None

    mgr = KeyMappingManager(EventBus())

    class _Widget:
        def __init__(self, wid: int) -> None:
            self.id = wid
            self.key_combination = None

        def on_key_triggered(self, *_args: object) -> None:
            pass

        def on_key_released(self, *_args: object) -> None:
            pass

    w1, w2 = _Widget(1), _Widget(2)
    mgr.subscribe(w1, ("A",))  # type: ignore[arg-type]
    mgr.subscribe(w2, ("A",))  # type: ignore[arg-type]
    dupes = mgr.find_duplicates()
    assert dupes
    assert mgr.duplicate_target_ids() == {id(w1), id(w2)}


def test_slice5_emulator_sync_toolbar_recording_and_offline_macro_contracts() -> None:
    repo = Path(__file__).resolve().parents[1]
    ui_emu = repo / "app" / "waydroid_aio" / "ui" / "emulator"
    engine_dir = repo / "app" / "waydroid_aio" / "engine"

    emu_text = (ui_emu / "emulator_window.py").read_text(encoding="utf-8")
    assert "on_state_changed=self._on_sync_state_changed" not in emu_text
    assert "supports_x11_window_control()" in emu_text
    assert "def run_local_action(" in emu_text
    assert 'on_open_extensions=lambda: self.open_instance_manager(tab="extensions")' in emu_text
    assert "if paused is None:" in emu_text
    assert "self.transfer_coordinator.retry_task(" in emu_text
    assert "show_error_dialog(" in emu_text

    tb_text = (ui_emu / "emulator_toolbar.py").read_text(encoding="utf-8")
    assert "Sync ({n})" in tb_text
    assert 'f"M:{status.follower_count}"' not in tb_text

    sync_text = (ui_emu / "sync_popover.py").read_text(encoding="utf-8")
    assert "supports_x11_window_control()" in sync_text
    assert "self._bulk_row.set_visible(has_peers)" in sync_text
    assert "restore via Instance Manager" in sync_text

    tools_text = (engine_dir / "emulator_tools.py").read_text(encoding="utf-8")
    assert "require_device: bool = True" in tools_text
    assert "audio_warning" in tools_text

    rec_text = (engine_dir / "input_recording.py").read_text(encoding="utf-8")
    assert "require_device=False" in rec_text
    assert "Connect to the Android Instance before recording a macro." in rec_text

    macro_text = (ui_emu / "macro_dialog.py").read_text(encoding="utf-8")
    assert "reserved_macro_hotkeys()" in macro_text

"""Tests for Vertical Slice 5: Input hot path, SyncBus security/re-election, BootState, Macros, Diagnostics."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
import tarfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
APP_DIR = REPO / "app"

if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))


def test_event_bus_uses_slots_and_dispatches_passed_event():
    from waydroid_aio.engine.core.event_bus import Event, EventBus, EventType, HandlerInfo

    assert hasattr(Event, "__slots__")
    assert hasattr(HandlerInfo, "__slots__")

    bus = EventBus()
    received: list[Event] = []
    bus.subscribe(EventType.MOUSE_MOTION, lambda e: received.append(e))

    evt = Event(EventType.MOUSE_MOTION, "src", {"x": 10, "y": 20})
    bus.emit(evt)
    assert len(received) == 1
    assert received[0] is evt


def test_key_mapping_manager_uses_cached_registered_combos():
    from waydroid_aio.engine.core.event_bus import EventBus
    from waydroid_aio.engine.core.handler.event_handlers import (
        InputEvent,
        InputEventType,
    )
    from waydroid_aio.engine.core.handler.mapping.key_mapping_manager import KeyMappingManager
    from waydroid_aio.engine.core.key_system import KeyCombination, KeyRegistry

    bus = EventBus()
    mgr = KeyMappingManager(bus)
    reg = KeyRegistry()

    triggered: list[str] = []

    class DummyTarget:
        def on_key_triggered(self, combo, event):
            triggered.append(str(combo))
            return True

        def on_key_released(self, combo, event):
            return True

    t1 = DummyTarget()
    t2 = DummyTarget()
    combo_long = KeyCombination.from_names(["Ctrl_L", "Shift_L", "A"], reg)
    combo_short = KeyCombination.from_names(["A"], reg)
    mgr.subscribe(t1, combo_short)
    mgr.subscribe(t2, combo_long)

    # Press Ctrl_L, Shift_L, A — longest registered combo must be evaluated first
    for name in ("Ctrl_L", "Shift_L", "A"):
        k = reg.get_by_name(name)
        assert k is not None
        mgr.handle_key_press(InputEvent(event_type=InputEventType.KEY_PRESS, key=k))

    assert str(combo_long) in triggered
    assert str(combo_short) in triggered
    assert triggered.index(str(combo_long)) < triggered.index(str(combo_short))


def test_sync_bus_private_socket_and_hub_reelection(tmp_path):
    from waydroid_aio.core.sync_bus import SyncBus, SyncEvent

    sock_dir = tmp_path / "sync-runtime"
    sock_path = sock_dir / "sync.sock"

    async def scenario():
        hub_bus = SyncBus("inst-a", 0, socket_path=sock_path, instance_name="Alpha")
        follower_bus = SyncBus("inst-b", 1, socket_path=sock_path, instance_name="Beta")

        received: list[SyncEvent] = []
        follower_bus.on_event(lambda ev: received.append(ev))

        await hub_bus.start()
        await follower_bus.start()

        # Verify socket permissions (0600) and parent dir (0700)
        assert stat.S_IMODE(os.stat(sock_path).st_mode) == 0o600
        assert stat.S_IMODE(os.stat(sock_dir).st_mode) == 0o700

        await asyncio.sleep(0.05)
        hub_bus.set_targets({"inst-b"})
        await hub_bus.broadcast(SyncEvent(kind="key", payload={"keycode": 4}))
        await asyncio.sleep(0.05)
        assert len(received) == 1
        assert received[0].kind == "key"

        # Stop original hub; follower must clear stale peers and re-elect itself as hub
        await hub_bus.stop()
        await asyncio.sleep(0.4)
        assert follower_bus.list_peers() == []
        assert sock_path.exists()

        # A third peer can now connect to the re-elected hub
        peer_c = SyncBus("inst-c", 2, socket_path=sock_path, instance_name="Gamma")
        await peer_c.start()
        await asyncio.sleep(0.05)
        assert "inst-c" in follower_bus.list_peers()

        await peer_c.stop()
        await follower_bus.stop()

    asyncio.run(scenario())


def test_sync_bus_peer_uid_matches_fails_closed():
    import struct

    from waydroid_aio.core.sync_bus import _peer_uid_matches

    class _FakeWriter:
        def __init__(self, sock: object) -> None:
            self._sock = sock

        def get_extra_info(self, name: str) -> object:
            return self._sock if name == "socket" else None

    class _ErrorSock:
        def getsockopt(self, *_args: object) -> bytes:
            raise OSError("ENOPROTOOPT")

    class _UidSock:
        def __init__(self, uid: int) -> None:
            self._uid = uid

        def getsockopt(self, *_args: object) -> bytes:
            return struct.pack("3i", 1234, self._uid, 1000)

    # Missing socket must fail closed
    assert _peer_uid_matches(_FakeWriter(None)) is False  # type: ignore[arg-type]
    # getsockopt OSError must fail closed
    assert _peer_uid_matches(_FakeWriter(_ErrorSock())) is False  # type: ignore[arg-type]
    # Mismatched UID must fail closed
    other_uid = os.geteuid() + 1
    assert _peer_uid_matches(_FakeWriter(_UidSock(other_uid))) is False  # type: ignore[arg-type]
    # Matching effective UID succeeds
    assert _peer_uid_matches(_FakeWriter(_UidSock(os.geteuid()))) is True  # type: ignore[arg-type]


def test_boot_state_machine_transitions():
    from waydroid_aio.core.boot_state import BootPhase, BootStateMachine, RecoveryAction

    sm = BootStateMachine()
    seen: list[BootPhase] = []
    sm.on_change(lambda s: seen.append(s.phase))

    sm.transition(BootPhase.WAITING_ANDROID)
    sm.transition(BootPhase.CONNECTING_DISPLAY)
    sm.transition(BootPhase.READY)
    assert seen == [BootPhase.WAITING_ANDROID, BootPhase.CONNECTING_DISPLAY, BootPhase.READY]
    assert not sm.state.busy

    err = sm.fail("ADB timed out", error_detail="timeout")
    assert err.phase == BootPhase.ERROR
    assert RecoveryAction.RETRY in err.recovery_actions
    assert RecoveryAction.OPEN_DIAGNOSTICS in err.recovery_actions


def test_macro_store_persistence(tmp_path):
    from waydroid_aio.core.macro_store import MacroEntry, MacroStore

    store = MacroStore(tmp_path / "macros.json")
    assert store.list_macros() == []

    m = MacroEntry(
        id="combo-1", name="Daily Farm", commands=("tap 100 200", "sleep 500"), repeat_count=3
    )
    store.save_macro(m)

    loaded = store.list_macros()
    assert len(loaded) == 1
    assert loaded[0].name == "Daily Farm"
    assert loaded[0].repeat_count == 3

    assert store.delete_macro("combo-1") is True
    assert store.list_macros() == []


def test_diagnostics_service_and_log_ring_buffer(tmp_path):
    from waydroid_aio.core.diagnostics_service import (
        collect_diagnostics_summary,
        export_diagnostics_bundle,
    )
    from waydroid_aio.core.log import get_recent_logs, logger

    logger.info("Slice 5 diagnostics test marker")
    recent = get_recent_logs(50)
    assert any("Slice 5 diagnostics test marker" in line for line in recent)

    summary = collect_diagnostics_summary(aio_home=tmp_path)
    assert "checks" in summary
    assert len(summary["checks"]) >= 3

    bundle = export_diagnostics_bundle(tmp_path / "diag.tar.gz", aio_home=tmp_path)
    assert bundle.is_file()
    with tarfile.open(bundle, "r:gz") as tf:
        names = tf.getnames()
        assert "diagnostics.json" in names
        assert "recent.log" in names
        data = json.loads(tf.extractfile("diagnostics.json").read().decode("utf-8"))
        assert data["aio_home"] == str(tmp_path)

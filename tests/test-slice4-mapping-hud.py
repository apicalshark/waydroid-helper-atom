"""Tests for Slice 4: Profile Undo Transactions, Reserved Shortcuts & PerfMetrics Reset."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

from waydroid_aio.core.perf_metrics import GuestFpsTracker, PerfMetricsCollector
from waydroid_aio.engine.core.handler.mapping.key_mapping_manager import (
    RESERVED_SHORTCUTS,
    is_reserved_shortcut,
)
from waydroid_aio.engine.mapping_profiles import ProfileEdit, ProfileWorkspace


def _make_workspace(tmp_path: Path) -> tuple[ProfileWorkspace, dict]:
    state: dict = {
        "widgets": [{"type": "singleclick", "x": 10, "y": 20, "width": 50, "height": 50}]
    }
    window = MagicMock()
    window.layout_service.serialize_layout.side_effect = lambda _w: dict(state)
    window.workspace_manager.iter_widgets.return_value = []

    def _restore(data, *_args):
        state.clear()
        state.update(data)
        return len(data.get("widgets", []))

    window.layout_service.restore_layout.side_effect = _restore
    ws = ProfileWorkspace(window, tmp_path)
    ws.edit = ProfileEdit(
        ident=None,
        name="Profile 1",
        initial_name="Profile 1",
        initial=dict(state),
        previous=dict(state),
    )
    return ws, state


def test_profile_workspace_undo_transactions_only_commit_on_change(tmp_path: Path) -> None:
    ws, state = _make_workspace(tmp_path)
    assert not ws.can_undo()

    # No-op transaction should NOT push to undo stack
    ws.begin_transaction()
    assert ws.commit_transaction() is False
    assert not ws.can_undo()

    # Real drag/resize transaction should push 1 undo entry and restore on undo
    ws.begin_transaction()
    state["widgets"] = [{"type": "singleclick", "x": 100, "y": 200, "width": 50, "height": 50}]
    assert ws.commit_transaction() is True
    assert ws.can_undo()

    assert ws.undo() is True
    assert state["widgets"][0]["x"] == 10
    assert ws.can_redo()

    assert ws.redo() is True
    assert state["widgets"][0]["x"] == 100

    # Cancel transaction discards pending snapshot
    ws.begin_transaction()
    ws.cancel_transaction()
    assert ws.commit_transaction() is False


def test_reserved_shortcuts_registry_covers_emulator_shortcuts() -> None:
    for key in (
        "F1",
        "F3",
        "F9",
        "Shift+F9",
        "F11",
        "F12",
        "Alt+G",
        "Ctrl+R",
        "Ctrl+Shift+S",
        "Ctrl+Alt+H",
    ):
        assert key in RESERVED_SHORTCUTS
        assert is_reserved_shortcut(key) is not None
    assert is_reserved_shortcut("W") is None


def test_perf_metrics_and_fps_tracker_reset_clears_deltas() -> None:
    fps = GuestFpsTracker()
    assert fps.update(100, now=1.0) is None
    val = fps.update(160, now=2.0)
    assert val is not None and abs(val - 60.0) < 0.1
    fps.reset()
    assert fps.update(200, now=10.0) is None

    collector = PerfMetricsCollector(slot=0)
    collector._last_usage_usec = 500000
    collector._last_ts = 1.0
    collector.reset()
    assert collector._last_usage_usec is None
    assert collector._last_ts is None

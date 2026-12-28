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


def test_is_reserved_shortcut_normalizes_modifiers_and_order() -> None:
    assert is_reserved_shortcut("Control_L+r") is not None
    assert is_reserved_shortcut("r+Control_R") is not None
    assert is_reserved_shortcut("Shift_R+Control_L+s") is not None
    assert is_reserved_shortcut("Alt_L+Control_L+h") is not None
    assert is_reserved_shortcut("Shift_L+F1") is not None
    assert is_reserved_shortcut("Control_L+x") is None


def test_macro_split_script_sections_ignores_comments_and_is_case_insensitive() -> None:
    import ast
    from pathlib import Path

    repo = Path(__file__).resolve().parents[1]
    src = (
        repo / "app" / "waydroid_aio" / "engine" / "widgets" / "components" / "macro.py"
    ).read_text(encoding="utf-8")
    tree = ast.parse(src)
    # Extract and execute split_script_sections directly without importing GTK/gi
    cls_node = next(
        n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name == "CommandParser"
    )
    fn_node = next(
        n
        for n in cls_node.body
        if isinstance(n, ast.FunctionDef) and n.name == "split_script_sections"
    )
    ns: dict[str, object] = {}
    mod = ast.Module(
        body=[
            ast.ClassDef(name="_Parser", bases=[], keywords=[], body=[fn_node], decorator_list=[])
        ],
        type_ignores=[],
    )
    ast.fix_missing_locations(mod)
    exec(compile(mod, "<macro>", "exec"), ns)
    parser_cls = ns["_Parser"]

    script = "\n".join(
        [
            "# release_actions in a comment must not split",
            "click 100,200",
            "  RELEASE_ACTIONS  ",
            "click 300,400",
        ]
    )
    press, release = parser_cls.split_script_sections(script)  # type: ignore[attr-defined]
    assert any("click 100,200" in line for line in press)
    assert not any("click 300,400" in line for line in press)
    assert release == ["click 300,400"]
    assert "CommandParser.split_script_sections(" in src


def test_shortcuts_registry_includes_boss_key_and_edit_mode_chord() -> None:
    from pathlib import Path

    repo = Path(__file__).resolve().parents[1]
    src = (repo / "app" / "waydroid_aio" / "ui" / "shortcuts.py").read_text(encoding="utf-8")
    assert '"manager.boss-key"' in src
    assert '"<Control><Alt>h"' in src
    assert '"<Shift>F1"' in src
    assert "allow_in_edit_mode" in src
    assert "allow_in_ime" in src

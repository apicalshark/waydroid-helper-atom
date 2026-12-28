"""Headless per-instance Macro Library persistence (zero GTK/GLib)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .atomic_fs import atomic_write_json, backup_corrupt_file, locked_update

_SAFE_MACRO_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

_MODIFIER_ORDER = ("Ctrl", "Alt", "Shift", "Super")
_MODIFIER_ALIASES = {
    "ctrl": "Ctrl",
    "control": "Ctrl",
    "alt": "Alt",
    "shift": "Shift",
    "super": "Super",
    "meta": "Super",
}


def normalize_hotkey(hotkey: str) -> str:
    """Canonicalize a hotkey string such as 'ctrl+shift+f6' -> 'Ctrl+Shift+F6'."""
    raw = str(hotkey or "").strip()
    if not raw:
        return ""
    parts = [p.strip() for p in raw.split("+") if p.strip()]
    if not parts:
        return ""
    mods: set[str] = set()
    key_part = ""
    for part in parts:
        low = part.lower()
        if low in _MODIFIER_ALIASES:
            mods.add(_MODIFIER_ALIASES[low])
        else:
            key_part = part
    if not key_part:
        return ""
    if len(key_part) == 1:
        key_part = key_part.upper()
    elif key_part.lower().startswith("f") and key_part[1:].isdigit():
        key_part = "F" + key_part[1:]
    ordered_mods = [m for m in _MODIFIER_ORDER if m in mods]
    return "+".join([*ordered_mods, key_part])


@dataclass(frozen=True, slots=True)
class MacroEntry:
    """One saved touch/key macro script inside an Android Instance's Macro Library."""

    id: str
    name: str
    commands: tuple[str, ...] = ()
    repeat_count: int = 1
    speed: float = 1.0
    infinite_loop: bool = False
    interval_ms: int = 0
    max_duration_sec: int = 0
    auto_start: bool = False
    recording: dict[str, Any] | None = None
    hotkey: str = ""

    @property
    def step_count(self) -> int:
        if isinstance(self.recording, dict) and isinstance(self.recording.get("events"), list):
            return len(self.recording["events"])
        return len(self.commands)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "commands": list(self.commands),
            "repeat_count": max(1, int(self.repeat_count)),
            "speed": max(0.25, min(4.0, float(self.speed))),
            "infinite_loop": bool(self.infinite_loop),
            "interval_ms": max(0, int(self.interval_ms)),
            "max_duration_sec": max(0, int(self.max_duration_sec)),
            "auto_start": bool(self.auto_start),
        }
        norm_hotkey = normalize_hotkey(self.hotkey)
        if norm_hotkey:
            payload["hotkey"] = norm_hotkey
        if isinstance(self.recording, dict):
            payload["recording"] = self.recording
        return payload

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> MacroEntry:
        mid = str(raw.get("id") or "").strip()
        if not _SAFE_MACRO_ID_RE.fullmatch(mid):
            raise ValueError(f"Invalid macro id: {mid!r}")
        name = str(raw.get("name") or mid).strip()
        raw_cmds = raw.get("commands") or []
        commands = tuple(str(c) for c in raw_cmds if isinstance(c, str) and c.strip())
        repeat_count = max(1, int(raw.get("repeat_count", 1)))
        speed = max(0.25, min(4.0, float(raw.get("speed", 1.0))))
        infinite_loop = bool(raw.get("infinite_loop", False))
        interval_ms = max(0, int(raw.get("interval_ms", 0)))
        max_duration_sec = max(0, int(raw.get("max_duration_sec", 0)))
        auto_start = bool(raw.get("auto_start", False))
        hotkey = normalize_hotkey(str(raw.get("hotkey") or ""))
        raw_rec = raw.get("recording")
        recording = (
            raw_rec
            if isinstance(raw_rec, dict)
            and raw_rec.get("version") == 1
            and isinstance(raw_rec.get("events"), list)
            else None
        )
        return cls(
            id=mid,
            name=name,
            commands=commands,
            repeat_count=repeat_count,
            speed=speed,
            infinite_loop=infinite_loop,
            interval_ms=interval_ms,
            max_duration_sec=max_duration_sec,
            auto_start=auto_start,
            recording=recording,
            hotkey=hotkey,
        )


def merge_macro_recordings(
    entries: list[MacroEntry],
    *,
    macro_id: str,
    name: str,
    gap_sec: float = 0.05,
) -> MacroEntry:
    """Flat-merge multiple recorded MacroEntries sequentially into a single MacroEntry."""
    merged_events: list[list[Any]] = []
    offset = 0.0
    for entry in entries:
        if not isinstance(entry.recording, dict):
            continue
        raw_events = entry.recording.get("events")
        if not isinstance(raw_events, list) or not raw_events:
            continue
        last_ts = 0.0
        for item in raw_events:
            if not isinstance(item, (list, tuple)) or len(item) != 3:
                continue
            ts = float(item[0])
            last_ts = max(last_ts, ts)
            merged_events.append([round(offset + ts, 6), item[1], item[2]])
        offset += last_ts + max(0.0, float(gap_sec))
    if not merged_events:
        raise ValueError("Selected macros contain no recorded events to merge.")
    return MacroEntry(
        id=macro_id,
        name=name,
        recording={"version": 1, "events": merged_events},
    )


class MacroStore:
    """Manages saved macros under `<instance_dir>/helper-config/macros.json`."""

    def __init__(self, macros_path: Path) -> None:
        self.macros_path = Path(macros_path)
        self.last_recovery_warning: str | None = None

    def list_macros(self) -> list[MacroEntry]:
        self.last_recovery_warning = None
        if not self.macros_path.is_file():
            return []
        try:
            data = json.loads(self.macros_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            backup = backup_corrupt_file(self.macros_path)
            self.last_recovery_warning = (
                f"Recovered from corrupt macros file ({exc}); backup saved to {backup}"
            )
            return []
        except OSError:
            return []
        raw_list = data.get("macros", []) if isinstance(data, dict) else []
        entries: list[MacroEntry] = []
        for item in raw_list:
            if isinstance(item, dict):
                try:
                    entries.append(MacroEntry.from_dict(item))
                except (ValueError, TypeError):
                    continue
        return entries

    def save_macro(self, entry: MacroEntry) -> MacroEntry:
        if not _SAFE_MACRO_ID_RE.fullmatch(entry.id):
            raise ValueError(f"Invalid macro id: {entry.id!r}")
        with locked_update(self.macros_path):
            macros = [m for m in self.list_macros() if m.id != entry.id]
            macros.append(entry)
            self._write(macros)
            return entry

    def delete_macro(self, macro_id: str) -> bool:
        with locked_update(self.macros_path):
            existing = self.list_macros()
            kept = [m for m in existing if m.id != macro_id]
            if len(kept) == len(existing):
                return False
            self._write(kept)
            return True

    def _write(self, macros: list[MacroEntry]) -> None:
        atomic_write_json(self.macros_path, {"macros": [m.to_dict() for m in macros]})

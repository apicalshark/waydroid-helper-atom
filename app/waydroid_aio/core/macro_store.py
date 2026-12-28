"""Headless per-instance Macro Library persistence (zero GTK/GLib)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .atomic_fs import atomic_write_json, backup_corrupt_file, locked_update

_SAFE_MACRO_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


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
        }
        if self.hotkey:
            payload["hotkey"] = self.hotkey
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
        hotkey = str(raw.get("hotkey") or "").strip()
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
            recording=recording,
            hotkey=hotkey,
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

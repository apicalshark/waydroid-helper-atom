"""Local per-device mapping profiles and the lifetime of a single edit session."""

from __future__ import annotations

import json
import math
import re
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import dataclass
from gettext import gettext as _
from pathlib import Path
from uuid import uuid4

from waydroid_aio.build_features import GAMEPAD
from waydroid_aio.core.atomic_fs import atomic_write_json, backup_corrupt_file
from waydroid_aio.core.log import logger

_PROFILE_CACHE: dict[Path, tuple[tuple[int, int], dict]] = {}
_SELECTION_WRITER = ThreadPoolExecutor(max_workers=1, thread_name_prefix="profile-select")


class ProfileLibrary:
    INPUTS = ("keyboard", "gamepad") if GAMEPAD else ("keyboard",)

    def __init__(self, root: Path, package: str, kind: str):
        if (
            kind not in self.INPUTS
            or not re.fullmatch(r"[\w.]+", package)
            or package in (".", "..")
        ):
            raise ValueError("Invalid mapping profile scope")
        self.kind = kind
        self.folder = root / package / kind

    @staticmethod
    def write(path, data):
        atomic_write_json(path, data, indent=2, ensure_ascii=False, allow_nan=False)

    @classmethod
    def clear_cache(cls) -> None:
        _PROFILE_CACHE.clear()

    def path(self, ident):
        if not re.fullmatch("[a-f0-9]{32}", ident):
            raise ValueError("Invalid profile identifier")
        return self.folder / (ident + ".json")

    def read(self, ident):
        profile_path = self.path(ident)
        st = profile_path.stat()
        key = (st.st_mtime_ns, st.st_size)
        cached = _PROFILE_CACHE.get(profile_path)
        if cached is not None and cached[0] == key:
            return deepcopy(cached[1])
        data = self.validate(json.loads(profile_path.read_text(encoding="utf-8")))
        _PROFILE_CACHE[profile_path] = (key, deepcopy(data))
        return data

    def read_metadata(self, ident) -> tuple[str, bool]:
        """Return (name, pinned) from the (mtime_ns, size)-cached profile without deep copying."""
        profile_path = self.path(ident)
        st = profile_path.stat()
        key = (st.st_mtime_ns, st.st_size)
        cached = _PROFILE_CACHE.get(profile_path)
        if cached is not None and cached[0] == key:
            data = cached[1]
        else:
            data = self.validate(json.loads(profile_path.read_text(encoding="utf-8")))
            _PROFILE_CACHE[profile_path] = (key, data)
        info = data["profile"]
        if not isinstance(info["name"], str):
            raise ValueError("Invalid profile name")
        return info["name"], bool(info.get("pinned"))

    @staticmethod
    def validate(data):
        if not isinstance(data, dict) or not isinstance(data.get("widgets"), list):
            raise ValueError(_("Invalid mapping layout"))
        resolution = data.get("screen_resolution") or {}
        if not isinstance(resolution, dict) or any(
            type(size) not in (float, int) or not math.isfinite(size) or size <= 0
            for size in resolution.values()
        ):
            raise ValueError(_("Invalid mapping layout"))
        if not isinstance(data.get("profile", {}), dict):
            raise ValueError(_("Invalid mapping layout"))
        for item in data["widgets"]:
            if not isinstance(item, dict) or not isinstance(item.get("type"), str):
                raise ValueError(_("Invalid mapping layout"))
            bindings = item.get("default_keys", [])
            directions = item.get("direction_keys", {})
            if not isinstance(bindings, list) or not isinstance(directions, dict):
                raise ValueError(_("Invalid mapping layout"))
            for combo in [*bindings, *directions.values()]:
                if not isinstance(combo, list) or not all(isinstance(k, str) for k in combo):
                    raise ValueError(_("Invalid mapping layout"))
            for field in ("x", "y", "width", "height"):
                value = item.get(field, 100)
                if type(value) not in (int, float) or not math.isfinite(value):
                    raise ValueError(_("Invalid mapping layout"))
                if field in ("width", "height") and value <= 0:
                    raise ValueError(_("Invalid mapping layout"))
            if not isinstance(item.get("config", {}), dict) or not all(
                isinstance(cfg, dict) for cfg in item.get("config", {}).values()
            ):
                raise ValueError(_("Invalid mapping layout"))
        return data

    def entries(self):
        entries = []
        for path in self.folder.glob("*.json"):
            try:
                name, pinned = self.read_metadata(path.stem)
                entries.append((path.stem, name, pinned))
            except (KeyError, ValueError, TypeError, OSError):
                logger.warning("Unreadable mapping profile %s", path, exc_info=True)
        return sorted(entries, key=lambda p: (not p[2], p[1].casefold(), p[0]))

    def save(self, name, layout, ident=None, pinned=False):
        if not name.strip():
            raise ValueError(_("Enter a profile name"))
        ident = ident or uuid4().hex
        layout = self.validate(layout)
        info = dict(
            layout.get("profile", {}),
            name=name.strip(),
            pinned=bool(pinned),
            input=self.kind,
        )
        data = dict(layout, profile=info)
        target = self.path(ident)
        self.write(target, data)
        try:
            st = target.stat()
            _PROFILE_CACHE[target] = ((st.st_mtime_ns, st.st_size), deepcopy(data))
        except OSError:
            _PROFILE_CACHE.pop(target, None)
        return ident

    def select(self, ident, *, async_write: bool = False):
        if ident is not None:
            self.read(ident)
        active_path = self.folder / "active"
        if async_write:
            _SELECTION_WRITER.submit(self.write, active_path, ident)
        else:
            self.write(active_path, ident)

    def active(self):
        active_path = self.folder / "active"
        try:
            ident = json.loads(active_path.read_text(encoding="utf-8"))
            return ident if ident and self.path(ident).is_file() else None
        except FileNotFoundError:
            return None
        except (ValueError, TypeError, OSError):
            backup_corrupt_file(active_path)
            logger.warning("Unreadable profile selection in %s", self.folder, exc_info=True)
            return None


GAMEPAD_CONTROLS = frozenset(
    {
        "singleclick",
        "repeatedclick",
        "swipe",
        "analogstick",
        "rightstick",
        "triggerslider",
        "dualstagetrigger",
        "gamepadskillcasting",
        "gamepadcancelcasting",
        "macro",
    }
)


def supports_control(kind, control):
    if kind == "gamepad":
        return control in GAMEPAD_CONTROLS
    return control not in {
        "analogstick",
        "rightstick",
        "triggerslider",
        "dualstagetrigger",
        "gamepadskillcasting",
        "gamepadcancelcasting",
    }


def layout_for_input(data, kind):
    """Read old mixed JSON layouts without assigning foreign keys to this device."""
    ProfileLibrary.validate(data)
    declared = data.get("profile", {}).get("input")
    if declared and declared != kind:
        raise ValueError(_("This profile belongs to the other input device"))
    result = deepcopy(data)
    widgets = []
    for item in result["widgets"]:
        if kind == "gamepad" and item["type"] == "skillcasting":
            # The old widget already used its placed diameter for the guest
            # touch range. Keep that geometry and binding, and discard only
            # settings that described the mouse projection and cast timing.
            item["type"] = "gamepadskillcasting"
            item["config"] = {
                k: v for k, v in item.get("config", {}).items() if k in ("show_hint", "hint_note")
            }
        elif kind == "gamepad" and item["type"] == "cancelcasting":
            item["type"] = "gamepadcancelcasting"
        if not supports_control(kind, item["type"]):
            continue
        combos = item.get("default_keys", [])
        if combos:
            local = [
                combo
                for combo in combos
                if combo
                and all(
                    isinstance(key, str) and key.startswith("Pad_") == (kind == "gamepad")
                    for key in combo
                )
            ]
            if not local:
                continue
            if local != combos:
                item.pop("text", None)
            item["default_keys"] = local
        if kind == "keyboard" and "direction_keys" in item:
            for side, keys in item["direction_keys"].items():
                if any(key.startswith("Pad_") for key in keys):
                    item["direction_keys"][side] = []
        widgets.append(item)
    if data["widgets"] and not widgets:
        raise ValueError(_("This layout has no controls for this input device"))
    result["widgets"] = widgets
    return result


@dataclass
class ProfileEdit:
    ident: str | None
    name: str
    initial_name: str
    initial: dict
    previous: dict


class ProfileWorkspace:
    """One foreground application, one input family and at most one editor."""

    MAX_UNDO_DEPTH = 50

    def __init__(self, window, root):
        self.window = window
        self.root = root
        self.package = "home"
        self.kind = self.preferred_input(self.package)
        self.edit = None
        self._undo_stack: list[tuple[str, dict]] = []
        self._redo_stack: list[tuple[str, dict]] = []
        self._pending_tx: tuple[str, dict] | None = None

    def clear_history(self) -> None:
        self._undo_stack.clear()
        self._redo_stack.clear()
        self._pending_tx = None

    def can_undo(self) -> bool:
        return self.edit is not None and bool(self._undo_stack)

    def can_redo(self) -> bool:
        return self.edit is not None and bool(self._redo_stack)

    def begin_transaction(self) -> None:
        """Start a multi-step undo transaction (drag, resize, settings popover, key capture)."""
        if self.edit is None or self._pending_tx is not None:
            return
        self._pending_tx = (self.edit.name, deepcopy(self.capture()))

    def commit_transaction(self) -> bool:
        """Commit the active undo transaction only if the profile actually changed."""
        pending = self._pending_tx
        self._pending_tx = None
        if self.edit is None or pending is None:
            return False
        current = (self.edit.name, self.capture())
        if current == pending:
            return False
        if not self._undo_stack or self._undo_stack[-1] != pending:
            self._undo_stack.append(pending)
            if len(self._undo_stack) > self.MAX_UNDO_DEPTH:
                self._undo_stack.pop(0)
        self._redo_stack.clear()
        return True

    def cancel_transaction(self) -> None:
        """Discard an in-flight undo transaction without recording a snapshot."""
        self._pending_tx = None

    def push_undo_snapshot(self) -> None:
        if self.edit is None or self._pending_tx is not None:
            return
        snap = (self.edit.name, deepcopy(self.capture()))
        if self._undo_stack and self._undo_stack[-1] == snap:
            return
        self._undo_stack.append(snap)
        if len(self._undo_stack) > self.MAX_UNDO_DEPTH:
            self._undo_stack.pop(0)
        self._redo_stack.clear()

    def undo(self) -> bool:
        if not self.can_undo() or self.edit is None:
            return False
        current = (self.edit.name, deepcopy(self.capture()))
        self._redo_stack.append(current)
        if len(self._redo_stack) > self.MAX_UNDO_DEPTH:
            self._redo_stack.pop(0)
        prev_name, prev_layout = self._undo_stack.pop()
        self.edit.name = prev_name
        self.restore(prev_layout)
        return True

    def redo(self) -> bool:
        if not self.can_redo() or self.edit is None:
            return False
        current = (self.edit.name, deepcopy(self.capture()))
        self._undo_stack.append(current)
        if len(self._undo_stack) > self.MAX_UNDO_DEPTH:
            self._undo_stack.pop(0)
        next_name, next_layout = self._redo_stack.pop()
        self.edit.name = next_name
        self.restore(next_layout)
        return True

    def library(self, kind=None):
        return ProfileLibrary(self.root, self.package, kind or self.kind)

    def capture(self):
        return self.window.layout_service.serialize_layout(
            self.window.workspace_manager.iter_widgets()
        )

    def restore(self, data):
        return self.window.layout_service.restore_layout(
            deepcopy(data),
            self.window.widget_factory,
            lambda: self.window.on_clear_widgets(None),
            self.window.attach_widget_at_position,
        )

    def load_initial(self):
        lib = self.library()
        ident = lib.active()
        try:
            data = layout_for_input(lib.read(ident), self.kind) if ident else {"widgets": []}
            if self.restore(data) != len(data["widgets"]):
                raise ValueError(_("Could not load every control in this profile"))
        except (ValueError, OSError, TypeError, KeyError):
            logger.exception("Could not restore %s profile for %s", self.kind, self.package)
            self.restore({"widgets": []})

    def preferred_input(self, package):
        # Profiles use the Android package name, not the transient task ID.
        # Two tasks of one app therefore share selection across relaunches.
        path = ProfileLibrary(self.root, package, "keyboard").folder.parent / "input"
        try:
            kind = json.loads(path.read_text(encoding="utf-8"))
            if kind in ProfileLibrary.INPUTS:
                return kind
        except FileNotFoundError:
            pass
        except ValueError:
            backup_corrupt_file(path)
            logger.warning("Could not read input device selection for %s", package, exc_info=True)
        except OSError:
            logger.warning("Could not read input device selection for %s", package, exc_info=True)
        return "keyboard"

    def switch(self, package, kind=None):
        if self.edit:
            return False
        selected = kind or self.preferred_input(package)
        if (package, selected) == (self.package, self.kind):
            return False
        library = ProfileLibrary(self.root, package, selected)
        if kind is not None:
            ProfileLibrary.write(library.folder.parent / "input", kind)
        self.package, self.kind = package, selected
        self.load_initial()
        return True

    def apply(self, ident):
        if self.edit:
            return None
        lib = self.library()
        data = layout_for_input(lib.read(ident), self.kind)
        previous = self.capture()
        self.window._release_mapping_input()
        try:
            if self.restore(data) != len(data["widgets"]):
                raise ValueError(_("Could not load every control in this profile"))
            lib.select(ident, async_write=True)
            return str(data.get("profile", {}).get("name") or "")
        except Exception:
            self.restore(previous)
            raise

    def begin_edit(self, new=False, ident=None):
        if self.edit:
            return
        lib = self.library()
        previous = self.capture()
        target = None if new else ident or lib.active()
        if target:
            data = layout_for_input(lib.read(target), self.kind)
            name = data["profile"]["name"]
            if ident is not None and self.restore(data) != len(data["widgets"]):
                self.restore(previous)
                raise ValueError(_("Could not load every control in this profile"))
        else:
            names = {entry[1] for entry in lib.entries()}
            number = 1
            while _("Custom profile (%d)") % number in names:
                number += 1
            name = _("Custom profile (%d)") % number
            if new:
                self.restore({"widgets": []})
        self.edit = ProfileEdit(target, name, name, self.capture(), previous)
        self.clear_history()

    def dirty(self):
        return self.edit is not None and (
            self.edit.name != self.edit.initial_name
            or self.capture()["widgets"] != self.edit.initial["widgets"]
        )

    def finish(self, save):
        edit = self.edit
        if edit is None:
            return
        if save and self.dirty():
            lib = self.library()
            previous_file = lib.read(edit.ident) if edit.ident else None
            info = previous_file["profile"] if previous_file else {}
            layout = dict(self.capture(), profile=info)
            ident = lib.save(edit.name, layout, edit.ident, info.get("pinned", False))
            if lib.active() != ident:
                # Saving the document and selecting it update separate files.
                # Roll back the document when selection fails so Retry cannot
                # create duplicates and Cancel still restores the original.
                try:
                    lib.select(ident)
                except (OSError, ValueError):
                    if previous_file is None:
                        lib.path(ident).unlink()
                    else:
                        lib.write(lib.path(ident), previous_file)
                    raise
        elif not save or not edit.ident:
            self.restore(edit.previous)
        elif edit.ident:
            self.library().select(edit.ident)
        self.edit = None
        self.clear_history()


MappingProfiles = ProfileWorkspace

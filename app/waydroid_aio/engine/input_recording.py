"""Record and replay the Android input delivered by this mapping workspace."""

import asyncio
import json
import math
import time
from dataclasses import asdict, replace
from gettext import gettext as _

from gi.repository import Gio

from waydroid_aio.core.log import logger
from waydroid_aio.engine.core.control_msg import (
    InjectKeycodeMsg,
    InjectScrollEventMsg,
    InjectTextMsg,
    InjectTouchEventMsg,
    PointerId,
)
from waydroid_aio.engine.core.event_bus import Event, EventType
from waydroid_aio.engine.core.pinch import PinchContacts, RecordedPinch


class InputRecording:
    TYPES = {
        "key": InjectKeycodeMsg,
        "touch": InjectTouchEventMsg,
        "scroll": InjectScrollEventMsg,
        "pinch": RecordedPinch,
        "text": InjectTextMsg,
    }

    def __init__(self, window, *, on_state_changed=None):
        self.window = window
        self.events = []
        self.started = None
        self.player = None
        self._on_state_changed = on_state_changed
        window.event_bus.subscribe(EventType.COPY_RECORDING, self._copy, subscriber=self)
        window.event_bus.subscribe(EventType.PLAY_RECORDING, self._play_binding, subscriber=self)

    @property
    def is_recording(self) -> bool:
        return self.started is not None

    @property
    def is_playing(self) -> bool:
        return self.player is not None and not self.player.done()

    def _notify_state(self) -> None:
        if callable(self._on_state_changed):
            try:
                self._on_state_changed()
            except Exception:
                pass

    def snapshot(self):
        names = {cls: name for name, cls in self.TYPES.items()}
        return {
            "version": 1,
            "events": [(t, names[type(msg)], asdict(msg)) for t, msg in self.events],
        }

    def _copy(self, event):
        if self.events:
            event.data(self.snapshot())
        else:
            self.window.show_notification(_("Record or import input first"))

    def _play_binding(self, event):
        self.window.run_device_action(lambda: self.play(self.decode_document(event.data)))

    def toggle(self):
        if self.started is not None:
            event_count = len(self.events)
            self.stop()
            self.window.show_notification(
                _("Macro recording stopped ({n} events)").format(n=event_count)
            )
            return
        if self.player is not None:
            self.window.show_notification(_("Stop macro playback before recording."))
            return
        server = getattr(self.window, "server", None)
        if server is None or not server.connected_event.is_set():
            self.window.show_notification(
                _("Connect to the Android Instance before recording a macro.")
            )
            return
        self.events = []
        self.started = time.monotonic()
        self.window.event_bus.subscribe(EventType.CONTROL_MSG, self._capture, subscriber=self)
        self.window.show_notification(_("Macro recording started"))
        self._notify_state()

    def _capture(self, event):
        if type(event.data) in self.TYPES.values():
            self.events.append((time.monotonic() - self.started, event.data))

    def stop(self):
        self.window.event_bus.unsubscribe(EventType.CONTROL_MSG, self._capture)
        self.started = None
        if self.player:
            self.player.cancel()
        self._notify_state()

    def export(self):
        self.stop()
        if not self.events:
            self.window.show_notification(_("No recorded macro events"))
            return
        # Capture the selected recording before the asynchronous file chooser
        # opens. Starting another recording cannot change what gets exported.
        snapshot = self.snapshot()

        async def save(path):
            data = json.dumps(snapshot, ensure_ascii=False).encode()
            await asyncio.to_thread(
                Gio.File.new_for_path(str(path)).replace_contents,
                data,
                None,
                False,
                Gio.FileCreateFlags.NONE,
                None,
            )
            self.window.show_notification(_("Macro exported"))

        self.window.tools.pick_file(
            _("Export Macro"),
            "*.json",
            save,
            "macro.json",
            require_device=False,
        )

    @classmethod
    def decode(cls, content):
        return cls.decode_document(json.loads(content))

    @classmethod
    def decode_document(cls, document):
        if (
            not isinstance(document, dict)
            or document.get("version") != 1
            or not isinstance(document.get("events"), list)
        ):
            raise ValueError(_("Unknown recording format"))
        events = []
        for entry in document["events"]:
            if not isinstance(entry, (list, tuple)) or len(entry) != 3:
                raise ValueError(_("Invalid recording entry"))
            timestamp, name, fields = entry
            if not isinstance(timestamp, (int, float)) or not math.isfinite(timestamp):
                raise ValueError(_("Invalid recording timestamp"))
            if timestamp < (events[-1][0] if events else 0):
                raise ValueError(_("Invalid recording timestamp"))
            if name not in cls.TYPES or not isinstance(fields, dict):
                raise ValueError(_("Unknown recording event type"))
            message = cls.TYPES[name](**fields)
            if not isinstance(message, RecordedPinch):
                message.pack()
            events.append((float(timestamp), message))
        return events

    def load(self):
        async def read(path):
            events = await asyncio.to_thread(lambda: self.decode(path.read_text(encoding="utf-8")))
            self.stop()
            self.events = events
            self.window.show_notification(_("Macro loaded"))

        self.window.tools.pick_file(_("Import Macro"), "*.json", read, require_device=False)

    async def play(
        self,
        events=None,
        *,
        repeat_count: int = 1,
        infinite: bool = False,
        interval_ms: int = 0,
        speed: float = 1.0,
        max_duration_sec: float = 0.0,
    ):
        if self.player:
            self.player.cancel()
            return
        self.stop()
        events = self.events if events is None else events
        if not events:
            self.window.show_notification(_("No recorded input"))
            return
        safe_speed = max(0.25, min(4.0, float(speed)))
        safe_repeats = max(1, int(repeat_count))
        safe_interval = max(0, int(interval_ms)) / 1000.0
        safe_max_dur = max(0.0, float(max_duration_sec))
        deadline = (time.monotonic() + safe_max_dur) if safe_max_dur > 0.0 else None
        self.player = asyncio.current_task()
        self._notify_state()
        held = {}
        owners = set()
        try:
            iteration = 0
            while infinite or iteration < safe_repeats:
                if deadline is not None and time.monotonic() >= deadline:
                    break
                if iteration > 0 and safe_interval > 0:
                    sleep_for = safe_interval
                    if deadline is not None:
                        sleep_for = min(sleep_for, max(0.0, deadline - time.monotonic()))
                    if sleep_for > 0:
                        await asyncio.sleep(sleep_for)
                    if deadline is not None and time.monotonic() >= deadline:
                        break
                if not self.window.server.connected_event.is_set():
                    break
                async for msg in self._playback_messages(
                    events, speed=safe_speed, deadline=deadline
                ):
                    if deadline is not None and time.monotonic() >= deadline:
                        break
                    # Recorded IDs belong to the source workspace. Reserve fresh
                    # IDs so replay can overlap a live stick or a two-finger zoom.
                    if (
                        isinstance(msg, InjectTouchEventMsg)
                        and msg.pointer_id != PointerId.MOUSE
                        and msg.action in (0, 1, 2, 3)
                    ):
                        owner = (self, msg.pointer_id)
                        pool = self.window.pointer_id_manager
                        pointer = (
                            pool.allocate(owner)
                            if msg.action == 0
                            else pool.get_allocated_id(owner)
                        )
                        if pointer is None:
                            continue
                        owners.add(owner)
                        msg = replace(msg, pointer_id=pointer)
                        if msg.action in (1, 3):
                            pool.release(owner)
                            owners.discard(owner)
                    # Balance held buttons and multitouch contacts on cancellation,
                    # disconnect or a recording that ended mid-gesture.
                    if isinstance(msg, (InjectKeycodeMsg, InjectTouchEventMsg)):
                        touch = isinstance(msg, InjectTouchEventMsg)
                        key = ("touch", msg.pointer_id) if touch else ("key", msg.keycode)
                        if msg.action == 0:
                            held[key] = (
                                replace(msg, action=1, pressure=0, buttons=0)
                                if touch
                                else replace(msg, action=1)
                            )
                        elif touch and msg.action == 2 and key in held:
                            held[key] = replace(msg, action=1, pressure=0, buttons=0)
                        elif msg.action in (1, 3):
                            held.pop(key, None)
                    self._send(msg)
                iteration += 1
        finally:
            for release in reversed(held.values()):
                self._send(release)
            for owner in owners:
                self.window.pointer_id_manager.release(owner)
            self.player = None
            self._notify_state()

    async def _playback_messages(
        self, events, *, speed: float = 1.0, deadline: float | None = None
    ):
        # Older recording files stored the cursor and relative scale together.
        # Expand that format at playback so it uses the current window bounds
        # and the same stock touch messages as a live gesture.
        contacts = None
        started = time.monotonic()
        for timestamp, msg in events:
            target_t = timestamp / speed
            wait = max(0.0, started + target_t - time.monotonic())
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    break
                if wait > remaining:
                    await asyncio.sleep(remaining)
                    break
            if wait > 0:
                await asyncio.sleep(wait)
            if not self.window.server.connected_event.is_set():
                break
            if isinstance(msg, RecordedPinch):
                if msg.action == 0:
                    if contacts is not None:
                        for release in contacts.up():
                            yield release
                    try:
                        contacts = await PinchContacts.at(
                            msg.position,
                            self.window.screen_geometry.get_resolution(),
                            self.window.scrcpy_lifecycle.adb_helper.read_input_windows,
                        )
                    except (OSError, RuntimeError, TimeoutError) as error:
                        logger.warning("Cannot locate recorded pinch target: %s", error)
                        contacts = None
                    if not self.window.server.connected_event.is_set():
                        break
                    if contacts is not None:
                        for touch in contacts.down():
                            yield touch
                elif contacts is not None:
                    if msg.action == 2:
                        for touch in contacts.move(msg.scale):
                            yield touch
                    else:
                        for touch in contacts.up():
                            yield touch
                        contacts = None
            elif isinstance(msg, (InjectScrollEventMsg, InjectTouchEventMsg)):
                yield replace(msg, device_resolution=self.window.screen_geometry.get_resolution())
            else:
                yield msg

    def _send(self, msg):
        self.window.event_bus.emit(Event(EventType.CONTROL_MSG, self, msg))


InputRecorder = InputRecording

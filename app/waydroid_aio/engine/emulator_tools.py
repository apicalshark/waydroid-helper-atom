"""Device actions for the embedded emulator window's Tools menu."""

from __future__ import annotations

import asyncio
import secrets
import tempfile
import time
from collections.abc import Callable
from datetime import datetime
from gettext import gettext as _
from pathlib import Path
from typing import Any

from gi.repository import Adw, Gio, GLib, Gtk

from waydroid_aio.core.adb_client import AdbClient
from waydroid_aio.core.host import adb_environment, aio_cache_dir, aio_shared_dir
from waydroid_aio.core.log import logger
from waydroid_aio.core.screen_recorder import (
    HostScreenRecorder,
    RecordingConfig,
    is_ffmpeg_available,
)
from waydroid_aio.core.xapk_service import SUPPORTED_EXTENSIONS, install_app_package
from waydroid_aio.engine.emulator_display import device_command, read_mode
from waydroid_aio.engine.emulator_location import VirtualLocation
from waydroid_aio.engine.emulator_preferences import EmulatorPreferences

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _write_file_stream(src: Path, dest: Path) -> None:
    """Stream-copy src into dest via GIO so portal grants work."""
    out = Gio.File.new_for_path(str(dest)).replace(None, False, Gio.FileCreateFlags.NONE, None)
    try:
        with src.open("rb") as fh:
            while chunk := fh.read(1024 * 1024):
                ok, _written = out.write_all(chunk, None)
                if not ok:
                    raise OSError(f"Short write while saving {dest}")
        out.close(None)
    except BaseException:
        cancel = Gio.Cancellable()
        cancel.cancel()
        try:
            out.close(cancel)
        except GLib.Error:
            pass
        raise


def _extract_png_payload(raw: bytes) -> bytes:
    """Scan for the PNG magic header to tolerate leading Android stderr/banner bytes."""
    offset = raw.find(PNG_MAGIC)
    if offset < 0:
        raise RuntimeError(_("Android returned an invalid screenshot."))
    return raw[offset:]


class EmulatorTools:
    """Device utilities bound to `AdbClient` and `waydroid_aio.core.xapk_service`."""

    def __init__(
        self,
        window,
        *,
        instance_id: str | None = None,
        slot: int | None = None,
    ):
        self.window = window
        session = getattr(window, "session", None)
        resolved_instance_id = (
            instance_id if instance_id is not None else getattr(session, "instance_id", None)
        )
        resolved_slot = slot if slot is not None else getattr(session, "slot", None)
        store = getattr(window, "store", None)
        cfg = getattr(window, "instance_config", None)
        aio_home = getattr(store, "aio_home", None)
        inst_dir = (
            cfg.instance_dir(aio_home) if (cfg is not None and aio_home is not None) else None
        )
        self.location = VirtualLocation(
            window.preferences,
            instance_id=resolved_instance_id,
            slot=resolved_slot,
            instance_dir=inst_dir,
            aio_home=aio_home,
        )
        self.location_window: Any = None
        self.record_task: asyncio.Task[Any] | None = None
        self.record_pid: str | None = None
        self.record_ready = asyncio.Event()
        self._legacy_record_start: float | None = None
        self._host_recorder: HostScreenRecorder | None = None
        self._host_record_stop: asyncio.Event | None = None
        self.on_recording_changed: Callable[..., Any] | None = None

    def capture_dir(self) -> Path:
        cfg = getattr(self.window, "instance_config", None)
        custom = getattr(cfg, "capture_dir", "") if cfg is not None else ""
        dest = Path(custom).expanduser() if custom else aio_shared_dir() / "Captures"
        dest.mkdir(parents=True, exist_ok=True)
        return dest

    def read_recording_config(self) -> RecordingConfig:
        prefs = getattr(self.window, "preferences", None)
        if prefs is None:
            return RecordingConfig()
        try:
            return RecordingConfig(
                audio_mode=prefs.get_string("emulator-record-audio-mode"),
                fps=prefs.get_int("emulator-record-fps"),
                bitrate_kbps=prefs.get_int("emulator-record-bitrate"),
                mic_device=prefs.get_string("emulator-record-mic-device"),
            ).normalized()
        except Exception:
            return RecordingConfig()

    def save_recording_config(self, config: RecordingConfig) -> None:
        prefs = getattr(self.window, "preferences", None)
        if prefs is None:
            return
        cfg = config.normalized()
        try:
            prefs.set_string("emulator-record-audio-mode", cfg.audio_mode)
            prefs.set_int("emulator-record-fps", cfg.fps)
            prefs.set_int("emulator-record-bitrate", cfg.bitrate_kbps)
            prefs.set_string("emulator-record-mic-device", cfg.mic_device)
        except Exception as exc:
            logger.debug("Could not persist recording settings: %s", exc)

    @property
    def is_recording(self) -> bool:
        if self._host_recorder is not None and self._host_recorder.is_recording:
            return True
        return self.record_task is not None and not self.record_task.done()

    @property
    def is_recording_paused(self) -> bool:
        return self._host_recorder is not None and self._host_recorder.is_paused

    @property
    def recording_elapsed_seconds(self) -> float:
        if self._host_recorder is not None and self._host_recorder.is_recording:
            return self._host_recorder.elapsed_seconds
        if self._legacy_record_start is not None and self.is_recording:
            return max(0.0, time.monotonic() - self._legacy_record_start)
        return 0.0

    def toggle_pause_recording(self) -> bool | None:
        """Toggle pause/resume on an active host recording. Returns new paused state or None."""
        if self._host_recorder is None or not self._host_recorder.is_recording:
            return None
        if self._host_recorder.is_paused:
            self._host_recorder.resume()
            self._emit_recording_changed(True)
            return False
        self._host_recorder.pause()
        self._emit_recording_changed(True)
        return True

    def _emit_recording_changed(self, active: bool) -> None:
        if callable(self.on_recording_changed):
            try:
                self.on_recording_changed(active)
            except Exception:
                pass

    @property
    def serial(self) -> str:
        return self.window.scrcpy_lifecycle.adb_helper.serial

    @property
    def adb_client(self) -> AdbClient:
        return AdbClient(serial=self.serial)

    def pick_file(self, title, pattern, callback, suggested=None, *, require_device: bool = True):
        dialog = Gtk.FileDialog(title=title, modal=True)
        filt = Gtk.FileFilter()
        patterns = pattern if isinstance(pattern, (tuple, list)) else (pattern,)
        filt.set_name(", ".join(patterns))
        for pat in patterns:
            filt.add_pattern(pat)
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(filt)
        dialog.set_filters(filters)
        dialog.set_default_filter(filt)

        def on_done(src, result, *, is_save: bool):
            try:
                gfile = src.save_finish(result) if is_save else src.open_finish(result)
            except GLib.Error as err:
                if err.matches(Gtk.DialogError.quark(), Gtk.DialogError.DISMISSED):
                    return
                logger.warning("File dialog error: %s", err)
                return
            if gfile is not None and (path := gfile.get_path()):
                runner = (
                    self.window.run_device_action
                    if require_device
                    else getattr(self.window, "run_local_action", self.window.run_device_action)
                )
                runner(lambda: callback(Path(path)))

        if suggested:
            shared = aio_shared_dir()
            shared.mkdir(parents=True, exist_ok=True)
            dialog.set_initial_folder(Gio.File.new_for_path(str(shared)))
            dialog.set_initial_name(suggested)
            dialog.save(self.window, None, lambda s, r: on_done(s, r, is_save=True))
        else:
            dialog.open(self.window, None, lambda s, r: on_done(s, r, is_save=False))

    def screenshot(self, *, ask_location: bool = False):
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        filename = f"Waydroid-{stamp}.png"
        if ask_location:
            self.pick_file(_("Screenshot"), "*.png", self._screenshot, filename)
            return
        dest = self.capture_dir() / filename
        self.window.run_device_action(lambda: self._screenshot(dest))

    def _open_folder(self, folder: Path) -> None:
        try:
            gfile = Gio.File.new_for_path(str(folder))
            launcher = Gtk.FileLauncher.new(gfile)
            launcher.launch(self.window, None, None, None)
        except Exception as exc:
            logger.debug("Could not open folder %s: %s", folder, exc)

    def _copy_png_to_clipboard(self, data: bytes) -> bool:
        try:
            from gi.repository import Gdk

            display = self.window.get_display() or Gdk.Display.get_default()
            if display is None:
                return False
            texture = Gdk.Texture.new_from_bytes(GLib.Bytes.new(data))
            display.get_clipboard().set_texture(texture)
            return True
        except Exception as exc:
            logger.debug("Could not copy screenshot to clipboard: %s", exc)
            return False

    async def _screenshot(self, path: Path):
        raw = await self.adb_client.device_command("exec-out", "screencap", "-p")
        data = _extract_png_payload(raw)
        path.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(
            Gio.File.new_for_path(str(path)).replace_contents,
            data,
            None,
            False,
            Gio.FileCreateFlags.NONE,
            None,
        )
        copied = self._copy_png_to_clipboard(data)
        msg = (
            _("Screenshot copied & saved to {name}").format(name=path.name)
            if copied
            else _("Screenshot saved to {name}").format(name=path.name)
        )
        self.window.show_notification(
            msg,
            duration_ms=4000,
            action_label=_("Open Folder"),
            on_action=lambda: self._open_folder(path.parent),
        )

    def install_apk(self):
        patterns = [f"*{ext}" for ext in SUPPORTED_EXTENSIONS]
        self.pick_file(_("Install App Package"), patterns, self._install)

    async def _install(self, path: Path):
        coordinator = getattr(self.window, "transfer_coordinator", None)
        if coordinator is not None:
            coordinator.enqueue_install(path)
            return
        await install_app_package(self.serial, path)
        self.window.show_notification(_("Package installed"))

    def toggle_record(self, *, ask_location: bool = False):
        if self.record_task:
            self.window.run_device_action(self.stop_recording)
        else:
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            filename = f"Waydroid-{stamp}.mp4"
            if ask_location:
                self.pick_file(
                    _("Screen recording"),
                    "*.mp4",
                    self._record,
                    filename,
                )
            else:
                dest = self.capture_dir() / filename
                self.window.run_device_action(lambda: self._record(dest))

    async def _record(self, path: Path):
        if self.record_task:
            return
        self.record_task = asyncio.current_task()
        self.record_ready.clear()
        if is_ffmpeg_available():
            await self._record_host(path)
            return
        await self._record_legacy_android(path)

    async def _record_host(self, path: Path) -> None:
        stop_event = asyncio.Event()
        early_error: list[str | None] = [None]

        def _on_recorder_ended(reason: str | None) -> None:
            early_error[0] = reason
            stop_event.set()

        recorder = HostScreenRecorder(self.serial, on_ended=_on_recorder_ended)
        self._host_recorder = recorder
        self._host_record_stop = stop_event
        cfg = self.read_recording_config()
        try:
            start_res = await recorder.start(path, cfg)
            if not getattr(start_res, "started", True):
                return
            self.record_ready.set()
            self._emit_recording_changed(True)
            audio_warning = getattr(start_res, "audio_warning", "")
            if audio_warning:
                self.window.show_notification(audio_warning, duration_ms=5000)
            else:
                self.window.show_notification(_("Recording started"))
            await stop_event.wait()
            saved_path = await recorder.stop()
            if saved_path is not None and saved_path.is_file() and saved_path.stat().st_size > 0:
                self.window.show_notification(
                    _("Recording saved to {name}").format(name=saved_path.name),
                    duration_ms=4000,
                    action_label=_("Open Folder"),
                    on_action=lambda: self._open_folder(saved_path.parent),
                )
            elif early_error[0]:
                self.window.show_notification(
                    _("Recording stopped unexpectedly: {err}").format(err=early_error[0]),
                    duration_ms=5000,
                )
            else:
                self.window.show_notification(_("Recording finished"))
        finally:
            if recorder.is_recording:
                try:
                    await recorder.stop()
                except Exception:
                    pass
            self._host_recorder = None
            self._host_record_stop = None
            self.record_task = None
            self.record_ready.set()
            self._emit_recording_changed(False)

    async def _record_legacy_android(self, path: Path):
        remote = f"/data/local/tmp/aio-{secrets.token_hex(10)}.mp4"
        proc = None
        serial = self.serial
        adb = AdbClient(serial=serial)
        recorded = False
        empty_recording = False
        saved = False
        try:
            proc = await asyncio.create_subprocess_exec(
                "adb",
                "-s",
                serial,
                "shell",
                f"echo $$; exec screenrecord {remote}",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=adb_environment(),
            )
            assert proc.stdout is not None
            line = await asyncio.wait_for(proc.stdout.readline(), 8)
            if not line.strip().isdigit():
                raise RuntimeError(_("Could not start screen recording."))
            self.record_pid = line.strip().decode()
            self._legacy_record_start = time.monotonic()
            self.record_ready.set()
            self._emit_recording_changed(True)
            self.window.show_notification(
                _(
                    "Recording started (legacy 3-min mode; install ffmpeg for unlimited audio recording)"
                )
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), 195)
            if proc.returncode not in (0, 130):
                raise RuntimeError(
                    (stderr or stdout).decode(errors="replace").strip() or _("Recording failed.")
                )
            recorded = True
            cache_root = aio_cache_dir()
            with tempfile.TemporaryDirectory(prefix="aio-record-", dir=cache_root) as directory:
                movie = Path(directory) / "recording.mp4"
                await adb.device_command("pull", remote, str(movie), timeout=180)
                if not movie.stat().st_size:
                    empty_recording = True
                    raise RuntimeError(_("Android returned an empty recording."))
                await asyncio.to_thread(_write_file_stream, movie, path)
                saved = True
            self.window.show_notification(
                _("Recording saved to {name}").format(name=path.name),
                duration_ms=4000,
                action_label=_("Open Folder"),
                on_action=lambda: self._open_folder(path.parent),
            )
        finally:
            self._legacy_record_start = None
            if proc and proc.returncode is None:
                proc.kill()
                await proc.wait()
            try:
                if saved or empty_recording or not recorded:
                    try:
                        await adb.device_command("shell", "rm", "-f", remote)
                    except Exception:
                        logger.warning("Failed to clean up temporary Android recording %s", remote)
                else:
                    logger.warning("Preserving Android recording %s after save failure", remote)
            finally:
                self.record_task = self.record_pid = None
                self.record_ready.set()
                self._emit_recording_changed(False)

    async def stop_recording(self):
        task = self.record_task
        if task is None:
            return
        await self.record_ready.wait()
        if self._host_record_stop is not None and self.record_task is task:
            self._host_record_stop.set()
        elif self.record_pid and self.record_task is task:
            pid, self.record_pid = self.record_pid, None
            await self.adb_client.device_command("shell", "kill", "-2", pid)
        await asyncio.shield(task)

    async def finish(self):
        for cleanup in (self.stop_recording, self.location.detach):
            try:
                await cleanup()
            except Exception:
                logger.exception("Android tool cleanup failed: %s", cleanup.__name__)

    async def rotate(self):
        current = (
            (await self.adb_client.device_command("shell", "wm", "user-rotation")).decode().split()
        )
        orientation = int(current[-1]) if current and current[-1].isdigit() else 0
        await self.adb_client.device_command(
            "shell",
            "wm",
            "user-rotation",
            "lock",
            str((orientation + 1) % 4),
        )
        self.window._queue_resolution_refresh()

    def shared_folders(self, side):
        handler = getattr(self.window, "open_shared_folders", None)
        if callable(handler):
            handler(side)
        else:
            self.window.show_notification(_("Shared folders panel is unavailable."))

    async def virtual_location(self):
        try:
            if not await self.window.require_extension("mockgps"):
                return
            opener = getattr(self.window, "open_virtual_location", None)
            if callable(opener):
                opener(self.location)
            else:
                self.window.show_notification(_("Virtual location dialog is unavailable."))
        except Exception as error:
            logger.warning("Could not open virtual location: %s", error)
            self.window.show_notification(str(error))

    async def diagnostics(self):
        mode, release = await asyncio.gather(
            read_mode(self.serial),
            device_command(self.serial, "shell", "getprop", "ro.build.version.release"),
        )
        info = (
            f"Android {release.decode().strip()}\n{mode.width} × {mode.height} · {mode.dpi} DPI"
            f"\nADB {self.serial}\nWayland {self.window.session.socket}"
        )
        dialog = EmulatorPreferences(self.window, _("Device diagnostics"), height=240)
        details = Adw.PreferencesGroup()
        details.add(Gtk.Label(label=info, selectable=True, wrap=True, xalign=0))
        dialog.page.add(details)
        dialog.present()

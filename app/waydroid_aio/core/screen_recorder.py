"""Headless host-side screen recording controller (zero GTK/GLib).

Captures H.264 video from the Android Instance via ADB and muxes it on the host
with ``ffmpeg`` (with optional PipeWire / PulseAudio game + microphone audio
mixing, pause/resume support, live elapsed timer, and no 3-minute recording cap).
"""

from __future__ import annotations

import asyncio
import os
import shutil
import signal
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .host import adb_environment
from .log import logger

AUDIO_MODES = ("none", "game", "mic", "both")
DEFAULT_FPS = 30
DEFAULT_BITRATE_KBPS = 8000
_MAX_CONSECUTIVE_ADB_FAILURES = 5
_KILL_WAIT_TIMEOUT_S = 2.0


@dataclass(frozen=True)
class RecordingConfig:
    """Host screen recording configuration."""

    audio_mode: str = "game"
    fps: int = DEFAULT_FPS
    bitrate_kbps: int = DEFAULT_BITRATE_KBPS
    mic_device: str = ""

    def normalized(self) -> RecordingConfig:
        mode = self.audio_mode if self.audio_mode in AUDIO_MODES else "game"
        fps = max(15, min(60, int(self.fps)))
        bitrate = max(1000, min(50000, int(self.bitrate_kbps)))
        return RecordingConfig(
            audio_mode=mode,
            fps=fps,
            bitrate_kbps=bitrate,
            mic_device=(self.mic_device or "").strip(),
        )


@dataclass(frozen=True)
class RecordingStartResult:
    """Structured outcome returned by `HostScreenRecorder.start()`."""

    started: bool
    output_path: Path | None = None
    audio_warning: str | None = None
    cancelled: bool = False


def is_ffmpeg_available() -> bool:
    """Return True when host ``ffmpeg`` binary is available in PATH."""
    return shutil.which("ffmpeg") is not None


async def detect_pulse_sources() -> tuple[str | None, str | None]:
    """Detect default PipeWire/PulseAudio monitor (game) and microphone sources.

    Returns ``(monitor_source, mic_source)``.
    """
    pactl = shutil.which("pactl")
    if not pactl:
        return None, None
    try:
        proc = await asyncio.create_subprocess_exec(
            pactl,
            "info",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=3.0)
        text = stdout.decode(errors="replace")
        default_sink: str | None = None
        default_source: str | None = None
        for line in text.splitlines():
            if line.startswith("Default Sink:"):
                val = line.split(":", 1)[1].strip()
                if val:
                    default_sink = val
            elif line.startswith("Default Source:"):
                val = line.split(":", 1)[1].strip()
                if val and not val.endswith(".monitor"):
                    default_source = val
        monitor = f"{default_sink}.monitor" if default_sink else None
        return monitor, default_source
    except Exception as exc:
        logger.debug("Could not query PipeWire/PulseAudio sources: %s", exc)
        return None, None


def build_ffmpeg_command(
    output_path: Path,
    config: RecordingConfig,
    *,
    monitor_source: str | None = None,
    mic_source: str | None = None,
    ffmpeg_bin: str = "ffmpeg",
) -> list[str]:
    """Build the host ``ffmpeg`` argv for muxing raw H.264 stdin + optional audio."""
    cfg = config.normalized()
    cmd: list[str] = [
        ffmpeg_bin,
        "-y",
        "-hide_banner",
        "-loglevel",
        "warning",
        "-f",
        "h264",
        "-framerate",
        str(cfg.fps),
        "-i",
        "pipe:0",
    ]

    audio_inputs: list[str] = []
    if cfg.audio_mode in ("game", "both") and monitor_source:
        audio_inputs.append(monitor_source)
    if cfg.audio_mode in ("mic", "both"):
        chosen_mic = cfg.mic_device or mic_source
        if chosen_mic:
            audio_inputs.append(chosen_mic)

    for src in audio_inputs:
        cmd.extend(["-f", "pulse", "-i", src])

    if len(audio_inputs) == 2:
        cmd.extend(
            [
                "-filter_complex",
                "[1:a][2:a]amix=inputs=2:duration=longest:dropout_transition=2[aout]",
                "-map",
                "0:v:0",
                "-map",
                "[aout]",
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
            ]
        )
    elif len(audio_inputs) == 1:
        cmd.extend(
            [
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
            ]
        )
    else:
        cmd.extend(["-map", "0:v:0", "-c:v", "copy", "-an"])

    cmd.extend(["-movflags", "+faststart", str(output_path)])
    return cmd


class HostScreenRecorder:
    """Host-side screen recorder with pause/resume, audio mixing, and unlimited duration."""

    def __init__(
        self,
        serial: str,
        *,
        on_state_changed: Callable[[str], Any] | None = None,
        on_ended: Callable[[str | None], Any] | None = None,
    ) -> None:
        self.serial = serial
        self.on_state_changed = on_state_changed
        self.on_ended = on_ended
        self._state: str = "idle"  # idle | starting | recording | paused | stopping
        self._output_path: Path | None = None
        self._ffmpeg_proc: asyncio.subprocess.Process | None = None
        self._adb_proc: asyncio.subprocess.Process | None = None
        self._pump_task: asyncio.Task[Any] | None = None
        self._stderr_task: asyncio.Task[Any] | None = None
        self._stderr_lines: deque[str] = deque(maxlen=64)
        self._last_error: str | None = None
        self._stop_requested = False
        self._stopping_explicitly = False
        self._start_mono: float = 0.0
        self._accumulated_sec: float = 0.0
        self._pause_event = asyncio.Event()
        self._pause_event.set()

    @property
    def state(self) -> str:
        return self._state

    @property
    def is_recording(self) -> bool:
        return self._state in ("recording", "paused")

    @property
    def is_paused(self) -> bool:
        return self._state == "paused"

    @property
    def output_path(self) -> Path | None:
        return self._output_path

    @property
    def last_error(self) -> str | None:
        if self._last_error:
            return self._last_error
        if self._stderr_lines:
            return self._stderr_lines[-1]
        return None

    @property
    def stderr_tail(self) -> tuple[str, ...]:
        return tuple(self._stderr_lines)

    @property
    def elapsed_seconds(self) -> float:
        if self._state == "recording":
            return self._accumulated_sec + max(0.0, time.monotonic() - self._start_mono)
        if self._state == "paused":
            return self._accumulated_sec
        return 0.0

    def _set_state(self, new_state: str) -> None:
        if self._state == new_state:
            return
        self._state = new_state
        if callable(self.on_state_changed):
            try:
                self.on_state_changed(new_state)
            except Exception:
                pass

    async def _drain_ffmpeg_stderr(self, proc: asyncio.subprocess.Process) -> None:
        """Continuously drain ffmpeg stderr into a bounded ring buffer to prevent pipe deadlock."""
        if proc.stderr is None:
            return
        try:
            while True:
                line = await proc.stderr.readline()
                if not line:
                    break
                text = line.decode(errors="replace").strip()
                if text:
                    self._stderr_lines.append(text)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    @staticmethod
    async def _kill_and_wait(proc: asyncio.subprocess.Process) -> None:
        try:
            proc.kill()
        except ProcessLookupError:
            return
        except OSError:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=_KILL_WAIT_TIMEOUT_S)
        except asyncio.TimeoutError:
            logger.warning("Timed out waiting for killed subprocess pid=%s", proc.pid)
        except Exception:
            pass

    async def start(
        self, output_path: Path, config: RecordingConfig | None = None
    ) -> RecordingStartResult:
        """Start host-side recording into ``output_path``."""
        if self._state != "idle":
            return RecordingStartResult(started=False)
        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin:
            raise RuntimeError("ffmpeg is not installed on the host.")

        cfg = (config or RecordingConfig()).normalized()
        output_path.parent.mkdir(parents=True, exist_ok=True)

        self._stop_requested = False
        self._stopping_explicitly = False
        self._last_error = None
        self._stderr_lines.clear()
        self._output_path = output_path
        self._accumulated_sec = 0.0
        self._pause_event.set()
        self._set_state("starting")

        proc: asyncio.subprocess.Process | None = None
        try:
            monitor_src, mic_src = (
                await detect_pulse_sources() if cfg.audio_mode != "none" else (None, None)
            )
            if self._stop_requested:
                self._output_path = None
                self._set_state("idle")
                return RecordingStartResult(started=False, cancelled=True)

            want_game = cfg.audio_mode in ("game", "both")
            want_mic = cfg.audio_mode in ("mic", "both")
            chosen_mic = cfg.mic_device or mic_src
            missing_game = want_game and not monitor_src
            missing_mic = want_mic and not chosen_mic
            audio_warning: str | None = None
            if missing_game and missing_mic:
                audio_warning = (
                    "Game and microphone audio sources were unavailable; recording video only."
                )
            elif missing_game:
                audio_warning = "Game audio source was unavailable; recording without game audio."
            elif missing_mic:
                audio_warning = (
                    "Microphone audio source was unavailable; recording without microphone audio."
                )

            cmd = build_ffmpeg_command(
                output_path,
                cfg,
                monitor_source=monitor_src,
                mic_source=mic_src,
                ffmpeg_bin=ffmpeg_bin,
            )

            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            if self._stop_requested:
                await self._kill_and_wait(proc)
                self._output_path = None
                self._set_state("idle")
                return RecordingStartResult(started=False, cancelled=True)

            self._ffmpeg_proc = proc
            self._start_mono = time.monotonic()
            self._set_state("recording")
            self._stderr_task = asyncio.create_task(self._drain_ffmpeg_stderr(self._ffmpeg_proc))
            self._pump_task = asyncio.create_task(self._pump_video_loop(cfg))
            return RecordingStartResult(
                started=True,
                output_path=output_path,
                audio_warning=audio_warning,
            )
        except BaseException:
            if proc is not None and proc.returncode is None:
                await self._kill_and_wait(proc)
            if self._ffmpeg_proc is not None and self._ffmpeg_proc.returncode is None:
                await self._kill_and_wait(self._ffmpeg_proc)
            self._ffmpeg_proc = None
            self._output_path = None
            self._set_state("idle")
            raise

    def _notify_early_exit(self, reason: str | None) -> None:
        if self._stopping_explicitly:
            return
        if callable(self.on_ended):
            try:
                self.on_ended(reason)
            except Exception:
                pass

    async def _pump_video_loop(self, cfg: RecordingConfig) -> None:
        """Continuously pipe raw H.264 from Android ``screenrecord`` into ``ffmpeg``.

        Android ``screenrecord`` caps a single invocation at 180 seconds; looping
        restarts the stream seamlessly so host recording has no 3-minute cap.
        """
        bitrate_bps = str(cfg.bitrate_kbps * 1000)
        adb_bin = shutil.which("adb") or "adb"
        consecutive_failures = 0
        early_reason: str | None = None
        try:
            while not self._stop_requested:
                await self._pause_event.wait()
                if self._stop_requested:
                    break
                try:
                    proc = await asyncio.create_subprocess_exec(
                        adb_bin,
                        "-s",
                        self.serial,
                        "exec-out",
                        "screenrecord",
                        "--output-format=h264",
                        "--bit-rate",
                        bitrate_bps,
                        "-",
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.DEVNULL,
                        env=adb_environment(),
                    )
                except OSError as exc:
                    consecutive_failures += 1
                    early_reason = f"Could not launch adb screenrecord: {exc}"
                    if consecutive_failures >= _MAX_CONSECUTIVE_ADB_FAILURES:
                        self._last_error = early_reason
                        self._stop_requested = True
                        break
                    await asyncio.sleep(min(2.0, 0.25 * (2 ** (consecutive_failures - 1))))
                    continue

                self._adb_proc = proc
                assert proc.stdout is not None
                ffmpeg = self._ffmpeg_proc
                if ffmpeg is None or ffmpeg.stdin is None:
                    break
                got_bytes = False
                while not self._stop_requested:
                    chunk = await proc.stdout.read(65536)
                    if not chunk:
                        break
                    got_bytes = True
                    await self._pause_event.wait()
                    if self._stop_requested:
                        break
                    try:
                        ffmpeg.stdin.write(chunk)
                        await ffmpeg.stdin.drain()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        early_reason = self.last_error or "ffmpeg exited unexpectedly."
                        self._last_error = early_reason
                        self._stop_requested = True
                        break
                if proc.returncode is None:
                    try:
                        proc.terminate()
                        await asyncio.wait_for(proc.wait(), timeout=2.0)
                    except Exception:
                        await self._kill_and_wait(proc)
                else:
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=1.0)
                    except Exception:
                        pass
                rc = proc.returncode
                self._adb_proc = None
                if self._stop_requested:
                    break
                if got_bytes:
                    consecutive_failures = 0
                    # Brief pause before seamlessly restarting the next 180s segment
                    await asyncio.sleep(0.05)
                else:
                    consecutive_failures += 1
                    if consecutive_failures >= _MAX_CONSECUTIVE_ADB_FAILURES:
                        early_reason = (
                            f"ADB screenrecord failed {consecutive_failures} times in a row "
                            f"(last exit code: {rc})."
                        )
                        self._last_error = early_reason
                        self._stop_requested = True
                        break
                    backoff = min(2.0, 0.25 * (2 ** (consecutive_failures - 1)))
                    await asyncio.sleep(backoff)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            early_reason = str(exc)
            self._last_error = early_reason
            logger.warning("Host screen recording stream ended with error: %s", exc)
        finally:
            if self._adb_proc is not None and self._adb_proc.returncode is None:
                await self._kill_and_wait(self._adb_proc)
                self._adb_proc = None
            if not self._stopping_explicitly:
                self._notify_early_exit(early_reason or self.last_error)

    def pause(self) -> None:
        """Pause active recording."""
        if self._state != "recording":
            return
        self._accumulated_sec += max(0.0, time.monotonic() - self._start_mono)
        self._pause_event.clear()
        for proc in (self._ffmpeg_proc, self._adb_proc):
            if proc is not None and proc.returncode is None:
                try:
                    os.kill(proc.pid, signal.SIGSTOP)
                except OSError:
                    pass
        self._set_state("paused")

    def resume(self) -> None:
        """Resume a paused recording."""
        if self._state != "paused":
            return
        for proc in (self._ffmpeg_proc, self._adb_proc):
            if proc is not None and proc.returncode is None:
                try:
                    os.kill(proc.pid, signal.SIGCONT)
                except OSError:
                    pass
        self._start_mono = time.monotonic()
        self._pause_event.set()
        self._set_state("recording")

    async def stop(self) -> Path | None:
        """Stop recording cleanly and finalize the MP4 container."""
        if self._state == "idle":
            return None
        if self._state == "starting":
            self._stopping_explicitly = True
            self._stop_requested = True
            self._pause_event.set()
            ffmpeg = self._ffmpeg_proc
            self._ffmpeg_proc = None
            if ffmpeg is not None and ffmpeg.returncode is None:
                await self._kill_and_wait(ffmpeg)
            self._output_path = None
            self._accumulated_sec = 0.0
            self._set_state("idle")
            return None
        if self._state == "paused":
            self.resume()
        self._stopping_explicitly = True
        self._stop_requested = True
        self._set_state("stopping")
        self._pause_event.set()

        if self._adb_proc is not None and self._adb_proc.returncode is None:
            try:
                self._adb_proc.terminate()
            except OSError:
                pass

        if self._pump_task is not None:
            self._pump_task.cancel()
            try:
                await asyncio.wait_for(self._pump_task, timeout=3.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass
            self._pump_task = None

        out = self._output_path
        ffmpeg = self._ffmpeg_proc
        self._ffmpeg_proc = None
        if ffmpeg is not None:
            try:
                if ffmpeg.stdin is not None and not ffmpeg.stdin.is_closing():
                    ffmpeg.stdin.close()
                if ffmpeg.returncode is None:
                    ffmpeg.send_signal(signal.SIGINT)
                await asyncio.wait_for(ffmpeg.wait(), timeout=10.0)
            except asyncio.TimeoutError:
                await self._kill_and_wait(ffmpeg)
            except Exception as exc:
                logger.debug("Error finalizing ffmpeg recording: %s", exc)

        if self._stderr_task is not None:
            if not self._stderr_task.done():
                self._stderr_task.cancel()
            try:
                await asyncio.wait_for(self._stderr_task, timeout=1.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass
            self._stderr_task = None

        self._output_path = None
        self._accumulated_sec = 0.0
        self._set_state("idle")
        return out

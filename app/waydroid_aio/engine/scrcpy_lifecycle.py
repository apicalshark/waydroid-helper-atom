#!/usr/bin/env python3
"""ADB and scrcpy-server lifecycle orchestration bound to `waydroid_aio.core.adb_client.AdbClient`."""

from __future__ import annotations

import asyncio
import os
import re
import secrets
import shlex
from collections.abc import Awaitable, Callable
from pathlib import Path

from waydroid_aio.core.adb_client import AdbClient
from waydroid_aio.core.log import logger
from waydroid_aio.core.subprocess_manager import SubprocessJob
from waydroid_aio.engine.core.runtime import ScreenGeometry
from waydroid_aio.engine.core.server import Server

SCRCPY_SERVER_PATH_ON_DEVICE = "/data/local/tmp/scrcpy-server.jar"
SCRCPY_VERSION = "3.3.1"
MAX_RETRY_ATTEMPTS = 5
RETRY_DELAY_SECONDS = 3


def _format_job_diagnostics(job: SubprocessJob) -> str:
    """Format exit code, stdout, and stderr from a SubprocessJob for error logs."""
    parts: list[str] = []
    rc = getattr(job, "returncode", None)
    if rc is None and getattr(job, "process", None) is not None:
        rc = job.process.returncode  # type: ignore[union-attr]
    parts.append(f"exit_code={rc}")
    stderr = job.stderr_text().strip() if hasattr(job, "stderr_text") else ""
    stdout = job.stdout_text().strip() if hasattr(job, "stdout_text") else ""
    if stderr:
        parts.append(f"stderr={stderr}")
    if stdout:
        parts.append(f"stdout={stdout}")
    if not stderr and not stdout:
        parts.append("output=<empty>")
    return ", ".join(parts)


def get_scrcpy_server_path() -> str:
    """Resolve the vendored `scrcpy-server` binary path."""
    local = Path(__file__).resolve().parent / "third_party" / "scrcpy-server"
    if local.is_file():
        return str(local)
    pkgdatadir = os.environ.get("PKGDATADIR")
    if pkgdatadir:
        candidate = Path(pkgdatadir) / "waydroid_aio" / "engine" / "third_party" / "scrcpy-server"
        if candidate.is_file():
            return str(candidate)
    return str(local)


class ScrcpyAdbTransport:
    """Thin scrcpy-focused wrapper around `waydroid_aio.core.adb_client.AdbClient`."""

    def __init__(self, adb_client: AdbClient | None = None, *, serial: str | None = None) -> None:
        self.client = adb_client or AdbClient(serial=serial)
        self.tunnel: str | None = None
        self._server_job: SubprocessJob | None = None

    @property
    def serial(self) -> str:
        return self.client.serial

    @serial.setter
    def serial(self, value: str) -> None:
        self.client.serial = value

    async def connect(self) -> bool:
        return await self.client.connect()

    async def wait_for_authorization(
        self,
        *,
        on_unauthorized: Callable[[], None] | None = None,
        check_alive: Callable[[], Awaitable[None]] | None = None,
        timeout: float = 120,
    ) -> None:
        await self.client.wait_for_device(
            timeout=timeout,
            on_unauthorized=on_unauthorized,
            check_alive=check_alive,
        )

    async def read_input_windows(self) -> str:
        out = await self.client.device_command("shell", "dumpsys", "-t", "1", "input", timeout=2)
        return out.decode(errors="replace")

    async def get_screen_resolution(self) -> tuple[int, int] | None:
        logger.info("Getting device screen resolution...")
        try:
            out = await self.client.device_command("shell", "dumpsys", "window", "displays")
            match = re.search(r"cur=(\d+)x(\d+)", out.decode(errors="replace"))
            if match:
                width, height = int(match.group(1)), int(match.group(2))
                logger.info("Device resolution set to: %sx%s", width, height)
                return width, height
            logger.warning("Could not determine device resolution from display dump.")
            return None
        except Exception as exc:
            logger.error("Failed to get screen resolution: %s", exc)
            return None

    async def push_scrcpy_server(self) -> bool:
        server_path = get_scrcpy_server_path()
        try:
            if not os.path.exists(server_path):
                logger.error("scrcpy-server not found at %s", server_path)
                return False
            local_size = os.path.getsize(server_path)
            try:
                probe = await self.client.device_command(
                    "shell",
                    f"stat -c %s {shlex.quote(SCRCPY_SERVER_PATH_ON_DEVICE)} 2>/dev/null || true",
                    timeout=5,
                )
                remote_size_str = probe.decode(errors="replace").strip().splitlines()
                if remote_size_str and remote_size_str[-1].strip().isdigit():
                    if int(remote_size_str[-1].strip()) == local_size:
                        logger.info(
                            "scrcpy-server already present on device (%d bytes); skipping push",
                            local_size,
                        )
                        return True
            except Exception:
                pass
            logger.info("Pushing scrcpy-server to %s", SCRCPY_SERVER_PATH_ON_DEVICE)
            await self.client.device_command("push", server_path, SCRCPY_SERVER_PATH_ON_DEVICE)
            return True
        except Exception as exc:
            logger.error("Failed to push scrcpy-server: %s", exc)
            return False

    async def reverse_tunnel(self, socket_name: str, target: int | str | Path) -> bool:
        try:
            if self.tunnel:
                await self.remove_reverse_tunnel()
            logger.info("Setting up adb reverse tunnel (%s -> %s)", socket_name, target)
            if isinstance(target, int):
                remote_spec = f"tcp:{target}"
            else:
                remote_spec = f"localfilesystem:{target}"
            await self.client.device_command("reverse", f"localabstract:{socket_name}", remote_spec)
            self.tunnel = socket_name
            return True
        except Exception as exc:
            logger.error("Failed to set up adb reverse tunnel: %s", exc)
            return False

    async def remove_reverse_tunnel(self) -> bool:
        if not self.tunnel:
            return True
        logger.info("Removing adb reverse tunnel (%s)", self.tunnel)
        try:
            await self.client.device_command("reverse", "--remove", f"localabstract:{self.tunnel}")
            self.tunnel = None
            return True
        except Exception as exc:
            logger.error("Failed to remove adb reverse tunnel: %s", exc)
            return False

    async def stop_scrcpy_server(self) -> None:
        job = self._server_job
        self._server_job = None
        if job is not None and not job.done():
            job.cancel()
            proc = getattr(job, "process", None)
            if proc is not None and proc.returncode is None:
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except Exception:
                    pass

    async def start_scrcpy_server(
        self,
        scid: str,
        *,
        connected_event: asyncio.Event | None = None,
        connect_timeout: float = 5.0,
    ) -> bool:
        await self.stop_scrcpy_server()
        logger.info("Starting scrcpy-server on device")
        try:
            server_command = shlex.join(
                [
                    "adb",
                    "-s",
                    self.serial,
                    "shell",
                    f"CLASSPATH={SCRCPY_SERVER_PATH_ON_DEVICE}",
                    "app_process",
                    "/",
                    "com.genymobile.scrcpy.Server",
                    SCRCPY_VERSION,
                    f"scid={scid}",
                    "log_level=warn",
                    "video=false",
                    "audio=false",
                    "control=true",
                ]
            )
            job = await self.client.sm.start(server_command, shell=False)
            self._server_job = job
            if connected_event is not None:
                connect_waiter = asyncio.create_task(connected_event.wait())
                exit_waiter = asyncio.create_task(job.wait())
                try:
                    done, _pending = await asyncio.wait(
                        (connect_waiter, exit_waiter),
                        timeout=connect_timeout,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    for task in (connect_waiter, exit_waiter):
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(connect_waiter, exit_waiter, return_exceptions=True)
                if exit_waiter in done or job.done():
                    self._server_job = None
                    logger.error("scrcpy exited at startup (%s)", _format_job_diagnostics(job))
                    return False
                if connect_waiter not in done and not connected_event.is_set():
                    await self.stop_scrcpy_server()
                    logger.warning(
                        "Timed out waiting for scrcpy-server control connection (%s)",
                        _format_job_diagnostics(job),
                    )
                    return False
            else:
                await job.verify_started(timeout=0.25)
                if job.done():
                    self._server_job = None
                    logger.error("scrcpy exited at startup (%s)", _format_job_diagnostics(job))
                    return False
            logger.info("scrcpy-server connected and ready.")
            return True
        except asyncio.CancelledError:
            await self.stop_scrcpy_server()
            raise
        except Exception as exc:
            await self.stop_scrcpy_server()
            logger.error("Failed to start scrcpy-server: %s", exc)
            return False

    def generate_scid(self) -> tuple[str, str]:
        scid_int = secrets.randbelow(0x7FFFFFFF)
        scid = f"{scid_int:08x}"
        socket_name = f"scrcpy_{scid}"
        logger.info("Generated SCID (hex): %s, socket name: %s", scid, socket_name)
        return scid, socket_name


class ScrcpyLifecycle:
    """Owns scrcpy startup and cleanup side effects for one embedded emulator window."""

    def __init__(
        self,
        server: Server,
        adb_client: AdbClient | ScrcpyAdbTransport,
        screen_geometry: ScreenGeometry,
        autostart: bool = False,
    ) -> None:
        self.server = server
        self.adb_helper = (
            adb_client
            if isinstance(adb_client, ScrcpyAdbTransport)
            else ScrcpyAdbTransport(adb_client)
        )
        self.adb_client = self.adb_helper.client
        self.screen_geometry = screen_geometry
        self.setup_task = asyncio.create_task(self.setup()) if autostart else None

    async def setup(self) -> bool:
        """Push scrcpy-server and start it on the device, with retry logic."""
        await self.server.wait_started()

        if not self.server.server:
            return False

        for attempt in range(MAX_RETRY_ATTEMPTS):
            try:
                if not await self.adb_helper.connect():
                    await asyncio.sleep(RETRY_DELAY_SECONDS)
                    continue

                scid, socket_name = self.adb_helper.generate_scid()
                reverse_target: int | Path = (
                    self.server.socket_path
                    if self.server.socket_path is not None
                    else self.server.port
                )
                screen_resolution, pushed, tunneled = await asyncio.gather(
                    self.adb_helper.get_screen_resolution(),
                    self.adb_helper.push_scrcpy_server(),
                    self.adb_helper.reverse_tunnel(socket_name, reverse_target),
                )
                if screen_resolution:
                    self.screen_geometry.set_resolution(*screen_resolution)

                if not pushed or not tunneled:
                    await self.adb_helper.remove_reverse_tunnel()
                    await asyncio.sleep(RETRY_DELAY_SECONDS)
                    continue

                if not await self.adb_helper.start_scrcpy_server(
                    scid, connected_event=self.server.connected_event
                ):
                    await self.adb_helper.remove_reverse_tunnel()
                    await asyncio.sleep(RETRY_DELAY_SECONDS)
                    continue

                return True

            except asyncio.CancelledError:
                await self.adb_helper.stop_scrcpy_server()
                await self.adb_helper.remove_reverse_tunnel()
                raise
            except Exception:
                logger.exception("Failed to set up scrcpy on attempt %s", attempt + 1)
                await self.adb_helper.stop_scrcpy_server()
                await self.adb_helper.remove_reverse_tunnel()
                await asyncio.sleep(RETRY_DELAY_SECONDS)

        return False

    async def close_server(self) -> None:
        await self.server.close()

    async def cleanup(self) -> None:
        if self.setup_task and not self.setup_task.done():
            self.setup_task.cancel()
            await asyncio.gather(self.setup_task, return_exceptions=True)
        await self.adb_helper.stop_scrcpy_server()
        await self.adb_helper.remove_reverse_tunnel()


ScrcpyLifecycleService = ScrcpyLifecycle

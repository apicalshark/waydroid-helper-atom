#!/usr/bin/env python3
"""ADB and scrcpy-server lifecycle orchestration bound to `waydroid_aio.core.adb_client.AdbClient`."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import os
from pathlib import Path
import re
import secrets
import shlex

from waydroid_aio.core.adb_client import AdbClient
from waydroid_aio.core.log import logger
from waydroid_aio.engine.core.runtime import ScreenGeometry
from waydroid_aio.engine.core.server import Server

SCRCPY_SERVER_PATH_ON_DEVICE = "/data/local/tmp/scrcpy-server.jar"
SCRCPY_VERSION = "3.3.1"
MAX_RETRY_ATTEMPTS = 5
RETRY_DELAY_SECONDS = 3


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

    @property
    def serial(self) -> str:
        return self.client.serial

    @serial.setter
    def serial(self, value: str) -> None:
        self.client.serial = value

    async def connect(self) -> bool:
        return await self.client.connect()

    async def wait_for_authorization(
        self, *, on_unauthorized: Callable[[], None] | None = None
    ) -> None:
        await self.client.wait_for_device(timeout=30, on_unauthorized=on_unauthorized)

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
        logger.info("Pushing scrcpy-server to %s", SCRCPY_SERVER_PATH_ON_DEVICE)
        try:
            if not os.path.exists(server_path):
                logger.error("scrcpy-server not found at %s", server_path)
                return False
            await self.client.device_command("push", server_path, SCRCPY_SERVER_PATH_ON_DEVICE)
            return True
        except Exception as exc:
            logger.error("Failed to push scrcpy-server: %s", exc)
            return False

    async def reverse_tunnel(self, socket_name: str, port: int) -> bool:
        logger.info("Setting up adb reverse tunnel")
        try:
            if self.tunnel:
                await self.remove_reverse_tunnel()
            await self.client.device_command(
                "reverse", f"localabstract:{socket_name}", f"tcp:{port}"
            )
            self.tunnel = socket_name
            return True
        except Exception as exc:
            logger.error("Failed to set up adb reverse tunnel: %s", exc)
            return False

    async def remove_reverse_tunnel(self) -> bool:
        logger.info("Removing adb reverse tunnel")
        try:
            if self.tunnel:
                await self.client.device_command(
                    "reverse", "--remove", f"localabstract:{self.tunnel}"
                )
                self.tunnel = None
            return True
        except Exception as exc:
            logger.error("Failed to remove adb reverse tunnel: %s", exc)
            return False

    async def start_scrcpy_server(self, scid: str) -> bool:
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
                    "log_level=debug",
                    "video=false",
                    "audio=false",
                    "control=true",
                ]
            )
            job = await self.client.sm.start(server_command, shell=False)
            await job.verify_started(timeout=0.25)
            if job.done():
                logger.error("scrcpy exited at startup: %s", job.stderr_text())
                return False
            logger.info("scrcpy-server start command sent.")
            return True
        except Exception as exc:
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

                screen_resolution = await self.adb_helper.get_screen_resolution()
                if screen_resolution:
                    self.screen_geometry.set_resolution(*screen_resolution)

                if not await self.adb_helper.push_scrcpy_server():
                    await asyncio.sleep(RETRY_DELAY_SECONDS)
                    continue

                scid, socket_name = self.adb_helper.generate_scid()
                if not await self.adb_helper.reverse_tunnel(socket_name, self.server.port):
                    await asyncio.sleep(RETRY_DELAY_SECONDS)
                    continue

                if not await self.adb_helper.start_scrcpy_server(scid):
                    await asyncio.sleep(RETRY_DELAY_SECONDS)
                    continue

                return True

            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Failed to set up scrcpy on attempt %s", attempt + 1)
                await asyncio.sleep(RETRY_DELAY_SECONDS)

        return False

    async def close_server(self) -> None:
        await self.server.close()

    async def cleanup(self) -> None:
        if self.setup_task and not self.setup_task.done():
            self.setup_task.cancel()
            await asyncio.gather(self.setup_task, return_exceptions=True)
        await self.adb_helper.remove_reverse_tunnel()


ScrcpyLifecycleService = ScrcpyLifecycle

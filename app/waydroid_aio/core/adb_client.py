"""Headless ADB transport client with offline-transport recovery (zero GTK)."""

from __future__ import annotations

import asyncio
import shlex
from collections.abc import Awaitable, Callable

from .host import adb_environment, system_command
from .log import logger
from .subprocess_manager import SubprocessError, SubprocessManager


class AdbClient:
    """Manages ADB TCP transport for a single Android Instance serial."""

    def __init__(self, serial: str | None = None):
        self.sm = SubprocessManager()
        self.serial: str = serial or "192.168.240.112:5555"

    async def connect(self) -> bool:
        """Connect to `self.serial`, reconnecting if the transport is stuck offline."""
        logger.info("Connecting to ADB device: %s", self.serial)
        try:
            result = await self.sm.submit(
                shlex.join(["adb", "connect", self.serial]),
                shell=False,
            ).get()
            output = result["stdout"]
            success_messages = ("connected to ", "already connected to ")
            if output.lower().startswith(success_messages):
                devices = await self.sm.submit("adb devices", shell=False).get()
                if any(
                    row.split() == [self.serial, "offline"]
                    for row in devices["stdout"].splitlines()
                ):
                    logger.info("Reconnecting offline ADB transport %s", self.serial)
                    await self.sm.submit(
                        shlex.join(["adb", "disconnect", self.serial]),
                        shell=False,
                    ).get()
                    await asyncio.sleep(0.3)
                    result = await self.sm.submit(
                        shlex.join(["adb", "connect", self.serial]),
                        shell=False,
                    ).get()
                    output = result["stdout"]
            if output.lower().startswith(success_messages):
                logger.info("Successfully connected to %s", self.serial)
                return True
            logger.warning("ADB connect output: %s", output)
            return False
        except Exception as exc:
            logger.error("Failed to connect to ADB device %s: %s", self.serial, exc)
            return False

    async def disconnect(self) -> bool:
        """Disconnect `self.serial` from the host ADB server."""
        try:
            await self.sm.submit(
                shlex.join(["adb", "disconnect", self.serial]),
                shell=False,
            ).get()
            return True
        except Exception as exc:
            logger.warning("ADB disconnect failed for %s: %s", self.serial, exc)
            return False

    async def wait_for_device(
        self,
        timeout: float = 30,
        *,
        on_unauthorized: Callable[[], None] | None = None,
        check_alive: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """Wait for `self.serial` to become `device`, recovering offline transports safely."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        previous: str | None = None
        offline_count = 0
        server_reset_done = False

        while True:
            try:
                result = await self.sm.submit("adb devices", shell=False).get()
            except SubprocessError as error:
                if loop.time() >= deadline:
                    raise
                if previous != "server-unavailable":
                    logger.warning("Waiting for ADB server for %s: %s", self.serial, error)
                    previous = "server-unavailable"
                await asyncio.sleep(1)
                continue

            rows = [
                fields[:2]
                for line in result["stdout"].splitlines()
                if len(fields := line.split()) >= 2 and fields[0] != "List"
            ]
            state = next((st for dev, st in rows if dev == self.serial), "missing")
            other_online = any(dev != self.serial and st == "device" for dev, st in rows)

            if state != previous:
                logger.info("ADB transport %s: %s", self.serial, state)
                previous = state

            if state == "device":
                return

            if state == "offline":
                offline_count += 1
            else:
                offline_count = 0

            if state == "unauthorized":
                if on_unauthorized is not None:
                    on_unauthorized()
                    on_unauthorized = None
                if loop.time() >= deadline:
                    raise TimeoutError(f"ADB {self.serial}: {state}")
            elif loop.time() >= deadline:
                raise TimeoutError(f"ADB {self.serial}: {state}")
            elif state == "offline":
                if check_alive is not None:
                    await check_alive()
                if offline_count >= 3 and not server_reset_done and not other_online:
                    server_reset_done = True
                    logger.warning(
                        "ADB transport %s stuck offline (%d attempts); resetting host ADB server",
                        self.serial,
                        offline_count,
                    )
                    try:
                        await self.sm.submit("adb kill-server", shell=False).get()
                    except Exception:
                        pass
                    await asyncio.sleep(0.5)
                    try:
                        await self.sm.submit("adb start-server", shell=False).get()
                    except Exception:
                        pass
                    await self.connect()
                else:
                    await self.disconnect()
                    await asyncio.sleep(0.3)
                    await self.connect()
            else:
                if check_alive is not None:
                    await check_alive()
                await self.connect()

            await asyncio.sleep(1)

    async def device_command(self, *args: str, timeout: float = 30) -> bytes:
        """Run `adb -s <serial> <args...>` and return raw stdout bytes."""
        argv = system_command(["adb", "-s", self.serial, *args])
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=adb_environment(),
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        if proc.returncode != 0:
            raise SubprocessError(proc.returncode or 1, stderr)
        return stdout

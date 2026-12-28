"""Own one Waydroid session attached to the window's nested Wayland socket."""

from __future__ import annotations

import asyncio
import ipaddress
from gettext import gettext as _
from pathlib import Path
from tempfile import TemporaryDirectory

import gi
from gi.repository import GLib

from waydroid_aio.core.host import display_directory
from waydroid_aio.core.instance_service import InstanceService, PropertyManager, SessionState
from waydroid_aio.core.instance_store import resolve_aio_home
from waydroid_aio.core.log import logger


def compositor_type():
    try:
        gi.require_version("Casilda", "1.0")
        from gi.repository import Casilda

        return Casilda.Compositor
    except (ImportError, ValueError) as error:
        raise RuntimeError(_("Could not load the Casilda compositor: %s") % error) from error


class EmbeddedSession:
    """Manages one per-instance Waydroid session bound to a private Casilda socket."""

    def __init__(self, instance_id: str | None = None, slot: int | None = None):
        self.instance_id = instance_id
        self.slot = slot
        self.service = InstanceService(instance_id=instance_id, slot=slot)
        self.sdk = self.service
        self.properties = PropertyManager(instance_id=instance_id, slot=slot)
        # Keep the Wayland socket and lock in a private runtime directory so
        # teardown releases both independently of the GObject finalizer.
        self._runtime_dir = TemporaryDirectory(prefix="aio-", dir=display_directory())
        self.socket = str(
            (Path(self._runtime_dir.name) / "wayland-0").relative_to(GLib.get_user_runtime_dir())
        )
        self.launcher = None

    async def status(self):
        status = await self.service.get_session_info()
        if status.state == SessionState.UNINITIALIZED:
            raise RuntimeError(_("Waydroid is not initialized"))
        if status.state == SessionState.STOPPED:
            return status
        if status.state == SessionState.RUNNING and status.wayland_display:
            return status
        raise RuntimeError(_("Could not determine the Waydroid session status."))

    async def stop_confirmed_session(self, previous_display):
        status = await self.status()
        if status.state == SessionState.STOPPED:
            return
        if status.wayland_display != previous_display:
            raise RuntimeError(_("The active Waydroid session changed. Please try again."))
        if not await self.service.stop_session(wait=True):
            raise RuntimeError(_("Could not stop Waydroid"))
        async with asyncio.timeout(20):
            while True:
                status = await self.status()
                if status.state == SessionState.STOPPED:
                    return
                if status.wayland_display != previous_display:
                    raise RuntimeError(_("Another Waydroid session is running."))
                await asyncio.sleep(0.15)

    def release_display(self):
        """Release the socket after the final shutdown, never during an Android restart."""
        self._runtime_dir.cleanup()

    def _read_container_log_tail(self, max_chars: int = 500) -> str:
        inst_env = self.service.instance_env()
        inst_dir_raw = inst_env.get("WAYDROID_AIO_INSTANCE_DIR")
        inst_dir = (
            Path(inst_dir_raw)
            if inst_dir_raw
            else (resolve_aio_home() / "instances" / self.service.instance_id)
        )
        runtime_dir = Path(f"/run/waydroid-aio/slot-{self.service.slot}")
        candidates = [
            ("lxc.log", runtime_dir / "lxc.log"),
            ("waydroid-container.log", runtime_dir / "waydroid-container.log"),
            ("waydroid.log", inst_dir / "waydroid.log"),
        ]
        found: list[tuple[str, str]] = []
        for label, log_path in candidates:
            try:
                text = log_path.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                continue
            if text:
                found.append((label, text))
        if not found:
            return ""
        per_file = max(120, max_chars // len(found))
        sections = [
            f"[{label}] {text[-per_file:] if len(text) > per_file else text}"
            for label, text in found
        ]
        return " | ".join(sections)

    def _launcher_output_tail(self, max_chars: int = 500) -> str:
        if self.launcher is None:
            return ""
        output = self.launcher.stderr_text().strip() or self.launcher.stdout_text().strip()
        if len(output) > max_chars:
            return output[-max_chars:]
        return output

    def _startup_failure_detail(self) -> str:
        parts = [
            part for part in (self._read_container_log_tail(), self._launcher_output_tail()) if part
        ]
        return " | ".join(parts)

    async def start(self, *, dpi=None):
        status = await self.status()
        if status.state == SessionState.STOPPED:
            overrides = {"WAYLAND_DISPLAY": self.socket}
            if dpi and dpi % 20 == 0:
                overrides["GRID_UNIT_PX"] = str(dpi // 20)
            self.launcher = await self.service.show_full_ui(env=overrides)
            logger.info(
                "Starting embedded Waydroid (%s) on %s (pid %s)",
                self.service.instance_id,
                self.socket,
                self.launcher.process.pid,
            )
        elif status.wayland_display != self.socket or not self.launcher:
            raise RuntimeError(_("Another Waydroid session is running."))
        last_status = status
        last_booted: str | None = None
        logged_running = False
        logged_ip = False
        stopped_service_polls = 0
        stopped_container_polls = 0
        try:
            async with asyncio.timeout(100):
                while True:
                    if self.launcher.process.returncode is not None:
                        launcher_output = self._launcher_output_tail()
                        logger.warning(
                            "Embedded launcher exited on %s: %s",
                            self.socket,
                            launcher_output,
                        )
                        if launcher_output:
                            raise RuntimeError(
                                _("Waydroid exited during startup (status %s): %s")
                                % (self.launcher.process.returncode, launcher_output)
                            )
                        raise RuntimeError(
                            _("Waydroid exited during startup (status %s).")
                            % self.launcher.process.returncode
                        )
                    try:
                        status = await self.status()
                    except TimeoutError:
                        logger.info("Waiting for Waydroid container status on %s", self.socket)
                        continue
                    last_status = status
                    if status.container_service_state == "STOPPED":
                        stopped_service_polls += 1
                        if stopped_service_polls >= 3:
                            detail = self._startup_failure_detail()
                            logger.warning(
                                "Waydroid container service stopped during startup on %s (%s)",
                                self.socket,
                                detail,
                            )
                            if detail:
                                raise RuntimeError(
                                    _("Waydroid container service is not running (%s).") % detail
                                )
                            raise RuntimeError(_("Waydroid container service is not running."))
                    else:
                        stopped_service_polls = 0
                    display = status.wayland_display
                    if display and display != self.socket:
                        raise RuntimeError(_("Another Waydroid session is running."))
                    if display == self.socket and status.container_state == "STOPPED":
                        stopped_container_polls += 1
                        if stopped_container_polls >= 3:
                            detail = self._startup_failure_detail()
                            logger.warning(
                                "Waydroid container stopped during startup on %s (%s)",
                                self.socket,
                                detail,
                            )
                            if detail:
                                raise RuntimeError(
                                    _("Waydroid container stopped during startup (%s).") % detail
                                )
                            raise RuntimeError(_("Waydroid container stopped during startup."))
                    else:
                        stopped_container_polls = 0
                    if display == self.socket and not logged_running:
                        logged_running = True
                        logger.info(
                            "Embedded Waydroid (%s) session active on %s",
                            self.service.instance_id,
                            display,
                        )
                    if display == self.socket and status.ip_address:
                        if not logged_ip:
                            logged_ip = True
                            logger.info(
                                "Embedded Waydroid (%s) acquired IP %s on %s",
                                self.service.instance_id,
                                status.ip_address,
                                display,
                            )
                        try:
                            booted = await self.properties.get("sys.boot_completed")
                        except TimeoutError:
                            logger.info("Waiting for Android platform service on %s", display)
                            continue
                        last_booted = booted
                        if booted == "1":
                            return str(ipaddress.IPv4Address(status.ip_address))
                    await asyncio.sleep(0.5)
        except TimeoutError as exc:
            launcher_output = self._launcher_output_tail()
            container_log = self._read_container_log_tail()
            detail = (
                f"state={last_status.state.value}, container={last_status.container_state!r}, "
                f"container_service={last_status.container_service_state!r}, "
                f"display={last_status.wayland_display!r}, "
                f"ip={last_status.ip_address!r}, boot_completed={last_booted!r}"
            )
            if launcher_output:
                detail = f"{detail}, launcher={launcher_output!r}"
            if container_log:
                detail = f"{detail}, container_log={container_log!r}"
            logger.warning(
                "Timed out waiting for embedded Waydroid (%s) on %s (%s)",
                self.service.instance_id,
                self.socket,
                detail,
            )
            raise TimeoutError(
                _("Timed out waiting for Waydroid to finish booting (%s).") % detail
            ) from exc

    async def check_running(self) -> None:
        """Raise RuntimeError with container/launcher diagnostics if the embedded session died."""
        if self.launcher is not None and self.launcher.process.returncode is not None:
            detail = self._startup_failure_detail()
            logger.warning(
                "Embedded launcher exited on %s (status %s): %s",
                self.socket,
                self.launcher.process.returncode,
                detail,
            )
            if detail:
                raise RuntimeError(
                    _("Waydroid exited unexpectedly (status %s): %s")
                    % (self.launcher.process.returncode, detail)
                )
            raise RuntimeError(
                _("Waydroid exited unexpectedly (status %s).") % self.launcher.process.returncode
            )
        try:
            status = await self.status()
        except TimeoutError:
            return
        if status.container_service_state == "STOPPED":
            detail = self._startup_failure_detail()
            logger.warning(
                "Waydroid container service stopped on %s (%s)",
                self.socket,
                detail,
            )
            if detail:
                raise RuntimeError(_("Waydroid container service stopped (%s).") % detail)
            raise RuntimeError(_("Waydroid container service stopped."))
        if status.state == SessionState.STOPPED or status.container_state == "STOPPED":
            detail = self._startup_failure_detail()
            logger.warning(
                "Waydroid container stopped on %s (%s)",
                self.socket,
                detail,
            )
            if detail:
                raise RuntimeError(_("Waydroid container stopped (%s).") % detail)
            raise RuntimeError(_("Waydroid container stopped."))

    async def close(self):
        if self.launcher is None:
            return
        try:
            if (await self.service.get_session_info()).wayland_display == self.socket:
                if not await self.service.stop_session(wait=True):
                    raise RuntimeError(_("Could not stop Waydroid"))
        finally:
            process = self.launcher.process
            if process.returncode is None:
                process.terminate()
            try:
                await self.launcher.wait(timeout=8)
            except TimeoutError:
                process.kill()
                await self.launcher.wait()
            finally:
                self.launcher = None

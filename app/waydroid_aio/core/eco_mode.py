"""Headless transactional Eco Mode and deterministic audio mute controller (zero GTK)."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import Any

from .adb_client import AdbClient
from .log import logger

_VOLUME_RE = re.compile(rb"volume is (\d+) in range \[(\d+)\.\.(\d+)\]")


@dataclass(frozen=True)
class EcoModeResult:
    """Outcome of a transactional Eco Mode toggle."""

    enabled: bool
    limits_ok: bool
    audio_ok: bool
    fps_ok: bool = True
    error: str = ""
    partial: bool = False


@dataclass(frozen=True)
class MuteResult:
    """Outcome of a deterministic ADB stream-3 mute/unmute toggle."""

    muted: bool
    volume: int | None = None
    error: str = ""


async def apply_fps_limit(
    serial: str | None,
    fps_limit: int | None,
    *,
    adb: Any | None = None,
) -> tuple[bool, str]:
    """Enforce per-instance FPS cap via Android display refresh-rate settings.

    When `fps_limit` is `None` or `<= 0`, clears explicit overrides so Android
    uses its default refresh rate. Returns `(applied, message)` with graceful
    fallback when ADB is unavailable or Android rejects the setting.
    """
    if not serial:
        return False, "Android Instance is not connected over ADB."
    client = adb or AdbClient(serial=serial)
    limit = int(fps_limit or 0)
    try:
        if limit > 0:
            val = str(limit)
            await client.device_command(
                "shell",
                f"settings put system peak_refresh_rate {val} && "
                f"settings put system min_refresh_rate {val}",
                timeout=10,
            )
            return True, f"FPS cap set to {limit} FPS."
        await client.device_command(
            "shell",
            "settings delete system peak_refresh_rate; settings delete system min_refresh_rate",
            timeout=10,
        )
        return True, "FPS cap cleared (uncapped)."
    except Exception as exc:
        logger.debug("FPS limit enforcement unsupported or failed on %s: %s", serial, exc)
        return False, f"FPS cap not supported by this Android image ({exc})."


class EcoModeController:
    """Serialized, transactional Eco Mode + deterministic stream-3 mute controller."""

    def __init__(
        self,
        *,
        bridge: Any,
        slot: int,
        get_limits: Any,
        get_serial: Any,
        get_eco_settings: Any | None = None,
        adb_factory: Any | None = None,
    ) -> None:
        self._bridge = bridge
        self._slot = int(slot)
        self._get_limits = get_limits
        self._get_serial = get_serial
        self._get_eco_settings = get_eco_settings
        self._adb_factory = adb_factory or (lambda serial: AdbClient(serial=serial))
        self._lock = asyncio.Lock()
        self._eco_enabled: bool = False
        self._muted: bool = False
        self._saved_volume: int | None = None
        self._eco_saved_volume: int | None = None
        self._eco_saved_fps: int | None = None

    @property
    def enabled(self) -> bool:
        return self._eco_enabled

    @property
    def muted(self) -> bool:
        return self._muted

    async def _read_stream3_volume(self, serial: str) -> tuple[int, int, int] | None:
        client = self._adb_factory(serial)
        data = await client.device_command(
            "shell",
            "cmd",
            "media_session",
            "volume",
            "--stream",
            "3",
            "--get",
            timeout=8,
        )
        match = _VOLUME_RE.search(data if isinstance(data, bytes) else str(data).encode())
        if not match:
            return None
        current, lower, upper = map(int, match.groups())
        return current, lower, upper

    async def _write_stream3_volume(self, serial: str, value: int) -> None:
        client = self._adb_factory(serial)
        await client.device_command(
            "shell",
            "cmd",
            "media_session",
            "volume",
            "--stream",
            "3",
            "--set",
            str(max(0, int(value))),
            timeout=8,
        )

    async def set_muted(self, muted: bool) -> MuteResult:
        """Deterministically mute or restore Android media stream 3 volume."""
        async with self._lock:
            return await self._set_muted_locked(bool(muted))

    async def toggle_mute(self) -> MuteResult:
        async with self._lock:
            return await self._set_muted_locked(not self._muted)

    async def _set_muted_locked(self, target_muted: bool) -> MuteResult:
        serial = self._get_serial()
        if not serial:
            return MuteResult(
                muted=self._muted,
                error="Android Instance is not connected over ADB.",
            )
        try:
            if target_muted:
                vol_info = await self._read_stream3_volume(serial)
                if vol_info is not None and vol_info[0] > 0:
                    self._saved_volume = vol_info[0]
                await self._write_stream3_volume(serial, 0)
                self._muted = True
                return MuteResult(muted=True, volume=0)

            restore: int = (
                self._saved_volume
                if (self._saved_volume is not None and self._saved_volume > 0)
                else 8
            )
            vol_info = await self._read_stream3_volume(serial)
            if vol_info is not None:
                _cur, lower, upper = vol_info
                restore = max(lower + 1 if upper > lower else lower, min(upper, restore))
            await self._write_stream3_volume(serial, restore)
            self._muted = False
            return MuteResult(muted=False, volume=restore)
        except Exception as exc:
            logger.warning("Audio mute toggle failed on %s: %s", serial, exc)
            return MuteResult(muted=self._muted, error=str(exc))

    def _read_eco_settings(self) -> tuple[int | None, int, int]:
        if callable(self._get_eco_settings):
            try:
                normal_fps, eco_fps, eco_cpu_quota = self._get_eco_settings()
                return (
                    int(normal_fps) if normal_fps else None,
                    max(0, min(120, int(eco_fps))),
                    max(5, min(100, int(eco_cpu_quota))),
                )
            except Exception as exc:
                logger.debug("Falling back to default eco settings: %s", exc)
        return None, 15, 25

    async def _apply_bridge_limits_locked(
        self,
        cpu_cores: int | None,
        ram_mb: int | None,
        *,
        eco: bool,
        eco_cpu_quota: int | None,
    ) -> None:
        import inspect

        sig = inspect.signature(self._bridge.apply_limits)
        apply_kwargs: dict[str, Any] = {
            "cpu_cores": cpu_cores,
            "ram_mb": ram_mb,
            "eco": eco,
        }
        if "eco_cpu_quota" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        ):
            apply_kwargs["eco_cpu_quota"] = eco_cpu_quota if eco else None
        await self._bridge.apply_limits(self._slot, **apply_kwargs)

    async def resync_active_limits(self) -> EcoModeResult | None:
        """Re-apply active Eco Mode CPU quota and FPS cap after settings change."""
        async with self._lock:
            if not self._eco_enabled:
                return None
            cpu_cores, ram_mb = self._get_limits()
            _normal_fps, eco_fps, eco_cpu_quota = self._read_eco_settings()
            try:
                await self._apply_bridge_limits_locked(
                    cpu_cores,
                    ram_mb,
                    eco=True,
                    eco_cpu_quota=eco_cpu_quota,
                )
            except Exception as exc:
                err_msg = str(exc) or "Could not apply cgroup v2 CPU/RAM limits."
                logger.warning("Host Bridge resync_active_limits failed: %s", exc)
                return EcoModeResult(
                    enabled=True,
                    limits_ok=False,
                    audio_ok=True,
                    fps_ok=False,
                    error=err_msg,
                    partial=False,
                )
            serial = self._get_serial()
            if not serial:
                return EcoModeResult(
                    enabled=True,
                    limits_ok=True,
                    audio_ok=True,
                    fps_ok=False,
                    error="Eco CPU quota updated, but Android Instance is not connected over ADB yet.",
                    partial=True,
                )
            fps_ok = True
            fps_err = ""
            try:
                client = self._adb_factory(serial)
                fps_ok, fps_msg = await apply_fps_limit(
                    serial, eco_fps if eco_fps > 0 else None, adb=client
                )
                if not fps_ok:
                    fps_err = fps_msg
            except Exception as exc:
                fps_ok = False
                fps_err = f"FPS control failed: {exc}"
            return EcoModeResult(
                enabled=True,
                limits_ok=True,
                audio_ok=True,
                fps_ok=fps_ok,
                error=fps_err,
                partial=not fps_ok,
            )

    async def set_eco_mode(self, enabled: bool) -> EcoModeResult:
        """Apply or revert Eco Mode transactionally with serialized transitions."""
        target = bool(enabled)
        async with self._lock:
            cpu_cores, ram_mb = self._get_limits()
            normal_fps, eco_fps, eco_cpu_quota = self._read_eco_settings()
            try:
                await self._apply_bridge_limits_locked(
                    cpu_cores,
                    ram_mb,
                    eco=target,
                    eco_cpu_quota=eco_cpu_quota,
                )
            except Exception as exc:
                err_msg = str(exc) or "Could not apply cgroup v2 CPU/RAM limits."
                logger.warning("Host Bridge apply_limits failed for Eco Mode=%s: %s", target, exc)
                return EcoModeResult(
                    enabled=self._eco_enabled,
                    limits_ok=False,
                    audio_ok=False,
                    fps_ok=False,
                    error=err_msg,
                    partial=False,
                )

            self._eco_enabled = target
            serial = self._get_serial()
            if not serial:
                return EcoModeResult(
                    enabled=self._eco_enabled,
                    limits_ok=True,
                    audio_ok=False,
                    fps_ok=False,
                    error="CPU throttling applied, but Android Instance is not connected over ADB yet.",
                    partial=True,
                )

            errors: list[str] = []
            audio_ok = True
            try:
                if target:
                    vol_info = await self._read_stream3_volume(serial)
                    if vol_info is not None and vol_info[0] > 0:
                        self._eco_saved_volume = vol_info[0]
                        self._saved_volume = vol_info[0]
                    await self._write_stream3_volume(serial, 0)
                    self._muted = True
                else:
                    if self._eco_saved_volume is not None and self._eco_saved_volume > 0:
                        await self._write_stream3_volume(serial, self._eco_saved_volume)
                        self._eco_saved_volume = None
                        self._muted = False
            except Exception as exc:
                audio_ok = False
                logger.warning("Eco Mode audio step failed on %s: %s", serial, exc)
                errors.append(f"audio control failed: {exc}")

            fps_ok = True
            try:
                client = self._adb_factory(serial)
                if target:
                    self._eco_saved_fps = normal_fps
                    if eco_fps > 0:
                        fps_ok, fps_msg = await apply_fps_limit(serial, eco_fps, adb=client)
                        if not fps_ok:
                            errors.append(fps_msg)
                else:
                    restore_fps = (
                        self._eco_saved_fps if self._eco_saved_fps is not None else normal_fps
                    )
                    self._eco_saved_fps = None
                    fps_ok, fps_msg = await apply_fps_limit(serial, restore_fps, adb=client)
                    if not fps_ok:
                        errors.append(fps_msg)
            except Exception as exc:
                fps_ok = False
                logger.warning("Eco Mode FPS step failed on %s: %s", serial, exc)
                errors.append(f"FPS control failed: {exc}")

            if errors:
                return EcoModeResult(
                    enabled=self._eco_enabled,
                    limits_ok=True,
                    audio_ok=audio_ok,
                    fps_ok=fps_ok,
                    error=f"CPU throttling updated, but {'; '.join(errors)}",
                    partial=True,
                )
            return EcoModeResult(
                enabled=self._eco_enabled,
                limits_ok=True,
                audio_ok=True,
                fps_ok=True,
            )

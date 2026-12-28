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
        adb_factory: Any | None = None,
    ) -> None:
        self._bridge = bridge
        self._slot = int(slot)
        self._get_limits = get_limits
        self._get_serial = get_serial
        self._adb_factory = adb_factory or (lambda serial: AdbClient(serial=serial))
        self._lock = asyncio.Lock()
        self._eco_enabled: bool = False
        self._muted: bool = False
        self._saved_volume: int | None = None
        self._eco_saved_volume: int | None = None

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

    async def set_eco_mode(self, enabled: bool) -> EcoModeResult:
        """Apply or revert Eco Mode transactionally with serialized transitions."""
        target = bool(enabled)
        async with self._lock:
            cpu_cores, ram_mb = self._get_limits()
            try:
                await self._bridge.apply_limits(
                    self._slot,
                    cpu_cores=cpu_cores,
                    ram_mb=ram_mb,
                    eco=target,
                )
            except Exception as exc:
                err_msg = str(exc) or "Could not apply cgroup v2 CPU/RAM limits."
                logger.warning("Host Bridge apply_limits failed for Eco Mode=%s: %s", target, exc)
                return EcoModeResult(
                    enabled=self._eco_enabled,
                    limits_ok=False,
                    audio_ok=False,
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
                    error="CPU throttling applied, but Android audio is not connected yet.",
                    partial=True,
                )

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
                return EcoModeResult(
                    enabled=self._eco_enabled,
                    limits_ok=True,
                    audio_ok=True,
                )
            except Exception as exc:
                logger.warning("Eco Mode audio step failed on %s: %s", serial, exc)
                return EcoModeResult(
                    enabled=self._eco_enabled,
                    limits_ok=True,
                    audio_ok=False,
                    error=f"CPU throttling updated, but audio control failed: {exc}",
                    partial=True,
                )

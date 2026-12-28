"""Virtual GPS for the embedded session, independent of the map window."""

from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass
from gettext import gettext as _
from pathlib import Path

from waydroid_aio.core.instance_service import PropertyManager
from waydroid_aio.core.instance_store import resolve_aio_home
from waydroid_aio.core.location_store import (
    InstanceLocationStore,
    LocationFavoritesStore,
    RoutePlaybackController,
    StoredPlace,
)
from waydroid_aio.engine.emulator_display import device_command


@dataclass(frozen=True)
class Place:
    name: str
    latitude: float
    longitude: float
    altitude: float = 0
    speed: float = 0
    bearing: float = 0

    def __post_init__(self):
        if not (
            all(math.isfinite(v) for v in self.coordinates)
            and -90 <= self.latitude <= 90
            and -180 <= self.longitude <= 180
            and self.speed >= 0
            and 0 <= self.bearing < 360
        ):
            raise ValueError(_("Invalid GPS coordinates."))

    @property
    def coordinates(self):
        return self.latitude, self.longitude, self.altitude, self.speed, self.bearing

    def gps_property(self):
        lat, lon, alt, speed, bearing = self.coordinates
        return f"Fix,gps,{lat:.7f},{lon:.7f},{alt:.2f},{speed:.2f},5.0,{bearing:.2f},0,1.0,90.0,0"


def coordinate_pair(text):
    parts = text.replace("，", ",").split(",")
    if len(parts) != 2:
        return None
    try:
        lat, lon = map(float, parts)
    except ValueError:
        return None
    return Place("", lat, lon)


_PROPERTY = "persist.waydroid.fake_gps"
_CHECK_HAL = (
    "driver=/vendor/bin/hw/android.hardware.gnss-service.example; "
    "if service check android.hardware.gnss.IGnss/default | grep -q ': found'; then "
    "if strings $driver 2>/dev/null | grep -qxF persist.waydroid.fake_gps; then echo ready; "
    "else echo other; fi; "
    "elif [ -x $driver ]; then echo inactive; else echo no; fi"
)


class VirtualLocation:
    def __init__(
        self,
        settings,
        *,
        instance_id: str | None = None,
        slot: int | None = None,
        instance_dir: Path | None = None,
        aio_home: Path | None = None,
    ):
        self.properties = PropertyManager(instance_id=instance_id, slot=slot)
        self.settings = settings
        self.instance_id = instance_id or "default"
        resolved_home = (aio_home or resolve_aio_home()).expanduser().resolve()
        inst_root = (
            Path(instance_dir)
            if instance_dir is not None
            else (resolved_home / "instances" / self.instance_id)
        )
        self._store = InstanceLocationStore(inst_root / "helper-config" / "location.json")
        self.favorites_store = LocationFavoritesStore(resolved_home / "location-favorites.json")
        self.route_player = RoutePlaybackController(
            self._apply_route_point,
            on_session_start=self._verify_route_session,
        )
        self.serial = None
        self._native = None
        self._lock = asyncio.Lock()
        self._enabled, self._history = self._load_initial_state()

    def _load_initial_state(self) -> tuple[bool, list[Place]]:
        if self._store.path.is_file():
            enabled, stored = self._store.load()
            places: list[Place] = []
            for item in stored:
                try:
                    places.append(
                        Place(
                            item.name,
                            item.latitude,
                            item.longitude,
                            item.altitude,
                            item.speed,
                            item.bearing,
                        )
                    )
                except ValueError:
                    continue
            return enabled, places
        return False, []

    def _persist_state(self) -> None:
        stored = [
            StoredPlace(p.name, p.latitude, p.longitude, p.altitude, p.speed, p.bearing)
            for p in self._history[:20]
        ]
        self._store.save(self._enabled, stored)

    @property
    def history(self) -> list[Place]:
        return list(self._history)

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def favorites(self) -> list[Place]:
        result: list[Place] = []
        for item in self.favorites_store.list_favorites():
            try:
                result.append(
                    Place(
                        item.name,
                        item.latitude,
                        item.longitude,
                        item.altitude,
                        item.speed,
                        item.bearing,
                    )
                )
            except ValueError:
                continue
        return result

    def add_favorite(self, place: Place) -> list[Place]:
        self.favorites_store.add_favorite(
            StoredPlace(
                place.name,
                place.latitude,
                place.longitude,
                place.altitude,
                place.speed,
                place.bearing,
            )
        )
        return self.favorites

    def remove_favorite(self, name: str) -> list[Place]:
        self.favorites_store.remove_favorite(name)
        return self.favorites

    async def attach(self, serial):
        async with self._lock:
            self.serial = serial
            self._native = None
            if self._enabled and self._history:
                await self._apply(self._history[0])

    async def detach(self):
        self.route_player.stop()
        async with self._lock:
            self.serial = None
            self._native = None

    async def set(self, place):
        async with self._lock:
            await self._apply(place)
            history = [p for p in self._history if p.coordinates[:2] != place.coordinates[:2]]
            self._history = [place, *history[:19]]
            self._enabled = True
            self._persist_state()

    async def _verify_route_session(self) -> None:
        """Verify GNSS driver and Android Location status once at route playback start."""
        async with self._lock:
            if not await self.has_driver():
                raise RuntimeError(_("The GNSS driver did not start on this device."))
            serial = self.serial
            if serial is None:
                raise RuntimeError(_("Start Android to set a virtual location."))
            if (
                await device_command(serial, "shell", "cmd", "location", "is-location-enabled")
            ).strip() != b"true":
                raise RuntimeError(_("Turn on Location in Android settings first."))

    async def _apply_route_point(self, stored: StoredPlace) -> None:
        place = Place(
            stored.name,
            stored.latitude,
            stored.longitude,
            stored.altitude,
            stored.speed,
            stored.bearing,
        )
        async with self._lock:
            await self._apply(place, verify=False)
            self._enabled = True

    async def clear(self):
        self.route_player.stop()
        async with self._lock:
            if await self.has_driver():
                await self._write_property("")
            self._enabled = False
            self._persist_state()

    async def has_driver(self):
        if self.serial is None:
            raise RuntimeError(_("Start Android to set a virtual location."))
        if not self._native:
            result = await device_command(self.serial, "shell", _CHECK_HAL)
            if result.strip() == b"other":
                raise RuntimeError(_("This device already uses a different GNSS driver."))
            if result.strip() == b"inactive":
                raise RuntimeError(_("The GNSS driver did not start on this device."))
            if result.strip() == b"no":
                self._native = False
                return False
            if result.strip() != b"ready":
                raise RuntimeError(_("Could not check the GNSS driver."))
            self._native = True
        return self._native

    async def _write_property(self, value, *, verify: bool = True):
        await self.properties.set(_PROPERTY, value)
        if verify:
            serial = self.serial
            if serial is None:
                raise RuntimeError(_("Start Android to set a virtual location."))
            if (
                await device_command(serial, "shell", "getprop", _PROPERTY)
            ).decode().strip() != value:
                raise RuntimeError(_("Android did not save the virtual location."))

    async def _apply(self, place, *, verify: bool = True):
        if verify:
            if not await self.has_driver():
                raise RuntimeError(_("The GNSS driver did not start on this device."))
            serial = self.serial
            if serial is None:
                raise RuntimeError(_("Start Android to set a virtual location."))
            if (
                await device_command(serial, "shell", "cmd", "location", "is-location-enabled")
            ).strip() != b"true":
                raise RuntimeError(_("Turn on Location in Android settings first."))
        await self._write_property(place.gps_property(), verify=verify)


EmulatorLocation = VirtualLocation

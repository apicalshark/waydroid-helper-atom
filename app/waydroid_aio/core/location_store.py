"""Headless per-instance GPS state, shared favorites, and GPX/KML route playback (zero GTK)."""

from __future__ import annotations

import asyncio
import json
import math
import time
import xml.etree.ElementTree as ET
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path

from .atomic_fs import atomic_write_json, backup_corrupt_file, locked_update
from .log import logger


@dataclass(frozen=True)
class StoredPlace:
    """Serializable GPS place entry used for per-instance history and shared favorites."""

    name: str
    latitude: float
    longitude: float
    altitude: float = 0.0
    speed: float = 0.0
    bearing: float = 0.0

    def to_dict(self) -> dict[str, object]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> StoredPlace:
        return cls(
            name=str(data.get("name", "")),
            latitude=float(data.get("latitude", 0.0)),  # type: ignore[arg-type]
            longitude=float(data.get("longitude", 0.0)),  # type: ignore[arg-type]
            altitude=float(data.get("altitude", 0.0)),  # type: ignore[arg-type]
            speed=float(data.get("speed", 0.0)),  # type: ignore[arg-type]
            bearing=float(data.get("bearing", 0.0)),  # type: ignore[arg-type]
        )


class InstanceLocationStore:
    """Per-instance JSON storage for virtual GPS enabled state and history."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def load(self) -> tuple[bool, list[StoredPlace]]:
        if not self.path.is_file():
            return False, []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("Location state root must be a JSON object")
            enabled = bool(raw.get("enabled", False))
            items = raw.get("history", [])
            history: list[StoredPlace] = []
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict):
                        try:
                            history.append(StoredPlace.from_dict(item))
                        except (TypeError, ValueError):
                            continue
            return enabled, history
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            backup = backup_corrupt_file(self.path)
            logger.warning("Corrupt location state %s (%s); backup=%s", self.path, exc, backup)
            return False, []

    def save(self, enabled: bool, history: list[StoredPlace]) -> None:
        payload = {
            "enabled": bool(enabled),
            "history": [p.to_dict() for p in history[:20]],
        }
        atomic_write_json(self.path, payload)


class LocationFavoritesStore:
    """Shared named GPS favorites persisted under `<aio_home>/location-favorites.json`."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def list_favorites(self) -> list[StoredPlace]:
        if not self.path.is_file():
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, list):
                raise ValueError("Favorites root must be a JSON array")
            result: list[StoredPlace] = []
            for item in raw:
                if isinstance(item, dict):
                    try:
                        result.append(StoredPlace.from_dict(item))
                    except (TypeError, ValueError):
                        continue
            return result
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            backup = backup_corrupt_file(self.path)
            logger.warning("Corrupt location favorites %s (%s); backup=%s", self.path, exc, backup)
            return []

    def add_favorite(self, place: StoredPlace) -> list[StoredPlace]:
        label = place.name.strip() or f"{place.latitude:.4f}, {place.longitude:.4f}"
        entry = StoredPlace(
            name=label,
            latitude=place.latitude,
            longitude=place.longitude,
            altitude=place.altitude,
            speed=place.speed,
            bearing=place.bearing,
        )
        with locked_update(self.path):
            existing = [
                f
                for f in self.list_favorites()
                if f.name.casefold() != label.casefold()
                and (round(f.latitude, 6), round(f.longitude, 6))
                != (round(entry.latitude, 6), round(entry.longitude, 6))
            ]
            updated = [entry, *existing]
            atomic_write_json(self.path, [p.to_dict() for p in updated])
            return updated

    def remove_favorite(self, name: str) -> list[StoredPlace]:
        target = name.strip().casefold()
        with locked_update(self.path):
            updated = [f for f in self.list_favorites() if f.name.strip().casefold() != target]
            atomic_write_json(self.path, [p.to_dict() for p in updated])
            return updated


@dataclass(frozen=True)
class RouteWaypoint:
    """One waypoint parsed from a GPX or KML route file."""

    latitude: float
    longitude: float
    altitude: float = 0.0


def _haversine_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def _bearing_degrees(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def parse_gpx_kml(path: Path) -> list[RouteWaypoint]:
    """Parse waypoints from a GPX or KML file into validated `RouteWaypoint` entries."""
    raw = Path(path).read_bytes()
    if b"<!ENTITY" in raw.upper() or b"<!DOCTYPE" in raw.upper():
        raise ValueError("Refusing to parse XML file containing DOCTYPE/ENTITY declarations.")
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise ValueError(f"Invalid GPX/KML XML: {exc}") from exc

    points: list[RouteWaypoint] = []
    # GPX: <trkpt lat="..." lon="..."><ele>...</ele></trkpt>, <rtept>, <wpt>
    for elem in root.iter():
        tag = elem.tag.rsplit("}", 1)[-1].lower()
        if tag in ("trkpt", "rtept", "wpt"):
            lat_s = elem.attrib.get("lat")
            lon_s = elem.attrib.get("lon")
            if lat_s is None or lon_s is None:
                continue
            try:
                lat = float(lat_s)
                lon = float(lon_s)
            except ValueError:
                continue
            alt = 0.0
            for child in elem:
                if child.tag.rsplit("}", 1)[-1].lower() == "ele" and child.text:
                    try:
                        alt = float(child.text.strip())
                    except ValueError:
                        alt = 0.0
                    break
            if -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0:
                points.append(RouteWaypoint(lat, lon, alt))
        elif tag == "coordinates" and elem.text:
            # KML: lon,lat[,alt] separated by whitespace
            for token in elem.text.strip().split():
                parts = token.split(",")
                if len(parts) < 2:
                    continue
                try:
                    lon = float(parts[0])
                    lat = float(parts[1])
                    alt = float(parts[2]) if len(parts) >= 3 and parts[2] else 0.0
                except ValueError:
                    continue
                if -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0:
                    points.append(RouteWaypoint(lat, lon, alt))

    if not points:
        raise ValueError("No valid GPS waypoints found in route file.")
    return points


class RoutePlaybackStatus(str, Enum):
    """Typed playback status for GPX/KML route playback."""

    IDLE = "idle"
    PLAYING = "playing"
    STOPPED = "stopped"
    ERROR = "error"


@dataclass(frozen=True)
class RoutePlaybackState:
    """Snapshot of route playback state emitted on state transitions."""

    status: RoutePlaybackStatus
    current_index: int = 0
    total: int = 0
    place: StoredPlace | None = None
    error: str | None = None


class RoutePlaybackController:
    """Async GPX/KML route playback with configurable speed (m/s), deadline scheduling, and loop."""

    def __init__(
        self,
        on_point: Callable[[StoredPlace], Awaitable[None]],
        *,
        on_progress: Callable[[int, int, bool], None] | None = None,
        on_error: Callable[[Exception], None] | None = None,
        on_session_start: Callable[[], Awaitable[None]] | None = None,
        on_state_changed: Callable[[RoutePlaybackState], None] | None = None,
    ) -> None:
        self._on_point = on_point
        self._on_progress = on_progress
        self._on_error = on_error
        self._on_session_start = on_session_start
        self._on_state_changed = on_state_changed
        self._task: asyncio.Task[None] | None = None
        self.waypoints: list[RouteWaypoint] = []
        self.route_name: str = ""
        self.current_index: int = 0
        self.speed_mps: float = 5.0
        self.loop: bool = False
        self.state: RoutePlaybackState = RoutePlaybackState(RoutePlaybackStatus.IDLE, 0, 0)

    @property
    def is_playing(self) -> bool:
        return self._task is not None and not self._task.done()

    def _emit_state(self, state: RoutePlaybackState) -> None:
        self.state = state
        if callable(self._on_state_changed):
            self._on_state_changed(state)

    def _cancel_task_silent(self) -> None:
        old_task = self._task
        self._task = None
        if old_task is not None and not old_task.done():
            old_task.cancel()

    def load_file(self, path: Path) -> list[RouteWaypoint]:
        pts = parse_gpx_kml(path)
        if self.is_playing:
            self.stop()
        self.waypoints = pts
        self.route_name = path.name
        self.current_index = 0
        self._emit_state(RoutePlaybackState(RoutePlaybackStatus.IDLE, 0, len(self.waypoints)))
        return self.waypoints

    def start(self, *, speed_mps: float | None = None, loop: bool | None = None) -> None:
        if not self.waypoints:
            raise ValueError("Load a GPX or KML route first.")
        if speed_mps is not None:
            self.speed_mps = max(0.5, float(speed_mps))
        if loop is not None:
            self.loop = bool(loop)
        self._cancel_task_silent()
        self.current_index = 0
        self._emit_state(RoutePlaybackState(RoutePlaybackStatus.PLAYING, 0, len(self.waypoints)))
        self._task = asyncio.create_task(self._run())

    def stop(self) -> None:
        self._cancel_task_silent()
        self.current_index = 0
        self._emit_state(RoutePlaybackState(RoutePlaybackStatus.STOPPED, 0, len(self.waypoints)))
        if callable(self._on_progress):
            self._on_progress(0, len(self.waypoints), False)

    async def _run(self) -> None:
        my_task = asyncio.current_task()
        total = len(self.waypoints)
        errored = False
        try:
            if callable(self._on_session_start):
                await self._on_session_start()
            while True:
                next_deadline = time.monotonic()
                for idx, wp in enumerate(self.waypoints):
                    if asyncio.current_task() is not self._task:
                        return
                    wait = next_deadline - time.monotonic()
                    if wait > 0:
                        await asyncio.sleep(wait)
                    if asyncio.current_task() is not self._task:
                        return
                    step_anchor = time.monotonic()
                    next_wp = self.waypoints[idx + 1] if idx + 1 < total else wp
                    bearing = (
                        _bearing_degrees(
                            wp.latitude, wp.longitude, next_wp.latitude, next_wp.longitude
                        )
                        if idx + 1 < total
                        else 0.0
                    )
                    place = StoredPlace(
                        name=f"Route #{idx + 1}",
                        latitude=wp.latitude,
                        longitude=wp.longitude,
                        altitude=wp.altitude,
                        speed=self.speed_mps,
                        bearing=bearing,
                    )
                    await self._on_point(place)
                    if asyncio.current_task() is not self._task:
                        return
                    self.current_index = idx + 1
                    self._emit_state(
                        RoutePlaybackState(
                            RoutePlaybackStatus.PLAYING,
                            idx + 1,
                            total,
                            place=place,
                        )
                    )
                    if callable(self._on_progress):
                        self._on_progress(idx + 1, total, True)
                    if idx + 1 < total:
                        dist = _haversine_meters(
                            wp.latitude, wp.longitude, next_wp.latitude, next_wp.longitude
                        )
                        delay = max(0.1, min(10.0, dist / max(0.5, self.speed_mps)))
                        next_deadline = step_anchor + delay
                if not self.loop:
                    break
                await asyncio.sleep(0.5)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if self._task is my_task:
                errored = True
                self._emit_state(
                    RoutePlaybackState(
                        RoutePlaybackStatus.ERROR,
                        self.current_index,
                        total,
                        error=str(exc),
                    )
                )
                if callable(self._on_error):
                    self._on_error(exc)
        finally:
            if self._task is my_task:
                self._task = None
                self.current_index = 0
                if not errored:
                    self._emit_state(RoutePlaybackState(RoutePlaybackStatus.IDLE, 0, total))
                    if callable(self._on_progress):
                        self._on_progress(0, total, False)

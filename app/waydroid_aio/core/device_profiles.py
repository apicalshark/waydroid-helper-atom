"""Headless Android Device Profile loader and waydroid.cfg writer (zero GTK/GLib)."""

from __future__ import annotations

import configparser
import io
import json
import os
from dataclasses import dataclass
from pathlib import Path

from .atomic_fs import atomic_write_text, file_lock


@dataclass(frozen=True, slots=True)
class DeviceProfile:
    """Bundled Android device spoofing preset loaded from `app/data/devices.json`."""

    name: str
    properties: dict[str, str]


def _candidate_devices_paths() -> list[Path]:
    paths: list[Path] = []
    appdir = os.environ.get("WAYDROID_AIO_APPDIR") or os.environ.get("APPDIR")
    if appdir:
        paths.append(Path(appdir) / "usr" / "share" / "waydroid-aio" / "devices.json")
        paths.append(Path(appdir) / "share" / "waydroid-aio" / "devices.json")
    here = Path(__file__).resolve()
    # Repo layout: app/waydroid_aio/core/device_profiles.py -> app/data/devices.json
    paths.append(here.parents[2] / "data" / "devices.json")
    paths.append(Path("/usr/share/waydroid-aio/devices.json"))
    return paths


def load_device_profiles(path: Path | None = None) -> list[DeviceProfile]:
    """Load bundled Android device presets from `devices.json`."""
    candidates = [path] if path is not None else _candidate_devices_paths()
    for candidate in candidates:
        if candidate is None or not candidate.is_file():
            continue
        try:
            raw = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        items = raw.get("devices") if isinstance(raw, dict) else None
        if not isinstance(items, list):
            continue
        profiles: list[DeviceProfile] = []
        for entry in items:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name") or "").strip()
            props = entry.get("properties")
            if not name or not isinstance(props, dict):
                continue
            clean_props = {
                str(k).strip(): str(v).strip()
                for k, v in props.items()
                if isinstance(k, str) and k.strip()
            }
            profiles.append(DeviceProfile(name=name, properties=clean_props))
        if profiles:
            return profiles
    return [DeviceProfile(name="Waydroid", properties={})]


def apply_device_profile_to_cfg(
    waydroid_cfg: Path,
    properties: dict[str, str],
    *,
    brand_override: str = "",
    model_override: str = "",
) -> dict[str, str]:
    """Atomically apply device spoofing properties and custom brand/model overrides to `waydroid.cfg`."""
    lock_path = waydroid_cfg.with_name(f"{waydroid_cfg.name}.lock")
    with file_lock(lock_path):
        cfg = configparser.ConfigParser(interpolation=None)
        cfg.optionxform = str  # type: ignore[assignment]
        if waydroid_cfg.is_file():
            cfg.read(waydroid_cfg, encoding="utf-8")
        if not cfg.has_section("properties"):
            cfg.add_section("properties")

        applied: dict[str, str] = {}
        for key, val in properties.items():
            clean_key = key.strip()
            clean_val = val.strip()
            if not clean_key or "\n" in clean_key or "\n" in clean_val:
                continue
            if clean_val:
                cfg.set("properties", clean_key, clean_val)
                applied[clean_key] = clean_val
            elif cfg.has_option("properties", clean_key):
                cfg.remove_option("properties", clean_key)

        brand = brand_override.strip()
        model = model_override.strip()
        if brand and "\n" not in brand:
            cfg.set("properties", "ro.product.brand", brand)
            cfg.set("properties", "ro.product.manufacturer", brand)
            applied["ro.product.brand"] = brand
            applied["ro.product.manufacturer"] = brand
        if model and "\n" not in model:
            cfg.set("properties", "ro.product.model", model)
            applied["ro.product.model"] = model

        buf = io.StringIO()
        cfg.write(buf)
        atomic_write_text(waydroid_cfg, buf.getvalue())
        return applied

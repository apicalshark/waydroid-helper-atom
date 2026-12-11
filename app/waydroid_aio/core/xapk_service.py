"""Headless App Package (.apk/.apks/.apkm/.xapk) installer service (zero GTK)."""

from __future__ import annotations

import asyncio
from pathlib import Path
import shutil

from .host import bundled_environment, bundled_tool_path
from .subprocess_manager import SubprocessError

SUPPORTED_EXTENSIONS: tuple[str, ...] = (".apk", ".apks", ".apkm", ".xapk")


def is_supported_package(path: Path) -> bool:
    """Return True if `path` has a supported Android App Package extension."""
    return path.suffix.lower() in SUPPORTED_EXTENSIONS


def resolve_xapk_installer() -> str:
    """Resolve the bundled `waydroid-aio-xapk` helper or fall back to PATH."""
    bundled = bundled_tool_path("waydroid-aio-xapk")
    if bundled:
        return bundled
    return shutil.which("waydroid-aio-xapk") or "waydroid-aio-xapk"


async def install_app_package(serial: str, path: Path, *, timeout: float = 300) -> str:
    """Install an App Package (`.apk`/`.apks`/`.apkm`/`.xapk`) onto `serial`."""
    if not is_supported_package(path):
        raise ValueError(f"Unsupported package extension: {path.suffix}")
    installer = resolve_xapk_installer()
    proc = await asyncio.create_subprocess_exec(
        installer,
        "--serial",
        serial,
        str(path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=bundled_environment(),
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode != 0:
        raise SubprocessError(proc.returncode or 1, stderr or stdout)
    return stdout.decode(errors="replace").strip()

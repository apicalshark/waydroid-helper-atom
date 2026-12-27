"""Headless App Package (.apk/.apks/.apkm/.xapk) installer service (zero GTK)."""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

from .host import bundled_environment, bundled_tool_path
from .subprocess_manager import SubprocessError

SUPPORTED_EXTENSIONS: tuple[str, ...] = (".apk", ".apks", ".apkm", ".xapk")


class PackageInstallError(RuntimeError):
    """Structured App Package installation error with plain-language summary and raw detail."""

    def __init__(self, summary: str, detail: str = "") -> None:
        super().__init__(summary)
        self.summary = summary
        self.detail = detail


def format_adb_install_error(raw_output: str) -> str:
    """Map common ADB/PackageManager error codes to plain-language explanations."""
    text = (raw_output or "").strip()
    upper = text.upper()
    if "INSTALL_FAILED_NO_MATCHING_ABIS" in upper:
        return (
            "This App Package does not include native libraries compatible with this Android "
            "Instance's CPU architecture. Install an ARM translation extension (libhoudini or "
            "libndk) or use an x86_64 package."
        )
    if "INSTALL_FAILED_INSUFFICIENT_STORAGE" in upper:
        return "Not enough free storage space in the Android Instance to install this App Package."
    if (
        "INSTALL_FAILED_UPDATE_INCOMPATIBLE" in upper
        or "INSTALL_PARSE_FAILED_INCONSISTENT" in upper
    ):
        return (
            "An existing version of this app is signed with a different key. Uninstall the "
            "existing app first, then retry."
        )
    if "INSTALL_FAILED_VERSION_DOWNGRADE" in upper:
        return (
            "A newer version of this app is already installed. Uninstall it first if you want "
            "to install an older version."
        )
    if "INSTALL_FAILED_OLDER_SDK" in upper or "INSTALL_FAILED_NEWER_SDK" in upper:
        return "This App Package requires a different Android version than this instance provides."
    if "INSTALL_FAILED_INVALID_APK" in upper or "INSTALL_PARSE_FAILED" in upper:
        return "The App Package appears to be corrupted or incomplete."
    if "DEVICE OFFLINE" in upper or "DEVICE NOT FOUND" in upper or "NO DEVICES/EMULATORS" in upper:
        return "The Android Instance is not connected over ADB. Wait for it to finish booting and retry."
    if "TIMED OUT" in upper:
        return "App Package installation timed out while communicating with the Android Instance."
    return text or "App Package installation failed."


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
    except TimeoutError as exc:
        raise PackageInstallError(
            format_adb_install_error("timed out"),
            f"Timed out after {int(timeout)}s installing {path.name}",
        ) from exc
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode != 0:
        raw = (stderr or stdout).decode(errors="replace").strip()
        friendly = format_adb_install_error(raw)
        raise SubprocessError(proc.returncode or 1, friendly.encode("utf-8"))
    return stdout.decode(errors="replace").strip()

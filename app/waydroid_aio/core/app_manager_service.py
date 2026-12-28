"""Headless ADB-backed Installed App Manager service (zero GTK)."""

from __future__ import annotations

import os
import re
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .adb_client import AdbClient
from .atomic_fs import atomic_write_text
from .host import bundled_tool_path

_PACKAGE_RE = re.compile(r"^[A-Za-z0-9_]+(\.[A-Za-z0-9_]+)+$")


def validate_package_name(package: str) -> str:
    pkg = (package or "").strip()
    if not _PACKAGE_RE.match(pkg):
        raise ValueError(f"Invalid Android package name: {package!r}")
    return pkg


@dataclass(frozen=True)
class InstalledApp:
    """One installed Android package inside an Android Instance."""

    package: str
    is_system: bool = False

    @property
    def display_name(self) -> str:
        tail = self.package.rsplit(".", 1)[-1]
        return tail.replace("_", " ").replace("-", " ").title() or self.package


class AppManagerService:
    """List, uninstall, clear data, and export desktop shortcuts for Android apps."""

    def __init__(self, serial: str, *, adb: Any | None = None) -> None:
        self.serial = serial
        self._adb = adb or AdbClient(serial=serial)

    async def list_apps(self, *, include_system: bool = False) -> list[InstalledApp]:
        """Return installed user apps (or all apps when `include_system=True`)."""
        user_raw = await self._adb.device_command(
            "shell", "pm", "list", "packages", "-3", timeout=20
        )
        user_pkgs = self._parse_package_list(user_raw)
        if not include_system:
            return [InstalledApp(package=p, is_system=False) for p in sorted(user_pkgs)]
        all_raw = await self._adb.device_command("shell", "pm", "list", "packages", timeout=20)
        all_pkgs = self._parse_package_list(all_raw)
        return [InstalledApp(package=p, is_system=(p not in user_pkgs)) for p in sorted(all_pkgs)]

    @staticmethod
    def _parse_package_list(raw: bytes | str) -> set[str]:
        text = raw.decode(errors="replace") if isinstance(raw, bytes) else str(raw)
        pkgs: set[str] = set()
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("package:"):
                pkg = line[len("package:") :].strip()
                if _PACKAGE_RE.match(pkg):
                    pkgs.add(pkg)
        return pkgs

    async def uninstall(self, package: str) -> None:
        pkg = validate_package_name(package)
        raw = await self._adb.device_command("shell", "pm", "uninstall", pkg, timeout=60)
        out = (raw.decode(errors="replace") if isinstance(raw, bytes) else str(raw)).strip()
        if "success" not in out.lower():
            raise RuntimeError(out or f"Failed to uninstall {pkg}")

    async def clear_data(self, package: str) -> None:
        pkg = validate_package_name(package)
        raw = await self._adb.device_command("shell", "pm", "clear", pkg, timeout=30)
        out = (raw.decode(errors="replace") if isinstance(raw, bytes) else str(raw)).strip()
        if "success" not in out.lower():
            raise RuntimeError(out or f"Failed to clear data for {pkg}")

    async def clear_cache(self, package: str) -> None:
        """Clear app cache directories without wiping login/user data."""
        pkg = validate_package_name(package)
        cmd = (
            f"rm -rf /data/user/0/{pkg}/cache/* /data/user/0/{pkg}/code_cache/* "
            f"/sdcard/Android/data/{pkg}/cache/*"
        )
        await self._adb.device_command("shell", "sh", "-c", cmd, timeout=30)

    async def force_stop(self, package: str) -> None:
        """Force-stop a running Android app."""
        pkg = validate_package_name(package)
        await self._adb.device_command("shell", "am", "force-stop", pkg, timeout=15)

    async def launch_app(self, package: str) -> None:
        pkg = validate_package_name(package)
        await self._adb.device_command(
            "shell",
            "monkey",
            "-p",
            pkg,
            "-c",
            "android.intent.category.LAUNCHER",
            "1",
            timeout=15,
        )

    @staticmethod
    def export_desktop_shortcut(
        package: str,
        *,
        instance_id: str,
        instance_name: str,
        desktop_dir: Path | None = None,
        app_label: str = "",
    ) -> Path:
        """Create a standard XDG `.desktop` launcher for an Android app in this instance."""
        pkg = validate_package_name(package)
        safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", instance_id.strip() or "default")
        if desktop_dir is not None:
            target_dir = desktop_dir
        else:
            xdg_data_home = os.environ.get("XDG_DATA_HOME", "").strip()
            if xdg_data_home:
                target_dir = Path(xdg_data_home) / "applications"
            else:
                target_dir = Path.home() / ".local" / "share" / "applications"
        target_dir.mkdir(parents=True, exist_ok=True)
        launcher_bin = bundled_tool_path("waydroid-aio")
        if launcher_bin:
            exec_cmd = (
                f"{shlex.quote(launcher_bin)} --emulator "
                f"--instance {shlex.quote(instance_id)} --package {shlex.quote(pkg)}"
            )
        else:
            exec_cmd = (
                f"{shlex.quote(sys.executable)} -m waydroid_aio.entrypoint "
                f"--emulator --instance {shlex.quote(instance_id)} --package {shlex.quote(pkg)}"
            )
        label = (app_label or InstalledApp(package=pkg).display_name).replace("\n", " ").strip()
        safe_inst_name = instance_name.replace("\n", " ").strip() or instance_id
        desktop_file = target_dir / f"waydroid-aio-{safe_id}-{pkg}.desktop"
        content = (
            "[Desktop Entry]\n"
            "Type=Application\n"
            f"Name={label} ({safe_inst_name})\n"
            f"Comment=Launch {pkg} in Android Instance {safe_inst_name}\n"
            f"Exec={exec_cmd}\n"
            "Icon=io.github.waydroid_aio.Desktop\n"
            "Terminal=false\n"
            "Categories=Game;Emulator;\n"
            f"X-Waydroid-AIO-Instance={instance_id}\n"
            f"X-Waydroid-AIO-Package={pkg}\n"
        )
        atomic_write_text(desktop_file, content, mode=0o755)
        return desktop_file

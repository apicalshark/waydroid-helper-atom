"""Headless ADB-backed two-way Android media file service (zero GTK)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import shlex

from .adb_client import AdbClient


@dataclass(frozen=True)
class MediaEntry:
    """One file or directory entry inside an Android media folder."""

    name: str
    path: str
    is_dir: bool
    size: int = 0


class MediaService:
    """Two-way media browser and transfer service over ADB."""

    def __init__(self, serial: str):
        self.serial = serial
        self._adb = AdbClient(serial=serial)

    async def list_dir(self, remote_dir: str) -> list[MediaEntry]:
        """List files and subdirectories in `remote_dir` on the Android guest."""
        quoted = shlex.quote(remote_dir)
        raw = await self._adb.device_command("shell", f"ls -la {quoted}", timeout=30)
        base = remote_dir.rstrip("/") or "/"
        entries: list[MediaEntry] = []
        for line in raw.decode(errors="replace").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("total "):
                continue
            parts = stripped.split(None, 7)
            if len(parts) < 8:
                continue
            perms = parts[0]
            name = parts[7]
            if name in (".", ".."):
                continue
            is_dir = perms.startswith("d")
            try:
                size = int(parts[4])
            except ValueError:
                size = 0
            full_path = f"{base}/{name}" if base != "/" else f"/{name}"
            entries.append(MediaEntry(name=name, path=full_path, is_dir=is_dir, size=size))
        return entries

    async def push(self, local_path: Path, remote_dir: str) -> None:
        """Push a local host file to `remote_dir` and notify Android MediaScanner."""
        remote_target = f"{remote_dir.rstrip('/')}/{local_path.name}"
        await self._adb.device_command("push", str(local_path), remote_target, timeout=180)
        await self._adb.device_command(
            "shell",
            "am",
            "broadcast",
            "-a",
            "android.intent.action.MEDIA_SCANNER_SCAN_FILE",
            "-d",
            shlex.quote(f"file://{remote_target}"),
            timeout=30,
        )

    async def pull(self, remote_path: str, local_dir: Path) -> Path:
        """Pull `remote_path` into `local_dir` and return the saved host path."""
        local_dir.mkdir(parents=True, exist_ok=True)
        name = Path(remote_path.rstrip("/")).name
        dest = local_dir / name
        await self._adb.device_command("pull", remote_path, str(dest), timeout=180)
        return dest

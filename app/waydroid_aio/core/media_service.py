"""Headless ADB-backed two-way Android media file service (zero GTK)."""

from __future__ import annotations

import shlex
from dataclasses import dataclass
from pathlib import Path

from .adb_client import AdbClient
from .log import logger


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
        """List files and subdirectories in `remote_dir` safely (preserving spaces/special chars)."""
        quoted = shlex.quote(remote_dir)
        # Emit tab-delimited "<type>\t<size>\t<name>" lines without splitting filenames on spaces.
        script = (
            f"d={quoted}; "
            'if [ ! -d "$d" ]; then exit 1; fi; '
            'for f in "$d"/* "$d"/.[!.]* "$d"/..?*; do '
            '[ -e "$f" ] || continue; '
            "n=${f##*/}; "
            'if [ -d "$f" ]; then t=d; s=0; '
            'else t=f; s=$(stat -c %s "$f" 2>/dev/null || wc -c < "$f" 2>/dev/null || echo 0); fi; '
            'printf "%s\\t%s\\t%s\\n" "$t" "$s" "$n"; '
            "done"
        )
        raw = await self._adb.device_command("shell", script, timeout=30)
        base = remote_dir.rstrip("/") or "/"
        entries: list[MediaEntry] = []
        for line in raw.decode(errors="replace").splitlines():
            if not line:
                continue
            parts = line.split("\t", 2)
            if len(parts) != 3:
                continue
            ftype, raw_size, name = parts
            if not name or name in (".", ".."):
                continue
            is_dir = ftype == "d"
            try:
                size = int(raw_size.strip())
            except ValueError:
                size = 0
            full_path = f"{base}/{name}" if base != "/" else f"/{name}"
            entries.append(MediaEntry(name=name, path=full_path, is_dir=is_dir, size=size))
        return entries

    async def push(self, local_path: Path, remote_dir: str) -> None:
        """Push a local host file to `remote_dir` and best-effort notify Android MediaScanner."""
        remote_target = f"{remote_dir.rstrip('/')}/{local_path.name}"
        await self._adb.device_command("push", str(local_path), remote_target, timeout=180)
        try:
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
        except Exception as exc:
            logger.warning("MediaScanner broadcast failed for %s: %s", remote_target, exc)

    async def pull(self, remote_path: str, local_dir: Path) -> Path:
        """Pull `remote_path` into `local_dir` and return the saved host path."""
        local_dir.mkdir(parents=True, exist_ok=True)
        name = Path(remote_path.rstrip("/")).name
        dest = local_dir / name
        await self._adb.device_command("pull", remote_path, str(dest), timeout=180)
        return dest

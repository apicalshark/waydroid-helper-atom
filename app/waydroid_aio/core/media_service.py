"""Headless ADB-backed two-way Android media file service (zero GTK)."""

from __future__ import annotations

import posixpath
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .adb_client import AdbClient
from .log import logger


@dataclass(frozen=True)
class MediaEntry:
    """One file or directory entry inside an Android media folder."""

    name: str
    path: str
    is_dir: bool
    size: int = 0


def _parse_list_dir_output(raw: bytes, remote_dir: str) -> list[MediaEntry]:
    """Parse batched `stat -L -c '%F\\t%s\\t%n'` or legacy `f/d\\t<size>\\t<name>` output."""
    base = remote_dir.rstrip("/") or "/"
    entries: list[MediaEntry] = []
    seen: set[str] = set()
    for line in raw.decode(errors="replace").splitlines():
        if not line:
            continue
        parts = line.split("\t", 2)
        if len(parts) != 3:
            continue
        ftype, raw_size, raw_name = parts
        name = posixpath.basename(raw_name.rstrip("/"))
        if not name or name in (".", "..") or name in seen:
            continue
        seen.add(name)
        ftype_lower = ftype.strip().lower()
        is_dir = ftype_lower == "d" or "directory" in ftype_lower
        if is_dir:
            size = 0
        else:
            try:
                size = int(raw_size.strip())
            except ValueError:
                size = 0
        full_path = f"{base}/{name}" if base != "/" else f"/{name}"
        entries.append(MediaEntry(name=name, path=full_path, is_dir=is_dir, size=size))
    return entries


def _normalize_sdcard_path(remote_path: str, *, allow_root: bool = True) -> str:
    """Validate that `remote_path` stays strictly inside `/sdcard`."""
    raw = (remote_path or "").strip()
    if not raw or "\x00" in raw:
        raise ValueError("Remote path cannot be empty.")
    norm = posixpath.normpath(raw)
    if norm == "/sdcard":
        if not allow_root:
            raise ValueError("Refusing destructive operation on /sdcard root.")
        return norm
    if not norm.startswith("/sdcard/"):
        raise ValueError(f"Remote path must stay inside /sdcard: {remote_path!r}")
    return norm


def _validate_entry_name(name: str) -> str:
    cleaned = (name or "").strip()
    if not cleaned or cleaned in (".", "..") or "/" in cleaned or "\x00" in cleaned:
        raise ValueError(f"Invalid file or folder name: {name!r}")
    return cleaned


class MediaService:
    """Two-way media browser and transfer service over ADB."""

    def __init__(self, serial: str, *, adb: Any | None = None):
        self.serial = serial
        self._adb: Any = adb if adb is not None else AdbClient(serial=serial)

    async def list_dir(self, remote_dir: str = "/sdcard") -> list[MediaEntry]:
        """List files and subdirectories in `remote_dir` with one batched `find`/`stat` call."""
        target = _normalize_sdcard_path(remote_dir, allow_root=True)
        quoted = shlex.quote(target)
        # Single batched Android toybox-compatible invocation: follows symlinks (`stat -L`),
        # preserves spaces/special chars via tab-delimited fields, and avoids per-file forks.
        script = (
            f"d={quoted}; "
            'if [ ! -d "$d" ]; then exit 1; fi; '
            "find -H \"$d\" -mindepth 1 -maxdepth 1 -exec stat -L -c '%F\t%s\t%n' {} + 2>/dev/null || true"
        )
        raw = await self._adb.device_command("shell", script, timeout=30)
        return _parse_list_dir_output(raw, target)

    async def search(self, query: str, root: str = "/sdcard") -> list[MediaEntry]:
        """Search files and directories under `root` whose names match `query` (case-insensitive)."""
        term = (query or "").strip()
        if not term:
            return await self.list_dir(root)
        target = _normalize_sdcard_path(root, allow_root=True)
        # Escape glob metacharacters so user search input is treated literally.
        escaped = "".join(f"\\{ch}" if ch in "*?[]\\" else ch for ch in term)
        pattern = shlex.quote(f"*{escaped}*")
        quoted = shlex.quote(target)
        script = (
            f"find -H {quoted} -mindepth 1 -maxdepth 4 -iname {pattern} "
            "-exec stat -L -c '%F\t%s\t%n' {} + 2>/dev/null | head -n 200"
        )
        raw = await self._adb.device_command("shell", script, timeout=30)
        entries: list[MediaEntry] = []
        seen: set[str] = set()
        for line in raw.decode(errors="replace").splitlines():
            parts = line.split("\t", 2)
            if len(parts) != 3:
                continue
            ftype, raw_size, full_path = parts
            full_path = full_path.strip()
            if not full_path or full_path in seen:
                continue
            seen.add(full_path)
            is_dir = "directory" in ftype.lower() or ftype.strip().lower() == "d"
            try:
                size = 0 if is_dir else int(raw_size.strip())
            except ValueError:
                size = 0
            entries.append(
                MediaEntry(
                    name=posixpath.basename(full_path.rstrip("/")) or full_path,
                    path=full_path,
                    is_dir=is_dir,
                    size=size,
                )
            )
        return entries

    async def mkdir(self, parent_dir: str, folder_name: str) -> str:
        """Create a new subdirectory inside `parent_dir`."""
        parent = _normalize_sdcard_path(parent_dir, allow_root=True)
        clean = _validate_entry_name(folder_name)
        target = _normalize_sdcard_path(f"{parent}/{clean}", allow_root=False)
        await self._adb.device_command("shell", f"mkdir -p -- {shlex.quote(target)}", timeout=15)
        return target

    async def rename(self, remote_path: str, new_name: str) -> str:
        """Rename a file or directory within its parent folder under `/sdcard`."""
        src = _normalize_sdcard_path(remote_path, allow_root=False)
        clean = _validate_entry_name(new_name)
        parent = posixpath.dirname(src)
        dst = _normalize_sdcard_path(f"{parent}/{clean}", allow_root=False)
        await self._adb.device_command(
            "shell", f"mv -- {shlex.quote(src)} {shlex.quote(dst)}", timeout=20
        )
        return dst

    async def delete(self, remote_path: str) -> None:
        """Delete a file or directory under `/sdcard` (never `/sdcard` itself)."""
        target = _normalize_sdcard_path(remote_path, allow_root=False)
        await self._adb.device_command("shell", f"rm -rf -- {shlex.quote(target)}", timeout=30)

    async def push(self, local_path: Path, remote_dir: str) -> None:
        """Push a local host file to `remote_dir` and best-effort notify Android MediaScanner."""
        target_dir = _normalize_sdcard_path(remote_dir, allow_root=True)
        remote_target = f"{target_dir.rstrip('/')}/{local_path.name}"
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
        target = _normalize_sdcard_path(remote_path, allow_root=False)
        local_dir.mkdir(parents=True, exist_ok=True)
        name = Path(target.rstrip("/")).name
        dest = local_dir / name
        await self._adb.device_command("pull", target, str(dest), timeout=180)
        return dest

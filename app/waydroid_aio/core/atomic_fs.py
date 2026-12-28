"""Atomic filesystem write and file-locking helpers (zero GTK/GLib)."""

from __future__ import annotations

import asyncio
import configparser
import contextlib
import fcntl
import io
import json
import os
import tempfile
import time
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import IO, Any, TypeVar
from weakref import WeakKeyDictionary

_T = TypeVar("_T")
_ASYNC_FILE_LOCKS: WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Lock]] = (
    WeakKeyDictionary()
)


def _fsync_dir(directory: Path) -> None:
    """Best-effort fsync of a directory to make renames crash-durable."""
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    try:
        fd = os.open(str(directory), flags)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


fsync_dir = _fsync_dir


def sibling_lock_path(path: Path) -> Path:
    """Return the advisory sibling lockfile path for `path`."""
    return path.parent / f".{path.name}.lock"


@contextlib.contextmanager
def file_lock(lock_path: Path) -> Iterator[None]:
    """Acquire an exclusive advisory `fcntl.flock` lock on `lock_path`."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass


@contextlib.contextmanager
def locked_update(path: Path, *, lock_path: Path | None = None) -> Iterator[None]:
    """Serialize a read-modify-write cycle on `path` using a sibling advisory lockfile."""
    with file_lock(lock_path or sibling_lock_path(path)):
        yield


@contextlib.asynccontextmanager
async def async_file_lock(lock_path: Path, *, poll_interval: float = 0.02) -> AsyncIterator[None]:
    """Non-blocking cross-process `fcntl.flock` serialized in-process by an `asyncio.Lock`."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    loop = asyncio.get_running_loop()
    loop_locks = _ASYNC_FILE_LOCKS.setdefault(loop, {})
    key = str(lock_path.resolve())
    inproc = loop_locks.setdefault(key, asyncio.Lock())
    async with inproc:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    await asyncio.sleep(poll_interval)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)


def locked_ini_update(
    path: Path,
    mutator: Callable[[configparser.ConfigParser], _T],
    *,
    lock_path: Path | None = None,
    case_sensitive: bool = True,
    mode: int | None = None,
) -> _T:
    """Atomically read-modify-write an INI file under a sibling advisory lock.

    Uses `ConfigParser(interpolation=None)` so raw `%` characters in Android properties
    or URLs never trigger interpolation errors.
    """
    with locked_update(path, lock_path=lock_path):
        parser = configparser.ConfigParser(interpolation=None)
        if case_sensitive:
            parser.optionxform = str  # type: ignore[assignment]
        if path.is_file():
            try:
                parser.read(path, encoding="utf-8")
            except configparser.Error:
                pass
        result = mutator(parser)
        buf = io.StringIO()
        parser.write(buf)
        atomic_write_text(path, buf.getvalue(), mode=mode)
        return result


@contextlib.contextmanager
def atomic_write_stream(path: Path, *, mode: int | None = None) -> Iterator[IO[bytes]]:
    """Yield a sibling temp binary stream, fsyncing and atomically replacing `path` on exit."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_name = fh.name
            yield fh
            fh.flush()
            os.fsync(fh.fileno())
        if mode is not None:
            os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
        tmp_name = None
        _fsync_dir(path.parent)
    finally:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def atomic_write_bytes(path: Path, data: bytes, *, mode: int | None = None) -> None:
    """Atomically write `data` to `path` using a sibling temp file, fsync, and os.replace."""
    with atomic_write_stream(path, mode=mode) as fh:
        fh.write(data)


def atomic_write_text(
    path: Path,
    text: str,
    *,
    encoding: str = "utf-8",
    mode: int | None = None,
) -> None:
    """Atomically write UTF-8 text to `path`."""
    atomic_write_bytes(path, text.encode(encoding), mode=mode)


def atomic_write_json(
    path: Path,
    payload: Any,
    *,
    indent: int = 2,
    ensure_ascii: bool = False,
    allow_nan: bool = True,
    mode: int | None = None,
) -> None:
    """Atomically serialize and write JSON to `path`."""
    rendered = (
        json.dumps(payload, indent=indent, ensure_ascii=ensure_ascii, allow_nan=allow_nan) + "\n"
    )
    atomic_write_text(path, rendered, mode=mode)


def atomic_copy_file(
    src: Path,
    dst: Path,
    *,
    mode: int | None = None,
    chunk_size: int = 256 * 1024,
) -> None:
    """Atomically copy `src` to `dst` using a sibling temp file, fsync, and os.replace."""
    with src.open("rb") as rfh, atomic_write_stream(dst, mode=mode) as wfh:
        while chunk := rfh.read(chunk_size):
            wfh.write(chunk)


def backup_corrupt_file(path: Path, *, suffix: str = "corrupt") -> Path | None:
    """Save a timestamped sibling backup of a corrupt file without raising on I/O errors."""
    if not path.is_file():
        return None
    ts = int(time.time())
    candidate = path.parent / f"{path.name}.{suffix}.{ts}"
    counter = 1
    while candidate.exists():
        candidate = path.parent / f"{path.name}.{suffix}.{ts}.{counter}"
        counter += 1
    try:
        atomic_copy_file(path, candidate)
        return candidate
    except OSError:
        return None

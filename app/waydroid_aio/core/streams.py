"""Bounded chunked async stream readers and subprocess pipe drainers (zero GTK/GLib)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

DEFAULT_CHUNK_SIZE = 65536
DEFAULT_LINE_MAX_BYTES = 2 * 1024 * 1024
DEFAULT_STREAM_MAX_BYTES = 8 * 1024 * 1024


class StreamLineTooLongError(ValueError):
    """Raised when a newline-delimited frame exceeds the configured byte ceiling."""


async def read_bounded_line(
    reader: asyncio.StreamReader,
    *,
    max_bytes: int = DEFAULT_LINE_MAX_BYTES,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
) -> bytes:
    """Read a single newline-terminated frame using chunked reads up to `max_bytes`.

    Unlike `StreamReader.readline()`, this does not fail on asyncio's default 64 KiB
    internal buffer limit when `max_bytes` is larger, and enforces an explicit ceiling.
    """
    if max_bytes <= 0:
        raise ValueError("max_bytes must be positive")
    buf = bytearray()
    step = max(1, min(chunk_size, max_bytes))
    while True:
        chunk = await reader.read(step)
        if not chunk:
            return bytes(buf)
        nl = chunk.find(b"\n")
        if nl != -1:
            part = chunk[: nl + 1]
            if len(buf) + len(part) > max_bytes:
                raise StreamLineTooLongError(
                    f"Stream line exceeded maximum allowed size ({max_bytes} bytes)"
                )
            buf.extend(part)
            return bytes(buf)
        if len(buf) + len(chunk) > max_bytes:
            raise StreamLineTooLongError(
                f"Stream line exceeded maximum allowed size ({max_bytes} bytes)"
            )
        buf.extend(chunk)


async def iter_bounded_lines(
    reader: asyncio.StreamReader,
    *,
    max_bytes: int = DEFAULT_LINE_MAX_BYTES,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    truncate: bool = True,
) -> AsyncIterator[bytes]:
    """Yield newline-delimited lines from `reader` with a hard per-line byte ceiling.

    When `truncate=True`, lines exceeding `max_bytes` are capped at `max_bytes` and
    remaining bytes up to the next newline are discarded so memory stays bounded and
    the pipe continues draining without stalling the writer.
    When `truncate=False`, `StreamLineTooLongError` is raised if a line exceeds `max_bytes`.
    """
    if max_bytes <= 0:
        raise ValueError("max_bytes must be positive")
    step = max(1, min(chunk_size, max_bytes))
    buf = bytearray()
    discarding = False

    while True:
        chunk = await reader.read(step)
        if not chunk:
            if buf:
                yield bytes(buf)
                buf.clear()
            return

        pos = 0
        n = len(chunk)
        while pos < n:
            nl = chunk.find(b"\n", pos)
            if discarding:
                if nl == -1:
                    pos = n
                else:
                    if buf:
                        buf.append(ord("\n"))
                        yield bytes(buf)
                        buf.clear()
                    discarding = False
                    pos = nl + 1
                continue

            if nl != -1:
                segment = chunk[pos : nl + 1]
                remaining = max_bytes - len(buf)
                if len(segment) > remaining:
                    if not truncate:
                        raise StreamLineTooLongError(
                            f"Stream line exceeded maximum allowed size ({max_bytes} bytes)"
                        )
                    buf.extend(segment[:remaining])
                    if not buf.endswith(b"\n"):
                        buf.append(ord("\n"))
                else:
                    buf.extend(segment)
                yield bytes(buf)
                buf.clear()
                pos = nl + 1
            else:
                segment = chunk[pos:]
                remaining = max_bytes - len(buf)
                if len(segment) > remaining:
                    if not truncate:
                        raise StreamLineTooLongError(
                            f"Stream line exceeded maximum allowed size ({max_bytes} bytes)"
                        )
                    buf.extend(segment[:remaining])
                    discarding = True
                else:
                    buf.extend(segment)
                pos = n


async def read_bounded_stream(
    reader: asyncio.StreamReader | None,
    *,
    max_bytes: int = DEFAULT_STREAM_MAX_BYTES,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
) -> bytes:
    """Drain `reader` to EOF while retaining at most `max_bytes` in memory."""
    if reader is None:
        return b""
    if max_bytes <= 0:
        raise ValueError("max_bytes must be positive")
    step = max(1, min(chunk_size, max_bytes))
    buf = bytearray()
    while True:
        chunk = await reader.read(step)
        if not chunk:
            break
        remaining = max_bytes - len(buf)
        if remaining > 0:
            buf.extend(chunk[:remaining])
    return bytes(buf)


async def communicate_bounded(
    process: asyncio.subprocess.Process,
    *,
    max_stdout_bytes: int = DEFAULT_STREAM_MAX_BYTES,
    max_stderr_bytes: int = DEFAULT_STREAM_MAX_BYTES,
    timeout: float | None = None,
) -> tuple[bytes, bytes]:
    """Concurrently drain stdout/stderr with byte ceilings and await process exit."""

    async def _run() -> tuple[bytes, bytes]:
        stdout, stderr, _rc = await asyncio.gather(
            read_bounded_stream(process.stdout, max_bytes=max_stdout_bytes),
            read_bounded_stream(process.stderr, max_bytes=max_stderr_bytes),
            process.wait(),
        )
        return stdout, stderr

    if timeout is None:
        return await _run()
    return await asyncio.wait_for(_run(), timeout=timeout)

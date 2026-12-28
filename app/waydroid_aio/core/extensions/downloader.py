"""Streaming async downloader with checksum-verified source caching (zero GTK/GLib)."""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import os
import re
import shutil
import threading
import urllib.request
import uuid
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlparse

try:
    import httpx
except ImportError:  # pragma: no cover - stdlib fallback when httpx is absent
    httpx = None  # type: ignore[assignment]

from ..atomic_fs import atomic_copy_file, fsync_dir
from ..http_transport import create_https_async_client, open_https_url, validate_https_url
from ..log import logger
from .models import ExtensionCancelledError, Release, SourceSpec
from .repository import (
    HOOKS_FILENAME,
    NO_CACHE_HEADERS,
    ExtensionRepository,
)

ProgressCallback = Callable[[str, int, int], None]
CHUNK_SIZE = 64 * 1024
_WRITE_BATCH_BYTES = 1024 * 1024
_FICLONE = 0x40049409
_HEX_RE = re.compile(r"^[0-9a-f]+$")


def compute_file_hash(file_path: Path, algorithm: str) -> str:
    hasher = hashlib.new(algorithm)
    with file_path.open("rb") as fh:
        while chunk := fh.read(CHUNK_SIZE):
            hasher.update(chunk)
    return hasher.hexdigest()


async def verify_checksum(
    file_path: Path,
    sha256: str | None = None,
    md5: str | None = None,
) -> bool:
    if not file_path.is_file():
        return False
    loop = asyncio.get_running_loop()
    if sha256:
        actual = await loop.run_in_executor(None, compute_file_hash, file_path, "sha256")
        return actual.lower() == sha256.strip().lower()
    if md5:
        actual = await loop.run_in_executor(None, compute_file_hash, file_path, "md5")
        return actual.lower() == md5.strip().lower()
    return True


def _safe_join(root: Path, rel_path: str) -> Path:
    base = root.resolve()
    candidate = (base / rel_path).resolve()
    if candidate == base or not candidate.is_relative_to(base):
        raise ValueError(f"Unsafe relative path: {rel_path}")
    return candidate


def _stage_cached_file(src: Path, dest: Path) -> None:
    """Place a verified cached source into startdir via CoW reflink or copy (never hard-link)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        with src.open("rb") as src_fh, dest.open("wb") as dst_fh:
            fcntl.ioctl(dst_fh.fileno(), _FICLONE, src_fh.fileno())
        return
    except OSError:
        dest.unlink(missing_ok=True)

    atomic_copy_file(src, dest)


def _urllib_download_file(
    url: str,
    part_path: Path,
    *,
    sha256: str | None,
    md5: str | None,
    label: str,
    on_progress: ProgressCallback | None,
    loop: asyncio.AbstractEventLoop | None = None,
    timeout: float = 60.0,
) -> None:
    validate_https_url(url)
    req = urllib.request.Request(url, headers=NO_CACHE_HEADERS)
    sha_hasher = hashlib.sha256() if sha256 else None
    md5_hasher = hashlib.md5() if (not sha256 and md5) else None
    downloaded = 0
    cancel_err: list[BaseException] = []
    cancel_event = threading.Event()

    def _emit_progress(done: int, total: int) -> None:
        if on_progress is None:
            return
        if loop is not None and loop.is_running():

            def _run_cb() -> None:
                try:
                    on_progress(label, done, total)
                except ExtensionCancelledError as exc:
                    cancel_err.append(exc)
                    cancel_event.set()

            loop.call_soon_threadsafe(_run_cb)
        else:
            on_progress(label, done, total)

    with open_https_url(req, timeout=timeout) as resp:
        total = int(resp.headers.get("Content-Length") or 0)
        with part_path.open("wb") as fh:
            while True:
                if cancel_event.is_set():
                    raise cancel_err[0] if cancel_err else ExtensionCancelledError("Cancelled")
                chunk = resp.read(CHUNK_SIZE)
                if not chunk:
                    break
                fh.write(chunk)
                downloaded += len(chunk)
                if sha_hasher:
                    sha_hasher.update(chunk)
                if md5_hasher:
                    md5_hasher.update(chunk)
                _emit_progress(downloaded, total)
            fh.flush()
            os.fsync(fh.fileno())

    if cancel_event.is_set():
        raise cancel_err[0] if cancel_err else ExtensionCancelledError("Cancelled")
    if downloaded == 0:
        raise ValueError(f"Downloaded file is empty: {url}")
    if sha_hasher and sha256 and sha_hasher.hexdigest().lower() != sha256.strip().lower():
        raise ValueError(
            f"SHA-256 mismatch for {label}: expected {sha256}, got {sha_hasher.hexdigest()}"
        )
    if md5_hasher and md5 and md5_hasher.hexdigest().lower() != md5.strip().lower():
        raise ValueError(f"MD5 mismatch for {label}: expected {md5}, got {md5_hasher.hexdigest()}")


class ExtensionDownloader:
    """Stages fresh release recipes in startdir and caches only checksum-verified sources."""

    def __init__(self, cache_dir: str | Path, repository: ExtensionRepository) -> None:
        self.cache_root = Path(cache_dir) / "extensions_v2"
        self.sources_dir = self.cache_root / "sources"
        self.repository = repository

    def source_cache_path(self, source: SourceSpec) -> Path | None:
        """Return a content-addressed cache path for sources with a declared checksum."""
        if source.sha256:
            digest = source.sha256.strip().lower()
            if not _HEX_RE.fullmatch(digest):
                raise ValueError(f"Invalid SHA-256 checksum for {source.filename}: {source.sha256}")
            return self.sources_dir / f"sha256-{digest}"
        if source.md5:
            digest = source.md5.strip().lower()
            if not _HEX_RE.fullmatch(digest):
                raise ValueError(f"Invalid MD5 checksum for {source.filename}: {source.md5}")
            return self.sources_dir / f"md5-{digest}"
        return None

    def clear_cache_sync(self) -> int:
        """Remove cached extension archives and return total bytes reclaimed."""
        if not self.sources_dir.is_dir():
            return 0
        freed = 0
        for entry in list(self.sources_dir.iterdir()):
            try:
                if entry.is_symlink() or entry.is_file():
                    if not entry.is_symlink():
                        freed += entry.stat().st_size
                    entry.unlink(missing_ok=True)
                elif entry.is_dir():
                    for root, _dirs, files in os.walk(entry, followlinks=False):
                        for fname in files:
                            p = Path(root) / fname
                            if not p.is_symlink():
                                freed += p.stat().st_size
                    shutil.rmtree(entry, ignore_errors=True)
            except OSError:
                continue
        return freed

    async def clear_cache(self) -> int:
        """Asynchronously clear cached extension archives and return reclaimed bytes."""
        return await asyncio.to_thread(self.clear_cache_sync)

    async def download_url(
        self,
        client: object | None,
        url: str,
        dest_path: Path,
        sha256: str | None = None,
        md5: str | None = None,
        retries: int = 3,
        delay: float = 2.0,
        display_name: str | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> Path:
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        label = display_name or dest_path.name
        parsed = urlparse(url)

        if parsed.scheme == "file":
            src_file = self.repository.resolve_local_catalog_file(url)
            if not src_file.is_file():
                raise FileNotFoundError(f"Local source not found: {src_file}")
            if not await verify_checksum(src_file, sha256=sha256, md5=md5):
                raise ValueError(f"Checksum mismatch for {label}")
            await asyncio.to_thread(atomic_copy_file, src_file, dest_path)
            size = dest_path.stat().st_size
            if on_progress:
                on_progress(label, size, size)
            return dest_path

        if parsed.scheme != "https" or not parsed.netloc:
            raise ValueError(f"Refusing non-HTTPS extension download URL: {url!r}")
        if not sha256 or not _HEX_RE.fullmatch(sha256.strip().lower()) or len(sha256.strip()) != 64:
            raise ValueError(
                f"Remote extension download for {label!r} requires a valid SHA-256 checksum"
            )

        loop = asyncio.get_running_loop()
        last_err: Exception | None = None
        for attempt in range(1, retries + 1):
            part_path = dest_path.with_name(
                f".{dest_path.name}.{os.getpid()}.{uuid.uuid4().hex}.part"
            )
            try:
                if client is not None and httpx is not None:
                    sha_hasher = hashlib.sha256() if sha256 else None
                    md5_hasher = hashlib.md5() if (not sha256 and md5) else None
                    downloaded = 0

                    def _flush_batch(
                        fh_obj: object,
                        batch_bytes: bytes,
                        _sha: object = sha_hasher,
                        _md5: object = md5_hasher,
                    ) -> None:
                        fh_obj.write(batch_bytes)  # type: ignore[attr-defined]
                        if _sha is not None:
                            _sha.update(batch_bytes)  # type: ignore[attr-defined]
                        if _md5 is not None:
                            _md5.update(batch_bytes)  # type: ignore[attr-defined]

                    def _finalize_fh(fh_obj: object) -> None:
                        fh_obj.flush()  # type: ignore[attr-defined]
                        os.fsync(fh_obj.fileno())  # type: ignore[attr-defined]
                        fh_obj.close()  # type: ignore[attr-defined]

                    async with client.stream("GET", url, headers=NO_CACHE_HEADERS) as response:  # type: ignore[attr-defined]
                        response.raise_for_status()
                        total = int(response.headers.get("Content-Length") or 0)
                        fh = await asyncio.to_thread(part_path.open, "wb")
                        pending = bytearray()
                        try:
                            async for chunk in response.aiter_bytes(CHUNK_SIZE):
                                pending.extend(chunk)
                                downloaded += len(chunk)
                                if len(pending) >= _WRITE_BATCH_BYTES:
                                    batch = bytes(pending)
                                    pending.clear()
                                    await asyncio.to_thread(_flush_batch, fh, batch)
                                if on_progress:
                                    on_progress(label, downloaded, total)
                            if pending:
                                batch = bytes(pending)
                                pending.clear()
                                await asyncio.to_thread(_flush_batch, fh, batch)
                            await asyncio.to_thread(_finalize_fh, fh)
                        except BaseException:
                            await asyncio.to_thread(fh.close)
                            raise

                    if downloaded == 0:
                        raise ValueError(f"Downloaded file is empty: {url}")
                    if (
                        sha_hasher
                        and sha256
                        and sha_hasher.hexdigest().lower() != sha256.strip().lower()
                    ):
                        raise ValueError(
                            f"SHA-256 mismatch for {label}: "
                            f"expected {sha256}, got {sha_hasher.hexdigest()}"
                        )
                    if md5_hasher and md5 and md5_hasher.hexdigest().lower() != md5.strip().lower():
                        raise ValueError(
                            f"MD5 mismatch for {label}: "
                            f"expected {md5}, got {md5_hasher.hexdigest()}"
                        )
                else:
                    await asyncio.to_thread(
                        _urllib_download_file,
                        url,
                        part_path,
                        sha256=sha256,
                        md5=md5,
                        label=label,
                        on_progress=on_progress,
                        loop=loop,
                    )

                def _commit_part(_part: Path = part_path) -> None:
                    os.replace(_part, dest_path)
                    fsync_dir(dest_path.parent)

                await asyncio.to_thread(_commit_part)
                logger.info("Downloaded and verified %s -> %s", label, dest_path)
                return dest_path
            except (ExtensionCancelledError, asyncio.CancelledError):
                await asyncio.to_thread(part_path.unlink, True)
                raise
            except Exception as exc:
                last_err = exc
                await asyncio.to_thread(part_path.unlink, True)
                if attempt < retries:
                    logger.warning(
                        "Download attempt %d/%d failed for %s: %s. Retrying in %ss...",
                        attempt,
                        retries,
                        url,
                        exc,
                        delay,
                    )
                    await asyncio.sleep(delay)

        raise RuntimeError(f"Failed to download {url} after {retries} attempts: {last_err}")

    async def download_release(
        self,
        extension_id: str,
        release: Release,
        host_arch: str,
        startdir: Path,
        on_progress: ProgressCallback | None = None,
    ) -> None:
        sources: list[SourceSpec] = release.sources_for_arch(host_arch)
        if (release.sources or not release.files) and not sources:
            raise ValueError(
                f"Release {extension_id}@{release.id} has no download sources for arch '{host_arch}'"
            )

        async def _run_downloads(client: object | None) -> None:
            for fname in release.files:
                if fname == HOOKS_FILENAME:
                    continue
                url = self.repository.resolve_remote_url(f"{release.path}/{fname}")
                await self.download_url(
                    client,
                    url,
                    _safe_join(startdir, fname),
                    sha256=release.file_hashes.get(fname),
                    display_name=fname,
                )

            for src in sources:
                dest = _safe_join(startdir, src.filename)
                cached = self.source_cache_path(src)
                if cached is None:
                    await self.download_url(
                        client,
                        src.url,
                        dest,
                        display_name=src.filename,
                        on_progress=on_progress,
                    )
                    continue

                if await verify_checksum(cached, sha256=src.sha256, md5=src.md5):
                    logger.info("Using verified cached source %s for %s", cached, src.filename)
                    if on_progress:
                        size = cached.stat().st_size
                        on_progress(src.filename, size, size)
                else:
                    await self.download_url(
                        client,
                        src.url,
                        cached,
                        sha256=src.sha256,
                        md5=src.md5,
                        display_name=src.filename,
                        on_progress=on_progress,
                    )
                await asyncio.to_thread(_stage_cached_file, cached, dest)

        if httpx is not None:
            async with create_https_async_client(timeout=60.0) as client:
                await _run_downloads(client)
        else:
            await _run_downloads(None)

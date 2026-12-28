"""Catalog fetching/caching and local installed extension database (zero GTK/GLib)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import tempfile
import urllib.error
import urllib.request
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

try:
    import httpx
except ImportError:  # pragma: no cover - stdlib fallback when httpx is absent
    httpx = None  # type: ignore[assignment]

from ..atomic_fs import (
    async_file_lock,
    atomic_write_json,
    backup_corrupt_file,
    file_lock,
    fsync_dir,
)
from ..http_transport import create_https_async_client, open_https_url, validate_https_url
from ..instance_store import resolve_aio_home
from ..log import logger
from .models import Catalog, HooksSpec, InstalledPackage, Release, validate_safe_identifier

DEFAULT_REMOTE_BASE = "https://raw.githubusercontent.com/waydroid-helper/extension-catalog/main/"
HOOKS_FILENAME = "hooks.yaml"
NO_CACHE_HEADERS = {"Cache-Control": "no-cache", "Pragma": "no-cache"}
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _parse_yaml(contents: str) -> Any:
    try:
        import yaml
    except ImportError as exc:
        raise RuntimeError("PyYAML is required to parse extension hooks.yaml") from exc
    return yaml.safe_load(contents)


def _urllib_get_text(url: str, timeout: float) -> tuple[int, str]:
    status, body = _urllib_get_bytes(url, timeout)
    return status, body.decode("utf-8", errors="replace")


def _urllib_get_bytes(url: str, timeout: float) -> tuple[int, bytes]:
    validate_https_url(url)
    req = urllib.request.Request(url, headers=NO_CACHE_HEADERS)
    try:
        with open_https_url(req, timeout=timeout) as resp:
            return int(resp.status), resp.read()
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read()


class ExtensionRepository:
    """Manages the v2 catalog index cache and per-instance installed extension records."""

    def __init__(
        self,
        storage_dir: str | Path | None = None,
        remote_base: str | None = None,
    ) -> None:
        self.storage_dir = Path(storage_dir or resolve_aio_home() / "extensions")
        raw_remote = (
            remote_base or os.environ.get("WAYDROID_EXTENSIONS_REMOTE") or DEFAULT_REMOTE_BASE
        )
        parsed_base = urlparse(raw_remote)
        if parsed_base.scheme == "https" and parsed_base.netloc:
            self.local_catalog_root: Path | None = None
        elif parsed_base.scheme == "file" and parsed_base.path:
            self.local_catalog_root = Path(unquote(parsed_base.path)).expanduser().resolve()
        else:
            raise ValueError(
                f"Extension catalog remote_base must use https:// or file://, got: {raw_remote!r}"
            )
        self.remote_base = raw_remote if raw_remote.endswith("/") else f"{raw_remote}/"
        self.index_cache_path = self.storage_dir / "extension-catalog.json"
        self.local_v2_dir = self.storage_dir / "local_v2"
        self.legacy_local_dir = self.storage_dir / "local"

    def resolve_local_catalog_file(self, url: str) -> Path:
        """Resolve a `file://` URL strictly within the configured local catalog directory."""
        if self.local_catalog_root is None:
            raise ValueError(f"file:// URLs are not permitted for remote catalog: {url!r}")
        parsed = urlparse(url)
        if parsed.scheme != "file":
            raise ValueError(f"Expected file:// URL, got: {url!r}")
        candidate = Path(unquote(parsed.path)).expanduser().resolve()
        if not candidate.is_relative_to(self.local_catalog_root):
            raise ValueError(
                f"Local catalog path {candidate} escapes catalog root {self.local_catalog_root}"
            )
        return candidate

    def resolve_remote_url(self, rel_path: str) -> str:
        clean = rel_path.lstrip("/")
        if ".." in Path(clean).parts:
            raise ValueError(f"Unsafe relative catalog path: {rel_path!r}")
        return f"{self.remote_base}{clean}"

    async def load_or_fetch_index(self) -> Catalog:
        cached = await self.load_cached_index()
        if cached is not None:
            return cached
        return await self.fetch_remote_index()

    async def fetch_remote_index(self, timeout: float = 30.0) -> Catalog:
        url = self.resolve_remote_url("index.json")
        parsed = urlparse(url)
        if parsed.scheme == "file":
            local_file = self.resolve_local_catalog_file(url)
            raw_text = await asyncio.to_thread(local_file.read_text, encoding="utf-8")
            data = json.loads(raw_text)
        elif parsed.scheme != "https":
            raise ValueError(f"Refusing non-HTTPS extension catalog URL: {url!r}")
        elif httpx is not None:
            async with create_https_async_client(timeout=timeout) as client:
                response = await client.get(url, headers=NO_CACHE_HEADERS)
                response.raise_for_status()
                data = response.json()
        else:
            status, body = await asyncio.to_thread(_urllib_get_text, url, timeout)
            if status >= 400:
                raise RuntimeError(f"HTTP {status} fetching {url}")
            data = json.loads(body)

        catalog = Catalog.from_dict(data)
        if parsed.scheme != "file":
            try:
                await self.save_cached_index(data)
            except Exception as exc:
                logger.warning("Failed to cache v2 index %s: %s", self.index_cache_path, exc)
        return catalog

    async def save_cached_index(self, raw_data: dict[str, Any]) -> None:
        await asyncio.to_thread(atomic_write_json, self.index_cache_path, raw_data)

    async def load_cached_index(self) -> Catalog | None:
        if urlparse(self.remote_base).scheme == "file":
            return None
        try:
            raw_text = await asyncio.to_thread(self.index_cache_path.read_text, encoding="utf-8")
            data = json.loads(raw_text)
            return Catalog.from_dict(data)
        except FileNotFoundError:
            return None
        except Exception as exc:
            backup = await asyncio.to_thread(backup_corrupt_file, self.index_cache_path)
            logger.warning(
                "Failed to read cached v2 index %s (%s); backup=%s",
                self.index_cache_path,
                exc,
                backup,
            )
            return None

    async def fetch_release_hooks(self, release: Release, timeout: float = 30.0) -> HooksSpec:
        url = self.resolve_remote_url(f"{release.path}/{HOOKS_FILENAME}")
        parsed = urlparse(url)
        expected_hash = release.file_hashes.get(HOOKS_FILENAME)
        if parsed.scheme == "file":
            local_file = self.resolve_local_catalog_file(url)
            try:
                raw_bytes = await asyncio.to_thread(local_file.read_bytes)
            except FileNotFoundError:
                if HOOKS_FILENAME in release.files or expected_hash:
                    raise
                return HooksSpec()
            if expected_hash is not None:
                expected_clean = expected_hash.strip().lower()
                if not _SHA256_RE.fullmatch(expected_clean):
                    raise ValueError(
                        f"Invalid SHA-256 digest for {HOOKS_FILENAME} in release {release.id}: {expected_hash!r}"
                    )
                actual = hashlib.sha256(raw_bytes).hexdigest().lower()
                if actual != expected_clean:
                    raise ValueError(
                        f"SHA-256 mismatch for {url}: expected {expected_clean}, got {actual}"
                    )
            contents = raw_bytes.decode("utf-8", errors="replace")
        elif parsed.scheme != "https":
            raise ValueError(f"Refusing non-HTTPS hooks URL: {url!r}")
        else:
            if httpx is not None:
                async with create_https_async_client(timeout=timeout) as client:
                    response = await client.get(url, headers=NO_CACHE_HEADERS)
                    if (
                        response.status_code == 404
                        and HOOKS_FILENAME not in release.files
                        and not expected_hash
                    ):
                        return HooksSpec()
                    response.raise_for_status()
                    raw_bytes = response.content
            else:
                status, raw_bytes = await asyncio.to_thread(_urllib_get_bytes, url, timeout)
                if status == 404 and HOOKS_FILENAME not in release.files and not expected_hash:
                    return HooksSpec()
                if status >= 400:
                    raise RuntimeError(f"HTTP {status} fetching {url}")
            if not expected_hash or not _SHA256_RE.fullmatch(expected_hash.strip().lower()):
                raise ValueError(
                    f"Remote {HOOKS_FILENAME} for release {release.id} requires a valid SHA-256 digest in file_hashes"
                )
            expected_clean = expected_hash.strip().lower()
            actual = hashlib.sha256(raw_bytes).hexdigest().lower()
            if actual != expected_clean:
                raise ValueError(
                    f"SHA-256 mismatch for {url}: expected {expected_clean}, got {actual}"
                )
            contents = raw_bytes.decode("utf-8", errors="replace")

        hooks = _parse_yaml(contents)
        if hooks is not None and not isinstance(hooks, dict):
            raise ValueError(f"{url} must contain a mapping of hooks")
        return HooksSpec.from_dict(hooks)

    async def is_installed(self, extension_id: str) -> bool:
        catalog = await self.load_cached_index() or Catalog.empty()
        return extension_id in await self.load_installed(catalog)

    async def load_installed(self, catalog: Catalog) -> dict[str, InstalledPackage]:
        def _load_sync() -> dict[str, InstalledPackage]:
            installed: dict[str, InstalledPackage] = {}

            if self.local_v2_dir.is_dir():
                for entry in sorted(self.local_v2_dir.iterdir()):
                    record_path = entry / "record.json"
                    if not entry.is_dir() or not record_path.is_file():
                        continue
                    try:
                        data = json.loads(record_path.read_text(encoding="utf-8"))
                        pkg = InstalledPackage.from_dict(data)
                        installed[pkg.extension_id] = pkg
                    except Exception as exc:
                        backup = backup_corrupt_file(record_path)
                        logger.warning(
                            "Skipping corrupted v2 installed record %s (%s); backup=%s",
                            record_path,
                            exc,
                            backup,
                        )

            if self.legacy_local_dir.is_dir():
                for entry in sorted(self.legacy_local_dir.iterdir()):
                    desc_path = entry / "desc"
                    if not entry.is_dir() or not desc_path.is_file():
                        continue
                    try:
                        desc_data = json.loads(desc_path.read_text(encoding="utf-8"))
                        legacy_hooks: dict[str, Any] | None = None
                        install_file = entry / "install"
                        if install_file.is_file():
                            legacy_hooks = (
                                _parse_yaml(install_file.read_text(encoding="utf-8")) or {}
                            )
                        pkg = InstalledPackage.from_legacy_desc(
                            desc=desc_data,
                            legacy_dir_name=entry.name,
                            catalog=catalog,
                            legacy_hooks_raw=legacy_hooks,
                        )
                        if pkg.extension_id not in installed:
                            installed[pkg.extension_id] = pkg
                    except Exception as exc:
                        backup = backup_corrupt_file(desc_path)
                        logger.warning(
                            "Skipping unreadable legacy record %s (%s); backup=%s",
                            desc_path,
                            exc,
                            backup,
                        )

            return installed

        return await asyncio.to_thread(_load_sync)

    @staticmethod
    def _jailed_record_dir(base: Path, name: str, label: str) -> Path:
        validate_safe_identifier(name, label)
        base_resolved = base.resolve()
        candidate = (base_resolved / name).resolve()
        if candidate == base_resolved or not candidate.is_relative_to(base_resolved):
            raise ValueError(f"{label} escapes {base_resolved}: {name!r}")
        return candidate

    @contextmanager
    def installed_transaction(
        self, new: InstalledPackage | None, removed: list[InstalledPackage]
    ) -> Iterator[Callable[[], None]]:
        """Keep previous records until both the bridge transaction and local write succeed."""
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        with file_lock(self.storage_dir / ".installed.lock"):
            self.local_v2_dir.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=self.storage_dir, prefix=".ext-records-") as tmp:
                staging = Path(tmp)
                old_dirs: dict[Path, Path] = {}
                records = [*removed, new] if new else removed
                for record in records:
                    paths = [
                        self._jailed_record_dir(
                            self.local_v2_dir, record.extension_id, "extension_id"
                        )
                    ]
                    if record.legacy_dir_name:
                        paths.append(
                            self._jailed_record_dir(
                                self.legacy_local_dir, record.legacy_dir_name, "legacy_dir_name"
                            )
                        )
                    for path in paths:
                        if path.is_dir() and path not in old_dirs:
                            old_dirs[path] = staging / str(len(old_dirs))

                pending = staging / "new"
                if new:
                    pending.mkdir()
                    atomic_write_json(pending / "record.json", new.to_dict())
                    dest_new = self._jailed_record_dir(
                        self.local_v2_dir, new.extension_id, "extension_id"
                    )
                else:
                    dest_new = None

                published: Path | None = None

                def _fsync_record_dirs() -> None:
                    fsync_dir(self.local_v2_dir)
                    if self.legacy_local_dir.is_dir():
                        fsync_dir(self.legacy_local_dir)

                def commit() -> None:
                    nonlocal published
                    for old, backup in old_dirs.items():
                        old.rename(backup)
                    if new and dest_new is not None:
                        pending.rename(dest_new)
                        published = dest_new
                    _fsync_record_dirs()

                try:
                    yield commit
                except BaseException:
                    if published is not None:
                        published.rename(pending)
                    for old, backup in reversed(old_dirs.items()):
                        if backup.exists():
                            backup.rename(old)
                    _fsync_record_dirs()
                    raise

    @asynccontextmanager
    async def async_installed_transaction(
        self, new: InstalledPackage | None, removed: list[InstalledPackage]
    ) -> AsyncIterator[Callable[[], Awaitable[None]]]:
        """Async transaction manager using non-blocking flock and worker-thread disk I/O."""
        await asyncio.to_thread(self.storage_dir.mkdir, parents=True, exist_ok=True)
        async with async_file_lock(self.storage_dir / ".installed.lock"):
            await asyncio.to_thread(self.local_v2_dir.mkdir, parents=True, exist_ok=True)
            staging_str = await asyncio.to_thread(
                tempfile.mkdtemp, dir=str(self.storage_dir), prefix=".ext-records-"
            )
            staging = Path(staging_str)
            old_dirs: dict[Path, Path] = {}
            pending = staging / "new"
            dest_new: Path | None = None
            published: Path | None = None

            def _stage() -> Path | None:
                records = [*removed, new] if new else removed
                for record in records:
                    paths = [
                        self._jailed_record_dir(
                            self.local_v2_dir, record.extension_id, "extension_id"
                        )
                    ]
                    if record.legacy_dir_name:
                        paths.append(
                            self._jailed_record_dir(
                                self.legacy_local_dir, record.legacy_dir_name, "legacy_dir_name"
                            )
                        )
                    for path in paths:
                        if path.is_dir() and path not in old_dirs:
                            old_dirs[path] = staging / str(len(old_dirs))
                if new:
                    pending.mkdir()
                    atomic_write_json(pending / "record.json", new.to_dict())
                    return self._jailed_record_dir(
                        self.local_v2_dir, new.extension_id, "extension_id"
                    )
                return None

            def _fsync_record_dirs() -> None:
                fsync_dir(self.local_v2_dir)
                if self.legacy_local_dir.is_dir():
                    fsync_dir(self.legacy_local_dir)

            def _commit_sync() -> None:
                nonlocal published
                for old, backup in old_dirs.items():
                    old.rename(backup)
                if new and dest_new is not None:
                    pending.rename(dest_new)
                    published = dest_new
                _fsync_record_dirs()

            def _rollback_sync() -> None:
                if published is not None and published.exists():
                    published.rename(pending)
                for old, backup in reversed(old_dirs.items()):
                    if backup.exists():
                        backup.rename(old)
                _fsync_record_dirs()

            async def commit() -> None:
                await asyncio.to_thread(_commit_sync)

            try:
                dest_new = await asyncio.to_thread(_stage)
                yield commit
            except BaseException:
                await asyncio.to_thread(_rollback_sync)
                raise
            finally:
                await asyncio.to_thread(shutil.rmtree, staging, True)

    async def save_installed(self, record: InstalledPackage) -> None:
        async with self.async_installed_transaction(record, []) as commit:
            await commit()

    async def delete_installed(self, record: InstalledPackage) -> None:
        async with self.async_installed_transaction(None, [record]) as commit:
            await commit()

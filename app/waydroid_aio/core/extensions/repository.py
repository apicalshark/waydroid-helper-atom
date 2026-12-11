"""Catalog fetching/caching and local installed extension database (zero GTK/GLib)."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

try:
    import httpx
except ImportError:  # pragma: no cover - stdlib fallback when httpx is absent
    httpx = None  # type: ignore[assignment]

from ..host import host_data_dir
from ..log import logger
from .models import Catalog, HooksSpec, InstalledPackage, Release

DEFAULT_REMOTE_BASE = "https://raw.githubusercontent.com/waydroid-helper/extension-catalog/main/"
HOOKS_FILENAME = "hooks.yaml"
NO_CACHE_HEADERS = {"Cache-Control": "no-cache", "Pragma": "no-cache"}


def _parse_yaml(contents: str) -> Any:
    try:
        import yaml
    except ImportError as exc:
        raise RuntimeError("PyYAML is required to parse extension hooks.yaml") from exc
    return yaml.safe_load(contents)


def _urllib_get_text(url: str, timeout: float) -> tuple[int, str]:
    req = urllib.request.Request(url, headers=NO_CACHE_HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read().decode("utf-8", errors="replace")


class ExtensionRepository:
    """Manages the v2 catalog index cache and per-instance installed extension records."""

    def __init__(
        self,
        storage_dir: str | Path | None = None,
        remote_base: str | None = None,
    ) -> None:
        self.storage_dir = Path(storage_dir or host_data_dir() / "waydroid-aio" / "extensions")
        raw_remote = (
            remote_base
            or os.environ.get("WAYDROID_EXTENSIONS_REMOTE")
            or DEFAULT_REMOTE_BASE
        )
        self.remote_base = raw_remote if raw_remote.endswith("/") else f"{raw_remote}/"
        self.index_cache_path = self.storage_dir / "extension-catalog.json"
        self.local_v2_dir = self.storage_dir / "local_v2"
        self.legacy_local_dir = self.storage_dir / "local"

    def resolve_remote_url(self, rel_path: str) -> str:
        return f"{self.remote_base}{rel_path.lstrip('/')}"

    async def load_or_fetch_index(self) -> Catalog:
        cached = await self.load_cached_index()
        if cached is not None:
            return cached
        return await self.fetch_remote_index()

    async def fetch_remote_index(self, timeout: float = 30.0) -> Catalog:
        url = self.resolve_remote_url("index.json")
        parsed = urlparse(url)
        if parsed.scheme == "file":
            local_file = Path(unquote(parsed.path))
            raw_text = await asyncio.to_thread(local_file.read_text, encoding="utf-8")
            data = json.loads(raw_text)
        elif httpx is not None:
            async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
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
        def _write() -> None:
            self.storage_dir.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=self.storage_dir, prefix=".catalog-") as tmp:
                tmp_path = Path(tmp) / self.index_cache_path.name
                tmp_path.write_text(
                    json.dumps(raw_data, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                tmp_path.replace(self.index_cache_path)

        await asyncio.to_thread(_write)

    async def load_cached_index(self) -> Catalog | None:
        if urlparse(self.remote_base).scheme == "file":
            return None
        try:
            raw_text = await asyncio.to_thread(
                self.index_cache_path.read_text, encoding="utf-8"
            )
            data = json.loads(raw_text)
            return Catalog.from_dict(data)
        except FileNotFoundError:
            return None
        except Exception as exc:
            logger.warning("Failed to read cached v2 index %s: %s", self.index_cache_path, exc)
            return None

    async def fetch_release_hooks(self, release: Release, timeout: float = 30.0) -> HooksSpec:
        url = self.resolve_remote_url(f"{release.path}/{HOOKS_FILENAME}")
        parsed = urlparse(url)
        if parsed.scheme == "file":
            try:
                contents = await asyncio.to_thread(
                    Path(unquote(parsed.path)).read_text, encoding="utf-8"
                )
            except FileNotFoundError:
                if HOOKS_FILENAME in release.files:
                    raise
                return HooksSpec()
        elif httpx is not None:
            async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
                response = await client.get(url, headers=NO_CACHE_HEADERS)
                if response.status_code == 404 and HOOKS_FILENAME not in release.files:
                    return HooksSpec()
                response.raise_for_status()
                contents = response.text
        else:
            status, body = await asyncio.to_thread(_urllib_get_text, url, timeout)
            if status == 404 and HOOKS_FILENAME not in release.files:
                return HooksSpec()
            if status >= 400:
                raise RuntimeError(f"HTTP {status} fetching {url}")
            contents = body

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
                        logger.warning(
                            "Skipping corrupted v2 installed record %s: %s", record_path, exc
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
                            legacy_hooks = _parse_yaml(
                                install_file.read_text(encoding="utf-8")
                            ) or {}
                        pkg = InstalledPackage.from_legacy_desc(
                            desc=desc_data,
                            legacy_dir_name=entry.name,
                            catalog=catalog,
                            legacy_hooks_raw=legacy_hooks,
                        )
                        if pkg.extension_id not in installed:
                            installed[pkg.extension_id] = pkg
                    except Exception as exc:
                        logger.warning(
                            "Skipping unreadable legacy record %s: %s", desc_path, exc
                        )

            return installed

        return await asyncio.to_thread(_load_sync)

    @contextmanager
    def installed_transaction(
        self, new: InstalledPackage | None, removed: list[InstalledPackage]
    ) -> Iterator[Callable[[], None]]:
        """Keep previous records until both the bridge transaction and local write succeed."""
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=self.storage_dir, prefix=".ext-records-") as tmp:
            staging = Path(tmp)
            old_dirs: dict[Path, Path] = {}
            records = [*removed, new] if new else removed
            for record in records:
                paths = [self.local_v2_dir / record.extension_id]
                if record.legacy_dir_name:
                    paths.append(self.legacy_local_dir / record.legacy_dir_name)
                for path in paths:
                    if path.is_dir() and path not in old_dirs:
                        old_dirs[path] = staging / str(len(old_dirs))

            pending = staging / "new"
            if new:
                pending.mkdir()
                (pending / "record.json").write_text(
                    json.dumps(new.to_dict(), ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                self.local_v2_dir.mkdir(exist_ok=True)

            published: Path | None = None

            def commit() -> None:
                nonlocal published
                for old, backup in old_dirs.items():
                    old.rename(backup)
                if new:
                    dest = self.local_v2_dir / new.extension_id
                    pending.rename(dest)
                    published = dest

            try:
                yield commit
            except BaseException:
                if published is not None:
                    published.rename(pending)
                for old, backup in reversed(old_dirs.items()):
                    if backup.exists():
                        backup.rename(old)
                raise

    async def save_installed(self, record: InstalledPackage) -> None:
        with self.installed_transaction(record, []) as commit:
            commit()

    async def delete_installed(self, record: InstalledPackage) -> None:
        with self.installed_transaction(None, [record]) as commit:
            commit()

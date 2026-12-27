"""Unprivileged Base Image Pool download, verification, and import service (zero GTK/GLib)."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .atomic_fs import atomic_write_json

SYSTEM_OTA_TEMPLATE = "https://ota.waydro.id/system/lineage/waydroid_{arch}/{system_type}.json"
VENDOR_OTA_TEMPLATE = "https://ota.waydro.id/vendor/waydroid_{arch}/MAINLINE.json"
_ANDROID_SPARSE_MAGIC = b"\x3a\xff\x26\xed"
_EXT_SUPERBLOCK_MAGIC = b"\x53\xef"
_EXT_SUPERBLOCK_OFFSET = 1024 + 56
_CHUNK_SIZE = 256 * 1024


class BaseImageError(RuntimeError):
    """Raised when downloading, verifying, or importing Android base images fails."""


class BaseImageCancelledError(BaseImageError):
    """Raised when a base image download or import is cancelled by the user."""


@dataclass(frozen=True)
class ImageProgress:
    phase: str
    fraction: float
    message: str


@dataclass(frozen=True)
class OtaEntry:
    url: str
    sha256: str
    filename: str
    size: int = 0
    version: str = ""
    datetime: int = 0


def detect_waydroid_arch(machine: str | None = None) -> str:
    """Map host CPU architecture to Waydroid OTA architecture name."""
    raw = (machine or platform.machine()).lower()
    if raw in ("x86_64", "amd64"):
        return "x86_64"
    if raw in ("aarch64", "arm64"):
        return "arm64"
    if raw in ("armv7l", "armv8l", "armhf", "arm"):
        return "arm"
    if raw in ("i386", "i686", "x86"):
        return "x86"
    raise BaseImageError(f"Unsupported host architecture for Waydroid images: {raw}")


def _validate_https_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise BaseImageError(f"Refusing non-HTTPS image URL: {url}")
    return url


class _HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject any HTTP redirect that downgrades from HTTPS to a non-HTTPS URL."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        _validate_https_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_DEFAULT_URLOPEN = urllib.request.urlopen
_HTTPS_OPENER = urllib.request.build_opener(_HttpsOnlyRedirectHandler)


def _open_https_url(req: urllib.request.Request, *, timeout: float) -> Any:
    """Open an HTTPS request, rejecting any non-HTTPS redirects or final URLs."""
    _validate_https_url(req.full_url)
    if urllib.request.urlopen is not _DEFAULT_URLOPEN:
        resp = urllib.request.urlopen(req, timeout=timeout)
    else:
        resp = _HTTPS_OPENER.open(req, timeout=timeout)
    geturl = getattr(resp, "geturl", None)
    if callable(geturl):
        final_url = geturl()
        if final_url:
            try:
                _validate_https_url(str(final_url))
            except BaseImageError:
                resp.close()
                raise
    return resp


def validate_image_file(path: Path, *, check_magic: bool = False) -> None:
    """Validate that an Android image file exists, is non-empty, and optionally matches disk magic."""
    if not path.is_file():
        raise BaseImageError(f"Image file does not exist: {path}")
    size = path.stat().st_size
    if size <= 0:
        raise BaseImageError(f"Image file is empty: {path}")
    if check_magic:
        with path.open("rb") as fh:
            head = fh.read(_EXT_SUPERBLOCK_OFFSET + 2)
        is_sparse = head[:4] == _ANDROID_SPARSE_MAGIC
        is_ext = (
            len(head) >= _EXT_SUPERBLOCK_OFFSET + 2
            and head[_EXT_SUPERBLOCK_OFFSET : _EXT_SUPERBLOCK_OFFSET + 2] == _EXT_SUPERBLOCK_MAGIC
        )
        if not (is_sparse or is_ext):
            raise BaseImageError(
                f"File does not appear to be a valid Android ext4/sparse image: {path.name}"
            )


def detect_images_in_folder(folder: Path) -> tuple[Path, Path] | None:
    """Return `(system.img, vendor.img)` if both exist as non-empty files in `folder`."""
    if not folder.is_dir():
        return None
    sys_img = folder / "system.img"
    vnd_img = folder / "vendor.img"
    if (
        sys_img.is_file()
        and vnd_img.is_file()
        and sys_img.stat().st_size > 0
        and vnd_img.stat().st_size > 0
    ):
        return sys_img, vnd_img
    return None


class BaseImageService:
    """Headless, unprivileged downloader and local importer for Android Base Image Pools."""

    def __init__(
        self,
        *,
        system_ota_url: str | None = None,
        vendor_ota_url: str | None = None,
        arch: str | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.arch = arch or detect_waydroid_arch()
        self.system_ota_url = system_ota_url
        self.vendor_ota_url = vendor_ota_url
        self.timeout = timeout

    def _ota_urls(self, system_type: str) -> tuple[str, str]:
        variant = system_type.strip().upper()
        if variant not in ("GAPPS", "VANILLA"):
            raise BaseImageError(f"Unsupported Android image variant: {system_type}")
        sys_url = self.system_ota_url or SYSTEM_OTA_TEMPLATE.format(
            arch=self.arch, system_type=variant
        )
        vnd_url = self.vendor_ota_url or VENDOR_OTA_TEMPLATE.format(arch=self.arch)
        return _validate_https_url(sys_url), _validate_https_url(vnd_url)

    def _fetch_ota_entry(self, url: str) -> OtaEntry:
        _validate_https_url(url)
        req = urllib.request.Request(url, headers={"User-Agent": "WaydroidAIO/1.0"})
        try:
            with _open_https_url(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except BaseImageError:
            raise
        except Exception as exc:
            raise BaseImageError(f"Failed to fetch OTA manifest {url}: {exc}") from exc

        entries = data.get("response") if isinstance(data, dict) else None
        if not isinstance(entries, list) or not entries:
            raise BaseImageError(f"OTA manifest {url} returned no image entries.")
        latest = entries[0]
        dl_url = _validate_https_url(str(latest.get("url") or ""))
        sha256 = str(latest.get("id") or "").strip().lower()
        if len(sha256) != 64 or any(c not in "0123456789abcdef" for c in sha256):
            raise BaseImageError(f"OTA manifest {url} is missing a valid SHA-256 checksum.")
        return OtaEntry(
            url=dl_url,
            sha256=sha256,
            filename=str(latest.get("filename") or "image.zip"),
            size=int(latest.get("size") or 0),
            version=str(latest.get("version") or ""),
            datetime=int(latest.get("datetime") or 0),
        )

    def _download_verified_zip(
        self,
        entry: OtaEntry,
        dest_zip: Path,
        *,
        label: str,
        base_fraction: float,
        span_fraction: float,
        progress_cb: Callable[[ImageProgress], None] | None,
        log_cb: Callable[[str], None] | None,
        cancel_event: threading.Event | None,
    ) -> None:
        if log_cb:
            log_cb(f"Downloading {label}: {entry.filename}\n")
        req = urllib.request.Request(entry.url, headers={"User-Agent": "WaydroidAIO/1.0"})
        hasher = hashlib.sha256()
        downloaded = 0
        try:
            with (
                _open_https_url(req, timeout=self.timeout) as resp,
                dest_zip.open("wb") as fh,
            ):
                total = entry.size or int(resp.headers.get("Content-Length") or 0)
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise BaseImageCancelledError("Image download cancelled.")
                    chunk = resp.read(_CHUNK_SIZE)
                    if not chunk:
                        break
                    fh.write(chunk)
                    hasher.update(chunk)
                    downloaded += len(chunk)
                    if progress_cb and total > 0:
                        frac = base_fraction + span_fraction * min(1.0, downloaded / total)
                        mb_done = downloaded / (1024 * 1024)
                        mb_total = total / (1024 * 1024)
                        progress_cb(
                            ImageProgress(
                                phase="download",
                                fraction=frac,
                                message=f"Downloading {label} ({mb_done:.0f} / {mb_total:.0f} MiB)…",
                            )
                        )
        except BaseImageError:
            raise
        except Exception as exc:
            raise BaseImageError(f"Failed downloading {label}: {exc}") from exc

        actual = hasher.hexdigest().lower()
        if actual != entry.sha256:
            raise BaseImageError(
                f"SHA-256 checksum mismatch for {label}: expected {entry.sha256}, got {actual}"
            )
        if log_cb:
            log_cb(f"Verified SHA-256 for {label} ({actual[:12]}…)\n")

    @staticmethod
    def _extract_img_from_zip(
        zip_path: Path,
        expected_name: str,
        dest_img: Path,
        *,
        cancel_event: threading.Event | None = None,
    ) -> None:
        with zipfile.ZipFile(zip_path, "r") as zf:
            target_info: zipfile.ZipInfo | None = None
            for info in zf.infolist():
                if info.is_dir():
                    continue
                member_name = Path(info.filename).name
                if ".." in Path(info.filename).parts or Path(info.filename).is_absolute():
                    raise BaseImageError(f"Unsafe archive path in {zip_path.name}: {info.filename}")
                if member_name == expected_name:
                    target_info = info
                    break
            if target_info is None:
                raise BaseImageError(f"{expected_name} not found inside {zip_path.name}")
            with zf.open(target_info, "r") as src, dest_img.open("wb") as dst:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise BaseImageCancelledError("Image extraction cancelled.")
                    chunk = src.read(_CHUNK_SIZE)
                    if not chunk:
                        break
                    dst.write(chunk)
                dst.flush()
                os.fsync(dst.fileno())

    def download_images(
        self,
        system_type: str,
        target_dir: Path,
        *,
        progress_cb: Callable[[ImageProgress], None] | None = None,
        log_cb: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
        check_magic: bool = False,
    ) -> dict[str, object]:
        """Download, SHA-256 verify, extract, and atomically install system.img and vendor.img."""
        variant = system_type.strip().upper()
        sys_ota_url, vnd_ota_url = self._ota_urls(variant)
        target_dir = target_dir.expanduser().resolve()
        target_dir.mkdir(parents=True, exist_ok=True)

        if progress_cb:
            progress_cb(ImageProgress("manifest", 0.02, f"Fetching {variant} OTA metadata…"))
        if log_cb:
            log_cb(f"Fetching OTA manifests for {variant} ({self.arch})…\n")

        sys_entry = self._fetch_ota_entry(sys_ota_url)
        vnd_entry = self._fetch_ota_entry(vnd_ota_url)

        staging = Path(tempfile.mkdtemp(prefix=".staging-images-", dir=str(target_dir)))
        try:
            sys_zip = staging / "system.zip"
            vnd_zip = staging / "vendor.zip"
            self._download_verified_zip(
                sys_entry,
                sys_zip,
                label="system image",
                base_fraction=0.05,
                span_fraction=0.55,
                progress_cb=progress_cb,
                log_cb=log_cb,
                cancel_event=cancel_event,
            )
            self._download_verified_zip(
                vnd_entry,
                vnd_zip,
                label="vendor image",
                base_fraction=0.60,
                span_fraction=0.20,
                progress_cb=progress_cb,
                log_cb=log_cb,
                cancel_event=cancel_event,
            )

            if progress_cb:
                progress_cb(ImageProgress("extract", 0.82, "Extracting system.img…"))
            if log_cb:
                log_cb("Extracting system.img and vendor.img…\n")
            staged_sys = staging / "system.img"
            staged_vnd = staging / "vendor.img"
            self._extract_img_from_zip(sys_zip, "system.img", staged_sys, cancel_event=cancel_event)
            if progress_cb:
                progress_cb(ImageProgress("extract", 0.90, "Extracting vendor.img…"))
            self._extract_img_from_zip(vnd_zip, "vendor.img", staged_vnd, cancel_event=cancel_event)

            validate_image_file(staged_sys, check_magic=check_magic)
            validate_image_file(staged_vnd, check_magic=check_magic)

            if progress_cb:
                progress_cb(ImageProgress("commit", 0.96, "Installing images into pool…"))
            os.replace(staged_sys, target_dir / "system.img")
            os.replace(staged_vnd, target_dir / "vendor.img")
            meta: dict[str, object] = {
                "system_type": variant,
                "arch": self.arch,
                "system_sha256": sys_entry.sha256,
                "vendor_sha256": vnd_entry.sha256,
                "system_version": sys_entry.version,
                "vendor_version": vnd_entry.version,
                "updated_at": time.time(),
            }
            atomic_write_json(target_dir / "image-meta.json", meta)
            if progress_cb:
                progress_cb(ImageProgress("done", 1.0, f"{variant} images ready."))
            if log_cb:
                log_cb(f"Installed {variant} images into {target_dir}\n")
            return meta
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def import_local_images(
        self,
        system_path: Path,
        vendor_path: Path,
        target_dir: Path,
        *,
        progress_cb: Callable[[ImageProgress], None] | None = None,
        cancel_event: threading.Event | None = None,
        check_magic: bool = False,
    ) -> dict[str, object]:
        """Stage, validate, and atomically import local `system.img` and `vendor.img`."""
        system_path = system_path.expanduser().resolve()
        vendor_path = vendor_path.expanduser().resolve()
        validate_image_file(system_path, check_magic=check_magic)
        validate_image_file(vendor_path, check_magic=check_magic)

        target_dir = target_dir.expanduser().resolve()
        target_dir.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=".staging-import-", dir=str(target_dir)))
        try:
            for idx, (src, name) in enumerate(
                ((system_path, "system.img"), (vendor_path, "vendor.img"))
            ):
                if cancel_event is not None and cancel_event.is_set():
                    raise BaseImageCancelledError("Image import cancelled.")
                if progress_cb:
                    progress_cb(ImageProgress("copy", 0.1 + idx * 0.4, f"Copying {name}…"))
                dst = staging / name
                with src.open("rb") as rfh, dst.open("wb") as wfh:
                    while True:
                        if cancel_event is not None and cancel_event.is_set():
                            raise BaseImageCancelledError("Image import cancelled.")
                        buf = rfh.read(_CHUNK_SIZE)
                        if not buf:
                            break
                        wfh.write(buf)
                    wfh.flush()
                    os.fsync(wfh.fileno())
                validate_image_file(dst, check_magic=check_magic)

            os.replace(staging / "system.img", target_dir / "system.img")
            os.replace(staging / "vendor.img", target_dir / "vendor.img")
            meta: dict[str, object] = {
                "system_type": "CUSTOM",
                "imported_from": [str(system_path), str(vendor_path)],
                "updated_at": time.time(),
            }
            atomic_write_json(target_dir / "image-meta.json", meta)
            if progress_cb:
                progress_cb(ImageProgress("done", 1.0, "Local images imported."))
            return meta
        finally:
            shutil.rmtree(staging, ignore_errors=True)

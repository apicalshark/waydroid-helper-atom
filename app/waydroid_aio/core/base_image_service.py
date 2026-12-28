"""Unprivileged Base Image Pool download, verification, and import service (zero GTK/GLib)."""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import os
import platform
import secrets
import shutil
import tempfile
import threading
import time
import urllib.request
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .atomic_fs import atomic_write_json, atomic_write_stream, file_lock, fsync_dir
from .http_transport import (
    HttpsOnlyRedirectHandler,
    open_https_url,
    validate_https_url,
)

SYSTEM_OTA_TEMPLATE = "https://ota.waydro.id/system/lineage/waydroid_{arch}/{system_type}.json"
VENDOR_OTA_TEMPLATE = "https://ota.waydro.id/vendor/waydroid_{arch}/MAINLINE.json"
_ANDROID_SPARSE_MAGIC = b"\x3a\xff\x26\xed"
_EXT_SUPERBLOCK_MAGIC = b"\x53\xef"
_EXT_SUPERBLOCK_OFFSET = 1024 + 56
_CHUNK_SIZE = 256 * 1024
_PROGRESS_MIN_INTERVAL_S = 0.1
_LINK_NAMES = ("current", "system.img", "vendor.img", "image-meta.json")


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
    return validate_https_url(url, error_cls=BaseImageError)


class _HttpsOnlyRedirectHandler(HttpsOnlyRedirectHandler):
    """Reject any HTTP redirect that downgrades from HTTPS to a non-HTTPS URL."""

    error_cls = BaseImageError


def _open_https_url(req: urllib.request.Request, *, timeout: float) -> Any:
    """Open an HTTPS request, rejecting any non-HTTPS redirects or final URLs."""
    return open_https_url(req, timeout=timeout, error_cls=BaseImageError)


def _atomic_symlink(target: str, link_path: Path) -> None:
    """Atomically create or replace a symlink at `link_path` pointing to `target`."""
    tmp_link = link_path.parent / f".{link_path.name}.{os.getpid()}.{secrets.token_hex(4)}.lnk"
    try:
        os.symlink(target, tmp_link)
        os.replace(tmp_link, link_path)
    except BaseException:
        try:
            tmp_link.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _commit_generation(
    target_dir: Path,
    staged_sys: Path,
    staged_vnd: Path,
    meta: dict[str, object],
) -> Path:
    """Atomically publish system.img, vendor.img, and image-meta.json via a generation dir."""
    target_dir.mkdir(parents=True, exist_ok=True)
    with file_lock(target_dir / ".pool.lock"):
        gen_name = f".gen-{int(time.time())}-{os.getpid()}-{secrets.token_hex(4)}"
        gen_dir = target_dir / gen_name
        gen_dir.mkdir(parents=True, exist_ok=False)

        prev_links: dict[str, str | None] = {}
        for name in _LINK_NAMES:
            p = target_dir / name
            if p.is_symlink():
                prev_links[name] = os.readlink(p)
            else:
                prev_links[name] = None

        swapped: list[str] = []
        try:
            os.replace(staged_sys, gen_dir / "system.img")
            os.replace(staged_vnd, gen_dir / "vendor.img")
            atomic_write_json(gen_dir / "image-meta.json", meta)
            fsync_dir(gen_dir)

            for name, target in (
                ("current", gen_name),
                ("system.img", "current/system.img"),
                ("vendor.img", "current/vendor.img"),
                ("image-meta.json", "current/image-meta.json"),
            ):
                _atomic_symlink(target, target_dir / name)
                swapped.append(name)
            fsync_dir(target_dir)
        except BaseException:
            # Roll back any symlinks we replaced to their prior targets.
            for name in reversed(swapped):
                prev_target = prev_links.get(name)
                link_path = target_dir / name
                try:
                    if prev_target is not None:
                        _atomic_symlink(prev_target, link_path)
                    elif link_path.is_symlink():
                        link_path.unlink(missing_ok=True)
                except OSError:
                    pass
            fsync_dir(target_dir)
            shutil.rmtree(gen_dir, ignore_errors=True)
            raise

        # Prune superseded generation directories best-effort.
        for child in target_dir.iterdir():
            if child.name.startswith(".gen-") and child.name != gen_name and child.is_dir():
                shutil.rmtree(child, ignore_errors=True)

        return gen_dir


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

    def _ota_urls(
        self,
        system_type: str,
        *,
        system_ota_url: str | None = None,
        vendor_ota_url: str | None = None,
    ) -> tuple[str, str]:
        variant = system_type.strip().upper()
        if variant not in ("GAPPS", "VANILLA"):
            raise BaseImageError(f"Unsupported Android image variant: {system_type}")
        sys_url = (
            (system_ota_url or "").strip()
            or self.system_ota_url
            or SYSTEM_OTA_TEMPLATE.format(arch=self.arch, system_type=variant)
        )
        vnd_url = (
            (vendor_ota_url or "").strip()
            or self.vendor_ota_url
            or VENDOR_OTA_TEMPLATE.format(arch=self.arch)
        )
        return _validate_https_url(sys_url), _validate_https_url(vnd_url)

    def fetch_manifest_entries(self, url: str) -> list[OtaEntry]:
        """Fetch and validate all OTA entries from an HTTPS manifest URL."""
        _validate_https_url(url)
        req = urllib.request.Request(url, headers={"User-Agent": "WaydroidAIO/1.0"})
        try:
            with _open_https_url(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except BaseImageError:
            raise
        except Exception as exc:
            raise BaseImageError(f"Failed to fetch OTA manifest {url}: {exc}") from exc

        entries_raw = data.get("response") if isinstance(data, dict) else None
        if not isinstance(entries_raw, list) or not entries_raw:
            raise BaseImageError(f"OTA manifest {url} returned no image entries.")

        parsed: list[OtaEntry] = []
        for item in entries_raw:
            if not isinstance(item, dict):
                continue
            dl_url = _validate_https_url(str(item.get("url") or ""))
            sha256 = str(item.get("id") or "").strip().lower()
            if len(sha256) != 64 or any(c not in "0123456789abcdef" for c in sha256):
                raise BaseImageError(f"OTA manifest {url} is missing a valid SHA-256 checksum.")
            parsed.append(
                OtaEntry(
                    url=dl_url,
                    sha256=sha256,
                    filename=str(item.get("filename") or "image.zip"),
                    size=int(item.get("size") or 0),
                    version=str(item.get("version") or ""),
                    datetime=int(item.get("datetime") or 0),
                )
            )
        if not parsed:
            raise BaseImageError(f"OTA manifest {url} returned no valid image entries.")
        return parsed

    def fetch_manifest_versions(
        self,
        system_type: str,
        *,
        system_ota_url: str | None = None,
        vendor_ota_url: str | None = None,
    ) -> tuple[list[OtaEntry], list[OtaEntry]]:
        """Concurrently fetch available system and vendor manifest entries."""
        sys_url, vnd_url = self._ota_urls(
            system_type, system_ota_url=system_ota_url, vendor_ota_url=vendor_ota_url
        )
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            sys_fut = pool.submit(self.fetch_manifest_entries, sys_url)
            vnd_fut = pool.submit(self.fetch_manifest_entries, vnd_url)
            return sys_fut.result(), vnd_fut.result()

    def _fetch_ota_entry(self, url: str, *, version: str | None = None) -> OtaEntry:
        entries = self.fetch_manifest_entries(url)
        if version and version.strip() and version.strip().lower() != "latest":
            wanted = version.strip()
            for entry in entries:
                if entry.version == wanted or entry.filename == wanted:
                    return entry
            raise BaseImageError(f"Requested version '{wanted}' not found in OTA manifest {url}.")
        return entries[0]

    @staticmethod
    def _hash_existing_file(path: Path) -> tuple[hashlib._Hash, int]:
        hasher = hashlib.sha256()
        total = 0
        with path.open("rb") as fh:
            while True:
                chunk = fh.read(_CHUNK_SIZE)
                if not chunk:
                    break
                hasher.update(chunk)
                total += len(chunk)
        return hasher, total

    @staticmethod
    def _check_free_disk_space(target_dir: Path, required_bytes: int, label: str) -> None:
        if required_bytes <= 0:
            return
        try:
            free = shutil.disk_usage(target_dir).free
        except OSError:
            return
        if free < required_bytes:
            need_mb = required_bytes / (1024 * 1024)
            free_mb = free / (1024 * 1024)
            raise BaseImageError(
                f"Not enough free disk space for {label}: need at least {need_mb:.0f} MiB, "
                f"only {free_mb:.0f} MiB available in {target_dir}."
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
        resume_part_path: Path | None = None,
    ) -> None:
        part_path = resume_part_path or dest_zip.with_suffix(dest_zip.suffix + ".part")
        part_path.parent.mkdir(parents=True, exist_ok=True)
        part_lock = part_path.with_name(f"{part_path.name}.lock")

        with file_lock(part_lock):
            existing_size = part_path.stat().st_size if part_path.is_file() else 0
            if entry.size > 0 and existing_size > entry.size:
                part_path.unlink(missing_ok=True)
                existing_size = 0

            # If a full `.part` file already exists from a prior interrupted run, verify it directly.
            if entry.size > 0 and existing_size == entry.size:
                existing_hasher, _ = self._hash_existing_file(part_path)
                if existing_hasher.hexdigest().lower() == entry.sha256:
                    if log_cb:
                        log_cb(f"Resumed completed {label} from cache ({entry.sha256[:12]}…)\n")
                    os.replace(part_path, dest_zip)
                    return
                part_path.unlink(missing_ok=True)
                existing_size = 0

            remaining_estimate = max(0, entry.size - existing_size) if entry.size > 0 else 0
            self._check_free_disk_space(part_path.parent, remaining_estimate, label)

            headers = {"User-Agent": "WaydroidAIO/1.0"}
            if existing_size > 0:
                headers["Range"] = f"bytes={existing_size}-"
                if log_cb:
                    log_cb(
                        f"Resuming {label}: {entry.filename} from {existing_size / (1024 * 1024):.1f} MiB\n"
                    )
            elif log_cb:
                log_cb(f"Downloading {label}: {entry.filename}\n")

            req = urllib.request.Request(entry.url, headers=headers)
            last_progress_ts = 0.0
            try:
                with _open_https_url(req, timeout=self.timeout) as resp:
                    status = getattr(resp, "status", None) or getattr(resp, "code", 200)
                    if existing_size > 0 and status == 206:
                        hasher, downloaded = self._hash_existing_file(part_path)
                        open_mode = "ab"
                        content_len = int(resp.headers.get("Content-Length") or 0)
                        total = entry.size or (downloaded + content_len if content_len > 0 else 0)
                    else:
                        if existing_size > 0:
                            part_path.unlink(missing_ok=True)
                        hasher = hashlib.sha256()
                        downloaded = 0
                        open_mode = "wb"
                        total = entry.size or int(resp.headers.get("Content-Length") or 0)
                        if total > 0:
                            self._check_free_disk_space(part_path.parent, total, label)

                    with part_path.open(open_mode) as fh:
                        while True:
                            if cancel_event is not None and cancel_event.is_set():
                                fh.flush()
                                raise BaseImageCancelledError("Image download cancelled.")
                            chunk = resp.read(_CHUNK_SIZE)
                            if not chunk:
                                break
                            fh.write(chunk)
                            hasher.update(chunk)
                            downloaded += len(chunk)
                            if progress_cb and total > 0:
                                now = time.monotonic()
                                done = downloaded >= total
                                if done or (now - last_progress_ts) >= _PROGRESS_MIN_INTERVAL_S:
                                    last_progress_ts = now
                                    frac = base_fraction + span_fraction * min(
                                        1.0, downloaded / total
                                    )
                                    mb_done = downloaded / (1024 * 1024)
                                    mb_total = total / (1024 * 1024)
                                    progress_cb(
                                        ImageProgress(
                                            phase="download",
                                            fraction=frac,
                                            message=f"Downloading {label} ({mb_done:.0f} / {mb_total:.0f} MiB)…",
                                        )
                                    )
                        fh.flush()
                        os.fsync(fh.fileno())
            except BaseImageError:
                raise
            except Exception as exc:
                raise BaseImageError(f"Failed downloading {label}: {exc}") from exc

            actual = hasher.hexdigest().lower()
            if actual != entry.sha256:
                part_path.unlink(missing_ok=True)
                raise BaseImageError(
                    f"SHA-256 checksum mismatch for {label}: expected {entry.sha256}, got {actual}"
                )
            os.replace(part_path, dest_zip)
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
            with zf.open(target_info, "r") as src, atomic_write_stream(dest_img) as dst:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise BaseImageCancelledError("Image extraction cancelled.")
                    chunk = src.read(_CHUNK_SIZE)
                    if not chunk:
                        break
                    dst.write(chunk)

    def download_images(
        self,
        system_type: str,
        target_dir: Path,
        *,
        progress_cb: Callable[[ImageProgress], None] | None = None,
        log_cb: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
        check_magic: bool = False,
        system_ota_url: str | None = None,
        vendor_ota_url: str | None = None,
        system_version: str | None = None,
        vendor_version: str | None = None,
    ) -> dict[str, object]:
        """Concurrently download, SHA-256 verify, extract, and atomically commit system/vendor images."""
        variant = system_type.strip().upper()
        sys_ota_url, vnd_ota_url = self._ota_urls(
            variant, system_ota_url=system_ota_url, vendor_ota_url=vendor_ota_url
        )
        target_dir = target_dir.expanduser().resolve()
        target_dir.mkdir(parents=True, exist_ok=True)

        state_lock = threading.Lock()
        part_progress: dict[str, float] = {"system": 0.0, "vendor": 0.0}
        last_emit_ts = 0.0
        last_emit_phase = ""
        worker_cancel = threading.Event()
        resume_dir = target_dir / ".downloads"
        resume_dir.mkdir(parents=True, exist_ok=True)

        class _CombinedCancel:
            def is_set(self) -> bool:
                return worker_cancel.is_set() or (
                    cancel_event is not None and cancel_event.is_set()
                )

            def set(self) -> None:
                worker_cancel.set()

        combined_cancel: Any = _CombinedCancel()

        def emit_log(msg: str) -> None:
            if log_cb:
                with state_lock:
                    log_cb(msg)

        def emit_progress(part: str, frac_part: float, phase: str, message: str) -> None:
            nonlocal last_emit_ts, last_emit_phase
            if not progress_cb:
                return
            with state_lock:
                part_progress[part] = max(part_progress[part], min(1.0, max(0.0, frac_part)))
                overall = 0.04 + 0.90 * (
                    0.65 * part_progress["system"] + 0.35 * part_progress["vendor"]
                )
                now = time.monotonic()
                phase_changed = phase != last_emit_phase
                is_complete = frac_part >= 1.0
                if phase_changed or is_complete or (now - last_emit_ts) >= _PROGRESS_MIN_INTERVAL_S:
                    last_emit_ts = now
                    last_emit_phase = phase
                    progress_cb(ImageProgress(phase=phase, fraction=overall, message=message))

        if progress_cb:
            progress_cb(ImageProgress("manifest", 0.02, f"Fetching {variant} OTA metadata…"))
        emit_log(f"Fetching OTA manifests for {variant} ({self.arch})…\n")

        staging = Path(tempfile.mkdtemp(prefix=".staging-images-", dir=str(target_dir)))
        try:

            def _process_part(
                part_key: str,
                ota_url: str,
                wanted_version: str | None,
                img_name: str,
                label: str,
            ) -> tuple[OtaEntry, Path]:
                if combined_cancel.is_set():
                    raise BaseImageCancelledError("Image download cancelled.")
                entry = self._fetch_ota_entry(ota_url, version=wanted_version)
                zip_path = staging / f"{part_key}.zip"
                staged_img = staging / img_name

                def _part_prog(prog: ImageProgress) -> None:
                    emit_progress(part_key, prog.fraction * 0.85, prog.phase, prog.message)

                self._download_verified_zip(
                    entry,
                    zip_path,
                    label=label,
                    base_fraction=0.0,
                    span_fraction=1.0,
                    progress_cb=_part_prog,
                    log_cb=emit_log,
                    cancel_event=combined_cancel,
                    resume_part_path=resume_dir / f"{part_key}-{entry.sha256[:16]}.zip.part",
                )
                emit_progress(part_key, 0.88, "extract", f"Extracting {img_name}…")
                emit_log(f"Extracting {img_name}…\n")
                try:
                    self._extract_img_from_zip(
                        zip_path, img_name, staged_img, cancel_event=combined_cancel
                    )
                finally:
                    zip_path.unlink(missing_ok=True)
                validate_image_file(staged_img, check_magic=check_magic)
                emit_progress(part_key, 1.0, "extract", f"{img_name} verified.")
                return entry, staged_img

            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                sys_fut = pool.submit(
                    _process_part,
                    "system",
                    sys_ota_url,
                    system_version,
                    "system.img",
                    "system image",
                )
                vnd_fut = pool.submit(
                    _process_part,
                    "vendor",
                    vnd_ota_url,
                    vendor_version,
                    "vendor.img",
                    "vendor image",
                )
                errors: dict[str, BaseException] = {}
                results: dict[str, tuple[OtaEntry, Path]] = {}
                for fut in concurrent.futures.as_completed((sys_fut, vnd_fut)):
                    key = "system" if fut is sys_fut else "vendor"
                    try:
                        results[key] = fut.result()
                    except BaseException as exc:
                        worker_cancel.set()
                        errors[key] = exc
                if errors:
                    # Prioritize SHA-256 verification failures, then non-cancelled errors
                    # in deterministic (system, vendor) order.
                    ordered = [errors[k] for k in ("system", "vendor") if k in errors]
                    for err in ordered:
                        if "SHA-256" in str(err):
                            raise err
                    for err in ordered:
                        if not isinstance(err, BaseImageCancelledError):
                            raise err
                    raise ordered[0]

            sys_entry, staged_sys = results["system"]
            vnd_entry, staged_vnd = results["vendor"]

            if progress_cb:
                progress_cb(ImageProgress("commit", 0.96, "Installing images into pool…"))
            meta: dict[str, object] = {
                "system_type": variant,
                "arch": self.arch,
                "system_ota_url": sys_ota_url,
                "vendor_ota_url": vnd_ota_url,
                "system_sha256": sys_entry.sha256,
                "vendor_sha256": vnd_entry.sha256,
                "system_version": sys_entry.version,
                "vendor_version": vnd_entry.version,
                "updated_at": time.time(),
            }
            _commit_generation(target_dir, staged_sys, staged_vnd, meta)
            if progress_cb:
                progress_cb(ImageProgress("done", 1.0, f"{variant} images ready."))
            emit_log(f"Installed {variant} images into {target_dir}\n")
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
                with src.open("rb") as rfh, atomic_write_stream(dst) as wfh:
                    while True:
                        if cancel_event is not None and cancel_event.is_set():
                            raise BaseImageCancelledError("Image import cancelled.")
                        buf = rfh.read(_CHUNK_SIZE)
                        if not buf:
                            break
                        wfh.write(buf)
                validate_image_file(dst, check_magic=check_magic)

            meta: dict[str, object] = {
                "system_type": "CUSTOM",
                "imported_from": [str(system_path), str(vendor_path)],
                "updated_at": time.time(),
            }
            _commit_generation(target_dir, staging / "system.img", staging / "vendor.img", meta)
            if progress_cb:
                progress_cb(ImageProgress("done", 1.0, "Local images imported."))
            return meta
        finally:
            shutil.rmtree(staging, ignore_errors=True)

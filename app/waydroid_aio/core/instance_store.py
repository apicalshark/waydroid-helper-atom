"""Instance Root and Base Image Pool metadata store (`instances.json`)."""

from __future__ import annotations

import asyncio
import configparser
import errno
import fcntl
import io
import json
import os
import re
import shutil
import stat
import tarfile
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .atomic_fs import (
    atomic_copy_file,
    atomic_write_json,
    atomic_write_stream,
    backup_corrupt_file,
    file_lock,
    fsync_dir,
    locked_ini_update,
    sibling_lock_path,
)
from .base_image_service import BaseImageService
from .device_profiles import regenerate_device_identity_in_cfg


class InstanceOperationCancelled(RuntimeError):
    """Raised when a long-running InstanceStore operation is cancelled."""


_BACKUP_ALLOWED_TOP_LEVEL = frozenset(
    {"backup-meta.json", "data", "overlay", "overlay_rw", "helper-config", "waydroid.cfg"}
)
_FICLONE = 0x40049409
_FICLONE_UNSUPPORTED_ERRNOS = frozenset(
    {
        errno.EOPNOTSUPP,
        errno.EXDEV,
        errno.EINVAL,
        errno.ENOSYS,
        errno.EPERM,
        errno.EACCES,
        errno.EISDIR,
        errno.EBADF,
        errno.EROFS,
    }
)
_CLONE_CHUNK_BYTES = 1024 * 1024
_MAX_BACKUP_META_BYTES = 1024 * 1024
_MAX_BACKUP_MEMBERS = 250_000
_MAX_BACKUP_FILE_BYTES = 16 * 1024**3
_MAX_BACKUP_TOTAL_BYTES = 64 * 1024**3
_BACKUP_FREE_SPACE_MARGIN_BYTES = 256 * 1024**2


def _copy_file_reflink_or_chunked(
    src_path: Path,
    dst_path: Path,
    *,
    reflink_state: list[bool],
    cancel_event: threading.Event | None = None,
) -> int:
    """Copy a regular file using Linux FICLONE reflink when supported, else cancellable chunks."""
    st = os.lstat(src_path)
    mode = stat.S_IMODE(st.st_mode)
    copied = 0
    with src_path.open("rb") as src_fh, dst_path.open("wb") as dst_fh:
        if reflink_state[0]:
            try:
                fcntl.ioctl(dst_fh.fileno(), _FICLONE, src_fh.fileno())
                copied = st.st_size
            except OSError as exc:
                if exc.errno in _FICLONE_UNSUPPORTED_ERRNOS:
                    reflink_state[0] = False
                else:
                    raise
        if not reflink_state[0]:
            while True:
                _check_cancelled(cancel_event, "Clone")
                chunk = src_fh.read(_CLONE_CHUNK_BYTES)
                if not chunk:
                    break
                dst_fh.write(chunk)
                copied += len(chunk)
    try:
        os.chmod(dst_path, mode)
    except OSError:
        pass
    try:
        os.utime(dst_path, ns=(st.st_atime_ns, st.st_mtime_ns))
    except OSError:
        pass
    return copied


def _copy_tree_reflink(
    src_root: Path,
    dst_root: Path,
    *,
    reflink_state: list[bool],
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    stats: list[int] | None = None,
) -> None:
    """Copy a directory tree with FICLONE reflinks and cancellable chunked fallback."""
    dst_root.mkdir(parents=True, exist_ok=True)
    counters = stats if stats is not None else [0, 0]  # [files_copied, bytes_copied]
    last_emit = [time.monotonic()]

    def _emit_throttled(force: bool = False) -> None:
        if on_progress is None:
            return
        now = time.monotonic()
        if force or (now - last_emit[0]) >= 0.1 or counters[0] % 100 == 0:
            last_emit[0] = now
            on_progress(counters[0], counters[1])

    stack: list[tuple[Path, Path]] = [(src_root, dst_root)]
    dir_modes: list[tuple[Path, int]] = []
    try:
        root_mode = stat.S_IMODE(os.lstat(src_root).st_mode)
        dir_modes.append((dst_root, root_mode))
    except OSError:
        pass
    while stack:
        _check_cancelled(cancel_event, "Clone")
        cur_src, cur_dst = stack.pop()
        cur_dst.mkdir(parents=True, exist_ok=True)
        with os.scandir(cur_src) as it:
            for entry in it:
                _check_cancelled(cancel_event, "Clone")
                src_p = Path(entry.path)
                dst_p = cur_dst / entry.name
                if entry.is_symlink():
                    if dst_p.exists() or dst_p.is_symlink():
                        dst_p.unlink()
                    os.symlink(os.readlink(src_p), dst_p)
                    counters[0] += 1
                    _emit_throttled()
                elif entry.is_dir(follow_symlinks=False):
                    dst_p.mkdir(parents=True, exist_ok=True)
                    try:
                        dir_modes.append(
                            (dst_p, stat.S_IMODE(entry.stat(follow_symlinks=False).st_mode))
                        )
                    except OSError:
                        pass
                    stack.append((src_p, dst_p))
                elif entry.is_file(follow_symlinks=False):
                    copied = _copy_file_reflink_or_chunked(
                        src_p,
                        dst_p,
                        reflink_state=reflink_state,
                        cancel_event=cancel_event,
                    )
                    counters[0] += 1
                    counters[1] += copied
                    _emit_throttled()
    for dst_dir_p, mode in reversed(dir_modes):
        try:
            os.chmod(dst_dir_p, mode)
        except OSError:
            pass
    _emit_throttled(force=True)


def _rmtree_force(path: Path) -> None:
    """Remove a directory tree even when subdirectories or files are read-only."""

    def _onexc(func: Callable[[str], object], p: str, _exc: BaseException) -> None:
        try:
            parent = os.path.dirname(p)
            if parent:
                os.chmod(parent, stat.S_IMODE(os.lstat(parent).st_mode) | stat.S_IRWXU)
        except OSError:
            pass
        try:
            st_p = os.lstat(p)
            if not stat.S_ISLNK(st_p.st_mode):
                os.chmod(p, stat.S_IMODE(st_p.st_mode) | stat.S_IRWXU)
        except OSError:
            pass
        try:
            func(p)
        except OSError:
            pass

    try:
        shutil.rmtree(path, onexc=_onexc)
    except OSError:
        pass


def _validate_dimensions(width: int, height: int, dpi: int) -> None:
    if not (320 <= width <= 7680) or not (320 <= height <= 7680):
        raise ValueError(f"Invalid display dimensions: {width}x{height} (expected 320–7680)")
    if not (72 <= dpi <= 960):
        raise ValueError(f"Invalid display DPI: {dpi} (expected 72–960)")


def _check_cancelled(cancel_event: threading.Event | None, op: str) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise InstanceOperationCancelled(f"{op} cancelled.")


def resolve_aio_home() -> Path:
    """Resolve the Waydroid AIO home directory without privileged calls."""
    env_home = os.environ.get("WAYDROID_AIO_HOME")
    if env_home:
        return Path(env_home).expanduser().resolve()
    appimage = os.environ.get("APPIMAGE")
    if appimage:
        sibling = Path(appimage).resolve().parent / "waydroid-aio.portable"
        if sibling.is_dir():
            return sibling
    xdg_data = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return (Path(xdg_data) / "waydroid-aio").expanduser().resolve()


_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


def sanitize_instance_id(raw: str) -> str:
    slug = re.sub(r"[^a-z0-9_-]+", "-", raw.strip().lower()).strip("-_")
    if not slug:
        slug = "inst"
    slug = slug[:32]
    if not slug[0].isalnum():
        slug = "i" + slug[:31]
    return slug


@dataclass
class InstanceConfig:
    """Metadata for a single Android Instance stored in `instances.json`."""

    id: str
    name: str
    slot: int
    width: int = 1920
    height: int = 1080
    dpi: int = 240
    images_path: str | None = None
    created_at: float = field(default_factory=time.time)
    cpu_cores: int | None = None
    ram_limit_mb: int | None = None
    fps_limit: int | None = None
    eco_fps_limit: int = 15
    eco_cpu_quota: int = 25
    device_profile: str = "Waydroid"
    custom_brand: str = ""
    custom_model: str = ""
    clipboard_sync: bool = True
    capture_dir: str = ""

    @property
    def uses_shared_pool(self) -> bool:
        return not self.images_path

    @property
    def bridge_name(self) -> str:
        return f"waydroid{self.slot}"

    @property
    def subnet_prefix(self) -> str:
        return f"192.168.{240 + self.slot}"

    @property
    def subnet_cidr(self) -> str:
        return f"{self.subnet_prefix}.0/24"

    @property
    def dbus_name(self) -> str:
        return "id.waydro.Container" if self.slot == 0 else f"id.waydro.Container.slot{self.slot}"

    @property
    def lxc_name(self) -> str:
        return f"waydroid-slot{self.slot}"

    def instance_dir(self, aio_home: Path) -> Path:
        return aio_home / "instances" / self.id

    def effective_images_path(self, aio_home: Path) -> Path:
        if self.images_path:
            return Path(self.images_path).expanduser().resolve()
        return aio_home / "images"

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "InstanceConfig":
        def _opt_int(val: object) -> int | None:
            if val is None or val == "":
                return None
            return int(str(val))

        return cls(
            id=str(data["id"]),
            name=str(data.get("name") or data["id"]),
            slot=int(data["slot"]),
            width=int(data.get("width", 1920)),
            height=int(data.get("height", 1080)),
            dpi=int(data.get("dpi", 240)),
            images_path=data.get("images_path") or None,
            created_at=float(data.get("created_at", time.time())),
            cpu_cores=_opt_int(data.get("cpu_cores")),
            ram_limit_mb=_opt_int(data.get("ram_limit_mb")),
            fps_limit=_opt_int(data.get("fps_limit")),
            eco_fps_limit=max(5, min(60, int(data.get("eco_fps_limit") or 15))),
            eco_cpu_quota=max(5, min(100, int(data.get("eco_cpu_quota") or 25))),
            device_profile=str(data.get("device_profile") or "Waydroid"),
            custom_brand=str(data.get("custom_brand") or ""),
            custom_model=str(data.get("custom_model") or ""),
            clipboard_sync=bool(data.get("clipboard_sync", True)),
            capture_dir=str(data.get("capture_dir") or ""),
        )


class InstanceStore:
    """Manages `<WAYDROID_AIO_HOME>/instances.json` (schema v1) and per-instance directories."""

    SCHEMA_VERSION = 1
    MAX_SLOT = 14

    def __init__(self, aio_home: Path | None = None):
        self.aio_home: Path = (aio_home or resolve_aio_home()).expanduser().resolve()
        self.image_pool_dir: Path = self.aio_home / "images"
        self.instances_root: Path = self.aio_home / "instances"
        self.manifest_path: Path = self.aio_home / "instances.json"
        self._lock_path: Path = self.aio_home / ".instances.lock"
        self._rlock = threading.RLock()
        self._instances: dict[str, InstanceConfig] = {}
        self.last_recovery_warning: str | None = None
        self.ensure_layout()
        self.load()

    def ensure_layout(self) -> None:
        self.image_pool_dir.mkdir(parents=True, exist_ok=True)
        self.instances_root.mkdir(parents=True, exist_ok=True)
        (self.aio_home / "cache").mkdir(parents=True, exist_ok=True)
        (self.aio_home / "config").mkdir(parents=True, exist_ok=True)

    def _reload_unlocked(self) -> None:
        """Reload `instances.json` from disk while `self._rlock` and `file_lock` are held."""
        self._instances.clear()
        self.last_recovery_warning = None
        if self.manifest_path.is_file():
            try:
                raw = json.loads(self.manifest_path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    raise ValueError("instances.json root must be a JSON object")
                items = raw.get("instances", [])
                if not isinstance(items, list):
                    raise ValueError("instances.json 'instances' must be a list")
                for entry in items:
                    cfg = InstanceConfig.from_dict(entry)
                    if cfg.slot < 0 or cfg.slot > self.MAX_SLOT:
                        raise ValueError(f"Slot {cfg.slot} out of valid range 0..{self.MAX_SLOT}")
                    self._instances[cfg.id] = cfg
            except Exception as exc:
                backup_path = backup_corrupt_file(self.manifest_path)
                self.last_recovery_warning = (
                    f"Recovered from corrupt instances.json ({exc}); backup saved to {backup_path}"
                )
                self._instances.clear()

        if not self._instances:
            default_cfg = InstanceConfig(id="default", name="Default", slot=0)
            self._instances[default_cfg.id] = default_cfg
            self._ensure_instance_dirs(default_cfg)
            self._save_unlocked()

    def load(self) -> list[InstanceConfig]:
        with self._rlock, file_lock(self._lock_path):
            self._reload_unlocked()
            return self.list_instances()

    def _save_unlocked(self) -> None:
        self.aio_home.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": self.SCHEMA_VERSION,
            "image_pool": str(self.image_pool_dir),
            "instances": [cfg.to_dict() for cfg in self.list_instances()],
        }
        atomic_write_json(self.manifest_path, payload)

    def save(self) -> None:
        with self._rlock, file_lock(self._lock_path):
            self._save_unlocked()

    def list_instances(self) -> list[InstanceConfig]:
        with self._rlock:
            return sorted(self._instances.values(), key=lambda c: (c.slot, c.id))

    def get(self, instance_id: str) -> InstanceConfig | None:
        with self._rlock:
            return self._instances.get(instance_id)

    def allocate_slot(self) -> int:
        with self._rlock:
            used = {cfg.slot for cfg in self._instances.values()}
            for slot in range(self.MAX_SLOT + 1):
                if slot not in used:
                    return slot
            raise ValueError(
                f"Maximum of {self.MAX_SLOT + 1} Android Instances (slots 0–{self.MAX_SLOT}) reached. "
                "Delete an unused instance before creating another."
            )

    def _unique_id(self, preferred: str) -> str:
        base = sanitize_instance_id(preferred)
        if base not in self._instances:
            return base
        idx = 1
        while True:
            suffix = f"-{idx}"
            max_base = max(1, 32 - len(suffix))
            trimmed = base[:max_base].rstrip("-_") or "i"
            candidate = f"{trimmed}{suffix}"
            if candidate not in self._instances:
                return candidate
            idx += 1

    def _ensure_instance_dirs(self, cfg: InstanceConfig) -> Path:
        inst_dir = cfg.instance_dir(self.aio_home)
        for sub in ("lxc", "overlay", "overlay_rw", "data", "helper-config"):
            (inst_dir / sub).mkdir(parents=True, exist_ok=True)
        self._write_instance_waydroid_cfg(cfg)
        return inst_dir

    def has_active_mounts(self, instance_id: str) -> bool:
        """Check whether legacy or /run runtime mountpoints are still mounted for this instance."""
        cfg = self._instances.get(instance_id)
        if cfg is None:
            return False
        inst_dir = cfg.instance_dir(self.aio_home)
        runtime_dir = Path(f"/run/waydroid-aio/slot-{cfg.slot}")
        candidates = (
            inst_dir / "binderfs",
            inst_dir / "lxc-mount",
            runtime_dir / "binderfs",
            runtime_dir / "lxc-mount",
        )
        return any(os.path.ismount(str(p)) for p in candidates)

    def _write_instance_waydroid_cfg(
        self, cfg: InstanceConfig, *, target_dir: Path | None = None
    ) -> None:
        inst_dir = target_dir or cfg.instance_dir(self.aio_home)
        cfg_path = inst_dir / "waydroid.cfg"

        def _mutate(parser: configparser.ConfigParser) -> None:
            if not parser.has_section("waydroid"):
                parser.add_section("waydroid")
            if not parser.has_section("properties"):
                parser.add_section("properties")
            parser.set("waydroid", "images_path", str(cfg.effective_images_path(self.aio_home)))
            parser.set("waydroid", "work_dir", str(cfg.instance_dir(self.aio_home)))
            parser.set("waydroid", "slot", str(cfg.slot))

        locked_ini_update(cfg_path, _mutate)

    def create_instance(
        self,
        name: str,
        *,
        instance_id: str | None = None,
        width: int = 1920,
        height: int = 1080,
        dpi: int = 240,
        images_path: str | None = None,
    ) -> InstanceConfig:
        _validate_dimensions(int(width), int(height), int(dpi))
        with self._rlock, file_lock(self._lock_path):
            self._reload_unlocked()
            clean_id = self._unique_id(instance_id or name)
            if not _ID_RE.match(clean_id):
                raise ValueError(f"Invalid instance ID: {clean_id}")
            slot = self.allocate_slot()
            normalized_images = (
                str(Path(images_path).expanduser().resolve())
                if images_path and images_path.strip()
                else None
            )
            cfg = InstanceConfig(
                id=clean_id,
                name=name.strip() or clean_id,
                slot=slot,
                width=int(width),
                height=int(height),
                dpi=int(dpi),
                images_path=normalized_images,
            )
            self._ensure_instance_dirs(cfg)
            self._instances[cfg.id] = cfg
            try:
                self._save_unlocked()
            except BaseException:
                self._instances.pop(cfg.id, None)
                raise
            return cfg

    def clone_instance(
        self,
        source_id: str,
        new_name: str,
        *,
        images_path: str | None = None,
        inherit_images_path: bool = True,
        width: int | None = None,
        height: int | None = None,
        dpi: int | None = None,
        allow_running: bool = False,
        progress_cb: Callable[[float, str], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> InstanceConfig:
        if not new_name or not new_name.strip():
            raise ValueError("New instance name must not be empty.")
        with self._rlock, file_lock(self._lock_path):
            self._reload_unlocked()
            source = self._instances.get(source_id)
            if source is None:
                raise KeyError(f"Source instance not found: {source_id}")
            if not allow_running and self.has_active_mounts(source_id):
                raise RuntimeError(
                    f"Cannot clone '{source.name}' while it is running. Stop it first."
                )
            eff_w = int(width if width is not None else source.width)
            eff_h = int(height if height is not None else source.height)
            eff_dpi = int(dpi if dpi is not None else source.dpi)
            _validate_dimensions(eff_w, eff_h, eff_dpi)
            # Pre-check slot capacity before expensive copy.
            self.allocate_slot()
            src_dir = source.instance_dir(self.aio_home)
            if images_path is not None and images_path.strip():
                normalized_images: str | None = str(Path(images_path).expanduser().resolve())
            elif inherit_images_path and images_path is None:
                normalized_images = source.images_path
            else:
                normalized_images = None
            opt_fields = {
                "cpu_cores": source.cpu_cores,
                "ram_limit_mb": source.ram_limit_mb,
                "fps_limit": source.fps_limit,
                "device_profile": source.device_profile,
                "custom_brand": source.custom_brand,
                "custom_model": source.custom_model,
                "clipboard_sync": source.clipboard_sync,
                "capture_dir": source.capture_dir,
            }

        self.instances_root.mkdir(parents=True, exist_ok=True)
        staging_dir = Path(tempfile.mkdtemp(prefix=".clone-staging-", dir=str(self.instances_root)))
        staging: Path | None = staging_dir
        committed_dir: Path | None = None
        committed_id: str | None = None
        try:
            _check_cancelled(cancel_event, "Clone")
            for sub in ("lxc", "overlay", "overlay_rw", "data", "helper-config"):
                (staging_dir / sub).mkdir(parents=True, exist_ok=True)
            folders = ("data", "overlay", "overlay_rw", "helper-config")
            reflink_state = [True]
            copy_stats = [0, 0]
            for idx, folder in enumerate(folders):
                _check_cancelled(cancel_event, "Clone")
                base_frac = 0.1 + 0.75 * (idx / len(folders))
                next_frac = 0.1 + 0.75 * ((idx + 1) / len(folders))
                if progress_cb:
                    progress_cb(base_frac, f"Copying {folder}…")
                src_sub = src_dir / folder
                dst_sub = staging_dir / folder
                if src_sub.is_dir():

                    def _on_copy_progress(
                        files_n: int,
                        bytes_n: int,
                        _folder: str = folder,
                        _base: float = base_frac,
                        _next: float = next_frac,
                    ) -> None:
                        if progress_cb:
                            mb = bytes_n / (1024 * 1024)
                            frac = min(_next - 0.01, _base + (_next - _base) * 0.5)
                            progress_cb(
                                frac,
                                f"Copying {_folder}… ({files_n} files, {mb:.1f} MiB)",
                            )

                    _copy_tree_reflink(
                        src_sub,
                        dst_sub,
                        reflink_state=reflink_state,
                        cancel_event=cancel_event,
                        on_progress=_on_copy_progress if progress_cb else None,
                        stats=copy_stats,
                    )

            _check_cancelled(cancel_event, "Clone")
            src_cfg = src_dir / "waydroid.cfg"
            if src_cfg.is_file():
                atomic_copy_file(src_cfg, staging_dir / "waydroid.cfg")
            regenerate_device_identity_in_cfg(staging_dir / "waydroid.cfg")

            if progress_cb:
                progress_cb(0.92, "Committing cloned Android Instance…")
            with self._rlock, file_lock(self._lock_path):
                self._reload_unlocked()
                clean_id = self._unique_id(new_name)
                if not _ID_RE.match(clean_id):
                    raise ValueError(f"Invalid instance ID: {clean_id}")
                slot = self.allocate_slot()
                cloned = InstanceConfig(
                    id=clean_id,
                    name=new_name.strip() or clean_id,
                    slot=slot,
                    width=eff_w,
                    height=eff_h,
                    dpi=eff_dpi,
                    images_path=normalized_images,
                    cpu_cores=opt_fields["cpu_cores"],  # type: ignore[arg-type]
                    ram_limit_mb=opt_fields["ram_limit_mb"],  # type: ignore[arg-type]
                    fps_limit=opt_fields["fps_limit"],  # type: ignore[arg-type]
                    device_profile=str(opt_fields["device_profile"]),
                    custom_brand=str(opt_fields["custom_brand"]),
                    custom_model=str(opt_fields["custom_model"]),
                    clipboard_sync=bool(opt_fields["clipboard_sync"]),
                    capture_dir=str(opt_fields["capture_dir"]),
                )
                self._write_instance_waydroid_cfg(cloned, target_dir=staging_dir)
                dst_dir = cloned.instance_dir(self.aio_home)
                os.replace(staging_dir, dst_dir)
                committed_dir = dst_dir
                staging = None
                fsync_dir(self.instances_root)
                self._instances[cloned.id] = cloned
                committed_id = cloned.id
                self._save_unlocked()
            if progress_cb:
                progress_cb(1.0, f"Cloned '{cloned.name}'.")
            return cloned
        except BaseException:
            if committed_id is not None:
                with self._rlock:
                    self._instances.pop(committed_id, None)
            if staging is not None and staging.exists():
                _rmtree_force(staging)
            if committed_dir is not None and committed_dir.exists():
                _rmtree_force(committed_dir)
            raise

    def update_instance(
        self,
        instance_id: str,
        *,
        name: str | None = None,
        width: int | None = None,
        height: int | None = None,
        dpi: int | None = None,
        images_path: object = ...,
        cpu_cores: object = ...,
        ram_limit_mb: object = ...,
        fps_limit: object = ...,
        eco_fps_limit: object = ...,
        eco_cpu_quota: object = ...,
        device_profile: str | None = None,
        custom_brand: str | None = None,
        custom_model: str | None = None,
        clipboard_sync: bool | None = None,
        capture_dir: str | None = None,
    ) -> InstanceConfig:
        with self._rlock, file_lock(self._lock_path):
            self._reload_unlocked()
            cfg = self._instances.get(instance_id)
            if cfg is None:
                raise KeyError(f"Instance not found: {instance_id}")
            eff_w = int(width) if width is not None else cfg.width
            eff_h = int(height) if height is not None else cfg.height
            eff_dpi = int(dpi) if dpi is not None else cfg.dpi
            _validate_dimensions(eff_w, eff_h, eff_dpi)
            if name is not None and name.strip():
                cfg.name = name.strip()
            cfg.width = eff_w
            cfg.height = eff_h
            cfg.dpi = eff_dpi
            if images_path is not ...:
                cfg.images_path = (
                    str(Path(str(images_path)).expanduser().resolve())
                    if images_path and str(images_path).strip()
                    else None
                )
            if cpu_cores is not ...:
                cfg.cpu_cores = int(str(cpu_cores)) if cpu_cores is not None else None
            if ram_limit_mb is not ...:
                cfg.ram_limit_mb = int(str(ram_limit_mb)) if ram_limit_mb is not None else None
            if fps_limit is not ...:
                cfg.fps_limit = int(str(fps_limit)) if fps_limit is not None else None
            if eco_fps_limit is not ... and eco_fps_limit is not None:
                cfg.eco_fps_limit = max(5, min(60, int(str(eco_fps_limit))))
            if eco_cpu_quota is not ... and eco_cpu_quota is not None:
                cfg.eco_cpu_quota = max(5, min(100, int(str(eco_cpu_quota))))
            if device_profile is not None:
                cfg.device_profile = str(device_profile)
            if custom_brand is not None:
                cfg.custom_brand = str(custom_brand)
            if custom_model is not None:
                cfg.custom_model = str(custom_model)
            if clipboard_sync is not None:
                cfg.clipboard_sync = bool(clipboard_sync)
            if capture_dir is not None:
                cfg.capture_dir = str(capture_dir)
            self._write_instance_waydroid_cfg(cfg)
            self._save_unlocked()
            return cfg

    @staticmethod
    def _preflight_delete_permissions(inst_dir: Path) -> None:
        """Fail fast before mutating if the user cannot unlink entries inside `inst_dir`."""
        if not inst_dir.exists():
            return
        if not os.access(inst_dir.parent, os.W_OK | os.X_OK):
            raise PermissionError(f"No write permission on {inst_dir.parent}")
        stack: list[Path] = [inst_dir]
        while stack:
            current = stack.pop()
            if not os.access(current, os.R_OK | os.W_OK | os.X_OK):
                raise PermissionError(f"No write permission on {current}")
            try:
                with os.scandir(current) as it:
                    for entry in it:
                        if not entry.is_symlink() and entry.is_dir(follow_symlinks=False):
                            dpath = Path(entry.path)
                            if not os.access(dpath, os.R_OK | os.W_OK | os.X_OK):
                                raise PermissionError(f"No write permission on {dpath}")
                            stack.append(dpath)
            except PermissionError:
                raise
            except OSError as exc:
                raise PermissionError(f"Cannot scan {current}: {exc}") from exc

    def delete_instance(self, instance_id: str, *, allow_default: bool = False) -> None:
        tombstone: Path | None = None
        inst_dir: Path | None = None
        with self._rlock, file_lock(self._lock_path):
            self._reload_unlocked()
            if instance_id == "default" and not allow_default:
                raise ValueError("Cannot delete the default Android Instance.")
            cfg = self._instances.get(instance_id)
            if cfg is None:
                raise KeyError(f"Instance not found: {instance_id}")
            if self.has_active_mounts(instance_id):
                raise RuntimeError(
                    f"Cannot delete '{cfg.name}' while it is still mounted or running. Stop it first."
                )
            inst_dir = cfg.instance_dir(self.aio_home)
            if inst_dir.is_dir():
                if not os.access(inst_dir.parent, os.W_OK | os.X_OK):
                    raise PermissionError(f"No write permission on {inst_dir.parent}")
                tombstone = (
                    inst_dir.parent / f".deleting-{instance_id}-{int(time.time())}-{os.getpid()}"
                )
                os.replace(inst_dir, tombstone)
                fsync_dir(inst_dir.parent)

        # Perform scandir preflight and potentially slow recursive deletion outside store locks.
        if tombstone is not None:
            try:
                self._preflight_delete_permissions(tombstone)
                shutil.rmtree(tombstone)
            except BaseException:
                # Restore tombstone so privileged Host Bridge fallback can delete inst_dir cleanly.
                if inst_dir is not None and tombstone.exists() and not inst_dir.exists():
                    try:
                        os.replace(tombstone, inst_dir)
                        fsync_dir(inst_dir.parent)
                    except OSError:
                        pass
                raise

        with self._rlock, file_lock(self._lock_path):
            self._reload_unlocked()
            self._instances.pop(instance_id, None)
            self._save_unlocked()

    def remove_instance_metadata(self, instance_id: str, *, allow_default: bool = False) -> None:
        """Remove an instance entry after its directory was deleted via the privileged Host Bridge."""
        with self._rlock, file_lock(self._lock_path):
            self._reload_unlocked()
            if instance_id == "default" and not allow_default:
                raise ValueError("Cannot delete the default Android Instance.")
            if instance_id not in self._instances:
                return
            self._instances.pop(instance_id, None)
            self._save_unlocked()

    def reset_instance(self, instance_id: str = "default") -> InstanceConfig:
        """Reset a stopped Android Instance (including `default`) to a clean Android data state."""
        tombstones: list[tuple[Path, Path]] = []
        with self._rlock, file_lock(self._lock_path):
            self._reload_unlocked()
            cfg = self._instances.get(instance_id)
            if cfg is None:
                raise KeyError(f"Instance not found: {instance_id}")
            if self.has_active_mounts(instance_id):
                raise RuntimeError(f"Cannot reset '{cfg.name}' while it is running. Stop it first.")
            inst_dir = cfg.instance_dir(self.aio_home)
            for sub in ("data", "overlay", "overlay_rw", "lxc"):
                sub_path = inst_dir / sub
                if sub_path.is_dir():
                    self._preflight_delete_permissions(sub_path)
                    ts_path = inst_dir / f".reset-{sub}-{int(time.time())}-{os.getpid()}"
                    os.replace(sub_path, ts_path)
                    tombstones.append((sub_path, ts_path))
            if tombstones:
                fsync_dir(inst_dir)

        try:
            for _orig, ts_path in tombstones:
                shutil.rmtree(ts_path)
        except BaseException:
            for orig, ts_path in tombstones:
                if ts_path.exists() and not orig.exists():
                    try:
                        os.replace(ts_path, orig)
                    except OSError:
                        pass
            raise

        with self._rlock, file_lock(self._lock_path):
            self._reload_unlocked()
            cfg = self._instances[instance_id]
            self._ensure_instance_dirs(cfg)
            return cfg

    def get_instance_disk_usage(self, instance_id: str) -> int:
        """Compute total on-disk bytes consumed by an instance directory without following symlinks."""
        cfg = self.get(instance_id)
        if cfg is None:
            return 0
        inst_dir = cfg.instance_dir(self.aio_home)
        if not inst_dir.is_dir():
            return 0
        total = 0
        stack: list[Path] = [inst_dir]
        while stack:
            current = stack.pop()
            try:
                with os.scandir(current) as it:
                    for entry in it:
                        try:
                            if entry.is_symlink():
                                continue
                            if entry.is_dir(follow_symlinks=False):
                                stack.append(Path(entry.path))
                            else:
                                total += entry.stat(follow_symlinks=False).st_size
                        except OSError:
                            continue
            except OSError:
                continue
        return total

    async def get_instance_disk_usage_async(self, instance_id: str) -> int:
        """Asynchronously compute per-instance disk usage off the event loop."""
        return await asyncio.to_thread(self.get_instance_disk_usage, instance_id)

    def get_host_free_space(self) -> int:
        """Return free bytes available on the filesystem hosting `aio_home`."""
        try:
            return shutil.disk_usage(self.aio_home).free
        except OSError:
            return 0

    def export_instance_backup(
        self,
        instance_id: str,
        archive_path: Path,
        *,
        progress_cb: Callable[[float, str], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> Path:
        """Create a fast gzip-compressed (level 1) `.tar.gz` backup of a stopped Android Instance."""
        with self._rlock, file_lock(self._lock_path):
            self._reload_unlocked()
            cfg = self._instances.get(instance_id)
            if cfg is None:
                raise KeyError(f"Instance not found: {instance_id}")
            if self.has_active_mounts(instance_id):
                raise RuntimeError(
                    f"Cannot back up '{cfg.name}' while it is running. Stop it first."
                )
            inst_dir = cfg.instance_dir(self.aio_home)
            meta = {
                "schema_version": self.SCHEMA_VERSION,
                "exported_at": time.time(),
                "instance": cfg.to_dict(),
            }

        archive_path = archive_path.expanduser().resolve()
        _check_cancelled(cancel_event, "Backup export")

        def _tar_filter(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
            _check_cancelled(cancel_event, "Backup export")
            if info.isdev() or info.isfifo():
                return None
            base = os.path.basename(info.name)
            if base.endswith(".lock") or base.endswith(".tmp"):
                return None
            return info

        with file_lock(sibling_lock_path(inst_dir)):
            if self.has_active_mounts(instance_id):
                raise RuntimeError(
                    f"Cannot back up '{cfg.name}' while it is running. Stop it first."
                )
            with atomic_write_stream(archive_path) as raw_fh:
                with tarfile.open(fileobj=raw_fh, mode="w:gz", compresslevel=1) as tf:
                    meta_bytes = json.dumps(meta, indent=2).encode("utf-8")
                    info = tarfile.TarInfo("backup-meta.json")
                    info.size = len(meta_bytes)
                    tf.addfile(info, io.BytesIO(meta_bytes))
                    items = ("data", "overlay", "overlay_rw", "helper-config", "waydroid.cfg")
                    for idx, rel in enumerate(items):
                        _check_cancelled(cancel_event, "Backup export")
                        if progress_cb:
                            progress_cb(0.1 + 0.85 * (idx / len(items)), f"Archiving {rel}…")
                        src = inst_dir / rel
                        if src.exists():
                            tf.add(src, arcname=rel, filter=_tar_filter)
        if progress_cb:
            progress_cb(1.0, "Backup exported.")
        return archive_path

    @staticmethod
    def _validate_backup_member(m: tarfile.TarInfo) -> str:
        """Validate a single backup tar member and return its normalized relative path."""
        if m.isdev() or m.isfifo():
            raise ValueError(f"Refusing special file in backup archive: {m.name}")
        norm = os.path.normpath(m.name)
        if norm in (".", "") or norm.startswith("..") or os.path.isabs(norm):
            raise ValueError(f"Refusing unsafe path in backup archive: {m.name}")
        top_level = norm.split("/", 1)[0]
        if top_level not in _BACKUP_ALLOWED_TOP_LEVEL:
            raise ValueError(f"Refusing disallowed top-level entry in backup archive: {m.name}")
        if m.issym() or m.islnk():
            if not m.linkname or "\x00" in m.linkname:
                raise ValueError(
                    f"Refusing invalid link target in backup archive: {m.name} -> {m.linkname!r}"
                )
            if os.path.isabs(m.linkname) or m.linkname.startswith("/"):
                raise ValueError(
                    f"Refusing absolute link target in backup archive: {m.name} -> {m.linkname}"
                )
            if m.islnk():
                link_target = os.path.normpath(m.linkname)
            else:
                link_target = os.path.normpath(os.path.join(os.path.dirname(norm), m.linkname))
            if (
                link_target in (".", "")
                or link_target.startswith("..")
                or os.path.isabs(link_target)
            ):
                raise ValueError(
                    f"Refusing unsafe link target in backup archive: {m.name} -> {m.linkname}"
                )
            link_top = link_target.split("/", 1)[0]
            if link_top not in _BACKUP_ALLOWED_TOP_LEVEL or link_target == "backup-meta.json":
                raise ValueError(
                    f"Refusing disallowed link target in backup archive: {m.name} -> {m.linkname}"
                )
        return norm

    def import_instance_backup(
        self,
        archive_path: Path,
        *,
        name: str | None = None,
        progress_cb: Callable[[float, str], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> InstanceConfig:
        """Restore a `.tar.gz` instance backup via single-pass streaming into a new slot."""
        archive_path = archive_path.expanduser().resolve()
        if not archive_path.is_file():
            raise FileNotFoundError(f"Backup archive not found: {archive_path}")

        with self._rlock, file_lock(self._lock_path):
            self._reload_unlocked()
            self.allocate_slot()

        self.instances_root.mkdir(parents=True, exist_ok=True)
        staging_dir = Path(tempfile.mkdtemp(prefix=".restore-", dir=str(self.instances_root)))
        staging: Path | None = staging_dir
        committed_dir: Path | None = None
        committed_id: str | None = None
        try:
            for sub in ("lxc", "overlay", "overlay_rw", "data", "helper-config"):
                (staging_dir / sub).mkdir(parents=True, exist_ok=True)

            meta_inst: dict = {}
            extracted_count = 0
            extracted_bytes = 0
            initial_free_bytes = self.get_host_free_space()
            if progress_cb:
                progress_cb(0.05, "Extracting backup archive…")
            with tarfile.open(archive_path, "r|*") as tf:
                for m in tf:
                    _check_cancelled(cancel_event, "Backup restore")
                    norm = self._validate_backup_member(m)
                    if m.size < 0:
                        raise ValueError(f"Invalid negative file size in backup archive: {m.name}")
                    if norm == "backup-meta.json" and m.isfile():
                        if m.size > _MAX_BACKUP_META_BYTES:
                            raise ValueError(
                                f"Backup metadata exceeds {_MAX_BACKUP_META_BYTES} byte limit."
                            )
                        extracted = tf.extractfile(m)
                        if extracted is not None:
                            raw_meta = extracted.read(_MAX_BACKUP_META_BYTES + 1)
                            if len(raw_meta) > _MAX_BACKUP_META_BYTES:
                                raise ValueError(
                                    f"Backup metadata exceeds {_MAX_BACKUP_META_BYTES} byte limit."
                                )
                            parsed = json.loads(raw_meta.decode("utf-8"))
                            if isinstance(parsed, dict) and isinstance(
                                parsed.get("instance"), dict
                            ):
                                meta_inst = parsed["instance"]
                        continue
                    extracted_count += 1
                    if extracted_count > _MAX_BACKUP_MEMBERS:
                        raise ValueError(
                            f"Backup archive exceeds maximum member limit ({_MAX_BACKUP_MEMBERS})."
                        )
                    if m.isfile():
                        if m.size > _MAX_BACKUP_FILE_BYTES:
                            raise ValueError(
                                f"Backup entry exceeds single-file size limit: {m.name}"
                            )
                        extracted_bytes += m.size
                        if extracted_bytes > _MAX_BACKUP_TOTAL_BYTES:
                            raise ValueError(
                                "Backup archive exceeds maximum uncompressed size limit."
                            )
                        if (
                            initial_free_bytes > 0
                            and extracted_bytes + _BACKUP_FREE_SPACE_MARGIN_BYTES
                            > initial_free_bytes
                        ):
                            cur_free = self.get_host_free_space()
                            if cur_free > 0 and cur_free < _BACKUP_FREE_SPACE_MARGIN_BYTES:
                                raise OSError(
                                    errno.ENOSPC,
                                    "Insufficient disk space to restore backup archive.",
                                )
                    tf.extract(m, path=staging_dir, filter="data")
                    if progress_cb and extracted_count % 50 == 0:
                        progress_cb(min(0.88, 0.1 + extracted_count / 2000.0), "Restoring files…")

            _check_cancelled(cancel_event, "Backup restore")
            base_name = (name or str(meta_inst.get("name") or archive_path.stem)).strip()
            eff_w = int(meta_inst.get("width", 1920))
            eff_h = int(meta_inst.get("height", 1080))
            eff_dpi = int(meta_inst.get("dpi", 240))
            _validate_dimensions(eff_w, eff_h, eff_dpi)

            def _opt_int(val: object) -> int | None:
                if val is None or val == "":
                    return None
                return int(str(val))

            if progress_cb:
                progress_cb(0.92, "Committing restored Android Instance…")
            with self._rlock, file_lock(self._lock_path):
                self._reload_unlocked()
                clean_id = self._unique_id(base_name)
                slot = self.allocate_slot()
                restored = InstanceConfig(
                    id=clean_id,
                    name=base_name or clean_id,
                    slot=slot,
                    width=eff_w,
                    height=eff_h,
                    dpi=eff_dpi,
                    images_path=None,
                    cpu_cores=_opt_int(meta_inst.get("cpu_cores")),
                    ram_limit_mb=_opt_int(meta_inst.get("ram_limit_mb")),
                    fps_limit=_opt_int(meta_inst.get("fps_limit")),
                    device_profile=str(meta_inst.get("device_profile") or "Waydroid"),
                    custom_brand=str(meta_inst.get("custom_brand") or ""),
                    custom_model=str(meta_inst.get("custom_model") or ""),
                    clipboard_sync=bool(meta_inst.get("clipboard_sync", True)),
                    capture_dir="",
                )
                self._write_instance_waydroid_cfg(restored, target_dir=staging_dir)
                dst_dir = restored.instance_dir(self.aio_home)
                os.replace(staging_dir, dst_dir)
                committed_dir = dst_dir
                staging = None
                fsync_dir(self.instances_root)
                self._instances[restored.id] = restored
                committed_id = restored.id
                self._save_unlocked()
            if progress_cb:
                progress_cb(1.0, f"Restored '{restored.name}'.")
            return restored
        except BaseException:
            if committed_id is not None:
                with self._rlock:
                    self._instances.pop(committed_id, None)
            if staging is not None and staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
            if committed_dir is not None and committed_dir.exists():
                shutil.rmtree(committed_dir, ignore_errors=True)
            raise

    def build_instance_env(self, instance_id: str) -> dict[str, str]:
        from .host import _is_portable_mode

        cfg = self._instances.get(instance_id)
        if cfg is None:
            raise KeyError(f"Instance not found: {instance_id}")
        env = os.environ.copy()
        env.setdefault("WAYDROID_AIO_PORTABLE", "1" if _is_portable_mode(os.environ) else "0")
        env["WAYDROID_AIO_HOME"] = str(self.aio_home)
        env["WAYDROID_AIO_IMAGE_POOL"] = str(self.image_pool_dir)
        env["WAYDROID_AIO_INSTANCE"] = cfg.id
        env["WAYDROID_AIO_INSTANCE_DIR"] = str(cfg.instance_dir(self.aio_home))
        env["WAYDROID_AIO_SLOT"] = str(cfg.slot)
        env["WAYDROID_AIO_RUNTIME_DIR"] = f"/run/waydroid-aio/slot-{cfg.slot}"
        env["WAYDROID_AIO_IMAGES_PATH"] = str(cfg.effective_images_path(self.aio_home))
        env["WAYDROID_AIO_DBUS_NAME"] = cfg.dbus_name
        return env

    def has_base_images(self) -> bool:
        return self.has_images_in_dir(self.image_pool_dir)

    @staticmethod
    def has_images_in_dir(directory: Path) -> bool:
        sys_img = directory / "system.img"
        vnd_img = directory / "vendor.img"
        return (
            sys_img.exists()
            and vnd_img.exists()
            and sys_img.stat().st_size > 0
            and vnd_img.stat().st_size > 0
        )

    def has_images_for(self, instance_id: str) -> bool:
        cfg = self._instances.get(instance_id)
        if cfg is None:
            return False
        return self.has_images_in_dir(cfg.effective_images_path(self.aio_home))

    def get_image_pool_info(self) -> dict[str, object]:
        """Return size, path, presence, and detected variant (GAPPS/VANILLA/Unknown)."""
        sys_img = self.image_pool_dir / "system.img"
        vnd_img = self.image_pool_dir / "vendor.img"
        ready = self.has_base_images()
        sys_size = sys_img.stat().st_size if sys_img.exists() else 0
        vnd_size = vnd_img.stat().st_size if vnd_img.exists() else 0
        variant = "Unknown"
        meta_file = self.image_pool_dir / "image-meta.json"
        if meta_file.is_file():
            try:
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
                if meta.get("system_type"):
                    variant = str(meta["system_type"]).upper()
            except Exception:
                pass
        if variant == "Unknown":
            default_cfg_file = self.instances_root / "default" / "waydroid.cfg"
            if default_cfg_file.is_file():
                try:
                    parser = configparser.ConfigParser(interpolation=None)
                    parser.read(default_cfg_file, encoding="utf-8")
                    sys_ota = parser.get("waydroid", "system_ota", fallback="")
                    if "GAPPS" in sys_ota.upper():
                        variant = "GAPPS"
                    elif "VANILLA" in sys_ota.upper():
                        variant = "VANILLA"
                except Exception:
                    pass
        return {
            "ready": ready,
            "path": str(self.image_pool_dir),
            "system_size": sys_size,
            "vendor_size": vnd_size,
            "total_size": sys_size + vnd_size,
            "variant": variant,
        }

    def record_image_variant(self, system_type: str, *, target_dir: Path | None = None) -> None:
        dest = (target_dir or self.image_pool_dir).expanduser().resolve()
        dest.mkdir(parents=True, exist_ok=True)
        with file_lock(dest / ".pool.lock"):
            meta_file = dest / "image-meta.json"
            # Preserve generation symlink when updating metadata in-place.
            target_file = meta_file.resolve() if meta_file.is_symlink() else meta_file
            existing: dict[str, object] = {}
            if target_file.is_file():
                try:
                    parsed = json.loads(target_file.read_text(encoding="utf-8"))
                    if isinstance(parsed, dict):
                        existing = parsed
                except Exception:
                    existing = {}
            existing["system_type"] = system_type.upper()
            existing["updated_at"] = time.time()
            atomic_write_json(target_file, existing)

    def import_local_images(
        self,
        system_img: Path,
        vendor_img: Path,
        *,
        target_dir: Path | None = None,
    ) -> None:
        """Stage, validate, and atomically import local system.img and vendor.img."""
        if not system_img.is_file():
            raise FileNotFoundError(f"system.img not found: {system_img}")
        if not vendor_img.is_file():
            raise FileNotFoundError(f"vendor.img not found: {vendor_img}")
        dest = (target_dir or self.image_pool_dir).expanduser().resolve()
        BaseImageService().import_local_images(system_img, vendor_img, dest)
        self.record_image_variant("LOCAL", target_dir=dest)

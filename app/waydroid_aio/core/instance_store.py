"""Instance Root and Base Image Pool metadata store (`instances.json`)."""

from __future__ import annotations

import configparser
import io
import json
import os
import re
import shutil
import tarfile
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .atomic_fs import atomic_write_json, atomic_write_text, file_lock
from .base_image_service import BaseImageService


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
        return cls(
            id=str(data["id"]),
            name=str(data.get("name") or data["id"]),
            slot=int(data["slot"]),
            width=int(data.get("width", 1920)),
            height=int(data.get("height", 1080)),
            dpi=int(data.get("dpi", 240)),
            images_path=data.get("images_path") or None,
            created_at=float(data.get("created_at", time.time())),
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

    def load(self) -> list[InstanceConfig]:
        with self._rlock, file_lock(self._lock_path):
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
                            raise ValueError(
                                f"Slot {cfg.slot} out of valid range 0..{self.MAX_SLOT}"
                            )
                        self._instances[cfg.id] = cfg
                except Exception as exc:
                    backup_name = f"instances.json.corrupt.{int(time.time())}"
                    backup_path = self.aio_home / backup_name
                    try:
                        shutil.copy2(self.manifest_path, backup_path)
                    except OSError:
                        pass
                    self.last_recovery_warning = f"Recovered from corrupt instances.json ({exc}); backup saved to {backup_path}"
                    self._instances.clear()

            if not self._instances:
                default_cfg = InstanceConfig(id="default", name="Default", slot=0)
                self._instances[default_cfg.id] = default_cfg
                self._ensure_instance_dirs(default_cfg)
                self._save_unlocked()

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
        while f"{base}-{idx}" in self._instances:
            idx += 1
        return f"{base}-{idx}"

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
        parser = configparser.ConfigParser()
        parser.optionxform = str  # type: ignore[assignment]
        if cfg_path.is_file():
            parser.read(cfg_path, encoding="utf-8")
        if not parser.has_section("waydroid"):
            parser.add_section("waydroid")
        if not parser.has_section("properties"):
            parser.add_section("properties")
        parser.set("waydroid", "images_path", str(cfg.effective_images_path(self.aio_home)))
        parser.set("waydroid", "work_dir", str(cfg.instance_dir(self.aio_home)))
        parser.set("waydroid", "slot", str(cfg.slot))
        buf = io.StringIO()
        parser.write(buf)
        atomic_write_text(cfg_path, buf.getvalue())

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
        with self._rlock:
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
            self.save()
            return cfg

    def clone_instance(
        self,
        source_id: str,
        new_name: str,
        *,
        images_path: str | None = None,
        width: int | None = None,
        height: int | None = None,
        dpi: int | None = None,
        allow_running: bool = False,
    ) -> InstanceConfig:
        with self._rlock:
            source = self._instances.get(source_id)
            if source is None:
                raise KeyError(f"Source instance not found: {source_id}")
            if not allow_running and self.has_active_mounts(source_id):
                raise RuntimeError(
                    f"Cannot clone '{source.name}' while it is running. Stop it first."
                )

            clean_id = self._unique_id(new_name)
            if not _ID_RE.match(clean_id):
                raise ValueError(f"Invalid instance ID: {clean_id}")
            slot = self.allocate_slot()
            normalized_images = (
                str(Path(images_path).expanduser().resolve())
                if images_path is not None and images_path.strip()
                else (source.images_path if images_path is None else None)
            )
            cloned = InstanceConfig(
                id=clean_id,
                name=new_name.strip() or clean_id,
                slot=slot,
                width=int(width if width is not None else source.width),
                height=int(height if height is not None else source.height),
                dpi=int(dpi if dpi is not None else source.dpi),
                images_path=normalized_images,
            )

        src_dir = source.instance_dir(self.aio_home)
        dst_dir = cloned.instance_dir(self.aio_home)
        self.instances_root.mkdir(parents=True, exist_ok=True)
        staging = Path(
            tempfile.mkdtemp(prefix=f".clone-{cloned.id}-", dir=str(self.instances_root))
        )
        try:
            for sub in ("lxc", "overlay", "overlay_rw", "data", "helper-config"):
                (staging / sub).mkdir(parents=True, exist_ok=True)
            for folder in ("data", "overlay", "overlay_rw", "helper-config"):
                src_sub = src_dir / folder
                dst_sub = staging / folder
                if src_sub.is_dir():
                    shutil.copytree(src_sub, dst_sub, dirs_exist_ok=True, symlinks=True)

            src_cfg = src_dir / "waydroid.cfg"
            if src_cfg.is_file():
                shutil.copy2(src_cfg, staging / "waydroid.cfg")
            self._write_instance_waydroid_cfg(cloned, target_dir=staging)

            os.replace(staging, dst_dir)
            staging = Path()  # moved successfully
        except Exception:
            if staging and staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
            raise

        with self._rlock:
            self._instances[cloned.id] = cloned
            self.save()
        return cloned

    def update_instance(
        self,
        instance_id: str,
        *,
        name: str | None = None,
        width: int | None = None,
        height: int | None = None,
        dpi: int | None = None,
        images_path: object = ...,
    ) -> InstanceConfig:
        with self._rlock:
            cfg = self._instances.get(instance_id)
            if cfg is None:
                raise KeyError(f"Instance not found: {instance_id}")
            if name is not None and name.strip():
                cfg.name = name.strip()
            if width is not None:
                cfg.width = int(width)
            if height is not None:
                cfg.height = int(height)
            if dpi is not None:
                cfg.dpi = int(dpi)
            if images_path is not ...:
                cfg.images_path = (
                    str(Path(str(images_path)).expanduser().resolve())
                    if images_path and str(images_path).strip()
                    else None
                )
            self._write_instance_waydroid_cfg(cfg)
            self.save()
            return cfg

    def delete_instance(self, instance_id: str, *, allow_default: bool = False) -> None:
        with self._rlock:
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
                shutil.rmtree(inst_dir)
            self._instances.pop(instance_id, None)
            self.save()

    def remove_instance_metadata(self, instance_id: str, *, allow_default: bool = False) -> None:
        """Remove an instance entry after its directory was deleted via the privileged Host Bridge."""
        with self._rlock:
            if instance_id == "default" and not allow_default:
                raise ValueError("Cannot delete the default Android Instance.")
            if instance_id not in self._instances:
                return
            self._instances.pop(instance_id, None)
            self.save()

    def export_instance_backup(self, instance_id: str, archive_path: Path) -> Path:
        """Create a compressed `.tar.gz` backup of a stopped Android Instance."""
        with self._rlock:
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
        archive_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_fd, tmp_name = tempfile.mkstemp(
            prefix=f".{archive_path.name}.", suffix=".tmp", dir=str(archive_path.parent)
        )
        os.close(tmp_fd)
        try:
            with tarfile.open(tmp_name, "w:gz") as tf:
                meta_bytes = json.dumps(meta, indent=2).encode("utf-8")
                info = tarfile.TarInfo("backup-meta.json")
                info.size = len(meta_bytes)
                tf.addfile(info, io.BytesIO(meta_bytes))
                for rel in ("data", "overlay", "overlay_rw", "helper-config", "waydroid.cfg"):
                    src = inst_dir / rel
                    if src.exists():
                        tf.add(src, arcname=rel)
            os.replace(tmp_name, archive_path)
            return archive_path
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def import_instance_backup(
        self, archive_path: Path, *, name: str | None = None
    ) -> InstanceConfig:
        """Restore a compressed `.tar.gz` instance backup into a newly allocated slot."""
        archive_path = archive_path.expanduser().resolve()
        if not archive_path.is_file():
            raise FileNotFoundError(f"Backup archive not found: {archive_path}")

        with self._rlock:
            slot = self.allocate_slot()

        self.instances_root.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=".restore-", dir=str(self.instances_root)))
        try:
            for sub in ("lxc", "overlay", "overlay_rw", "data", "helper-config"):
                (staging / sub).mkdir(parents=True, exist_ok=True)

            meta_inst: dict = {}
            with tarfile.open(archive_path, "r:*") as tf:
                members = tf.getmembers()
                for m in members:
                    if m.isdev() or m.isfifo():
                        raise ValueError(f"Refusing special file in backup archive: {m.name}")
                    norm = os.path.normpath(m.name)
                    if norm.startswith("..") or os.path.isabs(norm):
                        raise ValueError(f"Refusing unsafe path in backup archive: {m.name}")
                    if m.issym() or m.islnk():
                        link_target = os.path.normpath(
                            os.path.join(os.path.dirname(norm), m.linkname)
                            if not os.path.isabs(m.linkname)
                            else m.linkname
                        )
                        if os.path.isabs(m.linkname) or link_target.startswith(".."):
                            raise ValueError(
                                f"Refusing unsafe link target in backup archive: {m.name} -> {m.linkname}"
                            )
                for m in members:
                    if m.name == "backup-meta.json" and m.isfile():
                        extracted = tf.extractfile(m)
                        if extracted is not None:
                            parsed = json.loads(extracted.read().decode("utf-8"))
                            if isinstance(parsed, dict) and isinstance(
                                parsed.get("instance"), dict
                            ):
                                meta_inst = parsed["instance"]
                        continue
                    tf.extract(m, path=staging, filter="data")

            base_name = (name or str(meta_inst.get("name") or archive_path.stem)).strip()
            with self._rlock:
                clean_id = self._unique_id(base_name)
                slot = self.allocate_slot()
                restored = InstanceConfig(
                    id=clean_id,
                    name=base_name or clean_id,
                    slot=slot,
                    width=int(meta_inst.get("width", 1920)),
                    height=int(meta_inst.get("height", 1080)),
                    dpi=int(meta_inst.get("dpi", 240)),
                    images_path=None,
                )
            self._write_instance_waydroid_cfg(restored, target_dir=staging)
            dst_dir = restored.instance_dir(self.aio_home)
            os.replace(staging, dst_dir)
            staging = Path()
            with self._rlock:
                self._instances[restored.id] = restored
                self.save()
            return restored
        except Exception:
            if staging and staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
            raise

    def build_instance_env(self, instance_id: str) -> dict[str, str]:
        cfg = self._instances.get(instance_id)
        if cfg is None:
            raise KeyError(f"Instance not found: {instance_id}")
        env = os.environ.copy()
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
                    parser = configparser.ConfigParser()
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
        meta_file = dest / "image-meta.json"
        payload = {"system_type": system_type.upper(), "updated_at": time.time()}
        atomic_write_json(meta_file, payload)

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

"""Instance Root and Base Image Pool metadata store (`instances.json`)."""

from __future__ import annotations

import configparser
import json
import os
import re
import shutil
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path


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

    def __init__(self, aio_home: Path | None = None):
        self.aio_home: Path = (aio_home or resolve_aio_home()).expanduser().resolve()
        self.image_pool_dir: Path = self.aio_home / "images"
        self.instances_root: Path = self.aio_home / "instances"
        self.manifest_path: Path = self.aio_home / "instances.json"
        self._instances: dict[str, InstanceConfig] = {}
        self.ensure_layout()
        self.load()

    def ensure_layout(self) -> None:
        self.image_pool_dir.mkdir(parents=True, exist_ok=True)
        self.instances_root.mkdir(parents=True, exist_ok=True)
        (self.aio_home / "cache").mkdir(parents=True, exist_ok=True)

    def load(self) -> list[InstanceConfig]:
        self._instances.clear()
        if self.manifest_path.is_file():
            try:
                raw = json.loads(self.manifest_path.read_text(encoding="utf-8"))
                items = raw.get("instances", []) if isinstance(raw, dict) else []
                for entry in items:
                    cfg = InstanceConfig.from_dict(entry)
                    self._instances[cfg.id] = cfg
            except Exception:
                self._instances.clear()

        if not self._instances:
            default_cfg = InstanceConfig(id="default", name="Default", slot=0)
            self._instances[default_cfg.id] = default_cfg
            self._ensure_instance_dirs(default_cfg)
            self.save()

        return self.list_instances()

    def save(self) -> None:
        self.aio_home.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": self.SCHEMA_VERSION,
            "image_pool": str(self.image_pool_dir),
            "instances": [cfg.to_dict() for cfg in self.list_instances()],
        }
        tmp_path = self.manifest_path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp_path.replace(self.manifest_path)

    def list_instances(self) -> list[InstanceConfig]:
        return sorted(self._instances.values(), key=lambda c: (c.slot, c.id))

    def get(self, instance_id: str) -> InstanceConfig | None:
        return self._instances.get(instance_id)

    def allocate_slot(self) -> int:
        used = {cfg.slot for cfg in self._instances.values()}
        slot = 0
        while slot in used:
            slot += 1
        return slot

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

    def _write_instance_waydroid_cfg(self, cfg: InstanceConfig) -> None:
        inst_dir = cfg.instance_dir(self.aio_home)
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
        parser.set("waydroid", "work_dir", str(inst_dir))
        parser.set("waydroid", "slot", str(cfg.slot))
        with cfg_path.open("w", encoding="utf-8") as fh:
            parser.write(fh)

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
    ) -> InstanceConfig:
        source = self._instances.get(source_id)
        if source is None:
            raise KeyError(f"Source instance not found: {source_id}")

        cloned = self.create_instance(
            new_name,
            width=width if width is not None else source.width,
            height=height if height is not None else source.height,
            dpi=dpi if dpi is not None else source.dpi,
            images_path=images_path if images_path is not None else source.images_path,
        )
        src_dir = source.instance_dir(self.aio_home)
        dst_dir = cloned.instance_dir(self.aio_home)

        for folder in ("data", "overlay", "helper-config"):
            src_sub = src_dir / folder
            dst_sub = dst_dir / folder
            if src_sub.is_dir():
                shutil.copytree(src_sub, dst_sub, dirs_exist_ok=True, symlinks=True)

        src_cfg = src_dir / "waydroid.cfg"
        dst_cfg = dst_dir / "waydroid.cfg"
        if src_cfg.is_file():
            parser = configparser.ConfigParser()
            parser.optionxform = str  # type: ignore[assignment]
            parser.read(src_cfg, encoding="utf-8")
            if not parser.has_section("waydroid"):
                parser.add_section("waydroid")
            parser.set("waydroid", "images_path", str(cloned.effective_images_path(self.aio_home)))
            parser.set("waydroid", "work_dir", str(dst_dir))
            parser.set("waydroid", "slot", str(cloned.slot))
            with dst_cfg.open("w", encoding="utf-8") as fh:
                parser.write(fh)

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
        if instance_id == "default" and not allow_default:
            raise ValueError("Cannot delete the default Android Instance.")
        cfg = self._instances.pop(instance_id, None)
        if cfg is None:
            raise KeyError(f"Instance not found: {instance_id}")
        inst_dir = cfg.instance_dir(self.aio_home)
        if inst_dir.is_dir():
            shutil.rmtree(inst_dir, ignore_errors=True)
        self.save()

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

    def record_image_variant(self, system_type: str) -> None:
        meta_file = self.image_pool_dir / "image-meta.json"
        payload = {"system_type": system_type.upper(), "updated_at": time.time()}
        self.image_pool_dir.mkdir(parents=True, exist_ok=True)
        meta_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    def import_local_images(self, system_img: Path, vendor_img: Path) -> None:
        """Copy local system.img and vendor.img into the shared Base Image Pool."""
        if not system_img.is_file():
            raise FileNotFoundError(f"system.img not found: {system_img}")
        if not vendor_img.is_file():
            raise FileNotFoundError(f"vendor.img not found: {vendor_img}")
        self.image_pool_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(system_img, self.image_pool_dir / "system.img")
        shutil.copy2(vendor_img, self.image_pool_dir / "vendor.img")
        self.record_image_variant("LOCAL")

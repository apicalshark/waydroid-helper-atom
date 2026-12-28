"""Headless Waydroid instance service, property manager, and config manager (zero GTK)."""

from __future__ import annotations

import asyncio
import configparser
import os
import re
import shlex
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from .host import host_command
from .instance_store import resolve_aio_home
from .log import logger
from .subprocess_manager import SubprocessError, SubprocessJob, SubprocessManager


class SessionState(str, Enum):
    RUNNING = "running"
    STOPPED = "stopped"
    UNINITIALIZED = "uninitialized"
    LOADING = "loading"


@dataclass(frozen=True)
class SessionInfo:
    """One status snapshot parsed from `waydroid status`."""

    state: SessionState
    wayland_display: str | None = None
    ip_address: str | None = None
    container_state: str | None = None
    container_service_state: str | None = None

    @classmethod
    def from_output(cls, text: str) -> "SessionInfo":
        if "waydroid is not initialized" in text.casefold():
            return cls(SessionState.UNINITIALIZED)
        fields: dict[str, str] = {}
        for line in text.splitlines():
            name, separator, value = line.partition(":")
            if separator:
                fields[name.strip().casefold()] = value.strip()
        state = {
            "RUNNING": SessionState.RUNNING,
            "STOPPED": SessionState.STOPPED,
        }.get(fields.get("session", "").upper(), SessionState.LOADING)
        if state == SessionState.LOADING:
            logger.warning("Unrecognized Waydroid status output: %r", text)
        ip = fields.get("ip address")
        container = fields.get("container")
        container_service = fields.get("container service")
        return cls(
            state=state,
            wayland_display=fields.get("wayland display") or None,
            ip_address=None if not ip or ip == "UNKNOWN" else ip,
            container_state=container.upper() if container else None,
            container_service_state=container_service.upper() if container_service else None,
        )


class InstanceService:
    """Headless multi-instance Waydroid SDK scoped to a single instance/slot."""

    def __init__(self, instance_id: str | None = None, slot: int | None = None):
        self._subprocess = SubprocessManager()
        self.instance_id = instance_id or os.environ.get("WAYDROID_AIO_INSTANCE", "default")
        if slot is not None:
            self.slot = int(slot)
        else:
            try:
                self.slot = int(os.environ.get("WAYDROID_AIO_SLOT", "0"))
            except ValueError:
                self.slot = 0

    @property
    def dbus_name(self) -> str:
        return "id.waydro.Container" if self.slot == 0 else f"id.waydro.Container.slot{self.slot}"

    @property
    def subnet_prefix(self) -> str:
        return f"192.168.{240 + self.slot}"

    def instance_env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        env: dict[str, str] = {
            "LC_ALL": "C",
            "WAYDROID_AIO_INSTANCE": self.instance_id,
            "WAYDROID_AIO_SLOT": str(self.slot),
            "WAYDROID_AIO_DBUS_NAME": self.dbus_name,
            "WAYDROID_AIO_RUNTIME_DIR": f"/run/waydroid-aio/slot-{self.slot}",
        }
        for key in (
            "WAYDROID_AIO_HOME",
            "WAYDROID_AIO_IMAGE_POOL",
            "WAYDROID_AIO_IMAGES_PATH",
        ):
            if key in os.environ:
                env[key] = os.environ[key]
        env_inst_dir = os.environ.get("WAYDROID_AIO_INSTANCE_DIR")
        if env_inst_dir and os.environ.get("WAYDROID_AIO_INSTANCE") == self.instance_id:
            env["WAYDROID_AIO_INSTANCE_DIR"] = env_inst_dir
        elif aio_home := os.environ.get("WAYDROID_AIO_HOME"):
            env["WAYDROID_AIO_INSTANCE_DIR"] = str(Path(aio_home) / "instances" / self.instance_id)
        if extra:
            env.update(extra)
        return env

    def adb_serial_for_ip(self, ip: str | None) -> str | None:
        if not ip:
            return None
        return f"{ip}:5555" if ":" not in ip else ip

    def get_android_version(self) -> str:
        """Read Android version (`ro.build.version.release`) from this instance's prop files."""
        env = self.instance_env()
        inst_dir_raw = env.get("WAYDROID_AIO_INSTANCE_DIR")
        inst_dir = (
            Path(inst_dir_raw)
            if inst_dir_raw
            else (resolve_aio_home() / "instances" / self.instance_id)
        )
        for prop_name in ("waydroid.prop", "waydroid_base.prop"):
            prop_file = inst_dir / prop_name
            if not prop_file.is_file():
                continue
            try:
                for line in prop_file.read_text(encoding="utf-8", errors="replace").splitlines():
                    key, sep, val = line.partition("=")
                    if sep and key.strip() == "ro.build.version.release":
                        ver = val.strip()
                        if ver:
                            return ver
            except OSError:
                continue
        return ""

    async def get_session_info(self) -> SessionInfo:
        result = await self._subprocess.submit(
            "waydroid status",
            env=self.instance_env(),
            timeout=20,
            shell=False,
        ).get()
        return SessionInfo.from_output(result["stdout"])

    async def start_session(self, wait: bool = True) -> bool:
        try:
            if wait:
                await self._subprocess.submit(
                    "waydroid session start",
                    flag=True,
                    shell=False,
                    env=self.instance_env(),
                ).get()
            else:
                await self._subprocess.start(
                    "waydroid session start",
                    flag=True,
                    shell=False,
                    env=self.instance_env(),
                )
            return True
        except SubprocessError as exc:
            logger.error("Failed to start Waydroid session: %s", exc)
            return False

    async def stop_session(self, wait: bool = True) -> bool:
        try:
            if wait:
                await self._subprocess.submit(
                    "waydroid session stop",
                    flag=True,
                    shell=False,
                    env=self.instance_env(),
                    timeout=20,
                ).get()
            else:
                await self._subprocess.start(
                    "waydroid session stop",
                    flag=True,
                    shell=False,
                    env=self.instance_env(),
                )
            return True
        except (SubprocessError, TimeoutError) as exc:
            logger.error("Failed to stop Waydroid session: %s", exc)
            return False

    async def show_full_ui(self, env: dict[str, str] | None = None) -> SubprocessJob:
        return await self._subprocess.start(
            "waydroid show-full-ui",
            flag=True,
            shell=False,
            env=self.instance_env(env),
        )

    async def get_android_id(self, timeout: int = 30) -> str:
        """Query the Google Services Framework (GSF) android_id inside this instance."""
        sql = (
            "sqlite3 /data/data/com.google.android.gsf/databases/gservices.db "
            "\"select * from main where name = 'android_id';\""
        )
        command = shlex.join(["waydroid", "shell", "--", "sh", "-c", sql])
        result = await self._subprocess.submit(
            command,
            shell=False,
            env=self.instance_env(),
            timeout=max(5, int(timeout)),
        ).get()
        if match := re.search(r"(?m)^android_id\|([0-9]+)$", result["stdout"]):
            return match.group(1)
        raise RuntimeError("Waydroid returned no valid GSF Android ID")

    async def clear_package_data(self, packages: list[str]) -> None:
        """Clear Android package data for each package name."""
        if not packages:
            return
        for pkg in packages:
            await self._subprocess.submit(
                shlex.join(["waydroid", "shell", "--", "pm", "clear", pkg]),
                shell=False,
                env=self.instance_env(),
                timeout=30,
            ).get()

    async def wait_for_boot(self, timeout: float = 60) -> SessionInfo:
        """Poll `get_session_info()` until the session is RUNNING with an IP address."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        last_info = SessionInfo(SessionState.LOADING)
        while True:
            try:
                last_info = await self.get_session_info()
                if last_info.state == SessionState.RUNNING and last_info.ip_address:
                    return last_info
            except (SubprocessError, TimeoutError):
                pass
            if loop.time() >= deadline:
                raise TimeoutError(
                    f"Timed out waiting for instance '{self.instance_id}' to boot "
                    f"(last state: {last_info.state.value})"
                )
            await asyncio.sleep(1.0)


class PropertyManager:
    """Manage Waydroid runtime properties via `waydroid prop`."""

    def __init__(self, instance_id: str | None = None, slot: int | None = None):
        self._subprocess = SubprocessManager()
        self._service = InstanceService(instance_id=instance_id, slot=slot)

    async def _property_command(self, *args: str) -> str:
        result = await self._subprocess.submit(
            shlex.join(["waydroid", "prop", *args]),
            shell=False,
            timeout=20,
            env=self._service.instance_env(),
        ).get()
        output = result["stdout"].strip()
        if "waydroid session is stopped" in result["stderr"].casefold():
            raise RuntimeError(result["stderr"].strip())
        if output.casefold().startswith("waydroid is not initialized,"):
            raise RuntimeError(output)
        return output

    async def get(self, key: str) -> str:
        output = await self._property_command("get", key)
        cleaned = output.replace("[gbinder] Service manager /dev/binder has appeared", "").strip()
        return cleaned.splitlines()[-1] if cleaned else ""

    async def set(self, key: str, value: str) -> None:
        await self._property_command("set", key, value)

    async def list(self) -> dict[str, str]:
        """List persist.waydroid.* properties via `waydroid shell getprop`."""
        result = await self._subprocess.submit(
            shlex.join(["waydroid", "shell", "--", "getprop"]),
            shell=False,
            timeout=20,
            env=self._service.instance_env(),
        ).get()
        props: dict[str, str] = {}
        for line in result["stdout"].splitlines():
            match = re.match(r"^\[([^\]]+)\]:\s*\[(.*)\]$", line.strip())
            if match:
                props[match.group(1)] = match.group(2)
        return props


class ConfigManager:
    """Read and write per-instance `waydroid.cfg` without GTK/GLib."""

    def __init__(self, instance_id: str | None = None, slot: int | None = None):
        self._subprocess = SubprocessManager()
        self.instance_id = instance_id or os.environ.get("WAYDROID_AIO_INSTANCE", "default")
        if slot is not None:
            self.slot = int(slot)
        else:
            try:
                self.slot = int(os.environ.get("WAYDROID_AIO_SLOT", "0"))
            except ValueError:
                self.slot = 0
        self._config_cache: configparser.ConfigParser | None = None
        self._config_path: str | None = None
        self._dirty: dict[tuple[str, str], str] = {}

    def _aio_instance_dir(self) -> str | None:
        inst_dir = os.environ.get("WAYDROID_AIO_INSTANCE_DIR")
        if inst_dir and os.environ.get("WAYDROID_AIO_INSTANCE") == self.instance_id:
            return inst_dir
        aio_home = os.environ.get("WAYDROID_AIO_HOME")
        if aio_home:
            return str(Path(aio_home) / "instances" / self.instance_id)
        return None

    def _default_config_path(self) -> str:
        inst_dir = self._aio_instance_dir()
        if inst_dir:
            return os.path.join(inst_dir, "waydroid.cfg")
        return str(resolve_aio_home() / "instances" / self.instance_id / "waydroid.cfg")

    def _default_images_path(self) -> str:
        override = os.environ.get("WAYDROID_AIO_IMAGES_PATH")
        if override:
            return override
        pool = os.environ.get("WAYDROID_AIO_IMAGE_POOL")
        if pool:
            return pool
        aio_home = os.environ.get("WAYDROID_AIO_HOME")
        if aio_home:
            return os.path.join(aio_home, "images")
        return str(resolve_aio_home() / "images")

    def _ensure_sections(self, parser: configparser.ConfigParser) -> None:
        if not parser.has_section("properties"):
            parser.add_section("properties")
        if not parser.has_section("waydroid"):
            parser.add_section("waydroid")

    def load_config(self, config_path: str | None = None) -> bool:
        path = config_path or self._default_config_path()
        self._config_path = path
        parser = configparser.ConfigParser(interpolation=None)
        parser.optionxform = str  # type: ignore[assignment]
        try:
            if os.path.exists(path):
                if not os.access(path, os.R_OK):
                    logger.error("Config file is not readable: %s", path)
                    return False
                parser.read(path, encoding="utf-8")
                self._ensure_sections(parser)
            else:
                self._ensure_sections(parser)
                parser.set("waydroid", "images_path", self._default_images_path())
            self._config_cache = parser
            self._dirty.clear()
            return True
        except Exception as exc:
            logger.error("Failed to load config %s: %s", path, exc)
            fallback = configparser.ConfigParser(interpolation=None)
            fallback.optionxform = str  # type: ignore[assignment]
            self._ensure_sections(fallback)
            fallback.set("waydroid", "images_path", self._default_images_path())
            self._config_cache = fallback
            self._dirty.clear()
            return True

    def save_config(self, config_path: str | None = None) -> bool:
        if self._config_cache is None:
            if not self.load_config(config_path):
                return False
        assert self._config_cache is not None
        target = Path(config_path or self._config_path or self._default_config_path())
        try:
            from .atomic_fs import locked_ini_update

            cached = self._config_cache
            dirty = dict(self._dirty)

            def _apply(parser: configparser.ConfigParser) -> configparser.ConfigParser:
                self._ensure_sections(parser)
                if dirty and target.is_file():
                    for (section, key), value in dirty.items():
                        if not parser.has_section(section):
                            parser.add_section(section)
                        if value == "":
                            parser.remove_option(section, key)
                        else:
                            parser.set(section, key, value)
                else:
                    for section in list(parser.sections()):
                        parser.remove_section(section)
                    for section in cached.sections():
                        parser.add_section(section)
                        for key, value in cached.items(section):
                            parser.set(section, key, value)
                    self._ensure_sections(parser)
                return parser

            self._config_cache = locked_ini_update(target, _apply)
            self._dirty.clear()
            return True
        except OSError as exc:
            logger.error("Failed to save config to %s: %s", target, exc)
            return False

    def get(self, section: str, key: str, fallback: str = "") -> str:
        if self._config_cache is None and not self.load_config():
            return fallback
        assert self._config_cache is not None
        return self._config_cache.get(section, key, fallback=fallback)

    def set(self, section: str, key: str, value: str) -> None:
        if self._config_cache is None:
            self.load_config()
        assert self._config_cache is not None
        if not self._config_cache.has_section(section):
            self._config_cache.add_section(section)
        if value == "":
            self._config_cache.remove_option(section, key)
        else:
            self._config_cache.set(section, key, value)
        self._dirty[(section, key)] = value

    async def detect_images_path(self) -> str:
        """Probe AIO Base Image Pool / override and host directories for Waydroid images."""
        candidates: list[str] = []
        for env_key in ("WAYDROID_AIO_IMAGES_PATH", "WAYDROID_AIO_IMAGE_POOL"):
            val = os.environ.get(env_key)
            if val and val not in candidates:
                candidates.append(val)
        aio_home = os.environ.get("WAYDROID_AIO_HOME")
        if aio_home:
            pool = os.path.join(aio_home, "images")
            if pool not in candidates:
                candidates.append(pool)
        candidates.extend(["/etc/waydroid-extra/images", "/usr/share/waydroid-extra/images"])

        probe = """
            image_exists() { [ -f "$1" ] || [ -b "$1" ]; }
            for dir do
                if image_exists "$dir/system.img" && image_exists "$dir/vendor.img"; then
                    printf '%s\\n' "$dir"
                    break
                fi
            done
        """
        try:
            result = await self._subprocess.submit(
                shlex.join(host_command("sh", "-c", probe, "waydroid-images", *candidates)),
                shell=False,
                timeout=5,
            ).get()
            if path := result["stdout"].strip():
                return path
        except (OSError, SubprocessError, TimeoutError) as error:
            logger.warning("Could not locate Waydroid images: %s", error)
        return self._default_images_path()

"""Per-instance JSON configuration persistence scoped to `<InstanceRoot>/helper-config/`."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from waydroid_aio.core.atomic_fs import atomic_copy_file, atomic_write_json, backup_corrupt_file
from waydroid_aio.core.host import aio_config_dir
from waydroid_aio.core.log import logger


def resolve_config_dir() -> Path:
    """Resolve engine config directory, scoped to `<InstanceRoot>/helper-config/` or portable config."""
    return aio_config_dir()


class ConfigManager:
    """Stateless JSON config file reader/writer."""

    DEFAULT_CONFIG_FILE = "config.json"

    def __init__(self, config_dir: Path | None = None):
        self.config_dir = config_dir or resolve_config_dir()
        self.config_file = self.config_dir / self.DEFAULT_CONFIG_FILE
        self.last_recovery_warning: str | None = None

    def _ensure_config_dir(self) -> bool:
        try:
            self.config_dir.mkdir(parents=True, exist_ok=True)
            return True
        except Exception as exc:
            logger.error("Failed to create config directory %s: %s", self.config_dir, exc)
            return False

    def load_config(self) -> dict[str, Any]:
        if not self.config_file.exists():
            logger.info("Config file not found: %s", self.config_file)
            return {}
        try:
            with open(self.config_file, "r", encoding="utf-8") as fh:
                config = json.load(fh)
                logger.debug("Loaded config file: %s", self.config_file)
                return config
        except json.JSONDecodeError as exc:
            backup = backup_corrupt_file(self.config_file)
            self.last_recovery_warning = (
                f"Recovered from corrupt config file ({exc}); backup saved to {backup}"
            )
            logger.error("Config file JSON format error (%s); backup=%s", exc, backup)
            return {}
        except Exception as exc:
            logger.error("Failed to load config file: %s", exc)
            return {}

    def save_config(self, config: dict[str, Any]) -> bool:
        if not self._ensure_config_dir():
            return False
        try:
            atomic_write_json(self.config_file, config)
            logger.debug("Saved config file: %s", self.config_file)
            return True
        except Exception as exc:
            logger.error("Failed to save config file: %s", exc)
            return False

    def get_value(self, key: str, default: Any | None = None) -> Any:
        return self._get_nested_value(self.load_config(), key, default)

    def set_value(self, key: str, value: Any) -> bool:
        config = self.load_config()
        self._set_nested_value(config, key, value)
        return self.save_config(config)

    def delete_value(self, key: str) -> bool:
        config = self.load_config()
        if self._delete_nested_value(config, key):
            return self.save_config(config)
        return False

    def _get_nested_value(
        self, config: dict[str, Any], key: str, default: Any | None = None
    ) -> Any:
        current: Any = config
        for part in key.split("."):
            if not isinstance(current, dict) or part not in current:
                return default
            current = current[part]
        return current

    def _set_nested_value(self, config: dict[str, Any], key: str, value: Any) -> None:
        parts = key.split(".")
        current = config
        for part in parts[:-1]:
            if part not in current or not isinstance(current[part], dict):
                current[part] = {}
            current = current[part]
        current[parts[-1]] = value

    def _delete_nested_value(self, config: dict[str, Any], key: str) -> bool:
        parts = key.split(".")
        current: Any = config
        for part in parts[:-1]:
            if not isinstance(current, dict) or part not in current:
                return False
            current = current[part]
        if isinstance(current, dict) and parts[-1] in current:
            del current[parts[-1]]
            return True
        return False

    def backup_config(self, backup_suffix: str = ".backup") -> bool:
        if not self.config_file.exists():
            logger.warning("Config file not found, cannot backup")
            return False
        backup_file = self.config_file.with_suffix(self.config_file.suffix + backup_suffix)
        try:
            atomic_copy_file(self.config_file, backup_file)
            logger.info("Config file backed up to: %s", backup_file)
            return True
        except Exception as exc:
            logger.error("Failed to backup config file: %s", exc)
            return False

    def restore_config(self, backup_suffix: str = ".backup") -> bool:
        backup_file = self.config_file.with_suffix(self.config_file.suffix + backup_suffix)
        if not backup_file.exists():
            logger.error("Backup file not found: %s", backup_file)
            return False
        try:
            atomic_copy_file(backup_file, self.config_file)
            logger.info("Config file restored from backup: %s", backup_file)
            return True
        except Exception as exc:
            logger.error("Failed to restore config file: %s", exc)
            return False

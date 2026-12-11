"""GSettings-backed engine runtime configuration using `io.github.waydroid_aio.Desktop`."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from gi.repository import Gio, GLib, GObject

from waydroid_aio.build_features import APP_ID
from waydroid_aio.core.log import logger

from .file_manager import ConfigManager


class DefaultHandlerConfig(GObject.Object):
    keyboard_inject_mode = GObject.Property(type=str, default="mixed")
    mouse_natural_scroll = GObject.Property(type=bool, default=True)
    mouse_hover = GObject.Property(type=bool, default=False)


@dataclass(frozen=True)
class SettingsBinding:
    """Declarative mapping between a GObject property and one GSettings key."""

    property_name: str
    settings_key: str
    variant_type: str
    allowed_values: tuple[Any, ...] | None = None


class RootConfig(GObject.Object):
    SETTINGS_SCHEMA_ID = APP_ID
    MIGRATION_KEY = "key-mapping-config-migrated"
    DEFAULT_HANDLER_SETTINGS = (
        SettingsBinding(
            "keyboard_inject_mode",
            "default-handler-keyboard-inject-mode",
            "s",
            ("mixed", "text", "raw"),
        ),
        SettingsBinding(
            "mouse_natural_scroll",
            "default-handler-mouse-natural-scroll",
            "b",
        ),
        SettingsBinding("mouse_hover", "default-handler-mouse-hover", "b"),
    )
    SETTINGS_GROUPS = (("default_handler", DEFAULT_HANDLER_SETTINGS),)

    default_handler = GObject.Property(type=object)

    def __init__(
        self,
        settings: Any | None = None,
        legacy_file_manager: ConfigManager | None = None,
        migrate_legacy: bool = True,
    ):
        super().__init__()
        self._settings = settings or Gio.Settings(schema_id=self.SETTINGS_SCHEMA_ID)
        self._legacy_file_manager = legacy_file_manager
        self.default_handler = DefaultHandlerConfig()
        self.load_from_settings()
        if migrate_legacy:
            self.migrate_legacy_file_config()

    def load_from_settings(self) -> None:
        for config_object, binding in self._iter_settings_bindings():
            value = self._get_setting_value(config_object, binding)
            config_object.set_property(binding.property_name, value)

    def save_to_settings(self) -> bool:
        try:
            for config_object, binding in self._iter_settings_bindings():
                value = config_object.get_property(binding.property_name)
                self._set_setting_value(binding, value)
            return True
        except Exception as exc:
            logger.error("Failed to save configuration: %s", exc)
            return False

    def migrate_legacy_file_config(self) -> bool:
        if self._get_migration_complete():
            return False

        legacy_file_manager = self._legacy_file_manager or ConfigManager()
        legacy_config = legacy_file_manager.load_config()
        if not legacy_config:
            self._set_migration_complete(True)
            return False

        migrated = self._apply_legacy_config(legacy_config)
        if migrated and not self.save_to_settings():
            logger.error("Failed to migrate key mapping configuration to GSettings")
            self.load_from_settings()
            return False

        self._set_migration_complete(True)
        if migrated:
            logger.info("Migrated key mapping configuration from JSON file to GSettings")
        return migrated

    def _iter_settings_bindings(self):
        for group_name, bindings in self.SETTINGS_GROUPS:
            config_object = getattr(self, group_name)
            for binding in bindings:
                yield config_object, binding

    def _get_setting_value(
        self, config_object: GObject.Object, binding: SettingsBinding
    ) -> Any:
        try:
            return self._settings.get_value(binding.settings_key).unpack()
        except Exception as exc:
            fallback = config_object.get_property(binding.property_name)
            logger.error("Failed to read GSettings key %s: %s", binding.settings_key, exc)
            return fallback

    def _set_setting_value(self, binding: SettingsBinding, value: Any) -> None:
        self._settings.set_value(
            binding.settings_key,
            GLib.Variant(binding.variant_type, value),
        )

    def _get_migration_complete(self) -> bool:
        try:
            return bool(self._settings.get_value(self.MIGRATION_KEY).unpack())
        except Exception as exc:
            logger.error("Failed to read migration state from GSettings: %s", exc)
            return False

    def _set_migration_complete(self, migrated: bool) -> None:
        try:
            self._settings.set_value(self.MIGRATION_KEY, GLib.Variant("b", migrated))
        except Exception as exc:
            logger.error("Failed to write migration state to GSettings: %s", exc)

    def _apply_legacy_config(self, legacy_config: dict[str, Any]) -> bool:
        migrated = False
        for group_name, bindings in self.SETTINGS_GROUPS:
            group_config = legacy_config.get(group_name)
            if not isinstance(group_config, dict):
                continue
            config_object = getattr(self, group_name)
            for binding in bindings:
                if binding.property_name not in group_config:
                    continue
                value = group_config[binding.property_name]
                if not self._is_valid_setting_value(binding, value):
                    logger.error(
                        "Skipping invalid legacy key mapping configuration value %s.%s=%r",
                        group_name,
                        binding.property_name,
                        value,
                    )
                    continue
                config_object.set_property(binding.property_name, value)
                migrated = True
        return migrated

    def _is_valid_setting_value(self, binding: SettingsBinding, value: Any) -> bool:
        if binding.variant_type == "b":
            valid_type = isinstance(value, bool)
        elif binding.variant_type == "i":
            valid_type = isinstance(value, int) and not isinstance(value, bool)
        elif binding.variant_type == "s":
            valid_type = isinstance(value, str)
        else:
            try:
                GLib.Variant(binding.variant_type, value)
                valid_type = True
            except Exception:
                valid_type = False
        if not valid_type:
            return False
        if binding.allowed_values is not None:
            return value in binding.allowed_values
        return True

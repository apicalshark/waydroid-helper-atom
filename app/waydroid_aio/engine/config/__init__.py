"""Engine configuration package (lazy `models` export to keep `file_manager` zero-GTK)."""

from __future__ import annotations

from .file_manager import ConfigManager, resolve_config_dir

__all__ = [
    "ConfigManager",
    "resolve_config_dir",
    "DefaultHandlerConfig",
    "RootConfig",
]


def __getattr__(name: str):
    if name in ("DefaultHandlerConfig", "RootConfig"):
        from . import models

        return getattr(models, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

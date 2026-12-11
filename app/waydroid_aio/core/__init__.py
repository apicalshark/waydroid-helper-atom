"""Headless zero-GTK backend core layer for Waydroid AIO Desktop."""

from .adb_client import AdbClient
from .bridge_client import BridgeClient
from .gsf_service import clear_google_services, retrieve_gsf_id
from .host import (
    APP_ID,
    adb_environment,
    bundled_environment,
    bundled_tool_path,
    host_environment,
    is_bundled_aio_tool,
    system_command,
)
from .instance_service import (
    ConfigManager,
    InstanceService,
    PropertyManager,
    SessionInfo,
    SessionState,
)
from .instance_store import (
    InstanceConfig,
    InstanceStore,
    resolve_aio_home,
    sanitize_instance_id,
)
from .log import logger
from .media_service import MediaEntry, MediaService
from .perf_metrics import PerfMetricsCollector, PerfSnapshot
from .subprocess_manager import SubprocessError, SubprocessJob, SubprocessManager
from .sync_bus import SyncBus, SyncEvent, SyncPeer
from .xapk_service import (
    SUPPORTED_EXTENSIONS,
    install_app_package,
    is_supported_package,
    resolve_xapk_installer,
)

__all__ = [
    "APP_ID",
    "AdbClient",
    "BridgeClient",
    "ConfigManager",
    "InstanceConfig",
    "InstanceService",
    "InstanceStore",
    "MediaEntry",
    "MediaService",
    "PerfMetricsCollector",
    "PerfSnapshot",
    "PropertyManager",
    "SUPPORTED_EXTENSIONS",
    "SessionInfo",
    "SessionState",
    "SubprocessError",
    "SubprocessJob",
    "SubprocessManager",
    "SyncBus",
    "SyncEvent",
    "SyncPeer",
    "adb_environment",
    "bundled_environment",
    "bundled_tool_path",
    "clear_google_services",
    "host_environment",
    "install_app_package",
    "is_bundled_aio_tool",
    "is_supported_package",
    "logger",
    "resolve_aio_home",
    "resolve_xapk_installer",
    "retrieve_gsf_id",
    "sanitize_instance_id",
    "system_command",
]

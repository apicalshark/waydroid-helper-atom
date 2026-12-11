"""Headless Extensions Engine for Waydroid AIO Desktop (zero GTK/GLib)."""

from __future__ import annotations

from .downloader import ExtensionDownloader, compute_file_hash, verify_checksum
from .hooks import (
    ExecutionPlan,
    build_install_execution_plan,
    build_uninstall_execution_plan,
    resolve_hook_steps,
    resolve_installed_apk_data_paths,
)
from .manager import ExtensionManager, validate_tx_plan_paths
from .models import (
    Catalog,
    Category,
    CompatibilityReport,
    ConflictInfo,
    Extension,
    ExtensionManagerState,
    HooksSpec,
    InstalledPackage,
    OperationKind,
    OperationPlan,
    OperationProgress,
    Release,
    SourceSpec,
    Variant,
)
from .repository import ExtensionRepository
from .resolver import (
    check_compatibility,
    detect_conflicts,
    find_available_update,
    has_compatible_release,
    plan_install,
    plan_uninstall,
    recommend_release,
    recommend_variant,
)

__all__ = [
    "Catalog",
    "Category",
    "CompatibilityReport",
    "ConflictInfo",
    "ExecutionPlan",
    "Extension",
    "ExtensionDownloader",
    "ExtensionManager",
    "ExtensionManagerState",
    "ExtensionRepository",
    "HooksSpec",
    "InstalledPackage",
    "OperationKind",
    "OperationPlan",
    "OperationProgress",
    "Release",
    "SourceSpec",
    "Variant",
    "build_install_execution_plan",
    "build_uninstall_execution_plan",
    "check_compatibility",
    "compute_file_hash",
    "detect_conflicts",
    "find_available_update",
    "has_compatible_release",
    "plan_install",
    "plan_uninstall",
    "recommend_release",
    "recommend_variant",
    "resolve_hook_steps",
    "resolve_installed_apk_data_paths",
    "validate_tx_plan_paths",
    "verify_checksum",
]

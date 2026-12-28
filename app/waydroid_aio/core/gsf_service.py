"""Headless Google Services Framework (GSF) certification helpers (zero GTK)."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any

from .instance_service import InstanceService, SessionState
from .instance_store import InstanceConfig


@dataclass(frozen=True, slots=True)
class GsfTarget:
    """Atomic pairing of an Android Instance's config, service handle, and display label."""

    config: InstanceConfig
    service: InstanceService
    label: str

    def __post_init__(self) -> None:
        if self.config.id != self.service.instance_id or self.config.slot != self.service.slot:
            raise ValueError(
                f"GsfTarget mismatch: config=({self.config.id!r}, slot={self.config.slot}) "
                f"!= service=({self.service.instance_id!r}, slot={self.service.slot})"
            )


GOOGLE_SERVICE_PACKAGES: list[str] = [
    "com.google.android.gms",
    "com.android.vending",
]


class GsfErrorKind(str, Enum):
    """Typed classification of GSF retrieval failures for actionable UI recovery."""

    BRIDGE_UNAVAILABLE = "bridge_unavailable"
    SESSION_START_FAILED = "session_start_failed"
    BOOT_TIMEOUT = "boot_timeout"
    NO_GAPPS = "no_gapps"
    GSF_ID_EMPTY = "gsf_id_empty"
    UNKNOWN = "unknown"


class GsfRecoveryAction(str, Enum):
    """Headless contextual recovery actions rendered by `GsfDialog`."""

    RETRY = "retry"
    START_INSTANCE = "start_instance"
    OPEN_EMULATOR = "open_emulator"
    OPEN_EXTENSIONS = "open_extensions"
    OPEN_DIAGNOSTICS = "open_diagnostics"


def recovery_actions_for_error(kind: GsfErrorKind) -> tuple[GsfRecoveryAction, ...]:
    """Return ordered contextual recovery actions for a classified GSF failure."""
    mapping: dict[GsfErrorKind, tuple[GsfRecoveryAction, ...]] = {
        GsfErrorKind.BRIDGE_UNAVAILABLE: (
            GsfRecoveryAction.RETRY,
            GsfRecoveryAction.OPEN_DIAGNOSTICS,
        ),
        GsfErrorKind.SESSION_START_FAILED: (
            GsfRecoveryAction.START_INSTANCE,
            GsfRecoveryAction.OPEN_DIAGNOSTICS,
        ),
        GsfErrorKind.BOOT_TIMEOUT: (
            GsfRecoveryAction.OPEN_EMULATOR,
            GsfRecoveryAction.RETRY,
            GsfRecoveryAction.OPEN_DIAGNOSTICS,
        ),
        GsfErrorKind.NO_GAPPS: (
            GsfRecoveryAction.OPEN_EXTENSIONS,
            GsfRecoveryAction.RETRY,
        ),
        GsfErrorKind.GSF_ID_EMPTY: (
            GsfRecoveryAction.OPEN_EMULATOR,
            GsfRecoveryAction.RETRY,
        ),
        GsfErrorKind.UNKNOWN: (
            GsfRecoveryAction.RETRY,
            GsfRecoveryAction.OPEN_DIAGNOSTICS,
        ),
    }
    return mapping.get(kind, (GsfRecoveryAction.RETRY,))


@dataclass(slots=True)
class GsfError(RuntimeError):
    """Structured GSF failure with typed kind, plain-language guidance, and recovery actions."""

    kind: GsfErrorKind
    summary: str
    remediation: str = ""
    recovery_actions: tuple[GsfRecoveryAction, ...] = ()

    def __post_init__(self) -> None:
        if not self.recovery_actions:
            self.recovery_actions = recovery_actions_for_error(self.kind)

    def __str__(self) -> str:
        return self.summary


def classify_gsf_error(exc: Exception) -> GsfError:
    """Classify an arbitrary GSF retrieval exception into a typed `GsfError`."""
    if isinstance(exc, GsfError):
        return exc
    msg = str(exc)
    lower = msg.lower()
    if "pkexec" in lower or "bridge" in lower or "cancelled" in lower or "authorization" in lower:
        return GsfError(
            GsfErrorKind.BRIDGE_UNAVAILABLE,
            "Host Bridge could not be started or authorization was cancelled.",
            "Authorize the Host Bridge prompt and retry.",
        )
    if "timed out" in lower or "timeout" in lower:
        return GsfError(
            GsfErrorKind.BOOT_TIMEOUT,
            "Android Instance did not finish booting in time.",
            "Open the Emulator Window to inspect boot progress, then retry.",
        )
    if "no such table" in lower or "gservices.db" in lower or "not found" in lower:
        return GsfError(
            GsfErrorKind.NO_GAPPS,
            "Google Services Framework database was not found in this Android Instance.",
            "Install a GApps-enabled Base Image or GApps extension, then launch Android once.",
        )
    if "no valid gsf" in lower or "empty" in lower or "no gsf" in lower:
        return GsfError(
            GsfErrorKind.GSF_ID_EMPTY,
            "GSF Android ID has not been generated yet.",
            "Open Google Play Store once inside the Android Instance and wait a few seconds.",
        )
    return GsfError(
        GsfErrorKind.UNKNOWN,
        msg or "Could not retrieve GSF Android ID.",
        "Ensure the Android Instance is running and has Google Play Services installed.",
    )


async def prepare_gsf_instance(
    service: InstanceService,
    *,
    bridge: Any | None = None,
    instance_cfg: InstanceConfig | None = None,
    target: GsfTarget | None = None,
    boot_timeout: int = 60,
    on_status: Any | None = None,
) -> None:
    """Ensure Android Instance is running and booted before querying GSF.

    Only invokes `bridge.ensure_instance(cfg)` when the instance is currently stopped.
    Enforces strict ID/slot consistency between `service` and `instance_cfg`.
    """
    if target is not None:
        service = target.service
        instance_cfg = target.config
    if instance_cfg is not None and (
        instance_cfg.id != service.instance_id or instance_cfg.slot != service.slot
    ):
        raise ValueError(
            f"GSF instance mismatch: config=({instance_cfg.id!r}, slot={instance_cfg.slot}) "
            f"!= service=({service.instance_id!r}, slot={service.slot})"
        )

    def _report(msg: str) -> None:
        if callable(on_status):
            on_status(msg)

    _report("Checking Android Instance session…")
    info = await service.get_session_info()
    if info.state != SessionState.RUNNING:
        if bridge is not None:
            _report("Starting Android Instance container via Host Bridge…")
            cfg = instance_cfg or InstanceConfig(
                id=service.instance_id,
                name=service.instance_id,
                slot=service.slot,
            )
            try:
                await bridge.ensure_instance(cfg)
            except Exception as exc:
                raise classify_gsf_error(exc) from exc

        _report("Starting Android Instance session…")
        started = await service.start_session()
        if not started:
            raise GsfError(
                GsfErrorKind.SESSION_START_FAILED,
                "Could not start the Android Instance session.",
                "Check Diagnostics to verify Kernel Binder and Base Image Pool status.",
            )
        _report("Waiting for Android Instance to boot…")
        try:
            await service.wait_for_boot(timeout=boot_timeout)
        except Exception as exc:
            raise classify_gsf_error(exc) from exc


async def retrieve_gsf_id(service: InstanceService, timeout: int = 30) -> str:
    """Retrieve the Google Services Framework (GSF) Android ID for an instance."""
    try:
        gsf_id = await service.get_android_id(timeout=timeout)
    except Exception as exc:
        raise classify_gsf_error(exc) from exc
    if not gsf_id or not str(gsf_id).strip():
        raise GsfError(
            GsfErrorKind.GSF_ID_EMPTY,
            "GSF Android ID has not been generated yet.",
            "Open Google Play Store once inside the Android Instance and retry.",
        )
    return str(gsf_id).strip()


async def clear_google_services(service: InstanceService) -> None:
    """Clear Google Play Services and Play Store data to re-trigger device certification."""
    await service.clear_package_data(list(GOOGLE_SERVICE_PACKAGES))

"""Headless boot/connection state machine for Emulator Window lifecycle (zero GTK/GLib)."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum


class BootPhase(str, Enum):
    IDLE = "idle"
    STARTING_BRIDGE = "starting_bridge"
    WAITING_ANDROID = "waiting_android"
    CONNECTING_DISPLAY = "connecting_display"
    AWAITING_ADB_AUTH = "awaiting_adb_auth"
    READY = "ready"
    ERROR = "error"


class RecoveryAction(str, Enum):
    RETRY = "retry"
    OPEN_DIAGNOSTICS = "open_diagnostics"
    RESTART_INSTANCE = "restart_instance"


@dataclass(frozen=True, slots=True)
class BootState:
    phase: BootPhase
    title: str
    description: str
    busy: bool = False
    error_detail: str = ""
    recovery_actions: tuple[RecoveryAction, ...] = ()

    @property
    def blocks_display(self) -> bool:
        """Whether this boot phase should cover the embedded display with the blocking overlay."""
        return self.phase not in (BootPhase.READY, BootPhase.AWAITING_ADB_AUTH)


_DEFAULT_PHASE_COPY: dict[BootPhase, tuple[str, str, bool]] = {
    BootPhase.IDLE: ("Preparing Android Instance", "Initializing emulator session…", True),
    BootPhase.STARTING_BRIDGE: (
        "Starting Host Bridge",
        "Requesting Android Instance startup from the Host Bridge…",
        True,
    ),
    BootPhase.WAITING_ANDROID: (
        "Booting Android",
        "Waiting for Android system services and ADB to come online…",
        True,
    ),
    BootPhase.CONNECTING_DISPLAY: (
        "Connecting Display",
        "Attaching the Wayland compositor and input stream…",
        True,
    ),
    BootPhase.AWAITING_ADB_AUTH: (
        "Authorize USB Debugging",
        "Tap 'Allow' on the Android screen to authorize USB debugging.",
        True,
    ),
    BootPhase.READY: ("Connected", "", False),
    BootPhase.ERROR: (
        "Could Not Connect to Android Instance",
        "The Android Instance failed to finish booting or connecting.",
        False,
    ),
}


def map_boot_error(exc: Exception, *, operation: str = "start") -> tuple[str, str, str]:
    """Translate BridgeError, SubprocessError, or generic boot/stop exceptions into user-facing copy.

    Returns `(title, description, error_detail)` without importing GTK/GLib.
    """
    default_titles = {
        "start": "Could Not Start Android Instance",
        "restart": "Could Not Restart Android Instance",
        "stop": "Could Not Stop Android Instance",
    }
    title = default_titles.get(operation, default_titles["start"])

    # Duck-type BridgeError to avoid circular imports while keeping core headless.
    if type(exc).__name__ == "BridgeError" or (
        hasattr(exc, "summary") and hasattr(exc, "details") and hasattr(exc, "cancelled")
    ):
        cancelled = bool(getattr(exc, "cancelled", False))
        summary = str(getattr(exc, "summary", "") or str(exc)).strip()
        details = str(getattr(exc, "details", "") or "").strip()
        if cancelled:
            return (
                "Authorization Cancelled",
                summary or "Administrator authorization was cancelled.",
                details if details != summary else "",
            )
        return (
            title,
            summary or "The Host Bridge could not complete the requested operation.",
            details if details != summary else "",
        )

    if isinstance(exc, subprocess.CalledProcessError):
        raw_err = ""
        if isinstance(exc.stderr, bytes):
            raw_err = exc.stderr.decode("utf-8", errors="replace").strip()
        elif isinstance(exc.stderr, str):
            raw_err = exc.stderr.strip()
        if not raw_err:
            if isinstance(exc.output, bytes):
                raw_err = exc.output.decode("utf-8", errors="replace").strip()
            elif isinstance(exc.output, str):
                raw_err = exc.output.strip()
        detail = raw_err or f"Command exited with status {exc.returncode}."
        return (
            title,
            f"A system helper command failed (exit code {exc.returncode}).",
            detail,
        )

    if isinstance(exc, subprocess.SubprocessError):
        detail = str(exc).strip()
        return (
            title,
            "A background system helper command failed or timed out.",
            detail,
        )

    if isinstance(exc, TimeoutError):
        detail = str(exc).strip()
        return (
            "Android Instance Timed Out",
            detail or "Timed out waiting for the Android Instance to respond.",
            detail,
        )

    if isinstance(exc, ConnectionError):
        detail = str(exc).strip()
        return (
            "Android Instance Disconnected",
            detail or "Lost connection to the Android Instance display or input service.",
            detail,
        )

    detail = str(exc).strip()
    return (
        title,
        detail or "An unexpected error occurred while managing this Android Instance.",
        detail,
    )


class BootStateMachine:
    """Tracks Emulator Window boot stages and notifies listeners on transitions."""

    def __init__(self) -> None:
        self._state = self._make_state(BootPhase.IDLE)
        self._listeners: list[Callable[[BootState], None]] = []

    @property
    def state(self) -> BootState:
        return self._state

    def on_change(self, callback: Callable[[BootState], None]) -> None:
        self._listeners.append(callback)

    def transition(
        self,
        phase: BootPhase,
        *,
        title: str | None = None,
        description: str | None = None,
        error_detail: str = "",
        recovery_actions: tuple[RecoveryAction, ...] = (),
    ) -> BootState:
        self._state = self._make_state(
            phase,
            title=title,
            description=description,
            error_detail=error_detail,
            recovery_actions=recovery_actions,
        )
        for cb in list(self._listeners):
            cb(self._state)
        return self._state

    def fail(
        self,
        description: str,
        *,
        title: str | None = None,
        error_detail: str = "",
    ) -> BootState:
        return self.transition(
            BootPhase.ERROR,
            title=title,
            description=description,
            error_detail=error_detail,
            recovery_actions=(
                RecoveryAction.RETRY,
                RecoveryAction.RESTART_INSTANCE,
                RecoveryAction.OPEN_DIAGNOSTICS,
            ),
        )

    @staticmethod
    def _make_state(
        phase: BootPhase,
        *,
        title: str | None = None,
        description: str | None = None,
        error_detail: str = "",
        recovery_actions: tuple[RecoveryAction, ...] = (),
    ) -> BootState:
        def_title, def_desc, busy = _DEFAULT_PHASE_COPY[phase]
        return BootState(
            phase=phase,
            title=title if title is not None else def_title,
            description=description if description is not None else def_desc,
            busy=busy,
            error_detail=error_detail,
            recovery_actions=recovery_actions,
        )

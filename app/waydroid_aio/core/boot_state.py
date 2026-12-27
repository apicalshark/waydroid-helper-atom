"""Headless boot/connection state machine for Emulator Window lifecycle (zero GTK/GLib)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum


class BootPhase(str, Enum):
    IDLE = "idle"
    STARTING_BRIDGE = "starting_bridge"
    WAITING_ANDROID = "waiting_android"
    CONNECTING_DISPLAY = "connecting_display"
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


_DEFAULT_PHASE_COPY: dict[BootPhase, tuple[str, str, bool]] = {
    BootPhase.IDLE: ("Preparing Android Instance", "Initializing emulator session…", True),
    BootPhase.STARTING_BRIDGE: (
        "Starting Host Bridge",
        "Requesting container startup from the Host Bridge…",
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
    BootPhase.READY: ("Connected", "", False),
    BootPhase.ERROR: (
        "Could Not Connect to Android Instance",
        "The Android Instance failed to finish booting or connecting.",
        False,
    ),
}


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

    def fail(self, description: str, *, error_detail: str = "") -> BootState:
        return self.transition(
            BootPhase.ERROR,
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

"""Headless single-flight transfer controller with monotonic generation tokens (zero GTK)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any


@dataclass
class TransferState:
    """Observable state of the active single-flight transfer."""

    active: bool = False
    kind: str = ""  # "export" | "import" | "ota" | ""
    label: str = ""
    generation: int = 0
    cancelled: bool = False


class SingleFlightTransferController:
    """Coordinates single-flight long-running transfers (archive export/import, OTA download).

    Guarantees:
    - At most one transfer runs at a time; concurrent starts are rejected cleanly.
    - Monotonic generation tokens prevent stale completion/error callbacks from mutating UI.
    - Supports explicit cancellation (including window close-time cancellation).
    - Supports optional pre-flight guard (e.g., pre-export mount re-check or OTA variant guard).
    """

    def __init__(
        self,
        *,
        on_state_changed: Callable[[TransferState], Any] | None = None,
    ) -> None:
        self._on_state_changed = on_state_changed
        self._state = TransferState()
        self._task: asyncio.Task[Any] | None = None
        self._cancel_event = asyncio.Event()

    @property
    def state(self) -> TransferState:
        return self._state

    @property
    def is_busy(self) -> bool:
        return self._state.active and self._task is not None and not self._task.done()

    @property
    def generation(self) -> int:
        return self._state.generation

    @property
    def cancel_event(self) -> asyncio.Event:
        return self._cancel_event

    def _emit(self) -> None:
        if callable(self._on_state_changed):
            try:
                self._on_state_changed(self._state)
            except Exception:
                pass

    def start(
        self,
        kind: str,
        label: str,
        coro_factory: Callable[[int, asyncio.Event], Awaitable[Any]],
        *,
        preflight: Callable[[], Awaitable[None]] | None = None,
        on_success: Callable[[Any], Any] | None = None,
        on_error: Callable[[Exception], Any] | None = None,
        on_cancelled: Callable[[], Any] | None = None,
    ) -> int | None:
        """Start a single-flight transfer. Returns its generation token, or None if already busy."""
        if self.is_busy:
            return None

        gen = self._state.generation + 1
        self._cancel_event = asyncio.Event()
        self._state = TransferState(
            active=True,
            kind=kind,
            label=label,
            generation=gen,
            cancelled=False,
        )
        self._emit()

        async def _runner() -> None:
            try:
                if preflight is not None:
                    await preflight()
                if self._cancel_event.is_set() or self._state.generation != gen:
                    raise asyncio.CancelledError()
                result = await coro_factory(gen, self._cancel_event)
                if self._cancel_event.is_set() or self._state.generation != gen:
                    raise asyncio.CancelledError()
                if callable(on_success):
                    on_success(result)
            except asyncio.CancelledError:
                if self._state.generation == gen and callable(on_cancelled):
                    on_cancelled()
            except Exception as exc:
                if self._state.generation == gen:
                    if self._cancel_event.is_set():
                        if callable(on_cancelled):
                            on_cancelled()
                    elif callable(on_error):
                        on_error(exc)
            finally:
                if self._state.generation == gen:
                    self._state = TransferState(
                        active=False,
                        kind="",
                        label="",
                        generation=gen,
                        cancelled=self._cancel_event.is_set(),
                    )
                    self._task = None
                    self._emit()

        self._task = asyncio.create_task(_runner())
        return gen

    def cancel(self) -> bool:
        """Cancel the currently active transfer, if any."""
        if not self.is_busy:
            return False
        self._cancel_event.set()
        self._state.cancelled = True
        if self._task is not None and not self._task.done():
            self._task.cancel()
        self._emit()
        return True

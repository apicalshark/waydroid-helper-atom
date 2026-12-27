"""Abstract pointer-lock contract used by FPS Aim/Fire controls without X11/Wayland platform deps."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import Any


class PlatformBase(ABC):
    """Abstract pointer-lock interface optionally provided by an embedded host window."""

    def __init__(self, widget: Any) -> None:
        self.widget = widget

    @abstractmethod
    def cleanup(self) -> None:
        """Release any platform pointer-lock resources."""

    @abstractmethod
    def lock_pointer(self) -> bool:
        """Lock the pointer for relative motion delivery."""

    @abstractmethod
    def unlock_pointer(self) -> bool:
        """Release the pointer lock."""

    @abstractmethod
    def is_pointer_locked(self) -> bool:
        """Return True if the pointer is currently locked."""

    @abstractmethod
    def set_relative_pointer_callback(
        self, callback: Callable[[float, float, float, float], None] | None
    ) -> None:
        """Register or clear the relative pointer motion callback."""

    def set_pointer_unlocked_callback(
        self, callback: Callable[[], None] | None
    ) -> None:
        """Optional callback invoked when the compositor unlocks the pointer."""
        return None


def get_platform(widget: Any) -> PlatformBase | None:
    """Return a pointer-lock provider attached to `widget`, or None when unavailable."""
    provider = getattr(widget, "get_pointer_lock", None)
    if callable(provider):
        return provider()
    return None

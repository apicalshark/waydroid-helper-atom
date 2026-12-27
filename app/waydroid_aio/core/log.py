"""Headless stdlib logging with bounded in-memory ring buffer for diagnostics (zero GTK/GLib)."""

from __future__ import annotations

import logging
import os
import sys
from collections import deque

LOGGER_NAME = "waydroid_aio"
_RING_BUFFER_CAPACITY = 500


class RingBufferHandler(logging.Handler):
    """Bounded in-memory log ring buffer for one-click Diagnostics export."""

    def __init__(self, capacity: int = _RING_BUFFER_CAPACITY) -> None:
        super().__init__()
        self._records: deque[str] = deque(maxlen=capacity)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._records.append(self.format(record))
        except Exception:
            self.handleError(record)

    def snapshot(self) -> list[str]:
        return list(self._records)


_ring_handler = RingBufferHandler()


def get_recent_logs(limit: int | None = None) -> list[str]:
    """Return the most recent formatted log lines from the in-memory ring buffer."""
    lines = _ring_handler.snapshot()
    if limit is not None and limit > 0:
        return lines[-limit:]
    return lines


def _configure_logger() -> logging.Logger:
    log = logging.getLogger(LOGGER_NAME)
    formatter = logging.Formatter(
        "[%(levelname)s][%(asctime)s][%(name)s][%(filename)s:%(lineno)d] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    if not log.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(formatter)
        log.addHandler(handler)
        _ring_handler.setFormatter(formatter)
        log.addHandler(_ring_handler)
        log.propagate = False

    level_name = os.environ.get("LOG_LEVEL", "INFO").strip().upper() or "INFO"
    level = getattr(logging, level_name, logging.INFO)
    log.setLevel(level)
    return log


logger: logging.Logger = _configure_logger()

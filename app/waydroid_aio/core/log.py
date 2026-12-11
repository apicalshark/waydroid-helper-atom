"""Headless stdlib logging for Waydroid AIO Desktop (zero GTK/GLib)."""

from __future__ import annotations

import logging
import os
import sys

LOGGER_NAME = "waydroid_aio"


def _configure_logger() -> logging.Logger:
    log = logging.getLogger(LOGGER_NAME)
    if not log.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(
            logging.Formatter(
                "[%(levelname)s][%(asctime)s][%(name)s][%(filename)s:%(lineno)d] %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            )
        )
        log.addHandler(handler)
        log.propagate = False

    level_name = os.environ.get("LOG_LEVEL", "INFO").strip().upper() or "INFO"
    level = getattr(logging, level_name, logging.INFO)
    log.setLevel(level)
    return log


logger: logging.Logger = _configure_logger()

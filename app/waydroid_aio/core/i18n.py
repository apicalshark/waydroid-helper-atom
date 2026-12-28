"""Headless gettext/locale initialization for Waydroid AIO Desktop."""

from __future__ import annotations

import gettext
import locale
import os

from waydroid_aio.build_features import LOCALEDIR

DOMAIN = "waydroid-aio"


def init_i18n(
    localedir: str | os.PathLike[str] | None = None,
    domain: str = DOMAIN,
) -> str:
    """Bind the gettext translation domain and locale without importing GI/GTK."""
    resolved = os.fspath(localedir) if localedir is not None else str(LOCALEDIR)
    try:
        locale.setlocale(locale.LC_ALL, "")
    except locale.Error:
        pass
    if hasattr(locale, "bindtextdomain"):
        try:
            locale.bindtextdomain(domain, resolved)
            locale.textdomain(domain)
        except Exception:
            pass
    gettext.bindtextdomain(domain, resolved)
    gettext.textdomain(domain)
    return resolved

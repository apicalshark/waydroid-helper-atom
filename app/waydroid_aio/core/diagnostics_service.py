"""Headless Diagnostics summary and support bundle exporter (zero GTK/GLib)."""

from __future__ import annotations

import json
import os
import platform
import shutil
import tarfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .host import aio_home_dir
from .instance_store import InstanceStore
from .log import get_recent_logs


@dataclass(frozen=True, slots=True)
class DiagnosticCheck:
    """One diagnostic check item displayed in the Diagnostics dialog."""

    name: str
    status: str  # "ok", "warn", "error"
    detail: str


def _check_binder() -> DiagnosticCheck:
    if (
        Path("/dev/binderfs/binder-control").exists()
        or Path("/dev/binder").exists()
        or (
            Path("/proc/filesystems").is_file()
            and "binder" in Path("/proc/filesystems").read_text(encoding="utf-8", errors="ignore")
        )
    ):
        return DiagnosticCheck("Kernel Binder", "ok", "Binder kernel support detected")
    return DiagnosticCheck(
        "Kernel Binder",
        "error",
        "No binder device or kernel module detected (/dev/binderfs/binder-control missing)",
    )


def _resolve_bwrap() -> str | None:
    appdir = os.environ.get("WAYDROID_AIO_APPDIR") or os.environ.get("APPDIR")
    if appdir:
        candidate = Path(appdir) / "bin" / "bwrap"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return shutil.which("bwrap")


def _check_bwrap() -> DiagnosticCheck:
    bwrap = _resolve_bwrap()
    if bwrap:
        return DiagnosticCheck("Extension Sandbox (bwrap)", "ok", f"Available: {bwrap}")
    return DiagnosticCheck(
        "Extension Sandbox (bwrap)",
        "warn",
        "bubblewrap (bwrap) not found; extension package builds require bwrap and will fail closed",
    )


def _check_tools() -> DiagnosticCheck:
    found = [t for t in ("adb", "pkexec", "bwrap") if shutil.which(t)]
    missing = [t for t in ("adb", "pkexec") if not shutil.which(t)]
    if missing:
        return DiagnosticCheck(
            "Host Tools",
            "warn",
            f"Found: {', '.join(found) or 'none'} · Missing: {', '.join(missing)}",
        )
    return DiagnosticCheck("Host Tools", "ok", f"Available: {', '.join(found)}")


def _check_base_images(store: InstanceStore) -> DiagnosticCheck:
    if store.has_base_images():
        return DiagnosticCheck("Base Image Pool", "ok", str(store.image_pool_dir))
    return DiagnosticCheck(
        "Base Image Pool",
        "warn",
        f"system.img / vendor.img not found in {store.image_pool_dir}",
    )


def collect_diagnostics_summary(aio_home: Path | None = None) -> dict[str, Any]:
    """Collect a structured, privacy-safe diagnostics snapshot (sync, call in thread if needed)."""
    home = aio_home or aio_home_dir()
    store = InstanceStore(aio_home=home)
    checks = [
        _check_binder(),
        _check_bwrap(),
        _check_tools(),
        _check_base_images(store),
    ]
    instances = [
        {
            "id": cfg.id,
            "name": cfg.name,
            "slot": cfg.slot,
            "width": cfg.width,
            "height": cfg.height,
            "dpi": cfg.dpi,
            "has_images": store.has_images_for(cfg.id),
        }
        for cfg in store.list_instances()
    ]
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "platform": platform.platform(),
        "python": platform.python_version(),
        "aio_home": str(home),
        "session_type": os.environ.get("XDG_SESSION_TYPE", "unknown"),
        "renderer": os.environ.get("WAYDROID_AIO_ACTIVE_RENDERER", "auto"),
        "present_mode": os.environ.get("WAYDROID_AIO_ACTIVE_PRESENT_MODE", "auto"),
        "checks": [{"name": c.name, "status": c.status, "detail": c.detail} for c in checks],
        "instances": instances,
        "recent_logs": get_recent_logs(200),
    }


def export_diagnostics_bundle(dest_path: Path, aio_home: Path | None = None) -> Path:
    """Write a compressed `.tar.gz` diagnostics bundle containing summary JSON and recent logs."""
    summary = collect_diagnostics_summary(aio_home=aio_home)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_suffix(dest_path.suffix + ".tmp")

    import io

    summary_bytes = json.dumps(summary, indent=2, ensure_ascii=False).encode("utf-8")
    logs_bytes = ("\n".join(summary["recent_logs"]) + "\n").encode("utf-8")

    try:
        with tarfile.open(tmp_path, "w:gz") as tf:
            for name, payload in (
                ("diagnostics.json", summary_bytes),
                ("recent.log", logs_bytes),
            ):
                info = tarfile.TarInfo(name=name)
                info.size = len(payload)
                tf.addfile(info, io.BytesIO(payload))
        os.replace(tmp_path, dest_path)
    finally:
        tmp_path.unlink(missing_ok=True)
    return dest_path

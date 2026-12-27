"""Headless Diagnostics summary and support bundle exporter (zero GTK/GLib)."""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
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
    check_id: str = ""
    remediation: str = ""


def _check_binder() -> DiagnosticCheck:
    if (
        Path("/dev/binderfs/binder-control").exists()
        or Path("/dev/binder").exists()
        or (
            Path("/proc/filesystems").is_file()
            and "binder" in Path("/proc/filesystems").read_text(encoding="utf-8", errors="ignore")
        )
    ):
        return DiagnosticCheck(
            "Kernel Binder",
            "ok",
            "Binder kernel support detected",
            check_id="binder",
        )
    return DiagnosticCheck(
        "Kernel Binder",
        "error",
        "No binder device or kernel module detected (/dev/binderfs/binder-control missing)",
        check_id="binder",
        remediation="Install a binder-enabled kernel (e.g. linux-zen or binder_linux-dkms) and reboot.",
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
        return DiagnosticCheck(
            "Extension Sandbox (bwrap)",
            "ok",
            f"Available: {bwrap}",
            check_id="bwrap",
        )
    return DiagnosticCheck(
        "Extension Sandbox (bwrap)",
        "warn",
        "bubblewrap (bwrap) not found; extension package builds require bwrap and will fail closed",
        check_id="bwrap",
        remediation="Install the 'bubblewrap' package on your Linux host.",
    )


def _check_tools() -> DiagnosticCheck:
    found = [t for t in ("adb", "pkexec", "bwrap") if shutil.which(t)]
    missing = [t for t in ("adb", "pkexec") if not shutil.which(t)]
    if missing:
        return DiagnosticCheck(
            "Host Tools",
            "warn",
            f"Found: {', '.join(found) or 'none'} · Missing: {', '.join(missing)}",
            check_id="tools",
            remediation=f"Install missing host tools: {', '.join(missing)}.",
        )
    return DiagnosticCheck(
        "Host Tools",
        "ok",
        f"Available: {', '.join(found)}",
        check_id="tools",
    )


def _check_base_images(store: InstanceStore) -> DiagnosticCheck:
    if store.has_base_images():
        return DiagnosticCheck(
            "Base Image Pool",
            "ok",
            str(store.image_pool_dir),
            check_id="base_images",
        )
    return DiagnosticCheck(
        "Base Image Pool",
        "warn",
        f"system.img / vendor.img not found in {store.image_pool_dir}",
        check_id="base_images",
        remediation="Open Base Images in Instance Manager to download Android system and vendor images.",
    )


def _run_diag_cmd(argv: list[str], *, timeout: float = 5.0, max_lines: int = 120) -> str:
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
        out = (proc.stdout or proc.stderr or "").strip()
        lines = out.splitlines()
        if len(lines) > max_lines:
            lines = lines[-max_lines:]
        return "\n".join(lines)
    except (OSError, subprocess.TimeoutExpired):
        return ""


def collect_waydroid_status() -> str:
    """Collect `waydroid status` output if available (non-blocking, bounded timeout)."""
    wd = shutil.which("waydroid")
    if not wd:
        return ""
    return _run_diag_cmd([wd, "status"], timeout=4.0, max_lines=40)


def collect_waydroid_log(max_lines: int = 120) -> str:
    """Collect bounded `waydroid log` output if available."""
    wd = shutil.which("waydroid")
    if not wd:
        return ""
    return _run_diag_cmd([wd, "log", "-n", str(max_lines)], timeout=4.0, max_lines=max_lines)


def collect_android_logcat(serial: str | None, max_lines: int = 150) -> str:
    """Collect bounded Android `logcat -d -t <N>` when an ADB serial is available."""
    if not serial:
        return ""
    adb = shutil.which("adb")
    if not adb:
        return ""
    return _run_diag_cmd(
        [adb, "-s", serial, "logcat", "-d", "-t", str(max_lines)],
        timeout=5.0,
        max_lines=max_lines,
    )


def run_single_check(check_id: str, aio_home: Path | None = None) -> DiagnosticCheck | None:
    """Re-run a single diagnostic check by `check_id` for inline retry."""
    home = aio_home or aio_home_dir()
    if check_id == "binder":
        return _check_binder()
    if check_id == "bwrap":
        return _check_bwrap()
    if check_id == "tools":
        return _check_tools()
    if check_id == "base_images":
        return _check_base_images(InstanceStore(aio_home=home))
    return None


def collect_diagnostics_summary(
    aio_home: Path | None = None,
    *,
    serial: str | None = None,
    include_system_logs: bool = False,
) -> dict[str, Any]:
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
    summary: dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "platform": platform.platform(),
        "python": platform.python_version(),
        "aio_home": str(home),
        "session_type": os.environ.get("XDG_SESSION_TYPE", "unknown"),
        "renderer": os.environ.get("WAYDROID_AIO_ACTIVE_RENDERER", "auto"),
        "present_mode": os.environ.get("WAYDROID_AIO_ACTIVE_PRESENT_MODE", "auto"),
        "checks": [
            {
                "id": c.check_id,
                "name": c.name,
                "status": c.status,
                "detail": c.detail,
                "remediation": c.remediation,
            }
            for c in checks
        ],
        "instances": instances,
        "recent_logs": get_recent_logs(200),
    }
    if include_system_logs:
        summary["waydroid_status"] = collect_waydroid_status()
        summary["waydroid_log"] = collect_waydroid_log()
        summary["android_logcat"] = collect_android_logcat(serial)
    return summary


def export_diagnostics_bundle(
    dest_path: Path,
    aio_home: Path | None = None,
    *,
    serial: str | None = None,
) -> Path:
    """Write a compressed `.tar.gz` diagnostics bundle containing summary JSON and recent logs."""
    summary = collect_diagnostics_summary(
        aio_home=aio_home,
        serial=serial,
        include_system_logs=True,
    )
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_suffix(dest_path.suffix + ".tmp")

    import io

    summary_bytes = json.dumps(summary, indent=2, ensure_ascii=False).encode("utf-8")
    logs_bytes = ("\n".join(summary["recent_logs"]) + "\n").encode("utf-8")
    entries: list[tuple[str, bytes]] = [
        ("diagnostics.json", summary_bytes),
        ("recent.log", logs_bytes),
    ]
    for fname, key in (
        ("waydroid-status.txt", "waydroid_status"),
        ("waydroid.log", "waydroid_log"),
        ("logcat.txt", "android_logcat"),
    ):
        text = str(summary.get(key) or "").strip()
        if text:
            entries.append((fname, (text + "\n").encode("utf-8")))

    try:
        with tarfile.open(tmp_path, "w:gz") as tf:
            for name, payload in entries:
                info = tarfile.TarInfo(name=name)
                info.size = len(payload)
                tf.addfile(info, io.BytesIO(payload))
        os.replace(tmp_path, dest_path)
    finally:
        tmp_path.unlink(missing_ok=True)
    return dest_path

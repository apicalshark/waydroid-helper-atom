"""Headless Diagnostics summary and support bundle exporter (zero GTK/GLib)."""

from __future__ import annotations

import getpass
import io
import json
import os
import platform
import re
import shutil
import subprocess
import tarfile
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .atomic_fs import atomic_write_stream
from .host import aio_home_dir
from .instance_store import InstanceStore
from .log import get_recent_logs

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)(authorization\s*:\s*(?:bearer|basic)\s+)[^\s,;\"']+"), r"\1<REDACTED>"),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{12,}"), r"\1<REDACTED>"),
    (
        re.compile(
            r"(?i)\b(token|access_token|refresh_token|api[_-]?key|password|passwd|secret|cookie|gsf[_-]?id|android[_-]?id)\s*([=:])\s*([^\s,;\"'&]+)"
        ),
        r"\1\2<REDACTED>",
    ),
    (re.compile(r"/run/user/\d+"), "/run/user/<UID>"),
    (re.compile(r"/(?:home|Users)/[A-Za-z0-9._-]+"), "/home/<USER>"),
)


def redact_sensitive_text(
    text: str,
    *,
    aio_home: Path | None = None,
    extra_replacements: Sequence[tuple[str, str]] = (),
) -> str:
    """Deterministically redact host home paths, usernames, UIDs, and secret tokens."""
    if not text:
        return text
    result = text
    replacements: list[tuple[str, str]] = []
    if aio_home is not None:
        replacements.append((str(aio_home), "<AIO_HOME>"))
        try:
            resolved_aio = str(aio_home.expanduser().resolve())
            if resolved_aio != str(aio_home):
                replacements.append((resolved_aio, "<AIO_HOME>"))
        except OSError:
            pass
    try:
        home_str = str(Path.home())
        if home_str and home_str != "/":
            replacements.append((home_str, "<HOME>"))
    except Exception:
        pass
    replacements.extend(extra_replacements)
    # Apply longest paths first so `<AIO_HOME>` inside `<HOME>` matches deterministically.
    for needle, token in sorted(replacements, key=lambda item: len(item[0]), reverse=True):
        if needle:
            result = result.replace(needle, token)
    for pattern, repl in _SECRET_PATTERNS:
        result = pattern.sub(repl, result)
    try:
        user = os.environ.get("USER") or getpass.getuser()
    except Exception:
        user = ""
    if user and len(user) >= 3 and user not in ("root", "user", "home"):
        result = re.sub(rf"\b{re.escape(user)}\b", "<USER>", result)
    return result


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
        "aio_home": redact_sensitive_text(str(home), aio_home=home),
        "session_type": os.environ.get("XDG_SESSION_TYPE", "unknown"),
        "renderer": os.environ.get("WAYDROID_AIO_ACTIVE_RENDERER", "auto"),
        "present_mode": os.environ.get("WAYDROID_AIO_ACTIVE_PRESENT_MODE", "auto"),
        "checks": [
            {
                "id": c.check_id,
                "name": c.name,
                "status": c.status,
                "detail": redact_sensitive_text(c.detail, aio_home=home),
                "remediation": redact_sensitive_text(c.remediation, aio_home=home),
            }
            for c in checks
        ],
        "instances": instances,
        "recent_logs": [
            redact_sensitive_text(line, aio_home=home) for line in get_recent_logs(200)
        ],
    }
    if include_system_logs:
        summary["waydroid_status"] = redact_sensitive_text(collect_waydroid_status(), aio_home=home)
        summary["waydroid_log"] = redact_sensitive_text(collect_waydroid_log(), aio_home=home)
        summary["android_logcat"] = redact_sensitive_text(
            collect_android_logcat(serial), aio_home=home
        )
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

    with atomic_write_stream(dest_path) as raw_fh:
        with tarfile.open(fileobj=raw_fh, mode="w:gz") as tf:
            for name, payload in entries:
                info = tarfile.TarInfo(name=name)
                info.size = len(payload)
                tf.addfile(info, io.BytesIO(payload))
    return dest_path

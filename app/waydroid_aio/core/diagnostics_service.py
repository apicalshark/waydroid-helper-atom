"""Headless Diagnostics summary and support bundle exporter (zero GTK/GLib)."""

from __future__ import annotations

import asyncio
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
from .host import (
    adb_environment,
    aio_home_dir,
    bundled_environment,
    bundled_tool_path,
    host_command,
    host_environment,
)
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
    fix_action: str = ""  # "", "copy_binder_cmd", "open_images", "restart_bridge"


def detect_binder_support() -> tuple[bool, str]:
    """Detect Linux kernel binder device or binderfs filesystem support."""
    for dev in (
        "/dev/binderfs/binder-control",
        "/dev/binder",
        "/dev/anbox-binder",
        "/dev/vndbinder",
    ):
        if Path(dev).exists():
            return True, f"Detected ({dev})"
    try:
        fs_path = Path("/proc/filesystems")
        if fs_path.is_file() and "binder" in fs_path.read_text(encoding="utf-8", errors="ignore"):
            return True, "Detected (binderfs filesystem registered)"
    except OSError:
        pass
    return (
        False,
        "No binder device or kernel module detected (/dev/binderfs/binder-control missing)",
    )


def _check_binder() -> DiagnosticCheck:
    detected, detail = detect_binder_support()
    if detected:
        return DiagnosticCheck(
            "Kernel Binder",
            "ok",
            detail,
            check_id="binder",
        )
    return DiagnosticCheck(
        "Kernel Binder",
        "error",
        detail,
        check_id="binder",
        remediation="Install a binder-enabled kernel (e.g. linux-zen or binder_linux-dkms) and reboot.",
        fix_action="copy_binder_cmd",
    )


def _resolve_bwrap() -> str | None:
    from .extensions.manager import resolve_bwrap_binary

    return resolve_bwrap_binary()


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
        "bubblewrap (bwrap) unavailable or blocked from creating user namespaces; extension builds will fail closed",
        check_id="bwrap",
        remediation="Install the 'bubblewrap' package on your Linux host and ensure unprivileged user namespaces are allowed.",
    )


def _check_tools() -> DiagnosticCheck:
    host_path = host_environment(system_path=True).get("PATH", "")
    adb_path = adb_environment().get("PATH", "")
    has_adb = bool(bundled_tool_path("adb") or shutil.which("adb", path=adb_path))
    has_pkexec = bool(shutil.which("pkexec", path=host_path))
    has_bwrap = bool(shutil.which("bwrap", path=host_path))
    tool_status = (("adb", has_adb), ("pkexec", has_pkexec), ("bwrap", has_bwrap))
    found = [t for t, ok in tool_status if ok]
    missing = [t for t, ok in tool_status[:2] if not ok]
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
        fix_action="open_images",
    )


def _check_gpu() -> DiagnosticCheck:
    render_nodes = sorted(Path("/dev/dri").glob("renderD*")) if Path("/dev/dri").is_dir() else []
    if render_nodes:
        nodes_csv = ", ".join(p.name for p in render_nodes[:4])
        return DiagnosticCheck(
            "GPU Acceleration (/dev/dri)",
            "ok",
            f"Render node(s) detected: {nodes_csv}",
            check_id="gpu",
        )
    return DiagnosticCheck(
        "GPU Acceleration (/dev/dri)",
        "warn",
        "No /dev/dri/renderD* nodes detected; Android may fall back to software rendering.",
        check_id="gpu",
        remediation="Ensure GPU drivers are installed and your user belongs to the 'render' or 'video' group.",
    )


def _check_wayland() -> DiagnosticCheck:
    session_type = (os.environ.get("XDG_SESSION_TYPE") or "").strip().lower()
    wayland_disp = (os.environ.get("WAYLAND_DISPLAY") or "").strip()
    if wayland_disp:
        return DiagnosticCheck(
            "Wayland Compositor",
            "ok",
            f"Active ({wayland_disp}, session={session_type or 'wayland'})",
            check_id="wayland",
        )
    if session_type == "x11" or os.environ.get("DISPLAY"):
        return DiagnosticCheck(
            "Wayland Compositor",
            "warn",
            "Running under X11 (WAYLAND_DISPLAY unset); nested compositor or Wayland session recommended.",
            check_id="wayland",
            remediation="Switch to a Wayland desktop session or ensure Cage/Weston is available.",
        )
    return DiagnosticCheck(
        "Wayland Compositor",
        "warn",
        "No Wayland or X11 display detected in environment.",
        check_id="wayland",
        remediation="Launch Waydroid AIO inside an active Wayland desktop session.",
    )


def _check_host_bridge(home: Path) -> DiagnosticCheck:
    from .host import aio_home_runtime_dir

    sock_path = aio_home_runtime_dir(home) / "bridge.sock"
    if sock_path.exists():
        return DiagnosticCheck(
            "Host Bridge",
            "ok",
            f"Session socket present ({sock_path.name})",
            check_id="host_bridge",
        )
    return DiagnosticCheck(
        "Host Bridge",
        "ok",
        "Idle (starts on demand when launching or stopping an Android Instance)",
        check_id="host_bridge",
    )


def _check_disk_space(home: Path) -> DiagnosticCheck:
    target = home if home.exists() else home.parent
    try:
        usage = shutil.disk_usage(target)
        free_gb = usage.free / (1024**3)
        if free_gb < 2.0:
            return DiagnosticCheck(
                "Host Disk Space",
                "error",
                f"Critically low free space: {free_gb:.1f} GB available",
                check_id="disk",
                remediation="Free at least 4 GB of disk space for Android images and instance overlays.",
            )
        if free_gb < 6.0:
            return DiagnosticCheck(
                "Host Disk Space",
                "warn",
                f"Low free space: {free_gb:.1f} GB available",
                check_id="disk",
                remediation="Keep at least 6 GB free for smooth Android Instance operation and backups.",
            )
        return DiagnosticCheck(
            "Host Disk Space",
            "ok",
            f"{free_gb:.1f} GB free",
            check_id="disk",
        )
    except OSError as exc:
        return DiagnosticCheck(
            "Host Disk Space",
            "warn",
            f"Could not inspect disk space: {exc}",
            check_id="disk",
        )


def _run_diag_cmd(
    argv: list[str],
    *,
    timeout: float = 5.0,
    max_lines: int = 120,
    env: dict[str, str] | None = None,
    use_host_command: bool = True,
) -> str:
    run_env = env if env is not None else host_environment(system_path=True)
    cmd = host_command(*argv) if use_host_command else argv
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
            env=run_env,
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
    env = bundled_environment()
    wd = bundled_tool_path("waydroid") or shutil.which("waydroid", path=env.get("PATH", ""))
    if not wd:
        return ""
    return _run_diag_cmd([wd, "status"], timeout=4.0, max_lines=40, env=env)


def collect_waydroid_log(max_lines: int = 120) -> str:
    """Collect bounded `waydroid log` output if available."""
    env = bundled_environment()
    wd = bundled_tool_path("waydroid") or shutil.which("waydroid", path=env.get("PATH", ""))
    if not wd:
        return ""
    return _run_diag_cmd(
        [wd, "log", "-n", str(max_lines)],
        timeout=4.0,
        max_lines=max_lines,
        env=env,
    )


def collect_android_logcat(serial: str | None, max_lines: int = 150) -> str:
    """Collect bounded Android `logcat -d -t <N>` when an ADB serial is available."""
    if not serial:
        return ""
    env = adb_environment()
    adb = bundled_tool_path("adb") or shutil.which("adb", path=env.get("PATH", ""))
    if not adb:
        return ""
    return _run_diag_cmd(
        [adb, "-s", serial, "logcat", "-d", "-t", str(max_lines)],
        timeout=5.0,
        max_lines=max_lines,
        env=env,
        use_host_command=False,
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
    if check_id == "gpu":
        return _check_gpu()
    if check_id == "wayland":
        return _check_wayland()
    if check_id == "host_bridge":
        return _check_host_bridge(home)
    if check_id == "disk":
        return _check_disk_space(home)
    return None


def collect_fast_checks(aio_home: Path | None = None) -> list[DiagnosticCheck]:
    """Stage 1: collect all fast host & pool checks immediately (no slow logcat/waydroid calls)."""
    home = aio_home or aio_home_dir()
    store = InstanceStore(aio_home=home)
    return [
        _check_binder(),
        _check_gpu(),
        _check_wayland(),
        _check_host_bridge(home),
        _check_bwrap(),
        _check_tools(),
        _check_base_images(store),
        _check_disk_space(home),
    ]


def filter_log_lines(text: str, *, query: str = "", severity: str = "all") -> str:
    """Filter multi-line log output by case-insensitive substring query and severity level."""
    if not text:
        return ""
    q = query.strip().casefold()
    sev = severity.strip().lower()
    out: list[str] = []
    for line in text.splitlines():
        low = line.casefold()
        if q and q not in low:
            continue
        if sev == "error":
            if not any(
                tok in low for tok in ("error", "fatal", "exception", "traceback", " e/", " f/")
            ):
                continue
        elif sev == "warn":
            if not any(
                tok in low for tok in ("warn", "error", "fatal", "exception", " w/", " e/", " f/")
            ):
                continue
        elif sev == "info":
            if any(tok in low for tok in ("debug", " d/", " v/")):
                continue
        out.append(line)
    return "\n".join(out)


async def collect_instance_logs_async(
    aio_home: Path | None = None,
    *,
    serial: str | None = None,
) -> dict[str, str]:
    """Stage 2: collect app, waydroid, and Android logs concurrently in worker threads."""
    home = aio_home or aio_home_dir()
    app_logs_coro = asyncio.to_thread(
        lambda: "\n".join(
            redact_sensitive_text(line, aio_home=home) for line in get_recent_logs(250)
        )
    )
    wd_status_coro = asyncio.to_thread(
        lambda: redact_sensitive_text(collect_waydroid_status(), aio_home=home)
    )
    wd_log_coro = asyncio.to_thread(
        lambda: redact_sensitive_text(collect_waydroid_log(), aio_home=home)
    )
    logcat_coro = asyncio.to_thread(
        lambda: redact_sensitive_text(collect_android_logcat(serial), aio_home=home)
    )
    app_logs, wd_status, wd_log, logcat = await asyncio.gather(
        app_logs_coro,
        wd_status_coro,
        wd_log_coro,
        logcat_coro,
        return_exceptions=True,
    )
    return {
        "app": app_logs
        if isinstance(app_logs, str)
        else f"[Error collecting app logs: {app_logs}]",
        "waydroid": "\n\n".join(
            part
            for part in (
                f"=== waydroid status ===\n{wd_status}"
                if isinstance(wd_status, str) and wd_status.strip()
                else "",
                f"=== waydroid.log ===\n{wd_log}"
                if isinstance(wd_log, str) and wd_log.strip()
                else "",
            )
            if part
        ),
        "android": logcat if isinstance(logcat, str) else f"[Error collecting logcat: {logcat}]",
    }


def collect_diagnostics_summary(
    aio_home: Path | None = None,
    *,
    serial: str | None = None,
    include_system_logs: bool = False,
) -> dict[str, Any]:
    """Collect a structured, privacy-safe diagnostics snapshot (sync, call in thread if needed)."""
    home = aio_home or aio_home_dir()
    store = InstanceStore(aio_home=home)
    checks = collect_fast_checks(home)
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
                "fix_action": c.fix_action,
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

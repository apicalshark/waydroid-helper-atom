"""Headless Extensions Manager scoped to an Android Instance and BridgeClient (zero GTK/GLib)."""

from __future__ import annotations

import asyncio
import os
import platform
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from gettext import gettext as _
from pathlib import Path, PurePosixPath
from typing import Any

from ..atomic_fs import atomic_write_json
from ..bridge_client import BridgeClient
from ..host import bundled_environment, host_environment
from ..instance_store import InstanceConfig
from ..log import logger
from ..subprocess_manager import SubprocessManager
from .downloader import ExtensionDownloader
from .hooks import (
    ExecutionPlan,
    build_install_execution_plan,
    build_uninstall_execution_plan,
    resolve_installed_apk_data_paths,
)
from .models import (
    Catalog,
    Category,
    CompatibilityReport,
    ConflictInfo,
    Extension,
    ExtensionCancelledError,
    ExtensionManagerState,
    InstalledPackage,
    OperationKind,
    OperationPlan,
    Release,
    Variant,
)
from .repository import ExtensionRepository
from .resolver import (
    check_compatibility,
    detect_conflicts,
    find_available_update,
    has_compatible_release,
    plan_install,
    plan_uninstall,
    recommend_release,
    recommend_variant,
)

ANDROID_VERSION_TO_SDK: dict[str, str] = {
    "11": "30",
    "12": "31",
    "12L": "32",
    "13": "33",
    "14": "34",
    "15": "35",
}

ALLOWED_TX_ACTIONS: frozenset[str] = frozenset(
    {
        "rm_overlay_manifest",
        "rm_overlay",
        "extract_overlay",
        "rm_overlay_rw",
        "rm_data",
        "cp_to_data",
        "set_props",
        "update_seccomp",
        "upgrade_offline",
        "rm_apk",
        "clear_apk_data",
    }
)

_SYSCALL_RE = re.compile(r"^[a-z_][a-z0-9_]*$")
SAFE_SECCOMP_ALLOWLIST: frozenset[str] = frozenset(
    {
        "add_key",
        "keyctl",
        "request_key",
        "personality",
        "userfaultfd",
        "sched_setattr",
        "sched_getattr",
        "ioprio_set",
        "statx",
        "clone3",
        "close_range",
        "landlock_create_ruleset",
        "landlock_add_rule",
        "landlock_restrict_self",
    }
)
_PACKAGE_RE = re.compile(r"^[A-Za-z0-9_.]+$")
EventCallback = Callable[..., Any]

_SAFE_BUILD_ENV_KEYS: frozenset[str] = frozenset(
    {
        "PATH",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TMPDIR",
        "LD_LIBRARY_PATH",
        "CARCH",
        "SDK",
        "startdir",
        "srcdir",
        "pkgdir",
        "archive",
        "HOME",
        "WAYDROID_AIO_APPDIR",
        "APPDIR",
    }
)


_BUILD_TIMEOUT_S = float(os.environ.get("WAYDROID_AIO_EXT_BUILD_TIMEOUT_S", "600"))


@dataclass(frozen=True, slots=True)
class ExtensionOperationState:
    """Typed per-instance operation state for extension install/upgrade/uninstall."""

    extension_id: str
    extension_name: str
    release_id: str
    kind: str
    stage: str
    message: str
    fraction: float
    cancellable: bool = False
    cancel_requested: bool = False


def _probe_bwrap_live(binary: str) -> tuple[bool, str]:
    """Run a live unprivileged namespace probe against `binary`."""
    true_bin = "/bin/true" if Path("/bin/true").exists() else "/usr/bin/true"
    if not Path(true_bin).exists():
        return True, ""
    cmd = [
        binary,
        "--unshare-user",
        "--unshare-cgroup-try",
        "--unshare-net",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--new-session",
        "--die-with-parent",
        "--cap-drop",
        "ALL",
        "--ro-bind",
        "/",
        "/",
        "--",
        true_bin,
    ]
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=5.0,
            env=host_environment(system_path=True),
        )
        if proc.returncode == 0:
            return True, ""
        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        return False, detail
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)


def probe_bwrap_binary(
    appdir: Path | None = None, *, verify_live: bool = True
) -> tuple[str | None, str]:
    """Resolve bwrap host-first, optionally running a live namespace probe.

    Host `bwrap` is preferred over bundled `$APPDIR/bin/bwrap` because distributions
    with AppArmor userns restrictions (e.g. Ubuntu 24.04+) grant user-namespace profiles
    to `/usr/bin/bwrap`.
    """
    candidates: list[Path] = []
    host_path = host_environment(system_path=True).get("PATH", "")
    host_bwrap = shutil.which("bwrap", path=host_path)
    if host_bwrap:
        candidates.append(Path(host_bwrap))
    if appdir is not None:
        candidates.append(appdir / "bin" / "bwrap")
    env_appdir = os.environ.get("WAYDROID_AIO_APPDIR") or os.environ.get("APPDIR")
    if env_appdir:
        candidates.append(Path(env_appdir) / "bin" / "bwrap")

    seen: set[str] = set()
    errors: list[str] = []
    for candidate in candidates:
        if not (candidate.is_file() and os.access(candidate, os.X_OK)):
            continue
        key = str(candidate.resolve())
        if key in seen:
            continue
        seen.add(key)
        if not verify_live:
            return str(candidate), ""
        ok, err = _probe_bwrap_live(str(candidate))
        if ok:
            return str(candidate), ""
        errors.append(f"{candidate}: {err}")

    if errors:
        return None, "; ".join(errors)
    return None, "bubblewrap (bwrap) not found in host PATH or AppImage"


def resolve_bwrap_binary(appdir: Path | None = None, *, verify_live: bool = True) -> str | None:
    """Resolve a working `bwrap` binary (host-first with live namespace probe)."""
    binary, _reason = probe_bwrap_binary(appdir=appdir, verify_live=verify_live)
    return binary


_BWRAP_PROBE_CACHE: dict[tuple[str | None, bool], tuple[str | None, str]] = {}


def clear_bwrap_probe_cache() -> None:
    """Clear the session-cached async Bubblewrap probe results."""
    _BWRAP_PROBE_CACHE.clear()


async def probe_bwrap_binary_async(
    appdir: Path | None = None,
    *,
    verify_live: bool = True,
    force_refresh: bool = False,
) -> tuple[str | None, str]:
    """Session-cached async Bubblewrap preflight probe executed off the event loop."""
    key = (str(appdir.expanduser().resolve()) if appdir is not None else None, bool(verify_live))
    if not force_refresh and key in _BWRAP_PROBE_CACHE:
        return _BWRAP_PROBE_CACHE[key]
    result = await asyncio.to_thread(probe_bwrap_binary, appdir=appdir, verify_live=verify_live)
    _BWRAP_PROBE_CACHE[key] = result
    return result


async def resolve_bwrap_binary_async(
    appdir: Path | None = None,
    *,
    verify_live: bool = True,
    force_refresh: bool = False,
) -> str | None:
    """Resolve a working `bwrap` binary asynchronously using the session cache."""
    binary, _reason = await probe_bwrap_binary_async(
        appdir=appdir,
        verify_live=verify_live,
        force_refresh=force_refresh,
    )
    return binary


def build_sandbox_env(raw_env: dict[str, str]) -> dict[str, str]:
    """Filter environment variables to a strict allowlist for bwrap extension builds."""
    return {k: v for k, v in raw_env.items() if k in _SAFE_BUILD_ENV_KEYS}


def detect_host_arch() -> str:
    """Detect host CPU architecture string compatible with the v2 extension catalog."""
    machine = platform.machine()
    mapping: dict[str, str] = {
        "i686": "x86",
        "x86_64": "x86_64",
        "aarch64": "arm64",
        "armv7l": "arm",
        "armv8l": "arm",
    }
    target = mapping.get(machine)
    if target is None:
        raise ValueError(f"Unsupported architecture: {machine}")
    if target.startswith("x86"):
        try:
            cpuinfo = Path("/proc/cpuinfo").read_text(encoding="utf-8", errors="replace")
            if target == "x86_64" and "sse4_2" not in cpuinfo:
                return "x86"
        except OSError:
            pass
    elif target == "arm64" and platform.architecture()[0] == "32bit":
        return "arm"
    return target


def _validate_jailed_rel_path_str(
    root_str: str,
    root_prefix: str,
    raw_path: str,
    context: str,
    *,
    checked_ancestors: set[str] | None = None,
) -> str:
    """Fast os.path string implementation of jailed relative path validation."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError(f"{context}: path must be a non-empty string")
    if "\x00" in raw_path:
        raise ValueError(f"{context}: NUL byte in path: {raw_path!r}")
    if raw_path.startswith("/"):
        raise ValueError(f"{context}: absolute path not allowed: {raw_path!r}")
    if ".." in raw_path.split("/"):
        raise ValueError(f"{context}: path traversal ('..') not allowed: {raw_path!r}")

    normalized = os.path.normpath(root_prefix + raw_path)
    if normalized == root_str or not normalized.startswith(root_prefix):
        raise ValueError(f"{context}: path escapes {root_str}: {raw_path!r}")

    parent = os.path.dirname(normalized)
    if checked_ancestors is not None and parent in checked_ancestors:
        return normalized
    ancestor = parent
    while ancestor != root_str and not os.path.exists(ancestor) and not os.path.islink(ancestor):
        next_parent = os.path.dirname(ancestor)
        if next_parent == ancestor:
            break
        ancestor = next_parent
    if os.path.exists(ancestor) or os.path.islink(ancestor):
        resolved_ancestor = os.path.realpath(ancestor)
        if resolved_ancestor != root_str and not resolved_ancestor.startswith(root_prefix):
            raise ValueError(f"{context}: symlink ancestor escapes {root_str}: {raw_path!r}")
    if checked_ancestors is not None:
        checked_ancestors.add(parent)
    return normalized


def _validate_jailed_rel_path(
    base: Path,
    raw_path: str,
    context: str,
    *,
    checked_ancestors: set[str] | None = None,
    base_resolved: Path | None = None,
) -> Path:
    """Reject empty, absolute, NUL-containing, `..`-traversing, or symlink-escaping paths."""
    root_str = str(base_resolved) if base_resolved is not None else os.path.realpath(str(base))
    root_prefix = root_str if root_str.endswith(os.sep) else root_str + os.sep
    return Path(
        _validate_jailed_rel_path_str(
            root_str,
            root_prefix,
            raw_path,
            context,
            checked_ancestors=checked_ancestors,
        )
    )


def _validate_tar_link_target(
    base: Path,
    member_path: Path | str,
    linkname: str,
    context: str,
    *,
    base_resolved: Path | None = None,
    root_str: str | None = None,
    root_prefix: str | None = None,
) -> None:
    """Ensure a tar symlink or hardlink target cannot escape `base`."""
    if not linkname or "\x00" in linkname:
        raise ValueError(f"{context}: invalid link target {linkname!r}")
    if linkname.startswith("/"):
        raise ValueError(f"{context}: absolute link target rejected: {linkname!r}")
    if root_str is None:
        root_str = str(base_resolved) if base_resolved is not None else os.path.realpath(str(base))
    if root_prefix is None:
        root_prefix = root_str if root_str.endswith(os.sep) else root_str + os.sep
    member_parent = os.path.dirname(str(member_path))
    target = os.path.normpath(os.path.join(member_parent, linkname))
    if target != root_str and not target.startswith(root_prefix):
        raise ValueError(f"{context}: link target escapes {root_str}: {linkname!r}")


def validate_tx_plan_paths(
    plan: dict[str, Any],
    instance_dir: Path,
    *,
    cache_dir: Path | None = None,
    inspect_archives: bool = True,
) -> None:
    """Validate every filesystem path in an extension transaction plan before any write.

    Raises ValueError if any step uses an unsupported action, contains `..` traversal,
    uses an absolute target path, or escapes `<InstanceRoot>/{overlay,overlay_rw,data}`.
    """
    if not isinstance(plan, dict):
        raise ValueError("Transaction plan must be a JSON object")
    steps = plan.get("steps")
    if not isinstance(steps, list):
        raise ValueError("Transaction plan must contain a 'steps' list")

    inst_raw = str(instance_dir)
    if os.path.islink(inst_raw):
        raise ValueError(f"Instance directory must not be a symlink: {inst_raw}")
    inst_resolved_str = os.path.realpath(inst_raw)
    overlay_str = os.path.join(inst_resolved_str, "overlay")
    overlay_rw_str = os.path.join(inst_resolved_str, "overlay_rw")
    data_str = os.path.join(inst_resolved_str, "data")
    for jail_name, jail_str in (
        ("overlay", overlay_str),
        ("overlay_rw", overlay_rw_str),
        ("data", data_str),
    ):
        if os.path.islink(jail_str) or os.path.realpath(jail_str) != jail_str:
            raise ValueError(f"Jail root {jail_name!r} must not be a symlink: {jail_str}")

    overlay_prefix = overlay_str + os.sep
    overlay_rw_prefix = overlay_rw_str + os.sep
    data_prefix = data_str + os.sep
    overlay_dir = Path(overlay_str)

    cache_resolved_str = (
        os.path.realpath(os.path.expanduser(str(cache_dir))) if cache_dir is not None else None
    )
    cache_prefix = (cache_resolved_str + os.sep) if cache_resolved_str is not None else None
    checked_overlay: set[str] = set()
    checked_overlay_rw: set[str] = set()
    checked_data: set[str] = set()

    for idx, step in enumerate(steps):
        if not isinstance(step, dict):
            raise ValueError(f"Step {idx} must be a JSON object")
        action = step.get("action")
        if action not in ALLOWED_TX_ACTIONS:
            raise ValueError(f"Step {idx}: unsupported transaction action: {action!r}")

        if action in ("rm_overlay_manifest", "rm_overlay"):
            files = step.get("files")
            if not isinstance(files, list):
                raise ValueError(f"Step {idx} ({action}): 'files' must be a list")
            ctx = f"step {idx} ({action})"
            for rel in files:
                _validate_jailed_rel_path_str(
                    overlay_str,
                    overlay_prefix,
                    rel,
                    ctx,
                    checked_ancestors=checked_overlay,
                )

        elif action == "extract_overlay":
            archive = step.get("archive")
            if not isinstance(archive, str) or not archive.strip():
                raise ValueError(
                    f"Step {idx} (extract_overlay): 'archive' must be a non-empty string"
                )
            if os.path.islink(archive):
                raise ValueError(f"Step {idx} (extract_overlay): archive must not be a symlink")
            if inspect_archives and os.path.isfile(archive):
                with tarfile.open(archive, "r:*") as tf:
                    members = tf.getmembers()
                    symlink_paths: set[str] = set()
                    member_paths: list[str] = []
                    ctx_member = f"step {idx} (extract_overlay member)"
                    ctx_sym = f"step {idx} (extract_overlay symlink)"
                    ctx_lnk = f"step {idx} (extract_overlay hardlink)"
                    for member in members:
                        if member.isdev() or member.isfifo():
                            raise ValueError(
                                f"step {idx} (extract_overlay): special file rejected: {member.name!r}"
                            )
                        name = member.name
                        if name in (".", "./"):
                            continue
                        norm_member = _validate_jailed_rel_path_str(
                            overlay_str,
                            overlay_prefix,
                            name,
                            ctx_member,
                            checked_ancestors=checked_overlay,
                        )
                        member_paths.append(norm_member)
                        if member.issym():
                            _validate_tar_link_target(
                                overlay_dir,
                                norm_member,
                                member.linkname,
                                ctx_sym,
                                root_str=overlay_str,
                                root_prefix=overlay_prefix,
                            )
                            symlink_paths.add(norm_member)
                        if member.islnk() and member.linkname:
                            _validate_jailed_rel_path_str(
                                overlay_str,
                                overlay_prefix,
                                member.linkname,
                                ctx_lnk,
                                checked_ancestors=checked_overlay,
                            )
                    if symlink_paths:
                        for norm_member in member_paths:
                            parent = os.path.dirname(norm_member)
                            while parent != overlay_str and parent.startswith(overlay_prefix):
                                if parent in symlink_paths:
                                    raise ValueError(
                                        f"step {idx} (extract_overlay): member traverses archive symlink {parent}"
                                    )
                                next_parent = os.path.dirname(parent)
                                if next_parent == parent:
                                    break
                                parent = next_parent

        elif action == "rm_overlay_rw":
            paths = step.get("paths")
            if not isinstance(paths, list):
                raise ValueError(f"Step {idx} (rm_overlay_rw): 'paths' must be a list")
            ctx = f"step {idx} (rm_overlay_rw)"
            for rel in paths:
                _validate_jailed_rel_path_str(
                    overlay_rw_str,
                    overlay_rw_prefix,
                    rel,
                    ctx,
                    checked_ancestors=checked_overlay_rw,
                )

        elif action == "rm_data":
            paths = step.get("paths")
            if not isinstance(paths, list):
                raise ValueError(f"Step {idx} (rm_data): 'paths' must be a list")
            ctx = f"step {idx} (rm_data)"
            for rel in paths:
                _validate_jailed_rel_path_str(
                    data_str,
                    data_prefix,
                    rel,
                    ctx,
                    checked_ancestors=checked_data,
                )

        elif action == "cp_to_data":
            src = step.get("src")
            dest = step.get("dest")
            if not isinstance(src, str) or not src.strip():
                raise ValueError(f"Step {idx} (cp_to_data): 'src' must be a non-empty string")
            if not isinstance(dest, str) or not dest.strip():
                raise ValueError(f"Step {idx} (cp_to_data): 'dest' must be a non-empty string")
            if os.path.islink(src):
                raise ValueError(f"Step {idx} (cp_to_data): source must not be a symlink: {src!r}")
            if cache_resolved_str is not None and cache_prefix is not None:
                src_resolved = os.path.realpath(src)
                if src_resolved != cache_resolved_str and not src_resolved.startswith(cache_prefix):
                    raise ValueError(
                        f"Step {idx} (cp_to_data): source {src!r} escapes staging cache {cache_resolved_str}"
                    )
                if os.path.exists(src_resolved):
                    st = os.lstat(src_resolved)
                    if st.st_uid != os.getuid():
                        raise ValueError(
                            f"Step {idx} (cp_to_data): source {src!r} is not owned by current user"
                        )
            dest_str = _validate_jailed_rel_path_str(
                data_str,
                data_prefix,
                dest,
                f"step {idx} (cp_to_data)",
                checked_ancestors=checked_data,
            )
            if os.path.islink(dest_str):
                raise ValueError(f"Step {idx} (cp_to_data): destination is a symlink: {dest!r}")

        elif action == "update_seccomp":
            for field_name in ("allow", "restore"):
                names = step.get(field_name, [])
                if not isinstance(names, list) or not all(
                    isinstance(n, str) and _SYSCALL_RE.fullmatch(n) for n in names
                ):
                    raise ValueError(
                        f"Step {idx} (update_seccomp): invalid syscall list in {field_name!r}"
                    )
                disallowed = [n for n in names if n not in SAFE_SECCOMP_ALLOWLIST]
                if disallowed:
                    raise ValueError(
                        f"Step {idx} (update_seccomp): disallowed syscall(s) in {field_name!r}: {disallowed!r}"
                    )

        elif action in ("rm_apk", "clear_apk_data"):
            apks = step.get("apks")
            if not isinstance(apks, list) or not all(
                isinstance(pkg, str) and _PACKAGE_RE.fullmatch(pkg) for pkg in apks
            ):
                raise ValueError(
                    f"Step {idx} ({action}): 'apks' must be a list of valid Android package names"
                )


class ExtensionManager:
    """Headless v2 extension manager scoped to a single Android Instance.

    Commits privileged overlay/data changes exclusively through `BridgeClient.run_ext_tx`.
    """

    def __init__(
        self,
        instance_cfg: InstanceConfig,
        aio_home: Path,
        bridge: BridgeClient,
        *,
        instance_service: Any | None = None,
        storage_dir: str | Path | None = None,
        cache_dir: str | Path | None = None,
        remote_base: str | None = None,
        host_arch: str | None = None,
        subprocess_manager: SubprocessManager | None = None,
    ) -> None:
        self.instance_cfg = instance_cfg
        self.aio_home = Path(aio_home).expanduser().resolve()
        self.instance_dir = instance_cfg.instance_dir(self.aio_home)
        self.bridge = bridge
        self.instance_service = instance_service
        self._subprocess = subprocess_manager or SubprocessManager()

        self.state = ExtensionManagerState.UNINITIALIZED
        self.error_message: str = ""

        default_storage = self.instance_dir / "helper-config" / "extensions"
        self.repository = ExtensionRepository(
            storage_dir or default_storage,
            remote_base=remote_base,
        )
        self.storage_dir = self.repository.storage_dir
        self.cache_dir = Path(cache_dir or (self.aio_home / "cache"))
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir.mkdir(parents=True, exist_ok=True)

        self.arch: str = host_arch or detect_host_arch()
        self.downloader = ExtensionDownloader(self.cache_dir, self.repository)

        self.catalog: Catalog = Catalog.empty()
        self.installed: dict[str, InstalledPackage] = {}

        # Lock ordering: always acquire _fetch_lock before _lock, never the reverse.
        self._fetch_lock = asyncio.Lock()
        self._lock = asyncio.Lock()
        self._active_op: tuple[str, str, str] | None = None
        self._op_state: ExtensionOperationState | None = None
        self._cancel_requested: bool = False
        self._active_build_proc: asyncio.subprocess.Process | None = None
        self._android_ver_cache_key: (
            tuple[tuple[int, int] | None, tuple[int, int] | None] | None
        ) = None
        self._android_ver_cache_val: str = ""
        self._last_progress: dict[str, tuple[str, str, float]] = {}
        self._operation_logs: dict[str, list[str]] = {}
        self._listeners: dict[str, list[EventCallback]] = {}

    # --- Event subscription (headless replacement for GObject signals) ---

    def on(self, event: str, callback: EventCallback) -> None:
        callbacks = self._listeners.setdefault(event, [])
        if callback not in callbacks:
            callbacks.append(callback)

    def off(self, event: str, callback: EventCallback) -> None:
        callbacks = self._listeners.get(event)
        if callbacks and callback in callbacks:
            callbacks.remove(callback)

    def _emit(self, event: str, *args: Any) -> None:
        for cb in list(self._listeners.get(event, ())):
            try:
                cb(*args)
            except Exception as exc:
                logger.warning("ExtensionManager listener for %s raised: %s", event, exc)

    # --- Properties & status ---

    def _prop_stat_key(self) -> tuple[tuple[int, int] | None, tuple[int, int] | None]:
        def _stat_one(p: Path) -> tuple[int, int] | None:
            try:
                st = p.stat()
                return (st.st_mtime_ns, st.st_size)
            except OSError:
                return None

        return (
            _stat_one(self.instance_dir / "waydroid.prop"),
            _stat_one(self.instance_dir / "waydroid_base.prop"),
        )

    @property
    def current_android_version(self) -> str:
        if self.instance_service is None:
            return ""
        stat_key = self._prop_stat_key()
        if self._android_ver_cache_key == stat_key:
            return self._android_ver_cache_val
        getter = getattr(self.instance_service, "get_android_version", None)
        if callable(getter):
            try:
                val = str(getter() or "")
            except Exception:
                val = ""
        else:
            val = ""
        self._android_ver_cache_key = stat_key
        self._android_ver_cache_val = val
        return val

    @property
    def active_operation(self) -> tuple[str, str, str] | None:
        return self._active_op

    @property
    def operation_state(self) -> ExtensionOperationState | None:
        return self._op_state

    def is_busy(self) -> bool:
        return self._active_op is not None

    def request_cancel(self) -> bool:
        """Request cooperative cancellation during safe (pre-commit) stages."""
        if self._op_state is None or not self._op_state.cancellable:
            return False
        self._cancel_requested = True
        self._op_state = ExtensionOperationState(
            extension_id=self._op_state.extension_id,
            extension_name=self._op_state.extension_name,
            release_id=self._op_state.release_id,
            kind=self._op_state.kind,
            stage=self._op_state.stage,
            message=_("Cancelling…"),
            fraction=self._op_state.fraction,
            cancellable=False,
            cancel_requested=True,
        )
        proc = self._active_build_proc
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
        return True

    def _check_safe_cancel(self) -> None:
        if self._cancel_requested:
            raise ExtensionCancelledError(_("Extension operation cancelled."))

    def get_operation_logs(self, extension_id: str) -> list[str]:
        return list(self._operation_logs.get(extension_id, []))

    def get_last_progress(self, extension_id: str) -> tuple[str, str, float] | None:
        return self._last_progress.get(extension_id)

    def android_version_to_sdk(self, android_version: str) -> str:
        if android_version in ANDROID_VERSION_TO_SDK:
            return ANDROID_VERSION_TO_SDK[android_version]
        logger.warning("Unknown Android version '%s', falling back to SDK 30", android_version)
        return "30"

    # --- Catalog & installed records ---

    async def _commit_catalog(self, catalog: Catalog) -> None:
        installed = await self.repository.load_installed(catalog)
        catalog_changed = catalog != self.catalog
        installed_changed = installed != self.installed
        was_ready = self.state == ExtensionManagerState.READY

        self.catalog, self.installed = catalog, installed
        self.error_message = ""
        self.state = ExtensionManagerState.READY

        if catalog_changed or not was_ready:
            self._emit("catalog-updated")
        if installed_changed or not was_ready:
            self._emit("installed-changed")

    async def initialize(self) -> None:
        async with self._fetch_lock:
            async with self._lock:
                self.state = ExtensionManagerState.LOADING
                self.error_message = ""
            try:
                catalog = await self.repository.load_or_fetch_index()
                async with self._lock:
                    await self._commit_catalog(catalog)
            except Exception as exc:
                logger.error("Failed to initialize ExtensionManager: %s", exc)
                async with self._lock:
                    self.error_message = str(exc)
                    try:
                        self.installed = await self.repository.load_installed(self.catalog)
                    except Exception as records_error:
                        logger.error("Failed to load installed extensions: %s", records_error)
                    self.state = ExtensionManagerState.ERROR
                    self._emit("installed-changed")

    async def refresh_catalog(self) -> bool:
        async with self._fetch_lock:
            try:
                catalog = await self.repository.fetch_remote_index()
                async with self._lock:
                    await self._commit_catalog(catalog)
                return True
            except Exception as exc:
                logger.error("Failed to refresh v2 extension catalog: %s", exc)
                async with self._lock:
                    self.error_message = str(exc)
                    if self.state != ExtensionManagerState.READY:
                        self.state = ExtensionManagerState.ERROR
                return False

    # --- Query helpers ---

    def get_categories(self) -> list[Category]:
        return list(self.catalog.categories)

    def get_extensions(
        self,
        *,
        category_id: str | None = None,
        query: str = "",
        compatible_only: bool = False,
    ) -> list[Extension]:
        results: list[Extension] = []
        for ext in self.catalog.extensions:
            if category_id and ext.category != category_id:
                continue
            if query and not ext.match_query(query):
                category = self.catalog.get_category(ext.category)
                if category is None or query.strip().casefold() not in category.name.casefold():
                    continue
            if compatible_only and not self.has_compatible_release(ext):
                continue
            results.append(ext)
        return results

    def get_extension(self, extension_id: str) -> Extension | None:
        return self.catalog.get_extension(extension_id)

    def get_installed(self, extension_id: str) -> InstalledPackage | None:
        return self.installed.get(extension_id)

    def list_installed(self) -> list[InstalledPackage]:
        return list(self.installed.values())

    def is_installed(self, extension_id: str, release_id: str | None = None) -> bool:
        inst = self.installed.get(extension_id)
        if inst is None:
            return False
        if release_id is None:
            return True
        return inst.release_id == release_id

    def check_compatibility(self, release: Release) -> CompatibilityReport:
        return check_compatibility(release, self.arch, self.current_android_version)

    def has_compatible_release(self, extension: Extension, variant_id: str | None = None) -> bool:
        return has_compatible_release(
            extension, self.arch, self.current_android_version, variant_id
        )

    def recommend_variant(self, extension: Extension) -> Variant | None:
        return recommend_variant(extension, self.arch, self.current_android_version)

    def recommend_release(
        self, extension: Extension, variant_id: str | None = None
    ) -> Release | None:
        return recommend_release(extension, self.arch, self.current_android_version, variant_id)

    def detect_conflicts(self, extension: Extension) -> list[ConflictInfo]:
        return detect_conflicts(extension, self.installed, self.catalog)

    def find_update(self, extension_id: str) -> Release | None:
        ext = self.catalog.get_extension(extension_id)
        inst = self.installed.get(extension_id)
        if ext is None or inst is None:
            return None
        return find_available_update(ext, inst, self.arch, self.current_android_version)

    def list_updatable(self) -> list[tuple[Extension, InstalledPackage, Release]]:
        updates: list[tuple[Extension, InstalledPackage, Release]] = []
        for ext_id, inst in self.installed.items():
            ext = self.catalog.get_extension(ext_id)
            if ext is None:
                continue
            newer = find_available_update(ext, inst, self.arch, self.current_android_version)
            if newer is not None:
                updates.append((ext, inst, newer))
        return updates

    @staticmethod
    def _lookup_release(
        catalog: Catalog, extension_id: str, release_id: str
    ) -> tuple[Extension, Release]:
        ext = catalog.get_extension(extension_id)
        if ext is None:
            raise KeyError(f"Unknown extension: {extension_id}")
        rel = ext.get_release(release_id)
        if rel is None:
            raise KeyError(f"Unknown release {release_id} for extension {extension_id}")
        return ext, rel

    def plan_install(self, extension_id: str, release_id: str) -> OperationPlan:
        ext, rel = self._lookup_release(self.catalog, extension_id, release_id)
        return plan_install(
            ext, rel, self.installed, self.catalog, self.arch, self.current_android_version
        )

    async def prepare_install(self, extension_id: str, release_id: str) -> OperationPlan:
        async with self._fetch_lock:
            try:
                catalog = await self.repository.fetch_remote_index()
            except Exception as exc:
                logger.error("Failed to refresh v2 extension catalog: %s", exc)
                async with self._lock:
                    self.error_message = str(exc)
                    if self.state != ExtensionManagerState.READY:
                        self.state = ExtensionManagerState.ERROR
                message = _("Could not refresh the extension catalog.")
                raise RuntimeError(f"{message}\n{exc}") from exc

            try:
                _ext, rel = self._lookup_release(catalog, extension_id, release_id)
            except KeyError:
                async with self._lock:
                    await self._commit_catalog(catalog)
                raise

            hooks = await self.repository.fetch_release_hooks(rel)
            fresh_catalog = catalog.with_release_hooks(extension_id, release_id, hooks)

            async with self._lock:
                await self._commit_catalog(fresh_catalog)
                return self.plan_install(extension_id, release_id)

    def plan_uninstall(self, extension_id: str) -> OperationPlan:
        inst = self.installed.get(extension_id)
        if inst is None:
            raise KeyError(f"Extension {extension_id} is not installed")
        return plan_uninstall(self.catalog.get_extension(extension_id), inst)

    def seccomp_release_candidates(self, plan: OperationPlan) -> tuple[str, ...]:
        """Return syscalls whose last installed requester leaves in this operation."""
        replaced_ids = {conflict.extension_id for conflict in plan.conflicts_to_remove}
        replaced_ids.add(plan.extension.id)
        outgoing: set[str] = set()
        remaining: set[str] = set()

        for package in self.installed.values():
            if package.extension_id in replaced_ids:
                outgoing.update(package.hooks.seccomp_allow)
            else:
                remaining.update(package.hooks.seccomp_allow)
        if plan.target_release is not None:
            remaining.update(plan.target_release.hooks.seccomp_allow)
        return tuple(sorted(outgoing - remaining))

    def _confirmed_seccomp_restore(
        self, plan: OperationPlan, approved: tuple[str, ...]
    ) -> tuple[str, ...]:
        return tuple(name for name in self.seccomp_release_candidates(plan) if name in approved)

    # --- Internal execution helpers ---

    def _emit_progress(
        self,
        extension_id: str,
        release_id: str,
        stage: str,
        message: str,
        fraction: float,
        *,
        cancellable: bool | None = None,
    ) -> None:
        clamped = max(0.0, min(1.0, fraction))
        self._last_progress[extension_id] = (stage, message, clamped)
        if self._op_state is not None and self._op_state.extension_id == extension_id:
            is_cancellable = (
                cancellable
                if cancellable is not None
                else (stage in ("downloading", "building") and not self._cancel_requested)
            )
            self._op_state = ExtensionOperationState(
                extension_id=extension_id,
                extension_name=self._op_state.extension_name,
                release_id=release_id,
                kind=self._op_state.kind,
                stage=stage,
                message=message,
                fraction=clamped,
                cancellable=is_cancellable,
                cancel_requested=self._cancel_requested,
            )
        self._emit("operation-progress", extension_id, release_id, stage, message, clamped)

    def _emit_log(self, extension_id: str, line: str) -> None:
        buf = self._operation_logs.setdefault(extension_id, [])
        buf.append(line)
        if len(buf) > 1000:
            del buf[: len(buf) - 1000]
        self._emit("operation-log", extension_id, line)

    def _fail_operation(self, extension_id: str, release_id: str, error: Exception) -> None:
        is_cancelled = isinstance(error, ExtensionCancelledError)
        self._emit_log(
            extension_id,
            f"CANCELLED: {error}" if is_cancelled else f"ERROR: {error}",
        )
        last = self.get_last_progress(extension_id)
        stage = "cancelled" if is_cancelled else "failed"
        msg = str(error) if is_cancelled else _("Operation failed: {0}").format(error)
        self._emit_progress(
            extension_id,
            release_id,
            stage,
            msg,
            last[2] if last else 0.0,
            cancellable=False,
        )
        self._active_op = None
        self._op_state = None
        self._cancel_requested = False
        if is_cancelled:
            self._emit("operation-cancelled", extension_id, release_id, str(error))
        else:
            self._emit("operation-failed", extension_id, release_id, str(error))

    async def clear_cache(self) -> int:
        """Clear cached extension archives and return reclaimed bytes."""
        return await self.downloader.clear_cache()

    async def _build_package_fakeroot(
        self,
        extension_id: str,
        startdir: Path,
        package_name: str,
        version: str,
    ) -> tuple[Path, list[str]]:
        """Build an extension recipe in a fail-closed bwrap + fakeroot sandbox."""
        bwrap_bin, probe_err = await asyncio.to_thread(probe_bwrap_binary, self.bridge.appdir)
        if not bwrap_bin:
            detail = f" ({probe_err})" if probe_err else ""
            raise RuntimeError(
                _(
                    "Bubblewrap (bwrap) is required to build extensions safely{0}. "
                    "Install bubblewrap on your host or allow unprivileged user namespaces."
                ).format(detail)
            )

        srcdir = startdir / "src"
        pkgdir = startdir / "pkg"
        # Use uncompressed .tar for ephemeral local staging to eliminate gzip CPU overhead.
        archive_name = f"{package_name}-{version}.tar"
        archive_path = startdir / archive_name
        manifest_path = startdir / "manifest.json"

        def _reset_build_dirs() -> None:
            shutil.rmtree(srcdir, ignore_errors=True)
            shutil.rmtree(pkgdir, ignore_errors=True)
            srcdir.mkdir(parents=True, exist_ok=True)
            pkgdir.mkdir(parents=True, exist_ok=True)

        await asyncio.to_thread(_reset_build_dirs)

        build_script = (
            "set -eo pipefail\n"
            'cd "$startdir"\n'
            'source "$startdir/EXTENSION"\n'
            "if declare -F prepare >/dev/null 2>&1; then\n"
            "    prepare\n"
            "fi\n"
            "package\n"
        )

        sandbox_home = startdir / ".sandbox-home"
        sandbox_home.mkdir(parents=True, exist_ok=True)
        sandbox_etc = startdir / ".sandbox-etc"
        sandbox_etc.mkdir(parents=True, exist_ok=True)
        uid = os.getuid()
        gid = os.getgid()
        passwd_lines = ["root:x:0:0:root:/root:/bin/sh"]
        if uid != 0:
            passwd_lines.append(f"builder:x:{uid}:{gid}:builder:{sandbox_home}:/bin/sh")
        (sandbox_etc / "passwd").write_text("\n".join(passwd_lines) + "\n", encoding="utf-8")
        group_lines = ["root:x:0:"]
        if gid != 0:
            group_lines.append(f"builder:x:{gid}:")
        (sandbox_etc / "group").write_text("\n".join(group_lines) + "\n", encoding="utf-8")

        base_env = bundled_environment(
            {
                "CARCH": self.arch,
                "SDK": self.android_version_to_sdk(self.current_android_version),
                "startdir": str(startdir),
                "srcdir": str(srcdir),
                "pkgdir": str(pkgdir),
                "archive": archive_name,
                "HOME": str(sandbox_home),
            }
        )

        bundled_fakeroot = self.bridge.appdir / "bin" / "fakeroot"
        if bundled_fakeroot.is_file():
            fakeroot_candidates = [str(bundled_fakeroot)]
        else:
            fakeroot_candidates = ["fakeroot"]
            if shutil.which("fakeroot-sysv", path=base_env.get("PATH", "")):
                fakeroot_candidates.append("fakeroot-sysv")

        def _verified_appdir_ro_mounts() -> list[Path]:
            mounts: list[Path] = []
            appdir = self.bridge.appdir
            if not appdir.is_dir():
                return mounts
            appdir_resolved = appdir.resolve()
            for sub in ("bin", "lib", "lib64"):
                cand = appdir / sub
                if cand.is_dir() and not cand.is_symlink():
                    try:
                        if cand.resolve().is_relative_to(appdir_resolved):
                            mounts.append(cand)
                    except OSError:
                        continue
            return mounts

        def _wrap_bwrap(cmd: list[str]) -> list[str]:
            bwrap_cmd = [
                bwrap_bin,
                "--unshare-user",
                "--unshare-cgroup-try",
                "--unshare-net",
                "--unshare-pid",
                "--unshare-ipc",
                "--unshare-uts",
                "--new-session",
                "--die-with-parent",
                "--cap-drop",
                "ALL",
                "--proc",
                "/proc",
                "--dev",
                "/dev",
                "--tmpfs",
                "/tmp",
                "--tmpfs",
                "/etc",
            ]
            for ro_dir in ("/usr", "/bin", "/lib", "/lib64"):
                if Path(ro_dir).exists():
                    bwrap_cmd.extend(["--ro-bind", ro_dir, ro_dir])
            bwrap_cmd.extend(
                [
                    "--ro-bind",
                    str(sandbox_etc / "passwd"),
                    "/etc/passwd",
                    "--ro-bind",
                    str(sandbox_etc / "group"),
                    "/etc/group",
                ]
            )
            for etc_entry in ("/etc/ld.so.cache", "/etc/alternatives"):
                if Path(etc_entry).exists():
                    bwrap_cmd.extend(["--ro-bind", etc_entry, etc_entry])
            for app_mount in _verified_appdir_ro_mounts():
                bwrap_cmd.extend(["--ro-bind", str(app_mount), str(app_mount)])
            bwrap_cmd.extend(["--bind", str(startdir), str(startdir)])
            bwrap_cmd.extend(["--chdir", str(startdir), "--", *cmd])
            return bwrap_cmd

        last_rc = 1
        for fakeroot_bin in fakeroot_candidates:
            self._check_safe_cancel()
            inner_argv = [fakeroot_bin, "bash", "-c", build_script]
            argv = _wrap_bwrap(inner_argv)
            self._emit_log(
                extension_id,
                f"$ {bwrap_bin} {fakeroot_bin} bash -c <EXTENSION build>",
            )
            raw_env = (
                base_env
                if fakeroot_bin == str(bundled_fakeroot)
                else host_environment(base_env, system_path=True)
            )
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=build_sandbox_env(raw_env),
            )
            self._active_build_proc = proc

            async def _drain_and_wait(_proc: asyncio.subprocess.Process = proc) -> int:
                from ..streams import iter_bounded_lines

                assert _proc.stdout is not None
                async for raw_line in iter_bounded_lines(
                    _proc.stdout, max_bytes=256 * 1024, truncate=True
                ):
                    self._emit_log(
                        extension_id,
                        raw_line.decode("utf-8", errors="replace").rstrip("\r\n"),
                    )
                return await _proc.wait()

            try:
                last_rc = await asyncio.wait_for(_drain_and_wait(), timeout=_BUILD_TIMEOUT_S)
            except TimeoutError as exc:
                raise RuntimeError(
                    _("Package build timed out after {0}s").format(int(_BUILD_TIMEOUT_S))
                ) from exc
            finally:
                self._active_build_proc = None
                if proc.returncode is None:
                    try:
                        proc.terminate()
                    except ProcessLookupError:
                        pass
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=3.0)
                    except TimeoutError:
                        try:
                            proc.kill()
                        except ProcessLookupError:
                            pass
                        await proc.wait()
            self._check_safe_cancel()
            if last_rc == 0:
                break
            await asyncio.to_thread(_reset_build_dirs)

        if last_rc != 0:
            raise RuntimeError(_("Package build failed with exit code {0}").format(last_rc))

        def _pack_and_write_manifest() -> list[str]:
            # Validate and pack pkgdir in trusted host Python in a single pass.
            if pkgdir.is_symlink() or not pkgdir.is_dir():
                raise ValueError(f"Invalid pkgdir after build: {pkgdir}")
            pkg_resolved = pkgdir.resolve()
            files: list[str] = []
            symlink_paths: set[Path] = set()
            all_member_paths: list[Path] = []
            tmp_archive = startdir / f".{archive_name}.{uuid.uuid4().hex}.tmp"

            def _validate_pkg_symlink(entry_path: Path, link_target: str) -> None:
                if not link_target or "\x00" in link_target:
                    raise ValueError(f"Invalid symlink target in pkgdir: {entry_path}")
                if os.path.isabs(link_target) or PurePosixPath(link_target).is_absolute():
                    raise ValueError(
                        f"Symlink in pkgdir escapes package root: {entry_path} -> {link_target}"
                    )
                resolved_target = Path(os.path.normpath(entry_path.parent / link_target))
                if resolved_target != pkg_resolved and not resolved_target.is_relative_to(
                    pkg_resolved
                ):
                    raise ValueError(
                        f"Symlink in pkgdir escapes package root: {entry_path} -> {link_target}"
                    )

            try:
                with tmp_archive.open("wb") as raw_fh:
                    with tarfile.open(fileobj=raw_fh, mode="w") as tf:
                        for root_dir, dirnames, filenames in os.walk(
                            pkg_resolved, followlinks=False
                        ):
                            dirnames.sort()
                            filenames.sort()
                            root_path = Path(root_dir)

                            for dname in dirnames:
                                candidate = root_path / dname
                                st = os.lstat(candidate)
                                rel = candidate.relative_to(pkg_resolved).as_posix()
                                all_member_paths.append(candidate)
                                if stat.S_ISLNK(st.st_mode):
                                    link_target = os.readlink(candidate)
                                    _validate_pkg_symlink(candidate, link_target)
                                    symlink_paths.add(candidate)
                                    ti = tarfile.TarInfo(name=rel)
                                    ti.type = tarfile.SYMTYPE
                                    ti.linkname = link_target
                                    ti.uid = 0
                                    ti.gid = 0
                                    ti.uname = "root"
                                    ti.gname = "root"
                                    ti.mode = stat.S_IMODE(st.st_mode) & 0o0777
                                    ti.mtime = int(st.st_mtime)
                                    tf.addfile(ti)
                                    files.append(rel)
                                elif stat.S_ISDIR(st.st_mode):
                                    ti = tarfile.TarInfo(name=rel)
                                    ti.type = tarfile.DIRTYPE
                                    ti.uid = 0
                                    ti.gid = 0
                                    ti.uname = "root"
                                    ti.gname = "root"
                                    ti.mode = stat.S_IMODE(st.st_mode) & 0o0777
                                    ti.mtime = int(st.st_mtime)
                                    tf.addfile(ti)
                                else:
                                    raise ValueError(
                                        f"Special file rejected in pkgdir: {candidate}"
                                    )

                            for fname in filenames:
                                entry_path = root_path / fname
                                st = os.lstat(entry_path)
                                rel = entry_path.relative_to(pkg_resolved).as_posix()
                                all_member_paths.append(entry_path)
                                if stat.S_ISLNK(st.st_mode):
                                    link_target = os.readlink(entry_path)
                                    _validate_pkg_symlink(entry_path, link_target)
                                    symlink_paths.add(entry_path)
                                    ti = tarfile.TarInfo(name=rel)
                                    ti.type = tarfile.SYMTYPE
                                    ti.linkname = link_target
                                    ti.uid = 0
                                    ti.gid = 0
                                    ti.uname = "root"
                                    ti.gname = "root"
                                    ti.mode = stat.S_IMODE(st.st_mode) & 0o0777
                                    ti.mtime = int(st.st_mtime)
                                    tf.addfile(ti)
                                    files.append(rel)
                                elif stat.S_ISREG(st.st_mode):
                                    if st.st_nlink > 1:
                                        raise ValueError(
                                            f"Hardlinked file rejected in pkgdir: {entry_path}"
                                        )
                                    fd = os.open(entry_path, os.O_RDONLY | os.O_NOFOLLOW)
                                    with os.fdopen(fd, "rb") as src_fh:
                                        fst = os.fstat(src_fh.fileno())
                                        if not stat.S_ISREG(fst.st_mode):
                                            raise ValueError(
                                                f"Non-regular file rejected in pkgdir: {entry_path}"
                                            )
                                        if fst.st_nlink > 1:
                                            raise ValueError(
                                                f"Hardlinked file rejected in pkgdir: {entry_path}"
                                            )
                                        ti = tarfile.TarInfo(name=rel)
                                        ti.type = tarfile.REGTYPE
                                        ti.size = fst.st_size
                                        ti.uid = 0
                                        ti.gid = 0
                                        ti.uname = "root"
                                        ti.gname = "root"
                                        ti.mode = stat.S_IMODE(fst.st_mode) & 0o0777
                                        ti.mtime = int(fst.st_mtime)
                                        tf.addfile(ti, src_fh)
                                    files.append(rel)
                                else:
                                    raise ValueError(
                                        f"Special file rejected in pkgdir: {entry_path}"
                                    )

                    if symlink_paths:
                        for member_path in all_member_paths:
                            for parent in member_path.parents:
                                if parent == pkg_resolved:
                                    break
                                if parent in symlink_paths:
                                    raise ValueError(
                                        f"Member traverses symlink in pkgdir: {member_path}"
                                    )

                    raw_fh.flush()
                    os.fsync(raw_fh.fileno())

                os.replace(tmp_archive, archive_path)
            except BaseException:
                tmp_archive.unlink(missing_ok=True)
                raise

            files.sort()
            atomic_write_json(manifest_path, {"files": files})
            return files

        installed_files = await asyncio.to_thread(_pack_and_write_manifest)
        return archive_path, installed_files

    async def _execute_plan_transactions(
        self,
        extension_id: str,
        release_id: str,
        exec_plan: ExecutionPlan,
        *,
        new: InstalledPackage | None,
        removed: list[InstalledPackage],
        host_progress_range: tuple[float, float],
    ) -> None:
        steps: list[dict[str, Any]] = []
        data_dir = self.instance_dir / "data"
        for batch in (
            exec_plan.pre_runtime_steps,
            exec_plan.host_steps,
            exec_plan.post_runtime_steps,
        ):
            for step in batch:
                if step["action"] == "rm_apk":
                    paths = await asyncio.to_thread(
                        resolve_installed_apk_data_paths, step["apks"], data_dir
                    )
                    if paths:
                        steps.append({"action": "rm_data", "paths": paths})
                steps.append(step)

        plan_payload: dict[str, Any] = {"steps": steps}
        await asyncio.to_thread(
            validate_tx_plan_paths,
            plan_payload,
            self.instance_dir,
            cache_dir=self.cache_dir,
            inspect_archives=True,
        )

        async with self.repository.async_installed_transaction(new, removed) as commit_records:
            if steps:
                tx_dir = self.cache_dir / "extensions_v2" / "tx"
                await asyncio.to_thread(tx_dir.mkdir, parents=True, exist_ok=True)
                plan_path = tx_dir / f"plan-{uuid.uuid4().hex}.json"
                try:
                    await asyncio.to_thread(atomic_write_json, plan_path, plan_payload)
                    output = await self.bridge.run_ext_tx(
                        self.instance_cfg.id,
                        self.instance_cfg.slot,
                        plan_path,
                    )
                finally:
                    await asyncio.to_thread(plan_path.unlink, True)
                start, end = host_progress_range
                for line in output.splitlines():
                    self._emit_log(extension_id, line)
                    if line.startswith("[TX_STEP "):
                        try:
                            header, action = line.split("] ", 1)
                            step_index = int(header.removeprefix("[TX_STEP ").split("/")[0])
                            self._emit_progress(
                                extension_id,
                                release_id,
                                "applying",
                                _("Executing {0} ({1}/{2})...").format(
                                    action, step_index, len(steps)
                                ),
                                start + (end - start) * step_index / max(1, len(steps)),
                            )
                        except (ValueError, IndexError):
                            pass
            await commit_records()

        for pkg in removed:
            self.installed.pop(pkg.extension_id, None)
        if new:
            self.installed[new.extension_id] = new

    # --- Public transactional operations ---

    async def install_release(
        self,
        extension_id: str,
        release_id: str,
        *,
        remove_conflicts: bool = True,
        restore_seccomp: tuple[str, ...] = (),
        confirmed_plan: OperationPlan | None = None,
    ) -> OperationPlan:
        if confirmed_plan is None:
            # Lock ordering: acquire _fetch_lock before _lock.
            async with self._fetch_lock:
                async with self._lock:
                    return await self._install_release_locked(
                        extension_id,
                        release_id,
                        remove_conflicts=remove_conflicts,
                        restore_seccomp=restore_seccomp,
                        confirmed_plan=None,
                    )
        async with self._lock:
            return await self._install_release_locked(
                extension_id,
                release_id,
                remove_conflicts=remove_conflicts,
                restore_seccomp=restore_seccomp,
                confirmed_plan=confirmed_plan,
            )

    async def _install_release_locked(
        self,
        extension_id: str,
        release_id: str,
        *,
        remove_conflicts: bool = True,
        restore_seccomp: tuple[str, ...] = (),
        confirmed_plan: OperationPlan | None = None,
    ) -> OperationPlan:
        self._cancel_requested = False
        initial_ext = self.catalog.get_extension(extension_id)
        initial_name = initial_ext.name if initial_ext is not None else extension_id
        self._active_op = (extension_id, release_id, OperationKind.INSTALL.value)
        self._op_state = ExtensionOperationState(
            extension_id=extension_id,
            extension_name=initial_name,
            release_id=release_id,
            kind=OperationKind.INSTALL.value,
            stage="preparing" if confirmed_plan is None else "downloading",
            message=(
                _("Preparing {0}…").format(initial_name)
                if confirmed_plan is None
                else _("Starting {0}…").format(initial_name)
            ),
            fraction=0.0,
            cancellable=True,
        )
        self._operation_logs[extension_id] = []
        self._emit("operation-started", extension_id, release_id, OperationKind.INSTALL.value)

        work_dir = None
        active_release_id = release_id
        try:
            if confirmed_plan is None:
                self._check_safe_cancel()
                self._emit_progress(
                    extension_id,
                    release_id,
                    "preparing",
                    _("Refreshing extension metadata for {0}…").format(initial_name),
                    0.01,
                    cancellable=True,
                )
                try:
                    catalog = await self.repository.fetch_remote_index()
                except Exception as exc:
                    logger.error("Failed to refresh v2 extension catalog: %s", exc)
                    self.error_message = str(exc)
                    if self.state != ExtensionManagerState.READY:
                        self.state = ExtensionManagerState.ERROR
                    message = _("Could not refresh the extension catalog.")
                    raise RuntimeError(f"{message}\n{exc}") from exc

                self._check_safe_cancel()
                try:
                    _ext, fetched_rel = self._lookup_release(catalog, extension_id, release_id)
                except KeyError:
                    await self._commit_catalog(catalog)
                    raise

                hooks = await self.repository.fetch_release_hooks(fetched_rel)
                self._check_safe_cancel()
                fresh_catalog = catalog.with_release_hooks(extension_id, release_id, hooks)
                await self._commit_catalog(fresh_catalog)
                plan = self.plan_install(extension_id, release_id)
            else:
                plan = self.plan_install(extension_id, release_id)
                if plan != confirmed_plan:
                    raise RuntimeError(
                        _("The installation plan changed. Select the release again.")
                    )

            assert plan.target_release is not None
            release = plan.target_release
            active_release_id = release.id

            if plan.conflicts_to_remove and not remove_conflicts:
                names = ", ".join(c.display_name for c in plan.conflicts_to_remove)
                raise RuntimeError(_("Conflicting extensions installed: {0}").format(names))

            conflicting_pkgs = [
                self.installed[c.extension_id]
                for c in plan.conflicts_to_remove
                if c.extension_id in self.installed
            ]
            self._active_op = (extension_id, release.id, plan.kind.value)
            if self._op_state is not None:
                self._op_state = ExtensionOperationState(
                    extension_id=extension_id,
                    extension_name=plan.extension.name,
                    release_id=release.id,
                    kind=plan.kind.value,
                    stage="downloading",
                    message=_("Starting {0}…").format(plan.extension.name),
                    fraction=0.02,
                    cancellable=True,
                    cancel_requested=self._cancel_requested,
                )

            self._check_safe_cancel()
            self._emit_progress(
                extension_id,
                release.id,
                "downloading",
                _("Downloading {0} {1}...").format(plan.extension.name, release.version),
                0.02,
                cancellable=True,
            )
            self._emit_log(
                extension_id,
                f"Starting {plan.kind.value} for {extension_id}@{release.id}",
            )

            def on_dl_progress(fname: str, downloaded: int, total: int) -> None:
                self._check_safe_cancel()
                if total > 0:
                    ratio = downloaded / total
                    mb_done = downloaded / (1024 * 1024)
                    mb_tot = total / (1024 * 1024)
                    msg = _("Downloading {0} ({1:.1f} / {2:.1f} MB)").format(fname, mb_done, mb_tot)
                    frac = 0.05 + 0.30 * ratio
                else:
                    mb_done = downloaded / (1024 * 1024)
                    msg = _("Downloading {0} ({1:.1f} MB)").format(fname, mb_done)
                    frac = 0.20
                self._emit_progress(
                    extension_id, release.id, "downloading", msg, frac, cancellable=True
                )

            self.cache_dir.mkdir(parents=True, exist_ok=True)
            work_dir = tempfile.TemporaryDirectory(prefix="extension-build-", dir=self.cache_dir)
            startdir = Path(work_dir.name)
            await self.downloader.download_release(
                extension_id, release, self.arch, startdir, on_progress=on_dl_progress
            )
            self._check_safe_cancel()
            self._emit_log(extension_id, f"Downloaded release assets to {startdir}")

            self._emit_progress(
                extension_id,
                release.id,
                "building",
                _("Building package in sandbox…"),
                0.38,
                cancellable=True,
            )
            archive_path, installed_files = await self._build_package_fakeroot(
                extension_id,
                startdir,
                release.package_name,
                release.version,
            )
            self._check_safe_cancel()

            self._emit_progress(
                extension_id,
                release.id,
                "applying",
                _("Applying changes via Host Bridge…"),
                0.55,
                cancellable=False,
            )

            exec_plan = build_install_execution_plan(
                operation_kind=plan.kind,
                target_release=release,
                startdir=startdir,
                archive_path=archive_path,
                existing_installed=plan.existing_installed,
                conflicting_installed=conflicting_pkgs,
                restore_seccomp=self._confirmed_seccomp_restore(plan, restore_seccomp),
            )
            legacy_dir_name = (
                plan.existing_installed.legacy_dir_name
                if plan.existing_installed is not None
                else None
            )
            new_record = InstalledPackage(
                extension_id=extension_id,
                release_id=release.id,
                version=release.version,
                variant=release.variant,
                package_name=release.package_name,
                installed_files=installed_files,
                props=sorted(release.hooks.props.keys()),
                provides=list(plan.extension.provides),
                conflicts=list(plan.extension.conflicts),
                hooks=release.hooks,
                installed_at=int(time.time()),
                legacy_dir_name=legacy_dir_name,
            )
            await self._execute_plan_transactions(
                extension_id,
                release.id,
                exec_plan,
                new=new_record,
                removed=conflicting_pkgs,
                host_progress_range=(0.55, 0.97),
            )

            self._emit_progress(
                extension_id, release.id, "completed", _("Completed"), 1.0, cancellable=False
            )
            self._emit_log(extension_id, f"Successfully completed {plan.kind.value}.")
            self._active_op = None
            self._op_state = None
            self._cancel_requested = False
            self._emit("installed-changed")
            self._emit(
                "operation-completed",
                extension_id,
                release.id,
                plan.kind.value,
                tuple(plan.notices),
            )
            return plan
        except ExtensionCancelledError as exc:
            logger.info("Operation cancelled for %s@%s: %s", extension_id, active_release_id, exc)
            self._fail_operation(extension_id, active_release_id, exc)
            raise
        except Exception as exc:
            logger.error("Operation failed for %s@%s: %s", extension_id, active_release_id, exc)
            self._fail_operation(extension_id, active_release_id, exc)
            raise
        finally:
            self._active_op = None
            self._op_state = None
            self._cancel_requested = False
            if work_dir is not None:
                await asyncio.to_thread(work_dir.cleanup)

    async def uninstall_extension(
        self, extension_id: str, *, restore_seccomp: tuple[str, ...] = ()
    ) -> OperationPlan:
        async with self._lock:
            plan = self.plan_uninstall(extension_id)
            assert plan.existing_installed is not None
            inst = plan.existing_installed
            exec_plan = build_uninstall_execution_plan(
                inst, restore_seccomp=self._confirmed_seccomp_restore(plan, restore_seccomp)
            )

            self._cancel_requested = False
            self._active_op = (extension_id, inst.release_id, OperationKind.UNINSTALL.value)
            self._op_state = ExtensionOperationState(
                extension_id=extension_id,
                extension_name=plan.extension.name,
                release_id=inst.release_id,
                kind=OperationKind.UNINSTALL.value,
                stage="uninstalling",
                message=_("Uninstalling {0}…").format(plan.extension.name),
                fraction=0.10,
                cancellable=False,
            )
            self._operation_logs[extension_id] = []
            self._emit(
                "operation-started",
                extension_id,
                inst.release_id,
                OperationKind.UNINSTALL.value,
            )

            try:
                self._emit_progress(
                    extension_id,
                    inst.release_id,
                    "uninstalling",
                    _("Uninstalling {0}...").format(plan.extension.name),
                    0.10,
                    cancellable=False,
                )
                self._emit_log(
                    extension_id,
                    f"Starting uninstall for {extension_id}@{inst.release_id}",
                )

                await self._execute_plan_transactions(
                    extension_id,
                    inst.release_id,
                    exec_plan,
                    new=None,
                    removed=[inst],
                    host_progress_range=(0.20, 0.85),
                )

                self._emit_progress(
                    extension_id,
                    inst.release_id,
                    "completed",
                    _("Completed"),
                    1.0,
                    cancellable=False,
                )
                self._emit_log(extension_id, "Successfully completed uninstall.")
                self._active_op = None
                self._op_state = None
                self._emit("installed-changed")
                self._emit(
                    "operation-completed",
                    extension_id,
                    inst.release_id,
                    OperationKind.UNINSTALL.value,
                    tuple(plan.notices),
                )
                return plan
            except Exception as exc:
                logger.error("Uninstall failed for %s: %s", extension_id, exc)
                self._fail_operation(extension_id, inst.release_id, exc)
                raise
            finally:
                self._active_op = None
                self._op_state = None

"""Host & AppImage environment helpers for Waydroid AIO Desktop (zero GTK/GLib)."""

from __future__ import annotations

import hashlib
import os
import shutil
from collections.abc import Mapping
from pathlib import Path

APP_ID = "io.github.waydroid_aio.Desktop"
FLATPAK = Path("/.flatpak-info").is_file()
APPIMAGE_DIR = (
    os.environ.get("WAYDROID_AIO_APPDIR")
    or os.environ.get("WAYDROID_HELPER_APPDIR")
    or os.environ.get("APPDIR")
)
_BUNDLED_AIO_TOOLS = (
    "waydroid",
    "adb",
    "waydroid-aio-xapk",
    "waydroid-aio-bridge",
)
_SYSTEM_PATH = "/usr/bin:/bin"
_INTERPRETER_ENV = ("LD_LIBRARY_PATH", "LD_PRELOAD", "PYTHONPATH", "PYTHONHOME")


def _active_appimage_dir() -> str | None:
    return (
        os.environ.get("WAYDROID_AIO_APPDIR")
        or os.environ.get("WAYDROID_HELPER_APPDIR")
        or os.environ.get("APPDIR")
        or APPIMAGE_DIR
    )


def bundled_tool_path(name: str) -> str | None:
    """Resolve a tool bundled inside the merged AIO.AppImage (`$APPDIR/bin/<name>`)."""
    appdir = _active_appimage_dir()
    if not appdir:
        return None
    candidate = Path(appdir) / "bin" / name
    if candidate.is_file():
        return str(candidate)
    return None


def is_bundled_aio_tool(cmd: str) -> bool:
    """Return True when `cmd` refers to a bundled AIO binary."""
    if cmd in _BUNDLED_AIO_TOOLS:
        return bundled_tool_path(cmd) is not None
    appdir = _active_appimage_dir()
    if appdir and cmd.startswith(f"{appdir}/bin/"):
        return True
    return False


def host_command(*argv: str, env: dict[str, str] | None = None) -> list[str]:
    """Run with the host environment, using flatpak-spawn only inside Flatpak."""
    if not FLATPAK:
        return list(argv)
    overrides = [f"--env={key}={value}" for key, value in (env or {}).items()]
    return ["flatpak-spawn", "--host", "--watch-bus", *overrides, "--", *argv]


def _is_portable_mode(env: Mapping[str, str]) -> bool:
    """Return True when portable XDG isolation is active (WAYDROID_AIO_PORTABLE/HOME/sibling)."""
    portable_flag = env.get("WAYDROID_AIO_PORTABLE")
    if portable_flag == "0":
        return False
    if portable_flag == "1":
        return True
    if env.get("WAYDROID_AIO_HOME"):
        return True
    appimage = env.get("APPIMAGE")
    if appimage:
        try:
            if (Path(appimage).resolve().parent / "waydroid-aio.portable").is_dir():
                return True
        except OSError:
            pass
    return False


def display_server_type(env: Mapping[str, str] | None = None) -> str:
    """Return 'wayland', 'x11', or 'unknown' without importing GTK/GDK."""
    source = os.environ if env is None else env
    session_type = (source.get("XDG_SESSION_TYPE") or "").strip().lower()
    if session_type in ("wayland", "x11"):
        return session_type
    if (source.get("WAYLAND_DISPLAY") or "").strip():
        return "wayland"
    if (source.get("DISPLAY") or "").strip():
        return "x11"
    return "unknown"


def supports_x11_window_control(env: Mapping[str, str] | None = None) -> bool:
    """Return True when direct X11 window positioning/stacking controls are supported."""
    return display_server_type(env) == "x11"


def host_environment(
    overrides: dict[str, str] | None = None, *, system_path: bool = False
) -> dict[str, str]:
    """Build a sanitized host environment, stripping AppImage runtime overrides."""
    env = os.environ.copy()
    appdir = _active_appimage_dir()
    portable = _is_portable_mode(env)
    if appdir:
        if "HOSTPATH" in env:
            env["PATH"] = env["HOSTPATH"]
        if not portable:
            for key in (
                "HOME",
                "XDG_CACHE_HOME",
                "XDG_CONFIG_HOME",
                "XDG_DATA_HOME",
                "XDG_STATE_HOME",
            ):
                host_key = f"HOST_{key}"
                if host_key in env:
                    env[key] = env[host_key]
            portable_config = env.get("REAL_HOME") or env.get("REAL_XDG_CONFIG_HOME")
            if portable_config and env.get("GSETTINGS_BACKEND") == "keyfile":
                env.pop("GSETTINGS_BACKEND", None)
        else:
            if "HOST_HOME" in env:
                env["HOME"] = env["HOST_HOME"]

        app_prefix = f"{appdir}/"
        for key, value in list(env.items()):
            if key in ("PATH", "XDG_DATA_DIRS", "XDG_CONFIG_DIRS"):
                env[key] = os.pathsep.join(
                    entry
                    for entry in value.split(os.pathsep)
                    if entry != appdir and not entry.startswith(app_prefix)
                )
            elif key.startswith("WAYDROID_AIO_"):
                if key == "WAYDROID_AIO_APPDIR":
                    del env[key]
            elif (
                key.startswith(("APPIMAGE_", "SHARUN_", "CROSS_LIBC_", "HOST_XDG_", "REAL_XDG_"))
                or key
                in (
                    "APPDIR",
                    "APPIMAGE",
                    "APPOFFSET",
                    "ARGV0",
                    "OWD",
                    "URUNTIME",
                    "URUNTIME_DIR",
                    "HOSTPATH",
                    "HOST_HOME",
                    "HOST_KERNEL_VERSION",
                    "REAL_HOME",
                    "PATH_MAPPING",
                )
                or appdir in value
            ):
                del env[key]

    if system_path:
        path = f"{_SYSTEM_PATH}{os.pathsep}{env.get('PATH', '')}"
        env["PATH"] = os.pathsep.join(dict.fromkeys(filter(None, path.split(os.pathsep))))
        for key in _INTERPRETER_ENV:
            env.pop(key, None)
    env.update(overrides or {})
    return env


def bundled_environment(overrides: dict[str, str] | None = None) -> dict[str, str]:
    """Environment for AIO-bundled tools (`waydroid`, `adb`, `waydroid-aio-*`)."""
    env = host_environment(system_path=True)
    appdir = _active_appimage_dir()
    if appdir:
        app_bin = str(Path(appdir) / "bin")
        parts = [app_bin, *filter(None, env.get("PATH", "").split(os.pathsep))]
        env["PATH"] = os.pathsep.join(dict.fromkeys(parts))
        env["APPDIR"] = appdir
        env["WAYDROID_AIO_APPDIR"] = appdir
        env["WAYDROID_HELPER_APPDIR"] = appdir
        env["PYTHONDONTWRITEBYTECODE"] = "1"
    for key, value in os.environ.items():
        if key.startswith("WAYDROID_AIO_"):
            env[key] = value
    env.update(overrides or {})
    return env


def adb_environment(overrides: dict[str, str] | None = None) -> dict[str, str]:
    """Environment for ADB invocations, falling back to bundled `$APPDIR/bin/adb`."""
    if FLATPAK:
        return {**os.environ, **(overrides or {})}
    env = host_environment(overrides, system_path=True)
    if "ANDROID_USER_HOME" not in (overrides or {}):
        android_user_home = os.environ.get("ANDROID_USER_HOME")
        if not android_user_home and _is_portable_mode(os.environ):
            android_user_home = str(aio_home_dir() / "xdg" / "android")
        if android_user_home:
            env["ANDROID_USER_HOME"] = android_user_home
    appdir = _active_appimage_dir()
    if appdir and not shutil.which("adb", path=env.get("PATH", "")):
        env["PATH"] = (
            f"{env['PATH']}{os.pathsep}{Path(appdir) / 'bin'}"
            if env.get("PATH")
            else str(Path(appdir) / "bin")
        )
    return env


def system_command(argv: list[str], env: dict[str, str] | None = None) -> list[str]:
    """Resolve bundled AIO executables or Flatpak host wrappers."""
    if not FLATPAK:
        if argv and argv[0] in _BUNDLED_AIO_TOOLS:
            resolved = bundled_tool_path(argv[0])
            if resolved:
                return [resolved, *argv[1:]]
        return argv
    if argv and argv[0] in ("waydroid", "systemctl"):
        return host_command(*argv, env=env)
    return argv


def host_data_dir() -> Path:
    """Resolve user data directory without GLib."""
    if FLATPAK or _active_appimage_dir():
        return Path(
            os.environ.get("HOST_XDG_DATA_HOME")
            or Path(os.environ.get("HOST_HOME") or Path.home()) / ".local" / "share"
        )
    return Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))


def host_config_dir() -> Path:
    """Resolve user config directory without GLib."""
    if FLATPAK or _active_appimage_dir():
        return Path(
            os.environ.get("HOST_XDG_CONFIG_HOME")
            or Path(os.environ.get("HOST_HOME") or Path.home()) / ".config"
        )
    return Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))


def display_directory() -> Path:
    """Resolve user runtime directory for Wayland sockets without GLib."""
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    return runtime / "app" / APP_ID if FLATPAK else runtime


def aio_home_dir() -> Path:
    """Resolve the active Waydroid AIO home directory."""
    env_home = os.environ.get("WAYDROID_AIO_HOME")
    if env_home:
        return Path(env_home).expanduser().resolve()
    appimage = os.environ.get("APPIMAGE")
    if appimage:
        sibling = Path(appimage).resolve().parent / "waydroid-aio.portable"
        if sibling.is_dir():
            return sibling
    xdg_data = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return (Path(xdg_data) / "waydroid-aio").expanduser().resolve()


def _allowed_user_runtime_root() -> Path:
    """Return the canonical per-user runtime root accepted by the root Host Bridge."""
    return Path(f"/run/user/{os.getuid()}").resolve()


def aio_home_runtime_dir(aio_home: Path | None = None) -> Path:
    """Resolve a per-aio_home private runtime directory for bridge.sock and sync.sock."""
    base = (aio_home or aio_home_dir()).expanduser().resolve()
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    sock_dir: Path | None = None
    if runtime_dir:
        try:
            resolved_rt = Path(runtime_dir).expanduser().resolve()
            allowed_rt = _allowed_user_runtime_root()
            if resolved_rt == allowed_rt or resolved_rt.is_relative_to(allowed_rt):
                digest = hashlib.sha256(str(base).encode("utf-8")).hexdigest()[:16]
                sock_dir = resolved_rt / "waydroid-aio" / digest
        except OSError:
            sock_dir = None
    if sock_dir is None:
        sock_dir = base / "run"
    try:
        sock_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(sock_dir, 0o700)
    except OSError:
        pass
    return sock_dir


def aio_cache_dir(aio_home: Path | None = None) -> Path:
    """Portable cache directory inside WAYDROID_AIO_HOME."""
    base = (aio_home or aio_home_dir()).expanduser().resolve()
    path = base / "cache"
    path.mkdir(parents=True, exist_ok=True)
    return path


def aio_config_dir(aio_home: Path | None = None) -> Path:
    """Portable config directory inside WAYDROID_AIO_HOME (or active instance helper-config)."""
    inst_dir = os.environ.get("WAYDROID_AIO_INSTANCE_DIR")
    if inst_dir and aio_home is None:
        path = Path(inst_dir).expanduser().resolve() / "helper-config"
        path.mkdir(parents=True, exist_ok=True)
        return path
    base = (aio_home or aio_home_dir()).expanduser().resolve()
    path = base / "config"
    path.mkdir(parents=True, exist_ok=True)
    return path


def aio_shared_dir(instance_id: str | None = None, aio_home: Path | None = None) -> Path:
    """Host-side shared media/screenshots/recordings folder inside WAYDROID_AIO_HOME."""
    inst_dir = os.environ.get("WAYDROID_AIO_INSTANCE_DIR")
    if inst_dir and instance_id is None and aio_home is None:
        path = Path(inst_dir).expanduser().resolve() / "shared"
    else:
        base = (aio_home or aio_home_dir()).expanduser().resolve()
        inst = instance_id or os.environ.get("WAYDROID_AIO_INSTANCE") or "default"
        path = base / "instances" / inst / "shared"
    path.mkdir(parents=True, exist_ok=True)
    return path

"""Client for the privileged `waydroid-aio-bridge` Host Bridge CLI (zero GTK)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import socket
import stat
import sys
from pathlib import Path

from .host import aio_home_runtime_dir, host_environment
from .instance_store import InstanceConfig, resolve_aio_home
from .streams import read_bounded_line
from .subprocess_manager import SubprocessError


class BridgeError(SubprocessError):
    """Structured error raised when Host Bridge elevation or execution fails."""

    def __init__(
        self,
        returncode: int,
        stderr: str | bytes,
        *,
        title: str = "Host Bridge Error",
        summary: str | None = None,
        cancelled: bool = False,
    ):
        super().__init__(returncode, stderr)
        self.title = title
        self.summary = (
            (summary or self.stderr.splitlines()[0]) if (summary or self.stderr) else title
        )
        self.cancelled = cancelled

    @property
    def details(self) -> str:
        return self.stderr

    @property
    def timed_out(self) -> bool:
        return self.returncode == 124


class BridgeClient:
    """Builds and executes `pkexec waydroid-aio-bridge <subcmd> ...` invocations."""

    def __init__(
        self,
        appdir: Path | None = None,
        aio_home: Path | None = None,
        socket_path: Path | None = None,
    ):
        self.appdir: Path = (appdir or self._resolve_default_appdir()).expanduser().resolve()
        self.aio_home: Path = (aio_home or resolve_aio_home()).expanduser().resolve()
        self.socket_path: Path = socket_path or self.default_socket_path(self.aio_home)
        self._session_proc: asyncio.subprocess.Process | None = None
        self._session_lock: asyncio.Lock | None = None
        self._session_timed_out: bool = False

    @staticmethod
    def default_socket_path(aio_home: Path | None = None) -> Path:
        base = (aio_home or resolve_aio_home()).expanduser().resolve()
        return aio_home_runtime_dir(base) / "bridge.sock"

    @staticmethod
    def _resolve_default_appdir() -> Path:
        env_appdir = (
            os.environ.get("WAYDROID_AIO_APPDIR")
            or os.environ.get("WAYDROID_HELPER_APPDIR")
            or os.environ.get("APPDIR")
        )
        if env_appdir:
            return Path(env_appdir)
        return Path(sys.argv[0]).resolve().parent.parent

    _POLKIT_BRIDGE_BIN = Path("/usr/local/libexec/waydroid-aio-bridge")
    _POLKIT_POLICY_FILE = Path(
        "/usr/share/polkit-1/actions/io.github.waydroid_aio.Desktop.bridge.policy"
    )
    _POLKIT_MANIFEST_FILE = Path("/usr/local/libexec/waydroid-aio-runtime.sha256")

    @classmethod
    def _is_verified_root_file(cls, path: Path, *, executable: bool = False) -> bool:
        try:
            st = os.lstat(path)
        except OSError:
            return False
        if not stat.S_ISREG(st.st_mode):
            return False
        if st.st_uid != 0:
            return False
        if st.st_mode & 0o022:
            return False
        if executable and not os.access(path, os.X_OK):
            return False
        return True

    @staticmethod
    def _sha256_regular_file(path: Path) -> str | None:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(str(path), flags)
        except OSError:
            return None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                os.close(fd)
                return None
            hasher = hashlib.sha256()
            with os.fdopen(fd, "rb") as fh:
                for chunk in iter(lambda: fh.read(65536), b""):
                    hasher.update(chunk)
            return hasher.hexdigest()
        except OSError:
            return None

    def resolve_bridge_bin(self) -> str:
        candidate = self.appdir / "bin" / "waydroid-aio-bridge"
        if (
            self._is_verified_root_file(self._POLKIT_BRIDGE_BIN, executable=True)
            and self._is_verified_root_file(self._POLKIT_POLICY_FILE)
            and self._is_verified_root_file(self._POLKIT_MANIFEST_FILE)
            and candidate.is_file()
            and not candidate.is_symlink()
        ):
            polkit_digest = self._sha256_regular_file(self._POLKIT_BRIDGE_BIN)
            bundled_digest = self._sha256_regular_file(candidate)
            if polkit_digest and bundled_digest and polkit_digest == bundled_digest:
                return str(self._POLKIT_BRIDGE_BIN)
        if candidate.is_file():
            return str(candidate)
        return shutil.which("waydroid-aio-bridge") or "waydroid-aio-bridge"

    def build_argv(self, subcmd: str, **kwargs) -> list[str]:
        """Construct the full `pkexec waydroid-aio-bridge <subcmd>` argument vector."""
        argv: list[str] = [
            "pkexec",
            self.resolve_bridge_bin(),
            subcmd,
            "--appdir",
            str(self.appdir),
            "--aio-home",
            str(self.aio_home),
        ]
        if subcmd == "ensure-instance":
            argv.extend(
                [
                    "--instance",
                    str(kwargs["instance"]),
                    "--slot",
                    str(kwargs["slot"]),
                    "--uid",
                    str(kwargs.get("uid", os.getuid())),
                    "--gid",
                    str(kwargs.get("gid", os.getgid())),
                ]
            )
        elif subcmd == "ensure-instances":
            raw_instances = kwargs["instances"]
            if isinstance(raw_instances, str):
                specs = raw_instances
            else:
                specs = ",".join(f"{cfg.id}:{cfg.slot}" for cfg in raw_instances)
            argv.extend(
                [
                    "--instances",
                    specs,
                    "--uid",
                    str(kwargs.get("uid", os.getuid())),
                    "--gid",
                    str(kwargs.get("gid", os.getgid())),
                ]
            )
        elif subcmd == "stop-instance":
            argv.extend(
                [
                    "--instance",
                    str(kwargs["instance"]),
                    "--slot",
                    str(kwargs["slot"]),
                    "--uid",
                    str(kwargs.get("uid", os.getuid())),
                    "--gid",
                    str(kwargs.get("gid", os.getgid())),
                ]
            )
        elif subcmd == "stop-all":
            argv.extend(
                [
                    "--uid",
                    str(kwargs.get("uid", os.getuid())),
                    "--gid",
                    str(kwargs.get("gid", os.getgid())),
                ]
            )
        elif subcmd == "init-images":
            argv.extend(
                [
                    "--instance",
                    str(kwargs["instance"]),
                    "--slot",
                    str(kwargs["slot"]),
                    "--system-type",
                    str(kwargs["system_type"]).upper(),
                    "--uid",
                    str(kwargs.get("uid", os.getuid())),
                    "--gid",
                    str(kwargs.get("gid", os.getgid())),
                ]
            )
            images_path = kwargs.get("images_path")
            if images_path:
                argv.extend(["--images-path", str(images_path)])
        elif subcmd == "run-ext-tx":
            argv.extend(
                [
                    "--instance",
                    str(kwargs["instance"]),
                    "--slot",
                    str(kwargs["slot"]),
                    "--plan",
                    str(kwargs["plan"]),
                ]
            )
            if "uid" in kwargs and "gid" in kwargs:
                argv.extend(["--uid", str(kwargs["uid"]), "--gid", str(kwargs["gid"])])
        elif subcmd == "delete-instance":
            argv.extend(
                [
                    "--instance",
                    str(kwargs["instance"]),
                    "--slot",
                    str(kwargs["slot"]),
                    "--uid",
                    str(kwargs.get("uid", os.getuid())),
                    "--gid",
                    str(kwargs.get("gid", os.getgid())),
                ]
            )
        elif subcmd == "apply-limits":
            argv.extend(
                [
                    "--slot",
                    str(kwargs["slot"]),
                    "--cpu-cores",
                    str(int(kwargs.get("cpu_cores") or 0)),
                    "--ram-mb",
                    str(int(kwargs.get("ram_mb") or 0)),
                    "--eco",
                    "1" if kwargs.get("eco", False) else "0",
                ]
            )
            if kwargs.get("eco_cpu_quota") is not None:
                quota = max(5, min(100, int(kwargs["eco_cpu_quota"])))
                argv.extend(["--eco-cpu-quota", str(quota)])
        else:
            raise ValueError(f"Unsupported waydroid-aio-bridge subcommand: {subcmd}")
        return argv

    async def _rpc(
        self, subcmd: str, args: list[str] | None = None, *, timeout: float = 300.0
    ) -> dict:
        reader, writer = await asyncio.wait_for(
            asyncio.open_unix_connection(str(self.socket_path)),
            timeout=2.0,
        )
        try:
            payload = json.dumps({"subcmd": subcmd, "args": args or []}) + "\n"
            writer.write(payload.encode("utf-8"))
            await writer.drain()
            raw = await asyncio.wait_for(
                read_bounded_line(reader, max_bytes=4 * 1024 * 1024),
                timeout=timeout,
            )
            if not raw:
                raise ConnectionError("Bridge session closed connection")
            return json.loads(raw.decode("utf-8"))
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    async def ping_session(self) -> bool:
        if not self.socket_path.exists():
            return False
        try:
            resp = await self._rpc("ping", timeout=2.0)
            if resp.get("rc") != 0:
                return False
            resp_home = resp.get("aio_home")
            if resp_home is not None:
                if Path(str(resp_home)).expanduser().resolve() != self.aio_home.resolve():
                    return False
            resp_bridge_sha = resp.get("bridge_sha256")
            if isinstance(resp_bridge_sha, str) and resp_bridge_sha:
                candidate = self.appdir / "bin" / "waydroid-aio-bridge"
                local_sha = (
                    self._sha256_regular_file(candidate)
                    if candidate.is_file() and not candidate.is_symlink()
                    else None
                )
                if local_sha and resp_bridge_sha != local_sha:
                    try:
                        await self._rpc("shutdown", timeout=2.0)
                    except Exception:
                        pass
                    return False
            return True
        except Exception:
            return False

    async def start_session(self, parent_pid: int | None = None) -> bool:
        """Start the single-elevation root session bridge once (one pkexec prompt)."""
        if await self.ping_session():
            return True
        pid = parent_pid if parent_pid is not None else os.getpid()
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.socket_path.parent, 0o700)
        except OSError:
            pass
        argv = [
            "pkexec",
            self.resolve_bridge_bin(),
            "serve",
            "--appdir",
            str(self.appdir),
            "--aio-home",
            str(self.aio_home),
            "--socket",
            str(self.socket_path),
            "--uid",
            str(os.getuid()),
            "--gid",
            str(os.getgid()),
            "--parent-pid",
            str(pid),
        ]
        self._session_proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            env=host_environment(system_path=True),
        )
        self._session_timed_out = False
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 60.0
        while loop.time() < deadline:
            if await self.ping_session():
                return True
            if self._session_proc.returncode is not None:
                return False
            await asyncio.sleep(0.15)
        # Timed out waiting for session bridge: terminate process rather than leaking it.
        self._session_timed_out = True
        if self._session_proc.returncode is None:
            try:
                self._session_proc.kill()
                await self._session_proc.wait()
            except Exception:
                pass
        return False

    async def _ensure_session(self) -> bool:
        """Lazily (re)start the root session bridge, serialising concurrent callers.

        Raises `BridgeError` when authorization is dismissed/denied, fails, or times out
        so callers never fall back to a second `pkexec` prompt.
        """
        if self._session_lock is None:
            self._session_lock = asyncio.Lock()
        async with self._session_lock:
            if await self.ping_session():
                return True
            if await self.start_session():
                return True
            proc = self._session_proc
            stderr_text = ""
            proc_stderr = getattr(proc, "stderr", None) if proc is not None else None
            if proc is not None and proc_stderr is not None and proc.returncode is not None:
                try:
                    raw_err = await asyncio.wait_for(proc_stderr.read(), timeout=0.5)
                    stderr_text = raw_err.decode(errors="replace").strip()
                except Exception:
                    pass
            if proc is not None and proc.returncode in (126, 127):
                raise BridgeError(
                    proc.returncode,
                    stderr_text or "Authorization for the Host Bridge was cancelled or denied.",
                    title="Authorization Cancelled",
                    summary="Administrator authorization for the Host Bridge was cancelled or denied.",
                    cancelled=True,
                )
            if self._session_timed_out:
                rc = 124
            else:
                rc = proc.returncode if (proc is not None and proc.returncode is not None) else 124
            raise BridgeError(
                rc,
                stderr_text or "Timed out waiting for the Host Bridge session to start.",
                title="Host Bridge Unavailable",
                summary=(
                    "The Host Bridge did not respond in time. Ensure Polkit is available "
                    "and retry the action."
                    if rc == 124
                    else (
                        stderr_text.splitlines()[-1]
                        if stderr_text
                        else "Host Bridge failed to start."
                    )
                ),
            )

    async def ensure_running(self) -> bool:
        """Ensure the root session Host Bridge is running (single pkexec elevation)."""
        return await self._ensure_session()

    async def register_lease(self) -> bool:
        """Register this process's PID lease with the running Host Bridge session."""
        if not self.socket_path.exists():
            return False
        try:
            resp = await self._rpc("register-lease", timeout=2.0)
            return resp.get("rc") == 0
        except Exception:
            return False

    def release_lease_sync(self) -> None:
        """Release this process's PID lease (bridge stays alive while other leased processes exist)."""
        if not self.socket_path.exists():
            return
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(1.0)
                sock.connect(str(self.socket_path))
                sock.sendall(b'{"subcmd":"release-lease"}\n')
        except OSError:
            pass

    def stop_session_sync(self, *, force: bool = False) -> None:
        """Best-effort synchronous lease release / shutdown of the Host Bridge on window close."""
        if not self.socket_path.exists():
            return
        payload = (
            b'{"subcmd":"shutdown","force":true}\n' if force else b'{"subcmd":"release-lease"}\n'
        )
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(1.0)
                sock.connect(str(self.socket_path))
                sock.sendall(payload)
        except OSError:
            pass

    @staticmethod
    def _strip_pinned_session_args(args: list[str]) -> list[str]:
        """Strip flags pinned at `serve` startup so RPC callers never send privileged overrides."""
        pinned = {"--appdir", "--aio-home", "--uid", "--gid"}
        filtered: list[str] = []
        idx = 0
        while idx < len(args):
            tok = args[idx]
            if tok in pinned:
                idx += 2
                continue
            if any(tok.startswith(f"{flag}=") for flag in pinned):
                idx += 1
                continue
            filtered.append(tok)
            idx += 1
        return filtered

    async def _session_call(self, argv: list[str]) -> str:
        resp = await self._rpc(argv[2], self._strip_pinned_session_args(argv[3:]))
        rc = int(resp.get("rc", 1))
        if rc != 0:
            err = str(resp.get("stderr") or resp.get("stdout") or "Bridge command failed")
            raise BridgeError(rc, err)
        return str(resp.get("stdout", ""))

    async def _run(self, argv: list[str]) -> str:
        # Prefer the root session bridge (0 pkexec prompts). If it is not running
        # (startup prompt dismissed, crashed, ...), start it once now so later
        # operations reuse it instead of prompting for every command.
        if len(argv) >= 3 and argv[0] == "pkexec":
            if self.socket_path.exists():
                try:
                    return await self._session_call(argv)
                except asyncio.TimeoutError as exc:
                    raise BridgeError(
                        124,
                        f"Timed out waiting for Host Bridge command '{argv[2]}'.",
                        title="Host Bridge Timeout",
                    ) from exc
                except (OSError, ConnectionError):
                    # Verify whether the bridge is actually still alive before restarting
                    if await self.ping_session():
                        return await self._session_call(argv)
            if await self._ensure_session():
                try:
                    return await self._session_call(argv)
                except asyncio.TimeoutError as exc:
                    raise BridgeError(
                        124,
                        f"Timed out waiting for Host Bridge command '{argv[2]}'.",
                        title="Host Bridge Timeout",
                    ) from exc
                except (OSError, ConnectionError) as exc:
                    if await self.ping_session():
                        try:
                            return await self._session_call(argv)
                        except (OSError, ConnectionError) as retry_exc:
                            raise BridgeError(
                                1,
                                str(retry_exc),
                                title="Host Bridge Disconnected",
                                summary="Lost connection to the Host Bridge while running command.",
                            ) from retry_exc
                    raise BridgeError(
                        1,
                        str(exc),
                        title="Host Bridge Disconnected",
                        summary="Lost connection to the Host Bridge session.",
                    ) from exc

        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=host_environment(system_path=True),
        )
        try:
            stdout, stderr = await proc.communicate()
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        if proc.returncode != 0:
            raise SubprocessError(proc.returncode or 1, stderr or stdout)
        return stdout.decode(errors="replace")

    async def ensure_instance(self, cfg: InstanceConfig) -> str:
        return await self._run(
            self.build_argv(
                "ensure-instance",
                instance=cfg.id,
                slot=cfg.slot,
                uid=os.getuid(),
                gid=os.getgid(),
            )
        )

    async def ensure_instances(self, configs: list[InstanceConfig]) -> str:
        if not configs:
            return ""
        return await self._run(
            self.build_argv(
                "ensure-instances",
                instances=configs,
                uid=os.getuid(),
                gid=os.getgid(),
            )
        )

    async def stop_instance(self, cfg: InstanceConfig) -> str:
        return await self._run(self.build_argv("stop-instance", instance=cfg.id, slot=cfg.slot))

    async def stop_all(self) -> str:
        return await self._run(self.build_argv("stop-all"))

    async def init_images(
        self,
        cfg: InstanceConfig,
        system_type: str,
        images_path: Path | None = None,
    ) -> str:
        return await self._run(
            self.build_argv(
                "init-images",
                instance=cfg.id,
                slot=cfg.slot,
                system_type=system_type,
                uid=os.getuid(),
                gid=os.getgid(),
                images_path=images_path,
            )
        )

    async def run_ext_tx(self, instance_id: str, slot: int, plan_path: Path) -> str:
        return await self._run(
            self.build_argv(
                "run-ext-tx",
                instance=instance_id,
                slot=slot,
                plan=plan_path,
                uid=os.getuid(),
                gid=os.getgid(),
            )
        )

    async def delete_instance(self, cfg: InstanceConfig) -> str:
        return await self._run(
            self.build_argv(
                "delete-instance",
                instance=cfg.id,
                slot=cfg.slot,
            )
        )

    async def apply_limits(
        self,
        slot: int,
        *,
        cpu_cores: int | None = 0,
        ram_mb: int | None = 0,
        eco: bool = False,
        eco_cpu_quota: int | None = None,
    ) -> str:
        return await self._run(
            self.build_argv(
                "apply-limits",
                slot=slot,
                cpu_cores=int(cpu_cores or 0),
                ram_mb=int(ram_mb or 0),
                eco=eco,
                eco_cpu_quota=eco_cpu_quota,
            )
        )

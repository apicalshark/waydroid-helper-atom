"""Client for the privileged `waydroid-aio-bridge` Host Bridge CLI (zero GTK)."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import shutil
import socket
import sys

from .host import host_environment
from .instance_store import InstanceConfig, resolve_aio_home
from .subprocess_manager import SubprocessError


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
        self.socket_path: Path = socket_path or self.default_socket_path()
        self._session_proc: asyncio.subprocess.Process | None = None
        self._session_lock: asyncio.Lock | None = None

    @staticmethod
    def default_socket_path() -> Path:
        runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
        if runtime_dir:
            return Path(runtime_dir) / "waydroid-aio-bridge.sock"
        return Path(f"/tmp/waydroid-aio-bridge-{os.getuid()}.sock")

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

    def resolve_bridge_bin(self) -> str:
        candidate = self.appdir / "bin" / "waydroid-aio-bridge"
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
                ]
            )
        elif subcmd == "stop-all":
            pass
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
        else:
            raise ValueError(f"Unsupported waydroid-aio-bridge subcommand: {subcmd}")
        return argv

    async def _rpc(self, subcmd: str, args: list[str] | None = None, *, timeout: float = 300.0) -> dict:
        reader, writer = await asyncio.wait_for(
            asyncio.open_unix_connection(str(self.socket_path)),
            timeout=2.0,
        )
        try:
            payload = json.dumps({"subcmd": subcmd, "args": args or []}) + "\n"
            writer.write(payload.encode("utf-8"))
            await writer.drain()
            raw = await asyncio.wait_for(reader.readline(), timeout=timeout)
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
            return resp.get("rc") == 0
        except Exception:
            return False

    async def start_session(self, parent_pid: int | None = None) -> bool:
        """Start the single-elevation root session bridge once (one pkexec prompt)."""
        if await self.ping_session():
            return True
        pid = parent_pid if parent_pid is not None else os.getpid()
        argv = [
            "pkexec",
            self.resolve_bridge_bin(),
            "serve",
            "--appdir",
            str(self.appdir),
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
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 60.0
        while loop.time() < deadline:
            if await self.ping_session():
                return True
            if self._session_proc.returncode is not None:
                return False
            await asyncio.sleep(0.15)
        return False

    async def _ensure_session(self) -> bool:
        """Lazily (re)start the root session bridge, serialising concurrent callers.

        Raises `SubprocessError` when the user dismissed / was denied the polkit prompt
        so callers don't immediately re-prompt with a one-shot `pkexec`.
        """
        if self._session_lock is None:
            self._session_lock = asyncio.Lock()
        async with self._session_lock:
            if await self.ping_session():
                return True
            if await self.start_session():
                return True
            proc = self._session_proc
            if proc is not None and proc.returncode in (126, 127):
                raise SubprocessError(
                    proc.returncode,
                    "Authorization for the Host Bridge was cancelled or denied.",
                )
            return False

    def stop_session_sync(self) -> None:
        """Best-effort synchronous shutdown of the session bridge on window close."""
        if not self.socket_path.exists():
            return
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(1.0)
                sock.connect(str(self.socket_path))
                sock.sendall(b'{"subcmd":"shutdown"}\n')
        except OSError:
            pass

    async def _session_call(self, argv: list[str]) -> str:
        resp = await self._rpc(argv[2], argv[3:])
        rc = int(resp.get("rc", 1))
        if rc != 0:
            err = resp.get("stderr") or resp.get("stdout") or "Bridge command failed"
            raise SubprocessError(rc, err)
        return str(resp.get("stdout", ""))

    async def _run(self, argv: list[str]) -> str:
        # Prefer the root session bridge (0 pkexec prompts). If it is not running
        # (startup prompt dismissed, crashed, ...), start it once now so later
        # operations reuse it instead of prompting for every command.
        if len(argv) >= 3 and argv[0] == "pkexec":
            if self.socket_path.exists():
                try:
                    return await self._session_call(argv)
                except (OSError, ConnectionError, asyncio.TimeoutError):
                    pass  # stale socket / dead session -> restart below
            if await self._ensure_session():
                try:
                    return await self._session_call(argv)
                except (OSError, ConnectionError, asyncio.TimeoutError):
                    pass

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
        return await self._run(
            self.build_argv("stop-instance", instance=cfg.id, slot=cfg.slot)
        )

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
            )
        )

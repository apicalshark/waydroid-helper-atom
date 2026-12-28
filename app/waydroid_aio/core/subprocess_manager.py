"""Async subprocess execution and lifecycle management (zero GTK/GLib)."""

from __future__ import annotations

import asyncio
import os
import shlex
from collections import deque
from dataclasses import dataclass, field
from typing import TypedDict
from weakref import WeakKeyDictionary

from .host import (
    adb_environment,
    bundled_environment,
    host_environment,
    is_bundled_aio_tool,
    system_command,
)
from .streams import communicate_bounded, iter_bounded_lines


class SubprocessResult(TypedDict):
    command: str
    key: str
    returncode: int
    stdout: str
    stderr: str
    process: asyncio.subprocess.Process | None


class SubprocessError(RuntimeError):
    """Raised when a managed subprocess exits with a non-zero status code."""

    def __init__(self, returncode: int, stderr: str | bytes):
        self.returncode: int = returncode
        self.stderr: str = stderr.decode(errors="replace") if isinstance(stderr, bytes) else stderr
        super().__init__(f"Command failed with return code {returncode}: {self.stderr}")


@dataclass
class SubprocessJob:
    """Handle for an in-flight or background subprocess."""

    command: str
    key: str
    process: asyncio.subprocess.Process | None = None
    _stdout_buf: deque[bytes] = field(default_factory=lambda: deque(maxlen=200))
    _stderr_buf: deque[bytes] = field(default_factory=lambda: deque(maxlen=200))
    _stdout_task: asyncio.Task[None] | None = None
    _stderr_task: asyncio.Task[None] | None = None
    _result_task: asyncio.Task[SubprocessResult] | None = None

    def __await__(self):
        return self.get().__await__()

    def start_capture(self) -> None:
        if self.process is None:
            return
        if self.process.stdout is not None and self._stdout_task is None:
            self._stdout_task = asyncio.create_task(
                self._drain_stream(self.process.stdout, self._stdout_buf)
            )
        if self.process.stderr is not None and self._stderr_task is None:
            self._stderr_task = asyncio.create_task(
                self._drain_stream(self.process.stderr, self._stderr_buf)
            )

    async def _drain_stream(
        self,
        stream: asyncio.StreamReader,
        buf: deque[bytes],
    ) -> None:
        try:
            async for chunk in iter_bounded_lines(stream, max_bytes=256 * 1024, truncate=True):
                buf.append(chunk)
        except Exception:
            return

    def stdout_text(self) -> str:
        return b"".join(self._stdout_buf).decode(errors="replace")

    def stderr_text(self) -> str:
        return b"".join(self._stderr_buf).decode(errors="replace")

    async def _join_capture_tasks(self) -> None:
        for task in (self._stdout_task, self._stderr_task):
            if task is not None:
                try:
                    await task
                except Exception:
                    pass

    async def _wait_for_result(self) -> SubprocessResult:
        if self.process is None:
            raise RuntimeError("Process has not been started")

        await self.process.wait()
        await self._join_capture_tasks()

        return {
            "command": self.command,
            "key": self.key,
            "returncode": self.process.returncode if self.process.returncode is not None else 1,
            "stdout": self.stdout_text(),
            "stderr": self.stderr_text(),
            "process": None,
        }

    def _ensure_result_task(self) -> asyncio.Task[SubprocessResult]:
        if self._result_task is None:
            self._result_task = asyncio.create_task(self._wait_for_result())
        return self._result_task

    async def get(
        self,
        timeout: float | None = None,
        check: bool = False,
    ) -> SubprocessResult:
        task = self._ensure_result_task()
        if timeout is None:
            result = await asyncio.shield(task)
        else:
            result = await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        if check and result["returncode"] != 0:
            raise SubprocessError(result["returncode"], result["stderr"])
        return result

    async def wait(
        self,
        timeout: float | None = None,
        check: bool = False,
    ) -> SubprocessResult:
        return await self.get(timeout=timeout, check=check)

    async def verify_started(self, timeout: float) -> None:
        try:
            await self.get(timeout=timeout, check=True)
        except asyncio.TimeoutError:
            return

    @property
    def returncode(self) -> int | None:
        if self.process is not None:
            return self.process.returncode
        if (
            self._result_task is not None
            and self._result_task.done()
            and not self._result_task.cancelled()
        ):
            try:
                return self._result_task.result()["returncode"]
            except Exception:
                return None
        return None

    def done(self) -> bool:
        if self.process is not None:
            return self.process.returncode is not None
        return self._result_task is not None and self._result_task.done()

    def cancel(self) -> bool:
        cancelled = False
        if self._result_task is not None:
            cancelled = self._result_task.cancel()
        if self.process is not None and self.process.returncode is None:
            self.process.kill()
            cancelled = True
        return cancelled

    def task(self) -> asyncio.Task[SubprocessResult]:
        return self._ensure_result_task()


class SubprocessManager:
    """Concurrency-limited async subprocess runner with AIO tool environment routing."""

    _semaphores: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
        WeakKeyDictionary()
    )

    def __init__(self, max_concurrency: int = 10):
        self._max_concurrency = max_concurrency

    def _get_semaphore(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        sem = self._semaphores.get(loop)
        if sem is None:
            sem = asyncio.Semaphore(self._max_concurrency)
            self._semaphores[loop] = sem
        return sem

    async def _spawn_process_unlocked(
        self,
        command: str,
        *,
        flag: bool = False,
        env: dict[str, str] | None = None,
        shell: bool = False,
    ) -> asyncio.subprocess.Process:
        if shell:
            return await asyncio.create_subprocess_shell(
                command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=host_environment(env, system_path=True),
                preexec_fn=os.setsid if flag else None,
            )
        argv = shlex.split(command)
        if not argv:
            raise ValueError("Subprocess command must not be empty")
        if argv[0] == "adb":
            env_vars = adb_environment(env)
        elif is_bundled_aio_tool(argv[0]):
            env_vars = bundled_environment(env)
        else:
            env_vars = host_environment(env, system_path=True)
        return await asyncio.create_subprocess_exec(
            *system_command(argv, env=env),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env_vars,
            preexec_fn=os.setsid if flag else None,
        )

    async def _spawn_process(
        self,
        command: str,
        *,
        flag: bool = False,
        env: dict[str, str] | None = None,
        shell: bool = False,
    ) -> asyncio.subprocess.Process:
        async with self._get_semaphore():
            return await self._spawn_process_unlocked(
                command,
                flag=flag,
                env=env,
                shell=shell,
            )

    async def start(
        self,
        command: str,
        *,
        env: dict[str, str] | None = None,
        flag: bool = False,
        shell: bool = False,
        key: str | None = None,
    ) -> SubprocessJob:
        """Start a long-running subprocess and return its live SubprocessJob handle."""
        process = await self._spawn_process(
            command,
            flag=flag,
            env=env,
            shell=shell,
        )
        job = SubprocessJob(
            command=command,
            key=key if key else command,
            process=process,
        )
        job.start_capture()
        return job

    async def _run_and_collect(
        self,
        command: str,
        *,
        env: dict[str, str] | None = None,
        flag: bool = False,
        shell: bool = False,
        timeout: float | None = None,
        key: str | None = None,
    ) -> SubprocessResult:
        async with self._get_semaphore():
            process = await self._spawn_process_unlocked(
                command,
                flag=flag,
                env=env,
                shell=shell,
            )
            try:
                stdout, stderr = await communicate_bounded(process, timeout=timeout)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                if process.returncode is None:
                    process.kill()
                await process.wait()
                raise

            result: SubprocessResult = {
                "command": command,
                "key": key if key else command,
                "returncode": process.returncode if process.returncode is not None else 1,
                "stdout": stdout.decode(errors="replace"),
                "stderr": stderr.decode(errors="replace"),
                "process": None,
            }
            if result["returncode"] != 0:
                raise SubprocessError(result["returncode"], result["stderr"])
            return result

    def submit(
        self,
        command: str,
        *,
        env: dict[str, str] | None = None,
        flag: bool = False,
        shell: bool = False,
        timeout: float | None = None,
        key: str | None = None,
    ) -> SubprocessJob:
        """Schedule a subprocess to run to completion and return a SubprocessJob handle."""
        return SubprocessJob(
            command=command,
            key=key if key else command,
            _result_task=asyncio.create_task(
                self._run_and_collect(
                    command,
                    env=env,
                    flag=flag,
                    shell=shell,
                    timeout=timeout,
                    key=key,
                )
            ),
        )

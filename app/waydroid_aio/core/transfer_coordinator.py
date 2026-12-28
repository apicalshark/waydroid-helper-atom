"""Headless transfer coordinator shared by MediaManagerDialog and DropZoneOverlay (zero GTK/GLib)."""

from __future__ import annotations

import asyncio
import posixpath
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .log import logger
from .media_service import MediaService
from .xapk_service import PackageInstallError, install_app_package

TransferKind = Literal["push", "pull", "install_pkg"]
TransferStatus = Literal["pending", "running", "completed", "failed", "cancelled"]
TransferCallback = Callable[..., Any]


@dataclass(slots=True)
class TransferTask:
    """State of a single queued, running, completed, failed, or cancelled transfer."""

    id: str
    kind: TransferKind
    label: str
    source: str
    destination: str
    status: TransferStatus = "pending"
    error: str = ""
    error_detail: str = ""
    progress: float | None = None
    retryable: bool = True
    dest_dir: str = ""


def build_breadcrumbs(root_path: str, current_path: str) -> list[tuple[str, str]]:
    """Build `(display_label, remote_path)` breadcrumb segments from `root_path` to `current_path`."""
    norm_root = posixpath.normpath(root_path.strip() or "/")
    norm_cur = posixpath.normpath(current_path.strip() or norm_root)
    if norm_cur != norm_root and not norm_cur.startswith(norm_root.rstrip("/") + "/"):
        norm_cur = norm_root

    root_label = posixpath.basename(norm_root.rstrip("/")) or "/"
    crumbs: list[tuple[str, str]] = [(root_label, norm_root)]
    if norm_cur == norm_root:
        return crumbs

    rel = norm_cur[len(norm_root.rstrip("/")) :].lstrip("/")
    running = norm_root.rstrip("/")
    for part in rel.split("/"):
        if not part or part in (".", ".."):
            continue
        running = f"{running}/{part}"
        crumbs.append((part, running))
    return crumbs


class TransferCoordinator:
    """Headless coordinator for ADB file transfers and App Package installs.

    Provides task tracking, cooperative cancellation, retryable errors, and
    subscriber events (`changed`, `completed`, `failed`, `cancelled`).
    """

    def __init__(
        self,
        get_serial: Callable[[], str | None],
        *,
        media_service_factory: Callable[[str], MediaService] = MediaService,
        package_installer: Callable[[str, Path], Any] = install_app_package,
    ) -> None:
        self._get_serial = get_serial
        self._media_service_factory = media_service_factory
        self._package_installer = package_installer
        self._tasks: dict[str, TransferTask] = {}
        self._order: list[str] = []
        self._asyncio_tasks: dict[str, asyncio.Task[Any]] = {}
        self._listeners: dict[str, list[TransferCallback]] = {}

    def on(self, event: str, callback: TransferCallback) -> None:
        callbacks = self._listeners.setdefault(event, [])
        if callback not in callbacks:
            callbacks.append(callback)

    def off(self, event: str, callback: TransferCallback) -> None:
        callbacks = self._listeners.get(event)
        if callbacks and callback in callbacks:
            callbacks.remove(callback)

    def _emit(self, event: str, *args: Any) -> None:
        for cb in list(self._listeners.get(event, [])):
            try:
                cb(*args)
            except Exception as exc:
                logger.warning("TransferCoordinator listener for %s raised: %s", event, exc)

    @property
    def tasks(self) -> list[TransferTask]:
        return [self._tasks[tid] for tid in self._order if tid in self._tasks]

    @property
    def active_tasks(self) -> list[TransferTask]:
        return [t for t in self.tasks if t.status in ("pending", "running")]

    @property
    def failed_tasks(self) -> list[TransferTask]:
        return [t for t in self.tasks if t.status == "failed"]

    def get_task(self, task_id: str) -> TransferTask | None:
        return self._tasks.get(task_id)

    def clear_finished(self) -> None:
        keep = [
            tid
            for tid in self._order
            if tid in self._tasks and self._tasks[tid].status in ("pending", "running")
        ]
        removed = set(self._order) - set(keep)
        for tid in removed:
            self._tasks.pop(tid, None)
            self._asyncio_tasks.pop(tid, None)
        self._order = keep
        self._emit("changed")

    def enqueue_push(self, local_path: Path, remote_dir: str) -> TransferTask:
        task = TransferTask(
            id=uuid.uuid4().hex[:10],
            kind="push",
            label=f"Sending {local_path.name} to {remote_dir}",
            source=str(local_path),
            destination=remote_dir,
        )
        return self._register_and_start(task)

    def enqueue_pull(self, remote_path: str, local_dir: Path) -> TransferTask:
        name = posixpath.basename(remote_path.rstrip("/")) or remote_path
        task = TransferTask(
            id=uuid.uuid4().hex[:10],
            kind="pull",
            label=f"Exporting {name}",
            source=remote_path,
            destination=str(local_dir),
            dest_dir=str(local_dir),
        )
        return self._register_and_start(task)

    def enqueue_install(self, package_path: Path) -> TransferTask:
        task = TransferTask(
            id=uuid.uuid4().hex[:10],
            kind="install_pkg",
            label=f"Installing {package_path.name}",
            source=str(package_path),
            destination="android",
        )
        return self._register_and_start(task)

    def _register_and_start(self, task: TransferTask) -> TransferTask:
        self._tasks[task.id] = task
        self._order.append(task.id)
        self._emit("changed")
        atask = asyncio.create_task(self._run_task(task))
        self._asyncio_tasks[task.id] = atask
        return task

    async def _run_task(self, task: TransferTask) -> None:
        serial = self._get_serial()
        if not serial:
            task.status = "failed"
            task.error = "Android Instance is not connected over ADB."
            self._emit("failed", task)
            self._emit("changed")
            return

        task.status = "running"
        task.error = ""
        task.error_detail = ""
        task.progress = None
        self._emit("changed")
        try:
            if task.kind == "push":
                svc = self._media_service_factory(serial)
                await svc.push(Path(task.source), task.destination)
            elif task.kind == "pull":
                svc = self._media_service_factory(serial)
                saved = await svc.pull(task.source, Path(task.destination))
                task.destination = str(saved)
            elif task.kind == "install_pkg":
                await self._package_installer(serial, Path(task.source))
            task.status = "completed"
            task.progress = 1.0
            self._emit("completed", task)
        except asyncio.CancelledError:
            task.status = "cancelled"
            task.error = "Transfer cancelled."
            self._emit("cancelled", task)
        except PackageInstallError as exc:
            logger.warning("Transfer %s (%s) failed: %s", task.id, task.kind, exc.summary)
            task.status = "failed"
            task.error = exc.summary
            task.error_detail = exc.detail
            self._emit("failed", task)
        except Exception as exc:
            logger.exception("Transfer %s (%s) failed", task.id, task.kind)
            task.status = "failed"
            task.error = str(exc)
            task.error_detail = ""
            self._emit("failed", task)
        finally:
            self._asyncio_tasks.pop(task.id, None)
            self._emit("changed")

    def cancel_task(self, task_id: str) -> bool:
        task = self._tasks.get(task_id)
        if task is None or task.status not in ("pending", "running"):
            return False
        atask = self._asyncio_tasks.get(task_id)
        if atask is not None and not atask.done():
            atask.cancel()
            return True
        task.status = "cancelled"
        task.error = "Transfer cancelled."
        self._emit("cancelled", task)
        self._emit("changed")
        return True

    def cancel_all(self) -> int:
        count = 0
        for task in list(self.active_tasks):
            if self.cancel_task(task.id):
                count += 1
        return count

    def retry_task(self, task_id: str) -> TransferTask | None:
        prev = self._tasks.get(task_id)
        if prev is None or prev.status not in ("failed", "cancelled") or not prev.retryable:
            return None
        self._tasks.pop(task_id, None)
        self._asyncio_tasks.pop(task_id, None)
        if task_id in self._order:
            self._order.remove(task_id)
        if prev.kind == "push":
            return self.enqueue_push(Path(prev.source), prev.destination)
        if prev.kind == "pull":
            local_dir = Path(prev.dest_dir) if prev.dest_dir else Path(prev.destination)
            return self.enqueue_pull(prev.source, local_dir)
        if prev.kind == "install_pkg":
            return self.enqueue_install(Path(prev.source))
        self._emit("changed")
        return None

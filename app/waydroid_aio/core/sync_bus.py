"""Headless Multi-Instance Sync Bus over a user-space Unix domain socket (zero GTK)."""

from __future__ import annotations

import asyncio
import inspect
import json
import math
import os
import random
import socket
import struct
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from .atomic_fs import async_file_lock
from .host import aio_home_runtime_dir
from .instance_store import resolve_aio_home
from .log import logger
from .streams import iter_bounded_lines

_SO_PEERCRED = getattr(socket, "SO_PEERCRED", 17)
_MAX_CLIENT_QUEUE = 256
_MAX_PENDING_JITTER_TASKS = 64
_RECONNECT_INITIAL_S = 0.25
_RECONNECT_MAX_S = 5.0
_MAX_SYNC_FRAME_BYTES = 1024 * 1024
_async_file_lock = async_file_lock


def compute_window_layout(
    mode: str,
    count: int,
    screen_width: int,
    screen_height: int,
    *,
    margin: int = 24,
    cols: int | None = None,
) -> list[tuple[int, int, int, int]]:
    """Compute (x, y, width, height) rects for grid or diagonal multi-window arrangement."""
    n = max(1, int(count))
    sw = max(320, int(screen_width))
    sh = max(240, int(screen_height))
    gap = max(0, min(128, int(margin)))
    if mode == "diagonal":
        win_w = max(360, int(sw * 0.55))
        win_h = max(300, int(sh * 0.6))
        step_x = 0 if n == 1 else min(72, max(24, (sw - win_w - gap * 2) // max(1, n - 1)))
        step_y = 0 if n == 1 else min(56, max(24, (sh - win_h - gap * 2) // max(1, n - 1)))
        return [(gap + idx * step_x, gap + idx * step_y, win_w, win_h) for idx in range(n)]

    eff_cols = (
        max(1, min(n, int(cols)))
        if (cols is not None and int(cols) > 0)
        else math.ceil(math.sqrt(n))
    )
    rows = math.ceil(n / eff_cols)
    cell_w = max(320, (sw - gap * (eff_cols + 1)) // eff_cols)
    cell_h = max(240, (sh - gap * (rows + 1)) // rows)
    rects: list[tuple[int, int, int, int]] = []
    for idx in range(n):
        r, c = divmod(idx, eff_cols)
        x = gap + c * (cell_w + gap)
        y = gap + r * (cell_h + gap)
        rects.append((x, y, cell_w, cell_h))
    return rects


def default_sync_socket_path(aio_home: Path | None = None) -> Path:
    base = (aio_home or resolve_aio_home()).expanduser().resolve()
    return aio_home_runtime_dir(base) / "sync.sock"


def normalize_point(x: int, y: int, width: int, height: int) -> tuple[float, float]:
    nx = max(0.0, min(1.0, x / width)) if width > 0 else 0.0
    ny = max(0.0, min(1.0, y / height)) if height > 0 else 0.0
    return nx, ny


def denormalize_point(nx: float, ny: float, width: int, height: int) -> tuple[int, int]:
    x = max(0, min(width, round(max(0.0, min(1.0, nx)) * width)))
    y = max(0, min(height, round(max(0.0, min(1.0, ny)) * height)))
    return x, y


def _peer_uid_matches(writer: asyncio.StreamWriter) -> bool:
    """Verify the connected Unix peer belongs to the same effective UID via SO_PEERCRED."""
    sock = writer.get_extra_info("socket")
    if sock is None:
        return False
    try:
        raw = sock.getsockopt(socket.SOL_SOCKET, _SO_PEERCRED, struct.calcsize("3I"))
        _pid, uid, _gid = struct.unpack("3I", raw)
        return uid == os.geteuid()
    except OSError:
        return False


class SyncConnectionState(StrEnum):
    """Typed transport lifecycle state for `SyncBus`."""

    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    RECONNECTING = "reconnecting"


class SyncRoleState(StrEnum):
    """Typed high-level sync status for an Emulator Window."""

    IDLE = "idle"
    MASTER = "master"
    PAUSED = "paused"
    FOLLOWER = "follower"
    RECONNECTING = "reconnecting"


@dataclass(frozen=True, slots=True)
class SyncStatus:
    """Snapshot of a SyncBridge's connection and sync role state."""

    connection: SyncConnectionState
    role: SyncRoleState
    follower_count: int = 0
    peer_count: int = 0
    is_hub: bool = False
    detail: str = ""


@dataclass(frozen=True, slots=True)
class SyncEvent:
    """Normalized input or control event broadcast across synced instances."""

    kind: str
    payload: dict[str, Any]


@dataclass(frozen=True, slots=True)
class SyncPeer:
    """Metadata describing a peer instance connected to the sync hub."""

    instance_id: str
    name: str
    slot: int = 0
    role: str = "emulator"


class _ClientConn:
    """Per-client bounded write queue so slow followers never stall the hub."""

    __slots__ = ("peer", "writer", "queue", "writer_task")

    def __init__(self, writer: asyncio.StreamWriter) -> None:
        self.peer: SyncPeer | None = None
        self.writer = writer
        self.queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=_MAX_CLIENT_QUEUE)
        self.writer_task: asyncio.Task[None] = asyncio.create_task(self._write_loop())

    def enqueue(self, payload: bytes) -> None:
        if self.queue.full():
            try:
                self.queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            self.queue.put_nowait(payload)
        except asyncio.QueueFull:
            pass

    async def _write_loop(self) -> None:
        try:
            while True:
                chunk = await self.queue.get()
                if chunk is None:
                    break
                self.writer.write(chunk)
                await self.writer.drain()
        except Exception:
            pass

    async def close(self) -> None:
        try:
            self.queue.put_nowait(None)
        except asyncio.QueueFull:
            self.writer_task.cancel()
        await asyncio.gather(self.writer_task, return_exceptions=True)
        self.writer.close()
        try:
            await self.writer.wait_closed()
        except Exception:
            pass


class _SyncHub:
    """In-process Unix socket pub-sub hub hosted by whichever SyncBus starts first."""

    def __init__(self, socket_path: Path):
        self.socket_path = socket_path
        self._server: asyncio.AbstractServer | None = None
        self._clients: dict[asyncio.StreamWriter, _ClientConn] = {}

    async def start(self) -> None:
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.socket_path.parent, 0o700)
        except OSError:
            pass
        if self.socket_path.exists():
            self.socket_path.unlink(missing_ok=True)
        old_umask = os.umask(0o077)
        try:
            self._server = await asyncio.start_unix_server(
                self._handle_client, path=str(self.socket_path)
            )
            os.chmod(self.socket_path, 0o600)
        finally:
            os.umask(old_umask)

    async def stop(self) -> None:
        for conn in list(self._clients.values()):
            await conn.close()
        self._clients.clear()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        self.socket_path.unlink(missing_ok=True)

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        if not _peer_uid_matches(writer):
            logger.warning("Rejected SyncBus connection from mismatched UID")
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            return

        conn = _ClientConn(writer)
        self._clients[writer] = conn
        try:
            async for line in iter_bounded_lines(
                reader, max_bytes=_MAX_SYNC_FRAME_BYTES, truncate=False
            ):
                try:
                    msg = json.loads(line.decode("utf-8"))
                except Exception:
                    continue
                mtype = msg.get("type")
                if mtype == "register":
                    conn.peer = SyncPeer(
                        instance_id=str(msg["instance_id"]),
                        name=str(msg.get("name") or msg["instance_id"]),
                        slot=int(msg.get("slot", 0)),
                        role=str(msg.get("role") or "emulator"),
                    )
                    self._broadcast_peers()
                elif mtype == "event":
                    if conn.peer is None:
                        continue
                    registered_id = conn.peer.instance_id
                    claimed_source = msg.get("source")
                    if claimed_source is not None and str(claimed_source) != registered_id:
                        logger.warning(
                            "Rejected SyncBus event with spoofed source %r (expected %r)",
                            claimed_source,
                            registered_id,
                        )
                        continue
                    msg["source"] = registered_id
                    targets = set(msg.get("targets") or [])
                    include_self = bool(msg.get("include_self", False))
                    raw_line = (json.dumps(msg) + "\n").encode("utf-8")
                    for client_conn in list(self._clients.values()):
                        peer = client_conn.peer
                        if peer is None:
                            continue
                        if not include_self and peer.instance_id == registered_id:
                            continue
                        if not targets or peer.instance_id in targets:
                            client_conn.enqueue(raw_line)
                elif mtype == "window_cmd":
                    if conn.peer is None:
                        continue
                    action = str(msg.get("action") or "")
                    registered_clients = sorted(
                        (
                            c
                            for c in self._clients.values()
                            if c.peer is not None and c.peer.role != "manager"
                        ),
                        key=lambda c: (
                            c.peer.slot if c.peer else 0,
                            c.peer.instance_id if c.peer else "",
                        ),
                    )
                    if action == "arrange":
                        mode = str(msg.get("mode") or "grid")
                        sw = int(msg.get("screen_width") or 1920)
                        sh = int(msg.get("screen_height") or 1080)
                        cols_raw = msg.get("cols")
                        cols_val = int(cols_raw) if cols_raw is not None else None
                        spacing = int(msg.get("spacing") if msg.get("spacing") is not None else 24)
                        rects = compute_window_layout(
                            mode,
                            len(registered_clients),
                            sw,
                            sh,
                            margin=spacing,
                            cols=cols_val,
                        )
                        for idx, (client_conn, (x, y, w, h)) in enumerate(
                            zip(registered_clients, rects, strict=False)
                        ):
                            evt = {
                                "type": "event",
                                "source": conn.peer.instance_id,
                                "kind": "window_arrange",
                                "payload": {
                                    "mode": mode,
                                    "index": idx,
                                    "total": len(registered_clients),
                                    "x": x,
                                    "y": y,
                                    "width": w,
                                    "height": h,
                                },
                            }
                            client_conn.enqueue((json.dumps(evt) + "\n").encode("utf-8"))
                    elif action == "boss_key":
                        hidden = bool(msg.get("hidden", True))
                        evt = {
                            "type": "event",
                            "source": conn.peer.instance_id,
                            "kind": "window_boss_key",
                            "payload": {"hidden": hidden},
                        }
                        encoded = (json.dumps(evt) + "\n").encode("utf-8")
                        for client_conn in registered_clients:
                            client_conn.enqueue(encoded)
        except Exception:
            pass
        finally:
            self._clients.pop(writer, None)
            await conn.close()
            if self._clients:
                self._broadcast_peers()

    def _broadcast_peers(self) -> None:
        payload = {
            "type": "peers",
            "peers": [
                {
                    "instance_id": c.peer.instance_id,
                    "name": c.peer.name,
                    "slot": c.peer.slot,
                    "role": c.peer.role,
                }
                for c in self._clients.values()
                if c.peer is not None and c.peer.role != "manager"
            ],
        }
        encoded = (json.dumps(payload) + "\n").encode("utf-8")
        for conn in list(self._clients.values()):
            conn.enqueue(encoded)


class SyncBus:
    """Headless Unix-socket sync client with automatic file-locked Hub election & reconnect."""

    def __init__(
        self,
        instance_id: str,
        slot: int,
        socket_path: Path | None = None,
        *,
        instance_name: str | None = None,
        role: str = "emulator",
    ):
        self.instance_id = instance_id
        self.instance_name = instance_name or instance_id
        self.slot = int(slot)
        self.role = role
        self.socket_path = socket_path or default_sync_socket_path()
        self._lock_path = self.socket_path.with_suffix(".lock")

        self._targets: set[str] = set()
        self._targets_list: list[str] = []
        self._jitter_ms: int = 0
        self._peers: list[SyncPeer] = []
        self._event_callbacks: list[Callable[[SyncEvent], Any]] = []
        self._peer_callbacks: list[Callable[[list[SyncPeer]], Any]] = []
        self._error_callbacks: list[Callable[[str], Any]] = []
        self._state_callbacks: list[Callable[[SyncConnectionState], Any]] = []
        self._connection_state: SyncConnectionState = SyncConnectionState.DISCONNECTED

        self._hub: _SyncHub | None = None
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._rx_task: asyncio.Task[None] | None = None
        self._tx_queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=_MAX_CLIENT_QUEUE)
        self._tx_task: asyncio.Task[None] | None = None
        self._pending_tasks: set[asyncio.Task[None]] = set()
        self._closing: bool = False

    def on_event(self, callback: Callable[[SyncEvent], Any]) -> None:
        self._event_callbacks.append(callback)

    def on_peers_changed(self, callback: Callable[[list[SyncPeer]], Any]) -> None:
        self._peer_callbacks.append(callback)

    def on_error(self, callback: Callable[[str], Any]) -> None:
        self._error_callbacks.append(callback)

    def on_connection_state_changed(self, callback: Callable[[SyncConnectionState], Any]) -> None:
        self._state_callbacks.append(callback)

    @property
    def connection_state(self) -> SyncConnectionState:
        return self._connection_state

    @property
    def is_hub(self) -> bool:
        return self._hub is not None

    def _set_connection_state(self, state: SyncConnectionState) -> None:
        if state == self._connection_state:
            return
        self._connection_state = state
        for cb in list(self._state_callbacks):
            try:
                cb(state)
            except Exception:
                pass

    def _emit_error(self, message: str) -> None:
        for cb in list(self._error_callbacks):
            try:
                cb(message)
            except Exception:
                pass

    def _emit_peers(self) -> None:
        for cb in list(self._peer_callbacks):
            try:
                cb(list(self._peers))
            except Exception:
                pass

    def list_peers(self) -> list[str]:
        return [p.instance_id for p in self._peers]

    def peer_details(self) -> list[SyncPeer]:
        return list(self._peers)

    def set_targets(self, ids: set[str]) -> None:
        self._targets = set(ids)
        self._targets_list = sorted(self._targets)

    def set_jitter_ms(self, max_ms: int) -> None:
        self._jitter_ms = max(0, min(50, int(max_ms)))

    async def start(self) -> None:
        """Connect to an existing Sync Hub or elect this instance as the Hub."""
        if self._writer is not None:
            return
        self._closing = False
        self._set_connection_state(SyncConnectionState.CONNECTING)
        try:
            await self._connect_or_elect()
        except Exception:
            self._set_connection_state(SyncConnectionState.DISCONNECTED)
            raise
        self._set_connection_state(SyncConnectionState.CONNECTED)
        self._rx_task = asyncio.create_task(self._read_loop())
        self._tx_task = asyncio.create_task(self._tx_loop())

    async def _connect_or_elect(self) -> None:
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            await self._connect_client()
            return
        except OSError:
            pass

        async with _async_file_lock(self._lock_path):
            try:
                await self._connect_client()
                return
            except OSError:
                self._hub = _SyncHub(self.socket_path)
                await self._hub.start()
        await self._connect_client()

    async def _connect_client(self) -> None:
        self._reader, self._writer = await asyncio.open_unix_connection(str(self.socket_path))
        reg = {
            "type": "register",
            "instance_id": self.instance_id,
            "name": self.instance_name,
            "slot": self.slot,
            "role": self.role,
        }
        self._writer.write((json.dumps(reg) + "\n").encode("utf-8"))
        await self._writer.drain()

    async def stop(self) -> None:
        self._closing = True
        if self._tx_task is not None:
            try:
                self._tx_queue.put_nowait(None)
            except asyncio.QueueFull:
                self._tx_task.cancel()
            await asyncio.gather(self._tx_task, return_exceptions=True)
            self._tx_task = None
        while not self._tx_queue.empty():
            try:
                self._tx_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        if self._rx_task is not None:
            self._rx_task.cancel()
            await asyncio.gather(self._rx_task, return_exceptions=True)
            self._rx_task = None
        for task in list(self._pending_tasks):
            task.cancel()
        if self._pending_tasks:
            await asyncio.gather(*self._pending_tasks, return_exceptions=True)
            self._pending_tasks.clear()
        if self._writer is not None:
            self._writer.close()
            try:
                await self._writer.wait_closed()
            except Exception:
                pass
            self._writer = None
            self._reader = None
        if self._hub is not None:
            await self._hub.stop()
            self._hub = None
        if self._peers:
            self._peers = []
            self._emit_peers()
        self._set_connection_state(SyncConnectionState.DISCONNECTED)

    def _encode_event(self, event: SyncEvent) -> bytes:
        packet = {
            "type": "event",
            "source": self.instance_id,
            "targets": self._targets_list,
            "jitter_ms": self._jitter_ms,
            "kind": event.kind,
            "payload": event.payload,
        }
        return (json.dumps(packet) + "\n").encode("utf-8")

    def enqueue(self, event: SyncEvent) -> bool:
        """Synchronously enqueue a `SyncEvent` onto the bounded 256-item outbound queue (drop-oldest)."""
        if self._closing or self._writer is None:
            return False
        raw = self._encode_event(event)
        if self._tx_queue.full():
            try:
                self._tx_queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            self._tx_queue.put_nowait(raw)
            return True
        except asyncio.QueueFull:
            return False

    async def _tx_loop(self) -> None:
        while not self._closing:
            try:
                raw = await self._tx_queue.get()
            except asyncio.CancelledError:
                return
            if raw is None:
                return
            writer = self._writer
            if writer is None:
                continue
            try:
                writer.write(raw)
                await writer.drain()
            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.debug("SyncBus writer failed: %s", exc)

    def send_window_command(self, action: str, **kwargs: Any) -> bool:
        """Send a coordinated window command (arrange, boss_key) to the Sync Hub."""
        if self._closing or self._writer is None:
            return False
        packet: dict[str, Any] = {"type": "window_cmd", "action": action, **kwargs}
        raw = (json.dumps(packet) + "\n").encode("utf-8")
        if self._tx_queue.full():
            try:
                self._tx_queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            self._tx_queue.put_nowait(raw)
            return True
        except asyncio.QueueFull:
            return False

    async def broadcast(self, event: SyncEvent) -> None:
        """Broadcast a `SyncEvent` to configured targets (or all peers if targets is empty)."""
        if self._writer is None:
            raise RuntimeError("SyncBus is not started")
        self.enqueue(event)

    async def _read_loop(self) -> None:
        backoff = _RECONNECT_INITIAL_S
        while not self._closing:
            reader = self._reader
            if reader is not None:
                try:
                    async for line in iter_bounded_lines(
                        reader, max_bytes=_MAX_SYNC_FRAME_BYTES, truncate=False
                    ):
                        backoff = _RECONNECT_INITIAL_S
                        try:
                            msg = json.loads(line.decode("utf-8"))
                        except Exception:
                            continue
                        mtype = msg.get("type")
                        if mtype == "peers":
                            self._peers = [
                                SyncPeer(
                                    instance_id=str(p["instance_id"]),
                                    name=str(p.get("name") or p["instance_id"]),
                                    slot=int(p.get("slot", 0)),
                                )
                                for p in msg.get("peers") or []
                                if str(p.get("instance_id")) != self.instance_id
                            ]
                            self._emit_peers()
                        elif mtype == "event":
                            event = SyncEvent(
                                kind=str(msg.get("kind", "")),
                                payload=dict(msg.get("payload") or {}),
                            )
                            jitter_ms = max(0, min(50, int(msg.get("jitter_ms", 0))))
                            if (
                                jitter_ms > 0
                                and len(self._pending_tasks) < _MAX_PENDING_JITTER_TASKS
                            ):
                                delay = random.uniform(0.0, jitter_ms / 1000.0)
                                task = asyncio.create_task(self._deliver_delayed(event, delay))
                                self._pending_tasks.add(task)
                                task.add_done_callback(self._pending_tasks.discard)
                            else:
                                await self._deliver_event(event)
                except asyncio.CancelledError:
                    return
                except Exception as exc:
                    logger.debug("SyncBus read loop disconnected: %s", exc)

            if self._closing:
                return

            self._set_connection_state(SyncConnectionState.RECONNECTING)
            # Hub disconnected or reconnect failed: clear stale peers and retry with capped backoff.
            if self._writer is not None:
                self._writer.close()
                try:
                    await self._writer.wait_closed()
                except Exception:
                    pass
                self._writer = None
                self._reader = None
            if self._peers:
                self._peers = []
                self._emit_peers()

            await asyncio.sleep(backoff)
            if self._closing:
                return
            try:
                await self._connect_or_elect()
                backoff = _RECONNECT_INITIAL_S
                self._set_connection_state(SyncConnectionState.CONNECTED)
            except asyncio.CancelledError:
                return
            except Exception as exc:
                self._emit_error(f"Sync Group reconnect failed: {exc}")
                backoff = min(_RECONNECT_MAX_S, backoff * 2.0)

    async def _deliver_delayed(self, event: SyncEvent, delay: float) -> None:
        await asyncio.sleep(delay)
        await self._deliver_event(event)

    async def _deliver_event(self, event: SyncEvent) -> None:
        for cb in list(self._event_callbacks):
            try:
                res = cb(event)
                if inspect.isawaitable(res):
                    await res
            except Exception:
                logger.exception("SyncBus event callback failed")

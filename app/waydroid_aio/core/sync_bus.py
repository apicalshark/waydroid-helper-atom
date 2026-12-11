"""Headless Multi-Instance Sync Bus over a user-space Unix domain socket (zero GTK)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import inspect
import json
import os
from pathlib import Path
import random
from typing import Any

from .log import logger


def default_sync_socket_path() -> Path:
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
    return Path(runtime_dir) / "waydroid-aio-sync.sock"


def normalize_point(x: int, y: int, width: int, height: int) -> tuple[float, float]:
    nx = max(0.0, min(1.0, x / width)) if width > 0 else 0.0
    ny = max(0.0, min(1.0, y / height)) if height > 0 else 0.0
    return nx, ny


def denormalize_point(nx: float, ny: float, width: int, height: int) -> tuple[int, int]:
    x = max(0, min(width, round(max(0.0, min(1.0, nx)) * width)))
    y = max(0, min(height, round(max(0.0, min(1.0, ny)) * height)))
    return x, y


@dataclass(frozen=True)
class SyncEvent:
    """Normalized input or control event broadcast across synced instances."""

    kind: str
    payload: dict[str, Any]


@dataclass(frozen=True)
class SyncPeer:
    """Metadata describing a peer instance connected to the sync hub."""

    instance_id: str
    name: str
    slot: int = 0


class _SyncHub:
    """In-process Unix socket pub-sub hub hosted by whichever SyncBus starts first."""

    def __init__(self, socket_path: Path):
        self.socket_path = socket_path
        self._server: asyncio.AbstractServer | None = None
        self._clients: dict[asyncio.StreamWriter, SyncPeer] = {}

    async def start(self) -> None:
        if self.socket_path.exists():
            self.socket_path.unlink(missing_ok=True)
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        self._server = await asyncio.start_unix_server(
            self._handle_client, path=str(self.socket_path)
        )
        os.chmod(self.socket_path, 0o600)

    async def stop(self) -> None:
        for writer in list(self._clients):
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
        self._clients.clear()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        self.socket_path.unlink(missing_ok=True)

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            while line := await reader.readline():
                try:
                    msg = json.loads(line.decode("utf-8"))
                except Exception:
                    continue
                mtype = msg.get("type")
                if mtype == "register":
                    peer = SyncPeer(
                        instance_id=str(msg["instance_id"]),
                        name=str(msg.get("name") or msg["instance_id"]),
                        slot=int(msg.get("slot", 0)),
                    )
                    self._clients[writer] = peer
                    await self._broadcast_peers()
                elif mtype == "event":
                    targets = set(msg.get("targets") or [])
                    source = msg.get("source")
                    encoded = (json.dumps(msg) + "\n").encode("utf-8")
                    for client_writer, peer in list(self._clients.items()):
                        if peer.instance_id == source:
                            continue
                        if not targets or peer.instance_id in targets:
                            try:
                                client_writer.write(encoded)
                                await client_writer.drain()
                            except Exception:
                                pass
        except Exception:
            pass
        finally:
            self._clients.pop(writer, None)
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            if self._clients:
                await self._broadcast_peers()

    async def _broadcast_peers(self) -> None:
        payload = {
            "type": "peers",
            "peers": [
                {"instance_id": p.instance_id, "name": p.name, "slot": p.slot}
                for p in self._clients.values()
            ],
        }
        encoded = (json.dumps(payload) + "\n").encode("utf-8")
        for writer in list(self._clients):
            try:
                writer.write(encoded)
                await writer.drain()
            except Exception:
                pass


class SyncBus:
    """Headless Unix-socket sync client with automatic Hub election."""

    def __init__(
        self,
        instance_id: str,
        slot: int,
        socket_path: Path | None = None,
        *,
        instance_name: str | None = None,
    ):
        self.instance_id = instance_id
        self.instance_name = instance_name or instance_id
        self.slot = int(slot)
        self.socket_path = socket_path or default_sync_socket_path()

        self._targets: set[str] = set()
        self._jitter_ms: int = 0
        self._peers: list[SyncPeer] = []
        self._event_callbacks: list[Callable[[SyncEvent], Any]] = []
        self._peer_callbacks: list[Callable[[list[SyncPeer]], Any]] = []

        self._hub: _SyncHub | None = None
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._rx_task: asyncio.Task[None] | None = None
        self._pending_tasks: set[asyncio.Task[None]] = set()

    def on_event(self, callback: Callable[[SyncEvent], Any]) -> None:
        self._event_callbacks.append(callback)

    def on_peers_changed(self, callback: Callable[[list[SyncPeer]], Any]) -> None:
        self._peer_callbacks.append(callback)

    def list_peers(self) -> list[str]:
        return [p.instance_id for p in self._peers]

    def peer_details(self) -> list[SyncPeer]:
        return list(self._peers)

    def set_targets(self, ids: set[str]) -> None:
        self._targets = set(ids)

    def set_jitter_ms(self, max_ms: int) -> None:
        self._jitter_ms = max(0, min(50, int(max_ms)))

    async def start(self) -> None:
        """Connect to an existing Sync Hub or elect this instance as the Hub."""
        if self._writer is not None:
            return
        try:
            await self._connect_client()
        except OSError:
            self._hub = _SyncHub(self.socket_path)
            await self._hub.start()
            await self._connect_client()
        self._rx_task = asyncio.create_task(self._read_loop())

    async def _connect_client(self) -> None:
        self._reader, self._writer = await asyncio.open_unix_connection(str(self.socket_path))
        reg = {
            "type": "register",
            "instance_id": self.instance_id,
            "name": self.instance_name,
            "slot": self.slot,
        }
        self._writer.write((json.dumps(reg) + "\n").encode("utf-8"))
        await self._writer.drain()

    async def stop(self) -> None:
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

    async def broadcast(self, event: SyncEvent) -> None:
        """Broadcast a `SyncEvent` to configured targets (or all peers if targets is empty)."""
        if self._writer is None:
            raise RuntimeError("SyncBus is not started")
        packet = {
            "type": "event",
            "source": self.instance_id,
            "targets": sorted(self._targets),
            "jitter_ms": self._jitter_ms,
            "kind": event.kind,
            "payload": event.payload,
        }
        self._writer.write((json.dumps(packet) + "\n").encode("utf-8"))
        await self._writer.drain()

    async def _read_loop(self) -> None:
        assert self._reader is not None
        try:
            while line := await self._reader.readline():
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
                        for p in msg.get("peers", [])
                        if p.get("instance_id") != self.instance_id
                    ]
                    for cb in list(self._peer_callbacks):
                        try:
                            cb(list(self._peers))
                        except Exception as exc:
                            logger.debug("SyncBus peer callback error: %s", exc)
                elif mtype == "event":
                    jitter = max(0, min(50, int(msg.get("jitter_ms", 0))))
                    kind = str(msg.get("kind") or "")
                    payload = msg.get("payload")
                    if kind and isinstance(payload, dict):
                        ev = SyncEvent(kind=kind, payload=payload)
                        task = asyncio.create_task(self._deliver_event(ev, jitter))
                        self._pending_tasks.add(task)
                        task.add_done_callback(self._pending_tasks.discard)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("SyncBus read loop ended: %s", exc)

    async def _deliver_event(self, event: SyncEvent, jitter_ms: int) -> None:
        if jitter_ms > 0:
            await asyncio.sleep(random.uniform(0.0, jitter_ms / 1000.0))
        for cb in list(self._event_callbacks):
            try:
                res = cb(event)
                if inspect.isawaitable(res):
                    await res
            except Exception as exc:
                logger.debug("SyncBus event callback error: %s", exc)

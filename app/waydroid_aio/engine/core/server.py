import asyncio
import os
import secrets
import socket
import struct
from collections.abc import Callable
from pathlib import Path

from waydroid_aio.core.instance_store import resolve_aio_home
from waydroid_aio.core.log import logger
from waydroid_aio.engine.core.control_msg import ControlMsg
from waydroid_aio.engine.core.event_bus import Event, EventBus, EventType

_DEVICE_MSG_TYPE_CLIPBOARD = 0
_DEVICE_MSG_TYPE_ACK_CLIPBOARD = 1
_DEVICE_MSG_TYPE_UHID_OUTPUT = 2
_MAX_CLIPBOARD_BYTES = 4 * 1024 * 1024
_SO_PEERCRED = getattr(socket, "SO_PEERCRED", 17)
DEFAULT_MESSAGE_QUEUE_MAXSIZE = 1024


def default_control_socket_path() -> Path:
    """Return a private 0700 runtime directory path for an authenticated control Unix socket."""
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir:
        base = Path(runtime_dir) / "waydroid-aio"
    else:
        base = resolve_aio_home() / "run"
    base.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(base, 0o700)
    except OSError:
        pass
    return base / f"ctrl-{os.getpid()}-{secrets.token_hex(6)}.sock"


def _peer_uid_matches(writer: asyncio.StreamWriter) -> bool:
    """Verify the connected Unix peer belongs to the same effective UID via SO_PEERCRED."""
    sock = writer.get_extra_info("socket")
    if sock is None:
        return False
    if getattr(sock, "family", None) != socket.AF_UNIX:
        return True
    try:
        raw = sock.getsockopt(socket.SOL_SOCKET, _SO_PEERCRED, struct.calcsize("3I"))
        _pid, uid, _gid = struct.unpack("3I", raw)
        return uid == os.geteuid()
    except OSError:
        return False


class Server:
    _initialized: bool = False

    def __init__(
        self,
        host: str | None = None,
        port: int = 0,
        event_bus: EventBus | None = None,
        *,
        socket_path: str | Path | None = None,
        queue_maxsize: int = DEFAULT_MESSAGE_QUEUE_MAXSIZE,
        verify_peer_uid: bool = True,
    ):
        self.host: str | None = host
        self.port: int = port
        self.socket_path: Path | None = (
            Path(socket_path)
            if socket_path is not None
            else (default_control_socket_path() if host is None else None)
        )
        self._verify_peer_uid: bool = verify_peer_uid
        self.message_queue: asyncio.Queue[bytes | Callable[[], None] | None] = asyncio.Queue(
            maxsize=max(1, int(queue_maxsize))
        )
        if event_bus:
            self.event_bus = event_bus
        else:
            raise ValueError("event_bus is required")
        self.event_bus.subscribe(EventType.CONTROL_MSG, self.send_msg, subscriber=self)
        self.server: asyncio.Server | None = None
        self.writers: list[asyncio.StreamWriter] = []
        self.started_event = asyncio.Event()
        self.connected_event = asyncio.Event()
        self.disconnected_event = asyncio.Event()
        self.server_task: asyncio.Task[None] = asyncio.create_task(self.start_server())

        type(self)._initialized = True
        endpoint = str(self.socket_path) if self.socket_path is not None else f"{host}:{port}"
        logger.info("Server initialized on %s", endpoint)

    async def handler(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        if self.socket_path is not None and self._verify_peer_uid and not _peer_uid_matches(writer):
            logger.warning("Rejected control socket connection from mismatched UID")
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            return
        if self.writers:
            writer.close()
            return
        self.writers.append(writer)
        outgoing = None
        incoming = None
        try:
            info = await asyncio.wait_for(reader.readexactly(64), 10)
            logger.info("Connected to %s", info.rstrip(b"\0").decode(errors="replace"))
            self.disconnected_event.clear()
            self.connected_event.set()
            # Even when the user is idle the peer can disappear (e.g. Android
            # stops). Watching its read side prevents stale taps being queued
            # and replayed on a later connection.
            outgoing = asyncio.create_task(self._write_messages(writer))
            incoming = asyncio.create_task(self._read_device_messages(reader))
            done, _ = await asyncio.wait((incoming, outgoing), return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        except (ConnectionError, asyncio.IncompleteReadError, TimeoutError) as error:
            logger.info("Control socket closed: %s", error)
        finally:
            self.connected_event.clear()
            tasks = [task for task in (incoming, outgoing) if task is not None]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            while not self.message_queue.empty():
                self.message_queue.get_nowait()
            writer.close()
            self.writers.remove(writer)
            self.event_bus.emit(Event(EventType.CONTROL_DISCONNECTED, self, None))
            self.disconnected_event.set()

    async def _write_messages(self, writer):
        while (item := await self.message_queue.get()) is not None:
            if callable(item):
                try:
                    item()
                except Exception:
                    logger.exception("Post-flush control callback failed")
                continue

            # Coalesce contiguous waiting byte payloads into a single write + drain,
            # preserving flush callback ordering and shutdown sentinels.
            batch = bytearray(item)
            pending_callbacks: list[Callable[[], None]] = []
            stop_after_batch = False

            while True:
                try:
                    nxt = self.message_queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if nxt is None:
                    stop_after_batch = True
                    break
                if callable(nxt):
                    pending_callbacks.append(nxt)
                    break
                batch.extend(nxt)

            writer.write(bytes(batch))
            await writer.drain()

            for cb in pending_callbacks:
                try:
                    cb()
                except Exception:
                    logger.exception("Post-flush control callback failed")

            if stop_after_batch:
                break

    async def _read_device_messages(self, reader: asyncio.StreamReader) -> None:
        """Parse incoming scrcpy device messages (clipboard updates, acks, UHID output)."""
        while True:
            header = await reader.readexactly(1)
            msg_type = header[0]
            if msg_type == _DEVICE_MSG_TYPE_CLIPBOARD:
                (length,) = struct.unpack(">I", await reader.readexactly(4))
                if length > _MAX_CLIPBOARD_BYTES:
                    logger.warning("Dropping oversized device clipboard frame (%d bytes)", length)
                    return
                payload = await reader.readexactly(length) if length > 0 else b""
                text = payload.decode("utf-8", errors="replace")
                self.event_bus.emit(Event(EventType.DEVICE_CLIPBOARD, self, text))
            elif msg_type == _DEVICE_MSG_TYPE_ACK_CLIPBOARD:
                await reader.readexactly(8)
            elif msg_type == _DEVICE_MSG_TYPE_UHID_OUTPUT:
                _uhid_id, size = struct.unpack(">HH", await reader.readexactly(4))
                if size > 0:
                    await reader.readexactly(size)
            else:
                logger.warning(
                    "Unknown scrcpy device message type %d; closing control stream", msg_type
                )
                return

    async def start_server(self):
        try:
            if self.socket_path is not None:
                self.socket_path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    os.chmod(self.socket_path.parent, 0o700)
                except OSError:
                    pass
                self.socket_path.unlink(missing_ok=True)
                old_umask = os.umask(0o077)
                try:
                    self.server = await asyncio.start_unix_server(
                        self.handler, path=str(self.socket_path)
                    )
                    os.chmod(self.socket_path, 0o600)
                finally:
                    os.umask(old_umask)
                logger.info("Serving control IPC on unix:%s", self.socket_path)
            else:
                self.server = await asyncio.start_server(
                    self.handler, self.host or "127.0.0.1", self.port
                )
                self.port = self.server.sockets[0].getsockname()[1]
                addrs = ", ".join(str(sock.getsockname()) for sock in self.server.sockets)
                logger.info("Serving control IPC on %s", addrs)
            self.started_event.set()

            async with self.server:
                await self.server.serve_forever()
        except Exception as e:
            logger.error("Failed to start server: %s", e)
            self.started_event.set()  # Set event on failure to avoid deadlocks

    async def wait_started(self):
        await self.started_event.wait()

    async def close(self):
        await self.wait_started()
        if self.server:
            self.server.close()
            for writer in tuple(self.writers):
                try:
                    self.message_queue.put_nowait(None)
                except asyncio.QueueFull:
                    try:
                        self.message_queue.get_nowait()
                        self.message_queue.put_nowait(None)
                    except (asyncio.QueueEmpty, asyncio.QueueFull):
                        pass
                writer.close()
            await self.server.wait_closed()

        if not self.server_task.done():
            self.server_task.cancel()
            try:
                await self.server_task
            except asyncio.CancelledError:
                pass
        if self.socket_path is not None:
            self.socket_path.unlink(missing_ok=True)
        logger.info("Server closed.")

    def schedule_after_flush(self, callback: Callable[[], None]) -> bool:
        """Invoke callback once all previously queued control bytes have drained."""
        if not self.connected_event.is_set():
            return False
        try:
            self.message_queue.put_nowait(callback)
        except asyncio.QueueFull:
            try:
                self.message_queue.get_nowait()
                self.message_queue.put_nowait(callback)
            except (asyncio.QueueEmpty, asyncio.QueueFull):
                return False
        return True

    def send(self, msg: bytes):
        """优化版本：直接使用 put_nowait，避免额外的函数调用开销"""
        try:
            self.message_queue.put_nowait(msg)
        except asyncio.QueueFull:
            # 如果队列满了，丢弃最旧的消息以避免阻塞
            try:
                self.message_queue.get_nowait()
                self.message_queue.put_nowait(msg)
            except asyncio.QueueEmpty:
                pass

    def send_msg(self, event: Event[ControlMsg]):
        """优化版本：减少日志调用和条件检查"""
        msg: ControlMsg = event.data
        # 只在需要时才调用 debug 日志（检查日志级别）
        if logger.isEnabledFor(10):  # DEBUG level = 10
            logger.debug("Send: %s", msg)

        if not self.connected_event.is_set():
            return

        # 优化后的 pack() 方法总是返回 bytes，无需检查 None
        packed_msg: bytes = msg.pack()
        self.send(packed_msg)

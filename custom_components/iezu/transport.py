"""Shared UDP endpoint for the i-EZ protocol.

The controller answers back to the client's *source port*, which the Android
reference client pins to ``8795`` (``new DatagramSocket(8795)``).  That means a
Home Assistant instance can only ever own one local socket, no matter how many
i-EZ controllers are configured.  This module therefore keeps a single
``IezuTransport`` per Home Assistant instance in ``hass.data`` and demultiplexes
incoming frames by ``(source ip, frame sequence)``.
"""

from __future__ import annotations

import asyncio
import logging
import socket
from collections.abc import Callable
from contextlib import suppress
from typing import Any

from . import protocol
from .const import (
    DATA_TRANSPORT_LOCK,
    DATA_TRANSPORT,
    DEFAULT_ANSWER_DRAIN,
    DEFAULT_DISCOVERY_TIMEOUT,
    DEFAULT_TIMEOUT,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

LOCAL_PORT = protocol.LOCAL_PORT

# A listener receives (frame, source_ip) for every frame, including replies.
Listener = Callable[[protocol.Frame, str], None]
# Builds the payload once the transport has handed out a frame sequence.
PayloadBuilder = Callable[[int], bytes]


class IezuTransportError(ConnectionError):
    """No answer from the controller within the timeout."""


def _frame_hex(frame: protocol.Frame) -> str:
    return f"AFN={frame.afn:#04x} seq={frame.seq} data={frame.data.hex()}"


class _Pending:
    """Collects the answer of one request.

    A status query is answered with *one frame per indoor unit*, all sharing the
    request's sequence number, so a single future would drop everything after
    the first unit.  Frames (or the exception built from a negative answer) are
    queued instead.
    """

    def __init__(self) -> None:
        self.queue: asyncio.Queue[protocol.Frame | Exception] = asyncio.Queue()

    def push(self, item: protocol.Frame | Exception) -> None:
        self.queue.put_nowait(item)


class _Endpoint(asyncio.DatagramProtocol):
    def __init__(self, owner: "IezuTransport") -> None:
        self._owner = owner

    def connection_made(self, transport: asyncio.DatagramTransport) -> None:  # type: ignore[override]
        self._owner.transport = transport

    def datagram_received(self, data: bytes, addr) -> None:
        self._owner.data_received(data, addr[0])

    def error_received(self, exc: Exception) -> None:
        _LOGGER.debug("i-EZ UDP error: %s", exc)


class IezuTransport:
    """One UDP socket on port 8795 shared by every configured controller."""

    def __init__(self) -> None:
        self.transport: asyncio.DatagramTransport | None = None
        self._pending: dict[tuple[str, int], _Pending] = {}
        self._listeners: set[Listener] = set()
        self._seq = 0
        self._refcount = 0
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------ #
    # lifecycle
    # ------------------------------------------------------------------ #
    @classmethod
    async def async_get(cls, hass) -> "IezuTransport":
        """Return the shared transport, creating it on first use."""
        holder: dict[str, Any] = hass.data.setdefault(DOMAIN, {})
        lock: asyncio.Lock = holder.setdefault(DATA_TRANSPORT_LOCK, asyncio.Lock())
        async with lock:
            instance: IezuTransport | None = holder.get(DATA_TRANSPORT)
            if instance is None or instance.transport is None:
                instance = cls()
                await instance._async_start(hass)
                holder[DATA_TRANSPORT] = instance
            instance._refcount += 1
            return instance

    async def async_release(self, hass) -> None:
        """Drop one user; closes the socket when the last entry unloads."""
        self._refcount = max(0, self._refcount - 1)
        if self._refcount:
            return
        holder = hass.data.get(DOMAIN, {})
        if holder.get(DATA_TRANSPORT) is self:
            holder.pop(DATA_TRANSPORT, None)
        await self.async_close()

    @classmethod
    async def async_create(cls) -> "IezuTransport":
        """Create a standalone transport (used by the CLI and the tests)."""
        instance = cls()
        await instance._async_start()
        return instance

    async def _async_start(self, hass=None) -> None:  # noqa: ANN001 - hass unused, kept for symmetry
        loop = asyncio.get_running_loop()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        # Reuse is required so a restart of HA does not fail on TIME_WAIT, and
        # lets the CLI script run next to the integration while debugging.
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            with suppress(OSError):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        sock.bind(("0.0.0.0", LOCAL_PORT))
        transport, _ = await loop.create_datagram_endpoint(
            lambda: _Endpoint(self), sock=sock
        )
        self.transport = transport
        _LOGGER.debug("i-EZ UDP endpoint bound on port %s", LOCAL_PORT)

    async def async_close(self) -> None:
        """Stop the endpoint and release UDP port 8795."""
        self._pending.clear()
        self._listeners.clear()
        if self.transport is not None:
            self.transport.close()
            self.transport = None

    # ------------------------------------------------------------------ #
    # sending
    # ------------------------------------------------------------------ #
    def _next_seq(self) -> int:
        seq = self._seq
        self._seq = (self._seq + 1) % protocol.MAX_SEQUENCE
        return seq

    def send_nowait(self, ip: str, payload: bytes) -> None:
        if self.transport is None:
            raise IezuTransportError("i-EZ UDP endpoint is not running")
        _LOGGER.debug("i-EZ >> %s %s", ip, payload.hex())
        self.transport.sendto(payload, (ip, protocol.HOST_PORT))

    async def request_many(
        self,
        ip: str,
        builder: PayloadBuilder,
        *,
        expect: int = 1,
        timeout: float = DEFAULT_TIMEOUT,
        drain: float = DEFAULT_ANSWER_DRAIN,
    ) -> list[protocol.Frame]:
        """Send a frame and gather the answer(s) carrying that sequence.

        ``builder`` receives the frame sequence so the caller does not have to
        care about sequence bookkeeping.  Controllers split a status answer over
        several frames, so ``expect`` is how many are wanted and ``drain`` how
        long to sit out a gap before the stream is considered complete; the first
        frame still has the full ``timeout`` to arrive.

        A negative answer (AFN ``0x01``) is raised as
        :class:`protocol.IezuNackError` as long as nothing was collected yet.
        """
        if self.transport is None:
            raise IezuTransportError("i-EZ UDP endpoint is not running")
        if expect < 1:
            raise ValueError("expect must be at least one frame")

        seq = self._next_seq()
        key = (ip, seq)
        pending = _Pending()
        self._pending[key] = pending
        self.send_nowait(ip, builder(seq))

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        frames: list[protocol.Frame] = []
        try:
            while len(frames) < expect:
                remaining = deadline - loop.time()
                # Once the first frame landed, an idle gap means the controller
                # is done - it never tells us how many units it will report.
                if frames:
                    remaining = min(remaining, drain)
                if remaining <= 0:
                    if frames:
                        break
                    raise IezuTransportError(f"no answer from {ip} within {timeout}s")
                try:
                    item = await asyncio.wait_for(pending.queue.get(), remaining)
                except asyncio.TimeoutError:
                    break
                if isinstance(item, Exception):
                    if frames:
                        _LOGGER.debug("i-EZ %s refused the rest of an answer: %s", ip, item)
                        break
                    raise item
                frames.append(item)
            return frames
        finally:
            self._pending.pop(key, None)

    async def request(
        self,
        ip: str,
        builder: PayloadBuilder,
        *,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> protocol.Frame:
        """Send a frame and wait for the single answer frame it produces."""
        frames = await self.request_many(ip, builder, expect=1, timeout=timeout, drain=0.0)
        return frames[0]

    async def send_fire_and_forget(self, ip: str, builder: PayloadBuilder) -> None:
        """Send without waiting - used for keep-alives on busy links."""
        seq = self._next_seq()
        self.send_nowait(ip, builder(seq))

    # ------------------------------------------------------------------ #
    # receiving
    # ------------------------------------------------------------------ #
    def add_listener(self, listener: Listener) -> Callable[[], None]:
        self._listeners.add(listener)

        def remove() -> None:
            self._listeners.discard(listener)

        return remove

    def data_received(self, data: bytes, ip: str) -> None:
        try:
            frame = protocol.parse_frame(data)
        except protocol.IezuProtocolError as err:
            _LOGGER.warning("i-EZ << %s discarded frame: %s (%s)", ip, err, data.hex())
            return

        _LOGGER.debug("i-EZ << %s %s", ip, _frame_hex(frame))

        if frame.is_initiator:
            # Every PRM=1 frame - reply or unsolicited push - must be acked.
            with suppress(Exception):
                self.send_nowait(ip, protocol.build_ack(frame.seq))

        if frame.afn == protocol.AFN.NACK:
            pending = self._pending.get((ip, frame.seq))
            if pending is not None:
                with suppress(protocol.IezuProtocolError):
                    pending.push(protocol.decode_nack(frame))
                return

        pending = self._pending.get((ip, frame.seq))
        if pending is not None:
            pending.push(frame)

        for listener in list(self._listeners):
            try:
                listener(frame, ip)
            except Exception:  # noqa: BLE001 - one bad listener must not kill the socket
                _LOGGER.exception("i-EZ listener raised while handling frame from %s", ip)

    # ------------------------------------------------------------------ #
    # discovery
    # ------------------------------------------------------------------ #
    async def discover(self, timeout: float = DEFAULT_DISCOVERY_TIMEOUT) -> list[protocol.DiscoveredHost]:
        """Broadcast AFN ``0x0F`` and collect the controllers that answer.

        The Android client sends the probe three times because the controller
        occasionally drops the first one.
        """
        found: dict[str, protocol.DiscoveredHost] = {}
        loop = asyncio.get_running_loop()
        done = loop.create_future()

        def listener(frame: protocol.Frame, ip: str) -> None:
            if frame.afn != protocol.AFN.BROADCAST:
                return
            try:
                host = protocol.decode_discovery(ip, frame)
            except protocol.IezuProtocolError as err:
                _LOGGER.warning("i-EZ broadcast answer from %s unusable: %s", ip, err)
                return
            found[host.mac_hex] = host
            if not done.done():
                done.set_result(True)

        remove = self.add_listener(listener)
        builder: PayloadBuilder = lambda seq: protocol.build_frame(  # noqa: E731
            protocol.AFN.BROADCAST, b"", seq
        )
        try:
            for _ in range(3):
                await self.send_fire_and_forget(protocol.BROADCAST_ADDRESS, builder)
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.shield(done), timeout)
        finally:
            remove()
        return list(found.values())


async def async_discover(hass, timeout: float = DEFAULT_DISCOVERY_TIMEOUT) -> list[protocol.DiscoveredHost]:
    """Standalone discovery helper used by the config flow."""
    transport = await IezuTransport.async_get(hass)
    try:
        return await transport.discover(timeout)
    finally:
        await transport.async_release(hass)

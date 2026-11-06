"""Session handling for a single i-EZ controller.

Mirrors what ``SocketManager`` + ``UdpSocket`` do on Android when the phone sits
in the same LAN as the controller:

1. open a UDP socket on port 8795 (done once, by :class:`IezuTransport`);
2. log in with the controller's own MAC (AFN ``0x02``);
3. synchronise the controller clock (AFN ``0x07``);
4. keep the session alive with a heartbeat every 15 s, declaring the controller
   offline after 20 s of silence and re-logging in.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable, Iterable
from datetime import datetime

from . import protocol
from .const import (
    DEFAULT_ANSWER_DRAIN,
    DEFAULT_HEARTBEAT_INTERVAL,
    DEFAULT_HEARTBEAT_TIMEOUT,
    DEFAULT_TIMEOUT,
)
from .transport import IezuTransport, IezuTransportError

_LOGGER = logging.getLogger(__name__)

StatusCallback = Callable[[list[protocol.AirStatus]], None]
AvailabilityCallback = Callable[[bool], None]


class IezuHost:
    """A logged-in LAN session towards one i-EZ controller."""

    def __init__(
        self,
        transport: IezuTransport,
        ip: str,
        mac: bytes,
        *,
        heartbeat_interval: float = DEFAULT_HEARTBEAT_INTERVAL,
        heartbeat_timeout: float = DEFAULT_HEARTBEAT_TIMEOUT,
    ) -> None:
        self._transport = transport
        self.ip = ip
        self.mac = bytes(mac)
        self._heartbeat_interval = heartbeat_interval
        self._heartbeat_timeout = heartbeat_timeout

        self._last_contact = 0.0
        self._available = False
        self._session_ready = False
        self._heartbeat_task: asyncio.Task | None = None
        self._remove_listener: Callable[[], None] | None = None
        self._on_status: StatusCallback | None = None
        self._on_availability: AvailabilityCallback | None = None
        self._login_lock = asyncio.Lock()

    # ------------------------------------------------------------------ #
    # properties
    # ------------------------------------------------------------------ #
    @property
    def mac_hex(self) -> str:
        return self.mac.hex().upper()

    @property
    def available(self) -> bool:
        return self._available

    # ------------------------------------------------------------------ #
    # lifecycle
    # ------------------------------------------------------------------ #
    async def async_start(
        self,
        on_status: StatusCallback | None = None,
        on_availability: AvailabilityCallback | None = None,
    ) -> None:
        """Log in and start the keep-alive loop."""
        self._on_status = on_status
        self._on_availability = on_availability
        self._remove_listener = self._transport.add_listener(self._handle_frame)
        await self._async_login()
        self._heartbeat_task = asyncio.create_task(self._keepalive_loop(), name=f"iezu-heartbeat-{self.ip}")

    async def async_stop(self) -> None:
        if self._heartbeat_task is not None:
            self._heartbeat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._heartbeat_task
            self._heartbeat_task = None
        if self._remove_listener is not None:
            self._remove_listener()
            self._remove_listener = None
        self._session_ready = False
        self._set_available(False)

    # ------------------------------------------------------------------ #
    # unsolicited frames
    # ------------------------------------------------------------------ #
    def _handle_frame(self, frame: protocol.Frame, ip: str) -> None:
        if ip != self.ip:
            return
        self._last_contact = asyncio.get_running_loop().time()
        if not self._available:
            self._set_available(True)

        # The controller pushes status (AFN 0x06) and timer-run (AFN 0x0B)
        # frames on its own initiative; only status is interesting for us.
        if frame.afn == protocol.AFN.STATUS_RESPONSE and self._on_status is not None:
            try:
                statuses = protocol.decode_status_response(frame)
            except protocol.IezuProtocolError as err:
                _LOGGER.warning("i-EZ %s pushed an unparsable status: %s", self.ip, err)
                return
            if statuses:
                self._on_status(statuses)

    def _set_available(self, available: bool) -> None:
        if available == self._available:
            return
        self._available = available
        _LOGGER.debug("i-EZ controller %s available=%s", self.ip, available)
        if self._on_availability is not None:
            self._on_availability(available)

    # ------------------------------------------------------------------ #
    # session
    # ------------------------------------------------------------------ #
    async def _async_login(self) -> None:
        async with self._login_lock:
            try:
                await self._transport.request(
                    self.ip,
                    lambda seq: protocol.build_frame(protocol.AFN.LOGIN, self.mac, seq),
                )
            except (IezuTransportError, protocol.IezuProtocolError) as err:
                self._session_ready = False
                self._set_available(False)
                _LOGGER.warning("i-EZ login on %s (mac %s) failed: %s", self.ip, self.mac_hex, err)
                return

            self._session_ready = True
            self._last_contact = asyncio.get_running_loop().time()
            self._set_available(True)

            # Best effort: keep the controller clock in sync like the app does.
            with contextlib.suppress(Exception):
                await self._transport.request(
                    self.ip,
                    lambda seq: protocol.build_sync_time(datetime.now(), seq),
                    timeout=DEFAULT_TIMEOUT,
                )

    async def _keepalive_loop(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            await asyncio.sleep(self._heartbeat_interval)
            try:
                await self._transport.request(
                    self.ip,
                    lambda seq: protocol.build_frame(protocol.AFN.HEARTBEAT, b"", seq),
                    timeout=self._heartbeat_timeout,
                )
            except protocol.IezuNackError as err:
                # The controller did answer, so the session is alive.
                _LOGGER.debug("i-EZ %s nacked the heartbeat (%s)", self.ip, err)
                self._last_contact = loop.time()
                self._set_available(True)
            except (IezuTransportError, protocol.IezuProtocolError) as err:
                silent = loop.time() - self._last_contact
                _LOGGER.info("i-EZ %s heartbeat failed after %.0fs of silence: %s", self.ip, silent, err)
                if self._available and silent > self._heartbeat_timeout:
                    self._set_available(False)
                    await self._async_login()

    # ------------------------------------------------------------------ #
    # commands
    # ------------------------------------------------------------------ #
    async def _request(
        self,
        builder,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        expect: int = 1,
        drain: float = DEFAULT_ANSWER_DRAIN,
    ) -> list[protocol.Frame]:
        if not self._session_ready:
            await self._async_login()
        try:
            frames = await self._transport.request_many(
                self.ip, builder, expect=expect, timeout=timeout, drain=drain
            )
        except (IezuTransportError, protocol.IezuProtocolError):
            self._set_available(False)
            raise
        self._last_contact = asyncio.get_running_loop().time()
        self._set_available(True)
        return frames

    async def async_query_status(self, addresses: Iterable[int]) -> list[protocol.AirStatus]:
        """AFN ``0x05`` - read the current state of the given indoor units.

        The controller answers with one AFN ``0x06`` frame per unit, so the
        request gathers them until every address came back or the answer goes
        quiet; whatever arrives late is still merged through the push listener.
        """
        addresses = list(addresses)
        if not addresses:
            return []
        frames = await self._request(
            lambda seq: protocol.build_frame(protocol.AFN.QUERY_STATUS, bytes([len(addresses)] + addresses), seq),
            expect=len(addresses),
        )
        return [status for frame in frames for status in protocol.decode_status_response(frame)]

    async def async_control(
        self,
        addresses: Iterable[int],
        *,
        on: bool,
        mode: protocol.Mode,
        fan: protocol.Fan,
        temperature: int,
        swing: int | None = None,
    ) -> None:
        """AFN ``0x04`` - drive one or several indoor units."""
        addresses = list(addresses)
        # The controller answers with the plain ack (AFN 0x00). Note that the
        # reference client deliberately does *not* re-query right afterwards,
        # because the physical unit needs up to a minute to reflect the command.
        await self._request(
            lambda seq: protocol.build_control(
                addresses, on=on, mode=mode, fan=fan, temperature=temperature, swing=swing, seq=seq
            )
        )

    async def async_query_addresses(self) -> list[int]:
        """AFN ``0x0E`` - enumerate the indoor units wired to this controller."""
        frame = (await self._request(lambda seq: protocol.build_frame(protocol.AFN.QUERY_ADDRESS, b"", seq)))[0]
        return protocol.decode_address_table(frame)

    async def async_sync_time(self) -> None:
        await self._request(lambda seq: protocol.build_sync_time(datetime.now(), seq))

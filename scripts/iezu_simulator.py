#!/usr/bin/env python3
"""A software stand-in for a real i-EZ controller.

Useful for three things:

* verifying this integration end to end without the hardware on the bench;
* reproducing the awkward behaviours the vendor buglist describes (slow status
  feedback, one status frame per unit, negative acknowledgements);
* developing the config flow against a "controller" running on the laptop.

Run it, then point the CLI (or Home Assistant) at it:

    python3 scripts/iezu_simulator.py --mac 001122334455 --units 1,2,3 --push 20
    python3 scripts/iezu_cli.py discover
    python3 scripts/iezu_cli.py status --ip 127.0.0.1 --mac 001122334455 --units 1,2,3

Every answer mimics the controller side of the Android reference client: the
response carries the request's frame sequence and the PRM bit, so the client
has to acknowledge it.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import random
import socket
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import dev_bootstrap  # noqa: E402,F401 - loads the protocol layer without Home Assistant
from custom_components.iezu import protocol  # noqa: E402

_LOGGER = logging.getLogger("iezu.simulator")

DEFAULT_STATE = {"on": 1, "mode": 0, "fan": 2, "target": 24, "return": 26, "warning": 0}

# Function codes the controller only honours once the client has logged in.
_SESSION_AFN = frozenset(
    {protocol.AFN.SYNC_TIME, protocol.AFN.QUERY_ADDRESS, protocol.AFN.QUERY_STATUS, protocol.AFN.CONTROL}
)

# Pause between the per-unit status frames of one answer. A real controller
# spaces them out by anything from nothing at all to a couple of seconds.
SLOW_STATUS_DELAY = 0.5


class Simulator(asyncio.DatagramProtocol):
    """Stateful fake controller owning ``units`` indoor addresses."""

    def __init__(self, mac: bytes, units: list[int], *, slow_status: bool = False, push_interval: float = 0.0):
        self.mac = mac
        self.units = units
        self.slow_status = slow_status
        self.push_interval = push_interval
        self.transport: asyncio.DatagramTransport | None = None
        self.state: dict[int, dict[str, int]] = {address: dict(DEFAULT_STATE) for address in units}
        self._clients: list[tuple[str, int]] = []
        self._logged_in: set[str] = set()
        self.ack_count = 0
        self._seq = 0
        self._push_task: asyncio.Task | None = None

    # ------------------------------------------------------------------ #
    # transport plumbing
    # ------------------------------------------------------------------ #
    def connection_made(self, transport) -> None:  # type: ignore[override]
        self.transport = transport
        if self.push_interval:
            self._push_task = asyncio.create_task(self._push_loop())

    def connection_lost(self, exc) -> None:
        if self._push_task is not None:
            self._push_task.cancel()

    def _remember_client(self, addr) -> None:
        if addr not in self._clients:
            self._clients.append(addr)

    def _answer(self, addr, afn: int, data: bytes = b"", seq: int = 0) -> None:
        payload = protocol.build_frame(afn, data, seq)
        _LOGGER.debug("answer %s %s", addr, payload.hex())
        self.transport.sendto(payload, addr)

    # ------------------------------------------------------------------ #
    # request handling
    # ------------------------------------------------------------------ #
    def datagram_received(self, data: bytes, addr) -> None:  # type: ignore[override]
        try:
            frame = protocol.parse_frame(data)
        except protocol.IezuProtocolError as err:
            _LOGGER.warning("dropped %s from %s: %s", data.hex(), addr, err)
            return

        self._remember_client(addr)

        if frame.afn == protocol.AFN.ACK:
            self.ack_count += 1
            _LOGGER.debug("ack from %s (seq %s)", addr[0], frame.seq)
            return

        _LOGGER.info("%s #%02d %s", addr[0], int(frame.afn), frame.data.hex() or "-")

        if frame.afn == protocol.AFN.BROADCAST:
            # Two filler bytes and then the auth code: its first 6 bytes are the
            # MAC, which is what the Android client derives from it.
            self._answer(addr, protocol.AFN.BROADCAST, b"\x00\x00" + self.mac + b"\x00\x00", frame.seq)

        elif frame.afn == protocol.AFN.LOGIN:
            if bytes(frame.data[:6]) == self.mac:
                self._logged_in.add(addr[0])
                self._answer(addr, protocol.AFN.ACK, b"", frame.seq)
            else:
                _LOGGER.warning("login with unknown mac %s, nacking", bytes(frame.data[:6]).hex())
                self._answer(addr, protocol.AFN.NACK, b"2001", frame.seq)

        elif frame.afn in _SESSION_AFN and addr[0] not in self._logged_in:
            # The real controller refuses to run commands for a client that
            # never logged in, so neither do we.
            _LOGGER.warning("%s asked for AFN %#04x without a session, nacking", addr[0], int(frame.afn))
            self._answer(addr, protocol.AFN.NACK, b"2001", frame.seq)

        elif frame.afn == protocol.AFN.HEARTBEAT:
            self._answer(addr, protocol.AFN.HEARTBEAT, b"", frame.seq)

        elif frame.afn == protocol.AFN.SYNC_TIME:
            _LOGGER.info("controller clock set (BCD %s)", frame.data.hex())
            self._answer(addr, protocol.AFN.ACK, b"", frame.seq)

        elif frame.afn == protocol.AFN.QUERY_ADDRESS:
            self._answer(addr, protocol.AFN.QUERY_ADDRESS, bytes(self.units), frame.seq)

        elif frame.afn == protocol.AFN.QUERY_STATUS:
            requested = list(frame.data[1:]) or self.units
            asyncio.create_task(self._answer_status(addr, requested, frame.seq))

        elif frame.afn == protocol.AFN.CONTROL:
            self._apply_control(frame.data)
            self._answer(addr, protocol.AFN.ACK, b"", frame.seq)

        else:
            _LOGGER.warning("unhandled AFN %#04x, answering negatively", int(frame.afn))
            self._answer(addr, protocol.AFN.NACK, b"2001", frame.seq)

    # ------------------------------------------------------------------ #
    # state
    # ------------------------------------------------------------------ #
    async def _answer_status(self, addr, addresses: list[int], seq: int) -> None:
        """One status frame per unit, like the real controller.

        ``--slow-status`` inserts a delay to reproduce the buglist note that a
        command can take over a minute before the state reflects it.
        """
        for address in addresses:
            if self.slow_status:
                await asyncio.sleep(SLOW_STATUS_DELAY)
            self._answer(addr, protocol.AFN.STATUS_RESPONSE, self._record(address), seq)

    def _record(self, address: int) -> bytes:
        state = self.state.get(address)
        if state is None:
            # Unknown address: report it as faulty, like a unit off the bus.
            return bytes([address, 0x00, 1, 0x00, 24, 0, 1])
        byte1 = (0x10 if state["on"] else 0x00) | (state["mode"] & 0x03)
        return bytes(
            [
                address,
                byte1,
                state["fan"],
                0x00,  # swing byte, ignored by the reference client
                state["target"],
                state["return"],
                state["warning"],
            ]
        )

    def _apply_control(self, data: bytes) -> None:
        if not data:
            _LOGGER.warning("empty control payload")
            return
        count = data[0]
        addresses = list(data[1 : 1 + count])
        control = data[1 + count :]
        if len(control) < 4:
            _LOGGER.warning("malformed control payload: %s", data.hex())
            return

        byte0, fan, swing, target = control[0], control[1], control[2], control[3]
        _LOGGER.info(
            "control %s -> on=%s mode=%s fan=%s swing=%s target=%s",
            addresses,
            bool(byte0 & 0x10),
            byte0 & 0x03,
            fan,
            "unchanged" if swing == 0xFF else swing,
            target,
        )
        for address in addresses:
            state = self.state.setdefault(address, dict(DEFAULT_STATE))
            state["on"] = 1 if byte0 & 0x10 else 0
            state["mode"] = byte0 & 0x03
            state["fan"] = fan
            state["target"] = target
            if address not in self.units:
                self.units.append(address)

    async def _push_loop(self) -> None:
        """Push a status frame now and then, like a running timer/scene would."""
        while True:
            await asyncio.sleep(self.push_interval)
            if not self._clients:
                continue
            address = random.choice(self.units)
            state = self.state[address]
            state["return"] = max(15, min(35, state["return"] + random.choice((-1, 0, 1))))
            self._seq = (self._seq + 1) % protocol.MAX_SEQUENCE
            payload = protocol.build_frame(protocol.AFN.STATUS_RESPONSE, self._record(address), self._seq)
            _LOGGER.info("unsolicited status push for unit %s -> %s", address, self._clients)
            for client in self._clients:
                self.transport.sendto(payload, client)


async def run(mac: bytes, units: list[int], args: argparse.Namespace) -> None:
    loop = asyncio.get_running_loop()
    simulator = Simulator(mac, units, slow_status=args.slow_status, push_interval=args.push)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("0.0.0.0", args.port))
    transport, _ = await loop.create_datagram_endpoint(lambda: simulator, sock=sock)
    print(
        f"i-EZ simulator listening on 0.0.0.0:{args.port}  "
        f"mac={mac.hex().upper()}  units={units}  "
        f"(slow_status={args.slow_status}, push={args.push}s)"
    )
    try:
        if args.run_for:
            await asyncio.sleep(args.run_for)
        else:
            await asyncio.Event().wait()
    finally:
        transport.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Fake Hitachi/Hisense i-EZ controller for testing")
    parser.add_argument("--mac", default="001122334455", help="controller MAC, 12 hex digits")
    parser.add_argument("--port", type=int, default=protocol.HOST_PORT, help="UDP listen port (default 9002)")
    parser.add_argument("--units", default="1,2,3", help="comma separated indoor unit addresses")
    parser.add_argument("--slow-status", action="store_true", help="delay status answers (realistic lag)")
    parser.add_argument("--push", type=float, default=0.0, help="push a random status frame every N seconds")
    parser.add_argument("--run-for", type=float, default=0.0, help="exit after N seconds (0 = run forever)")
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )

    mac = bytes.fromhex(args.mac.replace(":", "").replace("-", ""))
    if len(mac) != 6:
        raise SystemExit("--mac must be 12 hex digits")
    units = [int(part) for part in args.units.split(",") if part.strip()]
    if not units:
        raise SystemExit("--units must list at least one address")

    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(run(mac, units, args))


if __name__ == "__main__":
    main()

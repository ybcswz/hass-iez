"""End to end tests: the real transport/host stack against the simulator.

Nothing here needs Home Assistant - only the three HA-free layers
(``protocol`` / ``transport`` / ``host``) and ``scripts/iezu_simulator.py``, so
``python3 -m unittest discover -s tests -t .`` is enough on a plain Python.

The ports are patched rather than hardcoded: the controller listens on an
ephemeral loopback port and the client binds another one, which lets the tests
run next to a Home Assistant instance that may hold port 8795.
"""

from __future__ import annotations

import asyncio
import socket
import sys
import unittest
from pathlib import Path

from custom_components.iezu import protocol
from custom_components.iezu import transport as transport_mod
from custom_components.iezu.host import IezuHost

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import iezu_simulator  # noqa: E402

MAC = bytes.fromhex("001122334455")
ADDRESS = "127.0.0.1"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind((ADDRESS, 0))
        return probe.getsockname()[1]


class IezuStackTestCase(unittest.IsolatedAsyncioTestCase):
    """One logged in session towards a freshly started fake controller."""

    async def asyncSetUp(self) -> None:
        loop = asyncio.get_running_loop()

        # --- fake controller on an ephemeral port ------------------------- #
        self.sim = iezu_simulator.Simulator(MAC, [1, 2])
        sim_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sim_sock.bind((ADDRESS, 0))
        self.addCleanup(sim_sock.close)

        original_host_port = protocol.HOST_PORT
        protocol.HOST_PORT = sim_sock.getsockname()[1]
        self.addCleanup(setattr, protocol, "HOST_PORT", original_host_port)

        self.sim_transport, _ = await loop.create_datagram_endpoint(lambda: self.sim, sock=sim_sock)
        self.addCleanup(self.sim_transport.close)

        # --- client socket, also ephemeral -------------------------------- #
        original_local_port = transport_mod.LOCAL_PORT
        transport_mod.LOCAL_PORT = _free_port()
        self.addCleanup(setattr, transport_mod, "LOCAL_PORT", original_local_port)

        self.udp = await transport_mod.IezuTransport.async_create()
        self.addAsyncCleanup(self.udp.async_close)

    async def start_host(self, mac: bytes = MAC) -> IezuHost:
        host = IezuHost(self.udp, ADDRESS, mac)
        await host.async_start()
        self.addAsyncCleanup(host.async_stop)
        return host


class DiscoveryTests(IezuStackTestCase):
    async def test_broadcast_returns_ip_mac_and_chat_id(self) -> None:
        original = protocol.BROADCAST_ADDRESS
        protocol.BROADCAST_ADDRESS = ADDRESS  # the loopback stands in for 255.255.255.255
        self.addCleanup(setattr, protocol, "BROADCAST_ADDRESS", original)

        hosts = await self.udp.discover(timeout=2.0)
        self.assertEqual(len(hosts), 1)
        host = hosts[0]
        self.assertEqual(host.ip, ADDRESS)
        self.assertEqual(host.mac, MAC)
        self.assertEqual(host.mac_hex, "001122334455")
        # The answer is a PRM=1 frame, so the transport must have acked it.
        await asyncio.sleep(0.05)
        self.assertGreaterEqual(self.sim.ack_count, 1)


class SessionTests(IezuStackTestCase):
    async def test_login_grants_access_to_the_bus(self) -> None:
        host = await self.start_host()
        self.assertTrue(host.available)
        self.assertEqual(await host.async_query_addresses(), [1, 2])

        statuses = await host.async_query_status([1, 2])
        self.assertEqual([s.address for s in statuses], [1, 2])
        self.assertTrue(all(s.on for s in statuses))
        self.assertEqual(statuses[0].target_temperature, 24)
        self.assertEqual(statuses[0].return_temperature, 26)

    async def test_a_client_that_never_logged_in_is_refused(self) -> None:
        host = await self.start_host(mac=bytes.fromhex("ffee00112233"))
        self.assertFalse(host.available)
        with self.assertRaises(protocol.IezuNackError) as ctx:
            await host.async_query_status([1])
        self.assertEqual(ctx.exception.error_no, 2001)

    async def test_time_sync_is_accepted(self) -> None:
        host = await self.start_host()
        await host.async_sync_time()  # raises on timeout or NACK


class ControlTests(IezuStackTestCase):
    async def test_command_is_stored_and_read_back(self) -> None:
        host = await self.start_host()
        await host.async_control(
            [2], on=True, mode=protocol.Mode.HEAT, fan=protocol.Fan.LOW, temperature=20
        )
        statuses = await host.async_query_status([2])
        self.assertEqual(len(statuses), 1)
        status = statuses[0]
        self.assertTrue(status.on)
        self.assertEqual(status.mode, protocol.Mode.HEAT)
        self.assertEqual(status.fan, protocol.Fan.LOW)
        self.assertEqual(status.target_temperature, 20)
        # The untouched unit kept its state, so a command really is per address.
        other = (await host.async_query_status([1]))[0]
        self.assertEqual(other.target_temperature, 24)

    async def test_power_off_keeps_the_mode(self) -> None:
        host = await self.start_host()
        await host.async_control([1], on=False, mode=protocol.Mode.DRY, fan=protocol.Fan.MEDIUM, temperature=25)
        status = (await host.async_query_status([1]))[0]
        self.assertFalse(status.on)
        self.assertEqual(status.mode, protocol.Mode.DRY)

    async def test_out_of_range_setpoint_never_reaches_the_controller(self) -> None:
        host = await self.start_host()
        with self.assertRaises(protocol.IezuProtocolError):
            await host.async_control([1], on=True, mode=protocol.Mode.COOL, fan=protocol.Fan.LOW, temperature=17)

    async def test_several_units_in_one_command(self) -> None:
        host = await self.start_host()
        await host.async_control(
            [1, 2], on=True, mode=protocol.Mode.FAN, fan=protocol.Fan.HIGH, temperature=28
        )
        statuses = await host.async_query_status([1, 2])
        self.assertEqual({s.mode for s in statuses}, {protocol.Mode.FAN})
        self.assertEqual({s.target_temperature for s in statuses}, {28})


class PushTests(IezuStackTestCase):
    async def test_unsolicited_status_reaches_the_listener_and_is_acked(self) -> None:
        host = await self.start_host()

        pushed = asyncio.Event()
        received: list[protocol.AirStatus] = []

        def on_status(statuses: list[protocol.AirStatus]) -> None:
            received.extend(statuses)
            pushed.set()

        host._on_status = on_status  # noqa: SLF001 - the CLI/HA wiring is covered elsewhere

        record = bytes([1, 0x11, 1, 0x00, 27, 23, 0])
        frame = protocol.build_frame(protocol.AFN.STATUS_RESPONSE, record, seq=7)
        self.sim.transport.sendto(frame, self.sim._clients[0])  # noqa: SLF001

        await asyncio.wait_for(pushed.wait(), 2.0)
        self.assertEqual([s.address for s in received], [1])
        self.assertEqual(received[0].mode, protocol.Mode.FAN)
        self.assertTrue(host.available)

        await asyncio.sleep(0.05)
        self.assertGreaterEqual(self.sim.ack_count, 1)

    async def test_answer_split_over_several_frames_is_collected(self) -> None:
        """The controller answers a status query with one frame per indoor unit.

        With a two second gap between them the gather logic has to keep waiting
        instead of handing back only the first unit - which is what a real,
        slightly laggy bus looks like.
        """
        host = await self.start_host()
        self.sim.slow_status = True

        statuses = await host.async_query_status([1, 2])
        self.assertEqual([s.address for s in statuses], [1, 2])


if __name__ == "__main__":
    unittest.main()

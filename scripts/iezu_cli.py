#!/usr/bin/env python3
"""Stand-alone command line client for the i-EZ protocol.

No Home Assistant required - it drives the same ``protocol`` / ``transport`` /
``host`` modules the integration uses, so it is the fastest way to find out
whether a controller answers, what it answers, and whether a command is
accepted.

    python3 scripts/iezu_cli.py discover
    python3 scripts/iezu_cli.py addresses --ip 192.168.1.40 --mac 001122334455
    python3 scripts/iezu_cli.py status   --ip 192.168.1.40 --mac 001122334455 --units 1,2
    python3 scripts/iezu_cli.py control  --ip 192.168.1.40 --mac 001122334455 --units 1 --mode cool --temp 24 --fan high
    python3 scripts/iezu_cli.py control  --ip 192.168.1.40 --mac 001122334455 --units 1 --off
    python3 scripts/iezu_cli.py watch    --ip 192.168.1.40 --mac 001122334455 --units 1,2 --interval 5
    python3 scripts/iezu_cli.py sync     --ip 192.168.1.40 --mac 001122334455

Binds UDP port 8795 (the source port the controller answers back to), so a
running Home Assistant instance with this integration enabled holds it - stop
one of the two, or run the CLI on another machine in the same LAN.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import sys
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import dev_bootstrap  # noqa: E402,F401 - loads the protocol layer without Home Assistant
from custom_components.iezu import protocol, transport as transport_mod  # noqa: E402
from custom_components.iezu.host import IezuHost  # noqa: E402

MODES = {mode.name.lower(): mode for mode in protocol.Mode}
FANS = {fan.name.lower(): fan for fan in protocol.Fan}


def _units(raw: str) -> list[int]:
    return [int(part) for part in raw.split(",") if part.strip()]


def _mac(raw: str) -> bytes:
    mac = bytes.fromhex(raw.replace(":", "").replace("-", "").replace(" ", ""))
    if len(mac) != 6:
        raise SystemExit("--mac must be 12 hex digits")
    return mac


def _print_status(statuses: list[protocol.AirStatus], *, source: str = "") -> None:
    prefix = f"{source} " if source else ""
    for status in statuses:
        print(
            f"{prefix}unit {status.address:>3}  "
            f"{'ON ' if status.on else 'OFF'} "
            f"{status.mode.name:<5} fan={status.fan.name:<6} "
            f"set={status.target_temperature:>2} C  "
            f"room={status.return_temperature:>2} C  "
            f"warning={status.warning:#04x}"
        )


async def with_host(args: argparse.Namespace, use: Callable[[IezuHost], Awaitable[None]]) -> None:
    """Open a logged-in session against ``--ip``/``--mac`` and run ``use``."""
    udp = await transport_mod.IezuTransport.async_create()
    host = IezuHost(udp, args.ip, _mac(args.mac))
    try:
        await host.async_start()
        if not host.available:
            raise SystemExit(
                f"login failed: controller {args.ip} did not accept MAC {args.mac} "
                "(is it reachable, and is the session free?)"
            )
        await use(host)
    finally:
        await host.async_stop()
        await udp.async_close()


# --------------------------------------------------------------------------- #
# commands
# --------------------------------------------------------------------------- #
async def cmd_discover(args: argparse.Namespace) -> None:
    udp = await transport_mod.IezuTransport.async_create()
    try:
        hosts = await udp.discover(args.timeout)
    finally:
        await udp.async_close()
    if not hosts:
        print(f"no controller answered the broadcast within {args.timeout}s")
        print("check: same subnet/VLAN, UDP port 9002 not filtered, local port 8795 free")
        return
    for host in hosts:
        print(f"ip={host.ip:<15} mac={host.mac_hex}  device-no={host.device_no}  chat-id={host.chat_id}")
        print(f"    auth code: {host.auth_code.hex()}")


async def cmd_addresses(args: argparse.Namespace) -> None:
    async def use(host: IezuHost) -> None:
        addresses = await host.async_query_addresses()
        print("indoor unit addresses:", addresses or "(none reported)")

    await with_host(args, use)


async def cmd_status(args: argparse.Namespace) -> None:
    async def use(host: IezuHost) -> None:
        _print_status(await host.async_query_status(_units(args.units)))

    await with_host(args, use)


async def cmd_control(args: argparse.Namespace) -> None:
    on = not args.off
    mode = MODES[args.mode]
    fan = FANS[args.fan]
    temperature = args.temp

    async def use(host: IezuHost) -> None:
        await host.async_control(
            _units(args.units), on=on, mode=mode, fan=fan, temperature=temperature, swing=args.swing
        )
        print("command accepted by the controller")
        if args.no_verify:
            return
        # Reality check: the unit needs time, so poll a few times.
        for attempt in range(args.verify_attempts):
            await asyncio.sleep(args.verify_wait)
            statuses = await host.async_query_status(_units(args.units))
            _print_status(statuses, source=f"[+{args.verify_wait * (attempt + 1):.0f}s]")
            if statuses and all(
                s.on == on and (not on or (s.mode == mode and s.target_temperature == temperature))
                for s in statuses
            ):
                print("unit state matches the command")
                break

    await with_host(args, use)


async def cmd_watch(args: argparse.Namespace) -> None:
    """Poll status forever - handy to see what a scene or timer does on the bus."""

    async def use(host: IezuHost) -> None:
        units = _units(args.units)
        while True:
            try:
                _print_status(await host.async_query_status(units), source=datetime.now().strftime("%H:%M:%S"))
            except protocol.IezuProtocolError as err:
                print("decode error:", err)
            except ConnectionError as err:
                print("not reachable:", err)
            await asyncio.sleep(args.interval)

    await with_host(args, use)


async def cmd_sync(args: argparse.Namespace) -> None:
    async def use(host: IezuHost) -> None:
        await host.async_sync_time()
        print(f"sent local clock {datetime.now():%Y-%m-%d %H:%M:%S} to the controller")

    await with_host(args, use)


# --------------------------------------------------------------------------- #
# argument parsing
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("-v", "--verbose", action="store_true", help="log every frame in both directions")
    sub = parser.add_subparsers(dest="command", required=True)

    discover = sub.add_parser("discover", help="broadcast AFN 0x0F and list controllers")
    discover.add_argument("--timeout", type=float, default=10.0)
    discover.set_defaults(func=cmd_discover)

    def add_host(target: argparse.ArgumentParser, units: bool = True) -> None:
        target.add_argument("--ip", required=True, help="controller address")
        target.add_argument("--mac", required=True, help="controller MAC, 12 hex digits")
        if units:
            target.add_argument("--units", default="1", help="comma separated indoor addresses")

    addresses = sub.add_parser("addresses", help="read the indoor unit table (AFN 0x0E)")
    add_host(addresses, units=False)
    addresses.set_defaults(func=cmd_addresses)

    status = sub.add_parser("status", help="read current state (AFN 0x05)")
    add_host(status)
    status.set_defaults(func=cmd_status)

    control = sub.add_parser("control", help="send a command (AFN 0x04)")
    add_host(control)
    control.add_argument("--mode", default="cool", choices=sorted(MODES), help="cool, heat, dry, fan")
    control.add_argument("--fan", default="medium", choices=sorted(FANS), help="low, medium, high")
    control.add_argument("--temp", type=int, default=24, help="setpoint, 17-30 heat / 19-30 others")
    control.add_argument("--off", action="store_true", help="power the unit off instead of on")
    control.add_argument("--swing", type=int, default=None, help="raw swing byte (EXPERIMENTAL, default 0xff)")
    control.add_argument("--no-verify", action="store_true", help="do not read the state back")
    control.add_argument("--verify-attempts", type=int, default=4)
    control.add_argument("--verify-wait", type=float, default=20.0)
    control.set_defaults(func=cmd_control)

    watch = sub.add_parser("watch", help="poll status until Ctrl-C")
    add_host(watch)
    watch.add_argument("--interval", type=float, default=10.0)
    watch.set_defaults(func=cmd_watch)

    sync = sub.add_parser("sync", help="synchronise the controller clock (AFN 0x07)")
    add_host(sync, units=False)
    sync.set_defaults(func=cmd_sync)
    return parser


def main() -> None:
    args = build_parser().parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    if args.verbose:
        logging.getLogger("custom_components.iezu").setLevel(logging.DEBUG)
    try:
        asyncio.run(args.func(args))
    except KeyboardInterrupt:
        pass
    except protocol.IezuNackError as err:
        with contextlib.suppress(Exception):
            print(f"controller refused the command: error number {err.error_no} ({err.data!r})")
        sys.exit(3)
    except protocol.IezuProtocolError as err:
        print(f"protocol error: {err}")
        sys.exit(4)
    except ConnectionError as err:
        print(f"communication error: {err}")
        sys.exit(5)


if __name__ == "__main__":
    main()

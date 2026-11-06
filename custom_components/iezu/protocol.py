"""Hitachi / Hisense i-EZ controller wire protocol (LAN UDP variant).

This module is a faithful port of the Android reference client
(``ac.airconditionsuit.app.network.socket.socketpackage.Udp.UdpPackage`` and
friends).  It has **no Home Assistant dependency** so it can be used standalone
from ``scripts/iezu_cli.py`` and unit tests.

Frame layout (request/response, all sizes in bytes)::

    +0    0x68          start
    +1    control       bit7 = PRM (1 = "initiator" frame), bit0..6 = frame seq
    +2    length        number of data bytes following the AFN byte
    +3    AFN           application function code
    +4..  data          ``length`` bytes
    -2    checksum      sum of all bytes before it, mod 256
    -1    0x16          end

Total frame size is therefore ``length + 6``.

Notes taken from the reference implementation:

* Client request frames are sent with PRM set (``0x80 | seq``) and a frame
  sequence that cycles 0..127.
* *Any* received frame with PRM set must be acknowledged with
  ``68 <seq> 00 00 <cksum> 16`` (the ACK clears the PRM bit).
* The ``0xff`` byte in control byte 2 means "leave swing/louvre untouched";
  the Android client never drives swing, so neither do we by default.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum

START_BYTE = 0x68  # Java writes decimal 104
END_BYTE = 0x16  # Java writes decimal 22
HEADER_SIZE = 4  # start + control + length + afn
TRAILER_SIZE = 2  # checksum + end
OVERHEAD = HEADER_SIZE + TRAILER_SIZE  # 6

HOST_PORT = 9002  # i-EZ controller UDP listen port
LOCAL_PORT = 8795  # client source port; controller answers back to it
BROADCAST_ADDRESS = "255.255.255.255"

MAX_SEQUENCE = 128
STATUS_RECORD_SIZE = 7


class AFN(IntEnum):
    """Application function codes (the byte at offset 3)."""

    ACK = 0x00
    NACK = 0x01
    LOGIN = 0x02
    HEARTBEAT = 0x03
    CONTROL = 0x04
    QUERY_STATUS = 0x05
    STATUS_RESPONSE = 0x06
    SYNC_TIME = 0x07
    TIMER = 0x08
    DELETE_TIMER = 0x09
    QUERY_TIMER = 0x0A
    TIMER_RUN = 0x0B
    QUERY_ADDRESS = 0x0E
    BROADCAST = 0x0F


class Mode(IntEnum):
    """Protocol mode values (bits 0..1 of control byte 0)."""

    COOL = 0
    FAN = 1
    DRY = 2
    HEAT = 3


class Fan(IntEnum):
    """Protocol fan speeds (control byte 1)."""

    LOW = 1
    MEDIUM = 2
    HIGH = 3


class IezuProtocolError(ValueError):
    """Raised for a malformed frame or an out-of-range parameter."""


class IezuNackError(IezuProtocolError):
    """Raised when the controller answers with AFN ``0x01`` (negative ack)."""

    def __init__(self, error_no: int, data: bytes = b"") -> None:
        super().__init__(f"controller rejected the command, error number {error_no}")
        self.error_no = error_no
        self.data = data


# --------------------------------------------------------------------------- #
# checksum / frame helpers
# --------------------------------------------------------------------------- #
def checksum(body: bytes) -> int:
    """Sum of bytes mod 256, exactly like ``UdpPackage.getCheckSum``."""
    return sum(body) % 256


@dataclass(frozen=True)
class Frame:
    """A decoded protocol frame."""

    afn: int
    data: bytes
    seq: int
    prm: int

    @property
    def is_initiator(self) -> bool:
        """True when the peer expects an acknowledgement from us."""
        return self.prm == 1

    def is_answer_to(self, seq: int) -> bool:
        return self.seq == seq


def build_frame(afn: int, data: bytes = b"", seq: int = 0, *, initiator: bool = True) -> bytes:
    """Serialise one frame.

    ``initiator=True`` sets the PRM bit, matching every request the Android
    client sends.  Acknowledgements must be built with ``initiator=False``.
    """
    data = bytes(data)
    control = (seq % MAX_SEQUENCE) | (0x80 if initiator else 0)
    # Java stores "content length - 1" which equals the data size excluding AFN.
    header = bytes([START_BYTE, control, len(data), int(afn) & 0xFF])
    body = header + data
    return body + bytes([checksum(body), END_BYTE])


def parse_frame(raw: bytes) -> Frame:
    """Validate and decode one datagram payload.

    Raises :class:`IezuProtocolError` when start/end markers, the length field
    or the checksum do not line up.
    """
    if len(raw) < OVERHEAD:
        raise IezuProtocolError(f"frame too short: {len(raw)} bytes")
    if raw[0] != START_BYTE or raw[-1] != END_BYTE:
        raise IezuProtocolError(f"bad start/end markers: {raw.hex()}")

    control = raw[1]
    length = raw[2]
    if length + OVERHEAD != len(raw):
        raise IezuProtocolError(
            f"length field {length} does not match frame size {len(raw)}: {raw.hex()}"
        )
    if checksum(raw[:-TRAILER_SIZE]) != raw[-TRAILER_SIZE]:
        raise IezuProtocolError(f"checksum error: {raw.hex()}")

    return Frame(afn=raw[3], data=raw[HEADER_SIZE:-TRAILER_SIZE], seq=control & 0x7F, prm=control >> 7)


def build_ack(seq: int) -> bytes:
    """``68 <seq> 00 00 <cksum> 16`` - the reply to any PRM=1 frame."""
    return build_frame(AFN.ACK, b"", seq, initiator=False)


# --------------------------------------------------------------------------- #
# discovery / session
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class DiscoveredHost:
    """One i-EZ controller answered our broadcast."""

    ip: str
    auth_code: bytes
    mac: bytes  # first 6 auth-code bytes, used verbatim for the login frame
    chat_id: int  # cloud device id, also the first 8 auth-code bytes
    device_no: str  # human readable number printed on the controller label

    @property
    def mac_hex(self) -> str:
        return self.mac.hex().upper()


def decode_discovery(ip: str, frame: Frame) -> DiscoveredHost:
    """Turn a broadcast answer (AFN ``0x0F``) into a :class:`DiscoveredHost`.

    The Android client reads the auth code from offset 6 to ``len - 2``, i.e.
    the data section minus its first two bytes.
    """
    if frame.afn != AFN.BROADCAST:
        raise IezuProtocolError(f"not a broadcast answer: AFN={frame.afn:#04x}")
    if len(frame.data) < 8:
        raise IezuProtocolError(f"broadcast answer too short: {frame.data.hex()}")
    auth_code = frame.data[2:]
    mac = auth_code[:6]
    chat_id = int.from_bytes(auth_code[:8].ljust(8, b"\0"), "big")
    return DiscoveredHost(
        ip=ip,
        auth_code=auth_code,
        mac=mac,
        chat_id=chat_id,
        device_no=f"10001-{chat_id}",
    )


def build_login(mac: bytes) -> bytes:
    """AFN ``0x02`` - hand the controller its own MAC to open a session."""
    if len(mac) != 6:
        raise IezuProtocolError(f"mac must be 6 raw bytes, got {len(mac)}")
    return build_frame(AFN.LOGIN, bytes(mac))


def build_heartbeat() -> bytes:
    return build_frame(AFN.HEARTBEAT)


def _bcd(value: int) -> int:
    return ((value // 10) << 4) | (value % 10)


def build_sync_time(moment, seq: int = 0) -> bytes:
    """AFN ``0x07`` - 7 BCD fields: year/100, month, day, hour, min, sec, weekday.

    Weekday is ISO style (Monday=1 .. Sunday=7), matching the Android
    conversion ``(DAY_OF_WEEK + 5) % 7 + 1``.
    """
    data = bytes(
        [
            _bcd(moment.year % 100),
            _bcd(moment.month),
            _bcd(moment.day),
            _bcd(moment.hour),
            _bcd(moment.minute),
            _bcd(moment.second),
            _bcd(moment.isoweekday()),
        ]
    )
    return build_frame(AFN.SYNC_TIME, data, seq)


# --------------------------------------------------------------------------- #
# status query / control
# --------------------------------------------------------------------------- #
def build_query_status(addresses: list[int]) -> bytes:
    """AFN ``0x05`` - ask for the state of the given indoor units."""
    _check_addresses(addresses)
    return build_frame(AFN.QUERY_STATUS, bytes([len(addresses)] + list(addresses)))


def build_query_addresses() -> bytes:
    """AFN ``0x0E`` - ask for the indoor unit address table."""
    return build_frame(AFN.QUERY_ADDRESS)


@dataclass(frozen=True)
class AirStatus:
    """Decoded AFN ``0x06`` record - one indoor unit."""

    address: int
    on: bool
    mode: Mode
    fan: Fan
    target_temperature: int
    return_temperature: int
    warning: int
    swing_raw: int | None = None

    @property
    def alarm(self) -> bool:
        return self.warning != 0


def _validate_mode(mode: int) -> Mode:
    try:
        return Mode(mode)
    except ValueError as err:  # includes 4..15 which the controller never sends
        raise IezuProtocolError(f"unknown mode value {mode}") from err


def _validate_fan(fan: int) -> Fan:
    try:
        return Fan(fan)
    except ValueError as err:
        raise IezuProtocolError(f"unknown fan value {fan}") from err


def decode_status_record(data: bytes) -> AirStatus:
    """Decode a single 7 byte status record."""
    if len(data) < STATUS_RECORD_SIZE:
        raise IezuProtocolError(f"status record too short: {data.hex()}")
    mode = _validate_mode(data[1] & 0x0F)
    fan = _validate_fan(data[2])
    return AirStatus(
        address=data[0],
        on=bool(data[1] & 0x10),
        mode=mode,
        fan=fan,
        # data[3] is the swing/louvre byte, ignored by the reference client.
        target_temperature=data[4],
        return_temperature=data[5],
        warning=data[6],
        swing_raw=data[3],
    )


def decode_status_response(frame: Frame) -> list[AirStatus]:
    """Decode an AFN ``0x06`` answer.

    The reference client always decodes exactly one indoor unit per frame, but a
    longer payload is split into 7 byte records so a controller that batches its
    answer still works.
    """
    data = frame.data
    if not data:
        return []
    if len(data) % STATUS_RECORD_SIZE == 0:
        return [
            decode_status_record(data[i : i + STATUS_RECORD_SIZE])
            for i in range(0, len(data), STATUS_RECORD_SIZE)
        ]
    return [decode_status_record(data)]


def temperature_bounds(mode: Mode) -> tuple[int, int]:
    """Allowed setpoints: 17..30 in heat mode, 19..30 otherwise."""
    return (17, 30) if mode == Mode.HEAT else (19, 30)


def build_control(
    addresses: list[int],
    *,
    on: bool,
    mode: Mode | int,
    fan: Fan | int,
    temperature: int,
    swing: int | None = None,
    seq: int = 0,
) -> bytes:
    """AFN ``0x04`` - the actual air conditioner command.

    Data section is ``[count][addr...]`` followed by the four control bytes:

    * byte 0: bit 4 = on/off, bits 0..1 = mode
    * byte 1: fan speed (1 low / 2 medium / 3 high)
    * byte 2: swing & louvre position, ``0xff`` = leave untouched
    * byte 3: setpoint
    """
    _check_addresses(addresses)
    mode = _validate_mode(int(mode))
    fan = _validate_fan(int(fan))
    low, high = temperature_bounds(mode)
    if not low <= temperature <= high:
        raise IezuProtocolError(
            f"temperature {temperature} out of range {low}..{high} for mode {mode.name}"
        )

    byte0 = (0x10 if on else 0x00) | int(mode)
    byte2 = 0xFF if swing is None else swing & 0xFF
    payload = bytes([len(addresses)] + list(addresses) + [byte0, int(fan), byte2, int(temperature)])
    return build_frame(AFN.CONTROL, payload, seq)


def _check_addresses(addresses: list[int]) -> None:
    if not addresses:
        raise IezuProtocolError("at least one indoor unit address is required")
    if len(addresses) > 255:
        raise IezuProtocolError(f"too many addresses in one command: {len(addresses)}")
    for address in addresses:
        if not 0 <= address <= 255:
            raise IezuProtocolError(f"address out of range: {address}")


def decode_nack(frame: Frame) -> IezuNackError:
    """The error number is 4 ASCII digits right after the AFN byte."""
    digits = frame.data[:4]
    text = digits.decode("ascii", errors="replace")
    try:
        error_no = int(text)
    except ValueError as err:
        raise IezuProtocolError(f"unparsable negative answer: {frame.data.hex()}") from err
    return IezuNackError(error_no, frame.data)


def decode_address_table(frame: Frame) -> list[int]:
    """AFN ``0x0E`` answer - the list of indoor unit addresses."""
    return [b for b in frame.data if b != 0]

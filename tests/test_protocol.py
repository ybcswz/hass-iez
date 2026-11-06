"""Unit tests for the pure protocol layer.

They double as executable documentation of the frames produced by the Android
reference client, so the byte vectors below are taken from
``UdpPackage``/``AirConditionStatusResponse`` rather than invented.

    python3 -m unittest discover -s tests -t .
"""

from __future__ import annotations

import unittest
from datetime import datetime

from custom_components.iezu import protocol


class FrameTests(unittest.TestCase):
    """Start/control/length/AFN/checksum/end layout."""

    def test_login_frame_matches_java(self):
        mac = bytes.fromhex("001122334455")
        frame = protocol.build_frame(protocol.AFN.LOGIN, mac, 5)
        self.assertEqual(
            frame.hex(),
            # 68 | 85 (PRM=1, seq=5) | 06 (data len) | 02 (AFN login) | mac | f4 | 16
            "68850602001122334455f416",
        )
        self.assertEqual(len(frame), 6 + 6)

    def test_ack_frame_clears_the_prm_bit(self):
        self.assertEqual(protocol.build_ack(5).hex(), "68050000 6d16".replace(" ", ""))

    def test_round_trip(self):
        raw = protocol.build_frame(protocol.AFN.CONTROL, bytes([1, 2, 3]), 77)
        frame = protocol.parse_frame(raw)
        self.assertEqual(frame.afn, protocol.AFN.CONTROL)
        self.assertEqual(frame.data, bytes([1, 2, 3]))
        self.assertEqual(frame.seq, 77)
        self.assertTrue(frame.is_initiator)

    def test_sequence_is_masked_to_seven_bits(self):
        frame = protocol.parse_frame(protocol.build_frame(protocol.AFN.HEARTBEAT, b"", 200))
        self.assertEqual(frame.seq, 200 % protocol.MAX_SEQUENCE)
        self.assertTrue(frame.is_initiator)

    def test_checksum_is_a_plain_modulo_sum(self):
        self.assertEqual(protocol.checksum(b"\x01\x02\x03"), 6)
        self.assertEqual(protocol.checksum(b"\xff\xff"), 254)


class FrameValidationTests(unittest.TestCase):
    """Everything the controller could hand us that must not be trusted."""

    def test_rejects_bad_markers(self):
        with self.assertRaises(protocol.IezuProtocolError):
            protocol.parse_frame(b"\x69\x00\x00\x00\x00\x16")

    def test_rejects_truncated_frame(self):
        with self.assertRaises(protocol.IezuProtocolError):
            protocol.parse_frame(b"\x68\x80\x00")

    def test_rejects_length_field_mismatch(self):
        good = bytearray(protocol.build_frame(protocol.AFN.ACK, b"", 0))
        good.extend(b"\x00\x00")  # payload grew, length field did not
        good[-1] = 0x16
        good[-2] = protocol.checksum(bytes(good[:-2]))
        with self.assertRaises(protocol.IezuProtocolError):
            protocol.parse_frame(bytes(good))

    def test_rejects_bad_checksum(self):
        raw = bytearray(protocol.build_frame(protocol.AFN.HEARTBEAT, b"", 1))
        raw[-2] = (raw[-2] + 1) % 256
        with self.assertRaises(protocol.IezuProtocolError):
            protocol.parse_frame(bytes(raw))


class DiscoveryTests(unittest.TestCase):
    """AFN ``0x0F`` answer -> IP + MAC + cloud chat id."""

    def test_mac_and_chat_id_are_read_from_the_auth_code(self):
        answer = protocol.build_frame(
            protocol.AFN.BROADCAST, b"\x00\x00" + bytes.fromhex("aabbccddeeff") + b"\x00\x00", 3
        )
        host = protocol.decode_discovery("192.168.1.40", protocol.parse_frame(answer))
        self.assertEqual(host.ip, "192.168.1.40")
        self.assertEqual(host.mac, bytes.fromhex("aabbccddeeff"))
        self.assertEqual(host.mac_hex, "AABBCCDDEEFF")
        self.assertEqual(host.chat_id, int.from_bytes(bytes.fromhex("aabbccddeeff0000"), "big"))
        self.assertTrue(host.device_no.startswith("10001-"))

    def test_short_answer_is_refused(self):
        frame = protocol.parse_frame(protocol.build_frame(protocol.AFN.BROADCAST, b"\x00\x00\x01", 0))
        with self.assertRaises(protocol.IezuProtocolError):
            protocol.decode_discovery("10.0.0.1", frame)

    def test_other_afn_is_refused(self):
        frame = protocol.parse_frame(protocol.build_frame(protocol.AFN.HEARTBEAT, b"\x00" * 10, 0))
        with self.assertRaises(protocol.IezuProtocolError):
            protocol.decode_discovery("10.0.0.1", frame)


class StatusTests(unittest.TestCase):
    """AFN ``0x06`` records."""

    RECORD = bytes([1, 0x13, 3, 0x00, 30, 27, 0])

    def test_decode_single_record(self):
        status = protocol.decode_status_record(self.RECORD)
        self.assertEqual(status.address, 1)
        self.assertTrue(status.on)
        self.assertEqual(status.mode, protocol.Mode.HEAT)
        self.assertEqual(status.fan, protocol.Fan.HIGH)
        self.assertEqual(status.target_temperature, 30)
        self.assertEqual(status.return_temperature, 27)
        self.assertFalse(status.alarm)

    def test_power_bit_is_independent_of_mode(self):
        status = protocol.decode_status_record(bytes([2, 0x03, 1, 0x00, 25, 25, 0]))
        self.assertFalse(status.on)
        self.assertEqual(status.mode, protocol.Mode.HEAT)

    def test_several_records_in_one_frame(self):
        frame = protocol.parse_frame(
            protocol.build_frame(protocol.AFN.STATUS_RESPONSE, self.RECORD + bytes([2, 0x10, 2, 0xFF, 19, 20, 7]), 0)
        )
        statuses = protocol.decode_status_response(frame)
        self.assertEqual([s.address for s in statuses], [1, 2])
        self.assertTrue(statuses[1].alarm)
        self.assertEqual(statuses[1].warning, 7)

    def test_empty_answer_yields_nothing(self):
        frame = protocol.parse_frame(protocol.build_frame(protocol.AFN.STATUS_RESPONSE, b"", 0))
        self.assertEqual(protocol.decode_status_response(frame), [])

    def test_unknown_mode_and_fan_are_errors(self):
        with self.assertRaises(protocol.IezuProtocolError):
            protocol.decode_status_record(bytes([1, 0x14, 2, 0, 25, 25, 0]))
        with self.assertRaises(protocol.IezuProtocolError):
            protocol.decode_status_record(bytes([1, 0x10, 0, 0, 25, 25, 0]))

    def test_short_record_is_an_error(self):
        with self.assertRaises(protocol.IezuProtocolError):
            protocol.decode_status_record(b"\x01\x10\x02")


class ControlTests(unittest.TestCase):
    """AFN ``0x04`` payload layout and parameter guard rails."""

    def test_payload_layout(self):
        raw = protocol.build_control(
            [1, 2], on=True, mode=protocol.Mode.COOL, fan=protocol.Fan.MEDIUM, temperature=24
        )
        frame = protocol.parse_frame(raw)
        # [count][addresses...][byte0][fan][swing][setpoint]
        self.assertEqual(frame.data, bytes([2, 1, 2, 0x10, 2, 0xFF, 24]))

    def test_power_off_clears_bit_four(self):
        frame = protocol.parse_frame(
            protocol.build_control(
                [1], on=False, mode=protocol.Mode.FAN, fan=protocol.Fan.LOW, temperature=25
            )
        )
        self.assertEqual(frame.data, bytes([1, 1, 0x01, 1, 0xFF, 25]))

    def test_swing_can_be_forced(self):
        frame = protocol.parse_frame(
            protocol.build_control(
                [1], on=True, mode=protocol.Mode.COOL, fan=protocol.Fan.LOW, temperature=25, swing=0x02
            )
        )
        self.assertEqual(frame.data[4], 0x02)

    def test_heat_mode_allows_17_and_cool_does_not(self):
        protocol.build_control(
            [1], on=True, mode=protocol.Mode.HEAT, fan=protocol.Fan.LOW, temperature=17
        )
        with self.assertRaises(protocol.IezuProtocolError):
            protocol.build_control(
                [1], on=True, mode=protocol.Mode.COOL, fan=protocol.Fan.LOW, temperature=17
            )

    def test_address_range(self):
        with self.assertRaises(protocol.IezuProtocolError):
            protocol.build_control([], on=True, mode=protocol.Mode.COOL, fan=protocol.Fan.LOW, temperature=25)
        with self.assertRaises(protocol.IezuProtocolError):
            protocol.build_control([256], on=True, mode=protocol.Mode.COOL, fan=protocol.Fan.LOW, temperature=25)

    def test_seq_is_forwarded_to_the_frame(self):
        raw = protocol.build_control(
            [1], on=True, mode=protocol.Mode.COOL, fan=protocol.Fan.LOW, temperature=25, seq=42
        )
        self.assertEqual(protocol.parse_frame(raw).seq, 42)

    def test_temperature_bounds(self):
        self.assertEqual(protocol.temperature_bounds(protocol.Mode.HEAT), (17, 30))
        for mode in (protocol.Mode.COOL, protocol.Mode.DRY, protocol.Mode.FAN):
            self.assertEqual(protocol.temperature_bounds(mode), (19, 30))


class SessionTests(unittest.TestCase):
    """AFN ``0x07`` clock sync and AFN ``0x01`` negative answers."""

    def test_sync_time_is_bcd_encoded(self):
        # 2026-11-06 was a Friday (ISO weekday 5).
        moment = datetime(2026, 11, 6, 13, 45, 30)
        frame = protocol.parse_frame(protocol.build_sync_time(moment, seq=9))
        self.assertEqual(frame.afn, protocol.AFN.SYNC_TIME)
        self.assertEqual(frame.seq, 9)
        self.assertEqual(frame.data, bytes.fromhex("261106134530" "05"))

    def test_nack_error_number_is_four_ascii_digits(self):
        frame = protocol.parse_frame(protocol.build_frame(protocol.AFN.NACK, b"2001", 4))
        with self.assertRaises(protocol.IezuNackError) as ctx:
            raise protocol.decode_nack(frame)
        self.assertEqual(ctx.exception.error_no, 2001)

    def test_unparsable_nack(self):
        frame = protocol.parse_frame(protocol.build_frame(protocol.AFN.NACK, b"zzzz", 4))
        with self.assertRaises(protocol.IezuProtocolError):
            protocol.decode_nack(frame)

    def test_address_table_skips_zero_padding(self):
        frame = protocol.parse_frame(protocol.build_frame(protocol.AFN.QUERY_ADDRESS, bytes([1, 2, 3, 0, 0, 0]), 0))
        self.assertEqual(protocol.decode_address_table(frame), [1, 2, 3])


class LoginHelperTests(unittest.TestCase):
    def test_login_requires_six_bytes(self):
        with self.assertRaises(protocol.IezuProtocolError):
            protocol.build_login(bytes(5))
        self.assertEqual(
            protocol.build_login(bytes.fromhex("001122334455")).hex(), "68800602001122334455" "ef16"
        )


if __name__ == "__main__":
    unittest.main()

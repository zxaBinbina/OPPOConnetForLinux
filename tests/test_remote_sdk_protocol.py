from pathlib import Path
import json
import ipaddress
import struct
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from remote_sdk_protocol import (ClientBootstrap, ClientRegisterRequest, ClientRegisterResult, SdkMessage, SdkStream,
                                 SdkPeerPacket, SdkPeerStream, SdkSessionData, SdkPeerHello)
from remote_session import SdkSessionBoundary
from remote_protocol import MAX_MESSAGE, ProtocolError


class SdkWireTests(unittest.TestCase):
    def test_sdk_header_uses_total_length_and_24_bit_message_id(self):
        # Header allocation at sl-net-p2p 151230; it is neither Oray UDP nor
        # the desktop's 8-byte header. Reserve/attribute bytes stay intact.
        raw = bytes.fromhex("01000000021003001b000000200003a904000000") + b"fixture"
        message = SdkMessage.decode(raw)
        self.assertEqual((message.kind, message.flags, message.mode), (0x030020, 9, 10))
        self.assertEqual((message.attribute, message.reserved_prefix, message.reserved_short, message.reserved_suffix),
                         (0x1002, 1, 3, 4))
        self.assertEqual(message.body, b"fixture")
        self.assertEqual(message.encode(), raw)

    def test_fragmented_coalesced_sdk_frames_preserve_independent_session_streams(self):
        left, right = SdkStream(), SdkStream()
        one = SdkMessage(0x060001, b"first").encode()
        two = SdkMessage(0x060002, b"second").encode()
        self.assertEqual(left.feed(one[:11]), [])
        self.assertEqual([message.body for message in right.feed(two)], [b"second"])
        self.assertEqual([message.body for message in left.feed(one[11:] + two)], [b"first", b"second"])

    def test_invalid_lengths_and_nibble_overflows_are_rejected(self):
        raw = bytearray(SdkMessage(0x060001, b"test").encode())
        for length in (0, 19, len(raw) - 1, len(raw) + 1, MAX_MESSAGE + 1):
            struct.pack_into("<I", raw, 8, length)
            with self.subTest(length=length), self.assertRaises(ProtocolError):
                SdkMessage.decode(bytes(raw))
        for length in (0, 19, MAX_MESSAGE + 1):
            struct.pack_into("<I", raw, 8, length)
            with self.assertRaises(ProtocolError):
                SdkStream().feed(bytes(raw))
        for message in (SdkMessage(1 << 24), SdkMessage(1, flags=16), SdkMessage(1, mode=-1)):
            with self.assertRaises(ProtocolError):
                message.encode()

    def test_cloud_session_is_retained_and_gets_the_recovered_service_descriptor(self):
        bootstrap = ClientBootstrap.from_registration({"sdk": {"login_addr": "https://fixture.invalid",
                                                                "oppo_session": "private-session:opaque"}})
        prefix, descriptor = bootstrap.license().split(":{", 1)
        self.assertEqual(prefix, "private-session:opaque")
        self.assertEqual(json.loads("{" + descriptor), {"protocol": "1.0", "service_id": "1000",
                                                       "clients": -1, "channels": -1,
                                                       "platform": "windows", "version": "2.0.0"})
        self.assertNotIn("private-session", repr(bootstrap))
        self.assertNotIn("fixture.invalid", repr(bootstrap))
        for registration in ({}, {"sdk": {"login_addr": "host", "oppo_session": "bad\0session"}},
                             {"sdk": {"login_addr": "", "oppo_session": "session"}}):
            with self.assertRaises(ProtocolError):
                ClientBootstrap.from_registration(registration)

    def test_login_serialization_matches_the_successful_native_json_bytes(self):
        expected = ('opaque:{\n'
                    '\t"channels" : -1,\n'
                    '\t"clients" : -1,\n'
                    '\t"platform" : "windows",\n'
                    '\t"protocol" : "1.0",\n'
                    '\t"service_id" : "1000",\n'
                    '\t"version" : "2.0.0"\n'
                    '}\n')
        self.assertEqual(ClientBootstrap("server", "opaque").license().encode(), expected.encode())

    def test_registration_keeps_utf8_byte_length_nul_and_opaque_extra_fields(self):
        body = bytes.fromhex("c6336407303b409c03000000e4b8ad00") + b"host=fixture.invalid;"
        raw = struct.pack("<IHHIII", 0, 0x1040, 0, 20 + len(body), 0x060001, 0) + body
        request = ClientRegisterRequest.decode(SdkMessage.decode(raw))
        self.assertEqual(request.listen_address, ipaddress.IPv4Address("198.51.100.7"))
        self.assertEqual((request.listen_port, request.sdk_build), (15152, 40000))
        self.assertEqual(request.license, "中")
        self.assertEqual(request.extra_fields, b"host=fixture.invalid;")
        self.assertEqual(request.message().encode(), raw)
        self.assertNotIn("fixture.invalid", repr(request))
        self.assertNotIn("中", repr(request))
        for invalid in (body[:12], body[:15] + b"!", body[:12] + b"\xff\xff\xff\0"):
            with self.subTest(length=len(invalid)), self.assertRaises(ProtocolError):
                ClientRegisterRequest.decode(SdkMessage(0x060001, invalid))
        bad_length = bytearray(body)
        struct.pack_into("<I", bad_length, 8, 0xFFFFFFFF)
        with self.assertRaises(ProtocolError):
            ClientRegisterRequest.decode(SdkMessage(0x060001, bytes(bad_length)))
        for port in (0, 65536):
            with self.assertRaises(ProtocolError):
                ClientRegisterRequest(request.listen_address, port, 40000, "license").message()

    def test_registration_result_preserves_status_without_authorizing_a_peer(self):
        body = bytes.fromhex("00000000c6336407303b0000010000000000000000000000")
        result = ClientRegisterResult.decode(SdkMessage(0x060002, body))
        self.assertEqual(result.code, 0)
        self.assertEqual(result.public_address, ipaddress.IPv4Address("198.51.100.7"))
        self.assertEqual(result.public_port, 15152)
        self.assertEqual(result.body, body)
        self.assertFalse(SdkSessionBoundary.ready)
        failed = ClientRegisterResult.decode(SdkMessage(0x060002, struct.pack("<i", 9) + body[4:]))
        self.assertEqual(failed.code, 9)
        for message in (SdkMessage(0x030020, body), SdkMessage(0x060002, body[:15]),
                        SdkMessage(0x060002, body[:16] + b"\xff\xff" + body[18:] + b"x")):
            with self.assertRaises(ProtocolError):
                ClientRegisterResult.decode(message)

    def test_live_unreliable_pointer_envelope_and_reliable_length_prefix_are_distinct(self):
        # The 52-byte recorded shape: opaque byte 22 / data / sequence zero,
        # SDK20 020006 / length / one 16-byte mouse input envelope.
        raw = bytes.fromhex("340000001600000000000000"
                            "0000000040100000280000000600020000000000"
                            "1000000008000000030000000100000000400040")
        channel = SdkPeerPacket.decode(raw)
        self.assertEqual((channel.opaque_flags, channel.command, channel.sequence), (22, 0, 0))
        self.assertEqual(channel.encode(), raw)
        session = SdkSessionData.decode(SdkMessage.decode(channel.body))
        self.assertEqual(session.data.hex(), "08000000030000000100000000400040")
        self.assertEqual(session.message().encode(), channel.body)
        reliable = bytes.fromhex("34000000") + raw
        self.assertEqual(channel.stream_frame(), reliable)
        parser = SdkPeerStream()
        self.assertEqual(parser.feed(reliable[:7]), [])
        self.assertEqual(parser.feed(reliable[7:19]), [])
        self.assertEqual(parser.feed(reliable[19:]), [channel])
        with self.assertRaises(ProtocolError):
            SdkPeerPacket.decode(reliable)

    def test_channel_control_frames_preserve_padding_and_echo_keepalive_without_authorizing(self):
        raw = bytes.fromhex("1600000040030200ffffffffaabb") + bytes(range(8))
        channel = SdkPeerPacket.decode(raw)
        self.assertEqual((channel.opaque_flags, channel.command, channel.padding, channel.sequence),
                         (64, 3, b"\xaa\xbb", 0xFFFFFFFF))
        self.assertEqual(channel.body, bytes(range(8)))
        self.assertEqual(channel.encode(), raw)
        reply = bytearray(raw)
        reply[5] = 4
        self.assertEqual(channel.response().encode(), bytes(reply))
        parser = SdkPeerStream()
        self.assertEqual(parser.feed(channel.stream_frame() * 2), [channel, channel])
        self.assertFalse(SdkSessionBoundary.ready)
        with self.assertRaises(ProtocolError):
            SdkSessionData.decode(SdkMessage(0x111112, bytes(20)))

    def test_padding_must_fit_inside_the_envelope_and_data_acknowledges_its_sequence(self):
        raw = bytes.fromhex("1400000040031234ffffffff") + bytes(range(8))
        with self.assertRaises(ProtocolError):
            SdkPeerPacket.decode(raw)
        with self.assertRaises(ProtocolError):
            SdkPeerPacket(0, 0, padding=bytes(65536)).encode()
        ack = SdkPeerPacket(22, 0, b"data", 9, b"padding").response()
        self.assertEqual(ack.encode(), bytes.fromhex("0c0000000002000009000000"))
        self.assertIsNone(SdkPeerPacket(0, 0, b"atomic").response())
        self.assertIsNone(ack.response())

    def test_channel_and_session_length_inconsistencies_are_rejected(self):
        frame = SdkPeerPacket(22, 0, b"payload").stream_frame()
        for data in (bytes.fromhex("0b000000"), bytes.fromhex("0c0000000d000000"),
                     struct.pack("<I", MAX_MESSAGE)):
            with self.assertRaises(ProtocolError):
                SdkPeerStream().feed(data)
        with self.assertRaises(ProtocolError):
            SdkPeerPacket.decode(frame[4:-1])
        with self.assertRaises(ProtocolError):
            SdkPeerPacket(256, 0).encode()
        for body in (b"", struct.pack("<I", 4) + b"abc", struct.pack("<I", 0xFFFFFFFF)):
            with self.assertRaises(ProtocolError):
                SdkSessionData.decode(SdkMessage(0x020006, body))

    def test_legacy_peer_opening_is_kept_separate_from_channel_data_and_authorization(self):
        raw = bytes.fromhex("3000000028000000f41234562000000001112233") + bytes(32)
        parser = SdkPeerStream()
        self.assertEqual(parser.feed(raw[:8]), [])
        messages = parser.feed(raw[8:] + SdkPeerPacket(22, 2).stream_frame())
        self.assertIsInstance(messages[0], SdkPeerHello)
        self.assertEqual(messages[0].stream_frame(), raw)
        self.assertEqual(messages[1].command, 2)
        self.assertFalse(SdkSessionBoundary.ready)
        invalid = bytearray(raw)
        invalid[16] = 2
        with self.assertRaises(ProtocolError):
            SdkPeerStream().feed(bytes(invalid))


if __name__ == "__main__":
    unittest.main()

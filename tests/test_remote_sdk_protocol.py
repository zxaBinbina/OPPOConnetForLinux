from pathlib import Path
import json
import struct
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from remote_sdk_protocol import ClientBootstrap, SdkMessage, SdkStream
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


if __name__ == "__main__":
    unittest.main()

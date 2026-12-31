from pathlib import Path
import binascii
import random
import struct
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from remote_protocol import (
    DesktopMessage, DesktopStream, Handshake, KcpSegment, KcpStream, OrayPacket,
    ProtocolError, TransportCrypto, decode_input, generate_transport_key,
    image_info, normalized_pointer, rtun_probe, unwrap_transport_key, wrap_transport_key,
)
from remote_input import InputDispatcher
from cryptography.hazmat.primitives import serialization


class OrayWireTests(unittest.TestCase):
    def test_external_header_layout_and_xmodem_crc(self):
        # Construct the recovered wire layout independently of OrayPacket.encode.
        header = bytes.fromhex("6f726179030702180300303b383c00000500000000000000")
        data = header + b"abc"
        data += struct.pack("<H", binascii.crc_hqx(data, 0))
        packet = OrayPacket.decode(data)
        self.assertEqual((packet.kind, packet.source, packet.destination, packet.sequence),
                         (7, 15152, 15416, 5))
        self.assertEqual(packet.body, b"abc")
        self.assertEqual(packet.encode(), data)
        for invalid in (data[:-1], data[:24] + b"x" + data[25:], b"xxxx" + data[4:]):
            with self.assertRaises(ProtocolError):
                OrayPacket.decode(invalid)

    def test_handshake_keeps_opaque_tail_and_capability_extension(self):
        private = generate_transport_key()
        pem = private.public_key().public_bytes(serialization.Encoding.PEM,
                                                serialization.PublicFormat.SubjectPublicKeyInfo)
        key = bytes(range(32))
        wrapped = wrap_transport_key(pem, key)
        self.assertEqual(len(wrapped), 128)
        content = Handshake(pem, wrapped, 32, b"\x00\x01").encode(0xFB)
        packet = OrayPacket(0xFB, 1, 2, content + bytes.fromhex("026b8000"), extension_length=4)
        decoded = Handshake.decode(OrayPacket.decode(packet.encode()))
        self.assertEqual(decoded.tail, b"\x00\x01")
        self.assertEqual(unwrap_transport_key(private, decoded.wrapped_key), key)
        self.assertEqual(packet.extension, bytes.fromhex("026b8000"))
        with self.assertRaises(ProtocolError):
            Handshake.decode(OrayPacket(0x06, 1, 2, b"\x80\x00\x20\x00"))

    def test_aes256_ecb_matches_fips_first_block_and_rejects_bad_padding(self):
        crypto = TransportCrypto(bytes(range(32)), 1)
        plain = bytes.fromhex("00112233445566778899aabbccddeeff")
        encrypted = crypto.encrypt(plain)
        self.assertEqual(encrypted[:16].hex(), "8ea2b7ca516745bfeafc49904b496089")
        self.assertEqual(crypto.decrypt(encrypted), plain)
        with self.assertRaises(ProtocolError):
            crypto.decrypt(encrypted[:-1])
        with self.assertRaises(ProtocolError):
            crypto.decrypt(encrypted[:-1] + bytes([encrypted[-1] ^ 1]))

    def test_chacha_requires_established_iv_and_authenticates_key_aad(self):
        with self.assertRaises(ProtocolError):
            TransportCrypto(bytes(range(32)), 2)
        cipher = TransportCrypto(bytes(range(32)), 2, nonce=bytes(12))
        encrypted = cipher.encrypt(b"private desktop data")
        self.assertEqual(len(encrypted), len(b"private desktop data") + 16)
        self.assertEqual(cipher.decrypt(encrypted), b"private desktop data")
        with self.assertRaises(ProtocolError):
            cipher.decrypt(encrypted[:-1] + bytes([encrypted[-1] ^ 1]))

    def test_pinned_official_chacha_profile_resets_iv_for_each_message(self):
        cipher = TransportCrypto.oppo_17_100_15(bytes(range(32)), 2)
        expected = TransportCrypto(bytes(range(32)), 2, nonce=bytes(12))
        for data in (b"first", b"second", b"first"):
            self.assertEqual(cipher.encrypt(data), expected.encrypt(data))
            self.assertEqual(cipher.decrypt(cipher.encrypt(data)), data)

    def test_rtun_captured_branch_has_mixed_endianness(self):
        probe = rtun_probe("192.168.122.192", 15152)
        self.assertEqual(len(probe), 116)
        self.assertEqual(probe[:20], b"rtunoray.remote.p2p\0")
        self.assertEqual(probe[20:26].hex(), "c0a87ac0303b")


class ReliableStreamTests(unittest.TestCase):
    def test_private_kcp_has_no_conv_field_and_validates_segments(self):
        raw = bytes.fromhex("5101800005000000070000000300000003000000") + b"abc"
        segment = KcpSegment.decode_many(raw)[0]
        self.assertEqual((segment.command, segment.fragment, segment.sequence), (0x51, 1, 7))
        self.assertEqual(segment.encode(), raw)
        with self.assertRaises(ProtocolError):
            KcpSegment.decode_many(raw[:-1])
        with self.assertRaises(ProtocolError):
            KcpSegment.decode_many(raw + b"x")

    def test_bidirectional_delivery_with_packet_loss_reordering_and_duplicates(self):
        sender, receiver = KcpStream(mtu=300), KcpStream(mtu=300)
        messages = [b"a" * 1900, bytes(range(256)) * 12, b"", "中文文件名".encode()]
        for message in messages:
            sender.send(message)
        receiver.send(b"reverse direction")
        rng = random.Random(109)
        got, reverse = [], []
        for now in range(0, 12000, 20):
            for origin, target in ((sender, receiver), (receiver, sender)):
                packets = origin.flush(now)
                rng.shuffle(packets)
                for packet in packets:
                    if rng.random() < .25:
                        continue
                    target.input(packet, now)
                    if rng.random() < .2:
                        target.input(packet, now)
            while (message := receiver.receive()) is not None:
                got.append(message)
            while (message := sender.receive()) is not None:
                reverse.append(message)
            if got == messages and reverse == [b"reverse direction"] and not sender._sent and not receiver._sent:
                break
        self.assertEqual(got, messages)
        self.assertEqual(reverse, [b"reverse direction"])
        self.assertFalse(sender._sent)
        self.assertFalse(receiver._sent)

    def test_sequence_wrap_and_memory_limits(self):
        left, right = KcpStream(mtu=100), KcpStream(mtu=100)
        left.send_next = right.receive_next = 0xFFFFFFFE
        payload = b"x" * 300
        left.send(payload)
        for packet in left.flush(0xFFFFFFF0):
            right.input(packet, 0xFFFFFFF0)
        self.assertEqual(right.receive(), payload)
        for packet in right.flush(0xFFFFFFF1):
            left.input(packet, 0xFFFFFFF1)
        self.assertFalse(left._sent)
        with self.assertRaises(ProtocolError):
            KcpStream(mtu=100, window=2).send(b"x" * 161)
        with self.assertRaises(ProtocolError):
            KcpStream(max_pending=10).send(b"x" * 11)

    def test_batched_acknowledgements_count_as_one_fast_retransmit_observation(self):
        sender = KcpStream(mtu=100, stream_mode=True)
        sender.send(b"x" * 300)
        sender.flush(10)
        batch = b"".join(KcpSegment(0x52, sequence=sn, timestamp=10).encode() for sn in (1, 2, 3))
        sender.input(batch, 20)
        sender.input(batch, 25)
        self.assertEqual(sender._sent[0].fast_ack, 1)
        self.assertEqual(sender.flush(25), [])
        sender.send(b"y")
        sender.flush(30)
        sender.input(KcpSegment(0x52, sequence=4, timestamp=30).encode(), 40)
        self.assertEqual([segment.sequence for packet in sender.flush(40)
                          for segment in KcpSegment.decode_many(packet)], [0])

    def test_stream_mode_delivers_a_video_larger_than_the_window_across_zero_fragments(self):
        sender = KcpStream(mtu=100, window=2, stream_mode=True)
        receiver = KcpStream(mtu=100, window=2, stream_mode=True)
        # Stream mode must not treat the complete video as a fragment chain
        # requiring the whole receive window. Headers can also split at any byte.
        video = DesktopMessage(1, 0x0A, b"\0" * 800).encode()
        keyboard = bytes.fromhex("040000000400000011000000")
        sender.send(video + keyboard[:3])
        sender.send(keyboard[3:])
        parser, messages, chunks = DesktopStream(), [], []
        for now in range(0, 10000, 20):
            packets = sender.flush(now)
            for packet in reversed(packets):
                self.assertTrue(all(segment.fragment == 0 for segment in KcpSegment.decode_many(packet)))
                if now == 0:
                    continue  # Lost initial window, requiring retransmission.
                receiver.input(packet, now)
                receiver.input(packet, now)  # Duplicate must not enter the stream twice.
            while (chunk := receiver.receive()) is not None:
                chunks.append(chunk)
                messages.extend(parser.feed(chunk))
            for packet in receiver.flush(now):
                sender.input(packet, now)
            if len(messages) == 2 and not sender._sent and not sender._queued:
                break
        self.assertEqual(b"".join(chunks), video + keyboard)
        self.assertEqual([message.type_label for message in messages], ["01 0a", "04"])
        self.assertGreater(len(chunks), receiver.window)
        self.assertEqual(sender._pending_bytes, 0)

    def test_stream_mode_handles_an_official_zero_fragment_chunk_and_bounded_queues(self):
        receiver = KcpStream(stream_mode=True)
        # Literal private KCP PUSH, no conversation ID and fragment=0.
        raw = bytes.fromhex("5100800005000000000000000000000003000000") + b"abc"
        receiver.input(raw, 5)
        self.assertEqual(receiver.receive(), b"abc")
        self.assertIsNone(receiver.receive())
        stream = KcpStream(mtu=40, window=2, stream_mode=True)
        stream.send(b"")
        self.assertEqual(stream.flush(0), [])
        with self.assertRaises(ProtocolError):
            stream.send(b"x" * (20 * 4096 + 1))
        self.assertFalse(stream._queued)
        with self.assertRaises(ProtocolError):
            KcpStream(max_pending=10, stream_mode=True).send(b"x" * 11)


class DesktopInputTests(unittest.TestCase):
    def test_image_info_field_offsets_and_partial_coalesced_stream(self):
        data = image_info(1920, 1200, display_params=(1, 2, 3)).encode()
        self.assertEqual(len(data), 36)
        self.assertEqual(struct.unpack_from("<II", data), (28, 1))
        self.assertEqual(struct.unpack_from("<HH", data, 16), (1920, 1200))
        self.assertEqual(data[32], 32)
        stream = DesktopStream()
        self.assertEqual(stream.feed(data[:5]), [])
        messages = stream.feed(data[5:] + data)
        self.assertEqual(len(messages), 2)
        with self.assertRaises(ProtocolError):
            DesktopStream().feed(b"\xff\xff\xff\xff" + bytes(4))

    def test_ctrl_c_uses_evdev_state_and_releases_on_permission_revocation(self):
        operations = []
        dispatcher = InputDispatcher(operations.append)
        press_ctrl = DesktopMessage(None, 0x04, bytes.fromhex("11000000"))
        self.assertFalse(dispatcher.dispatch(press_ctrl))
        self.assertFalse(operations)
        dispatcher.authorize(1920, 1200)
        for raw in ("11000000", "43000000", "43000100"):
            self.assertTrue(dispatcher.dispatch(DesktopMessage(None, 0x04, bytes.fromhex(raw))))
        dispatcher.release()
        self.assertEqual(operations, [
            {"type": "keycode", "keycode": 29, "pressed": True},
            {"type": "keycode", "keycode": 46, "pressed": True},
            {"type": "keycode", "keycode": 46, "pressed": False},
            {"type": "keycode", "keycode": 29, "pressed": False},
        ])
        self.assertFalse(dispatcher.authorized)

    def test_unicode_surrogate_pair_and_malformed_text(self):
        text = "中😀"
        body = text.encode("utf-16-le")
        message = DesktopMessage(None, 0x1F, struct.pack("<I", len(body) // 2) + body)
        self.assertEqual(decode_input(message)["text"], text)
        operations = []
        dispatcher = InputDispatcher(operations.append)
        dispatcher.authorize(1920, 1200)
        dispatcher.dispatch(message)
        self.assertEqual([op["keysym"] for op in operations[::2]], [0x01004E2D, 0x0101F600])
        with self.assertRaises(ProtocolError):
            decode_input(DesktopMessage(None, 0x1F, bytes.fromhex("0100000000d8")))

    def test_double_click_coordinates_and_unknown_pointer_mode(self):
        operations = []
        dispatcher = InputDispatcher(operations.append)
        dispatcher.authorize(1920, 1200)
        dispatcher.dispatch(DesktopMessage(None, 3, struct.pack("<BBBBhh", 4, 0, 0, 0, 16384, 16384)))
        self.assertEqual([op["pressed"] for op in operations if op["type"] == "button"],
                         [True, False, True, False])
        self.assertAlmostEqual(operations[0]["x"], 960, delta=1)
        self.assertEqual(normalized_pointer(32767, 32767, 1920, 1200), (1919, 1199))
        operations.clear()
        self.assertFalse(dispatcher.dispatch(DesktopMessage(None, 3,
                          struct.pack("<BBBBhh", 1, 0, 0, 1, 10, 20))))
        self.assertFalse(operations)

    def test_official_single_header_input_and_nested_controls_can_share_a_stream(self):
        # Literal bytes follow the recovered one-byte input registration table.
        keyboard = bytes.fromhex("040000000412345611000000")
        mouse = bytes.fromhex("08000000030000000100000000400040")
        mode = bytes.fromhex("0c000000f2aabbcc040000004a11223300000000")
        stream = DesktopStream()
        self.assertEqual(stream.feed(keyboard[:7]), [])
        messages = stream.feed(keyboard[7:] + mouse + mode)
        self.assertEqual([value.type_label for value in messages], ["04", "03", "f2 4a"])
        self.assertEqual([value.encode() for value in messages], [keyboard, mouse, mode])
        self.assertEqual(decode_input(messages[0])["vk"], 0x11)
        self.assertEqual(decode_input(messages[1])["type"], "pointer")
        self.assertEqual(decode_input(messages[2])["type"], "pointer_mode")
        # These extra wrappers are absent from the official input message map.
        self.assertIsNone(decode_input(DesktopMessage(0xF2, 0x1F, bytes.fromhex("11000000"))))
        self.assertIsNone(decode_input(DesktopMessage(0xF2, 6, bytes(8))))

    def test_native_corrected_mode_ids_keep_pointer_and_lock_state_separate(self):
        operations = []
        dispatcher = InputDispatcher(operations.append, toggle_state=lambda code: False)
        dispatcher.authorize(1920, 1080)
        self.assertTrue(dispatcher.dispatch(DesktopMessage(0xF2, 0x50, struct.pack("<I", 2))))
        self.assertEqual(operations, [{"type":"keycode", "keycode":58, "pressed":True},
                                      {"type":"keycode", "keycode":58, "pressed":False}])
        operations.clear()
        self.assertTrue(dispatcher.dispatch(DesktopMessage(0xF2, 0x4A, struct.pack("<I", 1))))
        self.assertEqual(dispatcher.pointer_mode, 1)
        self.assertFalse(operations)
        self.assertEqual(decode_input(DesktopMessage(0xF2, 0x4C, bytes(12))),
                         {"type": "pointer_origin", "sensitivity": 0, "x": 0, "y": 0})
        self.assertIsNone(decode_input(DesktopMessage(0xF2, 0x17, bytes(4))))
        self.assertEqual(decode_input(DesktopMessage(1, 0xB4, struct.pack("<I", 1))),
                         {"type":"desktop_mode", "value":1})
        dispatcher.release()

    def test_single_and_nested_header_length_checks(self):
        self.assertEqual(DesktopStream().feed(bytes.fromhex("00000000f0000000"))[0].type_label, "f0")
        for raw in (bytes.fromhex("00000000f2000000"),
                    bytes.fromhex("04000000f200000000000000"),
                    bytes.fromhex("0400000004000000110000")):
            with self.assertRaises(ProtocolError):
                DesktopMessage.decode(raw)


if __name__ == "__main__":
    unittest.main()

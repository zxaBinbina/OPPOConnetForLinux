from dataclasses import replace
from pathlib import Path
import struct
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from remote_input import InputDispatcher
from remote_media_protocol import FrameFeedback, ImageFrame, VpxH264AccessUnit
from remote_protocol import DesktopMessage, ProtocolError
from remote_sdk_protocol import SdkMessage, SdkPeerPacket, SdkPeerStream, SdkSessionData
from remote_sdk_session import DesktopSdkSession
from remote_session import SdkSessionBoundary


class Capture:
    def __init__(self):
        self.started, self.operations, self.frames = 0, [], []
        self.input = InputDispatcher(self.operations.append)

    def start(self, *, authorized):
        self.started += 1
        self.input.authorize(1280, 960)
        return {"width":640, "height":480, "devices":3}

    def next_frame(self, timeout):
        return self.frames.pop(0) if self.frames else None

    def dispatch(self, message):
        return self.input.dispatch(message)

    def close(self):
        self.input.release()


class DesktopSdkTests(unittest.TestCase):
    def setUp(self):
        self.capture, self.output = Capture(), []
        self.session = DesktopSdkSession(self.capture, self.output.append)

    def incoming(self, desktop, *, stream_id=7, reliable=True):
        sdk = replace(SdkSessionData(desktop).message(), reserved_prefix=stream_id)
        packet = SdkPeerPacket(0x16, 0, sdk.encode())
        return packet.stream_frame() if reliable else packet.encode()

    def test_network_login_and_business_binding_are_required_before_capture(self):
        for settings in ({}, {"authorized":1, "stream_id":7}, {"authorized":True},
                         {"authorized":True, "stream_id":-1}, {"authorized":True, "stream_id":True}):
            with self.assertRaises(ProtocolError):
                self.session.start(**settings)
        self.assertEqual(self.capture.started, 0)
        with self.assertRaises(ProtocolError):
            self.session.feed_reliable(self.incoming(FrameFeedback(0).message().encode()))
        self.assertFalse(SdkSessionBoundary.ready)

    def test_media_uses_full_sdk_peer_framing_and_the_explicit_stream_id(self):
        self.session.start(authorized=True, stream_id=7)
        self.capture.frames.append({"codec":"h264", "width":640, "height":480, "keyframe":True,
                                    "data":b"\0\0\0\1\x65frame"})
        self.assertTrue(self.session.pump())
        packets = SdkPeerStream().feed(b"".join(self.output))
        self.assertEqual([packet.sequence for packet in packets], [1, 2, 3])
        sdk = [SdkMessage.decode(packet.body) for packet in packets]
        self.assertTrue(all(message.reserved_prefix == 0 for message in sdk))
        desktop = [DesktopMessage.decode(SdkSessionData.decode(message).data) for message in sdk]
        self.assertEqual([message.type_label for message in desktop], ["01 0c", "01 0a", "01 0f"])
        self.assertEqual(VpxH264AccessUnit.decode(ImageFrame.decode(desktop[1]).payload).frame_id, 0)
        self.assertEqual(desktop[2].header_flags, bytes((0, 5, 0)))
        self.session.close()

    def test_partial_reliable_frames_and_complete_unreliable_inputs_share_the_authorized_capture(self):
        self.session.start(authorized=True, stream_id=7)
        key = self.incoming(bytes.fromhex("040000000400000011000000"))
        self.assertEqual(self.session.feed_reliable(key[:6]), 0)
        self.assertEqual(self.session.feed_reliable(key[6:]), 1)
        mouse = DesktopMessage(None, 3, struct.pack("<BBBBhh", 2, 0, 0, 0, 16384, 16384)).encode()
        self.assertEqual(self.session.feed_unreliable(self.incoming(mouse, reliable=False)), 1)
        self.assertTrue(self.capture.input.held_keys)
        self.assertTrue(self.capture.input.held_buttons)
        self.session.close()
        self.assertFalse(self.capture.input.held_keys)
        self.assertFalse(self.capture.input.held_buttons)

    def test_sdk_reserved_prefix_does_not_replace_the_external_business_binding(self):
        self.session.start(authorized=True, stream_id=7)
        self.session.feed_reliable(self.incoming(bytes.fromhex("040000000400000011000000")))
        self.assertEqual(self.session.feed_reliable(self.incoming(FrameFeedback(0).message().encode(), stream_id=8)), 0)
        self.assertEqual(self.session.stream_id, 7)
        self.assertTrue(self.session.active)
        self.session.close()
        self.assertEqual(self.capture.operations[-1], {"type":"keycode", "keycode":29, "pressed":False})

    def test_reordered_sdk_fragments_receive_acknowledgements_and_keepalive_keeps_its_body(self):
        self.session.start(authorized=True, stream_id=0, receive_sequence=17, send_sequence=21)
        sdk = SdkSessionData(bytes.fromhex("040000000400000011000000")).message().encode()
        first = SdkPeerPacket(0x73, 0, sdk[:9], 18, b"pad")
        second = SdkPeerPacket(0x16, 0, sdk[9:], 19)
        self.assertEqual(self.session.feed_reliable(second.stream_frame()), 0)
        self.assertEqual(self.session.feed_reliable(first.stream_frame()), 1)
        self.assertEqual(self.session.feed_reliable(first.stream_frame()), 0)
        ping = SdkPeerPacket(0x40, 3, bytes(range(16)), padding=b"\x12\x34")
        self.assertEqual(self.session.feed_reliable(ping.stream_frame()), 0)
        packets = SdkPeerStream().feed(b"".join(self.output))
        self.assertEqual([packet.command for packet in packets], [0, 2, 2, 2, 4])
        self.assertEqual([packet.sequence for packet in packets], [21, 19, 18, 18, 0])
        self.assertEqual(packets[-1], replace(ping, command=4))
        self.session.close()

    def test_control_send_failure_closes_capture_and_releases_held_keys(self):
        self.session.start(authorized=True, stream_id=0)
        self.session.feed_reliable(self.incoming(bytes.fromhex("040000000400000011000000")))
        def fail(data):
            raise OSError("transport closed")
        self.session.send_reliable = fail
        with self.assertRaises(OSError):
            self.session.feed_reliable(SdkPeerPacket(0, 3, bytes(8)).stream_frame())
        self.assertFalse(self.session.active)
        self.assertIsNone(self.session.receiver)
        self.assertFalse(self.capture.input.held_keys)

    def test_malformed_unreliable_body_cannot_contaminate_the_reliable_input_stream(self):
        self.session.start(authorized=True, stream_id=7)
        with self.assertRaises(ProtocolError):
            self.session.feed_unreliable(self.incoming(bytes.fromhex("040000000400000011"), reliable=False))
        self.assertFalse(self.session.active)
        self.session.start(authorized=True, stream_id=7)
        self.assertEqual(self.session.feed_reliable(self.incoming(bytes.fromhex("040000000400000011000000"))), 1)
        self.session.close()

    def test_unknown_sdk_handshake_never_changes_binding_and_feedback_reaches_media(self):
        self.session.start(authorized=True, stream_id=7)
        self.session.media.pending[9] = self.session.media.clock()
        unknown = SdkPeerPacket(0, 0, SdkMessage(0x111112).encode()).stream_frame()
        self.assertEqual(self.session.feed_reliable(unknown), 0)
        self.assertEqual(self.session.stream_id, 7)
        self.assertEqual(self.session.feed_reliable(self.incoming(FrameFeedback(9).message().encode())), 1)
        self.assertFalse(self.session.media.pending)
        self.session.close()

    def test_atomic_pointer_input_does_not_consume_an_unfinished_reliable_keyboard_header(self):
        self.session.start(authorized=True, stream_id=7)
        key = bytes.fromhex("040000000400000011000000")
        self.assertEqual(self.session.feed_reliable(self.incoming(key[:7])), 0)
        mouse = DesktopMessage(None, 3, struct.pack("<BBBBhh", 1, 0, 0, 0, 16384, 16384)).encode()
        self.assertEqual(self.session.feed_unreliable(self.incoming(mouse, reliable=False)), 1)
        self.assertEqual(self.session.feed_reliable(self.incoming(key[7:])), 1)
        self.assertEqual(self.capture.operations[-1], {"type":"keycode", "keycode":29, "pressed":True})
        self.session.close()


if __name__ == "__main__":
    unittest.main()

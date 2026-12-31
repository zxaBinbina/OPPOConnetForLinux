from pathlib import Path
import json
import struct
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from remote_media_protocol import FrameFeedback
from remote_protocol import DesktopMessage, ProtocolError
from remote_sdk_backend import SdkReceiverBackend
from remote_sdk_binding import SdkBusinessRegistry
from remote_sdk_data import desktop_status_reply
from remote_sdk_direct import DirectPeer
from remote_sdk_endpoints import parse_sdk_endpoints
from remote_sdk_handshake import plugin_confirmation
from remote_sdk_host import SdkDesktopHost
from remote_sdk_protocol import SdkMessage, SdkPeerHello, SdkPeerPacket, SdkPeerStream, SdkSessionData
from remote_sdk_relay import CLOSE, DATA, OPEN, RelayFrame, RelayStream, SdkRelayPeer, relay_request
from remote_sdk_routes import ForwardServerHint
from test_remote_sdk_session import Capture


class RelayTests(unittest.TestCase):
    def test_preconnection_request_accepts_only_a_single_authority_and_route(self):
        hint = ForwardServerHint(b"fixture.invalid:443", b"4321", operator=b"forward2")
        self.assertEqual(relay_request(hint),
                         b"POST forward2?4321 PHSRC/1.0\r\nHost: fixture.invalid:443\r\n\r\n")
        with self.assertRaises(ProtocolError):
            relay_request(ForwardServerHint(b"fixture.invalid:443", b"4321\r\nHost:example.invalid"))

    def test_fragmented_relay_stream_preserves_business_gate(self):
        registry = SdkBusinessRegistry()
        binding, = registry.issue("phone", (0,), authorized=True)
        capture = Capture()
        endpoint, = parse_sdk_endpoints("PHSRC_HTTPS://fixture.invalid:443")
        hint = ForwardServerHint(b"fixture.invalid:443", b"4321", operator=b"forward2")
        with patch.object(SdkRelayPeer, "_dial"):
            relay = SdkRelayPeer(hint, endpoint, registry, lambda: capture)
        self.addCleanup(relay.close)
        # The native relay switches to binary framing as soon as it writes
        # the request. The first frame can arrive in multiple TLS reads.
        wire = RelayFrame(OPEN, 0, 3).encode()
        self.assertEqual(wire, struct.pack("<IHHHH", 0, 12, 0, 3, 1))
        relay._feed_transport(wire[:5])
        self.assertFalse(relay.channels)
        relay._feed_transport(wire[5:])
        self.assertEqual(RelayStream().feed(bytes(relay.send_buffer)), [RelayFrame(OPEN, 3, 1)])
        relay.send_buffer.clear()
        # A different virtual connection must not feed a valid business name.
        hello = SdkPeerHello(binding.name).encode()
        relay._feed(RelayFrame(DATA, 1, 4, hello).encode())
        self.assertIsNone(binding.connection)
        request = (b"POST desktop PHSRC_HTTPS/1.0\r\nHost: fixture.invalid\r\n"
                   b"MultiChannelSession: sample\r\n\r\n")
        relay._feed(RelayFrame(DATA, 1, 3, request[:9]).encode())
        relay._feed(RelayFrame(DATA, 1, 3, request[9:]).encode())
        self.assertIsNone(binding.connection)
        self.assertEqual(capture.started, 0)
        counter = SdkPeerPacket(0, 1, struct.pack("<I", 3))
        relay._feed(RelayFrame(DATA, 1, 3, counter.encode()).encode())
        response, = RelayStream().feed(bytes(relay.send_buffer))
        self.assertEqual(SdkPeerPacket.decode(response.body), SdkPeerPacket(0, 1, bytes(4)))
        relay.send_buffer.clear()
        ping = SdkPeerPacket(0, 3, bytes(8))
        for _ in range(10):
            relay._feed(RelayFrame(DATA, 1, 3, ping.encode()).encode())
        replies = RelayStream().feed(bytes(relay.send_buffer))
        self.assertEqual([SdkPeerPacket.decode(frame.body) for frame in replies], [ping.response()] * 10)
        relay.send_buffer.clear()
        self.assertIsNone(binding.connection)
        self.assertEqual(relay.channels[1].desktop.receiver.receive_sequence, 0)
        relay._feed(RelayFrame(DATA, 1, 3, hello[:15]).encode())
        relay._feed(RelayFrame(DATA, 1, 3, hello[15:]).encode())
        self.assertIsNotNone(binding.connection)
        self.assertEqual(capture.started, 0)
        confirmation = SdkPeerPacket(0, 0, plugin_confirmation().encode(), 1)
        relay._feed(RelayFrame(DATA, 1, 3, confirmation.encode()).encode())
        self.assertTrue(relay.active)
        relay._feed(RelayFrame(CLOSE, 1, 3).encode())
        self.assertTrue(binding.revoked)
        self.assertFalse(relay.active)

    def test_relay_reports_textual_refusal_without_opening_a_channel(self):
        endpoint, = parse_sdk_endpoints("PHSRC_HTTPS://fixture.invalid:443")
        hint = ForwardServerHint(b"fixture.invalid:443", b"4321", operator=b"forward2")
        with patch.object(SdkRelayPeer, "_dial"):
            relay = SdkRelayPeer(hint, endpoint, SdkBusinessRegistry(), Capture)
        self.addCleanup(relay.close)
        relay._feed_transport(b"PHSRC_HTTPS/1.0 403 Forbidden\r\n")
        self.assertFalse(relay.closed)
        relay._feed_transport(b"\r\n" + RelayFrame(OPEN, 0, 3).encode())
        self.assertEqual(relay.failure, "status_403")
        self.assertTrue(relay.closed)
        self.assertFalse(relay.channels)

    def test_local_stop_sends_virtual_close_before_shutting_down_tls(self):
        endpoint, = parse_sdk_endpoints("PHSRC_HTTPS://fixture.invalid:443")
        hint = ForwardServerHint(b"fixture.invalid:443", b"4321", operator=b"forward2")
        with patch.object(SdkRelayPeer, "_dial"):
            relay = SdkRelayPeer(hint, endpoint, SdkBusinessRegistry(), Capture)
        self.addCleanup(relay.close)
        relay._feed(RelayFrame(OPEN, 0, 3).encode())
        transport = relay.sock = Mock()
        transport.send.side_effect = len
        relay.close(notify=True)
        self.assertEqual(RelayStream().feed(transport.send.call_args.args[0]),
                         [RelayFrame(OPEN, 3, 1), RelayFrame(CLOSE, 3, 0)])
        self.assertEqual(relay.events["forward_close_sent"], 1)
        transport.close.assert_called_once_with()

    def test_relay_matches_the_peer_length_prefix(self):
        registry = SdkBusinessRegistry()
        binding, = registry.issue("phone", (0,), authorized=True)
        endpoint, = parse_sdk_endpoints("PHSRC_HTTPS://fixture.invalid:443")
        hint = ForwardServerHint(b"fixture.invalid:443", b"4321", operator=b"forward2")
        with patch.object(SdkRelayPeer, "_dial"):
            relay = SdkRelayPeer(hint, endpoint, registry, Capture)
        self.addCleanup(relay.close)
        relay._feed(RelayFrame(OPEN, 0, 3).encode())
        relay.send_buffer.clear()
        opening = SdkPeerHello(binding.name).stream_frame()
        relay._feed(RelayFrame(DATA, 1, 3, opening[:8]).encode())
        self.assertIsNone(binding.connection)
        relay._feed(RelayFrame(DATA, 1, 3, opening[8:]).encode())
        self.assertIsNotNone(binding.connection)
        response, = RelayStream().feed(bytes(relay.send_buffer))
        packet, = SdkPeerStream().feed(response.body)
        self.assertEqual(packet.command, 0)
        self.assertEqual(packet.sequence, 1)

    def test_relay_can_bind_an_opening_inside_a_peer_envelope(self):
        registry = SdkBusinessRegistry()
        binding, = registry.issue("phone", (0,), authorized=True)
        endpoint, = parse_sdk_endpoints("PHSRC_HTTPS://fixture.invalid:443")
        hint = ForwardServerHint(b"fixture.invalid:443", b"4321", operator=b"forward2")
        capture = Capture()
        with patch.object(SdkRelayPeer, "_dial"):
            relay = SdkRelayPeer(hint, endpoint, registry, lambda: capture)
        self.addCleanup(relay.close)
        relay._feed(RelayFrame(OPEN, 0, 3).encode())
        relay.send_buffer.clear()
        packet = SdkPeerPacket(0, 0, SdkPeerHello(binding.name).encode(), 1)
        relay._feed(RelayFrame(DATA, 1, 3, packet.encode()).encode())
        self.assertIsNotNone(binding.connection)
        self.assertEqual(relay.channels[1].desktop.receiver.receive_sequence, 1)
        response, ack = RelayStream().feed(bytes(relay.send_buffer))
        self.assertEqual(SdkPeerPacket.decode(response.body).command, 0)
        self.assertEqual(SdkPeerPacket.decode(ack.body), packet.response())
        self.assertEqual(capture.started, 0)

    def test_relay_routes_desktop_through_a_second_virtual_channel(self):
        registry = SdkBusinessRegistry()
        binding, = registry.issue("phone", (0,), authorized=True)
        endpoint, = parse_sdk_endpoints("PHSRC_HTTPS://fixture.invalid:443")
        hint = ForwardServerHint(b"fixture.invalid:443", b"4321", operator=b"forward2")
        with patch.object(SdkRelayPeer, "_dial"):
            relay = SdkRelayPeer(hint, endpoint, registry, Capture)
        self.addCleanup(relay.close)

        ping = SdkPeerPacket(0, 3, bytes(8))
        hello = SdkPeerHello(binding.name).encode()
        relay._feed(RelayFrame(OPEN, 0, 3, ping.encode()).encode()
                    + RelayFrame(OPEN, 0, 7, hello[:9]).encode())
        responses = RelayStream().feed(bytes(relay.send_buffer))
        self.assertEqual([frame for frame in responses if frame.command == OPEN],
                         [RelayFrame(OPEN, 3, 1), RelayFrame(OPEN, 7, 2)])
        self.assertIsNone(binding.connection)
        relay._feed(RelayFrame(DATA, 2, 3, hello[9:]).encode())
        self.assertIsNone(binding.connection)
        relay._feed(RelayFrame(DATA, 2, 7, hello[9:]).encode())
        desktop = relay.channels[2].desktop
        self.assertIs(desktop.binding, binding)
        self.assertEqual(desktop.media.capture.started, 0)

        confirmation = SdkPeerPacket(0, 0, plugin_confirmation().encode(), 1)
        relay._feed(RelayFrame(DATA, 2, 7, confirmation.encode()).encode())
        self.assertTrue(relay.active)
        relay._feed(RelayFrame(CLOSE, 1, 0).encode())
        self.assertTrue(relay.active)
        self.assertFalse(binding.revoked)
        relay._feed(RelayFrame(CLOSE, 2, 0).encode())
        self.assertFalse(relay.active)
        self.assertTrue(binding.revoked)
        self.assertFalse(relay.closed)

    def test_relay_accepts_early_data_from_the_source_that_opened_the_channel(self):
        registry = SdkBusinessRegistry()
        binding, = registry.issue("phone", (0,), authorized=True)
        endpoint, = parse_sdk_endpoints("PHSRC_HTTPS://fixture.invalid:443")
        hint = ForwardServerHint(b"fixture.invalid:443", b"4321", operator=b"forward2")
        with patch.object(SdkRelayPeer, "_dial"):
            relay = SdkRelayPeer(hint, endpoint, registry, Capture)
        self.addCleanup(relay.close)
        hello = SdkPeerHello(binding.name).encode()
        relay._feed(RelayFrame(OPEN, 0, 7).encode()
                    + RelayFrame(DATA, 0, 3, hello).encode())
        self.assertIsNone(binding.connection)
        relay._feed(RelayFrame(DATA, 0, 7, hello).encode())
        desktop = relay.channels[1].desktop
        self.assertIs(desktop.binding, binding)
        self.assertEqual(desktop.media.capture.started, 0)
        self.assertEqual(relay.events["forward_data_before_open_reply"], 1)

        ping = SdkPeerPacket(0, 3, bytes(8))
        relay._feed(RelayFrame(DATA, 1, 7, ping.encode()).encode())
        confirmation = SdkPeerPacket(0, 0, plugin_confirmation().encode(), 1)
        relay._feed(RelayFrame(DATA, 0, 7, confirmation.encode()).encode())
        self.assertFalse(relay.active)
        relay._feed(RelayFrame(DATA, 1, 7, confirmation.encode()).encode())
        self.assertTrue(relay.active)

    def test_mp_route_migrates_frame_feedback_and_input_for_bound_desktop(self):
        registry = SdkBusinessRegistry()
        binding, = registry.issue("phone", (0,), authorized=True)
        endpoint, = parse_sdk_endpoints("PHSRC_HTTPS://fixture.invalid:443")
        hint = ForwardServerHint(b"fixture.invalid:443", b"4321", operator=b"forward2")
        capture = Capture()
        backend = SdkReceiverBackend(lambda: capture)
        with patch.object(SdkRelayPeer, "_dial"):
            relay = SdkRelayPeer(hint, endpoint, registry, backend.capture_factory, events=backend.events)
        self.addCleanup(relay.close)
        backend.relays[hint.route_name] = relay
        route = b"r" * 32
        sends = []
        post = b"POST /fixture PHSRC_HTTPS/1.0\r\nMultiChannelSession: " + route + b"\r\n\r\n"
        relay._feed(RelayFrame(OPEN, 0, 7, post).encode())
        self.assertIsNone(backend._join_relay(route, sends.append))
        relay._feed(RelayFrame(DATA, 0, 7, SdkPeerHello(binding.name).encode()).encode())
        relay._feed(RelayFrame(DATA, 1, 7, SdkPeerPacket(0, 0, plugin_confirmation().encode(), 1).encode()).encode())
        self.assertIsNone(backend._join_relay(b"s" * 32, sends.append))
        self.assertEqual(sends, [])
        desktop = relay.channels[1].desktop
        capture.frames.append({"codec": "h264", "width": 640, "height": 480, "keyframe": True,
                               "data": b"\0\0\0\1\x65frame"})
        self.assertTrue(desktop.pump(0))
        self.assertIn(0, desktop.media.pending)

        sock = Mock()
        sock.getsockname.return_value = ("127.0.0.1", 15152)
        direct = DirectPeer(sock, ("127.0.0.1", 4118), registry, Capture, 0, backend.clock, backend._join_relay)
        self.addCleanup(direct.close)
        direct.send_reliable = sends.append
        direct.desktop = SdkDesktopHost(registry, "direct", Capture(), direct.send_reliable,
                                       established=True, allow_route_opening=True)
        opening = SdkPeerHello(route, header_flags=b"\0\0\1").stream_frame()
        direct._feed_reliable(opening[:13])
        direct._feed_reliable(opening[13:])
        self.assertIs(direct.desktop, desktop)
        self.assertTrue(direct.shared)
        self.assertEqual(len(sends), 1)
        self.assertEqual(SdkPeerStream().feed(sends[0]), [SdkPeerPacket(0, 1, struct.pack("<I", 5))])

        # Acks from a late relay segment go back on that same channel.
        direct._feed_reliable(SdkPeerPacket(0, 1, struct.pack("<I", 1)).stream_frame())
        migrated_packets = SdkPeerStream().feed(b"".join(sends[1:]))
        self.assertEqual([packet.sequence for packet in migrated_packets], [1, 2, 3, 4, 5])
        feedback = SdkSessionData(FrameFeedback(0).message().encode()).message()
        key = SdkSessionData(DesktopMessage(None, 4, bytes.fromhex("11000000")).encode()).message()
        direct._feed_reliable(SdkPeerPacket(0, 0, key.encode(), 3).stream_frame())
        self.assertFalse(capture.input.held_keys)
        relay._feed(RelayFrame(DATA, 1, 7, SdkPeerPacket(0, 0, feedback.encode(), 2).encode()).encode())
        self.assertEqual(relay.events["forward_desktop_bound"], 1)
        self.assertFalse(desktop.media.pending)
        self.assertTrue(capture.input.held_keys)
        direct.close()
        self.assertTrue(relay.active)
        self.assertFalse(binding.revoked)
        relay._feed(RelayFrame(CLOSE, 1, 0).encode())
        self.assertFalse(capture.input.held_keys)
        self.assertTrue(binding.revoked)

    def test_combined_session_has_a_data_channel_that_never_starts_capture(self):
        registry = SdkBusinessRegistry()
        desktop, data = registry.issue("phone", (0, 4), authorized=True)
        endpoint, = parse_sdk_endpoints("PHSRC_HTTPS://fixture.invalid:443")
        hint = ForwardServerHint(b"fixture.invalid:443", b"4321", operator=b"forward2")
        capture = Capture()
        with patch.object(SdkRelayPeer, "_dial"):
            relay = SdkRelayPeer(hint, endpoint, registry, lambda: capture,
                               data_reply=lambda payload: desktop_status_reply(payload, screen_locked=lambda: True))
        self.addCleanup(relay.close)

        relay._feed(RelayFrame(OPEN, 0, 7, SdkPeerHello(data.name).encode()).encode())
        self.assertIsNone(desktop.connection)
        self.assertIsNotNone(data.connection)
        self.assertFalse(relay.active)
        self.assertEqual(relay.events["forward_data_bound"], 1)
        relay.send_buffer.clear()
        relay._feed(RelayFrame(DATA, 1, 7, SdkPeerPacket(0, 0, plugin_confirmation().encode(), 1).encode()).encode())
        self.assertEqual(capture.started, 0)
        relay.send_buffer.clear()
        status = SdkSessionData(b'{"dateTransEvent":"3001","dateTransType":"queryLockStatus"}').message()
        relay._feed(RelayFrame(DATA, 1, 7, SdkPeerPacket(0, 0, status.encode(), 2).encode()).encode())
        ack, reply = RelayStream().feed(bytes(relay.send_buffer))
        self.assertEqual(SdkPeerPacket.decode(ack.body).command, 2)
        data_reply = json.loads(SdkSessionData.decode(SdkMessage.decode(SdkPeerPacket.decode(reply.body).body)).data)
        self.assertEqual(data_reply["dateTransType"], "queryLockStatusResult")
        self.assertTrue(data_reply["dateTransMsgBody"]["isLocked"])
        self.assertFalse(relay.active)
        self.assertEqual(capture.operations, [])

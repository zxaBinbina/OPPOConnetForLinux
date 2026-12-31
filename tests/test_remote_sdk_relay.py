from pathlib import Path
import struct
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from remote_protocol import ProtocolError
from remote_sdk_binding import SdkBusinessRegistry
from remote_sdk_endpoints import parse_sdk_endpoints
from remote_sdk_handshake import plugin_confirmation
from remote_sdk_protocol import SdkPeerHello, SdkPeerPacket, SdkPeerStream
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
        self.assertIsNone(relay.desktop)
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
        self.assertEqual(relay.desktop.receiver.receive_sequence, 0)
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
        self.assertIsNone(relay.desktop)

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
        self.assertEqual(relay.desktop.receiver.receive_sequence, 1)
        response, ack = RelayStream().feed(bytes(relay.send_buffer))
        self.assertEqual(SdkPeerPacket.decode(response.body).command, 0)
        self.assertEqual(SdkPeerPacket.decode(ack.body), packet.response())
        self.assertEqual(capture.started, 0)

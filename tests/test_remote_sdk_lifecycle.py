from dataclasses import replace
from pathlib import Path
import socket
import struct
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from remote_oray_handshake import OrayHandshake
from remote_protocol import DesktopMessage, OrayPacket, ProtocolError
from remote_sdk_binding import SdkBusinessRegistry
from remote_sdk_client import SdkClientRegistration
from remote_sdk_endpoints import parse_sdk_endpoints, registration_extra_fields
from remote_sdk_handshake import PluginConnectRequest, PluginConnectResult, plugin_confirmation
from remote_sdk_host import SdkDesktopHost
from remote_sdk_protocol import (ClientListenState, ClientRegisterRequest, SdkMessage,
                                 SdkPeerHello, SdkPeerPacket, SdkPeerStream, SdkSessionData)
from remote_sdk_udp import SdkUdpControl
from test_remote_sdk_session import Capture


class LifecycleTests(unittest.TestCase):
    address = "PHSRC://fixture.invalid:4118;PHSRC_HTTPS://fixture.invalid:443"
    register_result = SdkMessage(0x060002, bytes(24), attribute=0x1040).encode()

    def setUp(self):
        self.now = 0
        self.capture = Capture()
        self.control, self.reliable, self.closed = [], [], []
        self.clock = lambda: self.now
        self.client = SdkClientRegistration(self.control.append, clock=self.clock,
                                            close_transport=lambda: self.closed.append("client"))

    def register(self, **settings):
        self.client.start({"sdk": {"login_addr": self.address, "oppo_session": "cloud-session"}},
                          listen_address="192.0.2.7", listen_port=15152, **settings)

    def issue(self, *, authorized=True):
        return self.client.issue("phone-a", (0, 13), authorized=authorized,
                                 address=self.address, license="business-license")

    def open_host(self, **settings):
        self.register(established=True)
        self.client.feed(self.register_result)
        grant = self.issue()
        return (SdkDesktopHost(self.client.registry, "connection-a", self.capture,
                               self.reliable.append, established=True, clock=self.clock,
                               close_transport=lambda: self.closed.append("host"), **settings),
                SdkPeerHello(grant["session"].encode("ascii")))

    def test_registration_accepts_fragmented_result_and_revokes_on_failed_stop(self):
        with self.assertRaises(ProtocolError):
            self.register()
        self.register(established=True)
        request = ClientRegisterRequest.decode(SdkMessage.decode(self.control[0]))
        self.assertEqual((str(request.listen_address), request.listen_port, request.sdk_build),
                         ("192.0.2.7", 15152, 32945))
        self.assertEqual(request.extra_fields, registration_extra_fields(self.address))
        self.assertEqual(self.client.feed(self.register_result[:17]), [])
        with self.assertRaises(ProtocolError):
            self.issue()
        control = SdkMessage(0x030011, b"fixture")
        self.assertEqual(self.client.feed(self.register_result[17:] + control.encode()), [control])
        with self.assertRaises(ProtocolError):
            self.issue(authorized=False)
        grant = self.issue()
        self.assertEqual(grant["license"], "business-license")
        self.assertEqual([ClientListenState.decode(SdkMessage.decode(data)).listening
                          for data in self.control[1:]], [True, True])
        hello = SdkPeerHello(grant["session"].encode("ascii"))

        def fail(_):
            raise OSError("transport lost")

        self.client.send = fail
        with self.assertRaises(OSError):
            self.client.stop_businesses()
        self.client.close()
        self.assertEqual(self.closed, ["client"])
        with self.assertRaises(ProtocolError):
            self.client.registry.bind(hello, "connection-a")

    def test_registration_timeout_closes_control_connection(self):
        self.register(established=True)
        self.now = 30
        with self.assertRaisesRegex(ProtocolError, "timed out"):
            self.client.feed(self.register_result)
        self.assertFalse(self.client.registered)
        self.assertEqual(self.closed, ["client"])

    def test_legacy_registration_retries_lost_ack_without_redelivering_request(self):
        dialing = OrayHandshake(15152, 4118, initiator=True)
        listening = OrayHandshake(4118, 15152, initiator=False, enable_kcp=False)
        opening = dialing.start()
        self.assertEqual(dialing.retry(), opening)
        reply = listening.feed(opening)
        self.assertEqual(listening.feed(opening), reply)
        proof = dialing.feed(reply)
        self.assertEqual(dialing.feed(reply), proof)
        listening.feed(proof)
        self.assertIsNone(listening.feed(proof))
        client, server = dialing.channel(), listening.channel()
        self.client.send = client.send
        self.register(established=True)
        [request] = client.flush(100)
        data, ack = server.feed(request)
        self.assertEqual(OrayPacket.decode(ack).sequence, 2)
        self.assertEqual(SdkMessage.decode(data).kind, 0x060001)
        self.assertEqual(client.flush(399), [])
        [retry] = client.flush(400)
        self.assertEqual(retry, request)
        duplicate, retry_ack = server.feed(retry)
        self.assertIsNone(duplicate)
        self.assertEqual(retry_ack, ack)
        self.assertEqual(client.feed(retry_ack), (None, None))
        self.assertEqual(client.flush(401), [])

        server.send(self.register_result)
        [response] = server.flush(401)
        data, ack = client.feed(response)
        self.client.feed(data)
        server.feed(ack)
        self.assertTrue(self.client.registered)
        self.assertEqual(server.pending_bytes, 0)

    def test_udp_control_registers_through_local_sockets(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as host, socket.socket(
                socket.AF_INET, socket.SOCK_DGRAM) as server:
            for sock in (host, server):
                sock.bind(("127.0.0.1", 0))
                sock.settimeout(1)
            host_address, server_address = host.getsockname(), server.getsockname()
            control = SdkUdpControl(host, server_address, listen_address=host_address[0])
            listener = OrayHandshake(server_address[1], host_address[1], initiator=False, enable_kcp=False)
            registration = {"sdk": {"login_addr": f"PHSRC://127.0.0.1:{server_address[1]}",
                                    "oppo_session": "loopback-session"}}
            try:
                control.start(registration, 0)
                data, source = server.recvfrom(2048)
                self.assertEqual(source, host_address)
                server.sendto(listener.feed(data), host_address)
                data, source = host.recvfrom(2048)
                self.assertEqual(control.feed(data, ("127.0.0.2", source[1]), 1), [])
                self.assertIsNone(control.channel)
                control.feed(data, source, 1)
                data, _ = server.recvfrom(2048)
                listener.feed(data)
                channel = listener.channel()
                data, _ = server.recvfrom(2048)
                payload, ack = channel.feed(data)
                request = ClientRegisterRequest.decode(SdkMessage.decode(payload))
                self.assertEqual(request.listen_port, host_address[1])
                server.sendto(ack, host_address)
                channel.send(self.register_result)
                for wire in channel.flush(1):
                    server.sendto(wire, host_address)
                for _ in range(2):
                    data, source = host.recvfrom(2048)
                    control.feed(data, source, 2)
                self.assertTrue(control.client.registered)
            finally:
                control.close()

    def test_opening_and_ordered_confirmation_gate_input_and_acknowledge(self):
        host, hello = self.open_host()
        opening = hello.stream_frame()
        host.feed_reliable(opening[:11])
        host.feed_reliable(opening[11:])
        self.assertEqual(self.capture.started, 0)
        key = bytes.fromhex("040000000400000011000000")
        sdk = SdkSessionData(key).message()
        host.feed_reliable(SdkPeerPacket(0, 0, sdk.encode(), 2).stream_frame())
        self.assertEqual(self.capture.operations, [])
        confirming = SdkPeerPacket(0, 0, plugin_confirmation().encode(), 1).stream_frame()
        self.assertEqual(host.feed_reliable(confirming), 1)
        self.assertEqual(host.feed_reliable(confirming), 0)
        self.assertEqual(self.capture.started, 1)
        packets = SdkPeerStream().feed(b"".join(self.reliable))
        messages = [SdkMessage.decode(packet.body) for packet in packets if packet.command == 0]
        result = DesktopMessage.decode(SdkSessionData.decode(messages[0]).data)
        self.assertEqual(PluginConnectResult.decode(result).status, 1)
        self.assertEqual(messages[1], plugin_confirmation())
        ack = SdkPeerPacket(0, 2, sequence=1)
        host.feed_reliable(ack.stream_frame())
        self.assertNotIn(1, host.pending)

        self.client.stop_businesses()
        with self.assertRaisesRegex(ProtocolError, "revoked"):
            host.pump()
        self.assertEqual(self.closed, ["host"])
        self.assertFalse(self.capture.input.held_keys)
        self.assertFalse(host.active)

    def test_unbound_opening_and_wrong_business_cannot_start_capture(self):
        host, _ = self.open_host()
        sound = self.client.registry.bindings[1]
        with self.assertRaisesRegex(ProtocolError, "another plugin"):
            host.feed_reliable(SdkPeerHello(sound.name).stream_frame())
        self.assertIsNone(sound.connection)
        self.assertFalse(sound.revoked)
        self.assertEqual(self.capture.started, 0)

    def test_malformed_confirmation_closes_grant_without_capture(self):
        host, hello = self.open_host()
        host.feed_reliable(hello.stream_frame())
        malformed = replace(plugin_confirmation(), body=b"")
        with self.assertRaises(ProtocolError):
            host.feed_reliable(SdkPeerPacket(0, 0, malformed.encode(), 1).stream_frame())
        self.assertEqual(self.capture.started, 0)
        self.assertFalse(host.active)
        with self.assertRaises(ProtocolError):
            self.client.registry.bind(hello, "connection-b")

    def test_route_opening_requires_the_issued_desktop_name_before_confirmation(self):
        host, hello = self.open_host(allow_route_opening=True)
        other = SdkBusinessRegistry().issue("route", (0,), authorized=True)[0]
        host.feed_reliable(SdkPeerHello(other.name).stream_frame())
        self.assertTrue(host.route_opened)
        self.assertIsNone(host.binding)
        self.assertEqual(SdkPeerStream().feed(b"".join(self.reliable)), [SdkPeerPacket(0, 1, bytes(4))])

        request = PluginConnectRequest.for_business(self.address, hello.body).message()
        wire = SdkSessionData(request.encode()).message().encode()
        host.feed_reliable(SdkPeerPacket(0, 0, wire, 1).stream_frame())
        self.assertIsNotNone(host.binding)
        self.assertEqual(self.capture.started, 0)
        host.feed_reliable(SdkPeerPacket(0, 0, plugin_confirmation().encode(), 2).stream_frame())
        self.assertTrue(host.active)

    def test_route_opening_does_not_allow_confirmation_without_a_business_name(self):
        host, _ = self.open_host(allow_route_opening=True)
        other = SdkBusinessRegistry().issue("route", (0,), authorized=True)[0]
        host.feed_reliable(SdkPeerHello(other.name).stream_frame())
        with self.assertRaises(ProtocolError):
            host.feed_reliable(SdkPeerPacket(0, 0, plugin_confirmation().encode(), 1).stream_frame())
        self.assertIsNone(host.binding)
        self.assertEqual(self.capture.started, 0)

    def test_buffered_confirmation_is_delivered_after_the_desktop_login(self):
        host, hello = self.open_host(allow_route_opening=True)
        confirmation = SdkPeerPacket(0, 0, plugin_confirmation().encode(), 2)
        host.feed_reliable(confirmation.stream_frame())
        self.assertEqual(self.capture.started, 0)
        request = PluginConnectRequest.for_business(self.address, hello.body).message()
        wire = SdkSessionData(request.encode()).message().encode()
        host.feed_reliable(SdkPeerPacket(0, 0, wire, 1).stream_frame())
        self.assertTrue(host.active)

    def test_desktop_data_prior_to_confirmation_does_not_start_or_send_input(self):
        host, hello = self.open_host()
        host.feed_reliable(hello.stream_frame())
        key = SdkSessionData(bytes.fromhex("040000000400000011000000")).message()
        host.feed_reliable(SdkPeerPacket(0, 0, key.encode(), 1).stream_frame())
        self.assertFalse(host.active)
        self.assertEqual(self.capture.started, 0)
        host.feed_reliable(SdkPeerPacket(0, 0, plugin_confirmation().encode(), 2).stream_frame())
        self.assertTrue(host.active)
        self.assertFalse(self.capture.input.held_keys)

    def test_bound_desktop_setup_starts_capture_before_periodic_confirmation(self):
        host, hello = self.open_host()
        host.feed_reliable(hello.stream_frame())
        setup = DesktopMessage(0xF2, 0x0C, bytes(4)).encode()
        host.feed_reliable(SdkPeerPacket(0, 0, SdkSessionData(setup).message().encode(), 1).stream_frame())
        self.assertTrue(host.active)
        self.assertEqual(self.capture.started, 1)
        host.feed_reliable(SdkPeerPacket(0, 0, plugin_confirmation().encode(), 2).stream_frame())
        self.assertEqual(self.capture.started, 1)

    def test_bad_unreliable_pointer_leaves_the_bound_desktop_running(self):
        host, hello = self.open_host()
        host.feed_reliable(hello.stream_frame())
        host.feed_reliable(SdkPeerPacket(0, 0, plugin_confirmation().encode(), 1).stream_frame())

        def pointer(x, y):
            message = DesktopMessage(None, 3, struct.pack("<BBBBhh", 1, 0, 0, 0, x, y))
            return SdkPeerPacket(0, 0, SdkSessionData(message.encode()).message().encode()).encode()

        self.assertEqual(host.feed_unreliable(b"incomplete"), 0)
        self.assertEqual(host.feed_unreliable(pointer(-1, 100)), 0)
        self.assertTrue(host.active)
        self.assertEqual(host.feed_unreliable(pointer(16384, 16384)), 1)
        self.assertEqual(len(self.capture.operations), 1)
        self.assertEqual(self.capture.operations[0]["type"], "motion")

    def test_unacknowledged_peer_reply_closes_active_host_and_releases_input(self):
        host, hello = self.open_host()
        host.feed_reliable(hello.stream_frame())
        host.feed_reliable(SdkPeerPacket(0, 0, plugin_confirmation().encode(), 1).stream_frame())
        key = SdkSessionData(bytes.fromhex("040000000400000011000000")).message()
        host.feed_reliable(SdkPeerPacket(0, 0, key.encode(), 2).stream_frame())
        self.assertTrue(self.capture.input.held_keys)
        self.now = 30
        with self.assertRaisesRegex(ProtocolError, "acknowledgement timed out"):
            host.pump()
        self.assertFalse(self.capture.input.held_keys)
        self.assertEqual(self.closed, ["host"])

    def test_native_endpoint_encoding_and_plugin_login_lengths(self):
        endpoints = parse_sdk_endpoints(self.address)
        self.assertEqual([endpoint.transport for endpoint in endpoints], ["udp", "tls"])
        self.assertEqual(registration_extra_fields(self.address),
                         b"host=PHSRC%3A%2F%2Ffixture%2Einvalid%3A4118%3BPHSRC%5FHTTPS%3A%2F%2Ffixture%2Einvalid%3A443;")
        for invalid in ("PHSRC://user@fixture.invalid:4118", "PHSRC://fixture.invalid:0",
                        "PHSRC://fixture.invalid:4118/path", "PHSRC://fixture.invalid:4118?"):
            with self.assertRaises(ProtocolError):
                parse_sdk_endpoints(invalid)
        name = SdkBusinessRegistry().issue("phone-a", (0,), authorized=True)[0].name
        request = PluginConnectRequest.for_business(self.address, name)
        for version in (request, replace(request, legacy=True)):
            self.assertEqual(PluginConnectRequest.decode(version.message()), version)
        result = PluginConnectResult(permission_data=b"fixture")
        self.assertEqual(PluginConnectResult.decode(result.message()), result)
        self.assertEqual(PluginConnectResult().message().encode().hex(),
                         "10000000f200000008000000020000000100000002000000")

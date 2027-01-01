"""Exercise cloud commands, SDK registration and desktop I/O over localhost."""
import errno
import ipaddress
import json
from pathlib import Path
import socket
import struct
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from remote_capture import NativeDesktopCapture
from remote_media_protocol import FrameFeedback
from remote_oray_handshake import OrayHandshake
from remote_protocol import DesktopMessage, OrayPacket
from remote_sdk_backend import SdkReceiverBackend
from remote_sdk_binding import SdkBusinessRegistry
from remote_sdk_direct import DirectPeer, UDP_SEND_BURST
from remote_sdk_endpoints import advertise_sdk_endpoints, parse_sdk_endpoints
from remote_sdk_handshake import PLUGIN_READY, plugin_confirmation
from remote_sdk_protocol import (SdkMessage, SdkPeerHello, SdkPeerPacket, SdkPeerStream,
                                 SdkSessionData, ClientRegisterRequest)
from remote_sdk_routes import ForwardServerHint
from remote_session import ReceiverSession
from test_remote_capture import FixturePaths


class BackendTests(unittest.TestCase):
    def test_closed_listener_leaves_active_peer_until_it_finishes(self):
        backend = SdkReceiverBackend(Mock())
        backend.sock = Mock()
        backend.sock.recvfrom.side_effect = BlockingIOError()
        backend.control = Mock(closed=True, failure="peer_closed")
        backend.direct = Mock(active=True, authorized=True)
        backend.request_pending = True
        backend.pump()
        self.assertTrue(backend.request_pending)
        backend.control.client.stop_businesses.assert_not_called()
        backend.direct.tick.assert_called_once()

        backend.direct.active = False
        backend.pump()
        self.assertFalse(backend.request_pending)
        backend.control.client.stop_businesses.assert_called_once()
        self.assertEqual(backend.events["sdk_control_reregister"], 1)

    def test_nonblocking_udp_backpressure_retries_the_original_datagrams(self):
        sock = Mock()
        sock.getsockname.return_value = ("127.0.0.1", 15152)
        endpoint = ("127.0.0.1", 4118)
        peer = DirectPeer(sock, endpoint, SdkBusinessRegistry(), Mock(), 0, time.monotonic, Mock())
        self.addCleanup(peer.close)
        peer.channel, peer.desktop = Mock(), Mock(closed=False)
        packets = [f"packet {index}".encode() for index in range(UDP_SEND_BURST + 2)]
        peer.channel.flush.side_effect = [packets, []]
        delivered = []

        def send(wire, destination):
            self.assertEqual(destination, endpoint)
            if wire == packets[2] and len(delivered) == 2 and sock.sendto.call_count == 3:
                raise BlockingIOError(errno.EAGAIN, "retry")
            delivered.append(wire)

        sock.sendto.side_effect = send
        peer.tick(10)
        self.assertEqual(delivered, packets[:2])
        self.assertFalse(peer.closed)
        peer.tick(20)
        self.assertEqual(delivered, packets)
        peer.channel.flush.assert_called_once_with(10)
        self.assertFalse(peer.outgoing)

    def test_direct_peer_sends_disconnect_ack_before_clearing_its_send_queue(self):
        sock = Mock()
        sock.getsockname.return_value = ("127.0.0.1", 15152)
        endpoint = ("127.0.0.1", 4118)
        peer = DirectPeer(sock, endpoint, SdkBusinessRegistry(), Mock(), 0, time.monotonic, Mock())
        goodbye = OrayPacket(5, 4118, 15152)
        ack = OrayPacket(0xFA, 15152, 4118).encode()
        channel = Mock()
        channel.inspect.return_value = goodbye
        channel.packet.return_value = ack
        peer.channel, peer.desktop = channel, Mock()
        peer.write(b"queued data")
        peer.feed(goodbye.encode(), 100)
        self.assertTrue(peer.closed)
        self.assertFalse(peer.outgoing)
        channel.packet.assert_called_once_with(0xFA)
        sock.sendto.assert_called_once_with(ack, endpoint)

    def test_tunnel_control_route_still_advertises_the_lan_address(self):
        backend = SdkReceiverBackend(Mock())
        registration = {"sdk": {"login_addr": "PHSRC://fixture.example:4118", "oppo_session": "fixture"}}
        peer = ("203.0.113.1", 4118)
        with (patch("remote_sdk_backend.socket.getaddrinfo", return_value=[(None, None, None, None, peer)]),
              patch("remote_sdk_backend.socket.socket") as route,
              patch.object(backend, "open_socket") as open_socket):
            route.return_value.__enter__.return_value.getsockname.return_value = ("198.18.0.1", 50000)
            backend.open(registration, lan_addresses=("192.168.2.2",))
        open_socket.assert_called_once_with(registration, peer, "192.168.2.2", bind_address="0.0.0.0")

    def test_forward_offer_is_acknowledged_before_tls_response(self):
        backend = SdkReceiverBackend(Mock())
        backend.endpoints = parse_sdk_endpoints("PHSRC_HTTPS://fixture.example:443")
        backend.direct = Mock(authorized=True)
        backend.control = Mock()
        hint = ForwardServerHint(b"fixture.example:443", b"12345", operator=b"forward2")
        relay = Mock(connected=False, closed=False, channel_opened=False)
        with patch("remote_sdk_backend.SdkRelayPeer", return_value=relay):
            backend._offer_relay(hint)
        backend.control.client.send.assert_called_once_with(hint.reply(connected=True).encode())
        backend._pump_relays()
        self.assertEqual(backend.events["forward_route_established"], 0)
        relay.closed, relay.failure = True, "response_eof"
        backend._pump_relays()
        self.assertEqual(backend.events["forward_failure_response_eof"], 1)
        self.assertFalse(backend.relays)
        backend.control.client.send.assert_called_once()

    def test_advertised_hostname_contains_assigned_route(self):
        self.assertEqual(advertise_sdk_endpoints("PHSRC://pc.example:4118;PHSRC_HTTPS://pc.example:443", 42),
                         "PHSRC://42.pc.example:4118/;PHSRC_HTTPS://42.pc.example:443/;UsingMultiChannel://MP;")

    def test_cloud_start_to_video_input_and_stop(self):
        with (tempfile.TemporaryDirectory() as directory,
              socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as server,
              socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as phone):
            for sock in (server, phone):
                sock.bind(("127.0.0.1", 0))
                sock.settimeout(1)
            server_address, phone_address = server.getsockname(), phone.getsockname()
            registration = {"sdk": {"login_addr": f"PHSRC://127.0.0.1:{server_address[1]}",
                                    "oppo_session": "synthetic-registration"}}
            paths = FixturePaths(directory)
            backend = SdkReceiverBackend(lambda: NativeDesktopCapture(paths))
            receiver = ReceiverSession(backend, enabled=True, remote_id="fixture-pc", registration=registration)
            backend.open_socket(registration, server_address, "127.0.0.1")
            self.addCleanup(backend.close)
            host_address = backend.sock.getsockname()
            self.assertFalse(backend.ready)

            listener = OrayHandshake(server_address[1], host_address[1], initiator=False, enable_kcp=False)
            server.sendto(listener.feed(server.recv(2048)), host_address)
            backend.pump()
            listener.feed(server.recv(2048))
            control = listener.channel()
            request, ack = control.feed(server.recv(2048))
            self.assertEqual(ClientRegisterRequest.decode(SdkMessage.decode(request)).listen_port, host_address[1])
            server.sendto(ack, host_address)
            loopback = ipaddress.IPv4Address(host_address[0]).packed
            result = struct.pack("<i4sHHI", 0, loopback, host_address[1], 1, 42) + bytes(8)
            control.send(SdkMessage(0x060002, result, attribute=0x1040).encode())
            for wire in control.flush(0):
                server.sendto(wire, host_address)
            backend.pump()
            control.feed(server.recv(2048))
            self.assertTrue(backend.ready)

            who = {"currentDevice": {"deviceId": "fixture-phone"}}
            start = receiver.command({"command": "9001", "remoteDeviceId": "fixture-pc", "body": who}, "start")
            grant = json.loads(start["body"])
            self.assertEqual(start["clientCode"], "200")
            self.assertIn("/42/;UsingMultiChannel://MP;", grant["address"])
            self.assertEqual(grant["license"], "noLicense")
            self.assertFalse(backend.active)
            backend.pump()
            state, ack = control.feed(server.recv(2048))
            self.assertEqual(SdkMessage.decode(state).kind, 0x060012)
            server.sendto(ack, host_address)
            route = struct.pack("<4sH2x", loopback, phone_address[1])
            offer = b"route-identifier" + route + route + bytes(48)
            control.send(SdkMessage(0x030011, offer, attribute=0x1040).encode())
            for wire in control.flush(1):
                server.sendto(wire, host_address)
            backend.pump()
            control.feed(server.recv(2048))
            response, ack = control.feed(server.recv(2048))
            self.assertEqual(SdkMessage.decode(response).kind, 0x030012)
            server.sendto(ack, host_address)
            self.assertEqual(phone.recv(2048)[:4], b"rtun")

            dialing = OrayHandshake(phone_address[1], host_address[1], initiator=True, enable_chacha=True)
            phone.sendto(dialing.start(), host_address)
            backend.pump()
            while (reply := phone.recv(2048)).startswith(b"rtun"):
                pass
            phone.sendto(dialing.feed(reply), host_address)
            peer = dialing.channel()
            peer.send(SdkPeerPacket(0, 1, struct.pack("<I", 0)).stream_frame())
            peer.send(SdkPeerHello(grant["session"].encode("ascii")).stream_frame())
            packets = SdkPeerStream()
            captured, sequence, confirmed = [], 0, False
            deadline = time.monotonic() + 4
            phone.setblocking(False)

            def send_sdk(message):
                nonlocal sequence
                sequence += 1
                peer.send(SdkPeerPacket(0, 0, message.encode(), sequence).stream_frame())

            while time.monotonic() < deadline:
                now = int(time.monotonic() * 1000)
                for wire in peer.flush(now):
                    phone.sendto(wire, host_address)
                backend.pump()
                while True:
                    try:
                        datagram = phone.recv(2048)
                    except BlockingIOError:
                        break
                    if datagram.startswith(b"oray"):
                        peer.feed(datagram, now)
                while (data := peer.receive()) is not None:
                    for packet in packets.feed(data):
                        if packet.command != 0:
                            continue
                        peer.send(packet.response().stream_frame())
                        sdk = SdkMessage.decode(packet.body)
                        if sdk.kind == PLUGIN_READY:
                            confirmed = True
                            continue
                        message = DesktopMessage.decode(SdkSessionData.decode(sdk).data)
                        captured.append(message.type_label)
                        if message.type_label == "01 3a":
                            self.assertEqual(message.body, struct.pack("<II", 60, 0))
                        if message.type_label == "f2 02":
                            self.assertFalse(backend.active)
                            send_sdk(plugin_confirmation())
                        if message.type_label == "01 0a":
                            send_sdk(SdkSessionData(FrameFeedback(0).message().encode()).message())
                            keydown = DesktopMessage(None, 4, bytes.fromhex("11000000"))
                            send_sdk(SdkSessionData(keydown.encode()).message())
                if paths.log.is_file() and '"pressed": true' in paths.log.read_text():
                    break
                time.sleep(.005)
            self.assertTrue(confirmed)
            self.assertTrue(backend.active)
            self.assertEqual(backend.events["direct_opening_counter"], 1)
            self.assertEqual(captured[:5], ["f2 02", "01 0c", "01 3a", "01 0a", "01 0f"])

            response = receiver.command({"command": "1002", "remoteDeviceId": "fixture-pc", "body": who}, "stop")
            self.assertEqual(response["clientCode"], "200")
            self.assertFalse(backend.active)
            self.assertFalse(backend.request_pending)
            commands = [json.loads(line) for line in paths.log.read_text().splitlines()]
            self.assertEqual([msg["pressed"] for msg in commands if msg.get("type") == "keycode"], [True, False])
            self.assertEqual(commands[-1]["action"], "shutdown")
            backend.close()

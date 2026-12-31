"""Exercise cloud commands, SDK registration and desktop I/O over localhost."""
import ipaddress
import json
from pathlib import Path
import socket
import struct
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from remote_capture import NativeDesktopCapture
from remote_media_protocol import FrameFeedback
from remote_oray_handshake import OrayHandshake
from remote_protocol import DesktopMessage
from remote_sdk_backend import SdkReceiverBackend
from remote_sdk_handshake import PLUGIN_READY, plugin_confirmation
from remote_sdk_protocol import (SdkMessage, SdkPeerHello, SdkPeerPacket, SdkPeerStream,
                                 SdkSessionData, ClientRegisterRequest)
from remote_session import ReceiverSession
from test_remote_capture import FixturePaths


class BackendTests(unittest.TestCase):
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
            start = receiver.command({"command": "1001", "remoteDeviceId": "fixture-pc", "body": who}, "start")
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
            self.assertEqual(captured[:4], ["f2 02", "01 0c", "01 0a", "01 0f"])

            response = receiver.command({"command": "1002", "remoteDeviceId": "fixture-pc", "body": who}, "stop")
            self.assertEqual(response["clientCode"], "200")
            self.assertFalse(backend.active)
            self.assertFalse(backend.request_pending)
            commands = [json.loads(line) for line in paths.log.read_text().splitlines()]
            self.assertEqual([msg["pressed"] for msg in commands if msg.get("type") == "keycode"], [True, False])
            self.assertEqual(commands[-1]["action"], "shutdown")
            backend.close()

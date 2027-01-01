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
from remote_sdk_protocol import (SESSION_DATA, ClientListenState, ClientRegisterRequest, SdkMessage,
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

    def test_listener_close_keeps_only_already_bound_businesses(self):
        self.register(established=True)
        self.client.feed(self.register_result)
        grant = self.issue()
        binding = self.client.registry.bind(SdkPeerHello(grant["session"].encode()), "attached-peer")
        self.client.close(keep_bound=True)
        self.assertFalse(self.client.registered)
        self.assertFalse(binding.revoked)
        with self.assertRaises(ProtocolError):
            self.client.registry.bind(SdkPeerHello(grant["soundSession"].encode()), "late-peer")
        with self.assertRaises(ProtocolError):
            self.issue()
        self.client.stop_businesses()
        self.assertTrue(binding.revoked)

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

    def test_pending_portal_retains_latest_configuration_but_never_replays_keys(self):
        host, hello = self.open_host()
        self.capture.begin = lambda **settings: None
        self.capture.poll_start = lambda: self.capture.start(authorized=True)
        host.feed_reliable(hello.stream_frame())
        sequence = 0
        def send(data):
            nonlocal sequence
            sequence += 1
            host.feed_reliable(SdkPeerPacket(0, 0, SdkSessionData(data).message().encode(), sequence).stream_frame())
        mode = lambda value: DesktopMessage(0xF2, 0x4A, struct.pack('<I', value)).encode()
        key = bytes.fromhex('040000000400000011000000')
        send(mode(0) + key)
        self.assertTrue(host.starting_capture)
        send(mode(1) + key)
        self.assertFalse(self.capture.operations)
        self.assertEqual(len(host.setup_controls), 1)
        for gain, x, y in ((150, 8192, 24576), (0, 16384, 16384)):
            send(DesktopMessage(0xf2, 0x4c, struct.pack('<III', gain, x, y)).encode())
        host.pump(0)
        self.assertTrue(host.active)
        self.assertTrue(self.capture.input.pointer_mode)
        self.assertEqual(self.capture.input.pointer_sensitivity, 150)
        self.assertEqual(self.capture.input.pointer_origin, (16384, 16384))
        self.assertFalse(self.capture.input.held_keys)
        self.assertFalse(host.setup_controls)
        send(key)
        self.assertEqual(self.capture.input.held_keys, {29})
        host.close()
        self.assertFalse(self.capture.input.held_keys)

    def test_fragment_crossing_portal_boundary_preserves_framing_without_replaying_input(self):
        for tail_is_control in (False, True):
            with self.subTest(control=tail_is_control):
                self.setUp()
                host, hello = self.open_host()
                self.capture.begin = lambda **settings: None
                self.capture.poll_start = lambda: self.capture.start(authorized=True)
                host.feed_reliable(hello.stream_frame())
                setup = DesktopMessage(0xF2, 0x0C, bytes(4)).encode()
                key = bytes.fromhex('040000000400000011000000')
                control = DesktopMessage(0xF2, 0x4A, struct.pack('<I', 1)).encode()
                tail = control if tail_is_control else key
                def send(data, sequence):
                    host.feed_reliable(SdkPeerPacket(0, 0, SdkSessionData(data).message().encode(), sequence).stream_frame())
                send(setup + tail[:5], 1)
                host.pump(0)
                self.assertTrue(host.active)
                self.assertTrue(host.discard_setup_tail)
                send(tail[5:] + DesktopMessage(None, 4, bytes.fromhex('41000000')).encode(), 2)
                self.assertFalse(host.discard_setup_tail)
                self.assertEqual(self.capture.input.held_keys, {30})
                self.assertEqual(bool(self.capture.input.pointer_mode), tail_is_control)
                host.close()

    def test_phone_desktop_actions_and_keyboard_use_bound_session_and_portal(self):
        host, hello = self.open_host()
        self.capture.begin = lambda **settings: None
        def finish_capture():
            geometry = self.capture.start(authorized=True)
            return {**geometry, 'screen': 0, 'screens': [[1280, 960], [1920, 1080]]}
        self.capture.poll_start = finish_capture
        self.capture.set_bitrate = lambda bitrate: self.capture.operations.append(('bitrate', bitrate))
        self.capture.release_input = lambda: self.capture.input.release()
        self.capture.system_action = lambda name: self.capture.operations.append(('power', name))
        host.feed_reliable(hello.stream_frame())
        sequence = 0
        def send(*messages):
            nonlocal sequence
            sequence += 1
            wire = b''.join(message.encode() for message in messages)
            return host.feed_reliable(SdkPeerPacket(0, 0, SdkSessionData(wire).message().encode(), sequence).stream_frame())
        def responses():
            stream = SdkPeerStream()
            for packet in stream.feed(b''.join(self.reliable)):
                if packet.command == 0:
                    message = SdkMessage.decode(packet.body)
                    if message.kind == SESSION_DATA:
                        yield DesktopMessage.decode(SdkSessionData.decode(message).data)
        control = DesktopMessage(1, 0x1c, bytes((1, 0, 0, 0)))
        auth = DesktopMessage(0xf2, 0x4d, struct.pack('<II', 23, 1))
        power = DesktopMessage(None, 6, bytes(4) + bytes((2, 0, 0, 0)), b'\x06\0\0')
        screen_list = DesktopMessage(0xf2, 0x14, b'')
        send(control, auth, power, screen_list)
        self.assertFalse(self.capture.operations)
        self.assertNotIn('f2 4d', [message.type_label for message in responses()])
        host.pump(0)
        replies = {message.type_label: message.body for message in responses()}
        self.assertEqual(replies['f2 4d'], struct.pack('<II', 23, 0))
        self.assertEqual(replies['f2 09'], b'')
        self.assertEqual(replies['f2 15'][0], 2)
        self.assertFalse(self.capture.operations)  # Pre-consent power request was discarded.
        ctrl_c = [DesktopMessage(None, 4, bytes.fromhex(raw))
                  for raw in ('a2000000', '43000000', '43000100', 'a2000100')]
        text = DesktopMessage(None, 0x1f, struct.pack('<I', 3) + '中😀'.encode('utf-16-le'))
        self.assertEqual(send(*ctrl_c, text), 5)
        self.assertEqual([op['keysym'] for op in self.capture.operations if op['type'] == 'keysym' and op['pressed']],
                         [0x01004E2D, 0x0101F600])
        self.assertFalse(self.capture.input.held_keys)
        settings = b'layer=1;encoding=3;format=1;mode=5'
        send(DesktopMessage(1, 0x1d, struct.pack('<I', len(settings)) + settings + bytes(4)))
        send(power)
        self.assertEqual(self.capture.operations[-2:], [('bitrate', 8000), ('power', 'reboot')])
        send(DesktopMessage(None, 6, power.body))  # Different top-level command flags.
        self.assertEqual(self.capture.operations.count(('power', 'reboot')), 1)
        send(DesktopMessage(1, 0x1c, bytes((0, 1, 0, 0))), power, *ctrl_c)
        self.assertEqual(self.capture.operations.count(('power', 'reboot')), 1)
        self.assertEqual(host.opening_controls['key_forwarded'], 4)
        self.assertFalse(self.capture.input.held_keys)

    def test_lock_sync_never_presses_keys_before_approval_in_view_only_or_during_switch(self):
        host, hello = self.open_host()
        self.addCleanup(host.close)
        self.capture.input.toggle_state = lambda code: False
        self.capture.begin = lambda **settings: None
        self.capture.poll_start = lambda: self.capture.start(authorized=True)
        host.feed_reliable(hello.stream_frame())
        seq = 0
        def send(event):
            nonlocal seq
            seq += 1
            msg = SdkSessionData(event.encode()).message()
            return host.feed_reliable(SdkPeerPacket(0, 0, msg.encode(), seq).stream_frame())
        lock = DesktopMessage(0xf2, 0x50, struct.pack("<I", 4))
        send(lock)
        host.pump(0)
        self.assertTrue(host.active)
        self.assertFalse(self.capture.operations)
        send(DesktopMessage(1, 0x1c, bytes([0, 1, 0, 0])))
        self.assertEqual(send(lock), 0)
        send(DesktopMessage(1, 0x1c, bytes([1, 0, 0, 0])))
        host.screen_switch_deadline = 15
        self.assertEqual(send(lock), 0)
        self.assertFalse(self.capture.operations)
        host.screen_switch_deadline = None
        self.assertEqual(send(lock), 1)
        self.assertEqual([op["keycode"] for op in self.capture.operations], [70, 70])

    def test_screen_switch_waits_for_capture_and_renegotiates_geometry(self):
        host, hello = self.open_host()
        original = self.capture.start
        self.capture.start = lambda **settings: {**original(**settings), 'screen': 0,
                                                    'screens': [[1280, 960], [1920, 1080]]}
        requests = []
        self.capture.switch_screen = lambda index: requests.append(index) is None and index == 1
        self.capture.poll_screen = lambda: None
        host.feed_reliable(hello.stream_frame())
        host.feed_reliable(SdkPeerPacket(0, 0, plugin_confirmation().encode(), 1).stream_frame())
        change = DesktopMessage(0xf2, 0x12, bytes((1, 0, 0, 0)))
        payload = SdkSessionData(change.encode()).message().encode()
        host.feed_reliable(SdkPeerPacket(0, 0, payload, 2).stream_frame())
        self.assertEqual(requests, [1])
        self.assertFalse(host.pump(0))
        self.assertEqual(host.media.geometry['screen'], 0)
        self.capture.poll_screen = lambda: (True, {**host.media.geometry, 'screen': 1, 'width': 960, 'height': 540})
        host.media.sent_frame = True
        host.media.frame_id = 42
        host.media.pending[41] = 0
        self.assertFalse(host.pump(0))
        self.assertEqual(host.media.geometry['screen'], 1)
        self.assertFalse(host.media.sent_frame or host.media.pending)
        self.assertEqual(host.media.frame_id, 42)
        self.assertEqual(host.opening_controls['screen_switched'], 1)

    def test_video_setup_is_merged_coalesced_and_applied_only_after_consent(self):
        from remote_desktop_controls import VideoProfile
        from test_remote_video import quality
        host, hello = self.open_host()
        ready, changes = [], []
        self.capture.begin = lambda **kwargs: None
        self.capture.poll_start = lambda: self.capture.start(authorized=True) if ready else None
        self.capture.set_bitrate = lambda value: self.capture.operations.append(('bitrate', value))
        self.capture.change_video = lambda profile: changes.append(profile) is None
        self.capture.poll_screen = lambda: None
        host.feed_reliable(hello.stream_frame())
        sequence = 0

        def send(*controls):
            nonlocal sequence
            sequence += 1
            body = SdkSessionData(b''.join(control.encode() for control in controls)).message().encode()
            return host.feed_reliable(SdkPeerPacket(0, 0, body, sequence).stream_frame())

        def labels():
            messages = []
            for packet in SdkPeerStream().feed(b''.join(self.reliable)):
                if packet.command == 0:
                    sdk = SdkMessage.decode(packet.body)
                    if sdk.kind == SESSION_DATA:
                        messages.append(DesktopMessage.decode(SdkSessionData.decode(sdk).data).type_label)
            return messages

        vp9 = quality('layer=1;encoding=2;format=1;mode=3')
        size = DesktopMessage(0xf2, 0x1b, struct.pack('<HHB3x', 1280, 720, 1))
        fps = DesktopMessage(1, 0x34, struct.pack('<III', 60, 1, 1))
        key = DesktopMessage(None, 4, bytes.fromhex('11000000'))
        send(vp9, size, fps, key)
        self.assertEqual(len(host.setup_controls), 3)
        self.assertFalse(host.pump(0))
        self.assertFalse(changes or self.capture.operations)
        self.assertNotIn('01 3a', labels())
        ready.append(True)
        host.pump(0)
        self.assertEqual(labels().count('01 3a'), 1)
        self.assertEqual(self.capture.operations, [('bitrate', 5000)])
        self.assertEqual(changes, [])
        self.now += .2
        host.pump(0)
        self.assertEqual(changes, [VideoProfile(60, 1280, 720, 'vp9')])
        self.assertEqual(send(key, vp9, size, fps), 0)
        self.assertFalse(self.capture.input.held_keys)
        self.capture.poll_screen = lambda: (True, {**host.media.geometry, **changes[-1].fallback().native()})
        host.pump(0)
        self.assertEqual(host.opening_controls['video_fallback'], 1)
        self.assertEqual(host.opening_controls['video_changed'], 1)
        self.assertEqual(labels().count('01 0c'), 2)
        self.assertNotIn('f2 13', labels())
        send(vp9, size, fps)
        self.now += 2
        host.pump(0)
        self.assertEqual(len(changes), 1)
        self.assertEqual(send(key), 1)
        host.close()

    def test_inflight_video_updates_are_serialized_rate_limited_and_time_out(self):
        from remote_desktop_controls import VideoProfile
        host, hello = self.open_host()
        changes = []
        self.capture.change_video = lambda profile: changes.append(profile) is None
        self.capture.poll_screen = lambda: None
        host.feed_reliable(hello.stream_frame())
        host.feed_reliable(SdkPeerPacket(0, 0, plugin_confirmation().encode(), 1).stream_frame())

        def set_fps(fps):
            host._desktop_message(DesktopMessage(1, 0x34, struct.pack('<III', fps, 1, 1)))

        set_fps(60)
        set_fps(24)
        self.now += .5
        host.pump(0)
        set_fps(15)
        self.capture.poll_screen = lambda: (True, {**host.media.geometry, **changes[-1].native()})
        host.pump(0)
        self.now += .5
        host.pump(0)
        self.assertEqual(changes, [VideoProfile(24)])
        self.now += 1
        host.pump(0)
        self.assertEqual(changes, [VideoProfile(24), VideoProfile(15)])
        self.capture.poll_screen = lambda: None
        self.now += 16
        with self.assertRaisesRegex(ProtocolError, 'timed out'):
            host.pump(0)
        self.assertTrue(host.closed)
        self.assertEqual(host.opening_failure, 'video_change_timeout')
        self.assertFalse(self.capture.input.authorized)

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

"""One bound desktop business, from the f4 opening through local capture consent.

The network owner supplies an established reliable/unreliable transport and
connection counters. This adapter owns framing, bounded peer acknowledgements,
negotiation and capture cleanup. The direct and relay socket owners provide
the transport, and the business registry validates the issued desktop name.
"""
from collections import Counter
import struct
import time

from remote_media_session import DesktopMediaSession, FrameFeedbackTimeout
from remote_desktop_controls import (CONTROL_MODE, KEY_MOUSE_AUTH, PRIVACY, QUALITY, SCREEN_LIST,
                                     SCREEN_SWITCH, VIDEO_CONTROLS, VideoProfile, desktop_video_request,
                                     desktop_power_action, keyboard_authorization_reply, max_fps_report,
                                     screen_catalog, screen_switch_result)
from remote_protocol import (KEYBOARD_MESSAGE, LOCK_STATE_MESSAGE, MAX_MESSAGE, POINTER_MESSAGE, TEXT_MESSAGE,
                             DesktopMessage, DesktopStream, ProtocolError, decode_input)
from remote_sdk_binding import SdkOpeningError
from remote_sdk_handshake import HostPluginHandshake, PLUGIN_READY, PLUGIN_READY_LEGACY, PluginConnectRequest
from remote_sdk_protocol import (SESSION_DATA, SdkMessage, SdkPeerHello, SdkPeerPacket,
                                 SdkPeerStream, SdkSessionData, SdkStream, peer_opening)
from remote_sdk_transport import SdkPeerReceiver


class SdkDesktopHost:
    def __init__(self, registry, connection, capture, send_reliable, *, close_transport=lambda: None,
                 established=False, receive_sequence=0, send_sequence=1, clock=time.monotonic,
                 handshake_timeout=30, ack_timeout=30, max_pending=128,
                 permission_data=None, capture_settings=None, allow_route_opening=False,
                 data_reply=None, file_receiver_factory=None, sound_sender_factory=None, **media_settings):
        if established is not True:
            raise ProtocolError("established SDK peer transport required")
        if (not isinstance(connection, str) or not connection or len(connection) > 256 or "\0" in connection
                or type(send_sequence) is not int or not 1 <= send_sequence <= 0xFFFFFFFF
                or type(max_pending) is not int or not 3 <= max_pending <= 128
                or any(type(value) not in (int, float) or not 0 < value <= 300
                       for value in (handshake_timeout, ack_timeout))):
            raise ProtocolError("invalid SDK desktop connection parameters")
        self.registry, self.connection = registry, connection
        self.send_reliable, self.close_transport, self.clock = send_reliable, close_transport, clock
        self.relay_send = self.direct_send = None
        self.control_send = None
        self.handshake_timeout, self.ack_timeout, self.max_pending = handshake_timeout, ack_timeout, max_pending
        self.sequence, self.pending, self.pending_bytes = send_sequence, {}, 0
        self.binding = None
        self.data_reply = data_reply
        self.file_receiver_factory = file_receiver_factory
        self.file_receiver = None
        self.sound_sender_factory = sound_sender_factory
        self.sound_sender = None
        self.allow_route_opening = allow_route_opening
        self.route_opened = False
        self.route_announced = False
        self.opening_controls = Counter()
        self.opening_failure = ""
        self.closed = False
        self.starting_capture = False
        self.deadline = self.clock() + handshake_timeout
        self.peer, self.sdk = SdkPeerStream(), SdkStream()
        self.setup = DesktopStream()
        self.setup_controls = {}
        self.discard_setup_tail = False
        self.controlling = True
        self.desktop_services = None
        self.privacy_check = None
        self.screen_switch_deadline = None
        self.receiver = SdkPeerReceiver(self._control, receive_sequence=receive_sequence)
        self.handshake = HostPluginHandshake(self._send_sdk, permission_data=permission_data)
        self.media = DesktopMediaSession(capture, self._send_desktop, clock=clock, **media_settings)
        self.capture_settings = dict(capture_settings or {})
        self.video_requested = self.video_applied = VideoProfile(
            self.capture_settings.get('fps', 30), legacy=self.media.codec_family == 'h264_legacy')
        self.video_pending = None
        self.next_video_change = 0

    @property
    def active(self):
        return not self.closed and self.media.active

    @property
    def data_bound(self):
        return self.binding is not None and self.binding.session_type == 4

    @property
    def file_bound(self):
        return self.binding is not None and self.binding.session_type == 7

    @property
    def sound_bound(self):
        return self.binding is not None and self.binding.session_type == 13

    def _check(self):
        if self.closed:
            raise ProtocolError("SDK desktop connection is closed")
        if self.binding is not None and (self.binding.revoked or self.binding.connection != self.connection):
            raise ProtocolError("SDK desktop business was revoked")
        if not (self.active or self.data_bound or self.file_bound or self.sound_bound) and self.clock() >= self.deadline:
            self.opening_failure = "capture_timeout" if self.starting_capture else "desktop_setup_timeout"
            raise ProtocolError("SDK desktop startup timed out")
        if any(self.clock() - started >= self.ack_timeout for _, started in self.pending.values()):
            self.opening_failure = "peer_ack_timeout"
            raise ProtocolError("SDK peer acknowledgement timed out")
        if self.screen_switch_deadline is not None and self.clock() >= self.screen_switch_deadline:
            self.opening_failure = 'video_change_timeout' if self.video_pending else 'screen_switch_timeout'
            raise ProtocolError('desktop stream change timed out')

    def _control(self, packet):
        (self.control_send or self.send_reliable)(packet.stream_frame())

    def _counter(self):
        return SdkPeerPacket(0, 1, struct.pack("<I", self.sequence - 1)).stream_frame()

    def announce_route(self):
        if not self.route_announced:
            (self.control_send or self.send_reliable)(self._counter())
            self.route_announced = True

    def attach_direct(self, send):
        if self.closed or self.binding is None or self.binding.revoked or self.direct_send is not None:
            return False
        send(self._counter())
        self.relay_send = self.send_reliable
        self.direct_send = send
        return True

    def _switch_route(self, send):
        if send is self.send_reliable:
            return
        self.send_reliable = send
        try:
            for wire, _ in self.pending.values():
                send(wire)
        except (OSError, ProtocolError):
            self.close()
            raise

    def detach_relay(self):
        if self.closed or self.direct_send is None or self.binding.revoked:
            self.close()
            return
        self.relay_send = None
        try:
            self._switch_route(self.direct_send)
        except (OSError, ProtocolError):
            pass

    def detach_direct(self):
        self.direct_send = None
        if self.closed or self.relay_send is None or self.binding.revoked:
            self.close()
            return
        try:
            self._switch_route(self.relay_send)
        except (OSError, ProtocolError):
            pass
        self.relay_send = None

    def _send_sdk(self, message):
        data = message.encode()
        if (self.sequence > 0xFFFFFFFF or len(self.pending) >= self.max_pending
                or self.pending_bytes + len(data) + 16 > MAX_MESSAGE):
            raise ProtocolError("SDK peer send window exhausted")
        sequence, self.sequence = self.sequence, self.sequence + 1
        wire = SdkPeerPacket(0, 0, data, sequence).stream_frame()
        self.pending[sequence] = wire, self.clock()
        self.pending_bytes += len(wire)
        self.send_reliable(wire)

    def _send_desktop(self, data):
        self._send_sdk(SdkSessionData(data).message())

    def send_data(self, data):
        self._check()
        if not self.data_bound:
            raise ProtocolError("DataTrans session required")
        self._send_sdk(SdkSessionData(data).message())

    def _start_capture(self):
        if self.active or self.starting_capture:
            return
        self.opening_failure = "capture_start"
        if hasattr(self.media.capture, "begin"):
            self.media.capture.begin(authorized=True, **self.capture_settings)
            self.starting_capture = True
            self.deadline = self.clock() + self.handshake_timeout
        else:
            self.media.start(authorized=True, **self.capture_settings)
            self._finish_setup()
        self.opening_controls["capture_requested"] += 1

    @staticmethod
    def _input_configuration(message):
        tag = (message.group, message.kind)
        if tag in CONTROL_MODE and len(message.body) == 4 and message.body[:2] in (b'\x01\0', b'\0\x01'):
            return message
        if tag == KEY_MOUSE_AUTH and len(message.body) == 8:
            return message
        if tag in VIDEO_CONTROLS and desktop_video_request(message) is not None:
            return message
        if tag == SCREEN_LIST and not message.body:
            return message
        if tag in PRIVACY and tag != (0xF2, 0x0C) and not message.body:
            return message
        # A lock LED sync can generate key presses. Never queue it before consent.
        if message.group == 0xF2 and message.kind in (0x4A, 0x4C):
            decode_input(message)  # Validate the recovered DWORD before retaining it.
            length = 12 if message.kind == 0x4C else 4
            return DesktopMessage(message.group, message.kind, message.body[:length])
        return None

    def _remember_setup(self, messages):
        for message in messages:
            control = self._input_configuration(message)
            if control is not None:
                # Keep the latest value of each supported configuration, never queued input events.
                tag = control.group, control.kind
                key = 'quality' if tag in QUALITY else 'control' if tag in CONTROL_MODE else tag
                if tag == (0xF2, 0x4C) and control.body[:4] == bytes(4) and key in self.setup_controls:
                    # Zero means keep the previous sensitivity, not reset it.
                    control = DesktopMessage(control.group, control.kind,
                                             self.setup_controls[key].body[:4] + control.body[4:])
                self.setup_controls[key] = control

    def _finish_setup(self):
        self.discard_setup_tail = self.setup.has_pending
        mode = self.setup_controls.pop('control', None)
        if mode is not None:
            self._desktop_message(mode)
        for control in self.setup_controls.values():
            self._desktop_message(control)
        self.setup_controls.clear()
        if hasattr(self.media.capture, 'change_video'):
            self._send_desktop(max_fps_report().encode())

    def _video_request(self, message):
        parsed = desktop_video_request(message, self.video_requested)
        if parsed is None:
            return
        requested, bitrate = parsed
        if bitrate is not None and hasattr(self.media.capture, 'set_bitrate'):
            self.media.capture.set_bitrate(bitrate)
            self.opening_controls['quality_changed'] += 1
        if requested != self.video_requested and hasattr(self.media.capture, 'change_video'):
            # The controller can send resolution, codec and FPS separately.
            # Coalesce a burst and limit expensive pipeline restarts.
            if self.video_requested == self.video_applied:
                self.next_video_change = max(self.next_video_change, self.clock() + .12)
            self.video_requested = requested

    def _begin_video_change(self):
        if self.video_requested == self.video_applied or self.clock() < self.next_video_change:
            return False
        self.opening_failure = 'video_change'
        if not self.media.capture.change_video(self.video_requested):
            raise ProtocolError('native capture rejected desktop stream change')
        self.video_pending = self.video_requested
        self.screen_switch_deadline = self.clock() + 15
        if self.desktop_services:
            self.desktop_services.set_control(False)
        return True

    def _privacy_reply(self, kind, enabled):
        self._send_desktop(DesktopMessage(1, kind, struct.pack('<I', int(bool(enabled)))).encode())

    def _privacy_updates(self):
        service = self.desktop_services
        privacy = service.privacy if service else None
        if self.privacy_check is not None and (
                service and (not privacy or privacy.supported is not None)
                or self.clock() >= self.privacy_check):
            self.privacy_check = None
            self._privacy_reply(0x33, privacy and privacy.supported and self.controlling)
            return
        if privacy:
            value = privacy.pop('desktop')
            if value is not None:
                self._privacy_reply(0x32, value)

    def _desktop_message(self, message):
        tag = (message.group, message.kind)
        if message.group == 7:
            if self.active and self.controlling and self.screen_switch_deadline is None and self.desktop_services:
                self.desktop_services.receive(message)
            return 0
        if tag in CONTROL_MODE:
            if len(message.body) == 4 and message.body[:2] in (b'\x01\0', b'\0\x01'):
                self.controlling = bool(message.body[0])
                if self.desktop_services:
                    self.desktop_services.set_control(self.controlling and self.screen_switch_deadline is None)
                if not self.controlling and self.screen_switch_deadline is None and hasattr(self.media.capture, 'release_input'):
                    self.media.capture.release_input()
                self._send_desktop(DesktopMessage(0xF2, 0x09 if self.controlling else 0x0A, b'').encode())
            return 0
        if tag == KEY_MOUSE_AUTH:
            reply = keyboard_authorization_reply(message)
            if reply is not None and self.controlling:
                self._send_desktop(reply.encode())
                self.opening_controls['keyboard_authorized'] += 1
            return 0
        if tag in VIDEO_CONTROLS:
            self._video_request(message)
            return 0
        if tag in PRIVACY:
            service = self.desktop_services
            if message.kind == 0x0E and not message.body:
                if self.privacy_check is None:
                    self.privacy_check = self.clock() + 1
                self._privacy_updates()
            elif message.kind == 0x0D and not message.body:
                self._privacy_reply(0x32, service and service.privacy and service.privacy.active)
            elif message.kind == 0x0C and message.body in (bytes(4), struct.pack('<I', 1)):
                enabled = bool(message.body[0])
                if (not service or enabled and (not self.controlling or self.screen_switch_deadline is not None)
                        or not service.request_privacy(enabled, 'desktop')):
                    self._privacy_reply(0x32, False)
            return 0
        if tag == SCREEN_LIST and not message.body:
            geometry = self.media.geometry
            screens = geometry.get('screens', [[geometry['width'], geometry['height']]])
            self._send_desktop(screen_catalog(screens).encode())
            return 0
        if tag == SCREEN_SWITCH and len(message.body) == 4:
            index = message.body[0]
            if self.screen_switch_deadline is None and index == self.media.geometry.get('screen', 0):
                self._send_desktop(screen_switch_result(True).encode())
            elif (self.screen_switch_deadline is None and self.controlling
                  and hasattr(self.media.capture, 'switch_screen') and self.media.capture.switch_screen(index)):
                self.screen_switch_deadline = self.clock() + 15
                if self.desktop_services:
                    self.desktop_services.set_control(False)
            else:
                self._send_desktop(screen_switch_result(False).encode())
            return 0
        action = desktop_power_action(message)
        if action is not None:
            if self.controlling and self.screen_switch_deadline is None and hasattr(self.media.capture, 'system_action'):
                self.media.capture.system_action(action)
                self.opening_controls['power_requested'] += 1
            return 0
        input_kind = None
        if message.group is None:
            input_kind = {KEYBOARD_MESSAGE: 'key', TEXT_MESSAGE: 'text', POINTER_MESSAGE: 'pointer'}.get(message.kind)
        elif tag == (0xF2, LOCK_STATE_MESSAGE):
            input_kind = 'lock_state'
        if input_kind is not None:
            self.opening_controls[input_kind + '_received'] += 1
            if not self.controlling or self.screen_switch_deadline is not None:
                return 0
        handled = self.media.feed_message(message)
        if input_kind is not None and handled:
            self.opening_controls[input_kind + '_forwarded'] += 1
        return handled

    def _feed_desktop(self, data):
        handled = 0
        for message in self.setup.feed(data):
            if self.discard_setup_tail:
                self.discard_setup_tail = False
                # A message begun before Portal consent must not become a key
                # press just because its final fragment arrived afterwards.
                message = self._input_configuration(message)
                if message is None:
                    continue
            handled += self._desktop_message(message)
        return handled

    def _message(self, message):
        if message.kind in (PLUGIN_READY, PLUGIN_READY_LEGACY):
            self.opening_failure = "plugin_confirmation"
            if self.handshake.accept(message):
                self.opening_controls["plugin_confirmed"] += 1
                if not (self.data_bound or self.file_bound or self.sound_bound):
                    self._start_capture()
            return 0
        if self.sound_bound:
            if message.kind == SESSION_DATA:
                self.opening_failure = 'sound_message'
                self.opening_controls['sound_data_received'] += 1
                was_running = self.sound_sender.running
                for response in self.sound_sender.feed(SdkSessionData.decode(message).data):
                    self._send_desktop(response)
                if was_running != self.sound_sender.running:
                    event = 'sound_started' if self.sound_sender.running else 'sound_stopped'
                    self.opening_controls[event] += 1
            return 0
        if self.file_bound:
            if message.kind == SESSION_DATA:
                self.opening_failure = 'file_message'
                self.opening_controls['file_data_received'] += 1
                from_before = self.file_receiver.completed
                for response in self.file_receiver.feed(SdkSessionData.decode(message).data):
                    self._send_desktop(response)
                self.opening_controls['files_received'] += self.file_receiver.completed - from_before
            return 0
        if self.data_bound:
            if message.kind == SESSION_DATA:
                response = self.data_reply(SdkSessionData.decode(message).data)
                if response is not None:
                    self._send_sdk(SdkSessionData(response).message())
            return 0
        if self.starting_capture:
            if message.kind == SESSION_DATA:
                self._remember_setup(self.setup.feed(SdkSessionData.decode(message).data))
            return 0
        if not self.active:
            if message.kind == SESSION_DATA and self.handshake.state == "waiting":
                # Android sends desktop setup before the periodic SDK
                # keepalive. Input is never forwarded while Portal is pending.
                data = SdkSessionData.decode(message).data
                messages = self.setup.feed(data)
                self._remember_setup(messages)
                self.opening_controls["desktop_before_confirmation"] += 1
                if any(item.group in (0x01, 0xF2) for item in messages):
                    self._start_capture()
                return 0
            self.opening_failure = "plugin_message_before_confirmation"
            raise ProtocolError("SDK plugin confirmation required before desktop data")
        if message.kind == SESSION_DATA:
            had_feedback = self.media.received_feedback
            handled = self._feed_desktop(SdkSessionData.decode(message).data)
            if not had_feedback and self.media.received_feedback:
                self.opening_controls["first_frame_feedback"] += 1
            return handled
        return 0

    def _bind_opening(self, hello):
        self.opening_failure = "peer_business_unbound"
        types = [0]
        if self.data_reply is not None:
            types.append(4)
        if self.file_receiver_factory is not None:
            types.append(7)
        if self.sound_sender_factory is not None:
            types.append(13)
        try:
            self.binding = self.registry.bind(hello, self.connection, session_type=tuple(types))
        except SdkOpeningError as error:
            self.opening_failure = error.reason
            raise
        self.deadline = self.clock() + self.handshake_timeout
        if self.file_bound:
            self.file_receiver = self.file_receiver_factory()
        if self.sound_bound:
            self.sound_sender = self.sound_sender_factory()
        self.handshake.begin(bound=True)
        self.opening_failure = ""

    def _open_route(self, hello):
        try:
            self._bind_opening(hello)
        except SdkOpeningError as error:
            if (not self.allow_route_opening or self.route_opened
                    or error.reason not in ("peer_route_opening", "peer_business_name_mismatch")):
                raise
            # The mobile SDK sends a separate name for the multi-channel
            # transport. Continue the transport exchange without binding it.
            self.route_opened = True
            self.opening_controls["route"] += 1
            self.opening_failure = ""
            self.announce_route()

    def _before_binding(self, body):
        self.opening_failure = "peer_data_before_open"
        if len(body) > 8192:
            raise ProtocolError("SDK desktop opening exceeds its size limit")
        # The desktop connect request may be wrapped as SDK business data.
        if len(body) >= 20 and int.from_bytes(body[8:12], "little") == len(body):
            body = SdkSessionData.decode(SdkMessage.decode(body)).data
        request = PluginConnectRequest.decode(DesktopMessage.decode(body))
        names = [line[8:] for line in request.credential.splitlines() if line.startswith(b"Session:")]
        if len(names) != 1:
            raise ProtocolError("SDK desktop request requires one issued session name")
        self._bind_opening(SdkPeerHello(names[0]))

    def _deliver_peer_data(self, bodies):
        handled = 0
        for body in bodies:
            if self.binding is None:
                self._before_binding(body)
            else:
                self.opening_failure = "business_stream_format_" + self.binding.plugin
                for message in self.sdk.feed(body):
                    handled += self._message(message)
        return handled

    def _before_opening(self, packet):
        # A route can exchange counters and keepalives before the desktop
        # name arrives. These packets cannot advance the SDK data sequence.
        if packet.command == 0:
            self.opening_controls["data"] += 1
            self.opening_failure = "peer_data_before_open"
            body = packet.body
            if (opening := peer_opening(packet)) is not None:
                self._open_route(opening)
                return self._deliver_peer_data(self.receiver.accept(packet)[1:])
            if not self.allow_route_opening or len(body) > 8192:
                raise ProtocolError("SDK peer data arrived before the opening")
            return self._deliver_peer_data(self.receiver.accept(packet))
        if self.opening_controls.total() >= 128:
            self.opening_failure = "peer_opening_control_limit"
            raise ProtocolError("SDK peer control limit exceeded")
        self.opening_failure = "peer_opening_control_format"
        if packet.command == 1 and packet.sequence == 0 and len(packet.body) == 4 and not packet.padding:
            self.announce_route()
            self.opening_controls["counter"] += 1
        elif packet.command in (3, 4) and len(packet.body) in (8, 16):
            if packet.command == 3 and self.allow_route_opening:
                self.announce_route()
            self.opening_controls["ping" if packet.command == 3 else "pong"] += 1
        elif self.route_opened and packet.command == 2 and not packet.body:
            self.opening_controls["ack"] += 1
        else:
            raise ProtocolError("invalid SDK peer message before opening")
        self.receiver.accept(packet)
        self.opening_failure = ""
        return 0

    def feed_reliable(self, data):
        try:
            self._check()
            self.opening_failure = "peer_stream_format"
            packets = self.peer.feed(data)
            return sum(self.feed_packet(packet, reply=self.relay_send) for packet in packets)
        except Exception:
            self.close()
            raise

    def feed_packet(self, packet, *, reply=None):
        self.control_send = reply
        try:
            self._check()
            if isinstance(packet, SdkPeerHello):
                if self.binding is not None:
                    self.opening_failure = "peer_duplicate_opening"
                    raise ProtocolError("duplicate SDK desktop opening")
                self._open_route(packet)
                return 0
            if self.binding is None:
                return self._before_opening(packet)
            self.opening_failure = "peer_bound_packet"
            bodies = self.receiver.accept(packet)
            if packet.command == 1 and reply is not None and reply in (self.direct_send, self.relay_send):
                self._switch_route(reply)
            if packet.command == 2 and packet.sequence in self.pending:
                wire, _ = self.pending.pop(packet.sequence)
                self.pending_bytes -= len(wire)
            handled = self._deliver_peer_data(bodies)
            self.opening_failure = ""
            return handled
        except Exception:
            self.close()
            raise
        finally:
            self.control_send = None

    def feed_unreliable(self, data):
        try:
            self._check()
            if not self.active or self.binding is None:
                return 0
            try:
                packet = SdkPeerPacket.decode(data)
                if packet.command != 0 or packet.sequence:
                    return 0
                message = SdkMessage.decode(packet.body)
                if message.kind != SESSION_DATA:
                    return 0
                desktop = DesktopMessage.decode(SdkSessionData.decode(message).data)
                if (desktop.group, desktop.kind) != (None, POINTER_MESSAGE):
                    return 0
                decode_input(desktop)
            except ProtocolError:
                self.opening_controls["unreliable_rejected"] += 1
                return 0
            self.opening_failure = "unreliable_input_dispatch"
            handled = self._desktop_message(desktop)
            self.opening_failure = ""
            if handled and not self.opening_controls["first_unreliable_pointer"]:
                self.opening_controls["first_unreliable_pointer"] += 1
            return handled
        except Exception:
            self.close()
            raise

    def pump(self, timeout=.1):
        try:
            self._check()
            if self.file_bound:
                if len(self.pending) < self.max_pending - 2:
                    response = self.file_receiver.resume_pending()
                    if response is not None:
                        self._send_desktop(response)
                        return True
                sender = self.file_receiver.sender
                if sender is None:
                    return False
                budget = max(0, min(16, self.max_pending - 2) - len(self.pending))
                sent = False
                for packet in sender.pump(budget):
                    self._send_desktop(packet)
                    sent = True
                return sent
            if self.sound_bound:
                self.opening_failure = 'sound_capture'
                # Keep audio latency bounded when the peer stops acknowledging.
                budget = max(0, min(12, self.max_pending - 2) - len(self.pending))
                sent = False
                for packet in self.sound_sender.pump(budget):
                    self._send_desktop(packet)
                    sent = True
                self.opening_failure = ''
                return sent
            if self.starting_capture:
                self.opening_failure = "capture_start"
                geometry = self.media.capture.poll_start()
                self.opening_failure = ""
                if geometry is None:
                    return False
                self.media.activate(geometry)
                self._finish_setup()
                self.starting_capture = False
            if not self.active or len(self.pending) > self.max_pending - 2:
                return False
            if len(self.pending) < self.max_pending - 2:
                self._privacy_updates()
            if self.screen_switch_deadline is not None:
                result = self.media.capture.poll_screen()
                if result is None:
                    return False
                success, geometry = result
                self.screen_switch_deadline = None
                if self.video_pending:
                    if not success:
                        raise ProtocolError('native desktop stream change failed')
                    target, self.video_pending = self.video_pending, None
                    if any(geometry.get(k) != v for k, v in target.native().items()):
                        if any(geometry.get(k) != v for k, v in target.fallback().native().items()):
                            raise ProtocolError('unrequested native desktop profile')
                        self.opening_controls['video_fallback'] += 1
                    # Keep the requested and actual profile separate. A missing
                    # plugin must not cause repeated restarts on identical requests.
                    self.video_applied = target
                    self.next_video_change = self.clock() + 1
                    self.media.change_screen(geometry, legacy=target.legacy)
                    self.opening_controls['video_changed'] += 1
                    self.opening_failure = ''
                    return False
                self._send_desktop(screen_switch_result(success).encode())
                if not success:
                    self.opening_failure = 'screen_switch_failed'
                    raise ProtocolError('authorized screen could not be opened')
                self.media.change_screen(geometry)
                self.opening_controls['screen_switched'] += 1
                return False
            if self._begin_video_change():
                return False
            if (self.desktop_services and self.controlling and self.screen_switch_deadline is None
                    and self.desktop_services.status() is False and len(self.pending) < self.max_pending - 2):
                item = self.desktop_services.protocol.pop()
                if item is not None:
                    self._send_desktop(item.encode())
            self.opening_failure = "media_pump"
            had_frame = self.media.sent_frame
            sent = self.media.pump(timeout)
            self.opening_failure = ""
            if sent and not had_frame:
                self.opening_controls["first_frame_sent"] += 1
            return sent
        except FrameFeedbackTimeout:
            self.opening_failure = "frame_feedback_timeout"
            self.close()
            raise
        except Exception:
            reason = getattr(self.media.capture, 'failure_reason', '')
            if reason and self.opening_failure in ('capture_start', 'media_pump'):
                self.opening_failure = reason
            self.close()
            raise

    def close(self):
        if self.closed:
            return
        self.closed = True
        if self.desktop_services:
            self.desktop_services.set_control(False)
            self.desktop_services = None
        # A failed candidate must not revoke another already bound business.
        if self.binding is not None:
            self.binding.revoke()
        try:
            if self.sound_sender is not None:
                self.sound_sender.close()
            if self.media.active or self.starting_capture:
                self.media.close()
            if self.file_receiver is not None:
                self.file_receiver.close()
        finally:
            self.starting_capture = False
            self.handshake.close()
            self.relay_send = self.direct_send = None
            self.pending.clear()
            self.pending_bytes = 0
            self.peer, self.sdk = SdkPeerStream(), SdkStream()
            self.setup = DesktopStream()
            self.setup_controls.clear()
            self.discard_setup_tail = False
            self.close_transport()

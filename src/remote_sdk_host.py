"""One bound desktop business, from the f4 opening through plugin confirmation.

The network owner supplies an established reliable/unreliable transport and
connection counters. This adapter owns framing, bounded peer acknowledgements,
negotiation and capture cleanup. The direct and relay socket owners provide
the transport, and the business registry validates the issued desktop name.
"""
from collections import Counter
import struct
import time

from remote_media_session import DesktopMediaSession
from remote_protocol import MAX_MESSAGE, DesktopMessage, ProtocolError
from remote_sdk_binding import SdkOpeningError
from remote_sdk_handshake import HostPluginHandshake, PLUGIN_READY, PLUGIN_READY_LEGACY, PluginConnectRequest
from remote_sdk_protocol import (SESSION_DATA, SdkMessage, SdkPeerHello, SdkPeerPacket,
                                 SdkPeerStream, SdkSessionData, SdkStream)
from remote_sdk_transport import SdkPeerReceiver


class SdkDesktopHost:
    def __init__(self, registry, connection, capture, send_reliable, *, close_transport=lambda: None,
                 established=False, receive_sequence=0, send_sequence=1, clock=time.monotonic,
                 handshake_timeout=30, ack_timeout=30, max_pending=128,
                 permission_data=None, capture_settings=None, allow_route_opening=False, **media_settings):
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
        self.handshake_timeout, self.ack_timeout, self.max_pending = handshake_timeout, ack_timeout, max_pending
        self.sequence, self.pending, self.pending_bytes = send_sequence, {}, 0
        self.binding = None
        self.allow_route_opening = allow_route_opening
        self.route_opened = False
        self.route_announced = False
        self.opening_controls = Counter()
        self.opening_failure = ""
        self.closed = False
        self.starting_capture = False
        self.deadline = self.clock() + handshake_timeout
        self.peer, self.sdk = SdkPeerStream(), SdkStream()
        self.receiver = SdkPeerReceiver(self._control, receive_sequence=receive_sequence)
        self.handshake = HostPluginHandshake(self._send_sdk, permission_data=permission_data)
        self.media = DesktopMediaSession(capture, self._send_desktop, clock=clock, **media_settings)
        self.capture_settings = dict(capture_settings or {})

    @property
    def active(self):
        return not self.closed and self.media.active

    def _check(self):
        if self.closed:
            raise ProtocolError("SDK desktop connection is closed")
        if self.binding is not None and (self.binding.revoked or self.binding.connection != self.connection):
            raise ProtocolError("SDK desktop business was revoked")
        if not self.active and self.clock() >= self.deadline:
            raise ProtocolError("SDK desktop plugin handshake timed out")
        if any(self.clock() - started >= self.ack_timeout for _, started in self.pending.values()):
            raise ProtocolError("SDK peer acknowledgement timed out")

    def _control(self, packet):
        self.send_reliable(packet.stream_frame())

    def announce_route(self):
        if not self.route_announced:
            self._control(SdkPeerPacket(0, 1, struct.pack("<I", self.sequence - 1)))
            self.route_announced = True

    def _send_sdk(self, message):
        data = message.encode()
        if (self.sequence > 0xFFFFFFFF or len(self.pending) >= self.max_pending
                or self.pending_bytes + len(data) > MAX_MESSAGE):
            raise ProtocolError("SDK peer send window exhausted")
        sequence, self.sequence = self.sequence, self.sequence + 1
        wire = SdkPeerPacket(0, 0, data, sequence).stream_frame()
        self.pending[sequence] = len(data), self.clock()
        self.pending_bytes += len(data)
        self.send_reliable(wire)

    def _send_desktop(self, data):
        self._send_sdk(SdkSessionData(data).message())

    def _message(self, message):
        if message.kind in (PLUGIN_READY, PLUGIN_READY_LEGACY):
            if self.handshake.accept(message):
                if hasattr(self.media.capture, "begin"):
                    self.media.capture.begin(authorized=True, **self.capture_settings)
                    self.starting_capture = True
                    self.deadline = self.clock() + self.handshake_timeout
                else:
                    self.media.start(authorized=True, **self.capture_settings)
            return 0
        if self.starting_capture:
            return 0
        if not self.active:
            raise ProtocolError("SDK plugin confirmation required before desktop data")
        if message.kind == SESSION_DATA:
            return self.media.feed(SdkSessionData.decode(message).data)
        return 0

    def _bind_opening(self, hello):
        self.opening_failure = "peer_business_unbound"
        try:
            self.binding = self.registry.bind(hello, self.connection, session_type=0)
        except SdkOpeningError as error:
            self.opening_failure = error.reason
            raise
        self.deadline = self.clock() + self.handshake_timeout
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

    def _before_opening(self, packet):
        # A route can exchange counters and keepalives before the desktop
        # name arrives. These packets cannot advance the SDK data sequence.
        if packet.command == 0:
            self.opening_controls["data"] += 1
            self.opening_failure = "peer_data_before_open"
            body = packet.body
            if len(body) == 52 and body[:4] == struct.pack("<I", 48):
                body = body[4:]
            if len(body) == 48 and body[4] == 0xF4 and packet.sequence in (0, 1):
                self._open_route(SdkPeerHello.decode(body))
                self.receiver.accept(packet)
                return
            if not self.allow_route_opening or len(body) > 8192:
                raise ProtocolError("SDK peer data arrived before the opening")
            for ordered in self.receiver.accept(packet):
                self._before_binding(ordered)
            return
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

    def feed_reliable(self, data):
        try:
            self._check()
            handled = 0
            for packet in self.peer.feed(data):
                if isinstance(packet, SdkPeerHello):
                    if self.binding is not None:
                        raise ProtocolError("duplicate SDK desktop opening")
                    self._open_route(packet)
                    continue
                if self.binding is None:
                    self._before_opening(packet)
                    continue
                bodies = self.receiver.accept(packet)
                if packet.command == 2 and packet.sequence in self.pending:
                    length, _ = self.pending.pop(packet.sequence)
                    self.pending_bytes -= length
                for body in bodies:
                    for message in self.sdk.feed(body):
                        handled += self._message(message)
            return handled
        except Exception:
            self.close()
            raise

    def feed_unreliable(self, data):
        try:
            self._check()
            if self.starting_capture:
                return 0
            if not self.active or self.binding is None:
                raise ProtocolError("confirmed SDK desktop business required for unreliable data")
            packet = SdkPeerPacket.decode(data)
            if packet.command != 0 or packet.sequence:
                raise ProtocolError("atomic SDK peer data required on unreliable transport")
            message = SdkMessage.decode(packet.body)
            if message.kind != SESSION_DATA:
                return 0
            desktop = DesktopMessage.decode(SdkSessionData.decode(message).data)
            return self.media.feed_message(desktop)
        except Exception:
            self.close()
            raise

    def pump(self, timeout=.1):
        try:
            self._check()
            if self.starting_capture:
                geometry = self.media.capture.poll_start()
                if geometry is None:
                    return False
                self.media.activate(geometry)
                self.starting_capture = False
            if not self.active or len(self.pending) > self.max_pending - 2:
                return False
            return self.media.pump(timeout)
        except Exception:
            self.close()
            raise

    def close(self):
        if self.closed:
            return
        self.closed = True
        # A failed candidate must not revoke another already bound business.
        if self.binding is not None:
            self.binding.revoke()
        try:
            if self.media.active or self.starting_capture:
                self.media.close()
        finally:
            self.starting_capture = False
            self.handshake.close()
            self.pending.clear()
            self.pending_bytes = 0
            self.peer, self.sdk = SdkPeerStream(), SdkStream()
            self.close_transport()

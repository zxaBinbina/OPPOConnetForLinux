"""One bound desktop business, from the f4 opening through plugin confirmation.

The network owner supplies an established reliable/unreliable transport and
connection counters. This adapter owns framing, bounded peer acknowledgements,
negotiation and capture cleanup, but does not open a socket or authorize an
unissued name. A production socket owner is still required.
"""
import time

from remote_media_session import DesktopMediaSession
from remote_protocol import MAX_MESSAGE, DesktopMessage, ProtocolError
from remote_sdk_handshake import HostPluginHandshake, PLUGIN_READY, PLUGIN_READY_LEGACY
from remote_sdk_protocol import (SESSION_DATA, SdkMessage, SdkPeerHello, SdkPeerPacket,
                                 SdkPeerStream, SdkSessionData, SdkStream)
from remote_sdk_transport import SdkPeerReceiver


class SdkDesktopHost:
    def __init__(self, registry, connection, capture, send_reliable, *, close_transport=lambda: None,
                 established=False, receive_sequence=0, send_sequence=1, clock=time.monotonic,
                 handshake_timeout=30, ack_timeout=30, max_pending=128,
                 permission_data=None, capture_settings=None, **media_settings):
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

    def feed_reliable(self, data):
        try:
            self._check()
            handled = 0
            for packet in self.peer.feed(data):
                if isinstance(packet, SdkPeerHello):
                    if self.binding is not None:
                        raise ProtocolError("duplicate SDK desktop opening")
                    self.binding = self.registry.bind(packet, self.connection, session_type=0)
                    self.deadline = self.clock() + self.handshake_timeout
                    self.handshake.begin(bound=True)
                    continue
                if self.binding is None:
                    raise ProtocolError("issued SDK desktop opening required before peer traffic")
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

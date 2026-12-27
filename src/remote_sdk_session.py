"""Desktop business framing for a separately authorized and bound SDK stream.

This adapter does not log in, authenticate a phone, open sockets or select a
business stream ID. The network adapter must establish all of those first.
"""
from remote_media_session import DesktopMediaSession
from remote_protocol import DesktopMessage, ProtocolError
from remote_sdk_protocol import SESSION_DATA, SdkMessage, SdkPeerPacket, SdkPeerStream, SdkSessionData, SdkStream
from remote_sdk_transport import SdkPeerReceiver


class DesktopSdkSession:
    def __init__(self, capture, send_reliable, **media_settings):
        self.send_reliable = send_reliable
        self.media = DesktopMediaSession(capture, self._send, **media_settings)
        self.stream_id = None
        self.sequence = 0
        self.peer, self.sdk = SdkPeerStream(), SdkStream()
        self.receiver = None

    @property
    def active(self):
        return self.media.active

    def start(self, *, authorized=False, stream_id=None, receive_sequence=0, send_sequence=1, **capture_settings):
        if (authorized is not True or type(stream_id) is not int or not 0 <= stream_id <= 0xFFFFFFFF):
            raise ProtocolError("authorized SDK business stream binding required")
        if self.active:
            raise ProtocolError("SDK desktop session already active")
        if type(send_sequence) is not int or not 1 <= send_sequence <= 0xFFFFFFFF:
            raise ProtocolError("invalid SDK peer send sequence")
        self.receiver = SdkPeerReceiver(self._send_control, receive_sequence=receive_sequence)
        self.sequence = send_sequence
        # This is the external network owner's binding, not an SDK20 field.
        self.stream_id = stream_id
        try:
            return self.media.start(authorized=True, **capture_settings)
        except Exception:
            self.close()
            raise

    def _send(self, data):
        if self.sequence > 0xFFFFFFFF:
            raise ProtocolError("SDK peer send counter exhausted")
        sdk = SdkSessionData(data).message()
        packet = SdkPeerPacket(0, 0, sdk.encode(), self.sequence)
        self.sequence += 1
        self.send_reliable(packet.stream_frame())

    def _send_control(self, packet):
        self.send_reliable(packet.stream_frame())

    def _business(self, message, *, unreliable=False):
        if message.kind != SESSION_DATA:
            return 0
        data = SdkSessionData.decode(message).data
        if unreliable:
            # Each unreliable delivery must be a complete business buffer.
            # A lost datagram cannot leave a partial input header in media.feed.
            return self.media.feed_message(DesktopMessage.decode(data))
        return self.media.feed(data)

    def feed_reliable(self, data):
        if not self.active:
            raise ProtocolError("SDK desktop session is not active")
        try:
            handled = 0
            for packet in self.peer.feed(data):
                for body in self.receiver.accept(packet):
                    for message in self.sdk.feed(body):
                        handled += self._business(message)
            return handled
        except Exception:
            self.close()
            raise

    def feed_unreliable(self, data):
        if not self.active:
            raise ProtocolError("SDK desktop session is not active")
        try:
            packet = SdkPeerPacket.decode(data)
            if packet.command != 0:
                return 0
            return self._business(SdkMessage.decode(packet.body), unreliable=True)
        except Exception:
            self.close()
            raise

    def pump(self, timeout=.1):
        try:
            return self.media.pump(timeout)
        except Exception:
            self.close()
            raise

    def close(self):
        try:
            self.media.close()
        finally:
            self.stream_id = None
            self.sequence = 0
            self.receiver = None
            self.peer, self.sdk = SdkPeerStream(), SdkStream()

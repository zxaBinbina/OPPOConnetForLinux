"""Oray v3 public-key exchange for the observed Windows SDK profile."""
from secrets import token_bytes
import struct

from remote_oray_stream import OrayKcpChannel, OrayLegacyChannel
from remote_protocol import (Handshake, OrayPacket, ProtocolError, TransportCrypto, generate_transport_key,
                             serialization, unwrap_transport_key, wrap_transport_key)


def _capabilities(extension):
    if not extension:
        return False, False, 0
    if len(extension) != 4:
        raise ProtocolError("unsupported Oray capability length")
    cipher, marker, window = struct.unpack("<BBH", extension)
    if cipher not in (0, 2) or marker not in (0, 0x6B) or (marker == 0x6B and not 1 <= window <= 4096):
        raise ProtocolError("unsupported Oray capabilities")
    return cipher == 2, marker == 0x6B, window


class OrayHandshake:
    """One exchange with a preselected UDP endpoint and connection IDs.

    The caller routes by endpoint and owns the timer for retrying cached
    handshake messages. Transport establishment grants no SDK business access.
    """

    def __init__(self, local_id, remote_id, *, initiator, enable_kcp=True, enable_chacha=False, flags=None):
        if (any(type(value) is not int or not 1 <= value <= 0xFFFF for value in (local_id, remote_id))
                or any(type(value) is not bool for value in (initiator, enable_kcp, enable_chacha))
                or enable_chacha and not enable_kcp):
            raise ProtocolError("invalid Oray handshake configuration")
        self.local_id, self.remote_id, self.initiator = local_id, remote_id, initiator
        self.flags = int(initiator) if flags is None else flags
        if type(self.flags) is not int or not 0 <= self.flags <= 255:
            raise ProtocolError("invalid Oray connection flags")
        self.enable_kcp, self.enable_chacha = enable_kcp, enable_chacha
        self.peer_flags = 0
        self.phase = "new"
        self._private = self._receive_key = self._send_key = None
        self._received = self._retry = None
        self._kcp, self._chacha, self._window = False, False, 0
        self._channel_taken = False

    def _public_key(self):
        self._private = generate_transport_key()
        return self._private.public_key().public_bytes(serialization.Encoding.PEM,
                                                       serialization.PublicFormat.SubjectPublicKeyInfo)

    def _extension(self, *, advertise_chacha):
        if not self.enable_kcp:
            return b"\0\0\0\x04"
        return struct.pack("<BBH", 2 if advertise_chacha else 0, 0x6B, 128)

    def _pack(self, kind, body, extension, *, sequence, generation, auxiliary):
        return OrayPacket(kind, self.local_id, self.remote_id, body.encode(kind) + extension,
                          sequence, flags=self.flags, generation=generation, extension_length=len(extension),
                          auxiliary=auxiliary).encode()

    def start(self):
        if not self.initiator or self.phase != "new":
            raise ProtocolError("invalid Oray connect request state")
        request = Handshake(self._public_key(), tail=bytes(2))
        self._retry = self._pack(4, request, self._extension(advertise_chacha=self.enable_chacha),
                                 sequence=0, generation=self.flags, auxiliary=5)
        self.phase = "waiting_reply"
        return self._retry

    def retry(self):
        """Return the current flight for a bounded retransmission by the owner."""
        return self._retry

    @property
    def desktop_transport(self):
        return self.phase == "established" and self._kcp and self._chacha

    def feed(self, data):
        packet = OrayPacket.decode(data)
        if (packet.source != self.remote_id or packet.destination != self.local_id or packet.mode != 2
                or packet.capability or len(packet.content) > 1380):
            raise ProtocolError("unexpected Oray handshake header")
        if self._received == data and self.phase in ("waiting_ack", "established"):
            return self._retry
        if self.phase == "new" and not self.initiator and packet.kind == 4 and packet.sequence == 0:
            return self._accept_request(data, packet)
        if (self.phase == "waiting_reply" and packet.kind == 0xFB and packet.sequence == 1
                and packet.generation == self.flags):
            return self._accept_reply(data, packet)
        if (self.phase == "waiting_ack" and packet.kind == 6 and packet.sequence == 1
                and packet.generation == self.flags and packet.flags == self.peer_flags):
            self._accept_ack(data, packet)
            return None
        raise ProtocolError("unexpected Oray handshake packet")

    def _accept_request(self, data, packet):
        request = Handshake.decode(packet)
        chacha, kcp, window = _capabilities(packet.extension)
        self._kcp, self._chacha = self.enable_kcp and kcp, self.enable_kcp and kcp and self.enable_chacha and chacha
        self._window = min(128, window) if self._kcp else 0
        public_key = self._public_key()
        self._receive_key = token_bytes(32)
        self.peer_flags = packet.flags
        response = Handshake(public_key, wrap_transport_key(request.public_key, self._receive_key), 32, b"\0")
        extension = self._extension(advertise_chacha=self._chacha) if self._kcp else b""
        self._retry = self._pack(0xFB, response, extension, sequence=1, generation=self.peer_flags, auxiliary=2)
        self._received, self.phase = data, "waiting_ack"
        return self._retry

    def _accept_reply(self, data, packet):
        response = Handshake.decode(packet)
        chacha, kcp, window = _capabilities(packet.extension)
        if (chacha and (not self.enable_chacha or not kcp)) or (kcp and not self.enable_kcp):
            raise ProtocolError("Oray response selected an unoffered capability")
        self._send_key = unwrap_transport_key(self._private, response.wrapped_key)
        self._receive_key = token_bytes(32)
        self.peer_flags = packet.flags
        self._kcp, self._chacha = kcp, chacha
        self._window = min(128, window) if kcp else 0
        ack = Handshake(wrapped_key=wrap_transport_key(response.public_key, self._receive_key),
                        key_length=32, tail=b"\0")
        self._retry = self._pack(6, ack, self._extension(advertise_chacha=False),
                                 sequence=1, generation=self.peer_flags, auxiliary=5)
        self._received, self.phase = data, "established"
        self._private = None
        return self._retry

    def _accept_ack(self, data, packet):
        ack = Handshake.decode(packet)
        _, kcp, window = _capabilities(packet.extension)
        if self._kcp and not kcp:
            raise ProtocolError("Oray acknowledgement lost KCP capability")
        self._send_key = unwrap_transport_key(self._private, ack.wrapped_key)
        if self._kcp:
            self._window = min(self._window, window)
        self._received, self.phase = data, "established"
        self._retry = self._private = None

    def channel(self, *, mtu=1358):
        if self.phase != "established" or self._channel_taken:
            raise ProtocolError("a new established Oray connection is required")
        kind = 2 if self._chacha else 1
        sender = TransportCrypto.oppo_17_100_15(self._send_key, kind)
        receiver = TransportCrypto.oppo_17_100_15(self._receive_key, kind)
        if self._kcp:
            channel = OrayKcpChannel(self.local_id, self.remote_id, encrypt=sender.encrypt,
                                     decrypt=receiver.decrypt, mtu=mtu, window=self._window,
                                     flags=self.flags, generation=self.peer_flags)
        else:
            channel = OrayLegacyChannel(self.local_id, self.remote_id, encrypt=sender.encrypt, decrypt=receiver.decrypt,
                                        send_sequence=1, receive_sequence=1, flags=self.flags,
                                        generation=self.peer_flags)
        self._send_key = self._receive_key = None
        self._channel_taken = True
        return channel

    def close(self):
        self.phase = "closed"
        self._private = self._receive_key = self._send_key = None
        self._received = self._retry = None

"""SDK control-plane route offers and replies for the observed IPv4 profile."""
from dataclasses import dataclass, field
import ipaddress
import struct

from remote_protocol import ProtocolError, rtun_probe
from remote_sdk_protocol import FORWARD_SERVER_HINT, PEER_CONNECT_REQUEST, SdkMessage

PEER_CONNECT_REPLY = 0x030012
FORWARD_SERVER_REPLY = 0xF01001


@dataclass(frozen=True)
class IPv4Route:
    address: ipaddress.IPv4Address = field(repr=False)
    port: int

    def encode(self):
        if (not isinstance(self.address, ipaddress.IPv4Address) or self.address.is_unspecified
                or type(self.port) is not int or not 1 <= self.port <= 65535):
            raise ProtocolError("invalid SDK IPv4 route")
        return struct.pack("<4sH", self.address.packed, self.port)

    @classmethod
    def decode(cls, data, offset):
        address, port = struct.unpack_from("<4sH", data, offset)
        route = cls(ipaddress.IPv4Address(address), port)
        route.encode()
        return route


@dataclass(frozen=True)
class PeerConnectOffer:
    correlation: bytes = field(repr=False)
    public: IPv4Route
    local: IPv4Route
    probe_interval: int

    @classmethod
    def decode(cls, message):
        body = message.body
        if message.kind != PEER_CONNECT_REQUEST or len(body) not in (32, 80):
            raise ProtocolError("unsupported SDK peer connect offer")
        public = IPv4Route.decode(body, 16)
        local = IPv4Route.decode(body, 24)
        first, second = struct.unpack_from("<HH", body, 4)
        return cls(body[:16], public, local, (first + second) // 2 or 5)

    def reply(self, *, public, local):
        if len(self.correlation) != 16:
            raise ProtocolError("invalid SDK peer correlation")
        # Native 0x1801577a0 copies 16 request bytes and places the host's
        # external and local tuples at +20 and +28 in the 84-byte body.
        body = (bytes(4) + self.correlation + public.encode() + bytes(2)
                + local.encode() + bytes(50))
        return SdkMessage(PEER_CONNECT_REPLY, body, attribute=0x1040)

    def probe(self, *, public, local):
        public.encode()
        local.encode()
        return rtun_probe(str(local.address), local.port, public_address=str(public.address), public_port=public.port)


@dataclass(frozen=True)
class ForwardServerHint:
    primary: bytes = field(repr=False)
    route_name: bytes = field(repr=False)
    alternate: bytes = field(default=b"", repr=False)
    tls: bool = True
    operator: bytes = field(default=b"forward", repr=False)

    @classmethod
    def decode(cls, message):
        body = message.body
        if message.kind != FORWARD_SERVER_HINT or len(body) not in (128, 192, 256, 272):
            raise ProtocolError("invalid SDK forward server hint")

        def field_at(start, width):
            value = body[start:start + width].split(b"\0", 1)[0]
            if not value or any(not 33 <= byte <= 126 for byte in value):
                raise ProtocolError("invalid SDK forward field")
            return value

        return cls(field_at(0, 64), field_at(64, 64), field_at(128, 64) if len(body) >= 192 else b"",
                   len(body) < 256 or body[192:203].upper() == b"PHSRC_HTTPS",
                   field_at(256, 16) if len(body) == 272 else b"forward")

    def reply(self, *, connected):
        if type(connected) is not bool:
            raise ProtocolError("invalid SDK forward result")
        return SdkMessage(FORWARD_SERVER_REPLY, struct.pack("<i", 0 if connected else -1), attribute=0x1040)

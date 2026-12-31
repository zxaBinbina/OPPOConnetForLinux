"""Recovered SDK 20-byte business framing and client bootstrap description.

Framing has no magic or peer authentication. Use it only within an established
SDK stream; a decoded frame or a register result does not authorize remote input.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
import json
import ipaddress
import struct

from remote_protocol import MAX_MESSAGE, ProtocolError

SDK_HEADER = struct.Struct("<IHHIII")
MAIN_SERVER_REGISTER = 0x060001
MAIN_SERVER_REGISTER_RESULT = 0x060002
CLIENT_REGISTER_RESULT = 0x060002
CLIENT_LISTEN_STATE = 0x060012
FORWARD_SERVER_HINT = 0xF01000
PEER_CONNECT_REQUEST = 0x030011
P2P_COMMAND = 0x030020
SESSION_DATA = 0x020006
PEER_HEADER = struct.Struct("<IBBHI")


@dataclass(frozen=True)
class SdkMessage:
    kind: int
    body: bytes = field(default=b"", repr=False)
    flags: int = 0
    mode: int = 0
    attribute: int = 0
    reserved_prefix: int = 0
    reserved_short: int = 0
    reserved_suffix: int = 0

    def encode(self) -> bytes:
        for value, bits in ((self.kind, 24), (self.flags, 4), (self.mode, 4), (self.attribute, 16),
                             (self.reserved_prefix, 32), (self.reserved_short, 16), (self.reserved_suffix, 32)):
            if type(value) is not int or not 0 <= value < 1 << bits:
                raise ProtocolError("SDK header field out of range")
        if not isinstance(self.body, bytes) or len(self.body) > MAX_MESSAGE - SDK_HEADER.size:
            raise ProtocolError("SDK business buffer limit exceeded")
        tag = self.kind | (self.flags | self.mode << 4) << 24
        return SDK_HEADER.pack(self.reserved_prefix, self.attribute, self.reserved_short,
                               SDK_HEADER.size + len(self.body), tag, self.reserved_suffix) + self.body

    @classmethod
    def decode(cls, data: bytes) -> SdkMessage:
        if not SDK_HEADER.size <= len(data) <= MAX_MESSAGE:
            raise ProtocolError("invalid SDK business buffer length")
        prefix, attribute, short, length, tag, suffix = SDK_HEADER.unpack_from(data)
        if length != len(data):
            raise ProtocolError("inconsistent SDK business length")
        return cls(tag & 0xFFFFFF, data[SDK_HEADER.size:], tag >> 24 & 15, tag >> 28,
                   attribute, prefix, short, suffix)


class SdkStream:
    def __init__(self):
        self._buffer = bytearray()

    def feed(self, data: bytes) -> list[SdkMessage]:
        if len(self._buffer) + len(data) > MAX_MESSAGE:
            raise ProtocolError("SDK stream buffer limit exceeded")
        self._buffer.extend(data)
        messages = []
        while len(self._buffer) >= SDK_HEADER.size:
            length = struct.unpack_from("<I", self._buffer, 8)[0]
            if not SDK_HEADER.size <= length <= MAX_MESSAGE:
                raise ProtocolError("invalid SDK stream length")
            if len(self._buffer) < length:
                break
            messages.append(SdkMessage.decode(bytes(self._buffer[:length])))
            del self._buffer[:length]
        return messages


@dataclass(frozen=True)
class SdkPeerPacket:
    """Live SDK peer envelope, distinct from SDK20 and Oray headers.

    Reliable delivery prefixes the complete 12-byte envelope with its length
    again. Unreliable pointer messages use only the envelope. Offset 4 is an
    opaque byte, not an established logical-channel ID. Counters and opening
    messages are not peer credentials and do not authorize input. Offset 6 is
    the number of padding bytes between this header and the business body.
    """
    opaque_flags: int = field(repr=False)
    command: int
    body: bytes = field(default=b"", repr=False)
    sequence: int = 0
    padding: bytes = field(default=b"", repr=False)

    def encode(self) -> bytes:
        for value, bits in ((self.opaque_flags, 8), (self.command, 8), (self.sequence, 32)):
            if type(value) is not int or not 0 <= value < 1 << bits:
                raise ProtocolError("SDK peer field out of range")
        if (not isinstance(self.body, bytes) or not isinstance(self.padding, bytes)
                or len(self.padding) > 65535
                or len(self.body) + len(self.padding) > MAX_MESSAGE - PEER_HEADER.size - 4):
            raise ProtocolError("SDK peer buffer limit exceeded")
        return PEER_HEADER.pack(PEER_HEADER.size + len(self.padding) + len(self.body),
                               self.opaque_flags, self.command, len(self.padding), self.sequence) + self.padding + self.body

    def stream_frame(self) -> bytes:
        data = self.encode()
        return struct.pack("<I", len(data)) + data

    @classmethod
    def decode(cls, data: bytes) -> SdkPeerPacket:
        if not PEER_HEADER.size <= len(data) <= MAX_MESSAGE - 4:
            raise ProtocolError("invalid SDK peer buffer length")
        length, flags, command, padding, sequence = PEER_HEADER.unpack_from(data)
        if length != len(data) or padding > len(data) - PEER_HEADER.size:
            raise ProtocolError("inconsistent SDK peer length")
        start = PEER_HEADER.size + padding
        return cls(flags, command, data[start:], sequence, data[PEER_HEADER.size:start])

    def response(self) -> SdkPeerPacket | None:
        """MPStream replies, independent of login and desktop frame feedback."""
        if self.command == 0 and self.sequence:
            return SdkPeerPacket(0, 2, sequence=self.sequence)
        if self.command == 3:
            # The native receiver changes only command byte +5.
            return replace(self, command=4)
        return None


@dataclass(frozen=True)
class SdkPeerHello:
    """Opaque legacy f4/01 opening envelope seen before the peer packets.

    Its 32-byte body is deliberately not treated as a credential or authorization
    result. Both three-byte flag fields are retained from the recorded buffer.
    """
    body: bytes = field(repr=False)
    header_flags: bytes = field(default=bytes(3), repr=False)
    group_flags: bytes = field(default=bytes(3), repr=False)

    def encode(self) -> bytes:
        if (not isinstance(self.body, bytes) or len(self.body) != 32
                or len(self.header_flags) != 3 or len(self.group_flags) != 3):
            raise ProtocolError("invalid SDK peer opening envelope")
        return (struct.pack("<IB3sIB3s", 40, 0xF4, self.group_flags, 32, 1, self.header_flags)
                + self.body)

    def stream_frame(self) -> bytes:
        data = self.encode()
        return struct.pack("<I", len(data)) + data

    @classmethod
    def decode(cls, data: bytes) -> SdkPeerHello:
        if len(data) != 48:
            raise ProtocolError("invalid SDK peer opening length")
        outer, group, group_flags, inner, kind, header_flags = struct.unpack_from("<IB3sIB3s", data)
        if (outer, group, inner, kind) != (40, 0xF4, 32, 1):
            raise ProtocolError("unsupported SDK peer opening envelope")
        return cls(data[16:], header_flags, group_flags)


class SdkPeerStream:
    """A reliable transport direction, with a separate legacy opening envelope."""
    def __init__(self):
        self._buffer = bytearray()

    def feed(self, data: bytes) -> list[SdkPeerPacket | SdkPeerHello]:
        if len(self._buffer) + len(data) > MAX_MESSAGE:
            raise ProtocolError("SDK peer stream buffer limit exceeded")
        self._buffer.extend(data)
        messages = []
        while len(self._buffer) >= 4:
            length = struct.unpack_from("<I", self._buffer)[0]
            if not PEER_HEADER.size <= length <= MAX_MESSAGE - 4:
                raise ProtocolError("invalid SDK peer stream length")
            hello = False
            if len(self._buffer) >= 8 and struct.unpack_from("<I", self._buffer, 4)[0] != length:
                # Only the observed f4/01 preamble has different nested lengths.
                # Do not weaken the normal peer-packet length check.
                if length != 48 or struct.unpack_from("<I", self._buffer, 4)[0] != 40:
                    raise ProtocolError("inconsistent SDK peer stream lengths")
                hello = True
            if len(self._buffer) < length + 4:
                break
            decoder = SdkPeerHello if hello else SdkPeerPacket
            messages.append(decoder.decode(bytes(self._buffer[4:length + 4])))
            del self._buffer[:length + 4]
        return messages


def peer_opening(packet):
    """Recognize the f4 opening before or inside the initial peer envelope."""
    if isinstance(packet, SdkPeerHello):
        return packet
    if packet.command != 0 or packet.sequence not in (0, 1):
        return None
    body = packet.body
    if len(body) == 52 and body[:4] == struct.pack("<I", 48):
        body = body[4:]
    if len(body) == 48 and body[4] == 0xF4:
        return SdkPeerHello.decode(body)
    return None


@dataclass(frozen=True)
class SdkSessionData:
    data: bytes = field(repr=False)

    def message(self) -> SdkMessage:
        if not isinstance(self.data, bytes) or len(self.data) > MAX_MESSAGE - SDK_HEADER.size - 4:
            raise ProtocolError("SDK session data limit exceeded")
        return SdkMessage(SESSION_DATA, struct.pack("<I", len(self.data)) + self.data, attribute=0x1040)

    @classmethod
    def decode(cls, message: SdkMessage) -> SdkSessionData:
        if (message.kind != SESSION_DATA or len(message.body) < 4
                or struct.unpack_from("<I", message.body)[0] != len(message.body) - 4):
            raise ProtocolError("invalid SDK session data length or type")
        return cls(message.body[4:])


@dataclass(frozen=True)
class ClientBootstrap:
    addresses: str = field(repr=False)
    session: str = field(repr=False)
    platform: str = "windows"

    def license(self) -> str:
        if (not isinstance(self.addresses, str) or not self.addresses or len(self.addresses) > 4096
                or not isinstance(self.session, str) or not self.session
                or "\0" in self.addresses or "\0" in self.session
                or self.platform not in ("windows", "linux")):
            raise ProtocolError("invalid SDK client bootstrap")
        try:
            length = len(self.session.encode("utf-8"))
        except UnicodeEncodeError:
            raise ProtocolError("invalid SDK client bootstrap encoding") from None
        if length > 65536:
            raise ProtocolError("invalid SDK client bootstrap length")
        descriptor = {"protocol": "1.0", "service_id": "1000", "clients": -1,
                      "channels": -1, "platform": self.platform, "version": "2.0.0"}
        # The successful live login matches JsonCpp's tab-indented writer,
        # spaces on both sides of ':' and a trailing newline byte for byte.
        return self.session + ":" + json.dumps(descriptor, sort_keys=True, indent="\t",
                                               separators=(",", " : ")) + "\n"

    @classmethod
    def from_registration(cls, registration: dict, *, platform="windows") -> ClientBootstrap:
        sdk = registration.get("sdk") if isinstance(registration, dict) else None
        if not isinstance(sdk, dict):
            raise ProtocolError("missing SDK client bootstrap")
        bootstrap = cls(sdk.get("login_addr"), sdk.get("oppo_session"), platform)
        bootstrap.license()
        return bootstrap


@dataclass(frozen=True)
class ClientRegisterRequest:
    listen_address: ipaddress.IPv4Address = field(repr=False)
    listen_port: int
    sdk_build: int
    license: str = field(repr=False)
    extra_fields: bytes = field(default=b"", repr=False)

    def message(self) -> SdkMessage:
        if (not isinstance(self.listen_address, ipaddress.IPv4Address) or not isinstance(self.license, str)
                or not self.license or "\0" in self.license or not isinstance(self.extra_fields, bytes)
                or type(self.listen_port) is not int or not 1 <= self.listen_port <= 65535
                or type(self.sdk_build) is not int or not 0 <= self.sdk_build <= 65535):
            raise ProtocolError("invalid SDK client register parameters")
        try:
            license = self.license.encode("utf-8")
        except UnicodeEncodeError:
            raise ProtocolError("invalid SDK client register encoding") from None
        if len(license) > 66048:
            raise ProtocolError("SDK client license limit exceeded")
        body = struct.pack("<4sHHI", self.listen_address.packed, self.listen_port, self.sdk_build, len(license))
        message = SdkMessage(MAIN_SERVER_REGISTER, body + license + b"\0" + self.extra_fields, attribute=0x1040)
        message.encode()
        return message

    @classmethod
    def decode(cls, message: SdkMessage) -> ClientRegisterRequest:
        if message.kind != MAIN_SERVER_REGISTER or len(message.body) < 13:
            raise ProtocolError("invalid SDK client register message")
        address, port, build, length = struct.unpack_from("<4sHHI", message.body)
        end = 12 + length
        if end >= len(message.body) or message.body[end] != 0:
            raise ProtocolError("invalid SDK client register license length")
        try:
            license = message.body[12:end].decode("utf-8")
        except UnicodeDecodeError:
            raise ProtocolError("invalid SDK client register encoding") from None
        request = cls(ipaddress.IPv4Address(address), port, build, license, message.body[end + 1:])
        request.message()
        return request


@dataclass(frozen=True)
class ClientRegisterResult:
    """Server registration status, not controller/session authorization."""
    body: bytes = field(repr=False)

    @property
    def code(self) -> int:
        return struct.unpack_from("<i", self.body)[0]

    @property
    def public_address(self) -> ipaddress.IPv4Address:
        return ipaddress.IPv4Address(self.body[4:8])

    @property
    def public_port(self) -> int:
        return struct.unpack_from("<H", self.body, 8)[0]

    @property
    def route_number(self) -> int:
        return struct.unpack_from("<I", self.body, 12)[0]

    @property
    def server_address(self) -> str:
        if len(self.body) <= 24:
            return ""
        length = struct.unpack_from("<H", self.body, 16)[0]
        try:
            return self.body[20:20 + length].decode("utf-8")
        except UnicodeDecodeError:
            raise ProtocolError("invalid SDK client address encoding") from None

    @property
    def extra_fields(self) -> bytes:
        if len(self.body) <= 24:
            return b""
        length = struct.unpack_from("<H", self.body, 16)[0]
        return self.body[24 + length:]

    @classmethod
    def decode(cls, message: SdkMessage) -> ClientRegisterResult:
        if message.kind != CLIENT_REGISTER_RESULT or len(message.body) < 16:
            raise ProtocolError("invalid SDK client register result")
        if len(message.body) > 24:
            length = struct.unpack_from("<H", message.body, 16)[0]
            if length > len(message.body) - 24:
                raise ProtocolError("invalid SDK client address length")
        result = cls(message.body)
        if "\0" in result.server_address:
            raise ProtocolError("invalid SDK client address")
        return result


@dataclass(frozen=True)
class ClientListenState:
    """060012 notification at native listener creation/removal, not a heartbeat."""
    listening: bool

    def message(self) -> SdkMessage:
        if type(self.listening) is not bool:
            raise ProtocolError("invalid SDK client listen state")
        return SdkMessage(CLIENT_LISTEN_STATE, struct.pack("<II", self.listening, 0), attribute=0x1040)

    @classmethod
    def decode(cls, message: SdkMessage) -> ClientListenState:
        if message.kind != CLIENT_LISTEN_STATE or len(message.body) != 8:
            raise ProtocolError("invalid SDK client listen state")
        listening, reserved = struct.unpack("<II", message.body)
        if listening not in (0, 1) or reserved != 0:
            raise ProtocolError("unsupported SDK client listen state")
        return cls(bool(listening))

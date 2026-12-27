"""Recovered SDK 20-byte business framing and client bootstrap description.

Framing has no magic or peer authentication. Use it only within an established
SDK stream; a decoded frame or a register result does not authorize remote input.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import struct

from remote_protocol import MAX_MESSAGE, ProtocolError

SDK_HEADER = struct.Struct("<IHHIII")
MAIN_SERVER_REGISTER = 0x060001
MAIN_SERVER_REGISTER_RESULT = 0x060002
CLIENT_REGISTER_RESULT = 0x030020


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
        # SLClientLoginWithLicense appends ':' followed by this JSON to the
        # opaque cloud session. JSON whitespace is deliberately canonical here.
        return self.session + ":" + json.dumps(descriptor, sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_registration(cls, registration: dict, *, platform="windows") -> ClientBootstrap:
        sdk = registration.get("sdk") if isinstance(registration, dict) else None
        if not isinstance(sdk, dict):
            raise ProtocolError("missing SDK client bootstrap")
        bootstrap = cls(sdk.get("login_addr"), sdk.get("oppo_session"), platform)
        bootstrap.license()
        return bootstrap

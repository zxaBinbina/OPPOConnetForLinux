"""Native desktop plugin connection envelopes, separate from peer authorization.

The host sends f2/02 after a locally issued business has been selected and
answers the client's SDK 111112/11111 keepalive. Desktop setup can arrive
before the keepalive on an established business.
"""
from dataclasses import dataclass, field
import struct

from remote_protocol import DesktopMessage, ProtocolError
from remote_sdk_binding import validate_session_name
from remote_sdk_endpoints import parse_sdk_endpoints, sdk_percent_encode
from remote_sdk_protocol import SdkMessage, SdkSessionData

PLUGIN_READY = 0x111112
PLUGIN_READY_LEGACY = 0x011111
PLUGIN_READY_BODY = bytes(20)


def plugin_confirmation(kind=PLUGIN_READY):
    if kind not in (PLUGIN_READY, PLUGIN_READY_LEGACY):
        raise ProtocolError("invalid SDK plugin confirmation kind")
    return SdkMessage(kind, PLUGIN_READY_BODY, attribute=0x1040)


def validate_plugin_confirmation(message):
    if message != plugin_confirmation(message.kind):
        raise ProtocolError("invalid SDK plugin confirmation")


@dataclass(frozen=True)
class PluginConnectRequest:
    credential: bytes = field(repr=False)
    legacy: bool = False
    version: int = 1

    @classmethod
    def for_business(cls, addresses, name):
        name = validate_session_name(name)
        parse_sdk_endpoints(addresses)
        host = sdk_percent_encode(addresses) if ";" in addresses else addresses
        credential = ("Host:" + host + "\nSession:"
                      + name.decode("ascii") + "\n").encode("ascii")
        return cls(credential)

    def message(self):
        if (not isinstance(self.credential, bytes) or b"\0" in self.credential
                or type(self.legacy) is not bool or type(self.version) is not int or self.version != 1):
            raise ProtocolError("invalid SDK plugin connect request")
        data = self.credential + (b"\0" if self.legacy else b"")
        if len(data) > 65535:
            raise ProtocolError("SDK plugin credential limit exceeded")
        return DesktopMessage(0xF2, 1, struct.pack("<HH", self.version, len(data)) + data)

    @classmethod
    def decode(cls, message):
        if (not isinstance(message, DesktopMessage) or (message.group, message.kind) != (0xF2, 1)
                or len(message.body) < 4):
            raise ProtocolError("invalid SDK plugin connect request")
        version, length = struct.unpack_from("<HH", message.body)
        if length != len(message.body) - 4:
            raise ProtocolError("invalid SDK plugin credential length")
        data = message.body[4:]
        legacy = data.endswith(b"\0")
        request = cls(data[:-1] if legacy else data, legacy, version)
        request.message()
        return request


@dataclass(frozen=True)
class PluginConnectResult:
    status: int = 1
    capabilities: int = 2
    permission_data: bytes | None = field(default=None, repr=False)
    reserved: bytes = field(default=bytes(3), repr=False)

    def message(self):
        if (any(type(value) is not int or not 0 <= value <= 0xFFFFFFFF
                for value in (self.status, self.capabilities))
                or not isinstance(self.reserved, bytes) or len(self.reserved) != 3):
            raise ProtocolError("invalid SDK plugin connect result")
        body = struct.pack("<II", self.status, self.capabilities)
        if self.permission_data is not None:
            if (not isinstance(self.permission_data, bytes) or b"\0" in self.permission_data
                    or len(self.permission_data) > 66048):
                raise ProtocolError("invalid SDK plugin permission data")
            body += (struct.pack("<I", len(self.permission_data)) + self.reserved
                     + self.permission_data + b"\0")
        return DesktopMessage(0xF2, 2, body)

    @classmethod
    def decode(cls, message):
        if (not isinstance(message, DesktopMessage) or (message.group, message.kind) != (0xF2, 2)
                or len(message.body) < 8):
            raise ProtocolError("invalid SDK plugin connect result")
        status, capabilities = struct.unpack_from("<II", message.body)
        permission, reserved = None, bytes(3)
        if len(message.body) != 8:
            if len(message.body) < 16:
                raise ProtocolError("truncated SDK plugin permission data")
            length = struct.unpack_from("<I", message.body, 8)[0]
            if length != len(message.body) - 16 or message.body[-1] != 0:
                raise ProtocolError("invalid SDK plugin permission length")
            reserved, permission = message.body[12:15], message.body[15:-1]
        result = cls(status, capabilities, permission, reserved)
        result.message()
        return result


class HostPluginHandshake:
    def __init__(self, send_message, *, permission_data=None):
        self.send_message = send_message
        self.result = PluginConnectResult(permission_data=permission_data)
        self.result.message()
        self.state = "new"

    def begin(self, *, bound=False, desktop_login=True):
        if bound is not True or self.state != "new":
            raise ProtocolError("bound SDK business required for plugin handshake")
        try:
            if desktop_login:
                self.send_message(SdkSessionData(self.result.message().encode()).message())
            self.state = "waiting"
        except Exception:
            self.state = "closed"
            raise

    def accept(self, message):
        if self.state not in ("waiting", "connected"):
            raise ProtocolError("SDK plugin handshake is not pending")
        validate_plugin_confirmation(message)
        if self.state == "connected":
            return False
        try:
            # 0x180171980 / 0x180171380 returns the same SDK kind with 20 zero bytes,
            # independent of the peer-envelope sequence acknowledgement.
            self.send_message(plugin_confirmation(message.kind))
            self.state = "connected"
            return True
        except Exception:
            self.state = "closed"
            raise

    def close(self):
        self.state = "closed"
        self.result = PluginConnectResult()

"""Issued SDK business names and their binding to a cloud-authorized request.

These 32-byte names are private bearer material. Matching a received name only
selects a previously issued business; neither SDK20 fields nor peer counters can
create a grant. A network owner still has to route an established peer stream.
"""
from dataclasses import dataclass, field
import base64
import binascii
import secrets
import time

from remote_protocol import ProtocolError
from remote_sdk_protocol import SdkPeerHello

BUSINESS_TYPES = {0: ("desktop", "session"), 13: ("sound_v2", "soundSession"),
                  7: ("filetrans", "filetransSession"), 4: ("datatrans", "datatransSession")}
EMPTY_ROUTE_NAME = b"mynameisemptysession".ljust(32, b"\0")


class SdkOpeningError(ProtocolError):
    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


def validate_session_name(name):
    if not isinstance(name, bytes) or len(name) != 32:
        raise ProtocolError("invalid SDK business name")
    try:
        decoded = base64.b64decode(name, validate=True)
    except binascii.Error:
        raise ProtocolError("invalid SDK business name encoding") from None
    if len(decoded) != 24 or base64.b64encode(decoded) != name:
        raise ProtocolError("invalid SDK business name encoding")
    return name


@dataclass
class SdkBusinessBinding:
    session_id: int
    session_type: int
    owner: str = field(repr=False)
    name: bytes = field(repr=False)
    deadline: float = field(repr=False)
    connection: str | None = field(default=None, repr=False)
    revoked: bool = False

    @property
    def plugin(self):
        return BUSINESS_TYPES[self.session_type][0]

    def revoke(self):
        self.revoked = True
        self.name = b""
        self.connection = None


class SdkBusinessRegistry:
    def __init__(self, *, clock=time.monotonic, random_bytes=secrets.token_bytes, timeout=30):
        if type(timeout) not in (int, float) or not 0 < timeout <= 300:
            raise ProtocolError("invalid SDK business timeout")
        self.clock, self.random_bytes, self.timeout = clock, random_bytes, timeout
        self.bindings = []

    def issue(self, owner, session_types, *, authorized=False):
        if (authorized is not True or not isinstance(owner, str) or not owner or len(owner) > 256
                or "\0" in owner or not isinstance(session_types, (list, tuple)) or not session_types
                or any(type(kind) is not int or kind not in BUSINESS_TYPES for kind in session_types)
                or len(set(session_types)) != len(session_types)):
            raise ProtocolError("authorized SDK business request required")
        if any(not binding.revoked for binding in self.bindings):
            raise ProtocolError("SDK business request already issued")
        names, bindings = set(), []
        deadline = self.clock() + self.timeout
        for index, kind in enumerate(session_types):
            # Names are also sent in native route and query strings. Use a
            # subset of Base64 that survives those parsers byte for byte.
            name = validate_session_name(base64.b32encode(self.random_bytes(20)))
            if name in names:
                raise ProtocolError("duplicate generated SDK business name")
            names.add(name)
            bindings.append(SdkBusinessBinding(index, kind, owner, name, deadline))
        self.bindings = bindings
        return tuple(bindings)

    def bind(self, hello, connection, *, session_type=None):
        if (not isinstance(hello, SdkPeerHello) or not isinstance(connection, str)
                or not connection or len(connection) > 256 or "\0" in connection):
            raise ProtocolError("SDK business opening required")
        if hello.body == EMPTY_ROUTE_NAME:
            raise SdkOpeningError("peer_route_opening", "SDK route opening has no desktop business name")
        try:
            name = validate_session_name(hello.body)
        except ProtocolError as error:
            raise SdkOpeningError("peer_business_name_format", str(error)) from None
        binding = next((binding for binding in self.bindings
                        if not binding.revoked and secrets.compare_digest(binding.name, name)), None)
        if binding is None:
            raise SdkOpeningError("peer_business_name_mismatch", "unissued or revoked SDK business name")
        permitted = session_type if isinstance(session_type, tuple) else (session_type,)
        if session_type is not None and binding.session_type not in permitted:
            raise ProtocolError("SDK opening belongs to another plugin")
        if binding.connection is None and self.clock() >= binding.deadline:
            binding.revoke()
            raise ProtocolError("SDK business opening timed out")
        if binding.connection is not None and binding.connection != connection:
            raise SdkOpeningError("peer_business_already_bound", "SDK business already bound to another connection")
        if any(other.connection == connection and other is not binding and not other.revoked
               for other in self.bindings):
            raise ProtocolError("SDK connection already bound to another business")
        binding.connection = connection
        return binding

    def response_body(self, address, license):
        if (not isinstance(address, str) or not address or len(address) > 4096 or "\0" in address
                or not isinstance(license, str) or not license or len(license) > 66048 or "\0" in license
                or not self.bindings or any(binding.revoked for binding in self.bindings)):
            raise ProtocolError("invalid SDK business response")
        if any(binding.connection is None and self.clock() >= binding.deadline for binding in self.bindings):
            self.revoke()
            raise ProtocolError("SDK business response timed out")
        result = {"address": address, "license": license}
        result.update((BUSINESS_TYPES[binding.session_type][1], binding.name.decode("ascii"))
                      for binding in self.bindings)
        return result

    def revoke(self):
        for binding in self.bindings:
            binding.revoke()

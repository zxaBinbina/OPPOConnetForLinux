"""PHSRC relay preconnection and its twelve-byte virtual stream framing."""
from dataclasses import dataclass, field
import re
import socket
import ssl
import struct
import threading
import time
from secrets import token_hex

from remote_protocol import MAX_MESSAGE, ProtocolError
from remote_sdk_host import SdkDesktopHost

HEADER = struct.Struct("<IHHHH")
OPEN, CLOSE, DATA = 1, 2, 3
STATUS_VERSIONS = (b"PHSRC/1.0", b"PHSRC_HTTPS/1.0", b"PHSRC_HTTP/1.0", b"HTTP/1.0", b"HTTP/1.1")
PEER_POST_VERSIONS = (b"PHSRC_HTTPS/1.0", b"PHREMT_HTTPS/1.0", b"PHSRC_HTTP/1.0", b"PHREMT_HTTP/1.0")
MAX_PRELUDE = 16384


@dataclass(frozen=True)
class RelayFrame:
    command: int
    destination: int
    source: int
    body: bytes = field(default=b"", repr=False)

    def encode(self):
        if (not isinstance(self.body, bytes) or len(self.body) > MAX_MESSAGE - HEADER.size
                or self.command not in (OPEN, CLOSE, DATA)
                or any(type(value) is not int or not 0 <= value <= 65535
                       for value in (self.destination, self.source))):
            raise ProtocolError("invalid SDK relay frame")
        return HEADER.pack(len(self.body), HEADER.size, self.destination, self.source, self.command) + self.body


class RelayStream:
    def __init__(self):
        self.buffer = bytearray()

    def feed(self, data):
        self.buffer.extend(data)
        if len(self.buffer) > MAX_MESSAGE:
            raise ProtocolError("SDK relay receive buffer full")
        frames = []
        while len(self.buffer) >= HEADER.size:
            length, size, destination, source, command = HEADER.unpack_from(self.buffer)
            if size != HEADER.size or length > MAX_MESSAGE - size or command not in (OPEN, CLOSE, DATA):
                raise ProtocolError("unsupported SDK relay frame")
            if len(self.buffer) < size + length:
                break
            frames.append(RelayFrame(command, destination, source, bytes(self.buffer[size:size + length])))
            del self.buffer[:size + length]
        return frames


def relay_request(hint):
    if not re.fullmatch(rb"[a-zA-Z0-9.\-]+:[0-9]{1,5}", hint.primary):
        raise ProtocolError("invalid SDK relay authority")
    if not re.fullmatch(rb"[a-zA-Z0-9_\-]{1,63}", hint.route_name):
        raise ProtocolError("invalid SDK relay route name")
    operator = b"forward2" if hint.operator == b"forward2" else b"forward"
    return (b"POST " + operator + b"?" + hint.route_name + b" PHSRC/1.0\r\nHost: "
            + hint.primary + b"\r\n\r\n")


class SdkRelayPeer:
    def __init__(self, hint, endpoint, registry, capture_factory, *, clock=time.monotonic):
        self.hint, self.endpoint, self.clock = hint, endpoint, clock
        self.registry, self.capture_factory = registry, capture_factory
        self.request = relay_request(hint)
        self.deadline = clock() + 10
        self.stream = RelayStream()
        self.sock = self.channel = self.desktop = None
        self.prelude = bytearray()
        self.streaming = False
        self.send_buffer = bytearray()
        self.peer_buffer = bytearray()
        self.peer_prelude = False
        self.peer_request_received = False
        self.peer_length_prefix = None
        self.closed = self.connected = False
        self.failure = ""
        self._lock = threading.Lock()
        self._result = None
        threading.Thread(target=self._dial, daemon=True).start()

    def _dial(self):
        transport = None
        stage = "tcp"
        try:
            context = ssl.create_default_context()
            if not self.hint.tls or self.endpoint.transport != "tls":
                raise ProtocolError("verified TLS relay endpoint required")
            with socket.create_connection((self.endpoint.host, self.endpoint.port), timeout=5) as raw:
                stage = "tls"
                transport = context.wrap_socket(raw, server_hostname=self.endpoint.host)
            stage = "request"
            transport.sendall(self.request)
            # The native send completion installs the binary multiplexer on
            # this socket. It doesn't wait for an HTTP-style status line.
            transport.setblocking(False)
            with self._lock:
                if not self.closed:
                    self._result = transport
                    transport = None
        except (OSError, ProtocolError) as error:
            with self._lock:
                if not self.closed:
                    suffix = ("_certificate" if isinstance(error, ssl.SSLCertVerificationError)
                              else "_timeout" if isinstance(error, TimeoutError) else "")
                    self._result = stage + suffix
        finally:
            if transport is not None:
                transport.close()

    @property
    def active(self):
        return bool(not self.closed and self.desktop and self.desktop.active)

    def _send(self, frame):
        wire = frame.encode()
        if len(self.send_buffer) + len(wire) > MAX_MESSAGE:
            raise ProtocolError("SDK relay send queue full")
        self.send_buffer.extend(wire)

    def _peer_data(self, data):
        local, remote = self.channel
        self._send(RelayFrame(DATA, remote, local, data if self.peer_length_prefix else data[4:]))

    def _feed_peer(self, data):
        # The TCP peer dispatcher reads its base envelope directly. Adapt it
        # to the common SDK stream consumer without changing the envelope.
        self.peer_buffer.extend(data)
        if len(self.peer_buffer) > MAX_MESSAGE:
            raise ProtocolError("SDK relay peer buffer full")
        if not self.peer_prelude:
            if len(self.peer_buffer) < 5:
                return
            if self.peer_buffer.startswith((b"POST ", b"GET ")):
                if not self._read_peer_request():
                    return
            self.peer_prelude = True
        if self.peer_length_prefix is None:
            if len(self.peer_buffer) < 9:
                return
            self.peer_length_prefix = self.peer_buffer.startswith(b"\x30\x00\x00\x00\x28\x00\x00\x00\xf4")
        prefix = 4 if self.peer_length_prefix else 0
        while len(self.peer_buffer) >= 5 + prefix:
            length = int.from_bytes(self.peer_buffer[:4], "little")
            if not prefix and length == 40 and self.peer_buffer[4] == 0xF4:
                length = 48
            if not 12 <= length <= MAX_MESSAGE - 4:
                self.failure = "peer_envelope_length"
                raise ProtocolError("invalid SDK relay peer envelope length")
            if len(self.peer_buffer) < length + prefix:
                break
            packet = bytes(self.peer_buffer[prefix:length + prefix])
            del self.peer_buffer[:length + prefix]
            self.desktop.feed_reliable(struct.pack("<I", length) + packet)

    def _read_peer_request(self):
        # The virtual connection can begin with the native text POST before
        # the business opening. Its routing headers do not authorize a grant.
        end = self.peer_buffer.find(b"\r\n\r\n")
        if end < 0 and len(self.peer_buffer) <= MAX_PRELUDE:
            return False
        self.failure = "peer_request_format"
        if end < 0 or end > MAX_PRELUDE:
            raise ProtocolError("invalid SDK peer request length")
        lines = bytes(self.peer_buffer[:end]).split(b"\r\n")
        request = lines[0].split()
        if len(request) != 3:
            raise ProtocolError("invalid SDK peer request line")
        fields = {}
        for line in lines[1:]:
            name, colon, value = line.partition(b":")
            name = name.lower()
            if not colon or not re.fullmatch(rb"[a-z0-9-]+", name) or name in fields:
                raise ProtocolError("invalid SDK peer request header")
            fields[name] = value.strip()
        if fields.get(b"upgrade"):
            self.failure = "peer_request_upgrade"
            raise ProtocolError("unsupported SDK peer upgrade request")
        if request[0] == b"GET" and request[1] == b"/getsid":
            self.failure = "peer_request_getsid"
        if request[0] != b"POST" or request[2] not in PEER_POST_VERSIONS + (b"HTTP/1.1",):
            raise ProtocolError("unsupported SDK peer request")
        if fields.get(b"content-length", b"0") != b"0" or b"transfer-encoding" in fields:
            raise ProtocolError("unsupported SDK peer request body")
        del self.peer_buffer[:end + 4]
        self.peer_request_received = True
        self.failure = ""
        return True

    def _feed(self, data):
        for frame in self.stream.feed(data):
            if self.channel is None and frame.command == OPEN and not frame.destination and frame.source:
                self.channel = (1, frame.source)
                self.desktop = SdkDesktopHost(self.registry, token_hex(16), self.capture_factory(), self._peer_data,
                                              established=True, clock=self.clock, allow_route_opening=True)
                self._send(RelayFrame(OPEN, frame.source, 1))
                if frame.body:
                    self._feed_peer(frame.body)
            elif self.channel != (frame.destination, frame.source):
                if frame.command == OPEN and frame.source:
                    self._send(RelayFrame(CLOSE, frame.source, 0))
            elif frame.command == CLOSE:
                self.close()
                break
            elif frame.body:
                self._feed_peer(frame.body)

    def _feed_transport(self, data):
        if self.streaming:
            self._feed(data)
            return
        self.prelude.extend(data)
        if len(self.prelude) < HEADER.size:
            return
        leading = bytes(self.prelude[:6])
        if leading.startswith((b"HTTP/", b"PHSRC")):
            end = self.prelude.find(b"\r\n\r\n")
            if end == -1 and len(self.prelude) <= MAX_PRELUDE:
                return
            status = bytes(self.prelude[:self.prelude.find(b"\r\n")]).split()
            self.failure = "status_format"
            if end != -1 and end <= MAX_PRELUDE and len(status) >= 2 and status[0] in STATUS_VERSIONS:
                if status[1] == b"200":
                    self.failure = ""
                    del self.prelude[:end + 4]
                elif len(status[1]) == 3 and status[1].isdigit():
                    self.failure = "status_" + status[1].decode("ascii")
            if self.failure:
                self.close()
                return
        self.streaming = True
        payload = bytes(self.prelude)
        self.prelude.clear()
        self._feed(payload)

    def tick(self):
        if self.closed:
            return
        if self.sock is None:
            with self._lock:
                result, self._result = self._result, None
            if isinstance(result, str) or (result is None and self.clock() >= self.deadline):
                self.failure = result or "preconnection_timeout"
                self.close()
                return
            if result is None:
                return
            self.sock = result
            self.connected = True
        if self.desktop is not None:
            self.desktop.pump(0)
        elif self.clock() >= self.deadline + 10:
            self.failure = "channel_timeout"
            self.close()
            return
        if self.send_buffer:
            try:
                length = self.sock.send(self.send_buffer)
                del self.send_buffer[:length]
            except (ssl.SSLWantReadError, ssl.SSLWantWriteError):
                pass
        for _ in range(16):
            try:
                data = self.sock.recv(65536)
            except (ssl.SSLWantReadError, ssl.SSLWantWriteError):
                break
            if not data:
                self.failure = "peer_eof"
                self.close()
                break
            self._feed_transport(data)
            if self.closed:
                break

    def close(self):
        with self._lock:
            if self.closed:
                return
            self.closed = True
            result, self._result = self._result, None
        try:
            if self.desktop is not None:
                self.desktop.close()
        finally:
            if result is not None and not isinstance(result, str):
                result.close()
            if self.sock is not None:
                self.sock.close()
                self.sock = None
            self.send_buffer.clear()
            self.peer_buffer.clear()
            self.prelude.clear()

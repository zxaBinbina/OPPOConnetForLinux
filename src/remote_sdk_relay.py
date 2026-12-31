"""PHSRC relay preconnection and its twelve-byte virtual stream framing."""
from collections import Counter
from dataclasses import dataclass, field
import re
import socket
import ssl
import struct
import threading
import time
from secrets import token_hex

from remote_protocol import MAX_MESSAGE, ProtocolError
from remote_sdk_binding import validate_session_name
from remote_sdk_host import SdkDesktopHost

HEADER = struct.Struct("<IHHHH")
OPEN, CLOSE, DATA = 1, 2, 3
COMMAND_NAMES = {OPEN: "open", CLOSE: "close", DATA: "data"}
STATUS_VERSIONS = (b"PHSRC/1.0", b"PHSRC_HTTPS/1.0", b"PHSRC_HTTP/1.0", b"HTTP/1.0", b"HTTP/1.1")
PEER_POST_VERSIONS = (b"PHSRC_HTTPS/1.0", b"PHREMT_HTTPS/1.0", b"PHSRC_HTTP/1.0", b"PHREMT_HTTP/1.0")
MAX_PRELUDE = 16384
MAX_CHANNELS = 4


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


class SdkRelayChannel:
    """Framing and desktop state for one channel on the relay TLS connection."""

    def __init__(self, local, remote, registry, capture_factory, send, clock, data_reply,
                 file_receiver_factory=None, sound_sender_factory=None):
        self.local, self.remote, self.send = local, remote, send
        self.peer_buffer = bytearray()
        self.peer_prelude = False
        self.peer_request_received = False
        self.route_name = None
        self.peer_length_prefix = None
        self.address_confirmed = False
        self.failure = ""
        self.desktop = SdkDesktopHost(registry, token_hex(16), capture_factory(), self._peer_data,
                                      established=True, clock=clock, allow_route_opening=True,
                                      data_reply=data_reply, file_receiver_factory=file_receiver_factory,
                                      sound_sender_factory=sound_sender_factory)

    def _peer_data(self, data):
        self.send(RelayFrame(DATA, self.remote, self.local, data if self.peer_length_prefix else data[4:]))

    def feed(self, data):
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
        route_name = fields.get(b"multichannelsession")
        if route_name is not None and len(route_name) == 32:
            try:
                self.route_name = validate_session_name(route_name)
            except ProtocolError:
                pass
        del self.peer_buffer[:end + 4]
        self.peer_request_received = True
        self.failure = ""
        return True


class SdkRelayPeer:
    def __init__(self, hint, endpoint, registry, capture_factory, *, clock=time.monotonic, events=None,
                 data_reply=None, file_receiver_factory=None, sound_sender_factory=None):
        self.hint, self.endpoint, self.clock = hint, endpoint, clock
        self.registry, self.capture_factory = registry, capture_factory
        self.data_reply = data_reply
        self.file_receiver_factory = file_receiver_factory
        self.sound_sender_factory = sound_sender_factory
        self.request = relay_request(hint)
        self.deadline = clock() + 10
        self.stream = RelayStream()
        self.sock = None
        self.channels = {}
        self.next_channel = 1
        self.events = events if events is not None else Counter()
        self.prelude = bytearray()
        self.streaming = False
        self.send_buffer = bytearray()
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
        return not self.closed and any(channel.desktop.active for channel in self.channels.values())

    @property
    def channel_opened(self):
        return self.next_channel > 1

    def _send(self, frame):
        wire = frame.encode()
        if len(self.send_buffer) + len(wire) > MAX_MESSAGE:
            raise ProtocolError("SDK relay send queue full")
        self.send_buffer.extend(wire)

    def _open_channel(self, remote):
        channel = next((channel for channel in self.channels.values() if channel.remote == remote), None)
        if channel is not None:
            self._send(RelayFrame(OPEN, remote, channel.local))
            return None
        if len(self.channels) >= MAX_CHANNELS or self.next_channel > 65535:
            self.events["forward_channel_refused"] += 1
            self._send(RelayFrame(CLOSE, remote, 0))
            return None
        local = self.next_channel
        self.next_channel += 1
        channel = SdkRelayChannel(local, remote, self.registry, self.capture_factory, self._send,
                                  self.clock, self.data_reply, self.file_receiver_factory, self.sound_sender_factory)
        self.channels[local] = channel
        self._send(RelayFrame(OPEN, remote, local))
        self.events["forward_route_established"] += 1
        return channel

    def _close_channel(self, channel, *, notify=False):
        self.channels.pop(channel.local)
        channel.desktop.detach_relay()
        self.events["forward_channel_ended"] += 1
        if notify:
            self._send(RelayFrame(CLOSE, channel.remote, 0))

    def _feed(self, data):
        for frame in self.stream.feed(data):
            if frame.command == OPEN and not frame.destination and frame.source:
                channel = self._open_channel(frame.source)
            else:
                channel = self.channels.get(frame.destination)
                if frame.command == DATA and not frame.destination:
                    # The peer can write immediately after OPEN, before our
                    # reply has supplied its destination ID. Its source must
                    # already have opened a channel on this relay connection.
                    channel = next((item for item in self.channels.values()
                                    if item.remote == frame.source and not item.address_confirmed), None)
                    if channel is not None:
                        self.events["forward_data_before_open_reply"] += 1
                if channel is None or (frame.source != channel.remote and
                                       (frame.command != CLOSE or frame.source != 0)):
                    command = COMMAND_NAMES[frame.command]
                    if not frame.destination:
                        address = "zero_destination"
                    else:
                        address = "source" if channel is not None else "destination"
                    payload = "with_body" if frame.body else "empty"
                    self.events[f"forward_unmatched_{command}_{address}_{payload}"] += 1
                    continue
                if frame.command == DATA and frame.destination:
                    channel.address_confirmed = True
            if channel is None:
                continue
            if frame.command == CLOSE:
                self.events["forward_peer_closed_channel"] += 1
                self._close_channel(channel)
            elif frame.body:
                desktop = channel.desktop
                request_received = channel.peer_request_received
                bound = desktop.binding is not None
                controls = desktop.opening_controls.copy()
                try:
                    channel.feed(frame.body)
                except ProtocolError:
                    reason = channel.failure or desktop.opening_failure or "peer_protocol"
                    self.events["forward_failure_" + reason] += 1
                    self._close_channel(channel, notify=True)
                if channel.peer_request_received and not request_received:
                    self.events["forward_peer_request"] += 1
                    if channel.route_name is not None:
                        self.events["forward_mp_route"] += 1
                if desktop.binding is not None and not bound:
                    business = 'data' if desktop.data_bound else desktop.binding.plugin
                    self.events['forward_' + business + '_bound'] += 1
                for control, count in (desktop.opening_controls - controls).items():
                    self.events["forward_opening_" + control] += count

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
        for channel in tuple(self.channels.values()):
            try:
                channel.desktop.pump(0)
            except ProtocolError:
                failure = channel.desktop.opening_failure or "desktop_pump"
                self.events["forward_failure_" + failure] += 1
                self._close_channel(channel, notify=True)
        if not self.channel_opened and self.clock() >= self.deadline + 10:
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

    def close(self, *, notify=False):
        with self._lock:
            if self.closed:
                return
            self.closed = True
            result, self._result = self._result, None
        try:
            if notify and self.sock is not None and self.channels:
                # Finish any partially written DATA before sending the virtual
                # CLOSE frames. The TLS socket is nonblocking during shutdown.
                closing = b"".join(RelayFrame(CLOSE, channel.remote, 0).encode()
                                   for channel in self.channels.values())
                try:
                    if self.sock.send(self.send_buffer + closing) == len(self.send_buffer) + len(closing):
                        self.events["forward_close_sent"] += len(self.channels)
                except OSError:
                    pass
            for channel in tuple(self.channels.values()):
                self._close_channel(channel)
        finally:
            if result is not None and not isinstance(result, str):
                result.close()
            if self.sock is not None:
                self.sock.close()
                self.sock = None
            self.send_buffer.clear()
            self.prelude.clear()

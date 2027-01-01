"""Recovered Oray transport and OPPO desktop wire formats.

The SDK login/multiplexing layer is separate from these formats. Receiving a
valid packet does not authenticate a peer or authorize desktop input.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
import binascii
import struct
import sys

try:
    from cryptography.hazmat.primitives import padding, serialization
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "work/remote-python"))
    from cryptography.hazmat.primitives import padding, serialization
from cryptography.hazmat.primitives.asymmetric import padding as rsa_padding, rsa
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305


class ProtocolError(ValueError):
    pass


class KcpTimeout(ProtocolError):
    pass


ORAY_HEADER = struct.Struct("<4sBBBBHHHBBIBBH")
KCP_HEADER = struct.Struct("<BBHIIII")
MAX_DATAGRAM = 65507
MAX_MESSAGE = 8 * 1024 * 1024


@dataclass(frozen=True)
class OrayPacket:
    kind: int
    source: int
    destination: int
    body: bytes = field(default=b"", repr=False)
    sequence: int = 0
    mode: int = 2
    flags: int = 0
    generation: int = 0
    extension_length: int = 0
    capability: int = 0
    auxiliary: int = 0

    def encode(self) -> bytes:
        if len(self.body) > MAX_DATAGRAM - 26 or not 0 <= self.extension_length <= len(self.body):
            raise ProtocolError("invalid Oray body or extension length")
        try:
            head = ORAY_HEADER.pack(b"oray", 3, self.kind, self.mode, 24, len(self.body),
                                    self.source, self.destination, self.flags, self.generation,
                                    self.sequence, self.extension_length, self.capability, self.auxiliary)
        except struct.error as error:
            raise ProtocolError("Oray header field out of range") from error
        data = head + self.body
        return data + struct.pack("<H", binascii.crc_hqx(data, 0))

    @classmethod
    def decode(cls, data: bytes) -> "OrayPacket":
        if not 26 <= len(data) <= MAX_DATAGRAM:
            raise ProtocolError("invalid Oray datagram length")
        magic, version, kind, mode, hlen, blen, src, dst, flags, gen, seq, ext, cap, aux = ORAY_HEADER.unpack_from(data)
        if magic != b"oray" or version != 3 or hlen != 24 or hlen + blen + 2 != len(data):
            raise ProtocolError("unsupported or inconsistent Oray header")
        if ext > blen or binascii.crc_hqx(data[:-2], 0) != int.from_bytes(data[-2:], "little"):
            raise ProtocolError("Oray CRC or extension length mismatch")
        return cls(kind, src, dst, data[24:-2], seq, mode, flags, gen, ext, cap, aux)

    @property
    def extension(self) -> bytes:
        return self.body[-self.extension_length:] if self.extension_length else b""

    @property
    def content(self) -> bytes:
        return self.body[:-self.extension_length] if self.extension_length else self.body


@dataclass(frozen=True)
class Handshake:
    public_key: bytes = field(default=b"", repr=False)
    wrapped_key: bytes = field(default=b"", repr=False)
    key_length: int = 0
    tail: bytes = field(default=b"", repr=False)

    @classmethod
    def decode(cls, packet: OrayPacket) -> "Handshake":
        data = packet.content
        if packet.kind in (0x04, 0xFB):
            if len(data) < 6:
                raise ProtocolError("truncated RSA handshake")
            pem_len, wrapped_len, key_len = struct.unpack_from("<HHH", data)
            if not 1 <= pem_len <= 8192 or wrapped_len > 1024 or 6 + pem_len + wrapped_len > len(data):
                raise ProtocolError("invalid RSA handshake lengths")
            pem = data[6:6 + pem_len]
            try:
                public = serialization.load_pem_public_key(pem)
            except (ValueError, TypeError) as error:
                raise ProtocolError("invalid handshake public key") from error
            if not isinstance(public, rsa.RSAPublicKey) or not 1024 <= public.key_size <= 4096:
                raise ProtocolError("unsupported handshake key")
            if packet.kind == 0x04 and (wrapped_len or key_len):
                raise ProtocolError("unexpected wrapped key in connect request")
            if packet.kind == 0xFB and (key_len != 32 or not wrapped_len):
                raise ProtocolError("unsupported response key length")
            end = 6 + pem_len + wrapped_len
            return cls(pem, data[6 + pem_len:end], key_len, data[end:])
        if packet.kind == 0x06:
            if len(data) < 4:
                raise ProtocolError("truncated connect acknowledgement")
            wrapped_len, key_len = struct.unpack_from("<HH", data)
            if key_len != 32 or not 1 <= wrapped_len <= 1024 or 4 + wrapped_len > len(data):
                raise ProtocolError("invalid connect acknowledgement")
            return cls(b"", data[4:4 + wrapped_len], key_len, data[4 + wrapped_len:])
        raise ProtocolError("not an Oray handshake")

    def encode(self, kind: int) -> bytes:
        if kind in (0x04, 0xFB):
            return struct.pack("<HHH", len(self.public_key), len(self.wrapped_key),
                               self.key_length) + self.public_key + self.wrapped_key + self.tail
        if kind == 0x06:
            return struct.pack("<HH", len(self.wrapped_key), self.key_length) + self.wrapped_key + self.tail
        raise ProtocolError("not an Oray handshake")


def generate_transport_key():
    """The observed Oray handshake uses RSA-1024 / PKCS#1 v1.5 (not cloud OAEP)."""
    return rsa.generate_private_key(public_exponent=65537, key_size=1024)


def wrap_transport_key(public_pem: bytes, key: bytes) -> bytes:
    if len(key) != 32:
        raise ProtocolError("Oray symmetric key must have 32 bytes")
    public = serialization.load_pem_public_key(public_pem)
    if not isinstance(public, rsa.RSAPublicKey):
        raise ProtocolError("Oray requires RSA")
    return public.encrypt(key, rsa_padding.PKCS1v15())


def unwrap_transport_key(private, wrapped: bytes) -> bytes:
    try:
        key = private.decrypt(wrapped, rsa_padding.PKCS1v15())
    except ValueError as error:
        raise ProtocolError("invalid wrapped transport key") from error
    if len(key) != 32:
        raise ProtocolError("invalid unwrapped key length")
    return key


class TransportCrypto:
    """One direction of a negotiated channel; keys are never part of status."""

    def __init__(self, key: bytes, kind: int, *, nonce: bytes | None = None):
        if len(key) != 32 or kind not in (1, 2):
            raise ProtocolError("unsupported Oray cipher or key length")
        if kind == 2 and (nonce is None or len(nonce) != 12):
            # IV initialization belongs to a versioned transport profile.
            raise ProtocolError("ChaCha IV initialization must be established")
        self._key, self.kind, self._nonce = key, kind, nonce

    @classmethod
    def oppo_17_100_15(cls, key: bytes, kind: int) -> "TransportCrypto":
        """Pinned SDK 3.0.0.33205: EVP resets/zero-allocates cipher data each call."""
        return cls(key, kind, nonce=bytes(12) if kind == 2 else None)

    def encrypt(self, data: bytes) -> bytes:
        if self.kind == 2:
            return ChaCha20Poly1305(self._key).encrypt(self._nonce, data, self._key)
        padder = padding.PKCS7(128).padder()
        padded = padder.update(data) + padder.finalize()
        cipher = Cipher(algorithms.AES(self._key), modes.ECB()).encryptor()
        return cipher.update(padded) + cipher.finalize()

    def decrypt(self, data: bytes) -> bytes:
        try:
            if self.kind == 2:
                return ChaCha20Poly1305(self._key).decrypt(self._nonce, data, self._key)
            if not data or len(data) % 16:
                raise ProtocolError("invalid AES block length")
            cipher = Cipher(algorithms.AES(self._key), modes.ECB()).decryptor()
            plain = cipher.update(data) + cipher.finalize()
            unpadder = padding.PKCS7(128).unpadder()
            return unpadder.update(plain) + unpadder.finalize()
        except Exception as error:
            raise ProtocolError("transport decryption failed") from error


def seqdiff(a: int, b: int) -> int:
    return ((a - b + 0x80000000) & 0xFFFFFFFF) - 0x80000000


@dataclass
class KcpSegment:
    command: int
    fragment: int = 0
    window: int = 128
    timestamp: int = 0
    sequence: int = 0
    unacknowledged: int = 0
    data: bytes = field(default=b"", repr=False)
    resend_at: int = 0
    transmissions: int = 0
    fast_ack: int = 0

    def encode(self) -> bytes:
        return KCP_HEADER.pack(self.command, self.fragment, self.window, self.timestamp & 0xFFFFFFFF,
                               self.sequence & 0xFFFFFFFF, self.unacknowledged & 0xFFFFFFFF,
                               len(self.data)) + self.data

    @classmethod
    def decode_many(cls, data: bytes) -> list["KcpSegment"]:
        result, offset = [], 0
        while offset < len(data):
            if len(data) - offset < 20:
                raise ProtocolError("truncated private KCP header")
            cmd, frg, wnd, ts, sn, una, length = KCP_HEADER.unpack_from(data, offset)
            offset += 20
            if cmd not in (0x51, 0x52, 0x53, 0x54) or length > len(data) - offset:
                raise ProtocolError("invalid private KCP segment")
            if cmd != 0x51 and (length or frg):
                raise ProtocolError("data in KCP control segment")
            result.append(cls(cmd, frg, wnd, ts, sn, una, data[offset:offset + length]))
            offset += length
        return result


class KcpStream:
    """Bounded KCP with the recovered 20-byte, conv-less header.

    Timers/window/MTU are explicit. This implements the ordinary KCP reliability
    rules; the SDK's complete flush tuning still needs a runtime comparison.
    stream_mode sends zero-fragment segments as in the successful phone trace.
    Its receive results are byte chunks, to feed a separate business parser.
    """

    def __init__(self, *, mtu=1358, window=128, max_pending=MAX_MESSAGE, stream_mode=False):
        if (type(stream_mode) is not bool or not 40 <= mtu <= 1374
                or not 1 <= window <= (65535 if stream_mode else 255)):
            raise ProtocolError("invalid KCP parameters")
        self.mtu, self.window, self.max_pending = mtu, window, max_pending
        self.stream_mode = stream_mode
        self.remote_window = window
        self.send_next = self.receive_next = 0
        self._queued = deque()
        self._sent: dict[int, KcpSegment] = {}
        self._received: dict[int, KcpSegment] = {}
        self._ready = deque()
        self._acks = []
        self._control = deque()
        self._pending_bytes = 0
        self._receive_bytes = 0
        self._rto = 200
        self._srtt = 0
        self._rttvar = 0
        self._probe_at = 0

    def send(self, data: bytes):
        if self.stream_mode and not data:
            return
        size = self.mtu - 20
        count = max(1, (len(data) + size - 1) // size)
        if ((not self.stream_mode and count > self.window) or self._pending_bytes + len(data) > self.max_pending
                or len(self._queued) + len(self._sent) + count > 4096):
            raise ProtocolError("KCP send queue or fragment limit exceeded")
        for i in range(count):
            fragment = 0 if self.stream_mode else count - i - 1
            self._queued.append(KcpSegment(0x51, fragment, data=data[i * size:(i + 1) * size]))
        self._pending_bytes += len(data)

    def _acknowledge(self, sequence: int):
        segment = self._sent.pop(sequence, None)
        if segment:
            self._pending_bytes -= len(segment.data)

    def input(self, data: bytes, now: int):
        segments = KcpSegment.decode_many(data)
        latest_ack = None
        for segment in segments:
            self.remote_window = segment.window
            for sn in tuple(self._sent):
                if seqdiff(segment.unacknowledged, sn) > 0:
                    self._acknowledge(sn)
            if segment.command == 0x52:
                if segment.sequence in self._sent:
                    rtt = seqdiff(now, segment.timestamp)
                    if rtt >= 0:
                        if not self._srtt:
                            self._srtt, self._rttvar = max(rtt, 1), rtt // 2
                        else:
                            self._rttvar = (3 * self._rttvar + abs(rtt - self._srtt)) // 4
                            self._srtt = (7 * self._srtt + rtt) // 8
                        self._rto = max(50, min(2000, self._srtt + max(10, 4 * self._rttvar)))
                    self._acknowledge(segment.sequence)
                    if latest_ack is None or seqdiff(segment.sequence, latest_ack.sequence) > 0:
                        latest_ack = segment
            elif segment.command == 0x53:
                self._control.append(KcpSegment(0x54))
            elif segment.command == 0x51:
                distance = seqdiff(segment.sequence, self.receive_next)
                if distance < self.window:
                    if len(self._acks) >= 4096:
                        raise ProtocolError("KCP acknowledgement queue full")
                    self._acks.append((segment.sequence, segment.timestamp))
                    if distance >= 0 and segment.sequence not in self._received:
                        if segment.fragment >= self.window or self._receive_bytes + len(segment.data) > self.max_pending:
                            raise ProtocolError("KCP receive queue full")
                        self._received[segment.sequence] = segment
                        self._receive_bytes += len(segment.data)
        if latest_ack is not None:
            # One datagram is one observation of a gap. The ACK must also
            # refer to a send time at least as recent as the last retransmit.
            for sn, pending in self._sent.items():
                if seqdiff(latest_ack.sequence, sn) > 0 and seqdiff(latest_ack.timestamp, pending.timestamp) >= 0:
                    pending.fast_ack += 1
        while self.receive_next in self._received and len(self._ready) < self.window:
            self._ready.append(self._received.pop(self.receive_next))
            self.receive_next = (self.receive_next + 1) & 0xFFFFFFFF

    def receive(self) -> bytes | None:
        if not self._ready or len(self._ready) <= self._ready[0].fragment:
            return None
        count = self._ready[0].fragment + 1
        if any(self._ready[i].fragment != count - i - 1 for i in range(count)):
            raise ProtocolError("inconsistent KCP fragment chain")
        data = b"".join(self._ready.popleft().data for _ in range(count))
        self._receive_bytes -= len(data)
        while self.receive_next in self._received and len(self._ready) < self.window:
            self._ready.append(self._received.pop(self.receive_next))
            self.receive_next = (self.receive_next + 1) & 0xFFFFFFFF
        return data

    def flush(self, now: int) -> list[bytes]:
        output = []
        available = max(0, self.window - len(self._ready))
        while self._acks:
            sn, ts = self._acks.pop()
            output.append(KcpSegment(0x52, window=available, timestamp=ts,
                                     sequence=sn, unacknowledged=self.receive_next).encode())
        while self._control:
            segment = self._control.popleft()
            segment.window, segment.unacknowledged = available, self.receive_next
            output.append(segment.encode())
        if not self.remote_window and (not self._probe_at or seqdiff(now, self._probe_at) >= 0):
            output.append(KcpSegment(0x53, window=available, unacknowledged=self.receive_next).encode())
            self._probe_at = (now + 7000) & 0xFFFFFFFF
        while self._queued and len(self._sent) < min(self.window, self.remote_window):
            segment = self._queued.popleft()
            segment.sequence = self.send_next
            self.send_next = (self.send_next + 1) & 0xFFFFFFFF
            self._sent[segment.sequence] = segment
        for segment in self._sent.values():
            if segment.transmissions == 0 or seqdiff(now, segment.resend_at) >= 0 or segment.fast_ack >= 2:
                if segment.transmissions >= 20:
                    raise KcpTimeout("KCP peer timed out")
                segment.timestamp = now
                segment.window, segment.unacknowledged = available, self.receive_next
                segment.resend_at = (now + min(4000, self._rto * (1 + segment.transmissions))) & 0xFFFFFFFF
                segment.transmissions += 1
                segment.fast_ack = 0
                output.append(segment.encode())
        # KCP permits several segments per transport packet.
        packets, packet = [], bytearray()
        for segment in output:
            if packet and len(packet) + len(segment) > self.mtu:
                packets.append(bytes(packet))
                packet.clear()
            packet.extend(segment)
        if packet:
            packets.append(bytes(packet))
        return packets


NESTED_DESKTOP_GROUPS = frozenset((0x01, 0x07, 0x0C, 0x19, 0x20, 0x30, 0xF2))
COMPRESSED_IMAGE_TYPES = frozenset((0x02, 0x08, 0x09, 0x0A, 0x0B))
POINTER_MESSAGE = 0x03
KEYBOARD_MESSAGE = 0x04
TEXT_MESSAGE = 0x1F
LOCK_STATE_MESSAGE = 0x50
POINTER_MODE_MESSAGE = 0x4A


@dataclass(frozen=True)
class DesktopMessage:
    # None denotes the single 8-byte header used by keyboard, text and mouse.
    group: int | None
    kind: int
    body: bytes = field(default=b"", repr=False)
    header_flags: bytes = field(default=bytes(3), repr=False)
    group_flags: bytes = field(default=bytes(3), repr=False)
    # DesktopMonitorServer's compressed-image constructor allocates four bytes
    # beyond the inner length. They are outside the codec payload, not another
    # message. Preserve them when replaying official buffers.
    trailer: bytes = field(default=b"", repr=False)

    def encode(self) -> bytes:
        header_size = 8 if self.group is None else 16
        if (len(self.body) + len(self.trailer) > MAX_MESSAGE - header_size or not 0 <= self.kind <= 255
                or len(self.header_flags) != 3 or len(self.group_flags) != 3):
            raise ProtocolError("desktop message limit exceeded")
        if self.trailer and not (self.group == 0x01 and self.kind in COMPRESSED_IMAGE_TYPES
                                 and len(self.body) >= 8 and len(self.trailer) == 4):
            raise ProtocolError("unsupported desktop message trailer")
        inner = struct.pack("<IB3s", len(self.body), self.kind, self.header_flags) + self.body
        if self.group is None:
            if self.kind in NESTED_DESKTOP_GROUPS:
                raise ProtocolError("desktop group requires a nested header")
            return inner
        if self.group not in NESTED_DESKTOP_GROUPS:
            raise ProtocolError("unsupported nested desktop group")
        return struct.pack("<IB3s", len(inner) + len(self.trailer), self.group, self.group_flags) + inner + self.trailer

    @classmethod
    def decode(cls, data: bytes) -> "DesktopMessage":
        if not 8 <= len(data) <= MAX_MESSAGE:
            raise ProtocolError("invalid desktop message length")
        outer, group = struct.unpack_from("<IB", data)
        if outer != len(data) - 8:
            raise ProtocolError("inconsistent desktop length")
        if group not in NESTED_DESKTOP_GROUPS:
            return cls(None, group, data[8:], data[5:8])
        if len(data) < 16:
            raise ProtocolError("truncated nested desktop header")
        inner, kind = struct.unpack_from("<IB", data, 8)
        trailer_length = len(data) - 16 - inner
        if trailer_length != 0 and not (group == 0x01 and kind in COMPRESSED_IMAGE_TYPES
                                        and inner >= 8 and trailer_length == 4):
            raise ProtocolError("inconsistent nested desktop lengths")
        return cls(group, kind, data[16:16 + inner], data[13:16], data[5:8], data[16 + inner:])

    @property
    def type_label(self) -> str:
        return (f"{self.group:02x} " if self.group is not None else "") + f"{self.kind:02x}"


class DesktopStream:
    def __init__(self):
        self._buffer = bytearray()

    @property
    def has_pending(self):
        return bool(self._buffer)

    def feed(self, data: bytes) -> list[DesktopMessage]:
        if len(self._buffer) + len(data) > MAX_MESSAGE:
            raise ProtocolError("desktop stream buffer limit exceeded")
        self._buffer.extend(data)
        messages = []
        while len(self._buffer) >= 8:
            length = struct.unpack_from("<I", self._buffer)[0]
            if not 0 <= length <= MAX_MESSAGE - 8:
                raise ProtocolError("invalid desktop outer length")
            if self._buffer[4] in NESTED_DESKTOP_GROUPS and length < 8:
                raise ProtocolError("truncated nested desktop header")
            if len(self._buffer) < length + 8:
                break
            messages.append(DesktopMessage.decode(bytes(self._buffer[:length + 8])))
            del self._buffer[:length + 8]
        return messages


def decode_input(message: DesktopMessage) -> dict | None:
    """Decode only established input semantics; unknown mode bits stay raw."""
    data = message.body
    if message.group is None and message.kind == KEYBOARD_MESSAGE:
        if len(data) < 4:
            raise ProtocolError("truncated keyboard input")
        vk, opaque, flags = struct.unpack_from("<BBH", data)
        return {"type": "key", "vk": vk, "opaque": opaque, "flags": flags,
                "pressed": not bool(flags & 1), "toggle_sync": bool(flags & 0x400),
                "toggle_on": bool(flags & 0x200)}
    if message.group is None and message.kind == TEXT_MESSAGE:
        if len(data) < 4:
            raise ProtocolError("truncated text input")
        count = struct.unpack_from("<I", data)[0]
        if count > 65536 or len(data) < 4 + count * 2:
            raise ProtocolError("invalid UTF-16 input length")
        try:
            text = data[4:4 + count * 2].decode("utf-16-le")
        except UnicodeDecodeError as error:
            raise ProtocolError("invalid UTF-16 input") from error
        return {"type": "text", "text": text}
    if message.group is None and message.kind == POINTER_MESSAGE:
        if len(data) < 8:
            raise ProtocolError("truncated pointer input")
        opcode, extra1, extra2, flags, x, y = struct.unpack_from("<BBBBhh", data)
        return {"type": "pointer", "opcode": opcode, "extra": (extra1, extra2),
                "flags": flags, "x": x, "y": y, "wheel": struct.unpack_from("<b", data, 2)[0]}
    if message.group == 0xF2 and message.kind in (LOCK_STATE_MESSAGE, POINTER_MODE_MESSAGE):
        if len(data) < 4:
            raise ProtocolError("truncated input/mode control")
        names = {LOCK_STATE_MESSAGE: "lock_state", POINTER_MODE_MESSAGE: "pointer_mode"}
        return {"type": names[message.kind], "value": struct.unpack_from("<I", data)[0]}
    if message.group == 0xF2 and message.kind == 0x4C:
        if len(data) < 12:
            raise ProtocolError("truncated pointer origin configuration")
        sensitivity, x, y = struct.unpack_from('<III', data)
        return {"type": "pointer_origin", "sensitivity": sensitivity, "x": x, "y": y}
    if message.group == 1 and message.kind == 0xB4:
        if len(data) < 4:
            raise ProtocolError("truncated desktop stream selection")
        return {"type": "desktop_mode", "value": struct.unpack_from("<I", data)[0]}
    return None


def normalized_pointer(x: int, y: int, width: int, height: int) -> tuple[float, float]:
    if width <= 0 or height <= 0 or not 0 <= x <= 32767 or not 0 <= y <= 32767:
        raise ProtocolError("invalid absolute pointer coordinates")
    return min(width - 1, x * width / 32767), min(height - 1, y * height / 32767)


def image_info(width: int, height: int, *, display_params=(0, 0, 0), bpp=32) -> DesktopMessage:
    if not 1 <= width <= 65535 or not 1 <= height <= 65535:
        raise ProtocolError("invalid image dimensions")
    return DesktopMessage(0x01, 0x0C, struct.pack("<HHIIIB3x", width, height, *display_params, bpp))


def rtun_probe(address: str, port: int, *, public_address: str | None = None, public_port: int = 0) -> bytes:
    """The captured 116-byte RTUN IPv4 branch (network IP / LE port)."""
    import ipaddress
    if (type(port) is not int or not 1 <= port <= 65535
            or type(public_port) is not int or not 0 <= public_port <= 65535
            or (public_address is None) != (public_port == 0)):
        raise ProtocolError("invalid RTUN port")
    data = bytearray(116)
    data[:20] = b"rtunoray.remote.p2p\0"
    try:
        struct.pack_into("<4sH", data, 20, ipaddress.IPv4Address(address).packed, port)
        if public_address is not None:
            struct.pack_into("<4sH", data, 28, ipaddress.IPv4Address(public_address).packed, public_port)
    except ValueError:
        raise ProtocolError("invalid RTUN IPv4 address") from None
    return bytes(data)

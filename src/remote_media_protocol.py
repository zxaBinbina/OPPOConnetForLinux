"""Pinned traditional desktop media for OPPO 17.100.15 / SDK 3.0.0.33205.

These are desktop business buffers, after SDK session authorization and framing.
They do not implement login, authenticate a controller, or open a desktop Portal.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import struct

from remote_protocol import COMPRESSED_IMAGE_TYPES, DesktopMessage, MAX_MESSAGE, ProtocolError

H264_HEADER = struct.Struct("<IIIIHBB")
VPX_H264_HEADER = struct.Struct("<IHHIBBBBI")
IMAGE_RECTANGLE = struct.Struct("<4H")
FRAME_FEEDBACK = struct.Struct("<6I")
MAX_ACCESS_UNIT = 2 * 1024 * 1024


def _uint(value, bits, label):
    if type(value) is not int or not 0 <= value < 1 << bits:
        raise ProtocolError("invalid " + label)


def frame_end(marker: int = 0) -> DesktopMessage:
    """The 16-byte IMAGE_FRAME_END template; marker is inner header byte 14."""
    _uint(marker, 8, "frame-end marker")
    return DesktopMessage(0x01, 0x0F, header_flags=bytes((0, marker, 0)))


@dataclass(frozen=True)
class H264AccessUnit:
    width: int
    height: int
    frame_id: int
    keyframe: bool
    data: bytes = field(repr=False)
    display_flags: int = 0
    encoder_flags: int = 0

    def encode(self) -> bytes:
        for value, bits, label in ((self.width, 32, "H.264 width"), (self.height, 32, "H.264 height"),
                                   (self.frame_id, 16, "H.264 frame ID"),
                                   (self.display_flags, 32, "H.264 display flags"),
                                   (self.encoder_flags, 8, "H.264 encoder flags")):
            _uint(value, bits, label)
        if (not 1 <= self.width <= 65535 or not 1 <= self.height <= 65535
                or type(self.keyframe) is not bool or not isinstance(self.data, bytes)
                or not 4 <= len(self.data) <= MAX_ACCESS_UNIT
                or not self.data.startswith((b"\0\0\1", b"\0\0\0\1"))):
            raise ProtocolError("invalid Annex-B H.264 access unit")
        # OpenH264Encoder writes the marker, geometry, a display field and a
        # wrapping 16-bit frame ID. Offset 19 remains an opaque encoder byte.
        return H264_HEADER.pack(0x7FFF, self.width, self.height, self.display_flags,
                                self.frame_id, self.keyframe, self.encoder_flags) + self.data

    @classmethod
    def decode(cls, data: bytes) -> H264AccessUnit:
        if not H264_HEADER.size + 4 <= len(data) <= H264_HEADER.size + MAX_ACCESS_UNIT:
            raise ProtocolError("invalid private H.264 frame length")
        marker, width, height, display, frame_id, keyframe, flags = H264_HEADER.unpack_from(data)
        if marker != 0x7FFF or keyframe not in (0, 1):
            raise ProtocolError("unsupported private H.264 header")
        frame = cls(width, height, frame_id, bool(keyframe), data[H264_HEADER.size:], display, flags)
        frame.encode()
        return frame


@dataclass(frozen=True)
class VpxH264AccessUnit:
    """The phone-selected 01/0a container, codec 3, header revision 1.1.

    Geometry, frame ID and payload length are confirmed by the successful live
    trace and codec consumers. Mode/color bytes retain their original values.
    """
    width: int
    height: int
    frame_id: int
    keyframe: bool
    data: bytes = field(repr=False)
    encoding_mode: int = 3
    color_flags: int = 1

    def encode(self) -> bytes:
        for value, bits, label in ((self.width, 16, "VPX width"), (self.height, 16, "VPX height"),
                                   (self.frame_id, 32, "VPX frame ID"),
                                   (self.encoding_mode, 8, "VPX encoding mode"),
                                   (self.color_flags, 8, "VPX color flags")):
            _uint(value, bits, label)
        # Reuse the validated H.264 byte/geometry checks without truncating the
        # container's independently defined 32-bit frame counter.
        H264AccessUnit(self.width, self.height, self.frame_id & 0xFFFF,
                        self.keyframe, self.data).encode()
        return VPX_H264_HEADER.pack(0x01010000, self.width, self.height, self.frame_id,
                                    3, self.keyframe, self.encoding_mode, self.color_flags, len(self.data)) + self.data

    @classmethod
    def decode(cls, data: bytes) -> VpxH264AccessUnit:
        if not VPX_H264_HEADER.size + 4 <= len(data) <= VPX_H264_HEADER.size + MAX_ACCESS_UNIT:
            raise ProtocolError("invalid VPX H.264 frame length")
        revision, width, height, frame_id, codec, keyframe, mode, flags, length = VPX_H264_HEADER.unpack_from(data)
        if revision != 0x01010000 or codec != 3 or keyframe not in (0, 1) or length != len(data) - 20:
            raise ProtocolError("unsupported or inconsistent VPX H.264 header")
        frame = cls(width, height, frame_id, bool(keyframe), data[20:], mode, flags)
        frame.encode()
        return frame


@dataclass(frozen=True)
class ImageFrame:
    kind: int
    rectangle: tuple[int, int, int, int]
    payload: bytes = field(repr=False)
    trailer: bytes = field(default=bytes(4), repr=False)
    header_flags: bytes = field(default=bytes(3), repr=False)
    group_flags: bytes = field(default=bytes(3), repr=False)

    def message(self) -> DesktopMessage:
        if self.kind not in COMPRESSED_IMAGE_TYPES or len(self.rectangle) != 4:
            raise ProtocolError("unsupported compressed image frame")
        for value in self.rectangle:
            _uint(value, 16, "image rectangle")
        left, top, right, bottom = self.rectangle
        if (left >= right or top >= bottom or not isinstance(self.payload, bytes)
                or not self.payload or len(self.payload) > MAX_MESSAGE - 28):
            raise ProtocolError("invalid compressed image rectangle or payload")
        message = DesktopMessage(0x01, self.kind, IMAGE_RECTANGLE.pack(*self.rectangle) + self.payload,
                                 self.header_flags, self.group_flags, self.trailer)
        message.encode()
        return message

    @classmethod
    def decode(cls, message: DesktopMessage) -> ImageFrame:
        if message.group != 0x01 or message.kind not in COMPRESSED_IMAGE_TYPES or len(message.body) <= 8:
            raise ProtocolError("not a compressed image frame")
        frame = cls(message.kind, IMAGE_RECTANGLE.unpack_from(message.body), message.body[8:],
                    message.trailer, message.header_flags, message.group_flags)
        frame.message()
        return frame

    @classmethod
    def h264(cls, frame: H264AccessUnit) -> ImageFrame:
        return cls(0x09, (0, 0, frame.width, frame.height), frame.encode())

    @classmethod
    def vpx_h264(cls, frame: VpxH264AccessUnit) -> ImageFrame:
        return cls(0x0A, (0, 0, frame.width, frame.height), frame.encode())


@dataclass(frozen=True)
class FrameFeedback:
    frame_id: int
    counter: int = 0
    parameter: int = 0
    decode_time_ms: int = 0
    profile: int = 0x180003
    reserved: int = 0
    group_flags: bytes = field(default=bytes(3), repr=False)

    def message(self) -> DesktopMessage:
        values = (self.counter, self.parameter, self.decode_time_ms, self.profile, self.frame_id, self.reserved)
        for value in values:
            _uint(value, 32, "frame feedback field")
        message = DesktopMessage(0x01, 0x19, FRAME_FEEDBACK.pack(*values), group_flags=self.group_flags)
        message.encode()
        return message

    @classmethod
    def decode(cls, message: DesktopMessage) -> FrameFeedback:
        if message.group != 0x01 or message.kind != 0x19 or len(message.body) != FRAME_FEEDBACK.size:
            raise ProtocolError("invalid frame feedback")
        counter, parameter, duration, profile, frame_id, reserved = FRAME_FEEDBACK.unpack(message.body)
        return cls(frame_id, counter, parameter, duration, profile, reserved, message.group_flags)

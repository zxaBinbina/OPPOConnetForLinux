"""Desktop controls shared by the Android controller and Windows host."""

from dataclasses import dataclass, replace
import struct

from remote_protocol import DesktopMessage
from remote_media_protocol import VIDEO_CODECS

KEY_MOUSE_AUTH = (0xF2, 0x4D)
CONTROL_MODE = {(0x01, 0x1C), (0xF2, 0x1C)}
QUALITY = {(0x01, 0x17), (0x01, 0x1D)}
SIZE_LIMIT = (0xF2, 0x1B)
FPS_LIMIT = (0x01, 0x34)
VIDEO_CONTROLS = QUALITY | {SIZE_LIMIT, FPS_LIMIT}
MAX_FPS = 60
SCREEN_LIST = (0xF2, 0x14)
SCREEN_SWITCH = (0xF2, 0x12)
PRIVACY = {(0xF2, 0x0C), (0xF2, 0x0D), (0xF2, 0x0E)}


def keyboard_authorization_reply(message):
    if (message.group, message.kind) == KEY_MOUSE_AUTH and len(message.body) == 8:
        return DesktopMessage(*KEY_MOUSE_AUTH, message.body[:4] + bytes(4))
    return None


def desktop_power_action(message):
    if message.group is not None or message.kind != 6 or len(message.body) != 8:
        return None
    # The SysMgr request has its own header with zero flags and zero length.
    if message.header_flags != b'\x06\0\0' or message.body[:4] != bytes(4) or message.body[5:] != bytes(3):
        return None
    return {1: 'poweroff', 2: 'reboot'}.get(message.body[4])


@dataclass(frozen=True)
class VideoProfile:
    fps: int = 30
    max_width: int = 1600
    max_height: int = 1600
    codec: str = 'h264'
    monochrome: bool = False
    legacy: bool = False

    def native(self):
        return dict(fps=self.fps, max_width=self.max_width, max_height=self.max_height,
                    codec=self.codec, monochrome=self.monochrome)

    def fallback(self):
        return VideoProfile(min(self.fps, 30), min(self.max_width, 1600), min(self.max_height, 1600),
                            legacy=self.legacy)


def max_fps_report():
    return DesktopMessage(1, 0x3A, struct.pack('<II', MAX_FPS, 0))


def desktop_video_request(message, profile=VideoProfile()):
    """Return the next bounded profile and optional kbit/s value, without applying input."""
    tag = (message.group, message.kind)
    if tag == SIZE_LIMIT and len(message.body) == 8:
        w, h, enabled = struct.unpack('<HHB3x', message.body)
        if message.body[5:] != bytes(3) or enabled > 1:
            return None
        if not enabled:
            return replace(profile, max_width=3840, max_height=2160), None
        w, h = max(w, h), min(w, h)
        if 64 <= h <= 2160 and w <= 3840:
            return replace(profile, max_width=w, max_height=h), None
        return None
    if tag == FPS_LIMIT and len(message.body) == 12:
        fps, kind, enabled = struct.unpack('<III', message.body)
        if kind != 1 or enabled > 1 or fps > MAX_FPS or (not fps and enabled):
            return None
        return replace(profile, fps=fps if enabled else 30), None
    if tag == (0x01, 0x17) and len(message.body) == 4:
        encoding, quality, flag = struct.unpack('<BBH', message.body)
        if encoding == 9 and quality == 15 and flag in (0, 1):
            return replace(profile, codec='h264', monochrome=False, legacy=True), 5000 if flag else 2400
        return None
    if tag != (0x01, 0x1D) or len(message.body) < 8:
        return None
    size, = struct.unpack_from('<I', message.body)
    if not 0 < size <= 256 or len(message.body) != size + 8 or message.body[-4:] != bytes(4):
        return None
    try:
        items = message.body[4:4 + size].decode('ascii').removesuffix(';').split(';')
        params = dict(item.split('=', 1) for item in items)
    except (UnicodeError, ValueError):
        return None
    # Only single-layer presets emitted by the controller. No custom pipeline strings.
    codec = next((name for name, number in VIDEO_CODECS.items() if str(number) == params.get('encoding')), None)
    if (not codec or len(items) != len(params) or set(params) - {'layer', 'encoding', 'format', 'mode'}
            or params.get('layer') != '1' or params.get('format') not in ('0', '1', '2')
            or params.get('mode', '3') not in ('1', '2', '3', '4', '5')):
        return None
    mono = params['format'] == '0'
    kbps = 2400 if mono or params.get('mode') == '4' else 8000 if params.get('mode') == '5' else 5000
    return replace(profile, codec=codec, monochrome=mono, legacy=False), kbps


def desktop_capture_bitrate(message):
    request = desktop_video_request(message)
    return request[1] if request else None


def screen_catalog(screens):
    records = bytearray()
    names = bytearray()
    for index, (width, height) in enumerate(screens):
        name = f'Display {index + 1}'.encode('ascii')
        # The API switches by index. Linux input uses the selected Portal
        # node's logical coordinates, independently of these display records.
        records.extend(struct.pack('<4iBBH', 0, 0, width, height, index, len(name), 0))
        names.extend(name)
    return DesktopMessage(0xF2, 0x15, bytes((len(screens), 0, 0, 0)) + records + names)


def screen_switch_result(success):
    return DesktopMessage(0xF2, 0x13, struct.pack('<I', int(success)))

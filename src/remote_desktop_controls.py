"""Desktop controls shared by the Android controller and Windows host."""

import struct

from remote_protocol import DesktopMessage

KEY_MOUSE_AUTH = (0xF2, 0x4D)
CONTROL_MODE = {(0x01, 0x1C), (0xF2, 0x1C)}
QUALITY = {(0x01, 0x17), (0x01, 0x1D)}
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


def desktop_capture_bitrate(message):
    """Translate the APK's desktop presets to Linux H.264 bitrates in kbit/s."""
    if (message.group, message.kind) == (0x01, 0x17) and len(message.body) == 4:
        encoding, quality, flag = struct.unpack('<BBH', message.body)
        if encoding == 9 and quality == 15 and flag in (0, 1):
            return 5000 if flag else 2400
        return None
    if (message.group, message.kind) != (0x01, 0x1D) or len(message.body) < 8:
        return None
    size, = struct.unpack_from('<I', message.body)
    if not 0 < size <= 256 or len(message.body) != size + 8 or message.body[-4:] != bytes(4):
        return None
    try:
        params = dict(item.split('=', 1) for item in message.body[4:4 + size].decode('ascii').rstrip(';').split(';'))
    except (UnicodeError, ValueError):
        return None
    if params.get('layer') != '1':
        return None
    if params.get('format') == '0' or params.get('mode') == '4':
        return 2400  # Smooth
    if params.get('mode') == '5':
        return 8000  # HD
    if params.get('format') in ('1', '2'):
        return 5000
    return None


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

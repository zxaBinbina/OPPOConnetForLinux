"""Translate recovered Windows input to an authorized Linux desktop session."""
from pathlib import Path
import csv
import math
import struct
import time

from remote_protocol import DesktopMessage, ProtocolError, decode_input, normalized_pointer

CONTROL_KEYS = {29, 97}
SHIFT_KEYS = {42, 54}
ALT_KEYS = {56, 100}
META_KEYS = {125, 126}
MODIFIER_KEYS = CONTROL_KEYS | SHIFT_KEYS | ALT_KEYS | META_KEYS
LOCK_KEYS = {0x90: (69, "numlock"), 0x14: (58, "capslock"), 0x91: (70, "scrolllock")}
# These evdev positions yield XF86 shortcuts in the default XKB layout.
FUNCTION_KEYSYMS = {vk: 0xFFBE + vk - 0x70 for vk in (*range(0x7C, 0x82), *range(0x83, 0x86))}


def keyboard_indicator(keycode, directory=Path("/sys/class/leds")):
    """Consult Linux's keyboard LEDs only. Missing or conflicting states are unknown."""
    label = next((name for code, name in LOCK_KEYS.values() if code == keycode), None)
    if not label:
        return None
    values = set()
    try:
        for entry in directory.iterdir():
            device, _, name = entry.name.partition("::")
            if name != label or not device.startswith("input") or not device[5:].isdigit():
                continue
            level = (entry / "brightness").read_bytes().strip()
            if level not in (b"0", b"1"):
                return None
            values.add(level == b"1")
    except OSError:
        return None
    return values.pop() if len(values) == 1 else None


def relative_pointer(x, y, width, height, *, centered=False, origin=(16384, 16384), sensitivity=0):
    """Pinned softmouse conversion for a single screen with no origin offset.

    The wire coordinates are normalized even when bit 1 requests relative
    motion. Windows first rounds into pixels, then into its 65535-unit INPUT
    coordinates, then rounds the signed delta back into pixels.
    """
    def axis(value, extent, reference):
        def native_coordinate(value):
            pixel = math.trunc(value * extent / 32767 + .5)
            return math.trunc(pixel * 65535 / extent + .5)
        delta = native_coordinate(value) - (native_coordinate(reference) if centered else 0)
        pixels = math.trunc(abs(delta) * extent / 65535 + .5)
        pixels = -pixels if delta < 0 else pixels
        if centered and sensitivity and pixels:
            f32 = lambda value: struct.unpack('<f', struct.pack('<f', value))[0]
            scaled = math.trunc(f32(f32(pixels) * f32(sensitivity / 100)))
            return scaled or (1 if pixels > 0 else -1)
        return pixels
    return axis(x, width, origin[0]), axis(y, height, origin[1])


def load_vk_map(path: Path | None = None) -> dict[int, int]:
    path = path or Path(__file__).resolve().parents[1] / "reports/protocols/windows-vk-to-linux.csv"
    with path.open(encoding="utf-8", newline="") as source:
        return {int(row["vk_decimal"]): int(row["linux_evdev_code"])
                for row in csv.DictReader(source)
                if row["linux_evdev_code"] and row["policy"] != "no_default_mapping"
                and int(row["vk_decimal"]) not in FUNCTION_KEYSYMS}


class InputDispatcher:
    """Track this session's keys/buttons and release them on every stop path.

    emit receives native Portal operations, never Windows VK or XKB +8 codes.
    Permission and authenticated-session gates must both be granted by the
    receiver before authorize() is called.
    """

    def __init__(self, emit, *, width=0, height=0, keymap=None, toggle_state=None, system_action=None,
                 clock=time.monotonic):
        self.emit, self.width, self.height = emit, width, height
        self.keymap = load_vk_map() if keymap is None else keymap
        self.toggle_state = toggle_state
        self.clock = clock
        self.toggle_pending = {}
        self.system_action = system_action
        self.authorized = False
        self.held_keys = set()
        self.pressed_vks = {}
        self.consumed_vks = set()
        self.held_buttons = set()
        self.held_keysyms = set()
        self.pointer_mode = 0
        self.last_pointer_mode = False
        self.pointer_origin = (16384, 16384)
        self.pointer_sensitivity = 0
        self.wheel_remainder = [0, 0]

    def authorize(self, width: int, height: int):
        if width <= 0 or height <= 0:
            raise ProtocolError("input geometry is not established")
        self.width, self.height, self.authorized = width, height, True

    def release(self, *, preserve_pointer_options=False):
        error = None
        self.authorized = False
        try:
            for kind, field, held in (("keycode", "keycode", self.held_keys),
                                      ("keysym", "keysym", self.held_keysyms),
                                      ("button", "button", self.held_buttons)):
                for value in sorted(held):
                    try:
                        self.emit({"type": kind, field: value, "pressed": False})
                    except Exception as failure:
                        error = error or failure
        finally:
            self.held_keys.clear()
            self.pressed_vks.clear()
            self.consumed_vks.clear()
            self.held_keysyms.clear()
            self.toggle_pending.clear()
            self.held_buttons.clear()
            self.last_pointer_mode = False
            self.wheel_remainder = [0, 0]
            if not preserve_pointer_options:
                self.pointer_mode = 0
                self.pointer_origin = (16384, 16384)
                self.pointer_sensitivity = 0
        if error is not None:
            raise error

    def _key(self, keycode: int, pressed: bool):
        if pressed:
            self.held_keys.add(keycode)
        self.emit({"type": "keycode", "keycode": keycode, "pressed": pressed})
        if not pressed:
            self.held_keys.discard(keycode)

    def _button(self, button: int, pressed: bool):
        if pressed:
            self.held_buttons.add(button)
        self.emit({"type": "button", "button": button, "pressed": pressed})
        if not pressed:
            self.held_buttons.discard(button)

    def _keysym(self, keysym, pressed):
        if pressed:
            self.held_keysyms.add(keysym)
        self.emit({"type": "keysym", "keysym": keysym, "pressed": pressed})
        if not pressed:
            self.held_keysyms.discard(keysym)

    def _desktop_shortcut(self, vk):
        modifiers = self.held_keys & MODIFIER_KEYS
        groups = frozenset(name for name, keys in (
            ('control', CONTROL_KEYS), ('shift', SHIFT_KEYS), ('alt', ALT_KEYS), ('meta', META_KEYS)
        ) if modifiers & keys)
        if groups == {'meta'}:
            return {0x4C: 'lock', 0x52: 'runner', 0x09: 'overview', 0x49: 'settings',
                    0x26: 'maximize', 0x28: 'minimize', 0x44: 'show_desktop',
                    0x45: 'file_manager', 0x53: 'runner'}.get(vk)
        if groups == {'control', 'meta'}:
            return {0x25: 'previous_desktop', 0x27: 'next_desktop'}.get(vk)
        if groups == {'control', 'alt'} and vk == 0x2E:
            return 'logout_prompt'
        if groups == {'control', 'shift'} and vk == 0x1B:
            return 'task_manager'
        return None

    def _keyboard(self, event):
        vk, pressed = event['vk'], event['pressed']
        if vk in self.consumed_vks:
            if not pressed:
                self.consumed_vks.remove(vk)
            return True
        if event['toggle_sync']:
            return self._toggle(vk, event['toggle_on'])
        if vk in FUNCTION_KEYSYMS:
            self._keysym(FUNCTION_KEYSYMS[vk], pressed)
            return True
        keycode = self.keymap.get(vk)
        if keycode is None:
            return False
        action = self._desktop_shortcut(vk) if pressed and self.system_action else None
        if action and vk not in self.pressed_vks:
            self.consumed_vks.add(vk)
            self.system_action(action)
            return True
        if pressed:
            self.pressed_vks[vk] = keycode
        else:
            self.pressed_vks.pop(vk, None)
            # Generic Windows modifiers and their left-side variants can share
            # one evdev key. Keep it down while the other VK is still held.
            if keycode in self.pressed_vks.values():
                return True
        self._key(keycode, pressed)
        return True

    def _text(self, text):
        # KWin may temporarily change the keymap for Unicode. Pause remote
        # modifiers so they neither turn text into a shortcut nor get lost.
        modifiers = sorted(self.held_keys & MODIFIER_KEYS)
        for keycode in modifiers:
            self._key(keycode, False)
        for character in text:
            cp = ord(character)
            keysym = {9: 0xFF09, 10: 0xFF0D, 13: 0xFF0D, 8: 0xFF08}.get(cp)
            if keysym is None:
                if cp < 32 or 127 <= cp < 160:
                    continue
                keysym = cp if cp <= 255 else 0x01000000 | cp
            self._keysym(keysym, True)
            self._keysym(keysym, False)
        for keycode in modifiers:
            self._key(keycode, True)
        return bool(text)

    def _toggle(self, vk: int, target: bool):
        keycode = self.keymap.get(vk)
        if (vk not in LOCK_KEYS or keycode != LOCK_KEYS[vk][0] or self.toggle_state is None
                or keycode in self.held_keys or self.held_keys & MODIFIER_KEYS):
            return False
        current = self.toggle_state(keycode)
        if type(current) is not bool:
            return False
        # Portal input completes asynchronously. A repeated state packet may
        # arrive before the first press reaches the compositor and its LEDs.
        previous, until = self.toggle_pending.get(keycode, (None, 0))
        now = self.clock()
        if current != previous and now < until:
            return target == previous
        self.toggle_pending.pop(keycode, None)
        if current != target:
            self._key(keycode, True)
            self._key(keycode, False)
            self.toggle_pending[keycode] = target, now + .6
        return True

    def dispatch(self, message: DesktopMessage) -> bool:
        event = decode_input(message)
        if event is None or not self.authorized:
            return False
        kind = event["type"]
        if kind == "key":
            return self._keyboard(event)
        if kind == "text":
            return self._text(event['text'])
        if kind == "lock_state":
            if event["value"] > 7 or len(message.body) != 4:
                return False
            handled = False
            for bit, vk in enumerate(LOCK_KEYS):
                handled |= self._toggle(vk, bool(event["value"] & (1 << bit)))
            return handled
        if kind == "pointer_mode":
            self.pointer_mode = bool(event["value"])
            return True
        if kind == "pointer_origin":
            if not (0 <= event["x"] <= 32767 and 0 <= event["y"] <= 32767
                    and 0 <= event["sensitivity"] <= 1000):
                raise ProtocolError("pointer origin or sensitivity exceeds supported bounds")
            self.pointer_origin = (event["x"], event["y"])
            if event["sensitivity"]:
                self.pointer_sensitivity = event["sensitivity"]
            return True
        if kind != "pointer":
            return False
        opcode = event["opcode"]
        release_buttons = {3: 272, 6: 273, 9: 274, 15: 275, 18: 276}
        buttons = {2: (272, 1), 4: (272, 2), 5: (273, 1), 7: (273, 2),
                   8: (274, 1), 10: (274, 2), 14: (275, 1), 17: (276, 1),
                   16: (275, 3), 19: (276, 3)}
        releases = ([release_buttons[opcode]] if opcode in release_buttons else
                    sorted(self.held_buttons & {272, 273, 274}) if opcode == 0 else [])
        if opcode not in buttons and opcode not in release_buttons and opcode not in (0, 1, 11, 12):
            return False  # Unknown operations must not move the pointer either.
        if opcode == 0 and not releases:
            return True
        if event["flags"] & ~2:
            # Bit 0 selects a different Windows backend, not this mouse delta path.
            for button in releases:
                self._button(button, False)
            return opcode == 0 or bool(releases)
        if opcode == 1:
            transition = self.last_pointer_mode != self.pointer_mode
            self.last_pointer_mode = self.pointer_mode
            if transition and self.pointer_mode:
                if not self.pointer_sensitivity:
                    self.pointer_origin = (16384, 16384)
                return True  # Enabling native center mode consumes one movement.
            if self.pointer_mode or event["flags"] & 2 and not transition:
                dx, dy = relative_pointer(event["x"], event["y"], self.width, self.height,
                                          centered=self.pointer_mode, origin=self.pointer_origin,
                                          sensitivity=self.pointer_sensitivity)
                self.emit({"type": "motion_relative", "dx": dx, "dy": dy})
                return True
            if event["x"] < 0 or event["y"] < 0:
                return False
        # Negative button/wheel coordinates mean use the current cursor. In
        # relative mode the native backend likewise avoids absolute reposition.
        if not self.pointer_mode and event["x"] >= 0 and event["y"] >= 0:
            x, y = normalized_pointer(event["x"], event["y"], self.width, self.height)
            self.emit({"type": "motion", "x": x, "y": y})
        if opcode == 0 or releases:
            for button in releases:
                self._button(button, False)
            return True
        if opcode == 1:
            return True
        if opcode in (11, 12):
            axis = 0 if opcode == 11 else 1
            # Windows WHEEL_DELTA=120; Portal discrete steps are down/right.
            # Preserve sub-notch deltas rather than rounding each packet away.
            delta = -event["wheel"] if axis == 0 else event["wheel"]
            total = self.wheel_remainder[axis] + delta
            steps = math.trunc(total / 120)
            self.wheel_remainder[axis] = total - steps * 120
            if steps:
                self.emit({"type": "axis", "axis": axis, "steps": steps})
            return True
        button, count = buttons[opcode]
        if count == 3:
            # Native side-button double click ends down; the following up or
            # session shutdown releases it.
            for pressed in (True, False, True):
                self._button(button, pressed)
        elif count == 2:
            for _ in range(2):
                self._button(button, True)
                self._button(button, False)
        else:
            self._button(button, True)
        return True

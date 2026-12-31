"""Translate recovered Windows input to an authorized Linux desktop session."""
from pathlib import Path
import csv

from remote_protocol import DesktopMessage, ProtocolError, decode_input, normalized_pointer


def load_vk_map(path: Path | None = None) -> dict[int, int]:
    path = path or Path(__file__).resolve().parents[1] / "reports/protocols/windows-vk-to-linux.csv"
    with path.open(encoding="utf-8", newline="") as source:
        return {int(row["vk_decimal"]): int(row["linux_evdev_code"])
                for row in csv.DictReader(source)
                if row["linux_evdev_code"] and row["policy"] != "no_default_mapping"
                and not (0x7C <= int(row["vk_decimal"]) <= 0x86)}


class InputDispatcher:
    """Track this session's keys/buttons and release them on every stop path.

    emit receives native Portal operations, never Windows VK or XKB +8 codes.
    Permission and authenticated-session gates must both be granted by the
    receiver before authorize() is called.
    """

    def __init__(self, emit, *, width=0, height=0, keymap=None, toggle_state=None):
        self.emit, self.width, self.height = emit, width, height
        self.keymap = load_vk_map() if keymap is None else keymap
        self.toggle_state = toggle_state
        self.authorized = False
        self.held_keys = set()
        self.held_buttons = set()
        self.pointer_mode = 0

    def authorize(self, width: int, height: int):
        if width <= 0 or height <= 0:
            raise ProtocolError("input geometry is not established")
        self.width, self.height, self.authorized = width, height, True

    def release(self):
        try:
            for key in sorted(self.held_keys):
                self.emit({"type": "keycode", "keycode": key, "pressed": False})
            for button in sorted(self.held_buttons):
                self.emit({"type": "button", "button": button, "pressed": False})
        finally:
            self.held_keys.clear()
            self.held_buttons.clear()
            self.authorized = False
            self.pointer_mode = 0

    def _key(self, keycode: int, pressed: bool):
        self.emit({"type": "keycode", "keycode": keycode, "pressed": pressed})
        if pressed:
            self.held_keys.add(keycode)
        else:
            self.held_keys.discard(keycode)

    def _button(self, button: int, pressed: bool):
        self.emit({"type": "button", "button": button, "pressed": pressed})
        if pressed:
            self.held_buttons.add(button)
        else:
            self.held_buttons.discard(button)

    def _toggle(self, vk: int, target: bool):
        keycode = self.keymap.get(vk)
        if keycode is None or self.toggle_state is None:
            return False
        current = self.toggle_state(keycode)
        if current is None:
            return False
        if bool(current) != target:
            self._key(keycode, True)
            self._key(keycode, False)
        return True

    def dispatch(self, message: DesktopMessage) -> bool:
        event = decode_input(message)
        if event is None or not self.authorized:
            return False
        kind = event["type"]
        if kind == "key":
            keycode = self.keymap.get(event["vk"])
            if keycode is None:
                return False
            if event["toggle_sync"]:
                return self._toggle(event["vk"], event["toggle_on"])
            self._key(keycode, event["pressed"])
            return True
        if kind == "text":
            for character in event["text"]:
                cp = ord(character)
                keysym = {9: 0xFF09, 10: 0xFF0D, 13: 0xFF0D, 8: 0xFF08}.get(cp)
                if keysym is None:
                    if cp < 32 or cp == 127:
                        continue
                    keysym = cp if cp <= 255 else 0x01000000 | cp
                self.emit({"type": "keysym", "keysym": keysym, "pressed": True})
                self.emit({"type": "keysym", "keysym": keysym, "pressed": False})
            return True
        if kind == "lock_state":
            for vk, bit in ((0x90, 0), (0x14, 1), (0x91, 2)):
                self._toggle(vk, bool(event["value"] & (1 << bit)))
            return self.toggle_state is not None
        if kind == "pointer_mode":
            self.pointer_mode = event["value"]
            return True
        if kind != "pointer":
            return False
        opcode = event["opcode"]
        # Release events remain safe even if a mode was changed mid-drag.
        release_buttons = {3: 272, 6: 273, 9: 274, 15: 275, 18: 276}
        if opcode in release_buttons:
            self._button(release_buttons[opcode], False)
            return True
        if self.pointer_mode or event["flags"] & 1:
            return False  # alternate mode semantics were not recovered
        if not 0 <= event["x"] <= 32767 or not 0 <= event["y"] <= 32767:
            return False  # A coordinate outside the desktop is not an input event.
        x, y = normalized_pointer(event["x"], event["y"], self.width, self.height)
        self.emit({"type": "motion", "x": x, "y": y})
        if opcode == 1:
            return True
        if opcode == 11:
            self.emit({"type": "axis", "axis": 0, "steps": event["wheel"]})
            return True
        buttons = {2: (272, 1), 4: (272, 2), 5: (273, 1), 7: (273, 2),
                   8: (274, 1), 10: (274, 2), 14: (275, 1), 17: (276, 1)}
        if opcode not in buttons:
            return False
        button, count = buttons[opcode]
        if count == 2:
            for _ in range(2):
                self._button(button, True)
                self._button(button, False)
        else:
            self._button(button, True)
        return True

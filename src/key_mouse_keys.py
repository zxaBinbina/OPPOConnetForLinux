"""Normalize Linux input to the Windows virtual keys accepted by KeyMouseLink."""
from functools import lru_cache

# ColorOS KeyCodeMapper accepts Windows virtual keys, including *sided*
# modifiers. Avoid forwarding arbitrary multimedia or system power actions.
NAVIGATION = {1: 27, 14: 8, 15: 9, 28: 13, 96: 13, 57: 32, 58: 20,
              103: 38, 108: 40, 105: 37, 106: 39, 102: 36, 107: 35, 104: 33, 109: 34, 110: 45, 111: 46}
MODIFIERS = {29: 162, 97: 163, 125: 91, 126: 92, 56: 164, 100: 165, 42: 160, 54: 161}
SYMBOLS = {51: 188, 52: 190, 53: 191, 39: 186, 40: 222, 41: 192, 12: 189,
           13: 187, 26: 219, 27: 221, 43: 220}
LETTER_CODES = (30, 48, 46, 32, 18, 33, 34, 35, 23, 36, 37, 38, 50, 49, 24, 25, 16, 19, 31, 20, 22, 47, 17, 45, 21, 44)
EV_TO_VK = {
    **NAVIGATION, **MODIFIERS, **SYMBOLS,
    **{code: 65 + i for i, code in enumerate(LETTER_CODES)},
    **{code: 48 + i for i, code in enumerate((11, *range(2, 11)))},
    **{code: 96 + i for i, code in enumerate((82, 79, 80, 81, 75, 76, 77, 71, 72, 73))},
    **{code: 112 + i for i, code in enumerate((*range(59, 69), 87, 88))},
    55: 106, 78: 107, 74: 109, 98: 111, 83: 110, 69: 144,
}


@lru_cache(maxsize=1)
def qt_keys():
    from PySide6.QtCore import Qt
    key = Qt.Key
    table = {getattr(key, "Key_" + name).value: vk for name, vk in (
        ("Backspace", 8), ("Tab", 9), ("Backtab", 9), ("Return", 13), ("Enter", 13),
        ("Space", 32), ("CapsLock", 20), ("Up", 38), ("Down", 40), ("Left", 37), ("Right", 39),
        ("Home", 36), ("End", 35), ("PageUp", 33), ("PageDown", 34), ("Insert", 45), ("Delete", 46),
        ("Control", 162), ("Shift", 160), ("Alt", 164), ("Meta", 91), ("NumLock", 144),
    )}
    table.update({v: v for v in (*range(48, 58), *range(65, 91))})
    for chars, vk in zip((",<", ".>", "/?", ";:", "'\"", chr(96) + "~", "-_", "=+", "[{", "]}", "\\|"),
                         SYMBOLS.values()):
        table.update({ord(k): vk for k in chars})
    table.update({ord(symbol): ord("1234567890"[i]) for i, symbol in enumerate("!@#$%^&*()")})
    table.update({key.Key_F1.value + i: 112 + i for i in range(11)})
    return table


def qt_vk(key, scan=0):
    # Qt's Wayland and XCB plugins return XKB keycodes (evdev + 8).
    return EV_TO_VK.get(scan - 8) or qt_keys().get(key)

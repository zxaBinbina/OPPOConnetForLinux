"""Private desktop casting preferences shared by the Qt client and the viewers."""
import hashlib
import json
import re

from PySide6.QtCore import QObject, Property, Qt, Signal, Slot

from native_backend import save_private_json
from cast_window import backend as window_backend

CONFIG = "cast-preferences.json"
DEFAULT_KEYS = {
    "toggle": "Alt+W",
    "zoomIn": "Alt+=",
    "zoomOut": "Alt+-",
    "screenshot": "Alt+A",
    "home": "Alt+H",
}
DEFAULTS = dict(hardware=True, frameRate=60, qualityMode="standard", audioMode="pc",
                keepAbove=False, edgeHide=False)
SEQUENCE = re.compile(r"(?:Ctrl\+Alt|Alt\+Shift|Alt)\+(?:[A-Z0-9=-]|F(?:[1-9]|1[0-2]))")
RESERVED = {"Alt+F4", "Alt+F2", "Ctrl+Alt+L", "Ctrl+Alt+T",
            *(f"Ctrl+Alt+F{n}" for n in range(1, 13))}


def key_sequence(key, modifiers):
    """Use a small, layout-independent set of Qt keys. Avoid system shortcuts."""
    flags = Qt.KeyboardModifier
    prefix = {
        flags.AltModifier.value: "Alt+",
        (flags.AltModifier | flags.ShiftModifier).value: "Alt+Shift+",
        (flags.AltModifier | flags.ControlModifier).value: "Ctrl+Alt+",
    }.get(modifiers)
    if not prefix:
        raise ValueError("请按 Alt，可同时按 Ctrl 或 Shift")
    if Qt.Key.Key_F1 <= key <= Qt.Key.Key_F12:
        main = f"F{key - Qt.Key.Key_F1 + 1}"
    elif ord("A") <= key <= ord("Z") or ord("0") <= key <= ord("9") or key in (45, 61):
        main = chr(key)
    else:
        raise ValueError("主键可用字母、数字、F1 至 F12、减号或等号")
    sequence = prefix + main
    if sequence in RESERVED:
        raise ValueError("该组合通常由系统使用，请换一个快捷键")
    return sequence


def config_file(paths, device="", *, fallback=False):
    if isinstance(device, str) and device:
        key = hashlib.sha256(device.casefold().encode()).hexdigest()
        private = paths.config / f"cast-{key}.json"
        if not fallback or private.is_file():
            return private
    return paths.config / CONFIG


def load_preferences(paths, device=""):
    try:
        value = json.loads(config_file(paths, device, fallback=True).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        value = None
    data = value if isinstance(value, dict) else {}
    result = DEFAULTS.copy()
    for name in ("hardware", "keepAbove", "edgeHide"):
        if type(data.get(name)) is bool:
            result[name] = data[name]
    if type(data.get("frameRate")) is int and 15 <= data["frameRate"] <= 240:
        result["frameRate"] = data["frameRate"]
    for name, choices in (("audioMode", ("pc", "phone", "both")),
                          ("qualityMode", ("standard", "smooth", "hd", "uhd"))):
        if data.get(name) in choices:
            result[name] = data[name]
    keys = data.get("keys")
    if (isinstance(keys, dict) and keys.keys() == DEFAULT_KEYS.keys()
            and all(isinstance(s, str) and SEQUENCE.fullmatch(s) and s not in RESERVED for s in keys.values())
            and len(set(keys.values())) == len(keys)):
        result["keys"] = keys
    else:
        result["keys"] = DEFAULT_KEYS.copy()
    return result


class CastPreferences(QObject):
    changed = Signal()

    def __init__(self, ui):
        super().__init__(ui)
        self.ui = ui
        self.device = ""
        self.values = load_preferences(ui.paths)
        ui.data.update({k: self.values[k] for k in ("audioMode", "frameRate", "qualityMode")})

    keys = Property("QVariantMap", lambda self: self.values["keys"], notify=changed)
    hardware = Property(bool, lambda self: self.values["hardware"], notify=changed)
    keepAbove = Property(bool, lambda self: self.values["keepAbove"], notify=changed)
    edgeHide = Property(bool, lambda self: self.values["edgeHide"], notify=changed)
    windowBackend = Property(str, lambda self: window_backend(), constant=True)

    def select(self, device):
        device = device.casefold()
        if self.device == device:
            return
        self.device = device
        self.values = load_preferences(self.ui.paths, device)
        self.ui.update(self.ui.screenChanged, **{k: self.values[k]
                       for k in ("audioMode", "frameRate", "qualityMode")})
        self.changed.emit()

    def save(self, **updates):
        changed = self.values | updates
        if changed == self.values:
            return True
        try:
            save_private_json(config_file(self.ui.paths, self.device), changed)
        except OSError:
            self.ui.toast.emit("无法保存投屏设置，请检查配置目录权限")
            self.changed.emit()
            return False
        self.values = changed
        self.changed.emit()
        return True

    @Slot(bool)
    def setHardware(self, enabled):
        self.save(hardware=enabled)

    @Slot(bool)
    def setKeepAbove(self, enabled):
        self.save(keepAbove=enabled)

    @Slot(bool)
    def setEdgeHide(self, enabled):
        self.save(edgeHide=enabled)

    @Slot(str, int, int, result=str)
    def setKey(self, action, key, modifiers):
        if action not in DEFAULT_KEYS:
            return "请选择要修改的快捷键"
        try:
            sequence = key_sequence(key, modifiers)
        except ValueError as exc:
            return str(exc)
        keys = self.values["keys"] | {action: sequence}
        if len(set(keys.values())) != len(keys):
            return "该组合已用于其他投屏操作"
        return "" if self.save(keys=keys) else "快捷键保存失败"

    @Slot()
    def resetKeys(self):
        self.save(keys=DEFAULT_KEYS.copy())

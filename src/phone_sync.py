"""Request a single Android confirmation from the foreground device."""
import re
from time import monotonic
from PySide6.QtCore import QObject, Property, Signal, Slot


LABEL = {"clipboard": "剪贴板同步", "notifications": "通知同步", "new": "新增文件提醒", "handoff": "应用接力"}


def supports(switches, feature):
    return isinstance(switches, dict) and (feature != "notifications" or switches.get("interactive", True) is True)


def accepts(state, feature):
    """Older peers omit switches. Never display a revoked or malformed channel."""
    if not isinstance(state, dict):
        return False
    switches = state.get("phone_switches", {})
    return supports(switches, feature) and switches.get(feature, True) is True


class PhoneSync(QObject):
    changed = Signal()
    pending = Property(str, lambda self: self._pending, notify=changed)
    available = Property("QStringList", lambda self: self._available, notify=changed)

    def __init__(self, ui):
        super().__init__(ui)
        self.ui = ui
        self._available = []
        self._pending = ""
        self._owner = None
        self._until = 0
        self._cooldown = 0

    def _identify(self, state):
        ui = self.ui
        if (ui.connected and ui.multiDevice and isinstance(state, dict) and state.get("connected") is True
                and state.get("multi_device") is True and type(state.get("sync_request_api")) is int
                and state["sync_request_api"] == 1 and type(state.get("selection")) is int
                and 0 <= state["selection"] < 2**64 and state["selection"] == ui._selection
                and isinstance(state.get("device_id"), str) and re.fullmatch(r"[0-9a-fA-F]{12}", state["device_id"])
                and state["device_id"].casefold() == ui._active_device):
            return ui._active_device, ui._selection

    def sync(self, state):
        old = self._pending, self._available, self._owner
        owner = self._identify(state)
        if owner != self._owner:
            self._owner, self._pending, self._cooldown = owner, "", 0
        switches = state.get("phone_switches") if owner else None
        if not isinstance(switches, dict):
            switches = {}
        self._available = [key for key in LABEL if switches.get(key) is False and supports(switches, key)
                           and (state.get("device_type") != 10 or key == "clipboard")]
        if self._pending:
            if not supports(switches, self._pending):
                self._pending = ""
                self.ui.toast.emit("当前设备不支持此项同步")
            elif switches.get(self._pending) is True:
                self.ui.toast.emit("设备已开启" + LABEL[self._pending])
                self._pending = ""
            elif monotonic() >= self._until:
                self._pending = ""
                self.ui.toast.emit("尚未收到设备开启确认，请在设备上检查开关")
        if old != (self._pending, self._available, self._owner):
            self.changed.emit()

    @Slot(str)
    def request(self, name):
        previous = self._owner
        self.sync(self.ui.paths.read_json("oplus-connectd-state.json", {}))
        if not previous or previous != self._owner or name not in self._available:
            self.ui.toast.emit("设备或开关状态已变化，请重新选择")
            return
        if self._pending or monotonic() < self._cooldown:
            self.ui.toast.emit("请稍后再请求")
            return
        if self.ui.command(f"sync_request {self._owner[1]} {name}"):
            self._pending = name
            self._until = monotonic() + 30
            self._cooldown = monotonic() + 5
            self.changed.emit()
            self.ui.toast.emit("请在设备上确认开启" + LABEL[name])

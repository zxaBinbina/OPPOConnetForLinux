"""Review a phone's screen request without granting future access."""
import re
import time

from PySide6.QtCore import QObject, Property, Signal, Slot

SNAPSHOT = "oplus-connectd-screen-request.json"
LABELS = {"phone": "手机投屏", "game": "电竞投屏", "keyboard": "键鼠共享",
          "extend": "扩展电脑屏幕", "mirror": "镜像电脑屏幕"}
CAPABILITY = {"phone": "cast", "game": "game", "keyboard": "keyboard", "extend": "expand", "mirror": "expand"}


def restriction(mode, switches, usb_forward=False):
    # The loopback USB mirror uses scrcpy, independent of native CastAbility.
    if usb_forward and mode == "phone":
        return ""
    if isinstance(switches, dict) and switches.get(CAPABILITY[mode]) is False:
        return "设备报告当前不支持" + LABELS[mode]
    return ""


def offer(state, item, owner, selection, now):
    if not (isinstance(state, dict) and state.get("connected") is True and state.get("multi_device") is True
            and type(state.get("screen_request_api")) is int and state["screen_request_api"] == 1
            and isinstance(owner, str) and re.fullmatch("[0-9a-f]{12}", owner)
            and type(selection) is int and 0 <= selection < 1 << 64 and isinstance(item, dict)):
        return {}
    for source, key in ((state, "device_id"), (item, "device")):
        if (not isinstance(source.get(key), str) or source[key].casefold() != owner
                or type(source.get("selection")) is not int or source["selection"] != selection):
            return {}
    token, mode, expires = (item.get(k) for k in ("token", "mode", "expires"))
    if not (isinstance(token, str) and re.fullmatch("[0-9a-f]{32}", token)
            and isinstance(mode, str) and mode in LABELS
            and type(expires) is int and now < expires <= now + 30000):
        return {}
    return dict(token=token, mode=mode, expires=expires, device=owner, selection=selection)


class ScreenRequest(QObject):
    changed = Signal()

    def __init__(self, ui):
        super().__init__(ui)
        self.ui = ui
        self._item = {}
        self._used = ""
        self._blocked = ""
        self._seconds = 0

    token = Property(str, lambda self: self._item.get("token", ""), notify=changed)
    mode = Property(str, lambda self: self._item.get("mode", ""), notify=changed)
    title = Property(str, lambda self: LABELS.get(self.mode, ""), notify=changed)
    blocked = Property(str, lambda self: self._blocked, notify=changed)
    seconds = Property(int, lambda self: self._seconds, notify=changed)

    def _reason(self, state, mode):
        ui = self.ui
        if (ui.castActive or ui.cast.pending or ui.cast.windows or ui.expandActive
                or ui.share.pending or ui.keyMouse.running):
            return "请先结束正在进行的投屏或协同"
        if state.get("transport") != "lan":
            return "请通过局域网连接后再接受设备请求"
        if mode in ("extend", "mirror") and not ui.share.modern or mode == "keyboard" and not ui.keyMouse.available:
            return "当前连接服务暂不支持此请求"
        return restriction(mode, state.get("phone_switches"))

    def sync(self, state):
        ui = self.ui
        now = time.time_ns() // 1_000_000
        item = {}
        if ui.connected and isinstance(state, dict) and state.get("screen_request_api") == 1:
            item = offer(state, ui.paths.read_json(SNAPSHOT, {}), ui._active_device, ui._selection, now)
        if item.get("token") == self._used:
            item = {}
        reason = self._reason(state, item["mode"]) if item else ""
        seconds = (item["expires"] - now + 999) // 1000 if item else 0
        if (item, reason, seconds) != (self._item, self._blocked, self._seconds):
            self._item, self._blocked, self._seconds = item, reason, seconds
            self.changed.emit()

    @Slot(str, bool, bool, bool, result=bool)
    def answer(self, token, accept, audio, control):
        ui = self.ui
        previous = self._item
        state = ui.paths.read_json("oplus-connectd-state.json", {})
        self.sync(state)
        if not token or token != self.token or self._item != previous:
            ui.toast.emit("设备请求已失效")
            return False
        if accept and self.blocked:
            ui.toast.emit(self.blocked)
            return False
        mode = self.mode
        if (audio or control) and (not accept or mode not in ("extend", "mirror")):
            return False

        def submit(command):
            # The daemon validates the token, selection, desktop lock state,
            # requested mode and busy state again before running the command.
            return ui.command(f"screen_request {token} {command}")

        if not accept:
            ok = submit("dismiss")
        elif mode == "keyboard":
            ok = ui.keyMouse.start(submit=submit)
        elif mode in ("extend", "mirror"):
            ok = ui.share.start(1 if mode == "extend" else 2, submit=submit, audio=audio, control=control)
        else:
            ok = ui.cast.start("", mode == "game", submit=submit)
        if not ok:
            return False
        self._used = token
        self.sync({})
        return True

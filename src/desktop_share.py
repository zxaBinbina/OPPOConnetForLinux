"""Desktop sharing preferences and instance-bound controls for the Qt client."""
import json
import re
import secrets
import time

from PySide6.QtCore import QObject, Property, Signal, Slot

from native_backend import save_private_json
from screen_request import restriction

PREFERENCES = "desktop-sharing.json"
SIDES = ("right", "left", "top", "bottom")
DEFAULTS = dict(side="right", limit=1600, fps=20, portrait=False)
ONCE = dict(primary=False, audio=False, control=False)
PHASES = {
    "waiting": "等待设备接收协同请求",
    "authenticating": "正在验证设备",
    "negotiating": "正在连接画面通道",
    "portal": "请在电脑上确认系统共享请求",
    "encoding": "正在准备首帧",
    "streaming": "正在共享",
    "stopped": "协同已结束",
    "layout_failed": "未能安全设置虚拟屏幕，请检查 KDE 显示器设置",
    "portal_failed": "系统未授权共享或共享服务不可用",
    "locked": "电脑已锁屏或无法确认解锁状态，已停止协同",
    "media_failed": "共享流已中断，请检查系统授权和媒体组件",
    "connect_failed": "未能连接设备，请检查屏幕协同支持和局域网",
}
DEVICE = re.compile(r"[0-9a-fA-F]{12}")
INSTANCE = re.compile(r"[0-9a-fA-F]{16}")


def target(state):
    device, selection = state.get("device_id"), state.get("selection")
    if (state.get("connected") is True and state.get("multi_device") is True
            and type(selection) is int and 0 <= selection < 1 << 64
            and isinstance(device, str) and DEVICE.fullmatch(device)
            and type(state.get("expand_api")) is int and state["expand_api"] >= 2):
        return device.upper(), selection, state.get("transport")


def valid(data, mode):
    return (mode in (1, 2) and isinstance(data, dict)
            and type(data.get("fps")) is int and data["fps"] in (15, 20, 30, 60)
            and type(data.get("limit")) is int and data["limit"] in (1280, 1600, 1920, 2560)
            and type(data.get("portrait")) is bool
            and data.get("side") in (SIDES if mode == 1 else ("right",)))


def load(path):
    result = {}
    try:
        values = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError, RecursionError):
        return result
    if isinstance(values, dict):
        for key, data in values.items():
            if (re.fullmatch("[0-9A-F]{12}/[12]", key) and valid(data, int(key[-1]))):
                result[key] = {k: data[k] for k in DEFAULTS}
    return result


class DesktopShare(QObject):
    changed = Signal()

    def __init__(self, ui):
        super().__init__(ui)
        self.ui = ui
        self._path = ui.paths.config / PREFERENCES
        self._saved = load(self._path)
        self._once = {}
        self._owner = self._pending = None
        self._invalid = False
        self._session = {}
        self._phase = ""
        self._started_here = ""

    modern = Property(bool, lambda self: self._owner is not None, notify=changed)
    pending = Property(bool, lambda self: bool(self._pending), notify=changed)
    instance = Property(str, lambda self: self._session.get("instance", ""), notify=changed)
    message = Property(str, lambda self: self._phase, notify=changed)
    options = Property("QVariantMap", lambda self: {"extend": self.settings(1), "mirror": self.settings(2)}, notify=changed)
    sound = Property(str, lambda self: self._session.get("sound", "off"), notify=changed)

    def settings(self, mode):
        key = f"{self._owner[0]}/{mode}" if self._owner else ""
        result = DEFAULTS | self._saved.get(key, {}) | ONCE | self._once.get(mode, {})
        if self._session.get("mode") == mode:
            result.update(primary=self._session["primary"], control=self._session["control"],
                          audio=self.sound in ("on", "pending"), portrait=self._session["portrait"])
        return result

    def _current(self, state=None):
        if state is None:
            state = self.ui.paths.read_json("oplus-connectd-state.json", {})
        return (self._owner and self._owner == target(state) and self.ui.connected
                and self._owner[:2] == (self.ui._active_device.upper(), self.ui._selection))

    @Slot(int, "QVariantMap", result=bool)
    def configure(self, mode, data):
        if self._pending or self.ui.expandActive or not self._current():
            self.ui.toast.emit("请检查设备连接，结束当前协同后再调整设置")
            return False
        if (not valid(data, mode) or any(type(data.get(k)) is not bool for k in ONCE)
                or mode == 2 and data["primary"]):
            self.ui.toast.emit("当前协同参数不可用")
            return False
        key = f"{self._owner[0]}/{mode}"
        saved = self._saved | {key: {k: data[k] for k in DEFAULTS}}
        try:
            if saved != self._saved:
                save_private_json(self._path, saved)
        except OSError:
            self.ui.toast.emit("无法保存屏幕协同设置，请检查目录权限")
            return False
        self._saved = saved
        self._once[mode] = {k: data[k] for k in ONCE}
        self._phase = ""
        self.changed.emit()
        return True

    @Slot(str, result=bool)
    def position(self, side):
        return self.configure(1, self.settings(1) | {"side": side})

    def start(self, mode, *, submit=None, audio=False, control=False):
        if self.ui.expandActive or self._pending or mode not in (1, 2):
            return
        if self.ui.transport == "usb":
            self.ui.toast.emit("屏幕镜像与扩展需要局域网连接")
            return
        if self._invalid:
            self.ui.toast.emit("当前连接服务缺少设备信息，请重新连接")
            return
        if not self._owner:
            if submit:
                return False
            if self.ui.command(f"expand start {mode}"):
                self.ui.toast.emit("已发送协同请求，请确认系统共享弹窗")
            return
        state = self.ui.paths.read_json("oplus-connectd-state.json", {})
        if not self._current(state) or self._owner[2] != "lan":
            self.ui.toast.emit("当前设备或连接已变化，请重新选择")
            return
        if reason := restriction("extend" if mode == 1 else "mirror", state.get("phone_switches")):
            self.ui.toast.emit(reason)
            return
        instance = secrets.token_hex(8)
        request = dict(device=self._owner[0], selection=self._owner[1], mode=mode,
                       instance=instance, **self.settings(mode))
        if submit:
            # Incoming offers never inherit primary display, input or audio grants.
            request.update(primary=False, audio=audio, control=control)
        send = submit or self.ui.command
        if send("expand start " + json.dumps(request, separators=(",", ":"))):
            self._started_here = instance
            self._pending = (instance, mode, time.monotonic() + 7)
            self._phase = PHASES["waiting"]
            self._once.clear()
            self.ui.update(self.ui.screenChanged, expandActive=True, expandMode=mode)
            self.changed.emit()
            return True

    def stop(self):
        if self._invalid:
            return
        if not self._owner:
            if self.ui.command("expand stop"):
                self.ui.toast.emit("已发送结束协同请求")
            return
        instance = self._pending[0] if self._pending else self.instance
        if instance and self._current() and self.ui.command(f"expand stop {instance}"):
            self._phase = "正在结束协同"
            self._pending = None
            self.changed.emit()

    @Slot(bool)
    def setAudio(self, enabled):
        if self.instance and self._current() and self.ui.expandActive:
            self.ui.command(f"expand audio {self.instance} {'on' if enabled else 'off'}")

    def _read_live(self, screen):
        live = screen.get("expand")
        if (not isinstance(live, dict) or not self._owner
                or live.get("device") != self._owner[0] or live.get("selection") != self._owner[1]
                or not isinstance(live.get("instance"), str) or not INSTANCE.fullmatch(live["instance"])
                or type(live.get("mode")) is not int or live["mode"] not in (1, 2)
                or not isinstance(live.get("status"), dict)):
            return {}
        return live

    def sync(self, state, screen):
        owner = target(state)
        self._invalid = "expand_api" in state and owner is None
        if self._invalid:
            screen = {}
        before = (self._owner, self._pending, self._session, self._phase)
        if owner != self._owner:
            self._owner, self._pending = owner, None
            self._once.clear()
            self._session, self._phase, self._started_here = {}, "", ""
        live = self._read_live(screen)
        if self._pending:
            instance, mode, deadline = self._pending
            if live.get("instance") == instance:
                self._pending = None
            elif time.monotonic() < deadline:
                return True, mode
            else:
                self._pending = None
                self._phase = "连接服务未确认协同请求，请检查网络和端口"
                if self._current():
                    self.ui.command(f"expand stop {instance}")
        active = bool(screen.get("expand_active"))
        mode = screen.get("expand_mode")
        if self._owner:
            active = active and bool(live)
            mode = live.get("mode")
            status = live.get("status", {})
            phase = status.get("phase")
            sound = status.get("audio")
            if sound not in ("pending", "on", "failed"):
                sound = "off"
            if active:
                self._once.clear()
                self._session = dict(instance=live["instance"], mode=mode, primary=live.get("primary") is True,
                                     control=live.get("control") is True, portrait=live.get("portrait") is True,
                                     sound=sound)
                self._phase = PHASES.get(phase, "正在建立共享") if isinstance(phase, str) else "正在建立共享"
                if phase == "streaming":
                    w, h = status.get("width"), status.get("height")
                    if all(type(n) is int and 1 <= n <= 32768 for n in (w, h)):
                        self._phase += f"  {w} × {h}"
                    self._phase += " · 允许反控" if self._session["control"] else " · 仅观看"
                    if sound == "failed":
                        self._phase += " · 系统声音不可用"
                    elif sound == "on":
                        self._phase += " · 已共享声音"
                    if mode == 1 and status.get("layout") == "system":
                        self._phase += " · 使用系统布局"
            elif self._session or live and self._started_here == live["instance"]:
                self._session = {}
                self._phase = PHASES.get(phase, "协同已结束") if isinstance(phase, str) else "协同已结束"
                self._started_here = ""
        if before != (self._owner, self._pending, self._session, self._phase):
            self.changed.emit()
        return active, mode if active and type(mode) is int and mode in (1, 2) else 0

    def shutdown(self):
        if self._started_here and self._current():
            self.ui.command(f"expand stop {self._started_here}")

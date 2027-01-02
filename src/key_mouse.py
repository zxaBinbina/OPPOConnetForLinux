"""Qt owner for one device-bound KeyMouseLink session.

No application-wide key filter. Manual input comes from the focused QML
control, edge input only from a newly approved InputCapture portal session.
"""
import json
import math
from pathlib import Path
import secrets
import sys

from PySide6.QtCore import QObject, Property, QProcess, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QGuiApplication
from PySide6.QtNetwork import QLocalServer

from key_mouse_keys import qt_vk
from key_mouse_drop import PhoneDrop
from key_mouse_send import DesktopDrop
from native_backend import save_private_json
from screen_request import restriction

PREFERENCES = "key-mouse.json"
EDGES = ("右侧", "左侧", "上方", "下方", "左右两侧")
MOUSE_BUTTONS = {Qt.MouseButton.LeftButton.value: 0, Qt.MouseButton.RightButton.value: 1,
                 Qt.MouseButton.MiddleButton.value: 2}


def owner(state):
    name, epoch = state.get("device_id"), state.get("selection")
    if (state.get("connected") is True and state.get("multi_device") is True
            and type(epoch) is int and epoch >= 0 and isinstance(name, str) and name
            and type(state.get("key_mouse_api")) is int and state["key_mouse_api"] == 1):
        return name.casefold(), epoch, state.get("transport"), state.get("peer")


def screen_size():
    if isinstance(QGuiApplication.instance(), QGuiApplication):
        screen = QGuiApplication.primaryScreen()
        if screen:
            size = screen.size()
            return size.width(), size.height()
    return 1920, 1080


class KeyMouse(QObject):
    changed = Signal()
    returned = Signal()

    def __init__(self, ui):
        super().__init__(ui)
        self.ui = ui
        self._owner = None
        self._path = ui.paths.config / PREFERENCES
        self._side, self._edge, self._speed = 0, False, 100
        try:
            settings = json.loads(self._path.read_text())
            self._configure(settings.get("side"), settings.get("edge"), settings.get("speed"))
        except (OSError, ValueError, AttributeError, RecursionError):
            pass
        self.server = QLocalServer(self)
        self.server.setMaxPendingConnections(1)
        self.server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self.server.newConnection.connect(self._accept)
        self._wire = self._worker = None
        self._activation = None
        self._running = self._ready = self._focused = self._automatic = False
        self._edge_ready = self._portal_tried = False
        self._message = ""
        self._fraction = [0., 0.]
        self._drop = PhoneDrop(self)
        self._outbound = DesktopDrop(self)
        self._instance = ""
        self._resolution = None
        self.timeout = QTimer(self)
        self.timeout.setSingleShot(True)
        self.timeout.timeout.connect(lambda: self.stop("键鼠连接超时，请检查手机的屏幕协同支持和网络连接"))

    available = Property(bool, lambda self: self._owner is not None, notify=changed)
    drop = Property(QObject, lambda self: self._drop, constant=True)
    outbound = Property(QObject, lambda self: self._outbound, constant=True)
    running = Property(bool, lambda self: self._running, notify=changed)
    ready = Property(bool, lambda self: self._ready, notify=changed)
    focused = Property(bool, lambda self: self._focused, notify=changed)
    inWindow = Property(bool, lambda self: self._focused and not self._automatic, notify=changed)
    edgeReady = Property(bool, lambda self: self._edge_ready, notify=changed)
    side = Property(int, lambda self: self._side, notify=changed)
    edge = Property(bool, lambda self: self._edge, notify=changed)
    speed = Property(int, lambda self: self._speed, notify=changed)

    @Property(str, notify=changed)
    def status(self):
        if self._focused:
            return "正在控制手机，按 F12 返回电脑"
        if self._message:
            return self._message
        if self._edge_ready:
            return "将鼠标移至屏幕" + EDGES[self._side] + "即可控制手机，按 F12 返回电脑"
        if self._ready:
            return "点击右侧控制区操作手机，按 F12 或移出控制区返回电脑"
        return "使用电脑键鼠操作已解锁的手机，不共享电脑画面"

    def _configure(self, side, edge, speed):
        if (type(side) is not int or not 0 <= side < len(EDGES) or type(edge) is not bool
                or type(speed) is not int or not 25 <= speed <= 300):
            raise ValueError("键鼠设置无效")
        self._side, self._edge, self._speed = side, edge, speed

    @Slot(int, bool, int, result=bool)
    def configure(self, side, edge, speed):
        if self.running:
            self.ui.toast.emit("请先结束键鼠共享再调整设置")
            return False
        previous = self._side, self._edge, self._speed
        try:
            self._configure(side, edge, speed)
            save_private_json(self._path, dict(side=side, edge=edge, speed=speed))
        except (OSError, ValueError):
            self._side, self._edge, self._speed = previous
            self.ui.toast.emit("无法保存键鼠偏好")
            return False
        self.changed.emit()
        return True

    def sync(self, state):
        selected = owner(state)
        if selected != self._owner:
            self.stop()
            self._owner, self._message = selected, ""
            self.changed.emit()
        elif self.running:
            self._drop.sync(state)
        self._outbound.sync(state)

    def current(self, state=None):
        if state is None:
            state = self.ui.paths.read_json("oplus-connectd-state.json", {})
        return (self.available and self._owner == owner(state)
                and self._owner[:2] == (self.ui._active_device, self.ui._selection))

    @Slot()
    def start(self, *, submit=None):
        if self.running:
            return
        if self.ui.castActive or self.ui.expandActive or self.ui.cast.pending:
            self.ui.toast.emit("请先结束投屏或屏幕协同")
            return
        state = self.ui.paths.read_json("oplus-connectd-state.json", {})
        if not self.current(state):
            self.ui.toast.emit("设备已切换或后端不支持键鼠共享")
            return
        if reason := restriction("keyboard", state.get("phone_switches")):
            self.ui.toast.emit(reason)
            return
        ident = self._instance = secrets.token_hex(8)
        if not self.server.listen(str(self.ui.paths.runtime / f"kms-{ident}.sock")):
            self.ui.toast.emit("无法打开键鼠控制通道")
            return
        width, height = screen_size()
        options = dict(instance=ident, selection=self._owner[1], width=width, height=height, side=self._side)
        self._running = True
        self._message = "正在连接手机键鼠服务…"
        self.changed.emit()
        self.timeout.start(24000)
        send = submit or self.ui.command
        if not send("kms " + json.dumps(options, separators=(",", ":"))):
            self.stop()
            return False
        return True

    def _accept(self):
        wire = self.server.nextPendingConnection()
        self.server.close()
        if not wire:
            return
        if not self.running or self._wire is not None:
            wire.abort()
            wire.deleteLater()
            return
        self._wire = wire
        wire.setReadBufferSize(32768)
        wire.readyRead.connect(lambda: self._read(wire))
        wire.disconnected.connect(lambda: self._disconnected(wire))
        self._read(wire)

    def _disconnected(self, wire):
        if self._wire is wire:
            self.stop("键鼠连接已断开，控制已返回电脑")

    def _read(self, wire):
        if self._wire is not wire:
            return
        while self._wire is wire and wire.canReadLine():
            try:
                message = json.loads(bytes(wire.readLine(16384)))
                event = message["event"]
                if event in ("ready", "waiting") and ("width" in message or "height" in message):
                    size = message.get("width"), message.get("height")
                    if not all(type(i) is int and 64 <= i <= 32768 for i in size):
                        raise ValueError()
                    if self._resolution and self._resolution != size:
                        self._outbound.cancel()
                    self._resolution = size
                if event == "connecting":
                    continue
                if event == "ready":
                    self.timeout.stop()
                    if not self._ready:
                        self._message = ""
                    self._ready = True
                    if self.edge and not self._portal_tried:
                        self._start_portal()
                elif event == "waiting":
                    if self._ready:
                        self.stop("手机未确认屏幕状态，已停止共享")
                        return
                    self._message = "请点亮并解锁手机，等待手机确认屏幕状态"
                    self.timeout.start(90000)
                elif event == "returned":
                    self._outbound.cancel()
                    self._release(message.get("fraction", .5), inform=False)
                elif event in ("drag_ready", "drag_entered", "drag_released", "drag_closed"):
                    self._outbound.handle(message)
                elif event in ("drop_offer", "drop_accepted", "drop_closed"):
                    self._drop.handle(message)
                elif event == "locked":
                    self.stop("手机已锁定或熄屏，键鼠共享已停止")
                    return
                elif event == "unavailable":
                    self.stop("手机未确认键鼠连接，请检查设备支持和互联权限")
                    return
                elif event != "entered":
                    raise ValueError()
                self.changed.emit()
            except (TypeError, KeyError, ValueError, RecursionError):
                self.stop("键鼠状态无效，已停止共享")
                return
        if wire is self._wire and wire.bytesAvailable() >= 16384:
            self.stop("键鼠通道异常，已停止共享")

    def _send(self, action, **data):
        wire = self._wire
        if not wire or not self._ready:
            return False
        raw = (json.dumps(dict(action=action, **data), separators=(",", ":"), allow_nan=False) + "\n").encode()
        if wire.bytesToWrite() > 32768 or wire.write(raw) != len(raw):
            self.stop("键鼠传输阻塞，已停止共享")
            return False
        wire.flush()
        return self._wire is wire and self._ready

    @Slot()
    def stop(self, message=""):
        if not self.running:
            return
        self.timeout.stop()
        self.server.close()
        self._running = self._ready = self._focused = self._automatic = self._edge_ready = self._portal_tried = False
        self._activation = None
        self._message = message
        self._drop.clear()
        self._outbound.clear()
        self._instance = ""
        self._resolution = None
        if wire := self._wire:
            self._wire = None
            if wire.isOpen() and wire.state() == wire.LocalSocketState.ConnectedState:
                wire.write(b'{"action":"stop"}\n')
                wire.flush()
                wire.disconnectFromServer()
            wire.deleteLater()
        if proc := self._worker:
            self._worker = None
            proc.closeWriteChannel()
            if not proc.waitForFinished(350):
                proc.kill()
                proc.waitForFinished(250)
            proc.deleteLater()
        self.returned.emit()
        self.changed.emit()
        if message:
            self.ui.toast.emit(message)

    def _enter(self, side, fraction, automatic):
        if self._focused or not self.ready or self._drop.pending or self._outbound.phase:
            return False
        if (type(side) is not int or side not in (0, 1, 2, 3)
                or not (side == self.side or self.side == 4 and side <= 1)
                or not 0 <= fraction <= 1):
            return False
        if self._send("enter", side=side, fraction=fraction):
            self._focused, self._automatic = True, automatic
            self._fraction = [0., 0.]
            self.changed.emit()
            return True
        return False

    @Slot(result=bool)
    def takeControl(self):
        return self._enter(0 if self.side == 4 else self.side, .5, False)

    def _release(self, fraction=.5, *, inform=True):
        if self._focused:
            automatic = self._automatic
            self._focused = self._automatic = False
            if inform:
                self._send("leave")
            if automatic:
                self._return_portal(fraction)
            self.returned.emit()
            self.changed.emit()

    @Slot()
    def leaveWindow(self):
        if self.inWindow:
            self._release()

    @Slot(float, float)
    def move(self, x, y):
        if self.inWindow:
            self._move(x, y)

    def _move(self, x, y):
        if not (math.isfinite(x) and math.isfinite(y)):
            return
        delta = []
        for i, value in enumerate((x, y)):
            value = self._fraction[i] + max(-4096., min(4096., value * self._speed / 100))
            whole = math.trunc(value)
            self._fraction[i] = value - whole
            delta.append(whole)
        if any(delta):
            self._send("motion", x=delta[0], y=delta[1])

    @Slot(int, bool)
    def button(self, qt_button, down):
        if self.inWindow and qt_button in MOUSE_BUTTONS:
            self._send("button", button=MOUSE_BUTTONS[qt_button], down=down)

    @Slot(int, int)
    def wheel(self, x, y):
        if self.inWindow:
            self._send("scroll", x=x, y=y)

    @Slot(int, int, bool)
    def key(self, key, scan, down):
        if not self.inWindow:
            return
        if key == Qt.Key.Key_F12:
            self._release()
        elif (vk := qt_vk(key, scan)) is not None:
            self._send("key", vk=vk, down=down)

    def _start_portal(self):
        self._portal_tried = True
        self._message = "请在系统对话框中允许键鼠穿越，取消后仍可使用右侧控制区"
        proc = QProcess(self)
        self._worker = proc
        proc.readyReadStandardOutput.connect(lambda: self._portal_data(proc))
        proc.errorOccurred.connect(lambda: self._portal_end(proc))
        proc.finished.connect(lambda: self._portal_end(proc))
        proc.start(sys.executable, ["-B", "-u", str(Path(__file__).with_name("input_capture.py")), str(self.side)])

    def _portal_end(self, proc):
        if proc is not self._worker:
            return
        self._worker = None
        self._activation = None
        self._edge_ready = False
        if self._automatic:
            self._release()
        if proc.state() != QProcess.ProcessState.NotRunning:
            proc.kill()
        proc.deleteLater()
        self._message = "系统未启用屏幕边缘穿越，请点击右侧控制区操作手机"
        self.changed.emit()

    def _return_portal(self, fraction=.5):
        if self._worker and self._activation is not None:
            if not isinstance(fraction, (int, float)) or not 0 <= fraction <= 1:
                fraction = .5
            if self._worker.write(f"return {self._activation} {fraction:.6f}\n".encode()) < 0:
                self._portal_end(self._worker)
        self._activation = None

    def _portal_data(self, proc):
        try:
            while proc is self._worker and proc.canReadLine():
                event = json.loads(bytes(proc.readLine(1024)))
                command = event.pop("action")
                if command == "ready":
                    self._edge_ready, self._message = True, ""
                    self.changed.emit()
                elif command == "enter":
                    if self._activation is not None:
                        raise ValueError()
                    self._activation = event["activation"]
                    if not self._edge_ready or not self._enter(event["side"], event["fraction"], True):
                        self._return_portal()
                elif self._automatic and self._focused and self._activation == event.pop("activation"):
                    if command == "leave":
                        self._activation = None
                        self._release()
                    elif command == "motion":
                        self._move(event["x"], event["y"])
                    elif command in ("scroll", "button", "key"):
                        self._send(command, **event)
            if proc is self._worker and proc.bytesAvailable() >= 1024:
                self._portal_end(proc)
        except (AttributeError, ValueError, TypeError, KeyError, RecursionError):
            self._portal_end(proc)

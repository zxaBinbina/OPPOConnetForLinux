"""Stage one desktop file gesture, then steer it with the dedicated KMS pad.

Wayland does not expose other applications' drag contents to InputCapture.
Only a copy drop addressed to this control can provide local file URLs.
"""
import math
from pathlib import Path

from PySide6.QtCore import QObject, Property, QTimer, QUrl, Signal, Slot

from cast_drop import app_supported, local_files
from native_backend import independent_upload


def supports_drop(state):
    return (state.get("multi_device") is True and state.get("connected") is True
            and type(state.get("kms_drop_api")) is int and state["kms_drop_api"] == 1
            and (state.get("file_ready") is True and state.get("transfer_api") == 1 or independent_upload(state)))


class DesktopDrop(QObject):
    changed = Signal()

    def __init__(self, link):
        super().__init__(link)
        self.link = link
        self.ui = link.ui
        self._supported = False
        self._phase = self._job = ""
        self._files = []
        self._position = self._point = None
        self._moved = False
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.cancel)
        self.motion = QTimer(self)
        self.motion.setSingleShot(True)
        self.motion.timeout.connect(self._flush)

    supported = Property(bool, lambda self: self._supported, notify=changed)
    canPlace = Property(bool, lambda self: app_supported(self._files), notify=changed)
    phase = Property(str, lambda self: self._phase, notify=changed)
    label = Property(str, lambda self: (Path(self._files[0]["path"]).name
                     + (f" 等 {len(self._files)} 项" if len(self._files) > 1 else "")) if self._files else "",
                     notify=changed)

    def sync(self, state):
        supported = supports_drop(state)
        if self._supported != supported:
            self._supported = supported
            if not supported:
                self.cancel()
            self.changed.emit()

    def _current(self):
        state = self.ui.paths.read_json("oplus-connectd-state.json", {})
        return bool(self._supported and self.link.ready and self.link._resolution and self.link._instance
                    and not self.link.focused and not self.link.drop.pending and self.link.current()
                    and supports_drop(state))

    @Slot("QVariantList", result=bool)
    def stage(self, urls):
        """No announcement until the user specifically chooses app delivery."""
        if self.phase or not self._current() or not self.ui.take_drop():
            return False
        try:
            self._files = local_files(urls)
            self._phase = "review"
            self.timer.start(30000)
            self.changed.emit()
            return True
        except (OSError, ValueError) as exc:
            self.ui.toast.emit(str(exc))
            return False

    @Slot(bool)
    def choose(self, application):
        if self.phase != "review":
            return
        try:
            urls = [QUrl.fromLocalFile(row["path"]) for row in self._files]
            if not self._current() or local_files(urls) != self._files:
                raise ValueError("设备或文件已变化，请重新拖入")
            if not application:
                self.clear()
                self.ui.uploadTo(urls, "")
                return
            if not self.canPlace:
                raise ValueError("请改为发送到接收目录")
            items = [{k: v for k, v in row.items() if k != "folder"} for row in self._files]
            device, epoch = self.link._owner[:2]
            self._job = self.ui.transfer_queue.app_drop(device, self.link._instance, epoch, items)
            self._phase = "sending"
            self.timer.start(5000)
            self.changed.emit()
        except (OSError, ValueError) as error:
            self.clear()
            self.ui.toast.emit(str(error))

    def handle(self, message):
        if not self._job or self._job != message.get("id"):
            return
        event = message["event"]
        if event == "drag_closed" or event == "drag_released" and self.phase == "releasing":
            self.clear()
        elif event == "drag_ready" and self.phase == "sending":
            self._phase = "ready"
            self.timer.start(23000)
            self.changed.emit()
        elif event == "drag_entered" and self.phase == "entering":
            self._phase = "steering"
            self.changed.emit()
            # The phone must first construct the floating drag view.
            self.motion.start(90)

    def completed(self, job):
        if self._job and job["id"] == self._job:
            self.clear()

    def clear(self):
        if not self.phase:
            return
        self.timer.stop()
        self.motion.stop()
        self._phase = self._job = ""
        self._files = []
        self._position = self._point = None
        self._moved = False
        self.changed.emit()

    @Slot()
    def cancel(self):
        ident = self._job
        submitted = self.phase == "releasing"
        self.clear()
        if ident and not submitted:
            self.link._send("drag_cancel", id=ident)
            self.ui.transferAction(ident, "cancel")

    @staticmethod
    def _valid(x, y):
        return math.isfinite(x) and math.isfinite(y) and 0 <= x <= 1 and 0 <= y <= 1

    @Slot(float, float)
    def press(self, x, y):
        if self.phase != "ready":
            return
        if not self._current() or not self._valid(x, y):
            self.cancel()
            return
        side = self.link.side
        if side == 4:
            side = 0 if x < .5 else 1
        fraction = y if side < 2 else x
        self._position = [(0., y), (1., y), (x, 1.), (x, 0.)][side]
        self._point = (x, y)
        if not self.link._send("drag_enter", id=self._job, side=side, fraction=fraction):
            self.cancel()
            return
        self._phase = "entering"
        self.changed.emit()

    @Slot(float, float)
    def move(self, x, y):
        if self.phase not in ("entering", "steering"):
            return
        if not self._valid(x, y):
            self.cancel()
            return
        if self._point != (x, y):
            self._moved = True
            self._point = (x, y)
            if self.phase == "steering" and not self.motion.isActive():
                self.motion.start(12)

    def _flush(self):
        if self.phase != "steering" or not self._moved:
            return
        if not self._current():
            self.cancel()
            return
        dx, dy = [round((to - start) * (size - 1)) for start, to, size in
                  zip(self._position, self._point, self.link._resolution)]
        if not (dx or dy):
            return
        x, y = (max(-4096, min(4096, v)) for v in (dx, dy))
        if not self.link._send("motion", x=x, y=y):
            self.cancel()
            return
        if (x, y) == (dx, dy):
            self._position = self._point
        else:
            w, h = self.link._resolution
            self._position = self._position[0] + x / (w-1), self._position[1] + y / (h-1)
            self.motion.start(12)

    @Slot(float, float)
    def release(self, x, y):
        if self.phase != "steering" or not self._moved or not self._current() or not self._valid(x, y):
            self.cancel()
            return
        self.motion.stop()
        self._point = (x, y)
        self._flush()
        if self.phase != "steering" or self.motion.isActive() or not self.link._send("drag_release", id=self._job):
            self.cancel()
            return
        self._phase = "releasing"
        self.timer.start(3000)
        self.changed.emit()

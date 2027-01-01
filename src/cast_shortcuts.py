"""Qt controller for an explicit, nonpersistent desktop shortcut request."""
import json
from pathlib import Path
import sys
import time

from PySide6.QtCore import QObject, Property, QProcess, Signal, Slot, QTimer


class CastShortcuts(QObject):
    changed = Signal()

    def __init__(self, cast):
        super().__init__(cast)
        self.cast = cast
        self._worker = self._owner = None
        self._label = self._key = ""
        self._last = 0
        self.timeout = QTimer(self)
        self.timeout.setSingleShot(True)
        self.timeout.timeout.connect(lambda: self.stop("系统快捷键授权超时"))
        cast.options.changed.connect(self.sync)

    active = Property(bool, lambda self: self._worker is not None, notify=changed)
    label = Property(str, lambda self: self._label, notify=changed)

    @Slot(bool)
    def setEnabled(self, enabled):
        if not enabled:
            self.stop()
            return
        if self.active:
            return
        if not self.cast.windows or not self.cast._current():
            self.cast.ui.toast.emit("请先启动投屏")
            return
        self._owner = self.cast._owner
        self._key = self.cast.options.keys["toggle"]
        self._label = ""
        proc = self._worker = QProcess(self)
        proc.readyReadStandardOutput.connect(lambda: self._receive(proc))
        proc.finished.connect(lambda: self._error(proc))
        proc.errorOccurred.connect(lambda: self._error(proc))
        self.timeout.start(90000)
        self.changed.emit()
        proc.start(sys.executable, ["-B", "-u", str(Path(__file__).with_name("cast_shortcut_portal.py")), self._key])

    def sync(self):
        if self.active and (not self.cast.windows or self._owner != self.cast._owner
                            or self._key != self.cast.options.keys["toggle"]):
            self.stop()

    def stop(self, reason=""):
        proc, self._worker = self._worker, None
        self.timeout.stop()
        self._label = self._key = ""
        if proc:
            proc.closeWriteChannel()
            if proc.state() != QProcess.ProcessState.NotRunning and not proc.waitForFinished(100):
                proc.kill()
                proc.waitForFinished(250)
            proc.deleteLater()
            self.changed.emit()
            if reason:
                self.cast.ui.toast.emit(reason)

    def _error(self, proc):
        if self._worker is proc:
            self.stop("未启用系统全局快捷键，仍可使用窗口内快捷键")

    def _receive(self, proc):
        try:
            while self._worker is proc and proc.canReadLine():
                data = json.loads(bytes(proc.readLine(1024)))
                if not isinstance(data, dict):
                    raise ValueError()
                label = data.get("bound")
                if isinstance(label, str) and 0 < len(label) <= 96 and label.isprintable():
                    self.timeout.stop()
                    self._label = label
                    self.changed.emit()
                elif data == {"toggle": True} and self._label:
                    self.sync()
                    if self._worker is proc and time.monotonic() - self._last >= .25:
                        self._last = time.monotonic()
                        self.cast.toggleAll()
                else:
                    raise ValueError()
        except (ValueError, TypeError):
            self._error(proc)

"""Supervise remote cloud/session work outside the Qt GUI thread."""
from pathlib import Path
import json
import sys
import time

from PySide6.QtCore import QObject, QProcess, QProcessEnvironment, QTimer, Signal
from remote_control import RemoteSettingsStore
from native_backend import PROJECT_ROOT


class RemoteBridge(QObject):
    changed = Signal()
    receivedFiles = Signal(object)
    message = Signal(str)

    def __init__(self, paths, *, attach=False, parent=None):
        super().__init__(parent)
        self.paths, self.attach = paths, attach
        self.settings = RemoteSettingsStore(paths.config)
        self.values = self.settings.load()
        self.state = {"status": "disabled", "message": "", "ready": False, "active": False,
                      "busy": False, "device_code": "", "peer_name": "", "history": [],
                      "file_only": False, "files_ready": False, "transfer": {}, "incoming": {}, "session": "",
                      "clipboard_interval": ""}
        self.process = QProcess(self)
        self.process.setProcessChannelMode(QProcess.ProcessChannelMode.SeparateChannels)
        self.process.readyReadStandardOutput.connect(self._read)
        self.process.readyReadStandardError.connect(self._errors)
        self.process.errorOccurred.connect(self._failed)
        self.process.finished.connect(self._finished)
        self.buffer = bytearray()
        self.last_error = ""
        self.closing = False

    def start_if_enabled(self):
        if self.attach or not self.values["enabled"] or self.closing:
            return
        if self.process.state() != QProcess.ProcessState.NotRunning:
            return
        self.values = self.settings.save()
        env = QProcessEnvironment()
        for key, value in self.paths.environment().items():
            env.insert(key, value)
        self.process.setProcessEnvironment(env)
        self.state.update(status="connecting", busy=True, message="")
        self.changed.emit()
        self.process.start(sys.executable, [str(PROJECT_ROOT / "src/remote_worker.py")])

    def configure(self, **changes):
        if self.attach:
            self.message.emit("预览界面不更改远控设置")
            return
        try:
            self.values = self.settings.save(**changes)
        except (OSError, ValueError) as error:
            self.message.emit(str(error))
            return
        if self.values["enabled"]:
            self.start_if_enabled()
            self.send("reload")
        else:
            self.send("shutdown")
            self.state.update(status="disabled", ready=False, active=False, busy=False, message="")
        self.changed.emit()

    def send(self, action, **fields):
        if not self.attach and self.process.state() == QProcess.ProcessState.Running:
            packet = (json.dumps({"action": action, **fields}, ensure_ascii=False) + "\n").encode()
            return len(packet) <= 65536 and self.process.write(packet) == len(packet)
        return False

    def account_changed(self):
        self.send("reload")

    def _read(self):
        self.buffer.extend(bytes(self.process.readAllStandardOutput()))
        if len(self.buffer) > 1024 * 1024:
            self.buffer.clear()
            self._failed()
            return
        while b"\n" in self.buffer:
            line, _, rest = self.buffer.partition(b"\n")
            self.buffer = bytearray(rest)
            try:
                state = json.loads(line)
                if state.get("event") == "message":
                    self.message.emit(str(state.get("message", "")))
                    continue
                if state.get("event") == "received_files":
                    self.receivedFiles.emit(state)
                    continue
                if state.get("event") != "state":
                    continue
                self.state.update({key: state[key] for key in self.state if key in state})
                self.changed.emit()
            except (ValueError, AttributeError):
                continue

    def _errors(self):
        # Worker diagnostics must never contain credential-bearing URLs/bodies.
        self.last_error = bytes(self.process.readAllStandardError()).decode(errors="replace")[-2000:]

    def _failed(self, *_):
        self.state.update(status="error", busy=False, ready=False, active=False,
                          message="远控接收服务启动失败，请查看运行日志")
        self.changed.emit()

    def _finished(self, code, *_):
        if self.closing or not self.values["enabled"]:
            self.state.update(status="disabled", busy=False, ready=False, active=False)
        else:
            self.state.update(status="error", busy=False, ready=False, active=False,
                              message=f"远控接收服务已停止（{code}）")
        self.changed.emit()

    def refresh(self):
        if self.attach:
            state = self.paths.read_json("oplus-connectd-remote.json", {})
            if isinstance(state, dict):
                self.state.update({key: state[key] for key in self.state if key in state})
            self.values = self.settings.load()
            self.changed.emit()

    def retry(self):
        if self.process.state() == QProcess.ProcessState.NotRunning:
            self.start_if_enabled()
        else:
            self.send("reload")

    def close(self):
        self.closing = True
        self.send("shutdown")
        if self.process.state() != QProcess.ProcessState.NotRunning:
            if not self.process.waitForFinished(2000):
                self.process.terminate()
                if not self.process.waitForFinished(1000):
                    self.process.kill()
                    self.process.waitForFinished(1000)

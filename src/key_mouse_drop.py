"""One pending phone drag, private to its KeyMouseLink socket.

No local path is sent to the phone. Accepting only sends a drag acknowledgement.
The backend must confirm the same drag is still live before we enqueue anything.
"""
from pathlib import PurePosixPath
import re

from PySide6.QtCore import QObject, Property, QTimer, Signal, Slot

from native_backend import verified_version
from phone_files import management_request, storage_path
from phone_metadata import verify_files


def checked_files(files):
    if not isinstance(files, list) or not 1 <= len(files) <= 16:
        raise ValueError()
    result = {}
    for item in files:
        if not isinstance(item, dict):
            raise ValueError()
        path = storage_path(item.get("uri"))
        name, size = item.get("name"), item.get("size")
        if (path != item["uri"] or path in result or PurePosixPath(path).name != name
                or re.search(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]", path)
                or type(size) is not int or not 0 <= size < 2**63):
            raise ValueError()
        result[path] = size
    return result


class PhoneDrop(QObject):
    changed = Signal()
    offered = Signal()

    def __init__(self, link):
        super().__init__(link)
        self.link, self.ui = link, link.ui
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self._timeout)
        self._task = self._phase = ""
        self._files = {}
        self._jobs = set()
        self._result = ""
        self._verify = False
        self._folder = self._check = None

    @Property("QVariantList", notify=changed)
    def files(self):
        return [dict(name=PurePosixPath(path).name, size=self.ui.format_size(size))
                for path, size in self._files.items()]

    pending = Property(bool, lambda self: self._phase == "offer", notify=changed)
    needsVerification = Property(bool, lambda self: self._verify, notify=changed)

    def clear(self):
        if not self._task:
            return
        self.timer.stop()
        self._task = self._phase = self._result = ""
        self._verify = False
        self._folder = self._check = None
        self._files.clear()
        self._jobs.clear()
        self.changed.emit()

    def sync(self, state):
        if not self._task:
            return
        if self._phase == "queue":
            # A regular endpoint can become ready during the one-off download.
            if not state.get("file_ready") and not (self._verify and verified_version(state)):
                self._end("failed")
        elif (self._folder != self.ui.paths.downloads
              or not (verified_version(state) if self._verify else state.get("file_ready"))):
            self.cancel()

    def _current(self):
        capable = ((self.ui.verifiedDownloadReady and not self.ui.fileReady) if self._verify
                   else (self.ui.fileReady and self.ui._tracked))
        if not self.link.ready or not capable or self._folder != self.ui.paths.downloads:
            return False
        try:
            return (self.link.current()
                    and self.ui.active_file_device(verified_download=self._verify).casefold() == self.link._owner[0])
        except ValueError:
            return False

    def handle(self, message):
        task = message.get("task")
        if not isinstance(task, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", task):
            raise ValueError()
        event = message["event"]
        if event == "drop_offer" and not self._task:
            self._task, self._phase = task, "offer"
            try:
                self._files = checked_files(message.get("files"))
            except ValueError:
                self.cancel()
                self.ui.toast.emit("无法确认手机文件路径，已取消拖入")
                return
            self._folder = self.ui.paths.downloads
            self._verify = not self.ui.fileReady
            if self._verify and (not self.ui.verifiedDownloadReady or len(self._files) != 1):
                self.cancel()
                self.ui.toast.emit("手机传输未就绪，只能单独验证并接收一个文件" if self.ui.verifiedDownloadReady
                                   else "手机文件传输尚未就绪，未接收拖入的文件")
                return
            if not self._current() or self.link.focused:
                self.cancel()
                self.ui.toast.emit("手机文件传输尚未就绪，未接收拖入的文件")
                return
            self.timer.start(28000)
            self.changed.emit()
            self.offered.emit()
        elif task == self._task and event == "drop_closed":
            # Already confirmed transfers have their own completion and cancel
            # controls, even when the remote drag gesture has ended.
            self.clear()
        elif task == self._task and event == "drop_accepted" and self._phase == "confirming":
            self.timer.stop()
            if not self._current():
                self.cancel()
                return
            try:
                device = self.ui.active_file_device(management=True)
                request = management_request(device, "file.info.search", {"list": list(self._files)})
                if self.ui.write_file_request(request):
                    self._check = request["sessionId"]
                    self._phase = "checking"
                    self.timer.start(12000)
                    return
            except (ValueError, OSError):
                pass
            self._end("failed")
            self.ui.toast.emit("无法核对手机文件，请重新拖出")

    def _timeout(self):
        if self._phase == "checking":
            self._end("failed")
            self.ui.toast.emit("核对手机文件超时，未开始下载")
        else:
            self.cancel()

    def details(self, session, message):
        if not self._check or self._check != session or self._phase != "checking":
            return False
        if (message.get("api") != "file.info.search"
                or str(message.get("deviceId") or "").casefold() != self.link._owner[0]):
            return True
        self.timer.stop()
        self._check = None
        try:
            if not self._current():
                raise ValueError()
            verify_files(message, self._files)
        except (ValueError, TypeError, OverflowError, RecursionError, OSError):
            self._end("failed")
            self.ui.toast.emit("手机文件或设备已变化，未开始下载")
            return True
        self._phase, self._result = "queue", "saved"
        try:
            self.ui.transfer_queue.add("下载", list(self._files), device=self.link._owner[0],
                                       verify_adb=self._verify, on_queued=self._jobs.update)
            if self._jobs:
                self.ui.toast.emit("已加入下载队列，可在传输记录中查看")
            elif self._phase == "queue":
                self._end("failed")
        except (OSError, ValueError) as error:
            self._end("failed")
            self.ui.toast.emit(str(error))
        return True

    @Slot()
    def accept(self):
        self._accept(False)

    @Slot()
    def verifyAndAccept(self):
        self._accept(True)

    def _accept(self, verify):
        if not self.pending or self._verify != verify:
            return
        if not self._current():
            self.cancel()
            return
        self._phase = "confirming"
        self.timer.start(3000)
        self.link._send("drop", task=self._task, decision="accept")
        self.changed.emit()

    @Slot()
    def cancel(self):
        if self._phase in ("offer", "confirming", "checking"):
            self._end("cancel")

    def _end(self, result):
        task = self._task
        self.clear()
        self.link._send("drop", task=task, decision=result)

    def completed(self, job):
        if self._phase != "queue" or job["id"] not in self._jobs:
            return
        self._jobs.remove(job["id"])
        if job["state"] == "cancelled":
            self._result = "cancel"
        elif (job["state"] != "done" or not job.get("saved")
              or job["device"] != self.link._owner[0] or job["path"] not in self._files):
            self._result = "failed"
        if not self._jobs:
            self._end(self._result)

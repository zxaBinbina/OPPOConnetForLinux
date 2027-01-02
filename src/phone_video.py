"""One unsaved phone video preview, held open by a private local socket."""
import json
from pathlib import PurePosixPath
import re
import secrets

from PySide6.QtCore import QObject, Property, QTimer, Signal, Slot
from PySide6.QtNetwork import QLocalServer

from phone_files import storage_path

PATH = re.compile(r"/[0-9a-f]{32}/clip\.(?:mp4|mkv|avi)")


def owner(state):
    if (not isinstance(state, dict) or state.get("multi_device") is not True
            or state.get("connected") is not True or state.get("management_ready") is not True
            or type(state.get("selection")) is not int or not isinstance(state.get("device_id"), str)
            or not state["device_id"] or type(state.get("video_preview_api")) is not int
            or state["video_preview_api"] != 1):
        return None
    return state["device_id"].casefold(), state["selection"]


class PhoneVideo(QObject):
    changed = Signal()
    dismissed = Signal()

    def __init__(self, ui):
        super().__init__(ui)
        self.ui = ui
        self._owner = self._item = self._listener = self._control = None
        self._revision = 0
        self._url = self._error = ""
        self.timeout = QTimer(self)
        self.timeout.setSingleShot(True)
        self.timeout.timeout.connect(lambda: self._failed("等待手机返回视频超时，请重试"))

    available = Property(bool, lambda self: bool(self._owner), notify=changed)
    revision = Property(int, lambda self: self._revision, notify=changed)
    url = Property(str, lambda self: self._url, notify=changed)
    error = Property(str, lambda self: self._error, notify=changed)

    def sync(self, state):
        current = owner(state)
        if self._owner != current:
            was_open = self._item is not None
            self._owner = current
            self.stop()
            if was_open:
                self.dismissed.emit()

    def _current(self):
        return bool(self._owner and self._owner == (self.ui._active_device, self.ui._selection)
                    and owner(self.ui.paths.read_json("oplus-connectd-state.json", {})) == self._owner)

    def eligible(self, item):
        if not self.available or not isinstance(item, dict):
            return False
        path, size = item.get("path"), item.get("size")
        if (item.get("is_dir") or type(size) is not int
                or not 1025 <= size <= 1 << 40 or not isinstance(path, str)
                or not path.isprintable() or len(path.encode("utf-8")) > 4096
                or PurePosixPath(path).name != item.get("name") or self.ui.preview_kind(path) != "video"):
            return False
        try:
            return storage_path(path) == path
        except ValueError:
            return False

    @Slot(int, int, result=bool)
    def playable(self, index, revision):
        return (self.ui.fileCategory != 1001 and revision == self.ui.fileRevision and 0 <= index < len(self.ui.files)
                and self.eligible(self.ui.files[index]))

    def start(self, item):
        if not self._current() or not self.eligible(item):
            self.ui.toast.emit("手机或文件信息已变化，请重新选择视频")
            return False
        self.stop()
        self._item = dict(item)
        self.ui.previewReady.emit("stream", item["name"], "", "")
        self.retry()
        return True

    @Slot()
    def retry(self):
        if not self._item or self._listener:
            return
        if not self._current():
            self._failed("手机连接已变化，请重新选择视频")
            return
        key = secrets.token_hex(16)
        server = self._listener = QLocalServer(self)
        server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        server.setMaxPendingConnections(1)
        server.newConnection.connect(lambda: self._accept(server))
        if not server.listen(str(self.ui.paths.runtime / f"video-{key}.sock")):
            self._failed("无法建立本机预览连接")
            return
        self._error = ""
        self.timeout.start(18000)
        self.changed.emit()
        request = dict(key=key, selection=self._owner[1], path=self._item["path"], size=self._item["size"])
        if not self.ui.command("video_preview " + json.dumps(request, ensure_ascii=False, separators=(",", ":"))):
            self._failed("手机预览服务暂不可用")

    def _accept(self, server):
        if server is not self._listener or self._control:
            return
        stream = self._control = server.nextPendingConnection()
        server.close()
        stream.setReadBufferSize(1024)
        stream.readyRead.connect(lambda: self._read(stream))
        stream.disconnected.connect(lambda: self._lost(stream))
        self._read(stream)

    def _lost(self, stream):
        if self._control is stream:
            self._failed("视频连接已断开" if self._url else "手机暂时无法提供此视频，请重试或下载后查看")

    def _read(self, stream):
        if stream is not self._control:
            return
        if not self._current():
            self._failed("手机连接已变化，请重新选择视频")
            return
        if not stream.canReadLine() and stream.bytesAvailable() < 1024:
            return
        try:
            if self._url or not stream.canReadLine():
                raise ValueError()
            data = json.loads(bytes(stream.readLine()))
            if not isinstance(data, dict) or data.keys() != {"port", "path"} or stream.bytesAvailable():
                raise ValueError()
            port, path = data["port"], data["path"]
            if (type(port) is not int or not 1024 <= port <= 65535
                    or not isinstance(path, str) or not PATH.fullmatch(path)):
                raise ValueError()
        except (ValueError, RecursionError):
            self._failed("无效的本机视频地址")
            return
        self.timeout.stop()
        self._url = f"http://127.0.0.1:{port}{path}"
        self.changed.emit()

    def _failed(self, error):
        self._close()
        self._error = error
        self.changed.emit()

    def _close(self):
        self.timeout.stop()
        self._url = self._error = ""
        socket, self._control = self._control, None
        if socket:
            socket.abort()
            socket.deleteLater()
        server, self._listener = self._listener, None
        if server:
            server.close()
            server.deleteLater()

    @Slot()
    def stop(self):
        self._revision += 1
        self._item = None
        self._close()
        self.changed.emit()

    @Slot(result=bool)
    def download(self):
        return self._download(False)

    @Slot(int, result=bool)
    def downloadVerified(self, revision):
        if revision != self._revision or not self.ui.verifiedDownloadReady or self.ui.fileReady:
            self.ui.toast.emit("手机或视频已变化，请重新选择")
            return False
        return self._download(True)

    def _download(self, verified):
        if not self._item or not self._current() or not (verified or self.ui._tracked):
            self.ui.toast.emit("完整传输未就绪，请在文件管理中选择下载方式")
            return False
        try:
            self.ui.transfer_queue.add("预览", [self._item["path"]], device=self.ui._active_device,
                                       verify_adb=verified)
            self.ui.toast.emit("已请求下载预览副本，可在传输记录中查看进度")
            self.stop()
            return True
        except (OSError, ValueError) as exc:
            self.ui.toast.emit(str(exc))
            return False

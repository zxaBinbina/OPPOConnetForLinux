"""Review a local clipboard selection before offering it via the SDK file channel.

The Android desktop plugin implements text only. Local files or a PNG snapshot
use normal file negotiation. No data or paths are sent on clipboard changes.
"""
import json
import os
from pathlib import Path
import tempfile
import time

from PySide6.QtCore import QBuffer, QIODevice, QMimeData, QObject, Property, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QGuiApplication, QImage, QImageReader, QPixmap

from remote_sdk_files import MAX_FILE_SIZE, file_identity
from native_backend import PROJECT_ROOT, private_directories

IMAGE_LIMIT = 16 * 1024 * 1024


def local_selection(urls, *, private=()):
    """Return absolute names and exact file generations for the reviewed selection."""
    if not 1 <= len(urls) <= 64:
        raise ValueError("单次可发送 1–64 个普通文件")
    paths, ids = [], []
    reserved = (*private_directories(), PROJECT_ROOT / "work/native-config", *private)
    for url in urls:
        if not url.isLocalFile() or url.host() not in ("", "localhost") or url.hasQuery() or url.hasFragment():
            raise ValueError("剪贴板中包含非本地文件")
        name = url.toLocalFile()
        path = Path(name)
        if (not path.is_absolute() or ".." in path.parts or not name.isprintable()
                or "\\" in name or len(path.name.encode()) > 240 or name in paths
                or any(path.is_relative_to(base) for base in reserved)
                or any(part.startswith(".") for part in path.parts)
                or (len(path.parts) > 1 and path.parts[1] in ("proc", "dev", "sys", "etc", "root", "boot"))
                or path.resolve(strict=True) != path):
            raise ValueError("请选择本地普通文件，不能是链接或重复路径")
        paths.append(name)
        ids.append(file_identity(path.lstat()))
    if sum(i[2] for i in ids) > MAX_FILE_SIZE or len(json.dumps([paths, ids], ensure_ascii=False).encode()) > 60000:
        raise ValueError("文件总量或路径长度超过上限，请分批发送")
    return paths, ids


def valid_image(size):
    return (0 < size.width() <= 16384 and 0 < size.height() <= 16384
            and size.width() * size.height() <= IMAGE_LIMIT)


class RemotePaste(QObject):
    changed = Signal()
    review = Signal()

    def __init__(self, ui, bridge):
        super().__init__(ui)
        self.ui, self.bridge = ui, bridge
        self._owner = None
        self._changed = self._copied = 0
        self._files = []
        self._ids = []
        self._image = None
        self._stage = None
        self._task = None
        self._copy = None
        self._received_count = 0
        self._deadline = QTimer(self)
        self._deadline.setSingleShot(True)
        self._deadline.timeout.connect(self.clear)
        self._cleanup = QTimer(self)
        self._cleanup.setSingleShot(True)
        self._cleanup.timeout.connect(self._remove_stage)
        self._clipboard = None
        bridge.receivedFiles.connect(self._received)

    active = Property(bool, lambda self: self._owner is not None, notify=changed)
    receivedCount = Property(int, lambda self: self._received_count, notify=changed)
    reviewing = Property(bool, lambda self: bool(self._files) or self._image is not None, notify=changed)

    @Property(str, notify=changed)
    def preview(self):
        if self._image is None:
            return ""
        thumb = self._image.scaled(304, 160, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        buffer = QBuffer()
        if buffer.open(QIODevice.WriteOnly) and thumb.save(buffer, "PNG"):
            return "data:image/png;base64," + bytes(buffer.data().toBase64()).decode()
        return ""

    @Property("QVariantList", notify=changed)
    def entries(self):
        if self._image is not None:
            return [dict(name="剪贴板图片.png", detail=f"{self._image.width()} × {self._image.height()}")]
        return [dict(name=name, detail=self.ui.format_size(identity[2]))
                for name, identity in zip(self._files, self._ids)]

    def _route(self):
        state = self.bridge.state
        if (self.bridge.values.get("clipboard") and self.bridge.values.get("enabled")
                and state.get("active") and state.get("files_ready") and not state.get("file_only")
                and state.get("session") and state.get("clipboard_interval")):
            return state["session"], state["clipboard_interval"]

    def sync(self):
        route = self._route()
        if route != self._owner:
            self.shutdown()
            if route and isinstance(QGuiApplication.instance(), QGuiApplication):
                self._owner = route
                self._clipboard = QGuiApplication.clipboard()
                self._clipboard.dataChanged.connect(self._on_change)
            self.changed.emit()
        transfer = self.bridge.state.get("transfer") or {}
        incoming = self.bridge.state.get("incoming") or {}
        count = incoming.get("count", 0) if incoming.get("state") == "done" and self.active else 0
        if self._received_count != count:
            self._received_count = count
            self.changed.emit()
        if transfer.get("busy"):
            self.clear()
        if self._stage:
            if transfer.get("busy") and not self._task:
                self._task = transfer.get("task")
                self._cleanup.stop()
            elif self._task and (not transfer.get("busy") or self._task != transfer.get("task")):
                self._remove_stage()

    def _on_change(self):
        self._changed += 1
        self._copied = time.monotonic()
        self._copy = None
        self.clear()

    @Slot()
    def clear(self):
        self._deadline.stop()
        if self.reviewing:
            self._files, self._ids, self._image = [], [], None
            self.changed.emit()

    def _remove_stage(self):
        self._cleanup.stop()
        if self._stage:
            self._stage.cleanup()
        self._stage, self._task = None, None

    def shutdown(self):
        if self._clipboard:
            self._clipboard.dataChanged.disconnect(self._on_change)
        self._owner = self._clipboard = self._copy = None
        self._copied = 0
        self.clear()
        self._remove_stage()

    def _live(self):
        return self._owner and self._owner == self._route() and self._clipboard

    def _selection(self, urls):
        return local_selection(urls, private=(self.ui.paths.runtime, self.ui.paths.config))

    @Slot()
    def prepare(self):
        if not self._live() or self.ui.remoteSending or self._stage:
            self.ui.toast.emit("请等待远控剪贴板和文件通道就绪")
            return
        if not self._copied or time.monotonic() - self._copied > 60:
            self.ui.toast.emit("请在本次控制期间重新复制文件或图片")
            return
        self.clear()
        revision = self._changed
        try:
            mime = self._clipboard.mimeData()
            if mime and mime.hasUrls():
                self._files, self._ids = self._selection(mime.urls())
            elif mime and mime.hasImage():
                image = mime.imageData()
                image = image.toImage() if isinstance(image, QPixmap) else image
                if not isinstance(image, QImage) or not valid_image(image.size()):
                    raise ValueError("剪贴板没有可用图片，或图片超过 1600 万像素")
                self._image = image.copy()
            else:
                raise ValueError("请先复制图片或普通文件。文字由远控剪贴板同步。")
            if revision != self._changed or not self._live():
                raise ValueError("剪贴板或会话已更换")
        except (OSError, RuntimeError, ValueError) as error:
            self.clear()
            self.ui.toast.emit(str(error) if type(error) is ValueError else "剪贴板中的文件不可用")
            return
        self._deadline.start(30000)
        self.changed.emit()
        self.review.emit()

    @Slot()
    def send(self):
        if not self.reviewing or not self._live() or self.ui.remoteSending or not self._deadline.isActive():
            self.clear()
            return
        try:
            files, identities = self._files, self._ids
            if self._image is not None:
                self._stage = tempfile.TemporaryDirectory(dir=self.ui.paths.runtime, prefix="clip-")
                name = Path(self._stage.name) / "剪贴板图片.png"
                if not self._image.save(str(name), "PNG"):
                    raise ValueError()
                name.chmod(0o600)
                files, identities = [str(name)], [file_identity(name.lstat())]
                self._cleanup.start(15000)
            elif self._selection([QUrl.fromLocalFile(p) for p in files]) != (files, identities):
                raise ValueError()
            if not self.bridge.send("send_clipboard", session=self._owner[0], interval=self._owner[1],
                                    files=files, identities=identities):
                raise ValueError()
            self._copied = 0
        except (ValueError, OSError, RuntimeError):
            self._remove_stage()
            self.ui.toast.emit("无法发送，文件或远控连接可能已改变")
        finally:
            self.clear()

    @Slot(bool)
    def copyReceived(self, as_image):
        if not self._live():
            return
        data = self.bridge.state.get("incoming") or {}
        token = data.get("token")
        if (not token or data.get("state") != "done" or not 1 <= data.get("count", 0) <= 64
                or as_image and data["count"] != 1):
            self.ui.toast.emit("请先接收文件，每次最多复制 64 项")
            return
        self._copy = token, as_image, time.monotonic() + 5
        if not self.bridge.send("copy_received", session=self._owner[0], interval=self._owner[1], token=token):
            self._copy = None
            self.ui.toast.emit("远控文件通道已断开")

    def _received(self, reply):
        if (not self._copy or not self._live() or self._owner != (reply.get("session"), reply.get("interval"))
                or self._copy[0] != reply.get("token") or self._copy[2] < time.monotonic()
                or (self.bridge.state.get("incoming") or {}).get("token") != reply.get("token")):
            return
        _, as_image, _ = self._copy
        self._copy = None
        try:
            files = reply["files"]
            urls = [QUrl.fromLocalFile(item["path"]) for item in files]
            paths, ids = self._selection(urls)
            if ids != [item["identity"] for item in files]:
                raise ValueError()
            if as_image:
                if len(paths) != 1 or ids[0][2] > 32 * 1024 * 1024:
                    raise ValueError()
                reader = QImageReader(paths[0])
                reader.setDecideFormatFromContent(True)
                if bytes(reader.format()) not in (b"png", b"jpeg", b"webp", b"bmp") or not valid_image(reader.size()):
                    raise ValueError()
                image = reader.read()
                if image.isNull() or not valid_image(image.size()) or file_identity(os.lstat(paths[0])) != ids[0]:
                    raise ValueError()
                self._clipboard.setImage(image)
            else:
                mime = QMimeData()
                mime.setUrls(urls)
                self._clipboard.setMimeData(mime)
            self._copied = 0
            self.ui.toast.emit("已复制接收的图片" if as_image else "已复制接收的文件")
        except (KeyError, OSError, ValueError, RuntimeError, TypeError):
            self.ui.toast.emit("未能复制，请检查文件是否仍存在或图片格式是否受支持")

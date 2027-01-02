"""Review desktop clipboard file lists before importing to the current phone directory."""
from pathlib import Path
import stat
import time

from PySide6.QtCore import QObject, Property, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QGuiApplication

from native_backend import PROJECT_ROOT
from phone_files import storage_path


def clipboard_urls(mime):
    if mime is None:
        return []
    if any(fmt.lower().split(";")[0] in {"x-kde-passwordmanagerhint", "application/x-kde-passwordmanagerhint",
                                         "application/x-keepassxc"} for fmt in mime.formats()):
        raise ValueError("不能发送标为敏感的剪贴板内容")
    if mime.hasUrls() and (urls := mime.urls()):
        return urls
    # GNOME file managers may offer only x-special/gnome-copied-files.
    encoded = bytes(mime.data("x-special/gnome-copied-files"))
    if len(encoded) > 1024 * 1024:
        raise ValueError("文件列表过长，请分批粘贴")
    lines = encoded.splitlines()
    if not lines or lines[0] not in (b"copy", b"cut"):
        return []
    return [QUrl.fromEncoded(line, QUrl.StrictMode) for line in lines[1:]]


def binding(path, selection):
    info = path.lstat()
    folder = stat.S_ISDIR(info.st_mode)
    if not (folder or stat.S_ISREG(info.st_mode)) or path.resolve(strict=True) != path:
        raise ValueError("请选择本机普通文件或目录，不能发送链接")
    return dict(selection=selection, dev=info.st_dev, ino=info.st_ino, size=info.st_size,
                ctime=divmod(info.st_ctime_ns, 10**9), mtime=divmod(info.st_mtime_ns, 10**9),
                upload_folder=folder)


def sources(urls, paths, selection):
    if not 1 <= len(urls) <= 200:
        raise ValueError("请从电脑的文件管理器复制文件或文件夹，每次最多 200 项")
    private = (paths.config, paths.runtime, PROJECT_ROOT / "work/native-config")
    items = {}
    for url in urls:
        if (not url.isValid() or not url.isLocalFile() or url.host() not in ("", "localhost")
                or url.hasQuery() or url.hasFragment()):
            raise ValueError("剪贴板包含非本机文件")
        path = Path(url.toLocalFile())
        if (not path.is_absolute() or not path.name or not str(path).isprintable()
                or "\\" in str(path) or ".." in path.parts or len(str(path).encode()) > 4096
                or path.parts[1] in ("proc", "sys", "dev", "boot", "root", "etc")
                or any(path.is_relative_to(p) or p.is_relative_to(path) for p in private)
                or any(path == other or path.is_relative_to(other) or other.is_relative_to(path) for other in items)):
            raise ValueError("请移除重复、嵌套或受保护的目录和文件")
        items[path] = binding(path, selection)
    return items


class PhonePaste(QObject):
    changed = Signal()
    review = Signal()

    def __init__(self, ui):
        super().__init__(ui)
        self.ui = ui
        self._items = {}
        self._owner = self._clipboard = None
        self._expires = 0
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.clear)
        ui.filesChanged.connect(self.sync)
        ui.connectionChanged.connect(self.sync)
        ui.fileActionsChanged.connect(self.sync)

    active = Property(bool, lambda self: self._owner is not None, notify=changed)
    target = Property(str, lambda self: self._owner[3] if self._owner else "", notify=changed)

    @Property("QVariantList", notify=changed)
    def entries(self):
        return [dict(name=p.name, path=str(p), detail="整个文件夹" if info["upload_folder"]
                     else self.ui.format_size(info["size"])) for p, info in self._items.items()]

    @Slot()
    def clear(self):
        self._timer.stop()
        if self._clipboard is not None:
            self._clipboard.dataChanged.disconnect(self.clear)
            self._clipboard = None
        if self._owner is not None:
            self._owner = None
            self._items.clear()
            self.changed.emit()

    def _current(self):
        ui = self.ui
        if (ui.fileCategory or ui.searchWord or ui.fileBusy or ui.loading or not ui.uploadReady
                or not ui.multiDevice or not ui.managementReady or type(ui._selection) is not int):
            raise ValueError("请在当前设备的文件夹内粘贴")
        device = ui.active_file_device(upload=True).casefold()
        state = ui.paths.read_json("oplus-connectd-state.json", {})
        if (not isinstance(state, dict) or type(state.get("paste_guard_api")) is not int
                or state["paste_guard_api"] != 1 or state.get("multi_device") is not True
                or type(state.get("selection")) is not int or state["selection"] != ui._selection
                or str(state.get("device_id", "")).casefold() != device or state.get("connected") is not True):
            raise ValueError("请更新并重启连接服务后粘贴电脑文件")
        return device, ui._selection, ui.fileRevision, storage_path(ui.remotePath, root_allowed=True)

    def sync(self):
        if self.active:
            try:
                if self._owner == self._current() and time.monotonic() < self._expires:
                    return
            except (OSError, ValueError):
                pass
            self.clear()

    @Slot()
    def prepare(self):
        self.clear()
        try:
            owner = self._current()
            clipboard = QGuiApplication.clipboard()
            self._clipboard = clipboard
            clipboard.dataChanged.connect(self.clear)
            items = sources(clipboard_urls(clipboard.mimeData()), self.ui.paths, owner[1])
            if self._clipboard is not clipboard or owner != self._current():
                raise ValueError("剪贴板或设备已变化，请重新粘贴")
        except (OSError, RuntimeError, ValueError) as error:
            self.clear()
            self.ui.toast.emit(str(error) if type(error) is ValueError else "无法读取剪贴板中的本机文件")
            return
        self._owner, self._items = owner, items
        self._expires = time.monotonic() + 60
        self._timer.start(60000)
        self.changed.emit()
        self.review.emit()

    @Slot()
    def send(self):
        self.sync()
        if not self.active:
            return
        owner, items = self._owner, self._items.copy()
        try:
            live = sources(clipboard_urls(self._clipboard.mimeData()), self.ui.paths, owner[1])
            if (live != items or not self.active or owner != self._current()
                    or time.monotonic() >= self._expires):
                raise ValueError("文件、剪贴板或目标目录已变化，请重新粘贴")
            self.clear()
            names = [str(p) for p in items]
            guards = {str(p): guard for p, guard in items.items()}
            if self.ui.transfer_queue.add("导入", names, owner[3], device=owner[0], reviewed=guards):
                self.ui.toast.emit(f"已加入发送队列，共 {len(names)} 项")
        except (ValueError, OSError, RuntimeError) as error:
            self.clear()
            self.ui.toast.emit(str(error) if type(error) is ValueError else "文件不可用，请重新粘贴")

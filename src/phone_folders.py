"""A directory picker independent of the main phone file listing and clipboard."""
from pathlib import PurePosixPath
import time

from PySide6.QtCore import QObject, Property, Signal, Slot

from native_backend import PHONE_ROOT
from phone_files import management_request, require_success, storage_path
from album_folders import album_items

PAGE = 50
API = "file.select.path"


def folder_page(message, directory, requested):
    data = require_success(message).get("data")
    if not isinstance(data, dict) or data.get("currentPath") != directory:
        # FileSelectPathService may silently fall back to internal storage.
        raise ValueError("设备返回了其他目录，请重新选择")
    raw, page, total = data.get("result"), data.get("pageNo"), data.get("total")
    if (not isinstance(raw, list) or len(raw) > PAGE or type(page) is not int or not 1 <= page <= requested
            or type(total) is not int or not 0 <= total < 2**31
            or (page-1)*PAGE + len(raw) > total):
        raise ValueError("设备返回的目录分页无效")
    paths = {}
    for row in raw:
        if not isinstance(row, dict) or not (row.get("fileType") in ("files", "directory", "folder", "dir")
                                             or row.get("isDir") is True):
            continue
        try:
            path = storage_path(row.get("filePath"))
        except ValueError:
            continue
        folder = PurePosixPath(path)
        if (path == row["filePath"] and str(folder.parent) == directory and folder.name.isprintable()
                and not folder.name.startswith(".") and len(folder.name.encode("utf-8")) <= 255):
            paths[path] = folder.name
    return [dict(path=p, name=name) for p, name in paths.items()], page, page * PAGE < total and len(raw) == PAGE


class PhoneFolders(QObject):
    changed = Signal()
    invalidated = Signal()

    def __init__(self, ui):
        super().__init__(ui)
        self.ui = ui
        self._owner = self._pending = None
        self._rows = []
        self._directory, self._page, self._next = PHONE_ROOT, 1, False
        self._error = self._action = ""
        self._indices = []
        self._valid = False

    folders = Property("QVariantList", lambda self: self._rows, notify=changed)
    path = Property(str, lambda self: self._directory, notify=changed)
    page = Property(int, lambda self: self._page, notify=changed)
    canGoUp = Property(bool, lambda self: self._directory != PHONE_ROOT, notify=changed)
    hasNext = Property(bool, lambda self: self._next, notify=changed)
    loading = Property(bool, lambda self: self._pending is not None, notify=changed)
    error = Property(str, lambda self: self._error, notify=changed)
    valid = Property(bool, lambda self: self._valid and not self._pending, notify=changed)

    def reset(self):
        active = self._owner is not None
        self.close()
        if active:
            self.invalidated.emit()

    @Slot()
    def close(self):
        self._owner = self._pending = None
        self._rows, self._indices = [], []
        self._directory, self._page, self._next = PHONE_ROOT, 1, False
        self._error = self._action = ""
        self._valid = False
        self.changed.emit()

    def _current(self):
        ui = self.ui
        return (self._owner and ui.managementReady and not ui.loading
                and self._owner == (ui._active_device, ui._selection, ui.fileRevision))

    @Slot(str, "QVariantList", int, result=bool)
    def begin(self, action, indices, revision):
        ui = self.ui
        self.close()
        try:
            device = ui.active_file_device(management=True)
            if (not indices or action not in ("copy", "move", "album_copy", "album_move") or revision != ui.fileRevision
                    or ui.fileBusy or ui.loading or ui.fileCategory == 1001 and not ui.searchWord
                    or not ui.multiDevice or type(ui._selection) is not int):
                raise ValueError("请重新选择手机文件")
            items = album_items(ui, indices) if action.startswith("album_") else ui.workspace._selection(indices)
            if len(items) > 200 or any(item.get("bucket") for item in items):
                raise ValueError("请选择不超过 200 项手机文件或文件夹")
            for item in items:
                storage_path(item.get("path"))
            self._owner = (device.casefold(), ui._selection, revision)
            self._action, self._indices = action, list(indices)
            initial = ui.remotePath if not ui.fileCategory and not ui.searchWord else PHONE_ROOT
            self._request(initial, 1)
            return True
        except ValueError as error:
            ui.toast.emit(str(error))
            return False

    def _request(self, directory, page):
        if not self._current():
            self.reset()
            return
        self._pending = None
        self._error = ""
        self._valid = False
        try:
            directory = storage_path(directory, root_allowed=True)
            if not PurePosixPath(directory).is_relative_to(PHONE_ROOT) or not 1 <= page <= 2**31 // PAGE:
                raise ValueError("目录选择器仅支持手机内部共享存储")
            req = management_request(self.ui.active_file_device(management=True), API,
                                     dict(filePath=directory, pageNo=page, pageSize=PAGE, sortOrder=0))
            if not self.ui.write_file_request(req):
                raise ValueError("手机文件通道不可用，请重试")
            self._pending = (req["sessionId"], directory, page, time.monotonic()+12)
        except ValueError as error:
            self._error = str(error)
        self.changed.emit()

    @Slot(str)
    def browse(self, directory):
        self._request(directory, 1)

    @Slot()
    def up(self):
        if self.canGoUp:
            self._request(str(PurePosixPath(self._directory).parent), 1)

    @Slot(int)
    def turn(self, direction):
        if not self._pending and ((direction == 1 and self._next) or (direction == -1 and self._page > 1)):
            self._request(self._directory, self._page + direction)

    def tick(self, now):
        if self._owner and not self._current():
            self.reset()
        elif self._pending and now >= self._pending[-1]:
            self._pending = None
            self._error = "读取目标目录超时，请重试"
            self.changed.emit()

    def handle(self, session, message):
        if not self._pending or self._pending[0] != session:
            return False
        if message.get("api") != API or str(message.get("deviceId", "")).casefold() != self._owner[0]:
            return True
        self.tick(time.monotonic())
        if self._pending:
            _, path, page, _ = self._pending
            self._pending = None
            try:
                self.ui.active_file_device(management=True)
                self._rows, self._page, self._next = folder_page(message, path, page)
                self._directory = path
                self._valid = True
            except ValueError as error:
                self._error = str(error)
            self.changed.emit()
        return True

    @Slot(str, int, bool, result=bool)
    def submit(self, value, conflict, manual):
        if not self._current() or (not manual and (not self.valid or self._directory != value)):
            self._error = "请核对当前目录和文件列表"
            self.changed.emit()
            return False
        try:
            if self._action.startswith("album_"):
                if not self.ui.albumFolders.begin(self._action[6:], self._indices, self._owner[2], value, conflict):
                    return False
            else:
                self.ui.workspace.perform(self._action, self._indices, value, self._owner[2], time.monotonic(),
                                          conflict=conflict)
        except ValueError as error:
            self._error = str(error)
            self.changed.emit()
            return False
        self.close()
        return True

"""Review explicit whole-folder operations from Android's image album list."""
import json
from pathlib import PurePosixPath
import time

from PySide6.QtCore import QObject, Property, Signal, Slot

from native_backend import PHONE_ROOT, album_cover, album_directory
from phone_files import file_operation_request, management_request, require_success, storage_path
from phone_metadata import read_details
from transfer_queue import ACTIVE


def album_items(ui, indices):
    if (not ui.multiDevice or type(ui._selection) is not int or ui.fileCategory != 1
            or ui.albumName or ui.searchWord or ui.loading or ui.fileBusy or not ui.managementReady
            or not 1 <= len(indices) <= 200):
        raise ValueError("请在图片分类中重新选择相册")
    folders = []
    for item in ui.workspace._selection(indices):
        path = album_directory(item.get("bucket"))
        if (not path or item.get("path") != path or item.get("albumRoot") != path
                or storage_path(path) != path or item.get("is_dir") is not True):
            raise ValueError("无法确认相册所在目录，请进入相册选择图片")
        folder = PurePosixPath(path)
        if path in (PHONE_ROOT + "/Pictures/Screenshots", PHONE_ROOT + "/DCIM/Screenshots"):
            raise ValueError("截图可能来自多个目录，请在全部文件中分别管理")
        if (not album_cover(path, item.get("cover")) or folder.name.casefold() == "android"
                or folder.parent == PurePosixPath(PHONE_ROOT) and folder.name.casefold() in ("pictures","dcim","download")):
            # Never turn an album shortcut into a mutation of a system media root.
            raise ValueError("相册封面与目录不匹配，请在全部文件中确认路径")
        if any(folder.is_relative_to(row["path"]) or PurePosixPath(row["path"]).is_relative_to(folder)
               for row in folders):
            raise ValueError("请不要同时选择重复或互相包含的目录")
        folders.append(dict(path=path, name=folder.name, is_dir=True))
    return folders


def details(message, paths):
    raw = require_success(message).get("result")
    if isinstance(raw, str) and len(raw) <= 1024 * 1024:
        raw = json.loads(raw)
    if not isinstance(raw, list) or len(raw) != len(paths):
        raise ValueError("手机没有返回完整的目录信息")
    found = []
    for row, path in zip(raw, paths):
        data = read_details({"result": {"result": [row]}}, path, True)
        if (row.get("fileType") != "files" or data["mtime"] < 315532800
                or "children" not in data):
            raise ValueError("无法确认手机目录")
        found.append(dict(path=path, name=PurePosixPath(path).name, **data))
    return found


class AlbumFolders(QObject):
    changed = Signal()
    requested = Signal()
    closed = Signal()
    rows = Property("QVariantList", lambda self: self._rows, notify=changed)
    operation = Property(str, lambda self: self._action, notify=changed)
    destination = Property(str, lambda self: self._target, notify=changed)
    keepBoth = Property(bool, lambda self: self._conflict == 1, notify=changed)
    loading = Property(bool, lambda self: bool(self._query), notify=changed)
    error = Property(str, lambda self: self._error, notify=changed)
    ready = Property(bool, lambda self: bool(self._rows and not self._query and self._owner), notify=changed)

    def __init__(self, ui):
        super().__init__(ui)
        self.ui = ui
        self._owner = None
        self.reset()

    @Slot()
    def reset(self):
        active = self._owner is not None
        self._query = self._owner = self._conflict = None
        self._action = self._target = self._error = ""
        self._indices, self._folders, self._rows = [], [], []
        if active:
            self.changed.emit()
            self.closed.emit()

    @Slot("QVariantList", int, result=str)
    def reason(self, indices, revision):
        if revision != self.ui.fileRevision:
            return "请重新选择相册"
        try:
            album_items(self.ui, indices)
            return ""
        except ValueError as error:
            return str(error)

    def _device(self):
        ui = self.ui
        state = ui.paths.read_json("oplus-connectd-state.json", {})
        if (not isinstance(state, dict) or state.get("connected") is not True or state.get("multi_device") is not True
                or type(state.get("selection")) is not int or state["selection"] != ui._selection
                or state.get("file_ready") is not True and state.get("management_ready") is not True
                or not isinstance(state.get("device_id"), str)
                or state["device_id"].casefold() != self._owner[0]
                or (ui._active_device, ui._selection, ui.fileRevision) != self._owner
                or album_items(ui, self._indices) != self._folders):
            raise ValueError("相册或连接已变化，请重新选择")
        if any(job["device"] == self._owner[0] and job["state"] in ACTIVE | {"queued"}
               for job in ui.transfer_queue.jobs):
            raise ValueError("请等待当前设备的传输结束")
        return state["device_id"]

    def _check(self, final_name=None):
        request = management_request(self._device(), "file.info.search",
                                     {"list": [f["path"] for f in self._folders]})
        if not self.ui.write_file_request(request):
            raise ValueError("无法核对目录，请检查手机连接或减少选择数量")
        self._query = request["sessionId"], time.monotonic() + 12, final_name
        self._error = ""
        self.changed.emit()

    @Slot(str, "QVariantList", int, str, int, result=bool)
    def begin(self, action, indices, revision, target="", conflict=0):
        self.reset()
        ui = self.ui
        try:
            if (action not in ("copy", "move", "rename", "delete") or revision != ui.fileRevision
                    or (action == "rename" and len(indices) != 1)):
                raise ValueError("请重新选择要管理的相册目录")
            self._folders = album_items(ui, indices)
            self._owner = (ui._active_device, ui._selection, revision)
            self._indices, self._action = list(indices), action
            if action in ("copy", "move"):
                self._target = storage_path(target, root_allowed=True)
                self._conflict = conflict
                file_operation_request(self._device(), action, self._folders, value=self._target, conflict=conflict)
            self._check()
        except ValueError as error:
            self.reset()
            ui.toast.emit(str(error))
            return False
        self.requested.emit()
        return True

    @Slot(str)
    def submit(self, name):
        if not self.ready:
            return
        try:
            value = name if self._action == "rename" else self._target
            if self._action == "rename" and (not name.isprintable() or name != name.strip() or name.startswith(".")):
                raise ValueError("请使用可见的文件夹名，去掉首尾空格和开头的点")
            file_operation_request(self._device(), self._action, self._folders, value=value, conflict=self._conflict)
            self._check(value)
        except ValueError as error:
            self._error = str(error)
            self.changed.emit()

    def invalidate(self, folders):
        if self._owner and any(folder["path"] in folders or str(PurePosixPath(folder["path"]).parent) in folders
                               for folder in self._folders):
            self._failed("手机目录有变化，请刷新相册后重新选择")

    def _failed(self, message):
        self._query = None
        self._rows = []
        self._error = message
        self.changed.emit()

    def tick(self):
        if self._query and time.monotonic() >= self._query[1]:
            self._failed("核对手机目录超时，未提交操作")

    def handle(self, session, message):
        if not self._query or session != self._query[0]:
            return False
        if (message.get("api") != "file.info.search"
                or str(message.get("deviceId", "")).casefold() != self._owner[0]):
            return True
        self.tick()
        if not self._query:
            return True
        _, _, value = self._query
        self._query = None
        try:
            self._device()
            if str(message.get("statusCode")) not in ("200", "0"):
                raise ValueError("未能核对手机目录")
            fresh = details(message, [f["path"] for f in self._folders])
            if value is None:
                self._rows = fresh
                self.changed.emit()
            elif self._rows != fresh:
                self._failed("目录信息已经改变，未执行操作。请刷新相册后重新选择")
            else:
                self.ui.workspace.perform(self._action, self._indices, value, self._owner[2], time.monotonic(),
                                          conflict=self._conflict, album_folders=self._folders)
                self.reset()
        except (ValueError, TypeError, OverflowError, OSError, RecursionError) as error:
            self._failed(str(error) if type(error) is ValueError else "目录信息无效，未提交操作")
        return True

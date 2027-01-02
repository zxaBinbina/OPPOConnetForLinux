"""Export a completed local copy to a Linux application, never a synthetic phone path."""
from pathlib import Path, PurePosixPath
import stat

from PySide6.QtCore import QMimeData, QObject, Property, QTimer, QUrl, Qt, Signal, Slot
from PySide6.QtGui import QDrag, QGuiApplication, QIcon, QWindow

from phone_files import storage_path
from native_backend import ALBUM_DOWNLOAD, album_directory

MARKER = "application/x-oppo-connect-saved-copy"


def file_stamp(path):
    """Do not substitute a different local file for an earlier download."""
    try:
        if not path or path.is_symlink():
            return
        m = path.lstat()
        if stat.S_ISREG(m.st_mode) or stat.S_ISDIR(m.st_mode):
            return [m.st_dev, m.st_ino, m.st_ctime_ns, m.st_size]
    except OSError:
        return


def mime_data(paths):
    mime = QMimeData()
    urls = [QUrl.fromLocalFile(str(p)) for p in paths]
    mime.setUrls(urls)
    mime.setData("application/x-kde-cutselection", b"0")
    mime.setData("x-special/gnome-copied-files", b"copy\n" + b"\n".join(bytes(u.toEncoded()) for u in urls))
    mime.setData(MARKER, b"1")
    return mime


def local_copy(queue, job):
    if (not job or job.get("state") != "done" or job.get("action") not in ("下载", "预览", "编辑", ALBUM_DOWNLOAD)
            or not job.get("savedStamp")):
        return
    path = queue.local_file(job, allow_folder=True)
    if path and file_stamp(path) == job["savedStamp"] and path.is_dir() == bool(job.get("folder")):
        return path


class DesktopFiles(QObject):
    changed = Signal()

    def __init__(self, ui):
        super().__init__(ui)
        self.ui = ui
        self._drag = None
        self._pending = None
        self.timer = QTimer(self)
        self.timer.setInterval(150)
        self.timer.timeout.connect(self.tick)

    dragging = Property(bool, lambda self: self._drag is not None, notify=changed)
    preparing = Property(bool, lambda self: self._pending is not None, notify=changed)

    def _send(self, window, paths, action):
        if not paths or len(set(paths)) != len(paths) or self._drag:
            return False
        if action == "copy":
            QGuiApplication.clipboard().setMimeData(mime_data(paths))
            self.ui.toast.emit(f"已复制 {len(paths)} 项，可粘贴到电脑文件夹")
            return True
        if action != "drag" or not isinstance(window, QWindow) or not window.isVisible():
            return False
        self._drag = drag = QDrag(window)
        drag.setMimeData(mime_data(paths))
        icon = QIcon.fromTheme("folder" if paths[0].is_dir() else "text-x-generic")
        if not icon.isNull():
            drag.setPixmap(icon.pixmap(40, 40))
        self.changed.emit()
        try:
            drag.exec(Qt.DropAction.CopyAction, Qt.DropAction.CopyAction)
        finally:
            self._drag = None
            self.changed.emit()
        return True

    def copy_local(self, path):
        return self._send(None, [path], "copy")

    @Slot(QObject, str, str)
    def saved(self, window, ident, action):
        queue = self.ui.transfer_queue
        job = next((j for j in queue.jobs if j["id"] == ident), None)
        path = local_copy(queue, job)
        if not path or not self._send(window, [path], action):
            self.ui.toast.emit("副本已变化或不可用，请在接收目录中确认")

    @Slot()
    def release(self):
        if self._pending:
            self.timer.stop()
            self._pending = None
            self.changed.emit()

    def _selection(self, indices, revision):
        ui = self.ui
        if (ui.loading or ui.fileBusy or revision != ui.fileRevision or not ui.managementReady
                or not 1 <= len(indices) <= 200 or (ui.fileCategory == 1001 and not ui.searchWord)):
            raise ValueError("列表已变化或当前选择不可拖出")
        device = ui.active_file_device(management=True).casefold()
        items = []
        for index in indices:
            if type(index) is not int or not 0 <= index < len(ui.files):
                raise ValueError("请重新选择文件")
            row = ui.files[index]
            path = storage_path(row.get("path"))
            if row.get("bucket"):
                if (row.get("is_dir") is not True or ui.fileCategory != 1 or ui.albumName or ui.searchWord
                        or path != row.get("albumRoot") or album_directory(row["bucket"]) != path):
                    raise ValueError("请先进入相册并选择实际文件")
            elif (type(row.get("is_dir")) is not bool or path != row.get("path")
                  or row.get("name") != PurePosixPath(path).name):
                raise ValueError("请先进入相册并选择实际文件")
            items.append(row)
        if len({bool(i.get("bucket")) for i in items}) > 1:
            raise ValueError("请单独选择相册")
        if len({i["path"] for i in items}) != len(items):
            raise ValueError("所选项目重复")
        return device, items

    def _copies(self, device, items, expected=None):
        queue = self.ui.transfer_queue
        found, waiting, missing = {}, {}, []
        for item in items:
            remote = item["path"]
            action = ALBUM_DOWNLOAD if item.get("bucket") else "下载"
            job = next((j for j in queue.jobs if j["device"] == device and j["path"] == remote
                        and j["action"] == action and bool(j.get("folder")) == item["is_dir"]
                        and (action != ALBUM_DOWNLOAD or j["target"] == item["bucket"])), None)
            if expected and remote in expected and (not job or job["id"] != expected[remote]):
                raise ValueError("传输任务已变化")
            if job and job["state"] in ("queued", "running", "waiting", "confirming"):
                waiting[remote] = job["id"]
                continue
            path = local_copy(queue, job)
            if (path and job.get("remoteDate", "") == item.get("modified", "")
                    and job.get("remoteTime", 0) == item.get("mtime", 0)
                    and (action != ALBUM_DOWNLOAD or job.get("photoCount", -1) == item.get("photoCount", -1))
                    and (item["is_dir"] or not item.get("size") or job["savedStamp"][3] == item["size"])):
                found[remote] = path
            else:
                missing.append(remote)
        return found, waiting, missing

    @Slot(QObject, "QVariantList", int, str, result=str)
    def selection(self, window, indices, revision, action):
        """Keep a drag alive only while the initiating button remains held."""
        if self._drag or action not in ("drag", "copy"):
            return ""
        self.release()
        ui = self.ui
        try:
            device, items = self._selection(indices, revision)
            found, waiting, missing = self._copies(device, items)
            if not missing and not waiting:
                self._send(window, [found[r["path"]] for r in items], action)
                return ""
            albums = bool(items[0].get("bucket"))
            if albums and missing and not ui.albumDownloadReady:
                raise ValueError("保存相册需要完整的文件传输服务")
            if missing and not ui.fileReady and ui.verifiedDownloadReady:
                if len(items) != 1 or (items[0]["is_dir"] and not ui.verifiedFolderReady):
                    raise ValueError("请逐项验证下载，再从传输记录拖出")
                return "verify"
            if action == "copy":
                raise ValueError("请先下载，再复制电脑上的副本")
            if missing:
                if not ui._tracked or not ui.fileReady:
                    raise ValueError("手机文件传输服务尚未就绪")
                if albums and any(r.get("photoCount", -1) > 10000 for r in items if r["path"] in missing):
                    raise ValueError("相册超过一万项，请进入相册分批保存")
                options = {"buckets": {r["path"]: r["bucket"] for r in items}} if albums else {}
                ui.transfer_queue.add(ALBUM_DOWNLOAD if albums else "下载", missing, device=device, **options,
                    folders={r["path"] for r in items if r["is_dir"]},
                    on_queued=lambda ids: waiting.update(zip(missing, ids)))
            self._pending = (window, indices, revision, device, ui._selection, waiting)
            self.changed.emit()
            self.timer.start()
            ui.toast.emit("正在下载，按住鼠标等待拖出，或稍后从传输记录拖出")
        except (ValueError, OSError) as error:
            ui.toast.emit(str(error))
        return ""

    def tick(self):
        if not self._pending:
            return
        window, indices, revision, device, epoch, waiting = self._pending
        try:
            if (not QGuiApplication.mouseButtons() & Qt.MouseButton.LeftButton or not window.isVisible()
                    or self.ui._selection != epoch):
                self.release()
                return
            peer, items = self._selection(indices, revision)
            if peer != device:
                self.release()
                return
            found, active, missing = self._copies(peer, items, waiting)
            if missing or any(waiting.get(path) != ident for path, ident in active.items()):
                self.release()
                return
            if not active:
                self.release()
                self._send(window, [found[i["path"]] for i in items], "drag")
        except (RuntimeError, OSError, ValueError):
            self.release()

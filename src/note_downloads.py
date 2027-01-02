"""User-selected attachment batches, independent of the search page lifetime."""
from contextlib import contextmanager
from http.client import HTTPException
from io import BytesIO
import os
from pathlib import Path
import stat
import threading
import time
from urllib.parse import quote
from urllib.request import build_opener, HTTPRedirectHandler, ProxyHandler, Request
import uuid

from PySide6.QtCore import QObject, Property, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices

from native_backend import valid_download_directory
from note_cards import attachment, size_number, size_text

HOST = "https://owork-api-cn.oppo.com/owork-server/web/note/v2/"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def headers(session):
    if session.get("countryCode", "CN").upper() != "CN":
        raise ValueError("云便签搜索目前支持中国大陆账号")
    return {"appVersion": "17.100.15", "User-Agent": "OplusApp/17.100.15 deviceType/linux",
            "REQUEST_TYPE": "connect", "OCLOUD_ACCESS_TOKEN": session["token"],
            "OCLOUD_TERMINAL_BRAND": session.get("brand") or "Heytap"}


def folder_id(path):
    info = path.lstat()
    if not path.is_absolute() or not stat.S_ISDIR(info.st_mode) or not valid_download_directory(str(path)):
        raise ValueError("请选择本机文件夹")
    return info.st_dev, info.st_ino


@contextmanager
def partial(folder, expected_folder):
    """Keep cleanup bound to the original directory even if it moves."""
    directory = os.open(folder, os.O_DIRECTORY | os.O_PATH | os.O_NOFOLLOW)
    try:
        info = os.fstat(directory)
        if (info.st_dev, info.st_ino) != expected_folder:
            raise ValueError("接收目录已改变")
        name = ".oppo-note-" + uuid.uuid4().hex
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        with os.fdopen(os.open(name, flags, 0o600, dir_fd=directory), "wb") as output:
            try:
                yield directory, name, output
            finally:
                try:
                    named = os.stat(name, dir_fd=directory, follow_symlinks=False)
                    if os.path.samestat(os.fstat(output.fileno()), named):
                        os.unlink(name, dir_fd=directory)
                except FileNotFoundError:
                    pass
    finally:
        os.close(directory)


def download(session, record, directory, stop, *, target=None, current=lambda: True,
             progress=lambda done, total: None):
    name, remote, size, card = attachment(record)
    if stop.is_set() or not current():
        return
    if target is None:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        target = folder_id(directory)
    if folder_id(directory) != target:
        raise ValueError("接收目录已改变")
    if card is None:
        request = Request(
            HOST + "file-download/" + remote + "?fileName=" + quote(name, safe=""), headers=headers(session))
        stream = build_opener(ProxyHandler({}), NoRedirect).open(request, timeout=20)
    else:
        stream = BytesIO(card)
    with stream:
        if card is None:
            if (stream.status != 200 or stream.headers.get("code")
                    or stream.headers.get_content_type() in ("application/json", "text/html")):
                raise ValueError("附件暂时无法下载")
            expected = size_number(stream.headers.get("Content-Length"))
            if size >= 0 and expected >= 0 and size != expected:
                raise ValueError("附件大小已变化")
            if size < 0:
                size = expected
        if stop.is_set() or not current():
            return
        with partial(directory, target) as (parent, temp, output):
            read = getattr(stream, "read1", stream.read)
            while not stop.is_set():
                data = read(128 * 1024)
                if not data:
                    break
                if size >= 0 and output.tell() + len(data) > size:
                    raise ValueError("附件大小已变化")
                output.write(data)
                progress(output.tell(), size)
            if stop.is_set() or not current():
                return
            if size >= 0 and output.tell() != size:
                raise ValueError("附件接收不完整")
            count = output.tell()
            output.flush()
            info = os.fstat(output.fileno())
            if info.st_size != count or info.st_nlink != 1:
                raise ValueError("附件临时文件已变化")
            for i in range(10000):
                candidate = name if not i else f"{Path(name).stem} ({i}){Path(name).suffix}"
                if stop.is_set() or not current():
                    return
                if folder_id(directory) != target or not os.path.samestat(
                        info, os.stat(temp, dir_fd=parent, follow_symlinks=False)):
                    raise ValueError("接收目录或临时文件已改变")
                try:
                    os.link(temp, candidate, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
                    return candidate, count
                except FileExistsError:
                    pass
    raise ValueError("接收目录中同名文件过多")


class NoteDownloads(QObject):
    changed = Signal()
    _event = Signal(object, object)

    def __init__(self, ui):
        super().__init__(ui)
        self.ui = ui
        self._event.connect(self._update)
        self._job = self._folder = self._target = self._owner = None
        self._fraction = -1
        self._hint = self._detail = ""
        self._can_open = False
        self._retry = []

    busy = Property(bool, lambda self: self._job is not None, notify=changed)
    stopping = Property(bool, lambda self: self.busy and self._job.is_set(), notify=changed)
    progress = Property(float, lambda self: self._fraction, notify=changed)
    hint = Property(str, lambda self: self._hint, notify=changed)
    detail = Property(str, lambda self: self._detail, notify=changed)
    canOpen = Property(bool, lambda self: self._can_open, notify=changed)
    canRetry = Property(bool, lambda self: not self.busy and bool(self._retry), notify=changed)

    def reset(self):
        if self._job is not None:
            self._job.set()
        self._job = self._folder = self._target = self._owner = None
        self._fraction = -1
        self._hint = self._detail = ""
        self._can_open = False
        self._retry = []
        self.changed.emit()

    def check_account(self, session):
        if self._owner and (self.ui.account_store.is_expired(session) or session["token"] != self._owner):
            self.reset()

    @Slot()
    def cancel(self):
        if self.busy:
            self._job.set()
            self._hint = "正在停止，已保存的文件将保留"
            self.changed.emit()

    @Slot()
    def dismiss(self):
        if not self.busy:
            self.reset()

    @Slot()
    def openFolder(self):
        self.check_account(self.ui.account_store.load_session())
        if self._can_open:
            try:
                if folder_id(self._folder) == self._target and QDesktopServices.openUrl(
                        QUrl.fromLocalFile(str(self._folder))):
                    return
            except (ValueError, OSError):
                pass
            self.ui.toast.emit("无法打开保存位置，请检查目录是否已改变")

    @Slot()
    def retry(self):
        if self.canRetry:
            self.start(self._retry, self._owner, QUrl.fromLocalFile(str(self._folder)), self._target)

    def start(self, records, token, destination=QUrl(), expected=None):
        store = self.ui.account_store
        session = store.load_session()
        if (not records or self.busy or store.is_expired(session) or token != session["token"]):
            return
        try:
            if destination.isEmpty():
                folder = self.ui.paths.current_downloads()
                folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            elif (destination.isLocalFile() and destination.host() in ("", "localhost")
                  and not destination.hasQuery() and not destination.hasFragment()):
                folder = Path(destination.toLocalFile())
            else:
                raise ValueError()
            target = folder_id(folder)
            if expected is not None and target != expected:
                raise ValueError()
            parts = [attachment(record) for record in records]
        except (OSError, ValueError, TypeError, KeyError):
            self.ui.toast.emit("附件或保存目录已改变，请重新选择")
            return
        self._folder, self._target, self._owner = folder, target, token
        self._retry = []
        self._can_open = False
        self._fraction = -1
        self._job = job = threading.Event()
        self._hint = "正在保存便签附件"
        self._detail = str(folder)
        self.changed.emit()
        total = -1 if any(part[2] < 0 for part in parts) else sum(part[2] for part in parts)

        def current():
            account = store.load_session()
            return not store.is_expired(account) and account["token"] == token

        def update(**data):
            try:
                self._event.emit(job, data)
            except RuntimeError:
                job.set()

        def run():
            completed, saved, failures, last = 0, 0, [], 0
            for index, (record, part) in enumerate(zip(records, parts)):
                if job.is_set() or not current():
                    break

                def progress(done, size, force=False):
                    nonlocal last
                    now = time.monotonic()
                    if not force and now - last < .10:
                        return
                    last = now
                    amount = size_text(completed + done)
                    if total >= 0:
                        amount += " / " + size_text(total)
                    fraction = ((completed + done) / total if total > 0
                                else (index + (done / size if size > 0 else 0)) / len(parts))
                    update(hint=f"便签附件  {index+1}/{len(parts)}    {amount}", detail=part[0], progress=fraction)

                progress(0, part[2], True)
                try:
                    result = download(session, record, folder, job, target=target, current=current, progress=progress)
                    if result is None:
                        break
                    saved += 1
                    completed += result[1]
                except (OSError, HTTPException, ValueError, TypeError, KeyError, OverflowError, AttributeError):
                    if job.is_set():
                        break
                    failures.append(record)
            update(done=True, saved=saved, count=len(records), failures=failures)

        threading.Thread(target=run, name="cloud-note-save", daemon=True).start()

    @Slot(object, object)
    def _update(self, job, data):
        if self._job is not job:
            return
        self.check_account(self.ui.account_store.load_session())
        if self._job is not job:
            return
        if data.get("done"):
            self._job = None
            saved, count = data["saved"], data["count"]
            self._can_open = saved > 0
            self._retry = data["failures"]
            self._fraction = -1
            prefix = "已停止，" if job.is_set() and saved < count else ""
            self._hint = f"{prefix}已保存 {saved}/{count} 个便签附件"
            self._detail = str(self._folder)
            if self._retry:
                self._hint += f"，{len(self._retry)} 个失败"
                self._detail = "失败文件  " + "、".join(attachment(item)[0] for item in self._retry[:3])
        elif not job.is_set():
            self._hint, self._detail, self._fraction = data["hint"], data["detail"], data["progress"]
        self.changed.emit()

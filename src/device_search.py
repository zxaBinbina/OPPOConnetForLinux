"""Local filename search and OShare AI messages, scoped to a single query."""
from collections import deque
from pathlib import Path, PurePosixPath
import heapq
import json
import os
import stat
import threading
import time
import uuid

from PySide6.QtCore import QObject, Property, QStandardPaths, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices

from native_backend import validate_line
from phone_files import storage_path
from search_files import change, choose_application, current_path, stamp
from search_filters import cutoff, matches, normalized, phone_indices, sort_key


def search_folders(downloads):
    roots = []
    for location in ("DesktopLocation", "DocumentsLocation", "DownloadLocation", "PicturesLocation",
                     "MusicLocation", "MoviesLocation"):
        folder = QStandardPaths.writableLocation(getattr(QStandardPaths.StandardLocation, location))
        if folder and Path(folder) != Path.home():
            roots.append(Path(folder))
    return list(dict.fromkeys([*roots, downloads]))


def _walk(roots, terms, stop, kind, since, counts):
    """Walk common folders first. Never follow symlinks or hidden subtrees."""
    queue = deque(roots)
    visited = set()
    while queue and not stop.is_set():
        folder = queue.popleft()
        try:
            info = folder.lstat()
            identity = info.st_dev, info.st_ino
            if not stat.S_ISDIR(info.st_mode) or identity in visited:
                continue
            visited.add(identity)
            fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                opened = os.fstat(fd)
                if identity != (opened.st_dev, opened.st_ino):
                    continue
                with os.scandir(fd) as entries:
                    yield from _scan(folder, entries, queue, terms, stop, kind, since, counts)
            finally:
                os.close(fd)
        except FileNotFoundError:
            continue
        except OSError:
            counts["skipped"] += 1


def _scan(folder, entries, queue, terms, stop, kind, since, counts):
    for entry in entries:
        if stop.is_set():
            return
        if entry.name.startswith("."):
            continue
        try:
            entry.name.encode("utf-8")
            is_dir = entry.is_dir(follow_symlinks=False)
            if is_dir:
                queue.append(folder / entry.name)
            elif not entry.is_file(follow_symlinks=False):
                continue
            word = normalized(entry.name)
            if not all(term in word for term in terms):
                continue
            metadata = entry.stat(follow_symlinks=False)
            if not (stat.S_ISDIR(metadata.st_mode) if is_dir else stat.S_ISREG(metadata.st_mode)):
                continue
            row = dict(name=entry.name, path=str(folder / entry.name), is_dir=is_dir,
                       mtime=metadata.st_mtime, size=metadata.st_size,
                       kind="本地文件夹" if is_dir else "本地文件",
                       detail=str(folder), key=stamp(metadata))
            if matches(row, kind, since):
                counts["matched"] += 1
                yield row
        except (OSError, UnicodeError):
            counts["skipped"] += 1


def local_search(roots, query, stop, limit=500, *, kind=0, period=0, order=0):
    """Filter first and bound memory even when a broad search matches many files."""
    terms = normalized(query).split()
    if not terms:
        return [], ""
    counts = dict(matched=0, skipped=0)
    rows = _walk(roots, terms, stop, kind, cutoff(period), counts)
    found = heapq.nsmallest(limit, rows, key=lambda row: sort_key(row, order))
    if stop.is_set():
        return [], ""
    hint = f"找到 {counts['matched']} 项"
    if counts["matched"] > limit:
        hint += f"，显示前 {limit} 项，请缩小范围"
    if counts["skipped"]:
        hint += f"，已跳过 {counts['skipped']} 个无法读取的项目"
    return found, hint


def ai_request(device, text, query_id):
    query = validate_line(text.strip())
    if not 4 <= len(query) <= 200:
        raise ValueError("AI 搜索需要输入 4 至 200 个字")
    if not device:
        raise ValueError("请先连接手机")
    return dict(api="ask.query", deviceId=device, sessionId=uuid.uuid4().hex, header={},
                body=dict(query=query, queryId=query_id, action=0, probeRound=0,
                          queryScope=0b100101, preferScope=0, deviceId=device))


def references(items):
    if not isinstance(items, list):
        return []
    rows = []
    for ref in items[:200]:
        if not isinstance(ref, dict):
            continue
        kind = ref.get("dataType")
        data = ref.get("originMetadata")
        try:
            if isinstance(data, str) and len(data) <= 65536:
                data = json.loads(data)
            if not isinstance(data, dict):
                continue
            if kind in ("PICTURE", "DOCUMENT"):
                path = storage_path(data.get("absolutePath"))
                rows.append(dict(path=path, name=PurePosixPath(path).name, detail=path,
                                 kind="手机图片" if kind == "PICTURE" else "手机文档", is_dir=False))
            elif kind in ("NOTE", "TODO"):
                title = data.get("title") or data.get("content") or "便签"
                rows.append(dict(name=str(title)[:200], path="", detail=str(data.get("text") or "")[:8192],
                                 kind="便签" if kind == "NOTE" else "待办", is_dir=False))
        except (ValueError, RecursionError):
            continue
    return rows


class PhoneAnswer:
    def __init__(self, device, term):
        self.id = str(time.time_ns())
        self.request = ai_request(device, term, self.id)
        self.device = device.casefold()
        self.chunks = {}
        self.next_pos = 0
        self.total = 0
        self.last = None
        self.answer = ""
        self.rows = []
        self.status = "等待手机 AI 搜索…"
        self.complete = self.failed = False

    def update(self, message):
        if self.failed or str(message.get("deviceId", "")).casefold() != self.device:
            return False
        result = message.get("result")
        if message.get("api") == "ask.query" and message.get("sessionId") == self.request["sessionId"]:
            if (message.get("statusCode") != 0 or not isinstance(result, dict)
                    or result.get("aiStatusCode") != 0):
                self.fail("手机 AI 搜索不可用，请检查设备支持情况和手机设置")
            return True
        if ((message.get("api") or message.get("event")) != "push.ai.search"
                or not isinstance(result, dict) or str(result.get("queryId")) != self.id):
            return False
        flag = result.get("flag")
        if flag == 2:
            self.rows = references(result.get("result"))
        elif flag == 3 and not self.complete:
            self._append(result)
        elif flag == 1 and not self.complete:
            code = result.get("stateCode")
            if type(code) is not int:
                return False
            errors = {956: "请先在手机登录账号", -9: "请在手机开启 AI 搜索", -7: "请在手机开启 AI 搜索",
                      -10: "手机未找到相关内容", 950: "请检查手机的无线网络",
                      3000502: "手机 AI 搜索超时", 100102: "手机网络不可用"}
            states = {1000010: "手机 AI 正在搜索…", 1000031: "手机 AI 正在搜索…",
                      1000032: "正在理解问题…", 1000033: "正在搜索手机内容…", 1000034: "正在生成回答…"}
            if code in errors or result.get("code", 0) != 0:
                self.fail(errors.get(code, "手机 AI 搜索服务暂不可用"))
            elif code in states:
                self.status = states[code]
            elif code == 1000060 and self.rows and not self.chunks and not self.answer:
                self.complete = True
                self.status = "找到了相关资料"
        else:
            return False
        return True

    def fail(self, status):
        self.failed = True
        self.status = status

    def _append(self, result):
        pos, content = result.get("pos"), result.get("result")
        if type(pos) is not int or not isinstance(content, str) or pos < self.next_pos or pos in self.chunks:
            return
        if pos > 8192 or self.total + len(content) > 256 * 1024:
            self.fail("回答过长，请缩小搜索范围")
            return
        if result.get("isCompleted") is True:
            self.last = pos
        self.chunks[pos] = content
        self.total += len(content)
        self.status = "正在接收回答…"
        while self.next_pos in self.chunks:
            self.answer += self.chunks.pop(self.next_pos)
            self.next_pos += 1
            if self.last == self.next_pos - 1:
                self.complete = True
                self.status = "回答来自手机 AI" if self.answer else "搜索完成"
                break


class SearchController(QObject):
    changed = Signal()
    _finished = Signal(object, object, str)
    _chooserFailed = Signal(str)

    def __init__(self, owner):
        super().__init__(owner)
        self.ui = owner
        self._root = None
        self._job = None
        self._phone = None
        self._results = []
        self._hint = ""
        self._revision = 0
        self._timeout = QTimer(self)
        self._timeout.setSingleShot(True)
        self._timeout.timeout.connect(self._expired)
        self._finished.connect(self._done)
        self._chooserFailed.connect(self.ui.toast.emit)

    folder = Property(str, lambda self: str(self._root or "常用文件夹"), notify=changed)
    hint = Property(str, lambda self: self._phone.status if self._phone else self._hint, notify=changed)
    busy = Property(bool, lambda self: self._job is not None or self._timeout.isActive(), notify=changed)
    answer = Property(str, lambda self: self._phone.answer if self._phone else "", notify=changed)
    revision = Property(int, lambda self: self._revision, notify=changed)
    results = Property("QVariantList", lambda self: [{k: v for k, v in row.items() if k != "key"}
                                                   for row in self._results], notify=changed)

    @Slot()
    def clear(self):
        if self._job is not None:
            self._job.set()
        self._timeout.stop()
        self._phone = self._job = None
        self._hint = ""
        self._results = []
        self._revision += 1
        self.changed.emit()

    def disconnect_device(self):
        if self._phone:
            self.clear()

    @Slot(QUrl)
    def choose(self, url):
        if url.isEmpty():
            self._root = None
        elif url.isLocalFile() and url.toLocalFile():
            root = Path(url.toLocalFile())
            if not root.is_absolute() or root.is_symlink() or not root.is_dir():
                self.ui.toast.emit("请选择可读取的本地目录")
                return
            self._root = root
        else:
            self.ui.toast.emit("请选择本地目录")
            return
        self.clear()

    @Slot(int, str, int, int, int, int, result="QVariantList")
    def phoneIndices(self, revision, keyword, kind, period, source, order):
        if revision != self.ui.fileRevision:
            return []
        return phone_indices(self.ui.files, keyword, kind, period, source, order)

    @Slot(str)
    @Slot(str, int, int, int)
    def local(self, term, kind=0, period=0, order=0):
        self.clear()
        if not term.strip():
            return
        self._job = stop = threading.Event()
        roots = [self._root] if self._root else search_folders(self.ui.paths.downloads)
        self._hint = "正在搜索本机文件名…"
        self.changed.emit()

        def run():
            rows, hint = local_search(roots, term, stop, kind=kind, period=period, order=order)
            if not stop.is_set():
                try:
                    self._finished.emit(stop, rows, hint)
                except RuntimeError:  # The window can close while scandir is blocked.
                    pass

        threading.Thread(target=run, daemon=True, name="local-file-search").start()

    @Slot(object, object, str)
    def _done(self, job, rows, hint):
        if job is not self._job:
            return
        self._job = None
        for row in rows:
            row["sizeLabel"] = "" if row["is_dir"] else self.ui.format_size(row["size"])
            row["modified"] = time.strftime("%Y/%m/%d %H:%M", time.localtime(row["mtime"]))
        self._results = rows
        self._hint = hint
        self._revision += 1
        self.changed.emit()

    @Slot(str)
    def ask(self, term):
        self.clear()
        try:
            device = self.ui.active_file_device(management=True)
            query = PhoneAnswer(device, term)
            if not self.ui.write_file_request(query.request):
                raise ValueError("手机搜索通道尚未就绪")
            self._phone = query
            self._timeout.start(30000)
        except ValueError as error:
            self._hint = str(error)
        self.changed.emit()

    def handle(self, message):
        query = self._phone
        if query is None or not query.update(message):
            return False
        if query.complete or query.failed:
            self._timeout.stop()
        else:
            self._timeout.start(30000)
        if self._results is not query.rows:
            self._results = query.rows
            self._revision += 1
        self.changed.emit()
        return True

    def _expired(self):
        if self._phone:
            self._phone.fail("手机 AI 搜索未能在 30 秒内回复，请稍后重试")
            self.changed.emit()

    @Slot(int, int, str, str, QUrl, result=str)
    def changeLocal(self, revision, index, action, name, directory):
        if self._phone or revision != self._revision or not 0 <= index < len(self._results):
            return "搜索结果已更新，请重新选择"
        try:
            change(self._results[index], action, name, directory)
        except (ValueError, OSError) as exc:
            return str(exc)
        self.clear()
        self.ui.toast.emit({"trash": "已移到回收站", "rename": "已重命名", "move": "已移动"}[action])
        return ""

    def _choose_application(self, row):
        try:
            choose_application(row)
            return
        except ImportError:
            error = "打开方式需要安装 PyGObject"
        except (ValueError, OSError) as exc:
            error = str(exc)
        try:
            self._chooserFailed.emit(error)
        except RuntimeError:
            pass

    @Slot(int, int, str)
    def act(self, revision, index, action):
        if revision != self._revision or not 0 <= index < len(self._results):
            self.ui.toast.emit("搜索结果已更新，请重新选择")
            return
        row = self._results[index]
        try:
            if self._phone:
                if self.ui.active_file_device(management=True).casefold() != self._phone.device:
                    raise ValueError("设备已切换，请重新搜索")
                if not row["path"]:
                    if action == "copy":
                        self.ui.copy(row["name"] + "\n" + row["detail"])
                    return
                if action == "download":
                    self.ui.active_file_device()
                    self.ui._download_items([row])
                elif action == "verified" and self.ui.verifiedDownloadReady and not self.ui.fileReady:
                    if self.ui.transfer_queue.add("下载", [row["path"]], device=self._phone.device, verify_adb=True):
                        self.ui.toast.emit("正在验证手机传输证书")
                elif action == "locate":
                    self.ui.goPath(str(PurePosixPath(row["path"]).parent))
                    self.ui.navigate.emit("files")
                return
            path = current_path(row)
            if action == "send":
                self.ui.uploadTo([QUrl.fromLocalFile(str(path))], "")
            elif action == "copy":
                if not self.ui.desktopFiles.copy_local(path):
                    raise ValueError("未能复制到剪贴板")
            elif action == "choose" or (action == "open" and not row["is_dir"] and not self.ui.canOpenFile(path.name)):
                threading.Thread(target=self._choose_application, args=(row,), name="desktop-open-with",
                                 daemon=True).start()
            elif action in ("locate", "open"):
                target = path.parent if action == "locate" else path
                if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(target))):
                    raise ValueError("无法打开此项目")
        except (OSError, ValueError) as error:
            self.ui.toast.emit(str(error))

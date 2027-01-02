"""OShare file management requests for the native desktop.

Every mutation is sent once and matched by session and device. A lost response
must never turn a destructive operation into an automatic retry.
"""
from pathlib import PurePosixPath
import re
import uuid

from native_backend import PHONE_ROOT, normalize_file_response, validate_line

OPERATIONS = {
    "rename": (1, "重命名"), "new": (2, "新建文件夹"),
    "copy": (3, "复制"), "move": (4, "移动"), "delete": (5, "移至最近删除"),
    "purge": (5, "彻底删除"), "restore": (6, "恢复"),
}
SEARCH_SOURCES = {"fuse.file.search": "file", "fuse.album.search": "gallery"}


def management_request(device, api, body):
    if not device:
        raise ValueError("当前设备已断开，请重新连接")
    return {"api": api, "deviceId": device, "body": dict(body, deviceId=device),
            "header": {"clientVersion": "1.0.0", "apilevel": "1"},
            "sessionId": "linux-" + uuid.uuid4().hex}


def storage_path(raw, *, root_allowed=False):
    """Reject ambiguous paths, volume roots as sources, and app-private trees."""
    if not isinstance(raw, str) or not raw.startswith("/") or "\\" in raw or any(
            part in (".", "..") for part in raw.split("/")):
        raise ValueError("请输入手机存储中的完整路径")
    path = PurePosixPath(validate_line(raw))
    if path.is_relative_to(PHONE_ROOT):
        parts = path.relative_to(PHONE_ROOT).parts
    elif len(path.parts) >= 3 and path.parts[:2] == ("/", "storage") and re.fullmatch(
            r"[0-9a-fA-F]{4}-[0-9a-fA-F]{4}", path.parts[2]):
        parts = path.parts[3:]
    else:
        raise ValueError("只能操作手机共享存储中的文件")
    if not parts and not root_allowed:
        raise ValueError("不能修改存储根目录")
    if tuple(p.lower() for p in parts[:2]) in (("android", "data"), ("android", "obb")):
        raise ValueError("无法管理手机应用的专用目录")
    return str(path)


def file_operation_request(device, action, items, directory=PHONE_ROOT, value="", *, conflict=None):
    if action not in OPERATIONS:
        raise ValueError("未知文件操作")
    if (len(items) > 200 or (action == "new" and items) or (action != "new" and not items)
            or (action == "rename" and len(items) != 1)):
        raise ValueError("请重新选择要操作的项目，每次最多 200 项")
    sources = []
    paths = set()
    body = {"operateType": OPERATIONS[action][0], "sourceFileInfo": sources}
    for item in items:
        if item.get("bucket"):
            raise ValueError("请进入相册选择文件")
        path = storage_path(item.get("path"))
        if path in paths and action not in ("purge", "restore"):
            raise ValueError("选择中存在重复路径")
        paths.add(path)
        source = {"data": path}
        if action in ("copy", "move"):
            source["displayName"] = PurePosixPath(path).name
        if action in ("purge", "restore"):
            rid = item.get("recycleId")
            if type(rid) not in (str, int) or not str(rid).strip():
                raise ValueError("手机未返回有效的回收记录，请刷新后重试")
            if action == "restore":
                source.clear()
            source["recycleId"] = rid
        sources.append(source)
    if action in ("new", "rename"):
        if (not value.strip() or value in (".", "..") or re.search(r'[\x00-\x1f/\\:*?"<>|]', value)
                or len(value.encode("utf-8")) > 255):
            raise ValueError("名称无效，请去掉路径分隔符、特殊字符或缩短名称")
        if action == "new":
            sources.append({"data": storage_path(directory, root_allowed=True)})
        elif value == PurePosixPath(sources[0]["data"]).name:
            raise ValueError("请输入不同的名称")
        body["targetFileInfo"] = {"displayName": value}
    elif action in ("copy", "move"):
        target = PurePosixPath(storage_path(value, root_allowed=True))
        for path in paths:
            if target.is_relative_to(path):
                raise ValueError("不能复制或移动到自身或子目录")
            if action == "move" and target == PurePosixPath(path).parent:
                raise ValueError("文件已在该目录中")
        if conflict is None:
            conflict = 3 if action == "copy" else 1
        if type(conflict) is not int or conflict not in (1, 3):
            raise ValueError("请选择保留两者或跳过同名项目")
        body.update(targetFileInfo={"data": str(target)}, conflictPolicy=conflict)
    elif action in ("delete", "purge"):
        body["option"] = 2 if action == "delete" else 3
    return management_request(device, "file.operate", body)


def require_success(message):
    result = message.get("result")
    if not isinstance(result, dict):
        raise ValueError("手机未返回有效结果，请刷新确认")
    status, code = message.get("statusCode", message.get("status", 0)), result.get("code")
    data = result.get("data")
    if str(status) not in ("0", "200") or (code is not None and str(code) not in ("0", "200")):
        description = (result.get("message") or result.get("msg") or message.get("message")
                       or message.get("msg") or "请确认手机权限和目标路径")
        raise ValueError(f"手机返回 {code if str(status) in ('0', '200') else status}，{str(description)[:128]}")
    if (result.get("success") is False or data is False or
            any(d.get("failedList") or d.get("failList") or str(d.get("failCount", 0)) != "0"
                or d.get("success") is False for d in (result, data) if isinstance(d, dict))):
        raise ValueError("部分或全部操作失败，请刷新后检查文件")
    return result


def operation_succeeded(message):
    result = require_success(message)
    if (str(result.get("code")) not in ("0", "200") and result.get("success") is not True
            and result.get("data") is not True):
        raise ValueError("未收到明确的操作回执，请刷新确认")


def search_requests(device, term):
    term = validate_line(term.strip())
    if len(term) > 200:
        raise ValueError("搜索内容过长")
    return [management_request(device, api, {"pageNo": 0, "pageSize": 0, "needThumbnail": False,
                                   "albumType": "all/dimensions", "searchWord": term})
            for api in SEARCH_SOURCES]


def search_results(message, api):
    result = require_success(message)
    # On OShare 17.20 a successful search with no matches returns {}.
    if not result:
        return []
    entries = result.get(SEARCH_SOURCES[api])
    if not isinstance(entries, list):
        raise ValueError("手机未提供此搜索接口")
    # Search has no implicit parent. Do not invent paths for incomplete hits.
    rows = []
    for entry in entries:
        if not isinstance(entry, dict) or not str(entry.get("path") or entry.get("filePath") or "").startswith("/"):
            continue
        row = entry.copy()
        if not row.get("fileType") or str(row["fileType"]).casefold() == "unknown":
            row["fileType"] = row.get("localType") or row.get("localtype")
        if not row.get("fileId") and row.get("mediaId"):
            # File search uses a content URI, gallery search sends just its ID.
            row["fileId"] = str(row["mediaId"]).rsplit("/", 1)[-1]
        rows.append(row)
    found = normalize_file_response({"result": rows}, PHONE_ROOT)
    for item in found:
        item["searchSource"] = 1 if api == "fuse.file.search" else 2
    return found


class FileWorkspace:
    """Own the clipboard, outstanding edits and transient search for one peer."""

    def __init__(self, owner):
        self.ui = owner
        self.buffer = None
        self.pending = None
        self.search = {}
        self.original = None
        self.errors = []
        self.hits = {}

    def reset(self):
        self.pending = self.original = self.buffer = None
        self.search.clear()
        self.hits.clear()
        self.ui.update(self.ui.fileActionsChanged, fileBusy=False, clipboardLabel="", searchWord="")

    def _selection(self, indices):
        ui = self.ui
        if any(type(i) is not int or not 0 <= i < len(ui.files) for i in indices):
            raise ValueError("文件列表已更新，请重新选择")
        return [ui.files[i].copy() for i in indices]

    def perform(self, action, indices, value, revision, now, *, conflict=None, album_folders=None):
        ui = self.ui
        if revision != ui.fileRevision or not ui.managementReady or not ui._active_device or ui.loading:
            raise ValueError("文件列表或连接已改变，请重新选择")
        if self.pending:
            raise ValueError("请等待上一项文件操作完成")
        trash = ui.fileCategory == 1001 and not ui.searchWord
        if trash != (action in ("restore", "purge")):
            raise ValueError("此操作不适用于当前分类")
        if action in ("new", "paste") and (ui.fileCategory or ui.searchWord):
            raise ValueError("请先打开目标目录")
        items = self._selection(indices)
        if album_folders is not None:
            # Only the whole-folder review can supply these verified sources.
            if (action not in ("copy", "move", "rename", "delete") or ui.fileCategory != 1
                    or not items or not all(i.get("bucket") for i in items) or ui.albumName or ui.searchWord
                    or [i.get("albumRoot") for i in items] != [f["path"] for f in album_folders]):
                raise ValueError("相册目录已改变，请重新选择")
            items = album_folders
        if action in ("duplicate", "cut"):
            if not items or any(i.get("bucket") for i in items):
                raise ValueError("请先选择要操作的文件")
            for item in items:
                storage_path(item.get("path"))
            mode = "copy" if action == "duplicate" else "move"
            self.buffer = (mode, items, ui._active_device)
            ui.update(ui.fileActionsChanged, clipboardLabel=f"{OPERATIONS[mode][1]} {len(items)} 项")
            ui.toast.emit("请打开目标目录，按 Ctrl+V 粘贴")
            return
        if action == "paste":
            if not self.buffer or self.buffer[2] != ui._active_device:
                raise ValueError("请先在此设备选择要复制或剪切的项目")
            action, items, _ = self.buffer
            value = ui.remotePath
        # Don't let an outstanding editor recreate something the user just removed.
        if action in ("move", "rename", "delete"):
            editing = list(ui.pending_edits) + [e["remote_path"] for e in ui.watched_edits.values()]
            editing.extend(ui.transfer_queue.pending_writes(ui._active_device))
            if any(PurePosixPath(name).is_relative_to(i["path"]) for name in editing for i in items):
                raise ValueError("请先停止编辑监听，并等待相关回写结束或取消传输")
        req = file_operation_request(ui.active_file_device(management=True), action, items, ui.remotePath, value,
                                     conflict=conflict)
        if not ui.write_file_request(req):
            raise ValueError("手机文件通道不可用，请重新连接")
        self.pending = (req["sessionId"], action, now + 60)
        ui.update(ui.fileActionsChanged, fileBusy=True)

    def handle(self, session, message):
        ui = self.ui
        if self.pending and session == self.pending[0]:
            if message.get("api", "file.operate") != "file.operate":
                return True
            _, action, _ = self.pending
            self.pending = None
            ui.update(ui.fileActionsChanged, fileBusy=False)
            try:
                operation_succeeded(message)
            except ValueError as error:
                ui.toast.emit(str(error))
            else:
                ui.toast.emit(OPERATIONS[action][1] + "成功")
                ui.fileMetadata.refresh()
                if action in ("move", "delete", "rename"):
                    self.buffer = None
                    ui.update(ui.fileActionsChanged, clipboardLabel="")
                if ui.searchWord:
                    self.start_search(ui.searchWord)
                else:
                    ui.request_files(ui.pageNumber)
                ui.refreshRecent()
            return True
        if session not in self.search:
            return False
        api = self.search[session]
        if message.get("api", api) != api:
            return True
        self.search.pop(session)
        try:
            for item in search_results(message, api):
                hit = self.hits.setdefault(item["path"], item)
                hit["searchSource"] |= item["searchSource"]
                if not hit["mtime"] and item["mtime"]:
                    hit["mtime"], hit["modified"] = item["mtime"], item["modified"]
                    if item.get("minuteOnly"):
                        hit["minuteOnly"] = True
                if hit["file_id"] == "thum":
                    hit["file_id"] = item["file_id"]
        except ValueError as error:
            self.errors.append(str(error))
        if not self.search:
            self.finish_search()
        return True

    def check_timeout(self, now):
        if self.pending and now >= self.pending[2]:
            self.pending = None
            self.ui.update(self.ui.fileActionsChanged, fileBusy=False)
            self.ui.toast.emit("文件操作未收到回执，请刷新确认后再操作")
        if self.search and now >= self.ui.request_deadline:
            self.errors.extend(["手机搜索超时"] * len(self.search))
            self.finish_search()

    def start_search(self, term):
        ui = self.ui
        if not term.strip():
            self.leave_search()
            return
        try:
            requests = search_requests(ui.active_file_device(management=True), term)
        except ValueError as error:
            ui.toast.emit(str(error))
            return
        self.search.clear()
        self.hits.clear()
        self.errors.clear()
        for req in requests:
            if ui.write_file_request(req):
                self.search[req["sessionId"]] = req["api"]
            else:
                self.errors.append("手机文件通道不可用")
        if not self.search:
            ui.toast.emit(self.errors[0])
            ui.update(ui.filesChanged, loading=False)
            return
        if self.original is None:
            self.original = (ui.pageNumber, {k: ui.data[k] for k in ("files", "pageNumber", "filePages", "hasNextPage", "fileHint")})
        ui.requests.clear()
        ui.initial_listing_requested = True
        ui.update(ui.fileActionsChanged, searchWord=term.strip())
        ui.update(ui.filesChanged, files=[], loading=True, pageNumber=1, filePages=0, hasNextPage=False, fileHint="搜索手机文件和相册…")
        ui.extend_file_timeout(60)

    def finish_search(self):
        self.search.clear()
        ui = self.ui
        items = list(self.hits.values())
        self.hits.clear()
        if len(self.errors) == len(SEARCH_SOURCES):
            hint = "搜索失败，" + self.errors[0]
        else:
            hint = f"手机搜索结果 {len(items)} 项" + ("（部分来源不可用）" if self.errors else "")
        ui.describe_files(items)
        ui.update(ui.filesChanged, files=items, fileHint=hint, loading=False)

    def leave_search(self, refresh=True):
        ui = self.ui
        if self.original is None:
            return
        page, saved = self.original
        self.original = None
        self.search.clear()
        self.hits.clear()
        ui.update(ui.fileActionsChanged, searchWord="")
        ui.update(ui.filesChanged, **saved, loading=False)
        if refresh:
            ui.request_files(page)

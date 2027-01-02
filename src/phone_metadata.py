"""Phone-advertised file categories and on-demand, read-only detail lookups."""
import json
from pathlib import PurePosixPath
import time
import unicodedata

from PySide6.QtCore import QObject, Property, Signal, Slot

from native_backend import FILE_SOURCES, SOURCE_PACKAGE, file_response_rows, normalize_file_response
from phone_files import management_request, require_success, storage_path

TYPES = {1: "图片", 4: "视频", 2: "音频", 3: "文档", 32: "压缩包", 16: "安装包"}
SOURCES = {64: "下载", 1004: "OPPO 互传", 1005: "跨屏互联", 2050: "随身工作台", 256: "蓝牙"}
KNOWN = {name: key for key, name in FILE_SOURCES.items()}
FALLBACK = {512: "微信", 513: "QQ", 514: "WhatsApp", 515: "Messenger", 516: "BBM",
            517: "LINE", 518: "Zalo", 519: "Telegram", 520: "Plus Messenger", 521: "imo"}


def category_data(message):
    require_success(message)
    rows = file_response_rows(message)
    if len(rows) > 1024:
        raise ValueError("分类过多")
    counts, apps = {}, {}
    for row in rows:
        if not isinstance(row, dict) or type(row.get("id")) is not int:
            continue
        key, count = row["id"], row.get("count")
        if type(count) is not int or not 0 <= count < 2**53:
            count = -1
        if key != 512:
            if key in TYPES or key in SOURCES or key in (2048, 2049, 1001):
                counts[key] = count
            continue
        package, name = row.get("pkgName"), row.get("name")
        if not isinstance(package, str) or len(package) > 255 or not SOURCE_PACKAGE.fullmatch(package):
            continue
        if (not isinstance(name, str) or not name.strip() or len(name) > 80 or "<" in name or ">" in name
                or any(unicodedata.category(c) in ("Cc", "Cf", "Cs") for c in name)):
            name = FALLBACK.get(KNOWN.get(package), package)
        apps.setdefault(package, (name.strip(), count))
    if 2049 not in counts and 2048 not in counts:
        raise ValueError("未收到完整分类")
    return counts, apps


def categories(counts, sources):
    # Group explicitly so filtering out an unsupported type does not change
    # which entries collapse under the Sources heading.
    def item(key, name, group=0, icon=None, package="", count=None):
        return dict(key=key, label=name, group=group, icon=icon or str(key), package=package,
                    count=counts.get(key, -1) if count is None else count)

    result = [item(2048, "最近文件"), item(0, "全部文件", icon="sn")]
    types = [item(k, v, -1) for k, v in TYPES.items() if not counts or k in counts]
    if types:
        result += [item(-1, "类型", icon="type"), *types]
    app_rows = [item(key, name, -2, {512: "512", 513: "qq"}.get(key, "source"), package, count)
                for key, (package, name, count) in sources.items()]
    origins = app_rows + [item(k, v, -2) for k, v in SOURCES.items() if not counts or k in counts]
    if origins:
        result += [item(-2, "来源", icon="source"), *origins]
    if not counts or 1001 in counts:
        result.append(item(1001, "最近删除", icon="delete"))
    return result


def read_details(message, path, folder):
    raw = require_success(message).get("result")
    if isinstance(raw, str) and len(raw) <= 65536:
        raw = json.loads(raw)
    if not isinstance(raw, list) or len(raw) != 1 or not isinstance(raw[0], dict):
        raise ValueError("无效的详情")
    row = raw[0]
    if (row.get("filePath") != path or type(row.get("fileSize")) is not int
            or not isinstance(row.get("fileType"), str)):
        raise ValueError("文件不匹配")
    info, = normalize_file_response({"result": raw}, str(PurePosixPath(path).parent))
    # Android File reports size 0 and modification time 0 for missing files.
    if folder != info["is_dir"] or info["mtime"] <= 0:
        raise ValueError("文件已改变")
    result = dict(modified=info["modified"], size=info["size"], mtime=info["mtime"])
    count = row.get("folderItem")
    if folder and type(count) is int and 0 <= count < 2**31:
        result["children"] = count
    return result


def verify_files(message, expected):
    """Match the exact drag manifest against a fresh OShare file.info.search."""
    rows = require_success(message).get("result")
    if isinstance(rows, str) and len(rows) <= 128 * 1024:
        rows = json.loads(rows)
    if not expected or not isinstance(rows, list) or len(rows) != len(expected):
        raise ValueError()
    unseen = dict(expected)
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError()
        count, kind = row.get("folderItem", 0), row.get("fileType")
        if (type(count) is not int or count != 0 or not isinstance(kind, str) or not kind.strip()
                or kind.strip() != kind or any(row.get(k, False) is not False for k in ("isDir", "isFolder", "folder"))):
            raise ValueError()
        path = row.get("filePath")
        if not isinstance(path, str) or path not in unseen:
            raise ValueError()
        # OShare WebFileBean can split fileName from fileFormat, whereas
        # older documents expose the full basename or omit both fields.
        name = PurePosixPath(path).name
        stem, dot, suffix = name.rpartition(".")
        extension = row.get("fileFormat", suffix if dot else "")
        if (not isinstance(extension, str) or extension.casefold() != (suffix if dot else "").casefold()
                or row.get("fileName", name) not in (name, stem if dot else name)):
            raise ValueError()
        data = read_details({"result": {"result": [row]}}, path, False)
        if data["size"] != unseen.pop(path):
            raise ValueError()


class FileMetadata(QObject):
    menuChanged = Signal()
    detailChanged = Signal()

    def __init__(self, ui):
        super().__init__(ui)
        self.ui = ui
        self.active = False
        self._next = 10000
        self._detail = {}
        self.reset()

    menu = Property("QVariantList", lambda self: self._menu, notify=menuChanged)
    detail = Property("QVariantMap", lambda self: self._detail, notify=detailChanged)

    def reset(self):
        self._requests = {}
        self._wanted = True
        self._sources = {k: (FILE_SOURCES[k], FALLBACK[k], -1) for k in (512, 513)}
        self._menu = categories({}, self._sources)
        self.menuChanged.emit()
        self.closeDetails()

    def source(self, key):
        if key >= 10000:
            if key not in self._sources:
                raise ValueError("此文件来源已不可用，请重新选择分类")
            return self._sources[key][0]
        return ""

    @Slot(bool)
    def setActive(self, active):
        self.active = active
        if active:
            self.refresh()
        else:
            self.closeDetails()

    @Slot()
    def refresh(self):
        self._wanted = True

    def _send(self, api, body):
        ui = self.ui
        req = management_request(ui.active_file_device(management=True), api, body)
        if not ui.write_file_request(req):
            return False
        self._requests[api] = (req["sessionId"], ui._active_device, ui._selection, time.monotonic() + 12)
        return True

    def tick(self):
        ui = self.ui
        for api, (_, _, _, until) in list(self._requests.items()):
            if time.monotonic() >= until:
                self._requests.pop(api)
                if api == "file.info.search":
                    self._fallback()
        if (self.active and self._wanted and ui.managementReady and ui.multiDevice
                and "file.root" not in self._requests and not ui.loading and not ui.fileBusy):
            try:
                if self._send("file.root", {}):
                    self._wanted = False
            except ValueError:
                return

    def _install(self, message):
        counts, apps = category_data(message)
        previous = {v[0]: key for key, v in self._sources.items()}
        sources = {}
        for package, (name, count) in apps.items():
            key = KNOWN.get(package, previous.get(package))
            if key is None:
                key = self._next
                self._next += 1
            sources[key] = (package, name, count)
        rows = categories(counts, sources)
        self._sources = sources
        if self._menu != rows:
            self._menu = rows
            self.menuChanged.emit()

    @Slot(int, int, result=bool)
    def inspect(self, index, revision):
        ui = self.ui
        self.closeDetails()
        if revision != ui.fileRevision or not 0 <= index < len(ui.files):
            return False
        row = ui.files[index]
        trash = ui.fileCategory == 1001 and not ui.searchWord
        detail = dict(name=row["name"], path="" if trash or row.get("bucket") else row["path"],
                      kind=row.get("typeLabel", ""), size=row.get("sizeLabel", ""),
                      modified=row.get("modified", ""), folder=row["is_dir"],
                      revision=revision, index=index, status="列表信息", children=-1)
        if detail["path"] and ui.multiDevice and ui.managementReady:
            try:
                path = storage_path(detail["path"])
                if path == detail["path"] and self._send("file.info.search", {"list": [path]}):
                    detail["status"] = "正在核对设备信息"
            except ValueError:
                pass
        self._detail = detail
        self.detailChanged.emit()
        return True

    @Slot()
    def closeDetails(self):
        self._requests.pop("file.info.search", None)
        if self._detail:
            self._detail = {}
            self.detailChanged.emit()

    def _fallback(self):
        if self._detail:
            self._detail["status"] = "未能核对，显示列表信息"
            self.detailChanged.emit()

    def handle(self, session, message):
        api = message.get("api")
        req = self._requests.get(api) if isinstance(api, str) else None
        if not req or req[0] != session:
            return False
        ui = self.ui
        _, peer, selection, until = req
        if str(message.get("deviceId", "")).casefold() != peer:
            return True
        self._requests.pop(api)
        try:
            if selection != ui._selection or ui.active_file_device(management=True).casefold() != peer:
                self.closeDetails()
                return True
        except ValueError:
            self.closeDetails()
            return True
        try:
            if time.monotonic() >= until:
                raise ValueError("请求已超时")
            if api == "file.root":
                self._install(message)
            elif self._detail and ui.fileRevision == self._detail["revision"]:
                item = self._detail
                data = read_details(message, item["path"], item["folder"])
                size = "" if item["folder"] else ui.format_size(data["size"])
                item.update(modified=data["modified"], size=size, children=data.get("children", -1), status="已核对设备信息")
                self.detailChanged.emit()
            else:
                self.closeDetails()
        except (ValueError, TypeError, OverflowError, RecursionError, OSError):
            if api == "file.info.search":
                self._fallback()
        return True

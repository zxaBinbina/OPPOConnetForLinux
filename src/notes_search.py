"""Search the signed-in user's OWork notes and attachments on explicit request."""
from pathlib import Path
import base64
import html
from http.client import HTTPException
import json
import os
import re
import tempfile
import threading
import uuid
from urllib.parse import quote
from urllib.request import build_opener, HTTPRedirectHandler, Request

from PySide6.QtCore import QObject, Property, Signal, Slot

from native_backend import PROJECT_ROOT
from search_filters import cutoff

HOST = "https://owork-api-cn.oppo.com/owork-server/web/note/v2/"
SEARCH = {"notes": "search", "attachments": "attachment/search"}
PAGE_SIZE = 30


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def note_key():
    # The protocol uses the public certificate from AppInfo shipped in the
    # user's local client. No JavaScript is executed.
    source = PROJECT_ROOT / "work/asar/background.js"
    if not source.is_file():
        raise ValueError("请先准备原版客户端的便签服务配置")
    match = re.search(rb'getNoteRsaPublicKey\(\)\s*\{\s*return this\.isProduction\(\)\s*\?\s*"([a-zA-Z0-9+/=]+)"',
                      source.read_bytes())
    if not match:
        raise ValueError("无法读取此版本的便签服务配置")
    return base64.b64decode(match[1], validate=True)


def headers(session):
    if session.get("countryCode", "CN").upper() != "CN":
        raise ValueError("云便签搜索目前支持中国大陆账号")
    return {"appVersion": "17.100.15", "User-Agent": "OplusApp/17.100.15 deviceType/linux",
            "REQUEST_TYPE": "connect", "OCLOUD_ACCESS_TOKEN": session["token"],
            "OCLOUD_TERMINAL_BRAND": session.get("brand") or "Heytap"}


def search_page(session, kind, term, tag, page, update_time=0):
    from remote_cloud import CloudCrypto, compact_json, serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    import secrets

    key = secrets.token_hex(16)
    iv = secrets.token_hex(8)
    params = dict(queryString=term, pageSize=PAGE_SIZE, pageNumber=page, updateTime=update_time,
                  recordIds=[], searchId=tag)
    wrapped = serialization.load_der_public_key(note_key()).encrypt(key.encode(), padding.PKCS1v15())
    body = dict(key=base64.b64encode(wrapped).decode(), iv=iv,
                encryptContent=CloudCrypto.encrypt(params, key, iv))
    request = Request(HOST + SEARCH[kind], compact_json(body).encode(),
                      headers={**headers(session), "Content-Type": "application/json"})
    with build_opener(NoRedirect).open(request, timeout=15) as response:
        reply = json.loads(response.read(3 * 1024 * 1024))
    if str(reply.get("code")) != "0":
        raise PermissionError("云便签请求失败，请检查登录状态")
    decoded = CloudCrypto.decrypt(reply["data"], key)
    if str(decoded.get("code")) != "0":
        raise ValueError("云便签服务暂时不可用")
    results = decoded["data"]
    if (isinstance(results, dict) and results.get("totalCount") == 0
            and results.get("records") is None and results.get("hasMore") is False):
        return [], False
    if not isinstance(results, dict) or not isinstance(results.get("records", []), list):
        raise ValueError("便签结果格式不受支持")
    return results.get("records", [])[:PAGE_SIZE], results.get("hasMore") is True


def text(value):
    return html.unescape(re.sub(r"<[^>]{1,256}>", "", str(value or "")[:4096])).strip()


def summary(record, kind):
    note = record.get("note")
    if not isinstance(note, dict) or not note.get("recordId"):
        return None
    name, detail = text(note.get("rawTitle")), text(note.get("rawText"))
    if kind == "attachments":
        extra = record.get("dataTypeExtra")
        if not isinstance(extra, dict):
            return None
        return dict(name=text(extra.get("fileName")) or "便签附件",
                    detail=name or detail or "无标题便签", downloadable=bool(
                        extra.get("fileName") and extra.get("url") and extra.get("attachmentTypeStr") != "TYPE_WEB_CARD"))
    return dict(name=name or detail.split("\n")[0] or "无标题便签",
                detail=detail if name else detail.partition("\n")[2], downloadable=False)


def download(session, record, directory, stop):
    extra = record["dataTypeExtra"]
    name = extra.get("fileName")
    source = extra.get("url")
    if (not isinstance(name, str) or not name or name.startswith(".") or "/" in name
            or "\\" in name or len(name.encode()) > 240 or re.search(r"[\x00-\x1f]", name)
            or not isinstance(source, str) or not source):
        raise ValueError("附件路径无效")
    pieces = source.removeprefix("/").split("/")
    if any(item in ("", ".", "..") or "\\" in item for item in pieces):
        raise ValueError("附件编号无效")
    path = "/".join(quote(item, safe="") for item in pieces)
    # Credentials stay in HTTPS headers, never in URLs or filenames.
    request = Request(HOST + "file-download/" + path + "?fileName=" + quote(name, safe=""),
                      headers=headers(session))
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with build_opener(NoRedirect).open(request, timeout=20) as stream:
        if (stream.status != 200 or stream.headers.get("code")
                or stream.headers.get_content_type() in ("application/json", "text/html")):
            raise ValueError("附件暂时无法下载")
        expected = int(stream.headers.get("Content-Length", -1))
        size = int(extra.get("fileSize") or -1)
        with tempfile.NamedTemporaryFile(dir=directory, prefix=".oppo-note-") as tmp:
            while not stop.is_set():
                data = stream.read(128 * 1024)
                if not data:
                    break
                tmp.write(data)
            if stop.is_set():
                return
            if any(n >= 0 and n != tmp.tell() for n in (expected, size)):
                raise ValueError("附件接收不完整")
            tmp.flush()
            for i in range(10000):
                target = name if not i else f"{Path(name).stem} ({i}){Path(name).suffix}"
                try:
                    os.link(tmp.name, directory / target)
                    return
                except FileExistsError:
                    pass
    raise ValueError("接收目录中同名文件过多")


class NotesSearch(QObject):
    changed = Signal()
    _result = Signal(object, object, str)

    def __init__(self, owner):
        super().__init__(owner)
        self.ui = owner
        self._job = None
        self._records = []
        self._rows = []
        self._hint = ""
        self._more = False
        self._version = 0
        self._account = None
        self._result.connect(self._finish)

    hint = Property(str, lambda self: self._hint, notify=changed)
    results = Property("QVariantList", lambda self: self._rows, notify=changed)
    busy = Property(bool, lambda self: self._job is not None, notify=changed)
    more = Property(bool, lambda self: self._more, notify=changed)
    revision = Property(int, lambda self: self._version, notify=changed)

    @Slot()
    def clear(self):
        if self._job is not None:
            self._job.set()
        self._job = self._account = None
        self._records, self._rows = [], []
        self._hint = ""
        self._more = False
        self._version += 1
        self.changed.emit()

    def check_account(self, session):
        if self._account and (self.ui.account_store.is_expired(session) or session["token"] != self._account):
            self.clear()
        return bool(self._account)

    @Slot(str, str)
    @Slot(str, str, int)
    def start(self, kind, term, period=0):
        self.clear()
        if kind not in SEARCH or not 1 <= len(term.strip()) <= 200:
            self._hint = "请输入便签搜索词"
            self.changed.emit()
            return
        session = self.ui.account_store.load_session()
        if self.ui.account_store.is_expired(session):
            self._hint = "请先登录 OPPO 账号"
            self.changed.emit()
            return
        self._account = session["token"]
        self._kind, self._term, self._tag = kind, term.strip(), str(uuid.uuid4())
        self._after = int(cutoff(period) * 1000)
        self._page = 0
        self._more = True
        self.nextPage()

    @Slot()
    def nextPage(self):
        if self._more:
            self._run()

    @Slot(int, int, str)
    def action(self, revision, index, operation):
        if (revision != self._version or not 0 <= index < len(self._records)
                or not self.check_account(self.ui.account_store.load_session())):
            return
        record = self._records[index]
        if operation == "open":
            self.ui._notes_bridge.select_result(record, self._account)
            self.ui.navigate.emit("notes")
        elif operation == "download" and self._rows[index]["downloadable"]:
            self._run(record)

    def _run(self, attachment=None):
        session = self.ui.account_store.load_session()
        if self._job or not self.check_account(session):
            return
        params = (session, self._kind, self._term, self._tag, self._page, self._after)
        folder = self.ui.paths.downloads
        self._job = job = threading.Event()
        self._hint = "正在下载附件…" if attachment else "正在搜索云便签…"
        self.changed.emit()

        def run():
            error, value = "", None
            try:
                if attachment:
                    download(session, attachment, folder, job)
                else:
                    value = search_page(*params)
            except (HTTPException, OSError, ValueError, KeyError, TypeError, AttributeError,
                    RecursionError, ImportError) as exc:
                error = str(exc) if type(exc) in (PermissionError, ValueError) and str(exc).startswith(
                    ("附件", "无法读取", "请先准备", "云便签", "便签结果", "接收目录")) else "访问云便签失败，请检查网络和登录状态"
            if not job.is_set():
                try:
                    self._result.emit(job, value, error)
                except RuntimeError:
                    pass

        threading.Thread(target=run, daemon=True, name="cloud-note-search").start()

    @Slot(object, object, str)
    def _finish(self, job, payload, error):
        if self._job is not job or not self.check_account(self.ui.account_store.load_session()):
            return
        self._job = None
        if error:
            self._hint = error
        elif payload is None:
            self._hint = "附件已保存到接收目录"
        else:
            records, more = payload
            for record in records:
                row = summary(record, self._kind) if isinstance(record, dict) else None
                if row:
                    self._records.append(record)
                    self._rows.append(row)
            self._page += 1
            self._version += 1
            self._more = more and bool(records)
            self._hint = f"已找到 {len(self._rows)} 项"
        self.changed.emit()

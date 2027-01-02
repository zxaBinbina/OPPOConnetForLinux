"""Search the signed-in user's OWork notes and attachments on explicit request."""
import base64
from http.client import HTTPException
import json
import re
import threading
import uuid
from urllib.request import build_opener, ProxyHandler, Request

from PySide6.QtCore import QObject, Property, QUrl, Signal, Slot

from native_backend import PROJECT_ROOT
from search_filters import cutoff
from note_cards import highlighted, identity, summary
from note_thumbnails import NoteThumbnails
from note_downloads import HOST, NoRedirect, NoteDownloads, headers

SEARCH = {"notes": "search", "attachments": "attachment/search"}
PAGE_SIZE = 30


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
    with build_opener(ProxyHandler({}), NoRedirect).open(request, timeout=15) as response:
        payload = response.read(3 * 1024 * 1024 + 1)
        if len(payload) > 3 * 1024 * 1024:
            raise ValueError("便签结果过大")
        reply = json.loads(payload)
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


class NotesSearch(QObject):
    changed = Signal()
    _result = Signal(object, object, str)

    def __init__(self, owner):
        super().__init__(owner)
        self.ui = owner
        self._job = None
        self._kind = ""
        self._records = []
        self._seen = set()
        self._downloads = NoteDownloads(owner)
        self._thumbs = NoteThumbnails(self)
        self._rows = []
        self._hint = ""
        self._more = False
        self._version = 0
        self._account = None
        self._result.connect(self._finish)

    thumbnails = Property(QObject, lambda self: self._thumbs, constant=True)
    downloads = Property(QObject, lambda self: self._downloads, constant=True)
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
        self._seen.clear()
        self._thumbs.clear()
        self._hint = ""
        self._more = False
        self._version += 1
        self.changed.emit()

    def shutdown(self):
        self.clear()
        self._downloads.reset()

    def check_account(self, session):
        self._downloads.check_account(session)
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
            self._downloads.start([record], self._account)

    @Slot(int, "QVariantList", QUrl)
    def save(self, revision, indices, destination):
        if (revision != self._version or self._kind != "attachments" or not indices
                or self.busy or not self.check_account(self.ui.account_store.load_session())):
            return
        # QVariantList carries JS array indices as doubles in Qt Quick.
        indices = [int(i) if type(i) is float and i.is_integer() else i for i in indices]
        if any(type(i) is not int or not 0 <= i < len(self._records)
               or not self._rows[i]["downloadable"] for i in indices):
            return
        self._downloads.start([self._records[i] for i in sorted(set(indices))], self._account, destination)

    @Slot()
    def cancelPage(self):
        if self._job is not None:
            self._job.set()
            self._job = None
            self._hint = f"已停止搜索，保留 {len(self._rows)} 项"
            self.changed.emit()

    def _run(self):
        session = self.ui.account_store.load_session()
        if self._job or not self.check_account(session):
            return
        params = (session, self._kind, self._term, self._tag, self._page, self._after)
        self._job = job = threading.Event()
        self._hint = "正在搜索云便签…"
        self.changed.emit()

        def run():
            error, value = "", None
            try:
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
        else:
            records, more = payload
            before = len(self._rows)
            for record in records:
                key = identity(record, self._kind)
                if not key or key in self._seen:
                    continue
                row = summary(record, self._kind)
                if row:
                    row["markedName"] = highlighted(row["name"], self._term)
                    row["markedDetail"] = highlighted(row["detail"], self._term)
                    self._seen.add(key)
                    self._records.append(record)
                    self._rows.append(row)
            self._page += 1
            self._version += 1
            self._more = more and bool(records)
            self._hint = f"已找到 {len(self._rows)} 项"
            if before == len(self._rows) and self._more:
                self._hint += "，本页没有新结果"
        self.changed.emit()

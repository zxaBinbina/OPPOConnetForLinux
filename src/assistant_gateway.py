"""Explicit, ephemeral connection to a user-operated local GenericAgent gateway."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import threading
import time

from PySide6.QtCore import QObject, Property, QTimer, QUrl, Signal, Slot
from PySide6.QtNetwork import QNetworkProxy
try:
    from PySide6.QtWebSockets import QWebSocket
except ImportError:
    QWebSocket = None

from assistant_archive import new_id, scope
from assistant_files import PICTURES, attachment, content, export_file, identity, safe_name, validate
from assistant_models import TOKEN, ModelError
from assistant_tasks import Tasks, ERRORS, key, prompt


MAX_FRAME = 1024 * 1024


def own_listener(port):
    """Refuse wildcard, cross-user or ambiguous listeners before sharing a token."""
    local = f"0100007F:{port:04X}"
    try:
        with open("/proc/net/tcp", encoding="ascii") as rows:
            matches = [parts[7] for row in rows if len(parts := row.split()) > 7
                       and parts[1] == local and parts[3] == "0A"]
        return matches == [str(os.getuid())]
    except OSError:
        return False


class Gateway(QObject):
    changed = Signal()
    transcriptChanged = Signal()
    draftReset = Signal()
    closed = Signal()
    _prepared = Signal(str, object, str)

    def __init__(self, ui):
        super().__init__(ui)
        self.ui = ui
        self._socket = self._owner = None
        self._token = self._stage = self._notice = self._job = ""
        self._port = 0
        self._writable = self._shutdown = False
        self._tasks = Tasks()
        self._picture = None
        self._prepared.connect(self._picture_ready)
        self._ping = QTimer(self)
        self._ping.timeout.connect(self._heartbeat)
        self._update = QTimer(self)
        self._update.setSingleShot(True)
        self._update.timeout.connect(self._publish)
        self._last = self._query = 0

    available = Property(bool, lambda self: QWebSocket is not None, constant=True)
    ready = Property(bool, lambda self: self._stage == "ready", notify=changed)
    connected = Property(bool, lambda self: self._socket is not None, notify=changed)
    writable = Property(bool, lambda self: self._writable, notify=changed)
    notice = Property(str, lambda self: self._notice, notify=changed)
    current = Property(str, lambda self: self._tasks.current, notify=changed)
    phone = Property(bool, lambda self: self._tasks.selected.phone, notify=changed)
    title = Property(str, lambda self: self._tasks.selected.title, notify=changed)
    status = Property(str, lambda self: self._tasks.selected.status, notify=changed)
    busy = Property(bool, lambda self: self._tasks.selected.active, notify=changed)
    question = Property(str, lambda self: self._tasks.selected.question, notify=changed)
    choices = Property("QVariantList", lambda self: self._tasks.selected.choices, notify=changed)
    tokens = Property(int, lambda self: self._tasks.selected.tokens, notify=changed)
    messages = Property("QVariantList", lambda self: self._tasks.selected.messages, notify=transcriptChanged)
    phoneCount = Property(int, lambda self: len(self._tasks.connected), notify=changed)
    activeCount = Property(int, lambda self: len(self._tasks.active_ids), notify=changed)
    localBusy = Property(bool, lambda self: any(t.active and not t.phone for t in self._tasks.items.values()),
                         notify=changed)
    picture = Property(str, lambda self: self._picture.name if self._picture else "", notify=changed)
    preparing = Property(bool, lambda self: bool(self._job), notify=changed)

    @Property("QVariantList", notify=changed)
    def tasks(self):
        return [dict(key=t.id, title=t.title, phone=t.phone, active=t.active, state=t.status)
                for t in sorted(self._tasks.items.values(), key=lambda t: -t.touched)]

    @Property(str, notify=changed)
    def reason(self):
        if not self.ready:
            return "尚未连接"
        if self.phone or not self._writable:
            return "当前会话只读"
        if self._tasks.selected.muted:
            return "请新建任务"
        if self._job:
            return "正在准备图片"
        if self.busy and not self.question:
            return "等待任务完成或停止后再发送"
        return ""

    def _identity(self, session):
        return (scope(session), (session or {}).get("token"), self.ui.account_store.is_expired(session))

    def check_account(self, session):
        if self._owner is not None and self._identity(session) != self._owner:
            self._exit("账号状态改变，请重新连接")
            return False
        return not self._shutdown

    def _current(self):
        return self.check_account(self.ui.account_store.load_session()) and self.connected

    def _publish(self):
        self._update.stop()
        if self.ready and not self._current():
            return
        self.changed.emit()
        self.transcriptChanged.emit()

    def _reset_draft(self):
        self._picture = None
        self._job = ""
        self.draftReset.emit()

    def _error(self, text):
        self._notice = text
        self.changed.emit()
        return False

    @Slot(str, str, bool, result=bool)
    def open(self, port, token, writable):
        if self.connected or self._shutdown:
            return False
        if not self.available:
            return self._error("缺少 PySide6 QtWebSockets 组件")
        if not re.fullmatch(r"[1-9]\d{0,4}", port, re.ASCII) or not 1024 <= int(port) <= 65535:
            return self._error("请填写 1024 至 65535 的端口号")
        session = self.ui.account_store.load_session()
        if not TOKEN.fullmatch(token) or token == (session or {}).get("token"):
            return self._error("请使用该网关专用的 GA_WS_TOKEN")
        if not own_listener(int(port)):
            return self._error("请确认网关由当前用户运行且只监听 127.0.0.1 的指定端口")
        self._owner = self._identity(session)
        self._writable, self._token, self._port = writable, token, int(port)
        self._socket = ws = QWebSocket(parent=self)
        ws.setProxy(QNetworkProxy(QNetworkProxy.ProxyType.NoProxy))
        ws.setMaxAllowedIncomingMessageSize(MAX_FRAME)
        ws.setMaxAllowedIncomingFrameSize(MAX_FRAME)
        ws.setReadBufferSize(2 * MAX_FRAME)
        ws.connected.connect(self._auth)
        ws.textMessageReceived.connect(self._receive)
        ws.binaryMessageReceived.connect(self._invalid)
        ws.errorOccurred.connect(self._lost)
        ws.disconnected.connect(self._lost)
        self._stage, self._notice = "connecting", "正在连接本机网关"
        self._ping.start(8000)
        ws.open(QUrl(f"ws://127.0.0.1:{port}/"))
        self.changed.emit()
        return self.connected

    def _transmit(self, kind, **fields):
        ws = self._socket
        if not ws or (kind != "auth" and not self.ready):
            return False
        payload = json.dumps(dict(type=kind, client="electron", **fields), ensure_ascii=False,
                             separators=(",", ":"))
        if ws.bytesToWrite() > 10 * MAX_FRAME or ws.sendTextMessage(payload) <= 0:
            self._exit("发送失败，连接已关闭，不会自动重发")
            return False
        return ws is self._socket

    def _auth(self):
        ws = self.sender()
        if ws is not self._socket or self._stage != "connecting" or not self._current():
            return
        if (ws.peerAddress().toString() != "127.0.0.1" or ws.peerPort() != self._port
                or not own_listener(self._port)):
            self._exit("无法确认本机网关地址")
            return
        self._stage, self._notice = "auth", "正在验证令牌"
        secret, self._token = self._token, ""
        self._transmit("auth", token=secret)
        self.changed.emit()

    def _heartbeat(self):
        if not self._current():
            return
        if not self.ready or time.monotonic() - self._last > 35:
            self._exit("本机网关未响应，连接已断开")
        elif time.monotonic() - self._query > 12:
            self.refresh()
        else:
            self._transmit("ping")

    @Slot()
    def refresh(self):
        now = time.monotonic()
        if self.ready and self._current() and now - self._query >= 0.5:
            self._query = now
            self._transmit("query_active")

    def _lost(self, *_):
        if self.sender() is self._socket and self._socket:
            self._exit("网关连接已断开，已发送的任务可能仍在运行")

    def _invalid(self, *_):
        if self.sender() is self._socket and self._socket:
            self._exit("本机网关返回的消息无效")

    def _receive(self, raw):
        if self.sender() is not self._socket or not self._socket:
            return
        try:
            frame = json.loads(raw)
            if not isinstance(frame, dict) or not key(frame.get("type")):
                raise ValueError()
        except (ValueError, RecursionError):
            self._invalid()
            return
        kind = frame["type"]
        if kind == "error" and key(frame.get("code")) == "AUTH":
            self._exit(ERRORS["AUTH"])
            return
        if self._stage == "auth" and kind == "ready" and self._current():
            if frame.get("insecure") or frame.get("lanPermissiveAuth") or not self._tasks.receive(frame):
                self._exit("请检查网关安全设置和版本")
                return
            self._stage, self._notice = "ready", ""
            self._last, self._query = time.monotonic(), 0
            self._ping.start(8000)
            self._publish()
            return
        if not self.ready or kind == "ready":
            self._invalid()
            return
        self._last = time.monotonic()
        if kind == "pong":
            return
        previous = self.current
        if self._tasks.receive(frame):
            if previous != self.current:
                self._reset_draft()
            if kind in ("chunk", "tool_chunk"):
                if not self._update.isActive():
                    self._update.start(60)
            else:
                self._publish()
        elif kind == "error" and not frame.get("conversationId"):
            self._error(ERRORS.get(key(frame.get("code")), "网关未能处理请求"))

    @Slot()
    def close(self):
        self._exit("已断开。网关中的任务可能仍在运行" if self.localBusy else "")

    def _exit(self, message):
        ws, self._socket = self._socket, None
        self._ping.stop()
        self._update.stop()
        self._stage = self._token = ""
        self._owner = None
        self._writable = False
        self._tasks = Tasks()
        self._notice = message
        if ws:
            ws.abort()
            ws.deleteLater()
        self._reset_draft()
        self._publish()
        self.closed.emit()

    def shutdown(self):
        self._shutdown = True
        self.close()

    @Slot()
    def create(self):
        if not self.ready or not self.writable or not self._current():
            return
        try:
            if self._tasks.create():
                self._reset_draft()
                self._notice = ""
                self._publish()
        except ModelError as exc:
            self._error(str(exc))

    @Slot(str)
    def select(self, cid):
        if cid != self.current and cid in self._tasks.items and self._current():
            self._tasks.current = cid
            self._reset_draft()
            self._notice = ""
            self._publish()

    @Slot()
    def forget(self):
        if self.ready and not self.busy and not self.phone and self._current():
            self._tasks.forget(self.current)
            self._reset_draft()
            self._notice = ""
            self._publish()

    @Slot(str, str, result=bool)
    def send(self, expected, text):
        if expected != self.current or self.reason or not self._current():
            return False
        task = self._tasks.selected
        try:
            text = prompt(text)
        except ModelError as exc:
            return self._error(str(exc))
        fields = {}
        if self._picture and not task.question:
            fields["attachments"] = [content("", [self._picture])[1]["image_url"]["url"]]
        elif task.question and self._picture:
            return self._error("回答问题时不能携带图片")
        replying = bool(task.question)
        run = next(iter(task.pending)) if task.active else new_id()
        if not self._transmit("reply" if replying else "message", conversationId=task.id,
                              text=text, runId=run, **fields):
            return False
        if replying and task.active:
            task.stop("")
        task.start(run, text, [self.picture] if self.picture else [])
        self._notice = ""
        self._reset_draft()
        self._publish()
        return True

    @Slot(str)
    def cancel(self, expected):
        task = self._tasks.selected
        if (not self.ready or not self.writable or task.phone or task.id != expected
                or not task.id or not (task.active or task.question) or not self._current()):
            return
        # An empty conversationId would abort ALL gateway tasks, including the phone.
        if self._transmit("cancel", conversationId=task.id):
            task.stop("已请求停止")
            self._reset_draft()
            self._publish()

    @Slot(QUrl)
    def attach(self, url):
        if self.reason or self.question or not self._current():
            return
        path = Path(url.toLocalFile())
        if not url.isLocalFile() or url.host() not in ("", "localhost") or not safe_name(path.name, PICTURES):
            self._error("请选择本地 PNG、JPEG 或 WebP 图片")
            return
        try:
            expected = identity(path.lstat())
        except OSError:
            self._error("无法读取所选图片")
            return
        self._job = tag = new_id()
        self._picture = None
        self._notice = ""
        self.changed.emit()

        def prepare():
            item, error = None, ""
            try:
                file = attachment(path, expected)
                validate([file])
                item = file
            except (OSError, ValueError, ModelError):
                error = "无法准备这张图片，请检查格式及大小"
            try:
                self._prepared.emit(tag, item, error)
            except RuntimeError:
                pass
        threading.Thread(target=prepare, name="gateway-picture", daemon=True).start()

    def _picture_ready(self, tag, item, error):
        if tag == self._job and self._current():
            self._picture, self._job, self._notice = item, "", error
            self.changed.emit()

    @Slot()
    def detach(self):
        self._picture, self._job = None, ""
        self.changed.emit()

    @Slot(int, str)
    def messageAction(self, index, action):
        rows = self.messages
        if not self._current() or not 0 <= index < len(rows):
            return
        row = rows[index]
        if row["role"] != "assistant" or not row["text"]:
            return
        if action == "copy":
            self.ui.copy(row["text"])
        elif action == "save":
            try:
                path = export_file(self.ui.paths.downloads, "网关回复.md", row["text"].encode("utf-8"))
                self.ui.toast.emit("已保存到接收目录 · " + path.name)
            except (ModelError, OSError, UnicodeError):
                self.ui.toast.emit("无法保存回复")

"""Explicit user-controlled Xiaobu Next and personal model conversations in Qt."""
from __future__ import annotations
from dataclasses import dataclass, field
import json
from pathlib import Path
import threading

from PySide6.QtCore import QObject, Property, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices

from assistant_actions import TOOLS, Decision, decisions
from assistant_archive import Archive, Chat, Profile, clean, scope, new_id, MAX_PROMPT, MAX_TURNS, MAX_CHATS
from assistant_files import attachment, content, export_file, identity, validate, MAX_ITEMS
from assistant_models import (LOCAL, NEXT, TOKEN, ModelError, Transport, completion,
                              official_client, precheck)
from device_search import local_search


@dataclass(frozen=True)
class QueuedTurn:
    scope: tuple
    prompt: str = field(repr=False)
    files: tuple = field(repr=False)
    key: str = field(default_factory=new_id)

    def summary(self):
        return dict(key=self.key, text=clean(self.prompt, 140), files=[f.name for f in self.files])

    def size(self):
        return sum(len(f.image) + 4 * len(f.text) for f in self.files) + 4 * len(self.prompt)


class Assistant(QObject):
    changed = Signal()
    transcriptChanged = Signal()
    draftReset = Signal()
    review = Signal()
    closed = Signal()
    _prepared = Signal(str, object, str)

    def __init__(self, ui, session):
        super().__init__(ui)
        self.ui = ui
        self.transport = Transport(self)
        self.transport.chunk.connect(self._chunk)
        self.transport.completed.connect(self._done)
        self.transport.failed.connect(self._failed)
        self._prepared.connect(self._finish_work)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(50)
        self._timer.timeout.connect(self.transcriptChanged.emit)
        self._archive = None
        self._client = None
        self._session = session
        self._owner = self._scope(session)
        self._keys = {}
        self._lane = LOCAL
        self._official = self._tag = self._status = self._stage = ""
        self._tool_enabled = self._allowed = False
        self._chat, self._search = None, ""
        self._files, self._outputs = [], {}
        self._pending = []
        self._draft_job = self._draft_stop = None
        self._cancel = None
        self._decisions, self._messages = [], []
        self._rounds = 0
        self._closed = False

    lane = Property(str, lambda self: self._lane, notify=changed)
    allowed = Property(bool, lambda self: self._allowed, notify=changed)
    available = Property(bool, lambda self: bool(self._client), notify=changed)
    busy = Property(bool, lambda self: bool(self._tag or self._draft_job), notify=changed)
    preparing = Property(bool, lambda self: bool(self._draft_job), notify=changed)
    canQueue = Property(bool, lambda self: self._stage == "chat" and bool(self._chat), notify=changed)
    queue = Property("QVariantList", lambda self: [q.summary() for q in self._pending], notify=changed)
    stage = Property(str, lambda self: self._stage, notify=changed)
    status = Property(str, lambda self: self._status, notify=changed)
    tools = Property(bool, lambda self: self._tool_enabled, notify=changed)
    persistent = Property(bool, lambda self: bool(self._owner), notify=changed)
    title = Property(str, lambda self: self._chat.title if self._chat else "新对话", notify=changed)
    current = Property(str, lambda self: self._chat.id if self._chat else "", notify=changed)
    tokens = Property(int, lambda self: min(self._chat.usage, 2_000_000_000) if self._chat else 0, notify=changed)
    messages = Property("QVariantList", lambda self: self._chat.messages if self._chat else [], notify=transcriptChanged)
    attachments = Property("QVariantList", lambda self: [f.summary() for f in self._files], notify=changed)
    outputs = Property("QVariantList", lambda self: [dict(name=p.name, id=i) for i, (p, _) in self._outputs.items()], notify=changed)
    action = Property("QVariantMap", lambda self: self._decisions[0].public() if self._decisions else {}, notify=changed)

    @Property("QVariantList", notify=changed)
    def history(self):
        return list(self._archive.search(self.lane, self._search)) if self._archive else []

    @Property("QVariantList", notify=changed)
    def models(self):
        if self.lane == NEXT:
            return ([dict(key=k, name=n, model=k, base="") for k, n in self._client.models]
                    if self._allowed and self._client else [])
        return [p.as_dict() | dict(hasKey=p.key in self._keys) for p in self._archive.profiles.values()] if self._archive else []

    @Property(str, notify=changed)
    def selected(self):
        if self.lane == NEXT:
            return self._official
        return self._archive.selected if self._archive else ""

    @Property("QVariantMap", notify=changed)
    def model(self):
        return next((row for row in self.models if row["key"] == self.selected), {})

    @Property(str, notify=changed)
    def reason(self):
        if self.busy:
            return "正在处理当前请求"
        return self._model_reason()

    def _model_reason(self):
        if self.lane == NEXT and not self._allowed:
            return "请先检查小布 Next 账号资格"
        if not self.model:
            return "请先添加或选择模型"
        if self._chat and (self._chat.model != self.model["model"] or
                           self.lane == LOCAL and self._chat.profile != self.selected):
            return "原模型不可用，请新建会话"
        if self._chat and len(self._chat.messages) > MAX_TURNS - 10:
            return "当前对话较长，请新建会话"
        return ""

    def _notify(self, message):
        self._status = message
        self.changed.emit()

    def _reset(self, chat=None):
        self._cancel_draft()
        self._pending.clear()
        self._chat = chat
        self._status = ""
        self._files.clear()
        self._outputs.clear()
        self._search = ""
        self._tool_enabled = False
        self.draftReset.emit()
        self.transcriptChanged.emit()
        self.changed.emit()

    def _scope(self, session):
        return "" if session and self.ui.account_store.is_expired(session) else scope(session)

    def check_account(self, session):
        owner = self._scope(session)
        updated = (session or {}).get("token") != (self._session or {}).get("token")
        if owner != self._owner or (not owner and updated):
            self.stop()
            self._owner, self._archive = owner, None
            self._keys.clear()
            self._allowed = False
            self._official = ""
            self._session = session
            self._reset()
            self.closed.emit()
        elif updated:
            self._allowed = False
            if self._lane == NEXT:
                self.stop()
                self._notify("账号状态已更新，请重新检查使用资格")
        self._session = session

    def _current(self):
        current = self.ui.account_store.load_session()
        if self._scope(current) != self._owner:
            self.check_account(current)
            return False
        if (current or {}).get("token") != (self._session or {}).get("token"):
            self.check_account(current)
            if self._lane == NEXT or not self._owner:
                return False
        return not self._closed

    def _account(self):
        if self.ui.account_store.is_expired(self._session):
            self._allowed = False
            raise ModelError("请先登录 OPPO 账号")
        return self._session

    @Slot(str, result=bool)
    def activate(self, lane):
        if self.busy or lane not in (NEXT, LOCAL) or not self._current():
            return False
        if lane == NEXT:
            self._client = official_client()
        if self.lane != lane:
            self._lane = lane
            self._reset()
        if self._archive is None:
            config, owner = self.ui.paths.config, self._owner
            if owner and (config / "assistant" / owner).exists():
                self._work("archive", lambda stop: Archive(config, owner, stop))
                return True
            self._archive = Archive(config, owner)
        self.changed.emit()
        return True

    @Slot()
    def check(self):
        if self.busy or self.lane != NEXT or not self._current() or not self._archive:
            return
        self._allowed = False
        try:
            self._submit("check", precheck(self._client, self._account()))
        except ModelError as exc:
            self._notify(str(exc))

    @Slot(str, str, str, str, str, result=bool)
    def configure(self, key, label, base, model, secret):
        if self.busy or self.lane != LOCAL or not self._archive or not self._current():
            return False
        try:
            profiles = self._archive.profiles
            if key and key not in profiles:
                raise ModelError("配置已变化，请重新选择")
            if secret and not TOKEN.fullmatch(secret):
                raise ModelError("密钥包含无效字符")
            entry = Profile.parse(dict(key=key or new_id(), name=label, base=base, model=model))
            old = profiles.get(key)
            if old and (entry.base, entry.model) != (old.base, old.model):
                raise ModelError("更换模型或地址请添加新配置，以隔离会话和密钥")
            self._archive.configure(profiles | {entry.key: entry}, entry.key)
            if secret:
                self._keys[entry.key] = secret
            else:
                self._keys.pop(entry.key, None)
            if not self._chat or self._chat.profile != entry.key:
                self._reset()
            self._notify("密钥仅本次运行有效" if secret else "")
            return True
        except (ModelError, OSError) as exc:
            self.ui.toast.emit(str(exc) if isinstance(exc, ModelError) else "模型配置保存失败")
            return False

    @Slot(str)
    def removeModel(self, key):
        if self.busy or not self._archive or self.lane != LOCAL or not self._current():
            return
        profiles = self._archive.profiles.copy()
        if not profiles.pop(key, None):
            return
        try:
            self._archive.configure(profiles, self.selected if self.selected in profiles else next(iter(profiles), ""))
        except OSError:
            self._notify("配置删除失败")
            return
        self._keys.pop(key, None)
        if self._chat and self._chat.profile == key:
            self._reset()
        self.changed.emit()

    @Slot(str, result=bool)
    def select(self, key):
        if self.busy or not self._archive or not self._current() or key not in {p["key"] for p in self.models}:
            return False
        if key == self.selected:
            return True
        if self.lane == LOCAL:
            try:
                self._archive.configure(self._archive.profiles, key)
            except OSError:
                self._notify("无法切换模型")
                return False
        else:
            self._official = key
        self._reset()
        return True

    @Slot(bool)
    def enableTools(self, value):
        if not self.busy:
            self._tool_enabled = value
            self.changed.emit()

    @Slot(str)
    def filter(self, text):
        self._search = text
        self.changed.emit()

    @Slot()
    def create(self):
        if not self.busy:
            self._reset()

    @Slot(str)
    def open(self, key):
        if self.busy or not self._archive or not self._current():
            return
        chat = self._archive.chats.get(key)
        if chat and chat.lane == self.lane:
            self.select(chat.model if self.lane == NEXT else chat.profile)
            self._reset(chat)

    @Slot(str, str)
    def rename(self, key, title):
        title = clean(title, 80)
        if self.busy or not title or not self._archive or not self._current():
            return
        chat = self._archive.chats.get(key)
        if chat and chat.lane == self.lane:
            previous = chat.title
            chat.title = title
            if not self._save(chat):
                chat.title = previous
            self.changed.emit()

    @Slot(str)
    def pin(self, key):
        if self.busy or not self._archive or not self._current():
            return
        chat = self._archive.chats.get(key)
        if chat and chat.lane == self.lane:
            chat.pinned = not chat.pinned
            if not self._save(chat):
                chat.pinned = not chat.pinned
            self.changed.emit()

    @Slot(str)
    def delete(self, key):
        if self.busy or not self._archive or not self._current():
            return
        chat = self._archive.chats.get(key)
        if not chat or chat.lane != self.lane:
            return
        try:
            self._archive.remove(key)
        except OSError:
            self._notify("删除记录失败")
            return
        if key == self.current:
            self._reset()
        self.changed.emit()

    def _save(self, chat):
        try:
            self._archive.save(chat)
            return True
        except (ModelError, OSError, UnicodeError) as exc:
            self._status = str(exc) if isinstance(exc, ModelError) else "对话无法保存，请检查可用空间或目录权限"
            self.ui.toast.emit(self._status)
            return False

    def _work(self, kind, task):
        tag, stop = new_id(), threading.Event()
        if kind == "files":
            self._draft_job, self._draft_stop = tag, stop
        else:
            self._stage, self._tag, self._cancel = kind, tag, stop

        def run():
            data, error = None, ""
            try:
                data = task(stop)
            except ModelError as exc:
                error = str(exc)
            except Exception:
                error = "无法读取选中的内容"
            if not stop.is_set():
                try:
                    self._prepared.emit(tag, data, error)
                except RuntimeError:  # Qt parent already destroyed on shutdown
                    pass

        threading.Thread(target=run, name="assistant-files", daemon=True).start()
        if kind == "files":
            self.changed.emit()
        else:
            self._notify({"archive": "正在读取历史会话", "lookup": "正在查找文件"}[kind])

    def _cancel_draft(self):
        if self._draft_stop:
            self._draft_stop.set()
        self._draft_job = self._draft_stop = None

    @Slot("QVariantList")
    def attach(self, urls):
        if (self.preparing or self.busy and not self.canQueue or not self._archive or not self._current()
                or not urls):
            return
        if len(urls) + len(self._files) > MAX_ITEMS:
            self._notify("每次最多选择 6 个附件")
            return
        try:
            selected = []
            for raw in urls:
                url = QUrl(raw)
                if not url.isLocalFile() or url.host() not in ("", "localhost"):
                    raise ModelError("请拖入本地文件")
                path = Path(url.toLocalFile())
                selected.append((path, identity(path.lstat())))
        except (TypeError, OSError, ModelError) as exc:
            self._notify(str(exc) if isinstance(exc, ModelError) else "请检查所选文件")
            return

        def prepare(stop):
            files = []
            for path, key in selected:
                if stop.is_set():
                    return []
                files.append(attachment(path, key))
                validate(files)
            return files
        self._work("files", prepare)

    @Slot(int)
    def detach(self, index):
        if (not self.busy or self.canQueue) and not self.preparing and 0 <= index < len(self._files):
            del self._files[index]
            self.changed.emit()

    @Slot(int, result="QVariantMap")
    def preview(self, index):
        if not self._current() or not 0 <= index < len(self._files):
            return {}
        import base64
        item = self._files[index]
        image = "data:image/jpeg;base64," + base64.b64encode(item.image).decode() if item.image else ""
        return dict(name=item.name, text=item.text, image=image)

    def _finish_work(self, tag, data, error):
        if tag == self._draft_job and self._current():
            self._draft_job = self._draft_stop = None
            if not error:
                try:
                    validate(self._files + data)
                    self._files.extend(data)
                except ModelError as exc:
                    error = str(exc)
            if error:
                self._notify(error)
            else:
                self.changed.emit()
            return
        if tag != self._tag or not self._current():
            return
        self._cancel = None
        if self._stage == "archive":
            self._stage = self._tag = ""
            self._archive = data
            self._notify("")
            if error:
                self.ui.toast.emit("无法读取历史会话")
                self.closed.emit()
            return
        if self._stage == "lookup":
            if error:
                self._failed(tag, error)
            else:
                pending = self._decisions[0]
                if not data:
                    self._resolve("未找到匹配的文件")
                    return
                self._decisions[0] = Decision(pending.call, "names", "将以下文件名提供给模型？", "仅发送名称", data)
                self._prompt()
            return

    def _request(self):
        opts = dict(tools=TOOLS if self._tool_enabled else None)
        if self.lane == NEXT:
            if not self._allowed or not self._client:
                raise ModelError("请检查小布 Next 使用资格")
            opts.update(client=self._client, session=self._account())
        else:
            opts.update(base=self.model["base"], secret=self._keys.get(self.selected, ""))
        return completion(self.model["model"], self._messages, **opts)

    def _submit(self, stage, req):
        tag = new_id()
        self.transport.submit(tag, req)
        self._stage, self._tag = stage, tag
        self._notify("正在检查账号资格…" if stage == "check" else "等待回复…")

    @Slot(str, result=bool)
    def send(self, text):
        if self.reason or not self._archive or not self._current():
            return False
        if self._dispatch(text, self._files):
            self._files.clear()
            self.changed.emit()
            return True
        return False

    def _queue_scope(self):
        return self._owner, self.lane, self.current, self.selected, self._tool_enabled

    @Slot(str, result=bool)
    def enqueue(self, text):
        if not self.canQueue or self.preparing or not self._current() or self._model_reason():
            return False
        text = text.strip()
        if len(text) > MAX_PROMPT or not text and not self._files:
            self.ui.toast.emit("请输入问题，单次最多 16000 字")
            return False
        turn = QueuedTurn(self._queue_scope(), text, tuple(self._files))
        if len(self._pending) >= 8 or sum(q.size() for q in self._pending) + turn.size() > 16 * 1024 * 1024:
            self.ui.toast.emit("排队内容最多 8 条，合计不超过 16 MB")
            return False
        self._pending.append(turn)
        self._files.clear()
        self.changed.emit()
        return True

    @Slot(str)
    def unqueue(self, key):
        self._pending = [turn for turn in self._pending if turn.key != key]
        self.changed.emit()

    def _next_turn(self):
        if not self._pending or self._tag:
            return
        item = self._pending.pop(0)
        if (self._current() and self._archive and item.scope == self._queue_scope()
                and not self._model_reason() and self._dispatch(item.prompt, item.files)):
            return
        self._pending.clear()
        self.ui.toast.emit("后续消息未发送，排队已取消")
        self.changed.emit()

    def _dispatch(self, text, files):
        text = text.strip()
        if len(text) > MAX_PROMPT or not text and not files:
            self._notify("请输入问题，单次最多 16000 字")
            return False
        prompt = text or "请概括附件内容"
        if self._chat is None and len(self._archive.chats) >= MAX_CHATS:
            self._notify("已达到本地会话上限，请先清理历史记录")
            return False
        try:
            self._messages = self._chat.context() if self._chat else []
            self._messages.append(dict(role="user", content=content(prompt, files)))
            self._rounds = 0
            req = self._request()
            self._submit("chat", req)
        except ModelError as exc:
            self._messages = []
            self._notify(str(exc))
            return False
        if self._chat is None:
            self._chat = Chat(self.lane, NEXT if self.lane == NEXT else self.selected, self.model["model"])
        self._chat.append("user", prompt, files=[f.name for f in files])
        self._chat.append("assistant", "", partial=True)
        self._save(self._chat)
        self.transcriptChanged.emit()
        self.changed.emit()
        return True

    def _chunk(self, tag, text):
        if tag != self._tag or self._stage != "chat" or not self._chat:
            return
        if not self._chat.messages[-1]["text"]:
            self._notify("正在回复…")
        self._chat.messages[-1]["text"] += text
        if not self._timer.isActive():
            self._timer.start()

    def _done(self, tag, tokens, calls):
        if tag != self._tag or not self._current():
            return
        if self._stage == "check":
            self._allowed = True
            self._official = self._official or self._client.models[0][0]
            self._tag = self._stage = ""
            self._notify("当前账号可用")
            return
        if not self._chat or self._stage != "chat":
            return
        self._chat.usage += tokens
        if not calls:
            self._chat.messages[-1]["partial"] = False
            self._end("")
            return
        try:
            if not self._tool_enabled or self._rounds >= 4 or len(self._chat.messages) + len(calls) >= MAX_TURNS:
                raise ModelError("工具未开启或已达到本次调用上限")
            self._decisions = decisions(calls, self.ui.paths.downloads)
        except (ModelError, UnicodeError) as exc:
            self._failed(tag, str(exc) if isinstance(exc, ModelError) else "工具参数无效")
            return
        self._rounds += 1
        response = self._chat.messages[-1]
        self._messages.append(dict(role="assistant", content=response["text"] or None, tool_calls=[
            dict(id=item["id"], type="function", function=dict(name=item["name"], arguments=item["arguments"]))
            for item in calls]))
        if not response["text"]:
            self._chat.messages.pop()
        else:
            response["partial"] = False
        self._prompt()

    def _prompt(self):
        self._stage = "action"
        self._save(self._chat)
        self._notify("等待你确认工具请求")
        self.transcriptChanged.emit()
        self.review.emit()

    @Slot(str, bool, str)
    def decide(self, turn, accepted, answer):
        if self._stage != "action" or not self._decisions or turn != self._tag or not self._current():
            return
        pending = self._decisions[0]
        if not accepted:
            self._resolve("用户拒绝了本次操作", denied=True)
            return
        if pending.directory and pending.directory != self.ui.paths.downloads:
            self._failed(turn, "接收目录已更改，请重新请求")
            return
        if pending.kind == "find_downloads":
            def lookup(stop):
                rows, _ = local_search([pending.directory], pending.value, stop, limit=30)
                return "\n".join(clean(row["name"], 160) for row in rows if not row["is_dir"])
            self._work("lookup", lookup)
        elif pending.kind == "save_document":
            try:
                path = self._export(Path(pending.detail).name, pending.value)
                self._resolve("已保存文档 " + path.name)
            except (OSError, ModelError, UnicodeError):
                self._failed(turn, "文档保存失败，请检查接收目录和剩余空间")
        elif pending.kind == "names":
            self._resolve(pending.value)
        elif pending.kind in ("read_webpage", "ask_user"):
            if not answer.strip() or len(answer) > MAX_PROMPT:
                self._notify("请输入或选择要发送的文字，最多 16000 字")
                return
            self._resolve(answer.strip())

    turn = Property(str, lambda self: self._tag, notify=changed)

    def _resolve(self, result, denied=False):
        pending = self._decisions.pop(0)
        self._messages.append(dict(role="tool", tool_call_id=pending.call, content=result))
        self._chat.append("tool", f"{pending.title} · {'已拒绝' if denied else '已完成'}")
        if self._decisions:
            self._tag = new_id()
            self._prompt()
            return
        try:
            self._submit("chat", self._request())
            self._chat.append("assistant", "", partial=True)
            self.transcriptChanged.emit()
        except ModelError as exc:
            self._end(str(exc))

    def _failed(self, tag, message):
        if tag != self._tag:
            return
        if self.lane == NEXT and ("资格" in message or "拒绝访问" in message):
            self._allowed = False
        self._end(message)

    def _end(self, message):
        write = self._stage in ("chat", "action", "lookup")
        advance = not message and self._stage == "chat"
        if not advance:
            self._pending.clear()
        self._timer.stop()
        self._tag = self._stage = ""
        self._status = message
        self._decisions.clear()
        self._messages.clear()
        if self._chat and write:
            if self._chat.messages and not self._chat.messages[-1]["text"]:
                self._chat.messages.pop()
            if message and len(self._chat.messages) < MAX_TURNS:
                self._chat.append("system", message)
            self._save(self._chat)
        if advance and self._pending:
            self._next_turn()
        self.changed.emit()
        self.transcriptChanged.emit()

    @Slot()
    def stop(self):
        if not self.busy:
            return
        self._cancel_draft()
        self._pending.clear()
        reading = self._stage == "archive"
        if self._cancel:
            self._cancel.set()
            self._cancel = None
        self.transport.cancel()
        self._end("已停止")
        if reading:
            self.closed.emit()

    def _export(self, name, text):
        path = export_file(self.ui.paths.downloads, name, text.encode("utf-8"))
        self._outputs[new_id()] = (path, identity(path.lstat()))
        self.changed.emit()
        return path

    @Slot(int, str)
    def messageAction(self, index, action):
        if not self._current() or not self._chat or not 0 <= index < len(self._chat.messages):
            return
        row = self._chat.messages[index]
        if row["role"] not in ("user", "assistant") or not row["text"]:
            return
        if action == "copy":
            self.ui.copy(row["text"])
        elif action == "save":
            try:
                path = self._export("助手回复.md", row["text"])
                self.ui.toast.emit("已保存到接收目录 · " + path.name)
            except (ModelError, OSError, UnicodeError):
                self.ui.toast.emit("无法保存回复")

    @Slot(str, str)
    def outputAction(self, key, action):
        if not self._current() or key not in self._outputs:
            return
        path, expected = self._outputs[key]
        try:
            if identity(path.lstat()) != expected or path.is_symlink():
                raise OSError()
            if action == "locate":
                if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.parent))):
                    raise OSError()
            elif action == "path":
                self.ui.copy(str(path))
            elif action == "send":
                self.ui.uploadTo([QUrl.fromLocalFile(str(path))], "")
        except OSError:
            self.ui.toast.emit("文件已移动、修改或无法访问")

    def shutdown(self):
        self._closed = True
        self.stop()
        self._keys.clear()
        self._files.clear()
        self._session = None

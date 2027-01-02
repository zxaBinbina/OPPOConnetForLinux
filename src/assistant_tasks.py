"""In-memory task state for the desktop side of GenericAgent's WebSocket protocol."""
from __future__ import annotations

from dataclasses import dataclass, field
import re
import time

from assistant_archive import MAX_PROMPT, clean, new_id
from assistant_models import MAX_OUTPUT, ModelError


MAX_TASKS = 32
MAX_MESSAGES = 80
MAX_RUNS = 8
KEY = re.compile(r"[-a-zA-Z0-9_.:@+]{1,160}")
# The reference gateway intercepts some text as a file transfer or implicit
# attachment even without an attachments array. Never paste these as prompts.
VISION = re.compile(r'\.(?:png|jpe?g|gif|webp|bmp|tiff?|pdf)\b', re.I)
PHASES = {
    "llm_start": "正在思考", "tool_start": "正在调用工具", "turn_queued": "已排队",
    "inbound_risk_high": "本轮已限制为只读工具", "tool_end": "工具执行结束",
}
ERRORS = {
    "NO_LLM": "网关尚未配置可用模型", "QUOTA_EXCEEDED": "今日用量已达上限",
    "RATE": "发送过快，请稍后重试", "REJECT": "网关拒绝了这条消息",
    "UNEXPECTED_REPLY": "问题已失效，请重新发起任务", "WS_TIMEOUT": "网关处理超时",
    "ABORTED": "任务已取消", "AUTH": "网关令牌无效",
}


def key(value):
    return value if isinstance(value, str) and KEY.fullmatch(value) else ""


def string(value, limit=MAX_OUTPUT):
    if not isinstance(value, str):
        return ""
    # Unpaired surrogates and UI control characters must not reach Qt.
    return value[:limit].encode("utf-8", "replace").decode().replace("\x00", "")


def prompt(text):
    text = text.strip()
    if not text or len(text) > MAX_PROMPT or string(text) != text:
        raise ModelError("请输入 1 至 16000 字的消息")
    if ("downloadinfo" in text.casefold() or any(
            ("/" in line or "\\" in line) and VISION.search(line) for line in text.splitlines())):
        raise ModelError("网关会自动处理文件指令和图片、PDF 路径，请移除后重试")
    return text


@dataclass
class Task:
    id: str = field(default_factory=lambda: "desktop-" + new_id())
    title: str = "新任务"
    owner: str = ""
    online: bool = False
    state: str = ""
    tokens: int = 0
    messages: list = field(default_factory=list, repr=False)
    pending: dict = field(default_factory=dict, repr=False)
    ended: list = field(default_factory=list, repr=False)
    touched: float = field(default_factory=time.monotonic)
    question: str = ""
    choices: list = field(default_factory=list)
    muted: bool = False

    @property
    def phone(self):
        return self.id.startswith("mobile-")

    @property
    def active(self):
        return bool(self.pending)

    @property
    def status(self):
        if self.phone and not self.online:
            return "手机已离线"
        return self.state or ("手机只读" if self.phone else "等待输入")

    def _append(self, role, text, **kwargs):
        row = dict(role=role, text=text, **kwargs)
        self.messages.append(row)
        return row

    def _trim(self):
        # Bound the WHOLE transcript, including concurrently queued phone turns.
        size = sum(len(row["text"]) for row in self.messages)
        while len(self.messages) > MAX_MESSAGES or size > MAX_OUTPUT:
            if any(row is self.messages[0] for row in self.pending.values()):
                break
            size -= len(self.messages.pop(0)["text"])
        if size > MAX_OUTPUT or len(self.messages) > MAX_MESSAGES:
            self.muted = True
            self.state = "会话过长，已停止显示新消息"
            self.pending.clear()
            self.messages.clear()

    def start(self, run, text, files=()):
        if (self.muted or len(self.pending) >= MAX_RUNS or run in self.pending
                or self.phone and run and run in self.ended):
            return False
        self.choices.clear()
        self.question = ""
        if text:
            if not self.messages and self.title in ("新任务", "手机会话", "新对话"):
                self.title = clean(text, 44)
            self._append("user", text, files=list(files))
        self.pending[run] = self._append("assistant", "", partial=True)
        self.touched = time.monotonic()
        self.state = "处理中"
        self._trim()
        return not self.muted

    def _finish(self, run, state):
        row = self.pending.pop(run)
        if run:
            self.ended = (self.ended + [run])[-MAX_MESSAGES:]
        if not row["text"]:
            self.messages = [m for m in self.messages if m is not row]
        self.state = "处理中" if self.active else state

    def stop(self, state):
        for run in tuple(self.pending):
            self._finish(run, state)
        self.question = ""
        self.choices.clear()
        self.state = state
        self.touched = time.monotonic()

    def receive(self, frame):
        """Accept only the original execution conversation and current run."""
        kind = key(frame.get("type"))
        run = key(frame.get("runId"))
        if self.muted or (not run and frame.get("runId") not in (None, "")):
            return False
        if self.phone:
            if not self.online or run and run in self.ended:
                return False
            if kind == "turn_user":
                return self.start(run, string(frame.get("displayText") or frame.get("text"), MAX_PROMPT))
            if run not in self.pending and kind in ("chunk", "status", "done"):
                # A gateway can report an already running phone task on connect.
                if not self.start(run, ""):
                    return False
        if run not in self.pending:
            return False
        row = self.pending[run]
        segment = frame.get("contentSegment")
        if kind in ("tool", "tool_chunk") or (kind == "chunk" and isinstance(segment, dict)
                                              and segment.get("type") == "tool"):
            # Never display tool arguments, open paths or act on a tool event.
            name = key(frame.get("toolName"))[:54]
            self.state = "网关正在调用工具" + (f" · {name}" if name else "")
        elif kind == "status":
            self.state = PHASES.get(key(frame.get("phase")), "处理中")
        elif kind == "chunk":
            part = string(frame.get("text"))
            if len(row["text"]) + len(part) > MAX_OUTPUT:
                self._finish(run, "已达到回复显示上限")
            else:
                row["text"] += part
                self.state = "正在回复"
        elif kind == "interrupt" and not self.phone:
            intr = frame.get("interrupt")
            if not isinstance(intr, dict) or intr.get("kind") != "ask_user":
                return False
            question = string(intr.get("question"), 4096).strip()
            if not question:
                return False
            self.question = question
            options = intr.get("candidates")
            self.choices = [s for v in options[:6] if (s := string(v, 200).strip())] if isinstance(options, list) else []
            self.state = "等待你回答"
        elif kind == "error":
            reason = ERRORS.get(key(frame.get("code")), "网关未能完成任务")
            self._finish(run, reason)
            self._append("system", reason)
            self.question = ""
            self.choices.clear()
        elif kind == "done":
            text = string(frame.get("text"))
            if text:
                row["text"] = text
            row["partial"] = False
            usage = frame.get("usage")
            tokens = usage.get("total_tokens") if isinstance(usage, dict) else None
            if type(tokens) is int and 0 <= tokens <= 100_000_000:
                self.tokens = min(2_000_000_000, self.tokens + tokens)
            self._finish(run, "等待你回答" if self.question else "已完成")
        else:
            return False
        self.touched = time.monotonic()
        self._trim()
        return True


class Tasks:
    """Only locally created conversations are writable, even after a reconnect."""
    def __init__(self):
        self.items = {}
        self.current = ""
        self.connected = {}
        self.active_ids = set()
        self.create()

    @property
    def selected(self):
        return self.items.get(self.current)

    def create(self):
        old = self.selected
        if old and not old.phone and not old.messages and not old.muted and not old.active:
            return False
        if len(self.items) >= MAX_TASKS:
            raise ModelError("本次任务列表已满，请关闭已完成的任务")
        task = Task()
        self.items[task.id] = task
        self.current = task.id
        return True

    def forget(self, cid):
        if cid not in self.items:
            return
        del self.items[cid]
        if cid == self.current:
            self.current = next(iter(self.items), "")
            if not self.current:
                self.create()

    def _phone(self, cid, owner=""):
        task = self.items.get(cid)
        if task:
            if owner and task.owner and owner != task.owner:
                return None
            if owner and not task.owner:
                task.owner = owner
            return task
        if len(self.items) >= MAX_TASKS - 2:
            return None
        self.items[cid] = task = Task(cid, "手机会话", owner, True)
        return task

    def receive(self, frame):
        kind = key(frame.get("type"))
        if kind in ("ready", "active_conversations"):
            active = frame.get("activeConversationIds")
            if not isinstance(active, list):
                return False
            self.active_ids = {k for item in active[:256] if (k := key(item))}
            return True
        cid = key(frame.get("conversationId"))
        if not cid:
            return False
        if not cid.startswith("mobile-"):
            task = self.items.get(cid)
            return bool(task and task.receive(frame))
        action = key(frame.get("action"))
        if kind == "mobile_lane":
            owner = key(frame.get("deviceId"))
            if action == "connected":
                if len(self.connected) >= MAX_TASKS and cid not in self.connected:
                    return False
                task = self._phone(cid, owner)
                if not task:
                    return False
                self.connected[cid] = owner
                task.online = True
            elif action == "disconnected" and cid in self.connected:
                if owner and self.connected[cid] != owner:
                    return False
                owner = self.connected.pop(cid)
            else:
                return False
            for task in self.items.values():
                if task.id == cid or (owner and task.owner == owner):
                    task.online = action == "connected"
                    if not task.online:
                        task.stop("")
            return True
        if kind == "sessions_sync":
            owner = key(frame.get("ownerDeviceId"))
            if not owner or owner not in self.connected.values():
                return False
            if action == "deleted":
                task = self.items.get(cid)
                if not task or task.owner != owner or cid in self.connected:
                    return False
                self.forget(cid)
                return True
            session = frame.get("session")
            if (action not in ("created", "updated") or not isinstance(session, dict)
                    or session.get("id") != cid or session.get("ownerDeviceId", owner) != owner):
                return False
            task = self._phone(cid, owner)
            if not task:
                return False
            task.title = clean(string(session.get("title"), 128), 56) or "手机会话"
            return True
        task = self.items.get(cid)
        if not task:
            if not self.connected or kind not in ("turn_user", "chunk", "done", "status"):
                return False
            # Existing sub-sessions can stream without a sessions_sync create.
            # Never guess which of several connected phones owns one.
            owner = next(iter(self.connected.values())) if len(self.connected) == 1 else ""
            task = self._phone(cid, owner)
        if not task:
            return False
        if kind == "chat_history_sync":
            if not task.active and task.online:
                task.state = "手机历史有更新，仅展示实时消息"
                return True
            return False
        return task.receive(frame)

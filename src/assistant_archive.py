"""Account-scoped, atomic local conversation history. Never store keys or attachment bodies."""
from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
import json
from pathlib import Path
import re
import time
import uuid

from assistant_models import LOCAL, NEXT, GATEWAY, MAX_OUTPUT, MODEL, ModelError, endpoint
from assistant_web import account_scope
from native_backend import save_private_json

ID = re.compile(r"[a-f0-9]{32}")
MAX_TURNS = 200
MAX_PROMPT = 16000
MAX_CONTEXT = 64000
MAX_CHATS = 200
ROLES = ("user", "assistant", "tool", "system")
DEFAULT = "新对话"


def new_id():
    return uuid.uuid4().hex


def scope(session):
    if not session:
        return "local"
    sso = account_scope(session)
    if not sso:
        # No persistent location can be attributed to this session.
        return ""
    return sha256(("assistant-" + sso).encode()).hexdigest()


def clean(text, size):
    return " ".join(text.split())[:size] if isinstance(text, str) else ""


@dataclass(frozen=True)
class Profile:
    key: str
    name: str
    base: str
    model: str

    @classmethod
    def parse(cls, values):
        if not isinstance(values, dict):
            raise ModelError("模型配置无效")
        key, name, base, model = [values.get(k) for k in ("key", "name", "base", "model")]
        if not all(isinstance(v, str) for v in (key, name, base, model)) or not ID.fullmatch(key):
            raise ModelError("模型配置无效")
        name, base, model = clean(name, 56), base.strip(), model.strip()
        if not MODEL.fullmatch(model):
            raise ModelError("请输入正确的模型 ID")
        endpoint(base)
        return cls(key, name or model[:56], base, model)

    def as_dict(self):
        return dict(key=self.key, name=self.name, base=self.base, model=self.model)


@dataclass
class Chat:
    lane: str
    profile: str
    model: str
    title: str = DEFAULT
    id: str = field(default_factory=new_id)
    updated: int = 0
    messages: list = field(default_factory=list)
    usage: int = 0
    pinned: bool = False

    def append(self, role, text, **extras):
        if role == "user" and not self.messages and self.title == DEFAULT:
            self.title = clean(text, 44) or "附件对话"
        self.messages.append(dict(role=role, text=text, **extras))
        self.updated = time.time_ns() // 1_000_000

    def context(self):
        """Only completed text turns from this exact conversation. Never replay files."""
        remaining = MAX_CONTEXT
        turns = []
        answer = None
        for row in reversed(self.messages):
            if row["role"] == "assistant" and not row.get("partial") and row["text"] and answer is None:
                answer = row["text"]
            elif row["role"] == "user" and answer is not None:
                question = row["text"]
                remaining -= len(question) + len(answer)
                if remaining < 0 or len(turns) >= 36:
                    break
                turns.extend([dict(role="assistant", content=answer), dict(role="user", content=question)])
                answer = None
        return list(reversed(turns))

    def as_dict(self):
        return dict(id=self.id, title=self.title, lane=self.lane, profile=self.profile, model=self.model,
                    updated=self.updated, messages=self.messages, usage=self.usage, pinned=self.pinned)

    @classmethod
    def parse(cls, raw):
        if not isinstance(raw, dict):
            return None
        lane = raw.get("lane")
        if lane not in (LOCAL, NEXT, GATEWAY):
            return None
        if not all(isinstance(raw.get(k), str) for k in ("id", "title", "profile", "model")):
            return None
        if not ID.fullmatch(raw["id"]) or not MODEL.fullmatch(raw["model"]):
            return None
        if (lane == LOCAL and not ID.fullmatch(raw["profile"])) or (lane != LOCAL and raw["profile"] != lane):
            return None
        if not all(type(raw.get(k)) is int and 0 <= raw[k] < (1 << 53) for k in ("updated", "usage")):
            return None
        rows = raw.get("messages")
        if not isinstance(rows, list) or len(rows) > MAX_TURNS:
            return None
        chat = cls(lane, raw["profile"], raw["model"], clean(raw["title"], 80) or DEFAULT,
                   raw["id"], raw["updated"], usage=raw["usage"], pinned=raw.get("pinned") is True)
        for row in rows:
            if (not isinstance(row, dict) or row.get("role") not in ROLES or not isinstance(row.get("text"), str)
                    or len(row["text"]) > MAX_OUTPUT or not isinstance(row.get("files", []), list)):
                return None
            chat.messages.append(dict(role=row["role"], text=row["text"], partial=row.get("partial") is True,
                                      files=[clean(s, 140) for s in row.get("files", [])[:6] if isinstance(s, str)]))
        return chat


def read_json(path, limit):
    try:
        if not path.is_symlink() and path.is_file() and path.stat().st_size <= limit:
            return json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError, RecursionError):
        pass


class Archive:
    def __init__(self, config_dir, owner, stop=None):
        self.profiles = {}
        self.chats = {}
        self.selected = ""
        self.root = config_dir / "assistant" / owner if owner else None
        if self.root is None:
            return
        self.index = self.root / "models.json"
        if self.root.is_symlink() or self.root.parent.is_symlink():
            return
        settings = read_json(self.index, 65536)
        if isinstance(settings, dict) and isinstance(settings.get("profiles"), list):
            for value in settings["profiles"][:24]:
                try:
                    p = Profile.parse(value)
                except ModelError:
                    continue
                self.profiles[p.key] = p
            if isinstance(settings.get("selected"), str):
                self.selected = settings["selected"]
        if self.selected not in self.profiles:
            self.selected = next(iter(self.profiles), "")
        try:
            paths = sorted(self.root.glob("chat-*.json"), key=lambda p: p.lstat().st_mtime_ns, reverse=True)
        except OSError:
            paths = []
        size = 0
        for path in paths[:MAX_CHATS]:
            if stop is not None and stop.is_set():
                return
            if not ID.fullmatch(path.stem[5:]):
                continue
            data = read_json(path, 4 * 1024 * 1024)
            if chat := Chat.parse(data):
                if chat.id == path.stem[5:]:
                    self.chats[chat.id] = chat
                    size += sum(len(row["text"]) for row in chat.messages)
                    if size > 12 * 1024 * 1024:
                        break

    def prepare(self):
        for folder in (self.root.parent, self.root):
            if folder.is_symlink():
                raise OSError("unexpected storage link")
            folder.mkdir(exist_ok=True, mode=0o700)

    def configure(self, profiles, selected):
        if len(profiles) > 24:
            raise ModelError("最多配置 24 个模型")
        if selected not in profiles and profiles:
            raise ModelError("请选择有效的模型")
        if self.root:
            self.prepare()
            save_private_json(self.index, dict(profiles=[p.as_dict() for p in profiles.values()], selected=selected))
        self.profiles, self.selected = profiles, selected

    def save(self, chat):
        if not ID.fullmatch(chat.id):
            raise ModelError("会话编号无效")
        if chat.id not in self.chats and len(self.chats) >= MAX_CHATS:
            raise ModelError("已达到本地会话上限，请先清理历史记录")
        data = chat.as_dict()
        if len(chat.messages) > MAX_TURNS or len(json.dumps(data, ensure_ascii=False).encode()) > 4 * 1024 * 1024:
            raise ModelError("对话过长，请新建会话")
        if self.root:
            self.prepare()
            save_private_json(self.root / ("chat-" + chat.id + ".json"), data)
        self.chats[chat.id] = chat

    def remove(self, key):
        if ID.fullmatch(key) and key in self.chats:
            if self.root:
                self.prepare()
                (self.root / f"chat-{key}.json").unlink(missing_ok=True)
            del self.chats[key]

    def search(self, lane, term):
        needle = clean(term, 128).casefold()
        for chat in sorted(self.chats.values(), key=lambda c: (c.pinned, c.updated), reverse=True):
            if chat.lane == lane and (needle in chat.title.casefold()
                    or any(needle in row["text"].casefold() for row in chat.messages)):
                yield dict(id=chat.id, title=chat.title, model=chat.model, updated=chat.updated, pinned=chat.pinned)

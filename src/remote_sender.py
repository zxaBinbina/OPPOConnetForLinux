"""O+ remote file offers (DataTrans) and acknowledged SDK file uploads.

A phone can ask for files from an enabled RemoteLibrary. A local user can
also pick files explicitly for the current connection. Data is held back
until both the task and the individual file have been accepted.
"""
from collections import deque
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import secrets
import stat
import struct
import time

from remote_protocol import ProtocolError
from remote_sdk_files import MAX_FILE_SIZE, _wire, file_identity


def _event(event, **body):
    return json.dumps({"dateTransEvent": event, "dateTransType": "fileNeg",
                       "dateTransMsgBody": body}, separators=(",", ":")).encode()


def _generation(source):
    st = os.fstat(source.fileno())
    if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_FILE_SIZE:
        raise ValueError("文件类型或大小不受支持")
    return st.st_size, st.st_mtime_ns, st.st_ctime_ns


@dataclass
class SharedFile:
    name: str
    source: object
    generation: tuple

    def check(self):
        if _generation(self.source) != self.generation:
            raise ValueError("文件内容已更改")


class RemoteSender:
    """One simultaneous offer per bound file channel, with a bounded send window."""
    def __init__(self, allowed, *, clock=time.monotonic):
        self.allowed = allowed
        self.guard = None
        self.clock = clock
        self.files = deque()
        self.events = deque()
        self.cancel_frame = None
        self.task = self.sender = self.receiver = 0
        self.sent = self.ack = self.done = self.total = self.count = 0
        self.state = "idle"
        self.changed = 0
        self.digest = None

    @property
    def busy(self):
        return bool(self.files)

    def status(self):
        return {"state": self.state, "task": self.task, "count": self.count, "size": self.total,
                "bytes": self.done + self.ack, "busy": self.busy}

    def offer(self, paths, *, library=None, identities=None, guard=None):
        if not self.allowed() or self.files or self.cancel_frame or guard and not guard():
            raise ValueError("文件通道不可用或正在传输")
        if (not isinstance(paths, list) or not 1 <= len(paths) <= 64
                or not all(isinstance(path, str) for path in paths) or len(set(paths)) != len(paths)):
            raise ValueError("单次请选择 1–64 个不同的文件")
        if identities is not None and (not isinstance(identities, list) or len(identities) != len(paths)):
            raise ValueError("请重新确认文件")
        files = []
        total = 0
        try:
            for index, path in enumerate(paths):
                name = Path(path).name
                if not name or len(name.encode()) > 240 or not name.isprintable() or "\\" in name:
                    raise ValueError("无法发送此文件名")
                if library is not None:
                    source = library.open_file(path)
                else:
                    if not os.path.isabs(path) or not stat.S_ISREG(os.lstat(path).st_mode):
                        raise ValueError("请选择本地普通文件")
                    source = os.fdopen(os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK), "rb")
                try:
                    generation = _generation(source)
                    if identities is not None and file_identity(os.fstat(source.fileno())) != identities[index]:
                        raise ValueError("文件已更换")
                    total += generation[0]
                    if total > MAX_FILE_SIZE:
                        raise ValueError("文件总量超过上限")
                    files.append(SharedFile(name, source, generation))
                except BaseException:
                    source.close()
                    raise
        except BaseException:
            for item in files:
                item.source.close()
            raise
        self.task = secrets.randbelow(0x7FFFFFFF) + 1
        self.count, self.total = len(files), total
        self.files.extend(files)
        self.guard = guard
        self.done = self.ack = self.sent = 0
        self.changed = self.clock()
        self.state = "waiting"
        images = all(Path(f.name).suffix.lower() in (".jpg", ".jpeg", ".png", ".gif", ".webp") for f in files)
        return _event("5002" if library is not None else "2001", taskId=self.task, totalFiles=self.count,
                      totalSize=total, isAllPic=images, action="startSend", isIcon=False)

    def decision(self, body):
        if (not self.busy or not isinstance(body, dict) or not self.allowed()
                or type(body.get("taskId")) is not int or self.task != body["taskId"]
                or type(body.get("isSend")) is not int):
            return
        code = body["isSend"]
        if (code == 1000 and self.state == "waiting") or (code == 1003 and self.state == "paused"):
            self.state = "sending" if self.receiver else "offered" if self.sender else "preparing"
        elif code == 1004 and self.state in ("sending", "preparing", "offered"):
            self.state = "paused"
        elif code in (1001, 1002, 1005):
            self.cancel("rejected" if self.state == "waiting" else "cancelled", notify=False)
        else:
            return
        self.changed = self.clock()

    def _complete(self):
        paused = self.state == "paused"
        item = self.files.popleft()
        self.done += item.generation[0]
        item.source.close()
        self.sender = self.receiver = self.ack = self.sent = 0
        self.digest = None
        self.state = ("paused" if paused else "preparing") if self.files else "done"
        if not self.files:
            self.guard = None

    def receive(self, kind, body):
        """Receive 01 01, 01 03 and 01 04 from the same authenticated file plugin."""
        if not self.files or not self.allowed() or self.sender == 0:
            return
        if len(body) < 8 or struct.unpack_from("<I", body, 4)[0] != self.sender:
            return  # delayed receipt for the preceding file
        if kind == 4:
            self.cancel("cancelled", notify=False)
            return
        if len(body) != 24:
            raise ProtocolError("invalid file receipt")
        item = self.files[0]
        if kind == 1 and self.state in ("offered", "paused") and not self.receiver:
            receiver, version, accepted, offset = struct.unpack_from("<IHHQ", body, 8)
            if accepted == 0:
                self.cancel("rejected")
                return
            if not receiver or version != 1 or accepted != 1 or offset > item.generation[0]:
                raise ProtocolError("invalid file acceptance")
            self.receiver = receiver
            item.source.seek(offset)
            self.sent = self.ack = offset
            if self.state != "paused":
                self.state = "sending"
        elif kind == 3 and self.receiver:
            offset, = struct.unpack_from("<Q", body, 16)
            if offset < self.ack:
                return
            if offset > self.sent:
                raise ProtocolError("receipt exceeds sent bytes")
            self.ack = offset
        else:
            return
        self.changed = self.clock()
        if self.ack == item.generation[0]:
            self._complete()

    def pump(self, budget):
        if budget <= 0:
            return
        if self.cancel_frame:
            wire, self.cancel_frame = self.cancel_frame, None
            yield wire
            return
        if not self.files:
            return
        if not self.allowed():
            self.cancel("interrupted", notify=False)
            return
        if self.guard and not self.guard():
            self.cancel("interrupted")
            return
        if self.clock() - self.changed > (600 if self.state == "paused" else 90):
            self.cancel("timeout")
            return
        item = self.files[0]
        try:
            item.check()
            if self.state == "preparing":
                if self.digest is None:
                    # This is the SDK's 32-character file identifier for resume,
                    # never a substitute for session authentication.
                    self.digest = hashlib.md5(usedforsecurity=False)
                chunk = item.source.read(1024 * 1024)
                if chunk:
                    self.digest.update(chunk)
                    self.changed = self.clock()
                    if item.source.tell() < item.generation[0]:
                        return
                item.check()
                self.sender = secrets.randbelow(0x3FFFFFFF) + 0x40000000
                self.state = "offered"
                yield _wire(0, struct.pack("<IHHIQ32s", self.sender, 1, 1, 0, item.generation[0],
                                           self.digest.hexdigest().encode()) + item.name.encode())
            elif self.state == "sending":
                for _ in range(min(4, budget)):
                    if self.sent >= item.generation[0] or self.sent - self.ack >= 512 * 1024:
                        break
                    data = item.source.read(min(32768, item.generation[0] - self.sent))
                    if not data:
                        raise OSError("unexpected EOF")
                    item.check()
                    self.sent += len(data)
                    yield _wire(2, struct.pack("<IIHH", self.receiver, self.sender, 1, 0) + data)
        except (OSError, ValueError):
            self.cancel("failed")

    def cancel(self, state="cancelled", *, notify=True):
        self.guard = None
        if self.files:
            self.events.clear()
            if notify:
                if self.receiver:
                    self.cancel_frame = _wire(4, struct.pack("<IHH", self.receiver, 1, 0))
                self.events.append(_event("2001", taskId=self.task, action="cancelSend"))
            while self.files:
                self.files.popleft().source.close()
            self.state = state
        self.digest = None
        self.sender = self.receiver = 0

    def close(self):
        self.cancel("interrupted", notify=False)
        self.events.clear()
        self.cancel_frame = None
        self.state = "idle"
        self.task = self.count = self.total = self.sent = self.ack = self.done = 0

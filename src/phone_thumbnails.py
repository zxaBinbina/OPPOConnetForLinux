"""On-demand thumbnails for visible file cells. No remote URLs or file reads from phone paths."""
import base64
from collections import OrderedDict
import json
from pathlib import Path
import re
import time
import uuid

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QUrl
from PySide6.QtGui import QImageReader


def safe_image(value):
    if not isinstance(value, str) or not 0 < len(value) <= 700000:
        return ""
    try:
        data = base64.b64decode(value, validate=True)
    except ValueError:
        return ""
    if len(data) > 512 * 1024:
        return ""
    formats = ((b"\xff\xd8\xff", "jpeg"), (b"\x89PNG\r\n\x1a\n", "png"), (b"RIFF", "webp"))
    for magic, fmt in formats:
        if not data.startswith(magic) or fmt == "webp" and data[8:12] != b"WEBP":
            continue
        stream = QBuffer()
        stream.setData(data)
        stream.open(QIODevice.OpenModeFlag.ReadOnly)
        reader = QImageReader(stream, QByteArray(fmt.encode()))
        size = reader.size()
        if 0 < size.width() <= 2048 and 0 < size.height() <= 2048:
            return f"data:image/{fmt};base64," + value
    return ""


class PhoneThumbnails:
    def __init__(self, ui):
        self.ui = ui
        self.enabled = False
        self.cache = OrderedDict()
        self.waiting = OrderedDict()
        self.pending = {}

    def clear(self):
        self.cache.clear()
        self.waiting.clear()
        self.pending.clear()

    def get(self, index, revision):
        ui = self.ui
        if not ui.fileReady or revision != ui.fileRevision or not 0 <= index < len(ui.files):
            return ""
        item = ui.files[index]
        path = item["path"]
        if not path.startswith("/storage/") or (item["is_dir"] and not item.get("bucket")):
            return ""
        kind = ui.preview_kind(path.removesuffix("_temp"))
        if kind not in ("image", "video") and not item.get("bucket"):
            return ""
        key = (ui._active_device, path, item.get("file_id"), item.get("modified"), item.get("size"))
        if key in self.cache:
            self.cache.move_to_end(key)
            return self.cache[key]
        if self.enabled:
            if not any(p[0] == key and p[2] == revision for p in self.pending.values()):
                self.waiting[key] = (index, revision)
                self.tick()
        elif kind == "image":
            local = ui.transfer_queue.lookup(path)
            if local and Path(local).suffix.lower() in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
                return QUrl.fromLocalFile(str(local)).toString()
        return ""

    def tick(self):
        now = time.monotonic()
        self.pending = {s: p for s, p in self.pending.items() if p[-1] > now}
        while self.waiting and len(self.pending) < 3:
            key, (index, revision) = self.waiting.popitem(last=False)
            peer, path, file_id, _, _ = key
            if peer != self.ui._active_device or revision != self.ui.fileRevision or not self.enabled:
                continue
            session = uuid.uuid4().hex
            req = {"session": session, "path": path,
                   "file_id": file_id if file_id and re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", file_id) else "thum"}
            if self.ui.command("thumbnail " + json.dumps(req, separators=(",", ":"), ensure_ascii=False)):
                self.pending[session] = key, index, revision, now + 12
            else:
                self.waiting.clear()

    def handle(self, session, message):
        if message.get("api") != "linux.thumbnail":
            return False
        entry = self.pending.get(session)
        if not entry or str(message.get("deviceId") or "").casefold() != entry[0][0]:
            return True
        key, index, revision, deadline = self.pending.pop(session)
        if (self.enabled and self.ui._active_device == key[0] and self.ui.fileRevision == revision
                and time.monotonic() <= deadline):
            image = safe_image(message.get("image"))
            if image:
                self.cache[key] = image
                while len(self.cache) > 96 or sum(map(len, self.cache.values())) > 8 * 1024 * 1024:
                    self.cache.popitem(last=False)
                self.ui.thumbnailReady.emit(index, revision, image)
        self.tick()
        return True

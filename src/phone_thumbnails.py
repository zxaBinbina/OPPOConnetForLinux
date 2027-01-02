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

from native_backend import FILE_PAGE_SIZE, file_list_request, file_response_rows, normalize_file_response

# ColorOS serializes each byte as a JSON number. Limit the response independently
# of the 200-entry text listing and issue only one service bind at a time.
PREVIEW_COUNT = 8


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


def embedded_image(value):
    if isinstance(value, list):
        if (not 0 < len(value) <= 96 * 1024
                or not all(type(b) is int and -128 <= b <= 255 for b in value)):
            return ""
        value = base64.b64encode(bytes(b & 255 for b in value)).decode("ascii")
    return safe_image(value)


def _key(peer, item):
    path = item.get("cover") if item.get("bucket") else item["path"]
    return peer, path, item.get("file_id"), item.get("modified"), item.get("size"), item.get("mtime")


class InlineThumbnails:
    """Retrieve only visible thumbnail batches via the authenticated listing API."""
    def __init__(self, ui):
        self.ui = ui
        self.reset()

    def reset(self):
        self.source = None
        self.pages = {}
        self.requested = set()
        self.queue = OrderedDict()
        self.pending = None
        self.failures = 0

    def listed(self, rows, path, page):
        self.reset()
        ui = self.ui
        if ui.fileReady or not ui.managementReady or not ui.multiDevice or not ui._active_device:
            return
        self.source = (ui._active_device, ui._selection, path, ui.fileCategory, ui._album_key, ui.fileSort)
        offset = (page - 1) * FILE_PAGE_SIZE
        for i, row in enumerate(rows):
            self.pages[_key(ui._active_device, row)] = (offset + i) // PREVIEW_COUNT + 1

    def current(self):
        ui = self.ui
        return (self.source and ui.managementReady and not ui.fileReady and not ui.searchWord
                and self.source == (ui._active_device, ui._selection, ui.remotePath, ui.fileCategory,
                                    ui._album_key, ui.fileSort))

    def want(self, key, revision):
        page = self.pages.get(key)
        if page and self.current() and (revision, page) not in self.requested:
            self.queue[page] = revision
            self.tick()

    def tick(self):
        if self.pending:
            if self.pending[-1] > time.monotonic():
                return
            self.pending = None
            self.failures += 1
        ui = self.ui
        if (not self.queue or not self.current() or ui.loading or ui.fileBusy or ui.requests
                or ui._recent_session or self.failures >= 2):
            return
        while self.queue:
            page, revision = self.queue.popitem(last=False)
            if revision != ui.fileRevision:
                continue
            _, _, path, category, bucket, order = self.source
            try:
                request = file_list_request(ui.active_file_device(management=True), path, page, PREVIEW_COUNT,
                                            category=category, bucket=bucket, sort_order=order,
                                            source_package=ui.fileMetadata.source(category) if category >= 10000 else "")
            except ValueError:
                self.reset()
                return
            request["body"]["needThumbnail"] = True
            self.requested.add((revision, page))
            if ui.write_file_request(request):
                self.pending = request["sessionId"], request["api"], revision, page, time.monotonic() + 8
            else:
                self.queue.clear()
            break

    def handle(self, session, message, deliver):
        if not self.pending or self.pending[0] != session:
            return False
        _, api, revision, page, deadline = self.pending
        ui = self.ui
        if (message.get("api") != api
                or str(message.get("deviceId") or "").casefold() != ui._active_device):
            return True
        self.pending = None
        if not self.current() or revision != ui.fileRevision or time.monotonic() > deadline:
            return True
        try:
            if ui.active_file_device(management=True).casefold() != ui._active_device:
                return True
            raw = file_response_rows(message)
            if len(raw) > PREVIEW_COUNT:
                raise ValueError()
            rows = normalize_file_response(message, ui.remotePath, recycle_bin=ui.fileCategory == 1001)
            indices = {_key(ui._active_device, item): i for i, item in enumerate(ui.files)}
            for item, data in zip(rows, raw):
                key = _key(ui._active_device, item)
                if self.pages.get(key) != page or key not in indices:
                    continue
                image = embedded_image(data.get("thumbnailData"))
                if image:
                    deliver(key, indices[key], revision, image)
        except ValueError:
            self.failures += 1
        self.tick()
        return True


class PhoneThumbnails:
    def __init__(self, ui):
        self.ui = ui
        self.enabled = False
        self.inline = InlineThumbnails(ui)
        self.cache = OrderedDict()
        self.waiting = OrderedDict()
        self.pending = {}

    def clear(self):
        self.inline.reset()
        self.cache.clear()
        self.waiting.clear()
        self.pending.clear()

    def listed(self, rows, path, page):
        self.inline.listed(rows, path, page)

    def get(self, index, revision):
        ui = self.ui
        if not ui.managementReady or revision != ui.fileRevision or not 0 <= index < len(ui.files):
            return ""
        item = ui.files[index]
        path = item.get("cover", "") if item.get("bucket") else item["path"]
        if not path.startswith("/storage/") or (item["is_dir"] and not item.get("bucket")):
            return ""
        kind = ui.preview_kind(path.removesuffix("_temp"))
        if kind not in ("image", "video"):
            return ""
        key = _key(ui._active_device, item)
        if key in self.cache:
            self.cache.move_to_end(key)
            return self.cache[key]
        if not ui.fileReady:
            self.inline.want(key, revision)
        elif self.enabled:
            if not any(p[0] == key and p[2] == revision for p in self.pending.values()):
                self.waiting[key] = (index, revision)
                self.tick()
        elif kind == "image":
            local = ui.transfer_queue.lookup(path)
            if local and Path(local).suffix.lower() in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
                return QUrl.fromLocalFile(str(local)).toString()
        return ""

    def tick(self):
        self.inline.tick()
        now = time.monotonic()
        self.pending = {s: p for s, p in self.pending.items() if p[-1] > now}
        while self.waiting and len(self.pending) < 3:
            key, (index, revision) = self.waiting.popitem(last=False)
            peer, path, file_id = key[:3]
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
        if self.inline.handle(session, message, self._deliver):
            return True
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
                self._deliver(key, index, revision, image)
        self.tick()
        return True

    def _deliver(self, key, index, revision, image):
        self.cache[key] = image
        while len(self.cache) > 96 or sum(map(len, self.cache.values())) > 8 * 1024 * 1024:
            self.cache.popitem(last=False)
        self.ui.thumbnailReady.emit(index, revision, image)

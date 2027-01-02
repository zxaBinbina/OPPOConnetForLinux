"""Request small, in-memory thumbnails only for displayed cloud note rows."""
import base64
from collections import OrderedDict
from http.client import HTTPException
import json
import re
import threading
from urllib.parse import urlencode
from urllib.request import build_opener, ProxyHandler, Request

from PySide6.QtCore import QByteArray, QBuffer, QIODevice, QObject, Qt, Signal, Slot
from PySide6.QtGui import QImageReader

from note_cards import resource_path
from note_downloads import HOST, NoRedirect, headers


def _value(item, default):
    if isinstance(item, str) and len(item) <= 256 * 1024:
        try:
            item = json.loads(item)
        except (ValueError, RecursionError):
            pass
    return item if isinstance(item, type(default)) else default


def source_for(note):
    """Exclude recording art and related contact/calendar images."""
    if not isinstance(note, dict) or not isinstance(note.get("attachments"), list):
        return
    skip = set()

    def exclude(value):
        for item in value if isinstance(value, list) else [value]:
            if type(item) in (str, int) and item:
                skip.add(str(item))

    for extra in _value(note.get("attachmentExtra"), []):
        if isinstance(extra, dict) and str(extra.get("fileMediaType")) not in ("0", "13"):
            exclude(_value(extra.get("fileMetaData"), {}).get("relatedId"))
    exclude(_value(note.get("speechLog"), {}).get("audioPicId"))
    speech = _value(_value(note.get("extra"), {}).get("speechLogExtra"), {})
    group = _value(speech.get("entityGroup"), {})
    for key in ("contact", "schedule"):
        for item in _value(group.get(key), []):
            if isinstance(item, dict):
                exclude(item.get("picId"))
    fallback = None
    for item in note["attachments"]:
        if not isinstance(item, dict) or str(item.get("id")) in skip:
            continue
        try:
            resource = resource_path(item.get("url"))
        except ValueError:
            continue
        kind = " ".join(v for key in ("type", "attachmentTypeStr", "mimeType", "fileType")
                        if isinstance((v := item.get(key)), str)).lower()
        name = str(item.get("fileName") or "").lower()
        media = str(item.get("fileMediaType", item.get("mediaType", "")))
        art = (media == "13" or re.search("doodle|ink|sketch|handwrite|graffiti|svg|mixture", kind)
               or name.endswith(".svg") or resource.lower().endswith(".svg"))
        desc = resource, "png" if art else "jpg"
        if art or "image" in kind or re.search(r"\.(?:jpe?g|png|webp|heic|gif)$", name or resource.lower()):
            return desc
        if media == "0" and fallback is None:
            fallback = desc
    return fallback


def _image(data):
    if not data or len(data) > 256 * 1024:
        return ""
    fmt = b"png" if data.startswith(b"\x89PNG\r\n\x1a\n") else b"jpeg" if data.startswith(b"\xff\xd8\xff") else None
    if not fmt:
        return ""
    buffer = QBuffer()
    buffer.setData(data)
    buffer.open(QIODevice.ReadOnly)
    reader = QImageReader(buffer, QByteArray(fmt))
    reader.setAutoDetectImageFormat(False)
    size = reader.size()
    if not (0 < size.width() <= 1024 and 0 < size.height() <= 1024):
        return ""
    image = reader.read()
    if image.isNull():
        return ""
    output = QBuffer()
    output.open(QIODevice.WriteOnly)
    reduced = image.scaled(64, 64, Qt.KeepAspectRatio, Qt.SmoothTransformation)
    if reduced.save(output, "PNG") and output.size() <= 32768:
        return "data:image/png;base64," + base64.b64encode(bytes(output.data())).decode("ascii")
    return ""


def fetch(session, source):
    path, fmt = source
    query = urlencode({"x-kit-process": f"image/resize,w_40,h_40/quality,Q_50/format,{fmt}"})
    request = Request(HOST + "file-thumbnail/" + path + "?" + query, headers=headers(session))
    with build_opener(ProxyHandler({}), NoRedirect).open(request, timeout=12) as response:
        if response.status != 200 or response.headers.get("code"):
            return ""
        return _image(response.read(256 * 1024 + 1))


class NoteThumbnails(QObject):
    ready = Signal(int, int, str)
    _received = Signal(object, object, str)

    def __init__(self, search):
        super().__init__(search)
        self.search = search
        self._received.connect(self._finish)
        self.pending = None
        self.clear()

    def clear(self):
        self.wanted = OrderedDict()
        self.cache = OrderedDict()
        self._epoch = object()
        self.failures = 0

    @Slot(int, int, result=str)
    def want(self, revision, index):
        s = self.search
        if (s.revision != revision or s._kind != "notes" or not s._account or
                not 0 <= index < len(s._records)):
            return ""
        if index in self.cache:
            self.cache.move_to_end(index)
            return self.cache[index]
        if self.failures >= 3 or self.pending == (self._epoch, index):
            return ""
        source = source_for(s._records[index].get("note"))
        if source:
            self.wanted[index] = source
            if len(self.wanted) > 24:
                self.wanted.popitem(last=False)
            self._pump()
        return ""

    def _pump(self):
        s = self.search
        if self.pending or not self.wanted or self.failures >= 3:
            return
        store = s.ui.account_store
        session = store.load_session()
        if store.is_expired(session) or session["token"] != s._account:
            self.clear()
            return
        index, source = self.wanted.popitem(last=False)
        epoch = self._epoch
        self.pending = epoch, index

        def run():
            url = ""
            try:
                url = fetch(session, source)
            except (OSError, ValueError, TypeError, AttributeError, KeyError, HTTPException):
                pass
            try:
                self._received.emit(epoch, index, url)
            except RuntimeError:
                pass

        threading.Thread(target=run, name="cloud-note-thumbnail", daemon=True).start()

    @Slot(object, object, str)
    def _finish(self, epoch, index, url):
        if self.pending != (epoch, index):
            return
        self.pending = None
        s = self.search
        if epoch is self._epoch and s.check_account(s.ui.account_store.load_session()):
            self.cache[index] = url
            if len(self.cache) > 96:
                self.cache.popitem(last=False)
            self.failures = 0 if url else self.failures + 1
            if url:
                self.ready.emit(s.revision, index, url)
        self._pump()

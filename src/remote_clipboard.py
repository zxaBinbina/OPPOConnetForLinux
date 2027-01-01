"""Text-only clipboard for one authorized remote desktop (desktop group 07)."""
from collections import deque
import fcntl
import os
import select
import secrets
import shutil
import struct
import subprocess
import time

from remote_protocol import DesktopMessage

UNICODE_TEXT = 13
MAX_TEXT = 256 * 1024
CHUNK = 65536


def _message(kind, *words, extra=b""):
    return DesktopMessage(7, kind, struct.pack(f"<{len(words)}I", *words) + extra)


def _formats(message):
    # The native type/request structs include one DWORD after the format
    # array. Version 2 type announcements also carry one uint64 per format.
    body = message.body
    if len(body) < 8:
        return ()
    count, = struct.unpack_from("<I", body)
    if not 1 <= count <= 64 or len(body) != 8 + count * (12 if message.kind == 11 else 4):
        return ()
    return struct.unpack_from(f"<{count}I", body, 4)


class TextClipboard:
    """All protocol state belongs to a single uninterrupted control interval."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.version = 1
        self.sequence = 0
        self.reset()

    def reset(self):
        self.enabled = False
        self.interval = ""
        self.outgoing = deque()
        self.previous = self.offered = self.to_write = None
        self.expiry = 0
        self._finish_request()

    def _finish_request(self):
        self.request = None
        self.deadline = 0
        self.fragment = None
        self.partial = bytearray()

    def observe(self, text):
        """Seed once without offering the clipboard that predates consent."""
        if text is None:
            self.reset()
            return
        if not self.enabled:
            self.enabled = True
            self.interval = secrets.token_hex(12)
            self.outgoing.append(_message(4, 2, 0))
            self.previous = text
            return
        if text == self.previous or self.to_write is not None:
            return
        self.previous, self.offered = text, None
        self._finish_request()
        self.outgoing.clear()
        if not text or "\0" in text:
            return
        data = (text + "\0").encode("utf-16-le")
        if len(data) <= MAX_TEXT:
            self.offered = data
            self.expiry = self.clock() + 15
            # A zero digest is the native sender's value for a cache miss.
            self.outgoing.append(_message(11 if self.version == 2 else 1, 1, UNICODE_TEXT, 0,
                                          extra=bytes(8 if self.version == 2 else 0)))

    def receive(self, message):
        if not self.enabled or message.group != 7 or len(self.outgoing) >= 8:
            return
        kind, body = message.kind, message.body
        if kind in (4, 5) and len(body) in (4, 8):
            version, flags = struct.unpack("<II", body.ljust(8, b"\0"))
            self.version = 2 if version >= 2 else 1
            if kind == 4:
                self.outgoing.append(_message(5, 2, flags))
        elif kind in (1, 11):
            formats = _formats(message)
            self._finish_request()
            if UNICODE_TEXT in formats or kind == 1 and 1 in formats:
                fmt = UNICODE_TEXT if UNICODE_TEXT in formats else 1
                self.request = (kind + 2, fmt)
                self.deadline = self.clock() + 10
                self.outgoing.append(_message(kind + 1, 1, fmt, 0))
        elif kind in (2, 12) and self.offered and self.clock() < self.expiry:
            if UNICODE_TEXT not in _formats(message):
                return
            data, self.offered = self.offered, None
            if kind == 2:
                self.outgoing.append(_message(3, UNICODE_TEXT, len(data), extra=data + bytes(4)))
            else:
                self.sequence = (self.sequence + 1) & 0xFFFFFFFF
                for start in range(0, len(data), CHUNK):
                    part = data[start:start + CHUNK]
                    self.outgoing.append(_message(13, UNICODE_TEXT, len(part), self.sequence,
                                                  len(data), start, start + len(part), extra=part + bytes(4)))
        elif kind in (3, 13) and self.request and self.clock() < self.deadline:
            self._data(kind, body)

    def _data(self, kind, body):
        header = 24 if kind == 13 else 8
        if len(body) < header + 4:
            self._finish_request()
            return
        fmt, size = struct.unpack_from("<II", body)
        if ((kind, fmt) != self.request or len(body) != header + size + 4
                or not 0 < size <= (CHUNK if kind == 13 else MAX_TEXT)):
            self._finish_request()
            return
        if kind == 13:
            seq, total, start, end = struct.unpack_from("<IIII", body, 8)
            if (not start + size == end <= total <= MAX_TEXT or start != len(self.partial)
                    or self.fragment not in (None, (seq, total))):
                self._finish_request()
                return
            self.fragment = seq, total
            self.partial.extend(body[header:-4])
            if end < total:
                return
            data = self.partial
        else:
            data = body[header:-4]
        self._finish_request()
        try:
            text = data.decode("utf-16-le" if fmt == UNICODE_TEXT else "utf-8").removesuffix("\0")
        except UnicodeError:
            return
        if text and "\0" not in text and text != self.previous:
            self.offered = None
            self.to_write = text
            self.outgoing.clear()

    def pop(self):
        now = self.clock()
        if self.request and now >= self.deadline:
            self._finish_request()
        if now >= self.expiry:
            self.offered = None
        while self.outgoing:
            item = self.outgoing.popleft()
            if item.kind in (1, 3, 11, 13) and now >= self.expiry:
                continue
            if item.kind in (2, 12) and self.request is None:
                continue
            return item
        return None


class LinuxClipboard:
    """One clipboard owner at a time, shared with the native OAF watcher."""

    def __init__(self, runtime):
        self.path = runtime / "remote-clipboard.lock"
        self.fd = None
        if os.environ.get("WAYLAND_DISPLAY"):
            self.reader = ["wl-paste", "--no-newline", "--type", "text"]
            self.formats = ["wl-paste", "--list-types"]
            self.writer = ["wl-copy", "--type", "text/plain;charset=utf-8"]
        else:
            self.reader = ["xclip", "-selection", "clipboard", "-o", "-t", "UTF8_STRING"]
            self.formats = ["xclip", "-selection", "clipboard", "-o", "-t", "TARGETS"]
            self.writer = ["xclip", "-selection", "clipboard", "-i", "-t", "UTF8_STRING"]

    def acquire(self):
        if not (shutil.which(self.reader[0]) and shutil.which(self.writer[0])):
            return False
        try:
            self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.utime(self.fd)
            return True
        except OSError:
            self.close()
            return False

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def read(self):
        # Dolphin publishes file selections as text as well as URLs. Never
        # disclose those paths or image fallbacks over the automatic text link.
        formats = self._read(self.formats, 16384)
        if formats is None:
            return None
        types = formats.lower().splitlines()
        if not types or any(t.startswith(("image/", "text/uri-list", "application/x-kde-cutselection",
                                          "x-special/gnome-copied-files")) for t in types):
            return ""
        value = self._read(self.reader, MAX_TEXT)
        if value and self._read(self.formats, 16384) != formats:
            return None  # Selection changed between the MIME and data requests.
        return value

    @staticmethod
    def _read(command, limit):
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              stdin=subprocess.DEVNULL) as process:
            try:
                data = bytearray()
                until = time.monotonic() + .6
                while len(data) <= limit:
                    remaining = until - time.monotonic()
                    if remaining <= 0 or not select.select([process.stdout], [], [], remaining)[0]:
                        return None
                    block = os.read(process.stdout.fileno(), 16384)
                    if not block:
                        if process.wait(timeout=.1):
                            return ""
                        return data.decode("utf-8")
                    data.extend(block)
                return ""
            finally:
                if process.poll() is None:
                    process.kill()

    def write(self, text):
        subprocess.run(self.writer, input=text.encode("utf-8"), stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, check=True, timeout=.8)

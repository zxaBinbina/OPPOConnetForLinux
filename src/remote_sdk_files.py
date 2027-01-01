"""Receive phone-selected files on a bound SDK file-transfer business."""

from collections import deque
from dataclasses import dataclass
import fcntl
import hashlib
import os
from pathlib import Path
import re
import secrets
import stat
import struct
import time
from typing import BinaryIO

from remote_protocol import DesktopMessage, DesktopStream, ProtocolError

MAX_FILE_SIZE = 20 * 1024**3
MAX_CHUNK = 128 * 1024
MAX_THUMBNAIL = 8 * 1024**2
HASH_BLOCK = 1024 * 1024


def file_identity(st):
    if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_FILE_SIZE:
        raise ValueError("文件类型或大小不受支持")
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]


@dataclass
class IncomingFile:
    sender_id: int
    name: str
    size: int
    temporary: str | None = None
    file: BinaryIO | None = None
    received: int = 0
    fingerprint: bytes = b""
    digest: object = None
    rehash: int = 0


def _wire(kind, body):
    return DesktopMessage(1, kind, struct.pack('<I', 4 + len(body)) + body).encode()


def _response(sender_id, local_id=0, accepted=False, offset=0):
    return _wire(1, struct.pack('<IIHHQ', sender_id, local_id, 1, int(accepted), offset))


class RemoteFileReceiver:
    def __init__(self, directory: Path, *, allowed, sender=None, resume_owner=""):
        self.directory = directory
        self.allowed = allowed
        self.sender = sender
        self.resume_owner = resume_owner
        self.stream = DesktopStream()
        self.incoming = {}
        self.dir_fd = None
        self.next_id = 1
        self.completed = 0
        self.task = self.finished = self.committed = 0
        self.progress = {}
        self.saved = []
        self.cancel_notice = None
        self.cancel_frames = deque()
        self.cancelled = deque(maxlen=32)

    def begin(self, task, count, size):
        """Track Android's 3001 batch independently of our outgoing files."""
        if self.progress.get("busy") and self.task == task:
            return True
        if any(item.file is not None for item in self.incoming.values()):
            return False
        self.task, self.finished, self.committed = task, 0, 0
        self.saved.clear()
        self.cancel_notice = None
        self.progress = dict(token=secrets.token_hex(12), state="receiving", busy=True,
                             count=count, size=size, bytes=0)
        return True

    def status(self):
        status = dict(self.progress)
        if status.get("busy"):
            files = [item for item in self.incoming.values() if item.file is not None]
            status["bytes"] = self.committed + sum(item.received for item in files)
            if any(item.rehash for item in files):
                status["state"] = "checking"
        return status

    def clipboard_files(self, token):
        """Local UI only. Never include paths in the shared status snapshot."""
        if (not token or token != self.progress.get("token") or self.progress.get("state") != "done"
                or not 1 <= len(self.saved) == self.progress.get("count") <= 64 or not self.allowed()):
            raise ValueError("接收记录不可用")
        return [{"path": str(self.directory / name), "identity": identity} for name, identity in self.saved]

    def cancel(self, token, *, notify=True, state="cancelled"):
        if not token or not self.progress.get("busy") or token != self.progress["token"]:
            return False
        self.progress = dict(self.status(), state=state, busy=False)
        if notify and self.task:
            self.cancel_notice = self.task
        for local_id, item in list(self.incoming.items()):
            if notify:
                self.cancel_frames.append(_wire(4, struct.pack("<IHH", item.sender_id, 1, 0)))
            # Already queued chunks can arrive after the local cancel. Suppress
            # only these exact pairs without tearing down either SDK business.
            self.cancelled.append((local_id, item.sender_id))
            del self.incoming[local_id]
            self._discard(item)
        return True

    def _open_directory(self):
        if self.dir_fd is None:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.dir_fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            with os.scandir(self.dir_fd) as entries:
                for entry in entries:
                    if re.fullmatch(r"\.oppo-partial-[0-9a-f]{64}\.part", entry.name):
                        try:
                            st = entry.stat(follow_symlinks=False)
                            if (stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid()
                                    and st.st_nlink == 1 and not st.st_mode & 0o077
                                    and time.time() - st.st_mtime > 86400):
                                fd = os.open(entry.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                                             dir_fd=self.dir_fd)
                                try:
                                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                                    current = os.fstat(fd)
                                    if os.path.samestat(st, current) and st.st_mtime_ns == current.st_mtime_ns:
                                        self._unlink_owned(fd, entry.name)
                                finally:
                                    os.close(fd)
                        except OSError:
                            pass

    def _create_file(self, sender_id, name, size, fingerprint):
        self._open_directory()
        disk = os.fstatvfs(self.dir_fd)
        reserved = sum(item.size - item.received for item in self.incoming.values() if item.file is not None)
        temporary = '.oppo-' + secrets.token_hex(16) + '.part'
        resumable = self.resume_owner and re.fullmatch(b"[0-9a-fA-F]{32}", fingerprint)
        if resumable:
            key = "\0".join((self.resume_owner, name, str(size), fingerprint.decode("ascii")))
            temporary = ".oppo-partial-" + hashlib.sha256(key.encode()).hexdigest() + ".part"
            if any(item.temporary == temporary for item in self.incoming.values()):
                raise OSError("duplicate transfer")
        try:
            fd = os.open(temporary, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
                         dir_fd=self.dir_fd)
        except FileExistsError:
            if not resumable:
                raise
            fd = os.open(temporary, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.dir_fd)
        source = os.fdopen(fd, "r+b")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            st = os.fstat(fd)
            if (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != os.getuid()
                    or st.st_mode & 0o077 or st.st_size > size):
                raise OSError("unsafe partial file")
            if disk.f_bavail * disk.f_frsize < reserved + size - st.st_size:
                if not st.st_size:
                    self._unlink_owned(fd, temporary)
                raise OSError('insufficient file transfer space')
            digest = hashlib.md5(usedforsecurity=False) if resumable else None
            return IncomingFile(sender_id, name, size, temporary, source, st.st_size,
                                fingerprint.lower() if digest else b"", digest, st.st_size if digest else 0)
        except BaseException:
            source.close()
            raise

    def _unlink_owned(self, fd, temporary):
        try:
            named = os.stat(temporary, dir_fd=self.dir_fd, follow_symlinks=False)
            if os.path.samestat(os.fstat(fd), named):
                os.unlink(temporary, dir_fd=self.dir_fd)
        except FileNotFoundError:
            pass

    def _discard(self, item):
        if item.file is None:
            return
        try:
            self._unlink_owned(item.file.fileno(), item.temporary)
        finally:
            source, item.file = item.file, None
            source.close()

    def _finish(self, item):
        if item.file is None:
            return
        if item.digest and item.digest.hexdigest().encode("ascii") != item.fingerprint:
            raise OSError("file checksum mismatch")
        item.file.flush()
        os.fsync(item.file.fileno())
        current = os.fstat(item.file.fileno())
        named = os.stat(item.temporary, dir_fd=self.dir_fd, follow_symlinks=False)
        if current.st_size != item.size or current.st_nlink != 1 or not os.path.samestat(current, named):
            raise OSError("partial file changed")
        stem, suffix = os.path.splitext(item.name)
        for index in range(1000):
            name = item.name if index == 0 else f'{stem} ({index}){suffix}'
            try:
                os.link(item.temporary, name, src_dir_fd=self.dir_fd, dst_dir_fd=self.dir_fd,
                        follow_symlinks=False)
            except FileExistsError:
                continue
            self._discard(item)
            if self.progress["count"] <= 64 and len(self.saved) < 64:
                try:
                    saved = os.stat(name, dir_fd=self.dir_fd, follow_symlinks=False)
                    if os.path.samestat(saved, current):
                        self.saved.append((name, file_identity(saved)))
                except (OSError, ValueError):
                    pass  # A moved download is complete but cannot be copied.
            self.completed += 1
            self.committed += item.size
            self.finished += 1
            if self.finished >= self.progress["count"]:
                self.progress.update(state="done", bytes=self.committed, size=self.committed, busy=False)
            return
        raise OSError('no free name for received file')

    def _request(self, body):
        if not 56 < len(body) <= 4152:
            raise ProtocolError('invalid file-transfer request length')
        sender_id, version, mode = struct.unpack_from('<IHH', body, 4)
        size, = struct.unpack_from('<Q', body, 16)
        if (not self.allowed() or version != 1 or mode not in (0, 1) or not sender_id
                or len(self.cancel_frames) >= 32
                or self.task and self.progress.get("state") in ("cancelled", "failed", "interrupted")
                or size > (MAX_FILE_SIZE if mode else MAX_THUMBNAIL)
                or len(self.incoming) >= 8 or any(item.sender_id == sender_id for item in self.incoming.values())):
            return _response(sender_id)
        try:
            name = body[56:].rstrip(b'\0').decode('utf-8').replace('\\', '/').rsplit('/', 1)[-1]
        except UnicodeError:
            return _response(sender_id)
        if (not name or name in ('.', '..') or name.startswith('.oppo-') or len(name.encode()) > 240
                or any(ord(char) < 32 or ord(char) == 127 for char in name)):
            return _response(sender_id)
        if mode:
            if not self.progress.get("busy"):
                # Older desktop sessions may offer a file without DataTrans.
                self.begin(0, 1, size)
            elif not self.task:
                self.progress["count"] += 1
                self.progress["size"] += size
        try:
            # Android sends the preview in mode 0 before offering the selected
            # files in mode 1. Acknowledge preview bytes without publishing them.
            item = self._create_file(sender_id, name, size, body[24:56]) if mode else IncomingFile(sender_id, name, size)
        except OSError:
            if mode:
                self.cancel(self.progress["token"], notify=False, state="failed")
            return _response(sender_id)
        local_id = self.next_id
        self.next_id += 1
        self.incoming[local_id] = item
        if item.rehash > HASH_BLOCK:
            return None
        return self._accept(local_id, item)

    def _accept(self, local_id, item):
        # Recheck at most 1 MiB per SDK iteration, even with a multi-GiB
        # partial file. Do not acknowledge its offset before validation.
        try:
            if not self.allowed():
                raise OSError("file authorization expired")
            if item.rehash:
                block = item.file.read(min(item.rehash, HASH_BLOCK))
                if not block:
                    raise OSError("truncated partial file")
                item.digest.update(block)
                item.rehash -= len(block)
                if item.rehash:
                    return None
            if item.size == item.received:
                self._finish(item)
                self.incoming.pop(local_id, None)
        except OSError:
            self.incoming.pop(local_id, None)
            self._discard(item)
            if item.temporary:
                self.cancel(self.progress["token"], notify=False, state="failed")
            return _response(item.sender_id)
        return _response(item.sender_id, local_id, accepted=True, offset=item.received)

    def resume_pending(self):
        if self.cancel_frames:
            return self.cancel_frames.popleft()
        for local_id, item in self.incoming.items():
            if item.rehash:
                return self._accept(local_id, item)
        return None

    def _data(self, body):
        if not 16 < len(body) <= 16 + MAX_CHUNK:
            raise ProtocolError('invalid file-transfer chunk size')
        local_id, sender_id = struct.unpack_from('<II', body, 4)
        if (local_id, sender_id) in self.cancelled:
            return None
        item = self.incoming.get(local_id)
        if item is None or item.rehash or item.sender_id != sender_id:
            raise ProtocolError('file data does not match an accepted transfer')
        data = body[16:]
        if not self.allowed() or item.received + len(data) > item.size:
            raise ProtocolError('file data exceeds its accepted transfer')
        try:
            if item.file is not None:
                item.file.write(data)
                if item.digest:
                    item.digest.update(data)
            item.received += len(data)
            if item.received == item.size:
                self._finish(item)
                del self.incoming[local_id]
        except OSError as error:
            self.incoming.pop(local_id, None)
            self._discard(item)
            if item.temporary:
                self.cancel(self.progress["token"], notify=False, state="failed")
            raise ProtocolError('could not save remote file') from error
        return _wire(3, struct.pack('<IHHIQ', sender_id, 1, 0, 0, item.received))

    def feed(self, data):
        for message in self.stream.feed(data):
            if message.group != 1 or len(message.body) < 12 or int.from_bytes(message.body[:4], 'little') != len(message.body):
                raise ProtocolError('invalid file-transfer frame')
            if message.kind == 0:
                response = self._request(message.body)
                if response is not None:
                    yield response
            elif message.kind == 2:
                response = self._data(message.body)
                if response is not None:
                    yield response
            elif self.sender and message.kind in (1, 3):
                self.sender.receive(message.kind, message.body)
            elif message.kind == 4 and len(message.body) == 12:
                local_id = int.from_bytes(message.body[4:8], 'little')
                item = self.incoming.pop(local_id, None)
                if item is not None:
                    self.cancelled.append((local_id, item.sender_id))
                    self._discard(item)
                    if item.temporary and not any(i.file is not None for i in self.incoming.values()):
                        self.progress.update(state="cancelled", busy=False)
                elif self.sender:
                    self.sender.receive(4, message.body)
            else:
                raise ProtocolError('unsupported inbound file-transfer frame')

    def close(self):
        if self.sender is not None:
            self.sender.close()
        if self.dir_fd is not None:
            try:
                for item in self.incoming.values():
                    try:
                        if item.fingerprint and 0 < item.received < item.size:
                            item.file.close()
                        else:
                            self._discard(item)
                    except OSError:
                        continue
            finally:
                self.incoming.clear()
                os.close(self.dir_fd)
                self.dir_fd = None
        self.stream = DesktopStream()
        self.incoming.clear()
        self.cancel_frames.clear()
        self.cancelled.clear()
        self.cancel_notice = None
        self.progress.clear()
        self.saved.clear()
        self.task = 0

"""Receive phone-selected files on a bound SDK file-transfer business."""

from dataclasses import dataclass
import os
from pathlib import Path
import secrets
import struct
from typing import BinaryIO

from remote_protocol import DesktopMessage, DesktopStream, ProtocolError

MAX_FILE_SIZE = 20 * 1024**3
MAX_CHUNK = 128 * 1024
MAX_THUMBNAIL = 8 * 1024**2


@dataclass
class IncomingFile:
    sender_id: int
    name: str
    size: int
    temporary: str | None = None
    file: BinaryIO | None = None
    received: int = 0


def _wire(kind, body):
    return DesktopMessage(1, kind, struct.pack('<I', 4 + len(body)) + body).encode()


def _response(sender_id, local_id=0, accepted=False):
    return _wire(1, struct.pack('<IIHHQ', sender_id, local_id, 1, int(accepted), 0))


class RemoteFileReceiver:
    def __init__(self, directory: Path, *, allowed):
        self.directory = directory
        self.allowed = allowed
        self.stream = DesktopStream()
        self.incoming = {}
        self.dir_fd = None
        self.next_id = 1
        self.completed = 0

    def _open_directory(self):
        if self.dir_fd is None:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.dir_fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)

    def _create_file(self, sender_id, name, size):
        self._open_directory()
        disk = os.fstatvfs(self.dir_fd)
        reserved = sum(item.size - item.received for item in self.incoming.values() if item.file is not None)
        if disk.f_bavail * disk.f_frsize < reserved + size:
            raise OSError('insufficient file transfer space')
        temporary = '.oppo-' + secrets.token_hex(16) + '.part'
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
                     dir_fd=self.dir_fd)
        return IncomingFile(sender_id, name, size, temporary, os.fdopen(fd, 'wb'))

    def _discard(self, item):
        if item.file is None:
            return
        try:
            item.file.close()
        finally:
            os.unlink(item.temporary, dir_fd=self.dir_fd)

    def _finish(self, item):
        if item.file is None:
            return
        item.file.flush()
        os.fsync(item.file.fileno())
        stem, suffix = os.path.splitext(item.name)
        for index in range(1000):
            name = item.name if index == 0 else f'{stem} ({index}){suffix}'
            try:
                os.link(item.temporary, name, src_dir_fd=self.dir_fd, dst_dir_fd=self.dir_fd,
                        follow_symlinks=False)
            except FileExistsError:
                continue
            self._discard(item)
            self.completed += 1
            return
        raise OSError('no free name for received file')

    def _request(self, body):
        if not 56 < len(body) <= 4152:
            raise ProtocolError('invalid file-transfer request length')
        sender_id, version, mode = struct.unpack_from('<IHH', body, 4)
        size, = struct.unpack_from('<Q', body, 16)
        if (not self.allowed() or version != 1 or mode not in (0, 1) or not sender_id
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
        try:
            # Android sends the preview in mode 0 before offering the selected
            # files in mode 1. Acknowledge preview bytes without publishing them.
            item = self._create_file(sender_id, name, size) if mode else IncomingFile(sender_id, name, size)
        except OSError:
            return _response(sender_id)
        local_id = self.next_id
        self.next_id += 1
        self.incoming[local_id] = item
        if size == 0:
            try:
                self._finish(item)
            except OSError:
                self._discard(item)
                return _response(sender_id)
            finally:
                self.incoming.pop(local_id, None)
        return _response(sender_id, local_id, accepted=True)

    def _data(self, body):
        if not 16 < len(body) <= 16 + MAX_CHUNK:
            raise ProtocolError('invalid file-transfer chunk size')
        local_id, sender_id = struct.unpack_from('<II', body, 4)
        item = self.incoming.get(local_id)
        if item is None or item.sender_id != sender_id:
            raise ProtocolError('file data does not match an accepted transfer')
        data = body[16:]
        if not self.allowed() or item.received + len(data) > item.size:
            raise ProtocolError('file data exceeds its accepted transfer')
        try:
            if item.file is not None:
                item.file.write(data)
            item.received += len(data)
            if item.received == item.size:
                self._finish(item)
                del self.incoming[local_id]
        except OSError as error:
            raise ProtocolError('could not save remote file') from error
        return _wire(3, struct.pack('<IHHIQ', sender_id, 1, 0, 0, item.received))

    def feed(self, data):
        for message in self.stream.feed(data):
            if message.group != 1 or len(message.body) < 12 or int.from_bytes(message.body[:4], 'little') != len(message.body):
                raise ProtocolError('invalid file-transfer frame')
            if message.kind == 0:
                yield self._request(message.body)
            elif message.kind == 2:
                yield self._data(message.body)
            elif message.kind == 4 and len(message.body) == 12:
                item = self.incoming.pop(int.from_bytes(message.body[4:8], 'little'), None)
                if item is not None:
                    self._discard(item)
            else:
                raise ProtocolError('unsupported inbound file-transfer frame')

    def close(self):
        if self.dir_fd is not None:
            try:
                for item in self.incoming.values():
                    try:
                        self._discard(item)
                    except OSError:
                        continue
            finally:
                self.incoming.clear()
                os.close(self.dir_fd)
                self.dir_fd = None
        self.stream = DesktopStream()

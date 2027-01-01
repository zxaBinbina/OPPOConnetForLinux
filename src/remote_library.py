"""Read-only remote file browser for an explicitly selected Linux directory.

Cloud commands 4001–4004 see virtual paths, never local mount points. Every
component is opened relative to a pinned directory descriptor without following
links. The same resolver is used for listing, previews and file transfer.
"""
import base64
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
import io
import os
from pathlib import Path
import stat
import time

from native_backend import PROJECT_ROOT, private_directories
from remote_protocol import ProtocolError

BROWSE_COMMANDS = frozenset(("4001", "4002", "4003", "4004"))
ROOT = "/Shared"
MAX_ITEMS = 500
MAX_SCAN = 10000
MAX_IMAGE = 32 * 1024 * 1024
MAX_IMAGE_PIXELS = 24_000_000
MAX_REPLY_BYTES = 800 * 1024
DIR_FLAGS = os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_RDONLY


def _component(name):
    return (isinstance(name, str) and name and not name.startswith(".")
            and not any(c in name for c in ("/", "\\"))
            and all(c.isprintable() and not 0xD800 <= ord(c) <= 0xDFFF for c in name)
            and len(os.fsencode(name)) <= 240)


def _number(value, default, limit):
    if value is None:
        return default
    if type(value) is not int or value < 0:
        raise ValueError("invalid pagination or image dimensions")
    return min(value, limit)


def _parts(path):
    if not isinstance(path, str) or len(path) > 4096 or not (path == ROOT or path.startswith(ROOT + "/")):
        raise ValueError("outside shared directory")
    parts = path.split("/")[2:]
    if len(parts) > 48 or not all(_component(p) for p in parts):
        raise ValueError("invalid shared path")
    return parts


def directory_path(value):
    if not isinstance(value, str) or not value or not os.path.isabs(value):
        raise ValueError("请先选择共享文件夹")
    path = Path(value)
    if (path.anchor != "/" or path == Path.home() or path in Path.home().parents or ".." in path.parts
            or any(part.startswith(".") for part in path.parts)
            or path.parts[1] in ("proc", "sys", "dev", "boot", "etc", "root", "usr", "bin", "sbin", "lib", "lib64")
            or path in (Path("/home"), Path("/tmp"), Path("/var"), Path("/run"))):
        raise ValueError("请选择单独的普通文件夹，不能共享主目录或系统目录")
    # Refuse both directions of overlap before opening any component. Otherwise
    # selecting a parent such as the project tree also shares private state.
    for reserved in (*private_directories(), PROJECT_ROOT / "work/native-config"):
        private = Path(os.path.abspath(reserved))
        if path.is_relative_to(private) or private.is_relative_to(path):
            raise ValueError("共享文件夹不能包含互联配置、运行目录或其中的文件")
    return path


class RemoteLibrary:
    def __init__(self, selection, *, identity=None):
        path = directory_path(selection)
        fd = os.open("/", DIR_FLAGS)
        try:
            for part in path.parts[1:]:
                new_fd = os.open(part, DIR_FLAGS, dir_fd=fd)
                os.close(fd)
                fd = new_fd
            info = os.fstat(fd)
            self.device = info.st_dev
            self.identity = f"{info.st_dev}:{info.st_ino}"
            if identity is not None and identity != self.identity:
                raise ValueError("共享文件夹已更换，请重新选择")
            self.fd = fd
        except BaseException:
            os.close(fd)
            raise

    def duplicate(self):
        if self.fd is None:
            raise ValueError("share closed")
        copy = RemoteLibrary.__new__(RemoteLibrary)
        copy.device, copy.identity = self.device, self.identity
        copy.fd = os.dup(self.fd)
        return copy

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def _visible(self, st):
        return st.st_dev == self.device and (stat.S_ISDIR(st.st_mode) or
                                            stat.S_ISREG(st.st_mode) and st.st_nlink == 1)

    @contextmanager
    def _directory(self, parts):
        if self.fd is None:
            raise ValueError("share closed")
        # A new open description keeps list offsets private to this request.
        fd = os.open(".", DIR_FLAGS, dir_fd=self.fd)
        try:
            for part in parts:
                new_fd = os.open(part, DIR_FLAGS, dir_fd=fd)
                os.close(fd)
                fd = new_fd
                if os.fstat(fd).st_dev != self.device:
                    raise ValueError("cross-device path")
            yield fd
        finally:
            os.close(fd)

    def open_file(self, path):
        parts = _parts(path)
        if not parts:
            raise ValueError("expected a file")
        with self._directory(parts[:-1]) as parent:
            st = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
            if not self._visible(st) or not stat.S_ISREG(st.st_mode):
                raise ValueError("not a shared file")
            fd = os.open(parts[-1], os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        current = os.fstat(fd)
        if not self._visible(current) or not os.path.samestat(st, current):
            os.close(fd)
            raise ValueError("file changed during selection")
        return os.fdopen(fd, "rb")

    def _entries(self, path, *, recursive=False):
        todo, scanned = [path], 0
        deadline = time.monotonic() + 2
        while todo and scanned < MAX_SCAN:
            directory = todo.pop()
            try:
                with self._directory(_parts(directory)) as parent, os.scandir(parent) as iterator:
                    for entry in iterator:
                        scanned += 1
                        if scanned > MAX_SCAN or time.monotonic() > deadline:
                            return
                        if not _component(entry.name):
                            continue
                        try:
                            st = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        if not self._visible(st):
                            continue
                        child = directory + "/" + entry.name
                        if len(child) > 4096 or child.count("/") > 49:
                            continue
                        is_dir = stat.S_ISDIR(st.st_mode)
                        if recursive and is_dir:
                            todo.append(child)
                        yield {"name": entry.name, "path": child, "alias": entry.name,
                               "id": sha256(child.encode()).hexdigest()[:24], "isDirectory": is_dir,
                               "size": 0 if is_dir else st.st_size, "fileNums": 0, "audioChannels": 0,
                               "fileDimension": [], "videoDuration": 0.0,
                               "creationDate": int(getattr(st, "st_birthtime", st.st_ctime) * 1000),
                               "lastOpenedDate": int(st.st_atime * 1000), "modificationDate": int(st.st_mtime * 1000)}
            except (OSError, ValueError):
                if directory == path:
                    raise

    def listing(self, body, *, search=False):
        if search:
            word = body.get("keyWord")
            if not isinstance(word, str) or not 0 < len(word.strip()) <= 200:
                raise ValueError("missing keyword")
            term = word.strip().casefold()
            count = _number(body.get("pageSize"), 100, MAX_ITEMS) or 100
            page = _number(body.get("pageNum"), 1, MAX_SCAN)
            start = max(0, page - 1) * count
            entries = [item for item in self._entries(ROOT, recursive=True) if term in item["name"].casefold()]
            recent = False
        else:
            path = body.get("dirPath")
            if path == "HOME_DIR":
                return [{"name": "THIS_PC", "path": "/THIS_PC"}]
            if path in ("DEFAULT_SAVE_PATH", "/THIS_PC"):
                return [{"name": "Shared", "alias": "共享文件夹", "path": ROOT, "isDirectory": True}]
            recent = path == "RECENT_USE_DIR"
            count = _number(body.get("count"), MAX_ITEMS, MAX_ITEMS) or MAX_ITEMS
            start = _number(body.get("start"), 0, MAX_SCAN)
            if recent:
                entries = [item for item in self._entries(ROOT, recursive=True) if not item["isDirectory"]]
            else:
                entries = list(self._entries(path))
        if recent:
            entries.sort(key=lambda item: -item["lastOpenedDate"])
        else:
            entries.sort(key=lambda item: (not item["isDirectory"], item["name"].casefold(), item["path"]))
        page = []
        budget = MAX_REPLY_BYTES
        for item in entries[start:start + count]:
            budget -= 320 + 2 * len(item["path"].encode()) + 4 * len(item["name"].encode())
            if budget < 0:
                break
            page.append(item)
        return page

    def _thumbnail(self, path, width, height, budget):
        try:
            from PIL import Image, ImageOps
        except ImportError:
            return ""
        try:
            with self.open_file(path) as source:
                if os.fstat(source.fileno()).st_size > MAX_IMAGE:
                    return ""
                with Image.open(source, formats=("JPEG", "PNG", "WEBP", "GIF", "BMP")) as image:
                    if image.width * image.height > MAX_IMAGE_PIXELS:
                        return ""
                    image.thumbnail((width, height))
                    # Re-encode pixels only. Do not copy embedded GPS or camera metadata.
                    pixels = ImageOps.exif_transpose(image).convert("RGB")
                    pixels.info.clear()
                    out = io.BytesIO()
                    pixels.save(out, format="JPEG", quality=82)
                    return base64.b64encode(out.getvalue()).decode("ascii") if out.tell() <= budget else ""
        except (Image.DecompressionBombError, OSError, ValueError, SyntaxError, OverflowError):
            return ""

    def images(self, body, *, preview):
        paths = body.get("thumbnailPath")
        if not isinstance(paths, list) or not 1 <= len(paths) <= 64:
            raise ValueError("missing thumbnail paths")
        limit = 1600 if preview else 384
        width = _number(body.get("width"), limit, limit) or limit
        height = _number(body.get("height"), limit, limit) or limit
        results = []
        budget = MAX_REPLY_BYTES
        deadline = time.monotonic() + 3
        for path in paths[:1] if preview else paths:
            _parts(path)
            budget -= 2 * len(path.encode()) + 48
            if budget < 0 or time.monotonic() > deadline:
                break
            data = self._thumbnail(path, width, height, budget * 3 // 4) if budget >= 512 else ""
            results.append({"filePath": path, "fileData": data})
            budget -= len(data)
        return results[0] if preview else results

    def request(self, action, body):
        """Return the Windows client code and unwrapped body for the cloud envelope."""
        if action not in BROWSE_COMMANDS or not isinstance(body, dict):
            raise ProtocolError("invalid file command")
        if action == "4001" and not body.get("dirPath"):
            return "80101", []
        if action == "4004" and not body.get("keyWord"):
            return "80102", []
        try:
            if action in ("4001", "4004"):
                return "200", self.listing(body, search=action == "4004")
            return "200", self.images(body, preview=action == "4003")
        except (ValueError, OSError, TypeError):
            return {"4001": "80105", "4004": "80106", "4002": "80107", "4003": "80108"}[action], []


class BrowseQueue:
    """Keep listing and image decoding off the SDK event loop. No cross-session replies."""

    def __init__(self):
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="remote-files")
        self.pending = deque()

    def submit(self, session, library, message_id, action, body):
        if not session or len(self.pending) >= 4:
            return False
        copy = library.duplicate()
        try:
            future = self.worker.submit(copy.request, action, body)
        except BaseException:
            copy.close()
            raise
        future.add_done_callback(lambda _: copy.close())
        self.pending.append((session, library, message_id, future))
        return True

    def ready(self, session, library):
        while self.pending:
            token, source, message_id, future = self.pending[0]
            if token != session or library is not source:
                future.cancel()
                self.pending.popleft()
                continue
            if not future.done():
                break
            self.pending.popleft()
            try:
                code, result = future.result()
            except Exception:
                code, result = "500", []
            yield message_id, code, result

    def close(self):
        self.worker.shutdown(wait=False, cancel_futures=True)
        self.pending.clear()

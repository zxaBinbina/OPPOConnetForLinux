"""Linux desktop operations on a reviewed, unchanged local search result."""
from contextlib import contextmanager
import ctypes
import errno
import os
from pathlib import Path
import stat
import unicodedata

from PySide6.QtCore import QFile, QStandardPaths, QUrl


def stamp(metadata):
    return metadata.st_dev, metadata.st_ino, metadata.st_ctime_ns, metadata.st_size


def current_path(row):
    path = Path(row["path"])
    metadata = path.lstat()
    if (not path.is_absolute() or stamp(metadata) != row["key"] or
            not (stat.S_ISDIR(metadata.st_mode) if row["is_dir"] else stat.S_ISREG(metadata.st_mode))):
        raise ValueError("文件已改变，请重新搜索")
    return path


def valid_name(name):
    if (not name.strip() or name in (".", "..") or "/" in name or name.startswith(".")
            or any(unicodedata.category(c) in ("Cc", "Cs") or unicodedata.bidirectional(c) in
                   ("RLE", "LRE", "RLO", "LRO", "PDF", "RLI", "LRI", "FSI", "PDI") for c in name)
            or len(os.fsencode(name)) > 255):
        raise ValueError("请输入可见的文件名，不能含有斜杠、控制字符或超过 255 字节")


@contextmanager
def _directory(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_PATH | os.O_NOFOLLOW)
    try:
        yield fd
    finally:
        os.close(fd)


def _move(row, source, target):
    """renameat2(RENAME_NOREPLACE) works on both directories and regular files."""
    if target == source:
        raise ValueError("目标和原位置相同")
    rename = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if rename is None:
        raise ValueError("当前系统不支持防覆盖移动")
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    with _directory(source.parent) as before, _directory(target.parent) as after:
        if stamp(os.stat(source.name, dir_fd=before, follow_symlinks=False)) != row["key"]:
            raise ValueError("文件已改变，请重新搜索")
        if rename(before, os.fsencode(source.name), after, os.fsencode(target.name), 1):
            code = ctypes.get_errno()
            if code in (errno.EEXIST, errno.ENOTEMPTY):
                raise ValueError("目标目录已有同名项目，请更换名称或位置")
            if code == errno.EXDEV:
                raise ValueError("跨磁盘移动请在文件管理器中完成")
            if code == errno.EINVAL and row["is_dir"]:
                raise ValueError("无法将文件夹移动到自身或其子目录")
            raise OSError(code, os.strerror(code))


def change(row, action, name, directory):
    source = current_path(row)
    if action == "rename":
        valid_name(name)
        _move(row, source, source.with_name(name))
    elif action == "move":
        url = QUrl(directory)
        folder = Path(url.toLocalFile())
        if (not url.isLocalFile() or url.host() not in ("", "localhost") or not folder.is_absolute()
                or ".." in folder.parts or folder.is_symlink() or not folder.is_dir()):
            raise ValueError("请选择本机目录")
        _move(row, source, folder / source.name)
    elif action == "trash":
        # QFile can create Trash/{files,info} but expects XDG_DATA_HOME
        # itself to exist even on a freshly provisioned desktop.
        home = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.GenericDataLocation)
        if home and Path(home).is_absolute():
            Path(home).mkdir(mode=0o700, parents=True, exist_ok=True)
        # Qt reports failure on a volume without trash support. Never fall
        # back to unlink or recursive deletion.
        if not QFile(str(current_path(row))).moveToTrash():
            raise ValueError("无法移到回收站，已保留原件")
    else:
        raise ValueError("未知的文件操作")


def choose_application(row):
    """Pass only the selected file descriptor to the desktop app chooser."""
    from gi.repository import Gio, GLib

    path = current_path(row)
    if row["is_dir"]:
        raise ValueError("请选择文件")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if stamp(os.fstat(fd)) != row["key"]:
            raise ValueError("文件已改变，请重新搜索")
        descriptors = Gio.UnixFDList.new()
        options = {"ask": GLib.Variant("b", True), "writable": GLib.Variant("b", False)}
        params = GLib.Variant("(sha{sv})", ("", descriptors.append(fd), options))
        Gio.bus_get_sync(Gio.BusType.SESSION).call_with_unix_fd_list_sync(
            "org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop",
            "org.freedesktop.portal.OpenURI", "OpenFile", params, GLib.VariantType.new("(o)"),
            Gio.DBusCallFlags.NONE, 5000, descriptors)
    except GLib.Error as exc:
        raise ValueError("未能打开系统应用选择器，请检查桌面门户") from exc
    finally:
        os.close(fd)

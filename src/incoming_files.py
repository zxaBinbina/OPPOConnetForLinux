"""Short-lived MaterialFlow items. Keep thumbnails and actions tied to the selected phone."""
from pathlib import PurePosixPath
import re
import time

from PySide6.QtCore import QObject, Property, Signal, Slot

from phone_files import storage_path
from phone_sync import accepts
from phone_thumbnails import safe_image

SNAPSHOT = "oplus-connectd-new-files.json"
TOKEN = re.compile(r"[a-f0-9]{32}")


class IncomingFiles(QObject):
    changed = Signal()

    def __init__(self, ui):
        super().__init__(ui)
        self.ui = ui
        self._rows = {}
        self._stamp = None
        self._expires = 0

    items = Property("QVariantList", lambda self: list(self._rows.values()), notify=changed)

    def reset(self):
        self._stamp = None
        self._expires = 0
        if self._rows:
            self._rows.clear()
            self.changed.emit()

    def sync(self, force=False, state=None):
        ui = self.ui
        if not (ui.connected and ui.fileReminders and ui._active_device and type(ui._selection) is int):
            self.reset()
            return
        if state is None:
            state = ui.paths.read_json("oplus-connectd-state.json", {})
        if (not accepts(state, "new") or state.get("connected") is not True
                or str(state.get("device_id")).casefold() != ui._active_device
                or type(state.get("selection")) is not int or state["selection"] != ui._selection):
            self.reset()
            return
        file = ui.paths.runtime / SNAPSHOT
        try:
            st = file.lstat()
            if file.is_symlink() or not file.is_file() or st.st_size > 1024 * 1024:
                raise ValueError()
        except (OSError, ValueError):
            self.reset()
            return
        stamp = (ui._active_device, ui._selection, st.st_ino, st.st_mtime_ns, st.st_size)
        now = time.time()
        if not force and stamp == self._stamp and now < self._expires:
            return
        self._stamp = stamp
        self._expires = now + 1800
        rows = {}
        raw = ui.paths.read_json(SNAPSHOT, [])
        for item in raw[:12] if isinstance(raw, list) else []:
            if not isinstance(item, dict) or type(item.get("selection")) is not int or item["selection"] != ui._selection:
                continue
            key, path, name = item.get("id"), item.get("path"), item.get("name")
            pending, size, timestamp = item.get("pending"), item.get("size"), item.get("time")
            if (not isinstance(key, str) or not TOKEN.fullmatch(key) or key in rows
                    or not isinstance(name, str) or not 0 < len(name) <= 255 or not name.isprintable()
                    or name.startswith(".") or "/" in name or "\\" in name or not isinstance(path, str)
                    or type(size) is not int or not 0 <= size < 2**53 or type(pending) is not bool
                    or type(timestamp) is not int or not -5 <= now - timestamp < (45 if pending else 1800)):
                continue
            if path:
                try:
                    if pending or storage_path(path) != path or PurePosixPath(path).name != name:
                        continue
                except ValueError:
                    continue
            image = item.get("thumbnail")
            thumbnail = safe_image(image.removeprefix("data:image/webp;base64,")) if isinstance(image, str) else ""
            self._expires = min(self._expires, timestamp + (45 if pending else 1800))
            rows[key] = dict(id=key, name=name, path=path, pending=pending, thumbnail=thumbnail,
                             bytes=size, video=ui.preview_kind(name) == "video" and 1025 <= size <= 1 << 40,
                             preview=bool(ui.preview_kind(name)), size=ui.format_size(size) if size and not pending else "",
                             when=time.strftime("%H:%M", time.localtime(timestamp)))
        if rows != self._rows:
            self._rows = rows
            self.changed.emit()

    @Slot()
    def clear(self):
        if self._rows and self.ui.command(f"clear_new_files {self.ui._selection}"):
            self._rows = {}
            self.changed.emit()

    @Slot(str, str, result=bool)
    def act(self, key, operation):
        item = self._rows.get(key)
        self.sync(force=True)
        ui = self.ui
        if not item or not item["path"] or self._rows.get(key) != item:
            ui.toast.emit("文件提醒已变化，请在最近文件中重新选择")
            return False
        path = item["path"]
        try:
            ui.active_file_device(management=True)
            if operation == "locate":
                ui.goPath(str(PurePosixPath(path).parent))
                ui.navigate.emit("files")
                return True
            video = dict(path=path, name=item["name"], size=item["bytes"])
            if operation == "preview" and ui.phoneVideo.eligible(video):
                return ui.phoneVideo.start(video)
            if operation in ("verified", "verifiedPreview") and not ui.fileReady and ui.verifiedDownloadReady:
                if operation == "verifiedPreview" and not item["preview"]:
                    return False
                action, verified = ("预览" if operation == "verifiedPreview" else "下载"), True
            elif operation == "preview" and ui._tracked and ui.fileReady and item["preview"]:
                action, verified = "预览", False
            elif operation == "download" and ui._tracked and ui.fileReady:
                action, verified = "下载", False
            else:
                return False
            if ui.transfer_queue.add(action, [path], device=ui._active_device, verify_adb=verified):
                ui.toast.emit("正在验证手机传输证书" if verified else "已加入传输队列")
                return True
        except (OSError, ValueError) as exc:
            ui.toast.emit(str(exc))
        return False

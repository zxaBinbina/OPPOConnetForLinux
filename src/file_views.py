"""Remember phone file views and translate display pages to Android scan pages."""
from dataclasses import dataclass
import hashlib
import json
from pathlib import PurePosixPath

from PySide6.QtCore import QCollator, QLocale, Qt

from native_backend import FILE_PAGE_SIZE, listing_position, save_private_json


ORDERS = (0, 2, 7, 9)


@dataclass(frozen=True)
class Listing:
    path: str
    page: int
    physical: int
    api: str
    scope: tuple
    redirected: bool


class FileViews:
    """Preferences never include device IDs, paths, app names or search words."""

    def __init__(self, ui):
        self.ui = ui
        self.path = ui.paths.config / "file-views.json"
        self.collator = QCollator(QLocale("zh_CN"))
        self.collator.setNumericMode(True)
        self.collator.setCaseSensitivity(Qt.CaseInsensitive)
        self.reset()
        self.preferences = {}
        try:
            if self.path.stat().st_size > 256 * 1024:
                return
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            for key, entry in raw.items() if isinstance(raw, dict) else ():
                if (len(key) != 64 or not key.isascii() or not key.isalnum() or not isinstance(entry, list)
                        or len(entry) != 3 or type(entry[0]) is not int or entry[0] not in ORDERS
                        or type(entry[1]) is not bool or type(entry[2]) is not bool):
                    continue
                self.preferences[key] = entry
                if len(self.preferences) == 512:
                    break
        except (ValueError, OSError, RecursionError):
            pass

    def reset(self):
        self._scope = None
        self._pages = 0

    def _key(self, category):
        if not self.ui._active_device:
            return ""
        try:
            tab = self.ui.fileMetadata.source(category) or str(category)
        except ValueError:
            return ""
        return hashlib.sha256(f"{self.ui._active_device}\0{tab}".encode()).hexdigest()

    def open(self, category):
        self.reset()
        order, reverse, grid = self.preferences.get(self._key(category), [9 if category else 0, False, True])
        # Windows resets image sorting on entry, retaining each tab's layout.
        if category == 1:
            order, reverse = 9, False
        return dict(fileSort=order, fileReverse=reverse, fileGrid=grid, filePages=0)

    def remember(self):
        ui = self.ui
        key = self._key(ui.fileCategory)
        if not key:
            return
        self.preferences.pop(key, None)
        self.preferences[key] = [ui.fileSort, ui.fileReverse, ui.fileGrid]
        if len(self.preferences) > 512:
            self.preferences.pop(next(iter(self.preferences)))
        try:
            save_private_json(self.path, self.preferences)
        except OSError:
            ui.toast.emit("本次视图设置仅在当前会话生效")

    def scope(self):
        ui = self.ui
        return (ui._active_device, ui._selection, ui.remotePath, ui.fileCategory, ui._album_key,
                ui.fileSort, ui.fileReverse)

    def physical(self, display):
        if self.ui.fileReverse and self._scope == self.scope() and self._pages:
            return max(1, self._pages + 1 - display)
        return display

    def position(self, request, message, count):
        """One redirect suffices even when we need page one to discover the total."""
        physical, more = listing_position(message, request.physical, count)
        result = message.get("result")
        data = result.get("data") if isinstance(result, dict) else None
        total = data.get("total") if isinstance(data, dict) else None
        self._scope = request.scope
        self._pages = 0
        start = (physical - 1) * FILE_PAGE_SIZE
        if (type(total) is int and 0 <= total < 2**31
                and count == min(FILE_PAGE_SIZE, max(0, total - start))):
            self._pages = max(1, (total + FILE_PAGE_SIZE - 1) // FILE_PAGE_SIZE)
        if self.ui.fileReverse and self._pages:
            page = min(request.page, self._pages)
            need = self.physical(page)
            if need != physical:
                if request.redirected:
                    raise ValueError("手机文件列表已变化，请刷新后重试")
                return page, None, physical, self._pages
            return page, page < self._pages, physical, self._pages
        if self.ui.fileReverse and request.physical != request.page:
            raise ValueError("未收到完整的分页信息，请刷新后重试")
        return physical, more, physical, self._pages

    def sort(self, items):
        """Android supplies four base orders. Keep folders grouped when reversing."""
        ui = self.ui
        order, reverse = ui.fileSort, ui.fileReverse
        name_key = self.collator.sortKey

        def key(row):
            name = name_key(row["name"])
            if order == 7:
                return -row["size"], name
            if order == 9:
                return -row["mtime"], name
            if order == 2:
                return name_key(PurePosixPath(row["name"]).suffix if not row["is_dir"] else ""), name
            return name

        items.sort(key=key, reverse=reverse)
        items.sort(key=lambda row: not row["is_dir"], reverse=reverse and order == 2)

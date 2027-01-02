"""Review phone files dragged out of a single authenticated LAN mirror."""
import json
from pathlib import PurePosixPath
import re
import time

from PySide6.QtCore import QObject, Property, Signal, Slot

from cast_controller import valid_window
from key_mouse_drop import checked_files
from native_backend import verified_version
from phone_files import management_request, require_success
from phone_metadata import read_details

SNAPSHOT = "oplus-connectd-cast-export.json"


def verify_files(message, expected):
    rows = require_success(message).get("result")
    if isinstance(rows, str) and len(rows) <= 128 * 1024:
        rows = json.loads(rows)
    if not isinstance(rows, list) or len(rows) != len(expected):
        raise ValueError()
    unseen = dict(expected)
    for row in rows:
        if not isinstance(row, dict) or row.get("isDir") or row.get("folderItem", 0) != 0:
            raise ValueError()
        path = row.get("filePath")
        if not isinstance(path, str) or path not in unseen:
            raise ValueError()
        data = read_details({"result": {"result": [row]}}, path, False)
        if data["size"] != unseen.pop(path):
            raise ValueError()


def current(ui, state, screen, item):
    if not (isinstance(state, dict) and isinstance(screen, dict) and isinstance(item, dict)
            and state.get("connected") is True and state.get("multi_device") is True
            and state.get("transport") == "lan" and state.get("cast_export_api") == 1
            and isinstance(screen.get("windows"), list) and len(screen["windows"]) == 1):
        return
    win = screen["windows"][0]
    epoch = ui._selection
    if (type(epoch) is not int or not valid_window(win, epoch) or type(win.get("selection")) is not int
            or win["cid"] != 0 or win["game"] or win["app"] or item.get("instance") != win["instance"]):
        return
    device = ui._active_device
    for src, field in ((item, "device"), (state, "device_id")):
        if (type(src.get("selection")) is not int or src["selection"] != epoch
                or not device or str(src.get(field) or "").casefold() != device):
            return
    token, expires = item.get("token"), item.get("expires")
    if (not isinstance(token, str) or not re.fullmatch("[0-9a-f]{32}", token)
            or type(item.get("approved")) is not bool or type(expires) is not int
            or not 0 < expires - time.time_ns() // 1_000_000 <= 30000):
        return
    try:
        if (ui.paths.runtime / "privacy-0.flag").read_bytes() != b"0":
            return
        files = checked_files(item.get("files"))
    except (ValueError, OSError):
        return
    verify = not state.get("file_ready")
    if not ui.connected or not ui.managementReady or (
            verify and (not ui.verifiedDownloadReady or not verified_version(state) or len(files) != 1)
            or not verify and (not ui.fileReady or not ui._tracked or state.get("transfer_api") != 1)):
        return
    return (token, device, epoch, win["instance"], verify, ui.paths.downloads), files


class CastExport(QObject):
    changed = Signal()
    offered = Signal()

    def __init__(self, ui):
        super().__init__(ui)
        self.ui = ui
        self._used = ""
        self._session = self._owner = None
        self._phase = ""
        self._files = {}

    pending = Property(bool, lambda self: self._phase == "review", notify=changed)
    needsVerification = Property(bool, lambda self: bool(self._owner and self._owner[4]), notify=changed)

    @Property("QVariantList", notify=changed)
    def files(self):
        return [dict(name=PurePosixPath(path).name, path=path, size=self.ui.format_size(size))
                for path, size in self._files.items()]

    def clear(self):
        if self._owner:
            self._used = self._owner[0]
            self._owner = self._session = None
            self._phase = ""
            self._files = {}
            self.changed.emit()

    def _read(self):
        paths = self.ui.paths
        item = paths.read_json(SNAPSHOT, {})
        return current(self.ui, paths.read_json("oplus-connectd-state.json", {}),
                       paths.read_json("oplus-connectd-screen.json", {}), item), item

    def sync(self, state, screen):
        if not state.get("cast_export_api") or not screen.get("windows"):
            self.clear()
            return
        item = self.ui.paths.read_json(SNAPSHOT, {})
        live = current(self.ui, state, screen, item)
        if self._owner and live != (self._owner, self._files):
            self.clear()
            return
        if not live or live[0][0] == self._used:
            return
        if not self._owner:
            if item["approved"]:
                return
            self._owner, self._files = live
            self._phase = "review"
            self.changed.emit()
            self.offered.emit()
        elif item["approved"] and self._phase == "confirm":
            # Never treat a stale approved snapshot as a fresh user action.
            try:
                device = self.ui.active_file_device(management=True)
                req = management_request(device, "file.info.search", {"list": list(self._files)})
                if self.ui.write_file_request(req):
                    self._session = req["sessionId"]
                    self._phase = "check"
                    return
            except ValueError:
                pass
            self.clear()
            self.ui.toast.emit("无法核对投屏文件，请重新拖出")

    def _command(self, action):
        token, _, _, instance, _, _ = self._owner
        return self.ui.command(f"window {instance} export_review {token} {action} 0")

    def _accept(self, verify):
        if not self.pending or verify != self.needsVerification:
            return
        live, item = self._read()
        if live != (self._owner, self._files) or item["approved"] or not self._command("accept"):
            self.clear()
            self.ui.toast.emit("投屏拖出请求已失效")
            return
        self._phase = "confirm"
        self.changed.emit()

    @Slot()
    def accept(self):
        self._accept(False)

    @Slot()
    def verifyAndAccept(self):
        self._accept(True)

    @Slot()
    def cancel(self):
        if self.pending:
            self._command("dismiss")
            self.clear()

    def handle(self, session, message):
        if not self._session or session != self._session:
            return False
        if (message.get("api") != "file.info.search"
                or str(message.get("deviceId") or "").casefold() != self._owner[1]):
            return True
        live, item = self._read()
        owner, files = self._owner, self._files
        self.clear()
        try:
            if live != (owner, files) or not item["approved"]:
                raise ValueError()
            verify_files(message, files)
        except (ValueError, TypeError, OverflowError, RecursionError, OSError):
            self.ui.toast.emit("投屏窗口或手机文件已变化，未开始下载")
            return True
        try:
            self.ui.transfer_queue.add("下载", list(files), device=owner[1], verify_adb=owner[4])
            self.ui.toast.emit("已加入下载队列，完成后可从传输记录拖出")
        except (ValueError, OSError) as error:
            self.ui.toast.emit(str(error))
        return True

"""On-demand discovery over the daemon's local control socket."""
import json
import re
from time import monotonic

from PySide6.QtCore import QObject, Property, QTimer, Signal, Slot
from PySide6.QtNetwork import QLocalSocket


MAX_REPLY = 32 * 1024
UNAVAILABLE = "当前连接服务未返回附近设备，请重试或使用扫码、USB 连接"


def devices_from_reply(reply):
    value = json.loads(reply)
    if not isinstance(value, dict) or type(value.get("nearby")) is not int or value["nearby"] != 1:
        raise ValueError("unknown discovery version")
    devices = value.get("devices")
    if not isinstance(devices, list) or len(devices) > 48:
        raise ValueError("invalid discovery list")
    rows, seen = [], set()
    for entry in devices:
        if not isinstance(entry, dict):
            continue
        token = entry.get("token")
        name = entry.get("name")
        if (not isinstance(token, str) or not re.fullmatch("[0-9a-f]{32}", token) or token in seen
                or not isinstance(name, str) or len(name) > 64
                or any(type(entry.get(key)) is not bool for key in ("paired", "tablet", "lan"))):
            continue
        seen.add(token)
        rows.append(dict(token=token, name=name.strip() or ("平板" if entry["tablet"] else "手机"),
                         tablet=entry["tablet"], paired=entry["paired"], lan=entry["lan"]))
    return rows


class NearbyDevices(QObject):
    changed = Signal()
    devices = Property("QVariantList", lambda self: self._rows, notify=changed)
    hint = Property(str, lambda self: self._hint, notify=changed)
    busy = Property(bool, lambda self: self._busy, notify=changed)

    def __init__(self, ui):
        super().__init__(ui)
        self.ui = ui
        self._rows, self._hint, self._busy = [], "", False
        self._socket = None
        self._buffer = bytearray()
        self._seen = 0
        self._timeout = QTimer(self, interval=1400, singleShot=True)
        self._timeout.timeout.connect(self._failed)
        self._poll = QTimer(self, interval=2500)
        self._poll.timeout.connect(self._request)

    def _display(self, rows, hint="", busy=False):
        if (rows, hint, busy) != (self._rows, self._hint, self._busy):
            self._rows, self._hint, self._busy = rows, hint, busy
            self.changed.emit()

    def _close(self):
        self._timeout.stop()
        sock, self._socket = self._socket, None
        if sock is not None:
            sock.abort()
            sock.deleteLater()
        self._buffer.clear()

    @Slot()
    def stop(self):
        self._poll.stop()
        self._close()
        self._display([])

    @Slot()
    def search(self):
        self._close()
        self._poll.start()
        self._display(self._rows, "正在搜索附近设备…", True)
        self._request(True)

    def _request(self, search=False):
        if self._socket is not None or not self._poll.isActive():
            return
        if not self.ui.running:
            self._display([], "连接服务未运行")
            return
        sock = self._socket = QLocalSocket(self)
        sock.setReadBufferSize(MAX_REPLY + 1)
        sock.connected.connect(lambda: sock.write(b"discovery search\n" if search else b"discovery nearby\n"))
        sock.readyRead.connect(self._read)
        sock.errorOccurred.connect(self._failed)
        self._timeout.start()
        sock.connectToServer(str(self.ui.paths.runtime / "oplus-connectd.sock"))

    def _failed(self):
        if self._socket is None or self.sender() not in (None, self._socket, self._timeout):
            return
        self._close()
        self._poll.stop()
        self._display([], UNAVAILABLE)

    def _read(self):
        if self._socket is None or self.sender() != self._socket:
            return
        self._buffer.extend(bytes(self._socket.readAll()))
        if len(self._buffer) > MAX_REPLY:
            self._failed()
            return
        if b"\n" not in self._buffer:
            return
        try:
            rows = devices_from_reply(self._buffer)
        except (ValueError, RecursionError):
            self._failed()
            return
        self._close()
        self._seen = monotonic()
        self._display(rows, "" if rows else "暂未发现可添加的设备")

    @Slot(str)
    def requestConnection(self, token):
        if not self.ui.running or self.ui.connecting or not self._poll.isActive() or self._busy:
            return
        if (monotonic() - self._seen >= 6 or
                not any(row["token"] == token and row["lan"] for row in self._rows)):
            self.ui.toast.emit("设备状态已变化，请重新搜索")
            return
        if self.ui.command("connect nearby " + token):
            # A response that was already in flight must not restore the token.
            self._close()
            self._display([row for row in self._rows if row["token"] != token], "正在连接设备…")
            self.ui.toast.emit("已发起连接，请在所选手机或平板上确认")

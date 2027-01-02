"""A viewer may offer local files to its own foreground window only."""
import json
import re
import stat
import time
from pathlib import Path

from PySide6.QtCore import QObject, QTimer, QUrl
from PySide6.QtNetwork import QLocalServer, QLocalSocket

from native_backend import independent_upload

MAX = 32000
INSTANCE = re.compile("[0-9a-f]{16}")


def address(paths, instance):
    return str(paths.runtime / f"drop-{instance}.sock")


def owner(paths, cid, instance):
    if not INSTANCE.fullmatch(instance):
        return
    state = paths.read_json("oplus-connectd-state.json", {})
    screen = paths.read_json("oplus-connectd-screen.json", {})
    if not isinstance(state, dict) or not isinstance(screen, dict):
        return
    device, epoch = state.get("device_id"), state.get("selection")
    if (not isinstance(device, str) or not device or type(epoch) is not int
            or not state.get("connected") or not (
                state.get("file_ready") and state.get("transfer_api") == 1 or independent_upload(state))
            or state.get("multi_device") is not True or not isinstance(screen.get("windows"), list)):
        return
    for win in screen["windows"]:
        if (isinstance(win, dict) and win.get("cid") == cid and win.get("instance") == instance
                and win.get("game") is False and win.get("selection") == epoch):
            try:
                flag = paths.runtime / f"privacy-{cid}.flag"
                if flag.read_bytes().strip() != b"0":
                    return
            except FileNotFoundError:
                if state.get("transport") != "usb":
                    return
            except OSError:
                return
            return dict(device=device.casefold(), selection=epoch, cid=cid, instance=instance,
                        cast=(state.get("transport") == "lan" and state.get("cast_drop_api") == 1
                              and cid == 0 and win.get("app") == ""))


def local_files(urls):
    if not urls or len(urls) > 200:
        raise ValueError("一次可拖入 1 至 200 项")
    result = []
    for url in urls:
        if (not isinstance(url, QUrl) or not url.isLocalFile() or url.host() not in ("", "localhost")
                or url.hasQuery() or url.hasFragment()):
            raise ValueError("只支持电脑上的本地文件")
        path = Path(url.toLocalFile())
        if (not path.is_absolute() or not path.name or ".." in path.parts or not str(path).isprintable()
                or path.is_symlink()):
            raise ValueError("不支持符号链接或无效路径")
        path = path.resolve(strict=True)
        m = path.lstat()
        if not (stat.S_ISREG(m.st_mode) or stat.S_ISDIR(m.st_mode)):
            raise ValueError("只能发送普通文件或文件夹")
        result.append(dict(path=str(path), dev=m.st_dev, ino=m.st_ino, changed=m.st_ctime_ns, size=m.st_size,
                           folder=stat.S_ISDIR(m.st_mode)))
    if len({item["path"] for item in result}) != len(result):
        raise ValueError("请移除重复项目")
    return result


def app_supported(items):
    names = [Path(i["path"]).name for i in items]
    return (0 < len(items) <= 16 and all(not i["folder"] for i in items)
            and all(not name.startswith(".") and "\\" not in name for name in names)
            and len({name.casefold() for name in names}) == len(items)
            and sum(i["size"] for i in items) <= 2147483647)


def point(x, y, width, height, target_w, target_h, rotation):
    if (any(type(v) is not int for v in (x, y, width, height, target_w, target_h, rotation))
            or not 0 <= rotation < 4 or not 0 <= x < width or not 0 <= y < height
            or not 128 <= target_w <= 16384 or not 128 <= target_h <= 16384
            or abs(width * target_h / (height * target_w) - 1) > .04):
        raise ValueError("请确认手机当前屏幕的像素尺寸和方向")
    return dict(x=min(target_w - 1, round((x + .5) * target_w / width - .5)),
                y=min(target_h - 1, round((y + .5) * target_h / height - .5)),
                width=target_w, height=target_h, rotation=rotation)


class DropBridge(QObject):
    """A private one-line local connection for each explicitly approved drop."""

    def __init__(self, controller):
        super().__init__(controller)
        self.cast = controller
        self.servers = {}

    def sync(self, windows):
        active = {w["instance"]: w["cid"] for w in windows if not w["game"]}
        for key in set(self.servers) - active.keys():
            server = self.servers.pop(key)
            server.close()
            server.deleteLater()
        for key in active.keys() - self.servers.keys():
            server = QLocalServer(self)
            server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
            server.setMaxPendingConnections(4)
            if server.listen(address(self.cast.ui.paths, key)):
                self.servers[key] = server
                server.newConnection.connect(lambda s=server, k=key, cid=active[key]: self._connect(s, k, cid))
            else:
                server.deleteLater()

    def _connect(self, server, key, cid):
        while server.hasPendingConnections():
            client = server.nextPendingConnection()
            client.setReadBufferSize(MAX + 1)
            timer = QTimer(client)
            timer.setSingleShot(True)
            timer.timeout.connect(client.abort)
            timer.start(2500)
            client.disconnected.connect(client.deleteLater)
            client.readyRead.connect(lambda c=client: self._read(c, key, cid))
            self._read(client, key, cid)

    def _read(self, client, key, cid):
        if client.bytesAvailable() > MAX:
            client.abort()
            return
        if not client.canReadLine() or client.property("done"):
            return
        client.setProperty("done", True)
        try:
            request = json.loads(bytes(client.readLine()))
            answer = self.submit(key, cid, request)
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            answer = "未能发送，请检查文件、投屏窗口和当前设备"
        client.write((answer + "\n").encode())
        client.disconnectFromServer()

    def submit(self, key, cid, request):
        ui = self.cast.ui
        selected = owner(ui.paths, cid, key)
        if (key not in self.servers or not isinstance(request, dict) or not selected
                or request.get("owner") != selected or not ui.peer_upload_ready(selected["device"])
                or not any(w["instance"] == key and w["cid"] == cid and not w["game"] for w in self.cast.windows)
                or type(request.get("sent")) is not int
                or not 0 <= time.monotonic_ns() - request["sent"] < 3_000_000_000):
            raise ValueError("投屏窗口已变化，请重新拖入")
        raw = request.get("files")
        if (not isinstance(raw, list) or not all(isinstance(i, dict) and isinstance(i.get("path"), str) for i in raw)
                or local_files([QUrl.fromLocalFile(i["path"]) for i in raw]) != raw):
            raise ValueError("文件已变化，请重新拖入")
        device = selected["device"]
        if request.get("action") == "inbox":
            if ui.transfer_queue.add("导入", [i["path"] for i in raw], device=device):
                return "已加入手机接收目录发送队列"
        if request.get("action") == "app" and selected["cast"] and app_supported(raw):
            xy = request["point"]
            if not isinstance(xy, dict):
                raise ValueError()
            checked = point(xy["x"], xy["y"], xy["width"], xy["height"], xy["width"], xy["height"], xy["rotation"])
            rotation = ui.paths.runtime / f"oplus-connectd-rotation-{cid}.flag"
            if int(rotation.read_text()) != checked["rotation"]:
                return "手机已旋转，请重新拖入"
            files = [{k: v for k, v in item.items() if k != "folder"} for item in raw]
            return ui.transfer_queue.cast_drop(device, key, selected["selection"], checked, files)
        raise ValueError("当前窗口不支持此操作")


def send(widget, request, report):
    request = dict(request, sent=time.monotonic_ns())
    data = (json.dumps(request, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
    if len(data) > MAX:
        report("文件路径过长，请分批拖入")
        return
    client = QLocalSocket(widget)
    timer = QTimer(client)
    timer.setSingleShot(True)

    def finish(message):
        if client.property("done"):
            return
        client.setProperty("done", True)
        report(message)
        client.abort()
        client.deleteLater()

    def ready():
        if client.canReadLine():
            finish(bytes(client.readLine()).decode("utf-8", errors="replace").strip())

    client.connected.connect(lambda: client.write(data))
    client.readyRead.connect(ready)
    client.errorOccurred.connect(lambda _: finish("无法确认投放状态，请检查主窗口传输记录"))
    timer.timeout.connect(lambda: finish("投放请求超时，请检查传输记录"))
    timer.start(3500)
    client.connectToServer(address(widget.paths, request["owner"]["instance"]))

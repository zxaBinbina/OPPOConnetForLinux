"""Qt Quick controller for the original-style Linux desktop interface."""
from pathlib import Path, PurePosixPath
import json
import os
import socket
import time

from PySide6.QtCore import QObject, Property, QProcess, QProcessEnvironment, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices, QGuiApplication
from PySide6.QtNetwork import QLocalSocket

from native_backend import NativePaths, PHONE_ROOT, PHONE_INBOX, detect_interfaces, file_command, file_list_request, normalize_file_response, send_control


def value_property(name, kind, signal):
    return Property(kind, lambda self: self.data[name], notify=signal)


class NativeController(QObject):
    connectionChanged = Signal()
    filesChanged = Signal()
    notificationsChanged = Signal()
    preferencesChanged = Signal()
    logsChanged = Signal()
    toast = Signal(str)
    navigate = Signal(str)
    showWindow = Signal()

    connected = value_property("connected", bool, connectionChanged)
    hasPaired = value_property("hasPaired", bool, connectionChanged)
    running = value_property("running", bool, connectionChanged)
    fileReady = value_property("fileReady", bool, connectionChanged)
    deviceName = value_property("deviceName", str, connectionChanged)
    peer = value_property("peer", str, connectionChanged)
    computerName = value_property("computerName", str, connectionChanged)
    networkName = value_property("networkName", str, connectionChanged)
    qrUrl = value_property("qrUrl", str, connectionChanged)
    status = value_property("status", str, connectionChanged)
    files = value_property("files", "QVariantList", filesChanged)
    remotePath = value_property("remotePath", str, filesChanged)
    loading = value_property("loading", bool, filesChanged)
    pageNumber = value_property("pageNumber", int, filesChanged)
    hasNextPage = value_property("hasNextPage", bool, filesChanged)
    fileHint = value_property("fileHint", str, filesChanged)
    notifications = value_property("notifications", "QVariantList", notificationsChanged)
    clipboardOn = value_property("clipboardOn", bool, preferencesChanged)
    notificationsOn = value_property("notificationsOn", bool, preferencesChanged)
    hideDetails = value_property("hideDetails", bool, preferencesChanged)
    autoConnect = value_property("autoConnect", bool, preferencesChanged)
    logs = value_property("logs", str, logsChanged)

    def __init__(self, paths: NativePaths, *, attach=False, parent=None):
        super().__init__(parent)
        self.paths = paths
        self.attach = attach
        self.interfaces = detect_interfaces()
        interface = self.interfaces[0] if self.interfaces else None
        self.data = dict(connected=False, hasPaired=False, running=False, fileReady=False, deviceName="手机",
                         peer="", computerName=socket.gethostname(), networkName=(interface.ssid or interface.name) if interface else "未连接网络",
                         qrUrl="", status="正在启动连接服务", files=[], remotePath=PHONE_ROOT, loading=False,
                         pageNumber=1, hasNextPage=False, fileHint="连接手机后，查看和管理手机文件",
                         notifications=[], clipboardOn=True, notificationsOn=True, hideDetails=False, autoConnect=True, logs="")
        try:
            config = json.loads((paths.config / "config.json").read_text())
            preferences = config.get("castScreenSettingMap", {}).get("linux", {})
            self.data.update(clipboardOn=preferences.get("peerClipboardOn", True), notificationsOn=preferences.get("peerNoticeOn", True),
                             hideDetails=preferences.get("isHideNotifications", False), autoConnect=config.get("Automaticdeviceconnection", True))
        except (OSError, ValueError):
            pass
        try:
            paired = json.loads((paths.config / "paired_devices.json").read_text()).get("devices", {})
            self.data.update(hasPaired=bool(paired), deviceName=next(iter(paired.values()), {}).get("device_name", "手机"))
        except (OSError, ValueError):
            pass
        self.process = QProcess(self)
        self.process.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        self.process.readyReadStandardOutput.connect(self.read_output)
        self.process.finished.connect(self.finished)
        self.process.errorOccurred.connect(lambda _: self.toast.emit(self.process.errorString()))
        self.oshare = QLocalSocket(self)
        self.oshare.readyRead.connect(self.read_oshare)
        self.oshare.connected.connect(self.maybe_list_files)
        self.oshare.disconnected.connect(lambda: self.buffer.clear())
        self.buffer = bytearray()
        self.requests = {}
        self.request_deadline = 0
        self.initial_listing_requested = False
        self.log_handle = None
        self.restart_pending = False
        self.startup_reconnect_attempted = False
        self.timer = QTimer(self)
        self.timer.setInterval(800)
        self.timer.timeout.connect(self.poll)
        self.timer.start()
        QTimer.singleShot(0, self.start)

    def update(self, signal, **values):
        if any(self.data.get(key) != value for key, value in values.items()):
            self.data.update(values)
            signal.emit()

    @Slot()
    def start(self):
        if self.attach:
            try:
                send_control(self.paths, "help")
            except (OSError, ValueError) as error:
                self.update(self.connectionChanged, status=f"无法连接已运行的服务：{error}")
                return
            self.poll()
            return
        if not self.interfaces or not self.paths.binary.is_file():
            self.update(self.connectionChanged, status="请检查局域网连接和原生后端构建")
            return
        if self.process.state() != QProcess.ProcessState.NotRunning:
            return
        self.restart_pending = False
        self.startup_reconnect_attempted = False
        self.initial_listing_requested = False
        self.oshare.abort()
        self.requests.clear()
        for name in ["state", "files", "capabilities", "notifs"]:
            (self.paths.runtime / f"oplus-connectd-{name}.json").unlink(missing_ok=True)
        if self.log_handle:
            self.log_handle.close()
        self.log_handle = self.paths.log.open("a", buffering=1)
        self.paths.log.chmod(0o600)
        self.log_handle.write(f"\n--- Qt Quick session {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n")
        self.save_preferences()
        environment = QProcessEnvironment()
        for key, value in self.paths.environment().items():
            environment.insert(key, value)
        environment.insert("NO_COLOR", "1")
        self.process.setProcessEnvironment(environment)
        self.process.start(str(self.paths.binary), self.paths.arguments(self.interfaces[0], self.data["computerName"]))

    @Slot()
    def restart(self):
        if self.attach:
            self.toast.emit("预览正在使用现有连接服务")
            return
        if self.process.state() == QProcess.ProcessState.NotRunning:
            self.start()
        else:
            self.restart_pending = True
            self.process.terminate()
            QTimer.singleShot(2000, lambda: self.process.kill() if self.restart_pending else None)

    def finished(self, code, _status):
        self.update(self.connectionChanged, running=False, connected=False, fileReady=False, status=f"连接服务已停止（{code}）")
        self.oshare.abort()
        if self.restart_pending:
            QTimer.singleShot(0, self.start)

    def read_output(self):
        text = bytes(self.process.readAllStandardOutput()).decode("utf-8", errors="replace")
        if self.log_handle:
            self.log_handle.write(text)
        useful = "\n".join(line for line in text.splitlines() if not any(char in line for char in "█▀▄"))
        if useful.strip():
            self.data["logs"] = (self.data["logs"] + "\n" + useful)[-14000:]

    @Slot()
    def poll(self):
        running = self.paths.backend_available() if self.attach else self.process.state() == QProcess.ProcessState.Running
        state = self.paths.read_json("oplus-connectd-state.json", {}) if running else {}
        capability = self.paths.read_json("oplus-connectd-capabilities.json", {}) if running else {}
        connected = bool(state.get("connected"))
        if not connected:
            self.initial_listing_requested = False
        name = self.data["deviceName"]
        paired = {}
        try:
            paired = json.loads((self.paths.config / "paired_devices.json").read_text()).get("devices", {})
            device = paired.get(state.get("device_id"), next(iter(paired.values()), {}))
            name = device.get("device_name", name) or name
        except (OSError, ValueError):
            pass
        qr = self.data["qrUrl"]
        qr_file = self.paths.runtime / "oplus-connectd-qr.svg"
        try:
            qr = QUrl.fromLocalFile(str(qr_file)).toString() + f"?v={qr_file.stat().st_mtime_ns}"
        except OSError:
            pass
        self.update(self.connectionChanged, running=running, connected=connected, fileReady=connected and bool(capability.get("file_ready")),
                    hasPaired=bool(paired), deviceName=name, peer=state.get("peer", ""), qrUrl=qr,
                    status="已连接" if connected else "等待手机连接" if running else "连接服务未运行")
        self.maybe_reconnect()
        if running and self.oshare.state() == QLocalSocket.LocalSocketState.UnconnectedState:
            socket_path = self.paths.runtime / "oplus-connectd-oshare.sock"
            if socket_path.exists():
                self.oshare.connectToServer(str(socket_path))
        self.maybe_list_files()
        notices = self.paths.read_json("oplus-connectd-notifs.json", []) if connected else []
        self.update(self.notificationsChanged, notifications=notices)
        if self.data["loading"] and time.monotonic() > self.request_deadline:
            self.requests.clear()
            self.update(self.filesChanged, loading=False, fileHint="读取超时，请确认手机已允许文件访问后重试")
        diagnostic = {key: self.data[key] for key in ["running", "connected", "fileReady", "loading", "remotePath", "pageNumber"]}
        diagnostic.update(fileCount=len(self.data["files"]), socketConnected=self.oshare.state() == QLocalSocket.LocalSocketState.ConnectedState)
        path = self.paths.runtime / "ui-state.json"
        serialized = json.dumps(diagnostic, ensure_ascii=False)
        try:
            if not path.exists() or path.read_text() != serialized:
                path.write_text(serialized)
                path.chmod(0o600)
        except OSError:
            pass

    def maybe_reconnect(self):
        if (not self.attach and self.data["autoConnect"] and self.data["running"]
                and self.data["hasPaired"] and not self.data["connected"]
                and not self.startup_reconnect_attempted
                and (self.paths.runtime / "oplus-connectd.sock").exists()):
            self.startup_reconnect_attempted = True
            self.command("connect")

    @Slot()
    def maybe_list_files(self):
        if self.data["fileReady"] and not self.initial_listing_requested and self.oshare.state() == QLocalSocket.LocalSocketState.ConnectedState:
            self.initial_listing_requested = self.request_files(1)

    def request_files(self, page=1):
        if not self.data["fileReady"]:
            self.toast.emit("请先连接手机并授予文件访问权限")
            return False
        if self.oshare.state() != QLocalSocket.LocalSocketState.ConnectedState:
            return False
        state = self.paths.read_json("oplus-connectd-state.json", {})
        try:
            request = file_list_request(state.get("device_id", ""), self.data["remotePath"], page)
        except ValueError as error:
            self.toast.emit(str(error))
            return False
        self.requests.clear()
        self.requests[request["sessionId"]] = (self.data["remotePath"], page)
        if self.oshare.write((json.dumps(request, ensure_ascii=False) + "\n").encode()) < 0:
            return False
        self.request_deadline = time.monotonic() + 15
        self.update(self.filesChanged, loading=True, fileHint="正在读取手机文件")
        return True

    def read_oshare(self):
        self.buffer.extend(bytes(self.oshare.readAll()))
        while b"\n" in self.buffer:
            raw, _, rest = self.buffer.partition(b"\n")
            self.buffer = bytearray(rest)
            try:
                message = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(message, dict):
                continue
            request = self.requests.pop(message.get("sessionId"), None)
            if not request:
                continue
            path, page = request
            try:
                items = normalize_file_response(message, path)
                items.sort(key=lambda item: (not item["is_dir"], item["name"].casefold()))
                for item in items:
                    item["sizeLabel"] = "" if item["is_dir"] else self.format_size(item["size"])
                    item["typeLabel"] = "文件夹" if item["is_dir"] else (PurePosixPath(item["name"]).suffix[1:].upper() or "文件")
                self.update(self.filesChanged, files=items, remotePath=path, pageNumber=page, hasNextPage=len(items) >= 200,
                            loading=False, fileHint=f"共 {len(items)} 项")
            except ValueError as error:
                self.update(self.filesChanged, loading=False, fileHint=str(error))

    @staticmethod
    def format_size(size):
        for unit in ["B", "KB", "MB", "GB"]:
            if size < 1024 or unit == "GB":
                return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
            size /= 1024

    @Slot()
    def openFiles(self):
        self.navigate.emit("files")
        self.refreshFiles()

    @Slot()
    def refreshFiles(self):
        self.request_files(1)

    @Slot(str)
    def goPath(self, path):
        self.update(self.filesChanged, remotePath=path)
        self.refreshFiles()

    @Slot()
    def parentDirectory(self):
        self.goPath(str(PurePosixPath(self.data["remotePath"]).parent))

    @Slot(int)
    def nextPage(self, delta):
        self.request_files(max(1, self.data["pageNumber"] + delta))

    @Slot(int)
    def openEntry(self, index):
        if not 0 <= index < len(self.data["files"]):
            return
        item = self.data["files"][index]
        if item["is_dir"]:
            self.goPath(item["path"])
        else:
            self.download(index)

    def command(self, text):
        try:
            send_control(self.paths, text)
            return True
        except (OSError, ValueError) as error:
            self.toast.emit(f"操作失败：{error}")
            return False

    @Slot()
    def reconnect(self):
        self.command("connect")

    @Slot()
    def disconnect(self):
        self.command("disconnect")

    @Slot(int)
    def download(self, index):
        if 0 <= index < len(self.data["files"]) and self.command(file_command("get", [self.data["files"][index]["path"]])):
            self.toast.emit("下载请求已提交，完成后可在接收目录打开")

    @Slot("QVariantList")
    def upload(self, urls):
        try:
            filenames = []
            for url in urls:
                parsed = QUrl(url) if not isinstance(url, QUrl) else url
                filename = Path(parsed.toLocalFile()).resolve(strict=True)
                if not parsed.isLocalFile():
                    raise ValueError("请选择电脑上的本地文件")
                filenames.append(str(filename))
            if filenames and self.command(file_command("put", filenames)):
                self.toast.emit("发送请求已提交，请等待手机完成接收")
        except (OSError, ValueError) as error:
            self.toast.emit(str(error))

    @Slot()
    def openDownloads(self):
        self.paths.downloads.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.paths.downloads)))

    @Slot(int)
    def openCopy(self, index):
        if 0 <= index < len(self.data["files"]):
            filename = self.paths.downloads / PurePosixPath(self.data["files"][index]["path"]).name
            if filename.is_file():
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(filename)))
            else:
                self.toast.emit("请先下载此文件")

    @Slot(int)
    def dismiss(self, identifier):
        self.command(f"dismiss {identifier}")

    @Slot(int, str)
    def reply(self, identifier, text):
        if text.strip():
            self.command(f"reply {identifier} {text.strip()}")

    @Slot(str)
    def copy(self, text):
        QGuiApplication.clipboard().setText(text)
        self.toast.emit("已复制到电脑剪贴板")

    @Slot(bool, bool, bool)
    def setPreferences(self, clipboard, notifications, hide):
        self.update(self.preferencesChanged, clipboardOn=clipboard, notificationsOn=notifications, hideDetails=hide)
        self.save_preferences()

    def save_preferences(self):
        self.paths.save_preferences(clipboard=self.data["clipboardOn"], notifications=self.data["notificationsOn"],
                                    hide_details=self.data["hideDetails"], auto_connect=self.data["autoConnect"])

    @Slot(bool)
    def setAutoConnect(self, enabled):
        self.update(self.preferencesChanged, autoConnect=enabled)
        self.save_preferences()

    @Slot()
    def openNotes(self):
        QDesktopServices.openUrl(QUrl("https://owork-api-cn.oppo.com/desknote/index.html"))

    @Slot()
    def showLogs(self):
        self.logsChanged.emit()
        self.navigate.emit("logs")

    def shutdown(self):
        self.timer.stop()
        self.restart_pending = False
        self.oshare.abort()
        if not self.attach and self.process.state() != QProcess.ProcessState.NotRunning:
            self.process.terminate()
            if not self.process.waitForFinished(2500):
                self.process.kill()
                self.process.waitForFinished(1000)
        if self.log_handle:
            self.log_handle.close()
            self.log_handle = None
